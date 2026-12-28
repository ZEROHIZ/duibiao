"""
web/backend/services/motif_rules_store.py
核心职责：管理「长青母题判定标准与自动入库门槛」的可热更新持久化配置（存储于 data/config.json 的 motif_rules 节点）。
主要功能：
1. 提供 DEFAULT_MOTIF_RULES 默认标准（长青硬门槛清单、自动只存细节的 X 推文赛道、X 与对标爆款门槛、通用领域过滤词）。
2. 提供 get_motif_rules() / save_motif_rules() / reset_motif_rules()，复用 config_store.py 原子锁读写，修改后下次拆解即时生效。
3. 提供 format_evergreen_criteria_for_prompt()，将前端增删改后的标准动态拼接进第 2 轮母题守门提示词。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

try:
    from web.backend.services.config_store import CONFIG_LOCK, read_config_dict, write_config_dict
except ImportError:
    from services.config_store import CONFIG_LOCK, read_config_dict, write_config_dict

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")

DEFAULT_MOTIF_RULES: Dict[str, Any] = {
    "evergreen_criteria": [
        "符合大众需求 / SEO 搜索或刷到有强共鸣（极客小众工程技巧、单一工具冷门配置、空洞方法论一律判 detail_only）",
        "生活或工作里会经常重复遇到的共性问题与处境（不是一次性新闻或小概率偶发事件）",
        "去年或前年就已经反复火过（经受时间检验；今年新框架/新插件才冒出来的玩法严禁标 evergreen，只能 detail_only 或 short_term）",
    ],
    "auto_detail_only_x_domains": ["knowledge"],
    "auto_x_motif_min_bookmarks": 300,
    "auto_x_motif_min_likes": 1500,
    "auto_bench_motif_min_viral": 1.5,
    "auto_bench_motif_min_likes": 50000,
    "universal_niche_stopwords": ["通用", "全部", "大部分", "所有", "全赛道", "无", "暂无", "none", "all"],
}


def _clone_defaults() -> Dict[str, Any]:
    return {
        "evergreen_criteria": list(DEFAULT_MOTIF_RULES["evergreen_criteria"]),
        "auto_detail_only_x_domains": list(DEFAULT_MOTIF_RULES["auto_detail_only_x_domains"]),
        "auto_x_motif_min_bookmarks": int(DEFAULT_MOTIF_RULES["auto_x_motif_min_bookmarks"]),
        "auto_x_motif_min_likes": int(DEFAULT_MOTIF_RULES["auto_x_motif_min_likes"]),
        "auto_bench_motif_min_viral": float(DEFAULT_MOTIF_RULES["auto_bench_motif_min_viral"]),
        "auto_bench_motif_min_likes": int(DEFAULT_MOTIF_RULES["auto_bench_motif_min_likes"]),
        "universal_niche_stopwords": list(DEFAULT_MOTIF_RULES["universal_niche_stopwords"]),
    }


def _clean_int(val: Any, default: int, min_val: int = 0) -> int:
    try:
        return max(min_val, int(float(val)))
    except Exception:
        return default


def _clean_float(val: Any, default: float, min_val: float = 0.0) -> float:
    try:
        return max(min_val, round(float(val), 2))
    except Exception:
        return default


def normalize_motif_rules(raw: Any) -> Dict[str, Any]:
    """规整母题标准配置，缺失字段回退默认值；若用户主动清空 evergreen_criteria 则保留 []。"""
    defaults = _clone_defaults()
    src = raw if isinstance(raw, dict) else {}

    if "evergreen_criteria" in src and isinstance(src["evergreen_criteria"], list):
        criteria: List[str] = []
        seen = set()
        for item in src["evergreen_criteria"]:
            clean = str(item or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                criteria.append(clean[:240])
                if len(criteria) >= 20:
                    break
    else:
        criteria = defaults["evergreen_criteria"]

    if "auto_detail_only_x_domains" in src and isinstance(src["auto_detail_only_x_domains"], list):
        doms: List[str] = []
        seen_d = set()
        for item in src["auto_detail_only_x_domains"]:
            clean = str(item or "").strip().lower()
            if clean and clean not in seen_d:
                seen_d.add(clean)
                doms.append(clean)
    else:
        doms = defaults["auto_detail_only_x_domains"]

    if "universal_niche_stopwords" in src and isinstance(src["universal_niche_stopwords"], list):
        stops: List[str] = []
        seen_s = set()
        for item in src["universal_niche_stopwords"]:
            clean = str(item or "").strip().lower()
            if clean and clean not in seen_s:
                seen_s.add(clean)
                stops.append(clean)
    else:
        stops = defaults["universal_niche_stopwords"]

    return {
        "evergreen_criteria": criteria,
        "auto_detail_only_x_domains": doms,
        "auto_x_motif_min_bookmarks": _clean_int(
            src.get("auto_x_motif_min_bookmarks"),
            defaults["auto_x_motif_min_bookmarks"],
        ),
        "auto_x_motif_min_likes": _clean_int(
            src.get("auto_x_motif_min_likes"),
            defaults["auto_x_motif_min_likes"],
        ),
        "auto_bench_motif_min_viral": _clean_float(
            src.get("auto_bench_motif_min_viral"),
            defaults["auto_bench_motif_min_viral"],
        ),
        "auto_bench_motif_min_likes": _clean_int(
            src.get("auto_bench_motif_min_likes"),
            defaults["auto_bench_motif_min_likes"],
        ),
        "universal_niche_stopwords": stops,
    }


def get_motif_rules() -> Dict[str, Any]:
    """实时读取 data/config.json 中的母题判定标准与自动门槛配置。"""
    cfg = read_config_dict(CONFIG_PATH, raise_on_corrupt=False)
    return normalize_motif_rules(cfg.get("motif_rules") if isinstance(cfg, dict) else None)


def save_motif_rules(payload: Dict[str, Any]) -> Dict[str, Any]:
    """在 CONFIG_LOCK 下增量保存母题判定标准配置至 data/config.json。"""
    with CONFIG_LOCK:
        latest = read_config_dict(CONFIG_PATH, raise_on_corrupt=False)
        existing_rules = latest.get("motif_rules") if isinstance(latest.get("motif_rules"), dict) else {}
        merged_input = {**existing_rules, **(payload or {})}
        normalized = normalize_motif_rules(merged_input)
        latest["motif_rules"] = normalized
        write_config_dict(CONFIG_PATH, latest)
        return normalized


def reset_motif_rules() -> Dict[str, Any]:
    """将母题判定标准与自动门槛重置为默认值。"""
    defaults = _clone_defaults()
    with CONFIG_LOCK:
        latest = read_config_dict(CONFIG_PATH, raise_on_corrupt=False)
        latest["motif_rules"] = defaults
        write_config_dict(CONFIG_PATH, latest)
        return defaults


def format_evergreen_criteria_for_prompt(rules: Optional[Dict[str, Any]] = None) -> str:
    """将当前生效的长青母题标准清单格式化为可直接注入 LLM 提示词的编号列表。"""
    active = rules if isinstance(rules, dict) else get_motif_rules()
    criteria = active.get("evergreen_criteria") or []
    if not criteria:
        return "（当前未设置额外长青硬门槛，请结合大类规范合理判断 evergreen 与 short_term）"
    return "\n".join(f"{idx}. {line}" for idx, line in enumerate(criteria, 1))

