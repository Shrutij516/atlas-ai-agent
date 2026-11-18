from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str = Field(..., description="Message role: 'user' or 'assistant'")
    content: str = Field(..., min_length=1)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="The user's latest message")
    history: list[ChatMessage] = Field(
        default_factory=list,
        description="Prior conversation turns",
    )
    conversation_id: str | None = Field(
        default=None,
        description=(
            "Client-generated id, stable for the lifetime of one conversation "
            "(e.g. crypto.randomUUID() created once per page load/chat "
            "session). Used as the LangGraph checkpointer's thread_id so an "
            "interrupted itinerary proposal can be resumed via /approve, and "
            "so a pending proposal is visible across turns in the same "
            "conversation. If omitted, a random one-off id is used instead — "
            "fine for a single turn, but a later /approve call has no stable "
            "id to reference."
        ),
    )


class ChatResponse(BaseModel):
    response: str
    history: list[ChatMessage]


class ItineraryItemPayload(BaseModel):
    city: str
    start_date: str
    end_date: str
    notes: str = ""


class RiskAssessment(BaseModel):
    level: Literal["low", "medium", "high"]
    reasons: list[str]


class PendingApproval(BaseModel):
    thread_id: str
    proposal_id: str
    proposed_item: ItineraryItemPayload
    risk: RiskAssessment
    context_note: str


class ApproveRequest(BaseModel):
    proposal_id: str = Field(
        ...,
        min_length=1,
        description=(
            "The proposal_id from the pending_approval event. Identifies the "
            "exact proposal being decided; its conversation is looked up "
            "server-side and must belong to the signed-in user."
        ),
    )
    decision: Literal["approve", "edit", "reject"]
    edited_item: ItineraryItemPayload | None = Field(
        default=None,
        description="Required when decision is 'edit'; the corrected item to save instead.",
    )


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class SessionInfo(BaseModel):
    username: str
    csrf_token: str


class AuditLogEntry(BaseModel):
    id: int
    proposal_id: str | None = None
    status: str
    thread_id: str
    proposed_city: str
    proposed_start_date: str
    proposed_end_date: str
    proposed_notes: str | None = ""
    risk_level: str
    risk_reasons: list[str]
    context_note: str | None = ""
    human_decision: str | None = None
    final_city: str | None = None
    final_start_date: str | None = None
    final_end_date: str | None = None
    final_notes: str | None = None
    proposed_at: str
    decided_at: str | None = None
