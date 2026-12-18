"""
web/backend/routers/x_lists.py
核心职责：X (Twitter) List 海外情报监控模块的 FastAPI 路由、推文入库 Upsert、素材库一键联动及后台定时调度守护线程。
主要接口：
1. GET/POST/PUT/DELETE /api/x-lists[/{list_id}]          监控 List 源管理
2. POST /api/x-lists/{list_id}/sync & /sync-all          手动异步采集（接入 task_runs 全链路日志）
3. GET/PUT /api/x-lists/schedule                         定时策略配置（支持每日固定时间点 daily_times / 按小时间隔 interval_hours）
4. GET /api/x-lists/auth/status                          检测 X 登录态与代理状态
5. POST /api/x-lists/auth/open-browser & /close-browser  Docker + noVNC 一键打开/保存关闭 X 登录浏览器
6. GET /api/x-lists/tweets                               推文多维筛选（干货/黑马/语种/去转推/时间窗/排序/关键词）
7. PATCH /api/x-lists/tweets/{tweet_id}/status           推文状态标记 (unread / starred / used / ignored)
8. POST /api/x-lists/tweets/{tweet_id}/to-material       一键转入故事框架与素材库 (story_materials)
9. start_x_list_sync_monitor()                           后台低频定时守护线程
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
import requests
from urllib.parse import urlparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

try:
    from web.backend.database import DB_PATH, init_db
    from web.backend.services.task_logger import create_task_run, finish_task_run
    from web.backend.services.config_store import read_config_dict, update_config_dict
except ImportError:
    from database import DB_PATH, init_db
    from services.task_logger import create_task_run, finish_task_run
    from services.config_store import read_config_dict, update_config_dict

from x_list_crawler import (
    DEFAULT_LIST_QUERY_ID,
    crawl_x_list,
    extract_list_id,
    normalize_list_url,
    save_x_credentials,
    x_login_manager,
)

CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")
META_FILE = os.path.join(ROOT_DIR, "data", "x_list_sync_meta.json")
LOG_DIR = os.path.join(ROOT_DIR, "data", "logs")
MAX_TWEETS_PER_LIST = 1000

DEFAULT_X_SCHEDULE = {
    "x_list_sync_enabled": True,
    "x_list_schedule_mode": "daily_times",  # daily_times | interval_hours
    "x_list_daily_times": ["08:30", "14:00", "21:00"],
    "x_list_interval_hours": 4,
    "x_list_stop_after_existing": 15,
    "x_list_query_id": DEFAULT_LIST_QUERY_ID,
    "x_list_page_count_min": 2,
    "x_list_page_count_max": 4,
    "x_list_ai_classify_enabled": False,
    "x_list_ai_classify_times": ["09:00", "21:30"],
    "x_list_ai_classify_rounds": 2,
    "x_list_ai_classify_batch_size": 20,
}

router = APIRouter(prefix="/api/x-lists", tags=["X Overseas Intelligence"])

_sync_lock = threading.Lock()
_is_syncing = False
_current_sync_list_id = ""
_monitor_started = False


class XListCreate(BaseModel):
    url: str = Field(..., description="X List URL 或纯数字 list_id")
    name: str = Field(..., description="自定义名称")
    category: str = ""
    lang_filter: str = "all"
    max_scrolls: int = 6
    enabled: bool = True


class XListUpdate(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    lang_filter: Optional[str] = None
    max_scrolls: Optional[int] = None
    enabled: Optional[bool] = None


class XScheduleUpdate(BaseModel):
    x_list_sync_enabled: bool = True
    x_list_schedule_mode: str = "daily_times"
    x_list_daily_times: List[str] = Field(default_factory=lambda: ["08:30", "14:00", "21:00"])
    x_list_interval_hours: int = 4
    x_list_stop_after_existing: int = 15
    x_list_query_id: str = DEFAULT_LIST_QUERY_ID
    x_list_page_count_min: int = 2
    x_list_page_count_max: int = 4
    x_list_ai_classify_enabled: bool = False
    x_list_ai_classify_times: List[str] = Field(default_factory=lambda: ["09:00", "21:30"])
    x_list_ai_classify_rounds: int = 2
    x_list_ai_classify_batch_size: int = 20


class XCredentialsUpdate(BaseModel):
    auth_token: str = Field(..., description="X Cookie auth_token")
    ct0: str = Field(..., description="X Cookie ct0")


class XTweetStatusUpdate(BaseModel):
    status: str = Field(..., description="unread | starred | used | ignored")


class XBatchTranslateRequest(BaseModel):
    tweet_ids: List[str] = Field(default_factory=list)


class XAIClassifyRequest(BaseModel):
    list_id: str = "all"
    days: int = 7
    signal: str = "signal_any"
    limit: int = 20
    force: bool = False


AI_CATEGORY_LABELS = {
    "skill": "可做 Skill",
    "tutorial": "实操教程",
    "business": "商业案例",
    "trend": "观点趋势",
    "skip": "纯资讯跳过",
}


ALLOWED_MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com", "ton.twimg.com", "abs.twimg.com"}


def _requests_proxies() -> Optional[Dict[str, str]]:
    proxy_url = _get_proxy_url()
    if not proxy_url:
        return None
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    return {"http": proxy_url, "https": proxy_url}


def _translate_text_to_zh(text: str) -> str:
    """使用 Google 免费翻译接口将外文推文翻译为简体中文（自动复用系统 proxy_url）。"""
    clean = (text or "").strip()
    if not clean:
        return ""
    # 去掉末尾纯 t.co 链接以免干扰翻译语序
    url = "https://translate.googleapis.com/translate_a/single"
    params = {
        "client": "gtx",
        "sl": "auto",
        "tl": "zh-CN",
        "dt": "t",
        "q": clean[:4500],
    }
    resp = requests.get(
        url,
        params=params,
        proxies=_requests_proxies(),
        timeout=15,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        return ""
    parts = [seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]]
    return "".join(parts).strip()


def _db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _load_config() -> dict:
    return read_config_dict(CONFIG_PATH, raise_on_corrupt=False)


def _save_config_updates(updates: dict) -> dict:
    return update_config_dict(CONFIG_PATH, updates)


def _get_proxy_url() -> str:
    return str(_load_config().get("proxy_url") or "").strip()


def _normalize_daily_times(raw_times: Any) -> List[str]:
    if isinstance(raw_times, str):
        parts = [p.strip() for p in re.split(r"[,，\s]+", raw_times) if p.strip()]
    elif isinstance(raw_times, list):
        parts = [str(p).strip() for p in raw_times if str(p).strip()]
    else:
        parts = []
    valid = []
    for item in parts:
        m = re.match(r"^(\d{1,2}):(\d{2})$", item)
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            fmt = f"{hh:02d}:{mm:02d}"
            if fmt not in valid:
                valid.append(fmt)
    return sorted(valid) or ["08:30", "14:00", "21:00"]


def _get_schedule_settings() -> Dict[str, Any]:
    cfg = _load_config()
    mode = str(cfg.get("x_list_schedule_mode") or DEFAULT_X_SCHEDULE["x_list_schedule_mode"]).strip()
    if mode not in ("daily_times", "interval_hours"):
        mode = "daily_times"
    try:
        interval_hours = max(1, min(24, int(cfg.get("x_list_interval_hours", 4))))
    except Exception:
        interval_hours = 4
    try:
        stop_after = max(0, min(100, int(cfg.get("x_list_stop_after_existing", 15))))
    except Exception:
        stop_after = 15
    try:
        p_min = max(1, min(30, int(cfg.get("x_list_page_count_min", 2))))
    except Exception:
        p_min = 2
    try:
        p_max = max(p_min, min(30, int(cfg.get("x_list_page_count_max", 4))))
    except Exception:
        p_max = max(p_min, 4)
    query_id = str(cfg.get("x_list_query_id") or DEFAULT_LIST_QUERY_ID).strip() or DEFAULT_LIST_QUERY_ID
    try:
        ai_rounds = max(1, min(10, int(cfg.get("x_list_ai_classify_rounds", 2))))
    except Exception:
        ai_rounds = 2
    try:
        ai_batch = max(5, min(50, int(cfg.get("x_list_ai_classify_batch_size", 20))))
    except Exception:
        ai_batch = 20
    return {
        "x_list_sync_enabled": bool(cfg.get("x_list_sync_enabled", True)),
        "x_list_schedule_mode": mode,
        "x_list_daily_times": _normalize_daily_times(cfg.get("x_list_daily_times", DEFAULT_X_SCHEDULE["x_list_daily_times"])),
        "x_list_interval_hours": interval_hours,
        "x_list_stop_after_existing": stop_after,
        "x_list_query_id": query_id,
        "x_list_page_count_min": p_min,
        "x_list_page_count_max": p_max,
        "x_list_ai_classify_enabled": bool(cfg.get("x_list_ai_classify_enabled", False)),
        "x_list_ai_classify_times": _normalize_daily_times(cfg.get("x_list_ai_classify_times", DEFAULT_X_SCHEDULE["x_list_ai_classify_times"])),
        "x_list_ai_classify_rounds": ai_rounds,
        "x_list_ai_classify_batch_size": ai_batch,
    }


def _load_sync_meta() -> dict:
    if os.path.exists(META_FILE):
        try:
            with open(META_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _save_sync_meta(updates: dict):
    meta = _load_sync_meta()
    meta.update(updates)
    os.makedirs(os.path.dirname(META_FILE), exist_ok=True)
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def _upsert_tweets_for_list(list_id: str, tweets: List[Dict[str, Any]]) -> Dict[str, int]:
    """将采集到的推文 Upsert 进 x_tweets 并写入 x_list_tweets，返回新增/更新计数。"""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_count = 0
    updated_count = 0
    conn = _db_conn()
    try:
        cur = conn.cursor()
        for tw in tweets:
            tid = str(tw.get("tweet_id") or "").strip()
            if not tid:
                continue
            exists = cur.execute("SELECT 1 FROM x_tweets WHERE tweet_id = ?", (tid,)).fetchone()
            media_json = json.dumps(tw.get("media") or [], ensure_ascii=False)
            if exists:
                updated_count += 1
                cur.execute(
                    """
                    UPDATE x_tweets
                    SET url = ?, author = ?, author_name = ?, followers = ?, is_blue_verified = ?,
                        lang = ?, is_retweet = ?, created_at_raw = ?, published_at = ?, text = ?,
                        views = ?, likes = ?, bookmarks = ?, retweets = ?, replies = ?, quotes = ?,
                        bookmark_ratio = ?, viral_ratio = ?, media_json = ?, signal_tag = ?,
                        last_synced_at = ?
                    WHERE tweet_id = ?
                    """,
                    (
                        tw.get("url", ""),
                        tw.get("author", ""),
                        tw.get("author_name", ""),
                        int(tw.get("followers") or 0),
                        1 if tw.get("is_blue_verified") else 0,
                        tw.get("lang", ""),
                        1 if tw.get("is_retweet") else 0,
                        tw.get("created_at", ""),
                        tw.get("published_at", ""),
                        tw.get("text", ""),
                        int(tw.get("views") or 0),
                        int(tw.get("likes") or 0),
                        int(tw.get("bookmarks") or 0),
                        int(tw.get("retweets") or 0),
                        int(tw.get("replies") or 0),
                        int(tw.get("quotes") or 0),
                        float(tw.get("bookmark_ratio") or 0.0),
                        float(tw.get("viral_ratio") or 0.0),
                        media_json,
                        tw.get("signal_tag", "normal"),
                        now_iso,
                        tid,
                    ),
                )
            else:
                new_count += 1
                cur.execute(
                    """
                    INSERT INTO x_tweets (
                        tweet_id, url, author, author_name, followers, is_blue_verified,
                        lang, is_retweet, created_at_raw, published_at, text,
                        views, likes, bookmarks, retweets, replies, quotes,
                        bookmark_ratio, viral_ratio, media_json, signal_tag,
                        status, material_id, first_seen_at, last_synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unread', 0, ?, ?)
                    """,
                    (
                        tid,
                        tw.get("url", ""),
                        tw.get("author", ""),
                        tw.get("author_name", ""),
                        int(tw.get("followers") or 0),
                        1 if tw.get("is_blue_verified") else 0,
                        tw.get("lang", ""),
                        1 if tw.get("is_retweet") else 0,
                        tw.get("created_at", ""),
                        tw.get("published_at", ""),
                        tw.get("text", ""),
                        int(tw.get("views") or 0),
                        int(tw.get("likes") or 0),
                        int(tw.get("bookmarks") or 0),
                        int(tw.get("retweets") or 0),
                        int(tw.get("replies") or 0),
                        int(tw.get("quotes") or 0),
                        float(tw.get("bookmark_ratio") or 0.0),
                        float(tw.get("viral_ratio") or 0.0),
                        media_json,
                        tw.get("signal_tag", "normal"),
                        now_iso,
                        now_iso,
                    ),
                )

            cur.execute(
                """
                INSERT INTO x_list_tweets (list_id, tweet_id, synced_at)
                VALUES (?, ?, ?)
                ON CONFLICT(list_id, tweet_id) DO UPDATE SET synced_at = excluded.synced_at
                """,
                (list_id, tid, now_iso),
            )

        # 每个 List 最多保留最新 MAX_TWEETS_PER_LIST (1000) 条，防止长期堆积；优先保留已标星/已转素材的推文
        pruned_count = _prune_list_tweets_in_tx(cur, list_id, MAX_TWEETS_PER_LIST)
        conn.commit()
    finally:
        conn.close()
    return {"new_count": new_count, "updated_count": updated_count, "pruned_count": pruned_count}


def _prune_list_tweets_in_tx(cur: sqlite3.Cursor, list_id: str, max_keep: int = MAX_TWEETS_PER_LIST) -> int:
    """在当前事务中裁剪单个 List 超出上限的历史推文映射，并清理不再被任何 List 引用的孤儿推文（保护 starred/used）。"""
    total = cur.execute("SELECT COUNT(*) FROM x_list_tweets WHERE list_id = ?", (list_id,)).fetchone()[0]
    if total <= max_keep:
        return 0

    overflow = total - max_keep
    # 优先淘汰普通/已忽略且发布时间最早的推文；已标星 (starred) 与已转素材 (used) 放在最后才会被淘汰
    victim_rows = cur.execute(
        """
        SELECT m.tweet_id
        FROM x_list_tweets m
        LEFT JOIN x_tweets t ON m.tweet_id = t.tweet_id
        WHERE m.list_id = ?
        ORDER BY
            CASE WHEN t.status IN ('starred', 'used') THEN 1 ELSE 0 END ASC,
            COALESCE(NULLIF(t.published_at, ''), t.first_seen_at, m.synced_at) ASC
        LIMIT ?
        """,
        (list_id, overflow),
    ).fetchall()
    victim_ids = [r[0] for r in victim_rows]
    if not victim_ids:
        return 0

    placeholders = ",".join("?" for _ in victim_ids)
    cur.execute(
        f"DELETE FROM x_list_tweets WHERE list_id = ? AND tweet_id IN ({placeholders})",
        [list_id, *victim_ids],
    )
    # 清理已不再属于任何 List 且未被标星/使用的孤儿推文，真正释放 SQLite 体积
    cur.execute(
        """
        DELETE FROM x_tweets
        WHERE status NOT IN ('starred', 'used')
          AND tweet_id NOT IN (SELECT DISTINCT tweet_id FROM x_list_tweets)
        """
    )
    return len(victim_ids)


def _sync_single_list_sync(list_id: str, trigger: str = "manual") -> Dict[str, Any]:
    """同步单个 X List（阻塞执行，由后台线程调用并写入 task_runs）。"""
    global _is_syncing, _current_sync_list_id

    conn = _db_conn()
    try:
        row = conn.execute("SELECT * FROM x_lists WHERE list_id = ?", (list_id,)).fetchone()
        if not row:
            return {"ok": False, "error": f"List {list_id} 不存在"}
        list_row = dict(row)
        existing_rows = conn.execute(
            "SELECT tweet_id FROM x_list_tweets WHERE list_id = ?", (list_id,)
        ).fetchall()
        existing_ids = {r["tweet_id"] for r in existing_rows}
    finally:
        conn.close()

    os.makedirs(LOG_DIR, exist_ok=True)
    ts_slug = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(LOG_DIR, f"x_list_{list_id}_{ts_slug}.log")
    run_id = create_task_run(
        category="crawl",
        task_type="x_list_sync",
        task_label=f"X List 采集 ({trigger})",
        target_name=f"{list_row['name']} ({list_id})",
        engine="x_protocol",
        input_data={"list_id": list_id, "url": list_row["url"]},
        log_path=log_path,
    )

    def _append_log(msg: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(line + "\n")
        except Exception:
            pass

    start_ts = time.time()
    cfg = _load_config()
    sched = _get_schedule_settings()
    proxy_url = str(cfg.get("proxy_url") or "").strip()

    with _sync_lock:
        _is_syncing = True
        _current_sync_list_id = list_id
        conn = _db_conn()
        try:
            conn.execute("UPDATE x_lists SET last_status = 'running', last_error = '' WHERE list_id = ?", (list_id,))
            conn.commit()
        finally:
            conn.close()

        try:
            result = crawl_x_list(
                list_url_or_id=list_row["url"],
                proxy_url=proxy_url,
                page_count_min=sched["x_list_page_count_min"],
                page_count_max=sched["x_list_page_count_max"],
                query_id=sched["x_list_query_id"],
                existing_ids=existing_ids,
                stop_after_existing=sched["x_list_stop_after_existing"],
                log_func=_append_log,
            )
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            if result.get("ok"):
                counts = _upsert_tweets_for_list(list_id, result.get("tweets") or [])
                prune_note = f"，清理超限旧推文 {counts['pruned_count']} 条" if counts.get("pruned_count") else ""
                summary = (
                    f"采集完成：拦截 {result.get('responses_captured', 0)} 包，"
                    f"新增 {counts['new_count']} 条，刷新 {counts['updated_count']} 条{prune_note}"
                )
                _append_log(f"✅ {summary}")
                conn = _db_conn()
                try:
                    conn.execute(
                        "UPDATE x_lists SET last_synced_at = ?, last_status = 'ok', last_error = '' WHERE list_id = ?",
                        (now_iso, list_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
                finish_task_run(
                    run_id,
                    status="success",
                    summary=summary,
                    output_data={**counts, "responses": result.get("responses_captured", 0)},
                    started_ts=start_ts,
                )
                return {"ok": True, "run_id": run_id, "summary": summary, **counts}

            err_status = result.get("status") or "error"
            err_msg = result.get("error") or "未知采集错误"
            # 去掉超长 features=%7B...%7D 参数，避免前端列表报错信息过长
            clean_ui_err = re.sub(r"&features=[^)\s]+", "&features=...", err_msg)[:280]
            partial_tweets = result.get("tweets") or []
            if partial_tweets:
                p_counts = _upsert_tweets_for_list(list_id, partial_tweets)
                _append_log(f"💾 失败前已保存部分推文：新增 {p_counts['new_count']} 条，刷新 {p_counts['updated_count']} 条")
            _append_log(f"❌ 同步失败 ({err_status}): {err_msg}")
            conn = _db_conn()
            try:
                conn.execute(
                    "UPDATE x_lists SET last_status = ?, last_error = ? WHERE list_id = ?",
                    (err_status, clean_ui_err, list_id),
                )
                conn.commit()
            finally:
                conn.close()
            finish_task_run(
                run_id,
                status="failed",
                summary=f"同步失败 ({err_status})",
                error_msg=err_msg,
                started_ts=start_ts,
            )
            return {"ok": False, "run_id": run_id, "status": err_status, "error": err_msg}
        except Exception as exc:
            err_msg = f"同步线程异常: {exc}"
            _append_log(f"❌ {err_msg}")
            finish_task_run(
                run_id,
                status="failed",
                summary="同步异常中断",
                error_msg=err_msg,
                started_ts=start_ts,
            )
            return {"ok": False, "run_id": run_id, "status": "error", "error": err_msg}
        finally:
            _is_syncing = False
            _current_sync_list_id = ""


def _sync_all_enabled_lists(trigger: str = "manual"):
    conn = _db_conn()
    try:
        rows = conn.execute("SELECT list_id FROM x_lists WHERE enabled = 1 ORDER BY id ASC").fetchall()
        list_ids = [r["list_id"] for r in rows]
    finally:
        conn.close()

    for lid in list_ids:
        res = _sync_single_list_sync(lid, trigger=trigger)
        if res.get("status") == "auth_required":
            # 登录态已失效时停止后续 List，避免重复撞登录墙
            break
        time.sleep(2.0)

    _save_sync_meta({
        "last_batch_sync_ts": time.time(),
        "last_batch_sync_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_trigger": trigger,
    })


# ---------------- FastAPI 路由 ----------------


@router.get("")
def get_x_lists():
    """获取所有监控中的 X List、统计数据、登录状态与定时策略。"""
    conn = _db_conn()
    try:
        rows = conn.execute(
            """
            SELECT l.*,
                   COUNT(DISTINCT m.tweet_id) AS tweet_count,
                   SUM(CASE WHEN t.signal_tag IN ('dry_goods', 'dark_horse', 'both') THEN 1 ELSE 0 END) AS signal_count
            FROM x_lists l
            LEFT JOIN x_list_tweets m ON l.list_id = m.list_id
            LEFT JOIN x_tweets t ON m.tweet_id = t.tweet_id
            GROUP BY l.id
            ORDER BY l.id DESC
            """
        ).fetchall()
        lists = [dict(r) for r in rows]

        totals_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_tweets,
                SUM(CASE WHEN signal_tag IN ('dry_goods', 'both') THEN 1 ELSE 0 END) AS dry_goods_count,
                SUM(CASE WHEN signal_tag IN ('dark_horse', 'both') THEN 1 ELSE 0 END) AS dark_horse_count,
                SUM(CASE WHEN status = 'starred' THEN 1 ELSE 0 END) AS starred_count
            FROM x_tweets
            """
        ).fetchone()
        totals = {k: int(totals_row[k] or 0) for k in totals_row.keys()} if totals_row else {}
    finally:
        conn.close()

    proxy_url = _get_proxy_url()
    return {
        "lists": lists,
        "stats": totals,
        "auth": x_login_manager.get_status(),
        "proxy_configured": bool(proxy_url),
        "proxy_preview": proxy_url,
        "schedule": _get_schedule_settings(),
        "sync_state": {
            "is_syncing": _is_syncing,
            "current_list_id": _current_sync_list_id,
            **_load_sync_meta(),
        },
    }


@router.post("")
def create_x_list(body: XListCreate):
    list_id = extract_list_id(body.url)
    norm_url = normalize_list_url(body.url)
    if not list_id or not norm_url:
        raise HTTPException(status_code=400, detail="无效的 X List URL 或 ID，示例：https://x.com/i/lists/1831323011984834737")

    name = (body.name or "").strip() or f"X List {list_id}"
    max_scrolls = max(1, min(30, int(body.max_scrolls or 6)))
    conn = _db_conn()
    try:
        conn.execute(
            """
            INSERT INTO x_lists (list_id, name, url, category, lang_filter, max_scrolls, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                list_id,
                name,
                norm_url,
                (body.category or "").strip(),
                (body.lang_filter or "all").strip(),
                max_scrolls,
                1 if body.enabled else 0,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM x_lists WHERE list_id = ?", (list_id,)).fetchone()
        return {"ok": True, "item": dict(row)}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"List {list_id} 已存在，请勿重复添加。")
    finally:
        conn.close()


@router.get("/schedule")
def get_schedule():
    return {"ok": True, "schedule": _get_schedule_settings(), "meta": _load_sync_meta()}


@router.put("/schedule")
def update_schedule(body: XScheduleUpdate):
    mode = body.x_list_schedule_mode if body.x_list_schedule_mode in ("daily_times", "interval_hours") else "daily_times"
    p_min = max(1, min(30, int(body.x_list_page_count_min or 2)))
    p_max = max(p_min, min(30, int(body.x_list_page_count_max or p_min)))
    query_id = (body.x_list_query_id or DEFAULT_LIST_QUERY_ID).strip() or DEFAULT_LIST_QUERY_ID
    ai_rounds = max(1, min(10, int(body.x_list_ai_classify_rounds or 2)))
    ai_batch = max(5, min(50, int(body.x_list_ai_classify_batch_size or 20)))
    updates = {
        "x_list_sync_enabled": bool(body.x_list_sync_enabled),
        "x_list_schedule_mode": mode,
        "x_list_daily_times": _normalize_daily_times(body.x_list_daily_times),
        "x_list_interval_hours": max(1, min(24, int(body.x_list_interval_hours or 4))),
        "x_list_stop_after_existing": max(0, min(100, int(body.x_list_stop_after_existing or 15))),
        "x_list_query_id": query_id,
        "x_list_page_count_min": p_min,
        "x_list_page_count_max": p_max,
        "x_list_ai_classify_enabled": bool(body.x_list_ai_classify_enabled),
        "x_list_ai_classify_times": _normalize_daily_times(body.x_list_ai_classify_times),
        "x_list_ai_classify_rounds": ai_rounds,
        "x_list_ai_classify_batch_size": ai_batch,
    }
    _save_config_updates(updates)
    return {"ok": True, "schedule": _get_schedule_settings()}


@router.post("/auth/credentials")
def save_auth_credentials(body: XCredentialsUpdate):
    """手动保存 X 协议凭证（auth_token + ct0），免开浏览器即可直接采集。"""
    try:
        res = save_x_credentials(body.auth_token, body.ct0)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**res, "message": "X 协议凭证已保存！可直接点击同步。", "auth": x_login_manager.get_status()}


@router.put("/{list_id}")
def update_x_list(list_id: str, body: XListUpdate):
    conn = _db_conn()
    try:
        row = conn.execute("SELECT * FROM x_lists WHERE list_id = ?", (list_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="List 不存在")
        cur_data = dict(row)
        name = body.name.strip() if body.name is not None and body.name.strip() else cur_data["name"]
        category = body.category.strip() if body.category is not None else cur_data["category"]
        lang_filter = body.lang_filter.strip() if body.lang_filter is not None else cur_data["lang_filter"]
        max_scrolls = (
            max(1, min(30, int(body.max_scrolls)))
            if body.max_scrolls is not None
            else int(cur_data["max_scrolls"] or 6)
        )
        enabled = (1 if body.enabled else 0) if body.enabled is not None else int(cur_data["enabled"] or 0)
        conn.execute(
            """
            UPDATE x_lists
            SET name = ?, category = ?, lang_filter = ?, max_scrolls = ?, enabled = ?
            WHERE list_id = ?
            """,
            (name, category, lang_filter, max_scrolls, enabled, list_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM x_lists WHERE list_id = ?", (list_id,)).fetchone()
        return {"ok": True, "item": dict(updated)}
    finally:
        conn.close()


@router.delete("/{list_id}")
def delete_x_list(list_id: str):
    conn = _db_conn()
    try:
        conn.execute("DELETE FROM x_list_tweets WHERE list_id = ?", (list_id,))
        res = conn.execute("DELETE FROM x_lists WHERE list_id = ?", (list_id,))
        conn.commit()
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="List 不存在")
        return {"ok": True, "deleted_list_id": list_id}
    finally:
        conn.close()


@router.post("/sync-all")
def trigger_sync_all():
    if _is_syncing:
        return {"ok": True, "status": "already_running", "message": f"正在同步 List {_current_sync_list_id}，请稍候。"}
    if x_login_manager.is_running():
        x_login_manager.close_browser()

    t = threading.Thread(target=_sync_all_enabled_lists, args=("manual_all",), daemon=True, name="x-list-sync-all")
    t.start()
    return {"ok": True, "status": "started", "message": "已自动保存登录态并启动全量 X List 后台同步，可在任务日志查看进度。"}


@router.post("/{list_id}/sync")
def trigger_sync_one(list_id: str):
    if _is_syncing:
        return {"ok": True, "status": "already_running", "message": f"正在同步 List {_current_sync_list_id}，请稍候。"}
    if x_login_manager.is_running():
        x_login_manager.close_browser()

    conn = _db_conn()
    try:
        exists = conn.execute("SELECT 1 FROM x_lists WHERE list_id = ?", (list_id,)).fetchone()
    finally:
        conn.close()
    if not exists:
        raise HTTPException(status_code=404, detail="List 不存在")

    t = threading.Thread(target=_sync_single_list_sync, args=(list_id, "manual"), daemon=True, name=f"x-list-sync-{list_id}")
    t.start()
    return {"ok": True, "status": "started", "list_id": list_id, "message": "已开始后台同步，请稍候刷新查看结果。"}


@router.get("/auth/status")
def get_auth_status():
    proxy_url = _get_proxy_url()
    return {
        "ok": True,
        "auth": x_login_manager.get_status(),
        "proxy_configured": bool(proxy_url),
        "proxy_preview": proxy_url,
    }


@router.post("/auth/open-browser")
def open_auth_browser():
    if _is_syncing:
        raise HTTPException(status_code=409, detail="当前有 X List 同步任务正在运行，请等待结束后再打开登录浏览器。")
    proxy_url = _get_proxy_url()
    res = x_login_manager.open_browser(proxy_url=proxy_url)
    return {**res, "auth": x_login_manager.get_status()}


@router.post("/auth/close-browser")
def close_auth_browser():
    res = x_login_manager.close_browser()
    return {**res, "auth": x_login_manager.get_status()}


@router.get("/tweets")
def list_x_tweets(
    list_id: str = Query("", description="按 List 过滤"),
    signal: str = Query("all", description="all | dry_goods | dark_horse | signal_any"),
    ai_category: str = Query("all", description="all | recommended | skill | tutorial | business | trend | unclassified"),
    lang: str = Query("all", description="all | en | zh | ja"),
    hide_retweets: bool = Query(True, description="是否过滤纯转推"),
    status: str = Query("active", description="active(隐藏ignored) | all | unread | starred | used | ignored"),
    days: int = Query(7, description="近 N 天，0 表示不限"),
    sort: str = Query("published_at", description="published_at | bookmark_ratio | viral_ratio | bookmarks | views"),
    q: str = Query("", description="正文或作者关键词搜索"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=5, le=100),
):
    where_clauses = []
    params: List[Any] = []
    join_sql = ""

    if list_id and list_id != "all":
        join_sql = "INNER JOIN x_list_tweets m ON t.tweet_id = m.tweet_id"
        where_clauses.append("m.list_id = ?")
        params.append(list_id)

    if signal == "dry_goods":
        where_clauses.append("t.signal_tag IN ('dry_goods', 'both')")
    elif signal == "dark_horse":
        where_clauses.append("t.signal_tag IN ('dark_horse', 'both')")
    elif signal == "signal_any":
        where_clauses.append("t.signal_tag IN ('dry_goods', 'dark_horse', 'both')")

    if ai_category == "recommended":
        where_clauses.append("t.ai_category IN ('skill', 'tutorial', 'business', 'trend')")
    elif ai_category == "unclassified":
        where_clauses.append("(t.ai_category IS NULL OR t.ai_category = '')")
    elif ai_category in ("skill", "tutorial", "business", "trend", "skip"):
        where_clauses.append("t.ai_category = ?")
        params.append(ai_category)

    if lang and lang != "all":
        where_clauses.append("t.lang = ?")
        params.append(lang)

    if hide_retweets:
        where_clauses.append("t.is_retweet = 0")

    if status == "active":
        where_clauses.append("t.status != 'ignored'")
    elif status and status != "all":
        where_clauses.append("t.status = ?")
        params.append(status)

    if days and days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where_clauses.append("(t.published_at >= ? OR (t.published_at = '' AND t.first_seen_at >= ?))")
        params.extend([cutoff, cutoff])

    if q and q.strip():
        like_q = f"%{q.strip()}%"
        where_clauses.append("(t.text LIKE ? OR t.author LIKE ? OR t.author_name LIKE ?)")
        params.extend([like_q, like_q, like_q])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sort_map = {
        "published_at": "COALESCE(NULLIF(t.published_at, ''), t.first_seen_at) DESC",
        "bookmark_ratio": "t.bookmark_ratio DESC, t.bookmarks DESC",
        "viral_ratio": "t.viral_ratio DESC, t.views DESC",
        "bookmarks": "t.bookmarks DESC, t.bookmark_ratio DESC",
        "views": "t.views DESC",
    }
    order_sql = sort_map.get(sort, sort_map["published_at"])
    offset = (page - 1) * page_size

    conn = _db_conn()
    try:
        total = conn.execute(
            f"SELECT COUNT(DISTINCT t.tweet_id) AS cnt FROM x_tweets t {join_sql} {where_sql}",
            params,
        ).fetchone()["cnt"]

        rows = conn.execute(
            f"""
            SELECT DISTINCT t.*
            FROM x_tweets t
            {join_sql}
            {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()

        items = []
        for r in rows:
            item = dict(r)
            try:
                item["media"] = json.loads(item.get("media_json") or "[]")
            except Exception:
                item["media"] = []
            item["is_blue_verified"] = bool(item.get("is_blue_verified"))
            item["is_retweet"] = bool(item.get("is_retweet"))
            items.append(item)
    finally:
        conn.close()

    return {
        "items": items,
        "total": int(total or 0),
        "page": page,
        "page_size": page_size,
        "has_more": offset + len(items) < int(total or 0),
    }


@router.patch("/tweets/{tweet_id}/status")
def update_tweet_status(tweet_id: str, body: XTweetStatusUpdate):
    if body.status not in ("unread", "starred", "used", "ignored"):
        raise HTTPException(status_code=400, detail="status 必须为 unread / starred / used / ignored")
    conn = _db_conn()
    try:
        res = conn.execute("UPDATE x_tweets SET status = ? WHERE tweet_id = ?", (body.status, tweet_id))
        conn.commit()
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="推文不存在")
        return {"ok": True, "tweet_id": tweet_id, "status": body.status}
    finally:
        conn.close()


@router.post("/tweets/{tweet_id}/to-material")
def send_tweet_to_story_material(tweet_id: str):
    """一键将高信号推文转入「故事框架与素材」库 (story_materials)。"""
    conn = _db_conn()
    try:
        row = conn.execute("SELECT * FROM x_tweets WHERE tweet_id = ?", (tweet_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="推文不存在")
        tw = dict(row)

        if int(tw.get("material_id") or 0) > 0:
            mat = conn.execute("SELECT id, title FROM story_materials WHERE id = ?", (tw["material_id"],)).fetchone()
            if mat:
                return {
                    "ok": True,
                    "already_exists": True,
                    "material_id": mat["id"],
                    "title": mat["title"],
                    "message": "该推文此前已转入故事素材库。",
                }

        text = (tw.get("text") or "").strip()
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        title = (first_line[:42] + ("…" if len(first_line) > 42 else "")) or f"@{tw.get('author') or 'X'} 情报素材"

        signal_label_map = {
            "both": "干货+黑马双料",
            "dry_goods": "高收藏干货",
            "dark_horse": "小号黑马",
            "normal": "X情报",
        }
        sig_label = signal_label_map.get(tw.get("signal_tag") or "normal", "X情报")
        tags = ["X海外情报", sig_label]
        if tw.get("lang"):
            tags.append(str(tw["lang"]).upper())
        if tw.get("author"):
            tags.append(f"@{tw['author']}")

        summary = (
            f"@{tw.get('author') or 'unknown'}（粉丝 {tw.get('followers', 0):,}）"
            f" | 曝光 {tw.get('views', 0):,} / 收藏 {tw.get('bookmarks', 0):,} / 点赞 {tw.get('likes', 0):,}"
            f" | 收藏比 {tw.get('bookmark_ratio', 0):.2f} / 爆文倍 {tw.get('viral_ratio', 0):.1f}x"
        )

        media_lines = []
        try:
            for m in json.loads(tw.get("media_json") or "[]"):
                if m.get("url"):
                    media_lines.append(f"- [{m.get('type', 'media')}] {m['url']}")
        except Exception:
            pass
        content_body = text
        if (tw.get("text_zh") or "").strip():
            content_body += "\n\n【中文译文】\n" + tw["text_zh"].strip()
        if media_lines:
            content_body += "\n\n【附带媒体】\n" + "\n".join(media_lines)

        # 确定真实所属大类：优先看该推文所属 List 在推荐配置中的手动绑定，其次查缓存，最后默认 knowledge（严禁污染 story 库）
        target_domain = ""
        try:
            list_rows = conn.execute("SELECT list_id FROM x_list_tweets WHERE tweet_id = ?", (tweet_id,)).fetchall()
            tweet_list_ids = {str(r["list_id"]) for r in list_rows}
            rc_row = conn.execute("SELECT config_json FROM recommendation_config WHERE id = 1").fetchone()
            if rc_row and tweet_list_ids:
                rc = json.loads(rc_row["config_json"] or "{}")
                for dom_k, dv in (rc.get("domain_configs") or {}).items():
                    bound_x = {str(x) for x in (dv.get("bound_x_list_ids") or [])}
                    if tweet_list_ids & bound_x:
                        target_domain = dom_k
                        break
            if not target_domain:
                c_row = conn.execute("SELECT domain FROM content_domain_cache WHERE item_key = ?", (f"x:{tweet_id}",)).fetchone()
                if c_row and c_row["domain"] and c_row["domain"] != "none":
                    target_domain = str(c_row["domain"])
        except Exception:
            pass
        if not target_domain:
            target_domain = "knowledge"

        source_info = f"X (@{tw.get('author') or ''}) | {tw.get('url') or ''} (#X-{tweet_id})"
        cur = conn.execute(
            """
            INSERT INTO story_materials (title, domain, asset_kind, material_type, tags_json, summary, content, elements_json, emotion_tone, source_info)
            VALUES (?, ?, 'detail', 'snippet', ?, ?, ?, '{}', '', ?)
            """,
            (title, target_domain, json.dumps(tags, ensure_ascii=False), summary, content_body, source_info),
        )
        material_id = cur.lastrowid
        conn.execute(
            "UPDATE x_tweets SET status = 'used', material_id = ? WHERE tweet_id = ?",
            (material_id, tweet_id),
        )
        conn.commit()
        return {
            "ok": True,
            "already_exists": False,
            "material_id": material_id,
            "title": title,
            "message": "已成功转入「故事框架与素材」库！",
        }
    finally:
        conn.close()


@router.get("/media-proxy")
def proxy_x_media(request: Request, url: str = Query(..., description="twimg 媒体地址")):
    """代理加载 X 图片与视频（仅放行 *.twimg.com，自动复用系统 proxy_url，支持视频 Range 分段拖动）。"""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in ALLOWED_MEDIA_HOSTS:
        raise HTTPException(status_code=400, detail="仅支持代理 twimg.com 域名的 X 媒体资源")

    req_headers = {"User-Agent": "Mozilla/5.0"}
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    try:
        upstream = requests.get(
            url,
            headers=req_headers,
            proxies=_requests_proxies(),
            stream=True,
            timeout=25,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"媒体代理请求失败: {exc}")

    if upstream.status_code not in (200, 206):
        upstream.close()
        raise HTTPException(status_code=upstream.status_code, detail="上游媒体资源不可用")

    resp_headers: Dict[str, str] = {
        "Cache-Control": "public, max-age=86400",
        "Accept-Ranges": upstream.headers.get("Accept-Ranges", "bytes"),
    }
    for h in ("Content-Length", "Content-Range"):
        if upstream.headers.get(h):
            resp_headers[h] = upstream.headers[h]

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")

    def _stream():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        media_type=content_type,
        headers=resp_headers,
    )


@router.post("/tweets/{tweet_id}/translate")
def translate_single_tweet(tweet_id: str, force: bool = Query(False)):
    """将单条外文推文翻译为简体中文并缓存到 SQLite x_tweets.text_zh。"""
    conn = _db_conn()
    try:
        row = conn.execute("SELECT tweet_id, text, text_zh, lang FROM x_tweets WHERE tweet_id = ?", (tweet_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="推文不存在")
        if row["text_zh"] and not force:
            return {"ok": True, "tweet_id": tweet_id, "text_zh": row["text_zh"], "cached": True}
        text = row["text"] or ""
    finally:
        conn.close()

    try:
        translated = _translate_text_to_zh(text)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"翻译失败（请确认系统代理可用）: {exc}")

    conn = _db_conn()
    try:
        conn.execute("UPDATE x_tweets SET text_zh = ? WHERE tweet_id = ?", (translated, tweet_id))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "tweet_id": tweet_id, "text_zh": translated, "cached": False}


@router.post("/tweets/translate-batch")
def translate_batch_tweets(body: XBatchTranslateRequest):
    """批量翻译当前页尚未翻译的外文推文（单次最多 25 条）。"""
    ids = [str(x).strip() for x in (body.tweet_ids or []) if str(x).strip()][:25]
    if not ids:
        return {"ok": True, "translated": {}, "count": 0}

    conn = _db_conn()
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT tweet_id, text, text_zh, lang FROM x_tweets WHERE tweet_id IN ({placeholders})",
            ids,
        ).fetchall()
    finally:
        conn.close()

    results: Dict[str, str] = {}
    to_save: List[tuple] = []
    for r in rows:
        tid = r["tweet_id"]
        if r["text_zh"]:
            results[tid] = r["text_zh"]
            continue
        if (r["lang"] or "").lower().startswith("zh"):
            continue
        try:
            zh = _translate_text_to_zh(r["text"] or "")
            if zh:
                results[tid] = zh
                to_save.append((zh, tid))
        except Exception:
            continue

    if to_save:
        conn = _db_conn()
        try:
            conn.executemany("UPDATE x_tweets SET text_zh = ? WHERE tweet_id = ?", to_save)
            conn.commit()
        finally:
            conn.close()

    return {"ok": True, "translated": results, "count": len(to_save)}


@router.post("/tweets/ai-classify")
def ai_classify_tweets(body: XAIClassifyRequest):
    """调用系统配置的 OpenAI 兼容模型，批量对高信号推文进行中文分类打标（skill/tutorial/business/trend/skip）与一句话爆点摘要。"""
    cfg = _load_config()
    api_key = str(cfg.get("openai_api_key") or "").strip()
    base_url = str(cfg.get("openai_base_url") or "https://api.openai.com/v1").strip().rstrip("/")
    model_name = str(cfg.get("openai_model_name") or "gpt-4o-mini").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先在「系统设置」配置 OpenAI API Key 后再使用 AI 分类打标。")

    safe_limit = max(1, min(50, int(body.limit or 20)))
    where_clauses = ["t.is_retweet = 0", "t.status != 'ignored'"]
    params: List[Any] = []
    join_sql = ""
    if body.list_id and body.list_id != "all":
        join_sql = "INNER JOIN x_list_tweets m ON t.tweet_id = m.tweet_id"
        where_clauses.append("m.list_id = ?")
        params.append(body.list_id)
    if not body.force:
        where_clauses.append("(t.ai_category IS NULL OR t.ai_category = '')")
    if body.days and body.days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=body.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where_clauses.append("(t.published_at >= ? OR (t.published_at = '' AND t.first_seen_at >= ?))")
        params.extend([cutoff, cutoff])
    if body.signal == "dry_goods":
        where_clauses.append("t.signal_tag IN ('dry_goods', 'both')")
    elif body.signal == "dark_horse":
        where_clauses.append("t.signal_tag IN ('dark_horse', 'both')")
    elif body.signal == "signal_any":
        where_clauses.append("t.signal_tag IN ('dry_goods', 'dark_horse', 'both')")

    where_sql = "WHERE " + " AND ".join(where_clauses)
    conn = _db_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT DISTINCT t.tweet_id, t.author, t.followers, t.views, t.likes, t.bookmarks,
                            t.bookmark_ratio, t.viral_ratio, t.signal_tag, t.text, t.text_zh
            FROM x_tweets t
            {join_sql}
            {where_sql}
            ORDER BY
                CASE WHEN t.signal_tag IN ('both', 'dry_goods', 'dark_horse') THEN 0 ELSE 1 END ASC,
                t.bookmarks DESC, t.views DESC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
        # 若按高信号过滤无待打标推文，自动放宽到近期高收藏推文
        if not rows and body.signal == "signal_any":
            fallback_where = [w for w in where_clauses if "signal_tag" not in w]
            rows = conn.execute(
                f"""
                SELECT DISTINCT t.tweet_id, t.author, t.followers, t.views, t.likes, t.bookmarks,
                                t.bookmark_ratio, t.viral_ratio, t.signal_tag, t.text, t.text_zh
                FROM x_tweets t
                {join_sql}
                WHERE {' AND '.join(fallback_where)}
                ORDER BY t.bookmarks DESC, t.views DESC
                LIMIT ?
                """,
                [*params, safe_limit],
            ).fetchall()
        targets = [dict(r) for r in rows]
    finally:
        conn.close()

    if not targets:
        return {"ok": True, "classified_count": 0, "message": "当前筛选范围内没有需要 AI 打标的新推文。"}

    start_ts = time.time()
    run_id = create_task_run(
        category="ai_gen",
        task_type="x_ai_classify",
        task_label="X 推文 AI 分类打标",
        target_name=f"List {body.list_id} ({len(targets)}条)",
        engine="openai_api",
        model_name=model_name,
        input_data={"list_id": body.list_id, "count": len(targets), "signal": body.signal},
    )

    items_for_prompt = [
        {
            "tweet_id": t["tweet_id"],
            "author": t["author"],
            "metrics": f"粉丝{t['followers']} 曝光{t['views']} 收藏{t['bookmarks']} 收藏比{t['bookmark_ratio']} 爆文倍{t['viral_ratio']}x",
            "text": (t.get("text_zh") or t.get("text") or "")[:500],
        }
        for t in targets
    ]
    system_prompt = (
        "你是顶级海外 AI 与商业情报策展总编（类似 xiaohu.ai 灵感库风格）。"
        "请对输入的每条 X 推文做精准分类和中文一句话爆点摘要，严格输出纯 JSON（不要 markdown 包裹）：\n"
        '{"items": [{"tweet_id": "...", "ai_category": "skill|tutorial|business|trend|skip", "ai_summary": "20~42字大白话中文爆点摘要"}]}\n'
        "分类标准：\n"
        "- skill：包含可封装成 Agent Skill / Prompt / 工作流 / 开源脚本的实操方案\n"
        "- tutorial：具体工具用法、避坑攻略、分步教程或效率技巧\n"
        "- business：独立开发出海、变现数据、增长案例或商业模式拆解\n"
        "- trend：反常识行业观点、大模型/产品重磅动态或高价值趋势洞察\n"
        "- skip：纯日常碎碎念、无干货抽奖、纯情绪水帖或广告"
    )

    try:
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model_name,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(items_for_prompt, ensure_ascii=False)},
                ],
            },
            proxies=_requests_proxies(),
            timeout=90,
        )
        resp.raise_for_status()
        raw_content = resp.json()["choices"][0]["message"]["content"].strip()
        # 兼容模型偶尔带 ```json 包裹
        raw_content = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_content, flags=re.S).strip()
        parsed = json.loads(raw_content)
        result_items = parsed.get("items") if isinstance(parsed, dict) else parsed
        if not isinstance(result_items, list):
            raise ValueError("AI 返回结构缺少 items 数组")

        valid_cats = set(AI_CATEGORY_LABELS.keys())
        updates = []
        for it in result_items:
            if not isinstance(it, dict):
                continue
            tid = str(it.get("tweet_id") or "").strip()
            cat = str(it.get("ai_category") or "").strip().lower()
            summ = str(it.get("ai_summary") or "").strip()[:120]
            if tid and cat in valid_cats:
                updates.append((cat, summ, tid))

        if updates:
            conn = _db_conn()
            try:
                conn.executemany("UPDATE x_tweets SET ai_category = ?, ai_summary = ? WHERE tweet_id = ?", updates)
                conn.commit()
            finally:
                conn.close()

        summary_msg = f"AI 分类打标完成：共处理 {len(updates)}/{len(targets)} 条推文"
        finish_task_run(run_id, status="success", summary=summary_msg, output_data={"classified": len(updates)}, started_ts=start_ts)
        return {"ok": True, "classified_count": len(updates), "message": summary_msg}
    except Exception as exc:
        err_msg = f"AI 分类打标失败: {exc}"
        finish_task_run(run_id, status="failed", summary="AI 分类打标失败", error_msg=err_msg, started_ts=start_ts)
        raise HTTPException(status_code=502, detail=err_msg)


# ---------------- 后台定时调度守护线程 ----------------


def _x_list_scheduler_loop():
    last_daily_slot_fired = ""
    last_ai_slot_fired = ""
    while True:
        try:
            time.sleep(45)
            sched = _get_schedule_settings()
            now_dt = datetime.now()
            slot_key = now_dt.strftime("%Y-%m-%d %H:%M")
            hhmm = now_dt.strftime("%H:%M")

            # 1) 定时采集所有已启用的 X List
            if sched.get("x_list_sync_enabled") and not _is_syncing and not x_login_manager.is_running():
                conn = _db_conn()
                try:
                    cnt = conn.execute("SELECT COUNT(*) FROM x_lists WHERE enabled = 1").fetchone()[0]
                finally:
                    conn.close()
                if cnt > 0:
                    mode = sched.get("x_list_schedule_mode")
                    should_run = False
                    trigger_tag = "scheduled"

                    if mode == "daily_times":
                        if hhmm in sched.get("x_list_daily_times", []) and slot_key != last_daily_slot_fired:
                            last_daily_slot_fired = slot_key
                            should_run = True
                            trigger_tag = f"scheduled_{hhmm}"
                    else:
                        meta = _load_sync_meta()
                        last_ts = float(meta.get("last_batch_sync_ts") or 0)
                        interval_sec = int(sched.get("x_list_interval_hours", 4)) * 3600
                        if time.time() - last_ts >= interval_sec:
                            should_run = True
                            trigger_tag = f"scheduled_{sched.get('x_list_interval_hours', 4)}h"

                    if should_run:
                        _sync_all_enabled_lists(trigger=trigger_tag)

            # 2) 定时批量 AI 分类打标（到点连续执行 rounds 轮 × 每轮 batch_size 条，中途无未打标推文自动早停）
            if (
                sched.get("x_list_ai_classify_enabled")
                and hhmm in sched.get("x_list_ai_classify_times", [])
                and slot_key != last_ai_slot_fired
            ):
                last_ai_slot_fired = slot_key
                cfg = _load_config()
                if str(cfg.get("openai_api_key") or "").strip():
                    rounds = max(1, min(10, int(sched.get("x_list_ai_classify_rounds") or 2)))
                    batch_sz = max(5, min(50, int(sched.get("x_list_ai_classify_batch_size") or 20)))
                    for _ in range(rounds):
                        try:
                            res = ai_classify_tweets(
                                XAIClassifyRequest(
                                    list_id="all",
                                    days=7,
                                    signal="signal_any",
                                    limit=batch_sz,
                                    force=False,
                                )
                            )
                            if int(res.get("classified_count") or 0) == 0:
                                break
                        except Exception as ai_exc:
                            print(f"[XListScheduler] 定时 AI 分类打标异常: {ai_exc}")
                            break
                        time.sleep(2.0)
        except Exception as exc:
            print(f"[XListScheduler] 守护线程异常: {exc}")
            time.sleep(60)


def start_x_list_sync_monitor():
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True
    try:
        init_db()
    except Exception:
        pass
    t = threading.Thread(target=_x_list_scheduler_loop, daemon=True, name="x-list-sync-monitor")
    t.start()

