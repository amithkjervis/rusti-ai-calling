"""Phase B rule engine converting verified Rusti app activity events into debounced auto-calls."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import logging
from typing import Any

from app.agents import resolve_language_config
from app.config import Settings
from app.database import get_call_store, get_event_store
from app.schemas.events import ActivityEventRequest
from app.schemas.teler import E164_PHONE_RE
from app.telephony.scheduler import is_within_ist_calling_hours

logger = logging.getLogger("rusti_calling.auto_caller")

_IST_TZ = timezone(timedelta(hours=5, minutes=30))


@dataclass(frozen=True)
class AutoCallDecision:
    """Privacy-safe outcome of evaluating an incoming activity event for auto-calling."""

    scheduled: bool
    merged: bool
    policy_verified: bool
    status_label: str
    job_id: str | None = None


def extract_verified_e164_phone(event: ActivityEventRequest) -> str | None:
    """Extract a valid E.164 phone number from callingPolicy or metadata without logging it."""
    policy_dump = event.callingPolicy.model_dump()
    candidates: list[Any] = [
        policy_dump.get("phoneNumber"),
        policy_dump.get("phone"),
        policy_dump.get("toNumber"),
        event.metadata.get("phoneNumber"),
        event.metadata.get("phone"),
    ]
    for raw in candidates:
        if isinstance(raw, str):
            cleaned = raw.strip()
            if E164_PHONE_RE.fullmatch(cleaned):
                return cleaned
    return None


def compute_auto_call_schedule_utc(
    *,
    now_utc: datetime,
    delay_secs: int,
    start_hour_ist: int,
    end_hour_ist: int,
) -> datetime:
    """Apply debounce delay and shift out-of-hours times to the next allowed IST calling window."""
    candidate_utc = now_utc + timedelta(seconds=max(0, delay_secs))
    if is_within_ist_calling_hours(candidate_utc, start_hour_ist, end_hour_ist):
        return candidate_utc

    ist_dt = candidate_utc.astimezone(_IST_TZ)
    next_window_ist = ist_dt.replace(hour=start_hour_ist, minute=0, second=0, microsecond=0)
    if ist_dt.hour >= start_hour_ist:
        next_window_ist += timedelta(days=1)
    return next_window_ist.astimezone(timezone.utc)


def build_event_context_summary(event: ActivityEventRequest) -> str:
    """Build a concise, secret-free context prompt from the Rusti app event."""
    meta = event.metadata or {}
    etype = event.eventType.strip().lower()
    if etype == "customer.registered":
        city = meta.get("city") or meta.get("location")
        base = "New customer registered on Rusti"
        return f"{base} from {str(city)[:60]}" if city else base
    if etype in {"product.searched", "search"}:
        q = meta.get("query") or meta.get("q") or meta.get("category")
        if q:
            return f"Customer searched Rusti for '{str(q)[:80]}'"
        return "Customer searched listings on Rusti"
    if etype in {"product.viewed", "product.inquiry", "interaction"}:
        title = meta.get("title") or meta.get("productTitle") or meta.get("category")
        if title:
            return f"Customer interacted with '{str(title)[:80]}' on Rusti"
        return "Customer interacted with a product on Rusti"
    if etype == "order.placed":
        order_id = meta.get("orderId")
        if order_id:
            return f"Customer placed Rusti order {str(order_id)[:40]}"
        return "Customer placed an order on Rusti"
    return f"Customer app activity: {event.eventType}"[:200]


def evaluate_and_schedule_auto_call(
    *,
    event: ActivityEventRequest,
    settings: Settings,
    now_utc: datetime | None = None,
) -> AutoCallDecision:
    """Verify consent, opt-out, sandbox rules, and schedule/merge a debounced auto call."""
    if not settings.auto_call_enabled:
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=False,
            status_label="accepted",
        )

    consent_granted, opted_out = event.callingPolicy.extract_consent_flags()
    phone_number = extract_verified_e164_phone(event)
    call_store = get_call_store(settings.database_url)
    event_store = get_event_store(settings.database_url)

    # Always honor explicit opt-outs immediately by persisting DND if phone is included.
    if opted_out is True:
        if phone_number:
            call_store.add_opt_out(phone_number=phone_number, reason=f"Opt-out via {event.eventType}")
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="blocked_opted_out",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="blocked_opted_out",
        )

    if event.eventType.strip().lower() not in settings.auto_call_event_types_set:
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="accepted_non_calling_event",
        )

    if settings.require_explicit_consent and consent_granted is not True:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="skipped_no_consent",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="skipped_no_consent",
        )

    if not phone_number:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="skipped_missing_phone",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="skipped_missing_phone",
        )

    if settings.teler_sandbox_only:
        verified_to = (settings.teler_sandbox_verified_to_number or "").strip()
        if not verified_to or not hmac.compare_digest(phone_number, verified_to):
            event_store.mark_event_policy_outcome(
                event_id=event.eventId,
                status="skipped_sandbox_filter",
                policy_verified=True,
            )
            return AutoCallDecision(
                scheduled=False,
                merged=False,
                policy_verified=True,
                status_label="skipped_sandbox_filter",
            )

    if call_store.is_opted_out(phone_number):
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="blocked_opted_out",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="blocked_opted_out",
        )

    delay_secs = (
        settings.auto_call_registration_delay_secs
        if event.eventType.strip().lower() == "customer.registered"
        else settings.auto_call_debounce_secs
    )
    now = now_utc or datetime.now(timezone.utc)
    scheduled_for = compute_auto_call_schedule_utc(
        now_utc=now,
        delay_secs=delay_secs,
        start_hour_ist=settings.allowed_calling_start_hour_ist,
        end_hour_ist=settings.allowed_calling_end_hour_ist,
    )

    try:
        lang = resolve_language_config(
            str(event.metadata.get("language") or settings.auto_call_default_language)
        )
    except ValueError:
        lang = resolve_language_config(settings.auto_call_default_language)

    customer_name = event.metadata.get("customerName") or event.metadata.get("name")
    try:
        job, merged = call_store.upsert_auto_scheduled_call(
            to_number=phone_number,
            customer_name=str(customer_name) if isinstance(customer_name, str) else None,
            language=lang.code,
            scheduled_for=scheduled_for,
            context_note=build_event_context_summary(event),
            consent_granted=bool(consent_granted),
            is_sandbox=settings.teler_sandbox_only,
        )
    except PermissionError:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="blocked_opted_out",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="blocked_opted_out",
        )

    outcome_status = "auto_call_merged" if merged else "auto_call_scheduled"
    event_store.mark_event_policy_outcome(
        event_id=event.eventId,
        status=outcome_status,
        policy_verified=True,
    )
    logger.info(
        "Auto-call %s for event (event_id=%s, event_type=%s, job_id=%s, scheduled_for=%s)",
        "merged" if merged else "scheduled",
        event.eventId,
        event.eventType,
        job.job_id,
        job.scheduled_for.isoformat(),
    )
    return AutoCallDecision(
        scheduled=True,
        merged=merged,
        policy_verified=True,
        status_label=outcome_status,
        job_id=job.job_id,
    )
