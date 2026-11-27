"""
scripts/pachopngjiaoben/douyin_protocol_search.py
核心职责：在独立隔离进程中调用 third_party/DouYin_Spider 执行抖音关键词实搜（视频/博主）。
设计目的：避免与主进程 scripts/utils 包名冲突，且协议库在线更新后无需重启后端即可立即生效。
"""

import argparse
import json
import os
import sys

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SPIDER_DIR = os.path.join(ROOT_DIR, "third_party", "DouYin_Spider")


def normalize_cookie(raw_cookie: str) -> str:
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


def load_cookie() -> str:
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if not os.path.exists(cfg_path):
        return ""
    with open(cfg_path, "r", encoding="utf-8") as f:
        return normalize_cookie(json.load(f).get("douyin_cookie", ""))


def main():
    parser = argparse.ArgumentParser(description="抖音协议实搜隔离脚本")
    parser.add_argument("--keyword", required=True)
    parser.add_argument("--type", default="video", choices=["video", "user"])
    parser.add_argument("--sort", default="0")
    parser.add_argument("--publish-time", default="0")
    args = parser.parse_args()

    cookie_str = load_cookie()
    if not cookie_str:
        print(json.dumps({"status": "error", "detail": "未配置抖音 Cookie，请先在『系统设置 -> 抖音采集与协议』中填写已登录的 Cookie。"}, ensure_ascii=False))
        sys.exit(0)

    if not os.path.exists(SPIDER_DIR):
        print(json.dumps({"status": "error", "detail": f"未找到协议库目录: {SPIDER_DIR}"}, ensure_ascii=False))
        sys.exit(0)

    # 仅将 DouYin_Spider 放在 sys.path 最前，避免任何同名 utils 冲突
    sys.path.insert(0, SPIDER_DIR)
    os.chdir(SPIDER_DIR)

    try:
        from dy_apis.douyin_api import DouyinAPI
        from builder.auth import DouyinAuth

        auth = DouyinAuth()
        auth.perepare_auth(cookie_str)
        api = DouyinAPI()

        if args.type == "user":
            res = api.search_user(auth, query=args.keyword, offset="0", num="15")
            if isinstance(res, dict) and res.get("status_code", 0) != 0:
                detail = res.get("status_msg") or f"抖音接口返回异常 (status_code={res.get('status_code')})，请检查 Cookie 是否失效"
                print(json.dumps({"status": "error", "detail": detail}, ensure_ascii=False))
                sys.exit(0)
            users = []
            for item in (res or {}).get("user_list", []) or []:
                ui = item.get("user_info", {}) or {}
                sec_uid = ui.get("sec_uid", "")
                if not sec_uid:
                    continue
                users.append({
                    "nickname": ui.get("nickname", ""),
                    "sec_uid": sec_uid,
                    "home_url": f"https://www.douyin.com/user/{sec_uid}",
                    "follower_count": ui.get("follower_count", 0),
                    "total_favorited": ui.get("total_favorited", 0),
                    "signature": (ui.get("signature") or "").strip(),
                    "unique_id": ui.get("unique_id") or ui.get("short_id") or "",
                })
            print(json.dumps({"status": "success", "search_type": "user", "items": users}, ensure_ascii=False))
        else:
            res = api.search_general_work(
                auth,
                query=args.keyword,
                sort_type=args.sort or "0",
                publish_time=args.publish_time or "0",
                offset="0",
            )
            if isinstance(res, dict) and res.get("status_code", 0) != 0:
                detail = res.get("status_msg") or f"抖音接口返回异常 (status_code={res.get('status_code')})，请检查 Cookie 是否失效"
                print(json.dumps({"status": "error", "detail": detail}, ensure_ascii=False))
                sys.exit(0)
            videos = []
            for item in (res or {}).get("data", []) or []:
                aweme = item.get("aweme_info")
                if not aweme:
                    continue
                author = aweme.get("author", {}) or {}
                stats = aweme.get("statistics", {}) or {}
                sec_uid = author.get("sec_uid", "")
                aweme_id = str(aweme.get("aweme_id", ""))
                videos.append({
                    "aweme_id": aweme_id,
                    "video_url": f"https://www.douyin.com/video/{aweme_id}" if aweme_id else "",
                    "desc": (aweme.get("desc") or "").strip(),
                    "nickname": author.get("nickname", ""),
                    "sec_uid": sec_uid,
                    "home_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else "",
                    "digg_count": stats.get("digg_count", 0),
                    "comment_count": stats.get("comment_count", 0),
                    "collect_count": stats.get("collect_count", 0),
                    "share_count": stats.get("share_count", 0),
                })
            print(json.dumps({"status": "success", "search_type": "video", "items": videos}, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"status": "error", "detail": f"协议搜索异常: {e}"}, ensure_ascii=False))


if __name__ == "__main__":
    main()

