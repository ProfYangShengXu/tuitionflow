# TuitionFlow

**用 CUHKSZ 学校账号密码，一键把学校 AI 变成 OpenAI 兼容接口。** 纯本地，不依赖任何第三方中转。

```text
① 账号密码换票        用你的学校账号登录，凭据只在本机内存里过一遍
② 纯本地会话系统      会话 id 由本地维护，长任务不会因为上游丢失上下文而从头开始
③ 剥离上游工具        提示词层点名禁用平台自带的 16 个工具，只留任务真正需要的那几个
④ 前端 dashboard      一键建 key、看用量、看配额、切换明暗，不用碰命令行
⑤ 本机已验证          34 讲备考讲义（40.8 万字 / 295 页）+ 6 张卷子，全部由它产出
```

---

## 一键安装

Windows：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
notepad .env          # 填学校账号、密码、上游地址
run.bat
```

脚本做三件事：建 venv、装依赖、生成 `.env` 并在桌面建快捷方式。跑起来后打开
<http://127.0.0.1:8800>，前端就在那儿。

其它平台：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp env.example .env && $EDITOR .env
python gateway.py
```

装完自检：

```bash
curl http://127.0.0.1:8800/health     # {"ok": true, "models": [...]}
curl http://127.0.0.1:8800/api/quota  # 学校真账单：token 数 / 原价 / 实付
```

---

## 界面演示

![TuitionFlow console](docs/screens/hero-dark.png)

一页看全：请求数、token、平均延迟、失败率、7 日用量柱图、每条请求的状态与耗时、按 key 的花费。
数据全部读网关自己写的 SQLite，不是假数据。

白天模式同版式（右下角切换，选择记在 localStorage）：

![TuitionFlow console, light theme](docs/screens/hero-light.png)

---

### 产出物长什么样

下面三页是从真实产物里直接切出来的（不是设计稿）：

| 讲义：逐页对照 + 考点映射 | 卷子：题本 | 卷子：答案册 |
|---|---|---|
| ![lecture](docs/screens/sample-lecture.png) | ![paper](docs/screens/sample-paper.png) | ![answers](docs/screens/sample-answers.png) |

### 这些文件是谁干的

内容是 [bb6（bobanana6）](https://github.com/ProfYangShengXu/bobanana6) 跑出来的：
它把一个大任务切成 N 块，每块起一个 agent 会话，产物必须是落盘的文件而不是聊天回复。

```text
34 讲讲义     每讲一个块，产物 lecture.md，判据是"九节齐全 + 每节有内容"
6 张卷子     每套拆成两块（选择题 / 简答题），各自落盘再合并
判据外置      产物是否存在、大小、结构，全部由脚本判，不靠模型自评
失败落盘      commit.json 里记 exit_reason 和 errors 原文，归因不靠猜
```

这段流水线也是网关那几条改动的来源：**每一条都是某次失败喂出来的**，不是设计出来的。
比如"上游原生工具把任务打断"是在一块空转 40 轮之后才发现的；"10 万字上限"
是在一讲写到六成报 `HTTP 502 最多 100000 字` 之后才知道的。

---

## 技术细节

### 会话：本机维护，不靠上游

上游给的是一个 `chat_session_id`，但它会因为上下文被我方裁剪而失效。网关的做法是：

```text
会话身份    只认稳定的头（system + 第一条 user），中间消息被改写不影响延续
发送策略    头一致且消息变多 → 只发新增的增量；否则全量重发
```

原来按整段消息哈希判断，剪枝一改写哈希就变，结果**每轮都退回全量重发**（实测 15 轮 15 次）。
改成稳定头之后同一批任务增量命中 13/15。

### 工具：把上游自带的工具从提示词里剥离

上游平台给模型挂了 15 个原生工具（`web_search`、`show_widget`、`campus_ask`、`mind_map`、
`spawn_subagent`…）。它们和我们的任务无关，但模型会去够：实测一块因此空转 40 轮、22,000 条事件。

三层处理：

```text
① 提示词点名禁用      16 个名字逐个列出，不说"其它工具不可用"这种含糊话
② 解析后按名单过滤    不在声明菜单里的调用直接丢弃，计入 foreign_calls
③ 回一条定向纠正      只列当前真正可用的工具，让模型下一步能选对
```

同时，模型写工具调用的文本约定并不统一，网关认这五种：

```text
{"tool_calls":[{"name":…,"arguments":{…}}]}                    OpenAI 形状
{"tool":"…","arguments":{…}}                                   旧形状
<tool_call>name<arg_key>k</arg_key><arg_value>v</arg_value>…    Qwen2.5
<tool_call><function=name><parameter>…</parameter>…            Qwen3
Action: name / Action Input: {…}                                ReAct
```

### 长度：上游单条消息最多 100,000 字

超了直接 `HTTP 502 request.invalid: 消息过长`，而且**撞上之后每轮都失败**。
网关在发请求前做保头保尾的截断：

```python
PROMPT_MAX_CHARS = 90_000      # 留 10% 余量
# 超出时保留头 35% + 尾部，中间替换为一行说明；计数 /health 的 prompt_capped
```

真实触发过一次——那一块靠着截断才活下来，写完了讲义最后几节。

### 未知上游协议也能接

模型名到真实名的映射、不支持协议的具名拒收（`anthropic-messages` / `openai-responses` 会返回明确的
400，而不是让人猜）。

### 用量与密钥

每个 key 的请求、token、延迟、状态码都落在本地 SQLite；`/api/usage` 按日/模型/key 聚合。
创建和停用需要主 key，子 key 只存 sha256。

### 已知限制

```text
会话换代       未实作（设计是 60,000 字换代 + 结构化交接），长会话仍会一路涨到上限
流式透传       没有，回包是缓冲完一次性返回
上游协议       只有一种（start/msg/end 的 SSE），别的形状要加适配器
配额           只读，多数池子只报"花了多少"不报"还剩多少"
上下文质量     是上游的，网关能让会话活着，不能让聊天模型连续 40 轮都像编码 agent
```

GitHub 上还有一份 [English](README.en.md)。

MIT，见 `LICENSE`。
