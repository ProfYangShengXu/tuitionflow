# TuitionFlow Gateway

**English** · [中文](README.zh-CN.md)

A gateway for a problem that looks small and is not: **the model you can reach is not a model — it is
an assistant.** It has a persona, its own tools, a plain `/chat/` endpoint with no `tools` parameter,
and a session id. Your agent harness, meanwhile, speaks OpenAI: it sends `tools`, it expects
`tool_calls`, and it decides whether work was done by whether a tool ran.

This gateway is the seam between those two worlds. One process, one SQLite file, one endpoint your
harness already understands. Beta, exercised against one upstream and ~34 long document tasks.

---

## The shape of the problem

Three mismatches have to be resolved on every single request, and each one fails in a way that looks
like "the model is bad" until you look at the wire:

**1. Tool calling is emulated, not negotiated.** The upstream has no function-calling. So the gateway
renders your tool schemas into the prompt and asks for a JSON object back. But the model was trained on
half a dozen text conventions, and it will use whichever one it feels like:

```text
{"tool_calls":[{"name":"write","arguments":{...}}]}          OpenAI
{"tool":"write","arguments":{...}}                           legacy
<tool_call>write<arg_key>p</arg_key><arg_value>x</arg_value></tool_call>   Qwen2.5
<tool_call><function=write><parameter=p>x</parameter></function></tool_call>  Qwen3
Action: write / Action Input: {...}                          ReAct
```

All five are parsed into real `tool_calls`. The alternative — one regex, one dialect — means the
harness sees an empty call list and blames the model.

**2. The assistant has tools you did not declare.** `web_search`, `show_widget`, `campus_ask`,
`mind_map`, `spawn_subagent`… The model reaches for them mid-task, especially after long reads. The
harness answers `unknown_tool`, the model tries again, and the block spins: one observed run burned
40 turns and 22k events this way. The gateway drops every call whose name is not in the declared menu,
then re-asks exactly once with the list of tools that *do* exist. It is a protocol fix, not a prompt
wish.

**3. The conversation lives in two places.** The upstream keeps history behind a `chat_session_id`;
the harness also keeps history and periodically rewrites it (context pruning). Send a full prompt every
turn and you pay for the same text ten times; send a delta keyed on a hash of the whole message list
and pruning invalidates the hash every turn, so you fall back to full resends anyway (observed: 15
resends in 15 turns). The gateway keys session identity on the **stable head** (system + first user
message) and counts messages monotonically. Rewrites in the middle no longer break continuity;
compression still does, and is treated as a reset.

---

## Request lifecycle

```
POST /v1/chat/completions {messages, tools, stream}
 │
 ├─ resolve model (real name first, aliases second; unsupported protocols refused by name)
 ├─ conversation key: explicit X-Session-Id, else content hash of the head + tools signature
 ├─ build the prompt:  messages → flattened text, tool block appended ONCE per session
 ├─ delta or full?     stable head matches and message count grew → delta; else full
 ├─ upstream POST /chat/ {content, chat_session_id, parent_idx}   (SSE)
 ├─ collect: start → msg* → end, with an idle watchdog (no event for N s → 504)
 ├─ parse: JSON shapes → XML dialects → ReAct → filter by declared names → one corrective re-ask
 ├─ record usage (key, model, tokens, latency, status) into SQLite
 └─ reply OpenAI-shaped: message.tool_calls or message.content
```

Everything on that path is observable: `/health` carries the counters that matter (`delta_turns`,
`resets`, `foreign_calls`, `nudges`, `empty_replies`), and the gateway writes an empty-reply capture
(raw SSE) whenever the upstream returns nothing — because "the model said nothing" and "we read
nothing" are different bugs and you cannot tell them apart from the client side.

---

## What it looks like

![TuitionFlow console](docs/screens/hero-dark.png)

One page for the whole thing: requests, tokens, latency, failure rate, a 7-day usage chart,
every recent request with its status, and per-key spend — all read from the same SQLite file
the gateway writes. Light theme, same layout:

![TuitionFlow console, light theme](docs/screens/hero-light.png)


## What ships

| Piece | What it is |
|---|---|
| `gateway.py` | the whole server: upstream client, prompt assembly, parser, key store, usage DB, HTTP |
| `index.html` | single-file console: overview, quota, per-key usage, API keys, docs (no build step) — dark/light theme, no framework |
| `install.ps1` | Windows installer: venv, deps, `.env`, desktop shortcut |
| `env.example` | every knob, commented |

APIs: `/v1/chat/completions`, `/v1/models`, `/health`, `/metrics`, `/api/keys`, `/api/usage`,
`/api/quota`, `/api/estimate`.

---

## Install

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1   # venv + deps + .env + shortcut
notepad .env                                           # upstream + credentials + key
run.bat
curl http://127.0.0.1:8800/health
```

Anywhere else: `python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt &&
cp env.example .env && python gateway.py`.

---

## What it was actually used for

The first real workload was a study-materials pipeline: one agent harness producing exam-prep
lecture notes for two university courses, with the gateway as its only model path.

```text
34 lecture notes        408,000 characters, 9 fixed sections each
                        (verbatim source quotes with page numbers + plain-Chinese explanation)
6 exam papers           20 multiple-choice + 6 short-answer each, every question citing a lecture/page
                        split into a question booklet and an answer key
295 printed pages       two A4 books, 154 + 141 pages
55 printed pages        four exam PDFs — question booklets (30) + answer keys (25)
```

None of that is a benchmark. It is the reason the gateway has the features it has — each one was
added after a specific failure showed up in the output:

| What broke | What the gateway gained |
|---|---|
| Model answered with prose, never called `write` | tool-call parsing from five text dialects + a corrective re-ask |
| Model reached for the platform's own tools (`show_widget`, `mind_map`) | drop undeclared names, re-ask with the real menu |
| Sessions died mid-document | stable-head session identity; delta turns instead of full resends |
| `HTTP 502 request.invalid: 最多 100000 字` at 60% completion | `_cap_prompt` (90k, head + tail kept, middle elided) |
| Failures looked identical (`failed: runtime`) | record `errors` in the commit; count `prompt_capped` |

First pass produced 21 of 34 complete notes. After the fixes above, 34 of 34 — the last two took
several rounds, and one of them genuinely needed the prompt cap.

## Where it breaks (read this before pointing it at something real)

- **It is a credential holder.** The gateway logs in with your account and keeps the session in
  memory. Bind it to `127.0.0.1`; put real auth in front if you expose it.
- **It is a personal integration, not an official client.** Check the upstream's terms before using
  it against a service you do not own. Nothing here bypasses authentication.
- **One upstream protocol.** Streaming SSE with `start`/`msg`/`end`. Anything else needs an adapter
  in `chat()` / `collect()`.
- **No streaming passthrough.** Responses are buffered, then returned once.
- **Anthropic-messages and OpenAI-responses upstreams are not implemented** — they return a named
  error rather than a confusing one.
- **Quota is read-only.** Most pools report spend, not remaining; `/api/quota` does not invent the
  difference.
- **The upstream caps a single message at 100,000 characters** (observed: HTTP 502
  `request.invalid`). Prompts are capped at 90,000 with head/tail kept and the middle elided;
  `prompt_capped` in `/health` counts how often that fired. Session rotation with a handover
  summary is designed but not implemented — long sessions still grow until they hit the cap.
- **Context quality is the upstream's.** The gateway can keep a session alive and keep the prompt
  small; it cannot make a chat model behave like a coding agent for 40 turns.

MIT. See `LICENSE`.
