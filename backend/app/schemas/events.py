"""Schemas and validation helpers for Phase 4A.1 Rusti activity events."""

from datetime import datetime, timezone
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def parse_event_timestamp(raw: str | int | float) -> datetime:
    """Parse an ISO-8601 (tz-aware) or Unix epoch timestamp into UTC datetime."""
    if isinstance(raw, bool):
        raise ValueError("Timestamp cannot be a boolean.")

    if isinstance(raw, (int, float)):
        numeric = float(raw)
        if numeric <= 0:
            raise ValueError("Numeric timestamp must be positive.")
        if numeric >= 1_000_000_000_000:
            numeric /= 1000.0
        return datetime.fromtimestamp(numeric, tz=timezone.utc)

    if not isinstance(raw, str):
        raise ValueError("Timestamp must be an ISO-8601 string or Unix epoch number.")

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Timestamp cannot be empty.")

    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        numeric = float(cleaned)
        if numeric <= 0:
            raise ValueError("Numeric timestamp must be positive.")
        if numeric >= 1_000_000_000_000:
            numeric /= 1000.0
        return datetime.fromtimestamp(numeric, tz=timezone.utc)

    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("Timestamp must be a valid ISO-8601 datetime or Unix epoch.") from exc

    if parsed.tzinfo is None:
        raise ValueError("ISO-8601 timestamp must include a timezone offset or 'Z'.")
    return parsed.astimezone(timezone.utc)


def _pick_optional_bool(payload: dict[str, Any], keys: tuple[str, ...]) -> bool | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, bool):
            return value
    return None


class CallingPolicyPayload(BaseModel):
    """Marketplace-supplied calling policy hint (untrusted until downstream verification)."""

    model_config = ConfigDict(extra="allow")

    eligible: bool | None = None
    allowed: bool | None = None
    consentGranted: bool | None = None
    optedOut: bool | None = None
    doNotCall: bool | None = None
    reason: str | None = None

    def extract_consent_flags(self) -> tuple[bool | None, bool | None]:
        """Extract normalized (consent_granted, opted_out) signals for downstream checks."""
        raw = self.model_dump()
        consent = _pick_optional_bool(raw, ("consentGranted", "hasConsent", "consent"))
        opted_out = _pick_optional_bool(raw, ("optedOut", "doNotCall", "optOut"))
        return consent, opted_out


class ActivityEventRequest(BaseModel):
    """Validated Phase 4A activity event payload received from Rusti marketplace."""

    model_config = ConfigDict(extra="forbid")

    eventId: str = Field(..., min_length=1, max_length=128)
    eventType: str = Field(..., min_length=1, max_length=100)
    customerId: str = Field(..., min_length=1, max_length=128)
    timestamp: str | int | float
    idempotencyKey: str = Field(..., min_length=1, max_length=128)
    callingPolicy: CallingPolicyPayload
    metadata: dict[str, Any]

    @field_validator("eventId", "idempotencyKey")
    @classmethod
    def _validate_safe_identifier(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SAFE_ID_RE.fullmatch(cleaned):
            raise ValueError("Identifier contains invalid characters or whitespace.")
        return cleaned

    @field_validator("eventType")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SAFE_EVENT_TYPE_RE.fullmatch(cleaned):
            raise ValueError("eventType contains invalid characters or whitespace.")
        return cleaned

    @field_validator("customerId")
    @classmethod
    def _validate_customer_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or _CONTROL_CHAR_RE.search(cleaned):
            raise ValueError("customerId must be a non-empty printable string.")
        return cleaned

    @field_validator("timestamp")
    @classmethod
    def _validate_timestamp(cls, value: str | int | float) -> str | int | float:
        parse_event_timestamp(value)
        return value

    def normalized_timestamp_iso(self) -> str:
        """Return UTC ISO-8601 representation of the event timestamp."""
        return parse_event_timestamp(self.timestamp).isoformat()


class ActivityEventResponse(BaseModel):
    """Non-PII response returned by POST /api/events."""

    accepted: bool
    duplicate: bool
    status: str
    eventId: str
    idempotencyKey: str
    eventType: str
    callInitiated: bool = False
    policyVerified: bool = False
    consentRecorded: bool | None = None
    optedOutRecorded: bool | None = None
    receivedAt: datetime
