"""
web/backend/services/cli_runtime.py
核心职责：全站统一的本地智能体 CLI（Google Antigravity `agy` / OpenAI `codex`）二进制解析、
环境变量组装、动态真实模型拉取与缓存、统一模型名验证（避免失效旧模型名硬传报错）及指令构建模块。
"""

import os
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import HTTPException

_AGY_MODELS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "items": [],
    "lookup": {},
}

_FALLBACK_OPENAI_CLI_MODELS: List[Dict[str, str]] = [
    {"id": "gpt-4o", "slug": "gpt-4o", "label": "gpt-4o"},
    {"id": "gpt-4.1", "slug": "gpt-4.1", "label": "gpt-4.1"},
    {"id": "o3-mini", "slug": "o3-mini", "label": "o3-mini"},
]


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


def fetch_openai_cli_models(cfg: dict) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """查询 OpenAI 兼容接口可用模型列表，若无 Key 则提示错误。"""
    openai_key = (cfg.get("openai_api_key") or "").strip() or (cfg.get("openai_access_token") or "").strip()
    if openai_key.startswith("CLI_OAUTH:"):
        openai_key = openai_key.replace("CLI_OAUTH:", "").strip()
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").strip().rstrip("/")
    if not openai_key:
        return list(_FALLBACK_OPENAI_CLI_MODELS), "未配置 OpenAI API Key / Access Token，已返回常用参考列表"

    try:
        headers = {"Authorization": f"Bearer {openai_key}"}
        proxies = None
        proxy_url = (cfg.get("proxy_url") or "").strip()
        if proxy_url:
            proxies = {"http": proxy_url, "https": proxy_url}
        resp = requests.get(f"{base_url}/models", headers=headers, timeout=8, proxies=proxies)
        if resp.status_code != 200:
            return [], f"OpenAI /models 返回状态 {resp.status_code}: {resp.text[:160]}"
        data = resp.json()
        raw_objs = data.get("data") if isinstance(data, dict) else []
        items: List[Dict[str, str]] = []
        seen = set()
        for obj in raw_objs or []:
            if isinstance(obj, dict) and obj.get("id"):
                mid = str(obj["id"]).strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    items.append({"id": mid, "slug": mid, "label": mid})
        if not items:
            return list(_FALLBACK_OPENAI_CLI_MODELS), None
        return items, None
    except Exception as e:
        return [], f"请求 OpenAI 模型列表失败: {e}"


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
