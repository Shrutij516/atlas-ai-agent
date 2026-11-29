"""Shared harness utilities for the Atlas evals.

Design rules:
  * No application code is modified. Everything the evals need (an isolated
    SQLite DB, Groq retry/backoff, token accounting, a sequential graph
    variant) is injected from here at runtime.
  * This module never imports backend modules at import time, so it can be
    used from the baseline worktree process too (which has its own, different
    backend modules with the same names).
  * Every LLM call is recorded to a ledger so daily-quota use is visible
    across processes and across sessions.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import math
import os
import random
import re
import sys
import threading
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

EVALS = Path(__file__).resolve().parent
REPO = EVALS.parent
BACKEND = REPO / "backend"
RESULTS_DIR = EVALS / "results"
LOGS_DIR = EVALS / "logs"
WORK_DIR = EVALS / ".work"
RETRY_LOG = LOGS_DIR / "retries.jsonl"
LEDGER = RESULTS_DIR / "token_ledger.jsonl"

# Groq free-tier limits for openai/gpt-oss-120b (console.groq.com/docs/rate-limits).
TPM_LIMIT = 8000
RPM_LIMIT = 30
TPD_LIMIT = 200_000
# List prices, USD per 1M tokens (console.groq.com/docs/model/openai/gpt-oss-120b).
PRICE_IN_PER_M = 0.15
PRICE_OUT_PER_M = 0.60

_file_lock = threading.Lock()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, default=str)
    with _file_lock:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


class ResultStore:
    """Append-only JSONL keyed by a string, last record per key wins.

    This is what makes every eval resumable across the daily token quota.
    """

    def __init__(self, name: str):
        self.path = RESULTS_DIR / f"{name}.jsonl"

    def all(self) -> dict[str, dict]:
        return {r["key"]: r for r in read_jsonl(self.path)}

    def done(self) -> set[str]:
        return set(self.all())

    def add(self, key: str, **fields: Any) -> dict:
        rec = {"key": key, "ts": now_iso(), **fields}
        append_jsonl(self.path, rec)
        return rec


def percentile(values: list[float], p: float) -> float | None:
    """Linear interpolation between closest ranks (numpy's default method)."""
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return s[int(k)]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


# --------------------------------------------------------------------------
# environment
# --------------------------------------------------------------------------
def load_backend_env(env_path: Path | None = None) -> str:
    """Load GROQ_API_KEY / GROQ_MODEL / MCP_SERVER_URL from backend/.env.

    Values are placed in os.environ and never printed. Returns the model id.
    """
    from dotenv import dotenv_values

    vals = dotenv_values(env_path or (BACKEND / ".env"))
    for k in ("GROQ_API_KEY", "GROQ_MODEL", "MCP_SERVER_URL", "REQUEST_TIMEOUT_SECONDS"):
        if vals.get(k):
            os.environ.setdefault(k, vals[k])
    if not os.environ.get("GROQ_API_KEY"):
        raise RuntimeError("GROQ_API_KEY missing from env and backend/.env")
    return os.environ.get("GROQ_MODEL", "")


def langsmith_status() -> dict:
    """Enable LangSmith tracing iff the user's env already has a key.

    The key is only ever read from the environment and is never printed,
    logged, or written anywhere.
    """
    key = os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY")
    if not key:
        return {"enabled": False, "reason": "no LANGSMITH_API_KEY / LANGCHAIN_API_KEY in environment"}
    os.environ.setdefault("LANGSMITH_TRACING", "true")
    project = os.environ.setdefault("LANGSMITH_PROJECT", f"atlas-evals-{time.strftime('%Y%m%d-%H%M%S')}")
    return {"enabled": True, "project": project}


# --------------------------------------------------------------------------
# per-run statistics (shared across threads via a ContextVar holding a mutable)
# --------------------------------------------------------------------------
@dataclass
class RunStats:
    llm_calls: list[dict] = field(default_factory=list)
    retries: list[dict] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_call(self, rec: dict) -> None:
        with self.lock:
            self.llm_calls.append(rec)

    def add_retry(self, rec: dict) -> None:
        with self.lock:
            self.retries.append(rec)

    def summary(self) -> dict:
        inp = sum(c.get("input_tokens", 0) for c in self.llm_calls)
        out = sum(c.get("output_tokens", 0) for c in self.llm_calls)
        return {
            "llm_calls": len(self.llm_calls),
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": inp + out,
            "reasoning_tokens": sum(c.get("reasoning_tokens", 0) for c in self.llm_calls),
            "retries": len(self.retries),
            "retry_wait_s": round(sum(r.get("wait_s", 0) for r in self.retries), 3),
            "cost_usd_list_price": round(inp / 1e6 * PRICE_IN_PER_M + out / 1e6 * PRICE_OUT_PER_M, 6),
        }


CURRENT_STATS: contextvars.ContextVar[RunStats | None] = contextvars.ContextVar("atlas_eval_stats", default=None)
CURRENT_LABEL: contextvars.ContextVar[str] = contextvars.ContextVar("atlas_eval_label", default="")


class QuotaExhausted(RuntimeError):
    """A daily (or very long) Groq limit was hit; stop instead of sleeping for hours."""


# --------------------------------------------------------------------------
# retry / backoff for Groq
# --------------------------------------------------------------------------
MAX_ATTEMPTS = 8
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0
MAX_SERVER_WAIT_S = 180.0  # a Retry-After beyond this is treated as quota exhaustion

_LIMIT_RE = re.compile(r"\b(TPM|TPD|RPM|RPD)\b")
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(text: str) -> float | None:
    """Parse '1m26.4s', '667ms', '3.2s', '2h3m' to seconds."""
    parts = _DUR_RE.findall(text or "")
    if not parts:
        return None
    mult = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(float(v) * mult[u] for v, u in parts)


def _server_wait(exc: Any) -> float | None:
    waits = []
    resp = getattr(exc, "response", None)
    if resp is not None:
        ra = resp.headers.get("retry-after")
        if ra:
            try:
                waits.append(float(ra))
            except ValueError:
                pass
    m = re.search(r"try again in ([0-9hms.]+)", str(exc))
    if m:
        d = parse_duration(m.group(1))
        if d is not None:
            waits.append(d)
    return max(waits) if waits else None


def decide_retry(exc: BaseException, attempt: int) -> tuple[float, dict]:
    """Return (seconds_to_wait, log_info) or raise if not retriable.

    Retries: HTTP 429 (per-minute limits), 5xx, connection errors/timeouts.
    Does NOT retry: other 4xx (e.g. 400 tool_use_failed, 413 request too large),
    which are real failures the eval must record rather than mask.
    Daily-limit 429s raise QuotaExhausted.
    """
    import groq

    info: dict = {"attempt": attempt + 1, "exc": type(exc).__name__}
    if isinstance(exc, groq.APIStatusError):
        status = exc.status_code
        info["status"] = status
        if status == 429:
            m = _LIMIT_RE.search(str(exc))
            limit = m.group(1) if m else None
            info["limit"] = limit
            if limit in ("TPD", "RPD"):
                raise QuotaExhausted(f"Groq daily limit hit ({limit}): {str(exc)[:200]}") from exc
            server = _server_wait(exc)
            if server is not None and server > MAX_SERVER_WAIT_S:
                raise QuotaExhausted(f"Groq asked to wait {server:.0f}s (> {MAX_SERVER_WAIT_S:.0f}s): {str(exc)[:200]}") from exc
            backoff = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt))
            wait = max(server or 0.0, backoff if server is None else 0.0)
            wait += random.uniform(0.25, 1.0)
            info["server_retry_after_s"] = server
        elif status >= 500:
            wait = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt)) + random.uniform(0.25, 1.0)
        else:
            raise exc
    elif isinstance(exc, (groq.APIConnectionError, groq.APITimeoutError)):
        wait = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt)) + random.uniform(0.25, 1.0)
    else:
        raise exc
    if attempt + 1 >= MAX_ATTEMPTS:
        raise exc
    info["wait_s"] = round(wait, 3)
    return wait, info


def _log_retry(info: dict, msg: str) -> None:
    rec = {"ts": now_iso(), "label": CURRENT_LABEL.get(), **info, "message": msg[:240]}
    append_jsonl(RETRY_LOG, rec)
    stats = CURRENT_STATS.get()
    if stats is not None:
        stats.add_retry(rec)
    print(f"[retry] {rec['label'] or '-'} attempt={info['attempt']} status={info.get('status')} "
          f"limit={info.get('limit')} wait={info['wait_s']}s", file=sys.stderr, flush=True)


def retry_call(fn: Callable[[], Any]) -> Any:
    attempt = 0
    while True:
        try:
            return fn()
        except BaseException as exc:  # noqa: BLE001 - decide_retry re-raises non-retriable
            wait, info = decide_retry(exc, attempt)
            _log_retry(info, str(exc))
            time.sleep(wait)
            attempt += 1


def _usage_from_message(msg: Any, llm_output: dict | None = None) -> dict:
    um = getattr(msg, "usage_metadata", None) or {}
    inp, out = um.get("input_tokens"), um.get("output_tokens")
    reasoning = ((um.get("output_token_details") or {}).get("reasoning")) or 0
    if inp is None and llm_output:
        tu = llm_output.get("token_usage") or {}
        inp, out = tu.get("prompt_tokens"), tu.get("completion_tokens")
        reasoning = ((tu.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0
    return {"input_tokens": inp or 0, "output_tokens": out or 0, "reasoning_tokens": reasoning or 0}


def _record_call(usage: dict, seconds: float, model: str) -> None:
    rec = {"ts": time.time(), "label": CURRENT_LABEL.get(), "model": model, "seconds": round(seconds, 4), **usage,
           "total_tokens": usage["input_tokens"] + usage["output_tokens"]}
    append_jsonl(LEDGER, rec)
    LAST_CALLS.append((rec["ts"], rec["total_tokens"]))
    stats = CURRENT_STATS.get()
    if stats is not None:
        stats.add_call(rec)


LAST_CALLS: list[tuple[float, int]] = []


def make_retrying_chatgroq():
    """A ChatGroq subclass adding retry/backoff, retry logging and token accounting.

    Swapped into `graph.ChatGroq` / `tools.ChatGroq` by `import_backend`, so the
    production code path (nodes, prompts, tools) is exercised unchanged.
    The Groq SDK's own retries are disabled (max_retries=0) so that every retry
    is ours and is logged.
    """
    from langchain_groq import ChatGroq

    class RetryingChatGroq(ChatGroq):
        def __init__(self, **kw):
            kw.setdefault("max_retries", 0)
            super().__init__(**kw)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            t0 = time.perf_counter()
            attempt_t0 = [t0]

            def once():
                attempt_t0[0] = time.perf_counter()
                return ChatGroq._generate(self, messages, stop=stop, run_manager=run_manager, **kwargs)

            res = retry_call(once)
            usage = _usage_from_message(res.generations[0].message if res.generations else None, res.llm_output)
            _record_call(usage, time.perf_counter() - attempt_t0[0], self.model_name)
            return res

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            # Used when astream_events attaches a streaming handler (the real API path).
            # Retries only before the first chunk is yielded.
            attempt = 0
            while True:
                t0 = time.perf_counter()
                gen = ChatGroq._stream(self, messages, stop=stop, run_manager=run_manager, **kwargs)
                try:
                    first = next(gen)
                except StopIteration:
                    return
                except BaseException as exc:  # noqa: BLE001
                    wait, info = decide_retry(exc, attempt)
                    _log_retry(info, str(exc))
                    time.sleep(wait)
                    attempt += 1
                    continue
                break
            usage = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}

            def absorb(chunk):
                u = _usage_from_message(chunk.message)
                for k in usage:
                    usage[k] += u[k]

            absorb(first)
            yield first
            for chunk in gen:
                absorb(chunk)
                yield chunk
            _record_call(usage, time.perf_counter() - t0, self.model_name)

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            # Async path: used by agent.ainvoke() (e.g. the single-agent baseline).
            attempt = 0
            while True:
                t0 = time.perf_counter()
                try:
                    res = await ChatGroq._agenerate(self, messages, stop=stop, run_manager=run_manager, **kwargs)
                    break
                except BaseException as exc:  # noqa: BLE001 - decide_retry re-raises non-retriable
                    wait, info = decide_retry(exc, attempt)
                    _log_retry(info, str(exc))
                    await asyncio.sleep(wait)
                    attempt += 1
            usage = _usage_from_message(res.generations[0].message if res.generations else None, res.llm_output)
            _record_call(usage, time.perf_counter() - t0, self.model_name)
            return res

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            attempt = 0
            while True:
                t0 = time.perf_counter()
                agen = ChatGroq._astream(self, messages, stop=stop, run_manager=run_manager, **kwargs)
                try:
                    first = await agen.__anext__()
                except StopAsyncIteration:
                    return
                except BaseException as exc:  # noqa: BLE001
                    wait, info = decide_retry(exc, attempt)
                    _log_retry(info, str(exc))
                    await asyncio.sleep(wait)
                    attempt += 1
                    continue
                break
            usage = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}

            def absorb(chunk):
                u = _usage_from_message(chunk.message)
                for k in usage:
                    usage[k] += u[k]

            absorb(first)
            yield first
            async for chunk in agen:
                absorb(chunk)
                yield chunk
            _record_call(usage, time.perf_counter() - t0, self.model_name)

    return RetryingChatGroq


# --------------------------------------------------------------------------
# proactive pacing (outside any timed region) + daily ledger
# --------------------------------------------------------------------------
def tokens_in_window(seconds: float = 60.0) -> int:
    cutoff = time.time() - seconds
    return sum(t for ts, t in LAST_CALLS if ts >= cutoff)


def requests_in_window(seconds: float = 60.0) -> int:
    cutoff = time.time() - seconds
    return sum(1 for ts, _ in LAST_CALLS if ts >= cutoff)


def pace(est_tokens: int, safety: float = 0.85) -> float:
    """Sleep until a call of est_tokens fits in the rolling TPM/RPM window.

    Only used OUTSIDE timed regions (routing eval, baseline pre-run, HITL
    driver); the reactive retry above still handles anything that slips past.
    Returns seconds slept.
    """
    slept = 0.0
    while True:
        over_tok = tokens_in_window() + est_tokens > TPM_LIMIT * safety
        over_req = requests_in_window() >= RPM_LIMIT - 3
        if not (over_tok or over_req):
            return slept
        time.sleep(2.0)
        slept += 2.0


def quiet_for(seconds: float = 60.0) -> float:
    """Block until no LLM call finished in the last `seconds` (fresh TPM bucket)."""
    slept = 0.0
    while LAST_CALLS and time.time() - LAST_CALLS[-1][0] < seconds:
        time.sleep(1.0)
        slept += 1.0
    return slept


def tokens_used_last_24h() -> int:
    cutoff = time.time() - 86400
    total = 0
    for r in read_jsonl(LEDGER):
        if r.get("ts", 0) >= cutoff:
            total += r.get("total_tokens", 0)
    return total


def check_daily_budget(est_tokens: int, budget: int) -> None:
    used = tokens_used_last_24h()
    if used + est_tokens > budget:
        raise QuotaExhausted(f"self-imposed daily budget reached: used {used} in last 24h + est {est_tokens} > {budget}")


# --------------------------------------------------------------------------
# tool tracking via LangChain callbacks
# --------------------------------------------------------------------------
def make_tool_tracker():
    from langchain_core.callbacks import BaseCallbackHandler

    class ToolTracker(BaseCallbackHandler):
        """Counts tool calls and classifies outcomes.

        error      = raised a real exception, OR returned a string starting with
                     'Error:' (the app's tools report failures as strings), OR status=='error'
        interrupt  = GraphInterrupt: the intentional human-approval pause, NOT an error
        """

        raise_error = False

        def __init__(self):
            self.calls: list[dict] = []
            self._open: dict = {}
            self._lock = threading.Lock()

        def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
            name = kwargs.get("name") or (serialized or {}).get("name")
            with self._lock:
                self._open[run_id] = {"name": name, "input": str(input_str)[:400], "t0": time.perf_counter()}

        def _close(self, run_id, outcome, output_text="", error_type=None):
            with self._lock:
                rec = self._open.pop(run_id, {"name": None, "input": "", "t0": time.perf_counter()})
                rec.update(outcome=outcome, seconds=round(time.perf_counter() - rec.pop("t0"), 4),
                           output=output_text, error_type=error_type)
                self.calls.append(rec)

        def on_tool_end(self, output, *, run_id, **kwargs):
            text = getattr(output, "content", output)
            text = text if isinstance(text, str) else json.dumps(text, default=str)
            status = getattr(output, "status", None)
            is_err = status == "error" or text.lstrip().startswith("Error")
            self._close(run_id, "error" if is_err else "ok", text)

        def on_tool_error(self, error, *, run_id, **kwargs):
            et = type(error).__name__
            outcome = "interrupt" if et in ("GraphInterrupt", "NodeInterrupt") else "error"
            self._close(run_id, outcome, str(error)[:300], et)

        def summary(self) -> dict:
            return {
                "tool_calls": len(self.calls),
                "tool_errors": sum(1 for c in self.calls if c["outcome"] == "error"),
                "tool_interrupts": sum(1 for c in self.calls if c["outcome"] == "interrupt"),
                "tools": [{k: c[k] for k in ("name", "outcome", "seconds")} for c in self.calls],
            }

    return ToolTracker()


# --------------------------------------------------------------------------
# backend import with isolation + patches
# --------------------------------------------------------------------------
def install_isolated_db(work_name: str) -> Path:
    """Run the REAL backend/db.py against a throwaway DB file.

    db.py computes DB_PATH from its own __file__; we exec its unmodified source
    with __file__ pointing into a scratch directory, so production atlas.db is
    never read or written and no app code changes.
    """
    d = WORK_DIR / work_name
    d.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        (d / f"atlas.db{suffix}").unlink(missing_ok=True)
    # db.py prefers ATLAS_DB_PATH over its __file__-relative default; an
    # inherited value would point evals at a real database, so drop it.
    os.environ.pop("ATLAS_DB_PATH", None)
    src = (BACKEND / "db.py").read_text()
    mod = types.ModuleType("db")
    mod.__file__ = str(d / "db.py")
    sys.modules["db"] = mod
    exec(compile(src, str(BACKEND / "db.py"), "exec"), mod.__dict__)
    assert Path(mod.DB_PATH) == d / "atlas.db", mod.DB_PATH
    # db.py no longer creates tables on import (main.py's lifespan does);
    # evals that bypass the FastAPI app still need them.
    mod.init_db()
    return d / "atlas.db"


def import_backend(work_name: str = "default"):
    """Import the real backend graph/tools with isolation + retry patches applied."""
    load_backend_env()
    langsmith_status()
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    db_path = install_isolated_db(work_name)
    import tools  # noqa: PLC0415
    import graph  # noqa: PLC0415

    cls = make_retrying_chatgroq()
    tools.ChatGroq = cls
    graph.ChatGroq = cls
    return graph, tools, db_path


# --------------------------------------------------------------------------
# sequential variant of the real graph (eval-only; production unchanged)
# --------------------------------------------------------------------------
SEQ_LOCK = threading.Lock()


class _SerializedAgent:
    """Wraps a sub-agent so only one runs at a time, forcing sequential execution
    of the otherwise-parallel fan-out while reusing the production node code."""

    def __init__(self, inner):
        self._inner = inner

    def invoke(self, *args, **kwargs):
        # Still used: the itinerary node stays sync.
        with SEQ_LOCK:
            return self._inner.invoke(*args, **kwargs)

    async def ainvoke(self, *args, **kwargs):
        # The weather and news nodes are async. Take the same threading lock
        # in an executor so the event loop is not blocked while waiting, and so
        # sync and async sub-agents exclude each other.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, SEQ_LOCK.acquire)
        try:
            return await self._inner.ainvoke(*args, **kwargs)
        finally:
            SEQ_LOCK.release()


def build_sequential_graph(graph_mod, checkpointer, mcp_tools):
    original = graph_mod._build_sub_agent
    graph_mod._build_sub_agent = lambda tools, prompt: _SerializedAgent(original(tools, prompt))
    try:
        return graph_mod._build_graph(checkpointer, mcp_tools)
    finally:
        graph_mod._build_sub_agent = original


# --------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------
def mcp_healthy(url: str | None = None) -> bool:
    import httpx

    url = url or os.environ.get("MCP_SERVER_URL", "http://localhost:8001")
    try:
        return httpx.get(f"{url}/health", timeout=3).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def last_ai_text(messages: list) -> str:
    from langchain_core.messages import AIMessage

    for m in reversed(messages):
        if isinstance(m, AIMessage):
            c = m.content
            if isinstance(c, str) and c:
                return c
            if isinstance(c, list):
                t = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
                if t:
                    return t
    return ""


# --------------------------------------------------------------------------
# cross-process pacing (reads the ledger) and upstream-API quota guards
# --------------------------------------------------------------------------
NEWS_LEDGER = RESULTS_DIR / "news_ledger.jsonl"
NEWS_TOOL_NAMES = {"news_headlines", "local_news"}
NEWSAPI_DAILY_LIMIT = 100  # NewsAPI developer plan


def tokens_in_window_ledger(seconds: float = 60.0) -> int:
    cutoff = time.time() - seconds
    return sum(r.get("total_tokens", 0) for r in read_jsonl(LEDGER) if r.get("ts", 0) >= cutoff)


def pace_ledger(est_tokens: int, safety: float = 0.85) -> float:
    """Like pace(), but also counts calls made by OTHER processes (e.g. the API server)."""
    slept = 0.0
    while tokens_in_window_ledger() + est_tokens > TPM_LIMIT * safety:
        time.sleep(2.0)
        slept += 2.0
    return slept


def record_news_calls(calls: list[dict]) -> int:
    n = 0
    for c in calls:
        if c.get("name") in NEWS_TOOL_NAMES:
            append_jsonl(NEWS_LEDGER, {"ts": time.time(), "tool": c["name"], "outcome": c.get("outcome")})
            n += 1
    return n


def news_calls_last_24h() -> int:
    cutoff = time.time() - 86400
    return sum(1 for r in read_jsonl(NEWS_LEDGER) if r.get("ts", 0) >= cutoff)


def check_news_budget(est_calls: int, budget: int = 88) -> None:
    """Stay under NewsAPI's 100/day with headroom (other uses of the key are invisible to us)."""
    used = news_calls_last_24h()
    if used + est_calls > budget:
        raise QuotaExhausted(f"NewsAPI daily budget reached: {used} calls in last 24h + est {est_calls} > {budget}")


def assert_no_upstream_quota(calls: list[dict]) -> None:
    """If a tool reported an upstream rate limit, the run measures the quota, not the system: discard it."""
    for c in calls:
        out = (c.get("output") or "").lower()
        if "rate limit" in out and ("news" in out or "weather" in out or "service" in out):
            raise QuotaExhausted(f"upstream API rate limit surfaced in tool {c.get('name')}: {out[:160]}")
