"""
web/backend/services/kaggle_transcriber.py
核心职责：封装 Kaggle REST API 无头 GPU 批量语音转录服务（用完即消，零常驻额度浪费）。
主要功能：
1. resolve_kaggle_username() / check_kaggle_connection()：使用 KGAT_ Bearer Token 直连鉴权，自动识别用户名并探测缓存状态。
2. ensure_whisper_cache_kernel()：在用户 Kaggle 账号下一次性构建私有模型缓存 Kernel（保存 faster-whisper 模型权重与离线 wheel），后续转录直接通过 kernelSources 挂载秒读，无需重复下载模型。
3. transcribe_batch_on_kaggle()：将本机 FFmpeg 抽取的轻量 MP3 打包嵌入私有临时运行脚本，申请 T4 GPU 批处理转录，结束后立即 os._exit(0) 停表销毁，拉回 results.json。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

KAGGLE_API_BASE = "https://www.kaggle.com/api/v1"
RUNNER_SLUG = "distiller-whisper-gpu-runner"
_MAX_BATCH_B64_BYTES = 850_000  # 保证单次 kernels/push JSON 远低于 Kaggle 上限

_MODEL_REPO_MAP = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "deepdml/faster-whisper-large-v3-turbo-ct2",
}

_KAGGLE_LOCK = threading.Lock()


def _headers(token: str) -> Dict[str, str]:
    tok = str(token or "").strip()
    if not tok:
        raise ValueError("未配置 Kaggle API Token")
    return {
        "Authorization": f"Bearer {tok}",
        "User-Agent": "blogger-distiller/1.0",
        "Accept": "application/json",
    }


def _safe_model_slug(model_name: str) -> str:
    raw = str(model_name or "medium").strip().lower()
    if raw not in _MODEL_REPO_MAP:
        raw = "medium"
    return re.sub(r"[^a-z0-9]+", "-", raw).strip("-") or "medium"


def cache_kernel_slug(model_name: str) -> str:
    return f"distiller-whisper-cache-{_safe_model_slug(model_name)}"


def _hf_repo_for_model(model_name: str) -> str:
    raw = str(model_name or "medium").strip().lower()
    return _MODEL_REPO_MAP.get(raw, _MODEL_REPO_MAP["medium"])


def resolve_kaggle_username(token: str, configured_username: str = "") -> str:
    """优先使用手动配置的 Kaggle 用户名；留空时通过 profile kernels 列表自动识别。"""
    manual = str(configured_username or "").strip()
    if manual:
        return manual
    resp = requests.get(
        f"{KAGGLE_API_BASE}/kernels/list",
        params={"group": "profile", "pageSize": 5},
        headers=_headers(token),
        timeout=25,
    )
    if resp.status_code == 401:
        raise RuntimeError("Kaggle API Token 无效或已过期 (HTTP 401)")
    if resp.status_code >= 400:
        raise RuntimeError(f"识别 Kaggle 用户名失败 (HTTP {resp.status_code}): {resp.text[:240]}")
    items = resp.json() if resp.text.strip() else []
    if isinstance(items, list):
        for it in items:
            ref = str((it or {}).get("ref") or "").strip()
            if "/" in ref:
                uname = ref.split("/", 1)[0].strip()
                if uname:
                    return uname
    raise RuntimeError("未能自动识别 Kaggle 用户名（账号下暂无 Kernel），请在系统设置中手动填写 Kaggle 用户名。")


def get_kernel_status(token: str, username: str, slug: str) -> Dict[str, Any]:
    """查询指定 Kaggle Kernel 最近一次运行状态。"""
    resp = requests.get(
        f"{KAGGLE_API_BASE}/kernels/status",
        params={"userName": username, "kernelSlug": slug},
        headers=_headers(token),
        timeout=25,
    )
    if resp.status_code == 404:
        return {"status": "missing", "failureMessage": ""}
    if resp.status_code >= 400:
        body = (resp.text or "")[:240]
        bl = body.lower()
        if (
            "not found" in bl
            or "does not exist" in bl
            or (resp.status_code == 403 and "kernels.get" in bl)
        ):
            return {"status": "missing", "failureMessage": ""}
        return {"status": "error", "failureMessage": f"HTTP {resp.status_code}: {body}"}
    try:
        data = resp.json()
    except Exception:
        data = {}
    return {
        "status": str(data.get("status") or "unknown").lower(),
        "failureMessage": str(data.get("failureMessage") or data.get("failure_message") or ""),
    }


def _normalize_status(raw_status: str) -> str:
    s = str(raw_status or "").strip().lower()
    if "complete" in s:
        return "complete"
    if "running" in s:
        return "running"
    if "queued" in s or "pending" in s:
        return "queued"
    if "cancel" in s:
        return "cancelled"
    if "error" in s or "fail" in s:
        return "error"
    if s == "missing":
        return "missing"
    return s or "unknown"


def _push_kernel(
    token: str,
    username: str,
    slug: str,
    title: str,
    code_text: str,
    enable_gpu: bool = False,
    enable_internet: bool = True,
    kernel_sources: Optional[List[str]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "slug": f"{username}/{slug}",
        "newTitle": title,
        "text": code_text,
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": bool(enable_gpu),
        "enableTpu": False,
        "enableInternet": bool(enable_internet),
        "datasetDataSources": [],
        "competitionDataSources": [],
        "kernelDataSources": list(kernel_sources or []),
    }
    headers = _headers(token)
    headers["Content-Type"] = "application/json"
    resp = requests.post(
        f"{KAGGLE_API_BASE}/kernels/push",
        headers=headers,
        json=payload,
        timeout=60,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Kaggle 推送 Kernel 失败 (HTTP {resp.status_code}): {resp.text[:400]}")
    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text[:300]}
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"Kaggle 推送返回错误: {data.get('error')}")
    return data if isinstance(data, dict) else {}


def _extract_slug_from_push_resp(push_resp: Dict[str, Any], fallback_slug: str) -> str:
    for key in ("ref", "url"):
        val = str(push_resp.get(key) or "").strip().split("?", 1)[0].rstrip("/")
        if not val:
            continue
        seg = val.split("/")[-1].strip()
        if seg and re.match(r"^[a-z0-9-]+$", seg):
            return seg
    return fallback_slug


def _fetch_kernel_output_files(token: str, username: str, slug: str) -> Dict[str, Any]:
    resp = requests.get(
        f"{KAGGLE_API_BASE}/kernels/output",
        params={"userName": username, "kernelSlug": slug},
        headers=_headers(token),
        timeout=45,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"拉取 Kaggle Kernel 输出失败 (HTTP {resp.status_code}): {resp.text[:300]}")
    return resp.json() if resp.text.strip() else {}


def _wait_for_kernel_complete(
    token: str,
    username: str,
    slug: str,
    timeout_sec: int = 1200,
    poll_sec: float = 4.0,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    last_status = ""
    # 给 Kaggle 几秒钟把新 push 切换为 queued/running，避免读到上一轮的 complete
    time.sleep(3.0)
    while time.time() - t0 < timeout_sec:
        st = get_kernel_status(token, username, slug)
        norm = _normalize_status(st.get("status") or "")
        elapsed = int(time.time() - t0)
        if progress_cb and (norm != last_status or elapsed % 16 < poll_sec):
            progress_cb(f"Kaggle Kernel 状态: {norm}（已等待 {elapsed}s）")
        last_status = norm
        if norm == "complete":
            return {"status": "complete", "elapsed_sec": round(time.time() - t0, 2)}
        if norm in ("error", "cancelled"):
            msg = st.get("failureMessage") or norm
            raise RuntimeError(f"Kaggle Kernel 执行失败 ({norm}): {msg}")
        time.sleep(poll_sec)
    raise RuntimeError(f"等待 Kaggle Kernel 超时（>{timeout_sec}s，最后状态: {last_status}）")


def check_kaggle_connection(token: str, username: str = "", model_name: str = "medium") -> Dict[str, Any]:
    """测试 Kaggle Token 连通性、延迟、自动识别用户名及 Whisper 模型缓存状态。"""
    t0 = time.time()
    uname = resolve_kaggle_username(token, username)
    latency_ms = int(round((time.time() - t0) * 1000))
    c_slug = cache_kernel_slug(model_name)
    c_status = get_kernel_status(token, uname, c_slug)
    c_norm = _normalize_status(c_status.get("status") or "")
    return {
        "ok": True,
        "username": uname,
        "latency_ms": latency_ms,
        "model": str(model_name or "medium"),
        "cache_kernel": f"{uname}/{c_slug}",
        "cache_status": c_norm,
        "cache_ready": c_norm == "complete",
    }


def _build_cache_kernel_code(model_name: str) -> str:
    repo_id = _hf_repo_for_model(model_name)
    return f'''import json, os, subprocess, sys, time

t0 = time.time()
model_name = {json.dumps(str(model_name or "medium"))}
repo_id = {json.dumps(repo_id)}
os.makedirs("/kaggle/working/model", exist_ok=True)
os.makedirs("/kaggle/working/wheels", exist_ok=True)

print(f"[CACHE] Preparing faster-whisper model: {{model_name}} ({{repo_id}})", flush=True)
# Best-effort download wheels so GPU runner can install faster-whisper offline in seconds
try:
    subprocess.run(
        [sys.executable, "-m", "pip", "download", "-q", "-d", "/kaggle/working/wheels", "faster-whisper"],
        check=False,
    )
except Exception as e:
    print("[CACHE] wheel download warn:", e, flush=True)

try:
    from huggingface_hub import snapshot_download
except ImportError:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
    from huggingface_hub import snapshot_download

t_dl = time.time()
snapshot_download(
    repo_id=repo_id,
    local_dir="/kaggle/working/model",
    local_dir_use_symlinks=False,
    ignore_patterns=["*.msgpack", "*.h5", "*.ot"],
)
dl_sec = round(time.time() - t_dl, 2)
meta = {{
    "model_name": model_name,
    "repo_id": repo_id,
    "download_sec": dl_sec,
    "total_sec": round(time.time() - t0, 2),
    "files": sorted(os.listdir("/kaggle/working/model")),
}}
with open("/kaggle/working/cache_meta.json", "w", encoding="utf-8") as f:
    json.dump(meta, f, ensure_ascii=False, indent=2)
print("[CACHE] Done:", json.dumps(meta, ensure_ascii=False), flush=True)
os._exit(0)
'''


def ensure_whisper_cache_kernel(
    token: str,
    username: str,
    model_name: str = "medium",
    force_rebuild: bool = False,
    timeout_sec: int = 1200,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """确保 Kaggle 账号下存在已完成的私有 Whisper 模型缓存 Kernel（CPU 构建，零 GPU 消耗）。"""
    c_slug = cache_kernel_slug(model_name)
    if not force_rebuild:
        st = get_kernel_status(token, username, c_slug)
        norm = _normalize_status(st.get("status") or "")
        if norm == "complete":
            return {
                "cached": True,
                "kernel_ref": f"{username}/{c_slug}",
                "status": "complete",
                "build_sec": 0.0,
            }

    t0 = time.time()
    if progress_cb:
        progress_cb(f"正在构建私有模型缓存 Kernel ({c_slug})，仅首次执行（使用 CPU，不耗 GPU 额度）...")
    code_text = _build_cache_kernel_code(model_name)
    _push_kernel(
        token=token,
        username=username,
        slug=c_slug,
        title=f"Distiller Whisper Cache {_safe_model_slug(model_name)}",
        code_text=code_text,
        enable_gpu=False,
        enable_internet=True,
        kernel_sources=[],
    )
    wait_res = _wait_for_kernel_complete(
        token=token,
        username=username,
        slug=c_slug,
        timeout_sec=timeout_sec,
        poll_sec=4.0,
        progress_cb=progress_cb,
    )
    return {
        "cached": False,
        "kernel_ref": f"{username}/{c_slug}",
        "status": wait_res["status"],
        "build_sec": round(time.time() - t0, 2),
    }


def _build_runner_kernel_code(
    batch_items: List[Dict[str, str]],
    model_name: str,
    cache_slug: str,
    run_id: str = "",
) -> str:
    payload_json = json.dumps(batch_items, ensure_ascii=False)
    return f'''import base64, ctypes, glob, json, os, subprocess, sys, time

t_all = time.time()
MODEL_NAME = {json.dumps(str(model_name or "medium"))}
CACHE_SLUG = {json.dumps(str(cache_slug or ""))}
RUN_ID = {json.dumps(str(run_id or ""))}
ITEMS = json.loads({json.dumps(payload_json)})

# 1. 查找已挂载的私有缓存模型和离线 wheel（递归扫描 /kaggle/input 以兼容所有挂载路径）
model_src = MODEL_NAME
wheel_dir = ""
print("[RUNNER] /kaggle/input tree:", [os.path.relpath(p, "/kaggle/input") for p in glob.glob("/kaggle/input/**/*", recursive=True)[:25]], flush=True)
if os.path.isdir("/kaggle/input"):
    for mb in glob.glob("/kaggle/input/**/model.bin", recursive=True):
        cand_dir = os.path.dirname(mb)
        if os.path.isfile(os.path.join(cand_dir, "config.json")):
            model_src = cand_dir
            break
    for whl in glob.glob("/kaggle/input/**/*.whl", recursive=True):
        wheel_dir = os.path.dirname(whl)
        break

print(f"[RUNNER] model_src={{model_src}}, wheel_dir={{wheel_dir}}, items={{len(ITEMS)}}", flush=True)

# 2. 安装 faster-whisper（优先离线 wheel，失败再联网回退）
t_pip = time.time()
try:
    import faster_whisper  # noqa: F401
except ImportError:
    installed = False
    if wheel_dir:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--no-index", "--find-links", wheel_dir, "faster-whisper"],
            check=False,
        )
        installed = (r.returncode == 0)
    if not installed:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "faster-whisper"], check=True)
pip_sec = round(time.time() - t_pip, 2)

import numpy as np

# 2.5 预加载 CUDA 12 cuBLAS/cuDNN 动态库（解决 Kaggle 容器 ctranslate2 报 libcublas.so.12 not found）
def _preload_cuda_libs():
    patterns = [
        "/usr/local/lib/python*/dist-packages/nvidia/*/lib/*.so*",
        "/usr/local/cuda*/lib64/libcublas*.so*",
        "/usr/local/cuda*/lib64/libcudnn*.so*",
        "/usr/lib/x86_64-linux-gnu/libcublas*.so*",
        "/usr/lib/x86_64-linux-gnu/libcudnn*.so*",
    ]
    target_names = (
        "libcublasLt.so.12",
        "libcublas.so.12",
        "libcudnn.so.9",
        "libcudnn_ops.so.9",
        "libcudnn_cnn.so.9",
    )
    loaded = []
    def _scan_and_load():
        found = []
        for pat in patterns:
            found.extend(glob.glob(pat))
        by_base = {{}}
        for fp in found:
            base = os.path.basename(fp)
            if base in target_names and base not in by_base:
                by_base[base] = fp
        for base in target_names:
            fp = by_base.get(base)
            if fp and fp not in loaded:
                try:
                    ctypes.CDLL(fp, mode=ctypes.RTLD_GLOBAL)
                    loaded.append(fp)
                except Exception as le:
                    print(f"[RUNNER] CDLL warn {{fp}}: {{le}}", flush=True)
        return "libcublas.so.12" in by_base
    if not _scan_and_load():
        print("[RUNNER] libcublas.so.12 missing, installing nvidia-cublas-cu12 nvidia-cudnn-cu12...", flush=True)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "nvidia-cublas-cu12", "nvidia-cudnn-cu12"], check=False)
        _scan_and_load()
    print(f"[RUNNER] Preloaded CUDA libs: {{loaded}}", flush=True)

_preload_cuda_libs()

from faster_whisper import WhisperModel

def _decode_mp3_to_pcm(path):
    pcm_path = path + ".pcm"
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", pcm_path],
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0 and os.path.isfile(pcm_path) and os.path.getsize(pcm_path) > 0:
        return np.fromfile(pcm_path, dtype=np.float32)
    return path

# 3. 加载模型到 T4 GPU (float16)
t_load = time.time()
used_device = "cuda"
try:
    model = WhisperModel(model_src, device="cuda", compute_type="float16")
except Exception as gpu_err:
    print(f"[RUNNER] CUDA init failed ({{gpu_err}}), falling back to cpu int8", flush=True)
    used_device = "cpu"
    model = WhisperModel(model_src, device="cpu", compute_type="int8")
load_sec = round(time.time() - t_load, 2)
print(f"[RUNNER] Model loaded on {{used_device}} in {{load_sec}}s (pip={{pip_sec}}s)", flush=True)

# 4. 批量转录并汇总结果（先用 ffmpeg 解码为 float32 numpy 数组，绕过 Python 3.13 + PyAV 兼容 bug）
results = {{}}
t_tx_all = time.time()
os.makedirs("/tmp/in_audio", exist_ok=True)
for idx, it in enumerate(ITEMS):
    item_id = str(it.get("key") or "")
    b64 = str(it.get("b64") or "")
    mp3_path = f"/tmp/in_audio/{{idx}}.mp3"
    t_one = time.time()
    try:
        raw = base64.b64decode(b64)
        with open(mp3_path, "wb") as af:
            af.write(raw)
        audio_input = _decode_mp3_to_pcm(mp3_path)
        segments, info = model.transcribe(
            audio_input,
            language="zh",
            vad_filter=True,
            beam_size=5,
        )
        text = "".join(seg.text for seg in segments).strip()
        results[item_id] = {{
            "ok": True,
            "text": text,
            "duration_sec": round(float(getattr(info, "duration", 0.0) or 0.0), 2),
            "transcribe_sec": round(time.time() - t_one, 2),
        }}
        print(f"[RUNNER] OK {{item_id}} ({{results[item_id]['transcribe_sec']}}s, {{len(text)}} chars)", flush=True)
    except Exception as e:
        results[item_id] = {{"ok": False, "text": "", "error": str(e)}}
        print(f"[RUNNER] FAIL {{item_id}}: {{e}}", flush=True)

out = {{
    "run_id": RUN_ID,
    "results": results,
    "metrics": {{
        "device": used_device,
        "model_src": model_src,
        "used_cache": model_src != MODEL_NAME,
        "pip_sec": pip_sec,
        "load_sec": load_sec,
        "transcribe_total_sec": round(time.time() - t_tx_all, 2),
        "script_total_sec": round(time.time() - t_all, 2),
    }},
}}
with open("/kaggle/working/results.json", "w", encoding="utf-8") as out_f:
    json.dump(out, out_f, ensure_ascii=False)
print("[RUNNER] DONE:", json.dumps(out["metrics"], ensure_ascii=False), flush=True)
sys.stdout.flush()
sys.stderr.flush()
os._exit(0)
'''


def _prepare_audio_segments(audio_path: str, tmp_dir: str) -> List[str]:
    """若单个 MP3 的 base64 超过上限，优先 16k 压缩，仍超大则按 240 秒切片保证稳定推送。"""
    if not os.path.isfile(audio_path):
        raise FileNotFoundError(f"音频文件不存在: {audio_path}")
    raw_size = os.path.getsize(audio_path)
    if (raw_size * 4 // 3) <= _MAX_BATCH_B64_BYTES:
        return [audio_path]

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return [audio_path]

    low_mp3 = os.path.join(tmp_dir, f"low_{os.path.basename(audio_path)}")
    p1 = subprocess.run(
        [ffmpeg_bin, "-y", "-i", audio_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "16k", "-f", "mp3", low_mp3],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=90,
    )
    if p1.returncode == 0 and os.path.isfile(low_mp3):
        if (os.path.getsize(low_mp3) * 4 // 3) <= _MAX_BATCH_B64_BYTES:
            return [low_mp3]
        src_for_split = low_mp3
    else:
        src_for_split = audio_path

    seg_dir = os.path.join(tmp_dir, f"seg_{os.path.splitext(os.path.basename(audio_path))[0]}")
    os.makedirs(seg_dir, exist_ok=True)
    seg_pat = os.path.join(seg_dir, "part_%03d.mp3")
    subprocess.run(
        [ffmpeg_bin, "-y", "-i", src_for_split, "-f", "segment", "-segment_time", "240", "-c", "copy", seg_pat],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=90,
    )
    parts = sorted(
        os.path.join(seg_dir, fn)
        for fn in os.listdir(seg_dir)
        if fn.startswith("part_") and fn.endswith(".mp3")
    )
    return parts or [src_for_split]


def _run_one_kaggle_subbatch(
    token: str,
    username: str,
    model_name: str,
    cache_slug: str,
    cache_ready: bool,
    sub_items: List[Dict[str, str]],
    timeout_sec: int = 1200,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    run_id = uuid.uuid4().hex[:10]
    t_push = time.time()
    code_text = _build_runner_kernel_code(
        sub_items,
        model_name=model_name,
        cache_slug=cache_slug if cache_ready else "",
        run_id=run_id,
    )
    push_resp = _push_kernel(
        token=token,
        username=username,
        slug=RUNNER_SLUG,
        title="Distiller Whisper GPU Runner",
        code_text=code_text,
        enable_gpu=True,
        enable_internet=True,
        kernel_sources=[f"{username}/{cache_slug}"] if cache_ready else [],
    )
    actual_slug = _extract_slug_from_push_resp(push_resp, RUNNER_SLUG)
    push_sec = round(time.time() - t_push, 2)

    t_wait_start = time.time()
    parsed: Dict[str, Any] = {}
    dl_sec = 0.0
    wait_elapsed = 0.0
    while time.time() - t_wait_start < timeout_sec:
        rem = max(15, int(timeout_sec - (time.time() - t_wait_start)))
        wait_res = _wait_for_kernel_complete(
            token=token,
            username=username,
            slug=actual_slug,
            timeout_sec=rem,
            poll_sec=4.0,
            progress_cb=progress_cb,
        )
        t_dl = time.time()
        out_meta = _fetch_kernel_output_files(token, username, actual_slug)
        files = out_meta.get("files") or []
        res_url = ""
        for fobj in files:
            fname = str((fobj or {}).get("fileName") or (fobj or {}).get("name") or "")
            if fname.endswith("results.json"):
                res_url = str(fobj.get("url") or "")
                break
        if res_url:
            r_json = requests.get(res_url, timeout=45)
            r_json.raise_for_status()
            cand = r_json.json()
            dl_sec = round(time.time() - t_dl, 2)
            if str(cand.get("run_id") or "") == run_id:
                parsed = cand
                wait_elapsed = round(time.time() - t_wait_start, 2)
                break
            if progress_cb:
                progress_cb(f"等待本轮新结果刷新（当前仍是旧 run_id={cand.get('run_id')}，目标 {run_id}）...")
        elif time.time() - t_wait_start > 60:
            log_tail = str(out_meta.get("log") or "")[-600:]
            raise RuntimeError(f"Kaggle Kernel 未生成 results.json。日志尾部: {log_tail}")
        time.sleep(4.0)

    if not parsed:
        raise RuntimeError(f"等待 Kaggle 本轮 run_id={run_id} 结果超时（>{timeout_sec}s）")
    metrics = dict(parsed.get("metrics") or {})
    metrics.update(
        {
            "run_id": run_id,
            "slug": actual_slug,
            "push_sec": push_sec,
            "queue_and_run_sec": wait_elapsed,
            "fetch_output_sec": dl_sec,
        }
    )
    return {"results": parsed.get("results") or {}, "metrics": metrics}


def transcribe_batch_on_kaggle(
    items: List[Dict[str, Any]],
    cfg: Dict[str, Any],
    progress_cb: Optional[Callable[[str], None]] = None,
    timeout_sec: int = 1200,
) -> Dict[str, Any]:
    """
    将一批本地 MP3 音频推送至 Kaggle T4 GPU 完成 faster-whisper 转录，结束后容器自动销毁。
    items: [{"note_id": "...", "title": "...", "audio_path": "..."}]
    返回: {"results": {note_id: {"ok": bool, "text": str, "error": str}}, "metrics": {...}}
    """
    if not items:
        return {"results": {}, "metrics": {}}

    token = str(cfg.get("kaggle_api_token") or "").strip()
    configured_user = str(cfg.get("kaggle_username") or "").strip()
    model_name = str(cfg.get("whisper_model") or "medium").strip().lower()
    if model_name not in _MODEL_REPO_MAP:
        model_name = "medium"

    if not token:
        raise ValueError("未配置 Kaggle API Token，请先在「系统设置 -> 语音转录服务」填写。")

    with _KAGGLE_LOCK:
        t_total = time.time()
        username = resolve_kaggle_username(token, configured_user)
        c_slug = cache_kernel_slug(model_name)

        cache_ready = False
        cache_build_sec = 0.0
        try:
            cache_res = ensure_whisper_cache_kernel(
                token=token,
                username=username,
                model_name=model_name,
                timeout_sec=timeout_sec,
                progress_cb=progress_cb,
            )
            cache_ready = cache_res.get("status") == "complete"
            cache_build_sec = float(cache_res.get("build_sec") or 0.0)
        except Exception as ce:
            if progress_cb:
                progress_cb(f"私有模型缓存构建失败，回退为运行期联网拉取模型: {ce}")

        tmp_dir = tempfile.mkdtemp(prefix="kaggle_tx_")
        try:
            # 展开大文件为有序切片
            note_keys: Dict[str, List[str]] = {}
            flat_entries: List[Dict[str, str]] = []
            for it in items:
                nid = str(it["note_id"])
                segs = _prepare_audio_segments(str(it["audio_path"]), tmp_dir)
                keys: List[str] = []
                for sidx, spath in enumerate(segs):
                    k = nid if len(segs) == 1 else f"{nid}__p{sidx}"
                    with open(spath, "rb") as af:
                        b64 = base64.b64encode(af.read()).decode("ascii")
                    flat_entries.append({"key": k, "b64": b64})
                    keys.append(k)
                note_keys[nid] = keys

            # 按 base64 总大小切分为子批
            subbatches: List[List[Dict[str, str]]] = []
            cur_batch: List[Dict[str, str]] = []
            cur_size = 0
            for ent in flat_entries:
                sz = len(ent["b64"])
                if cur_batch and cur_size + sz > _MAX_BATCH_B64_BYTES:
                    subbatches.append(cur_batch)
                    cur_batch = []
                    cur_size = 0
                cur_batch.append(ent)
                cur_size += sz
            if cur_batch:
                subbatches.append(cur_batch)

            merged_raw: Dict[str, Dict[str, Any]] = {}
            last_metrics: Dict[str, Any] = {}
            for bidx, sb in enumerate(subbatches, start=1):
                if progress_cb:
                    progress_cb(f"推送第 {bidx}/{len(subbatches)} 批音频到 Kaggle T4（{len(sb)} 段）...")
                res = _run_one_kaggle_subbatch(
                    token=token,
                    username=username,
                    model_name=model_name,
                    cache_slug=c_slug,
                    cache_ready=cache_ready,
                    sub_items=sb,
                    timeout_sec=timeout_sec,
                    progress_cb=progress_cb,
                )
                merged_raw.update(res.get("results") or {})
                last_metrics = dict(res.get("metrics") or {})

            # 合并切片回原 note_id
            final_results: Dict[str, Dict[str, Any]] = {}
            for nid, keys in note_keys.items():
                parts_txt: List[str] = []
                errs: List[str] = []
                for k in keys:
                    r = merged_raw.get(k)
                    if not r:
                        errs.append(f"缺失切片返回 {k}")
                    elif not r.get("ok"):
                        errs.append(str(r.get("error") or "转录失败"))
                    else:
                        t = str(r.get("text") or "").strip()
                        if t:
                            parts_txt.append(t)
                if errs and not parts_txt:
                    final_results[nid] = {"ok": False, "text": "", "error": "；".join(errs)}
                else:
                    final_results[nid] = {"ok": True, "text": " ".join(parts_txt).strip(), "error": ""}

            last_metrics.update(
                {
                    "username": username,
                    "model": model_name,
                    "cache_ready": cache_ready,
                    "cache_build_sec": cache_build_sec,
                    "subbatch_count": len(subbatches),
                    "total_sec": round(time.time() - t_total, 2),
                }
            )
            return {"results": final_results, "metrics": last_metrics}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
