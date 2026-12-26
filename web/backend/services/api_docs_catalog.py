"""
web/backend/services/api_docs_catalog.py
核心职责：维护博主蒸馏器系统（FastAPI 后端）全站结构化 API 文档目录（Single Source of Truth）。
主要功能：
1. 以 10 个编号章节组织全站对外与前端联动接口（早报双轨推荐、可插拔赛道与素材工坊、中央选题库、X 海外情报、对标博主、核心蒸馏流、全网热点与思维模型、任务日志与配置、状态码说明）。
2. 为每个接口提供准确的 HTTP 方法、路径、参数表、请求示例、响应格式与调用说明，确保路径与后端真实挂载路由完全一致。
3. 提供 get_structured_api_docs() 供 /api/docs/structured 输出结构化 JSON，并提供 render_catalog_to_markdown() 同步生成项目根目录 api_documentation.md。
"""

from __future__ import annotations

from typing import Any, Dict, List


API_DOCS_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "overview",
        "num": 1,
        "title": "1. 基础信息与响应规范",
        "badge": "REST · JSON",
        "subtitle": "当前服务地址 `{BASE_URL}` · 数据格式 `application/json` · 字符编码 `UTF-8`",
        "callout": "本系统当前主要服务于局域网 / 本机 Docker 与 DSH Desktop 客户端联调，所有 `/api/*` 接口默认免额外 Token 鉴权，直接请求即可。",
        "tables": [
            {
                "title": "全局约定一览",
                "columns": ["约定项", "取值 / 格式", "说明"],
                "rows": [
                    ["服务基准地址", "{BASE_URL}", "Web 看板读取当前访问域名，外部默认 http://192.168.110.30:8899"],
                    ["请求头", "Content-Type: application/json", "POST / PUT / PATCH 提交 JSON 时需携带"],
                    ["标准成功包装", '{"status": "success", "data": ...}', "模块路由（早报 / 赛道 / 素材工坊 / X 情报 / 任务日志）统一返回此包装"],
                    ["直出业务结构", '[...] 或 {"items": [...], "total": N}', "对标大盘、思维模型及部分兼容接口直接返回数组或对象"],
                    ["错误响应格式", '{"detail": "错误原因说明"}', "HTTP 400 / 404 / 422 / 500 均返回 FastAPI 标准 detail 描述"],
                    ["异步任务模式", "job_id + /api/story-studio/jobs/{job_id}", "视频拉片、蒸馏、热点同步等耗时任务异步返回任务 ID 并写入 task_runs"],
                ],
            }
        ],
        "endpoints": [
            {
                "id": "overview-health",
                "title": "看板概览与通用返回格式",
                "method": "GET",
                "path": "/api/dashboard",
                "summary": "快速探测服务存活状态并获取首页核心统计数字（框架数、博主数、已探索赛道数、今日热词数）。",
                "params": [],
                "request_example": 'curl "{BASE_URL}/api/dashboard"',
                "response_example": """{
  "total_bloggers": 3,
  "total_notes": 163,
  "total_knowledge": 41,
  "total_niches": 5,
  "today_hotspots": 1730
}""",
                "notes": [
                    "标准模块成功响应示例：`{\"status\": \"success\", \"data\": {...}}`",
                    "标准错误响应示例（HTTP 400/404）：`{\"detail\": \"请先在「选题与成稿库」新建至少 1 个选题池\"}`",
                ],
            }
        ],
    },
    {
        "id": "recommendations",
        "num": 2,
        "title": "2. 每日精选早报与双轨推荐",
        "badge": "核心工作台 · 12 个接口",
        "subtitle": "按内容赛道彻底隔离的「故事拉片轨 / 口播快车道」每日精选早报、动态调权配置、一键送选题库与智能体拆解入库。",
        "callout": "故事轨（`track=story`）主池锁近 7 天且跨天不冷却，常青老爆款独立隔离；口播轨（`track=talk`）支持直接点击「送进选题库」或轻量存弹药（`detail_only`）。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/recommendations/briefing/all", "desc": "一次读取全部已启用赛道早报、domains_meta、1+4 焦点 Bento 与待补全赛道清单", "detail_id": "rec-briefing-all"},
            {"method": "GET", "path": "/api/recommendations/briefing", "desc": "获取或按需生成指定日期与赛道的早报快照（支持 story_window_days）"},
            {"method": "POST", "path": "/api/recommendations/briefing/regenerate", "desc": "强制重刷指定日期与赛道的早报（清该赛道当期已跳过/星标状态）"},
            {"method": "POST", "path": "/api/recommendations/briefing/state", "desc": "原地标记早报卡片状态：pending / starred / done / skipped"},
            {"method": "POST", "path": "/api/recommendations/send-to-topic", "desc": "口播快车道一键送进「中央选题与成稿库」，立即可套博主口吻写终稿", "detail_id": "rec-send-topic"},
            {"method": "GET", "path": "/api/recommendations/binding-options", "desc": "获取可手动绑定的对标博主、X List 与默认送稿选题池下拉选项"},
            {"method": "POST", "path": "/api/recommendations/reclassify-cache", "desc": "按需清除近 N 天未锁定 AI 判类缓存，供新增/修改赛道后重新分流", "detail_id": "rec-reclassify"},
            {"method": "GET", "path": "/api/recommendations/feed", "desc": "底层双源（对标 / X 情报）加权与指数时间衰减推荐流（全网热点仅作选题参考）"},
            {"method": "GET", "path": "/api/recommendations/config", "desc": "读取全局及按赛道隔离的权重、绑定源与 L1/L2 自动拆解配额"},
            {"method": "PUT", "path": "/api/recommendations/config", "desc": "保存单赛道绑定源、权重与开关（自动同步 story_domains 启用状态）", "detail_id": "rec-save-config"},
            {"method": "POST", "path": "/api/recommendations/ingest", "desc": "单条一键拆母题（text_split）、轻量存弹药（detail_only）或视频拉片（video_extract）", "detail_id": "rec-ingest"},
            {"method": "POST", "path": "/api/recommendations/auto-run", "desc": "手动触发一轮受每日配额保护的全赛道自动拆解/拉片巡检"},
        ],
        "endpoints": [
            {
                "id": "rec-briefing-all",
                "title": "全赛道早报总览（XiaoHu 布局核心接口）",
                "method": "GET",
                "path": "/api/recommendations/briefing/all",
                "summary": "一次拉取当天或指定往期所有已启用赛道的早报缓存，返回动态排序顺序 `domains_order`、赛道元数据 `domains_meta`（含 `track` 与 `accent_color`）及顶部 1+4 焦点精选 `hero_items`。",
                "params": [
                    {"name": "date", "in": "Query", "type": "string", "required": "否", "desc": "目标期数日期 `YYYY-MM-DD`，留空默认今天"},
                    {"name": "story_window_days", "in": "Query", "type": "integer", "required": "否", "desc": "故事轨近 N 天滚动窗口（0~90），0 表示沿用类目配置"},
                ],
                "request_example": 'curl "{BASE_URL}/api/recommendations/briefing/all?story_window_days=7"',
                "response_example": """{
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
}""",
                "notes": [
                    "若 `missing_domains` 非空且 `is_today=true`，前端会对缺失赛道并发补调 `GET /api/recommendations/briefing?domain={dom}` 完成冷启动生成。",
                    "所有通过「管理赛道」新建的自定义赛道都会自动出现在 `domains_order` 与 `domains_meta` 中，无需改接口。",
                ],
            },
            {
                "id": "rec-send-topic",
                "title": "早报 / 热点 / X 情报一键送进中央选题库",
                "method": "POST",
                "path": "/api/recommendations/send-to-topic",
                "summary": "将口播快车道高信号条目直接写入 `my_account_topics`，自动装配 `editorial_brief_json` 6 维卡、大纲与完整原推/正文 `ref_notes`，同时将原早报卡片标记为 `done`。",
                "params": [
                    {"name": "account_id", "in": "Body", "type": "integer", "required": "否", "desc": "目标选题池 ID；传 0 时按赛道默认绑定选题池或最近活跃池兜底"},
                    {"name": "title", "in": "Body", "type": "string", "required": "是", "desc": "选题标题（自动截断至 120 字）"},
                    {"name": "before_text", "in": "Body", "type": "string", "required": "否", "desc": "以前/原痛点，自动写入 editorial_brief.pain_point"},
                    {"name": "after_text", "in": "Body", "type": "string", "required": "否", "desc": "这样/新解法，自动写入 editorial_brief.solution_value"},
                    {"name": "source_type", "in": "Body", "type": "string", "required": "否", "desc": "来源类型：`note` | `benchmark` | `x` | `trend`"},
                    {"name": "item_id", "in": "Body", "type": "string", "required": "否", "desc": "原数据库主键（note id / tweet_id / trend id）"},
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "所属赛道 ID（如 `knowledge`、`business`）"},
                    {"name": "brief_date", "in": "Body", "type": "string", "required": "否", "desc": "若从早报卡片发起，传入日期与 `brief_item_id` 可同步更新卡片状态"},
                ],
                "request_example": """{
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
}""",
                "response_example": """{
  "status": "success",
  "data": {
    "topic_id": 142,
    "account_id": 5,
    "account_name": "AI 认知实操主号",
    "title": "不会写代码也能改专属小工具？直接抄现成改款"
  }
}""",
            },
            {
                "id": "rec-save-config",
                "title": "保存单赛道绑定数据源与推荐参数",
                "method": "PUT",
                "path": "/api/recommendations/config",
                "summary": "支持传 `{domain, domain_config}` 做单赛道局部更新，也支持附带 `auto_engine` / `auto_model` 全局调度引擎。绑定的对标博主与 X List 在筛选时将强制锁类（`domain_locked=true`），不走 AI 乱猜。",
                "params": [
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "目标赛道 ID（如 `story` / `knowledge` / `custom_xxx`）"},
                    {"name": "domain_config", "in": "Body", "type": "object", "required": "否", "desc": "含 `enabled`, `bound_blogger_ids`, `bound_x_list_ids`, `default_topic_account_id`, 三源权重, `freshness_days`, `half_life_days` 等"},
                    {"name": "auto_engine", "in": "Body", "type": "string", "required": "否", "desc": "全局执行 AI 引擎（`auto` / `agy` / `codex` / `openai`）"},
                    {"name": "auto_model", "in": "Body", "type": "string", "required": "否", "desc": "全局默认指定模型名，留空使用引擎默认"},
                ],
                "request_example": """{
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
}""",
                "response_example": """{
  "status": "success",
  "data": {
    "auto_engine": "auto",
    "focus_domains": ["story", "business", "knowledge", "commentary"],
    "domain_configs": {
      "story": {"enabled": true, "freshness_days": 7, "bound_blogger_ids": [1, 3]}
    }
  }
}""",
            },
            {
                "id": "rec-ingest",
                "title": "单条情报拆母题 / 存弹药 / 视频抽帧拉片",
                "method": "POST",
                "path": "/api/recommendations/ingest",
                "summary": "针对单条对标作品、热点或 X 推文执行结构化入库。`text_split` 走守门判断 + 脱壳母题与细节；`detail_only` 直接单轮提炼硬数字/步骤存入弹药库；`video_extract` 异步拉起视频抽帧拉片任务。",
                "params": [
                    {"name": "item_type", "in": "Body", "type": "string", "required": "是", "desc": "条目类型：`note` | `benchmark` | `trend` | `x`"},
                    {"name": "item_id", "in": "Body", "type": "string", "required": "是", "desc": "对应数据库主键 ID"},
                    {"name": "action", "in": "Body", "type": "string", "required": "否", "desc": "处理动作：`text_split`（默认） | `detail_only` | `video_extract`"},
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "目标赛道 ID 或 `auto`"},
                ],
                "request_example": """{
  "item_type": "x",
  "item_id": "18991234567890",
  "action": "detail_only",
  "domain": "knowledge"
}""",
                "response_example": """{
  "status": "success",
  "data": {
    "status": "success",
    "mode": "text_split",
    "decision": "detail_only",
    "motif": null,
    "details": [{"id": 88, "title": "3步提示词自动排版参数"}],
    "details_count": 1
  }
}""",
                "notes": [
                    "当 `action=\"video_extract\"` 时立即返回异步任务号：`{\"mode\": \"video_extract\", \"job_id\": \"...\"}`，可通过 `GET /api/story-studio/jobs/{job_id}` 查进度。",
                ],
            },
            {
                "id": "rec-reclassify",
                "title": "按需清理 AI 自动判类缓存（重分流用）",
                "method": "POST",
                "path": "/api/recommendations/reclassify-cache",
                "summary": "新增自定义赛道或调整归类标准后，调用此接口清理最近 N 天未手动锁定的 `content_domain_cache` 记录，下一次刷新早报时将按最新赛道重新归类。",
                "params": [
                    {"name": "days", "in": "Body", "type": "integer", "required": "否", "desc": "清理最近多少天（0~365，默认 7；传 0 清空全部缓存）"},
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "可选，仅清理原本被判为指定赛道 ID 的缓存"},
                ],
                "request_example": '{"days": 7, "domain": ""}',
                "response_example": '{"status": "success", "data": {"cleared": 42, "days": 7, "domain": ""}}',
            },
        ],
    },
    {
        "id": "story-studio",
        "num": 3,
        "title": "3. 可插拔赛道与素材工坊",
        "badge": "工坊 · 35 个接口",
        "subtitle": "可插拔赛道（`story_domains`）增删改排序、脚本母本库（跨账号数/胜率统计、二创改法对比、批量扫描归档、手动合并）、爆款拉片（含前 3 秒钩子 / IP 梗 / 核心套路）、母题/细节管理与融合改编。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/story-studio/domains", "desc": "获取已启用或全部可插拔赛道（?include_disabled=true），含 track 与 accent_color"},
            {"method": "POST", "path": "/api/story-studio/domains", "desc": "新增自定义赛道；id 留空时自动分配 custom_* 并继承对应轨道 Schema", "detail_id": "ss-domains"},
            {"method": "PUT", "path": "/api/story-studio/domains/{domain_id}", "desc": "编辑赛道名称、归类导语、track 轨道、色标、排序与启停开关"},
            {"method": "DELETE", "path": "/api/story-studio/domains/{domain_id}", "desc": "删除自定义赛道（?migrate_to=story 将名下历史素材与框架无损迁移）"},
            {"method": "POST", "path": "/api/story-studio/domains/reset-builtins", "desc": "恢复 4 个内置赛道默认预设，保留自定义赛道"},
            {"method": "GET", "path": "/api/story-studio/engines", "desc": "列出当前可用执行引擎（agy / codex / openai）与可用模型清单"},
            {"method": "GET", "path": "/api/story-studio/summary", "desc": "获取框架数、母题/素材数、改编剧本数与分赛道计数"},
            {"method": "GET", "path": "/api/story-studio/jobs/{job_id}", "desc": "轮询拉片/AI 拆解/融合生稿等异步任务实时状态与结果"},
            {"method": "GET", "path": "/api/story-studio/benchmark-works", "desc": "读取可直拆的对标爆款视频作品列表（按博主/天数/已拉片筛选）"},
            {"method": "POST", "path": "/api/story-studio/extract-note", "desc": "一键对数据库中指定对标视频执行抽帧拼图识图拉片并拆解母题", "detail_id": "ss-extract-note"},
            {"method": "GET", "path": "/api/story-studio/frameworks", "desc": "按赛道 / 胜率排序(?sort=win_rate&min_accounts=2) / note_id / 待核筛选母本列表", "detail_id": "ss-frameworks-get"},
            {"method": "GET", "path": "/api/story-studio/frameworks/{fw_id}", "desc": "获取单条母本完整拉片报告、结构化元素与跨账号变体对照表", "detail_id": "ss-frameworks-get"},
            {"method": "GET", "path": "/api/story-studio/frameworks/{fw_id}/variants", "desc": "单独查询某脚本母本下的各账号实拍变体、胜率与二创改法"},
            {"method": "POST", "path": "/api/story-studio/frameworks/scan-notes", "desc": "异步批量扫描未归档对标作品（纯文本抽节拍），自动归并/新建母本", "detail_id": "ss-scan-masters"},
            {"method": "PATCH", "path": "/api/story-studio/framework-variants/{variant_id}", "desc": "人工审核变体：confirm（确认同本）/ split_new（拆成新母本）/ remove"},
            {"method": "POST", "path": "/api/story-studio/frameworks/merge", "desc": "手动合并两个母本（迁移去重变体并补全拉片报告）"},
            {"method": "GET", "path": "/api/story-studio/materials", "desc": "查询母题（motif）/ 细节（detail）/ 种子（seed）素材库"},
            {"method": "POST", "path": "/api/story-studio/materials/ai-organize", "desc": "对原始文本做 AI 脱壳拆母题与细节，并可自动关联挂入相似母题下", "detail_id": "ss-ai-organize"},
            {"method": "POST", "path": "/api/story-studio/fusions/outline", "desc": "选定框架 + 多个母题/细节零件生成槽位填充大纲与融合剧本草稿"},
            {"method": "POST", "path": "/api/story-studio/fusions/{fusion_id}/script", "desc": "基于大纲生成纯对白 / AI 漫剧分镜 / 口播干货逐字稿"},
        ],
        "endpoints": [
            {
                "id": "ss-domains",
                "title": "新增与编辑可插拔内容赛道",
                "method": "POST",
                "path": "/api/story-studio/domains",
                "summary": "新建自定义赛道并同步写入 `recommendation_config`。`track` 决定工作流模板：`story` 走近 7 天滚动池+抽帧拉片+母题聚类；`talk` 走口播快车道+「以前→这样」对比+一键送选题。",
                "params": [
                    {"name": "id", "in": "Body", "type": "string", "required": "否", "desc": "英文标识；新建留空自动生成 `custom_<6位hex>`"},
                    {"name": "name", "in": "Body", "type": "string", "required": "是", "desc": "中文展示名称（如 `带货短剧`、`AI 实战`）"},
                    {"name": "description", "in": "Body", "type": "string", "required": "否", "desc": "一句话归类标准 & 板块左侧导语（直接注入 AI 判类 Prompt）"},
                    {"name": "track", "in": "Body", "type": "string", "required": "否", "desc": "工作流轨道：`story`（故事拉片轨）| `talk`（口播快车道，默认）"},
                    {"name": "accent_color", "in": "Body", "type": "string", "required": "否", "desc": "十六进制杂志色标（如 `#7E3F6B`），留空按轨道赋默认色"},
                    {"name": "sort_order", "in": "Body", "type": "integer", "required": "否", "desc": "排序值，越小越靠前"},
                    {"name": "enabled", "in": "Body", "type": "boolean", "required": "否", "desc": "是否启用（默认 `true`）"},
                ],
                "request_example": """{
  "id": "",
  "name": "带货短剧",
  "description": "婆媳/家居/情绪反转切入日用百货种草的剧情短片",
  "track": "story",
  "accent_color": "#7E3F6B",
  "enabled": true
}""",
                "response_example": """{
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
}""",
                "notes": [
                    "编辑已有赛道使用 `PUT /api/story-studio/domains/{domain_id}`（仅传变更字段也会保留原有 `track` 与 `element_schema`）。",
                    "删除自定义赛道使用 `DELETE /api/story-studio/domains/{domain_id}?migrate_to=story`；内置 4 大类受保护禁止删除，仅支持 `enabled: false` 停用。",
                ],
            },
            {
                "id": "ss-extract-note",
                "title": "对标作品抽帧拉片 + 自动连拆母题",
                "method": "POST",
                "path": "/api/story-studio/extract-note",
                "summary": "异步下载对标视频（每秒 1 帧抽取、6 张拼图），交由多模态引擎还原逐镜与文字外细节并提炼变量槽框架，完成后自动拆分母题与细节。",
                "params": [
                    {"name": "note_id", "in": "Body", "type": "string", "required": "是", "desc": "`blogger_notes.id`"},
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "目标赛道 ID 或 `auto`"},
                    {"name": "engine", "in": "Body", "type": "string", "required": "否", "desc": "`auto` | `agy` | `codex` | `openai`"},
                    {"name": "auto_save", "in": "Body", "type": "boolean", "required": "否", "desc": "是否自动保存至爆款框架库（默认 `true`）"},
                    {"name": "auto_split_materials", "in": "Body", "type": "boolean", "required": "否", "desc": "拉片后是否自动连拆母题与细节（默认 `true`）"},
                ],
                "request_example": '{"note_id": "6912345678", "domain": "story", "engine": "auto", "auto_save": true, "auto_split_materials": true}',
                "response_example": '{"status": "success", "job_id": "extract_9f8e7d6c", "engine": "agy"}',
            },
            {
                "id": "ss-frameworks-get",
                "title": "获取拉片结果与结构化元素（前 3 秒钩子 / IP 梗 / 核心套路）",
                "method": "GET",
                "path": "/api/story-studio/frameworks/{fw_id}",
                "summary": "按框架 ID 获取单条完整拉片结果（`GET /api/story-studio/frameworks/{fw_id}`），或通过 `GET /api/story-studio/frameworks?source_note_id={note_id}&include_forensic=false` 按对标视频 ID 精准检索结构化拆解字段。",
                "params": [
                    {"name": "fw_id", "in": "Path", "type": "integer", "required": "单条查询是", "desc": "框架主键 ID（如 `11`）"},
                    {"name": "source_note_id", "in": "Query", "type": "string", "required": "否", "desc": "列表接口可传对标视频 `blogger_notes.id` 精准过滤"},
                    {"name": "include_forensic", "in": "Query", "type": "boolean", "required": "否", "desc": "列表接口传 `false` 可略过体积较大的逐秒 `forensic_data`，保留核心结构字段"},
                    {"name": "sort / min_accounts", "in": "Query", "type": "string / int", "required": "否", "desc": "`sort=win_rate|accounts|usage|updated`，`min_accounts=2` 可直接筛出 ≥2 个不同账号拍过的高胜率母本"},
                    {"name": "only_pending", "in": "Query", "type": "boolean", "required": "否", "desc": "设为 `true` 仅列出存在疑似待审核变体的母本"},
                    {"name": "domain / q", "in": "Query", "type": "string", "required": "否", "desc": "按赛道过滤或搜索标题 / 套路 / 前3秒钩子 / 用到的 IP 与热梗"},
                ],
                "request_example": 'curl "{BASE_URL}/api/story-studio/frameworks?sort=win_rate&min_accounts=2&include_forensic=false"',
                "response_example": """{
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
}""",
                "notes": [
                    "列表接口 `GET /api/story-studio/frameworks` 返回数组 `[...]`（每项含 `stats: {account_count, variant_count, pending_count, win_rate, avg_viral_multiple}`）；单条详情接口 `GET /api/story-studio/frameworks/{fw_id}` 返回 `{\"status\": \"success\", \"data\": {..., \"variants\": [...]}}`。",
                ],
            },
            {
                "id": "ss-scan-masters",
                "title": "批量扫描对标作品归档母本（纯文本低成本）",
                "method": "POST",
                "path": "/api/story-studio/frameworks/scan-notes",
                "summary": "异步扫描近期高赞且尚未在 `framework_variants` 登记的对标作品，先用纯文本 LLM 抽成 3~5 步节拍骨架，再按「核心反转一致 + ≥70% 节拍一致」严判同本（≥85 自动归并、`60~84` 标 pending 待核、`<60` 建新母本）。",
                "params": [
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "默认归类赛道（默认 `story`）"},
                    {"name": "days", "in": "Body", "type": "integer", "required": "否", "desc": "回看近 N 天作品（默认 `30`，`0` 不限）"},
                    {"name": "min_viral_multiple", "in": "Body", "type": "number", "required": "否", "desc": "最低黑马倍率阈值（默认 `1.2`）"},
                    {"name": "limit", "in": "Body", "type": "integer", "required": "否", "desc": "本批最多扫描条数（1~50，默认 `20`）"},
                ],
                "request_example": '{"domain": "story", "days": 30, "min_viral_multiple": 1.2, "limit": 20, "engine": "auto"}',
                "response_example": '{"status": "success", "job_id": "scan_a1b2c3d4e5", "engine": "agy"}',
                "notes": [
                    "随后可轮询 `GET /api/story-studio/jobs/{job_id}`，也可调用 `PATCH /api/story-studio/framework-variants/{variant_id}`（`{\"action\": \"confirm\" | \"split_new\" | \"remove\"}`）或 `POST /api/story-studio/frameworks/merge` 做人工微调。",
                ],
            },
            {
                "id": "ss-ai-organize",
                "title": "AI 拆解文本为母题与细节弹药",
                "method": "POST",
                "path": "/api/story-studio/materials/ai-organize",
                "summary": "支持双模式：`split_motif_details` 走守门筛选并脱壳为 1 条母题（`motif`）+ N 条可替换细节（`detail`）；`detail_only` 仅单轮提取实操步骤/账本数字/金句作为弹药。",
                "params": [
                    {"name": "raw_text", "in": "Body", "type": "string", "required": "是", "desc": "待拆解的原始文本、逐字稿或案例正文"},
                    {"name": "domain", "in": "Body", "type": "string", "required": "否", "desc": "目标赛道 ID（默认 `story`）"},
                    {"name": "mode", "in": "Body", "type": "string", "required": "否", "desc": "`split_motif_details` | `detail_only`"},
                    {"name": "auto_save", "in": "Body", "type": "boolean", "required": "否", "desc": "是否直接落库 `story_materials`（默认 `true`）"},
                ],
                "request_example": '{"raw_text": "...", "domain": "knowledge", "mode": "detail_only", "auto_save": true}',
                "response_example": """{
  "status": "success",
  "data": {
    "decision": "detail_only",
    "motif": null,
    "details": [
      {"id": 102, "title": "先给2个反例再给目标的提示词模板", "asset_kind": "detail"}
    ]
  }
}""",
            },
        ],
    },
    {
        "id": "my-accounts",
        "num": 4,
        "title": "4. 中央选题库与多版本成稿（DSH 对接）",
        "badge": "选题工坊 · 21 个接口",
        "subtitle": "按内容模式建选题池、AI 5 闸门批量出题、1 题领用生成 N 个独立博主口吻终稿（自动召回弹药库参考）及爆款延伸裂变。",
        "callout": "DSH Desktop 推荐调用闭环：1) 每日拉取 `GET /api/my-accounts/topics/feed?days=1&status=pending&include_prompt_pack=true`；2) 缺题调 `POST /api/my-accounts/{account_id}/topics/generate`；3) 消费后回写 `PATCH /api/my-accounts/topics/{topic_id}/status`。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/my-accounts/topics/feed", "desc": "跨账号每日选题聚合总汇（支持内嵌成稿 scripts[] 与 prompt_pack_markdown）", "detail_id": "acc-feed"},
            {"method": "GET", "path": "/api/my-accounts/modes", "desc": "动态扫描 skills/account-architect/archetypes/*.md 获取可插拔内容模式"},
            {"method": "GET", "path": "/api/my-accounts/voice-bloggers", "desc": "获取已蒸馏对标口吻源列表（含 has_skill_md 与有效逐字稿数量）"},
            {"method": "GET", "path": "/api/my-accounts", "desc": "查询全部选题库（含 account_mode、positioning、绑定源及 topic_counts）"},
            {"method": "POST", "path": "/api/my-accounts", "desc": "新建选题库（支持 ref_bloggers 与 ref_x_lists 双源绑定）"},
            {"method": "PUT", "path": "/api/my-accounts/{account_id}", "desc": "修改选题库定位、内容模式、红线或绑定的对标博主/X List"},
            {"method": "DELETE", "path": "/api/my-accounts/{account_id}", "desc": "删除指定选题库及其名下选题"},
            {"method": "GET", "path": "/api/my-accounts/{account_id}/topics", "desc": "查询单个选题池的选题列表（?status=pending|saved|viral|ignored|all）"},
            {"method": "POST", "path": "/api/my-accounts/{account_id}/topics/generate", "desc": "按近 N 天全量摘要+热榜+X 情报批量生成选题", "detail_id": "acc-gen"},
            {"method": "POST", "path": "/api/my-accounts/topics/{topic_id}/produce-script", "desc": "1 选题→N 多版本精写成稿（自动检索弹药库+防克隆身份替换）", "detail_id": "acc-script"},
            {"method": "GET", "path": "/api/my-accounts/topics/{topic_id}/script", "desc": "查询某选题全部成稿版本 scripts[] 与发后效果反馈"},
            {"method": "DELETE", "path": "/api/my-accounts/scripts/{script_id}", "desc": "删除单个成稿版本并自动同步最新剩余版本回主表"},
            {"method": "PATCH", "path": "/api/my-accounts/topics/{topic_id}/status", "desc": "更新选题领用状态（pending / saved / ignored）"},
            {"method": "PATCH", "path": "/api/my-accounts/topics/{topic_id}/feedback", "desc": "记录发布效果反馈（normal / viral / flop）与复盘笔记"},
            {"method": "POST", "path": "/api/my-accounts/topics/{topic_id}/extend", "desc": "爆款延伸裂变（基于已爆母选题衍生 2~5 条子选题）"},
            {"method": "GET", "path": "/api/my-accounts/topics/{topic_id}/prompt-pack", "desc": "导出单条选题完整可粘贴 Markdown 提示词包"},
        ],
        "endpoints": [
            {
                "id": "acc-feed",
                "title": "跨账号每日选题聚合总汇",
                "method": "GET",
                "path": "/api/my-accounts/topics/feed",
                "summary": "一次拉取全库或指定筛选条件下的最新选题，支持直接附带多版本终稿 `scripts[]` 和完整创作提示词包。",
                "params": [
                    {"name": "days", "in": "Query", "type": "integer", "required": "否", "desc": "近 N 天（默认 1；0 表示不限日期）"},
                    {"name": "date", "in": "Query", "type": "string", "required": "否", "desc": "指定精确日期 `YYYY-MM-DD`（覆盖 days）"},
                    {"name": "status", "in": "Query", "type": "string", "required": "否", "desc": "`all`（默认）| `pending` | `saved` | `viral` | `ignored`"},
                    {"name": "category", "in": "Query", "type": "string", "required": "否", "desc": "按选题库赛道分类筛选"},
                    {"name": "platform", "in": "Query", "type": "string", "required": "否", "desc": "按平台筛选（如 `抖音`、`小红书`）"},
                    {"name": "account_id", "in": "Query", "type": "integer", "required": "否", "desc": "仅查指定选题库 ID"},
                    {"name": "include_script", "in": "Query", "type": "boolean", "required": "否", "desc": "是否内嵌 `scripts[]` 多账号/多角度成稿数组"},
                    {"name": "include_prompt_pack", "in": "Query", "type": "boolean", "required": "否", "desc": "是否附带完整 `prompt_pack_markdown`"},
                    {"name": "limit", "in": "Query", "type": "integer", "required": "否", "desc": "返回条数上限（1~200，默认 50）"},
                ],
                "request_example": 'curl "{BASE_URL}/api/my-accounts/topics/feed?days=1&status=pending&include_script=true"',
                "response_example": """{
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
}""",
            },
            {
                "id": "acc-gen",
                "title": "批量生成选题（近 N 天对标 + 热榜 + X 情报）",
                "method": "POST",
                "path": "/api/my-accounts/{account_id}/topics/generate",
                "summary": "读取选题池绑定的对标博主近期摘要、全网热榜与绑定 X List 高信号推文，按 5 闸门筛选准则产出最优选题。",
                "params": [
                    {"name": "account_id", "in": "Path", "type": "integer", "required": "是", "desc": "目标选题库 ID"},
                    {"name": "count", "in": "Body", "type": "integer", "required": "否", "desc": "产出条数（默认 4）"},
                    {"name": "days", "in": "Body", "type": "integer", "required": "否", "desc": "回看近 N 天对标笔记（默认 7；0 表示不限天取历史代表作）"},
                    {"name": "use_hotspots", "in": "Body", "type": "boolean", "required": "否", "desc": "是否融合近期全网热点（默认 `true`）"},
                    {"name": "focus_hint", "in": "Body", "type": "string", "required": "否", "desc": "本次临时补充方向要求"},
                    {"name": "engine", "in": "Body", "type": "string", "required": "否", "desc": "执行引擎（`cli` / `auto` / `agy` / `codex` / `openai`）"},
                ],
                "request_example": '{"count": 4, "days": 7, "use_hotspots": true, "focus_hint": "重点结合开源 Agent 新工具", "engine": "auto"}',
                "response_example": '{"status": "success", "message": "选题生成任务已启动", "task_id": "topics_gen_..."}',
            },
            {
                "id": "acc-script",
                "title": "1 选题→N 多版本口播/图文成稿（含弹药库自动召回）",
                "method": "POST",
                "path": "/api/my-accounts/topics/{topic_id}/produce-script",
                "summary": "为选定选题新增或修订独立成稿版本。后端会自动检索 `story_materials` 弹药库最多 4 条相关细节/金句作为可选参考注入，并读取所选口吻博主的 `SKILL.md`。",
                "params": [
                    {"name": "topic_id", "in": "Path", "type": "integer", "required": "是", "desc": "选题 ID"},
                    {"name": "script_id", "in": "Body", "type": "integer|null", "required": "否", "desc": "`null` 新建独立成稿版本；传整数 ID 则基于该版本按意见修订"},
                    {"name": "claimer_name", "in": "Body", "type": "string", "required": "否", "desc": "领用账号/作者名（如 `主号`）"},
                    {"name": "angle_hint", "in": "Body", "type": "string", "required": "否", "desc": "本次切入角度"},
                    {"name": "voice_blogger_id", "in": "Body", "type": "integer", "required": "否", "desc": "0 为自然口吻；正整数取对应对标博主语感+真实逐字稿锚点"},
                    {"name": "persona_override", "in": "Body", "type": "string", "required": "否", "desc": "防克隆身份/称呼/收口替换说明"},
                    {"name": "revision_feedback", "in": "Body", "type": "string", "required": "否", "desc": "修订意见（针对已有 script_id 重写时填写）"},
                ],
                "request_example": """{
  "engine": "auto",
  "script_id": null,
  "claimer_name": "主号",
  "angle_hint": "普通人低成本抄作业视角",
  "voice_blogger_id": 1,
  "persona_override": "自称阿杰，结尾引导评论区领清单"
}""",
                "response_example": '{"status": "success", "data": {"script_id": 23, "topic_id": 108, "script_content": "..."}}',
            },
        ],
    },
    {
        "id": "x-lists",
        "num": 5,
        "title": "5. X (Twitter) 海外情报监控",
        "badge": "纯 HTTP 协议 · 17 个接口",
        "subtitle": "直接复用系统代理与 `auth_token` + `ct0` Cookie 拉取 X List 时间线，自动计算收藏比与小号黑马倍数，支持批量翻/分/转素材。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/x-lists", "desc": "获取监控 List 列表、统计汇总（总推文/高收藏/黑马/星标）与凭证状态"},
            {"method": "POST", "path": "/api/x-lists", "desc": "添加监控 List（支持完整 URL 或纯数字 ID）"},
            {"method": "PUT", "path": "/api/x-lists/{list_id}", "desc": "更新 List 名称、分类、抓取页数或启用开关"},
            {"method": "DELETE", "path": "/api/x-lists/{list_id}", "desc": "删除指定监控 List"},
            {"method": "POST", "path": "/api/x-lists/auth/credentials", "desc": "免开浏览器手动保存 auth_token 与 ct0 协议凭证", "detail_id": "x-auth"},
            {"method": "GET", "path": "/api/x-lists/auth/status", "desc": "检查 X 协议凭证就绪状态与代理地址"},
            {"method": "POST", "path": "/api/x-lists/auth/open-browser", "desc": "拉起浏览器登录 X 并自动提取 Cookie 凭证（支持 close-browser）"},
            {"method": "GET", "path": "/api/x-lists/schedule", "desc": "读取定时巡检与翻页协议参数（PUT 同路径保存）"},
            {"method": "POST", "path": "/api/x-lists/sync-all", "desc": "一键异步同步全部已启用 X List（单 List 调 /{list_id}/sync）"},
            {"method": "GET", "path": "/api/x-lists/tweets", "desc": "多维筛选推文池（高收藏/黑马/AI分类/关键词/排序/分页）", "detail_id": "x-tweets"},
            {"method": "POST", "path": "/api/x-lists/tweets/ai-classify", "desc": "批量 AI 分类并生成中文一句话爆点摘要", "detail_id": "x-classify"},
            {"method": "POST", "path": "/api/x-lists/tweets/{tweet_id}/translate", "desc": "单条翻译并永久缓存至 x_tweets.text_zh（批量调 translate-batch）"},
            {"method": "PATCH", "path": "/api/x-lists/tweets/{tweet_id}/status", "desc": "更新推文状态（unread / starred / used / ignored）"},
            {"method": "POST", "path": "/api/x-lists/tweets/{tweet_id}/to-material", "desc": "一键转入对应赛道弹药库（detail 粒度，自动避开 story 污染）"},
            {"method": "GET", "path": "/api/x-lists/media-proxy", "desc": "同源代理加载 *.twimg.com 静态图与视频（支持 Range 分段）"},
        ],
        "endpoints": [
            {
                "id": "x-tweets",
                "title": "多维检索 X 海外情报推文池",
                "method": "GET",
                "path": "/api/x-lists/tweets",
                "summary": "支持按高信号阈值（收藏比 `dry_goods` / 小号黑马 `dark_horse`）、AI 类别、语种与排序方式分页查询推文。",
                "params": [
                    {"name": "list_id", "in": "Query", "type": "string", "required": "否", "desc": "指定 List ID 或 `all`"},
                    {"name": "signal", "in": "Query", "type": "string", "required": "否", "desc": "`all` | `dry_goods` | `dark_horse` | `signal_any`"},
                    {"name": "ai_category", "in": "Query", "type": "string", "required": "否", "desc": "`all` | `recommended` | `skill` | `tutorial` | `business` | `trend` | `unclassified`"},
                    {"name": "lang", "in": "Query", "type": "string", "required": "否", "desc": "`all` | `en` | `zh` | `ja`"},
                    {"name": "hide_retweets", "in": "Query", "type": "boolean", "required": "否", "desc": "是否过滤纯转发帖"},
                    {"name": "status", "in": "Query", "type": "string", "required": "否", "desc": "`active` | `starred` | `used` | `ignored` | `all`"},
                    {"name": "days", "in": "Query", "type": "integer", "required": "否", "desc": "时间窗口：`1` / `3` / `7` / `30` / `0`（不限）"},
                    {"name": "sort", "in": "Query", "type": "string", "required": "否", "desc": "`published_at` | `bookmark_ratio` | `viral_ratio` | `bookmarks` | `views`"},
                    {"name": "page / page_size", "in": "Query", "type": "integer", "required": "否", "desc": "分页页码与每页条数"},
                ],
                "request_example": 'curl "{BASE_URL}/api/x-lists/tweets?signal=signal_any&days=7&sort=bookmark_ratio&page=1&page_size=20"',
                "response_example": """{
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
}""",
            },
            {
                "id": "x-classify",
                "title": "批量 AI 分类打标与中文一句话摘要",
                "method": "POST",
                "path": "/api/x-lists/tweets/ai-classify",
                "summary": "批量扫描未分类推文，写入 `ai_category` 与中文一句话爆点 `ai_summary`。",
                "params": [
                    {"name": "list_id", "in": "Body", "type": "string", "required": "否", "desc": "目标 List ID 或 `all`"},
                    {"name": "days", "in": "Body", "type": "integer", "required": "否", "desc": "近 N 天（默认 7）"},
                    {"name": "signal", "in": "Body", "type": "string", "required": "否", "desc": "默认 `signal_any`"},
                    {"name": "limit", "in": "Body", "type": "integer", "required": "否", "desc": "单次处理上限（默认 20）"},
                    {"name": "force", "in": "Body", "type": "boolean", "required": "否", "desc": "是否重跑已有分类条目"},
                ],
                "request_example": '{"list_id": "all", "days": 7, "signal": "signal_any", "limit": 20, "force": false}',
                "response_example": '{"status": "success", "data": {"classified": 18, "skipped": 2}}',
            },
            {
                "id": "x-auth",
                "title": "保存 X 纯协议 Cookie 凭证",
                "method": "POST",
                "path": "/api/x-lists/auth/credentials",
                "summary": "直接粘贴浏览器登录态中的 `auth_token` 与 `ct0`，无需在服务器开启图形浏览器。",
                "params": [
                    {"name": "auth_token", "in": "Body", "type": "string", "required": "是", "desc": "X 账号 Cookie `auth_token`"},
                    {"name": "ct0", "in": "Body", "type": "string", "required": "是", "desc": "X 账号 CSRF Cookie `ct0`"},
                ],
                "request_example": '{"auth_token": "d6ed...4e22", "ct0": "e24b...f4ad"}',
                "response_example": '{"status": "success", "message": "X 凭证已保存"}',
            },
        ],
    },
    {
        "id": "bloggers",
        "num": 6,
        "title": "6. 对标博主大盘与快捷录入",
        "badge": "对标监控 · 26 个接口",
        "subtitle": "对标账号增删改、Apple 快捷指令分享链接秒录入、爆款笔记拉取、创作指南 `SKILL.md` 查询与爬虫触发。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/bloggers", "desc": "获取全部对标博主及其作品数、转评赞均值与最新笔记摘要"},
            {"method": "POST", "path": "/api/bloggers", "desc": "录入新对标博主/主页链接（支持抖音/小红书/B站分享口令与自动分流得到知识库）"},
            {"method": "POST", "path": "/api/bloggers/shortcut", "desc": "快捷指令 · 仅收录单条抖音视频入灵感库（支持中文多选 mode：好开头/好故事/好创意/好选题/仅收藏）", "detail_id": "blog-shortcut"},
            {"method": "POST", "path": "/api/inbox/detect-link", "desc": "识别分享文本是单条视频还是博主主页"},
            {"method": "GET", "path": "/api/inbox/items", "desc": "查询单条灵感库（支持 kind / tag / q 筛选与全部手打标签汇总）", "detail_id": "inbox-items"},
            {"method": "POST", "path": "/api/inbox/clip", "desc": "单条抖音视频入库并直接下载原视频（仅勾好开头时自动切前 15 秒）"},
            {"method": "PATCH", "path": "/api/inbox/items/{note_id}", "desc": "修改单条灵感视频的多选类型（inbox_kinds）、手打标签或备注"},
            {"method": "POST", "path": "/api/inbox/items/{note_id}/analyze", "desc": "后台异步执行前15秒开头/完整故事/剪辑脑洞拆解"},
            {"method": "POST", "path": "/api/inbox/items/{note_id}/push-topic", "desc": "仅限含「好选题」的条目：结合目标选题库及其绑定对标账号 AI 改写并推入选题库", "detail_id": "inbox-push-topic"},
            {"method": "POST", "path": "/api/notes/{note_id}/transcribe", "desc": "手动触发任意单条视频语音转录（不受博主 is_transcribe=0 限制，自动走本地或 Kaggle GPU）"},
            {"method": "POST", "path": "/api/transcribe/kaggle/test", "desc": "测试 Kaggle KGAT Token 连通性、自动识别用户名及检查 Whisper 模型缓存状态"},
            {"method": "POST", "path": "/api/transcribe/kaggle/init-cache", "desc": "在 Kaggle CPU 容器一次性构建私有 faster-whisper 模型缓存（不耗 GPU 额度）"},
            {"method": "GET", "path": "/api/inbox/jobs/{job_id}", "desc": "轮询单条灵感拆解或改写推入任务进度"},
            {"method": "POST", "path": "/api/inbox/items/{note_id}/save-to-details", "desc": "将开头或创意拆解结果转存进细节库"},
            {"method": "POST", "path": "/api/inbox/items/{note_id}/follow-author", "desc": "顺手一键关注原作者转正为长期对标博主"},
            {"method": "DELETE", "path": "/api/inbox/items/{note_id}", "desc": "删除单条灵感视频并清理本地 MP4 文件"},
            {"method": "DELETE", "path": "/api/bloggers/{blogger_id}", "desc": "删除对标博主及相关本地缓存"},
            {"method": "PUT", "path": "/api/bloggers/{blogger_id}/category", "desc": "修改博主分类（另有 /name, /home_url, /platform, /is_transcribe, /biji_url）"},
            {"method": "GET", "path": "/api/bloggers/{name}/notes", "desc": "获取指定博主的爆款作品列表（支持排序与逐字稿/AI摘要）", "detail_id": "blog-notes"},
            {"method": "GET", "path": "/api/bloggers/{name}/skill_md", "desc": "读取已蒸馏的标准创作指南 SKILL.md（支持 ?mode=A|B）"},
            {"method": "GET", "path": "/api/bloggers/{name}/distill", "desc": "读取单博主深度蒸馏结构化数据"},
            {"method": "GET", "path": "/api/notes/all", "desc": "获取所有博主作品总览时间轴（含 AI 摘要与得到原文链接）"},
            {"method": "POST", "path": "/api/crawl/run", "desc": "手动触发博主主页采集与增量同步"},
        ],
        "endpoints": [
            {
                "id": "blog-shortcut",
                "title": "快捷指令 · 收录单条抖音视频（独立接口）",
                "method": "POST",
                "path": "/api/bloggers/shortcut",
                "summary": "仅用于收录**单条抖音视频**入「单条灵感库」（与 `POST /api/inbox/clip` 等价；录入对标博主主页请用 `POST /api/bloggers`）。**日常无需填写 `auto_analyze`**，系统直接按 `mode` 自动分流：`仅收藏`＝只存链接与标签；纯 `好选题`＝抓前 20 条热评 + 进 Kaggle 周期攒批队列（不下 MP4）；纯 `好开头` 或 `好开头 + 好选题`＝切前 15 秒拆开头（含 `好选题` 时同步抓热评并进 Kaggle 队列）；只勾 `好故事`＝下全片完整拉片并回写字幕；只勾 `好创意`＝下全片拆剪辑/脑洞并回写字幕；同时勾 `好故事 + 好创意`（无论顺序与是否叠加其他标签）＝下全片按 **2 步依次跑「完整拉片 + 剪辑脑洞拆解」** 并回写字幕（含 `好选题` 时同步抓热评，不重复进 Kaggle）。仅在显式传 `auto_analyze: false` 时强制仅存链接。",
                "params": [
                    {"name": "text", "in": "Body", "type": "string", "required": "是", "desc": "直接粘贴的抖音单条视频分享口令或 `/video/` 链接"},
                    {"name": "mode", "in": "Body", "type": "string|array", "required": "否", "desc": "单条视频分类（**支持多选**，逗号分隔字符串或数组）：`好开头`（hook，单独选时下载切前 15 秒）| `好故事`（story，全片）| `好创意`（idea，全片）| `好选题`（topic，解锁改写推入选题库）| `AI找的`（ai_pick，AI 探索专用隔离分类，不下 MP4、抓热评并入转录队列）| `仅收藏`（默认，inbox）"},
                    {"name": "tags", "in": "Body", "type": "string|array", "required": "否", "desc": "手打分类标签（支持中文逗号/顿号/空格分隔，如 `婆媳,神转场`）"},
                    {"name": "note", "in": "Body", "type": "string", "required": "否", "desc": "可选备注（如“开头摔碗特写很绝”）"},
                    {"name": "auto_analyze", "in": "Body", "type": "boolean|string", "required": "否", "desc": "**无需填写**（默认按 `mode` 自动分流）。仅在想强制纯书签保存时传 `false`（不下载、不抓评、不入转录队列、不拆解）。"},
                ],
                "request_example": """{
  "text": "8- 长按复制此条消息，打开抖音搜索 https://v.douyin.com/xxxxx/",
  "mode": ["好开头", "好选题"],
  "tags": "婆媳,神转场",
  "note": "开头摔碗特写很抓人"
}""",
                "response_example": """{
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
}""",
            },
            {
                "id": "inbox-items",
                "title": "查询单条灵感库列表与手打标签汇总",
                "method": "GET",
                "path": "/api/inbox/items",
                "summary": "按固定类型（好开头/好故事/好创意/仅收藏）、自定义手打标签及关键词筛选单条视频，同时返回各类型计数与去重标签清单。",
                "params": [
                    {"name": "kind", "in": "Query", "type": "string", "required": "否", "desc": "`all`（默认）| `hook` | `story` | `idea` | `topic` | `ai_pick` | `inbox`（也支持中文）"},
                    {"name": "tag", "in": "Query", "type": "string", "required": "否", "desc": "按单个手打标签精确筛选"},
                    {"name": "q", "in": "Query", "type": "string", "required": "否", "desc": "搜索标题、备注、作者、标签、逐字稿或拆解内容"},
                ],
                "request_example": 'curl "{BASE_URL}/api/inbox/items?kind=hook&tag=%E5%A9%86%E5%AA%B3"',
                "response_example": """{
  "status": "success",
  "data": {
    "items": [],
    "counts": {"all": 4, "hook": 1, "story": 1, "idea": 1, "topic": 1, "ai_pick": 0, "inbox": 0},
    "all_tags": [{"tag": "婆媳", "count": 2}]
  }
}""",
            },
            {
                "id": "inbox-ai-picks",
                "title": "AI 探索批量投喂「AI找的」独立分类（不下 MP4 / 统一攒批转录）",
                "method": "POST",
                "path": "/api/inbox/ai-picks",
                "summary": "供外部自主探索 Agent 批量提交精选视频到独立 `ai_pick`（🤖 AI找的）分类，绝不混入人工 `好开头 / 好故事 / 好创意 / 好选题`。默认不下载 MP4、自动抓前 20 条热评，并**立即触发一次批量转录**（同时置位 `manual_transcribe_event` 与 `transcribe_trigger_event`，Kaggle 模式下也会跳过 60 分钟等待直接发车）。",
                "params": [
                    {"name": "items", "in": "Body", "type": "array", "required": "是", "desc": "精选视频数组（单次 1~10 条），每项含 `url` 或 `aweme_id`（二选一），可选 `tags` 与 `note`"},
                    {"name": "enqueue_transcribe", "in": "Body", "type": "boolean", "required": "否", "desc": "是否加入语音转录队列（默认 `true`）"},
                    {"name": "trigger_batch_now", "in": "Body", "type": "boolean", "required": "否", "desc": "入队完成后是否立即唤醒转录 worker 并强制发车（默认 `true`；传 `false` 则等待周期攒批）"},
                ],
                "request_example": """{
  "items": [
    {"aweme_id": "7722100665928944947", "tags": ["省钱陷阱", "算账"], "note": "6.2万赞，探讨越省钱越穷"}
  ],
  "enqueue_transcribe": true,
  "trigger_batch_now": true
}""",
                "response_example": """{
  "status": "success",
  "total": 1,
  "succeeded": 1,
  "failed": 0,
  "triggered_transcribe": true,
  "items": [],
  "errors": []
}""",
            },
            {
                "id": "inbox-push-topic",
                "title": "将「好选题」灵感结合对标账号 AI 改写并推入选题库",
                "method": "POST",
                "path": "/api/inbox/items/{note_id}/push-topic",
                "summary": "仅允许 `inbox_kinds` 包含 `topic`（好选题）的条目调用（否则返回 400）。后台异步读取目标选题库（`my_accounts`）定位及已绑定对标博主（`SKILL.md` + 高赞标题），清洗原视频 `#话题` 噪声后用 LLM 改写成原生 6 维新选题卡写入 `my_account_topics`，并把推入记录写入 `inbox_analysis_json.pushed_topics`。通过 `GET /api/inbox/jobs/{job_id}` 轮询结果。",
                "params": [
                    {"name": "note_id", "in": "Path", "type": "string", "required": "是", "desc": "单条灵感视频 ID"},
                    {"name": "account_id", "in": "Body", "type": "integer", "required": "是", "desc": "目标选题库 ID（来自 `GET /api/my-accounts`）"},
                    {"name": "extra_angle", "in": "Body", "type": "string", "required": "否", "desc": "本次额外切入角度补充"},
                    {"name": "engine", "in": "Body", "type": "string", "required": "否", "desc": "LLM 引擎，默认 `auto`"},
                    {"name": "model", "in": "Body", "type": "string", "required": "否", "desc": "指定模型名称（可选）"},
                ],
                "request_example": """{
  "account_id": 2,
  "extra_angle": "聚焦普通打工人避坑视角"
}""",
                "response_example": """{
  "status": "success",
  "job_id": "ptp_a1b2c3d4e5",
  "account_name": "商业财经主号"
}""",
            },
            {
                "id": "blog-notes",
                "title": "获取指定博主的爆款作品列表",
                "method": "GET",
                "path": "/api/bloggers/{name}/notes",
                "summary": "读取单博主作品与逐字稿，支持按点赞、最新、收藏、评论排序。",
                "params": [
                    {"name": "name", "in": "Path", "type": "string", "required": "是", "desc": "博主名称"},
                    {"name": "limit", "in": "Query", "type": "integer", "required": "否", "desc": "最大返回条数（默认 50）"},
                    {"name": "sort", "in": "Query", "type": "string", "required": "否", "desc": "`likes`（默认）| `latest` | `collects` | `comments`"},
                ],
                "request_example": 'curl "{BASE_URL}/api/bloggers/%E6%8B%BE%E5%85%89%E6%95%85%E4%BA%8B%E9%A6%86/notes?limit=20&sort=likes"',
                "response_example": """[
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
]""",
            },
        ],
    },
    {
        "id": "distill-flow",
        "num": 7,
        "title": "7. 核心蒸馏自动化流（Codex / CLI 对接）",
        "badge": "自动化闭环 · 5 个接口",
        "subtitle": "实现「待办发现 -> 拉取分析底稿 -> CLI 推理 -> 上传 HTML 报告与 `SKILL.md`」的完整无人值守对接。",
        "callout": "标准外部智能体调度顺序：1) `GET /api/distill/pending_tasks` 或按需唤醒 `POST /api/blogger/distill/run`；2) `GET /api/distill/pending_tasks/{blogger_name}/content` 取上下文；3) `POST /api/distill/upload` 回传结果入库。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/distill/pending_tasks", "desc": "扫描所有已生成底稿但尚未最终落盘诊断的博主任务"},
            {"method": "GET", "path": "/api/distill/pending_tasks/{blogger_name}/content", "desc": "拉取指定博主 AI 蒸馏底稿完整 Markdown 正文", "detail_id": "distill-content"},
            {"method": "POST", "path": "/api/distill/upload", "desc": "回传最终 HTML 报告与 SKILL.md，写入 SQLite 主表与 output/bloggers/", "detail_id": "distill-upload"},
            {"method": "POST", "path": "/api/blogger/distill/run", "desc": "异步唤醒本地智能体 CLI 对指定博主执行深度对标蒸馏或诊断"},
            {"method": "POST", "path": "/api/hothook/teardown", "desc": "异步唤醒智能体对单篇爆款视频运行黄金3秒钩子拆解"},
        ],
        "endpoints": [
            {
                "id": "distill-content",
                "title": "拉取博主蒸馏底稿正文",
                "method": "GET",
                "path": "/api/distill/pending_tasks/{blogger_name}/content",
                "summary": "获取整理好的博主作品统计、逐字稿与热评集合，作为大模型蒸馏的 Context 输入。",
                "params": [
                    {"name": "blogger_name", "in": "Path", "type": "string", "required": "是", "desc": "博主昵称（如 `拾光故事馆`）"},
                ],
                "request_example": 'curl "{BASE_URL}/api/distill/pending_tasks/%E6%8B%BE%E5%85%89%E6%95%85%E4%BA%8B%E9%A6%86/content"',
                "response_example": '{"blogger": "拾光故事馆", "content": "# 拾光故事馆 AI蒸馏底稿\\n\\n## 爆款笔记列表..."}',
            },
            {
                "id": "distill-upload",
                "title": "回传 HTML 报告与 SKILL.md",
                "method": "POST",
                "path": "/api/distill/upload",
                "summary": "大模型提炼完成后回传报告与规范文件（已全面停用 `SOUL.md`），系统自动存入 `blogger_distilled` 并归档至 `output/bloggers/{id}_{safe_name}/`。",
                "params": [
                    {"name": "blogger", "in": "Body", "type": "string", "required": "是", "desc": "博主昵称（支持前缀匹配）"},
                    {"name": "mode", "in": "Body", "type": "string", "required": "否", "desc": "`A`（对标模式，默认）| `B`（账号诊断模式）"},
                    {"name": "report_html", "in": "Body", "type": "string", "required": "是", "desc": "HTML 可视化报告源码"},
                    {"name": "skill_md", "in": "Body", "type": "string", "required": "是", "desc": "包含口吻与骨架规范的 SKILL.md 全文"},
                    {"name": "is_transcribe", "in": "Body", "type": "integer", "required": "否", "desc": "是否开启语音转录（1 开启 / 0 关闭）"},
                ],
                "request_example": """{
  "blogger": "拾光故事馆",
  "mode": "A",
  "report_html": "<!DOCTYPE html><html>...</html>",
  "skill_md": "# 拾光故事馆创作指南...",
  "is_transcribe": 1
}""",
                "response_example": '{"status": "success", "message": "已同步归档至 SQLite 与 output/bloggers/"}',
            },
        ],
    },
    {
        "id": "trends-knowledge",
        "num": 8,
        "title": "8. 全网热点、思维模型与行业探索",
        "badge": "情报源 · 9 个接口",
        "subtitle": "飞书近 3 天热搜集群、思维模型方法论库、行业快讯与 AI 探索细分赛道。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/trending", "desc": "获取近 3 天全网热搜、跨平台事件共振簇与赛道交集分析", "detail_id": "tk-trending"},
            {"method": "POST", "path": "/api/trending/sync", "desc": "手动触发飞书多维表格近 3 天热搜同步"},
            {"method": "GET", "path": "/api/knowledge", "desc": "检索沉淀的思维模型卡片（支持 niche 赛道与 q 关键词）"},
            {"method": "POST", "path": "/api/knowledge", "desc": "写入一条结构化思维模型卡片", "detail_id": "tk-knowledge-post"},
            {"method": "GET", "path": "/api/news", "desc": "获取行业快讯缓存列表"},
            {"method": "GET", "path": "/api/niches-exploration", "desc": "获取 AI 探索发散出的高潜细分赛道库"},
            {"method": "POST", "path": "/api/niches-exploration/refresh", "desc": "触发新一轮赛道探索发散"},
            {"method": "POST", "path": "/api/douyin/search", "desc": "抖音协议关键词实搜对标账号与爆款"},
            {"method": "POST", "path": "/api/douyin/comments", "desc": "抖音协议拉取单条视频高赞一级评论（默认前 20 条，上限 50）", "detail_id": "tk-douyin-comments"},
        ],
        "endpoints": [
            {
                "id": "tk-trending",
                "title": "查询全网热点与共振簇",
                "method": "GET",
                "path": "/api/trending",
                "summary": "获取飞书同步的近 3 天热榜，支持过滤极客技术噪音与低价值热搜。",
                "params": [
                    {"name": "date", "in": "Query", "type": "string", "required": "否", "desc": "日期 `YYYY-MM-DD` 或 `all`（默认）"},
                    {"name": "include_geek", "in": "Query", "type": "boolean", "required": "否", "desc": "是否包含极客论坛源（默认 `false`）"},
                    {"name": "hide_noise", "in": "Query", "type": "boolean", "required": "否", "desc": "是否屏蔽低价值噪音（默认 `true`）"},
                    {"name": "domain / emotion / topic_value / q", "in": "Query", "type": "string", "required": "否", "desc": "按领域、情绪、选题评级（如 `S级-必蹭爆点`）或关键词检索"},
                ],
                "request_example": 'curl "{BASE_URL}/api/trending?date=all&hide_noise=true"',
                "response_example": """{
  "status": "success",
  "meta": {"total_count": 1730},
  "stats": {"s_tier_count": 14},
  "clusters": [{"cluster_title": "...", "heat_sum": 9800000, "items_count": 4}],
  "items": [{"id": 501, "title": "...", "source": "微博热搜", "rank_num": 2, "topic_value": "S级-必蹭爆点"}]
}""",
            },
            {
                "id": "tk-knowledge-post",
                "title": "新增一条思维模型卡片",
                "method": "POST",
                "path": "/api/knowledge",
                "summary": "结构化写入一条创作或商业洞察卡片，供写作参考检索。",
                "params": [
                    {"name": "topic", "in": "Body", "type": "string", "required": "是", "desc": "模型标题"},
                    {"name": "niche", "in": "Body", "type": "string", "required": "否", "desc": "适用赛道"},
                    {"name": "insight", "in": "Body", "type": "string", "required": "是", "desc": "核心洞察"},
                    {"name": "pitfall", "in": "Body", "type": "string", "required": "否", "desc": "常见误区/避坑点"},
                    {"name": "analogy", "in": "Body", "type": "string", "required": "否", "desc": "大白话类比"},
                ],
                "request_example": '{"topic": "黄金三秒反差钩子", "niche": "故事剧情", "insight": "开篇直接抛反常物件", "pitfall": "别先铺垫背景", "analogy": "先给结果再说过程"}',
                "response_example": '{"status": "success", "id": 42}',
            },
            {
                "id": "tk-douyin-comments",
                "title": "拉取单条抖音视频高赞评论",
                "method": "POST",
                "path": "/api/douyin/comments",
                "summary": "通过抖音协议拉取单条作品的高赞一级评论，同时返回基础作品信息与互动统计，适合探索与选题采集。",
                "params": [
                    {"name": "url", "in": "Body", "type": "string", "required": "二选一", "desc": "抖音单条视频分享口令或 `/video/` 链接"},
                    {"name": "aweme_id", "in": "Body", "type": "string", "required": "二选一", "desc": "裸视频 ID（未传 `url` 时自动拼为标准视频链接）"},
                    {"name": "max_comments", "in": "Body", "type": "integer", "required": "否", "desc": "拉取高赞一级评论条数（默认 `20`，范围 `1~50`）"},
                ],
                "request_example": '{"aweme_id": "7722479513137652089", "max_comments": 20}',
                "response_example": """{
  "status": "success",
  "aweme_id": "7722479513137652089",
  "work_url": "https://www.douyin.com/video/7722479513137652089",
  "title": "月薪6000普通人照样能实现财务自由！",
  "author": "熊猫存钱记",
  "statistics": {"likes": 10044, "collects": 1200, "comments": 180, "shares": 95},
  "count": 20,
  "comments": [{"nickname": "...", "content": "...", "likes": 320}],
  "comments_error": ""
}""",
            },
        ],
    },
    {
        "id": "ops-settings",
        "num": 9,
        "title": "9. 任务日志、提示词与系统配置",
        "badge": "运维管理 · 14 个接口",
        "subtitle": "全链路异步任务运行监控、提示词热更新、系统参数读写（原子锁防覆盖）及智能体 CLI 授权模型管理。",
        "endpoint_grid": [
            {"method": "GET", "path": "/api/task-runs", "desc": "统一任务运行日志（早报生成、选题生成、蒸馏、爬虫、X 同步等）", "detail_id": "ops-tasks"},
            {"method": "GET", "path": "/api/task-runs/{task_id}", "desc": "查询单条任务详情、input/output 与日志正文（?full=true 拉全量）"},
            {"method": "POST", "path": "/api/task-runs/{task_id}/cancel", "desc": "中止运行中或排队中任务（清理已完成任务调 /clear）"},
            {"method": "GET", "path": "/api/prompts", "desc": "读取全部可热更新的系统 AI 提示词列表与默认值"},
            {"method": "PUT", "path": "/api/prompts/{prompt_id}", "desc": "热更新指定提示词（无需重启后端即时生效；/reset 恢复单条默认）", "detail_id": "ops-prompt"},
            {"method": "GET", "path": "/api/settings", "desc": "读取系统配置（代理、OpenAI 接口、每日早报预生成时间等）"},
            {"method": "POST", "path": "/api/settings", "desc": "增量合并保存系统配置（支持仅传部分字段，不会清空其他设置）"},
            {"method": "GET", "path": "/api/auth/status", "desc": "查看 Google agy / OpenAI codex CLI 授权登录状态"},
            {"method": "GET", "path": "/api/auth/cli/models", "desc": "拉取 CLI 底层真实可用模型清单（?provider=google|openai）"},
            {"method": "GET", "path": "/api/biji/accounts", "desc": "读取已配置的 Get 笔记（得到）账号池与配额使用情况"},
        ],
        "endpoints": [
            {
                "id": "ops-tasks",
                "title": "查询全链路任务运行日志",
                "method": "GET",
                "path": "/api/task-runs",
                "summary": "查看全部后台任务的成功、失败、耗时及实时执行进度。",
                "params": [
                    {"name": "category", "in": "Query", "type": "string", "required": "否", "desc": "`all`（默认）| `ai_gen` | `distill` | `crawl`"},
                    {"name": "status", "in": "Query", "type": "string", "required": "否", "desc": "按状态筛选（`running` / `success` / `failed` / `cancelled`）"},
                    {"name": "only_failed", "in": "Query", "type": "boolean", "required": "否", "desc": "是否只看失败任务"},
                    {"name": "q", "in": "Query", "type": "string", "required": "否", "desc": "关键词检索任务名称或目标"},
                    {"name": "limit", "in": "Query", "type": "integer", "required": "否", "desc": "条数上限（1~200）"},
                ],
                "request_example": 'curl "{BASE_URL}/api/task-runs?category=ai_gen&limit=20"',
                "response_example": """{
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
}""",
            },
            {
                "id": "ops-prompt",
                "title": "热更新单条 AI 提示词",
                "method": "PUT",
                "path": "/api/prompts/{prompt_id}",
                "summary": "修改任意业务模块的系统提示词模板并即时写入 SQLite，下一次 AI 调用立即生效。",
                "params": [
                    {"name": "prompt_id", "in": "Path", "type": "string", "required": "是", "desc": "如 `daily_briefing_story`、`daily_briefing_curate`、`story_split_motif`"},
                    {"name": "content", "in": "Body", "type": "string", "required": "是", "desc": "新的提示词全文"},
                ],
                "request_example": '{"content": "你是一名资深短视频主编..."}',
                "response_example": '{"status": "success", "data": {"id": "daily_briefing_story", "is_custom": true}}',
            },
        ],
    },
    {
        "id": "status-codes",
        "num": 10,
        "title": "10. 状态码与排查说明",
        "badge": "HTTP 状态码",
        "subtitle": "常见响应状态码含义、Pydantic 参数校验报错格式及异步任务排错建议。",
        "tables": [
            {
                "title": "HTTP 状态码对照表",
                "columns": ["状态码", "含义", "常见触发场景", "排查与处理建议"],
                "rows": [
                    ["200", "OK", "请求处理成功（部分内部跳过会在 body 返回 status: skipped）", "按 JSON 结构读取 data 或业务字段"],
                    ["400", "Bad Request", "业务规则校验失败（如空标题、内置赛道禁止删除、未建选题池）", "读取 response.detail 提示信息调整输入"],
                    ["404", "Not Found", "指定博主 / 任务 / 赛道 / 素材 ID 不存在", "先调列表接口核对真实 ID 或刷新看板缓存"],
                    ["422", "Unprocessable Entity", "FastAPI Pydantic 字段类型不符、枚举值越界或缺少必填项", "核对 detail[].loc 指出缺失或类型错误的字段"],
                    ["500", "Internal Server Error", "底层 CLI/OpenAI API 超时、代理断连或内部运行异常", "查看右上角「任务日志」对应失败记录及报错堆栈"],
                ],
            }
        ],
        "endpoints": [
            {
                "id": "error-samples",
                "title": "典型错误响应与交互式文档入口",
                "method": "GET",
                "path": "/docs",
                "summary": "FastAPI 原生 Swagger UI 在线调试入口（另有 `/redoc` 只读规范文档）。以下为 400 与 422 典型返回格式示例。",
                "params": [],
                "request_example": 'curl "{BASE_URL}/openapi.json"',
                "response_example": """// HTTP 400 业务校验失败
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
}""",
            }
        ],
    },
]


def get_structured_api_docs() -> Dict[str, Any]:
    """返回结构化全站 API 文档，供前端 Flow2API 风格卡片文档页渲染。"""
    endpoint_total = 0
    for ch in API_DOCS_CATALOG:
        grid = ch.get("endpoint_grid") or []
        eps = ch.get("endpoints") or []
        endpoint_total += len(grid) if grid else len(eps)
    return {
        "version": "2026-12-17",
        "title": "博主蒸馏器 · 系统对外与工作台接口文档",
        "total_chapters": len(API_DOCS_CATALOG),
        "total_documented_endpoints": endpoint_total,
        "chapters": API_DOCS_CATALOG,
    }


def render_catalog_to_markdown(base_url: str = "http://192.168.110.30:8899") -> str:
    """将结构化目录导出为标准 Markdown 文档，写入 api_documentation.md 保持单源同步。"""
    lines: List[str] = [
        "# 博主蒸馏器 · 系统对外与工作台 API 文档",
        "",
        "本文档由 `api_docs_catalog.py` 单一数据源生成，覆盖每日精选早报、可插拔赛道、素材工坊、中央选题库、X 海外情报、对标博主、核心蒸馏流、全网热点与任务运维全部最新接口。",
        "",
        f"默认服务调用地址（Base URL）：`{base_url}`",
        "",
        "---",
        "",
    ]

    for ch in API_DOCS_CATALOG:
        sub = str(ch.get("subtitle") or "").replace("{BASE_URL}", base_url)
        lines.append(f"## {ch['title']}")
        lines.append("")
        if sub:
            lines.append(sub)
            lines.append("")
        if ch.get("callout"):
            lines.append("> [!TIP]")
            lines.append(f"> {ch['callout']}")
            lines.append("")

        if ch.get("endpoint_grid"):
            lines.append("### 接口速查清单")
            lines.append("")
            lines.append("| 方法 | 接口路径 | 说明 |")
            lines.append("|---|---|---|")
            for row in ch["endpoint_grid"]:
                lines.append(f"| `{row['method']}` | `{row['path']}` | {row['desc']} |")
            lines.append("")

        for tbl in ch.get("tables") or []:
            if tbl.get("title"):
                lines.append(f"### {tbl['title']}")
                lines.append("")
            cols = tbl.get("columns") or []
            if cols:
                lines.append("| " + " | ".join(cols) + " |")
                lines.append("|" + "|".join(["---"] * len(cols)) + "|")
                for r in tbl.get("rows") or []:
                    cells = [str(c).replace("{BASE_URL}", base_url).replace("|", "\\|") for c in r]
                    lines.append("| " + " | ".join(cells) + " |")
                lines.append("")

        for ep in ch.get("endpoints") or []:
            lines.append(f"### {ep['title']}")
            lines.append("")
            lines.append(f"* **HTTP 方法**：`{ep['method']}`")
            lines.append(f"* **接口路径**：`{ep['path']}`")
            if ep.get("summary"):
                lines.append(f"* **接口说明**：{ep['summary']}")
            lines.append("")
            params = ep.get("params") or []
            if params:
                lines.append("| 字段 | 位置 | 类型 | 必填 | 说明 |")
                lines.append("|---|---|---|---|---|")
                for p in params:
                    lines.append(f"| `{p['name']}` | {p['in']} | `{p['type']}` | {p['required']} | {p['desc']} |")
                lines.append("")
            req_ex = str(ep.get("request_example") or "").replace("{BASE_URL}", base_url).strip()
            if req_ex:
                lang = "json" if req_ex.startswith("{") or req_ex.startswith("[") else "bash"
                lines.append("**请求示例：**")
                lines.append(f"```{lang}")
                lines.append(req_ex)
                lines.append("```")
                lines.append("")
            res_ex = str(ep.get("response_example") or "").replace("{BASE_URL}", base_url).strip()
            if res_ex:
                lines.append("**响应格式：**")
                lines.append("```json")
                lines.append(res_ex)
                lines.append("```")
                lines.append("")
            for nt in ep.get("notes") or []:
                lines.append(f"- {nt}")
            if ep.get("notes"):
                lines.append("")

        lines.append("---")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"

