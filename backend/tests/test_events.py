"""Tests for Phase 4A.1 secure Rusti activity event receiver."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import socket

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.database import get_event_store
from main import create_app

TEST_API_KEY = "test-calling-api-key-1234567890"
TEST_HMAC_SECRET = "test-calling-hmac-secret-abcdef"


def _make_event_client(
    tmp_path: Path,
    *,
    api_key: str | None = TEST_API_KEY,
    hmac_secret: str | None = None,
    tolerance_secs: int = 300,
) -> tuple[TestClient, str]:
    db_url = f"sqlite:///{(tmp_path / 'events_test.db').as_posix()}"
    settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="INFO",
        database_url=db_url,
        calling_event_api_key=api_key,
        calling_event_hmac_secret=hmac_secret,
        calling_event_timestamp_tolerance_secs=tolerance_secs,
    )
    app = create_app(settings=settings)
    return TestClient(app), db_url


def _sign_body(secret: str, timestamp: str, raw_body: bytes) -> str:
    msg = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _sample_payload(
    *,
    event_id: str = "evt_001",
    idempotency_key: str = "idem_001",
    customer_id: str = "cust-private-9988",
    event_type: str = "order.placed",
    calling_policy: dict | None = None,
) -> dict:
    return {
        "eventId": event_id,
        "eventType": event_type,
        "customerId": customer_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "idempotencyKey": idempotency_key,
        "callingPolicy": calling_policy
        if calling_policy is not None
        else {
            "eligible": True,
            "allowed": True,
            "consentGranted": True,
            "optedOut": False,
        },
        "metadata": {"orderId": "ord-123", "totalInr": 2500},
    }


def _signed_headers(
    *,
    raw_body: bytes,
    event_id: str = "evt_001",
    idempotency_key: str = "idem_001",
    api_key: str = TEST_API_KEY,
    signing_secret: str = TEST_API_KEY,
    timestamp: str | None = None,
) -> dict[str, str]:
    ts = timestamp or str(int(datetime.now(timezone.utc).timestamp()))
    return {
        "Content-Type": "application/json",
        "x-calling-api-key": api_key,
        "x-calling-timestamp": ts,
        "x-calling-signature": _sign_body(signing_secret, ts, raw_body),
        "x-event-id": event_id,
        "x-idempotency-key": idempotency_key,
    }


def test_valid_signed_event_persists_and_initiates_no_call(tmp_path: Path, monkeypatch) -> None:
    """Valid signed event should return 202, persist metadata, and never initiate calls."""

    def _forbid_outbound(*_args, **_kwargs):
        raise AssertionError("Phase 4A.1 must not initiate phone calls or outbound requests.")

    client, db_url = _make_event_client(tmp_path)
    payload = _sample_payload()
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = _signed_headers(raw_body=raw_body)

    with client:
        monkeypatch.setattr(socket.socket, "connect", _forbid_outbound)
        monkeypatch.setattr(httpx.AsyncClient, "request", _forbid_outbound)
        monkeypatch.setattr(httpx.Client, "request", _forbid_outbound)
        response = client.post("/api/events", content=raw_body, headers=headers)

    assert response.status_code == 202
    body = response.json()
    assert body["accepted"] is True
    assert body["duplicate"] is False
    assert body["status"] == "accepted"
    assert body["eventId"] == "evt_001"
    assert body["idempotencyKey"] == "idem_001"
    assert body["eventType"] == "order.placed"
    assert body["callInitiated"] is False
    assert body["policyVerified"] is False
    assert body["consentRecorded"] is True
    assert body["optedOutRecorded"] is False

    store = get_event_store(db_url)
    assert store.count_events() == 1
    row = store.get_event_by_id("evt_001")
    assert row is not None
    assert row["call_initiated"] == 0
    assert row["policy_verified"] == 0
    assert row["consent_granted"] == 1
    assert row["opted_out"] == 0


def test_unconfigured_event_receiver_fails_closed(tmp_path: Path) -> None:
    """POST /api/events must return 503 if CALLING_EVENT_API_KEY is not configured."""
    client, db_url = _make_event_client(tmp_path, api_key=None)
    payload = _sample_payload()
    raw_body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers(raw_body=raw_body)

    with client:
        response = client.post("/api/events", content=raw_body, headers=headers)

    assert response.status_code == 503
    assert get_event_store(db_url).count_events() == 0


@pytest.mark.parametrize(
    "missing_header",
    [
        "x-calling-api-key",
        "x-calling-timestamp",
        "x-calling-signature",
        "x-event-id",
        "x-idempotency-key",
    ],
)
def test_missing_required_headers_rejected(tmp_path: Path, missing_header: str) -> None:
    """Missing any of the 5 authentication/tracking headers must return 401."""
    client, db_url = _make_event_client(tmp_path)
    payload = _sample_payload()
    raw_body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers(raw_body=raw_body)
    headers.pop(missing_header)

    with client:
        response = client.post("/api/events", content=raw_body, headers=headers)

    assert response.status_code == 401
    assert get_event_store(db_url).count_events() == 0


def test_invalid_api_key_and_signature_rejected(tmp_path: Path) -> None:
    """Invalid API key, invalid signature, and tampered body must all return 401."""
    client, db_url = _make_event_client(tmp_path, hmac_secret=TEST_HMAC_SECRET)
    payload = _sample_payload()
    raw_body = json.dumps(payload).encode("utf-8")

    bad_key_headers = _signed_headers(
        raw_body=raw_body,
        api_key="wrong-key",
        signing_secret=TEST_HMAC_SECRET,
    )
    bad_sig_headers = _signed_headers(
        raw_body=raw_body,
        signing_secret="wrong-hmac-secret",
    )
    valid_headers = _signed_headers(
        raw_body=raw_body,
        signing_secret=TEST_HMAC_SECRET,
    )
    tampered_body = json.dumps(_sample_payload(event_type="cart.abandoned")).encode("utf-8")

    with client:
        r1 = client.post("/api/events", content=raw_body, headers=bad_key_headers)
        r2 = client.post("/api/events", content=raw_body, headers=bad_sig_headers)
        r3 = client.post("/api/events", content=tampered_body, headers=valid_headers)
        r4 = client.post("/api/events", content=raw_body, headers=valid_headers)

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 401
    assert r4.status_code == 202
    assert get_event_store(db_url).count_events() == 1


def test_expired_and_future_timestamps_rejected(tmp_path: Path) -> None:
    """Timestamps outside the configured tolerance window must be rejected with 401."""
    client, db_url = _make_event_client(tmp_path, tolerance_secs=300)
    payload = _sample_payload()
    raw_body = json.dumps(payload).encode("utf-8")

    stale_ts = str(int((datetime.now(timezone.utc) - timedelta(seconds=305)).timestamp()))
    future_ts = str(int((datetime.now(timezone.utc) + timedelta(seconds=305)).timestamp()))
    valid_iso_ts = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()

    stale_headers = _signed_headers(raw_body=raw_body, timestamp=stale_ts)
    future_headers = _signed_headers(raw_body=raw_body, timestamp=future_ts)
    valid_iso_headers = _signed_headers(raw_body=raw_body, timestamp=valid_iso_ts)

    with client:
        r_stale = client.post("/api/events", content=raw_body, headers=stale_headers)
        r_future = client.post("/api/events", content=raw_body, headers=future_headers)
        r_valid = client.post("/api/events", content=raw_body, headers=valid_iso_headers)

    assert r_stale.status_code == 401
    assert r_future.status_code == 401
    assert r_valid.status_code == 202
    assert get_event_store(db_url).count_events() == 1


def test_duplicate_event_id_and_idempotency_key_rejected_safely(tmp_path: Path) -> None:
    """Duplicate eventId or idempotencyKey must return 409 without duplicate rows."""
    client, db_url = _make_event_client(tmp_path)

    p1 = _sample_payload(event_id="evt_dup_1", idempotency_key="idem_dup_1")
    b1 = json.dumps(p1).encode("utf-8")
    h1 = _signed_headers(raw_body=b1, event_id="evt_dup_1", idempotency_key="idem_dup_1")

    p2 = _sample_payload(event_id="evt_new_2", idempotency_key="idem_dup_1")
    b2 = json.dumps(p2).encode("utf-8")
    h2 = _signed_headers(raw_body=b2, event_id="evt_new_2", idempotency_key="idem_dup_1")

    p3 = _sample_payload(event_id="evt_dup_1", idempotency_key="idem_new_3")
    b3 = json.dumps(p3).encode("utf-8")
    h3 = _signed_headers(raw_body=b3, event_id="evt_dup_1", idempotency_key="idem_new_3")

    with client:
        first = client.post("/api/events", content=b1, headers=h1)
        replay = client.post("/api/events", content=b1, headers=h1)
        same_idem = client.post("/api/events", content=b2, headers=h2)
        same_event = client.post("/api/events", content=b3, headers=h3)

    assert first.status_code == 202
    for dup_resp in (replay, same_idem, same_event):
        assert dup_resp.status_code == 409
        dup_json = dup_resp.json()
        assert dup_json["accepted"] is False
        assert dup_json["duplicate"] is True
        assert dup_json["callInitiated"] is False

    assert get_event_store(db_url).count_events() == 1


def test_malformed_json_and_invalid_payloads_rejected(tmp_path: Path) -> None:
    """Validly signed malformed JSON, invalid schema fields, or header mismatches must fail."""
    client, db_url = _make_event_client(tmp_path)

    bad_json = b"{not-valid-json"
    bad_json_headers = _signed_headers(raw_body=bad_json)

    bad_schema = json.dumps(
        {
            "eventId": "evt_bad",
            "eventType": "order placed",  # spaces invalid
            "customerId": "cust-1",
            "timestamp": "not-a-timestamp",
            "idempotencyKey": "idem_bad",
            "callingPolicy": "not-an-object",
            "metadata": {},
        }
    ).encode("utf-8")
    bad_schema_headers = _signed_headers(
        raw_body=bad_schema,
        event_id="evt_bad",
        idempotency_key="idem_bad",
    )

    mismatch_body = json.dumps(_sample_payload(event_id="evt_real", idempotency_key="idem_real")).encode(
        "utf-8"
    )
    mismatch_headers = _signed_headers(
        raw_body=mismatch_body,
        event_id="evt_other",
        idempotency_key="idem_real",
    )

    with client:
        r_json = client.post("/api/events", content=bad_json, headers=bad_json_headers)
        r_schema = client.post("/api/events", content=bad_schema, headers=bad_schema_headers)
        r_mismatch = client.post("/api/events", content=mismatch_body, headers=mismatch_headers)

    assert r_json.status_code == 400
    assert r_schema.status_code == 422
    assert r_mismatch.status_code == 400
    assert get_event_store(db_url).count_events() == 0


def test_opt_out_preserved_and_logs_contain_no_secrets_or_customer_id(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Opt-out flags are preserved untrusted and logs never expose secrets or customerId."""
    caplog.set_level(logging.INFO, logger="rusti_calling")
    client, db_url = _make_event_client(tmp_path, hmac_secret=TEST_HMAC_SECRET)

    payload = _sample_payload(
        event_id="evt_optout",
        idempotency_key="idem_optout",
        customer_id="cust-secret-pii-42",
        calling_policy={
            "eligible": True,
            "allowed": True,
            "consentGranted": False,
            "optedOut": True,
        },
    )
    raw_body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers(
        raw_body=raw_body,
        event_id="evt_optout",
        idempotency_key="idem_optout",
        signing_secret=TEST_HMAC_SECRET,
    )

    with client:
        resp = client.post("/api/events", content=raw_body, headers=headers)

    assert resp.status_code == 202
    data = resp.json()
    assert data["policyVerified"] is False
    assert data["callInitiated"] is False
    assert data["consentRecorded"] is False
    assert data["optedOutRecorded"] is True

    row = get_event_store(db_url).get_event_by_id("evt_optout")
    assert row is not None
    assert row["opted_out"] == 1
    assert row["policy_verified"] == 0

    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert TEST_API_KEY not in log_text
    assert TEST_HMAC_SECRET not in log_text
    assert headers["x-calling-signature"] not in log_text
    assert "cust-secret-pii-42" not in log_text
