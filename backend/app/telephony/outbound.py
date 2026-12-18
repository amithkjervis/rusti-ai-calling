"""Shared outbound call dispatch helper enforcing consent, DND, sandbox, and rate limits."""

from dataclasses import dataclass
import hmac
import logging

from fastapi import HTTPException, status

from app.agents import resolve_language_config
from app.config import Settings
from app.database import StoredTelerCall, get_call_store
from app.services.voice_services import VoiceConfigurationError, validate_voice_configuration
from app.telephony.active_call_registry import register_active_call_phone
from app.telephony.teler_client import TelerClient, TelerClientError
from app.telephony.teler_security import (
    build_teler_outbound_flow_url,
    create_teler_outbound_flow_token,
)

logger = logging.getLogger("rusti_calling.outbound")


@dataclass(frozen=True)
class OutboundDispatchResult:
    """Result returned when queuing an outbound call through FreJun Teler."""

    record: StoredTelerCall
    duplicate: bool


async def dispatch_outbound_call(
    *,
    settings: Settings,
    client: TelerClient,
    to_number: str,
    consent_granted: bool,
    opted_out: bool = False,
    idempotency_key: str,
    language: str = "auto",
    record: bool = False,
    trigger_source: str = "sandbox",
    context_note: str | None = None,
    enforce_sandbox_only: bool | None = None,
) -> OutboundDispatchResult:
    """Validate safeguards, reserve idempotent slot, and initiate FreJun Teler call."""
    sandbox_mode = settings.teler_sandbox_only if enforce_sandbox_only is None else enforce_sandbox_only

    if not settings.has_teler_telephony or not settings.teler_outbound_flow_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Teler calling requires TELER_API_KEY/FREJUN_API_KEY, TELER_WEBHOOK_SECRET, "
                "TELER_OUTBOUND_FLOW_SECRET, TELER_FROM_NUMBER, and TELER_PUBLIC_BASE_URL."
            ),
        )

    if sandbox_mode:
        if not settings.teler_sandbox_verified_to_number:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="TELER_SANDBOX_VERIFIED_TO_NUMBER must be configured while TELER_SANDBOX_ONLY=true.",
            )
        verified_to = settings.teler_sandbox_verified_to_number.strip()
        if not hmac.compare_digest(to_number.strip(), verified_to):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Destination number is not the explicitly verified sandbox number.",
            )

    try:
        validate_voice_configuration(settings)
    except VoiceConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    try:
        lang = resolve_language_config(language)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if opted_out:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Call blocked: recipient has opted out.",
        )

    if settings.require_explicit_consent and not consent_granted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Explicit customer consent is required before initiating an outbound call.",
        )

    call_store = get_call_store(settings.database_url)
    reservation = call_store.reserve_outbound_call(
        idempotency_key=idempotency_key,
        to_number=to_number,
        from_number=settings.teler_from_number.strip(),  # type: ignore[union-attr]
        language=lang.code,
        consent_granted=consent_granted,
        max_calls_per_day=settings.max_calls_per_number_per_day,
        cooldown_minutes=settings.call_cooldown_minutes,
        trigger_source=trigger_source,
        context_note=context_note,
        is_sandbox=sandbox_mode,
    )

    if reservation.duplicate and reservation.record is not None:
        return OutboundDispatchResult(record=reservation.record, duplicate=True)

    if reservation.limit_exceeded == "opted_out":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Call blocked: recipient is on the Do-Not-Call list.",
        )
    if reservation.limit_exceeded == "daily_limit":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Daily outbound call limit reached for this destination number.",
        )
    if reservation.limit_exceeded == "cooldown":
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Cooldown period active for this destination number.",
        )

    assert reservation.record is not None
    internal_call_id = reservation.record.internal_call_id
    register_active_call_phone(internal_call_id, to_number)

    flow_call_token = create_teler_outbound_flow_token(
        internal_call_id=internal_call_id,
        settings=settings,
    )
    flow_url = build_teler_outbound_flow_url(
        public_base_url=settings.teler_public_base_url,  # type: ignore[arg-type]
        flow_call_token=flow_call_token,
    )
    status_callback_url = f"{settings.teler_public_base_url}/api/telephony/teler/status"

    try:
        teler_resp = await client.initiate_outbound_call(
            from_number=settings.teler_from_number.strip(),  # type: ignore[union-attr]
            to_number=to_number,
            flow_url=flow_url,
            status_callback_url=status_callback_url,
            record=record,
        )
    except TelerClientError as exc:
        call_store.mark_call_failed(internal_call_id, error_message=str(exc))
        raise HTTPException(
            status_code=exc.status_code or status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    data_block = teler_resp.get("data") if isinstance(teler_resp.get("data"), dict) else {}
    call_block = teler_resp.get("call") if isinstance(teler_resp.get("call"), dict) else {}
    provider_call_id = (
        teler_resp.get("call_id")
        or teler_resp.get("id")
        or data_block.get("call_id")
        or data_block.get("id")
        or call_block.get("call_id")
        or call_block.get("id")
    )
    provider_status = str(teler_resp.get("status") or "initiated")
    updated = call_store.mark_call_initiated(
        internal_call_id,
        provider_call_id=str(provider_call_id) if provider_call_id else None,
        status=provider_status,
    )
    final_rec = updated or reservation.record
    if final_rec.provider_call_id:
        register_active_call_phone(final_rec.provider_call_id, to_number)

    logger.info(
        "Queued Teler call (trigger_source=%s, internal_call_id=%s, provider_call_id=%s, status=%s)",
        trigger_source,
        final_rec.internal_call_id,
        final_rec.provider_call_id,
        final_rec.status,
    )
    return OutboundDispatchResult(record=final_rec, duplicate=False)
