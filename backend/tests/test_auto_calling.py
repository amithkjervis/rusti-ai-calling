"""Tests for Phase B automatic app-interaction calling policy, debounce merging, and IST hours."""

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.database import get_call_store
from app.services.auto_caller import compute_auto_call_schedule_utc
from app.telephony import CallScheduler, TelerClient
from main import create_app

TEST_EVENT_KEY = "test-auto-event-key"
TEST_EVENT_SECRET = "test-auto-event-secret"
TEST_ADMIN_KEY = "test-admin-key-at-least-32-chars-xyz"
TEST_VERIFIED_TO = "+919876543210"


def _sign_event(body: bytes, ts: str) -> dict[str, str]:
    sig = hmac.new(
        TEST_EVENT_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "x-calling-api-key": TEST_EVENT_KEY,
        "x-calling-timestamp": ts,
        "x-calling-signature": f"sha256={sig}",
    }


def _make_auto_app(
    tmp_path: Path,
    *,
    sandbox_only: bool = True,
    debounce_secs: int = 0,
):
    db_path = (tmp_path / "auto_calling.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="INFO",
        database_url=db_url,
        sarvam_api_key="test-sarvam-key",
        teler_api_key="test-teler-key",
        teler_webhook_secret="test-teler-webhook-secret",
        teler_flow_token="static-flow-token-at-least-32-characters-long",
        teler_outbound_flow_secret="outbound-flow-secret-at-least-32-characters",
        teler_app_id="va_6A7EN0RM2N9VDVZVP18X2CSRV5",
        teler_from_number="+918065000000",
        teler_public_base_url="https://sandbox.rusti.test",
        teler_sandbox_verified_to_number=TEST_VERIFIED_TO,
        teler_sandbox_only=sandbox_only,
        admin_dashboard_api_key=TEST_ADMIN_KEY,
        calling_event_api_key=TEST_EVENT_KEY,
        calling_event_hmac_secret=TEST_EVENT_SECRET,
        auto_call_enabled=True,
        auto_call_debounce_secs=debounce_secs,
        auto_call_registration_delay_secs=debounce_secs,
        max_calls_per_number_per_day=5,
        call_cooldown_minutes=0,
    )
    app = create_app(settings=settings)
    return app, settings, db_url


def test_auto_calling_debounce_merge_and_dispatch(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Multiple rapid interactions merge into one debounced scheduled call with combined context."""
    caplog.set_level(logging.INFO, logger="rusti_calling")
    app, settings, db_url = _make_auto_app(tmp_path, sandbox_only=True, debounce_secs=0)

    def _post_event(client: TestClient, event_id: str, etype: str, meta: dict) -> dict:
        ts = str(int(datetime.now(timezone.utc).timestamp()))
        payload = {
            "eventId": event_id,
            "eventType": etype,
            "customerId": "cust-101",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "idempotencyKey": f"idem:{event_id}",
            "callingPolicy": {
                "consentGranted": True,
                "optedOut": False,
                "phoneNumber": TEST_VERIFIED_TO,
            },
            "metadata": meta,
        }
        raw = json.dumps(payload).encode("utf-8")
        headers = _sign_event(raw, ts)
        headers["x-event-id"] = event_id
        headers["x-idempotency-key"] = f"idem:{event_id}"
        resp = client.post("/api/events", content=raw, headers=headers)
        assert resp.status_code == 202
        return resp.json()

    with TestClient(app) as client:
        r1 = _post_event(client, "evt_reg_1", "customer.registered", {"city": "Bengaluru", "name": "Asha"})
        r2 = _post_event(client, "evt_src_1", "product.searched", {"query": "HP laptop"})
        r3 = _post_event(client, "evt_src_2", "product.viewed", {"title": "iPhone 15"})

    assert r1["status"] == "auto_call_scheduled"
    assert r1["policyVerified"] is True
    assert r2["status"] == "auto_call_merged"
    assert r3["status"] == "auto_call_merged"

    store = get_call_store(db_url)
    jobs, total_jobs = store.list_scheduled_calls()
    assert total_jobs == 1  # Merged into a single call!
    job = jobs[0]
    assert job.trigger_source == "auto_event"
    assert job.customer_name == "Asha"
    assert "Bengaluru" in (job.context_note or "")
    assert "HP laptop" in (job.context_note or "")
    assert "iPhone 15" in (job.context_note or "")

    # Verify logs contain zero raw phone numbers
    all_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert TEST_VERIFIED_TO not in all_logs

    # Dispatch via scheduler at noon IST (06:30 UTC)
    outbound_sent: list[dict] = []

    def teler_handler(request: httpx.Request) -> httpx.Response:
        outbound_sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"call_id": "cs_auto_1", "status": "initiated"})

    client_mock = TelerClient(api_key="test-teler-key", transport=httpx.MockTransport(teler_handler))
    scheduler = CallScheduler(settings, client=client_mock)
    # Make scheduled_for due at noon IST on a fixed timestamp
    processed = asyncio.run(
        scheduler.process_due_calls_once(
            now_utc=datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)
        )
    )
    assert processed == 1
    assert len(outbound_sent) == 1
    assert outbound_sent[0]["to_number"] == TEST_VERIFIED_TO


def test_auto_calling_opt_out_no_consent_and_ist_hours_shift(tmp_path: Path) -> None:
    """Opt-outs, missing consent, and out-of-hours timing must be strictly enforced."""
    app, _settings, db_url = _make_auto_app(tmp_path, sandbox_only=False, debounce_secs=60)

    def _send(client: TestClient, event_id: str, policy: dict) -> dict:
        ts = str(int(datetime.now(timezone.utc).timestamp()))
        payload = {
            "eventId": event_id,
            "eventType": "product.searched",
            "customerId": "cust-202",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "idempotencyKey": f"idem:{event_id}",
            "callingPolicy": policy,
            "metadata": {"query": "cars"},
        }
        raw = json.dumps(payload).encode("utf-8")
        headers = _sign_event(raw, ts)
        headers["x-event-id"] = event_id
        headers["x-idempotency-key"] = f"idem:{event_id}"
        return client.post("/api/events", content=raw, headers=headers).json()

    with TestClient(app) as client:
        no_consent = _send(
            client,
            "evt_nc",
            {"consentGranted": False, "optedOut": False, "phoneNumber": "+919900112233"},
        )
        assert no_consent["status"] == "skipped_no_consent"

        opt_out = _send(
            client,
            "evt_oo",
            {"consentGranted": True, "optedOut": True, "phoneNumber": "+919900112233"},
        )
        assert opt_out["status"] == "blocked_opted_out"

        # Subsequent event even with consent=True must stay blocked by persistent do_not_call
        after_oo = _send(
            client,
            "evt_after_oo",
            {"consentGranted": True, "optedOut": False, "phoneNumber": "+919900112233"},
        )
        assert after_oo["status"] == "blocked_opted_out"

    store = get_call_store(db_url)
    assert store.is_opted_out("+919900112233") is True
    assert store.list_scheduled_calls()[1] == 0

    # 22:30 IST = 17:00 UTC -> shifts to next day 09:00 IST = 03:30 UTC
    late_utc = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
    shifted = compute_auto_call_schedule_utc(
        now_utc=late_utc,
        delay_secs=120,
        start_hour_ist=9,
        end_hour_ist=21,
    )
    assert shifted == datetime(2026, 12, 19, 3, 30, tzinfo=timezone.utc)
