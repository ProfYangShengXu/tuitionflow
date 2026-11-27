#!/usr/bin/env python3
"""CUHK-SZ AI 平台 → OpenAI 兼容网关（v2）。

上游：POST https://ai.cuhk.edu.cn/chat/ 的 NDJSON 流，**不支持 function calling**。
所以带 tools 的请求走「提示词模拟工具调用」，v2 在 v1 之上补了四件事：
  ① 占位符：多行内容/命令放 fenced block，JSON 里写 USE_BLOCK_n，解析后替换
  ② 容错解析：括号平衡 → 轻量修复（单引号/尾逗号/字符串内换行）→ 正则兜底
  ③ 形态兼容：{"tool":…} / {"name":…} / {"tool_calls":[…]} 三种都收
  ④ 不泄漏：解析失败不把"像调用"的正文当答案
先验：gemini-web-api/gemini_openai/tools.py、LiteLLM add_function_to_prompt、
      vLLM --tool-call-parser 与 tool_choice=required。

边界：本地单人使用；cookie 过期自动重登一次；限速并发 1；日志不落 prompt。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

AI = "https://ai.cuhk.edu.cn"
STS = "https://sts.cuhk.edu.cn/adfs/oauth2/authorize"
CLIENT_ID = "b6256bb2-333a-4a67-8246-21c8a2b245ed"
SECRETS = Path(os.environ.get("CUHK_ENV", r"C:\Users\45140\AppData\Local\hermes\secrets\cuhk.env"))

MODELS = {
    # 本地两个：不计额度（2026-11-26 实测 /billing/user/amount：304M tokens 原价 ¥92.83，实付 ¥0）
    "glm-5.3-flash": "glm-5.3-flash",
    "qwen3.8-27b": "qwen3.8-27b",
    # ★ 外部模型（api_type=chat.completion，与本网关上送格式兼容）：会真的烧配额
    "deepseek-flash": "deepseek-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
    "doubao-seed-2-1-turbo-260628": "doubao-seed-2-1-turbo-260628",
    "doubao-seed-evolving": "doubao-seed-evolving",
    "gemini-3.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-3.8-flash": "gemini-3.8-flash",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "kimi-k3.1-pro": "kimi-k3.1-pro",
}
#: 学校平台另外两个走别的协议：登记进 /v1/models，但调用时给具名错误，不装作能用。
UNSUPPORTED_API = {
    "claude-haiku-5-5": "messages",   # Anthropic Messages API
    "gpt-6-luna": "response",         # OpenAI Responses API
}

# CU-GW-12: 学校平台的用量接口（2026-11-26 抓自前端 bundle 的真实请求）
#   POST /billing/user/amount  → 汇总：amount/originalAmount/quotaAmount/tokenTotal
#   POST /billing/user/get     → 明细：每条请求 product/cost/original_cost + remark.entries
# 两个都必须带 x-service: uniauth-gf，少了回 404（不是 403，容易被误判成路径写错）。
BILLING_HDR = {"content-type": "application/json", "x-service": "uniauth-gf",
               "accept": "*/*"}
CST = timezone(timedelta(hours=8))


#: CU-GW-13：纯后端的用量估算（前端不再暴露估算器）。
#: 输入价（人民币 / 1M tokens），取自学校「模型价格」页；峰谷价的按谷时记，只作估算。
PRICE_IN_CNY = {
    "glm-5.3-flash": 0.80,
    "qwen3.8-27b": 3.00,
    "deepseek-flash": 1.00,
    "deepseek-v4-pro": 4.50,
    "doubao-seed-2-1-turbo-260628": 6.00,
    "doubao-seed-evolving": 3.00,
}


def estimate_tokens(text: str) -> dict:
    """把一段文本估成 token 数 —— 确定性的启发式，只用于「用户花了多少」的粗估。

    ★ 它不是计费依据：真正的账单来自学校平台的 `/billing/user/amount`。
    这里给的是**没有账单可读时**（例如只拿到请求体）的兜底估算。
    """
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z][A-Za-z'-]*", text))
    rest = max(0, len(text) - cjk)
    return {
        "tokens": int(round(cjk * 0.62 + latin * 1.3 + rest * 0.5)),
        "cjk_chars": cjk,
        "latin_words": latin,
        "other_chars": rest,
    }


def _quota_window(range_key: str):
    now = datetime.now(CST)
    if range_key in ("cycle", "today"):
        start = now.replace(hour=1, minute=0, second=0, microsecond=0)
        if start > now:
            start -= timedelta(days=1)
    elif range_key == "1d":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif range_key == "30d":
        start = now - timedelta(days=30)
    else:
        start = now - timedelta(days=7)
    return start, now
# CU-GW-04: dsh/其它客户端会用自己的模型 id（deepseek-v4-flash / deepseek-flash），
# 网关把它们映射到学校平台上真实存在的 slug；别名同时出现在 /v1/models 里，
# 否则客户端 discovery 会报 "unknown model"。
MODEL_ALIASES = {"deepseek-v4-flash": "glm-5.3-flash"}
DEFAULT_MODEL = "glm-5.3-flash"
LOCAL_KEY = os.environ.get("CUHK_GATEWAY_KEY", "sk-local-cuhk")
PORT = int(os.environ.get("CUHK_GATEWAY_PORT", "8800"))
BIND = os.environ.get("CUHK_GATEWAY_BIND", "127.0.0.1")
MIN_INTERVAL = float(os.environ.get("CUHK_GATEWAY_MIN_INTERVAL", "0"))

# CU-GW-11：会话隔离与并发治理（spec: Desktop\code\gateway-spec\001-session-isolation）
# ★ 全局 sleep 间隔已废弃 —— 它把所有会话串成一条队列。默认 0，留这个 env 只为排障。
SESSION_HEADER = os.environ.get("CUHK_GATEWAY_SESSION_HEADER", "1") != "0"
KEY_MSGS = max(1, int(os.environ.get("CUHK_GATEWAY_KEY_MSGS", "3")))
SESSION_TTL = float(os.environ.get("CUHK_GATEWAY_SESSION_TTL", "1800"))
MAX_SESSIONS = max(1, int(os.environ.get("CUHK_GATEWAY_MAX_SESSIONS", "200")))
MAX_CONCURRENCY = max(1, int(os.environ.get("CUHK_GATEWAY_MAX_CONCURRENCY", "8")))

_lock = threading.Lock()
_last = [0.0]
STATS = {"requests": 0, "tool_calls": 0, "parse_failed": 0, "busy": 0, "client_gone": 0}

#: CU-GW-14：用量落库（P0）。内存 STATS 只反映本进程，重启归零；
#: 这里把每次 /v1/chat/completions 写成一行 SQLite，看板/配额才有跨重启口径。
#: 路径可用 CUHK_GATEWAY_USAGE_DB 覆盖；默认与 gateway.py 同目录。
USAGE_DB_PATH = Path(os.environ.get(
    "CUHK_GATEWAY_USAGE_DB",
    str(Path(__file__).resolve().parent / "usage.db")))
try:
    MONTHLY_BUDGET_CNY = float(os.environ.get("CUHK_GATEWAY_MONTHLY_BUDGET_CNY", "200"))
except ValueError:
    MONTHLY_BUDGET_CNY = 200.0
USAGE_RANGES = {"1d": 1, "7d": 7, "30d": 30}

#: CU-GW-16：子 key（API Key 管理）。
#: 主 key（env CUHK_GATEWAY_KEY）不落库，作为管理用超级 key，key_id 记为 0。
#: 子 key 明文只在创建时返回一次；库里只存 sha256 与前 8 位 prefix。
MASTER_KEY_ID = 0
KEY_PREFIX_LEN = 8
KEY_NAME_MAX = 64
#: 估算费用用的价格表已有 PRICE_IN_CNY；没有价格的模型（本地/未定价）按 0 记并标注。

#: 全局并发闸门。抢不到**立即** 429，不排队 —— 排队会把 8 块的 run 拖成串行。
_SEM = threading.Semaphore(MAX_CONCURRENCY)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _iso(ts: float | None) -> str | None:
    """epoch → 本地时区 ISO；None 原样返回（用于「从未使用」）。"""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), CST).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


#: CU-GW-16: 上游最近一次换票（登录）时间，/health 暴露给前端「上次换票」。
UP_LOGIN = {"at": None, "count": 0}


class UsageStore:
    """请求级用量的 SQLite 落库（P0）。

    口径（别混）：
      - requests / status / latency_ms 是网关真实计数；
      - input/output tokens 是 estimate_tokens() 的启发式估算 —— 上游不回单次用量；
      - 与学校 /billing/user/amount 的账单不是同一口径，不能互相冒充。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with closing(self._connect()) as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute(
                "CREATE TABLE IF NOT EXISTS usage ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ts REAL NOT NULL,"
                " day TEXT NOT NULL,"
                " model TEXT NOT NULL,"
                " session TEXT NOT NULL,"
                " input_tokens INTEGER NOT NULL DEFAULT 0,"
                " output_tokens INTEGER NOT NULL DEFAULT 0,"
                " requests INTEGER NOT NULL DEFAULT 1,"
                " status INTEGER NOT NULL DEFAULT 200,"
                " latency_ms INTEGER)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_usage_model ON usage(model)")
            # CU-GW-16: 归属列是增量迁移 —— 旧库直接 ALTER，已有行默认归主 key(0)。
            cols = {r[1] for r in c.execute("PRAGMA table_info(usage)")}
            if "key_id" not in cols:
                c.execute("ALTER TABLE usage ADD COLUMN key_id INTEGER NOT NULL DEFAULT 0")
            c.execute("CREATE INDEX IF NOT EXISTS idx_usage_key ON usage(key_id)")
            c.execute(
                "CREATE TABLE IF NOT EXISTS api_keys ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT NOT NULL,"
                " prefix TEXT NOT NULL,"
                " sha256 TEXT NOT NULL UNIQUE,"
                " created_at REAL NOT NULL,"
                " last_used_at REAL,"
                " disabled INTEGER NOT NULL DEFAULT 0)")
            c.commit()

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.path), timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def record(self, *, ts: float, day: str, model: str, session: str,
               input_tokens: int, output_tokens: int, status: int,
               latency_ms: int, key_id: int = MASTER_KEY_ID) -> None:
        with self._lock:
            try:
                with closing(self._connect()) as c:
                    c.execute(
                        "INSERT INTO usage (ts, day, model, session, input_tokens,"
                        " output_tokens, requests, status, latency_ms, key_id)"
                        " VALUES (?,?,?,?,?,?,1,?,?,?)",
                        (float(ts), str(day), str(model), str(session)[:120],
                         int(input_tokens), int(output_tokens), int(status),
                         int(latency_ms), int(key_id)))
                    c.commit()
            except sqlite3.Error as exc:
                log(f"usage db write failed: {exc}")

    # ---- CU-GW-16: 子 key 管理（表与 usage 同库） ----
    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_key(self, name: str) -> tuple[dict, str]:
        """新建子 key，返回 (行, 明文)。明文**只在这里出现一次**，不落库。"""
        token = "sk-" + secrets.token_hex(24)
        now = time.time()
        row = {"id": None, "name": str(name)[:KEY_NAME_MAX],
               "prefix": token[:KEY_PREFIX_LEN], "created_at": now,
               "last_used_at": None, "disabled": 0}
        with self._lock:
            with closing(self._connect()) as c:
                cur = c.execute(
                    "INSERT INTO api_keys (name, prefix, sha256, created_at,"
                    " last_used_at, disabled) VALUES (?,?,?,?,NULL,0)",
                    (row["name"], row["prefix"], self._hash(token), now))
                row["id"] = int(cur.lastrowid)
                c.commit()
        return row, token

    def list_keys(self) -> list[dict]:
        with closing(self._connect()) as c:
            return [dict(r) for r in c.execute(
                "SELECT id, name, prefix, created_at, last_used_at, disabled"
                " FROM api_keys ORDER BY disabled, id")]

    def get_key(self, key_id: int) -> dict | None:
        with closing(self._connect()) as c:
            r = c.execute(
                "SELECT id, name, prefix, created_at, last_used_at, disabled"
                " FROM api_keys WHERE id = ?", (int(key_id),)).fetchone()
        return dict(r) if r else None

    def resolve_key(self, token: str) -> dict | None:
        """按 sha256 找 key；命中就返回行（含 disabled），不负责是否放行。"""
        if not token:
            return None
        with closing(self._connect()) as c:
            r = c.execute(
                "SELECT id, name, prefix, created_at, last_used_at, disabled"
                " FROM api_keys WHERE sha256 = ?", (self._hash(token),)).fetchone()
        return dict(r) if r else None

    def touch_key(self, key_id: int) -> None:
        if int(key_id) == MASTER_KEY_ID:
            return
        try:
            with self._lock:
                with closing(self._connect()) as c:
                    c.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                              (time.time(), int(key_id)))
                    c.commit()
        except sqlite3.Error as exc:
            log(f"api key touch failed: {exc}")

    def disable_key(self, key_id: int) -> bool:
        """软删：只把 disabled 置 1，不物理删除，历史用量仍可归属。"""
        with self._lock:
            with closing(self._connect()) as c:
                cur = c.execute("UPDATE api_keys SET disabled = 1 WHERE id = ?",
                                (int(key_id),))
                c.commit()
                return cur.rowcount > 0

    def key_usage(self, range_key: str) -> list[dict]:
        """每个 key 在窗口内的 requests / tokens / 估算费用；含停用 key 与主 key。"""
        days = USAGE_RANGES[range_key]
        today = datetime.now(CST).date()
        start = (today - timedelta(days=days - 1)).isoformat()
        with closing(self._connect()) as c:
            rows = c.execute(
                "SELECT key_id, model, SUM(requests) req, SUM(input_tokens) inp,"
                " SUM(output_tokens) out,"
                " SUM(CASE WHEN status >= 400 THEN requests ELSE 0 END) failed"
                " FROM usage WHERE day >= ? GROUP BY key_id, model",
                (start,)).fetchall()
            keys = [dict(r) for r in c.execute(
                "SELECT id, name, prefix, created_at, last_used_at, disabled"
                " FROM api_keys ORDER BY disabled, id")]
        agg: dict[int, dict] = {}
        for r in rows:
            kid = int(r["key_id"])
            e = agg.setdefault(kid, {
                "requests": 0, "input_tokens": 0, "output_tokens": 0,
                "failed_requests": 0, "estimated_cost_cny": 0.0,
                "priced_tokens": 0, "unpriced_tokens": 0,
            })
            e["requests"] += int(r["req"])
            e["input_tokens"] += int(r["inp"])
            e["output_tokens"] += int(r["out"])
            e["failed_requests"] += int(r["failed"])
            tok = int(r["inp"]) + int(r["out"])
            price = PRICE_IN_CNY.get(str(r["model"]))
            if price is None:
                e["unpriced_tokens"] += tok
            else:
                e["priced_tokens"] += tok
                e["estimated_cost_cny"] += tok / 1_000_000.0 * price
        out = []
        for kid in [MASTER_KEY_ID] + [int(k["id"]) for k in keys]:
            e = agg.get(kid) or {}
            meta = next((k for k in keys if int(k["id"]) == kid), None)
            if kid == MASTER_KEY_ID:
                name, prefix, disabled = "主 key（超级）", "—", 0
                created, last_used = None, None
            else:
                name, prefix = meta["name"], meta["prefix"]
                disabled = int(meta["disabled"])
                created, last_used = meta["created_at"], meta["last_used_at"]
            tokens = int(e.get("input_tokens", 0)) + int(e.get("output_tokens", 0))
            out.append({
                "key_id": kid,
                "name": name,
                "prefix": prefix,
                "disabled": bool(disabled),
                "created_at": _iso(created),
                "last_used_at": _iso(last_used),
                "requests": int(e.get("requests", 0)),
                "tokens": tokens,
                "input_tokens": int(e.get("input_tokens", 0)),
                "output_tokens": int(e.get("output_tokens", 0)),
                "failed_requests": int(e.get("failed_requests", 0)),
                "estimated_cost_cny": round(float(e.get("estimated_cost_cny", 0.0)), 6)
                if tokens else 0.0,
                "priced_tokens": int(e.get("priced_tokens", 0)),
                "unpriced_tokens": int(e.get("unpriced_tokens", 0)),
            })
        return out

    def summary(self, range_key: str, key_id: int | None = None) -> dict:
        days = USAGE_RANGES[range_key]
        today = datetime.now(CST).date()
        start = today - timedelta(days=days - 1)
        start_s, end_s = start.isoformat(), today.isoformat()
        # CU-GW-16: key_id 过滤 —— 只影响 where，不改变 range 语义。
        where = "day >= ?"
        params: list = [start_s]
        if key_id is not None:
            where += " AND key_id = ?"
            params.append(int(key_id))
        where_u = where.replace("day >= ?", "u.day >= ?").replace(
            "AND key_id = ?", "AND u.key_id = ?")
        with closing(self._connect()) as c:
            day_rows = c.execute(
                "SELECT day, SUM(requests) req, SUM(input_tokens) inp,"
                " SUM(output_tokens) out,"
                " SUM(CASE WHEN status >= 400 THEN requests ELSE 0 END) failed"
                f" FROM usage WHERE {where} GROUP BY day ORDER BY day",
                params).fetchall()
            model_rows = c.execute(
                "SELECT model, SUM(requests) req, SUM(input_tokens) inp,"
                " SUM(output_tokens) out,"
                " SUM(CASE WHEN status >= 400 THEN requests ELSE 0 END) failed,"
                " AVG(CASE WHEN latency_ms IS NOT NULL THEN latency_ms END) avg_ms"
                f" FROM usage WHERE {where} GROUP BY model"
                " ORDER BY (SUM(input_tokens) + SUM(output_tokens)) DESC",
                params).fetchall()
            status_rows = c.execute(
                "SELECT status, SUM(requests) n FROM usage"
                f" WHERE {where} GROUP BY status ORDER BY status",
                params).fetchall()
            tot = c.execute(
                "SELECT COALESCE(SUM(input_tokens),0) inp,"
                " COALESCE(SUM(output_tokens),0) out,"
                " COALESCE(SUM(CASE WHEN status >= 400 THEN requests ELSE 0 END),0) failed,"
                " COUNT(DISTINCT session) sessions, MIN(day) first_day"
                f" FROM usage WHERE {where}", params).fetchone()
            lat = [int(r[0]) for r in c.execute(
                "SELECT latency_ms FROM usage"
                f" WHERE {where} AND latency_ms IS NOT NULL ORDER BY latency_ms",
                params)]
            recent = c.execute(
                "SELECT ts, day, model, session, input_tokens, output_tokens,"
                " status, latency_ms FROM usage"
                f" WHERE {where} ORDER BY id DESC LIMIT 6", params).fetchall()
            key_rows = c.execute(
                "SELECT u.key_id, COALESCE(k.name,'主 key（超级）') name,"
                " COALESCE(k.prefix,'—') prefix, COALESCE(k.disabled,0) disabled,"
                " SUM(u.requests) req, SUM(u.input_tokens) inp, SUM(u.output_tokens) out,"
                " SUM(CASE WHEN u.status >= 400 THEN u.requests ELSE 0 END) failed"
                " FROM usage u LEFT JOIN api_keys k ON k.id = u.key_id"
                f" WHERE {where_u} GROUP BY u.key_id"
                " ORDER BY (SUM(u.input_tokens) + SUM(u.output_tokens)) DESC",
                params).fetchall()
            key_model_rows = c.execute(
                "SELECT key_id, model, SUM(input_tokens) inp, SUM(output_tokens) out"
                f" FROM usage WHERE {where} GROUP BY key_id, model",
                params).fetchall()

        costs: dict[int, float] = {}
        unpriced: dict[int, int] = {}
        for r in key_model_rows:
            kid = int(r["key_id"])
            tok = int(r["inp"]) + int(r["out"])
            price = PRICE_IN_CNY.get(str(r["model"]))
            if price is None:
                unpriced[kid] = unpriced.get(kid, 0) + tok
            else:
                costs[kid] = costs.get(kid, 0.0) + tok / 1_000_000.0 * price
        by_key = [{
            "key_id": int(r["key_id"]),
            "name": r["name"],
            "prefix": r["prefix"],
            "disabled": bool(r["disabled"]),
            "requests": int(r["req"]),
            "tokens": int(r["inp"]) + int(r["out"]),
            "input_tokens": int(r["inp"]),
            "output_tokens": int(r["out"]),
            "failed_requests": int(r["failed"]),
            "estimated_cost_cny": round(costs.get(int(r["key_id"]), 0.0), 6),
            "unpriced_tokens": int(unpriced.get(int(r["key_id"]), 0)),
        } for r in key_rows]

        dmap = {r["day"]: r for r in day_rows}
        by_day = []
        for i in range(days):
            d = (start + timedelta(days=i)).isoformat()
            r = dmap.get(d)
            by_day.append({
                "day": d,
                "requests": int(r["req"]) if r else 0,
                "input_tokens": int(r["inp"]) if r else 0,
                "output_tokens": int(r["out"]) if r else 0,
                "tokens": (int(r["inp"]) + int(r["out"])) if r else 0,
                "failed_requests": int(r["failed"]) if r else 0,
            })
        by_model = [{
            "model": r["model"],
            "requests": int(r["req"]),
            "input_tokens": int(r["inp"]),
            "output_tokens": int(r["out"]),
            "tokens": int(r["inp"]) + int(r["out"]),
            "failed_requests": int(r["failed"]),
            "avg_latency_ms": (round(float(r["avg_ms"]), 1)
                               if r["avg_ms"] is not None else None),
        } for r in model_rows]
        req = sum(int(r["req"]) for r in day_rows)
        inp, out, failed = int(tot["inp"]), int(tot["out"]), int(tot["failed"])
        p95 = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None
        return {
            "start": start_s,
            "end": end_s,
            "key_id": key_id,
            "totals": {
                "requests": req,
                "tokens": inp + out,
                "input_tokens": inp,
                "output_tokens": out,
                "failed_requests": failed,
                "failure_rate": round(failed / req * 100, 2) if req else 0.0,
                "sessions": int(tot["sessions"] or 0),
                "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
                "p95_latency_ms": p95,
                "by_status": {str(r["status"]): int(r["n"]) for r in status_rows},
            },
            "by_day": by_day,
            "by_model": by_model,
            "by_key": by_key,
            "first_day": tot["first_day"],
            "recent": [{
                "time": datetime.fromtimestamp(float(r["ts"]), CST).strftime("%H:%M:%S"),
                "day": r["day"],
                "model": r["model"],
                "session": r["session"],
                "tokens": int(r["input_tokens"]) + int(r["output_tokens"]),
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
                "status": int(r["status"]),
                "latency_ms": (int(r["latency_ms"])
                               if r["latency_ms"] is not None else None),
            } for r in recent],
        }


#: 进程级单例，在 main() 里初始化；失败时保持 None，/api/usage 会显式报错。
USAGE: UsageStore | None = None



class UpstreamIdle(Exception):
    """上游流没有新事件超过 CUHK_GATEWAY_IDLE_S：当作超时，由调用方返回 504。"""


class Upstream:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131"
        env = {}
        for line in SECRETS.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip().rstrip("\r")
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
        self.user, self.pwd = env["CUHK_STUDENT_ID"], env["CUHK_BB_PASSWORD"]
        self.login()

    def login(self) -> None:
        r0 = self.s.get(f"{AI}/auth/login?return_to=%2F", timeout=30)
        m = re.search(r"state=([A-Za-z0-9]+)", r0.text)
        if not m:
            raise RuntimeError("login page has no state")
        auth = (f"{STS}?client_id={CLIENT_ID}&response_type=code"
                f"&redirect_uri={AI}/auth/callback&resource={AI}&state={m.group(1)}")
        r1 = self.s.get(auth, timeout=30)
        act = re.search(r'action="([^"]+)"', r1.text).group(1).replace("&amp;", "&")
        if act.startswith("/"):
            act = "https://sts.cuhk.edu.cn" + act
        self.s.post(act, timeout=40, allow_redirects=True, data={
            "UserName": "cuhksz\\" + self.user, "Password": self.pwd,
            "AuthMethod": "FormsAuthentication", "Kmsi": "true"})
        ok = self.s.get(f"{AI}/chat/", timeout=20).status_code == 200
        UP_LOGIN["at"] = time.time()
        UP_LOGIN["count"] = int(UP_LOGIN.get("count", 0)) + 1
        log(f"login {'ok' if ok else 'FAILED'}")

    def chat(self, approach_id: str, content: str, session_id: str | None = None,
             parent_idx: int = -1):
        body = {"approach_id": approach_id, "params": {"thinking_effort": os.environ.get("CUHK_THINKING_EFFORT", "low")},
                "content": content, "parent_idx": parent_idx, "image_ids": [], "file_ids": [],
                "quota_pool": "Students Pool", "timezone": "Asia/Shanghai"}
        if session_id:
            # CU-GW-05: 平台自带会话（chat_session_id + parent_idx），
            # 顺着同一条会话只发增量，上游就能保留历史，单条 100k 字符上限只算增量。
            body["chat_session_id"] = session_id
        h = {"accept": "*/*", "content-type": "application/json", "origin": AI,
             "referer": f"{AI}/chat/", "x-service": "chat-service"}
        return self.s.post(f"{AI}/chat/", json=body, headers=h, stream=True, timeout=180)

    def collect(self, r):
        out = []
        raw = []  # ★ 2026-11-27：空回复取证用（只在正文为空时落盘）
        reason = []
        meta = {"sid": None, "idx": None, "ctx": None, "reasoning": ""}
        # CU-GW-06: 上游会发空行心跳，requests 的 read timeout 被反复重置，
        # 于是 iter_lines() 永不返回、连接永久挂死（实测 bb6 卡在 model/request 20+ 分钟）。
        # 这里给「多久没有一条真实事件」设独立上限，而不是只靠 socket 超时。
        idle_s = float(os.environ.get("CUHK_GATEWAY_IDLE_S", "120"))
        last = time.time()
        for line in r.iter_lines(decode_unicode=True):
            now = time.time()
            if now - last > idle_s:
                raise UpstreamIdle(
                    f"upstream sent no event for {now - last:.0f}s (limit {idle_s:.0f}s)")
            if not line:
                continue
            last = now
            if len(raw) < 400:
                raw.append(line[:2000])
            try:
                ev = json.loads(line)
            except Exception:
                continue
            _ev = str(ev.get("event"))
            _item = ev.get("item") or {}
            _kind = str(_item.get("type") or "")
            _key = _ev + ("|" + _kind if _kind else "")
            EVT[_key] = EVT.get(_key, 0) + 1
            if _key not in EVT_SAMPLE:
                EVT_SAMPLE[_key] = json.dumps(ev, ensure_ascii=False)[:600]
            if _ev == "start":
                meta["sid"] = ev.get("chat_session_id")
                meta["idx"] = ev.get("approach_msg_idx")
            elif _ev == "msg":
                _body = _item.get("content") or ""
                if _kind in ("thinking", "think", "thought", "reason", "reasoning"):
                    reason.append(_body)
                else:
                    out.append(_body)
            elif _ev == "end":
                meta["ctx"] = ev.get("ctx_token_cnt")
                meta["ctx_max"] = ev.get("max_context_length")
                meta["truncated"] = bool(ev.get("context_truncated"))
                break
        meta["reasoning"] = "".join(reason)
        if meta.get("ctx"):
            STATS["ctx_last"] = meta["ctx"]
            STATS["ctx_max"] = meta.get("ctx_max") or 0
            if meta.get("truncated"):
                STATS["ctx_truncated"] = STATS.get("ctx_truncated", 0) + 1
        if not "".join(out).strip():
            try:
                path = Path(f"/root/gw/empty_{int(time.time())}.jsonl")
                path.write_text("\n".join(raw), encoding="utf-8")
                log(f"empty reply captured -> {path} events={len(raw)}")
                STATS["empty_replies"] = STATS.get("empty_replies", 0) + 1
            except Exception as exc:  # noqa: BLE001
                log(f"empty capture failed: {exc}")
        return "".join(out), meta


UP: Upstream | None = None


def text_of(c) -> str:
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return "" if c is None else str(c)


def build_prompt(messages: list[dict], tools: list[dict] | None, tool_choice=None,
                 *, include_tools: bool = True) -> str:
    # ★ 2026-11-27：bb6 的 system 里写着「工具调用只从 tool_calls 通道读，写正文不算」，
    #   和网关的文本 JSON 协议直接冲突。这里把那一条**改写**成与本会话一致的说明，
    #   不是新增规则 —— 目的是消除矛盾，而不是再加一层话。
    _CLAIM = re.compile(
        r"Tool calls are read \*\*only\*\* from the tool channel.*?is not executed\.",
        re.S)
    _REPLACEMENT = ("Tool calls in this session are written as ONE JSON object in the reply body; "
                    "the exact shape is stated at the end of this prompt.")

    parts = []
    for m in messages:
        role = m.get("role", "user")
        if role == "tool":
            parts.append(f"TOOL_RESULT[{m.get('tool_call_id','')}]: {text_of(m.get('content'))}")
        elif role == "assistant" and m.get("tool_calls"):
            calls = [{"tool": (c.get("function") or {}).get("name"),
                      "arguments": (c.get("function") or {}).get("arguments")} for c in m["tool_calls"]]
            parts.append("ASSISTANT_CALL: " + json.dumps(calls, ensure_ascii=False))
        else:
            _body = text_of(m.get("content"))
            if role == "system":
                _body = _CLAIM.sub(_REPLACEMENT, _body)
            parts.append(f"{role.upper()}: {_body}")

    if tools and include_tools:
        spec = []
        for t in tools:
            f = t.get("function") or {}
            spec.append({"tool": f.get("name"), "description": (f.get("description") or "")[:300],
                         "parameters": f.get("parameters") or {}})
        forced = ""
        if tool_choice == "required":
            forced = "\nYou MUST call at least one tool in this turn."
        elif isinstance(tool_choice, dict):
            fn = ((tool_choice.get("function") or {}).get("name")
                  if tool_choice.get("type") == "function" else None)
            if fn:
                forced = f"\nYou MUST call the `{fn}` tool in this turn."
        # ★ 2026-11-27 对齐 gpt4free AgentTools 的协议：OpenAI 形状的 tool_calls 数组，
        #   并且**没有 final 这个交卷按钮** —— 不需要工具就直接回纯文本。
        #   实测原来的 {"final": ...} 被模型当成合法出口，写完一半就交卷，块判形状错误来回重试。
        parts.append(
            "TOOLS: " + json.dumps(spec, ensure_ascii=False) +
            "\n\nYou are an autonomous agent with access to these tools.\n"
            "When a tool is needed, reply with ONLY a JSON object, no markdown, no prose:\n"
            '  {"tool_calls": [{"name": "<tool>", "arguments": {<parameters>}}]}\n'
            "Multiple calls may go in the array; `arguments` must match the schema.\n"
            "If no tool is needed, reply with plain text and nothing else.\n"
            "Only the tools listed above exist. These do NOT exist here and must never be called: "
            "web_search, search_in_results, open_url, campus_ask, create_ticket, list_my_tickets, "
            "read_ticket, show_widget, read_widget_guide, image_tool, mind_map, spawn_subagent, "
            "list_active_subagents, abort_subagent, guide_subagent, ask_user.\n"
            "Never inline multi-line text or shell code inside JSON: put it in a fenced "
            "block above the JSON and use USE_BLOCK_1 (USE_BLOCK_2, …) as the value." + forced
        )
    return "\n\n".join(parts)


def _balanced_objects(text: str) -> list[str]:
    out, depth, start = [], 0, -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    out.append(text[start:i + 1])
    return out


def _repairs(s: str) -> list[str]:
    """轻量修复：单引号、尾逗号、字符串内裸换行。"""
    out = [s]
    v = s.replace("'", '"')
    if v != s:
        out.append(v)
    for base in list(out):
        out.append(re.sub(r",\s*([}\]])", r"\1", base))
    # 字符串内换行：把不在转义状态下的裸 \n 换成 \\n
    fixed, in_str, esc = [], False, False
    for ch in s:
        if esc:
            fixed.append(ch); esc = False; continue
        if ch == "\\":
            fixed.append(ch); esc = True; continue
        if ch == '"':
            in_str = not in_str; fixed.append(ch); continue
        if ch == "\n" and in_str:
            fixed.append("\\n"); continue
        fixed.append(ch)
    nv = "".join(fixed)
    if nv != s:
        out.append(nv)
    return out


def _blocks(text: str) -> list[str]:
    """取正文里的 fenced blocks（占位符内容），按出现顺序。"""
    return [m.group(1) for m in re.finditer(r"```[^\n]*\n(.*?)```", text, re.S)]


def _apply_placeholders(value, blocks: list[str]):
    if isinstance(value, str):
        m = re.fullmatch(r"\s*USE_BLOCK_(\d+)\s*", value)
        if m:
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(blocks):
                return blocks[idx].rstrip("\n")
        return value
    if isinstance(value, dict):
        return {k: _apply_placeholders(v, blocks) for k, v in value.items()}
    if isinstance(value, list):
        return [_apply_placeholders(v, blocks) for v in value]
    return value


def _normalize_call(obj: dict) -> dict | None:
    name = obj.get("tool") or obj.get("name")
    if not name:
        return None
    args = obj.get("arguments")
    if args is None:
        args = obj.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {"raw": args}
    return {"name": str(name), "arguments": args if isinstance(args, (dict, list)) else {}}


def _requirements(tools) -> dict:
    """从 tools 声明里取 {工具名: [必填参数...]}，用于拒绝空参数调用（CU-GW-02）。"""
    req = {}
    for t in tools or []:
        fn = (t or {}).get("function") or (t or {})
        name = str(fn.get("name") or "")
        if not name:
            continue
        params = fn.get("parameters") or {}
        req[name] = [str(k) for k in (params.get("required") or [])]
    return req


def _call_is_valid(call: dict, req: dict) -> bool:
    """名字必须是声明过的，必填参数必须齐（缺参数的调用不许转发给 harness）。"""
    name = call.get("name")
    if name not in req:
        return False
    args = call.get("arguments")
    if not isinstance(args, dict):
        return False
    return all(k in args for k in req[name])


CONV: "OrderedDict[str, dict]" = OrderedDict()  # CU-GW-05/11: 会话键 -> {sid, n, prefix, parent, last_used}
CONV_LOCK = threading.Lock()
SESSION_LOCKS: dict = {}  # CU-GW-11: 会话键 -> 一把锁（同会话串行，跨会话并行）
EVT: dict = {}    # CU-GW-08: 上游事件类型计数（event|item.type）
EVT_SAMPLE: dict = {}  # CU-GW-10: 每种事件的第一条样本（排查 thought 字段）


def _conv_key(messages: list, *, tools_sig: str = "", sid_hint: str = "") -> str:
    """会话键。

    R1  调用方带 `X-Session-Id` ⇒ 直接用它（粒度必须是「块」，不是「run」）。
    R2  否则内容兜底：前 KEY_MSGS 条消息 × 前 400 字 + tools 签名。
        ★ 旧实现只看第一条 × 200 字 —— 三块共用同一份 system 模板就撞成同一个键，
          上下文互串，这就是 bb6 连续四轮翻车的根因。
    """
    if sid_hint:
        return "sid:" + hashlib.sha1(sid_hint.encode("utf-8", "ignore")).hexdigest()[:20]
    head = []
    for m in messages[:KEY_MSGS]:
        head.append(f"{m.get('role')}:{text_of(m.get('content'))[:400]}")
    head.append("tools:" + tools_sig)
    return hashlib.sha1("|".join(head).encode("utf-8", "ignore")).hexdigest()[:16]


def _conv_get(key: str):
    """取会话状态；过期即丢（R3）。"""
    with CONV_LOCK:
        state = CONV.get(key)
        if state is None:
            return None
        if SESSION_TTL > 0 and time.time() - state.get("last_used", 0.0) > SESSION_TTL:
            CONV.pop(key, None)
            SESSION_LOCKS.pop(key, None)
            return None
        CONV.move_to_end(key)
        state["last_used"] = time.time()
        return state


def _conv_put(key: str, value: dict) -> None:
    """写会话状态；超 MAX_SESSIONS 按 LRU 淘汰（R3）。"""
    with CONV_LOCK:
        value["last_used"] = time.time()
        CONV[key] = value
        CONV.move_to_end(key)
        while len(CONV) > MAX_SESSIONS:
            old, _ = CONV.popitem(last=False)
            SESSION_LOCKS.pop(old, None)


def _session_lock(key: str) -> threading.Lock:
    with CONV_LOCK:
        lk = SESSION_LOCKS.get(key)
        if lk is None:
            if len(SESSION_LOCKS) > MAX_SESSIONS * 2:
                for k in [k for k, v in SESSION_LOCKS.items() if not v.locked()][:MAX_SESSIONS]:
                    SESSION_LOCKS.pop(k, None)
            lk = SESSION_LOCKS[key] = threading.Lock()
        return lk


def _prefix_head(messages: list) -> str:
    """只哈希**稳定的头**（system + 第一条 user），用于判断"还是同一个会话"。

    ★ 2026-11-27：原来哈希整段 msgs，而 bb6 每轮 prune 会改写中间的 tool 回显，
      导致 hash 必变 → 每轮都判成 prefix mismatch → 全量重发（实测 15 轮 15 次）。
      头两条在一轮对话里是稳定的，用它判身份，中间被裁不影响。
    """
    blob = json.dumps([(m.get("role"), text_of(m.get("content"))[:400]) for m in messages[:2]],
                      ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8", "ignore")).hexdigest()


def _prefix_hash(messages: list) -> str:
    blob = json.dumps([(m.get("role"), text_of(m.get("content"))[:4000]) for m in messages],
                      ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8", "ignore")).hexdigest()


_XML_CALL = re.compile(r"<tool_call>\s*([A-Za-z_][\w.\-]*)\s*(.*?)</tool_call>", re.S)
_XML_ARG = re.compile(r"<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>(.*?)</arg_value>", re.S)


def _xml_calls(text: str) -> list[dict]:
    """把模型写成**文本**的工具调用认回来（``<tool_call>name<arg_key>k</arg_key>…``）。

    ★ 这属于网关层的职责：上游是纯聊天协议，模型会按训练分布发文本式调用；
      以前这种回复被当成"最终答案"原样回给调用方，harness 只看到"模型不肯调工具"，
      于是判成答案形状错误、重试一次、整块退出。
    """
    out: list[dict] = []
    for m in _XML_CALL.finditer(text or ""):
        name, body = m.group(1), m.group(2)
        args: dict = {}
        for k, v in _XML_ARG.findall(body):
            key, val = k.strip(), v.strip()
            try:
                args[key] = json.loads(val)
            except Exception:
                args[key] = val
        if not args and body.strip().startswith("{"):
            try:
                parsed = json.loads(body.strip())
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                pass
        out.append({"name": name, "arguments": args})
    return out


_FUNC_TAG = re.compile(r"<\s*function\s*=\s*([A-Za-z_][\w.\-]*)\s*>(.*?)</\s*function\s*>", re.S)
_PARAM_TAG = re.compile(r"<\s*parameter\s*=\s*([^>\s]+)\s*>(.*?)</\s*parameter\s*>", re.S)
_ANY_CALL = re.compile(r"<\s*(?:tool_call|function_call|tool)\s*>(.*?)</\s*(?:tool_call|function_call|tool)\s*>", re.S)


def _declared(call: dict, tools) -> bool:
    """只在本次声明过的菜单里放行（g4f 的 filter_tool_calls_by_names 同款）。"""
    if not tools:
        return True
    allowed = {str((t.get("function") or {}).get("name") or "") for t in tools}
    return str(call.get("name")) in allowed


def _function_tag_calls(text: str) -> list[dict]:
    """Qwen3 方言：<tool_call><function=name><parameter=k>v</parameter></function></tool_call>"""
    out = []
    for blob in _ANY_CALL.findall(text or ""):
        for m in _FUNC_TAG.finditer(blob):
            args = {}
            for k, v in _PARAM_TAG.findall(m.group(2)):
                key, val = k.strip(), v.strip()
                try:
                    args[key] = json.loads(val)
                except Exception:
                    args[key] = val
            out.append({"name": m.group(1), "arguments": args})
    return out


def _react_calls(text: str) -> list[dict]:
    """ReAct 方言：Action: name / Action Input: {json}"""
    out = []
    for m in re.finditer(r"Action\s*:\s*([A-Za-z_][\w.\-]*)\s*\n\s*Action\s*Input\s*:\s*(\{.*?\})",
                         text or "", re.S):
        try:
            args = json.loads(m.group(2))
        except Exception:
            args = {"raw": m.group(2)}
        out.append({"name": m.group(1), "arguments": args if isinstance(args, dict) else {}})
    return out


def parse_tools(text: str, tools=None) -> list[dict]:
    """从模型输出解析工具调用；支持三种形态与多调用。"""
    blocks = _blocks(text)
    s = re.sub(r"```[^\n]*\n.*?```", " ", text, flags=re.S).strip()
    cands = _balanced_objects(s)
    for cand in reversed(cands):
        for variant in _repairs(cand):
            try:
                obj = json.loads(variant)
            except Exception:
                continue
            calls = []
            if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
                for item in obj["tool_calls"]:
                    if isinstance(item, dict):
                        c = _normalize_call(item)
                        if c:
                            calls.append(c)
            elif isinstance(obj, dict):
                c = _normalize_call(obj)
                if c:
                    calls.append(c)
            if calls:
                for c in calls:
                    c["arguments"] = _apply_placeholders(c["arguments"], blocks)
                if tools is not None:
                    # ★ 实测反证（2026-11-14）：把空参数调用「丢掉」会毁掉一整轮 ——
                    #   模型第 1 步常先发 {"tool":"shell.run","arguments":{}} 探路，
                    #   harness 原本回一句具名错误，它就会改对；丢掉后它收到"你没有调用工具"，
                    #   nudge 也救不回来（sqlite 实测：1 请求 / 0 工具 / runtime failed）。
                    #   所以这里只**计数**，不拦截。
                    req = _requirements(tools)
                    bad = sum(0 if _call_is_valid(c, req) else 1 for c in calls)
                    if bad:
                        STATS["invalid_calls"] = STATS.get("invalid_calls", 0) + bad
                if calls:
                    return calls
    # ★ 2026-11-27 对齐 gpt4free parse_tool_calls_from_text：按方言依次尝试，再按名单过滤。
    for parser in (_xml_calls, _function_tag_calls, _react_calls):
        got = parser(text)
        if got:
            return [c for c in got if _declared(c, tools)]
    return []


def _looks_like_call(text: str) -> bool:
    low = text.lower()
    return ('"tool"' in low or '"tool_calls"' in low or '"arguments"' in low) and "{" in text


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code: int, obj: dict) -> None:
        self._status = code          # CU-GW-14: 供 do_POST 的 finally 记状态码
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Trace-Id", getattr(self, "trace", "-"))
        # 本地开发用：file:// 原型和 Flutter Web 都要跨端口取数
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "authorization, content-type, x-session-id")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json_error(self, code: int, err_code: str, retryable: bool, message: str,
                    hint: str = "", retry_after: str | None = None) -> None:
        """R6 错误归约：code 闭集 + retryable + hint。

        调用方按 `code` 分支，不解析中文、不猜能不能重试 —— 旧实现把上游 body
        原样塞进 message，于是「要不要重试」只能靠调用方瞎猜。
        """
        body = {"error": {
            "code": err_code,
            "message": message[:300],
            "type": "gateway" if code in (400, 429) else "upstream",
            "retryable": bool(retryable),
            "detail": message[:200],
        }}
        if hint:
            body["error"]["hint"] = hint
        self._status = code
        b = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Trace-Id", getattr(self, "trace", "-"))
        # 错误体也必须带 CORS 头，否则 file:// 原型只能看到 "Failed to fetch"，
        # 拿不到真实的 4xx/5xx 状态码，前端无法区分「断网」和「上游 502」。
        self.send_header("Access-Control-Allow-Origin", "*")
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(b)

    def _authed(self, *, admin: bool = False) -> bool:
        """CU-GW-16：Bearer 命中主 key 或任一未停用子 key 才放行。

        - 主 key（env CUHK_GATEWAY_KEY）不落库，key_id 记为 0，兼作管理用超级 key；
        - 子 key 按 sha256 查表，命中且 disabled=0 才通过，顺带更新 last_used_at；
        - 停用/未知 key 一律 401，且此时不会建立用量上下文（不进统计）；
        - admin=True 只接受主 key —— 子 key 不能创建/停用其它 key；
        - 任何分支都不把收到的 token 写进日志或响应。
        """
        got = (self.headers.get("Authorization") or "").strip()
        if got.lower().startswith("bearer "):
            got = got[7:].strip()
        if got and hmac.compare_digest(got, LOCAL_KEY):
            self._key_id = MASTER_KEY_ID
            return True
        row = USAGE.resolve_key(got) if (got and USAGE is not None) else None
        if row is not None and not int(row["disabled"]):
            if admin:
                return self._json_error(403, "forbidden", False,
                                        "admin key required",
                                        "用主 key（CUHK_GATEWAY_KEY）执行此操作")
            self._key_id = int(row["id"])
            USAGE.touch_key(self._key_id)
            return True
        msg = "api key disabled" if row is not None else "invalid api key"
        self._json(401, {"error": {"message": msg, "type": "auth"}})
        return False

    # ---- CU-GW-16: /api/keys 与按 key 的用量 ----
    def _keys_list(self) -> None:
        """GET /api/keys —— 列表，绝不返回明文 / sha256，只给 prefix/时间/状态/用量摘要。"""
        qs = parse_qs(urlparse(self.path).query)
        rk = (qs.get("range") or ["7d"])[0]
        if rk not in USAGE_RANGES:
            return self._json_error(400, "bad_request", False,
                                    "range must be one of 1d|7d|30d")
        if USAGE is None:
            return self._json_error(503, "usage_store_unavailable", True,
                                    "api key store is not initialised")
        try:
            rows = USAGE.list_keys()
            used = {int(x["key_id"]): x for x in USAGE.key_usage(rk)}
        except Exception as exc:  # noqa: BLE001
            return self._json_error(500, "usage_query_failed", True, str(exc))
        keys = []
        for r in rows:
            u = used.get(int(r["id"])) or {}
            keys.append({
                "id": int(r["id"]),
                "name": r["name"],
                "prefix": r["prefix"],
                "created_at": _iso(r["created_at"]),
                "last_used_at": _iso(r["last_used_at"]),
                "disabled": bool(r["disabled"]),
                "usage": {
                    "range": rk,
                    "requests": int(u.get("requests", 0)),
                    "tokens": int(u.get("tokens", 0)),
                    "estimated_cost_cny": float(u.get("estimated_cost_cny", 0.0)),
                },
            })
        self._json(200, {
            "ok": True, "count": len(keys), "range": rk, "keys": keys,
            "note": ("只返回 prefix/时间/状态/用量摘要；明文仅在创建响应里出现一次，"
                     "库里只存 sha256。"),
        })

    def _keys_create(self) -> None:
        """POST /api/keys {name} —— 仅主 key；返回明文一次，之后只能看到 prefix。"""
        if not self._authed(admin=True):
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request", False, "body is not valid JSON")
        name = str(body.get("name") or "").strip()
        if not name:
            return self._json_error(400, "bad_request", False, "name is required")
        if len(name) > KEY_NAME_MAX:
            return self._json_error(400, "bad_request", False,
                                    f"name must be <= {KEY_NAME_MAX} chars")
        if USAGE is None:
            return self._json_error(503, "usage_store_unavailable", True,
                                    "api key store is not initialised")
        row, token = USAGE.create_key(name)
        # 只记 id/prefix，明文绝不入日志。
        log(f"api key created id={row['id']} prefix={row['prefix']}")
        self._json(201, {
            "ok": True,
            "key": {
                "id": row["id"], "name": row["name"], "prefix": row["prefix"],
                "created_at": _iso(row["created_at"]),
                "last_used_at": None, "disabled": False,
            },
            "token": token,
            "note": "明文只在本响应出现一次，请立即保存；之后只能看到 prefix。",
        })

    def _keys_disable(self, key_id: int) -> None:
        """DELETE /api/keys/{id} —— 软删（disabled=1），不物理删除。"""
        if not self._authed(admin=True):
            return
        if USAGE is None:
            return self._json_error(503, "usage_store_unavailable", True,
                                    "api key store is not initialised")
        row = USAGE.get_key(key_id) if key_id > 0 else None
        if row is None:
            return self._json(404, {"error": {"message": "api key not found"}})
        USAGE.disable_key(key_id)
        log(f"api key disabled id={key_id} prefix={row['prefix']}")
        self._json(200, {"ok": True, "id": key_id, "name": row["name"],
                         "prefix": row["prefix"], "disabled": True,
                         "note": "已停用（软删）；历史用量保留，该 key 之后的请求返回 401。"})

    def _usage_keys(self) -> None:
        """GET /api/usage/keys?range= —— 每个 key 的 requests / tokens / 估算费用。"""
        qs = parse_qs(urlparse(self.path).query)
        rk = (qs.get("range") or ["7d"])[0]
        if rk not in USAGE_RANGES:
            return self._json_error(400, "bad_request", False,
                                    "range must be one of 1d|7d|30d")
        if USAGE is None:
            return self._json_error(503, "usage_store_unavailable", True,
                                    "usage sqlite is not initialised")
        try:
            rows = USAGE.key_usage(rk)
        except Exception as exc:  # noqa: BLE001
            return self._json_error(500, "usage_query_failed", True, str(exc))
        self._json(200, {
            "ok": True, "range": rk, "keys": rows,
            "token_source": "estimated",
            "cost_source": "estimated",
            "note": ("tokens 为启发式估算；估算费用 = 各模型 tokens × PRICE_IN_CNY，"
                     "不是学校账单口径。key_id=0 是主 key（超级）。"),
        })

    def _estimate(self) -> None:
        """POST /api/estimate —— 纯后端的 token 估算（前端已不提供这个页面）。

        用途只有一个：**估算某个用户花了多少 token**。它不写库、不计费，
        真正的账单口径是 `GET /api/quota`（学校平台的 `/billing/user/amount`）。
        """
        if not self._authed():
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request", False, "body is not valid JSON")
        text = body.get("text")
        if not isinstance(text, str):
            return self._json_error(400, "bad_request", False, "text must be a string")
        model = str(body.get("model") or DEFAULT_MODEL)
        est = estimate_tokens(text)
        price = PRICE_IN_CNY.get(model)
        self._json(200, {
            "ok": True,
            "model": model,
            "chars": len(text),
            **est,
            "price_in_cny_per_1m": price,
            "est_cost_cny": None if price is None else round(est["tokens"] / 1_000_000 * price, 6),
            "note": "启发式估算，不是计费依据；真实账单看 GET /api/quota",
        })

    def _billing_amount(self, start, end) -> dict:
        """POST 学校 /billing/user/amount，返回 data 字典（真账单的唯一来源）。"""
        body = {"svc": [], "product": [], "keywords": "",
                "startTime": start.isoformat(), "endTime": end.isoformat()}
        r = UP.s.post(f"{AI}/billing/user/amount", json=body,
                      headers=BILLING_HDR, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"billing amount HTTP {r.status_code}")
        return (r.json() or {}).get("data") or {}

    def _usage(self) -> None:
        """GET /api/usage?range=1d|7d|30d —— 网关自己落库的用量聚合。

        ★ 与 /api/quota 不是同一口径：这里按天/模型统计网关实际处理的请求，
          tokens 是启发式估算；/api/quota 才是学校平台的真账单。
        """
        qs = parse_qs(urlparse(self.path).query)
        rk = (qs.get("range") or ["7d"])[0]
        if rk not in USAGE_RANGES:
            return self._json_error(400, "bad_request", False,
                                    "range must be one of 1d|7d|30d")
        kid_raw = (qs.get("key_id") or [""])[0].strip()
        kid = None
        if kid_raw:
            try:
                kid = int(kid_raw)
            except ValueError:
                return self._json_error(400, "bad_request", False,
                                        "key_id must be an integer")
        if USAGE is None:
            return self._json_error(503, "usage_store_unavailable", True,
                                    "usage sqlite is not initialised",
                                    "检查 CUHK_GATEWAY_USAGE_DB 指向的目录是否可写")
        try:
            data = USAGE.summary(rk, kid)
        except Exception as exc:  # noqa: BLE001
            return self._json_error(500, "usage_query_failed", True, str(exc))
        self._json(200, {
            "ok": True,
            "range": rk,
            "key_id": kid,
            "window": {"start": data["start"], "end": data["end"]},
            "totals": data["totals"],
            "by_day": data["by_day"],
            "by_model": data["by_model"],
            "by_key": data["by_key"],
            "recent": data["recent"],
            "first_day": data["first_day"],
            "token_source": "estimated",
            "note": ("requests/status/latency 是网关真实计数；tokens 为启发式估算"
                     "（CJK*0.62 + 拉丁词*1.3 + 其它*0.5），不是学校账单口径。"
                     "key_id 省略时统计全部 key。"),
            "storage": {"kind": "sqlite", "db": str(USAGE.path)},
        })

    def _quota(self) -> None:
        """GET /api/quota?range=cycle|1d|7d|30d —— 代理学校平台的用量接口。

        学校那边两个接口都要 POST + `x-service: uniauth-gf`（少这个头直接 404），
        且返回的是「花了多少」而不是「还剩多少」：Students Pool 按周期免单，
        没有逐用户余额，所以这里只报消费与 token，不编一个 remaining 出来。
        """
        qs = parse_qs(urlparse(self.path).query)
        rk = (qs.get("range") or ["cycle"])[0]
        start, end = _quota_window(rk)
        base = {"svc": [], "product": [], "keywords": "",
                "startTime": start.isoformat(), "endTime": end.isoformat()}
        try:
            amt = self._billing_amount(start, end)
        except Exception as exc:  # noqa: BLE001
            return self._json_error(502, "upstream_error", True,
                                    f"billing amount failed: {exc}",
                                    "学校平台用量接口不可达；稍后重试")

        per: dict = {}
        truncated = False
        try:
            # 明细接口分页，单页 200 条。只取一页会把模型聚合算少（实测 976 次请求被截成 199），
            # 所以翻到不满一页为止；上限 10 页防止失控。
            for page in range(1, 11):
                body = dict(base, pagination={"page": page, "pageSize": 200}, order="desc")
                r2 = UP.s.post(f"{AI}/billing/user/get", json=body,
                               headers=BILLING_HDR, timeout=40)
                batch = ((r2.json() or {}).get("data") or {}).get("records") or []
                for rec in batch:
                    p = rec.get("product") or "unknown"
                    e = per.setdefault(p, {"calls": 0, "tokens": 0,
                                           "cost": 0.0, "original": 0.0})
                    e["calls"] += 1
                    e["cost"] += float(rec.get("cost") or 0)
                    e["original"] += float(rec.get("original_cost") or 0)
                    for ent in ((rec.get("remark") or {}).get("entries") or []):
                        e["tokens"] += (int(ent.get("input_tokens") or 0)
                                        + int(ent.get("output_tokens") or 0)
                                        + int(ent.get("cache_read_input_tokens") or 0))
                if len(batch) < 200:
                    break
                if page == 10:
                    truncated = True
        except Exception:  # noqa: BLE001
            truncated = True

        # CU-GW-15：预算余量 = 本地月上限 − 学校真账单（本月）。
        # 学校没有余额字段，所以 remaining/pct 一律标 source=local_budget，
        # 不允许被调用方读成「学校官方余额」。
        now = datetime.now(CST)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        limit = float(MONTHLY_BUDGET_CNY)
        budget = {
            "period": "month",
            "period_start": month_start.isoformat(),
            "period_end": now.isoformat(),
            "limit_cny": round(limit, 2),
            "currency": "CNY",
            "source": "local_budget",
            "official": False,
            "official_balance": False,
            "basis": "amount",
            "note": ("剩余/百分比 = 本地月上限 − 学校真账单实付；"
                     "学校接口不提供官方余额，这不是官方余额。"),
        }
        try:
            mamt = self._billing_amount(month_start, now)
            used = float(mamt.get("amount") or 0)
            budget.update({
                "available": True,
                "used_cny": round(used, 6),
                "used_original_cny": round(float(mamt.get("originalAmount") or 0), 6),
                "remaining_cny": round(limit - used, 6),
                "used_pct": round(used / limit * 100, 2) if limit > 0 else None,
                "over_budget": used > limit,
                "used_source": "school /billing/user/amount",
            })
        except Exception as exc:  # noqa: BLE001
            budget.update({
                "available": False,
                "used_cny": None,
                "remaining_cny": None,
                "used_pct": None,
                "error": str(exc)[:200],
            })

        self._json(200, {
            "ok": True,
            "pool": "Students Pool",
            "window": {"range": rk, "start": start.isoformat(), "end": end.isoformat()},
            "amount": amt.get("amount"),
            "originalAmount": amt.get("originalAmount"),
            "quotaAmount": amt.get("quotaAmount"),
            "currency": "CNY",
            "tokens": {"total": amt.get("tokenTotal"),
                       "input": amt.get("inputTokens"),
                       "output": amt.get("outputTokens")},
            "models": per,
            "records_truncated": truncated,
            "billing": {
                "source": "school",
                "official": True,
                "label": "学校平台真账单",
                "window": {"range": rk, "start": start.isoformat(),
                           "end": end.isoformat()},
                "amount_cny": amt.get("amount"),
                "original_amount_cny": amt.get("originalAmount"),
                "quota_amount_cny": amt.get("quotaAmount"),
                "tokens_total": amt.get("tokenTotal"),
            },
            "budget": budget,
            "note": "http://127.0.0.1:8800/api/quota?range=cycle",
        })

    def do_GET(self):
        if self.path.startswith("/api/usage/keys"):
            return self._usage_keys()
        if self.path.startswith("/api/usage"):
            return self._usage()
        if self.path.startswith("/api/keys"):
            return self._keys_list()
        if self.path.startswith("/api/quota"):
            return self._quota()
        if self.path.startswith("/health"):
            with CONV_LOCK:
                active = len(CONV)
            stats = dict(STATS)
            stats["sessions_active"] = active
            stats["max_concurrency"] = MAX_CONCURRENCY
            stats["max_sessions"] = MAX_SESSIONS
            stats["session_ttl_s"] = SESSION_TTL
            return self._json(200, {"ok": True, "models": list(MODELS), "stats": stats,
                                    "events": EVT, "event_sample": EVT_SAMPLE,
                                    "upstream": {
                                        "last_login_at": _iso(UP_LOGIN.get("at")),
                                        "login_count": int(UP_LOGIN.get("count", 0)),
                                    },
                                    "usage_store": {
                                        "ok": USAGE is not None,
                                        "db": str(USAGE_DB_PATH),
                                        "monthly_budget_cny": MONTHLY_BUDGET_CNY,
                                    }})
        if self.path.startswith("/metrics"):
            with CONV_LOCK:
                active = len(CONV)
            lines = [f"gateway_requests_total {STATS.get('requests', 0)}",
                     f"gateway_tool_calls_total {STATS.get('tool_calls', 0)}",
                     f"gateway_parse_failed_total {STATS.get('parse_failed', 0)}",
                     f"gateway_busy_total {STATS.get('busy', 0)}",
                     f"gateway_nudges_total {STATS.get('nudges', 0)}",
                     f"gateway_resets_total {STATS.get('resets', 0)}",
                     f"gateway_sessions_active {active}",
                     f"gateway_concurrency_limit {MAX_CONCURRENCY}"]
            b = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if self.path.startswith("/v1/models"):
            if not self._authed():
                return
            return self._json(200, {"object": "list", "data": [
                {"id": k, "object": "model", "owned_by": "cuhk"} for k in list(MODELS) + list(MODEL_ALIASES) + list(UNSUPPORTED_API)]})
        self._json(404, {"error": {"message": "not found"}})

    def do_DELETE(self):
        """DELETE /api/keys/{id} —— 停用（软删）。"""
        self.trace = "tr-" + uuid.uuid4().hex[:12]
        self._status = None
        m = re.fullmatch(r"/api/keys/(\d+)", urlparse(self.path).path)
        if not m:
            return self._json(404, {"error": {"message": "not found"}})
        return self._keys_disable(int(m.group(1)))

    # CU-GW-11: 并发闸门的出口集中在一处 —— 任何返回路径（含抛异常）都经过 finally。
    def do_POST(self):
        self.trace = "tr-" + uuid.uuid4().hex[:12]
        self._sem_held = False
        self._sess_lock = None
        self._status = None
        self._usage_ctx = None
        try:
            self._do_POST_inner()
        except Exception:
            # 未归约的异常：至少让用量表记成 500，而不是默认 200。
            if getattr(self, "_status", None) is None:
                self._status = 500
            raise
        finally:
            self._release_gate()
            # CU-GW-14: 成功/429/上游错误都记一行；DB 写失败只写日志，不影响回包。
            self._record_usage()

    def _record_usage(self) -> None:
        ctx = getattr(self, "_usage_ctx", None)
        if not ctx or USAGE is None:
            return
        try:
            now = time.time()
            USAGE.record(
                ts=now,
                day=datetime.now(CST).strftime("%Y-%m-%d"),
                model=ctx.get("model") or "-",
                session=ctx.get("session") or "-",
                input_tokens=int(ctx.get("in_tokens") or 0),
                output_tokens=int(ctx.get("out_tokens") or 0),
                status=int(getattr(self, "_status", 0) or 200),
                latency_ms=max(0, int((now - ctx.get("t0", now)) * 1000)),
                key_id=int(ctx.get("key_id", MASTER_KEY_ID)),
            )
        except Exception as exc:  # noqa: BLE001
            log(f"usage record failed: {exc}")

    def _release_gate(self) -> None:
        lk, self._sess_lock = self._sess_lock, None
        if lk is not None:
            try:
                lk.release()
            except RuntimeError:
                pass
        if getattr(self, "_sem_held", False):
            self._sem_held = False
            _SEM.release()

    def _do_POST_inner(self):
        if self.path.startswith("/api/keys"):
            return self._keys_create()
        if self.path.startswith("/api/estimate"):
            return self._estimate()
        if not self.path.startswith("/v1/chat/completions"):
            return self._json(404, {"error": {"message": "not found"}})
        if not self._authed():
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json_error(400, "bad_request", False, "body is not valid JSON")

        name = req.get("model") or DEFAULT_MODEL
        # ★ 真名优先：先用 MODELS 里的真 slug，别被别名表改写（否则 deepseek-flash 会被
        #   映射成免费的 glm，等于假可用）。
        if name not in MODELS and name not in UNSUPPORTED_API:
            name = MODEL_ALIASES.get(name, name)      # CU-GW-04
        if name in UNSUPPORTED_API:
            return self._json_error(400, "bad_request", False,
                                    f"{name} 走的是 {UNSUPPORTED_API[name]} 协议，本网关只实现 chat.completion",
                                    "换 chat.completion 的模型，或等协议适配层")
        approach = MODELS.get(name)
        if not approach:
            return self._json_error(400, "bad_request", False, f"unknown model {name}")

        tools = req.get("tools") or None
        msgs = req.get("messages") or []
        tools_sig = hashlib.sha1(json.dumps(tools or [], ensure_ascii=False, sort_keys=True)
                                 .encode("utf-8", "ignore")).hexdigest()[:12] if tools else ""
        # CU-GW-05/11：R1 显式会话标识优先；否则 R2 内容兜底（前 KEY_MSGS 条 × 400 字 + tools 签名）
        sid_hint = ""
        if SESSION_HEADER:
            sid_hint = (self.headers.get("X-Session-Id") or "").strip()
        key = _conv_key(msgs, tools_sig=tools_sig, sid_hint=sid_hint)
        # CU-GW-14: 从模型/会话解析完就开始记用量（含后续 429/上游失败）。
        self._usage_ctx = {"model": name, "session": sid_hint or key,
                           "t0": time.time(), "in_tokens": 0, "out_tokens": 0,
                           "key_id": getattr(self, "_key_id", MASTER_KEY_ID)}
        state = _conv_get(key)
        sid, parent = None, -1
        delta_on = os.environ.get("CUHK_GATEWAY_DELTA", "1") != "0"  # CU-GW-07: 默认增量（=0 回退全量）
        prompt_full = build_prompt(msgs, tools, req.get("tool_choice"))
        use_delta = False
        prompt = prompt_full
        tools_new = bool(tools_sig) and bool(state) and not state.get("tools_sig")
        if tools_new:
            STATS["resets"] = STATS.get("resets", 0) + 1
            log("tools introduced mid-session, full resend to re-anchor tool protocol")
        if (delta_on and state and not tools_new and len(msgs) > state["n"]
                and state.get("head") == _prefix_head(msgs)):
            # ★ 增量轮也必须带工具协议 + 任务锚（CU-GW-06）。
            #   实测：只发增量时，目标被留在会话深处，模型 4–9 次工具调用就收工；
            #   锚用"事实复述"措辞，命令式提醒会被当成提示注入（实测 0/6）。
            prompt_delta = build_prompt(msgs[state["n"]:], tools, req.get("tool_choice"),
                                       include_tools=False)
            # ★ 2026-11-27：增量轮**必须重发完整的 system**。
            #   原来增量只发 msgs[n:]，system 靠上游会话自己留着；一旦上游上下文错位/换代，
            #   system 就没了（只剩 300 字锚），模型退化回聊天助手：直接 final、用平台原生工具。
            #   代价是每轮多一两千字符，换的是"不依赖上游记忆"。
            _sys = (text_of(msgs[0].get("content"))
                    if os.environ.get("CUHK_GATEWAY_RESEND_SYSTEM", "0") != "0"
                    and msgs and msgs[0].get("role") == "system" else "")
            if _sys:
                prompt_delta = "SYSTEM（每轮重发，防上游上下文错位丢规则）：\n" + _sys + "\n\n" + prompt_delta
            goal = (state.get("goal") or "").strip() if os.environ.get("CUHK_GATEWAY_ANCHOR", "1") == "1" else ""
            if goal:
                prompt_delta = ("当前任务（本会话第一条消息，原文）：\n%s\n\n"
                                "以上是任务，已在同一条会话里推进了 %d 轮。继续。\n\n%s"
                                % (goal, len(msgs), prompt_delta))
            use_delta = True
            prompt = prompt_delta
            sid, parent = state["sid"], state["parent"]
            STATS["delta_turns"] = STATS.get("delta_turns", 0) + 1
            STATS["saved_chars"] = STATS.get("saved_chars", 0) + max(0, len(prompt_full) - len(prompt_delta))
        else:
            if state is not None and delta_on and len(msgs) >= state["n"]:
                STATS["resets"] = STATS.get("resets", 0) + 1
                log(f"prefix mismatch, full resend turns={len(msgs)} prev={state['n']}")
            STATS["full_turns"] = STATS.get("full_turns", 0) + 1
        STATS["sent_chars"] = STATS.get("sent_chars", 0) + len(prompt)
        if self._usage_ctx is not None:
            self._usage_ctx["in_tokens"] = estimate_tokens(prompt)["tokens"]
        stream = bool(req.get("stream"))

        # CU-GW-11: R4 场级串行 + 全局并发闸门。抢不到**立即** 429（不排队）。
        if not _SEM.acquire(blocking=False):
            STATS["busy"] = STATS.get("busy", 0) + 1
            return self._json_error(429, "gateway_busy", True,
                                    "global concurrency limit reached",
                                    f"max_concurrency={MAX_CONCURRENCY}", retry_after="2")
        self._sem_held = True
        if MIN_INTERVAL > 0:  # 排障用：保住「同一时刻只发一个」的旧行为
            with _lock:
                wait = MIN_INTERVAL - (time.time() - _last[0])
                if wait > 0:
                    time.sleep(wait)
                _last[0] = time.time()
        self._sess_lock = _session_lock(key)
        self._sess_lock.acquire()
        STATS["requests"] += 1

        t0 = time.time()
        for attempt in (1, 2):
            r = UP.chat(approach, prompt, session_id=sid, parent_idx=parent)
            if r.status_code == 200:
                break
            if r.status_code in (401, 403) and attempt == 1:
                log("session expired, relogin + full resend")
                UP.login()
                sid, parent = None, -1
                if use_delta:
                    STATS["resets"] = STATS.get("resets", 0) + 1
                    log("delta session lost, falling back to full prompt")
                use_delta = False
                prompt = prompt_full
                if self._usage_ctx is not None:
                    self._usage_ctx["in_tokens"] = estimate_tokens(prompt)["tokens"]
                continue
            try:
                err = r.json()
            except Exception:
                err = {"raw": r.text[:200]}
            log(f"upstream {r.status_code} model={name} trace={self.trace} session={key[:10]}")
            detail = str(err)[:300]
            if r.status_code in (400, 422):
                return self._json_error(502, "upstream_request_invalid", False, detail,
                                        "上游拒绝了这个请求体（常见：生成中插话超长 / 工具协议不合法）")
            if r.status_code in (401, 403):
                return self._json_error(502, "upstream_auth", False, detail, "重登后上游仍然拒绝")
            if r.status_code == 429:
                return self._json_error(429, "gateway_busy", True, detail, "上游限流", retry_after="5")
            return self._json_error(502, "upstream_error", r.status_code >= 500, detail)

        try:
            text, meta = UP.collect(r)
        except UpstreamIdle as e:
            STATS["idle_timeouts"] = STATS.get("idle_timeouts", 0) + 1
            log(f"upstream idle model={name}: {e}")
            return self._json_error(504, "upstream_timeout", True, str(e),
                                    "上游流超过 idle 阈值没有新事件")
        if meta.get("sid"):
            # ★ 2026-11-27：上游可能**换会话**（我们发了 sid，它却回一个新的）。
            #   那时增量只落在新会话里，模型看不到 system / 任务 / 前几轮 —— 现场表现就是
            #   "模型不知道为什么在这、直接 final 或编骨架"。检测到就丢掉本地状态，下一轮全量。
            if use_delta and sid and meta["sid"] != sid:
                STATS["session_rotated"] = STATS.get("session_rotated", 0) + 1
                log(f"upstream rotated session (sent {sid[:8]} got {meta['sid'][:8]}) -> 下一轮全量")
                with CONV_LOCK:
                    CONV.pop(key, None)   # 不存状态 ⇒ 下一轮走全量（重发 system + 全部消息）
            else:
                _conv_put(key, {"sid": meta["sid"], "n": len(msgs),
                                "prefix": _prefix_hash(msgs), "head": _prefix_head(msgs),
                                "parent": meta.get("idx", -1),
                                "chars": len(prompt_full),
                                "tools_sig": tools_sig,
                                "goal": text_of(msgs[0].get("content"))[:4000] if msgs else ""})
        calls = parse_tools(text, tools) if tools else []
        # ★ 2026-11-27 live 证据：模型在长读取之后会滑回平台助手人格，反复发
        #   show_widget / read_widget_guide / campus_ask（实测一块连发 3 次被判死）。
        #   未声明的名字直接丢，并触发下面的纠正（不当成文本交给调用方）。
        foreign_dropped = False
        if tools and calls:
            allowed = {str((t.get("function") or {}).get("name") or "") for t in tools}
            kept = [c for c in calls if str(c.get("name")) in allowed]
            if len(kept) != len(calls):
                STATS["foreign_calls"] = STATS.get("foreign_calls", 0) + (len(calls) - len(kept))
                foreign_dropped = True
            calls = kept

        # v3: 模型直接给答案、不调工具时，补一次"只准输出 JSON 调用"的重问（最多一次）。
        # 先验：gemini-web-api 提到的失败模式 —— 模型把工具调用写成散文；
        # 这里不改判据，只是把同一轮再问一次，成本 +1 次调用。
        _answered = ('"final"' in text) or ('"rows"' in text)
        _prose = (not text.strip()) or (len(text.strip()) > 300 and "```" in text)
        if (tools and not calls and (foreign_dropped or (not _answered and _prose))
                and os.environ.get("CUHK_GATEWAY_NUDGE", "1") != "0"):
            STATS["nudges"] = STATS.get("nudges", 0) + 1
            allowed_names = sorted({str((t.get("function") or {}).get("name") or "") for t in tools})
            # * 不再回灌 prompt：上游对「生成中插话」限 4000 字，原写法 prompt+2000 字答案实测 4571/4717 被拒（request.invalid）。
            _tail = (
                chr(10) + chr(10)
                + 'That answer contained NO usable tool call. Reply now with EXACTLY ONE JSON '
                + 'object: {"tool":"<name>","arguments":{...}}. No prose, no markdown. '
                + 'The ONLY tools that exist here are: ' + ", ".join(allowed_names)
                + '. Anything else (show_widget, read_widget_guide, campus_ask, mind_map) '
                + 'does not exist here and will be rejected.'
            )
            _budget = max(0, 3500 - len(_tail))
            nudge = 'YOUR PREVIOUS ANSWER:' + chr(10) + text.strip()[:_budget] + _tail
            r2 = UP.chat(approach, nudge)
            if r2.status_code == 200:
                try:
                    text2, _m2 = UP.collect(r2)
                except UpstreamIdle:
                    text2 = ""
                    STATS["idle_timeouts"] = STATS.get("idle_timeouts", 0) + 1
                calls2 = parse_tools(text2, tools)
                if calls2:
                    calls, text = calls2, text2
        _answered = ('"final"' in text) or ('"rows"' in text)
        if (tools and not calls and use_delta and not _answered
                and os.environ.get("CUHK_GATEWAY_DELTA_FALLBACK", "1") != "0"):
            STATS["delta_fallback"] = STATS.get("delta_fallback", 0) + 1
            log(f"delta produced no tool call, retry with full prompt model={name}")
            r3 = UP.chat(approach, prompt_full)
            if r3.status_code == 200:
                try:
                    text3, _m3 = UP.collect(r3)
                except UpstreamIdle:
                    text3 = ""
                calls3 = parse_tools(text3, tools)
                if calls3:
                    calls, text = calls3, text3

        leaked = False
        if tools and not calls and _looks_like_call(text):
            leaked = True
            STATS["parse_failed"] += 1
            log(f"parse_failed model={name} len={len(text)}")
        if calls:
            STATS["tool_calls"] += len(calls)

        cid = "chatcmpl-" + uuid.uuid4().hex[:24]
        call_objs = [{"id": "call_" + uuid.uuid4().hex[:12], "type": "function",
                      "function": {"name": c["name"],
                                   "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                     for c in calls]

        # CU-GW-14: 输出 token 用同一套启发式估算（上游不回单次 usage）。
        if self._usage_ctx is not None:
            self._usage_ctx["out_tokens"] = estimate_tokens(text)["tokens"]

        if stream:
            self._status = 200
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Trace-Id", self.trace)
            self.end_headers()

            def chunk(delta: dict, finish=None) -> None:
                payload = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                           "model": name,
                           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                try:
                    self.wfile.write(("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode())
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # R5（部分）：客户端走了就记一笔，不再往死连接上写
                    STATS["client_gone"] = STATS.get("client_gone", 0) + 1
                    log(f"client_gone trace={self.trace} session={key[:10]}")
                    raise

            if call_objs:
                chunk({"role": "assistant", "tool_calls": [
                    {"index": i, **c} for i, c in enumerate(call_objs)]})
                chunk({}, "tool_calls")
            elif leaked:
                chunk({"role": "assistant", "content": ""})
                chunk({}, "stop")
            else:
                chunk({"role": "assistant", "content": text})
                chunk({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            log(f"stream model={name} calls={len(calls)} leaked={leaked} "
                f"{time.time()-t0:.1f}s session={key[:10]} trace={self.trace}")
            return

        if call_objs:
            msg = {"role": "assistant", "content": None, "tool_calls": call_objs}
            finish = "tool_calls"
        elif leaked:
            msg = {"role": "assistant", "content": ""}
            finish = "stop"
        else:
            msg = {"role": "assistant", "content": text}
            finish = "stop"
        if meta.get("reasoning"):
            msg["reasoning_content"] = meta["reasoning"]
        self._json(200, {"id": cid, "object": "chat.completion", "created": int(time.time()),
                         "model": name,
                         "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                         "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
        log(f"once model={name} calls={len(calls)} leaked={leaked} chars={len(text)} "
            f"{time.time()-t0:.1f}s session={key[:10]} trace={self.trace}")


def main() -> None:
    global UP, USAGE
    UP = Upstream()
    try:
        USAGE = UsageStore(USAGE_DB_PATH)
        log(f"usage store {USAGE.path}")
    except Exception as exc:  # noqa: BLE001
        USAGE = None
        log(f"usage store unavailable: {exc}")
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    log(f"listening http://{BIND}:{PORT}/v1  models={list(MODELS)}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
