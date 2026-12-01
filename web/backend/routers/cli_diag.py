"""
web/backend/routers/cli_diag.py
核心职责：智能体 CLI（Google Antigravity agy / OpenAI Codex）运行环境诊断、版本更新检查、一键安装、在线更新升级及升级后 `--help` 兼容性自检路由模块。
主要接口：
1. GET  /api/auth/cli/status         检测 agy 与 codex 安装状态、可执行路径和当前版本号
2. GET  /api/auth/cli/check-updates  纯检查 agy 与 codex 线上最新版本号（不触发下载安装）
3. POST /api/auth/cli/install        异步拉起 CLI 安装或更新升级（支持 mode: "install" | "upgrade"）
4. GET  /api/auth/cli/install-logs   轮询获取安装/升级实时终端日志与运行状态
"""

import json
import os
import platform as py_platform
import re
import shutil
import subprocess
import threading
import requests
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

try:
    from web.backend.services.cli_runtime import verify_cli_compatibility
except ImportError:
    from services.cli_runtime import verify_cli_compatibility

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
AGY_MANIFEST_BASE = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
CODEX_NPM_LATEST_URL = "https://registry.npmjs.org/@openai/codex/latest"

router = APIRouter(tags=["Agent CLI Diagnostics & Upgrade"])


def _get_proxies() -> dict | None:
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                proxy_url = (json.load(f).get("proxy_url") or "").strip()
            if proxy_url:
                return {"http": proxy_url, "https": proxy_url}
        except Exception:
            pass
    return None


def _extract_semver(text: str) -> str:
    m = re.search(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", text or "")
    return m.group(1) if m else ""


def _semver_tuple(ver: str) -> tuple:
    nums = re.findall(r"\d+", ver or "")
    return tuple(int(x) for x in nums[:3]) if nums else ()


def _detect_agy_manifest_platform() -> str:
    sys_name = py_platform.system().lower()
    machine = py_platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    if sys_name == "windows":
        return f"windows_{arch}"
    if sys_name == "darwin":
        return f"darwin_{arch}"
    return f"linux_{arch}"


class CLIInstallState:
    def __init__(self):
        self.process = None
        self.output_buffer = []
        self.lock = threading.Lock()


global_cli_install = CLIInstallState()


class CLIInstallRequest(BaseModel):
    provider: str
    mode: str = "install"  # "install" 或 "upgrade"


@router.get("/api/auth/cli/status")
def get_cli_status_endpoint():
    """检测 agy 与 codex 在当前环境中的路径与版本号"""
    agy_path = shutil.which("agy")
    agy_version = "未知"
    if agy_path:
        try:
            r = subprocess.run([agy_path, "--version"], capture_output=True, text=True, timeout=5)
            agy_version = (r.stdout.strip() or r.stderr.strip() or "已安装")[:100]
        except Exception:
            agy_version = "已安装"

    codex_path = shutil.which("codex")
    codex_version = "未知"
    if codex_path:
        try:
            r = subprocess.run([codex_path, "--version"], capture_output=True, text=True, timeout=5)
            codex_version = (r.stdout.strip() or r.stderr.strip() or "已安装")[:100]
        except Exception:
            codex_version = "已安装"

    return {
        "status": "success",
        "google": {
            "installed": bool(agy_path),
            "path": agy_path or "未找到",
            "version": agy_version,
        },
        "openai": {
            "installed": bool(codex_path),
            "path": codex_path or "未找到",
            "version": codex_version,
        },
    }


@router.get("/api/auth/cli/check-updates")
def check_cli_updates_endpoint():
    """纯检查 agy 与 codex 的线上最新版本并与本地版本比对（不执行下载）"""
    status_data = get_cli_status_endpoint()
    proxies = _get_proxies()

    # 1. Google Antigravity CLI (agy)
    g_cur = _extract_semver(status_data["google"]["version"])
    g_latest = ""
    g_err = ""
    try:
        plat = _detect_agy_manifest_platform()
        resp = requests.get(f"{AGY_MANIFEST_BASE}/{plat}.json", proxies=proxies, timeout=12)
        if resp.status_code == 200:
            g_latest = _extract_semver(str(resp.json().get("version", "")))
        else:
            g_err = f"HTTP {resp.status_code}"
    except Exception as e:
        g_err = str(e)[:120]

    g_has_update = bool(g_cur and g_latest and _semver_tuple(g_latest) > _semver_tuple(g_cur))

    # 2. OpenAI Codex CLI (codex)
    o_cur = _extract_semver(status_data["openai"]["version"])
    o_latest = ""
    o_err = ""
    try:
        resp = requests.get(CODEX_NPM_LATEST_URL, proxies=proxies, timeout=12)
        if resp.status_code == 200:
            o_latest = _extract_semver(str(resp.json().get("version", "")))
        else:
            o_err = f"HTTP {resp.status_code}"
    except Exception as e:
        o_err = str(e)[:120]

    if not o_latest:
        npm_bin = shutil.which("npm")
        if npm_bin:
            try:
                r = subprocess.run([npm_bin, "view", "@openai/codex", "version"], capture_output=True, text=True, timeout=12)
                if r.returncode == 0:
                    o_latest = _extract_semver(r.stdout)
                    o_err = ""
            except Exception:
                pass

    o_has_update = bool(o_cur and o_latest and _semver_tuple(o_latest) > _semver_tuple(o_cur))

    return {
        "status": "success",
        "google": {
            "installed": status_data["google"]["installed"],
            "current": g_cur or status_data["google"]["version"],
            "latest": g_latest,
            "has_update": g_has_update,
            "error": g_err,
        },
        "openai": {
            "installed": status_data["openai"]["installed"],
            "current": o_cur or status_data["openai"]["version"],
            "latest": o_latest,
            "has_update": o_has_update,
            "error": o_err,
        },
    }


@router.post("/api/auth/cli/install")
def cli_install_endpoint(body: CLIInstallRequest):
    """拉起 CLI 安装或更新升级任务"""
    provider = body.provider.lower()
    mode = (body.mode or "install").lower()
    is_upgrade = mode == "upgrade"
    action_label = "更新升级" if is_upgrade else "安装"
    is_windows = os.name == "nt"

    if provider == "google":
        if is_upgrade:
            # agy CLI 自带原生 update 子命令：会先比对版本号，已是最新直接跳过，不会误下载 Antigravity 桌面版 IDE
            agy_bin = shutil.which("agy")
            if agy_bin:
                full_cmd = f'"{agy_bin}" update'
            elif is_windows:
                full_cmd = 'powershell -Command "irm https://antigravity.google/cli/install.ps1 | iex"'
            else:
                full_cmd = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
        else:
            if is_windows:
                full_cmd = 'powershell -Command "irm https://antigravity.google/cli/install.ps1 | iex"'
            else:
                full_cmd = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
    elif provider == "openai":
        full_cmd = "npm install -g @openai/codex@latest" if is_upgrade else "npm install -g @openai/codex"
    else:
        raise HTTPException(status_code=400, detail="未知的服务商")

    with global_cli_install.lock:
        if global_cli_install.process and global_cli_install.process.poll() is None:
            return {"status": "success", "message": f"{action_label}任务已在运行中"}

        global_cli_install.output_buffer = [f"[System] 正在拉起{action_label}: {full_cmd}\n"]
        ansi_escape = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\([A-Z]|[^\[(])")

        try:
            proc = subprocess.Popen(
                full_cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            global_cli_install.process = proc

            def _read(p, state, label):
                for line in p.stdout:
                    clean = ansi_escape.sub("", line)
                    with state.lock:
                        state.output_buffer.append(clean)
                        if len(state.output_buffer) > 500:
                            state.output_buffer.pop(0)
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass
                with state.lock:
                    state.output_buffer.append(f"\n[System] {label}命令已完成，退出码: {p.returncode}\n")

                if p.returncode == 0:
                    cfg_data = {}
                    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
                    if os.path.exists(cfg_path):
                        try:
                            with open(cfg_path, "r", encoding="utf-8") as cf:
                                cfg_data = json.load(cf)
                        except Exception:
                            cfg_data = {}
                    try:
                        check = verify_cli_compatibility(provider, cfg_data)
                        tag = "PASS" if check.get("ok") else "WARN"
                        line_msg = f"[SelfCheck:{tag}] {check.get('summary', '')}\n"
                    except Exception as exc:
                        line_msg = f"[SelfCheck:WARN] 兼容性自检异常: {exc}\n"
                    with state.lock:
                        state.output_buffer.append(line_msg)

            threading.Thread(target=_read, args=(proc, global_cli_install, action_label), daemon=True).start()
            return {"status": "success", "message": f"{action_label}任务已启动"}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"启动{action_label}失败: {e}")


@router.get("/api/auth/cli/install-logs")
def cli_install_logs_endpoint():
    with global_cli_install.lock:
        is_running = global_cli_install.process is not None and global_cli_install.process.poll() is None
        logs = "".join(global_cli_install.output_buffer)
    return {"status": "success", "logs": logs, "is_running": is_running}

