"""
web/backend/services/story_ai.py
核心职责：故事框架与素材工坊的双引擎（OpenAI 兼容接口 / 本地智能体 CLI）多模态分析与剧本生成服务。
主要功能：
1. extract_framework_pipeline()：支持纯文本、多图或 6 合 1 关键帧拼图（单批最多 10 张，超 10 张自动分批看图后汇总），完成去噪、槽位骨架抽离与适用场景打标。
2. organize_material_with_ai()：将零散原始故事/素材自动分类整理并提炼标签与情绪基调。
3. fuse_outline_with_ai()：将选定爆款框架 × 多条故事素材 × 视角变体融合为新的 4 列槽位填空大纲。
4. generate_script_with_ai()：根据大纲扩写成「纯对白/旁白故事剧本」或「AI 漫剧分镜剧本」。
"""

import base64
import json
import mimetypes
import os
import re
import subprocess
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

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
    from web.backend.services.prompt_store import get_prompt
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
    from services.prompt_store import get_prompt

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
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout, proxies=proxies)
    if resp.status_code != 200 and "response_format" in payload:
        # 部分中转站/多模态模型不支持 response_format，去掉后重试一次
        payload.pop("response_format", None)
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout, proxies=proxies)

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
        _, lookup, _ = fetch_agy_models(cfg)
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
    if proc.returncode != 0:
        raise RuntimeError(f"CLI 智能体 ({agent_cmd}) 执行失败 (code={proc.returncode}): {(stderr or stdout)[:260]}")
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
    "auto_blend": "自由混融（统筹吸收该素材的人物、道具、冲突与金句）",
    "main_story": "主故事底本（以该素材的核心事件主线与叙事脉络为底本）",
    "characters": "只取人物与关系（仅借用该素材的人物设定、身份反差与关系张力）",
    "props": "只取信物道具（仅借用该素材中的关键信物、道具及其隐喻作用）",
    "conflicts": "只取冲突桥段（仅借用该素材的矛盾冲突点、窘迫遭遇或反转事件）",
    "quotes": "只取高光金句（仅借用该素材的金句、口语化台词风格或情绪表达）",
}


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
) -> Dict[str, Any]:
    """统一组装框架拆解返回体（含 slots / pov_variants / suggested_materials / forensic_data）"""
    tags = fw_parsed.get("use_case_tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r"[,，、/|\s]+", tags) if t.strip()]
    tags = [str(t).strip() for t in tags if str(t).strip()] or ["情感故事", "AI漫剧"]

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

    return {
        "title": title,
        "use_case_tags": tags,
        "core_engine": str(fw_parsed.get("core_engine") or "").strip(),
        "emotion_arc": str(fw_parsed.get("emotion_arc") or "").strip(),
        "cleaned_transcript": cleaned_tx,
        "visual_summary": str(fw_parsed.get("visual_summary") or forensic_data.get("_batch_visual_summary") or "").strip(),
        "slots": _normalize_slots(fw_parsed.get("slots")),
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
) -> Dict[str, Any]:
    """
    第二阶段：基于第一阶段产出的拉片 JSON（报告、脚本公式提炼、故事还原、时间线、关系图谱），
    用大白话抽离可跨题材复用的变量槽骨架、适用场景标签与视角变体。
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
            "3. 打上精准适用场景标签（use_case_tags，如：情感故事、亲情治愈、职场逆袭、悬疑反转、AI漫剧、口播教程）；\n"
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

    user_prompt = f"""请基于以下【拉片分析结果】和【原始文本】，用大白话输出可直接套拍的爆款框架：

【第一阶段拉片结果 JSON】
{json.dumps(forensic_compact, ensure_ascii=False)}

【原始语音/文案参考】
{raw_snippet or "（无）"}

请严格按以下 JSON Schema 输出（所有中文描述都必须是大白话，严禁学术黑话）：
{{
  "title": "直白顺口的框架名称（10~20字，不要用‘XX式XX骨架’）",
  "use_case_tags": ["适用场景标签1", "适用场景标签2"],
  "core_engine": "一句大白话讲透这片凭什么让人看下去（别写‘认知引擎/伦理反杀’）",
  "emotion_arc": "观众从头到尾的情绪变化（用 → 连接，如：看不过眼生气 → 替主角憋屈 → 忍不住急眼 → 一句话翻盘解气 → 看哭）",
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
    return _normalize_framework_payload(parsed, forensic_data)


def run_cli_combined_pipeline(
    raw_text: str,
    image_paths: List[str],
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    本地 CLI 单次会话合并管线（agy / codex）：
    在同一次 CLI 会话中连续读取全部拼图与文案，一次性用大白话输出：
    1) forensic_data（报告 / 视频分析 / 故事还原 / 时间线 / 关系图谱）
    2) framework（大白话变量槽骨架 + 适用标签 + 视角变体）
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
    combined_prompt = f"""{forensic_sys}

{plain_rules}

你现在作为本地多模态智能体，将在同一次会话中一步到位完成以下两项任务，减少重复启动开销：
- 任务 A（`forensic_data`）：完成逐秒拉片分析，严格输出 "报告"、"视频分析"、"故事还原"、"时间线"、"关系图谱" 五个键；
- 任务 B（`framework`）：基于任务 A 的时间线、视角、色调与转折点，用大白话抽离 4~8 个可跨题材复用的变量槽位（用 `{{重要场合}}`、`{{被看轻的人}}`、`{{寒酸细节}}` 等大白话占位符替代具体职业/人物/道具）、适用场景标签与 2~3 个视角变体。

{story_input}

请严格输出如下单层包装 JSON 对象（顶级必须包含 "forensic_data"、"framework" 两个键，全部内容必须用大白话写，严禁学术黑话）：
{{
  "forensic_data": {FORENSIC_JUBEN_JSON_SCHEMA},
  "framework": {{
    "title": "直白顺口的框架名称（10~20字，不要用‘XX式XX骨架’）",
    "use_case_tags": ["情感故事", "AI漫剧"],
    "core_engine": "一句大白话点透这片凭什么让人看下去（别写‘认知引擎/伦理反杀’）",
    "emotion_arc": "观众情绪变化（用 → 连接，如：看不过眼生气 → 替弱者憋屈 → 一句话翻盘解气 → 看哭）",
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
    return _normalize_framework_payload(fw_node, forensic_data)


def extract_framework_pipeline(
    raw_text: str,
    image_paths: List[str],
    engine: str,
    cfg: dict,
    progress_cb: Optional[Callable[[str, int], None]] = None,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    爆款拉片拆解总管线（同步产出法证报告 + 槽位骨架 + 一卡双层素材）：
    - 本地 CLI (agy / codex / cli)：单次会话合并执行，内部读取全部拼图一次输出 3 大产物；
    - OpenAI API：稳定分批识图（<=10张/批）法证拉片 -> 抽离骨架与一卡双层素材（两段式）。
    """
    if engine in ("agy", "codex", "cli"):
        return run_cli_combined_pipeline(
            raw_text=raw_text,
            image_paths=image_paths,
            engine=engine,
            cfg=cfg,
            progress_cb=progress_cb,
            model_override=model_override,
        )

    forensic_data = run_forensic_analysis(
        raw_text=raw_text,
        image_paths=image_paths,
        engine=engine,
        cfg=cfg,
        progress_cb=progress_cb,
        model_override=model_override,
    )
    return extract_framework_from_forensic(
        forensic_data=forensic_data,
        raw_text=raw_text,
        engine=engine,
        cfg=cfg,
        progress_cb=progress_cb,
        model_override=model_override,
    )


def organize_material_with_ai(
    raw_text: str,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """将用户投喂的任意外部语料（长文/新闻/热评/经历）浓缩为 150~300 字【最小因果故事种子】+ 5 维要素"""
    system_prompt = get_prompt(
        "story_organize_seed",
        (
            "你是短视频故事编辑与故事种子提炼专家。我们采用【最小因果故事种子（Story Seed）】管理素材：\n"
            "不管输入是几千字长文、社会新闻、评论区真实故事还是简短灵感，严禁拆成没有前因后果的零散碎片，也不要保留冗余口水话。\n"
            "请将其浓缩成 150~300 字带完整因果链的事件卡（`content`），结构必须包含：\n"
            "1) 人物关系与反差处境；2) 完整【起→压→转】3 步因果线；3) 1 个具象触发物/动作；4) 1~2 句有血肉的原声口语台词。\n"
            "material_type 统一输出 \"story_seed\"。必须严格输出合法 JSON。"
        ),
    )
    user_prompt = f"""请将以下原始语料浓缩为 150~300 字的【最小因果故事种子】：

{raw_text.strip()}

严格返回如下 JSON 格式：
{{
  "title": "故事种子标题（10~22字，概括人物反差与核心事件）",
  "material_type": "story_seed",
  "tags": ["适用标签1", "适用标签2", "适用标签3"],
  "summary": "一句话反差钩子（35字以内）",
  "content": "150~300字完整因果故事种子：写清【起因与人物关系】→【隐情/尴尬阻碍】→【触发道具/动作与破局反转】→【情绪落点与原声台词】",
  "emotion_tone": "情绪基调（如：酸楚逆袭 / 温暖治愈 / 反转爽感）",
  "elements": {{
    "characters": ["人物1（身份/处境）", "人物2与人物1的关系张力"],
    "settings": ["核心场景与氛围"],
    "props": ["具象触发物/信物道具"],
    "conflicts": ["因果冲突节点（起因→压抑→反转）"],
    "quotes": ["1~2句自然口语台词/金句"]
  }}
}}"""
    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    mtype = _normalize_material_type(str(parsed.get("material_type") or "story_seed"))
    tags = parsed.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
    return {
        "title": str(parsed.get("title") or raw_text.strip()[:24]).strip(),
        "material_type": mtype,
        "granularity": mtype,
        "tags": [str(x).strip() for x in tags if str(x).strip()],
        "summary": str(parsed.get("summary") or "").strip(),
        "content": str(parsed.get("content") or raw_text.strip()).strip(),
        "emotion_tone": str(parsed.get("emotion_tone") or "").strip(),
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
) -> List[Dict[str, Any]]:
    """
    AI 反向批量生成原创故事种子（150~300 字最小因果事件卡）：
    可结合选定爆款框架的情绪结构（仅结构，严禁抄原片职业道具）、账号定位与近期全网热点。
    """
    target_n = max(1, min(8, int(count or 5)))

    fw_block = "（未限定框架，请自由选择最易爆款的短剧反差结构）"
    if framework:
        abstract_slots = [
            f"- {s.get('slot_name', '')}: {s.get('abstract_structure', '')}"
            for s in (framework.get("slots") or [])
        ]
        fw_block = (
            f"参照爆款框架：《{framework.get('title')}》\n"
            f"底层情绪引擎：{framework.get('core_engine')}\n"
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

    system_prompt = get_prompt(
        "story_brainstorm_seeds",
        (
            "你是顶级短视频与 AI 漫剧原创策划总监。你的任务是批量产出【150~300 字最小因果故事种子（Story Seeds）】。\n"
            "严格遵守：\n"
            "1. 每个种子必须具备完整前因后果（人物关系反差 + 起因/隐情阻碍 + 具体道具/动作触发 + 反转落点 + 1~2句真实口语台词），拒绝空洞口号或零散词句；\n"
            "2. 如果参考了爆款框架，只能借用其情绪曲线和抽象关系结构，严禁复刻原片职业、具体物品与原台词；\n"
            "3. 生成的多个种子之间必须跨越不同行业、家庭/职场/校园/街头关系与矛盾切口，绝不雷同；\n"
            "4. 必须严格输出合法 JSON 对象。"
        ),
    )

    user_prompt = f"""请一次原创构思 {target_n} 个差异化的故事种子：

【结构参照】
{fw_block}{acc_block}{hot_block}

【用户指定题材方向 / 关键词】
{direction.strip() or '无特定限制，请跨行业、跨人群高反差自由发散（贴近普通人真实生活痛点与尊严/情感共鸣）'}

严格返回如下 JSON：
{{
  "seeds": [
    {{
      "title": "种子标题（10~22字，一眼看懂人物反差）",
      "summary": "一句话看点钩子（35字以内）",
      "content": "150~300字完整因果故事种子：写清起因、阻碍/隐情、触发物与反转落点，含1~2句像真人在说话的口语台词",
      "emotion_tone": "情绪基调（如：酸楚逆袭 / 暖心破防 / 悬疑反转）",
      "tags": ["适用标签1", "适用标签2"],
      "elements": {{
        "characters": ["主角与关系方（身份+反差设定）"],
        "settings": ["具体可拍的场景与光影"],
        "props": ["触发反转的核心道具或动作"],
        "conflicts": ["前因后果矛盾链"],
        "quotes": ["1~2句自然口语金句"]
      }}
    }}
  ]
}}"""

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
        out.append(
            {
                "title": title or content[:22],
                "material_type": "story_seed",
                "granularity": "story_seed",
                "tags": [str(x).strip() for x in tags if str(x).strip()] or ["原创种子"],
                "summary": str(item.get("summary") or content[:60]).strip(),
                "content": content,
                "emotion_tone": str(item.get("emotion_tone") or "").strip(),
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
) -> Dict[str, Any]:
    """仅基于已有素材标题与正文，提炼/刷新 5 维 AI 要素与一句话亮点（不覆盖原正文）"""
    system_prompt = get_prompt(
        "story_extract_elements",
        (
            "你是故事要素提炼专家。请从给定素材正文中精准抽离 5 维可复用要素，并严格输出合法 JSON。\n"
            "注意保持忠于原文事实与原金句表达，不要凭空捏造原文没有的关键情节。"
        ),
    )
    user_prompt = f"""请提炼以下素材的 5 维结构化要素：

【标题】{title.strip()}
【正文】
{content.strip()}

严格返回 JSON：
{{
  "summary": "一句话概括核心看点/反差感（35字以内）",
  "emotion_tone": "情绪基调（2~8字）",
  "tags": ["适用标签1", "适用标签2"],
  "elements": {{
    "characters": ["人物及关系要点"],
    "settings": ["核心场景与氛围"],
    "props": ["关键信物与道具"],
    "conflicts": ["冲突与转折桥段"],
    "quotes": ["原文高光台词或金句"]
  }}
}}"""
    raw_resp = _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw_resp)
    tags = parsed.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,，、/\s]+", tags) if x.strip()]
    return {
        "summary": str(parsed.get("summary") or "").strip(),
        "emotion_tone": str(parsed.get("emotion_tone") or "").strip(),
        "tags": [str(x).strip() for x in tags if str(x).strip()],
        "elements": _normalize_elements(parsed.get("elements")),
    }


def _format_material_for_fusion(material: Dict[str, Any], role: str) -> str:
    """按用户为每条素材指定的取材角色，组装喂给 AI 的精准上下文"""
    role_key = role if role in MATERIAL_ROLE_DESCRIPTIONS else "auto_blend"
    role_desc = MATERIAL_ROLE_DESCRIPTIONS[role_key]
    elems = _normalize_elements(material.get("elements"))
    lines = [
        f"- 素材《{material.get('title', '')}》 | 粒度: {material.get('material_type', 'full_story')} | 指定用途: 【{role_desc}】"
    ]
    if material.get("summary"):
        lines.append(f"  核心看点: {material.get('summary')}")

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
                picked.append(f"{k}: {'; '.join(elems[k])}")
        if picked:
            lines.append("  优先提取维度:\n    " + "\n    ".join(picked))
        if material.get("content"):
            lines.append(f"  原文参考（仅作语境理解，严禁越界照搬其他维度）: {material.get('content')}")
    else:
        populated = [f"{k}: {'; '.join(elems[k])}" for k in ELEMENT_KEYS if elems.get(k)]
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
) -> Dict[str, Any]:
    """将可选爆款框架与多条指定了取材角色的素材融合，生成槽位填空原创改编大纲"""
    roles_map = material_roles or {}
    mats_text = (
        "\n\n".join(
            _format_material_for_fusion(
                m,
                str(roles_map.get(str(m.get("id")), roles_map.get(m.get("id"), "auto_blend")) or "auto_blend"),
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

    if framework:
        system_prompt = get_prompt(
            "story_fuse_with_framework",
            (
                "你是顶级短视频与 AI 漫剧编剧。你的任务是【套壳原创 + 多素材按角色拆解重组】：\n"
                "1. 严格保持指定框架的抽象结构、节奏与情绪转折不动，把原片职业/人物/道具彻底替换成用户选定的新素材与新选题，严禁抄袭原片具体名词与原台词；\n"
                "2. 严格遵守每条素材指定的【用途角色】（如只取道具、只取冲突、主故事底本等），做到精准嫁接而不生硬拼贴。\n"
                "请严格返回合法 JSON。"
            ),
        )
        slots_text = json.dumps(framework.get("slots") or [], ensure_ascii=False, indent=2)
        fw_block = f"""【选定爆款框架】
名称：{framework.get('title')}
底层引擎：{framework.get('core_engine')}
情绪曲线：{framework.get('emotion_arc')}
叙事视角选择：{pov_variant or '原版视角'}

【框架抽象槽位清单】
{slots_text}"""
        slot_req = "（filled_slots 必须与原框架槽位一一对应）"
        fallback_title = f"{framework.get('title')}·新编"
    else:
        system_prompt = get_prompt(
            "story_fuse_free_mode",
            (
                "你是顶级短视频与 AI 漫剧编剧。当前为【自由重组模式】（不套用固定框架）：\n"
                "请结合用户为每条素材指定的【用途角色】与新选题构想，自主设计 5~7 个兼具黄金前3秒钩子、情绪递进、反差转折与闭环余韵的爆款结构槽位，完成原创融合大纲。\n"
                "请严格返回合法 JSON。"
            ),
        )
        fw_block = f"""【重组模式】
自由重组（不套用固定框架，由 AI 根据素材化学反应自主规划 5~7 个节奏槽位）
叙事视角要求：{pov_variant or '由 AI 自动选择最有张力的视角'}"""
        slot_req = "（filled_slots 请自主规划 5~7 个高完播率节奏槽位）"
        fallback_title = "自由重组·原创剧本"

    user_prompt = f"""请进行融合改编（第一步：槽位大纲设计）：

{fw_block}

【选定故事素材及各自取材角色】
{mats_text}

【用户补充新选题 / 改编要求】
{custom_idea.strip() or '无额外补充，请充分发挥素材之间的化学反应完成原创融合'}{acc_block}

请输出 JSON 格式{slot_req}：
{{
  "title": "原创剧本标题（具有点击欲，12~25字）",
  "outline_summary": "100字以内的故事一句话梗概与核心看点",
  "filled_slots": [
    {{
      "slot_name": "槽位名称（如 槽1：开局反差钩子）",
      "abstract_structure": "该槽位的抽象功能结构（保留大括号变量）",
      "new_element": "本次新故事填入的具体人物、事件、道具与金句设计",
      "visual_notes": "适配 AI 漫剧的画面构图、色调对比与镜头提示"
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
) -> str:
    """根据已生成的槽位大纲，扩写成纯对白/旁白剧本 或 AI 漫剧分镜剧本（Markdown）"""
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
            "你是实战派爆款短剧与 AI 漫剧主笔编剧，文风自然、接地气、情绪冲击力强，拒绝说教味和 AI 八股文。"
        ),
    )
    user_prompt = f"""请将以下已完成槽位填空的原创故事大纲扩写为完整可用成稿：

【剧本标题】{fusion.get('title')}
【故事梗概】{fusion.get('outline_summary')}
【引用框架】{framework.get('title')}（情绪曲线：{framework.get('emotion_arc')}，视角：{fusion.get('pov_variant') or '原版视角'}）
【槽位大纲详情】
{slots_text}
{acc_hint}
【附加创作指令】
{extra_instruction.strip() or '无'}

{format_spec}"""

    return _run_llm(engine, cfg, system_prompt, user_prompt, expect_json=False, model_override=model_override)

