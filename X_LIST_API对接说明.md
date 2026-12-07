# X (Twitter) List 接口数据解析与接入说明

## 一、整体采集逻辑

1. 使用 Playwright（持久化浏览器上下文）打开目标 List 页面，例如：
   `https://x.com/i/lists/1831323011984834737`
2. 监听网络响应，拦截 URL 中包含 `ListLatestTweetsTimeline` 的响应包，直接调用 `response.json()` 获取明文数据（无需任何解密）。
3. 模拟人工向下滚动页面（每次滚动触发 X 游标分页请求，拉取约 20 条新数据）。
4. 将多次响应解析出的推文按 `tweet_id` 去重合并，输出标准化 JSON 供下游项目消费。

---

## 二、原始响应 JSON 结构映射

根节点路径：`data.list.tweets_timeline.timeline.instructions`（数组，遍历含 `entries` 的对象）。

### 1. 两层推文容器（解析时需同时兼容）

* **单条推文**（`content.entryType == "TimelineTimelineItem"`）：
  ```text
  entry.content.itemContent.tweet_results.result
  ```
* **对话 / 长推串模块**（`content.entryType == "TimelineTimelineModule"`）：
  遍历 `entry.content.items[]`，每项取：
  ```text
  item.item.itemContent.tweet_results.result
  ```
* *(兼容处理)* 若 `result.__typename == "TweetWithVisibilityResults"` 且存在 `result.tweet`，则向下取 `result.tweet`。

### 2. 单条推文核心字段路径（在 `tweet` 节点下）

| 目标字段 | 原始 JSON 路径 | 类型 / 说明 |
| :--- | :--- | :--- |
| **推文 ID** | `rest_id` 或 `legacy.id_str` | 字符串，用于去重和拼接链接 |
| **推文 URL** | `https://x.com/{screen_name}/status/{rest_id}` | 自行拼接 |
| **作者 Handle** | `core.user_results.result.core.screen_name` | 字符串，如 `"8co28"` |
| **作者昵称** | `core.user_results.result.core.name` | 字符串 |
| **作者粉丝数** | `core.user_results.result.relationship_counts.followers` | 整数，用于计算爆文倍数 |
| **是否蓝 V** | `core.user_results.result.is_blue_verified` | 布尔值 |
| **正文内容** | `legacy.full_text` | 若存在 `note_tweet.note_tweet_results.result.text` 则优先取长文 |
| **发布时间** | `legacy.created_at` | UTC 字符串，如 `"Mon Dec 07 07:40:32 +0000 2026"` |
| **语言** | `legacy.lang` | 如 `"en"` / `"zh"` / `"ja"` |
| **曝光量** | `views.count` | **字符串**（如 `"1168"`），需转为 `int` |
| **点赞数** | `legacy.favorite_count` | 整数 |
| **收藏数** | `legacy.bookmark_count` | 整数（核心干货指标） |
| **转发数** | `legacy.retweet_count` | 整数 |
| **回复数** | `legacy.reply_count` | 整数 |
| **引用数** | `legacy.quote_count` | 整数 |
| **媒体列表** | `legacy.extended_entities.media[]` | `type`（`photo`/`video`）、`media_url_https`；视频取 `video_info.variants` 中 `bitrate` 最大的 `video/mp4` |

---

## 三、标准解析函数（Python 可直接复用）

```python
def parse_list_response(resp_json: dict) -> list[dict]:
    """从单次 ListLatestTweetsTimeline 响应中提取标准化推文列表"""
    results = []
    instructions = (
        resp_json.get("data", {})
        .get("list", {})
        .get("tweets_timeline", {})
        .get("timeline", {})
        .get("instructions", [])
    )

    def _extract_tweet(node: dict):
        if not isinstance(node, dict):
            return None
        if node.get("__typename") == "TweetWithVisibilityResults" and "tweet" in node:
            node = node["tweet"]
        if node.get("__typename") != "Tweet":
            return None

        legacy = node.get("legacy") or {}
        user = (node.get("core") or {}).get("user_results", {}).get("result") or {}
        user_core = user.get("core") or {}
        screen_name = user_core.get("screen_name", "")
        tweet_id = node.get("rest_id") or legacy.get("id_str", "")

        # 长文优先取 note_tweet，否则取 legacy.full_text
        note_text = (
            (node.get("note_tweet") or {})
            .get("note_tweet_results", {})
            .get("result", {})
            .get("text")
        )
        text = note_text or legacy.get("full_text", "")

        likes = int(legacy.get("favorite_count") or 0)
        bookmarks = int(legacy.get("bookmark_count") or 0)
        views = int((node.get("views") or {}).get("count") or 0)
        followers = int((user.get("relationship_counts") or {}).get("followers") or 0)

        media_list = []
        for m in (legacy.get("extended_entities") or {}).get("media", []):
            m_type = m.get("type")
            if m_type == "video":
                mp4s = [
                    v for v in (m.get("video_info") or {}).get("variants", [])
                    if v.get("content_type") == "video/mp4"
                ]
                best = max(mp4s, key=lambda x: x.get("bitrate", 0), default={})
                media_list.append({
                    "type": "video",
                    "url": best.get("url") or m.get("media_url_https"),
                })
            else:
                media_list.append({
                    "type": m_type,
                    "url": m.get("media_url_https"),
                })

        return {
            "tweet_id": tweet_id,
            "url": f"https://x.com/{screen_name}/status/{tweet_id}" if screen_name and tweet_id else "",
            "author": screen_name,
            "author_name": user_core.get("name", ""),
            "followers": followers,
            "is_blue_verified": bool(user.get("is_blue_verified")),
            "lang": legacy.get("lang", ""),
            "created_at": legacy.get("created_at", ""),
            "text": text,
            "views": views,
            "likes": likes,
            "bookmarks": bookmarks,
            "retweets": int(legacy.get("retweet_count") or 0),
            "replies": int(legacy.get("reply_count") or 0),
            "bookmark_ratio": round(bookmarks / likes, 3) if likes > 0 else 0.0,
            "viral_ratio": round(views / followers, 2) if followers > 0 else 0.0,
            "media": media_list,
        }

    for inst in instructions:
        for entry in inst.get("entries", []):
            content = entry.get("content") or {}
            etype = content.get("entryType")
            if etype == "TimelineTimelineItem":
                tw = _extract_tweet(
                    (content.get("itemContent") or {}).get("tweet_results", {}).get("result")
                )
                if tw:
                    results.append(tw)
            elif etype == "TimelineTimelineModule":
                for sub in content.get("items", []):
                    tw = _extract_tweet(
                        ((sub.get("item") or {}).get("itemContent") or {}).get("tweet_results", {}).get("result")
                    )
                    if tw:
                        results.append(tw)
    return results
```

---

## 四、下游项目标准输出 JSON 示例

```json
{
  "tweet_id": "2129843486791004176",
  "url": "https://x.com/8co28/status/2129843486791004176",
  "author": "8co28",
  "author_name": "852話(hakoniwa)",
  "followers": 433387,
  "is_blue_verified": true,
  "lang": "ja",
  "created_at": "Mon Dec 07 07:40:32 +0000 2026",
  "text": "重音テト　日常 https://t.co/RUPLnqZ4lm",
  "views": 1168,
  "likes": 8,
  "bookmarks": 3,
  "retweets": 0,
  "replies": 0,
  "bookmark_ratio": 0.375,
  "viral_ratio": 0.0,
  "media": [
    {
      "type": "video",
      "url": "https://video.twimg.com/.../854x480/....mp4"
    }
  ]
}
```

### 推荐爆款过滤阈值（下游筛选）

* **干货/工具/工作流类**：`bookmark_ratio >= 0.4` 且 `bookmarks >= 100`
* **黑马爆文类**：`followers < 30000` 且 `viral_ratio >= 5.0`
* **语种隔离**：英文号取 `lang == "en"`，中文号取 `lang == "zh"`

