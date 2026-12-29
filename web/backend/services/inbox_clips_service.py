"""
web/backend/services/inbox_clips_service.py
核心职责：抖音单条灵感视频（好开头 / 好故事 / 好创意 / 好选题 / AI找的 / 仅收藏）的入库、
手打标签管理、专属多模态拆解（15 秒开头拆解 / 完整故事拉片 / 创意剪辑手法拆解）与转存细节/关注作者服务。
视频仅在抽帧拼图或转录期间临时下载至 data/tmp/，完成后在 finally 中无条件清理（不长期保留本地 MP4）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.prompt_store import (
        DEFAULT_INBOX_HOOK_PROMPT,
        DEFAULT_INBOX_IDEA_PROMPT,
        DEFAULT_INBOX_PUSH_TOPIC_PROMPT,
        get_prompt,
    )
    from web.backend.services.story_ai import (
        _extract_json_block,
        _run_llm,
        resolve_engine,
        run_llm_with_agy_fallback,
    )
    from web.backend.services.task_logger import create_task_run, finish_task_run
    from web.backend.services.video_keyframes import (
        STORY_STUDIO_DIR,
        download_douyin_video,
        extract_audio_mp3_ffmpeg,
        fetch_douyin_work_comments,
        fetch_douyin_work_detail,
        generate_contact_sheets_ffmpeg,
        resolve_douyin_work_url,
        trim_video_head_ffmpeg,
    )
except ImportError:
    from database import get_db_connection, init_db
    from services.prompt_store import (
        DEFAULT_INBOX_HOOK_PROMPT,
        DEFAULT_INBOX_IDEA_PROMPT,
        DEFAULT_INBOX_PUSH_TOPIC_PROMPT,
        get_prompt,
    )
    from services.story_ai import (
        _extract_json_block,
        _run_llm,
        resolve_engine,
        run_llm_with_agy_fallback,
    )
    from services.task_logger import create_task_run, finish_task_run
    from services.video_keyframes import (
        STORY_STUDIO_DIR,
        download_douyin_video,
        extract_audio_mp3_ffmpeg,
        fetch_douyin_work_comments,
        fetch_douyin_work_detail,
        generate_contact_sheets_ffmpeg,
        resolve_douyin_work_url,
        trim_video_head_ffmpeg,
    )

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")
INBOX_VIDEOS_DIR = os.path.join(STORY_STUDIO_DIR, "inbox_videos")

INBOX_KIND_LABELS: Dict[str, str] = {
    "hook": "好开头",
    "story": "好故事",
    "idea": "好创意",
    "topic": "好选题",
    "ai_pick": "AI找的",
    "inbox": "仅收藏",
}

_KIND_ALIASES: Dict[str, str] = {
    "好开头": "hook",
    "开头": "hook",
    "前3秒": "hook",
    "前15秒": "hook",
    "钩子": "hook",
    "hook": "hook",
    "好故事": "story",
    "故事": "story",
    "剧情": "story",
    "story": "story",
    "好创意": "idea",
    "创意": "idea",
    "剪辑": "idea",
    "脑洞": "idea",
    "玩法": "idea",
    "idea": "idea",
    "好选题": "topic",
    "选题": "topic",
    "topic": "topic",
    "ai找的": "ai_pick",
    "ai推荐": "ai_pick",
    "ai精选": "ai_pick",
    "ai_pick": "ai_pick",
    "aipick": "ai_pick",
    "仅收藏": "inbox",
    "收藏": "inbox",
    "收件箱": "inbox",
    "inbox": "inbox",
    "": "inbox",
}


def _load_app_cfg() -> dict:
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _map_single_kind(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    if key in _KIND_ALIASES:
        return _KIND_ALIASES[key]
    for alias, target in _KIND_ALIASES.items():
        if alias and alias in key:
            return target
    return "inbox"


def normalize_inbox_kinds(raw_modes: Any) -> List[str]:
    """将快捷指令/前端多选的中文或英文类型（数组或逗号/空格分隔字符串）规整为去重列表，保序；有实质类型时剔除 inbox。"""
    if isinstance(raw_modes, (list, tuple, set)):
        tokens = [str(x).strip() for x in raw_modes]
    elif isinstance(raw_modes, str):
        tokens = [x.strip() for x in re.split(r"[,，、;|/\n\s]+", raw_modes) if x.strip()]
    else:
        tokens = []

    mapped: List[str] = []
    seen = set()
    for tok in tokens:
        k = _map_single_kind(tok)
        if k not in seen:
            seen.add(k)
            mapped.append(k)

    real_kinds = [k for k in mapped if k != "inbox"]
    return real_kinds if real_kinds else ["inbox"]


def normalize_inbox_kind(raw_mode: Any) -> str:
    """将单个或多选类型取主类型（hook / story / idea / topic / inbox）。"""
    return normalize_inbox_kinds(raw_mode)[0]


def pick_auto_analyze_modes(inbox_kinds: Any) -> List[str]:
    """选择自动执行的分析管线列表：
    - 若含 story 或 idea，按 ["story", "idea"] 顺序返回勾选的项（两者都选则分 2 步依次跑完整拉片 + 拆脑洞）；
    - 否则若含 hook，返回 ["hook"]（仅纯好开头或好开头+好选题切前 15 秒拆开头）；
    - 其余返回 []。
    """
    kinds = normalize_inbox_kinds(inbox_kinds)
    full_modes = [m for m in ("story", "idea") if m in kinds]
    if full_modes:
        return full_modes
    if "hook" in kinds:
        return ["hook"]
    return []


def pick_primary_analyze_mode(inbox_kinds: Any) -> str:
    """返回最高优先级的单个拆解模式（委托给 pick_auto_analyze_modes）。"""
    modes = pick_auto_analyze_modes(inbox_kinds)
    return modes[0] if modes else ""


def normalize_custom_tags(raw_tags: Any) -> List[str]:
    """解析用户手打分类标签（支持中文逗号/顿号/斜杠/空格/数组），保序去重最多 12 个。"""
    if isinstance(raw_tags, list):
        parts = [str(x).strip() for x in raw_tags]
    elif isinstance(raw_tags, str):
        parts = [x.strip() for x in re.split(r"[,，、;|/\n\s]+", raw_tags)]
    else:
        parts = []
    out: List[str] = []
    seen = set()
    for p in parts:
        clean = p.lstrip("#").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean[:24])
            if len(out) >= 12:
                break
    return out


def parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    s = str(raw or "").strip().lower()
    return s in ("1", "true", "yes", "y", "on", "自动", "自动分析", "是")


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _is_valid_transcript(desc: Any) -> bool:
    s = str(desc or "").strip()
    if not s:
        return False
    low = s.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return False
    if s.startswith("[已取消转录]") or s.startswith("[转录失败"):
        return False
    return True


def _web_url_to_abs_path(web_url: str) -> str:
    prefix = "/story_studio_media/"
    u = str(web_url or "").strip()
    if not u.startswith(prefix):
        return ""
    rel = u[len(prefix) :].replace("/", os.sep)
    return os.path.join(STORY_STUDIO_DIR, rel)


def ensure_inbox_blogger(conn: sqlite3.Connection) -> int:
    """确保存在隐藏虚拟账号（platform='inbox'，关闭 Whisper 转录），复用 blogger_notes 且不污染对标博主表。"""
    row = conn.execute("SELECT id, is_transcribe FROM bloggers WHERE platform = 'inbox' LIMIT 1").fetchone()
    if row:
        if int(row["is_transcribe"] or 0) != 0:
            conn.execute("UPDATE bloggers SET is_transcribe = 0 WHERE id = ?", (int(row["id"]),))
            conn.commit()
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO bloggers (
            name, home_url, total_notes, video_count, normal_count,
            avg_likes, avg_collects, avg_comments,
            total_likes, total_collects, total_comments,
            category, is_transcribe, platform, name_verified,
            biji_browser_id, biji_topic_name, biji_sync_status, biji_sync_error
        ) VALUES (?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, 0, 'inbox', 1, '', '', 'ignored', '单条灵感收件箱系统虚拟号')
        """,
        ("单条灵感收件箱", "inbox://local", "单条灵感"),
    )
    conn.commit()
    return int(cur.lastrowid)


def serialize_inbox_item(row: Any, fw_map: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    d = dict(row)
    nid = str(d.get("id") or "")
    raw_kinds = _safe_json_loads(d.get("inbox_kinds_json"), [])
    if isinstance(raw_kinds, list) and raw_kinds:
        kinds = normalize_inbox_kinds(raw_kinds)
    else:
        kinds = normalize_inbox_kinds(d.get("inbox_kind") or "inbox")
    kind = kinds[0]
    desc = str(d.get("desc") or "").strip()
    has_tx = _is_valid_transcript(desc)
    tags = normalize_custom_tags(_safe_json_loads(d.get("custom_tags_json"), []))
    analysis = _safe_json_loads(d.get("inbox_analysis_json"), {})
    if not isinstance(analysis, dict):
        analysis = {}
    comments_list = _safe_json_loads(d.get("comments_json"), [])
    comments_count = len(comments_list) if isinstance(comments_list, list) else 0
    return {
        "id": nid,
        "blogger_id": int(d.get("blogger_id") or 0),
        "title": str(d.get("title") or "").strip() or f"抖音视频_{nid}",
        "work_url": str(d.get("original_video_url") or f"https://www.douyin.com/video/{nid}"),
        "inbox_kind": kind,
        "inbox_kind_label": INBOX_KIND_LABELS.get(kind, "仅收藏"),
        "inbox_kinds": kinds,
        "inbox_kind_labels": [INBOX_KIND_LABELS.get(k, "仅收藏") for k in kinds],
        "has_topic_kind": "topic" in kinds,
        "custom_tags": tags,
        "user_note": str(d.get("user_note") or "").strip(),
        "local_video_path": str(d.get("local_video_path") or "").strip(),
        "cover_url": str(d.get("cover_url") or "").strip(),
        "author_name": str(d.get("inbox_author_name") or d.get("blogger_name") or "").strip(),
        "author_url": str(d.get("inbox_author_url") or "").strip(),
        "likes": int(d.get("likes") or 0),
        "collects": int(d.get("collects") or 0),
        "comments": int(d.get("comments") or 0),
        "comments_count": comments_count,
        "duration_sec": int(d.get("duration_sec") or 0),
        "has_transcript": has_tx,
        "transcribe_requested": bool(d.get("transcribe_requested")),
        "transcript_text": desc if has_tx else "",
        "analysis": analysis,
        "extracted_framework_id": int((fw_map or {}).get(nid) or 0),
        "published_at": str(d.get("published_at") or "")[:16],
        "created_at": str(d.get("created_at") or d.get("published_at") or "")[:19],
        "is_virtual_inbox": str(d.get("blogger_platform") or "") == "inbox",
    }


def enrich_inbox_clip_comments(
    conn: sqlite3.Connection,
    note_id: str,
    work_url: str,
    cfg: dict,
    max_comments: int = 20,
) -> int:
    """若该作品 comments_json 为空，则拉取抖音高赞一级评论（默认前 20 条）并写回。"""
    nid = str(note_id or "").strip()
    if not nid:
        return 0
    row = conn.execute("SELECT comments_json, original_video_url FROM blogger_notes WHERE id = ? LIMIT 1", (nid,)).fetchone()
    if not row:
        return 0
    existing = _safe_json_loads(row["comments_json"], [])
    if isinstance(existing, list) and len(existing) > 0:
        return len(existing)
    url = str(work_url or row["original_video_url"] or f"https://www.douyin.com/video/{nid}").strip()
    comments = fetch_douyin_work_comments(url, cfg, max_comments=max_comments)
    if comments:
        conn.execute(
            "UPDATE blogger_notes SET comments_json = ? WHERE id = ?",
            (json.dumps(comments, ensure_ascii=False), nid),
        )
        conn.commit()
    return len(comments)


def enqueue_note_for_transcription(conn: sqlite3.Connection, note_id: str, play_url: str = "") -> bool:
    """显式将单条视频加入语音转录队列（已有有效逐字稿则跳过）。"""
    nid = str(note_id or "").strip()
    if not nid:
        return False
    row = conn.execute("SELECT desc FROM blogger_notes WHERE id = ? LIMIT 1", (nid,)).fetchone()
    if not row:
        return False
    cur_desc = str(row["desc"] or "").strip()
    if _is_valid_transcript(cur_desc):
        return False
    next_desc = cur_desc
    if not next_desc or next_desc.startswith("[已取消转录]") or next_desc.startswith("[转录失败_已达上限]"):
        next_desc = str(play_url or "").strip()
    conn.execute(
        "UPDATE blogger_notes SET transcribe_requested = 1, desc = ? WHERE id = ?",
        (next_desc, nid),
    )
    conn.commit()
    return True


def _build_extracted_framework_map(conn: sqlite3.Connection) -> Dict[str, int]:
    """构建 note_id -> 最新有效 framework_id 映射，兼容主来源与归并变体（过滤已删框架的悬空记录）。"""
    fw_map: Dict[str, int] = {}
    for r in conn.execute(
        "SELECT id, source_note_id FROM story_frameworks WHERE COALESCE(source_note_id, '') != '' ORDER BY id DESC"
    ).fetchall():
        nid = str(r["source_note_id"] or "").strip()
        if nid and nid not in fw_map:
            fw_map[nid] = int(r["id"])
    for r in conn.execute(
        """
        SELECT v.framework_id, v.note_id
        FROM framework_variants v
        INNER JOIN story_frameworks f ON f.id = v.framework_id
        WHERE COALESCE(v.note_id, '') != ''
        ORDER BY v.id DESC
        """
    ).fetchall():
        nid = str(r["note_id"] or "").strip()
        if nid and nid not in fw_map:
            fw_map[nid] = int(r["framework_id"])
    return fw_map


def list_inbox_items(
    conn: sqlite3.Connection,
    kind: str = "all",
    tag: str = "",
    q: str = "",
) -> Dict[str, Any]:
    """查询单条灵感库条目，返回按类型计数 counts 与全部手打标签汇总 all_tags。"""
    cleanup_stale_inbox_videos_once(conn)
    rows = conn.execute(
        """
        SELECT n.*, b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
        FROM blogger_notes n
        JOIN bloggers b ON b.id = n.blogger_id
        WHERE COALESCE(n.inbox_kind, '') != ''
        ORDER BY COALESCE(NULLIF(n.created_at, ''), n.published_at) DESC, n.rowid DESC
        """
    ).fetchall()

    fw_map = _build_extracted_framework_map(conn)
    all_items = [serialize_inbox_item(r, fw_map) for r in rows]

    counts = {"all": len(all_items), "hook": 0, "story": 0, "idea": 0, "topic": 0, "ai_pick": 0, "inbox": 0}
    tag_counter: Dict[str, int] = {}
    for it in all_items:
        for k in it["inbox_kinds"]:
            if k in counts:
                counts[k] += 1
        for tg in it["custom_tags"]:
            tag_counter[tg] = tag_counter.get(tg, 0) + 1

    all_tags = [
        {"tag": tg, "count": cnt}
        for tg, cnt in sorted(tag_counter.items(), key=lambda x: (-x[1], x[0]))
    ]

    kind_filter = (kind or "all").strip().lower()
    if kind_filter and kind_filter != "all":
        norm_k = normalize_inbox_kind(kind_filter)
        items = [it for it in all_items if norm_k in it["inbox_kinds"]]
    else:
        items = all_items

    tag_filter = (tag or "").strip().lstrip("#")
    if tag_filter and tag_filter != "all":
        items = [it for it in items if tag_filter in it["custom_tags"]]

    kw = (q or "").strip().lower()
    if kw:
        items = [
            it
            for it in items
            if kw in it["title"].lower()
            or kw in it["user_note"].lower()
            or kw in it["author_name"].lower()
            or kw in it["transcript_text"].lower()
            or any(kw in tg.lower() for tg in it["custom_tags"])
            or kw in json.dumps(it["analysis"], ensure_ascii=False).lower()
        ]

    pending_transcribe_count = sum(
        1 for it in all_items if it.get("transcribe_requested") and not it.get("has_transcript")
    )
    return {
        "items": items,
        "counts": counts,
        "all_tags": all_tags,
        "pending_transcribe_count": pending_transcribe_count,
    }


def ingest_inbox_clip(
    raw_text: str,
    mode: str = "inbox",
    tags: Any = None,
    note: str = "",
    auto_analyze: Any = None,
    engine: str = "auto",
    model: str = "",
    on_transcribe_needed: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """
    接收一条抖音视频链接/分享口令，按 mode 自动分流（无需手动填 auto_analyze；显式传 false 可强制仅存链接）：
    - 仅收藏：仅存链接/元数据/标签/备注，不下载不抓评不转录不拆解；
    - 纯好选题：抓前 20 条热评 + 进 Kaggle 周期攒批队列，不下载完整 MP4；
    - 好开头 + 好选题：抓前 20 条热评 + 进 Kaggle 攒批队列 + 切前 15 秒拆开头；
    - 好故事 / 好创意（含与好选题多选组合）：下载全片并拉片看图，顺便把识别出的字幕回写进 desc；
      含好选题时同步抓前 20 条热评，但不重复进 Kaggle 转录队列。
    """
    inbox_kinds = normalize_inbox_kinds(mode)
    inbox_kind = inbox_kinds[0]
    new_tags = normalize_custom_tags(tags)
    clean_note = str(note or "").strip()

    explicit_disable = (auto_analyze is not None) and (not parse_bool_flag(auto_analyze))
    is_only_inbox = inbox_kinds == ["inbox"]
    auto_enabled = (not explicit_disable) and (not is_only_inbox)
    is_topic_kind = "topic" in inbox_kinds
    is_ai_pick = "ai_pick" in inbox_kinds
    has_full_breakdown = any(k in inbox_kinds for k in ("story", "idea"))
    has_visual_breakdown = has_full_breakdown or ("hook" in inbox_kinds)

    work_url = resolve_douyin_work_url(raw_text)
    cfg = _load_app_cfg()
    detail = fetch_douyin_work_detail(
        work_url,
        cfg,
        fetch_comments=(auto_enabled and (is_topic_kind or is_ai_pick)),
        max_comments=int(cfg.get("douyin_max_comments") or 20),
    )
    aweme_id = str(detail.get("aweme_id") or "").strip()
    if not aweme_id:
        raise RuntimeError("未能解析出抖音作品 ID (aweme_id)")

    fetched_comments = detail.get("comments") or []
    if not isinstance(fetched_comments, list):
        fetched_comments = []
    play_urls = detail.get("play_urls") or []
    duration_sec = int(round(float(detail.get("duration_sec") or 0)))
    stats = detail.get("statistics") or {}
    author_name = str(detail.get("author") or "").strip()
    author_url = str(detail.get("author_home_url") or "").strip()
    cover_url = str(detail.get("cover_url") or "").strip()
    title = str(detail.get("title") or f"抖音作品_{aweme_id}").strip()
    detail_published_at = str(detail.get("published_at") or "").strip()

    # 不长期落盘 MP4；视觉拆解与拉片在后台任务中按需临时下载、抽帧拼图后立即删除
    local_video_web_url = ""
    effective_duration = duration_sec

    init_db()
    conn = get_db_connection()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        existing = conn.execute("SELECT * FROM blogger_notes WHERE id = ? LIMIT 1", (aweme_id,)).fetchone()
        if existing:
            ex = dict(existing)
            ex_raw_kinds = _safe_json_loads(ex.get("inbox_kinds_json"), [])
            if not (isinstance(ex_raw_kinds, list) and ex_raw_kinds):
                ex_raw_kinds = [ex.get("inbox_kind")] if ex.get("inbox_kind") else []
            merged_kinds = normalize_inbox_kinds(ex_raw_kinds + inbox_kinds)
            primary_kind = merged_kinds[0]
            merged_tags = normalize_custom_tags(
                _safe_json_loads(ex.get("custom_tags_json"), []) + new_tags
            )
            final_note = clean_note if clean_note else str(ex.get("user_note") or "").strip()
            final_video_path = ""
            final_cover = cover_url or str(ex.get("cover_url") or "").strip()
            final_desc = str(ex.get("desc") or "").strip()
            ex_comments = _safe_json_loads(ex.get("comments_json"), [])
            final_comments_json = (
                json.dumps(fetched_comments, ensure_ascii=False)
                if (fetched_comments and not (isinstance(ex_comments, list) and len(ex_comments) > 0))
                else str(ex.get("comments_json") or "[]")
            )
            conn.execute(
                """
                UPDATE blogger_notes
                SET inbox_kind = ?, inbox_kinds_json = ?, custom_tags_json = ?, user_note = ?,
                    local_video_path = ?, cover_url = ?, original_video_url = ?,
                    comments_json = ?,
                    inbox_author_name = COALESCE(NULLIF(?, ''), inbox_author_name),
                    inbox_author_url = COALESCE(NULLIF(?, ''), inbox_author_url),
                    likes = MAX(COALESCE(likes, 0), ?),
                    collects = MAX(COALESCE(collects, 0), ?),
                    comments = MAX(COALESCE(comments, 0), ?),
                    shares = MAX(COALESCE(shares, 0), ?),
                    duration_sec = CASE WHEN ? > 0 THEN ? ELSE duration_sec END,
                    desc = ?,
                    published_at = COALESCE(NULLIF(?, ''), published_at),
                    created_at = COALESCE(NULLIF(created_at, ''), ?)
                WHERE id = ?
                """,
                (
                    primary_kind,
                    json.dumps(merged_kinds, ensure_ascii=False),
                    json.dumps(merged_tags, ensure_ascii=False),
                    final_note,
                    final_video_path,
                    final_cover,
                    work_url,
                    final_comments_json,
                    author_name,
                    author_url,
                    int(stats.get("likes") or 0),
                    int(stats.get("collects") or 0),
                    int(stats.get("comments") or 0),
                    int(stats.get("shares") or 0),
                    effective_duration,
                    effective_duration,
                    final_desc,
                    detail_published_at,
                    now_str,
                    aweme_id,
                ),
            )
            conn.commit()
            cleanup_inbox_local_video(aweme_id, conn=conn)
        else:
            inbox_bid = ensure_inbox_blogger(conn)
            initial_desc = ""
            init_comments_json = json.dumps(fetched_comments, ensure_ascii=False) if fetched_comments else "[]"
            real_published_at = detail_published_at or now_str
            conn.execute(
                """
                INSERT INTO blogger_notes (
                    id, blogger_id, title, desc, type, likes, collects, comments, shares,
                    duration_sec, category, tags_json, comments_json, published_at,
                    cover_url, original_video_url,
                    inbox_kind, inbox_kinds_json, custom_tags_json, user_note, local_video_path,
                    inbox_analysis_json, inbox_author_name, inbox_author_url, created_at
                ) VALUES (?, ?, ?, ?, 'video', ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)
                """,
                (
                    aweme_id,
                    inbox_bid,
                    title,
                    initial_desc,
                    int(stats.get("likes") or 0),
                    int(stats.get("collects") or 0),
                    int(stats.get("comments") or 0),
                    int(stats.get("shares") or 0),
                    effective_duration,
                    INBOX_KIND_LABELS.get(inbox_kind, "仅收藏"),
                    init_comments_json,
                    real_published_at,
                    cover_url,
                    work_url,
                    inbox_kind,
                    json.dumps(inbox_kinds, ensure_ascii=False),
                    json.dumps(new_tags, ensure_ascii=False),
                    clean_note,
                    local_video_web_url,
                    author_name,
                    author_url,
                    now_str,
                ),
            )
            conn.commit()

        should_wake_transcribe = False
        # 仅纯好选题、好开头+好选题、或 AI找的 进语音转录队列（不下 MP4）；AI找的显式投喂不受全局 enable_transcribe=False 拦截
        if auto_enabled and (not has_full_breakdown) and (is_ai_pick or (is_topic_kind and cfg.get("enable_transcribe", True))):
            first_play_url = str(play_urls[0]) if play_urls else ""
            should_wake_transcribe = enqueue_note_for_transcription(conn, aweme_id, play_url=first_play_url)

        row = conn.execute(
            """
            SELECT n.*, b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ?
            """,
            (aweme_id,),
        ).fetchone()
        serialized = serialize_inbox_item(row)
    finally:
        conn.close()

    # Kaggle 模式下随手标「好选题」仅入队列攒批，不立即唤醒 T4；本地模式立即唤醒
    provider_now = str(cfg.get("transcribe_provider") or "local").strip().lower()
    if should_wake_transcribe and on_transcribe_needed and provider_now != "kaggle":
        try:
            on_transcribe_needed()
        except Exception:
            pass

    analyze_targets = pick_auto_analyze_modes(inbox_kinds)
    if auto_enabled and analyze_targets:
        def _run_auto_analyses() -> None:
            for m in analyze_targets:
                try:
                    analyze_inbox_clip(aweme_id, mode_override=m, engine=engine, model=model)
                except Exception as ae:
                    print(f"[InboxAutoAnalyze] {aweme_id} mode={m} 失败: {ae}")

        threading.Thread(target=_run_auto_analyses, daemon=True).start()

    return serialized


def analyze_inbox_clip(
    note_id: str,
    mode_override: str = "",
    engine: str = "auto",
    model: str = "",
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """按类型对单条灵感视频执行专属多模态拆解：
    - hook：前 15 秒关键帧 + 逐字稿 → 拆前 3 秒钩子 + 4~15 秒留人方式 + 3 个可照抄句式；
    - story：完整复用 run_extract_benchmark_note_sync → 母本库 + 大白话母题/细节库；
    - idea：全片关键帧 + 逐字稿 → 拆核心脑洞 + 剪辑/视觉手法 + 低成本复刻 + 3 个换题材用法。
    """
    nid = str(note_id or "").strip()
    if not nid:
        raise ValueError("缺少 note_id")

    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM blogger_notes WHERE id = ? LIMIT 1", (nid,)).fetchone()
        if not row:
            raise KeyError(f"未找到视频记录: {nid}")
        note = dict(row)
    finally:
        conn.close()

    if mode_override:
        target_mode = normalize_inbox_kind(mode_override)
    else:
        raw_kinds = _safe_json_loads(note.get("inbox_kinds_json"), [])
        src_kinds = raw_kinds if (isinstance(raw_kinds, list) and raw_kinds) else (note.get("inbox_kind") or "idea")
        target_mode = pick_primary_analyze_mode(src_kinds) or "idea"
    if target_mode == "inbox":
        target_mode = "idea"

    if target_mode == "story":
        if progress_cb:
            progress_cb("正在走完整拉片与母题拆解...", 18)
        try:
            from web.backend.routers.story_studio import run_extract_benchmark_note_sync
        except ImportError:
            from routers.story_studio import run_extract_benchmark_note_sync
        try:
            res = run_extract_benchmark_note_sync(
                note_id=nid,
                domain="story",
                engine=engine,
                model=model,
                auto_save=True,
                auto_split_materials=True,
            )
            return {"kind": "story", "result": res}
        finally:
            cleanup_inbox_local_video(nid)

    cfg = _load_app_cfg()
    resolved_eng = resolve_engine(engine or "auto", cfg)
    t0 = time.time()
    run_id = create_task_run(
        category="ai_gen",
        task_type="inbox_clip_analyze",
        task_label=f"单条灵感拆解 · {INBOX_KIND_LABELS.get(target_mode, target_mode)}",
        target_name=f"{str(note.get('title') or nid)[:30]}",
        engine=resolved_eng,
        model_name=model or "",
        status="running",
        input_data={"note_id": nid, "mode": target_mode},
    )

    tmp_vid_dir = os.path.join(ROOT_DIR, "data", "tmp", f"inbox_vid_{nid}_{uuid.uuid4().hex[:6]}")
    try:
        if progress_cb:
            progress_cb("正在准备临时视频文件...", 15)
        os.makedirs(tmp_vid_dir, exist_ok=True)
        existing_local = _web_url_to_abs_path(str(note.get("local_video_path") or ""))
        if existing_local and os.path.isfile(existing_local):
            abs_video = existing_local
        else:
            detail = fetch_douyin_work_detail(str(note.get("original_video_url") or nid), cfg)
            play_urls = detail.get("play_urls") or []
            if not play_urls:
                raise RuntimeError("未能获取该视频的下载地址")
            tmp_raw = os.path.join(tmp_vid_dir, "raw.mp4")
            download_douyin_video(play_urls, tmp_raw, timeout=90)
            abs_video = tmp_raw

        # hook 模式确保抽帧只看前 15 秒；临时切片只放在 tmp_vid_dir，避免污染 inbox_sheets
        sheet_video = abs_video
        sheet_dir = os.path.join(STORY_STUDIO_DIR, "inbox_sheets", f"{nid}_{target_mode}_{uuid.uuid4().hex[:6]}")
        os.makedirs(sheet_dir, exist_ok=True)
        if target_mode == "hook":
            trimmed_tmp = os.path.join(tmp_vid_dir, "head15.mp4")
            sheet_video = trim_video_head_ffmpeg(abs_video, trimmed_tmp, seconds=15)

        if progress_cb:
            progress_cb("正在抽帧拼图（每秒 1 帧 6 合 1）...", 40)
        sheets = generate_contact_sheets_ffmpeg(sheet_video, sheet_dir, fps=1, max_sheets=3 if target_mode == "hook" else None)
        image_paths = [s["abs_path"] for s in (sheets or []) if s.get("abs_path") and os.path.isfile(s["abs_path"])]
        sheet_web_urls = [s["web_url"] for s in (sheets or []) if s.get("web_url")]

        tx_text = str(note.get("desc") or "").strip() if _is_valid_transcript(note.get("desc")) else "（未做语音转录，请直接读取关键帧拼图画面里的字幕、花字与动作细节进行分析）"
        title_str = str(note.get("title") or "").strip()
        user_note_str = str(note.get("user_note") or "").strip()

        if progress_cb:
            progress_cb("正在调用 AI 拆解...", 68)

        if target_mode == "hook":
            sys_prompt = get_prompt("inbox_clip_hook", DEFAULT_INBOX_HOOK_PROMPT)
            user_prompt = f"""请仔细看这几张前 15 秒的关键帧拼图（每秒 1 帧，6 格一张）并结合文案，拆解这个开头为什么抓人：
标题：{title_str}
作者备注：{user_note_str or '无'}
逐字稿/文案：{tx_text[:1200]}

严格返回如下 JSON：
{{
  "hook_3s_visual": "15~45字大白话：前 3 秒画面拍了什么、怎么让人一下愣住或好奇",
  "hook_3s_line": "原片前 3 秒最抓人的一句原话或字幕（没有台词就写“纯画面开场”）",
  "keep_watching_4_15s": "25~70字大白话：第 4~15 秒靠什么动作/信息把人继续留住不划走",
  "why_it_works": "25~70字大白话：普通人一眼能懂的“这个开头到底好在哪”",
  "reusable_formulas": [
    "换题材照抄句式/开场公式 1（大白话，带占位如 [谁] [干了啥反常事]）",
    "换题材照抄句式/开场公式 2",
    "换题材照抄句式/开场公式 3"
  ]
}}"""
        else:
            sys_prompt = get_prompt("inbox_clip_idea", DEFAULT_INBOX_IDEA_PROMPT)
            user_prompt = f"""请仔细看这批关键帧拼图并结合文案，拆解这条视频最值钱的创意与剪辑玩法：
标题：{title_str}
作者备注：{user_note_str or '无'}
逐字稿/文案：{tx_text[:6000]}

严格返回如下 JSON：
{{
  "core_idea": "25~70字大白话：这条视频最绝的脑洞/新玩法到底是什么",
  "editing_techniques": ["具体剪辑手法/节奏/转场/字幕做法 1", "手法 2"],
  "visual_tricks": ["画面构图/道具反差/机位亮点 1", "亮点 2"],
  "low_cost_repro": "30~90字大白话：普通人用手机/剪映/AI怎么低成本复刻出来",
  "adapt_angles": [
    "可以套到什么新题材/行业 1（说清怎么套）",
    "新题材 2",
    "新题材 3"
  ],
  "extracted_subtitles": "若画面中有清晰硬字幕或口播原话，按先后顺序列出完整字幕文字；无字幕则留空字符串"
}}"""

        raw_resp, rt_meta = run_llm_with_agy_fallback(
            resolved_eng,
            cfg,
            sys_prompt,
            user_prompt,
            expect_json=True,
            image_paths=image_paths,
            model_override=model or None,
            max_images=None,
            progress_cb=progress_cb,
            chunk_overflow_images=(target_mode != "hook"),
        )
        parsed = _extract_json_block(raw_resp) if isinstance(raw_resp, str) else {}
        if not isinstance(parsed, dict):
            parsed = {}

        actual_eng = str(rt_meta.get("engine") or resolved_eng)
        fallback_from = str(rt_meta.get("fallback_from") or "")
        actual_model = str(rt_meta.get("model") or model or "")
        analysis_obj: Dict[str, Any] = {
            **parsed,
            "kind": target_mode,
            "analyzed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "engine": actual_eng,
            "contact_sheets": sheet_web_urls,
        }
        if fallback_from:
            analysis_obj["fallback_from"] = fallback_from
            analysis_obj["fallback_reason"] = str(rt_meta.get("fallback_reason") or "")

        conn_w = get_db_connection()
        try:
            # 保留既有已推选题记录（pushed_topics），避免后跑拆解覆盖丢失
            cur_row = conn_w.execute(
                "SELECT inbox_analysis_json FROM blogger_notes WHERE id = ? LIMIT 1",
                (nid,),
            ).fetchone()
            cur_analysis = _safe_json_loads(cur_row["inbox_analysis_json"], {}) if cur_row else {}
            if isinstance(cur_analysis, dict) and cur_analysis.get("pushed_topics"):
                analysis_obj["pushed_topics"] = cur_analysis["pushed_topics"]

            conn_w.execute(
                "UPDATE blogger_notes SET inbox_analysis_json = ?, inbox_kind = ? WHERE id = ?",
                (json.dumps(analysis_obj, ensure_ascii=False), target_mode, nid),
            )
            # 若原视频无逐字稿，或重拆后拿到了明显更完整的全片字幕，则回写 desc 并清除转录排队标记
            extracted_subs = str(parsed.get("extracted_subtitles") or "").strip()
            cur_desc_clean = str(note.get("desc") or "").strip()
            should_write_subs = len(extracted_subs) >= 15 and (
                (not _is_valid_transcript(cur_desc_clean))
                or (len(extracted_subs) > len(cur_desc_clean) + 20)
            )
            if should_write_subs:
                n_cols = {c[1] for c in conn_w.execute("PRAGMA table_info(blogger_notes);").fetchall()}
                if "transcribe_requested" in n_cols:
                    conn_w.execute(
                        "UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?",
                        (extracted_subs, nid),
                    )
                else:
                    conn_w.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?", (extracted_subs, nid))
            conn_w.commit()
        finally:
            conn_w.close()

        fb_note = f" [AGY降级→HTTP:{actual_model}]" if fallback_from == "agy" else ""
        finish_task_run(
            run_id,
            status="success",
            summary=f"单条灵感「{INBOX_KIND_LABELS.get(target_mode, target_mode)}」拆解完成（{len(sheet_web_urls)}张拼图）{fb_note}",
            output_data={
                "nav_tab": "bloggers",
                "note_id": nid,
                "mode": target_mode,
                "actual_engine": actual_eng,
                "actual_model": actual_model,
                "fallback_from": fallback_from,
            },
            started_ts=t0,
        )
        if progress_cb:
            progress_cb("拆解完成", 100)
        return analysis_obj
    except Exception as e:
        finish_task_run(
            run_id,
            status="failed",
            summary="单条灵感拆解失败",
            error_msg=str(e),
            started_ts=t0,
        )
        raise
    finally:
        shutil.rmtree(tmp_vid_dir, ignore_errors=True)
        cleanup_inbox_local_video(nid)


def save_inbox_analysis_to_material(conn: sqlite3.Connection, note_id: str) -> Dict[str, Any]:
    """将单条灵感库的「好开头 / 好创意」拆解结果转存为故事素材库的一条细节零件（detail）。"""
    nid = str(note_id or "").strip()
    row = conn.execute("SELECT * FROM blogger_notes WHERE id = ? LIMIT 1", (nid,)).fetchone()
    if not row:
        raise KeyError(f"未找到视频记录: {nid}")
    d = dict(row)
    analysis = _safe_json_loads(d.get("inbox_analysis_json"), {})
    if not isinstance(analysis, dict) or not analysis:
        raise ValueError("该视频尚未完成拆解，请先点击拆解按钮")

    kind = normalize_inbox_kind(analysis.get("kind") or d.get("inbox_kind") or "idea")
    tags = normalize_custom_tags(_safe_json_loads(d.get("custom_tags_json"), []))
    src_info = f"单条灵感库·{INBOX_KIND_LABELS.get(kind, '收藏')} (#NOTE-{nid})"

    if kind == "hook":
        title = f"[开头] {str(d.get('title') or nid)[:22]}"
        parts = [
            f"前3秒画面：{analysis.get('hook_3s_visual', '')}",
            f"第一句/字幕：{analysis.get('hook_3s_line', '')}",
            f"4~15秒怎么留人：{analysis.get('keep_watching_4_15s', '')}",
            f"为啥好：{analysis.get('why_it_works', '')}",
        ]
        formulas = analysis.get("reusable_formulas") or []
        if formulas:
            parts.append("照抄句式：\n- " + "\n- ".join(str(x) for x in formulas))
        content = "\n".join(p for p in parts if p.strip())
        drive_tag = "开头钩子"
        quotes = [str(analysis.get("hook_3s_line"))] if analysis.get("hook_3s_line") else []
    else:
        title = f"[创意] {str(d.get('title') or nid)[:22]}"
        parts = [f"核心脑洞：{analysis.get('core_idea', '')}"]
        if analysis.get("editing_techniques"):
            parts.append("剪辑手法：" + "；".join(str(x) for x in analysis["editing_techniques"]))
        if analysis.get("visual_tricks"):
            parts.append("画面亮点：" + "；".join(str(x) for x in analysis["visual_tricks"]))
        if analysis.get("low_cost_repro"):
            parts.append(f"怎么复刻：{analysis['low_cost_repro']}")
        if analysis.get("adapt_angles"):
            parts.append("可套题材：\n- " + "\n- ".join(str(x) for x in analysis["adapt_angles"]))
        content = "\n".join(p for p in parts if p.strip())
        drive_tag = "创意玩法"
        quotes = []

    elems = {"characters": [], "settings": [], "props": [], "conflicts": [], "quotes": quotes}
    cur = conn.execute(
        """
        INSERT INTO story_materials (
            title, domain, drive_tag, asset_kind, motif_id, motif_meta_json,
            lifecycle, ttl_days, expires_at,
            material_type, tags_json, summary, content, elements_json, emotion_tone, source_info
        ) VALUES (?, 'story', ?, 'detail', 0, '{}', 'evergreen', 0, '', 'snippet', ?, '', ?, ?, '', ?)
        """,
        (
            title,
            drive_tag,
            json.dumps(tags or [INBOX_KIND_LABELS.get(kind, "灵感")], ensure_ascii=False),
            content,
            json.dumps(elems, ensure_ascii=False),
            src_info,
        ),
    )
    conn.commit()
    return {"material_id": int(cur.lastrowid), "title": title}


_LEGACY_VIDEOS_CLEANED = False
_LEGACY_CLEAN_LOCK = threading.Lock()


def remove_inbox_video_files(note_row: Dict[str, Any]) -> None:
    """安全删除某条虚拟收件箱视频关联的本地 MP4 文件。"""
    local_web = str(note_row.get("local_video_path") or "").strip()
    abs_p = _web_url_to_abs_path(local_web)
    if abs_p and os.path.isfile(abs_p) and "inbox_videos" in abs_p:
        try:
            os.remove(abs_p)
        except Exception:
            pass
    nid = str(note_row.get("id") or "").strip()
    if nid and os.path.isdir(INBOX_VIDEOS_DIR):
        for suffix in (".mp4", "_raw.mp4", "_hook15s.mp4"):
            cand = os.path.join(INBOX_VIDEOS_DIR, f"{nid}{suffix}")
            if os.path.isfile(cand):
                try:
                    os.remove(cand)
                except Exception:
                    pass


def cleanup_inbox_local_video(note_id: str, conn: Optional[sqlite3.Connection] = None) -> None:
    """清理单条灵感视频在 inbox_videos/ 下的残留 MP4 并置空数据库 local_video_path（保留拼图与原链）。"""
    nid = str(note_id or "").strip()
    if not nid:
        return
    owns_conn = conn is None
    c = conn or get_db_connection()
    try:
        row = c.execute("SELECT id, local_video_path FROM blogger_notes WHERE id = ? LIMIT 1", (nid,)).fetchone()
        if row:
            remove_inbox_video_files(dict(row))
            if str(row["local_video_path"] or "").strip():
                c.execute("UPDATE blogger_notes SET local_video_path = '' WHERE id = ?", (nid,))
                c.commit()
        else:
            remove_inbox_video_files({"id": nid, "local_video_path": ""})
    except Exception:
        pass
    finally:
        if owns_conn:
            c.close()


def cleanup_stale_inbox_videos_once(conn: sqlite3.Connection) -> int:
    """每进程幂等执行一次：清理历史滞留在 inbox_videos/ 中的 MP4 与临时目录，并置空存量 local_video_path。"""
    global _LEGACY_VIDEOS_CLEANED
    if _LEGACY_VIDEOS_CLEANED:
        return 0
    with _LEGACY_CLEAN_LOCK:
        if _LEGACY_VIDEOS_CLEANED:
            return 0
        removed_files = 0
        try:
            if os.path.isdir(INBOX_VIDEOS_DIR):
                for entry in os.listdir(INBOX_VIDEOS_DIR):
                    full_p = os.path.join(INBOX_VIDEOS_DIR, entry)
                    if os.path.isfile(full_p) and entry.lower().endswith(".mp4"):
                        try:
                            os.remove(full_p)
                            removed_files += 1
                        except Exception:
                            pass
                    elif os.path.isdir(full_p) and entry.startswith("_tmp_tx_"):
                        shutil.rmtree(full_p, ignore_errors=True)
            cur = conn.execute(
                "UPDATE blogger_notes SET local_video_path = '' WHERE COALESCE(local_video_path, '') != ''"
            )
            if cur.rowcount and cur.rowcount > 0:
                conn.commit()
        except Exception as exc:
            print(f"[InboxCleanup] 清理历史滞留视频异常: {exc}")
        finally:
            _LEGACY_VIDEOS_CLEANED = True
        return removed_files


def push_inbox_clip_to_topic_library(
    note_id: str,
    account_id: int,
    extra_angle: str = "",
    engine: str = "auto",
    model: str = "",
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """
    结合目标选题库（定位、内容模式、方向/红线）及其绑定的所有对标账号（SKILL.md + Top 3 爆款标题），
    将「好选题」类型的单条灵感视频改写为原生 6 维选题立项卡并写入 my_account_topics。
    """
    try:
        from web.backend.services.account_archetypes import get_archetype
        from web.backend.services.blogger_artifacts import get_blogger_skill_md
    except ImportError:
        from services.account_archetypes import get_archetype
        from services.blogger_artifacts import get_blogger_skill_md

    nid = str(note_id or "").strip()
    acc_id = int(account_id or 0)
    if not nid:
        raise ValueError("缺少 note_id")
    if acc_id <= 0:
        raise ValueError("请选择目标选题库")

    init_db()
    conn = get_db_connection()
    try:
        note_row = conn.execute(
            """
            SELECT n.*, b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ? LIMIT 1
            """,
            (nid,),
        ).fetchone()
        if not note_row:
            raise KeyError(f"未找到灵感视频: {nid}")
        clip = serialize_inbox_item(note_row)
        if "topic" not in clip["inbox_kinds"]:
            raise ValueError("只有包含「好选题」类型的单条灵感才能推入选题库，请先编辑勾选「好选题」")

        # 推入前尽力补齐评论区（前 20 条）和缺失的逐字稿
        cfg_enrich = _load_app_cfg()
        if int(clip.get("comments_count") or 0) == 0:
            try:
                if progress_cb:
                    progress_cb("正在补抓原视频前 20 条高赞评论...", 15)
                enrich_inbox_clip_comments(
                    conn,
                    nid,
                    clip["work_url"],
                    cfg_enrich,
                    max_comments=int(cfg_enrich.get("douyin_max_comments") or 20),
                )
            except Exception as ce:
                print(f"[InboxPushTopic] 补抓评论跳过 ({nid}): {ce}")

        if not clip["has_transcript"] and cfg_enrich.get("enable_transcribe", True):
            try:
                if progress_cb:
                    progress_cb("检测到暂无逐字稿，正在单条转录中...", 24)
                detail_tmp = fetch_douyin_work_detail(clip["work_url"], cfg_enrich)
                play_urls_tmp = detail_tmp.get("play_urls") or []
                local_abs = _web_url_to_abs_path(clip.get("local_video_path") or "")
                tmp_dir = os.path.join(ROOT_DIR, "data", "tmp", f"inbox_tx_{nid}_{uuid.uuid4().hex[:6]}")
                os.makedirs(tmp_dir, exist_ok=True)
                try:
                    src_media = local_abs if (local_abs and os.path.isfile(local_abs)) else ""
                    if not src_media and play_urls_tmp:
                        src_media = os.path.join(tmp_dir, f"{nid}.mp4")
                        download_douyin_video(play_urls_tmp, src_media, timeout=90)
                    provider = str(cfg_enrich.get("transcribe_provider") or "local").strip().lower()
                    tx_text = ""
                    if provider == "kaggle" and src_media:
                        try:
                            from web.backend.services.kaggle_transcriber import transcribe_batch_on_kaggle
                        except ImportError:
                            from services.kaggle_transcriber import transcribe_batch_on_kaggle
                        mp3_path = os.path.join(tmp_dir, f"{nid}.mp3")
                        extract_audio_mp3_ffmpeg(src_media, mp3_path)
                        batch_payload = [{"note_id": nid, "title": clip["title"], "audio_path": mp3_path}]

                        # 顺带捎上队列里其他待转录的视频（最多再带 9 条），复用同一次 T4 排队
                        extra_rows = conn.execute(
                            """
                            SELECT id, title, desc, local_video_path, original_video_url
                            FROM blogger_notes
                            WHERE id != ? AND type = 'video' AND COALESCE(transcribe_requested, 0) = 1
                            ORDER BY published_at DESC
                            LIMIT 9
                            """,
                            (nid,),
                        ).fetchall()
                        for er in extra_rows:
                            eid = str(er["id"])
                            if _is_valid_transcript(er["desc"]):
                                conn.execute("UPDATE blogger_notes SET transcribe_requested = 0 WHERE id = ?", (eid,))
                                continue
                            try:
                                e_local = _web_url_to_abs_path(str(er["local_video_path"] or ""))
                                e_src = e_local if (e_local and os.path.isfile(e_local)) else ""
                                if not e_src:
                                    e_desc = str(er["desc"] or "").strip()
                                    e_urls = [e_desc] if e_desc.startswith("http") else []
                                    if not e_urls:
                                        e_dt = fetch_douyin_work_detail(
                                            str(er["original_video_url"] or f"https://www.douyin.com/video/{eid}"),
                                            cfg_enrich,
                                        )
                                        e_urls = e_dt.get("play_urls") or []
                                    if e_urls:
                                        e_src = os.path.join(tmp_dir, f"{eid}.mp4")
                                        download_douyin_video(e_urls, e_src, timeout=90)
                                if e_src and os.path.isfile(e_src):
                                    e_mp3 = os.path.join(tmp_dir, f"{eid}.mp3")
                                    extract_audio_mp3_ffmpeg(e_src, e_mp3)
                                    batch_payload.append({"note_id": eid, "title": str(er["title"] or ""), "audio_path": e_mp3})
                            except Exception as ee:
                                print(f"[InboxPushTopic] 顺带准备队列音频跳过 ({eid}): {ee}")

                        if progress_cb and len(batch_payload) > 1:
                            progress_cb(f"顺带打包队列里共 {len(batch_payload)} 条音频上 Kaggle T4（省多次排队）...", 26)
                        kres = transcribe_batch_on_kaggle(
                            batch_payload,
                            cfg_enrich,
                            progress_cb=lambda m: progress_cb(m, 28) if progress_cb else None,
                        )
                        all_res = kres.get("results") or {}
                        for b_it in batch_payload:
                            bid = str(b_it["note_id"])
                            r_one = all_res.get(bid) or {}
                            if r_one.get("ok") and str(r_one.get("text") or "").strip():
                                t_clean = str(r_one["text"]).strip()
                                if bid == nid:
                                    tx_text = t_clean
                                else:
                                    conn.execute(
                                        "UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?",
                                        (t_clean, bid),
                                    )
                        conn.commit()
                    elif play_urls_tmp:
                        pdir = os.path.join(ROOT_DIR, "scripts", "pachopngjiaoben")
                        if pdir not in os.sys.path:
                            os.sys.path.insert(0, pdir)
                        from convert_douyin_notes import transcribe_with_retry
                        ok_tx, res_tx = transcribe_with_retry(
                            str(play_urls_tmp[0]),
                            str(cfg_enrich.get("whisper_url") or "http://192.168.110.30:7211/transcribe"),
                            model=str(cfg_enrich.get("whisper_model") or "medium"),
                            retries=1,
                        )
                        if ok_tx and str(res_tx or "").strip():
                            tx_text = str(res_tx).strip()
                    if tx_text:
                        conn.execute(
                            "UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?",
                            (tx_text, nid),
                        )
                        conn.commit()
                        clip["has_transcript"] = True
                        clip["transcript_text"] = tx_text
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception as te:
                print(f"[InboxPushTopic] 推入前单条转录跳过 ({nid}): {te}")

        acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ? LIMIT 1", (acc_id,)).fetchone()
        if not acc_row:
            raise KeyError(f"未找到目标选题库 (account_id={acc_id})")
        acc = dict(acc_row)
        acc_name = str(acc.get("name") or f"选题库#{acc_id}")
        archetype = get_archetype(acc.get("account_mode"))

        ref_ids_raw = _safe_json_loads(acc.get("ref_bloggers_json"), [])
        ref_ids: List[int] = []
        if isinstance(ref_ids_raw, list):
            for x in ref_ids_raw:
                try:
                    iv = int(x)
                    if iv > 0 and iv not in ref_ids:
                        ref_ids.append(iv)
                except Exception:
                    continue

        ref_blocks: List[str] = []
        ref_bloggers_used: List[str] = []
        for bid in ref_ids:
            br = conn.execute(
                "SELECT id, name, category, platform, avg_likes FROM bloggers WHERE id = ? LIMIT 1",
                (bid,),
            ).fetchone()
            if not br:
                continue
            bname = str(br["name"] or "")
            ref_bloggers_used.append(bname)
            sk = get_blogger_skill_md(conn, bid, bname, mode="A")
            skill_txt = str(sk.get("content") or "").strip()[:1800]
            top_notes = conn.execute(
                "SELECT title, COALESCE(likes, 0) AS likes FROM blogger_notes WHERE blogger_id = ? ORDER BY likes DESC LIMIT 3",
                (bid,),
            ).fetchall()
            _top_parts: List[str] = []
            for tn in top_notes:
                _t = re.sub(r"#\S+", "", str(tn["title"] or "")).strip()
                if _t:
                    _top_parts.append(f"  - 《{_t}》（{int(tn['likes'] or 0)}赞）")
            top_lines = "\n".join(_top_parts)
            block = [f"### 对标账号：{bname}（{br['category'] or '未分类'} · 均赞 {int(br['avg_likes'] or 0)}）"]
            if top_lines:
                block.append(f"- 代表高赞标题：\n{top_lines}")
            if skill_txt:
                block.append(f"- 创作风格/开头模板摘录：\n{skill_txt}")
            else:
                block.append("- （暂无 SKILL.md，请重点参考代表高赞标题的切口与语气）")
            ref_blocks.append("\n".join(block))
    finally:
        conn.close()

    if progress_cb:
        progress_cb(f"正在结合「{acc_name}」对标账号改写选题...", 35)

    clean_src_title = re.sub(r"#\S+", "", clip["title"]).strip() or clip["title"]
    analysis = clip.get("analysis") if isinstance(clip.get("analysis"), dict) else {}
    src_analysis_brief = ""
    if analysis.get("kind") == "hook":
        src_analysis_brief = f"前3秒画面：{analysis.get('hook_3s_visual', '')}\n第一句：{analysis.get('hook_3s_line', '')}\n为什么好：{analysis.get('why_it_works', '')}"
    elif analysis.get("kind") == "idea":
        src_analysis_brief = f"核心脑洞：{analysis.get('core_idea', '')}\n剪辑手法：{'；'.join(analysis.get('editing_techniques') or [])}"

    ref_context = "\n\n".join(ref_blocks) if ref_blocks else "（该选题库暂未绑定对标账号，请按选题库名称、赛道与内容模式风格改写。）"
    acc_positioning = str(acc.get("positioning") or "").strip() or "未填写"
    extra_note = str(extra_angle or "").strip() or "无额外指定"

    cfg = _load_app_cfg()
    resolved_eng = resolve_engine(engine or "auto", cfg)
    t0 = time.time()
    run_id = create_task_run(
        category="ai_gen",
        task_type="inbox_push_topic",
        task_label=f"灵感改写推入选题库 · {acc_name}",
        target_name=f"{clean_src_title[:26]} → {acc_name}",
        engine=resolved_eng,
        model_name=model or "",
        status="running",
        input_data={"note_id": nid, "account_id": acc_id, "ref_bloggers": ref_bloggers_used},
    )

    try:
        sys_prompt = get_prompt("inbox_clip_push_topic", DEFAULT_INBOX_PUSH_TOPIC_PROMPT)
        user_prompt = f"""【目标选题库】
- 库名称：{acc_name}
- 赛道/分类：{acc.get('category') or '通用'}
- 内容模式：{archetype.get('id')}（{archetype.get('label')}）
- 方向/红线：{acc_positioning}
- 本次追加角度：{extra_note}

【该选题库绑定的对标账号参考（请对齐它们的标题网感、开头切口与论证节奏）】
{ref_context}

【待改编的单条灵感视频素材】
- 去掉话题词后的原标题：{clean_src_title}
- 原作者：{clip['author_name'] or '未知'}（{clip['likes']}赞）
- 用户手打标签：{', '.join(clip['custom_tags']) or '无'}
- 用户备注：{clip['user_note'] or '无'}
- 逐字稿/文案：{(clip['transcript_text'] or '（无逐字稿，请按标题与备注重构）')[:1800]}
{f'- 已有拆解要点：{chr(10)}{src_analysis_brief}' if src_analysis_brief else ''}

请严格输出如下 JSON：
{{
  "title": "14~28字高点击中文新标题（贴合目标选题库和对标账号网感，禁止带 #话题词，禁止照搬原标题）",
  "hook": "30~75字大白话前3秒口播/画面钩子（像真人在说话，参考对标账号开场方式，绝不复制标题）",
  "outline": [
    "1. 开场立住痛点/反差（写具体动作或句式）",
    "2. 核心拆解/冲突升级",
    "3. 实测/关键反转或可照抄步骤",
    "4. 自然收口与评论区引导"
  ],
  "editorial_brief": {{
    "target_audience": "具体到某类人群与处境（禁止只写库名！）",
    "pain_point": "这类人现在最纠结或踩坑的具体一件事",
    "solution_value": "看完这条能立刻拿走的具体结论/避坑/爽点",
    "why_this_topic": "为什么贴合「{acc_name}」与它的对标风格、现在值得拍",
    "interaction_trigger": "具体的评论区引导提问或站队点",
    "fresh_angle": "和原视频相比换了什么新视角/新切口防洗稿"
  }},
  "missing_items": ["若需要自己实拍截图/实测数字就写1~2项，否则留 []"]
}}"""

        raw_resp = _run_llm(
            resolved_eng,
            cfg,
            sys_prompt,
            user_prompt,
            expect_json=True,
            model_override=model or None,
        )
        parsed = _extract_json_block(raw_resp) if isinstance(raw_resp, str) else {}
        if not isinstance(parsed, dict) or not str(parsed.get("title") or "").strip():
            raise RuntimeError("AI 未返回有效的改写选题 JSON")

        new_title = re.sub(r"#\S+", "", str(parsed.get("title") or "")).strip() or clean_src_title
        new_hook = str(parsed.get("hook") or "").strip() or new_title
        outline = [str(x).strip() for x in (parsed.get("outline") or []) if str(x).strip()][:6]
        if not outline:
            outline = [f"1. 开场钩子：{new_hook}", "2. 拆解核心过程与关键坑点", "3. 给出结论与互动收口"]

        eb_raw = parsed.get("editorial_brief") if isinstance(parsed.get("editorial_brief"), dict) else {}
        editorial_brief = {
            "target_audience": str(eb_raw.get("target_audience") or "").strip(),
            "pain_point": str(eb_raw.get("pain_point") or "").strip(),
            "solution_value": str(eb_raw.get("solution_value") or "").strip(),
            "why_this_topic": str(eb_raw.get("why_this_topic") or "").strip(),
            "interaction_trigger": str(eb_raw.get("interaction_trigger") or "").strip(),
            "fresh_angle": str(eb_raw.get("fresh_angle") or "").strip(),
        }
        missing_items = [str(x).strip() for x in (parsed.get("missing_items") or []) if str(x).strip()]
        mat_checks = {"has_all_core_materials": len(missing_items) == 0, "missing_items": missing_items}
        ref_notes = [
            {
                "note_id": nid,
                "source_type": "inbox_clip",
                "blogger_name": f"单条灵感 · {clip['author_name'] or '抖音'}",
                "title": clean_src_title,
                "url": clip["work_url"],
                "full_content": (clip["transcript_text"] or clean_src_title)[:3600],
                "likes": clip["likes"],
                "role": "单条灵感改编源",
            }
        ]

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn_w = get_db_connection()
        try:
            cur = conn_w.execute(
                """
                INSERT INTO my_account_topics (
                    account_id, title, strategy_type, hook, outline_json, why_it_works,
                    editorial_brief_json, ref_notes_json, ref_hotspot_id, ref_hotspot_title,
                    material_checks_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, 'pending', ?)
                """,
                (
                    acc_id,
                    new_title,
                    "单条灵感改编",
                    new_hook,
                    json.dumps(outline, ensure_ascii=False),
                    editorial_brief["why_this_topic"],
                    json.dumps(editorial_brief, ensure_ascii=False),
                    json.dumps(ref_notes, ensure_ascii=False),
                    json.dumps(mat_checks, ensure_ascii=False),
                    now_str,
                ),
            )
            new_topic_id = int(cur.lastrowid)

            # 在单条灵感记录上追加推送历史
            an_row = conn_w.execute("SELECT inbox_analysis_json FROM blogger_notes WHERE id = ?", (nid,)).fetchone()
            an_obj = _safe_json_loads(an_row["inbox_analysis_json"] if an_row else "{}", {})
            if not isinstance(an_obj, dict):
                an_obj = {}
            pushed = list(an_obj.get("pushed_topics") or [])
            pushed.insert(
                0,
                {
                    "topic_id": new_topic_id,
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "title": new_title,
                    "pushed_at": now_str,
                    "ref_bloggers_used": ref_bloggers_used,
                },
            )
            an_obj["pushed_topics"] = pushed[:10]
            conn_w.execute(
                "UPDATE blogger_notes SET inbox_analysis_json = ? WHERE id = ?",
                (json.dumps(an_obj, ensure_ascii=False), nid),
            )
            conn_w.commit()
        finally:
            conn_w.close()

        finish_task_run(
            run_id,
            status="success",
            summary=f"单条灵感结合「{acc_name}」对标({len(ref_bloggers_used)}个)改写推入选题 #{new_topic_id}",
            output_data={"nav_tab": "my-accounts", "account_id": acc_id, "topic_id": new_topic_id, "title": new_title},
            started_ts=t0,
        )
        if progress_cb:
            progress_cb("已改写并推入选题库", 100)

        return {
            "topic_id": new_topic_id,
            "account_id": acc_id,
            "account_name": acc_name,
            "title": new_title,
            "hook": new_hook,
            "editorial_brief": editorial_brief,
            "ref_bloggers_used": ref_bloggers_used,
        }
    except Exception as e:
        finish_task_run(
            run_id,
            status="failed",
            summary=f"单条灵感改写推入选题库失败（{acc_name}）",
            error_msg=str(e),
            started_ts=t0,
        )
        raise

