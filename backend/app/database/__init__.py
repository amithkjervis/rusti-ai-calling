"""Database storage utilities for Rusti AI Calling Assistant."""

from app.database.call_store import (
    CallReserveResult,
    ClaimedScheduledCall,
    MatchedDealAlert,
    SQLiteCallStore,
    StoredDealAlert,
    StoredOptOut,
    StoredScheduledCall,
    StoredTelerCall,
    WebhookRecordResult,
    get_call_store,
)
from app.database.engine import (
    detect_database_dialect,
    normalize_database_url,
    resolve_sqlite_db_path,
)
from app.database.event_store import (
    EventStoreResult,
    SQLiteEventStore,
    StoredEvent,
    get_event_store,
)

__all__ = [
    "CallReserveResult",
    "ClaimedScheduledCall",
    "EventStoreResult",
    "MatchedDealAlert",
    "SQLiteCallStore",
    "SQLiteEventStore",
    "StoredDealAlert",
    "StoredEvent",
    "StoredOptOut",
    "StoredScheduledCall",
    "StoredTelerCall",
    "WebhookRecordResult",
    "detect_database_dialect",
    "get_call_store",
    "get_event_store",
    "normalize_database_url",
    "resolve_sqlite_db_path",
]
