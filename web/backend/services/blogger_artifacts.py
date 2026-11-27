"""
web/backend/services/blogger_artifacts.py
核心职责：规范化管理对标博主的 AI 蒸馏产物（仅 SKILL.md + HTML 报告，全面停用 SOUL.md）。
核心原则：
1. SQLite (`blogger_distilled`) 为唯一主数据源，彻底消除靠“博主昵称拼目录”导致的改名断联问题；
2. 磁盘物理产物统一落盘在 `output/bloggers/{blogger_id}_{safe_name}/`（含 `SKILL.md` / `report.html` / `diagnosis_SKILL.md` / `diagnosis_report.html`）；
3. 无损向下兼容历史 `output/{博主}_创作指南.skill/`、`data/{博主}_创作指南.skill/` 与安全前缀匹配（如 `小A` -> `小A学财经`），自动同步回库与规范目录，不破坏原始素材目录。
"""

import os
import re
import sqlite3
import urllib.parse
from datetime import datetime
from typing import Any, Dict, List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
OUTPUT_DIR = os.path.join(ROOT_DIR, "output")
CANONICAL_BLOGGERS_DIR = os.path.join(OUTPUT_DIR, "bloggers")
LEGACY_DATA_DIR = os.path.join(ROOT_DIR, "data")


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "").strip())
    return cleaned.strip("_") or "unnamed"


def canonical_blogger_dir(blogger_id: int, blogger_name: str) -> str:
    return os.path.join(CANONICAL_BLOGGERS_DIR, f"{int(blogger_id)}_{sanitize_name(blogger_name)}")


def _encode_output_url(abs_path: str) -> Optional[str]:
    if not abs_path or not os.path.isfile(abs_path):
        return None
    try:
        rel = os.path.relpath(abs_path, OUTPUT_DIR).replace("\\", "/")
        if rel.startswith(".."):
            return None
        parts = [urllib.parse.quote(p) for p in rel.split("/") if p]
        return "/output/" + "/".join(parts)
    except Exception:
        return None


def resolve_blogger_row(conn: sqlite3.Connection, raw_name: str) -> Optional[Dict[str, Any]]:
    """按精确名或无歧义前缀匹配解析 bloggers 表记录（例如 `小A` -> `小A学财经`）"""
    clean = (raw_name or "").strip()
    if not clean:
        return None
    row = conn.execute("SELECT id, name FROM bloggers WHERE name = ? LIMIT 1;", (clean,)).fetchone()
    if row:
        return dict(row)

    prefix_rows = conn.execute(
        "SELECT id, name FROM bloggers WHERE name LIKE ?;",
        (f"{clean}%",),
    ).fetchall()
    if len(prefix_rows) == 1:
        return dict(prefix_rows[0])

    all_rows = conn.execute("SELECT id, name FROM bloggers;").fetchall()
    matches = [
        dict(r)
        for r in all_rows
        if len(clean) >= 2 and (r["name"].startswith(clean) or clean.startswith(r["name"]))
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _legacy_skill_candidates(blogger_name: str, mode: str = "A") -> List[str]:
    """生成旧版散落在 output/ 或 data/ 的 SKILL.md 候选路径（含短前缀兼容）"""
    clean = (blogger_name or "").strip()
    if not clean:
        return []
    suffix = "创作基因.skill" if mode.upper() == "B" else "创作指南.skill"
    candidates = [
        os.path.join(OUTPUT_DIR, f"{clean}_{suffix}", "SKILL.md"),
        os.path.join(LEGACY_DATA_DIR, f"{clean}_{suffix}", "SKILL.md"),
    ]
    for base_dir in (OUTPUT_DIR, LEGACY_DATA_DIR):
        if not os.path.isdir(base_dir):
            continue
        try:
            for entry in os.listdir(base_dir):
                if not entry.endswith(f"_{suffix}"):
                    continue
                prefix = entry[: -len(f"_{suffix}")]
                if prefix and (clean.startswith(prefix) or prefix.startswith(clean)):
                    p = os.path.join(base_dir, entry, "SKILL.md")
                    if p not in candidates:
                        candidates.append(p)
        except Exception:
            pass
    return [p for p in candidates if os.path.isfile(p)]


def _legacy_report_candidates(blogger_name: str, mode: str = "A") -> List[str]:
    clean = (blogger_name or "").strip()
    if not clean:
        return []
    suffix = "_诊断报告.html" if mode.upper() == "B" else "_蒸馏报告.html"
    candidates = [
        os.path.join(OUTPUT_DIR, f"{clean}{suffix}"),
        os.path.join(LEGACY_DATA_DIR, f"{clean}{suffix}"),
    ]
    for base_dir in (OUTPUT_DIR, LEGACY_DATA_DIR):
        if not os.path.isdir(base_dir):
            continue
        try:
            for entry in os.listdir(base_dir):
                if not entry.endswith(suffix):
                    continue
                prefix = entry[: -len(suffix)]
                if prefix and (clean.startswith(prefix) or prefix.startswith(clean)):
                    p = os.path.join(base_dir, entry)
                    if p not in candidates:
                        candidates.append(p)
        except Exception:
            pass
    return [p for p in candidates if os.path.isfile(p)]


def _ensure_distilled_row(conn: sqlite3.Connection, blogger_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO blogger_distilled (blogger_id) VALUES (?);",
        (int(blogger_id),),
    )


def save_blogger_distill_artifacts(
    conn: sqlite3.Connection,
    blogger_name: str,
    mode: str = "A",
    report_html: Optional[str] = None,
    skill_md: Optional[str] = None,
) -> Dict[str, Any]:
    """将蒸馏产物统一持久化进 SQLite (`blogger_distilled`) 并落盘至规范路径 `output/bloggers/{id}_{safe_name}/`"""
    clean_mode = "B" if (mode or "A").upper() == "B" else "A"
    resolved = resolve_blogger_row(conn, blogger_name)
    bid = int(resolved["id"]) if resolved else 0
    canonical_name = resolved["name"] if resolved else blogger_name.strip()

    skill_col = "diagnosis_skill_md" if clean_mode == "B" else "skill_md"
    report_col = "diagnosis_report_html" if clean_mode == "B" else "report_html"
    skill_fname = "diagnosis_SKILL.md" if clean_mode == "B" else "SKILL.md"
    report_fname = "diagnosis_report.html" if clean_mode == "B" else "report.html"

    saved_dir = ""
    skill_path = ""
    report_path = ""

    if bid > 0:
        saved_dir = canonical_blogger_dir(bid, canonical_name)
        os.makedirs(saved_dir, exist_ok=True)
        _ensure_distilled_row(conn, bid)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updates = ["distilled_at = ?"]
        params: List[Any] = [now_str]
        if skill_md is not None:
            updates.append(f"{skill_col} = ?")
            params.append(skill_md)
            skill_path = os.path.join(saved_dir, skill_fname)
            with open(skill_path, "w", encoding="utf-8") as sf:
                sf.write(skill_md)
        if report_html is not None:
            updates.append(f"{report_col} = ?")
            params.append(report_html)
            report_path = os.path.join(saved_dir, report_fname)
            with open(report_path, "w", encoding="utf-8") as rf:
                rf.write(report_html)
        params.append(bid)
        conn.execute(f"UPDATE blogger_distilled SET {', '.join(updates)} WHERE blogger_id = ?;", params)
        conn.commit()
    else:
        # 博主尚未在 bloggers 表建档时写入命名规范子目录兜底
        saved_dir = os.path.join(CANONICAL_BLOGGERS_DIR, f"unlinked_{sanitize_name(canonical_name)}")
        os.makedirs(saved_dir, exist_ok=True)
        if skill_md is not None:
            skill_path = os.path.join(saved_dir, skill_fname)
            with open(skill_path, "w", encoding="utf-8") as sf:
                sf.write(skill_md)
        if report_html is not None:
            report_path = os.path.join(saved_dir, report_fname)
            with open(report_path, "w", encoding="utf-8") as rf:
                rf.write(report_html)

    return {
        "blogger_id": bid,
        "blogger_name": canonical_name,
        "canonical_dir": saved_dir,
        "skill_path": skill_path,
        "report_path": report_path,
    }


def get_blogger_skill_md(
    conn: sqlite3.Connection,
    blogger_id: Optional[int],
    blogger_name: str,
    mode: str = "A",
) -> Dict[str, Any]:
    """读取博主 SKILL.md（DB 主库优先 → 规范目录 → 历史散落目录兜底并自动回填 DB）"""
    clean_mode = "B" if (mode or "A").upper() == "B" else "A"
    skill_col = "diagnosis_skill_md" if clean_mode == "B" else "skill_md"
    skill_fname = "diagnosis_SKILL.md" if clean_mode == "B" else "SKILL.md"

    bid = int(blogger_id or 0)
    resolved_name = (blogger_name or "").strip()
    if bid <= 0 and resolved_name:
        r = resolve_blogger_row(conn, resolved_name)
        if r:
            bid = int(r["id"])
            resolved_name = r["name"]

    canon_path = os.path.join(canonical_blogger_dir(bid, resolved_name), skill_fname) if bid > 0 else ""

    if bid > 0:
        row = conn.execute(
            f"SELECT {skill_col} FROM blogger_distilled WHERE blogger_id = ?;",
            (bid,),
        ).fetchone()
        db_text = (row[0] or "").strip() if row and row[0] else ""
        if db_text:
            if canon_path and not os.path.isfile(canon_path):
                try:
                    os.makedirs(os.path.dirname(canon_path), exist_ok=True)
                    with open(canon_path, "w", encoding="utf-8") as cf:
                        cf.write(db_text)
                except Exception:
                    pass
            return {
                "has_skill_md": True,
                "content": db_text,
                "file_path": canon_path if os.path.isfile(canon_path) else "",
            }

    # 检查规范路径或历史路径
    disk_candidates: List[str] = []
    if canon_path and os.path.isfile(canon_path):
        disk_candidates.append(canon_path)
    disk_candidates.extend(_legacy_skill_candidates(resolved_name, mode=clean_mode))

    for fp in disk_candidates:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                if bid > 0:
                    save_blogger_distill_artifacts(conn, resolved_name, mode=clean_mode, skill_md=text)
                return {
                    "has_skill_md": True,
                    "content": text,
                    "file_path": canon_path if (bid > 0 and canon_path and os.path.isfile(canon_path)) else fp,
                }
        except Exception:
            continue

    return {"has_skill_md": False, "content": "", "file_path": ""}


def get_blogger_report_info(
    conn: sqlite3.Connection,
    blogger_id: Optional[int],
    blogger_name: str,
    mode: str = "A",
) -> Dict[str, Any]:
    """检查博主 HTML 报告是否存在，并返回 `/output/...` 静态访问 URL（DB 有内容而文件缺失时自动落地）"""
    clean_mode = "B" if (mode or "A").upper() == "B" else "A"
    report_col = "diagnosis_report_html" if clean_mode == "B" else "report_html"
    report_fname = "diagnosis_report.html" if clean_mode == "B" else "report.html"

    bid = int(blogger_id or 0)
    resolved_name = (blogger_name or "").strip()
    if bid <= 0 and resolved_name:
        r = resolve_blogger_row(conn, resolved_name)
        if r:
            bid = int(r["id"])
            resolved_name = r["name"]

    canon_path = os.path.join(canonical_blogger_dir(bid, resolved_name), report_fname) if bid > 0 else ""

    if canon_path and os.path.isfile(canon_path):
        return {"exists": True, "url": _encode_output_url(canon_path), "file_path": canon_path}

    if bid > 0:
        row = conn.execute(
            f"SELECT {report_col} FROM blogger_distilled WHERE blogger_id = ?;",
            (bid,),
        ).fetchone()
        html_text = (row[0] or "").strip() if row and row[0] else ""
        if html_text:
            try:
                os.makedirs(os.path.dirname(canon_path), exist_ok=True)
                with open(canon_path, "w", encoding="utf-8") as f:
                    f.write(html_text)
                return {"exists": True, "url": _encode_output_url(canon_path), "file_path": canon_path}
            except Exception:
                pass

    for legacy_p in _legacy_report_candidates(resolved_name, mode=clean_mode):
        try:
            with open(legacy_p, "r", encoding="utf-8") as f:
                html_text = f.read().strip()
            if html_text:
                if bid > 0:
                    res = save_blogger_distill_artifacts(conn, resolved_name, mode=clean_mode, report_html=html_text)
                    canon_p = res.get("report_path") or canon_path
                    return {"exists": True, "url": _encode_output_url(canon_p) or _encode_output_url(legacy_p), "file_path": canon_p}
                return {"exists": True, "url": _encode_output_url(legacy_p), "file_path": legacy_p}
        except Exception:
            continue

    return {"exists": False, "url": None, "file_path": ""}


def sync_legacy_artifacts_to_db(conn: sqlite3.Connection) -> int:
    """服务启动时将历史散落在 output/ 与 data/ 的 SKILL.md 与报告自动关联入库并规范落地"""
    synced = 0
    rows = conn.execute("SELECT id, name FROM bloggers;").fetchall()
    for r in rows:
        bid = int(r["id"])
        bname = r["name"]
        for mode in ("A", "B"):
            sk = get_blogger_skill_md(conn, bid, bname, mode=mode)
            rp = get_blogger_report_info(conn, bid, bname, mode=mode)
            if sk["has_skill_md"] or rp["exists"]:
                synced += 1
    return synced

