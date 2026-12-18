"""Persistent database store for idempotent Phase 4A.1 / Phase B Rusti activity events."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import threading
from typing import Any

from sqlalchemy import desc, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.database.engine import (
    ACTIVITY_EVENTS,
    get_cached_engine,
    normalize_database_url,
    resolve_sqlite_db_path,
)
from app.schemas.events import ActivityEventRequest


@dataclass(frozen=True)
class StoredEvent:
    """Persisted activity event record."""

    event_id: str
    idempotency_key: str
    event_type: str
    customer_id: str
    event_timestamp: str
    received_at: datetime
    status: str
    call_initiated: bool
    policy_verified: bool
    consent_granted: bool | None
    opted_out: bool | None


@dataclass(frozen=True)
class EventStoreResult:
    """Outcome of an atomic activity event persistence attempt."""

    created: bool
    conflict_reason: str | None
    record: StoredEvent


def _bool_to_int(value: bool | None) -> int | None:
    if value is None:
        return None
    return 1 if value else 0


def _int_to_opt_bool(value: int | None) -> bool | None:
    if value is None:
        return None
    return bool(value)


class SQLiteEventStore:
    """Thread-safe persistent store for activity events (supports SQLite & PostgreSQL)."""

    def __init__(self, database_url: str) -> None:
        self._engine, self._dialect = get_cached_engine(database_url)
        self._lock = threading.Lock()

    @staticmethod
    def _row_to_record(row: Any) -> StoredEvent:
        return StoredEvent(
            event_id=str(row["event_id"]),
            idempotency_key=str(row["idempotency_key"]),
            event_type=str(row["event_type"]),
            customer_id=str(row["customer_id"]),
            event_timestamp=str(row["event_timestamp"]),
            received_at=datetime.fromisoformat(str(row["received_at"])),
            status=str(row["status"]),
            call_initiated=bool(row["call_initiated"]),
            policy_verified=bool(row["policy_verified"]),
            consent_granted=_int_to_opt_bool(row["consent_granted"]),
            opted_out=_int_to_opt_bool(row["opted_out"]),
        )

    def record_event(
        self,
        event: ActivityEventRequest,
        *,
        payload_sha256: str,
    ) -> EventStoreResult:
        """Persist a validated activity event atomically, rejecting duplicate IDs/keys."""
        received_at = datetime.now(timezone.utc)
        normalized_ts = event.normalized_timestamp_iso()
        consent_granted, opted_out = event.callingPolicy.extract_consent_flags()
        calling_policy_json = json.dumps(
            event.callingPolicy.model_dump(),
            sort_keys=True,
            separators=(",", ":"),
        )
        metadata_json = json.dumps(
            event.metadata,
            sort_keys=True,
            separators=(",", ":"),
        )

        with self._lock:
            try:
                with self._engine.begin() as conn:
                    existing = (
                        conn.execute(
                            select(ACTIVITY_EVENTS)
                            .where(
                                or_(
                                    ACTIVITY_EVENTS.c.event_id == event.eventId,
                                    ACTIVITY_EVENTS.c.idempotency_key == event.idempotencyKey,
                                )
                            )
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                    if existing is not None:
                        existing_record = self._row_to_record(existing)
                        if (
                            existing["event_id"] == event.eventId
                            and existing["idempotency_key"] == event.idempotencyKey
                        ):
                            reason = (
                                "Duplicate eventId and idempotencyKey."
                                if existing["payload_sha256"] == payload_sha256
                                else "Conflicting payload for existing eventId/idempotencyKey."
                            )
                        elif existing["event_id"] == event.eventId:
                            reason = "Duplicate eventId."
                        else:
                            reason = "Duplicate idempotencyKey."
                        return EventStoreResult(
                            created=False,
                            conflict_reason=reason,
                            record=existing_record,
                        )

                    conn.execute(
                        insert(ACTIVITY_EVENTS).values(
                            event_id=event.eventId,
                            idempotency_key=event.idempotencyKey,
                            event_type=event.eventType,
                            customer_id=event.customerId,
                            event_timestamp=normalized_ts,
                            received_at=received_at.isoformat(),
                            status="accepted",
                            call_initiated=0,
                            policy_verified=0,
                            consent_granted=_bool_to_int(consent_granted),
                            opted_out=_bool_to_int(opted_out),
                            calling_policy_json=calling_policy_json,
                            metadata_json=metadata_json,
                            payload_sha256=payload_sha256,
                        )
                    )
            except IntegrityError:
                with self._engine.connect() as conn:
                    row = (
                        conn.execute(
                            select(ACTIVITY_EVENTS)
                            .where(
                                or_(
                                    ACTIVITY_EVENTS.c.event_id == event.eventId,
                                    ACTIVITY_EVENTS.c.idempotency_key == event.idempotencyKey,
                                )
                            )
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                    if row is not None:
                        return EventStoreResult(
                            created=False,
                            conflict_reason="Duplicate eventId or idempotencyKey.",
                            record=self._row_to_record(row),
                        )
                raise

        return EventStoreResult(
            created=True,
            conflict_reason=None,
            record=StoredEvent(
                event_id=event.eventId,
                idempotency_key=event.idempotencyKey,
                event_type=event.eventType,
                customer_id=event.customerId,
                event_timestamp=normalized_ts,
                received_at=received_at,
                status="accepted",
                call_initiated=False,
                policy_verified=False,
                consent_granted=consent_granted,
                opted_out=opted_out,
            ),
        )

    def get_event_by_id(self, event_id: str) -> dict[str, Any] | None:
        """Read a stored activity event row."""
        with self._lock:
            with self._engine.connect() as conn:
                row = (
                    conn.execute(
                        select(ACTIVITY_EVENTS)
                        .where(ACTIVITY_EVENTS.c.event_id == event_id)
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                return dict(row) if row is not None else None

    def count_events(self) -> int:
        """Return total persisted event count."""
        with self._lock:
            with self._engine.connect() as conn:
                val = conn.execute(select(func.count()).select_from(ACTIVITY_EVENTS)).scalar_one()
                return int(val or 0)

    def list_events(self, *, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """Return paginated persisted activity events ordered newest first."""
        clamped_limit = max(1, min(200, int(limit)))
        clamped_offset = max(0, int(offset))
        with self._lock:
            with self._engine.connect() as conn:
                total = int(
                    conn.execute(select(func.count()).select_from(ACTIVITY_EVENTS)).scalar_one() or 0
                )
                rows = (
                    conn.execute(
                        select(
                            ACTIVITY_EVENTS.c.event_id,
                            ACTIVITY_EVENTS.c.idempotency_key,
                            ACTIVITY_EVENTS.c.event_type,
                            ACTIVITY_EVENTS.c.customer_id,
                            ACTIVITY_EVENTS.c.event_timestamp,
                            ACTIVITY_EVENTS.c.received_at,
                            ACTIVITY_EVENTS.c.status,
                            ACTIVITY_EVENTS.c.call_initiated,
                            ACTIVITY_EVENTS.c.policy_verified,
                            ACTIVITY_EVENTS.c.consent_granted,
                            ACTIVITY_EVENTS.c.opted_out,
                            ACTIVITY_EVENTS.c.metadata_json,
                        )
                        .order_by(desc(ACTIVITY_EVENTS.c.id))
                        .limit(clamped_limit)
                        .offset(clamped_offset)
                    )
                    .mappings()
                    .all()
                )
                return [dict(r) for r in rows], total

    def mark_event_policy_outcome(
        self,
        *,
        event_id: str,
        status: str,
        policy_verified: bool,
    ) -> None:
        """Update persisted activity event policy status (e.g. auto_call_scheduled)."""
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(
                    update(ACTIVITY_EVENTS)
                    .where(ACTIVITY_EVENTS.c.event_id == event_id)
                    .values(status=status, policy_verified=1 if policy_verified else 0)
                )


_STORE_CACHE_LOCK = threading.Lock()
_STORE_CACHE: dict[str, SQLiteEventStore] = {}


def get_event_store(database_url: str) -> SQLiteEventStore:
    """Return a cached event store keyed by normalized database URL."""
    sa_url, _dialect = normalize_database_url(database_url)
    if sa_url == "sqlite:///:memory:":
        return SQLiteEventStore(database_url)
    with _STORE_CACHE_LOCK:
        store = _STORE_CACHE.get(sa_url)
        if store is None:
            store = SQLiteEventStore(database_url)
            _STORE_CACHE[sa_url] = store
        return store


__all__ = [
    "EventStoreResult",
    "SQLiteEventStore",
    "StoredEvent",
    "get_event_store",
    "resolve_sqlite_db_path",
]
