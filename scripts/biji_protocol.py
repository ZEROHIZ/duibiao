"""
Get 笔记 (biji.com) 纯 HTTP 协议同步与管理引擎 (`biji_protocol.py`)

核心职责：
1. 基于 `BijiClient` 接管 Get 笔记全链路业务操作，替代高开销的 Playwright 页面操作：
   - 验证账号协议凭证连通性 (`verify_account`)
   - 实时拉取知识库列表并自动补全 `bloggers.biji_topic_id` (`list_topics`)
   - 创建知识库 (`create_biji_topic`)
   - 在知识库订阅博主并轮询获取真实 `follow_id` 与 `biji_url` (`add_blogger_to_biji`)
   - 按账号分组执行目标驱动的博主寻路、全页作品拉取、AI 摘要直补（免详查）、逐字稿详情提取与主库回填 (`run_sync`)
2. 零 Playwright 强依赖的账号级文件排队锁 (`BijiAccountLock`)，与 `biji_browser.py` 共用锁文件并支持同线程可重入，防止 `refresh_token` 轮换并发踢掉会话。
3. 凭证管理与防泄露：支持从 `biji_browser_accounts` 读写凭证、自动续期回调落盘、从本地 Playwright 沙箱按需延迟提取 `localStorage` 凭证，以及敏感字段脱敏。

CLI 用法：
    python scripts/biji_protocol.py --account all --max-posts 20
    python scripts/biji_protocol.py --verify account_01
    python scripts/biji_protocol.py --extract-from-browser account_01
    python scripts/biji_protocol.py --list-topics account_01
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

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

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPTS_DIR)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from biji_backfill import backfill_transcripts, extract_video_id_from_url
from biji_client import (
    BijiAPIError,
    BijiAuthError,
    BijiClient,
    BijiRateLimitError,
    decode_jwt_payload,
)
from biji_migrator import migrate_database

DATA_DIR = os.path.join(ROOT_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "distiller.db")

_PLATFORM_MAP = {
    "douyin": "DOUYIN",
    "dy": "DOUYIN",
    "xiaohongshu": "XIAOHONGSHU",
    "xhs": "XIAOHONGSHU",
    "red": "XIAOHONGSHU",
    "bilibili": "BILIBILI",
    "bili": "BILIBILI",
}

_THREAD_LOCK_GUARD = threading.Lock()
_HELD_LOCKS_BY_THREAD: Dict[Tuple[str, int], int] = {}


def mask_secret(val: Optional[str]) -> str:
    """脱敏显示密钥/Token：长度 <= 12 返回 '***'，否则保留前 8 位与后 4 位。"""
    if not val:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    if len(s) <= 12:
        return "***"
    return f"{s[:8]}...{s[-4:]}"


def is_account_quota_limit_error(err: Exception) -> bool:
    """判断得到服务端报错是否属于“单号订阅博主数量达到上限(30个)”。"""
    msg = str(err or "").lower()
    if not msg:
        return False
    has_limit_word = any(k in msg for k in ("上限", "最多", "已满", "超出", "超过", "limit", "quota", "exceed", "maximum"))
    has_scope_word = any(k in msg for k in ("订阅", "关注", "博主", "数量", "名额", "30", "follow", "account"))
    return has_limit_word and has_scope_word


def _is_valid_follow_name(name_str: Any) -> bool:
    if not name_str:
        return False
    s = str(name_str).strip()
    if not s:
        return False
    if (
        "GET笔记" in s
        or "正在帮你订阅" in s
        or s.startswith("待爬取")
        or s.startswith("未命名_")
        or s in ("待订阅", "订阅中", "待解析")
    ):
        return False
    return True


def _normalize_url(u: Any) -> str:
    if not u:
        return ""
    return str(u).strip().split("?")[0].rstrip("/").lower()


def _ensure_account_columns(conn: sqlite3.Connection) -> None:
    """轻量幂等补全 biji_browser_accounts 协议凭证列，避免重复打印迁移日志。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(biji_browser_accounts);").fetchall()}
    if not cols:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS biji_browser_accounts (
                account_id TEXT PRIMARY KEY,
                nickname TEXT,
                alias_name TEXT,
                user_id TEXT,
                status TEXT DEFAULT 'LOGGED_IN',
                last_login_at TEXT DEFAULT CURRENT_TIMESTAMP,
                refresh_token TEXT DEFAULT '',
                access_token TEXT DEFAULT '',
                device_id TEXT DEFAULT '',
                token_expire_at INTEGER DEFAULT 0,
                refresh_token_expire_at INTEGER DEFAULT 0,
                proxy_url TEXT DEFAULT '',
                credential_updated_at TEXT DEFAULT '',
                max_bloggers INTEGER DEFAULT 30,
                remote_follow_count INTEGER DEFAULT 0,
                remote_count_updated_at TEXT DEFAULT ''
            );
            """
        )
        return
    needed = [
        ("alias_name", "TEXT"),
        ("refresh_token", "TEXT DEFAULT ''"),
        ("access_token", "TEXT DEFAULT ''"),
        ("device_id", "TEXT DEFAULT ''"),
        ("token_expire_at", "INTEGER DEFAULT 0"),
        ("refresh_token_expire_at", "INTEGER DEFAULT 0"),
        ("proxy_url", "TEXT DEFAULT ''"),
        ("credential_updated_at", "TEXT DEFAULT ''"),
        ("max_bloggers", "INTEGER DEFAULT 30"),
        ("remote_follow_count", "INTEGER DEFAULT 0"),
        ("remote_count_updated_at", "TEXT DEFAULT ''"),
    ]
    for col_name, col_def in needed:
        if col_name not in cols:
            try:
                conn.execute(f"ALTER TABLE biji_browser_accounts ADD COLUMN {col_name} {col_def};")
            except sqlite3.OperationalError:
                pass


def load_account_credentials(account_id: str = "account_01", db_path: str = DB_PATH) -> Dict[str, Any]:
    """读取指定得到账号的协议凭证与元数据。"""
    acc_id = (account_id or "account_01").strip()
    defaults: Dict[str, Any] = {
        "account_id": acc_id,
        "nickname": "",
        "alias_name": "",
        "user_id": "",
        "status": "NEW",
        "last_login_at": "",
        "refresh_token": "",
        "access_token": "",
        "device_id": "",
        "token_expire_at": 0,
        "refresh_token_expire_at": 0,
        "proxy_url": "",
        "credential_updated_at": "",
        "max_bloggers": 30,
        "remote_follow_count": 0,
        "remote_count_updated_at": "",
    }
    if not os.path.exists(db_path):
        return defaults

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_account_columns(conn)
        row = conn.execute(
            """
            SELECT account_id, nickname, alias_name, user_id, status, last_login_at,
                   refresh_token, access_token, device_id, token_expire_at,
                   refresh_token_expire_at, proxy_url, credential_updated_at,
                   max_bloggers, remote_follow_count, remote_count_updated_at
            FROM biji_browser_accounts
            WHERE account_id = ?;
            """,
            (acc_id,),
        ).fetchone()
        if not row:
            return defaults
        data = dict(row)
        for k, v in defaults.items():
            if data.get(k) is None:
                data[k] = v
        return data
    finally:
        conn.close()


def save_account_credentials(
    account_id: str,
    *,
    refresh_token: Optional[str] = None,
    access_token: Optional[str] = None,
    device_id: Optional[str] = None,
    token_expire_at: Optional[int] = None,
    refresh_token_expire_at: Optional[int] = None,
    proxy_url: Optional[str] = None,
    nickname: Optional[str] = None,
    user_id: Optional[str] = None,
    status: Optional[str] = None,
    max_bloggers: Optional[int] = None,
    remote_follow_count: Optional[int] = None,
    remote_count_updated_at: Optional[str] = None,
    db_path: str = DB_PATH,
) -> None:
    """幂等写入或热更新账号协议凭证，仅覆盖传入的非 None 字段。"""
    acc_id = (account_id or "account_01").strip()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    clean_access: Optional[str] = None
    if access_token is not None:
        raw_tok = str(access_token).strip()
        if raw_tok.lower().startswith("bearer "):
            raw_tok = raw_tok[7:].strip()
        clean_access = raw_tok
        if clean_access:
            try:
                payload = decode_jwt_payload(clean_access)
                if device_id is None and payload.get("device_id"):
                    device_id = str(payload.get("device_id"))
                if token_expire_at is None and payload.get("exp"):
                    token_expire_at = int(payload.get("exp"))
                if user_id is None and payload.get("uid") is not None:
                    user_id = str(payload.get("uid"))
            except Exception:
                pass

    clean_refresh: Optional[str] = None
    if refresh_token is not None:
        clean_refresh = str(refresh_token).strip()

    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        _ensure_account_columns(conn)
        default_alias = "得到账号_01" if acc_id == "account_01" else acc_id
        conn.execute(
            """
            INSERT OR IGNORE INTO biji_browser_accounts (account_id, nickname, alias_name, status)
            VALUES (?, ?, ?, ?);
            """,
            (acc_id, nickname or default_alias, default_alias, status or "NEW"),
        )

        updates: Dict[str, Any] = {}
        if clean_refresh is not None:
            updates["refresh_token"] = clean_refresh
        if clean_access is not None:
            updates["access_token"] = clean_access
        if device_id is not None:
            updates["device_id"] = str(device_id).strip()
        if token_expire_at is not None:
            updates["token_expire_at"] = int(token_expire_at or 0)
        if refresh_token_expire_at is not None:
            updates["refresh_token_expire_at"] = int(refresh_token_expire_at or 0)
        if proxy_url is not None:
            updates["proxy_url"] = str(proxy_url).strip()
        if nickname is not None and str(nickname).strip():
            updates["nickname"] = str(nickname).strip()
        if user_id is not None and str(user_id).strip():
            updates["user_id"] = str(user_id).strip()
        if status is not None and str(status).strip():
            updates["status"] = str(status).strip()
        if max_bloggers is not None:
            updates["max_bloggers"] = max(1, int(max_bloggers))
        if remote_follow_count is not None:
            updates["remote_follow_count"] = max(0, int(remote_follow_count))
        if remote_count_updated_at is not None:
            updates["remote_count_updated_at"] = str(remote_count_updated_at).strip()

        if updates:
            set_clauses = [f"{col} = ?" for col in updates.keys()]
            params = list(updates.values())
            if any(
                k in updates
                for k in (
                    "refresh_token",
                    "access_token",
                    "device_id",
                    "token_expire_at",
                    "refresh_token_expire_at",
                    "proxy_url",
                )
            ):
                set_clauses.append("credential_updated_at = CURRENT_TIMESTAMP")
            if updates.get("status") == "LOGGED_IN":
                set_clauses.append("last_login_at = CURRENT_TIMESTAMP")

            sql = f"UPDATE biji_browser_accounts SET {', '.join(set_clauses)} WHERE account_id = ?;"
            params.append(acc_id)
            conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def extract_credentials_from_browser_session(
    account_id: str = "account_01",
    headless: bool = True,
    log_func: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """按需延迟导入 biji_browser，从已有浏览器沙箱提取 localStorage 凭证并持久化。"""
    from biji_browser import BijiBrowserEngine

    engine = BijiBrowserEngine(account_id=account_id, headless=headless, log_func=log_func)
    return engine.extract_credentials_headless()


class BijiAccountLock:
    """
    零 Playwright 依赖的账号级跨进程/多线程排队锁（与 biji_browser.AccountLockQueue 共用同一锁文件）。
    支持同一线程内的可重入调用，避免单流程内部嵌套调用发生自死锁。
    """

    def __init__(
        self,
        account_id: str = "account_01",
        timeout_seconds: float = 300.0,
        log_func: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.account_id = (account_id or "account_01").strip()
        self.timeout_seconds = timeout_seconds
        self.log_func = log_func
        self.context_dir = os.path.join(DATA_DIR, "browser_context", self.account_id)
        os.makedirs(self.context_dir, exist_ok=True)
        self.lock_file_path = os.path.abspath(os.path.join(self.context_dir, "account_queue.lock"))
        self._lock_file = None
        self._reentrant_key = (self.lock_file_path, threading.get_ident())
        self._is_nested = False

    def _log(self, msg: str) -> None:
        print(msg)
        if self.log_func:
            try:
                self.log_func(msg)
            except Exception:
                pass

    def __enter__(self) -> "BijiAccountLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()

    def acquire(self) -> bool:
        with _THREAD_LOCK_GUARD:
            depth = _HELD_LOCKS_BY_THREAD.get(self._reentrant_key, 0)
            if depth > 0:
                _HELD_LOCKS_BY_THREAD[self._reentrant_key] = depth + 1
                self._is_nested = True
                return True

        start_time = time.time()
        pid = os.getpid()
        while True:
            f = None
            try:
                if os.name == "nt":
                    import msvcrt

                    f = open(self.lock_file_path, "a+b")
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    f = open(self.lock_file_path, "a+")
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._lock_file = f
                with _THREAD_LOCK_GUARD:
                    _HELD_LOCKS_BY_THREAD[self._reentrant_key] = 1
                return True
            except (IOError, OSError):
                if f is not None:
                    try:
                        f.close()
                    except Exception:
                        pass
                elapsed = time.time() - start_time
                if elapsed > self.timeout_seconds:
                    self._log(
                        f"⚠️ [账号排队] 任务 (PID {pid}) 等待账号 '{self.account_id}' 锁超时 ({self.timeout_seconds}s)，继续执行。"
                    )
                    return False
                if int(elapsed) in (0, 6, 16) or int(elapsed) % 20 == 0:
                    self._log(f"⏳ [账号排队] 账号 '{self.account_id}' 正忙，等待释放锁... ({int(elapsed)}s)")
                time.sleep(1.0)

    def release(self) -> None:
        if self._is_nested:
            with _THREAD_LOCK_GUARD:
                depth = _HELD_LOCKS_BY_THREAD.get(self._reentrant_key, 1)
                if depth > 1:
                    _HELD_LOCKS_BY_THREAD[self._reentrant_key] = depth - 1
                else:
                    _HELD_LOCKS_BY_THREAD.pop(self._reentrant_key, None)
            self._is_nested = False
            return

        if self._lock_file is not None:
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
                with _THREAD_LOCK_GUARD:
                    _HELD_LOCKS_BY_THREAD.pop(self._reentrant_key, None)


class BijiProtocolEngine:
    """Get 笔记 (biji.com) 纯 HTTP 协议引擎。"""

    def __init__(
        self,
        account_id: str = "account_01",
        log_func: Optional[Callable[[str], None]] = None,
        db_path: str = DB_PATH,
    ) -> None:
        self.account_id = (account_id or "account_01").strip()
        self.log_func = log_func
        self.db_path = db_path

    def log(self, msg: str) -> None:
        print(msg)
        if self.log_func:
            try:
                self.log_func(msg)
            except Exception:
                pass

    def _ensure_credentials_ready(self, auto_extract_if_missing: bool = True) -> Dict[str, Any]:
        """在进入账号锁前校验凭证是否存在；若缺失且存在浏览器沙箱，先自动提取（防止与浏览器锁互相阻塞）。"""
        creds = load_account_credentials(self.account_id, self.db_path)
        has_rt = bool(creds.get("refresh_token"))
        has_at = bool(creds.get("access_token"))
        if not has_rt and not has_at and auto_extract_if_missing:
            ldb_dir = os.path.join(DATA_DIR, "browser_context", self.account_id, "Default", "Local Storage", "leveldb")
            if os.path.isdir(ldb_dir):
                self.log(f"🔍 [凭证自迁移] 账号 '{self.account_id}' 尚未录入协议凭证，正从本地浏览器沙箱提取...")
                try:
                    extract_credentials_from_browser_session(
                        self.account_id, headless=True, log_func=self.log_func
                    )
                    creds = load_account_credentials(self.account_id, self.db_path)
                    has_rt = bool(creds.get("refresh_token"))
                    has_at = bool(creds.get("access_token"))
                except Exception as ex:
                    self.log(f"⚠️ [凭证自迁移] 从浏览器提取失败: {ex}")

        if not has_rt and not has_at:
            save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
            raise BijiAuthError(
                "账号未配置 refresh_token，请在远程桌面账号侧边栏填入凭证或扫码登录一次",
                status_code=401,
            )
        return creds

    def _build_client(self, creds: Optional[Dict[str, Any]] = None) -> BijiClient:
        """构建绑定当前账号独立凭证与独立代理的 BijiClient（绝不继承全局海外代理）。"""
        if creds is None:
            creds = load_account_credentials(self.account_id, self.db_path)

        rt = (creds.get("refresh_token") or "").strip() or None
        at = (creds.get("access_token") or "").strip() or None
        dev_id = (creds.get("device_id") or "").strip() or None
        proxy = (creds.get("proxy_url") or "").strip() or None

        if not rt and not at:
            save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
            raise BijiAuthError(
                "账号未配置 refresh_token，请在远程桌面账号侧边栏填入凭证或扫码登录一次",
                status_code=401,
            )

        def _on_refreshed(token_info: Dict[str, Any]) -> None:
            new_tok = str(token_info.get("token") or "").strip()
            new_rt = str(token_info.get("refresh_token") or "").strip() or None
            exp_at = int(token_info.get("token_expire_at") or 0)
            rt_exp_at = int(token_info.get("refresh_token_expire_at") or 0)
            uid_val = None
            jwt_dev = None
            if new_tok:
                try:
                    payload = decode_jwt_payload(new_tok)
                    if not exp_at:
                        exp_at = int(payload.get("exp") or 0)
                    if payload.get("uid") is not None:
                        uid_val = str(payload.get("uid"))
                    if payload.get("device_id"):
                        jwt_dev = str(payload.get("device_id"))
                except Exception:
                    pass
            save_account_credentials(
                self.account_id,
                refresh_token=new_rt,
                access_token=new_tok or None,
                device_id=jwt_dev or dev_id,
                token_expire_at=exp_at or None,
                refresh_token_expire_at=rt_exp_at or None,
                user_id=uid_val,
                status="LOGGED_IN",
                db_path=self.db_path,
            )
            self.log(f"🔄 [Token续期] 账号 '{self.account_id}' 已自动静默续期并落盘 (refresh_token={mask_secret(new_rt or rt)})")

        try:
            return BijiClient(
                token=at,
                refresh_token=rt,
                device_id=dev_id,
                proxy=proxy,
                on_token_refreshed=_on_refreshed,
            )
        except ValueError:
            if rt:
                # 历史脏 access_token 不是合法 JWT 时，仅用 refresh_token 自动重新签发
                return BijiClient(
                    token=None,
                    refresh_token=rt,
                    device_id=dev_id,
                    proxy=proxy,
                    on_token_refreshed=_on_refreshed,
                )
            raise

    def _backfill_topic_ids_from_list(self, topics_raw: List[Dict[str, Any]]) -> int:
        """根据远端知识库列表的 id_alias -> id 自动补全 bloggers.biji_topic_id。"""
        if not topics_raw or not os.path.exists(self.db_path):
            return 0
        updated = 0
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            for t in topics_raw:
                tid = t.get("id")
                alias = str(t.get("id_alias") or "").strip()
                tname = str(t.get("name") or "").strip()
                if not tid or not alias:
                    continue
                cur = conn.execute(
                    """
                    UPDATE bloggers
                    SET biji_topic_id = ?,
                        biji_topic_name = CASE WHEN COALESCE(biji_topic_name, '') = '' THEN ? ELSE biji_topic_name END
                    WHERE biji_topic_alias = ?
                      AND (biji_topic_id IS NULL OR biji_topic_id = 0);
                    """,
                    (int(tid), tname, alias),
                )
                updated += int(cur.rowcount or 0)
            if updated > 0:
                conn.commit()
                self.log(f"💾 [知识库ID回填] 已为 {updated} 位博主自动补齐整型 biji_topic_id")
        finally:
            conn.close()
        return updated

    def _list_topics_with_client(self, client: BijiClient) -> List[Dict[str, Any]]:
        topics_raw = client.list_topics() or []
        if not isinstance(topics_raw, list):
            topics_raw = []
        self._backfill_topic_ids_from_list(topics_raw)
        return topics_raw

    @staticmethod
    def _format_topics(topics_raw: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for t in topics_raw:
            ext = t.get("extend_data") or {}
            alias = str(t.get("id_alias") or t.get("alias") or "").strip()
            if not alias:
                continue
            result.append(
                {
                    "id": t.get("id"),
                    "alias": alias,
                    "name": t.get("name") or alias,
                    "follow_count": ext.get("follow_accounts_count") or ext.get("follow_count") or 0,
                    "creator": t.get("creator") or "",
                }
            )
        return result

    def _refresh_remote_follow_count(
        self,
        client: BijiClient,
        topics_raw: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """
        汇总云端已订阅博主数并回写 `remote_follow_count`：
        优先累加知识库 `extend_data.follow_accounts_count`，必要时通过 `list_follows(topic_id=-1, page_size=1)` 校准总数。
        """
        total_remote = 0
        try:
            for t in (topics_raw or []):
                ext = t.get("extend_data") or {}
                cnt = ext.get("follow_accounts_count")
                if cnt is None:
                    cnt = ext.get("follow_count")
                if cnt is not None:
                    total_remote += max(0, int(cnt))
        except Exception:
            total_remote = 0

        try:
            res = client.list_follows(topic_id=-1, topic_id_alias="", page=1, page_size=1) or {}
            if isinstance(res, dict) and res.get("total") is not None:
                api_total = max(0, int(res.get("total") or 0))
                if api_total > 0 or total_remote == 0:
                    total_remote = api_total
        except BijiAuthError:
            raise
        except Exception:
            pass

        now_ts = time.strftime("%Y-%m-%d %H:%M:%S")
        save_account_credentials(
            self.account_id,
            remote_follow_count=total_remote,
            remote_count_updated_at=now_ts,
            db_path=self.db_path,
        )
        return total_remote

    def verify_account(self) -> Dict[str, Any]:
        """验证账号协议凭证有效性，刷新元数据并返回连通摘要。"""
        creds = self._ensure_credentials_ready(auto_extract_if_missing=True)
        with BijiAccountLock(self.account_id, log_func=self.log_func):
            try:
                with self._build_client(creds) as client:
                    topics_raw = self._list_topics_with_client(client)
                    creator_name = ""
                    for t in topics_raw:
                        if t.get("creator"):
                            creator_name = str(t.get("creator")).strip()
                            break

                    curr_nick = str(creds.get("nickname") or "").strip()
                    new_nick = creator_name if (creator_name and curr_nick in ("", "默认账号", "已登录用户")) else None
                    uid_val = str(client.uid) if client.uid is not None else None
                    remote_cnt = self._refresh_remote_follow_count(client, topics_raw)

                    save_account_credentials(
                        self.account_id,
                        refresh_token=client.refresh_token,
                        access_token=client._authorization[7:] if client._authorization.lower().startswith("bearer ") else (client._authorization or None),
                        device_id=client.device_id or None,
                        token_expire_at=client.token_expires_at or None,
                        refresh_token_expire_at=client.refresh_token_expire_at or None,
                        nickname=new_nick,
                        user_id=uid_val,
                        status="LOGGED_IN",
                        db_path=self.db_path,
                    )
                    updated_creds = load_account_credentials(self.account_id, self.db_path)
                    return {
                        "ok": True,
                        "account_id": self.account_id,
                        "uid": uid_val or updated_creds.get("user_id") or "",
                        "nickname": updated_creds.get("nickname") or "",
                        "topics_count": len(topics_raw),
                        "remote_follow_count": remote_cnt,
                        "token_expires_at": int(client.token_expires_at or 0),
                        "refresh_token_expire_at": int(client.refresh_token_expire_at or updated_creds.get("refresh_token_expire_at") or 0),
                    }
            except BijiAuthError:
                save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
                raise

    def list_topics(self) -> List[Dict[str, Any]]:
        """获取账号远端知识库列表并标准化字段。"""
        creds = self._ensure_credentials_ready(auto_extract_if_missing=True)
        with BijiAccountLock(self.account_id, log_func=self.log_func):
            try:
                with self._build_client(creds) as client:
                    topics_raw = self._list_topics_with_client(client)
                    self._refresh_remote_follow_count(client, topics_raw)
                    save_account_credentials(self.account_id, status="LOGGED_IN", db_path=self.db_path)
                    return self._format_topics(topics_raw)
            except BijiAuthError:
                save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
                raise

    def create_biji_topic(self, topic_name: str, description: str = "") -> Dict[str, Any]:
        """协议创建得到知识库，返回 {id, alias, name}。"""
        clean_name = (topic_name or "").strip()
        if not clean_name:
            raise ValueError("知识库名称不能为空")

        self.log(f"\n🚀 [协议建库] 正在为账号 '{self.account_id}' 创建知识库: 『{clean_name}』...")
        creds = self._ensure_credentials_ready(auto_extract_if_missing=True)
        with BijiAccountLock(self.account_id, log_func=self.log_func):
            try:
                with self._build_client(creds) as client:
                    res = client.create_topic(name=clean_name, description=description) or {}
                    tid = res.get("topic_id") or res.get("id")
                    alias = str(res.get("id_alias") or res.get("alias") or "").strip()
                    name = str(res.get("topic_name") or res.get("name") or clean_name).strip()

                    if not tid or not alias:
                        topics_raw = self._list_topics_with_client(client)
                        for t in topics_raw:
                            t_alias = str(t.get("id_alias") or "").strip()
                            t_name = str(t.get("name") or "").strip()
                            if (alias and t_alias == alias) or (t_name == clean_name):
                                tid = tid or t.get("id")
                                alias = alias or t_alias
                                name = t_name or name
                                break

                    out = {
                        "id": int(tid) if tid else None,
                        "alias": alias,
                        "name": name,
                    }
                    self.log(f"✅ [协议建库成功] 知识库: 『{out['name']}』 | ID: {out['id']} | Alias: {out['alias']}")
                    return out
            except BijiAuthError:
                save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
                raise

    @staticmethod
    def _match_follow_item(
        items: List[Dict[str, Any]],
        target_url: str,
        target_name: str,
        *,
        preferred_follow_id: Optional[Any] = None,
        allow_transitional: bool = False,
    ) -> Tuple[Optional[str], Optional[int], str]:
        norm_target = _normalize_url(target_url)
        clean_target_key = norm_target.split("/")[-1] if norm_target else ""
        clean_target_name = str(target_name or "").strip()
        is_placeholder_target = not clean_target_name or clean_target_name.startswith(("待爬取", "未命名_"))

        # 1. 若已知刚创建的 follow_id，优先按 ID 精确锁定
        if preferred_follow_id is not None:
            pref_str = str(preferred_follow_id)
            for item in items:
                fid = item.get("follow_id") or item.get("id")
                fname = str(item.get("follow_name") or item.get("name") or "").strip()
                if str(fid) == pref_str and (allow_transitional or _is_valid_follow_name(fname)):
                    return fname, int(fid), "FollowID 精确匹配"

        # 2. 按 URL 归一化 / Key 匹配
        for item in items:
            fid = item.get("follow_id") or item.get("id")
            fname = str(item.get("follow_name") or item.get("name") or "").strip()
            item_url = item.get("url") or item.get("home_url") or ""
            if not fid or (not allow_transitional and not _is_valid_follow_name(fname)):
                continue
            norm_item = _normalize_url(item_url)
            clean_item_key = norm_item.split("/")[-1] if norm_item else ""
            if norm_target and norm_item and norm_target == norm_item:
                return fname, int(fid), "URL 精确匹配"
            if clean_target_key and len(clean_target_key) > 5 and clean_target_key in norm_item:
                return fname, int(fid), "URL Key 匹配"
            if clean_item_key and len(clean_item_key) > 5 and clean_item_key in norm_target:
                return fname, int(fid), "URL Key 匹配"

        # 3. 仅在目标昵称非占位符时按昵称匹配
        if not is_placeholder_target:
            for item in items:
                fid = item.get("follow_id") or item.get("id")
                fname = str(item.get("follow_name") or item.get("name") or "").strip()
                if not fid or not _is_valid_follow_name(fname):
                    continue
                if clean_target_name == fname:
                    return fname, int(fid), "昵称精确匹配"
                if (clean_target_name in fname or fname in clean_target_name) and len(clean_target_name) >= 2:
                    return fname, int(fid), "昵称包含匹配"

        return None, None, ""

    def _save_biji_binding_to_db(
        self,
        *,
        blogger_name: str,
        topic_id: Optional[int],
        topic_alias: str,
        topic_name: str,
        follow_id: int,
        biji_url: str,
        home_url: str = "",
        real_name: str = "",
    ) -> None:
        """精准定位唯一 bloggers.id 后执行单行回写，避免多行覆盖引发 UNIQUE 冲突。"""
        if not os.path.exists(self.db_path):
            return
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            cursor = conn.cursor()
            target_id = None

            if home_url:
                row = cursor.execute("SELECT id FROM bloggers WHERE home_url = ?;", (home_url,)).fetchone()
                if row:
                    target_id = row[0]

            if not target_id and blogger_name and not blogger_name.startswith(("待爬取", "未命名_")):
                row = cursor.execute("SELECT id FROM bloggers WHERE name = ?;", (blogger_name,)).fetchone()
                if row:
                    target_id = row[0]

            if not target_id and topic_alias:
                row = cursor.execute(
                    "SELECT id FROM bloggers WHERE biji_topic_alias = ? AND biji_url IS NULL LIMIT 1;",
                    (topic_alias,),
                ).fetchone()
                if row:
                    target_id = row[0]

            if not target_id:
                self.log(f"⚠️ [数据库回写跳过] 未在数据库中定位到唯一博主记录 (home_url={home_url}, name={blogger_name})")
                return

            b_cols = {r[1] for r in cursor.execute("PRAGMA table_info(bloggers);").fetchall()}
            for col_name, col_def in (
                ("biji_sync_status", "TEXT DEFAULT ''"),
                ("biji_sync_error", "TEXT DEFAULT ''"),
            ):
                if col_name not in b_cols:
                    try:
                        cursor.execute(f"ALTER TABLE bloggers ADD COLUMN {col_name} {col_def};")
                    except sqlite3.OperationalError:
                        pass

            cursor.execute(
                """
                UPDATE bloggers
                SET data_source = 'biji',
                    biji_browser_id = ?,
                    biji_topic_id = COALESCE(?, biji_topic_id),
                    biji_topic_alias = ?,
                    biji_topic_name = CASE WHEN COALESCE(biji_topic_name, '') = '' AND ? != '' THEN ? ELSE biji_topic_name END,
                    biji_follow_id = ?,
                    biji_url = ?,
                    biji_sync_status = 'synced',
                    biji_sync_error = ''
                WHERE id = ?;
                """,
                (
                    self.account_id,
                    int(topic_id) if topic_id else None,
                    topic_alias,
                    topic_name,
                    topic_name,
                    int(follow_id),
                    biji_url,
                    target_id,
                ),
            )

            if real_name and _is_valid_follow_name(real_name):
                curr_r = cursor.execute("SELECT name FROM bloggers WHERE id = ?;", (target_id,)).fetchone()
                curr_name = (curr_r[0] or "") if curr_r else ""
                if not curr_name or curr_name.startswith(("待爬取", "未命名_")):
                    conflict = cursor.execute(
                        "SELECT id FROM bloggers WHERE name = ? AND id != ?;",
                        (real_name, target_id),
                    ).fetchone()
                    if not conflict:
                        cursor.execute(
                            "UPDATE bloggers SET name = ?, name_verified = 1 WHERE id = ?;",
                            (real_name, target_id),
                        )

            conn.commit()
            self.log(f"💾 [数据库回写成功] 已将博主 (ID: {target_id}) 绑定至 {biji_url}")
        finally:
            conn.close()

    def add_blogger_to_biji(
        self,
        topic_alias: str,
        home_url: str,
        blogger_name: str = "",
        topic_id: Optional[int] = None,
        platform: str = "douyin",
    ) -> Optional[str]:
        """在指定得到知识库中通过协议订阅博主，短轮询解析真实 follow_id 并写回 SQLite。"""
        clean_url = (home_url or "").strip()
        if not clean_url:
            raise ValueError("博主主页链接 home_url 不能为空")

        biji_platform = _PLATFORM_MAP.get((platform or "douyin").strip().lower(), "DOUYIN")
        self.log(
            f"\n🚀 [协议订阅] 正在向知识库 '{topic_alias or topic_id}' 订阅博主: 『{blogger_name or clean_url}』 (platform={biji_platform})..."
        )

        creds = self._ensure_credentials_ready(auto_extract_if_missing=True)
        with BijiAccountLock(self.account_id, log_func=self.log_func):
            try:
                with self._build_client(creds) as client:
                    topics_raw = self._list_topics_with_client(client)
                    resolved_tid = int(topic_id) if topic_id else None
                    resolved_alias = str(topic_alias or "").strip()
                    resolved_tname = ""

                    for t in topics_raw:
                        t_id = t.get("id")
                        t_alias = str(t.get("id_alias") or "").strip()
                        t_name = str(t.get("name") or "").strip()
                        if (resolved_tid and t_id == resolved_tid) or (resolved_alias and (t_alias == resolved_alias or t_name == resolved_alias)):
                            resolved_tid = int(t_id)
                            resolved_alias = t_alias
                            resolved_tname = t_name
                            break

                    if not resolved_tid:
                        raise RuntimeError(f"未在账号 '{self.account_id}' 中找到知识库 '{topic_alias}' 对应的整型 topic_id")

                    # 先查已订阅列表，避免重复订阅
                    existing_items = list(
                        client.iter_follows(topic_id=resolved_tid, topic_id_alias=resolved_alias, page_size=50, max_pages=10)
                    )
                    real_name, target_fid, match_reason = self._match_follow_item(
                        existing_items, clean_url, blogger_name
                    )

                    if not target_fid:
                        create_res = (
                            client.follow_account(
                                topic_id=resolved_tid,
                                link=clean_url,
                                platform=biji_platform,
                                follow_type="1",
                            )
                            or {}
                        )
                        created_fid = None
                        if isinstance(create_res, dict):
                            created_fid = create_res.get("follow_id") or create_res.get("id")
                            direct_name = str(create_res.get("follow_name") or create_res.get("name") or "").strip()
                            if created_fid and _is_valid_follow_name(direct_name):
                                real_name = direct_name
                                target_fid = int(created_fid)
                                match_reason = "创建接口直返"

                        if not target_fid:
                            self.log("⏳ [协议订阅] 已提交订阅请求，轮询等待得到后台解析博主资料...")
                            for wait_sec in (2, 3, 4, 5, 6):
                                time.sleep(wait_sec)
                                polled_items = list(
                                    client.iter_follows(
                                        topic_id=resolved_tid,
                                        topic_id_alias=resolved_alias,
                                        page_size=50,
                                        max_pages=10,
                                    )
                                )
                                real_name, target_fid, match_reason = self._match_follow_item(
                                    polled_items,
                                    clean_url,
                                    blogger_name,
                                    preferred_follow_id=created_fid,
                                )
                                if target_fid and real_name:
                                    break
                    else:
                        self.log(f"ℹ️ [协议订阅] 知识库内已存在该博主，直接复用订阅记录 ({match_reason})")

                    if not target_fid or not real_name:
                        self.log("ℹ️ [协议订阅] 得到后台仍在异步拉取博主资料中，本次暂跳过回写（待下次同步自动寻路绑定）。")
                        return None

                    encoded_name = urllib.parse.quote(real_name)
                    biji_url = f"https://www.biji.com/subject/{resolved_alias}/DEFAULT?followId={target_fid}&followName={encoded_name}"
                    self.log(f"✅ [协议订阅成功] ({match_reason}) 博主: 『{real_name}』 | FollowID: {target_fid}")
                    self._save_biji_binding_to_db(
                        blogger_name=blogger_name,
                        topic_id=resolved_tid,
                        topic_alias=resolved_alias,
                        topic_name=resolved_tname,
                        follow_id=target_fid,
                        biji_url=biji_url,
                        home_url=clean_url,
                        real_name=real_name,
                    )
                    self._refresh_remote_follow_count(client, topics_raw)
                    return biji_url
            except BijiAuthError:
                save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
                raise
            except BijiAPIError as e:
                if is_account_quota_limit_error(e):
                    max_lim = max(30, int(creds.get("max_bloggers") or 30))
                    save_account_credentials(
                        self.account_id,
                        remote_follow_count=max_lim,
                        remote_count_updated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                        db_path=self.db_path,
                    )
                    self.log(f"⚠️ [配额上限触发] 账号 '{self.account_id}' 已触及服务端订阅上限，已标记为已满 ({max_lim}/{max_lim})。")
                raise

    def _get_target_bloggers_for_account(self) -> List[Dict[str, Any]]:
        """获取归属于当前账号的待同步博主列表（优先含待转录或缺失 AI 摘要作品的博主）。"""
        if not os.path.exists(self.db_path):
            return []
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT b.id, b.name, b.home_url, b.biji_url, b.biji_follow_id,
                                b.biji_topic_id, b.biji_topic_alias, b.biji_topic_name
                FROM bloggers b
                JOIN blogger_notes n ON n.blogger_id = b.id
                WHERE COALESCE(b.biji_browser_id, '') = ?
                  AND COALESCE(b.biji_sync_status, '') NOT IN ('pending_upload', 'skipped')
                  AND (
                      (n.type = 'video' AND (
                          n.desc LIKE 'http://%'
                          OR n.desc LIKE 'https://%'
                          OR n.desc LIKE '[转录失败%'
                      ))
                      OR COALESCE(n.summary, '') = ''
                  );
                """,
                (self.account_id,),
            ).fetchall()

            if not rows:
                rows = conn.execute(
                    """
                    SELECT id, name, home_url, biji_url, biji_follow_id,
                           biji_topic_id, biji_topic_alias, biji_topic_name
                    FROM bloggers
                    WHERE COALESCE(biji_browser_id, '') = ?
                      AND COALESCE(biji_sync_status, '') NOT IN ('pending_upload', 'skipped');
                    """,
                    (self.account_id,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _get_sync_targets_for_blogger(self, blogger_id: int) -> Dict[str, Dict[str, Any]]:
        """提取该博主需要同步逐字稿或补齐 AI 摘要的作品目标字典。"""
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, title, type, desc, summary
                FROM blogger_notes
                WHERE blogger_id = ?
                  AND (
                      (type = 'video' AND (
                          desc LIKE 'http://%'
                          OR desc LIKE 'https://%'
                          OR desc LIKE '[转录失败%'
                      ))
                      OR COALESCE(summary, '') = ''
                  );
                """,
                (blogger_id,),
            ).fetchall()
            targets: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                desc_val = str(r["desc"] or "").strip()
                note_type = str(r["type"] or "").strip().lower()
                need_transcript = (
                    note_type == "video"
                    and (
                        desc_val.startswith("http://")
                        or desc_val.startswith("https://")
                        or desc_val.startswith("[转录失败")
                    )
                )
                need_summary = not bool(str(r["summary"] or "").strip())
                targets[str(r["id"])] = {
                    "title": r["title"] or "",
                    "need_transcript": need_transcript,
                    "need_summary": need_summary,
                }
            return targets
        finally:
            conn.close()

    def _save_summary_only_to_db(self, note_id: str, post: Dict[str, Any], topic_alias: str = "") -> bool:
        """已有完整文案但缺 AI 摘要的老作品：直接利用 list_follow_posts 自带摘要回写，绝不修改 desc。"""
        post_summary = str(post.get("post_summary") or "")
        post_cleaned_summary = str(post.get("post_cleaned_summary") or "")
        if not post_summary.strip() and not post_cleaned_summary.strip():
            return False

        post_id_str = str(post.get("post_id_str") or post.get("post_id") or "").strip()
        post_name = str(post.get("post_name") or post.get("post_title") or "").strip()
        post_cover = str(post.get("post_cover") or "").strip()
        post_alias = str(post.get("post_id_alias") or "").strip()
        post_url = str(post.get("post_url") or "").strip()
        biji_post_url = f"https://www.biji.com/post/{topic_alias}/{post_id_str}/web" if (topic_alias and post_id_str) else ""

        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            row = conn.execute("SELECT title FROM blogger_notes WHERE id = ? LIMIT 1;", (str(note_id),)).fetchone()
            if not row:
                return False
            curr_title = str(row[0] or "")
            new_title = post_name if (post_name and len(post_name) > len(curr_title)) else curr_title

            conn.execute(
                """
                UPDATE blogger_notes
                SET title = ?,
                    summary = ?,
                    cleaned_summary = ?,
                    original_video_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE original_video_url END,
                    cover_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE cover_url END,
                    biji_post_alias = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_alias END,
                    biji_post_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_url END
                WHERE id = ?;
                """,
                (
                    new_title,
                    post_summary,
                    post_cleaned_summary,
                    post_url,
                    post_url,
                    post_cover,
                    post_cover,
                    post_alias,
                    post_alias,
                    biji_post_url,
                    biji_post_url,
                    str(note_id),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def _is_transcript_up_to_date(self, post_id_str: str, remote_update_time: int) -> bool:
        """仅当本地已有相同/更新时间戳且非空的 post_media_text 时才跳过详情请求。"""
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            row = conn.execute(
                "SELECT post_update_time, post_media_text FROM biji_transcripts WHERE post_id_str = ?;",
                (str(post_id_str),),
            ).fetchone()
            if not row:
                return False
            local_ut = int(row[0] or 0)
            local_text = str(row[1] or "").strip()
            if local_text and local_ut >= int(remote_update_time or 0):
                conn.execute(
                    "UPDATE biji_transcripts SET synced_to_main = 0 WHERE post_id_str = ?;",
                    (str(post_id_str),),
                )
                conn.commit()
                return True
            return False
        finally:
            conn.close()

    def _save_transcript_to_db(self, detail_data: Dict[str, Any], blogger_name: str = "", topic_alias: str = "") -> None:
        c = detail_data.get("c") if isinstance(detail_data, dict) else None
        if not isinstance(c, dict):
            return
        post_id_str = str(c.get("post_id_str") or c.get("post_id") or "").strip()
        if not post_id_str:
            return

        post_name = c.get("post_name") or c.get("post_title") or ""
        post_media_text = c.get("post_media_text") or ""
        post_summary = c.get("post_summary") or ""
        post_cleaned_summary = c.get("post_cleaned_summary") or ""
        original_video_url = c.get("post_url") or ""
        original_video_id = extract_video_id_from_url(original_video_url)
        post_update_time = int(c.get("post_update_time") or 0)
        cover_url = str(c.get("post_cover") or "").strip()
        biji_post_alias = str(c.get("post_id_alias") or "").strip()
        biji_post_url = f"https://www.biji.com/post/{topic_alias}/{post_id_str}/web" if (topic_alias and post_id_str) else ""

        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            conn.execute(
                """
                INSERT INTO biji_transcripts (
                    post_id_str, account_id, blogger_name, post_name, post_media_text,
                    post_summary, post_cleaned_summary, original_video_url,
                    original_video_id, post_update_time,
                    cover_url, biji_post_alias, biji_post_url, synced_to_main
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(post_id_str) DO UPDATE SET
                    account_id = excluded.account_id,
                    blogger_name = excluded.blogger_name,
                    post_name = excluded.post_name,
                    post_media_text = CASE WHEN COALESCE(excluded.post_media_text, '') != '' THEN excluded.post_media_text ELSE biji_transcripts.post_media_text END,
                    post_summary = CASE WHEN COALESCE(excluded.post_summary, '') != '' THEN excluded.post_summary ELSE biji_transcripts.post_summary END,
                    post_cleaned_summary = CASE WHEN COALESCE(excluded.post_cleaned_summary, '') != '' THEN excluded.post_cleaned_summary ELSE biji_transcripts.post_cleaned_summary END,
                    original_video_url = CASE WHEN COALESCE(excluded.original_video_url, '') != '' THEN excluded.original_video_url ELSE biji_transcripts.original_video_url END,
                    original_video_id = COALESCE(excluded.original_video_id, biji_transcripts.original_video_id),
                    post_update_time = excluded.post_update_time,
                    cover_url = CASE WHEN COALESCE(excluded.cover_url, '') != '' THEN excluded.cover_url ELSE biji_transcripts.cover_url END,
                    biji_post_alias = CASE WHEN COALESCE(excluded.biji_post_alias, '') != '' THEN excluded.biji_post_alias ELSE biji_transcripts.biji_post_alias END,
                    biji_post_url = CASE WHEN COALESCE(excluded.biji_post_url, '') != '' THEN excluded.biji_post_url ELSE biji_transcripts.biji_post_url END,
                    synced_to_main = 0;
                """,
                (
                    post_id_str,
                    self.account_id,
                    blogger_name,
                    post_name,
                    post_media_text,
                    post_summary,
                    post_cleaned_summary,
                    original_video_url,
                    original_video_id,
                    post_update_time,
                    cover_url,
                    biji_post_alias,
                    biji_post_url,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _run_sync_all_accounts(self, max_posts_per_blogger: int = 20, max_pages: int = 5) -> Dict[str, Any]:
        migrate_database(self.db_path)
        accounts: List[str] = []
        if os.path.exists(self.db_path):
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            try:
                rows = conn.execute(
                    """
                    SELECT DISTINCT biji_browser_id AS acc_id
                    FROM bloggers
                    WHERE COALESCE(biji_browser_id, '') != ''
                      AND COALESCE(biji_sync_status, '') NOT IN ('pending_upload', 'skipped')
                    ORDER BY acc_id ASC;
                    """
                ).fetchall()
                accounts = [r[0] for r in rows if r and r[0]]
            finally:
                conn.close()
        if not accounts:
            accounts = ["account_01"]

        self.log(f"\n🚀 启动 Get 笔记纯协议多账号同步引擎 (共 {len(accounts)} 个账号: {', '.join(accounts)})...")
        summary: Dict[str, Any] = {
            "mode": "protocol",
            "accounts_total": len(accounts),
            "accounts_ok": 0,
            "accounts_failed": 0,
            "bloggers_processed": 0,
            "details_fetched": 0,
            "summaries_filled": 0,
            "backfilled": 0,
            "errors": [],
        }

        for acc_id in accounts:
            sub_engine = BijiProtocolEngine(account_id=acc_id, log_func=self.log_func, db_path=self.db_path)
            try:
                res = sub_engine.run_sync(max_posts_per_blogger=max_posts_per_blogger, max_pages=max_pages)
                summary["accounts_ok"] += 1
                summary["bloggers_processed"] += int(res.get("bloggers_processed", 0))
                summary["details_fetched"] += int(res.get("details_fetched", 0))
                summary["summaries_filled"] += int(res.get("summaries_filled", 0))
                summary["backfilled"] += int(res.get("backfilled", 0))
            except Exception as ex:
                summary["accounts_failed"] += 1
                err_msg = f"[{acc_id}] {ex}"
                summary["errors"].append(err_msg)
                self.log(f"❌ [账号同步失败] {err_msg}")

        self.log(
            f"\n📊 [多账号协议同步汇总] 成功账号: {summary['accounts_ok']}/{summary['accounts_total']} | "
            f"处理博主: {summary['bloggers_processed']} | 抓取逐字稿: {summary['details_fetched']} | "
            f"补齐摘要: {summary['summaries_filled']} | 回填主库: {summary['backfilled']}"
        )
        if summary["accounts_ok"] == 0 and summary["accounts_failed"] > 0:
            raise RuntimeError("; ".join(summary["errors"]))
        self.log("🎉 得到协议同步全部完成！")
        return summary

    def run_sync(self, max_posts_per_blogger: int = 20, max_pages: int = 5) -> Dict[str, Any]:
        """执行得到纯协议文案同步（支持 account_id='all' 多账号分流）。"""
        if self.account_id.lower() == "all":
            return self._run_sync_all_accounts(max_posts_per_blogger=max_posts_per_blogger, max_pages=max_pages)

        migrate_database(self.db_path)
        self.log(f"\n🚀 启动 Get 笔记纯协议引擎 (账号: {self.account_id}, 上限: {max_posts_per_blogger} 篇/博主)...")

        creds = self._ensure_credentials_ready(auto_extract_if_missing=True)
        target_bloggers = self._get_target_bloggers_for_account()
        self.log(f"🎯 账号 '{self.account_id}' 下待处理对标博主数: {len(target_bloggers)}")

        stats: Dict[str, Any] = {
            "account_id": self.account_id,
            "bloggers_processed": len(target_bloggers),
            "details_fetched": 0,
            "summaries_filled": 0,
            "cached_hits": 0,
            "backfilled": 0,
        }

        if not target_bloggers:
            self.log("ℹ️ 当前账号下没有需要同步或绑定的博主，跳过。")
            self.log("🎉 得到协议同步全部完成！")
            return stats

        with BijiAccountLock(self.account_id, log_func=self.log_func):
            try:
                with self._build_client(creds) as client:
                    topics_raw = self._list_topics_with_client(client)
                    self._refresh_remote_follow_count(client, topics_raw)
                    save_account_credentials(
                        self.account_id,
                        user_id=str(client.uid) if client.uid is not None else None,
                        status="LOGGED_IN",
                        db_path=self.db_path,
                    )
                    self.log(f"📚 获取到 {len(topics_raw)} 个云端知识库")

                    alias_to_topic: Dict[str, Dict[str, Any]] = {
                        str(t.get("id_alias") or "").strip(): t for t in topics_raw if t.get("id_alias")
                    }
                    id_to_topic: Dict[int, Dict[str, Any]] = {
                        int(t["id"]): t for t in topics_raw if t.get("id")
                    }

                    for idx, target_b in enumerate(target_bloggers, start=1):
                        b_id = int(target_b["id"])
                        b_name = target_b["name"] or ""
                        b_home_url = target_b.get("home_url") or ""
                        biji_url = target_b.get("biji_url") or ""
                        b_follow_id = target_b.get("biji_follow_id")
                        topic_id = target_b.get("biji_topic_id")
                        topic_alias = (target_b.get("biji_topic_alias") or "").strip()
                        topic_name = (target_b.get("biji_topic_name") or "").strip()

                        self.log(f"\n==================================================")
                        self.log(f"👤 [{idx}/{len(target_bloggers)}] 同步博主: 『{b_name}』 (ID: {b_id})")

                        # 1. 链接污染自愈校验（防止旧记录张冠李戴）
                        if biji_url:
                            try:
                                qs = urllib.parse.parse_qs(urllib.parse.urlparse(biji_url).query)
                                url_follow_name = qs.get("followName", [""])[0]
                                if (
                                    url_follow_name
                                    and b_name
                                    and not b_name.startswith(("待爬取", "未命名_"))
                                    and url_follow_name != b_name
                                    and b_name not in url_follow_name
                                    and url_follow_name not in b_name
                                ):
                                    self.log(
                                        f"  ⚠️ [链接污染自愈] 博主『{b_name}』的 biji_url 指向『{url_follow_name}』，清空并转寻路模式"
                                    )
                                    biji_url = ""
                                    b_follow_id = None
                                    conn = sqlite3.connect(self.db_path, timeout=15.0)
                                    conn.execute(
                                        "UPDATE bloggers SET biji_url = NULL, biji_follow_id = NULL WHERE id = ?;",
                                        (b_id,),
                                    )
                                    conn.commit()
                                    conn.close()
                            except Exception:
                                pass

                        # 2. 解析 topic_id / topic_alias / follow_id（直连或协议寻路）
                        if not topic_id and topic_alias and topic_alias in alias_to_topic:
                            topic_id = int(alias_to_topic[topic_alias]["id"])
                            if not topic_name:
                                topic_name = str(alias_to_topic[topic_alias].get("name") or "")
                        elif topic_id and not topic_alias and int(topic_id) in id_to_topic:
                            topic_alias = str(id_to_topic[int(topic_id)].get("id_alias") or "")

                        if b_follow_id and topic_id:
                            self.log(f"  ⚡ [协议直连] topic_id={topic_id} ({topic_alias}) | follow_id={b_follow_id}")
                            conn = sqlite3.connect(self.db_path, timeout=15.0)
                            conn.execute(
                                "UPDATE bloggers SET biji_topic_id = ? WHERE id = ? AND (biji_topic_id IS NULL OR biji_topic_id = 0);",
                                (int(topic_id), b_id),
                            )
                            conn.commit()
                            conn.close()
                        else:
                            self.log(f"  🔍 [协议寻路] 博主『{b_name}』缺少完整绑定，遍历知识库匹配...")
                            matched_follow = False
                            for t in topics_raw:
                                t_id = int(t["id"])
                                t_alias = str(t.get("id_alias") or "").strip()
                                t_name = str(t.get("name") or t_alias).strip()
                                follows = list(
                                    client.iter_follows(topic_id=t_id, topic_id_alias=t_alias, page_size=50, max_pages=10)
                                )
                                real_name, matched_fid, reason = self._match_follow_item(follows, b_home_url, b_name)
                                if matched_fid and real_name:
                                    topic_id = t_id
                                    topic_alias = t_alias
                                    topic_name = t_name
                                    b_follow_id = matched_fid
                                    biji_url = (
                                        f"https://www.biji.com/subject/{t_alias}/DEFAULT"
                                        f"?followId={matched_fid}&followName={urllib.parse.quote(real_name)}"
                                    )
                                    self.log(f"  ✅ [寻路匹配成功] ({reason}) 知识库『{t_name}』 -> 『{real_name}』 (ID: {matched_fid})")
                                    self._save_biji_binding_to_db(
                                        blogger_name=b_name,
                                        topic_id=topic_id,
                                        topic_alias=topic_alias,
                                        topic_name=topic_name,
                                        follow_id=matched_fid,
                                        biji_url=biji_url,
                                        home_url=b_home_url,
                                        real_name=real_name,
                                    )
                                    matched_follow = True
                                    break
                            if not matched_follow:
                                self.log(f"  ⚠️ 未在账号 '{self.account_id}' 的知识库中找到博主『{b_name}』，跳过。")
                                continue

                        # 3. 提取待转录视频与缺摘要作品清单
                        sync_targets = self._get_sync_targets_for_blogger(b_id)
                        total_need_tx = sum(1 for v in sync_targets.values() if v["need_transcript"])
                        total_summary_only = len(sync_targets) - total_need_tx
                        self.log(f"  📋 待转录视频数: {total_need_tx} | 仅缺 AI 摘要作品数: {total_summary_only}")
                        if not sync_targets:
                            self.log("  ℹ️ 当前无待转录或待补摘要作品，跳过作品拉取。")
                            continue

                        # 4. 自动翻页拉取作品：仅缺摘要直补，缺文案拉取详情
                        target_posts: List[Dict[str, Any]] = []
                        matched_all_nids = set()
                        matched_tx_nids = set()
                        seen_post_ids = set()
                        scanned_posts = 0

                        for post in client.iter_follow_posts(
                            topic_id=int(topic_id),
                            follow_id=int(b_follow_id),
                            page_size=50,
                            max_pages=max_pages,
                        ):
                            scanned_posts += 1
                            p_id_str = str(post.get("post_id_str") or post.get("post_id") or "").strip()
                            if not p_id_str or p_id_str in seen_post_ids:
                                continue
                            seen_post_ids.add(p_id_str)

                            p_url = post.get("post_url") or ""
                            p_title = post.get("post_name") or post.get("post_title") or ""
                            aweme_id = extract_video_id_from_url(p_url)

                            matched_nid = None
                            if aweme_id and aweme_id in sync_targets:
                                matched_nid = aweme_id
                            elif p_id_str in sync_targets:
                                matched_nid = p_id_str
                            else:
                                for p_nid, p_info in sync_targets.items():
                                    clean_t = p_info["title"].rstrip(".").rstrip("…").strip()
                                    if clean_t and len(clean_t) >= 4 and (clean_t in p_title or p_title in clean_t):
                                        matched_nid = p_nid
                                        break

                            if matched_nid and matched_nid not in matched_all_nids:
                                matched_all_nids.add(matched_nid)
                                t_info = sync_targets[matched_nid]
                                if not t_info["need_transcript"] and t_info["need_summary"]:
                                    if self._save_summary_only_to_db(matched_nid, post, topic_alias=topic_alias):
                                        stats["summaries_filled"] += 1
                                        self.log(f"  ✨ [免详查直补摘要] {matched_nid} | 『{p_title[:36]}』")
                                elif t_info["need_transcript"]:
                                    if len(target_posts) < max_posts_per_blogger:
                                        matched_tx_nids.add(matched_nid)
                                        target_posts.append(post)
                                        self.log(f"  🎯 [匹配待转录] {matched_nid} | 『{p_title[:40]}』")

                            matched_summary_only = len(matched_all_nids) - len(matched_tx_nids)
                            tx_done = (len(matched_tx_nids) >= total_need_tx) or (len(target_posts) >= max_posts_per_blogger)
                            sum_done = matched_summary_only >= total_summary_only
                            if len(matched_all_nids) >= len(sync_targets) or (tx_done and sum_done):
                                break

                        self.log(
                            f"  📊 翻页扫描 {scanned_posts} 条得到作品，命中待转录 {len(target_posts)} 条 / 已直补摘要 {stats['summaries_filled']} 条"
                        )

                        # 5. 增量判断 + 拉取含逐字稿的作品详情
                        for post in target_posts[:max_posts_per_blogger]:
                            p_id_str = str(post.get("post_id_str") or post.get("post_id") or "").strip()
                            p_title = post.get("post_name") or post.get("post_title") or ""
                            remote_ut = int(post.get("post_update_time") or 0)

                            if self._is_transcript_up_to_date(p_id_str, remote_ut):
                                self.log(f"  ⏭️ [命中本地缓存] {p_id_str} 已有最新逐字稿，等待回填。")
                                stats["cached_hits"] += 1
                                continue

                            self.log(f"  📄 [拉取逐字稿详情] {p_id_str} | 『{p_title[:36]}』")
                            detail_raw = client.get_post_detail(
                                p_id_str,
                                topic_id=int(topic_id),
                                topic_id_alias=topic_alias,
                                load_media_text=True,
                                return_raw=True,
                            )
                            c_obj = (detail_raw or {}).get("c") or {}
                            media_text = str(c_obj.get("post_media_text") or "").strip()
                            has_sum = bool(str(c_obj.get("post_summary") or c_obj.get("post_cleaned_summary") or "").strip())
                            if media_text:
                                self._save_transcript_to_db(detail_raw, blogger_name=b_name, topic_alias=topic_alias)
                                stats["details_fetched"] += 1
                                self.log(f"     ✅ 逐字稿入库成功 ({len(media_text)} 字)")
                            elif has_sum:
                                self._save_transcript_to_db(detail_raw, blogger_name=b_name, topic_alias=topic_alias)
                                self.log(f"     ⚠️ 作品『{p_title[:30]}』逐字稿尚为空，已先暂存 AI 摘要并保留原视频链接待下次补抓。")
                            else:
                                self.log(f"     ⏳ 作品『{p_title[:30]}』云端逐字稿尚为空，留待下次同步补抓。")
            except BijiAuthError:
                save_account_credentials(self.account_id, status="NEED_LOGIN", db_path=self.db_path)
                raise

        self.log("\n🔄 正在触发得到文案向主数据库 (blogger_notes) 的回写匹配...")
        stats["backfilled"] = backfill_transcripts(self.db_path)
        self.log("🎉 得到协议同步全部完成！")
        return stats


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Get 笔记 (biji.com) 纯协议同步与管理工具")
    parser.add_argument("--account", default="all", help="得到账号 ID，默认 all 遍历全部有博主的账号")
    parser.add_argument("--max-posts", type=int, default=20, help="单博主单次最大补抓详情数")
    parser.add_argument("--max-pages", type=int, default=5, help="单博主作品列表最多翻页数")
    parser.add_argument("--verify", metavar="ACCOUNT_ID", help="验证指定账号凭证连通性")
    parser.add_argument("--extract-from-browser", metavar="ACCOUNT_ID", help="从本地浏览器沙箱提取凭证入库")
    parser.add_argument("--list-topics", metavar="ACCOUNT_ID", help="列出指定账号的远端知识库")
    args = parser.parse_args()

    try:
        if args.extract_from_browser:
            res = extract_credentials_from_browser_session(args.extract_from_browser, headless=True)
            safe_res = {
                "ok": bool(res.get("ok")),
                "account_id": args.extract_from_browser,
                "has_refresh_token": bool(res.get("has_refresh_token")),
                "has_access_token": bool(res.get("has_access_token")),
                "device_id": res.get("device_id") or "",
                "nickname": res.get("nickname") or "",
            }
            print("提取结果:", safe_res)
            return 0 if safe_res["ok"] else 1

        if args.verify:
            engine = BijiProtocolEngine(account_id=args.verify)
            res = engine.verify_account()
            print("验证通过:", res)
            return 0

        if args.list_topics:
            engine = BijiProtocolEngine(account_id=args.list_topics)
            topics = engine.list_topics()
            print(f"知识库共 {len(topics)} 个:")
            for t in topics:
                print(f"  - id={t['id']} alias={t['alias']} name={t['name']} follows={t['follow_count']}")
            return 0

        engine = BijiProtocolEngine(account_id=args.account)
        engine.run_sync(max_posts_per_blogger=args.max_posts, max_pages=args.max_pages)
        return 0
    except (BijiAuthError, BijiRateLimitError, BijiAPIError) as e:
        print(f"❌ [得到协议错误]: {e}")
        return 1
    except Exception as e:
        print(f"❌ [得到协议运行异常]: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(_cli_main())

