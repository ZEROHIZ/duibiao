"""
Get笔记 / biji.com 知识库 API 统一客户端（单文件可复用模块）

核心职责：
1. 封装 6 个知识库相关接口：
   - list_topics()        获取我的知识库列表
   - create_topic()       创建知识库
   - follow_account()     在知识库中订阅博主
   - list_follows()       获取知识库内已订阅博主列表（支持 iter_follows 自动翻页）
   - list_follow_posts()  获取指定博主作品列表（支持 iter_follow_posts 自动翻页）
   - get_post_detail()    获取单个作品详情（含逐字稿 post_media_text）
2. 内置防风控与自动续期机制：
   - 支持传入 refresh_token：当 token 即将过期、未传 token、服务端返回 401/403 或 HTTP 200 鉴权业务错误时，
     自动调用 /account/v2/web/user/auth/refresh 静默换取新 token 并无缝重试（含瞬时网络/429/5xx 重试）
   - 自动解析 JWT Payload 中的 device_id 并同步到 x-d 请求头，避免账号与设备指纹错配
   - 每次请求动态生成 13 位毫秒级 X-Request-ID；自动生成会话级 Xi-Csrf-Token
   - 保持完整浏览器请求头与 UA / sec-ch-ua 一致性，POST 使用紧凑 JSON 序列化
   - 读/写接口分级随机节流（写接口默认更慢），降低高频触发限流概率
   - 遇到 429 / 5xx / 网络波动自动指数退避重试；无 refresh_token 且鉴权失效时抛出 BijiAuthError
   - 支持单实例绑定独立 proxy，便于多账号隔离 IP 与会话
3. 零外部强依赖：优先使用 requests.Session（复用连接、支持完整代理），未安装 requests 时自动降级到标准库 urllib。

快速使用：
    from biji_client import BijiClient

    # 方式一：只传长期 refresh_token（推荐，自动获取并每30分钟静默续期）
    with BijiClient(refresh_token="<YOUR_REFRESH_TOKEN>", device_id="<YOUR_DEVICE_ID>") as client:
        topics = client.list_topics()

    # 方式二：仅传短期 token（30分钟内有效）
    with BijiClient(token="eyJhbGci...") as client:
        topics = client.list_topics()
"""

from __future__ import annotations

import base64
import json
import random
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    import requests as _requests
except ImportError:
    _requests = None


BASE_URL = "https://knowledge-api.trytalks.com"
AUTH_REFRESH_URL = "https://notes-api.biji.com/account/v2/web/user/auth/refresh"

# 保持 UA 与 sec-ch-ua 主版本号严格一致，避免浏览器指纹矛盾
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)
DEFAULT_SEC_CH_UA = '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"'
DEFAULT_CHROME_VERSION = "134.0.0.0"


class BijiAPIError(Exception):
    """接口业务错误或 HTTP 异常。"""

    def __init__(self, message: str, status_code: Optional[int] = None, code: Any = None, raw: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.raw = raw


class BijiAuthError(BijiAPIError):
    """Token 过期或鉴权失败（401 / 403）。"""


class BijiRateLimitError(BijiAPIError):
    """触发频率限制（429），重试后仍失败。"""


def decode_jwt_payload(token: str) -> Dict[str, Any]:
    """解析 JWT 的 payload（不校验签名），用于提取 uid / device_id / exp。"""
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    parts = raw.split(".")
    if len(parts) < 2:
        raise ValueError("无效的 JWT Token 格式")
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))


class BijiClient:
    """Get笔记 / biji.com 知识库客户端（单账号单实例）。"""

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        refresh_token: Optional[str] = None,
        csrf_token: Optional[str] = None,
        device_id: Optional[str] = None,
        proxy: Optional[str] = None,
        timeout: float = 15.0,
        read_interval: Tuple[float, float] = (0.8, 1.8),
        write_interval: Tuple[float, float] = (2.0, 4.0),
        max_retries: int = 3,
        check_token_exp: bool = True,
        on_token_refreshed: Optional[Callable[[Dict[str, Any]], None]] = None,
        user_agent: str = DEFAULT_UA,
        sec_ch_ua: str = DEFAULT_SEC_CH_UA,
        browser_version: str = DEFAULT_CHROME_VERSION,
        app_id: str = "3",
        app_version: str = "1.2.2",
    ) -> None:
        """
        参数说明：
            token:               Authorization Token（带不带 'Bearer ' 前缀均可）；若传了 refresh_token 则可省略
            refresh_token:       长期刷新凭证（localStorage['refresh_token']），传入后自动续期
            csrf_token:          可选，抓包里的 Xi-Csrf-Token；不传则自动生成 24 位会话随机串
            device_id:           可选，抓包里的 x-d；不传则自动从 JWT payload 提取
            proxy:               可选代理地址，如 'http://127.0.0.1:7890' 或 'socks5h://user:pass@host:port'
            timeout:             单次请求超时时间（秒）
            read_interval:       读接口每次请求的随机间隔范围 (min_sec, max_sec)，传 (0, 0) 关闭限速
            write_interval:      写接口（创建知识库/订阅博主）的随机间隔范围，默认更慢以防风控
            max_retries:         遇到 429 / 5xx / 网络波动时的最大重试次数
            check_token_exp:     请求前是否本地检查 JWT exp
            on_token_refreshed:  可选回调，每次自动续期成功后触发，参数为服务端返回的 token 字典
        """
        if not token and not refresh_token:
            raise ValueError("token 和 refresh_token 至少需要提供一个")

        self.timeout = timeout
        self.read_interval = read_interval
        self.write_interval = write_interval
        self.max_retries = max_retries
        self.check_token_exp = check_token_exp
        self.on_token_refreshed = on_token_refreshed
        self.proxy = proxy
        self.user_agent = user_agent
        self.browser_version = browser_version
        self._last_request_ts: float = 0.0

        self._base_headers: Dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Content-Type": "application/json",
            "Origin": "https://www.biji.com",
            "Pragma": "no-cache",
            "Referer": "https://www.biji.com/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
            "User-Agent": user_agent,
            "X-Appid": str(app_id),
            "X-Av": app_version,
            "Xi-App-Client-Source": "getnote",
            "Xi-Client-Source": "web",
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-gpc": "1",
        }

        self._session = _requests.Session() if _requests is not None else None
        if self._session is not None and proxy:
            self._session.proxies = {"http": proxy, "https": proxy}

        self._jwt_payload: Dict[str, Any] = {}
        self.csrf_token: str = csrf_token or secrets.token_urlsafe(18)
        self.device_id: str = device_id or ""
        self.refresh_token: Optional[str] = refresh_token
        self.token_expire_at: int = 0
        self.refresh_token_expire_at: int = 0
        self._authorization: str = ""
        if token:
            self.update_token(token, csrf_token=self.csrf_token, device_id=device_id)

    def __enter__(self) -> "BijiClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._session is not None:
            self._session.close()

    # -------------------- Token & 账号信息 --------------------

    def update_token(
        self,
        token: str,
        *,
        refresh_token: Optional[str] = None,
        csrf_token: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> None:
        """热更新 Token（Token 有效期约 30 分钟，刷新后可复用同一个客户端实例）。"""
        raw = token.strip()
        if not raw.lower().startswith("bearer "):
            raw = f"Bearer {raw}"
        self._authorization = raw
        self._jwt_payload = decode_jwt_payload(raw)
        self.token_expire_at = int(self._jwt_payload.get("exp") or 0)
        self.device_id = device_id or str(self._jwt_payload.get("device_id", "")) or self.device_id
        if refresh_token is not None:
            self.refresh_token = refresh_token
        if csrf_token is not None:
            self.csrf_token = csrf_token

    def refresh_access_token(self) -> Dict[str, Any]:
        """使用 refresh_token 静默换取新的短期 Authorization Token。"""
        if not self.refresh_token:
            raise BijiAuthError("未配置 refresh_token，无法自动续期", status_code=401)

        headers = dict(self._base_headers)
        headers["Sec-Fetch-Site"] = "same-site"
        headers["Xi-Csrf-Token"] = self.csrf_token
        headers.pop("X-Appid", None)
        headers.pop("X-Av", None)
        if self.device_id:
            headers["x-d"] = self.device_id

        body = {
            "refresh_token": self.refresh_token,
            "device_metadata": {
                "os_version": "10",
                "browser": "Chrome",
                "browser_version": self.browser_version,
                "user_agent": self.user_agent,
            },
        }

        refresh_retries = min(2, max(0, int(self.max_retries)))
        status = 0
        text = ""
        last_err: Optional[Exception] = None
        for attempt in range(refresh_retries + 1):
            headers["X-Request-ID"] = str(int(time.time() * 1000))
            try:
                status, text = self._send_once("POST", AUTH_REFRESH_URL, headers, json_body=body)
            except Exception as e:
                last_err = e
                if attempt < refresh_retries:
                    time.sleep((2 ** attempt) + random.uniform(0.3, 1.0))
                    continue
                raise BijiAuthError(f"刷新 Token 网络失败: {e}", status_code=None, raw=str(e)) from e

            if status == 429 or status >= 500:
                if attempt < refresh_retries:
                    time.sleep((2 ** (attempt + 1)) + random.uniform(0.5, 1.5))
                    continue
                raise BijiAuthError(f"刷新 Token 限流/服务端异常 ({status}): {text[:200]}", status_code=status, raw=text)
            break

        if status != 200:
            raise BijiAuthError(f"刷新 Token 失败 ({status}): {text[:200]}", status_code=status, raw=text)

        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise BijiAuthError(f"刷新接口返回非 JSON: {text[:200]}", status_code=status, raw=text) from e

        h = data.get("h") if isinstance(data, dict) else None
        if isinstance(h, dict) and h.get("c", 0) != 0:
            raise BijiAuthError(
                f"刷新 Token 被拒 [{h.get('c')}]: {h.get('e')}",
                status_code=status,
                code=h.get("c"),
                raw=data,
            )

        token_info = (data.get("c") or {}).get("token") or {}
        new_token = token_info.get("token")
        if not new_token:
            raise BijiAuthError(f"刷新响应中缺少 token 字段: {text[:200]}", status_code=status, raw=data)

        new_refresh = token_info.get("refresh_token") or self.refresh_token
        self.refresh_token_expire_at = int(token_info.get("refresh_token_expire_at") or 0)
        self.update_token(new_token, refresh_token=new_refresh)
        if token_info.get("token_expire_at"):
            self.token_expire_at = int(token_info.get("token_expire_at") or self.token_expire_at or 0)

        if self.on_token_refreshed is not None:
            self.on_token_refreshed(token_info)

        return token_info

    @property
    def uid(self) -> Optional[int]:
        return self._jwt_payload.get("uid")

    @property
    def token_expires_at(self) -> int:
        return int(self._jwt_payload.get("exp") or self.token_expire_at or 0)

    @property
    def token_remaining_seconds(self) -> float:
        return self.token_expires_at - time.time()

    def is_token_expired(self, leeway: int = 30) -> bool:
        """Token 是否已过期（默认提前 30 秒判定过期）。"""
        if not self.token_expires_at:
            return False
        return time.time() >= (self.token_expires_at - leeway)

    # -------------------- 底层请求与防风控调度 --------------------

    def _build_headers(self) -> Dict[str, str]:
        headers = dict(self._base_headers)
        if self._authorization:
            headers["Authorization"] = self._authorization
        headers["X-Request-ID"] = str(int(time.time() * 1000))
        headers["Xi-Csrf-Token"] = self.csrf_token
        if self.device_id:
            headers["x-d"] = self.device_id
        return headers

    def _throttle(self, is_write: bool) -> None:
        min_s, max_s = self.write_interval if is_write else self.read_interval
        if max_s <= 0:
            return
        target_gap = random.uniform(max(0.0, min_s), max_s)
        elapsed = time.monotonic() - self._last_request_ts
        if self._last_request_ts > 0 and elapsed < target_gap:
            time.sleep(target_gap - elapsed)

    def _send_once(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, str]:
        body_bytes = (
            json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if json_body is not None
            else None
        )

        if self._session is not None:
            resp = self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                data=body_bytes,
                timeout=self.timeout,
            )
            return resp.status_code, resp.text

        # 无 requests 时的标准库兜底
        full_url = url
        if params:
            full_url = f"{url}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(full_url, data=body_bytes, headers=headers, method=method)
        handlers = []
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        is_write: bool = False,
        return_raw: bool = False,
    ) -> Any:
        """统一请求入口：自动续期 -> 节流 -> 发送 -> 退避重试 -> 解析业务响应。"""
        if not self._authorization or (self.check_token_exp and self.is_token_expired(leeway=60)):
            if self.refresh_token:
                self.refresh_access_token()
            else:
                raise BijiAuthError(
                    f"Token 已过期或即将过期（剩余 {self.token_remaining_seconds:.0f}s），请调用 update_token() 更新或传入 refresh_token",
                    status_code=401,
                )

        url = f"{BASE_URL}{path}"
        last_err: Optional[Exception] = None
        refreshed_on_auth_err = False

        for attempt in range(self.max_retries + 1):
            self._throttle(is_write=is_write)
            self._last_request_ts = time.monotonic()
            headers = self._build_headers()

            try:
                status, text = self._send_once(method, url, headers, params=params, json_body=json_body)
            except Exception as e:
                last_err = e
                if attempt < self.max_retries:
                    time.sleep((2 ** attempt) + random.uniform(0.3, 1.2))
                    continue
                raise BijiAPIError(f"网络请求失败: {e}") from e

            if status in (401, 403):
                if self.refresh_token and not refreshed_on_auth_err:
                    refreshed_on_auth_err = True
                    self.refresh_access_token()
                    continue
                raise BijiAuthError(f"鉴权失败 ({status}): {text[:200]}", status_code=status, raw=text)

            if status == 429 or status >= 500:
                if attempt < self.max_retries:
                    backoff = (2 ** (attempt + 1)) + random.uniform(0.5, 2.0)
                    time.sleep(backoff)
                    continue
                err_cls = BijiRateLimitError if status == 429 else BijiAPIError
                raise err_cls(f"请求失败 ({status}): {text[:200]}", status_code=status, raw=text)

            if status != 200:
                raise BijiAPIError(f"异常状态码 ({status}): {text[:200]}", status_code=status, raw=text)

            try:
                data = json.loads(text)
            except json.JSONDecodeError as e:
                raise BijiAPIError(f"响应非合法 JSON: {text[:200]}", status_code=status, raw=text) from e

            header_info = data.get("h") if isinstance(data, dict) else None
            if isinstance(header_info, dict) and header_info.get("c", 0) != 0:
                code = header_info.get("c")
                msg = header_info.get("e") or "业务接口返回错误"
                msg_lower = str(msg).lower()
                is_auth_biz_err = any(
                    kw in msg_lower
                    for kw in ("loginrequired", "login required", "unauth", "token expired", "invalid token", "未登录", "登录已过期")
                )
                if is_auth_biz_err:
                    if self.refresh_token and not refreshed_on_auth_err:
                        refreshed_on_auth_err = True
                        self.refresh_access_token()
                        continue
                    raise BijiAuthError(f"鉴权失效 [{code}]: {msg}", status_code=status, code=code, raw=data)
                raise BijiAPIError(f"业务错误 [{code}]: {msg}", status_code=status, code=code, raw=data)

            return data if return_raw else data.get("c")

        raise BijiAPIError(f"请求重试耗尽: {last_err}")

    # -------------------- 业务接口封装 --------------------

    def list_topics(self, sort: str = "update_time_desc", return_raw: bool = False) -> Any:
        """获取我的知识库列表。"""
        return self.request(
            "GET",
            "/v1/web/topic/mine/list",
            params={"sort": sort},
            is_write=False,
            return_raw=return_raw,
        )

    def create_topic(self, name: str, description: str = "", return_raw: bool = False) -> Any:
        """创建知识库。"""
        return self.request(
            "POST",
            "/v1/web/topic/create",
            json_body={"name": name, "description": description},
            is_write=True,
            return_raw=return_raw,
        )

    def follow_account(
        self,
        topic_id: int,
        link: str,
        *,
        platform: str = "DOUYIN",
        follow_type: str = "1",
        return_raw: bool = False,
    ) -> Any:
        """在指定知识库中订阅博主。"""
        return self.request(
            "POST",
            "/v1/web/follow/create",
            json_body={
                "topic_id": int(topic_id),
                "link": link,
                "type": str(follow_type),
                "platform": platform,
            },
            is_write=True,
            return_raw=return_raw,
        )

    def list_follows(
        self,
        *,
        topic_id: int = -1,
        topic_id_alias: str = "",
        follow_type: str = "1",
        page: int = 1,
        page_size: int = 50,
        return_raw: bool = False,
    ) -> Any:
        """获取知识库内已订阅的博主列表（单页）。"""
        return self.request(
            "GET",
            "/v1/web/follow/list",
            params={
                "topic_id": str(topic_id),
                "topic_id_alias": topic_id_alias,
                "type": str(follow_type),
                "page": str(page),
                "page_size": str(page_size),
            },
            is_write=False,
            return_raw=return_raw,
        )

    def iter_follows(
        self,
        *,
        topic_id: int = -1,
        topic_id_alias: str = "",
        follow_type: str = "1",
        page_size: int = 50,
        max_pages: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """自动安全翻页遍历知识库内的所有订阅博主。"""
        page = 1
        while True:
            data = self.list_follows(
                topic_id=topic_id,
                topic_id_alias=topic_id_alias,
                follow_type=follow_type,
                page=page,
                page_size=page_size,
            ) or {}
            items: List[Dict[str, Any]] = data.get("list") or []
            for item in items:
                yield item
            if not data.get("has_next") or not items:
                break
            if max_pages is not None and page >= max_pages:
                break
            page += 1

    def list_follow_posts(
        self,
        topic_id: int,
        follow_id: int,
        *,
        page: int = 1,
        page_size: int = 50,
        return_raw: bool = False,
    ) -> Any:
        """获取指定博主的作品列表（单页）。"""
        return self.request(
            "POST",
            "/v1/web/follow/account/posts",
            json_body={
                "topic_id": int(topic_id),
                "follow_id": int(follow_id),
                "page": int(page),
                "page_size": int(page_size),
            },
            is_write=False,
            return_raw=return_raw,
        )

    def iter_follow_posts(
        self,
        topic_id: int,
        follow_id: int,
        *,
        page_size: int = 50,
        max_pages: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """自动安全翻页遍历指定博主的所有作品。"""
        page = 1
        while True:
            data = self.list_follow_posts(
                topic_id=topic_id,
                follow_id=follow_id,
                page=page,
                page_size=page_size,
            ) or {}
            posts: List[Dict[str, Any]] = data.get("posts") or []
            for post in posts:
                yield post
            if not data.get("has_more") or not posts:
                break
            if max_pages is not None and page >= max_pages:
                break
            page += 1

    def get_post_detail(
        self,
        post_id: str | int,
        *,
        topic_id: int = -1,
        topic_id_alias: str = "",
        load_media_text: bool = True,
        return_raw: bool = False,
    ) -> Any:
        """获取单个作品详情（默认包含逐字稿 post_media_text）。"""
        return self.request(
            "POST",
            "/v1/web/topic/post/detail",
            json_body={
                "topic_id": int(topic_id),
                "topic_id_alias": topic_id_alias,
                "post_id": str(post_id),
                "load_media_text": bool(load_media_text),
            },
            is_write=False,
            return_raw=return_raw,
        )

