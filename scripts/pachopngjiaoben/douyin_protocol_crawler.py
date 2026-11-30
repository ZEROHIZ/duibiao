"""
文件名：douyin_protocol_crawler.py
核心职责：基于 cv-cat/DouYin_Spider 的抖音纯协议数据采集脚本（免浏览器，支持作品列表与评论抓取）。
主要功能：
1. 自动从 data/config.json 读取 douyin_cookie（兼容标准 Cookie 字符串及浏览器导出的 JSON Cookie 数组）。
2. 自动解析抖音分享短链（v.douyin.com）为标准用户主页 sec_uid URL。
3. 通过协议接口快速获取博主主页信息、最新 N 条作品及一级评论列表。
4. 1:1 归一化为 douyin_data.json 标准结构，无缝衔接 convert_douyin_notes.py 与下游流水线。
"""

import os
import sys
import json
import time
import re
import sqlite3
import argparse
from datetime import datetime

# Windows GBK 终端 UTF-8 兼容
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SPIDER_DIR = os.path.join(ROOT_DIR, "third_party", "DouYin_Spider")


def normalize_cookie_string(raw_cookie: str) -> str:
    """将标准 Cookie 字符串或浏览器导出的 JSON Cookie 数组统一规范化为 'k=v; k2=v2' 字符串"""
    if not raw_cookie:
        return ""
    text = raw_cookie.strip()
    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                seen = {}
                for c in items:
                    if not isinstance(c, dict):
                        continue
                    name = str(c.get("name", "")).strip()
                    val = str(c.get("value", ""))
                    if not name:
                        continue
                    seen[name] = val
                return "; ".join(f"{k}={v}" for k, v in seen.items())
        except Exception:
            pass
    return text


def load_douyin_config() -> dict:
    """从 data/config.json 读取抖音协议采集相关配置"""
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if not os.path.exists(cfg_path):
        return {"cookie": "", "max_comments": 20, "skip_existing": True}
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return {
            "cookie": normalize_cookie_string(cfg.get("douyin_cookie", "")),
            "max_comments": int(cfg.get("douyin_max_comments", 20)),
            "skip_existing": bool(cfg.get("douyin_skip_existing", True)),
        }
    except Exception as e:
        print(f"[ProtocolCrawler] 读取 config.json 失败: {e}")
        return {"cookie": "", "max_comments": 20, "skip_existing": True}


def load_existing_aweme_ids(blogger_names: list) -> set:
    """合并读取 SQLite (blogger_notes.id) 与本地 douyin_data.json (_feed_id) 中的已抓视频 ID"""
    existing = set()

    # 1. SQLite 数据库中已入库的全部视频 ID
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            rows = conn.execute("SELECT id FROM blogger_notes").fetchall()
            for r in rows:
                if r and r[0]:
                    existing.add(str(r[0]).strip())
            conn.close()
        except Exception as e:
            print(f"[ProtocolCrawler] 读取数据库已抓 ID 失败（忽略）: {e}")

    # 2. 本地原始 JSON 缓存中的 _feed_id
    for bname in set(n for n in blogger_names if n):
        raw_path = os.path.join(ROOT_DIR, "data", "raw", bname, "douyin_data.json")
        if os.path.exists(raw_path):
            try:
                with open(raw_path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("_feed_id"):
                            existing.add(str(it["_feed_id"]).strip())
            except Exception:
                pass

    return existing


def resolve_user_url(raw_url: str) -> str:
    """将 v.douyin.com 短链或带多余查询参数的主页链规整为干净的 https://www.douyin.com/user/{sec_uid}"""
    url = (raw_url or "").strip()
    if not url:
        return ""
    # 从分享文案中提取 URL
    m = re.search(r"https?://[^\s]+", url)
    if m:
        url = m.group(0)

    if "v.douyin.com" in url:
        try:
            import requests
            r = requests.get(
                url,
                allow_redirects=True,
                timeout=15,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            )
            url = r.url
        except Exception as e:
            print(f"[ProtocolCrawler] 解析短链接失败 ({url}): {e}")

    m_sec = re.search(r"/user/([^/?#]+)", url)
    if m_sec:
        return f"https://www.douyin.com/user/{m_sec.group(1)}"
    return url


def _load_spider_client(cookie_str: str):
    """加载 DouYin_Spider 的 API 与 Auth 对象"""
    if not os.path.exists(SPIDER_DIR):
        raise RuntimeError(f"未找到 DouYin_Spider 目录: {SPIDER_DIR}")
    if SPIDER_DIR not in sys.path:
        sys.path.insert(0, SPIDER_DIR)
    prev_cwd = os.getcwd()
    try:
        os.chdir(SPIDER_DIR)
        from dy_apis.douyin_api import DouyinAPI
        from builder.auth import DouyinAuth

        auth = DouyinAuth()
        auth.perepare_auth(cookie_str)
        return DouyinAPI(), auth
    finally:
        os.chdir(prev_cwd)


def extract_title(desc: str) -> str:
    if not desc:
        return "无标题视频"
    first_line = desc.split("\n")[0].strip()
    return first_line or "无标题视频"


def _extract_duration_sec(v: dict) -> int:
    """从抖音 aweme 原始结构提取视频时长（秒）；接口返回单位为毫秒"""
    if not isinstance(v, dict):
        return 0
    raw_ms = v.get("duration")
    if not raw_ms and isinstance(v.get("video"), dict):
        raw_ms = v["video"].get("duration")
    try:
        ms = float(raw_ms or 0)
    except Exception:
        return 0
    if ms <= 0:
        return 0
    return max(1, int(round(ms / 1000.0)))


def normalize_douyin_video(v: dict):
    """将抖音原始 aweme 对象归一化为 douyin_data.json 单条结构（与 douyin_crawler.py 保持一致）"""
    if not v or "aweme_id" not in v:
        return None
    vid = str(v["aweme_id"])
    statistics = v.get("statistics", {}) or {}
    desc_text = v.get("desc", "") or ""
    title = extract_title(desc_text)
    time_val = v.get("create_time", 0) or int(datetime.now().timestamp())
    duration_sec = _extract_duration_sec(v)

    play_url = ""
    video_node = v.get("video", {}) or {}
    play_addr = video_node.get("play_addr", {}) or {}
    url_list = play_addr.get("url_list", [])
    if isinstance(url_list, list) and url_list:
        douyin_url = next((u for u in url_list if u and "www.douyin.com" in u), None)
        play_url = douyin_url or url_list[0]

    desc = play_url if play_url else desc_text
    return {
        "_feed_id": vid,
        "captureSource": "protocol",
        "note": {
            "noteId": vid,
            "title": title,
            "desc": desc,
            "type": "video",
            "time": time_val,
            "duration": duration_sec,
            "shareUrl": f"https://www.douyin.com/video/{vid}",
            "interactInfo": {
                "likedCount": str(statistics.get("digg_count", 0)),
                "collectedCount": str(statistics.get("collect_count", 0)),
                "commentCount": str(statistics.get("comment_count", 0)),
                "sharedCount": str(statistics.get("share_count", 0)),
            },
        },
        "comments": {"list": []},
    }


def save_to_json(new_items: list, filename: str):
    """增量去重写入 douyin_data.json（与 douyin_crawler.py 逻辑一致）"""
    dir_name = os.path.dirname(os.path.abspath(filename))
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)

    existing_items = []
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing_items = loaded
        except Exception:
            existing_items = []

    db_map = {item["_feed_id"]: item for item in existing_items if isinstance(item, dict) and "_feed_id" in item}
    for new_item in new_items:
        vid = new_item["_feed_id"]
        if vid not in db_map:
            db_map[vid] = new_item
        else:
            existing = db_map[vid]
            existing["note"]["title"] = new_item["note"]["title"]
            existing["note"]["desc"] = new_item["note"]["desc"]
            existing["note"]["time"] = new_item["note"]["time"]
            if new_item["note"].get("duration", 0) > 0:
                existing["note"]["duration"] = new_item["note"]["duration"]
            existing["note"]["interactInfo"] = new_item["note"]["interactInfo"]
            if "shareUrl" in new_item["note"]:
                existing["note"]["shareUrl"] = new_item["note"]["shareUrl"]
            existing_comments = existing.setdefault("comments", {}).setdefault("list", [])
            cid_set = {str(c.get("cid")) for c in existing_comments if c.get("cid")}
            for nc in new_item.get("comments", {}).get("list", []):
                nc_id = str(nc.get("cid", ""))
                if nc_id and nc_id not in cid_set:
                    existing_comments.append(nc)
                    cid_set.add(nc_id)

    with open(filename, "w", encoding="utf-8") as f:
        json.dump(list(db_map.values()), f, ensure_ascii=False, indent=2)


def _safe_nonneg_int(val) -> int:
    try:
        return max(0, int(float(val or 0)))
    except Exception:
        return 0


def _refresh_existing_metrics(skipped_raw_list: list, raw_json_paths: list = None, db_path: str = None) -> int:
    """增量去重跳过旧视频时，零额外请求顺便刷新已入库作品的点赞/收藏/评论/分享/视频时长并重算博主均值"""
    if not skipped_raw_list:
        return 0

    metrics_by_id = {}
    for raw_v in skipped_raw_list:
        if not isinstance(raw_v, dict):
            continue
        vid = str(raw_v.get("aweme_id", "")).strip()
        if not vid:
            continue
        stats = raw_v.get("statistics") or {}
        metrics_by_id[vid] = {
            "likes": _safe_nonneg_int(stats.get("digg_count", 0)),
            "collects": _safe_nonneg_int(stats.get("collect_count", 0)),
            "comments": _safe_nonneg_int(stats.get("comment_count", 0)),
            "shares": _safe_nonneg_int(stats.get("share_count", 0)),
            "duration_sec": _extract_duration_sec(raw_v),
        }

    if not metrics_by_id:
        return 0

    target_db = db_path or os.path.join(ROOT_DIR, "data", "distiller.db")
    updated_notes = 0
    if os.path.exists(target_db):
        try:
            conn = sqlite3.connect(target_db, timeout=15.0)
            cursor = conn.cursor()
            note_cols = {col[1] for col in cursor.execute("PRAGMA table_info(blogger_notes);").fetchall()}
            if "duration_sec" not in note_cols:
                cursor.execute("ALTER TABLE blogger_notes ADD COLUMN duration_sec INTEGER DEFAULT 0;")

            affected_bloggers = set()
            for vid, m in metrics_by_id.items():
                row = cursor.execute("SELECT blogger_id FROM blogger_notes WHERE id = ?", (vid,)).fetchone()
                if not row:
                    continue
                if row[0] is not None:
                    affected_bloggers.add(row[0])
                cursor.execute(
                    """
                    UPDATE blogger_notes
                    SET likes = ?,
                        collects = ?,
                        comments = ?,
                        shares = ?,
                        duration_sec = CASE WHEN ? > 0 THEN ? ELSE COALESCE(duration_sec, 0) END
                    WHERE id = ?
                    """,
                    (
                        m["likes"],
                        m["collects"],
                        m["comments"],
                        m["shares"],
                        m["duration_sec"],
                        m["duration_sec"],
                        vid,
                    ),
                )
                updated_notes += cursor.rowcount

            for bid in affected_bloggers:
                agg = cursor.execute(
                    """
                    SELECT
                        COUNT(*),
                        COALESCE(SUM(likes), 0),
                        COALESCE(SUM(collects), 0),
                        COALESCE(SUM(comments), 0)
                    FROM blogger_notes
                    WHERE blogger_id = ?
                    """,
                    (bid,),
                ).fetchone()
                cnt = int(agg[0] or 0) if agg else 0
                if cnt > 0:
                    t_likes = int(agg[1] or 0)
                    t_collects = int(agg[2] or 0)
                    t_comments = int(agg[3] or 0)
                    cursor.execute(
                        """
                        UPDATE bloggers
                        SET total_likes = ?,
                            total_collects = ?,
                            total_comments = ?,
                            avg_likes = ?,
                            avg_collects = ?,
                            avg_comments = ?
                        WHERE id = ?
                        """,
                        (
                            t_likes,
                            t_collects,
                            t_comments,
                            round(t_likes / cnt),
                            round(t_collects / cnt),
                            round(t_comments / cnt),
                            bid,
                        ),
                    )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[ProtocolCrawler] 刷新已有作品互动指标失败（忽略）: {e}")

    for raw_path in raw_json_paths or []:
        if not raw_path or not os.path.exists(raw_path):
            continue
        try:
            with open(raw_path, "r", encoding="utf-8") as f:
                items = json.load(f)
            if not isinstance(items, list):
                continue
            changed = False
            for it in items:
                if not isinstance(it, dict):
                    continue
                fid = str(it.get("_feed_id", "")).strip()
                if fid in metrics_by_id and isinstance(it.get("note"), dict):
                    m = metrics_by_id[fid]
                    it["note"]["interactInfo"] = {
                        "likedCount": str(m["likes"]),
                        "collectedCount": str(m["collects"]),
                        "commentCount": str(m["comments"]),
                        "sharedCount": str(m["shares"]),
                    }
                    if m["duration_sec"] > 0:
                        it["note"]["duration"] = m["duration_sec"]
                    changed = True
            if changed:
                with open(raw_path, "w", encoding="utf-8") as f:
                    json.dump(items, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[ProtocolCrawler] 同步更新原始 JSON 互动指标失败（忽略）: {e}")

    return updated_notes


def _sync_blogger_nickname_to_db(home_url: str, old_name: str, real_nickname: str) -> str:
    """若抓取到的真实博主昵称与数据库占位名不一致，则同步更新 bloggers 表"""
    if not real_nickname or real_nickname == old_name or not home_url:
        return old_name
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    if not os.path.exists(db_path):
        return old_name
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        exists = conn.execute("SELECT 1 FROM bloggers WHERE name = ?", (real_nickname,)).fetchone()
        if not exists:
            conn.execute("UPDATE bloggers SET name = ? WHERE home_url = ?", (real_nickname, home_url))
            conn.commit()
            print(f"[ProtocolCrawler] 已自动更新数据库博主名称: {old_name} -> {real_nickname}")
            conn.close()
            return real_nickname
        conn.close()
    except Exception as e:
        print(f"[ProtocolCrawler] 更新数据库博主名失败（忽略）: {e}")
    return old_name


def crawl_blogger_by_protocol(blogger_name: str, raw_url: str, max_videos: int = 5, max_comments: int = None, skip_existing: bool = None):
    dy_cfg = load_douyin_config()
    cookie_str = dy_cfg["cookie"]
    if max_comments is None:
        max_comments = dy_cfg["max_comments"]
    if skip_existing is None:
        skip_existing = dy_cfg["skip_existing"]
    if not cookie_str:
        raise RuntimeError("未配置抖音 Cookie！请前往『系统设置 -> 抖音采集与协议』填写已登录的 Cookie，或切换回浏览器方式。")

    user_url = resolve_user_url(raw_url)
    if not user_url or "/user/" not in user_url:
        raise RuntimeError(f"无法解析出有效的抖音主页 sec_uid 链接: {raw_url}")

    is_fetch_all = (max_videos is not None and int(max_videos) <= 0)
    skip_label = "开启（增量去重）" if skip_existing else "关闭（全量覆盖）"
    limit_label = "全部作品（手动全量模式）" if is_fetch_all else f"仅扫描主页前 {max_videos} 条"
    print(f"[ProtocolCrawler] 启动协议采集 | 博主: {blogger_name} | 范围: {limit_label} | 评论上限: {max_comments} 条 | 跳过已抓: {skip_label}")
    print(f"[ProtocolCrawler] 目标主页: {user_url}")

    api, auth = _load_spider_client(cookie_str)

    # 1. 获取博主信息
    prev_cwd = os.getcwd()
    os.chdir(SPIDER_DIR)
    total_scanned = 0
    skipped_count = 0
    try:
        real_name = blogger_name
        try:
            uinfo = api.get_user_info(auth, user_url)
            user_obj = (uinfo or {}).get("user", {})
            nickname = user_obj.get("nickname")
            if nickname:
                print(
                    f"[ProtocolCrawler] 主页信息: {nickname} | 粉丝: {user_obj.get('follower_count', 0)} "
                    f"| 作品数: {user_obj.get('aweme_count', 0)}"
                )
                real_name = _sync_blogger_nickname_to_db(raw_url, blogger_name, nickname)
        except Exception as e:
            print(f"[ProtocolCrawler] 获取主页信息失败（继续尝试拉取作品）: {e}")

        existing_ids = load_existing_aweme_ids([blogger_name, real_name]) if skip_existing else set()
        if skip_existing:
            print(f"[ProtocolCrawler] 已加载去重基准库: {len(existing_ids)} 条历史视频 ID")

        # 2. 分页拉取作品列表：
        #    - 常规模式 (max_videos > 0): 仅扫描主页前 max_videos 条，跳过已抓视频，只抓其中的新增条数
        #    - 全量模式 (max_videos <= 0): 翻页扫描博主全部作品直到 has_more=False（最多 200 页防死循环）
        collected_raw = []
        skipped_refresh_raw = []
        seen_in_run = set()
        max_cursor = "0"
        page_idx = 0
        max_pages = 200 if is_fetch_all else 20
        while page_idx < max_pages:
            if not is_fetch_all and total_scanned >= max_videos:
                break
            page_idx += 1
            wres = api.get_user_work_info(auth, user_url, max_cursor=max_cursor)
            aweme_list = (wres or {}).get("aweme_list") or []
            if not aweme_list:
                break
            for raw_v in aweme_list:
                vid = str(raw_v.get("aweme_id", "")).strip()
                if not vid or vid in seen_in_run:
                    continue
                seen_in_run.add(vid)
                total_scanned += 1
                if skip_existing and vid in existing_ids:
                    skipped_count += 1
                    skipped_refresh_raw.append(raw_v)
                else:
                    collected_raw.append(raw_v)
                if not is_fetch_all and total_scanned >= max_videos:
                    break
            if not wres.get("has_more"):
                break
            max_cursor = str(wres.get("max_cursor", "0"))
            time.sleep(0.4)

        raw_paths_to_refresh = [os.path.join(ROOT_DIR, "data", "raw", real_name, "douyin_data.json")]
        if real_name != blogger_name:
            raw_paths_to_refresh.append(os.path.join(ROOT_DIR, "data", "raw", blogger_name, "douyin_data.json"))
        refreshed_cnt = _refresh_existing_metrics(skipped_refresh_raw, raw_paths_to_refresh) if skipped_refresh_raw else 0

        if skip_existing and skipped_count > 0:
            print(f"[ProtocolCrawler] 共扫描 {total_scanned} 条作品：跳过已抓 {skipped_count} 条（已顺便刷新 {refreshed_cnt} 条互动点赞数据），待抓新视频 {len(collected_raw)} 条")
        else:
            print(f"[ProtocolCrawler] 成功拉取作品 {len(collected_raw)} 条，开始获取评论（每条上限 {max_comments} 条）...")

        if len(collected_raw) == 0:
            if skip_existing and total_scanned > 0:
                print(f"✅ [ProtocolCrawler] 该博主暂无新增视频（已跳过 {skipped_count} 条历史视频，刷新 {refreshed_cnt} 条点赞/互动指标），跳过重复采集。")
                return
            raise RuntimeError("协议采集未获取到任何作品，请检查抖音 Cookie 是否过期或主页链接是否正确。")

        # 3. 归一化并按游标分页拉取一级热门评论
        normalized_items = []
        for idx, raw_v in enumerate(collected_raw, 1):
            item = normalize_douyin_video(raw_v)
            if not item:
                continue
            vid = item["_feed_id"]
            video_url = f"https://www.douyin.com/video/{vid}"
            if max_comments > 0:
                try:
                    comments = []
                    cursor = "0"
                    c_page = 0
                    while len(comments) < max_comments and c_page < 15:
                        c_page += 1
                        cres = api.get_work_out_comment(auth, video_url, cursor=cursor)
                        batch = (cres or {}).get("comments") or []
                        if not batch:
                            break
                        comments.extend(batch)
                        if not cres.get("has_more"):
                            break
                        cursor = str(cres.get("cursor", "0"))
                        time.sleep(0.25)
                    item["comments"]["list"] = comments[:max_comments]
                    print(f"  [{idx}/{len(collected_raw)}] {item['note']['title'][:28]} | 赞:{item['note']['interactInfo']['likedCount']} | 抓到评论:{len(item['comments']['list'])}条")
                except Exception as ce:
                    print(f"  [{idx}/{len(collected_raw)}] {item['note']['title'][:28]} | 评论获取失败: {ce}")
            else:
                print(f"  [{idx}/{len(collected_raw)}] {item['note']['title'][:28]} | 已配置跳过评论抓取")
            normalized_items.append(item)
            time.sleep(0.3)
    finally:
        os.chdir(prev_cwd)

    if not normalized_items:
        raise RuntimeError("协议采集未获取到有效作品数据。")

    # 同时写入目标名路径（若名称未变则只有一个路径）
    out_path = os.path.join(ROOT_DIR, "data", "raw", real_name, "douyin_data.json")
    save_to_json(normalized_items, out_path)
    if real_name != blogger_name:
        old_path = os.path.join(ROOT_DIR, "data", "raw", blogger_name, "douyin_data.json")
        save_to_json(normalized_items, old_path)

    print(f"[ProtocolCrawler] 采集完成！本次新增保存 {len(normalized_items)} 条作品（跳过重复 {skipped_count} 条）至 {out_path}")


def main():
    parser = argparse.ArgumentParser(description="抖音纯协议采集脚本 (DouYin_Spider)")
    parser.add_argument("--blogger", required=True, help="博主名称")
    parser.add_argument("--url", default="", help="博主主页链接或分享短链")
    parser.add_argument("--max-videos", type=int, default=5, help="最大抓取视频数")
    parser.add_argument("--max-comments", type=int, default=None, help="单视频最大抓取评论数（默认读取 config.json）")
    parser.add_argument("--headless", default="true", help="兼容参数（协议模式无需浏览器）")
    args = parser.parse_args()

    url = args.url
    if not url:
        # 兜底从数据库查询 home_url
        db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
        if os.path.exists(db_path):
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT home_url FROM bloggers WHERE name = ?", (args.blogger,)).fetchone()
            conn.close()
            if row and row[0]:
                url = row[0]

    crawl_blogger_by_protocol(args.blogger, url, args.max_videos, args.max_comments)


if __name__ == "__main__":
    main()

