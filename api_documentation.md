# 完整的后台外部对接 API 文档

本文档旨在详尽说明博主蒸馏器系统（FastAPI 后端）暴露出的所有可用 API。此文档既包含用于自动化对接 Codex/定时任务的**底层蒸馏引擎接口**，也包含外部系统用于查询 SQLite 数据库中**对标数据、爆款笔记、思维模型及热搜热点**的查询接口。

默认服务调用地址（Base URL）：`http://192.168.110.30:8899`

---

## 模块一：核心蒸馏自动化流对接 (Core Distillation Integration)

此部分接口用于实现 **获取待办 -> 拉取底稿 -> 提交报告/基因库** 的自动化流。

### 1. 获取待蒸馏博主列表
扫描并列出所有已经生成了分析底稿、但尚未落盘最终诊断或需要重新诊断的博主任务。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/distill/pending_tasks`
* **响应**：
```json
[
  {
    "blogger": "小A",
    "filename": "小A_AI蒸馏任务.md",
    "filepath": "output/_过程文件/原始素材/小A_AI蒸馏任务.md"
  }
]
```

### 2. 获取博主分析底稿正文
用于拉取指定博主蒸馏任务底稿的完整 Markdown 文本。此内容通常作为大模型分析的 Context（上下文输入）。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/distill/pending_tasks/{blogger}/content`
* **路径参数**：`blogger` (如：`小A`)
* **响应**：
```json
{
  "blogger": "小A",
  "content": "# 小A AI蒸馏底稿\n\n## 爆款笔记列表..."
}
```

### 3. 上传 AI 蒸馏/诊断结果
大模型提炼完成后，调用此接口将生成的文本数据回传给后端，后端会自动存入 SQLite 主表 `blogger_distilled` 并同步写入规范目录 `output/bloggers/{id}_{safe_name}/`。
* **HTTP 方法**：`POST`
* **接口路径**：`/api/distill/upload`
* **请求头**：`Content-Type: application/json`
* **请求体 (Body)**：
  - `blogger` (string, 必填): 博主昵称（如 `小A学财经`，支持规范前缀匹配 `小A`）
  - `mode` (string, 选填, 默认 `"A"`): `"A"` 为对标模式，`"B"` 为诊断模式
  - `report_html` (string, 必填): HTML 报告源代码
  - `skill_md` (string, 必填): 包含排版与口吻规约的 `SKILL.md` 文本（已全面停用 `SOUL.md`）
  - `is_transcribe` (int, 选填): 是否开启语音转录，`1` 为开启，`0` 为关闭

---

## 模块二：数据库对标信息查询 (Benchmarking & Database)

用于外部调用以快速获取大盘博主生态与核心爆款内容，提供客观的外部对标参照系。

### 4. 获取博主大盘列表及对标信息
获取数据库中所有在监视/对标列表中的博主，包含全网转、评、赞的平均数据指标以及他们最近发布的一条动态摘要。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/bloggers`
* **响应示例**：
```json
[
  {
    "id": 1,
    "name": "某知名博主",
    "home_url": "https://v.douyin.com/xxx",
    "total_notes": 128,
    "video_count": 120,
    "normal_count": 8,
    "avg_likes": 15000,
    "avg_collects": 3200,
    "avg_comments": 800,
    "total_likes": 1920000,
    "total_collects": 409600,
    "total_comments": 102400,
    "latest_note_title": "这个冬天你一定要学会的10个穿搭技巧",
    "latest_note_time": "2026-07-08T10:00:00"
  }
]
```

### 5. 获取指定博主的爆款笔记
获取目标博主的笔记列表，默认按点赞量 `likes` 降序排列。可用于外部系统拉取爆款特征以供分析。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/bloggers/{name}/notes`
* **查询参数 (Query)**：
  - `limit` (int, 选填, 默认 `50`): 返回数据的最大条数
* **响应示例**：
```json
[
  {
    "id": 101,
    "title": "如何打造氛围感",
    "desc": "氛围感其实很简单，核心在于光影...",
    "type": "video",
    "likes": 88000,
    "collects": 12000,
    "comments": 4500,
    "shares": 3000,
    "category": "美妆/穿搭",
    "tags_json": "[\"穿搭\", \"氛围感\"]",
    "comments_json": "[{\"content\": \"太实用了！\", \"likes\": 200}]",
    "published_at": "2026-06-25T14:30:00"
  }
]
```

### 6. 快捷指令/分享文本录入博主 (Shortcut Add Blogger)
专门供苹果快捷指令或剪贴板录入工具使用的轻量化博主监控录入接口。接口会自动从传入的原始文本中通过正则表达式提取出 `http` 或 `https` 链接，并在未指定 `name` 时使用 URL 短 ID 自动生成唯一临时名字（以 `未命名_` 开头）。爬虫在首次爬取此博主主页时，会自动检测并解析网页的 ld+json 数据，将博主的真实姓名回填并解决重名冲突。
* **HTTP 方法**：`POST`
* **接口路径**：`/api/bloggers/shortcut`
* **请求头**：`Content-Type: application/json`
* **请求体 (Body)**：
  - `name` (string, 选填, 默认 `""`): 博主昵称。如果省略或为空字符串，系统将在爬虫运行时自动获取真实姓名进行更新。
  - `text` (string, 必填): 用户直接复制的文案（可包含额外文案和 URL 链接）。
* **请求体示例**：
```json
{
  "name": "",
  "text": "8- 长按复制此条消息，打开抖音搜索，查看TA的更多作品。 https://v.douyin.com/eumOKrzcYh8/ 0@3.com :0pm"
}
```
* **响应示例 (成功录入)**：
```json
{
  "status": "success",
  "message": "博主录入成功",
  "data": {
    "id": 179,
    "name": "未命名_eumOKrzcYh8",
    "home_url": "https://v.douyin.com/eumOKrzcYh8/"
  }
}
```
* **响应示例 (重复录入)**：
```json
{
  "detail": "该主页链接已录入，博主名称为: 未命名_eumOKrzcYh8"
}
```

---

## 模块三：思维模型、灵感库与热点 (Knowledge & Trends)

用于调取项目中沉淀的业务模型框架和外部流式的行业新闻、热点资讯，便于大模型分析时充当强化提示词或背景知识。

### 7. 获取思维模型列表 (Knowledge Base)
获取沉淀下来的认知和方法论卡片集合，支持组合搜索。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/knowledge`
* **查询参数 (Query)**：
  - `niche` (string, 选填): 根据特定赛道筛选 (如 `美妆`, `编程`)
  - `q` (string, 选填): 模糊搜索关键词（匹配主题 `topic` 或见解 `insight`）
* **响应示例**：
```json
[
  {
    "id": 1,
    "topic": "黄金三秒开头法则",
    "niche": "短视频编导",
    "insight": "前3秒必须提供情绪价值或极度悬疑冲突。",
    "pitfall": "避免冗长的自我介绍，用户耐心极低。",
    "analogy": "就像你在超市试吃，第一口必须足够惊艳。",
    "created_at": "2026-07-09T18:00:00"
  }
]
```

### 8. 新增一条思维模型
外部 AI 在总结出绝妙的方法论后，可将其结构化回写至系统。
* **HTTP 方法**：`POST`
* **接口路径**：`/api/knowledge`
* **请求体 (Body)**：
```json
{
  "topic": "情绪共振循环",
  "niche": "私域运营",
  "insight": "基于弱联系打造共情点...",
  "pitfall": "过于商业化说教",
  "analogy": "和朋友深夜谈心"
}
```

### 9. 获取全网行业快讯 (Industry News)
拉取外部快讯缓存，支持外部应用感知宏观行业动向。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/news`
* **响应**：返回 `industry_news_cache` 表中的最新数据。

### 10. 获取近 3 天全网热点与跨平台事件共振簇 (Trending Hotspots)
拉取从飞书多维表格同步的近 3 天热搜数据、跨平台事件共振簇及与博主库赛道的交集分析。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/trending`
* **查询参数 (Query)**：
  - `date` (string, 默认 `"all"`): 日期 `YYYY-MM-DD` 或 `"all"`
  - `include_geek` (bool, 默认 `false`): 是否包含极客/技术论坛源
  - `hide_noise` (bool, 默认 `true`): 是否隐藏低价值噪音热搜
  - `domain` / `emotion` / `topic_value` / `q`: 按领域、情绪、选题价值（如 `S级-必蹭爆点`）或关键词检索
* **响应**：返回 `{ "status": "success", "meta": {...}, "stats": {...}, "clusters": [...], "items": [...] }`。

### 11. 手动触发飞书近 3 天热点同步
* **HTTP 方法**：`POST`
* **接口路径**：`/api/trending/sync`

---

## 模块四：我的账号与每日选题聚合 API（供 DSH Desktop / 外部端接入）

> [!TIP]
> **DSH Desktop 推荐调用闭环**：
> 1. **每日一次聚合拉取**：`GET /api/my-accounts/topics/feed?days=1&status=pending&include_prompt_pack=true`（一次拿回今天所有账号的待拍选题 + 可直接投喂给大模型的完整 Markdown 提示词包）。
> 2. **如某账号当日还没出题**：调用 `POST /api/my-accounts/{account_id}/topics/generate` 实时生成。
> 3. **消费完回写状态**：调用 `PATCH /api/my-accounts/topics/{topic_id}/status` 标为 `saved`（已采纳/准备拍）或 `ignored`（已忽略）。

### 12. 跨账号每日选题聚合总汇 (Daily Topics Feed)
一次请求拉取全部选题库或指定分类/平台的最新选题，可选择直接在每条记录里内嵌完整多版本成稿 (`include_script=true`，含 `scripts[]`) 或创作提示词包 (`include_prompt_pack=true`)。
* **HTTP 方法**：`GET`
* **接口路径**：`/api/my-accounts/topics/feed`
* **查询参数 (Query)**：
  - `days` (int, 默认 `1`, 范围 `0~90`): 拉取近 N 天选题；`1` 表示仅今日，`0` 表示不限日期
  - `date` (string, 选填): 指定精确日期 `YYYY-MM-DD`（传入时覆盖 `days`）
  - `status` (string, 默认 `"all"`): 状态筛选 `pending` / `saved` / `viral`（已爆款）/ `ignored` / `all`
  - `category` (string, 选填): 按选题库赛道分类过滤（如 `AI干货`、`剧情商单`）
  - `platform` (string, 选填): 按平台过滤（如 `抖音`、`小红书`）
  - `account_id` (int, 选填): 仅拉取指定选题库 ID
  - `include_script` (bool, 默认 `false`): 设为 `true` 时内嵌最新主表成稿字段以及完整的 `scripts[]` 多账号/多角度版本数组
  - `include_prompt_pack` (bool, 默认 `false`): 设为 `true` 时每条选题附带完整可粘贴创作提示词包
  - `limit` (int, 默认 `50`, 范围 `1~200`): 返回条数上限
* **调用示例**：
```bash
curl "http://192.168.110.30:8899/api/my-accounts/topics/feed?days=1&status=pending&include_script=true&include_prompt_pack=true"
```
* **响应示例**：
```json
{
  "status": "success",
  "total": 1,
  "filters": {
    "days": 1,
    "date": null,
    "status": "pending",
    "category": null,
    "platform": null,
    "account_id": null,
    "include_prompt_pack": true,
    "include_script": true
  },
  "items": [
    {
      "id": 108,
      "account_id": 5,
      "parent_topic_id": null,
      "performance_status": "viral",
      "performance_notes": "完播率42%，评论都在问报价",
      "account_name": "商业财经母库",
      "account_platform": "抖音",
      "account_category": "商业财经",
      "title": "同样一斤冻品，报价差2元，到底是供应商赚多了，还是你买错了规格？",
      "strategy_type": "抽结构换内容",
      "hook": "拿着两张冻品报价单啪一声拍在案板上...",
      "outline": ["1. 开篇反差...", "2. 拆解3个隐藏规格...", "3. 评论区领对账单"],
      "why_it_works": "借鉴对标高赞算账结构，命中中小餐饮采购暗坑痛点",
      "ref_notes": [{"note_id": "...", "blogger_name": "小A学财经", "viral_ratio": 2.4}],
      "material_checks": {
        "has_all_core_materials": true,
        "transcripts_ready": 1,
        "transcripts_total": 1,
        "missing_items": [],
        "ai_missing_materials": []
      },
      "status": "saved",
      "script_count": 2,
      "scripts": [
        {
          "id": 15,
          "claimer_name": "餐饮老林主号",
          "angle_hint": "餐饮防坑算账视角",
          "voice_blogger_id": 1,
          "voice_blogger_name": "小A学财经",
          "persona_override": "自称老林，结尾引导扣对账单",
          "script_revision": 1,
          "script_content": "..."
        }
      ],
      "created_at": "2026-11-25 09:15:00",
      "prompt_pack_url": "/api/my-accounts/topics/108/prompt-pack",
      "prompt_pack_markdown": "# 🎬 爆款二创/创作完整提示词包：...",
      "prompt_pack_char_count": 7150
    }
  ]
}
```

### 13. 中央选题库、可插拔模式与对标口吻源 (Voice Bloggers)
* **动态获取内容模式列表**：`GET /api/my-accounts/modes`（自动扫描 `skills/account-architect/archetypes/*.md`，当前预置 4 大主力模式 + 通用兜底：`product_review` 种草带货/测评避坑、`insight_talk` 认知口播/人物历史、`knowledge_private` 工具测评/实操攻略、`drama_ad` 情感故事/剧情商单、`general` 通用扩展；新增 `.md` 模板即插即用）
* **获取已蒸馏对标口吻源列表**：`GET /api/my-accounts/voice-bloggers`
  - 返回全部对标博主及其 `has_skill_md`、`skill_file_path`、`valid_transcript_count`，供成稿工坊按选定博主的真实语感与完整 `SKILL.md` 第 3 章开头/骨架写稿（优先排序含 `SKILL.md` 与高有效逐字稿博主）。
* **获取单博主标准 SKILL.md（对标模式 A / 诊断模式 B）**：`GET /api/bloggers/{name}/skill_md?mode=A`
  - 主数据源为 SQLite `blogger_distilled`，自动兜底规范目录 `output/bloggers/{id}_{safe_name}/` 与历史目录并自动回填。
* **选题库列表与管理**：
  - `GET /api/my-accounts`（含 `account_mode`、`positioning`、方向红线、`ref_bloggers_detail`、`topic_counts` 含 `viral` 计数）
  - `POST /api/my-accounts` / `PUT /api/my-accounts/{account_id}` / `DELETE /api/my-accounts/{account_id}`

### 14. 兼容接口：AI 推演/多对标反推画像
* **HTTP 方法**：`POST`
* **接口路径**：`/api/my-accounts/ai-draft-profile`
* **说明**：保留对历史客户端的兼容，支持通过 `ref_bloggers` 或 `seed_idea` 调用 CLI 智能体反推结构化字段。日常极简流程直接在中央选题库填写 1 行 `positioning` 方向补充即可。

### 15. 选题生成、1选题→N多版本精写成稿与爆款延伸裂变
* **查询单库选题池**：`GET /api/my-accounts/{account_id}/topics?status=pending`（`status` 支持 `pending` / `saved` / `viral` / `ignored` / `all`）
* **生成选题（近 7 天全量 AI 摘要 + 5 闸门淘汰）**：`POST /api/my-accounts/{account_id}/topics/generate`
  - Body：`{ "count": 4, "days": 7, "use_hotspots": true, "focus_hint": "", "engine": "cli" }`
  - `days` 默认 `7`（取近 7 天全量对标笔记；`0` 表示不限天数取历史代表作）。对标内容仅注入完整 AI 摘要 (`summary` / 清洗后 `cleaned_summary`)，不传原始口播逐字稿；若该笔记尚无摘要则仅提供标题与互动/热评线索。CLI 内部按 `topic_selection_rubric.md` 先拟 2 倍候选并经 5 闸门淘汰后返回最优结果。
* **对选定选题新建版本或修订指定成稿**：`POST /api/my-accounts/topics/{topic_id}/produce-script`
  - Body：
    ```json
    {
      "engine": "cli",
      "script_id": null,
      "claimer_name": "主号",
      "angle_hint": "加盟防坑算账视角",
      "voice_blogger_id": 1,
      "persona_override": "自称老林，结尾引导评论区领工具清单",
      "revision_feedback": "可选修改意见",
      "ad_product_hint": "可选指定商单产品"
    }
    ```
  - `script_id` 为 `null` 时新建独立成稿版本写入 `topic_scripts`（同一选题可由不同账号/不同角度各自领用写成稿互不覆盖）；传入具体 `script_id` 时在该版本基础上带意见多轮重写。
  - `voice_blogger_id`：`0` 表示自然真人口吻；传入具体博主 ID 时，读取该博主的 `SKILL.md` 与 Top 2 真实口播逐字稿作语感锚点，并严格按 `persona_override` 进行防克隆身份与收口替换。
* **查询单条选题全部成稿版本与当前成稿**：`GET /api/my-accounts/topics/{topic_id}/script`（返回 `scripts[]`、`script_count`、`performance_status`、`performance_notes`）
* **删除单个成稿版本**：`DELETE /api/my-accounts/scripts/{script_id}`（删除后自动将最新剩余版本同步回主表）
* **更新选题领用状态**：`PATCH /api/my-accounts/topics/{topic_id}/status`（`pending` / `saved` / `ignored`）
* **记录发后效果反馈**：`PATCH /api/my-accounts/topics/{topic_id}/feedback`
  - Body：`{ "performance_status": "viral", "performance_notes": "完播率42%，评论催更下篇" }`（状态支持 `normal` / `viral` / `flop`）
* **🔥 爆款延伸裂变（Mode C `viral_extension`）**：`POST /api/my-accounts/topics/{topic_id}/extend`
  - Body：`{ "count": 3, "extension_hint": "换打工人视角或深挖评论区争议", "engine": "cli" }`
  - 基于已验证爆款的母选题衍生产出 `2~5` 条子选题，自动写入 `parent_topic_id = topic_id`、`strategy_type = "爆款延伸"`。
* **获取单条选题原始创作提示词包**：`GET /api/my-accounts/topics/{topic_id}/prompt-pack`

### 16. 全链路任务运行日志与 CLI 默认模型配置
* **查询统一任务运行日志列表**：`GET /api/task-runs`
  - Query 参数：`category` (`all` / `ai_gen` / `distill` / `crawl`)、`status`、`only_failed` (`bool`)、`q` (关键词搜索)、`limit` (`1~200`)
  - 返回：`runs[]`（含 `task_type`、`task_label`、`target_name`、`engine`、`model_name`、`status`、`duration_ms`、`summary`、`error_msg`、`created_at`）、`running_tasks[]`、`counts` (`{all, ai_gen, distill, crawl}`)
* **查询单条任务详情与日志正文**：`GET /api/task-runs/{task_id}?full=false`
  - 返回完整结构化字段（含 `input_data`、`output_data`、`current_step`、`screenshots`、`log_text`、`log_size`）
* **中止进行中或排队任务**：`POST /api/task-runs/{task_id}/cancel`
* **清理已结束历史任务**：`POST /api/task-runs/clear`
* **读取/切换 CLI 默认模型列表**：`GET /api/auth/cli/models?provider=google|openai`（真实调用 `agy models` 或 OpenAI `/models`），通过 `POST /api/settings` 保存 `cli_provider` (`auto` / `agy` / `codex`)、`google_model`、`openai_model`（部分字段更新不会清空未提交字段）。

### 17. X (Twitter) List 海外情报监控（纯 HTTP 协议引擎）
本模块默认采用 **纯 HTTP 协议** 直调 X GraphQL (`ListLatestTweetsTimeline`)，复用系统全局 `proxy_url`，仅需 `auth_token` + `ct0` 两个 Cookie 即可自动游标翻页采集（免开浏览器、兼容 Windows 与 Docker），单 List 上限自动保留最新 1000 条（保护已标星/已转素材推文）。

* **获取监控 List 列表与总览状态**：`GET /api/x-lists`
  - 返回：`lists[]`（含推文数、高信号数、上次同步状态）、`stats`（总推文数 / 高收藏干货 / 小号黑马 / 已标星）、`auth`（脱敏凭证状态）、`proxy_configured`、`schedule`、`sync_state`。
* **新增 / 修改 / 删除监控 List**：
  - `POST /api/x-lists` — Body：`{ "url": "https://x.com/i/lists/1831323011984834737", "name": "海外 AI 工作流" }`（支持直接传数字 ID）
  - `PUT /api/x-lists/{list_id}` — Body：`{ "name": "...", "enabled": true }`
  - `DELETE /api/x-lists/{list_id}`
* **凭证管理（双模式：手动粘贴 或 浏览器登录自动提取）**：
  - `GET /api/x-lists/auth/status` — 检查 `auth_token` / `ct0` 是否就绪及代理配置
  - `POST /api/x-lists/auth/credentials` — Body：`{ "auth_token": "...", "ct0": "..." }`（手动保存协议凭证，免开浏览器）
  - `POST /api/x-lists/auth/open-browser` / `POST /api/x-lists/auth/close-browser` — 可选打开本地或 Docker noVNC 浏览器登录 X 并自动提取 `auth_token` + `ct0`
* **协议与定时调度配置**：
  - `GET /api/x-lists/schedule`
  - `PUT /api/x-lists/schedule`
    ```json
    {
      "x_list_sync_enabled": true,
      "x_list_schedule_mode": "daily_times",
      "x_list_daily_times": ["08:30", "14:00", "21:00"],
      "x_list_interval_hours": 4,
      "x_list_stop_after_existing": 15,
      "x_list_query_id": "UMc_lPEeKz_WiKSY8ZT7yw",
      "x_list_page_count_min": 2,
      "x_list_page_count_max": 4
    }
    ```
* **触发同步采集（异步写入 `task_runs`）**：
  - `POST /api/x-lists/{list_id}/sync` — 同步单个 List
  - `POST /api/x-lists/sync-all` — 依次同步所有已启用 List
* **多维查询推文池**：`GET /api/x-lists/tweets`
  - Query 参数：`list_id`、`signal` (`all` / `dry_goods` / `dark_horse` / `signal_any`)、`lang` (`all` / `en` / `zh` / `ja`)、`hide_retweets` (`true` / `false`)、`status` (`active` / `starred` / `used` / `ignored` / `all`)、`days` (`1`/`3`/`7`/`30`/`0`)、`sort` (`published_at` / `bookmark_ratio` / `viral_ratio` / `bookmarks` / `views`)、`q`、`page`、`page_size`
* **推文状态标记、翻译、媒体代理与素材库联动**：
  - `GET /api/x-lists/tweets` — 新增 `ai_category` (`all` / `recommended` / `skill` / `tutorial` / `business` / `trend` / `unclassified`) 筛选参数
  - `POST /api/x-lists/tweets/ai-classify` — Body：`{ "list_id": "all", "days": 7, "signal": "signal_any", "limit": 20, "force": false }`，批量 AI 分类打标并生成中文一句话爆点摘要（写入 `x_tweets.ai_category` / `ai_summary`）
  - **与「选题与成稿库」联动**：`POST/PUT /api/my-accounts` 支持传 `ref_x_lists: ["1831323011984834737"]`，生成选题时自动注入所绑 X List 的近期高信号推文（支持纯 X 源或与国内对标跨界融合，导出提示词包自动带入原推正文与中文译文）
  - `PATCH /api/x-lists/tweets/{tweet_id}/status` — Body：`{ "status": "starred" }`（`unread` / `starred` / `used` / `ignored`）
  - `POST /api/x-lists/tweets/{tweet_id}/translate` — 单条免费直译并永久缓存至 `x_tweets.text_zh`
  - `POST /api/x-lists/tweets/translate-batch` — Body：`{ "tweet_ids": ["..."] }`（单批最多 25 条）
  - `POST /api/x-lists/tweets/{tweet_id}/to-material` — 一键转入「故事框架与素材」库（`story_materials`，自动附带中文译文与媒体链接，幂等防重）
  - `GET /api/x-lists/media-proxy?url=...` — 同源代理加载 `*.twimg.com` 图片与视频（复用 `proxy_url`，支持视频 `Range` 分段拖动）

---

> [!TIP]
> **自动化集成与智能体配合指引**：如果您在 Codex / CLI 中调度本系统的 AI 智能体，标准执行逻辑为：
> 1. **获取任务底稿**：直接通过 `GET /api/distill/pending_tasks/{blogger}/content` 接口从后台拉取底稿内容，无需进行本地底稿文件检测。
> 2. **AI 分析与本地落盘**：加载底稿后，AI 智能体启动深度推理并生成 HTML 报告与 `SKILL.md`（已全面停用 `SOUL.md`），写入 `output/bloggers/{id}_{safe_name}/` 规范目录。
> 3. **结果回传与同步**：调用 `POST /api/distill/upload` 将 HTML 报告与 `SKILL.md` 回传后端，后端自动存入 SQLite `blogger_distilled` 主库并同步物理文件，确保 Web 看板实时可用。
