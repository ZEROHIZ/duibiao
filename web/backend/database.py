"""
Web 看板数据库模块 (database.py)
核心职责：管理 SQLite 数据库连接、表结构初始化、增量无损迁移、插拔式领域分类预设以及推荐配置、反馈与每日早报快照持久化。
本模块采用 Python 内置 sqlite3，避免复杂的 SQLAlchemy 依赖，保证轻量级与健壮性。
"""

import os
import sqlite3

# 确定数据库的绝对路径，确保不论在哪个目录下运行都能正确存取在项目根目录的 data 目录下
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_DIR = os.path.join(ROOT_DIR, "data")
DB_PATH = os.path.join(DB_DIR, "distiller.db")

def get_db_connection():
    """获取 SQLite 数据库连接，默认行以字典/对象格式返回"""
    # 确保 data 目录存在
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # 启用外键约束
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def init_db():
    """初始化数据库表结构"""
    conn = get_db_connection()
    cursor = conn.cursor()

    # 1. 理论与思维模型库
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS knowledge_base (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        topic TEXT UNIQUE,
        niche TEXT,
        insight TEXT,
        pitfall TEXT,
        analogy TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 2. 行业快讯缓存表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS industry_news_cache (
        id TEXT PRIMARY KEY,
        title TEXT,
        content TEXT,
        source TEXT,
        url TEXT,
        published_at TEXT,
        scraped_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 3. 对标博主主表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS bloggers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE,
        home_url TEXT,
        avatar TEXT,
        total_notes INTEGER,
        video_count INTEGER,
        normal_count INTEGER,
        avg_likes INTEGER,
        avg_collects INTEGER,
        avg_comments INTEGER,
        total_likes INTEGER,
        total_collects INTEGER,
        total_comments INTEGER,
        is_transcribe INTEGER DEFAULT 0,
        platform TEXT DEFAULT 'douyin',
        name_verified INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 4. 博主笔记详情表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS blogger_notes (
        id TEXT PRIMARY KEY,
        blogger_id INTEGER,
        title TEXT,
        desc TEXT,
        type TEXT,
        likes INTEGER,
        collects INTEGER,
        comments INTEGER,
        shares INTEGER,
        duration_sec INTEGER DEFAULT 0,
        category TEXT,
        tags_json TEXT,
        comments_json TEXT,
        published_at TEXT,
        FOREIGN KEY(blogger_id) REFERENCES bloggers(id)
    );
    """)
    existing_note_cols = {col[1] for col in cursor.execute("PRAGMA table_info(blogger_notes);").fetchall()}
    if "duration_sec" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN duration_sec INTEGER DEFAULT 0;")
    if "inbox_kind" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN inbox_kind TEXT DEFAULT '';")
    if "inbox_kinds_json" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN inbox_kinds_json TEXT DEFAULT '[]';")
    if "custom_tags_json" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN custom_tags_json TEXT DEFAULT '[]';")
    if "user_note" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN user_note TEXT DEFAULT '';")
    if "local_video_path" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN local_video_path TEXT DEFAULT '';")
    if "inbox_analysis_json" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN inbox_analysis_json TEXT DEFAULT '{}';")
    if "inbox_author_name" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN inbox_author_name TEXT DEFAULT '';")
    if "inbox_author_url" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN inbox_author_url TEXT DEFAULT '';")
    if "created_at" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN created_at TEXT DEFAULT '';")
    if "transcribe_requested" not in existing_note_cols:
        cursor.execute("ALTER TABLE blogger_notes ADD COLUMN transcribe_requested INTEGER DEFAULT 0;")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_blogger_notes_inbox_kind ON blogger_notes(inbox_kind);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_blogger_notes_tx_req ON blogger_notes(transcribe_requested);")

    # 5. 博主蒸馏分析数据表（同时为主数据源：存储 SKILL.md 与报告 HTML，彻底解决博主改名/文件夹散落断联）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS blogger_distilled (
        blogger_id INTEGER PRIMARY KEY,
        category_stats_json TEXT,
        tag_freq_json TEXT,
        title_patterns_json TEXT,
        emoji_info_json TEXT,
        cta_info_json TEXT,
        structure_info_json TEXT,
        frequency_info_json TEXT,
        growth_info_json TEXT,
        opinion_candidates_json TEXT,
        writing_structure_json TEXT,
        value_words_json TEXT,
        skill_md TEXT DEFAULT '',
        diagnosis_skill_md TEXT DEFAULT '',
        report_html TEXT DEFAULT '',
        diagnosis_report_html TEXT DEFAULT '',
        distilled_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(blogger_id) REFERENCES bloggers(id)
    );
    """)
    existing_dist_cols = {col[1] for col in cursor.execute("PRAGMA table_info(blogger_distilled);").fetchall()}
    for col_name in ("skill_md", "diagnosis_skill_md", "report_html", "diagnosis_report_html"):
        if col_name not in existing_dist_cols:
            cursor.execute(f"ALTER TABLE blogger_distilled ADD COLUMN {col_name} TEXT DEFAULT '';")

    # 6. 全网热搜缓存表（仅保留飞书近 N 天真实热点及结构化标签）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS trending_topics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        unique_key TEXT,
        title TEXT,
        heat TEXT,
        heat_num INTEGER DEFAULT 0,
        source TEXT,
        platform_code TEXT DEFAULT '',
        platform_tier TEXT DEFAULT 'mainstream',
        rank_num INTEGER DEFAULT 999,
        url TEXT,
        date_str TEXT DEFAULT '',
        domain TEXT DEFAULT '',
        keywords TEXT DEFAULT '',
        crowd_words TEXT DEFAULT '',
        emotion TEXT DEFAULT '',
        hot_reason TEXT DEFAULT '',
        topic_value TEXT DEFAULT '',
        graft_angle TEXT DEFAULT '',
        synced_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    existing_t_cols = {col[1] for col in cursor.execute("PRAGMA table_info(trending_topics);").fetchall()}
    if "date_str" in existing_t_cols and "unique_key" in existing_t_cols:
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_trending_unique_date ON trending_topics(date_str, unique_key);")

    # 7. 我的自媒体账号/选题库画像表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS my_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        platform TEXT NOT NULL,
        category TEXT DEFAULT '',
        account_mode TEXT DEFAULT 'knowledge_private',
        default_voice_preset_id INTEGER DEFAULT 0,
        positioning TEXT DEFAULT '',
        visual_memory TEXT DEFAULT '',
        profile_schema_json TEXT DEFAULT '{}',
        ref_bloggers_json TEXT DEFAULT '[]',
        ref_x_lists_json TEXT DEFAULT '[]',
        personal_ammo TEXT DEFAULT '',
        auto_generate INTEGER DEFAULT 0,
        auto_draft_top_n INTEGER DEFAULT 0,
        last_generated_at TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    existing_acc_cols = {col[1] for col in cursor.execute("PRAGMA table_info(my_accounts);").fetchall()}
    if "profile_schema_json" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN profile_schema_json TEXT DEFAULT '{}';")
    if "category" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN category TEXT DEFAULT '';")
    if "account_mode" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN account_mode TEXT DEFAULT 'knowledge_private';")
    if "auto_draft_top_n" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN auto_draft_top_n INTEGER DEFAULT 0;")
    if "default_voice_preset_id" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN default_voice_preset_id INTEGER DEFAULT 0;")
    if "ref_x_lists_json" not in existing_acc_cols:
        cursor.execute("ALTER TABLE my_accounts ADD COLUMN ref_x_lists_json TEXT DEFAULT '[]';")

    # 8. 轻量化口吻卡库 (Few-Shot 真人语感样板)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS voice_presets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        persona_line TEXT DEFAULT '',
        cta_redlines TEXT DEFAULT '',
        sample_lines TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 9. 中央选题池表（支持爆款反馈与衍生续集关联 parent_topic_id）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS my_account_topics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER NOT NULL,
        parent_topic_id INTEGER DEFAULT 0,
        title TEXT NOT NULL,
        strategy_type TEXT DEFAULT '',
        hook TEXT DEFAULT '',
        outline_json TEXT DEFAULT '[]',
        why_it_works TEXT DEFAULT '',
        editorial_brief_json TEXT DEFAULT '{}',
        ref_notes_json TEXT DEFAULT '[]',
        ref_hotspot_id TEXT DEFAULT '',
        ref_hotspot_title TEXT DEFAULT '',
        material_checks_json TEXT DEFAULT '{}',
        script_content TEXT DEFAULT '',
        production_notes_json TEXT DEFAULT '{}',
        script_status TEXT DEFAULT 'none',
        script_revision INTEGER DEFAULT 0,
        voice_preset_id INTEGER DEFAULT 0,
        voice_preset_name TEXT DEFAULT '',
        performance_status TEXT DEFAULT '',
        performance_notes TEXT DEFAULT '',
        status TEXT DEFAULT 'pending',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(account_id) REFERENCES my_accounts(id)
    );
    """)
    existing_topic_cols = {col[1] for col in cursor.execute("PRAGMA table_info(my_account_topics);").fetchall()}
    if "script_content" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN script_content TEXT DEFAULT '';")
    if "production_notes_json" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN production_notes_json TEXT DEFAULT '{}';")
    if "script_status" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN script_status TEXT DEFAULT 'none';")
    if "script_revision" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN script_revision INTEGER DEFAULT 0;")
    if "voice_preset_id" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN voice_preset_id INTEGER DEFAULT 0;")
    if "voice_preset_name" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN voice_preset_name TEXT DEFAULT '';")
    if "parent_topic_id" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN parent_topic_id INTEGER DEFAULT 0;")
    if "performance_status" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN performance_status TEXT DEFAULT '';")
    if "performance_notes" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN performance_notes TEXT DEFAULT '';")
    if "editorial_brief_json" not in existing_topic_cols:
        cursor.execute("ALTER TABLE my_account_topics ADD COLUMN editorial_brief_json TEXT DEFAULT '{}';")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_my_account_topics_acc_status ON my_account_topics(account_id, status);")

    # 10. 一题多版成稿表（支持同一选题被多账号以不同切入角度、不同蒸馏博主口吻各自成稿，互不覆盖）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS topic_scripts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        topic_id INTEGER NOT NULL,
        claimer_name TEXT DEFAULT '',
        angle_hint TEXT DEFAULT '',
        voice_blogger_id INTEGER DEFAULT 0,
        voice_blogger_name TEXT DEFAULT '',
        persona_override TEXT DEFAULT '',
        ad_product_hint TEXT DEFAULT '',
        script_content TEXT DEFAULT '',
        production_notes_json TEXT DEFAULT '{}',
        revision INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(topic_id) REFERENCES my_account_topics(id) ON DELETE CASCADE
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_topic_scripts_topic ON topic_scripts(topic_id, id DESC);")

    # 11. 全站统一运行日志表（覆盖 AI 生成 / 蒸馏拆解 / 采集转录 / 协议搜索 / 热点同步）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS task_runs (
        id TEXT PRIMARY KEY,
        category TEXT NOT NULL DEFAULT 'ai_gen',
        task_type TEXT NOT NULL DEFAULT '',
        task_label TEXT NOT NULL DEFAULT '',
        target_name TEXT DEFAULT '',
        engine TEXT DEFAULT '',
        model_name TEXT DEFAULT '',
        status TEXT DEFAULT 'running',
        duration_ms INTEGER DEFAULT 0,
        summary TEXT DEFAULT '',
        error_msg TEXT DEFAULT '',
        input_json TEXT DEFAULT '{}',
        output_json TEXT DEFAULT '{}',
        log_path TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        started_at TEXT DEFAULT '',
        finished_at TEXT DEFAULT ''
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_created ON task_runs(created_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_cat_status ON task_runs(category, status);")

    # 12. 故事框架库（爆款骨架 + 适用场景标签 + 变量槽位 + 视角变体 + 法证级拉片报告）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS story_frameworks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        use_case_tags_json TEXT DEFAULT '[]',
        core_engine TEXT DEFAULT '',
        emotion_arc TEXT DEFAULT '',
        slots_json TEXT DEFAULT '[]',
        pov_variants_json TEXT DEFAULT '[]',
        source_type TEXT DEFAULT 'manual',
        source_url TEXT DEFAULT '',
        source_note_id TEXT DEFAULT '',
        source_transcript TEXT DEFAULT '',
        contact_sheets_json TEXT DEFAULT '[]',
        forensic_json TEXT DEFAULT '{}',
        hook_3s_json TEXT DEFAULT '{}',
        ip_memes_json TEXT DEFAULT '{}',
        usage_count INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    existing_fw_cols = {col[1] for col in cursor.execute("PRAGMA table_info(story_frameworks);").fetchall()}
    if "source_note_id" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN source_note_id TEXT DEFAULT '';")
    if "forensic_json" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN forensic_json TEXT DEFAULT '{}';")
    if "domain" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN domain TEXT DEFAULT 'story';")
    if "drive_tag" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN drive_tag TEXT DEFAULT '';")
    if "hook_3s_json" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN hook_3s_json TEXT DEFAULT '{}';")
    if "ip_memes_json" not in existing_fw_cols:
        cursor.execute("ALTER TABLE story_frameworks ADD COLUMN ip_memes_json TEXT DEFAULT '{}';")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_frameworks_updated ON story_frameworks(updated_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_frameworks_note ON story_frameworks(source_note_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_frameworks_domain ON story_frameworks(domain, updated_at DESC);")

    # 12b. 脚本母本跨账号变体实例表（统计多少不同账号拍过同一个母本、各自二创改法与胜率）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS framework_variants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        framework_id INTEGER NOT NULL,
        note_id TEXT DEFAULT '',
        blogger_id INTEGER DEFAULT 0,
        blogger_name TEXT DEFAULT '',
        note_title TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        likes INTEGER DEFAULT 0,
        viral_multiple REAL DEFAULT 0,
        adaptation_diff TEXT DEFAULT '',
        hook_3s_summary TEXT DEFAULT '',
        ip_used TEXT DEFAULT '',
        match_confidence INTEGER DEFAULT 100,
        match_status TEXT DEFAULT 'confirmed',
        source_mode TEXT DEFAULT 'forensic',
        candidate_snapshot_json TEXT DEFAULT '{}',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_fw_variants_fw ON framework_variants(framework_id, match_status, viral_multiple DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_fw_variants_note ON framework_variants(note_id);")

    # 13. 故事素材库（一卡双层：完整原文/片段 + 5维AI可提取要素）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS story_materials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        material_type TEXT NOT NULL DEFAULT 'full_story',
        tags_json TEXT DEFAULT '[]',
        summary TEXT DEFAULT '',
        content TEXT DEFAULT '',
        elements_json TEXT DEFAULT '{}',
        emotion_tone TEXT DEFAULT '',
        source_info TEXT DEFAULT '',
        usage_count INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_materials_type ON story_materials(material_type, updated_at DESC);")

    # 14. 故事融合改编记录表（可选框架 × 多素材自由角色 -> 槽位填空大纲 -> 纯对白/AI漫剧分镜剧本）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS story_fusions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        framework_id INTEGER NOT NULL DEFAULT 0,
        framework_title TEXT DEFAULT '',
        material_ids_json TEXT DEFAULT '[]',
        material_roles_json TEXT DEFAULT '{}',
        account_id INTEGER DEFAULT 0,
        pov_variant TEXT DEFAULT '',
        output_format TEXT DEFAULT 'comic_storyboard',
        ai_engine TEXT DEFAULT 'auto',
        filled_slots_json TEXT DEFAULT '[]',
        outline_summary TEXT DEFAULT '',
        script_content TEXT DEFAULT '',
        status TEXT DEFAULT 'outline',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_fusions_updated ON story_fusions(updated_at DESC);")

    # 兼容老表自动迁移：story_materials / story_fusions 增量字段
    cursor.execute("PRAGMA table_info(story_materials)")
    mat_cols = [col[1] for col in cursor.fetchall()]
    if "elements_json" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN elements_json TEXT DEFAULT '{}';")
    if "domain" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN domain TEXT DEFAULT 'story';")
    if "drive_tag" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN drive_tag TEXT DEFAULT '';")
    if "asset_kind" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN asset_kind TEXT DEFAULT 'seed';")
    if "motif_id" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN motif_id INTEGER DEFAULT 0;")
    if "motif_meta_json" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN motif_meta_json TEXT DEFAULT '{}';")
    if "lifecycle" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN lifecycle TEXT DEFAULT 'evergreen';")
    if "ttl_days" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN ttl_days INTEGER DEFAULT 0;")
    if "expires_at" not in mat_cols:
        cursor.execute("ALTER TABLE story_materials ADD COLUMN expires_at TEXT DEFAULT '';")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_materials_domain_kind ON story_materials(domain, asset_kind, updated_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_materials_motif_id ON story_materials(motif_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_story_materials_expires ON story_materials(lifecycle, expires_at);")

    cursor.execute("PRAGMA table_info(story_fusions)")
    fusion_cols = [col[1] for col in cursor.fetchall()]
    if "material_roles_json" not in fusion_cols:
        cursor.execute("ALTER TABLE story_fusions ADD COLUMN material_roles_json TEXT DEFAULT '{}';")
    if "domain" not in fusion_cols:
        cursor.execute("ALTER TABLE story_fusions ADD COLUMN domain TEXT DEFAULT 'story';")

    # 14b. 插拔式领域分类与 Schema 注册表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS story_domains (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT DEFAULT '',
        sort_order INTEGER DEFAULT 100,
        enabled INTEGER DEFAULT 1,
        is_builtin INTEGER DEFAULT 0,
        track TEXT DEFAULT 'talk',
        accent_color TEXT DEFAULT '',
        drive_label TEXT DEFAULT '驱动标签',
        drive_tags_json TEXT DEFAULT '[]',
        element_schema_json TEXT DEFAULT '[]',
        role_labels_json TEXT DEFAULT '{}',
        motif_schema_json TEXT DEFAULT '{}',
        ai_guidelines TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    cursor.execute("PRAGMA table_info(story_domains);")
    dom_cols = [col["name"] for col in cursor.fetchall()]
    if "track" not in dom_cols:
        cursor.execute("ALTER TABLE story_domains ADD COLUMN track TEXT DEFAULT 'talk';")
        cursor.execute("UPDATE story_domains SET track = 'story' WHERE id = 'story';")
    if "accent_color" not in dom_cols:
        cursor.execute("ALTER TABLE story_domains ADD COLUMN accent_color TEXT DEFAULT '';")

    # 15. X (Twitter) List 监控源表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS x_lists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        list_id TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        category TEXT DEFAULT '',
        lang_filter TEXT DEFAULT 'all',
        max_scrolls INTEGER DEFAULT 6,
        enabled INTEGER DEFAULT 1,
        last_synced_at TEXT DEFAULT '',
        last_status TEXT DEFAULT 'idle',
        last_error TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 16. X 推文主表（去重并支持互动指标 Upsert 刷新）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS x_tweets (
        tweet_id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        author TEXT DEFAULT '',
        author_name TEXT DEFAULT '',
        followers INTEGER DEFAULT 0,
        is_blue_verified INTEGER DEFAULT 0,
        lang TEXT DEFAULT '',
        is_retweet INTEGER DEFAULT 0,
        created_at_raw TEXT DEFAULT '',
        published_at TEXT DEFAULT '',
        text TEXT DEFAULT '',
        views INTEGER DEFAULT 0,
        likes INTEGER DEFAULT 0,
        bookmarks INTEGER DEFAULT 0,
        retweets INTEGER DEFAULT 0,
        replies INTEGER DEFAULT 0,
        quotes INTEGER DEFAULT 0,
        bookmark_ratio REAL DEFAULT 0.0,
        viral_ratio REAL DEFAULT 0.0,
        media_json TEXT DEFAULT '[]',
        signal_tag TEXT DEFAULT 'normal',
        status TEXT DEFAULT 'unread',
        material_id INTEGER DEFAULT 0,
        text_zh TEXT DEFAULT '',
        ai_category TEXT DEFAULT '',
        ai_summary TEXT DEFAULT '',
        first_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_synced_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    existing_xt_cols = {col[1] for col in cursor.execute("PRAGMA table_info(x_tweets);").fetchall()}
    if "text_zh" not in existing_xt_cols:
        cursor.execute("ALTER TABLE x_tweets ADD COLUMN text_zh TEXT DEFAULT '';")
    if "ai_category" not in existing_xt_cols:
        cursor.execute("ALTER TABLE x_tweets ADD COLUMN ai_category TEXT DEFAULT '';")
    if "ai_summary" not in existing_xt_cols:
        cursor.execute("ALTER TABLE x_tweets ADD COLUMN ai_summary TEXT DEFAULT '';")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_x_tweets_published ON x_tweets(published_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_x_tweets_signal ON x_tweets(signal_tag, published_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_x_tweets_status ON x_tweets(status, published_at DESC);")

    # 17. X List 与推文多对多映射表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS x_list_tweets (
        list_id TEXT NOT NULL,
        tweet_id TEXT NOT NULL,
        synced_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (list_id, tweet_id)
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_x_list_tweets_list ON x_list_tweets(list_id, synced_at DESC);")

    # 18. 推荐算法与自动化流水线配置表（单行 id=1）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS recommendation_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        config_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 19. 推荐反馈与偏好学习表（like / adopt / dismiss）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS recommendation_feedback (
        item_key TEXT PRIMARY KEY,
        source_type TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT 'like',
        meta_json TEXT DEFAULT '{}',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    existing_rf_cols = {col[1] for col in cursor.execute("PRAGMA table_info(recommendation_feedback);").fetchall()}
    if existing_rf_cols and ("meta_json" not in existing_rf_cols or "id" in existing_rf_cols):
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS recommendation_feedback_v2 (
            item_key TEXT PRIMARY KEY,
            source_type TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL DEFAULT 'like',
            meta_json TEXT DEFAULT '{}',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        meta_expr = "COALESCE(meta_json, '{}')" if "meta_json" in existing_rf_cols else ("COALESCE(features_json, '{}')" if "features_json" in existing_rf_cols else "'{}'")
        cursor.execute(f"""
        INSERT OR REPLACE INTO recommendation_feedback_v2 (item_key, source_type, action, meta_json, created_at)
        SELECT item_key, COALESCE(source_type, ''), COALESCE(action, 'like'), {meta_expr}, COALESCE(created_at, CURRENT_TIMESTAMP)
        FROM recommendation_feedback
        WHERE item_key IS NOT NULL AND TRIM(item_key) != '';
        """)
        cursor.execute("DROP TABLE recommendation_feedback;")
        cursor.execute("ALTER TABLE recommendation_feedback_v2 RENAME TO recommendation_feedback;")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rec_feedback_action ON recommendation_feedback(action, created_at DESC);")

    # 20. 每日精选早报快照表（按天存储，避免刷新重算乱跳并支持翻往期）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS daily_briefings (
        brief_date TEXT PRIMARY KEY,
        issue_no INTEGER DEFAULT 1,
        payload_json TEXT NOT NULL DEFAULT '{}',
        item_states_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 21. 条目领域自动判定持久缓存表（一次判类长期复用，无需手动维护博主/List 分类）
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS content_domain_cache (
        item_key TEXT PRIMARY KEY,
        domain TEXT NOT NULL DEFAULT 'none',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_content_domain_cache_domain ON content_domain_cache(domain);")

    # 22. 系统一次性迁移/元信息标记表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS system_meta (
        key TEXT PRIMARY KEY,
        value TEXT DEFAULT '',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    mig_key = "migrated_default_blogger_transcribe_off_v1"
    has_mig = cursor.execute("SELECT 1 FROM system_meta WHERE key = ? LIMIT 1", (mig_key,)).fetchone()
    if not has_mig:
        # 一次性将现有对标博主默认改为「等得到同步」(is_transcribe=0)，此后用户手动改回 1 不会被覆盖
        cursor.execute("UPDATE bloggers SET is_transcribe = 0 WHERE COALESCE(platform, '') != 'inbox';")
        cursor.execute(
            "INSERT OR REPLACE INTO system_meta (key, value, updated_at) VALUES (?, '1', CURRENT_TIMESTAMP);",
            (mig_key,),
        )

    conn.commit()
    try:
        from web.backend.services.studio_taxonomy import ensure_default_domains
    except ImportError:
        from services.studio_taxonomy import ensure_default_domains
    ensure_default_domains(conn)
    conn.close()
    print(f"[DB] SQLite Database initialized successfully: {DB_PATH}")

if __name__ == "__main__":
    init_db()
