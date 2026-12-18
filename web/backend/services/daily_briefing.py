"""
web/backend/services/daily_briefing.py
核心职责：提供按大类完全隔离的「每日精选早报」生成、自动判类缓存、事件聚类与三栏快照持久化服务。
主要功能：
1. 自动判类与持久缓存（classify_and_cache_domains）：对尚未归类的候选条目批量调用轻量 LLM 判定所属赛道（story/business/knowledge/commentary/none）并写入 content_domain_cache，一次判类长期复用。
2. 规则预聚类（_cluster_candidates）：将同一热点/工具的多条推文或热搜归入同一事件簇，避免同事件刷屏。
3. 单类目多轮完整正文三栏策划（_curate_domain_briefing_with_llm）：仅围绕当前目标赛道逐批审阅完整正文，先判 keep: true/false 淘汰跑偏与水货，再精准分流至「爆款对标案例 / 今日风向与新玩法 / 顺手收库的实操细节」。
4. 每日按赛道快照存取：支持单类目独立重刷、往期翻阅，以及单行待看/星标/完成/跳过状态按类目隔离持久化。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

try:
    from web.backend.database import get_db_connection, init_db
    from web.backend.services.prompt_store import (
        DEFAULT_DAILY_BRIEFING_PROMPT,
        DEFAULT_DOMAIN_CLASSIFY_PROMPT,
        DEFAULT_STORY_BRIEFING_PROMPT,
        get_prompt,
    )
    from web.backend.services.recommender import (
        _char_bigrams,
        _extract_x_photo_url,
        _infer_domain,
        _load_app_cfg,
        _safe_json_loads,
        build_recommendations,
        get_domain_effective_config,
        get_rec_config,
        record_recommendation_feedback,
    )
    from web.backend.services.story_ai import _extract_json_block, _run_llm, resolve_engine
    from web.backend.services.studio_taxonomy import list_domains, resolve_domain_track
    from web.backend.services.task_logger import create_task_run, finish_task_run
except ImportError:
    from database import get_db_connection, init_db
    from services.prompt_store import (
        DEFAULT_DAILY_BRIEFING_PROMPT,
        DEFAULT_DOMAIN_CLASSIFY_PROMPT,
        DEFAULT_STORY_BRIEFING_PROMPT,
        get_prompt,
    )
    from services.recommender import (
        _char_bigrams,
        _extract_x_photo_url,
        _infer_domain,
        _load_app_cfg,
        _safe_json_loads,
        build_recommendations,
        get_domain_effective_config,
        get_rec_config,
        record_recommendation_feedback,
    )
    from services.story_ai import _extract_json_block, _run_llm, resolve_engine
    from services.studio_taxonomy import list_domains, resolve_domain_track
    from services.task_logger import create_task_run, finish_task_run

_pregen_lock = threading.Lock()

_ASCII_STOPWORDS = {
    "this", "that", "with", "from", "have", "your", "they", "will", "just", "here",
    "into", "more", "than", "make", "made", "what", "when", "where", "which", "about",
    "most", "best", "first", "using", "used", "over", "only", "also", "then", "them",
    "some", "good", "very", "like", "know", "really", "could", "should", "would",
    "introducing", "today", "there", "these", "those", "their", "every", "never",
    "always", "build", "built", "create", "tools", "tool", "model", "https", "http",
}

PLAN_B_SECTIONS = ("benchmark_cases", "trends_plays", "actionable_details")


def _extract_entity_signatures(text: str) -> Tuple[set, set]:
    """提取英文实体词组与中文 2-gram 集合，用于同事件归组。"""
    lower = re.sub(r"https?://\S+", " ", (text or "").lower())
    words = [w for w in re.findall(r"[a-z0-9]{2,}", lower) if w not in _ASCII_STOPWORDS]
    phrases = set()
    for i in range(len(words) - 1):
        phrases.add(f"{words[i]} {words[i + 1]}")
    rare_words = {w for w in words if len(w) >= 4}
    zh_bg = _char_bigrams(re.sub(r"[a-z0-9\s]+", "", lower))
    return phrases | rare_words, zh_bg


def _cluster_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按事件/实体相似度将候选条目归组，避免同一事件霸占多个推荐位。"""
    clusters: List[Dict[str, Any]] = []
    for it in candidates:
        text_sig = f"{it.get('title', '')} {(it.get('preview', '') or '')[:120]}"
        ents, zhs = _extract_entity_signatures(text_sig)
        phrase_ents = {e for e in ents if " " in e}

        matched_cluster = None
        for cl in clusters:
            cl_phrases = cl["_phrase_ents"]
            cl_ents = cl["_ents"]
            cl_zhs = cl["_zhs"]

            if phrase_ents & cl_phrases:
                matched_cluster = cl
                break
            common_rare = ents & cl_ents
            if len(common_rare) >= 2:
                matched_cluster = cl
                break
            if zhs and cl_zhs:
                sim = len(zhs & cl_zhs) / max(1, min(len(zhs), len(cl_zhs)))
                if sim >= 0.42:
                    matched_cluster = cl
                    break

        if matched_cluster:
            if len(matched_cluster["sub_items"]) < 4:
                matched_cluster["sub_items"].append(it)
            matched_cluster["_ents"] |= ents
            matched_cluster["_phrase_ents"] |= phrase_ents
        else:
            clusters.append(
                {
                    "primary": it,
                    "sub_items": [],
                    "_ents": set(ents),
                    "_phrase_ents": set(phrase_ents),
                    "_zhs": set(zhs),
                }
            )
    return clusters


def _format_metric_summary(it: Dict[str, Any]) -> str:
    m = it.get("metrics") or {}
    parts: List[str] = []
    if m.get("viral_multiple"):
        parts.append(f"超均赞 {m['viral_multiple']}x")
    if m.get("likes") and int(m["likes"]) >= 1000:
        likes = int(m["likes"])
        parts.append(f"赞 {round(likes / 10000, 1)}万" if likes >= 10000 else f"赞 {likes}")
    if m.get("bookmarks"):
        parts.append(f"收藏 {m['bookmarks']}")
    if m.get("rank_num") and int(m["rank_num"]) < 99:
        parts.append(f"热榜 #{m['rank_num']}")
    return " · ".join(parts) or (it.get("reasons") or [""])[0]


def _pack_source_snapshot(it: Dict[str, Any]) -> Dict[str, Any]:
    m = it.get("metrics") or {}
    return {
        "item_key": it["item_key"],
        "source_type": it["source_type"],
        "source_label": it.get("source_label", ""),
        "blogger_name": it.get("blogger_name") or (it.get("meta") or {}).get("blogger_name", ""),
        "item_id": str(it["item_id"]),
        "raw_title": it.get("title", ""),
        "full_content": str(it.get("full_content") or it.get("preview") or "")[:2400],
        "media_url": str(it.get("media_url") or ""),
        "published_at": str(it.get("published_at") or ""),
        "has_transcript": bool(it.get("has_transcript")),
        "transcript_chars": int(it.get("transcript_chars") or 0),
        "score": int(it.get("score") or 0),
        "viral_multiple": float(m.get("viral_multiple") or 0.0),
        "bookmark_ratio": float(m.get("bookmark_ratio") or 0.0),
        "likes": int(m.get("likes") or 0),
        "bookmarks": int(m.get("bookmarks") or 0),
        "url": it.get("url", ""),
        "domain": it.get("domain", "") or "story",
        "domain_locked": bool(it.get("domain_locked")),
        "domain_name": it.get("domain_name", ""),
        "metrics_text": _format_metric_summary(it),
        "needs_video_extract": bool(it.get("needs_video_extract")),
        "extracted_framework_id": int(it.get("extracted_framework_id") or 0),
        "already_ingested": bool(it.get("already_ingested")),
        "matched_motif_id": int(it.get("matched_motif_id") or 0),
        "matched_motif_title": it.get("matched_motif_title", ""),
        "meta": it.get("meta") or {},
    }


def classify_and_cache_domains(
    conn: sqlite3.Connection,
    candidates: List[Dict[str, Any]],
    cfg: Dict[str, Any],
    allowed_domain_ids: List[str],
    dom_name_map: Dict[str, str],
    dom_desc_map: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """
    批量自动判定未入缓存条目的内容所属大类（story/business/knowledge/commentary/none）并持久写入 content_domain_cache。
    - 无需人工提前给博主或 X List 分类，单条内容独立判类。
    - LLM 不可用时仅在内存中用规则保底推断，不污染持久化缓存表。
    """
    if not candidates:
        return {}

    cache_map: Dict[str, str] = {}
    for cr in conn.execute("SELECT item_key, domain FROM content_domain_cache").fetchall():
        cache_map[str(cr["item_key"])] = str(cr["domain"] or "").strip().lower()

    uncached = [
        it
        for it in candidates
        if it.get("item_key") and not it.get("domain_locked") and it["item_key"] not in cache_map
    ][:75]
    valid_doms = {str(d).strip().lower() for d in allowed_domain_ids if str(d).strip()} | {"none"}

    if uncached:
        app_cfg = _load_app_cfg()
        eng_choice = cfg.get("auto_engine") or "auto"
        mod_choice = cfg.get("auto_model") or None
        try:
            resolved_eng = resolve_engine(eng_choice, app_cfg)
        except Exception:
            resolved_eng = ""

        if resolved_eng:
            sys_prompt = get_prompt("daily_briefing_classify_domains", DEFAULT_DOMAIN_CLASSIFY_PROMPT)
            desc_map = dom_desc_map or {}
            hint_lines: List[str] = []
            for did in allowed_domain_ids:
                d_name = dom_name_map.get(did, did)
                d_desc = str(desc_map.get(did) or "").strip()
                if d_desc:
                    hint_lines.append(f"- {did}（{d_name}）：{d_desc}")
                else:
                    hint_lines.append(f"- {did}: {d_name}")
            dom_hints = "\n".join(hint_lines)
            batches = [uncached[i : i + 25] for i in range(0, len(uncached), 25)]

            def _run_cls_batch(batch: List[Dict[str, Any]]) -> Dict[str, str]:
                lines = []
                for it in batch:
                    prev = str(it.get("preview") or it.get("title") or "").replace("\n", " ")[:140]
                    lines.append(f"- key={it['item_key']} | {it.get('source_label', '')} | 标题：{it.get('title', '')} | 摘要：{prev}")
                user_prompt = f"""可选内容赛道 ID：
{dom_hints}
- none: 纯娱乐八卦、广告抽奖、无干货的标题党或噪音

请批量判定以下 {len(batch)} 条情报所属赛道，严格返回 JSON：
{{
  "items": [
    {{"key": "note:123", "domain": "story"}}
  ]
}}

待判定列表：
{chr(10).join(lines)}"""
                raw = _run_llm(resolved_eng, app_cfg, sys_prompt, user_prompt, expect_json=True, model_override=mod_choice)
                parsed = _extract_json_block(raw) if isinstance(raw, str) else {}
                rows = parsed.get("items") if isinstance(parsed, dict) and isinstance(parsed.get("items"), list) else []
                res: Dict[str, str] = {}
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    k = str(row.get("key") or "").strip()
                    d = str(row.get("domain") or "").strip().lower()
                    if k and d in valid_doms:
                        res[k] = d
                return res

            new_entries: Dict[str, str] = {}
            if resolved_eng == "openai" and len(batches) > 1:
                with ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
                    futs = [pool.submit(_run_cls_batch, b) for b in batches]
                    for fut in as_completed(futs):
                        try:
                            new_entries.update(fut.result() or {})
                        except Exception:
                            pass
            else:
                for b in batches:
                    try:
                        new_entries.update(_run_cls_batch(b) or {})
                    except Exception:
                        pass

            if new_entries:
                conn.executemany(
                    """
                    INSERT INTO content_domain_cache (item_key, domain, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(item_key) DO UPDATE SET
                        domain = excluded.domain,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    list(new_entries.items()),
                )
                conn.commit()
                cache_map.update(new_entries)

    for it in candidates:
        if it.get("domain_locked"):
            dom = it.get("domain") or "story"
        else:
            k = it.get("item_key", "")
            if k in cache_map:
                dom = cache_map[k]
            else:
                dom = it.get("domain") or _infer_domain(f"{it.get('title', '')} {it.get('preview', '')}", "")
        it["domain"] = dom
        it["domain_name"] = "噪音/无关" if dom == "none" else dom_name_map.get(dom, dom or "待判定")
        if isinstance(it.get("meta"), dict):
            it["meta"]["domain"] = dom
    return cache_map


def clear_recent_domain_cache(conn: sqlite3.Connection, days: int = 7, only_domain: str = "") -> int:
    """按需清理近 N 天（或指定赛道）的自动判类缓存，供新增/修改赛道后重新分流；不影响手动锁定来源。"""
    days_val = int(days or 0)
    dom = (only_domain or "").strip().lower()
    clauses: List[str] = []
    params: List[Any] = []
    if days_val > 0:
        clauses.append("updated_at >= datetime('now', ?)")
        params.append(f"-{days_val} days")
    if dom:
        clauses.append("domain = ?")
        params.append(dom)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    cur = conn.execute(f"DELETE FROM content_domain_cache {where_sql}", tuple(params))
    conn.commit()
    return int(cur.rowcount or 0)


def _is_trending_card(card: Any) -> bool:
    if not isinstance(card, dict):
        return False
    src = card.get("source")
    if isinstance(src, dict):
        st = str(src.get("source_type") or "").strip().lower()
        if st in ("trending", "trend"):
            return True
        if str(src.get("item_key") or "").startswith("trend:"):
            return True
    return False


def _strip_trending_cards(sections: Dict[str, List[Dict[str, Any]]]) -> Tuple[Dict[str, List[Dict[str, Any]]], int]:
    """清理历史早报快照中混入的全网热点卡片及子项，确保早报仅保留对标博主与 X 情报。"""
    removed = 0
    cleaned: Dict[str, List[Dict[str, Any]]] = {}
    for sec, cards in (sections or {}).items():
        if not isinstance(cards, list):
            cleaned[sec] = []
            continue
        out_list: List[Dict[str, Any]] = []
        for card in cards:
            if _is_trending_card(card):
                removed += 1
                continue
            plays = card.get("plays")
            if isinstance(plays, list) and plays:
                kept_plays = [p for p in plays if not _is_trending_card(p)]
                if len(kept_plays) != len(plays):
                    card = dict(card)
                    card["plays"] = kept_plays
            out_list.append(card)
        cleaned[sec] = out_list
    return cleaned, removed


def _build_fallback_domain_briefing(
    clusters: List[Dict[str, Any]],
    target_domain: str,
    dom_name_map: Dict[str, str],
    track: str = "",
) -> Dict[str, List[Dict[str, Any]]]:
    """当 LLM 不可用时的单类目保底生成，区分故事轨与口播快车道。"""
    benchmark_cases: List[Dict[str, Any]] = []
    trends_plays: List[Dict[str, Any]] = []
    actionable_details: List[Dict[str, Any]] = []
    dom_name = dom_name_map.get(target_domain, target_domain)
    eff_track = (track or "").strip().lower() or ("story" if target_domain == "story" else "talk")
    is_story = eff_track == "story"

    for idx, cl in enumerate(clusters[:16], 1):
        p = cl["primary"]
        plays = []
        for s_idx, sub in enumerate(cl["sub_items"][:3], 1):
            plays.append(
                {
                    "play_id": f"{target_domain}_p_{idx}_{s_idx}",
                    "label": sub.get("title", "")[:48],
                    "why": _format_metric_summary(sub),
                    "source": _pack_source_snapshot(sub),
                }
            )
        if is_story:
            sec = "benchmark_cases" if p["source_type"] == "benchmark" else "actionable_details"
            before_def = "故事起手处境与冲突来源。"
        else:
            if p["source_type"] == "benchmark":
                sec = "benchmark_cases"
            elif p["source_type"] == "x" and len(actionable_details) < 5:
                sec = "actionable_details"
            else:
                sec = "trends_plays"
            before_def = "传统做法或常规视角停留在表面，耗时间或抓不住重点。"

        card = {
            "brief_id": f"{target_domain}_{sec}_b{idx}",
            "section": sec,
            "title": p.get("title", "")[:42],
            "highlight": "",
            "domain": target_domain,
            "domain_name": dom_name,
            "before_text": before_def,
            "after_text": (p.get("preview") or p.get("title") or "")[:64],
            "why_today": _format_metric_summary(p),
            "source": _pack_source_snapshot(p),
            "plays": plays if (not is_story and sec in ("trends_plays", "actionable_details")) else [],
            "cluster_total": 1 + len(cl["sub_items"]),
        }
        if sec == "benchmark_cases" and len(benchmark_cases) < 5:
            benchmark_cases.append(card)
        elif sec == "trends_plays" and len(trends_plays) < 6:
            trends_plays.append(card)
        elif sec == "actionable_details" and len(actionable_details) < 5:
            actionable_details.append(card)

    return {
        "benchmark_cases": benchmark_cases,
        "trends_plays": trends_plays,
        "actionable_details": actionable_details,
    }


def _evaluate_domain_briefing_batch(
    batch_items: List[Tuple[str, Dict[str, Any]]],
    target_domain: str,
    target_domain_name: str,
    resolved_eng: str,
    app_cfg: dict,
    mod_choice: Optional[str],
    sys_prompt: str,
    track: str = "talk",
) -> List[Dict[str, Any]]:
    """单轮批量评审同一赛道下的 4 个聚类簇完整正文，区分 story 叙事轨与 talk 口播快车道。"""
    cluster_lookup: Dict[str, Dict[str, Any]] = {}
    sub_lookup: Dict[str, Dict[str, Any]] = {}
    blocks: List[str] = []

    for cid, cl in batch_items:
        cluster_lookup[cid] = cl
        p = cl["primary"]
        locked_mark = "（已由用户手动绑定本类目，只需判断内容质量，不得因猜类淘汰）" if p.get("domain_locked") else ""
        full_body = str(p.get("full_content") or p.get("preview") or p.get("title") or "").strip()[:1800]
        parts = [
            f"[{cid}] 来源={p['source_label']}{locked_mark} | 类型={p['source_type']} | 指标={_format_metric_summary(p)}\n"
            f"原标题：{p.get('title', '')}\n"
            f"完整正文：\n{full_body}"
        ]
        for s_idx, sub in enumerate(cl["sub_items"][:3], 1):
            scid = f"{cid}-S{s_idx}"
            sub_lookup[scid] = sub
            sub_body = str(sub.get("full_content") or sub.get("preview") or sub.get("title") or "").strip()[:600]
            parts.append(f"  - [{scid}] ({_format_metric_summary(sub)}) 标题：{sub.get('title', '')}\n    正文：{sub_body}")
        blocks.append("\n".join(parts))

    if track == "story":
        section_spec = "benchmark_cases（爆款对标故事） | actionable_details（可复用的动作机关与台词金句细节）"
        before_spec = "故事起手 / 局面（12~38字大白话，交代开场处境与矛盾起点）"
        after_spec = "核心反转 / 情绪落点（12~45字大白话，交代动作反转或情绪爆点）"
        lock_rule = "请审核以下【故事剧情】候选条目；空壳标题党或完全无关内容判 keep=false。"
    else:
        section_spec = "trends_plays（新东西/快讯风向：新模型发布、平台算法变化、行业热事件） | actionable_details（保姆级教程/实操玩法：具体步骤、提示词、参数配方、成本账本） | benchmark_cases（案例/观点参考：对标口播文字稿、商业变现案例、大佬锐评）"
        before_spec = "以前 / 大家以为 / 原痛点（12~38字大白话）"
        after_spec = "这样 / 新工具做法或核心真相（12~45字大白话，带出原文真实数字、步骤或结论）"
        lock_rule = "请按「创作者拿来怎么用」三栏审核以下候选（若标注已手动绑定本类目，不得误杀好内容，只淘汰纯广告/口号水帖）。"

    user_prompt = f"""当前正在编辑的目标赛道：【{target_domain_name}】（{target_domain}）
{lock_rule}

请认真通读以下 {len(batch_items)} 组候选条目的【完整正文】，严格返回如下 JSON 格式：

{chr(10).join(blocks)}

{{
  "reviews": [
    {{
      "cid": "C1",
      "keep": true,
      "drop_reason": "若 keep=false，用一句话写清淘汰原因（否则留空）",
      "section": "{section_spec}",
      "title": "10~24字纯中文大白话标题（直白写清谁干了啥反常事或核心做法/新变化，禁止抒情谜语；若标有[未转录视频]需注明待拉片）",
      "highlight": "title里最抓人的4~8个字",
      "before_text": "{before_spec}",
      "after_text": "{after_spec}",
      "why_today": "一句话交代今天为什么值得拍或立项",
      "plays": [
        {{
          "sub_cid": "C1-S1（只有子条目给出了明显不同的具体用法/角度才挂进来，同义复读不要挂）",
          "label": "12~26字中文白话说明子玩法",
          "why": "一句话点出区别（可选）"
        }}
      ]
    }}
  ]
}}"""

    raw_resp = _run_llm(
        resolved_eng,
        app_cfg,
        sys_prompt,
        user_prompt,
        expect_json=True,
        model_override=mod_choice,
    )
    parsed = _extract_json_block(raw_resp) if isinstance(raw_resp, str) else {}
    reviews = parsed.get("reviews") if isinstance(parsed, dict) and isinstance(parsed.get("reviews"), list) else []

    out: List[Dict[str, Any]] = []
    for row in reviews:
        if not isinstance(row, dict) or not row.get("keep"):
            continue
        cid = str(row.get("cid") or "").strip().upper()
        cl = cluster_lookup.get(cid)
        if not cl:
            continue
        out.append({"row": row, "cluster": cl, "sub_lookup": sub_lookup})
    return out


def _curate_domain_briefing_with_llm(
    clusters: List[Dict[str, Any]],
    target_domain: str,
    target_domain_name: str,
    cfg: Dict[str, Any],
    dom_name_map: Dict[str, str],
    track: str = "",
) -> Tuple[Dict[str, List[Dict[str, Any]]], str]:
    """针对单个目标赛道执行多轮完整正文筛选（自动匹配 story 叙事轨 vs talk 口播快车道）。"""
    app_cfg = _load_app_cfg()
    eng_choice = cfg.get("auto_engine") or "auto"
    mod_choice = cfg.get("auto_model") or None
    eff_track = (track or "").strip().lower() or ("story" if target_domain == "story" else "talk")
    track = eff_track

    bench_cls = [c for c in clusters if c["primary"]["source_type"] == "benchmark"][:6]
    intel_cls = [c for c in clusters if c["primary"]["source_type"] != "benchmark"][:14]
    selected_clusters = bench_cls + intel_cls
    if not selected_clusters:
        return {"benchmark_cases": [], "trends_plays": [], "actionable_details": []}, "no_candidates"

    try:
        resolved_eng = resolve_engine(eng_choice, app_cfg)
    except Exception:
        return _build_fallback_domain_briefing(selected_clusters, target_domain, dom_name_map, track=track), "fallback_no_engine"

    if track == "story":
        sys_prompt = get_prompt("daily_briefing_story", DEFAULT_STORY_BRIEFING_PROMPT)
    else:
        sys_prompt = get_prompt("daily_briefing_curate", DEFAULT_DAILY_BRIEFING_PROMPT)

    tagged_clusters = [(f"C{idx}", cl) for idx, cl in enumerate(selected_clusters, 1)]
    batches = [tagged_clusters[i : i + 4] for i in range(0, len(tagged_clusters), 4)]

    kept_entries: List[Dict[str, Any]] = []
    batch_errors = 0

    if resolved_eng == "openai" and len(batches) > 1:
        with ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
            futs = [
                pool.submit(
                    _evaluate_domain_briefing_batch,
                    b,
                    target_domain,
                    target_domain_name,
                    resolved_eng,
                    app_cfg,
                    mod_choice,
                    sys_prompt,
                    track,
                )
                for b in batches
            ]
            for fut in as_completed(futs):
                try:
                    kept_entries.extend(fut.result() or [])
                except Exception:
                    batch_errors += 1
    else:
        for b in batches:
            try:
                kept_entries.extend(
                    _evaluate_domain_briefing_batch(
                        b,
                        target_domain,
                        target_domain_name,
                        resolved_eng,
                        app_cfg,
                        mod_choice,
                        sys_prompt,
                        track,
                    )
                    or []
                )
            except Exception:
                batch_errors += 1

    if batch_errors >= len(batches) and not kept_entries:
        return _build_fallback_domain_briefing(selected_clusters, target_domain, dom_name_map, track=track), "fallback_llm_err"

    order_map = {cid: idx for idx, (cid, _) in enumerate(tagged_clusters)}
    kept_entries.sort(key=lambda e: order_map.get(str(e["row"].get("cid") or "").strip().upper(), 999))

    benchmark_cases: List[Dict[str, Any]] = []
    trends_plays: List[Dict[str, Any]] = []
    actionable_details: List[Dict[str, Any]] = []
    seen_cids = set()

    for entry in kept_entries:
        row = entry["row"]
        cl = entry["cluster"]
        sub_lookup = entry["sub_lookup"]
        cid = str(row.get("cid") or "").strip().upper()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)

        p = cl["primary"]
        sec = str(row.get("section") or "").strip().lower()
        if track == "story":
            if sec not in ("benchmark_cases", "actionable_details"):
                sec = "benchmark_cases"
        else:
            if sec not in PLAN_B_SECTIONS:
                sec = "benchmark_cases" if p["source_type"] == "benchmark" else "trends_plays"

        plays_out: List[Dict[str, Any]] = []
        for p_idx, pl in enumerate(row.get("plays") or [], 1):
            if not isinstance(pl, dict):
                continue
            scid = str(pl.get("sub_cid") or "").strip().upper()
            sub_item = sub_lookup.get(scid)
            if not sub_item:
                continue
            p_snap = _pack_source_snapshot(sub_item)
            p_snap["domain"] = target_domain
            p_snap["domain_name"] = target_domain_name
            plays_out.append(
                {
                    "play_id": f"{target_domain}_{cid}_p{p_idx}",
                    "label": str(pl.get("label") or sub_item.get("title") or "").strip(),
                    "why": str(pl.get("why") or _format_metric_summary(sub_item)).strip(),
                    "source": p_snap,
                }
            )
            if len(plays_out) >= 3:
                break

        src_snap = _pack_source_snapshot(p)
        src_snap["domain"] = target_domain
        src_snap["domain_name"] = target_domain_name
        if isinstance(src_snap.get("meta"), dict):
            src_snap["meta"]["domain"] = target_domain

        card = {
            "brief_id": f"{target_domain}_{sec}_{cid}",
            "section": sec,
            "title": str(row.get("title") or p.get("title") or "").strip(),
            "highlight": str(row.get("highlight") or "").strip(),
            "domain": target_domain,
            "domain_name": target_domain_name,
            "before_text": str(row.get("before_text") or "").strip(),
            "after_text": str(row.get("after_text") or "").strip(),
            "why_today": str(row.get("why_today") or _format_metric_summary(p)).strip(),
            "source": src_snap,
            "plays": plays_out if (track != "story" and sec in ("trends_plays", "actionable_details")) else [],
            "cluster_total": 1 + len(cl["sub_items"]),
        }

        if sec == "benchmark_cases" and len(benchmark_cases) < 5:
            benchmark_cases.append(card)
        elif sec == "trends_plays" and len(trends_plays) < 6:
            trends_plays.append(card)
        elif sec == "actionable_details" and len(actionable_details) < 6:
            actionable_details.append(card)

    return {
        "benchmark_cases": benchmark_cases,
        "trends_plays": trends_plays,
        "actionable_details": actionable_details,
    }, f"llm_multi_round({len(batches)})"


def _sync_live_db_flags(conn: sqlite3.Connection, sections: Dict[str, Any]) -> None:
    """用极轻量的本地查询刷新早报内条目的拉片/入库状态、封面配图及最新转录状态，不触发 AI。"""
    fw_notes = {
        str(r["source_note_id"]): int(r["id"])
        for r in conn.execute("SELECT id, source_note_id FROM story_frameworks WHERE COALESCE(source_note_id, '') != ''").fetchall()
    }
    used_x = {
        str(r["tweet_id"])
        for r in conn.execute("SELECT tweet_id FROM x_tweets WHERE status = 'used' OR COALESCE(material_id, 0) > 0").fetchall()
    }
    ingested_src = " ".join(
        str(r["source_info"] or "")
        for r in conn.execute("SELECT source_info FROM story_materials WHERE COALESCE(source_info, '') != ''").fetchall()
    )
    ingested_tokens = set(re.findall(r"#(?:NOTE|TREND|X)-([A-Za-z0-9_-]+)", ingested_src))

    note_ids: set = set()
    x_ids: set = set()
    for key in (*PLAN_B_SECTIONS, "featured", "details_pool", "evergreen_stories"):
        items = sections.get(key)
        if not isinstance(items, list):
            continue
        for card in items:
            for src in [card.get("source")] + [pl.get("source") for pl in (card.get("plays") or []) if isinstance(pl, dict)]:
                if not isinstance(src, dict):
                    continue
                iid = str(src.get("item_id") or "")
                st = str(src.get("source_type") or "")
                if st == "benchmark" and iid.isdigit():
                    note_ids.add(int(iid))
                elif st == "x" and iid:
                    x_ids.add(iid)

    note_meta_map: Dict[str, Dict[str, Any]] = {}
    if note_ids:
        ph_n = ",".join("?" for _ in note_ids)
        for nr in conn.execute(
            f"""
            SELECT n.id, n.cover_url, n.desc, n.published_at, COALESCE(n.likes, 0) AS likes,
                   COALESCE(b.avg_likes, 0) AS avg_likes
            FROM blogger_notes n
            JOIN bloggers b ON n.blogger_id = b.id
            WHERE n.id IN ({ph_n})
            """,
            list(note_ids),
        ).fetchall():
            desc_s = str(nr["desc"] or "").strip()
            low_d = desc_s.lower()
            is_untx = (
                not desc_s
                or low_d.startswith("http://")
                or low_d.startswith("https://")
                or desc_s.startswith("[已取消转录]")
                or desc_s.startswith("[转录失败")
            )
            clean_d = "" if is_untx else re.sub(r"#\S+", "", desc_s).strip()
            likes_v = int(nr["likes"] or 0)
            avg_v = max(500, int(nr["avg_likes"] or 0))
            note_meta_map[str(nr["id"])] = {
                "media_url": str(nr["cover_url"] or "").strip(),
                "has_transcript": not is_untx,
                "transcript_chars": len(clean_d),
                "likes": likes_v,
                "viral_multiple": round(likes_v / avg_v, 2),
                "published_at": str(nr["published_at"] or "")[:16],
            }

    x_meta_map: Dict[str, Dict[str, Any]] = {}
    if x_ids:
        ph_x = ",".join("?" for _ in x_ids)
        for xr in conn.execute(
            f"""
            SELECT tweet_id, media_json, COALESCE(likes, 0) AS likes, COALESCE(bookmarks, 0) AS bookmarks,
                   COALESCE(bookmark_ratio, 0) AS bookmark_ratio, published_at
            FROM x_tweets
            WHERE tweet_id IN ({ph_x})
            """,
            list(x_ids),
        ).fetchall():
            x_meta_map[str(xr["tweet_id"])] = {
                "media_url": _extract_x_photo_url(xr["media_json"]),
                "likes": int(xr["likes"] or 0),
                "bookmarks": int(xr["bookmarks"] or 0),
                "bookmark_ratio": round(float(xr["bookmark_ratio"] or 0.0), 4),
                "published_at": str(xr["published_at"] or "")[:16],
            }

    def _patch_src(src: Dict[str, Any]) -> None:
        if not isinstance(src, dict):
            return
        src.setdefault("media_url", "")
        src.setdefault("has_transcript", False)
        src.setdefault("transcript_chars", 0)
        iid = str(src.get("item_id") or "")
        st = str(src.get("source_type") or "")
        if st == "benchmark" and iid in fw_notes:
            src["extracted_framework_id"] = fw_notes[iid]
            src["needs_video_extract"] = False
        if iid in ingested_tokens or (st == "x" and iid in used_x):
            src["already_ingested"] = True
        if st == "benchmark" and iid in note_meta_map:
            nm = note_meta_map[iid]
            src["media_url"] = nm["media_url"] or src.get("media_url") or ""
            src["has_transcript"] = nm["has_transcript"]
            src["transcript_chars"] = nm["transcript_chars"]
            src["likes"] = nm["likes"]
            src["viral_multiple"] = nm["viral_multiple"]
            if nm["published_at"]:
                src["published_at"] = nm["published_at"]
        elif st == "x" and iid in x_meta_map:
            xm = x_meta_map[iid]
            src["media_url"] = xm["media_url"] or src.get("media_url") or ""
            src["likes"] = xm["likes"]
            src["bookmarks"] = xm["bookmarks"]
            src["bookmark_ratio"] = xm["bookmark_ratio"]
            if xm["published_at"]:
                src["published_at"] = xm["published_at"]

    for key in (*PLAN_B_SECTIONS, "featured", "details_pool", "evergreen_stories"):
        items = sections.get(key)
        if not isinstance(items, list):
            continue
        for card in items:
            _patch_src(card.get("source") or {})
            for pl in card.get("plays") or []:
                _patch_src(pl.get("source") or {})


def _build_motif_groups(
    cards: List[Dict[str, Any]],
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """零额外 Token 聚合同母题 / 同事件故事组（对应 XiaoHu 图4 高频招数聚类块）。"""
    by_motif: Dict[int, List[Dict[str, Any]]] = {}
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        src = c.get("source") or {}
        mid = int(src.get("matched_motif_id") or 0)
        if mid > 0:
            by_motif.setdefault(mid, []).append(c)

    motif_summaries: Dict[int, str] = {}
    if conn is not None and by_motif:
        mids = [m for m, lst in by_motif.items() if len(lst) >= 2]
        if mids:
            ph = ",".join("?" for _ in mids)
            for r in conn.execute(
                f"SELECT id, COALESCE(summary, '') AS summary FROM story_materials WHERE id IN ({ph})",
                mids,
            ).fetchall():
                motif_summaries[int(r["id"])] = str(r["summary"] or "").strip()

    groups: List[Dict[str, Any]] = []
    for mid, grp in by_motif.items():
        if len(grp) < 2:
            continue
        first_src = grp[0].get("source") or {}
        mtitle = str(first_src.get("matched_motif_title") or "同母题共性套路").strip()
        groups.append(
            {
                "group_key": f"motif_{mid}",
                "title": mtitle,
                "summary": motif_summaries.get(mid) or str(grp[0].get("after_text") or "").strip(),
                "count": len(grp),
                "items": grp[:5],
            }
        )

    if len(groups) < 3:
        seen_bids = {it.get("brief_id") for g in groups for it in g.get("items") or []}
        for c in cards or []:
            if not isinstance(c, dict):
                continue
            plays = c.get("plays") or []
            ctot = int(c.get("cluster_total") or 1)
            if (ctot > 1 or plays) and c.get("brief_id") not in seen_bids:
                groups.append(
                    {
                        "group_key": f"cluster_{c.get('brief_id')}",
                        "title": str(c.get("title") or "同事件共性故事"),
                        "summary": str(c.get("after_text") or c.get("why_today") or ""),
                        "count": max(ctot, 1 + len(plays)),
                        "items": [c] + plays[:3],
                    }
                )
            if len(groups) >= 4:
                break
    return groups[:4]


def _pack_evergreen_cards(
    evergreen_raw: List[Dict[str, Any]],
    dom_name: str,
    target_domain: str = "story",
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    dom_key = (target_domain or "story").strip().lower()
    for it in evergreen_raw or []:
        iid = str(it.get("item_id") or "")
        out.append(
            {
                "brief_id": f"{dom_key}_evergreen_{iid}",
                "section": "evergreen",
                "title": str(it.get("title") or "往期高赞故事"),
                "highlight": "",
                "domain": dom_key,
                "domain_name": dom_name,
                "before_text": "发布超过当前滚动窗口，但仍属未拉片的高赞常青对标",
                "after_text": str(it.get("preview") or it.get("title") or "")[:72],
                "why_today": _format_metric_summary(it),
                "source": _pack_source_snapshot(it),
                "plays": [],
                "cluster_total": 1,
            }
        )
    return out


def _build_domain_counts(domains_payload: Dict[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    if not isinstance(domains_payload, dict):
        return counts
    for dom_id, sec in domains_payload.items():
        if not isinstance(sec, dict):
            continue
        counts[dom_id] = sum(len(sec.get(k) or []) for k in PLAN_B_SECTIONS if isinstance(sec.get(k), list))
    return counts


def _get_recently_shown_item_keys(
    conn: sqlite3.Connection,
    target_date: str,
    lookback_days: int = 7,
) -> set:
    """收集 target_date 之前 lookback_days 天内已上过早报的 item_key，防止次日重复推送。"""
    days = int(lookback_days or 0)
    if days <= 0:
        return set()
    try:
        dt = datetime.strptime(target_date, "%Y-%m-%d")
    except Exception:
        return set()
    start_date = (dt - timedelta(days=days)).strftime("%Y-%m-%d")

    rows = conn.execute(
        "SELECT payload_json FROM daily_briefings WHERE brief_date < ? AND brief_date >= ? ORDER BY brief_date DESC",
        (target_date, start_date),
    ).fetchall()

    seen: set = set()

    def _collect_cards(cards: Any) -> None:
        if not isinstance(cards, list):
            return
        for c in cards:
            if not isinstance(c, dict):
                continue
            src = c.get("source")
            if isinstance(src, dict) and src.get("item_key"):
                seen.add(str(src["item_key"]))
            for pl in c.get("plays") or []:
                if isinstance(pl, dict) and isinstance(pl.get("source"), dict) and pl["source"].get("item_key"):
                    seen.add(str(pl["source"]["item_key"]))

    for r in rows:
        pl = _safe_json_loads(r["payload_json"], {})
        if not isinstance(pl, dict):
            continue
        doms = pl.get("domains")
        if isinstance(doms, dict):
            for sec_obj in doms.values():
                if not isinstance(sec_obj, dict):
                    continue
                for sec in PLAN_B_SECTIONS:
                    _collect_cards(sec_obj.get(sec))
        # 兼容 v1 老快照
        for legacy_sec in ("featured", "details_pool"):
            _collect_cards(pl.get(legacy_sec))

    return seen


def get_or_create_briefing(
    conn: sqlite3.Connection,
    brief_date: Optional[str] = None,
    domain: str = "",
    force_refresh: bool = False,
    trigger: str = "manual",
    story_window_days: int = 0,
) -> Dict[str, Any]:
    """获取指定日期与指定大类的早报快照；单大类缺失或 force_refresh=True 时仅重刷该大类，并写入 task_runs 任务日志。"""
    today_str = datetime.now().strftime("%Y-%m-%d")
    target_date = (brief_date or "").strip() or today_str
    cfg = get_rec_config(conn)

    domains_list = list_domains(conn, include_disabled=False)
    dom_meta_map = {d["id"]: d for d in domains_list}
    dom_name_map = {d["id"]: d["name"] for d in domains_list}
    dom_desc_map = {d["id"]: d.get("description", "") for d in domains_list}
    dcs = cfg.get("domain_configs") if isinstance(cfg.get("domain_configs"), dict) else {}

    req_dom = (domain or "").strip().lower()
    if req_dom and req_dom in dom_name_map:
        target_domain = req_dom
    else:
        enabled_first = next((d["id"] for d in domains_list if dcs.get(d["id"], {}).get("enabled", True)), "")
        target_domain = enabled_first or (domains_list[0]["id"] if domains_list else "story")
    target_domain_name = dom_name_map.get(target_domain, target_domain)
    target_meta = dom_meta_map.get(target_domain) or {}
    target_track = str(target_meta.get("track") or resolve_domain_track(conn, target_domain)).strip().lower()

    row = conn.execute("SELECT * FROM daily_briefings WHERE brief_date = ?", (target_date,)).fetchone()
    available_rows = conn.execute("SELECT brief_date, issue_no FROM daily_briefings ORDER BY brief_date DESC LIMIT 30").fetchall()
    available_dates = [{"date": r["brief_date"], "issue_no": int(r["issue_no"] or 1)} for r in available_rows]

    payload = _safe_json_loads(row["payload_json"], {}) if row else {}
    if not isinstance(payload, dict):
        payload = {}
    domains_payload = payload.get("domains") if isinstance(payload.get("domains"), dict) else {}
    domains_payload = dict(domains_payload)
    item_states = _safe_json_loads(row["item_states_json"], {}) if row else {}
    if not isinstance(item_states, dict):
        item_states = {}

    eff_force = bool(force_refresh)
    if (
        not eff_force
        and target_track == "story"
        and int(story_window_days or 0) > 0
        and row
        and target_domain in domains_payload
    ):
        cached_win = int((domains_payload[target_domain] or {}).get("window_days") or 0)
        if cached_win != int(story_window_days):
            eff_force = True

    # 命中当期该大类缓存
    if row and target_domain in domains_payload and not eff_force:
        sec_obj = dict(domains_payload[target_domain] or {})
        raw_sections = {k: list(sec_obj.get(k) or []) for k in PLAN_B_SECTIONS}
        sections, _ = _strip_trending_cards(raw_sections)
        evergreen_cards = list(sec_obj.get("evergreen_stories") or [])
        sync_bag = {**sections, "evergreen_stories": evergreen_cards}
        _sync_live_db_flags(conn, sync_bag)
        motif_groups = sec_obj.get("motif_groups")
        if motif_groups is None:
            motif_groups = _build_motif_groups(sections["benchmark_cases"] + sections["actionable_details"], conn=conn)
        return {
            "brief_date": target_date,
            "is_today": target_date == today_str,
            "issue_no": int(row["issue_no"] or 1),
            "domain": target_domain,
            "domain_name": target_domain_name,
            "track": target_track,
            "cached": True,
            "mode": sec_obj.get("mode", "llm"),
            "cooled_out_count": 0 if target_track == "story" else int(sec_obj.get("cooled_out_count") or 0),
            "window_days": int(sec_obj.get("window_days") or story_window_days or (dcs.get(target_domain) or {}).get("freshness_days") or 7),
            "generated_at": sec_obj.get("generated_at") or payload.get("generated_at") or str(row["updated_at"] or ""),
            "available_dates": available_dates,
            "domain_counts": _build_domain_counts(domains_payload),
            **sections,
            "evergreen_stories": evergreen_cards,
            "motif_groups": motif_groups,
            "item_states": item_states,
            "config": cfg,
        }

    # 查看历史往期但该大类当时未生成
    if target_date != today_str and (not row or target_domain not in domains_payload) and not eff_force:
        return {
            "brief_date": target_date,
            "is_today": False,
            "issue_no": int(row["issue_no"] or 0) if row else 0,
            "domain": target_domain,
            "domain_name": target_domain_name,
            "track": target_track,
            "cached": bool(row),
            "mode": "empty",
            "cooled_out_count": 0,
            "window_days": int(story_window_days or (dcs.get(target_domain) or {}).get("freshness_days") or 7),
            "generated_at": "",
            "available_dates": available_dates,
            "domain_counts": _build_domain_counts(domains_payload),
            "benchmark_cases": [],
            "trends_plays": [],
            "actionable_details": [],
            "evergreen_stories": [],
            "motif_groups": [],
            "item_states": item_states,
            "config": cfg,
        }

    eff_cfg = get_domain_effective_config(cfg, target_domain, track=target_track)
    app_cfg = _load_app_cfg()
    cooldown_days = 0 if target_track == "story" else max(0, min(30, int(app_cfg.get("briefing_cooldown_days", 7))))

    t0 = time.time()
    run_id = create_task_run(
        category="ai_gen",
        task_type="daily_briefing",
        task_label=f"每日早报生成 · {target_domain_name}",
        target_name=f"{target_date} · {target_domain_name}",
        engine=str(eff_cfg.get("auto_engine") or "auto"),
        model_name=str(eff_cfg.get("auto_model") or ""),
        status="running",
        input_data={
            "brief_date": target_date,
            "domain": target_domain,
            "force_refresh": eff_force,
            "trigger": trigger,
            "cooldown_days": cooldown_days,
            "story_window_days": story_window_days,
        },
    )

    try:
        feed = build_recommendations(
            conn,
            source="all",
            limit=60,
            domain=target_domain,
            story_window_days=story_window_days,
            include_trending=False,
        )
        raw_pool = [
            it
            for it in (list(feed.get("stories") or [])[:24] + list(feed.get("intel") or [])[:60])
            if str(it.get("source_type") or "").strip().lower() not in ("trending", "trend")
        ]

        if target_track == "story":
            cooled_out_count = 0
        else:
            recently_shown = _get_recently_shown_item_keys(conn, target_date, lookback_days=cooldown_days)
            if recently_shown:
                filtered_pool = [it for it in raw_pool if it.get("item_key") not in recently_shown]
                cooled_out_count = len(raw_pool) - len(filtered_pool)
                raw_pool = filtered_pool
            else:
                cooled_out_count = 0

        classify_and_cache_domains(
            conn,
            raw_pool,
            cfg,
            list(dom_name_map.keys()),
            dom_name_map,
            dom_desc_map=dom_desc_map,
        )
        domain_pool = [it for it in raw_pool if it.get("domain") == target_domain]
        clusters = _cluster_candidates(domain_pool)

        sections, curate_mode = _curate_domain_briefing_with_llm(
            clusters,
            target_domain=target_domain,
            target_domain_name=target_domain_name,
            cfg=eff_cfg,
            dom_name_map=dom_name_map,
            track=target_track,
        )
        evergreen_cards = (
            _pack_evergreen_cards(feed.get("evergreen_stories") or [], target_domain_name, target_domain=target_domain)
            if target_track == "story"
            else []
        )
        motif_groups = _build_motif_groups(sections["benchmark_cases"] + sections["actionable_details"], conn=conn)
        resolved_window_days = int(feed.get("window_days") or story_window_days or eff_cfg.get("freshness_days") or 7)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        domains_payload[target_domain] = {
            **sections,
            "evergreen_stories": evergreen_cards,
            "motif_groups": motif_groups,
            "window_days": resolved_window_days,
            "mode": curate_mode,
            "cooled_out_count": cooled_out_count,
            "generated_at": now_str,
        }
        new_payload = {
            "version": 2,
            "domains": domains_payload,
            "generated_at": now_str,
        }

        if row:
            issue_no = int(row["issue_no"] or 1)
            if eff_force:
                prefix = f"{target_domain}_"
                item_states = {k: v for k, v in item_states.items() if not str(k).startswith(prefix)}
        else:
            max_row = conn.execute("SELECT COALESCE(MAX(issue_no), 0) AS mx FROM daily_briefings").fetchone()
            issue_no = int(max_row["mx"] or 0) + 1
            item_states = {}

        conn.execute(
            """
            INSERT INTO daily_briefings (brief_date, issue_no, payload_json, item_states_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(brief_date) DO UPDATE SET
                issue_no = excluded.issue_no,
                payload_json = excluded.payload_json,
                item_states_json = excluded.item_states_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                target_date,
                issue_no,
                json.dumps(new_payload, ensure_ascii=False),
                json.dumps(item_states, ensure_ascii=False),
            ),
        )
        conn.commit()

        available_rows = conn.execute("SELECT brief_date, issue_no FROM daily_briefings ORDER BY brief_date DESC LIMIT 30").fetchall()
        available_dates = [{"date": r["brief_date"], "issue_no": int(r["issue_no"] or 1)} for r in available_rows]
        _sync_live_db_flags(conn, {**sections, "evergreen_stories": evergreen_cards})

        b_cnt = len(sections["benchmark_cases"])
        t_cnt = len(sections["trends_plays"])
        a_cnt = len(sections["actionable_details"])
        total_cnt = b_cnt + t_cnt + a_cnt
        finish_task_run(
            run_id,
            status="success",
            summary=f"【{target_domain_name}】产出 {total_cnt} 条（对标{b_cnt}/风向{t_cnt}/细节{a_cnt}，跨天冷却跳过{cooled_out_count}条）[{curate_mode}]",
            output_data={
                "nav_tab": "dashboard",
                "brief_date": target_date,
                "domain": target_domain,
                "total": total_cnt,
                "cooled_out": cooled_out_count,
                "mode": curate_mode,
            },
            started_ts=t0,
        )

        return {
            "brief_date": target_date,
            "is_today": target_date == today_str,
            "issue_no": issue_no,
            "domain": target_domain,
            "domain_name": target_domain_name,
            "track": target_track,
            "cached": False,
            "mode": curate_mode,
            "cooled_out_count": cooled_out_count,
            "window_days": resolved_window_days,
            "generated_at": now_str,
            "available_dates": available_dates,
            "domain_counts": _build_domain_counts(domains_payload),
            **sections,
            "evergreen_stories": evergreen_cards,
            "motif_groups": motif_groups,
            "item_states": item_states,
            "config": cfg,
        }
    except Exception as e:
        finish_task_run(
            run_id,
            status="failed",
            summary=f"早报生成失败（{target_domain_name}）",
            error_msg=str(e),
            started_ts=t0,
        )
        raise


def get_all_domains_briefing(
    conn: sqlite3.Connection,
    brief_date: Optional[str] = None,
    story_window_days: int = 0,
) -> Dict[str, Any]:
    """一次返回当天（或指定期数）所有已启用赛道的缓存快照 + 焦点 Bento 精选 + 尚待生成的赛道列表（<100ms 响应）。"""
    today_str = datetime.now().strftime("%Y-%m-%d")
    target_date = (brief_date or "").strip() or today_str
    cfg = get_rec_config(conn)

    domains_list = list_domains(conn, include_disabled=False)
    dom_meta_map = {d["id"]: d for d in domains_list}
    dom_name_map = {d["id"]: d["name"] for d in domains_list}
    dcs = cfg.get("domain_configs") if isinstance(cfg.get("domain_configs"), dict) else {}

    domains_order = [
        d["id"]
        for d in domains_list
        if dcs.get(d["id"], {}).get("enabled", True) is not False
    ]

    row = conn.execute("SELECT * FROM daily_briefings WHERE brief_date = ?", (target_date,)).fetchone()
    available_rows = conn.execute("SELECT brief_date, issue_no FROM daily_briefings ORDER BY brief_date DESC LIMIT 30").fetchall()
    available_dates = [{"date": r["brief_date"], "issue_no": int(r["issue_no"] or 1)} for r in available_rows]

    payload = _safe_json_loads(row["payload_json"], {}) if row else {}
    if not isinstance(payload, dict):
        payload = {}
    domains_payload = payload.get("domains") if isinstance(payload.get("domains"), dict) else {}
    item_states = _safe_json_loads(row["item_states_json"], {}) if row else {}
    if not isinstance(item_states, dict):
        item_states = {}

    domains_out: Dict[str, Any] = {}
    missing_domains: List[str] = []

    for dom_id in domains_order:
        dom_meta = dom_meta_map.get(dom_id) or {}
        dom_name = dom_name_map.get(dom_id, dom_id)
        dom_track = str(dom_meta.get("track") or ("story" if dom_id == "story" else "talk")).strip().lower()
        if dom_id in domains_payload and isinstance(domains_payload[dom_id], dict):
            sec_obj = dict(domains_payload[dom_id])
            if (
                dom_track == "story"
                and target_date == today_str
                and int(story_window_days or 0) > 0
                and int(sec_obj.get("window_days") or 0) != int(story_window_days)
            ):
                missing_domains.append(dom_id)
                continue

            raw_sections = {k: list(sec_obj.get(k) or []) for k in PLAN_B_SECTIONS}
            sections, stripped_cnt = _strip_trending_cards(raw_sections)
            total_left = sum(len(sections.get(k) or []) for k in PLAN_B_SECTIONS)
            if stripped_cnt > 0 and total_left == 0 and target_date == today_str:
                missing_domains.append(dom_id)
                continue
            evergreen_cards = list(sec_obj.get("evergreen_stories") or [])
            _sync_live_db_flags(conn, {**sections, "evergreen_stories": evergreen_cards})
            motif_groups = sec_obj.get("motif_groups")
            if motif_groups is None:
                motif_groups = _build_motif_groups(sections["benchmark_cases"] + sections["actionable_details"], conn=conn)

            domains_out[dom_id] = {
                "domain": dom_id,
                "domain_name": dom_name,
                "track": dom_track,
                "mode": sec_obj.get("mode", "llm"),
                "cooled_out_count": 0 if dom_track == "story" else int(sec_obj.get("cooled_out_count") or 0),
                "window_days": int(sec_obj.get("window_days") or (story_window_days if dom_track == "story" and story_window_days > 0 else (dcs.get(dom_id) or {}).get("freshness_days") or 7)),
                "generated_at": sec_obj.get("generated_at") or payload.get("generated_at") or "",
                **sections,
                "evergreen_stories": evergreen_cards,
                "motif_groups": motif_groups,
            }
        elif target_date == today_str:
            missing_domains.append(dom_id)

    # 拼装顶部 1+4 焦点 Bento（先按活跃赛道轮询各取 1 条非跳过条目，再按分数补足至 5 条，优先有图者居首）
    per_domain_pools: Dict[str, List[Dict[str, Any]]] = {}
    for dom_id in domains_order:
        d_obj = domains_out.get(dom_id)
        if not d_obj:
            continue
        if d_obj.get("track") == "story":
            ordered = list(d_obj.get("benchmark_cases") or []) + list(d_obj.get("actionable_details") or [])
        else:
            ordered = list(d_obj.get("actionable_details") or []) + list(d_obj.get("trends_plays") or []) + list(d_obj.get("benchmark_cases") or [])
        per_domain_pools[dom_id] = [
            c for c in ordered if item_states.get(c.get("brief_id")) != "skipped"
        ]

    hero_items: List[Dict[str, Any]] = []
    seen_hero_ids: set = set()
    for dom_id in domains_order:
        pool = per_domain_pools.get(dom_id) or []
        for c in pool:
            bid = c.get("brief_id")
            if bid and bid not in seen_hero_ids:
                hero_items.append(c)
                seen_hero_ids.add(bid)
                break
        if len(hero_items) >= 5:
            break

    if len(hero_items) < 5:
        flat_rest: List[Dict[str, Any]] = []
        for dom_id in domains_order:
            for c in per_domain_pools.get(dom_id) or []:
                if c.get("brief_id") not in seen_hero_ids:
                    flat_rest.append(c)
        flat_rest.sort(key=lambda c: -int((c.get("source") or {}).get("score") or 0))
        for c in flat_rest:
            hero_items.append(c)
            seen_hero_ids.add(c.get("brief_id"))
            if len(hero_items) >= 5:
                break

    # 若首张焦点没图，而后续焦点有图，则交换到槽位 0
    if len(hero_items) > 1 and not (hero_items[0].get("source") or {}).get("media_url"):
        img_idx = next((i for i, c in enumerate(hero_items) if (c.get("source") or {}).get("media_url")), -1)
        if img_idx > 0:
            hero_items[0], hero_items[img_idx] = hero_items[img_idx], hero_items[0]

    domain_counts: Dict[str, int] = {}
    for dom_id in domains_order:
        d_obj = domains_out.get(dom_id)
        if not d_obj:
            domain_counts[dom_id] = 0
        else:
            domain_counts[dom_id] = sum(len(d_obj.get(sec) or []) for sec in PLAN_B_SECTIONS)

    domains_meta = {
        d["id"]: {
            "id": d["id"],
            "name": d["name"],
            "description": d.get("description") or "",
            "track": d.get("track") or "talk",
            "accent_color": d.get("accent_color") or "",
            "sort_order": int(d.get("sort_order") or 100),
            "enabled": bool(d.get("enabled", True)),
            "is_builtin": bool(d.get("is_builtin", False)),
        }
        for d in domains_list
        if d["id"] in domains_order
    }

    return {
        "brief_date": target_date,
        "is_today": target_date == today_str,
        "issue_no": int(row["issue_no"] or 0) if row else 0,
        "available_dates": available_dates,
        "item_states": item_states,
        "config": cfg,
        "domains_order": domains_order,
        "domain_names": {d: dom_name_map.get(d, d) for d in domains_order},
        "domains_meta": domains_meta,
        "domain_counts": domain_counts,
        "missing_domains": missing_domains,
        "hero_items": hero_items[:5],
        "domains": domains_out,
    }


def pregenerate_today_briefings() -> Dict[str, Any]:
    """后台按系统设置自动为当天所有已启用且尚未生成的类目预生成早报（打开即秒开）。"""
    if not _pregen_lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "预生成任务正在运行"}
    try:
        app_cfg = _load_app_cfg()
        if app_cfg.get("enable_auto_briefing", True) is False:
            return {"status": "disabled", "reason": "系统设置已关闭每日早报自动预生成"}

        target_time = str(app_cfg.get("briefing_auto_time") or "07:00").strip()
        now_hhmm = datetime.now().strftime("%H:%M")
        if target_time and now_hhmm < target_time:
            return {"status": "waiting_schedule", "now": now_hhmm, "target_time": target_time}

        init_db()
        conn = get_db_connection()
        generated: List[str] = []
        errors: List[str] = []
        try:
            today_str = datetime.now().strftime("%Y-%m-%d")
            cfg = get_rec_config(conn)
            dcs = cfg.get("domain_configs") if isinstance(cfg.get("domain_configs"), dict) else {}
            domains_list = list_domains(conn, include_disabled=False)
            enabled_doms = [d["id"] for d in domains_list if dcs.get(d["id"], {}).get("enabled", True)]

            row = conn.execute("SELECT payload_json FROM daily_briefings WHERE brief_date = ?", (today_str,)).fetchone()
            payload = _safe_json_loads(row["payload_json"], {}) if row else {}
            domains_payload = payload.get("domains") if isinstance(payload, dict) and isinstance(payload.get("domains"), dict) else {}

            missing = [dom_id for dom_id in enabled_doms if dom_id not in domains_payload]
            for dom_id in missing:
                try:
                    get_or_create_briefing(
                        conn,
                        brief_date=today_str,
                        domain=dom_id,
                        force_refresh=False,
                        trigger="auto_schedule",
                    )
                    generated.append(dom_id)
                except Exception as e:
                    errors.append(f"{dom_id}: {e}")
        finally:
            conn.close()

        return {"status": "success", "generated": generated, "errors": errors}
    finally:
        _pregen_lock.release()


def update_briefing_item_state(
    conn: sqlite3.Connection,
    brief_date: str,
    brief_item_id: str,
    state: str,
    item_key: str = "",
    source_type: str = "",
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """原地更新某日早报单行的处理状态（pending / starred / done / skipped），不引发列表跳动。"""
    st = (state or "pending").strip().lower()
    if st not in ("pending", "starred", "done", "skipped"):
        raise ValueError("state 仅支持 pending / starred / done / skipped")

    target_date = (brief_date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    bid = (brief_item_id or "").strip()
    if not bid:
        raise ValueError("brief_item_id 不能为空")

    row = conn.execute("SELECT item_states_json FROM daily_briefings WHERE brief_date = ?", (target_date,)).fetchone()
    if not row:
        raise KeyError(f"未找到 {target_date} 的早报记录")

    states_map = _safe_json_loads(row["item_states_json"], {})
    if not isinstance(states_map, dict):
        states_map = {}

    if st == "pending":
        states_map.pop(bid, None)
    else:
        states_map[bid] = st

    conn.execute(
        "UPDATE daily_briefings SET item_states_json = ?, updated_at = CURRENT_TIMESTAMP WHERE brief_date = ?",
        (json.dumps(states_map, ensure_ascii=False), target_date),
    )
    conn.commit()

    if item_key:
        if st == "starred":
            record_recommendation_feedback(conn, item_key, source_type, "like", meta)
        elif st == "done":
            record_recommendation_feedback(conn, item_key, source_type, "adopt", meta)
        elif st == "skipped":
            record_recommendation_feedback(conn, item_key, source_type, "dismiss", meta)

    return {"brief_date": target_date, "brief_item_id": bid, "state": st, "item_states": states_map}
