# 博主蒸馏器 · 系统对外与工作台 API 文档

本文档由 `api_docs_catalog.py` 单一数据源生成，覆盖每日精选早报、可插拔赛道、素材工坊、中央选题库、X 海外情报、对标博主、核心蒸馏流、全网热点与任务运维全部最新接口。

默认服务调用地址（Base URL）：`http://192.168.110.30:8899`

---

## 1. 基础信息与响应规范

当前服务地址 `http://192.168.110.30:8899` · 数据格式 `application/json` · 字符编码 `UTF-8`

> [!TIP]
> 本系统当前主要服务于局域网 / 本机 Docker 与 DSH Desktop 客户端联调，所有 `/api/*` 接口默认免额外 Token 鉴权，直接请求即可。

### 全局约定一览

| 约定项 | 取值 / 格式 | 说明 |
|---|---|---|
| 服务基准地址 | http://192.168.110.30:8899 | Web 看板读取当前访问域名，外部默认 http://192.168.110.30:8899 |
| 请求头 | Content-Type: application/json | POST / PUT / PATCH 提交 JSON 时需携带 |
| 标准成功包装 | {"status": "success", "data": ...} | 模块路由（早报 / 赛道 / 素材工坊 / X 情报 / 任务日志）统一返回此包装 |
| 直出业务结构 | [...] 或 {"items": [...], "total": N} | 对标大盘、思维模型及部分兼容接口直接返回数组或对象 |
| 错误响应格式 | {"detail": "错误原因说明"} | HTTP 400 / 404 / 422 / 500 均返回 FastAPI 标准 detail 描述 |
| 异步任务模式 | job_id + /api/story-studio/jobs/{job_id} | 视频拉片、蒸馏、热点同步等耗时任务异步返回任务 ID 并写入 task_runs |

### 看板概览与通用返回格式

* **HTTP 方法**：`GET`
* **接口路径**：`/api/dashboard`
* **接口说明**：快速探测服务存活状态并获取首页核心统计数字（框架数、博主数、已探索赛道数、今日热词数）。

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/dashboard"
```

**响应格式：**
```json
{
  "total_bloggers": 3,
  "total_notes": 163,
  "total_knowledge": 41,
  "total_niches": 5,
  "today_hotspots": 1730
}
```

- 标准模块成功响应示例：`{"status": "success", "data": {...}}`
- 标准错误响应示例（HTTP 400/404）：`{"detail": "请先在「选题与成稿库」新建至少 1 个选题池"}`

---

## 2. 每日精选早报与双轨推荐

按内容赛道彻底隔离的「故事拉片轨 / 口播快车道」每日精选早报、动态调权配置、一键送选题库与智能体拆解入库。

> [!TIP]
> 故事轨（`track=story`）主池锁近 7 天且跨天不冷却，常青老爆款独立隔离；口播轨（`track=talk`）支持直接点击「送进选题库」或轻量存弹药（`detail_only`）。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/recommendations/briefing/all` | 一次读取全部已启用赛道早报、domains_meta、1+4 焦点 Bento 与待补全赛道清单 |
| `GET` | `/api/recommendations/briefing` | 获取或按需生成指定日期与赛道的早报快照（支持 story_window_days） |
| `POST` | `/api/recommendations/briefing/regenerate` | 强制重刷指定日期与赛道的早报（清该赛道当期已跳过/星标状态） |
| `POST` | `/api/recommendations/briefing/state` | 原地标记早报卡片状态：pending / starred / done / skipped |
| `POST` | `/api/recommendations/send-to-topic` | 口播快车道一键送进「中央选题与成稿库」，立即可套博主口吻写终稿 |
| `GET` | `/api/recommendations/binding-options` | 获取可手动绑定的对标博主、X List 与默认送稿选题池下拉选项 |
| `POST` | `/api/recommendations/reclassify-cache` | 按需清除近 N 天未锁定 AI 判类缓存，供新增/修改赛道后重新分流 |
| `GET` | `/api/recommendations/feed` | 底层双源（对标 / X 情报）加权与指数时间衰减推荐流（全网热点仅作选题参考） |
| `GET` | `/api/recommendations/config` | 读取全局及按赛道隔离的权重、绑定源与 L1/L2 自动拆解配额 |
| `PUT` | `/api/recommendations/config` | 保存单赛道绑定源、权重与开关（自动同步 story_domains 启用状态） |
| `POST` | `/api/recommendations/ingest` | 单条一键拆母题（text_split）、轻量存弹药（detail_only）或视频拉片（video_extract） |
| `POST` | `/api/recommendations/auto-run` | 手动触发一轮受每日配额保护的全赛道自动拆解/拉片巡检 |

### 全赛道早报总览（XiaoHu 布局核心接口）

* **HTTP 方法**：`GET`
* **接口路径**：`/api/recommendations/briefing/all`
* **接口说明**：一次拉取当天或指定往期所有已启用赛道的早报缓存，返回动态排序顺序 `domains_order`、赛道元数据 `domains_meta`（含 `track` 与 `accent_color`）及顶部 1+4 焦点精选 `hero_items`。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `date` | Query | `string` | 否 | 目标期数日期 `YYYY-MM-DD`，留空默认今天 |
| `story_window_days` | Query | `integer` | 否 | 故事轨近 N 天滚动窗口（0~90），0 表示沿用类目配置 |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/recommendations/briefing/all?story_window_days=7"
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "brief_date": "2026-12-17",
    "is_today": true,
    "issue_no": 7,
    "domains_order": ["story", "knowledge", "business", "commentary"],
    "domains_meta": {
      "story": {
        "id": "story",
        "name": "故事剧情",
        "description": "情感、家庭、婆媳...",
        "track": "story",
        "accent_color": "#9E3B2B",
        "sort_order": 10,
        "enabled": true,
        "is_builtin": true
      }
    },
    "domain_counts": {"story": 1, "knowledge": 11, "business": 9, "commentary": 10},
    "missing_domains": [],
    "hero_items": [
      {
        "brief_id": "knowledge_actionable_details_C1",
        "domain": "knowledge",
        "title": "让 Agent 在画布上实时画稿，出来就是真 HTML",
        "before_text": "设计师画完再交工程师改代码",
        "after_text": "直接向 Agent 要稿，画布实时出图并可点评微调",
        "source": {"item_key": "x:123", "media_url": "/api/x-lists/media-proxy?url=...", "has_transcript": false}
      }
    ],
    "domains": {
      "story": {
        "track": "story",
        "window_days": 7,
        "cooled_out_count": 0,
        "benchmark_cases": [],
        "actionable_details": [],
        "evergreen_stories": [],
        "motif_groups": []
      }
    }
  }
}
```

- 若 `missing_domains` 非空且 `is_today=true`，前端会对缺失赛道并发补调 `GET /api/recommendations/briefing?domain={dom}` 完成冷启动生成。
- 所有通过「管理赛道」新建的自定义赛道都会自动出现在 `domains_order` 与 `domains_meta` 中，无需改接口。

### 早报 / 热点 / X 情报一键送进中央选题库

* **HTTP 方法**：`POST`
* **接口路径**：`/api/recommendations/send-to-topic`
* **接口说明**：将口播快车道高信号条目直接写入 `my_account_topics`，自动装配 `editorial_brief_json` 6 维卡、大纲与完整原推/正文 `ref_notes`，同时将原早报卡片标记为 `done`。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `account_id` | Body | `integer` | 否 | 目标选题池 ID；传 0 时按赛道默认绑定选题池或最近活跃池兜底 |
| `title` | Body | `string` | 是 | 选题标题（自动截断至 120 字） |
| `before_text` | Body | `string` | 否 | 以前/原痛点，自动写入 editorial_brief.pain_point |
| `after_text` | Body | `string` | 否 | 这样/新解法，自动写入 editorial_brief.solution_value |
| `source_type` | Body | `string` | 否 | 来源类型：`note` | `benchmark` | `x` | `trend` |
| `item_id` | Body | `string` | 否 | 原数据库主键（note id / tweet_id / trend id） |
| `domain` | Body | `string` | 否 | 所属赛道 ID（如 `knowledge`、`business`） |
| `brief_date` | Body | `string` | 否 | 若从早报卡片发起，传入日期与 `brief_item_id` 可同步更新卡片状态 |

**请求示例：**
```json
{
  "account_id": 0,
  "title": "不会写代码也能改专属小工具？直接抄现成改款",
  "before_text": "每天被重复表格拖累，完全不会写代码",
  "after_text": "搜开源现成小工具，用一句话让 AI 改出你要的模板",
  "why_today": "X 热议收藏比 4.2%",
  "source_type": "x",
  "item_id": "18991234567890",
  "domain": "knowledge",
  "brief_date": "2026-12-17",
  "brief_item_id": "knowledge_actionable_details_C2"
}
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "topic_id": 142,
    "account_id": 5,
    "account_name": "AI 认知实操主号",
    "title": "不会写代码也能改专属小工具？直接抄现成改款"
  }
}
```

### 保存单赛道绑定数据源与推荐参数

* **HTTP 方法**：`PUT`
* **接口路径**：`/api/recommendations/config`
* **接口说明**：支持传 `{domain, domain_config}` 做单赛道局部更新，也支持附带 `auto_engine` / `auto_model` 全局调度引擎。绑定的对标博主与 X List 在筛选时将强制锁类（`domain_locked=true`），不走 AI 乱猜。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `domain` | Body | `string` | 否 | 目标赛道 ID（如 `story` / `knowledge` / `custom_xxx`） |
| `domain_config` | Body | `object` | 否 | 含 `enabled`, `bound_blogger_ids`, `bound_x_list_ids`, `default_topic_account_id`, 三源权重, `freshness_days`, `half_life_days` 等 |
| `auto_engine` | Body | `string` | 否 | 全局执行 AI 引擎（`auto` / `agy` / `codex` / `openai`） |
| `auto_model` | Body | `string` | 否 | 全局默认指定模型名，留空使用引擎默认 |

**请求示例：**
```json
{
  "domain": "story",
  "domain_config": {
    "enabled": true,
    "weight_benchmark": 70,
    "weight_trending": 20,
    "weight_x": 10,
    "freshness_days": 7,
    "half_life_days": 7,
    "bound_blogger_ids": [1, 3],
    "bound_x_list_ids": [],
    "default_topic_account_id": 0
  }
}
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "auto_engine": "auto",
    "focus_domains": ["story", "business", "knowledge", "commentary"],
    "domain_configs": {
      "story": {"enabled": true, "freshness_days": 7, "bound_blogger_ids": [1, 3]}
    }
  }
}
```

### 单条情报拆母题 / 存弹药 / 视频抽帧拉片

* **HTTP 方法**：`POST`
* **接口路径**：`/api/recommendations/ingest`
* **接口说明**：针对单条对标作品、热点或 X 推文执行结构化入库。`text_split` 走守门判断 + 脱壳母题与细节；`detail_only` 直接单轮提炼硬数字/步骤存入弹药库；`video_extract` 异步拉起视频抽帧拉片任务。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `item_type` | Body | `string` | 是 | 条目类型：`note` | `benchmark` | `trend` | `x` |
| `item_id` | Body | `string` | 是 | 对应数据库主键 ID |
| `action` | Body | `string` | 否 | 处理动作：`text_split`（默认） | `detail_only` | `video_extract` |
| `domain` | Body | `string` | 否 | 目标赛道 ID 或 `auto` |

**请求示例：**
```json
{
  "item_type": "x",
  "item_id": "18991234567890",
  "action": "detail_only",
  "domain": "knowledge"
}
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "status": "success",
    "mode": "text_split",
    "decision": "detail_only",
    "motif": null,
    "details": [{"id": 88, "title": "3步提示词自动排版参数"}],
    "details_count": 1
  }
}
```

- 当 `action="video_extract"` 时立即返回异步任务号：`{"mode": "video_extract", "job_id": "..."}`，可通过 `GET /api/story-studio/jobs/{job_id}` 查进度。

### 按需清理 AI 自动判类缓存（重分流用）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/recommendations/reclassify-cache`
* **接口说明**：新增自定义赛道或调整归类标准后，调用此接口清理最近 N 天未手动锁定的 `content_domain_cache` 记录，下一次刷新早报时将按最新赛道重新归类。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `days` | Body | `integer` | 否 | 清理最近多少天（0~365，默认 7；传 0 清空全部缓存） |
| `domain` | Body | `string` | 否 | 可选，仅清理原本被判为指定赛道 ID 的缓存 |

**请求示例：**
```json
{"days": 7, "domain": ""}
```

**响应格式：**
```json
{"status": "success", "data": {"cleared": 42, "days": 7, "domain": ""}}
```

---

## 3. 可插拔赛道与素材工坊

可插拔赛道（`story_domains`）增删改排序、脚本母本库（跨账号数/胜率统计、二创改法对比、批量扫描归档、手动合并）、爆款拉片（含前 3 秒钩子 / IP 梗 / 核心套路）、母题/细节管理与融合改编。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/story-studio/domains` | 获取已启用或全部可插拔赛道（?include_disabled=true），含 track 与 accent_color |
| `POST` | `/api/story-studio/domains` | 新增自定义赛道；id 留空时自动分配 custom_* 并继承对应轨道 Schema |
| `PUT` | `/api/story-studio/domains/{domain_id}` | 编辑赛道名称、归类导语、track 轨道、色标、排序与启停开关 |
| `DELETE` | `/api/story-studio/domains/{domain_id}` | 删除自定义赛道（?migrate_to=story 将名下历史素材与框架无损迁移） |
| `POST` | `/api/story-studio/domains/reset-builtins` | 恢复 4 个内置赛道默认预设，保留自定义赛道 |
| `GET` | `/api/story-studio/engines` | 列出当前可用执行引擎（agy / codex / openai）与可用模型清单 |
| `GET` | `/api/story-studio/summary` | 获取框架数、母题/素材数、改编剧本数与分赛道计数 |
| `GET` | `/api/story-studio/jobs/{job_id}` | 轮询拉片/AI 拆解/融合生稿等异步任务实时状态与结果 |
| `GET` | `/api/story-studio/benchmark-works` | 读取可直拆的对标爆款视频作品列表（按博主/天数/已拉片筛选） |
| `POST` | `/api/story-studio/extract-note` | 一键对数据库中指定对标视频执行抽帧拼图识图拉片并拆解母题 |
| `GET` | `/api/story-studio/frameworks` | 按赛道 / 胜率排序(?sort=win_rate&min_accounts=2) / note_id / 待核筛选母本列表 |
| `GET` | `/api/story-studio/frameworks/{fw_id}` | 获取单条母本完整拉片报告、结构化元素与跨账号变体对照表 |
| `GET` | `/api/story-studio/frameworks/{fw_id}/variants` | 单独查询某脚本母本下的各账号实拍变体、胜率与二创改法 |
| `POST` | `/api/story-studio/frameworks/scan-notes` | 异步批量扫描未归档对标作品（纯文本抽节拍），自动归并/新建母本 |
| `PATCH` | `/api/story-studio/framework-variants/{variant_id}` | 人工审核变体：confirm（确认同本）/ split_new（拆成新母本）/ remove |
| `POST` | `/api/story-studio/frameworks/merge` | 手动合并两个母本（迁移去重变体并补全拉片报告） |
| `GET` | `/api/story-studio/materials` | 查询母题（motif）/ 细节（detail）/ 种子（seed）素材库 |
| `POST` | `/api/story-studio/materials/ai-organize` | 对原始文本做 AI 脱壳拆母题与细节，并可自动关联挂入相似母题下 |
| `POST` | `/api/story-studio/fusions/outline` | 选定框架 + 多个母题/细节零件生成槽位填充大纲与融合剧本草稿 |
| `POST` | `/api/story-studio/fusions/{fusion_id}/script` | 基于大纲生成纯对白 / AI 漫剧分镜 / 口播干货逐字稿 |

### 新增与编辑可插拔内容赛道

* **HTTP 方法**：`POST`
* **接口路径**：`/api/story-studio/domains`
* **接口说明**：新建自定义赛道并同步写入 `recommendation_config`。`track` 决定工作流模板：`story` 走近 7 天滚动池+抽帧拉片+母题聚类；`talk` 走口播快车道+「以前→这样」对比+一键送选题。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `id` | Body | `string` | 否 | 英文标识；新建留空自动生成 `custom_<6位hex>` |
| `name` | Body | `string` | 是 | 中文展示名称（如 `带货短剧`、`AI 实战`） |
| `description` | Body | `string` | 否 | 一句话归类标准 & 板块左侧导语（直接注入 AI 判类 Prompt） |
| `track` | Body | `string` | 否 | 工作流轨道：`story`（故事拉片轨）| `talk`（口播快车道，默认） |
| `accent_color` | Body | `string` | 否 | 十六进制杂志色标（如 `#7E3F6B`），留空按轨道赋默认色 |
| `sort_order` | Body | `integer` | 否 | 排序值，越小越靠前 |
| `enabled` | Body | `boolean` | 否 | 是否启用（默认 `true`） |

**请求示例：**
```json
{
  "id": "",
  "name": "带货短剧",
  "description": "婆媳/家居/情绪反转切入日用百货种草的剧情短片",
  "track": "story",
  "accent_color": "#7E3F6B",
  "enabled": true
}
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "id": "custom_a1b2c3",
    "name": "带货短剧",
    "description": "婆媳/家居/情绪反转切入日用百货种草的剧情短片",
    "sort_order": 50,
    "enabled": true,
    "is_builtin": false,
    "track": "story",
    "accent_color": "#7E3F6B",
    "drive_label": "主打情绪",
    "drive_tags": ["解气打脸", "看哭破防", "气人憋屈", "搞笑反转"]
  }
}
```

- 编辑已有赛道使用 `PUT /api/story-studio/domains/{domain_id}`（仅传变更字段也会保留原有 `track` 与 `element_schema`）。
- 删除自定义赛道使用 `DELETE /api/story-studio/domains/{domain_id}?migrate_to=story`；内置 4 大类受保护禁止删除，仅支持 `enabled: false` 停用。

### 对标作品抽帧拉片 + 自动连拆母题

* **HTTP 方法**：`POST`
* **接口路径**：`/api/story-studio/extract-note`
* **接口说明**：异步下载对标视频（每秒 1 帧抽取、6 张拼图），交由多模态引擎还原逐镜与文字外细节并提炼变量槽框架，完成后自动拆分母题与细节。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `note_id` | Body | `string` | 是 | `blogger_notes.id` |
| `domain` | Body | `string` | 否 | 目标赛道 ID 或 `auto` |
| `engine` | Body | `string` | 否 | `auto` | `agy` | `codex` | `openai` |
| `auto_save` | Body | `boolean` | 否 | 是否自动保存至爆款框架库（默认 `true`） |
| `auto_split_materials` | Body | `boolean` | 否 | 拉片后是否自动连拆母题与细节（默认 `true`） |

**请求示例：**
```json
{"note_id": "6912345678", "domain": "story", "engine": "auto", "auto_save": true, "auto_split_materials": true}
```

**响应格式：**
```json
{"status": "success", "job_id": "extract_9f8e7d6c", "engine": "agy"}
```

### 获取拉片结果与结构化元素（前 3 秒钩子 / IP 梗 / 核心套路）

* **HTTP 方法**：`GET`
* **接口路径**：`/api/story-studio/frameworks/{fw_id}`
* **接口说明**：按框架 ID 获取单条完整拉片结果（`GET /api/story-studio/frameworks/{fw_id}`），或通过 `GET /api/story-studio/frameworks?source_note_id={note_id}&include_forensic=false` 按对标视频 ID 精准检索结构化拆解字段。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `fw_id` | Path | `integer` | 单条查询是 | 框架主键 ID（如 `11`） |
| `source_note_id` | Query | `string` | 否 | 列表接口可传对标视频 `blogger_notes.id` 精准过滤 |
| `include_forensic` | Query | `boolean` | 否 | 列表接口传 `false` 可略过体积较大的逐秒 `forensic_data`，保留核心结构字段 |
| `sort / min_accounts` | Query | `string / int` | 否 | `sort=win_rate|accounts|usage|updated`，`min_accounts=2` 可直接筛出 ≥2 个不同账号拍过的高胜率母本 |
| `only_pending` | Query | `boolean` | 否 | 设为 `true` 仅列出存在疑似待审核变体的母本 |
| `domain / q` | Query | `string` | 否 | 按赛道过滤或搜索标题 / 套路 / 前3秒钩子 / 用到的 IP 与热梗 |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/story-studio/frameworks?sort=win_rate&min_accounts=2&include_forensic=false"
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "id": 11,
    "title": "重要场合亲人被嫌寒酸，主角当众护短打脸",
    "domain": "story",
    "drive_tag": "解气打脸",
    "source_note_id": "7702422092326636834",
    "core_engine": "先让势利眼当众踩人让观众气炸，再让主角反手护短把对方脸打肿",
    "emotion_arc": "看不过眼生气 → 替弱者憋屈 → 一句话翻盘解气 → 最后看哭",
    "hook_3s": {
      "hook_type": "冲突前置",
      "conflict_or_curiosity": "成人礼红毯上，体面家长指着穿旧棉袄的妈妈嘲笑她像保姆",
      "visual_hook": "光鲜礼服人群中孤零零站着穿起球旧棉袄的母亲特写",
      "opening_line": "这谁家保姆啊，穿成这样别站红毯上丢人"
    },
    "ip_memes": {
      "ips": [],
      "memes": ["成人礼背母走红毯"],
      "adaptation_way": "借真实社会新闻热点反转，把路人嫌贫爱富拍成当众护短名场面"
    },
    "slots": [{"slot_name": "槽1：...", "abstract_structure": "...", "original_example": "...", "visual_notes": "..."}],
    "has_forensic": true,
    "forensic_data": {"报告": {}, "视频分析": {}, "故事还原": "...", "时间线": [], "关系图谱": {}}
  }
}
```

- 列表接口 `GET /api/story-studio/frameworks` 返回数组 `[...]`（每项含 `stats: {account_count, variant_count, pending_count, win_rate, avg_viral_multiple}`）；单条详情接口 `GET /api/story-studio/frameworks/{fw_id}` 返回 `{"status": "success", "data": {..., "variants": [...]}}`。

### 批量扫描对标作品归档母本（纯文本低成本）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/story-studio/frameworks/scan-notes`
* **接口说明**：异步扫描近期高赞且尚未在 `framework_variants` 登记的对标作品，先用纯文本 LLM 抽成 3~5 步节拍骨架，再按「核心反转一致 + ≥70% 节拍一致」严判同本（≥85 自动归并、`60~84` 标 pending 待核、`<60` 建新母本）。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `domain` | Body | `string` | 否 | 默认归类赛道（默认 `story`） |
| `days` | Body | `integer` | 否 | 回看近 N 天作品（默认 `30`，`0` 不限） |
| `min_viral_multiple` | Body | `number` | 否 | 最低黑马倍率阈值（默认 `1.2`） |
| `limit` | Body | `integer` | 否 | 本批最多扫描条数（1~50，默认 `20`） |

**请求示例：**
```json
{"domain": "story", "days": 30, "min_viral_multiple": 1.2, "limit": 20, "engine": "auto"}
```

**响应格式：**
```json
{"status": "success", "job_id": "scan_a1b2c3d4e5", "engine": "agy"}
```

- 随后可轮询 `GET /api/story-studio/jobs/{job_id}`，也可调用 `PATCH /api/story-studio/framework-variants/{variant_id}`（`{"action": "confirm" | "split_new" | "remove"}`）或 `POST /api/story-studio/frameworks/merge` 做人工微调。

### AI 拆解文本为母题与细节弹药

* **HTTP 方法**：`POST`
* **接口路径**：`/api/story-studio/materials/ai-organize`
* **接口说明**：支持双模式：`split_motif_details` 走守门筛选并脱壳为 1 条母题（`motif`）+ N 条可替换细节（`detail`）；`detail_only` 仅单轮提取实操步骤/账本数字/金句作为弹药。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `raw_text` | Body | `string` | 是 | 待拆解的原始文本、逐字稿或案例正文 |
| `domain` | Body | `string` | 否 | 目标赛道 ID（默认 `story`） |
| `mode` | Body | `string` | 否 | `split_motif_details` | `detail_only` |
| `auto_save` | Body | `boolean` | 否 | 是否直接落库 `story_materials`（默认 `true`） |

**请求示例：**
```json
{"raw_text": "...", "domain": "knowledge", "mode": "detail_only", "auto_save": true}
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "decision": "detail_only",
    "motif": null,
    "details": [
      {"id": 102, "title": "先给2个反例再给目标的提示词模板", "asset_kind": "detail"}
    ]
  }
}
```

---

## 4. 中央选题库与多版本成稿（DSH 对接）

按内容模式建选题池、AI 5 闸门批量出题、1 题领用生成 N 个独立博主口吻终稿（自动召回弹药库参考）及爆款延伸裂变。

> [!TIP]
> DSH Desktop 推荐调用闭环：1) 每日拉取 `GET /api/my-accounts/topics/feed?days=1&status=pending&include_prompt_pack=true`；2) 缺题调 `POST /api/my-accounts/{account_id}/topics/generate`；3) 消费后回写 `PATCH /api/my-accounts/topics/{topic_id}/status`。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/my-accounts/topics/feed` | 跨账号每日选题聚合总汇（支持内嵌成稿 scripts[] 与 prompt_pack_markdown） |
| `GET` | `/api/my-accounts/modes` | 动态扫描 skills/account-architect/archetypes/*.md 获取可插拔内容模式 |
| `GET` | `/api/my-accounts/voice-bloggers` | 获取已蒸馏对标口吻源列表（含 has_skill_md 与有效逐字稿数量） |
| `GET` | `/api/my-accounts` | 查询全部选题库（含 account_mode、positioning、绑定源及 topic_counts） |
| `POST` | `/api/my-accounts` | 新建选题库（支持 ref_bloggers 与 ref_x_lists 双源绑定） |
| `PUT` | `/api/my-accounts/{account_id}` | 修改选题库定位、内容模式、红线或绑定的对标博主/X List |
| `DELETE` | `/api/my-accounts/{account_id}` | 删除指定选题库及其名下选题 |
| `GET` | `/api/my-accounts/{account_id}/topics` | 查询单个选题池的选题列表（?status=pending|saved|viral|ignored|all） |
| `POST` | `/api/my-accounts/{account_id}/topics/generate` | 按近 N 天全量摘要+热榜+X 情报批量生成选题 |
| `POST` | `/api/my-accounts/topics/{topic_id}/produce-script` | 1 选题→N 多版本精写成稿（自动检索弹药库+防克隆身份替换） |
| `GET` | `/api/my-accounts/topics/{topic_id}/script` | 查询某选题全部成稿版本 scripts[] 与发后效果反馈 |
| `DELETE` | `/api/my-accounts/scripts/{script_id}` | 删除单个成稿版本并自动同步最新剩余版本回主表 |
| `PATCH` | `/api/my-accounts/topics/{topic_id}/status` | 更新选题领用状态（pending / saved / ignored） |
| `PATCH` | `/api/my-accounts/topics/{topic_id}/feedback` | 记录发布效果反馈（normal / viral / flop）与复盘笔记 |
| `POST` | `/api/my-accounts/topics/{topic_id}/extend` | 爆款延伸裂变（基于已爆母选题衍生 2~5 条子选题） |
| `GET` | `/api/my-accounts/topics/{topic_id}/prompt-pack` | 导出单条选题完整可粘贴 Markdown 提示词包 |

### 跨账号每日选题聚合总汇

* **HTTP 方法**：`GET`
* **接口路径**：`/api/my-accounts/topics/feed`
* **接口说明**：一次拉取全库或指定筛选条件下的最新选题，支持直接附带多版本终稿 `scripts[]` 和完整创作提示词包。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `days` | Query | `integer` | 否 | 近 N 天（默认 1；0 表示不限日期） |
| `date` | Query | `string` | 否 | 指定精确日期 `YYYY-MM-DD`（覆盖 days） |
| `status` | Query | `string` | 否 | `all`（默认）| `pending` | `saved` | `viral` | `ignored` |
| `category` | Query | `string` | 否 | 按选题库赛道分类筛选 |
| `platform` | Query | `string` | 否 | 按平台筛选（如 `抖音`、`小红书`） |
| `account_id` | Query | `integer` | 否 | 仅查指定选题库 ID |
| `include_script` | Query | `boolean` | 否 | 是否内嵌 `scripts[]` 多账号/多角度成稿数组 |
| `include_prompt_pack` | Query | `boolean` | 否 | 是否附带完整 `prompt_pack_markdown` |
| `limit` | Query | `integer` | 否 | 返回条数上限（1~200，默认 50） |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/my-accounts/topics/feed?days=1&status=pending&include_script=true"
```

**响应格式：**
```json
{
  "status": "success",
  "total": 1,
  "items": [
    {
      "id": 108,
      "account_id": 5,
      "account_name": "商业财经母库",
      "title": "同样一斤冻品报价差2元，到底是供应商赚多了，还是你买错了规格？",
      "strategy_type": "抽结构换内容",
      "hook": "拿着两张冻品报价单啪一声拍在案板上...",
      "outline": ["1. 开篇反差", "2. 拆解3个隐藏规格", "3. 评论区领对账单"],
      "status": "saved",
      "performance_status": "viral",
      "script_count": 1,
      "scripts": [
        {
          "id": 15,
          "claimer_name": "餐饮老林主号",
          "angle_hint": "餐饮防坑算账视角",
          "voice_blogger_id": 1,
          "script_content": "..."
        }
      ]
    }
  ]
}
```

### 批量生成选题（近 N 天对标 + 热榜 + X 情报）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/my-accounts/{account_id}/topics/generate`
* **接口说明**：读取选题池绑定的对标博主近期摘要、全网热榜与绑定 X List 高信号推文，按 5 闸门筛选准则产出最优选题。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `account_id` | Path | `integer` | 是 | 目标选题库 ID |
| `count` | Body | `integer` | 否 | 产出条数（默认 4） |
| `days` | Body | `integer` | 否 | 回看近 N 天对标笔记（默认 7；0 表示不限天取历史代表作） |
| `use_hotspots` | Body | `boolean` | 否 | 是否融合近期全网热点（默认 `true`） |
| `focus_hint` | Body | `string` | 否 | 本次临时补充方向要求 |
| `engine` | Body | `string` | 否 | 执行引擎（`cli` / `auto` / `agy` / `codex` / `openai`） |

**请求示例：**
```json
{"count": 4, "days": 7, "use_hotspots": true, "focus_hint": "重点结合开源 Agent 新工具", "engine": "auto"}
```

**响应格式：**
```json
{"status": "success", "message": "选题生成任务已启动", "task_id": "topics_gen_..."}
```

### 1 选题→N 多版本口播/图文成稿（含弹药库自动召回）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/my-accounts/topics/{topic_id}/produce-script`
* **接口说明**：为选定选题新增或修订独立成稿版本。后端会自动检索 `story_materials` 弹药库最多 4 条相关细节/金句作为可选参考注入，并读取所选口吻博主的 `SKILL.md`。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `topic_id` | Path | `integer` | 是 | 选题 ID |
| `script_id` | Body | `integer|null` | 否 | `null` 新建独立成稿版本；传整数 ID 则基于该版本按意见修订 |
| `claimer_name` | Body | `string` | 否 | 领用账号/作者名（如 `主号`） |
| `angle_hint` | Body | `string` | 否 | 本次切入角度 |
| `voice_blogger_id` | Body | `integer` | 否 | 0 为自然口吻；正整数取对应对标博主语感+真实逐字稿锚点 |
| `persona_override` | Body | `string` | 否 | 防克隆身份/称呼/收口替换说明 |
| `revision_feedback` | Body | `string` | 否 | 修订意见（针对已有 script_id 重写时填写） |

**请求示例：**
```json
{
  "engine": "auto",
  "script_id": null,
  "claimer_name": "主号",
  "angle_hint": "普通人低成本抄作业视角",
  "voice_blogger_id": 1,
  "persona_override": "自称阿杰，结尾引导评论区领清单"
}
```

**响应格式：**
```json
{"status": "success", "data": {"script_id": 23, "topic_id": 108, "script_content": "..."}}
```

---

## 5. X (Twitter) 海外情报监控

直接复用系统代理与 `auth_token` + `ct0` Cookie 拉取 X List 时间线，自动计算收藏比与小号黑马倍数，支持批量翻/分/转素材。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/x-lists` | 获取监控 List 列表、统计汇总（总推文/高收藏/黑马/星标）与凭证状态 |
| `POST` | `/api/x-lists` | 添加监控 List（支持完整 URL 或纯数字 ID） |
| `PUT` | `/api/x-lists/{list_id}` | 更新 List 名称、分类、抓取页数或启用开关 |
| `DELETE` | `/api/x-lists/{list_id}` | 删除指定监控 List |
| `POST` | `/api/x-lists/auth/credentials` | 免开浏览器手动保存 auth_token 与 ct0 协议凭证 |
| `GET` | `/api/x-lists/auth/status` | 检查 X 协议凭证就绪状态与代理地址 |
| `POST` | `/api/x-lists/auth/open-browser` | 拉起浏览器登录 X 并自动提取 Cookie 凭证（支持 close-browser） |
| `GET` | `/api/x-lists/schedule` | 读取定时巡检与翻页协议参数（PUT 同路径保存） |
| `POST` | `/api/x-lists/sync-all` | 一键异步同步全部已启用 X List（单 List 调 /{list_id}/sync） |
| `GET` | `/api/x-lists/tweets` | 多维筛选推文池（高收藏/黑马/AI分类/关键词/排序/分页） |
| `POST` | `/api/x-lists/tweets/ai-classify` | 批量 AI 分类并生成中文一句话爆点摘要 |
| `POST` | `/api/x-lists/tweets/{tweet_id}/translate` | 单条翻译并永久缓存至 x_tweets.text_zh（批量调 translate-batch） |
| `PATCH` | `/api/x-lists/tweets/{tweet_id}/status` | 更新推文状态（unread / starred / used / ignored） |
| `POST` | `/api/x-lists/tweets/{tweet_id}/to-material` | 一键转入对应赛道弹药库（detail 粒度，自动避开 story 污染） |
| `GET` | `/api/x-lists/media-proxy` | 同源代理加载 *.twimg.com 静态图与视频（支持 Range 分段） |

### 多维检索 X 海外情报推文池

* **HTTP 方法**：`GET`
* **接口路径**：`/api/x-lists/tweets`
* **接口说明**：支持按高信号阈值（收藏比 `dry_goods` / 小号黑马 `dark_horse`）、AI 类别、语种与排序方式分页查询推文。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `list_id` | Query | `string` | 否 | 指定 List ID 或 `all` |
| `signal` | Query | `string` | 否 | `all` | `dry_goods` | `dark_horse` | `signal_any` |
| `ai_category` | Query | `string` | 否 | `all` | `recommended` | `skill` | `tutorial` | `business` | `trend` | `unclassified` |
| `lang` | Query | `string` | 否 | `all` | `en` | `zh` | `ja` |
| `hide_retweets` | Query | `boolean` | 否 | 是否过滤纯转发帖 |
| `status` | Query | `string` | 否 | `active` | `starred` | `used` | `ignored` | `all` |
| `days` | Query | `integer` | 否 | 时间窗口：`1` / `3` / `7` / `30` / `0`（不限） |
| `sort` | Query | `string` | 否 | `published_at` | `bookmark_ratio` | `viral_ratio` | `bookmarks` | `views` |
| `page / page_size` | Query | `integer` | 否 | 分页页码与每页条数 |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/x-lists/tweets?signal=signal_any&days=7&sort=bookmark_ratio&page=1&page_size=20"
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "total": 81,
    "page": 1,
    "page_size": 20,
    "items": [
      {
        "tweet_id": "18991234567890",
        "author": "jasonbitsmith",
        "author_name": "Jason",
        "text": "...",
        "text_zh": "...",
        "ai_category": "skill",
        "ai_summary": "300条现成说法让Agent自动盯快递与保价",
        "bookmarks": 1820,
        "bookmark_ratio": 0.042,
        "viral_ratio": 5.6,
        "media": [{"type": "photo", "url": "https://pbs.twimg.com/..."}],
        "published_at": "2026-12-16 14:20:00"
      }
    ]
  }
}
```

### 批量 AI 分类打标与中文一句话摘要

* **HTTP 方法**：`POST`
* **接口路径**：`/api/x-lists/tweets/ai-classify`
* **接口说明**：批量扫描未分类推文，写入 `ai_category` 与中文一句话爆点 `ai_summary`。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `list_id` | Body | `string` | 否 | 目标 List ID 或 `all` |
| `days` | Body | `integer` | 否 | 近 N 天（默认 7） |
| `signal` | Body | `string` | 否 | 默认 `signal_any` |
| `limit` | Body | `integer` | 否 | 单次处理上限（默认 20） |
| `force` | Body | `boolean` | 否 | 是否重跑已有分类条目 |

**请求示例：**
```json
{"list_id": "all", "days": 7, "signal": "signal_any", "limit": 20, "force": false}
```

**响应格式：**
```json
{"status": "success", "data": {"classified": 18, "skipped": 2}}
```

### 保存 X 纯协议 Cookie 凭证

* **HTTP 方法**：`POST`
* **接口路径**：`/api/x-lists/auth/credentials`
* **接口说明**：直接粘贴浏览器登录态中的 `auth_token` 与 `ct0`，无需在服务器开启图形浏览器。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `auth_token` | Body | `string` | 是 | X 账号 Cookie `auth_token` |
| `ct0` | Body | `string` | 是 | X 账号 CSRF Cookie `ct0` |

**请求示例：**
```json
{"auth_token": "d6ed...4e22", "ct0": "e24b...f4ad"}
```

**响应格式：**
```json
{"status": "success", "message": "X 凭证已保存"}
```

---

## 6. 对标博主大盘与快捷录入

对标账号增删改、Apple 快捷指令分享链接秒录入、爆款笔记拉取、创作指南 `SKILL.md` 查询与爬虫触发。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/bloggers` | 获取全部对标博主及其作品数、转评赞均值与最新笔记摘要 |
| `POST` | `/api/bloggers` | 录入新对标博主/主页链接（支持抖音/小红书/B站分享口令与自动分流得到知识库） |
| `POST` | `/api/bloggers/shortcut` | 快捷指令 · 仅收录单条抖音视频入灵感库（支持中文多选 mode：好开头/好故事/好创意/好选题/仅收藏） |
| `POST` | `/api/inbox/detect-link` | 识别分享文本是单条视频还是博主主页 |
| `GET` | `/api/inbox/items` | 查询单条灵感库（支持 kind / tag / q 筛选与全部手打标签汇总） |
| `POST` | `/api/inbox/clip` | 单条抖音视频入库并直接下载原视频（仅勾好开头时自动切前 15 秒） |
| `PATCH` | `/api/inbox/items/{note_id}` | 修改单条灵感视频的多选类型（inbox_kinds）、手打标签或备注 |
| `POST` | `/api/inbox/items/{note_id}/analyze` | 后台异步执行前15秒开头/完整故事/剪辑脑洞拆解 |
| `POST` | `/api/inbox/items/{note_id}/push-topic` | 仅限含「好选题」的条目：结合目标选题库及其绑定对标账号 AI 改写并推入选题库 |
| `POST` | `/api/notes/{note_id}/transcribe` | 手动触发任意单条视频语音转录（不受博主 is_transcribe=0 限制，自动走本地或 Kaggle GPU） |
| `POST` | `/api/transcribe/kaggle/test` | 测试 Kaggle KGAT Token 连通性、自动识别用户名及检查 Whisper 模型缓存状态 |
| `POST` | `/api/transcribe/kaggle/init-cache` | 在 Kaggle CPU 容器一次性构建私有 faster-whisper 模型缓存（不耗 GPU 额度） |
| `GET` | `/api/inbox/jobs/{job_id}` | 轮询单条灵感拆解或改写推入任务进度 |
| `POST` | `/api/inbox/items/{note_id}/save-to-details` | 将开头或创意拆解结果转存进细节库 |
| `POST` | `/api/inbox/items/{note_id}/follow-author` | 顺手一键关注原作者转正为长期对标博主 |
| `DELETE` | `/api/inbox/items/{note_id}` | 删除单条灵感视频并清理本地 MP4 文件 |
| `DELETE` | `/api/bloggers/{blogger_id}` | 删除对标博主及相关本地缓存 |
| `PUT` | `/api/bloggers/{blogger_id}/category` | 修改博主分类（另有 /name, /home_url, /platform, /is_transcribe, /biji_url） |
| `GET` | `/api/bloggers/{name}/notes` | 获取指定博主的爆款作品列表（支持排序与逐字稿/AI摘要） |
| `GET` | `/api/bloggers/{name}/skill_md` | 读取已蒸馏的标准创作指南 SKILL.md（支持 ?mode=A|B） |
| `GET` | `/api/bloggers/{name}/distill` | 读取单博主深度蒸馏结构化数据 |
| `GET` | `/api/notes/all` | 获取所有博主作品总览时间轴（含 AI 摘要与得到原文链接） |
| `POST` | `/api/crawl/run` | 手动触发博主主页采集与增量同步 |

### 快捷指令 · 收录单条抖音视频（独立接口）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/bloggers/shortcut`
* **接口说明**：仅用于收录**单条抖音视频**入「单条灵感库」（与 `POST /api/inbox/clip` 等价；录入对标博主主页请用 `POST /api/bloggers`）。**日常无需填写 `auto_analyze`**，系统直接按 `mode` 自动分流：`仅收藏`＝只存链接与标签；纯 `好选题`＝抓前 20 条热评 + 进 Kaggle 周期攒批队列（不下 MP4）；纯 `好开头` 或 `好开头 + 好选题`＝切前 15 秒拆开头（含 `好选题` 时同步抓热评并进 Kaggle 队列）；只勾 `好故事`＝下全片完整拉片并回写字幕；只勾 `好创意`＝下全片拆剪辑/脑洞并回写字幕；同时勾 `好故事 + 好创意`（无论顺序与是否叠加其他标签）＝下全片按 **2 步依次跑「完整拉片 + 剪辑脑洞拆解」** 并回写字幕（含 `好选题` 时同步抓热评，不重复进 Kaggle）。仅在显式传 `auto_analyze: false` 时强制仅存链接。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `text` | Body | `string` | 是 | 直接粘贴的抖音单条视频分享口令或 `/video/` 链接 |
| `mode` | Body | `string|array` | 否 | 单条视频分类（**支持多选**，逗号分隔字符串或数组）：`好开头`（hook，单独选时下载切前 15 秒）| `好故事`（story，全片）| `好创意`（idea，全片）| `好选题`（topic，解锁改写推入选题库）| `AI找的`（ai_pick，AI 探索专用隔离分类，不下 MP4、抓热评并入转录队列）| `仅收藏`（默认，inbox） |
| `tags` | Body | `string|array` | 否 | 手打分类标签（支持中文逗号/顿号/空格分隔，如 `婆媳,神转场`） |
| `note` | Body | `string` | 否 | 可选备注（如“开头摔碗特写很绝”） |
| `auto_analyze` | Body | `boolean|string` | 否 | **无需填写**（默认按 `mode` 自动分流）。仅在想强制纯书签保存时传 `false`（不下载、不抓评、不入转录队列、不拆解）。 |

**请求示例：**
```json
{
  "text": "8- 长按复制此条消息，打开抖音搜索 https://v.douyin.com/xxxxx/",
  "mode": ["好开头", "好选题"],
  "tags": "婆媳,神转场",
  "note": "开头摔碗特写很抓人"
}
```

**响应格式：**
```json
{
  "status": "success",
  "type": "video",
  "message": "单条视频已收藏（好开头）",
  "data": {
    "id": "7512345678901234567",
    "inbox_kind": "hook",
    "inbox_kind_label": "好开头",
    "inbox_kinds": ["hook", "topic"],
    "inbox_kind_labels": ["好开头", "好选题"],
    "has_topic_kind": true,
    "custom_tags": ["婆媳", "神转场"],
    "local_video_path": "",
    "duration_sec": 45
  }
}
```

### 查询单条灵感库列表与手打标签汇总

* **HTTP 方法**：`GET`
* **接口路径**：`/api/inbox/items`
* **接口说明**：按固定类型（好开头/好故事/好创意/仅收藏）、自定义手打标签及关键词筛选单条视频，同时返回各类型计数与去重标签清单。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `kind` | Query | `string` | 否 | `all`（默认）| `hook` | `story` | `idea` | `topic` | `ai_pick` | `inbox`（也支持中文） |
| `tag` | Query | `string` | 否 | 按单个手打标签精确筛选 |
| `q` | Query | `string` | 否 | 搜索标题、备注、作者、标签、逐字稿或拆解内容 |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/inbox/items?kind=hook&tag=%E5%A9%86%E5%AA%B3"
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "items": [],
    "counts": {"all": 4, "hook": 1, "story": 1, "idea": 1, "topic": 1, "ai_pick": 0, "inbox": 0},
    "all_tags": [{"tag": "婆媳", "count": 2}]
  }
}
```

### AI 探索批量投喂「AI找的」独立分类（不下 MP4 / 统一攒批转录）

* **HTTP 方法**：`POST`
* **接口路径**：`/api/inbox/ai-picks`
* **接口说明**：供外部自主探索 Agent 批量提交精选视频到独立 `ai_pick`（🤖 AI找的）分类，绝不混入人工 `好开头 / 好故事 / 好创意 / 好选题`。默认不下载 MP4、自动抓前 20 条热评，并**立即触发一次批量转录**（同时置位 `manual_transcribe_event` 与 `transcribe_trigger_event`，Kaggle 模式下也会跳过 60 分钟等待直接发车）。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `items` | Body | `array` | 是 | 精选视频数组（单次 1~10 条），每项含 `url` 或 `aweme_id`（二选一），可选 `tags` 与 `note` |
| `enqueue_transcribe` | Body | `boolean` | 否 | 是否加入语音转录队列（默认 `true`） |
| `trigger_batch_now` | Body | `boolean` | 否 | 入队完成后是否立即唤醒转录 worker 并强制发车（默认 `true`；传 `false` 则等待周期攒批） |

**请求示例：**
```json
{
  "items": [
    {"aweme_id": "7722100665928944947", "tags": ["省钱陷阱", "算账"], "note": "6.2万赞，探讨越省钱越穷"}
  ],
  "enqueue_transcribe": true,
  "trigger_batch_now": true
}
```

**响应格式：**
```json
{
  "status": "success",
  "total": 1,
  "succeeded": 1,
  "failed": 0,
  "triggered_transcribe": true,
  "items": [],
  "errors": []
}
```

### 将「好选题」灵感结合对标账号 AI 改写并推入选题库

* **HTTP 方法**：`POST`
* **接口路径**：`/api/inbox/items/{note_id}/push-topic`
* **接口说明**：仅允许 `inbox_kinds` 包含 `topic`（好选题）的条目调用（否则返回 400）。后台异步读取目标选题库（`my_accounts`）定位及已绑定对标博主（`SKILL.md` + 高赞标题），清洗原视频 `#话题` 噪声后用 LLM 改写成原生 6 维新选题卡写入 `my_account_topics`，并把推入记录写入 `inbox_analysis_json.pushed_topics`。通过 `GET /api/inbox/jobs/{job_id}` 轮询结果。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `note_id` | Path | `string` | 是 | 单条灵感视频 ID |
| `account_id` | Body | `integer` | 是 | 目标选题库 ID（来自 `GET /api/my-accounts`） |
| `extra_angle` | Body | `string` | 否 | 本次额外切入角度补充 |
| `engine` | Body | `string` | 否 | LLM 引擎，默认 `auto` |
| `model` | Body | `string` | 否 | 指定模型名称（可选） |

**请求示例：**
```json
{
  "account_id": 2,
  "extra_angle": "聚焦普通打工人避坑视角"
}
```

**响应格式：**
```json
{
  "status": "success",
  "job_id": "ptp_a1b2c3d4e5",
  "account_name": "商业财经主号"
}
```

### 获取指定博主的爆款作品列表

* **HTTP 方法**：`GET`
* **接口路径**：`/api/bloggers/{name}/notes`
* **接口说明**：读取单博主作品与逐字稿，支持按点赞、最新、收藏、评论排序。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `name` | Path | `string` | 是 | 博主名称 |
| `limit` | Query | `integer` | 否 | 最大返回条数（默认 50） |
| `sort` | Query | `string` | 否 | `likes`（默认）| `latest` | `collects` | `comments` |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/bloggers/%E6%8B%BE%E5%85%89%E6%95%85%E4%BA%8B%E9%A6%86/notes?limit=20&sort=likes"
```

**响应格式：**
```json
[
  {
    "id": 101,
    "title": "外银内金的手镯",
    "desc": "完整逐字稿或文案...",
    "type": "video",
    "likes": 88000,
    "collects": 12000,
    "comments": 4500,
    "published_at": "2026-12-01T14:30:00"
  }
]
```

---

## 7. 核心蒸馏自动化流（Codex / CLI 对接）

实现「待办发现 -> 拉取分析底稿 -> CLI 推理 -> 上传 HTML 报告与 `SKILL.md`」的完整无人值守对接。

> [!TIP]
> 标准外部智能体调度顺序：1) `GET /api/distill/pending_tasks` 或按需唤醒 `POST /api/blogger/distill/run`；2) `GET /api/distill/pending_tasks/{blogger_name}/content` 取上下文；3) `POST /api/distill/upload` 回传结果入库。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/distill/pending_tasks` | 扫描所有已生成底稿但尚未最终落盘诊断的博主任务 |
| `GET` | `/api/distill/pending_tasks/{blogger_name}/content` | 拉取指定博主 AI 蒸馏底稿完整 Markdown 正文 |
| `POST` | `/api/distill/upload` | 回传最终 HTML 报告与 SKILL.md，写入 SQLite 主表与 output/bloggers/ |
| `POST` | `/api/blogger/distill/run` | 异步唤醒本地智能体 CLI 对指定博主执行深度对标蒸馏或诊断 |
| `POST` | `/api/hothook/teardown` | 异步唤醒智能体对单篇爆款视频运行黄金3秒钩子拆解 |

### 拉取博主蒸馏底稿正文

* **HTTP 方法**：`GET`
* **接口路径**：`/api/distill/pending_tasks/{blogger_name}/content`
* **接口说明**：获取整理好的博主作品统计、逐字稿与热评集合，作为大模型蒸馏的 Context 输入。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `blogger_name` | Path | `string` | 是 | 博主昵称（如 `拾光故事馆`） |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/distill/pending_tasks/%E6%8B%BE%E5%85%89%E6%95%85%E4%BA%8B%E9%A6%86/content"
```

**响应格式：**
```json
{"blogger": "拾光故事馆", "content": "# 拾光故事馆 AI蒸馏底稿\n\n## 爆款笔记列表..."}
```

### 回传 HTML 报告与 SKILL.md

* **HTTP 方法**：`POST`
* **接口路径**：`/api/distill/upload`
* **接口说明**：大模型提炼完成后回传报告与规范文件（已全面停用 `SOUL.md`），系统自动存入 `blogger_distilled` 并归档至 `output/bloggers/{id}_{safe_name}/`。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `blogger` | Body | `string` | 是 | 博主昵称（支持前缀匹配） |
| `mode` | Body | `string` | 否 | `A`（对标模式，默认）| `B`（账号诊断模式） |
| `report_html` | Body | `string` | 是 | HTML 可视化报告源码 |
| `skill_md` | Body | `string` | 是 | 包含口吻与骨架规范的 SKILL.md 全文 |
| `is_transcribe` | Body | `integer` | 否 | 是否开启语音转录（1 开启 / 0 关闭） |

**请求示例：**
```json
{
  "blogger": "拾光故事馆",
  "mode": "A",
  "report_html": "<!DOCTYPE html><html>...</html>",
  "skill_md": "# 拾光故事馆创作指南...",
  "is_transcribe": 1
}
```

**响应格式：**
```json
{"status": "success", "message": "已同步归档至 SQLite 与 output/bloggers/"}
```

---

## 8. 全网热点、思维模型与行业探索

飞书近 3 天热搜集群、思维模型方法论库、行业快讯与 AI 探索细分赛道。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/trending` | 获取近 3 天全网热搜、跨平台事件共振簇与赛道交集分析 |
| `POST` | `/api/trending/sync` | 手动触发飞书多维表格近 3 天热搜同步 |
| `GET` | `/api/knowledge` | 检索沉淀的思维模型卡片（支持 niche 赛道与 q 关键词） |
| `POST` | `/api/knowledge` | 写入一条结构化思维模型卡片 |
| `GET` | `/api/news` | 获取行业快讯缓存列表 |
| `GET` | `/api/niches-exploration` | 获取 AI 探索发散出的高潜细分赛道库 |
| `POST` | `/api/niches-exploration/refresh` | 触发新一轮赛道探索发散 |
| `POST` | `/api/douyin/search` | 抖音协议关键词实搜对标账号与爆款 |
| `POST` | `/api/douyin/comments` | 抖音协议拉取单条视频高赞一级评论（默认前 20 条，上限 50） |

### 查询全网热点与共振簇

* **HTTP 方法**：`GET`
* **接口路径**：`/api/trending`
* **接口说明**：获取飞书同步的近 3 天热榜，支持过滤极客技术噪音与低价值热搜。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `date` | Query | `string` | 否 | 日期 `YYYY-MM-DD` 或 `all`（默认） |
| `include_geek` | Query | `boolean` | 否 | 是否包含极客论坛源（默认 `false`） |
| `hide_noise` | Query | `boolean` | 否 | 是否屏蔽低价值噪音（默认 `true`） |
| `domain / emotion / topic_value / q` | Query | `string` | 否 | 按领域、情绪、选题评级（如 `S级-必蹭爆点`）或关键词检索 |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/trending?date=all&hide_noise=true"
```

**响应格式：**
```json
{
  "status": "success",
  "meta": {"total_count": 1730},
  "stats": {"s_tier_count": 14},
  "clusters": [{"cluster_title": "...", "heat_sum": 9800000, "items_count": 4}],
  "items": [{"id": 501, "title": "...", "source": "微博热搜", "rank_num": 2, "topic_value": "S级-必蹭爆点"}]
}
```

### 新增一条思维模型卡片

* **HTTP 方法**：`POST`
* **接口路径**：`/api/knowledge`
* **接口说明**：结构化写入一条创作或商业洞察卡片，供写作参考检索。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `topic` | Body | `string` | 是 | 模型标题 |
| `niche` | Body | `string` | 否 | 适用赛道 |
| `insight` | Body | `string` | 是 | 核心洞察 |
| `pitfall` | Body | `string` | 否 | 常见误区/避坑点 |
| `analogy` | Body | `string` | 否 | 大白话类比 |

**请求示例：**
```json
{"topic": "黄金三秒反差钩子", "niche": "故事剧情", "insight": "开篇直接抛反常物件", "pitfall": "别先铺垫背景", "analogy": "先给结果再说过程"}
```

**响应格式：**
```json
{"status": "success", "id": 42}
```

### 拉取单条抖音视频高赞评论

* **HTTP 方法**：`POST`
* **接口路径**：`/api/douyin/comments`
* **接口说明**：通过抖音协议拉取单条作品的高赞一级评论，同时返回基础作品信息与互动统计，适合探索与选题采集。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `url` | Body | `string` | 二选一 | 抖音单条视频分享口令或 `/video/` 链接 |
| `aweme_id` | Body | `string` | 二选一 | 裸视频 ID（未传 `url` 时自动拼为标准视频链接） |
| `max_comments` | Body | `integer` | 否 | 拉取高赞一级评论条数（默认 `20`，范围 `1~50`） |

**请求示例：**
```json
{"aweme_id": "7722479513137652089", "max_comments": 20}
```

**响应格式：**
```json
{
  "status": "success",
  "aweme_id": "7722479513137652089",
  "work_url": "https://www.douyin.com/video/7722479513137652089",
  "title": "月薪6000普通人照样能实现财务自由！",
  "author": "熊猫存钱记",
  "statistics": {"likes": 10044, "collects": 1200, "comments": 180, "shares": 95},
  "count": 20,
  "comments": [{"nickname": "...", "content": "...", "likes": 320}],
  "comments_error": ""
}
```

---

## 9. 任务日志、提示词与系统配置

全链路异步任务运行监控、提示词热更新、系统参数读写（原子锁防覆盖）及智能体 CLI 授权模型管理。

### 接口速查清单

| 方法 | 接口路径 | 说明 |
|---|---|---|
| `GET` | `/api/task-runs` | 统一任务运行日志（早报生成、选题生成、蒸馏、爬虫、X 同步等） |
| `GET` | `/api/task-runs/{task_id}` | 查询单条任务详情、input/output 与日志正文（?full=true 拉全量） |
| `POST` | `/api/task-runs/{task_id}/cancel` | 中止运行中或排队中任务（清理已完成任务调 /clear） |
| `GET` | `/api/prompts` | 读取全部可热更新的系统 AI 提示词列表与默认值 |
| `PUT` | `/api/prompts/{prompt_id}` | 热更新指定提示词（无需重启后端即时生效；/reset 恢复单条默认） |
| `GET` | `/api/settings` | 读取系统配置（代理、OpenAI 接口、每日早报预生成时间等） |
| `POST` | `/api/settings` | 增量合并保存系统配置（支持仅传部分字段，不会清空其他设置） |
| `GET` | `/api/auth/status` | 查看 Google agy / OpenAI codex CLI 授权登录状态 |
| `GET` | `/api/auth/cli/models` | 拉取 CLI 底层真实可用模型清单（?provider=google|openai） |
| `GET` | `/api/biji/accounts` | 读取已配置的 Get 笔记（得到）账号池与配额使用情况 |

### 查询全链路任务运行日志

* **HTTP 方法**：`GET`
* **接口路径**：`/api/task-runs`
* **接口说明**：查看全部后台任务的成功、失败、耗时及实时执行进度。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `category` | Query | `string` | 否 | `all`（默认）| `ai_gen` | `distill` | `crawl` |
| `status` | Query | `string` | 否 | 按状态筛选（`running` / `success` / `failed` / `cancelled`） |
| `only_failed` | Query | `boolean` | 否 | 是否只看失败任务 |
| `q` | Query | `string` | 否 | 关键词检索任务名称或目标 |
| `limit` | Query | `integer` | 否 | 条数上限（1~200） |

**请求示例：**
```bash
curl "http://192.168.110.30:8899/api/task-runs?category=ai_gen&limit=20"
```

**响应格式：**
```json
{
  "status": "success",
  "data": {
    "counts": {"all": 54, "ai_gen": 29, "distill": 12, "crawl": 13},
    "running_tasks": [],
    "runs": [
      {
        "task_id": "run_20261217_01",
        "task_type": "daily_briefing",
        "task_label": "每日早报生成 · 故事剧情",
        "status": "success",
        "duration_ms": 4820,
        "summary": "【故事剧情】产出 1 条（对标1/风向0/细节0，跨天冷却跳过0条）"
      }
    ]
  }
}
```

### 热更新单条 AI 提示词

* **HTTP 方法**：`PUT`
* **接口路径**：`/api/prompts/{prompt_id}`
* **接口说明**：修改任意业务模块的系统提示词模板并即时写入 SQLite，下一次 AI 调用立即生效。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `prompt_id` | Path | `string` | 是 | 如 `daily_briefing_story`、`daily_briefing_curate`、`story_split_motif` |
| `content` | Body | `string` | 是 | 新的提示词全文 |

**请求示例：**
```json
{"content": "你是一名资深短视频主编..."}
```

**响应格式：**
```json
{"status": "success", "data": {"id": "daily_briefing_story", "is_custom": true}}
```

---

## 10. 状态码与排查说明

常见响应状态码含义、Pydantic 参数校验报错格式及异步任务排错建议。

### HTTP 状态码对照表

| 状态码 | 含义 | 常见触发场景 | 排查与处理建议 |
|---|---|---|---|
| 200 | OK | 请求处理成功（部分内部跳过会在 body 返回 status: skipped） | 按 JSON 结构读取 data 或业务字段 |
| 400 | Bad Request | 业务规则校验失败（如空标题、内置赛道禁止删除、未建选题池） | 读取 response.detail 提示信息调整输入 |
| 404 | Not Found | 指定博主 / 任务 / 赛道 / 素材 ID 不存在 | 先调列表接口核对真实 ID 或刷新看板缓存 |
| 422 | Unprocessable Entity | FastAPI Pydantic 字段类型不符、枚举值越界或缺少必填项 | 核对 detail[].loc 指出缺失或类型错误的字段 |
| 500 | Internal Server Error | 底层 CLI/OpenAI API 超时、代理断连或内部运行异常 | 查看右上角「任务日志」对应失败记录及报错堆栈 |

### 典型错误响应与交互式文档入口

* **HTTP 方法**：`GET`
* **接口路径**：`/docs`
* **接口说明**：FastAPI 原生 Swagger UI 在线调试入口（另有 `/redoc` 只读规范文档）。以下为 400 与 422 典型返回格式示例。

**请求示例：**
```bash
curl "http://192.168.110.30:8899/openapi.json"
```

**响应格式：**
```json
// HTTP 400 业务校验失败
{
  "detail": "内置大类不允许物理删除，如需隐藏请将其设为「停用」"
}

// HTTP 422 Pydantic 参数校验失败
{
  "detail": [
    {
      "type": "missing",
      "loc": ["body", "title"],
      "msg": "Field required"
    }
  ]
}
```

---
