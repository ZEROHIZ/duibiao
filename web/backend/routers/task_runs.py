"""
web/backend/routers/task_runs.py
核心职责：全站统一运行日志监控 API 路由模块 (`/api/task-runs`)。
提供结构化任务运行列表（支持按 AI 生成 / 蒸馏拆解 / 采集转录、仅看失败、关键词筛选与统计）、
正在运行中任务实时监控（含当前阶段、日志尾部与截图探测）、单条详情读取、单任务中止与已结束记录清理。
"""

from datetime import datetime, timedelta
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query

try:
    from web.backend.services.task_logger import (
        DB_PATH,
        ROOT_DIR,
        kill_live_process,
        read_log_excerpt,
        update_task_run,
    )
except ImportError:
    from services.task_logger import (
        DB_PATH,
        ROOT_DIR,
        kill_live_process,
        read_log_excerpt,
        update_task_run,
    )

router = APIRouter(tags=["Task Runs Center"])


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {"raw": val}
    except Exception:
        return {}


def _find_window_screenshots(started_iso: str, finished_iso: str) -> List[str]:
    screenshots: List[str] = []
    screenshots_dir = os.path.join(ROOT_DIR, "screenshots")
    if not os.path.isdir(screenshots_dir) or not started_iso:
        return screenshots
    try:
        start_dt = datetime.fromisoformat(started_iso.replace(" ", "T")) - timedelta(minutes=2)
        if finished_iso:
            end_dt = datetime.fromisoformat(finished_iso.replace(" ", "T")) + timedelta(minutes=2)
        else:
            end_dt = datetime.now() + timedelta(minutes=2)
        for fname in sorted(os.listdir(screenshots_dir)):
            if not fname.lower().endswith((".png", ".jpg", ".jpeg")):
                continue
            fpath = os.path.join(screenshots_dir, fname)
            mtime = os.path.getmtime(fpath)
            mdt = datetime.fromtimestamp(mtime)
            if start_dt <= mdt <= end_dt:
                screenshots.append(f"/screenshots/{fname}?t={int(mtime)}")
    except Exception:
        pass
    return screenshots


def _infer_active_step(row_dict: Dict[str, Any], log_text: str) -> str:
    """仅对排队/运行中的任务提取实时阶段提示；已结束任务一律返回空字符串，避免状态打架。"""
    status = row_dict.get("status")
    if status not in ("queued", "running"):
        return ""
    if status == "queued":
        return "排队等待执行中..."

    task_type = row_dict.get("task_type") or ""
    if task_type == "crawl_sync":
        try:
            import app as app_mod

            return app_mod.analyze_task_step(log_text)
        except Exception:
            pass
    if task_type == "transcribe":
        try:
            import app as app_mod

            with app_mod.tasks_lock:
                info = app_mod.active_transcribe_tasks.get(row_dict["id"])
                if info and info.get("current_step"):
                    return str(info["current_step"])
        except Exception:
            pass
        return "后台语音转录中..."
    if task_type == "biji_sync":
        if "扫码" in log_text:
            return "等待微信/得到 APP 扫码登录..."
        lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
        return lines[-1][:90] if lines else "得到自动化处理中..."

    # CLI / API 任务
    model = row_dict.get("model_name") or ""
    eng = row_dict.get("engine") or ""
    return f"执行中 ({eng}{(' · ' + model) if model else ''})..." if eng else "正在执行中..."


def _serialize_row(row: sqlite3.Row, include_payloads: bool = False) -> Dict[str, Any]:
    d = dict(row)
    dur_ms = int(d.get("duration_ms") or 0)
    if d.get("status") == "running" and d.get("started_at"):
        try:
            sdt = datetime.fromisoformat(str(d["started_at"]).replace(" ", "T"))
            dur_ms = max(0, int((datetime.now() - sdt).total_seconds() * 1000))
        except Exception:
            pass

    item: Dict[str, Any] = {
        "id": d["id"],
        "category": d.get("category") or "ai_gen",
        "task_type": d.get("task_type") or "",
        "task_label": d.get("task_label") or d.get("task_type") or "未知任务",
        "target_name": d.get("target_name") or "",
        "engine": d.get("engine") or "",
        "model_name": d.get("model_name") or "",
        "status": d.get("status") or "success",
        "duration_ms": dur_ms,
        "duration_sec": round(dur_ms / 1000.0, 2) if dur_ms else 0.0,
        "summary": d.get("summary") or "",
        "error_msg": d.get("error_msg") or "",
        "log_path": d.get("log_path") or "",
        "has_log_file": bool(d.get("log_path") and os.path.isfile(d["log_path"])),
        "created_at": d.get("created_at") or "",
        "started_at": d.get("started_at") or "",
        "finished_at": d.get("finished_at") or "",
        "cancellable": (d.get("status") in ("queued", "running")),
    }
    if include_payloads:
        item["input_data"] = _safe_json(d.get("input_json"))
        item["output_data"] = _safe_json(d.get("output_json"))
    else:
        item["output_data"] = _safe_json(d.get("output_json"))
    return item


@router.get("/api/task-runs")
def list_task_runs(
    category: str = Query("all"),
    status: str = Query("all"),
    only_failed: bool = Query(False),
    q: str = Query(""),
    limit: int = Query(80, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """查询全站统一运行日志与当前实时运行中任务。"""
    if not os.path.exists(DB_PATH):
        return {
            "status": "success",
            "runs": [],
            "items": [],
            "total": 0,
            "counts": {"all": 0, "ai_gen": 0, "distill": 0, "crawl": 0, "failed": 0, "running": 0},
            "running_tasks": [],
        }

    conn = _conn()
    try:
        where_clauses = ["1=1"]
        params: List[Any] = []

        cat = (category or "all").strip()
        if cat in {"ai_gen", "distill", "crawl"}:
            where_clauses.append("category = ?")
            params.append(cat)

        st = (status or "all").strip()
        if only_failed:
            where_clauses.append("status IN ('failed', 'timeout', 'cancelled')")
        elif st != "all":
            where_clauses.append("status = ?")
            params.append(st)

        kw = (q or "").strip()
        if kw:
            where_clauses.append("(task_label LIKE ? OR target_name LIKE ? OR summary LIKE ? OR error_msg LIKE ? OR model_name LIKE ?)")
            like = f"%{kw}%"
            params.extend([like, like, like, like, like])

        where_sql = " AND ".join(where_clauses)
        total = int(conn.execute(f"SELECT COUNT(*) FROM task_runs WHERE {where_sql};", params).fetchone()[0] or 0)
        rows = conn.execute(
            f"""
            SELECT * FROM task_runs
            WHERE {where_sql}
            ORDER BY created_at DESC, rowid DESC
            LIMIT ? OFFSET ?;
            """,
            params + [limit, offset],
        ).fetchall()
        items = [_serialize_row(r, include_payloads=False) for r in rows]

        # 统计卡片数字
        counts = {
            "all": int(conn.execute("SELECT COUNT(*) FROM task_runs;").fetchone()[0] or 0),
            "ai_gen": int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE category = 'ai_gen';").fetchone()[0] or 0),
            "distill": int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE category = 'distill';").fetchone()[0] or 0),
            "crawl": int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE category = 'crawl';").fetchone()[0] or 0),
            "failed": int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE status IN ('failed', 'timeout', 'cancelled');").fetchone()[0] or 0),
            "running": int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE status IN ('queued', 'running');").fetchone()[0] or 0),
        }

        # 活跃运行中任务（供页面顶部条件监控条展示）
        active_rows = conn.execute(
            """
            SELECT * FROM task_runs
            WHERE status IN ('queued', 'running')
            ORDER BY created_at DESC, rowid DESC
            LIMIT 12;
            """
        ).fetchall()
        running_tasks = []
        for ar in active_rows:
            d = _serialize_row(ar, include_payloads=True)
            log_tail, _ = read_log_excerpt(d["log_path"], full=False, tail_lines=80)
            d["log_tail"] = log_tail
            d["current_step"] = _infer_active_step(d, log_tail)
            d["screenshots"] = (
                _find_window_screenshots(d["started_at"] or d["created_at"], "")
                if d["task_type"] in {"crawl_sync", "biji_sync", "biji_add"}
                else []
            )
            running_tasks.append(d)

        return {
            "status": "success",
            "runs": items,
            "items": items,
            "total": total,
            "counts": counts,
            "running_tasks": running_tasks,
        }
    finally:
        conn.close()


@router.get("/api/task-runs/{task_id}")
def get_task_run_detail(task_id: str, full: bool = Query(False)):
    """获取单条任务运行详情、结构化输入输出与原始日志（支持全量无截断加载）。"""
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM task_runs WHERE id = ?;", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该任务运行记录")
        detail = _serialize_row(row, include_payloads=True)
        log_text, log_size = read_log_excerpt(detail["log_path"], full=full, tail_lines=250)
        detail["log_text"] = log_text
        detail["log_size"] = log_size
        detail["log_size_bytes"] = log_size
        detail["is_truncated"] = (not full) and (log_size > len(log_text.encode("utf-8", errors="ignore")))
        detail["current_step"] = _infer_active_step(detail, log_text)
        detail["screenshots"] = (
            _find_window_screenshots(detail["started_at"] or detail["created_at"], detail["finished_at"])
            if detail["task_type"] in {"crawl_sync", "biji_sync", "biji_add"}
            else []
        )
        return {"status": "success", "run": detail}
    finally:
        conn.close()


@router.post("/api/task-runs/{task_id}/cancel")
def cancel_task_run_endpoint(task_id: str):
    """取消或强制中止一条运行中/排队中的任务。"""
    killed = kill_live_process(task_id)
    delegated_msg = ""
    if not killed:
        try:
            import app as app_mod

            res = app_mod.cancel_task(task_id)
            delegated_msg = res.get("message") or ""
        except HTTPException:
            pass
        except Exception as e:
            delegated_msg = str(e)

    conn = _conn()
    try:
        row = conn.execute("SELECT id, status, log_path FROM task_runs WHERE id = ?;", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="任务记录不存在")
        if row["status"] in ("queued", "running"):
            now_str = datetime.now().isoformat(timespec="seconds")
            update_task_run(
                task_id,
                status="cancelled",
                error_msg=delegated_msg or "任务被用户手动中止",
                summary="已手动中止",
                finished_at=now_str,
            )
            if row["log_path"] and os.path.isfile(row["log_path"]):
                try:
                    with open(row["log_path"], "a", encoding="utf-8") as lf:
                        lf.write("\n=== 任务已被用户手动中止 ===\n")
                except Exception:
                    pass
            return {"status": "success", "message": delegated_msg or "任务已中止"}
        return {"status": "success", "message": f"任务已结束（状态: {row['status']}）"}
    finally:
        conn.close()


@router.post("/api/task-runs/clear")
def clear_finished_task_runs():
    """清空所有已结束的历史运行记录（保留排队和运行中任务）。"""
    conn = _conn()
    try:
        cur = conn.execute("DELETE FROM task_runs WHERE status NOT IN ('queued', 'running');")
        deleted = int(cur.rowcount or 0)
        conn.commit()
    finally:
        conn.close()

    try:
        import app as app_mod

        app_mod.clear_finished_tasks()
    except Exception:
        pass

    return {"status": "success", "deleted_count": deleted}
