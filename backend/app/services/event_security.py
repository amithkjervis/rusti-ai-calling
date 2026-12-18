"""Constant-time authentication and HMAC-SHA256 verification for Phase 4A.1 events."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import re

from fastapi import HTTPException, Request

from app.config import Settings
from app.schemas.events import parse_event_timestamp

_SIG_HEX_RE = re.compile(r"^sha256=[0-9a-fA-F]{64}$")
_SAFE_HEADER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True)
class AuthenticatedEventHeaders:
    """Verified non-secret metadata extracted from incoming event headers."""

    event_id: str
    idempotency_key: str
    timestamp_raw: str
    timestamp_utc: datetime
    payload_sha256: str


def _constant_time_secret_match(provided: str, expected: str) -> bool:
    """Compare two secrets in constant time regardless of string length."""
    provided_digest = hashlib.sha256(provided.encode("utf-8")).digest()
    expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(provided_digest, expected_digest)


def verify_calling_event_request(
    request: Request,
    *,
    raw_body: bytes,
    settings: Settings,
    now_utc: datetime | None = None,
) -> AuthenticatedEventHeaders:
    """Authenticate POST /api/events using API key, timestamp freshness, and HMAC-SHA256."""
    if not settings.has_calling_event_auth:
        raise HTTPException(
            status_code=503,
            detail="Calling event receiver authentication is not configured.",
        )

    expected_api_key = settings.calling_event_api_key.get_secret_value()  # type: ignore[union-attr]
    signing_secret_obj = settings.resolved_calling_event_hmac_secret
    if signing_secret_obj is None:
        raise HTTPException(
            status_code=503,
            detail="Calling event signing key is not configured.",
        )
    signing_secret = signing_secret_obj.get_secret_value()

    api_key = (request.headers.get("x-calling-api-key") or "").strip()
    raw_timestamp = (request.headers.get("x-calling-timestamp") or "").strip()
    signature = (request.headers.get("x-calling-signature") or "").strip()
    event_id = (request.headers.get("x-event-id") or "").strip()
    idempotency_key = (request.headers.get("x-idempotency-key") or "").strip()

    for header_name, value in (
        ("x-calling-api-key", api_key),
        ("x-calling-timestamp", raw_timestamp),
        ("x-calling-signature", signature),
        ("x-event-id", event_id),
        ("x-idempotency-key", idempotency_key),
    ):
        if not value:
            raise HTTPException(
                status_code=401,
                detail=f"Missing required header: {header_name}.",
            )

    if not _constant_time_secret_match(api_key, expected_api_key):
        raise HTTPException(status_code=401, detail="Invalid calling API key.")

    if not _SAFE_HEADER_ID_RE.fullmatch(event_id) or not _SAFE_HEADER_ID_RE.fullmatch(idempotency_key):
        raise HTTPException(
            status_code=400,
            detail="Invalid x-event-id or x-idempotency-key header format.",
        )

    try:
        parsed_ts = parse_event_timestamp(raw_timestamp)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid x-calling-timestamp: {exc}") from exc

    reference_now = now_utc or datetime.now(timezone.utc)
    skew_seconds = abs((reference_now - parsed_ts).total_seconds())
    if skew_seconds > settings.calling_event_timestamp_tolerance_secs:
        raise HTTPException(
            status_code=401,
            detail="Stale or out-of-window calling event timestamp.",
        )

    if not _SIG_HEX_RE.fullmatch(signature):
        raise HTTPException(status_code=401, detail="Invalid calling event signature format.")

    signed_message = f"{raw_timestamp}.".encode("utf-8") + raw_body
    expected_digest = hmac.new(
        signing_secret.encode("utf-8"),
        signed_message,
        hashlib.sha256,
    ).hexdigest()
    expected_signature = f"sha256={expected_digest}"

    if not hmac.compare_digest(signature.lower(), expected_signature):
        raise HTTPException(status_code=401, detail="Invalid calling event signature.")

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()
    return AuthenticatedEventHeaders(
        event_id=event_id,
        idempotency_key=idempotency_key,
        timestamp_raw=raw_timestamp,
        timestamp_utc=parsed_ts,
        payload_sha256=payload_sha256,
    )
