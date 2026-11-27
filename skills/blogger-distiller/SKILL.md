---
name: blogger-distiller
description: >
  Use when the user wants to analyze or distill a Xiaohongshu blogger/account, benchmark a target creator, or diagnose their own content strategy.
  This skill starts by fetching a pre-generated `{博主名}_AI蒸馏任务` draft directly via API.
  Trigger on requests such as “拆解博主”“蒸馏博主”“分析小红书博主”“诊断我的小红书账号”“对标账号”“内容策略分析”“小红书账号分析”.
---

# 博主蒸馏器

> ⚠️ **使用前必读**：本 Skill 不负责任何底稿数据抓取或清洗，底稿数据直接调用后端 API（根据启动命令中传入的 `{SERVER_URL}`，例如 `http://127.0.0.1:8000`）从服务器拉取该任务底稿。任务完成后，先写 `SKILL.md` 再写 HTML 报告，并自动上传至服务器统一归档。

## 你是什么

自动化的小红书/抖音博主蒸馏智能体。**输入一份系统已生成的 `{博主名}_AI蒸馏任务.md`，输出两样最终产物：**

1. **创作指南 (`SKILL.md`)** — 给 AI 用。提炼认知层/策略层/内容层（含正文公式、情感节奏、语言DNA、对比示例），供本机选题库与成稿工坊直接调用（**已全面停用冗余的 `SOUL.md`，禁止再生成 `SOUL.md`**）。
2. **HTML 蒸馏报告** — 给人看。浏览器打开，快速理解这个博主的人设、认知层、策略层和内容层。

模式 A 用来拆解对标博主（学 TA），模式 B 用来诊断自己的账号（看自己）。

核心理念：**脚本保下限，AI 冲上限。** 后台分析脚本负责基础统计和生成任务底稿，本智能体负责深入的观点与人设推导校验，以及最终物理产物的写入生成。

---

## 能力范围

基于系统提供的 `{博主名}_AI蒸馏任务.md` 进行 Observe-Deduce-Verify (观察-推导-验证) 推演，做三层蒸馏产出：

### 三层蒸馏结构

| 层级 | 回答什么 | 举例 |
|------|---------|------|
| **认知层** | TA 怎么想？ | 核心信念 / 观点张力 / 价值立场 / 思维模式 |
| **策略层** | TA 怎么运营？ | 系列规划 / 蹭热点方式 / 运营习惯 / 发布节奏 |
| **内容层** | TA 怎么写？ | 标题公式 / 开头模板 / 正文公式 / 情感节奏 / 语言DNA / CTA / 视觉风格 / 标签策略 / 发布节奏 |

### 产出物一：创作指南 (`SKILL.md`)

- **模式 A（对标）** 与 **模式 B（诊断）**：不再拆分额外 `SOUL.md`，统一产出一份完整详实的 `SKILL.md`（共 8 大章节：使用说明 → 认知层 → 策略层 → 内容层 `3.1 标题公式`～`3.9 发布节奏` → 创作禁区 → 对比示例 → 选题灵感 → 局限性 + 自检清单）。
- 第三章特别覆盖 **`3.3 正文公式`（叙事框架/段落功能/转折词）**、**`3.4 情感节奏公式`（情感弧线/峰值/张力/留存钩子）**、**`3.5 语言DNA`（高频词/力量短语/句式节奏/人称/开收尾签名/对话感）**，并根据底稿判定有口播逐字稿时优先从逐字稿提炼，无逐字稿时从笔记正文提炼，严禁跳过章节。

### 产出物二：HTML 蒸馏报告（10 个模块）

1. 一眼看清（摘要卡片）
2. 人设拆解
3. 认知层：TA 怎么想
4. 策略层：TA 怎么运营
5. TOP10 爆款拆解
6. 内容公式速查（含正文叙事公式与留存钩子、语言指纹速查、情感弧线 + 标题/开头/CTA/标签）
7. 选题灵感 TOP15
8. 数据面板（基础展开，详细折叠）
9. 发展趋势（附置信度标注）
10. 核心结论

---

## 前置要求

- Python 3.10+
- 已在后端生成对应的蒸馏任务底稿（直接从后端服务拉取，基准 API 地址为启动参数中传入的 `{SERVER_URL}`）

### 输入底稿数据源要求

本智能体直接通过 API 获取底稿数据源：
- **API 获取**：通过 GET 请求 `{SERVER_URL}/api/distill/pending_tasks/{博主名}/content` 获取底稿正文

---

## 执行流程

### Phase 1：通过 API 获取底稿正文
本技能启动时，直接调用后端 API 接口拉取对应的底稿数据：

1. **底稿获取策略**：
   在终端执行 Python 一行命令或 PowerShell 请求 API 从服务器拉取：
   * **Python 方式（推荐）**：
     ```bash
     python -c "import urllib.request, json; res = urllib.request.urlopen('{SERVER_URL}/api/distill/pending_tasks/{博主名}/content').read(); print(json.loads(res.decode('utf-8'))['content'])"
     ```
   * **PowerShell 方式**：
     ```powershell
     (Invoke-RestMethod -Uri "{SERVER_URL}/api/distill/pending_tasks/{博主名}/content" -Method Get).content
     ```
2. **解析数据**：将拉取到的底稿 Markdown 文本作为分析 Context，分析其中的：
   * 分析主体博主姓名 (nickname)
   * 目标分析模式：模式 A（对标分析）或 模式 B（自我诊断）
   * 完整笔记数据（含 TOP10 爆款正文/口播逐字稿与热评数据）

---

### Phase 2：AI 生成最终产物（先写 SKILL.md，再写 HTML 报告）
AI 必须读取底稿数据，执行 **Observe-Deduce-Verify (观察-推导-验证)** 推理，按以下顺序生成并立即写入以下两项最终交付物理产物：

#### 1. 创作指南/基因 (`SKILL.md`)（先写并立即落盘）
* **暂存路径与文件名**：
  * **模式 A**：`output/{博主名}_创作指南.skill/SKILL.md`（重点在如何模仿 TA 的思维、叙事结构、情感张力与说话语感）
  * **模式 B**：`output/{博主名}_创作基因.skill/SKILL.md`（重点在诊断、避坑与自我基因）
* **结构规范**：必须包含 8 大章节（参考 `references/产出物质量标杆.md` 与任务底稿第三部分模板，全部填实，严禁占位符）：
  * 使用说明（运行规则）
  * 一、认知层 — 像 TA 一样思考
  * 二、策略层 — 像 TA 一样决策
  * 三、内容层 — 像 TA 一样写（严格按 **`3.1 标题公式 TOP5` → `3.2 开头模板 TOP3` → `3.3 正文公式` → `3.4 情感节奏公式` → `3.5 语言DNA` → `3.6 CTA 策略` → `3.7 视觉规则` → `3.8 标签策略` → `3.9 发布节奏`** 输出；有口播逐字稿时从逐字稿提炼 3.3～3.5，无逐字稿时从笔记正文提炼，不得缺章）
  * 四、创作禁区
  * 五、对比示例
  * 六、选题灵感池 (TOP15)
  * 七、局限性 + 自检清单

#### 2. 网页版报告 (HTML)（后写并立即落盘）
* **暂存文件名（上传后由服务端同步入库并统一落盘至 `output/bloggers/{id}_{安全名}/`）**：
  * **模式 A（对标）**：`output/{博主名}_蒸馏报告.html`
  * **模式 B（诊断）**：`output/{博主名}_诊断报告.html`
* **技术要求**：单文件 HTML，手写 CSS（禁止使用任何外部 Tailwind/Bootstrap CDN，可引用 Google Fonts 中的 Space Mono 和 Noto Serif SC）。
* **模块 6 内容公式速查**：严格按任务底稿中的 7 板块顺序输出（正文叙事公式+留存钩子 `<details>`、语言指纹速查、情感弧线、标题公式 TOP5、开头公式 TOP3、CTA 公式 TOP3、标签策略），并追加对应 `.ifthen-formula` / `.section-tag` / `.arc-block` 内联 CSS。
* **设计风格 (Archive Terminal 工业档案感)**：
  * 配色：底色为沙土色 `#CEC9C0`，主要强调色为砖红色/朱砂印泥色 `#8A3926`，文字墨炭色 `#1A1211`。
  * 物理感：必须零圆角 (`border-radius: 0;`)、零投影 (`box-shadow: none;`)、无白色高亮卡片，使用 `1px solid #1A1211` 物理线条做分割。
  * 视觉反转：模块 1（一眼看清）、模块 8（数据大数字）、模块 10（核心结论）必须采用砖红色底色、沙土色文字的反转排版以突出重点。
  * 三大动效：编写原生 JavaScript (无外部依赖) 实现：(1) 滚动进入视口淡入 `fadeInUp`，(2) 核心大数字从 0 累加 `counter` 动画，(3) 主边框/分割线自适应画线 `draw-in`。
  * 交互：背景生平、全量列表等冗长模块采用原生 `<details><summary>` 提供折叠。
  * 响应式：移动端断点设定在 768px。

---

### Phase 3：质量自审与上传服务器（统一写入 SQLite 主库）

写入完 `SKILL.md` 与 HTML 报告后，你必须核查生成文件：
1. 检查是否存在 placeholder，或者任何带有 `[待补充]`、`{BloggerName}` 的临时占位符。
2. 校验 `SKILL.md` 第 3.3～3.5 节（正文公式、情感节奏、语言DNA）及对比示例是否填充详实、风格语气描述具体可复刻。
3. 校验 HTML 视觉上是否符合工业黄沙底色、砖红反转卡片、模块 6 七板块速查和三大 JS 微动效。

自审通过后，**必须调用 `POST {SERVER_URL}/api/distill/upload`** 将产物直接上传入库：
* **请求体 (JSON) 格式**：
  ```json
  {
    "blogger": "{博主名}",
    "mode": "{A 或 B}",
    "report_html": "{HTML 报告完整源代码}",
    "skill_md": "{SKILL.md 完整内容}"
  }
  ```
* 服务端收到后会自动将产物存入 SQLite `blogger_distilled` 主表，并规范归档到 `output/bloggers/{id}_{安全名}/`（即使后续博主改名也永不断联）。

验证输出结果为 `{"status": "success", ...}` 后结束任务。

---

## 重要约束

- **底稿数据获取限制**：必须且仅从启动指令传入的 `GET {SERVER_URL}/api/distill/pending_tasks/{blogger}/content` 接口获取分析素材。禁止自行捏造数据，且无需读取本地底稿。
- **禁止运行脚本**：本智能体任务在运行时不应调用任何数据同步或清洗脚本（例如 `analyze.py`, `deep_analyze.py`），只需纯粹的分析推导、物理落盘与 API 上传。
- **防止命名冲突**：
  * 对标模式 A：报告为 `{博主名}_蒸馏报告.html`，文件夹为 `{博主名}_创作指南.skill`。
  * 诊断模式 B：报告为 `{博主名}_诊断报告.html`，文件夹为 `{博主名}_创作基因.skill`。

---

## 物理文件结构

分析产出暂存路径与服务端规范归档路径如下（相对于项目根目录）：

```text
output/
├── bloggers/
│   └── {blogger_id}_{安全名}/         # 服务端上传后统一规范归档目录（主源为 SQLite blogger_distilled）
│       ├── report.html                # 模式 A HTML 对标报告
│       ├── SKILL.md                   # 模式 A 创作指南（含认知/策略/正文公式/情感节奏/语言DNA）
│       ├── diagnosis_report.html      # 模式 B HTML 诊断报告
│       └── diagnosis_SKILL.md         # 模式 B 创作基因
├── {博主名}_蒸馏报告.html              # [模式 A 暂存] HTML 对标报告
├── {博主名}_诊断报告.html              # [模式 B 暂存] HTML 诊断报告
├── {博主名}_创作指南.skill/SKILL.md    # [模式 A 暂存] 写作模板与语言DNA指引
└── {博主名}_创作基因.skill/SKILL.md    # [模式 B 暂存] 避坑与自我基因指引
```

---

## 使用方式与触发指令

### 看板系统调用（默认）
当用户在 Web 看板页面点击 **“🧪 AI 智能蒸馏”** 并选择相应模式时，后台会传入以下指令以拉起本技能：
> 请通过 API 获取博主 `{博主名}` 的蒸馏任务，识别其中的分析模式（模式 A：对标，或模式 B：诊断），并使用 `blogger-distiller` 技能生成对应的技能文件与报告。

智能体接收后，直接调用 API 获取底稿并执行 Phase 1 ~ 3 的任务流程。

---

## 参考文档

- `references/产出物质量标杆.md` — 提供了模式 A 和模式 B 输出的 `SKILL.md` 的高质量章节模板与参考范本。请在生成 Skill 文件夹内的 `SKILL.md` 时参考。
