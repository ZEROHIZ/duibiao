"""
scripts/pachopngjiaoben/douyin_work_detail.py
核心职责：在独立隔离的子进程中调用 third_party/DouYin_Spider 的 DouyinAPI.get_work_info 解析单作品详情。
设计目的：避免 FastAPI 主进程已加载 scripts/utils 导致的 sys.modules['utils'] 命名冲突，以及消除进程内 os.chdir() 的线程安全隐患。
输入约定：通过标准输入 (stdin) 传入 JSON: {"work_url": "...", "cookie": "..."}，避免 Cookie 暴露在命令行参数中。
"""

import json
import os
import sys

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stdin and hasattr(sys.stdin, "reconfigure"):
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SPIDER_DIR = os.path.join(ROOT_DIR, "third_party", "DouYin_Spider")


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def main() -> None:
    try:
        raw_input = sys.stdin.read().strip()
        req = json.loads(raw_input) if raw_input else {}
    except Exception as exc:
        _emit({"status": "error", "detail": f"解析标准输入 JSON 失败: {exc}"})
        return

    work_url = str(req.get("work_url") or "").strip()
    cookie_str = str(req.get("cookie") or "").strip()
    if not work_url:
        _emit({"status": "error", "detail": "缺少 work_url 参数"})
        return
    if not cookie_str:
        _emit({"status": "error", "detail": "未配置抖音 Cookie"})
        return
    if not os.path.isdir(SPIDER_DIR):
        _emit({"status": "error", "detail": f"未找到抖音协议库目录: {SPIDER_DIR}"})
        return

    # 仅将 DouYin_Spider 置于 sys.path 首位并切换工作目录，确保 utils 指向协议库内部模块
    sys.path.insert(0, SPIDER_DIR)
    os.chdir(SPIDER_DIR)

    try:
        from dy_apis.douyin_api import DouyinAPI
        from builder.auth import DouyinAuth

        auth = DouyinAuth()
        auth.perepare_auth(cookie_str)
        res = DouyinAPI().get_work_info(auth, work_url)
        _emit({"status": "success", "data": res or {}})
    except Exception as exc:
        _emit({"status": "error", "detail": str(exc)})


if __name__ == "__main__":
    main()

