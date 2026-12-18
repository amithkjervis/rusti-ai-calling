"""Phase 4A.1 activity event receiver endpoint."""

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.database import get_event_store
from app.schemas import ActivityEventRequest, ActivityEventResponse
from app.services import evaluate_and_schedule_auto_call
from app.services.event_security import verify_calling_event_request

logger = logging.getLogger("rusti_calling.events")

router = APIRouter(tags=["Events"])

MAX_EVENT_BODY_BYTES = 131_072  # 128 KiB upper bound for activity event payloads


@router.post(
    "/api/events",
    response_model=ActivityEventResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Receive signed Rusti marketplace activity events",
)
async def receive_activity_event(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
) -> ActivityEventResponse:
    """Authenticate, validate, and idempotently record Rusti activity events without calling."""
    raw_body = await request.body()
    if len(raw_body) > MAX_EVENT_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Event payload exceeds maximum allowed size.",
        )

    auth_headers = verify_calling_event_request(
        request,
        raw_body=raw_body,
        settings=settings,
    )

    try:
        body_text = raw_body.decode("utf-8")
        decoded = json.loads(body_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Rejected malformed JSON activity event (event_id=%s)", auth_headers.event_id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON request body.",
        ) from exc

    if not isinstance(decoded, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Event request body must be a JSON object.",
        )

    try:
        event = ActivityEventRequest.model_validate(decoded)
    except ValidationError as exc:
        logger.warning("Rejected invalid activity event schema (event_id=%s)", auth_headers.event_id)
        safe_errors = [
            {"loc": list(err.get("loc", ())), "msg": str(err.get("msg", "")), "type": str(err.get("type", ""))}
            for err in exc.errors(include_url=False, include_input=False, include_context=False)
        ]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=safe_errors,
        ) from exc

    if event.eventId != auth_headers.event_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="x-event-id header does not match eventId in payload.",
        )
    if event.idempotencyKey != auth_headers.idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="x-idempotency-key header does not match idempotencyKey in payload.",
        )

    store = get_event_store(settings.database_url)
    result = store.record_event(event, payload_sha256=auth_headers.payload_sha256)

    if not result.created:
        logger.info(
            "Duplicate activity event rejected (event_id=%s, event_type=%s)",
            event.eventId,
            event.eventType,
        )
        response.status_code = status.HTTP_409_CONFLICT
        return ActivityEventResponse(
            accepted=False,
            duplicate=True,
            status="duplicate_rejected",
            eventId=result.record.event_id,
            idempotencyKey=result.record.idempotency_key,
            eventType=result.record.event_type,
            callInitiated=False,
            policyVerified=False,
            consentRecorded=result.record.consent_granted,
            optedOutRecorded=result.record.opted_out,
            receivedAt=result.record.received_at,
        )

    decision = evaluate_and_schedule_auto_call(event=event, settings=settings)

    logger.info(
        "Recorded activity event (event_id=%s, event_type=%s, status=%s, call_initiated=false)",
        result.record.event_id,
        result.record.event_type,
        decision.status_label,
    )
    return ActivityEventResponse(
        accepted=True,
        duplicate=False,
        status=decision.status_label,
        eventId=result.record.event_id,
        idempotencyKey=result.record.idempotency_key,
        eventType=result.record.event_type,
        callInitiated=False,
        policyVerified=decision.policy_verified,
        consentRecorded=result.record.consent_granted,
        optedOutRecorded=result.record.opted_out,
        receivedAt=result.record.received_at,
    )
