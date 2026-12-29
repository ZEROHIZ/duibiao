"""
web/backend/services/story_ai.py
核心职责：爆款框架与母题素材工坊的双引擎（OpenAI 兼容接口 / 本地智能体 CLI）多模态分析与剧本生成服务。
主要功能：
1. extract_framework_pipeline()：支持纯文本、多图或 6 合 1 关键帧拼图（单批最多 10 张，超 10 张自动分批看图后汇总），完成去噪、槽位骨架抽离与大类/驱动自动归类；当首选 agy CLI 遇到登录或代理异常时自动降级到已配置的 HTTP 第三方 OpenAI 兼容 API（含坏代理直连重试）。
2. organize_material_with_ai()：支持将外部语料按指定大类（故事/商业/知识/锐评/自定义）浓缩为因果种子，或拆解为「1 条抽象母题 + N 条可复用细节」。
3. brainstorm_story_seeds_with_ai()：结合大类规范、驱动标签与框架结构，批量生成原创种子或抽象母题模具。
4. fuse_outline_with_ai() & generate_script_with_ai()：融合母题/细节/种子大纲，并扩写为「纯对白故事剧本」「AI 漫剧分镜剧本」或「口播干货逐字稿」。
"""

import base64
import json
import mimetypes
import os
import re
import subprocess
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

try:
    from web.backend.services.cli_runtime import (
        build_cli_env,
        build_cli_prompt_cmd,
        fetch_agy_models,
        fetch_openai_upstream_models,
        resolve_agy_bin,
        resolve_codex_bin,
        select_cli_agent,
    )
    from web.backend.services.motif_rules_store import (
        format_evergreen_criteria_for_prompt,
        get_motif_rules,
    )
    from web.backend.services.prompt_store import (
        DEFAULT_CLASSIFY_MOTIF_ROUTE_PROMPT,
        DEFAULT_EXTRACT_DETAILS_GATE_PROMPT,
        get_prompt,
    )
    from web.backend.services.studio_taxonomy import (
        BUILTIN_DOMAINS,
        build_domain_prompt_context,
        normalize_motif_schema,
    )
except ImportError:
    from services.cli_runtime import (
        build_cli_env,
        build_cli_prompt_cmd,
        fetch_agy_models,
        fetch_openai_upstream_models,
        resolve_agy_bin,
        resolve_codex_bin,
        select_cli_agent,
    )
    from services.motif_rules_store import (
        format_evergreen_criteria_for_prompt,
        get_motif_rules,
    )
    from services.prompt_store import (
        DEFAULT_CLASSIFY_MOTIF_ROUTE_PROMPT,
        DEFAULT_EXTRACT_DETAILS_GATE_PROMPT,
        get_prompt,
    )
    from services.studio_taxonomy import (
        BUILTIN_DOMAINS,
        build_domain_prompt_context,
        normalize_motif_schema,
    )

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
TMP_DIR = os.path.join(ROOT_DIR, "data", "tmp")

MAX_IMAGES_PER_CALL = 10

USE_CASE_PRESETS = [
    "情感故事",
    "亲情治愈",
    "口播教程",
    "职场逆袭",
    "科普干货",
    "悬疑反转",
    "人间观察",
    "正能量剧情",
    "AI漫剧",
    "好物带货",
]


def list_available_engines(cfg: dict, force_refresh: bool = False) -> Dict[str, Any]:
    """探测当前可用的本地 CLI (agy / codex) 与 OpenAI API 引擎及可选模型清单"""
    agy_path = resolve_agy_bin()
    codex_path = resolve_codex_bin()
    has_openai = bool((cfg.get("openai_api_key") or "").strip())

    engines: List[Dict[str, Any]] = []

    # 1. Google Antigravity CLI (agy)
    google_default = (cfg.get("google_model") or "").strip()
    agy_models: List[Dict[str, str]] = []
    agy_err = None
    if agy_path:
        items, lookup, err = fetch_agy_models(cfg, force_refresh=force_refresh)
        agy_err = err
        agy_models = [{"id": it.get("slug") or it.get("label"), "label": it.get("label") or it.get("slug")} for it in (items or [])]
        if not agy_models and google_default:
            agy_models = [{"id": google_default, "label": google_default}]
        if google_default and google_default in lookup:
            google_default_id = google_default
        elif agy_models:
            google_default_id = agy_models[0]["id"]
        else:
            google_default_id = google_default
    else:
        google_default_id = google_default
    engines.append(
        {
            "id": "agy",
            "label": "本地 CLI · Google Antigravity (agy)" + (" ✓" if agy_path else " (未安装)"),
            "available": bool(agy_path),
            "default_model": google_default_id,
            "models": agy_models,
            "note": agy_err or "",
        }
    )

    # 2. OpenAI Codex CLI (codex)
    codex_default = (cfg.get("openai_model") or "gpt-4o").strip()
    codex_models = []
    seen_cm = set()
    for m in [codex_default, "gpt-4o", "gpt-4.1", "o3-mini"]:
        if m and m not in seen_cm:
            seen_cm.add(m)
            codex_models.append({"id": m, "label": m})
    engines.append(
        {
            "id": "codex",
            "label": "本地 CLI · OpenAI Codex (codex)" + (" ✓" if codex_path else " (未安装)"),
            "available": bool(codex_path),
            "default_model": codex_default,
            "models": codex_models,
            "note": "",
        }
    )

    # 3. OpenAI 兼容 HTTP API（直接拉取上游真实 /v1/models 与识图能力标签）
    openai_default_cfg = (cfg.get("openai_model_name") or "").strip()
    openai_base = (cfg.get("openai_base_url") or "").strip()
    openai_models: List[Dict[str, Any]] = []
    openai_note = openai_base if has_openai else ""
    openai_default_id = openai_default_cfg or "auto"

    if has_openai:
        upstream_items, upstream_err = fetch_openai_upstream_models(cfg, force_refresh=force_refresh, chat_only=True)
        if upstream_items:
            openai_models = upstream_items
            upstream_ids = {m["id"] for m in upstream_items}
            if openai_default_cfg and openai_default_cfg in upstream_ids:
                openai_default_id = openai_default_cfg
            else:
                def_item = next(
                    (m for m in upstream_items if m.get("is_default")),
                    next((m for m in upstream_items if m.get("supports_images") is True), upstream_items[0]),
                )
                openai_default_id = def_item["id"]
        else:
            openai_models = [
                {
                    "id": openai_default_id,
                    "label": openai_default_id,
                    "supports_images": None,
                    "supports_video": False,
                }
            ]
            if upstream_err:
                openai_note = upstream_err

    engines.append(
        {
            "id": "openai",
            "label": "HTTP API · OpenAI 兼容接口" + (" ✓" if has_openai else " (未配置 Key)"),
            "available": has_openai,
            "default_model": openai_default_id,
            "models": openai_models,
            "note": openai_note,
        }
    )

    if agy_path:
        default_engine = "agy"
    elif codex_path:
        default_engine = "codex"
    elif has_openai:
        default_engine = "openai"
    else:
        default_engine = "agy"

    return {
        "default_engine": default_engine,
        "engines": engines,
    }


def resolve_engine(preferred: Optional[str], cfg: dict) -> str:
    """根据用户偏好与当前配置解析可用 AI 引擎 ('agy' | 'codex' | 'openai')"""
    pref = (preferred or "auto").strip().lower()
    agy_path = resolve_agy_bin()
    codex_path = resolve_codex_bin()
    has_openai = bool((cfg.get("openai_api_key") or "").strip())

    if pref == "agy":
        if not agy_path:
            raise RuntimeError("未检测到本地 agy CLI，请前往「智能体授权」确认安装。")
        return "agy"
    if pref == "codex":
        if not codex_path:
            raise RuntimeError("未检测到本地 codex CLI，请前往「智能体授权」确认安装。")
        return "codex"
    if pref == "openai":
        if not has_openai:
            raise RuntimeError("已选择 OpenAI 接口引擎，但系统设置中未填写 OpenAI API Key。")
        return "openai"
    if pref == "cli":
        cmd, _, _, _ = select_cli_agent(cfg)
        return cmd

    # auto：优先本地已安装的稳定 CLI (agy -> codex)，最后回退 OpenAI API
    if agy_path:
        return "agy"
    if codex_path:
        return "codex"
    if has_openai:
        return "openai"
    raise RuntimeError("未检测到可用的本地 CLI (agy / codex) 或 OpenAI API Key，请先配置。")


def _extract_json_block(raw_text: str) -> Dict[str, Any]:
    """从模型响应文本中健壮提取 JSON 对象"""
    text = (raw_text or "").strip()
    if not text:
        raise RuntimeError("AI 未返回有效内容。")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    m_code = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if m_code:
        try:
            parsed = json.loads(m_code.group(1).strip())
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    raise RuntimeError(f"无法将 AI 输出解析为结构化 JSON，原始片段: {text[:240]}")


def _encode_image_data_url(image_path: str) -> str:
    mime, _ = mimetypes.guess_type(image_path)
    mime = mime or "image/jpeg"
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


class AgyAuthOrProxyError(RuntimeError):
    """表示 agy CLI 因登录鉴权失效、代理异常或网络超时无法完成调用，可触发 HTTP API 自动降级。"""


_AGY_AUTH_OR_PROXY_PATTERNS = (
    "please sign in",
    "not logged in",
    "sign in",
    "login required",
    "unauthenticated",
    "unauthorized",
    "invalid_grant",
    "token expired",
    "oauth",
    "authentication",
    "尚未完成 google 账号登录",
    "尚未登录",
    "未登录",
    "账号登录",
    "认证失败",
    "status 401",
    "status 403",
    "http 401",
    "http 403",
    "(401)",
    "(403)",
    "code=401",
    "code=403",
    "proxy",
    "proxyconnect",
    "socks",
    "dial tcp",
    "connection refused",
    "connection reset",
    "econnrefused",
    "econnreset",
    "etimedout",
    "timed out",
    "timeout",
    "context deadline exceeded",
    "tls",
    "ssl",
    "handshake",
    "certificate",
    "eof",
    "no such host",
    "network is unreachable",
    "could not connect",
    "failed to connect",
    "fetch failed",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "代理",
    "拉取 agy 模型列表超时",
)


def is_agy_auth_or_proxy_error(err: Any) -> bool:
    """判定错误是否属于 AGY 登录/鉴权或代理/网络/超时类异常。"""
    if isinstance(err, (AgyAuthOrProxyError, subprocess.TimeoutExpired)):
        return True
    msg = str(err or "").lower()
    if not msg:
        return False
    return any(pat in msg for pat in _AGY_AUTH_OR_PROXY_PATTERNS)


def has_http_api_fallback(cfg: dict) -> bool:
    """判断系统设置是否已配置可用的 HTTP 第三方 OpenAI 兼容 API Key。"""
    return bool((cfg.get("openai_api_key") or "").strip())


def resolve_openai_fallback_model(cfg: dict, need_images: bool = False) -> str:
    """解析降级到 HTTP 第三方 API 时使用的模型名（绝不沿用 AGY 模型名）。"""
    configured = (cfg.get("openai_model_name") or "").strip()
    if configured:
        return configured
    try:
        items, _ = fetch_openai_upstream_models(cfg, force_refresh=False, chat_only=True)
    except Exception:
        items = []
    if items:
        if need_images:
            img_item = next((m for m in items if m.get("supports_images") is True), None)
            if img_item and img_item.get("id"):
                return str(img_item["id"])
        def_item = next((m for m in items if m.get("is_default")), None)
        if def_item and def_item.get("id"):
            return str(def_item["id"])
        if items[0].get("id"):
            return str(items[0]["id"])
    return "gpt-4o"


def _post_openai(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: int,
    proxies: Optional[Dict[str, str]],
):
    """发送 OpenAI 兼容请求；若命中坏代理错误则自动绕过代理直连重试一次。"""
    try:
        return requests.post(url, headers=headers, json=payload, timeout=timeout, proxies=proxies)
    except requests.exceptions.RequestException as exc:
        if proxies and (isinstance(exc, requests.exceptions.ProxyError) or "proxy" in str(exc).lower()):
            sess = requests.Session()
            sess.trust_env = False
            try:
                return sess.post(url, headers=headers, json=payload, timeout=timeout)
            finally:
                sess.close()
        raise


def _call_openai(
    cfg: dict,
    system_prompt: str,
    user_text: str,
    image_paths: Optional[List[str]] = None,
    expect_json: bool = True,
    timeout: int = 180,
    model_override: Optional[str] = None,
) -> str:
    """调用 OpenAI 兼容 /chat/completions 接口（支持最多 10 张图片多模态输入）"""
    api_key = (cfg.get("openai_api_key") or "").strip()
    if not api_key:
        raise RuntimeError("未配置 OpenAI API Key，请前往「系统设置」配置。")
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").strip().rstrip("/")
    model_name = (model_override or cfg.get("openai_model_name") or "gpt-4o").strip()
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)][:MAX_IMAGES_PER_CALL]
    if valid_imgs:
        content: Any = [{"type": "text", "text": user_text}]
        for img_p in valid_imgs:
            content.append({"type": "image_url", "image_url": {"url": _encode_image_data_url(img_p)}})
    else:
        content = user_text

    payload: Dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ],
        "temperature": 0.55,
    }
    if expect_json and not valid_imgs:
        payload["response_format"] = {"type": "json_object"}

    proxies = None
    proxy_url = (cfg.get("proxy_url") or "").strip()
    if proxy_url and not any(h in url for h in ("127.0.0.1", "localhost", "192.168.", "10.")):
        proxies = {"http": proxy_url, "https": proxy_url}

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    resp = _post_openai(url, headers, payload, timeout, proxies)
    if resp.status_code != 200 and "response_format" in payload:
        # 部分中转站/多模态模型不支持 response_format，去掉后重试一次
        payload.pop("response_format", None)
        resp = _post_openai(url, headers, payload, timeout, proxies)

    if resp.status_code != 200:
        raise RuntimeError(f"OpenAI 接口请求失败 ({resp.status_code}): {resp.text[:260]}")

    data = resp.json()
    try:
        return str(data["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        raise RuntimeError(f"OpenAI 返回结构异常: {e} | {str(data)[:220]}")


def _call_cli(
    cfg: dict,
    prompt_text: str,
    image_paths: Optional[List[str]] = None,
    out_ext: str = "json",
    timeout: int = 300,
    engine_cmd: Optional[str] = None,
    model_override: Optional[str] = None,
    max_images: Optional[int] = MAX_IMAGES_PER_CALL,
) -> str:
    """调用本地 CLI 智能体（agy / codex）并将产出写入绝对路径临时文件"""
    os.makedirs(TMP_DIR, exist_ok=True)
    out_file = os.path.join(TMP_DIR, f"story_studio_{uuid.uuid4().hex[:10]}.{out_ext}").replace("\\", "/")

    if engine_cmd == "agy":
        bin_path = resolve_agy_bin()
        if not bin_path:
            raise RuntimeError("未检测到本地 agy CLI 可执行文件。")
        google_token = (cfg.get("google_access_token") or "").strip()
        extra_env = {"GOOGLE_OAUTH_ACCESS_TOKEN": google_token} if google_token else {}
        _, lookup, agy_err = fetch_agy_models(cfg)
        if agy_err and is_agy_auth_or_proxy_error(agy_err):
            raise AgyAuthOrProxyError(f"agy 前置检测失败（登录/代理异常）: {agy_err}")
        desired = (model_override or cfg.get("google_model") or "").strip()
        if desired and lookup and desired in lookup:
            model_arg = lookup[desired]
        else:
            model_arg = desired or None
        agent_cmd = "agy"
    elif engine_cmd == "codex":
        bin_path = resolve_codex_bin()
        if not bin_path:
            raise RuntimeError("未检测到本地 codex CLI 可执行文件。")
        openai_token = (cfg.get("openai_access_token") or "").strip()
        extra_env = {"OPENAI_API_KEY": openai_token} if openai_token else {}
        model_arg = (model_override or cfg.get("openai_model") or "").strip() or None
        agent_cmd = "codex"
    else:
        agent_cmd, bin_path, model_arg, extra_env = select_cli_agent(cfg)
        if agent_cmd == "agy":
            _, _, agy_err = fetch_agy_models(cfg)
            if agy_err and is_agy_auth_or_proxy_error(agy_err):
                raise AgyAuthOrProxyError(f"agy 前置检测失败（登录/代理异常）: {agy_err}")
        if model_override and model_override.strip():
            model_arg = model_override.strip()
    env = build_cli_env(cfg, extra_env)

    all_valid_imgs = [os.path.abspath(p).replace("\\", "/") for p in (image_paths or []) if p and os.path.isfile(p)]
    valid_imgs = all_valid_imgs if max_images is None else all_valid_imgs[:max_images]
    img_block = ""
    if valid_imgs:
        img_lines = "\n".join(f"- {p}" for p in valid_imgs)
        batch_hint = (
            "\n（如拼图数量较多，你可在当前同一次会话中按顺序分批读取全部图片文件后再做整体汇总。）"
            if len(valid_imgs) > MAX_IMAGES_PER_CALL
            else ""
        )
        img_block = (
            f"\n\n【需要一并查看的本地图片绝对路径（共 {len(valid_imgs)} 张）】\n{img_lines}\n"
            f"请读取并观察这些图片中的人物、视角、字幕、情绪和画面反差。{batch_hint}"
        )

    full_prompt = (
        f"{prompt_text}{img_block}\n\n"
        f"【输出落盘要求】\n"
        f"请将最终结果完整写入以下绝对路径文件：`{out_file}`。\n"
        f"如果文件扩展名是 `.json`，文件内容必须是合法纯 JSON（不要包含解释废话）。写完后在回复末尾简短确认即可。"
    )

    prompt_file = ""
    cli_prompt_arg = full_prompt
    if len(full_prompt) > 12000:
        # 避免超长文案或大量图片路径触发 Windows CreateProcess 命令行长度限制
        prompt_file = os.path.join(TMP_DIR, f"story_prompt_{uuid.uuid4().hex[:10]}.txt").replace("\\", "/")
        with open(prompt_file, "w", encoding="utf-8") as pf:
            pf.write(full_prompt)
        cli_prompt_arg = (
            f"请完整阅读本地任务指令文件 `{prompt_file}`，严格遵守其中的系统原则、JSON 结构与图片读取要求执行，"
            f"并将最终结果写入 `{out_file}`。"
        )

    try:
        cmd = build_cli_prompt_cmd(agent_cmd, bin_path, model_arg, cli_prompt_arg, ROOT_DIR)
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                cwd=ROOT_DIR,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            if agent_cmd == "agy":
                raise AgyAuthOrProxyError(
                    f"CLI 智能体 (agy) 执行超时 ({timeout}s)，可能为代理或网络异常"
                ) from exc
            raise RuntimeError(f"CLI 智能体 ({agent_cmd}) 执行超时 ({timeout}s)") from exc
    finally:
        if prompt_file and os.path.exists(prompt_file):
            try:
                os.remove(prompt_file)
            except Exception:
                pass

    content = ""
    if os.path.exists(out_file):
        try:
            with open(out_file, "r", encoding="utf-8", errors="replace") as f:
                content = f.read().strip()
        finally:
            try:
                os.remove(out_file)
            except Exception:
                pass

    if content:
        return content

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined_out = f"{stderr}\n{stdout}"
    detail_out = (stderr or stdout)[:360]
    if proc.returncode != 0:
        if agent_cmd == "agy" and is_agy_auth_or_proxy_error(combined_out):
            raise AgyAuthOrProxyError(
                f"CLI 智能体 (agy) 登录/代理异常 (code={proc.returncode}): {detail_out}"
            )
        raise RuntimeError(f"CLI 智能体 ({agent_cmd}) 执行失败 (code={proc.returncode}): {detail_out[:260]}")
    if agent_cmd == "agy" and is_agy_auth_or_proxy_error(combined_out):
        raise AgyAuthOrProxyError(f"CLI 智能体 (agy) 登录/代理异常: {detail_out}")
    if stdout:
        return stdout
    raise RuntimeError(f"CLI 智能体 ({agent_cmd}) 未生成输出文件也未返回内容。")


def _run_llm(
    engine: str,
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    image_paths: Optional[List[str]] = None,
    expect_json: bool = True,
    model_override: Optional[str] = None,
    max_images: Optional[int] = MAX_IMAGES_PER_CALL,
) -> str:
    if engine == "openai":
        return _call_openai(
            cfg,
            system_prompt,
            user_prompt,
            image_paths=image_paths,
            expect_json=expect_json,
            model_override=model_override,
        )
    combined = f"{system_prompt}\n\n{user_prompt}"
    return _call_cli(
        cfg,
        combined,
        image_paths=image_paths,
        out_ext="json" if expect_json else "md",
        engine_cmd=engine if engine in ("agy", "codex") else None,
        model_override=model_override,
        max_images=max_images,
    )


def _run_openai_with_optional_chunking(
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    image_paths: Optional[List[str]] = None,
    expect_json: bool = True,
    model_override: Optional[str] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> str:
    """调用 OpenAI 兼容接口；当拼图超过 MAX_IMAGES_PER_CALL (10张) 时自动分批看完全片再汇总。"""
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)]
    if len(valid_imgs) <= MAX_IMAGES_PER_CALL:
        return _call_openai(
            cfg,
            system_prompt,
            user_prompt,
            image_paths=valid_imgs,
            expect_json=expect_json,
            model_override=model_override,
        )

    batches = [valid_imgs[i : i + MAX_IMAGES_PER_CALL] for i in range(0, len(valid_imgs), MAX_IMAGES_PER_CALL)]
    total_b = len(batches)
    batch_summaries: List[str] = []
    for b_idx, batch in enumerate(batches, 1):
        if progress_cb:
            pct = 50 + int((b_idx - 1) / max(1, total_b) * 28)
            progress_cb(f"正在分批识图第 {b_idx}/{total_b} 批（共 {len(valid_imgs)} 张拼图，覆盖全片）...", pct)
        summary = _summarize_image_batch(
            batch, b_idx, total_b, "", "openai", cfg, model_override=model_override
        )
        batch_summaries.append(f"【第 {b_idx}/{total_b} 批画面与字幕扫描】\n{summary.strip()}")

    visual_notes = "\n\n".join(batch_summaries)
    augmented_user_prompt = (
        f"{user_prompt}\n\n"
        f"【全片分批关键帧扫描汇总（共 {len(valid_imgs)} 张拼图，完整覆盖全片，请务必结合全部批次画面与字幕汇总，不要遗漏后半段）】\n"
        f"{visual_notes}"
    )
    if progress_cb:
        progress_cb("全片分批识图完成，正在汇总输出拆解结果...", 82)
    return _call_openai(
        cfg,
        system_prompt,
        augmented_user_prompt,
        image_paths=None,
        expect_json=expect_json,
        model_override=model_override,
    )


def run_llm_with_agy_fallback(
    engine: str,
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    image_paths: Optional[List[str]] = None,
    expect_json: bool = True,
    model_override: Optional[str] = None,
    max_images: Optional[int] = MAX_IMAGES_PER_CALL,
    allow_agy_http_fallback: bool = True,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    chunk_overflow_images: bool = False,
) -> Tuple[str, Dict[str, str]]:
    """调用 LLM；支持 >10 张拼图自动分批看完全片，且 engine='agy' 登录/代理异常时自动降级至 OpenAI 兼容接口。"""
    try:
        if engine == "openai" and chunk_overflow_images:
            raw_resp = _run_openai_with_optional_chunking(
                cfg,
                system_prompt,
                user_prompt,
                image_paths=image_paths,
                expect_json=expect_json,
                model_override=model_override,
                progress_cb=progress_cb,
            )
        else:
            raw_resp = _run_llm(
                engine,
                cfg,
                system_prompt,
                user_prompt,
                image_paths=image_paths,
                expect_json=expect_json,
                model_override=model_override,
                max_images=max_images,
            )
        return raw_resp, {
            "engine": engine,
            "model": (model_override or ""),
            "fallback_from": "",
            "fallback_reason": "",
        }
    except Exception as exc:
        if engine == "agy" and allow_agy_http_fallback and is_agy_auth_or_proxy_error(exc):
            if has_http_api_fallback(cfg):
                fb_model = resolve_openai_fallback_model(cfg, need_images=bool(image_paths))
                reason = str(exc)[:220]
                if log_cb:
                    log_cb(f"⚠️ AGY 登录/代理异常（{reason}），自动降级至 HTTP 第三方 API (model={fb_model})...")
                if progress_cb:
                    progress_cb(f"⚠️ AGY 登录/代理异常，自动降级至 HTTP 第三方 API ({fb_model})...", 50)
                if chunk_overflow_images:
                    raw_resp = _run_openai_with_optional_chunking(
                        cfg,
                        system_prompt,
                        user_prompt,
                        image_paths=image_paths,
                        expect_json=expect_json,
                        model_override=fb_model,
                        progress_cb=progress_cb,
                    )
                else:
                    raw_resp = _call_openai(
                        cfg,
                        system_prompt,
                        user_prompt,
                        image_paths=image_paths,
                        expect_json=expect_json,
                        model_override=fb_model,
                    )
                return raw_resp, {
                    "engine": "openai",
                    "model": fb_model,
                    "fallback_from": "agy",
                    "fallback_reason": reason,
                }
            raise RuntimeError(
                f"{exc}（未配置 HTTP 第三方 API Key，无法自动降级；可在「系统设置」填写 OpenAI 兼容 API Key）"
            ) from exc
        raise


FORENSIC_JUBEN_SYSTEM_PROMPT = """你是一个一线短视频爆款编剧兼剪辑导演，负责一边盯画面逐帧拉片，一边把剧情拆成普通人看一眼就能照着拍的套路。
要求全部用大白话、实在话描述，严禁堆砌“社会凝视”“羞耻符号”“伦理反杀”“尊严闭环”“支配动作/从属反应动作”等翻译腔和学术黑话。

拉片三条硬规矩：
1. 画面看到什么写什么 —— 「时间线」严格对齐秒数和实际画面/台词，「关系图谱」写清人物谁是谁、物件拿来干嘛，「故事还原」顺顺当当把前因后果讲清楚。
2. 关键动作讲清因果 —— 有人出招/说话时，用大白话连起来写“谁先做了什么 → 引起啥直接结果 → 对方怎么反应/接招”，不要硬套括号标签。
3. 相似镜头分开看 —— 后面的相似镜头必须单独再看一遍画面和站位，不能拿前面的猜后面。"""

FORENSIC_JUBEN_JSON_SCHEMA = """严格输出包含 "报告"、"视频分析"、"故事还原"、"时间线"、"关系图谱" 五个顶级键的纯 JSON 对象：
{
  "报告": {
    "观众画像": { "年龄段": "...", "性别分布": "...", "主要地区": "...", "兴趣标签": [], "平台偏好": "...", "观看场景": "...", "观看动机": "..." },
    "综合摘要": { "综合评分": 8.8, "视频卖点": ["大白话写清具体好在哪，如：开头3秒路人嘲讽立马把火点起来"], "改进方向": ["具体指出几秒哪句/哪个镜头多余，别写虚话"] },
    "叙事分析": {
      "选题分析": "大白话说明拍的是什么人什么事，为什么大家爱看",
      "视频结构": [{ "阶段": "开头|冲突转折点|发展|高潮|结尾", "描述": "几秒到几秒发生什么事" }],
      "情节设计": [{ "标题": "冲突分析|刺激点|情绪共鸣", "内容": "大白话讲清具体爽点或痛点在哪" }]
    },
    "全局问题与建议": [{ "问题": "...", "建议": "...", "预估效果": "高|中|低", "修改难度": "高|中|低" }],
    "镜头级优化": [{ "镜头号": "0-3秒", "评分": 5.0, "主要问题": "具体指明问题", "优化路径": "具体怎么改画面/台词" }],
    "快速改进": ["..."]
  },
  "视频分析": {
    "脚本公式提炼": {
      "公式命名": "用大白话给这套打法起个直白名字",
      "结构拆解": [{ "转折点名称": "...", "驱动事件": "...", "功能": "...", "元素替换举例": "..." }]
    }
  },
  "故事还原": "按时间顺序用大白话把整个故事的前因后果顺畅讲出来（200~450字）",
  "时间线": [{
    "分镜": {
      "场景": "...", "时间": "...", "天气": "...", "景别": "...", "视角": "...", "空间关系": "...", "滤镜/色调": "...",
      "对话内容": [{ "角色": "...", "时间": "...", "台词": "..." }],
      "逐帧拆分": [{ "时间戳": "00:00:00", "描述": "用大白话写出这一秒谁在干嘛、表情/动作引起什么反应" }]
    }
  }],
  "关系图谱": {
    "节点": [{ "id": "role_1", "type": "角色|道具", "label": "...", "attributes": { "身份": "...", "作用": "..." } }],
    "关系": [{ "source": "role_1", "target": "role_2", "label": "...", "description": "..." }]
  }
}"""


def _summarize_image_batch(
    batch_paths: List[str],
    batch_idx: int,
    total_batches: int,
    raw_text: str,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
) -> str:
    """对单批（最多 10 张）6合1拼图执行视觉事实扫描"""
    sys_prompt = get_prompt(
        "story_image_batch_scan",
        (
            "你是短视频剪辑导演，正在逐秒看图拉片。输入图片为每秒 1 帧、每 6 帧合拼的 3x2 关键帧拼图。\n"
            "按时间顺序用大白话记下这一批拼图的客观内容：在哪拍的、什么景别（全景/中景/近景/特写）、镜头从谁视角看、冷暖色调、关键物件、字幕台词，以及“谁做了什么→对方怎么反应”。\n"
            "控制在 500 字以内，只写看得见的画面和动作因果，不要编感想、不要写文艺/学术黑话。"
        ),
    )
    hint = f"\n辅助语音/字幕参考（仅供对齐时间顺序）：\n{raw_text[:1500]}" if raw_text else ""
    user_prompt = (
        f"这是全片的第 {batch_idx}/{total_batches} 批画面拼图（共 {len(batch_paths)} 张，单批上限 10 张）。"
        f"请按时间顺序逐段写出本批次看到的画面、台词与动作反应：{hint}"
    )
    return _run_llm(
        engine,
        cfg,
        sys_prompt,
        user_prompt,
        image_paths=batch_paths,
        expect_json=False,
        model_override=model_override,
    )


def _normalize_hook_3s(
    raw: Any,
    forensic_data: Optional[Dict[str, Any]] = None,
    slots: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, str]:
    """标准化前 3 秒钩子结构（钩子类型 / 冲突或猎奇点 / 画面抓手 / 开头原话），并在缺省时从首槽与拉片卖点轻量兜底。"""
    src = raw if isinstance(raw, dict) else {}
    hook_type = str(src.get("hook_type") or "").strip()
    conflict = str(src.get("conflict_or_curiosity") or "").strip()
    visual = str(src.get("visual_hook") or "").strip()
    opening = str(src.get("opening_line") or "").strip()

    if not conflict and isinstance(slots, list) and slots:
        s0 = slots[0] if isinstance(slots[0], dict) else {}
        conflict = str(s0.get("original_example") or s0.get("slot_name") or "").strip()[:120]
        if not visual:
            visual = str(s0.get("visual_notes") or "").strip()[:120]
    if not conflict and isinstance(forensic_data, dict):
        rep = forensic_data.get("报告") if isinstance(forensic_data.get("报告"), dict) else {}
        comp = rep.get("综合摘要") if isinstance(rep.get("综合摘要"), dict) else {}
        pts = comp.get("视频卖点") if isinstance(comp.get("视频卖点"), list) else []
        if pts:
            conflict = str(pts[0] or "").strip()[:120]

    return {
        "hook_type": hook_type,
        "conflict_or_curiosity": conflict,
        "visual_hook": visual,
        "opening_line": opening,
    }


def _normalize_ip_memes(raw: Any) -> Dict[str, Any]:
    """标准化片中借用的 IP / 热梗 / 借壳改法结构。"""
    src = raw if isinstance(raw, dict) else {}

    def _norm_str_list(val: Any) -> List[str]:
        if isinstance(val, str):
            items = [x.strip() for x in re.split(r"[,，、;；\n]+", val) if x.strip()]
        elif isinstance(val, list):
            items = [str(x).strip() for x in val if str(x).strip()]
        else:
            items = []
        seen = set()
        out: List[str] = []
        for it in items:
            if it not in seen and it not in ("无", "暂无", "none", "None"):
                seen.add(it)
                out.append(it)
        return out

    return {
        "ips": _norm_str_list(src.get("ips")),
        "memes": _norm_str_list(src.get("memes")),
        "adaptation_way": str(src.get("adaptation_way") or "").strip(),
    }


def _normalize_slots(raw_slots: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not isinstance(raw_slots, list):
        return out
    for idx, item in enumerate(raw_slots, 1):
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "slot_name": str(item.get("slot_name") or f"槽{idx}").strip(),
                "abstract_structure": str(item.get("abstract_structure") or "").strip(),
                "original_example": str(item.get("original_example") or "").strip(),
                "visual_notes": str(item.get("visual_notes") or "").strip(),
            }
        )
    return out


def _normalize_variants(raw_variants: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not isinstance(raw_variants, list):
        return out
    for item in raw_variants:
        if isinstance(item, dict) and item.get("name"):
            out.append(
                {
                    "name": str(item.get("name") or "").strip(),
                    "hook_idea": str(item.get("hook_idea") or "").strip(),
                    "curve": str(item.get("curve") or "").strip(),
                }
            )
    return out


def run_forensic_analysis(
    raw_text: str,
    image_paths: List[str],
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    第一阶段：法证级逐秒拉片与 Daniel Cut 深度优化报告 (JUBEN)。
    单次最多发送 10 张拼图；超过 10 张时自动分批扫描视觉事实后再汇总输出完整 5 键 JSON。
    """
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)]
    visual_notes_from_batches = ""
    imgs_for_forensic: List[str] = []

    if len(valid_imgs) > MAX_IMAGES_PER_CALL:
        batches = [valid_imgs[i : i + MAX_IMAGES_PER_CALL] for i in range(0, len(valid_imgs), MAX_IMAGES_PER_CALL)]
        batch_summaries: List[str] = []
        total_b = len(batches)
        for b_idx, batch in enumerate(batches, 1):
            if progress_cb:
                pct = 38 + int((b_idx - 1) / max(1, total_b) * 28)
                progress_cb(f"法证拉片中：正在分批识图第 {b_idx}/{total_b} 批（每批最多 10 张）...", pct)
            summary = _summarize_image_batch(
                batch, b_idx, total_b, raw_text, engine, cfg, model_override=model_override
            )
            batch_summaries.append(f"【第 {b_idx} 批画面法证扫描】\n{summary.strip()}")
        visual_notes_from_batches = "\n\n".join(batch_summaries)
    else:
        imgs_for_forensic = valid_imgs

    if progress_cb:
        progress_cb("第一步：正在生成法证级逐秒拉片报告（时间线 / 关系图谱 / 脚本公式）...", 70)

    story_parts = []
    if raw_text and raw_text.strip():
        story_parts.append(f"【语音转写 / 文案底稿（可能含同音错字或杂音，请结合画面还原语义）】\n{raw_text.strip()}")
    if visual_notes_from_batches:
        story_parts.append(f"【分批关键帧法证扫描汇总】\n{visual_notes_from_batches}")
    if not story_parts:
        story_parts.append("见附带的视频关键帧拼图序列（每张 3x2 拼图按每秒 1 帧记录了 6 秒画面）。")

    story_input = "\n\n".join(story_parts)
    user_prompt = f"请分析视频或剧本输入：\n{story_input}\n\n{FORENSIC_JUBEN_JSON_SCHEMA}"
    forensic_sys = get_prompt("story_forensic_system", FORENSIC_JUBEN_SYSTEM_PROMPT)
    raw_resp = _run_llm(
        engine,
        cfg,
        forensic_sys,
        user_prompt,
        image_paths=imgs_for_forensic,
        expect_json=True,
        model_override=model_override,
    )
    parsed = _extract_json_block(raw_resp)
    # 兜底保证五大顶级键存在
    return {
        "报告": parsed.get("报告") if isinstance(parsed.get("报告"), dict) else {},
        "视频分析": parsed.get("视频分析") if isinstance(parsed.get("视频分析"), dict) else {},
        "故事还原": str(parsed.get("故事还原") or "").strip(),
        "时间线": parsed.get("时间线") if isinstance(parsed.get("时间线"), list) else [],
        "关系图谱": parsed.get("关系图谱") if isinstance(parsed.get("关系图谱"), dict) else {"节点": [], "关系": []},
        "_batch_visual_summary": visual_notes_from_batches,
    }


ELEMENT_KEYS = ("characters", "settings", "props", "conflicts", "quotes")

MATERIAL_ROLE_DESCRIPTIONS = {
    "auto_blend": "自由混融（统筹吸收该素材的 5 维核心要素）",
    "motif_engine": "核心母题模具（只借底层冲突/认知引擎与反转逻辑，彻底替换具体人设与物件壳子）",
    "main_story": "主底本（以该素材的核心脉络与推进主线为底本）",
    "characters": "只取主体/人物（仅借用人物关系、玩家定位或目标人群设定）",
    "props": "只取核心物件/硬数据（仅借用关键信物、账本数字、工具或实锤细节）",
    "conflicts": "只取冲突/机制（仅借用矛盾冲突点、时间差、隐藏利益链或误区对比）",
    "quotes": "只取金句/表达（仅借用原声金句、神类比或口语化台词风格）",
}


def _resolve_prompt_domain_ctx(domain_pack: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    pack = domain_pack if isinstance(domain_pack, dict) and domain_pack.get("id") else BUILTIN_DOMAINS[0]
    return build_domain_prompt_context(pack)


def _normalize_applicable_niches(raw: Any) -> List[str]:
    """标准化母题适用垂直领域标签；若为空或属于配置中的通用过滤词则返回 []（表示大部分赛道都适合）。"""
    stopwords = {
        str(x).strip().lower()
        for x in (get_motif_rules().get("universal_niche_stopwords") or [])
        if str(x).strip()
    }
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw]
    elif isinstance(raw, str):
        parts = [x.strip() for x in re.split(r"[,，、;|/\n\s]+", raw) if x.strip()]
    else:
        parts = []
    out: List[str] = []
    seen = set()
    for p in parts:
        clean = p.lstrip("#").strip()
        if not clean or clean.lower() in stopwords or clean in seen:
            continue
        seen.add(clean)
        out.append(clean[:16])
        if len(out) >= 3:
            break
    return out


def _normalize_motif_meta(raw: Any) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    return {
        "core_theme": str(src.get("core_theme") or "").strip(),
        "side_a": str(src.get("side_a") or "").strip(),
        "side_b": str(src.get("side_b") or "").strip(),
        "engine": str(src.get("engine") or "").strip(),
        "applicable_niches": _normalize_applicable_niches(src.get("applicable_niches")),
    }


def _build_domain_classification_hint(
    available_domains: Optional[List[Dict[str, Any]]] = None,
    domain_override: str = "",
) -> str:
    doms = available_domains or BUILTIN_DOMAINS
    ovr = (domain_override or "").strip().lower()
    if ovr and ovr != "auto":
        matched = next((d for d in doms if d.get("id") == ovr), None)
        if matched:
            tags_str = " / ".join(matched.get("drive_tags") or [])
            return (
                f"【分类归属（已指定）】domain 固定填 \"{matched['id']}\"（{matched['name']}），"
                f"并从该大类的{matched.get('drive_label', '驱动标签')}中选择最贴切的 drive_tag（候选：{tags_str}）。"
            )
    lines = ["【分类归属（自动识别）】请从下列可用大类中选出最匹配的一个填入 domain，并从对应驱动标签中选一个填入 drive_tag："]
    for d in doms:
        tags_str = " / ".join(d.get("drive_tags") or [])
        lines.append(f"- domain=\"{d['id']}\"（{d['name']}）：{d.get('drive_label', '驱动标签')}候选 [{tags_str}]")
    return "\n".join(lines)


def _normalize_elements(raw: Any) -> Dict[str, List[str]]:
    """标准化 5 维故事要素结构，确保始终包含 characters/settings/props/conflicts/quotes"""
    result: Dict[str, List[str]] = {k: [] for k in ELEMENT_KEYS}
    if not isinstance(raw, dict):
        return result
    for key in ELEMENT_KEYS:
        val = raw.get(key)
        items: List[str] = []
        if isinstance(val, list):
            items = [str(x).strip() for x in val if str(x).strip()]
        elif isinstance(val, str) and val.strip():
            items = [x.strip() for x in re.split(r"[\n;；]+", val) if x.strip()]
        seen = set()
        deduped = []
        for item in items:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        result[key] = deduped
    return result


def _normalize_material_type(raw_type: str) -> str:
    val = (raw_type or "").strip().lower()
    if val == "story_seed":
        return "story_seed"
    if val in ("full_story", "story_prototype"):
        return "full_story"
    if val in ("snippet", "character_setup", "prop_symbol", "conflict_beat", "golden_line"):
        return "snippet"
    return "story_seed"


def _extract_forensic_dict(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """兼容嵌套 forensic_data 或顶层 5 键结构，提取标准法证拉片结果"""
    src = parsed.get("forensic_data") if isinstance(parsed.get("forensic_data"), dict) else parsed
    return {
        "报告": src.get("报告") if isinstance(src.get("报告"), dict) else {},
        "视频分析": src.get("视频分析") if isinstance(src.get("视频分析"), dict) else {},
        "故事还原": str(src.get("故事还原") or "").strip(),
        "时间线": src.get("时间线") if isinstance(src.get("时间线"), list) else [],
        "关系图谱": src.get("关系图谱") if isinstance(src.get("关系图谱"), dict) else {"节点": [], "关系": []},
    }


def _first_sentence_clean(text: str, max_len: int = 85) -> str:
    """提取第一句完整语义（按句号/问号/叹号截断），避免从半截词切碎。"""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s:
        return ""
    m = re.search(r"[。！？!?]", s)
    if m and m.end() <= max_len:
        return s[: m.end()].strip()
    if len(s) <= max_len:
        return s
    # 若首句超出上限，退而取前 max_len 字内的最近逗号分句
    head = s[:max_len]
    cut = max(head.rfind("，"), head.rfind("；"), head.rfind(","))
    if cut >= 18:
        return head[:cut].strip() + "。"
    return head.strip() + "…"


def _is_near_duplicate_scene(candidate: str, existing: List[str]) -> bool:
    """判断场景名是否与已有场景高度重合（包含或字符重合率 >= 0.55）。"""
    c_norm = re.sub(r"[\s\-_/·、，。()（）]+", "", candidate)
    if not c_norm:
        return True
    c_set = set(c_norm)
    for prev in existing:
        p_norm = re.sub(r"[\s\-_/·、，。()（）]+", "", prev)
        if not p_norm:
            continue
        if c_norm in p_norm or p_norm in c_norm:
            return True
        p_set = set(p_norm)
        overlap = len(c_set & p_set) / max(1, min(len(c_set), len(p_set)))
        if overlap >= 0.55:
            return True
    return False


def _build_auto_material(
    raw_mat: Any,
    forensic_data: Dict[str, Any],
    cleaned_transcript: str,
    fallback_title: str,
    fallback_tags: List[str],
    fallback_emotion_tone: str = "",
) -> Dict[str, Any]:
    """整理并兜底补全「故事种子 / 一卡双层」素材（精炼因果正文 + 去重 5 维 AI 要素）"""
    mat = raw_mat if isinstance(raw_mat, dict) else {}
    story_restore = str(forensic_data.get("故事还原") or "").strip()
    cleaned = (cleaned_transcript or "").strip()

    content = str(mat.get("content") or "").strip()
    if not content:
        if len(story_restore) >= 60:
            content = story_restore
        else:
            content = story_restore or cleaned

    title = str(mat.get("title") or fallback_title or "未命名故事素材").strip()
    if title == fallback_title and fallback_title:
        title = f"{fallback_title}·故事原型"

    tags = mat.get("tags") or fallback_tags[:3]
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
    tags_clean = [str(x).strip() for x in tags if str(x).strip()]

    summary = str(mat.get("summary") or "").strip()
    if not summary and story_restore:
        summary = _first_sentence_clean(story_restore, max_len=85)

    elems = _normalize_elements(mat.get("elements"))

    # 仅在对应维度为空时，从法证关系图谱与时间线中提炼精简去重的要素
    need_props = not elems["props"]
    need_chars = not elems["characters"]
    need_settings = not elems["settings"]
    need_quotes = not elems["quotes"]
    need_conflicts = not elems["conflicts"]

    graph = forensic_data.get("关系图谱") if isinstance(forensic_data.get("关系图谱"), dict) else {}
    for node in graph.get("节点") or []:
        if not isinstance(node, dict):
            continue
        ntype = str(node.get("type") or "").strip()
        nlabel = str(node.get("label") or "").strip()
        attrs = node.get("attributes") if isinstance(node.get("attributes"), dict) else {}
        if not nlabel:
            continue
        if need_props and "道具" in ntype and len(elems["props"]) < 3:
            first_val = next((str(v).strip() for v in attrs.values() if str(v).strip()), "")
            raw_attr = str(attrs.get("功能") or attrs.get("作用") or first_val or "").strip()
            short_attr = raw_attr[:28].rstrip("，、；;")
            entry = f"{nlabel}（{short_attr}）" if short_attr else nlabel
            if entry not in elems["props"]:
                elems["props"].append(entry)
        elif need_chars and "角色" in ntype and len(elems["characters"]) < 4:
            first_val = next((str(v).strip() for v in attrs.values() if str(v).strip()), "")
            raw_attr = str(attrs.get("地位") or attrs.get("身份") or attrs.get("定位") or first_val or "").strip()
            short_attr = raw_attr[:24].rstrip("，、；;")
            entry = f"{nlabel}（{short_attr}）" if short_attr else nlabel
            if entry not in elems["characters"]:
                elems["characters"].append(entry)

    for item in forensic_data.get("时间线") or []:
        shot = item.get("分镜") if isinstance(item, dict) and isinstance(item.get("分镜"), dict) else item
        if not isinstance(shot, dict):
            continue
        scene = str(shot.get("场景") or "").strip()
        if need_settings and scene and len(elems["settings"]) < 3:
            if not _is_near_duplicate_scene(scene, elems["settings"]):
                elems["settings"].append(scene)
        if need_quotes and len(elems["quotes"]) < 3:
            for dlg in shot.get("对话内容") or []:
                if isinstance(dlg, dict):
                    line = str(dlg.get("台词") or "").strip().strip("“”\"'")
                    role = str(dlg.get("角色") or "").strip()
                    if len(line) < 5:
                        continue
                    q_str = f"{role}：“{line}”" if role else f"“{line}”"
                    if q_str not in elems["quotes"] and len(elems["quotes"]) < 3:
                        elems["quotes"].append(q_str)

    if need_conflicts:
        report = forensic_data.get("报告") if isinstance(forensic_data.get("报告"), dict) else {}
        narrative = report.get("叙事分析") if isinstance(report.get("叙事分析"), dict) else {}
        for pd in narrative.get("情节设计") or []:
            if isinstance(pd, dict) and "冲突" in str(pd.get("标题") or "") and len(elems["conflicts"]) < 2:
                c_txt = _first_sentence_clean(str(pd.get("内容") or "").strip(), max_len=80)
                if c_txt and c_txt not in elems["conflicts"]:
                    elems["conflicts"].append(c_txt)

    emotion_tone = str(mat.get("emotion_tone") or fallback_emotion_tone or "").strip()[:60]

    return {
        "title": title[:60],
        "material_type": _normalize_material_type(str(mat.get("material_type") or "story_seed")),
        "tags": tags_clean or ["情感故事"],
        "summary": summary,
        "content": content,
        "emotion_tone": emotion_tone,
        "elements": elems,
    }


def _normalize_framework_payload(
    fw_parsed: Dict[str, Any],
    forensic_data: Dict[str, Any],
    domain_override: str = "",
    drive_tag_override: str = "",
    available_domains: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """统一组装框架拆解返回体（含 domain / drive_tag / slots / pov_variants / suggested_materials / forensic_data）"""
    tags = fw_parsed.get("use_case_tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r"[,，、/|\s]+", tags) if t.strip()]
    tags = [str(t).strip() for t in tags if str(t).strip()] or ["情感故事", "AI漫剧"]

    doms = available_domains or BUILTIN_DOMAINS
    valid_ids = {d.get("id") for d in doms if d.get("id")}
    ovr_dom = (domain_override or "").strip().lower()
    raw_dom = str(fw_parsed.get("domain") or "").strip().lower()
    if ovr_dom and ovr_dom != "auto" and ovr_dom in valid_ids:
        final_domain = ovr_dom
    elif raw_dom and raw_dom in valid_ids:
        final_domain = raw_dom
    else:
        final_domain = "story" if "story" in valid_ids else (doms[0]["id"] if doms else "story")

    final_drive_tag = (drive_tag_override or "").strip() or str(fw_parsed.get("drive_tag") or "").strip()
    if not final_drive_tag:
        matched_dom = next((d for d in doms if d.get("id") == final_domain), None)
        if matched_dom and matched_dom.get("drive_tags"):
            for t in tags:
                if t in matched_dom["drive_tags"]:
                    final_drive_tag = t
                    break

    title = str(fw_parsed.get("title") or "未命名爆款框架").strip()
    cleaned_tx = str(fw_parsed.get("cleaned_transcript") or forensic_data.get("故事还原") or "").strip()

    suggested_mats = []
    for m in fw_parsed.get("suggested_materials") or []:
        if isinstance(m, dict) and m.get("title"):
            m_tags = m.get("tags") or tags[:2]
            if isinstance(m_tags, str):
                m_tags = [x.strip() for x in re.split(r"[,，、/\s]+", m_tags) if x.strip()]
            suggested_mats.append(
                {
                    "title": str(m.get("title") or "").strip(),
                    "material_type": _normalize_material_type(str(m.get("material_type") or "snippet")),
                    "tags": [str(x).strip() for x in m_tags if str(x).strip()],
                    "summary": str(m.get("summary") or "").strip(),
                    "content": str(m.get("content") or "").strip(),
                    "emotion_tone": str(m.get("emotion_tone") or "").strip(),
                }
            )

    forensic_clean = {k: v for k, v in forensic_data.items() if not str(k).startswith("_")}
    norm_slots = _normalize_slots(fw_parsed.get("slots"))
    hook_3s = _normalize_hook_3s(fw_parsed.get("hook_3s"), forensic_data=forensic_clean, slots=norm_slots)
    ip_memes = _normalize_ip_memes(fw_parsed.get("ip_memes"))

    return {
        "title": title,
        "domain": final_domain,
        "drive_tag": final_drive_tag,
        "use_case_tags": tags,
        "core_engine": str(fw_parsed.get("core_engine") or "").strip(),
        "emotion_arc": str(fw_parsed.get("emotion_arc") or "").strip(),
        "hook_3s": hook_3s,
        "ip_memes": ip_memes,
        "cleaned_transcript": cleaned_tx,
        "visual_summary": str(fw_parsed.get("visual_summary") or forensic_data.get("_batch_visual_summary") or "").strip(),
        "slots": norm_slots,
        "pov_variants": _normalize_variants(fw_parsed.get("pov_variants")),
        "suggested_materials": suggested_mats,
        "forensic_data": forensic_clean,
    }


PLAIN_SPEECH_FRAMEWORK_RULES = """【人话表达硬规范（必须严格遵守，否则判定不合格）】
你现在面对的是要直接按这套框架去改写新故事的普通编剧和导演，请像跟搭档口头讲戏一样说大白话、实在话！
0. 重要提醒：即使输入的第一阶段拉片 JSON 里带有旧术语/黑话，你在输出 `title`、`core_engine`、`emotion_arc`、`visual_summary`、`slots`、`pov_variants` 的**每一个字段**时也必须全部改写成大白话，绝不允许把输入里的黑话原样抄进输出！
1. 绝对禁用名单（以下学术腔、翻译腔、“正确的废话”一个字都不许出现）：
   - 禁用的高大上词：社会凝视、公共凝视、社会审判场、羞耻符号、内化羞耻、亲情锚点、伦理反杀、尊严闭环、双向拉扯、认知引擎、价值锚点、视觉奇观、叙事张力、情绪蓄力、情绪闭环、反差好奇、高频情绪、情感共振
   - 禁用的生硬角色代号：{弱势方}、{施压者}、{捍卫者}、{高阶旁观者}、{实用信物}
   - 禁用的绕口骨架名：XX式XX骨架（例如不要叫“红毯背母式孝道反转骨架”）
2. 必须说人话（对标示例）：
   - title：❌“红毯背母式孝道反转骨架” → ✅“重要场合被势利眼嘲讽，当众认亲护短打脸”
   - core_engine（一句话为啥能火）：❌“用公共羞辱把亲情尊严逼到墙角，再完成伦理反杀” → ✅“先让势利眼当众踩人让观众气炸，再让主角反手护短把对方脸打肿，一口恶气直接出透”
   - emotion_arc（情绪变化）：❌“反差好奇/公共凝视 → 愤怒压抑 → 自卑刺痛 → 尊严闭环” → ✅“看不过眼生气 → 替弱者憋屈 → 忍不住帮腔急眼 → 一句话翻盘解气 → 最后看哭”
   - slot_name（槽位名）：❌“槽2：羞耻符号与特写证据 / 槽3：社会凝视施压者” → ✅“槽2：特写交代寒酸细节 / 槽3：势利眼当众挑刺羞辱”
   - abstract_structure（抽象套路，占位符要用大白话名词）：
     ❌“{施压者A}与{施压者B}以{指点动作}和{羞辱台词}把{公共舞台}变成{社会审判场}。”
     ✅“在{重要公开场合}里，{穿着寒酸的人}因为{某个土气细节}，被{势利路人}当众嘲讽排挤，让观众一下替他憋屈。”
     （可用大白话占位符示例：{重要场合}、{穿着体面的围观者}、{被看轻的人}、{寒酸/土气细节}、{势利路人}、{撑腰的人}、{护短金句}、{回忆里的小物件}）
   - visual_notes（画面怎么拍）：只写几秒、什么景别（全景/中景/特写）、镜头拍谁表情/动作、暖色还是冷色、配音字幕怎么放。别写“强化压迫感/形成包围构图/情感递进”这种虚词。"""


def extract_framework_from_forensic(
    forensic_data: Dict[str, Any],
    raw_text: str,
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
    domain_override: str = "auto",
    drive_tag_override: str = "",
    available_domains: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    第二阶段：基于第一阶段产出的拉片 JSON（报告、脚本公式提炼、故事还原、时间线、关系图谱），
    用大白话抽离可跨题材复用的变量槽骨架、所属大类、二级驱动、适用场景标签与视角变体。
    """
    if progress_cb:
        progress_cb("第二步：正在用大白话抽离可复用变量槽位骨架...", 86)

    fw_extract_head = get_prompt(
        "story_framework_extract",
        (
            "你是一位一线短视频爆款编剧兼剪辑导演。现在你拿到了第一阶段的拉片结果。\n"
            "请把「这集拍的套路（不可动）」和「具体人物物件（可替换）」彻底拆开，让新手换个题材也能照抄着拍：\n"
            "1. 结合时间线和故事还原，清理掉原始语音里的同音错别字、歌词或系统杂音；\n"
            "2. 按时间顺序抽离 4~8 个可跨题材复用的槽位（4 列：槽位名 / 抽象套路（不可动） / 原片填入的元素（可替换） / 画面与AI漫剧要点），"
            "用大白话大括号占位符替代原片人物和物品（如 `{重要场合}`、`{被看轻的人}`、`{寒酸细节}`、`{势利路人}`、`{撑腰的人}`）；\n"
            "3. 识别或按指定归类填入 `domain` 与 `drive_tag`，并打上精准适用场景标签（use_case_tags）；\n"
            "4. 给出 2~3 个换个视角就能重拍的方案。\n"
            "必须严格返回合法 JSON，不要输出任何额外解释。"
        ),
    )
    plain_rules = get_prompt("story_plain_speech_rules", PLAIN_SPEECH_FRAMEWORK_RULES)
    system_prompt = f"{fw_extract_head}\n{plain_rules}"

    forensic_compact = {
        "报告": forensic_data.get("报告", {}),
        "视频分析": forensic_data.get("视频分析", {}),
        "故事还原": forensic_data.get("故事还原", ""),
        "时间线": forensic_data.get("时间线", []),
        "关系图谱": forensic_data.get("关系图谱", {}),
    }
    raw_snippet = (raw_text or "").strip()[:3000]
    domain_hint = _build_domain_classification_hint(available_domains, domain_override)

    user_prompt = f"""请基于以下【拉片分析结果】和【原始文本】，用大白话输出可直接套拍的爆款框架：

{domain_hint}

【第一阶段拉片结果 JSON】
{json.dumps(forensic_compact, ensure_ascii=False)}

【原始语音/文案参考】
{raw_snippet or "（无）"}

请严格按以下 JSON Schema 输出（所有中文描述都必须是大白话，严禁学术黑话）：
{{
  "title": "直白顺口的框架名称（10~20字，不要用‘XX式XX骨架’）",
  "domain": "所属大类id（如 story / business / knowledge / commentary）",
  "drive_tag": "最匹配该大类的二级驱动标签",
  "use_case_tags": ["适用场景标签1", "适用场景标签2"],
  "core_engine": "一句大白话讲透这片凭什么让人看下去（别写‘认知引擎/伦理反杀’）",
  "emotion_arc": "观众从头到尾的情绪变化（用 → 连接，如：看不过眼生气 → 替主角憋屈 → 忍不住急眼 → 一句话翻盘解气 → 看哭）",
  "hook_3s": {{
    "hook_type": "前3秒钩子类型（如：冲突前置 / 猎奇反常 / 结果倒置 / 悬念提问 / 情绪暴击）",
    "conflict_or_curiosity": "一句大白话写清前 3 秒把人定住的冲突点或猎奇点",
    "visual_hook": "前 3 秒第一眼看到的强刺激画面",
    "opening_line": "前 3 秒原话台词或首屏大字（没有台词写画面字幕）"
  }},
  "ip_memes": {{
    "ips": ["片中借用的知名 IP / 经典人物 / 影视动漫名，纯原创没用则填空数组 []"],
    "memes": ["片中用到的网络热梗 / 经典桥段 / 方言梗，没有则填空数组 []"],
    "adaptation_way": "用一句大白话说明是怎么借壳或二创套进来的（没用 IP 或梗则填空字符串）"
  }},
  "cleaned_transcript": "结合画面清理错别字、歌词与杂音后的干净台词/口播全文",
  "visual_summary": "大白话总结全片怎么运镜、切视角、用冷暖色调对比",
  "slots": [
    {{
      "slot_name": "槽1：大白话概括这一步干嘛（如：槽1：摆出风光大场面和格子间/边缘的寒酸主角）",
      "abstract_structure": "用大白话 {{占位符}} 写出这一步剧情怎么走，换个故事也能照念（如：在{{重要场合}}里，{{被看轻的人}}因为{{寒酸细节}}被{{势利路人}}挤兑）",
      "original_example": "原片里这一步实际用了啥人、啥物、说了啥台词",
      "visual_notes": "直接写怎么拍/怎么画：几秒、全景还是特写、谁看谁、冷暖色调、字幕怎么加"
    }}
  ],
  "pov_variants": [
    {{
      "name": "视角变体名称（如：改从势利路人视角拍）",
      "hook_idea": "该视角下开头 3 秒第一句/第一画面怎么抓住观众",
      "curve": "观众情绪走势（大白话）"
    }}
  ]
}}"""

    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    return _normalize_framework_payload(
        parsed,
        forensic_data,
        domain_override=domain_override,
        drive_tag_override=drive_tag_override,
        available_domains=available_domains,
    )


def run_cli_combined_pipeline(
    raw_text: str,
    image_paths: List[str],
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
    domain_override: str = "auto",
    drive_tag_override: str = "",
    available_domains: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    本地 CLI 单次会话合并管线（agy / codex）：
    在同一次 CLI 会话中连续读取全部拼图与文案，一次性用大白话输出：
    1) forensic_data（报告 / 视频分析 / 故事还原 / 时间线 / 关系图谱）
    2) framework（大白话变量槽骨架 + 大类归属 + 二级驱动 + 适用标签 + 视角变体）
    """
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)]
    if progress_cb:
        img_tip = f"读取 {len(valid_imgs)} 张拼图并" if valid_imgs else ""
        progress_cb(
            f"本地 {engine} CLI 单次会话模式：正在{img_tip}同步生成拉片报告与大白话骨架...",
            45,
        )

    story_input = (
        f"【原始语音转写 / 文案底稿（可能含同音错字或杂音，请结合画面还原语义）】\n{raw_text.strip()}"
        if raw_text and raw_text.strip()
        else "【原始语音/文案】无纯文本底稿，请直接根据附带的每秒1帧 3x2 关键帧拼图还原剧情与台词。"
    )

    forensic_sys = get_prompt("story_forensic_system", FORENSIC_JUBEN_SYSTEM_PROMPT)
    plain_rules = get_prompt("story_plain_speech_rules", PLAIN_SPEECH_FRAMEWORK_RULES)
    domain_hint = _build_domain_classification_hint(available_domains, domain_override)
    combined_prompt = f"""{forensic_sys}

{plain_rules}

你现在作为本地多模态智能体，将在同一次会话中一步到位完成以下两项任务，减少重复启动开销：
- 任务 A（`forensic_data`）：完成逐秒拉片分析，严格输出 "报告"、"视频分析"、"故事还原"、"时间线"、"关系图谱" 五个键；
- 任务 B（`framework`）：基于任务 A 的时间线、视角、色调与转折点，用大白话抽离 4~8 个可跨题材复用的变量槽位（用 `{{重要场合}}`、`{{被看轻的人}}`、`{{寒酸细节}}` 等大白话占位符替代具体职业/人物/道具）、大类归属与二级驱动、适用场景标签与 2~3 个视角变体。

{domain_hint}

{story_input}

请严格输出如下单层包装 JSON 对象（顶级必须包含 "forensic_data"、"framework" 两个键，全部内容必须用大白话写，严禁学术黑话）：
{{
  "forensic_data": {FORENSIC_JUBEN_JSON_SCHEMA},
  "framework": {{
    "title": "直白顺口的框架名称（10~20字，不要用‘XX式XX骨架’）",
    "domain": "所属大类id（如 story / business / knowledge / commentary）",
    "drive_tag": "最匹配的二级驱动标签",
    "use_case_tags": ["情感故事", "AI漫剧"],
    "core_engine": "一句大白话点透这片凭什么让人看下去（别写‘认知引擎/伦理反杀’）",
    "emotion_arc": "观众情绪变化（用 → 连接，如：看不过眼生气 → 替弱者憋屈 → 一句话翻盘解气 → 看哭）",
    "hook_3s": {{
      "hook_type": "前3秒钩子类型（冲突前置 / 猎奇反常 / 结果倒置 / 悬念提问 / 情绪暴击）",
      "conflict_or_curiosity": "一句大白话讲清前 3 秒冲突点或猎奇点",
      "visual_hook": "前 3 秒第一眼抓手画面",
      "opening_line": "前 3 秒原话台词或首屏大字"
    }},
    "ip_memes": {{
      "ips": ["用到的知名 IP / 经典人物 / 影视动漫，没有则 []"],
      "memes": ["用到的网络热梗 / 经典桥段 / 方言梗，没有则 []"],
      "adaptation_way": "是怎么借壳或二创的，没有则留空"
    }},
    "cleaned_transcript": "结合画面清理错别字与杂音后的干净完整文本",
    "visual_summary": "大白话总结全片怎么运镜、切视角、用冷暖色调对比",
    "slots": [
      {{
        "slot_name": "槽1：大白话概括这一步干嘛",
        "abstract_structure": "用大白话 {{占位符}} 写出这一步剧情怎么走，换个故事也能照念",
        "original_example": "原片里这一步实际用了啥人、啥物、说了啥台词",
        "visual_notes": "怎么拍/怎么画：几秒、景别、谁看谁、冷暖色调、字幕位置"
      }}
    ],
    "pov_variants": [
      {{
        "name": "视角变体名称",
        "hook_idea": "开头 3 秒第一句/第一画面怎么钩住观众",
        "curve": "观众情绪走势（大白话）"
      }}
    ]
  }}
}}"""

    raw_resp = _call_cli(
        cfg,
        combined_prompt,
        image_paths=valid_imgs,
        out_ext="json",
        timeout=480,
        engine_cmd=engine if engine in ("agy", "codex") else None,
        model_override=model_override,
        max_images=None,
    )
    parsed = _extract_json_block(raw_resp)
    forensic_data = _extract_forensic_dict(parsed)
    fw_node = parsed.get("framework") if isinstance(parsed.get("framework"), dict) else parsed
    return _normalize_framework_payload(
        fw_node,
        forensic_data,
        domain_override=domain_override,
        drive_tag_override=drive_tag_override,
        available_domains=available_domains,
    )


def extract_framework_pipeline(
    raw_text: str,
    image_paths: List[str],
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
    domain_override: str = "auto",
    drive_tag_override: str = "",
    available_domains: Optional[List[Dict[str, Any]]] = None,
    allow_agy_http_fallback: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    爆款拉片拆解总管线（同步产出法证报告 + 槽位骨架 + 大类归属）：
    - 本地 CLI (agy / codex / cli)：单次会话合并执行，内部读取全部拼图一次输出；
      当 agy 因登录/代理异常失败且已配置 HTTP 第三方 API Key 时，自动降级为 OpenAI 兼容两段式分批识图管线。
    - OpenAI API：稳定分批识图（<=10张/批）法证拉片 -> 抽离骨架（两段式）。
    """
    if engine in ("agy", "codex", "cli"):
        is_agy_target = engine == "agy"
        if engine == "cli":
            try:
                is_agy_target = select_cli_agent(cfg)[0] == "agy"
            except Exception:
                is_agy_target = False
        try:
            res = run_cli_combined_pipeline(
                raw_text=raw_text,
                image_paths=image_paths,
                engine=engine,
                cfg=cfg,
                progress_cb=progress_cb,
                model_override=model_override,
                domain_override=domain_override,
                drive_tag_override=drive_tag_override,
                available_domains=available_domains,
            )
            res["_runtime_meta"] = {
                "engine": engine,
                "model": model_override or "",
                "fallback_from": "",
                "fallback_reason": "",
            }
            return res
        except Exception as exc:
            if is_agy_target and allow_agy_http_fallback and is_agy_auth_or_proxy_error(exc):
                if has_http_api_fallback(cfg):
                    fb_model = resolve_openai_fallback_model(cfg, need_images=bool(image_paths))
                    reason = str(exc)[:220]
                    if log_cb:
                        log_cb(
                            f"⚠️ AGY 登录/代理异常（{reason}），自动降级至 HTTP 第三方 API (model={fb_model}) 继续拉片..."
                        )
                    if progress_cb:
                        progress_cb(f"⚠️ AGY 登录/代理异常，自动降级至 HTTP API ({fb_model})...", 42)
                    forensic_data = run_forensic_analysis(
                        raw_text=raw_text,
                        image_paths=image_paths,
                        engine="openai",
                        cfg=cfg,
                        progress_cb=progress_cb,
                        model_override=fb_model,
                    )
                    res = extract_framework_from_forensic(
                        forensic_data=forensic_data,
                        raw_text=raw_text,
                        engine="openai",
                        cfg=cfg,
                        progress_cb=progress_cb,
                        model_override=fb_model,
                        domain_override=domain_override,
                        drive_tag_override=drive_tag_override,
                        available_domains=available_domains,
                    )
                    res["_runtime_meta"] = {
                        "engine": "openai",
                        "model": fb_model,
                        "fallback_from": "agy",
                        "fallback_reason": reason,
                    }
                    return res
                raise RuntimeError(
                    f"{exc}（未配置 HTTP 第三方 API Key，无法自动降级；可在「系统设置」填写 OpenAI 兼容 API Key）"
                ) from exc
            raise

    forensic_data = run_forensic_analysis(
        raw_text=raw_text,
        image_paths=image_paths,
        engine=engine,
        cfg=cfg,
        progress_cb=progress_cb,
        model_override=model_override,
    )
    res = extract_framework_from_forensic(
        forensic_data=forensic_data,
        raw_text=raw_text,
        engine=engine,
        cfg=cfg,
        progress_cb=progress_cb,
        model_override=model_override,
        domain_override=domain_override,
        drive_tag_override=drive_tag_override,
        available_domains=available_domains,
    )
    res["_runtime_meta"] = {
        "engine": engine,
        "model": model_override or "",
        "fallback_from": "",
        "fallback_reason": "",
    }
    return res


def _pick_drive_tag(raw_tag: Any, explicit_tag: str, ctx: Dict[str, Any]) -> str:
    val = (explicit_tag or "").strip() or str(raw_tag or "").strip()
    if val:
        return val
    tags = ctx.get("drive_tags") or []
    return str(tags[0]) if tags else ""


def organize_material_with_ai(
    raw_text: str,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    domain_pack: Optional[Dict[str, Any]] = None,
    drive_tag: str = "",
    mode: str = "seed",
    existing_motifs: Optional[List[Dict[str, Any]]] = None,
    available_domains: Optional[List[Dict[str, Any]]] = None,
    allowed_domains: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    将用户投喂的任意外部语料按指定大类（故事/商业/知识/锐评/自定义）进行 AI 提炼：
    - mode="detail_only"：轻量单轮模式（专用于口播快车道），只抽 1~2 条步骤/提示词/硬数字/金句弹药（asset_kind="detail"），不跑母题脱壳；
    - mode="split_motif_details"：两轮独立 LLM 拆解——第 1 轮只做守门判定 + 实操细节抽离（不通过直接 skip 省第 2 轮）；
      第 2 轮基于第 1 轮细节与同大类已有母题，严格做母题脱壳抽象与分流（detail_only / attach_existing / new_motif）。
    - mode="seed"：浓缩为 1 条 100~220 字大白话成品种子（seed）+ 要素
    """
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    dom_id = ctx["id"]
    dom_name = ctx["name"]
    drive_label = ctx["drive_label"]
    drive_hint = (drive_tag or "").strip() or ctx["drive_tags_str"]
    guidelines_block = f"\n【{dom_name}领域专属提炼规范】\n{ctx['ai_guidelines']}" if ctx["ai_guidelines"] else ""
    mode_norm = (mode or "seed").strip().lower()

    if mode_norm == "detail_only":
        clean_raw = (raw_text or "").strip()
        if not clean_raw:
            return {
                "mode": "detail_only",
                "decision": "skip",
                "skip_reason": "输入正文为空",
                "detected_domain": dom_id,
                "existing_motif_id": 0,
                "motif": None,
                "details": [],
                "rounds_executed": 1,
            }
        sys_p = get_prompt("story_extract_details_gate", DEFAULT_EXTRACT_DETAILS_GATE_PROMPT)
        user_p = f"""当前任务：口播干货/商业/观点轻量化「存实操弹药」（单轮直出，不总结母题、不因缺少3年母题而拒绝收录）。
所属大类：【{dom_name}】（{dom_id}）{guidelines_block}

请从下列语料里提炼 1~2 条以后写口播稿能直接拿来当论据、步骤或对比数据的实操弹药（如具体操作步骤、提示词配方、真实成本/收益数字、踩坑事实、神比喻原话）：
- 标题用微信聊天白话（6~20字），`summary` 留空 `""`；
- 禁止 PPT 黑话，忠于原文数字和原话。

原文语料：
{clean_raw}

严格返回如下 JSON：
{{
  "detected_domain": "{dom_id}",
  "details": [
    {{
      "title": "6~20字大白话点明这个实操步骤 / 硬数字 / 原话金句",
      "drive_tag": "从【{ctx['drive_tags_str']}】选1个最贴切的",
      "summary": "",
      "content": "25~120字大白话：完整保留原文操作步骤、工具名/参数、成本收益数字或一字不改原话",
      "tags": ["1~2个短标签"],
      "elements": {{
        "characters": [],
        "settings": [],
        "props": ["只填原文真实存在的工具/物件/数字，没有留[]"],
        "conflicts": [],
        "quotes": ["只填原文原话，没有留[]"]
      }}
    }}
  ]
}}"""
        raw_resp = _run_llm(engine, cfg, sys_p, user_p, expect_json=True, model_override=model_override)
        parsed = _extract_json_block(raw_resp) if isinstance(raw_resp, str) else {}
        if not isinstance(parsed, dict):
            parsed = {}

        doms_for_prompt = available_domains or BUILTIN_DOMAINS
        dom_pack_map = {d["id"]: d for d in doms_for_prompt if d.get("id")}
        detected_dom = str(parsed.get("detected_domain") or dom_id).strip().lower()
        effective_dom_pack = dom_pack_map.get(detected_dom) or domain_pack
        eff_ctx = _resolve_prompt_domain_ctx(effective_dom_pack)
        eff_dom_id = eff_ctx["id"] or dom_id
        eff_dom_name = eff_ctx["name"] or dom_name

        default_det_drive = _pick_drive_tag("", drive_tag, eff_ctx)
        details_out: List[Dict[str, Any]] = []
        for det in (parsed.get("details") or [])[:2]:
            if not isinstance(det, dict):
                continue
            d_title = str(det.get("title") or "").strip()
            d_content = str(det.get("content") or "").strip()
            if not d_title and not d_content:
                continue
            d_tags = det.get("tags") or []
            if isinstance(d_tags, str):
                d_tags = [x.strip() for x in re.split(r"[,，、/\s]+", d_tags) if x.strip()]
            details_out.append(
                {
                    "title": d_title or d_content[:20],
                    "domain": eff_dom_id,
                    "drive_tag": _pick_drive_tag(det.get("drive_tag"), default_det_drive, eff_ctx),
                    "asset_kind": "detail",
                    "material_type": "snippet",
                    "granularity": "snippet",
                    "tags": [str(x).strip() for x in d_tags if str(x).strip()][:2] or [eff_dom_name],
                    "summary": "",
                    "content": d_content or d_title,
                    "emotion_tone": "",
                    "motif_meta": {},
                    "elements": _normalize_elements(det.get("elements")),
                }
            )

        if not details_out:
            first_line = next((ln.strip() for ln in clean_raw.splitlines() if ln.strip()), clean_raw)[:24]
            details_out.append(
                {
                    "title": first_line,
                    "domain": eff_dom_id,
                    "drive_tag": default_det_drive,
                    "asset_kind": "detail",
                    "material_type": "snippet",
                    "granularity": "snippet",
                    "tags": [eff_dom_name],
                    "summary": "",
                    "content": clean_raw[:240],
                    "emotion_tone": "",
                    "motif_meta": {},
                    "elements": {k: [] for k in ELEMENT_KEYS},
                }
            )

        return {
            "mode": "detail_only",
            "decision": "detail_only",
            "skip_reason": "",
            "detected_domain": eff_dom_id,
            "existing_motif_id": 0,
            "motif": None,
            "details": details_out,
            "rounds_executed": 1,
        }

    if mode_norm == "split_motif_details":
        doms_for_prompt = available_domains or BUILTIN_DOMAINS
        dom_pack_map = {d["id"]: d for d in doms_for_prompt if d.get("id")}
        dom_lines = "\n".join(
            f"- {d['id']}（{d['name']}）：{d.get('drive_label', '驱动标签')}候选 [{' / '.join(d.get('drive_tags') or [])}]"
            for d in doms_for_prompt
        )
        allowed_set = [str(x).strip().lower() for x in (allowed_domains or []) if str(x).strip()]
        allowed_block = (
            f"\n【允许自动入库的关注大类白名单】{', '.join(allowed_set)}（若语料真实内容不属于这些大类，必须直接返回 keep=false，严禁硬塞进其他大类）"
            if allowed_set
            else ""
        )

        # ---------- 第 1 轮：守门员 + 真实细节抽离（不总结母题） ----------
        round1_sys = get_prompt("story_extract_details_gate", DEFAULT_EXTRACT_DETAILS_GATE_PROMPT)
        round1_user = f"""当前预设大类：【{dom_name}】（{dom_id}）｜ 如语料实际属于其他大类，请按真实内容如实填入 detected_domain{allowed_block}

可选大类与驱动标签参考：
{dom_lines}{guidelines_block}

正反示例参考（第1轮只抽具体细节，不总结母题）：
- ❌ 原文只有“离开地球前必看20部电影”没实质内容 -> keep=false, skip_reason="纯引流标题党，没有具体片单和可用干货", details=[]
- ❌ 原文只是“某某公司发布了XX新模型支持抠图” -> keep=false, skip_reason="纯产品发版快讯，既无故事也无具体实操步骤或数字对比", details=[]
- ✅ 故事细节反梗概（必须抽具体弹药，不要写开头/中段/结局剧透）：1) 旧东西：磨毛的羽绒服袖口和穿了好几年的旧鞋；2) 刺耳原话：“这是哪家的保姆吧？”；3) 退缩原话：“你自己去吧，妈就不过去了，给你丢人。”；4) 翻盘动作：“那就让他们看着，我背的是我妈。”
- ✅ 细节去术语 ❌ 1091元克价破千的心理锚点 -> ✅ 金饰涨到1091元一克，买三金贵出几千块

待评估与抽细节的完整语料：
{raw_text.strip()}

严格返回如下合法 JSON：
{{
  "keep": true,
  "skip_reason": "若 keep=false，用15~30字写清淘汰原因（否则留空）",
  "detected_domain": "该内容实际最匹配的大类 id（如 story / business / knowledge / commentary）",
  "core_gist": "20~50字微信聊天大白话：用一句话说清这段内容到底讲了什么事实/事迹/做法（供下一轮母题判定）",
  "details": [
    {{
      "title": "6~20字大白话点明这个巧思动作 / 原话金句 / 硬数字 / 实操步骤 / 误会引信（禁止开头/中段/结局分段剧透）",
      "drive_tag": "从所属大类驱动标签选1个最贴切的",
      "summary": "",
      "content": "25~100字大白话：原文里的动作设计、一字不改原话、真实数字或具体操作步骤，不编造、不凑数",
      "tags": ["1个短标签"],
      "elements": {{
        "characters": [],
        "settings": [],
        "props": ["只填原文里真的有的物件/工具/数字，没有就留[]"],
        "conflicts": [],
        "quotes": ["只填原文原话，没有就留[]"]
      }}
    }}
  ]
}}"""

        raw_r1 = _run_llm(engine, cfg, round1_sys, round1_user, expect_json=True, model_override=model_override)
        parsed_r1 = _extract_json_block(raw_r1) if isinstance(raw_r1, str) else {}
        if not isinstance(parsed_r1, dict):
            parsed_r1 = {}

        keep_flag = parsed_r1.get("keep")
        if keep_flag is None:
            keep_flag = bool(parsed_r1.get("details"))
        skip_reason = str(parsed_r1.get("skip_reason") or "").strip()

        detected_dom = str(parsed_r1.get("detected_domain") or "").strip().lower()
        effective_dom_pack = dom_pack_map.get(detected_dom) or domain_pack
        eff_ctx = _resolve_prompt_domain_ctx(effective_dom_pack)
        eff_dom_id = eff_ctx["id"]
        eff_dom_name = eff_ctx["name"]
        eff_ms = eff_ctx["motif_schema"]

        if allowed_set and eff_dom_id not in allowed_set:
            keep_flag = False
            if not skip_reason:
                skip_reason = f"实际属于「{eff_dom_name}」，不在当前关注大类内"

        raw_details = parsed_r1.get("details") if isinstance(parsed_r1.get("details"), list) else []
        default_det_drive = _pick_drive_tag("", drive_tag, eff_ctx)
        details_out: List[Dict[str, Any]] = []
        for det in raw_details[:3]:
            if not isinstance(det, dict):
                continue
            d_title = str(det.get("title") or "").strip()
            d_content = str(det.get("content") or "").strip()
            if not d_title and not d_content:
                continue
            d_tags = det.get("tags") or []
            if isinstance(d_tags, str):
                d_tags = [x.strip() for x in re.split(r"[,，、/\s]+", d_tags) if x.strip()]
            d_drive = _pick_drive_tag(det.get("drive_tag"), default_det_drive, eff_ctx)
            details_out.append(
                {
                    "title": d_title or d_content[:20],
                    "domain": eff_dom_id,
                    "drive_tag": d_drive,
                    "asset_kind": "detail",
                    "material_type": "snippet",
                    "granularity": "snippet",
                    "tags": [str(x).strip() for x in d_tags if str(x).strip()][:2] or [eff_dom_name],
                    "summary": "",
                    "content": d_content or d_title,
                    "emotion_tone": "",
                    "motif_meta": {},
                    "elements": _normalize_elements(det.get("elements")),
                }
            )

        if not keep_flag or not details_out:
            return {
                "mode": "split_motif_details",
                "decision": "skip",
                "skip_reason": skip_reason or "内容缺少可复用套路与具体可用细节，第1轮守门已跳过",
                "detected_domain": eff_dom_id,
                "existing_motif_id": 0,
                "motif": None,
                "details": [],
                "rounds_executed": 1,
            }

        # ---------- 第 2 轮：母题脱壳判定与归属分流（不抽细节） ----------
        motif_list = existing_motifs or []
        same_dom_motifs = [m for m in motif_list if (m.get("domain") or "story") == eff_dom_id]
        other_motifs = [m for m in motif_list if (m.get("domain") or "story") != eff_dom_id]
        prioritized_motifs = (same_dom_motifs + other_motifs)[:45]
        if prioritized_motifs:
            motif_lines = "\n".join(
                f"- ID={m['id']} [{m.get('domain', 'story')}] {m.get('title', '')}"
                + (f"（{m['summary'][:36]}）" if m.get("summary") else "")
                for m in prioritized_motifs
            )
        else:
            motif_lines = "（当前库里暂无已有母题）"

        details_brief = "\n".join(
            f"- {idx}. {d['title']}：{d['content']}" for idx, d in enumerate(details_out, 1)
        )
        core_gist = str(parsed_r1.get("core_gist") or "").strip() or details_out[0]["content"]
        eff_guidelines = (
            f"\n【{eff_dom_name}领域母题规范】\n{eff_ctx['ai_guidelines']}"
            if eff_ctx.get("ai_guidelines")
            else ""
        )

        eff_track = str((effective_dom_pack or {}).get("track") or ("story" if eff_dom_id == "story" else "talk")).strip().lower()
        if eff_track == "story":
            motif_examples_block = """- ✅ 仅具体工具版本参数 / 单条台词碎片（撑不起 5 个不同标题） -> decision="detail_only", existing_motif_id=0, motif=null
- ✅ 库里已有等价母题（换了近义词也算） -> decision="attach_existing", existing_motif_id=<已有ID>, motif=null
- ✅ 故事长青母题（lifecycle="evergreen", ttl_days=0）：title="怕给你丢人想往后躲，你偏当众把他捧起来"，side_a="在大家都体面的场合被人看不起，自己也怕连累对方丢脸，想偷偷走开"，side_b="不跟嘴碎的人吵架，直接当着所有人面做件显眼的事认下他"，engine="这件事正好还了对方当年为他做过的同款情分，所以一下看哭"，content="照着写凑齐4样：1) 大家都光鲜的场合+旁人一句看不起；2) 一件旧东西+一句“我自己去别给你丢人”；3) 主角不怼人，当众做个显眼动作认下他；4) 提一嘴当年对方也这么对自己（别当众卖惨或教育旁人，只轻描淡写提一个具体动作，留给观众和旁人自己反应）。可换：婚礼接爸、领奖请老师上台、聚会拉老友坐主位。"
- ✅ 故事治愈母题（lifecycle="evergreen", ttl_days=0）：title="快撑不住时，被身边平常小事悄悄接住"，side_a="一个人硬扛着委屈快崩溃，不好意思开口求人"，side_b="身边人没讲大道理，只是顺手留了碗热饭或拉他坐下"，engine="全程不用坏人，就靠这点不声张的好让人看哭"，content="照着写凑齐3样：1) 主角忍着累或委屈；2) 一个不起眼的小照顾；3) 当场卸下防备的小动作。可换：加班回家、异地生病、刚被辞退。" """
            motif_content_hint = "90~150字真大白话，按“照着写凑齐几样：1)... 2)... 3)... 4)...（别当众卖惨或教育旁人）”写给没看过原文的人看，最后给 3 个能直接换的新场景"
        else:
            motif_examples_block = """- ❌ 把单条观点/标题当母题（错误）：`别靠嘴反复叮嘱，把规矩写进流程卡住`、`榜单第一名可能是刷出来的假货`（只能拍 1 条，不是母题！）
- ❌ 拿空泛分类词当母题（错误）：`避坑打假`、`干货教程`、`商业拆解`
- ✅ 仅某个软件按钮步骤 / 一次性行情数字 -> decision="detail_only", existing_motif_id=0, motif=null
- ✅ 库里已有等价母题（换了近义词也算） -> decision="attach_existing", existing_motif_id=<已有ID>, motif=null
- ✅ 行业长青母题（lifecycle="evergreen", ttl_days=0，必须逐条通过下方【当前生效的长青母题判定标准】）：
  - 生活示例：title="过年总被问对象" / "过年总被问成绩"（applicable_niches=[]，大部分赛道都能套，每年都能反复拍 10 条不同标题！）
  - 商业示例：title="看起来排第一或很火的东西，到底是不是刷出来的"，applicable_niches=[]，side_a="大家看到排第一、下载多、标着安全，就觉得靠谱直接信"，side_b="用真例子或 3 步自查法戳破刷量和水分"，engine="帮普通人省钱避坑，今年拍AI榜、明年拍餐厅榜、后年拍家电榜都有人看"，content="照着拍凑齐3样：1) 大家最爱信的榜单/认证/排队现象；2) 1个翻车或刷量真例子；3) 普通人1分钟照抄的验真办法。可换：AI插件榜、网红餐厅榜、家电数码评测榜。"
  - 垂直长青示例：title="同一个工具，别人神你用蠢，差在喂给它的规矩文档"，applicable_niches=["AI工具/教程"]，lifecycle="evergreen", ttl_days=0（只有垂直赛道合适时才标 applicable_niches）
- ❌ 不符合下方【当前生效的长青母题判定标准】的，严禁标 evergreen，只能选 `detail_only` 或 `short_term`！
- ✅ 短期热点母题（lifecycle="short_term", ttl_days=7/14/30）：title="某新功能刚上线，普通人到底值不值得冲"，ttl_days=14（这半个月能拍好几条不同角度，过期自动删除）"""
            motif_content_hint = "90~150字真大白话，按“照着拍凑齐3样：1) 大家最常信/最常踩的坑；2) 真例子或对比；3) 普通人照抄的几步做法；可换哪3个行业或工具再拍”来写，确保下面能一口气写出5个不同标题"

        criteria_block = format_evergreen_criteria_for_prompt()
        round2_sys = get_prompt("story_classify_motif_route", DEFAULT_CLASSIFY_MOTIF_ROUTE_PROMPT)
        round2_user = f"""已判定所属大类：【{eff_dom_name}】（{eff_dom_id}｜轨道：{eff_track}）
可选驱动标签：[{' / '.join(eff_ctx.get('drive_tags') or [])}]{eff_guidelines}

【当前生效的长青母题判定标准（可在前端随时增删改，请严格逐条核对）】
{criteria_block}

【第 1 轮提炼结果】
- 原文核心：{core_gist}
- 已抽取细节：
{details_brief}

【原文本参考片段】
{raw_text.strip()[:1500]}

【库里已有母题清单（只要核心意思相同，哪怕换了近义词也必须返回 attach_existing，严禁新建双胞胎！）】
{motif_lines}

母题检验标准与示例（问一句：“它下面能不能一口气写出 5 个不同标题？”）：
{motif_examples_block}

请严格返回合法 JSON：
{{
  "decision": "detail_only | attach_existing | new_motif",
  "existing_motif_id": 0,
  "motif": {{
    "title": "6~18字真大白话行业母题名（能长出5个不同标题的树干，不是单条观点句，也不要空泛分类词）",
    "drive_tag": "从【{eff_ctx['drive_tags_str']}】选1个最贴切的",
    "lifecycle": "evergreen 或 short_term",
    "ttl_days": 0,
    "summary": "25字以内真大白话一句话说清这个母题（不要写死原片人名/单个软件版本）",
    "content": "{motif_content_hint}",
    "tags": ["1~2个短标签"],
    "motif_meta": {{
      "core_theme": "1句大白话核心主题/人生命题（完全脱离原片具体人物、道具和台词，如：为什么总是在等而不是享受当下；同一主题可演化多种完全不同的拍法）",
      "side_a": "{eff_ms['side_a_label']}（25字以内大白话）",
      "side_b": "{eff_ms['side_b_label']}（25字以内大白话）",
      "engine": "{eff_ms['engine_label']}（25字以内大白话，说清为啥能反复火）",
      "applicable_niches": []
    }}
  }}
}}
注意：
1. 若要标 lifecycle="evergreen"，必须逐条满足上方【当前生效的长青母题判定标准】；不满足则只能选 `detail_only` 或 `short_term`；
2. 若 lifecycle="evergreen"，ttl_days 固定填 0；若 lifecycle="short_term"，ttl_days 只能从 7 / 14 / 30 里选一个（到期系统自动删除）；
3. `applicable_niches`：大部分赛道/普通人都能套用的通用母题**必须填空数组 `[]`**；仅适合特定垂直领域的母题才填 1~2 个简短中文领域名（如 `["AI工具/教程"]`、`["职场管理"]`）。"""

        raw_r2 = _run_llm(engine, cfg, round2_sys, round2_user, expect_json=True, model_override=model_override)
        parsed_r2 = _extract_json_block(raw_r2) if isinstance(raw_r2, str) else {}
        if not isinstance(parsed_r2, dict):
            parsed_r2 = {}

        raw_decision = str(parsed_r2.get("decision") or "").strip().lower()
        existing_motif_id = 0
        try:
            existing_motif_id = int(parsed_r2.get("existing_motif_id") or 0)
        except Exception:
            existing_motif_id = 0
        valid_motif_ids = {int(m["id"]) for m in motif_list if m.get("id")}

        raw_motif = parsed_r2.get("motif") if isinstance(parsed_r2.get("motif"), dict) else None
        if raw_decision not in ("detail_only", "attach_existing", "new_motif"):
            if existing_motif_id > 0:
                raw_decision = "attach_existing"
            elif raw_motif and str(raw_motif.get("title") or "").strip():
                raw_decision = "new_motif"
            else:
                raw_decision = "detail_only"

        motif_obj: Optional[Dict[str, Any]] = None
        if raw_decision == "new_motif" and raw_motif and str(raw_motif.get("title") or "").strip():
            m_tags = raw_motif.get("tags") or []
            if isinstance(m_tags, str):
                m_tags = [x.strip() for x in re.split(r"[,，、/\s]+", m_tags) if x.strip()]
            motif_drive = _pick_drive_tag(raw_motif.get("drive_tag"), drive_tag, eff_ctx)
            raw_lc = str(raw_motif.get("lifecycle") or "evergreen").strip().lower()
            try:
                raw_ttl = int(raw_motif.get("ttl_days") or 0)
            except Exception:
                raw_ttl = 0
            if raw_lc == "short_term" or raw_ttl > 0:
                norm_lc = "short_term"
                norm_ttl = min((7, 14, 30), key=lambda d: (abs(d - (raw_ttl or 14)), d))
            else:
                norm_lc = "evergreen"
                norm_ttl = 0
            motif_obj = {
                "title": str(raw_motif.get("title") or "").strip(),
                "domain": eff_dom_id,
                "drive_tag": motif_drive,
                "asset_kind": "motif",
                "lifecycle": norm_lc,
                "ttl_days": norm_ttl,
                "material_type": "story_seed",
                "granularity": "story_seed",
                "tags": [str(x).strip() for x in m_tags if str(x).strip()][:2] or [eff_dom_name],
                "summary": str(raw_motif.get("summary") or "").strip(),
                "content": str(raw_motif.get("content") or "").strip() or str(raw_motif.get("summary") or "").strip(),
                "emotion_tone": "",
                "motif_meta": _normalize_motif_meta(raw_motif.get("motif_meta")),
                "elements": {k: [] for k in ELEMENT_KEYS},
            }

        if raw_decision == "attach_existing":
            if existing_motif_id <= 0 or (valid_motif_ids and existing_motif_id not in valid_motif_ids):
                existing_motif_id = 0
                raw_decision = "new_motif" if motif_obj else "detail_only"
        elif raw_decision == "new_motif" and not motif_obj:
            raw_decision = "detail_only"

        result_payload: Dict[str, Any] = {
            "mode": "split_motif_details",
            "decision": raw_decision,
            "skip_reason": "",
            "detected_domain": eff_dom_id,
            "existing_motif_id": existing_motif_id if raw_decision == "attach_existing" else 0,
            "motif": motif_obj,
            "details": details_out,
            "rounds_executed": 2,
        }
        if motif_obj:
            result_payload.update(motif_obj)
        return result_payload

    system_prompt = get_prompt(
        "story_organize_seed",
        (
            "你是短视频实战编剧。不管输入是长文、新闻还是评论，请去掉水话，用大白话整理成 100~220 字能直接拿来拍/讲的素材种子。\n"
            "严禁“错配、滤镜、赋能、底层逻辑、认知落差、情绪闭环”等 PPT 公文词和作文点评腔。\n"
            "只保留原文真实的精确数字、具体物件、场景细节和原话金句。严格输出合法 JSON。"
        ),
    )
    user_prompt = f"""所属大类：【{dom_name}】（{dom_id}）
可选{drive_label}：{drive_hint}{guidelines_block}

请将以下语料用大白话整理成 100~220 字直接可用的素材种子：

{raw_text.strip()}

严格返回如下 JSON 格式（elements 中原文没有的项留 []，不要硬凑）：
{{
  "title": "10~20字直白标题（一眼看懂反差）",
  "drive_tag": "从【{ctx['drive_tags_str']}】选1个最贴切的",
  "material_type": "story_seed",
  "tags": ["1~2个短标签"],
  "summary": "25字以内大白话一句话看点",
  "content": "100~220字大白话完整叙事/干货脉络（保留具体数字、物件与原话，不写公文套话）",
  "emotion_tone": "",
  "elements": {{
{ctx['elem_lines']}
  }}
}}"""
    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    mtype = _normalize_material_type(str(parsed.get("material_type") or "story_seed"))
    tags = parsed.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
    final_drive = _pick_drive_tag(parsed.get("drive_tag"), drive_tag, ctx)
    return {
        "mode": "seed",
        "title": str(parsed.get("title") or raw_text.strip()[:22]).strip(),
        "domain": dom_id,
        "drive_tag": final_drive,
        "asset_kind": "seed",
        "material_type": mtype,
        "granularity": mtype,
        "tags": [str(x).strip() for x in tags if str(x).strip()][:2] or [dom_name],
        "summary": str(parsed.get("summary") or "").strip(),
        "content": str(parsed.get("content") or raw_text.strip()).strip(),
        "emotion_tone": str(parsed.get("emotion_tone") or "").strip(),
        "motif_meta": {},
        "elements": _normalize_elements(parsed.get("elements")),
    }


def brainstorm_story_seeds_with_ai(
    framework: Optional[Dict[str, Any]],
    account_info: Optional[Dict[str, Any]],
    hotspots: List[Dict[str, Any]],
    direction: str,
    count: int,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    domain_pack: Optional[Dict[str, Any]] = None,
    drive_tag: str = "",
    asset_kind: str = "seed",
) -> List[Dict[str, Any]]:
    """
    AI 反向批量生成原创素材（支持生成完整因果种子 `seed` 或可复用抽象母题 `motif`）：
    可结合选定大类规范、驱动标签、爆款框架情绪曲线、账号定位与近期全网热点。
    """
    target_n = max(1, min(8, int(count or 5)))
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    dom_id = ctx["id"]
    dom_name = ctx["name"]
    kind_norm = "motif" if (asset_kind or "").strip().lower() == "motif" else "seed"
    ms = ctx["motif_schema"]
    drive_hint = (drive_tag or "").strip() or ctx["drive_tags_str"]
    guidelines_block = f"\n【{dom_name}领域生成规范】\n{ctx['ai_guidelines']}" if ctx["ai_guidelines"] else ""

    fw_block = "（未限定框架，请自由选择该领域最易出爆款的认知/情绪反差结构）"
    if framework:
        abstract_slots = [
            f"- {s.get('slot_name', '')}: {s.get('abstract_structure', '')}"
            for s in (framework.get("slots") or [])
        ]
        fw_block = (
            f"参照爆款框架：《{framework.get('title')}》\n"
            f"底层引擎：{framework.get('core_engine')}\n"
            f"情绪曲线：{framework.get('emotion_arc')}\n"
            f"抽象结构槽位：\n" + "\n".join(abstract_slots)
        )

    acc_block = (
        f"\n【目标账号定位】\n账号：{account_info.get('name')}（{account_info.get('platform')} / {account_info.get('category')}）\n"
        f"定位：{account_info.get('positioning')}\n核心受众与视觉记忆：{account_info.get('visual_memory')}"
        if account_info
        else ""
    )

    hot_block = ""
    if hotspots:
        hot_lines = [
            f"- {h.get('title', '')}"
            + (f"（领域:{h.get('domain')} / 情绪:{h.get('emotion')} / 切口:{h.get('graft_angle')}）" if (h.get("domain") or h.get("graft_angle")) else "")
            for h in hotspots[:12]
        ]
        hot_block = "\n【可借势的近期全网热点灵感】\n" + "\n".join(hot_lines)

    if kind_norm == "motif":
        system_prompt = get_prompt(
            "story_brainstorm_motifs",
            (
                "你是顶级内容策略总监与母题库架构师。你的任务是批量设计【可反复复用的抽象母题模具（Motifs）】。\n"
                "严格遵守：\n"
                "1. 母题不是一次性故事，不要写死具体姓名或单一品牌，要写清可迁移的矛盾结构、双方立场与反转引擎；\n"
                "2. 每个母题必须给出清晰的 side_a / side_b / engine 以及配套 5 维元素模板；\n"
                "3. 生成的多条母题之间切口必须差异化，严禁同义重复；\n"
                "4. 必须严格输出合法 JSON 对象。"
            ),
        )
        schema_block = f"""{{
  "seeds": [
    {{
      "title": "抽象母题名称（10~22字，去人名/品牌名）",
      "drive_tag": "从【{ctx['drive_tags_str']}】选一或按指定驱动",
      "summary": "一句话看点与可复用价值（35字以内）",
      "content": "120~240字母题拆解说明：如何起局、制造信息差或认知落差、如何换壳套拍到不同垂直场景",
      "emotion_tone": "基调标签",
      "tags": ["适用子场景1", "适用子场景2"],
      "motif_meta": {{
        "core_theme": "1句大白话核心主题/底层道理（脱离具体人物道具，可衍生多种拍法）",
        "side_a": "{ms['side_a_label']}",
        "side_b": "{ms['side_b_label']}",
        "engine": "{ms['engine_label']}"
      }},
      "elements": {{
{ctx['elem_lines']}
      }}
    }}
  ]
}}"""
    else:
        system_prompt = get_prompt(
            "story_brainstorm_seeds",
            (
                "你是顶级短视频内容策划总监。你的任务是批量产出【150~300 字高密度原创种子（Seeds）】。\n"
                "严格遵守：\n"
                "1. 每个种子必须具备完整前因后果或严谨论证链（含具象物件/硬数字/误区对比/原声金句），拒绝空洞口号；\n"
                "2. 如果参考了爆款框架，只能借用其结构与情绪/认知曲线，严禁复刻原片具体案例；\n"
                "3. 多个种子之间必须跨越不同行业、关系与切口，绝不雷同；\n"
                "4. 必须严格输出合法 JSON 对象。"
            ),
        )
        schema_block = f"""{{
  "seeds": [
    {{
      "title": "种子标题（10~22字，一眼看懂反差与核心看点）",
      "drive_tag": "从【{ctx['drive_tags_str']}】选一或按指定驱动",
      "summary": "一句话看点钩子（35字以内）",
      "content": "150~300字高密度完整正文：包含起因/切口、关键细节（物件/数字/数据）、反转或破局点、自然口语金句",
      "emotion_tone": "情绪或表达基调",
      "tags": ["适用标签1", "适用标签2"],
      "elements": {{
{ctx['elem_lines']}
      }}
    }}
  ]
}}"""

    user_prompt = f"""请一次原创构思 {target_n} 个差异化的【{dom_name}】{'抽象母题模具' if kind_norm == 'motif' else '高密度素材种子'}：

【目标大类与二级驱动】
大类：{dom_name}（{dom_id}）
{ctx['drive_label']}方向：{drive_hint}{guidelines_block}

【结构参照】
{fw_block}{acc_block}{hot_block}

【用户指定题材方向 / 关键词】
{direction.strip() or '无特定限制，请在该大类下跨细分场景自由发散，贴近真实痛点与强反差'}

严格返回如下 JSON：
{schema_block}"""

    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    raw_seeds = parsed.get("seeds") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])

    out: List[Dict[str, Any]] = []
    for item in raw_seeds or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if not title and not content:
            continue
        tags = item.get("tags") or []
        if isinstance(tags, str):
            tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
        item_drive = _pick_drive_tag(item.get("drive_tag"), drive_tag, ctx)
        out.append(
            {
                "title": title or content[:22],
                "domain": dom_id,
                "drive_tag": item_drive,
                "asset_kind": kind_norm,
                "material_type": "story_seed",
                "granularity": "story_seed",
                "tags": [str(x).strip() for x in tags if str(x).strip()] or [dom_name, "原创"],
                "summary": str(item.get("summary") or content[:60]).strip(),
                "content": content,
                "emotion_tone": str(item.get("emotion_tone") or item_drive).strip(),
                "motif_meta": _normalize_motif_meta(item.get("motif_meta")) if kind_norm == "motif" else {},
                "elements": _normalize_elements(item.get("elements")),
            }
        )
    return out[:target_n]


def extract_material_elements_with_ai(
    title: str,
    content: str,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    domain_pack: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """仅基于已有素材标题与正文，按所属大类语义提炼/刷新 5 维 AI 要素、二级驱动与一句话亮点"""
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    system_prompt = get_prompt(
        "story_extract_elements",
        (
            "你是内容要素提炼专家。请从给定素材正文中按所属大类的 5 维字段精准抽离可复用要素，并严格输出合法 JSON。\n"
            "注意保持忠于原文事实与原金句/硬数据表达，不要凭空捏造原文没有的关键情节。"
        ),
    )
    user_prompt = f"""请按【{ctx['name']}】领域维度提炼以下素材的 5 维结构化要素：

【所属大类】{ctx['name']}（{ctx['drive_label']}候选：{ctx['drive_tags_str']}）
【标题】{title.strip()}
【正文】
{content.strip()}

严格返回 JSON：
{{
  "summary": "一句话概括核心看点/反差感（35字以内）",
  "drive_tag": "从【{ctx['drive_tags_str']}】中选择最贴切的一个",
  "emotion_tone": "基调（2~8字）",
  "tags": ["适用标签1", "适用标签2"],
  "elements": {{
{ctx['elem_lines']}
  }}
}}"""
    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    tags = parsed.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
    return {
        "summary": str(parsed.get("summary") or "").strip(),
        "drive_tag": _pick_drive_tag(parsed.get("drive_tag"), "", ctx),
        "emotion_tone": str(parsed.get("emotion_tone") or "").strip(),
        "tags": [str(x).strip() for x in tags if str(x).strip()],
        "elements": _normalize_elements(parsed.get("elements")),
    }


def _format_material_for_fusion(
    material: Dict[str, Any],
    role: str,
    domain_pack: Optional[Dict[str, Any]] = None,
) -> str:
    """按用户为每条素材指定的取材角色与大类语义，组装喂给 AI 的精准上下文"""
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    elem_labels = ctx["elem_label_map"]
    ms = ctx["motif_schema"]
    role_key = role if role in MATERIAL_ROLE_DESCRIPTIONS else "auto_blend"
    role_labels_custom = (domain_pack or {}).get("role_labels") if isinstance(domain_pack, dict) else {}
    role_desc = (
        (role_labels_custom.get(role_key) if isinstance(role_labels_custom, dict) else "")
        or MATERIAL_ROLE_DESCRIPTIONS[role_key]
    )

    asset_kind = str(material.get("asset_kind") or "seed").strip().lower()
    kind_cn = {"motif": "母题模具", "detail": "细节零件", "seed": "完整种子"}.get(asset_kind, "素材")
    elems = _normalize_elements(material.get("elements"))
    lines = [
        f"- [{kind_cn}]《{material.get('title', '')}》 | 驱动: {material.get('drive_tag') or '-'} | 指定用途: 【{role_desc}】"
    ]
    if material.get("summary"):
        lines.append(f"  核心看点: {material.get('summary')}")

    motif_meta = _normalize_motif_meta(material.get("motif_meta"))
    if asset_kind == "motif" or any(motif_meta.values()):
        theme_line = (
            f"    - 核心主题（可完全跳出原片骨架、围绕此道理重造新拍法）: {motif_meta['core_theme']}\n"
            if motif_meta.get("core_theme")
            else ""
        )
        lines.append(
            "  母题结构引擎:\n"
            f"{theme_line}"
            f"    - {ms['side_a_label']}: {motif_meta.get('side_a') or '—'}\n"
            f"    - {ms['side_b_label']}: {motif_meta.get('side_b') or '—'}\n"
            f"    - {ms['engine_label']}: {motif_meta.get('engine') or '—'}"
        )

    role_to_elem_keys = {
        "characters": ["characters", "settings"],
        "props": ["props"],
        "conflicts": ["conflicts", "settings"],
        "quotes": ["quotes"],
    }
    focus_keys = role_to_elem_keys.get(role_key)
    if focus_keys:
        picked = []
        for k in focus_keys:
            if elems.get(k):
                picked.append(f"{elem_labels.get(k, k)}: {'; '.join(elems[k])}")
        if picked:
            lines.append("  优先提取维度:\n    " + "\n    ".join(picked))
        if material.get("content"):
            lines.append(f"  原文参考（仅作语境理解，严禁越界照搬其他维度）: {material.get('content')}")
    else:
        populated = [f"{elem_labels.get(k, k)}: {'; '.join(elems[k])}" for k in ELEMENT_KEYS if elems.get(k)]
        if populated:
            lines.append("  结构化要素:\n    " + "\n    ".join(populated))
        if material.get("content"):
            lines.append(f"  完整正文: {material.get('content')}")

    return "\n".join(lines)


def fuse_outline_with_ai(
    framework: Optional[Dict[str, Any]],
    materials: List[Dict[str, Any]],
    custom_idea: str,
    pov_variant: str,
    account_info: Optional[Dict[str, Any]],
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    material_roles: Optional[Dict[str, str]] = None,
    domain_pack: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """将可选爆款框架与多条指定了取材角色的母题/细节/种子融合，生成槽位填空原创改编大纲"""
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    roles_map = material_roles or {}
    mats_text = (
        "\n\n".join(
            _format_material_for_fusion(
                m,
                str(roles_map.get(str(m.get("id")), roles_map.get(m.get("id"), "auto_blend")) or "auto_blend"),
                domain_pack=domain_pack,
            )
            for m in materials
        )
        if materials
        else "（未单独选择素材，请主要依据下方新选题构想进行原创构思）"
    )
    acc_block = (
        f"\n【目标账号定位】\n账号：{account_info.get('name')}（{account_info.get('platform')} / {account_info.get('category')}）\n定位：{account_info.get('positioning')}\n视觉记忆：{account_info.get('visual_memory')}"
        if account_info
        else ""
    )
    dom_guidelines = f"\n【{ctx['name']}领域创作约束】\n{ctx['ai_guidelines']}" if ctx["ai_guidelines"] else ""

    if framework:
        system_prompt = get_prompt(
            "story_fuse_with_framework",
            (
                "你是顶级短视频全品类编剧与策划。你的任务是【套壳原创 + 母题/细节按角色精准组装】：\n"
                "1. 严格保持指定框架的抽象结构、节奏与转折不动，把原片案例彻底替换成用户选定的母题引擎、细节零件与新选题，严禁抄袭原片具体名词与原台词；\n"
                "2. 严格遵守每条素材指定的【用途角色】（如核心母题模具只借冲突机制、细节只取硬数字/物件/金句等），做到精准嫁接而不生硬拼贴。\n"
                "请严格返回合法 JSON。"
            ),
        )
        slots_text = json.dumps(framework.get("slots") or [], ensure_ascii=False, indent=2)
        fw_block = f"""【选定爆款框架】
名称：{framework.get('title')}
底层引擎：{framework.get('core_engine')}
情绪/节奏曲线：{framework.get('emotion_arc')}
叙事视角选择：{pov_variant or '原版视角'}

【框架抽象槽位清单】
{slots_text}"""
        slot_req = "（filled_slots 必须与原框架槽位一一对应）"
        fallback_title = f"{framework.get('title')}·新编"
    else:
        system_prompt = get_prompt(
            "story_fuse_free_mode",
            (
                "你是顶级短视频全品类编剧与策划。当前为【自由重组模式】（不套用固定框架）：\n"
                "请结合用户为每条素材（母题/细节/种子）指定的【用途角色】与新选题构想，自主设计 5~7 个兼具黄金前3秒钩子、张力递进、反差转折与闭环余韵的爆款结构槽位，完成原创融合大纲。\n"
                "请严格返回合法 JSON。"
            ),
        )
        fw_block = f"""【重组模式】
自由重组（不套用固定框架，由 AI 根据母题与细节化学反应自主规划 5~7 个节奏槽位）
叙事视角要求：{pov_variant or '由 AI 自动选择最有张力的视角'}"""
        slot_req = "（filled_slots 请自主规划 5~7 个高完播率节奏槽位）"
        fallback_title = "自由重组·原创剧本"

    user_prompt = f"""请进行融合改编（第一步：槽位大纲设计）：

【所属内容大类】{ctx['name']}（{ctx['id']}）{dom_guidelines}

{fw_block}

【选定母题与细节素材及各自取材角色】
{mats_text}

【用户补充新选题 / 改编要求】
{custom_idea.strip() or '无额外补充，请充分发挥母题与细节之间的化学反应完成原创融合'}{acc_block}

【去 AI 味硬要求】若上述母题或素材原文里带有生硬书面腔或 PPT 公文词（如“错配/滤镜/闭环/底层机制”），填充大纲时必须全部转写为日常大白话和真实口语，禁止照抄进大纲。

请输出 JSON 格式{slot_req}：
{{
  "title": "原创剧本标题（具有点击欲，12~25字）",
  "outline_summary": "100字以内的一句话梗概与核心看点",
  "filled_slots": [
    {{
      "slot_name": "槽位名称（如 槽1：开局反差钩子）",
      "abstract_structure": "该槽位的抽象功能结构（保留大括号变量）",
      "new_element": "本次填入的具体人物/玩家、核心物件/硬数字、事件/机制与金句设计",
      "visual_notes": "画面构图、景别节奏或口播图表/提词提示"
    }}
  ]
}}"""

    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    filled = []
    for idx, item in enumerate(parsed.get("filled_slots") or [], 1):
        if isinstance(item, dict):
            filled.append(
                {
                    "slot_name": str(item.get("slot_name") or f"槽{idx}").strip(),
                    "abstract_structure": str(item.get("abstract_structure") or "").strip(),
                    "new_element": str(item.get("new_element") or "").strip(),
                    "visual_notes": str(item.get("visual_notes") or "").strip(),
                }
            )

    return {
        "title": str(parsed.get("title") or fallback_title).strip(),
        "outline_summary": str(parsed.get("outline_summary") or "").strip(),
        "filled_slots": filled,
    }


def generate_script_with_ai(
    fusion: Dict[str, Any],
    framework: Dict[str, Any],
    materials: List[Dict[str, Any]],
    output_format: str,
    extra_instruction: str,
    account_info: Optional[Dict[str, Any]],
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    domain_pack: Optional[Dict[str, Any]] = None,
) -> str:
    """根据已生成的槽位大纲，扩写成纯对白故事剧本 / AI 漫剧分镜剧本 / 口播干货逐字稿（Markdown）"""
    ctx = _resolve_prompt_domain_ctx(domain_pack)
    fmt = (output_format or "comic_storyboard").strip().lower()
    slots_text = json.dumps(fusion.get("filled_slots") or [], ensure_ascii=False, indent=2)
    acc_hint = (
        f"\n目标账号风格：{account_info.get('name')} | {account_info.get('positioning')} | 视觉：{account_info.get('visual_memory')}"
        if account_info
        else ""
    )

    if fmt == "dialogue":
        format_spec = get_prompt(
            "story_script_format_dialogue",
            """输出格式要求：【纯对白 / 旁白故事剧本（Markdown）】
1. 顶部给出【剧名】、【推荐标题备选 3 个】、【预估时长】；
2. 按场次（第一场、第二场……）分段展开；
3. 每场只用极简的 `[场景/动作提示]` 括号辅助，核心全部是**极度口语化、有呼吸感、不端着、像真人在说话的台词与旁白**；
4. 禁止使用“在这个物欲横流的社会”“然而命运却”等 AI 书面八股腔；
5. 高光情绪台词必须有层次递进与留白停顿标记（如 `（停顿1秒）`）。""",
        )
    elif fmt == "talking_head":
        format_spec = get_prompt(
            "story_script_format_talking_head",
            """输出格式要求：【口播干货 / 商业拆解逐字稿（Markdown）】
1. 顶部给出【主标题】、【推荐封面标题备选 3 个（带数字/反差）】、【预估口播时长】；
2. 黄金前 3 秒开篇钩子：必须直接抛出反常识认知冲突或硬数字，禁止“大家好今天聊聊”；
3. 正文按节拍分段标注（如 `### 01 认知反转`、`### 02 账本/机制拆解`、`### 03 神类比点题`），每段附：
   - **口播逐字稿**：短句为主、节奏紧凑、带重音加粗与呼吸换气停顿 `（停顿）`，保留大白话类比与硬数字；
   - `[B-roll / 花字贴片提示]`：标明此时屏幕上弹出的关键数据卡片、对比图表或实拍切片；
4. 结尾给出**不尬的行动收口 + 评论区低门槛站队提问**（撬动自然互动）。""",
        )
    else:
        format_spec = get_prompt(
            "story_script_format_comic",
            """输出格式要求：【AI 漫剧分镜剧本（Markdown）】
1. 顶部给出【剧名】、【推荐标题备选 3 个】、【全片色调与画风基调建议】；
2. 用标准 Markdown 分镜表格或分镜卡片逐镜输出（建议 10~18 镜），每镜必须包含：
   - **镜号 & 时长**（如 `镜01 | 00:00-00:04`）
   - **景别与视角**（如 `车内主观俯视 / 特写 / 远近景拉扯`）
   - **画面内容与光影提示**（可直接用于 AI 生图/视频的核心构图、人物表情、关键道具、冷暖色调对比）
   - **对白 / 旁白（口语化自然台词）**
   - **音效 / BGM 情绪**
3. 末尾附【开头 3 秒视觉钩子检查】与【首尾闭环呼应点】。""",
        )

    system_prompt = get_prompt(
        "story_script_system",
        (
            "你是实战派全品类短视频主笔编剧与内容总监，文风自然、接地气、信息密度与情绪冲击力兼备，拒绝说教味、PPT 公文词和 AI 八股文。"
            "即使大纲或素材里有生硬总结词，写台词与旁白时也必须彻底翻译成普通人聊天的口语和实在例子。"
        ),
    )
    user_prompt = f"""请将以下已完成槽位填空的原创大纲扩写为完整可用成稿：

【所属大类】{ctx['name']}
【剧本标题】{fusion.get('title')}
【核心梗概】{fusion.get('outline_summary')}
【引用框架】{framework.get('title')}（情绪/节奏曲线：{framework.get('emotion_arc')}，视角：{fusion.get('pov_variant') or '原版视角'}）
【槽位大纲详情】
{slots_text}
{acc_hint}
【附加创作指令】
{extra_instruction.strip() or '无'}

{format_spec}"""

    return _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=False, model_override=model_override)

