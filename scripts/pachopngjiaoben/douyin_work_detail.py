"""
scripts/pachopngjiaoben/douyin_work_detail.py
核心职责：在独立隔离的子进程中调用 third_party/DouYin_Spider 的 DouyinAPI.get_work_info 解析单作品详情，
并支持按需调用 get_work_out_comment 拉取高赞一级评论。
设计目的：避免 FastAPI 主进程已加载 scripts/utils 导致的 sys.modules['utils'] 命名冲突，以及消除进程内 os.chdir() 的线程安全隐患。
输入约定：通过标准输入 (stdin) 传入 JSON: {"work_url": "...", "cookie": "...", "fetch_comments": false, "max_comments": 20}。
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
    fetch_comments = bool(req.get("fetch_comments", False))
    try:
        max_comments = max(1, min(100, int(req.get("max_comments") or 20)))
    except Exception:
        max_comments = 20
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
        api = DouyinAPI()
        res = api.get_work_info(auth, work_url)

        comments_list = []
        comments_error = ""
        if fetch_comments:
            try:
                detail = (res or {}).get("aweme_detail") or {}
                author_sec_uid = str((detail.get("author") or {}).get("sec_uid") or "").strip()
                cursor = "0"
                seen_cids = set()
                max_pages = min(6, max(1, (max_comments + 4) // 5))
                for _ in range(max_pages):
                    c_resp = api.get_work_out_comment(auth, work_url, cursor=str(cursor))
                    items = (c_resp or {}).get("comments") or []
                    for c in items:
                        if not isinstance(c, dict):
                            continue
                        cid = str(c.get("cid") or "")
                        if cid and cid in seen_cids:
                            continue
                        if cid:
                            seen_cids.add(cid)
                        text = str(c.get("text") or "").strip()
                        if not text:
                            continue
                        user = c.get("user") or {}
                        u_sec = str(user.get("sec_uid") or "").strip()
                        comments_list.append(
                            {
                                "speaker": str(user.get("nickname") or "匿名").strip(),
                                "content": text,
                                "likes": int(c.get("digg_count") or 0),
                                "is_author": bool(author_sec_uid and u_sec == author_sec_uid),
                                "create_time": int(c.get("create_time") or 0),
                            }
                        )
                    has_more = bool((c_resp or {}).get("has_more"))
                    next_cursor = (c_resp or {}).get("cursor")
                    if not has_more or not items or len(comments_list) >= max_comments:
                        break
                    if next_cursor is None or str(next_cursor) == str(cursor):
                        break
                    cursor = str(next_cursor)
                comments_list.sort(key=lambda x: x["likes"], reverse=True)
                comments_list = comments_list[:max_comments]
            except Exception as ce:
                comments_error = str(ce)

        _emit(
            {
                "status": "success",
                "data": res or {},
                "comments": comments_list,
                "comments_error": comments_error,
            }
        )
    except Exception as exc:
        _emit({"status": "error", "detail": str(exc)})


if __name__ == "__main__":
    main()

