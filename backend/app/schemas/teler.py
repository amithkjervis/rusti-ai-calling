"""Pydantic schemas for FreJun Teler flow, status webhook, and sandbox outbound calls."""

from datetime import datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.events import parse_event_timestamp

E164_PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")
SAFE_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class TelerFlowRequest(BaseModel):
    """Inbound payload posted by FreJun Teler to flow_url when a call connects."""

    model_config = ConfigDict(extra="allow")

    call_id: str | None = None
    account_id: str | None = None
    voice_app_id: str | None = None
    call_app_id: str | None = None
    from_number: str | None = None
    to_number: str | None = None
    direction: str | None = None
    data: dict[str, Any] | None = None

    def resolved_call_id(self) -> str | None:
        """Return call_id from top-level payload or nested data envelope."""
        candidate = self.call_id or (
            self.data.get("call_id") if isinstance(self.data, dict) else None
        )
        return str(candidate).strip() if isinstance(candidate, str) and candidate.strip() else None

    def resolved_app_id(self) -> str | None:
        """Return Voice App ID from voice_app_id or legacy call_app_id."""
        data_app = (
            self.data.get("voice_app_id") or self.data.get("call_app_id")
            if isinstance(self.data, dict)
            else None
        )
        candidate = self.voice_app_id or self.call_app_id or data_app
        return str(candidate).strip() if isinstance(candidate, str) and candidate.strip() else None


class TelerStreamFlowResponse(BaseModel):
    """Documented Teler stream flow instruction JSON."""

    action: Literal["stream"] = "stream"
    ws_url: str
    chunk_size: int = Field(ge=20, le=2000)
    sample_rate: Literal["8k", "16k"]


class TelerStatusWebhookPayload(BaseModel):
    """Inbound payload posted by FreJun Teler to status_callback_url."""

    model_config = ConfigDict(extra="allow")

    call_id: str | None = Field(default=None, max_length=128)
    status: str | None = Field(default=None, max_length=64)
    type: str | None = Field(default=None, max_length=64)
    event: str | None = Field(default=None, max_length=64)
    event_type: str | None = Field(default=None, max_length=64)
    event_id: str | None = Field(default=None, max_length=128)
    id: str | None = Field(default=None, max_length=128)
    voice_app_id: str | None = Field(default=None, max_length=128)
    call_app_id: str | None = Field(default=None, max_length=128)
    duration: int | float | None = Field(default=None, ge=0)
    duration_seconds: int | float | None = Field(default=None, ge=0)
    occurred_at: str | int | float | None = None
    timestamp: str | int | float | None = None
    data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_envelope(self) -> "TelerStatusWebhookPayload":
        if not self.resolved_call_id():
            raise ValueError("call_id is required in top-level payload or data envelope.")
        occurred = self.resolved_occurred_at()
        if occurred is not None:
            parse_event_timestamp(occurred)
        return self

    def resolved_call_id(self) -> str:
        """Extract call_id from top-level payload or nested data dict."""
        data_call_id = self.data.get("call_id") if isinstance(self.data, dict) else None
        candidate = self.call_id or data_call_id
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        return ""

    def resolved_status(self) -> str:
        """Extract normalized lifecycle status from top-level or nested data envelope."""
        data_status = (
            self.data.get("status")
            or self.data.get("call_status")
            or self.data.get("event")
            or self.data.get("event_type")
            or self.data.get("type")
            if isinstance(self.data, dict)
            else None
        )
        candidate = (
            self.status
            or data_status
            or self.type
            or self.event
            or self.event_type
            or "unknown"
        )
        normalized = str(candidate).strip().lower()
        return normalized or "unknown"

    def resolved_duration_secs(self) -> int | None:
        """Extract non-negative call duration from duration_seconds or legacy duration."""
        data_dur = (
            self.data.get("duration_seconds")
            if isinstance(self.data, dict) and self.data.get("duration_seconds") is not None
            else (self.data.get("duration") if isinstance(self.data, dict) else None)
        )
        for raw in (self.duration_seconds, data_dur, self.duration):
            if raw is not None and not isinstance(raw, bool):
                val = int(raw)
                if val >= 0:
                    return val
        return None

    def resolved_event_id(self) -> str | None:
        """Extract webhook event identifier from event_id, id, or nested data envelope."""
        data_id = (
            self.data.get("event_id") or self.data.get("id")
            if isinstance(self.data, dict)
            else None
        )
        for raw in (self.event_id, self.id, data_id):
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def resolved_occurred_at(self) -> str | int | float | None:
        """Extract event occurrence timestamp from occurred_at, timestamp, or data."""
        data_ts = (
            self.data.get("occurred_at") or self.data.get("timestamp")
            if isinstance(self.data, dict)
            else None
        )
        for raw in (self.occurred_at, self.timestamp, data_ts):
            if raw is not None:
                return raw
        return None

    def resolved_app_id(self) -> str | None:
        """Extract Voice App ID from voice_app_id or call_app_id (top-level or nested)."""
        data_app = (
            self.data.get("voice_app_id") or self.data.get("call_app_id")
            if isinstance(self.data, dict)
            else None
        )
        for raw in (self.voice_app_id, self.call_app_id, data_app):
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None


class TelerStatusWebhookResponse(BaseModel):
    """Non-PII acknowledgement returned to FreJun Teler status callbacks."""

    received: bool = True
    duplicate: bool = False
    call_id: str
    status: str


class SandboxOutboundCallRequest(BaseModel):
    """Guarded sandbox-only outbound test call request."""

    model_config = ConfigDict(extra="forbid")

    to_number: str = Field(..., min_length=8, max_length=16)
    consent_granted: bool
    opted_out: bool = False
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    language: str = Field(default="auto", min_length=2, max_length=16)
    record: bool = False

    @field_validator("to_number")
    @classmethod
    def _validate_e164(cls, value: str) -> str:
        cleaned = value.strip()
        if not E164_PHONE_RE.fullmatch(cleaned):
            raise ValueError("to_number must be a valid E.164 phone number (e.g. +919876543210).")
        return cleaned

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency(cls, value: str) -> str:
        cleaned = value.strip()
        if not SAFE_IDEMPOTENCY_RE.fullmatch(cleaned):
            raise ValueError("idempotency_key contains invalid characters or whitespace.")
        return cleaned


class SandboxOutboundCallResponse(BaseModel):
    """Non-secret response returned by POST /api/telephony/teler/sandbox-call."""

    accepted: bool
    duplicate: bool
    internal_call_id: str
    provider_call_id: str | None = None
    voice_app_id: str | None = None
    idempotency_key: str
    to_number_masked: str
    status: str
    language: str
    created_at: datetime
