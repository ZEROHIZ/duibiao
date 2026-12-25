"""
web/backend/routers/my_accounts.py
核心职责：中央选题库管理、可插拔内容模式 Archetypes、CLI 智能体（account-architect + content-producer）
对标驱动（70%对标 + 30%热点）选题生成、1选题→N账号多版本成稿 (`topic_scripts`)、
已蒸馏对标口吻锚点 (`voice-bloggers`)、爆款效果反馈与跨角度裂变延伸 (`extend`) 及素材完备度自检模块。
主要接口：
1. GET    /api/my-accounts                                获取中央选题库列表
2. GET    /api/my-accounts/modes                          动态获取可插拔内容模式 (product_review / insight_talk / knowledge_private / drama_ad / general)
3. GET    /api/my-accounts/voice-bloggers                 获取可选作口吻锚点的对标博主（含 SKILL.md 与逐字稿计数）
4. POST/PUT/DELETE /api/my-accounts[/{account_id}]        增改删选题库、模式与绑定对标
5. POST   /api/my-accounts/ai-draft-profile               兼容接口：多对标反推或构想推演画像
6. GET    /api/my-accounts/topics/feed                    跨库选题与多版本成稿聚合总汇
7. GET    /api/my-accounts/{account_id}/topics            获取单库选题池（支持 pending / saved / viral / ignored / all）
8. POST   /api/my-accounts/{account_id}/topics/generate   基于近7天(可选时间窗)全量对标 AI 摘要 + 5道淘汰标准生成选题
9. POST   /api/my-accounts/topics/{topic_id}/produce-script 新建或修订指定 script_id 的多轮打磨完整成稿（支持绑定对标口吻 + 1行防克隆覆盖 + 角度微调）
10. GET   /api/my-accounts/topics/{topic_id}/script       获取单条选题全部成稿版本与当前活跃成稿
11. DELETE /api/my-accounts/scripts/{script_id}           删除单个成稿版本并自动同步主表
12. PATCH /api/my-accounts/topics/{topic_id}/status       更新选题领用状态 (pending / saved / ignored)
13. PATCH /api/my-accounts/topics/{topic_id}/feedback     记录选题效果反馈 (normal / viral / flop + performance_notes)
14. POST  /api/my-accounts/topics/{topic_id}/extend       基于已爆款选题衍生 2~5 条后续/换角度选题（Mode C viral_extension）
15. GET   /api/my-accounts/topics/{topic_id}/prompt-pack  一键组装完整 Markdown 创作提示词包
16. start_my_accounts_monitor()                           低频守护线程：超48h自动补选题并可选自动写 TOP N 成稿
（注：CLI 调度委托至 services/cli_runtime.py，全部 AI/CLI 执行均写入 SQLite task_runs 统一审计）
"""

from datetime import datetime, timedelta
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import requests
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

try:
    from web.backend.services.account_archetypes import (
        build_stratified_benchmark_dossier,
        get_archetype,
        list_archetypes,
        score_candidate_note_by_mode,
    )
    from web.backend.services.blogger_artifacts import get_blogger_skill_md, resolve_blogger_row
    from web.backend.services.cli_runtime import build_cli_env, build_cli_prompt_cmd, select_cli_agent
    from web.backend.services.content_producer import extend_viral_topic, produce_topic_script
    from web.backend.services.prompt_store import get_prompt, resolve_prompt_file
    from web.backend.services.task_logger import (
        create_task_run,
        finish_task_run,
        register_live_process,
        unregister_live_process,
        update_task_run,
    )
except ImportError:
    from services.account_archetypes import (
        build_stratified_benchmark_dossier,
        get_archetype,
        list_archetypes,
        score_candidate_note_by_mode,
    )
    from services.blogger_artifacts import get_blogger_skill_md, resolve_blogger_row
    from services.cli_runtime import build_cli_env, build_cli_prompt_cmd, select_cli_agent
    from services.content_producer import extend_viral_topic, produce_topic_script
    from services.prompt_store import get_prompt, resolve_prompt_file
    from services.task_logger import (
        create_task_run,
        finish_task_run,
        register_live_process,
        unregister_live_process,
        update_task_run,
    )

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
OUTPUT_DIR = os.path.join(ROOT_DIR, "output")
DB_PATH = os.path.join(ROOT_DIR, "data", "distiller.db")
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")
TMP_DIR = os.path.join(ROOT_DIR, "data", "tmp")
LOG_DIR = os.path.join(ROOT_DIR, "data", "logs")
SKILL_DIR = os.path.join(ROOT_DIR, "skills", "account-architect")
SKILL_MD_PATH = os.path.join(SKILL_DIR, "SKILL.md")
SKILL_RUBRIC_PATH = os.path.join(SKILL_DIR, "references", "anti_cliche_rubric.md")
TOPIC_RUBRIC_PATH = os.path.join(SKILL_DIR, "references", "topic_selection_rubric.md")

router = APIRouter(tags=["My Accounts & Topic Studio"])

_monitor_started = False
_gen_lock = threading.Lock()

ALLOWED_PLATFORMS = {"抖音", "小红书", "公众号", "B站", "视频号"}
ALLOWED_STATUSES = {"pending", "saved", "ignored"}
ACCOUNT_CATEGORY_PRESETS = ["商业财经", "实体经营", "AI与科技", "职场成长", "生活消费", "健康情感", "教育育儿", "泛娱乐", "其他"]

# 18 维账号创意档案标准字段表（按定位/视觉/表达 3 大维度分组 + 一句话种子）
PROFILE_SCHEMA_GROUPS: Dict[str, List[tuple[str, str]]] = {
    "positioning": [
        ("seed_idea", "原始灵感构想"),
        ("niche_positioning", "核心赛道与一句话定位"),
        ("target_audience", "核心目标人群画像"),
        ("audience_pain_points", "人群深层痛点与情绪缺口"),
        ("persona_identity", "出镜人设与信任背书"),
        ("monetization_path", "核心变现路径与钩子产品"),
        ("content_redlines", "不可触碰红线与避雷禁区"),
    ],
    "visual": [
        ("content_carrier", "核心内容载体与出镜形式"),
        ("visual_tone", "画面基调与光影配色"),
        ("camera_framing", "景别构图与镜头运动"),
        ("subtitle_style", "字幕与花字包装规范"),
        ("cover_design", "封面构图与点击率公式"),
        ("visual_hammer", "视觉锤（超级视觉符号）"),
        ("audio_hammer", "听觉锤（BGM节奏与专属口头禅）"),
    ],
    "voice": [
        ("language_style", "语言人格与说话颗粒度"),
        ("opening_hook_formula", "前3秒黄金开头套路"),
        ("narrative_rhythm", "正文叙事结构与剪辑节奏"),
        ("differentiation_moat", "对标差异化切口"),
        ("cta_interaction_design", "结尾收口与评论区互动设计"),
    ],
}

# L1 / L2 / L3 分层压缩映射：防止 18 维直接灌入提示词导致信息稀释与膨胀
TIERED_PROFILE_LAYERS: List[tuple[str, List[str]]] = [
    (
        "L1 核心定位与不可违背红线（最高约束）",
        [
            "niche_positioning",
            "target_audience",
            "audience_pain_points",
            "persona_identity",
            "monetization_path",
            "content_redlines",
            "differentiation_moat",
        ],
    ),
    (
        "L2 视听记忆锤与载体规范（用于前3秒钩子与分镜）",
        [
            "content_carrier",
            "visual_hammer",
            "audio_hammer",
            "visual_tone",
            "camera_framing",
            "subtitle_style",
            "cover_design",
        ],
    ),
    (
        "L3 表达人格与互动节奏",
        [
            "language_style",
            "opening_hook_formula",
            "narrative_rhythm",
            "cta_interaction_design",
        ],
    ),
]

PROFILE_GROUP_TITLES: Dict[str, str] = {
    "positioning": "定位与商业底座",
    "visual": "视觉与视听记忆锤",
    "voice": "内容结构与表达人格",
}

PROFILE_FIELD_LABELS: Dict[str, str] = {
    key: label
    for group_fields in PROFILE_SCHEMA_GROUPS.values()
    for key, label in group_fields
}
PROFILE_FIELD_KEYS = list(PROFILE_FIELD_LABELS.keys())


class MyAccountPayload(BaseModel):
    name: str
    platform: str
    category: str = ""
    account_mode: str = "knowledge_private"
    default_voice_preset_id: int = 0
    positioning: str = ""
    visual_memory: str = ""
    profile_schema: Dict[str, Any] = Field(default_factory=dict)
    ref_bloggers: List[Any] = Field(default_factory=list)
    ref_x_lists: List[str] = Field(default_factory=list)
    personal_ammo: str = ""
    auto_generate: bool = False
    auto_draft_top_n: int = 0


class VoicePresetPayload(BaseModel):
    name: str
    persona_line: str = ""
    cta_redlines: str = ""
    sample_lines: str = ""


class AIDraftProfileRequest(BaseModel):
    name: str = ""
    platform: str = "抖音"
    category: str = ""
    account_mode: str = "knowledge_private"
    seed_idea: str = ""
    ref_bloggers: List[Any] = Field(default_factory=list)
    existing_profile: Dict[str, Any] = Field(default_factory=dict)
    target_group: str = "all"  # all | positioning | visual | voice
    draft_mode: str = "auto"   # auto | benchmark_reverse | seed
    extra_instruction: str = ""
    engine: str = "cli"  # cli | api


class GenerateTopicsRequest(BaseModel):
    count: int = 4
    use_hotspots: bool = True
    focus_hint: str = ""
    engine: str = "cli"  # cli | api
    days: int = 7  # 默认抓取近7天全部对标；0表示全部历史


class TopicStatusUpdate(BaseModel):
    status: str


class TopicFeedbackUpdate(BaseModel):
    performance_status: str  # normal | viral | flop
    performance_notes: str = ""


class TopicExtendRequest(BaseModel):
    count: int = 3
    extension_hint: str = ""
    engine: str = "cli"


class ProduceScriptRequest(BaseModel):
    engine: str = "cli"  # cli | api
    script_id: Optional[int] = None
    claimer_name: Optional[str] = None
    angle_hint: Optional[str] = None
    voice_blogger_id: Optional[int] = None
    persona_override: Optional[str] = None
    revision_feedback: str = ""
    ad_product_hint: str = ""


def _normalize_profile_schema(raw: Any) -> Dict[str, str]:
    """清洗 18 维账号创意字段，仅保留已定义键并转为纯文本"""
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for key in PROFILE_FIELD_KEYS:
        val = raw.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                cleaned[key] = text
    return cleaned


def _summarize_legacy_fields(schema: Dict[str, str], fallback_pos: str, fallback_vis: str) -> tuple[str, str]:
    """从 18 维档案同步摘要至 legacy positioning / visual_memory 字段，兼容旧摘要视图"""
    pos_parts = [
        schema.get("niche_positioning", ""),
        f"人群: {schema['target_audience']}" if schema.get("target_audience") else "",
        f"变现: {schema['monetization_path']}" if schema.get("monetization_path") else "",
        f"红线: {schema['content_redlines']}" if schema.get("content_redlines") else "",
    ]
    pos_summary = " | ".join(p for p in pos_parts if p).strip() or (fallback_pos or "").strip()

    vis_parts = [
        schema.get("content_carrier", ""),
        schema.get("visual_tone", ""),
        f"视觉锤: {schema['visual_hammer']}" if schema.get("visual_hammer") else "",
        f"听觉锤: {schema['audio_hammer']}" if schema.get("audio_hammer") else "",
    ]
    vis_summary = " | ".join(p for p in vis_parts if p).strip() or (fallback_vis or "").strip()
    return pos_summary[:800], vis_summary[:800]


def _format_account_profile_block(acc: dict) -> str:
    """按 L1/L2/L3 分层结构压缩 18 维账号档案（自动剔除空字段，防止上下文膨胀失焦）"""
    schema = _normalize_profile_schema(_safe_json_loads(acc.get("profile_schema_json"), acc.get("profile_schema") or {}))
    sections: List[str] = []

    if schema:
        for tier_title, tier_keys in TIERED_PROFILE_LAYERS:
            lines = []
            for field_key in tier_keys:
                val = schema.get(field_key, "").strip()
                if val:
                    lines.append(f"- **{PROFILE_FIELD_LABELS[field_key]}**：{val}")
            if lines:
                sections.append(f"#### {tier_title}\n" + "\n".join(lines))

    if not sections:
        sections.append(
            f"- **账号定位与红线**：{acc.get('positioning') or '暂未填写，请保持专业实用且规避空洞说教'}\n"
            f"- **画面风格与记忆点**：{acc.get('visual_memory') or '暂未指定，请按平台高效完播视觉给建议'}"
        )

    ammo = (acc.get("personal_ammo") or "").strip() or "暂未补充真实案例（涉及我方真实数字/案例时请保留占位待补充）"
    cat_line = f"- **账号分类**：{acc.get('category') or '未分类'}\n"
    return (
        f"- **账号名称**：{acc.get('name')}\n"
        f"- **目标平台**：{acc.get('platform')}\n"
        f"{cat_line}\n"
        + "\n\n".join(sections)
        + f"\n\n#### 个人真实弹药库\n- {ammo}"
    )


def _db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _safe_json_loads(raw: Any, default: Any):
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


EDITORIAL_BRIEF_KEYS = (
    "target_audience",
    "pain_point",
    "solution_value",
    "why_this_topic",
    "interaction_trigger",
    "fresh_angle",
)

EDITORIAL_BRIEF_LABELS: Dict[str, str] = {
    "target_audience": "给谁看",
    "pain_point": "核心痛点",
    "solution_value": "解决什么",
    "why_this_topic": "为什么做",
    "interaction_trigger": "互动抓手",
    "fresh_angle": "差异切口",
}


def _normalize_editorial_brief(
    raw_brief: Any,
    fallback_why: str = "",
    raw_item: Optional[dict] = None,
) -> Dict[str, str]:
    """规范化 6 维选题立项卡，支持顶层扁平字段与旧版 why_it_works 平滑回退"""
    brief_dict = raw_brief if isinstance(raw_brief, dict) else {}
    item_dict = raw_item if isinstance(raw_item, dict) else {}
    normalized: Dict[str, str] = {}
    for key in EDITORIAL_BRIEF_KEYS:
        val = brief_dict.get(key)
        if (val is None or not str(val).strip()) and key in item_dict:
            val = item_dict.get(key)
        normalized[key] = str(val or "").strip()

    clean_fallback = str(fallback_why or "").strip()
    if not normalized["why_this_topic"] and clean_fallback:
        normalized["why_this_topic"] = clean_fallback
    return normalized


def _format_editorial_brief_md(topic: dict) -> str:
    """将选题 6 维立项卡渲染为简洁 Markdown 列表"""
    raw_brief = topic.get("editorial_brief")
    if not isinstance(raw_brief, dict):
        raw_brief = _safe_json_loads(topic.get("editorial_brief_json"), {})
    fallback_why = str(topic.get("why_it_works") or "").strip()
    brief = _normalize_editorial_brief(raw_brief, fallback_why=fallback_why)

    non_empty_keys = [k for k in EDITORIAL_BRIEF_KEYS if brief.get(k)]
    if non_empty_keys == ["why_this_topic"] and fallback_why and brief["why_this_topic"] == fallback_why:
        return f"- **立项依据 / 爆款归因**：{fallback_why}"

    lines = [
        f"- **{EDITORIAL_BRIEF_LABELS[k]}**：{brief[k]}"
        for k in EDITORIAL_BRIEF_KEYS
        if brief.get(k)
    ]
    if not lines:
        return "- **立项依据 / 爆款归因**：（暂无补充说明）"
    return "\n".join(lines)


def _normalize_blogger_ids(items: List[Any]) -> List[int]:
    result = []
    seen = set()
    for item in items or []:
        try:
            bid = int(item)
            if bid > 0 and bid not in seen:
                seen.add(bid)
                result.append(bid)
        except (TypeError, ValueError):
            continue
    return result


def _read_text_limited(path: str, max_chars: int = 5000) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read().strip()
        if len(text) > max_chars:
            return text[:max_chars] + "\n\n...（内容已按长度阈值截断）"
        return text
    except Exception:
        return ""


def _read_full_text(path: str) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return ""


def _find_blogger_skill_files(
    blogger_name: str,
    blogger_id: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> dict:
    """从 SQLite 主库与规范目录检索对标博主的 SKILL.md（已全面停用 SOUL.md）"""
    info = {
        "has_skill_md": False,
        "skill_dir": "",
        "skill_md_path": "",
        "skill_content": "",
    }
    clean_name = (blogger_name or "").strip()
    if not clean_name and not blogger_id:
        return info

    own_conn = conn is None
    active_conn = _db_conn() if own_conn else conn
    try:
        bid = blogger_id
        bname = clean_name
        if bid is None and bname:
            resolved = resolve_blogger_row(active_conn, bname)
            if resolved:
                bid = int(resolved["id"])
                bname = str(resolved["name"] or bname)
        sk = get_blogger_skill_md(active_conn, bid, bname, mode="A")
        file_path = sk.get("file_path") or ""
        info["has_skill_md"] = bool(sk.get("has_skill_md"))
        info["skill_md_path"] = file_path
        info["skill_dir"] = os.path.dirname(file_path) if file_path else ""
        info["skill_content"] = (sk.get("content") or "").strip()
        return info
    finally:
        if own_conn:
            active_conn.close()


def _is_valid_transcript(desc: Optional[str]) -> bool:
    text = (desc or "").strip()
    return bool(text) and not text.lower().startswith("http") and len(text) >= 80


def _extract_top_comments(comments_json_raw: Any, limit: int = 10) -> tuple[list[dict], int]:
    """解析 comments_json 并按点赞倒序提取高赞热评"""
    raw_list = _safe_json_loads(comments_json_raw, [])
    if not isinstance(raw_list, list):
        return [], 0

    parsed = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        content = str(
            item.get("content")
            or item.get("text")
            or item.get("comment")
            or ""
        ).strip()
        if not content:
            continue
        likes_val = (
            item.get("likeCount")
            or item.get("like_count")
            or item.get("likes")
            or item.get("digg_count")
            or 0
        )
        try:
            likes_num = int(float(likes_val))
        except (TypeError, ValueError):
            likes_num = 0
        speaker = str(
            item.get("speaker")
            or item.get("nickname")
            or item.get("user_name")
            or item.get("author")
            or "网友"
        ).strip()
        parsed.append({"author": speaker, "likes": likes_num, "content": content})

    parsed.sort(key=lambda x: x["likes"], reverse=True)
    return parsed[:limit], len(parsed)


def _clean_summary_text(summary: Optional[str], cleaned_summary: Optional[str]) -> str:
    """提取笔记完整 AI 摘要正文：优先使用 Markdown 格式的 summary，缺失时清洗 cleaned_summary 中的 HTML 换行标签。"""
    raw = (summary or "").strip()
    if raw:
        return raw
    alt = (cleaned_summary or "").strip()
    if not alt:
        return ""
    alt = re.sub(r"<br\s*/?>", "\n", alt, flags=re.IGNORECASE)
    alt = re.sub(r"<[^>]+>", "", alt)
    return alt.strip()


def _inspect_note_materials(note_row: dict, blogger_name: str, blogger_avg_likes: float) -> dict:
    """统计单篇对标笔记的数据指标、AI 摘要与实操素材完备度"""
    likes = int(note_row.get("likes") or 0)
    collects = int(note_row.get("collects") or 0)
    comments_cnt = int(note_row.get("comments") or 0)
    shares = int(note_row.get("shares") or 0)
    avg = float(blogger_avg_likes or 0)

    viral_ratio = round(likes / avg, 2) if avg > 0 else 0.0
    collect_like_ratio = round(collects / likes, 2) if likes > 0 else 0.0
    share_like_ratio = round(shares / likes, 2) if likes > 0 else 0.0
    comment_like_ratio = round(comments_cnt / likes, 2) if likes > 0 else 0.0

    desc = (note_row.get("desc") or "").strip()
    has_transcript = _is_valid_transcript(desc)
    summary_text = _clean_summary_text(note_row.get("summary"), note_row.get("cleaned_summary"))
    has_summary = bool(summary_text)
    published_at = str(note_row.get("published_at") or "").strip()

    top_comments, parsed_comment_count = _extract_top_comments(note_row.get("comments_json") or "", limit=10)
    skill_info = _find_blogger_skill_files(blogger_name, blogger_id=note_row.get("blogger_id"))

    missing_items = []
    short_title = (note_row.get("title") or note_row.get("id") or "未命名笔记")[:26]
    if not has_transcript:
        missing_items.append(f"《{short_title}》缺少正文/口播逐字稿（需去「对标灵感」语音转录）")
    if parsed_comment_count == 0:
        missing_items.append(f"《{short_title}》暂无已抓拍高赞评论数据")
    if not skill_info["has_skill_md"]:
        missing_items.append(f"博主「{blogger_name}」尚未生成创作指南（SKILL.md）")

    return {
        "note_id": str(note_row.get("id") or ""),
        "blogger_id": note_row.get("blogger_id"),
        "blogger_name": blogger_name,
        "title": note_row.get("title") or "无标题",
        "published_at": published_at,
        "likes": likes,
        "collects": collects,
        "comments": comments_cnt,
        "shares": shares,
        "viral_ratio": viral_ratio,
        "collect_like_ratio": collect_like_ratio,
        "share_like_ratio": share_like_ratio,
        "comment_like_ratio": comment_like_ratio,
        "has_summary": has_summary,
        "summary_text": summary_text,
        "has_transcript": has_transcript,
        "transcript_text": desc if has_transcript else "",
        "transcript_len": len(desc) if has_transcript else 0,
        "comment_count": parsed_comment_count,
        "top_comments": top_comments,
        "has_skill_md": skill_info["has_skill_md"],
        "skill_md_path": skill_info["skill_md_path"],
        "missing_items": missing_items,
    }


def _build_topic_material_checks(ref_notes_list: list[dict], ai_missing: list[str], conn: sqlite3.Connection) -> dict:
    """实时核对引用的对标笔记与博主基因文件的可用情况，并汇总 AI 拍摄缺口"""
    note_ids = [
        str(r.get("note_id") or "").strip()
        for r in (ref_notes_list or [])
        if r.get("note_id") and not str(r.get("note_id") or "").strip().startswith("x_tweet:")
    ]
    notes_map = {}
    if note_ids:
        placeholders = ",".join("?" for _ in note_ids)
        sql = f"""
            SELECT n.id, n.blogger_id, n.title, n.desc, n.likes, n.collects, n.comments, n.shares, n.comments_json,
                   b.name AS blogger_name, b.avg_likes AS blogger_avg_likes
            FROM blogger_notes n
            LEFT JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id IN ({placeholders});
        """
        for row in conn.execute(sql, note_ids).fetchall():
            notes_map[str(row["id"])] = dict(row)

    transcripts_ready = 0
    comments_ready = 0
    skills_ready = 0
    live_missing = []
    ready_items = []
    notes_detail = []

    for ref in (ref_notes_list or []):
        nid = str(ref.get("note_id") or "").strip()
        if nid.startswith("x_tweet:"):
            transcripts_ready += 1
            skills_ready += 1
            title_str = str(ref.get("title") or nid).strip()
            ready_items.append(f"X 推文《{title_str[:22]}》")
            notes_detail.append({
                "note_id": nid,
                "blogger_name": ref.get("blogger_name") or "X 海外情报",
                "title": title_str,
                "likes": int(ref.get("likes") or 0),
                "viral_ratio": float(ref.get("viral_ratio") or 0),
                "role": ref.get("role") or "海外一手情报",
                "has_transcript": True,
                "comment_count": 0,
                "has_skill_md": True,
            })
            continue
        row = notes_map.get(nid)
        if row:
            bname = row.get("blogger_name") or ref.get("blogger_name") or "未知博主"
            inspected = _inspect_note_materials(row, bname, float(row.get("blogger_avg_likes") or 0))
            if inspected["has_transcript"]:
                transcripts_ready += 1
            if inspected["comment_count"] > 0:
                comments_ready += 1
            if inspected["has_skill_md"]:
                skills_ready += 1
            for m in inspected["missing_items"]:
                if m not in live_missing:
                    live_missing.append(m)
            if inspected["has_transcript"]:
                ready_items.append(f"《{inspected['title'][:22]}》逐字稿({inspected['transcript_len']}字)")
            notes_detail.append({
                "note_id": nid,
                "blogger_name": bname,
                "title": inspected["title"],
                "likes": inspected["likes"],
                "viral_ratio": inspected["viral_ratio"],
                "role": ref.get("role") or "",
                "has_transcript": inspected["has_transcript"],
                "comment_count": inspected["comment_count"],
                "has_skill_md": inspected["has_skill_md"],
            })
        else:
            bname = ref.get("blogger_name") or "未知博主"
            skill_info = _find_blogger_skill_files(bname, blogger_id=ref.get("blogger_id"), conn=conn)
            if skill_info["has_skill_md"]:
                skills_ready += 1
            notes_detail.append({
                "note_id": nid,
                "blogger_name": bname,
                "title": ref.get("title") or nid or "外部参考",
                "likes": int(ref.get("likes") or 0),
                "viral_ratio": float(ref.get("viral_ratio") or 0),
                "role": ref.get("role") or "",
                "has_transcript": False,
                "comment_count": 0,
                "has_skill_md": skill_info["has_skill_md"],
            })
            if nid:
                live_missing.append(f"引用笔记 {nid} 当前不在本地笔记库中")

    clean_ai_missing = [str(x).strip() for x in (ai_missing or []) if str(x).strip()]
    total_refs = len(ref_notes_list or [])
    return {
        "has_all_core_materials": total_refs > 0 and transcripts_ready == total_refs,
        "transcripts_ready": transcripts_ready,
        "transcripts_total": total_refs,
        "comments_ready": comments_ready,
        "skills_ready": skills_ready,
        "ready_items": ready_items,
        "missing_items": live_missing,
        "ai_missing_materials": clean_ai_missing,
        "notes_detail": notes_detail,
    }


def _normalize_x_list_ids(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        val = str(item or "").strip()
        if val and val not in out:
            out.append(val)
    return out


def _select_candidate_x_tweets(
    conn: sqlite3.Connection,
    x_list_ids: List[str],
    days: int = 7,
    limit: int = 15,
) -> List[dict]:
    """从绑定的 X List 中筛选近期高信号海外推文（优先 AI 分类可拍 + 高收藏干货 / 小号黑马）。"""
    if not x_list_ids:
        return []
    placeholders = ",".join("?" for _ in x_list_ids)
    where_parts = [
        f"m.list_id IN ({placeholders})",
        "t.is_retweet = 0",
        "t.status != 'ignored'",
        "(t.ai_category IS NULL OR t.ai_category != 'skip')",
    ]
    params: List[Any] = list(x_list_ids)
    if days and days > 0:
        cutoff = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where_parts.append("(t.published_at >= ? OR (t.published_at = '' AND t.first_seen_at >= ?))")
        params.extend([cutoff, cutoff])

    rows = conn.execute(
        f"""
        SELECT DISTINCT t.tweet_id, t.url, t.author, t.author_name, t.followers, t.lang,
                        t.published_at, t.text, t.text_zh, t.views, t.likes, t.bookmarks,
                        t.retweets, t.replies, t.bookmark_ratio, t.viral_ratio,
                        t.signal_tag, t.ai_category, t.ai_summary
        FROM x_tweets t
        INNER JOIN x_list_tweets m ON t.tweet_id = m.tweet_id
        WHERE {' AND '.join(where_parts)}
        ORDER BY
            CASE WHEN t.ai_category IN ('skill', 'tutorial', 'business', 'trend') THEN 0 ELSE 1 END ASC,
            CASE WHEN t.signal_tag IN ('both', 'dry_goods', 'dark_horse') THEN 0 ELSE 1 END ASC,
            t.bookmarks DESC,
            t.views DESC
        LIMIT ?;
        """,
        [*params, limit],
    ).fetchall()

    out = []
    for r in rows:
        d = dict(r)
        txt = (d.get("text") or "").strip()
        first_line = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")
        title = (d.get("ai_summary") or "").strip() or (first_line[:45] + ("…" if len(first_line) > 45 else ""))
        out.append({
            "note_id": f"x_tweet:{d['tweet_id']}",
            "tweet_id": d["tweet_id"],
            "blogger_id": None,
            "blogger_name": f"X · @{d.get('author') or 'unknown'}",
            "title": title or f"X 推文 {d['tweet_id']}",
            "published_at": d.get("published_at") or "",
            "likes": int(d.get("likes") or 0),
            "collects": int(d.get("bookmarks") or 0),
            "views": int(d.get("views") or 0),
            "followers": int(d.get("followers") or 0),
            "bookmark_ratio": float(d.get("bookmark_ratio") or 0.0),
            "viral_ratio": float(d.get("viral_ratio") or 0.0),
            "signal_tag": d.get("signal_tag") or "normal",
            "ai_category": d.get("ai_category") or "",
            "ai_summary": d.get("ai_summary") or "",
            "text": txt,
            "text_zh": (d.get("text_zh") or "").strip(),
            "url": d.get("url") or "",
        })
    return out


def _hydrate_account(row: sqlite3.Row, conn: sqlite3.Connection) -> dict:
    acc = dict(row)
    acc["category"] = (acc.get("category") or "").strip()
    archetype = get_archetype(acc.get("account_mode"))
    acc["account_mode"] = archetype["id"]
    acc["account_mode_label"] = archetype["label"]
    ref_ids = _normalize_blogger_ids(_safe_json_loads(acc.get("ref_bloggers_json"), []))
    acc["ref_bloggers"] = ref_ids
    ref_x_list_ids = _normalize_x_list_ids(_safe_json_loads(acc.get("ref_x_lists_json"), []))
    acc["ref_x_lists"] = ref_x_list_ids
    acc["auto_generate"] = bool(acc.get("auto_generate"))
    acc["auto_draft_top_n"] = max(0, min(2, int(acc.get("auto_draft_top_n") or 0)))
    acc["default_voice_preset_id"] = max(0, int(acc.get("default_voice_preset_id") or 0))

    profile_schema = _normalize_profile_schema(_safe_json_loads(acc.get("profile_schema_json"), {}))
    if not profile_schema:
        if (acc.get("positioning") or "").strip():
            profile_schema["niche_positioning"] = (acc.get("positioning") or "").strip()
        if (acc.get("visual_memory") or "").strip():
            profile_schema["visual_tone"] = (acc.get("visual_memory") or "").strip()
    acc["profile_schema"] = profile_schema
    acc["profile_filled_count"] = sum(1 for k, v in profile_schema.items() if k != "seed_idea" and v)

    bloggers_detail = []
    if ref_ids:
        placeholders = ",".join("?" for _ in ref_ids)
        b_rows = conn.execute(
            f"SELECT id, name, platform, category, total_notes, avg_likes FROM bloggers WHERE id IN ({placeholders});",
            ref_ids,
        ).fetchall()
        b_map = {int(b["id"]): dict(b) for b in b_rows}
        for bid in ref_ids:
            if bid in b_map:
                b = b_map[bid]
                sk = _find_blogger_skill_files(b["name"], blogger_id=bid, conn=conn)
                b["has_skill_md"] = sk["has_skill_md"]
                bloggers_detail.append(b)
    acc["ref_bloggers_detail"] = bloggers_detail

    x_lists_detail = []
    if ref_x_list_ids:
        placeholders_x = ",".join("?" for _ in ref_x_list_ids)
        try:
            xl_rows = conn.execute(
                f"""
                SELECT l.list_id, l.name, COUNT(DISTINCT m.tweet_id) AS tweet_count
                FROM x_lists l
                LEFT JOIN x_list_tweets m ON l.list_id = m.list_id
                WHERE l.list_id IN ({placeholders_x})
                GROUP BY l.list_id;
                """,
                ref_x_list_ids,
            ).fetchall()
            xl_map = {str(r["list_id"]): dict(r) for r in xl_rows}
            for xid in ref_x_list_ids:
                if xid in xl_map:
                    x_lists_detail.append(xl_map[xid])
        except Exception:
            pass
    acc["ref_x_lists_detail"] = x_lists_detail

    counts = conn.execute(
        """
        SELECT status, COUNT(*) AS cnt
        FROM my_account_topics
        WHERE account_id = ?
        GROUP BY status;
        """,
        (acc["id"],),
    ).fetchall()
    stat_map = {"pending": 0, "saved": 0, "ignored": 0, "viral": 0}
    for c in counts:
        if c["status"] in stat_map:
            stat_map[c["status"]] = c["cnt"]
    viral_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM my_account_topics WHERE account_id = ? AND performance_status = 'viral';",
        (acc["id"],),
    ).fetchone()
    stat_map["viral"] = int(viral_row["cnt"] or 0) if viral_row else 0
    acc["topic_counts"] = stat_map
    return acc


def _hydrate_topic(row: sqlite3.Row, conn: sqlite3.Connection) -> dict:
    t = dict(row)
    topic_id = int(t["id"])
    t["outline"] = _safe_json_loads(t.get("outline_json"), [])
    ref_notes = _safe_json_loads(t.get("ref_notes_json"), [])
    saved_checks = _safe_json_loads(t.get("material_checks_json"), {})
    ai_missing = saved_checks.get("ai_missing_materials") or []
    t["ref_notes"] = ref_notes
    t["ref_hotspot_id"] = str(t.get("ref_hotspot_id") or "").strip()
    t["ref_hotspot_title"] = str(t.get("ref_hotspot_title") or "").strip()
    t["editorial_brief"] = _normalize_editorial_brief(
        _safe_json_loads(t.get("editorial_brief_json"), {}),
        fallback_why=str(t.get("why_it_works") or "").strip(),
    )
    t["material_checks"] = _build_topic_material_checks(ref_notes, ai_missing, conn)

    parent_id = t.get("parent_topic_id")
    t["parent_topic_id"] = int(parent_id) if parent_id else None
    t["parent_topic_title"] = ""
    if t["parent_topic_id"]:
        p_row = conn.execute("SELECT title FROM my_account_topics WHERE id = ?;", (t["parent_topic_id"],)).fetchone()
        if p_row:
            t["parent_topic_title"] = (p_row["title"] or "").strip()

    perf_status = (t.get("performance_status") or "normal").strip()
    t["performance_status"] = perf_status if perf_status in {"normal", "viral", "flop"} else "normal"
    t["performance_notes"] = (t.get("performance_notes") or "").strip()

    script_rows = conn.execute(
        "SELECT * FROM topic_scripts WHERE topic_id = ? ORDER BY updated_at DESC, id DESC;",
        (topic_id,),
    ).fetchall()

    legacy_script_text = (t.get("script_content") or "").strip()
    if not script_rows and legacy_script_text:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        legacy_vid = int(t.get("voice_preset_id") or 0)
        legacy_vname = (t.get("voice_preset_name") or "").strip()
        if legacy_vid > 0:
            exists_b = conn.execute("SELECT id FROM bloggers WHERE id = ?;", (legacy_vid,)).fetchone()
            if not exists_b:
                legacy_vid = 0
        conn.execute(
            """
            INSERT INTO topic_scripts
                (topic_id, claimer_name, angle_hint, voice_blogger_id, voice_blogger_name,
                 persona_override, script_content, production_notes_json, revision, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                topic_id,
                "历史成稿",
                "",
                legacy_vid,
                legacy_vname,
                "",
                legacy_script_text,
                str(t.get("production_notes_json") or "{}"),
                max(1, int(t.get("script_revision") or 1)),
                str(t.get("created_at") or now_str),
                now_str,
            ),
        )
        conn.commit()
        script_rows = conn.execute(
            "SELECT * FROM topic_scripts WHERE topic_id = ? ORDER BY updated_at DESC, id DESC;",
            (topic_id,),
        ).fetchall()

    hydrated_scripts = []
    for sr in script_rows:
        sd = dict(sr)
        rev = int(sd.get("revision") or 1)
        hydrated_scripts.append({
            "id": int(sd["id"]),
            "topic_id": int(sd["topic_id"]),
            "claimer_name": (sd.get("claimer_name") or "").strip(),
            "angle_hint": (sd.get("angle_hint") or "").strip(),
            "voice_blogger_id": int(sd.get("voice_blogger_id") or 0),
            "voice_blogger_name": (sd.get("voice_blogger_name") or "").strip(),
            "persona_override": (sd.get("persona_override") or "").strip(),
            "ad_product_hint": (sd.get("ad_product_hint") or "").strip(),
            "script_content": (sd.get("script_content") or "").strip(),
            "production_notes": _safe_json_loads(sd.get("production_notes_json"), {}),
            "revision": rev,
            "script_revision": rev,
            "created_at": sd.get("created_at") or "",
            "updated_at": sd.get("updated_at") or "",
        })

    t["scripts"] = hydrated_scripts
    t["script_count"] = len(hydrated_scripts)
    if hydrated_scripts and not legacy_script_text:
        top_s = hydrated_scripts[0]
        t["script_content"] = top_s["script_content"]
        t["production_notes"] = top_s["production_notes"]
        t["script_revision"] = top_s["script_revision"]
    else:
        t["script_content"] = legacy_script_text
        t["production_notes"] = _safe_json_loads(t.get("production_notes_json"), {})
        t["script_revision"] = int(t.get("script_revision") or 0)

    t["script_status"] = "ready" if (t["script_content"] or hydrated_scripts) else "none"
    t["has_script"] = bool(t["script_content"] or hydrated_scripts)
    t["voice_preset_id"] = int(t.get("voice_preset_id") or 0)
    t["voice_preset_name"] = (t.get("voice_preset_name") or "").strip()
    return t


def _extract_json_payload(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"</?escape>", "", text, flags=re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    for candidate in (text,):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"topics": parsed}
        except Exception:
            pass
    match = re.search(r"\{[\s\S]*\}", text)
    if match:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    arr_match = re.search(r"\[[\s\S]*\]", text)
    if arr_match:
        parsed = json.loads(arr_match.group(0))
        if isinstance(parsed, list):
            return {"topics": parsed}
    raise ValueError("模型未返回合法 JSON 对象")


def _call_llm_json(system_prompt: str, user_prompt: str) -> dict:
    cfg = _load_config()
    api_key = (cfg.get("openai_api_key") or "").strip()
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").strip()
    model_name = (cfg.get("openai_model_name") or "gpt-4o-mini").strip()

    if not api_key:
        raise HTTPException(status_code=400, detail="未配置 OpenAI API Key，请前往「系统设置」完成配置。")

    url = base_url
    if not url.endswith("/chat/completions"):
        url = url + ("chat/completions" if url.endswith("/") else "/chat/completions")

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    base_payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.72,
    }

    payload_with_fmt = dict(base_payload, response_format={"type": "json_object"})
    try:
        resp = requests.post(url, headers=headers, json=payload_with_fmt, timeout=110.0)
        if resp.status_code == 400:
            # 部分中转站或模型不支持 response_format=json_object，自动降级重试
            resp = requests.post(url, headers=headers, json=base_payload, timeout=110.0)
        elif resp.status_code in (500, 502, 503):
            time.sleep(1.0)
            resp = requests.post(url, headers=headers, json=payload_with_fmt, timeout=110.0)
            if resp.status_code == 400:
                resp = requests.post(url, headers=headers, json=base_payload, timeout=110.0)
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"当前配置模型「{model_name}」暂不可用 ({resp.status_code})，可前往「系统设置 → AI 与代理」更换可用模型后重试。原始错误: {resp.text[:300]}",
            )

        body = resp.json()
        msg = (body.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content") or ""
        if msg.get("role") == "error":
            raise HTTPException(
                status_code=502,
                detail=f"LLM 中转通道异常 ({model_name}): {str(content)[:250]}",
            )
        return _extract_json_payload(content)
    except HTTPException:
        raise
    except requests.exceptions.RequestException as e:
        raise HTTPException(status_code=502, detail=f"LLM 网络请求失败: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"解析 AI 结果失败: {e}")


def _select_cli_agent(cfg: dict) -> tuple[str, str, Optional[str], Dict[str, str]]:
    """委派共享 cli_runtime 完成 CLI 智能体与默认模型校验选择"""
    return select_cli_agent(cfg)


def _call_cli_skill_json(
    task_markdown: str,
    task_tag: str,
    timeout_sec: int = 240,
    skill_md_path: Optional[str] = None,
    reference_paths: Optional[List[str]] = None,
    work_dir: Optional[str] = None,
    task_id: Optional[str] = None,
) -> tuple[dict, dict]:
    """通过本地 CLI（agy / codex）加载指定技能（默认 account-architect）完成推演/多轮创作并回收纯净 JSON"""
    cfg = _load_config()
    agent_cmd, bin_path, model_arg, extra_env = select_cli_agent(cfg)
    env = build_cli_env(cfg, extra_env)

    os.makedirs(TMP_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    uid = uuid.uuid4().hex[:8]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_dir = work_dir if (work_dir and os.path.isdir(work_dir)) else TMP_DIR
    input_path = os.path.join(base_dir, f"{task_tag}_{uid}_input.md")
    output_path = os.path.join(base_dir, f"{task_tag}_{uid}_output.json")
    log_path = os.path.join(LOG_DIR, f"{task_tag}_{ts}_{uid}.log")

    with open(input_path, "w", encoding="utf-8") as f:
        f.write(task_markdown)

    abs_project = ROOT_DIR.replace("\\", "/")
    abs_skill = (skill_md_path or SKILL_MD_PATH).replace("\\", "/")
    refs = [SKILL_RUBRIC_PATH] if reference_paths is None else [p for p in reference_paths if p]
    abs_refs = [p.replace("\\", "/") for p in refs]
    abs_input = input_path.replace("\\", "/")
    abs_output = output_path.replace("\\", "/")

    refs_clause = (
        f" 和参考规范 {'、'.join(abs_refs)}"
        if abs_refs
        else ""
    )
    if work_dir:
        work_clause = f"在工作目录 {work_dir.replace(chr(92), '/')} 内严格依次完成技能要求的多轮文件步骤，"
        tail_clause = f"完成后请将严格合法的纯净 JSON（UTF-8，勿包裹 ```json）直接写入 {abs_output}，最终回复一句简洁确认即可，不必重复输出冗长正文。"
    else:
        work_clause = "严格遵守技能中的防线规则（反空话、镜头可拍检验、单字段25~75字微结构、分层约束与总编锐评），"
        tail_clause = f"完成后将严格合法的纯净 JSON（UTF-8，勿包裹 ```json）写入 {abs_output}，并在最终回复中输出同一份纯净 JSON。"

    prompt_text = (
        f"工作区根目录位于 {abs_project}。请先阅读技能文档 {abs_skill}{refs_clause}，"
        f"再阅读任务输入简报 {abs_input}。{work_clause}{tail_clause}"
    )

    cmd = build_cli_prompt_cmd(
        agent_cmd,
        bin_path,
        model_arg,
        prompt_text,
        ROOT_DIR,
        output_format="text" if agent_cmd == "agy" else None,
    )

    with open(log_path, "w", encoding="utf-8") as lf:
        lf.write(f"=== Account Architect CLI Task ({task_tag}) ===\n")
        lf.write(f"Agent: {agent_cmd} | Model: {model_arg or '(CLI default)'}\n")
        lf.write(f"CMD: {' '.join(cmd)}\n\n")

    if task_id:
        update_task_run(
            task_id,
            engine=agent_cmd,
            model_name=model_arg or "CLI default",
            log_path=log_path,
        )

    proc = None
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=ROOT_DIR,
                env=env,
            )
            if task_id:
                register_live_process(task_id, proc)
            stdout_raw, stderr_raw = proc.communicate(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            if proc:
                try:
                    proc.kill()
                    stdout_raw, stderr_raw = proc.communicate(timeout=5)
                except Exception:
                    stdout_raw, stderr_raw = "", ""
            else:
                stdout_raw, stderr_raw = "", ""
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(f"=== CLI TIMEOUT ({timeout_sec}s) ===\n")
                lf.write(f"\n--- STDOUT ---\n{stdout_raw or ''}\n--- STDERR ---\n{stderr_raw or ''}\n")
            raise HTTPException(
                status_code=504,
                detail=f"CLI 智能体 ({agent_cmd}) 执行超时（>{timeout_sec}s），日志已保存至 data/logs/{os.path.basename(log_path)}",
            )
        finally:
            if task_id:
                unregister_live_process(task_id)

        file_raw = ""
        if os.path.isfile(output_path):
            try:
                with open(output_path, "r", encoding="utf-8", errors="replace") as of:
                    file_raw = of.read().strip()
            except Exception:
                file_raw = ""

        with open(log_path, "w", encoding="utf-8") as lf:
            lf.write(f"=== Account Architect CLI Task ({task_tag}) ===\n")
            lf.write(f"Agent: {agent_cmd} | Model: {model_arg or '(CLI default)'}\n")
            lf.write(f"CMD: {' '.join(cmd)}\n")
            lf.write(f"ReturnCode: {proc.returncode}\n")
            lf.write(f"OutputFileExists: {bool(file_raw)} ({len(file_raw)} chars)\n\n")
            lf.write(f"--- STDOUT ---\n{stdout_raw or ''}\n\n--- STDERR ---\n{stderr_raw or ''}\n")

        if file_raw:
            try:
                parsed = _extract_json_payload(file_raw)
                return parsed, {
                    "engine_used": "cli",
                    "cli_bin": agent_cmd,
                    "cli_model": model_arg or "default",
                    "log_file": os.path.basename(log_path),
                    "log_path": log_path,
                }
            except Exception:
                pass

        stdout_text = (stdout_raw or "").strip()
        if stdout_text:
            try:
                parsed = _extract_json_payload(stdout_text)
                return parsed, {
                    "engine_used": "cli",
                    "cli_bin": agent_cmd,
                    "cli_model": model_arg or "default",
                    "log_file": os.path.basename(log_path),
                    "log_path": log_path,
                }
            except Exception:
                pass

        err_hint = (stderr_raw or stdout_raw or "").strip()[:280]
        raise HTTPException(
            status_code=502,
            detail=f"CLI ({agent_cmd}) 未返回有效 JSON 结果（退出码 {proc.returncode}，日志: data/logs/{os.path.basename(log_path)}）。输出片段: {err_hint}",
        )
    finally:
        for tmp_p in (input_path, output_path):
            try:
                if os.path.isfile(tmp_p):
                    os.remove(tmp_p)
            except Exception:
                pass


@router.get("/api/my-accounts/modes")
def list_account_modes():
    """动态返回 skills/account-architect/archetypes/*.md 中的全部账号模式配置"""
    modes = list_archetypes()
    return {
        "status": "success",
        "modes": [
            {
                "id": m["id"],
                "label": m["label"],
                "description": m["description"],
                "sampling": m["sampling"],
                "field_hints": m["field_hints"],
            }
            for m in modes
        ],
    }


@router.get("/api/my-accounts/voices")
def list_voice_presets():
    """获取轻量口吻卡列表（用于一键套用不同账号的说话语感与人设红线）"""
    conn = _db_conn()
    try:
        rows = conn.execute("SELECT * FROM voice_presets ORDER BY updated_at DESC, id DESC;").fetchall()
        return {"status": "success", "voices": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.post("/api/my-accounts/voices")
def create_voice_preset(body: VoicePresetPayload):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="口吻卡名称不能为空")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = _db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO voice_presets (name, persona_line, cta_redlines, sample_lines, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (
                name,
                body.persona_line.strip(),
                body.cta_redlines.strip(),
                body.sample_lines.strip(),
                now_str,
                now_str,
            ),
        )
        new_id = cur.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM voice_presets WHERE id = ?;", (new_id,)).fetchone()
        return {"status": "success", "voice": dict(row)}
    finally:
        conn.close()


@router.put("/api/my-accounts/voices/{voice_id}")
def update_voice_preset(voice_id: int, body: VoicePresetPayload):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="口吻卡名称不能为空")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM voice_presets WHERE id = ?;", (voice_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="口吻卡不存在")
        conn.execute(
            """
            UPDATE voice_presets
            SET name = ?, persona_line = ?, cta_redlines = ?, sample_lines = ?, updated_at = ?
            WHERE id = ?;
            """,
            (
                name,
                body.persona_line.strip(),
                body.cta_redlines.strip(),
                body.sample_lines.strip(),
                now_str,
                voice_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM voice_presets WHERE id = ?;", (voice_id,)).fetchone()
        return {"status": "success", "voice": dict(row)}
    finally:
        conn.close()


@router.delete("/api/my-accounts/voices/{voice_id}")
def delete_voice_preset(voice_id: int):
    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM voice_presets WHERE id = ?;", (voice_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="口吻卡不存在")
        conn.execute("UPDATE my_accounts SET default_voice_preset_id = 0 WHERE default_voice_preset_id = ?;", (voice_id,))
        conn.execute("DELETE FROM voice_presets WHERE id = ?;", (voice_id,))
        conn.commit()
        return {"status": "success", "deleted_id": voice_id}
    finally:
        conn.close()


@router.get("/api/my-accounts/voice-bloggers")
def list_voice_bloggers():
    """获取可选作口吻风格锚点的对标博主列表（按是否含 SKILL.md 与有效逐字稿数优先排序）"""
    conn = _db_conn()
    try:
        bloggers = conn.execute(
            """
            SELECT b.id, b.name, b.platform, b.category, b.total_notes, b.avg_likes,
                   CASE WHEN d.blogger_id IS NOT NULL THEN 1 ELSE 0 END AS distilled
            FROM bloggers b
            LEFT JOIN blogger_distilled d ON d.blogger_id = b.id
            ORDER BY b.id ASC;
            """
        ).fetchall()
        note_rows = conn.execute("SELECT blogger_id, desc FROM blogger_notes;").fetchall()
        tr_counts: dict[int, int] = {}
        for nr in note_rows:
            if _is_valid_transcript(nr["desc"]):
                bid = int(nr["blogger_id"] or 0)
                tr_counts[bid] = tr_counts.get(bid, 0) + 1

        items = []
        for b in bloggers:
            bd = dict(b)
            bid = int(bd["id"])
            sk = get_blogger_skill_md(conn, bid, str(bd["name"] or ""), mode="A")
            valid_tr = tr_counts.get(bid, 0)
            items.append({
                "id": bid,
                "name": bd["name"],
                "platform": bd.get("platform") or "",
                "category": bd.get("category") or "",
                "distilled": bool(bd.get("distilled")),
                "has_skill_md": bool(sk.get("has_skill_md")),
                "skill_file_path": sk.get("file_path") or "",
                "skill_preview": (sk.get("content") or "").strip()[:180],
                "valid_transcript_count": valid_tr,
                "total_notes": int(bd.get("total_notes") or 0),
            })

        items.sort(
            key=lambda x: (
                1 if x["has_skill_md"] else 0,
                1 if x["valid_transcript_count"] > 0 else 0,
                x["valid_transcript_count"],
                1 if x["distilled"] else 0,
                -x["id"],
            ),
            reverse=True,
        )
        return {"status": "success", "bloggers": items}
    finally:
        conn.close()


@router.get("/api/my-accounts")
def list_my_accounts():
    conn = _db_conn()
    try:
        rows = conn.execute("SELECT * FROM my_accounts ORDER BY updated_at DESC, id DESC;").fetchall()
        accounts = [_hydrate_account(r, conn) for r in rows]
        return {"status": "success", "accounts": accounts}
    finally:
        conn.close()


def _format_distilled_brief(dist_row: Optional[sqlite3.Row]) -> str:
    """将 blogger_distilled 中的标题公式、CTA、写作结构与高价值词压缩为简明特征摘要"""
    if not dist_row:
        return ""
    d = dict(dist_row)
    parts: List[str] = []

    tp = _safe_json_loads(d.get("title_patterns_json"), {})
    if isinstance(tp, dict) and tp:
        top_tp = sorted(
            ((str(k), v) for k, v in tp.items() if isinstance(v, (int, float)) and v > 0),
            key=lambda kv: kv[1],
            reverse=True,
        )[:4]
        if top_tp:
            parts.append("标题套路=" + "/".join(f"{k}({int(v)})" for k, v in top_tp))

    ws = _safe_json_loads(d.get("writing_structure_json"), {})
    if isinstance(ws, dict) and ws:
        ws_items = [f"{k}:{str(v)[:36]}" for k, v in list(ws.items())[:3] if v]
        if ws_items:
            parts.append("写作骨架=" + "; ".join(ws_items))

    cta = _safe_json_loads(d.get("cta_info_json"), {})
    if isinstance(cta, dict) and cta:
        cta_items = [f"{k}:{str(v)[:28]}" for k, v in list(cta.items())[:3] if v]
        if cta_items:
            parts.append("CTA=" + "; ".join(cta_items))

    vw = _safe_json_loads(d.get("value_words_json"), {})
    if isinstance(vw, list) and vw:
        words = [str(w.get("word") if isinstance(w, dict) else w) for w in vw[:8] if w]
        if words:
            parts.append("高价值词=" + "、".join(words))
    elif isinstance(vw, dict) and vw:
        words = [str(k) for k in list(vw.keys())[:8]]
        if words:
            parts.append("高价值词=" + "、".join(words))

    summary = " | ".join(parts)
    return summary[:360]


@router.post("/api/my-accounts/ai-draft-profile")
def ai_draft_account_profile(body: AIDraftProfileRequest):
    """依据用户一句话构想与/或纯多对标反推，通过 CLI Skill（默认）或 OpenAI API 推演 18 维档案草稿"""
    target_group = (body.target_group or "all").strip()
    if target_group not in {"all", "positioning", "visual", "voice"}:
        raise HTTPException(status_code=400, detail="target_group 仅支持 all / positioning / visual / voice")

    engine = (body.engine or "cli").strip().lower()
    if engine not in {"cli", "api"}:
        engine = "cli"

    raw_mode = (body.draft_mode or "auto").strip().lower()
    if raw_mode not in {"auto", "benchmark_reverse", "seed"}:
        raw_mode = "auto"

    archetype = get_archetype(body.account_mode)
    seed_idea = (body.seed_idea or "").strip()
    acc_name = (body.name or "").strip()
    platform = (body.platform or "抖音").strip() or "抖音"
    acc_category = (body.category or "").strip()
    ref_ids = _normalize_blogger_ids(body.ref_bloggers)
    existing_profile = _normalize_profile_schema(body.existing_profile)

    if raw_mode == "benchmark_reverse":
        if not ref_ids:
            raise HTTPException(status_code=400, detail="纯对标反推模式请至少勾选 1 位对标博主（推荐 2~5 位）")
        effective_mode = "benchmark_reverse"
    elif raw_mode == "auto" and not seed_idea and ref_ids:
        effective_mode = "benchmark_reverse"
    else:
        if seed_idea:
            existing_profile["seed_idea"] = seed_idea
        elif existing_profile.get("seed_idea"):
            seed_idea = existing_profile["seed_idea"]
        if not seed_idea and not acc_name and not ref_ids:
            raise HTTPException(status_code=400, detail="请先勾选对标博主进行反推，或填写「一句话账号构想」")
        effective_mode = "seed"

    # 按激活账号模式（干货私域 / 广告剧情商单 / 通用扩展）执行分层抽样 + 去水聚合评论 + 逐字稿/赛道预警
    benchmark_blocks: List[str] = []
    analyzed_names: List[str] = []
    dossier_warnings: List[str] = []
    if ref_ids:
        conn = _db_conn()
        try:
            benchmark_blocks, analyzed_names, dossier_warnings = build_stratified_benchmark_dossier(
                conn,
                ref_ids,
                archetype=archetype,
                deep=(effective_mode == "benchmark_reverse"),
                helpers={
                    "find_blogger_skill_files": _find_blogger_skill_files,
                    "read_text_limited": _read_text_limited,
                    "is_valid_transcript": _is_valid_transcript,
                    "extract_top_comments": _extract_top_comments,
                    "format_distilled_brief": _format_distilled_brief,
                },
            )
        finally:
            conn.close()

    groups_to_fill = ["positioning", "visual", "voice"] if target_group == "all" else [target_group]
    field_hints = archetype.get("field_hints") or {}
    requested_keys_lines = []
    requested_json_template = {}
    for gk in groups_to_fill:
        for fk, default_label in PROFILE_SCHEMA_GROUPS[gk]:
            if fk == "seed_idea":
                continue
            mode_hint = field_hints.get(fk) or {}
            eff_label = mode_hint.get("label") or default_label
            eff_desc = mode_hint.get("placeholder") or eff_label
            requested_keys_lines.append(f'- "{fk}" ({eff_label}: {eff_desc})')
            requested_json_template[fk] = f"具体可落地的【{eff_label}】方案（25~75字：结论/物理动作 + 1个具象例）"

    context_existing_lines = []
    for gk in ("positioning", "visual", "voice"):
        if gk == target_group:
            continue
        for fk, default_label in PROFILE_SCHEMA_GROUPS[gk]:
            if fk == "seed_idea":
                continue
            if existing_profile.get(fk):
                context_existing_lines.append(f"- {default_label}: {existing_profile[fk]}")

    extra_hint = f"\n用户补充调整要求：{(body.extra_instruction or '').strip()}" if (body.extra_instruction or "").strip() else ""
    seed_line = (
        seed_idea
        if effective_mode == "seed" and seed_idea
        else "【暂无初始构想】当前为纯多对标反推模式，请从下方对标博主中反推出可落地的核心构想并回填 suggested_seed_idea"
    )
    suggested_seed_template = (
        "35~65字的一句话账号立项种子：给谁看+解决什么痛点/情绪爽点+独特视觉/叙事抓手+商业变现方式"
        if effective_mode == "benchmark_reverse" or not seed_idea
        else seed_idea
    )
    mode_header = (
        "# 模式 A-2：benchmark_reverse（无构想·纯多对标反推 18 维账号档案）\n"
        "> **核心指令**：用户尚未想好具体构想，仅挑选了以下方向对标。你必须：\n"
        "> 1. 提取多对标的**共性成功底座**（共同受众/情绪母题/高赞高传播结构/变现逻辑）；\n"
        "> 2. 进行**非克隆的跨源融合与差异反打**（吸收各对标强项，利用评论区高信号反馈设计 `differentiation_moat` 与专属 `visual_hammer`/`audio_hammer`）；\n"
        "> 3. 总结输出可回填的 `suggested_seed_idea`，并在 `ai_critique_notes` 里点名说明吸收了哪位博主的什么优点、避开了什么风险。"
        if effective_mode == "benchmark_reverse"
        else "# 模式 A-1：account_draft（18 维账号创意档案推演）"
    )

    archetype_path_hint = (archetype.get("file_path") or "").replace("\\", "/")
    warn_section = "\n".join(f"- ⚠️ {w}" for w in dossier_warnings) if dossier_warnings else "无前置样本警告。"

    task_brief_md = f"""{mode_header}

## 一、基础输入与激活模式
- 激活账号内容模式：`{archetype['id']}`（{archetype['label']}）
- 模式规范文件：`{archetype_path_hint or '内置默认'}`
- 拟定账号名称：{acc_name or '未定（请起一个极具辨识度的账号名填入 suggested_name）'}
- 目标发布平台：{platform}
- 账号赛道分类：{acc_category or f"未定（请从「{' / '.join(ACCOUNT_CATEGORY_PRESETS)}」择一或给4字精炼分类填入 suggested_category）"}
- 一句话核心构想/灵感种子：{seed_line}
{extra_hint}

## 二、样本完备度与前置风险提示
{warn_section}

## 三、激活模式专有规范（覆盖通用私域示例！）
{archetype.get('prompt_markdown') or ''}

## 四、已勾选的对标账号与分层拆解档案（必须避免盲目照搬，设计差异化反超点）
{chr(10).join(benchmark_blocks) if benchmark_blocks else '暂未勾选对标账号，请基于平台特征与构想独立设计差异化护城河。'}

## 五、已定稿的其他维度上下文（供对齐调性，勿破坏风格连贯性）
{chr(10).join(context_existing_lines) if context_existing_lines else '无（本次为全量推演）。'}

## 六、本次必须生成的字段清单（target_group={target_group} | mode={effective_mode} | account_mode={archetype['id']}）
{chr(10).join(requested_keys_lines)}

## 七、输出 JSON 契约
必须严格遵守 25~75 字单字段预算、反套话黑名单及激活模式规则，输出如下合法 JSON：
```json
{{
  "suggested_name": "{acc_name or '3~8字极具辨识度的账号名'}",
  "suggested_category": "{acc_category or '商业财经'}",
  "suggested_seed_idea": "{suggested_seed_template}",
  "ai_critique_notes": "2~3句总编锐评：点明分别吸收了哪些对标优点 + 指出至少1个同质化/翻车风险 + 明确建议用户优先审校修改哪2~3个高杠杆字段",
  "profile_schema": {json.dumps(requested_json_template, ensure_ascii=False)}
}}
```
"""

    draft_task_id = f"account_draft_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    draft_t0 = time.time()
    draft_api_model = str(_load_config().get("openai_model_name") or "").strip() if engine != "cli" else ""
    create_task_run(
        task_id=draft_task_id,
        category="ai_gen",
        task_type="ai_draft",
        task_label="账号反推推演",
        target_name=acc_name or f"新建{platform}选题库",
        engine="cli" if engine == "cli" else "openai_api",
        model_name=draft_api_model,
        status="running",
        input_data={
            "target_group": target_group,
            "draft_mode": effective_mode,
            "account_mode": archetype["id"],
            "ref_bloggers": ref_ids,
            "engine": engine,
        },
    )

    exec_meta = {"engine_used": "api", "cli_bin": None, "cli_model": None, "log_file": None, "log_path": ""}
    try:
        if engine == "cli":
            ref_files = [SKILL_RUBRIC_PATH]
            if archetype.get("file_path"):
                ref_files.append(archetype["file_path"])
            parsed, exec_meta = _call_cli_skill_json(
                task_brief_md,
                task_tag="account_draft",
                timeout_sec=240,
                reference_paths=ref_files,
                task_id=draft_task_id,
            )
        else:
            system_prompt = (
                "你是顶级短视频/自媒体操盘手与账号总设计师。严格遵循《Account Architect》及激活的模式 Archetype 规范：\n"
                "1. 禁止「年轻白领/干货满满/温暖治愈/高质量内容/坚持输出/通俗易懂」等无信息量套话；每个字段必须写具体画面道具、物理场景、实操规则或真实句式，严格控制在 25~75 个汉字。\n"
                "2. 注意区分账号模式：若是 drama_ad 剧情商单模式，严禁强塞 99 元私域钩子，必须聚焦角色反差、4拍反转与商单软植策略。\n"
                "3. ai_critique_notes 必须点名吸收的对标基因、至少 1 个具体的同质化/翻车风险，以及最需要用户确认的 2~3 个高杠杆字段。\n"
                "4. 严格返回合法 JSON，包含 suggested_name、suggested_category、suggested_seed_idea、ai_critique_notes、profile_schema。"
            )
            parsed = _call_llm_json(system_prompt, task_brief_md)

        raw_draft = parsed.get("profile_schema")
        if not isinstance(raw_draft, dict):
            raw_draft = parsed

        draft_clean = _normalize_profile_schema(raw_draft)
        allowed_draft_keys = {
            fk
            for gk in groups_to_fill
            for fk, _ in PROFILE_SCHEMA_GROUPS[gk]
            if fk != "seed_idea"
        }
        filtered_draft = {k: v for k, v in draft_clean.items() if k in allowed_draft_keys}
        if not filtered_draft:
            raise HTTPException(status_code=502, detail="AI 未能生成有效的档案维度字段，请微调构想或更换对标后重试。")
    except HTTPException as he:
        finish_task_run(
            draft_task_id,
            status="failed",
            summary=str(he.detail)[:180],
            error_msg=str(he.detail),
            started_ts=draft_t0,
        )
        raise
    except Exception as e:
        finish_task_run(
            draft_task_id,
            status="failed",
            summary=f"账号反推异常: {str(e)[:150]}",
            error_msg=str(e),
            started_ts=draft_t0,
        )
        raise

    suggested_seed_idea = str(parsed.get("suggested_seed_idea") or "").strip()
    updated_keys = list(filtered_draft.keys())

    merged_schema = dict(existing_profile)
    if effective_mode == "benchmark_reverse" and suggested_seed_idea:
        merged_schema["seed_idea"] = suggested_seed_idea
        updated_keys.append("seed_idea")
    elif seed_idea:
        merged_schema["seed_idea"] = seed_idea
    elif suggested_seed_idea:
        merged_schema["seed_idea"] = suggested_seed_idea
        updated_keys.append("seed_idea")
    merged_schema.update(filtered_draft)

    suggested_name = str(parsed.get("suggested_name") or "").strip() or acc_name
    suggested_category = str(parsed.get("suggested_category") or "").strip() or acc_category
    ai_critique = str(parsed.get("ai_critique_notes") or "").strip()

    finish_task_run(
        draft_task_id,
        status="success",
        summary=f"生成 {len(updated_keys)} 项画像维度（{suggested_name}）",
        output_data={
            "nav_tab": "my-accounts",
            "suggested_name": suggested_name,
            "updated_keys": updated_keys,
        },
        engine=(exec_meta.get("cli_bin") or "agy") if engine == "cli" else "openai_api",
        model_name=str(exec_meta.get("cli_model") or draft_api_model or "").strip(),
        log_path=str(exec_meta.get("log_path") or "") or None,
        started_ts=draft_t0,
    )

    return {
        "status": "success",
        "task_id": draft_task_id,
        "account_mode": archetype["id"],
        "account_mode_label": archetype["label"],
        "draft_mode_used": effective_mode,
        "target_group": target_group,
        "suggested_name": suggested_name,
        "suggested_category": suggested_category,
        "suggested_seed_idea": suggested_seed_idea,
        "benchmarks_analyzed": analyzed_names,
        "dossier_warnings": dossier_warnings,
        "ai_critique_notes": ai_critique,
        "updated_keys": updated_keys,
        "profile_schema": merged_schema,
        **exec_meta,
    }


@router.post("/api/my-accounts")
def create_my_account(body: MyAccountPayload):
    name = body.name.strip()
    platform = body.platform.strip()
    category = (body.category or "").strip()
    archetype = get_archetype(body.account_mode)
    default_voice_preset_id = max(0, int(body.default_voice_preset_id or 0))
    auto_draft_top_n = max(0, min(2, int(body.auto_draft_top_n or 0)))
    if not name:
        raise HTTPException(status_code=400, detail="账号名称不能为空")
    if not platform:
        raise HTTPException(status_code=400, detail="请选择发布平台")

    ref_ids = _normalize_blogger_ids(body.ref_bloggers)
    ref_x_list_ids = _normalize_x_list_ids(body.ref_x_lists)
    schema = _normalize_profile_schema(body.profile_schema)
    pos_summary, vis_summary = _summarize_legacy_fields(schema, body.positioning, body.visual_memory)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = _db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO my_accounts
                (name, platform, category, account_mode, default_voice_preset_id, positioning, visual_memory, profile_schema_json, ref_bloggers_json, ref_x_lists_json, personal_ammo, auto_generate, auto_draft_top_n, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                name,
                platform,
                category,
                archetype["id"],
                default_voice_preset_id,
                pos_summary,
                vis_summary,
                json.dumps(schema, ensure_ascii=False),
                json.dumps(ref_ids, ensure_ascii=False),
                json.dumps(ref_x_list_ids, ensure_ascii=False),
                body.personal_ammo.strip(),
                1 if body.auto_generate else 0,
                auto_draft_top_n,
                now_str,
                now_str,
            ),
        )
        new_id = cur.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (new_id,)).fetchone()
        return {"status": "success", "account": _hydrate_account(row, conn)}
    finally:
        conn.close()


@router.put("/api/my-accounts/{account_id}")
def update_my_account(account_id: int, body: MyAccountPayload):
    name = body.name.strip()
    platform = body.platform.strip()
    category = (body.category or "").strip()
    archetype = get_archetype(body.account_mode)
    default_voice_preset_id = max(0, int(body.default_voice_preset_id or 0))
    auto_draft_top_n = max(0, min(2, int(body.auto_draft_top_n or 0)))
    if not name:
        raise HTTPException(status_code=400, detail="账号名称不能为空")
    if not platform:
        raise HTTPException(status_code=400, detail="请选择发布平台")

    ref_ids = _normalize_blogger_ids(body.ref_bloggers)
    ref_x_list_ids = _normalize_x_list_ids(body.ref_x_lists)
    schema = _normalize_profile_schema(body.profile_schema)
    pos_summary, vis_summary = _summarize_legacy_fields(schema, body.positioning, body.visual_memory)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM my_accounts WHERE id = ?;", (account_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="账号不存在")

        conn.execute(
            """
            UPDATE my_accounts
            SET name = ?, platform = ?, category = ?, account_mode = ?, default_voice_preset_id = ?, positioning = ?, visual_memory = ?, profile_schema_json = ?,
                ref_bloggers_json = ?, ref_x_lists_json = ?, personal_ammo = ?, auto_generate = ?, auto_draft_top_n = ?, updated_at = ?
            WHERE id = ?;
            """,
            (
                name,
                platform,
                category,
                archetype["id"],
                default_voice_preset_id,
                pos_summary,
                vis_summary,
                json.dumps(schema, ensure_ascii=False),
                json.dumps(ref_ids, ensure_ascii=False),
                json.dumps(ref_x_list_ids, ensure_ascii=False),
                body.personal_ammo.strip(),
                1 if body.auto_generate else 0,
                auto_draft_top_n,
                now_str,
                account_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (account_id,)).fetchone()
        return {"status": "success", "account": _hydrate_account(row, conn)}
    finally:
        conn.close()


@router.delete("/api/my-accounts/{account_id}")
def delete_my_account(account_id: int):
    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM my_accounts WHERE id = ?;", (account_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="账号不存在")
        conn.execute(
            "DELETE FROM topic_scripts WHERE topic_id IN (SELECT id FROM my_account_topics WHERE account_id = ?);",
            (account_id,),
        )
        conn.execute("DELETE FROM my_account_topics WHERE account_id = ?;", (account_id,))
        conn.execute("DELETE FROM my_accounts WHERE id = ?;", (account_id,))
        conn.commit()
        return {"status": "success", "deleted_id": account_id}
    finally:
        conn.close()


@router.get("/api/my-accounts/topics/feed")
def get_topics_feed(
    days: int = Query(1, ge=0, le=90, description="拉取近 N 天选题（1=仅今日，0=不限日期）"),
    date: Optional[str] = Query(None, description="指定精确日期 YYYY-MM-DD（传入时覆盖 days）"),
    status: str = Query("all", description="pending / saved / ignored / all"),
    category: Optional[str] = Query(None, description="按账号分类过滤"),
    platform: Optional[str] = Query(None, description="按发布平台过滤"),
    account_id: Optional[int] = Query(None, description="按单个账号 ID 过滤"),
    include_prompt_pack: bool = Query(False, description="是否内嵌完整 Markdown 创作提示词包"),
    include_script: bool = Query(False, description="是否内嵌多轮打磨完整成稿与制作注意事项"),
    limit: int = Query(50, ge=1, le=200),
):
    """跨账号每日选题聚合总汇接口：供 DSH Desktop 等外部客户端一次拉取全账号/分赛道最新选题、可选完整成稿与 Prompt Pack"""
    conn = _db_conn()
    try:
        where_clauses = ["1=1"]
        params: list[Any] = []

        clean_date = (date or "").strip()
        if clean_date:
            where_clauses.append("substr(t.created_at, 1, 10) = ?")
            params.append(clean_date[:10])
        elif days > 0:
            cutoff_date = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
            where_clauses.append("substr(t.created_at, 1, 10) >= ?")
            params.append(cutoff_date)

        clean_status = (status or "all").strip()
        if clean_status == "viral":
            where_clauses.append("t.performance_status = 'viral'")
        elif clean_status and clean_status != "all" and clean_status in ALLOWED_STATUSES:
            where_clauses.append("t.status = ?")
            params.append(clean_status)

        clean_cat = (category or "").strip()
        if clean_cat and clean_cat != "all":
            where_clauses.append("a.category = ?")
            params.append(clean_cat)

        clean_plat = (platform or "").strip()
        if clean_plat and clean_plat != "all":
            where_clauses.append("a.platform = ?")
            params.append(clean_plat)

        if account_id is not None and account_id > 0:
            where_clauses.append("t.account_id = ?")
            params.append(account_id)

        sql = f"""
            SELECT t.*,
                   a.name AS _acc_name,
                   a.platform AS _acc_platform,
                   a.category AS _acc_category,
                   a.account_mode AS _acc_mode,
                   a.positioning AS _acc_positioning,
                   a.visual_memory AS _acc_visual_memory,
                   a.profile_schema_json AS _acc_profile_schema_json,
                   a.personal_ammo AS _acc_personal_ammo
            FROM my_account_topics t
            JOIN my_accounts a ON a.id = t.account_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY t.created_at DESC, t.id DESC
            LIMIT ?;
        """
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()

        items = []
        for r in rows:
            hydrated = _hydrate_topic(r, conn)
            acc_stub = {
                "id": r["account_id"],
                "name": r["_acc_name"],
                "platform": r["_acc_platform"],
                "category": (r["_acc_category"] or "").strip(),
                "account_mode": (r["_acc_mode"] or "knowledge_private").strip(),
                "positioning": r["_acc_positioning"],
                "visual_memory": r["_acc_visual_memory"],
                "profile_schema_json": r["_acc_profile_schema_json"],
                "personal_ammo": r["_acc_personal_ammo"],
            }
            for extra_k in (
                "_acc_name",
                "_acc_platform",
                "_acc_category",
                "_acc_mode",
                "_acc_positioning",
                "_acc_visual_memory",
                "_acc_profile_schema_json",
                "_acc_personal_ammo",
            ):
                hydrated.pop(extra_k, None)

            hydrated["account_name"] = acc_stub["name"]
            hydrated["account_platform"] = acc_stub["platform"]
            hydrated["account_category"] = acc_stub["category"]
            hydrated["account_mode"] = acc_stub["account_mode"]
            hydrated["prompt_pack_url"] = f"/api/my-accounts/topics/{hydrated['id']}/prompt-pack"
            hydrated["script_url"] = f"/api/my-accounts/topics/{hydrated['id']}/script"

            if not include_script:
                hydrated.pop("script_content", None)
                hydrated.pop("production_notes", None)
                hydrated.pop("scripts", None)

            if include_prompt_pack:
                pack = _assemble_topic_prompt_pack(r, acc_stub, conn, hydrated_topic=hydrated)
                hydrated["prompt_pack_markdown"] = pack["markdown"]
                hydrated["prompt_pack_char_count"] = pack["char_count"]

            items.append(hydrated)

        return {
            "status": "success",
            "total": len(items),
            "filters": {
                "days": days,
                "date": clean_date or None,
                "status": clean_status,
                "category": clean_cat or None,
                "platform": clean_plat or None,
                "account_id": account_id,
                "include_prompt_pack": include_prompt_pack,
                "include_script": include_script,
            },
            "items": items,
        }
    finally:
        conn.close()


@router.get("/api/my-accounts/{account_id}/topics")
def get_account_topics(
    account_id: int,
    status: str = Query("all"),
):
    conn = _db_conn()
    try:
        acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (account_id,)).fetchone()
        if not acc_row:
            raise HTTPException(status_code=404, detail="账号不存在")

        where_sql = "WHERE account_id = ?"
        params: list[Any] = [account_id]
        if status == "viral":
            where_sql += " AND performance_status = 'viral'"
        elif status and status != "all" and status in ALLOWED_STATUSES:
            where_sql += " AND status = ?"
            params.append(status)

        rows = conn.execute(
            f"""
            SELECT * FROM my_account_topics
            {where_sql}
            ORDER BY CASE status WHEN 'saved' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, id DESC;
            """,
            params,
        ).fetchall()
        topics = [_hydrate_topic(r, conn) for r in rows]
        return {"status": "success", "topics": topics, "account": _hydrate_account(acc_row, conn)}
    finally:
        conn.close()


@router.patch("/api/my-accounts/topics/{topic_id}/status")
def update_topic_status(topic_id: int, body: TopicStatusUpdate):
    new_status = (body.status or "").strip()
    if new_status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail=f"无效状态，仅支持: {', '.join(sorted(ALLOWED_STATUSES))}")

    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="选题不存在")
        conn.execute("UPDATE my_account_topics SET status = ? WHERE id = ?;", (new_status, topic_id))
        conn.commit()
        row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        return {"status": "success", "topic": _hydrate_topic(row, conn)}
    finally:
        conn.close()


@router.patch("/api/my-accounts/topics/{topic_id}/feedback")
def update_topic_feedback(topic_id: int, body: TopicFeedbackUpdate):
    perf = (body.performance_status or "").strip().lower()
    if perf not in {"normal", "viral", "flop"}:
        raise HTTPException(status_code=400, detail="效果状态仅支持 normal / viral / flop")
    notes = (body.performance_notes or "").strip()

    conn = _db_conn()
    try:
        exists = conn.execute("SELECT id FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="选题不存在")
        conn.execute(
            "UPDATE my_account_topics SET performance_status = ?, performance_notes = ? WHERE id = ?;",
            (perf, notes, topic_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        return {"status": "success", "topic": _hydrate_topic(row, conn)}
    finally:
        conn.close()


@router.post("/api/my-accounts/topics/{topic_id}/extend")
def extend_account_viral_topic(topic_id: int, body: Optional[TopicExtendRequest] = None):
    """基于已爆款选题裂变衍生 2~5 条续集或跨角度选题"""
    req = body or TopicExtendRequest()
    with _gen_lock:
        return extend_viral_topic(
            topic_id=topic_id,
            count=req.count,
            extension_hint=req.extension_hint,
            engine=req.engine,
            helpers=_producer_helpers(),
        )


@router.delete("/api/my-accounts/scripts/{script_id}")
def delete_topic_script(script_id: int):
    """删除单条成稿版本，并自动将剩余最新版本同步回选题主表"""
    conn = _db_conn()
    try:
        s_row = conn.execute("SELECT id, topic_id FROM topic_scripts WHERE id = ?;", (script_id,)).fetchone()
        if not s_row:
            raise HTTPException(status_code=404, detail="成稿版本不存在")
        topic_id = int(s_row["topic_id"])
        conn.execute("DELETE FROM topic_scripts WHERE id = ?;", (script_id,))

        latest = conn.execute(
            "SELECT * FROM topic_scripts WHERE topic_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1;",
            (topic_id,),
        ).fetchone()
        if latest:
            conn.execute(
                """
                UPDATE my_account_topics
                SET script_content = ?,
                    production_notes_json = ?,
                    script_status = 'ready',
                    script_revision = ?,
                    voice_preset_id = ?,
                    voice_preset_name = ?
                WHERE id = ?;
                """,
                (
                    latest["script_content"] or "",
                    latest["production_notes_json"] or "{}",
                    int(latest["revision"] or 1),
                    int(latest["voice_blogger_id"] or 0),
                    latest["voice_blogger_name"] or "",
                    topic_id,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE my_account_topics
                SET script_content = '',
                    production_notes_json = '{}',
                    script_status = 'none',
                    script_revision = 0,
                    voice_preset_id = 0,
                    voice_preset_name = ''
                WHERE id = ?;
                """,
                (topic_id,),
            )
        conn.commit()
        t_row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        return {
            "status": "success",
            "deleted_id": script_id,
            "topic": _hydrate_topic(t_row, conn) if t_row else None,
        }
    finally:
        conn.close()


def _select_candidate_notes(
    conn: sqlite3.Connection,
    account_id: int,
    ref_blogger_ids: list[int],
    days: int = 7,
    limit: Optional[int] = None,
    archetype: Optional[Dict[str, Any]] = None,
) -> tuple[list[dict], dict[int, dict]]:
    """筛选候选对标作品：指定近 N 天 (days>0) 时全量返回该窗口内全部作品；days<=0 时按模式分选历史代表作。"""
    active_archetype = archetype or get_archetype(None)
    placeholders = ",".join("?" for _ in ref_blogger_ids)
    blogger_rows = conn.execute(
        f"SELECT id, name, avg_likes, category, platform FROM bloggers WHERE id IN ({placeholders});",
        ref_blogger_ids,
    ).fetchall()
    bloggers_map = {int(b["id"]): dict(b) for b in blogger_rows}
    if not bloggers_map:
        return [], {}

    all_notes = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT id, blogger_id, title, desc, summary, cleaned_summary, type,
                   likes, collects, comments, shares, comments_json, published_at
            FROM blogger_notes
            WHERE blogger_id IN ({placeholders});
            """,
            ref_blogger_ids,
        ).fetchall()
    ]
    if not all_notes:
        return [], bloggers_map

    # 统计若 avg_likes 为 0 时的单博主均值兜底
    notes_by_blogger: dict[int, list[dict]] = {}
    for n in all_notes:
        notes_by_blogger.setdefault(int(n["blogger_id"]), []).append(n)

    fallback_avg: dict[int, float] = {}
    for bid, n_list in notes_by_blogger.items():
        avg_val = float(bloggers_map[bid].get("avg_likes") or 0)
        if avg_val <= 0:
            avg_val = sum(int(x.get("likes") or 0) for x in n_list) / max(len(n_list), 1)
        fallback_avg[bid] = max(avg_val, 1.0)

    # 14 天冷却期标记：用于排序降权而非在近期窗口内硬隐藏
    recent_rows = conn.execute(
        """
        SELECT ref_notes_json
        FROM my_account_topics
        WHERE account_id = ? AND datetime(created_at) >= datetime('now', '-14 days');
        """,
        (account_id,),
    ).fetchall()
    used_note_ids = set()
    for rr in recent_rows:
        for rn in _safe_json_loads(rr["ref_notes_json"], []):
            if isinstance(rn, dict) and rn.get("note_id"):
                used_note_ids.add(str(rn["note_id"]))

    window_days = max(0, int(days or 0))
    cutoff_date = (datetime.now() - timedelta(days=window_days)).strftime("%Y-%m-%d") if window_days > 0 else ""

    enriched: list[dict] = []
    for n in all_notes:
        pub_str = str(n.get("published_at") or "").strip()
        if window_days > 0:
            if not pub_str or pub_str[:10] < cutoff_date:
                continue

        bid = int(n["blogger_id"])
        b_info = bloggers_map.get(bid, {})
        inspected = _inspect_note_materials(n, b_info.get("name") or "未知博主", fallback_avg[bid])
        score = score_candidate_note_by_mode(inspected, active_archetype)
        inspected["_rank_score"] = score
        inspected["recently_used"] = inspected["note_id"] in used_note_ids
        enriched.append(inspected)

    if window_days > 0:
        # 近 N 天窗口全量送审：未引用过的排前面、含 AI 摘要的排前面、最新发布优先
        enriched.sort(
            key=lambda x: (
                0 if x["recently_used"] else 1,
                1 if x["has_summary"] else 0,
                x.get("published_at") or "",
                x["_rank_score"],
            ),
            reverse=True,
        )
        if limit and limit > 0:
            return enriched[:limit], bloggers_map
        return enriched, bloggers_map

    # 全部历史模式 (days=0)：保留安全上限并兼顾多博主代表性
    effective_limit = int(limit or 12)
    scored_fresh = [x for x in enriched if not x["recently_used"]]
    scored_used = [x for x in enriched if x["recently_used"]]
    scored_fresh.sort(key=lambda x: (1 if x["has_summary"] else 0, x["_rank_score"]), reverse=True)
    scored_used.sort(key=lambda x: (1 if x["has_summary"] else 0, x["_rank_score"]), reverse=True)
    pool = scored_fresh + (scored_used if len(scored_fresh) < min(4, len(enriched)) else [])

    selected = []
    per_blogger_cap: dict[int, int] = {}
    max_per_blogger = max(2, effective_limit // max(len(bloggers_map), 1) + 1)
    for item in pool:
        bid = int(item["blogger_id"])
        if per_blogger_cap.get(bid, 0) < max_per_blogger:
            selected.append(item)
            per_blogger_cap[bid] = per_blogger_cap.get(bid, 0) + 1
            if len(selected) >= effective_limit:
                break

    if len(selected) < effective_limit:
        picked_ids = {s["note_id"] for s in selected}
        for item in pool:
            if item["note_id"] not in picked_ids:
                selected.append(item)
                if len(selected) >= effective_limit:
                    break

    return selected, bloggers_map


def _select_mainstream_hotspots(conn: sqlite3.Connection, limit: int = 12) -> list[dict]:
    """筛选近 3 天高价值主流热点作为 30% 借势外衣参考"""
    rows = conn.execute(
        """
        SELECT id, unique_key, title, heat, source, domain, emotion, topic_value, graft_angle, hot_reason, date_str
        FROM trending_topics
        WHERE date_str != ''
          AND platform_tier != 'geek'
          AND topic_value != '过滤-低价值噪音'
        ORDER BY
            CASE topic_value
                WHEN 'S级-必蹭爆点' THEN 3
                WHEN 'A级-可借壳' THEN 2
                ELSE 1
            END DESC,
            date_str DESC,
            heat_num DESC
        LIMIT ?;
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def _generate_topics_internal(account_id: int, req: GenerateTopicsRequest) -> dict:
    count = max(1, min(6, int(req.count or 4)))
    days = max(0, min(365, int(req.days if req.days is not None else 7)))

    with _gen_lock:
        conn = _db_conn()
        try:
            acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (account_id,)).fetchone()
            if not acc_row:
                raise HTTPException(status_code=404, detail="账号不存在")
            acc = dict(acc_row)
            archetype = get_archetype(acc.get("account_mode"))
            ref_ids = _normalize_blogger_ids(_safe_json_loads(acc.get("ref_bloggers_json"), []))
            ref_x_list_ids = _normalize_x_list_ids(_safe_json_loads(acc.get("ref_x_lists_json"), []))
            if not ref_ids and not ref_x_list_ids:
                raise HTTPException(status_code=400, detail="请先勾选绑定至少 1 位对标博主或 1 个 X 海外情报 List。")

            candidates, bloggers_map = ([], {})
            if ref_ids:
                candidates, bloggers_map = _select_candidate_notes(
                    conn,
                    account_id,
                    ref_ids,
                    days=days,
                    limit=(None if days > 0 else 12),
                    archetype=archetype,
                )
            x_candidates = _select_candidate_x_tweets(
                conn,
                ref_x_list_ids,
                days=days,
                limit=15,
            )
            if not candidates and not x_candidates:
                if days > 0:
                    raise HTTPException(
                        status_code=400,
                        detail=f"绑定的对标博主与 X List 近 {days} 天暂无可用素材，请先同步数据或将时间窗切换为近14天 / 近30天 / 全部历史。",
                    )
                raise HTTPException(status_code=400, detail="当前绑定的对标博主与 X List 尚无素材数据，请先同步采集。")

            hotspots = _select_mainstream_hotspots(conn, limit=12) if req.use_hotspots else []
        finally:
            conn.close()

        # 读取绑定博主的完整创作指南（SKILL.md，不截断）
        blogger_skill_blocks = []
        for bid, b_info in bloggers_map.items():
            sk = _find_blogger_skill_files(b_info["name"], blogger_id=bid)
            full_skill = (sk.get("skill_content") or "").strip() or _read_full_text(sk["skill_md_path"])
            if full_skill:
                blogger_skill_blocks.append(f"### 对标博主：{b_info['name']} ({b_info.get('category') or ''})\n{full_skill}")

        notes_prompt_blocks = []
        notes_by_id = {c["note_id"]: c for c in candidates}
        for idx, c in enumerate(candidates, 1):
            # 选题阶段严格只传完整 AI 摘要（不传原文逐字稿）；若无摘要仅传标题与互动/热评
            if c.get("has_summary"):
                body_block = f"   AI完整摘要:\n{c['summary_text']}"
            else:
                body_block = "   AI完整摘要: （暂无AI摘要，请仅结合上方标题表达的核心方向与数据/热评研判，严禁脑补未给出的正文细节）"

            comments_str = "；".join(
                f"[{cm['likes']}赞]{cm['content'][:90]}" for cm in c["top_comments"][:5]
            ) or "暂无已抓取评论"
            used_tag = " [近14天已参考过]" if c.get("recently_used") else ""
            notes_prompt_blocks.append(
                f"{idx}. note_id={c['note_id']} | 博主={c['blogger_name']} | 发布时间={c.get('published_at') or '未知'}{used_tag} | 标题=《{c['title']}》\n"
                f"   数据指标: 点赞 {c['likes']} (相对该博主平时 {c['viral_ratio']}x 爆款) / 收藏 {c['collects']} (藏赞比 {c['collect_like_ratio']}) / 评论 {c['comments']} (评赞比 {c['comment_like_ratio']}) / 转发 {c['shares']} (转赞比 {c['share_like_ratio']})\n"
                f"{body_block}\n"
                f"   热评线索: {comments_str}"
            )

        x_prompt_blocks = []
        for idx, xc in enumerate(x_candidates, 1):
            notes_by_id[xc["note_id"]] = xc
            cat_tag = f" | AI分类={xc['ai_category']}" if xc.get("ai_category") else ""
            zh_line = f"\n   中文译文/摘要: {xc['ai_summary'] or xc['text_zh'][:260]}" if (xc.get("ai_summary") or xc.get("text_zh")) else ""
            x_prompt_blocks.append(
                f"{idx}. note_id={xc['note_id']} | 来源={xc['blogger_name']} (粉丝 {xc['followers']}) | 发布={xc['published_at'] or '未知'}{cat_tag}\n"
                f"   数据指标: 曝光 {xc['views']} / 收藏 {xc['collects']} (收藏比 {xc['bookmark_ratio']}) / 点赞 {xc['likes']} / 爆文倍 {xc['viral_ratio']}x\n"
                f"   推文正文: {xc['text'][:420]}{zh_line}"
            )
        x_section_block = (
            "\n\n【三B、海外 X 情报一手物料池（来自绑定 X List 的高信号推文；既可单独成题，也鼓励用「海外一手新料 × 国内对标爆款结构」跨界融合，引用时将 note_id=x_tweet:... 写入 ref_notes）】\n"
            + "\n".join(x_prompt_blocks)
            if x_prompt_blocks
            else ""
        )

        hotspots_block = "本次未启用热点辅助（仅基于对标拆解生成）。"
        hotspots_by_key = {}
        if hotspots:
            lines = []
            for h in hotspots:
                hk = str(h.get("unique_key") or h.get("id"))
                hotspots_by_key[hk] = h
                hotspots_by_key[str(h.get("id"))] = h
                lines.append(
                    f"- hotspot_id={hk} | [{h.get('source')}/{h.get('topic_value')}] {h.get('title')} "
                    f"(领域:{h.get('domain')} | 情绪:{h.get('emotion')} | 嫁接建议:{h.get('graft_angle') or h.get('hot_reason') or '无'})"
                )
            hotspots_block = "\n".join(lines)

        engine = (req.engine or "cli").strip().lower()
        if engine not in {"cli", "api"}:
            engine = "cli"

        focus_line = f"\n补充临时侧重方向（优先考虑）：{req.focus_hint.strip()}" if (req.focus_hint or "").strip() else ""

        acc_profile_block = _format_account_profile_block(acc)
        acc_schema = _normalize_profile_schema(_safe_json_loads(acc.get("profile_schema_json"), {}))
        hook_visual_cue = (
            acc_schema.get("visual_hammer")
            or acc_schema.get("audio_hammer")
            or acc_schema.get("visual_tone")
            or acc.get("visual_memory")
            or "贴合受众痛点的第一眼画面抓手"
        )

        # 读取绑定博主的创作指南文件路径（供 CLI 智能体按需读取完整细节）
        blogger_file_hints = []
        for bid, b_info in bloggers_map.items():
            sk = _find_blogger_skill_files(b_info["name"], blogger_id=bid)
            if sk["skill_md_path"]:
                blogger_file_hints.append(f"- {b_info['name']}: {sk['skill_md_path'].replace(chr(92), '/')}")

        archetype_path = (archetype.get("file_path") or "").replace("\\", "/")
        mode_guidance_map = {
            "product_review": "本账号为【种草带货 / 测评避坑】模式：选题必须落在帮用户省钱、防踩雷与明确买不买，严禁虚构价格或实测参数。",
            "insight_talk": "本账号为【认知口播 / 人物历史】模式：聚焦反常识商业/历史洞察或情绪嘴替，严禁硬塞 AI 工具步骤或强迫「评论区扣词领模板」。",
            "knowledge_private": "本账号为【工具测评 / 实操攻略】模式：聚焦高收藏实操步骤、真实优劣边界或行业避坑攻略；仅当账号方向要求时才设计领资料钩子。",
            "drama_ad": "本账号为【情感故事 / 剧情商单】模式：请按账号定位走「单人情感经历口播」或「多人 4 拍反转商单剧」，严禁输出干货 123 点提纲。",
        }
        mode_guidance = mode_guidance_map.get(
            archetype["id"],
            "请严格遵照激活模式规范与选题筛选标准组织 outline，并明确标注贴合目标受众的切入角度。",
        )
        window_desc = f"近 {days} 天全量作品（共 {len(candidates)} 篇）" if days > 0 else f"全历史精选代表作（共 {len(candidates)} 篇）"
        user_prompt = f"""# 模式 B：account_topics（70% 对标 + 30% 热点 · 2倍候选淘汰筛选）

【激活账号模式 (Archetype)】：`{archetype['id']}`（{archetype['label']}） | 规范文件：`{archetype_path or '内置默认'}`
{mode_guidance}

{archetype.get('prompt_markdown') or ''}

【一、目标账号定位与方向备注】
{acc_profile_block}{focus_line}

【二、绑定对标博主的完整创作指南 (SKILL.md) 与路径】
{chr(10).join(blogger_file_hints) if blogger_file_hints else '（无外部文件路径）'}
{chr(10).join(blogger_skill_blocks) if blogger_skill_blocks else '暂无已蒸馏 SKILL.md，请直接依据下方摘要与数据研判。'}

【三、核心物料池：{window_desc}（只提供 AI 完整摘要或标题线索）】
{chr(10).join(notes_prompt_blocks) if notes_prompt_blocks else '（当前未绑定国内对标博主，请直接以【三B、海外 X 情报一手物料池】为核心素材生成选题）'}{x_section_block}

【四、辅助物料池：近 3 天高价值全网热点（30%权重，仅作外壳借势，切勿硬蹭与定位冲突的内容）】
{hotspots_block}

【五、硬核选题标准与「先出后杀」淘汰铁律】
请严格按照 `topic_selection_rubric.md` 为账号「{acc.get('name')}」完成以下两步思考，最终只输出最优 {count} 条：
1. **2 倍候选淘汰**：在内部先拟 {count * 2} 个候选方向，逐条过 **5 道硬闸门**，不达标直接枪毙，只保留最能打的 {count} 条：
   - **闸门 1（给谁看 & 有啥用）**：前 3 秒就知道在喊哪类具体人；必须实实在在帮他「避亏 / 省钱 / 省时 / 拿来照做 / 情绪嘴替」之一，拒绝泛大道理；并将人群、痛点与解法明确填进 `editorial_brief.target_audience` / `pain_point` / `solution_value`；
   - **闸门 2（凭什么收藏/转发）**：必须在 `editorial_brief.why_this_topic` 与 `editorial_brief.interaction_trigger`（同步概括进 `why_it_works`）中用具体话说明为什么现在做、观众凭什么点收藏/转发/评论，禁止“干货满满”等套话；
   - **闸门 3（主旨唯一 + 鼓励同主题多对标融合）**：**鼓励将讨论同一核心议题的 2~3 篇互补对标素材融合成 1 条更立体的选题**（全部写入 `ref_notes` 数组并在 `role` 写清各自作用，如「痛点切口 / 算账论据 / 反差案例」；单篇足够扎实也可只引 1 篇），仅严禁把风马牛不相及的跨主题作品硬缝成标题讲A、大纲讲B的拼盘；
   - **闸门 4（人话过滤 · 禁生造词）**：严禁出现「7秒记忆的新人」「交互摩擦成本」等生造词或咨询黑话，全部讲受众听得懂的大白话；
   - **闸门 5（大纲去原例隔离）**：`hook` 和 `outline` 只写论证骨架与**属于本账号受众的新生活场景方向**，**绝对禁止把原摘要里的具体例子/比喻（如快餐店不要酱、特定车型等）直接写进大纲**，并在 `editorial_brief.fresh_angle` 写清区别于原片的新切口/新场景！
2. 每条选题 `strategy_type` 只能是这四个枚举值之一：`抽结构换内容`、`借故事改场景`、`热点借壳`、`评论区痛点深挖`。
3. `hook` 需结合「{acc.get('platform')}」调性与「{hook_visual_cue}」写出前 3 秒真实动作或第一句话。
4. `ref_hotspot_id` / `ref_hotspot_title` 若纯做对标拆解则留空 `""`。
5. `ai_missing_materials` 写清开拍/写稿前用户还需要补充哪些真实案例、实拍界面或数据证据。
6. **必须完整输出 `editorial_brief` 对象的 6 个字段**（全部讲大白话、每项 15~45 字，不得省略或只用“干货/共鸣”敷衍）。

返回如下严格合法 JSON 格式：
{{
  "topics": [
    {{
      "title": "一眼能看出给谁看、痛在哪、能帮什么忙的标题",
      "strategy_type": "抽结构换内容",
      "editorial_brief": {{
        "target_audience": "具体受众画像（15~25字，如：看到降保证金利好、准备开两融加杠杆的普通散户）",
        "pain_point": "正踩的坑/焦虑点/认知盲区（20~35字，如：只看牛市利好消息冲动上杠杆，没算回调就逼近平仓）",
        "solution_value": "看完拿走什么实在用处（20~35字，如：用10万本金对比亏钱账，帮他在加杠杆前踩刹车）",
        "why_this_topic": "为什么现在拍这条：借了什么热点时效、对标高赞规律或评论区真实争议（20~40字）",
        "interaction_trigger": "凭什么点收藏/转发给谁/在评论区吵什么（15~35字）",
        "fresh_angle": "对比原对标作品换了什么新生活场景或切入视角，避免洗稿撞车（15~35字）"
      }},
      "hook": "前3秒动作/镜头 + 第一句真实口语钩子",
      "outline": [
        "1. 紧扣标题核心问题的开场切口（标明换用什么贴近当前受众的新场景）...",
        "2. 核心因果拆解 / 实操解法 / 情绪冲突升级...",
        "3. 落地收益总结或自然互动收口..."
      ],
      "why_it_works": "一句话总括：服务哪类人、凭什么让观众收藏/转发、以及如何紧扣标题不跑偏",
      "ref_notes": [
        {{"note_id": "真实note_id_1", "role": "主切口/痛点来源"}},
        {{"note_id": "可选同主题互补note_id_2", "role": "论据补强/正反对比/热评佐证"}}
      ],
      "ref_hotspot_id": "",
      "ref_hotspot_title": "",
      "ai_missing_materials": [
        "需要用户自备的真实案例、实测界面或对比证据"
      ]
    }}
  ]
}}
"""
        topics_task_id = f"account_topics_{account_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        topics_t0 = time.time()
        topics_api_model = str(_load_config().get("openai_model_name") or "").strip() if engine != "cli" else ""
        create_task_run(
            task_id=topics_task_id,
            category="ai_gen",
            task_type="account_topics",
            task_label="对标选题生成",
            target_name=f"{acc.get('name') or f'账号#{account_id}'}",
            engine="cli" if engine == "cli" else "openai_api",
            model_name=topics_api_model,
            status="running",
            input_data={
                "account_id": account_id,
                "count": count,
                "days": days,
                "candidate_count": len(candidates),
                "summary_count": sum(1 for c in candidates if c.get("has_summary")),
                "use_hotspots": bool(req.use_hotspots),
                "focus_hint": (req.focus_hint or "").strip(),
                "engine": engine,
            },
        )

        exec_meta = {"engine_used": "api", "cli_bin": None, "cli_model": None, "log_file": None, "log_path": ""}
        try:
            if engine == "cli":
                active_skill_md = resolve_prompt_file("account_architect_skill", SKILL_MD_PATH)
                active_rubric_md = resolve_prompt_file("account_topic_rubric", TOPIC_RUBRIC_PATH)
                ref_files = [active_rubric_md, SKILL_RUBRIC_PATH]
                if archetype.get("file_path"):
                    ref_files.append(archetype["file_path"])
                parsed, exec_meta = _call_cli_skill_json(
                    user_prompt,
                    task_tag="account_topics",
                    timeout_sec=240,
                    skill_md_path=active_skill_md,
                    reference_paths=ref_files,
                    task_id=topics_task_id,
                )
            else:
                rubric_text = get_prompt("account_topic_rubric", "")
                system_prompt = (
                    "你是极挑剔的实战派短视频总编。必须执行「2倍候选 → 5道硬闸门（明确服务人群与帮扶利益 / 说清收藏转发触发器 / 主旨唯一且鼓励同主题 2~3 篇对标互补融合 / 人话过滤禁生造词 / 大纲禁用原片比喻场景）→ 淘汰一半」。\n"
                    f"核心审校标准如下：\n{rubric_text}\n"
                    "请务必以严格合法 JSON 返回，不要输出任何额外说明或 markdown 解释文字。"
                )
                parsed = _call_llm_json(system_prompt, user_prompt)
            raw_topics = parsed.get("topics")
            if not isinstance(raw_topics, list) or not raw_topics:
                raise HTTPException(status_code=502, detail="AI 返回的选题列表为空，请重试。")
        except HTTPException as he:
            finish_task_run(
                topics_task_id,
                status="failed",
                summary=str(he.detail)[:180],
                error_msg=str(he.detail),
                started_ts=topics_t0,
            )
            raise
        except Exception as e:
            finish_task_run(
                topics_task_id,
                status="failed",
                summary=f"选题生成异常: {str(e)[:150]}",
                error_msg=str(e),
                started_ts=topics_t0,
            )
            raise

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        valid_strategies = {"抽结构换内容", "借故事改场景", "热点借壳", "评论区痛点深挖"}

        conn = _db_conn()
        inserted_ids = []
        try:
            cur = conn.cursor()
            for item in raw_topics[:count]:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                strategy = str(item.get("strategy_type") or "抽结构换内容").strip()
                if strategy not in valid_strategies:
                    strategy = "抽结构换内容"
                hook = str(item.get("hook") or "").strip()

                raw_outline = item.get("outline") or []
                if isinstance(raw_outline, str):
                    outline_list = [ln.strip() for ln in raw_outline.splitlines() if ln.strip()]
                elif isinstance(raw_outline, list):
                    outline_list = [str(x).strip() for x in raw_outline if str(x).strip()]
                else:
                    outline_list = []

                why_it_works = str(item.get("why_it_works") or "").strip()
                editorial_brief = _normalize_editorial_brief(
                    item.get("editorial_brief"),
                    fallback_why=why_it_works,
                    raw_item=item,
                )
                if not why_it_works:
                    why_parts = [editorial_brief.get("why_this_topic", ""), editorial_brief.get("interaction_trigger", "")]
                    why_it_works = "；".join(p for p in why_parts if p)

                normalized_refs = []
                for rn in (item.get("ref_notes") or []):
                    nid = ""
                    role = "核心对标参考"
                    if isinstance(rn, dict):
                        nid = str(rn.get("note_id") or "").strip()
                        role = str(rn.get("role") or "核心对标参考").strip()
                    elif isinstance(rn, str):
                        nid = rn.strip()
                    cand = notes_by_id.get(nid)
                    if not cand and nid:
                        # 模糊前缀容错
                        cand = next((v for k, v in notes_by_id.items() if nid in k or k in nid), None)
                    if not cand and candidates:
                        cand = candidates[0]
                    if cand:
                        normalized_refs.append({
                            "note_id": cand["note_id"],
                            "blogger_id": cand.get("blogger_id"),
                            "blogger_name": cand.get("blogger_name") or "未知来源",
                            "title": cand.get("title") or cand["note_id"],
                            "likes": int(cand.get("likes") or 0),
                            "viral_ratio": float(cand.get("viral_ratio") or 0),
                            "role": role,
                        })
                if not normalized_refs and candidates:
                    top_c = candidates[0]
                    normalized_refs.append({
                        "note_id": top_c["note_id"],
                        "blogger_id": top_c["blogger_id"],
                        "blogger_name": top_c["blogger_name"],
                        "title": top_c["title"],
                        "likes": top_c["likes"],
                        "viral_ratio": top_c["viral_ratio"],
                        "role": "主力对标作品",
                    })

                hotspot_id = str(item.get("ref_hotspot_id") or "").strip()
                hotspot_title = str(item.get("ref_hotspot_title") or "").strip()
                if hotspot_id and hotspot_id in hotspots_by_key:
                    hotspot_title = hotspot_title or hotspots_by_key[hotspot_id].get("title") or ""
                elif hotspot_title and not hotspot_id:
                    hotspot_id = ""

                ai_missing = item.get("ai_missing_materials") or []
                if isinstance(ai_missing, str):
                    ai_missing = [ai_missing]
                ai_missing = [str(x).strip() for x in ai_missing if str(x).strip()]

                checks_snapshot = {"ai_missing_materials": ai_missing}
                cur.execute(
                    """
                    INSERT INTO my_account_topics
                        (account_id, title, strategy_type, hook, outline_json, why_it_works, editorial_brief_json,
                         ref_notes_json, ref_hotspot_id, ref_hotspot_title, material_checks_json, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?);
                    """,
                    (
                        account_id,
                        title,
                        strategy,
                        hook,
                        json.dumps(outline_list, ensure_ascii=False),
                        why_it_works,
                        json.dumps(editorial_brief, ensure_ascii=False),
                        json.dumps(normalized_refs, ensure_ascii=False),
                        hotspot_id,
                        hotspot_title,
                        json.dumps(checks_snapshot, ensure_ascii=False),
                        now_str,
                    ),
                )
                inserted_ids.append(cur.lastrowid)

            conn.execute(
                "UPDATE my_accounts SET last_generated_at = ?, updated_at = ? WHERE id = ?;",
                (now_str, now_str, account_id),
            )
            conn.commit()

            created_topics = []
            if inserted_ids:
                phs = ",".join("?" for _ in inserted_ids)
                t_rows = conn.execute(
                    f"SELECT * FROM my_account_topics WHERE id IN ({phs}) ORDER BY id DESC;",
                    inserted_ids,
                ).fetchall()
                created_topics = [_hydrate_topic(r, conn) for r in t_rows]

            finish_task_run(
                topics_task_id,
                status="success",
                summary=f"为「{acc.get('name')}」生成 {len(created_topics)} 条定制选题（{window_desc}）",
                output_data={
                    "nav_tab": "my-accounts",
                    "account_id": account_id,
                    "window_days": days,
                    "candidate_count": len(candidates),
                    "generated_count": len(created_topics),
                    "titles": [t.get("title") for t in created_topics[:5]],
                },
                engine=(exec_meta.get("cli_bin") or "agy") if engine == "cli" else "openai_api",
                model_name=str(exec_meta.get("cli_model") or topics_api_model or "").strip(),
                log_path=str(exec_meta.get("log_path") or "") or None,
                started_ts=topics_t0,
            )

            return {
                "status": "success",
                "task_id": topics_task_id,
                "window_days": days,
                "candidate_count": len(candidates),
                "generated_count": len(created_topics),
                "topics": created_topics,
                **exec_meta,
            }
        except HTTPException as he:
            try:
                conn.rollback()
            except Exception:
                pass
            finish_task_run(
                topics_task_id,
                status="failed",
                summary=str(he.detail)[:180],
                error_msg=str(he.detail),
                log_path=str(exec_meta.get("log_path") or "") or None,
                started_ts=topics_t0,
            )
            raise
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            finish_task_run(
                topics_task_id,
                status="failed",
                summary=f"选题入库异常: {str(e)[:150]}",
                error_msg=str(e),
                log_path=str(exec_meta.get("log_path") or "") or None,
                started_ts=topics_t0,
            )
            raise
        finally:
            conn.close()


@router.post("/api/my-accounts/{account_id}/topics/generate")
def generate_account_topics(account_id: int, body: Optional[GenerateTopicsRequest] = None):
    req = body or GenerateTopicsRequest()
    return _generate_topics_internal(account_id, req)


def _producer_helpers() -> dict:
    return {
        "db_conn": _db_conn,
        "safe_json_loads": _safe_json_loads,
        "inspect_note_materials": _inspect_note_materials,
        "find_blogger_skill_files": _find_blogger_skill_files,
        "read_text_limited": _read_text_limited,
        "format_account_profile_block": _format_account_profile_block,
        "extract_top_comments": _extract_top_comments,
        "hydrate_topic": _hydrate_topic,
        "call_cli_skill_json": _call_cli_skill_json,
        "call_llm_json": _call_llm_json,
    }


@router.post("/api/my-accounts/topics/{topic_id}/produce-script")
def produce_account_topic_script(topic_id: int, body: Optional[ProduceScriptRequest] = None):
    """对选中选题新建版本或修订指定成稿（支持已蒸馏对标口吻 + 1行防克隆覆盖 + 角度微调）"""
    req = body or ProduceScriptRequest()
    with _gen_lock:
        return produce_topic_script(
            topic_id=topic_id,
            engine=req.engine,
            revision_feedback=req.revision_feedback,
            ad_product_hint=req.ad_product_hint,
            helpers=_producer_helpers(),
            script_id=req.script_id,
            claimer_name=req.claimer_name,
            angle_hint=req.angle_hint,
            voice_blogger_id=req.voice_blogger_id,
            persona_override=req.persona_override,
        )


@router.get("/api/my-accounts/topics/{topic_id}/script")
def get_account_topic_script(topic_id: int):
    """获取单条选题全部成稿版本与当前活跃完整成稿及制作注意事项"""
    conn = _db_conn()
    try:
        row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="选题不存在")
        hydrated = _hydrate_topic(row, conn)
        return {
            "status": "success",
            "topic_id": topic_id,
            "title": hydrated["title"],
            "performance_status": hydrated["performance_status"],
            "performance_notes": hydrated["performance_notes"],
            "script_status": hydrated["script_status"],
            "script_revision": hydrated["script_revision"],
            "script_count": hydrated["script_count"],
            "scripts": hydrated["scripts"],
            "voice_preset_id": hydrated["voice_preset_id"],
            "voice_preset_name": hydrated["voice_preset_name"],
            "script_content": hydrated["script_content"],
            "production_notes": hydrated["production_notes"],
        }
    finally:
        conn.close()


def _assemble_topic_prompt_pack(
    t_row: sqlite3.Row,
    acc_row: sqlite3.Row,
    conn: sqlite3.Connection,
    hydrated_topic: Optional[dict] = None,
) -> dict:
    """内部复用函数：将单条选题及其选题库约束、对标逐字稿、高赞热评、SKILL.md、热点组装为完整 Markdown 提示词包"""
    topic = hydrated_topic or _hydrate_topic(t_row, conn)
    topic_id = int(topic["id"])
    acc = dict(acc_row)
    ref_notes = topic["ref_notes"] or []
    material_checks = topic["material_checks"]

    note_sections = []
    unique_blogger_names = []
    for idx, rn in enumerate(ref_notes, 1):
        nid = str(rn.get("note_id") or "").strip()
        bname = rn.get("blogger_name") or "未知博主"
        if bname not in unique_blogger_names:
            unique_blogger_names.append(bname)

        if nid.startswith("x_tweet:"):
            tid = nid.split("x_tweet:", 1)[1].strip()
            x_row = conn.execute("SELECT * FROM x_tweets WHERE tweet_id = ?;", (tid,)).fetchone()
            if x_row:
                xd = dict(x_row)
                zh_part = f"\n\n#### 中文译文 / AI 爆点摘要\n{xd.get('ai_summary') or ''}\n{xd.get('text_zh') or ''}".strip()
                note_sections.append(
                    f"### 海外情报 {idx}：《{xd.get('ai_summary') or rn.get('title') or tid}》\n"
                    f"- **来源作者**：X · @{xd.get('author') or ''}（粉丝 {xd.get('followers') or 0}） | **承担角色**：{rn.get('role') or '海外一手情报'}\n"
                    f"- **原帖链接**：{xd.get('url') or ''}\n"
                    f"- **互动表现**：曝光 {xd.get('views') or 0} / 收藏 {xd.get('bookmarks') or 0}（收藏比 {xd.get('bookmark_ratio') or 0}） / 点赞 {xd.get('likes') or 0} / 爆文倍 {xd.get('viral_ratio') or 0}x\n\n"
                    f"#### 原始推文正文\n{(xd.get('text') or '').strip()}"
                    + (f"\n\n{zh_part}" if (xd.get("ai_summary") or xd.get("text_zh")) else "")
                    + "\n"
                )
                continue

        n_row = conn.execute(
            """
            SELECT n.*, b.avg_likes AS blogger_avg_likes, b.name AS b_name, COALESCE(b.platform, '') AS b_platform
            FROM blogger_notes n
            LEFT JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ?;
            """,
            (nid,),
        ).fetchone()

        if n_row:
            n_dict = dict(n_row)
            raw_bname = str(n_dict.get("b_name") or bname or "").strip()
            inbox_author = str(n_dict.get("inbox_author_name") or "").strip()
            disp_bname = f"收件箱({inbox_author})" if (str(n_dict.get("b_platform") or "").lower() == "inbox" and inbox_author) else raw_bname
            inspected = _inspect_note_materials(
                n_dict,
                disp_bname,
                float(n_dict.get("blogger_avg_likes") or 0),
            )
            transcript_body = (
                inspected["transcript_text"].strip()
                if inspected["has_transcript"]
                else "> ⚠️ **缺失逐字稿**：此对标视频尚未完成语音转文字，建议先回到「对标灵感」点击语音转录后再生成提示词包，或由你在下面手动补充文案。"
            )

            if inspected["top_comments"]:
                comments_md = "\n".join(
                    f"- **[{c['likes']}赞] {c['author']}**: {c['content']}"
                    for c in inspected["top_comments"]
                )
            else:
                comments_md = "- （暂无已采集的高赞评论）"

            note_sections.append(
                f"### 参考作品 {idx}：《{inspected['title']}》\n"
                f"- **来源博主**：{inspected['blogger_name']} | **承担角色**：{rn.get('role') or '对标参考'}\n"
                f"- **互动表现**：点赞 {inspected['likes']}（{inspected['viral_ratio']}x 爆款） / 收藏 {inspected['collects']} / 评论 {inspected['comments']} / 转发 {inspected['shares']}\n\n"
                f"#### 完整口播逐字稿 / 正文\n{transcript_body}\n\n"
                f"#### 高赞热评（观众真实槽点/情绪）\n{comments_md}\n"
            )
        else:
            note_sections.append(
                f"### 参考作品 {idx}：《{rn.get('title') or nid}》\n"
                f"- 来源博主：{bname}（未在本地库匹配到完整记录）\n"
            )

    skill_sections = []
    for bname in unique_blogger_names:
        sk = _find_blogger_skill_files(bname, conn=conn)
        skill_txt = (sk.get("skill_content") or "").strip() or _read_full_text(sk["skill_md_path"])
        if skill_txt:
            skill_sections.append(f"### 对标博主创作指南：{bname}\n#### SKILL.md（完整版）\n{skill_txt}")

    hotspot_md = ""
    if topic.get("ref_hotspot_id") or topic.get("ref_hotspot_title"):
        h_row = None
        if topic.get("ref_hotspot_id"):
            h_row = conn.execute(
                "SELECT * FROM trending_topics WHERE unique_key = ? OR CAST(id AS TEXT) = ? LIMIT 1;",
                (topic["ref_hotspot_id"], topic["ref_hotspot_id"]),
            ).fetchone()
        if h_row:
            h = dict(h_row)
            hotspot_md = (
                f"## 五、借势热点背景（30%辅助流量外壳）\n"
                f"- **热搜标题**：{h.get('title')}（{h.get('source')} · {h.get('date_str')}）\n"
                f"- **领域/情绪**：{h.get('domain')} / {h.get('emotion')} / {h.get('topic_value')}\n"
                f"- **全网爆点**：{h.get('hot_reason') or '无'}\n"
                f"- **建议嫁接角度**：{h.get('graft_angle') or '无'}\n"
            )
        else:
            hotspot_md = (
                f"## 五、借势热点背景（30%辅助流量外壳）\n"
                f"- **关联热点**：{topic.get('ref_hotspot_title')}\n"
            )

    outline_md = "\n".join(f"{line}" for line in (topic.get("outline") or [])) or "1. 见拆解说明"
    missing_all = (material_checks.get("missing_items") or []) + [
        f"[拍摄/实操弹药补充] {x}" for x in (material_checks.get("ai_missing_materials") or [])
    ]
    missing_md = (
        "\n".join(f"- ⚠️ {m}" for m in missing_all)
        if missing_all
        else "- ✅ 核心逐字稿与账号基础弹药已就位，可直接让 AI 成稿。"
    )

    acc_profile_md = _format_account_profile_block(acc)
    md_parts = [
        f"# 🎬 爆款二创/创作完整提示词包：{topic['title']}",
        (
            "## 一、我的账号 18 维人设、定位与视听记忆符号（最高约束优先级）\n"
            f"{acc_profile_md}"
        ),
        (
            "## 二、本期选题方案与拆解结构\n"
            f"- **策略类型**：{topic.get('strategy_type')}\n"
            f"- **前3秒黄金钩子 (Hook)**：{topic.get('hook')}\n"
            f"{_format_editorial_brief_md(topic)}\n"
            f"- **内容结构大纲**：\n{outline_md}"
        ),
        "## 三、对标原爆款逐字稿与高赞热评参考\n" + ("\n---\n".join(note_sections) if note_sections else "无关联作品"),
        (
            "## 四、对标博主创作指南（SKILL.md）\n"
            + ("\n---\n".join(skill_sections) if skill_sections else "（当前绑定博主暂无生成的 SKILL.md，请重点学习第三部分原逐字稿节奏）")
        ),
    ]
    if hotspot_md:
        md_parts.append(hotspot_md)

    md_parts.append(
        "## 六、当前素材缺口自检与给创作 AI 的执行指令\n"
        f"### 素材缺口提醒\n{missing_md}\n\n"
        "### 执行要求\n"
        f"请严格扮演「{acc.get('name')}（{acc.get('platform')}）」主理人：\n"
        "1. 提取上述对标爆款的结构骨架或故事张力，**绝不照抄原博主经历**，必须用我方真实弹药库/业务场景替换重写。\n"
        "2. 严格遵守我的定位红线，并在脚本正文中使用 `[画面/景别/记忆点提示]` 标出分镜与记忆点设计。\n"
        "3. 若遇上面列出的「素材缺口」，在正文相应位置用 `【待我补充真实细节：...】` 留出占位，不要虚构假数据。\n"
        "4. 直接输出：2 个高点击率备选标题 + 完整口播/图文分镜脚本。\n"
        "5. 保留第二节的前3秒开场动作与核心比喻，但中段论证严禁照搬大纲原句：必须按第四节 `SKILL.md`（若已挂载）的口语节奏与叙事风格重说；第三节『高赞热评』仅作可选参考，若恰好贴合正文调性可自然揉入 1~2 条（如高频情绪原声或反方质疑），不贴合或违和则直接不用，严禁硬凑。"
    )

    markdown = "\n\n".join(md_parts)
    return {
        "status": "success",
        "topic_id": topic_id,
        "title": topic["title"],
        "char_count": len(markdown),
        "material_checks": material_checks,
        "markdown": markdown,
    }


@router.get("/api/my-accounts/topics/{topic_id}/prompt-pack")
def get_topic_prompt_pack(topic_id: int):
    """组装选题对应的完整 Markdown 创作提示词包（选题库方向 + 选题骨架 + 对标全文 + 热评 + SKILL.md + 热点）"""
    conn = _db_conn()
    try:
        t_row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not t_row:
            raise HTTPException(status_code=404, detail="选题不存在")
        acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (t_row["account_id"],)).fetchone()
        if not acc_row:
            raise HTTPException(status_code=404, detail="所属账号不存在")
        return _assemble_topic_prompt_pack(t_row, acc_row, conn)
    finally:
        conn.close()


def _my_accounts_auto_loop():
    """低频自动化：仅当账号显式开启 auto_generate 且距上次超过 48 小时，才静默补生成 1 批"""
    time.sleep(30)
    while True:
        try:
            cfg = _load_config()
            has_cli = False
            try:
                _select_cli_agent(cfg)
                has_cli = True
            except Exception:
                has_cli = False

            has_api = bool((cfg.get("openai_api_key") or "").strip())
            auto_engine = "cli" if has_cli else ("api" if has_api else "")

            if auto_engine:
                conn = _db_conn()
                try:
                    rows = conn.execute(
                        "SELECT id, last_generated_at, ref_bloggers_json, ref_x_lists_json, auto_draft_top_n FROM my_accounts WHERE auto_generate = 1;"
                    ).fetchall()
                finally:
                    conn.close()

                now = datetime.now()
                for row in rows:
                    ref_ids = _normalize_blogger_ids(_safe_json_loads(row["ref_bloggers_json"], []))
                    ref_x_ids = _normalize_x_list_ids(_safe_json_loads(row["ref_x_lists_json"], []))
                    if not ref_ids and not ref_x_ids:
                        continue
                    need_run = False
                    last_str = (row["last_generated_at"] or "").strip()
                    if not last_str:
                        need_run = True
                    else:
                        try:
                            last_dt = datetime.strptime(last_str, "%Y-%m-%d %H:%M:%S")
                            if now - last_dt >= timedelta(hours=48):
                                need_run = True
                        except Exception:
                            need_run = True
                    if need_run:
                        try:
                            try:
                                gen_res = _generate_topics_internal(
                                    int(row["id"]),
                                    GenerateTopicsRequest(count=4, use_hotspots=True, engine=auto_engine, days=7),
                                )
                            except HTTPException as he:
                                if he.status_code == 400:
                                    gen_res = _generate_topics_internal(
                                        int(row["id"]),
                                        GenerateTopicsRequest(count=4, use_hotspots=True, engine=auto_engine, days=30),
                                    )
                                else:
                                    raise
                            print(f"[MyAccountsAuto] 已为账号 #{row['id']} 自动补充专属选题 ({auto_engine})")
                            top_n = max(0, min(2, int(row["auto_draft_top_n"] or 0)))
                            if top_n > 0:
                                for tp in (gen_res.get("topics") or [])[:top_n]:
                                    try:
                                        with _gen_lock:
                                            produce_topic_script(
                                                topic_id=int(tp["id"]),
                                                engine=auto_engine,
                                                revision_feedback="",
                                                ad_product_hint="",
                                                helpers=_producer_helpers(),
                                            )
                                        print(f"[MyAccountsAuto] 已自动多轮精写选题 #{tp['id']} 成稿")
                                    except Exception as draft_e:
                                        print(f"[MyAccountsAuto] 自动写选题 #{tp['id']} 成稿失败: {draft_e}")
                        except Exception as inner_e:
                            print(f"[MyAccountsAuto] 账号 #{row['id']} 自动生成跳过: {inner_e}")
        except Exception as e:
            print(f"[MyAccountsAuto] 巡检异常: {e}")
        time.sleep(3600)


def start_my_accounts_monitor():
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True
    threading.Thread(target=_my_accounts_auto_loop, daemon=True, name="my-accounts-auto-topics").start()
