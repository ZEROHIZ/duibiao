"""
web/backend/routers/recommendations.py
核心职责：提供「今日情报与推荐雷达」API 路由，连接推荐评分引擎、用户反馈学习闭环、一键拆母题/拉片与低频自动化托管控制。
主要接口：
- GET /api/recommendations/briefing: 获取指定日期与指定大类的精选早报（三栏格式）
- POST /api/recommendations/briefing/regenerate: 仅重刷指定大类的精选早报
- GET /api/recommendations/feed: 聚合对标作品、全网热点、X 海外情报并匹配已有母题/框架库，输出推荐流
- GET/PUT /api/recommendations/config: 读取与保存按大类隔离的配置与全局调度设置
- POST/DELETE /api/recommendations/feedback: 记录“有用 / 采纳 / 不感兴趣”反馈以实时调权，或清空历史偏好记忆
- POST /api/recommendations/ingest: 单条一键快拆母题+细节，或触发视频先拉片再连拆母题+细节
- POST /api/recommendations/auto-run: 手动立即触发一轮受每日配额保护的自动拆母题/拉片周期
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.recommender import (
        _auto_lock,
        build_recommendations,
        get_rec_config,
        ingest_recommendation_item,
        record_recommendation_feedback,
        run_auto_ingest_cycle,
        save_rec_config,
        start_recommendations_monitor,
    )
    from web.backend.services.daily_briefing import (
        clear_recent_domain_cache,
        get_all_domains_briefing,
        get_or_create_briefing,
        update_briefing_item_state,
    )
except ImportError:
    from database import get_db_connection, init_db
    from services.recommender import (
        _auto_lock,
        build_recommendations,
        get_rec_config,
        ingest_recommendation_item,
        record_recommendation_feedback,
        run_auto_ingest_cycle,
        save_rec_config,
        start_recommendations_monitor,
    )
    from services.daily_briefing import (
        clear_recent_domain_cache,
        get_all_domains_briefing,
        get_or_create_briefing,
        update_briefing_item_state,
    )

router = APIRouter(prefix="/api/recommendations", tags=["recommendations"])


class FeedbackBody(BaseModel):
    item_key: str
    source_type: str = ""
    action: str = Field(default="like", pattern="^(like|adopt|dismiss)$")
    meta: Dict[str, Any] = Field(default_factory=dict)


class IngestBody(BaseModel):
    item_type: str
    item_id: str
    action: str = "text_split"
    domain: str = "auto"
    engine: str = "auto"
    model: str = ""


class AutoRunBody(BaseModel):
    force_text: bool = False
    force_video: bool = False


class BriefingStateBody(BaseModel):
    brief_date: str = ""
    brief_item_id: str
    state: str = Field(default="pending", pattern="^(pending|starred|done|skipped)$")
    item_key: str = ""
    source_type: str = ""
    meta: Dict[str, Any] = Field(default_factory=dict)


class SendToTopicBody(BaseModel):
    account_id: int = 0
    title: str
    before_text: str = ""
    after_text: str = ""
    why_today: str = ""
    source_type: str = ""
    item_id: str = ""
    item_key: str = ""
    source_label: str = ""
    url: str = ""
    full_content: str = ""
    brief_date: str = ""
    brief_item_id: str = ""
    domain: str = ""


class ReclassifyCacheBody(BaseModel):
    days: int = Field(default=7, ge=0, le=365)
    domain: str = ""


@router.post("/reclassify-cache")
def reclassify_domain_cache(body: ReclassifyCacheBody = Body(default_factory=ReclassifyCacheBody)):
    """按需清理近 N 天（或指定赛道）AI 自动判类缓存，供新增/调整赛道后重新分流。"""
    init_db()
    conn = get_db_connection()
    try:
        cleared = clear_recent_domain_cache(conn, days=body.days, only_domain=body.domain)
        return {"status": "success", "data": {"cleared": cleared, "days": body.days, "domain": body.domain}}
    finally:
        conn.close()


@router.get("/binding-options")
def get_binding_options():
    """返回可选的对标博主、X List 与中央选题池，供每日早报右侧配置区做来源手动绑定与默认送稿目标。"""
    init_db()
    conn = get_db_connection()
    try:
        bloggers = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, COALESCE(category, '') AS category FROM bloggers WHERE COALESCE(LOWER(platform), '') != 'inbox' ORDER BY id ASC"
            ).fetchall()
        ]
        x_lists = [
            dict(r)
            for r in conn.execute(
                "SELECT list_id, name FROM x_lists WHERE COALESCE(enabled, 1) = 1 ORDER BY id ASC"
            ).fetchall()
        ]
        topic_accounts = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, COALESCE(account_mode, 'general') AS account_mode, COALESCE(category, '') AS category FROM my_accounts ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        ]
        return {
            "status": "success",
            "data": {
                "bloggers": bloggers,
                "x_lists": x_lists,
                "topic_accounts": topic_accounts,
            },
        }
    finally:
        conn.close()


@router.post("/send-to-topic")
def send_recommendation_to_topic(body: SendToTopicBody):
    """将早报 / 全网热点 / X 情报条目一键送入「中央选题与成稿库 (my_account_topics)」，立即可套博主口吻出稿。"""
    import json

    init_db()
    conn = get_db_connection()
    try:
        target_acc_id = int(body.account_id or 0)
        dom = (body.domain or "").strip().lower()
        if target_acc_id <= 0 and dom:
            rec_cfg = get_rec_config(conn)
            dcs = rec_cfg.get("domain_configs") if isinstance(rec_cfg.get("domain_configs"), dict) else {}
            target_acc_id = int((dcs.get(dom) or {}).get("default_topic_account_id") or 0)

        acc_row = None
        if target_acc_id > 0:
            acc_row = conn.execute("SELECT id, name, category FROM my_accounts WHERE id = ?", (target_acc_id,)).fetchone()
        if not acc_row:
            acc_row = conn.execute("SELECT id, name, category FROM my_accounts ORDER BY updated_at DESC, id DESC LIMIT 1").fetchone()
        if not acc_row:
            raise HTTPException(status_code=400, detail="请先在「选题与成稿库」新建至少 1 个选题池")

        acc_id = int(acc_row["id"])
        acc_name = str(acc_row["name"] or "选题池")
        clean_title = (body.title or "").strip()[:120]
        if not clean_title:
            raise HTTPException(status_code=400, detail="选题标题不能为空")

        st = (body.source_type or "").strip().lower()
        iid = str(body.item_id or "").strip()
        resolved_content = (body.full_content or "").strip()
        resolved_url = (body.url or "").strip()
        resolved_label = (body.source_label or "").strip()
        extra_metrics: Dict[str, Any] = {}

        if not resolved_content and iid:
            if st in ("note", "benchmark"):
                nr = conn.execute(
                    "SELECT n.title, n.desc, n.summary, n.likes, b.name AS blogger_name, b.avg_likes FROM blogger_notes n LEFT JOIN bloggers b ON b.id = n.blogger_id WHERE n.id = ?",
                    (iid,),
                ).fetchone()
                if nr:
                    resolved_content = str(nr["desc"] or nr["summary"] or nr["title"] or "").strip()
                    resolved_label = resolved_label or f"对标 · {nr['blogger_name'] or ''}"
                    extra_metrics["likes"] = int(nr["likes"] or 0)
                    avg_l = max(500, int(nr["avg_likes"] or 0))
                    extra_metrics["viral_ratio"] = round(extra_metrics["likes"] / avg_l, 2)
            elif st == "x":
                xr = conn.execute("SELECT author, author_name, url, text, text_zh, ai_summary, likes, bookmarks FROM x_tweets WHERE tweet_id = ?", (iid,)).fetchone()
                if xr:
                    resolved_content = "\n\n".join(x for x in [xr["ai_summary"], xr["text_zh"], xr["text"]] if x and str(x).strip())
                    resolved_url = resolved_url or str(xr["url"] or "")
                    resolved_label = resolved_label or f"X · @{xr['author'] or xr['author_name'] or 'X'}"
                    extra_metrics["likes"] = int(xr["likes"] or 0)
            elif st in ("trend", "trending"):
                try:
                    tr = conn.execute("SELECT title, source, hot_reason, graft_angle, keywords, url FROM trending_topics WHERE id = ?", (int(iid),)).fetchone()
                except Exception:
                    tr = None
                if tr:
                    resolved_content = "\n".join(x for x in [f"热点：{tr['title']}", f"热因：{tr['hot_reason']}" if tr["hot_reason"] else "", f"切口：{tr['graft_angle']}" if tr["graft_angle"] else ""] if x)
                    resolved_url = resolved_url or str(tr["url"] or "")
                    resolved_label = resolved_label or f"热点 · {tr['source'] or ''}"

        hook_parts = [x.strip() for x in [body.before_text, body.after_text] if x and x.strip()]
        hook_str = " → ".join(hook_parts) if hook_parts else clean_title
        editorial_brief = {
            "target_audience": str(acc_row["category"] or acc_name or "目标垂直受众"),
            "pain_point": (body.before_text or "").strip() or "传统做法效率低或信息存在盲区",
            "solution_value": (body.after_text or "").strip() or (resolved_content[:120] if resolved_content else clean_title),
            "why_this_topic": (body.why_today or "").strip() or "早报/热点筛选高信号选题",
            "interaction_trigger": "评论区引导实操反馈或提问领同款方案",
            "fresh_angle": f"借用{resolved_label or '一手情报'}直接拆解实操落地",
        }
        outline = [
            f"1. 痛点/反差开场：{editorial_brief['pain_point']}",
            f"2. 核心方案与真相：{editorial_brief['solution_value']}",
            "3. 实操细节与踩坑提醒：结合真实步骤/数字讲透怎么用",
        ]
        ref_notes = [
            {
                "note_id": iid or body.item_key or clean_title[:24],
                "source_type": st or "briefing",
                "blogger_name": resolved_label or "早报直推",
                "title": clean_title,
                "url": resolved_url,
                "full_content": resolved_content[:3600],
                "role": "早报/情报主素材",
                **extra_metrics,
            }
        ]
        mat_checks = {"has_all_core_materials": True, "missing_items": []}
        cur = conn.execute(
            """
            INSERT INTO my_account_topics (
                account_id, title, strategy_type, hook, outline_json, why_it_works,
                editorial_brief_json, ref_notes_json, ref_hotspot_id, ref_hotspot_title,
                material_checks_json, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)
            """,
            (
                acc_id,
                clean_title,
                "情报直转",
                hook_str,
                json.dumps(outline, ensure_ascii=False),
                editorial_brief["why_this_topic"],
                json.dumps(editorial_brief, ensure_ascii=False),
                json.dumps(ref_notes, ensure_ascii=False),
                iid if st in ("trend", "trending") else "",
                clean_title if st in ("trend", "trending") else "",
                json.dumps(mat_checks, ensure_ascii=False),
            ),
        )
        new_topic_id = int(cur.lastrowid)
        conn.commit()

        if body.brief_date and body.brief_item_id:
            try:
                update_briefing_item_state(
                    conn,
                    brief_date=body.brief_date,
                    brief_item_id=body.brief_item_id,
                    state="done",
                    item_key=body.item_key or (f"{st}:{iid}" if st and iid else ""),
                    source_type=st,
                    meta={"domain": dom, "topic_id": new_topic_id},
                )
            except KeyError:
                pass
        elif body.item_key or (st and iid):
            record_recommendation_feedback(
                conn,
                body.item_key or f"{st}:{iid}",
                st,
                "adopt",
                {"domain": dom, "topic_id": new_topic_id},
            )

        return {
            "status": "success",
            "data": {
                "topic_id": new_topic_id,
                "account_id": acc_id,
                "account_name": acc_name,
                "title": clean_title,
            },
        }
    finally:
        conn.close()


@router.get("/briefing/all")
def get_daily_briefing_overview(
    date: str = Query(default="", description="YYYY-MM-DD，留空则取今天"),
    story_window_days: int = Query(default=0, ge=0, le=90, description="故事剧情近 N 天滚动窗口（默认读取类目配置）"),
):
    init_db()
    conn = get_db_connection()
    try:
        data = get_all_domains_briefing(
            conn,
            brief_date=date or None,
            story_window_days=story_window_days,
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"加载早报总览失败: {e}")
    finally:
        conn.close()


@router.get("/briefing")
def get_daily_briefing(
    date: str = Query(default="", description="YYYY-MM-DD，留空则取今天"),
    domain: str = Query(default="", description="目标内容赛道，如 story / business / knowledge / commentary"),
    refresh: bool = Query(default=False, description="是否仅重新生成当前大类"),
    story_window_days: int = Query(default=0, ge=0, le=90, description="故事剧情近 N 天滚动窗口（默认读取类目配置）"),
):
    init_db()
    conn = get_db_connection()
    try:
        data = get_or_create_briefing(
            conn,
            brief_date=date or None,
            domain=domain,
            force_refresh=refresh,
            trigger="refresh" if refresh else "manual",
            story_window_days=story_window_days,
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"加载每日精选早报失败: {e}")
    finally:
        conn.close()


@router.post("/briefing/regenerate")
def regenerate_daily_briefing(
    date: str = Query(default=""),
    domain: str = Query(default=""),
    story_window_days: int = Query(default=0, ge=0, le=90),
):
    init_db()
    conn = get_db_connection()
    try:
        data = get_or_create_briefing(
            conn,
            brief_date=date or None,
            domain=domain,
            force_refresh=True,
            trigger="refresh",
            story_window_days=story_window_days,
        )
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"重新生成早报失败: {e}")
    finally:
        conn.close()


@router.post("/briefing/state")
def post_briefing_item_state(body: BriefingStateBody):
    init_db()
    conn = get_db_connection()
    try:
        data = update_briefing_item_state(
            conn,
            brief_date=body.brief_date,
            brief_item_id=body.brief_item_id,
            state=body.state,
            item_key=body.item_key,
            source_type=body.source_type,
            meta=body.meta,
        )
        return {"status": "success", "data": data}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@router.get("/feed")
def get_recommendations_feed(
    source: str = Query(default="all", description="all | stories | intel | combos"),
    limit: int = Query(default=30, ge=5, le=100),
    domain: str = Query(default="", description="可选大类过滤并应用该大类独立权重与半衰期"),
):
    init_db()
    conn = get_db_connection()
    try:
        data = build_recommendations(conn, source=source, limit=limit, domain=domain)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成推荐流失败: {e}")
    finally:
        conn.close()


@router.get("/config")
def get_recommendations_config():
    init_db()
    conn = get_db_connection()
    try:
        cfg = get_rec_config(conn)
        return {"status": "success", "data": cfg}
    finally:
        conn.close()


@router.put("/config")
def update_recommendations_config(updates: Dict[str, Any] = Body(...)):
    init_db()
    conn = get_db_connection()
    try:
        cfg = save_rec_config(conn, updates or {})
        return {"status": "success", "data": cfg}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"保存推荐配置失败: {e}")
    finally:
        conn.close()


@router.post("/feedback")
def post_recommendation_feedback(body: FeedbackBody):
    init_db()
    conn = get_db_connection()
    try:
        res = record_recommendation_feedback(
            conn,
            item_key=body.item_key,
            source_type=body.source_type,
            action=body.action,
            meta=body.meta,
        )
        return {"status": "success", "data": res}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"记录推荐反馈失败: {e}")
    finally:
        conn.close()


@router.delete("/feedback")
def clear_recommendation_feedback():
    init_db()
    conn = get_db_connection()
    try:
        cur = conn.execute("DELETE FROM recommendation_feedback")
        conn.commit()
        return {"status": "success", "data": {"deleted": cur.rowcount}}
    finally:
        conn.close()


@router.post("/ingest")
def post_recommendation_ingest(body: IngestBody):
    init_db()
    try:
        res = ingest_recommendation_item(
            item_type=body.item_type,
            item_id=body.item_id,
            action=body.action,
            domain=body.domain,
            engine=body.engine,
            model=body.model,
        )
        return {"status": "success", "data": res}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"一键拆解/拉片失败: {e}")


@router.post("/auto-run")
def trigger_recommendations_auto_run(body: Optional[AutoRunBody] = None):
    init_db()
    req = body or AutoRunBody()
    if _auto_lock.locked():
        return {"status": "success", "data": {"started": False, "running": True, "message": "后台自动拆解任务正在执行中，请稍候刷新。"}}

    def _runner():
        run_auto_ingest_cycle(force_text=req.force_text, force_video=req.force_video)

    threading.Thread(target=_runner, daemon=True).start()
    return {
        "status": "success",
        "data": {
            "started": True,
            "running": True,
            "message": "已在后台启动一轮自动拆解（可在任务日志查看进度，稍后自动更新推荐页）。",
        },
    }

