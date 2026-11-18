from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.types import Command

from agent import get_agent
from auth import (
    CSRF_HEADER,
    AuthenticatedUser,
    authenticate,
    clear_session_cookie,
    create_session,
    csrf_protected_user,
    current_user,
    revoke_session,
    set_session_cookie,
)
from config import get_settings
from db import (
    DB_PATH,
    HUMAN_DECISION_LABELS,
    claim_proposal,
    claim_thread,
    get_proposal,
    init_db,
    list_audit_log,
    reclaim_for_redrive,
)
from graph import GRAPH_NAME
from logging_config import get_logger, setup_logging
from schemas import (
    ApproveRequest,
    AuditLogEntry,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    LoginRequest,
    SessionInfo,
)
from tools import normalize_edited_item
from status_messages import (
    DEFAULT_STATUS_MESSAGE,
    NODE_STATUS_MESSAGES,
    status_message_for_node,
    status_message_for_tool,
)

setup_logging()
logger = get_logger("main")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Tables are created here rather than at db.py import time, so importing
    # backend modules (tests, evals) never creates a database file as a side
    # effect. The checkpointer's own tables are still created lazily by
    # graph.get_graph() on first use, in this same file.
    init_db()
    logger.info("db_initialized path=%s", DB_PATH)
    yield


app = FastAPI(
    title="Agent Chat Backend",
    description="LangChain agent backend with weather and news tool calling",
    version="0.1.0",
    lifespan=lifespan,
)

# The bundled frontend is served same-origin by nginx and needs no CORS.
# Credentialed cross-origin access is only enabled for explicitly listed
# origins — never "*", which with credentials would let any site call the API
# as a signed-in user.
if get_settings().cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_settings().cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", CSRF_HEADER],
    )


# One graph run per conversation at a time, within this process. Only a
# convenience against interleaved turns on the same thread: approval
# exactly-once is enforced by the database (db.claim_proposal and
# db.finalize_proposal), not by this lock, and it does not span replicas.
_thread_locks: dict[str, asyncio.Lock] = {}


async def _lock_thread(thread_id: str) -> asyncio.Lock | None:
    lock = _thread_locks.setdefault(thread_id, asyncio.Lock())
    if lock.locked():
        return None
    await lock.acquire()  # uncontended: returns without yielding
    return lock


def _unlock_thread(thread_id: str, lock: asyncio.Lock) -> None:
    lock.release()
    if not lock.locked() and _thread_locks.get(thread_id) is lock:
        del _thread_locks[thread_id]


# Identifies this backend process. Stored on every claim/re-drive, so a later
# request can tell "this process is (or was) driving it" from "a previous
# process claimed it". Atlas runs as a single backend process (SQLite, one
# uvicorn worker); recovery relies on that, never on elapsed time.
INSTANCE_ID = uuid.uuid4().hex


@dataclass
class _ApprovalRun:
    """A decision being applied to the graph, in the background."""

    proposal_id: str
    thread_id: str
    task: asyncio.Task | None = None
    events: list[str] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    finished: bool = False


# Approval runs in progress in this process, by proposal and by thread. A
# run is an asyncio task that outlives the HTTP request, so a client
# disconnect can't stop it halfway (it just stops listening). At most one run
# per thread: two concurrent resumes of one conversation would race on its
# checkpoint. Both maps are checked and updated without an await in between,
# so within this process the checks are atomic.
_approval_runs: dict[str, _ApprovalRun] = {}
_approval_threads: dict[str, str] = {}


def _graph_config(thread_id: str, user_id: int) -> dict:
    # user_id rides along in configurable so propose_itinerary_item can
    # record the proposal's owner and scope its risk check to that user.
    return {"configurable": {"thread_id": thread_id, "user_id": user_id}}


def _authorized_thread_id(request: ChatRequest, user: AuthenticatedUser) -> str:
    """The thread for this request, bound to `user` on first use.

    Another user's thread gets a 404, not a 403, so its existence isn't
    confirmed.
    """
    thread_id = request.conversation_id or str(uuid.uuid4())
    if not claim_thread(thread_id, user.id):
        logger.warning(
            "thread_access_denied thread_id=%s user_id=%s", thread_id, user.id
        )
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return thread_id


def _to_langchain_messages(history: list[ChatMessage], user_message: str):
    messages = []
    for item in history:
        if item.role == "user":
            messages.append(HumanMessage(content=item.content))
        elif item.role == "assistant":
            messages.append(AIMessage(content=item.content))
    messages.append(HumanMessage(content=user_message))
    return messages


def _turn_input_messages(state, request: ChatRequest) -> list[BaseMessage]:
    """Messages to feed the graph for this turn.

    The client resends the full history every turn, but `messages` uses the
    add_messages reducer and is checkpointed per thread_id, so passing that
    history again would append a second copy of every earlier message. Once
    the thread has a checkpoint, the server's copy is authoritative and only
    the new user message is added; a thread with no checkpoint yet is seeded
    from the client history, as before.
    """
    if state.values.get("messages"):
        return [HumanMessage(content=request.message)]
    return _to_langchain_messages(request.history, request.message)


def _message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(part for part in text_parts if part)
    return ""


def _extract_assistant_reply(messages: list) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = _message_text(message)
            if text:
                return text
    return "Sorry, I couldn't generate a response. Please try again."


def _messages_to_chat_history(messages: list) -> list[ChatMessage]:
    """Rebuild ChatMessage history from a graph run's final message list.

    Used by /approve, which — unlike /chat/stream — doesn't receive the
    client's prior history in its request body; the checkpointer's
    persisted state already has the full conversation for this thread_id.
    """
    history: list[ChatMessage] = []
    for message in messages:
        if isinstance(message, HumanMessage):
            text = _message_text(message)
            if text:
                history.append(ChatMessage(role="user", content=text))
        elif isinstance(message, AIMessage):
            text = _message_text(message)
            if text:
                history.append(ChatMessage(role="assistant", content=text))
    return history


def _build_updated_history(
    request: ChatRequest, reply: str
) -> list[ChatMessage]:
    return request.history + [
        ChatMessage(role="user", content=request.message),
        ChatMessage(role="assistant", content=reply),
    ]


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _log_tool_call(tool_name: str, tool_input: dict) -> None:
    logger.info("agent_tool_selected tool=%s args=%s", tool_name, tool_input)


def _log_user_message(message: str, history_length: int) -> None:
    logger.info(
        "user_message_received message=%s history_length=%s",
        message,
        history_length,
    )


def _is_root_graph_end(event: dict) -> bool:
    """Identify the compiled graph's own on_chain_end event.

    We use astream_events(..., version="v2") because it's the only stream
    mode that also surfaces on_tool_start/on_chain_start events for status
    updates alongside the final state, so we still need to pick the final
    state out of that event stream by hand. The old check
    (`event.get("name") == "LangGraph"`) worked for a single create_react_agent
    node, but weather_agent/news_agent are themselves compiled graphs
    (create_react_agent) that default to the same name "LangGraph", so
    matching on name alone would also match their completion, not just the
    top-level graph's. The root graph run is the only one whose metadata has
    no "langgraph_node" key — every node-level and nested run inherits one —
    so we check both name and that.
    """
    return (
        event.get("event") == "on_chain_end"
        and event.get("name") == GRAPH_NAME
        and "langgraph_node" not in event.get("metadata", {})
    )


def _node_start_name(event: dict) -> str | None:
    if event.get("event") != "on_chain_start":
        return None
    name = event.get("name", "")
    metadata = event.get("metadata", {})
    if name in NODE_STATUS_MESSAGES and metadata.get("langgraph_node") == name:
        return name
    return None


def _pending_approval_fields(state) -> dict[str, Any]:
    # Several proposals can be pending at once (the model may propose more
    # than one item in a turn). Surface them one at a time, in a stable order.
    pending = sorted(state.interrupts, key=lambda item: item.id)
    interrupt_value = pending[0].value if pending else {}
    return {
        "proposal_id": interrupt_value.get("proposal_id"),
        "proposed_item": interrupt_value.get("proposed_item", {}),
        "risk": interrupt_value.get("risk", {"level": "high", "reasons": []}),
        "context_note": interrupt_value.get("context_note", ""),
    }


def _pending_interrupt_for(state, proposal_id: str):
    """The pending interrupt that belongs to `proposal_id`, or None.

    Its `id` (LangGraph's hash of the interrupting task's namespace) is what
    the resume is keyed by, so the decision reaches exactly this proposal even
    when several are pending. If another pending interrupt shared that id, a
    keyed resume couldn't tell them apart, so that's treated as not pending.
    """
    matches = [
        item
        for item in state.interrupts
        if isinstance(item.value, dict) and item.value.get("proposal_id") == proposal_id
    ]
    if len(matches) != 1:
        return None
    if sum(1 for item in state.interrupts if item.id == matches[0].id) != 1:
        return None
    return matches[0]


def _log_assistant_response(response: str) -> None:
    preview = response[:200] + "..." if len(response) > 200 else response
    logger.info(
        "assistant_response_sent response_length=%s preview=%s",
        len(response),
        preview,
    )


async def _run_agent(request: ChatRequest, thread_id: str, user_id: int) -> str:
    agent = await get_agent()
    config = _graph_config(thread_id, user_id)

    pending = await agent.aget_state(config)
    if pending.next:
        # A prior turn on this thread is still waiting on /approve. Starting
        # a fresh run now would silently orphan that interrupt (LangGraph
        # treats it as a brand-new invocation, not a resume) rather than
        # erroring — confirmed by direct reproduction. /chat has no
        # pending_approval event to report this properly, so fail loudly.
        raise RuntimeError(
            "A previous itinerary proposal on this conversation is still "
            "awaiting approval. Resolve it via /approve before sending "
            "another message."
        )

    messages = _turn_input_messages(pending, request)
    final_output = None

    async for event in agent.astream_events(
        {"messages": messages}, config, version="v2"
    ):
        if event.get("event") == "on_tool_start":
            tool_name = event.get("name", "")
            tool_input = event.get("data", {}).get("input", {})
            _log_tool_call(tool_name, tool_input)
        elif _is_root_graph_end(event):
            final_output = event.get("data", {}).get("output")

    if not final_output or "messages" not in final_output:
        # Also raised when the graph interrupted (e.g. an itinerary proposal
        # needs human approval) instead of completing — /chat has no
        # approval flow, only /chat/stream + /approve do. See main.py's
        # module docstring-equivalent note in _stream_agent_response.
        raise RuntimeError("No response generated.")

    return _extract_assistant_reply(final_output["messages"])


async def _stream_graph_run(
    agent,
    graph_input: Any,
    config: dict,
    thread_id: str,
    build_history: Any,
    sanitize_errors: bool = False,
) -> AsyncIterator[str]:
    """Drive one graph run (fresh turn or a resumed approval) as SSE events.

    Shared by /chat/stream and /approve since both need the same event loop:
    forward on_tool_start/on_chain_start as `status`, then end with either
    `pending_approval` (graph interrupted — a human decision is needed) or
    `done` (graph completed). `build_history(final_messages, reply)` lets
    each caller supply its own way of producing the ChatMessage list, since
    /approve has no client-supplied request.history to append to.

    With sanitize_errors (approval runs), a failure's `error` event carries a
    generic message and a reference id instead of the exception text; the
    full exception is logged server-side under the same id.
    """
    final_output = None

    try:
        async for event in agent.astream_events(graph_input, config, version="v2"):
            if event.get("event") == "on_tool_start":
                tool_name = event.get("name", "")
                tool_input = event.get("data", {}).get("input", {})
                _log_tool_call(tool_name, tool_input)
                yield _sse_event(
                    "status",
                    {"message": status_message_for_tool(tool_name)},
                )
            elif (node_name := _node_start_name(event)) is not None:
                yield _sse_event(
                    "status",
                    {"message": status_message_for_node(node_name)},
                )
            elif _is_root_graph_end(event):
                final_output = event.get("data", {}).get("output")
    except Exception as exc:
        error_id = uuid.uuid4().hex[:12]
        logger.error(
            "graph_stream_failed thread_id=%s error_id=%s error=%s",
            thread_id,
            error_id,
            exc,
            exc_info=True,
        )
        detail = (
            _approval_error_detail(error_id)
            if sanitize_errors
            else f"Agent failed to generate a response: {exc}"
        )
        yield _sse_event("error", {"detail": detail})
        return

    state = await agent.aget_state(config)
    if state.next:
        # Graph paused on an interrupt() rather than completing — surface
        # the proposal for a human decision instead of a final reply. Its
        # audit row was already written by propose_itinerary_item itself,
        # before the interrupt, so a client disconnect here can't lose it.
        fields = _pending_approval_fields(state)
        logger.info(
            "itinerary_proposal_pending thread_id=%s proposal_id=%s risk=%s",
            thread_id,
            fields["proposal_id"],
            fields["risk"].get("level"),
        )
        yield _sse_event("pending_approval", {"thread_id": thread_id, **fields})
        return

    if not final_output or "messages" not in final_output:
        logger.error(
            "graph_stream_failed thread_id=%s error=no_response_generated",
            thread_id,
        )
        yield _sse_event("error", {"detail": "No response generated."})
        return

    reply = _extract_assistant_reply(final_output["messages"])
    _log_assistant_response(reply)
    history = build_history(final_output["messages"], reply)

    yield _sse_event(
        "done",
        {
            "response": reply,
            "thread_id": thread_id,
            "history": [item.model_dump() for item in history],
        },
    )


async def _stream_agent_response(
    request: ChatRequest, thread_id: str, user_id: int
) -> AsyncIterator[str]:
    """One chat turn as SSE. The caller has already authorized `user_id` for
    `thread_id` (see _authorized_thread_id)."""
    settings = get_settings()

    try:
        settings.require_groq_key()
    except RuntimeError as exc:
        logger.error("chat_stream_failed error=%s", exc)
        yield _sse_event("error", {"detail": str(exc)})
        return

    lock = await _lock_thread(thread_id)
    if lock is None:
        yield _sse_event(
            "error",
            {"detail": "This conversation is already processing a message. Try again in a moment."},
        )
        return
    try:
        async for chunk in _stream_agent_turn(request, thread_id, user_id):
            yield chunk
    finally:
        _unlock_thread(thread_id, lock)


async def _stream_agent_turn(
    request: ChatRequest, thread_id: str, user_id: int
) -> AsyncIterator[str]:
    _log_user_message(request.message, len(request.history))

    agent = await get_agent()
    # Per-conversation, not per-request: the client generates conversation_id
    # once (e.g. crypto.randomUUID() at chat-session start) and resends it
    # every turn, so this thread_id is stable across the whole conversation —
    # required for a pending itinerary proposal to still be there when
    # /approve is called later.
    config = _graph_config(thread_id, user_id)

    pending = await agent.aget_state(config)
    if pending.next:
        # A prior turn on this same conversation is still waiting on
        # /approve. Starting a fresh run now would silently orphan that
        # interrupt rather than erroring (confirmed by direct reproduction:
        # LangGraph treats a plain input on a thread with pending state as a
        # brand-new invocation, not a resume, and the original interrupt is
        # never revisitable again). Re-surface the same pending proposal
        # instead of proceeding.
        logger.info("chat_stream_pending_approval_blocked thread_id=%s", thread_id)
        yield _sse_event(
            "pending_approval",
            {"thread_id": thread_id, **_pending_approval_fields(pending)},
        )
        return

    messages = _turn_input_messages(pending, request)
    yield _sse_event("status", {"message": DEFAULT_STATUS_MESSAGE})

    def build_history(_final_messages: list, reply: str) -> list[ChatMessage]:
        return _build_updated_history(request, reply)

    async for chunk in _stream_graph_run(
        agent, {"messages": messages}, config, thread_id, build_history
    ):
        yield chunk


async def _stream_approval_resume(
    proposal_id: str, decision: str, thread_id: str, user_id: int
) -> AsyncIterator[str]:
    """Resume the graph with a decision the caller has ALREADY claimed or is
    re-driving (see /approve). Nothing here re-checks ownership.

    The resume is keyed by the proposal's interrupt id, so it reaches only
    that proposal even when others are pending. It carries no edited values:
    the tool applies the decision recorded at claim time.
    """
    agent = await get_agent()
    config = _graph_config(thread_id, user_id)

    logger.info(
        "itinerary_decision_received thread_id=%s proposal_id=%s decision=%s",
        thread_id,
        proposal_id,
        decision,
    )

    yield _sse_event("status", {"message": DEFAULT_STATUS_MESSAGE})

    pending = _pending_interrupt_for(await agent.aget_state(config), proposal_id)
    if pending is None:
        # Re-checked here because /approve's own check happened before an
        # await. Resuming a key that isn't pending would do nothing useful.
        yield _sse_event(
            "error", {"detail": "This proposal is no longer awaiting a decision."}
        )
        return

    def build_history(final_messages: list, _reply: str) -> list[ChatMessage]:
        return _messages_to_chat_history(final_messages)

    resume = {pending.id: {"decision": decision, "proposal_id": proposal_id}}
    async for chunk in _stream_graph_run(
        agent,
        Command(resume=resume),
        config,
        thread_id,
        build_history,
        sanitize_errors=True,
    ):
        yield chunk


def _approval_error_detail(error_id: str) -> str:
    """What a client sees when applying a decision fails. Deliberately no
    exception text (database paths, SQL, internal ids); the server log has it
    under the same reference."""
    return (
        "Your decision could not be completed because of an internal error. "
        f"Retry the same decision to finish it. (reference {error_id})"
    )


def _start_approval_run(
    proposal_id: str, decision: str, thread_id: str, user_id: int
) -> _ApprovalRun:
    """Apply a decision in a background task and register it.

    The task is independent of any HTTP connection: if the client goes away
    the run still finishes (finalizes and checkpoints), the client just stops
    receiving events. Callers must not await between their checks of
    _approval_runs/_approval_threads and this call.
    """
    run = _ApprovalRun(proposal_id=proposal_id, thread_id=thread_id)

    async def drive() -> None:
        try:
            async for chunk in _stream_approval_resume(proposal_id, decision, thread_id, user_id):
                run.events.append(chunk)
                run.changed.set()
        except Exception as exc:  # _stream_graph_run reports graph errors itself
            error_id = uuid.uuid4().hex[:12]
            logger.error(
                "approval_run_failed proposal_id=%s error_id=%s error=%s",
                proposal_id,
                error_id,
                exc,
                exc_info=True,
            )
            run.events.append(_sse_event("error", {"detail": _approval_error_detail(error_id)}))
        finally:
            run.finished = True
            run.changed.set()
            if _approval_runs.get(proposal_id) is run:
                del _approval_runs[proposal_id]
            if _approval_threads.get(thread_id) == proposal_id:
                del _approval_threads[thread_id]

    run.task = asyncio.create_task(drive())
    _approval_runs[proposal_id] = run
    _approval_threads[thread_id] = proposal_id
    return run


async def _relay_approval_events(run: _ApprovalRun) -> AsyncIterator[str]:
    """Stream a run's events to one client. Cancelling this (client
    disconnect) leaves the run itself untouched."""
    sent = 0
    while True:
        while sent < len(run.events):
            yield run.events[sent]
            sent += 1
        if run.finished:
            return
        run.changed.clear()
        if sent == len(run.events) and not run.finished:
            await run.changed.wait()


def _require_recorded_decision(proposal: dict, request: ApproveRequest) -> None:
    """A retry may only re-apply the decision that was already recorded."""
    if proposal["status"] == "decided":
        same = proposal["human_decision"] == HUMAN_DECISION_LABELS[request.decision]
    else:
        same = proposal["claimed_decision"] == request.decision
    if same and request.decision == "edit":
        # claimed_payload is recorded at claim time and kept once decided, so
        # this also holds for a decided edit being re-driven.
        same = json.loads(proposal["claimed_payload"] or "null") == request.edited_item.model_dump()
    if not same:
        raise HTTPException(
            status_code=409,
            detail=(
                "A different decision is already recorded for this proposal; "
                "only the same decision can be retried."
            ),
        )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/auth/login", response_model=SessionInfo)
def login(body: LoginRequest, request: Request, response: Response) -> SessionInfo:
    user_id = authenticate(body.username, body.password)
    if user_id is None:
        logger.warning("login_failed username=%s", body.username)
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    token, csrf_token = create_session(user_id)
    set_session_cookie(response, request, token)
    _no_store(response)
    logger.info("login_succeeded user_id=%s", user_id)
    return SessionInfo(username=body.username, csrf_token=csrf_token)


@app.post("/auth/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(csrf_protected_user),
) -> Response:
    revoke_session(user.token_hash)
    clear_session_cookie(response, request)
    response.status_code = 204
    return response


@app.get("/auth/me", response_model=SessionInfo)
def me(response: Response, user: AuthenticatedUser = Depends(current_user)) -> SessionInfo:
    _no_store(response)
    return SessionInfo(username=user.username, csrf_token=user.csrf_token)


@app.get("/audit-log", response_model=list[AuditLogEntry])
def audit_log(user: AuthenticatedUser = Depends(current_user)) -> list[AuditLogEntry]:
    entries = []
    for row in list_audit_log(user.id, limit=50):
        try:
            row["risk_reasons"] = (
                json.loads(row["risk_reasons"]) if row["risk_reasons"] else []
            )
        except (TypeError, ValueError):
            row["risk_reasons"] = []
        entries.append(AuditLogEntry(**row))
    return entries


@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest, user: AuthenticatedUser = Depends(csrf_protected_user)
) -> ChatResponse:
    settings = get_settings()

    try:
        settings.require_groq_key()
    except RuntimeError as exc:
        logger.error("chat_failed error=%s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    thread_id = _authorized_thread_id(request, user)
    lock = await _lock_thread(thread_id)
    if lock is None:
        raise HTTPException(
            status_code=409, detail="This conversation is already processing a message."
        )

    _log_user_message(request.message, len(request.history))

    try:
        reply = await _run_agent(request, thread_id, user.id)
    except Exception as exc:
        logger.error(
            "chat_failed message=%s error=%s",
            request.message,
            exc,
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Agent failed to generate a response: {exc}",
        ) from exc
    finally:
        _unlock_thread(thread_id, lock)

    _log_assistant_response(reply)
    updated_history = _build_updated_history(request, reply)

    return ChatResponse(response=reply, history=updated_history)


@app.post("/chat/stream")
async def chat_stream(
    request: ChatRequest, user: AuthenticatedUser = Depends(csrf_protected_user)
) -> StreamingResponse:
    thread_id = _authorized_thread_id(request, user)
    return StreamingResponse(
        _stream_agent_response(request, thread_id, user.id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/approve")
async def approve(
    request: ApproveRequest, user: AuthenticatedUser = Depends(csrf_protected_user)
) -> StreamingResponse:
    """Decide one proposal, at most once — or safely retry that same decision.

    A fresh decision: every check that can fail runs BEFORE the claim, and
    the claim (db.claim_proposal) lets exactly one request through.

    A retry of the recorded decision re-drives it when nothing is driving it
    any more (see the 'deciding' and 'decided' branches below). Recovery is
    based on what this process knows is running, never on elapsed time, and
    finalization stays exactly-once in the database, so a re-drive can't write
    twice and reports the outcome actually recorded.

    The decision is applied by a background task (_start_approval_run), so a
    client disconnect can't interrupt it halfway.
    """
    if request.decision == "edit" and request.edited_item is None:
        raise HTTPException(
            status_code=422,
            detail="edited_item is required when decision is 'edit'.",
        )

    proposal = get_proposal(request.proposal_id)
    if proposal is None or proposal["owner_user_id"] != user.id:
        # Same answer for "doesn't exist" and "isn't yours".
        logger.warning(
            "approve_denied proposal_id=%s user_id=%s", request.proposal_id, user.id
        )
        raise HTTPException(status_code=404, detail="Proposal not found.")

    if request.decision == "edit":
        try:
            normalize_edited_item(
                request.edited_item.model_dump(),
                proposal["proposed_city"],
                proposal["proposed_start_date"],
                proposal["proposed_end_date"],
                proposal["proposed_notes"] or "",
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if proposal["status"] not in ("pending", "deciding", "decided"):
        raise HTTPException(
            status_code=409, detail=f"This proposal is already {proposal['status']}."
        )

    try:
        get_settings().require_groq_key()
    except RuntimeError as exc:
        logger.error("approve_failed error=%s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    # Bind the decision to the action the user was shown: this exact proposal
    # must have a pending interrupt in its conversation.
    thread_id = proposal["thread_id"]
    agent = await get_agent()
    state = await agent.aget_state(_graph_config(thread_id, user.id))
    interrupt_pending = _pending_interrupt_for(state, request.proposal_id) is not None

    # ---- No awaits from here to _start_approval_run: the in-process run
    # ---- registry checks and the claim below must not interleave.
    proposal = get_proposal(request.proposal_id)  # re-read after the await
    status = proposal["status"]
    if not interrupt_pending:
        detail = (
            "This proposal is not awaiting a decision in its conversation."
            if status == "pending"
            else f"This proposal is already {status}."
        )
        raise HTTPException(status_code=409, detail=detail)
    if request.proposal_id in _approval_runs:
        raise HTTPException(
            status_code=409,
            detail="This decision is still being processed. Try again shortly.",
        )
    if thread_id in _approval_threads:
        raise HTTPException(
            status_code=409,
            detail="Another decision in this conversation is still being processed.",
        )

    payload = request.edited_item.model_dump() if request.decision == "edit" else None
    if status == "pending":
        if not claim_proposal(request.proposal_id, user.id, request.decision, payload, INSTANCE_ID):
            logger.info(
                "approve_conflict proposal_id=%s user_id=%s", request.proposal_id, user.id
            )
            raise HTTPException(
                status_code=409, detail="This proposal has already been decided."
            )
    elif status == "deciding":
        # Claimed, never finalized (finalization is atomic, so nothing was
        # written), and nothing in this process is driving it (checked
        # above). Either this process's run ended without finalizing — a
        # failed run keeps its interrupt pending — or a previous backend
        # process claimed it and is gone. Re-drive the RECORDED decision.
        _require_recorded_decision(proposal, request)
        if not reclaim_for_redrive(
            request.proposal_id, user.id, INSTANCE_ID, proposal["claim_attempt"]
        ):
            raise HTTPException(
                status_code=409,
                detail="This decision is already being recovered. Try again shortly.",
            )
        logger.warning(
            "approval_redrive proposal_id=%s previous_instance=%s attempt=%s",
            request.proposal_id,
            proposal["claim_instance"],
            proposal["claim_attempt"] + 1,
        )
    else:  # decided, but its interrupt is still pending
        # Finalization committed and then the run died before LangGraph saved
        # the checkpoint. Re-driving only lets the conversation catch up: the
        # tool finds the proposal already decided, writes nothing, and reports
        # the recorded outcome.
        _require_recorded_decision(proposal, request)
        logger.warning(
            "approval_redrive_decided proposal_id=%s previous_instance=%s",
            request.proposal_id,
            proposal["claim_instance"],
        )

    run = _start_approval_run(request.proposal_id, request.decision, thread_id, user.id)
    return StreamingResponse(
        _relay_approval_events(run),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
