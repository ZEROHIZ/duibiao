"""
Get 笔记 (biji.com) 文案匹配与主数据库回传引擎
核心职责：
1. 从 biji_transcripts 独立表中提取未回传的云端转录文案。
2. 从 original_video_url 中正则解析出短视频平台的真实视频 ID (aweme_id / video_id)。
3. 将转录稿 (post_media_text)、AI 摘要 (post_summary) 以及封面/得到链接等元数据回写更新至主作品表 (blogger_notes)。
4. 空逐字稿防覆写保护：当 post_media_text 为空时保留 blogger_notes.desc 原值（防止抹除原视频 URL），并保持 synced_to_main = 0 留待后续补抓。
"""

import sqlite3
import re
import os
import sys

def extract_video_id_from_url(url):
    """
    从得到的 post_url (如 https://www.iesdouyin.com/share/video/7659731714117324078/...)
    中精准解析出短视频 ID。
    """
    if not url:
        return None
    match = re.search(r'(?:video/|modal_id=|group_id=|aweme_id=)(\d+)', url)
    if match:
        return match.group(1)
    return None

def backfill_transcripts(db_path="data/distiller.db"):
    """
    扫描 biji_transcripts 表，将未回传的文案写入主表 blogger_notes。
    """
    abs_db_path = os.path.abspath(db_path)
    if not os.path.exists(abs_db_path):
        print(f"[Backfill] ❌ 数据库不存在: {abs_db_path}")
        return 0

    conn = sqlite3.connect(abs_db_path)
    cursor = conn.cursor()

    # 兼容检查 biji_transcripts 是否已包含封面与得到链接扩展列
    t_cols = {r[1] for r in cursor.execute("PRAGMA table_info(biji_transcripts)").fetchall()}
    has_meta_cols = all(c in t_cols for c in ("cover_url", "biji_post_alias", "biji_post_url"))

    # 查询所有未同步到主表的得到文案
    if has_meta_cols:
        unfilled = cursor.execute("""
            SELECT post_id_str, blogger_name, post_name, post_media_text, 
                   post_summary, post_cleaned_summary, original_video_url, 
                   original_video_id, post_update_time,
                   COALESCE(cover_url, ''), COALESCE(biji_post_alias, ''), COALESCE(biji_post_url, '')
            FROM biji_transcripts
            WHERE synced_to_main = 0
        """).fetchall()
    else:
        raw_rows = cursor.execute("""
            SELECT post_id_str, blogger_name, post_name, post_media_text, 
                   post_summary, post_cleaned_summary, original_video_url, 
                   original_video_id, post_update_time
            FROM biji_transcripts
            WHERE synced_to_main = 0
        """).fetchall()
        unfilled = [(*r, "", "", "") for r in raw_rows]

    if not unfilled:
        print("[Backfill] ℹ️ 没有待回传的得到文案。")
        conn.close()
        return 0

    print(f"[Backfill] 🔄 正在处理 {len(unfilled)} 条未回传的得到文案...")
    success_count = 0

    for idx, row in enumerate(unfilled, start=1):
        (post_id_str, blogger_name, post_name, post_media_text, 
         post_summary, post_cleaned_summary, original_video_url, 
         original_video_id, post_update_time,
         cover_url, biji_post_alias, biji_post_url) = row

        # 尝试从 URL 提取 video_id
        video_id = original_video_id or extract_video_id_from_url(original_video_url)
        target_id = video_id or post_id_str

        print(f"\n  --------------------------------------------------")
        print(f"  📝 [回填分析 {idx}/{len(unfilled)}] 得到的作品标题: 『{post_name}』")
        print(f"  👤 属于得到博主: {blogger_name or '(未归属)'}")
        print(f"  🆔 解析目标作品 ID (aweme_id): {target_id}")
        print(f"  🌐 得到记录原视频 URL: {original_video_url or '(无)'}")

        # 校验主表中是否已存在该作品
        existing_note = cursor.execute("SELECT id, title, desc FROM blogger_notes WHERE id = ? LIMIT 1", (target_id,)).fetchone()

        has_media_text = bool(post_media_text and str(post_media_text).strip())
        if not has_media_text:
            if existing_note and (post_summary or post_cleaned_summary):
                new_title = existing_note[1]
                if post_name and len(post_name) > len(existing_note[1] or ""):
                    new_title = post_name
                cursor.execute("""
                    UPDATE blogger_notes
                    SET title = ?,
                        summary = ?,
                        cleaned_summary = ?,
                        original_video_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE original_video_url END,
                        cover_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE cover_url END,
                        biji_post_alias = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_alias END,
                        biji_post_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_url END
                    WHERE id = ?
                """, (
                    new_title, post_summary, post_cleaned_summary,
                    original_video_url, original_video_url,
                    cover_url, cover_url,
                    biji_post_alias, biji_post_alias,
                    biji_post_url, biji_post_url,
                    target_id,
                ))
                print(f"  ⚠️ [仅补摘要/保留原链] 逐字稿 post_media_text 为空，保留原 desc 链接并保持 synced_to_main=0 待后续补抓 (ID: {target_id})")
            else:
                print(f"  ⏭️ [回填跳过] 逐字稿 post_media_text 为空，保留主库原值并保持 synced_to_main=0 (ID: {target_id})")
            continue

        if existing_note:
            # 如果得到的标题更完整且不带省略号，自动无缝覆盖旧的被截断标题
            new_title = existing_note[1]
            if post_name and len(post_name) > len(existing_note[1] or ""):
                new_title = post_name

            cursor.execute("""
                UPDATE blogger_notes 
                SET title = ?,
                    desc = ?,
                    summary = ?,
                    cleaned_summary = ?,
                    original_video_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE original_video_url END,
                    cover_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE cover_url END,
                    biji_post_alias = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_alias END,
                    biji_post_url = CASE WHEN COALESCE(?, '') != '' THEN ? ELSE biji_post_url END
                WHERE id = ?
            """, (
                new_title, post_media_text, post_summary, post_cleaned_summary,
                original_video_url, original_video_url,
                cover_url, cover_url,
                biji_post_alias, biji_post_alias,
                biji_post_url, biji_post_url,
                target_id,
            ))
            print(f"  ✅ [文案回填成功] 主库找到匹配作品 (ID: {target_id}, 标题: 『{new_title}』)，已回写装填得到的转录文案与 AI 摘要！")
            success_count += 1
        else:
            print(f"  ℹ️ [回填跳过] 作品 ID '{target_id}' 未在主作品库 (blogger_notes) 中录入，暂不补载新记录。")

        # 标记为已处理/已同步
        cursor.execute("UPDATE biji_transcripts SET synced_to_main = 1 WHERE post_id_str = ?", (post_id_str,))

    conn.commit()
    conn.close()
    print(f"[Backfill] ✅ 成功回传并装填 {success_count} 条文案到主数据库！")
    return success_count

if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
        
    backfill_transcripts()
