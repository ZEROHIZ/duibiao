"""
web/backend/services/recommender.py
核心职责：双源情报（对标博主 / X 海外情报）统一推荐算法引擎与两级自动化拆母题流水线（全网热点仅作选题参考，不进入早报推荐）。
主要功能：
1. 维护全局与按大类完全隔离的独立配置（每类目独立的对标/X 权重、加权/屏蔽词、黑马倍率、新鲜度窗口、时间衰减半衰期、L1/L2 自动拆解配额）。
2. 在双源打分中统一应用指数时间衰减模型（half_life_days），保证新内容平滑优先且常青对标不被硬截断误杀。
3. 基于 content_domain_cache 与 recommendation_feedback 构建偏好画像，输出按类目隔离的推荐流。
4. 提供单条一键拆解（文本两轮拆母题+细节 / 视频先拉片再连拆母题+细节）及后台低频自动托管守护线程。
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.motif_rules_store import get_motif_rules
    from web.backend.services.story_ai import organize_material_with_ai, resolve_engine
    from web.backend.services.studio_taxonomy import list_domains, resolve_domain_pack, resolve_domain_track
    from web.backend.services.task_logger import create_task_run, finish_task_run
except ImportError:
    from database import get_db_connection, init_db
    from services.motif_rules_store import get_motif_rules
    from services.story_ai import organize_material_with_ai, resolve_engine
    from services.studio_taxonomy import list_domains, resolve_domain_pack, resolve_domain_track
    from services.task_logger import create_task_run, finish_task_run

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")

_auto_lock = threading.Lock()
_monitor_started = False

DEFAULT_DOMAIN_CONFIGS: Dict[str, Dict[str, Any]] = {
    "story": {
        "enabled": True,
        "weight_benchmark": 100,
        "weight_trending": 0,
        "weight_x": 0,
        "boost_keywords": [],
        "block_keywords": [],
        "min_viral_multiple": 1.2,
        "freshness_days": 7,
        "half_life_days": 7,
        "auto_text_ingest_enabled": True,
        "auto_text_daily_limit": 3,
        "auto_video_extract_enabled": False,
        "auto_video_daily_limit": 2,
        "bound_blogger_ids": [],
        "bound_x_list_ids": [],
        "default_topic_account_id": 0,
    },
    "business": {
        "enabled": True,
        "weight_benchmark": 60,
        "weight_trending": 0,
        "weight_x": 40,
        "boost_keywords": [],
        "block_keywords": [],
        "min_viral_multiple": 1.2,
        "freshness_days": 30,
        "half_life_days": 10,
        "auto_text_ingest_enabled": True,
        "auto_text_daily_limit": 3,
        "auto_video_extract_enabled": False,
        "auto_video_daily_limit": 1,
        "bound_blogger_ids": [],
        "bound_x_list_ids": [],
        "default_topic_account_id": 0,
    },
    "knowledge": {
        "enabled": True,
        "weight_benchmark": 20,
        "weight_trending": 0,
        "weight_x": 80,
        "boost_keywords": [],
        "block_keywords": [],
        "min_viral_multiple": 1.2,
        "freshness_days": 14,
        "half_life_days": 7,
        "auto_text_ingest_enabled": True,
        "auto_text_daily_limit": 5,
        "auto_video_extract_enabled": False,
        "auto_video_daily_limit": 1,
        "bound_blogger_ids": [],
        "bound_x_list_ids": [],
        "default_topic_account_id": 0,
    },
    "commentary": {
        "enabled": True,
        "weight_benchmark": 40,
        "weight_trending": 0,
        "weight_x": 60,
        "boost_keywords": [],
        "block_keywords": [],
        "min_viral_multiple": 1.2,
        "freshness_days": 30,
        "half_life_days": 4,
        "auto_text_ingest_enabled": True,
        "auto_text_daily_limit": 3,
        "auto_video_extract_enabled": False,
        "auto_video_daily_limit": 1,
        "bound_blogger_ids": [],
        "bound_x_list_ids": [],
        "default_topic_account_id": 0,
    },
}


def _default_domain_config(domain_id: str, track: str = "talk") -> Dict[str, Any]:
    dom = (domain_id or "story").strip().lower()
    if dom in DEFAULT_DOMAIN_CONFIGS:
        return copy.deepcopy(DEFAULT_DOMAIN_CONFIGS[dom])
    t = (track or "").strip().lower()
    if t == "story" or dom == "story":
        return {
            "enabled": True,
            "weight_benchmark": 100,
            "weight_trending": 0,
            "weight_x": 0,
            "boost_keywords": [],
            "block_keywords": [],
            "min_viral_multiple": 1.2,
            "freshness_days": 7,
            "half_life_days": 7,
            "auto_text_ingest_enabled": True,
            "auto_text_daily_limit": 3,
            "auto_video_extract_enabled": False,
            "auto_video_daily_limit": 2,
            "bound_blogger_ids": [],
            "bound_x_list_ids": [],
            "default_topic_account_id": 0,
        }
    return {
        "enabled": True,
        "weight_benchmark": 40,
        "weight_trending": 0,
        "weight_x": 60,
        "boost_keywords": [],
        "block_keywords": [],
        "min_viral_multiple": 1.2,
        "freshness_days": 14,
        "half_life_days": 7,
        "auto_text_ingest_enabled": True,
        "auto_text_daily_limit": 3,
        "auto_video_extract_enabled": False,
        "auto_video_daily_limit": 1,
        "bound_blogger_ids": [],
        "bound_x_list_ids": [],
        "default_topic_account_id": 0,
    }


DEFAULT_REC_CONFIG: Dict[str, Any] = {
    "weight_benchmark": 50,
    "weight_trending": 0,
    "weight_x": 50,
    "focus_domains": ["story", "business", "knowledge", "commentary"],
    "boost_keywords": [],
    "block_keywords": [],
    "min_viral_multiple": 1.2,
    "freshness_days": 30,
    "half_life_days": 14,
    # 默认方案 A：低成本纯文本自动入库开启；视频拉片默认手动一键触发（Token 充足可随时开启全自动开关）
    "auto_text_ingest_enabled": True,
    "auto_text_daily_limit": 5,
    "auto_video_extract_enabled": False,
    "auto_video_daily_limit": 2,
    "auto_engine": "auto",
    "auto_model": "",
    "today_date": "",
    "today_text_count": 0,
    "today_video_count": 0,
    "last_auto_run_at": "",
    "last_auto_run_summary": "",
    "domain_configs": copy.deepcopy(DEFAULT_DOMAIN_CONFIGS),
}


def _load_app_cfg() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _normalize_kw_list(raw: Any) -> List[str]:
    if isinstance(raw, str):
        items = [x.strip() for x in re.split(r"[,，、;\n]+", raw) if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = []
    seen = set()
    out: List[str] = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _normalize_single_domain_config(domain_id: str, raw_dc: Any, track: str = "talk") -> Dict[str, Any]:
    dc = _default_domain_config(domain_id, track=track)
    if not isinstance(raw_dc, dict):
        return dc
    if "enabled" in raw_dc:
        dc["enabled"] = bool(raw_dc["enabled"])
    for k in ("weight_benchmark", "weight_trending", "weight_x"):
        if k in raw_dc:
            try:
                dc[k] = max(0, min(100, int(raw_dc[k])))
            except Exception:
                pass
    if "boost_keywords" in raw_dc:
        dc["boost_keywords"] = _normalize_kw_list(raw_dc["boost_keywords"])
    if "block_keywords" in raw_dc:
        dc["block_keywords"] = _normalize_kw_list(raw_dc["block_keywords"])
    if "min_viral_multiple" in raw_dc:
        try:
            dc["min_viral_multiple"] = max(0.0, min(10.0, float(raw_dc["min_viral_multiple"])))
        except Exception:
            pass
    if "freshness_days" in raw_dc:
        try:
            dc["freshness_days"] = max(0, min(365, int(raw_dc["freshness_days"])))
        except Exception:
            pass
    if "half_life_days" in raw_dc:
        try:
            dc["half_life_days"] = max(1, min(180, int(round(float(raw_dc["half_life_days"])))))
        except Exception:
            pass
    for bkey in ("auto_text_ingest_enabled", "auto_video_extract_enabled"):
        if bkey in raw_dc:
            dc[bkey] = bool(raw_dc[bkey])
    if "auto_text_daily_limit" in raw_dc:
        try:
            dc["auto_text_daily_limit"] = max(0, min(30, int(raw_dc["auto_text_daily_limit"])))
        except Exception:
            pass
    if "auto_video_daily_limit" in raw_dc:
        try:
            dc["auto_video_daily_limit"] = max(0, min(15, int(raw_dc["auto_video_daily_limit"])))
        except Exception:
            pass
    if "bound_blogger_ids" in raw_dc and isinstance(raw_dc["bound_blogger_ids"], list):
        bids: List[int] = []
        seen_b = set()
        for v in raw_dc["bound_blogger_ids"]:
            try:
                iv = int(v)
                if iv > 0 and iv not in seen_b:
                    seen_b.add(iv)
                    bids.append(iv)
            except Exception:
                continue
        dc["bound_blogger_ids"] = bids
    if "bound_x_list_ids" in raw_dc and isinstance(raw_dc["bound_x_list_ids"], list):
        xids: List[str] = []
        seen_x = set()
        for v in raw_dc["bound_x_list_ids"]:
            sv = str(v or "").strip()
            if sv and sv not in seen_x:
                seen_x.add(sv)
                xids.append(sv)
        dc["bound_x_list_ids"] = xids
    if "default_topic_account_id" in raw_dc:
        try:
            dc["default_topic_account_id"] = max(0, int(raw_dc["default_topic_account_id"] or 0))
        except Exception:
            pass
    return dc


def _normalize_rec_config(raw: Any) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_REC_CONFIG)
    if isinstance(raw, dict):
        for k in ("weight_benchmark", "weight_trending", "weight_x"):
            if k in raw:
                try:
                    cfg[k] = max(0, min(100, int(raw[k])))
                except Exception:
                    pass
        if "focus_domains" in raw and isinstance(raw["focus_domains"], list):
            cfg["focus_domains"] = [str(x).strip().lower() for x in raw["focus_domains"] if str(x).strip()]
        if "boost_keywords" in raw:
            cfg["boost_keywords"] = _normalize_kw_list(raw["boost_keywords"])
        if "block_keywords" in raw:
            cfg["block_keywords"] = _normalize_kw_list(raw["block_keywords"])
        if "min_viral_multiple" in raw:
            try:
                cfg["min_viral_multiple"] = max(0.0, min(10.0, float(raw["min_viral_multiple"])))
            except Exception:
                pass
        if "freshness_days" in raw:
            try:
                cfg["freshness_days"] = max(0, min(365, int(raw["freshness_days"])))
            except Exception:
                pass
        if "half_life_days" in raw:
            try:
                cfg["half_life_days"] = max(1, min(180, int(round(float(raw["half_life_days"])))))
            except Exception:
                pass
        for bkey in ("auto_text_ingest_enabled", "auto_video_extract_enabled"):
            if bkey in raw:
                cfg[bkey] = bool(raw[bkey])
        if "auto_text_daily_limit" in raw:
            try:
                cfg["auto_text_daily_limit"] = max(0, min(30, int(raw["auto_text_daily_limit"])))
            except Exception:
                pass
        if "auto_video_daily_limit" in raw:
            try:
                cfg["auto_video_daily_limit"] = max(0, min(15, int(raw["auto_video_daily_limit"])))
            except Exception:
                pass
        for skey in ("auto_engine", "auto_model", "today_date", "last_auto_run_at", "last_auto_run_summary"):
            if skey in raw and raw[skey] is not None:
                cfg[skey] = str(raw[skey]).strip()
        for ckey in ("today_text_count", "today_video_count"):
            if ckey in raw:
                try:
                    cfg[ckey] = max(0, int(raw[ckey]))
                except Exception:
                    pass

        raw_dcs = raw.get("domain_configs")
        if isinstance(raw_dcs, dict):
            normalized_dcs: Dict[str, Dict[str, Any]] = {}
            for dom_id in DEFAULT_DOMAIN_CONFIGS:
                normalized_dcs[dom_id] = _normalize_single_domain_config(dom_id, raw_dcs.get(dom_id))
            for dom_id, custom_dc in raw_dcs.items():
                dk = str(dom_id or "").strip().lower()
                if dk and dk not in normalized_dcs and isinstance(custom_dc, dict):
                    normalized_dcs[dk] = _normalize_single_domain_config(dk, custom_dc)
            cfg["domain_configs"] = normalized_dcs
            cfg["focus_domains"] = [dk for dk, dv in normalized_dcs.items() if dv.get("enabled", True)]

    today_str = datetime.now().strftime("%Y-%m-%d")
    if cfg.get("today_date") != today_str:
        cfg["today_date"] = today_str
        cfg["today_text_count"] = 0
        cfg["today_video_count"] = 0
    return cfg


def get_domain_effective_config(cfg: Dict[str, Any], domain_id: str, track: str = "talk") -> Dict[str, Any]:
    """合并全局参数与指定大类的独立配置，返回该大类当期打分/拆解使用的有效配置。"""
    dom = (domain_id or "").strip().lower()
    if not dom:
        return dict(cfg)
    dcs = cfg.get("domain_configs") if isinstance(cfg.get("domain_configs"), dict) else {}
    dc = _normalize_single_domain_config(dom, dcs.get(dom), track=track)
    return {
        **cfg,
        **dc,
        "active_domain": dom,
    }


def sync_domain_enabled_to_rec_config(
    conn: sqlite3.Connection,
    domain_id: str,
    enabled: bool,
    track: str = "talk",
) -> Dict[str, Any]:
    """在赛道管理弹窗新建/修改/启停赛道后，同步刷新 recommendation_config 中对应键位。"""
    dom = (domain_id or "").strip().lower()
    if not dom:
        return get_rec_config(conn)
    cur = get_rec_config(conn)
    dcs = dict(cur.get("domain_configs") or {})
    base_dc = dcs.get(dom) or _default_domain_config(dom, track=track)
    base_dc["enabled"] = bool(enabled)
    dcs[dom] = _normalize_single_domain_config(dom, base_dc, track=track)
    cur["domain_configs"] = dcs
    cur["focus_domains"] = [dk for dk, dv in dcs.items() if dv.get("enabled", True)]
    normalized = _normalize_rec_config(cur)
    conn.execute(
        """
        INSERT INTO recommendation_config (id, config_json, updated_at)
        VALUES (1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json, updated_at = CURRENT_TIMESTAMP
        """,
        (json.dumps(normalized, ensure_ascii=False),),
    )
    conn.commit()
    return normalized


def remove_domain_from_rec_config(conn: sqlite3.Connection, domain_id: str) -> Dict[str, Any]:
    """在删除自定义赛道后，同步从 recommendation_config 移除其孤儿键位。"""
    dom = (domain_id or "").strip().lower()
    cur = get_rec_config(conn)
    if not dom:
        return cur
    dcs = dict(cur.get("domain_configs") or {})
    dcs.pop(dom, None)
    cur["domain_configs"] = dcs
    cur["focus_domains"] = [dk for dk, dv in dcs.items() if dv.get("enabled", True)]
    normalized = _normalize_rec_config(cur)
    conn.execute(
        """
        INSERT INTO recommendation_config (id, config_json, updated_at)
        VALUES (1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json, updated_at = CURRENT_TIMESTAMP
        """,
        (json.dumps(normalized, ensure_ascii=False),),
    )
    conn.commit()
    return normalized


def get_rec_config(conn: sqlite3.Connection) -> Dict[str, Any]:
    row = conn.execute("SELECT config_json FROM recommendation_config WHERE id = 1").fetchone()
    if not row:
        cfg = _normalize_rec_config({})
        conn.execute(
            "INSERT OR IGNORE INTO recommendation_config (id, config_json) VALUES (1, ?)",
            (json.dumps(cfg, ensure_ascii=False),),
        )
        conn.commit()
        return cfg
    return _normalize_rec_config(_safe_json_loads(row["config_json"], {}))


def save_rec_config(conn: sqlite3.Connection, updates: Dict[str, Any]) -> Dict[str, Any]:
    cur = get_rec_config(conn)
    upd = dict(updates or {})
    merged = copy.deepcopy(cur)

    # 支持单大类局部更新：{ "domain": "story", "domain_config": {...}, ...optional globals }
    target_dom = str(upd.pop("domain", "") or "").strip().lower()
    target_dc = upd.pop("domain_config", None)
    if target_dom and isinstance(target_dc, dict):
        dcs = dict(merged.get("domain_configs") or {})
        dom_track = resolve_domain_track(conn, target_dom)
        existing_dc = dcs.get(target_dom) or _default_domain_config(target_dom, track=dom_track)
        dcs[target_dom] = _normalize_single_domain_config(target_dom, {**existing_dc, **target_dc}, track=dom_track)
        merged["domain_configs"] = dcs
        merged["focus_domains"] = [dk for dk, dv in dcs.items() if dv.get("enabled", True)]
        if "enabled" in target_dc:
            try:
                conn.execute(
                    "UPDATE story_domains SET enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (1 if target_dc["enabled"] else 0, target_dom),
                )
            except Exception:
                pass

    if isinstance(upd.get("domain_configs"), dict):
        dcs = dict(merged.get("domain_configs") or {})
        for dk, dv in upd.pop("domain_configs").items():
            dk_norm = str(dk or "").strip().lower()
            if dk_norm and isinstance(dv, dict):
                base_dc = dcs.get(dk_norm) or _default_domain_config(dk_norm)
                dcs[dk_norm] = _normalize_single_domain_config(dk_norm, {**base_dc, **dv})
        merged["domain_configs"] = dcs

    merged.update(upd)
    normalized = _normalize_rec_config(merged)
    conn.execute(
        """
        INSERT INTO recommendation_config (id, config_json, updated_at)
        VALUES (1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json, updated_at = CURRENT_TIMESTAMP
        """,
        (json.dumps(normalized, ensure_ascii=False),),
    )
    conn.commit()
    return normalized


def _extract_x_photo_url(media_json_raw: Any) -> str:
    """从 x_tweets.media_json 提取首张静态图片 URL（严格跳过 .mp4 视频流，twimg 走代理）。"""
    items = _safe_json_loads(media_json_raw, []) if isinstance(media_json_raw, str) else (media_json_raw or [])
    if not isinstance(items, list):
        return ""
    chosen = ""
    for m in items:
        if not isinstance(m, dict):
            continue
        mtype = str(m.get("type") or "").strip().lower()
        cand = ""
        if mtype == "photo" or not mtype:
            cand = str(m.get("url") or m.get("media_url_https") or "").strip()
        if not cand:
            for alt_key in ("poster", "thumbnail", "preview_image_url"):
                alt_val = str(m.get(alt_key) or "").strip()
                if alt_val and ".mp4" not in alt_val.lower():
                    cand = alt_val
                    break
        if cand and ".mp4" not in cand.lower() and "/amplify_video/" not in cand.lower():
            chosen = cand
            break
    if not chosen:
        return ""
    try:
        host = (urlparse(chosen).hostname or "").lower()
        if host.endswith("twimg.com"):
            return f"/api/x-lists/media-proxy?url={quote(chosen, safe='')}"
    except Exception:
        pass
    return chosen


def _compute_time_decay(
    pub_dt: Optional[datetime],
    half_life_days: float,
    floor: float = 0.15,
    now_dt: Optional[datetime] = None,
) -> Tuple[float, float]:
    """平滑指数时间衰减：每经过 half_life_days 天分数乘 0.5，最低保底 floor，返回 (decay, age_days)。"""
    if not pub_dt:
        return 1.0, 0.0
    ref = now_dt or datetime.now()
    age_days = max(0.0, (ref - pub_dt).total_seconds() / 86400.0)
    hl = max(1.0, float(half_life_days or 14.0))
    decay = max(float(floor), 0.5 ** (age_days / hl))
    return round(decay, 4), round(age_days, 1)


def _parse_dt_any(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s[:19] if "T" not in fmt else s[:20], fmt)
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _char_bigrams(text: str) -> set:
    clean = re.sub(r"[\s\W_]+", "", str(text or "").lower())
    if len(clean) < 2:
        return set(clean)
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _build_preference_profile(conn: sqlite3.Connection) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT item_key, source_type, action, meta_json FROM recommendation_feedback ORDER BY created_at DESC LIMIT 600"
    ).fetchall()
    dismissed_keys: set = set()
    liked_keys: set = set()
    adopted_keys: set = set()
    blogger_scores: Dict[str, float] = {}
    domain_scores: Dict[str, float] = {}
    keyword_scores: Dict[str, float] = {}

    delta_map = {"like": 1.0, "adopt": 1.5, "dismiss": -1.3}

    for r in rows:
        key = str(r["item_key"] or "")
        act = str(r["action"] or "").lower()
        if act == "dismiss":
            dismissed_keys.add(key)
        elif act == "like":
            liked_keys.add(key)
        elif act == "adopt":
            adopted_keys.add(key)

        delta = delta_map.get(act, 0.0)
        if not delta:
            continue
        meta = _safe_json_loads(r["meta_json"], {})
        if not isinstance(meta, dict):
            continue

        bname = str(meta.get("blogger_name") or "").strip()
        if bname:
            blogger_scores[bname] = blogger_scores.get(bname, 0.0) + delta

        dom = str(meta.get("domain") or "").strip().lower()
        if dom:
            domain_scores[dom] = domain_scores.get(dom, 0.0) + delta

        raw_kws = meta.get("keywords") or []
        if isinstance(raw_kws, str):
            raw_kws = [x.strip() for x in re.split(r"[,，、\s]+", raw_kws) if x.strip()]
        for kw in raw_kws[:8]:
            k = str(kw).strip().lower()
            if len(k) >= 2:
                keyword_scores[k] = keyword_scores.get(k, 0.0) + delta

    top_boost_terms = [
        k for k, v in sorted(keyword_scores.items(), key=lambda x: -x[1]) if v > 0
    ][:12]
    top_muted_terms = [
        k for k, v in sorted(keyword_scores.items(), key=lambda x: x[1]) if v < 0
    ][:12]

    return {
        "dismissed_keys": dismissed_keys,
        "liked_keys": liked_keys,
        "adopted_keys": adopted_keys,
        "blogger_scores": blogger_scores,
        "domain_scores": domain_scores,
        "keyword_scores": keyword_scores,
        "top_boost_terms": top_boost_terms,
        "top_muted_terms": top_muted_terms,
        "feedback_total": len(rows),
    }


def _infer_domain(text: str, hint: str = "") -> str:
    combined = f"{hint} {text}".lower()
    if any(
        k in combined
        for k in (
            "ai",
            "agent",
            "mcp",
            "claude",
            "gpt",
            "grok",
            "gemini",
            "deepmind",
            "nano banana",
            "github",
            "prompt",
            "llm",
            "api",
            "提示词",
            "大模型",
            "模型",
            "抠图",
            "软件",
            "插件",
            "工具",
            "教程",
            "效率",
            "代码",
            "编程",
            "原理",
            "科普",
            "技巧",
            "极客",
        )
    ):
        return "knowledge"
    if any(
        k in combined
        for k in (
            "财经",
            "商业",
            "赚钱",
            "毛利",
            "门店",
            "品牌",
            "创业",
            "供应链",
            "融资",
            "公司",
            "股市",
            "投资",
            "老板",
            "gpu",
            "算力",
            "租金",
            "成本",
            "金价",
            "金饰",
            "暴涨",
            "暴跌",
            "股价",
            "试错",
            "回报",
        )
    ):
        return "business"
    if any(
        k in combined
        for k in (
            "故事",
            "情感",
            "婆媳",
            "婚姻",
            "母女",
            "父子",
            "拾光",
            "人间帧",
            "反转",
            "剧情",
            "漫剧",
            "家庭",
            "夫妻",
            "亲情",
            "爸爸",
            "妈妈",
            "善良",
        )
    ):
        return "story"
    if any(k in combined for k in ("吐槽", "锐评", "双标", "热搜", "奇葩", "社会民生", "代沟")):
        return "commentary"
    return ""


def _match_best_asset(text: str, domain: str, assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not assets or not text:
        return None
    target_bg = _char_bigrams(text[:240])
    if not target_bg:
        return None
    best = None
    best_score = 0.0
    for item in assets:
        if domain and item.get("domain") and item["domain"] != domain:
            continue
        cand_text = f"{item.get('title', '')} {' '.join(item.get('tags') or [])} {item.get('summary', '')}"
        cand_bg = _char_bigrams(cand_text)
        if not cand_bg:
            continue
        sim = len(target_bg & cand_bg) / max(1, min(len(target_bg), len(cand_bg)))
        if sim > best_score:
            best_score = sim
            best = item
    if best and best_score >= 0.18:
        return best
    return None


def _apply_keyword_and_pref_adjustments(
    text: str,
    domain: str,
    blogger_name: str,
    cfg: Dict[str, Any],
    pref: Dict[str, Any],
) -> Tuple[bool, float, List[str]]:
    lower_text = text.lower()
    for blk in cfg.get("block_keywords") or []:
        if blk.lower() in lower_text:
            return True, 0.0, []

    adj = 0.0
    reasons: List[str] = []

    focus_domains = cfg.get("focus_domains") or []
    if focus_domains:
        if domain in focus_domains:
            adj += 8.0
        elif domain:
            adj -= 10.0

    for kw in cfg.get("boost_keywords") or []:
        if kw.lower() in lower_text:
            adj += 12.0
            reasons.append(f"命中偏好词「{kw}」")

    if blogger_name and blogger_name in pref["blogger_scores"]:
        b_delta = max(-4.0, min(18.0, pref["blogger_scores"][blogger_name] * 6.0))
        adj += b_delta
        if b_delta >= 5:
            reasons.append("常采纳对标")

    if domain in pref["domain_scores"]:
        adj += max(-3.0, min(10.0, pref["domain_scores"][domain] * 3.0))

    kw_adj = 0.0
    for kw, sc in pref["keyword_scores"].items():
        if kw in lower_text:
            kw_adj += sc * 3.5
    adj += max(-8.0, min(15.0, kw_adj))
    return False, adj, reasons


def build_recommendations(
    conn: sqlite3.Connection,
    source: str = "all",
    limit: int = 30,
    domain: str = "",
    story_window_days: int = 0,
    include_trending: bool = False,
) -> Dict[str, Any]:
    """统一计算双源推荐流与今日可直接开拍组合（默认不纳入全网热点，全网热点仅作选题生成参考）。"""
    cfg = get_rec_config(conn)
    domain_filter = (domain or "").strip().lower()
    domain_track = resolve_domain_track(conn, domain_filter) if domain_filter else ""
    eff_cfg = get_domain_effective_config(cfg, domain_filter, track=domain_track) if domain_filter else dict(cfg)
    pref = _build_preference_profile(conn)
    domains_list = list_domains(conn, include_disabled=False)
    dom_name_map = {d["id"]: d["name"] for d in domains_list}

    cached_domains: Dict[str, str] = {}
    try:
        for cr in conn.execute("SELECT item_key, domain FROM content_domain_cache").fetchall():
            cached_domains[str(cr["item_key"])] = str(cr["domain"] or "").strip().lower()
    except Exception:
        cached_domains = {}

    # 已有框架与母题/素材索引
    fw_rows = conn.execute(
        "SELECT id, title, domain, drive_tag, source_note_id, core_engine, emotion_arc, usage_count FROM story_frameworks ORDER BY usage_count DESC, updated_at DESC"
    ).fetchall()
    extracted_note_fw: Dict[str, int] = {}
    frameworks_list: List[Dict[str, Any]] = []
    for r in fw_rows:
        d = dict(r)
        nid = str(d.get("source_note_id") or "").strip()
        if nid and nid not in extracted_note_fw:
            extracted_note_fw[nid] = int(d["id"])
        frameworks_list.append(
            {
                "id": int(d["id"]),
                "title": d["title"],
                "domain": d.get("domain") or "story",
                "drive_tag": d.get("drive_tag") or "",
                "core_engine": d.get("core_engine") or "",
                "emotion_arc": d.get("emotion_arc") or "",
                "tags": [d.get("drive_tag") or ""],
                "summary": d.get("core_engine") or "",
            }
        )

    mat_rows = conn.execute(
        "SELECT id, title, domain, drive_tag, asset_kind, tags_json, summary, source_info FROM story_materials ORDER BY updated_at DESC, id DESC"
    ).fetchall()
    motifs_list: List[Dict[str, Any]] = []
    ingested_markers: set = set()
    for r in mat_rows:
        d = dict(r)
        src_info = str(d.get("source_info") or "")
        for m in re.findall(r"#(?:NOTE|TREND|X)-([A-Za-z0-9_-]+)", src_info):
            ingested_markers.add(m)
        if (d.get("asset_kind") or "seed") == "motif":
            motifs_list.append(
                {
                    "id": int(d["id"]),
                    "title": d["title"],
                    "domain": d.get("domain") or "story",
                    "drive_tag": d.get("drive_tag") or "",
                    "tags": _safe_json_loads(d.get("tags_json"), []),
                    "summary": d.get("summary") or "",
                }
            )

    raw_wb = float(eff_cfg.get("weight_benchmark", 40))
    raw_wt = float(eff_cfg.get("weight_trending", 30))
    raw_wx = float(eff_cfg.get("weight_x", 30))
    w_bench = (raw_wb / 40.0) if raw_wb > 0 else 0.0
    w_trend = (raw_wt / 30.0) if raw_wt > 0 else 0.0
    w_x = (raw_wx / 30.0) if raw_wx > 0 else 0.0
    freshness_days = int(eff_cfg.get("freshness_days", 7 if domain_track == "story" else 30))
    if domain_track == "story" and int(story_window_days or 0) > 0:
        freshness_days = int(story_window_days)
    half_life_days = float(eff_cfg.get("half_life_days", 14) or 14)
    min_viral_mult = float(eff_cfg.get("min_viral_multiple", 1.2))
    cutoff_dt = (datetime.now() - timedelta(days=freshness_days)) if freshness_days > 0 else None

    bound_bloggers = [int(x) for x in (eff_cfg.get("bound_blogger_ids") or []) if int(x) > 0] if domain_filter else []
    bound_x_lists = [str(x).strip() for x in (eff_cfg.get("bound_x_list_ids") or []) if str(x).strip()] if domain_filter else []
    bloggers_locked = bool(domain_filter and bound_bloggers)
    x_locked = bool(domain_filter and bound_x_lists)

    stories_items: List[Dict[str, Any]] = []
    evergreen_stories: List[Dict[str, Any]] = []
    intel_items: List[Dict[str, Any]] = []

    # 1. 对标博主作品（若本类目已手动绑定对标博主，则仅取绑定博主且强制锁定类目，不让 AI 乱改判）
    if raw_wb <= 0:
        note_rows = []
    elif bloggers_locked:
        ph = ",".join("?" for _ in bound_bloggers)
        note_rows = conn.execute(
            f"""
            SELECT n.id, n.title, n.desc, n.summary, n.cleaned_summary, n.type, n.cover_url,
                   COALESCE(n.likes, 0) AS likes,
                   COALESCE(n.collects, 0) AS collects, COALESCE(n.comments, 0) AS comments,
                   COALESCE(n.duration_sec, 0) AS duration_sec, n.published_at,
                   b.name AS blogger_name, COALESCE(b.avg_likes, 0) AS avg_likes,
                   COALESCE(b.category, '') AS blogger_category, COALESCE(b.platform, 'douyin') AS platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.blogger_id IN ({ph})
              AND COALESCE(b.platform, '') != 'inbox'
            ORDER BY COALESCE(n.likes, 0) DESC
            LIMIT 300
            """,
            bound_bloggers,
        ).fetchall()
    else:
        note_rows = conn.execute(
            """
            SELECT n.id, n.title, n.desc, n.summary, n.cleaned_summary, n.type, n.cover_url,
                   COALESCE(n.likes, 0) AS likes,
                   COALESCE(n.collects, 0) AS collects, COALESCE(n.comments, 0) AS comments,
                   COALESCE(n.duration_sec, 0) AS duration_sec, n.published_at,
                   b.name AS blogger_name, COALESCE(b.avg_likes, 0) AS avg_likes,
                   COALESCE(b.category, '') AS blogger_category, COALESCE(b.platform, 'douyin') AS platform
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE COALESCE(b.platform, '') != 'inbox'
            ORDER BY COALESCE(n.likes, 0) DESC
            LIMIT 300
            """
        ).fetchall()

    def _clean_note_text_for_ai(d: Dict[str, Any], title_clean: str) -> tuple[str, str, bool, int]:
        desc_str = str(d.get("desc") or "").strip()
        sum_str = str(d.get("cleaned_summary") or d.get("summary") or "").strip()
        low = desc_str.lower()
        is_untranscribed = (
            not desc_str
            or low.startswith("http://")
            or low.startswith("https://")
            or desc_str.startswith("[已取消转录]")
            or desc_str.startswith("[转录失败")
        )
        if is_untranscribed:
            preview = "（暂无逐字稿，建议先拉片识别画面内容）"
            parts = [f"[未转录视频·仅有标题，严禁编造正文，需先拉片] 标题：{title_clean}"]
            if sum_str:
                parts.append(f"AI摘要：{sum_str[:1200]}")
            return preview, "\n".join(parts), False, 0
        cleaned_desc = re.sub(r"#\S+", "", desc_str).strip()
        preview = (sum_str or cleaned_desc)[:180]
        parts = []
        if sum_str:
            parts.append(f"【AI摘要】{sum_str[:800]}")
        parts.append(f"【完整文案/逐字稿】{cleaned_desc[:2200]}")
        return preview, "\n".join(parts), True, len(cleaned_desc)

    def _build_story_entry(d: Dict[str, Any], is_evergreen: bool = False) -> Optional[Dict[str, Any]]:
        nid = str(d["id"])
        item_key = f"note:{nid}"
        if item_key in pref["dismissed_keys"]:
            return None

        cached_dom = cached_domains.get(item_key, "")
        if bloggers_locked:
            dom = domain_filter
        else:
            if domain_filter:
                if cached_dom == "none" or (cached_dom and cached_dom != domain_filter):
                    return None

        title_clean = re.sub(r"#\S+", "", str(d.get("title") or "")).strip() or str(d.get("title") or "无标题作品")
        preview_txt, full_content, has_transcript, transcript_chars = _clean_note_text_for_ai(d, title_clean)
        full_text = f"{title_clean} {full_content[:800]} {d.get('blogger_name', '')} {d.get('blogger_category', '')}"
        if not bloggers_locked:
            dom = cached_dom if (cached_dom and cached_dom != "none") else _infer_domain(full_text, d.get("blogger_category") or "")

        avg_l = max(500, int(d.get("avg_likes") or 0))
        likes = int(d.get("likes") or 0)
        comments = int(d.get("comments") or 0)
        collects = int(d.get("collects") or 0)
        viral_mult = round(likes / avg_l, 2)
        if not is_evergreen and viral_mult < min_viral_mult and likes < 50000:
            return None

        blocked, pref_adj, pref_reasons = _apply_keyword_and_pref_adjustments(
            full_text, dom, str(d.get("blogger_name") or ""), eff_cfg, pref
        )
        if blocked:
            return None

        already_extracted = nid in extracted_note_fw
        already_ingested = nid in ingested_markers
        if is_evergreen and already_extracted:
            return None

        is_video = str(d.get("type") or "video").lower() != "normal"
        dur = int(d.get("duration_sec") or 0)
        needs_video_extract = bool(is_video and not already_extracted)

        base_score = min(42.0, viral_mult * 11.0)
        if likes >= 1000000:
            base_score += 18.0
        elif likes >= 200000:
            base_score += 12.0
        elif likes >= 50000:
            base_score += 7.0
        cmt_ratio = comments / max(1, likes)
        if cmt_ratio >= 0.02:
            base_score += 8.0
        if not already_extracted:
            base_score += 8.0
        pub_dt = _parse_dt_any(d.get("published_at"))
        decay, age_days = _compute_time_decay(pub_dt, half_life_days, floor=0.35)

        final_score = max(1, min(99, int(round((base_score + pref_adj) * decay * max(0.25, w_bench)))))
        reasons = []
        if is_evergreen:
            reasons.append("常青高赞待拉片")
        if viral_mult >= 1.5:
            reasons.append(f"超均赞 {viral_mult}x")
        if likes >= 100000:
            reasons.append(f"赞 {round(likes / 10000, 1)}万")
        if cmt_ratio >= 0.02:
            reasons.append("评论高分歧")
        if needs_video_extract:
            reasons.append("建议先拉片看无声细节")
        elif already_extracted:
            reasons.append("已拉片入库")
        reasons.extend(pref_reasons[:2])

        matched_motif = _match_best_asset(full_text, dom, motifs_list)
        return {
            "item_key": item_key,
            "source_type": "benchmark",
            "source_label": f"对标 · {d['blogger_name']}",
            "item_id": nid,
            "title": title_clean,
            "preview": preview_txt,
            "full_content": full_content,
            "media_url": str(d.get("cover_url") or "").strip(),
            "has_transcript": has_transcript,
            "transcript_chars": transcript_chars,
            "domain": dom,
            "domain_locked": bloggers_locked,
            "domain_cached": bool(cached_dom) or bloggers_locked,
            "domain_name": dom_name_map.get(dom, dom or "待AI判类"),
            "blogger_name": d["blogger_name"],
            "metrics": {
                "likes": likes,
                "collects": collects,
                "comments": comments,
                "viral_multiple": viral_mult,
                "duration_sec": dur,
                "age_days": age_days,
                "time_decay": decay,
            },
            "published_at": str(d.get("published_at") or "")[:16],
            "score": final_score,
            "reasons": reasons[:4],
            "needs_video_extract": needs_video_extract,
            "extracted_framework_id": extracted_note_fw.get(nid, 0),
            "already_ingested": already_ingested,
            "matched_motif_id": matched_motif["id"] if matched_motif else 0,
            "matched_motif_title": matched_motif["title"] if matched_motif else "",
            "liked": item_key in pref["liked_keys"] or item_key in pref["adopted_keys"],
            "meta": {
                "blogger_name": d["blogger_name"],
                "domain": dom,
                "keywords": [title_clean[:12], d.get("blogger_category") or dom],
            },
        }

    recent_story_keys = set()
    evergreen_candidates: List[Dict[str, Any]] = []
    for r in note_rows:
        d = dict(r)
        pub_dt = _parse_dt_any(d.get("published_at"))
        if cutoff_dt and pub_dt and pub_dt < cutoff_dt:
            evergreen_candidates.append(d)
            continue
        entry = _build_story_entry(d, is_evergreen=False)
        if entry:
            stories_items.append(entry)
            recent_story_keys.add(entry["item_key"])

    # 故事轨严格隔离近 N 天主池与往期常青爆款（不混入主池）；口播轨不足4条时用常青补位
    if evergreen_candidates:
        evergreen_candidates.sort(key=lambda x: -(int(x.get("likes") or 0)))
        if domain_track == "story":
            for d in evergreen_candidates:
                if len(evergreen_stories) >= 10:
                    break
                entry = _build_story_entry(d, is_evergreen=True)
                if entry and entry["item_key"] not in recent_story_keys:
                    evergreen_stories.append(entry)
        elif len(stories_items) < 4:
            for d in evergreen_candidates:
                if len(stories_items) >= 4:
                    break
                entry = _build_story_entry(d, is_evergreen=True)
                if entry and entry["item_key"] not in recent_story_keys:
                    stories_items.append(entry)

    # 2. 全网热点（仅在显式 include_trending=True 时读取；默认早报与推荐流不拉入全网热点）
    trend_rows = (
        conn.execute(
            """
            SELECT id, title, heat, heat_num, source, platform_tier, rank_num, date_str,
                   domain, keywords, emotion, hot_reason, topic_value, graft_angle, url, synced_at
            FROM trending_topics
            WHERE COALESCE(platform_tier, 'mainstream') != 'geek'
              AND COALESCE(topic_value, '') != '过滤-低价值噪音'
            ORDER BY synced_at DESC, rank_num ASC
            LIMIT 260
            """
        ).fetchall()
        if (include_trending and raw_wt > 0)
        else []
    )

    for r in trend_rows:
        d = dict(r)
        tid = str(d["id"])
        item_key = f"trend:{tid}"
        if item_key in pref["dismissed_keys"]:
            continue

        cached_dom = cached_domains.get(item_key, "")
        if domain_filter:
            if cached_dom == "none" or (cached_dom and cached_dom != domain_filter):
                continue

        pub_dt = _parse_dt_any(d.get("date_str") or d.get("synced_at"))
        if cutoff_dt and pub_dt and pub_dt < cutoff_dt:
            continue

        title = str(d.get("title") or "").strip()
        if not title:
            continue
        full_text = f"{title} {d.get('keywords', '')} {d.get('hot_reason', '')} {d.get('graft_angle', '')} {d.get('domain', '')}"
        dom = cached_dom if (cached_dom and cached_dom != "none") else _infer_domain(full_text, d.get("domain") or "")

        blocked, pref_adj, pref_reasons = _apply_keyword_and_pref_adjustments(full_text, dom, "", eff_cfg, pref)
        if blocked:
            continue

        tval = str(d.get("topic_value") or "")
        base_score = 32.0
        if "S级" in tval:
            base_score += 28.0
        elif "A级" in tval:
            base_score += 18.0
        elif "B级" in tval:
            base_score += 8.0
        rank_num = int(d.get("rank_num") or 99)
        if rank_num <= 5:
            base_score += 14.0
        elif rank_num <= 15:
            base_score += 8.0
        if d.get("graft_angle"):
            base_score += 6.0

        decay, age_days = _compute_time_decay(pub_dt, half_life_days, floor=0.15)
        final_score = max(1, min(99, int(round((base_score + pref_adj) * decay * max(0.25, w_trend)))))
        reasons = [x for x in [tval or None, f"{d.get('source', '热榜')} #{rank_num}" if rank_num < 99 else d.get("source"), d.get("emotion") or None] if x]
        reasons.extend(pref_reasons[:2])

        matched_motif = _match_best_asset(full_text, dom, motifs_list)
        preview_parts = [x for x in [d.get("hot_reason"), f"借势切口：{d['graft_angle']}" if d.get("graft_angle") else ""] if x]
        full_trend_parts = [f"标题：{title}"]
        if d.get("hot_reason"):
            full_trend_parts.append(f"热因：{d['hot_reason']}")
        if d.get("graft_angle"):
            full_trend_parts.append(f"切口：{d['graft_angle']}")
        if d.get("keywords"):
            full_trend_parts.append(f"关键词：{d['keywords']}")
        intel_items.append(
            {
                "item_key": item_key,
                "source_type": "trending",
                "source_label": f"全网热点 · {d.get('source') or '热搜'}",
                "item_id": tid,
                "title": title,
                "preview": " ｜ ".join(preview_parts)[:180] or title,
                "full_content": "\n".join(full_trend_parts),
                "media_url": "",
                "url": d.get("url") or "",
                "domain": dom,
                "domain_locked": False,
                "domain_cached": bool(cached_dom),
                "domain_name": dom_name_map.get(dom, dom or "待AI判类"),
                "blogger_name": "",
                "metrics": {
                    "rank_num": rank_num,
                    "heat": d.get("heat") or "",
                    "topic_value": tval,
                    "age_days": age_days,
                    "time_decay": decay,
                },
                "published_at": str(d.get("date_str") or d.get("synced_at") or "")[:16],
                "score": final_score,
                "reasons": reasons[:4],
                "needs_video_extract": False,
                "already_ingested": tid in ingested_markers,
                "matched_motif_id": matched_motif["id"] if matched_motif else 0,
                "matched_motif_title": matched_motif["title"] if matched_motif else "",
                "liked": item_key in pref["liked_keys"] or item_key in pref["adopted_keys"],
                "meta": {
                    "domain": dom,
                    "keywords": [x.strip() for x in str(d.get("keywords") or title).split(",") if x.strip()][:5],
                },
            }
        )

    # 3. X 海外情报（若本类目已手动绑定 X List，则仅取绑定 List 且强制锁定类目，由 AI 专注形态分栏与去水）
    if raw_wx <= 0:
        x_rows = []
    elif x_locked:
        ph_x = ",".join("?" for _ in bound_x_lists)
        x_rows = conn.execute(
            f"""
            SELECT DISTINCT t.tweet_id, t.url, t.author, t.author_name, t.views, t.likes, t.bookmarks, t.retweets,
                   t.bookmark_ratio, t.viral_ratio, t.signal_tag, t.status, t.material_id,
                   t.text, t.text_zh, t.ai_category, t.ai_summary, t.media_json, t.published_at, t.last_synced_at
            FROM x_tweets t
            JOIN x_list_tweets l ON l.tweet_id = t.tweet_id
            WHERE l.list_id IN ({ph_x})
              AND COALESCE(t.status, 'unread') != 'ignored'
            ORDER BY COALESCE(t.bookmarks, 0) DESC, COALESCE(t.likes, 0) DESC
            LIMIT 200
            """,
            bound_x_lists,
        ).fetchall()
    else:
        x_rows = conn.execute(
            """
            SELECT tweet_id, url, author, author_name, views, likes, bookmarks, retweets,
                   bookmark_ratio, viral_ratio, signal_tag, status, material_id,
                   text, text_zh, ai_category, ai_summary, media_json, published_at, last_synced_at
            FROM x_tweets
            WHERE COALESCE(status, 'unread') != 'ignored'
            ORDER BY COALESCE(bookmarks, 0) DESC, COALESCE(likes, 0) DESC
            LIMIT 200
            """
        ).fetchall()

    for r in x_rows:
        d = dict(r)
        tid = str(d["tweet_id"])
        item_key = f"x:{tid}"
        if item_key in pref["dismissed_keys"]:
            continue

        cached_dom = cached_domains.get(item_key, "")
        if x_locked:
            dom = domain_filter
        else:
            if domain_filter:
                if cached_dom == "none" or (cached_dom and cached_dom != domain_filter):
                    continue

        pub_dt = _parse_dt_any(d.get("published_at") or d.get("last_synced_at"))
        if cutoff_dt and pub_dt and pub_dt < cutoff_dt:
            continue

        body_zh = str(d.get("text_zh") or "").strip()
        body_raw = str(d.get("text") or "").strip()
        summary = str(d.get("ai_summary") or "").strip()
        display_body = summary or body_zh or body_raw
        if not display_body:
            continue
        title = (summary or body_zh or body_raw).splitlines()[0][:56]
        full_text = f"{title} {body_zh} {body_raw} {d.get('ai_category', '')} {d.get('author_name', '')}"
        if not x_locked:
            dom = cached_dom if (cached_dom and cached_dom != "none") else _infer_domain(full_text, d.get("ai_category") or "")

        blocked, pref_adj, pref_reasons = _apply_keyword_and_pref_adjustments(
            full_text, dom, str(d.get("author_name") or d.get("author") or ""), eff_cfg, pref
        )
        if blocked:
            continue

        b_ratio = float(d.get("bookmark_ratio") or 0.0)
        v_ratio = float(d.get("viral_ratio") or 0.0)
        sig = str(d.get("signal_tag") or "normal")
        bookmarks = int(d.get("bookmarks") or 0)
        likes = int(d.get("likes") or 0)

        base_score = 26.0
        if sig in ("dark_horse", "both", "gem", "viral", "high_signal", "hot"):
            base_score += 20.0
        elif sig == "dry_goods":
            base_score += 15.0
        base_score += min(20.0, b_ratio * 250.0)
        base_score += min(12.0, v_ratio * 20.0)
        if bookmarks >= 500:
            base_score += 12.0
        elif bookmarks >= 100:
            base_score += 6.0
        already_ingested = int(d.get("material_id") or 0) > 0 or (tid in ingested_markers)
        if not already_ingested:
            base_score += 6.0

        decay, age_days = _compute_time_decay(pub_dt, half_life_days, floor=0.15)
        final_score = max(1, min(99, int(round((base_score + pref_adj) * decay * max(0.25, w_x)))))
        reasons = [f"收藏 {bookmarks}"]
        if b_ratio >= 0.02:
            reasons.append(f"收藏率 {round(b_ratio * 100, 1)}%")
        if sig and sig != "normal":
            reasons.append(f"信号:{sig}")
        reasons.extend(pref_reasons[:2])

        matched_motif = _match_best_asset(full_text, dom, motifs_list)
        x_full_parts = []
        if summary:
            x_full_parts.append(f"【AI提炼】{summary}")
        if body_zh:
            x_full_parts.append(f"【中文译文】{body_zh[:1600]}")
        if body_raw:
            x_full_parts.append(f"【原文】{body_raw[:1600]}")
        intel_items.append(
            {
                "item_key": item_key,
                "source_type": "x",
                "source_label": f"X 情报 · @{d.get('author') or d.get('author_name') or 'X'}",
                "item_id": tid,
                "title": title,
                "preview": (body_zh or body_raw)[:180],
                "full_content": "\n".join(x_full_parts)[:2200],
                "media_url": _extract_x_photo_url(d.get("media_json")),
                "url": d.get("url") or "",
                "domain": dom,
                "domain_locked": x_locked,
                "domain_cached": bool(cached_dom) or x_locked,
                "domain_name": dom_name_map.get(dom, dom or "待AI判类"),
                "blogger_name": d.get("author_name") or "",
                "metrics": {
                    "likes": likes,
                    "bookmarks": bookmarks,
                    "bookmark_ratio": round(b_ratio, 4),
                    "views": int(d.get("views") or 0),
                    "age_days": age_days,
                    "time_decay": decay,
                },
                "published_at": str(d.get("published_at") or "")[:16],
                "score": final_score,
                "reasons": reasons[:4],
                "needs_video_extract": False,
                "already_ingested": already_ingested,
                "matched_motif_id": matched_motif["id"] if matched_motif else 0,
                "matched_motif_title": matched_motif["title"] if matched_motif else "",
                "liked": item_key in pref["liked_keys"] or item_key in pref["adopted_keys"],
                "meta": {
                    "blogger_name": d.get("author_name") or "",
                    "domain": dom,
                    "keywords": [d.get("ai_category") or dom, title[:12]],
                },
            }
        )

    stories_items.sort(key=lambda x: (-x["score"], -(x["metrics"].get("likes") or 0)))
    intel_items.sort(key=lambda x: (-x["score"]))

    # 4. 今日可直接开拍组合（将高分框架/母题 与 高分热点/X情报配对）
    combo_items: List[Dict[str, Any]] = []
    top_intel_for_combo = [it for it in intel_items if not it.get("already_ingested")][:12] or intel_items[:10]
    for it in top_intel_for_combo:
        dom = it["domain"]
        fw_match = _match_best_asset(f"{it['title']} {it['preview']}", dom, frameworks_list)
        motif_id = it.get("matched_motif_id") or 0
        motif_title = it.get("matched_motif_title") or ""
        if not fw_match and not motif_id:
            continue
        combo_key = f"combo:{it['item_key']}:{fw_match['id'] if fw_match else 0}:{motif_id}"
        if combo_key in pref["dismissed_keys"]:
            continue
        fw_part = f"框架《{fw_match['title']}》" if fw_match else "自由重组"
        motif_part = f"母题《{motif_title}》" if motif_title else "新拆母题"
        custom_idea = f"借用热点/情报「{it['title']}」（{it['preview'][:90]}），套用{fw_part}与{motif_part}的底层结构进行原创改编。"
        combo_items.append(
            {
                "item_key": combo_key,
                "source_type": "combo",
                "source_label": f"可拍组合 · {dom_name_map.get(dom, dom)}",
                "item_id": it["item_id"],
                "title": f"{fw_part} × {it['title'][:28]}",
                "preview": custom_idea,
                "domain": dom,
                "domain_name": dom_name_map.get(dom, dom or "待AI判类"),
                "score": min(99, it["score"] + (6 if motif_id else 0) + (5 if fw_match else 0)),
                "reasons": [fw_part, motif_part, it["source_label"]],
                "framework_id": fw_match["id"] if fw_match else 0,
                "framework_title": fw_match["title"] if fw_match else "",
                "motif_id": motif_id,
                "motif_title": motif_title,
                "custom_idea": custom_idea,
                "liked": combo_key in pref["liked_keys"] or combo_key in pref["adopted_keys"],
                "meta": it.get("meta") or {},
            }
        )
        if len(combo_items) >= 8:
            break

    # 混合流：从 stories / intel / combos 交叉按分混排
    all_items = sorted(
        stories_items[:limit] + intel_items[:limit] + combo_items[:6],
        key=lambda x: -x["score"],
    )[:limit]

    src = (source or "all").strip().lower()
    if src == "stories":
        display_items = stories_items[:limit]
    elif src == "intel":
        display_items = intel_items[:limit]
    elif src == "combos":
        display_items = combo_items[:limit]
    else:
        display_items = all_items

    return {
        "config": cfg,
        "active_domain": domain_filter,
        "effective_config": eff_cfg,
        "preference_profile": {
            "feedback_total": pref["feedback_total"],
            "top_boost_terms": pref["top_boost_terms"],
            "top_muted_terms": pref["top_muted_terms"],
        },
        "stats": {
            "stories": len(stories_items),
            "intel": len(intel_items),
            "combos": len(combo_items),
            "total": len(stories_items) + len(intel_items),
        },
        "items": display_items,
        "stories": stories_items[:limit],
        "evergreen_stories": evergreen_stories,
        "window_days": freshness_days,
        "intel": intel_items[:limit],
        "combos": combo_items[:limit],
    }


def record_recommendation_feedback(
    conn: sqlite3.Connection,
    item_key: str,
    source_type: str,
    action: str,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    act = (action or "like").strip().lower()
    if act not in ("like", "adopt", "dismiss"):
        raise ValueError("action 仅支持 like / adopt / dismiss")
    key = (item_key or "").strip()
    if not key:
        raise ValueError("item_key 不能为空")

    conn.execute(
        """
        INSERT INTO recommendation_feedback (item_key, source_type, action, meta_json, created_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(item_key) DO UPDATE SET
            source_type = excluded.source_type,
            action = excluded.action,
            meta_json = excluded.meta_json,
            created_at = CURRENT_TIMESTAMP
        """,
        (key, (source_type or "").strip(), act, json.dumps(meta or {}, ensure_ascii=False)),
    )
    conn.commit()
    return {"item_key": key, "action": act}


def _get_item_raw_text_for_split(conn: sqlite3.Connection, item_type: str, item_id: str) -> Tuple[str, str, str, Dict[str, Any]]:
    t = (item_type or "").strip().lower()
    iid = str(item_id or "").strip()
    if t in ("note", "benchmark"):
        row = conn.execute(
            """
            SELECT n.id, n.title, n.desc, b.name AS blogger_name, b.category AS cat
            FROM blogger_notes n JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.id = ? LIMIT 1
            """,
            (iid,),
        ).fetchone()
        if not row:
            raise KeyError("未找到对应对标作品")
        d = dict(row)
        text = f"【对标博主】{d['blogger_name']}\n【作品标题】{d['title']}\n【文案/逐字稿】\n{d['desc'] or d['title']}"
        dom = _infer_domain(text, d.get("cat") or "")
        return text, f"对标快拆 (#NOTE-{iid})", dom, {"blogger_name": d["blogger_name"], "domain": dom, "keywords": [d["title"][:12]]}

    if t in ("trend", "trending"):
        row = conn.execute("SELECT * FROM trending_topics WHERE id = ? LIMIT 1", (int(iid),)).fetchone()
        if not row:
            raise KeyError("未找到对应热点记录")
        d = dict(row)
        text = (
            f"【全网热点】{d['title']}\n"
            f"【来源】{d.get('source', '')} | 【领域】{d.get('domain', '')} | 【情绪】{d.get('emotion', '')}\n"
            f"【爆火原因】{d.get('hot_reason', '')}\n"
            f"【借势切口】{d.get('graft_angle', '')}\n"
            f"【关键词】{d.get('keywords', '')}"
        )
        dom = _infer_domain(text, d.get("domain") or "")
        return text, f"全网热点 (#TREND-{iid})", dom, {"domain": dom, "keywords": [d["title"][:12]]}

    if t == "x":
        row = conn.execute("SELECT * FROM x_tweets WHERE tweet_id = ? LIMIT 1", (iid,)).fetchone()
        if not row:
            raise KeyError("未找到对应 X 推文")
        d = dict(row)
        body = (d.get("text_zh") or "").strip() or (d.get("text") or "").strip()
        text = (
            f"【X 作者】{d.get('author_name') or d.get('author')}\n"
            f"【AI 摘要】{d.get('ai_summary', '')}\n"
            f"【推文内容】\n{body}"
        )
        dom = _infer_domain(text, d.get("ai_category") or "")
        return text, f"X海外情报 (#X-{iid})", dom, {"blogger_name": d.get("author_name") or "", "domain": dom, "keywords": [d.get("ai_category") or dom]}

    raise ValueError(f"不支持的条目类型: {item_type}")


def _is_viral_enough_for_motif(item: Dict[str, Any], rules: Optional[Dict[str, Any]] = None) -> bool:
    """按前端可配置的爆款门槛，判断一条推荐内容是否值得进入两轮母题守门。"""
    active = rules if isinstance(rules, dict) else get_motif_rules()
    st = str(item.get("source_type") or "").strip().lower()
    m = item.get("metrics") or {}
    likes = int(m.get("likes") or 0)
    if st == "x":
        bookmarks = int(m.get("bookmarks") or 0)
        min_bm = int(active.get("auto_x_motif_min_bookmarks") or 0)
        min_lk = int(active.get("auto_x_motif_min_likes") or 0)
        if min_bm <= 0 and min_lk <= 0:
            return True
        return bool((min_bm > 0 and bookmarks >= min_bm) or (min_lk > 0 and likes >= min_lk))
    if st == "benchmark":
        viral_mult = float(m.get("viral_multiple") or 0.0)
        min_vm = float(active.get("auto_bench_motif_min_viral") or 0.0)
        min_lk = int(active.get("auto_bench_motif_min_likes") or 0)
        if min_vm <= 0 and min_lk <= 0:
            return True
        return bool((min_vm > 0 and viral_mult >= min_vm) or (min_lk > 0 and likes >= min_lk))
    return False


def ingest_recommendation_item(
    item_type: str,
    item_id: str,
    action: str = "text_split",
    domain: str = "auto",
    engine: str = "auto",
    model: str = "",
    enforce_focus_domains: bool = False,
) -> Dict[str, Any]:
    """执行推荐条目的单条入库：text_split（守门判断+四档分流）或 video_extract（拉片+连拆母题与画面细节）。"""
    try:
        from web.backend.routers.story_studio import (
            ExtractNoteBody,
            list_existing_motifs_brief,
            save_split_motif_and_details,
            start_extract_benchmark_note,
        )
    except ImportError:
        from routers.story_studio import (
            ExtractNoteBody,
            list_existing_motifs_brief,
            save_split_motif_and_details,
            start_extract_benchmark_note,
        )

    act = (action or "text_split").strip().lower()
    t = (item_type or "").strip().lower()
    iid = str(item_id or "").strip()

    if act == "video_extract":
        if t not in ("note", "benchmark"):
            raise ValueError("仅对标作品支持视频拉片")
        res = start_extract_benchmark_note(
            ExtractNoteBody(
                note_id=iid,
                domain=domain or "auto",
                engine=engine or "auto",
                model=model or "",
                auto_save=True,
                auto_split_materials=True,
            )
        )
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT n.title, b.name AS blogger_name FROM blogger_notes n JOIN bloggers b ON n.blogger_id=b.id WHERE n.id=?",
                (iid,),
            ).fetchone()
            meta = {"blogger_name": row["blogger_name"], "domain": domain} if row else {}
            record_recommendation_feedback(conn, f"note:{iid}", "benchmark", "adopt", meta)
        finally:
            conn.close()
        return {"status": "success", "mode": "video_extract", "job_id": res["job_id"], "engine": res["engine"]}

    # DB 级来源幂等防重 + X 推文原子占位（防止并发/重启重复拆出双胞胎母题）
    marker_tag = f"#NOTE-{iid}" if t in ("note", "benchmark") else (f"#TREND-{iid}" if t in ("trend", "trending") else f"#X-{iid}")
    claimed_x = False
    conn_chk = get_db_connection()
    try:
        dup_mat = conn_chk.execute(
            "SELECT id FROM story_materials WHERE source_info LIKE ? LIMIT 1",
            (f"%({marker_tag})%",),
        ).fetchone()
        if dup_mat:
            return {
                "status": "skipped",
                "mode": act,
                "decision": "skip",
                "skip_reason": f"该来源 ({marker_tag}) 已入库，跳过重复拆解",
                "motif": None,
                "details": [],
                "details_count": 0,
            }
        if t == "x":
            cur_claim = conn_chk.execute(
                """
                UPDATE x_tweets
                SET status = 'processing'
                WHERE tweet_id = ?
                  AND COALESCE(status, '') NOT IN ('used', 'processing')
                  AND COALESCE(material_id, 0) = 0
                """,
                (iid,),
            )
            conn_chk.commit()
            if cur_claim.rowcount == 0:
                return {
                    "status": "skipped",
                    "mode": "detail_only",
                    "decision": "skip",
                    "skip_reason": "该 X 推文已入库或正在拆解中，自动跳过避免重复添加",
                    "motif": None,
                    "details": [],
                    "details_count": 0,
                }
            claimed_x = True
    finally:
        conn_chk.close()

    try:
        # 纯文本拆解：detail_only（轻量存步骤/数字/金句弹药）或 text_split（两轮守门+常青/短期母题提炼）
        app_cfg = _load_app_cfg()
        resolved_eng = resolve_engine(engine or "auto", app_cfg)
        conn = get_db_connection()
        try:
            raw_text, source_prefix, inferred_dom, meta = _get_item_raw_text_for_split(conn, t, iid)
            target_dom = (inferred_dom or "story") if (not domain or domain in ("auto", "all")) else domain
            dom_pack = resolve_domain_pack(conn, target_dom)
            existing_motifs = [] if act == "detail_only" else list_existing_motifs_brief(conn, limit=60)
            avail_domains = list_domains(conn)
            rec_cfg = get_rec_config(conn)
            allowed_doms = rec_cfg.get("focus_domains") if enforce_focus_domains else None
        finally:
            conn.close()

        organized = organize_material_with_ai(
            raw_text,
            resolved_eng,
            app_cfg,
            model_override=model or None,
            domain_pack=dom_pack,
            mode="detail_only" if act == "detail_only" else "split_motif_details",
            existing_motifs=existing_motifs,
            available_domains=avail_domains,
            allowed_domains=allowed_doms,
        )
    except Exception:
        if claimed_x:
            conn_rb = get_db_connection()
            try:
                conn_rb.execute("UPDATE x_tweets SET status = 'new' WHERE tweet_id = ? AND status = 'processing'", (iid,))
                conn_rb.commit()
            except Exception:
                pass
            finally:
                conn_rb.close()
        raise

    decision = str(organized.get("decision") or "new_motif").strip().lower()
    skip_reason = str(organized.get("skip_reason") or "").strip()
    key_prefix = "note" if t in ("note", "benchmark") else ("trend" if t in ("trend", "trending") else "x")
    item_key = f"{key_prefix}:{iid}"

    if decision == "skip":
        conn_s = get_db_connection()
        try:
            if t == "x":
                conn_s.execute(
                    "UPDATE x_tweets SET status = 'ignored' WHERE tweet_id = ?",
                    (iid,),
                )
            skip_meta = {**(meta or {}), "skip_reason": skip_reason}
            record_recommendation_feedback(conn_s, item_key, t, "dismiss", skip_meta)
        finally:
            conn_s.close()
        return {
            "status": "success",
            "mode": "text_split",
            "decision": "skip",
            "skip_reason": skip_reason,
            "motif": None,
            "details": [],
            "details_count": 0,
        }

    conn_w = get_db_connection()
    try:
        saved_motif, saved_details = save_split_motif_and_details(
            conn_w,
            organized,
            source_prefix=source_prefix,
            reuse_existing_motif=True,
        )
        linked_mat_id = (saved_motif["id"] if saved_motif else 0) or (saved_details[0]["id"] if saved_details else 0)
        if t == "x" and linked_mat_id:
            conn_w.execute(
                "UPDATE x_tweets SET status = 'used', material_id = ? WHERE tweet_id = ?",
                (linked_mat_id, iid),
            )
            conn_w.commit()
        record_recommendation_feedback(conn_w, item_key, t, "adopt", meta)
    finally:
        conn_w.close()

    return {
        "status": "success",
        "mode": "text_split",
        "decision": decision,
        "skip_reason": "",
        "motif": saved_motif,
        "details": saved_details,
        "details_count": len(saved_details),
    }


def run_auto_ingest_cycle(force_text: bool = False, force_video: bool = False) -> Dict[str, Any]:
    """
    执行一轮按大类独立开关与配额保护的自动拆解入库：
    - 读取 domain_configs 中每个已启用类目的 auto_text_ingest_enabled / auto_video_extract_enabled 与各自配额；
    - 故事剧情走两轮拆母题+视频拉片；非故事类目走轻量 detail_only 存实操弹药，绝不强行抽母题。
    """
    if not _auto_lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "后台自动化任务正在执行中，请勿重复触发"}

    t0 = time.time()
    text_done = 0
    text_skipped = 0
    video_done = 0
    errors: List[str] = []
    run_id = ""
    try:
        init_db()
        conn = get_db_connection()
        intel_candidates: List[Dict[str, Any]] = []
        story_candidates: List[Dict[str, Any]] = []
        try:
            try:
                try:
                    from web.backend.routers.story_studio import cleanup_expired_motifs
                except ImportError:
                    from routers.story_studio import cleanup_expired_motifs
                cleanup_expired_motifs(conn)
            except Exception:
                pass
            cfg = get_rec_config(conn)
            motif_rules = get_motif_rules()
            detail_only_x_doms = {
                str(d).strip().lower()
                for d in (motif_rules.get("auto_detail_only_x_domains") or [])
                if str(d).strip()
            }
            dcs = cfg.get("domain_configs") if isinstance(cfg.get("domain_configs"), dict) else {}
            domains_list = list_domains(conn, include_disabled=False)
            seen_intel_keys = set()
            seen_story_keys = set()

            for dom_item in domains_list:
                dom_id = dom_item["id"]
                dom_track = dom_item.get("track") or "talk"
                dc = _normalize_single_domain_config(dom_id, dcs.get(dom_id), track=dom_track)
                if not dc.get("enabled", True):
                    continue
                dom_do_text = force_text or bool(dc.get("auto_text_ingest_enabled"))
                dom_do_video = force_video or bool(dc.get("auto_video_extract_enabled"))
                if not dom_do_text and not dom_do_video:
                    continue

                dom_text_lim = max(1 if force_text else 0, int(dc.get("auto_text_daily_limit", 3)))
                dom_video_lim = max(1 if force_video else 0, int(dc.get("auto_video_daily_limit", 1)))

                feed = build_recommendations(conn, source="all", limit=25, domain=dom_id)
                if dom_do_text and dom_text_lim > 0:
                    picked = 0
                    for it in feed.get("intel") or []:
                        if it.get("already_ingested") or it["item_key"] in seen_intel_keys:
                            continue
                        st_low = str(it.get("source_type") or "").lower()
                        # 故事轨依然跳过 X 资讯，避免 AI 推文混入情感故事库
                        if dom_track == "story" and st_low == "x":
                            continue
                        # 自动模式：按前端「母题标准与自动门槛」配置的赛道与数值动态决定是否进入两轮母题守门
                        is_viral = _is_viral_enough_for_motif(it, rules=motif_rules)
                        if st_low == "x" and dom_id.lower() in detail_only_x_doms:
                            ingest_act = "detail_only"
                        elif dom_track == "story" or is_viral:
                            ingest_act = "text_split"
                        else:
                            ingest_act = "detail_only"
                        it_copy = dict(it)
                        it_copy["_target_domain"] = dom_id
                        it_copy["_ingest_action"] = ingest_act
                        intel_candidates.append(it_copy)
                        seen_intel_keys.add(it["item_key"])
                        picked += 1
                        if picked >= dom_text_lim:
                            break
                if dom_do_video and dom_video_lim > 0:
                    picked_v = 0
                    for it in feed.get("stories") or []:
                        if not it.get("needs_video_extract") or it["item_key"] in seen_story_keys:
                            continue
                        it_copy = dict(it)
                        it_copy["_target_domain"] = dom_id
                        story_candidates.append(it_copy)
                        seen_story_keys.add(it["item_key"])
                        picked_v += 1
                        if picked_v >= dom_video_lim:
                            break
        finally:
            conn.close()

        global_text_cap = max(0, sum(
            max(0, int((cfg.get("domain_configs") or {}).get(d, {}).get("auto_text_daily_limit", 3)))
            for d, dv in (cfg.get("domain_configs") or {}).items()
            if dv.get("enabled", True) and (force_text or dv.get("auto_text_ingest_enabled"))
        ) - int(cfg.get("today_text_count", 0)))
        global_video_cap = max(0, sum(
            max(0, int((cfg.get("domain_configs") or {}).get(d, {}).get("auto_video_daily_limit", 1)))
            for d, dv in (cfg.get("domain_configs") or {}).items()
            if dv.get("enabled", True) and (force_video or dv.get("auto_video_extract_enabled"))
        ) - int(cfg.get("today_video_count", 0)))
        if force_text and global_text_cap == 0:
            global_text_cap = 2
        if force_video and global_video_cap == 0:
            global_video_cap = 1
        intel_candidates = intel_candidates[:global_text_cap]
        story_candidates = story_candidates[:global_video_cap]

        if not intel_candidates and not story_candidates:
            return {"status": "noop", "reason": "各已启用类目今日配额已满或开关未启用", "text_done": 0, "video_done": 0}

        eng = cfg.get("auto_engine") or "auto"
        mod = cfg.get("auto_model") or ""
        run_id = create_task_run(
            category="ai_gen",
            task_type="rec_auto_ingest",
            task_label="推荐雷达按类目自动拆解/拉片",
            target_name=f"文本{len(intel_candidates)}条 · 视频{len(story_candidates)}条",
            engine=eng,
            model_name=mod,
            status="running",
            input_data={"intel_count": len(intel_candidates), "video_count": len(story_candidates)},
        )

        # L1 按类目自动入库（story 拆母题+细节；干货/财经/锐评只存轻量实操细节）
        for it in intel_candidates:
            try:
                res = ingest_recommendation_item(
                    item_type=it["source_type"],
                    item_id=it["item_id"],
                    action=it.get("_ingest_action") or "detail_only",
                    domain=it.get("_target_domain") or it.get("domain") or "auto",
                    engine=eng,
                    model=mod,
                    enforce_focus_domains=False,
                )
                if res.get("decision") == "skip":
                    text_skipped += 1
                else:
                    text_done += 1
            except Exception as e:
                errors.append(f"{it['item_key']}: {e}")

        # L2 全自动视频拉片+连拆母题与画面细节
        if story_candidates:
            try:
                from web.backend.routers.story_studio import run_extract_benchmark_note_sync
            except ImportError:
                from routers.story_studio import run_extract_benchmark_note_sync

            for it in story_candidates:
                try:
                    run_extract_benchmark_note_sync(
                        note_id=it["item_id"],
                        domain=it.get("domain") or "auto",
                        engine=eng,
                        model=mod,
                        auto_save=True,
                        auto_split_materials=True,
                    )
                    conn_f = get_db_connection()
                    try:
                        record_recommendation_feedback(conn_f, it["item_key"], "benchmark", "adopt", it.get("meta") or {})
                    finally:
                        conn_f.close()
                    video_done += 1
                except Exception as e:
                    errors.append(f"{it['item_key']}: {e}")

        summary = f"自动完成：入库 {text_done} 条 / 守门过滤跳过 {text_skipped} 条 / 视频拉片 {video_done} 条"
        if errors:
            summary += f"（{len(errors)} 条失败）"

        conn_u = get_db_connection()
        try:
            cur_cfg = get_rec_config(conn_u)
            save_rec_config(
                conn_u,
                {
                    "today_text_count": int(cur_cfg.get("today_text_count", 0)) + text_done + text_skipped,
                    "today_video_count": int(cur_cfg.get("today_video_count", 0)) + video_done,
                    "last_auto_run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "last_auto_run_summary": summary,
                },
            )
        finally:
            conn_u.close()

        if run_id:
            finish_task_run(
                run_id,
                status="success" if not errors or (text_done + text_skipped + video_done) > 0 else "failed",
                summary=summary,
                error_msg="; ".join(errors[:5]),
                output_data={"nav_tab": "dashboard", "text_done": text_done, "text_skipped": text_skipped, "video_done": video_done},
                started_ts=t0,
            )

        return {
            "status": "success",
            "text_done": text_done,
            "text_skipped": text_skipped,
            "video_done": video_done,
            "errors": errors,
            "summary": summary,
        }
    except Exception as e:
        if run_id:
            finish_task_run(run_id, status="failed", summary="自动拆解周期异常", error_msg=str(e), started_ts=t0)
        return {"status": "failed", "error": str(e), "text_done": text_done, "video_done": video_done}
    finally:
        _auto_lock.release()


def start_recommendations_monitor() -> None:
    """启动推荐雷达与每日早报后台自动化守护线程（每 10 分钟检查早报预生成，每 30 分钟执行自动拆母题/拉片）。"""
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True

    def _loop():
        time.sleep(20)
        last_ingest_ts = 0.0
        while True:
            try:
                try:
                    from web.backend.services.daily_briefing import pregenerate_today_briefings
                except ImportError:
                    from services.daily_briefing import pregenerate_today_briefings
                pregenerate_today_briefings()
            except Exception as e:
                print(f"[DailyBriefingPregen] 自动预生成异常: {e}")

            now_mono = time.monotonic()
            if last_ingest_ts == 0.0 or (now_mono - last_ingest_ts) >= 1800.0:
                last_ingest_ts = now_mono
                try:
                    conn = get_db_connection()
                    try:
                        cfg = get_rec_config(conn)
                    finally:
                        conn.close()
                    if any(
                        dv.get("enabled", True) and (dv.get("auto_text_ingest_enabled") or dv.get("auto_video_extract_enabled"))
                        for dv in (cfg.get("domain_configs") or {}).values()
                    ):
                        run_auto_ingest_cycle(force_text=False, force_video=False)
                except Exception as e:
                    print(f"[RecommenderMonitor] 周期执行异常: {e}")
            time.sleep(600)

    threading.Thread(target=_loop, daemon=True).start()

