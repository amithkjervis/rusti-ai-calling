"""Pydantic schemas for the protected Admin Monitoring & Scheduling Dashboard API."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.teler import E164_PHONE_RE


class AdminOverviewResponse(BaseModel):
    """Aggregate call, schedule, event, and readiness summary for /dashboard."""

    total_calls: int
    completed_calls: int
    failed_calls: int
    active_calls: int
    scheduled_pending: int
    opt_outs: int
    active_alerts: int = 0
    total_events: int
    sandbox_only: bool
    teler_ready: bool
    marketplace_ready: bool
    scheduler_enabled: bool
    allowed_calling_hours_ist: str


class AdminCallRecordSchema(BaseModel):
    """Privacy-safe outbound/inbound call summary for the admin dashboard."""

    internal_call_id: str
    provider_call_id: str | None = None
    stream_id: str | None = None
    to_number_masked: str
    language: str
    status: str
    trigger_source: str
    context_note: str | None = None
    summary_text: str | None = None
    duration_secs: int | None = None
    error_message: str | None = None
    is_sandbox: bool
    created_at: datetime
    updated_at: datetime


class AdminCallListResponse(BaseModel):
    """Paginated list of call records."""

    calls: list[AdminCallRecordSchema]
    total: int
    limit: int
    offset: int


class AdminScheduledCallCreateRequest(BaseModel):
    """Create either an immediate manual call or a future scheduled call."""

    model_config = ConfigDict(extra="forbid")

    to_number: str = Field(..., min_length=8, max_length=16)
    customer_name: str | None = Field(default=None, max_length=80)
    language: str = Field(default="auto", min_length=2, max_length=16)
    context_note: str | None = Field(default=None, max_length=500)
    consent_granted: bool
    call_now: bool = False
    scheduled_for: datetime | None = None
    record: bool = False

    @field_validator("to_number")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not E164_PHONE_RE.fullmatch(cleaned):
            raise ValueError("to_number must be a valid E.164 phone number (e.g. +919876543210).")
        return cleaned

    @model_validator(mode="after")
    def _validate_timing(self) -> "AdminScheduledCallCreateRequest":
        if not self.call_now and self.scheduled_for is None:
            raise ValueError("scheduled_for is required unless call_now is true.")
        if self.scheduled_for is not None:
            if self.scheduled_for.tzinfo is None:
                self.scheduled_for = self.scheduled_for.replace(tzinfo=timezone.utc)
            else:
                self.scheduled_for = self.scheduled_for.astimezone(timezone.utc)
        return self


class AdminScheduledCallSchema(BaseModel):
    """Privacy-safe scheduled call job representation."""

    job_id: str
    to_number_masked: str
    customer_name: str | None = None
    language: str
    scheduled_for: datetime
    trigger_source: str
    context_note: str | None = None
    consent_granted: bool
    is_sandbox: bool
    status: str
    linked_internal_call_id: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class AdminScheduledCallCreateResponse(BaseModel):
    """Response for manual immediate or scheduled call submission."""

    mode: Literal["immediate", "scheduled"]
    scheduled_call: AdminScheduledCallSchema | None = None
    dispatched_call: AdminCallRecordSchema | None = None


class AdminScheduledCallListResponse(BaseModel):
    """Paginated list of scheduled call jobs."""

    scheduled_calls: list[AdminScheduledCallSchema]
    total: int
    limit: int
    offset: int


class AdminActivityEventSchema(BaseModel):
    """Sanitized activity event entry from /api/events."""

    event_id: str
    idempotency_key: str
    event_type: str
    customer_id: str
    event_timestamp: str
    received_at: str
    status: str
    call_initiated: bool
    policy_verified: bool
    consent_granted: bool | None = None
    opted_out: bool | None = None
    metadata_json: str


class AdminActivityEventListResponse(BaseModel):
    """Paginated list of received Rusti marketplace activity events."""

    events: list[AdminActivityEventSchema]
    total: int
    limit: int
    offset: int


class AdminOptOutCreateRequest(BaseModel):
    """Add a customer phone number to the Do-Not-Call list."""

    model_config = ConfigDict(extra="forbid")

    phone_number: str = Field(..., min_length=8, max_length=16)
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("phone_number")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not E164_PHONE_RE.fullmatch(cleaned):
            raise ValueError("phone_number must be a valid E.164 phone number (e.g. +919876543210).")
        return cleaned


class AdminOptOutSchema(BaseModel):
    """Privacy-safe Do-Not-Call entry."""

    phone_sha256: str
    phone_masked: str
    reason: str | None = None
    created_at: datetime


class AdminOptOutListResponse(BaseModel):
    """List of Do-Not-Call entries."""

    opt_outs: list[AdminOptOutSchema]
    total: int


class AdminDealAlertCreateRequest(BaseModel):
    """Create a manual Price Drop & Match Deal Alert for a consented buyer."""

    model_config = ConfigDict(extra="forbid")

    to_number: str = Field(..., min_length=8, max_length=16)
    query: str = Field(..., min_length=1, max_length=200)
    customer_name: str | None = Field(default=None, max_length=80)
    language: str = Field(default="auto", min_length=2, max_length=16)
    category_slug: str | None = Field(default=None, max_length=80)
    location: str | None = Field(default=None, max_length=120)
    max_price: float | None = Field(default=None, gt=0)

    @field_validator("to_number")
    @classmethod
    def _validate_alert_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not E164_PHONE_RE.fullmatch(cleaned):
            raise ValueError("to_number must be a valid E.164 phone number (e.g. +919876543210).")
        return cleaned


class AdminDealAlertSchema(BaseModel):
    """Privacy-safe Deal Alert record (masked destination number only)."""

    alert_id: str
    to_number_masked: str
    to_number_sha256: str
    customer_name: str | None = None
    language: str
    query: str
    category_slug: str | None = None
    location: str | None = None
    max_price: float | None = None
    status: str
    trigger_count: int
    matched_product_id: str | None = None
    matched_product_title: str | None = None
    matched_price: float | None = None
    matched_job_id: str | None = None
    last_triggered_at: datetime | None = None
    source: str
    created_at: datetime
    updated_at: datetime


class AdminDealAlertListResponse(BaseModel):
    """Paginated list of Price Drop & Match Deal Alerts."""

    alerts: list[AdminDealAlertSchema]
    total: int
    limit: int
    offset: int
