from __future__ import annotations

import calendar
import json
import uuid
from datetime import date, datetime
from typing import Annotated, Any

import httpx
from dateutil import parser as date_parser
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolCallId, StructuredTool
from langchain_groq import ChatGroq
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from config import get_settings
from db import finalize_proposal, get_proposal, insert_proposal
from langgraph.prebuilt.tool_node import TOOL_CALL_ERROR_TEMPLATE
from risk import assess_itinerary_risk

# Fixed namespace for uuid5 proposal ids. Changing it would change every
# future proposal id, never existing ones (they're stored).
PROPOSAL_ID_NAMESPACE = uuid.UUID("6f1d3c2a-8b4e-4f7a-9c1d-2e5b7a9f0c13")


def proposal_id_for(thread_id: str, checkpoint_ns: str, tool_call_id: str) -> str:
    """Stable, unique id for one itinerary proposal.

    All three inputs survive interrupt/resume unchanged, so the re-run of the
    tool body on resume derives the same id the first run did:
      - thread_id is the checkpointer key;
      - checkpoint_ns names this exact tool task (parent node task id + the
        ToolNode task id). LangGraph derives task ids from the checkpoint and
        step, so a resume re-executes the same task with the same namespace,
        while every new turn or step gets a new one;
      - tool_call_id comes from the checkpointed AIMessage.
    checkpoint_ns is what keeps ids unique when a model provider reuses tool
    call ids across turns (e.g. "call_0" every time).
    """
    return str(uuid.uuid5(PROPOSAL_ID_NAMESPACE, f"{thread_id}|{checkpoint_ns}|{tool_call_id}"))


class ApprovalFinalizationError(RuntimeError):
    """A resumed proposal could not be finalized.

    Deliberately NOT turned into a ToolMessage (see itinerary_tool_error_handler):
    it propagates and fails the run, so LangGraph keeps the interrupt pending
    and the claimed decision can be re-driven, instead of the conversation
    moving on past a proposal that was never decided in the database.
    """


def itinerary_tool_error_handler(e: Exception) -> str:
    """ToolNode error handler for the itinerary agent.

    Same message as ToolNode's default for every error (so the model can
    still correct bad arguments), except ApprovalFinalizationError, which is
    re-raised out of the ToolNode.
    """
    if isinstance(e, ApprovalFinalizationError):
        raise e
    return TOOL_CALL_ERROR_TEMPLATE.format(error=repr(e))


def _call_mcp(path: str, params: dict[str, Any]) -> str:
    settings = get_settings()
    url = f"{settings.mcp_server_url}{path}"

    try:
        response = httpx.get(url, params=params, timeout=settings.request_timeout)
        payload = response.json()
    except httpx.TimeoutException:
        return (
            "Error: The data service timed out. Ask the user to try again in a moment."
        )
    except httpx.ConnectError:
        return (
            "Error: Could not reach the MCP server. "
            "It should be running at http://localhost:8001."
        )
    except httpx.RequestError as exc:
        return f"Error: Request to the data service failed — {exc}"
    except ValueError:
        return "Error: The data service returned an invalid response."

    if response.status_code >= 400 or not payload.get("success"):
        return f"Error: {payload.get('error', 'Unknown error from data service.')}"

    return json.dumps(payload["data"], indent=2)


def _normalize_text(value: Any, field_name: str) -> str:
    if value is None:
        raise ValueError(f"{field_name} is required.")
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (list, tuple)) and value:
        text = str(value[0]).strip()
    else:
        text = str(value).strip()
    if not text:
        raise ValueError(f"{field_name} cannot be empty.")
    return text


def _coerce_days(value: Any) -> int:
    """Convert days to int whether Groq/LangChain passes str, int, or float."""
    if isinstance(value, bool):
        raise ValueError("days must be an integer from 1 to 5.")
    if isinstance(value, int):
        days = value
    elif isinstance(value, float):
        days = int(value)
    elif isinstance(value, str):
        days = int(value.strip())
    else:
        days = int(value)

    if days < 1 or days > 5:
        raise ValueError("days must be between 1 and 5.")
    return days


def _with_year(day: date, year: int) -> date:
    if day.month == 2 and day.day == 29:
        # Feb 29 has no equivalent in a non-leap year; roll forward to the
        # next one instead of letting date.replace raise ValueError.
        while not calendar.isleap(year):
            year += 1
    return day.replace(year=year)


def _next_occurrence(month_day: date) -> date:
    """Resolve a year-less month/day to the next upcoming occurrence."""
    today = date.today()
    candidate = _with_year(month_day, today.year)
    if candidate < today:
        candidate = _with_year(month_day, today.year + 1)
    return candidate


def _normalize_date(value: Any, field_name: str) -> str:
    """Parse a natural-language or ISO date into strict ISO YYYY-MM-DD.

    Groq/LangChain may pass "May 5", "2026-05-05", or "May 5, 2026". When no
    year is given, dateutil.parser fills one in from `default` — parsing
    twice with two different default years and comparing the results is how
    we detect whether the year actually came from the text.
    """
    text = _normalize_text(value, field_name)

    try:
        parsed_a = date_parser.parse(text, default=datetime(1904, 1, 1))
        parsed_b = date_parser.parse(text, default=datetime(1905, 1, 1))
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f'{field_name} "{text}" could not be parsed as a date. '
            'Use a format like "2026-05-05" or "May 5, 2026".'
        ) from exc

    year_given = parsed_a.year == parsed_b.year
    result = parsed_a.date()
    if not year_given:
        result = _next_occurrence(result)

    return result.isoformat()


class CurrentWeatherInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str = Field(
        description="City name, e.g. London, Tokyo, or Paris, FR",
    )

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, value: Any) -> str:
        return _normalize_text(value, "city")


class WeatherForecastInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str = Field(
        description="City name, e.g. London, Tokyo, or Austin, US",
    )
    days: str = Field(
        description='Number of forecast days from 1 to 5, e.g. "3"',
    )

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, value: Any) -> str:
        return _normalize_text(value, "city")

    @field_validator("days", mode="before")
    @classmethod
    def validate_days(cls, value: Any) -> str:
        return str(_coerce_days(value))


class NewsHeadlinesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(
        description="News topic or keyword, e.g. technology, sports, or travel",
    )

    @field_validator("topic", mode="before")
    @classmethod
    def validate_topic(cls, value: Any) -> str:
        return _normalize_text(value, "topic")


class LocalNewsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str = Field(
        description="City name for local news, e.g. Berlin, Chicago, or Sydney, AU",
    )

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, value: Any) -> str:
        return _normalize_text(value, "city")


class ProposeItineraryItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str = Field(
        description="City for this itinerary item, e.g. Lisbon or Kyoto",
    )
    start_date: str = Field(
        description=(
            'Start date, e.g. "2026-04-10", "April 10", or "April 10, 2026". '
            "If no year is given, the next upcoming occurrence is assumed. "
            "Normalized to ISO YYYY-MM-DD."
        ),
    )
    end_date: str = Field(
        description=(
            'End date, e.g. "2026-04-13", "April 13", or "April 13, 2026". '
            "If no year is given, the next upcoming occurrence is assumed. "
            "Normalized to ISO YYYY-MM-DD."
        ),
    )
    notes: str = Field(
        default="",
        description="Optional notes about this itinerary item",
    )
    # Filled in by ToolNode from the model's tool call, never by the model:
    # langchain_core leaves InjectedToolCallId fields out of the schema the
    # LLM sees (tool_call_schema) and injects the call's id when the tool is
    # invoked with a ToolCall. Used to derive a stable proposal id.
    tool_call_id: Annotated[str, InjectedToolCallId]

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, value: Any) -> str:
        return _normalize_text(value, "city")

    @field_validator("start_date", mode="before")
    @classmethod
    def validate_start_date(cls, value: Any) -> str:
        return _normalize_date(value, "start_date")

    @field_validator("end_date", mode="before")
    @classmethod
    def validate_end_date(cls, value: Any) -> str:
        return _normalize_date(value, "end_date")

    @field_validator("notes", mode="before")
    @classmethod
    def validate_notes(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()


def _current_weather(city: str) -> str:
    return _call_mcp("/weather/current", {"city": city})


def _weather_forecast(city: str, days: str) -> str:
    days_int = _coerce_days(days)
    return _call_mcp("/weather/forecast", {"city": city, "days": days_int})


def _news_headlines(topic: str) -> str:
    return _call_mcp("/news/headlines", {"topic": topic, "page_size": 8})


def _local_news(city: str) -> str:
    return _call_mcp("/news/local", {"city": city, "page_size": 8})


def _build_llm() -> ChatGroq:
    # Mirrors graph.py's _build_llm. Duplicated rather than imported to avoid
    # a tools.py <-> graph.py import cycle (graph.py imports tools for the
    # sub-agents' tool lists).
    settings = get_settings()
    settings.require_groq_key()
    return ChatGroq(
        model=settings.groq_model,
        temperature=0.2,
        groq_api_key=settings.groq_api_key,
    )


def _generate_context_note(
    city: str, start_date: str, end_date: str, notes: str, risk: dict
) -> str:
    """One cheap extra LLM call: a one-line heads-up for the human, not a score.

    Scoped to this proposal's own fields, not the full conversation — the
    tool only receives its declared args plus an injected RunnableConfig, not
    the graph's message history. Note: since interrupt() re-runs everything
    before it when the node resumes, this call (like assess_itinerary_risk)
    fires again on resume and its second result is discarded — wasted but
    harmless, since interrupt() only returns the resume value on that pass.
    """
    try:
        llm = _build_llm()
        prompt = (
            "In one short sentence, note anything worth a human's attention "
            "about this itinerary proposal, based only on the details given. "
            "Do not state a risk level or score — that is tracked separately.\n\n"
            f"City: {city}\nStart date: {start_date}\nEnd date: {end_date}\n"
            f"Notes: {notes or '(none)'}\n"
            f"Automated risk flags: {', '.join(risk['reasons']) or '(none)'}"
        )
        response = llm.invoke(prompt)
        text = (
            response.content
            if isinstance(response.content, str)
            else str(response.content)
        )
        return text.strip() or "No additional context."
    except Exception as exc:
        return f"Context note unavailable: {exc}"


def normalize_edited_item(
    edited: dict, city: str, start_date: str, end_date: str, notes: str
) -> tuple[str, str, str, str]:
    """Apply a human's edits over the proposed values, normalized the same way
    as the tool's own args. Raises ValueError on an unusable city or date.
    main.py calls this before claiming an edit, so a bad edit is rejected with
    a 422 instead of failing after the proposal is already claimed."""
    final_city = _normalize_text(edited.get("city", city), "city")
    final_start = _normalize_date(edited.get("start_date", start_date), "start_date")
    final_end = _normalize_date(edited.get("end_date", end_date), "end_date")
    final_notes = edited.get("notes", notes) or ""
    return final_city, final_start, final_end, final_notes


def _decision_message(result: dict) -> str:
    audit = result["audit"]
    if audit["human_decision"] == "rejected":
        return "The proposed itinerary item was declined and was not saved."
    confirmation = (
        f"Saved itinerary item #{result['item_id']}: {audit['final_city']} "
        f"from {audit['final_start_date']} to {audit['final_end_date']}."
    )
    if audit["final_notes"]:
        confirmation += f" Notes: {audit['final_notes']}"
    return confirmation


def _propose_itinerary_item(
    city: str,
    start_date: str,
    end_date: str,
    tool_call_id: str,
    notes: str = "",
    # NOTE: must be the bare `RunnableConfig` type — not `RunnableConfig | None`
    # or `Optional[RunnableConfig]`. langchain_core's tool config-injection
    # (_get_runnable_config_param in langchain_core/tools/base.py) resolves
    # the annotation via get_type_hints() and injects only when the resolved
    # type `is RunnableConfig` exactly; a union/Optional silently fails that
    # identity check and the parameter is left at its Python default instead
    # of the real invocation config, with no error — just a wrong/missing
    # thread_id at runtime. Confirmed by direct reproduction.
    config: RunnableConfig = None,
) -> str:
    configurable = (config or {}).get("configurable", {})
    thread_id = configurable.get("thread_id")
    user_id = configurable.get("user_id")
    checkpoint_ns = configurable.get("checkpoint_ns")
    if not thread_id or user_id is None or not checkpoint_ns:
        # Every HTTP entry point sets thread_id/user_id (main.py) and LangGraph
        # sets checkpoint_ns for every task; refuse rather than record an
        # ownerless or ambiguously-identified proposal.
        raise ValueError(
            "propose_itinerary_item needs an authenticated thread_id and user_id "
            "and must run inside the graph."
        )

    proposal_id = proposal_id_for(thread_id, checkpoint_ns, tool_call_id)
    risk = assess_itinerary_risk(city, start_date, end_date, user_id=user_id)
    context_note = _generate_context_note(city, start_date, end_date, notes, risk)

    # Recorded before the pause, so a pending proposal always has an audit
    # row even if the client disconnects. A no-op on the resume re-run.
    stored = insert_proposal(
        proposal_id=proposal_id,
        thread_id=thread_id,
        owner_user_id=user_id,
        proposed_city=city,
        proposed_start_date=start_date,
        proposed_end_date=end_date,
        proposed_notes=notes,
        risk_level=risk["level"],
        risk_reasons=risk["reasons"],
        context_note=context_note,
    )
    stored_key = (
        stored["thread_id"],
        stored["owner_user_id"],
        stored["proposed_city"],
        stored["proposed_start_date"],
        stored["proposed_end_date"],
        stored["proposed_notes"] or "",
    )
    if stored_key != (thread_id, user_id, city, start_date, end_date, notes):
        # Same id, different proposal: never pause on it, or a decision about
        # the stored proposal would be reported as this one's outcome.
        raise ValueError(
            "Could not register this itinerary proposal (id collision with a "
            "different proposal); nothing was saved. Please try again."
        )

    # Pauses graph execution here and surfaces this payload to the caller
    # (see main.py's pending_approval handling). Resuming via
    # Command(resume=...) re-enters this function from the top with the
    # resume value returned here instead of raising again.
    decision = interrupt(
        {
            "proposal_id": proposal_id,
            "proposed_item": {
                "city": city,
                "start_date": start_date,
                "end_date": end_date,
                "notes": notes,
            },
            "risk": risk,
            "context_note": context_note,
        }
    )

    # From here on, every way of NOT deciding the proposal raises
    # ApprovalFinalizationError: it propagates out of the ToolNode, the run
    # fails, and LangGraph keeps this interrupt pending so the recorded
    # decision can be re-driven. Returning a message instead would let the
    # conversation move past a proposal the database never decided.
    if not isinstance(decision, dict) or decision.get("proposal_id") != proposal_id:
        raise ApprovalFinalizationError(f"Resume value does not target proposal {proposal_id}.")
    action = decision.get("decision")

    try:
        if action == "approve":
            result = finalize_proposal(proposal_id, "approve", city, start_date, end_date, notes)
        elif action == "edit":
            # The edited values are the ones recorded when the decision was
            # claimed, so a recovery re-drive applies exactly what the human
            # submitted.
            claim = get_proposal(proposal_id) or {}
            edited = json.loads(claim.get("claimed_payload") or "{}")
            final = normalize_edited_item(edited, city, start_date, end_date, notes)
            result = finalize_proposal(proposal_id, "edit", *final)
        elif action == "reject":
            result = finalize_proposal(proposal_id, "reject")
        else:
            raise ApprovalFinalizationError(f"Unknown decision {action!r}.")
    except ApprovalFinalizationError:
        raise
    except Exception as exc:
        raise ApprovalFinalizationError(
            f"Could not finalize proposal {proposal_id}: {exc!r}"
        ) from exc

    # finalize_proposal is the only write, and the database makes it
    # exactly-once: a duplicate or recovery resume gets "already_decided",
    # writes nothing, and reports the recorded outcome.
    if result["outcome"] == "not_claimed":
        raise ApprovalFinalizationError(f"Proposal {proposal_id} was not claimed for a decision.")
    return _decision_message(result)


current_weather = StructuredTool.from_function(
    func=_current_weather,
    name="current_weather",
    description="Get current weather conditions for a city.",
    args_schema=CurrentWeatherInput,
)

weather_forecast = StructuredTool.from_function(
    func=_weather_forecast,
    name="weather_forecast",
    description="Get a multi-day weather forecast for a city (1 to 5 days).",
    args_schema=WeatherForecastInput,
)

news_headlines = StructuredTool.from_function(
    func=_news_headlines,
    name="news_headlines",
    description="Get top news headlines for a topic or keyword.",
    args_schema=NewsHeadlinesInput,
)

local_news = StructuredTool.from_function(
    func=_local_news,
    name="local_news",
    description="Get recent local news and events for a specific city.",
    args_schema=LocalNewsInput,
)

propose_itinerary_item = StructuredTool.from_function(
    func=_propose_itinerary_item,
    name="propose_itinerary_item",
    description=(
        "Propose and save a concrete itinerary item (a trip or stay in a "
        "city with start/end dates) to the user's itinerary."
    ),
    args_schema=ProposeItineraryItemInput,
)

ALL_TOOLS = [
    current_weather,
    weather_forecast,
    news_headlines,
    local_news,
    propose_itinerary_item,
]
