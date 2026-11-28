# TuitionFlow 网关

一个看起来很小、其实不小的网关。它解决的问题是：**你能连上的不是"一个模型"，而是"一个助手"。**
那个助手有自己的人格、自己的工具、一个没有 `tools` 参数的 `/chat/` 接口，以及一个会话 id；
而你的 agent harness 说的是 OpenAI 那套话——发 `tools`、等 `tool_calls`、靠"有没有工具被调用"判断活干没干。

这个网关就是两套话之间的接缝。一个进程、一个 SQLite 文件、一个你的 harness 本来就认识的端点。
Beta 版：在一个上游、34 个长文档任务上实测过。

---

## 问题长什么样

三个错配要在**每一次请求**上被解决，而每一个失败起来都像"模型不行"，直到你去看线上的实际数据：

**① 工具调用是模拟出来的，不是协商出来的。**
上游没有 function calling，所以网关把工具 schema 渲染进提示词，要求模型回一个 JSON 对象。
但模型训练里见过好几种写法，它爱用哪种用哪种：

```text
{"tool_calls":[{"name":"write","arguments":{...}}]}          OpenAI 形状
{"tool":"write","arguments":{...}}                           旧形状
<tool_call>write<arg_key>p</arg_key><arg_value>x</arg_value></tool_call>      Qwen2.5
<tool_call><function=write><parameter=p>x</parameter></function></tool_call>  Qwen3
Action: write / Action Input: {...}                           ReAct
```

五种全被解析成真正的 `tool_calls`。反过来——只认一种、用一个正则——harness 就会看到空调用列表，
然后把账算在模型头上。

**② 那个助手有你没声明的工具。**
`web_search`、`show_widget`、`campus_ask`、`mind_map`、`spawn_subagent`…… 模型干到一半就去够它们，
尤其是长读取之后。harness 回 `unknown_tool`，模型换个名字再来，块就空转：实测有一块烧了 40 轮、22,000 条事件。
网关的做法是**把不在声明菜单里的调用直接丢掉**，然后带着"这里真正存在的工具"清单重问一次。
这是协议层的修复，不是提示词里的愿望。

**③ 同一段对话存在两个地方。**
上游把历史存在 `chat_session_id` 后面；harness 自己也存历史，而且会定期改写（上下文剪枝）。
每轮发全量，等于同一段文本付十次钱；按整段消息哈希来判断增量，剪枝一改写哈希就变，
于是每轮都退回全量重发（实测：15 轮里 15 次重发）。
网关把会话身份改成只认**稳定的头**（system + 第一条 user），消息条数只增不减。
中途被改写不影响延续性；真压缩了仍然会重置，那才是该重置的时候。

---

## 一次请求的完整路径

```
POST /v1/chat/completions {messages, tools, stream}
 │
 ├─ 解析模型（真名优先、别名其次；不支持的协议按名字拒收）
 ├─ 会话键：显式 X-Session-Id，否则用头部内容 + 工具签名的哈希
 ├─ 拼提示词：messages 拍平成文本，工具块**每个会话只追加一次**
 ├─ 增量还是全量？头一致且消息变多 → 增量；否则全量
 ├─ 上游 POST /chat/ {content, chat_session_id, parent_idx}   (SSE)
 ├─ 收集：start → msg* → end，带空闲看门狗（N 秒无事件 → 504）
 ├─ 解析：JSON 各种形状 → XML 各方言 → ReAct → 按声明名单过滤 → 一次定向纠正
 ├─ 记账：key / 模型 / tokens / 延迟 / 状态码 写进 SQLite
 └─ 按 OpenAI 形状回包：message.tool_calls 或 message.content
```

这条路上的每一段都可观察：`/health` 里是该看的计数（`delta_turns`、`resets`、`foreign_calls`、
`nudges`、`empty_replies`）；上游回了空正文时，网关会把**原始 SSE 落盘**——
因为"模型什么都没说"和"我们什么都没读到"是两个不同的 bug，从客户端那一侧永远分不出来。

---

## 交付了什么

| 文件 | 是什么 |
|---|---|
| `gateway.py` | 整个服务：上游客户端、提示词拼装、解析器、key 管理、用量库、HTTP |
| `index.html` | 单文件控制台：总览、配额、按 key 的用量、API Keys、文档页（不用构建） |
| `install.ps1` | Windows 一键安装：venv、依赖、.env、桌面快捷方式 |
| `env.example` | 每个开关都有注释 |

接口：`/v1/chat/completions`、`/v1/models`、`/health`、`/metrics`、`/api/keys`、
`/api/usage`、`/api/quota`、`/api/estimate`。

---

## 安装

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1   # venv + 依赖 + .env + 快捷方式
notepad .env                                           # 填上游、凭据、key
run.bat
curl http://127.0.0.1:8800/health
```

其它平台：`python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt &&
cp env.example .env && python gateway.py`。

---

## 它实际被用来做什么

第一份真实工作是备考材料流水线：一个 agent harness 给两门大学课程写备考讲义，网关是它唯一的模型出口。

```text
34 讲讲义      408,000 字，每讲固定九节
               【原文】逐页英文带页号 +【人话】中文解读
6 张卷子       每张 20 选择 + 6 简答，每题标注讲次页码
               分成题本与答案册两册
295 页         两本 A4 合订本（154 + 141 页）
55 页          四份考卷 PDF（题本 30 页 + 答案册 25 页）
```

这不是 benchmark，而是网关每个功能的来由——每一条都是某次具体失败换来的：

| 出的问题 | 网关补上的东西 |
|---|---|
| 模型只回正文，不调 `write` | 五种文本方言解析 + 一次定向纠正 |
| 模型去够平台原生工具（`show_widget`、`mind_map`） | 丢弃未声明工具名，带真实菜单重问 |
| 长文档会话中途死掉 | 稳定头会话身份；增量轮代替全量重发 |
| 写到六成报 `HTTP 502 最多 100000 字` | `_cap_prompt`（9 万，保头保尾、中间省略） |
| 各种失败都显示成 `failed: runtime` | commit 里记 `errors`；计数 `prompt_capped` |

第一轮 34 讲只齐了 21 讲；上面几条修完之后 34/34——最后两讲跑了好几轮，其中一讲确实是靠截断过的。

## 它会在哪里断（拿去向真东西之前先读这段）

- **它是凭据持有者。** 网关用你的账号登录，会话放在内存里。绑 `127.0.0.1`；要对外就先加一层真鉴权。
- **它是个人集成，不是官方客户端。** 指向你不拥有的服务之前，先看那边的服务条款。这里没有任何绕过鉴权的东西。
- **只实现一种上游协议。** `start`/`msg`/`end` 的 SSE；别的形状要在 `chat()` / `collect()` 里加适配。
- **没有流式透传。** 回包是缓冲完之后一次性返回的。
- **Anthropic-messages 与 OpenAI-responses 上游没实现**——会返回具名错误，而不是让人猜。
- **配额是只读的。** 多数池子报的是"花了多少"，不是"还剩多少"；`/api/quota` 不替它编一个差值。
- **上下文质量是上游的。** 网关能让会话活着、让提示词不膨胀；它没法让一个聊天模型连续 40 轮表现得像编码 agent。

MIT，见 `LICENSE`。
