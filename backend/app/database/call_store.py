"""Persistent database store for FreJun Teler call lifecycle, schedules, and Do-Not-Call."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import threading
from typing import Any
import uuid

from sqlalchemy import asc, delete, desc, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.database.engine import (
    DEAL_ALERTS,
    DO_NOT_CALL,
    SCHEDULED_CALLS,
    TELER_CALL_EVENTS,
    TELER_CALLS,
    get_cached_engine,
    normalize_database_url,
)
from app.database.deal_matcher import ListingMatchCandidate, alert_matches_listing


def mask_phone_number(phone: str) -> str:
    """Return a privacy-safe masked phone string preserving only the last 4 digits."""
    cleaned = phone.strip()
    if len(cleaned) <= 4:
        return "****"
    return f"{'*' * max(4, len(cleaned) - 4)}{cleaned[-4:]}"


_CALL_STATUS_RANK: dict[str, int] = {
    "queued": 10,
    "initiated": 20,
    "call.initiated": 20,
    "flow_requested": 30,
    "ringing": 35,
    "call.answered": 40,
    "stream.initiated": 45,
    "streaming": 50,
    "completed": 100,
    "call.completed": 100,
    "failed": 100,
    "call.failed": 100,
}


def _should_advance_call_status(current_status: str, new_status: str) -> bool:
    """Prevent late out-of-order webhooks from regressing streaming or terminal states."""
    curr_rank = _CALL_STATUS_RANK.get(current_status.strip().lower(), 0)
    new_rank = _CALL_STATUS_RANK.get(new_status.strip().lower(), 60)
    return new_rank >= curr_rank


def hash_phone_number(phone: str) -> str:
    """Return SHA-256 hex digest of normalized E.164 phone number."""
    return hashlib.sha256(phone.strip().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StoredTelerCall:
    """Persisted outbound or inbound Teler call lifecycle record."""

    internal_call_id: str
    idempotency_key: str
    provider_call_id: str | None
    stream_id: str | None
    to_number_masked: str
    from_number: str
    language: str
    status: str
    consent_granted: bool
    is_sandbox: bool
    duration_secs: int | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    trigger_source: str = "sandbox"
    context_note: str | None = None
    summary_text: str | None = None
    to_number_sha256: str | None = None


@dataclass(frozen=True)
class StoredScheduledCall:
    """Privacy-safe persisted scheduled call job (no raw phone number exposed)."""

    job_id: str
    to_number_masked: str
    to_number_sha256: str
    customer_name: str | None
    language: str
    scheduled_for: datetime
    trigger_source: str
    context_note: str | None
    consent_granted: bool
    is_sandbox: bool
    status: str
    linked_internal_call_id: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ClaimedScheduledCall:
    """Internal scheduler claim wrapper carrying destination E.164 solely for dispatch."""

    job: StoredScheduledCall
    to_number: str


@dataclass(frozen=True)
class StoredOptOut:
    """Persisted Do-Not-Call / customer opt-out entry (hashed & masked)."""

    phone_sha256: str
    phone_masked: str
    reason: str | None
    created_at: datetime


@dataclass(frozen=True)
class StoredDealAlert:
    """Privacy-safe persisted AI Price Drop & Match Deal Alert (no raw phone exposed)."""

    alert_id: str
    to_number_masked: str
    to_number_sha256: str
    customer_name: str | None
    language: str
    query: str
    category_slug: str | None
    location: str | None
    max_price: float | None
    status: str
    trigger_count: int
    matched_product_id: str | None
    matched_product_title: str | None
    matched_price: float | None
    matched_job_id: str | None
    last_triggered_at: datetime | None
    source: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class MatchedDealAlert:
    """Internal alert match wrapper carrying destination E.164 solely for auto-callback scheduling."""

    alert: StoredDealAlert
    to_number: str


@dataclass(frozen=True)
class CallReserveResult:
    """Outcome of reserving an idempotent outbound call slot."""

    created: bool
    duplicate: bool
    limit_exceeded: str | None
    record: StoredTelerCall | None


@dataclass(frozen=True)
class WebhookRecordResult:
    """Outcome of recording a Teler status webhook callback."""

    duplicate: bool
    call_record: StoredTelerCall | None


class SQLiteCallStore:
    """Atomic persistent store for FreJun Teler calls, schedules, and DND (SQLite & PostgreSQL)."""

    def __init__(self, database_url: str) -> None:
        self._engine, self._dialect = get_cached_engine(database_url)
        self._lock = threading.Lock()

    @staticmethod
    def _row_to_call(row: Any) -> StoredTelerCall:
        return StoredTelerCall(
            internal_call_id=str(row["internal_call_id"]),
            idempotency_key=str(row["idempotency_key"]),
            provider_call_id=row["provider_call_id"],
            stream_id=row["stream_id"],
            to_number_masked=str(row["to_number_masked"]),
            from_number=str(row["from_number"]),
            language=str(row["language"]),
            status=str(row["status"]),
            consent_granted=bool(row["consent_granted"]),
            is_sandbox=bool(row["is_sandbox"]),
            duration_secs=row["duration_secs"],
            error_message=row["error_message"],
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
            trigger_source=str(row.get("trigger_source") or "sandbox"),
            context_note=row.get("context_note"),
            summary_text=row.get("summary_text"),
            to_number_sha256=str(row["to_number_sha256"]) if row.get("to_number_sha256") else None,
        )

    @staticmethod
    def _row_to_scheduled(row: Any) -> StoredScheduledCall:
        return StoredScheduledCall(
            job_id=str(row["job_id"]),
            to_number_masked=str(row["to_number_masked"]),
            to_number_sha256=str(row["to_number_sha256"]),
            customer_name=row["customer_name"],
            language=str(row["language"]),
            scheduled_for=datetime.fromisoformat(str(row["scheduled_for"])),
            trigger_source=str(row["trigger_source"]),
            context_note=row["context_note"],
            consent_granted=bool(row["consent_granted"]),
            is_sandbox=bool(row["is_sandbox"]),
            status=str(row["status"]),
            linked_internal_call_id=row["linked_internal_call_id"],
            error_message=row["error_message"],
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    @staticmethod
    def _row_to_opt_out(row: Any) -> StoredOptOut:
        return StoredOptOut(
            phone_sha256=str(row["phone_sha256"]),
            phone_masked=str(row["phone_masked"]),
            reason=row["reason"],
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )

    def reserve_sandbox_call(
        self,
        *,
        idempotency_key: str,
        to_number: str,
        from_number: str,
        language: str,
        consent_granted: bool,
        max_calls_per_day: int,
        cooldown_minutes: int,
        trigger_source: str = "sandbox",
        context_note: str | None = None,
        is_sandbox: bool = True,
    ) -> CallReserveResult:
        """Atomically reserve an idempotent outbound call slot respecting opt-outs, caps & cooldown."""
        return self.reserve_outbound_call(
            idempotency_key=idempotency_key,
            to_number=to_number,
            from_number=from_number,
            language=language,
            consent_granted=consent_granted,
            max_calls_per_day=max_calls_per_day,
            cooldown_minutes=cooldown_minutes,
            trigger_source=trigger_source,
            context_note=context_note,
            is_sandbox=is_sandbox,
        )

    def reserve_outbound_call(
        self,
        *,
        idempotency_key: str,
        to_number: str,
        from_number: str,
        language: str,
        consent_granted: bool,
        max_calls_per_day: int,
        cooldown_minutes: int,
        trigger_source: str = "manual",
        context_note: str | None = None,
        is_sandbox: bool = True,
    ) -> CallReserveResult:
        """Atomically reserve an idempotent outbound call slot respecting opt-outs, caps & cooldown."""
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        to_sha = hash_phone_number(to_number)
        to_masked = mask_phone_number(to_number)
        day_cutoff_iso = (now - timedelta(hours=24)).isoformat()
        cleaned_context = context_note.strip()[:500] if context_note and context_note.strip() else None

        with self._lock:
            with self._engine.begin() as conn:
                existing = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.idempotency_key == idempotency_key)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing is not None:
                    return CallReserveResult(
                        created=False,
                        duplicate=True,
                        limit_exceeded=None,
                        record=self._row_to_call(existing),
                    )

                opted_out = conn.execute(
                    select(DO_NOT_CALL.c.id)
                    .where(DO_NOT_CALL.c.phone_sha256 == to_sha)
                    .limit(1)
                ).first()
                if opted_out is not None:
                    return CallReserveResult(
                        created=False,
                        duplicate=False,
                        limit_exceeded="opted_out",
                        record=None,
                    )

                day_count = int(
                    conn.execute(
                        select(func.count())
                        .select_from(TELER_CALLS)
                        .where(
                            TELER_CALLS.c.to_number_sha256 == to_sha,
                            TELER_CALLS.c.created_at >= day_cutoff_iso,
                            TELER_CALLS.c.status != "failed",
                        )
                    ).scalar_one()
                    or 0
                )
                if day_count >= max_calls_per_day:
                    return CallReserveResult(
                        created=False,
                        duplicate=False,
                        limit_exceeded="daily_limit",
                        record=None,
                    )

                if cooldown_minutes > 0:
                    recent_ts = conn.execute(
                        select(TELER_CALLS.c.created_at)
                        .where(
                            TELER_CALLS.c.to_number_sha256 == to_sha,
                            TELER_CALLS.c.status != "failed",
                        )
                        .order_by(desc(TELER_CALLS.c.created_at))
                        .limit(1)
                    ).scalar_one_or_none()
                    if recent_ts is not None:
                        last_ts = datetime.fromisoformat(str(recent_ts))
                        if (now - last_ts) < timedelta(minutes=cooldown_minutes):
                            return CallReserveResult(
                                created=False,
                                duplicate=False,
                                limit_exceeded="cooldown",
                                record=None,
                            )

                internal_call_id = str(uuid.uuid4())
                conn.execute(
                    insert(TELER_CALLS).values(
                        internal_call_id=internal_call_id,
                        idempotency_key=idempotency_key,
                        provider_call_id=None,
                        stream_id=None,
                        to_number_sha256=to_sha,
                        to_number_masked=to_masked,
                        from_number=from_number,
                        language=language,
                        status="queued",
                        consent_granted=1 if consent_granted else 0,
                        is_sandbox=1 if is_sandbox else 0,
                        duration_secs=None,
                        error_message=None,
                        created_at=now_iso,
                        updated_at=now_iso,
                        trigger_source=trigger_source,
                        context_note=cleaned_context,
                        summary_text=None,
                    )
                )
                created_row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return CallReserveResult(
                    created=True,
                    duplicate=False,
                    limit_exceeded=None,
                    record=self._row_to_call(created_row) if created_row else None,
                )

    def mark_call_initiated(
        self,
        internal_call_id: str,
        *,
        provider_call_id: str | None,
        status: str = "initiated",
    ) -> StoredTelerCall | None:
        """Update reserved call with provider call ID and initial status."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(TELER_CALLS)
                    .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                    .values(
                        provider_call_id=func.coalesce(provider_call_id, TELER_CALLS.c.provider_call_id),
                        status=status,
                        updated_at=now_iso,
                    )
                )
                row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_call(row) if row is not None else None

    def mark_call_failed(self, internal_call_id: str, *, error_message: str) -> StoredTelerCall | None:
        """Mark a reserved call as failed without storing sensitive strings."""
        now_iso = datetime.now(timezone.utc).isoformat()
        safe_msg = error_message.strip()[:240]
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(TELER_CALLS)
                    .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                    .values(status="failed", error_message=safe_msg, updated_at=now_iso)
                )
                row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_call(row) if row is not None else None

    def record_flow_requested(
        self,
        *,
        provider_call_id: str,
        from_number: str,
        to_number: str,
        language: str,
        internal_call_id: str | None = None,
    ) -> StoredTelerCall:
        """Update or upsert call status when Teler requests flow instructions."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                existing = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing is None and internal_call_id:
                    existing = (
                        conn.execute(
                            select(TELER_CALLS)
                            .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                if existing is not None:
                    conn.execute(
                        update(TELER_CALLS)
                        .where(TELER_CALLS.c.internal_call_id == existing["internal_call_id"])
                        .values(
                            provider_call_id=func.coalesce(
                                TELER_CALLS.c.provider_call_id, provider_call_id
                            ),
                            status="flow_requested",
                            updated_at=now_iso,
                        )
                    )
                else:
                    conn.execute(
                        insert(TELER_CALLS).values(
                            internal_call_id=str(uuid.uuid4()),
                            idempotency_key=f"flow:{provider_call_id}",
                            provider_call_id=provider_call_id,
                            stream_id=None,
                            to_number_sha256=hash_phone_number(to_number or provider_call_id),
                            to_number_masked=mask_phone_number(to_number or "****"),
                            from_number=from_number or "unknown",
                            language=language,
                            status="flow_requested",
                            consent_granted=0,
                            is_sandbox=1,
                            duration_secs=None,
                            error_message=None,
                            created_at=now_iso,
                            updated_at=now_iso,
                            trigger_source="inbound_flow",
                        )
                    )
                row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_call(row)  # type: ignore[arg-type]

    def record_stream_started(self, *, provider_call_id: str, stream_id: str | None) -> None:
        """Record active media stream_id once Teler opens the WebSocket stream."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(TELER_CALLS)
                    .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                    .values(
                        stream_id=func.coalesce(stream_id, TELER_CALLS.c.stream_id),
                        status="streaming",
                        updated_at=now_iso,
                    )
                )

    def record_status_webhook(
        self,
        *,
        provider_call_id: str,
        event_key: str,
        status: str,
        duration_secs: int | None,
        payload_sha256: str,
    ) -> WebhookRecordResult:
        """Idempotently store a Teler status webhook event and update call state."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                dup = conn.execute(
                    select(TELER_CALL_EVENTS.c.id)
                    .where(TELER_CALL_EVENTS.c.event_key == event_key)
                    .limit(1)
                ).first()
                if dup is not None:
                    existing_call = (
                        conn.execute(
                            select(TELER_CALLS)
                            .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                    return WebhookRecordResult(
                        duplicate=True,
                        call_record=self._row_to_call(existing_call) if existing_call else None,
                    )

                conn.execute(
                    insert(TELER_CALL_EVENTS).values(
                        provider_call_id=provider_call_id,
                        event_key=event_key,
                        status=status,
                        payload_sha256=payload_sha256,
                        received_at=now_iso,
                    )
                )

                existing_call = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing_call is not None:
                    current_status = str(existing_call["status"] or "")
                    next_status = status if _should_advance_call_status(current_status, status) else current_status
                    conn.execute(
                        update(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .values(
                            status=next_status,
                            duration_secs=func.coalesce(duration_secs, TELER_CALLS.c.duration_secs),
                            updated_at=now_iso,
                        )
                    )
                else:
                    conn.execute(
                        insert(TELER_CALLS).values(
                            internal_call_id=str(uuid.uuid4()),
                            idempotency_key=f"webhook:{provider_call_id}",
                            provider_call_id=provider_call_id,
                            stream_id=None,
                            to_number_sha256=hash_phone_number(provider_call_id),
                            to_number_masked="****",
                            from_number="unknown",
                            language="en-IN",
                            status=status,
                            consent_granted=0,
                            is_sandbox=1,
                            duration_secs=duration_secs,
                            error_message=None,
                            created_at=now_iso,
                            updated_at=now_iso,
                            trigger_source="webhook",
                        )
                    )

                updated_call = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return WebhookRecordResult(
                    duplicate=False,
                    call_record=self._row_to_call(updated_call) if updated_call else None,
                )

    def get_call_by_internal_id(self, internal_call_id: str) -> StoredTelerCall | None:
        """Fetch persisted call record by internal_call_id."""
        with self._lock:
            with self._engine.connect() as conn:
                row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.internal_call_id == internal_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_call(row) if row is not None else None

    def get_call_by_provider_id(self, provider_call_id: str) -> StoredTelerCall | None:
        """Fetch persisted call record by Teler call_id."""
        with self._lock:
            with self._engine.connect() as conn:
                row = (
                    conn.execute(
                        select(TELER_CALLS)
                        .where(TELER_CALLS.c.provider_call_id == provider_call_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_call(row) if row is not None else None

    def count_calls(self) -> int:
        """Return total persisted call records."""
        with self._lock:
            with self._engine.connect() as conn:
                return int(conn.execute(select(func.count()).select_from(TELER_CALLS)).scalar_one() or 0)

    def count_call_events(self) -> int:
        """Return total deduplicated webhook status events."""
        with self._lock:
            with self._engine.connect() as conn:
                return int(
                    conn.execute(select(func.count()).select_from(TELER_CALL_EVENTS)).scalar_one() or 0
                )

    def update_call_summary(self, *, call_id: str, summary_text: str) -> None:
        """Store a concise conversation summary on the matching provider or internal call row."""
        cleaned = summary_text.strip()[:2000]
        if not call_id or not cleaned:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(TELER_CALLS)
                    .where(
                        or_(
                            TELER_CALLS.c.provider_call_id == call_id,
                            TELER_CALLS.c.internal_call_id == call_id,
                        )
                    )
                    .values(summary_text=cleaned, updated_at=now_iso)
                )

    def list_calls(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status_filter: str | None = None,
    ) -> tuple[list[StoredTelerCall], int]:
        """Return paginated call history newest first, optionally filtered by status."""
        clamped_limit = max(1, min(200, int(limit)))
        clamped_offset = max(0, int(offset))
        with self._lock:
            with self._engine.connect() as conn:
                count_stmt = select(func.count()).select_from(TELER_CALLS)
                rows_stmt = select(TELER_CALLS)
                if status_filter and status_filter.strip():
                    st = status_filter.strip()
                    count_stmt = count_stmt.where(TELER_CALLS.c.status == st)
                    rows_stmt = rows_stmt.where(TELER_CALLS.c.status == st)

                total = int(conn.execute(count_stmt).scalar_one() or 0)
                rows = (
                    conn.execute(
                        rows_stmt.order_by(desc(TELER_CALLS.c.id))
                        .limit(clamped_limit)
                        .offset(clamped_offset)
                    )
                    .mappings()
                    .all()
                )
                return [self._row_to_call(r) for r in rows], total

    def create_scheduled_call(
        self,
        *,
        to_number: str,
        customer_name: str | None,
        language: str,
        scheduled_for: datetime,
        trigger_source: str = "manual",
        context_note: str | None = None,
        consent_granted: bool,
        is_sandbox: bool = True,
    ) -> StoredScheduledCall:
        """Create a scheduled call job atomically, failing if the number has opted out."""
        now_iso = datetime.now(timezone.utc).isoformat()
        sched_utc = scheduled_for.astimezone(timezone.utc).isoformat()
        to_sha = hash_phone_number(to_number)
        to_masked = mask_phone_number(to_number)
        job_id = str(uuid.uuid4())
        cleaned_name = customer_name.strip()[:80] if customer_name and customer_name.strip() else None
        cleaned_note = context_note.strip()[:500] if context_note and context_note.strip() else None

        with self._lock:
            with self._engine.begin() as conn:
                opted = conn.execute(
                    select(DO_NOT_CALL.c.id)
                    .where(DO_NOT_CALL.c.phone_sha256 == to_sha)
                    .limit(1)
                ).first()
                if opted is not None:
                    raise PermissionError("Recipient phone number is on the Do-Not-Call list.")

                conn.execute(
                    insert(SCHEDULED_CALLS).values(
                        job_id=job_id,
                        to_number=to_number.strip(),
                        to_number_sha256=to_sha,
                        to_number_masked=to_masked,
                        customer_name=cleaned_name,
                        language=language,
                        scheduled_for=sched_utc,
                        trigger_source=trigger_source,
                        context_note=cleaned_note,
                        consent_granted=1 if consent_granted else 0,
                        is_sandbox=1 if is_sandbox else 0,
                        status="scheduled",
                        linked_internal_call_id=None,
                        error_message=None,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
                row = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_scheduled(row)  # type: ignore[arg-type]

    def upsert_auto_scheduled_call(
        self,
        *,
        to_number: str,
        customer_name: str | None,
        language: str,
        scheduled_for: datetime,
        context_note: str | None,
        consent_granted: bool,
        is_sandbox: bool,
    ) -> tuple[StoredScheduledCall, bool]:
        """Insert or merge a pending auto_event scheduled call so rapid app actions produce one call."""
        now_iso = datetime.now(timezone.utc).isoformat()
        sched_utc = scheduled_for.astimezone(timezone.utc).isoformat()
        to_sha = hash_phone_number(to_number)
        to_masked = mask_phone_number(to_number)
        cleaned_name = customer_name.strip()[:80] if customer_name and customer_name.strip() else None
        cleaned_note = context_note.strip()[:500] if context_note and context_note.strip() else None

        with self._lock:
            with self._engine.begin() as conn:
                opted = conn.execute(
                    select(DO_NOT_CALL.c.id)
                    .where(DO_NOT_CALL.c.phone_sha256 == to_sha)
                    .limit(1)
                ).first()
                if opted is not None:
                    raise PermissionError("Recipient phone number is on the Do-Not-Call list.")

                existing = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(
                            SCHEDULED_CALLS.c.to_number_sha256 == to_sha,
                            SCHEDULED_CALLS.c.status == "scheduled",
                            SCHEDULED_CALLS.c.trigger_source == "auto_event",
                        )
                        .order_by(desc(SCHEDULED_CALLS.c.id))
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )

                if existing is not None:
                    prev_note = str(existing["context_note"] or "").strip()
                    if cleaned_note and cleaned_note not in prev_note:
                        merged_note = f"{prev_note}; {cleaned_note}".strip("; ")[:500]
                    else:
                        merged_note = prev_note or cleaned_note
                    conn.execute(
                        update(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == existing["job_id"])
                        .values(
                            context_note=merged_note,
                            scheduled_for=sched_utc,
                            customer_name=func.coalesce(cleaned_name, SCHEDULED_CALLS.c.customer_name),
                            updated_at=now_iso,
                        )
                    )
                    updated = (
                        conn.execute(
                            select(SCHEDULED_CALLS)
                            .where(SCHEDULED_CALLS.c.job_id == existing["job_id"])
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                    return self._row_to_scheduled(updated), True  # type: ignore[arg-type]

                job_id = str(uuid.uuid4())
                conn.execute(
                    insert(SCHEDULED_CALLS).values(
                        job_id=job_id,
                        to_number=to_number.strip(),
                        to_number_sha256=to_sha,
                        to_number_masked=to_masked,
                        customer_name=cleaned_name,
                        language=language,
                        scheduled_for=sched_utc,
                        trigger_source="auto_event",
                        context_note=cleaned_note,
                        consent_granted=1 if consent_granted else 0,
                        is_sandbox=1 if is_sandbox else 0,
                        status="scheduled",
                        linked_internal_call_id=None,
                        error_message=None,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
                created = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_scheduled(created), False  # type: ignore[arg-type]

    def claim_due_scheduled_calls(
        self,
        *,
        now_utc: datetime | None = None,
        limit: int = 10,
    ) -> list[ClaimedScheduledCall]:
        """Atomically claim due scheduled calls by transitioning scheduled -> dispatching."""
        now = now_utc or datetime.now(timezone.utc)
        now_iso = now.isoformat()
        clamped_limit = max(1, min(50, int(limit)))

        with self._lock:
            with self._engine.begin() as conn:
                stmt = (
                    select(SCHEDULED_CALLS)
                    .where(
                        SCHEDULED_CALLS.c.status == "scheduled",
                        SCHEDULED_CALLS.c.scheduled_for <= now_iso,
                    )
                    .order_by(asc(SCHEDULED_CALLS.c.scheduled_for), asc(SCHEDULED_CALLS.c.id))
                    .limit(clamped_limit)
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update(skip_locked=True)

                rows = conn.execute(stmt).mappings().all()
                claimed: list[ClaimedScheduledCall] = []
                for row in rows:
                    conn.execute(
                        update(SCHEDULED_CALLS)
                        .where(
                            SCHEDULED_CALLS.c.job_id == row["job_id"],
                            SCHEDULED_CALLS.c.status == "scheduled",
                        )
                        .values(status="dispatching", updated_at=now_iso)
                    )
                    updated_row = (
                        conn.execute(
                            select(SCHEDULED_CALLS)
                            .where(SCHEDULED_CALLS.c.job_id == row["job_id"])
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                    if updated_row is not None:
                        claimed.append(
                            ClaimedScheduledCall(
                                job=self._row_to_scheduled(updated_row),
                                to_number=str(updated_row["to_number"]),
                            )
                        )
                return claimed

    def recover_stale_dispatching_calls(self, *, stale_after_secs: int = 120) -> int:
        """Reset scheduled jobs stranded in 'dispatching' after an unexpected server restart."""
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        cutoff_iso = (now - timedelta(seconds=max(10, stale_after_secs))).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                res = conn.execute(
                    update(SCHEDULED_CALLS)
                    .where(
                        SCHEDULED_CALLS.c.status == "dispatching",
                        SCHEDULED_CALLS.c.updated_at <= cutoff_iso,
                    )
                    .values(status="scheduled", updated_at=now_iso)
                )
                return int(res.rowcount or 0)

    def complete_scheduled_call(
        self,
        job_id: str,
        *,
        status: str,
        linked_internal_call_id: str | None = None,
        error_message: str | None = None,
    ) -> StoredScheduledCall | None:
        """Finalize a dispatched/failed scheduled call job."""
        now_iso = datetime.now(timezone.utc).isoformat()
        safe_err = error_message.strip()[:240] if error_message and error_message.strip() else None
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(SCHEDULED_CALLS)
                    .where(SCHEDULED_CALLS.c.job_id == job_id)
                    .values(
                        status=status,
                        linked_internal_call_id=func.coalesce(
                            linked_internal_call_id, SCHEDULED_CALLS.c.linked_internal_call_id
                        ),
                        error_message=safe_err,
                        updated_at=now_iso,
                    )
                )
                row = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_scheduled(row) if row is not None else None

    def cancel_scheduled_call(self, job_id: str) -> StoredScheduledCall | None:
        """Cancel a pending scheduled call job if it is still in 'scheduled' status."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                existing = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing is None:
                    return None
                if existing["status"] == "scheduled":
                    conn.execute(
                        update(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .values(status="cancelled", updated_at=now_iso)
                    )
                updated = (
                    conn.execute(
                        select(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.job_id == job_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_scheduled(updated) if updated is not None else None

    def list_scheduled_calls(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status_filter: str | None = None,
    ) -> tuple[list[StoredScheduledCall], int]:
        """Return paginated scheduled call jobs ordered newest first."""
        clamped_limit = max(1, min(200, int(limit)))
        clamped_offset = max(0, int(offset))
        with self._lock:
            with self._engine.connect() as conn:
                count_stmt = select(func.count()).select_from(SCHEDULED_CALLS)
                rows_stmt = select(SCHEDULED_CALLS)
                if status_filter and status_filter.strip():
                    st = status_filter.strip()
                    count_stmt = count_stmt.where(SCHEDULED_CALLS.c.status == st)
                    rows_stmt = rows_stmt.where(SCHEDULED_CALLS.c.status == st)

                total = int(conn.execute(count_stmt).scalar_one() or 0)
                rows = (
                    conn.execute(
                        rows_stmt.order_by(desc(SCHEDULED_CALLS.c.id))
                        .limit(clamped_limit)
                        .offset(clamped_offset)
                    )
                    .mappings()
                    .all()
                )
                return [self._row_to_scheduled(r) for r in rows], total

    def add_opt_out(self, *, phone_number: str, reason: str | None = None) -> StoredOptOut:
        """Upsert a phone number into the persistent Do-Not-Call table."""
        now_iso = datetime.now(timezone.utc).isoformat()
        sha = hash_phone_number(phone_number)
        masked = mask_phone_number(phone_number)
        cleaned_reason = reason.strip()[:200] if reason and reason.strip() else None
        insert_fn = pg_insert if self._dialect == "postgresql" else sqlite_insert
        with self._lock:
            with self._engine.begin() as conn:
                stmt = insert_fn(DO_NOT_CALL).values(
                    phone_sha256=sha,
                    phone_masked=masked,
                    reason=cleaned_reason,
                    created_at=now_iso,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=[DO_NOT_CALL.c.phone_sha256],
                    set_={"reason": stmt.excluded.reason},
                )
                conn.execute(stmt)
                row = (
                    conn.execute(
                        select(DO_NOT_CALL).where(DO_NOT_CALL.c.phone_sha256 == sha).limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_opt_out(row)  # type: ignore[arg-type]

    def remove_opt_out(self, phone_sha256: str) -> bool:
        """Remove an entry from Do-Not-Call by its SHA-256 identifier."""
        with self._lock:
            with self._engine.begin() as conn:
                res = conn.execute(
                    delete(DO_NOT_CALL).where(DO_NOT_CALL.c.phone_sha256 == phone_sha256.strip())
                )
                return bool(res.rowcount and res.rowcount > 0)

    def is_opted_out(self, phone_number: str) -> bool:
        """Return True if phone_number is on the Do-Not-Call list."""
        sha = hash_phone_number(phone_number)
        with self._lock:
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(DO_NOT_CALL.c.id).where(DO_NOT_CALL.c.phone_sha256 == sha).limit(1)
                ).first()
                return row is not None

    def list_opt_outs(self, *, limit: int = 100) -> list[StoredOptOut]:
        """List Do-Not-Call entries (masked & hashed only)."""
        clamped_limit = max(1, min(500, int(limit)))
        with self._lock:
            with self._engine.connect() as conn:
                rows = (
                    conn.execute(
                        select(DO_NOT_CALL).order_by(desc(DO_NOT_CALL.c.id)).limit(clamped_limit)
                    )
                    .mappings()
                    .all()
                )
                return [self._row_to_opt_out(r) for r in rows]

    def get_overview_counts(self) -> dict[str, int]:
        """Return summary call, scheduled job, and opt-out metrics for the admin dashboard."""
        with self._lock:
            with self._engine.connect() as conn:
                total_calls = int(
                    conn.execute(select(func.count()).select_from(TELER_CALLS)).scalar_one() or 0
                )
                completed_calls = int(
                    conn.execute(
                        select(func.count())
                        .select_from(TELER_CALLS)
                        .where(TELER_CALLS.c.status.in_(("completed", "call.completed")))
                    ).scalar_one()
                    or 0
                )
                failed_calls = int(
                    conn.execute(
                        select(func.count())
                        .select_from(TELER_CALLS)
                        .where(TELER_CALLS.c.status.in_(("failed", "call.failed")))
                    ).scalar_one()
                    or 0
                )
                active_calls = int(
                    conn.execute(
                        select(func.count())
                        .select_from(TELER_CALLS)
                        .where(
                            TELER_CALLS.c.status.in_(
                                (
                                    "queued",
                                    "initiated",
                                    "call.initiated",
                                    "flow_requested",
                                    "ringing",
                                    "call.answered",
                                    "stream.initiated",
                                    "streaming",
                                )
                            )
                        )
                    ).scalar_one()
                    or 0
                )
                scheduled_pending = int(
                    conn.execute(
                        select(func.count())
                        .select_from(SCHEDULED_CALLS)
                        .where(SCHEDULED_CALLS.c.status == "scheduled")
                    ).scalar_one()
                    or 0
                )
                opt_outs = int(
                    conn.execute(select(func.count()).select_from(DO_NOT_CALL)).scalar_one() or 0
                )
                active_alerts = int(
                    conn.execute(
                        select(func.count())
                        .select_from(DEAL_ALERTS)
                        .where(DEAL_ALERTS.c.status == "active")
                    ).scalar_one()
                    or 0
                )
                return {
                    "total_calls": total_calls,
                    "completed_calls": completed_calls,
                    "failed_calls": failed_calls,
                    "active_calls": active_calls,
                    "scheduled_pending": scheduled_pending,
                    "opt_outs": opt_outs,
                    "active_alerts": active_alerts,
                }

    @staticmethod
    def _row_to_deal_alert(row: Any) -> StoredDealAlert:
        last_trig = row["last_triggered_at"]
        return StoredDealAlert(
            alert_id=str(row["alert_id"]),
            to_number_masked=str(row["to_number_masked"]),
            to_number_sha256=str(row["to_number_sha256"]),
            customer_name=row["customer_name"],
            language=str(row["language"]),
            query=str(row["query"]),
            category_slug=row["category_slug"],
            location=row["location"],
            max_price=float(row["max_price"]) if row["max_price"] is not None else None,
            status=str(row["status"]),
            trigger_count=int(row["trigger_count"] or 0),
            matched_product_id=row["matched_product_id"],
            matched_product_title=row["matched_product_title"],
            matched_price=float(row["matched_price"]) if row["matched_price"] is not None else None,
            matched_job_id=row["matched_job_id"],
            last_triggered_at=datetime.fromisoformat(str(last_trig)) if last_trig else None,
            source=str(row["source"] or "voice_call"),
            created_at=datetime.fromisoformat(str(row["created_at"])),
            updated_at=datetime.fromisoformat(str(row["updated_at"])),
        )

    def create_deal_alert(
        self,
        *,
        to_number: str,
        query: str,
        customer_name: str | None = None,
        language: str = "auto",
        category_slug: str | None = None,
        location: str | None = None,
        max_price: float | None = None,
        source: str = "voice_call",
    ) -> tuple[StoredDealAlert, bool]:
        """Persist a Price Drop / New Match Deal Alert or return an identical active one."""
        cleaned_query = " ".join((query or "").split())[:200]
        if not cleaned_query and not (category_slug and category_slug.strip()):
            raise ValueError("Alert query or category must not be empty.")
        if not cleaned_query:
            cleaned_query = str(category_slug).strip()[:200]

        cleaned_cat = category_slug.strip().lower()[:80] if category_slug and category_slug.strip() else None
        cleaned_loc = " ".join(location.split())[:120] if location and location.strip() else None
        cleaned_name = customer_name.strip()[:120] if customer_name and customer_name.strip() else None
        cleaned_max = float(max_price) if max_price is not None else None
        cleaned_lang = (language or "auto").strip()[:32] or "auto"
        cleaned_source = (source or "voice_call").strip()[:32] or "voice_call"

        to_sha = hash_phone_number(to_number)
        to_masked = mask_phone_number(to_number)
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock:
            with self._engine.begin() as conn:
                opted = conn.execute(
                    select(DO_NOT_CALL.c.id)
                    .where(DO_NOT_CALL.c.phone_sha256 == to_sha)
                    .limit(1)
                ).first()
                if opted is not None:
                    raise PermissionError("Recipient phone number is on the Do-Not-Call list.")

                existing_rows = (
                    conn.execute(
                        select(DEAL_ALERTS)
                        .where(
                            DEAL_ALERTS.c.to_number_sha256 == to_sha,
                            DEAL_ALERTS.c.status == "active",
                        )
                        .order_by(desc(DEAL_ALERTS.c.id))
                    )
                    .mappings()
                    .all()
                )
                for row in existing_rows:
                    same_query = str(row["query"]).strip().lower() == cleaned_query.lower()
                    same_cat = (row["category_slug"] or "").strip().lower() == (cleaned_cat or "")
                    same_loc = (row["location"] or "").strip().lower() == (cleaned_loc or "").lower()
                    same_price = (
                        float(row["max_price"]) if row["max_price"] is not None else None
                    ) == cleaned_max
                    if same_query and same_cat and same_loc and same_price:
                        return self._row_to_deal_alert(row), False

                alert_id = f"alert_{uuid.uuid4().hex[:20]}"
                conn.execute(
                    insert(DEAL_ALERTS).values(
                        alert_id=alert_id,
                        to_number=to_number.strip(),
                        to_number_sha256=to_sha,
                        to_number_masked=to_masked,
                        customer_name=cleaned_name,
                        language=cleaned_lang,
                        query=cleaned_query,
                        category_slug=cleaned_cat,
                        location=cleaned_loc,
                        max_price=cleaned_max,
                        status="active",
                        trigger_count=0,
                        matched_product_id=None,
                        matched_product_title=None,
                        matched_price=None,
                        matched_job_id=None,
                        last_triggered_at=None,
                        source=cleaned_source,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
                inserted = (
                    conn.execute(
                        select(DEAL_ALERTS).where(DEAL_ALERTS.c.alert_id == alert_id).limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_deal_alert(inserted), True  # type: ignore[arg-type]

    def list_deal_alerts(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        status_filter: str | None = None,
    ) -> tuple[list[StoredDealAlert], int]:
        """Return newest-first privacy-safe deal alerts and total count."""
        clamped_limit = max(1, min(200, int(limit)))
        clamped_offset = max(0, int(offset))
        with self._lock:
            with self._engine.connect() as conn:
                stmt = select(DEAL_ALERTS)
                count_stmt = select(func.count()).select_from(DEAL_ALERTS)
                if status_filter and status_filter.strip():
                    st = status_filter.strip().lower()
                    stmt = stmt.where(DEAL_ALERTS.c.status == st)
                    count_stmt = count_stmt.where(DEAL_ALERTS.c.status == st)
                rows = (
                    conn.execute(
                        stmt.order_by(desc(DEAL_ALERTS.c.id))
                        .limit(clamped_limit)
                        .offset(clamped_offset)
                    )
                    .mappings()
                    .all()
                )
                total = int(conn.execute(count_stmt).scalar_one() or 0)
                return [self._row_to_deal_alert(r) for r in rows], total

    def cancel_deal_alert(self, alert_id: str) -> StoredDealAlert | None:
        """Cancel a Deal Alert so it stops triggering future auto-callbacks."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                row = (
                    conn.execute(
                        select(DEAL_ALERTS).where(DEAL_ALERTS.c.alert_id == alert_id).limit(1)
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    return None
                if row["status"] == "active":
                    conn.execute(
                        update(DEAL_ALERTS)
                        .where(DEAL_ALERTS.c.alert_id == alert_id)
                        .values(status="cancelled", updated_at=now_iso)
                    )
                    row = (
                        conn.execute(
                            select(DEAL_ALERTS).where(DEAL_ALERTS.c.alert_id == alert_id).limit(1)
                        )
                        .mappings()
                        .first()
                    )
                return self._row_to_deal_alert(row)  # type: ignore[arg-type]

    def find_matching_deal_alerts(
        self,
        *,
        listing: ListingMatchCandidate,
        limit: int = 500,
    ) -> list[MatchedDealAlert]:
        """Return active, non-opted-out deal alerts matching a new or price-dropped listing."""
        clamped_limit = max(1, min(1000, int(limit)))
        with self._lock:
            with self._engine.connect() as conn:
                opted_shas = {
                    str(r[0])
                    for r in conn.execute(select(DO_NOT_CALL.c.phone_sha256)).all()
                }
                rows = (
                    conn.execute(
                        select(DEAL_ALERTS)
                        .where(DEAL_ALERTS.c.status == "active")
                        .order_by(asc(DEAL_ALERTS.c.id))
                        .limit(clamped_limit)
                    )
                    .mappings()
                    .all()
                )
                matched: list[MatchedDealAlert] = []
                for row in rows:
                    if str(row["to_number_sha256"]) in opted_shas:
                        continue
                    alert = self._row_to_deal_alert(row)
                    if alert_matches_listing(
                        alert_query=alert.query,
                        alert_category_slug=alert.category_slug,
                        alert_location=alert.location,
                        alert_max_price=alert.max_price,
                        listing=listing,
                    ):
                        matched.append(
                            MatchedDealAlert(
                                alert=alert,
                                to_number=str(row["to_number"]),
                            )
                        )
                return matched

    def mark_deal_alert_triggered(
        self,
        *,
        alert_id: str,
        product_id: str | None,
        product_title: str,
        price: float,
        job_id: str,
    ) -> StoredDealAlert | None:
        """Mark a Deal Alert as triggered and link the scheduled callback job."""
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_title = product_title.strip()[:250] if product_title else None
        clean_pid = product_id.strip()[:128] if product_id else None
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(DEAL_ALERTS)
                    .where(DEAL_ALERTS.c.alert_id == alert_id)
                    .values(
                        status="triggered",
                        trigger_count=DEAL_ALERTS.c.trigger_count + 1,
                        matched_product_id=clean_pid,
                        matched_product_title=clean_title,
                        matched_price=float(price),
                        matched_job_id=job_id,
                        last_triggered_at=now_iso,
                        updated_at=now_iso,
                    )
                )
                row = (
                    conn.execute(
                        select(DEAL_ALERTS).where(DEAL_ALERTS.c.alert_id == alert_id).limit(1)
                    )
                    .mappings()
                    .first()
                )
                return self._row_to_deal_alert(row) if row is not None else None


_CALL_STORE_CACHE_LOCK = threading.Lock()
_CALL_STORE_CACHE: dict[str, SQLiteCallStore] = {}


def get_call_store(database_url: str) -> SQLiteCallStore:
    """Return a cached call store keyed by normalized database URL."""
    sa_url, _dialect = normalize_database_url(database_url)
    if sa_url == "sqlite:///:memory:":
        return SQLiteCallStore(database_url)
    with _CALL_STORE_CACHE_LOCK:
        store = _CALL_STORE_CACHE.get(sa_url)
        if store is None:
            store = SQLiteCallStore(database_url)
            _CALL_STORE_CACHE[sa_url] = store
        return store
