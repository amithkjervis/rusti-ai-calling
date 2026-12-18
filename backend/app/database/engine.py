"""Shared SQLAlchemy database engine & Core schema for SQLite (local) and PostgreSQL (Railway)."""

from pathlib import Path
import threading
from urllib.parse import unquote

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

METADATA = MetaData()

ACTIVITY_EVENTS = Table(
    "activity_events",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String(128), nullable=False, unique=True),
    Column("idempotency_key", String(128), nullable=False, unique=True),
    Column("event_type", String(128), nullable=False),
    Column("customer_id", String(128), nullable=False),
    Column("event_timestamp", String(64), nullable=False),
    Column("received_at", String(64), nullable=False),
    Column("status", String(64), nullable=False),
    Column("call_initiated", Integer, nullable=False, server_default="0"),
    Column("policy_verified", Integer, nullable=False, server_default="0"),
    Column("consent_granted", Integer, nullable=True),
    Column("opted_out", Integer, nullable=True),
    Column("calling_policy_json", Text, nullable=False),
    Column("metadata_json", Text, nullable=False),
    Column("payload_sha256", String(64), nullable=False),
)

TELER_CALLS = Table(
    "teler_calls",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("internal_call_id", String(64), nullable=False, unique=True),
    Column("idempotency_key", String(160), nullable=False, unique=True),
    Column("provider_call_id", String(128), nullable=True, unique=True),
    Column("stream_id", String(128), nullable=True),
    Column("to_number_sha256", String(64), nullable=False),
    Column("to_number_masked", String(32), nullable=False),
    Column("from_number", String(32), nullable=False),
    Column("language", String(16), nullable=False),
    Column("status", String(64), nullable=False),
    Column("consent_granted", Integer, nullable=False),
    Column("is_sandbox", Integer, nullable=False, server_default="1"),
    Column("duration_secs", Integer, nullable=True),
    Column("error_message", String(300), nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    Column("trigger_source", String(32), nullable=False, server_default="sandbox"),
    Column("context_note", Text, nullable=True),
    Column("summary_text", Text, nullable=True),
)
Index("idx_teler_calls_to_created", TELER_CALLS.c.to_number_sha256, TELER_CALLS.c.created_at)

TELER_CALL_EVENTS = Table(
    "teler_call_events",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("provider_call_id", String(128), nullable=False),
    Column("event_key", String(192), nullable=False, unique=True),
    Column("status", String(64), nullable=False),
    Column("payload_sha256", String(64), nullable=False),
    Column("received_at", String(64), nullable=False),
)

SCHEDULED_CALLS = Table(
    "scheduled_calls",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", String(64), nullable=False, unique=True),
    Column("to_number", String(24), nullable=False),
    Column("to_number_sha256", String(64), nullable=False),
    Column("to_number_masked", String(32), nullable=False),
    Column("customer_name", String(100), nullable=True),
    Column("language", String(16), nullable=False),
    Column("scheduled_for", String(64), nullable=False),
    Column("trigger_source", String(32), nullable=False, server_default="manual"),
    Column("context_note", Text, nullable=True),
    Column("consent_granted", Integer, nullable=False),
    Column("is_sandbox", Integer, nullable=False, server_default="1"),
    Column("status", String(32), nullable=False),
    Column("linked_internal_call_id", String(64), nullable=True),
    Column("error_message", String(300), nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
)
Index("idx_scheduled_calls_due", SCHEDULED_CALLS.c.status, SCHEDULED_CALLS.c.scheduled_for)

DO_NOT_CALL = Table(
    "do_not_call",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("phone_sha256", String(64), nullable=False, unique=True),
    Column("phone_masked", String(32), nullable=False),
    Column("reason", String(250), nullable=True),
    Column("created_at", String(64), nullable=False),
)

DEAL_ALERTS = Table(
    "deal_alerts",
    METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("alert_id", String(64), nullable=False, unique=True),
    Column("to_number", String(32), nullable=False),
    Column("to_number_sha256", String(64), nullable=False),
    Column("to_number_masked", String(32), nullable=False),
    Column("customer_name", String(128), nullable=True),
    Column("language", String(32), nullable=False, server_default="auto"),
    Column("query", String(200), nullable=False),
    Column("category_slug", String(80), nullable=True),
    Column("location", String(120), nullable=True),
    Column("max_price", Float, nullable=True),
    Column("status", String(32), nullable=False, server_default="active"),
    Column("trigger_count", Integer, nullable=False, server_default="0"),
    Column("matched_product_id", String(128), nullable=True),
    Column("matched_product_title", String(250), nullable=True),
    Column("matched_price", Float, nullable=True),
    Column("matched_job_id", String(64), nullable=True),
    Column("last_triggered_at", String(64), nullable=True),
    Column("source", String(32), nullable=False, server_default="voice_call"),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
)
Index("ix_deal_alerts_status_sha256", DEAL_ALERTS.c.status, DEAL_ALERTS.c.to_number_sha256)


def detect_database_dialect(database_url: str) -> str:
    """Return 'sqlite' or 'postgresql' from a configured DATABASE_URL."""
    cleaned = database_url.strip().lower()
    if cleaned.startswith(("postgres://", "postgresql://", "postgresql+psycopg://")):
        return "postgresql"
    if cleaned.startswith("sqlite:///"):
        return "sqlite"
    raise ValueError(
        "DATABASE_URL must use SQLite ('sqlite:///...') or PostgreSQL ('postgresql://...')."
    )


def resolve_sqlite_db_path(database_url: str) -> str:
    """Resolve a SQLAlchemy-style SQLite DATABASE_URL to a filesystem path or :memory:."""
    cleaned = database_url.strip()
    if cleaned == "sqlite:///:memory:":
        return ":memory:"
    if not cleaned.startswith("sqlite:///"):
        raise ValueError(
            "Only SQLite DATABASE_URL ('sqlite:///...') can be resolved to a local file path."
        )

    raw_path = unquote(cleaned[len("sqlite:///") :])
    if not raw_path:
        raise ValueError("SQLite DATABASE_URL path cannot be empty.")

    path = Path(raw_path)
    if not path.is_absolute():
        backend_root = Path(__file__).resolve().parents[2]
        path = (backend_root / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def normalize_database_url(database_url: str) -> tuple[str, str]:
    """Return (sqlalchemy_url, dialect) supporting SQLite and Railway PostgreSQL URLs."""
    cleaned = database_url.strip()
    dialect = detect_database_dialect(cleaned)
    if dialect == "postgresql":
        if cleaned.startswith("postgres://"):
            return "postgresql+psycopg://" + cleaned[len("postgres://") :], "postgresql"
        if cleaned.startswith("postgresql://"):
            return "postgresql+psycopg://" + cleaned[len("postgresql://") :], "postgresql"
        return cleaned, "postgresql"

    sqlite_target = resolve_sqlite_db_path(cleaned)
    if sqlite_target == ":memory:":
        return "sqlite:///:memory:", "sqlite"
    return f"sqlite:///{Path(sqlite_target).as_posix()}", "sqlite"


def create_configured_engine(database_url: str) -> tuple[Engine, str]:
    """Create a configured SQLAlchemy Engine with schema initialized."""
    sa_url, dialect = normalize_database_url(database_url)
    if dialect == "sqlite":
        if sa_url == "sqlite:///:memory:":
            engine = create_engine(
                sa_url,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                future=True,
            )
        else:
            engine = create_engine(
                sa_url,
                connect_args={"check_same_thread": False, "timeout": 10.0},
                future=True,
            )

            @event.listens_for(engine, "connect")
            def _set_sqlite_pragmas(dbapi_conn, _record) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA busy_timeout=5000;")
                cursor.close()
    else:
        engine = create_engine(sa_url, pool_pre_ping=True, future=True)

    METADATA.create_all(engine)
    _ensure_legacy_columns(engine)
    return engine, dialect


def _ensure_legacy_columns(engine: Engine) -> None:
    """Upgrade pre-existing teler_calls tables safely when new columns are added."""
    inspector = inspect(engine)
    if not inspector.has_table("teler_calls"):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("teler_calls")}
    migrations = (
        ("trigger_source", "VARCHAR(32) NOT NULL DEFAULT 'sandbox'"),
        ("context_note", "TEXT"),
        ("summary_text", "TEXT"),
    )
    with engine.begin() as conn:
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                conn.execute(text(f"ALTER TABLE teler_calls ADD COLUMN {col_name} {col_def};"))


_ENGINE_CACHE_LOCK = threading.Lock()
_ENGINE_CACHE: dict[str, tuple[Engine, str]] = {}


def get_cached_engine(database_url: str) -> tuple[Engine, str]:
    """Return cached (Engine, dialect) keyed by normalized URL (uncached for :memory:)."""
    sa_url, dialect = normalize_database_url(database_url)
    if sa_url == "sqlite:///:memory:":
        return create_configured_engine(database_url)
    with _ENGINE_CACHE_LOCK:
        cached = _ENGINE_CACHE.get(sa_url)
        if cached is None:
            cached = create_configured_engine(database_url)
            _ENGINE_CACHE[sa_url] = cached
        return cached
