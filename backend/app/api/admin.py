"""Authenticated Admin Monitoring & Manual Call Scheduling endpoints."""

import hashlib
import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.agents import resolve_language_config
from app.api.teler import get_teler_client
from app.config import Settings, get_settings
from app.database import (
    StoredDealAlert,
    StoredScheduledCall,
    StoredTelerCall,
    get_call_store,
    get_event_store,
)
from app.schemas.admin import (
    AdminActivityEventListResponse,
    AdminActivityEventSchema,
    AdminCallListResponse,
    AdminCallRecordSchema,
    AdminDealAlertCreateRequest,
    AdminDealAlertListResponse,
    AdminDealAlertSchema,
    AdminOptOutCreateRequest,
    AdminOptOutListResponse,
    AdminOptOutSchema,
    AdminOverviewResponse,
    AdminScheduledCallCreateRequest,
    AdminScheduledCallCreateResponse,
    AdminScheduledCallListResponse,
    AdminScheduledCallSchema,
)
from app.telephony import TelerClient, dispatch_outbound_call

logger = logging.getLogger("rusti_calling.admin")


def _verify_admin_token(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Fail-closed constant-time admin API key verification."""
    if not settings.admin_dashboard_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ADMIN_DASHBOARD_API_KEY is not configured.",
        )

    provided = (request.headers.get("x-admin-api-key") or "").strip()
    if not provided:
        auth_header = (request.headers.get("authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()

    if not provided:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing admin authentication credentials.",
        )

    expected = settings.admin_dashboard_api_key.get_secret_value().strip()
    provided_digest = hashlib.sha256(provided.encode("utf-8")).digest()
    expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    if not hmac.compare_digest(provided_digest, expected_digest):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin authentication credentials.",
        )


router = APIRouter(
    prefix="/api/admin",
    tags=["Admin Dashboard"],
    dependencies=[Depends(_verify_admin_token)],
)


def _to_call_schema(rec: StoredTelerCall) -> AdminCallRecordSchema:
    return AdminCallRecordSchema(
        internal_call_id=rec.internal_call_id,
        provider_call_id=rec.provider_call_id,
        stream_id=rec.stream_id,
        to_number_masked=rec.to_number_masked,
        language=rec.language,
        status=rec.status,
        trigger_source=rec.trigger_source,
        context_note=rec.context_note,
        summary_text=rec.summary_text,
        duration_secs=rec.duration_secs,
        error_message=rec.error_message,
        is_sandbox=rec.is_sandbox,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


def _to_scheduled_schema(job: StoredScheduledCall) -> AdminScheduledCallSchema:
    return AdminScheduledCallSchema(
        job_id=job.job_id,
        to_number_masked=job.to_number_masked,
        customer_name=job.customer_name,
        language=job.language,
        scheduled_for=job.scheduled_for,
        trigger_source=job.trigger_source,
        context_note=job.context_note,
        consent_granted=job.consent_granted,
        is_sandbox=job.is_sandbox,
        status=job.status,
        linked_internal_call_id=job.linked_internal_call_id,
        error_message=job.error_message,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@router.get("/overview", response_model=AdminOverviewResponse, summary="Dashboard KPIs & readiness")
async def admin_overview(settings: Settings = Depends(get_settings)) -> AdminOverviewResponse:
    """Return aggregate call counts, scheduled queue count, event count, and system flags."""
    call_store = get_call_store(settings.database_url)
    event_store = get_event_store(settings.database_url)
    counts = call_store.get_overview_counts()
    return AdminOverviewResponse(
        total_calls=counts["total_calls"],
        completed_calls=counts["completed_calls"],
        failed_calls=counts["failed_calls"],
        active_calls=counts["active_calls"],
        scheduled_pending=counts["scheduled_pending"],
        opt_outs=counts["opt_outs"],
        active_alerts=counts.get("active_alerts", 0),
        total_events=event_store.count_events(),
        sandbox_only=settings.teler_sandbox_only,
        teler_ready=settings.has_teler_telephony,
        marketplace_ready=settings.has_rusti_marketplace_integration,
        scheduler_enabled=settings.scheduler_enabled,
        allowed_calling_hours_ist=(
            f"{settings.allowed_calling_start_hour_ist:02d}:00-"
            f"{settings.allowed_calling_end_hour_ist:02d}:00 IST"
        ),
    )


@router.get("/calls", response_model=AdminCallListResponse, summary="List call history")
async def admin_list_calls(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status_filter: str | None = Query(default=None, alias="status"),
    settings: Settings = Depends(get_settings),
) -> AdminCallListResponse:
    """Return paginated outbound/inbound call history (masked numbers only)."""
    call_store = get_call_store(settings.database_url)
    rows, total = call_store.list_calls(limit=limit, offset=offset, status_filter=status_filter)
    return AdminCallListResponse(
        calls=[_to_call_schema(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/events", response_model=AdminActivityEventListResponse, summary="List app activity events")
async def admin_list_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(get_settings),
) -> AdminActivityEventListResponse:
    """Return paginated activity events received via POST /api/events."""
    event_store = get_event_store(settings.database_url)
    rows, total = event_store.list_events(limit=limit, offset=offset)
    events = [
        AdminActivityEventSchema(
            event_id=str(r["event_id"]),
            idempotency_key=str(r["idempotency_key"]),
            event_type=str(r["event_type"]),
            customer_id=str(r["customer_id"]),
            event_timestamp=str(r["event_timestamp"]),
            received_at=str(r["received_at"]),
            status=str(r["status"]),
            call_initiated=bool(r["call_initiated"]),
            policy_verified=bool(r["policy_verified"]),
            consent_granted=(
                None if r["consent_granted"] is None else bool(r["consent_granted"])
            ),
            opted_out=None if r["opted_out"] is None else bool(r["opted_out"]),
            metadata_json=str(r["metadata_json"]),
        )
        for r in rows
    ]
    return AdminActivityEventListResponse(
        events=events,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/scheduled-calls",
    response_model=AdminScheduledCallListResponse,
    summary="List scheduled call queue",
)
async def admin_list_scheduled_calls(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status_filter: str | None = Query(default=None, alias="status"),
    settings: Settings = Depends(get_settings),
) -> AdminScheduledCallListResponse:
    """Return paginated scheduled call jobs (masked numbers only)."""
    call_store = get_call_store(settings.database_url)
    rows, total = call_store.list_scheduled_calls(
        limit=limit,
        offset=offset,
        status_filter=status_filter,
    )
    return AdminScheduledCallListResponse(
        scheduled_calls=[_to_scheduled_schema(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/scheduled-calls",
    response_model=AdminScheduledCallCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Initiate an immediate manual call or schedule one for a chosen time",
)
async def admin_create_scheduled_call(
    payload: AdminScheduledCallCreateRequest,
    settings: Settings = Depends(get_settings),
    client: TelerClient = Depends(get_teler_client),
) -> AdminScheduledCallCreateResponse:
    """Queue a scheduled call or call immediately while enforcing consent, DND, and sandbox caps."""
    try:
        lang = resolve_language_config(payload.language)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if settings.require_explicit_consent and not payload.consent_granted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Explicit customer consent is required before initiating or scheduling a call.",
        )

    if settings.teler_sandbox_only:
        if not settings.teler_sandbox_verified_to_number:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="TELER_SANDBOX_VERIFIED_TO_NUMBER must be configured while TELER_SANDBOX_ONLY=true.",
            )
        verified_to = settings.teler_sandbox_verified_to_number.strip()
        if not hmac.compare_digest(payload.to_number, verified_to):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Destination number is not the verified sandbox number (set TELER_SANDBOX_ONLY=false for live production calls).",
            )

    call_store = get_call_store(settings.database_url)
    if call_store.is_opted_out(payload.to_number):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Recipient phone number is on the Do-Not-Call list.",
        )

    combined_context = payload.context_note
    if payload.customer_name and payload.customer_name.strip():
        prefix = f"Customer name: {payload.customer_name.strip()}"
        combined_context = f"{prefix}. {combined_context}" if combined_context else prefix

    if payload.call_now:
        import uuid

        res = await dispatch_outbound_call(
            settings=settings,
            client=client,
            to_number=payload.to_number,
            consent_granted=payload.consent_granted,
            opted_out=False,
            idempotency_key=f"manual:{uuid.uuid4()}",
            language=lang.code,
            record=payload.record,
            trigger_source="manual",
            context_note=combined_context,
            enforce_sandbox_only=settings.teler_sandbox_only,
        )
        return AdminScheduledCallCreateResponse(
            mode="immediate",
            dispatched_call=_to_call_schema(res.record),
        )

    assert payload.scheduled_for is not None
    try:
        job = call_store.create_scheduled_call(
            to_number=payload.to_number,
            customer_name=payload.customer_name,
            language=lang.code,
            scheduled_for=payload.scheduled_for,
            trigger_source="manual",
            context_note=combined_context,
            consent_granted=payload.consent_granted,
            is_sandbox=settings.teler_sandbox_only,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    logger.info(
        "Created manual scheduled call (job_id=%s, language=%s, scheduled_for=%s)",
        job.job_id,
        job.language,
        job.scheduled_for.isoformat(),
    )
    return AdminScheduledCallCreateResponse(
        mode="scheduled",
        scheduled_call=_to_scheduled_schema(job),
    )


@router.post(
    "/scheduled-calls/{job_id}/cancel",
    response_model=AdminScheduledCallSchema,
    summary="Cancel a pending scheduled call",
)
async def admin_cancel_scheduled_call(
    job_id: str,
    settings: Settings = Depends(get_settings),
) -> AdminScheduledCallSchema:
    """Cancel a scheduled call job if it is still waiting in the queue."""
    call_store = get_call_store(settings.database_url)
    updated = call_store.cancel_scheduled_call(job_id)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Scheduled call job not found.",
        )
    return _to_scheduled_schema(updated)


@router.get("/opt-outs", response_model=AdminOptOutListResponse, summary="List Do-Not-Call entries")
async def admin_list_opt_outs(
    settings: Settings = Depends(get_settings),
) -> AdminOptOutListResponse:
    """Return masked Do-Not-Call entries."""
    call_store = get_call_store(settings.database_url)
    rows = call_store.list_opt_outs()
    return AdminOptOutListResponse(
        opt_outs=[
            AdminOptOutSchema(
                phone_sha256=r.phone_sha256,
                phone_masked=r.phone_masked,
                reason=r.reason,
                created_at=r.created_at,
            )
            for r in rows
        ],
        total=len(rows),
    )


@router.post(
    "/opt-outs",
    response_model=AdminOptOutSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Add phone number to Do-Not-Call list",
)
async def admin_add_opt_out(
    payload: AdminOptOutCreateRequest,
    settings: Settings = Depends(get_settings),
) -> AdminOptOutSchema:
    """Block future manual and scheduled calls to this E.164 phone number."""
    call_store = get_call_store(settings.database_url)
    row = call_store.add_opt_out(phone_number=payload.phone_number, reason=payload.reason)
    return AdminOptOutSchema(
        phone_sha256=row.phone_sha256,
        phone_masked=row.phone_masked,
        reason=row.reason,
        created_at=row.created_at,
    )


@router.delete(
    "/opt-outs/{phone_sha256}",
    summary="Remove phone hash from Do-Not-Call list",
)
async def admin_remove_opt_out(
    phone_sha256: str,
    settings: Settings = Depends(get_settings),
) -> dict[str, bool]:
    """Remove a hashed entry from the Do-Not-Call table."""
    call_store = get_call_store(settings.database_url)
    removed = call_store.remove_opt_out(phone_sha256)
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Opt-out entry not found.")
    return {"removed": True}


def _to_deal_alert_schema(alert: StoredDealAlert) -> AdminDealAlertSchema:
    return AdminDealAlertSchema(
        alert_id=alert.alert_id,
        to_number_masked=alert.to_number_masked,
        to_number_sha256=alert.to_number_sha256,
        customer_name=alert.customer_name,
        language=alert.language,
        query=alert.query,
        category_slug=alert.category_slug,
        location=alert.location,
        max_price=alert.max_price,
        status=alert.status,
        trigger_count=alert.trigger_count,
        matched_product_id=alert.matched_product_id,
        matched_product_title=alert.matched_product_title,
        matched_price=alert.matched_price,
        matched_job_id=alert.matched_job_id,
        last_triggered_at=alert.last_triggered_at,
        source=alert.source,
        created_at=alert.created_at,
        updated_at=alert.updated_at,
    )


@router.get("/alerts", response_model=AdminDealAlertListResponse, summary="List Price Drop & Match Deal Alerts")
async def admin_list_deal_alerts(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status_filter: str | None = Query(default=None, alias="status"),
    settings: Settings = Depends(get_settings),
) -> AdminDealAlertListResponse:
    """Return paginated Price Drop & Match Deal Alerts (masked phone numbers only)."""
    call_store = get_call_store(settings.database_url)
    rows, total = call_store.list_deal_alerts(
        limit=limit,
        offset=offset,
        status_filter=status_filter,
    )
    return AdminDealAlertListResponse(
        alerts=[_to_deal_alert_schema(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/alerts",
    response_model=AdminDealAlertSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Create a manual Price Drop & Match Deal Alert",
)
async def admin_create_deal_alert(
    payload: AdminDealAlertCreateRequest,
    settings: Settings = Depends(get_settings),
) -> AdminDealAlertSchema:
    """Register an active buyer Deal Alert from the admin dashboard."""
    try:
        lang = resolve_language_config(payload.language)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    call_store = get_call_store(settings.database_url)
    try:
        alert, _created = call_store.create_deal_alert(
            to_number=payload.to_number,
            query=payload.query,
            customer_name=payload.customer_name,
            language=lang.code,
            category_slug=payload.category_slug,
            location=payload.location,
            max_price=payload.max_price,
            source="admin_manual",
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    logger.info(
        "Created manual deal alert (alert_id=%s, language=%s, max_price=%s)",
        alert.alert_id,
        alert.language,
        alert.max_price,
    )
    return _to_deal_alert_schema(alert)


@router.post(
    "/alerts/{alert_id}/cancel",
    response_model=AdminDealAlertSchema,
    summary="Cancel an active Deal Alert",
)
async def admin_cancel_deal_alert(
    alert_id: str,
    settings: Settings = Depends(get_settings),
) -> AdminDealAlertSchema:
    """Cancel an active Deal Alert so future matching listings do not trigger callbacks."""
    call_store = get_call_store(settings.database_url)
    updated = call_store.cancel_deal_alert(alert_id)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deal alert not found.")
    return _to_deal_alert_schema(updated)
