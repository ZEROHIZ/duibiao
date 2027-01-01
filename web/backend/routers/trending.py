"""
web/backend/routers/trending.py
核心职责：飞书多维表格全网热点近 3 天同步、平台分层降噪、跨平台事件共振聚类与多维分析路由模块。
主要功能：
1. POST /api/trending/sync  分页检索飞书 Bitable 所有日期表，仅同步最新 N 天（默认 3 天）记录并物理清理更早历史数据。
2. GET  /api/trending       支持日期、平台分层（默认隐藏极客/白嫖噪音源）、领域、情绪、选题价值与关键词检索；
                            输出跨平台事件共振簇 (clusters)、明细 (items) 与与博主库赛道的交集分析。
3. 后台守护线程：服务启动与每 2 小时自动同步一次飞书近 3 天热点。
"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime
import requests
from fastapi import APIRouter, HTTPException, Query

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
META_FILE = os.path.join(ROOT_DIR, "data", "trending_sync_meta.json")
DEFAULT_HOTSPOTS_BASE_TOKEN = ""
SYNC_POLL_STEP_SECONDS = 60

router = APIRouter(tags=["Feishu Trending Hotspots"])

_sync_lock = threading.Lock()
_monitor_started = False

# 极客/技术论坛/羊毛源（默认折叠隐藏，需要时可在前端一键开启）
GEEK_PLATFORMS = {
    "吾爱破解", "IT之家喜加一", "NodeSeek", "掘金", "V2EX", "GitHub",
    "少数派", "Hacker News", "CSDN", "博客园", "思否", "LinuxDo", "IT之家"
}

# 旧版 29 领域 -> 新版 12 主赛道映射（兼容存量飞书清洗数据）
LEGACY_DOMAIN_MAP = {
    "科技数码": "AI与科技商业",
    "科技AI商业": "AI与科技商业",
    "人工智能": "AI与科技商业",
    "IT软件开发": "极客工具与游戏",
    "单机主机游戏": "极客工具与游戏",
    "游戏动漫": "极客工具与游戏",
    "游戏电竞": "极客工具与游戏",
    "金融理财": "财经与商业搞钱",
    "职场提升": "职场与个人成长",
    "图书成长": "职场与个人成长",
    "人文科普": "职场与个人成长",
    "社会民生": "社会民生与法治",
    "美食烹饪": "生活消费与美食",
    "美妆护肤": "生活消费与美食",
    "时尚穿搭": "生活消费与美食",
    "旅游出行": "生活消费与美食",
    "萌宠动物": "生活消费与美食",
    "家居生活": "房产与家居",
    "房产置业": "房产与家居",
    "健康养生": "健康与情绪心理",
    "情感生活": "健康与情绪心理",
    "教育培训": "家庭教育与育儿",
    "母婴育儿": "家庭教育与育儿",
    "汽车出行": "汽车与出行",
    "娱乐影视": "文娱影视与体育",
    "体育运动": "文娱影视与体育",
    "搞笑幽默": "文娱影视与体育",
    "文艺日常": "文娱影视与体育",
    "国际军事": "国际与时政",
}

LEGACY_EMOTION_MAP = {
    "民族自豪": "感动共鸣",
    "感动治愈": "感动共鸣",
    "怀旧共鸣": "感动共鸣",
    "搞笑幽默": "搞笑解压",
    "白嫖狂欢": "利益相关",
    "求知探索": "求知实用",
    "渴望提升": "求知实用",
    "前沿狂热": "认知颠覆",
}

VALUE_WEIGHT = {
    "S级-必蹭爆点": 4,
    "A级-可借壳": 3,
    "B级-泛资讯": 2,
    "过滤-低价值噪音": 0,
}

STOP_TOKENS = {
    "热搜", "新闻", "热点", "爆款", "热议", "回应", "曝光", "网友", "视频",
    "讨论", "关注", "分享", "最新", "今天", "今日", "如何", "为什么", "什么",
    "怎么", "一个", "我们", "你们", "他们", "自己", "真的", "还是", "已经"
}


def _db_conn():
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _load_config() -> dict:
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_meta(meta: dict):
    os.makedirs(os.path.dirname(META_FILE), exist_ok=True)
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def _load_meta() -> dict:
    if os.path.exists(META_FILE):
        try:
            with open(META_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_synced_at": "", "synced_dates": [], "total_records": 0, "error": ""}


def _extract_field_text(val) -> str:
    """兼容飞书多维表格单行文本/链接/富文本列表等多态字段"""
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        return str(val.get("link") or val.get("text") or val.get("name") or "").strip()
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("link") or item.get("name") or "").strip())
            else:
                parts.append(str(item).strip())
        return ", ".join(p for p in parts if p)
    return str(val).strip()


def _parse_heat_num(raw_heat: str) -> int:
    s = (raw_heat or "").strip().lower().replace(",", "")
    if not s:
        return 0
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万亿wk]?)", s)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2)
    if unit in ("万", "w"):
        num *= 10000
    elif unit == "亿":
        num *= 100000000
    elif unit == "k":
        num *= 1000
    return int(num)


def _classify_platform_tier(platform_name: str, platform_code: str) -> str:
    p_name = (platform_name or "").strip()
    p_code = (platform_code or "").strip().lower()
    if p_name in GEEK_PLATFORMS:
        return "geek"
    lower_name = p_name.lower()
    if any(k in lower_name or k in p_code for k in ("喜加一", "破解", "52pojie", "nodeseek", "juejin", "github", "v2ex", "hacker")):
        return "geek"
    return "mainstream"


def _normalize_domain(raw_domain: str) -> str:
    d = (raw_domain or "").strip()
    if not d:
        return "其他"
    return LEGACY_DOMAIN_MAP.get(d, d)


def _normalize_emotion(raw_emotion: str) -> str:
    e = (raw_emotion or "").strip()
    if not e:
        return "其他"
    return LEGACY_EMOTION_MAP.get(e, e)


def _infer_topic_value(raw_tv: str, platform_tier: str, domain: str, title: str) -> str:
    tv = (raw_tv or "").strip()
    if tv in VALUE_WEIGHT:
        return tv
    if "S" in tv.upper() or "必蹭" in tv:
        return "S级-必蹭爆点"
    if "A" in tv.upper() or "借壳" in tv:
        return "A级-可借壳"
    if "过滤" in tv or "噪音" in tv:
        return "过滤-低价值噪音"
    if platform_tier == "geek" or domain == "极客工具与游戏":
        if any(k in (title or "").lower() for k in ("免费领", "喜加一", "破解", "激活码", "vps", "机场")):
            return "过滤-低价值噪音"
    return "B级-泛资讯"


def _get_feishu_token(app_id: str, app_secret: str) -> str:
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    res = requests.post(url, json={"app_id": app_id, "app_secret": app_secret}, timeout=15)
    data = res.json()
    if data.get("code") != 0:
        raise RuntimeError(f"飞书鉴权失败: {data.get('msg')} (code={data.get('code')})")
    return data["tenant_access_token"]


def _fetch_all_bitable_tables(token: str, base_token: str) -> list:
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables"
    tables = []
    page_token = None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        res = requests.get(url, headers=headers, params=params, timeout=20)
        data = res.json()
        if data.get("code") != 0:
            raise RuntimeError(f"获取飞书表列表失败: {data.get('msg')} (code={data.get('code')})")
        d = data.get("data", {})
        tables.extend(d.get("items", []))
        if not d.get("has_more"):
            break
        page_token = d.get("page_token")
    return tables


def _fetch_table_records(token: str, base_token: str, table_id: str) -> list:
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records"
    records = []
    page_token = None
    while True:
        params = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        res = requests.get(url, headers=headers, params=params, timeout=25)
        data = res.json()
        if data.get("code") != 0:
            raise RuntimeError(f"拉取飞书表记录失败: {data.get('msg')} (code={data.get('code')})")
        d = data.get("data", {})
        records.extend(d.get("items", []))
        if not d.get("has_more"):
            break
        page_token = d.get("page_token")
    return records


def _extract_feishu_base_token(raw_val: str) -> str:
    """支持直接粘贴完整飞书多维表格 URL，自动正则提取 base_token"""
    text = (raw_val or "").strip()
    if not text:
        return ""
    m = re.search(r"/base/([A-Za-z0-9]+)", text)
    if m:
        return m.group(1).strip()
    return text.split("?")[0].strip()


try:
    from web.backend.services.task_logger import create_task_run, finish_task_run
except ImportError:
    from services.task_logger import create_task_run, finish_task_run


def sync_feishu_hotspots() -> dict:
    """从飞书多维表格同步最新 N 天（默认 3 天）全网热点并物理清理过期记录"""
    if not _sync_lock.acquire(blocking=False):
        return {"status": "running", "message": "已有同步任务正在进行中"}

    started_ts = time.time()
    run_id = create_task_run(
        category="crawl",
        task_type="trending_sync",
        task_label="飞书热点同步",
        target_name="全网热点多维表",
        engine="feishu",
        status="running",
    )
    try:
        cfg = _load_config()
        app_id = (cfg.get("feishu_app_id") or "").strip()
        app_secret = (cfg.get("feishu_app_secret") or "").strip()
        base_token = _extract_feishu_base_token(cfg.get("feishu_hotspots_base_token") or DEFAULT_HOTSPOTS_BASE_TOKEN)
        keep_days = max(1, min(7, int(cfg.get("feishu_hotspots_days") or 3)))

        if not app_id or not app_secret:
            raise RuntimeError("未配置飞书应用凭据 (feishu_app_id / feishu_app_secret)，请先前往『系统设置 → 飞书集成与热点』填写。")
        if not base_token:
            raise RuntimeError("未配置飞书热点多维表格链接或 Token，请前往『系统设置 → 飞书集成与热点』填写。")

        token = _get_feishu_token(app_id, app_secret)
        tables = _fetch_all_bitable_tables(token, base_token)

        date_tables = [t for t in tables if re.match(r"^\d{4}-\d{2}-\d{2}$", str(t.get("name", "")))]
        date_tables.sort(key=lambda t: t["name"], reverse=True)
        target_tables = date_tables[:keep_days]

        if not target_tables:
            raise RuntimeError("飞书多维表格中未找到 YYYY-MM-DD 格式的日期数据表。")

        target_dates = [t["name"] for t in target_tables]
        synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows_to_upsert = []

        for tbl in target_tables:
            date_str = tbl["name"]
            tid = tbl["table_id"]
            records = _fetch_table_records(token, base_token, tid)

            # 按唯一键去重（同表同一天可能多次抓到同一条，保留最新或热度最高的一条）
            dedup_map = {}
            for rec in records:
                f = rec.get("fields", {}) or {}
                title = _extract_field_text(f.get("榜单标题") or f.get("标题") or f.get("热点"))
                if not title:
                    continue

                source = _extract_field_text(f.get("平台名称") or f.get("平台")) or "未知平台"
                platform_code = _extract_field_text(f.get("平台代码"))
                platform_tier = _classify_platform_tier(source, platform_code)
                heat_raw = _extract_field_text(f.get("热度值"))
                heat_num = _parse_heat_num(heat_raw)
                rank_str = _extract_field_text(f.get("排名"))
                try:
                    rank_num = int(re.search(r"\d+", rank_str).group(0)) if rank_str else 999
                except Exception:
                    rank_num = 999

                url_val = _extract_field_text(f.get("链接"))
                domain = _normalize_domain(_extract_field_text(f.get("领域")))
                keywords = _extract_field_text(f.get("关键词"))
                crowd_words = _extract_field_text(f.get("人群词"))
                emotion = _normalize_emotion(_extract_field_text(f.get("情绪")))
                hot_reason = _extract_field_text(f.get("爆火原因"))
                graft_angle = _extract_field_text(f.get("嫁接角度"))
                topic_value = _infer_topic_value(_extract_field_text(f.get("选题价值")), platform_tier, domain, title)

                uk = _extract_field_text(f.get("唯一键"))
                if not uk:
                    uk = hashlib.md5(f"{date_str}|{source}|{title}".encode("utf-8")).hexdigest()

                row_tuple = (
                    uk, title, heat_raw or (str(heat_num) if heat_num else "-"), heat_num,
                    source, platform_code, platform_tier, rank_num, url_val, date_str,
                    domain, keywords, crowd_words, emotion, hot_reason, topic_value, graft_angle, synced_at
                )
                prev = dedup_map.get(uk)
                if not prev or heat_num >= prev[3]:
                    dedup_map[uk] = row_tuple

            rows_to_upsert.extend(dedup_map.values())

        conn = _db_conn()
        cur = conn.cursor()
        # 清理非目标近 N 天的旧记录与无日期假数据
        placeholders = ",".join(["?"] * len(target_dates))
        cur.execute(f"DELETE FROM trending_topics WHERE date_str NOT IN ({placeholders}) OR date_str = '' OR date_str IS NULL;", target_dates)

        cur.executemany(
            """
            INSERT OR REPLACE INTO trending_topics (
                unique_key, title, heat, heat_num, source, platform_code, platform_tier,
                rank_num, url, date_str, domain, keywords, crowd_words, emotion,
                hot_reason, topic_value, graft_angle, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            rows_to_upsert,
        )
        conn.commit()
        conn.close()

        meta = {
            "last_synced_at": synced_at,
            "synced_dates": target_dates,
            "total_records": len(rows_to_upsert),
            "error": "",
        }
        _save_meta(meta)
        finish_task_run(
            run_id,
            status="success",
            summary=f"同步 {', '.join(target_dates)} 共 {len(rows_to_upsert)} 条热点",
            output_data={"dates": target_dates, "total_records": len(rows_to_upsert), "nav_tab": "trending"},
            started_ts=started_ts,
        )
        return {"status": "success", **meta}
    except Exception as e:
        err_meta = _load_meta()
        err_meta["error"] = str(e)
        _save_meta(err_meta)
        finish_task_run(run_id, status="failed", error_msg=str(e), started_ts=started_ts)
        raise
    finally:
        _sync_lock.release()


def _extract_tokens_for_cluster(title: str, keywords: str) -> set:
    tokens = set()
    if keywords:
        for kw in re.split(r"[,，、\s]+", keywords):
            kw = kw.strip().lower()
            if len(kw) >= 2 and kw not in STOP_TOKENS:
                tokens.add(kw)
    # 补充标题里的英文/数字词与连续 2-gram 中文短片语
    clean_title = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (title or "").lower())
    for w in clean_title.split():
        if w and len(w) >= 2 and w not in STOP_TOKENS:
            if re.match(r"^[a-z0-9]+$", w):
                tokens.add(w)
            elif len(w) <= 6:
                tokens.add(w)
            else:
                for i in range(len(w) - 1):
                    bg = w[i : i + 2]
                    if bg not in STOP_TOKENS:
                        tokens.add(bg)
    return tokens


def _title_char_bigrams(title: str) -> set:
    clean = re.sub(r"[^\w\u4e00-\u9fff]", "", (title or "").lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _cluster_trending_items(items: list) -> list:
    """纯 Python 跨平台共振事件聚类（把多平台报道的同一事件聚合在一起）"""
    # 先按热度与价值排序，让代表标题优先选主流高热度标题
    sorted_items = sorted(
        items,
        key=lambda x: (
            1 if x["platform_tier"] == "mainstream" else 0,
            VALUE_WEIGHT.get(x["topic_value"], 1),
            x["heat_num"],
            -(x["rank_num"] or 999),
        ),
        reverse=True,
    )

    clusters = []
    # token -> list of cluster indices（倒排索引，保证千条数据毫秒级聚类）
    token_index = {}

    for item in sorted_items:
        tokens = _extract_tokens_for_cluster(item["title"], item["keywords"])
        bigrams = _title_char_bigrams(item["title"])

        candidate_scores = Counter()
        for tok in tokens:
            for c_idx in token_index.get(tok, ()):
                candidate_scores[c_idx] += 1

        matched_idx = None
        for c_idx, overlap in candidate_scores.most_common(6):
            cl = clusters[c_idx]
            # 同平台内部通常不是跨平台共振，若完全同标题也可以归并
            c_bigrams = cl["_bigrams"]
            union_len = len(bigrams | c_bigrams)
            jaccard = (len(bigrams & c_bigrams) / union_len) if union_len else 0.0
            if overlap >= 2 or jaccard >= 0.45:
                matched_idx = c_idx
                break

        if matched_idx is not None:
            cl = clusters[matched_idx]
            cl["items"].append(item)
            if item["source"] not in cl["platforms"]:
                cl["platforms"].append(item["source"])
            if item["heat_num"] > cl["max_heat_num"]:
                cl["max_heat_num"] = item["heat_num"]
                cl["max_heat"] = item["heat"]
            if not cl["graft_angle"] and item["graft_angle"]:
                cl["graft_angle"] = item["graft_angle"]
            if not cl["hot_reason"] and item["hot_reason"]:
                cl["hot_reason"] = item["hot_reason"]
            if VALUE_WEIGHT.get(item["topic_value"], 0) > VALUE_WEIGHT.get(cl["topic_value"], 0):
                cl["topic_value"] = item["topic_value"]
        else:
            c_idx = len(clusters)
            clusters.append({
                "cluster_id": f"c_{c_idx}",
                "rep_title": item["title"],
                "rep_url": item["url"],
                "date_str": item["date_str"],
                "platforms": [item["source"]],
                "max_heat": item["heat"],
                "max_heat_num": item["heat_num"],
                "domain": item["domain"],
                "emotion": item["emotion"],
                "topic_value": item["topic_value"],
                "keywords": item["keywords"],
                "crowd_words": item["crowd_words"],
                "hot_reason": item["hot_reason"],
                "graft_angle": item["graft_angle"],
                "items": [item],
                "_bigrams": bigrams,
            })
            for tok in list(tokens)[:12]:
                token_index.setdefault(tok, []).append(c_idx)

    result = []
    for cl in clusters:
        cl.pop("_bigrams", None)
        cl["platform_count"] = len(cl["platforms"])
        cl["is_niche_match"] = any(bool(it.get("is_niche_match")) for it in cl["items"])
        result.append(cl)

    # 优先排序：跨平台共振数越多越靠前，其次 S/A 级价值，其次最高热度
    result.sort(
        key=lambda c: (
            c["platform_count"],
            VALUE_WEIGHT.get(c["topic_value"], 1),
            c["max_heat_num"],
        ),
        reverse=True,
    )
    return result


@router.post("/api/trending/sync")
def trigger_trending_sync_endpoint():
    """手动触发立即从飞书同步近 3 天热点"""
    try:
        return sync_feishu_hotspots()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/trending")
def get_trending_endpoint(
    date: str = Query("all"),
    include_geek: bool = Query(False),
    hide_noise: bool = Query(True),
    domain: str = Query("all"),
    emotion: str = Query("all"),
    topic_value: str = Query("all"),
    q: str = Query(""),
):
    """获取近 3 天飞书热点、跨平台共振聚类与统计分布"""
    conn = _db_conn()
    try:
        cur = conn.cursor()
        available_dates = [
            r[0]
            for r in cur.execute(
                "SELECT DISTINCT date_str FROM trending_topics WHERE date_str != '' ORDER BY date_str DESC;"
            ).fetchall()
        ]
        total_in_db = cur.execute("SELECT COUNT(*) FROM trending_topics WHERE date_str != '';").fetchone()[0]

        # 获取当前博主库覆盖赛道，用于做交集提示
        my_categories = [
            r[0]
            for r in cur.execute(
                "SELECT DISTINCT category FROM bloggers WHERE category IS NOT NULL AND category != '' AND category != '待诊断' AND COALESCE(LOWER(platform), '') != 'inbox';"
            ).fetchall()
        ]

        where_clauses = ["date_str != ''"]
        params = []
        if date and date != "all":
            where_clauses.append("date_str = ?")
            params.append(date)
        if not include_geek:
            where_clauses.append("platform_tier != 'geek'")
        if hide_noise:
            where_clauses.append("topic_value != '过滤-低价值噪音'")
        if domain and domain != "all":
            where_clauses.append("domain = ?")
            params.append(domain)
        if emotion and emotion != "all":
            where_clauses.append("emotion = ?")
            params.append(emotion)
        if topic_value and topic_value != "all":
            where_clauses.append("topic_value = ?")
            params.append(topic_value)
        if q and q.strip():
            like_q = f"%{q.strip()}%"
            where_clauses.append("(title LIKE ? OR keywords LIKE ? OR graft_angle LIKE ? OR hot_reason LIKE ?)")
            params.extend([like_q, like_q, like_q, like_q])

        sql = f"""
            SELECT id, unique_key, title, heat, heat_num, source, platform_code, platform_tier,
                   rank_num, url, date_str, domain, keywords, crowd_words, emotion,
                   hot_reason, topic_value, graft_angle, synced_at
            FROM trending_topics
            WHERE {' AND '.join(where_clauses)}
            ORDER BY date_str DESC, heat_num DESC, rank_num ASC;
        """
        rows = [dict(r) for r in cur.execute(sql, params).fetchall()]
    finally:
        conn.close()

    # 统计分布与高频实体词
    domain_counter = Counter(r["domain"] or "其他" for r in rows)
    emotion_counter = Counter(r["emotion"] or "其他" for r in rows)
    kw_counter = Counter()
    for r in rows:
        for kw in re.split(r"[,，、\s]+", r.get("keywords") or ""):
            kw = kw.strip()
            if len(kw) >= 2 and kw not in STOP_TOKENS:
                kw_counter[kw] += 1

    # 交集匹配：判断热搜是否命中我方博主赛道关键词
    niche_tokens = set()
    for cat in my_categories:
        for seg in re.split(r"[/、，,\s]+", cat):
            seg = seg.strip()
            if len(seg) >= 2:
                niche_tokens.add(seg)
                for i in range(len(seg) - 1):
                    niche_tokens.add(seg[i : i + 2])

    matched_niche_count = 0
    for r in rows:
        haystack = f"{r.get('domain', '')} {r.get('keywords', '')} {r.get('title', '')}"
        is_hit = any(tok in haystack for tok in niche_tokens) if niche_tokens else False
        r["is_niche_match"] = is_hit
        if is_hit:
            matched_niche_count += 1

    clusters = _cluster_trending_items(rows)
    meta = _load_meta()
    meta["available_dates"] = available_dates
    meta["total_in_db"] = total_in_db
    meta["filtered_count"] = len(rows)

    return {
        "status": "success",
        "meta": meta,
        "stats": {
            "domains": [{"name": k, "count": v} for k, v in domain_counter.most_common(12)],
            "emotions": [{"name": k, "count": v} for k, v in emotion_counter.most_common(10)],
            "hot_keywords": [{"name": k, "count": v} for k, v in kw_counter.most_common(18)],
            "my_categories": my_categories,
            "matched_niche_count": matched_niche_count,
        },
        "clusters": clusters,
        "items": rows,
    }


def _trending_sync_loop():
    """后台动态巡检：按系统设置中的 feishu_hotspots_sync_hours 自动同步飞书热点"""
    time.sleep(15)
    while True:
        try:
            cfg = _load_config()
            sync_hours = int(cfg.get("feishu_hotspots_sync_hours") if cfg.get("feishu_hotspots_sync_hours") is not None else 2)
            base_token = _extract_feishu_base_token(cfg.get("feishu_hotspots_base_token") or "")
            app_id = (cfg.get("feishu_app_id") or "").strip()
            app_secret = (cfg.get("feishu_app_secret") or "").strip()

            if sync_hours > 0 and base_token and app_id and app_secret:
                conn = _db_conn()
                cnt = conn.execute("SELECT COUNT(*) FROM trending_topics WHERE date_str != '';").fetchone()[0]
                conn.close()
                meta = _load_meta()
                need_sync = cnt == 0
                if not need_sync and meta.get("last_synced_at"):
                    try:
                        last_dt = datetime.strptime(meta["last_synced_at"], "%Y-%m-%d %H:%M:%S")
                        if (datetime.now() - last_dt).total_seconds() >= sync_hours * 3600:
                            need_sync = True
                    except Exception:
                        need_sync = True
                elif not meta.get("last_synced_at"):
                    need_sync = True

                if need_sync:
                    res = sync_feishu_hotspots()
                    if res.get("status") == "success":
                        print(f"[TrendingSync] 自动同步飞书近 3 天热点完成: {res.get('synced_dates')} ({res.get('total_records')} 条)")
        except Exception as e:
            print(f"[TrendingSync] 自动同步跳过或失败: {e}")
        time.sleep(SYNC_POLL_STEP_SECONDS)


def start_trending_sync_monitor():
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True
    threading.Thread(target=_trending_sync_loop, daemon=True, name="feishu-trending-sync").start()
