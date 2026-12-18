"""HMAC-SHA256 webhook verification, flow token auth, and WebSocket stream tokens for FreJun Teler."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import logging
import re
import secrets
from urllib.parse import urlencode

from fastapi import HTTPException, Request

from app.config import Settings
from app.schemas.events import parse_event_timestamp

logger = logging.getLogger("rusti_calling.teler_security")

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_TOKEN_PART_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


@dataclass(frozen=True)
class FlowAuthResult:
    """Verified non-secret authentication result for POST /api/telephony/teler/flow."""

    auth_mode: str
    call_ref: str | None = None


def _teler_header_names(request: Request) -> list[str]:
    """Return sorted Teler/signature header names (never values) for safe diagnostics."""
    return sorted(
        name.lower()
        for name in request.headers.keys()
        if name.lower().startswith(("x-teler-", "x-frejun-", "x-signature"))
    )


def _log_webhook_auth_failure(
    request: Request,
    *,
    reason: str,
    has_ts: bool,
    has_sig: bool,
    ts_parse_ok: bool | None = None,
    ts_in_window: bool | None = None,
    sig_format_ok: bool | None = None,
    sig_matched: bool | None = None,
    has_flow_call_token: bool = False,
    has_flow_token: bool = False,
) -> None:
    """Log privacy-safe diagnostics without secrets, tokens, signatures, phones, or payloads."""
    logger.warning(
        "Teler webhook auth failed (path=%s, reason=%s, has_ts=%s, has_sig=%s, "
        "ts_parse_ok=%s, ts_in_window=%s, sig_format_ok=%s, sig_matched=%s, "
        "has_flow_call_token=%s, has_flow_token=%s, query_param_names=%s, header_names=%s)",
        request.url.path,
        reason,
        has_ts,
        has_sig,
        ts_parse_ok,
        ts_in_window,
        sig_format_ok,
        sig_matched,
        has_flow_call_token,
        has_flow_token,
        sorted(request.query_params.keys()),
        _teler_header_names(request),
    )


def verify_teler_webhook_request(
    request: Request,
    *,
    raw_body: bytes,
    settings: Settings,
    now_utc: datetime | None = None,
) -> tuple[str, str]:
    """Authenticate FreJun Teler webhook using X-Teler-Timestamp and X-Teler-Signature."""
    if not settings.teler_webhook_secret:
        logger.warning(
            "Teler webhook auth failed (path=%s, reason=secret_not_configured)",
            request.url.path,
        )
        raise HTTPException(
            status_code=503,
            detail="Teler webhook verification secret is not configured.",
        )

    secret = settings.teler_webhook_secret.get_secret_value()
    raw_timestamp = (request.headers.get("x-teler-timestamp") or "").strip()
    raw_signature = (request.headers.get("x-teler-signature") or "").strip()
    has_ts = bool(raw_timestamp)
    has_sig = bool(raw_signature)

    if not has_ts or not has_sig:
        _log_webhook_auth_failure(
            request,
            reason="missing_headers",
            has_ts=has_ts,
            has_sig=has_sig,
        )
        raise HTTPException(
            status_code=401,
            detail="Missing required Teler webhook authentication headers.",
        )

    try:
        parsed_ts = parse_event_timestamp(raw_timestamp)
    except ValueError as exc:
        _log_webhook_auth_failure(
            request,
            reason="invalid_timestamp",
            has_ts=has_ts,
            has_sig=has_sig,
            ts_parse_ok=False,
        )
        raise HTTPException(status_code=401, detail="Invalid X-Teler-Timestamp header.") from exc

    reference_now = now_utc or datetime.now(timezone.utc)
    if abs((reference_now - parsed_ts).total_seconds()) > settings.teler_webhook_tolerance_secs:
        _log_webhook_auth_failure(
            request,
            reason="stale_timestamp",
            has_ts=has_ts,
            has_sig=has_sig,
            ts_parse_ok=True,
            ts_in_window=False,
        )
        raise HTTPException(status_code=401, detail="Stale Teler webhook timestamp.")

    normalized_sig = (
        raw_signature[len("sha256=") :] if raw_signature.lower().startswith("sha256=") else raw_signature
    )
    if not _HEX_64_RE.fullmatch(normalized_sig):
        _log_webhook_auth_failure(
            request,
            reason="invalid_signature_format",
            has_ts=has_ts,
            has_sig=has_sig,
            ts_parse_ok=True,
            ts_in_window=True,
            sig_format_ok=False,
        )
        raise HTTPException(status_code=401, detail="Invalid X-Teler-Signature format.")

    signed_message = f"{raw_timestamp}.".encode("utf-8") + raw_body
    expected_digest = hmac.new(
        secret.encode("utf-8"),
        signed_message,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(normalized_sig.lower(), expected_digest):
        _log_webhook_auth_failure(
            request,
            reason="signature_mismatch",
            has_ts=has_ts,
            has_sig=has_sig,
            ts_parse_ok=True,
            ts_in_window=True,
            sig_format_ok=True,
            sig_matched=False,
        )
        raise HTTPException(status_code=401, detail="Invalid Teler webhook signature.")

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()
    return raw_timestamp, payload_sha256


def create_teler_outbound_flow_token(
    *,
    internal_call_id: str,
    settings: Settings,
    now_utc: datetime | None = None,
) -> str:
    """Create a unique short-lived HMAC token bound to one outbound call."""
    if not settings.teler_outbound_flow_secret:
        raise RuntimeError("TELER_OUTBOUND_FLOW_SECRET is required to sign outbound flow URLs.")
    cleaned_ref = internal_call_id.strip()
    if not _SAFE_TOKEN_PART_RE.fullmatch(cleaned_ref):
        raise ValueError("Invalid internal_call_id for outbound flow token.")

    ts = str(int((now_utc or datetime.now(timezone.utc)).timestamp()))
    nonce = secrets.token_urlsafe(12)
    msg = f"flow:{cleaned_ref}:{ts}:{nonce}".encode("utf-8")
    sig = hmac.new(
        settings.teler_outbound_flow_secret.get_secret_value().encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()
    return f"{ts}.{cleaned_ref}.{nonce}.{sig}"


def verify_teler_outbound_flow_token(
    *,
    token: str,
    settings: Settings,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None, str]:
    """Verify a unique short-lived outbound flow_call_token in constant time."""
    if not settings.teler_outbound_flow_secret:
        return False, None, "outbound_flow_secret_not_configured"
    parts = token.strip().split(".")
    if len(parts) != 4:
        return False, None, "invalid_flow_call_token_format"

    ts_part, call_ref, nonce, sig_part = parts
    if (
        not ts_part.isdigit()
        or not _SAFE_TOKEN_PART_RE.fullmatch(call_ref)
        or not _SAFE_TOKEN_PART_RE.fullmatch(nonce)
        or not _HEX_64_RE.fullmatch(sig_part)
    ):
        return False, None, "invalid_flow_call_token_format"

    ts_int = int(ts_part)
    now_ts = int((now_utc or datetime.now(timezone.utc)).timestamp())
    if abs(now_ts - ts_int) > settings.teler_flow_token_ttl_secs:
        return False, None, "expired_flow_call_token"

    expected = hmac.new(
        settings.teler_outbound_flow_secret.get_secret_value().encode("utf-8"),
        f"flow:{call_ref}:{ts_part}:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_part.lower(), expected):
        return False, None, "flow_call_token_mismatch"
    return True, call_ref, "ok"


def build_teler_outbound_flow_url(
    *,
    public_base_url: str,
    flow_call_token: str,
) -> str:
    """Build outbound flow_url embedding a unique per-call flow_call_token in the path."""
    base = public_base_url.strip().rstrip("/")
    cleaned_tok = flow_call_token.strip()
    return f"{base}/api/telephony/teler/flow/c/{cleaned_tok}"


def _constant_time_token_match(provided: str, expected: str) -> bool:
    provided_digest = hashlib.sha256(provided.encode("utf-8")).digest()
    expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(provided_digest, expected_digest)


def verify_teler_flow_request(
    request: Request,
    *,
    raw_body: bytes,
    settings: Settings,
    path_flow_call_token: str | None = None,
    now_utc: datetime | None = None,
) -> FlowAuthResult:
    """Authenticate POST /api/telephony/teler/flow via HMAC headers, per-call token, or static token."""
    has_ts = bool((request.headers.get("x-teler-timestamp") or "").strip())
    has_sig = bool((request.headers.get("x-teler-signature") or "").strip())

    flow_call_token = (
        (path_flow_call_token or "").strip()
        or (request.query_params.get("flow_call_token") or "").strip()
    )
    flow_token = (request.query_params.get("flow_token") or "").strip()

    if flow_call_token:
        if not settings.teler_outbound_flow_secret:
            raise HTTPException(
                status_code=503,
                detail="Outbound Teler flow token authentication is not configured.",
            )
        valid, call_ref, reason = verify_teler_outbound_flow_token(
            token=flow_call_token,
            settings=settings,
            now_utc=now_utc,
        )
        if not valid:
            _log_webhook_auth_failure(
                request,
                reason=reason,
                has_ts=has_ts,
                has_sig=has_sig,
                has_flow_call_token=True,
                has_flow_token=bool(flow_token),
            )
            raise HTTPException(status_code=401, detail="Invalid or expired outbound flow token.")
        if has_ts or has_sig:
            try:
                verify_teler_webhook_request(
                    request,
                    raw_body=raw_body,
                    settings=settings,
                    now_utc=now_utc,
                )
            except HTTPException:
                logger.info(
                    "Outbound flow_call_token verified (call_ref=%s); continuing despite non-matching X-Teler-Signature (body_len=%s, content_type=%s)",
                    call_ref,
                    len(raw_body),
                    (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower() or "none",
                )
        return FlowAuthResult(auth_mode="outbound_call_token", call_ref=call_ref)

    # If any HMAC webhook headers are supplied on static/bare /flow, enforce strict HMAC without fallback.
    if has_ts or has_sig:
        verify_teler_webhook_request(
            request,
            raw_body=raw_body,
            settings=settings,
            now_utc=now_utc,
        )
        return FlowAuthResult(auth_mode="hmac_webhook", call_ref=None)

    if flow_token:
        if not settings.teler_flow_token:
            raise HTTPException(
                status_code=503,
                detail="Incoming Teler flow token authentication is not configured.",
            )
        if not _constant_time_token_match(flow_token, settings.teler_flow_token.get_secret_value()):
            _log_webhook_auth_failure(
                request,
                reason="invalid_static_flow_token",
                has_ts=False,
                has_sig=False,
                has_flow_call_token=False,
                has_flow_token=True,
            )
            raise HTTPException(status_code=401, detail="Invalid Teler flow token.")
        return FlowAuthResult(auth_mode="static_flow_token", call_ref=None)

    if not settings.teler_outbound_flow_secret and not settings.teler_flow_token and not settings.teler_webhook_secret:
        raise HTTPException(
            status_code=503,
            detail="Teler flow authentication is not configured.",
        )

    _log_webhook_auth_failure(
        request,
        reason="missing_flow_auth",
        has_ts=False,
        has_sig=False,
        has_flow_call_token=False,
        has_flow_token=False,
    )
    raise HTTPException(status_code=401, detail="Missing Teler flow authentication credentials.")


def create_teler_ws_token(
    *,
    call_id: str,
    language_code: str,
    settings: Settings,
    now_utc: datetime | None = None,
) -> str:
    """Create a short-lived HMAC-signed stream token for WSS /api/telephony/teler/ws."""
    if not settings.teler_webhook_secret:
        raise RuntimeError("TELER_WEBHOOK_SECRET is required to sign WebSocket stream URLs.")

    ts = str(int((now_utc or datetime.now(timezone.utc)).timestamp()))
    msg = f"{call_id}:{language_code}:{ts}".encode("utf-8")
    sig = hmac.new(
        settings.teler_webhook_secret.get_secret_value().encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()
    return f"{ts}.{sig}"


def verify_teler_ws_token(
    *,
    call_id: str,
    language_code: str,
    token: str,
    settings: Settings,
    now_utc: datetime | None = None,
) -> bool:
    """Verify a short-lived WebSocket stream token in constant time."""
    if not settings.teler_webhook_secret or not call_id or not token or "." not in token:
        return False

    ts_part, sig_part = token.split(".", 1)
    if not ts_part.isdigit() or not _HEX_64_RE.fullmatch(sig_part):
        return False

    ts_int = int(ts_part)
    now_ts = int((now_utc or datetime.now(timezone.utc)).timestamp())
    if abs(now_ts - ts_int) > settings.teler_webhook_tolerance_secs:
        return False

    expected = hmac.new(
        settings.teler_webhook_secret.get_secret_value().encode("utf-8"),
        f"{call_id}:{language_code}:{ts_part}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig_part.lower(), expected)


def build_teler_ws_url(
    *,
    public_base_url: str,
    call_id: str,
    language_code: str,
    token: str,
) -> str:
    """Convert TELER_PUBLIC_BASE_URL into a signed wss:// (or ws://) media stream URL."""
    base = public_base_url.strip().rstrip("/")
    if base.startswith("https://"):
        ws_origin = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_origin = "ws://" + base[len("http://") :]
    else:
        raise ValueError("TELER_PUBLIC_BASE_URL must start with https:// or http://.")

    query = urlencode({"call_id": call_id, "lang": language_code, "token": token})
    return f"{ws_origin}/api/telephony/teler/ws?{query}"
