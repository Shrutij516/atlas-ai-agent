"""Parity check: FastMCP server (mcp-server/mcp_app.py, :8002) vs the pre-MCP baselines.

Run from the repo root with the mcp-server venv (it has the mcp client):

    mcp-server/.venv/bin/python evals/check_mcp_parity.py

The script starts and stops the MCP server itself, so it can restart it with a
different MCP_ALLOWED_HOSTS for the host check (step d).

  a. list_tools vs evals/results/mcp_migration/baseline_tool_schemas.json
  b. one live call per tool with the D-014 parameters, JSON shape vs baseline_rest_*.json "data"
  c. error calls
  d. Host header check on POST /mcp (initialize)
  e. GET /health

Shape comparison: same keys and value types, recursively, not values. Two
allowances are printed as notes, not hidden: int/float are both "number" (JSON
does not distinguish 2 from 2.0), and null matches any type (the baselines
themselves mix null and str in the same field, e.g. article "author").

Limitation: each element of a returned list (e.g. every article) is compared
only with the FIRST element of the baseline list, so a field whose first
baseline value is null is effectively unchecked. A live call whose baseline
"articles" list is empty is reported FAIL (nothing to compare), never PASS.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp-server"
PY = MCP_DIR / ".venv" / "bin" / "python"
BASE = ROOT / "evals" / "results" / "mcp_migration"
PORT = 8002
URL = f"http://127.0.0.1:{PORT}/mcp"
DEFAULT_HOSTS = "127.0.0.1:*,localhost:*,[::1]:*"

# D-014 request parameters, mapped to the matching REST golden. news_headlines
# uses the sports golden (captured with topic=sports, I-022): the technology
# golden has no articles to compare (I-050).
LIVE_CALLS = [
    ("current_weather", {"city": "London"}, "baseline_rest_weather_current.json"),
    ("weather_forecast", {"city": "London", "days": "3"}, "baseline_rest_weather_forecast.json"),
    ("news_headlines", {"topic": "sports"}, "baseline_rest_news_headlines_sports.json"),
    ("local_news", {"city": "Berlin"}, "baseline_rest_news_local.json"),
]
ERROR_CALLS = [
    ("current_weather", {"city": "Qwzxqv Nonexistentville"}),
    ("weather_forecast", {"city": "London", "days": "9"}),
    ("weather_forecast", {"city": "London", "days": "abc"}),
]
NOTES: list[str] = []


def start_server(allowed_hosts: str, tag: str) -> tuple[subprocess.Popen, Path]:
    log = Path(f"/tmp/atlas_mcp_parity_{tag}.log")
    env = {**os.environ, "MCP_PORT": str(PORT), "MCP_ALLOWED_HOSTS": allowed_hosts}
    proc = subprocess.Popen([str(PY), "mcp_app.py"], cwd=str(MCP_DIR), env=env,
                            stdout=log.open("w"), stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                print(f"[server {tag}] up, pid={proc.pid}, MCP_ALLOWED_HOSTS={allowed_hosts}")
                return proc, log
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    proc.terminate()
    raise SystemExit(f"[server {tag}] did not become healthy; log: {log}\n{log.read_text()}")


def stop_server(proc: subprocess.Popen, tag: str) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    print(f"[server {tag}] stopped, returncode={proc.returncode}")


def kind(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def shape_diff(base, new, path="$") -> list[str]:
    kb, kn = kind(base), kind(new)
    if kb == "null" or kn == "null":
        if kb != kn:
            NOTES.append(f"{path}: null vs {kn if kb == 'null' else kb} (allowed)")
        return []
    if kb != kn:
        return [f"{path}: type {kb} (baseline) vs {kn} (mcp)"]
    if kb == "object":
        out = []
        for k in sorted(set(base) - set(new)):
            out.append(f"{path}.{k}: missing in mcp")
        for k in sorted(set(new) - set(base)):
            out.append(f"{path}.{k}: extra in mcp")
        for k in sorted(set(base) & set(new)):
            out += shape_diff(base[k], new[k], f"{path}.{k}")
        return out
    if kb == "list":
        if not base or not new:
            if len(base) != len(new):
                NOTES.append(f"{path}: list lengths {len(base)} (baseline) vs {len(new)} (mcp); element shape not comparable")
            return []
        out = []
        for i, item in enumerate(new):
            out += shape_diff(base[0], item, f"{path}[{i}]")
        return out
    return []


def baseline_data(name: str):
    body = [ln for ln in (BASE / name).read_text(encoding="utf-8").splitlines() if ln.startswith("{")][-1]
    return json.loads(body)["data"]


def schema_view(schema: dict) -> dict:
    props = {k: v.get("type") for k, v in schema.get("properties", {}).items()}
    return {"properties": props, "required": sorted(schema.get("required", []))}


def dump(result) -> str:
    return json.dumps({"isError": result.isError,
                       "content": [c.model_dump(exclude_none=True) for c in result.content],
                       "structuredContent": result.structuredContent}, indent=1, ensure_ascii=False)


async def mcp_checks() -> dict[str, bool]:
    verdict: dict[str, bool] = {}
    print(f"client function: mcp.client.streamable_http.{streamable_http_client.__name__}")
    async with streamable_http_client(URL) as (read, write, _get_session_id):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print(f"initialize: server={init.serverInfo.name} protocol={init.protocolVersion}")

            print("\n===== a. list_tools =====")
            baseline = json.loads((BASE / "baseline_tool_schemas.json").read_text())
            tools = {t.name: t for t in (await session.list_tools()).tools}
            print("tools listed:", sorted(tools))
            for name in ["current_weather", "weather_forecast", "news_headlines", "local_news"]:
                t = tools.get(name)
                if t is None:
                    print(f"{name}: FAIL (not listed)")
                    verdict[f"a:{name}"] = False
                    continue
                print(f"--- {name}\ndescription: {t.description}\ninputSchema: {json.dumps(t.inputSchema, indent=1)}")
                b = baseline[name]
                problems = []
                if t.description != b["description"]:
                    problems.append(f"description {t.description!r} != {b['description']!r}")
                if schema_view(t.inputSchema) != schema_view(b["schema"]):
                    problems.append(f"schema {schema_view(t.inputSchema)} != {schema_view(b['schema'])}")
                for prop, spec in b["schema"]["properties"].items():
                    got = t.inputSchema.get("properties", {}).get(prop, {}).get("description")
                    if got != spec.get("description"):
                        problems.append(f"{prop} description {got!r} != {spec.get('description')!r}")
                ok = not problems
                verdict[f"a:{name}"] = ok
                print(f"{name}: {'PASS' if ok else 'FAIL'} {problems if problems else ''}")

            print("\n===== b. live calls (D-014 parameters) =====")
            for name, args, golden in LIVE_CALLS:
                res = await session.call_tool(name, args)
                print(f"--- {name} {args}\n{dump(res)}")
                text = res.content[0].text if res.content else ""
                try:
                    data = json.loads(text)
                except ValueError:
                    print(f"{name}: FAIL (content is not JSON: {text[:200]!r})")
                    verdict[f"b:{name}"] = False
                    continue
                base = baseline_data(golden)
                if isinstance(base, dict) and "articles" in base and not base["articles"]:
                    verdict[f"b:{name}"] = False
                    print(f"{name} vs {golden}: FAIL (baseline has no articles to compare)")
                    continue
                diffs = shape_diff(base, data)
                ok = not res.isError and not diffs
                verdict[f"b:{name}"] = ok
                print(f"{name} vs {golden}: {'PASS' if ok else 'FAIL'} {diffs if diffs else ''}")

            print("\n===== c. error calls =====")
            for name, args in ERROR_CALLS:
                res = await session.call_tool(name, args)
                print(f"--- {name} {args}\n{dump(res)}")
    return verdict


def host_check(host: str) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "parity-host-check", "version": "0"}}}
    r = httpx.post(URL, json=body, timeout=10, headers={
        "Host": host, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
    print(f"Host: {host} -> {r.status_code} body={r.text[:200]!r}")


def main() -> int:
    proc, _ = start_server(DEFAULT_HOSTS, "default")
    try:
        verdict = asyncio.run(mcp_checks())
        print("\n===== d. Host header check (default allowed hosts) =====")
        host_check(f"localhost:{PORT}")
        host_check(f"evil.example:{PORT}")
        print("\n===== e. GET /health =====")
        r = httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=5)
        print(f"status={r.status_code} body={r.text}")
    finally:
        stop_server(proc, "default")

    restart_hosts = DEFAULT_HOSTS + ",mcp-server:*"
    proc, _ = start_server(restart_hosts, "restart")
    try:
        print("\n===== d. Host header check (after restart) =====")
        host_check(f"mcp-server:{PORT}")
    finally:
        stop_server(proc, "restart")

    print("\n===== notes (allowed differences) =====")
    for n in NOTES or ["none"]:
        print(n)
    print("\n===== verdict =====")
    for k, v in verdict.items():
        print(f"{k}: {'PASS' if v else 'FAIL'}")
    return 0 if all(verdict.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
