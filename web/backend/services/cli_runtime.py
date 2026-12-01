"""
web/backend/services/cli_runtime.py
核心职责：全站统一的本地智能体 CLI（Google Antigravity `agy` / OpenAI `codex`）二进制解析、
环境变量组装、动态真实模型拉取与缓存、统一模型名验证（避免失效旧模型名硬传报错）、
`--help` 动态参数能力探测与升级后兼容性自检，以及指令构建模块。
"""

import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests
from fastapi import HTTPException

_AGY_MODELS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "items": [],
    "lookup": {},
}

_CLI_CAPS_CACHE: Dict[Tuple[str, float, str], Dict[str, Any]] = {}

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


def _cmd_prefix(bin_path: str) -> List[str]:
    """统一封装 Windows .ps1 与普通可执行程序的启动前缀"""
    if os.name == "nt" and bin_path.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", bin_path]
    return [bin_path]


def clear_cli_caps_cache(bin_path: Optional[str] = None) -> None:
    """清空 CLI --help 能力探测缓存（可按二进制路径精准清理）"""
    if not bin_path:
        _CLI_CAPS_CACHE.clear()
        return
    norm = os.path.normcase(bin_path)
    for k in [key for key in _CLI_CAPS_CACHE if os.path.normcase(key[0]) == norm]:
        _CLI_CAPS_CACHE.pop(k, None)


def _parse_help_capabilities(raw_help: str, parse_subcommands: bool = True) -> Tuple[Set[str], Set[str]]:
    """从 `--help` 输出解析支持的参数 flag 集合及顶层子命令集合"""
    flags: Set[str] = set()
    subcommands: Set[str] = set()
    in_commands_block = False

    for line in (raw_help or "").splitlines():
        stripped = line.strip()
        if not stripped:
            if in_commands_block and not line.startswith(" "):
                in_commands_block = False
            continue

        if parse_subcommands:
            low = stripped.lower()
            if low in ("commands:", "available subcommands:", "subcommands:"):
                in_commands_block = True
                continue
            if in_commands_block:
                if line[0] not in (" ", "\t") or low.startswith(("arguments:", "options:", "flags:", "usage:")):
                    in_commands_block = False
                else:
                    m_sub = re.match(r"^\s+([a-z][a-z0-9-]*)\s{2,}", line)
                    if m_sub:
                        subcommands.add(m_sub.group(1))

        # 提取行首定义区中的短参数与长参数（例如 "  -m, --model <MODEL>" 或 "  --add-dir ..."）
        if re.match(r"^\s+-[a-zA-Z0-9-]", line):
            head_part = re.split(r"\s{2,}", stripped, maxsplit=1)[0]
            for tok in re.findall(r"(?<![A-Za-z0-9-])(--[a-zA-Z0-9][a-zA-Z0-9-]*|-[a-zA-Z])(?=[,\s=<\[]|$)", head_part):
                flags.add(tok)

    return flags, subcommands


def probe_cli_capabilities(bin_path: str, subcommand: str = "", force_refresh: bool = False) -> Dict[str, Any]:
    """探测 CLI 当前版本支持的 --help 参数与子命令，并按 (路径, mtime, 子命令) 缓存"""
    try:
        mtime = os.path.getmtime(bin_path) if os.path.isfile(bin_path) else 0.0
    except Exception:
        mtime = 0.0

    cache_key = (bin_path, mtime, subcommand)
    if not force_refresh and cache_key in _CLI_CAPS_CACHE:
        return _CLI_CAPS_CACHE[cache_key]

    cmd = [*_cmd_prefix(bin_path), *([subcommand] if subcommand else []), "--help"]
    raw_help = ""
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        raw_help = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    except Exception:
        raw_help = ""

    flags, subcommands = _parse_help_capabilities(raw_help, parse_subcommands=(not subcommand))
    caps = {
        "ok": bool(flags),
        "flags": flags,
        "subcommands": subcommands,
        "raw_help": raw_help,
    }
    if flags:
        _CLI_CAPS_CACHE[cache_key] = caps
    return caps


def _pick_supported_flag(
    caps: Dict[str, Any],
    candidates: List[str],
    fallback_first: bool = True,
) -> Optional[str]:
    """按候选顺序挑选当前 CLI 支持的参数名；若未探测成功则按 fallback_first 回退"""
    if caps.get("ok"):
        flags = caps.get("flags") or set()
        for cand in candidates:
            if cand in flags:
                return cand
        return None
    return candidates[0] if (fallback_first and candidates) else None


def build_cli_prompt_cmd(
    agent_cmd: str,
    bin_path: str,
    model_arg: Optional[str],
    prompt_text: str,
    root_dir: str,
    output_format: Optional[str] = None,
) -> List[str]:
    prefix = _cmd_prefix(bin_path)

    if agent_cmd == "agy":
        caps = probe_cli_capabilities(bin_path)
        cmd = list(prefix)
        perm_flag = _pick_supported_flag(caps, ["--dangerously-skip-permissions"])
        if perm_flag:
            cmd.append(perm_flag)
        if root_dir:
            dir_flag = _pick_supported_flag(caps, ["--add-dir"])
            if dir_flag:
                cmd.extend([dir_flag, root_dir])
        if output_format:
            fmt_flag = _pick_supported_flag(caps, ["--output-format"])
            if fmt_flag:
                cmd.extend([fmt_flag, output_format])
        if model_arg:
            model_flag = _pick_supported_flag(caps, ["--model", "-m"])
            if model_flag:
                cmd.extend([model_flag, model_arg])

        prompt_flag = _pick_supported_flag(caps, ["-p", "--print", "--prompt"])
        if caps.get("ok") and not prompt_flag:
            raise RuntimeError("agy CLI 参数不兼容：--help 中未找到 -p/--print/--prompt，请检查 agy 版本")
        cmd.extend([prompt_flag or "-p", prompt_text])
        return cmd

    # OpenAI codex CLI：新版优先使用 `codex exec ... [PROMPT]` 非交互子命令
    top_caps = probe_cli_capabilities(bin_path)
    if "exec" in (top_caps.get("subcommands") or set()):
        exec_caps = probe_cli_capabilities(bin_path, subcommand="exec")
        cmd = [*prefix, "exec"]
        perm_flag = _pick_supported_flag(exec_caps, ["--dangerously-bypass-approvals-and-sandbox"])
        if perm_flag:
            cmd.append(perm_flag)
        if root_dir:
            dir_flag = _pick_supported_flag(exec_caps, ["--add-dir"])
            if dir_flag:
                cmd.extend([dir_flag, root_dir])
        git_flag = _pick_supported_flag(exec_caps, ["--skip-git-repo-check"])
        if git_flag:
            cmd.append(git_flag)
        if model_arg:
            model_flag = _pick_supported_flag(exec_caps, ["--model", "-m"])
            if model_flag:
                cmd.extend([model_flag, model_arg])
        cmd.append(prompt_text)
        return cmd

    cmd = list(prefix)
    perm_flag = _pick_supported_flag(top_caps, ["--dangerously-bypass-approvals-and-sandbox"])
    if perm_flag:
        cmd.append(perm_flag)
    if model_arg:
        model_flag = _pick_supported_flag(top_caps, ["--model", "-m"])
        if model_flag:
            cmd.extend([model_flag, model_arg])
    cmd.extend(["-p", prompt_text])
    return cmd


def verify_cli_compatibility(provider: str, cfg: Optional[dict] = None) -> Dict[str, Any]:
    """升级或诊断后校验指定 CLI 的 --help 参数与模型拉取兼容性"""
    provider_norm = (provider or "").strip().lower()
    is_google = provider_norm in ("google", "agy")
    agent_cmd = "agy" if is_google else "codex"
    bin_path = resolve_agy_bin() if is_google else resolve_codex_bin()

    if not bin_path:
        return {
            "ok": False,
            "provider": provider_norm,
            "agent_cmd": agent_cmd,
            "bin_path": "",
            "flags": [],
            "models_count": 0,
            "summary": f"未检测到 {agent_cmd} 可执行文件",
        }

    clear_cli_caps_cache(bin_path)
    subcmd = ""
    top_caps = probe_cli_capabilities(bin_path, force_refresh=True)
    if agent_cmd == "codex" and "exec" in (top_caps.get("subcommands") or set()):
        subcmd = "exec"
    target_caps = probe_cli_capabilities(bin_path, subcommand=subcmd, force_refresh=True) if subcmd else top_caps

    try:
        sample_cmd = build_cli_prompt_cmd(
            agent_cmd,
            bin_path,
            "sample-model",
            "ping",
            os.getcwd(),
            output_format="text" if agent_cmd == "agy" else None,
        )
    except Exception as exc:
        return {
            "ok": False,
            "provider": provider_norm,
            "agent_cmd": agent_cmd,
            "bin_path": bin_path,
            "flags": [],
            "models_count": 0,
            "summary": f"{agent_cmd} 兼容性自检失败: {exc}",
        }

    probed_flags = target_caps.get("flags") or set()
    emitted_flags = [
        tok for tok in sample_cmd[1:]
        if tok.startswith("-") and tok not in ("sample-model", "ping", "text", os.getcwd())
    ]
    missing = [fl for fl in emitted_flags if probed_flags and fl not in probed_flags]

    models_count = 0
    model_warn = ""
    if is_google:
        try:
            models, _, err = fetch_agy_models(cfg or {}, force_refresh=True)
            models_count = len(models or [])
            if err:
                model_warn = f"（模型拉取提示: {err}）"
        except Exception as exc:
            model_warn = f"（模型拉取异常: {exc}）"

    ok = bool(target_caps.get("ok")) and not missing
    sub_hint = f" {subcmd}" if subcmd else ""
    if ok:
        extra_m = f"，可用模型 {models_count} 个" if is_google else ""
        summary = f"{agent_cmd}{sub_hint} 兼容校验通过（参数: {' '.join(emitted_flags)}{extra_m}）{model_warn}"
    else:
        summary = f"{agent_cmd}{sub_hint} 存在不兼容参数: {missing or '无法解析 --help'}{model_warn}"

    return {
        "ok": ok,
        "provider": provider_norm,
        "agent_cmd": agent_cmd,
        "bin_path": bin_path,
        "flags": emitted_flags,
        "models_count": models_count,
        "summary": summary,
    }
