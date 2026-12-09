"""
X (Twitter) List 纯 HTTP 协议采集引擎与标准化解析器 (scripts/x_list_crawler.py)
核心职责：
1. 纯 HTTP 协议直调 X GraphQL 接口 (`ListLatestTweetsTimeline`)，仅需 `auth_token` + `ct0` Cookie，
   通过 `Bottom` 游标自动翻页并支持增量早停，彻底摆脱浏览器渲染、SSR 灰度与滚屏问题。
2. 保留轻量化 `XLoginBrowserManager`：可选在本地或 Docker noVNC 中打开浏览器登录 X，
   登录成功后自动提取 `auth_token` 与 `ct0` 持久化，之后采集不再启动浏览器。
3. 标准化解析单条推文与长推串模块，兼容经典 `legacy` 与新版 `counts/details/media_entities2` 双结构，
   自动计算 `bookmark_ratio`、`viral_ratio` 与 `signal_tag`。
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

import requests

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT_DIR, "data")
X_CONTEXT_DIR = os.path.join(DATA_DIR, "browser_context", "x_default")
X_AUTH_META_FILE = os.path.join(X_CONTEXT_DIR, "x_auth_meta.json")
X_LOCK_FILE = os.path.join(X_CONTEXT_DIR, "x_queue.lock")

DRY_GOODS_MIN_RATIO = 0.4
DRY_GOODS_MIN_BOOKMARKS = 100
DARK_HORSE_MAX_FOLLOWERS = 30000
DARK_HORSE_MIN_VIRAL_RATIO = 5.0

X_PUBLIC_BEARER = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
DEFAULT_LIST_QUERY_ID = "UMc_lPEeKz_WiKSY8ZT7yw"
DEFAULT_LIST_FEATURES = json.dumps(
    {
        "rweb_video_screen_enabled": False,
        "rweb_cashtags_enabled": True,
        "profile_label_improvements_pcf_label_in_post_enabled": True,
        "responsive_web_profile_redirect_enabled": True,
        "rweb_tipjar_consumption_enabled": False,
        "verified_phone_label_enabled": False,
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "responsive_web_graphql_timeline_navigation_enabled": True,
        "premium_content_api_read_enabled": False,
        "communities_web_enable_tweet_community_results_fetch": True,
        "c9s_tweet_anatomy_moderator_badge_enabled": True,
        "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
        "responsive_web_grok_analyze_post_followups_enabled": True,
        "rweb_cashtags_composer_attachment_enabled": True,
        "responsive_web_jetfuel_frame": True,
        "rweb_sports_post_context_enabled": True,
        "x_elections_post_context_enabled": True,
        "responsive_web_grok_share_attachment_enabled": True,
        "responsive_web_grok_annotations_enabled": True,
        "articles_preview_enabled": True,
        "responsive_web_edit_tweet_api_enabled": True,
        "rweb_conversational_replies_downvote_enabled": False,
        "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
        "view_counts_everywhere_api_enabled": True,
        "longform_notetweets_consumption_enabled": True,
        "responsive_web_twitter_article_tweet_consumption_enabled": True,
        "content_disclosure_indicator_enabled": True,
        "content_disclosure_ai_generated_indicator_enabled": True,
        "responsive_web_grok_show_grok_translated_post": True,
        "responsive_web_grok_analysis_button_from_backend": True,
        "post_ctas_fetch_enabled": False,
        "freedom_of_speech_not_reach_fetch_enabled": True,
        "standardized_nudges_misinfo": True,
        "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
        "longform_notetweets_rich_text_read_enabled": True,
        "longform_notetweets_inline_media_enabled": False,
        "responsive_web_nested_quote_preview_enabled": True,
        "responsive_web_grok_image_annotation_enabled": True,
        "responsive_web_grok_imagine_annotation_enabled": True,
        "responsive_web_made_on_x_label_enabled": False,
        "responsive_web_grok_community_note_auto_translation_is_enabled": True,
        "responsive_web_enhance_cards_enabled": False,
    },
    separators=(",", ":"),
)


def extract_list_id(url_or_id: str) -> str:
    """从 X List URL 或纯数字字符串中提取 list_id。"""
    raw = (url_or_id or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw
    match = re.search(r"/lists/(\d+)", raw)
    return match.group(1) if match else ""


def normalize_list_url(url_or_id: str) -> str:
    list_id = extract_list_id(url_or_id)
    return f"https://x.com/i/lists/{list_id}" if list_id else ""


def parse_twitter_created_at(created_at: str) -> str:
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
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    port_part = f":{parsed.port}" if parsed.port else ""
    cfg: Dict[str, str] = {"server": f"{parsed.scheme}://{parsed.hostname}{port_part}"}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def _build_requests_proxies(proxy_url: str) -> Optional[Dict[str, str]]:
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    return {"http": raw, "https": raw}


def _unwrap_tweet_node(node: Any) -> Optional[dict]:
    if not isinstance(node, dict):
        return None
    if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        node = node["tweet"]
    if node.get("__typename") != "Tweet":
        return None
    return node


def _extract_tweet_node(raw_node: Any) -> Optional[Dict[str, Any]]:
    """从单个 X Tweet JSON 节点提取标准化推文字典（兼容 legacy 与新版 counts/details/media_entities2）。"""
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

    rt_result = (legacy.get("retweeted_status_result") or {}).get("result") or (
        node.get("retweeted_status_result") or {}
    ).get("result")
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

    return {
        "tweet_id": tweet_id,
        "url": f"https://x.com/{screen_name}/status/{tweet_id}" if screen_name else f"https://x.com/i/status/{tweet_id}",
        "author": screen_name,
        "author_name": author_name,
        "followers": followers,
        "is_blue_verified": bool(user.get("is_blue_verified") or user_verif.get("is_blue_verified")),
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


def _collect_instruction_lists(obj: Any, out: List[list]):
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


def parse_list_response(resp_json: dict) -> List[Dict[str, Any]]:
    """从单次 ListLatestTweetsTimeline 响应中提取标准化推文列表。"""
    results: List[Dict[str, Any]] = []
    if not isinstance(resp_json, dict):
        return results

    seen_ids: Set[str] = set()
    instruction_lists: List[list] = []
    _collect_instruction_lists(resp_json.get("data") or resp_json, instruction_lists)
    instructions = [inst for group in instruction_lists for inst in group if isinstance(inst, dict)]

    for inst in instructions:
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
    return results


def extract_bottom_cursor(resp_json: dict) -> str:
    """从 ListLatestTweetsTimeline 响应中提取下一页的 Bottom 游标。"""
    if not isinstance(resp_json, dict):
        return ""
    instruction_lists: List[list] = []
    _collect_instruction_lists(resp_json.get("data") or resp_json, instruction_lists)
    for group in instruction_lists:
        for inst in group:
            if not isinstance(inst, dict):
                continue
            for entry in inst.get("entries", []) or []:
                if not isinstance(entry, dict):
                    continue
                content = entry.get("content") or {}
                if content.get("cursorType") == "Bottom" and content.get("value"):
                    return str(content["value"]).strip()
    return ""


# ---------------- 凭证持久化与可选浏览器提参 ----------------


def is_docker_env() -> bool:
    return os.path.exists("/.dockerenv") or os.environ.get("DISPLAY") == ":99"


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if len(s) <= 8:
        return "*" * len(s) if s else ""
    return f"{s[:4]}...{s[-4:]}"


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


def _save_auth_meta(updates: Dict[str, Any]):
    os.makedirs(X_CONTEXT_DIR, exist_ok=True)
    meta = _load_auth_meta()
    meta.update(updates)
    try:
        with open(X_AUTH_META_FILE, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_x_credentials() -> Dict[str, str]:
    meta = _load_auth_meta()
    return {
        "auth_token": str(meta.get("auth_token") or "").strip(),
        "ct0": str(meta.get("ct0") or "").strip(),
    }


def save_x_credentials(auth_token: str, ct0: str) -> Dict[str, Any]:
    at = (auth_token or "").strip()
    c0 = (ct0 or "").strip()
    if not at or not c0:
        raise ValueError("auth_token 与 ct0 均不能为空。")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _save_auth_meta({
        "auth_token": at,
        "ct0": c0,
        "auth_state": "logged_in",
        "last_verified_at": now_iso,
        "last_error": "",
    })
    return {
        "ok": True,
        "auth_token_masked": _mask_secret(at),
        "ct0_masked": _mask_secret(c0),
    }


def _extract_x_cookies_from_context(context) -> Dict[str, str]:
    try:
        cookies = context.cookies(["https://x.com", "https://twitter.com"])
        out = {"auth_token": "", "ct0": ""}
        for c in cookies:
            name = c.get("name")
            if name in out and c.get("value"):
                out[name] = str(c["value"]).strip()
        return out
    except Exception:
        return {"auth_token": "", "ct0": ""}


class XProfileLock:
    """登录浏览器独占锁（纯协议采集无需持锁）。"""

    def __init__(self, timeout_seconds: int = 30):
        self.timeout_seconds = timeout_seconds
        self._lock_file = None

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
                    raise TimeoutError("等待 X 登录浏览器锁超时。")
                time.sleep(1.5)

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


class XLoginBrowserManager:
    """可选：在本地桌面或 Docker noVNC 中打开浏览器登录 X，并自动提取 auth_token + ct0 供纯协议引擎使用。"""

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
        creds = load_x_credentials()
        has_creds = bool(creds["auth_token"] and creds["ct0"])
        state = "logged_in" if has_creds and meta.get("auth_state") != "auth_required" else (
            meta.get("auth_state") or "not_logged_in"
        )
        if not has_creds and state == "logged_in":
            state = "not_logged_in"
        return {
            "auth_state": state,
            "has_credentials": has_creds,
            "auth_token_masked": _mask_secret(creds["auth_token"]),
            "ct0_masked": _mask_secret(creds["ct0"]),
            "is_docker": is_docker_env(),
            "login_browser_open": self.is_running(),
            "last_verified_at": meta.get("last_verified_at", ""),
            "last_error": self._last_error or meta.get("last_error", ""),
        }

    def open_browser(self, proxy_url: str = "", target_url: str = "https://x.com/login") -> Dict[str, Any]:
        place_hint = "远程桌面" if is_docker_env() else "本机桌面"
        with self._lock:
            if self._running and self._thread and self._thread.is_alive():
                return {"ok": True, "already_open": True, "message": f"X 登录浏览器已在{place_hint}打开。"}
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
        return {
            "ok": True,
            "already_open": False,
            "message": f"已在{place_hint}启动 X 登录浏览器，登录后会自动提取 auth_token 与 ct0，点“关闭并保存”即可。",
        }

    def close_browser(self) -> Dict[str, Any]:
        self._stop_event.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=8.0)
        with self._lock:
            self._running = False
        creds = load_x_credentials()
        if creds["auth_token"] and creds["ct0"]:
            return {"ok": True, "message": "已关闭登录浏览器并自动提取保存 auth_token 与 ct0！"}
        return {"ok": True, "message": "已关闭浏览器（尚未检测到完整 auth_token/ct0，可直接手动粘贴凭证或重试登录）。"}

    def _run_browser_loop(self, proxy_url: str, target_url: str):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._last_error = "缺少 playwright 依赖，可直接手动粘贴 auth_token 与 ct0。"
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

                        deadline = time.time() + 900
                        while not self._stop_event.is_set() and time.time() < deadline:
                            if not context.pages:
                                break
                            creds = _extract_x_cookies_from_context(context)
                            if creds["auth_token"] and creds["ct0"]:
                                save_x_credentials(creds["auth_token"], creds["ct0"])
                            time.sleep(1.5)

                        creds = _extract_x_cookies_from_context(context)
                        if creds["auth_token"] and creds["ct0"]:
                            save_x_credentials(creds["auth_token"], creds["ct0"])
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


# ---------------- 纯 HTTP 协议采集引擎 ----------------


def crawl_x_list(
    list_url_or_id: str,
    proxy_url: str = "",
    page_count_min: int = 2,
    page_count_max: int = 4,
    query_id: str = DEFAULT_LIST_QUERY_ID,
    existing_ids: Optional[Iterable[str]] = None,
    stop_after_existing: int = 15,
    log_func: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    纯 HTTP 协议直调 X GraphQL (`ListLatestTweetsTimeline`) 采集单个 List。
    免开浏览器、免滚屏，使用 Bottom 游标翻页并支持增量早停。
    """
    list_id = extract_list_id(list_url_or_id)
    if not list_id:
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": [],
            "pages_done": 0,
            "responses_captured": 0,
            "error": f"无效的 X List 地址或 ID: {list_url_or_id}",
        }

    def _log(msg: str):
        if log_func:
            try:
                log_func(msg)
            except Exception:
                pass

    creds = load_x_credentials()
    auth_token = creds["auth_token"]
    ct0 = creds["ct0"]
    if not auth_token or not ct0:
        err_msg = "尚未配置 X 凭证（auth_token / ct0），请在右侧粘贴凭证或打开浏览器登录自动提取。"
        _save_auth_meta({"auth_state": "auth_required", "last_error": err_msg})
        return {
            "ok": False,
            "status": "auth_required",
            "list_id": list_id,
            "tweets": [],
            "pages_done": 0,
            "responses_captured": 0,
            "error": err_msg,
        }

    qid = (query_id or DEFAULT_LIST_QUERY_ID).strip() or DEFAULT_LIST_QUERY_ID
    endpoint = f"https://x.com/i/api/graphql/{qid}/ListLatestTweetsTimeline"
    proxies = _build_requests_proxies(proxy_url)

    p_min = max(1, min(30, int(page_count_min or 2)))
    p_max = max(p_min, min(30, int(page_count_max or p_min)))
    target_pages = random.randint(p_min, p_max)

    cookies = {"auth_token": auth_token, "ct0": ct0}
    headers = {
        "accept": "*/*",
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        "authorization": X_PUBLIC_BEARER,
        "content-type": "application/json",
        "referer": f"https://x.com/i/lists/{list_id}",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        ),
        "x-csrf-token": ct0,
        "x-twitter-active-user": "yes",
        "x-twitter-auth-type": "OAuth2Session",
    }

    known_ids: Set[str] = set(str(x) for x in (existing_ids or []))
    deduped: Dict[str, Dict[str, Any]] = {}
    consecutive_existing = 0
    pages_done = 0
    cursor = ""

    _log(
        f"⚡ 启动纯协议采集 List {list_id} "
        f"(engine={'curl_cffi/chrome' if cffi_requests else 'requests'}, "
        f"proxy={'已配置' if proxies else '直连'}, 计划翻页={target_pages}页[{p_min}-{p_max}], queryId={qid})"
    )

    def _http_get_with_retry(req_params: Dict[str, Any]):
        last_exc: Optional[Exception] = None
        use_cffi = cffi_requests is not None
        for attempt in range(1, 4):
            try:
                if use_cffi and cffi_requests is not None:
                    return cffi_requests.get(
                        endpoint,
                        params=req_params,
                        cookies=cookies,
                        headers=headers,
                        proxies=proxies,
                        impersonate="chrome",
                        timeout=25,
                    )
                req_headers = {**headers, "Connection": "close"}
                return requests.get(
                    endpoint,
                    params=req_params,
                    cookies=cookies,
                    headers=req_headers,
                    proxies=proxies,
                    timeout=25,
                )
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                # Windows 中文路径下 libcurl 无法读取 certifi cacert.pem (curl: 77)，立即回退到 requests
                if use_cffi and ("curl: (77)" in err_str or "CAfile" in err_str):
                    use_cffi = False
                    _log("⚠️ curl_cffi 遇到证书路径编码限制，自动回退至 requests 重试...")
                    continue
                if attempt < 3:
                    wait_s = attempt * 1.5
                    _log(f"⚠️ 第 {attempt} 次请求遇到网络/TLS 波动，{wait_s:.1f}s 后重试...")
                    time.sleep(wait_s)
        raise last_exc  # type: ignore[misc]

    try:
        for page_idx in range(1, target_pages + 1):
            variables: Dict[str, Any] = {"listId": list_id, "count": 20}
            if cursor:
                variables["cursor"] = cursor

            try:
                resp = _http_get_with_retry(
                    {
                        "variables": json.dumps(variables, separators=(",", ":")),
                        "features": DEFAULT_LIST_FEATURES,
                    }
                )
            except Exception as net_exc:
                if deduped:
                    _log(f"⚠️ 第 {page_idx} 页重试耗尽 ({net_exc})，已保留前 {pages_done} 页采集到的 {len(deduped)} 条推文。")
                    break
                raise

            if resp.status_code in (401, 403):
                err_msg = f"X 凭证失效或被拒绝 (HTTP {resp.status_code})，请重新提取或粘贴最新 auth_token / ct0。"
                _save_auth_meta({"auth_state": "auth_required", "last_error": err_msg})
                return {
                    "ok": False,
                    "status": "auth_required",
                    "list_id": list_id,
                    "tweets": list(deduped.values()),
                    "pages_done": pages_done,
                    "responses_captured": pages_done,
                    "error": err_msg,
                }

            if resp.status_code == 404:
                err_msg = f"接口返回 404，可能是 GraphQL queryId ({qid}) 已被 X 轮换，请在右侧配置栏更新 queryId。"
                return {
                    "ok": False,
                    "status": "error",
                    "list_id": list_id,
                    "tweets": list(deduped.values()),
                    "pages_done": pages_done,
                    "responses_captured": pages_done,
                    "error": err_msg,
                }

            if resp.status_code == 429:
                err_msg = "触发 X 接口频率限制 (HTTP 429)，已保留已拉取数据，建议稍后再同步。"
                _log(f"⚠️ {err_msg}")
                if deduped:
                    break
                return {
                    "ok": False,
                    "status": "error",
                    "list_id": list_id,
                    "tweets": [],
                    "pages_done": pages_done,
                    "responses_captured": pages_done,
                    "error": err_msg,
                }

            if resp.status_code != 200:
                err_msg = f"X 接口返回异常 HTTP {resp.status_code}: {resp.text[:200]}"
                return {
                    "ok": False,
                    "status": "error",
                    "list_id": list_id,
                    "tweets": list(deduped.values()),
                    "pages_done": pages_done,
                    "responses_captured": pages_done,
                    "error": err_msg,
                }

            data = resp.json()
            parsed = parse_list_response(data)
            pages_done += 1
            prev_total = len(deduped)
            for tw in parsed:
                tid = tw["tweet_id"]
                if tid in known_ids and tid not in deduped:
                    consecutive_existing += 1
                elif tid not in known_ids:
                    consecutive_existing = 0
                deduped[tid] = tw

            added_this_page = len(deduped) - prev_total
            _log(f"📦 第 {page_idx}/{target_pages} 页：解析 {len(parsed)} 条，本页新增 {added_this_page} 条，累计去重 {len(deduped)} 条")

            if stop_after_existing > 0 and consecutive_existing >= stop_after_existing:
                _log(f"🛑 连续命中 {consecutive_existing} 条已入库推文，触发增量早停。")
                break

            next_cursor = extract_bottom_cursor(data)
            if not next_cursor or next_cursor == cursor or added_this_page == 0:
                _log("🛑 已到达列表末尾或无新增推文，结束翻页。")
                break
            cursor = next_cursor

            if page_idx < target_pages:
                time.sleep(random.uniform(1.2, 2.5))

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
            "pages_done": pages_done,
            "responses_captured": pages_done,
            "error": "",
        }
    except Exception as exc:
        err_msg = f"纯协议采集异常: {exc}"
        _log(f"❌ {err_msg}")
        return {
            "ok": False,
            "status": "error",
            "list_id": list_id,
            "tweets": list(deduped.values()),
            "pages_done": pages_done,
            "responses_captured": pages_done,
            "error": err_msg,
        }
