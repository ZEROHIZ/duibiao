"""
web/backend/routers/spider_updater.py
核心职责：抖音协议采集库 (cv-cat/DouYin_Spider) 的自动更新检测（每 24 小时）与一键在线更新路由模块。
主要功能：
1. 后台守护线程：服务启动后自动检测一次，之后每 24 小时通过 git ls-remote 对比上游 HEAD commit，结果写入 data/spider_update_status.json。
2. GET  /api/douyin/spider/status  获取本地版本、上游最新版本、是否有更新及上次检测时间。
3. POST /api/douyin/spider/check   手动立即检测上游是否有新提交。
4. POST /api/douyin/spider/update  拉取上游最新代码（支持已有 .git 的 git fetch/reset 及无 .git 时的自动重建 clone）。
"""

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from fastapi import APIRouter, HTTPException

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SPIDER_DIR = os.path.join(ROOT_DIR, "third_party", "DouYin_Spider")
STATUS_FILE = os.path.join(ROOT_DIR, "data", "spider_update_status.json")
UPSTREAM_REPO = "https://github.com/cv-cat/DouYin_Spider.git"
CHECK_INTERVAL_SECONDS = 24 * 3600  # 每 24 小时自动检查一次

router = APIRouter(tags=["DouYin Spider Auto Updater"])

_update_lock = threading.Lock()
_monitor_started = False


def _git_env() -> dict:
    """构造带代理配置的 git 子进程环境变量"""
    env = os.environ.copy()
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                proxy_url = (json.load(f).get("proxy_url") or "").strip()
            if proxy_url:
                env["HTTP_PROXY"] = proxy_url
                env["HTTPS_PROXY"] = proxy_url
                env["http_proxy"] = proxy_url
                env["https_proxy"] = proxy_url
        except Exception:
            pass
    return env


def _run_git(args: list, cwd: str = None, timeout: int = 30):
    return subprocess.run(
        ["git"] + args,
        cwd=cwd,
        env=_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _get_local_commit_info() -> dict:
    """获取本地 third_party/DouYin_Spider 的当前 commit 信息"""
    if not os.path.exists(SPIDER_DIR):
        return {"installed": False, "has_git": False, "commit": "", "commit_short": "未安装", "commit_date": ""}
    git_dir = os.path.join(SPIDER_DIR, ".git")
    if not os.path.exists(git_dir):
        return {"installed": True, "has_git": False, "commit": "", "commit_short": "静态快照(无.git)", "commit_date": ""}
    try:
        r = _run_git(["log", "-1", "--format=%H|%ci"], cwd=SPIDER_DIR, timeout=10)
        if r.returncode == 0 and "|" in r.stdout:
            full_hash, cdate = r.stdout.strip().split("|", 1)
            return {
                "installed": True,
                "has_git": True,
                "commit": full_hash.strip(),
                "commit_short": full_hash.strip()[:7],
                "commit_date": cdate.strip()[:19],
            }
    except Exception:
        pass
    return {"installed": True, "has_git": True, "commit": "", "commit_short": "未知", "commit_date": ""}


def _save_status(status: dict):
    os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


def _load_cached_status() -> dict:
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def check_spider_update() -> dict:
    """检查上游 cv-cat/DouYin_Spider 是否有新提交"""
    local_info = _get_local_commit_info()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    remote_commit = ""
    remote_short = ""
    error_msg = ""

    try:
        r = _run_git(["ls-remote", UPSTREAM_REPO, "HEAD"], timeout=25)
        if r.returncode == 0 and r.stdout.strip():
            remote_commit = r.stdout.strip().split()[0]
            remote_short = remote_commit[:7]
        else:
            error_msg = (r.stderr or r.stdout or "无法连接上游仓库").strip()[:200]
    except Exception as e:
        error_msg = f"检测超时或异常: {e}"

    has_update = False
    if remote_commit:
        if not local_info["installed"] or not local_info["commit"]:
            has_update = True
        elif local_info["commit"] != remote_commit:
            has_update = True

    result = {
        "status": "success" if not error_msg else "warning",
        "installed": local_info["installed"],
        "has_git": local_info["has_git"],
        "local_commit": local_info["commit"],
        "local_short": local_info["commit_short"],
        "local_date": local_info["commit_date"],
        "remote_commit": remote_commit,
        "remote_short": remote_short or "-",
        "has_update": has_update,
        "last_checked_at": now_str,
        "error": error_msg,
    }
    _save_status(result)
    return result


def _monitor_loop():
    """后台每 24 小时自动检测一次上游协议库更新"""
    time.sleep(20)
    while True:
        try:
            res = check_spider_update()
            if res.get("has_update"):
                print(f"[SpiderUpdater] 🔔 检测到 DouYin_Spider 上游有新版本: {res.get('local_short')} -> {res.get('remote_short')}")
            else:
                print(f"[SpiderUpdater] 自动巡检完成，当前协议库 ({res.get('local_short')}) 已是最新。")
        except Exception as e:
            print(f"[SpiderUpdater] 自动检测异常: {e}")
        time.sleep(CHECK_INTERVAL_SECONDS)


def start_spider_update_monitor():
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True
    threading.Thread(target=_monitor_loop, daemon=True, name="spider-update-monitor").start()


@router.get("/api/douyin/spider/status")
def get_spider_status_endpoint():
    """返回缓存的更新状态与实时本地版本信息"""
    cached = _load_cached_status()
    local_info = _get_local_commit_info()
    if not cached:
        return {
            "status": "success",
            "installed": local_info["installed"],
            "has_git": local_info["has_git"],
            "local_commit": local_info["commit"],
            "local_short": local_info["commit_short"],
            "local_date": local_info["commit_date"],
            "remote_commit": "",
            "remote_short": "未检测",
            "has_update": False,
            "last_checked_at": "尚未检测",
            "error": "",
        }
    # 始终以实时本地 commit 为准
    cached["installed"] = local_info["installed"]
    cached["has_git"] = local_info["has_git"]
    cached["local_commit"] = local_info["commit"]
    cached["local_short"] = local_info["commit_short"]
    cached["local_date"] = local_info["commit_date"]
    if cached.get("remote_commit") and local_info["commit"]:
        cached["has_update"] = cached["remote_commit"] != local_info["commit"]
    return cached


@router.post("/api/douyin/spider/check")
def trigger_spider_check_endpoint():
    """手动立即检测 DouYin_Spider 上游更新"""
    return check_spider_update()


@router.post("/api/douyin/spider/update")
def update_spider_endpoint():
    """一键拉取上游最新 DouYin_Spider 协议库代码"""
    if not _update_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="协议库正在更新中，请稍候...")
    try:
        os.makedirs(os.path.dirname(SPIDER_DIR), exist_ok=True)
        git_dir = os.path.join(SPIDER_DIR, ".git")

        if os.path.exists(git_dir):
            r_fetch = _run_git(["fetch", "--depth", "1", "origin"], cwd=SPIDER_DIR, timeout=60)
            if r_fetch.returncode != 0:
                raise HTTPException(status_code=502, detail=f"git fetch 失败: {(r_fetch.stderr or r_fetch.stdout).strip()[:300]}")
            r_reset = _run_git(["reset", "--hard", "FETCH_HEAD"], cwd=SPIDER_DIR, timeout=30)
            if r_reset.returncode != 0:
                raise HTTPException(status_code=500, detail=f"git reset 失败: {(r_reset.stderr or r_reset.stdout).strip()[:300]}")
        else:
            tmp_dir = SPIDER_DIR + "_tmp_clone"
            if os.path.exists(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)
            r_clone = _run_git(["clone", "--depth", "1", UPSTREAM_REPO, tmp_dir], timeout=90)
            if r_clone.returncode != 0:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise HTTPException(status_code=502, detail=f"git clone 失败: {(r_clone.stderr or r_clone.stdout).strip()[:300]}")
            if os.path.exists(SPIDER_DIR):
                shutil.rmtree(SPIDER_DIR, ignore_errors=True)
            os.replace(tmp_dir, SPIDER_DIR)

        # 更新完立即刷新状态文件
        new_status = check_spider_update()
        return {
            "status": "success",
            "message": f"抖音协议库已更新至最新版本 ({new_status.get('local_short')})",
            "data": new_status,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新协议库异常: {e}")
    finally:
        _update_lock.release()

