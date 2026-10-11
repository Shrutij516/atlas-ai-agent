"""Deterministic, tool-grounded coverage check for weather/news replies.

"Does the reply cover every part of the query?" is judged against what the tools
ACTUALLY returned in that run, not against the model's own claims:

  weather part covered  <=> the reply states a temperature (a number followed by a
                            degree marker) within +/-0.51 of a temperature the weather
                            tools returned (current, feels-like, or forecast min/max)
  news part covered     <=> the reply reuses >= 60% (and >= 3) of the distinctive words
                            of at least one headline the news tools returned

Outcomes per part: True / False / None. None = the tool ran but returned no usable data
(upstream empty/error), so the reply cannot be judged and is excluded from coverage
denominators (and counted separately). False includes "the tool was never called".

Limitations (also in RESULTS.md): heuristic, English-only, a paraphrase that drops the
numbers would be scored uncovered; a stray number could be a false positive.
"""
from __future__ import annotations

import json
import re

WEATHER_TOOLS = {"current_weather", "weather_forecast"}
NEWS_TOOLS = {"news_headlines", "local_news"}
TEMP_KEYS = ("temperature_c", "feels_like_c", "temperature_min_c", "temperature_max_c")
STOP = set("""the and for with that this from have has are was were will its your you about into over after before they them
their what when where which while more than also just been being says said amid could would should their there here
news report reports latest today update""".split())


def _loads(text: str):
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return None


def weather_temps(calls: list[dict]) -> list[float]:
    temps: list[float] = []
    for c in calls:
        if c.get("name") in WEATHER_TOOLS and c.get("outcome") == "ok":
            data = _loads(c.get("output") or "")
            if not isinstance(data, dict):
                continue
            nodes = [data.get("current") or {}] + list(data.get("forecast") or [])
            for n in nodes:
                for k in TEMP_KEYS:
                    if isinstance(n, dict) and isinstance(n.get(k), (int, float)):
                        temps.append(float(n[k]))
    return temps


def news_titles(calls: list[dict]) -> list[str]:
    titles: list[str] = []
    for c in calls:
        if c.get("name") in NEWS_TOOLS and c.get("outcome") == "ok":
            data = _loads(c.get("output") or "")
            if isinstance(data, dict):
                for a in data.get("articles") or []:
                    if a.get("title"):
                        titles.append(a["title"])
    return titles


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", s.lower().replace("’", "'")) if len(w) >= 4 and w not in STOP}


CHECKER_VERSION = 2  # v1 compared Celsius only; v2 is unit-aware (found by manually reading a Fahrenheit-only reply)


def weather_covered(reply: str, temps_c: list[float]) -> bool:
    """A degree-marked number matches a tool temperature in its own unit.

    Celsius: within 0.51. Fahrenheit: within 1.01 of the converted value (models often
    truncate rather than round when converting). A number with no unit letter may match either.
    """
    temps_f = [t * 9 / 5 + 32 for t in temps_c]
    for num, unit in re.findall(r"(-?\d+(?:[.,]\d+)?)\s*(?:°|º|℃|degrees|deg\b)\s*([CcFf])?", reply):
        n = float(num.replace(",", "."))
        u = unit.upper()
        if u in ("", "C") and any(abs(n - t) <= 0.51 for t in temps_c):
            return True
        if u in ("", "F") and any(abs(n - t) <= 1.01 for t in temps_f):
            return True
    return False


def news_covered(reply: str, titles: list[str]) -> bool:
    rw = _words(reply)
    for t in titles:
        tw = _words(t)
        if len(tw) >= 3:
            hit = len(tw & rw)
            if hit >= 3 and hit / len(tw) >= 0.6:
                return True
    return False


def evaluate(required_routes: list[str], calls: list[dict], reply: str) -> dict:
    out: dict = {}
    for part, tools in (("weather", WEATHER_TOOLS), ("news", NEWS_TOOLS)):
        if part not in required_routes:
            continue
        called = any(c.get("name") in tools for c in calls)
        if part == "weather":
            data = weather_temps(calls)
            usable = bool(data)
            covered = weather_covered(reply, data) if usable else None
        else:
            data = news_titles(calls)
            usable = bool(data)
            covered = news_covered(reply, data) if usable else None
        if not called:
            covered = False
        out[part] = {"tool_called": called, "tool_returned_data": usable, "covered": covered}
    flags = [v["covered"] for v in out.values()]
    if not out:
        all_cov = None
    elif any(f is False for f in flags):
        all_cov = False
    elif any(f is None for f in flags):
        all_cov = None
    else:
        all_cov = True
    return {"parts": out, "all_parts_covered": all_cov}
