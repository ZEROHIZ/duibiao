"""
web/backend/services/content_producer.py
核心职责：二阶段「拿来即拍多轮成稿工厂」与「爆款延伸扩展器」。
1. produce_topic_script(): 提取选定对标口吻博主的完整无截断 `SKILL.md`（完整保留第 3.1/3.2 开头模板、3.3 正文骨架、3.4-3.5 语言节奏及禁区）
   + 完整代表性真人口播文章 + 完整参考素材文章 + 1 行防克隆身份覆盖 (persona_override) + 角度微调 (angle_hint) 为最高语感与结构锚点，
   在单次 CLI Agent 会话内驱动 `skills/content-producer/` 完成多轮闭环（拆源禁用原片比喻清单 → 完整成稿 → 去AI味与原例抄袭质检 → 交付包），
   将每次产出写入 `topic_scripts` 表（支持同选题多账号/多角度各自成稿与独立修订）并同步更新选题摘要。
2. extend_viral_topic(): 针对已爆款或高表现选题，调用 `skills/account-architect/` 模式 C (`viral_extension`) 延展 2~5 条后续追击/换角度选题（记录 `parent_topic_id`）。
3. 全流程写入 SQLite `task_runs` 运行记录（引擎、模型、输入输出摘要、耗时、原始日志路径），支撑任务日志中心统一审计。
"""

from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

try:
    from web.backend.services.account_archetypes import (
        aggregate_blogger_comments,
        get_archetype,
    )
    from web.backend.services.blogger_artifacts import get_blogger_skill_md
    from web.backend.services.prompt_store import get_prompt, resolve_prompt_file
    from web.backend.services.task_logger import create_task_run, finish_task_run
except ImportError:
    from services.account_archetypes import (
        aggregate_blogger_comments,
        get_archetype,
    )
    from services.blogger_artifacts import get_blogger_skill_md
    from services.prompt_store import get_prompt, resolve_prompt_file
    from services.task_logger import create_task_run, finish_task_run

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
CONFIG_PATH = os.path.join(ROOT_DIR, "data", "config.json")
TMP_DIR = os.path.join(ROOT_DIR, "data", "tmp")
PRODUCER_SKILL_MD = os.path.join(ROOT_DIR, "skills", "content-producer", "SKILL.md")
RED_TEAM_CHECKLIST_MD = os.path.join(ROOT_DIR, "skills", "content-producer", "references", "red_team_checklist.md")
ARCHITECT_SKILL_MD = os.path.join(ROOT_DIR, "skills", "account-architect", "SKILL.md")
ANTI_CLICHE_RUBRIC_MD = os.path.join(ROOT_DIR, "skills", "account-architect", "references", "anti_cliche_rubric.md")


def _normalize_production_notes(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}

    def _to_str_list(val: Any) -> List[str]:
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        return []

    return {
        "alt_titles": _to_str_list(raw.get("alt_titles")),
        "cover_copy": str(raw.get("cover_copy") or "").strip(),
        "pre_shoot_checklist": _to_str_list(raw.get("pre_shoot_checklist")),
        "delivery_and_editing": _to_str_list(raw.get("delivery_and_editing")),
        "fill_in_slots": _to_str_list(raw.get("fill_in_slots")),
        "compliance_redlines": _to_str_list(raw.get("compliance_redlines")),
        "revision_log": _to_str_list(raw.get("revision_log")),
        "last_revision_feedback": str(raw.get("last_revision_feedback") or "").strip(),
        "ad_product_hint": str(raw.get("ad_product_hint") or "").strip(),
    }


def _read_full_text(path: str) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return ""


def _resolve_voice_anchor(
    conn: sqlite3.Connection,
    voice_blogger_id: Optional[int],
    inspect_note_fn: Any,
) -> Dict[str, Any]:
    """根据所选已蒸馏对标博主 ID 提取完整无截断 SKILL.md 与 Top 2 完整口播代表文章作为口吻与结构锚点。"""
    bid = int(voice_blogger_id or 0)
    if bid <= 0:
        return {"blogger_id": 0, "blogger_name": "", "skill_md": "", "skill_file_path": "", "transcripts": []}

    b_row = conn.execute("SELECT id, name, platform, category, avg_likes FROM bloggers WHERE id = ?;", (bid,)).fetchone()
    if not b_row:
        raise HTTPException(status_code=404, detail="所选口吻对标博主不存在，请刷新后重试")
    blogger = dict(b_row)
    b_name = str(blogger.get("name") or "")

    sk_info = get_blogger_skill_md(conn, bid, b_name, mode="A")
    skill_file_path = str(sk_info.get("file_path") or "").strip()
    # 完整无截断发送对标创作者 SKILL.md
    skill_md = (sk_info.get("content") or "").strip() or _read_full_text(skill_file_path)

    note_rows = conn.execute(
        """
        SELECT id, blogger_id, title, desc, type, likes, collects, comments, shares, comments_json
        FROM blogger_notes
        WHERE blogger_id = ?
        ORDER BY likes DESC, id ASC;
        """,
        (bid,),
    ).fetchall()

    transcripts: List[str] = []
    avg_likes = float(blogger.get("avg_likes") or 0)
    for nr in note_rows:
        inspected = inspect_note_fn(dict(nr), b_name, avg_likes)
        if inspected.get("has_transcript") and inspected.get("transcript_text"):
            title = (inspected.get("title") or "").strip() or "无标题"
            full_text = str(inspected["transcript_text"]).strip()
            transcripts.append(f"《{title}》({inspected.get('likes', 0)}赞)：\n{full_text}")
            if len(transcripts) >= 2:
                break

    return {
        "blogger_id": bid,
        "blogger_name": b_name,
        "skill_md": skill_md,
        "skill_file_path": skill_file_path,
        "transcripts": transcripts,
    }


def _backfill_legacy_script_if_needed(conn: sqlite3.Connection, topic: Dict[str, Any]) -> None:
    """若历史选题已有主表成稿但尚未落库到 topic_scripts，则先回填为第 1 个版本避免覆盖丢失。"""
    legacy_content = (topic.get("script_content") or "").strip()
    if not legacy_content:
        return
    cnt_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM topic_scripts WHERE topic_id = ?;",
        (int(topic["id"]),),
    ).fetchone()
    if int(cnt_row["cnt"] or 0) > 0:
        return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    legacy_vid = int(topic.get("voice_preset_id") or 0)
    legacy_vname = (topic.get("voice_preset_name") or "").strip()
    if legacy_vid > 0:
        exists_b = conn.execute("SELECT id FROM bloggers WHERE id = ?;", (legacy_vid,)).fetchone()
        if not exists_b:
            legacy_vid = 0

    conn.execute(
        """
        INSERT INTO topic_scripts
            (topic_id, claimer_name, angle_hint, voice_blogger_id, voice_blogger_name,
             persona_override, script_content, production_notes_json, revision, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            int(topic["id"]),
            "历史成稿",
            "",
            legacy_vid,
            legacy_vname,
            "",
            legacy_content,
            str(topic.get("production_notes_json") or "{}"),
            max(1, int(topic.get("script_revision") or 1)),
            str(topic.get("created_at") or now_str),
            now_str,
        ),
    )


_BRIEF_FIELDS: List[tuple[str, str]] = [
    ("target_audience", "给谁看"),
    ("pain_point", "核心痛点"),
    ("solution_value", "解决什么"),
    ("why_this_topic", "为什么做"),
    ("interaction_trigger", "互动抓手"),
    ("fresh_angle", "差异切口"),
]


def _extract_editorial_brief(
    raw_brief: Any,
    fallback_why: str = "",
    raw_item: Optional[dict] = None,
) -> Dict[str, str]:
    """解析并规范化 6 维选题立项卡，支持顶层字段与旧版 why_it_works 回退。"""
    if isinstance(raw_brief, str) and raw_brief.strip():
        try:
            raw_brief = json.loads(raw_brief)
        except Exception:
            raw_brief = {}
    brief_dict = raw_brief if isinstance(raw_brief, dict) else {}
    item_dict = raw_item if isinstance(raw_item, dict) else {}

    result: Dict[str, str] = {}
    for key, _ in _BRIEF_FIELDS:
        val = brief_dict.get(key)
        if (val is None or not str(val).strip()) and key in item_dict:
            val = item_dict.get(key)
        result[key] = str(val or "").strip()

    clean_fallback = str(fallback_why or "").strip()
    if not result["why_this_topic"] and clean_fallback:
        result["why_this_topic"] = clean_fallback
    return result


def _retrieve_relevant_ammo_for_topic(
    conn: sqlite3.Connection,
    topic: Dict[str, Any],
    acc: Dict[str, Any],
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """根据选题方向与内容自动从 story_materials 检索最相关的弹药（细节/步骤/金句/案例），仅作写作参考不强制使用。"""
    def _bigrams(text: str) -> set:
        clean = re.sub(r"[\s\W_]+", "", str(text or "").lower())
        if len(clean) < 2:
            return set(clean)
        return {clean[i : i + 2] for i in range(len(clean) - 1)}

    def _ascii_tokens(text: str) -> set:
        return {w for w in re.findall(r"[a-z0-9]{3,}", str(text or "").lower())}

    brief_raw = topic.get("editorial_brief_json") or "{}"
    try:
        brief_obj = json.loads(brief_raw) if isinstance(brief_raw, str) else (brief_raw if isinstance(brief_raw, dict) else {})
    except Exception:
        brief_obj = {}

    query_parts = [
        str(topic.get("title") or ""),
        str(topic.get("hook") or ""),
        str(topic.get("why_it_works") or ""),
        str(acc.get("category") or ""),
        str(acc.get("name") or ""),
        " ".join(str(v or "") for v in brief_obj.values()),
    ]
    query_text = " ".join(query_parts).strip()
    if not query_text:
        return []

    q_bg = _bigrams(query_text[:500])
    q_tok = _ascii_tokens(query_text)
    if not q_bg and not q_tok:
        return []

    rows = conn.execute(
        """
        SELECT id, title, domain, asset_kind, tags_json, content, source_info
        FROM story_materials
        WHERE COALESCE(asset_kind, 'seed') IN ('detail', 'seed')
        ORDER BY updated_at DESC, id DESC
        LIMIT 120
        """
    ).fetchall()

    scored: List[tuple[float, Dict[str, Any]]] = []
    for r in rows:
        d = dict(r)
        cand_text = f"{d.get('title', '')} {d.get('tags_json', '')} {str(d.get('content') or '')[:320]}"
        c_bg = _bigrams(cand_text)
        c_tok = _ascii_tokens(cand_text)

        bg_sim = (len(q_bg & c_bg) / max(1, min(len(q_bg), len(c_bg)))) if (q_bg and c_bg) else 0.0
        shared_tok = len(q_tok & c_tok)
        score = bg_sim + shared_tok * 0.08
        if bg_sim >= 0.14 or shared_tok >= 2:
            scored.append((score, d))

    scored.sort(key=lambda x: -x[0])
    return [d for _, d in scored[:limit]]


def _format_editorial_brief_block(topic: Dict[str, Any]) -> str:
    """将选题 6 维立项卡格式化为多行 Markdown，用于喂给成稿与延伸 Prompt。"""
    raw_brief = topic.get("editorial_brief")
    if not isinstance(raw_brief, dict):
        raw_brief = topic.get("editorial_brief_json")
    fallback_why = str(topic.get("why_it_works") or "").strip()
    brief = _extract_editorial_brief(raw_brief, fallback_why=fallback_why)

    lines = [
        f"- **立项 · {label}**：{brief[key]}"
        for key, label in _BRIEF_FIELDS
        if brief.get(key)
    ]
    return "\n".join(lines) if lines else "- **立项说明**：（无）"


def produce_topic_script(
    topic_id: int,
    engine: str,
    revision_feedback: str,
    ad_product_hint: str,
    helpers: Dict[str, Any],
    script_id: Optional[int] = None,
    claimer_name: Optional[str] = None,
    angle_hint: Optional[str] = None,
    voice_blogger_id: Optional[int] = None,
    persona_override: Optional[str] = None,
) -> Dict[str, Any]:
    """针对单条选题生成全新版本或修订指定版本的完整可开拍成稿与制作注意事项。"""
    db_conn_fn = helpers["db_conn"]
    safe_json_loads_fn = helpers["safe_json_loads"]
    inspect_note_fn = helpers["inspect_note_materials"]
    read_limited_fn = helpers["read_text_limited"]
    format_profile_fn = helpers["format_account_profile_block"]
    extract_cmts_fn = helpers["extract_top_comments"]
    hydrate_topic_fn = helpers["hydrate_topic"]
    call_cli_fn = helpers["call_cli_skill_json"]
    call_llm_fn = helpers["call_llm_json"]

    clean_engine = (engine or "cli").strip().lower()
    if clean_engine not in {"cli", "api"}:
        clean_engine = "cli"
    clean_feedback = (revision_feedback or "").strip()
    clean_ad_hint = (ad_product_hint or "").strip()

    conn: sqlite3.Connection = db_conn_fn()
    try:
        t_row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not t_row:
            raise HTTPException(status_code=404, detail="选题不存在")
        topic = dict(t_row)

        acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (topic["account_id"],)).fetchone()
        if not acc_row:
            raise HTTPException(status_code=404, detail="所属选题库不存在")
        acc = dict(acc_row)

        existing_script: Optional[Dict[str, Any]] = None
        if script_id is not None and int(script_id) > 0:
            s_row = conn.execute(
                "SELECT * FROM topic_scripts WHERE id = ? AND topic_id = ?;",
                (int(script_id), topic_id),
            ).fetchone()
            if not s_row:
                raise HTTPException(status_code=404, detail="指定的成稿版本不存在")
            existing_script = dict(s_row)

        effective_claimer = (
            claimer_name.strip()
            if claimer_name is not None
            else str((existing_script or {}).get("claimer_name") or "").strip()
        )
        effective_angle = (
            angle_hint.strip()
            if angle_hint is not None
            else str((existing_script or {}).get("angle_hint") or "").strip()
        )
        effective_voice_id = (
            max(0, int(voice_blogger_id))
            if voice_blogger_id is not None
            else max(0, int((existing_script or {}).get("voice_blogger_id") or 0))
        )
        effective_persona = (
            persona_override.strip()
            if persona_override is not None
            else str((existing_script or {}).get("persona_override") or "").strip()
        )

        voice_anchor = _resolve_voice_anchor(conn, effective_voice_id, inspect_note_fn)
        archetype = get_archetype(acc.get("account_mode"))
        signal_words = archetype.get("comment_signals") or []
        ref_notes = safe_json_loads_fn(topic.get("ref_notes_json"), [])
        outline_list = safe_json_loads_fn(topic.get("outline_json"), [])
        prev_script = str((existing_script or {}).get("script_content") or "").strip()
        prev_revision = int((existing_script or {}).get("revision") or 0)

        note_blocks: List[str] = []
        seen_blogger_map: Dict[str, Optional[int]] = {}

        for idx, rn in enumerate(ref_notes or [], start=1):
            nid = str(rn.get("note_id") or "").strip() if isinstance(rn, dict) else str(rn).strip()
            role = str(rn.get("role") or "对标来源").strip() if isinstance(rn, dict) else "对标来源"
            bname_fallback = str(rn.get("blogger_name") or "未知博主") if isinstance(rn, dict) else "未知博主"

            n_row = conn.execute(
                """
                SELECT n.*, b.avg_likes AS blogger_avg_likes, b.name AS b_name, b.id AS b_id, COALESCE(b.platform, '') AS b_platform
                FROM blogger_notes n
                LEFT JOIN bloggers b ON b.id = n.blogger_id
                WHERE n.id = ?;
                """,
                (nid,),
            ).fetchone()

            if not n_row:
                src_type = str(rn.get("source_type") or "").strip().lower() if isinstance(rn, dict) else ""
                inline_body = str((rn.get("full_content") or rn.get("content") or "") if isinstance(rn, dict) else "").strip()
                if src_type == "x" and not inline_body and nid:
                    x_row = conn.execute("SELECT author, author_name, url, text, text_zh, ai_summary FROM x_tweets WHERE tweet_id = ?", (nid,)).fetchone()
                    if x_row:
                        inline_body = "\n\n".join(x for x in [x_row["ai_summary"], x_row["text_zh"], x_row["text"]] if x and str(x).strip())
                if inline_body:
                    ref_title = str(rn.get("title") or nid) if isinstance(rn, dict) else nid
                    ref_url = str(rn.get("url") or "") if isinstance(rn, dict) else ""
                    note_blocks.append(
                        f"### 参考样本 {idx}：《{ref_title}》（来自 {bname_fallback} · 角色：{role}）\n"
                        + (f"- 原链接：{ref_url}\n" if ref_url else "")
                        + f"- 完整参考正文（请提炼核心逻辑与真实数字/步骤，用口播语言重构，不得生搬原文结构）：\n{inline_body}"
                    )
                else:
                    note_blocks.append(f"### 参考样本 {idx}：《{nid}》（未匹配到本地完整笔记正文）")
                continue

            n_dict = dict(n_row)
            b_id = int(n_dict.get("b_id") or n_dict.get("blogger_id") or 0)
            raw_b_name = str(n_dict.get("b_name") or bname_fallback)
            inbox_author = str(n_dict.get("inbox_author_name") or "").strip()
            b_name = f"收件箱({inbox_author})" if (str(n_dict.get("b_platform") or "").lower() == "inbox" and inbox_author) else raw_b_name
            if raw_b_name and raw_b_name not in seen_blogger_map:
                seen_blogger_map[raw_b_name] = b_id or None

            inspected = inspect_note_fn(n_dict, b_name, float(n_dict.get("blogger_avg_likes") or 0))
            sum_text = str(inspected.get("summary_text") or n_dict.get("summary") or "").strip()
            tr_text = (
                inspected["transcript_text"].strip()
                if inspected["has_transcript"]
                else "（本作品暂无转录逐字稿，请务必遵循防幻觉原则：未证实的技术细节/台词不得凭空编造）"
            )
            cmt_agg = aggregate_blogger_comments([n_dict], extract_cmts_fn, signal_words=signal_words, resonance_limit=5, signal_limit=5)
            sig_lines = [f"- [需求/反馈 · {c['likes']}赞] {c['content']}" for c in cmt_agg["signals"]]
            res_lines = [f"- [高赞共鸣 · {c['likes']}赞] {c['content']}" for c in cmt_agg["resonance"]]
            cmt_md = "\n".join(sig_lines + res_lines) if (sig_lines or res_lines) else "- 暂无有效高赞评论"

            sum_line = f"- AI 结构化摘要：\n{sum_text}\n" if sum_text else ""
            note_blocks.append(
                f"### 参考样本 {idx}：《{inspected['title']}》（来自 {b_name} · 角色：{role}）\n"
                f"- 指标：点赞 {inspected['likes']}（{inspected['viral_ratio']}x）｜收藏 {inspected['collects']}（藏赞比 {inspected['collect_like_ratio']}）｜评论 {inspected['comments']}｜转发 {inspected['shares']}\n"
                f"{sum_line}"
                f"- 参考原作品完整正文（不作截断，供核对完整逻辑与事实边界；**严禁照搬原片里的具体比喻、品牌案例与生造词**）：\n{tr_text}\n"
                f"- 评论区高信号反馈：\n{cmt_md}"
            )

        gene_blocks: List[str] = []
        for bname, bid in seen_blogger_map.items():
            # 若选定口吻博主正是此博主，已在顶部第零章完整注入其 SKILL.md，此处跳过防止重复
            if bid and int(bid) == effective_voice_id:
                continue
            sk = get_blogger_skill_md(conn, bid, bname, mode="A")
            path_str = (sk.get("file_path") or "").replace("\\", "/")
            skill_txt = (sk.get("content") or "").strip() or _read_full_text(sk.get("file_path") or "")
            if skill_txt:
                gene_blocks.append(f"### {bname}\nSKILL路径: {path_str or 'SQLite 主库'}\n{skill_txt}")

        hotspot_block = "无外部热点关联。"
        if topic.get("ref_hotspot_id") or topic.get("ref_hotspot_title"):
            h_row = None
            if topic.get("ref_hotspot_id"):
                h_row = conn.execute(
                    "SELECT * FROM trending_topics WHERE unique_key = ? OR CAST(id AS TEXT) = ? LIMIT 1;",
                    (topic["ref_hotspot_id"], topic["ref_hotspot_id"]),
                ).fetchone()
            if h_row:
                h = dict(h_row)
                hotspot_block = (
                    f"- 关联热点：{h.get('title')}（{h.get('source')} · {h.get('date_str')}）\n"
                    f"- 情绪与嫁接建议：{h.get('emotion')} | {h.get('graft_angle') or h.get('hot_reason') or ''}"
                )
            else:
                hotspot_block = f"- 关联热点标题：{topic.get('ref_hotspot_title')}"

        matched_ammo = _retrieve_relevant_ammo_for_topic(conn, topic, acc, limit=4)
        if matched_ammo:
            ammo_lines = []
            for a_idx, am in enumerate(matched_ammo, 1):
                ammo_lines.append(
                    f"- **[弹药{a_idx}] {am.get('title', '')}**（{am.get('source_info') or '素材库'}）：\n  {str(am.get('content') or '')[:350]}"
                )
            ammo_block = "\n".join(ammo_lines)
        else:
            ammo_block = "（当前弹药库暂无高贴合补充数据，无需强行引用。）"
    finally:
        conn.close()

    os.makedirs(TMP_DIR, exist_ok=True)
    job_uid = uuid.uuid4().hex[:8]
    work_dir = os.path.join(TMP_DIR, f"prod_{topic_id}_{job_uid}")
    os.makedirs(work_dir, exist_ok=True)

    try:
        prev_script_hint = "无（本次为该领用版本的第 1 轮全新多轮成稿）"
        if prev_script:
            prev_path = os.path.join(work_dir, "previous_script.md")
            with open(prev_path, "w", encoding="utf-8") as pf:
                pf.write(prev_script)
            prev_script_hint = f"已存在第 {prev_revision} 轮成稿，文件位于：{prev_path.replace(chr(92), '/')}（请先阅读再按本轮修改意见迭代重写）"

        archetype_path = (archetype.get("file_path") or "").replace("\\", "/")
        ad_line = f"- **本轮指定商单/推品方向**：{clean_ad_hint}" if clean_ad_hint else "- **商单/变现位**：按选题库方向或预留可插拔 `[商单软植插槽]`"
        feedback_line = clean_feedback or "无额外指定，请直接按闭环精写生成可直接开拍的最高水准成稿。"
        claimer_line = effective_claimer or "通用默认版本"
        angle_line = effective_angle or "按原选题核心切入视角展开（无额外偏转要求）"

        acc_profile_md = format_profile_fn(acc)
        outline_md = "\n".join(f"- {ln}" for ln in outline_list) or "- 参见选题标题与钩子"
        abs_work_dir = work_dir.replace("\\", "/")

        if voice_anchor["blogger_id"] > 0:
            tr_section = (
                "\n\n".join(voice_anchor["transcripts"])
                if voice_anchor["transcripts"]
                else "（该对标博主暂无已转录逐字稿，请重点遵循上方 SKILL.md 节奏与语言风格。）"
            )
            override_instruction = (
                f"- **反克隆身份与收口覆盖 (`persona_override`)**：{effective_persona}\n"
                "  > **强制去克隆指令**：只学该对标博主的句长呼吸节奏、停顿习惯、反问切入方式与情绪颗粒度；"
                "**严禁原样照搬**对方的账号名、个人经历与原口头禅梗，所有自称、出镜背景与结尾收口 CTA 必须严格替换为上方 `persona_override`。"
                if effective_persona
                else "- **反克隆替换提醒**：学习该博主的句子长短配比与口语表达质感，但严禁直接抄袭对方专属名字或原封不动的口头禅梗。"
            )
            voice_block = (
                f"## 零、🎙️ 选定对标口吻与结构锚点：「{voice_anchor['blogger_name']}」（最高优先级）\n"
                f"> **结构与口吻双铁律**：\n"
                f"> 1. **开头模板与正文骨架第一优先**：只要下方提供了该博主的 `SKILL.md`（特别是第 **3.2 开头模板** 与 **3.3 正文骨架**），本稿的开头切入方式与叙事推进必须严格套用并仿写其 3.2/3.3 结构，**不得被下方通用 Archetype 模板的步骤清单覆盖掉！**\n"
                f"> 2. **一次写到提词器级完成态 + 禁用原片比喻**：只学 TA 的句长呼吸节奏、设问断点和口语力度；**严禁把参考素材里的具体比喻/生活场景（如快餐店不要酱等）照搬到本稿中，必须换成贴合目标受众的全新日常比喻**。\n"
                f"{override_instruction}\n"
                f"- **领用账号/版本标识**：{claimer_line}\n"
                f"- **本版本切入角度 (`angle_hint`)**：{angle_line}\n\n"
                f"### 1) 该博主完整创作指南 (`SKILL.md` — 必看第三章 3.1/3.2 开头模板、3.3 正文骨架与第四章创作禁区)\n{voice_anchor['skill_md'] or '（暂无 SKILL.md，主要看下方口播原声）'}\n\n"
                f"### 2) 该博主代表性真实口播逐字稿 (Few-Shot，学习真实停顿与句式节奏)\n{tr_section}\n"
            )
        else:
            persona_note = f"- **自称与收口覆盖 (`persona_override`)**：{effective_persona}\n" if effective_persona else ""
            voice_block = (
                "## 零、🎙️ 激活口吻模式：自然真人母稿（未绑定特定对标口吻博主）\n"
                f"- **领用账号/版本标识**：{claimer_line}\n"
                f"- **本版本切入角度 (`angle_hint`)**：{angle_line}\n"
                f"{persona_note}"
                "- 请避免任何 AI 塑料套话与播音腔书面连接词，采用干净、直接、一听就能张嘴念的真人口语写出终稿。\n"
            )

        brief_md = f"""# Content Producer · 拿来即拍多轮精写任务简报

- **当前多轮工作目录 (`work_dir`)**：`{abs_work_dir}`
- **激活选题库模式 (Archetype)**：`{archetype['id']}`（{archetype['label']}）
- **模式规范文件**：`{archetype_path or '内置默认'}`

{voice_block}

- **选题库约束与方向备注**：
{acc_profile_md}

## 一、选定选题与改编要求
- **选题标题**：{topic.get('title')}
- **策展策略**：{topic.get('strategy_type')}
- **既定前 3 秒钩子**：{topic.get('hook')}
- **既定结构大纲**：
{outline_md}
{_format_editorial_brief_block(topic)}
{ad_line}
- **既有上一版成稿**：{prev_script_hint}
- **作者本轮修改意见 (`revision_feedback`)**：{feedback_line}

## 二、关联热点的借势背景
{hotspot_block}

## 三、对标原作品完整正文与评论区反馈（防洗稿重构蓝本）
{chr(10).join(note_blocks) if note_blocks else '无关联样本，请严格基于选题库方向独立原创。'}

## 四、对标创作指南（SKILL.md）
{chr(10).join(gene_blocks) if gene_blocks else '暂无独立 SKILL.md，请直接依据样本逐字稿节奏撰写。'}

## 四-B、自动召回的弹药库参考（非强制使用）
> **使用原则**：以下为系统按当前选题自动匹配出来的已有实操步骤 / 硬数字 / 金句弹药，仅供增加论证说服力参考。**贴题就顺手融进去，不贴题请直接忽略，严禁生硬拼凑。**
{ammo_block}

## 五、激活模式写作与质检指令
{archetype.get('prompt_markdown') or ''}
"""

        def _read_api_model_name() -> str:
            try:
                if os.path.isfile(CONFIG_PATH):
                    with open(CONFIG_PATH, "r", encoding="utf-8") as cf:
                        return str(json.load(cf).get("openai_model_name") or "").strip()
            except Exception:
                pass
            return ""

        task_id = f"produce_t{topic_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        run_started_ts = time.time()
        init_engine = "cli" if clean_engine == "cli" else "openai_api"
        init_model = "" if clean_engine == "cli" else _read_api_model_name()
        create_task_run(
            task_id=task_id,
            category="ai_gen",
            task_type="produce_script",
            task_label="多轮精写成稿",
            target_name=f"{acc.get('name') or '选题库'} · {str(topic.get('title') or topic_id)[:32]}",
            engine=init_engine,
            model_name=init_model,
            status="running",
            input_data={
                "topic_id": topic_id,
                "account_id": topic["account_id"],
                "script_id": script_id,
                "claimer": effective_claimer,
                "voice_blogger": voice_anchor.get("blogger_name") or "",
                "angle_hint": effective_angle,
                "engine": clean_engine,
                "revision_feedback": clean_feedback,
            },
        )

        exec_meta = {"engine_used": "api", "cli_bin": None, "cli_model": None, "log_file": None, "log_path": ""}
        try:
            if clean_engine == "cli":
                active_producer_md = resolve_prompt_file("content_producer_skill", PRODUCER_SKILL_MD)
                active_redteam_md = resolve_prompt_file("content_producer_redteam", RED_TEAM_CHECKLIST_MD)
                ref_files = [active_redteam_md]
                if archetype.get("file_path"):
                    ref_files.append(archetype["file_path"])
                v_skill_path = str(voice_anchor.get("skill_file_path") or "").strip()
                if v_skill_path and os.path.isfile(v_skill_path) and v_skill_path not in ref_files:
                    ref_files.append(v_skill_path)
                parsed, exec_meta = call_cli_fn(
                    brief_md,
                    task_tag=f"produce_t{topic_id}",
                    timeout_sec=360,
                    skill_md_path=active_producer_md,
                    reference_paths=ref_files,
                    work_dir=work_dir,
                    task_id=task_id,
                )
            else:
                producer_rules = get_prompt("content_producer_skill", "")
                redteam_rules = get_prompt("content_producer_redteam", "")
                system_prompt = (
                    "你是顶级自媒体内容总编与导演。请严格按以下《Content Producer》多轮精写规范与红队质检清单输出严格合法 JSON，"
                    "必须包含 alt_titles(3个)、cover_copy、script_markdown、"
                    "production_notes(含 pre_shoot_checklist / delivery_and_editing / fill_in_slots / compliance_redlines)、revision_log。\n"
                    f"【成稿规范】\n{producer_rules}\n\n【红队质检清单】\n{redteam_rules}\n"
                    "严禁写大纲提要敷衍，script_markdown 必须是拿到即可开拍/照念的逐字稿或分拍剧本。"
                )
                parsed = call_llm_fn(system_prompt, brief_md)

            script_markdown = str(parsed.get("script_markdown") or parsed.get("script_content") or "").strip()
            if not script_markdown:
                raise HTTPException(status_code=502, detail="AI 未能生成有效的完整成稿正文 (`script_markdown`)，请重试。")
        except HTTPException as he:
            finish_task_run(
                task_id,
                status="failed",
                summary=str(he.detail)[:180],
                error_msg=str(he.detail),
                started_ts=run_started_ts,
            )
            raise
        except Exception as e:
            finish_task_run(
                task_id,
                status="failed",
                summary=f"成稿生成异常: {str(e)[:150]}",
                error_msg=str(e),
                started_ts=run_started_ts,
            )
            raise

        raw_notes = parsed.get("production_notes") if isinstance(parsed.get("production_notes"), dict) else {}
        merged_notes_input = dict(raw_notes)
        merged_notes_input["alt_titles"] = parsed.get("alt_titles") or raw_notes.get("alt_titles") or []
        merged_notes_input["cover_copy"] = parsed.get("cover_copy") or raw_notes.get("cover_copy") or ""
        merged_notes_input["revision_log"] = parsed.get("revision_log") or raw_notes.get("revision_log") or []
        merged_notes_input["last_revision_feedback"] = clean_feedback
        merged_notes_input["ad_product_hint"] = clean_ad_hint
        normalized_notes = _normalize_production_notes(merged_notes_input)
        notes_json_str = json.dumps(normalized_notes, ensure_ascii=False)

        new_revision = prev_revision + 1
        used_vid = int(voice_anchor["blogger_id"])
        used_vname = str(voice_anchor["blogger_name"])
        final_claimer = effective_claimer or (used_vname if used_vname else f"版本{new_revision}")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn2: sqlite3.Connection = db_conn_fn()
        try:
            cur2 = conn2.cursor()
            if existing_script:
                active_script_id = int(existing_script["id"])
                cur2.execute(
                    """
                    UPDATE topic_scripts
                    SET claimer_name = ?,
                        angle_hint = ?,
                        voice_blogger_id = ?,
                        voice_blogger_name = ?,
                        persona_override = ?,
                        ad_product_hint = ?,
                        script_content = ?,
                        production_notes_json = ?,
                        revision = ?,
                        updated_at = ?
                    WHERE id = ? AND topic_id = ?;
                    """,
                    (
                        final_claimer,
                        effective_angle,
                        used_vid,
                        used_vname,
                        effective_persona,
                        clean_ad_hint,
                        script_markdown,
                        notes_json_str,
                        new_revision,
                        now_str,
                        active_script_id,
                        topic_id,
                    ),
                )
            else:
                _backfill_legacy_script_if_needed(conn2, topic)
                cur2.execute(
                    """
                    INSERT INTO topic_scripts
                        (topic_id, claimer_name, angle_hint, voice_blogger_id, voice_blogger_name,
                         persona_override, ad_product_hint, script_content, production_notes_json, revision, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        topic_id,
                        final_claimer,
                        effective_angle,
                        used_vid,
                        used_vname,
                        effective_persona,
                        clean_ad_hint,
                        script_markdown,
                        notes_json_str,
                        new_revision,
                        now_str,
                        now_str,
                    ),
                )
                active_script_id = int(cur2.lastrowid)

            # 同步最近一次活跃成稿到主表（兼容 /topics/feed 与老字段）
            cur2.execute(
                """
                UPDATE my_account_topics
                SET script_content = ?,
                    production_notes_json = ?,
                    script_status = 'ready',
                    script_revision = ?,
                    voice_preset_id = ?,
                    voice_preset_name = ?
                WHERE id = ?;
                """,
                (
                    script_markdown,
                    notes_json_str,
                    new_revision,
                    used_vid,
                    used_vname,
                    topic_id,
                ),
            )
            cur2.execute("UPDATE my_accounts SET updated_at = ? WHERE id = ?;", (now_str, topic["account_id"]))
            conn2.commit()

            updated_row = conn2.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
            hydrated = hydrate_topic_fn(updated_row, conn2)
            active_script_obj = next(
                (s for s in (hydrated.get("scripts") or []) if int(s["id"]) == active_script_id),
                (hydrated.get("scripts") or [None])[0],
            )
        finally:
            conn2.close()

        final_eng = (exec_meta.get("cli_bin") or "agy") if clean_engine == "cli" else "openai_api"
        final_mod = str(exec_meta.get("cli_model") or init_model or "").strip()
        finish_task_run(
            task_id,
            status="success",
            summary=f"生成第 {new_revision} 版成稿（{final_claimer} · {len(script_markdown)} 字）",
            output_data={
                "nav_tab": "my-accounts",
                "account_id": topic["account_id"],
                "topic_id": topic_id,
                "script_id": active_script_id,
                "revision": new_revision,
                "voice_blogger": used_vname,
                "char_count": len(script_markdown),
            },
            engine=final_eng,
            model_name=final_mod,
            log_path=str(exec_meta.get("log_path") or "") or None,
            started_ts=run_started_ts,
        )

        return {
            "status": "success",
            "task_id": task_id,
            "topic": hydrated,
            "script": active_script_obj,
            "script_id": active_script_id,
            "script_content": script_markdown,
            "production_notes": normalized_notes,
            "script_revision": new_revision,
            "voice_blogger_id": used_vid,
            "voice_blogger_name": used_vname,
            **exec_meta,
        }
    finally:
        try:
            shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass


def extend_viral_topic(
    topic_id: int,
    count: int,
    extension_hint: str,
    engine: str,
    helpers: Dict[str, Any],
) -> Dict[str, Any]:
    """针对已爆款或高潜力选题，衍生 2~5 条后续追击/换角度扩展选题（绑定 parent_topic_id）。"""
    db_conn_fn = helpers["db_conn"]
    safe_json_loads_fn = helpers["safe_json_loads"]
    format_profile_fn = helpers["format_account_profile_block"]
    hydrate_topic_fn = helpers["hydrate_topic"]
    call_cli_fn = helpers["call_cli_skill_json"]
    call_llm_fn = helpers["call_llm_json"]

    clean_count = max(1, min(5, int(count or 3)))
    clean_hint = (extension_hint or "").strip()
    clean_engine = (engine or "cli").strip().lower()
    if clean_engine not in {"cli", "api"}:
        clean_engine = "cli"

    conn: sqlite3.Connection = db_conn_fn()
    try:
        t_row = conn.execute("SELECT * FROM my_account_topics WHERE id = ?;", (topic_id,)).fetchone()
        if not t_row:
            raise HTTPException(status_code=404, detail="原爆款选题不存在")
        topic = dict(t_row)

        acc_row = conn.execute("SELECT * FROM my_accounts WHERE id = ?;", (topic["account_id"],)).fetchone()
        if not acc_row:
            raise HTTPException(status_code=404, detail="所属选题库不存在")
        acc = dict(acc_row)

        child_rows = conn.execute(
            "SELECT title FROM my_account_topics WHERE parent_topic_id = ? ORDER BY id DESC;",
            (topic_id,),
        ).fetchall()
        existing_children = [str(r["title"]).strip() for r in child_rows if str(r["title"]).strip()]

        latest_script_row = conn.execute(
            "SELECT script_content FROM topic_scripts WHERE topic_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1;",
            (topic_id,),
        ).fetchone()
        script_excerpt = (
            str(latest_script_row["script_content"]).strip()
            if latest_script_row and latest_script_row["script_content"]
            else (topic.get("script_content") or "").strip()
        )
    finally:
        conn.close()

    archetype = get_archetype(acc.get("account_mode"))
    acc_profile_md = format_profile_fn(acc)
    outline_list = safe_json_loads_fn(topic.get("outline_json"), [])
    outline_md = "\n".join(f"- {ln}" for ln in outline_list) or "- 参见原选题标题与钩子"
    existing_children_md = "\n".join(f"- 《{t}》" for t in existing_children) or "暂无已延伸子选题"

    user_prompt = f"""# 模式 C：viral_extension（已爆款选题追击与跨角度裂变）

【激活选题库模式 (Archetype)】：`{archetype['id']}`（{archetype['label']}）
{archetype.get('prompt_markdown') or ''}

【所属选题库定位与约束】：
{acc_profile_md}

【已被市场验证的母爆款选题 (#{topic_id})】：
- **原标题**：《{topic.get('title')}》
- **前 3 秒钩子**：{topic.get('hook')}
- **原结构大纲**：
{outline_md}
{_format_editorial_brief_block(topic)}
- **效果反馈记录**：状态={topic.get('performance_status') or 'normal'}｜备注={topic.get('performance_notes') or '无'}
- **已有成稿节选**：
{script_excerpt or '（暂未生成成稿正文）'}

【本次作者指定的延伸方向 (`extension_hint`)】：
{clean_hint or '请综合从评论争议反击、案例升级拆解、反面避坑对比、上下游连续剧四类视角中选择最适合母爆款的方向进行延伸。'}

【以下子选题已存在，请务必避开重复切角】：
{existing_children_md}

【输出要求】
请恰好产出 {clean_count} 条衍生子选题，每条都要能在不脱离母爆款核心话题的前提下，换切入角度、换主角人群或深挖续集，且直接可交给成稿工厂写稿。
返回严格合法的 JSON 格式（不要输出多余解释）：
{{
  "topics": [
    {{
      "title": "衍生爆款新标题（明确区分于原标题与已有子选题）",
      "strategy_type": "爆款延伸",
      "editorial_brief": {{
        "target_audience": "本次延伸切换或聚焦的具体人群画像（15~25字）",
        "pain_point": "本衍生篇瞄准的核心痛点或争议点（20~35字）",
        "solution_value": "本篇帮观众解决什么新问题或给出什么新结论（20~35字）",
        "why_this_topic": "与母爆款的承接依据（例如回应高赞评论区哪句追问或热议焦点）",
        "interaction_trigger": "凭什么让老粉/新粉收藏、转发或继续站队评论",
        "fresh_angle": "对比母选题换了什么新视角/新场景/反方立场（15~35字）"
      }},
      "hook": "前3秒全新开场冲突或延续钩子",
      "outline": [
        "1. 承接或颠覆母选题核心矛盾...",
        "2. 展开新的案例/算账/场景反转...",
        "3. 收尾引导回顾上篇或评论区接龙..."
      ],
      "why_it_works": "说明这条衍生与母爆款的承接关系及差异化看点",
      "ai_missing_materials": [
        "需要自备的新增实测截图/对白素材"
      ]
    }}
  ]
}}
"""

    ext_task_id = f"extend_t{topic_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    ext_started_ts = time.time()
    ext_api_model = ""
    if clean_engine != "cli":
        try:
            if os.path.isfile(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as cf:
                    ext_api_model = str(json.load(cf).get("openai_model_name") or "").strip()
        except Exception:
            pass
    create_task_run(
        task_id=ext_task_id,
        category="ai_gen",
        task_type="extend_topic",
        task_label="爆款延伸裂变",
        target_name=f"{acc.get('name') or '选题库'} · {str(topic.get('title') or topic_id)[:32]}",
        engine="cli" if clean_engine == "cli" else "openai_api",
        model_name=ext_api_model,
        status="running",
        input_data={
            "topic_id": topic_id,
            "account_id": int(topic["account_id"]),
            "count": clean_count,
            "extension_hint": clean_hint,
            "engine": clean_engine,
        },
    )

    exec_meta = {"engine_used": "api", "cli_bin": None, "cli_model": None, "log_file": None, "log_path": ""}
    try:
        if clean_engine == "cli":
            active_arch_md = resolve_prompt_file("account_architect_skill", ARCHITECT_SKILL_MD)
            ref_files = [ANTI_CLICHE_RUBRIC_MD]
            if archetype.get("file_path"):
                ref_files.append(archetype["file_path"])
            parsed, exec_meta = call_cli_fn(
                user_prompt,
                task_tag=f"extend_t{topic_id}",
                timeout_sec=240,
                skill_md_path=active_arch_md,
                reference_paths=ref_files,
                task_id=ext_task_id,
            )
        else:
            system_prompt = (
                "你是精通爆款系列化裂变与跨角度重写的短视频总编。"
                "请严格围绕已验证爆款的母选题，从续集深挖、反方立场、换人群视角或真实算账对比的角度，"
                "生成严格合法的 JSON 格式衍生选题列表。"
            )
            parsed = call_llm_fn(system_prompt, user_prompt)

        raw_topics = parsed.get("topics")
        if not isinstance(raw_topics, list) or not raw_topics:
            raise HTTPException(status_code=502, detail="AI 未能生成有效的爆款延伸选题，请重试。")
    except HTTPException as he:
        finish_task_run(
            ext_task_id,
            status="failed",
            summary=str(he.detail)[:180],
            error_msg=str(he.detail),
            started_ts=ext_started_ts,
        )
        raise
    except Exception as e:
        finish_task_run(
            ext_task_id,
            status="failed",
            summary=f"爆款延伸异常: {str(e)[:150]}",
            error_msg=str(e),
            started_ts=ext_started_ts,
        )
        raise

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    parent_refs = topic.get("ref_notes_json") or "[]"

    conn2: sqlite3.Connection = db_conn_fn()
    inserted_ids: List[int] = []
    try:
        cur2 = conn2.cursor()
        for item in raw_topics[:clean_count]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            hook = str(item.get("hook") or "").strip()
            raw_outline = item.get("outline") or []
            if isinstance(raw_outline, str):
                outline_list = [ln.strip() for ln in raw_outline.splitlines() if ln.strip()]
            elif isinstance(raw_outline, list):
                outline_list = [str(x).strip() for x in raw_outline if str(x).strip()]
            else:
                outline_list = []

            why_it_works = str(item.get("why_it_works") or "").strip()
            editorial_brief = _extract_editorial_brief(
                item.get("editorial_brief"),
                fallback_why=why_it_works,
                raw_item=item,
            )
            if not why_it_works:
                why_it_works = "；".join(
                    p for p in (editorial_brief.get("why_this_topic", ""), editorial_brief.get("interaction_trigger", "")) if p
                )
            ai_missing = item.get("ai_missing_materials") or []
            if isinstance(ai_missing, str):
                ai_missing = [ai_missing]
            ai_missing = [str(x).strip() for x in ai_missing if str(x).strip()]
            checks_snapshot = {"ai_missing_materials": ai_missing}

            cur2.execute(
                """
                INSERT INTO my_account_topics
                    (account_id, parent_topic_id, title, strategy_type, hook, outline_json, why_it_works,
                     editorial_brief_json, ref_notes_json, ref_hotspot_id, ref_hotspot_title, material_checks_json, status, created_at)
                VALUES (?, ?, ?, '爆款延伸', ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?);
                """,
                (
                    int(topic["account_id"]),
                    topic_id,
                    title,
                    hook,
                    json.dumps(outline_list, ensure_ascii=False),
                    why_it_works,
                    json.dumps(editorial_brief, ensure_ascii=False),
                    parent_refs,
                    str(topic.get("ref_hotspot_id") or ""),
                    str(topic.get("ref_hotspot_title") or ""),
                    json.dumps(checks_snapshot, ensure_ascii=False),
                    now_str,
                ),
            )
            inserted_ids.append(int(cur2.lastrowid))

        if not inserted_ids:
            finish_task_run(
                ext_task_id,
                status="failed",
                summary="AI 返回的延伸选题标题全部为空",
                error_msg="AI 返回的延伸选题标题全部为空，请重试。",
                started_ts=ext_started_ts,
            )
            raise HTTPException(status_code=502, detail="AI 返回的延伸选题标题全部为空，请重试。")

        conn2.execute(
            "UPDATE my_accounts SET updated_at = ? WHERE id = ?;",
            (now_str, int(topic["account_id"])),
        )
        conn2.commit()

        phs = ",".join("?" for _ in inserted_ids)
        rows = conn2.execute(
            f"SELECT * FROM my_account_topics WHERE id IN ({phs}) ORDER BY id DESC;",
            inserted_ids,
        ).fetchall()
        created_topics = [hydrate_topic_fn(r, conn2) for r in rows]
    finally:
        conn2.close()

    finish_task_run(
        ext_task_id,
        status="success",
        summary=f"已围绕母爆款衍生 {len(created_topics)} 条新角度选题",
        output_data={
            "nav_tab": "my-accounts",
            "account_id": int(topic["account_id"]),
            "parent_topic_id": topic_id,
            "generated_count": len(created_topics),
            "titles": [t.get("title") for t in created_topics[:5]],
        },
        engine=(exec_meta.get("cli_bin") or "agy") if clean_engine == "cli" else "openai_api",
        model_name=str(exec_meta.get("cli_model") or ext_api_model or "").strip(),
        log_path=str(exec_meta.get("log_path") or "") or None,
        started_ts=ext_started_ts,
    )

    return {
        "status": "success",
        "task_id": ext_task_id,
        "parent_topic_id": topic_id,
        "generated_count": len(created_topics),
        "topics": created_topics,
        **exec_meta,
    }
