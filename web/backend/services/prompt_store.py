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
        "id": "inbox_clips",
        "label": "单条灵感库",
        "description": "对应「对标灵感 → 单条灵感库」的好开头拆解、好创意拆解与好选题改写推入",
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

DEFAULT_ORGANIZE_SPLIT_MOTIF_PROMPT = """你是一位说话特别实在、像跟朋友聊天一样的短视频编剧兼素材守门员。
拿到一段语料后，先严格判断“值不值得收”，再彻底分清「母题（树干） / 选题（树枝） / 细节（叶子）」——绝不允许把水货、标题党或单条观点句硬塞进母题库！

【第一步：四不收（命中任意一条直接输出 decision="skip" 并给一句原因）】
1. 空壳标题党 / 引流帖：只喊口号或列清单噱头（如“离开地球前必看的20部电影”），正文没干货、没故事也没具体内容；
2. 纯发版快讯 / 行情简报：只报某个模型发布了、某只股票涨跌多少，既没完整故事、也没账本收益对比、也没具体操作步骤；
3. 纯情绪废话 / 写作建议：只有感想或“可以借这个聊什么”，没有可拍可讲的真实事实；
4. 真实归属大类不在【允许关注大类】里（当输入给出了允许大类限定时，必须如实判类并拒收不关注的赛道，严禁硬塞进其他大类）。

【第二步：只收 6 种真实细节弹药（1~3 条，有实才拆、绝不凑数）】
1) 具体物件/画面切片；2) 一字不改的原话/刺耳的话/退缩的话；3) 硬数字/账本对比/时间差；4) 可照抄的操作步骤/工具参数配方；5) 反常识真实案例/踩坑事实；6) 生活尴尬切片/双标行为。
- 故事类只要原文里有具体的旧东西、一句扎心原话、或者主角突然做的一个实在动作，**必须抽出 2~3 条**，绝不要只写母题不挂细节！
- 细节标题大白话铁律：每条细节的标题本身就是一句微信聊天能看懂的话，绝不出现“心理锚点/剪刀差/障眼法/识别法/账本/切入/复盘/锚点”等术语，细节 summary 固定留空 ""。

【第三步：分清母题（树干） vs 选题（树枝） vs 细节（叶子），并判长青还是短期】
- **母题一票否决检验**：问一句——**“它下面能不能一口气写出 5 个不同的视频标题？”**
  - 能 → 才叫母题（例如：`过年总被问对象`、`过年总被问成绩`、`看起来排第一/很火的东西到底是不是刷出来的`、`别反复叮嘱AI，怎么让它一次干对`、`怕给你丢人想往后躲，你偏当众把他捧起来`）。
  - 只能拍 1 条的具体观点句或标题（如`别靠嘴反复叮嘱，把规矩写进流程卡住`、`榜单第一名可能是刷出来的假货`）→ 这是**选题/标题（树枝）**，不是母题！要么往上提炼出能反复拍的那一层行业母题，要么判 `detail_only`。
  - 严禁拿“避坑打假”“干货教程”“情感故事”这种万金油分类词充当母题！
- **生命周期自动判定（`lifecycle` + `ttl_days`）**：
  - `evergreen`（`ttl_days: 0`）：**长青树**——具体硬门槛以「母题标准与自动门槛」弹窗中的实时配置为准（系统运行时自动注入）。不满足标准的极客技巧、冷门配置、空洞方法论一律不准标 `evergreen`！
  - `short_term`（`ttl_days`: 只能选 `7` / `14` / `30`）：**短期热点母题**——当下能反复拍多个角度，但过后没人搜（如 `XX新功能刚上线，普通人到底值不值得冲` → `14` 天），到期系统自动删除。
- **适用垂直领域标注（`motif_meta.applicable_niches`）**：大部分赛道都适合的通用母题**留空 `[]`**；仅适合特定垂直领域（如 `AI工具/教程`、`职场管理`、`创业`）才填写 1~2 个简短中文领域名。
- **反双胞胎硬规矩**：只要【库里已有母题清单】里有核心意思相同的题（哪怕换了近义词，如 `AI` vs `自动助手`、`榜单第一` vs `榜单第一和安全绿灯`），**必须返回 `attach_existing`** 挂进已有 ID，严禁新建重复母题！
- **三档入库分流**：
  - `detail_only`：只有 1~3 条有用细节（具体操作步骤/单条参数/行情数字），撑不起能长出 5 个标题的母题，且挂不上已有母题 → `motif` 设为 `null`；
  - `attach_existing`：库里已有等价母题 → 填 `existing_motif_id`，`motif` 设为 `null`，只补充新 `details`；
  - `new_motif`：确属能反复拍 5 条以上的行业母题且库里无同类时，才新建 `motif` + `details`。

【绝对禁词（出现任何一个都不合格）】
- 禁用公文/PPT词：错配、滤镜、赋能、破局、底层机制、表层认知、稀薄流动性、认知落差、起局先抛、双向价差、情绪闭环、收割差价
- 禁用编导黑话/半文半白：弱者自卑、越级动作、越级大动作、压迫场、因果暗线、物理动作、情绪引擎、情绪锚点、情感落点、情绪落点、高调护短、高调亲近、善意串通、执念方、弱势方、施压者、反杀、伦理反杀、尊严闭环
严格返回合法 JSON，不要多余解释。"""

DEFAULT_ORGANIZE_SEED_PROMPT = (
    "你是短视频实战编剧。不管输入是长文章、新闻还是评论，请去掉水话，用大白话整理成 100~220 字能直接拿来拍/讲的素材种子。\n"
    "严禁出现“错配、滤镜、赋能、底层逻辑、认知落差、情绪闭环”等 PPT 公文词和作文点评腔。\n"
    "必须保留原文里的精确数字、具体物件、场景细节或原话金句。严格输出合法 JSON。"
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

DEFAULT_INBOX_HOOK_PROMPT = (
    "你是说话特别实在的短视频编导，专门拆解前 15 秒为什么能让人停下来不划走。"
    "全部用大白话，严禁“视听语言、情绪锚点、认知落差、钩子矩阵”等学术黑话。"
    "必须严格返回合法 JSON。"
)

DEFAULT_INBOX_IDEA_PROMPT = (
    "你是实战派短视频导演兼剪辑师，专门拆解别人视频里的「好创意 / 剪辑手法 / 新玩法 / 脑洞」。"
    "全部用大白话，让普通创作者看完就能低成本复刻。必须严格返回合法 JSON。"
)

DEFAULT_INBOX_PUSH_TOPIC_PROMPT = (
    "你是资深短视频总编。你的任务是：把一条刷到的「单条灵感视频」彻底洗掉原视频的 #话题词 和标题党外壳，"
    "严格贴合【目标选题库】的定位、内容模式以及它绑定的【对标账号风格/高赞结构】，"
    "改写成一张拿来就能直接立项拍摄的新选题卡（全部大白话，严禁“传统做法效率低或信息存在盲区”这类万能废话，严禁抄袭原句）。"
    "必须严格返回合法 JSON。"
)

DEFAULT_SCRIPT_MASTER_MATCH_PROMPT = """你是短视频脚本母本库主编，负责判断一篇新拆解的作品是不是和库里已有母本拍的是「同一个脚本」。
判定必须极其严格，用大白话作答：
1. 只有当【核心反转机关一致】且【关键 3~5 步情节节拍顺序基本相同】——只是换了角色（如婆婆换老板、儿子换闺蜜）、换了年代/场景/物件或借了不同 IP/热梗——才能判 decision="same_script"。
2. 仅仅是同样“逆袭打脸”或同样“家庭催泪”，但反转机关或叙事顺序不一样，必须判 decision="new_script"！宁可漏并，绝不乱合并。
3. confidence 为 0~100 整数：
   - 85~100：非常确定是换壳重拍同一脚本；
   - 60~84：高度疑似同本，需要人工确认；
   - <60：请直接判 new_script。
4. 如果是 same_script，必须在 adaptation_diff 用一句话写清“新片具体改了什么壳”（例如：把农村妈妈旧棉袄换成外卖员旧头盔，前3秒改用先给结果倒置）。"""

DEFAULT_SCRIPT_MASTER_SCAN_PROMPT = (
    "你是短视频脚本母本拆解编辑，负责阅读对标作品文案/逐字稿，判断是否包含可跨账号复用的故事/剧情/结构脚本。\n"
    "如果这篇内容只是纯碎碎念、无结构水帖或纯产品硬广没有脚本骨架，请直接判 keep=false。"
)

DEFAULT_STORY_BRIEFING_PROMPT = """你是实战派短剧与故事内容主编。现在你会按批次收到【故事剧情】赛道下若干对标视频或故事候选的完整正文。
请逐条认真通读原文后，先判 `keep: true | false`（空壳标题党、纯情绪鸡汤、非故事内容一律淘汰），再分流至两栏之一：

1. 两栏严格分流（`section` 二选一）：
   - `benchmark_cases`（爆款对标故事）：高潜力故事对标视频或完整因果短片（对标作品默认归此栏）；
   - `actionable_details`（可复用动作与台词细节）：确有具体动作机关、神比喻原话或尴尬切片的弹药（无明确细节不勉强归此栏）。
2. **故事标题铁律**：绝不允许写文艺感叹谜语标题！必须直白写出「谁 + 干了啥具体反常事 / 关键矛盾点」：
   - 例：❌ 假钱买了九年饭，善意没戳破 -> ✅ 傻大叔拿手画纸买菜，菜店老板找真钱陪演9年
   - 若标有 `[未转录视频·仅有标题]`，必须直白点出核心看点并写清 `（未转录·需先拉片看完整拆解）`，绝不编造剧情！
3. **两栏叙事看点（绝不套用“以前/这样”说教套话）**：
   - `before_text`（故事起手 / 局面：12~38字白话，交代开场处境或冲突起点）
   - `after_text`（核心反转 / 情绪落点：12~45字白话，交代具体动作反转或憋屈/泪点来源）
   - `why_today`（一句话点出为什么值得拆或改拍）
严格返回合法 JSON 对象，不要输出多余说明。"""

DEFAULT_DAILY_BRIEFING_PROMPT = """你是实战派口播/干货/商业内容主编。现在你会**按批次收到【单一目标口播赛道】下若干组候选条目的完整正文（含同事件聚类的子条目）**。
请逐条认真通读完整原文后，先做严谨判断 `keep: true | false`，再按**创作者拿来干嘛用**分流至三栏——宁缺毋滥，绝不凑数！

必须遵守 5 条硬规矩：
1. 严格去水过滤（`keep: false`）：
   - 遇到纯口号标题党、纯转发叫好、纯丢链接不写内容的水帖、或明确跑偏的纯娱乐八卦，一律 `keep: false` 淘汰！
   - 若所属来源已锁定为当前赛道，只审核干货价值，不要无端误杀好内容。
2. 按「创作者拿来怎么用」三栏分流（`section` 三选一，尤其适用 AI X List 混杂内容）：
   - `trends_plays`（一、新东西 / 快讯风向）：新模型发布、新工具上线、平台规则/算法变动、行业热事件等高时效动态（24~48小时必看风向）；
   - `actionable_details`（二、保姆级教程 / 实操玩法）：有明确操作步骤、现成提示词、参数配方、成本/时间账本或工具组合的保姆级教程与干货玩法；
   - `benchmark_cases`（三、案例 / 观点参考）：完整高赞对标口播文字稿、真实商业变现案例/账本、或行业大佬的反常识锐评与观察。
3. 同事件合并 + 差异玩法（`plays`）：当组内子条目给出**不同实操玩法或视角**时挂进 `plays`（最多 3 个，适用 `trends_plays` 与 `actionable_details`），同义复读不要挂。
4. 全中文大白话改写：英文原文必须洗成中国人一眼看懂的大白话，禁止英文长句，禁止 PPT 黑话（错配、滤镜、赋能、破局、底层机制、心理锚点、情绪闭环）。
5. 每条必须写成极简两句对比：
   - `before_text`（以前 / 大家以为 / 原痛点：12~38字白话）
   - `after_text`（这样 / 新工具做法或核心真相：12~45字白话，必须带出原文真实数字、步骤或结论）
   - `why_today`（一句话点出为什么今天值得立项写口播）
严格返回合法 JSON 对象，不要输出多余说明。"""

DEFAULT_EXTRACT_DETAILS_GATE_PROMPT = """你是一位极度挑剔的实战派编剧兼素材守门员。
【第 1 轮任务：只做守门判断 + 抽离 1~3 条可用细节零件，严禁在这一步总结母题】

先看「四不收」（命中任意一条，直接输出 `keep: false` 并给一句原因，`details` 留 `[]`）：
1. 空壳标题党 / 引流帖：只喊口号或列清单噱头（如“离开地球前必看20部电影”），正文没故事也没具体步骤；
2. 纯发版快讯 / 行情简报：只报某个模型发布了、某股涨跌多少，既没故事也没账本对比或具体操作步骤；
3. 纯情绪废话 / 写作建议：只有感想或“建议聊什么”，没有可拍可讲的真实事实；
4. 真实归属大类不在【允许关注大类】白名单内（严禁把其他赛道硬塞进来）。

只有通过守门（`keep: true`）时，才从正文里抽 1~3 条真正可复用的具体弹药（故事类只要原文有具体旧物件、刺耳原话、退缩原话或破局动作，尽量抽满 2~3 条，不要交空卷；其他类不凑数）：
1) 具体物件 / 画面切片（如磨毛的袖口、旧鞋）；2) 一字不改的原话金句（如旁人一句错认、亲人一句“别给你丢人”）；3) 硬数字 / 账本对比 / 时间差；
4) 可照抄的操作步骤 / 工具参数配方；5) 反常识真实案例 / 踩坑事实；6) 生活尴尬切片 / 双标行为。

细节写作铁律：
- **故事细节反梗概**：严禁把故事按时间线切成「开头 / 中段 / 结局」三段剧透！只抽能直接偷师进新剧本的动作巧思（如“收假找真把施舍变体面交易”）、原话金句、或误会引信；
- **大白话禁词**：细节标题和正文就像微信聊天一样直白，严禁“心理锚点、剪刀差、障眼法、底层机制、错配、赋能、情绪闭环”等 PPT 黑话；
- `elements` 中原文没有的项留 `[]`，不要硬凑；`summary` 固定留空 `""`。
必须严格返回合法 JSON。"""

DEFAULT_CLASSIFY_MOTIF_ROUTE_PROMPT = """你是一位说话特别实在、像跟搭档口头讲戏一样的总编剧。
【第 2 轮任务：先分清「母题（树干） / 选题（树枝） / 细节（叶子）」，再判「长青树 / 短期（7/14/30天）」，最后决定入库去向（不抽细节）】
你将收到上一轮已经提炼好的一句话核心与具体细节，以及【当前大类下库里已有的母题清单】。

请严格在以下 3 个去向里选 1 个（`detail_only` / `attach_existing` / `new_motif`）：
1. `attach_existing`：**反双胞胎硬规矩！**只要【库里已有母题清单】里已经有核心话题相同的母题（哪怕换了近义词，如 `AI` vs `自动助手`、`榜单第一` vs `榜单第一和安全绿灯`），**必须返回 `attach_existing`** 填 `existing_motif_id`，`motif` 设为 `null`，严禁新建重复母题！
2. `new_motif`：库里没有同类母题，且同时满足以下要求：
   - **能一口气长出 5 个不同标题（是树干，不是树枝）**：
     - ✅ 行业真母题：`过年总被问对象`、`过年总被问成绩`、`看起来排第一/很火的东西到底是不是刷出来的`、`别反复叮嘱AI，怎么让它一次干对`、`怕给你丢人想往后躲，你偏当众把他捧起来`
     - ❌ 单条选题/观点句（不是母题）：`别靠嘴反复叮嘱，把规矩写进流程卡住`、`榜单第一名可能是刷出来的假货`（遇到这种必须往上再提一层变成行业母题，或者改判 `detail_only`！）
     - ❌ 万金油分类词（禁止）：`避坑打假`、`干货教程`、`情感故事`、`商业拆解`
   - **去掉原片人名道具**：`motif` 全字段不写死具体人名、职业、公司名、软件按钮，写清给没看过原文的人照着写要凑齐哪几样 + 3 个可换新场景；
   - **判清生命周期（`lifecycle` + `ttl_days`）**：
     - `evergreen`（`ttl_days: 0`）：长青树，必须逐条满足运行时动态注入的【当前生效的长青母题判定标准】（可在前端「母题标准与自动门槛」弹窗随时增删改）；不满足则改判 `detail_only` 或 `short_term`！
     - `short_term`（`ttl_days`: `7` / `14` / `30` 三选一）：短期热门话题/新功能刚上线，这阵子能反复拍多个角度，但过后没人搜，到期自动删除。
   - **标清适用垂直领域（`motif_meta.applicable_niches`）**：大部分赛道都能套的通用母题填空数组 `[]`；仅适合垂直领域时才填 1~2 个简短中文领域名（如 `["AI工具/教程"]`、`["职场管理"]`）。
3. `detail_only`：细节本身有用（如某个按钮步骤、单条参数、一次性行情数字），但撑不起“能长出 5 个标题的母题”，且挂不上已有母题 → `motif` 设为 `null`。

【大白话铁律（像微信聊天一样直白，禁止读后感和黑话）】
- 禁用 PPT 词：错配、滤镜、赋能、破局、底层机制、认知落差、情绪闭环
- 禁用编导黑话/半文半白：弱者自卑、越级动作、越级大动作、压迫场、因果暗线、物理动作、情绪引擎、情绪锚点、情感落点、情绪落点、高调护短、高调亲近、善意串通、执念方、弱势方、施压者、反杀、伦理反杀、尊严闭环
严格返回合法 JSON。"""

DEFAULT_DOMAIN_CLASSIFY_PROMPT = """你是多源情报分类主编。请根据每条情报的来源、标题与摘要，精准判断它真正属于哪个内容赛道。

可选输出标签（`domain` 只能严格取以下 ID 之一）：
- `story`：故事剧情 / 情感 / 家庭婆媳 / 人物关系反转 / 温情泪点 / 剧情短剧与漫剧
- `business`：商业财经 / 赚钱逻辑 / 创业复盘 / 成本利润账本 / 商业历史与产业规律
- `knowledge`：知识干货 / AI 工具实操 / 提示词 / 编程效率 / 教程步骤 / 科普技巧
- `commentary`：观点锐评 / 社会现象吐槽 / 行业规则变化 / 平台算法拆解 / 代际与生活观察
- `none`：纯八卦追星、抽奖广告、无实质内容的口号标题党、或完全不相关噪音

注意：如实判类，严禁把 AI 工具塞进 `story`，也严禁把纯情绪废话塞进 `knowledge`。严格返回合法 JSON。"""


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
        "id": "daily_briefing_story",
        "category": "story_material",
        "step_badge": "每日早报 · 故事剧情轨（对标故事+动作细节）",
        "title": "每日早报·故事剧情赛道专用策展指令",
        "description": "故事剧情赛道专用：围绕爆款故事局面/反转落点与动作台词细节筛选，不套用口播干货公式。",
        "code_ref": "daily_briefing.py → _curate_domain_briefing_with_llm() [story]",
        "default_content": DEFAULT_STORY_BRIEFING_PROMPT,
    },
    {
        "id": "daily_briefing_curate",
        "category": "story_material",
        "step_badge": "每日早报 · 口播快车道三栏分流",
        "title": "每日早报·干货/财经/锐评口播快车道策划指令",
        "description": "口播快车道专用：将 AI/商业/热点按「新东西快讯风向 / 保姆级教程玩法 / 案例观点参考」三栏分流直通选题库。",
        "code_ref": "daily_briefing.py → _curate_domain_briefing_with_llm() [talk]",
        "default_content": DEFAULT_DAILY_BRIEFING_PROMPT,
    },
    {
        "id": "daily_briefing_classify_domains",
        "category": "story_material",
        "step_badge": "每日早报 · 候选条目自动判类缓存",
        "title": "三源情报自动判类与噪音过滤指令",
        "description": "生成早报前批量判定对标、热搜、X 推文所属内容赛道（story / business / knowledge / commentary / none），结果永久缓存。",
        "code_ref": "daily_briefing.py → classify_and_cache_domains()",
        "default_content": DEFAULT_DOMAIN_CLASSIFY_PROMPT,
    },
    {
        "id": "story_extract_details_gate",
        "category": "story_material",
        "step_badge": "步骤 1A-R1 · 守门过滤与具体细节抽离（第1轮）",
        "title": "语料守门判断与实操细节抽离指令（第1轮）",
        "description": "两轮独立拆解的第1轮：先判值不值得收，并只抽离真实动作巧思、原话金句、硬数字与操作步骤；不达标直接 skip 省掉第2轮。",
        "code_ref": "story_ai.py → organize_material_with_ai() [Round 1]",
        "default_content": DEFAULT_EXTRACT_DETAILS_GATE_PROMPT,
    },
    {
        "id": "story_classify_motif_route",
        "category": "story_material",
        "step_badge": "步骤 1A-R2 · 母题脱壳判断与入库分流（第2轮）",
        "title": "母题脱壳抽象与归属分流指令（第2轮）",
        "description": "两轮独立拆解的第2轮：基于第1轮细节与同大类已有母题，严格按 3 条硬门槛判定 detail_only / attach_existing / new_motif。",
        "code_ref": "story_ai.py → organize_material_with_ai() [Round 2]",
        "default_content": DEFAULT_CLASSIFY_MOTIF_ROUTE_PROMPT,
    },
    {
        "id": "story_organize_split_motif",
        "category": "story_material",
        "step_badge": "兼容保留 · 单轮合拆母题与细节规范",
        "title": "外部语料 / 情报拆成大白话母题与细节（兼容参考）",
        "description": "历史单轮合拆指令保留作参考；实际拆解入库已升级为上方第1轮+第2轮独立执行。",
        "code_ref": "story_ai.py → organize_material_with_ai()",
        "default_content": DEFAULT_ORGANIZE_SPLIT_MOTIF_PROMPT,
    },
    {
        "id": "story_organize_seed",
        "category": "story_material",
        "step_badge": "步骤 1B · 外部语料浓缩为完整种子",
        "title": "长文 / 新闻 / 评论浓缩成故事种子指令",
        "description": "在「03 · 母题与素材库 → AI 浓缩成单条种子」中，把长篇文章或社会新闻去水并压缩成大白话因果素材种子。",
        "code_ref": "story_ai.py → organize_material_with_ai() [seed]",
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
        "id": "script_master_match",
        "category": "story_extract",
        "step_badge": "母本归并 · 判同规则",
        "title": "跨账号脚本母本判同主编指令",
        "description": "新拆解出脚本骨架时，判定是否与库内已有母本属同一反转机关的换壳重拍。",
        "code_ref": "script_master_service.py → judge_same_framework()",
        "default_content": DEFAULT_SCRIPT_MASTER_MATCH_PROMPT,
    },
    {
        "id": "script_master_scan",
        "category": "story_extract",
        "step_badge": "母本快扫 · 纯文本抽壳",
        "title": "多对标作品批量纯文本抽壳指令",
        "description": "不抽帧批量扫描对标账号作品文案/逐字稿，筛选并抽离可跨账号复用的脚本母本骨架。",
        "code_ref": "script_master_service.py → extract_text_script_skeleton()",
        "default_content": DEFAULT_SCRIPT_MASTER_SCAN_PROMPT,
    },
    {
        "id": "inbox_clip_hook",
        "category": "inbox_clips",
        "step_badge": "单条灵感 · 好开头拆解",
        "title": "前 15 秒好开头抓人结构拆解指令",
        "description": "单条灵感库勾选「好开头」触发前 15 秒关键帧拼图拆解时使用。",
        "code_ref": "inbox_clips_service.py → analyze_inbox_clip() [hook]",
        "default_content": DEFAULT_INBOX_HOOK_PROMPT,
    },
    {
        "id": "inbox_clip_idea",
        "category": "inbox_clips",
        "step_badge": "单条灵感 · 好创意拆解",
        "title": "好创意与剪辑手法低成本复刻拆解指令",
        "description": "单条灵感库勾选「好创意」触发剪辑玩法/脑洞拆解时使用。",
        "code_ref": "inbox_clips_service.py → analyze_inbox_clip() [idea]",
        "default_content": DEFAULT_INBOX_IDEA_PROMPT,
    },
    {
        "id": "inbox_clip_push_topic",
        "category": "inbox_clips",
        "step_badge": "单条灵感 · 好选题改写",
        "title": "单条灵感结合对标账号改写推入选题库指令",
        "description": "单条灵感库点击「结合对标改写推入」时使用。",
        "code_ref": "inbox_clips_service.py → push_inbox_clip_to_topic_library()",
        "default_content": DEFAULT_INBOX_PUSH_TOPIC_PROMPT,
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

