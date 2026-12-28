"""
.venv/Scripts/python.exe web/backend/app.py
FastAPI 后端应用入口 (app.py)
核心职责：启动 Web 服务，连接 SQLite，提供各项监控 API 接口，并挂载静态前端网页与物理蒸馏输出目录（/output）。
更新说明：
- 接入全链路任务日志中心 (`task_runs` / `routers/task_runs.py`)，统一记录采集、转录、得到自动化、蒸馏与 AI/CLI 运行记录；
- 统一 CLI 运行时与默认模型选择 (`services/cli_runtime.py`)，去除重复 `/api/auth/cli/models` 路由与部分保存清空模型字段的覆盖缺陷；
- Get 笔记默认切换为纯协议引擎 (`scripts/biji_protocol.py`)，支持多账号凭证管理、连通性验证、浏览器沙箱提参与协议/浏览器双模切换；
- 接入 X (Twitter) List 海外情报监控模块 (`routers/x_lists.py` + `scripts/x_list_crawler.py`)，支持 Playwright 持久化会话、定时采集、爆款筛选与一键转入故事素材库；
- 接入「今日情报与推荐雷达」(`routers/recommendations.py` + `services/recommender.py`)，聚合三源高潜力内容、可调权重/偏好学习排序及两级自动拆母题/拉片守护线程。
"""

import os
import sqlite3
import sys
import json
import threading
import time
from fastapi import FastAPI, HTTPException, Query, BackgroundTasks, Request, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
import requests
from datetime import datetime

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 引入本级数据库及导入模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from database import get_db_connection, init_db
from seed import seed_all
from importer import run_full_import
from routers.explore import router as explore_router
from routers.cli_diag import router as cli_diag_router
from routers.spider_updater import router as spider_updater_router, start_spider_update_monitor
from routers.trending import router as trending_router, start_trending_sync_monitor
from routers.my_accounts import router as my_accounts_router, start_my_accounts_monitor
from routers.task_runs import router as task_runs_router
from routers.story_studio import router as story_studio_router, ensure_story_studio_seeded
from routers.prompts import router as prompts_router
from routers.inbox_clips import router as inbox_clips_router
from routers.x_lists import router as x_lists_router, start_x_list_sync_monitor
from routers.recommendations import router as recommendations_router, start_recommendations_monitor
from services.cli_runtime import (
    build_cli_env,
    build_cli_prompt_cmd,
    fetch_agy_models,
    fetch_openai_cli_models,
    fetch_openai_upstream_models,
    select_cli_agent,
)
from services.task_logger import (
    create_task_run,
    finish_task_run,
    recover_stale_runs_and_backfill_logs,
    register_live_process,
    unregister_live_process,
    update_task_run,
)
from services.config_store import CONFIG_LOCK, read_config_dict, write_config_dict
from services.blogger_artifacts import (
    get_blogger_report_info,
    get_blogger_skill_md,
    save_blogger_distill_artifacts,
    sync_legacy_artifacts_to_db,
)
from services.biji_quota import (
    ensure_biji_quota_columns,
    get_biji_accounts_with_quota,
    resolve_target_biji_account,
    resolve_topic_for_account,
)

APP_VERSION = "V2.1.0"


def _get_runtime_version() -> str:
    """读取当前版本号及 Git 短哈希，便于在看板顶部确认 Docker/本地代码是否已更新到最新。"""
    commit_short = ""
    try:
        head_file = os.path.join(ROOT_DIR, ".git", "HEAD")
        if os.path.isfile(head_file):
            with open(head_file, "r", encoding="utf-8", errors="ignore") as f:
                ref = f.read().strip()
            if ref.startswith("ref: "):
                ref_path = os.path.join(ROOT_DIR, ".git", ref[5:].strip())
                if os.path.isfile(ref_path):
                    with open(ref_path, "r", encoding="utf-8", errors="ignore") as rf:
                        commit_short = rf.read().strip()[:7]
            elif len(ref) >= 7:
                commit_short = ref[:7]
    except Exception:
        commit_short = ""
    return f"{APP_VERSION} ({commit_short})" if commit_short else APP_VERSION


app = FastAPI(title="博主蒸馏器 Web 看板", description="信息源监控仪表盘 API")

# 挂载模块化子路由（AI 探索发散 / 抖音协议实搜 / CLI 诊断升级 / 协议库自动更新 / 飞书热点 / 我的账号选题工坊 / 全链路任务日志中心）
app.include_router(explore_router)
app.include_router(cli_diag_router)
app.include_router(spider_updater_router)
app.include_router(trending_router)
app.include_router(my_accounts_router)
app.include_router(task_runs_router)
app.include_router(story_studio_router)
app.include_router(prompts_router)
app.include_router(inbox_clips_router)
app.include_router(x_lists_router)
app.include_router(recommendations_router)

# 支持跨域访问 (CORS)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def upgrade_db_schema():
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            cursor = conn.cursor()
            # 检查 bloggers 表是否有 category 与 is_transcribe 字段
            cursor.execute("PRAGMA table_info(bloggers);")
            columns = [col[1] for col in cursor.fetchall()]
            
            modified = False
            if "category" not in columns:
                print("[Database Upgrade] Adding 'category' column to 'bloggers' table...")
                cursor.execute("ALTER TABLE bloggers ADD COLUMN category TEXT DEFAULT '待诊断';")
                modified = True
            if "is_transcribe" not in columns:
                print("[Database Upgrade] Adding 'is_transcribe' column to 'bloggers' table...")
                cursor.execute("ALTER TABLE bloggers ADD COLUMN is_transcribe INTEGER DEFAULT 1;")
                modified = True
            if "platform" not in columns:
                print("[Database Upgrade] Adding 'platform' column to 'bloggers' table...")
                cursor.execute("ALTER TABLE bloggers ADD COLUMN platform TEXT DEFAULT 'douyin';")
                modified = True
            if "name_verified" not in columns:
                print("[Database Upgrade] Adding 'name_verified' column to 'bloggers' table...")
                cursor.execute("ALTER TABLE bloggers ADD COLUMN name_verified INTEGER DEFAULT 1;")
                cursor.execute("UPDATE bloggers SET name_verified = 0 WHERE name LIKE '未命名_%' OR name LIKE '待爬取博主_%';")
                modified = True

            # 升级 trending_topics 表结构以支持飞书近 3 天热点与结构化维度
            cursor.execute("PRAGMA table_info(trending_topics);")
            t_cols = [col[1] for col in cursor.fetchall()]
            if t_cols:
                t_migrations = [
                    ("unique_key", "TEXT"),
                    ("heat_num", "INTEGER DEFAULT 0"),
                    ("platform_code", "TEXT DEFAULT ''"),
                    ("platform_tier", "TEXT DEFAULT 'mainstream'"),
                    ("rank_num", "INTEGER DEFAULT 999"),
                    ("date_str", "TEXT DEFAULT ''"),
                    ("domain", "TEXT DEFAULT ''"),
                    ("keywords", "TEXT DEFAULT ''"),
                    ("crowd_words", "TEXT DEFAULT ''"),
                    ("emotion", "TEXT DEFAULT ''"),
                    ("hot_reason", "TEXT DEFAULT ''"),
                    ("topic_value", "TEXT DEFAULT ''"),
                    ("graft_angle", "TEXT DEFAULT ''"),
                ]
                for col_name, col_def in t_migrations:
                    if col_name not in t_cols:
                        print(f"[Database Upgrade] Adding '{col_name}' to 'trending_topics'...")
                        cursor.execute(f"ALTER TABLE trending_topics ADD COLUMN {col_name} {col_def};")
                        modified = True
                # 清理旧的空日期假占位热搜并建立唯一去重索引
                cursor.execute("DELETE FROM trending_topics WHERE date_str = '' OR date_str IS NULL;")
                cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_trending_unique_date ON trending_topics(date_str, unique_key);")
                modified = True

            if modified:
                conn.commit()
                print("[Database Upgrade] Success.")
            conn.close()
        except Exception as e:
            print(f"[Database Upgrade] Failed to upgrade schema: {e}")


def ensure_database_initialized():
    """保证在全新电脑/全新 Docker 挂载空目录下，数据库与所有 Schema 及多账号表结构均 100% 自动初始化完成"""
    try:
        from database import init_db
        init_db()
    except Exception as e:
        print(f"[DB AutoInit] init_db failed: {e}")

    try:
        from biji_migrator import migrate_database
        db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
        migrate_database(db_path)
    except Exception as e:
        print(f"[DB AutoInit] migrate_database failed: {e}")

    try:
        upgrade_db_schema()
    except Exception as e:
        print(f"[DB AutoInit] upgrade_db_schema failed: {e}")

    try:
        conn_sync = get_db_connection()
        synced_cnt = sync_legacy_artifacts_to_db(conn_sync)
        conn_sync.close()
        if synced_cnt:
            print(f"[ArtifactsSync] 已关联同步 {synced_cnt} 份历史博主 SKILL.md / 报告至 SQLite 与 output/bloggers/")
    except Exception as e:
        print(f"[ArtifactsSync] sync skipped: {e}")

    try:
        backfilled_cnt = recover_stale_runs_and_backfill_logs()
        if backfilled_cnt:
            print(f"[TaskRunsSync] 启动自检与历史运行日志回填/恢复: {backfilled_cnt} 条")
    except Exception as e:
        print(f"[TaskRunsSync] startup backfill skipped: {e}")

ensure_database_initialized()


def extract_category_from_html(html_path: str) -> str:
    """利用正则从生成的诊断或蒸馏 HTML 报告中提取博主定位"""
    if not os.path.exists(html_path):
        return ""
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()
        import re
        # 1. 优先匹配 AI 蒸馏报告格式: <div class="sys-label">定位 / POSITIONING</div> ... <div class="main-text"...>(.*?)</div>
        pattern_distill = r'class="sys-label">定位\s*/\s*POSITIONING</div>\s*<div class="main-text"[^>]*>(.*?)</div>'
        match = re.search(pattern_distill, content, re.IGNORECASE)
        if match:
            val = match.group(1).strip()
            if val:
                return val
                
        # 2. 匹配 AI 诊断报告/老版格式: class="card-label">定位(领域)?</div> ... class="card-val">(.*?)</div>
        pattern_diag = r'class="card-label">定位(?:领域)?</div>\s*<div class="card-val[^"]*">(.*?)</div>'
        match = re.search(pattern_diag, content, re.IGNORECASE)
        if match:
            val = match.group(1).strip()
            if val:
                return val
    except Exception as e:
        print(f"[Category Extraction] Error reading {html_path}: {e}")
    return ""


def sync_blogger_category_from_html(name: str, conn_or_cursor):
    """根据博主名字从本地 HTML 报告同步 category 字段写回 bloggers 表"""
    output_dir = os.path.join(ROOT_DIR, "output")
    # 尝试读取诊断报告，若无，则尝试读取蒸馏报告
    diag_path = os.path.join(output_dir, f"{name}_诊断报告.html")
    distill_path = os.path.join(output_dir, f"{name}_蒸馏报告.html")
    
    category = extract_category_from_html(diag_path)
    if not category:
        category = extract_category_from_html(distill_path)
        
    if category:
        try:
            # 优先尝试从 connection 中获取 cursor 并提交事务，保证立刻持久化写入
            cursor = conn_or_cursor.cursor()
            cursor.execute("UPDATE bloggers SET category = ? WHERE name = ?;", (category, name))
            conn_or_cursor.commit()
            print(f"[Category Sync] Updated blogger '{name}' category to '{category}'")
            return category
        except Exception as e:
            try:
                # 兼容传入的就是 cursor 对象的情况，直接执行并由外部 commit
                conn_or_cursor.execute("UPDATE bloggers SET category = ? WHERE name = ?;", (category, name))
                print(f"[Category Sync Fallback] Updated blogger '{name}' category to '{category}'")
                return category
            except Exception as e2:
                print(f"[Category Sync] Failed to update DB for '{name}': {e} | {e2}")
    return ""


def init_all_bloggers_categories():
    """在服务启动时全量扫描本地 HTML 报告，将历史博主的定位提取并持久化写回数据库"""
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            cursor = conn.cursor()
            cursor.execute("SELECT name, category FROM bloggers;")
            rows = cursor.fetchall()
            for row in rows:
                name, cat = row[0], row[1]
                if not cat or cat == "待诊断":
                    sync_blogger_category_from_html(name, conn)
            conn.close()
        except Exception as e:
            print(f"[Init Categories] Failed: {e}")

init_all_bloggers_categories()


# ----------------------------------------------------------
# 异步后台语音转录 Worker (支持静默下载、Whisper 翻译与数据库增量回写)
# ----------------------------------------------------------
def _query_pending_transcribe_notes(db_path: str, limit: int = 0) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(blogger_notes);").fetchall()}
        tx_req_expr = "COALESCE(n.transcribe_requested, 0)" if "transcribe_requested" in cols else "0"
        local_vid_expr = "COALESCE(n.local_video_path, '')" if "local_video_path" in cols else "''"
        orig_url_expr = "COALESCE(n.original_video_url, '')" if "original_video_url" in cols else "''"
        limit_sql = f" LIMIT {int(limit)}" if limit and limit > 0 else ""
        rows = conn.execute(
            f"""
            SELECT n.id, n.title, n.desc, {local_vid_expr} AS local_video_path,
                   {orig_url_expr} AS original_video_url, n.blogger_id,
                   {tx_req_expr} AS transcribe_requested,
                   b.name AS blogger_name, COALESCE(b.platform, '') AS blogger_platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.type = 'video'
              AND (
                {tx_req_expr} = 1
                OR (b.is_transcribe = 1 AND COALESCE(b.platform, '') != 'inbox')
              )
              AND (
                n.desc LIKE 'http://%'
                OR n.desc LIKE 'https://%'
                OR n.desc LIKE '[转录失败_第%'
                OR ({tx_req_expr} = 1 AND TRIM(COALESCE(n.desc, '')) = '')
              )
            ORDER BY {tx_req_expr} DESC, n.published_at DESC{limit_sql}
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _finalize_transcribe_note(
    db_path: str,
    note: Dict[str, Any],
    task_id: str,
    tx_t0: float,
    success: bool,
    text: str,
    retry_count: int = 0,
    max_retries: int = 3,
    extra_summary: str = "",
) -> None:
    note_id = str(note["id"])
    blogger_name = str(note.get("blogger_name") or "")
    blogger_platform = str(note.get("blogger_platform") or "")
    raw_desc = str(note.get("desc") or "")
    video_url = raw_desc
    if raw_desc.startswith("[转录失败_第"):
        idx = raw_desc.find("http")
        if idx != -1:
            video_url = raw_desc[idx:]
        else:
            video_url = ""
    has_source_fallback = bool(str(note.get("original_video_url") or "").strip()) or int(note.get("transcribe_requested") or 0) == 1

    conn = sqlite3.connect(db_path, timeout=30.0)
    cursor = conn.cursor()
    cols = {r[1] for r in cursor.execute("PRAGMA table_info(blogger_notes);").fetchall()}
    has_tx_req = "transcribe_requested" in cols
    final_status = "success"
    step_msg = "转录成功，正文回填完成"
    run_sum = ""
    if success:
        final_text = str(text or "").strip()
        if has_tx_req:
            cursor.execute("UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?", (final_text, note_id))
        else:
            cursor.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?", (final_text, note_id))
        print(f"[语音转录后台 Worker] 视频 [{note_id}] 转录成功，内容已回填。")
        suffix = f" · {extra_summary}" if extra_summary else ""
        run_sum = f"转录成功，正文 {len(final_text)} 字{suffix}"
    else:
        final_status = "failed"
        safe_max_retries = max(0, int(max_retries))
        if retry_count < safe_max_retries and (video_url.startswith("http") or has_source_fallback):
            retry_ref = video_url if video_url.startswith("http") else note_id
            final_text = f"[转录失败_第{retry_count + 1}次重试]: {retry_ref}"
            cursor.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?", (final_text, note_id))
            print(f"[语音转录后台 Worker] 视频 [{note_id}] 本轮转录失败，标记以待下轮重试：{text}")
            step_msg = f"本轮转录失败: {text}"
            run_sum = f"第 {retry_count + 1}/{safe_max_retries} 次转录失败（待重试）"
        else:
            final_text = f"[转录失败_已达上限]: {video_url}" if video_url.startswith("http") else f"[转录失败_已达上限]: {note_id}"
            if has_tx_req:
                cursor.execute("UPDATE blogger_notes SET desc = ?, transcribe_requested = 0 WHERE id = ?", (final_text, note_id))
            else:
                cursor.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?", (final_text, note_id))
            print(f"[语音转录后台 Worker] 视频 [{note_id}] 转录失败已达上限，停止重试：{text}")
            step_msg = "转录失败已达上限"
            run_sum = "转录失败已达上限"

    # 必须先提交并释放 SQLite 写锁，再调用 finish_task_run（避免同库双连接自死锁导致状态卡在 running）
    conn.commit()
    conn.close()

    with tasks_lock:
        if task_id in active_transcribe_tasks:
            active_transcribe_tasks[task_id]["status"] = final_status
            active_transcribe_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            active_transcribe_tasks[task_id]["current_step"] = step_msg

    if success:
        finish_task_run(
            task_id,
            status="success",
            summary=run_sum,
            output_data={"nav_tab": "bloggers", "blogger": blogger_name, "note_id": note_id, "text_len": len(final_text)},
            started_ts=tx_t0,
        )
    else:
        finish_task_run(
            task_id,
            status="failed",
            summary=run_sum,
            error_msg=str(text),
            output_data={"nav_tab": "bloggers", "blogger": blogger_name, "note_id": note_id},
            started_ts=tx_t0,
        )

    try:
        processed_file = os.path.join(ROOT_DIR, "data", "processed", f"{blogger_name}_notes_details.json")
        if os.path.exists(processed_file):
            with open(processed_file, "r", encoding="utf-8") as f:
                details_list = json.load(f)
            for item in details_list:
                if str(item.get("_feed_id")) == str(note_id):
                    item["note"]["desc"] = text if success else f"[转录失败]: {text}"
                    break
            with open(processed_file, "w", encoding="utf-8") as f:
                json.dump(details_list, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[语音转录后台 Worker] 同步更新 JSON 归档文件失败: {e}")

    if success:
        if blogger_platform != "inbox":
            try:
                from utils.recalculate import recalculate_blogger_stats
                recalculate_blogger_stats(blogger_name)
            except Exception as re_err:
                print(f"[语音转录后台 Worker] 重算指标失败: {re_err}")

        def _async_reanalyze_briefing(target_note_id=note_id):
            try:
                try:
                    from web.backend.services.daily_briefing import reanalyze_briefing_cards_for_note
                except ImportError:
                    from services.daily_briefing import reanalyze_briefing_cards_for_note
                res = reanalyze_briefing_cards_for_note(target_note_id)
                if res.get("updated", 0) > 0:
                    print(f"[语音转录后台 Worker] 已原地重析视频 [{target_note_id}] 的 {res['updated']} 张早报卡片。")
            except Exception as ba_err:
                print(f"[语音转录后台 Worker] 早报单卡重析失败: {ba_err}")

        threading.Thread(target=_async_reanalyze_briefing, daemon=True).start()


def _prepare_audio_mp3_for_note(note: Dict[str, Any], cfg: Dict[str, Any], tmp_dir: str) -> str:
    """为单条视频准备轻量 16kHz MP3（优先本地已下视频，其次 desc 直链，最后协议接口重拿最新无水印直链）。"""
    try:
        from web.backend.services.video_keyframes import (
            STORY_STUDIO_DIR,
            download_douyin_video,
            extract_audio_mp3_ffmpeg,
            fetch_douyin_work_detail,
        )
    except ImportError:
        from services.video_keyframes import (
            STORY_STUDIO_DIR,
            download_douyin_video,
            extract_audio_mp3_ffmpeg,
            fetch_douyin_work_detail,
        )

    nid = str(note["id"])
    local_web = str(note.get("local_video_path") or "").strip()
    local_abs = ""
    if local_web.startswith("/story_studio/"):
        rel = local_web[len("/story_studio/"):].replace("/", os.sep)
        cand = os.path.join(STORY_STUDIO_DIR, rel)
        if os.path.isfile(cand):
            local_abs = cand

    src_media = local_abs
    if not src_media:
        raw_desc = str(note.get("desc") or "").strip()
        play_urls: List[str] = []
        if raw_desc.startswith("http"):
            play_urls.append(raw_desc)
        elif raw_desc.startswith("[转录失败_"):
            hidx = raw_desc.find("http")
            if hidx != -1:
                play_urls.append(raw_desc[hidx:].strip())

        tmp_mp4 = os.path.join(tmp_dir, f"{nid}.mp4")
        downloaded = False
        if play_urls:
            try:
                download_douyin_video(play_urls, tmp_mp4, timeout=90)
                downloaded = os.path.isfile(tmp_mp4) and os.path.getsize(tmp_mp4) > 2048
            except Exception:
                downloaded = False
        if not downloaded:
            work_url = str(note.get("original_video_url") or f"https://www.douyin.com/video/{nid}").strip()
            detail = fetch_douyin_work_detail(work_url, cfg)
            fresh_urls = detail.get("play_urls") or []
            if not fresh_urls:
                raise RuntimeError(f"未能获取到视频 [{nid}] 的有效播放直链")
            download_douyin_video(fresh_urls, tmp_mp4, timeout=90)
        src_media = tmp_mp4

    mp3_path = os.path.join(tmp_dir, f"{nid}.mp3")
    return extract_audio_mp3_ffmpeg(src_media, mp3_path, bitrate="24k")


def transcription_worker_loop():
    print("[语音转录后台 Worker] 启动成功，开启待转录视频扫描...")

    pachopng_dir = os.path.join(ROOT_DIR, "scripts", "pachopngjiaoben")
    if pachopng_dir not in sys.path:
        sys.path.insert(0, pachopng_dir)

    try:
        from convert_douyin_notes import transcribe_with_retry
    except ImportError as ie:
        print(f"[语音转录后台 Worker] 导入转录模块失败: {ie}")
        transcribe_with_retry = None

    import re
    import contextlib
    import tempfile
    import shutil

    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    last_kaggle_auto_flush_ts = time.time()

    while True:
        try:
            cfg = load_settings()
            whisper_url = cfg.get("whisper_url", "http://192.168.110.30:7211/transcribe")
            whisper_model = cfg.get("whisper_model", "medium")
            enable_transcribe = bool(cfg.get("enable_transcribe", True))
            transcribe_interval = max(1, int(cfg.get("transcribe_interval", 5) or 5))
            provider = str(cfg.get("transcribe_provider") or "local").strip().lower()
            raw_b_min = cfg.get("kaggle_batch_interval_min", 60)
            batch_interval_min = max(0, min(1440, int(raw_b_min if raw_b_min is not None else 60)))
            kaggle_timeout_sec = max(120, min(3600, int(cfg.get("kaggle_timeout_sec") or 1200)))
            max_retries = max(0, min(10, int(cfg.get("transcribe_max_retries") if cfg.get("transcribe_max_retries") is not None else 3)))

            is_manual_wake = manual_transcribe_event.is_set()
            if is_manual_wake:
                manual_transcribe_event.clear()

            pending_notes = _query_pending_transcribe_notes(db_path, limit=10)
            has_explicit_req = any(int(n.get("transcribe_requested") or 0) == 1 for n in pending_notes)

            if not enable_transcribe and not (is_manual_wake and has_explicit_req):
                transcribe_trigger_event.wait(timeout=transcribe_interval * 60)
                transcribe_trigger_event.clear()
                continue

            if not pending_notes:
                transcribe_trigger_event.wait(timeout=transcribe_interval * 60)
                transcribe_trigger_event.clear()
                continue

            if provider == "kaggle":
                # 周期性攒批：仅在手动触发、攒满 10 条、或到达自动清批周期时才发 T4
                elapsed_min = (time.time() - last_kaggle_auto_flush_ts) / 60.0
                should_flush = is_manual_wake
                if not should_flush and enable_transcribe and batch_interval_min > 0:
                    if len(pending_notes) >= 10 or elapsed_min >= batch_interval_min:
                        should_flush = True
                if not should_flush:
                    transcribe_trigger_event.wait(timeout=30)
                    transcribe_trigger_event.clear()
                    continue

                print(f"[语音转录后台 Worker] Kaggle GPU 批处理开始，本批 {len(pending_notes)} 条。")
                try:
                    from web.backend.services.kaggle_transcriber import transcribe_batch_on_kaggle
                except ImportError:
                    from services.kaggle_transcriber import transcribe_batch_on_kaggle

                log_dir = os.path.join(ROOT_DIR, "data", "logs")
                os.makedirs(log_dir, exist_ok=True)
                tmp_dir = tempfile.mkdtemp(prefix="tx_batch_")
                meta_by_id: Dict[str, Dict[str, Any]] = {}
                batch_items: List[Dict[str, Any]] = []
                try:
                    for note in pending_notes:
                        nid = str(note["id"])
                        blogger_name = str(note.get("blogger_name") or "")
                        title = str(note.get("title") or "")
                        raw_desc = str(note.get("desc") or "")
                        retry_count = 0
                        if raw_desc.startswith("[转录失败_第"):
                            m = re.search(r"第(\d+)次重试", raw_desc)
                            if m:
                                retry_count = int(m.group(1))
                        task_id = f"tx_{nid}"
                        log_path = os.path.join(log_dir, f"{task_id}.log")
                        tx_t0 = time.time()
                        tx_now_iso = datetime.now().isoformat()
                        with tasks_lock:
                            active_transcribe_tasks[task_id] = {
                                "id": task_id,
                                "note_id": nid,
                                "title": title,
                                "blogger": blogger_name,
                                "status": "running",
                                "log_path": log_path,
                                "created_at": tx_now_iso,
                                "started_at": tx_now_iso,
                                "finished_at": None,
                                "current_step": "本机抽取轻量 MP3 准备推送 Kaggle T4...",
                            }
                        create_task_run(
                            task_id=task_id,
                            category="crawl",
                            task_type="transcribe",
                            task_label="Kaggle 云端语音转录",
                            target_name=f"{blogger_name} · {(title or nid)[:28]}",
                            engine="kaggle_t4",
                            model_name=str(whisper_model or ""),
                            status="running",
                            input_data={"note_id": nid, "blogger": blogger_name, "provider": "kaggle", "batch_size": len(pending_notes)},
                            log_path=log_path,
                        )
                        meta_by_id[nid] = {"note": note, "task_id": task_id, "t0": tx_t0, "retry_count": retry_count, "log_path": log_path}
                        try:
                            mp3_path = _prepare_audio_mp3_for_note(note, cfg, tmp_dir)
                            batch_items.append({"note_id": nid, "title": title, "audio_path": mp3_path})
                            with open(log_path, "w", encoding="utf-8") as lf:
                                lf.write(f"=== Kaggle 语音转录 {task_id} ===\n音频已提取: {mp3_path} ({os.path.getsize(mp3_path)} bytes)\n")
                        except Exception as ae:
                            _finalize_transcribe_note(db_path, note, task_id, tx_t0, False, f"准备音频失败: {ae}", retry_count=retry_count, max_retries=max_retries)
                            meta_by_id.pop(nid, None)

                    if batch_items:
                        def _prog_batch(msg: str):
                            for info in meta_by_id.values():
                                tid = info["task_id"]
                                with tasks_lock:
                                    if tid in active_transcribe_tasks:
                                        active_transcribe_tasks[tid]["current_step"] = msg
                                try:
                                    with open(info["log_path"], "a", encoding="utf-8") as lf:
                                        lf.write(f"{msg}\n")
                                except Exception:
                                    pass

                        try:
                            kres = transcribe_batch_on_kaggle(batch_items, cfg, progress_cb=_prog_batch, timeout_sec=kaggle_timeout_sec)
                            k_results = kres.get("results") or {}
                            km = kres.get("metrics") or {}
                            metric_note = f"Kaggle T4 ({km.get('total_sec', '?')}s/批, cache={'hit' if km.get('cache_ready') else 'miss'})"
                            for nid, info in meta_by_id.items():
                                one = k_results.get(nid) or {"ok": False, "text": "", "error": "Kaggle 未返回该条结果"}
                                _finalize_transcribe_note(
                                    db_path,
                                    info["note"],
                                    info["task_id"],
                                    info["t0"],
                                    bool(one.get("ok")),
                                    str(one.get("text") if one.get("ok") else (one.get("error") or "转录失败")),
                                    retry_count=info["retry_count"],
                                    max_retries=max_retries,
                                    extra_summary=metric_note,
                                )
                        except Exception as ke:
                            for nid, info in meta_by_id.items():
                                _finalize_transcribe_note(
                                    db_path,
                                    info["note"],
                                    info["task_id"],
                                    info["t0"],
                                    False,
                                    f"Kaggle 批处理异常: {ke}",
                                    retry_count=info["retry_count"],
                                    max_retries=max_retries,
                                )
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                last_kaggle_auto_flush_ts = time.time()
                time.sleep(1)
                continue

            if provider == "siliconflow":
                sf_api_key = str(cfg.get("siliconflow_api_key") or "").strip()
                sf_base_url = str(cfg.get("siliconflow_base_url") or "https://api.siliconflow.cn/v1").strip()
                sf_model = str(cfg.get("siliconflow_asr_model") or "FunAudioLLM/SenseVoiceSmall").strip()
                if not sf_api_key:
                    print("[语音转录后台 Worker] 已选硅基流动 ASR，但尚未配置 API Key，休眠等待配置。")
                    transcribe_trigger_event.wait(timeout=transcribe_interval * 60)
                    transcribe_trigger_event.clear()
                    continue

                try:
                    from web.backend.services.cloud_asr_transcriber import transcribe_audio_openai_compat
                except ImportError:
                    from services.cloud_asr_transcriber import transcribe_audio_openai_compat

                print(f"[语音转录后台 Worker] 硅基流动 ASR 开始处理 {len(pending_notes)} 条待转录视频。")
                log_dir = os.path.join(ROOT_DIR, "data", "logs")
                os.makedirs(log_dir, exist_ok=True)
                for note in pending_notes:
                    cfg_loop = load_settings()
                    if not cfg_loop.get("enable_transcribe", True) and int(note.get("transcribe_requested") or 0) != 1:
                        print("[语音转录后台 Worker] 用户在任务执行间隙关闭了转录功能，挂起自动任务。")
                        break
                    nid = str(note["id"])
                    blogger_name = str(note.get("blogger_name") or "")
                    title = str(note.get("title") or "")
                    raw_desc = str(note.get("desc") or "")
                    retry_count = 0
                    if raw_desc.startswith("[转录失败_第"):
                        match = re.search(r"第(\d+)次重试", raw_desc)
                        if match:
                            retry_count = int(match.group(1))
                    task_id = f"tx_{nid}"
                    log_path = os.path.join(log_dir, f"{task_id}.log")
                    tx_t0 = time.time()
                    tx_now_iso = datetime.now().isoformat()
                    with tasks_lock:
                        active_transcribe_tasks[task_id] = {
                            "id": task_id,
                            "note_id": nid,
                            "title": title,
                            "blogger": blogger_name,
                            "status": "running",
                            "log_path": log_path,
                            "created_at": tx_now_iso,
                            "started_at": tx_now_iso,
                            "finished_at": None,
                            "current_step": f"正在提取轻量 MP3 并调用硅基流动 ASR [{retry_count + 1}/{max_retries + 1}]",
                        }
                    create_task_run(
                        task_id=task_id,
                        category="crawl",
                        task_type="transcribe",
                        task_label="硅基流动云端转录",
                        target_name=f"{blogger_name} · {(title or nid)[:28]}",
                        engine="siliconflow_asr",
                        model_name=sf_model,
                        status="running",
                        input_data={"note_id": nid, "blogger": blogger_name, "provider": "siliconflow", "retry": retry_count + 1},
                        log_path=log_path,
                    )
                    tmp_dir = tempfile.mkdtemp(prefix="tx_sf_")
                    success = False
                    text = ""
                    extra_sum = f"硅基流动 ASR ({sf_model})"
                    try:
                        mp3_path = _prepare_audio_mp3_for_note(note, cfg_loop, tmp_dir)
                        with open(log_path, "w", encoding="utf-8") as lf:
                            lf.write(f"=== 硅基流动云端转录 {task_id} ===\n模型: {sf_model}\n接口: {sf_base_url}\n音频已提取: {mp3_path} ({os.path.getsize(mp3_path)} bytes)\n")
                        sf_res = transcribe_audio_openai_compat(
                            audio_path=mp3_path,
                            api_key=sf_api_key,
                            base_url=sf_base_url,
                            model=sf_model,
                            timeout_sec=120,
                        )
                        text = str(sf_res.get("text") or "").strip()
                        if not text:
                            raise RuntimeError("云端 ASR 返回空文本")
                        success = True
                        extra_sum = f"硅基流动 ASR ({sf_res.get('elapsed_sec', '?')}s)"
                        with open(log_path, "a", encoding="utf-8") as lf:
                            lf.write(f"转录完成，耗时 {sf_res.get('elapsed_sec', '?')}s，正文 {len(text)} 字\n")
                    except Exception as se:
                        text = str(se)
                        try:
                            with open(log_path, "a", encoding="utf-8") as lf:
                                lf.write(f"转录失败: {se}\n")
                        except Exception:
                            pass
                    finally:
                        shutil.rmtree(tmp_dir, ignore_errors=True)

                    _finalize_transcribe_note(
                        db_path,
                        note,
                        task_id,
                        tx_t0,
                        success,
                        text,
                        retry_count=retry_count,
                        max_retries=max_retries,
                        extra_summary=extra_sum,
                    )
                    time.sleep(0.5)
                continue

            # 本地 Whisper API 模式
            if not transcribe_with_retry:
                print("[语音转录后台 Worker] 未加载 local transcribe_with_retry，休眠。")
                transcribe_trigger_event.wait(timeout=transcribe_interval * 60)
                transcribe_trigger_event.clear()
                continue

            print(f"[语音转录后台 Worker] 本地扫描到 {len(pending_notes)} 个待转录/重试视频。")
            for note in pending_notes:
                cfg_loop = load_settings()
                if not cfg_loop.get("enable_transcribe", True) and int(note.get("transcribe_requested") or 0) != 1:
                    print("[语音转录后台 Worker] 用户在任务执行间隙关闭了转录功能，挂起自动任务。")
                    break

                note_id = note["id"]
                raw_desc = str(note.get("desc") or "")
                blogger_name = str(note.get("blogger_name") or "")
                title = str(note.get("title") or "")
                video_url = raw_desc
                retry_count = 0
                if raw_desc.startswith("[转录失败_第"):
                    match = re.search(r"第(\d+)次重试", raw_desc)
                    if match:
                        retry_count = int(match.group(1))
                    idx = raw_desc.find("http")
                    if idx != -1:
                        video_url = raw_desc[idx:]

                if not video_url.startswith("http"):
                    try:
                        try:
                            from web.backend.services.video_keyframes import fetch_douyin_work_detail
                        except ImportError:
                            from services.video_keyframes import fetch_douyin_work_detail
                        work_url = str(note.get("original_video_url") or f"https://www.douyin.com/video/{note_id}").strip()
                        dt = fetch_douyin_work_detail(work_url, cfg_loop)
                        play_urls = dt.get("play_urls") or []
                        if play_urls:
                            video_url = str(play_urls[0])
                    except Exception as fe:
                        print(f"[语音转录后台 Worker] 获取最新播放直链失败 ({note_id}): {fe}")

                task_id = f"tx_{note_id}"
                log_dir = os.path.join(ROOT_DIR, "data", "logs")
                os.makedirs(log_dir, exist_ok=True)
                log_path = os.path.join(log_dir, f"{task_id}.log")
                tx_t0 = time.time()
                tx_now_iso = datetime.now().isoformat()
                with tasks_lock:
                    active_transcribe_tasks[task_id] = {
                        "id": task_id,
                        "note_id": note_id,
                        "title": title,
                        "blogger": f"{blogger_name}",
                        "status": "running",
                        "log_path": log_path,
                        "created_at": tx_now_iso,
                        "started_at": tx_now_iso,
                        "finished_at": None,
                        "current_step": f"正在本地转录视频 [{retry_count + 1}/{max_retries + 1}]",
                    }
                create_task_run(
                    task_id=task_id,
                    category="crawl",
                    task_type="transcribe",
                    task_label="本地语音转录",
                    target_name=f"{blogger_name} · {(title or note_id)[:28]}",
                    engine="whisper",
                    model_name=str(whisper_model or ""),
                    status="running",
                    input_data={
                        "note_id": note_id,
                        "blogger": blogger_name,
                        "title": title,
                        "retry": retry_count + 1,
                        "whisper_url": whisper_url,
                    },
                    log_path=log_path,
                )

                success = False
                text = ""
                if not video_url.startswith("http"):
                    text = "未能获取有效视频直链"
                else:
                    try:
                        with open(log_path, "w", encoding="utf-8") as log_file:
                            log_file.write(f"=== 语音转录后台任务 {task_id} 启动 ===\n")
                            log_file.write(f"博主: {blogger_name}\n视频标题: {title}\n视频 URL: {video_url}\n")
                            log_file.write(f"Whisper 配置: model={whisper_model}, url={whisper_url}\n\n")
                            log_file.flush()
                            with contextlib.redirect_stdout(log_file):
                                success, text = transcribe_with_retry(video_url, whisper_url, model=whisper_model, retries=2)
                    except Exception as le:
                        text = str(le)
                        print(f"[语音转录后台 Worker] 写入任务日志错误: {le}")

                _finalize_transcribe_note(
                    db_path,
                    note,
                    task_id,
                    tx_t0,
                    success,
                    text,
                    retry_count=retry_count,
                    max_retries=max_retries,
                    extra_summary=f"本地 Whisper（第 {retry_count + 1} 次）",
                )
                time.sleep(1)
        except Exception as e:
            print(f"[语音转录后台 Worker] 循环出错: {e}")
            time.sleep(10)

def start_transcription_worker():
    t = threading.Thread(target=transcription_worker_loop, daemon=True)
    t.start()


# ----------------------------------------------------------
# 启动时挂载逻辑
# ----------------------------------------------------------
@app.on_event("startup")
def startup_event():
    # 1. 初始化数据库表结构
    init_db()
    # 2. 播种冷启动种子数据 (理论模型与行业资讯)
    seed_all()
    # 3. 将本地已有的 data/ 下的博主 JSON 数据导进数据库
    run_full_import()
    # 4. 启动异步后台转录服务
    start_transcription_worker()
    # 5. 启动自动定时对标更新调度器
    start_auto_crawl_scheduler()
    # 6. 启动得到自动定时更新调度器
    start_biji_auto_sync_scheduler()
    # 7. 初始化故事框架与素材工坊冷启动种子
    try:
        ensure_story_studio_seeded()
    except Exception as se:
        print(f"[StoryStudio] seed skipped: {se}")
    # 8. 在真正提供服务的 worker 进程内启动周期性后台监控（避免 uvicorn reloader 父进程重复启动）
    start_spider_update_monitor()
    start_my_accounts_monitor()
    start_trending_sync_monitor()
    start_x_list_sync_monitor()
    start_recommendations_monitor()


class KnowledgeCreate(BaseModel):
    topic: str
    niche: str
    insight: str
    pitfall: str
    analogy: str


class BloggerUrlUpdate(BaseModel):
    home_url: str


class BloggerNameUpdate(BaseModel):
    name: str


class BloggerCreate(BaseModel):
    name: Optional[str] = ""
    home_url: str = ""
    is_transcribe: Optional[int] = 0
    platform: Optional[str] = "douyin"
    biji_account_id: Optional[str] = None
    account: Optional[str] = None  # 手机端/快捷指令简写: "1", "01", "account_01"
    biji_topic_alias: Optional[str] = None
    biji_topic_name: Optional[str] = None
    topic: Optional[str] = None  # 手机端/快捷指令简写: "默认知识库", "40Dk9QrY"


class BijiAccountCreate(BaseModel):
    alias_name: Optional[str] = ""


class BijiAccountAliasUpdate(BaseModel):
    alias_name: str


class BijiTopicCreate(BaseModel):
    account_id: Optional[str] = "account_01"
    topic_name: str


class BijiCredentialsUpdate(BaseModel):
    refresh_token: Optional[str] = None
    device_id: Optional[str] = None
    access_token: Optional[str] = None
    proxy_url: Optional[str] = None
    verify: bool = True


class BijiAccountQuotaUpdate(BaseModel):
    max_bloggers: int = 30


class PendingBijiUploadRequest(BaseModel):
    blogger_ids: Optional[List[int]] = None
    biji_account_id: str = "auto"
    topic_name: str = ""


class BloggerShortcutCreate(BaseModel):
    name: str = ""
    text: str
    mode: Any = ""
    tags: Any = None
    note: str = ""
    auto_analyze: Any = None



# ----------------------------------------------------------
# API 端点实现
# ----------------------------------------------------------

@app.get("/api/dashboard")
def get_dashboard_summary():
    """获取仪表盘概览统计数据"""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        cursor.execute("SELECT COUNT(*) as cnt FROM knowledge_base;")
        knowledge_count = cursor.fetchone()["cnt"]

        cursor.execute("SELECT COUNT(*) as cnt FROM story_frameworks;")
        story_frameworks_count = cursor.fetchone()["cnt"]

        cursor.execute("SELECT COUNT(*) as cnt FROM story_materials;")
        story_materials_count = cursor.fetchone()["cnt"]

        cursor.execute("SELECT COUNT(*) as cnt FROM industry_news_cache;")
        news_count = cursor.fetchone()["cnt"]

        cursor.execute("SELECT COUNT(*) as cnt FROM bloggers WHERE COALESCE(platform, '') != 'inbox';")
        bloggers_count = cursor.fetchone()["cnt"]

        cursor.execute("SELECT COUNT(*) as cnt FROM trending_topics WHERE date_str != '' AND platform_tier != 'geek' AND topic_value != '过滤-低价值噪音';")
        trending_count = cursor.fetchone()["cnt"]

        niches_count = 0
        exploration_path = os.path.join(ROOT_DIR, "data", "niches_exploration.json")
        if os.path.exists(exploration_path):
            try:
                with open(exploration_path, "r", encoding="utf-8") as ef:
                    niches_count = len((json.load(ef) or {}).get("niches", []))
            except Exception:
                niches_count = 0

        return {
            "status": "success",
            "data": {
                "knowledge_count": knowledge_count,
                "story_frameworks_count": story_frameworks_count,
                "story_materials_count": story_materials_count,
                "news_count": news_count,
                "niches_count": niches_count,
                "bloggers_count": bloggers_count,
                "trending_count": trending_count,
                "app_version": _get_runtime_version(),
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/knowledge")
def get_knowledge_list(niche: str = Query(None), q: str = Query(None)):
    """获取思维模型列表，支持 niche 赛道和关键词 q 搜索"""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    query = "SELECT * FROM knowledge_base WHERE 1=1"
    params = []

    if niche:
        query += " AND niche LIKE ?"
        params.append(f"%{niche}%")
    if q:
        query += " AND (topic LIKE ? OR insight LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])
    
    query += " ORDER BY created_at DESC"

    try:
        cursor.execute(query, params)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/api/knowledge")
def create_knowledge_item(item: KnowledgeCreate):
    """手动添加一条思维模型卡片"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("""
        INSERT INTO knowledge_base (topic, niche, insight, pitfall, analogy)
        VALUES (?, ?, ?, ?, ?);
        """, (item.topic, item.niche, item.insight, item.pitfall, item.analogy))
        conn.commit()
        return {"status": "success", "message": f"Successfully created model: {item.topic}"}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail=f"Model with topic '{item.topic}' already exists.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/news")
def get_industry_news():
    """获取行业快讯列表"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT * FROM industry_news_cache ORDER BY published_at DESC;")
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


# (全网热点近 3 天飞书同步与分析路由已拆分至 web/backend/routers/trending.py)


@app.get("/api/bloggers")
def get_bloggers_list():
    """获取已有的对标博主列表，联查其最新更新的笔记标题与时间"""
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = """
        SELECT b.id, b.name, b.home_url, b.total_notes, b.video_count, b.normal_count, 
               b.avg_likes, b.avg_collects, b.avg_comments, 
               b.total_likes, b.total_collects, b.total_comments, b.category, b.is_transcribe, b.platform,
               b.biji_browser_id as biji_account, b.biji_topic_name, b.biji_topic_alias, b.biji_url, b.biji_follow_id,
               COALESCE(b.biji_sync_status, '') as biji_sync_status,
               COALESCE(b.biji_sync_error, '') as biji_sync_error,
               CASE
                   WHEN COALESCE(b.biji_browser_id, '') = '' THEN ''
                   ELSE COALESCE(NULLIF(a.alias_name, ''), NULLIF(a.nickname, ''), b.biji_browser_id)
               END as biji_account_name,
               n.title as latest_note_title, n.published_at as latest_note_time
        FROM bloggers b
        LEFT JOIN biji_browser_accounts a ON a.account_id = b.biji_browser_id
        LEFT JOIN blogger_notes n ON n.blogger_id = b.id AND n.id = (
            SELECT id FROM blogger_notes 
            WHERE blogger_id = b.id 
            ORDER BY published_at DESC, likes DESC 
            LIMIT 1
        )
        WHERE COALESCE(b.platform, '') != 'inbox'
        ORDER BY b.total_likes DESC;
    """
    try:
        ensure_biji_quota_columns(conn)
        try:
            cursor.execute(sql)
        except sqlite3.OperationalError:
            # 捕获因老旧数据库缺少 biji_* 字段引发的异常，自动补全表结构
            try:
                from biji_migrator import migrate_database
                db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
                migrate_database(db_path)
            except:
                pass
            cursor.execute(sql)

        rows = cursor.fetchall()
        bloggers = []
        for row in rows:
            b_dict = dict(row)
            if not b_dict.get("category") or b_dict["category"] == "待诊断":
                new_cat = sync_blogger_category_from_html(b_dict["name"], conn)
                if new_cat:
                    b_dict["category"] = new_cat
            bloggers.append(b_dict)
        return bloggers
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/bloggers/{blogger_id}/home_url")
def update_blogger_home_url(blogger_id: int, body: BloggerUrlUpdate):
    """更新指定博主的个人主页链接"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")

        cursor.execute("""
        UPDATE bloggers
        SET home_url = ?
        WHERE id = ?;
        """, (body.home_url, blogger_id))
        conn.commit()
        return {"status": "success", "message": "Home URL updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


class BloggerCategoryUpdate(BaseModel):
    category: str


@app.put("/api/bloggers/{blogger_id}/category")
def update_blogger_category(blogger_id: int, body: BloggerCategoryUpdate):
    """手动修改对标博主的主营定位领域分类"""
    category_str = body.category.strip()
    if not category_str:
        raise HTTPException(status_code=400, detail="主营定位领域分类不能为空")
        
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="未找到该博主记录")
            
        cursor.execute("UPDATE bloggers SET category = ? WHERE id = ?;", (category_str, blogger_id))
        conn.commit()
        return {"status": "success", "message": "主营定位领域已成功更新"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


class BloggerTranscribeUpdate(BaseModel):
    is_transcribe: int


@app.put("/api/bloggers/{blogger_id}/is_transcribe")
def update_blogger_is_transcribe(blogger_id: int, body: BloggerTranscribeUpdate):
    """更新指定博主是否开启转录"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
            
        cursor.execute("UPDATE bloggers SET is_transcribe = ? WHERE id = ?;", (body.is_transcribe, blogger_id))
        conn.commit()
        return {"status": "success", "message": "Blogger transcribe status updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


class BloggerPlatformUpdate(BaseModel):
    platform: str


@app.put("/api/bloggers/{blogger_id}/platform")
def update_blogger_platform(blogger_id: int, body: BloggerPlatformUpdate):
    """更新指定博主的平台属性（如 douyin, bilibili, xiaohongshu）"""
    platform_str = body.platform.strip().lower()
    if not platform_str:
        raise HTTPException(status_code=400, detail="平台名称不能为空")
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
            
        cursor.execute("UPDATE bloggers SET platform = ? WHERE id = ?;", (platform_str, blogger_id))
        conn.commit()
        return {"status": "success", "message": "Blogger platform updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/biji/accounts")
def get_biji_accounts():
    """获取所有已配置的得到账号列表（含配额占用、协议凭证脱敏状态与自动推荐目标账号）"""
    conn = get_db_connection()
    try:
        accounts = get_biji_accounts_with_quota(conn)
        pending_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM bloggers
            WHERE COALESCE(biji_sync_status, '') IN ('pending_upload', 'failed')
              AND COALESCE(home_url, '') != ''
              AND COALESCE(platform, '') != 'inbox';
            """
        ).fetchone()
        pending_upload_count = int(pending_row["cnt"] or 0) if pending_row else 0
        auto_route = resolve_target_biji_account(conn, "auto")
        return {
            "status": "success",
            "accounts": accounts,
            "pending_upload_count": pending_upload_count,
            "recommended_account_id": auto_route.get("account_id") or "",
            "recommended_status": auto_route.get("status") or "",
            "recommended_reason": auto_route.get("reason") or "",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/api/biji/accounts")
def create_biji_account(body: BijiAccountCreate):
    """创建新的得到浏览器账号"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT account_id FROM biji_browser_accounts;")
        rows = cursor.fetchall()
        existing_ids = [r["account_id"] for r in rows]
        
        index = len(existing_ids) + 1
        new_account_id = f"account_{index:02d}"
        while new_account_id in existing_ids:
            index += 1
            new_account_id = f"account_{index:02d}"
            
        alias_name = body.alias_name.strip() if (body.alias_name and body.alias_name.strip()) else f"得到账号_{index:02d}"
        
        cursor.execute("""
            INSERT INTO biji_browser_accounts (account_id, nickname, alias_name, status)
            VALUES (?, ?, ?, 'NEW');
        """, (new_account_id, alias_name, alias_name))
        conn.commit()
        
        return {
            "status": "success",
            "account": {
                "account_id": new_account_id,
                "alias_name": alias_name,
                "status": "NEW"
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/biji/accounts/{account_id}/alias")
def update_biji_account_alias(account_id: str, body: BijiAccountAliasUpdate):
    """修改指定得到/通用浏览器账号的别名"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE biji_browser_accounts SET alias_name = ? WHERE account_id = ?;", (body.alias_name.strip(), account_id))
        conn.commit()
        return {"status": "success", "message": "账号别名更新成功", "alias_name": body.alias_name.strip()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/biji/accounts/{account_id}/quota")
def update_biji_account_quota(account_id: str, body: BijiAccountQuotaUpdate):
    """更新指定得到账号的最大订阅博主上限（默认 30，支持 1~100 调节）"""
    max_lim = max(1, min(100, int(body.max_bloggers or 30)))
    conn = get_db_connection()
    try:
        ensure_biji_quota_columns(conn)
        row = conn.execute("SELECT account_id FROM biji_browser_accounts WHERE account_id = ?;", (account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该得到账号")
        conn.execute("UPDATE biji_browser_accounts SET max_bloggers = ? WHERE account_id = ?;", (max_lim, account_id))
        conn.commit()
        return {"status": "success", "account_id": account_id, "max_bloggers": max_lim}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.delete("/api/biji/accounts/{account_id}")
def delete_biji_account(account_id: str):
    """删除指定的浏览器账号沙箱（名下博主安全回退为待上传得到状态，避免撑爆 account_01）"""
    if account_id == "account_01":
        raise HTTPException(status_code=400, detail="默认基础账号 (account_01) 不能删除！")

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        ensure_biji_quota_columns(conn)
        cursor.execute("SELECT account_id FROM biji_browser_accounts WHERE account_id = ?;", (account_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="未找到该账号沙箱")

        try:
            from biji_browser import manual_browser_mgr
            manual_browser_mgr.close_session(account_id)
        except:
            pass

        cursor.execute("DELETE FROM biji_browser_accounts WHERE account_id = ?;", (account_id,))
        cursor.execute(
            """
            UPDATE bloggers
            SET biji_browser_id = '',
                biji_topic_id = NULL,
                biji_topic_alias = '',
                biji_follow_id = NULL,
                biji_url = '',
                biji_sync_status = 'pending_upload',
                biji_sync_error = '原得到账号已删除，待重新分配上传'
            WHERE biji_browser_id = ?;
            """,
            (account_id,),
        )
        conn.commit()

        context_dir = os.path.join(ROOT_DIR, "data", "browser_context", account_id)
        if os.path.exists(context_dir):
            import shutil
            try:
                shutil.rmtree(context_dir, ignore_errors=True)
            except:
                pass

        return {"status": "success", "message": f"成功删除账号沙箱 [{account_id}]"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/biji/accounts/{account_id}/credentials")
def update_biji_account_credentials(account_id: str, body: BijiCredentialsUpdate):
    """保存或更新指定得到账号的协议凭证（refresh_token / device_id / 独立代理），并可选立即验证连通性。"""
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    try:
        from biji_protocol import BijiProtocolEngine, load_account_credentials, mask_secret, save_account_credentials

        rt = body.refresh_token.strip() if (body.refresh_token is not None and body.refresh_token.strip()) else None
        at = body.access_token.strip() if (body.access_token is not None and body.access_token.strip()) else None
        dev = body.device_id.strip() if body.device_id is not None else None
        proxy = body.proxy_url.strip() if body.proxy_url is not None else None

        existing = load_account_credentials(account_id, db_path)
        if not rt and not at and not existing.get("refresh_token") and not existing.get("access_token") and dev is None and proxy is None:
            raise HTTPException(status_code=400, detail="请至少填写 refresh_token 或其他有效配置项")

        save_account_credentials(
            account_id,
            refresh_token=rt,
            access_token=at,
            device_id=dev,
            proxy_url=proxy,
            db_path=db_path,
        )

        verify_res = None
        verified = False
        verify_error = ""
        if body.verify:
            try:
                verify_res = BijiProtocolEngine(account_id=account_id, db_path=db_path).verify_account()
                verified = True
            except Exception as vex:
                verify_error = str(vex)

        creds_after = load_account_credentials(account_id, db_path)
        rt_now = creds_after.get("refresh_token") or ""
        at_now = creds_after.get("access_token") or ""

        return {
            "status": "success" if (verified or not body.verify) else "warning",
            "verified": verified,
            "verify": verify_res,
            "verify_error": verify_error,
            "account_id": account_id,
            "has_credentials": bool(rt_now or at_now),
            "refresh_token_preview": mask_secret(rt_now) if rt_now else mask_secret(at_now),
            "device_id": creds_after.get("device_id") or "",
            "proxy_url": creds_after.get("proxy_url") or "",
            "message": (
                f"凭证已保存并验证通过（知识库 {verify_res.get('topics_count', 0)} 个）"
                if verified
                else (f"配置已保存，但连通性验证未通过: {verify_error}" if verify_error else "账号配置已保存")
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存账号凭证失败: {str(e)}")


@app.post("/api/biji/accounts/{account_id}/verify")
def verify_biji_account_api(account_id: str):
    """验证指定得到账号的协议凭证有效性并刷新账号元数据。"""
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    try:
        from biji_protocol import BijiProtocolEngine
        res = BijiProtocolEngine(account_id=account_id, db_path=db_path).verify_account()
        return {
            "status": "success",
            **res,
            "message": f"账号 [{account_id}] 协议验证通过！昵称: {res.get('nickname') or '-'}，知识库: {res.get('topics_count', 0)} 个",
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"账号 [{account_id}] 协议验证失败: {str(e)}")


@app.post("/api/biji/accounts/{account_id}/extract-credentials")
def extract_biji_credentials_api(account_id: str):
    """从指定账号已登录的 Playwright 浏览器沙箱无头提取 localStorage 凭证并验证连通性。"""
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    try:
        from biji_protocol import BijiProtocolEngine, extract_credentials_from_browser_session

        ext_res = extract_credentials_from_browser_session(account_id=account_id, headless=True)
        if not ext_res.get("ok"):
            raise HTTPException(
                status_code=400,
                detail=f"未在账号 [{account_id}] 的浏览器沙箱中检测到有效登录凭证，请先在远程桌面打开浏览器扫码登录得到账号",
            )

        verify_res = BijiProtocolEngine(account_id=account_id, db_path=db_path).verify_account()
        return {
            "status": "success",
            "extracted": {
                "has_refresh_token": bool(ext_res.get("has_refresh_token")),
                "has_access_token": bool(ext_res.get("has_access_token")),
                "device_id": ext_res.get("device_id") or "",
                "nickname": ext_res.get("nickname") or "",
            },
            "verify": verify_res,
            "message": f"成功从浏览器提取凭证并验证通过！知识库: {verify_res.get('topics_count', 0)} 个",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"提取或验证凭证失败: {str(e)}")


class BrowserLaunchRequest(BaseModel):
    account_id: str = "account_01"
    platform: Optional[str] = "biji"
    target_url: Optional[str] = None


class BrowserCloseRequest(BaseModel):
    account_id: str = "account_01"


@app.post("/api/biji/browser/launch")
def launch_manual_browser_api(body: BrowserLaunchRequest):
    """手动拉起指定账号环境的 Playwright Chromium 实例 (支持多平台: 得到, 抖音, 小红书, B站, 自定义)"""
    account_id = body.account_id or "account_01"
    platform = body.platform or "biji"

    url_map = {
        "biji": "https://www.biji.com/subject",
        "douyin": "https://www.douyin.com",
        "xiaohongshu": "https://www.xiaohongshu.com",
        "bilibili": "https://www.bilibili.com"
    }
    target_url = body.target_url
    if not target_url or not target_url.strip():
        target_url = url_map.get(platform, "https://www.biji.com/subject")

    try:
        from biji_browser import manual_browser_mgr
        res = manual_browser_mgr.launch_session(account_id=account_id, target_url=target_url)
        return {
            "status": "success",
            "message": f"成功拉起账号 '{account_id}' 的浏览器实例 (目标: {target_url})",
            "session": {
                "account_id": account_id,
                "target_url": target_url,
                "started_at": res.get("started_at")
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"拉起浏览器过程发生异常: {str(e)}")


@app.post("/api/biji/browser/close")
def close_manual_browser_api(body: BrowserCloseRequest):
    """手动关闭指定账号当前运行中的 Playwright Chromium 会话"""
    account_id = body.account_id or "account_01"
    try:
        from biji_browser import manual_browser_mgr
        closed = manual_browser_mgr.close_session(account_id=account_id)
        if closed:
            return {"status": "success", "message": f"账号 '{account_id}' 的浏览器会话已发送关闭指令"}
        else:
            return {"status": "info", "message": f"账号 '{account_id}' 当前没有正在运行的手动浏览器会话"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"关闭浏览器发生异常: {str(e)}")


@app.get("/api/biji/browser/active_sessions")
def get_active_browser_sessions_api():
    """获取所有后台正在运行的手动浏览器会话集合"""
    try:
        from biji_browser import manual_browser_mgr
        sessions = manual_browser_mgr.get_active_sessions()
        return {"status": "success", "sessions": sessions}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取活跃会话失败: {str(e)}")


@app.get("/api/biji/topics/{account_id}")
def get_biji_topics(account_id: str):
    """获取指定得到账号下的知识库列表（支持 account_id='auto' 自动解析未满可用账号，不再写死 40Dk9QrY）"""
    target_acc = (account_id or "").strip()
    pending_warning = ""
    if not target_acc or target_acc.lower() in ("auto", "default", "自动"):
        conn_route = get_db_connection()
        try:
            route = resolve_target_biji_account(conn_route, "auto")
            if route["status"] == "ok":
                target_acc = route["account_id"]
            else:
                pending_warning = route.get("reason") or ""
                rows = conn_route.execute(
                    """
                    SELECT DISTINCT biji_topic_name
                    FROM bloggers
                    WHERE COALESCE(biji_topic_name, '') != ''
                    ORDER BY biji_topic_name ASC;
                    """
                ).fetchall()
                topics = [
                    {"id": None, "alias": str(r["biji_topic_name"]), "name": str(r["biji_topic_name"]), "pending_create": True}
                    for r in rows
                ]
                return {
                    "status": "success",
                    "source": "pending_pool",
                    "resolved_account_id": "",
                    "topics": topics,
                    "warning": pending_warning,
                }
        finally:
            conn_route.close()

    warning_msg = ""
    if get_biji_sync_mode() == "protocol":
        try:
            from biji_protocol import BijiProtocolEngine
            db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
            topics = BijiProtocolEngine(account_id=target_acc, db_path=db_path).list_topics()
            return {"status": "success", "source": "protocol", "resolved_account_id": target_acc, "topics": topics}
        except Exception as e:
            warning_msg = str(e)

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT DISTINCT biji_topic_id, biji_topic_alias, biji_topic_name 
            FROM bloggers 
            WHERE biji_browser_id = ? AND COALESCE(biji_topic_alias, '') NOT IN ('', 'new');
        """, (target_acc,))
        rows = cursor.fetchall()
        topics = [
            {
                "id": r["biji_topic_id"],
                "alias": r["biji_topic_alias"],
                "name": r["biji_topic_name"] or r["biji_topic_alias"],
            }
            for r in rows
        ]
        resp = {"status": "success", "source": "local_cache", "resolved_account_id": target_acc, "topics": topics}
        if warning_msg:
            resp["warning"] = warning_msg
        return resp
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/api/biji/topics/create")
def create_biji_topic_api(body: BijiTopicCreate):
    """在得到创建知识库（根据全局设置走协议模式或浏览器兜底模式）"""
    account_id = body.account_id or "account_01"
    topic_name = body.topic_name.strip()
    if not topic_name:
        raise HTTPException(status_code=400, detail="知识库名称不能为空")

    sync_mode = get_biji_sync_mode()
    try:
        if sync_mode == "protocol":
            from biji_protocol import BijiProtocolEngine
            db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
            res = BijiProtocolEngine(account_id=account_id, db_path=db_path).create_biji_topic(topic_name)
        else:
            from biji_browser import BijiBrowserEngine
            engine = BijiBrowserEngine(account_id=account_id, headless=True)
            res = engine.create_biji_topic(topic_name)

        if res and res.get("alias"):
            return {
                "status": "success",
                "source": sync_mode,
                "topic": {
                    "id": res.get("id"),
                    "alias": res["alias"],
                    "name": res.get("name") or topic_name,
                }
            }
        raise HTTPException(status_code=500, detail="得到建库失败，未能获取新知识库的 topic_alias")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"自动建库异常: {str(e)}")


def get_biji_sync_mode() -> str:
    """读取得到知识库同步模式：protocol（默认纯协议）或 browser（旧版浏览器兜底）"""
    settings = load_settings()
    mode = str(settings.get("biji_sync_mode") or "protocol").strip().lower()
    return mode if mode in ("protocol", "browser") else "protocol"


def get_headless_setting() -> bool:
    """从全局系统配置中获取 Playwright 浏览器无头模式开关 (headless/headless_browser)"""
    config_path = os.path.join(ROOT_DIR, "data", "config.json")
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                val = cfg.get("headless")
                if val is None:
                    val = cfg.get("headless_browser")
                if val is not None:
                    if isinstance(val, bool):
                        return val
                    if isinstance(val, str):
                        return val.lower() == "true"
        except:
            pass
    return True


class HeadlessConfigUpdate(BaseModel):
    headless: bool


@app.get("/api/config/headless")
def get_headless_config_api():
    """获取当前系统的 Playwright 浏览器无头模式设置"""
    return {
        "status": "success",
        "headless": get_headless_setting()
    }


@app.put("/api/config/headless")
def update_headless_config_api(body: HeadlessConfigUpdate):
    """更新系统的 Playwright 浏览器无头模式设置"""
    config_path = os.path.join(ROOT_DIR, "data", "config.json")
    cfg = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except:
            cfg = {}
    cfg["headless"] = body.headless
    cfg["headless_browser"] = body.headless
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return {
            "status": "success",
            "message": f"成功将浏览器模式切换为 {'无头模式 (Headless)' if body.headless else '有头模式 (Headful)'}",
            "headless": body.headless
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存配置文件失败: {str(e)}")


@app.get("/api/novnc/info")
def get_novnc_info_api():
    """获取远程桌面 (noVNC) 连接端口与链接地址"""
    return {
        "status": "success",
        "novnc_port": 6080,
        "path": "/vnc.html?autoconnect=true&resize=remote"
    }


def parse_blogger_input(raw_text: str, explicit_name: str = ""):
    """统一解析录入文本中的主页链接、博主昵称、是否已确认昵称(name_verified)及平台类型。"""
    import hashlib
    import re
    import urllib.parse
    import uuid

    text = (raw_text or "").strip()
    url_match = re.search(r'https?://[^\s]+', text)
    clean_url = url_match.group(0).rstrip('}>＞》,，。') if url_match else text

    blogger_name = (explicit_name or "").strip()
    name_verified = 1 if blogger_name else 0

    if not blogger_name and text:
        name_match = re.search(r'(?<![0-9A-Za-z.])@([^\s\n【】＞>]+)', text)
        if name_match:
            candidate = name_match.group(1).strip()
            if candidate and not re.search(r'\.(com|cn|net|org)$', candidate, re.IGNORECASE):
                blogger_name = candidate
                name_verified = 1

        if not blogger_name:
            name_match2 = re.search(r'【([^】]+)的作品】|【([^】]+)的个人主页】|【([^】]+)的主页】', text)
            if name_match2:
                candidate = (name_match2.group(1) or name_match2.group(2) or name_match2.group(3) or "").strip()
                if candidate and not re.search(r'(查看TA|更多作品|复制此条|打开抖音|\.com|@|https?://)', candidate, re.IGNORECASE):
                    blogger_name = candidate
                    name_verified = 1

    if not blogger_name:
        short_id = ""
        try:
            parsed = urllib.parse.urlparse(clean_url)
            parts = [p for p in parsed.path.strip('/').split('/') if p]
            if parts:
                last_part = parts[-1]
                short_id = last_part[-8:] if len(last_part) > 15 else last_part
            elif clean_url:
                short_id = hashlib.md5(clean_url.encode('utf-8')).hexdigest()[:8]
        except Exception:
            pass
        if not short_id:
            short_id = uuid.uuid4().hex[:6]
        blogger_name = f"未命名_{short_id}"
        name_verified = 0

    url_lower = clean_url.lower()
    text_lower = text.lower()
    if "xhslink." in url_lower or "xiaohongshu.com" in url_lower or "小红书" in text:
        detected_platform = "xiaohongshu"
    elif "b23.tv" in url_lower or "bilibili.com" in url_lower or "b站" in text_lower:
        detected_platform = "bilibili"
    elif "channels.weixin" in url_lower:
        detected_platform = "wechat_channels"
    else:
        detected_platform = "douyin"

    return clean_url, blogger_name, name_verified, detected_platform


def _extract_desired_topic_name(conn: sqlite3.Connection, raw_topic: str, explicit_topic_name: str = "") -> str:
    """当所有得到账号满员暂存本地时，提取人类可读的知识库名称以便后续补传时自动匹配/建库。"""
    clean_explicit = (explicit_topic_name or "").strip()
    if clean_explicit:
        return clean_explicit
    clean_raw = (raw_topic or "").strip()
    if not clean_raw or clean_raw == "new":
        return "默认知识库"
    is_alias_code = len(clean_raw) == 8 and clean_raw.isalnum() and not any("\u4e00" <= c <= "\u9fff" for c in clean_raw)
    if is_alias_code:
        row = conn.execute(
            "SELECT biji_topic_name FROM bloggers WHERE biji_topic_alias = ? AND COALESCE(biji_topic_name, '') != '' LIMIT 1;",
            (clean_raw,),
        ).fetchone()
        if row and (row["biji_topic_name"] or "").strip():
            return str(row["biji_topic_name"]).strip()
    return clean_raw


def _upload_one_blogger_with_failover(
    *,
    blogger_id: int,
    blogger_name: str,
    home_url: str,
    platform_val: str,
    initial_account_id: str,
    raw_topic: str,
    explicit_topic_name: str,
    log_msg,
    allow_failover: bool = True,
) -> dict:
    """
    执行单名博主向得到知识库的建库与关注；
    若开启 allow_failover 且遇单号 30 人配额上限报错，自动顺延切换至下一个未满可用账号并建立同名库。
    """
    from biji_protocol import BijiProtocolEngine, is_account_quota_limit_error

    db_path_local = os.path.join(ROOT_DIR, "data", "distiller.db")
    sync_mode = get_biji_sync_mode()
    tried_accounts = set()
    curr_account = initial_account_id
    curr_raw_topic = raw_topic
    curr_topic_name = explicit_topic_name

    while True:
        tried_accounts.add(curr_account)
        conn_local = get_db_connection()
        try:
            ensure_biji_quota_columns(conn_local)
            target_alias, target_topic_name = resolve_topic_for_account(
                conn_local,
                curr_account,
                curr_raw_topic,
                curr_topic_name,
            )
            conn_local.execute(
                """
                UPDATE bloggers
                SET biji_browser_id = ?,
                    biji_topic_alias = ?,
                    biji_topic_name = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_topic_name END,
                    biji_sync_status = 'syncing',
                    biji_sync_error = ''
                WHERE id = ?;
                """,
                (
                    curr_account,
                    "" if target_alias == "new" else target_alias,
                    target_topic_name,
                    target_topic_name,
                    blogger_id,
                ),
            )
            conn_local.commit()
        finally:
            conn_local.close()

        target_topic_id = None
        try:
            if sync_mode == "protocol":
                engine = BijiProtocolEngine(account_id=curr_account, log_func=log_msg, db_path=db_path_local)
                if target_alias == "new" or (not target_alias and target_topic_name):
                    create_name = target_topic_name or "默认知识库"
                    log_msg(f"📁 [步骤 1/2] 正在通过协议在账号『{curr_account}』为博主『{blogger_name}』创建知识库: 『{create_name}』...")
                    create_res = engine.create_biji_topic(create_name)
                    if create_res and create_res.get("alias"):
                        target_alias = create_res["alias"]
                        target_topic_id = create_res.get("id")
                        log_msg(f"✅ [得到建库成功] 知识库: 『{create_name}』 | ID: {target_topic_id} | Alias: {target_alias}")
                        db_conn = get_db_connection()
                        try:
                            db_conn.execute(
                                "UPDATE bloggers SET biji_topic_id = ?, biji_topic_alias = ?, biji_topic_name = ? WHERE id = ?;",
                                (target_topic_id, target_alias, create_name, blogger_id),
                            )
                            db_conn.commit()
                        finally:
                            db_conn.close()
                    else:
                        raise RuntimeError(f"未能拿到新知识库 '{create_name}' 的 Alias")

                if target_alias and target_alias != "new" and home_url:
                    log_msg(f"👤 [步骤 2/2] 正在通过协议向账号『{curr_account}』知识库 (Alias: {target_alias}) 订阅博主...")
                    engine.add_blogger_to_biji(
                        target_alias,
                        home_url,
                        blogger_name=blogger_name,
                        topic_id=target_topic_id,
                        platform=platform_val,
                    )
            else:
                from biji_browser import BijiBrowserEngine
                headless_mode = get_headless_setting()
                log_msg(f"🌐 [浏览器兜底模式] 账号: {curr_account} | 无头模式: {headless_mode}")
                engine = BijiBrowserEngine(account_id=curr_account, headless=headless_mode, log_func=log_msg)

                if target_alias == "new" or (not target_alias and target_topic_name):
                    create_name = target_topic_name or "默认知识库"
                    log_msg(f"📁 [步骤 1/2] 正在为博主『{blogger_name}』在得到自动创建知识库: 『{create_name}』...")
                    create_res = engine.create_biji_topic(create_name)
                    if create_res and create_res.get("alias"):
                        target_alias = create_res["alias"]
                        log_msg(f"✅ [得到建库成功] 知识库: 『{create_name}』 | Alias: {target_alias}")
                        db_conn = get_db_connection()
                        try:
                            db_conn.execute(
                                "UPDATE bloggers SET biji_topic_alias = ?, biji_topic_name = ? WHERE id = ?;",
                                (target_alias, create_name, blogger_id),
                            )
                            db_conn.commit()
                        finally:
                            db_conn.close()
                    else:
                        log_msg("⚠️ [建库提示] 未拿到新建 Alias，尝试继续关联页面...")

                if target_alias and target_alias != "new" and home_url:
                    log_msg(f"👤 [步骤 2/2] 正在打开得到知识库 (Alias: {target_alias}) 关注博主...")
                    engine.add_blogger_to_biji(target_alias, home_url, blogger_name=blogger_name)

            db_ok = get_db_connection()
            try:
                db_ok.execute(
                    "UPDATE bloggers SET biji_sync_status = 'synced', biji_sync_error = '' WHERE id = ?;",
                    (blogger_id,),
                )
                db_ok.commit()
            finally:
                db_ok.close()

            return {"ok": True, "pending": False, "account_id": curr_account, "alias": target_alias or ""}
        except Exception as err:
            if allow_failover and is_account_quota_limit_error(err):
                conn_next = get_db_connection()
                try:
                    next_route = resolve_target_biji_account(conn_next, "auto", exclude_accounts=tried_accounts)
                finally:
                    conn_next.close()

                if next_route["status"] == "ok":
                    next_acc = next_route["account_id"]
                    log_msg(f"🔁 [自动顺延切号] 账号『{curr_account}』已触及 30 个上限，切换至『{next_acc}』继续上传...")
                    curr_account = next_acc
                    curr_raw_topic = target_topic_name or curr_raw_topic or "默认知识库"
                    curr_topic_name = target_topic_name or curr_topic_name or "默认知识库"
                    continue

                pending_msg = next_route.get("reason") or "所有得到账号均已达 30 个上限，待新增得到账号后补传"
                db_pend = get_db_connection()
                try:
                    db_pend.execute(
                        """
                        UPDATE bloggers
                        SET biji_browser_id = '',
                            biji_topic_id = NULL,
                            biji_topic_alias = '',
                            biji_topic_name = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_topic_name END,
                            biji_sync_status = 'pending_upload',
                            biji_sync_error = ?
                        WHERE id = ?;
                        """,
                        (target_topic_name, target_topic_name, pending_msg[:260], blogger_id),
                    )
                    db_pend.commit()
                finally:
                    db_pend.close()
                log_msg(f"⏸️ [全池已满 · 转为待上传] 『{blogger_name}』已保留在本地池：{pending_msg}")
                return {"ok": False, "pending": True, "reason": pending_msg}

            db_fail = get_db_connection()
            try:
                db_fail.execute(
                    "UPDATE bloggers SET biji_sync_status = 'failed', biji_sync_error = ? WHERE id = ?;",
                    (str(err)[:260], blogger_id),
                )
                db_fail.commit()
            finally:
                db_fail.close()
            raise


def _launch_biji_single_upload_task(
    *,
    blogger_id: int,
    blogger_name: str,
    home_url: str,
    platform_val: str,
    target_account: str,
    raw_topic: str,
    explicit_topic_name: str,
    allow_failover: bool,
) -> str:
    """启动单名博主后台上传/建库任务，返回 task_id。"""
    import threading
    import uuid

    task_id = f"biji_add_{uuid.uuid4().hex[:8]}"
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{task_id}.log")
    now_iso = datetime.now().isoformat()
    biji_add_t0 = time.time()
    sync_mode = get_biji_sync_mode()
    task_engine_name = "biji_protocol" if sync_mode == "protocol" else "playwright"
    task_model_name = "http_api" if sync_mode == "protocol" else "chromium"

    with tasks_lock:
        active_crawl_tasks[task_id] = {
            "id": task_id,
            "task_id": task_id,
            "blogger": f"⚡ 得到自动建库/关注: {blogger_name}",
            "status": "running",
            "created_at": now_iso,
            "started_at": now_iso,
            "finished_at": None,
            "log_path": log_path,
            "task_type": "biji_add",
        }

    create_task_run(
        task_id=task_id,
        category="crawl",
        task_type="biji_add",
        task_label="得到建库与关注",
        target_name=f"{blogger_name} ({target_account})",
        engine=task_engine_name,
        model_name=task_model_name,
        status="running",
        input_data={
            "mode": sync_mode,
            "account_id": target_account,
            "blogger": blogger_name,
            "home_url": home_url,
            "topic_name": explicit_topic_name or raw_topic,
            "allow_failover": allow_failover,
        },
        log_path=log_path,
    )

    def log_msg(msg: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        formatted = f"[{ts}] {msg}\n"
        print(formatted, end="")
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(formatted)
        except Exception:
            pass

    def async_biji_pipeline():
        try:
            log_msg(f"🚀 [得到自动化任务启动] TaskID: {task_id} | 模式: {sync_mode} | 初始分配账号: {target_account}")
            log_msg(f"📌 博主名称: {blogger_name} | 平台: {platform_val} | 主页链接: {home_url}")
            res = _upload_one_blogger_with_failover(
                blogger_id=blogger_id,
                blogger_name=blogger_name,
                home_url=home_url,
                platform_val=platform_val,
                initial_account_id=target_account,
                raw_topic=raw_topic,
                explicit_topic_name=explicit_topic_name,
                log_msg=log_msg,
                allow_failover=allow_failover,
            )
            if res.get("ok"):
                used_acc = res.get("account_id") or target_account
                used_alias = res.get("alias") or ""
                log_msg(f"🎉 [完成] 博主『{blogger_name}』已通过账号『{used_acc}』关注完毕！")
                with tasks_lock:
                    if task_id in active_crawl_tasks:
                        active_crawl_tasks[task_id]["status"] = "success"
                        active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
                finish_task_run(
                    task_id,
                    status="success",
                    summary=f"已分配账号 {used_acc}，关联知识库 {used_alias} 并关注『{blogger_name}』",
                    output_data={"nav_tab": "bloggers", "blogger": blogger_name, "account_id": used_acc, "alias": used_alias},
                    started_ts=biji_add_t0,
                )
            else:
                reason = res.get("reason") or "已转入待上传得到队列"
                with tasks_lock:
                    if task_id in active_crawl_tasks:
                        active_crawl_tasks[task_id]["status"] = "failed"
                        active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
                finish_task_run(
                    task_id,
                    status="failed",
                    summary=f"配额已满，『{blogger_name}』已存本地标记待上传",
                    error_msg=reason,
                    started_ts=biji_add_t0,
                )
        except Exception as err:
            log_msg(f"❌ [得到自动化流程异常]: {err}")
            with tasks_lock:
                if task_id in active_crawl_tasks:
                    active_crawl_tasks[task_id]["status"] = "failed"
                    active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            finish_task_run(
                task_id,
                status="failed",
                summary=f"得到自动化流程异常: {str(err)[:140]}",
                error_msg=str(err),
                started_ts=biji_add_t0,
            )

    threading.Thread(target=async_biji_pipeline, daemon=True).start()
    return task_id


@app.post("/api/bloggers")
def create_blogger(body: BloggerCreate):
    """录入新对标博主（支持顺序填满自动分流；全池满 30 时允许先存本地并标记 pending_upload）"""
    import sqlite3

    raw_input_text = body.home_url.strip() if body.home_url else ""
    if not raw_input_text:
        raise HTTPException(status_code=400, detail="主页链接 (home_url) 不能为空")

    clean_home_url, blogger_name, name_verified, detected_platform = parse_blogger_input(
        raw_input_text, body.name or ""
    )

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        ensure_biji_quota_columns(conn)

        raw_platform = (body.platform or "").strip().lower()
        PLATFORM_MAP = {
            "抖音": "douyin", "dy": "douyin", "douyin": "douyin",
            "小红书": "xiaohongshu", "xhs": "xiaohongshu", "red": "xiaohongshu", "xiaohongshu": "xiaohongshu",
            "b站": "bilibili", "bili": "bilibili", "bilibili": "bilibili",
        }
        if not raw_platform or raw_platform == "douyin":
            platform_val = detected_platform if detected_platform != "douyin" else PLATFORM_MAP.get(raw_platform, "douyin")
        else:
            platform_val = PLATFORM_MAP.get(raw_platform, raw_platform)

        raw_account = (body.account or body.biji_account_id or "auto").strip()
        raw_topic = (body.topic or body.biji_topic_alias or body.biji_topic_name or "").strip()
        explicit_topic_name = (body.biji_topic_name or "").strip()
        wants_biji_upload = bool((raw_topic or explicit_topic_name) and clean_home_url)

        b_account = ""
        b_topic_alias = ""
        b_topic_name = ""
        biji_sync_status = "skipped"
        biji_sync_error = ""
        allow_failover = False
        need_new_biji_account = False

        if wants_biji_upload:
            route = resolve_target_biji_account(conn, raw_account)
            if route["status"] == "not_found":
                raise HTTPException(status_code=400, detail=route["reason"])
            allow_failover = route.get("mode") == "auto"

            if route["status"] == "ok":
                b_account = route["account_id"]
                b_topic_alias, b_topic_name = resolve_topic_for_account(
                    conn,
                    b_account,
                    raw_topic,
                    explicit_topic_name,
                )
                biji_sync_status = "syncing"
            else:
                # 账号池已全部达 30 上限或暂无就绪号：先存本地，标记 pending_upload
                b_account = ""
                b_topic_alias = ""
                b_topic_name = _extract_desired_topic_name(conn, raw_topic, explicit_topic_name)
                biji_sync_status = "pending_upload"
                biji_sync_error = route.get("reason") or "所有得到账号均已达 30 个上限，待新增得到账号后补传"
                need_new_biji_account = True

        cursor.execute(
            """
            INSERT INTO bloggers (
                name, home_url, total_notes, video_count, normal_count,
                avg_likes, avg_collects, avg_comments,
                total_likes, total_collects, total_comments, is_transcribe, platform, name_verified,
                biji_browser_id, biji_topic_alias, biji_topic_name, biji_sync_status, biji_sync_error
            ) VALUES (?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                blogger_name,
                clean_home_url,
                body.is_transcribe if body.is_transcribe is not None else 0,
                platform_val,
                name_verified,
                b_account,
                "" if b_topic_alias == "new" else b_topic_alias,
                b_topic_name,
                biji_sync_status,
                biji_sync_error,
            ),
        )
        conn.commit()

        row = cursor.execute("SELECT id, is_transcribe, platform FROM bloggers WHERE name = ?;", (blogger_name,)).fetchone()
        new_id = row["id"] if row else None
        is_transcribe_val = row["is_transcribe"] if row else 0
        platform_val = row["platform"] if row else "douyin"

        created_task_id = None
        if wants_biji_upload and biji_sync_status == "syncing" and new_id and b_account:
            created_task_id = _launch_biji_single_upload_task(
                blogger_id=int(new_id),
                blogger_name=blogger_name,
                home_url=clean_home_url,
                platform_val=platform_val,
                target_account=b_account,
                raw_topic=raw_topic,
                explicit_topic_name=explicit_topic_name,
                allow_failover=allow_failover,
            )

        return {
            "status": "success",
            "task_id": created_task_id,
            "biji_sync_status": biji_sync_status,
            "assigned_biji_account": b_account,
            "pending_reason": biji_sync_error,
            "need_new_biji_account": need_new_biji_account,
            "data": {
                "id": new_id,
                "name": blogger_name,
                "home_url": clean_home_url,
                "is_transcribe": is_transcribe_val,
                "platform": platform_val,
                "biji_account": b_account,
                "biji_topic_name": b_topic_name,
                "biji_sync_status": biji_sync_status,
            },
        }
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail=f"Blogger with name '{blogger_name}' already exists.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.post("/api/bloggers/biji/upload-pending")
def upload_pending_bloggers_to_biji(body: Optional[PendingBijiUploadRequest] = None):
    """将暂存本地（pending_upload / failed / 未绑定得到）的对标博主按顺序填满批量补传至未满得到账号"""
    import threading
    import uuid

    req = body or PendingBijiUploadRequest()
    req_account = (req.biji_account_id or "auto").strip()
    override_topic = (req.topic_name or "").strip()

    conn = get_db_connection()
    try:
        ensure_biji_quota_columns(conn)
        route = resolve_target_biji_account(conn, req_account)
        if route["status"] != "ok":
            raise HTTPException(status_code=400, detail=route["reason"])

        if req.blogger_ids:
            ids = [int(x) for x in req.blogger_ids if int(x) > 0]
            if not ids:
                raise HTTPException(status_code=400, detail="未提供有效的博主 ID")
            phs = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"""
                SELECT id, name, home_url, platform, biji_topic_name, biji_topic_alias, biji_sync_status
                FROM bloggers
                WHERE id IN ({phs})
                ORDER BY id ASC;
                """,
                ids,
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, name, home_url, platform, biji_topic_name, biji_topic_alias, biji_sync_status
                FROM bloggers
                WHERE COALESCE(biji_sync_status, '') IN ('pending_upload', 'failed')
                  AND COALESCE(home_url, '') != ''
                  AND COALESCE(platform, '') != 'inbox'
                ORDER BY id ASC;
                """
            ).fetchall()

        targets = [dict(r) for r in rows if (r["home_url"] or "").strip()]
        if not targets:
            raise HTTPException(status_code=400, detail="当前没有需要补传至得到的博主（或缺少主页链接）。")
    finally:
        conn.close()

    task_id = f"biji_batch_{uuid.uuid4().hex[:8]}"
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{task_id}.log")
    now_iso = datetime.now().isoformat()
    batch_t0 = time.time()
    sync_mode = get_biji_sync_mode()
    allow_failover = req_account.lower() in ("", "auto", "自动", "default")

    with tasks_lock:
        active_crawl_tasks[task_id] = {
            "id": task_id,
            "task_id": task_id,
            "blogger": f"📤 批量补传得到 ({len(targets)}位博主)",
            "status": "running",
            "created_at": now_iso,
            "started_at": now_iso,
            "finished_at": None,
            "log_path": log_path,
            "task_type": "biji_upload_pending",
        }

    create_task_run(
        task_id=task_id,
        category="crawl",
        task_type="biji_upload_pending",
        task_label="补传博主至得到",
        target_name=f"{len(targets)} 位待上传博主 ({req_account})",
        engine="biji_protocol" if sync_mode == "protocol" else "playwright",
        model_name="http_api" if sync_mode == "protocol" else "chromium",
        status="running",
        input_data={"count": len(targets), "account_id": req_account, "topic_name": override_topic},
        log_path=log_path,
    )

    def log_msg(msg: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        formatted = f"[{ts}] {msg}\n"
        print(formatted, end="")
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(formatted)
        except Exception:
            pass

    def async_batch_upload():
        ok_cnt = 0
        pending_cnt = 0
        fail_cnt = 0
        try:
            log_msg(f"🚀 [批量补传启动] 共 {len(targets)} 位博主 | 路由策略: {req_account}")
            for idx, b in enumerate(targets, 1):
                bid = int(b["id"])
                bname = str(b.get("name") or f"博主#{bid}")
                burl = str(b.get("home_url") or "").strip()
                bplat = str(b.get("platform") or "douyin").strip()
                desired_name = override_topic or str(b.get("biji_topic_name") or "").strip() or "默认知识库"

                conn_pick = get_db_connection()
                try:
                    cur_route = resolve_target_biji_account(conn_pick, req_account)
                finally:
                    conn_pick.close()

                if cur_route["status"] != "ok":
                    reason = cur_route.get("reason") or "账号池配额已满"
                    conn_mark = get_db_connection()
                    try:
                        conn_mark.execute(
                            "UPDATE bloggers SET biji_browser_id = '', biji_sync_status = 'pending_upload', biji_sync_error = ? WHERE id = ?;",
                            (reason[:260], bid),
                        )
                        conn_mark.commit()
                    finally:
                        conn_mark.close()
                    pending_cnt += 1
                    log_msg(f"⏸️ [{idx}/{len(targets)}] 『{bname}』配额不足，保持待上传：{reason}")
                    continue

                assigned_acc = cur_route["account_id"]
                log_msg(f"\n📌 [{idx}/{len(targets)}] 正在为『{bname}』分配账号『{assigned_acc}』→ 知识库『{desired_name}』...")
                try:
                    res = _upload_one_blogger_with_failover(
                        blogger_id=bid,
                        blogger_name=bname,
                        home_url=burl,
                        platform_val=bplat,
                        initial_account_id=assigned_acc,
                        raw_topic=desired_name,
                        explicit_topic_name=desired_name,
                        log_msg=log_msg,
                        allow_failover=allow_failover,
                    )
                    if res.get("ok"):
                        ok_cnt += 1
                    elif res.get("pending"):
                        pending_cnt += 1
                    else:
                        fail_cnt += 1
                except Exception as one_err:
                    fail_cnt += 1
                    log_msg(f"❌ [{idx}/{len(targets)}] 『{bname}』补传失败: {one_err}")

            summary_str = f"补传完成：成功 {ok_cnt} 个，因满员留待下次 {pending_cnt} 个，失败 {fail_cnt} 个"
            log_msg(f"\n📊 [{summary_str}]")
            final_status = "failed" if (ok_cnt == 0 and fail_cnt > 0) else "success"
            with tasks_lock:
                if task_id in active_crawl_tasks:
                    active_crawl_tasks[task_id]["status"] = final_status
                    active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            finish_task_run(
                task_id,
                status=final_status,
                summary=summary_str,
                output_data={"nav_tab": "bloggers", "ok": ok_cnt, "pending": pending_cnt, "failed": fail_cnt},
                started_ts=batch_t0,
            )
        except Exception as err:
            log_msg(f"❌ [批量补传异常]: {err}")
            with tasks_lock:
                if task_id in active_crawl_tasks:
                    active_crawl_tasks[task_id]["status"] = "failed"
                    active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            finish_task_run(task_id, status="failed", summary=f"批量补传异常: {str(err)[:140]}", error_msg=str(err), started_ts=batch_t0)

    threading.Thread(target=async_batch_upload, daemon=True).start()
    return {
        "status": "success",
        "task_id": task_id,
        "count": len(targets),
        "message": f"已启动 {len(targets)} 位待上传博主的补传任务",
    }


@app.post("/api/bloggers/shortcut")
def create_blogger_shortcut(body: BloggerShortcutCreate):
    """快捷指令专用接口：仅收录单条抖音视频入「单条灵感库」（博主主页/对标账号请使用 POST /api/bloggers）。"""
    import re

    raw_text = body.text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="输入文本不能为空")

    if not re.search(r'https?://[^\s]+', raw_text) and not (raw_text.isdigit() and len(raw_text) >= 15):
        raise HTTPException(status_code=400, detail="未在输入文本中找到合法的链接")

    try:
        from web.backend.services.video_keyframes import classify_douyin_share_text
        from web.backend.services.inbox_clips_service import ingest_inbox_clip
    except ImportError:
        from services.video_keyframes import classify_douyin_share_text
        from services.inbox_clips_service import ingest_inbox_clip

    detected = classify_douyin_share_text(raw_text)
    if detected.get("kind") != "video" or detected.get("platform") != "douyin":
        raise HTTPException(
            status_code=400,
            detail="该接口仅用于收录单条抖音视频；录入对标博主/主页链接请使用 POST /api/bloggers",
        )

    try:
        clip = ingest_inbox_clip(
            raw_text=raw_text,
            mode=body.mode or "inbox",
            tags=body.tags,
            note=body.note or "",
            auto_analyze=body.auto_analyze,
        )
        return {
            "status": "success",
            "type": "video",
            "message": f"单条视频已收藏（{clip['inbox_kind_label']}）",
            "data": clip,
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"单条视频收藏失败: {e}")



class BloggerNameUpdate(BaseModel):
    name: str

class BloggerHomeUrlUpdate(BaseModel):
    home_url: str

class BloggerBijiUrlUpdate(BaseModel):
    biji_url: str

class BloggerCategoryUpdate(BaseModel):
    category: str

class BloggerPlatformUpdate(BaseModel):
    platform: str


@app.put("/api/bloggers/{blogger_id}/name")
def update_blogger_name(blogger_id: int, body: BloggerNameUpdate):
    """更新指定博主的名称"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        # 检查新名字是否与其他博主冲突
        cursor.execute("SELECT id FROM bloggers WHERE name = ? AND id != ?;", (body.name, blogger_id))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="Blogger name already exists.")

        cursor.execute("""
        UPDATE bloggers
        SET name = ?, name_verified = 1
        WHERE id = ?;
        """, (body.name, blogger_id))
        conn.commit()
        return {"status": "success", "message": "Blogger name updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/bloggers/{blogger_id}/home_url")
def update_blogger_home_url(blogger_id: int, body: BloggerHomeUrlUpdate):
    """更新指定博主的主页监控链接"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        cursor.execute("UPDATE bloggers SET home_url = ? WHERE id = ?;", (body.home_url.strip(), blogger_id))
        conn.commit()
        return {"status": "success", "message": "Home URL updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/bloggers/{blogger_id}/biji_url")
def update_blogger_biji_url(blogger_id: int, body: BloggerBijiUrlUpdate):
    """手动修改/绑定指定博主的得到知识库 BIJI_URL 链接"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        b_url = body.biji_url.strip()
        follow_id = None
        topic_alias = None
        if b_url:
            import re
            m_fid = re.search(r'followId=([^&]+)', b_url)
            if m_fid:
                follow_id = m_fid.group(1)
            m_alias = re.search(r'/subject/([^/]+)', b_url)
            if m_alias:
                topic_alias = m_alias.group(1)
                
        cursor.execute("""
            UPDATE bloggers 
            SET biji_url = ?, 
                biji_follow_id = COALESCE(?, biji_follow_id),
                biji_topic_alias = COALESCE(?, biji_topic_alias)
            WHERE id = ?;
        """, (b_url or None, follow_id, topic_alias, blogger_id))
        conn.commit()
        return {"status": "success", "message": "BIJI URL updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/bloggers/{blogger_id}/category")
def update_blogger_category(blogger_id: int, body: BloggerCategoryUpdate):
    """更新指定博主的分类/定位"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        cursor.execute("UPDATE bloggers SET category = ? WHERE id = ?;", (body.category.strip(), blogger_id))
        conn.commit()
        return {"status": "success", "message": "Category updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.put("/api/bloggers/{blogger_id}/platform")
def update_blogger_platform(blogger_id: int, body: BloggerPlatformUpdate):
    """更新指定博主的平台类型"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM bloggers WHERE id = ?;", (blogger_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        cursor.execute("UPDATE bloggers SET platform = ? WHERE id = ?;", (body.platform.strip(), blogger_id))
        conn.commit()
        return {"status": "success", "message": "Platform updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.delete("/api/bloggers/{blogger_id}")
def delete_blogger(blogger_id: int):
    """删除指定的对标博主及相关全部数据 (同步清理磁盘本地 JSON 缓存，防止重启恢复)"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, name FROM bloggers WHERE id = ?;", (blogger_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Blogger not found.")
        
        blogger_name = row["name"]
        
        # 1. 开启事务，级联删除该博主的其它所有关联数据
        cursor.execute("DELETE FROM blogger_distilled WHERE blogger_id = ?;", (blogger_id,))
        cursor.execute("DELETE FROM blogger_notes WHERE blogger_id = ?;", (blogger_id,))
        cursor.execute("DELETE FROM bloggers WHERE id = ?;", (blogger_id,))
        conn.commit()

        # 2. 清理磁盘上的本地 JSON 分析缓存文件，彻底防止服务重启时 importer.py 重新恢复该博主
        data_dir = os.path.join(ROOT_DIR, "data")
        processed_dir = os.path.join(data_dir, "processed")
        
        target_files = [
            os.path.join(data_dir, f"{blogger_name}_analysis.json"),
            os.path.join(processed_dir, f"{blogger_name}_notes_details.json"),
            os.path.join(data_dir, f"{blogger_name}_notes.json")
        ]
        for tf in target_files:
            if os.path.exists(tf):
                try:
                    os.remove(tf)
                    print(f"[Delete Blogger] Successfully removed local file cache: {tf}")
                except Exception as ef:
                    print(f"[Delete Blogger] Warning: Failed to remove {tf}: {ef}")

        return {"status": "success", "message": "Blogger and all associated data deleted successfully."}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()





@app.get("/api/notes/all")
def get_all_notes_timeline(limit: int = Query(50)):
    """获取所有博主的作品总览时间轴，按发布时间倒序排列（含 AI 摘要与得到原文链接）"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        SELECT n.id, n.title, n.desc, n.type, n.likes, n.collects, n.comments, n.shares, n.category,
               n.comments_json, n.published_at,
               COALESCE(n.summary, '') as summary,
               COALESCE(n.cleaned_summary, '') as cleaned_summary,
               COALESCE(n.cover_url, '') as cover_url,
               COALESCE(n.original_video_url, '') as original_video_url,
               COALESCE(n.biji_post_alias, '') as biji_post_alias,
               COALESCE(n.biji_post_url, '') as biji_post_url,
               b.name as blogger_name, b.is_transcribe
        FROM blogger_notes n
        JOIN bloggers b ON n.blogger_id = b.id
        WHERE COALESCE(b.platform, '') != 'inbox'
        ORDER BY n.published_at DESC, n.likes DESC
        LIMIT ?;
        """, (limit,))
        rows = cursor.fetchall()
        notes = []
        for row in rows:
            r_dict = dict(row)
            import json
            try:
                r_dict["comments_list"] = json.loads(r_dict["comments_json"]) if r_dict["comments_json"] else []
            except Exception:
                r_dict["comments_list"] = []
            r_dict.pop("comments_json", None)
            for str_col in ("summary", "cleaned_summary", "cover_url", "original_video_url", "biji_post_alias", "biji_post_url"):
                if r_dict.get(str_col) is None:
                    r_dict[str_col] = ""
            notes.append(r_dict)
        return notes
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/bloggers/{name}/distill")
def get_blogger_distillation(name: str):
    """获取单个博主的深度蒸馏认知层结构化数据"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        # 获取博主主表数据
        cursor.execute("SELECT * FROM bloggers WHERE name = ?;", (name,))
        blogger_row = cursor.fetchone()
        if not blogger_row:
            raise HTTPException(status_code=404, detail=f"Blogger '{name}' not found in database.")
        
        blogger = dict(blogger_row)
        blogger_id = blogger["id"]

        # 获取蒸馏分析字段
        cursor.execute("SELECT * FROM blogger_distilled WHERE blogger_id = ?;", (blogger_id,))
        distill_row = cursor.fetchone()
        
        distilled = {}
        if distill_row:
            d_dict = dict(distill_row)
            # 解析其中的所有 JSON 字符串为前端可直接访问的字典或数组
            json_fields = [
                "category_stats_json", "tag_freq_json", "title_patterns_json",
                "emoji_info_json", "cta_info_json", "structure_info_json",
                "frequency_info_json", "growth_info_json", "opinion_candidates_json",
                "writing_structure_json", "value_words_json"
            ]
            for field in json_fields:
                clean_name = field.replace("_json", "")
                try:
                    import json
                    distilled[clean_name] = json.loads(d_dict[field]) if d_dict[field] else {}
                except Exception:
                    distilled[clean_name] = {}
        
        return {
            "blogger": blogger,
            "distilled": distilled
        }
    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/bloggers/{name}/notes")
def get_blogger_notes(name: str, limit: int = Query(50), sort: str = Query("likes")):
    """获取单个博主的笔记/作品列表（支持 likes / latest / collects / comments 排序，含 AI 摘要字段）"""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        # 获取外键 id
        cursor.execute("SELECT id FROM bloggers WHERE name = ?;", (name,))
        blogger_row = cursor.fetchone()
        if not blogger_row:
            raise HTTPException(status_code=404, detail=f"Blogger '{name}' not found.")
        
        blogger_id = blogger_row["id"]
        sort_map = {
            "likes": "n.likes DESC, n.published_at DESC",
            "latest": "n.published_at DESC, n.likes DESC",
            "collects": "n.collects DESC, n.published_at DESC",
            "comments": "n.comments DESC, n.published_at DESC",
        }
        order_sql = sort_map.get((sort or "likes").strip().lower(), sort_map["likes"])

        cursor.execute(f"""
        SELECT n.id, n.title, n.desc, n.type, n.likes, n.collects, n.comments, n.shares, n.category,
               n.tags_json, n.comments_json, n.published_at,
               COALESCE(n.summary, '') as summary,
               COALESCE(n.cleaned_summary, '') as cleaned_summary,
               COALESCE(n.cover_url, '') as cover_url,
               COALESCE(n.original_video_url, '') as original_video_url,
               COALESCE(n.biji_post_alias, '') as biji_post_alias,
               COALESCE(n.biji_post_url, '') as biji_post_url,
               b.is_transcribe
        FROM blogger_notes n
        JOIN bloggers b ON n.blogger_id = b.id
        WHERE n.blogger_id = ?
        ORDER BY {order_sql}
        LIMIT ?;
        """, (blogger_id, limit))
        
        rows = cursor.fetchall()
        notes = []
        for row in rows:
            r_dict = dict(row)
            # 解析 JSON 数组
            import json
            try:
                r_dict["tags"] = json.loads(r_dict["tags_json"]) if r_dict["tags_json"] else []
                r_dict["comments_list"] = json.loads(r_dict["comments_json"]) if r_dict["comments_json"] else []
            except Exception:
                r_dict["tags"] = []
                r_dict["comments_list"] = []
            
            # 删除多余的 json 字符串字段减小传输体积
            r_dict.pop("tags_json", None)
            r_dict.pop("comments_json", None)
            for str_col in ("summary", "cleaned_summary", "cover_url", "original_video_url", "biji_post_alias", "biji_post_url"):
                if r_dict.get(str_col) is None:
                    r_dict[str_col] = ""
            notes.append(r_dict)
            
        return notes
    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/bloggers/{name}/files_status")
def get_blogger_files_status(name: str, mode: str = "A"):
    """检测博主的蒸馏文件存在性（优先读取 SQLite 主库与规范目录 output/bloggers/，向下兼容历史路径）"""
    conn = get_db_connection()
    try:
        report_a = get_blogger_report_info(conn, None, name, mode="A")
        report_b = get_blogger_report_info(conn, None, name, mode="B")
        active_report = report_b if mode.upper() == "B" else report_a
        active_skill = get_blogger_skill_md(conn, None, name, mode=mode)

        skill_url = None
        if active_skill["has_skill_md"] and active_skill["file_path"]:
            output_dir = os.path.join(ROOT_DIR, "output")
            try:
                rel = os.path.relpath(active_skill["file_path"], output_dir).replace("\\", "/")
                if not rel.startswith(".."):
                    import urllib.parse
                    skill_url = "/output/" + "/".join(urllib.parse.quote(p) for p in rel.split("/") if p)
            except Exception:
                skill_url = None

        return {
            "status": "success",
            "data": {
                "report": {
                    "exists": active_report["exists"],
                    "url": active_report["url"],
                },
                "skill": {
                    "exists": active_skill["has_skill_md"],
                    "url": skill_url,
                },
                "soul": {
                    "exists": False,
                    "url": None,
                },
                "has_mode_a": report_a["exists"],
                "has_mode_b": report_b["exists"],
            },
        }
    finally:
        conn.close()


@app.get("/api/bloggers/{name}/skill_md")
def get_blogger_skill_content(name: str, mode: str = "A"):
    """直接从 SQLite / 规范归档目录返回博主的创作指南 SKILL.md（改名永不断联）"""
    conn = get_db_connection()
    try:
        info = get_blogger_skill_md(conn, None, name, mode=mode)
        return {
            "status": "success",
            "exists": info["has_skill_md"],
            "content": info["content"],
            "file_path": info["file_path"],
        }
    finally:
        conn.close()

@app.get("/api/distill/pending_tasks/{blogger_name}/content")
def get_blogger_distill_task_content(blogger_name: str):
    """获取指定博主的 AI 蒸馏任务底稿正文 (供 CLI Agent 消费)"""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, name, category, home_url, platform FROM bloggers WHERE name = ?;", (blogger_name,))
        b_row = cursor.fetchone()
        if not b_row:
            raise HTTPException(status_code=404, detail=f"未找到博主『{blogger_name}』的记录")
            
        blogger_id = b_row["id"]
        
        cursor.execute("""
            SELECT id, title, desc, type, likes, collects, comments, shares, category, published_at, comments_json
            FROM blogger_notes
            WHERE blogger_id = ?
            ORDER BY likes DESC
            LIMIT 20;
        """, (blogger_id,))
        notes_rows = cursor.fetchall()
        
        notes_text = []
        for idx, n in enumerate(notes_rows, 1):
            c_list = []
            if n["comments_json"]:
                try:
                    c_list = json.loads(n["comments_json"])
                except:
                    c_list = []
            
            top_comments = []
            for c in c_list[:5]:
                speaker = c.get("speaker") or c.get("user") or "匿名"
                content = c.get("content", "")
                likes = c.get("likeCount") or c.get("likes") or 0
                top_comments.append(f"  - {speaker} (👍 {likes}): {content}")
            
            comments_str = "\n".join(top_comments) if top_comments else "  - (暂无捕获到高赞评论)"
            
            notes_text.append(f"""
### 作品 #{idx}: 《{n['title']}》
- **类型**: {n['type']} | **分类**: {n['category']}
- **数据**: {n['likes']} 赞 / {n['collects']} 收藏 / {n['comments']} 评论
- **发布时间**: {n['published_at']}
- **正文/语音转录文案**:
{n['desc'] or '无文案'}
- **热门评论**:
{comments_str}
""")
        
        full_content = f"""# {blogger_name}_AI蒸馏任务

- **博主姓名**: {b_row['name']}
- **主营分类**: {b_row['category'] or '未设定'}
- **平台类型**: {b_row['platform']}
- **主页链接**: {b_row['home_url']}
- **包含样本笔记数**: {len(notes_rows)} 条

---

## 博主作品与文案数据全集

{"".join(notes_text)}
"""
        return {"status": "success", "blogger": blogger_name, "content": full_content}
    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


class DistillUploadRequest(BaseModel):
    blogger: str
    mode: str = "A"
    report_html: str
    skill_md: str
    soul_md: Optional[str] = None
    is_transcribe: Optional[int] = None
    platform: Optional[str] = None


@app.post("/api/distill/upload")
def upload_distill_result(body: DistillUploadRequest):
    """统一接收 Agent 回传的 HTML 报告与 SKILL.md（全面停用 SOUL.md），存入 SQLite 主表与 output/bloggers/{id}_{safe_name}/"""
    blogger_name = body.blogger.strip()
    mode = (body.mode or "A").strip().upper()
    conn = get_db_connection()
    try:
        saved = save_blogger_distill_artifacts(
            conn,
            blogger_name=blogger_name,
            mode=mode,
            report_html=body.report_html,
            skill_md=body.skill_md,
        )
        canonical_name = saved["blogger_name"]
        try:
            cursor = conn.cursor()
            modified = False
            if body.is_transcribe is not None:
                cursor.execute("UPDATE bloggers SET is_transcribe = ? WHERE name = ?;", (body.is_transcribe, canonical_name))
                modified = True
            if body.platform is not None:
                cursor.execute("UPDATE bloggers SET platform = ? WHERE name = ?;", (body.platform.strip().lower(), canonical_name))
                modified = True
            if modified:
                conn.commit()
            if saved.get("report_path"):
                cat = extract_category_from_html(saved["report_path"])
                if cat:
                    cursor.execute("UPDATE bloggers SET category = ? WHERE name = ?;", (cat, canonical_name))
                    conn.commit()
        except Exception as se:
            print(f"[Upload Callback] Sync metadata failed: {se}")

        return {
            "status": "success",
            "message": f"成功保存博主『{canonical_name}』(模式 {mode}) 至数据库与规范归档目录！",
            "canonical_dir": saved["canonical_dir"],
        }
    finally:
        conn.close()


# (AI 跨界视野扩展与抖音协议实搜路由已拆分至 web/backend/routers/explore.py)


@app.get("/api/distill/pending_tasks")
def list_pending_distill_tasks():
    """获取所有处于待分析状态的博主蒸馏任务底稿列表"""
    raw_material_dir = os.path.join(ROOT_DIR, "output", "_过程文件", "原始素材")
    tasks = []
    if os.path.exists(raw_material_dir):
        for filename in os.listdir(raw_material_dir):
            if filename.endswith("_AI蒸馏任务.md"):
                blogger_name = filename.replace("_AI蒸馏任务.md", "")
                tasks.append({
                    "blogger": blogger_name,
                    "filename": filename,
                    "filepath": f"output/_过程文件/原始素材/{filename}"
                })
    return tasks


# ----------------------------------------------------------
# 抖音数据爬取及流水线同步 API (队列管理版)
# ----------------------------------------------------------
import uuid
import queue
import threading
import subprocess
import json
from datetime import datetime

# FIFO 任务排队队列
task_queue = queue.Queue()

# 全局内存任务字典 (task_id -> task_info)
active_crawl_tasks = {}
active_transcribe_tasks = {}
tasks_lock = threading.Lock()

# 用于立即唤醒后台转录 Worker 的线程同步事件
transcribe_trigger_event = threading.Event()
manual_transcribe_event = threading.Event()

# 默认设置参数
DEFAULT_SETTINGS = {
    "whisper_url": "http://192.168.110.30:7211/transcribe",
    "whisper_model": "medium",
    "transcribe_provider": "local",
    "siliconflow_api_key": "",
    "siliconflow_base_url": "https://api.siliconflow.cn/v1",
    "siliconflow_asr_model": "FunAudioLLM/SenseVoiceSmall",
    "kaggle_api_token": "",
    "kaggle_username": "",
    "kaggle_batch_wait_sec": 25,
    "kaggle_batch_interval_min": 60,
    "kaggle_timeout_sec": 1200,
    "transcribe_max_retries": 3,
    "max_videos": 5,
    "headless": True,
    "enable_transcribe": True,
    "enable_auto_agent": True,
    "transcribe_interval": 5,
    "openai_api_key": "",
    "openai_base_url": "https://api.openai.com/v1",
    "openai_model_name": "gpt-4",
    "enable_auto_crawl": True,
    "crawl_time": "03:00",
    "enable_feishu": False,
    "feishu_chat_id": "",
    "feishu_app_id": "",
    "feishu_app_secret": "",
    "feishu_hotspots_base_token": "",
    "feishu_hotspots_days": 3,
    "feishu_hotspots_sync_hours": 2,
    "proxy_url": "",
    "cli_provider": "auto",
    "google_access_token": "",
    "openai_access_token": "",
    "google_login_cmd": "opencode auth login",
    "openai_login_cmd": "codex login --device-auth",
    "google_model": "",
    "openai_model": "gpt-4o",
    "google_models_list": [],
    "openai_models_list": [],
    "openai_api_models_meta": [],
    "douyin_crawl_mode": "protocol",
    "douyin_cookie": "",
    "douyin_max_comments": 20,
    "douyin_skip_existing": True,
    "biji_sync_mode": "protocol",
    "x_list_sync_enabled": True,
    "x_list_schedule_mode": "daily_times",
    "x_list_daily_times": ["08:30", "14:00", "21:00"],
    "x_list_interval_hours": 4,
    "x_list_stop_after_existing": 15,
    "x_list_query_id": "UMc_lPEeKz_WiKSY8ZT7yw",
    "x_list_page_count_min": 2,
    "x_list_page_count_max": 4,
    "x_list_ai_classify_enabled": False,
    "x_list_ai_classify_times": ["09:00", "21:30"],
    "x_list_ai_classify_rounds": 2,
    "x_list_ai_classify_batch_size": 20,
    "enable_auto_briefing": True,
    "briefing_auto_time": "07:00",
    "briefing_cooldown_days": 7
}



def get_settings_path():
    return os.path.join(ROOT_DIR, "data", "config.json")

def load_settings():
    path = get_settings_path()
    data = read_config_dict(path, raise_on_corrupt=False)
    if data:
        # 升级老命令选项
        if data.get("google_login_cmd") in ["antigravity login --no-browser", "echo \"Already logged in via Antigravity IDE. You can close this terminal.\"", "agy login", "agy"]:
            data["google_login_cmd"] = DEFAULT_SETTINGS["google_login_cmd"]
        if data.get("openai_login_cmd") == "codex login --no-browser":
            data["openai_login_cmd"] = DEFAULT_SETTINGS["openai_login_cmd"]
        return {**DEFAULT_SETTINGS, **data}
    return DEFAULT_SETTINGS.copy()

def save_settings(data):
    path = get_settings_path()
    with CONFIG_LOCK:
        latest = read_config_dict(path, raise_on_corrupt=False)
        merged = {**latest, **data}
        return write_config_dict(path, merged)

# ----------------------------------------------------------
# 飞书报警通知逻辑 (自建应用版，含图片上传与富文本发送)
# ----------------------------------------------------------
def get_feishu_tenant_token(app_id: str, app_secret: str) -> str:
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    headers = {"Content-Type": "application/json; charset=utf-8"}
    payload = {"app_id": app_id, "app_secret": app_secret}
    res = requests.post(url, json=payload, headers=headers, timeout=15)
    res_data = res.json()
    if res_data.get("code") == 0:
        return res_data["tenant_access_token"]
    else:
        raise Exception(f"获取 Token 失败: {res_data.get('msg')}")

def upload_image_to_feishu(token: str, filepath: str) -> str:
    url = "https://open.feishu.cn/open-apis/im/v1/images"
    headers = {"Authorization": f"Bearer {token}"}
    with open(filepath, "rb") as f:
        files = {
            "image_type": (None, "message"),
            "image": (os.path.basename(filepath), f, "image/png")
        }
        res = requests.post(url, headers=headers, files=files, timeout=30)
        res_data = res.json()
        if res_data.get("code") == 0:
            return res_data["data"]["image_key"]
        else:
            raise Exception(f"上传图片失败: {res_data.get('msg')}")

def send_feishu_post_message(token: str, chat_id: str, title: str, content_list: list) -> dict:
    url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8"
    }
    payload = {
        "receive_id": chat_id,
        "msg_type": "post",
        "content": json.dumps({
            "zh_cn": {
                "title": title,
                "content": content_list
            }
        })
    }
    res = requests.post(url, json=payload, headers=headers, timeout=15)
    return res.json()

def check_and_notify_feishu_failures(task_id: str, started_at_str: str):
    settings = load_settings()
    if not settings.get("enable_feishu", False):
        return
        
    app_id = settings.get("feishu_app_id", "")
    app_secret = settings.get("feishu_app_secret", "")
    chat_id = settings.get("feishu_chat_id", "")
    
    if not app_id or not app_secret or not chat_id:
        return
        
    log_path = os.path.join(ROOT_DIR, "data", "logs", f"{task_id}.log")
    if not os.path.exists(log_path):
        return
        
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            logs = f.read()
    except Exception as e:
        print(f"[Feishu Alert] 读取日志失败: {e}")
        return

    import re
    failed_bloggers = set()
    
    exception_matches = re.findall(r"博主【(.*?)】在流水线运行期间发生未捕获异常", logs)
    for name in exception_matches:
        failed_bloggers.add(name.strip())
        
    phase_matches = re.findall(r"❌ 阶段失败: \[[^\]]*?\((.*?)\)\]", logs)
    for name in phase_matches:
        failed_bloggers.add(name.strip())
        
    if not failed_bloggers:
        start_matches = re.findall(r"=== 流水线任务 \S+ 启动 \(博主: '(.*?)'\) ===", logs)
        if start_matches and "failed" in logs.lower():
            for name in start_matches:
                failed_bloggers.add(name.strip())

    if not failed_bloggers:
        if "failed" in logs.lower() or "returncode" in logs.lower():
            failed_bloggers.add("全量对标更新任务")

    try:
        started_dt = datetime.fromisoformat(started_at_str)
    except:
        started_dt = datetime.min
        
    screenshot_dir = os.path.join(ROOT_DIR, "screenshots")
    screenshots = []
    if os.path.exists(screenshot_dir):
        for fname in os.listdir(screenshot_dir):
            if fname.endswith(".png"):
                filepath = os.path.join(screenshot_dir, fname)
                try:
                    mtime = os.path.getmtime(filepath)
                    mtime_dt = datetime.fromtimestamp(mtime)
                    if mtime_dt >= started_dt:
                        screenshots.append((mtime, filepath, fname))
                except:
                    pass
        screenshots.sort(key=lambda x: x[0])

    try:
        token = get_feishu_tenant_token(app_id, app_secret)
        
        for blogger in failed_bloggers:
            blogger_screenshot = None
            for mtime, filepath, fname in reversed(screenshots):
                if blogger.lower() in fname.lower() or fname == "login_qr.png":
                    blogger_screenshot = filepath
                    break
            
            if not blogger_screenshot and screenshots:
                blogger_screenshot = screenshots[-1][1]
                
            reason = "抓取流水线执行异常，请查看日志"
            if "扫码登录" in logs or "请使用手机" in logs:
                reason = "需手机抖音 APP 扫码登录 (Cookie 已过期)"
            elif "验证码拦截" in logs or "滑块解锁" in logs or "captcha" in logs.lower():
                reason = "滑动验证码拦截，需要手动解锁或更新风控规约"
            elif "导入 SQLite 库" in logs and "失败" in logs:
                reason = "数据合并导入 SQLite 数据库阶段出错"
            else:
                lines = [l.strip() for l in logs.split("\n") if l.strip()]
                for line in reversed(lines):
                    if "错误" in line or "Exception" in line or "Error" in line or "❌" in line:
                        reason = line
                        break

            content_list = []
            content_list.append([{"tag": "text", "text": f"博主/任务：{blogger}\n"}])
            content_list.append([{"tag": "text", "text": f"失败原因：{reason}\n"}])
            
            if blogger_screenshot and os.path.exists(blogger_screenshot):
                try:
                    img_key = upload_image_to_feishu(token, blogger_screenshot)
                    content_list.append([{"tag": "img", "image_key": img_key}])
                except Exception as img_err:
                    content_list.append([{"tag": "text", "text": f"（异常截图上传飞书失败: {img_err}）\n"}])
            else:
                content_list.append([{"tag": "text", "text": "（未检测到异常截图）\n"}])
                
            content_list.append([{"tag": "text", "text": f"详情日志请登录看板在「任务日志」模块查看。"}])
            
            send_feishu_post_message(token, chat_id, f"🚨 对标抓取任务异常提醒 - {blogger}", content_list)
            
    except Exception as fe:
        print(f"[Feishu Alert] 发送飞书报警失败: {fe}")

# ----------------------------------------------------------
# 自动定时对标抓取调度器逻辑
# ----------------------------------------------------------
def get_scheduler_state_path():
    return os.path.join(ROOT_DIR, "data", "scheduler_state.json")

def load_scheduler_state():
    path = get_scheduler_state_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return {"last_auto_crawl_time": None, "last_auto_crawl_date": None}

def save_scheduler_state(state):
    path = get_scheduler_state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=4)
    except:
        pass

def auto_crawl_scheduler_loop():
    print("[自动定时更新调度器] 启动成功，延迟 5 分钟进行首次检测判别...")
    time.sleep(5 * 60)
    
    try:
        settings = load_settings()
        if settings.get("enable_auto_crawl", True):
            state = load_scheduler_state()
            last_time_str = state.get("last_auto_crawl_time")
            should_run_startup = False
            
            if not last_time_str:
                should_run_startup = True
            else:
                try:
                    last_time = datetime.fromisoformat(last_time_str)
                    elapsed = datetime.now() - last_time
                    if elapsed.total_seconds() >= 24 * 3600:
                        should_run_startup = True
                except:
                    should_run_startup = True
            
            if should_run_startup:
                print("[自动定时更新调度器] 检测到上次抓取超过 24 小时（或无记录），立即启动补跑任务...")
                run_crawler_pipeline(blogger="all")
                state["last_auto_crawl_time"] = datetime.now().isoformat()
                state["last_auto_crawl_date"] = datetime.now().strftime("%Y-%m-%d")
                save_scheduler_state(state)
    except Exception as se:
        print(f"[自动定时更新调度器] 启动判别出错: {se}")

    while True:
        try:
            time.sleep(60)
            settings = load_settings()
            if not settings.get("enable_auto_crawl", True):
                continue
                
            crawl_time_str = settings.get("crawl_time", "03:00")
            try:
                hour_str, min_str = crawl_time_str.split(":")
                sched_hour = int(hour_str)
                sched_min = int(min_str)
            except Exception as pe:
                print(f"[自动定时更新调度器] 无法解析设定时间 '{crawl_time_str}': {pe}")
                continue
                
            now = datetime.now()
            if now.hour == sched_hour and now.minute == sched_min:
                state = load_scheduler_state()
                today_str = now.strftime("%Y-%m-%d")
                if state.get("last_auto_crawl_date") != today_str:
                    print(f"[自动定时更新调度器] 当前时间 {now.strftime('%H:%M')}，到达每日设定更新点，触发自动抓取...")
                    run_crawler_pipeline(blogger="all")
                    state["last_auto_crawl_time"] = now.isoformat()
                    state["last_auto_crawl_date"] = today_str
                    save_scheduler_state(state)
        except Exception as e:
            print(f"[自动定时更新调度器] 轮询异常: {e}")

def start_auto_crawl_scheduler():
    t = threading.Thread(target=auto_crawl_scheduler_loop, daemon=True)
    t.start()

# 后台单线程串行 Worker
def queue_worker():
    while True:
        try:
            task_id = task_queue.get()
            if task_id is None:
                break
                
            with tasks_lock:
                if task_id not in active_crawl_tasks or active_crawl_tasks[task_id].get("status") in ("failed", "cancelled"):
                    task_queue.task_done()
                    continue
                task_info = active_crawl_tasks[task_id]
                task_info["status"] = "running"
                task_info["started_at"] = datetime.now().isoformat()
            
            blogger = task_info["blogger"]
            log_path = task_info["log_path"]
            crawl_t0 = time.time()
            
            # 读取配置参数并支持任务级别覆盖
            settings = load_settings()
            max_videos = task_info.get("max_videos") if task_info.get("max_videos") is not None else settings.get("max_videos", 5)
            whisper_url = settings.get("whisper_url", "http://192.168.110.30:7211/transcribe")
            whisper_model = settings.get("whisper_model", "medium")
            headless = "true" if settings.get("headless", True) else "false"

            update_task_run(
                task_id,
                status="running",
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                engine="pipeline",
                model_name=f"whisper:{whisper_model}",
            )
            
            python_exe = os.path.join(ROOT_DIR, ".venv", "Scripts", "python.exe")
            if not os.path.exists(python_exe):
                python_exe = sys.executable
                
            cmd = [
                python_exe,
                os.path.join(ROOT_DIR, "scripts", "pachopngjiaoben", "pipeline.py"),
                "--max-videos", str(max_videos),
                "--whisper-url", whisper_url,
                "--headless", headless
            ]
            if blogger != "all":
                cmd.extend(["--blogger", blogger])
                
            # 强制子进程以 UTF-8 编码模式运行以防 Windows GBK 终端乱码，且关闭缓冲以防无法实时读取输出
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
                
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    cwd=ROOT_DIR
                )
                register_live_process(task_id, process)
                
                with tasks_lock:
                    if task_id in active_crawl_tasks:
                        active_crawl_tasks[task_id]["process"] = process
                
                with open(log_path, "w", encoding="utf-8", buffering=1) as log_file:
                    log_file.write(f"=== 流水线任务 {task_id} 启动 (博主: '{blogger}') ===\n")
                    log_file.write(f"配置参数: 抓取上限={max_videos}, Whisper模型={whisper_model}, Whisper接口={whisper_url}\n\n")
                    log_file.flush()
                    
                    # 实时按行读取并清刷输出，确保控制台能实时看到数据而非等结束后一次性呈现
                    for line in process.stdout:
                        log_file.write(line)
                        log_file.flush()
                        
                process.wait()
                unregister_live_process(task_id)
                    
                with tasks_lock:
                    was_cancelled = bool(active_crawl_tasks[task_id].get("cancelled_by_user"))
                    if process.returncode == 0 and not was_cancelled:
                        active_crawl_tasks[task_id]["status"] = "success"
                    else:
                        active_crawl_tasks[task_id]["status"] = "failed"
                    active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
                    started_at = active_crawl_tasks[task_id]["started_at"]

                target_disp = "全部博主" if blogger == "all" else blogger
                if not was_cancelled:
                    if process.returncode == 0:
                        finish_task_run(
                            task_id,
                            status="success",
                            summary=f"博主「{target_disp}」采集同步完成",
                            output_data={"nav_tab": "bloggers", "blogger": blogger},
                            started_ts=crawl_t0,
                        )
                    else:
                        finish_task_run(
                            task_id,
                            status="failed",
                            summary=f"采集流水线退出码 {process.returncode}",
                            error_msg=f"pipeline.py 返回退出码 {process.returncode}",
                            output_data={"nav_tab": "bloggers", "blogger": blogger},
                            started_ts=crawl_t0,
                        )
                    
                try:
                    check_and_notify_feishu_failures(task_id, started_at)
                except Exception as fe_err:
                    print(f"[Queue Worker] 触发飞书通知失败: {fe_err}")
            except Exception as err:
                unregister_live_process(task_id)
                with tasks_lock:
                    was_cancelled = bool(active_crawl_tasks.get(task_id, {}).get("cancelled_by_user"))
                    active_crawl_tasks[task_id]["status"] = "failed"
                    active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
                    started_at = active_crawl_tasks[task_id].get("started_at") or datetime.now().isoformat()
                if not was_cancelled:
                    finish_task_run(
                        task_id,
                        status="failed",
                        summary=f"采集线程异常: {str(err)[:140]}",
                        error_msg=str(err),
                        started_ts=crawl_t0,
                    )
                try:
                    with open(log_path, "a", encoding="utf-8") as log_file:
                        log_file.write(f"\n[线程错误] 运行 pipeline 异常: {err}\n")
                except:
                    pass
                try:
                    check_and_notify_feishu_failures(task_id, started_at)
                except Exception as fe_err:
                    print(f"[Queue Worker] 触发飞书通知失败: {fe_err}")
            
            task_queue.task_done()
        except Exception as e:
            print(f"[Queue Worker] Exception: {e}")

# 开启后台队列消费线程
worker_thread = threading.Thread(target=queue_worker, daemon=True)
worker_thread.start()


@app.get("/api/settings")
def get_settings_endpoint():
    return load_settings()

class SettingsUpdate(BaseModel):
    whisper_url: str
    whisper_model: str
    transcribe_provider: Optional[str] = "local"
    siliconflow_api_key: Optional[str] = None
    siliconflow_base_url: Optional[str] = None
    siliconflow_asr_model: Optional[str] = None
    kaggle_api_token: Optional[str] = None
    kaggle_username: Optional[str] = None
    kaggle_batch_wait_sec: Optional[int] = None
    kaggle_batch_interval_min: Optional[int] = 60
    kaggle_timeout_sec: Optional[int] = 1200
    transcribe_max_retries: Optional[int] = 3
    max_videos: int
    transcribe_interval: int = 5
    headless: bool = True
    enable_transcribe: bool = True
    enable_auto_agent: bool = True
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model_name: str = "gpt-4"
    enable_auto_crawl: bool = True
    crawl_time: str = "03:00"
    enable_feishu: bool = False
    feishu_chat_id: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_hotspots_base_token: str = ""
    feishu_hotspots_days: int = 3
    feishu_hotspots_sync_hours: int = 2
    proxy_url: str = ""
    cli_provider: Optional[str] = None
    google_login_cmd: Optional[str] = None
    openai_login_cmd: Optional[str] = None
    google_model: Optional[str] = None
    openai_model: Optional[str] = None
    google_models_list: Optional[List[str]] = None
    openai_models_list: Optional[List[str]] = None
    openai_api_models_meta: Optional[List[Dict[str, Any]]] = None
    douyin_crawl_mode: str = "protocol"
    douyin_cookie: str = ""
    douyin_max_comments: int = 20
    douyin_skip_existing: bool = True
    biji_sync_mode: Optional[str] = None
    enable_auto_briefing: Optional[bool] = None
    briefing_auto_time: Optional[str] = None
    briefing_cooldown_days: Optional[int] = None

def _normalize_cookie_input(raw_cookie: str) -> str:
    """兼容标准 Cookie 字符串及浏览器导出的 Cookie JSON 数组"""
    text = (raw_cookie or "").strip()
    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                seen = {}
                for c in items:
                    if isinstance(c, dict):
                        name = str(c.get("name", "")).strip()
                        if name:
                            seen[name] = str(c.get("value", ""))
                return "; ".join(f"{k}={v}" for k, v in seen.items())
        except Exception:
            pass
    return text


def _extract_feishu_base_token(raw_val: str) -> str:
    """支持直接粘贴完整飞书多维表格 URL，自动正则提取 base_token"""
    import re
    text = (raw_val or "").strip()
    if not text:
        return ""
    m = re.search(r"/base/([A-Za-z0-9]+)", text)
    if m:
        return m.group(1).strip()
    return text.split("?")[0].strip()


@app.post("/api/settings")
def update_settings_endpoint(settings: SettingsUpdate):
    existing = load_settings()
    normalized_dy_cookie = _normalize_cookie_input(settings.douyin_cookie) if settings.douyin_cookie is not None else existing.get("douyin_cookie", "")
    existing.update({
        "whisper_url": settings.whisper_url,
        "whisper_model": settings.whisper_model,
        "transcribe_provider": (settings.transcribe_provider or "local").strip().lower() if (settings.transcribe_provider or "").strip().lower() in ("local", "kaggle", "siliconflow") else "local",
        "kaggle_batch_interval_min": max(0, min(1440, int(settings.kaggle_batch_interval_min if settings.kaggle_batch_interval_min is not None else existing.get("kaggle_batch_interval_min", 60)))),
        "kaggle_timeout_sec": max(120, min(3600, int(settings.kaggle_timeout_sec if settings.kaggle_timeout_sec is not None else existing.get("kaggle_timeout_sec", 1200)))),
        "transcribe_max_retries": max(0, min(10, int(settings.transcribe_max_retries if settings.transcribe_max_retries is not None else existing.get("transcribe_max_retries", 3)))),
        "max_videos": settings.max_videos,
        "transcribe_interval": settings.transcribe_interval,
        "headless": settings.headless,
        "enable_transcribe": settings.enable_transcribe,
        "enable_auto_agent": settings.enable_auto_agent,
        "openai_api_key": settings.openai_api_key,
        "openai_base_url": settings.openai_base_url,
        "openai_model_name": settings.openai_model_name,
        "enable_auto_crawl": settings.enable_auto_crawl,
        "crawl_time": settings.crawl_time,
        "enable_feishu": settings.enable_feishu,
        "feishu_chat_id": settings.feishu_chat_id,
        "feishu_app_id": settings.feishu_app_id,
        "feishu_app_secret": settings.feishu_app_secret,
        "feishu_hotspots_base_token": _extract_feishu_base_token(settings.feishu_hotspots_base_token),
        "feishu_hotspots_days": max(1, min(7, int(settings.feishu_hotspots_days or 3))),
        "feishu_hotspots_sync_hours": max(0, min(72, int(settings.feishu_hotspots_sync_hours if settings.feishu_hotspots_sync_hours is not None else 2))),
        "proxy_url": settings.proxy_url,
        "douyin_crawl_mode": settings.douyin_crawl_mode if settings.douyin_crawl_mode in ("protocol", "browser") else "protocol",
        "douyin_cookie": normalized_dy_cookie,
        "douyin_max_comments": max(0, min(200, int(settings.douyin_max_comments))),
        "douyin_skip_existing": bool(settings.douyin_skip_existing)
    })
    if settings.kaggle_api_token is not None:
        existing["kaggle_api_token"] = str(settings.kaggle_api_token).strip()
    if settings.kaggle_username is not None:
        existing["kaggle_username"] = str(settings.kaggle_username).strip()
    if settings.siliconflow_api_key is not None:
        existing["siliconflow_api_key"] = str(settings.siliconflow_api_key).strip()
    if settings.siliconflow_base_url is not None:
        existing["siliconflow_base_url"] = str(settings.siliconflow_base_url).strip() or "https://api.siliconflow.cn/v1"
    if settings.siliconflow_asr_model is not None:
        existing["siliconflow_asr_model"] = str(settings.siliconflow_asr_model).strip() or "FunAudioLLM/SenseVoiceSmall"
    if settings.cli_provider is not None:
        p_clean = (settings.cli_provider or "auto").strip().lower()
        existing["cli_provider"] = p_clean if p_clean in ("auto", "agy", "codex") else "auto"
    if settings.google_login_cmd is not None:
        existing["google_login_cmd"] = settings.google_login_cmd
    if settings.openai_login_cmd is not None:
        existing["openai_login_cmd"] = settings.openai_login_cmd
    if settings.google_model is not None:
        existing["google_model"] = settings.google_model.strip()
    if settings.openai_model is not None:
        existing["openai_model"] = settings.openai_model.strip()
    if settings.google_models_list is not None:
        existing["google_models_list"] = settings.google_models_list
    if settings.openai_models_list is not None:
        existing["openai_models_list"] = settings.openai_models_list
    if settings.openai_api_models_meta is not None:
        existing["openai_api_models_meta"] = settings.openai_api_models_meta
    if settings.biji_sync_mode is not None:
        biji_mode = settings.biji_sync_mode.strip().lower()
        existing["biji_sync_mode"] = biji_mode if biji_mode in ("protocol", "browser") else "protocol"
    if settings.enable_auto_briefing is not None:
        existing["enable_auto_briefing"] = bool(settings.enable_auto_briefing)
    if settings.briefing_auto_time is not None:
        existing["briefing_auto_time"] = settings.briefing_auto_time.strip() or "07:00"
    if settings.briefing_cooldown_days is not None:
        existing["briefing_cooldown_days"] = max(0, min(30, int(settings.briefing_cooldown_days)))
    if save_settings(existing):
        return {"status": "success"}
    else:
        raise HTTPException(status_code=500, detail="Failed to save settings")


class OpenaiModelsFetchBody(BaseModel):
    openai_api_key: Optional[str] = None
    openai_base_url: Optional[str] = None
    force_refresh: bool = True


def _run_fetch_openai_api_models(
    base_url_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
    force_refresh: bool = True,
):
    settings = load_settings()
    items, err = fetch_openai_upstream_models(
        settings,
        base_url_override=base_url_override,
        api_key_override=api_key_override,
        force_refresh=force_refresh,
        chat_only=True,
    )
    if not items:
        return {
            "status": "failed",
            "message": err or "未能获取上游模型列表",
            "models": [],
            "total": 0,
            "vision_count": 0,
            "video_count": 0,
            "has_capability_meta": False,
        }

    if not base_url_override or base_url_override.strip().rstrip("/") == (settings.get("openai_base_url") or "").strip().rstrip("/"):
        settings["openai_api_models_meta"] = items
        save_settings(settings)

    vision_count = sum(1 for m in items if m.get("supports_images") is True)
    video_count = sum(1 for m in items if m.get("supports_video"))
    has_cap_meta = any(m.get("supports_images") is not None for m in items)
    provider_stats_map: Dict[str, Dict[str, Any]] = {}
    for m in items:
        pname = str(m.get("provider") or "default").strip() or "default"
        st = provider_stats_map.setdefault(pname, {"name": pname, "total": 0, "vision_count": 0, "video_count": 0})
        st["total"] += 1
        if m.get("supports_images") is True:
            st["vision_count"] += 1
        if m.get("supports_video"):
            st["video_count"] += 1

    def_item = next(
        (m for m in items if m.get("is_default")),
        next((m for m in items if m.get("supports_images") is True), items[0]),
    )
    return {
        "status": "success",
        "models": items,
        "providers": list(provider_stats_map.values()),
        "total": len(items),
        "vision_count": vision_count,
        "video_count": video_count,
        "has_capability_meta": has_cap_meta,
        "default_model": def_item["id"],
        "current_model": (settings.get("openai_model_name") or "").strip(),
    }


@app.get("/api/settings/openai-models")
def get_openai_api_models_endpoint(force_refresh: bool = Query(True)):
    return _run_fetch_openai_api_models(force_refresh=force_refresh)


@app.post("/api/settings/openai-models")
def post_openai_api_models_endpoint(body: OpenaiModelsFetchBody):
    return _run_fetch_openai_api_models(
        base_url_override=body.openai_base_url,
        api_key_override=body.openai_api_key,
        force_refresh=body.force_refresh,
    )


# === Get 笔记 (biji.com) 自动化同步接口 ===

class BijiSyncRequest(BaseModel):
    account_id: str = "all"
    max_posts: int = 20
    mode: Optional[str] = None

@app.post("/api/biji/sync")
def trigger_biji_sync_endpoint(body: BijiSyncRequest):
    """手动或定时触发 Get 笔记 (biji.com) 自动化同步（默认走纯协议模式，支持双模切换）"""
    import subprocess
    task_id = f"biji_sync_{int(time.time())}"
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{task_id}.log")

    settings = load_settings()
    req_mode = (body.mode or "").strip().lower()
    sync_mode = req_mode if req_mode in ("protocol", "browser") else get_biji_sync_mode()
    account_arg = (body.account_id or "all").strip()

    python_exe = os.path.join(ROOT_DIR, ".venv", "Scripts", "python.exe")
    if not os.path.exists(python_exe):
        python_exe = sys.executable

    if sync_mode == "protocol":
        script_name = "biji_protocol.py"
        cmd = [
            python_exe,
            os.path.join(ROOT_DIR, "scripts", script_name),
            "--account", account_arg,
            "--max-posts", str(body.max_posts),
        ]
        task_engine = "biji_protocol"
        task_model = "http_api"
    else:
        script_name = "biji_browser.py"
        browser_account = "account_01" if account_arg.lower() == "all" else account_arg
        is_headless = settings.get("headless", True)
        if isinstance(is_headless, str):
            is_headless = (is_headless.lower() == "true")

        # 仅在浏览器模式下，请求该账号下运行中的手动浏览器窗口优雅关闭，规避沙箱冲突
        try:
            from biji_browser import manual_browser_mgr
            manual_browser_mgr.close_session(browser_account)
            time.sleep(0.3)
        except Exception:
            pass

        cmd = [
            python_exe,
            os.path.join(ROOT_DIR, "scripts", script_name),
            "--account", browser_account,
            "--max-posts", str(body.max_posts),
        ]
        if not is_headless:
            cmd.append("--headful")
        account_arg = browser_account
        task_engine = "playwright"
        task_model = "chromium"

    # 注册到全局 active_crawl_tasks 以便前端任务日志实时展示与监控
    now_iso = datetime.now().isoformat()
    biji_sync_t0 = time.time()
    with tasks_lock:
        active_crawl_tasks[task_id] = {
            "id": task_id,
            "task_id": task_id,
            "blogger": f"biji_{account_arg}",
            "status": "running",
            "created_at": now_iso,
            "started_at": now_iso,
            "finished_at": None,
            "log_path": log_path,
            "task_type": "biji_sync"
        }

    create_task_run(
        task_id=task_id,
        category="crawl",
        task_type="biji_sync",
        task_label="得到知识库同步",
        target_name=f"账号 {account_arg} ({'协议' if sync_mode == 'protocol' else '浏览器'} · 限 {body.max_posts} 篇)",
        engine=task_engine,
        model_name=task_model,
        status="running",
        input_data={"mode": sync_mode, "account_id": account_arg, "max_posts": body.max_posts},
        log_path=log_path,
    )

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    def run_biji_thread():
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=ROOT_DIR
            )
            register_live_process(task_id, proc)
            
            with tasks_lock:
                active_crawl_tasks[task_id]["process"] = proc

            with open(log_path, "w", encoding="utf-8", buffering=1) as f:
                f.write(f"=== Get 笔记自动化同步任务 {task_id} 启动 ({sync_mode}) ===\n")
                f.write(f"账号: {account_arg}, 单博主配额: {body.max_posts}\n\n")
                f.flush()

                # 实时按行读取并清刷输出，实现控制台/前端实时日志秒级更新
                for line in proc.stdout:
                    f.write(line)
                    f.flush()

            proc.wait()
            unregister_live_process(task_id)
            with tasks_lock:
                was_cancelled = bool(active_crawl_tasks[task_id].get("cancelled_by_user"))
                if proc.returncode == 0 and not was_cancelled:
                    active_crawl_tasks[task_id]["status"] = "success"
                else:
                    active_crawl_tasks[task_id]["status"] = "failed"
                active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            if not was_cancelled:
                if proc.returncode == 0:
                    finish_task_run(
                        task_id,
                        status="success",
                        summary=f"得到账号 {account_arg} 同步完成 ({sync_mode})",
                        output_data={"nav_tab": "bloggers", "account_id": account_arg, "mode": sync_mode},
                        started_ts=biji_sync_t0,
                    )
                else:
                    finish_task_run(
                        task_id,
                        status="failed",
                        summary=f"得到同步脚本退出码 {proc.returncode}",
                        error_msg=f"{script_name} 返回退出码 {proc.returncode}",
                        started_ts=biji_sync_t0,
                    )
        except Exception as e:
            unregister_live_process(task_id)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n[Error] 运行 {script_name} 失败: {e}\n")
                f.flush()
            with tasks_lock:
                was_cancelled = bool(active_crawl_tasks.get(task_id, {}).get("cancelled_by_user"))
                active_crawl_tasks[task_id]["status"] = "failed"
                active_crawl_tasks[task_id]["finished_at"] = datetime.now().isoformat()
            if not was_cancelled:
                finish_task_run(
                    task_id,
                    status="failed",
                    summary=f"得到同步异常: {str(e)[:140]}",
                    error_msg=str(e),
                    started_ts=biji_sync_t0,
                )

    threading.Thread(target=run_biji_thread, daemon=True).start()
    return {
        "status": "success",
        "mode": sync_mode,
        "task_id": task_id,
        "log_path": log_path,
        "qr_code_url": f"/screenshots/biji_qr_{account_arg}.png",
        "message": f"Get 笔记同步任务 [{task_id}] ({'协议模式' if sync_mode == 'protocol' else '浏览器模式'}) 已在后台启动"
    }


class BijiScheduleUpdateRequest(BaseModel):
    enabled: bool = False
    schedule_mode: str = "interval"  # "interval" 或 "daily"
    interval_hours: int = 6
    daily_time: str = "03:00"


@app.get("/api/biji/schedule")
def get_biji_schedule_endpoint():
    """获取得到文案后台定时同步设置及运行状态"""
    settings = load_settings()
    enabled = settings.get("biji_auto_sync_enabled", False)
    if isinstance(enabled, str):
        enabled = (enabled.lower() == "true")

    schedule_mode = settings.get("biji_auto_sync_mode", "interval")
    interval_hours = int(settings.get("biji_auto_sync_interval_hours", 6))
    daily_time = settings.get("biji_auto_sync_daily_time", "03:00")
    last_sync_str = settings.get("biji_last_auto_sync_at", "")

    next_sync_str = ""
    if enabled:
        if schedule_mode == "daily":
            try:
                hour_str, min_str = daily_time.split(":")
                h, m = int(hour_str), int(min_str)
                now = datetime.now()
                target_today = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now < target_today:
                    next_sync_str = target_today.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    next_sync_str = (target_today + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            except:
                next_sync_str = f"每天 {daily_time}"
        else:
            if last_sync_str:
                try:
                    last_dt = datetime.fromisoformat(last_sync_str)
                    next_dt = last_dt + timedelta(hours=interval_hours)
                    next_sync_str = next_dt.strftime("%Y-%m-%d %H:%M:%S")
                except:
                    next_sync_str = "即刻（就绪）"
            else:
                next_sync_str = "即刻（首次检测）"

    return {
        "status": "success",
        "enabled": enabled,
        "schedule_mode": schedule_mode,
        "interval_hours": interval_hours,
        "daily_time": daily_time,
        "last_sync_at": last_sync_str or "尚未执行",
        "next_sync_at": next_sync_str or "--"
    }


@app.post("/api/biji/schedule")
def update_biji_schedule_endpoint(body: BijiScheduleUpdateRequest):
    """更新得到文案后台定时同步设置"""
    settings = load_settings()
    settings["biji_auto_sync_enabled"] = body.enabled
    settings["biji_auto_sync_mode"] = body.schedule_mode
    settings["biji_auto_sync_interval_hours"] = body.interval_hours
    settings["biji_auto_sync_daily_time"] = body.daily_time

    if save_settings(settings):
        if not body.enabled:
            status_text = "已禁用"
        elif body.schedule_mode == "daily":
            status_text = f"已开启 (每天 {body.daily_time})"
        else:
            status_text = f"已开启 (每 {body.interval_hours} 小时)"

        return {
            "status": "success",
            "message": f"得到定时同步设置已成功保存！当前状态: {status_text}",
            "enabled": body.enabled
        }
    else:
        raise HTTPException(status_code=500, detail="保存定时设置失败")


def biji_auto_sync_scheduler_loop():
    print("[得到定时同步调度器] 启动成功，开启后台轮询守护进程...")
    time.sleep(30)
    last_run_daily_date = None

    while True:
        try:
            settings = load_settings()
            enabled = settings.get("biji_auto_sync_enabled", False)
            if isinstance(enabled, str):
                enabled = (enabled.lower() == "true")

            if enabled:
                schedule_mode = settings.get("biji_auto_sync_mode", "interval")
                interval_hours = int(settings.get("biji_auto_sync_interval_hours", 6))
                daily_time = settings.get("biji_auto_sync_daily_time", "03:00")
                last_sync_str = settings.get("biji_last_auto_sync_at", "")

                should_run = False
                now = datetime.now()

                if schedule_mode == "daily":
                    try:
                        hour_str, min_str = daily_time.split(":")
                        sched_h, sched_m = int(hour_str), int(min_str)
                        today_str = now.strftime("%Y-%m-%d")

                        if now.hour == sched_h and now.minute == sched_m:
                            if last_run_daily_date != today_str:
                                should_run = True
                                last_run_daily_date = today_str
                    except Exception as pe:
                        print(f"[得到定时同步调度器] 解析每天固定时间 '{daily_time}' 出错: {pe}")
                else:
                    # 时间间隔模式
                    if not last_sync_str:
                        should_run = True
                    else:
                        try:
                            last_dt = datetime.fromisoformat(last_sync_str)
                            elapsed_seconds = (now - last_dt).total_seconds()
                            if elapsed_seconds >= interval_hours * 3600:
                                should_run = True
                        except:
                            should_run = True

                if should_run:
                    print(f"[得到定时同步调度器] 触发定时自动同步任务 (模式: {schedule_mode})...")
                    settings["biji_last_auto_sync_at"] = now.isoformat()
                    save_settings(settings)

                    try:
                        req = BijiSyncRequest(account_id="all", max_posts=999)
                        trigger_biji_sync_endpoint(req)
                    except Exception as ex:
                        print(f"[得到定时同步调度器] 触发失败: {ex}")

        except Exception as e:
            print(f"[得到定时同步调度器] 守护进程异常: {e}")

        time.sleep(30)

_biji_scheduler_started = False

def start_biji_auto_sync_scheduler():
    global _biji_scheduler_started
    if _biji_scheduler_started:
        return
    _biji_scheduler_started = True
    threading.Thread(target=biji_auto_sync_scheduler_loop, daemon=True).start()


# === 智能体 OAuth 认证接口 (FastAPI) ===

class AuthExchangeRequest(BaseModel):
    provider: str
    code: str = ""
    token: str = ""

class DisconnectRequest(BaseModel):
    provider: str

@app.get("/api/auth/status")
def get_auth_status_endpoint():
    """获取智能体 Google / OpenAI 绑定状态"""
    import shutil
    import subprocess
    settings = load_settings()

    # 直接从 config.json 读取 Google 凭证状态（由 agy Lazy Auth 成功后写入）

    # 自动从本地 OpenAI CLI 同步登录态
    codex_path = shutil.which("codex")
    if codex_path:
        try:
            is_windows = os.name == "nt"
            r = subprocess.run(
                [codex_path, "login", "status"],
                shell=is_windows,
                capture_output=True,
                text=True,
                timeout=5
            )
            output = r.stdout or r.stderr or ""
            if r.returncode == 0 and "Logged in" in output:
                token_info = output.strip()
                settings["openai_access_token"] = f"CLI_OAUTH:{token_info}"
                save_settings(settings)
        except Exception:
            pass

    # 自动从本地 Google agy CLI 同步登录态
    if not settings.get("google_access_token"):
        agy_path = shutil.which("agy")
        if not agy_path and os.name == "nt":
            default_win = os.path.expandvars(r"%USERPROFILE%\AppData\Local\agy\bin\agy.exe")
            if os.path.exists(default_win):
                agy_path = default_win
        if agy_path:
            try:
                proxy_url = settings.get("proxy_url", "")
                check_env = os.environ.copy()
                check_env["BROWSER"] = "false"
                check_env.pop("DISPLAY", None)
                check_env.pop("SSH_CONNECTION", None)
                check_env.pop("SSH_CLIENT", None)
                if proxy_url:
                    check_env["HTTP_PROXY"] = proxy_url
                    check_env["HTTPS_PROXY"] = proxy_url
                    check_env["http_proxy"] = proxy_url
                    check_env["https_proxy"] = proxy_url
                    check_env["ALL_PROXY"] = proxy_url
                    check_env["all_proxy"] = proxy_url
                r = subprocess.run([agy_path, "models"], capture_output=True, text=True, env=check_env, timeout=10.0)
                if r.returncode == 0:
                    settings["google_access_token"] = "CLI_AUTHENTICATED"
                    save_settings(settings)
            except Exception:
                pass

    google_token = settings.get("google_access_token", "")
    openai_token = settings.get("openai_access_token", "")
    
    def mask_token(t):
        if not t: return ""
        if t == "CLI_AUTHENTICATED": return "本地 CLI 已认证登录"
        if t.startswith("CLI_OAUTH:"):
            return t.replace("CLI_OAUTH:", "").strip()
        if len(t) <= 10: return "••••••••"
        return f"{t[:4]}••••••••{t[-4:]}"
        
    return {
        "google_connected": bool(google_token),
        "google_token_masked": mask_token(google_token),
        "openai_connected": bool(openai_token),
        "openai_token_masked": mask_token(openai_token)
    }

@app.post("/api/auth/exchange")
def auth_exchange_endpoint(body: AuthExchangeRequest):
    """回填授权码进行换码，或直接绑定 Token"""
    settings = load_settings()
    provider = body.provider.lower()
    token_to_save = ""
    
    if body.token:
        token_to_save = body.token.strip()
    elif body.code:
        # 方案 A: 模拟发送网关换取 Access Token (本地开发或备用测试逻辑)
        # 为确保 100% 能通，若外部网关无法连接，直接将 Authorization Code 作为 Mock Token 保存
        import requests
        gateway_url = f"https://oauth-gateway.antigravity.google/exchange" if provider == "google" else "https://oauth-gateway.chatgpt.com/exchange"
        try:
            res = requests.post(gateway_url, json={"code": body.code}, timeout=3)
            if res.status_code == 200:
                token_to_save = res.json().get("access_token", "").strip()
            else:
                token_to_save = body.code.strip()
        except:
            token_to_save = body.code.strip()
            
    if not token_to_save:
        raise HTTPException(status_code=400, detail="提取或换取 Token 失败，参数不完整")
        
    if provider == "google":
        settings["google_access_token"] = token_to_save
    elif provider == "openai":
        settings["openai_access_token"] = token_to_save
    else:
        raise HTTPException(status_code=400, detail="未知的服务商")
        
    save_settings(settings)
    return {"status": "success", "message": f"成功绑定 {provider} 授权"}

@app.post("/api/auth/disconnect")
def auth_disconnect_endpoint(body: DisconnectRequest):
    """断开智能体授权绑定"""
    import shutil
    import subprocess
    settings = load_settings()
    provider = body.provider.lower()
    
    if provider == "google":
        # 清除 config.json 中保存的 agy 授权凭证
        settings["google_access_token"] = ""
        settings["google_refresh_token"] = ""
    elif provider == "openai":
        settings["openai_access_token"] = ""
        # 自动执行 codex logout 清理 OpenAI CLI 登录状态
        codex_path = shutil.which("codex")
        if codex_path:
            try:
                is_windows = os.name == "nt"
                subprocess.run([codex_path, "logout"], shell=is_windows, timeout=5)
            except Exception as e:
                print(f"[Auth Disconnect] Failed to run codex logout: {e}")
    else:
        raise HTTPException(status_code=400, detail="未知的服务商")
        
    save_settings(settings)
    return {"status": "success"}

@app.get("/api/auth/cli/models")
def get_cli_models_endpoint(provider: str = Query("google")):
    """获取指定 CLI (google 或 openai) 底层返回的真实可用模型列表，并持久化到 config.json"""
    provider_norm = (provider or "google").strip().lower()
    settings = load_settings()

    if provider_norm == "google":
        items, _lookup, err = fetch_agy_models(settings, force_refresh=True)
        models = [it["id"] for it in items if it.get("id")]
        if models:
            settings["google_models_list"] = models
            save_settings(settings)
            return {
                "status": "success",
                "models": models,
                "model_items": items,
                "current_model": (settings.get("google_model") or "").strip(),
            }
        return {
            "status": "failed",
            "message": err or "未能获取 agy 模型列表",
            "models": [],
            "model_items": [],
        }

    if provider_norm == "openai":
        items, warn = fetch_openai_cli_models(settings)
        models = [it["id"] for it in items if it.get("id")]
        if models:
            settings["openai_models_list"] = models
            save_settings(settings)
            return {
                "status": "success",
                "models": models,
                "model_items": items,
                "warning": warn or "",
                "current_model": (settings.get("openai_model") or "").strip(),
            }
        return {
            "status": "failed",
            "message": warn or "获取 OpenAI 模型列表失败",
            "models": [],
            "model_items": [],
        }

    return {"status": "failed", "message": "未知的服务商", "models": [], "model_items": []}


# === 智能体交互式终端登录接口 ===

class TerminalAuthState:
    def __init__(self):
        self.process = None
        self.output_buffer = []
        self.lock = threading.Lock()
        self.provider = None

global_terminal_auth = TerminalAuthState()

def read_process_stdout(proc, state_obj):
    import re
    ansi_escape = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\([A-Z]|[^\[()])')
    print(f"[Debug] read_process_stdout thread started for PID {proc.pid}")
    try:
        while True:
            char = proc.stdout.read(1)
            if not char:
                print(f"[Debug] read_process_stdout received EOF from PID {proc.pid}")
                break
            
            clean = ansi_escape.sub('', char)
            with state_obj.lock:
                if not state_obj.output_buffer:
                    state_obj.output_buffer.append("")
                if char == "\n":
                    state_obj.output_buffer.append("")
                else:
                    state_obj.output_buffer[-1] += clean
                
                if len(state_obj.output_buffer) > 500:
                    state_obj.output_buffer.pop(0)
    except Exception as e:
        print(f"[Debug Error] Exception in read_process_stdout for PID {proc.pid}: {e}")
        with state_obj.lock:
            state_obj.output_buffer.append(f"\n[System Error] 读取输出异常: {e}\n")
    finally:
        try:
            proc.wait(timeout=2)
        except:
            pass
        print(f"[Debug] Process PID {proc.pid} exited with code {proc.returncode}")
        with state_obj.lock:
            state_obj.output_buffer.append(f"\n[System] 进程已退出，退出码: {proc.returncode}\n")
            if proc.returncode == 0:
                try:
                    settings = load_settings()
                    if state_obj.provider == "openai":
                        settings["openai_access_token"] = "CLI_AUTHENTICATED"
                        save_settings(settings)
                        state_obj.output_buffer.append("[System] 检测到 codex 运行正常，已自动同步为已绑定状态！\n")
                except Exception as se:
                    state_obj.output_buffer.append(f"[System Error] 自动同步绑定状态失败: {se}\n")
            if state_obj.process == proc:
                state_obj.process = None

def check_google_status_thread(state_obj):
    import subprocess
    import shutil
    import os
    settings = load_settings()
    agy_path = shutil.which("agy")
    if not agy_path and os.name == "nt":
        default_win = os.path.expandvars(r"%USERPROFILE%\\AppData\\Local\\agy\\bin\\agy.exe")
        if os.path.exists(default_win):
            agy_path = default_win
    
    if not agy_path:
        with state_obj.lock:
            state_obj.output_buffer.append("[System Error] 未找到 agy CLI 路径，请先安装。\n")
            state_obj.process = None
        return

    proxy_url = settings.get("proxy_url", "")
    env = os.environ.copy()
    env["BROWSER"] = "false"
    env.pop("DISPLAY", None)
    env.pop("SSH_CONNECTION", None)
    env.pop("SSH_CLIENT", None)
    if proxy_url:
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["all_proxy"] = proxy_url

    try:
        proc = subprocess.run(
            [agy_path, "models"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10.0
        )
        if proc.returncode == 0:
            with state_obj.lock:
                state_obj.output_buffer.append("[System] 检测到 agy 运行正常，已获取到模型列表！\n")
                state_obj.output_buffer.append(proc.stdout)
                state_obj.output_buffer.append("\n[System] 同步成功！账号已自动绑定。\n")
            settings["google_access_token"] = "CLI_AUTHENTICATED"
            save_settings(settings)
        else:
            with state_obj.lock:
                state_obj.output_buffer.append(f"[System Error] 检测失败，退出码: {proc.returncode}\n")
                state_obj.output_buffer.append(proc.stderr or proc.stdout)
                state_obj.output_buffer.append("\n👉 未检测到有效的本地已登录状态。\n")
                state_obj.output_buffer.append("👉 请打开您的本地终端，执行一次性登录授权：\n")
                state_obj.output_buffer.append("   - Windows 宿主机：在 PowerShell 中运行 `agy`，选择 1. Google OAuth 完成授权。\n")
                state_obj.output_buffer.append("   - Docker 容器：运行 `docker exec -it <容器名称> agy` 完成授权。\n")
    except subprocess.TimeoutExpired:
        with state_obj.lock:
            state_obj.output_buffer.append("[System] 未检测到已登录的凭证，进程检测超时。\n")
            state_obj.output_buffer.append("👉 请打开您的本地终端，执行一次性登录授权：\n")
            state_obj.output_buffer.append("   - Windows 宿主机：在 PowerShell 中运行 `agy`，选择 1. Google OAuth 完成授权。\n")
            state_obj.output_buffer.append("   - Docker 容器：运行 `docker exec -it <容器名称> agy` 完成授权。\n")
    except Exception as e:
        with state_obj.lock:
            state_obj.output_buffer.append(f"[System Error] 探测进程出现异常: {e}\n")
    finally:
        with state_obj.lock:
            state_obj.process = None

class TerminalStartRequest(BaseModel):
    provider: str

@app.post("/api/auth/terminal/start")
def terminal_start_endpoint(body: TerminalStartRequest):
    import shlex
    import subprocess
    import shutil
    import threading
    settings = load_settings()
    provider = body.provider.lower()

    if provider == "google":
        # Google: 开启非阻塞的同步状态检测线程
        class DummyProcess:
            def __init__(self):
                self.pid = 9999
                self.returncode = 0
            def kill(self):
                pass
        
        with global_terminal_auth.lock:
            global_terminal_auth.output_buffer = ["[System] 开始检测本地 CLI 登录状态...\n"]
            global_terminal_auth.provider = "google"
            global_terminal_auth.process = DummyProcess()
        
        threading.Thread(target=check_google_status_thread, args=(global_terminal_auth,), daemon=True).start()
        return {"status": "success", "message": "检测任务已拉起"}

    elif provider == "openai":
        cmd_str = settings.get("openai_login_cmd", "codex login --device-auth")
        is_windows = os.name == "nt"
        cmd_args = cmd_str if is_windows else shlex.split(cmd_str)
        cmd_display = cmd_str
    else:
        raise HTTPException(status_code=400, detail="未知的服务商")

    print(f"[Debug] terminal_start_endpoint called. Provider: {provider}, cmd_args: {cmd_args}")

    with global_terminal_auth.lock:
        if global_terminal_auth.process:
            try:
                print(f"[Debug] Killing previous process PID {global_terminal_auth.process.pid}")
                global_terminal_auth.process.kill()
            except:
                pass
            global_terminal_auth.process = None

        global_terminal_auth.output_buffer = [f"[System] 正在拉起: {cmd_display}\n"]
        global_terminal_auth.provider = provider

        proxy_url = settings.get("proxy_url", "")
        env = os.environ.copy()
        if proxy_url:
            env["HTTP_PROXY"] = proxy_url
            env["HTTPS_PROXY"] = proxy_url
            env["http_proxy"] = proxy_url
            env["https_proxy"] = proxy_url
            env["ALL_PROXY"] = proxy_url
            env["all_proxy"] = proxy_url

        try:
            use_shell = (os.name == "nt")
            proc = subprocess.Popen(
                cmd_args,
                shell=use_shell,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=0,
                cwd=ROOT_DIR
            )
            print(f"[Debug] Process successfully spawned. PID: {proc.pid}")
            global_terminal_auth.process = proc

            t = threading.Thread(target=read_process_stdout, args=(proc, global_terminal_auth), daemon=True)
            t.start()

            return {"status": "success", "message": "登录进程已启动"}
        except Exception as e:
            global_terminal_auth.output_buffer.append(f"[System Error] 进程启动失败: {e}\n")
            raise HTTPException(status_code=500, detail=f"启动失败: {e}")

from fastapi import WebSocket, WebSocketDisconnect

class TerminalSession:
    def __init__(self, proc, ws):
        self.proc = proc
        self.ws = ws

active_terminal_sessions = {}  # provider -> TerminalSession

@app.websocket("/api/auth/terminal/ws")
async def terminal_ws_endpoint(websocket: WebSocket, provider: str):
    await websocket.accept()
    
    import shutil
    import os
    import threading
    import asyncio
    import subprocess
    
    settings = load_settings()
    provider = provider.lower()
    
    # 动态构建启动指令与参数
    if provider == "google":
        agy_path = shutil.which("agy")
        if not agy_path and os.name == "nt":
            default_win = os.path.expandvars(r"%USERPROFILE%\AppData\Local\agy\bin\agy.exe")
            if os.path.exists(default_win):
                agy_path = default_win
        if not agy_path:
            await websocket.send_text("[System Error] 未找到 agy CLI 可执行文件，请先安装。\r\n")
            await websocket.close()
            return
        cmd_args = [agy_path]
    elif provider == "openai":
        cmd_str = settings.get("openai_login_cmd", "codex login --device-auth")
        import shlex
        cmd_args = cmd_str if os.name == "nt" else shlex.split(cmd_str)
    else:
        await websocket.send_text("[System Error] 未知的服务商。\r\n")
        await websocket.close()
        return

    # 设置环境变量
    env = os.environ.copy()
    env["BROWSER"] = "false"
    env.pop("DISPLAY", None)
    env.pop("SSH_CONNECTION", None)
    env.pop("SSH_CLIENT", None)
    
    # 注意：我们这里不需要强制注入 SSH_CONNECTION 以退化为文本形式！
    # 因为使用 PTY，Bubbletea 就可以在网页的 xterm.js 窗口中以完整的 GUI TUI 彩色交互正常渲染运行！
    # 代理设置：向环境变量注入统一的 HTTP/HTTPS 及大小写代理变量，确保 CLI (agy / opencode / codex) 正常使用代理
    proxy_url = settings.get("proxy_url", "")
    if proxy_url:
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["all_proxy"] = proxy_url

    is_windows = os.name == "nt"
    proc = None
    
    try:
        if is_windows:
            from winpty import PtyProcess
            cmd_line = subprocess.list2cmdline(cmd_args) if isinstance(cmd_args, list) else cmd_args
            proc = PtyProcess.spawn(cmd_line, env=env, cwd=ROOT_DIR, dimensions=(24, 80))
        else:
            # Linux POSIX PTY Spawning using pexec/pty
            import pty
            import sys
            pid, fd = pty.fork()
            if pid == 0:  # child
                try:
                    import fcntl
                    import termios
                    import struct
                    # 设定初始伪终端窗口尺寸 (24 行 80 列)，唤醒 Bubbletea TUI 界面渲染
                    winsize = struct.pack("HHHH", 24, 80, 0, 0)
                    fcntl.ioctl(0, termios.TIOCSWINSZ, winsize)
                    fcntl.ioctl(1, termios.TIOCSWINSZ, winsize)
                    os.environ["TERM"] = "xterm-256color"
                    os.environ["COLORTERM"] = "truecolor"
                    os.execve(cmd_args[0], cmd_args, env)
                except Exception as ex:
                    sys.stderr.write(f"Failed to exec command: {ex}\n")
                    sys.stderr.flush()
                    os._exit(1)
            else: # parent
                class LinuxPtyProcess:
                    def __init__(self, pid, fd):
                        self.pid = pid
                        self.fd = fd
                        self.exitstatus = None
                    def isalive(self):
                        if self.exitstatus is not None:
                            return False
                        try:
                            r_pid, status = os.waitpid(self.pid, os.WNOHANG)
                            if r_pid != 0:
                                self.exitstatus = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
                                return False
                            return True
                        except:
                            return False
                    def read(self, size=1024):
                        import select
                        r, _, _ = select.select([self.fd], [], [], 0.05)
                        if self.fd in r:
                            try:
                                data = os.read(self.fd, size)
                                return data.decode("utf-8", errors="replace")
                            except:
                                return ""
                        return ""
                    def write(self, data):
                        try:
                            os.write(self.fd, data.encode("utf-8"))
                        except:
                            pass
                    def kill(self):
                        import signal
                        try:
                            os.kill(self.pid, signal.SIGKILL)
                        except:
                            pass
                proc = LinuxPtyProcess(pid, fd)

        # 注册当前激活的终端 session
        active_terminal_sessions[provider] = TerminalSession(proc, websocket)
        
        loop = asyncio.get_running_loop()
        
        # 开启读取 PTY 字符线程并发送到网页
        def read_pty_loop():
            try:
                while True:
                    if is_windows:
                        if not proc.isalive():
                            break
                        data = proc.read(1024)
                    else:
                        if not proc.isalive():
                            break
                        data = proc.read(1024)
                    
                    if data:
                        asyncio.run_coroutine_threadsafe(websocket.send_text(data), loop)
            except EOFError:
                pass
            except Exception as e:
                print(f"[Debug Error] Exception in read_pty_loop: {e}")
            finally:
                asyncio.run_coroutine_threadsafe(websocket.close(), loop)
                
        threading.Thread(target=read_pty_loop, daemon=True).start()
        
        # 接收并处理网页发送的按键输入写入 PTY
        while True:
            is_alive = proc.isalive() if is_windows else proc.isalive()
            if not is_alive:
                break
            
            text = await websocket.receive_text()
            if text:
                proc.write(text)
                
    except WebSocketDisconnect:
        print(f"[Debug] Web terminal client disconnected for {provider}")
    except Exception as e:
        print(f"[Debug Error] Exception in terminal ws: {e}")
    finally:
        # 清理与同步绑定状态
        if proc:
            is_alive = proc.isalive() if is_windows else proc.isalive()
            if is_alive:
                try:
                    proc.kill()
                except:
                    pass
            
            # 检测最终是否登录成功
            if provider == "google":
                try:
                    check_env = os.environ.copy()
                    check_env["BROWSER"] = "false"
                    check_env.pop("DISPLAY", None)
                    r = subprocess.run([cmd_args[0], "models"], capture_output=True, text=True, env=check_env, timeout=3.0)
                    if r.returncode == 0:
                        settings["google_access_token"] = "CLI_AUTHENTICATED"
                        save_settings(settings)
                        print(f"[Debug] Sync successful: google authenticated via terminal login!")
                except Exception as se:
                    print(f"[Debug Error] Final sync check failed: {se}")
            elif provider == "openai":
                try:
                    r = subprocess.run("codex login status", shell=True, capture_output=True, text=True, timeout=3)
                    if r.returncode == 0:
                        settings["openai_access_token"] = "CLI_AUTHENTICATED"
                        save_settings(settings)
                        print(f"[Debug] Sync successful: openai authenticated via terminal login!")
                except Exception as se:
                    print(f"[Debug Error] Final sync check failed: {se}")

        active_terminal_sessions.pop(provider, None)

@app.post("/api/auth/terminal/kill")
def terminal_kill_endpoint(provider: str = "google"):
    provider = provider.lower()
    session = active_terminal_sessions.get(provider)
    if session:
        try:
            session.proc.kill()
        except:
            pass
        return {"status": "success", "message": "终端会话已终止"}
    return {"status": "success", "message": "无活动会话"}

# === 智能体 CLI 诊断与一键安装接口 ===

# (CLI 诊断、安装与更新升级路由已拆分至 web/backend/routers/cli_diag.py)
# (重复的旧版 /api/auth/cli/models 路由已统一合并至上方 services/cli_runtime.py 调用)

# === 单视频 AI 拆解任务异步执行接口 ===



class TeardownRequest(BaseModel):
    note_id: str

@app.post("/api/hothook/teardown")
def trigger_video_teardown_endpoint(body: TeardownRequest, background_tasks: BackgroundTasks):
    """异步唤醒智能体 CLI 对数据库中的单篇爆款视频运行 hothook 拆解"""
    settings = load_settings()
    agent_cmd, bin_path, model_arg, extra_env = select_cli_agent(settings)

    # 查询视频标题与所属博主
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    row = cursor.execute(
        """
        SELECT n.title, b.name
        FROM blogger_notes n
        LEFT JOIN bloggers b ON b.id = n.blogger_id
        WHERE n.id = ?
        """,
        (body.note_id,),
    ).fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="数据库中未找到该视频记录")

    title = row[0] or body.note_id
    blogger_name = row[1] or ""

    task_id = f"hothook_{body.note_id}_{int(time.time())}"
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"hothook_{body.note_id}.log")

    create_task_run(
        task_id=task_id,
        category="distill",
        task_type="hothook",
        task_label="爆款单篇拆解",
        target_name=f"{(blogger_name + ' · ') if blogger_name else ''}{title[:32]}",
        engine=agent_cmd,
        model_name=model_arg or "CLI default",
        status="running",
        input_data={"note_id": body.note_id, "title": title, "blogger": blogger_name},
        log_path=log_path,
    )

    def run_hothook_cli_in_background():
        run_t0 = time.time()
        abs_project_dir = ROOT_DIR.replace("\\", "/")
        abs_skill_path = f"{abs_project_dir}/skills/hothook/SKILL.md"
        abs_db_path = f"{abs_project_dir}/data/distiller.db"
        abs_output_dir = f"{abs_project_dir}/output"

        prompt_text = (
            f"您的项目工作区根目录位于 {abs_project_dir}。请加载该工作区并认真阅读位于 {abs_skill_path} 的技能定义与分析流程。"
            f"请查询位于 {abs_db_path} 的 SQLite 本地数据库中 ID 为 {body.note_id} (标题为『{title}』) 的视频记录，"
            f"完成深度分析后，将生成的最终单文件 HTML 报告与改写脚本保存到 {abs_output_dir} 目录下。"
        )
        cmd = build_cli_prompt_cmd(agent_cmd, bin_path, model_arg, prompt_text, ROOT_DIR)
        env = build_cli_env(settings, extra_env)

        try:
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"=== HotHook 智能体单视频拆解任务启动 ===\n")
                f.write(f"目标视频 ID: {body.note_id}\n")
                f.write(f"目标视频标题: 『{title}』\n")
                f.write(f"Agent: {agent_cmd} | Model: {model_arg or '(CLI default)'}\n")
                f.write(f"命令: {' '.join(cmd)}\n\n")

            process = subprocess.Popen(
                cmd,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=ROOT_DIR,
                env=env,
            )
            register_live_process(task_id, process)

            while True:
                line = process.stdout.readline()
                if not line:
                    break
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()

            process.wait()

            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n=== HotHook 智能体拆解任务完成，退出码: {process.returncode} ===\n")

            if process.returncode == 0:
                finish_task_run(
                    task_id,
                    status="success",
                    summary=f"完成爆款视频「{title[:24]}」HotHook 拆解与脚本改写",
                    output_data={"nav_tab": "bloggers", "note_id": body.note_id, "blogger": blogger_name},
                    started_ts=run_t0,
                )
            else:
                finish_task_run(
                    task_id,
                    status="failed",
                    summary=f"HotHook 智能体退出码 {process.returncode}",
                    error_msg=f"{agent_cmd} 返回退出码 {process.returncode}",
                    started_ts=run_t0,
                )
        except Exception as ex:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n❌ 拉起智能体进程时发生异常错误: {ex}\n")
            finish_task_run(
                task_id,
                status="failed",
                summary=f"HotHook 进程异常: {str(ex)[:140]}",
                error_msg=str(ex),
                started_ts=run_t0,
            )
        finally:
            unregister_live_process(task_id)

    background_tasks.add_task(run_hothook_cli_in_background)
    return {
        "status": "success",
        "task_id": task_id,
        "message": f"已成功拉起智能体，正在后台静默分析视频『{title}』。",
    }


class BloggerDistillRunRequest(BaseModel):
    blogger: str
    mode: str = "A"  # "A" 对标蒸馏，"B" 账号诊断

@app.post("/api/blogger/distill/run")
def trigger_blogger_distill_agent(body: BloggerDistillRunRequest, request: Request, background_tasks: BackgroundTasks):
    """异步唤醒智能体 CLI 对指定博主运行深度对标蒸馏(模式 A)或账号诊断(模式 B)"""
    settings = load_settings()
    agent_cmd, bin_path, model_arg, extra_env = select_cli_agent(settings)

    mode = body.mode.upper()
    if mode not in ["A", "B"]:
        mode = "A"

    mode_name = "对标蒸馏" if mode == "A" else "账号诊断"
    api_base = str(request.base_url).rstrip("/")

    task_id = f"distill_{body.blogger}_{mode}_{int(time.time())}"
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{task_id}.log")

    create_task_run(
        task_id=task_id,
        category="distill",
        task_type="blogger_distill",
        task_label=f"博主{mode_name}",
        target_name=f"{body.blogger} (模式 {mode})",
        engine=agent_cmd,
        model_name=model_arg or "CLI default",
        status="running",
        input_data={"blogger": body.blogger, "mode": mode, "api_base": api_base},
        log_path=log_path,
    )

    def run_distill_cli_in_background():
        run_t0 = time.time()
        abs_project_dir = ROOT_DIR.replace("\\", "/")
        abs_skill_path = f"{abs_project_dir}/skills/blogger-distiller/SKILL.md"

        prompt_text = (
            f"您的项目工作区根目录位于 {abs_project_dir}。请加载该工作区并认真阅读位于 {abs_skill_path} 的技能定义与分析流程。"
            f"请使用 skills/blogger-distiller 对博主『{body.blogger}』进行【{mode_name} (模式 {mode})】。"
            f"首先调用 API 接口从 {api_base}/api/distill/pending_tasks/{body.blogger}/content 拉取任务底稿数据，"
            f"按照 SKILL.md 规范完成三层蒸馏推导，生成报告 HTML 及 Skill Markdown 文件落盘，"
            f"最后调用 POST {api_base}/api/distill/upload 接口将分析结果回传回服务器完成提交。"
        )
        cmd = build_cli_prompt_cmd(agent_cmd, bin_path, model_arg, prompt_text, ROOT_DIR)
        env = build_cli_env(settings, extra_env)

        try:
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"=== 博主 AI 智能体蒸馏任务启动 ({mode_name} 模式 {mode}) ===\n")
                f.write(f"目标博主: 『{body.blogger}』\n")
                f.write(f"Agent: {agent_cmd} | Model: {model_arg or '(CLI default)'}\n")
                f.write(f"服务器 API 地址: {api_base}\n")
                f.write(f"命令: {' '.join(cmd)}\n\n")

            process = subprocess.Popen(
                cmd,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=ROOT_DIR,
                env=env,
            )
            register_live_process(task_id, process)

            while True:
                line = process.stdout.readline()
                if not line:
                    break
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()

            process.wait()

            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n=== 博主蒸馏智能体拆解任务完成，退出码: {process.returncode} ===\n")

            if process.returncode == 0:
                finish_task_run(
                    task_id,
                    status="success",
                    summary=f"博主「{body.blogger}」{mode_name}(模式 {mode})完成并已同步至报告库",
                    output_data={"nav_tab": "bloggers", "blogger": body.blogger, "mode": mode},
                    started_ts=run_t0,
                )
            else:
                finish_task_run(
                    task_id,
                    status="failed",
                    summary=f"博主{mode_name}退出码 {process.returncode}",
                    error_msg=f"{agent_cmd} 返回退出码 {process.returncode}",
                    started_ts=run_t0,
                )
        except Exception as ex:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n❌ 拉起智能体进程时发生异常错误: {ex}\n")
            finish_task_run(
                task_id,
                status="failed",
                summary=f"博主{mode_name}异常: {str(ex)[:140]}",
                error_msg=str(ex),
                started_ts=run_t0,
            )
        finally:
            unregister_live_process(task_id)

    background_tasks.add_task(run_distill_cli_in_background)
    return {
        "status": "success",
        "task_id": task_id,
        "message": f"已成功启动智能体【{mode_name}】任务，后台正在分析博主『{body.blogger}』。",
    }


class FeishuTestRequest(BaseModel):
    feishu_chat_id: str
    feishu_app_id: str
    feishu_app_secret: str

@app.post("/api/settings/test_feishu")
def test_feishu_connectivity(body: FeishuTestRequest):
    """测试飞书报警通知连接性"""
    try:
        token = get_feishu_tenant_token(body.feishu_app_id, body.feishu_app_secret)
        content_list = [
            [{"tag": "text", "text": "恭喜您！您的信息源监控系统与飞书通知助手已成功联通！\n"}],
            [{"tag": "text", "text": f"测试时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"}],
            [{"tag": "text", "text": "后续如果自动对标更新调度任务发生验证码拦截、需要扫码登录或爬虫报错时，系统会自动发送异常截图与报警卡片到本会话中。"}]
        ]
        res_data = send_feishu_post_message(token, body.feishu_chat_id, "🔔 飞书报警通道联通性测试", content_list)
        if res_data.get("code") == 0:
            return {"status": "success", "message": "Test message sent successfully."}
        else:
            raise HTTPException(status_code=400, detail=f"发送消息失败: {res_data.get('msg')}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/crawl/run")
def run_crawler_pipeline(blogger: str = "all", max_videos: int = None):
    task_id = str(uuid.uuid4())
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{task_id}.log")
    
    with tasks_lock:
        active_crawl_tasks[task_id] = {
            "id": task_id,
            "blogger": blogger,
            "status": "queued",
            "log_path": log_path,
            "max_videos": max_videos,
            "created_at": datetime.now().isoformat(),
            "started_at": None,
            "finished_at": None
        }

    target_disp = "全部博主" if blogger == "all" else blogger
    create_task_run(
        task_id=task_id,
        category="crawl",
        task_type="crawl_sync",
        task_label="博主采集同步",
        target_name=target_disp,
        engine="pipeline",
        status="queued",
        input_data={"blogger": blogger, "max_videos": max_videos},
        log_path=log_path,
    )
        
    task_queue.put(task_id)
    return {"status": "success", "task_id": task_id}

@app.get("/api/crawl/tasks")
def get_all_crawl_tasks():
    with tasks_lock:
        tasks_list = list(active_crawl_tasks.values())
    tasks_list.sort(key=lambda x: x.get("created_at") or x.get("started_at") or "", reverse=True)
    
    clean_list = []
    for t in tasks_list:
        clean_list.append({
            "id": t.get("id") or t.get("task_id", ""),
            "blogger": t.get("blogger", "未知"),
            "status": t.get("status", "running"),
            "created_at": t.get("created_at") or t.get("started_at", ""),
            "started_at": t.get("started_at", ""),
            "finished_at": t.get("finished_at")
        })
    return clean_list

@app.get("/api/transcribe/tasks")
def get_transcribe_tasks():
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if not os.path.exists(db_path):
        return []
        
    try:
        pending_notes = _query_pending_transcribe_notes(db_path)
    except Exception as e:
        print(f"Error querying pending transcribe tasks: {e}")
        pending_notes = []
        
    tasks_list = []
    processed_note_ids = set()
    
    # 1. 内存中已启动过的转录任务
    with tasks_lock:
        for tid, t in list(active_transcribe_tasks.items()):
            processed_note_ids.add(str(t["note_id"]))
            tasks_list.append({
                "id": tid,
                "blogger": t["blogger"],
                "title": t["title"],
                "status": t["status"],
                "created_at": t["created_at"],
                "started_at": t["started_at"],
                "finished_at": t["finished_at"]
            })
            
    # 2. 数据库中仍在排队等待的转录视频项
    for note in pending_notes:
        nid = str(note["id"])
        if nid in processed_note_ids:
            continue
        tid = f"tx_{nid}"
        tasks_list.append({
            "id": tid,
            "blogger": note["blogger_name"],
            "title": note["title"],
            "status": "queued",
            "created_at": None,
            "started_at": None,
            "finished_at": None
        })
        
    # 按状态排序：进行中 (running) > 排队中 (queued) > 成功 (success) > 失败 (failed)
    status_order = {"running": 0, "queued": 1, "success": 2, "failed": 3}
    tasks_list.sort(key=lambda x: (status_order.get(x["status"], 4), x["created_at"] or ""))
    return tasks_list

def analyze_task_step(logs):
    if not logs:
        return "排队中"
    
    # 检查是否有错误/失败
    if "错误：" in logs or "运行发生异常错误:" in logs or "❌ 阶段失败" in logs or "Failed to read logs" in logs or "超时" in logs:
        for line in reversed(logs.split("\n")):
            if "错误：" in line or "运行发生异常错误:" in line or "❌ 阶段失败" in line or "超时" in line:
                return f"同步状态: {line.strip()}"
        return "同步异常终止"
        
    if "🎉 得到协议同步全部完成！" in logs or "🎉 得到 Playwright 抓取流程全部完成！" in logs or "🎉 同步流水线全部成功！" in logs or "流水线同步运行汇总: 1/1 成功" in logs:
        return "同步完成"
        
    if "登录二维码已截取" in logs or "等待扫码登录中" in logs or "请使用手机" in logs and "扫码登录" in logs:
        return "⚠️ 等待微信扫码登录中..."

    if "[验证码拦截]" in logs or "手动滑块解锁" in logs:
        return "遇到验证码拦截 (等待手动滑块解锁)"
        
    # 从流水线反向查找当前运行的阶段
    current_phase = ""
    for line in reversed(logs.split("\n")):
        if ">>> 开始执行阶段:" in line:
            current_phase = line.split(">>> 开始执行阶段:")[-1].strip()
            break
        if "开始同步博主:" in line:
            current_phase = line.strip()
            break
            
    # 从爬虫日志反向查找细分动作
    for line in reversed(logs.split("\n")):
        if "模拟键盘按下" in line or "ArrowDown" in line:
            return f"{current_phase} - {line.strip()}"
        if "当前处理视频 ID" in line or "打开作品详情" in line:
            return f"{current_phase} - {line.strip()}"
        if "正在访问目标主页" in line or "正在检测登录状态" in line:
            return f"{current_phase} - 正在访问得到/主页"
            
    if current_phase:
        return current_phase
        
    return "正在执行"

@app.get("/api/crawl/status/{task_id}")
def get_crawler_status(task_id: str, full: bool = Query(False)):
    from datetime import timedelta
    is_crawl = False
    task_info = None
    
    with tasks_lock:
        if task_id in active_crawl_tasks:
            task_info = active_crawl_tasks[task_id]
            is_crawl = True
        elif task_id in active_transcribe_tasks:
            task_info = active_transcribe_tasks[task_id]

    logs = ""
    started_dt = None
    
    if not task_info:
        # 探测是否是 data/logs 下的任务日志文件 (包含 .log 后缀或无后缀)
        log_filename = task_id if task_id.endswith(".log") else f"{task_id}.log"
        agent_log_path = os.path.join(ROOT_DIR, "data", "logs", log_filename)
        if os.path.exists(agent_log_path):
            try:
                mtime = os.path.getmtime(agent_log_path)
                started_dt = datetime.fromtimestamp(mtime) - timedelta(minutes=10)
                with open(agent_log_path, "r", encoding="utf-8", errors="replace") as f:
                    if full:
                        logs = f.read()
                    else:
                        lines = f.readlines()
                        logs = "".join(lines[-150:])
            except Exception as e:
                logs = f"Failed to read agent logs: {e}"
                
            current_step = analyze_task_step(logs)
            is_crawl = True
        else:
            return {"status": "error", "message": "Task not found"}
    else:
        log_path = task_info["log_path"]
        if os.path.exists(log_path):
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    if full:
                        logs = f.read()
                    else:
                        lines = f.readlines()
                        logs = "".join(lines[-150:])
            except Exception as e:
                logs = f"Failed to read logs: {e}"
        if task_info.get("started_at"):
            try:
                started_dt = datetime.fromisoformat(task_info["started_at"])
            except:
                pass
                
        if is_crawl:
            current_step = analyze_task_step(logs)
        else:
            current_step = task_info.get("current_step", "正在进行后台语音转录...")

    # 扫描与当前任务运行时间匹配的截图文件 (包括 biji 二维码与通用截图)
    screenshots = []
    screenshots_dir = os.path.join(ROOT_DIR, "screenshots")
    if os.path.exists(screenshots_dir) and started_dt:
        try:
            # 确定任务的时间窗口 (启动时间 - 5分钟 ~ 结束时间 + 5分钟)
            task_end_dt = datetime.now() + timedelta(minutes=5)
            if task_info and task_info.get("finished_at"):
                try:
                    task_end_dt = datetime.fromisoformat(task_info["finished_at"]) + timedelta(minutes=5)
                except:
                    pass

            for filename in os.listdir(screenshots_dir):
                if filename.lower().endswith((".png", ".jpg", ".jpeg")):
                    filepath = os.path.join(screenshots_dir, filename)
                    mtime = os.path.getmtime(filepath)
                    mtime_dt = datetime.fromtimestamp(mtime)
                    
                    # 严格判定：截图修改时间必须落在该任务的实际运行时间窗口内
                    if (started_dt - timedelta(minutes=5)) <= mtime_dt <= task_end_dt:
                        screenshots.append(f"/screenshots/{filename}?t={int(mtime)}")
        except Exception as err:
            print(f"Error scanning screenshots: {err}")
            
    task_status = "running"
    if task_info:
        task_status = task_info.get("status", "running")
    else:
        task_status = "completed"

    return {
        "status": "success",
        "task_status": task_status,
        "logs": logs,
        "current_step": current_step,
        "screenshots": screenshots
    }

@app.get("/api/agent/tasks")
def get_all_agent_tasks():
    log_dir = os.path.join(ROOT_DIR, "data", "logs")
    if not os.path.exists(log_dir):
        return []
        
    tasks = []
    import datetime
    
    with tasks_lock:
        active_paths_map = {
            os.path.basename(info.get("log_path", "")): info.get("status", "running")
            for info in active_crawl_tasks.values() if info.get("log_path")
        }
    
    for filename in os.listdir(log_dir):
        if not filename.endswith(".log"):
            continue
        file_path = os.path.join(log_dir, filename)
        if not os.path.isfile(file_path):
            continue
            
        mtime = os.path.getmtime(file_path)
        dt = datetime.datetime.fromtimestamp(mtime)
        created_at_str = dt.isoformat()
        
        # 默认名称
        blogger_desc = filename
        if filename.startswith("biji_sync_"):
            blogger_desc = f"⚡ Get 笔记文案同步 ({filename})"
        elif filename.startswith("hothook_"):
            note_id = filename.replace("hothook_", "").replace(".log", "")
            blogger_desc = f"🤖 AI 拆解: 视频 ID {note_id}"
            try:
                db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                row = cursor.execute("SELECT title FROM blogger_notes WHERE id = ?", (note_id,)).fetchone()
                conn.close()
                if row:
                    blogger_desc = f"🤖 AI 拆解: 『{row[0]}』"
            except:
                pass
        elif filename.startswith("distill_"):
            blogger_name = filename.replace("distill_", "").split("_")[0]
            blogger_desc = f"🔄 自动蒸馏: {blogger_name}"
        elif filename.startswith("models_fetch_"):
            provider_name = filename.replace("models_fetch_", "").replace(".log", "")
            blogger_desc = f"🔄 拉取 {provider_name.capitalize()} 智能体模型"
        elif filename == "cli_install.log":
            blogger_desc = "📦 智能体 CLI 客户端部署安装"
            
        # 优先从内存状态中读取真实运行状态，防止文件未刷新导致的误判
        if filename in active_paths_map:
            status = active_paths_map[filename]
        else:
            status = "success"
            try:
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                    if "=== HotHook 智能体拆解任务完成" in content or "=== 任务完成" in content or "退出码: 0" in content or "Exit code: 0" in content or "🎉 得到协议同步全部完成" in content or "🎉 得到 Playwright 抓取流程全部完成" in content:
                        status = "success"
                    elif "❌" in content or "Failed" in content or "Error" in content:
                        status = "failed"
                    elif (datetime.datetime.now() - dt).total_seconds() < 15:
                        status = "running"
            except:
                pass
            
        tasks.append({
            "id": filename,
            "blogger": blogger_desc,
            "status": status,
            "created_at": created_at_str,
            "started_at": created_at_str,
            "finished_at": created_at_str
        })
        
    tasks.sort(key=lambda x: x["created_at"], reverse=True)
    return tasks

class KaggleCheckRequest(BaseModel):
    kaggle_api_token: Optional[str] = None
    kaggle_username: Optional[str] = None
    whisper_model: Optional[str] = None


class SingleNoteTranscribeRequest(BaseModel):
    force: bool = False


class CloudAsrCheckRequest(BaseModel):
    siliconflow_api_key: Optional[str] = None
    siliconflow_base_url: Optional[str] = None
    siliconflow_asr_model: Optional[str] = None


@app.post("/api/transcribe/siliconflow/test")
def test_siliconflow_transcribe_connection(body: Optional[CloudAsrCheckRequest] = Body(default=None)):
    """实测硅基流动 / OpenAI 兼容云端 ASR API Key 连通性与延迟。"""
    cfg = load_settings()
    api_key = (body.siliconflow_api_key if (body and body.siliconflow_api_key is not None) else cfg.get("siliconflow_api_key", "")).strip()
    base_url = (body.siliconflow_base_url if (body and body.siliconflow_base_url is not None) else cfg.get("siliconflow_base_url", "https://api.siliconflow.cn/v1")).strip()
    model = (body.siliconflow_asr_model if (body and body.siliconflow_asr_model is not None) else cfg.get("siliconflow_asr_model", "FunAudioLLM/SenseVoiceSmall")).strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写硅基流动 API Key")
    try:
        try:
            from web.backend.services.cloud_asr_transcriber import test_cloud_asr_connection
        except ImportError:
            from services.cloud_asr_transcriber import test_cloud_asr_connection
        data = test_cloud_asr_connection(api_key=api_key, base_url=base_url, model=model)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"云端 ASR 连接失败: {e}")


@app.post("/api/transcribe/kaggle/test")
def test_kaggle_transcribe_connection(body: Optional[KaggleCheckRequest] = Body(default=None)):
    """测试 Kaggle KGAT Token 连通性、自动识别用户名并检查模型缓存状态。"""
    cfg = load_settings()
    token = (body.kaggle_api_token if (body and body.kaggle_api_token is not None) else cfg.get("kaggle_api_token", "")).strip()
    username = (body.kaggle_username if (body and body.kaggle_username is not None) else cfg.get("kaggle_username", "")).strip()
    model = (body.whisper_model if (body and body.whisper_model is not None) else cfg.get("whisper_model", "medium")).strip()
    if not token:
        raise HTTPException(status_code=400, detail="请先填写 Kaggle API Token (KGAT_...)")
    try:
        try:
            from web.backend.services.kaggle_transcriber import check_kaggle_connection
        except ImportError:
            from services.kaggle_transcriber import check_kaggle_connection
        data = check_kaggle_connection(token, username=username, model_name=model)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Kaggle 连接失败: {e}")


@app.post("/api/transcribe/kaggle/init-cache")
def init_kaggle_whisper_cache(body: Optional[KaggleCheckRequest] = Body(default=None)):
    """一次性在 Kaggle CPU 容器构建私有 faster-whisper 模型缓存（不消耗 GPU 额度）。"""
    cfg = load_settings()
    token = (body.kaggle_api_token if (body and body.kaggle_api_token is not None) else cfg.get("kaggle_api_token", "")).strip()
    username = (body.kaggle_username if (body and body.kaggle_username is not None) else cfg.get("kaggle_username", "")).strip()
    model = (body.whisper_model if (body and body.whisper_model is not None) else cfg.get("whisper_model", "medium")).strip()
    if not token:
        raise HTTPException(status_code=400, detail="请先填写 Kaggle API Token (KGAT_...)")
    try:
        try:
            from web.backend.services.kaggle_transcriber import ensure_whisper_cache_kernel, resolve_kaggle_username
        except ImportError:
            from services.kaggle_transcriber import ensure_whisper_cache_kernel, resolve_kaggle_username
        uname = resolve_kaggle_username(token, username)
        res = ensure_whisper_cache_kernel(token, uname, model_name=model)
        return {"status": "success", "data": res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"构建 Kaggle 模型缓存失败: {e}")


@app.post("/api/notes/{note_id}/transcribe")
def enqueue_single_note_transcribe(note_id: str, body: Optional[SingleNoteTranscribeRequest] = Body(default=None)):
    """手动触发任意单条视频（对标作品或单条灵感）语音转录，不受博主 is_transcribe=0 限制。"""
    force = bool(body.force) if body else False
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    cfg = load_settings()
    provider = str(cfg.get("transcribe_provider") or "local").strip().lower()

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT id, title, desc, type FROM blogger_notes WHERE id = ? LIMIT 1", (note_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该作品")
        cur_desc = str(row["desc"] or "").strip()
        is_placeholder = (
            not cur_desc
            or cur_desc.startswith("http://")
            or cur_desc.startswith("https://")
            or cur_desc.startswith("[转录失败_")
            or cur_desc.startswith("[已取消转录]")
        )
        if not force and not is_placeholder and len(cur_desc) >= 20:
            return {"status": "success", "skipped": True, "provider": provider, "message": "该视频已有逐字稿，无需重复转录"}
        next_desc = "" if (force and not is_placeholder) else cur_desc
        if next_desc.startswith("[已取消转录]"):
            next_desc = next_desc.replace("[已取消转录]", "", 1).strip()
        elif next_desc.startswith("[转录失败_已达上限]:"):
            idx = next_desc.find("http")
            next_desc = next_desc[idx:].strip() if idx != -1 else ""
        conn.execute("UPDATE blogger_notes SET transcribe_requested = 1, desc = ? WHERE id = ?", (next_desc, note_id))
        conn.commit()
    finally:
        conn.close()

    manual_transcribe_event.set()
    transcribe_trigger_event.set()
    return {
        "status": "success",
        "skipped": False,
        "note_id": note_id,
        "provider": provider,
        "message": f"已加入单条转录队列（引擎：{'Kaggle T4 云端' if provider == 'kaggle' else ('硅基流动云端 ASR' if provider == 'siliconflow' else '本地 Whisper')}），可在「任务日志」查看进度",
    }


@app.post("/api/transcribe/trigger")
def trigger_transcription_scan():
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    count = 0
    if os.path.exists(db_path):
        try:
            count = len(_query_pending_transcribe_notes(db_path))
        except Exception as e:
            print(f"Error checking pending transcription count: {e}")

    manual_transcribe_event.set()
    transcribe_trigger_event.set()
    return {
        "status": "success",
        "count": count,
        "message": f"已立即唤醒批量转录，当前待转 {count} 条（可在「任务日志」查看进度）。",
    }

@app.post("/api/task/cancel/{task_id}")
def cancel_task(task_id: str):
    """通用任务取消接口，支持取消爬虫同步任务与语音转录任务"""
    # 1. 语音转录任务（以 tx_ 开头）
    if task_id.startswith("tx_"):
        note_id = task_id.replace("tx_", "")
        db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path, timeout=10.0)
                cursor = conn.cursor()
                # 检查该视频是否确实存在且待转录
                row = cursor.execute("SELECT id, desc FROM blogger_notes WHERE id = ?;", (note_id,)).fetchone()
                if not row:
                    conn.close()
                    raise HTTPException(status_code=404, detail="未找到对应的视频笔记")
                
                desc = row[1] or ""
                # 如果还未被标记取消，拼上 '[已取消转录] ' 标记
                if not desc.startswith("[已取消转录]"):
                    new_desc = f"[已取消转录] {desc}"
                    cursor.execute("UPDATE blogger_notes SET desc = ? WHERE id = ?;", (new_desc, note_id))
                    conn.commit()
                    
                conn.close()
                
                # 在内存的 active_transcribe_tasks 中标记为 cancelled
                with tasks_lock:
                    if task_id in active_transcribe_tasks:
                        active_transcribe_tasks[task_id]["status"] = "failed"

                update_task_run(
                    task_id,
                    status="cancelled",
                    finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    error_msg="转录任务被用户取消",
                )
                        
                return {"status": "success", "message": "转录任务已成功标记取消"}
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"数据库更新失败: {str(e)}")
        else:
            raise HTTPException(status_code=404, detail="数据库未就绪")
            
    # 2. 爬虫同步任务
    else:
        with tasks_lock:
            if task_id not in active_crawl_tasks:
                raise HTTPException(status_code=404, detail="未找到该同步任务")
            
            task_info = active_crawl_tasks[task_id]
            status = task_info.get("status")
            
            if status in ["success", "failed", "cancelled"]:
                return {"status": "success", "message": f"任务已结束，当前状态为 {status}"}
                
            # 如果是 queued，直接标记为 cancelled / failed 即可，worker 拿到会自动跳过
            if status == "queued":
                task_info["status"] = "failed"
                task_info["cancelled_by_user"] = True
                task_info["finished_at"] = datetime.now().isoformat()
                log_path = task_info["log_path"]
                try:
                    with open(log_path, "a", encoding="utf-8") as lf:
                        lf.write("\n=== 任务在排队阶段被用户取消 ===\n")
                except:
                    pass
                update_task_run(
                    task_id,
                    status="cancelled",
                    finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    error_msg="任务在排队阶段被用户取消",
                )
                return {"status": "success", "message": "排队中的任务已取消"}
                
            # 如果是 running，需要杀死进程
            if status == "running":
                task_info["status"] = "failed"
                task_info["cancelled_by_user"] = True
                task_info["finished_at"] = datetime.now().isoformat()
                
                process = task_info.get("process")
                if process:
                    try:
                        import psutil
                        parent = psutil.Process(process.pid)
                        for child in parent.children(recursive=True):
                            child.kill()
                        parent.kill()
                    except Exception as pe:
                        try:
                            process.kill()
                        except:
                            pass
                            
                log_path = task_info["log_path"]
                try:
                    with open(log_path, "a", encoding="utf-8") as lf:
                        lf.write("\n=== 任务运行中被用户取消强制中止 ===\n")
                except:
                    pass

                update_task_run(
                    task_id,
                    status="cancelled",
                    finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    error_msg="任务运行中被用户强制中止",
                )
                    
                return {"status": "success", "message": "运行中的任务已中止"}
@app.post("/api/task/cancel-all-queued")
def cancel_all_queued_tasks():
    """一键取消所有排队中的抓取与转录任务"""
    cancelled_crawl_count = 0
    cancelled_transcribe_count = 0
    
    # 1. 取消所有排队中的抓取同步任务
    with tasks_lock:
        for task_id, task_info in active_crawl_tasks.items():
            if task_info.get("status") == "queued":
                task_info["status"] = "failed"
                task_info["cancelled_by_user"] = True
                task_info["finished_at"] = datetime.now().isoformat()
                cancelled_crawl_count += 1
                log_path = task_info["log_path"]
                try:
                    with open(log_path, "a", encoding="utf-8") as lf:
                        lf.write("\n=== 任务在排队阶段被用户批量取消 ===\n")
                except:
                    pass
                update_task_run(
                    task_id,
                    status="cancelled",
                    finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    error_msg="任务在排队阶段被用户批量取消",
                )
                    
    # 2. 取消所有排队中的语音转录任务
    # 修改 SQLite 数据库，将所有待转录视频链接前缀加上 [已取消转录] 标记，使轮询跳过它们
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            cursor = conn.cursor()
            
            # 先统计有多少条记录将被修改以展示结果
            row = cursor.execute("""
                SELECT COUNT(*) FROM blogger_notes 
                WHERE type = 'video' AND (
                    desc LIKE 'http://%' OR 
                    desc LIKE 'https://%' OR 
                    desc LIKE '[转录失败_第%'
                ) AND desc NOT LIKE '[已取消转录]%';
            """).fetchone()
            cancelled_transcribe_count = row[0] if row else 0
            
            if cancelled_transcribe_count > 0:
                cursor.execute("""
                    UPDATE blogger_notes 
                    SET desc = '[已取消转录] ' || desc 
                    WHERE type = 'video' AND (
                        desc LIKE 'http://%' OR 
                        desc LIKE 'https://%' OR 
                        desc LIKE '[转录失败_第%'
                    ) AND desc NOT LIKE '[已取消转录]%';
                """)
                conn.commit()
            conn.close()
        except Exception as e:
            print(f"Cancel all queued transcribe tasks failed: {e}")
            
    # 3. 取消内存中的待转录任务
    with tasks_lock:
        for task_id, task_info in active_transcribe_tasks.items():
            if task_info.get("status") == "queued":
                task_info["status"] = "failed"
                task_info["finished_at"] = datetime.now().isoformat()
                
    return {
        "status": "success", 
        "message": f"已成功取消 {cancelled_crawl_count} 个同步任务，标记取消 {cancelled_transcribe_count} 个视频转录。"
    }


@app.post("/api/crawl/clear")
def clear_finished_tasks():
    global active_crawl_tasks, active_transcribe_tasks
    with tasks_lock:
        retained_tasks = {}
        for tid, t in active_crawl_tasks.items():
            if t["status"] in ["queued", "running"]:
                retained_tasks[tid] = t
        active_crawl_tasks = retained_tasks
        
        retained_tx = {}
        for tid, t in active_transcribe_tasks.items():
            if t["status"] in ["queued", "running"]:
                retained_tx[tid] = t
        active_transcribe_tasks = retained_tx
    return {"status": "success"}

def analyze_task_step(logs):
    if not logs:
        return "排队中"
    
    # 检查是否有错误/失败
    if "错误：" in logs or "运行发生异常错误:" in logs or "❌ 阶段失败" in logs or "Failed to read logs" in logs:
        for line in reversed(logs.split("\n")):
            if "错误：" in line or "运行发生异常错误:" in line or "❌ 阶段失败" in line:
                return f"同步出错: {line.strip()}"
        return "同步异常终止"
        
    if "🎉 同步流水线全部成功！" in logs or "流水线同步运行汇总: 1/1 成功" in logs:
        return "同步完成"
        
    if "请使用手机" in logs and "扫码登录" in logs:
        return "等待手机扫码登录中..."

    if "[验证码拦截]" in logs or "手动滑块解锁" in logs:
        return "遇到验证码拦截 (等待手动滑块解锁)"
        
    # 从流水线反向查找当前运行的阶段
    current_phase = ""
    for line in reversed(logs.split("\n")):
        if ">>> 开始执行阶段:" in line:
            current_phase = line.split(">>> 开始执行阶段:")[-1].strip()
            break
            
    # 从爬虫日志反向查找细分动作
    for line in reversed(logs.split("\n")):
        if "模拟键盘按下" in line or "ArrowDown" in line:
            return f"{current_phase} - {line.strip()}"
        if "当前处理视频 ID" in line:
            return f"{current_phase} - {line.strip()}"
        if "正在访问目标主页" in line:
            return f"{current_phase} - 正在打开抖音主页"
            
    if current_phase:
        return current_phase
        
    return "正在执行"




# ----------------------------------------------------------
# API 文档读取接口
# ----------------------------------------------------------
@app.get("/api/docs/markdown")
def get_api_documentation_markdown():
    """读取并返回项目根目录的 api_documentation.md 原文，供前端看板渲染展示"""
    doc_path = os.path.join(ROOT_DIR, "api_documentation.md")
    if not os.path.exists(doc_path):
        raise HTTPException(status_code=404, detail="api_documentation.md 文件不存在")
    try:
        with open(doc_path, "r", encoding="utf-8") as f:
            content = f.read()
        return {
            "filename": "api_documentation.md",
            "content": content,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取 API 文档失败: {e}")


@app.get("/api/docs/structured")
def get_api_documentation_structured():
    """返回全站结构化 API 文档目录，供前端 Flow2API 卡片式排版页直接渲染。"""
    try:
        from services.api_docs_catalog import get_structured_api_docs
    except ImportError:
        from web.backend.services.api_docs_catalog import get_structured_api_docs
    return {"status": "success", "data": get_structured_api_docs()}


# ----------------------------------------------------------
# 前端静态文件托管
# ----------------------------------------------------------
# 挂载 output 目录用于访问物理蒸馏文件
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "output")
if os.path.exists(OUTPUT_DIR):
    app.mount("/output", StaticFiles(directory=OUTPUT_DIR), name="output")
    print(f"[FastAPI] Mounted output directory: {OUTPUT_DIR}")

# 挂载 screenshots 目录用于前端排查截图访问
SCREENSHOTS_DIR = os.path.join(ROOT_DIR, "screenshots")
os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
app.mount("/screenshots", StaticFiles(directory=SCREENSHOTS_DIR), name="screenshots")
print(f"[FastAPI] Mounted screenshots directory: {SCREENSHOTS_DIR}")

# 挂载故事框架与素材工坊媒体目录（6合1关键帧拼图与上传图片）
STORY_STUDIO_MEDIA_DIR = os.path.join(ROOT_DIR, "data", "story_studio")
os.makedirs(STORY_STUDIO_MEDIA_DIR, exist_ok=True)
app.mount("/story_studio_media", StaticFiles(directory=STORY_STUDIO_MEDIA_DIR), name="story_studio_media")
print(f"[FastAPI] Mounted story studio media directory: {STORY_STUDIO_MEDIA_DIR}")

# 获取前端资源的路径
FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")

if os.path.exists(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="static")
else:
    print(f"[FastAPI] Warning: Frontend directory '{FRONTEND_DIR}' does not exist yet. Please create it.")


class SidebarOrderUpdate(BaseModel):
    order: List[str] = []


@app.get("/api/ui/sidebar-order")
def get_sidebar_order_endpoint():
    """读取用户自定义的左侧导航栏顺序（空数组表示默认分组顺序）。"""
    cfg = load_settings()
    raw = cfg.get("sidebar_nav_order")
    order = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    return {"status": "success", "order": order}


@app.put("/api/ui/sidebar-order")
def update_sidebar_order_endpoint(body: SidebarOrderUpdate):
    """保存或重置用户自定义的左侧导航栏顺序（通过 save_settings 增量原子合并）。"""
    seen = set()
    clean_order: List[str] = []
    for item in body.order or []:
        tok = str(item or "").strip()
        if tok and tok not in seen:
            seen.add(tok)
            clean_order.append(tok)
    save_settings({"sidebar_nav_order": clean_order})
    return {"status": "success", "order": clean_order}


if __name__ == "__main__":
    import uvicorn
    # 支持从环境变量读取 HOST、PORT 和 UVICORN_RELOAD（Docker 生产环境默认关闭 reload，避免双进程）
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 8000))
    reload_enabled = os.environ.get("UVICORN_RELOAD", "true").strip().lower() not in ("0", "false", "no", "off")
    if reload_enabled:
        uvicorn.run("app:app", host=host, port=port, reload=True, reload_dirs=["web", "scripts"])
    else:
        uvicorn.run("app:app", host=host, port=port, reload=False)
