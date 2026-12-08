"""
X (Twitter) List Playwright 采集引擎与标准化解析器 (scripts/x_list_crawler.py)
核心职责：
1. 维护独立的 Playwright 持久化浏览器上下文 (data/browser_context/x_default/) 及跨进程文件排队锁 (XProfileLock)。
2. 复用系统全局代理 (proxy_url)，在 Docker + noVNC (DISPLAY=:99) 环境下支持一键唤起有头浏览器手动登录 X 并持久化会话。
3. 拦截 X 官方 Web GraphQL 响应 (ListLatestTweetsTimeline)，解析单条推文与长推串模块，加固处理转推解包、长文优先、UTC 时间 ISO 标准化与信号标签计算。
4. 支持随机抖动滚动与增量早停策略，输出标准化推文字典列表供后端入库 Upsert。
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
from urllib.parse import urlparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT_DIR, "data")
X_CONTEXT_DIR = os.path.join(DATA_DIR, "browser_context", "x_default")
X_AUTH_META_FILE = os.path.join(X_CONTEXT_DIR, "x_auth_meta.json")
X_LOCK_FILE = os.path.join(X_CONTEXT_DIR, "x_queue.lock")

DRY_GOODS_MIN_RATIO = 0.4
DRY_GOODS_MIN_BOOKMARKS = 100
DARK_HORSE_MAX_FOLLOWERS = 30000
DARK_HORSE_MIN_VIRAL_RATIO = 5.0


def extract_list_id(url_or_id: str) -> str:
    """从 X List URL 或纯数字字符串中提取 list_id。"""
    raw = (url_or_id or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw
    match = re.search(r"/lists/(\d+)", raw)
    if match:
        return match.group(1)
    return ""


def normalize_list_url(url_or_id: str) -> str:
    """标准化为 https://x.com/i/lists/{list_id}。"""
    list_id = extract_list_id(url_or_id)
    if not list_id:
        return ""
    return f"https://x.com/i/lists/{list_id}"


def parse_twitter_created_at(created_at: str) -> str:
    """将 Twitter RFC2822 UTC 时间字符串转为标准 ISO-8601 UTC 字符串，便于 SQLite 排序与近 N 天筛选。"""
    raw = (created_at or "").strip()
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def compute_signal_tag(
    bookmarks: int,
    bookmark_ratio: float,
    followers: int,
    viral_ratio: float,
) -> str:
    """按既定爆款阈值判定推文信号标签：both / dry_goods / dark_horse / normal。"""
    is_dry = bookmark_ratio >= DRY_GOODS_MIN_RATIO and bookmarks >= DRY_GOODS_MIN_BOOKMARKS
    is_dark = 0 < followers < DARK_HORSE_MAX_FOLLOWERS and viral_ratio >= DARK_HORSE_MIN_VIRAL_RATIO
    if is_dry and is_dark:
        return "both"
    if is_dry:
        return "dry_goods"
    if is_dark:
        return "dark_horse"
    return "normal"


def build_playwright_proxy(proxy_url: str) -> Optional[Dict[str, str]]:
    """将系统设置中的 proxy_url 转换为 Playwright proxy 配置字典。"""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    port_part = f":{parsed.port}" if parsed.port else ""
    server = f"{parsed.scheme}://{parsed.hostname}{port_part}"
    proxy_cfg: Dict[str, str] = {"server": server}
    if parsed.username:
        proxy_cfg["username"] = parsed.username
    if parsed.password:
        proxy_cfg["password"] = parsed.password
    return proxy_cfg


def _unwrap_tweet_node(node: Any) -> Optional[dict]:
    if not isinstance(node, dict):
        return None
    if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        node = node["tweet"]
    if node.get("__typename") != "Tweet":
        return None
    return node


def _collect_instruction_lists(obj: Any, out: List[list]):
    """递归提取任意 X GraphQL 响应体中的所有 instructions 列表（兼容 ListLatestTweetsTimeline / TweetDetail / 其他 Timeline 接口）。"""
    if isinstance(obj, dict):
        inst = obj.get("instructions")
        if isinstance(inst, list):
            out.append(inst)
        for k, v in obj.items():
            if k != "instructions" and isinstance(v, (dict, list)):
                _collect_instruction_lists(v, out)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _collect_instruction_lists(item, out)


def _extract_tweet_node(raw_node: Any) -> Optional[Dict[str, Any]]:
    """从单个 X Tweet JSON 节点提取标准化推文字典（同时兼容经典 GraphQL legacy 与新版 Relay counts/details/media_entities2 结构）。"""
    node = _unwrap_tweet_node(raw_node)
    if not node:
        if isinstance(raw_node, dict) and (
            (isinstance(raw_node.get("legacy"), dict) and "full_text" in raw_node["legacy"])
            or (isinstance(raw_node.get("details"), dict) and "full_text" in raw_node["details"])
        ):
            node = raw_node
        else:
            return None

    legacy = node.get("legacy") or {}
    details = node.get("details") or {}
    counts = node.get("counts") or {}
    is_retweet = False

    rt_result = (legacy.get("retweeted_status_result") or {}).get("result") or (node.get("retweeted_status_result") or {}).get("result")
    if rt_result:
        rt_node = _unwrap_tweet_node(rt_result)
        if rt_node:
            is_retweet = True
            node = rt_node
            legacy = node.get("legacy") or {}
            details = node.get("details") or {}
            counts = node.get("counts") or {}

    user = (node.get("core") or {}).get("user_results", {}).get("result") or {}
    user_core = user.get("core") or {}
    user_legacy = user.get("legacy") or {}
    user_verif = user.get("verification") or {}
    screen_name = user_core.get("screen_name") or user_legacy.get("screen_name") or ""
    author_name = user_core.get("name") or user_legacy.get("name") or ""
    tweet_id = str(node.get("rest_id") or legacy.get("id_str") or "").strip()
    if not tweet_id:
        return None

    note_text = (
        (node.get("note_tweet") or {})
        .get("note_tweet_results", {})
        .get("result", {})
        .get("text")
    )
    text = str(note_text or details.get("full_text") or legacy.get("full_text") or "").strip()
    if not text:
        return None
    if not is_retweet and text.startswith("RT @"):
        is_retweet = True

    def _safe_int(val: Any) -> int:
        try:
            return int(val or 0)
        except (ValueError, TypeError):
            return 0

    likes = _safe_int(counts.get("favorite_count") if "favorite_count" in counts else legacy.get("favorite_count"))
    bookmarks = _safe_int(counts.get("bookmark_count") if "bookmark_count" in counts else legacy.get("bookmark_count"))
    retweets = _safe_int(counts.get("retweet_count") if "retweet_count" in counts else legacy.get("retweet_count"))
    replies = _safe_int(counts.get("reply_count") if "reply_count" in counts else legacy.get("reply_count"))
    quotes = _safe_int(counts.get("quote_count") if "quote_count" in counts else legacy.get("quote_count"))
    views = _safe_int((node.get("views") or {}).get("count"))

    followers_raw = (user.get("relationship_counts") or {}).get("followers")
    if followers_raw is None:
        followers_raw = user_legacy.get("followers_count")
    followers = _safe_int(followers_raw)

    raw_media = node.get("media_entities2") or (legacy.get("extended_entities") or {}).get("media") or []
    media_list: List[Dict[str, Any]] = []
    for m in raw_media:
        if not isinstance(m, dict):
            continue
        m_type = m.get("type") or "photo"
        if m_type in ("video", "animated_gif"):
            mp4s = [
                v
                for v in (m.get("video_info") or {}).get("variants", []) or []
                if isinstance(v, dict) and v.get("content_type") == "video/mp4"
            ]
            best = max(mp4s, key=lambda x: _safe_int(x.get("bitrate")), default={})
            media_url = best.get("url") or m.get("media_url_https") or ""
            if media_url:
                media_list.append({"type": "video", "url": media_url})
        else:
            media_url = m.get("media_url_https") or ""
            if media_url:
                media_list.append({"type": m_type, "url": media_url})

    bookmark_ratio = round(bookmarks / likes, 3) if likes > 0 else 0.0
    viral_ratio = round(views / followers, 2) if followers > 0 else 0.0
    signal_tag = compute_signal_tag(bookmarks, bookmark_ratio, followers, viral_ratio)

    created_at_raw = str(legacy.get("created_at") or "").strip()
    published_at = parse_twitter_created_at(created_at_raw)
    if not published_at and details.get("created_at_ms"):
        try:
            ts_sec = float(details["created_at_ms"]) / 1000.0
            published_at = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if not created_at_raw:
                created_at_raw = published_at
        except Exception:
            pass

    is_blue = bool(user.get("is_blue_verified") or user_verif.get("is_blue_verified"))

    return {
        "tweet_id": tweet_id,
        "url": f"https://x.com/{screen_name}/status/{tweet_id}" if screen_name else f"https://x.com/i/status/{tweet_id}",
        "author": screen_name,
        "author_name": author_name,
        "followers": followers,
        "is_blue_verified": is_blue,
        "lang": str(legacy.get("lang") or details.get("lang") or "").strip(),
        "is_retweet": is_retweet,
        "created_at": created_at_raw,
        "published_at": published_at,
        "text": text,
        "views": views,
        "likes": likes,
        "bookmarks": bookmarks,
        "retweets": retweets,
        "replies": replies,
        "quotes": quotes,
        "bookmark_ratio": bookmark_ratio,
        "viral_ratio": viral_ratio,
        "signal_tag": signal_tag,
        "media": media_list,
    }


def _collect_tweet_nodes_recursive(obj: Any, out: List[Dict[str, Any]], seen_ids: Set[str]):
    """递归遍历任意 JSON 树提取推文节点（不依赖 instructions 路径，兼容新版 Relay/Next.js 任意响应结构）。"""
    if isinstance(obj, dict):
        if (
            obj.get("__typename") in ("Tweet", "TweetWithVisibilityResults")
            or (isinstance(obj.get("legacy"), dict) and "full_text" in obj["legacy"] and (obj.get("rest_id") or obj["legacy"].get("id_str")))
            or (isinstance(obj.get("details"), dict) and "full_text" in obj["details"] and obj.get("rest_id"))
        ):
            tw = _extract_tweet_node(obj)
            if tw and tw["tweet_id"] not in seen_ids:
                seen_ids.add(tw["tweet_id"])
                out.append(tw)
                return
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_tweet_nodes_recursive(v, out, seen_ids)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _collect_tweet_nodes_recursive(item, out, seen_ids)


def parse_ssr_html_tweets(html_text: str) -> List[Dict[str, Any]]:
    """
    从 X List 首屏 SSR HTML / Next.js RSC 流中提取内嵌推文 JSON。
    同时兼容带 instructions 的结构与新版 Relay 直接平铺 tweet 对象（含 \"__typename\":\"Tweet\"）的结构。
    """
    if not html_text or "full_text" not in html_text:
        return []
    results: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    decoder = json.JSONDecoder()

    candidates = [html_text]
    if '\\"full_text\\"' in html_text:
        unescaped = html_text.replace('\\"', '"').replace('\\\\n', '\\n').replace('\\\\/', '/')
        candidates.append(unescaped)

    for text in candidates:
        last_end = 0
        for m in re.finditer(r'"instructions"\s*:\s*\[', text):
            pos = m.start()
            if pos < last_end:
                continue
            brace_start = text.rfind("{", max(0, pos - 600), pos)
            if brace_start != -1:
                try:
                    obj, end_idx = decoder.raw_decode(text, brace_start)
                    for tw in parse_list_response(obj):
                        if tw["tweet_id"] not in seen_ids:
                            seen_ids.add(tw["tweet_id"])
                            results.append(tw)
                    last_end = end_idx
                except Exception:
                    pass

        if not results:
            last_end = 0
            for m in re.finditer(r'"__typename"\s*:\s*"Tweet(?:WithVisibilityResults)?"', text):
                pos = m.start()
                if pos < last_end:
                    continue
                brace_start = text.rfind("{", max(0, pos - 80), pos)
                if brace_start != -1:
                    try:
                        obj, end_idx = decoder.raw_decode(text, brace_start)
                        tw = _extract_tweet_node(obj)
                        if tw and tw["tweet_id"] not in seen_ids:
                            seen_ids.add(tw["tweet_id"])
                            results.append(tw)
                            last_end = end_idx
                    except Exception:
                        pass
        if results:
            break
    return results


def parse_list_response(resp_json: dict) -> List[Dict[str, Any]]:
    """从单次 X GraphQL 响应中提取标准化推文列表（兼容 ListLatestTweetsTimeline / TweetDetail / 新版 Relay 任意结构）。"""
    results: List[Dict[str, Any]] = []
    if not isinstance(resp_json, dict):
        return results

    seen_ids: Set[str] = set()
    instruction_lists: List[list] = []
    _collect_instruction_lists(resp_json.get("data") or resp_json, instruction_lists)
    instructions = [inst for group in instruction_lists for inst in group if isinstance(inst, dict)]

    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        for entry in inst.get("entries", []) or []:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content") or {}
            etype = content.get("entryType")
            if etype == "TimelineTimelineItem":
                tw = _extract_tweet_node(
                    (content.get("itemContent") or {}).get("tweet_results", {}).get("result")
                )
                if tw and tw["tweet_id"] not in seen_ids:
                    seen_ids.add(tw["tweet_id"])
                    results.append(tw)
            elif etype == "TimelineTimelineModule":
                for sub in content.get("items", []) or []:
                    if not isinstance(sub, dict):
                        continue
                    tw = _extract_tweet_node(
                        ((sub.get("item") or {}).get("itemContent") or {})
                        .get("tweet_results", {})
                        .get("result")
                    )
                    if tw and tw["tweet_id"] not in seen_ids:
                        seen_ids.add(tw["tweet_id"])
                        results.append(tw)

    if not results:
        _collect_tweet_nodes_recursive(resp_json.get("data") or resp_json, results, seen_ids)

    return results


def extract_tweets_from_dom(page) -> List[Dict[str, Any]]:
    """最终兜底：从已渲染的页面 DOM (<article data-testid="tweet">) 提取推文，确保只要浏览器看得到推文就绝不返回 0 条。"""
    js = r"""
    () => {
      const articles = Array.from(document.querySelectorAll('article[data-testid="tweet"]'));
      const parseCount = (str) => {
        if (!str) return 0;
        const m = String(str).replace(/,/g, '').match(/([\d.]+)\s*([KMB万亿]?)/i);
        if (!m) return 0;
        let v = parseFloat(m[1]);
        const u = (m[2] || '').toUpperCase();
        if (u === 'K') v *= 1000;
        else if (u === 'M') v *= 1000000;
        else if (u === 'B') v *= 1000000000;
        else if (u === '万') v *= 10000;
        else if (u === '亿') v *= 100000000;
        return Math.round(v);
      };
      const out = [];
      for (const art of articles) {
        const timeEl = art.querySelector('time');
        const linkEl = timeEl ? timeEl.closest('a') : art.querySelector('a[href*="/status/"]');
        const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
        const idMatch = href.match(/\/([^/]+)\/status\/(\d+)/);
        if (!idMatch) continue;
        const author = idMatch[1];
        const tweet_id = idMatch[2];
        const textEl = art.querySelector('[data-testid="tweetText"]');
        const text = textEl ? textEl.innerText.trim() : '';
        if (!text) continue;
        const nameEl = art.querySelector('[data-testid="User-Name"] span');
        const author_name = nameEl ? nameEl.innerText.trim() : author;
        const published_at = timeEl ? (timeEl.getAttribute('datetime') || '') : '';
        const socialCtx = art.querySelector('[data-testid="socialContext"]');
        const is_retweet = !!(socialCtx && /repost|转帖|转推|retweet/i.test(socialCtx.innerText || ''));
        const getMetric = (testid) => {
          const el = art.querySelector(`[data-testid="${testid}"]`);
          return el ? parseCount(el.getAttribute('aria-label') || el.innerText) : 0;
        };
        const replies = getMetric('reply');
        const retweets = getMetric('retweet');
        const likes = getMetric('like');
        const bookmarks = getMetric('bookmark');
        const analyticsLink = art.querySelector('a[href*="/analytics"]');
        const views = analyticsLink ? parseCount(analyticsLink.getAttribute('aria-label') || analyticsLink.innerText) : 0;
        const imgs = Array.from(art.querySelectorAll('[data-testid="tweetPhoto"] img')).map(img => ({
          type: 'photo',
          url: img.getAttribute('src') || ''
        })).filter(m => m.url);
        out.push({
          tweet_id,
          url: `https://x.com/${author}/status/${tweet_id}`,
          author,
          author_name,
          published_at,
          is_retweet,
          text,
          views,
          likes,
          bookmarks,
          retweets,
          replies,
          media: imgs
        });
      }
      return out;
    }
    """
    try:
        raw_items = page.evaluate(js) or []
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for it in raw_items:
        likes = int(it.get("likes") or 0)
        bookmarks = int(it.get("bookmarks") or 0)
        views = int(it.get("views") or 0)
        bookmark_ratio = round(bookmarks / likes, 3) if likes > 0 else 0.0
        signal_tag = compute_signal_tag(bookmarks, bookmark_ratio, 0, 0.0)
        text = it.get("text") or ""
        if re.search(r"[\u3040-\u30ff]", text):
            lang = "ja"
        elif re.search(r"[\u4e00-\u9fff]", text):
            lang = "zh"
        else:
            lang = "en"
        out.append({
            "tweet_id": str(it["tweet_id"]),
            "url": it.get("url") or "",
            "author": it.get("author") or "",
            "author_name": it.get("author_name") or "",
            "followers": 0,
            "is_blue_verified": False,
            "lang": lang,
            "is_retweet": bool(it.get("is_retweet")),
            "created_at": it.get("published_at") or "",
            "published_at": it.get("published_at") or "",
            "text": text,
            "views": views,
            "likes": likes,
            "bookmarks": bookmarks,
            "retweets": int(it.get("retweets") or 0),
            "replies": int(it.get("replies") or 0),
            "quotes": 0,
            "bookmark_ratio": bookmark_ratio,
            "viral_ratio": 0.0,
            "signal_tag": signal_tag,
            "media": it.get("media") or [],
        })
    return out


class XProfileLock:
    """跨进程/多线程独占文件锁，防止定时同步与手动登录并发访问同一 Chromium Profile。"""

    def __init__(self, timeout_seconds: int = 180, log_func: Optional[Callable[[str], None]] = None):
        self.timeout_seconds = timeout_seconds
        self.log_func = log_func
        self._lock_file = None

    def _log(self, msg: str):
        if self.log_func:
            try:
                self.log_func(msg)
            except Exception:
                pass

    def __enter__(self):
        os.makedirs(X_CONTEXT_DIR, exist_ok=True)
        start = time.time()
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._lock_file = open(X_LOCK_FILE, "a+b")
                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    self._lock_file = open(X_LOCK_FILE, "a+")
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (IOError, OSError):
                if self._lock_file:
                    try:
                        self._lock_file.close()
                    except Exception:
                        pass
                    self._lock_file = None
                if time.time() - start > self.timeout_seconds:
                    raise TimeoutError("等待 X 浏览器沙箱独占锁超时（可能有登录窗口或其他采集任务正在占用）。")
                self._log("⏳ X 浏览器沙箱正在被占用，排队等待中...")
                time.sleep(2.0)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._lock_file:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._lock_file.seek(0)
                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
            except Exception:
                pass
            finally:
                self._lock_file = None


def _save_auth_meta(updates: Dict[str, Any]):
    os.makedirs(X_CONTEXT_DIR, exist_ok=True)
    meta = _load_auth_meta()
    meta.update(updates)
    try:
        with open(X_AUTH_META_FILE, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _load_auth_meta() -> Dict[str, Any]:
    if os.path.exists(X_AUTH_META_FILE):
        try:
            with open(X_AUTH_META_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def is_docker_env() -> bool:
    """判断当前是否运行在 Docker + noVNC 容器环境中。"""
    return os.path.exists("/.dockerenv") or os.environ.get("DISPLAY") == ":99"


def _has_x_auth_cookie(context) -> bool:
    """通过 Playwright 上下文真实检测是否存在 X 登录核心 Cookie (auth_token)。"""
    try:
        cookies = context.cookies(["https://x.com", "https://twitter.com"])
        return any(c.get("name") == "auth_token" and bool(c.get("value")) for c in cookies)
    except Exception:
        return False


def _has_profile_cookies() -> bool:
    candidates = [
        os.path.join(X_CONTEXT_DIR, "Default", "Cookies"),
        os.path.join(X_CONTEXT_DIR, "Default", "Network", "Cookies"),
        os.path.join(X_CONTEXT_DIR, "Cookies"),
    ]
    return any(os.path.exists(p) and os.path.getsize(p) > 0 for p in candidates)


class XLoginBrowserManager:
    """管理 Docker noVNC (DISPLAY=:99) 下的 X 手动登录有头浏览器会话。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_error = ""
        self._started_at = ""

    def is_running(self) -> bool:
        with self._lock:
            return self._running and self._thread is not None and self._thread.is_alive()

    def get_status(self) -> Dict[str, Any]:
        meta = _load_auth_meta()
        has_cookies = _has_profile_cookies()
        state = meta.get("auth_state") or "not_logged_in"
        if not has_cookies and state == "logged_in":
            state = "not_logged_in"
        return {
            "auth_state": state,
            "has_profile": has_cookies,
            "is_docker": is_docker_env(),
            "login_browser_open": self.is_running(),
            "last_verified_at": meta.get("last_verified_at", ""),
            "last_login_opened_at": self._started_at or meta.get("last_login_opened_at", ""),
            "last_error": self._last_error or meta.get("last_error", ""),
            "context_dir": X_CONTEXT_DIR,
        }

    def open_browser(self, proxy_url: str = "", target_url: str = "https://x.com/login") -> Dict[str, Any]:
        in_docker = is_docker_env()
        place_hint = "远程桌面" if in_docker else "本机桌面"
        with self._lock:
            if self._running and self._thread and self._thread.is_alive():
                return {"ok": True, "already_open": True, "message": f"X 登录浏览器已在{place_hint}打开，请前往完成登录。"}
            self._stop_event.clear()
            self._last_error = ""
            self._running = True
            self._started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._thread = threading.Thread(
                target=self._run_browser_loop,
                args=(proxy_url, target_url),
                daemon=True,
                name="x-login-browser",
            )
            self._thread.start()
        _save_auth_meta({"last_login_opened_at": self._started_at, "last_error": ""})
        return {"ok": True, "already_open": False, "message": f"已在{place_hint}启动 X 登录浏览器，登录完成后请点击“关闭并保存登录态”。"}

    def close_browser(self) -> Dict[str, Any]:
        self._stop_event.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=8.0)
        with self._lock:
            self._running = False
        meta = _load_auth_meta()
        if meta.get("auth_state") == "logged_in":
            return {"ok": True, "message": "已关闭 X 登录浏览器，检测到 X 登录态已保存。"}
        return {"ok": True, "message": "已关闭 X 登录浏览器（未检测到 X 登录 Cookie auth_token，请确认已成功登录 X）。"}

    def _run_browser_loop(self, proxy_url: str, target_url: str):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._last_error = "缺少 playwright 依赖，请先安装 playwright。"
            with self._lock:
                self._running = False
            return

        os.makedirs(X_CONTEXT_DIR, exist_ok=True)
        proxy_cfg = build_playwright_proxy(proxy_url)

        try:
            with XProfileLock(timeout_seconds=15):
                with sync_playwright() as p:
                    launch_kwargs: Dict[str, Any] = {
                        "user_data_dir": X_CONTEXT_DIR,
                        "headless": False,
                        "viewport": {"width": 1280, "height": 860},
                        "args": [
                            "--no-sandbox",
                            "--disable-dev-shm-usage",
                            "--disable-blink-features=AutomationControlled",
                        ],
                    }
                    if proxy_cfg:
                        launch_kwargs["proxy"] = proxy_cfg

                    context = p.chromium.launch_persistent_context(**launch_kwargs)
                    try:
                        page = context.pages[0] if context.pages else context.new_page()
                        page.goto(target_url, wait_until="domcontentloaded", timeout=45000)

                        # 等待用户主动关闭或通过 API 发出关闭信号（最多挂起 15 分钟自动回收）
                        deadline = time.time() + 900
                        while not self._stop_event.is_set() and time.time() < deadline:
                            if not context.pages:
                                break
                            if _has_x_auth_cookie(context):
                                _save_auth_meta({
                                    "auth_state": "logged_in",
                                    "last_verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "last_error": "",
                                })
                            time.sleep(1.5)
                        # 关闭前做最后一次真实 Cookie 校验
                        if _has_x_auth_cookie(context):
                            _save_auth_meta({
                                "auth_state": "logged_in",
                                "last_verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "last_error": "",
                            })
                        else:
                            _save_auth_meta({"auth_state": "not_logged_in"})
                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass
        except Exception as exc:
            self._last_error = str(exc)
            _save_auth_meta({"last_error": str(exc)})
        finally:
            with self._lock:
                self._running = False


x_login_manager = XLoginBrowserManager()


DEFAULT_API_KEYWORDS = ["ListLatestTweetsTimeline", "TweetDetail"]


def crawl_x_list(
    list_url_or_id: str,
    proxy_url: str = "",
    max_scrolls: int = 6,
    scroll_count_min: Optional[int] = None,
    scroll_count_max: Optional[int] = None,
    scroll_px_min: int = 1500,
    scroll_px_max: int = 2400,
    existing_ids: Optional[Iterable[str]] = None,
    stop_after_existing: int = 15,
    headless: bool = True,
    api_keywords: Optional[Iterable[str]] = None,
    log_func: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    通过 Playwright 持久化上下文采集单个 X List 的最新推文。
    返回结构：
    {
      "ok": bool,
      "status": "ok" | "auth_required" | "error",
      "list_id": str,
      "tweets": list[dict],
      "scrolls_done": int,
      "responses_captured": int,
      "error": str
    }
    """
    list_id = extract_list_id(list_url_or_id)
    target_url = normalize_list_url(list_url_or_id)
    if not list_id or not target_url:
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": [],
            "scrolls_done": 0,
            "responses_captured": 0,
            "error": f"无效的 X List 地址或 ID: {list_url_or_id}",
        }

    if x_login_manager.is_running():
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": [],
            "scrolls_done": 0,
            "responses_captured": 0,
            "error": "当前正打开 X 登录浏览器，请先完成登录并点击“关闭并保存登录态”后再同步。",
        }

    def _log(msg: str):
        if log_func:
            try:
                log_func(msg)
            except Exception:
                pass

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": [],
            "scrolls_done": 0,
            "responses_captured": 0,
            "error": "缺少 playwright 依赖，请先安装 playwright。",
        }

    known_ids: Set[str] = set(str(x) for x in (existing_ids or []))
    target_keywords = [str(k).strip() for k in (api_keywords or DEFAULT_API_KEYWORDS) if str(k).strip()]
    if not target_keywords:
        target_keywords = list(DEFAULT_API_KEYWORDS)
    seen_graphql_ops: List[str] = []
    deduped: Dict[str, Dict[str, Any]] = {}
    responses_captured = 0
    consecutive_existing = 0
    scrolls_done = 0
    proxy_cfg = build_playwright_proxy(proxy_url)

    try:
        with XProfileLock(timeout_seconds=180, log_func=_log):
            os.makedirs(X_CONTEXT_DIR, exist_ok=True)
            with sync_playwright() as p:
                launch_kwargs: Dict[str, Any] = {
                    "user_data_dir": X_CONTEXT_DIR,
                    "headless": headless,
                    "viewport": {"width": 1280, "height": 900},
                    "args": [
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-blink-features=AutomationControlled",
                    ],
                }
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg

                # 计算本次计划下拉次数与幅度范围
                c_min = max(1, min(50, int(scroll_count_min if scroll_count_min is not None else (max_scrolls or 6))))
                c_max = max(c_min, min(50, int(scroll_count_max if scroll_count_max is not None else c_min)))
                px_min = max(200, min(8000, int(scroll_px_min or 1500)))
                px_max = max(px_min, min(8000, int(scroll_px_max or 2400)))
                target_scrolls = random.randint(c_min, c_max)

                _log(
                    f"🚀 启动 X 持久化浏览器采集 List {list_id} "
                    f"(proxy={'已配置' if proxy_cfg else '直连'}, 计划下拉={target_scrolls}次[{c_min}-{c_max}], "
                    f"幅度={px_min}-{px_max}px, 监听接口={','.join(target_keywords)})"
                )
                context = p.chromium.launch_persistent_context(**launch_kwargs)
                try:
                    page = context.pages[0] if context.pages else context.new_page()

                    def _on_response(response):
                        nonlocal responses_captured, consecutive_existing
                        if response.request.method == "OPTIONS":
                            return
                        url = response.url or ""
                        is_graphql = "/graphql/" in url
                        if is_graphql:
                            op_match = re.search(r"/graphql/[^/]+/([^/?]+)", url)
                            if op_match:
                                op_name = op_match.group(1)
                                if op_name not in seen_graphql_ops:
                                    seen_graphql_ops.append(op_name)
                        # 通用自动嗅探：命中的自定义关键词 OR 任意 200 JSON GraphQL 响应都尝试解析（无关接口会返回 [] 自动跳过）
                        matched_kw = any(kw in url for kw in target_keywords)
                        if not matched_kw and not is_graphql:
                            return
                        if response.status != 200:
                            return
                        ctype = (response.headers.get("content-type") or "").lower()
                        if ctype and "json" not in ctype and "javascript" not in ctype:
                            return
                        try:
                            data = response.json()
                        except Exception:
                            return
                        parsed = parse_list_response(data)
                        if not parsed:
                            return
                        responses_captured += 1
                        for tw in parsed:
                            tid = tw["tweet_id"]
                            if tid in known_ids and tid not in deduped:
                                consecutive_existing += 1
                            elif tid not in known_ids:
                                consecutive_existing = 0
                            deduped[tid] = tw
                        op_tag = url.split("/graphql/")[-1].split("?")[0].split("/")[-1] if is_graphql else "matched"
                        _log(f"📦 拦截第 {responses_captured} 个有效包 [{op_tag}]，解析 {len(parsed)} 条，累计去重 {len(deduped)} 条")

                    page.on("response", _on_response)
                    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)

                    # 等待首屏渲染完成（最多 10s，一旦拦到接口响应即提前结束等待；首屏若走 SSR 直出则不提前报错，继续提取 SSR 并滚动翻页）
                    wait_deadline = time.time() + 10.0
                    while time.time() < wait_deadline and responses_captured == 0:
                        cur_url = (page.url or "").lower()
                        if "/i/flow/login" in cur_url or cur_url.endswith("/login"):
                            _save_auth_meta({"auth_state": "auth_required", "last_error": "X 登录态已失效"})
                            return {
                                "ok": False,
                                "status": "auth_required",
                                "list_id": list_id,
                                "tweets": [],
                                "scrolls_done": 0,
                                "responses_captured": 0,
                                "error": f"X 登录态已失效或未登录，请点击“{'在远程桌面登录 X' if is_docker_env() else '打开本机浏览器登录 X'}”重新登录。",
                            }
                        page.wait_for_timeout(500)

                    # 尝试从首屏 SSR HTML 中提取内嵌推文（适配 X 新版首屏 SSR 直出不发 ListLatestTweetsTimeline 的场景）
                    try:
                        ssr_tweets = parse_ssr_html_tweets(page.content())
                        if ssr_tweets:
                            for tw in ssr_tweets:
                                tid = tw["tweet_id"]
                                if tid in known_ids and tid not in deduped:
                                    consecutive_existing += 1
                                elif tid not in known_ids:
                                    consecutive_existing = 0
                                deduped[tid] = tw
                            _log(f"📄 从首屏 SSR HTML 解析出 {len(ssr_tweets)} 条推文，累计去重 {len(deduped)} 条")
                    except Exception:
                        pass

                    # 首屏 DOM 预抓取（防止虚拟滚动向下翻页后销毁首屏节点）
                    try:
                        init_dom = extract_tweets_from_dom(page)
                        init_dom_added = 0
                        for tw in init_dom:
                            tid = tw["tweet_id"]
                            if tid not in deduped:
                                deduped[tid] = tw
                                init_dom_added += 1
                        if init_dom_added > 0:
                            _log(f"🧩 首屏 DOM 兜底补充 {init_dom_added} 条可见推文，累计去重 {len(deduped)} 条")
                    except Exception:
                        pass

                    # 登录态预检：未登录时直接中断，避免无意义滚动
                    cur_url_pre = (page.url or "").strip()
                    if not _has_x_auth_cookie(context) or "/login" in cur_url_pre.lower() or "/i/flow/login" in cur_url_pre.lower():
                        err_text = "未检测到有效 X 登录态（auth_token 缺失或已跳转登录页），请先打开浏览器登录 X 后再同步。"
                        _save_auth_meta({"auth_state": "auth_required", "last_error": err_text})
                        return {
                            "ok": False,
                            "status": "auth_required",
                            "list_id": list_id,
                            "tweets": [],
                            "scrolls_done": 0,
                            "responses_captured": 0,
                            "error": err_text,
                        }

                    # 模拟人工滚动触发游标分页 + 增量早停（先将鼠标移至视口中央并结合 window.scrollBy，确保 Docker Xvfb 必定滚屏）
                    empty_scroll_streak = 0
                    safe_max_scrolls = target_scrolls
                    try:
                        page.mouse.move(640, 450)
                    except Exception:
                        pass

                    for step in range(safe_max_scrolls):
                        if stop_after_existing > 0 and consecutive_existing >= stop_after_existing:
                            _log(f"🛑 连续命中 {consecutive_existing} 条已入库推文，触发增量早停。")
                            break

                        prev_count = len(deduped)
                        scroll_px = random.randint(px_min, px_max)
                        try:
                            page.mouse.wheel(0, scroll_px)
                        except Exception:
                            pass
                        try:
                            page.evaluate(
                                f"""() => {{
                                    window.scrollBy(0, {scroll_px});
                                    if (document.scrollingElement) document.scrollingElement.scrollTop += {scroll_px};
                                    for (const el of document.querySelectorAll('main, [role="main"], div')) {{
                                        const st = getComputedStyle(el);
                                        if ((st.overflowY === 'auto' || st.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 200) {{
                                            el.scrollTop += {scroll_px};
                                        }}
                                    }}
                                }}"""
                            )
                        except Exception:
                            pass
                        scrolls_done += 1
                        _log(f"⬇️ 第 {scrolls_done}/{safe_max_scrolls} 次向下滚动 ({scroll_px}px)...")
                        page.wait_for_timeout(random.randint(2200, 3500))

                        # 每滚一屏顺带用 DOM 提取补全尚未被 JSON 拦截到的可见推文（确保新版 Next.js/Relay 也能完整抓取翻页内容）
                        dom_tweets = extract_tweets_from_dom(page)
                        dom_added = 0
                        for tw in dom_tweets:
                            tid = tw["tweet_id"]
                            if tid not in deduped:
                                deduped[tid] = tw
                                dom_added += 1
                                if tid in known_ids:
                                    consecutive_existing += 1
                                else:
                                    consecutive_existing = 0
                        if dom_added > 0:
                            _log(f"🧩 DOM 兜底补充 {dom_added} 条可见推文，累计去重 {len(deduped)} 条")

                        if len(deduped) == prev_count:
                            empty_scroll_streak += 1
                            if empty_scroll_streak >= 2:
                                _log("🛑 连续 2 次滚动无新增推文，结束分页。")
                                break
                        else:
                            empty_scroll_streak = 0

                    if responses_captured == 0 and len(deduped) == 0:
                        cur_url = (page.url or "").strip()
                        seen_hint = f"；页面实际出现过的 GraphQL 接口：{', '.join(seen_graphql_ops[:15])}" if seen_graphql_ops else ""
                        err_text = (
                            f"滚动 {scrolls_done} 次后仍未拦截到目标接口 ({', '.join(target_keywords)}) 且首屏未解析到推文"
                            f"（当前页面：{cur_url or '未知'}）{seen_hint}。可在右侧配置栏修改「拦截接口关键词」后重试。"
                        )
                        return {
                            "ok": False,
                            "status": "error",
                            "list_id": list_id,
                            "tweets": [],
                            "scrolls_done": scrolls_done,
                            "responses_captured": 0,
                            "error": err_text,
                        }

                    if responses_captured > 0 or len(deduped) > 0:
                        _save_auth_meta({
                            "auth_state": "logged_in",
                            "last_verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "last_error": "",
                        })

                    return {
                        "ok": True,
                        "status": "ok",
                        "list_id": list_id,
                        "tweets": list(deduped.values()),
                        "scrolls_done": scrolls_done,
                        "responses_captured": responses_captured,
                        "error": "",
                    }
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
    except Exception as exc:
        err_msg = str(exc)
        _log(f"❌ 采集 List {list_id} 异常: {err_msg}")
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": list(deduped.values()),
            "scrolls_done": scrolls_done,
            "responses_captured": responses_captured,
            "error": err_msg,
        }

