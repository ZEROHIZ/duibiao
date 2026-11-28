"""
Get 笔记多账号配额统计与顺序自动分流服务 (`web/backend/services/biji_quota.py`)

核心职责：
1. 统计每个得到账号的本地已绑博主数 (`local_count`) 与云端校准关注数 (`remote_follow_count`)，
   取 `max(local_count, remote_follow_count)` 计算有效占用与剩余席位（默认每号上限 30 个）。
2. 实现「按顺序填满 (`account_01 -> account_02 -> ...`)」的自动分流路由 `resolve_target_biji_account()`：
   - 先从已就绪账号中依次选出第一个未满账号；
   - 全池已满或暂无已就绪账号时返回明确状态，支撑先存本地并标记 `pending_upload`。
3. 严格按目标账号隔离知识库映射 `resolve_topic_for_account()`，彻底杜绝跨账号同名知识库或旧库 `alias` 串号。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_MAX_BLOGGERS_PER_ACCOUNT = 30

try:
    from biji_protocol import mask_secret
except ImportError:
    def mask_secret(val: Optional[str]) -> str:
        if not val:
            return ""
        s = str(val).strip()
        if not s:
            return ""
        return "***" if len(s) <= 12 else f"{s[:8]}...{s[-4:]}"


def ensure_biji_quota_columns(conn: sqlite3.Connection) -> None:
    """轻量幂等确保配额与上传状态相关列已存在，避免老库读写报错。"""
    acc_cols = {r[1] for r in conn.execute("PRAGMA table_info(biji_browser_accounts);").fetchall()}
    if acc_cols:
        for col_name, col_def in (
            ("alias_name", "TEXT"),
            ("refresh_token", "TEXT DEFAULT ''"),
            ("access_token", "TEXT DEFAULT ''"),
            ("device_id", "TEXT DEFAULT ''"),
            ("token_expire_at", "INTEGER DEFAULT 0"),
            ("refresh_token_expire_at", "INTEGER DEFAULT 0"),
            ("proxy_url", "TEXT DEFAULT ''"),
            ("credential_updated_at", "TEXT DEFAULT ''"),
            ("max_bloggers", f"INTEGER DEFAULT {DEFAULT_MAX_BLOGGERS_PER_ACCOUNT}"),
            ("remote_follow_count", "INTEGER DEFAULT 0"),
            ("remote_count_updated_at", "TEXT DEFAULT ''"),
        ):
            if col_name not in acc_cols:
                try:
                    conn.execute(f"ALTER TABLE biji_browser_accounts ADD COLUMN {col_name} {col_def};")
                except sqlite3.OperationalError:
                    pass

    b_cols = {r[1] for r in conn.execute("PRAGMA table_info(bloggers);").fetchall()}
    if b_cols:
        for col_name, col_def in (
            ("biji_browser_id", "TEXT DEFAULT 'account_01'"),
            ("biji_topic_id", "INTEGER"),
            ("biji_topic_alias", "TEXT"),
            ("biji_topic_name", "TEXT"),
            ("biji_follow_id", "INTEGER"),
            ("biji_url", "TEXT"),
            ("biji_sync_status", "TEXT DEFAULT ''"),
            ("biji_sync_error", "TEXT DEFAULT ''"),
        ):
            if col_name not in b_cols:
                try:
                    conn.execute(f"ALTER TABLE bloggers ADD COLUMN {col_name} {col_def};")
                except sqlite3.OperationalError:
                    pass


def get_biji_accounts_with_quota(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """
    获取按 `account_id ASC` 排序的得到账号池与实时配额占用。
    每条均脱敏凭证字段，并附带 `local_count / remote_follow_count / max_bloggers / used_count / remaining / is_ready / is_full`。
    """
    ensure_biji_quota_columns(conn)
    sql = """
        SELECT account_id, nickname, alias_name, user_id, status, last_login_at,
               refresh_token, access_token, device_id, token_expire_at,
               refresh_token_expire_at, proxy_url, credential_updated_at,
               max_bloggers, remote_follow_count, remote_count_updated_at
        FROM biji_browser_accounts
        ORDER BY account_id ASC;
    """
    rows = conn.execute(sql).fetchall()
    if not rows:
        conn.execute(
            """
            INSERT INTO biji_browser_accounts (account_id, nickname, alias_name, status, max_bloggers)
            VALUES ('account_01', '默认账号', '得到账号_01', 'NEW', ?);
            """,
            (DEFAULT_MAX_BLOGGERS_PER_ACCOUNT,),
        )
        conn.commit()
        rows = conn.execute(sql).fetchall()

    # 仅统计已绑定/正在绑定至得到的博主，排除待上传与仅本地监控项
    count_rows = conn.execute(
        """
        SELECT biji_browser_id, COUNT(*) AS cnt
        FROM bloggers
        WHERE COALESCE(biji_browser_id, '') != ''
          AND COALESCE(biji_sync_status, '') NOT IN ('pending_upload', 'skipped')
          AND (
              biji_follow_id IS NOT NULL
              OR COALESCE(biji_url, '') != ''
              OR COALESCE(biji_topic_alias, '') != ''
              OR COALESCE(biji_topic_name, '') != ''
              OR COALESCE(biji_sync_status, '') IN ('synced', 'syncing')
          )
        GROUP BY biji_browser_id;
        """
    ).fetchall()
    local_counts: Dict[str, int] = {str(r[0]): int(r[1] or 0) for r in count_rows if r and r[0]}

    accounts: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        acc_id = str(d.get("account_id") or "")
        rt = (d.pop("refresh_token", None) or "").strip()
        at = (d.pop("access_token", None) or "").strip()
        has_cred = bool(rt or at)
        status_str = str(d.get("status") or "NEW").strip()

        local_cnt = int(local_counts.get(acc_id, 0))
        remote_cnt = max(0, int(d.get("remote_follow_count") or 0))
        raw_max = int(d.get("max_bloggers") or DEFAULT_MAX_BLOGGERS_PER_ACCOUNT)
        max_bloggers = max(1, raw_max) if raw_max > 0 else DEFAULT_MAX_BLOGGERS_PER_ACCOUNT
        used_count = max(local_cnt, remote_cnt)
        remaining = max(0, max_bloggers - used_count)
        is_ready = bool(has_cred or status_str == "LOGGED_IN")
        is_full = used_count >= max_bloggers

        d["has_credentials"] = has_cred
        d["has_refresh_token"] = bool(rt)
        d["refresh_token_preview"] = mask_secret(rt) if rt else (mask_secret(at) if at else "")
        d["device_id"] = d.get("device_id") or ""
        d["proxy_url"] = d.get("proxy_url") or ""
        d["user_id"] = d.get("user_id") or ""
        d["token_expire_at"] = int(d.get("token_expire_at") or 0)
        d["refresh_token_expire_at"] = int(d.get("refresh_token_expire_at") or 0)
        d["credential_updated_at"] = d.get("credential_updated_at") or ""
        d["remote_count_updated_at"] = d.get("remote_count_updated_at") or ""
        d["local_count"] = local_cnt
        d["remote_follow_count"] = remote_cnt
        d["max_bloggers"] = max_bloggers
        d["used_count"] = used_count
        d["remaining"] = remaining
        d["is_ready"] = is_ready
        d["is_full"] = is_full
        accounts.append(d)

    return accounts


def _normalize_explicit_account_key(raw_account: str, accounts: List[Dict[str, Any]]) -> str:
    clean = (raw_account or "").strip()
    if not clean:
        return ""
    if clean.isdigit():
        return f"account_{int(clean):02d}"
    if clean.lower().startswith("account_"):
        num_part = clean.lower().replace("account_", "")
        if num_part.isdigit():
            return f"account_{int(num_part):02d}"
        return clean
    for acc in accounts:
        if clean in (acc.get("account_id"), acc.get("alias_name"), acc.get("nickname")):
            return str(acc["account_id"])
    return clean


def resolve_target_biji_account(
    conn: sqlite3.Connection,
    requested_account: Optional[str],
    exclude_accounts: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    解析目标得到账号（按顺序填满策略）：
    - requested_account 为 None / "" / "auto" / "自动" 时：按 account_id ASC 选第一个 `is_ready and not is_full` 的账号；
    - 显式指定账号时：检查是否已满，若未满则允许路由至该账号（尊重用户指定）。
    返回: {mode, status: ok|all_full|no_ready_account|selected_full|not_found, account_id, account, reason}
    """
    accounts = get_biji_accounts_with_quota(conn)
    excluded = set(exclude_accounts or ())
    raw = (requested_account or "").strip()

    if not raw or raw.lower() in ("auto", "自动", "default"):
        candidates = [a for a in accounts if a["account_id"] not in excluded]
        ready_candidates = [a for a in candidates if a["is_ready"]]
        available = [a for a in ready_candidates if not a["is_full"]]
        if available:
            chosen = available[0]
            return {
                "mode": "auto",
                "status": "ok",
                "account_id": chosen["account_id"],
                "account": chosen,
                "reason": "",
            }
        if ready_candidates:
            return {
                "mode": "auto",
                "status": "all_full",
                "account_id": "",
                "account": None,
                "reason": "所有已登录得到账号均已达单号 30 个对标上限，请新增并登录新得到账号后一键补传。",
            }
        return {
            "mode": "auto",
            "status": "no_ready_account",
            "account_id": "",
            "account": None,
            "reason": "暂无已配置凭证或已登录的得到账号，请先配置凭证或新增得到账号。",
        }

    target_id = _normalize_explicit_account_key(raw, accounts)
    matched = next((a for a in accounts if a["account_id"] == target_id), None)
    if not matched:
        return {
            "mode": "explicit",
            "status": "not_found",
            "account_id": "",
            "account": None,
            "reason": f"未找到指定的得到账号 '{target_id}'。",
        }
    if matched["account_id"] in excluded or matched["is_full"]:
        alias_disp = matched.get("alias_name") or matched["account_id"]
        return {
            "mode": "explicit",
            "status": "selected_full",
            "account_id": matched["account_id"],
            "account": matched,
            "reason": f"得到账号「{alias_disp}」已达上限 ({matched['used_count']}/{matched['max_bloggers']})，请切换或新增得到账号。",
        }
    return {
        "mode": "explicit",
        "status": "ok",
        "account_id": matched["account_id"],
        "account": matched,
        "reason": "",
    }


def resolve_topic_for_account(
    conn: sqlite3.Connection,
    account_id: str,
    raw_topic: str,
    explicit_topic_name: str = "",
) -> Tuple[str, str]:
    """
    严格按目标账号隔离解析知识库 `(biji_topic_alias, biji_topic_name)`：
    1. 仅在 `biji_browser_id = account_id` 下查找已有 alias/name，杜绝跨账号同名库串用旧 alias；
    2. 若传入的是另一账号的 8 位 alias，则先反查出其中文知识库名，再回到目标账号按名匹配，未找到则返回 `("new", 中文名)` 触发自动建同名库。
    """
    clean_raw = (raw_topic or "").strip()
    clean_explicit = (explicit_topic_name or "").strip()

    if not clean_raw and not clean_explicit:
        return "", ""

    if clean_raw == "new":
        return "new", (clean_explicit or "默认知识库")

    lookup_val = clean_raw or clean_explicit

    # 1. 目标账号下精确匹配 alias
    row_alias = conn.execute(
        """
        SELECT DISTINCT biji_topic_alias, biji_topic_name
        FROM bloggers
        WHERE biji_browser_id = ?
          AND biji_topic_alias = ?
          AND COALESCE(biji_topic_alias, '') NOT IN ('', 'new')
        LIMIT 1;
        """,
        (account_id, lookup_val),
    ).fetchone()
    if row_alias:
        return str(row_alias["biji_topic_alias"]), str(row_alias["biji_topic_name"] or lookup_val)

    # 2. 目标账号下精确匹配知识库中文名
    name_to_find = clean_explicit or lookup_val
    row_name = conn.execute(
        """
        SELECT DISTINCT biji_topic_alias, biji_topic_name
        FROM bloggers
        WHERE biji_browser_id = ?
          AND biji_topic_name = ?
          AND COALESCE(biji_topic_alias, '') NOT IN ('', 'new')
        LIMIT 1;
        """,
        (account_id, name_to_find),
    ).fetchone()
    if row_name:
        return str(row_name["biji_topic_alias"]), str(row_name["biji_topic_name"] or name_to_find)

    # 3. 若传入的是 8 位 alias（可能属于旧账号，例如 account_01 切到 account_02 时），先反查其中文名并转成目标账号同名建库
    is_alias_code = len(lookup_val) == 8 and lookup_val.isalnum() and not any("\u4e00" <= ch <= "\u9fff" for ch in lookup_val)
    if is_alias_code:
        other_row = conn.execute(
            """
            SELECT biji_topic_name
            FROM bloggers
            WHERE biji_topic_alias = ? AND COALESCE(biji_topic_name, '') != ''
            LIMIT 1;
            """,
            (lookup_val,),
        ).fetchone()
        if other_row and (other_row["biji_topic_name"] or "").strip():
            resolved_name = str(other_row["biji_topic_name"]).strip()
            same_acc_row = conn.execute(
                """
                SELECT DISTINCT biji_topic_alias, biji_topic_name
                FROM bloggers
                WHERE biji_browser_id = ?
                  AND biji_topic_name = ?
                  AND COALESCE(biji_topic_alias, '') NOT IN ('', 'new')
                LIMIT 1;
                """,
                (account_id, resolved_name),
            ).fetchone()
            if same_acc_row:
                return str(same_acc_row["biji_topic_alias"]), str(same_acc_row["biji_topic_name"])
            return "new", resolved_name
        return lookup_val, (clean_explicit or lookup_val)

    # 4. 目标账号尚无该中文名称的知识库 -> 触发在该账号自动建同名库
    return "new", (clean_explicit or lookup_val)

