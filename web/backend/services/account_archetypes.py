"""
web/backend/services/account_archetypes.py
核心职责：动态扫描并解析 `skills/account-architect/archetypes/*.md` 可插拔账号模式模板（零改代码即可扩展新垂类），
并提供模式自适应的对标分层抽样（破圈爆款 / 藏或转专长 / 近期新作 / 低赞反例）、首尾双截逐字稿截取、
跨笔记评论去水聚合（共鸣热评 + 提问/痛点信号评）与跨赛道/缺逐字稿预警检查。
"""

import json
import os
import re
import sqlite3
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
ARCHETYPES_DIR = os.path.join(ROOT_DIR, "skills", "account-architect", "archetypes")

_META_PATTERN = re.compile(r"<!--\s*archetype-meta\s*([\s\S]*?)\s*-->", re.IGNORECASE)
_PURE_AT_OR_EMOJI = re.compile(r"^[\s@＠\w\u4e00-\u9fff]{0,2}$|^[\s@#\[\]哈哈嘿嘿呜呜嗯啊哦噢…,.!?！？。]+$")


def _parse_archetype_file(file_path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except Exception:
        return None

    meta: Dict[str, Any] = {}
    body = raw.strip()
    m = _META_PATTERN.search(raw)
    if m:
        try:
            parsed_meta = json.loads(m.group(1).strip())
            if isinstance(parsed_meta, dict):
                meta = parsed_meta
        except Exception:
            meta = {}
        body = (raw[: m.start()] + raw[m.end() :]).strip()

    stem = os.path.splitext(os.path.basename(file_path))[0]
    mode_id = str(meta.get("id") or stem).strip()
    sampling = meta.get("sampling") if isinstance(meta.get("sampling"), dict) else {}
    return {
        "id": mode_id,
        "order": int(meta.get("order") or 50),
        "label": str(meta.get("label") or mode_id),
        "description": str(meta.get("description") or ""),
        "sampling": {
            "metric_focus": str(sampling.get("metric_focus") or "balanced"),
            "transcript_mode": str(sampling.get("transcript_mode") or "head"),
            "head_chars": int(sampling.get("head_chars") or 460),
            "tail_chars": int(sampling.get("tail_chars") or 0),
            "prefer_transcript": bool(sampling.get("prefer_transcript", True)),
            "min_transcript_warn_ratio": float(sampling.get("min_transcript_warn_ratio") or 0.0),
        },
        "comment_signals": [str(x).strip() for x in (meta.get("comment_signals") or []) if str(x).strip()],
        "field_hints": meta.get("field_hints") if isinstance(meta.get("field_hints"), dict) else {},
        "prompt_markdown": body,
        "file_path": file_path,
    }


def list_archetypes() -> List[Dict[str, Any]]:
    """实时扫描 archetypes 目录加载全部可用账号模式，支持零改代码热扩展"""
    items: List[Dict[str, Any]] = []
    if os.path.isdir(ARCHETYPES_DIR):
        for fname in sorted(os.listdir(ARCHETYPES_DIR)):
            if not fname.lower().endswith(".md"):
                continue
            parsed = _parse_archetype_file(os.path.join(ARCHETYPES_DIR, fname))
            if parsed:
                items.append(parsed)
    items.sort(key=lambda x: (x["order"], x["id"]))
    return items


def get_archetype(mode_id: Optional[str]) -> Dict[str, Any]:
    target = (mode_id or "").strip()
    all_modes = list_archetypes()
    for m in all_modes:
        if m["id"] == target:
            return m
    for fallback_id in ("knowledge_private", "general"):
        for m in all_modes:
            if m["id"] == fallback_id:
                return m
    if all_modes:
        return all_modes[0]
    return {
        "id": "knowledge_private",
        "order": 1,
        "label": "AI 干货 / 教程私域",
        "description": "",
        "sampling": {
            "metric_focus": "collect",
            "transcript_mode": "head",
            "head_chars": 500,
            "tail_chars": 0,
            "prefer_transcript": True,
            "min_transcript_warn_ratio": 0.0,
        },
        "comment_signals": ["怎么", "求", "教程", "工具", "在哪"],
        "field_hints": {},
        "prompt_markdown": "",
        "file_path": "",
    }


def slice_transcript_by_mode(text: str, sampling_cfg: Dict[str, Any], scale: float = 1.0) -> str:
    """按模式截取口播/文案：干货取开头核心论点，剧情采用首尾双截保留高潮反转与商单植入"""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return ""
    mode = str(sampling_cfg.get("transcript_mode") or "head")
    head_len = max(160, int(int(sampling_cfg.get("head_chars") or 460) * scale))
    tail_len = max(0, int(int(sampling_cfg.get("tail_chars") or 0) * scale))

    if mode == "head_tail" and tail_len > 0:
        if len(cleaned) <= head_len + tail_len + 40:
            return cleaned
        return f"{cleaned[:head_len]} ...（中段略）... {cleaned[-tail_len:]}"

    if len(cleaned) <= head_len:
        return cleaned
    return f"{cleaned[:head_len]}..."


def _is_noise_comment(content: str) -> bool:
    txt = (content or "").strip()
    if len(txt) < 8:
        return True
    if txt.startswith("@") and txt.count(" ") == 0 and len(txt) < 18:
        return True
    if _PURE_AT_OR_EMOJI.match(txt):
        return True
    stripped_alpha = re.sub(r"[\[\]()【】@#\s.,!?！？。~—\-+]+", "", txt)
    if len(stripped_alpha) < 6:
        return True
    return False


def aggregate_blogger_comments(
    notes_rows: List[Dict[str, Any]],
    extract_comments_fn: Callable[[Any, int], tuple[list[dict], int]],
    signal_words: List[str],
    resonance_limit: int = 5,
    signal_limit: int = 6,
) -> Dict[str, List[Dict[str, Any]]]:
    """跨作品聚合博主评论：滤除低价值水评，拆分「高赞情绪共鸣」与「高价值需求/剧情反馈」两桶"""
    seen_texts = set()
    pool: List[Dict[str, Any]] = []

    for n in notes_rows:
        note_title = str(n.get("title") or "")[:18]
        cmts, _ = extract_comments_fn(n.get("comments_json") or "", 18)
        for c in cmts:
            text = re.sub(r"\s+", " ", str(c.get("content") or "")).strip()
            if _is_noise_comment(text):
                continue
            dedup_key = text[:40]
            if dedup_key in seen_texts:
                continue
            seen_texts.add(dedup_key)

            lower_txt = text.lower()
            hits = sum(1 for w in signal_words if w.lower() in lower_txt)
            if "?" in text or "？" in text:
                hits += 1
            pool.append({
                "likes": int(c.get("likes") or 0),
                "content": text[:110],
                "note_title": note_title,
                "signal_hits": hits,
            })

    signal_candidates = [p for p in pool if p["signal_hits"] > 0]
    signal_candidates.sort(key=lambda x: (x["signal_hits"], x["likes"]), reverse=True)
    signals = signal_candidates[:signal_limit]
    signal_keys = {s["content"][:40] for s in signals}

    resonance_candidates = [p for p in pool if p["content"][:40] not in signal_keys]
    resonance_candidates.sort(key=lambda x: x["likes"], reverse=True)
    resonances = resonance_candidates[:resonance_limit]

    return {"signals": signals, "resonance": resonances}


def score_candidate_note_by_mode(inspected: Dict[str, Any], archetype: Dict[str, Any]) -> float:
    """按账号模式打分候选选题来源（干货偏藏赞比，剧情商单偏转评比与完整台词）"""
    focus = str((archetype.get("sampling") or {}).get("metric_focus") or "balanced")
    viral_score = float(inspected.get("viral_ratio") or 0.0) * 0.55 + min(float(inspected.get("likes") or 0) / 10000.0, 5.0) * 0.25
    collect_bonus = min(float(inspected.get("collect_like_ratio") or 0.0), 1.5)
    share_comment_bonus = min(float(inspected.get("share_like_ratio") or 0.0) * 2.2 + float(inspected.get("comment_like_ratio") or 0.0) * 1.4, 2.2)
    transcript_bonus = 0.45 if inspected.get("has_transcript") else 0.0

    if focus == "collect":
        return viral_score + collect_bonus * 0.8 + transcript_bonus
    if focus == "share_comment":
        return viral_score + share_comment_bonus * 0.85 + (0.65 if inspected.get("has_transcript") else 0.0)
    return viral_score + (collect_bonus + share_comment_bonus) * 0.4 + transcript_bonus


def _pick_stratified_notes(
    notes: List[Dict[str, Any]],
    avg_likes: float,
    archetype: Dict[str, Any],
    is_valid_tr_fn: Callable[[Optional[str]], bool],
    max_per_bucket: int = 2,
) -> List[tuple[str, Dict[str, Any]]]:
    """分层抽样：破圈爆款 / 模式专长 / 近期新作 / 低赞反例，且优待带有效逐字稿的样本"""
    if not notes:
        return []

    sampling = archetype.get("sampling") or {}
    focus = str(sampling.get("metric_focus") or "balanced")

    enriched: List[Dict[str, Any]] = []
    for n in notes:
        item = dict(n)
        likes = int(item.get("likes") or 0)
        collects = int(item.get("collects") or 0)
        comments_cnt = int(item.get("comments") or 0)
        shares = int(item.get("shares") or 0)
        item["_likes"] = likes
        item["_viral_ratio"] = round(likes / avg_likes, 2) if avg_likes > 0 else 0.0
        item["_collect_ratio"] = round(collects / likes, 2) if likes > 0 else 0.0
        item["_spread_ratio"] = round((shares * 2 + comments_cnt) / likes, 2) if likes > 0 else 0.0
        item["_has_tr"] = bool(is_valid_tr_fn(item.get("desc")))
        enriched.append(item)

    picked: List[tuple[str, Dict[str, Any]]] = []
    used_ids = set()

    def _take(tag: str, candidates: List[Dict[str, Any]], limit: int):
        cnt = 0
        for c in candidates:
            nid = str(c.get("id") or "")
            if nid in used_ids:
                continue
            used_ids.add(nid)
            picked.append((tag, c))
            cnt += 1
            if cnt >= limit:
                break

    # 1. 高赞破圈爆款（同等级优先保逐字稿）
    viral_sorted = sorted(enriched, key=lambda x: (x["_has_tr"], x["_likes"]), reverse=True)
    _take("高赞破圈爆款", viral_sorted, max_per_bucket)

    # 2. 模式专长爆款（干货看藏赞比，剧情看转评比；要求至少有基本互动底数）
    min_likes_floor = max(50, int(avg_likes * 0.25))
    specialty_pool = [x for x in enriched if x["_likes"] >= min_likes_floor] or enriched
    if focus == "collect":
        spec_sorted = sorted(specialty_pool, key=lambda x: (x["_has_tr"], x["_collect_ratio"], x["_likes"]), reverse=True)
        _take("高藏赞比干货", spec_sorted, max_per_bucket)
    elif focus == "share_comment":
        spec_sorted = sorted(specialty_pool, key=lambda x: (x["_has_tr"], x["_spread_ratio"], x["_likes"]), reverse=True)
        _take("高转评剧情", spec_sorted, max_per_bucket)
    else:
        spec_sorted = sorted(specialty_pool, key=lambda x: (x["_has_tr"], x["_collect_ratio"] + x["_spread_ratio"]), reverse=True)
        _take("高互动特色", spec_sorted, max_per_bucket)

    # 3. 近期最新趋势（防过时打法）
    recent_sorted = sorted(enriched, key=lambda x: (str(x.get("published_at") or ""), x["_likes"]), reverse=True)
    _take("近期新作趋势", recent_sorted, max_per_bucket)

    # 4. 低赞反例（用于反推避雷红线，仅展示标题与指标，不浪费口播字数）
    low_sorted = sorted(enriched, key=lambda x: x["_likes"])
    _take("低赞避雷对照", low_sorted, max_per_bucket)

    return picked


def build_stratified_benchmark_dossier(
    conn: sqlite3.Connection,
    ref_ids: List[int],
    archetype: Dict[str, Any],
    deep: bool,
    helpers: Dict[str, Any],
) -> tuple[List[str], List[str], List[str]]:
    """构建按账号模式自适应的分层对标拆解简报 + 预警提示"""
    if not ref_ids:
        return [], [], []

    find_skill_fn = helpers["find_blogger_skill_files"]
    read_limited_fn = helpers["read_text_limited"]
    is_valid_tr_fn = helpers["is_valid_transcript"]
    extract_cmts_fn = helpers["extract_top_comments"]
    format_distilled_fn = helpers["format_distilled_brief"]

    phs = ",".join("?" for _ in ref_ids)
    b_rows = conn.execute(
        f"""
        SELECT id, name, platform, category, total_notes, video_count, normal_count,
               avg_likes, avg_collects, avg_comments
        FROM bloggers
        WHERE id IN ({phs});
        """,
        ref_ids,
    ).fetchall()
    b_map = {int(r["id"]): dict(r) for r in b_rows}

    dist_rows = conn.execute(
        f"""
        SELECT blogger_id, title_patterns_json, cta_info_json, writing_structure_json,
               value_words_json, opinion_candidates_json
        FROM blogger_distilled
        WHERE blogger_id IN ({phs});
        """,
        ref_ids,
    ).fetchall()
    dist_map = {int(r["blogger_id"]): r for r in dist_rows}

    n_cnt = len(ref_ids)
    sampling = archetype.get("sampling") or {}
    scale = 1.0 if n_cnt <= 3 else (0.72 if n_cnt <= 6 else 0.5)
    bucket_cap = 2 if n_cnt <= 3 else 1
    gene_chars = 1000 if n_cnt <= 3 else (680 if n_cnt <= 6 else 420)
    signal_words = archetype.get("comment_signals") or []
    min_tr_ratio = float(sampling.get("min_transcript_warn_ratio") or 0.0)

    blocks: List[str] = []
    analyzed_names: List[str] = []
    warnings: List[str] = []
    observed_categories = set()

    for bid in ref_ids:
        b_dict = b_map.get(bid)
        if not b_dict:
            continue
        b_name = b_dict["name"]
        b_cat = (b_dict.get("category") or "").strip()
        if b_cat and b_cat not in {"未分类", "待诊断"}:
            observed_categories.add(b_cat)
        analyzed_names.append(b_name)

        sk = find_skill_fn(b_name)
        skill_path = sk.get("skill_md_path") or ""
        skill_content_inline = (sk.get("skill_content") or "").strip()
        file_hints = []
        if skill_path:
            file_hints.append(f"SKILL文件: {skill_path.replace(chr(92), '/')}")

        all_notes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, title, desc, type, likes, collects, comments, shares, comments_json, published_at
                FROM blogger_notes
                WHERE blogger_id = ?
                ORDER BY likes DESC;
                """,
                (bid,),
            ).fetchall()
        ]

        if not deep:
            top_notes = all_notes[:3]
            titles_str = " / ".join(f"《{(n['title'] or '')[:26]}》({n['likes']}赞)" for n in top_notes) or "暂无作品记录"
            skill_snip = skill_content_inline[:500] or read_limited_fn(skill_path, max_chars=500)
            gene = skill_snip or "暂无已提取 SKILL.md 文档"
            blocks.append(
                f"- 对标博主：{b_name}（{b_dict.get('platform') or ''} · {b_cat or '未分类'}）\n"
                f"  代表作：{titles_str}\n"
                f"  基因路径：{' | '.join(file_hints) if file_hints else '无'}\n"
                f"  创作指南节选：{gene[:450]}"
            )
            continue

        tr_cnt = sum(1 for n in all_notes if is_valid_tr_fn(n.get("desc")))
        tr_ratio = (tr_cnt / len(all_notes)) if all_notes else 0.0
        if min_tr_ratio > 0 and tr_ratio < min_tr_ratio:
            warnings.append(
                f"对标博主「{b_name}」在当前【{archetype['label']}】模式下仅 {tr_cnt}/{len(all_notes)} 篇有完整台词/正文逐字稿（建议去「对标灵感」语音转录 TOP 爆款后再反推，避免剧情反转盲区）。"
            )

        avg_likes = float(b_dict.get("avg_likes") or 0)
        if avg_likes <= 0 and all_notes:
            avg_likes = sum(int(n.get("likes") or 0) for n in all_notes) / max(len(all_notes), 1)

        stratified = _pick_stratified_notes(all_notes, avg_likes, archetype, is_valid_tr_fn, max_per_bucket=bucket_cap)
        note_lines: List[str] = []
        for idx, (bucket_tag, n) in enumerate(stratified, start=1):
            pub_str = str(n.get("published_at") or "")[:10]
            likes = int(n.get("likes") or 0)
            collects = int(n.get("collects") or 0)
            comments_cnt = int(n.get("comments") or 0)
            shares = int(n.get("shares") or 0)
            ratio_tag = f"{n['_viral_ratio']}x均值" if n["_viral_ratio"] > 0 else f"{likes}赞"
            header = (
                f"    {idx}. [{bucket_tag}] 《{(n.get('title') or '无标题')[:38]}》"
                f"（{pub_str or '未知日期'} · {likes}赞/{collects}藏/{comments_cnt}评/{shares}转 · {ratio_tag} · 藏赞比{n['_collect_ratio']}）"
            )
            sub_lines = [header]
            if bucket_tag != "低赞避雷对照" and is_valid_tr_fn(n.get("desc")):
                excerpt = slice_transcript_by_mode(n.get("desc") or "", sampling, scale=scale)
                sub_lines.append(f"       口播/台词切片：{excerpt}")
            elif bucket_tag != "低赞避雷对照":
                sub_lines.append("       口播/台词切片：（该篇暂无语音转录逐字稿）")
            note_lines.append("\n".join(sub_lines))

        cmt_agg = aggregate_blogger_comments(
            all_notes,
            extract_cmts_fn,
            signal_words=signal_words,
            resonance_limit=5 if n_cnt <= 3 else 3,
            signal_limit=6 if n_cnt <= 3 else 4,
        )
        cmt_blocks: List[str] = []
        if cmt_agg["signals"]:
            sig_str = " | ".join(
                f"[{c['likes']}赞·《{c['note_title']}》] {c['content']}" for c in cmt_agg["signals"]
            )
            cmt_blocks.append(f"  - 需求/情绪高信号评论：{sig_str}")
        if cmt_agg["resonance"]:
            res_str = " | ".join(
                f"[{c['likes']}赞·《{c['note_title']}》] {c['content']}" for c in cmt_agg["resonance"]
            )
            cmt_blocks.append(f"  - 高赞共鸣热评：{res_str}")

        skill_text = skill_content_inline[:gene_chars] or read_limited_fn(skill_path, max_chars=gene_chars)
        dist_brief = format_distilled_fn(dist_map.get(bid))

        section_lines = [
            f"### 对标博主：{b_name}（{b_dict.get('platform') or '未知'} · {b_cat or '未分类'}）",
            f"- 账号基本盘：共 {len(all_notes)} 篇作品（有效逐字稿 {tr_cnt} 篇）｜均赞 {int(b_dict.get('avg_likes') or 0)}｜均藏 {int(b_dict.get('avg_collects') or 0)}｜均评 {int(b_dict.get('avg_comments') or 0)}",
            f"- 创作指南路径：{' | '.join(file_hints) if file_hints else '暂未生成 SKILL.md'}",
        ]
        if dist_brief:
            section_lines.append(f"- 物理蒸馏数据特征：{dist_brief}")
        if skill_text:
            section_lines.append(f"- 创作指南 (SKILL.md 节选)：\n{skill_text}")
        section_lines.append("- 分层样本（破圈/专长/近况/反例）：\n" + ("\n".join(note_lines) if note_lines else "    暂无代表作记录"))
        if cmt_blocks:
            section_lines.append("- 跨作品去水评论聚合：\n" + "\n".join(cmt_blocks))
        blocks.append("\n".join(section_lines))

    if deep and len(observed_categories) >= 2:
        warnings.append(
            f"所选对标分属不同大类赛道（{' / '.join(sorted(observed_categories))}），请注意在审校时明确「用谁的题材 × 学谁的表达」，避免捏出跨界缝合怪。"
        )
    if deep and len(ref_ids) >= 5:
        warnings.append(f"本次同时勾选了 {len(ref_ids)} 位对标，超过 4 位容易互相稀释风格辨识度，建议聚焦核心 2~4 位精炼。")

    return blocks, analyzed_names, warnings

