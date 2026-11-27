# `biji_client.py` 使用说明与防风控注意事项

`biji_client.py` 是 Get 笔记 / `biji.com` 知识库接口的单文件 Python 客户端，直接复制到任意项目中即可 `import` 使用。

- **依赖说明**：优先使用 `requests.Session`（复用连接、完整支持 HTTP/SOCKS5 代理）；如果运行环境未安装 `requests`，会自动降级到 Python 标准库 `urllib.request`，零强依赖。

---

## 1. 快速开始

### 第 0 步：从浏览器提取凭证（每个账号只需提取一次）
在浏览器打开并登录 `https://www.biji.com/`，按 **F12** -> 切到 **Console（控制台）**，粘贴下面代码回车即可打印当前账号的 `refresh_token` 和 `device_id`：

```js
console.log({
  refresh_token: localStorage.getItem('refresh_token'),
  device_id: localStorage.getItem('device_id'),
});
```

> 首次粘贴如果浏览器提示安全警告，按提示先输入 `allow pasting` 回车，再粘贴即可。

### 方式一：长期运行（推荐，只传 `refresh_token` 自动续期）
`refresh_token` 有效期约 2~3 个月，传入后客户端会在首次请求前、每 30 分钟过期前、以及收到 `403 LoginRequired` 时**自动静默换取新 Token**，无需人工干预：

```python
from biji_client import BijiClient

with BijiClient(
    refresh_token="<YOUR_REFRESH_TOKEN>",
    device_id="<YOUR_DEVICE_ID>",
) as client:
    topics = client.list_topics()
    for t in topics:
        print(t["id"], t["id_alias"], t["name"])
```

### 方式二：临时调试（只传短期 `token`）
```python
from biji_client import BijiClient

# token 带不带 "Bearer " 前缀均可（有效期 30 分钟）
with BijiClient(token="eyJhbGciOiJIUzI1NiIs...") as client:
    print("当前账号 UID:", client.uid)
    print("自动提取设备 ID (x-d):", client.device_id)
    print("Token 剩余秒数:", int(client.token_remaining_seconds))
    topics = client.list_topics()
```

---

## 2. 初始化参数

```python
client = BijiClient(
    token=None,                    # 短期 Authorization Token；传了 refresh_token 时可省略
    refresh_token=None,            # 长期刷新凭证（localStorage['refresh_token']），传入后自动续期
    csrf_token=None,               # 可选：抓包中的 Xi-Csrf-Token，不传则自动生成 24 位会话随机串
    device_id=None,                # 可选：抓包中的 x-d；传了 token 会自动提取，只传 refresh_token 时建议填写
    proxy=None,                    # 可选：代理地址，如 "http://127.0.0.1:7890" 或 "socks5h://user:pass@host:port"
    timeout=15.0,                  # 单次请求超时时间（秒）
    read_interval=(0.8, 1.8),      # 读接口随机请求间隔（秒），传 (0, 0) 关闭限速
    write_interval=(2.0, 4.0),     # 写接口随机请求间隔（秒），默认更慢以防风控
    max_retries=3,                 # 429 / 5xx / 网络波动时的最大重试次数
    check_token_exp=True,          # 请求前是否本地检测 Token 过期
    on_token_refreshed=None,       # 可选回调：每次自动续期成功后触发，便于持久化保存新 Token
)
```

---

## 3. 接口一览与调用示例

所有方法默认返回响应 JSON 中 `c` 字段的业务数据；如需完整原始响应（含 `h` 头部信息），传 `return_raw=True`。

### 3.1 获取我的知识库列表
- 接口：`GET /v1/web/topic/mine/list`
```python
topics = client.list_topics(sort="update_time_desc")
```

### 3.2 创建知识库（写接口）
- 接口：`POST /v1/web/topic/create`
```python
res = client.create_topic(name="新知识库", description="简介")
```

### 3.3 订阅博主（写接口）
- 接口：`POST /v1/web/follow/create`
```python
res = client.follow_account(
    topic_id=5068056,
    link="https://www.douyin.com/user/MS4wLjABAAAA...",
    platform="DOUYIN",
    follow_type="1",
)
```

### 3.4 获取知识库内已订阅博主
- 接口：`GET /v1/web/follow/list`
```python
# 单页查询
page1 = client.list_follows(topic_id=-1, topic_id_alias="40Dk9QrY", page=1, page_size=50)
print("总数:", page1["total"], "是否有下一页:", page1["has_next"])

# 自动翻页遍历（按 read_interval 自动节流）
for blogger in client.iter_follows(topic_id=-1, topic_id_alias="40Dk9QrY", max_pages=None):
    print(blogger["id"], blogger["name"], blogger["url"])
```

### 3.5 获取对应博主的作品列表
- 接口：`POST /v1/web/follow/account/posts`
```python
# 单页查询
page1 = client.list_follow_posts(topic_id=253763, follow_id=1346020, page=1, page_size=50)
print("总数:", page1["total"], "是否有更多:", page1["has_more"])

# 自动翻页遍历
for post in client.iter_follow_posts(topic_id=253763, follow_id=1346020, max_pages=5):
    print(post["post_id_str"], post["post_title"])
```

### 3.6 获取单个作品详情（含逐字稿）
- 接口：`POST /v1/web/topic/post/detail`
```python
detail = client.get_post_detail(
    post_id="1922521288330592208",
    topic_id=-1,
    topic_id_alias="40Dk9QrY",
    load_media_text=True,  # True 时返回完整逐字稿 post_media_text
)
print("标题:", detail["post_title"])
print("摘要:", detail["post_summary"])
print("逐字稿:", detail["post_media_text"])
```

---

## 4. Token 自动续期与持久化回调

该平台的短期 `Authorization`（JWT）固定 **30 分钟**过期，但 `refresh_token` 有效期约 **2~3 个月**。

- **如何从浏览器获取长期凭证**（在已登录的 `biji.com` 按 F12 -> Console 运行）：
  ```js
  console.log({
    refresh_token: localStorage.getItem('refresh_token'),
    device_id: localStorage.getItem('device_id'),
  });
  ```
- **持久化保存续期结果**（如果服务端后续轮换了 `refresh_token`，可通过回调落盘）：
  ```python
  def save_tokens(token_info: dict):
      print("已自动续期，新过期时间:", token_info["token_expire_at"])
      # 可在此把 token_info["refresh_token"] 写入本地配置文件

  client = BijiClient(
      refresh_token="<YOUR_REFRESH_TOKEN>",
      device_id="<YOUR_DEVICE_ID>",
      on_token_refreshed=save_tokens,
  )
  ```
- **手动热更新**：如未传 `refresh_token`，也可在 `client.is_token_expired(leeway=120)` 为 `True` 时手动调用 `client.update_token(new_token)`。

---

## 5. 异常处理

模块提供 3 个异常类，便于业务层精确分流处理：

```python
from biji_client import BijiClient, BijiAuthError, BijiRateLimitError, BijiAPIError

try:
    topics = client.list_topics()
except BijiAuthError as e:
    # 本地检测到过期、或服务端返回 401 / 403 -> 立即刷新 Token 或检查账号状态
    print("鉴权失败/Token过期:", e)
except BijiRateLimitError as e:
    # 触发 429 限流且重试耗尽 -> 拉长休眠时间或切换账号/代理
    print("触发限流:", e)
except BijiAPIError as e:
    # 其他业务错误（h.c != 0）或网络异常
    print("接口错误:", e, "业务码:", e.code)
```

---

## 6. 防风控机制与使用注意事项

### 客户端已内置的防护
1. **`x-d` 与 Token 自动对齐**：自动从 JWT 解出 `device_id` 填到 `x-d`，防止切号时出现“A 账号 Token + B 账号设备 ID”的明显异常。
2. **动态 `X-Request-ID` & 会话 `Xi-Csrf-Token`**：每次请求刷新 13 位毫秒时间戳，不复用旧抓包值。
3. **浏览器指纹一致性**：保留完整 `Origin` / `Referer` / `X-Appid` / `X-Av` / `Xi-*-Source` / `Sec-Fetch-*` 头，且 `User-Agent` 与 `sec-ch-ua` 版本一致；POST 使用紧凑 JSON。
4. **读写分级随机节流**：读接口与写接口分开限速，加入随机抖动，避免固定毫秒间隔的机械爬虫特征。
5. **退避重试**：遇 `429` / `5xx` / 网络超时按指数退避（2s / 4s / 8s + 随机抖动）重试；`401` / `403` 立即停止，不重复撞风控。

### 调用方必须注意的事项
- **一账号一实例一代理**：多账号批量运行时，不要在同一个 `BijiClient` 里反复切 Token；为每个账号单独建一个 `BijiClient(token=..., proxy=...)`，隔离 IP、连接池和 `csrf_token`。
- **单账号不要高并发**：同一账号尽量串行调用，尤其是 `create_topic` 和 `follow_account` 这类写接口，建议把 `write_interval` 保持在 `(2.5, 5.0)` 秒以上；批量订阅大量博主时，每订阅 10~20 个额外随机休眠 15~30 秒。
- **不要拿着过期 Token 死循环重试**：捕获 `BijiAuthError` 后必须更换有效 Token，不要直接 `continue` 狂刷。
- **合理控制 `load_media_text`**：批量拉作品列表时，`list_follow_posts` 已经包含 `post_summary`（摘要），只有真正需要完整逐字稿时再调用 `get_post_detail(..., load_media_text=True)`，能大幅减少请求量。
- **及时关闭会话**：推荐使用 `with BijiClient(token) as client:` 语法，或结束后手动调用 `client.close()` 释放连接。
- **SOCKS5 代理依赖**：如果使用 `socks5h://` 代理，需要确保环境已安装 `requests[socks]`（即 `PySocks`）。

