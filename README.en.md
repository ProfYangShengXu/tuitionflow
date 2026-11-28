# TuitionFlow

**Turn a CUHKSZ campus account into an OpenAI-compatible API — in one click, entirely local.**
No third-party relay, no cloud in the middle.

```text
① Account login        your campus credentials, used once, kept in local memory only
② Local session store  session ids live on this machine, so long tasks survive upstream context loss
③ Tool stripping       the platform's own 16 tools are named and disabled in the prompt
④ Web dashboard        create keys, watch usage and quota, switch themes — no CLI needed
⑤ Proven locally       34 lecture notes (408k characters / 295 pages) + 6 exam papers, all produced through it
```

---

## Install

Windows:

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
notepad .env          # campus account, password, upstream URL
run.bat
```

The script creates a venv, installs dependencies, writes `.env`, and puts a shortcut on the desktop.
Then open <http://127.0.0.1:8800> — the console is already there.

Anywhere else:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp env.example .env && $EDITOR .env
python gateway.py
```

Smoke test:

```bash
curl http://127.0.0.1:8800/health     # {"ok": true, "models": [...]}
curl http://127.0.0.1:8800/api/quota  # real campus bill: tokens / list price / paid
```

---

## What it looks like

![TuitionFlow console](docs/screens/hero-dark.png)

One page for the whole thing: requests, tokens, latency, failure rate, a 7-day usage chart, every
recent request with its status and duration, and per-key spend. All of it read from the SQLite file
the gateway writes — no fixtures.

Light theme, same layout (toggle bottom-right, remembered in localStorage):

![TuitionFlow console, light theme](docs/screens/hero-light.png)

---

### What the output looks like

Three pages cut straight from the real artifacts:

| Lecture: source quotes + exam mapping | Paper: question booklet | Paper: answer key |
|---|---|---|
| ![lecture](docs/screens/sample-lecture.png) | ![paper](docs/screens/sample-paper.png) | ![answers](docs/screens/sample-answers.png) |

### What produced those files

The content was produced by [bb6 (bobanana6)](https://github.com/ProfYangShengXu/bobanana6):
it cuts a large task into N blocks, runs a session per block, and requires the deliverable to be a
file on disk rather than a chat reply.

```text
34 lectures     one block each, deliverable lecture.md, judged by "9 sections, each non-empty"
6 papers        each split into two blocks (multiple choice / short answer), merged afterwards
Judging         file existence, size and structure are checked by scripts, never by the model itself
Failure records exit_reason and the raw errors text land in commit.json — attribution, not guessing
```

That pipeline is also where the gateway's features came from: **every one of them was fed by a
specific failure**, not designed up front. "The platform's native tools keep interrupting the task"
was discovered after one block spun for 40 turns; the 100,000-character upstream cap showed up as
`HTTP 502 最多 100000 字` at 60% completion.

---

## Internals

### Sessions live here, not upstream

Upstream hands back a `chat_session_id`, but it dies whenever our side prunes the message list:

```text
Identity    keyed on the stable head only (system + first user message)
Sending     same head and more messages → send the delta; otherwise resend everything
```

Hashing the whole message list meant pruning invalidated the hash every turn, so every turn fell
back to a full resend (15 of 15 observed). With the stable head, 13 of 15 turns went delta.

### Strip the upstream's own tools

The platform mounts 15 native tools (`web_search`, `show_widget`, `campus_ask`, `mind_map`,
`spawn_subagent`, …). They are irrelevant to our task, but the model reaches for them anyway —
one block burned 40 turns and 22,000 events doing that.

```text
① Named blocklist   16 names listed explicitly in the prompt —
                    not "other tools are unavailable", which is too vague to act on
② Filter after parse  calls whose name is not in the declared menu are dropped, counted in foreign_calls
③ One corrective     reply listing only the tools that do exist, so the next step can be right
```

Text conventions for tool calls are not standard either; five are parsed:

```text
{"tool_calls":[{"name":…,"arguments":{…}}]}                    OpenAI shape
{"tool":"…","arguments":{…}}                                   legacy
<tool_call>name<arg_key>k</arg_key><arg_value>v</arg_value>…   Qwen2.5
<tool_call><function=name><parameter>…</parameter>…            Qwen3
Action: name / Action Input: {…}                               ReAct
```

### Upstream caps a single message at 100,000 characters

Exceeding it returns `HTTP 502 request.invalid: 消息过长`, and **every subsequent turn fails too**.
The gateway truncates before sending:

```python
PROMPT_MAX_CHARS = 90_000      # 10% headroom
# keep the first 35% and the tail, replace the middle with one line
# every trigger increments prompt_capped in /health
```

It fired once in production — and that block only finished the last sections because of it.

### Unknown protocols get named errors

Model aliases resolve to real names; upstreams speaking a different protocol
(`anthropic-messages`, `openai-responses`) get an explicit 400 instead of something to guess at.

### Usage and keys

Every key's requests, tokens, latency and status codes land in local SQLite; `/api/usage` aggregates
by day / model / key. Creating and disabling keys requires the master key; child keys store sha256 only.

### Known limits

```text
Session rotation   not implemented (design: rotate at 60k chars with a structured handover);
                   long sessions still grow until they hit the cap
Streaming          no passthrough; replies are buffered and returned once
Upstream protocol  one only (start/msg/end SSE); others need an adapter
Quota              read-only; most pools report spend, not remaining
Context quality    belongs to the upstream — the gateway can keep a session alive,
                   it cannot make a chat model behave like a coding agent for 40 turns
```

MIT — see `LICENSE`. [中文](README.md)
