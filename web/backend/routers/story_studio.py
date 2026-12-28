"""
web/backend/routers/story_studio.py
核心职责：「爆款框架与母题素材工坊」全链路 API 路由模块。
主要功能：
1. 插拔式大类插件 CRUD（/api/story-studio/domains）：支持自由增删改/启停故事剧情、商业财经、知识干货、观点锐评及自定义大类。
2. 爆款框架库 CRUD 与多模态 AI 拆解（支持指定或自动识别大类与二级驱动标签）。
3. 母题与素材库 CRUD 与 AI 智能拆解（支持母题 motif / 细节 detail / 因果种子 seed 三形态、母题-细节关联挂载及一键拆分）。
4. 融合改编工坊（选框架 × 母题/细节/种子多角色组装 → 槽位大纲 → 纯对白/AI漫剧分镜/口播干货逐字稿）。
"""

import json
import math
import os
import re
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.motif_rules_store import (
        DEFAULT_MOTIF_RULES,
        get_motif_rules,
        reset_motif_rules,
        save_motif_rules,
    )
    from web.backend.services.script_master_service import (
        backfill_existing_framework_variants,
        compute_framework_stats_map,
        empty_framework_stats,
        list_framework_variants,
        match_or_attach_framework_variant,
        merge_frameworks,
        resolve_variant_action,
        scan_benchmark_notes_to_masters,
    )
    from web.backend.services.story_ai import (
        USE_CASE_PRESETS,
        _build_auto_material,
        _normalize_hook_3s,
        _normalize_ip_memes,
        brainstorm_story_seeds_with_ai,
        extract_framework_pipeline,
        extract_material_elements_with_ai,
        fuse_outline_with_ai,
        generate_script_with_ai,
        list_available_engines,
        organize_material_with_ai,
        resolve_engine,
    )
    from web.backend.services.studio_taxonomy import (
        delete_custom_domain,
        get_domain,
        list_domains,
        reset_builtin_domains,
        resolve_domain_pack,
        upsert_domain,
    )
    from web.backend.services.task_logger import create_task_run, finish_task_run
    from web.backend.services.video_keyframes import (
        STORY_STUDIO_DIR,
        download_douyin_video,
        fetch_douyin_work_detail,
        generate_contact_sheets_ffmpeg,
        save_base64_images,
    )
except ImportError:
    from database import get_db_connection, init_db
    from services.motif_rules_store import (
        DEFAULT_MOTIF_RULES,
        get_motif_rules,
        reset_motif_rules,
        save_motif_rules,
    )
    from services.script_master_service import (
        backfill_existing_framework_variants,
        compute_framework_stats_map,
        empty_framework_stats,
        list_framework_variants,
        match_or_attach_framework_variant,
        merge_frameworks,
        resolve_variant_action,
        scan_benchmark_notes_to_masters,
    )
    from services.story_ai import (
        USE_CASE_PRESETS,
        _build_auto_material,
        _normalize_hook_3s,
        _normalize_ip_memes,
        brainstorm_story_seeds_with_ai,
        extract_framework_pipeline,
        extract_material_elements_with_ai,
        fuse_outline_with_ai,
        generate_script_with_ai,
        list_available_engines,
        organize_material_with_ai,
        resolve_engine,
    )
    from services.studio_taxonomy import (
        delete_custom_domain,
        get_domain,
        list_domains,
        reset_builtin_domains,
        resolve_domain_pack,
        upsert_domain,
    )
    from services.task_logger import create_task_run, finish_task_run
    from services.video_keyframes import (
        STORY_STUDIO_DIR,
        download_douyin_video,
        fetch_douyin_work_detail,
        generate_contact_sheets_ffmpeg,
        save_base64_images,
    )

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")

router = APIRouter(tags=["Story Framework & Material Studio"])

_JOBS_LOCK = threading.Lock()
_STUDIO_JOBS: Dict[str, Dict[str, Any]] = {}


def _load_cfg() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _safe_json_loads(raw: Any, default: Any):
    if isinstance(raw, (list, dict)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _normalize_tags(raw_tags: Any) -> List[str]:
    if isinstance(raw_tags, str):
        items = [x.strip() for x in re.split(r"[,，、/|\s]+", raw_tags) if x.strip()]
    elif isinstance(raw_tags, list):
        items = [str(x).strip() for x in raw_tags if str(x).strip()]
    else:
        items = []
    seen = set()
    out: List[str] = []
    for t in items:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _serialize_framework(
    row,
    include_forensic: bool = True,
    stats: Optional[Dict[str, Any]] = None,
    variants: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    d = dict(row)
    forensic_raw = _safe_json_loads(d.get("forensic_json"), {})
    if not isinstance(forensic_raw, dict):
        forensic_raw = {}
    slots = _safe_json_loads(d.get("slots_json"), [])
    if not isinstance(slots, list):
        slots = []
    hook_3s = _normalize_hook_3s(
        _safe_json_loads(d.get("hook_3s_json"), {}),
        forensic_data=forensic_raw,
        slots=slots,
    )
    ip_memes = _normalize_ip_memes(_safe_json_loads(d.get("ip_memes_json"), {}))
    has_forensic = bool(forensic_raw)
    out: Dict[str, Any] = {
        "id": d["id"],
        "title": d["title"],
        "domain": (d.get("domain") or "story").strip() or "story",
        "drive_tag": (d.get("drive_tag") or "").strip(),
        "use_case_tags": _safe_json_loads(d.get("use_case_tags_json"), []),
        "core_engine": d.get("core_engine") or "",
        "emotion_arc": d.get("emotion_arc") or "",
        "hook_3s": hook_3s,
        "ip_memes": ip_memes,
        "slots": slots,
        "pov_variants": _safe_json_loads(d.get("pov_variants_json"), []),
        "source_type": d.get("source_type") or "manual",
        "source_url": d.get("source_url") or "",
        "source_note_id": d.get("source_note_id") or "",
        "source_transcript": d.get("source_transcript") or "",
        "contact_sheets": _safe_json_loads(d.get("contact_sheets_json"), []),
        "has_forensic": has_forensic,
        "forensic_data": forensic_raw if include_forensic else {},
        "stats": stats if isinstance(stats, dict) else empty_framework_stats(),
        "usage_count": int(d.get("usage_count") or 0),
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
    }
    if variants is not None:
        out["variants"] = variants
    return out


def _normalize_asset_kind(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("motif", "detail", "seed"):
        return val
    return "seed"


def _normalize_applicable_niches(raw: Any) -> List[str]:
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


def _normalize_material_elements(raw: Any) -> Dict[str, List[str]]:
    keys = ("characters", "settings", "props", "conflicts", "quotes")
    result: Dict[str, List[str]] = {k: [] for k in keys}
    if not isinstance(raw, dict):
        return result
    for k in keys:
        val = raw.get(k)
        if isinstance(val, list):
            result[k] = [str(x).strip() for x in val if str(x).strip()]
        elif isinstance(val, str) and val.strip():
            result[k] = [x.strip() for x in val.splitlines() if x.strip()]
    return result


def _material_granularity(material_type: str) -> str:
    mtype = (material_type or "").strip().lower()
    if mtype == "story_seed":
        return "story_seed"
    if mtype in ("full_story", "story_prototype"):
        return "full_story"
    return "snippet"


def _material_origin(source_info: str) -> str:
    src = (source_info or "").strip().lower()
    if "ai 灵感种子" in src or "ai 反向" in src:
        return "ai_seed"
    if any(k in src for k in ("外部语料", "ai 智能整理", "框架转存", "对标")):
        return "external"
    return "manual"


_ALLOWED_SHORT_TTL_DAYS = (7, 14, 30)


def _normalize_lifecycle_fields(
    lifecycle: Any,
    ttl_days: Any,
    expires_at: Any = "",
    *,
    recompute_expires: bool = False,
) -> Tuple[str, int, str]:
    """规整母题生命周期：evergreen（永久）或 short_term（7/14/30天自动过期删除）。"""
    lc = str(lifecycle or "").strip().lower()
    try:
        raw_ttl = int(ttl_days or 0)
    except Exception:
        raw_ttl = 0
    if lc == "short_term" or raw_ttl > 0:
        if raw_ttl <= 0:
            norm_ttl = 14
        else:
            norm_ttl = min(_ALLOWED_SHORT_TTL_DAYS, key=lambda d: (abs(d - raw_ttl), d))
        exp_str = str(expires_at or "").strip()
        if recompute_expires or not exp_str:
            exp_str = (datetime.now() + timedelta(days=norm_ttl)).strftime("%Y-%m-%d %H:%M:%S")
        return "short_term", norm_ttl, exp_str
    return "evergreen", 0, ""


def _compute_days_left(lifecycle: str, expires_at: str) -> Optional[int]:
    if lifecycle != "short_term" or not expires_at:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(expires_at[:19], fmt)
            secs = (dt - datetime.now()).total_seconds()
            return max(0, int(math.ceil(secs / 86400.0)))
        except Exception:
            continue
    return None


def cleanup_expired_motifs(conn) -> int:
    """自动清理已到期的短期母题（含挂载在该母题下的细节零件），不影响长青树与未到期母题。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """
        SELECT id FROM story_materials
        WHERE asset_kind = 'motif'
          AND lifecycle = 'short_term'
          AND COALESCE(expires_at, '') != ''
          AND expires_at <= ?
        """,
        (now_str,),
    ).fetchall()
    if not rows:
        return 0
    exp_ids = [int(r["id"]) for r in rows]
    ph = ",".join("?" for _ in exp_ids)
    conn.execute(
        f"DELETE FROM story_materials WHERE id IN ({ph}) OR motif_id IN ({ph})",
        exp_ids + exp_ids,
    )
    conn.commit()
    return len(exp_ids)


def _attach_material_source_links(conn, items: List[Dict[str, Any]]) -> None:
    """批量解析 story_materials.source_info 中的来源编号与 URL，挂上可点击跳转字段。"""
    if not items:
        return

    x_ids = set()
    note_ids = set()
    fw_ids = set()
    trend_ids = set()
    parsed_meta: List[Tuple[str, str, str, str, str]] = []

    for it in items:
        src = str(it.get("source_info") or "").strip()
        it["source_url"] = ""
        it["source_framework_id"] = 0
        it["source_link_label"] = ""

        m_url = re.search(r"https?://[^\s)\"'<>]+", src)
        emb_url = m_url.group(0).rstrip(".,;，。；") if m_url else ""
        m_x = re.search(r"#X-([A-Za-z0-9_-]+)", src)
        m_note = re.search(r"#NOTE-([A-Za-z0-9_-]+)", src)
        m_fw = re.search(r"#FW-(\d+)", src)
        m_trend = re.search(r"#TREND-(\d+)", src)

        x_id = m_x.group(1) if m_x else ""
        n_id = m_note.group(1) if m_note else ""
        f_id = m_fw.group(1) if m_fw else ""
        t_id = m_trend.group(1) if m_trend else ""

        if x_id:
            x_ids.add(x_id)
        if n_id:
            note_ids.add(n_id)
        if f_id:
            fw_ids.add(int(f_id))
        if t_id:
            trend_ids.add(int(t_id))
        parsed_meta.append((emb_url, x_id, n_id, f_id, t_id))

    x_url_map: Dict[str, str] = {}
    if x_ids:
        try:
            ph = ",".join("?" for _ in x_ids)
            for r in conn.execute(f"SELECT tweet_id, url FROM x_tweets WHERE tweet_id IN ({ph})", list(x_ids)).fetchall():
                if r["url"]:
                    x_url_map[str(r["tweet_id"])] = str(r["url"]).strip()
        except Exception:
            pass

    fw_info_map: Dict[int, Tuple[str, str]] = {}
    if fw_ids:
        try:
            ph = ",".join("?" for _ in fw_ids)
            for r in conn.execute(
                f"SELECT id, source_url, source_note_id FROM story_frameworks WHERE id IN ({ph})",
                list(fw_ids),
            ).fetchall():
                s_url = str(r["source_url"] or "").strip()
                s_nid = str(r["source_note_id"] or "").strip()
                fw_info_map[int(r["id"])] = (s_url, s_nid)
                if not s_url and s_nid:
                    note_ids.add(s_nid)
        except Exception:
            pass

    note_url_map: Dict[str, str] = {}
    if note_ids:
        try:
            ph = ",".join("?" for _ in note_ids)
            for r in conn.execute(
                f"SELECT id, original_video_url FROM blogger_notes WHERE id IN ({ph})",
                list(note_ids),
            ).fetchall():
                if r["original_video_url"]:
                    note_url_map[str(r["id"])] = str(r["original_video_url"]).strip()
        except Exception:
            pass

    trend_url_map: Dict[int, str] = {}
    if trend_ids:
        try:
            ph = ",".join("?" for _ in trend_ids)
            for r in conn.execute(f"SELECT id, url FROM trending_topics WHERE id IN ({ph})", list(trend_ids)).fetchall():
                if r["url"]:
                    trend_url_map[int(r["id"])] = str(r["url"]).strip()
        except Exception:
            pass

    for it, (emb_url, x_id, n_id, f_id, t_id) in zip(items, parsed_meta):
        resolved_url = ""
        label = ""

        if f_id:
            fw_int = int(f_id)
            it["source_framework_id"] = fw_int
            s_url, s_nid = fw_info_map.get(fw_int, ("", ""))
            if s_url:
                resolved_url = s_url
                label = "原视频 ↗"
            elif s_nid:
                resolved_url = note_url_map.get(s_nid) or (
                    f"https://www.douyin.com/video/{s_nid}" if s_nid.isdigit() else ""
                )
                if resolved_url:
                    label = "原视频 ↗"

        if not resolved_url and x_id:
            resolved_url = x_url_map.get(x_id) or emb_url or f"https://x.com/i/web/status/{x_id}"
            label = "原推文 ↗"
        elif not resolved_url and n_id:
            resolved_url = note_url_map.get(n_id) or emb_url or (
                f"https://www.douyin.com/video/{n_id}" if n_id.isdigit() else ""
            )
            if resolved_url:
                label = "原视频 ↗"
        elif not resolved_url and t_id:
            resolved_url = trend_url_map.get(int(t_id)) or emb_url
            if resolved_url:
                label = "原文章 ↗"

        if not resolved_url and emb_url:
            resolved_url = emb_url
            low = emb_url.lower()
            if "x.com/" in low or "twitter.com/" in low:
                label = "原推文 ↗"
            elif "douyin.com/" in low or "bilibili.com/" in low:
                label = "原视频 ↗"
            else:
                label = "原文 ↗"

        it["source_url"] = resolved_url
        it["source_link_label"] = label


def _serialize_material(row) -> Dict[str, Any]:
    d = dict(row)
    mtype = d.get("material_type") or "story_seed"
    src_info = d.get("source_info") or ""
    asset_kind = _normalize_asset_kind(d.get("asset_kind"))
    raw_lc = str(d.get("lifecycle") or "evergreen").strip().lower()
    raw_ttl = int(d.get("ttl_days") or 0)
    raw_exp = str(d.get("expires_at") or "").strip()
    if asset_kind == "motif" and (raw_lc == "short_term" or raw_ttl > 0):
        lc = "short_term"
        ttl = min(_ALLOWED_SHORT_TTL_DAYS, key=lambda x: (abs(x - (raw_ttl or 14)), x))
        exp = raw_exp
    else:
        lc = "evergreen"
        ttl = 0
        exp = ""
    motif_meta = _normalize_motif_meta(_safe_json_loads(d.get("motif_meta_json"), {}))
    return {
        "id": d["id"],
        "title": d["title"],
        "domain": (d.get("domain") or "story").strip() or "story",
        "drive_tag": (d.get("drive_tag") or "").strip(),
        "asset_kind": asset_kind,
        "motif_id": int(d.get("motif_id") or 0),
        "motif_title": "",
        "linked_details_count": 0,
        "core_theme": motif_meta.get("core_theme", ""),
        "applicable_niches": motif_meta.get("applicable_niches", []),
        "motif_meta": motif_meta,
        "lifecycle": lc,
        "ttl_days": ttl,
        "expires_at": exp,
        "days_left": _compute_days_left(lc, exp),
        "material_type": mtype,
        "granularity": _material_granularity(mtype),
        "origin": _material_origin(src_info),
        "tags": _safe_json_loads(d.get("tags_json"), []),
        "summary": d.get("summary") or "",
        "content": d.get("content") or "",
        "elements": _normalize_material_elements(_safe_json_loads(d.get("elements_json"), {})),
        "emotion_tone": d.get("emotion_tone") or "",
        "source_info": src_info,
        "usage_count": int(d.get("usage_count") or 0),
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
    }


def _serialize_fusion(row) -> Dict[str, Any]:
    d = dict(row)
    raw_roles = _safe_json_loads(d.get("material_roles_json"), {})
    roles = {str(k): str(v) for k, v in raw_roles.items()} if isinstance(raw_roles, dict) else {}
    return {
        "id": d["id"],
        "title": d["title"],
        "domain": (d.get("domain") or "story").strip() or "story",
        "framework_id": int(d.get("framework_id") or 0),
        "framework_title": d.get("framework_title") or "",
        "material_ids": _safe_json_loads(d.get("material_ids_json"), []),
        "material_roles": roles,
        "account_id": int(d.get("account_id") or 0),
        "pov_variant": d.get("pov_variant") or "",
        "output_format": d.get("output_format") or "comic_storyboard",
        "ai_engine": d.get("ai_engine") or "auto",
        "filled_slots": _safe_json_loads(d.get("filled_slots_json"), []),
        "outline_summary": d.get("outline_summary") or "",
        "script_content": d.get("script_content") or "",
        "status": d.get("status") or "outline",
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
    }


def ensure_story_studio_seeded() -> None:
    """确保故事工坊数据表已初始化，清理已过期短期母题，并为历史母本补全首条跨账号变体记录。"""
    init_db()
    conn = get_db_connection()
    try:
        cleanup_expired_motifs(conn)
        backfill_existing_framework_variants(conn)
    finally:
        conn.close()


def _set_job(job_id: str, **updates) -> None:
    with _JOBS_LOCK:
        job = _STUDIO_JOBS.setdefault(job_id, {"job_id": job_id, "created_at": datetime.now().isoformat()})
        job.update(updates)


def _get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOBS_LOCK:
        job = _STUDIO_JOBS.get(job_id)
        return dict(job) if job else None


# ----------------------------------------------------------
# Pydantic 请求体
# ----------------------------------------------------------

class DomainPluginBody(BaseModel):
    id: str = ""
    name: str
    description: str = ""
    sort_order: Optional[int] = None
    enabled: bool = True
    track: Optional[str] = None
    accent_color: Optional[str] = None
    drive_label: Optional[str] = None
    drive_tags: Any = None
    element_schema: Any = None
    motif_schema: Optional[Dict[str, Any]] = None
    role_labels: Optional[Dict[str, Any]] = None
    ai_guidelines: Optional[str] = None


class FrameworkSaveBody(BaseModel):
    title: str
    domain: str = "story"
    drive_tag: str = ""
    use_case_tags: List[str] = []
    core_engine: str = ""
    emotion_arc: str = ""
    hook_3s: Optional[Dict[str, Any]] = None
    ip_memes: Optional[Dict[str, Any]] = None
    slots: List[Dict[str, Any]] = []
    pov_variants: List[Dict[str, Any]] = []
    source_type: str = "manual"
    source_url: str = ""
    source_note_id: str = ""
    source_transcript: str = ""
    contact_sheets: List[Dict[str, Any]] = []
    forensic_data: Dict[str, Any] = {}


class ExtractNoteBody(BaseModel):
    note_id: str
    domain: str = "auto"
    drive_tag: str = ""
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True
    auto_split_materials: bool = True


class ExtractFrameworkBody(BaseModel):
    raw_text: str = ""
    douyin_url: str = ""
    images_b64: List[str] = []
    domain: str = "auto"
    drive_tag: str = ""
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True
    auto_split_materials: bool = True


class MaterialSaveBody(BaseModel):
    title: str
    domain: str = "story"
    drive_tag: str = ""
    asset_kind: str = "seed"
    motif_id: int = 0
    motif_meta: Dict[str, Any] = {}
    lifecycle: str = "evergreen"
    ttl_days: int = 0
    expires_at: str = ""
    material_type: str = "full_story"
    tags: List[str] = []
    summary: str = ""
    content: str = ""
    elements: Dict[str, List[str]] = {}
    emotion_tone: str = ""
    source_info: str = ""


class MaterialAiOrganizeBody(BaseModel):
    raw_text: str
    domain: str = "story"
    drive_tag: str = ""
    mode: str = "split_motif_details"
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True


class SeedBrainstormBody(BaseModel):
    framework_id: int = 0
    account_id: int = 0
    domain: str = "story"
    drive_tag: str = ""
    asset_kind: str = "seed"
    use_hotspots: bool = False
    direction: str = ""
    count: int = 5
    engine: str = "auto"
    model: str = ""


class MaterialExtractElementsBody(BaseModel):
    engine: str = "auto"
    model: str = ""


class MaterialFromNoteBody(BaseModel):
    note_id: str
    domain: str = "story"
    mode: str = "seed"
    ai_extract: bool = True
    engine: str = "auto"
    model: str = ""


class FusionOutlineBody(BaseModel):
    framework_id: int = 0
    domain: str = ""
    material_ids: List[int] = []
    material_roles: Dict[str, str] = {}
    custom_idea: str = ""
    pov_variant: str = ""
    account_id: int = 0
    output_format: str = "comic_storyboard"
    engine: str = "auto"
    model: str = ""


class FusionScriptBody(BaseModel):
    output_format: str = "comic_storyboard"
    extra_instruction: str = ""
    engine: str = "auto"
    model: str = ""


class FusionUpdateBody(BaseModel):
    title: Optional[str] = None
    outline_summary: Optional[str] = None
    filled_slots: Optional[List[Dict[str, Any]]] = None
    script_content: Optional[str] = None
    output_format: Optional[str] = None


class ScanMastersBody(BaseModel):
    domain: str = "story"
    days: int = 30
    min_viral_multiple: float = 1.2
    limit: int = 20
    engine: str = "auto"
    model: str = ""


class VariantResolveBody(BaseModel):
    action: str


class MergeFrameworksBody(BaseModel):
    source_fw_id: int
    target_fw_id: int


# ----------------------------------------------------------
# 概览 & 任务状态
# ----------------------------------------------------------

def _resolve_model_display(engine: str, model_override: str, cfg: dict) -> str:
    if model_override and model_override.strip():
        return model_override.strip()
    if engine == "agy":
        return str(cfg.get("google_model") or "")
    if engine == "codex":
        return str(cfg.get("openai_model") or "gpt-4o")
    return str(cfg.get("openai_model_name") or "gpt-4o")


@router.get("/api/story-studio/engines")
def get_story_studio_engines(refresh: bool = Query(False)):
    """返回当前可用的本地 CLI (agy / codex) 与 OpenAI API 引擎及可选模型列表"""
    cfg = _load_cfg()
    data = list_available_engines(cfg, force_refresh=refresh)
    return {"status": "success", "data": data}


class MotifRulesUpdateBody(BaseModel):
    evergreen_criteria: Optional[List[str]] = None
    auto_detail_only_x_domains: Optional[List[str]] = None
    auto_x_motif_min_bookmarks: Optional[int] = None
    auto_x_motif_min_likes: Optional[int] = None
    auto_bench_motif_min_viral: Optional[float] = None
    auto_bench_motif_min_likes: Optional[int] = None
    universal_niche_stopwords: Optional[List[str]] = None


@router.get("/api/story-studio/motif-rules")
def get_story_studio_motif_rules():
    """读取当前生效的「长青母题判定标准与自动门槛」配置及默认值。"""
    return {"status": "success", "data": get_motif_rules(), "defaults": DEFAULT_MOTIF_RULES}


@router.put("/api/story-studio/motif-rules")
def update_story_studio_motif_rules(body: MotifRulesUpdateBody):
    """更新「长青母题判定标准与自动门槛」配置（原子写入 data/config.json，即时生效）。"""
    payload = body.model_dump(exclude_none=True)
    saved = save_motif_rules(payload)
    return {"status": "success", "data": saved}


@router.post("/api/story-studio/motif-rules/reset")
def reset_story_studio_motif_rules():
    """恢复「长青母题判定标准与自动门槛」为系统默认值。"""
    return {"status": "success", "data": reset_motif_rules()}


@router.get("/api/story-studio/domains")
def get_story_studio_domains(include_disabled: bool = Query(False)):
    """获取插拔式领域分类与 Schema 注册列表"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        items = list_domains(conn, include_disabled=include_disabled)
        return {"status": "success", "data": items}
    finally:
        conn.close()


@router.post("/api/story-studio/domains")
def create_story_studio_domain(body: DomainPluginBody):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        try:
            from web.backend.services.recommender import sync_domain_enabled_to_rec_config
        except ImportError:
            from services.recommender import sync_domain_enabled_to_rec_config

        saved = upsert_domain(conn, body.model_dump(exclude_none=True), create_only=True)
        sync_domain_enabled_to_rec_config(conn, saved["id"], saved["enabled"], track=saved.get("track", "talk"))
        return {"status": "success", "data": saved}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.put("/api/story-studio/domains/{domain_id}")
def update_story_studio_domain(domain_id: str, body: DomainPluginBody):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        try:
            from web.backend.services.recommender import sync_domain_enabled_to_rec_config
        except ImportError:
            from services.recommender import sync_domain_enabled_to_rec_config

        payload = body.model_dump(exclude_none=True)
        payload["id"] = domain_id
        saved = upsert_domain(conn, payload, create_only=False)
        sync_domain_enabled_to_rec_config(conn, saved["id"], saved["enabled"], track=saved.get("track", "talk"))
        return {"status": "success", "data": saved}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.delete("/api/story-studio/domains/{domain_id}")
def delete_story_studio_domain(domain_id: str, migrate_to: str = Query("")):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        try:
            from web.backend.services.recommender import remove_domain_from_rec_config
        except ImportError:
            from services.recommender import remove_domain_from_rec_config

        stats = delete_custom_domain(conn, domain_id, migrate_to=migrate_to)
        remove_domain_from_rec_config(conn, domain_id)
        return {"status": "success", "data": stats}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.post("/api/story-studio/domains/reset-builtins")
def reset_story_studio_builtin_domains():
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        items = reset_builtin_domains(conn)
        return {"status": "success", "data": items}
    finally:
        conn.close()


@router.get("/api/story-studio/summary")
def get_story_studio_summary():
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        fw_count = conn.execute("SELECT COUNT(*) FROM story_frameworks").fetchone()[0]
        mat_count = conn.execute("SELECT COUNT(*) FROM story_materials").fetchone()[0]
        fus_count = conn.execute("SELECT COUNT(*) FROM story_fusions").fetchone()[0]

        tag_rows = conn.execute("SELECT use_case_tags_json, domain FROM story_frameworks").fetchall()
        tag_counts: Dict[str, int] = {}
        fw_domain_counts: Dict[str, int] = {}
        for r in tag_rows:
            dom = (r["domain"] or "story").strip() or "story"
            fw_domain_counts[dom] = fw_domain_counts.get(dom, 0) + 1
            for t in _safe_json_loads(r["use_case_tags_json"], []):
                tag_counts[t] = tag_counts.get(t, 0) + 1

        mat_rows = conn.execute("SELECT domain, asset_kind FROM story_materials").fetchall()
        domain_counts: Dict[str, int] = {}
        asset_kind_counts: Dict[str, int] = {"motif": 0, "detail": 0, "seed": 0}
        for r in mat_rows:
            dom = (r["domain"] or "story").strip() or "story"
            kind = _normalize_asset_kind(r["asset_kind"])
            domain_counts[dom] = domain_counts.get(dom, 0) + 1
            asset_kind_counts[kind] = asset_kind_counts.get(kind, 0) + 1

        domains = list_domains(conn, include_disabled=False)

        return {
            "status": "success",
            "data": {
                "frameworks_count": fw_count,
                "materials_count": mat_count,
                "fusions_count": fus_count,
                "use_case_presets": USE_CASE_PRESETS,
                "tag_counts": tag_counts,
                "domain_counts": domain_counts,
                "asset_kind_counts": asset_kind_counts,
                "fw_domain_counts": fw_domain_counts,
                "domains": domains,
            },
        }
    finally:
        conn.close()


@router.get("/api/story-studio/jobs/{job_id}")
def get_studio_job_status(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return {"status": "success", "data": job}


# ----------------------------------------------------------
# 爆款框架库 CRUD & 多模态 AI 拆解
# ----------------------------------------------------------

@router.get("/api/story-studio/frameworks")
def list_frameworks(
    domain: Optional[str] = Query(None),
    drive_tag: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    source_note_id: Optional[str] = Query(None),
    include_forensic: bool = Query(True),
    sort: str = Query("updated", description="updated | win_rate | accounts | usage"),
    min_accounts: int = Query(0, ge=0),
    only_pending: bool = Query(False),
    q: Optional[str] = Query(None),
):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        stats_map = compute_framework_stats_map(conn)
        rows = conn.execute("SELECT * FROM story_frameworks ORDER BY updated_at DESC, id DESC").fetchall()
        items = [
            _serialize_framework(
                r,
                include_forensic=include_forensic,
                stats=stats_map.get(int(r["id"]), empty_framework_stats()),
            )
            for r in rows
        ]
        if domain and domain != "all":
            items = [it for it in items if it["domain"] == domain]
        if drive_tag and drive_tag != "all":
            items = [it for it in items if it["drive_tag"] == drive_tag]
        if tag and tag != "all":
            items = [it for it in items if tag in it["use_case_tags"]]
        if source_note_id and source_note_id.strip():
            nid_q = source_note_id.strip()
            items = [
                it
                for it in items
                if str(it.get("source_note_id") or "").strip() == nid_q
                or conn.execute(
                    "SELECT 1 FROM framework_variants WHERE framework_id = ? AND note_id = ? LIMIT 1",
                    (int(it["id"]), nid_q),
                ).fetchone()
            ]
        if min_accounts > 0:
            items = [it for it in items if int((it.get("stats") or {}).get("account_count") or 0) >= min_accounts]
        if only_pending:
            items = [it for it in items if int((it.get("stats") or {}).get("pending_count") or 0) > 0]
        if q and q.strip():
            kw = q.strip().lower()
            items = [
                it
                for it in items
                if kw in it["title"].lower()
                or kw in it["core_engine"].lower()
                or kw in it["emotion_arc"].lower()
                or kw in it["drive_tag"].lower()
                or kw in str((it.get("hook_3s") or {}).get("hook_type") or "").lower()
                or kw in str((it.get("hook_3s") or {}).get("conflict_or_curiosity") or "").lower()
                or kw in str((it.get("hook_3s") or {}).get("opening_line") or "").lower()
                or any(kw in str(ip).lower() for ip in (it.get("ip_memes") or {}).get("ips") or [])
                or any(kw in str(mm).lower() for mm in (it.get("ip_memes") or {}).get("memes") or [])
                or kw in str((it.get("ip_memes") or {}).get("adaptation_way") or "").lower()
                or any(kw in t.lower() for t in it["use_case_tags"])
                or any(
                    kw in (s.get("slot_name", "") + s.get("abstract_structure", "") + s.get("original_example", "")).lower()
                    for s in it["slots"]
                )
            ]

        sort_key = (sort or "updated").strip().lower()
        if sort_key == "win_rate":
            items.sort(
                key=lambda x: (
                    -(float((x.get("stats") or {}).get("win_score") or 0.0)),
                    -(int((x.get("stats") or {}).get("account_count") or 0)),
                    -(float((x.get("stats") or {}).get("win_rate") or 0.0)),
                    -int(x["id"]),
                )
            )
        elif sort_key == "accounts":
            items.sort(
                key=lambda x: (
                    -(int((x.get("stats") or {}).get("account_count") or 0)),
                    -(float((x.get("stats") or {}).get("win_rate") or 0.0)),
                    -(float((x.get("stats") or {}).get("avg_viral_multiple") or 0.0)),
                    -int(x["id"]),
                )
            )
        elif sort_key == "usage":
            items.sort(key=lambda x: (-int(x.get("usage_count") or 0), -int(x["id"])))
        return items
    finally:
        conn.close()


@router.get("/api/story-studio/frameworks/{fw_id}")
def get_framework_detail(fw_id: int):
    """获取单条爆款框架的完整拉片报告、结构化元素与跨账号变体对照列表。"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="框架不存在")
        stats_map = compute_framework_stats_map(conn)
        variants = list_framework_variants(conn, fw_id)
        return {
            "status": "success",
            "data": _serialize_framework(
                row,
                include_forensic=True,
                stats=stats_map.get(fw_id, empty_framework_stats()),
                variants=variants,
            ),
        }
    finally:
        conn.close()


@router.get("/api/story-studio/frameworks/{fw_id}/variants")
def get_framework_variants(fw_id: int):
    """获取指定脚本母本下的全部跨账号实拍变体与二创改法对照。"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        if not conn.execute("SELECT id FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone():
            raise HTTPException(status_code=404, detail="框架不存在")
        stats_map = compute_framework_stats_map(conn)
        variants = list_framework_variants(conn, fw_id)
        return {
            "status": "success",
            "data": {
                "framework_id": fw_id,
                "stats": stats_map.get(fw_id, empty_framework_stats()),
                "variants": variants,
            },
        }
    finally:
        conn.close()


@router.post("/api/story-studio/frameworks/scan-notes")
def start_scan_notes_to_masters(body: ScanMastersBody):
    """异步批量扫描未归档对标作品（纯文本），自动抽取节拍并归并/新建母本，记录 task_runs。"""
    ensure_story_studio_seeded()
    cfg = _load_cfg()
    resolved_engine = resolve_engine(body.engine, cfg)
    model_disp = _resolve_model_display(resolved_engine, body.model, cfg)
    job_id = f"scan_{uuid.uuid4().hex[:10]}"
    _set_job(job_id, type="scan_masters", status="running", step="正在准备扫描未归档对标作品...", progress=5)

    def _worker():
        t0 = time.time()
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        log_path, log = _make_task_logger(run_id)
        create_task_run(
            task_id=run_id,
            category="ai_gen",
            task_type="story_scan_masters",
            task_label="批量扫描对标归档脚本母本",
            target_name=f"赛道={body.domain} · 近{body.days}天 · 上限{body.limit}条",
            engine=resolved_engine,
            model_name=model_disp,
            status="running",
            input_data=body.model_dump(),
            log_path=log_path,
        )
        conn = get_db_connection()
        try:
            res = scan_benchmark_notes_to_masters(
                conn,
                domain=body.domain,
                days=body.days,
                min_viral_multiple=body.min_viral_multiple,
                limit=body.limit,
                engine=resolved_engine,
                model=body.model,
                cfg=cfg,
                insert_framework_fn=_insert_framework_row,
                progress_cb=lambda step, pct: _set_job(job_id, step=step, progress=pct),
                log_cb=log,
            )
            _set_job(job_id, status="success", step="批量扫描归档完成", progress=100, result=res)
            finish_task_run(
                run_id,
                status="success",
                summary=f"扫描 {res.get('scanned', 0)} 条：新建母本 {res.get('created_masters', 0)} / 归并 {res.get('merged_confirmed', 0)} / 待核 {res.get('attached_pending', 0)}",
                output_data={"nav_tab": "story-studio", **res},
                log_path=log_path,
                started_ts=t0,
            )
        except Exception as e:
            _set_job(job_id, status="failed", step=f"扫描失败: {e}", error=str(e))
            finish_task_run(
                run_id,
                status="failed",
                summary="批量扫描脚本母本失败",
                error_msg=str(e),
                log_path=log_path,
                started_ts=t0,
            )
        finally:
            conn.close()

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "engine": resolved_engine}


@router.patch("/api/story-studio/framework-variants/{variant_id}")
def patch_framework_variant(variant_id: int, body: VariantResolveBody):
    """人工核对单条疑似变体：confirm 确认同本 / split_new 拆出独立母本 / remove 移出。"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        res = resolve_variant_action(conn, variant_id, body.action, _insert_framework_row)
        return {"status": "success", "data": res}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.post("/api/story-studio/frameworks/merge")
def merge_story_frameworks(body: MergeFrameworksBody):
    """手动合并两个脚本母本（把源母本变体迁移去重至目标母本，并补齐缺失拉片报告）。"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        res = merge_frameworks(conn, body.source_fw_id, body.target_fw_id)
        return {"status": "success", "data": res}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


def _insert_framework_row(conn, body: Dict[str, Any]) -> int:
    tags = _normalize_tags(body.get("use_case_tags"))
    forensic_obj = body.get("forensic_data") if isinstance(body.get("forensic_data"), dict) else {}
    slots_val = body.get("slots") if isinstance(body.get("slots"), list) else []
    hook_3s_obj = _normalize_hook_3s(body.get("hook_3s"), forensic_data=forensic_obj, slots=slots_val)
    ip_memes_obj = _normalize_ip_memes(body.get("ip_memes"))
    domain = (str(body.get("domain") or "story").strip().lower() or "story")
    if domain == "auto":
        domain = "story"
    drive_tag = str(body.get("drive_tag") or "").strip()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO story_frameworks (
            title, domain, drive_tag, use_case_tags_json, core_engine, emotion_arc,
            hook_3s_json, ip_memes_json,
            slots_json, pov_variants_json, source_type, source_url,
            source_note_id, source_transcript, contact_sheets_json, forensic_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(body.get("title") or "未命名框架").strip(),
            domain,
            drive_tag,
            json.dumps(tags, ensure_ascii=False),
            str(body.get("core_engine") or "").strip(),
            str(body.get("emotion_arc") or "").strip(),
            json.dumps(hook_3s_obj, ensure_ascii=False),
            json.dumps(ip_memes_obj, ensure_ascii=False),
            json.dumps(slots_val, ensure_ascii=False),
            json.dumps(body.get("pov_variants") or [], ensure_ascii=False),
            str(body.get("source_type") or "manual").strip(),
            str(body.get("source_url") or "").strip(),
            str(body.get("source_note_id") or "").strip(),
            str(body.get("source_transcript") or "").strip(),
            json.dumps(body.get("contact_sheets") or [], ensure_ascii=False),
            json.dumps(forensic_obj, ensure_ascii=False),
        ),
    )
    conn.commit()
    return cursor.lastrowid


@router.post("/api/story-studio/frameworks")
def create_framework(body: FrameworkSaveBody):
    conn = get_db_connection()
    try:
        fw_id = _insert_framework_row(conn, body.model_dump())
        row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
        return {"status": "success", "data": _serialize_framework(row)}
    finally:
        conn.close()


@router.put("/api/story-studio/frameworks/{fw_id}")
def update_framework(fw_id: int, body: FrameworkSaveBody):
    conn = get_db_connection()
    try:
        existing_row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
        if not existing_row:
            raise HTTPException(status_code=404, detail="框架不存在")
        tags = _normalize_tags(body.use_case_tags)
        domain = (body.domain or "story").strip().lower() or "story"
        if domain == "auto":
            domain = "story"
        if body.hook_3s is not None:
            hook_3s_obj = _normalize_hook_3s(body.hook_3s, slots=body.slots)
        else:
            hook_3s_obj = _safe_json_loads(existing_row["hook_3s_json"], {})
        if body.ip_memes is not None:
            ip_memes_obj = _normalize_ip_memes(body.ip_memes)
        else:
            ip_memes_obj = _safe_json_loads(existing_row["ip_memes_json"], {})
        conn.execute(
            """
            UPDATE story_frameworks
            SET title = ?, domain = ?, drive_tag = ?, use_case_tags_json = ?, core_engine = ?, emotion_arc = ?,
                hook_3s_json = ?, ip_memes_json = ?,
                slots_json = ?, pov_variants_json = ?, source_transcript = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                body.title.strip(),
                domain,
                (body.drive_tag or "").strip(),
                json.dumps(tags, ensure_ascii=False),
                body.core_engine.strip(),
                body.emotion_arc.strip(),
                json.dumps(hook_3s_obj, ensure_ascii=False),
                json.dumps(ip_memes_obj, ensure_ascii=False),
                json.dumps(body.slots, ensure_ascii=False),
                json.dumps(body.pov_variants, ensure_ascii=False),
                body.source_transcript.strip(),
                fw_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
        return {"status": "success", "data": _serialize_framework(row)}
    finally:
        conn.close()


@router.delete("/api/story-studio/frameworks/{fw_id}")
def delete_framework(fw_id: int):
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM framework_variants WHERE framework_id = ?", (fw_id,))
        cur = conn.execute("DELETE FROM story_frameworks WHERE id = ?", (fw_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="框架不存在")
        return {"status": "success"}
    finally:
        conn.close()


def _parse_pub_dt(raw: str) -> Optional[datetime]:
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt)
        except Exception:
            continue
    return None


@router.get("/api/story-studio/benchmark-works")
def list_benchmark_works_for_studio(
    blogger_id: int = Query(0),
    days: int = Query(30),
    min_likes: int = Query(0),
    duration_range: str = Query("all"),
    sort: str = Query("likes"),
    q: str = Query(""),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
):
    """按对标账号、天数、最低点赞与视频时长筛选对标作品（支持 offset/limit 懒加载分页）"""
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        bloggers = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, platform, total_notes, avg_likes FROM bloggers ORDER BY total_likes DESC, id ASC"
            ).fetchall()
        ]

        fw_rows = conn.execute(
            "SELECT id, source_note_id FROM story_frameworks WHERE COALESCE(source_note_id, '') != '' ORDER BY id DESC"
        ).fetchall()
        extracted_map: Dict[str, int] = {}
        for fr in fw_rows:
            nid = str(fr["source_note_id"] or "").strip()
            if nid and nid not in extracted_map:
                extracted_map[nid] = int(fr["id"])
        fv_rows = conn.execute(
            """
            SELECT v.framework_id, v.note_id
            FROM framework_variants v
            INNER JOIN story_frameworks f ON f.id = v.framework_id
            WHERE COALESCE(v.note_id, '') != ''
            ORDER BY v.id DESC
            """
        ).fetchall()
        for fv in fv_rows:
            nid = str(fv["note_id"] or "").strip()
            if nid and nid not in extracted_map:
                extracted_map[nid] = int(fv["framework_id"])

        where_clauses = ["1=1"]
        params: List[Any] = []
        if blogger_id and blogger_id > 0:
            where_clauses.append("n.blogger_id = ?")
            params.append(blogger_id)
        if min_likes and min_likes > 0:
            where_clauses.append("COALESCE(n.likes, 0) >= ?")
            params.append(min_likes)
        if duration_range == "short":
            where_clauses.append("COALESCE(n.duration_sec, 0) > 0 AND COALESCE(n.duration_sec, 0) < 30")
        elif duration_range == "mid":
            where_clauses.append("COALESCE(n.duration_sec, 0) BETWEEN 30 AND 180")
        elif duration_range == "long":
            where_clauses.append("COALESCE(n.duration_sec, 0) > 180")
        if q and q.strip():
            kw = f"%{q.strip()}%"
            where_clauses.append("(n.title LIKE ? OR n.desc LIKE ? OR b.name LIKE ? OR COALESCE(n.inbox_author_name, '') LIKE ?)")
            params.extend([kw, kw, kw, kw])

        order_map = {
            "likes": "COALESCE(n.likes, 0) DESC, n.published_at DESC",
            "latest": "n.published_at DESC, COALESCE(n.likes, 0) DESC",
            "collects": "COALESCE(n.collects, 0) DESC, COALESCE(n.likes, 0) DESC",
            "comments": "COALESCE(n.comments, 0) DESC, COALESCE(n.likes, 0) DESC",
        }
        order_sql = order_map.get(sort, order_map["likes"])

        sql = f"""
            SELECT n.id, n.blogger_id, n.title, n.desc, n.type,
                   COALESCE(n.likes, 0) AS likes,
                   COALESCE(n.collects, 0) AS collects,
                   COALESCE(n.comments, 0) AS comments,
                   COALESCE(n.shares, 0) AS shares,
                   COALESCE(n.duration_sec, 0) AS duration_sec,
                   n.published_at,
                   COALESCE(n.inbox_author_name, '') AS inbox_author_name,
                   b.name AS blogger_name,
                   COALESCE(b.platform, 'douyin') AS platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY {order_sql}
        """
        rows = conn.execute(sql, params).fetchall()

        cutoff = datetime.now() - timedelta(days=days) if days and days > 0 else None
        matched_rows: List[tuple] = []
        for r in rows:
            pub_str = str(r["published_at"] or "").strip()
            if cutoff is not None:
                dt = _parse_pub_dt(pub_str)
                if dt is None or dt < cutoff:
                    continue
            matched_rows.append((r, pub_str))

        total = len(matched_rows)
        page_rows = matched_rows[offset : offset + limit]
        works: List[Dict[str, Any]] = []
        for r, pub_str in page_rows:
            desc_str = str(r["desc"] or "").strip()
            has_tx = bool(
                desc_str
                and not desc_str.startswith("http://")
                and not desc_str.startswith("https://")
                and not desc_str.startswith("[转录失败")
            )
            nid = str(r["id"])
            works.append(
                {
                    "id": nid,
                    "blogger_id": int(r["blogger_id"]),
                    "blogger_name": _format_display_blogger_name(r["blogger_name"], r["platform"], r["inbox_author_name"]),
                    "platform": r["platform"],
                    "title": r["title"] or "无标题作品",
                    "type": r["type"] or "video",
                    "likes": int(r["likes"] or 0),
                    "collects": int(r["collects"] or 0),
                    "comments": int(r["comments"] or 0),
                    "shares": int(r["shares"] or 0),
                    "duration_sec": int(r["duration_sec"] or 0),
                    "published_at": pub_str,
                    "has_transcript": has_tx,
                    "transcript_preview": desc_str[:120] if has_tx else "",
                    "extracted_framework_id": extracted_map.get(nid, 0),
                }
            )

        return {
            "status": "success",
            "bloggers": bloggers,
            "works": works,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(works)) < total,
        }
    finally:
        conn.close()


def _upsert_auto_material_from_extract(
    conn,
    auto_mat: Optional[Dict[str, Any]],
    source_info: str,
    dedup_marker: str = "",
) -> Optional[Dict[str, Any]]:
    """拉片拆解时同步落库/更新一卡双层故事素材（同一作品重复拉片不重复堆积）"""
    if not isinstance(auto_mat, dict):
        return None
    title = str(auto_mat.get("title") or "").strip()
    content = str(auto_mat.get("content") or "").strip()
    if not title or not content:
        return None

    tags = _normalize_tags(auto_mat.get("tags"))
    elems = _normalize_material_elements(auto_mat.get("elements"))
    mtype = str(auto_mat.get("material_type") or "full_story").strip()
    summary = str(auto_mat.get("summary") or "").strip()
    tone = str(auto_mat.get("emotion_tone") or "").strip()

    existing = None
    if dedup_marker:
        existing = conn.execute(
            "SELECT id FROM story_materials WHERE source_info LIKE ? ORDER BY id DESC LIMIT 1",
            (f"%{dedup_marker}%",),
        ).fetchone()

    if existing:
        mat_id = int(existing["id"])
        conn.execute(
            """
            UPDATE story_materials
            SET title = ?, material_type = ?, tags_json = ?, summary = ?,
                content = ?, elements_json = ?, emotion_tone = ?, source_info = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                title,
                mtype,
                json.dumps(tags, ensure_ascii=False),
                summary,
                content,
                json.dumps(elems, ensure_ascii=False),
                tone,
                source_info,
                mat_id,
            ),
        )
        conn.commit()
    else:
        mat_id = _insert_material_row(
            conn,
            {
                "title": title,
                "material_type": mtype,
                "tags": tags,
                "summary": summary,
                "content": content,
                "elements": elems,
                "emotion_tone": tone,
                "source_info": source_info,
            },
        )

    row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
    return _serialize_material(row) if row else None


def _make_task_logger(run_id: str):
    """创建与 task_runs 绑定的物理日志文件并返回一个线程安全的写入回调"""
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"story_studio_{run_id}.log")
    write_lock = threading.Lock()

    def _log(msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}\n"
        with write_lock:
            try:
                with open(log_path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(line)
                    f.flush()
            except Exception:
                pass

    return log_path, _log


def _build_forensic_rich_text(extracted: Dict[str, Any], fallback_text: str = "") -> str:
    """将拉片产出的故事还原、逐秒画面细节、道具图谱与台词整合成高密度文本，用于拆出带画面细节的母题与零件。"""
    forensic = extracted.get("forensic_data") if isinstance(extracted.get("forensic_data"), dict) else {}
    parts: List[str] = []
    if extracted.get("title"):
        parts.append(f"【作品标题/骨架】{extracted['title']}")
    story_restore = str(forensic.get("故事还原") or "").strip()
    if story_restore:
        parts.append(f"【完整故事还原（含无声画面情节）】\n{story_restore}")
    cleaned_tx = str(extracted.get("cleaned_transcript") or fallback_text or "").strip()
    if cleaned_tx:
        parts.append(f"【清理后口播/台词】\n{cleaned_tx[:1800]}")

    timeline = forensic.get("时间线") if isinstance(forensic.get("时间线"), list) else []
    shot_lines: List[str] = []
    for item in timeline[:24]:
        shot = item.get("分镜") if isinstance(item, dict) and isinstance(item.get("分镜"), dict) else item
        if not isinstance(shot, dict):
            continue
        t_str = str(shot.get("时间") or shot.get("时间段") or "").strip()
        scene = str(shot.get("场景") or "").strip()
        visual = str(shot.get("画面描述") or shot.get("画面内容") or shot.get("画面") or "").strip()
        dlgs = []
        for d in shot.get("对话内容") or []:
            if isinstance(d, dict) and d.get("台词"):
                dlgs.append(f"{d.get('角色', '')}:{d.get('台词')}")
        line_bits = [b for b in [t_str, scene, visual, " / ".join(dlgs)] if b]
        if line_bits:
            shot_lines.append("- " + " | ".join(line_bits))
    if shot_lines:
        parts.append("【逐秒画面与动作细节】\n" + "\n".join(shot_lines))

    graph = forensic.get("关系图谱") if isinstance(forensic.get("关系图谱"), dict) else {}
    node_lines: List[str] = []
    for node in (graph.get("节点") or [])[:16]:
        if not isinstance(node, dict) or not node.get("label"):
            continue
        attrs = node.get("attributes") if isinstance(node.get("attributes"), dict) else {}
        attr_str = "，".join(f"{k}:{v}" for k, v in list(attrs.items())[:3] if v)
        node_lines.append(f"- [{node.get('type', '元素')}] {node['label']}" + (f"（{attr_str}）" if attr_str else ""))
    if node_lines:
        parts.append("【关键角色与道具细节】\n" + "\n".join(node_lines))

    return "\n\n".join(parts)[:6500]


def _char_bigrams(text: str) -> set:
    clean = re.sub(r"[\s\W_]+", "", str(text or "").lower())
    if len(clean) < 2:
        return set(clean)
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _find_matching_motif_row(conn, domain: str, title: str, motif_meta: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """按标题与引擎相似度检索已有的同类母题（含近义重叠与包含兜底），避免自动化/连拆时建出双胞胎母题。"""
    rows = conn.execute(
        "SELECT * FROM story_materials WHERE asset_kind = 'motif' AND domain = ? ORDER BY updated_at DESC, id DESC LIMIT 120",
        (domain or "story",),
    ).fetchall()
    if not rows:
        return None
    norm_title = re.sub(r"[\s\W_]+", "", str(title or "").lower())
    target_str = f"{title} {(motif_meta or {}).get('engine', '')}".strip()
    target_bg = _char_bigrams(target_str)
    title_bg = _char_bigrams(title)
    if len(target_bg) < 2 and len(title_bg) < 2:
        return None
    best_row = None
    best_score = 0.0
    for r in rows:
        m = _serialize_material(r)
        cand_norm = re.sub(r"[\s\W_]+", "", str(m["title"] or "").lower())
        cand_str = f"{m['title']} {m.get('summary') or ''} {(m.get('motif_meta') or {}).get('engine', '')}".strip()
        cand_bg = _char_bigrams(cand_str)
        cand_title_bg = _char_bigrams(m["title"])
        if not cand_bg:
            continue
        inter = len(target_bg & cand_bg)
        union = len(target_bg | cand_bg)
        jaccard = inter / max(1, union)
        title_cov = 0.0
        if title_bg and cand_title_bg:
            title_cov = len(title_bg & cand_title_bg) / max(1, min(len(title_bg), len(cand_title_bg)))
        # 短标题高重合（例如“榜单第一名可能是刷出来的假货” vs “榜单第一和安全绿灯都可能被刷出来”）
        title_inter = len(title_bg & cand_title_bg) if (title_bg and cand_title_bg) else 0
        if min(len(norm_title), len(cand_norm)) >= 6 and title_cov >= 0.70:
            score = max(jaccard, 0.72)
        elif title_inter >= 5 and title_cov >= 0.42:
            score = max(jaccard, 0.46)
        else:
            score = jaccard
        if score > best_score:
            best_score = score
            best_row = m
    return best_row if best_score >= 0.40 else None


def list_existing_motifs_brief(conn, limit: int = 60) -> List[Dict[str, Any]]:
    """读取库内已有母题简要清单（先清理过期短期母题），供 AI 语义比对是否直接挂载到已有母题。"""
    cleanup_expired_motifs(conn)
    rows = conn.execute(
        """
        SELECT id, domain, title, summary, lifecycle, ttl_days
        FROM story_materials
        WHERE asset_kind = 'motif'
        ORDER BY updated_at DESC, id DESC
        LIMIT ?
        """,
        (max(10, int(limit or 60)),),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "domain": str(r["domain"] or "story"),
            "title": str(r["title"] or ""),
            "summary": str(r["summary"] or ""),
            "lifecycle": str(r["lifecycle"] or "evergreen"),
            "ttl_days": int(r["ttl_days"] or 0),
        }
        for r in rows
    ]


def save_split_motif_and_details(
    conn,
    organized: Dict[str, Any],
    source_prefix: str = "外部语料",
    reuse_existing_motif: bool = True,
) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    按四档守门决策将 split_motif_details 产出写入 SQLite：
    - skip：不写入任何记录
    - detail_only：只存独立细节（motif_id=0），不硬凑新建母题
    - attach_existing：挂载到 AI 选中的 existing_motif_id（或兜底字面匹配）
    - new_motif：新建母题并挂载细节
    """
    decision = str(organized.get("decision") or "").strip().lower()
    if decision == "skip":
        return None, []

    motif_payload = organized.get("motif") if isinstance(organized.get("motif"), dict) else None
    if not decision:
        decision = "new_motif" if motif_payload else ("detail_only" if organized.get("details") else "skip")
    if decision == "skip":
        return None, []

    saved_motif: Optional[Dict[str, Any]] = None
    if decision == "attach_existing":
        target_id = int(organized.get("existing_motif_id") or 0)
        if target_id > 0:
            m_row = conn.execute(
                "SELECT * FROM story_materials WHERE id = ? AND asset_kind = 'motif'",
                (target_id,),
            ).fetchone()
            if m_row:
                saved_motif = _serialize_material(m_row)
    elif decision == "new_motif" and motif_payload:
        dom = str(motif_payload.get("domain") or "story").strip().lower() or "story"
        if reuse_existing_motif:
            matched = _find_matching_motif_row(
                conn,
                dom,
                str(motif_payload.get("title") or ""),
                motif_payload.get("motif_meta") if isinstance(motif_payload.get("motif_meta"), dict) else {},
            )
            if matched:
                saved_motif = matched

        if not saved_motif:
            motif_id = _insert_material_row(
                conn,
                {
                    **motif_payload,
                    "asset_kind": "motif",
                    "source_info": f"{source_prefix}·母题拆解",
                },
            )
            m_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (motif_id,)).fetchone()
            saved_motif = _serialize_material(m_row) if m_row else None

    motif_id_val = int(saved_motif["id"]) if saved_motif else 0
    saved_details: List[Dict[str, Any]] = []
    for det in organized.get("details") or []:
        d_id = _insert_material_row(
            conn,
            {
                **det,
                "asset_kind": "detail",
                "motif_id": motif_id_val,
                "source_info": f"{source_prefix}·细节拆解",
            },
        )
        d_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (d_id,)).fetchone()
        if d_row:
            det_ser = _serialize_material(d_row)
            if saved_motif:
                det_ser["motif_title"] = saved_motif["title"]
            saved_details.append(det_ser)

    if saved_motif:
        cnt_row = conn.execute("SELECT COUNT(*) FROM story_materials WHERE motif_id = ?", (motif_id_val,)).fetchone()
        saved_motif["linked_details_count"] = int(cnt_row[0]) if cnt_row else len(saved_details)

    return saved_motif, saved_details


def _auto_split_materials_from_extract(
    extracted: Dict[str, Any],
    fallback_text: str,
    fw_id: int,
    engine: str,
    cfg: dict,
    model_override: str = "",
    log_cb=None,
) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """拉片完成后，基于故事还原 + 画面时间线 + 关系图谱自动评估并拆出母题与画面细节。"""
    rich_text = _build_forensic_rich_text(extracted, fallback_text)
    if len(rich_text.strip()) < 25:
        return None, []

    conn_dom = get_db_connection()
    try:
        dom_pack = resolve_domain_pack(conn_dom, extracted.get("domain") or "story")
        existing_motifs = list_existing_motifs_brief(conn_dom, limit=60)
        avail_domains = list_domains(conn_dom)
    finally:
        conn_dom.close()

    organized = organize_material_with_ai(
        rich_text,
        engine,
        cfg,
        model_override=model_override,
        domain_pack=dom_pack,
        drive_tag=str(extracted.get("drive_tag") or ""),
        mode="split_motif_details",
        existing_motifs=existing_motifs,
        available_domains=avail_domains,
    )
    if organized.get("decision") == "skip":
        if log_cb:
            log_cb(f"[连拆过滤] 未产生可用母题/细节：{organized.get('skip_reason', '无有效素材')}")
        return None, []

    conn_w = get_db_connection()
    try:
        src_prefix = f"拉片连拆 (#FW-{fw_id})" if fw_id else "拉片连拆"
        saved_motif, saved_details = save_split_motif_and_details(
            conn_w,
            organized,
            source_prefix=src_prefix,
            reuse_existing_motif=True,
        )
        if log_cb:
            if saved_motif:
                log_cb(f"[连拆入库] 母题《{saved_motif['title']}》(#{saved_motif['id']}) + {len(saved_details)} 条画面细节")
            elif saved_details:
                log_cb(f"[连拆入库] 仅入库 {len(saved_details)} 条独立画面细节")
        return saved_motif, saved_details
    finally:
        conn_w.close()


def _format_display_blogger_name(blogger_name: Any, platform: Any, inbox_author_name: Any) -> str:
    bname = str(blogger_name or "").strip()
    plat = str(platform or "").strip().lower()
    ia = str(inbox_author_name or "").strip()
    if plat == "inbox" and ia:
        return f"收件箱({ia})"
    return bname


def _extract_subtitles_from_forensic(extracted: Dict[str, Any]) -> str:
    """从拉片结果（时间线分镜对话内容 + cleaned_transcript）提炼可用于回写逐字稿的干净字幕文本。"""
    forensic = extracted.get("forensic") if isinstance(extracted.get("forensic"), dict) else {}
    timeline = forensic.get("时间线") if isinstance(forensic.get("时间线"), list) else []
    dialogue_lines: List[str] = []
    for seg in timeline:
        if not isinstance(seg, dict):
            continue
        shot = seg.get("分镜") if isinstance(seg.get("分镜"), dict) else seg
        dialogs = shot.get("对话内容") or []
        if not isinstance(dialogs, list):
            continue
        for item in dialogs:
            if not isinstance(item, dict):
                continue
            line = str(item.get("台词") or item.get("字幕") or item.get("content") or item.get("text") or "").strip()
            if not line:
                continue
            role = str(item.get("角色") or item.get("speaker") or "").strip()
            tm = str(item.get("时间") or item.get("time") or "").strip()
            if role and tm:
                dialogue_lines.append(f"{role} [{tm}]: {line}")
            elif role:
                dialogue_lines.append(f"{role}: {line}")
            elif tm:
                dialogue_lines.append(f"[{tm}]: {line}")
            else:
                dialogue_lines.append(line)
    dialogue_text = "\n".join(dialogue_lines).strip()

    cleaned = str(extracted.get("cleaned_transcript") or "").strip()
    if cleaned.startswith("【作品标题】") and len(cleaned) <= 60:
        cleaned = ""

    if len(dialogue_text) >= 15 and len(dialogue_text) >= len(cleaned):
        return dialogue_text
    if len(cleaned) >= 15:
        return cleaned
    return dialogue_text or cleaned


def _studio_web_url_to_abs_path(web_url: str) -> str:
    prefix = "/story_studio_media/"
    u = str(web_url or "").strip()
    if not u.startswith(prefix):
        return ""
    rel = u[len(prefix) :].replace("/", os.sep)
    return os.path.join(STORY_STUDIO_DIR, rel)


def _cleanup_inbox_video_safe(note_id: str) -> None:
    try:
        from web.backend.services.inbox_clips_service import cleanup_inbox_local_video
    except ImportError:
        from services.inbox_clips_service import cleanup_inbox_local_video
    try:
        cleanup_inbox_local_video(note_id)
    except Exception:
        pass


def run_extract_benchmark_note_sync(
    note_id: str,
    domain: str = "auto",
    drive_tag: str = "",
    engine: str = "auto",
    model: str = "",
    auto_save: bool = True,
    auto_split_materials: bool = True,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """同步执行对标作品拉片与骨架+母题连拆（供 Web 后台任务与推荐自动化守护线程复用）。"""
    nid = (note_id or "").strip()
    if not nid:
        raise ValueError("缺少作品 note_id")

    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT n.id, n.title, n.desc, n.type, n.likes, n.published_at, n.blogger_id,
                   COALESCE(n.inbox_author_name, '') AS inbox_author_name,
                   COALESCE(n.local_video_path, '') AS local_video_path,
                   b.name AS blogger_name, COALESCE(b.avg_likes, 0) AS avg_likes, COALESCE(b.platform, 'douyin') AS platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.id = ?
            LIMIT 1
            """,
            (nid,),
        ).fetchone()
        if not row:
            raise ValueError(f"未在数据库中找到对标作品 {nid}")
        note_info = dict(row)
        note_info["display_blogger_name"] = _format_display_blogger_name(
            note_info.get("blogger_name"),
            note_info.get("platform"),
            note_info.get("inbox_author_name"),
        )
    finally:
        conn.close()

    cfg = _load_cfg()
    resolved_engine = resolve_engine(engine, cfg)
    t0 = time.time()
    model_disp = _resolve_model_display(resolved_engine, model, cfg)
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    log_path, log = _make_task_logger(run_id)
    create_task_run(
        task_id=run_id,
        category="ai_gen",
        task_type="story_extract_benchmark_note",
        task_label="对标作品拉片与母题连拆",
        target_name=f"{note_info.get('display_blogger_name') or note_info.get('blogger_name')} · {(note_info.get('title') or nid)[:26]}",
        engine=resolved_engine,
        model_name=model_disp,
        status="running",
        input_data={
            "note_id": nid,
            "platform": note_info.get("platform"),
            "engine": resolved_engine,
            "model": model_disp,
            "auto_split_materials": auto_split_materials,
        },
        log_path=log_path,
    )
    log(f"=== 开始对标作品拉片拆解 === note_id={nid} | 博主={note_info.get('blogger_name')} | 引擎={resolved_engine} | 模型={model_disp}")
    temp_video_path = ""
    sheet_tag = job_id or f"note_{uuid.uuid4().hex[:10]}"

    def _prog(step: str, pct: int, sheets: Optional[List[Dict[str, Any]]] = None):
        if job_id:
            upd: Dict[str, Any] = {"step": step, "progress": pct}
            if sheets is not None:
                upd["sheets"] = sheets
            _set_job(job_id, **upd)

    try:
        all_sheets: List[Dict[str, Any]] = []
        desc_raw = str(note_info.get("desc") or "").strip()
        has_tx = bool(
            desc_raw
            and not desc_raw.startswith("http://")
            and not desc_raw.startswith("https://")
            and not desc_raw.startswith("[转录失败")
        )
        text_for_ai = desc_raw if has_tx else ""
        platform = (note_info.get("platform") or "douyin").lower()
        note_type = str(note_info.get("type") or "video").strip().lower()
        is_video_note = note_type != "normal"
        source_url = f"https://www.douyin.com/video/{nid}" if (platform == "douyin" or nid.isdigit()) else ""

        log(f"作品信息: type={note_type} | platform={platform} | has_tx={has_tx} ({len(text_for_ai)}字) | source_url={source_url or '无'}")

        if is_video_note:
            existing_local_abs = _studio_web_url_to_abs_path(str(note_info.get("local_video_path") or ""))
            reusable_video_path = existing_local_abs if (existing_local_abs and os.path.isfile(existing_local_abs)) else ""
            if reusable_video_path:
                log(f"[1-2/5] 检测到历史残留本地视频，直接复用抽帧（完成后自动清除）: {reusable_video_path}")
                video_input_path = reusable_video_path
                _prog("3/4 正在按每秒 1 帧抽帧并每 6 帧合并为 1 张拼图...", 34)
            else:
                if not source_url:
                    raise RuntimeError(f"当前平台 ({platform}) 暂不支持协议拉取视频链接，无法进行视频拉片。")
                if not (cfg.get("douyin_cookie") or "").strip():
                    raise RuntimeError("未配置抖音 Cookie，无法拉取视频进行逐帧拉片。请先前往「系统设置 -> 抖音采集与协议」配置有效 Cookie。")

                _prog("1/4 正在通过抖音协议拉取作品无水印直链...", 14)
                log("[1/5] 开始调用抖音协议接口解析作品无水印直链...")
                detail = fetch_douyin_work_detail(source_url, cfg)
                play_urls = detail.get("play_urls") or []
                log(f"[1/5] 协议解析成功: aweme_id={detail.get('aweme_id')} | 时长={detail.get('duration_sec')}s | 直链数量={len(play_urls)}")
                if not text_for_ai:
                    db_tx = detail.get("db_transcript") or ""
                    title_desc = "\n".join(x for x in [detail.get("title"), detail.get("desc")] if x).strip()
                    text_for_ai = db_tx or title_desc

                _prog(f"2/4 正在下载视频 ({detail.get('duration_sec') or '?'}s)...", 24)
                tmp_video_dir = os.path.join(ROOT_DIR, "data", "tmp")
                os.makedirs(tmp_video_dir, exist_ok=True)
                temp_video_path = os.path.join(tmp_video_dir, f"{sheet_tag}.mp4")
                log(f"[2/5] 开始下载视频至临时路径: {temp_video_path}")
                download_douyin_video(play_urls, temp_video_path, log_cb=log)
                video_input_path = temp_video_path

                _prog("3/4 正在按每秒 1 帧抽帧并每 6 帧合并为 1 张拼图...", 34)

            sheet_dir = os.path.join(STORY_STUDIO_DIR, "sheets", sheet_tag)
            log(f"[3/5] 开始 FFmpeg 抽帧拼图输出目录: {sheet_dir}")
            video_sheets = generate_contact_sheets_ffmpeg(video_input_path, sheet_dir, fps=1, cols=3, rows=2, log_cb=log)
            if not video_sheets:
                raise RuntimeError("FFmpeg 未生成任何关键帧拼图。")
            all_sheets.extend(video_sheets)
            _prog("3/4 拼图生成完毕，准备启动 AI 拉片...", 38, sheets=all_sheets)
            log(f"[3/5] 拼图生成完毕: 共 {len(all_sheets)} 张（覆盖 0s–{all_sheets[-1].get('end_sec')}s）")
        else:
            log("[1-3/5] 当前作品为图文笔记 (type=normal)，跳过视频下载与抽帧。")

        if not text_for_ai and note_info.get("title"):
            text_for_ai = f"【作品标题】{note_info.get('title')}"

        image_paths = [s["abs_path"] for s in all_sheets if s.get("abs_path")]

        def _on_progress(msg: str, pct: int):
            _prog(msg, pct)
            log(f"[AI进度 {pct}%] {msg}")

        conn_dom = get_db_connection()
        try:
            avail_domains = list_domains(conn_dom, include_disabled=False)
        finally:
            conn_dom.close()

        log(f"[4/5] 开始调用 AI 拉片管线: engine={resolved_engine}, model={model_disp}, domain={domain}, images={len(image_paths)}, text_len={len(text_for_ai)}")
        extracted = extract_framework_pipeline(
            raw_text=text_for_ai,
            image_paths=image_paths,
            engine=resolved_engine,
            cfg=cfg,
            progress_cb=_on_progress,
            model_override=model,
            domain_override=domain,
            drive_tag_override=drive_tag,
            available_domains=avail_domains,
            log_cb=log,
        )
        rt_meta = extracted.pop("_runtime_meta", {}) if isinstance(extracted, dict) else {}
        active_engine = str(rt_meta.get("engine") or resolved_engine)
        active_model = str(rt_meta.get("model") or model or "")
        fallback_from = str(rt_meta.get("fallback_from") or "")
        if fallback_from == "agy":
            log(f"[4/5] 已自动降级执行：agy -> openai (model={active_model})")
        log(f"[4/5] AI 拆解完成: 框架《{extracted.get('title')}》, 大类={extracted.get('domain')}/{extracted.get('drive_tag')}, 槽位={len(extracted.get('slots') or [])}")

        # 若原笔记没有逐字稿，将拉片提取出的字幕/台词直接回写进 blogger_notes.desc 并清除排队标记
        if not has_tx:
            recovered_tx = _extract_subtitles_from_forensic(extracted)
            if len(recovered_tx) >= 15:
                conn_tx = get_db_connection()
                try:
                    n_cols = {c[1] for c in conn_tx.execute("PRAGMA table_info(blogger_notes);").fetchall()}
                    if "transcribe_requested" in n_cols:
                        conn_tx.execute(
                            "UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?",
                            (recovered_tx, nid),
                        )
                    else:
                        conn_tx.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?", (recovered_tx, nid))
                    conn_tx.commit()
                    text_for_ai = recovered_tx
                    log(f"[4.5/5] 已将拉片提取字幕回写至逐字稿 ({len(recovered_tx)} 字)")
                finally:
                    conn_tx.close()

        public_sheets = [
            {
                "index": s.get("index"),
                "filename": s.get("filename"),
                "web_url": s.get("web_url"),
                "start_sec": s.get("start_sec"),
                "end_sec": s.get("end_sec"),
            }
            for s in all_sheets
        ]

        saved_fw = None
        match_outcome = None
        if auto_save:
            conn_w = get_db_connection()
            try:
                likes_val = int(note_info.get("likes") or 0)
                avg_val = int(note_info.get("avg_likes") or 0)
                viral_mult = round(likes_val / max(500, avg_val), 2) if likes_val > 0 else 0.0
                match_res = match_or_attach_framework_variant(
                    conn_w,
                    extracted=extracted,
                    note_meta={
                        "note_id": nid,
                        "blogger_id": int(note_info.get("blogger_id") or 0),
                        "blogger_name": str(note_info.get("display_blogger_name") or note_info.get("blogger_name") or ""),
                        "note_title": str(note_info.get("title") or extracted["title"]),
                        "source_url": source_url,
                        "source_type": "benchmark_note",
                        "likes": likes_val,
                        "viral_multiple": viral_mult,
                    },
                    engine=active_engine,
                    cfg=cfg,
                    model_override=(active_model or None),
                    is_forensic_upgrade=True,
                    source_mode="forensic",
                    public_sheets=public_sheets,
                    transcript_text=extracted.get("cleaned_transcript") or text_for_ai,
                    insert_framework_fn=_insert_framework_row,
                )
                match_outcome = match_res
                fw_id = int(match_res["framework_id"])
                fw_row = conn_w.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
                stats_map = compute_framework_stats_map(conn_w)
                saved_fw = _serialize_framework(fw_row, stats=stats_map.get(fw_id)) if fw_row else None
                log(
                    f"[5/5] 母本归档 outcome={match_res['outcome']} -> #FW-{fw_id} (conf={match_res['confidence']}, diff={match_res.get('adaptation_diff', '')})"
                )
            finally:
                conn_w.close()

        saved_motif = None
        saved_details: List[Dict[str, Any]] = []
        if auto_save and auto_split_materials:
            _prog("正在基于故事还原与逐秒画面自动拆出母题与细节...", 94)
            try:
                saved_motif, saved_details = _auto_split_materials_from_extract(
                    extracted=extracted,
                    fallback_text=text_for_ai,
                    fw_id=int(saved_fw["id"]) if saved_fw else 0,
                    engine=active_engine,
                    cfg=cfg,
                    model_override=active_model,
                    log_cb=log,
                )
            except Exception as split_err:
                log(f"⚠️ 拉片后自动拆母题+细节失败（不影响已入库框架）: {split_err}")

        result_payload = {
            "extracted": extracted,
            "saved_framework": saved_fw,
            "match_outcome": match_outcome,
            "saved_material": saved_motif,
            "saved_motif": saved_motif,
            "saved_details_count": len(saved_details),
            "sheets": public_sheets,
            "source_type": "benchmark_note",
            "source_url": source_url,
            "source_note_id": nid,
            "runtime_meta": rt_meta,
        }
        if job_id:
            _set_job(job_id, status="success", step="拉片拆解完成", progress=100, result=result_payload, sheets=public_sheets)
        fb_suffix = f" [AGY降级→HTTP:{active_model}]" if fallback_from == "agy" else ""
        log(f"=== 任务成功结束 === 总耗时 {time.time() - t0:.1f}s{fb_suffix}")
        finish_task_run(
            run_id,
            status="success",
            summary=f"对标拉片拆解《{extracted['title']}》({len(extracted['slots'])}槽位, {len(public_sheets)}张拼图"
            + (f", 拆出母题+{len(saved_details)}细节" if saved_motif else "")
            + f"){fb_suffix}",
            output_data={
                "nav_tab": "story-studio",
                "note_id": nid,
                "framework_title": extracted["title"],
                "motif_id": saved_motif["id"] if saved_motif else 0,
                "details_count": len(saved_details),
                "actual_engine": active_engine,
                "actual_model": active_model,
                "fallback_from": fallback_from,
            },
            log_path=log_path,
            started_ts=t0,
        )
        return result_payload
    except Exception as e:
        err_msg = str(e)
        log(f"❌ 任务失败: {err_msg}\n{traceback.format_exc()}")
        if job_id:
            _set_job(job_id, status="failed", step=f"拉片失败: {err_msg}", error=err_msg)
        finish_task_run(
            run_id,
            status="failed",
            summary="对标拉片拆解失败",
            error_msg=err_msg,
            log_path=log_path,
            started_ts=t0,
        )
        raise
    finally:
        if temp_video_path and os.path.exists(temp_video_path):
            try:
                os.remove(temp_video_path)
            except Exception:
                pass
        _cleanup_inbox_video_safe(nid)


@router.post("/api/story-studio/extract-note")
def start_extract_benchmark_note(body: ExtractNoteBody):
    """从选中的对标作品直接拉片并拆解：协议下载视频+每秒1帧6合1拼图+分批/合并拉片→抽离变量槽骨架（并可选连拆母题+画面细节）"""
    note_id = (body.note_id or "").strip()
    if not note_id:
        raise HTTPException(status_code=400, detail="缺少作品 note_id")

    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT n.id, n.title FROM blogger_notes n WHERE n.id = ? LIMIT 1",
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未在数据库中找到该对标作品")
        note_title = row["title"] or note_id
    finally:
        conn.close()

    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = f"note_{uuid.uuid4().hex[:10]}"
    _set_job(
        job_id,
        status="running",
        step=f"准备对《{note_title[:24]}》进行拉片拆解...",
        progress=6,
        sheets=[],
        result=None,
        error="",
    )

    def _worker():
        try:
            run_extract_benchmark_note_sync(
                note_id=note_id,
                domain=body.domain,
                drive_tag=body.drive_tag,
                engine=engine,
                model=body.model,
                auto_save=body.auto_save,
                auto_split_materials=body.auto_split_materials,
                job_id=job_id,
            )
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "engine": engine}


@router.post("/api/story-studio/extract")
def start_extract_framework(body: ExtractFrameworkBody):
    if not body.raw_text.strip() and not body.douyin_url.strip() and not body.images_b64:
        raise HTTPException(status_code=400, detail="请至少提供【语音转写文本】、【图片】或【抖音作品链接】之一。")

    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = f"fw_{uuid.uuid4().hex[:10]}"
    _set_job(
        job_id,
        status="running",
        step="正在初始化拆解任务...",
        progress=5,
        sheets=[],
        result=None,
        error="",
    )

    def _worker():
        t0 = time.time()
        model_disp = _resolve_model_display(engine, body.model, cfg)
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        log_path, log = _make_task_logger(run_id)
        create_task_run(
            task_id=run_id,
            category="ai_gen",
            task_type="story_extract_framework",
            task_label="故事框架AI拆解",
            target_name=(body.douyin_url or body.raw_text[:28] or "多图拆解").strip(),
            engine=engine,
            model_name=model_disp,
            status="running",
            input_data={
                "has_text": bool(body.raw_text.strip()),
                "has_url": bool(body.douyin_url.strip()),
                "upload_images_count": len(body.images_b64),
                "engine": engine,
                "model": model_disp,
            },
            log_path=log_path,
        )
        log(f"=== 开始故事框架拆解 === url={body.douyin_url.strip() or '无'} | 传图={len(body.images_b64)} | 引擎={engine} | 模型={model_disp}")
        temp_video_path = ""
        try:
            all_sheets: List[Dict[str, Any]] = []
            text_for_ai = body.raw_text.strip()
            source_type = "text"
            source_url = body.douyin_url.strip()

            if source_url:
                source_type = "douyin_video"
                _set_job(job_id, step="1/4 正在通过抖音协议接口解析作品信息与播放直链...", progress=12)
                log(f"[1/5] 协议解析抖音链接: {source_url}")
                detail = fetch_douyin_work_detail(source_url, cfg)
                source_url = detail.get("work_url") or source_url
                log(f"[1/5] 协议解析成功: aweme_id={detail.get('aweme_id')} | 时长={detail.get('duration_sec')}s | 直链数={len(detail.get('play_urls') or [])}")

                if not text_for_ai:
                    db_tx = detail.get("db_transcript") or ""
                    title_desc = "\n".join(x for x in [detail.get("title"), detail.get("desc")] if x).strip()
                    if db_tx:
                        text_for_ai = db_tx
                    elif title_desc:
                        text_for_ai = f"【作品标题/文案】\n{title_desc}"

                _set_job(
                    job_id,
                    step=f"2/4 正在下载视频 ({detail.get('duration_sec') or '?'}s)...",
                    progress=24,
                )
                tmp_video_dir = os.path.join(ROOT_DIR, "data", "tmp")
                os.makedirs(tmp_video_dir, exist_ok=True)
                temp_video_path = os.path.join(tmp_video_dir, f"{job_id}.mp4")
                download_douyin_video(detail.get("play_urls") or [], temp_video_path, log_cb=log)

                _set_job(job_id, step="3/4 正在按每秒 1 帧抽取关键帧并每 6 帧拼为 1 张...", progress=34)
                sheet_dir = os.path.join(STORY_STUDIO_DIR, "sheets", job_id)
                video_sheets = generate_contact_sheets_ffmpeg(temp_video_path, sheet_dir, fps=1, cols=3, rows=2, log_cb=log)
                all_sheets.extend(video_sheets)
                _set_job(job_id, sheets=all_sheets)

            if body.images_b64:
                if source_type == "text":
                    source_type = "images"
                upload_dir = os.path.join(STORY_STUDIO_DIR, "uploads", job_id)
                uploaded_sheets = save_base64_images(body.images_b64, upload_dir)
                all_sheets.extend(uploaded_sheets)
                _set_job(job_id, sheets=all_sheets)
                log(f"保存前端上传图片 {len(uploaded_sheets)} 张")

            image_paths = [s["abs_path"] for s in all_sheets if s.get("abs_path")]

            def _on_progress(msg: str, pct: int):
                _set_job(job_id, step=msg, progress=pct)
                log(f"[AI进度 {pct}%] {msg}")

            conn_dom = get_db_connection()
            try:
                avail_domains = list_domains(conn_dom, include_disabled=False)
            finally:
                conn_dom.close()

            log(f"[4/5] 调用 AI 拆解: domain={body.domain}, images={len(image_paths)}, text_len={len(text_for_ai)}")
            extracted = extract_framework_pipeline(
                raw_text=text_for_ai,
                image_paths=image_paths,
                engine=engine,
                cfg=cfg,
                progress_cb=_on_progress,
                model_override=body.model,
                domain_override=body.domain,
                drive_tag_override=body.drive_tag,
                available_domains=avail_domains,
                log_cb=log,
            )
            rt_meta = extracted.pop("_runtime_meta", {}) if isinstance(extracted, dict) else {}
            active_engine = str(rt_meta.get("engine") or engine)
            active_model = str(rt_meta.get("model") or body.model or "")
            fallback_from = str(rt_meta.get("fallback_from") or "")
            if fallback_from == "agy":
                log(f"[4/5] 已自动降级执行：agy -> openai (model={active_model})")

            public_sheets = [
                {
                    "index": s.get("index"),
                    "filename": s.get("filename"),
                    "web_url": s.get("web_url"),
                    "start_sec": s.get("start_sec"),
                    "end_sec": s.get("end_sec"),
                }
                for s in all_sheets
            ]

            saved_fw = None
            if body.auto_save:
                conn = get_db_connection()
                try:
                    fw_id = _insert_framework_row(
                        conn,
                        {
                            "title": extracted["title"],
                            "domain": extracted.get("domain") or "story",
                            "drive_tag": extracted.get("drive_tag") or "",
                            "use_case_tags": extracted["use_case_tags"],
                            "core_engine": extracted["core_engine"],
                            "emotion_arc": extracted["emotion_arc"],
                            "hook_3s": extracted.get("hook_3s") or {},
                            "ip_memes": extracted.get("ip_memes") or {},
                            "slots": extracted["slots"],
                            "pov_variants": extracted["pov_variants"],
                            "source_type": source_type,
                            "source_url": source_url,
                            "source_transcript": extracted.get("cleaned_transcript") or text_for_ai,
                            "contact_sheets": public_sheets,
                            "forensic_data": extracted.get("forensic_data") or {},
                        },
                    )
                    row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
                    saved_fw = _serialize_framework(row)
                    log(f"[5/5] 已入库框架 #FW-{fw_id}")
                finally:
                    conn.close()

            saved_motif = None
            saved_details: List[Dict[str, Any]] = []
            if body.auto_save and body.auto_split_materials:
                _set_job(job_id, step="正在基于拉片结果自动拆出母题与画面细节...", progress=94)
                try:
                    saved_motif, saved_details = _auto_split_materials_from_extract(
                        extracted=extracted,
                        fallback_text=text_for_ai,
                        fw_id=int(saved_fw["id"]) if saved_fw else 0,
                        engine=active_engine,
                        cfg=cfg,
                        model_override=active_model,
                        log_cb=log,
                    )
                except Exception as split_err:
                    log(f"⚠️ 拉片后自动拆母题+细节失败: {split_err}")

            result_payload = {
                "extracted": extracted,
                "saved_framework": saved_fw,
                "saved_material": saved_motif,
                "saved_motif": saved_motif,
                "saved_details_count": len(saved_details),
                "sheets": public_sheets,
                "source_type": source_type,
                "source_url": source_url,
                "runtime_meta": rt_meta,
            }
            _set_job(job_id, status="success", step="拆解完成", progress=100, result=result_payload, sheets=public_sheets)
            fb_suffix = f" [AGY降级→HTTP:{active_model}]" if fallback_from == "agy" else ""
            log(f"=== 拆解完成 === 耗时 {time.time() - t0:.1f}s{fb_suffix}")
            finish_task_run(
                run_id,
                status="success",
                summary=f"拆解框架《{extracted['title']}》({len(extracted['slots'])}槽位, {len(public_sheets)}张图){fb_suffix}",
                output_data={
                    "nav_tab": "story-studio",
                    "framework_title": extracted["title"],
                    "sheets": len(public_sheets),
                    "actual_engine": active_engine,
                    "actual_model": active_model,
                    "fallback_from": fallback_from,
                },
                log_path=log_path,
                started_ts=t0,
            )
        except Exception as e:
            err_msg = str(e)
            log(f"❌ 拆解失败: {err_msg}\n{traceback.format_exc()}")
            _set_job(job_id, status="failed", step=f"拆解失败: {err_msg}", error=err_msg)
            finish_task_run(run_id, status="failed", summary="框架拆解失败", error_msg=err_msg, log_path=log_path, started_ts=t0)
        finally:
            if temp_video_path and os.path.exists(temp_video_path):
                try:
                    os.remove(temp_video_path)
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "engine": engine}


# ----------------------------------------------------------
# 故事素材库 CRUD & AI 整理录入
# ----------------------------------------------------------

@router.post("/api/story-studio/frameworks/{fw_id}/to-seed")
def save_framework_as_seed(fw_id: int):
    """按需将指定爆款框架的原片案例（故事还原 + 关系图谱）零 Token 转存为故事种子"""
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="框架不存在")
        fw = _serialize_framework(row)
        auto_mat = _build_auto_material(
            None,
            fw.get("forensic_data") or {},
            fw.get("source_transcript") or "",
            fw["title"],
            fw.get("use_case_tags") or [],
            fallback_emotion_tone=str(fw.get("emotion_arc") or "").strip(),
        )
        if not auto_mat.get("content"):
            slots_txt = "\n".join(
                f"- {s.get('slot_name', '')}: {s.get('original_example', '')}"
                for s in (fw.get("slots") or [])
                if s.get("original_example")
            )
            auto_mat["content"] = slots_txt or fw.get("core_engine") or fw["title"]
        marker = f"(#FW-{fw_id})"
        saved = _upsert_auto_material_from_extract(
            conn,
            auto_mat,
            source_info=f"框架转存 {marker}",
            dedup_marker=marker,
        )
        if not saved:
            raise HTTPException(status_code=400, detail="该框架缺少可供转存的剧情内容")
        return {"status": "success", "data": saved}
    finally:
        conn.close()


@router.get("/api/story-studio/materials")
def list_materials(
    domain: Optional[str] = Query(None),
    drive_tag: Optional[str] = Query(None),
    asset_kind: Optional[str] = Query(None),
    lifecycle: Optional[str] = Query(None),
    motif_id: Optional[int] = Query(None),
    origin: Optional[str] = Query(None),
    granularity: Optional[str] = Query(None),
    material_type: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        cleanup_expired_motifs(conn)
        rows = conn.execute("SELECT * FROM story_materials ORDER BY updated_at DESC, id DESC").fetchall()
        all_items = [_serialize_material(r) for r in rows]
        _attach_material_source_links(conn, all_items)

        # 单趟汇总母题标题与挂载细节计数，避免 N+1 查询
        title_map = {it["id"]: it["title"] for it in all_items}
        detail_counts: Dict[int, int] = {}
        for it in all_items:
            mid = int(it.get("motif_id") or 0)
            if mid > 0:
                detail_counts[mid] = detail_counts.get(mid, 0) + 1
        for it in all_items:
            if it["asset_kind"] == "motif":
                it["linked_details_count"] = detail_counts.get(it["id"], 0)
            mid = int(it.get("motif_id") or 0)
            if mid > 0:
                it["motif_title"] = title_map.get(mid, "")

        items = all_items
        if domain and domain != "all":
            items = [it for it in items if it["domain"] == domain]
        if drive_tag and drive_tag != "all":
            items = [it for it in items if it["drive_tag"] == drive_tag]
        if asset_kind and asset_kind != "all":
            items = [it for it in items if it["asset_kind"] == asset_kind]
        if lifecycle and lifecycle != "all":
            items = [it for it in items if it["asset_kind"] == "motif" and it.get("lifecycle") == lifecycle]
        if motif_id and motif_id > 0:
            items = [it for it in items if it["id"] == motif_id or int(it.get("motif_id") or 0) == motif_id]
        if origin and origin != "all":
            items = [it for it in items if it.get("origin") == origin]
        if granularity and granularity != "all":
            items = [it for it in items if it["granularity"] == granularity]
        if material_type and material_type != "all":
            if material_type in ("story_seed", "full_story", "snippet"):
                items = [it for it in items if it["granularity"] == material_type or it["material_type"] == material_type]
            else:
                items = [it for it in items if it["material_type"] == material_type]
        if tag and tag != "all":
            items = [it for it in items if tag in it["tags"]]
        if q and q.strip():
            kw = q.strip().lower()
            items = [
                it
                for it in items
                if kw in it["title"].lower()
                or kw in it["summary"].lower()
                or kw in it["content"].lower()
                or kw in it["drive_tag"].lower()
                or kw in it["motif_title"].lower()
                or any(kw in t.lower() for t in it["tags"])
                or any(kw in str(v).lower() for v in it.get("motif_meta", {}).values())
                or any(kw in str(v).lower() for arr in it.get("elements", {}).values() for v in arr)
            ]
        return items
    finally:
        conn.close()


def _insert_material_row(conn, body: Dict[str, Any]) -> int:
    tags = _normalize_tags(body.get("tags"))
    elems = _normalize_material_elements(body.get("elements"))
    domain = (str(body.get("domain") or "story").strip().lower() or "story")
    if domain == "auto":
        domain = "story"
    asset_kind = _normalize_asset_kind(body.get("asset_kind"))
    motif_id = int(body.get("motif_id") or 0)
    motif_meta = _normalize_motif_meta(body.get("motif_meta"))
    drive_tag = str(body.get("drive_tag") or "").strip()
    mtype = str(body.get("material_type") or ("snippet" if asset_kind == "detail" else "story_seed")).strip()
    if asset_kind == "motif":
        lc, ttl, exp = _normalize_lifecycle_fields(
            body.get("lifecycle"), body.get("ttl_days"), body.get("expires_at"), recompute_expires=not bool(body.get("expires_at"))
        )
    else:
        lc, ttl, exp = "evergreen", 0, ""

    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO story_materials (
            title, domain, drive_tag, asset_kind, motif_id, motif_meta_json,
            lifecycle, ttl_days, expires_at,
            material_type, tags_json, summary, content, elements_json, emotion_tone, source_info
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(body.get("title") or "未命名素材").strip(),
            domain,
            drive_tag,
            asset_kind,
            motif_id,
            json.dumps(motif_meta, ensure_ascii=False),
            lc,
            ttl,
            exp,
            mtype,
            json.dumps(tags, ensure_ascii=False),
            str(body.get("summary") or "").strip(),
            str(body.get("content") or "").strip(),
            json.dumps(elems, ensure_ascii=False),
            str(body.get("emotion_tone") or "").strip(),
            str(body.get("source_info") or "").strip(),
        ),
    )
    conn.commit()
    return cursor.lastrowid


@router.post("/api/story-studio/materials")
def create_material(body: MaterialSaveBody):
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="素材标题不能为空")
    conn = get_db_connection()
    try:
        mat_id = _insert_material_row(conn, body.model_dump())
        row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        ser = _serialize_material(row)
        _attach_material_source_links(conn, [ser])
        return {"status": "success", "data": ser}
    finally:
        conn.close()


@router.post("/api/story-studio/materials/ai-organize")
def ai_organize_material(body: MaterialAiOrganizeBody):
    if not body.raw_text.strip():
        raise HTTPException(status_code=400, detail="请粘贴待提炼的原始语料")
    cfg = _load_cfg()
    conn_dom = get_db_connection()
    try:
        domain_pack = resolve_domain_pack(conn_dom, body.domain)
        existing_motifs = list_existing_motifs_brief(conn_dom, limit=60)
        avail_domains = list_domains(conn_dom)
    finally:
        conn_dom.close()

    mode_norm = (body.mode or "split_motif_details").strip().lower()
    if mode_norm not in ("seed", "split_motif_details"):
        mode_norm = "split_motif_details"

    try:
        engine = resolve_engine(body.engine, cfg)
        organized = organize_material_with_ai(
            body.raw_text,
            engine,
            cfg,
            model_override=body.model,
            domain_pack=domain_pack,
            drive_tag=body.drive_tag,
            mode=mode_norm,
            existing_motifs=existing_motifs if mode_norm == "split_motif_details" else None,
            available_domains=avail_domains if mode_norm == "split_motif_details" else None,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI 提炼素材失败: {e}")

    decision = organized.get("decision") or ("new_motif" if mode_norm == "split_motif_details" else "seed")
    skip_reason = organized.get("skip_reason") or ""
    saved_motif = None
    saved_details: List[Dict[str, Any]] = []
    if body.auto_save and decision != "skip":
        conn = get_db_connection()
        try:
            if mode_norm == "split_motif_details":
                saved_motif, saved_details = save_split_motif_and_details(
                    conn,
                    organized,
                    source_prefix="外部语料",
                    reuse_existing_motif=True,
                )
            else:
                mat_id = _insert_material_row(
                    conn,
                    {
                        **organized,
                        "asset_kind": "seed",
                        "source_info": "外部语料提炼",
                    },
                )
                row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
                saved_motif = _serialize_material(row)
        finally:
            conn.close()

    return {
        "status": "success",
        "mode": mode_norm,
        "decision": decision,
        "skip_reason": skip_reason,
        "organized": organized,
        "motif": saved_motif,
        "details": saved_details,
        "data": saved_motif or (saved_details[0] if saved_details else None),
    }


@router.post("/api/story-studio/materials/brainstorm")
def brainstorm_story_seeds(body: SeedBrainstormBody):
    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    conn = get_db_connection()
    try:
        domain_pack = resolve_domain_pack(conn, body.domain)
        framework = None
        if body.framework_id and body.framework_id > 0:
            fw_row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (body.framework_id,)).fetchone()
            if fw_row:
                framework = _serialize_framework(fw_row)

        account_info = None
        if body.account_id and body.account_id > 0:
            acc_row = conn.execute(
                "SELECT id, name, platform, category, positioning, visual_memory FROM my_accounts WHERE id = ?",
                (body.account_id,),
            ).fetchone()
            if acc_row:
                account_info = dict(acc_row)

        hotspots: List[Dict[str, Any]] = []
        if body.use_hotspots:
            hot_rows = conn.execute(
                """
                SELECT title, domain, emotion, hot_reason, graft_angle
                FROM trending_topics
                ORDER BY synced_at DESC, heat_num DESC
                LIMIT 12
                """
            ).fetchall()
            hotspots = [dict(r) for r in hot_rows]
    finally:
        conn.close()

    kind_norm = "motif" if (body.asset_kind or "").strip().lower() == "motif" else "seed"
    t0 = time.time()
    model_disp = _resolve_model_display(engine, body.model, cfg)
    run_id = create_task_run(
        category="ai_gen",
        task_type="story_brainstorm_seeds",
        task_label=f"AI 批量出{'母题模具' if kind_norm == 'motif' else '素材种子'}",
        target_name=(framework["title"] if framework else (body.direction.strip() or domain_pack["name"]))[:28],
        engine=engine,
        model_name=model_disp,
        status="running",
        input_data={
            "framework_id": body.framework_id,
            "account_id": body.account_id,
            "domain": domain_pack["id"],
            "drive_tag": body.drive_tag,
            "asset_kind": kind_norm,
            "use_hotspots": body.use_hotspots,
            "hotspots_count": len(hotspots),
            "count": body.count,
        },
    )
    try:
        seeds = brainstorm_story_seeds_with_ai(
            framework=framework,
            account_info=account_info,
            hotspots=hotspots,
            direction=body.direction,
            count=body.count,
            engine=engine,
            cfg=cfg,
            model_override=body.model,
            domain_pack=domain_pack,
            drive_tag=body.drive_tag,
            asset_kind=kind_norm,
        )
        finish_task_run(
            run_id,
            status="success",
            summary=f"生成 {len(seeds)} 个{domain_pack['name']}{'母题' if kind_norm == 'motif' else '种子'}",
            output_data={"nav_tab": "story-studio", "seeds_count": len(seeds)},
            started_ts=t0,
        )
        return {
            "status": "success",
            "seeds": seeds,
            "hotspots_used": len(hotspots),
            "engine": engine,
            "domain": domain_pack["id"],
            "asset_kind": kind_norm,
        }
    except Exception as e:
        finish_task_run(run_id, status="failed", summary="生成素材失败", error_msg=str(e), started_ts=t0)
        raise HTTPException(status_code=500, detail=f"AI 生成素材失败: {e}")


@router.post("/api/story-studio/materials/from-note")
def create_material_from_note(body: MaterialFromNoteBody):
    note_id = (body.note_id or "").strip()
    if not note_id:
        raise HTTPException(status_code=400, detail="缺少作品 note_id")

    conn = get_db_connection()
    try:
        domain_pack = resolve_domain_pack(conn, body.domain)
        note_row = conn.execute(
            """
            SELECT n.id, n.title, n.desc, n.published_at, b.name AS blogger_name
            FROM blogger_notes n
            LEFT JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.id = ?
            """,
            (note_id,),
        ).fetchone()
        if not note_row:
            raise HTTPException(status_code=404, detail="对标作品不存在")
        note = dict(note_row)
    finally:
        conn.close()

    title = (note.get("title") or "").strip() or f"对标作品 #{note['id']}"
    desc_text = (note.get("desc") or "").strip()
    if desc_text and title and title not in desc_text:
        full_text = f"【作品标题】\n{title}\n\n【文案 / 逐字口播】\n{desc_text}"
    else:
        full_text = desc_text or title

    blogger_name = (note.get("blogger_name") or "").strip()
    source_info = f"对标作品 · {blogger_name} (#NOTE-{note['id']})" if blogger_name else f"对标作品 (#NOTE-{note['id']})"
    mode_norm = (body.mode or "seed").strip().lower()

    if body.ai_extract and mode_norm == "split_motif_details":
        cfg = _load_cfg()
        try:
            engine = resolve_engine(body.engine, cfg)
            organized = organize_material_with_ai(
                full_text,
                engine,
                cfg,
                model_override=body.model,
                domain_pack=domain_pack,
                mode="split_motif_details",
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"AI 拆分对标作品母题与细节失败: {e}")

        conn = get_db_connection()
        try:
            motif_payload = organized.get("motif") or organized
            motif_id = _insert_material_row(
                conn,
                {
                    **motif_payload,
                    "asset_kind": "motif",
                    "source_info": f"{source_info} · 母题拆解",
                },
            )
            m_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (motif_id,)).fetchone()
            saved_motif = _serialize_material(m_row)
            saved_details: List[Dict[str, Any]] = []
            for det in organized.get("details") or []:
                d_id = _insert_material_row(
                    conn,
                    {
                        **det,
                        "asset_kind": "detail",
                        "motif_id": motif_id,
                        "source_info": f"{source_info} · 细节拆解",
                    },
                )
                d_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (d_id,)).fetchone()
                det_ser = _serialize_material(d_row)
                det_ser["motif_title"] = saved_motif["title"]
                saved_details.append(det_ser)
            saved_motif["linked_details_count"] = len(saved_details)
            return {
                "status": "success",
                "mode": "split_motif_details",
                "data": saved_motif,
                "motif": saved_motif,
                "details": saved_details,
            }
        finally:
            conn.close()

    elements: Dict[str, List[str]] = {k: [] for k in ("characters", "settings", "props", "conflicts", "quotes")}
    summary = (note.get("title") or desc_text[:80] or "").strip()[:80]
    tags: List[str] = ["对标收录"]
    emotion_tone = ""
    drive_tag = ""

    if body.ai_extract:
        cfg = _load_cfg()
        try:
            engine = resolve_engine(body.engine, cfg)
            extracted = extract_material_elements_with_ai(
                title,
                full_text,
                engine,
                cfg,
                model_override=body.model,
                domain_pack=domain_pack,
            )
            elements = extracted.get("elements") or elements
            if extracted.get("summary"):
                summary = extracted["summary"]
            if extracted.get("emotion_tone"):
                emotion_tone = extracted["emotion_tone"]
            if extracted.get("drive_tag"):
                drive_tag = extracted["drive_tag"]
            tags = _normalize_tags(["对标收录", *(extracted.get("tags") or [])])
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"AI 提炼对标素材要素失败: {e}")

    conn = get_db_connection()
    try:
        mat_id = _insert_material_row(
            conn,
            {
                "title": title[:60],
                "domain": domain_pack["id"],
                "drive_tag": drive_tag,
                "asset_kind": "seed",
                "material_type": "full_story",
                "tags": tags,
                "summary": summary,
                "content": full_text,
                "elements": elements,
                "emotion_tone": emotion_tone,
                "source_info": source_info,
            },
        )
        row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        return {"status": "success", "data": _serialize_material(row)}
    finally:
        conn.close()


@router.post("/api/story-studio/materials/{mat_id}/extract-elements")
def extract_material_elements(mat_id: int, body: MaterialExtractElementsBody):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="素材不存在")
        mat = _serialize_material(row)
        domain_pack = resolve_domain_pack(conn, mat.get("domain"))
    finally:
        conn.close()

    if not (mat["content"] or mat["title"]):
        raise HTTPException(status_code=400, detail="素材正文为空，无法提炼要素")

    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
        extracted = extract_material_elements_with_ai(
            mat["title"],
            mat["content"] or mat["summary"] or mat["title"],
            engine,
            cfg,
            model_override=body.model,
            domain_pack=domain_pack,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI 提炼要素失败: {e}")

    new_summary = mat["summary"] or extracted.get("summary") or ""
    new_tone = mat["emotion_tone"] or extracted.get("emotion_tone") or ""
    new_drive = mat["drive_tag"] or extracted.get("drive_tag") or ""
    new_tags = mat["tags"] or extracted.get("tags") or []
    new_elements = extracted.get("elements") or mat["elements"]

    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE story_materials
            SET summary = ?, drive_tag = ?, emotion_tone = ?, tags_json = ?, elements_json = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                new_summary,
                new_drive,
                new_tone,
                json.dumps(new_tags, ensure_ascii=False),
                json.dumps(new_elements, ensure_ascii=False),
                mat_id,
            ),
        )
        conn.commit()
        updated_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        ser = _serialize_material(updated_row)
        _attach_material_source_links(conn, [ser])
        return {"status": "success", "data": ser}
    finally:
        conn.close()


@router.put("/api/story-studio/materials/{mat_id}")
def update_material(mat_id: int, body: MaterialSaveBody):
    conn = get_db_connection()
    try:
        if not conn.execute("SELECT id FROM story_materials WHERE id = ?", (mat_id,)).fetchone():
            raise HTTPException(status_code=404, detail="素材不存在")
        tags = _normalize_tags(body.tags)
        elems = _normalize_material_elements(body.elements)
        domain = (body.domain or "story").strip().lower() or "story"
        if domain == "auto":
            domain = "story"
        asset_kind = _normalize_asset_kind(body.asset_kind)
        motif_id = int(body.motif_id or 0) if asset_kind != "motif" else 0
        motif_meta = _normalize_motif_meta(body.motif_meta)
        if asset_kind == "motif":
            lc, ttl, exp = _normalize_lifecycle_fields(
                body.lifecycle,
                body.ttl_days,
                body.expires_at,
                recompute_expires=not bool(body.expires_at),
            )
        else:
            lc, ttl, exp = "evergreen", 0, ""
        conn.execute(
            """
            UPDATE story_materials
            SET title = ?, domain = ?, drive_tag = ?, asset_kind = ?, motif_id = ?, motif_meta_json = ?,
                lifecycle = ?, ttl_days = ?, expires_at = ?,
                material_type = ?, tags_json = ?, summary = ?,
                content = ?, elements_json = ?, emotion_tone = ?, source_info = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                body.title.strip(),
                domain,
                (body.drive_tag or "").strip(),
                asset_kind,
                motif_id,
                json.dumps(motif_meta, ensure_ascii=False),
                lc,
                ttl,
                exp,
                body.material_type.strip(),
                json.dumps(tags, ensure_ascii=False),
                body.summary.strip(),
                body.content.strip(),
                json.dumps(elems, ensure_ascii=False),
                body.emotion_tone.strip(),
                body.source_info.strip(),
                mat_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        ser = _serialize_material(row)
        _attach_material_source_links(conn, [ser])
        return {"status": "success", "data": ser}
    finally:
        conn.close()


class MaterialsBatchDeleteBody(BaseModel):
    ids: List[int]
    delete_children: bool = False


@router.post("/api/story-studio/materials/batch-delete")
def batch_delete_materials(body: MaterialsBatchDeleteBody):
    clean_ids: List[int] = []
    seen = set()
    for raw_id in body.ids or []:
        try:
            iv = int(raw_id)
            if iv > 0 and iv not in seen:
                seen.add(iv)
                clean_ids.append(iv)
        except Exception:
            continue
    if not clean_ids:
        raise HTTPException(status_code=400, detail="请至少勾选 1 条要删除的资产")

    conn = get_db_connection()
    try:
        ph = ",".join("?" for _ in clean_ids)
        if body.delete_children:
            cur = conn.execute(
                f"DELETE FROM story_materials WHERE id IN ({ph}) OR motif_id IN ({ph})",
                clean_ids + clean_ids,
            )
            deleted = int(cur.rowcount or 0)
        else:
            cur = conn.execute(f"DELETE FROM story_materials WHERE id IN ({ph})", clean_ids)
            deleted = int(cur.rowcount or 0)
            # 解绑未被勾选的子细节，避免产生悬空 motif_id
            conn.execute(f"UPDATE story_materials SET motif_id = 0 WHERE motif_id IN ({ph})", clean_ids)
        conn.commit()
        return {"status": "success", "deleted": deleted}
    finally:
        conn.close()


@router.delete("/api/story-studio/materials/{mat_id}")
def delete_material(mat_id: int):
    conn = get_db_connection()
    try:
        cur = conn.execute("DELETE FROM story_materials WHERE id = ?", (mat_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="素材不存在")
        return {"status": "success"}
    finally:
        conn.close()


# ----------------------------------------------------------
# 融合改编工坊（框架 × 素材 -> 大纲 -> 纯对白 / AI漫剧分镜剧本）
# ----------------------------------------------------------

@router.get("/api/story-studio/fusions")
def list_fusions():
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT * FROM story_fusions ORDER BY updated_at DESC, id DESC LIMIT 50").fetchall()
        return [_serialize_fusion(r) for r in rows]
    finally:
        conn.close()


@router.get("/api/story-studio/fusions/{fusion_id}")
def get_fusion(fusion_id: int):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="融合记录不存在")
        return {"status": "success", "data": _serialize_fusion(row)}
    finally:
        conn.close()


@router.put("/api/story-studio/fusions/{fusion_id}")
def update_fusion(fusion_id: int, body: FusionUpdateBody):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="融合记录不存在")
        cur_data = _serialize_fusion(row)
        new_title = body.title.strip() if body.title is not None else cur_data["title"]
        new_summary = body.outline_summary.strip() if body.outline_summary is not None else cur_data["outline_summary"]
        new_slots = body.filled_slots if body.filled_slots is not None else cur_data["filled_slots"]
        new_script = body.script_content if body.script_content is not None else cur_data["script_content"]
        new_fmt = body.output_format if body.output_format is not None else cur_data["output_format"]
        new_status = "scripted" if (new_script or "").strip() else "outline"

        conn.execute(
            """
            UPDATE story_fusions
            SET title = ?, outline_summary = ?, filled_slots_json = ?,
                script_content = ?, output_format = ?, status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                new_title,
                new_summary,
                json.dumps(new_slots, ensure_ascii=False),
                new_script,
                new_fmt,
                new_status,
                fusion_id,
            ),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
        return {"status": "success", "data": _serialize_fusion(updated)}
    finally:
        conn.close()


@router.delete("/api/story-studio/fusions/{fusion_id}")
def delete_fusion(fusion_id: int):
    conn = get_db_connection()
    try:
        cur = conn.execute("DELETE FROM story_fusions WHERE id = ?", (fusion_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="融合记录不存在")
        return {"status": "success"}
    finally:
        conn.close()


@router.post("/api/story-studio/fusions/outline")
def start_fusion_outline(body: FusionOutlineBody):
    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    conn = get_db_connection()
    try:
        framework: Optional[Dict[str, Any]] = None
        fw_id = int(body.framework_id or 0)
        fw_title = "自由重组（AI自建结构）"
        if fw_id > 0:
            fw_row = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
            if not fw_row:
                raise HTTPException(status_code=404, detail="选定的故事框架不存在")
            framework = _serialize_framework(fw_row)
            fw_title = framework["title"]

        materials: List[Dict[str, Any]] = []
        if body.material_ids:
            placeholders = ",".join("?" for _ in body.material_ids)
            m_rows = conn.execute(
                f"SELECT * FROM story_materials WHERE id IN ({placeholders})",
                tuple(body.material_ids),
            ).fetchall()
            mat_by_id = {int(r["id"]): _serialize_material(r) for r in m_rows}
            materials = [mat_by_id[int(mid)] for mid in body.material_ids if int(mid) in mat_by_id]

        account_info = None
        if body.account_id:
            acc_row = conn.execute(
                "SELECT id, name, platform, category, positioning, visual_memory FROM my_accounts WHERE id = ?",
                (body.account_id,),
            ).fetchone()
            if acc_row:
                account_info = dict(acc_row)

        inferred_domain = (body.domain or "").strip().lower()
        if not inferred_domain or inferred_domain in ("all", "auto"):
            if framework and framework.get("domain"):
                inferred_domain = framework["domain"]
            elif materials and materials[0].get("domain"):
                inferred_domain = materials[0]["domain"]
            else:
                inferred_domain = "story"
        domain_pack = resolve_domain_pack(conn, inferred_domain)
    finally:
        conn.close()

    roles_clean = {str(k): str(v) for k, v in (body.material_roles or {}).items()}
    job_id = f"fus_{uuid.uuid4().hex[:10]}"
    _set_job(
        job_id,
        status="running",
        step="正在按素材取材角色自由重组大纲..." if fw_id == 0 else "正在将新素材填入爆款框架槽位...",
        progress=30,
        result=None,
        error="",
    )

    def _worker():
        t0 = time.time()
        model_disp = _resolve_model_display(engine, body.model, cfg)
        run_id = create_task_run(
            category="ai_gen",
            task_type="story_fuse_outline",
            task_label="自由重组大纲" if fw_id == 0 else "融合框架生成大纲",
            target_name=fw_title[:28],
            engine=engine,
            model_name=model_disp,
            status="running",
            input_data={
                "framework_id": fw_id,
                "domain": domain_pack["id"],
                "material_ids": body.material_ids,
                "material_roles": roles_clean,
                "pov_variant": body.pov_variant,
                "model": model_disp,
            },
        )
        try:
            fused = fuse_outline_with_ai(
                framework=framework,
                materials=materials,
                custom_idea=body.custom_idea,
                pov_variant=body.pov_variant,
                account_info=account_info,
                engine=engine,
                cfg=cfg,
                model_override=body.model,
                material_roles=roles_clean,
                domain_pack=domain_pack,
            )
            conn_w = get_db_connection()
            try:
                cur = conn_w.cursor()
                cur.execute(
                    """
                    INSERT INTO story_fusions (
                        title, domain, framework_id, framework_title, material_ids_json, material_roles_json,
                        account_id, pov_variant, output_format, ai_engine,
                        filled_slots_json, outline_summary, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'outline')
                    """,
                    (
                        fused["title"],
                        domain_pack["id"],
                        fw_id,
                        fw_title,
                        json.dumps(body.material_ids, ensure_ascii=False),
                        json.dumps(roles_clean, ensure_ascii=False),
                        body.account_id or 0,
                        body.pov_variant or ("自由视角" if fw_id == 0 else "原版视角"),
                        body.output_format or "comic_storyboard",
                        engine,
                        json.dumps(fused["filled_slots"], ensure_ascii=False),
                        fused["outline_summary"],
                    ),
                )
                fusion_id = cur.lastrowid
                if fw_id > 0:
                    conn_w.execute("UPDATE story_frameworks SET usage_count = COALESCE(usage_count, 0) + 1 WHERE id = ?", (fw_id,))
                for mid in body.material_ids:
                    conn_w.execute("UPDATE story_materials SET usage_count = COALESCE(usage_count, 0) + 1 WHERE id = ?", (mid,))
                conn_w.commit()
                row = conn_w.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
                saved_fusion = _serialize_fusion(row)
            finally:
                conn_w.close()

            _set_job(job_id, status="success", step="槽位大纲生成完成", progress=100, result={"fusion": saved_fusion})
            finish_task_run(
                run_id,
                status="success",
                summary=f"生成融合大纲《{saved_fusion['title']}》",
                output_data={"nav_tab": "story-studio", "fusion_id": saved_fusion["id"]},
                started_ts=t0,
            )
        except Exception as e:
            _set_job(job_id, status="failed", step="大纲生成失败", error=str(e))
            finish_task_run(run_id, status="failed", summary="融合大纲失败", error_msg=str(e), started_ts=t0)

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "engine": engine}


@router.post("/api/story-studio/fusions/{fusion_id}/script")
def start_fusion_script(fusion_id: int, body: FusionScriptBody):
    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    conn = get_db_connection()
    try:
        f_row = conn.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
        if not f_row:
            raise HTTPException(status_code=404, detail="融合记录不存在")
        fusion = _serialize_fusion(f_row)

        fw_row = (
            conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (fusion["framework_id"],)).fetchone()
            if fusion["framework_id"]
            else None
        )
        framework = (
            _serialize_framework(fw_row)
            if fw_row
            else {"title": fusion["framework_title"] or "自由重组（AI自建结构）", "emotion_arc": ""}
        )

        materials: List[Dict[str, Any]] = []
        if fusion["material_ids"]:
            placeholders = ",".join("?" for _ in fusion["material_ids"])
            m_rows = conn.execute(
                f"SELECT * FROM story_materials WHERE id IN ({placeholders})",
                tuple(fusion["material_ids"]),
            ).fetchall()
            materials = [_serialize_material(r) for r in m_rows]

        account_info = None
        if fusion["account_id"]:
            acc_row = conn.execute(
                "SELECT id, name, platform, category, positioning, visual_memory FROM my_accounts WHERE id = ?",
                (fusion["account_id"],),
            ).fetchone()
            if acc_row:
                account_info = dict(acc_row)
        domain_pack = resolve_domain_pack(conn, fusion.get("domain"))
    finally:
        conn.close()

    job_id = f"scr_{uuid.uuid4().hex[:10]}"
    fmt_labels = {
        "dialogue": "纯对白/旁白故事剧本",
        "talking_head": "口播干货/商业拆解逐字稿",
        "comic_storyboard": "AI 漫剧分镜剧本",
    }
    fmt_label = fmt_labels.get((body.output_format or "").strip().lower(), "AI 漫剧分镜剧本")
    _set_job(job_id, status="running", step=f"正在扩写【{fmt_label}】...", progress=40, result=None, error="")

    def _worker():
        t0 = time.time()
        model_disp = _resolve_model_display(engine, body.model, cfg)
        run_id = create_task_run(
            category="ai_gen",
            task_type="story_generate_script",
            task_label=f"扩写{fmt_label}",
            target_name=fusion["title"][:28],
            engine=engine,
            model_name=model_disp,
            status="running",
            input_data={"fusion_id": fusion_id, "output_format": body.output_format, "model": model_disp},
        )
        try:
            script_md = generate_script_with_ai(
                fusion=fusion,
                framework=framework,
                materials=materials,
                output_format=body.output_format,
                extra_instruction=body.extra_instruction,
                account_info=account_info,
                engine=engine,
                cfg=cfg,
                model_override=body.model,
                domain_pack=domain_pack,
            )
            conn_w = get_db_connection()
            try:
                conn_w.execute(
                    """
                    UPDATE story_fusions
                    SET script_content = ?, output_format = ?, status = 'scripted', updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (script_md, body.output_format, fusion_id),
                )
                conn_w.commit()
                updated = conn_w.execute("SELECT * FROM story_fusions WHERE id = ?", (fusion_id,)).fetchone()
                saved_fusion = _serialize_fusion(updated)
            finally:
                conn_w.close()

            _set_job(job_id, status="success", step="剧本生成完成", progress=100, result={"fusion": saved_fusion})
            finish_task_run(
                run_id,
                status="success",
                summary=f"生成{fmt_label}《{saved_fusion['title']}》({len(script_md)}字)",
                output_data={"nav_tab": "story-studio", "fusion_id": fusion_id, "output_format": body.output_format},
                started_ts=t0,
            )
        except Exception as e:
            _set_job(job_id, status="failed", step="剧本扩写失败", error=str(e))
            finish_task_run(run_id, status="failed", summary="剧本扩写失败", error_msg=str(e), started_ts=t0)

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "engine": engine}

