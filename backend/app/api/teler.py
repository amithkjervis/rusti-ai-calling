"""FreJun Teler sandbox outbound calling, flow, status webhook, and WSS audio routes."""

import asyncio
import hmac
import json
import logging
from typing import Any
from urllib.parse import parse_qs
import uuid

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    status,
)
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pydantic import ValidationError

from app.agents import DEFAULT_LANGUAGE_CODE, resolve_language_config
from app.config import Settings, get_settings
from app.database import get_call_store
from app.pipeline import run_telephony_voice_bot
from app.schemas import (
    SandboxOutboundCallRequest,
    SandboxOutboundCallResponse,
    TelerFlowRequest,
    TelerStatusWebhookPayload,
    TelerStatusWebhookResponse,
    TelerStreamFlowResponse,
)
from app.schemas.teler import E164_PHONE_RE
from app.services import VoiceConfigurationError, validate_voice_configuration
from app.telephony import (
    TelerClient,
    TelerClientError,
    TelerFrameSerializer,
    build_teler_ws_url,
    create_teler_ws_token,
    dispatch_outbound_call,
    verify_teler_flow_request,
    verify_teler_webhook_request,
    verify_teler_ws_token,
)
from app.telephony.active_call_registry import (
    clear_active_call_phone,
    get_active_call_phone,
    register_active_call_phone,
)

logger = logging.getLogger("rusti_calling.teler")

router = APIRouter(prefix="/api/telephony/teler", tags=["Telephony (FreJun Teler)"])


def _validate_app_association(incoming_app_id: str | None, settings: Settings) -> None:
    """Reject incoming payloads explicitly tagged with a different Voice App ID."""
    if not settings.teler_app_id or not incoming_app_id:
        return
    if not hmac.compare_digest(incoming_app_id.strip(), settings.teler_app_id.strip()):
        logger.warning(
            "Teler webhook rejected due to voice_app_id mismatch (incoming=%s, expected=%s)",
            incoming_app_id.strip(),
            settings.teler_app_id.strip(),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Incoming webhook does not match configured TELER_APP_ID.",
        )


def _parse_webhook_json_or_form(
    request: Request,
    raw_body: bytes,
    *,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Decode webhook JSON (or form-encoded fallback), logging safe diagnostics on 400."""
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if not raw_body:
        if allow_empty:
            return {}
        logger.warning(
            "Teler webhook rejected empty body (path=%s, content_type=%s)",
            request.url.path,
            content_type or "none",
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty request body in Teler webhook.",
        )

    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        logger.warning(
            "Teler webhook rejected invalid UTF-8 body (path=%s, content_type=%s, body_len=%s)",
            request.url.path,
            content_type or "none",
            len(raw_body),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid UTF-8 encoding in Teler webhook body.",
        ) from exc

    if content_type == "application/x-www-form-urlencoded":
        parsed_form = parse_qs(text, keep_blank_values=False)
        return {k: v[0] for k, v in parsed_form.items() if v}

    try:
        decoded = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning(
            "Teler webhook rejected malformed JSON (path=%s, content_type=%s, body_len=%s)",
            request.url.path,
            content_type or "none",
            len(raw_body),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON in Teler webhook.",
        ) from exc

    if not isinstance(decoded, dict):
        logger.warning(
            "Teler webhook rejected non-object JSON (path=%s, json_type=%s)",
            request.url.path,
            type(decoded).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Teler webhook payload must be a JSON object.",
        )
    return decoded


def get_teler_client(settings: Settings = Depends(get_settings)) -> TelerClient:
    """Dependency returning configured TelerClient (overridable in tests)."""
    try:
        return TelerClient.from_settings(settings)
    except TelerClientError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


async def _handle_teler_flow_request(
    request: Request,
    *,
    settings: Settings,
    path_flow_call_token: str | None = None,
) -> TelerStreamFlowResponse:
    """Authenticate Teler flow webhook and return bidirectional WSS stream instructions."""
    raw_body = await request.body()
    flow_auth = verify_teler_flow_request(
        request,
        raw_body=raw_body,
        settings=settings,
        path_flow_call_token=path_flow_call_token,
    )

    if not settings.teler_public_base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TELER_PUBLIC_BASE_URL is not configured.",
        )

    decoded = _parse_webhook_json_or_form(request, raw_body, allow_empty=True)

    try:
        flow_payload = TelerFlowRequest.model_validate(decoded)
    except ValidationError as exc:
        logger.warning("Teler flow payload schema rejected (path=%s)", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid Teler flow request payload.",
        ) from exc

    _validate_app_association(flow_payload.resolved_app_id(), settings)

    call_id = flow_payload.resolved_call_id() or f"teler_{uuid.uuid4()}"
    call_store = get_call_store(settings.database_url)
    existing_call = call_store.get_call_by_provider_id(call_id)
    if existing_call is None and flow_auth.call_ref:
        existing_call = call_store.get_call_by_internal_id(flow_auth.call_ref)
    language_code = existing_call.language if existing_call is not None else DEFAULT_LANGUAGE_CODE

    known_phone = get_active_call_phone(flow_auth.call_ref, call_id)
    if known_phone is None:
        raw_to = (flow_payload.to_number or "").strip()
        raw_from = (flow_payload.from_number or "").strip()
        configured_from = (settings.teler_from_number or "").strip()
        if raw_to and E164_PHONE_RE.fullmatch(raw_to) and raw_to != configured_from:
            known_phone = raw_to
        elif raw_from and E164_PHONE_RE.fullmatch(raw_from) and raw_from != configured_from:
            known_phone = raw_from
    if known_phone:
        register_active_call_phone(call_id, known_phone)

    call_store.record_flow_requested(
        provider_call_id=call_id,
        from_number=(flow_payload.from_number or settings.teler_from_number or "unknown"),
        to_number=(flow_payload.to_number or ""),
        language=language_code,
        internal_call_id=flow_auth.call_ref,
    )

    ws_token = create_teler_ws_token(
        call_id=call_id,
        language_code=language_code,
        settings=settings,
    )
    ws_url = build_teler_ws_url(
        public_base_url=settings.teler_public_base_url,
        call_id=call_id,
        language_code=language_code,
        token=ws_token,
    )
    sample_rate_label = "16k" if settings.teler_stream_sample_rate == 16000 else "8k"

    logger.info(
        "Issued Teler stream flow (call_id=%s, auth_mode=%s, sample_rate=%s, chunk_size=%s)",
        call_id,
        flow_auth.auth_mode,
        sample_rate_label,
        settings.teler_chunk_size_ms,
    )
    return TelerStreamFlowResponse(
        action="stream",
        ws_url=ws_url,
        chunk_size=settings.teler_chunk_size_ms,
        sample_rate=sample_rate_label,
    )


@router.post(
    "/flow",
    response_model=TelerStreamFlowResponse,
    summary="FreJun Teler call flow webhook",
)
async def teler_flow_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> TelerStreamFlowResponse:
    """Authenticate Teler flow webhook via HMAC, ?flow_token=, or ?flow_call_token=."""
    return await _handle_teler_flow_request(request, settings=settings)


@router.post(
    "/flow/c/{flow_call_token}",
    response_model=TelerStreamFlowResponse,
    summary="FreJun Teler per-call outbound flow webhook",
)
async def teler_outbound_flow_webhook(
    flow_call_token: str,
    request: Request,
    settings: Settings = Depends(get_settings),
) -> TelerStreamFlowResponse:
    """Authenticate outbound Teler flow webhook with per-call token in the URL path."""
    return await _handle_teler_flow_request(
        request,
        settings=settings,
        path_flow_call_token=flow_call_token,
    )


@router.post(
    "/status",
    response_model=TelerStatusWebhookResponse,
    summary="FreJun Teler call-status webhook",
)
async def teler_status_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> TelerStatusWebhookResponse:
    """Authenticate Teler status callback and persist call lifecycle updates idempotently."""
    raw_body = await request.body()
    _, payload_sha256 = verify_teler_webhook_request(request, raw_body=raw_body, settings=settings)

    decoded = _parse_webhook_json_or_form(request, raw_body, allow_empty=False)

    try:
        payload = TelerStatusWebhookPayload.model_validate(decoded)
    except ValidationError as exc:
        logger.warning("Teler status payload schema rejected (path=%s)", request.url.path)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid Teler status webhook payload.",
        ) from exc

    _validate_app_association(payload.resolved_app_id(), settings)

    resolved_call_id = payload.resolved_call_id()
    resolved_status = payload.resolved_status()
    resolved_duration = payload.resolved_duration_secs()
    resolved_event_id = payload.resolved_event_id()
    event_key = (
        resolved_event_id
        if resolved_event_id
        else f"{resolved_call_id}:{resolved_status}:{payload_sha256[:16]}"
    )

    call_store = get_call_store(settings.database_url)
    result = call_store.record_status_webhook(
        provider_call_id=resolved_call_id,
        event_key=event_key,
        status=resolved_status,
        duration_secs=resolved_duration,
        payload_sha256=payload_sha256,
    )

    logger.info(
        "Processed Teler status webhook (call_id=%s, status=%s, duplicate=%s)",
        resolved_call_id,
        resolved_status,
        result.duplicate,
    )
    return TelerStatusWebhookResponse(
        received=True,
        duplicate=result.duplicate,
        call_id=resolved_call_id,
        status=resolved_status,
    )


@router.websocket("/ws")
async def teler_media_websocket(
    websocket: WebSocket,
    call_id: str = Query(default=""),
    lang: str = Query(default=DEFAULT_LANGUAGE_CODE),
    token: str = Query(default=""),
    settings: Settings = Depends(get_settings),
) -> None:
    """Bidirectional audio WebSocket bridge between FreJun Teler and Pipecat pipeline."""
    if not verify_teler_ws_token(
        call_id=call_id,
        language_code=lang,
        token=token,
        settings=settings,
    ):
        logger.warning("Rejected unauthorized Teler WebSocket connection (call_id=%s)", call_id)
        await websocket.close(code=1008)
        return

    try:
        validate_voice_configuration(settings)
        resolved_lang = resolve_language_config(lang)
    except (VoiceConfigurationError, ValueError) as exc:
        logger.warning("Rejected Teler WebSocket due to voice configuration: %s", exc)
        await websocket.close(code=1011)
        return

    await websocket.accept()
    logger.info("Accepted Teler media WebSocket (call_id=%s, lang=%s)", call_id, resolved_lang.code)

    call_store = get_call_store(settings.database_url)
    stream_started_event = asyncio.Event()

    def _on_stream_started(active_call_id: str | None, stream_id: str | None) -> None:
        resolved_call = active_call_id or call_id
        if resolved_call:
            call_store.record_stream_started(
                provider_call_id=resolved_call,
                stream_id=stream_id,
            )
        stream_started_event.set()

    serializer = TelerFrameSerializer(
        call_id=call_id,
        expected_app_id=settings.teler_app_id,
        params=TelerFrameSerializer.InputParams(
            audio_in_sample_rate=settings.teler_stream_sample_rate,
            audio_out_sample_rate=settings.teler_outbound_sample_rate,
            ignore_rtvi_messages=True,
        ),
        on_stream_started=_on_stream_started,
    )

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_in_sample_rate=settings.teler_stream_sample_rate,
            audio_out_enabled=True,
            audio_out_sample_rate=settings.teler_stream_sample_rate,
            add_wav_header=False,
            allowed_origins=[],
            serializer=serializer,
        ),
    )

    existing_call = call_store.get_call_by_provider_id(call_id) if call_id else None
    context_note = existing_call.context_note if existing_call is not None else None
    phone_sha256 = existing_call.to_number_sha256 if existing_call is not None else None
    caller_phone = get_active_call_phone(
        call_id,
        existing_call.internal_call_id if existing_call is not None else None,
    )

    def _on_call_summary(summary_text: str) -> None:
        if call_id:
            call_store.update_call_summary(call_id=call_id, summary_text=summary_text)

    try:
        await run_telephony_voice_bot(
            transport=transport,
            settings=settings,
            language_code=resolved_lang.code,
            call_id=call_id,
            stream_started_event=stream_started_event,
            call_context_note=context_note,
            phone_sha256=phone_sha256,
            caller_phone=caller_phone,
            on_call_summary=_on_call_summary,
        )
    except ValueError as exc:
        logger.warning("Closing Teler WebSocket due to validation error (call_id=%s): %s", call_id, exc)
        await websocket.close(code=1008)
    finally:
        clear_active_call_phone(
            call_id,
            existing_call.internal_call_id if existing_call is not None else None,
        )


@router.post(
    "/sandbox-call",
    response_model=SandboxOutboundCallResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Sandbox-only guarded outbound test call via FreJun Teler",
)
async def initiate_sandbox_call(
    payload: SandboxOutboundCallRequest,
    response: Response,
    settings: Settings = Depends(get_settings),
    client: TelerClient = Depends(get_teler_client),
) -> SandboxOutboundCallResponse:
    """Initiate a sandbox call ONLY to the verified test number with consent & idempotency."""
    if settings.app_env == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sandbox call endpoint is disabled in production.",
        )

    dispatch_res = await dispatch_outbound_call(
        settings=settings,
        client=client,
        to_number=payload.to_number,
        consent_granted=payload.consent_granted,
        opted_out=payload.opted_out,
        idempotency_key=payload.idempotency_key,
        language=payload.language,
        record=payload.record,
        trigger_source="sandbox",
        enforce_sandbox_only=True,
    )
    if dispatch_res.duplicate:
        response.status_code = status.HTTP_200_OK
    final_rec = dispatch_res.record
    return SandboxOutboundCallResponse(
        accepted=True,
        duplicate=dispatch_res.duplicate,
        internal_call_id=final_rec.internal_call_id,
        provider_call_id=final_rec.provider_call_id,
        voice_app_id=settings.teler_app_id,
        idempotency_key=final_rec.idempotency_key,
        to_number_masked=final_rec.to_number_masked,
        status=final_rec.status,
        language=final_rec.language,
        created_at=final_rec.created_at,
    )
