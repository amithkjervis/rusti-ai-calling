"""Phase B rule engine converting verified Rusti app activity events into debounced auto-calls."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import logging
from typing import Any

from app.agents import resolve_language_config
from app.config import Settings
from app.database import get_call_store, get_event_store
from app.database.deal_matcher import ListingMatchCandidate
from app.schemas.events import ActivityEventRequest
from app.schemas.teler import E164_PHONE_RE
from app.telephony.scheduler import is_within_ist_calling_hours

logger = logging.getLogger("rusti_calling.auto_caller")

_IST_TZ = timezone(timedelta(hours=5, minutes=30))
CATALOG_EVENT_TYPES = {"listing.created", "listing.price_dropped"}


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


def _parse_optional_price(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def _format_inr(amount: float) -> str:
    return f"Rs {int(amount) if float(amount).is_integer() else round(amount, 2)}"


def _evaluate_catalog_deal_alerts(
    *,
    event: ActivityEventRequest,
    settings: Settings,
    now_utc: datetime | None = None,
) -> AutoCallDecision:
    """Match catalog listing/price-drop events against active Deal Alerts and schedule callbacks."""
    call_store = get_call_store(settings.database_url)
    event_store = get_event_store(settings.database_url)
    meta = event.metadata or {}

    title = str(meta.get("title") or meta.get("productTitle") or "").strip()
    price = _parse_optional_price(meta.get("price"))
    if not title or price is None:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="skipped_invalid_listing_payload",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="skipped_invalid_listing_payload",
        )

    listing = ListingMatchCandidate(
        title=title,
        description=str(meta.get("description") or ""),
        brand=str(meta.get("brand") or ""),
        category_slug=str(meta.get("categorySlug") or meta.get("category") or ""),
        category_name=str(meta.get("categoryName") or ""),
        location=str(meta.get("location") or ""),
        price=price,
    )
    matches = call_store.find_matching_deal_alerts(listing=listing)
    if not matches:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="no_matching_deal_alerts",
            policy_verified=True,
        )
        return AutoCallDecision(
            scheduled=False,
            merged=False,
            policy_verified=True,
            status_label="no_matching_deal_alerts",
        )

    product_id_raw = meta.get("productId") or meta.get("id")
    product_id = str(product_id_raw).strip() if product_id_raw else None
    previous_price = _parse_optional_price(meta.get("previousPrice"))
    is_price_drop = event.eventType.strip().lower() == "listing.price_dropped"
    now = now_utc or datetime.now(timezone.utc)
    verified_to = (settings.teler_sandbox_verified_to_number or "").strip()

    scheduled_count = 0
    sandbox_skipped = 0
    first_job_id: str | None = None

    for matched in matches:
        alert = matched.alert
        phone = matched.to_number
        if settings.teler_sandbox_only:
            if not verified_to or not hmac.compare_digest(phone, verified_to):
                sandbox_skipped += 1
                continue

        if call_store.is_opted_out(phone):
            continue

        scheduled_for = compute_auto_call_schedule_utc(
            now_utc=now,
            delay_secs=10,
            start_hour_ist=settings.allowed_calling_start_hour_ist,
            end_hour_ist=settings.allowed_calling_end_hour_ist,
        )
        try:
            lang = resolve_language_config(alert.language or settings.auto_call_default_language)
        except ValueError:
            lang = resolve_language_config(settings.auto_call_default_language)

        loc_part = f" in {listing.location}" if listing.location else ""
        if is_price_drop and previous_price is not None and previous_price > price:
            context_note = (
                f"Price drop deal alert match! '{listing.title[:90]}' dropped from "
                f"{_format_inr(previous_price)} to {_format_inr(price)}{loc_part} "
                f"(matches saved alert '{alert.query[:60]}')."
            )
        else:
            context_note = (
                f"New deal alert match! '{listing.title[:90]}' is now listed at "
                f"{_format_inr(price)}{loc_part} (matches saved alert '{alert.query[:60]}')."
            )

        try:
            job, _merged = call_store.upsert_auto_scheduled_call(
                to_number=phone,
                customer_name=alert.customer_name,
                language=lang.code,
                scheduled_for=scheduled_for,
                context_note=context_note,
                consent_granted=True,
                is_sandbox=settings.teler_sandbox_only,
            )
        except PermissionError:
            continue

        call_store.mark_deal_alert_triggered(
            alert_id=alert.alert_id,
            product_id=product_id,
            product_title=listing.title,
            price=price,
            job_id=job.job_id,
        )
        scheduled_count += 1
        if first_job_id is None:
            first_job_id = job.job_id

    if scheduled_count > 0:
        event_store.mark_event_policy_outcome(
            event_id=event.eventId,
            status="deal_alert_calls_scheduled",
            policy_verified=True,
        )
        logger.info(
            "Scheduled %d Deal Alert callback(s) for %s (event_id=%s, first_job_id=%s)",
            scheduled_count,
            event.eventType,
            event.eventId,
            first_job_id,
        )
        return AutoCallDecision(
            scheduled=True,
            merged=False,
            policy_verified=True,
            status_label="deal_alert_calls_scheduled",
            job_id=first_job_id,
        )

    final_status = "skipped_sandbox_filter" if sandbox_skipped > 0 else "blocked_opted_out"
    event_store.mark_event_policy_outcome(
        event_id=event.eventId,
        status=final_status,
        policy_verified=True,
    )
    return AutoCallDecision(
        scheduled=False,
        merged=False,
        policy_verified=True,
        status_label=final_status,
    )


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

    if event.eventType.strip().lower() in CATALOG_EVENT_TYPES:
        return _evaluate_catalog_deal_alerts(
            event=event,
            settings=settings,
            now_utc=now_utc,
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
