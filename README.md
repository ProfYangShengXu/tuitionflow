# TuitionFlow Gateway

An OpenAI-compatible gateway that sits in front of a **chat-only upstream** (one that has no
`tools` parameter) and gives it real tool calling, per-key usage accounting and quota reads.

Built for the case where the upstream is a campus/enterprise assistant: it already has its own
native tools, its own persona, and a plain `/chat/` endpoint. This gateway turns that into
something a coding agent harness can drive — `tools` in, `tool_calls` out, usage in a local DB.

> **Status: beta (v0.1.0).** It has been exercised against one upstream and ~34 long
> document-generation tasks. Treat it as a working reference, not a supported product.

---

## What it does

```
client (OpenAI SDK / agent harness)
        │  POST /v1/chat/completions   {messages, tools}
        ▼
  ┌──────────────────────────────────────────────────┐
  │ TuitionFlow gateway                              │
  │  · renders the tool schema into the prompt       │
  │  · parses 5 reply dialects back into tool_calls  │
  │  · drops tool names that were never declared     │
  │  · keeps an upstream session, sends deltas       │
  │  · records usage per API key in SQLite           │
  └──────────────────────────────────────────────────┘
        │  POST {UPSTREAM}/chat/   {content, chat_session_id, parent_idx}
        ▼
   chat-only upstream (SSE stream, no tools parameter)
```

### The five things that actually matter

1. **Multi-dialect tool-call parsing.** Chat-only models emit tool calls as text in several
   shapes. The gateway accepts all of them:
   ```text
   {"tool_calls":[{"name":"write","arguments":{...}}]}         OpenAI shape
   {"tool":"write","arguments":{...}}                          legacy shape
   <tool_call>write<arg_key>path</arg_key><arg_value>x</arg_value></tool_call>     Qwen2.5
   <tool_call><function=write><parameter=path>x</parameter></function></tool_call> Qwen3
   Action: write / Action Input: {...}                        ReAct
   ```
2. **Undeclared tool names are dropped, not forwarded.** Upstream assistants come with their own
   tools (`web_search`, `show_widget`, `campus_ask`, …). Left alone, the model calls them in a loop
   and the harness sees `unknown_tool` forever. The gateway filters them and re-asks once with the
   list of tools that *do* exist.
3. **Delta turns with a stable identity.** The upstream keeps the conversation; the gateway sends
   only new messages. Identity is decided by a hash of the *stable head* (system + first user), so
   a harness that rewrites old tool outputs (context pruning) does not force a full resend every turn.
4. **No prompt bloat.** The tool block is appended once, on the first turn of a session. Delta
   turns carry new messages only.
5. **Usage you can audit.** Every request lands in SQLite (`/api/usage`), per API key
   (`/api/keys`), plus the upstream's own billing endpoint (`/api/quota`).

---

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI-compatible chat, with tools |
| GET | `/v1/models` | model list (real names first, aliases second) |
| GET | `/health` | liveness + counters (`delta_turns`, `resets`, `foreign_calls`, …) |
| GET | `/metrics` | Prometheus text |
| GET/POST/DELETE | `/api/keys` | per-key management (admin key required) |
| GET | `/api/usage` | requests / tokens / latency, optionally per key |
| GET | `/api/quota` | upstream billing (what was *spent*, not what is left) |
| POST | `/api/estimate` | heuristic token estimate (never a billing source) |

---

## Install (Windows)

```powershell
# 1. Python 3.10+ must be on PATH
powershell -ExecutionPolicy Bypass -File install.ps1

# 2. edit .env (copy from env.example) — upstream URL + credentials + a gateway key
notepad .env

# 3. start
run.bat
```

`install.ps1` creates a venv, installs `requests`, writes `.env` from the example if missing, and
creates a desktop shortcut.

### Manual / other platforms

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp env.example .env      # then edit
python gateway.py        # listens on 127.0.0.1:8800 by default
```

---

## Configuration (`env.example`)

```ini
# upstream
UPSTREAM_BASE=https://example.edu/ai          # no trailing slash
UPSTREAM_SERVICE=chat-service                 # x-service header, if the upstream needs one
CUHK_ENV=/path/to/credentials.env             # optional: file holding login credentials

# gateway
CUHK_GATEWAY_PORT=8800
CUHK_GATEWAY_BIND=127.0.0.1
CUHK_GATEWAY_KEY=sk-change-me                 # admin key (never commit the real one)
CUHK_GATEWAY_USAGE_DB=./usage.db
CUHK_GATEWAY_USAGE_CHARS=51200                # tool-result cap before paging
CUHK_GATEWAY_DELTA=1                          # 1 = send deltas, 0 = always full
CUHK_GATEWAY_NUDGE=1                          # 1 = one corrective re-ask when no tool call
```

---

## Security notes

- **Bind to `127.0.0.1`** unless you put a real auth layer in front. `/api/usage` and `/api/keys`
  are admin-only, but the gateway itself is a credential holder for the upstream.
- Credentials live in `.env`; it is git-ignored. Child API keys are stored as SHA-256 with a
  visible 8-char prefix; the plaintext is returned exactly once.
- The gateway is a personal integration, not an official client. **Check your upstream's terms of
  service before pointing it at a service you do not own.** Nothing here bypasses authentication:
  it logs in with your own credentials, exactly as your browser does.

---

## Known limits

- One upstream protocol (streaming SSE with `start`/`msg`/`end` events). Other shapes need an
  adapter in `Upstream.chat()` / `Upstream.collect()`.
- No streaming passthrough to the client yet: the gateway buffers and replies once.
- Anthropic-messages and OpenAI-responses upstreams are not implemented.
- Quota is read-only: most campus pools report *spend*, not *remaining*.

---

## Licence

MIT. See `LICENSE`.
