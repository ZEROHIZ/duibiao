"""
web/backend/routers/inbox_clips.py
核心职责：提供「单条灵感库（好开头 / 好故事 / 好创意）」与「快捷投喂」全部 API 路由。
主要接口：
- POST /api/inbox/detect-link: 自动识别粘贴文本是单条视频还是博主主页
- GET /api/inbox/items: 按固定类型与手打自定义标签/关键词筛选灵感视频
- POST /api/inbox/clip: 单条抖音视频入库并直接下载原视频（好开头自动切前 15 秒）
- POST /api/inbox/ai-picks: 外部 AI 探索批量投喂至独立「AI找的 (ai_pick)」分类（不下 MP4、抓热评并统一入转录队列）
- PATCH /api/inbox/items/{note_id}: 修改类型、手打标签或备注
- POST /api/inbox/items/{note_id}/analyze: 后台异步执行对应类型 AI 拆解
- GET /api/inbox/jobs/{job_id}: 轮询拆解任务状态
- POST /api/inbox/items/{note_id}/save-to-details: 将开头/创意拆解卡存进细节库
- POST /api/inbox/items/{note_id}/follow-author: 一键关注原作者转正为长期对标博主
- DELETE /api/inbox/items/{note_id}: 删除收件箱视频并清理本地 MP4（不误删真实对标博主原作品）
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.inbox_clips_service import (
        INBOX_KIND_LABELS,
        _load_app_cfg,
        analyze_inbox_clip,
        enrich_inbox_clip_comments,
        enqueue_note_for_transcription,
        ingest_inbox_clip,
        list_inbox_items,
        normalize_custom_tags,
        normalize_inbox_kind,
        normalize_inbox_kinds,
        pick_primary_analyze_mode,
        push_inbox_clip_to_topic_library,
        remove_inbox_video_files,
        save_inbox_analysis_to_material,
        serialize_inbox_item,
    )
    from web.backend.services.video_keyframes import classify_douyin_share_text
except ImportError:
    from database import get_db_connection, init_db
    from services.inbox_clips_service import (
        INBOX_KIND_LABELS,
        _load_app_cfg,
        analyze_inbox_clip,
        enrich_inbox_clip_comments,
        enqueue_note_for_transcription,
        ingest_inbox_clip,
        list_inbox_items,
        normalize_custom_tags,
        normalize_inbox_kind,
        normalize_inbox_kinds,
        pick_primary_analyze_mode,
        push_inbox_clip_to_topic_library,
        remove_inbox_video_files,
        save_inbox_analysis_to_material,
        serialize_inbox_item,
    )
    from services.video_keyframes import classify_douyin_share_text

router = APIRouter(prefix="/api/inbox", tags=["inbox"])

_INBOX_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _set_job(job_id: str, **updates: Any) -> None:
    with _JOBS_LOCK:
        job = _INBOX_JOBS.setdefault(job_id, {"job_id": job_id, "created_at": datetime.now().isoformat()})
        job.update(updates)


def _trigger_transcribe_worker(manual: bool = False) -> None:
    try:
        from web.backend import app as app_mod
        if manual and hasattr(app_mod, "manual_transcribe_event"):
            app_mod.manual_transcribe_event.set()
        if hasattr(app_mod, "transcribe_trigger_event"):
            app_mod.transcribe_trigger_event.set()
    except Exception:
        try:
            import app as app_mod
            if manual and hasattr(app_mod, "manual_transcribe_event"):
                app_mod.manual_transcribe_event.set()
            if hasattr(app_mod, "transcribe_trigger_event"):
                app_mod.transcribe_trigger_event.set()
        except Exception:
            pass


class DetectLinkBody(BaseModel):
    text: str


class ClipIngestBody(BaseModel):
    text: str
    mode: Any = "inbox"
    tags: Any = None
    note: str = ""
    auto_analyze: Any = None
    engine: str = "auto"
    model: str = ""


class ClipPatchBody(BaseModel):
    inbox_kind: Optional[str] = None
    inbox_kinds: Optional[Any] = None
    custom_tags: Optional[Any] = None
    user_note: Optional[str] = None


class ClipAnalyzeBody(BaseModel):
    mode: str = ""
    engine: str = "auto"
    model: str = ""


class ClipPushTopicBody(BaseModel):
    account_id: int
    extra_angle: str = ""
    engine: str = "auto"
    model: str = ""


class AiPickItem(BaseModel):
    url: str = ""
    aweme_id: str = ""
    tags: Any = None
    note: str = ""


class AiPicksBatchBody(BaseModel):
    items: List[AiPickItem]
    enqueue_transcribe: bool = True
    trigger_batch_now: bool = True


@router.post("/detect-link")
def detect_share_link(body: DetectLinkBody):
    """自动识别粘贴的分享文案/链接是单条视频还是博主主页。"""
    res = classify_douyin_share_text(body.text)
    return {"status": "success", "data": res}


@router.get("/items")
def get_inbox_items(
    kind: str = Query(default="all"),
    tag: str = Query(default=""),
    q: str = Query(default=""),
):
    init_db()
    conn = get_db_connection()
    try:
        data = list_inbox_items(conn, kind=kind, tag=tag, q=q)
        return {"status": "success", "data": data}
    finally:
        conn.close()


@router.post("/clip")
def create_inbox_clip(body: ClipIngestBody):
    try:
        data = ingest_inbox_clip(
            raw_text=body.text,
            mode=body.mode,
            tags=body.tags,
            note=body.note,
            auto_analyze=body.auto_analyze,
            engine=body.engine,
            model=body.model,
            on_transcribe_needed=_trigger_transcribe_worker,
        )
        return {
            "status": "success",
            "message": f"单条视频已收藏（{data['inbox_kind_label']}）",
            "data": data,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"单条视频入库失败: {e}")


@router.post("/ai-picks")
def batch_ingest_ai_picks(body: AiPicksBatchBody):
    """外部 AI 探索批量投喂精选视频到独立「AI找的 (ai_pick)」分类，不下 MP4、不混入人工分类，支持统一攒批转录。"""
    raw_items = body.items or []
    if not raw_items:
        raise HTTPException(status_code=400, detail="items 不能为空")
    if len(raw_items) > 10:
        raise HTTPException(status_code=400, detail="单次批量投喂上限 10 条")

    ok_items: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        raw_url = (item.url or "").strip()
        aid = (item.aweme_id or "").strip()
        target_text = raw_url or (f"https://www.douyin.com/video/{aid}" if aid else "")
        if not target_text:
            errors.append({"index": idx, "error": "url 和 aweme_id 至少传一个"})
            continue
        try:
            data = ingest_inbox_clip(
                raw_text=target_text,
                mode="ai_pick",
                tags=item.tags,
                note=item.note,
                auto_analyze=bool(body.enqueue_transcribe),
                on_transcribe_needed=None,
            )
            ok_items.append(data)
        except Exception as exc:
            errors.append({"index": idx, "target": target_text[:100], "error": str(exc)})

    should_trigger = bool(body.enqueue_transcribe and body.trigger_batch_now and ok_items)
    if should_trigger:
        _trigger_transcribe_worker(manual=True)

    return {
        "status": "success",
        "total": len(raw_items),
        "succeeded": len(ok_items),
        "failed": len(errors),
        "transcribe_triggered": should_trigger,
        "items": ok_items,
        "errors": errors,
    }


@router.patch("/items/{note_id}")
def patch_inbox_item(note_id: str, body: ClipPatchBody):
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM blogger_notes WHERE id = ? LIMIT 1", (note_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该灵感视频")

        prev_raw = json.loads(row["inbox_kinds_json"] or "[]") if row["inbox_kinds_json"] else []
        prev_kinds = normalize_inbox_kinds(prev_raw if (isinstance(prev_raw, list) and prev_raw) else (row["inbox_kind"] or "inbox"))
        new_kinds = prev_kinds

        updates: List[str] = []
        params: List[Any] = []
        if body.inbox_kinds is not None:
            new_kinds = normalize_inbox_kinds(body.inbox_kinds)
            updates.append("inbox_kind = ?")
            params.append(new_kinds[0])
            updates.append("inbox_kinds_json = ?")
            params.append(json.dumps(new_kinds, ensure_ascii=False))
        elif body.inbox_kind is not None:
            new_kinds = normalize_inbox_kinds(body.inbox_kind)
            updates.append("inbox_kind = ?")
            params.append(new_kinds[0])
            updates.append("inbox_kinds_json = ?")
            params.append(json.dumps(new_kinds, ensure_ascii=False))
        if body.custom_tags is not None:
            norm_tags = normalize_custom_tags(body.custom_tags)
            updates.append("custom_tags_json = ?")
            params.append(json.dumps(norm_tags, ensure_ascii=False))
        if body.user_note is not None:
            updates.append("user_note = ?")
            params.append(str(body.user_note).strip())

        if updates:
            params.append(note_id)
            conn.execute(f"UPDATE blogger_notes SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()

        # 若新勾选了「好选题」，后台自动补抓前 20 条高赞评论；
        # 只有未同时勾选「好故事 / 好创意」时才入语音转录队列（故事/创意由拉片看图直接回写字幕）
        if "topic" in new_kinds and "topic" not in prev_kinds:
            cfg_now = _load_app_cfg()
            has_full_breakdown = any(k in new_kinds for k in ("story", "idea"))
            if not has_full_breakdown and cfg_now.get("enable_transcribe", True):
                if enqueue_note_for_transcription(conn, note_id):
                    provider_now = str(cfg_now.get("transcribe_provider") or "local").strip().lower()
                    if provider_now != "kaggle":
                        _trigger_transcribe_worker()

            def _bg_enrich_comments(nid_target: str = note_id):
                c2 = get_db_connection()
                try:
                    enrich_inbox_clip_comments(
                        c2,
                        nid_target,
                        "",
                        _load_app_cfg(),
                        max_comments=int(_load_app_cfg().get("douyin_max_comments") or 20),
                    )
                except Exception as ce:
                    print(f"[InboxPatch] 自动补抓评论跳过 ({nid_target}): {ce}")
                finally:
                    c2.close()

            threading.Thread(target=_bg_enrich_comments, daemon=True).start()

        updated_row = conn.execute(
            """
            SELECT n.*, b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ?
            """,
            (note_id,),
        ).fetchone()
        return {"status": "success", "data": serialize_inbox_item(updated_row)}
    finally:
        conn.close()


@router.post("/items/{note_id}/analyze")
def start_inbox_analyze(note_id: str, body: Optional[ClipAnalyzeBody] = Body(default=None)):
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, title, inbox_kind, inbox_kinds_json FROM blogger_notes WHERE id = ? LIMIT 1",
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该灵感视频")
        raw_mode = (body.mode if body else "").strip()
        if raw_mode:
            target_mode = normalize_inbox_kind(raw_mode)
        else:
            raw_kinds = json.loads(row["inbox_kinds_json"] or "[]") if row["inbox_kinds_json"] else []
            src_kinds = raw_kinds if (isinstance(raw_kinds, list) and raw_kinds) else (row["inbox_kind"] or "idea")
            target_mode = pick_primary_analyze_mode(src_kinds) or "idea"
        if target_mode == "inbox":
            target_mode = "idea"
    finally:
        conn.close()

    job_id = f"inb_{uuid.uuid4().hex[:10]}"
    _set_job(
        job_id,
        status="running",
        step=f"准备拆解（{INBOX_KIND_LABELS.get(target_mode, target_mode)}）...",
        progress=8,
        note_id=note_id,
        mode=target_mode,
        result=None,
        error="",
    )

    def _worker() -> None:
        try:
            def _prog(msg: str, pct: int) -> None:
                _set_job(job_id, step=msg, progress=pct)

            res = analyze_inbox_clip(
                note_id=note_id,
                mode_override=target_mode,
                engine=body.engine if body else "auto",
                model=body.model if body else "",
                progress_cb=_prog,
            )
            _set_job(job_id, status="success", step="拆解完成", progress=100, result=res)
        except Exception as e:
            _set_job(job_id, status="failed", step="拆解失败", error=str(e))

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "mode": target_mode}


@router.get("/jobs/{job_id}")
def get_inbox_job(job_id: str):
    with _JOBS_LOCK:
        job = _INBOX_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"status": "success", "data": dict(job)}


@router.post("/items/{note_id}/push-topic")
def post_push_inbox_to_topic(note_id: str, body: ClipPushTopicBody):
    """结合目标选题库及其绑定的对标账号，将「好选题」单条灵感 AI 改写为新选题卡并推入选题库（后台异步任务）。"""
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT n.*, b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ? LIMIT 1
            """,
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该灵感视频")
        clip = serialize_inbox_item(row)
        if "topic" not in clip["inbox_kinds"]:
            raise HTTPException(status_code=400, detail="只有包含「好选题」类型的单条灵感才能推入选题库，请先编辑勾选「好选题」")
        acc = conn.execute("SELECT id, name FROM my_accounts WHERE id = ? LIMIT 1", (int(body.account_id),)).fetchone()
        if not acc:
            raise HTTPException(status_code=404, detail="未找到目标选题库")
        acc_name = str(acc["name"])
    finally:
        conn.close()

    job_id = f"ptp_{uuid.uuid4().hex[:10]}"
    _set_job(
        job_id,
        status="running",
        step=f"准备结合「{acc_name}」对标账号改写选题...",
        progress=12,
        note_id=note_id,
        mode="push_topic",
        result=None,
        error="",
    )

    def _worker() -> None:
        try:
            def _prog(msg: str, pct: int) -> None:
                _set_job(job_id, step=msg, progress=pct)

            res = push_inbox_clip_to_topic_library(
                note_id=note_id,
                account_id=int(body.account_id),
                extra_angle=body.extra_angle,
                engine=body.engine,
                model=body.model,
                progress_cb=_prog,
            )
            _set_job(job_id, status="success", step=f"已改写并推入「{res['account_name']}」", progress=100, result=res)
        except Exception as e:
            _set_job(job_id, status="failed", step="改写推入失败", error=str(e))

    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "success", "job_id": job_id, "account_name": acc_name}


@router.post("/items/{note_id}/save-to-details")
def post_save_inbox_to_details(note_id: str):
    init_db()
    conn = get_db_connection()
    try:
        data = save_inbox_analysis_to_material(conn, note_id)
        return {"status": "success", "data": data}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.post("/items/{note_id}/follow-author")
def post_follow_inbox_author(note_id: str):
    """顺手一键关注原作者，转正为长期监控对标博主（幂等去重）。"""
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, inbox_author_name, inbox_author_url FROM blogger_notes WHERE id = ? LIMIT 1",
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该灵感视频")
        author_url = str(row["inbox_author_url"] or "").strip()
        author_name = str(row["inbox_author_name"] or "").strip()
        if not author_url:
            raise HTTPException(status_code=400, detail="该视频缺少原作者主页链接，请先重新解析")

        ex = conn.execute("SELECT id, name FROM bloggers WHERE home_url = ? LIMIT 1", (author_url,)).fetchone()
        if ex:
            return {
                "status": "success",
                "already_exists": True,
                "message": f"作者「{ex['name']}」已在对标监控列表中",
                "data": {"id": int(ex["id"]), "name": str(ex["name"]), "home_url": author_url},
            }

        final_name = author_name or f"抖音博主_{note_id[-6:]}"
        # 防止同名冲突
        if conn.execute("SELECT id FROM bloggers WHERE name = ? LIMIT 1", (final_name,)).fetchone():
            final_name = f"{final_name}_{note_id[-4:]}"

        cur = conn.execute(
            """
            INSERT INTO bloggers (
                name, home_url, total_notes, video_count, normal_count,
                avg_likes, avg_collects, avg_comments,
                total_likes, total_collects, total_comments,
                is_transcribe, platform, name_verified,
                biji_browser_id, biji_topic_name, biji_sync_status, biji_sync_error
            ) VALUES (?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 'douyin', 1, '', '默认知识库', 'pending_upload', '由单条灵感库转正关注，待同步至得到')
            """,
            (final_name, author_url),
        )
        conn.commit()
        return {
            "status": "success",
            "already_exists": False,
            "message": f"已将「{final_name}」加入长期对标监控",
            "data": {"id": int(cur.lastrowid), "name": final_name, "home_url": author_url},
        }
    finally:
        conn.close()


@router.delete("/items/{note_id}")
def delete_inbox_item(note_id: str):
    init_db()
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT n.*, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ?
            """,
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该灵感视频")
        d = dict(row)
        if str(d.get("blogger_platform") or "") == "inbox":
            remove_inbox_video_files(d)
            conn.execute("DELETE FROM blogger_notes WHERE id = ?", (note_id,))
        else:
            # 属于真实对标博主的原作品：只移除灵感库标记，不误删原对标作品
            conn.execute(
                """
                UPDATE blogger_notes
                SET inbox_kind = '', inbox_kinds_json = '[]', custom_tags_json = '[]', user_note = '', inbox_analysis_json = '{}'
                WHERE id = ?
                """,
                (note_id,),
            )
        conn.commit()
        return {"status": "success"}
    finally:
        conn.close()

