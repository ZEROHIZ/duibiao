"""
web/backend/services/task_logger.py
核心职责：全站统一运行日志数据库账本 (`task_runs`) 读写、活跃子进程注册/强杀、
应用启动时的中断状态修复与历史 `data/logs/*.log` 自动回填服务。
"""

from datetime import datetime
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DB_PATH = os.path.join(ROOT_DIR, "data", "distiller.db")
LOG_DIR = os.path.join(ROOT_DIR, "data", "logs")

_proc_lock = threading.Lock()
_live_processes: Dict[str, subprocess.Popen] = {}


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_json_dump(obj: Any) -> str:
    if obj is None:
        return "{}"
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False)
    except Exception:
        return "{}"


def register_live_process(task_id: str, proc: subprocess.Popen) -> None:
    if not task_id or proc is None:
        return
    with _proc_lock:
        _live_processes[task_id] = proc


def unregister_live_process(task_id: str) -> None:
    if not task_id:
        return
    with _proc_lock:
        _live_processes.pop(task_id, None)


def kill_live_process(task_id: str) -> bool:
    """尝试终止通过 task_logger 注册的活跃子进程树。"""
    with _proc_lock:
        proc = _live_processes.get(task_id)
    if proc is None:
        return False
    killed = False
    try:
        if proc.poll() is None:
            try:
                import psutil

                parent = psutil.Process(proc.pid)
                for child in parent.children(recursive=True):
                    child.kill()
                parent.kill()
                killed = True
            except Exception:
                proc.kill()
                killed = True
    except Exception:
        pass
    finally:
        unregister_live_process(task_id)
    return killed


def create_task_run(
    task_id: Optional[str] = None,
    category: str = "ai_gen",
    task_type: str = "",
    task_label: str = "",
    target_name: str = "",
    engine: str = "",
    model_name: str = "",
    status: str = "running",
    input_data: Any = None,
    log_path: str = "",
) -> str:
    tid = (task_id or "").strip() or f"run_{uuid.uuid4().hex[:12]}"
    now_str = _now_iso()
    started_at = now_str if status == "running" else ""
    conn = _conn()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO task_runs
                (id, category, task_type, task_label, target_name, engine, model_name,
                 status, duration_ms, summary, error_msg, input_json, output_json,
                 log_path, created_at, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, '{}', ?, ?, ?, '');
            """,
            (
                tid,
                category,
                task_type,
                task_label or task_type,
                target_name or "",
                engine or "",
                model_name or "",
                status or "running",
                _safe_json_dump(input_data),
                log_path or "",
                now_str,
                started_at,
            ),
        )
        conn.commit()
    except Exception as e:
        print(f"[TaskLogger] create_task_run 失败 ({tid}): {e}")
    finally:
        conn.close()
    return tid


def update_task_run(task_id: str, **fields: Any) -> None:
    if not task_id or not fields:
        return
    mapping: Dict[str, Any] = {}
    for k, v in fields.items():
        if k == "input_data":
            mapping["input_json"] = _safe_json_dump(v)
        elif k == "output_data":
            mapping["output_json"] = _safe_json_dump(v)
        elif k in {
            "category",
            "task_type",
            "task_label",
            "target_name",
            "engine",
            "model_name",
            "status",
            "duration_ms",
            "summary",
            "error_msg",
            "input_json",
            "output_json",
            "log_path",
            "started_at",
            "finished_at",
        }:
            mapping[k] = v
    if not mapping:
        return

    sets = ", ".join(f"{col} = ?" for col in mapping.keys())
    params = list(mapping.values()) + [task_id]
    conn = _conn()
    try:
        conn.execute(f"UPDATE task_runs SET {sets} WHERE id = ?;", params)
        conn.commit()
    except Exception as e:
        print(f"[TaskLogger] update_task_run 失败 ({task_id}): {e}")
    finally:
        conn.close()


def finish_task_run(
    task_id: str,
    status: str = "success",
    summary: str = "",
    error_msg: str = "",
    output_data: Any = None,
    engine: Optional[str] = None,
    model_name: Optional[str] = None,
    log_path: Optional[str] = None,
    started_ts: Optional[float] = None,
) -> None:
    if not task_id:
        return
    finished_at = _now_iso()
    conn = _conn()
    try:
        row = conn.execute("SELECT started_at, created_at, status FROM task_runs WHERE id = ?;", (task_id,)).fetchone()
        dur_ms = 0
        if started_ts is not None:
            dur_ms = max(0, int((time.time() - started_ts) * 1000))
        elif row:
            base_iso = row["started_at"] or row["created_at"] or ""
            if base_iso:
                try:
                    dt = datetime.fromisoformat(base_iso.replace(" ", "T"))
                    dur_ms = max(0, int((datetime.now() - dt).total_seconds() * 1000))
                except Exception:
                    dur_ms = 0

        # 若任务已被用户中止，保留 cancelled 状态，不覆盖为 failed
        effective_status = status
        if row and (row["status"] or "") == "cancelled" and status != "cancelled":
            effective_status = "cancelled"

        updates: Dict[str, Any] = {
            "status": effective_status,
            "duration_ms": dur_ms,
            "finished_at": finished_at,
        }
        if effective_status != "cancelled":
            updates["summary"] = (summary or "")[:500]
            updates["error_msg"] = (error_msg or "")[:1000]
        if output_data is not None:
            updates["output_json"] = _safe_json_dump(output_data)
        if engine is not None:
            updates["engine"] = engine
        if model_name is not None:
            updates["model_name"] = model_name
        if log_path is not None:
            updates["log_path"] = log_path

        sets = ", ".join(f"{col} = ?" for col in updates.keys())
        conn.execute(f"UPDATE task_runs SET {sets} WHERE id = ?;", list(updates.values()) + [task_id])
        conn.commit()
    except Exception as e:
        print(f"[TaskLogger] finish_task_run 失败 ({task_id}): {e}")
    finally:
        conn.close()


def read_log_excerpt(log_path: str, full: bool = False, tail_lines: int = 300) -> Tuple[str, int]:
    if not log_path or not os.path.isfile(log_path):
        return "", 0
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if full:
                return f.read(), size
            lines = f.readlines()
            return "".join(lines[-tail_lines:]), size
    except Exception as e:
        return f"读取日志失败: {e}", 0


def _infer_legacy_log_meta(filename: str, content: str, conn: sqlite3.Connection) -> Optional[Dict[str, str]]:
    """将历史 data/logs/*.log 文件名映射为可读类别、标签与摘要。"""
    if filename.startswith("models_fetch_"):
        return None

    lower_c = content.lower()
    status = "success"
    error_msg = ""
    if any(tok in content for tok in ("执行超时", "timed out")):
        status = "timeout"
    elif "手动取消" in content or "强制中止" in content or "被用户" in content:
        status = "cancelled"
    elif (
        "=== hotHook 智能体拆解任务完成，退出码: 0 ===".lower() in lower_c
        or "退出码: 0" in content
        or "exit code: 0" in lower_c
        or "🎉" in content
        or "流水线同步运行汇总" in content
    ):
        status = "success"
    elif any(tok in content for tok in ("❌", "Exception", "Traceback", "Failed", "异常错误", "错误：")):
        status = "failed"

    if status != "success":
        err_lines = [ln.strip() for ln in content.splitlines() if any(k in ln for k in ("❌", "Error", "异常", "超时", "失败"))]
        error_msg = (err_lines[-1] if err_lines else "")[:260]

    model_match = re.search(r"--model\s+([^\s]+(?:\s*\([^)]+\))?)", content)
    model_name = model_match.group(1).strip() if model_match else ""
    engine = "cli:agy" if "agy" in content[:600].lower() else ("cli:codex" if "codex" in content[:600].lower() else "")

    if filename.startswith("produce_"):
        tid_m = re.match(r"produce_t(\d+)_", filename)
        target = f"选题 #{tid_m.group(1)}" if tid_m else filename
        if tid_m:
            row = conn.execute("SELECT title FROM my_account_topics WHERE id = ?;", (int(tid_m.group(1)),)).fetchone()
            if row and row["title"]:
                target = str(row["title"])[:48]
        return {"category": "ai_gen", "task_type": "produce_script", "task_label": "多轮成稿", "target_name": target, "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("extend_"):
        tid_m = re.match(r"extend_t(\d+)_", filename)
        target = f"选题 #{tid_m.group(1)}" if tid_m else filename
        if tid_m:
            row = conn.execute("SELECT title FROM my_account_topics WHERE id = ?;", (int(tid_m.group(1)),)).fetchone()
            if row and row["title"]:
                target = str(row["title"])[:48]
        return {"category": "ai_gen", "task_type": "extend_topic", "task_label": "爆款延伸", "target_name": target, "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("account_topics_"):
        return {"category": "ai_gen", "task_type": "account_topics", "task_label": "选题生成", "target_name": "中央选题库", "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("ai_draft_"):
        return {"category": "ai_gen", "task_type": "ai_draft", "task_label": "账号反推", "target_name": "多对标画像推演", "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("distill_"):
        parts = filename.replace("distill_", "").split("_")
        bname = parts[0] if parts else filename
        return {"category": "distill", "task_type": "blogger_distill", "task_label": "博主深度蒸馏", "target_name": bname, "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("hothook_"):
        nid = filename.replace("hothook_", "").replace(".log", "")
        target = f"视频 {nid}"
        row = conn.execute("SELECT title FROM blogger_notes WHERE id = ?;", (nid,)).fetchone()
        if row and row["title"]:
            target = str(row["title"])[:48]
        return {"category": "distill", "task_type": "hothook", "task_label": "单视频拆解", "target_name": target, "engine": engine or "cli:agy", "model_name": model_name, "status": status, "error_msg": error_msg}

    if filename.startswith("biji_"):
        return {"category": "crawl", "task_type": "biji_sync", "task_label": "得到文案同步", "target_name": "Get 笔记", "engine": "playwright", "model_name": "", "status": status, "error_msg": error_msg}

    if filename.startswith("tx_"):
        nid = filename.replace("tx_", "").replace(".log", "")
        target = f"笔记 {nid}"
        row = conn.execute("SELECT title FROM blogger_notes WHERE id = ?;", (nid,)).fetchone()
        if row and row["title"]:
            target = str(row["title"])[:48]
        return {"category": "crawl", "task_type": "transcribe", "task_label": "后台语音转录", "target_name": target, "engine": "whisper", "model_name": "", "status": status, "error_msg": error_msg}

    if filename == "cli_install.log":
        return {"category": "distill", "task_type": "cli_install", "task_label": "CLI 环境安装", "target_name": "本地 CLI", "engine": "system", "model_name": "", "status": status, "error_msg": error_msg}

    b_m = re.search(r"博主:\s*'([^']+)'", content)
    target = b_m.group(1) if b_m else filename.replace(".log", "")[:24]
    return {"category": "crawl", "task_type": "crawl_sync", "task_label": "博主采集同步", "target_name": target, "engine": "pipeline", "model_name": "", "status": status, "error_msg": error_msg}


def recover_stale_runs_and_backfill_logs() -> int:
    """服务启动时将孤立的 running/queued 标为失败，并将历史 .log 自动回填进 task_runs。"""
    if not os.path.exists(DB_PATH):
        return 0
    conn = _conn()
    inserted = 0
    try:
        now_str = _now_iso()
        conn.execute(
            """
            UPDATE task_runs
            SET status = 'failed',
                error_msg = CASE WHEN error_msg = '' THEN '服务重启或异常中断' ELSE error_msg END,
                finished_at = CASE WHEN finished_at = '' THEN ? ELSE finished_at END
            WHERE status IN ('queued', 'running');
            """,
            (now_str,),
        )

        if os.path.isdir(LOG_DIR):
            existing_ids = {r[0] for r in conn.execute("SELECT id FROM task_runs;").fetchall()}
            existing_paths = {
                os.path.normcase(os.path.abspath(r[0]))
                for r in conn.execute("SELECT log_path FROM task_runs WHERE log_path != '';").fetchall()
            }

            for filename in sorted(os.listdir(LOG_DIR)):
                if not filename.endswith(".log"):
                    continue
                full_path = os.path.abspath(os.path.join(LOG_DIR, filename))
                if not os.path.isfile(full_path):
                    continue
                stem = filename[:-4]
                if stem in existing_ids or filename in existing_ids or os.path.normcase(full_path) in existing_paths:
                    continue

                try:
                    with open(full_path, "r", encoding="utf-8", errors="replace") as lf:
                        content = lf.read(16000)
                except Exception:
                    content = ""

                meta = _infer_legacy_log_meta(filename, content, conn)
                if not meta:
                    continue

                mtime_iso = datetime.fromtimestamp(os.path.getmtime(full_path)).isoformat(timespec="seconds")
                summary = "历史日志归档（成功）" if meta["status"] == "success" else (meta["error_msg"] or "历史日志归档（失败）")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO task_runs
                        (id, category, task_type, task_label, target_name, engine, model_name,
                         status, duration_ms, summary, error_msg, input_json, output_json,
                         log_path, created_at, started_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, '{}', '{}', ?, ?, ?, ?);
                    """,
                    (
                        stem,
                        meta["category"],
                        meta["task_type"],
                        meta["task_label"],
                        meta["target_name"],
                        meta["engine"],
                        meta["model_name"],
                        meta["status"],
                        summary,
                        meta["error_msg"],
                        full_path,
                        mtime_iso,
                        mtime_iso,
                        mtime_iso,
                    ),
                )
                inserted += 1

        conn.commit()
    except Exception as e:
        print(f"[TaskLogger] 启动回填历史日志失败: {e}")
    finally:
        conn.close()
    if inserted > 0:
        print(f"[TaskLogger] 已自动回填 {inserted} 条历史日志至 task_runs")
    return inserted
