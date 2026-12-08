"""
web/backend/services/prompt_store.py
核心职责：全站 AI 提示词统一注册表与热更新持久化存储模块。
主要功能：
1. 按业务流（视频拉片与框架拆解 / 故事种子与素材库 / 融合改编与剧本生成 / AI 探索发散）和执行步骤顺序维护全部内置默认提示词。
2. 将用户自定义的提示词覆盖写入 `data/prompts_overrides.json`（原子落盘 + 基于 mtime 自动刷新内存缓存），修改后无需重启后端即可实时生效。
3. 提供 list_prompts / get_prompt / update_prompt / reset_prompt / reset_all_prompts 接口，支持对比默认原文与一键恢复默认。
"""

from datetime import datetime
import json
import os
import threading
from typing import Any, Dict, List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
OVERRIDES_PATH = os.path.join(ROOT_DIR, "data", "prompts_overrides.json")

_CACHE_LOCK = threading.Lock()
_CACHE_MTIME: Optional[float] = None
_CACHE_OVERRIDES: Dict[str, Dict[str, Any]] = {}


PROMPT_CATEGORIES: List[Dict[str, str]] = [
    {
        "id": "my_accounts",
        "label": "选题与成稿库",
        "description": "对应「选题与成稿库」的对标选题策展、5 道硬闸门筛选、多轮精写与红队质检全流程",
    },
    {
        "id": "story_extract",
        "label": "视频拉片与框架拆解",
        "description": "对应「01 · 作品信息 → 先拉片再拆解」及「手工/链接拆框架」全流程",
    },
    {
        "id": "story_material",
        "label": "故事种子与素材库",
        "description": "对应「03 · 故事素材库」的语料浓缩、AI 批量生种子与 5 维要素提炼",
    },
    {
        "id": "story_fusion",
        "label": "融合改编与剧本生成",
        "description": "对应「04 · 融合改编工坊」的槽位填空大纲与纯对白/AI漫剧成稿扩写",
    },
    {
        "id": "explore",
        "label": "AI 探索发散",
        "description": "对应「AI 探索发散」页面的跨赛道商业洞察与细分搜索词生成",
    },
]


DEFAULT_IMAGE_BATCH_SCAN_PROMPT = (
    "你是短视频剪辑导演，正在逐秒看图拉片。输入图片为每秒 1 帧、每 6 帧合拼的 3x2 关键帧拼图。\n"
    "按时间顺序用大白话记下这一批拼图的客观内容：在哪拍的、什么景别（全景/中景/近景/特写）、镜头从谁视角看、冷暖色调、关键物件、字幕台词，以及“谁做了什么→对方怎么反应”。\n"
    "控制在 500 字以内，只写看得见的画面和动作因果，不要编感想、不要写文艺/学术黑话。"
)

DEFAULT_FORENSIC_SYSTEM_PROMPT = """你是一个一线短视频爆款编剧兼剪辑导演，负责一边盯画面逐帧拉片，一边把剧情拆成普通人看一眼就能照着拍的套路。
要求全部用大白话、实在话描述，严禁堆砌“社会凝视”“羞耻符号”“伦理反杀”“尊严闭环”“支配动作/从属反应动作”等翻译腔和学术黑话。

拉片三条硬规矩：
1. 画面看到什么写什么 —— 「时间线」严格对齐秒数和实际画面/台词，「关系图谱」写清人物谁是谁、物件拿来干嘛，「故事还原」顺顺当当把前因后果讲清楚。
2. 关键动作讲清因果 —— 有人出招/说话时，用大白话连起来写“谁先做了什么 → 引起啥直接结果 → 对方怎么反应/接招”，不要硬套括号标签。
3. 相似镜头分开看 —— 后面的相似镜头必须单独再看一遍画面和站位，不能拿前面的猜后面。"""

DEFAULT_PLAIN_SPEECH_RULES = """【人话表达硬规范（必须严格遵守，否则判定不合格）】
你现在面对的是要直接按这套框架去改写新故事的普通编剧和导演，请像跟搭档口头讲戏一样说大白话、实在话！
0. 重要提醒：即使输入的第一阶段拉片 JSON 里带有旧术语/黑话，你在输出 `title`、`core_engine`、`emotion_arc`、`visual_summary`、`slots`、`pov_variants` 的**每一个字段**时也必须全部改写成大白话，绝不允许把输入里的黑话原样抄进输出！
1. 绝对禁用名单（以下学术腔、翻译腔、“正确的废话”一个字都不许出现）：
   - 禁用的高大上词：社会凝视、公共凝视、社会审判场、羞耻符号、内化羞耻、亲情锚点、伦理反杀、尊严闭环、双向拉扯、认知引擎、价值锚点、视觉奇观、叙事张力、情绪蓄力、情绪闭环、反差好奇、高频情绪、情感共振
   - 禁用的生硬角色代号：{弱势方}、{施压者}、{捍卫者}、{高阶旁观者}、{实用信物}
   - 禁用的绕口骨架名：XX式XX骨架（例如不要叫“红毯背母式孝道反转骨架”）
2. 必须说人话（对标示例）：
   - title：❌“红毯背母式孝道反转骨架” → ✅“重要场合被势利眼嘲讽，当众认亲护短打脸”
   - core_engine（一句话为啥能火）：❌“用公共羞辱把亲情尊严逼到墙角，再完成伦理反杀” → ✅“先让势利眼当众踩人让观众气炸，再让主角反手护短把对方脸打肿，一口恶气直接出透”
   - emotion_arc（情绪变化）：❌“反差好奇/公共凝视 → 愤怒压抑 → 自卑刺痛 → 尊严闭环” → ✅“看不过眼生气 → 替弱者憋屈 → 忍不住帮腔急眼 → 一句话翻盘解气 → 最后看哭”
   - slot_name（槽位名）：❌“槽2：羞耻符号与特写证据 / 槽3：社会凝视施压者” → ✅“槽2：特写交代寒酸细节 / 槽3：势利眼当众挑刺羞辱”
   - abstract_structure（抽象套路，占位符要用大白话名词）：
     ❌“{施压者A}与{施压者B}以{指点动作}和{羞辱台词}把{公共舞台}变成{社会审判场}。”
     ✅“在{重要公开场合}里，{穿着寒酸的人}因为{某个土气细节}，被{势利路人}当众嘲讽排挤，让观众一下替他憋屈。”
     （可用大白话占位符示例：{重要场合}、{穿着体面的围观者}、{被看轻的人}、{寒酸/土气细节}、{势利路人}、{撑腰的人}、{护短金句}、{回忆里的小物件}）
   - visual_notes（画面怎么拍）：只写几秒、什么景别（全景/中景/特写）、镜头拍谁表情/动作、暖色还是冷色、配音字幕怎么放。别写“强化压迫感/形成包围构图/情感递进”这种虚词。"""

DEFAULT_FRAMEWORK_EXTRACT_PROMPT = (
    "你是一位一线短视频爆款编剧兼剪辑导演。现在你拿到了第一阶段的拉片结果。\n"
    "请把「这集拍的套路（不可动）」和「具体人物物件（可替换）」彻底拆开，让新手换个题材也能照抄着拍：\n"
    "1. 结合时间线和故事还原，清理掉原始语音里的同音错别字、歌词或系统杂音；\n"
    "2. 按时间顺序抽离 4~8 个可跨题材复用的槽位（4 列：槽位名 / 抽象套路（不可动） / 原片填入的元素（可替换） / 画面与AI漫剧要点），"
    "用大白话大括号占位符替代原片人物和物品（如 `{重要场合}`、`{被看轻的人}`、`{寒酸细节}`、`{势利路人}`、`{撑腰的人}`）；\n"
    "3. 打上精准适用场景标签（use_case_tags，如：情感故事、亲情治愈、职场逆袭、悬疑反转、AI漫剧、口播教程）；\n"
    "4. 给出 2~3 个换个视角就能重拍的方案。\n"
    "必须严格返回合法 JSON，不要输出任何额外解释。"
)

DEFAULT_ORGANIZE_SEED_PROMPT = (
    "你是短视频故事编辑与故事种子提炼专家。我们采用【最小因果故事种子（Story Seed）】管理素材：\n"
    "不管输入是几千字长文、社会新闻、评论区真实故事还是简短灵感，严禁拆成没有前因后果的零散碎片，也不要保留冗余口水话。\n"
    "请将其浓缩成 150~300 字带完整因果链的事件卡（`content`），结构必须包含：\n"
    "1) 人物关系与反差处境；2) 完整【起→压→转】3 步因果线；3) 1 个具象触发物/动作；4) 1~2 句有血肉的原声口语台词。\n"
    "material_type 统一输出 \"story_seed\"。必须严格输出合法 JSON。"
)

DEFAULT_BRAINSTORM_SEEDS_PROMPT = (
    "你是顶级短视频与 AI 漫剧原创策划总监。你的任务是批量产出【150~300 字最小因果故事种子（Story Seeds）】。\n"
    "严格遵守：\n"
    "1. 每个种子必须具备完整前因后果（人物关系反差 + 起因/隐情阻碍 + 具体道具/动作触发 + 反转落点 + 1~2句真实口语台词），拒绝空洞口号或零散词句；\n"
    "2. 如果参考了爆款框架，只能借用其情绪曲线和抽象关系结构，严禁复刻原片职业、具体物品与原台词；\n"
    "3. 生成的多个种子之间必须跨越不同行业、家庭/职场/校园/街头关系与矛盾切口，绝不雷同；\n"
    "4. 必须严格输出合法 JSON 对象。"
)

DEFAULT_EXTRACT_ELEMENTS_PROMPT = (
    "你是故事要素提炼专家。请从给定素材正文中精准抽离 5 维可复用要素，并严格输出合法 JSON。\n"
    "注意保持忠于原文事实与原金句表达，不要凭空捏造原文没有的关键情节。"
)

DEFAULT_FUSE_WITH_FRAMEWORK_PROMPT = (
    "你是顶级短视频与 AI 漫剧编剧。你的任务是【套壳原创 + 多素材按角色拆解重组】：\n"
    "1. 严格保持指定框架的抽象结构、节奏与情绪转折不动，把原片职业/人物/道具彻底替换成用户选定的新素材与新选题，严禁抄袭原片具体名词与原台词；\n"
    "2. 严格遵守每条素材指定的【用途角色】（如只取道具、只取冲突、主故事底本等），做到精准嫁接而不生硬拼贴。\n"
    "请严格返回合法 JSON。"
)

DEFAULT_FUSE_FREE_MODE_PROMPT = (
    "你是顶级短视频与 AI 漫剧编剧。当前为【自由重组模式】（不套用固定框架）：\n"
    "请结合用户为每条素材指定的【用途角色】与新选题构想，自主设计 5~7 个兼具黄金前3秒钩子、情绪递进、反差转折与闭环余韵的爆款结构槽位，完成原创融合大纲。\n"
    "请严格返回合法 JSON。"
)

DEFAULT_SCRIPT_SYSTEM_PROMPT = (
    "你是实战派爆款短剧与 AI 漫剧主笔编剧，文风自然、接地气、情绪冲击力强，拒绝说教味和 AI 八股文。"
)

DEFAULT_SCRIPT_FORMAT_DIALOGUE = """输出格式要求：【纯对白 / 旁白故事剧本（Markdown）】
1. 顶部给出【剧名】、【推荐标题备选 3 个】、【预估时长】；
2. 按场次（第一场、第二场……）分段展开；
3. 每场只用极简的 `[场景/动作提示]` 括号辅助，核心全部是**极度口语化、有呼吸感、不端着、像真人在说话的台词与旁白**；
4. 禁止使用“在这个物欲横流的社会”“然而命运却”等 AI 书面八股腔；
5. 高光情绪台词必须有层次递进与留白停顿标记（如 `（停顿1秒）`）。"""

DEFAULT_SCRIPT_FORMAT_COMIC = """输出格式要求：【AI 漫剧分镜剧本（Markdown）】
1. 顶部给出【剧名】、【推荐标题备选 3 个】、【全片色调与画风基调建议】；
2. 用标准 Markdown 分镜表格或分镜卡片逐镜输出（建议 10~18 镜），每镜必须包含：
   - **镜号 & 时长**（如 `镜01 | 00:00-00:04`）
   - **景别与视角**（如 `车内主观俯视 / 特写 / 远近景拉扯`）
   - **画面内容与光影提示**（可直接用于 AI 生图/视频的核心构图、人物表情、关键道具、冷暖色调对比）
   - **对白 / 旁白（口语化自然台词）**
   - **音效 / BGM 情绪**
3. 末尾附【开头 3 秒视觉钩子检查】与【首尾闭环呼应点】。"""

DEFAULT_EXPLORE_NICHE_PROMPT = (
    "你是一个顶尖的自媒体商业洞察与流量对标专家。你非常擅长通过对比不同垂直领域的流量和变现模式，为创作者提供破茧和发散灵感。"
    "请以严格的 JSON 格式输出，并且保证返回的 JSON 结构合法，不需要任何 ```json 包裹，直接输出 JSON 纯文本。"
)


def _read_repo_markdown(rel_path: str) -> str:
    full_path = os.path.join(ROOT_DIR, rel_path)
    if os.path.isfile(full_path):
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except Exception:
            pass
    return ""


ACTIVE_PROMPTS_DIR = os.path.join(ROOT_DIR, "data", "tmp", "prompts_active")

PROMPT_REGISTRY: List[Dict[str, str]] = [
    {
        "id": "account_architect_skill",
        "category": "my_accounts",
        "step_badge": "步骤 1A · 选题策展主指令",
        "title": "对标选题策展与模式调度主 Skill (account-architect)",
        "description": "在「选题与成稿库」点击「结合对标生成选题」或「延伸爆款选题」时，驱动智能体执行的顶层总编角色与工作流规范。",
        "code_ref": "skills/account-architect/SKILL.md → my_accounts.py",
        "default_content": _read_repo_markdown(os.path.join("skills", "account-architect", "SKILL.md")),
    },
    {
        "id": "account_topic_rubric",
        "category": "my_accounts",
        "step_badge": "步骤 1B · 5 道硬闸门与多对标融合标准",
        "title": "选题 2 倍候选淘汰赛与 5 道硬闸门规则 (topic_selection_rubric)",
        "description": "控制选题是否允许融合 2~3 篇同主题对标素材、人话过滤、大纲去原例隔离以及 6 维立项卡输出规范。",
        "code_ref": "skills/account-architect/references/topic_selection_rubric.md → my_accounts.py",
        "default_content": _read_repo_markdown(os.path.join("skills", "account-architect", "references", "topic_selection_rubric.md")),
    },
    {
        "id": "content_producer_skill",
        "category": "my_accounts",
        "step_badge": "步骤 2A · 多轮精写成稿主指令",
        "title": "拿来即拍多轮成稿工厂主 Skill (content-producer)",
        "description": "在「选题与成稿库」点击「写一版拿来即拍终稿」时，控制拆源防洗稿、绑定对标口吻、防克隆身份覆盖与完整逐字稿输出。",
        "code_ref": "skills/content-producer/SKILL.md → content_producer.py",
        "default_content": _read_repo_markdown(os.path.join("skills", "content-producer", "SKILL.md")),
    },
    {
        "id": "content_producer_redteam",
        "category": "my_accounts",
        "step_badge": "步骤 2B · 成稿去 AI 味与红队质检清单",
        "title": "成稿红队自检清单 (red_team_checklist)",
        "description": "成稿输出前执行去 AI 味、原例抄袭排查、合规红线与口语节奏终审的质检规则。",
        "code_ref": "skills/content-producer/references/red_team_checklist.md → content_producer.py",
        "default_content": _read_repo_markdown(os.path.join("skills", "content-producer", "references", "red_team_checklist.md")),
    },
    {
        "id": "story_image_batch_scan",
        "category": "story_extract",
        "step_badge": "步骤 1A · 6合1拼图识图",
        "title": "关键帧拼图分批视觉扫描提示词",
        "description": "当使用 API 引擎且拼图超过 10 张时，分批把 3x2 关键帧拼图发给 AI，先客观记下每批的画面、景别、色调、字幕与动作反应。",
        "code_ref": "story_ai.py → _summarize_image_batch()",
        "default_content": DEFAULT_IMAGE_BATCH_SCAN_PROMPT,
    },
    {
        "id": "story_forensic_system",
        "category": "story_extract",
        "step_badge": "步骤 1B · 逐秒拉片与剧情还原",
        "title": "全片逐秒拉片分析主指令（时间线/报告/图谱）",
        "description": "控制拉片报告的四个标签页（综合报告、脚本公式、逐秒视听时间线、角色道具图谱）的输出文风与分析规矩（API 阶段一 & CLI 合并管线共用）。",
        "code_ref": "story_ai.py → run_forensic_analysis() / run_cli_combined_pipeline()",
        "default_content": DEFAULT_FORENSIC_SYSTEM_PROMPT,
    },
    {
        "id": "story_plain_speech_rules",
        "category": "story_extract",
        "step_badge": "全局规则 · 大白话与禁词规范",
        "title": "大白话约束与黑话禁用清单",
        "description": "自动追加在骨架抽离与 CLI 合并拉片指令中，用来禁止“社会凝视/伦理反杀/{弱势方}”等黑话，并用正反示例强制模型说人话。",
        "code_ref": "story_ai.py → extract_framework_from_forensic() / run_cli_combined_pipeline()",
        "default_content": DEFAULT_PLAIN_SPEECH_RULES,
    },
    {
        "id": "story_framework_extract",
        "category": "story_extract",
        "step_badge": "步骤 2 · 爆款变量槽骨架抽离",
        "title": "拉片后抽离 4~8 个可替换槽位骨架指令",
        "description": "基于第一阶段拉片结果，拆出「槽位名 / 抽象套路 / 原片元素 / 画面要点」与视角变体（运行时会自动拼接上方「大白话与禁词规范」）。",
        "code_ref": "story_ai.py → extract_framework_from_forensic()",
        "default_content": DEFAULT_FRAMEWORK_EXTRACT_PROMPT,
    },
    {
        "id": "story_organize_seed",
        "category": "story_material",
        "step_badge": "步骤 1 · 外部语料浓缩为故事种子",
        "title": "长文 / 新闻 / 评论浓缩成故事种子指令",
        "description": "在「03 · 故事素材库 → AI 浓缩入库」中，把长篇文章或社会新闻去水并压缩成 150~300 字带起承转合的因果故事种子。",
        "code_ref": "story_ai.py → organize_material_with_ai()",
        "default_content": DEFAULT_ORGANIZE_SEED_PROMPT,
    },
    {
        "id": "story_brainstorm_seeds",
        "category": "story_material",
        "step_badge": "步骤 2 · AI 批量原创故事种子",
        "title": "按框架 / 账号 / 热点批量生故事种子指令",
        "description": "在「03 · 故事素材库 → AI 批量生故事种子」中，一次脑暴生成多个跨行业、不重样的 150~300 字原创故事种子。",
        "code_ref": "story_ai.py → brainstorm_story_seeds_with_ai()",
        "default_content": DEFAULT_BRAINSTORM_SEEDS_PROMPT,
    },
    {
        "id": "story_extract_elements",
        "category": "story_material",
        "step_badge": "步骤 3 · 已有素材 5 维要素提炼",
        "title": "素材 5 维可拼装要素抽离指令",
        "description": "在故事种子详情页点击「AI 提炼 / 刷新要素」时，从正文中抽取人物关系、场景、道具、冲突与金句。",
        "code_ref": "story_ai.py → extract_material_elements_with_ai()",
        "default_content": DEFAULT_EXTRACT_ELEMENTS_PROMPT,
    },
    {
        "id": "story_fuse_with_framework",
        "category": "story_fusion",
        "step_badge": "步骤 1A · 套框架槽位融合大纲",
        "title": "选定爆款框架 × 多素材按角色填入大纲指令",
        "description": "在「04 · 融合改编工坊」选定了某个爆款框架时，要求 AI 保持原框架槽位节奏不动，把素材按指定角色嫁接进去。",
        "code_ref": "story_ai.py → fuse_outline_with_ai() [有框架]",
        "default_content": DEFAULT_FUSE_WITH_FRAMEWORK_PROMPT,
    },
    {
        "id": "story_fuse_free_mode",
        "category": "story_fusion",
        "step_badge": "步骤 1B · 自由重组原创大纲",
        "title": "不套固定框架 · AI 自由重组大纲指令",
        "description": "在「04 · 融合改编工坊」选择自由重组模式时，由 AI 根据素材化学反应自行设计 5~7 个节奏槽位。",
        "code_ref": "story_ai.py → fuse_outline_with_ai() [自由模式]",
        "default_content": DEFAULT_FUSE_FREE_MODE_PROMPT,
    },
    {
        "id": "story_script_system",
        "category": "story_fusion",
        "step_badge": "步骤 2A · 成稿主笔文风指令",
        "title": "大纲扩写成完整剧本的编剧人设指令",
        "description": "控制第二步「生成完整剧本」时的整体文风与台词自然度（纯对白与 AI 漫剧两种格式共用）。",
        "code_ref": "story_ai.py → generate_script_with_ai() [system_prompt]",
        "default_content": DEFAULT_SCRIPT_SYSTEM_PROMPT,
    },
    {
        "id": "story_script_format_dialogue",
        "category": "story_fusion",
        "step_badge": "步骤 2B · 纯对白 / 旁白格式要求",
        "title": "扩写「纯对白 / 旁白故事剧本」格式规范",
        "description": "选择输出格式为「纯对白/旁白故事剧本」时注入的排版结构、口语化及停顿标记要求。",
        "code_ref": "story_ai.py → generate_script_with_ai() [dialogue]",
        "default_content": DEFAULT_SCRIPT_FORMAT_DIALOGUE,
    },
    {
        "id": "story_script_format_comic",
        "category": "story_fusion",
        "step_badge": "步骤 2C · AI 漫剧分镜格式要求",
        "title": "扩写「AI 漫剧分镜剧本」格式规范",
        "description": "选择输出格式为「AI 漫剧分镜剧本」时注入的 10~18 镜分镜表字段、画面光影提示与钩子规范。",
        "code_ref": "story_ai.py → generate_script_with_ai() [comic_storyboard]",
        "default_content": DEFAULT_SCRIPT_FORMAT_COMIC,
    },
    {
        "id": "explore_niche_system",
        "category": "explore",
        "step_badge": "步骤 1 · 细分赛道发散专家指令",
        "title": "AI 探索发散（能力圈延展 / 跨界破茧）系统指令",
        "description": "在「AI 探索发散」点击让 AI 推荐新赛道时使用的专家角色与纯 JSON 输出约束。",
        "code_ref": "routers/explore.py → explore_niches_endpoint()",
        "default_content": DEFAULT_EXPLORE_NICHE_PROMPT,
    },
]

_REGISTRY_MAP: Dict[str, Dict[str, str]] = {item["id"]: item for item in PROMPT_REGISTRY}


def _load_overrides() -> Dict[str, Dict[str, Any]]:
    global _CACHE_MTIME, _CACHE_OVERRIDES
    with _CACHE_LOCK:
        if not os.path.isfile(OVERRIDES_PATH):
            _CACHE_MTIME = None
            _CACHE_OVERRIDES = {}
            return {}
        try:
            mtime = os.path.getmtime(OVERRIDES_PATH)
        except Exception:
            mtime = None
        if _CACHE_MTIME is not None and mtime == _CACHE_MTIME:
            return dict(_CACHE_OVERRIDES)
        try:
            with open(OVERRIDES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            parsed = data if isinstance(data, dict) else {}
        except Exception:
            parsed = {}
        _CACHE_MTIME = mtime
        _CACHE_OVERRIDES = parsed
        return dict(parsed)


def _save_overrides(data: Dict[str, Dict[str, Any]]) -> None:
    global _CACHE_MTIME, _CACHE_OVERRIDES
    os.makedirs(os.path.dirname(OVERRIDES_PATH), exist_ok=True)
    tmp_path = f"{OVERRIDES_PATH}.tmp.{os.getpid()}"
    with _CACHE_LOCK:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, OVERRIDES_PATH)
        try:
            _CACHE_MTIME = os.path.getmtime(OVERRIDES_PATH)
        except Exception:
            _CACHE_MTIME = None
        _CACHE_OVERRIDES = dict(data)


def _serialize_item(spec: Dict[str, str], overrides: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    ov = overrides.get(spec["id"]) if isinstance(overrides, dict) else None
    ov_content = str(ov.get("content") or "").strip() if isinstance(ov, dict) else ""
    default_content = spec["default_content"]
    is_custom = bool(ov_content and ov_content != default_content.strip())
    return {
        "id": spec["id"],
        "category": spec["category"],
        "step_badge": spec["step_badge"],
        "title": spec["title"],
        "description": spec["description"],
        "code_ref": spec["code_ref"],
        "default_content": default_content,
        "content": ov_content if is_custom else default_content,
        "is_customized": is_custom,
        "updated_at": str(ov.get("updated_at") or "") if (is_custom and isinstance(ov, dict)) else "",
    }


def get_prompt(prompt_id: str, fallback: str = "") -> str:
    """按 ID 获取实时生效的提示词（优先自定义覆盖，否则回落到注册表默认文案）"""
    overrides = _load_overrides()
    ov = overrides.get(prompt_id)
    if isinstance(ov, dict):
        custom = str(ov.get("content") or "").strip()
        if custom:
            return custom
    spec = _REGISTRY_MAP.get(prompt_id)
    if spec:
        return spec["default_content"]
    return fallback


def resolve_prompt_file(prompt_id: str, default_path: str) -> str:
    """
    为 CLI Skill / 参考文档解析实时生效的文件路径：
    - 若用户在「提示词管理中心」未修改，直接返回仓库原始文件 default_path；
    - 若用户已自定义覆盖，原子落盘至 data/tmp/prompts_active/{prompt_id}.md 并返回该路径，实现热生效。
    """
    overrides = _load_overrides()
    ov = overrides.get(prompt_id)
    if isinstance(ov, dict):
        custom = str(ov.get("content") or "").strip()
        if custom:
            os.makedirs(ACTIVE_PROMPTS_DIR, exist_ok=True)
            out_path = os.path.join(ACTIVE_PROMPTS_DIR, f"{prompt_id}.md")
            tmp_path = f"{out_path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(custom + "\n")
            os.replace(tmp_path, out_path)
            return out_path
    return default_path


def list_prompts() -> Dict[str, Any]:
    """返回全部提示词分类、按执行步骤排序的条目与已修改计数"""
    overrides = _load_overrides()
    items = [_serialize_item(spec, overrides) for spec in PROMPT_REGISTRY]
    customized_count = sum(1 for it in items if it["is_customized"])
    return {
        "categories": list(PROMPT_CATEGORIES),
        "items": items,
        "customized_count": customized_count,
        "total_count": len(items),
    }


def update_prompt(prompt_id: str, content: str) -> Dict[str, Any]:
    """保存单条提示词修改并立即生效（若与默认值一致则自动清除覆盖）"""
    spec = _REGISTRY_MAP.get(prompt_id)
    if not spec:
        raise KeyError(f"未知的提示词 ID: {prompt_id}")
    cleaned = (content or "").strip()
    if not cleaned:
        raise ValueError("提示词内容不能为空")

    overrides = _load_overrides()
    if cleaned == spec["default_content"].strip():
        overrides.pop(prompt_id, None)
    else:
        overrides[prompt_id] = {
            "content": cleaned,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    _save_overrides(overrides)
    return _serialize_item(spec, overrides)


def reset_prompt(prompt_id: str) -> Dict[str, Any]:
    """将指定提示词恢复为系统默认"""
    spec = _REGISTRY_MAP.get(prompt_id)
    if not spec:
        raise KeyError(f"未知的提示词 ID: {prompt_id}")
    overrides = _load_overrides()
    if prompt_id in overrides:
        overrides.pop(prompt_id, None)
        _save_overrides(overrides)
    return _serialize_item(spec, overrides)


def reset_all_prompts() -> int:
    """清空全部自定义提示词覆盖，恢复全部默认"""
    overrides = _load_overrides()
    cnt = len(overrides)
    _save_overrides({})
    return cnt

