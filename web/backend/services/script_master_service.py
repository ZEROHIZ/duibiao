"""
web/backend/services/script_master_service.py
核心职责：管理「脚本母本（story_frameworks） × 跨账号变体实例（framework_variants）」两层结构与高胜率母本聚合引擎。
主要功能：
1. backfill_existing_framework_variants：幂等为历史已拉片/已关联作品的母本补写首条 confirmed 变体记录。
2. compute_framework_stats_map：实时聚合每个母本的跨账号拍过数（去重 blogger_id）、胜率（默认 viral_multiple >= 1.5x 达标）、均倍与待核变体数。
3. list_framework_variants：列出某母本下各账号的实拍作品与二创改法对照，并关联作品是否已完成视频拉片。
4. match_or_attach_framework_variant：规则初筛 Top 8 候选母本 + LLM 严格判同（核心反转机关一致 + >=70% 节拍一致），按置信度 >=85 自动归并（并支持拉片升级母本）、60~84 挂为待确认、<60 新建母本。
5. scan_benchmark_notes_to_masters：面向多对标号的纯文本低成本批量扫描流水线，先抽节拍骨架再自动归档母本。
6. resolve_variant_action & merge_frameworks：支持人工确认同本 / 拆成新母本 / 移出，以及手动合并两个母本并自动迁移变体去重。
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from web.backend.services.story_ai import (
        PLAIN_SPEECH_FRAMEWORK_RULES,
        _build_domain_classification_hint,
        _extract_json_block,
        _normalize_hook_3s,
        _normalize_ip_memes,
        _normalize_slots,
        _run_llm,
        resolve_engine,
    )
    from web.backend.services.studio_taxonomy import list_domains
except ImportError:
    from services.story_ai import (
        PLAIN_SPEECH_FRAMEWORK_RULES,
        _build_domain_classification_hint,
        _extract_json_block,
        _normalize_hook_3s,
        _normalize_ip_memes,
        _normalize_slots,
        _run_llm,
        resolve_engine,
    )
    from services.studio_taxonomy import list_domains

DEFAULT_WIN_THRESHOLD = 1.5


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def empty_framework_stats() -> Dict[str, Any]:
    return {
        "account_count": 0,
        "variant_count": 0,
        "pending_count": 0,
        "win_count": 0,
        "win_rate": 0.0,
        "avg_viral_multiple": 0.0,
        "max_likes": 0,
        "win_score": 0.0,
        "win_threshold": DEFAULT_WIN_THRESHOLD,
    }


def _bigrams(text: str) -> set:
    s = re.sub(r"[\s\W_]+", "", (text or "").lower())
    if len(s) < 2:
        return set(s)
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _format_hook_summary(hook_3s: Any) -> str:
    hk = hook_3s if isinstance(hook_3s, dict) else {}
    parts = [str(hk.get("hook_type") or "").strip(), str(hk.get("conflict_or_curiosity") or "").strip()]
    parts = [p for p in parts if p]
    return " · ".join(parts)[:140]


def _format_ip_used(ip_memes: Any) -> str:
    ipm = ip_memes if isinstance(ip_memes, dict) else {}
    ips = [str(x).strip() for x in (ipm.get("ips") or []) if str(x).strip()]
    memes = [str(x).strip() for x in (ipm.get("memes") or []) if str(x).strip()]
    tags = [f"IP:{x}" for x in ips[:3]] + [f"梗:{x}" for x in memes[:3]]
    return " / ".join(tags)[:140]


def backfill_existing_framework_variants(conn: sqlite3.Connection) -> int:
    """为已关联 source_note_id 但尚未在 framework_variants 登记的历史母本幂等补写首条 confirmed 变体。"""
    fw_rows = conn.execute(
        """
        SELECT f.id, f.title, f.source_note_id, f.source_url, f.hook_3s_json, f.ip_memes_json, f.forensic_json
        FROM story_frameworks f
        WHERE COALESCE(f.source_note_id, '') != ''
          AND NOT EXISTS (
              SELECT 1 FROM framework_variants v WHERE v.note_id = f.source_note_id
          )
        """
    ).fetchall()
    inserted = 0
    for r in fw_rows:
        nid = str(r["source_note_id"] or "").strip()
        if not nid:
            continue
        note = conn.execute(
            """
            SELECT n.id, n.title, n.likes, n.blogger_id, b.name AS blogger_name, COALESCE(b.avg_likes, 0) AS avg_likes
            FROM blogger_notes n
            LEFT JOIN bloggers b ON b.id = n.blogger_id
            WHERE n.id = ?
            LIMIT 1
            """,
            (nid,),
        ).fetchone()
        blogger_id = int(note["blogger_id"] or 0) if note else 0
        blogger_name = str(note["blogger_name"] or "") if note else ""
        note_title = str(note["title"] or r["title"] or "") if note else str(r["title"] or "")
        likes = int(note["likes"] or 0) if note else 0
        avg_likes = int(note["avg_likes"] or 0) if note else 0
        viral_mult = round(likes / max(500, avg_likes), 2) if likes > 0 else 0.0
        hk = _safe_json_loads(r["hook_3s_json"], {})
        ipm = _safe_json_loads(r["ip_memes_json"], {})
        forensic = _safe_json_loads(r["forensic_json"], {})
        src_mode = "forensic" if isinstance(forensic, dict) and forensic else "manual"
        conn.execute(
            """
            INSERT INTO framework_variants (
                framework_id, note_id, blogger_id, blogger_name, note_title, source_url,
                likes, viral_multiple, adaptation_diff, hook_3s_summary, ip_used,
                match_confidence, match_status, source_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 100, 'confirmed', ?)
            """,
            (
                int(r["id"]),
                nid,
                blogger_id,
                blogger_name,
                note_title[:120],
                str(r["source_url"] or ""),
                likes,
                viral_mult,
                "母本首发原型样本",
                _format_hook_summary(hk),
                _format_ip_used(ipm),
                src_mode,
            ),
        )
        inserted += 1
    if inserted:
        conn.commit()
    return inserted


def compute_framework_stats_map(
    conn: sqlite3.Connection,
    win_threshold: float = DEFAULT_WIN_THRESHOLD,
) -> Dict[int, Dict[str, Any]]:
    """一次聚合所有母本的跨账号数、胜率、均倍、最高赞与待审核变体数。"""
    rows = conn.execute(
        """
        SELECT v.framework_id, v.blogger_id, v.blogger_name, v.likes, v.viral_multiple, v.match_status,
               COALESCE(n.likes, v.likes) AS live_likes,
               COALESCE(b.avg_likes, 0) AS live_avg_likes,
               COALESCE(b.name, v.blogger_name) AS live_blogger_name
        FROM framework_variants v
        LEFT JOIN blogger_notes n ON n.id = v.note_id AND COALESCE(v.note_id, '') != ''
        LEFT JOIN bloggers b ON b.id = COALESCE(NULLIF(n.blogger_id, 0), v.blogger_id)
        """
    ).fetchall()

    acc_map: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        fw_id = int(r["framework_id"] or 0)
        if fw_id <= 0:
            continue
        bucket = acc_map.setdefault(
            fw_id,
            {
                "accounts": set(),
                "variant_count": 0,
                "pending_count": 0,
                "win_count": 0,
                "mult_sum": 0.0,
                "max_likes": 0,
            },
        )
        status = str(r["match_status"] or "confirmed").strip().lower()
        if status == "pending":
            bucket["pending_count"] += 1
            continue

        bid = int(r["blogger_id"] or 0)
        bname = str(r["live_blogger_name"] or r["blogger_name"] or "").strip()
        acct_key = f"id:{bid}" if bid > 0 else (f"name:{bname}" if bname else f"row:{id(r)}")
        bucket["accounts"].add(acct_key)
        bucket["variant_count"] += 1

        live_likes = int(r["live_likes"] or r["likes"] or 0)
        live_avg = int(r["live_avg_likes"] or 0)
        v_mult = round(live_likes / max(500, live_avg), 2) if (live_likes > 0 and live_avg > 0) else float(r["viral_multiple"] or 0.0)
        bucket["mult_sum"] += v_mult
        if live_likes > bucket["max_likes"]:
            bucket["max_likes"] = live_likes
        if v_mult >= win_threshold:
            bucket["win_count"] += 1

    out: Dict[int, Dict[str, Any]] = {}
    for fw_id, b in acc_map.items():
        vc = b["variant_count"]
        ac = len(b["accounts"])
        wc = b["win_count"]
        win_rate = round((wc / vc) * 100, 1) if vc > 0 else 0.0
        avg_mult = round(b["mult_sum"] / vc, 2) if vc > 0 else 0.0
        # 综合胜率分：跨不同账号验证权重最高，其次胜率与均倍
        win_score = round(ac * 35.0 + win_rate * 0.45 + min(avg_mult, 6.0) * 8.0, 2)
        out[fw_id] = {
            "account_count": ac,
            "variant_count": vc,
            "pending_count": b["pending_count"],
            "win_count": wc,
            "win_rate": win_rate,
            "avg_viral_multiple": avg_mult,
            "max_likes": b["max_likes"],
            "win_score": win_score,
            "win_threshold": win_threshold,
        }
    return out


def list_framework_variants(conn: sqlite3.Connection, framework_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT v.*,
               COALESCE(n.likes, v.likes) AS live_likes,
               COALESCE(n.title, v.note_title) AS live_title,
               COALESCE(b.name, v.blogger_name) AS live_blogger_name,
               COALESCE(b.avg_likes, 0) AS live_avg_likes,
               (SELECT COUNT(*) FROM story_frameworks f2 WHERE f2.source_note_id = v.note_id AND COALESCE(f2.forensic_json, '') NOT IN ('', '{}')) AS has_forensic_note
        FROM framework_variants v
        LEFT JOIN blogger_notes n ON n.id = v.note_id AND COALESCE(v.note_id, '') != ''
        LEFT JOIN bloggers b ON b.id = COALESCE(NULLIF(n.blogger_id, 0), v.blogger_id)
        WHERE v.framework_id = ?
        ORDER BY CASE WHEN v.match_status = 'pending' THEN 0 ELSE 1 END ASC,
                 v.viral_multiple DESC,
                 live_likes DESC,
                 v.id DESC
        """,
        (framework_id,),
    ).fetchall()

    items: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        live_likes = int(d.get("live_likes") or d.get("likes") or 0)
        live_avg = int(d.get("live_avg_likes") or 0)
        viral_mult = round(live_likes / max(500, live_avg), 2) if (live_likes > 0 and live_avg > 0) else float(d.get("viral_multiple") or 0.0)
        snap = _safe_json_loads(d.get("candidate_snapshot_json"), {})
        items.append(
            {
                "id": int(d["id"]),
                "framework_id": int(d["framework_id"]),
                "note_id": str(d.get("note_id") or ""),
                "blogger_id": int(d.get("blogger_id") or 0),
                "blogger_name": str(d.get("live_blogger_name") or d.get("blogger_name") or "未知账号"),
                "note_title": str(d.get("live_title") or d.get("note_title") or "未命名作品"),
                "source_url": str(d.get("source_url") or ""),
                "likes": live_likes,
                "viral_multiple": viral_mult,
                "adaptation_diff": str(d.get("adaptation_diff") or ""),
                "hook_3s_summary": str(d.get("hook_3s_summary") or ""),
                "ip_used": str(d.get("ip_used") or ""),
                "match_confidence": int(d.get("match_confidence") or 100),
                "match_status": str(d.get("match_status") or "confirmed"),
                "source_mode": str(d.get("source_mode") or "forensic"),
                "has_snapshot": isinstance(snap, dict) and bool(snap.get("title") or snap.get("core_engine")),
                "has_forensic": bool(int(d.get("has_forensic_note") or 0) > 0 or d.get("source_mode") == "forensic"),
                "created_at": str(d.get("created_at") or ""),
            }
        )
    return items


def _prefilter_candidate_masters(
    conn: sqlite3.Connection,
    domain: str,
    drive_tag: str,
    core_engine: str,
    slots: List[Dict[str, Any]],
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """零 Token 初筛同赛道下骨架最接近的 Top K 母本（只比脱壳骨架与反转引擎，不比原片人名）。"""
    rows = conn.execute(
        """
        SELECT id, title, domain, drive_tag, core_engine, emotion_arc, hook_3s_json, ip_memes_json, slots_json
        FROM story_frameworks
        WHERE COALESCE(domain, 'story') = ?
        ORDER BY updated_at DESC, id DESC
        LIMIT 80
        """,
        (domain or "story",),
    ).fetchall()

    query_slots_txt = " ".join(str(s.get("abstract_structure") or s.get("slot_name") or "") for s in (slots or []))
    q_bg = _bigrams(f"{core_engine} {query_slots_txt}")

    scored: List[Tuple[float, Dict[str, Any]]] = []
    for r in rows:
        d = dict(r)
        fw_slots = _safe_json_loads(d.get("slots_json"), [])
        fw_slots_txt = " ".join(str(s.get("abstract_structure") or s.get("slot_name") or "") for s in (fw_slots or []) if isinstance(s, dict))
        c_bg = _bigrams(f"{d.get('core_engine', '')} {fw_slots_txt}")
        sim = (len(q_bg & c_bg) / max(1, min(len(q_bg), len(c_bg)))) if (q_bg and c_bg) else 0.0
        bonus = 0.15 if (drive_tag and str(d.get("drive_tag") or "").strip() == drive_tag.strip()) else 0.0
        scored.append(
            (
                sim + bonus,
                {
                    "id": int(d["id"]),
                    "title": str(d.get("title") or ""),
                    "drive_tag": str(d.get("drive_tag") or ""),
                    "core_engine": str(d.get("core_engine") or ""),
                    "slots": [str(s.get("abstract_structure") or s.get("slot_name") or "") for s in (fw_slots or [])[:6] if isinstance(s, dict)],
                },
            )
        )
    scored.sort(key=lambda x: -x[0])
    return [it for _, it in scored[:limit]]


def _judge_same_script_with_llm(
    new_skeleton: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """用 LLM 严判新片与候选母本是否属于「同一个可复用脚本母本」。"""
    sys_prompt = """你是短视频脚本母本库主编，负责判断一篇新拆解的作品是不是和库里已有母本拍的是「同一个脚本」。
判定必须极其严格，用大白话作答：
1. 只有当【核心反转机关一致】且【关键 3~5 步情节节拍顺序基本相同】——只是换了角色（如婆婆换老板、儿子换闺蜜）、换了年代/场景/物件或借了不同 IP/热梗——才能判 decision="same_script"。
2. 仅仅是同样“逆袭打脸”或同样“家庭催泪”，但反转机关或叙事顺序不一样，必须判 decision="new_script"！宁可漏并，绝不乱合并。
3. confidence 为 0~100 整数：
   - 85~100：非常确定是换壳重拍同一脚本；
   - 60~84：高度疑似同本，需要人工确认；
   - <60：请直接判 new_script。
4. 如果是 same_script，必须在 adaptation_diff 用一句话写清“新片具体改了什么壳”（例如：把农村妈妈旧棉袄换成外卖员旧头盔，前3秒改用先给结果倒置）。"""

    new_view = {
        "title": new_skeleton.get("title") or "",
        "drive_tag": new_skeleton.get("drive_tag") or "",
        "core_engine": new_skeleton.get("core_engine") or "",
        "hook_3s": new_skeleton.get("hook_3s") or {},
        "ip_memes": new_skeleton.get("ip_memes") or {},
        "beat_slots": [
            str(s.get("abstract_structure") or s.get("slot_name") or "")
            for s in (new_skeleton.get("slots") or [])[:6]
            if isinstance(s, dict)
        ],
    }

    user_prompt = f"""【新作品骨架】
{json.dumps(new_view, ensure_ascii=False)}

【库内候选母本 Top {len(candidates)}】
{json.dumps(candidates, ensure_ascii=False)}

请严格输出如下 JSON 对象：
{{
  "decision": "same_script 或 new_script",
  "target_framework_id": 0,
  "confidence": 0,
  "adaptation_diff": "一句大白话说明这个新作品具体改了哪些角色/场景/IP/前3秒钩子（new_script 则写核心原型亮点）"
}}"""

    raw = _run_llm(engine, cfg, sys_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw) if isinstance(raw, str) else {}
    if not isinstance(parsed, dict):
        return {"decision": "new_script", "target_framework_id": 0, "confidence": 0, "adaptation_diff": ""}

    dec = str(parsed.get("decision") or "new_script").strip().lower()
    try:
        target_id = int(parsed.get("target_framework_id") or 0)
    except Exception:
        target_id = 0
    try:
        conf = max(0, min(100, int(parsed.get("confidence") or 0)))
    except Exception:
        conf = 0
    valid_ids = {int(c["id"]) for c in candidates}
    if dec != "same_script" or target_id not in valid_ids:
        dec = "new_script"
        target_id = 0

    return {
        "decision": dec,
        "target_framework_id": target_id,
        "confidence": conf,
        "adaptation_diff": str(parsed.get("adaptation_diff") or "").strip()[:180],
    }


def _upsert_variant_row(
    conn: sqlite3.Connection,
    *,
    framework_id: int,
    note_meta: Dict[str, Any],
    extracted: Dict[str, Any],
    adaptation_diff: str,
    confidence: int,
    match_status: str,
    source_mode: str,
    save_snapshot: bool = False,
) -> int:
    nid = str(note_meta.get("note_id") or "").strip()
    existing = (
        conn.execute("SELECT id FROM framework_variants WHERE note_id = ? LIMIT 1", (nid,)).fetchone()
        if nid
        else None
    )
    snap_json = json.dumps(extracted, ensure_ascii=False) if save_snapshot else "{}"
    hk_sum = _format_hook_summary(extracted.get("hook_3s"))
    ip_used = _format_ip_used(extracted.get("ip_memes"))
    likes = int(note_meta.get("likes") or 0)
    v_mult = float(note_meta.get("viral_multiple") or 0.0)
    diff_txt = (adaptation_diff or "同母本换壳二创").strip()[:220]

    if existing:
        vid = int(existing["id"])
        conn.execute(
            """
            UPDATE framework_variants
            SET framework_id = ?, blogger_id = ?, blogger_name = ?, note_title = ?, source_url = ?,
                likes = ?, viral_multiple = ?, adaptation_diff = ?, hook_3s_summary = ?, ip_used = ?,
                match_confidence = ?, match_status = ?, source_mode = ?, candidate_snapshot_json = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                framework_id,
                int(note_meta.get("blogger_id") or 0),
                str(note_meta.get("blogger_name") or ""),
                str(note_meta.get("note_title") or extracted.get("title") or "")[:120],
                str(note_meta.get("source_url") or ""),
                likes,
                v_mult,
                diff_txt,
                hk_sum,
                ip_used,
                confidence,
                match_status,
                source_mode,
                snap_json,
                vid,
            ),
        )
        conn.commit()
        return vid

    cur = conn.execute(
        """
        INSERT INTO framework_variants (
            framework_id, note_id, blogger_id, blogger_name, note_title, source_url,
            likes, viral_multiple, adaptation_diff, hook_3s_summary, ip_used,
            match_confidence, match_status, source_mode, candidate_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            framework_id,
            nid,
            int(note_meta.get("blogger_id") or 0),
            str(note_meta.get("blogger_name") or ""),
            str(note_meta.get("note_title") or extracted.get("title") or "")[:120],
            str(note_meta.get("source_url") or ""),
            likes,
            v_mult,
            diff_txt,
            hk_sum,
            ip_used,
            confidence,
            match_status,
            source_mode,
            snap_json,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _upgrade_master_with_forensic(
    conn: sqlite3.Connection,
    framework_id: int,
    extracted: Dict[str, Any],
    note_meta: Dict[str, Any],
    public_sheets: List[Dict[str, Any]],
    transcript_text: str,
) -> None:
    """若被归并的母本此前仅由文本扫描建立（尚未抽帧拉片），则用本次完整拉片数据原地升级该母本。"""
    row = conn.execute("SELECT forensic_json, contact_sheets_json, hook_3s_json, ip_memes_json FROM story_frameworks WHERE id = ?", (framework_id,)).fetchone()
    if not row:
        return
    cur_forensic = _safe_json_loads(row["forensic_json"], {})
    new_forensic = extracted.get("forensic_data") if isinstance(extracted.get("forensic_data"), dict) else {}
    if not cur_forensic and new_forensic:
        conn.execute(
            """
            UPDATE story_frameworks
            SET slots_json = ?, pov_variants_json = ?, hook_3s_json = ?, ip_memes_json = ?,
                contact_sheets_json = ?, forensic_json = ?, source_transcript = ?,
                source_note_id = COALESCE(NULLIF(source_note_id, ''), ?),
                source_url = COALESCE(NULLIF(source_url, ''), ?),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                json.dumps(extracted.get("slots") or [], ensure_ascii=False),
                json.dumps(extracted.get("pov_variants") or [], ensure_ascii=False),
                json.dumps(_normalize_hook_3s(extracted.get("hook_3s"), forensic_data=new_forensic, slots=extracted.get("slots")), ensure_ascii=False),
                json.dumps(_normalize_ip_memes(extracted.get("ip_memes")), ensure_ascii=False),
                json.dumps(public_sheets or [], ensure_ascii=False),
                json.dumps(new_forensic, ensure_ascii=False),
                transcript_text,
                str(note_meta.get("note_id") or ""),
                str(note_meta.get("source_url") or ""),
                framework_id,
            ),
        )
        conn.commit()


def match_or_attach_framework_variant(
    conn: sqlite3.Connection,
    *,
    extracted: Dict[str, Any],
    note_meta: Dict[str, Any],
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
    is_forensic_upgrade: bool = False,
    source_mode: str = "forensic",
    public_sheets: Optional[List[Dict[str, Any]]] = None,
    transcript_text: str = "",
    insert_framework_fn: Optional[Callable[[sqlite3.Connection, Dict[str, Any]], int]] = None,
    judge_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    核心归档分流器：
    - 无相似母本或判为 new_script（<60）-> 新建母本 + 记第 1 条 confirmed 变体；
    - same_script 且 confidence >= 85 -> 归并到原母本 + 记 confirmed 变体（拉片时顺带升级缺失分镜）；
    - same_script 且 60 <= confidence < 85 -> 挂到原母本标 pending 待确认，同时保留 snapshot 供随时拆新。
    """
    domain = str(extracted.get("domain") or "story").strip().lower() or "story"
    drive_tag = str(extracted.get("drive_tag") or "").strip()
    core_engine = str(extracted.get("core_engine") or "").strip()
    slots = extracted.get("slots") if isinstance(extracted.get("slots"), list) else []

    candidates = _prefilter_candidate_masters(conn, domain, drive_tag, core_engine, slots, limit=8)
    judgement = {"decision": "new_script", "target_framework_id": 0, "confidence": 100, "adaptation_diff": "母本首发原型"}

    if candidates:
        try:
            fn = judge_fn or _judge_same_script_with_llm
            judgement = fn(extracted, candidates, engine, cfg, model_override=model_override)
        except Exception:
            judgement = {"decision": "new_script", "target_framework_id": 0, "confidence": 0, "adaptation_diff": ""}

    dec = judgement["decision"]
    target_id = int(judgement.get("target_framework_id") or 0)
    conf = int(judgement.get("confidence") or 0)
    diff = str(judgement.get("adaptation_diff") or "").strip()

    if dec == "same_script" and target_id > 0 and conf >= 85:
        _upsert_variant_row(
            conn,
            framework_id=target_id,
            note_meta=note_meta,
            extracted=extracted,
            adaptation_diff=diff or "高置信度归并同本二创",
            confidence=conf,
            match_status="confirmed",
            source_mode=source_mode,
            save_snapshot=False,
        )
        if is_forensic_upgrade:
            _upgrade_master_with_forensic(
                conn,
                target_id,
                extracted,
                note_meta,
                public_sheets or [],
                transcript_text or str(extracted.get("cleaned_transcript") or ""),
            )
        return {"outcome": "merged_confirmed", "framework_id": target_id, "confidence": conf, "adaptation_diff": diff}

    if dec == "same_script" and target_id > 0 and 60 <= conf < 85:
        _upsert_variant_row(
            conn,
            framework_id=target_id,
            note_meta=note_meta,
            extracted=extracted,
            adaptation_diff=diff or "疑似同本改写（待人工核对）",
            confidence=conf,
            match_status="pending",
            source_mode=source_mode,
            save_snapshot=True,
        )
        return {"outcome": "attached_pending", "framework_id": target_id, "confidence": conf, "adaptation_diff": diff}

    if not insert_framework_fn:
        raise ValueError("insert_framework_fn 不能为空")

    new_fw_id = insert_framework_fn(
        conn,
        {
            "title": extracted.get("title") or "未命名框架",
            "domain": domain,
            "drive_tag": drive_tag,
            "use_case_tags": extracted.get("use_case_tags") or [domain],
            "core_engine": core_engine,
            "emotion_arc": extracted.get("emotion_arc") or "",
            "hook_3s": extracted.get("hook_3s") or {},
            "ip_memes": extracted.get("ip_memes") or {},
            "slots": slots,
            "pov_variants": extracted.get("pov_variants") or [],
            "source_type": note_meta.get("source_type") or ("benchmark_note" if note_meta.get("note_id") else "manual"),
            "source_url": note_meta.get("source_url") or "",
            "source_note_id": note_meta.get("note_id") or "",
            "source_transcript": transcript_text or str(extracted.get("cleaned_transcript") or ""),
            "contact_sheets": public_sheets or [],
            "forensic_data": extracted.get("forensic_data") or {},
        },
    )
    _upsert_variant_row(
        conn,
        framework_id=new_fw_id,
        note_meta=note_meta,
        extracted=extracted,
        adaptation_diff=diff or "母本首发原型样本",
        confidence=100,
        match_status="confirmed",
        source_mode=source_mode,
        save_snapshot=False,
    )
    return {"outcome": "created_master", "framework_id": new_fw_id, "confidence": 100, "adaptation_diff": diff}


def extract_lightweight_script_skeleton(
    note_row: Dict[str, Any],
    available_domains: List[Dict[str, Any]],
    domain_override: str,
    engine: str,
    cfg: dict,
    model_override: Optional[str] = None,
) -> Dict[str, Any]:
    """面向多对标账号批量扫描的低成本纯文本脚本抽壳（不抽帧，仅抽 3~5 步节拍 + 钩子 + IP/梗）。"""
    title = str(note_row.get("title") or "").strip()
    desc = str(note_row.get("desc") or "").strip()
    summary = str(note_row.get("cleaned_summary") or note_row.get("summary") or "").strip()
    body_txt = "\n".join(x for x in [f"标题：{title}", f"AI摘要：{summary[:900]}" if summary else "", f"文案/逐字稿：{desc[:2200]}" if desc else ""] if x)

    dom_hint = _build_domain_classification_hint(available_domains, domain_override)
    sys_prompt = f"""你是短视频脚本母本拆解编辑，负责阅读对标作品文案/逐字稿，判断是否包含可跨账号复用的故事/剧情/结构脚本。
{PLAIN_SPEECH_FRAMEWORK_RULES}
如果这篇内容只是纯碎碎念、无结构水帖或纯产品硬广没有脚本骨架，请直接判 keep=false。"""

    user_prompt = f"""{dom_hint}

【对标账号与作品】
账号：{note_row.get('blogger_name', '')} | 点赞：{note_row.get('likes', 0)}（均赞 {note_row.get('viral_multiple', 1.0)}x）
{body_txt}

请严格返回 JSON：
{{
  "keep": true,
  "skip_reason": "若 keep=false 写一句原因",
  "title": "10~20字直白脚本母本名（去掉具体人名）",
  "domain": "{domain_override if domain_override and domain_override != 'auto' else 'story'}",
  "drive_tag": "最匹配二级驱动标签",
  "use_case_tags": ["标签1", "标签2"],
  "core_engine": "一句大白话讲透这个本子的核心反转机关和爽点",
  "emotion_arc": "用 → 连接的观众情绪变化",
  "hook_3s": {{
    "hook_type": "冲突前置 / 猎奇反常 / 结果倒置 / 悬念提问 / 情绪暴击",
    "conflict_or_curiosity": "前3秒冲突或猎奇点",
    "visual_hook": "开头画面抓手（纯文本可留空）",
    "opening_line": "前3秒原话"
  }},
  "ip_memes": {{
    "ips": ["用到的知名IP，没有则[]"],
    "memes": ["用到的热梗/桥段，没有则[]"],
    "adaptation_way": "怎么借壳或二创，没有则留空"
  }},
  "slots": [
    {{"slot_name": "槽1：...", "abstract_structure": "用大括号占位符写这一步情节", "original_example": "本片具体人/物", "visual_notes": ""}}
  ]
}}"""

    raw = _run_llm(engine, cfg, sys_prompt, user_prompt, expect_json=True, model_override=model_override)
    parsed = _extract_json_block(raw) if isinstance(raw, str) else {}
    if not isinstance(parsed, dict) or parsed.get("keep") is False:
        return {"keep": False, "skip_reason": str((parsed or {}).get("skip_reason") or "未检测到可复用脚本骨架")}

    slots = _normalize_slots(parsed.get("slots"))
    if not parsed.get("core_engine") or len(slots) < 2:
        return {"keep": False, "skip_reason": "缺少核心反转或节拍不足2步"}

    valid_doms = {d["id"] for d in available_domains}
    req_dom = (domain_override or "").strip().lower()
    raw_dom = str(parsed.get("domain") or "").strip().lower()
    final_dom = req_dom if (req_dom and req_dom != "auto" and req_dom in valid_doms) else (raw_dom if raw_dom in valid_doms else "story")

    return {
        "keep": True,
        "title": str(parsed.get("title") or title or "未命名母本").strip()[:40],
        "domain": final_dom,
        "drive_tag": str(parsed.get("drive_tag") or "").strip(),
        "use_case_tags": parsed.get("use_case_tags") if isinstance(parsed.get("use_case_tags"), list) else [final_dom],
        "core_engine": str(parsed.get("core_engine") or "").strip(),
        "emotion_arc": str(parsed.get("emotion_arc") or "").strip(),
        "hook_3s": _normalize_hook_3s(parsed.get("hook_3s"), slots=slots),
        "ip_memes": _normalize_ip_memes(parsed.get("ip_memes")),
        "slots": slots[:6],
        "pov_variants": [],
        "cleaned_transcript": desc or summary or title,
        "forensic_data": {},
    }


def scan_benchmark_notes_to_masters(
    conn: sqlite3.Connection,
    *,
    domain: str = "story",
    days: int = 30,
    min_viral_multiple: float = 1.2,
    limit: int = 20,
    engine: str = "auto",
    model: str = "",
    cfg: dict,
    insert_framework_fn: Callable[[sqlite3.Connection, Dict[str, Any]], int],
    progress_cb: Optional[Callable[[str, int], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """批量扫描尚未归档的对标高赞作品（纯文本），自动归类合并母本或建新母本。"""
    backfill_existing_framework_variants(conn)
    avail_domains = list_domains(conn, include_disabled=False)
    resolved_engine = resolve_engine(engine or "auto", cfg)

    date_clause = ""
    params: List[Any] = []
    if int(days or 0) > 0:
        date_clause = "AND datetime(replace(substr(n.published_at, 1, 19), 'T', ' ')) >= datetime('now', ?)"
        params.append(f"-{int(days)} days")

    rows = conn.execute(
        f"""
        SELECT n.id, n.title, n.desc, n.summary, n.cleaned_summary, n.likes, n.blogger_id, n.published_at,
               b.name AS blogger_name, b.platform, COALESCE(b.avg_likes, 0) AS avg_likes,
               ROUND(CAST(COALESCE(n.likes, 0) AS REAL) / CASE WHEN COALESCE(b.avg_likes, 0) > 500 THEN b.avg_likes ELSE 500 END, 2) AS viral_multiple
        FROM blogger_notes n
        JOIN bloggers b ON b.id = n.blogger_id
        WHERE NOT EXISTS (SELECT 1 FROM framework_variants v WHERE v.note_id = n.id)
          AND (
              (LENGTH(TRIM(COALESCE(n.desc, ''))) >= 25 AND COALESCE(n.desc, '') NOT LIKE 'http%' AND COALESCE(n.desc, '') NOT LIKE '[%')
              OR LENGTH(TRIM(COALESCE(n.cleaned_summary, n.summary, ''))) >= 25
          )
          {date_clause}
        ORDER BY viral_multiple DESC, COALESCE(n.likes, 0) DESC
        LIMIT 240
        """,
        tuple(params),
    ).fetchall()

    candidates: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        if float(d.get("viral_multiple") or 0) >= float(min_viral_multiple or 0):
            candidates.append(d)
        if len(candidates) >= max(1, min(50, int(limit or 20))):
            break

    total = len(candidates)
    if not total:
        return {
            "scanned": 0,
            "created_masters": 0,
            "merged_confirmed": 0,
            "attached_pending": 0,
            "skipped": 0,
            "message": "没有找到符合条件的未归档对标作品。",
        }

    stats = {"scanned": total, "created_masters": 0, "merged_confirmed": 0, "attached_pending": 0, "skipped": 0, "errors": 0}
    for idx, note in enumerate(candidates, 1):
        pct = 10 + int((idx / total) * 85)
        if progress_cb:
            progress_cb(f"正在扫描第 {idx}/{total} 条：{note['blogger_name']} · 《{str(note['title'])[:18]}》", pct)
        try:
            skel = extract_lightweight_script_skeleton(
                note,
                available_domains=avail_domains,
                domain_override=domain,
                engine=resolved_engine,
                cfg=cfg,
                model_override=model or None,
            )
            if not skel.get("keep"):
                stats["skipped"] += 1
                if log_cb:
                    log_cb(f"[跳过] {note['blogger_name']}《{str(note['title'])[:20]}》: {skel.get('skip_reason')}")
                continue

            nid = str(note["id"])
            plat = str(note.get("platform") or "douyin").lower()
            src_url = f"https://www.douyin.com/video/{nid}" if plat == "douyin" else ""
            res = match_or_attach_framework_variant(
                conn,
                extracted=skel,
                note_meta={
                    "note_id": nid,
                    "blogger_id": int(note.get("blogger_id") or 0),
                    "blogger_name": str(note.get("blogger_name") or ""),
                    "note_title": str(note.get("title") or ""),
                    "source_url": src_url,
                    "source_type": "benchmark_note",
                    "likes": int(note.get("likes") or 0),
                    "viral_multiple": float(note.get("viral_multiple") or 0.0),
                },
                engine=resolved_engine,
                cfg=cfg,
                model_override=model or None,
                is_forensic_upgrade=False,
                source_mode="text_scan",
                transcript_text=skel.get("cleaned_transcript") or "",
                insert_framework_fn=insert_framework_fn,
            )
            out_key = res["outcome"]
            if out_key == "created_master":
                stats["created_masters"] += 1
            elif out_key == "merged_confirmed":
                stats["merged_confirmed"] += 1
            elif out_key == "attached_pending":
                stats["attached_pending"] += 1
            if log_cb:
                log_cb(f"[{out_key}] {note['blogger_name']}《{str(note['title'])[:18]}》-> #FW-{res['framework_id']} (conf={res['confidence']})")
        except Exception as e:
            stats["errors"] += 1
            if log_cb:
                log_cb(f"[失败] {note.get('id')}: {e}")

    return stats


def resolve_variant_action(
    conn: sqlite3.Connection,
    variant_id: int,
    action: str,
    insert_framework_fn: Callable[[sqlite3.Connection, Dict[str, Any]], int],
) -> Dict[str, Any]:
    """人工核对单条变体：confirm 确认同本 / split_new 拆出成独立新母本 / remove 移出。"""
    row = conn.execute("SELECT * FROM framework_variants WHERE id = ?", (variant_id,)).fetchone()
    if not row:
        raise KeyError("变体记录不存在")
    act = (action or "").strip().lower()
    if act not in ("confirm", "split_new", "remove"):
        raise ValueError("action 仅支持 confirm / split_new / remove")

    d = dict(row)
    if act == "remove":
        conn.execute("DELETE FROM framework_variants WHERE id = ?", (variant_id,))
        conn.commit()
        return {"action": "remove", "variant_id": variant_id}

    if act == "confirm":
        conn.execute(
            "UPDATE framework_variants SET match_status = 'confirmed', match_confidence = 100, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (variant_id,),
        )
        conn.commit()
        return {"action": "confirm", "variant_id": variant_id, "framework_id": int(d["framework_id"])}

    # split_new：把 pending 变体拆出为独立新母本
    snap = _safe_json_loads(d.get("candidate_snapshot_json"), {})
    if not isinstance(snap, dict) or not (snap.get("title") or snap.get("core_engine")):
        orig_fw = conn.execute("SELECT domain, drive_tag FROM story_frameworks WHERE id = ?", (int(d["framework_id"]),)).fetchone()
        snap = {
            "title": str(d.get("note_title") or "拆出独立母本")[:40],
            "domain": (orig_fw["domain"] if orig_fw else "story") or "story",
            "drive_tag": (orig_fw["drive_tag"] if orig_fw else "") or "",
            "use_case_tags": [],
            "core_engine": str(d.get("adaptation_diff") or d.get("note_title") or ""),
            "emotion_arc": "",
            "slots": [],
            "pov_variants": [],
        }
    new_fw_id = insert_framework_fn(
        conn,
        {
            "title": snap.get("title") or str(d.get("note_title") or "拆出独立母本"),
            "domain": snap.get("domain") or "story",
            "drive_tag": snap.get("drive_tag") or "",
            "use_case_tags": snap.get("use_case_tags") or [],
            "core_engine": snap.get("core_engine") or "",
            "emotion_arc": snap.get("emotion_arc") or "",
            "hook_3s": snap.get("hook_3s") or {},
            "ip_memes": snap.get("ip_memes") or {},
            "slots": snap.get("slots") or [],
            "pov_variants": snap.get("pov_variants") or [],
            "source_type": "benchmark_note" if d.get("note_id") else "manual",
            "source_url": d.get("source_url") or "",
            "source_note_id": d.get("note_id") or "",
            "source_transcript": snap.get("cleaned_transcript") or "",
            "contact_sheets": [],
            "forensic_data": snap.get("forensic_data") or {},
        },
    )
    conn.execute(
        """
        UPDATE framework_variants
        SET framework_id = ?, match_status = 'confirmed', match_confidence = 100,
            adaptation_diff = '从疑似变体拆出为独立母本', updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (new_fw_id, variant_id),
    )
    conn.commit()
    return {"action": "split_new", "variant_id": variant_id, "new_framework_id": new_fw_id}


def merge_frameworks(conn: sqlite3.Connection, source_fw_id: int, target_fw_id: int) -> Dict[str, Any]:
    """手动将 source_fw_id 合并进 target_fw_id：迁移并去重变体、补全缺失拉片数据、更新融合关联并删除源母本。"""
    if source_fw_id == target_fw_id:
        raise ValueError("源母本与目标母本不能相同")
    src = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (source_fw_id,)).fetchone()
    tgt = conn.execute("SELECT * FROM story_frameworks WHERE id = ?", (target_fw_id,)).fetchone()
    if not src or not tgt:
        raise KeyError("源母本或目标母本不存在")

    backfill_existing_framework_variants(conn)

    # 若目标母本缺少拉片分镜而源母本有，则迁移补齐
    tgt_forensic = _safe_json_loads(tgt["forensic_json"], {})
    src_forensic = _safe_json_loads(src["forensic_json"], {})
    if not tgt_forensic and src_forensic:
        conn.execute(
            """
            UPDATE story_frameworks
            SET forensic_json = ?, contact_sheets_json = ?, slots_json = ?, pov_variants_json = ?,
                hook_3s_json = ?, ip_memes_json = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                src["forensic_json"],
                src["contact_sheets_json"],
                src["slots_json"],
                src["pov_variants_json"],
                src["hook_3s_json"],
                src["ip_memes_json"],
                target_fw_id,
            ),
        )

    existing_note_ids = {
        str(r["note_id"]).strip()
        for r in conn.execute("SELECT note_id FROM framework_variants WHERE framework_id = ? AND COALESCE(note_id, '') != ''", (target_fw_id,)).fetchall()
    }

    src_vars = conn.execute("SELECT * FROM framework_variants WHERE framework_id = ?", (source_fw_id,)).fetchall()
    moved = 0
    for sv in src_vars:
        nid = str(sv["note_id"] or "").strip()
        if nid and nid in existing_note_ids:
            conn.execute("DELETE FROM framework_variants WHERE id = ?", (int(sv["id"]),))
            continue
        conn.execute(
            "UPDATE framework_variants SET framework_id = ?, match_status = 'confirmed', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (target_fw_id, int(sv["id"])),
        )
        if nid:
            existing_note_ids.add(nid)
        moved += 1

    conn.execute("UPDATE story_fusions SET framework_id = ?, framework_title = ? WHERE framework_id = ?", (target_fw_id, tgt["title"], source_fw_id))
    conn.execute("UPDATE story_frameworks SET usage_count = usage_count + ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (int(src["usage_count"] or 0), target_fw_id))
    conn.execute("DELETE FROM story_frameworks WHERE id = ?", (source_fw_id,))
    conn.commit()
    return {"merged_from": source_fw_id, "target_framework_id": target_fw_id, "moved_variants": moved}

