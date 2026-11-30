"""
web/backend/services/cli_runtime.py
核心职责：全站统一的本地智能体 CLI（Google Antigravity `agy` / OpenAI `codex`）二进制解析、
环境变量组装、动态真实模型拉取与缓存、统一模型名验证（避免失效旧模型名硬传报错）及指令构建模块。
"""

import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from fastapi import HTTPException

_AGY_MODELS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "items": [],
    "lookup": {},
}

_OPENAI_UPSTREAM_CACHE: Dict[Tuple[str, str, bool], Dict[str, Any]] = {}

_NON_CHAT_KINDS = {"image", "audio", "embedding", "embeddings", "tts", "whisper", "rerank"}

_FALLBACK_OPENAI_CLI_MODELS: List[Dict[str, str]] = [
    {"id": "gpt-4o", "slug": "gpt-4o", "label": "gpt-4o"},
    {"id": "gpt-4.1", "slug": "gpt-4.1", "label": "gpt-4.1"},
    {"id": "o3-mini", "slug": "o3-mini", "label": "o3-mini"},
]


def _should_bypass_proxy(url: str) -> bool:
    """内网 / 本机地址直连，避免被全局 HTTP 代理拦截"""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    if host.startswith("192.168.") or host.startswith("10."):
        return True
    if re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host):
        return True
    return False


def resolve_agy_bin() -> Optional[str]:
    agy_path = shutil.which("agy")
    if not agy_path and os.name == "nt":
        default_win = os.path.expandvars(r"%USERPROFILE%\AppData\Local\agy\bin\agy.exe")
        if os.path.isfile(default_win):
            agy_path = default_win
    return agy_path


def resolve_codex_bin() -> Optional[str]:
    codex_path = shutil.which("codex")
    if codex_path and os.name == "nt" and codex_path.lower().endswith(".ps1"):
        cand_cmd = codex_path[:-4] + ".cmd"
        if os.path.isfile(cand_cmd):
            return cand_cmd
    return codex_path


def build_cli_env(cfg: dict, extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["BROWSER"] = "false"
    env.pop("DISPLAY", None)

    proxy_url = (cfg.get("proxy_url") or "").strip()
    if proxy_url:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[key] = proxy_url

    if extra_env:
        env.update(extra_env)
    return env


def fetch_agy_models(
    cfg: dict,
    force_refresh: bool = False,
) -> Tuple[List[Dict[str, str]], Dict[str, str], Optional[str]]:
    """
    调用 `agy models` 读取当前真实可用模型列表，返回:
      (models_items=[{"slug": ..., "label": ...}], lookup_map={slug_or_label: display_name}, err_msg_or_None)
    """
    now_ts = time.time()
    if (not force_refresh) and _AGY_MODELS_CACHE["items"] and (now_ts - _AGY_MODELS_CACHE["ts"] < 600):
        return list(_AGY_MODELS_CACHE["items"]), dict(_AGY_MODELS_CACHE["lookup"]), None

    agy_path = resolve_agy_bin()
    if not agy_path:
        return [], {}, "未找到 agy CLI 可执行文件，请前往「智能体授权」确认安装"

    google_token = (cfg.get("google_access_token") or "").strip()
    extra = {"GOOGLE_OAUTH_ACCESS_TOKEN": google_token} if google_token else {}
    env = build_cli_env(cfg, extra)

    try:
        res = subprocess.run(
            [agy_path, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=15,
        )
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        combined = f"{stdout}\n{stderr}"

        if res.returncode != 0 or "Please sign in" in combined:
            err_msg = (
                "尚未完成 Google 账号登录认证，请前往「智能体授权」连接后再试"
                if "Please sign in" in combined
                else (stderr or stdout or f"agy models 返回错误码 {res.returncode}")
            )
            return [], {}, err_msg

        items: List[Dict[str, str]] = []
        lookup: Dict[str, str] = {}
        seen_slugs = set()

        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("fetching ") or line.lower().startswith("available"):
                continue
            if "\t" in line:
                slug, label = line.split("\t", 1)
                slug = slug.strip()
                label = label.strip() or slug
            else:
                parts = line.split(None, 1)
                slug = parts[0].strip()
                if not any(k in slug.lower() for k in ("gemini", "claude", "gpt")):
                    continue
                label = parts[1].strip() if len(parts) > 1 else slug
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            items.append({"id": slug, "slug": slug, "label": label})
            lookup[slug] = label
            lookup[label] = label

        if not items:
            return [], {}, f"未能解析出可用模型列表，原生输出: {stdout[:220]}"

        _AGY_MODELS_CACHE["ts"] = now_ts
        _AGY_MODELS_CACHE["items"] = list(items)
        _AGY_MODELS_CACHE["lookup"] = dict(lookup)
        return items, lookup, None
    except subprocess.TimeoutExpired:
        return [], {}, "拉取 agy 模型列表超时 (15s)，请检查代理或登录状态"
    except Exception as e:
        return [], {}, f"拉取 agy 模型异常: {e}"


def _parse_openai_model_item(obj: Dict[str, Any]) -> Dict[str, Any]:
    mid = str(obj.get("id") or "").strip()
    name = str(obj.get("name") or mid).strip()
    kind = str(obj.get("kind") or "chat").strip().lower()
    provider = str(obj.get("owned_by") or "default").strip() or "default"

    raw_mods = obj.get("input_modalities")
    input_modalities = (
        [str(x).strip().lower() for x in raw_mods if str(x).strip()]
        if isinstance(raw_mods, list)
        else []
    )

    if isinstance(obj.get("supports_images"), bool):
        supports_images: Optional[bool] = obj["supports_images"]
    elif input_modalities:
        supports_images = "image" in input_modalities
    else:
        supports_images = None

    if isinstance(obj.get("supports_video"), bool):
        supports_video = obj["supports_video"]
    else:
        supports_video = "video" in input_modalities

    credits = str(obj.get("credits") or "").strip()
    try:
        max_input_tokens = int(obj.get("max_input_tokens") or 0)
    except Exception:
        max_input_tokens = 0
    is_default = bool(obj.get("is_default"))

    cap_parts: List[str] = []
    if supports_images is True and supports_video:
        cap_parts.append("识图+视频")
    elif supports_images is True:
        cap_parts.append("识图")
    elif supports_images is False:
        cap_parts.append("纯文本")
    if credits:
        cap_parts.append(credits)

    label = f"{name} [{' · '.join(cap_parts)}]" if cap_parts else (f"{name} ({mid})" if name != mid else mid)

    return {
        "id": mid,
        "slug": mid,
        "name": name,
        "provider": provider,
        "label": label,
        "kind": kind,
        "input_modalities": input_modalities,
        "supports_images": supports_images,
        "supports_video": supports_video,
        "credits": credits,
        "max_input_tokens": max_input_tokens,
        "is_default": is_default,
    }


def fetch_openai_upstream_models(
    cfg: dict,
    base_url_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
    force_refresh: bool = False,
    chat_only: bool = True,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """查询 OpenAI 兼容上游 /v1/models 真实列表，并解析识图/视频/上下文/倍率元数据"""
    openai_key = (
        (api_key_override or "").strip()
        or (cfg.get("openai_api_key") or "").strip()
        or (cfg.get("openai_access_token") or "").strip()
    )
    if openai_key.startswith("CLI_OAUTH:"):
        openai_key = openai_key.replace("CLI_OAUTH:", "").strip()
    base_url = ((base_url_override or "").strip() or (cfg.get("openai_base_url") or "https://api.openai.com/v1").strip()).rstrip("/")
    if not openai_key:
        return [], "未配置 OpenAI API Key"

    cache_key = (base_url, openai_key, bool(chat_only))
    now_ts = time.time()
    cached = _OPENAI_UPSTREAM_CACHE.get(cache_key)
    if not force_refresh and cached and (now_ts - cached.get("ts", 0)) < 120 and cached.get("items"):
        return list(cached["items"]), None

    try:
        headers = {"Authorization": f"Bearer {openai_key}"}
        proxies = None
        proxy_url = (cfg.get("proxy_url") or "").strip()
        if proxy_url and not _should_bypass_proxy(base_url):
            proxies = {"http": proxy_url, "https": proxy_url}
        resp = requests.get(f"{base_url}/models", headers=headers, timeout=10, proxies=proxies)
        if resp.status_code != 200:
            return [], f"上游 /models 返回状态 {resp.status_code}: {resp.text[:160]}"
        data = resp.json()
        raw_objs = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])

        items: List[Dict[str, Any]] = []
        seen = set()
        for obj in raw_objs or []:
            if not isinstance(obj, dict) or not obj.get("id"):
                continue
            mid = str(obj["id"]).strip()
            if not mid or mid in seen:
                continue
            parsed = _parse_openai_model_item(obj)
            if chat_only and parsed["kind"] in _NON_CHAT_KINDS:
                continue
            seen.add(mid)
            items.append(parsed)

        if not items:
            return [], "上游 /models 返回列表为空"

        # 按服务商归组排序，同服务商内把支持识图的对话模型排在前面
        items.sort(
            key=lambda x: (
                str(x.get("provider") or "default").lower(),
                0 if x.get("supports_images") is True else (1 if x.get("supports_images") is None else 2),
            )
        )
        _OPENAI_UPSTREAM_CACHE[cache_key] = {"ts": now_ts, "items": list(items)}
        return items, None
    except Exception as e:
        return [], f"请求上游模型列表失败: {e}"


def fetch_openai_cli_models(cfg: dict) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """查询 OpenAI 兼容接口可用模型列表，若无 Key 则返回参考列表。"""
    openai_key = (cfg.get("openai_api_key") or "").strip() or (cfg.get("openai_access_token") or "").strip()
    if openai_key.startswith("CLI_OAUTH:"):
        openai_key = openai_key.replace("CLI_OAUTH:", "").strip()
    if not openai_key:
        return list(_FALLBACK_OPENAI_CLI_MODELS), "未配置 OpenAI API Key / Access Token，已返回常用参考列表"

    items, err = fetch_openai_upstream_models(cfg, force_refresh=True, chat_only=True)
    if items:
        return items, None
    return [], err or "获取 OpenAI 模型列表失败"


def select_cli_agent(cfg: dict) -> Tuple[str, str, Optional[str], Dict[str, str]]:
    """
    统一选择执行本地任务的 CLI 工具及模型：
    返回 (agent_cmd ['agy'|'codex'], bin_path, model_arg_or_None, extra_env)
    """
    provider = (cfg.get("cli_provider") or "auto").strip().lower()
    if provider not in {"auto", "agy", "codex"}:
        provider = "auto"

    google_token = (cfg.get("google_access_token") or "").strip()
    openai_token = (cfg.get("openai_access_token") or "").strip()
    agy_path = resolve_agy_bin()
    codex_path = resolve_codex_bin()

    use_agy = False
    if provider == "agy":
        if not agy_path:
            raise HTTPException(status_code=400, detail="系统设置已锁定 CLI 为 Google (agy)，但未检测到 agy 命令。")
        use_agy = True
    elif provider == "codex":
        if not codex_path:
            raise HTTPException(status_code=400, detail="系统设置已锁定 CLI 为 OpenAI (codex)，但未检测到 codex 命令。")
        use_agy = False
    else:
        if agy_path and (google_token or not codex_path):
            use_agy = True
        elif codex_path and (openai_token or not agy_path):
            use_agy = False
        elif agy_path:
            use_agy = True
        elif codex_path:
            use_agy = False
        else:
            raise HTTPException(
                status_code=400,
                detail="未检测到可用的本地 CLI 智能体（agy / codex），请前往「智能体授权」或「系统设置」配置。",
            )

    if use_agy:
        extra = {"GOOGLE_OAUTH_ACCESS_TOKEN": google_token} if google_token else {}
        _, lookup, _ = fetch_agy_models(cfg)
        configured = (cfg.get("google_model") or "").strip()
        model_arg: Optional[str] = None
        if lookup:
            if configured and configured in lookup:
                model_arg = lookup[configured]
        elif configured and not configured.startswith("gemini-3.5-flash"):
            model_arg = configured
        return "agy", agy_path, model_arg, extra

    extra = {"OPENAI_API_KEY": openai_token} if openai_token else {}
    openai_model = (cfg.get("openai_model") or "").strip() or None
    return "codex", codex_path, openai_model, extra


def build_cli_prompt_cmd(
    agent_cmd: str,
    bin_path: str,
    model_arg: Optional[str],
    prompt_text: str,
    root_dir: str,
) -> List[str]:
    if agent_cmd == "agy":
        cmd = [
            bin_path,
            "--verbose",
            "--dangerously-skip-permissions",
            "--add-dir",
            root_dir,
        ]
        if model_arg:
            cmd.extend(["--model", model_arg])
        cmd.extend(["-p", prompt_text])
        return cmd

    cmd = [bin_path, "--dangerously-bypass-approvals-and-sandbox"]
    if model_arg:
        cmd.extend(["--model", model_arg])
    cmd.extend(["-p", prompt_text])
    return cmd
