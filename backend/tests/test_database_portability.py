"""Tests for SQLAlchemy database URL portability (SQLite + PostgreSQL) and schema migration."""

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.database import (
    detect_database_dialect,
    get_call_store,
    normalize_database_url,
)
from main import create_app


def test_database_url_normalization_and_dialects(tmp_path: Path) -> None:
    """Both postgres:// and postgresql:// URLs normalize to postgresql+psycopg:// cleanly."""
    url1, d1 = normalize_database_url("postgres://user:pass@pg.railway.internal:5432/railway")
    assert d1 == "postgresql"
    assert url1 == "postgresql+psycopg://user:pass@pg.railway.internal:5432/railway"

    url2, d2 = normalize_database_url("postgresql://user:pass@localhost:5432/rusti")
    assert d2 == "postgresql"
    assert url2 == "postgresql+psycopg://user:pass@localhost:5432/rusti"

    db_file = (tmp_path / "local.db").resolve()
    url3, d3 = normalize_database_url(f"sqlite:///{db_file.as_posix()}")
    assert d3 == "sqlite"
    assert url3.startswith("sqlite:///")

    assert detect_database_dialect("postgresql://host/db") == "postgresql"
    assert detect_database_dialect("sqlite:///:memory:") == "sqlite"

    with pytest.raises(ValueError):
        detect_database_dialect("mysql://user:pass@host/db")


def test_legacy_sqlite_migration_preserves_rows_and_health_reports_dialect(tmp_path: Path) -> None:
    """Pre-Phase-A teler_calls tables upgrade safely without losing existing call rows."""
    legacy_db = (tmp_path / "legacy.db").resolve()
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE teler_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            internal_call_id TEXT NOT NULL UNIQUE,
            idempotency_key TEXT NOT NULL UNIQUE,
            provider_call_id TEXT UNIQUE,
            stream_id TEXT,
            to_number_sha256 TEXT NOT NULL,
            to_number_masked TEXT NOT NULL,
            from_number TEXT NOT NULL,
            language TEXT NOT NULL,
            status TEXT NOT NULL,
            consent_granted INTEGER NOT NULL,
            is_sandbox INTEGER NOT NULL DEFAULT 1,
            duration_secs INTEGER,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        INSERT INTO teler_calls (
            internal_call_id, idempotency_key, provider_call_id, stream_id,
            to_number_sha256, to_number_masked, from_number, language, status,
            consent_granted, is_sandbox, duration_secs, error_message, created_at, updated_at
        ) VALUES (
            'old-1', 'old-idem-1', 'cs_old_1', NULL,
            'abc', '****1122', '+918000000000', 'en-IN', 'completed',
            1, 1, 25, NULL, '2026-12-17T10:00:00+00:00', '2026-12-17T10:00:25+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    db_url = f"sqlite:///{legacy_db.as_posix()}"
    store = get_call_store(db_url)
    calls, total = store.list_calls()
    assert total == 1
    assert calls[0].internal_call_id == "old-1"
    assert calls[0].trigger_source == "sandbox"

    store.update_call_summary(call_id="cs_old_1", summary_text="Legacy summary added")
    updated = store.get_call_by_provider_id("cs_old_1")
    assert updated is not None
    assert updated.summary_text == "Legacy summary added"

    settings = Settings(_env_file=None, app_env="test", database_url=db_url, log_level="WARNING")
    app = create_app(settings=settings)
    with TestClient(app) as client:
        ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"]["database"] == "sqlite"
