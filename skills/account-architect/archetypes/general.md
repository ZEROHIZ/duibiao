<!-- archetype-meta
{
  "id": "general",
  "order": 99,
  "label": "通用 / 自定义扩展",
  "description": "均衡适配各类垂直领域账号方向，也可作为复制新增自定义 .md 模式的起点模板。",
  "sampling": {
    "metric_focus": "balanced",
    "transcript_mode": "head_tail",
    "head_chars": 380,
    "tail_chars": 260,
    "prefer_transcript": true,
    "min_transcript_warn_ratio": 0.0
  },
  "comment_signals": [
    "怎么", "哪里", "多少钱", "真实", "推荐", "避坑", "搞笑", "反转", "有用", "求"
  ],
  "field_hints": {}
}
-->

# 模式规范：通用账号与扩展模板 (`general`)

> **扩展说明**：系统通过扫描 `skills/account-architect/archetypes/*.md` 自动发现并加载所有模式。新增垂类时，复制本文件并修改顶部 `archetype-meta` 及下方选题/成稿约束即可，无需修改前后端或数据库。

## 1. 选题与成稿自适应规则
- 均衡参考对标的赞/藏/转/评互动与评论区真实痛点，根据账号定位与对标特征自主判定文体走向（实用干货步骤 / 认知深度口播 / 消费测评对比 / 故事对白剧本）。
- 若选定了口吻对标博主且提供了 `SKILL.md`，开头模板与叙事推进以该 `SKILL.md` 第 3 章为第一优先；涉及未亲手实测的参数、价格、接口路径与结果数据，统一用 `[实拍补位：...]` 占位，严禁凭空编造。
