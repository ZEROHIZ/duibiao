"""
web/backend/services/video_keyframes.py
核心职责：抖音单作品协议解析与无水印视频下载、FFmpeg 每秒 1 帧 6 合 1（3x2）拼图生成、以及前端上传图片 Base64 落盘工具。
主要功能：
1. resolve_douyin_work_url() / classify_douyin_share_text()：支持分享文案、v.douyin.com 短链、/video/、/note/、modal_id 链接规范化及单条视频/博主主页自动识别。
2. fetch_douyin_work_detail()：通过隔离子进程调用 DouYin_Spider 的 DouyinAPI.get_work_info 获取作品元数据、作者主页、封面、视频直链与互动统计。
3. download_douyin_video() & trim_video_head_ffmpeg()：流式下载视频至本地缓存目录，并支持 FFmpeg 精确裁切前 15 秒切片（供「好开头」分析与播放）。
4. generate_contact_sheets_ffmpeg()：调用 ffmpeg 按 1 fps 抽帧并每 6 帧拼成一张 3x2 拼图（自动尝试绘制时间戳并具备无字体兜底，支持 max_sheets 上限）。
5. save_base64_images()：保存前端上传或粘贴的多张 Base64 图片到本地媒体目录。
"""

import base64
from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional

import requests

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SPIDER_DIR = os.path.join(ROOT_DIR, "third_party", "DouYin_Spider")
WORK_DETAIL_SCRIPT = os.path.join(ROOT_DIR, "scripts", "pachopngjiaoben", "douyin_work_detail.py")
STORY_STUDIO_DIR = os.path.join(ROOT_DIR, "data", "story_studio")
DB_PATH = os.path.join(ROOT_DIR, "data", "distiller.db")


def normalize_cookie_string(raw_cookie: str) -> str:
    """将标准 Cookie 字符串或浏览器导出的 JSON Cookie 数组规范化为 'k=v; k2=v2'"""
    if not raw_cookie:
        return ""
    text = str(raw_cookie).strip()
    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                seen: Dict[str, str] = {}
                for c in items:
                    if isinstance(c, dict):
                        name = str(c.get("name", "")).strip()
                        if name:
                            seen[name] = str(c.get("value", ""))
                return "; ".join(f"{k}={v}" for k, v in seen.items())
        except Exception:
            pass
    return text


def resolve_douyin_work_url(raw_text: str) -> str:
    """从分享文案或链接中提取并规范化为 https://www.douyin.com/video/<aweme_id>"""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请输入有效的抖音作品链接")

    if text.isdigit() and len(text) >= 12:
        return f"https://www.douyin.com/video/{text}"

    m_url = re.search(r"https?://[^\s\"'<>]+", text)
    url = m_url.group(0) if m_url else text

    if "v.douyin.com" in url:
        try:
            r = requests.get(
                url,
                allow_redirects=True,
                timeout=15,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            url = r.url or url
        except Exception as e:
            raise RuntimeError(f"解析抖音短链失败: {e}")

    m_id = (
        re.search(r"/(?:video|note|slides)/(\d+)", url)
        or re.search(r"[?&]modal_id=(\d+)", url)
        or re.search(r"\b(\d{15,22})\b", url)
    )
    if not m_id:
        raise ValueError(f"无法从链接中识别抖音作品 ID (aweme_id): {raw_text[:120]}")
    aweme_id = m_id.group(1)
    return f"https://www.douyin.com/video/{aweme_id}"


def _lookup_db_transcript(aweme_id: str) -> str:
    """检查本地 SQLite blogger_notes 是否已有该作品的有效转录正文"""
    if not aweme_id or not os.path.exists(DB_PATH):
        return ""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=8.0)
        row = conn.execute("SELECT desc FROM blogger_notes WHERE id = ? LIMIT 1", (str(aweme_id),)).fetchone()
        conn.close()
        if row and row[0]:
            desc = str(row[0]).strip()
            if desc and not desc.startswith("http://") and not desc.startswith("https://") and not desc.startswith("[转录失败"):
                return desc
    except Exception:
        pass
    return ""


def fetch_douyin_work_detail(
    raw_url: str,
    cfg: dict,
    fetch_comments: bool = False,
    max_comments: int = 20,
) -> Dict[str, Any]:
    """通过隔离子进程调用 DouYin_Spider 协议接口获取单作品详情、播放地址、统计指标及可选高赞评论"""
    work_url = resolve_douyin_work_url(raw_url)
    cookie_str = normalize_cookie_string(cfg.get("douyin_cookie", ""))
    if not cookie_str:
        raise RuntimeError("未配置抖音 Cookie，请先前往「系统设置 -> 抖音采集与协议」填写有效 Cookie。")
    if not os.path.exists(SPIDER_DIR):
        raise RuntimeError(f"未找到抖音协议库目录: {SPIDER_DIR}")
    if not os.path.isfile(WORK_DETAIL_SCRIPT):
        raise RuntimeError(f"未找到抖音作品详情隔离脚本: {WORK_DETAIL_SCRIPT}")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)

    req_payload = {
        "work_url": work_url,
        "cookie": cookie_str,
        "fetch_comments": bool(fetch_comments),
        "max_comments": max(1, min(100, int(max_comments or 20))),
    }
    proc = subprocess.run(
        [sys.executable, WORK_DETAIL_SCRIPT],
        input=json.dumps(req_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60 if fetch_comments else 45,
    )

    stdout_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    payload = None
    for line in reversed(stdout_lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = json.loads(line)
                break
            except Exception:
                continue

    if not payload:
        err_tail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"抖音协议子进程无有效返回 (rc={proc.returncode}): {err_tail}")
    if payload.get("status") != "success":
        raise RuntimeError(payload.get("detail") or "抖音协议解析作品详情失败")

    res = payload.get("data") or {}
    detail = (res or {}).get("aweme_detail") or {}
    if not detail:
        extra = ""
        if isinstance(res, dict):
            fd = res.get("filter_detail")
            sm = res.get("status_msg")
            parts = []
            if fd:
                parts.append(f"filter_detail={fd}")
            if sm:
                parts.append(f"status_msg={sm}")
            if parts:
                extra = f"（{'; '.join(parts)}）"
        raise RuntimeError(f"未获取到作品详情（aweme_detail 为空）{extra}，请检查抖音 Cookie 是否有效或作品是否已删除。")

    aweme_id = str(detail.get("aweme_id") or "")
    desc_text = str(detail.get("desc") or "").strip()
    title = desc_text.split("\n")[0].strip() if desc_text else f"抖音作品_{aweme_id}"
    author_obj = detail.get("author") or {}
    author = (author_obj.get("nickname") or "").strip()
    author_sec_uid = str(author_obj.get("sec_uid") or "").strip()
    author_home_url = f"https://www.douyin.com/user/{author_sec_uid}" if author_sec_uid else ""
    stats = detail.get("statistics") or {}
    video_node = detail.get("video") or {}
    cover_candidates = (
        ((video_node.get("cover") or {}).get("url_list") or [])
        + ((video_node.get("origin_cover") or {}).get("url_list") or [])
    )
    cover_url = next((str(u).strip() for u in cover_candidates if u and str(u).strip()), "")
    duration_ms = int(video_node.get("duration") or 0)
    duration_sec = round(duration_ms / 1000.0, 1) if duration_ms > 0 else 0.0
    create_time = int(detail.get("create_time") or 0)
    published_at = ""
    if create_time > 0:
        try:
            published_at = datetime.fromtimestamp(create_time).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            published_at = ""

    candidate_urls: List[str] = []
    play_addr = video_node.get("play_addr") or {}
    for u in play_addr.get("url_list") or []:
        if u and isinstance(u, str) and u not in candidate_urls:
            candidate_urls.append(u)
    for br in video_node.get("bit_rate") or []:
        if isinstance(br, dict):
            for u in ((br.get("play_addr") or {}).get("url_list") or []):
                if u and isinstance(u, str) and u not in candidate_urls:
                    candidate_urls.append(u)

    # 优先选择 www.douyin.com / aweme/v1/play 无水印播放地址
    candidate_urls.sort(key=lambda u: (0 if "www.douyin.com" in u else 1, 0 if "play" in u else 1))

    return {
        "aweme_id": aweme_id,
        "work_url": work_url,
        "title": title,
        "desc": desc_text,
        "author": author,
        "author_sec_uid": author_sec_uid,
        "author_home_url": author_home_url,
        "cover_url": cover_url,
        "duration_sec": duration_sec,
        "create_time": create_time,
        "published_at": published_at,
        "play_urls": candidate_urls,
        "statistics": {
            "likes": int(stats.get("digg_count") or 0),
            "collects": int(stats.get("collect_count") or 0),
            "comments": int(stats.get("comment_count") or 0),
            "shares": int(stats.get("share_count") or 0),
        },
        "comments": payload.get("comments") or [],
        "comments_error": str(payload.get("comments_error") or ""),
        "db_transcript": _lookup_db_transcript(aweme_id),
    }


def fetch_douyin_work_comments(raw_url: str, cfg: dict, max_comments: int = 20) -> List[Dict[str, Any]]:
    """拉取单条抖音作品高赞一级评论（默认前 20 条）。"""
    detail = fetch_douyin_work_detail(raw_url, cfg, fetch_comments=True, max_comments=max_comments)
    return list(detail.get("comments") or [])


def _resolve_ffmpeg_bin() -> Optional[str]:
    """优先从 PATH 查找 ffmpeg，并在 Windows 下兜底探测常见安装路径（如 WinGet Links）"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        ]
        for p in candidates:
            if p and os.path.isfile(p):
                return p
    return None


def download_douyin_video(
    play_urls: List[str],
    dest_path: str,
    timeout: int = 90,
    log_cb: Optional[Any] = None,
) -> str:
    """依次尝试播放直链流式下载 MP4 文件"""
    if not play_urls:
        raise RuntimeError("该作品未返回可下载的视频播放地址（可能为纯图文笔记）。")

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://www.douyin.com/",
    }

    last_err = "未知错误"
    max_attempts = min(len(play_urls), 8)
    for idx, url in enumerate(play_urls[:max_attempts], 1):
        try:
            if log_cb:
                log_cb(f"下载尝试直链 #{idx}/{max_attempts}: {url[:90]}...")
            with requests.get(url, headers=headers, stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                with open(dest_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            fsize = os.path.getsize(dest_path) if os.path.exists(dest_path) else 0
            if fsize > 10240:
                if log_cb:
                    log_cb(f"直链 #{idx} 下载成功: {fsize / (1024 * 1024):.2f} MB -> {dest_path}")
                return dest_path
            last_err = f"下载文件过小 ({fsize} bytes)"
            if log_cb:
                log_cb(f"直链 #{idx} 异常: {last_err}")
        except Exception as e:
            last_err = f"直链 #{idx} 失败: {e}"
            if log_cb:
                log_cb(last_err)
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except Exception:
                    pass

    raise RuntimeError(f"视频下载失败（共尝试 {max_attempts} 条直链）: {last_err}")


def _to_studio_web_url(abs_path: str) -> str:
    """将 data/story_studio 下的文件转换为前端可访问的 /story_studio_media/... 路径"""
    try:
        rel = os.path.relpath(abs_path, STORY_STUDIO_DIR).replace("\\", "/")
        if not rel.startswith(".."):
            return f"/story_studio_media/{rel}"
    except Exception:
        pass
    return ""


def _pick_drawtext_font() -> Optional[str]:
    candidates = [
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for fp in candidates:
        if os.path.exists(fp):
            return fp.replace("\\", "/").replace(":", "\\:")
    return None


def generate_contact_sheets_ffmpeg(
    video_path: str,
    out_dir: str,
    fps: float = 1,
    cols: int = 3,
    rows: int = 2,
    log_cb: Optional[Any] = None,
    max_sheets: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    使用 FFmpeg 对视频按每秒 1 帧抽帧，并每 6 帧合并为一张 3x2 高清关键帧拼图（单格 480x360）。
    优先附带底部时间码；若环境缺少可用字体则自动降级为纯拼图命令。
    支持 max_sheets 上限，超出时自动裁剪并删除多余拼图文件。
    """
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        raise RuntimeError("系统未检测到 ffmpeg 可执行文件（已检索 PATH 与 WinGet/常见目录），无法进行视频抽帧拼图。")
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"视频文件不存在: {video_path}")
    if log_cb:
        log_cb(f"检测到 FFmpeg: {ffmpeg_bin}，开始按 {fps}fps 抽帧并生成 {cols}x{rows} (480x360/格) 拼图...")

    os.makedirs(out_dir, exist_ok=True)
    for old_f in os.listdir(out_dir):
        if old_f.startswith("sheet_") and old_f.endswith(".jpg"):
            try:
                os.remove(os.path.join(out_dir, old_f))
            except Exception:
                pass

    out_pattern = os.path.join(out_dir, "sheet_%03d.jpg")
    frames_per_sheet = max(1, cols * rows)
    base_scale = "scale=480:360:force_original_aspect_ratio=decrease,pad=480:360:(ow-iw)/2:(oh-ih)/2:color=0x1A1211"
    tile_filter = f"tile={cols}x{rows}:padding=8:margin=10:color=0x1A1211"

    font_escaped = _pick_drawtext_font()
    filters_to_try: List[str] = []
    if font_escaped:
        drawtext_filter = (
            f"drawtext=fontfile='{font_escaped}':text='%{{pts\\:hms}}':"
            "x=10:y=h-28:fontsize=18:fontcolor=white:box=1:boxcolor=black@0.7"
        )
        filters_to_try.append(f"fps={fps},{base_scale},{drawtext_filter},{tile_filter}")
    filters_to_try.append(f"fps={fps},{base_scale},{tile_filter}")

    last_err = ""
    generated_files: List[str] = []
    for f_idx, vf in enumerate(filters_to_try, 1):
        cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", video_path, "-vf", vf, "-q:v", "3", out_pattern]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        generated_files = sorted(
            f for f in os.listdir(out_dir) if f.startswith("sheet_") and f.endswith(".jpg")
        )
        if res.returncode == 0 and generated_files:
            if log_cb:
                log_cb(f"FFmpeg 滤镜方案 #{f_idx} 执行成功，共生成 {len(generated_files)} 张拼图")
            break
        last_err = (res.stderr or res.stdout or f"returncode={res.returncode}").strip()
        if log_cb:
            log_cb(f"FFmpeg 滤镜方案 #{f_idx} 未成功: {last_err[:200]}")

    if not generated_files:
        raise RuntimeError(f"FFmpeg 抽帧拼图未产出图片: {last_err[:300]}")

    if max_sheets is not None and int(max_sheets) > 0 and len(generated_files) > int(max_sheets):
        limit_n = int(max_sheets)
        for extra_f in generated_files[limit_n:]:
            try:
                os.remove(os.path.join(out_dir, extra_f))
            except Exception:
                pass
        generated_files = generated_files[:limit_n]

    results: List[Dict[str, Any]] = []
    for idx, fname in enumerate(generated_files, 1):
        abs_p = os.path.join(out_dir, fname)
        start_sec = (idx - 1) * frames_per_sheet
        end_sec = idx * frames_per_sheet - 1
        results.append(
            {
                "index": idx,
                "filename": fname,
                "abs_path": abs_p,
                "web_url": _to_studio_web_url(abs_p),
                "start_sec": start_sec,
                "end_sec": end_sec,
            }
        )
    return results


def save_base64_images(images_b64: List[str], out_dir: str, max_bytes_per_image: int = 8 * 1024 * 1024) -> List[Dict[str, Any]]:
    """解析前端传来的 Base64 图片数组并写入本地目录"""
    if not images_b64:
        return []
    os.makedirs(out_dir, exist_ok=True)
    saved: List[Dict[str, Any]] = []

    for idx, raw in enumerate(images_b64, 1):
        if not raw or not isinstance(raw, str):
            continue
        ext = "jpg"
        payload = raw.strip()
        m = re.match(r"^data:image/([a-zA-Z0-9+.-]+);base64,(.*)$", payload, re.DOTALL)
        if m:
            sub = m.group(1).lower()
            if "png" in sub:
                ext = "png"
            elif "webp" in sub:
                ext = "webp"
            payload = m.group(2).strip()
        try:
            raw_bytes = base64.b64decode(payload, validate=False)
        except Exception:
            continue
        if not raw_bytes or len(raw_bytes) > max_bytes_per_image:
            continue

        fname = f"upload_{idx:03d}.{ext}"
        abs_p = os.path.join(out_dir, fname)
        with open(abs_p, "wb") as f:
            f.write(raw_bytes)
        saved.append(
            {
                "index": idx,
                "filename": fname,
                "abs_path": abs_p,
                "web_url": _to_studio_web_url(abs_p),
                "start_sec": None,
                "end_sec": None,
            }
        )
    return saved


def classify_douyin_share_text(raw_text: str) -> Dict[str, Any]:
    """自动识别分享口令/链接是单条视频还是博主主页（兼容 v.douyin.com 短链展开）。"""
    text = (raw_text or "").strip()
    if not text:
        return {"kind": "unknown", "resolved_url": "", "aweme_id": "", "platform": ""}

    if text.isdigit() and 15 <= len(text) <= 22:
        return {
            "kind": "video",
            "resolved_url": f"https://www.douyin.com/video/{text}",
            "aweme_id": text,
            "platform": "douyin",
        }

    m_url = re.search(r"https?://[^\s\"'<>，。》＞}]+", text)
    if not m_url:
        return {"kind": "unknown", "resolved_url": "", "aweme_id": "", "platform": ""}
    url = m_url.group(0).rstrip("}>＞》,，。")
    resolved = url

    low = url.lower()
    if "v.douyin.com" in low or "iesdouyin.com" in low:
        try:
            r = requests.get(
                url,
                allow_redirects=True,
                timeout=12,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            if r.url:
                resolved = r.url
        except Exception:
            pass

    r_low = resolved.lower()
    if "xiaohongshu.com" in r_low or "xhslink.com" in r_low:
        platform = "xiaohongshu"
    elif "bilibili.com" in r_low or "b23.tv" in r_low:
        platform = "bilibili"
    elif "douyin.com" in r_low or "iesdouyin.com" in r_low:
        platform = "douyin"
    else:
        platform = "unknown"

    m_vid = (
        re.search(r"/(?:video|note|slides)/(\d{12,22})", resolved)
        or re.search(r"[?&]modal_id=(\d{12,22})", resolved)
    )
    if m_vid and platform == "douyin":
        return {
            "kind": "video",
            "resolved_url": f"https://www.douyin.com/video/{m_vid.group(1)}",
            "aweme_id": m_vid.group(1),
            "platform": "douyin",
        }

    if "douyin.com/user/" in r_low or "space.bilibili.com" in r_low or "xiaohongshu.com/user/profile/" in r_low:
        return {"kind": "blogger", "resolved_url": resolved, "aweme_id": "", "platform": platform}

    # 若含抖音单作品常见口令关键词且无 /user/，仍视为 video 提示
    if platform == "douyin" and any(k in text for k in ("复制打开抖音", "看看【", "的作品】")) and "/user/" not in r_low:
        return {"kind": "video", "resolved_url": resolved, "aweme_id": "", "platform": "douyin"}

    return {"kind": "blogger", "resolved_url": resolved, "aweme_id": "", "platform": platform}


def trim_video_head_ffmpeg(src_path: str, dst_path: str, seconds: int = 15) -> str:
    """使用 ffmpeg 截取视频前 N 秒并输出为网页可直接播放的 H.264/AAC MP4；缺 ffmpeg 时安全复制原文件。"""
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"原视频不存在: {src_path}")
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    sec = max(1, int(seconds or 15))
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        if os.path.abspath(src_path) != os.path.abspath(dst_path):
            shutil.copy2(src_path, dst_path)
        return dst_path

    # 优先精确重编码（确保网页播放器拖动正常、开头精确切到第 15 秒）
    cmd_enc = [
        ffmpeg_bin,
        "-y",
        "-i",
        src_path,
        "-t",
        str(sec),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        dst_path,
    ]
    proc = subprocess.run(cmd_enc, capture_output=True, text=True, errors="replace", timeout=90)
    if proc.returncode == 0 and os.path.isfile(dst_path) and os.path.getsize(dst_path) > 4096:
        return dst_path

    # 回退流拷贝
    cmd_copy = [ffmpeg_bin, "-y", "-i", src_path, "-t", str(sec), "-c", "copy", "-movflags", "+faststart", dst_path]
    proc2 = subprocess.run(cmd_copy, capture_output=True, text=True, errors="replace", timeout=60)
    if proc2.returncode == 0 and os.path.isfile(dst_path) and os.path.getsize(dst_path) > 4096:
        return dst_path

    if os.path.abspath(src_path) != os.path.abspath(dst_path):
        shutil.copy2(src_path, dst_path)
    return dst_path


def extract_audio_mp3_ffmpeg(src_path: str, dst_mp3: str, bitrate: str = "24k") -> str:
    """使用 ffmpeg 将视频/音频提取为 16kHz 单声道轻量 MP3，适合低带宽上传 Kaggle 云端 GPU 转录。"""
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"媒体文件不存在: {src_path}")
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        raise RuntimeError("未找到 ffmpeg 可执行文件，无法抽取音频。")
    os.makedirs(os.path.dirname(os.path.abspath(dst_mp3)), exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        src_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        str(bitrate or "24k"),
        "-f",
        "mp3",
        dst_mp3,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=120)
    if proc.returncode != 0 or not os.path.isfile(dst_mp3) or os.path.getsize(dst_mp3) < 512:
        raise RuntimeError(f"ffmpeg 提取音频失败: {(proc.stderr or '')[:300]}")
    return dst_mp3

