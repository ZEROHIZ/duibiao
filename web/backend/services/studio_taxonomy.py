"""
web/backend/services/studio_taxonomy.py
核心职责：Story Studio 与每日早报共用的插拔式领域分类与 Schema 注册中心。
主要功能：
1. 定义内置大类预设（story / business / knowledge / commentary），将工作流轨道（track: story / talk）、
   杂志色标（accent_color）、二级驱动标签、5 维要素语义、母题结构与 AI 提炼规范彻底从代码中解耦。
2. 提供 story_domains SQLite 表的初始化迁移、查询、自动 ID 增改、自定义大类删除（含孤儿素材迁移）与恢复默认预设函数。
3. 提供 resolve_domain_track()、resolve_domain_pack() 与 build_domain_prompt_context()，供 recommender / daily_briefing / story_ai 动态消费。
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

ELEMENT_KEYS = ("characters", "settings", "props", "conflicts", "quotes")
VALID_TRACKS = ("story", "talk")

# 杂志风 8 色预设色板
ACCENT_COLOR_PRESETS: List[Dict[str, str]] = [
    {"color": "#9E3B2B", "name": "赤陶红"},
    {"color": "#2D7A5E", "name": "松柏绿"},
    {"color": "#B06A22", "name": "赭石琥珀"},
    {"color": "#3D5B8A", "name": "藏青靛"},
    {"color": "#7E3F6B", "name": "梅子紫"},
    {"color": "#556B2F", "name": "橄榄绿"},
    {"color": "#8C5A3C", "name": "焦糖棕"},
    {"color": "#4A5568", "name": "墨岩灰"},
]

BUILTIN_DOMAINS: List[Dict[str, Any]] = [
    {
        "id": "story",
        "name": "故事剧情",
        "description": "情感、家庭、婆媳、职场、悬疑等叙事型内容，核心驱动是人物关系信息差与情绪反转。",
        "sort_order": 10,
        "enabled": 1,
        "is_builtin": 1,
        "track": "story",
        "accent_color": "#9E3B2B",
        "drive_label": "主打情绪",
        "drive_tags": ["解气打脸", "看哭破防", "气人憋屈", "搞笑反转", "悬疑吊胃口", "真实扎心"],
        "element_schema": [
            {
                "key": "characters",
                "label": "👤 人物关系",
                "placeholder": "每行一条，如：嘴硬心软的婆婆（表面嫌弃，实则留了十年前的老物件）",
            },
            {
                "key": "settings",
                "label": "🌆 场景氛围",
                "placeholder": "每行一条，如：雨夜大厂写字楼门口 / 深夜亮着灯的厨房灶台",
            },
            {
                "key": "props",
                "label": "🔑 3秒可视物件",
                "placeholder": "每行一条，如：外银内金的手镯 / 差两天满三年的过期酸奶",
            },
            {
                "key": "conflicts",
                "label": "⚡ 冲突与时间差",
                "placeholder": "每行一条，如：表面廉价敷衍 vs 切开露出高价真品",
            },
            {
                "key": "quotes",
                "label": "💬 原声金句",
                "placeholder": "每行一条，如：你把爱情变成了对抗，我像个嫌疑人",
            },
        ],
        "motif_schema": {
            "side_a_label": "谁受委屈/卡在哪",
            "side_b_label": "主角做了什么",
            "engine_label": "为啥让人看哭/解气",
        },
        "role_labels": {
            "auto_blend": "自由混融（全部要素）",
            "motif_engine": "核心母题模具（借冲突引擎换壳）",
            "main_story": "主故事底本（情节主线）",
            "characters": "只取人物与关系",
            "props": "只取可视物件",
            "conflicts": "只取冲突转折",
            "quotes": "只取原声金句",
        },
        "ai_guidelines": (
            "1. 只记具体物件、精确数字/时间差和原话，用大白话写清楚，别写小作文和文艺腔；\n"
            "2. 原声台词像真人在吵架或聊天一样自然，不许端着说教；\n"
            "3. 严禁出现“社会凝视”“羞耻符号”“伦理反杀”“情绪闭环”等学术或公文黑话。"
        ),
    },
    {
        "id": "business",
        "name": "商业财经",
        "description": "商业模式拆解、品牌兴衰、消费套路与赚钱逻辑，核心驱动是常识表象 vs 利益真相的认知反差。",
        "sort_order": 20,
        "enabled": 1,
        "is_builtin": 1,
        "track": "talk",
        "accent_color": "#B06A22",
        "drive_label": "爆点角度",
        "drive_tags": ["赚钱门道", "揭秘套路", "小本翻身", "为啥干黄了", "谁在背后赚", "风口避坑"],
        "element_schema": [
            {
                "key": "characters",
                "label": "🏢 主体与玩家",
                "placeholder": "每行一条，如：县城零食折扣店老板 / 上游白牌代工厂",
            },
            {
                "key": "settings",
                "label": "📊 商业场景/周期",
                "placeholder": "每行一条，如：社区临街30平米小店 / 消费降级下的下沉市场",
            },
            {
                "key": "props",
                "label": "💰 账本硬数字",
                "placeholder": "每行一条，如：4元柠檬水原料8毛、加盟商14个月回本、毛利率62%",
            },
            {
                "key": "conflicts",
                "label": "⚙️ 隐藏机制/利益链",
                "placeholder": "每行一条，如：前台靠低价引流不赚钱，后端靠供应链物料差价收割",
            },
            {
                "key": "quotes",
                "label": "💡 神类比与金句",
                "placeholder": "每行一条，如：加盟模式就是淘金热里卖铲子 / 利润是体脂率，现金流才是血液",
            },
        ],
        "motif_schema": {
            "side_a_label": "起手认知 / 现状",
            "side_b_label": "真相 / 关键门道",
            "engine_label": "核心看点",
        },
        "role_labels": {
            "auto_blend": "自由混融（全部要素）",
            "motif_engine": "核心认知模具（借商业反差引擎换行业）",
            "main_story": "主案例底本（完整案例脉络）",
            "characters": "只取商业玩家与定位",
            "props": "只取账本与硬数据",
            "conflicts": "只取隐藏机制与利益链",
            "quotes": "只取神类比金句",
        },
        "ai_guidelines": (
            "1. 必须保留具体的金额、比例、人数、时间（如单杯成本8毛、14个月回本），拒绝空话；\n"
            "2. 用摆摊开店的大白话解释钱怎么流动，严禁“稀薄流动性”“流动性错配”“概念滤镜”“双向收割”“底层逻辑”这类PPT公文词；\n"
            "3. 说清“大家以为靠啥赚钱，实际背后靠啥赚钱/坑在哪里”。"
        ),
    },
    {
        "id": "knowledge",
        "name": "知识干货",
        "description": "AI 工具、效率工作流、专业科普与实用避坑指南，核心驱动是“之前做错了 → 原来这么简单”。",
        "sort_order": 30,
        "enabled": 1,
        "is_builtin": 1,
        "track": "talk",
        "accent_color": "#2D7A5E",
        "drive_label": "实用价值",
        "drive_tags": ["其实做错了", "省事工具", "讲透原理", "省钱避坑", "照着就能做"],
        "element_schema": [
            {
                "key": "characters",
                "label": "🎯 目标人群",
                "placeholder": "每行一条，如：每天被重复整理表格拖累的运营新人",
            },
            {
                "key": "settings",
                "label": "🧩 痛点场景",
                "placeholder": "每行一条，如：周五下班前临时要出10张对比图",
            },
            {
                "key": "props",
                "label": "🛠 工具/关键数据",
                "placeholder": "每行一条，如：某免费插件参数 / 3步提示词模板 / 省时80%",
            },
            {
                "key": "conflicts",
                "label": "🔄 常见误区 vs 正解",
                "placeholder": "每行一条，如：90%的人一上来就写长提示词，其实应该先给2个反例",
            },
            {
                "key": "quotes",
                "label": "📌 记忆金句/口诀",
                "placeholder": "每行一条，如：先给边界再给目标，AI 才不会胡说八道",
            },
        ],
        "motif_schema": {
            "side_a_label": "原来的麻烦 / 错法",
            "side_b_label": "省事做法 / 正解",
            "engine_label": "关键一招",
        },
        "role_labels": {
            "auto_blend": "自由混融（全部要素）",
            "motif_engine": "核心教学模具（借误区纠偏结构换主题）",
            "main_story": "主教程底本（完整步骤流）",
            "characters": "只取目标人群痛点",
            "props": "只取工具与实测数据",
            "conflicts": "只取误区对比拆解",
            "quotes": "只取口诀与记忆金句",
        },
        "ai_guidelines": (
            "1. 直接点出大家常踩的坑或错误做法，别写“大家好今天聊聊”废话；\n"
            "2. 保留具体工具名、具体步骤和省了多少时间/钱的实测数字；\n"
            "3. 全程大白话，不用术语装高深。"
        ),
    },
    {
        "id": "commentary",
        "name": "观点锐评",
        "description": "社会热点吐槽、代际错位观察与现象级反讽拆台，核心驱动是替观众说出想说没说透的爽话。",
        "sort_order": 40,
        "enabled": 1,
        "is_builtin": 1,
        "track": "talk",
        "accent_color": "#3D5B8A",
        "drive_label": "吐槽角度",
        "drive_tags": ["犀利吐槽", "两代人代沟", "热点锐评", "打脸双标", "说出心里话"],
        "element_schema": [
            {
                "key": "characters",
                "label": "🗣 吐槽对象/人设",
                "placeholder": "每行一条，如：嘴上说为你好、实际只挑便宜货的亲戚",
            },
            {
                "key": "settings",
                "label": "🔥 热点/生活切片",
                "placeholder": "每行一条，如：同学群突然发来的砍一刀链接 / 周会画饼现场",
            },
            {
                "key": "props",
                "label": "📎 实锤槽点/细节",
                "placeholder": "每行一条，如：标价398却只值19的礼盒 / 凌晨2点发的工作群截图",
            },
            {
                "key": "conflicts",
                "label": "⚔️ 双标/反差矛盾",
                "placeholder": "每行一条，如：对自己抠搜省电，给直播间神医豪掷八千",
            },
            {
                "key": "quotes",
                "label": "🎙 爆梗金句",
                "placeholder": "每行一条，如：真正厉害的画饼，是连平底锅都要你自带",
            },
        ],
        "motif_schema": {
            "side_a_label": "表面现象 / 说法",
            "side_b_label": "实际情况 / 拆台",
            "engine_label": "共鸣落点",
        },
        "role_labels": {
            "auto_blend": "自由混融（全部要素）",
            "motif_engine": "核心吐槽模具（借反讽拆台结构）",
            "main_story": "主吐槽底本（完整观点线）",
            "characters": "只取槽点对象与人设",
            "props": "只取实锤切片细节",
            "conflicts": "只取双标反差对比",
            "quotes": "只取爆梗金句",
        },
        "ai_guidelines": (
            "1. 保留原话和生活里的具体尴尬切片，用平时跟朋友聊天吐槽的口吻写；\n"
            "2. 一句点破“嘴上说一套、背后干一套”的双标反差，别写公文社评腔。"
        ),
    },
]

_BUILTIN_MAP: Dict[str, Dict[str, Any]] = {d["id"]: d for d in BUILTIN_DOMAINS}


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def normalize_domain_id(raw_id: str) -> str:
    val = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw_id or "").strip().lower()).strip("_-")
    return val[:40]


def normalize_track(raw: Any, domain_id: str = "") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_TRACKS:
        return val
    dom = (domain_id or "").strip().lower()
    if dom in _BUILTIN_MAP:
        return str(_BUILTIN_MAP[dom].get("track") or "talk")
    return "story" if dom == "story" else "talk"


def normalize_accent_color(raw: Any, domain_id: str = "", track: str = "talk") -> str:
    val = str(raw or "").strip().upper()
    if re.fullmatch(r"#[0-9A-F]{6}", val):
        return val
    dom = (domain_id or "").strip().lower()
    if dom in _BUILTIN_MAP:
        return str(_BUILTIN_MAP[dom].get("accent_color") or "#4A5568")
    return "#9E3B2B" if track == "story" else "#4A5568"


def resolve_domain_track(conn: sqlite3.Connection, domain_id: Optional[str]) -> str:
    """根据 domain_id 从 story_domains 解析工作流轨道（story | talk）。"""
    key = (domain_id or "").strip().lower()
    if not key or key in ("all", "auto"):
        return "story" if key == "story" else "talk"
    try:
        row = conn.execute("SELECT track FROM story_domains WHERE id = ?", (key,)).fetchone()
        if row and str(row["track"] or "").strip().lower() in VALID_TRACKS:
            return str(row["track"]).strip().lower()
    except Exception:
        pass
    return normalize_track("", domain_id=key)


def normalize_drive_tags(raw: Any) -> List[str]:
    if isinstance(raw, str):
        items = [x.strip() for x in re.split(r"[,，、/|\n]+", raw) if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = []
    seen = set()
    out: List[str] = []
    for t in items:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def normalize_element_schema(raw: Any, fallback_schema: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    base = fallback_schema or BUILTIN_DOMAINS[0]["element_schema"]
    base_map = {item["key"]: dict(item) for item in base}
    incoming_map: Dict[str, Dict[str, str]] = {}

    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("key") in ELEMENT_KEYS:
                k = str(item["key"])
                incoming_map[k] = {
                    "key": k,
                    "label": str(item.get("label") or base_map[k]["label"]).strip(),
                    "placeholder": str(item.get("placeholder") or base_map[k]["placeholder"]).strip(),
                }
    elif isinstance(raw, dict):
        for k in ELEMENT_KEYS:
            val = raw.get(k)
            if isinstance(val, dict):
                incoming_map[k] = {
                    "key": k,
                    "label": str(val.get("label") or base_map[k]["label"]).strip(),
                    "placeholder": str(val.get("placeholder") or base_map[k]["placeholder"]).strip(),
                }
            elif isinstance(val, str) and val.strip():
                incoming_map[k] = {
                    "key": k,
                    "label": val.strip(),
                    "placeholder": base_map[k]["placeholder"],
                }

    return [incoming_map.get(k) or dict(base_map[k]) for k in ELEMENT_KEYS]


def normalize_motif_schema(raw: Any) -> Dict[str, str]:
    default_m = BUILTIN_DOMAINS[0]["motif_schema"]
    src = raw if isinstance(raw, dict) else {}
    return {
        "side_a_label": str(src.get("side_a_label") or default_m["side_a_label"]).strip(),
        "side_b_label": str(src.get("side_b_label") or default_m["side_b_label"]).strip(),
        "engine_label": str(src.get("engine_label") or default_m["engine_label"]).strip(),
    }


def normalize_role_labels(raw: Any) -> Dict[str, str]:
    default_r = BUILTIN_DOMAINS[0]["role_labels"]
    src = raw if isinstance(raw, dict) else {}
    out: Dict[str, str] = {}
    for k, dv in default_r.items():
        out[k] = str(src.get(k) or dv).strip()
    return out


def serialize_domain_row(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    dom_id = str(d["id"])
    track = normalize_track(d.get("track"), domain_id=dom_id)
    accent_color = normalize_accent_color(d.get("accent_color"), domain_id=dom_id, track=track)
    return {
        "id": dom_id,
        "name": d["name"],
        "description": d.get("description") or "",
        "sort_order": int(d.get("sort_order") or 100),
        "enabled": bool(int(d.get("enabled") if d.get("enabled") is not None else 1)),
        "is_builtin": bool(int(d.get("is_builtin") or 0)),
        "track": track,
        "accent_color": accent_color,
        "drive_label": d.get("drive_label") or "驱动标签",
        "drive_tags": normalize_drive_tags(_safe_json_loads(d.get("drive_tags_json"), [])),
        "element_schema": normalize_element_schema(_safe_json_loads(d.get("element_schema_json"), [])),
        "motif_schema": normalize_motif_schema(_safe_json_loads(d.get("motif_schema_json"), {})),
        "role_labels": normalize_role_labels(_safe_json_loads(d.get("role_labels_json"), {})),
        "ai_guidelines": d.get("ai_guidelines") or "",
        "created_at": d.get("created_at") or "",
        "updated_at": d.get("updated_at") or "",
    }


_LEGACY_PLAIN_TAG_TRIGGERS = {
    "story": {"爽感打脸", "温情破防", "委屈争议"},
    "business": {"盈利错位", "黑箱祛魅", "崩塌复盘"},
    "knowledge": {"反常识纠偏", "避雷清单"},
    "commentary": {"代际错位", "反讽拆台"},
}

_LEGACY_MOTIF_SIDE_A_TRIGGERS = {
    "A方立场（各自有理）",
    "大众常识（表面认知）",
    "常见误区（旧做法）",
    "表面说辞/现象",
    "表层认知",
    "底层机制",
    "A方怎么想",
    "大家以为",
    "常见错法",
    "嘴上说的",
    "起手状态",
}


def ensure_default_domains(conn: sqlite3.Connection) -> None:
    """幂等写入内置大类插件，补齐 track/accent_color，并将未手工改动的旧版黑话标签与旧版母题字段平滑升级为直白版本。"""
    for item in BUILTIN_DOMAINS:
        conn.execute(
            """
            INSERT OR IGNORE INTO story_domains (
                id, name, description, sort_order, enabled, is_builtin,
                track, accent_color,
                drive_label, drive_tags_json, element_schema_json,
                role_labels_json, motif_schema_json, ai_guidelines
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["id"],
                item["name"],
                item["description"],
                int(item["sort_order"]),
                int(item["enabled"]),
                int(item["is_builtin"]),
                item["track"],
                item["accent_color"],
                item["drive_label"],
                json.dumps(item["drive_tags"], ensure_ascii=False),
                json.dumps(item["element_schema"], ensure_ascii=False),
                json.dumps(item["role_labels"], ensure_ascii=False),
                json.dumps(item["motif_schema"], ensure_ascii=False),
                item["ai_guidelines"],
            ),
        )
        # 若内置大类仍保留旧版黑话标签、旧版公文腔母题字段或缺少 track/accent_color，平滑升级
        row = conn.execute(
            "SELECT track, accent_color, drive_tags_json, motif_schema_json FROM story_domains WHERE id = ?",
            (item["id"],),
        ).fetchone()
        if row:
            cur_track = str(row["track"] or "").strip().lower()
            cur_color = str(row["accent_color"] or "").strip()
            if cur_track not in VALID_TRACKS or not cur_color:
                conn.execute(
                    """
                    UPDATE story_domains
                    SET track = ?, accent_color = ?
                    WHERE id = ?
                    """,
                    (
                        item["track"] if not cur_color else (cur_track if cur_track in VALID_TRACKS else item["track"]),
                        cur_color or item["accent_color"],
                        item["id"],
                    ),
                )
            cur_tags = set(normalize_drive_tags(_safe_json_loads(row["drive_tags_json"], [])))
            legacy_markers = _LEGACY_PLAIN_TAG_TRIGGERS.get(item["id"], set())
            cur_motif = _safe_json_loads(row["motif_schema_json"], {})
            cur_side_a = str(cur_motif.get("side_a_label") or "").strip() if isinstance(cur_motif, dict) else ""
            if cur_tags and cur_tags & legacy_markers:
                conn.execute(
                    """
                    UPDATE story_domains
                    SET drive_label = ?, drive_tags_json = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND is_builtin = 1
                    """,
                    (
                        item["drive_label"],
                        json.dumps(item["drive_tags"], ensure_ascii=False),
                        item["id"],
                    ),
                )
            if cur_side_a in _LEGACY_MOTIF_SIDE_A_TRIGGERS or not cur_side_a:
                conn.execute(
                    """
                    UPDATE story_domains
                    SET motif_schema_json = ?, ai_guidelines = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND is_builtin = 1
                    """,
                    (
                        json.dumps(item["motif_schema"], ensure_ascii=False),
                        item["ai_guidelines"],
                        item["id"],
                    ),
                )

    # 历史自定义行兜底补全 track 与 accent_color
    extra_rows = conn.execute("SELECT id, track, accent_color FROM story_domains").fetchall()
    for er in extra_rows:
        eid = str(er["id"])
        et = str(er["track"] or "").strip().lower()
        ec = str(er["accent_color"] or "").strip()
        fixed_t = normalize_track(et, domain_id=eid)
        fixed_c = normalize_accent_color(ec, domain_id=eid, track=fixed_t)
        if et != fixed_t or not ec:
            conn.execute(
                "UPDATE story_domains SET track = ?, accent_color = ? WHERE id = ?",
                (fixed_t, fixed_c, eid),
            )
    conn.commit()


def list_domains(conn: sqlite3.Connection, include_disabled: bool = False) -> List[Dict[str, Any]]:
    where = "" if include_disabled else "WHERE COALESCE(enabled, 1) = 1"
    rows = conn.execute(
        f"SELECT * FROM story_domains {where} ORDER BY sort_order ASC, is_builtin DESC, created_at ASC"
    ).fetchall()
    return [serialize_domain_row(r) for r in rows]


def get_domain(conn: sqlite3.Connection, domain_id: str) -> Optional[Dict[str, Any]]:
    key = (domain_id or "").strip().lower()
    if not key:
        return None
    row = conn.execute("SELECT * FROM story_domains WHERE id = ?", (key,)).fetchone()
    return serialize_domain_row(row) if row else None


def resolve_domain_pack(conn: sqlite3.Connection, domain_id: Optional[str]) -> Dict[str, Any]:
    """根据 domain_id 解析大类配置包；找不到时安全回退至 story 或第一个可用大类。"""
    key = (domain_id or "").strip().lower()
    if key and key != "auto":
        found = get_domain(conn, key)
        if found:
            return found
    story = get_domain(conn, "story")
    if story:
        return story
    all_doms = list_domains(conn, include_disabled=True)
    if all_doms:
        return all_doms[0]
    return copy.deepcopy(BUILTIN_DOMAINS[0])


def _generate_custom_domain_id(conn: sqlite3.Connection) -> str:
    for _ in range(12):
        candidate = f"custom_{uuid.uuid4().hex[:6]}"
        if not get_domain(conn, candidate):
            return candidate
    return f"custom_{uuid.uuid4().hex[:10]}"


def upsert_domain(conn: sqlite3.Connection, payload: Dict[str, Any], create_only: bool = False) -> Dict[str, Any]:
    raw_id = str(payload.get("id") or "").strip().lower()
    if not raw_id and create_only:
        dom_id = _generate_custom_domain_id(conn)
    else:
        dom_id = normalize_domain_id(raw_id)
    if not dom_id or dom_id in ("all", "auto", "none"):
        raise ValueError("大类标识 (id) 仅支持英文/数字/下划线/短横线，且不能为 all / auto / none")

    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("大类显示名称不能为空")

    existing = get_domain(conn, dom_id)
    if create_only and existing:
        raise ValueError(f"大类标识 '{dom_id}' 已存在")

    is_builtin = 1 if (existing and existing["is_builtin"]) or (dom_id in _BUILTIN_MAP) else 0
    raw_track = payload.get("track")
    if raw_track and str(raw_track).strip().lower() in VALID_TRACKS:
        track = str(raw_track).strip().lower()
    elif existing and existing.get("track") in VALID_TRACKS:
        track = str(existing["track"])
    else:
        track = normalize_track("", domain_id=dom_id)

    raw_color = payload.get("accent_color")
    if raw_color and re.fullmatch(r"#[0-9A-Fa-f]{6}", str(raw_color).strip()):
        accent_color = str(raw_color).strip().upper()
    elif existing and existing.get("accent_color"):
        accent_color = normalize_accent_color(existing["accent_color"], domain_id=dom_id, track=track)
    else:
        accent_color = normalize_accent_color("", domain_id=dom_id, track=track)

    preset_tpl = _BUILTIN_MAP["story"] if track == "story" else _BUILTIN_MAP["knowledge"]
    has_drive_tags = "drive_tags" in payload and bool(payload.get("drive_tags"))
    has_elem_schema = "element_schema" in payload and bool(payload.get("element_schema"))
    has_motif_schema = "motif_schema" in payload and bool(payload.get("motif_schema"))
    has_role_labels = "role_labels" in payload and bool(payload.get("role_labels"))

    drive_label = str(
        payload.get("drive_label")
        or (existing or {}).get("drive_label")
        or preset_tpl["drive_label"]
    ).strip()
    drive_tags = normalize_drive_tags(
        payload.get("drive_tags")
        if has_drive_tags
        else ((existing or {}).get("drive_tags") if existing else preset_tpl["drive_tags"])
    )
    elem_schema = normalize_element_schema(
        payload.get("element_schema") if has_elem_schema else (existing or {}).get("element_schema"),
        fallback_schema=(existing or {}).get("element_schema") or preset_tpl["element_schema"],
    )
    motif_schema = normalize_motif_schema(
        payload.get("motif_schema")
        if has_motif_schema
        else ((existing or {}).get("motif_schema") or preset_tpl["motif_schema"])
    )
    role_labels = normalize_role_labels(
        payload.get("role_labels")
        if has_role_labels
        else ((existing or {}).get("role_labels") or preset_tpl["role_labels"])
    )
    description = str(
        payload["description"]
        if "description" in payload and payload["description"] is not None
        else (existing or {}).get("description", "")
    ).strip()
    ai_guidelines = str(
        payload["ai_guidelines"]
        if "ai_guidelines" in payload and payload["ai_guidelines"] is not None and str(payload["ai_guidelines"]).strip()
        else ((existing or {}).get("ai_guidelines") if existing else preset_tpl["ai_guidelines"])
    ).strip()
    if payload.get("sort_order") is not None:
        sort_order = int(payload.get("sort_order"))
    elif existing:
        sort_order = int(existing.get("sort_order") or 100)
    else:
        max_row = conn.execute("SELECT COALESCE(MAX(sort_order), 40) AS mx FROM story_domains").fetchone()
        sort_order = int(max_row["mx"] or 40) + 10
    enabled = 1 if payload.get("enabled", True if not existing else existing.get("enabled", True)) else 0

    if existing:
        conn.execute(
            """
            UPDATE story_domains
            SET name = ?, description = ?, sort_order = ?, enabled = ?,
                track = ?, accent_color = ?,
                drive_label = ?, drive_tags_json = ?, element_schema_json = ?,
                role_labels_json = ?, motif_schema_json = ?, ai_guidelines = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                name,
                description,
                sort_order,
                enabled,
                track,
                accent_color,
                drive_label,
                json.dumps(drive_tags, ensure_ascii=False),
                json.dumps(elem_schema, ensure_ascii=False),
                json.dumps(role_labels, ensure_ascii=False),
                json.dumps(motif_schema, ensure_ascii=False),
                ai_guidelines,
                dom_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO story_domains (
                id, name, description, sort_order, enabled, is_builtin,
                track, accent_color,
                drive_label, drive_tags_json, element_schema_json,
                role_labels_json, motif_schema_json, ai_guidelines
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dom_id,
                name,
                description,
                sort_order,
                enabled,
                is_builtin,
                track,
                accent_color,
                drive_label,
                json.dumps(drive_tags, ensure_ascii=False),
                json.dumps(elem_schema, ensure_ascii=False),
                json.dumps(role_labels, ensure_ascii=False),
                json.dumps(motif_schema, ensure_ascii=False),
                ai_guidelines,
            ),
        )
    conn.commit()
    return get_domain(conn, dom_id) or copy.deepcopy(BUILTIN_DOMAINS[0])


def delete_custom_domain(conn: sqlite3.Connection, domain_id: str, migrate_to: str = "") -> Dict[str, Any]:
    dom = get_domain(conn, domain_id)
    if not dom:
        raise KeyError("大类插件不存在")
    if dom["is_builtin"]:
        raise ValueError("内置大类不允许物理删除，如需隐藏请将其设为「停用」")

    dom_id = dom["id"]
    target_cand = (migrate_to or "").strip().lower()
    target_dom = ""
    if target_cand and target_cand != dom_id and get_domain(conn, target_cand):
        target_dom = target_cand
    else:
        for fallback_id in ("story", "knowledge", "business", "commentary"):
            if fallback_id != dom_id and get_domain(conn, fallback_id):
                target_dom = fallback_id
                break
        if not target_dom:
            other = conn.execute("SELECT id FROM story_domains WHERE id != ? ORDER BY sort_order ASC LIMIT 1", (dom_id,)).fetchone()
            target_dom = str(other["id"]) if other else "story"

    cur_m = conn.execute("UPDATE story_materials SET domain = ? WHERE domain = ?", (target_dom, dom_id))
    cur_f = conn.execute("UPDATE story_frameworks SET domain = ? WHERE domain = ?", (target_dom, dom_id))
    cur_fu = conn.execute("UPDATE story_fusions SET domain = ? WHERE domain = ?", (target_dom, dom_id))
    cur_c = conn.execute("DELETE FROM content_domain_cache WHERE domain = ?", (dom_id,))
    conn.execute("DELETE FROM story_domains WHERE id = ?", (dom_id,))
    conn.commit()
    return {
        "deleted": dom_id,
        "migrated_to": target_dom,
        "materials": int(cur_m.rowcount or 0),
        "frameworks": int(cur_f.rowcount or 0),
        "fusions": int(cur_fu.rowcount or 0),
        "cache_cleared": int(cur_c.rowcount or 0),
    }


def reset_builtin_domains(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """将内置大类（story / business / knowledge / commentary）恢复为默认配置，保留用户自定义大类。"""
    for item in BUILTIN_DOMAINS:
        conn.execute(
            """
            INSERT INTO story_domains (
                id, name, description, sort_order, enabled, is_builtin,
                track, accent_color,
                drive_label, drive_tags_json, element_schema_json,
                role_labels_json, motif_schema_json, ai_guidelines
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                sort_order = excluded.sort_order,
                enabled = excluded.enabled,
                is_builtin = 1,
                track = excluded.track,
                accent_color = excluded.accent_color,
                drive_label = excluded.drive_label,
                drive_tags_json = excluded.drive_tags_json,
                element_schema_json = excluded.element_schema_json,
                role_labels_json = excluded.role_labels_json,
                motif_schema_json = excluded.motif_schema_json,
                ai_guidelines = excluded.ai_guidelines,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                item["id"],
                item["name"],
                item["description"],
                int(item["sort_order"]),
                int(item["enabled"]),
                1,
                item["track"],
                item["accent_color"],
                item["drive_label"],
                json.dumps(item["drive_tags"], ensure_ascii=False),
                json.dumps(item["element_schema"], ensure_ascii=False),
                json.dumps(item["role_labels"], ensure_ascii=False),
                json.dumps(item["motif_schema"], ensure_ascii=False),
                item["ai_guidelines"],
            ),
        )
    conn.commit()
    return list_domains(conn, include_disabled=True)


def build_domain_prompt_context(domain_pack: Dict[str, Any]) -> Dict[str, Any]:
    """将大类配置渲染为给 LLM Prompt 直接注入的语义上下文。"""
    schema = domain_pack.get("element_schema") or BUILTIN_DOMAINS[0]["element_schema"]
    elem_lines = "\n".join(
        f'- "{e["key"]}": {e["label"]}（示例：{e.get("placeholder", "")}）' for e in schema
    )
    elem_label_map = {e["key"]: e["label"] for e in schema}
    motif_schema = normalize_motif_schema(domain_pack.get("motif_schema"))
    drive_tags = domain_pack.get("drive_tags") or []
    return {
        "id": domain_pack.get("id") or "story",
        "name": domain_pack.get("name") or "故事剧情",
        "description": domain_pack.get("description") or "",
        "drive_label": domain_pack.get("drive_label") or "驱动标签",
        "drive_tags": drive_tags,
        "drive_tags_str": " / ".join(drive_tags) if drive_tags else "自定义驱动",
        "elem_lines": elem_lines,
        "elem_label_map": elem_label_map,
        "motif_schema": motif_schema,
        "ai_guidelines": (domain_pack.get("ai_guidelines") or "").strip(),
    }

