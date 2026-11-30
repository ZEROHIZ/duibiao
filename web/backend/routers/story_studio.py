"""
web/backend/routers/story_studio.py
核心职责：「故事框架与素材工坊」全链路 API 路由模块（替代旧版“思维模型”页）。
主要功能：
1. 爆款框架库 CRUD 与多模态 AI 拆解（支持粘贴语音转写稿、上传多图、或输入抖音链接自动下载并按每秒 1 帧 6 合 1 拼图，单批最多 10 张发给 AI 分批识图）。
2. 故事素材库 CRUD 与 AI 智能整理归档（支持整篇故事原型及碎片化人设/道具/冲突/金句）。
3. 融合改编工坊（选框架 × 多选素材 × 视角变体 → 槽位填空大纲 → 纯对白/旁白剧本 或 AI 漫剧分镜剧本）。
4. 对标作品列表支持分页懒加载，且不再在空库时强行自动生成示例占位数据。
"""

import json
import os
import re
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.story_ai import (
        USE_CASE_PRESETS,
        _build_auto_material,
        brainstorm_story_seeds_with_ai,
        extract_framework_pipeline,
        extract_material_elements_with_ai,
        fuse_outline_with_ai,
        generate_script_with_ai,
        list_available_engines,
        organize_material_with_ai,
        resolve_engine,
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
    from services.story_ai import (
        USE_CASE_PRESETS,
        _build_auto_material,
        brainstorm_story_seeds_with_ai,
        extract_framework_pipeline,
        extract_material_elements_with_ai,
        fuse_outline_with_ai,
        generate_script_with_ai,
        list_available_engines,
        organize_material_with_ai,
        resolve_engine,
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


def _serialize_framework(row) -> Dict[str, Any]:
    d = dict(row)
    forensic = _safe_json_loads(d.get("forensic_json"), {})
    if not isinstance(forensic, dict):
        forensic = {}
    return {
        "id": d["id"],
        "title": d["title"],
        "use_case_tags": _safe_json_loads(d.get("use_case_tags_json"), []),
        "core_engine": d.get("core_engine") or "",
        "emotion_arc": d.get("emotion_arc") or "",
        "slots": _safe_json_loads(d.get("slots_json"), []),
        "pov_variants": _safe_json_loads(d.get("pov_variants_json"), []),
        "source_type": d.get("source_type") or "manual",
        "source_url": d.get("source_url") or "",
        "source_note_id": d.get("source_note_id") or "",
        "source_transcript": d.get("source_transcript") or "",
        "contact_sheets": _safe_json_loads(d.get("contact_sheets_json"), []),
        "forensic_data": forensic,
        "usage_count": int(d.get("usage_count") or 0),
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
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


def _serialize_material(row) -> Dict[str, Any]:
    d = dict(row)
    mtype = d.get("material_type") or "story_seed"
    src_info = d.get("source_info") or ""
    return {
        "id": d["id"],
        "title": d["title"],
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
    """确保故事工坊数据表已初始化（不再自动插入示例占位数据，删除后保持为空）"""
    init_db()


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

class FrameworkSaveBody(BaseModel):
    title: str
    use_case_tags: List[str] = []
    core_engine: str = ""
    emotion_arc: str = ""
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
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True


class ExtractFrameworkBody(BaseModel):
    raw_text: str = ""
    douyin_url: str = ""
    images_b64: List[str] = []
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True


class MaterialSaveBody(BaseModel):
    title: str
    material_type: str = "full_story"
    tags: List[str] = []
    summary: str = ""
    content: str = ""
    elements: Dict[str, List[str]] = {}
    emotion_tone: str = ""
    source_info: str = ""


class MaterialAiOrganizeBody(BaseModel):
    raw_text: str
    engine: str = "auto"
    model: str = ""
    auto_save: bool = True


class SeedBrainstormBody(BaseModel):
    framework_id: int = 0
    account_id: int = 0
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
    ai_extract: bool = True
    engine: str = "auto"
    model: str = ""


class FusionOutlineBody(BaseModel):
    framework_id: int = 0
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


@router.get("/api/story-studio/summary")
def get_story_studio_summary():
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        fw_count = conn.execute("SELECT COUNT(*) FROM story_frameworks").fetchone()[0]
        mat_count = conn.execute("SELECT COUNT(*) FROM story_materials").fetchone()[0]
        fus_count = conn.execute("SELECT COUNT(*) FROM story_fusions").fetchone()[0]

        tag_rows = conn.execute("SELECT use_case_tags_json FROM story_frameworks").fetchall()
        tag_counts: Dict[str, int] = {}
        for r in tag_rows:
            for t in _safe_json_loads(r["use_case_tags_json"], []):
                tag_counts[t] = tag_counts.get(t, 0) + 1

        return {
            "status": "success",
            "data": {
                "frameworks_count": fw_count,
                "materials_count": mat_count,
                "fusions_count": fus_count,
                "use_case_presets": USE_CASE_PRESETS,
                "tag_counts": tag_counts,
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
def list_frameworks(tag: Optional[str] = Query(None), q: Optional[str] = Query(None)):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT * FROM story_frameworks ORDER BY updated_at DESC, id DESC").fetchall()
        items = [_serialize_framework(r) for r in rows]
        if tag and tag != "all":
            items = [it for it in items if tag in it["use_case_tags"]]
        if q and q.strip():
            kw = q.strip().lower()
            items = [
                it
                for it in items
                if kw in it["title"].lower()
                or kw in it["core_engine"].lower()
                or kw in it["emotion_arc"].lower()
                or any(kw in t.lower() for t in it["use_case_tags"])
                or any(
                    kw in (s.get("slot_name", "") + s.get("abstract_structure", "") + s.get("original_example", "")).lower()
                    for s in it["slots"]
                )
            ]
        return items
    finally:
        conn.close()


def _insert_framework_row(conn, body: Dict[str, Any]) -> int:
    tags = _normalize_tags(body.get("use_case_tags"))
    forensic_obj = body.get("forensic_data") if isinstance(body.get("forensic_data"), dict) else {}
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO story_frameworks (
            title, use_case_tags_json, core_engine, emotion_arc,
            slots_json, pov_variants_json, source_type, source_url,
            source_note_id, source_transcript, contact_sheets_json, forensic_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(body.get("title") or "未命名框架").strip(),
            json.dumps(tags, ensure_ascii=False),
            str(body.get("core_engine") or "").strip(),
            str(body.get("emotion_arc") or "").strip(),
            json.dumps(body.get("slots") or [], ensure_ascii=False),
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
        if not conn.execute("SELECT id FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone():
            raise HTTPException(status_code=404, detail="框架不存在")
        tags = _normalize_tags(body.use_case_tags)
        conn.execute(
            """
            UPDATE story_frameworks
            SET title = ?, use_case_tags_json = ?, core_engine = ?, emotion_arc = ?,
                slots_json = ?, pov_variants_json = ?, source_transcript = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                body.title.strip(),
                json.dumps(tags, ensure_ascii=False),
                body.core_engine.strip(),
                body.emotion_arc.strip(),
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
            where_clauses.append("(n.title LIKE ? OR n.desc LIKE ? OR b.name LIKE ?)")
            params.extend([kw, kw, kw])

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
                    "blogger_name": r["blogger_name"],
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


@router.post("/api/story-studio/extract-note")
def start_extract_benchmark_note(body: ExtractNoteBody):
    """从选中的对标作品直接拉片并拆解：协议下载视频+每秒1帧6合1拼图+分批/合并拉片→抽离变量槽骨架（视频下载/抽帧失败直接报错）"""
    note_id = (body.note_id or "").strip()
    if not note_id:
        raise HTTPException(status_code=400, detail="缺少作品 note_id")

    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT n.id, n.title, n.desc, n.type, n.likes, n.published_at,
                   b.name AS blogger_name, COALESCE(b.platform, 'douyin') AS platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.id = ?
            LIMIT 1
            """,
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未在数据库中找到该对标作品")
        note_info = dict(row)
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
        step=f"准备对《{(note_info.get('title') or note_id)[:24]}》进行拉片拆解...",
        progress=6,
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
            task_type="story_extract_benchmark_note",
            task_label="对标作品拉片与骨架拆解",
            target_name=f"{note_info.get('blogger_name')} · {(note_info.get('title') or note_id)[:26]}",
            engine=engine,
            model_name=model_disp,
            status="running",
            input_data={"note_id": note_id, "platform": note_info.get("platform"), "engine": engine, "model": model_disp},
            log_path=log_path,
        )
        log(f"=== 开始对标作品拉片拆解 === note_id={note_id} | 博主={note_info.get('blogger_name')} | 引擎={engine} | 模型={model_disp}")
        temp_video_path = ""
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
            source_url = f"https://www.douyin.com/video/{note_id}" if (platform == "douyin" or note_id.isdigit()) else ""

            log(f"作品信息: type={note_type} | platform={platform} | has_tx={has_tx} ({len(text_for_ai)}字) | source_url={source_url or '无'}")

            if is_video_note:
                if not source_url:
                    raise RuntimeError(f"当前平台 ({platform}) 暂不支持协议拉取视频链接，无法进行视频拉片。")
                if not (cfg.get("douyin_cookie") or "").strip():
                    raise RuntimeError("未配置抖音 Cookie，无法拉取视频进行逐帧拉片。请先前往「系统设置 -> 抖音采集与协议」配置有效 Cookie。")

                _set_job(job_id, step="1/4 正在通过抖音协议拉取作品无水印直链...", progress=14)
                log("[1/5] 开始调用抖音协议接口解析作品无水印直链...")
                detail = fetch_douyin_work_detail(source_url, cfg)
                play_urls = detail.get("play_urls") or []
                log(f"[1/5] 协议解析成功: aweme_id={detail.get('aweme_id')} | 时长={detail.get('duration_sec')}s | 直链数量={len(play_urls)}")
                if not text_for_ai:
                    db_tx = detail.get("db_transcript") or ""
                    title_desc = "\n".join(x for x in [detail.get("title"), detail.get("desc")] if x).strip()
                    text_for_ai = db_tx or title_desc

                _set_job(job_id, step=f"2/4 正在下载视频 ({detail.get('duration_sec') or '?'}s)...", progress=24)
                tmp_video_dir = os.path.join(ROOT_DIR, "data", "tmp")
                os.makedirs(tmp_video_dir, exist_ok=True)
                temp_video_path = os.path.join(tmp_video_dir, f"{job_id}.mp4")
                log(f"[2/5] 开始下载视频至临时路径: {temp_video_path}")
                download_douyin_video(play_urls, temp_video_path, log_cb=log)

                _set_job(job_id, step="3/4 正在按每秒 1 帧抽帧并每 6 帧合并为 1 张拼图...", progress=34)
                sheet_dir = os.path.join(STORY_STUDIO_DIR, "sheets", job_id)
                log(f"[3/5] 开始 FFmpeg 抽帧拼图输出目录: {sheet_dir}")
                video_sheets = generate_contact_sheets_ffmpeg(temp_video_path, sheet_dir, fps=1, cols=3, rows=2, log_cb=log)
                if not video_sheets:
                    raise RuntimeError("FFmpeg 未生成任何关键帧拼图。")
                all_sheets.extend(video_sheets)
                _set_job(job_id, sheets=all_sheets)
                log(f"[3/5] 拼图生成完毕: 共 {len(all_sheets)} 张（覆盖 0s–{all_sheets[-1].get('end_sec')}s）")
            else:
                log("[1-3/5] 当前作品为图文笔记 (type=normal)，跳过视频下载与抽帧。")

            if not text_for_ai and note_info.get("title"):
                text_for_ai = f"【作品标题】{note_info.get('title')}"

            image_paths = [s["abs_path"] for s in all_sheets if s.get("abs_path")]

            def _on_progress(msg: str, pct: int):
                _set_job(job_id, step=msg, progress=pct)
                log(f"[AI进度 {pct}%] {msg}")

            log(f"[4/5] 开始调用 AI 拉片管线: engine={engine}, model={model_disp}, images={len(image_paths)}, text_len={len(text_for_ai)}")
            extracted = extract_framework_pipeline(
                raw_text=text_for_ai,
                image_paths=image_paths,
                engine=engine,
                cfg=cfg,
                progress_cb=_on_progress,
                model_override=body.model,
            )
            log(f"[4/5] AI 拆解完成: 框架《{extracted.get('title')}》, 槽位={len(extracted.get('slots') or [])}")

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
                conn_w = get_db_connection()
                try:
                    fw_id = _insert_framework_row(
                        conn_w,
                        {
                            "title": extracted["title"],
                            "use_case_tags": extracted["use_case_tags"],
                            "core_engine": extracted["core_engine"],
                            "emotion_arc": extracted["emotion_arc"],
                            "slots": extracted["slots"],
                            "pov_variants": extracted["pov_variants"],
                            "source_type": "benchmark_note",
                            "source_url": source_url,
                            "source_note_id": note_id,
                            "source_transcript": extracted.get("cleaned_transcript") or text_for_ai,
                            "contact_sheets": public_sheets,
                            "forensic_data": extracted.get("forensic_data") or {},
                        },
                    )
                    fw_row = conn_w.execute("SELECT * FROM story_frameworks WHERE id = ?", (fw_id,)).fetchone()
                    saved_fw = _serialize_framework(fw_row)
                    log(f"[5/5] 已写入框架库 #FW-{fw_id}，关联拼图 {len(public_sheets)} 张")
                finally:
                    conn_w.close()

            result_payload = {
                "extracted": extracted,
                "saved_framework": saved_fw,
                "saved_material": None,
                "sheets": public_sheets,
                "source_type": "benchmark_note",
                "source_url": source_url,
                "source_note_id": note_id,
            }
            _set_job(job_id, status="success", step="拉片拆解完成", progress=100, result=result_payload, sheets=public_sheets)
            log(f"=== 任务成功结束 === 总耗时 {time.time() - t0:.1f}s")
            finish_task_run(
                run_id,
                status="success",
                summary=f"对标拉片拆解《{extracted['title']}》({len(extracted['slots'])}槽位, {len(public_sheets)}张拼图)",
                output_data={
                    "nav_tab": "story-studio",
                    "note_id": note_id,
                    "framework_title": extracted["title"],
                },
                log_path=log_path,
                started_ts=t0,
            )
        except Exception as e:
            err_msg = str(e)
            log(f"❌ 任务失败: {err_msg}\n{traceback.format_exc()}")
            _set_job(job_id, status="failed", step=f"拉片失败: {err_msg}", error=err_msg)
            finish_task_run(
                run_id,
                status="failed",
                summary="对标拉片拆解失败",
                error_msg=err_msg,
                log_path=log_path,
                started_ts=t0,
            )
        finally:
            if temp_video_path and os.path.exists(temp_video_path):
                try:
                    os.remove(temp_video_path)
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

            log(f"[4/5] 调用 AI 拆解: images={len(image_paths)}, text_len={len(text_for_ai)}")
            extracted = extract_framework_pipeline(
                raw_text=text_for_ai,
                image_paths=image_paths,
                engine=engine,
                cfg=cfg,
                progress_cb=_on_progress,
                model_override=body.model,
            )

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
                            "use_case_tags": extracted["use_case_tags"],
                            "core_engine": extracted["core_engine"],
                            "emotion_arc": extracted["emotion_arc"],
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

            result_payload = {
                "extracted": extracted,
                "saved_framework": saved_fw,
                "saved_material": None,
                "sheets": public_sheets,
                "source_type": source_type,
                "source_url": source_url,
            }
            _set_job(job_id, status="success", step="拆解完成", progress=100, result=result_payload, sheets=public_sheets)
            log(f"=== 拆解完成 === 耗时 {time.time() - t0:.1f}s")
            finish_task_run(
                run_id,
                status="success",
                summary=f"拆解框架《{extracted['title']}》({len(extracted['slots'])}槽位, {len(public_sheets)}张图)",
                output_data={"nav_tab": "story-studio", "framework_title": extracted["title"], "sheets": len(public_sheets)},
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
    origin: Optional[str] = Query(None),
    granularity: Optional[str] = Query(None),
    material_type: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
):
    ensure_story_studio_seeded()
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT * FROM story_materials ORDER BY updated_at DESC, id DESC").fetchall()
        items = [_serialize_material(r) for r in rows]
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
                or any(kw in t.lower() for t in it["tags"])
                or any(kw in str(v).lower() for arr in it.get("elements", {}).values() for v in arr)
            ]
        return items
    finally:
        conn.close()


def _insert_material_row(conn, body: Dict[str, Any]) -> int:
    tags = _normalize_tags(body.get("tags"))
    elems = _normalize_material_elements(body.get("elements"))
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO story_materials (
            title, material_type, tags_json, summary, content, elements_json, emotion_tone, source_info
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(body.get("title") or "未命名种子").strip(),
            str(body.get("material_type") or "story_seed").strip(),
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
        return {"status": "success", "data": _serialize_material(row)}
    finally:
        conn.close()


@router.post("/api/story-studio/materials/ai-organize")
def ai_organize_material(body: MaterialAiOrganizeBody):
    if not body.raw_text.strip():
        raise HTTPException(status_code=400, detail="请粘贴待浓缩的原始故事、新闻或灵感")
    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
        organized = organize_material_with_ai(body.raw_text, engine, cfg, model_override=body.model)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI 提炼故事种子失败: {e}")

    saved = None
    if body.auto_save:
        conn = get_db_connection()
        try:
            mat_id = _insert_material_row(
                conn,
                {
                    **organized,
                    "source_info": "外部语料提炼",
                },
            )
            row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
            saved = _serialize_material(row)
        finally:
            conn.close()

    return {"status": "success", "organized": organized, "data": saved}


@router.post("/api/story-studio/materials/brainstorm")
def brainstorm_story_seeds(body: SeedBrainstormBody):
    cfg = _load_cfg()
    try:
        engine = resolve_engine(body.engine, cfg)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    conn = get_db_connection()
    try:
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

    t0 = time.time()
    model_disp = _resolve_model_display(engine, body.model, cfg)
    run_id = create_task_run(
        category="ai_gen",
        task_type="story_brainstorm_seeds",
        task_label="AI 批量出故事种子",
        target_name=(framework["title"] if framework else (body.direction.strip() or "自由发散"))[:28],
        engine=engine,
        model_name=model_disp,
        status="running",
        input_data={
            "framework_id": body.framework_id,
            "account_id": body.account_id,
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
        )
        finish_task_run(
            run_id,
            status="success",
            summary=f"生成 {len(seeds)} 个原创故事种子",
            output_data={"nav_tab": "story-studio", "seeds_count": len(seeds)},
            started_ts=t0,
        )
        return {
            "status": "success",
            "seeds": seeds,
            "hotspots_used": len(hotspots),
            "engine": engine,
        }
    except Exception as e:
        finish_task_run(run_id, status="failed", summary="生成故事种子失败", error_msg=str(e), started_ts=t0)
        raise HTTPException(status_code=500, detail=f"AI 生成故事种子失败: {e}")


@router.post("/api/story-studio/materials/from-note")
def create_material_from_note(body: MaterialFromNoteBody):
    note_id = (body.note_id or "").strip()
    if not note_id:
        raise HTTPException(status_code=400, detail="缺少作品 note_id")

    conn = get_db_connection()
    try:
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

    elements: Dict[str, List[str]] = {k: [] for k in ("characters", "settings", "props", "conflicts", "quotes")}
    summary = (note.get("title") or desc_text[:80] or "").strip()[:80]
    tags: List[str] = ["对标收录"]
    emotion_tone = ""

    if body.ai_extract:
        cfg = _load_cfg()
        try:
            engine = resolve_engine(body.engine, cfg)
            extracted = extract_material_elements_with_ai(title, full_text, engine, cfg, model_override=body.model)
            elements = extracted.get("elements") or elements
            if extracted.get("summary"):
                summary = extracted["summary"]
            if extracted.get("emotion_tone"):
                emotion_tone = extracted["emotion_tone"]
            tags = _normalize_tags(["对标收录", *(extracted.get("tags") or [])])
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"AI 提炼对标素材要素失败: {e}")

    blogger_name = (note.get("blogger_name") or "").strip()
    source_info = f"对标作品 · {blogger_name}" if blogger_name else f"对标作品 #{note['id']}"

    conn = get_db_connection()
    try:
        mat_id = _insert_material_row(
            conn,
            {
                "title": title[:60],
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
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI 提炼要素失败: {e}")

    new_summary = mat["summary"] or extracted.get("summary") or ""
    new_tone = mat["emotion_tone"] or extracted.get("emotion_tone") or ""
    new_tags = mat["tags"] or extracted.get("tags") or []
    new_elements = extracted.get("elements") or mat["elements"]

    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE story_materials
            SET summary = ?, emotion_tone = ?, tags_json = ?, elements_json = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                new_summary,
                new_tone,
                json.dumps(new_tags, ensure_ascii=False),
                json.dumps(new_elements, ensure_ascii=False),
                mat_id,
            ),
        )
        conn.commit()
        updated_row = conn.execute("SELECT * FROM story_materials WHERE id = ?", (mat_id,)).fetchone()
        return {"status": "success", "data": _serialize_material(updated_row)}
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
        conn.execute(
            """
            UPDATE story_materials
            SET title = ?, material_type = ?, tags_json = ?, summary = ?,
                content = ?, elements_json = ?, emotion_tone = ?, source_info = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                body.title.strip(),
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
        return {"status": "success", "data": _serialize_material(row)}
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
            )
            conn_w = get_db_connection()
            try:
                cur = conn_w.cursor()
                cur.execute(
                    """
                    INSERT INTO story_fusions (
                        title, framework_id, framework_title, material_ids_json, material_roles_json,
                        account_id, pov_variant, output_format, ai_engine,
                        filled_slots_json, outline_summary, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'outline')
                    """,
                    (
                        fused["title"],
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
    finally:
        conn.close()

    job_id = f"scr_{uuid.uuid4().hex[:10]}"
    fmt_label = "纯对白/旁白故事剧本" if body.output_format == "dialogue" else "AI 漫剧分镜剧本"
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

