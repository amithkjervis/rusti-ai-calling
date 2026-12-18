"""Tests for Phase A Admin Dashboard APIs, scheduled calling queue, DND, and context injection."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx

from app.agents import build_initial_messages
from app.api.teler import get_teler_client
from app.config import Settings
from app.database import get_call_store
from app.telephony import CallScheduler, TelerClient, is_within_ist_calling_hours
from main import create_app

TEST_ADMIN_KEY = "test-admin-dashboard-key-32chars-xyz"
TEST_TELER_KEY = "test-teler-api-key-never-leak"
TEST_WEBHOOK_SECRET = "test-teler-webhook-secret-value"
TEST_STATIC_FLOW_TOKEN = "static-flow-token-at-least-32-characters-long"
TEST_OUTBOUND_FLOW_SECRET = "outbound-flow-secret-at-least-32-characters"
TEST_FROM_NUMBER = "+918065000000"
TEST_VERIFIED_TO = "+919876543210"
TEST_EVENT_KEY = "test-event-api-key"
TEST_EVENT_SECRET = "test-event-hmac-secret"


def _make_admin_app(
    tmp_path: Path,
    *,
    admin_key: str | None = TEST_ADMIN_KEY,
    sandbox_only: bool = True,
    mock_calls: list[dict] | None = None,
):
    db_path = (tmp_path / "admin_test.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
        database_url=db_url,
        sarvam_api_key="test-sarvam-key",
        teler_api_key=TEST_TELER_KEY,
        teler_webhook_secret=TEST_WEBHOOK_SECRET,
        teler_flow_token=TEST_STATIC_FLOW_TOKEN,
        teler_outbound_flow_secret=TEST_OUTBOUND_FLOW_SECRET,
        teler_app_id="va_6A7EN0RM2N9VDVZVP18X2CSRV5",
        teler_from_number=TEST_FROM_NUMBER,
        teler_public_base_url="https://sandbox.rusti.test",
        teler_sandbox_verified_to_number=TEST_VERIFIED_TO,
        teler_sandbox_only=sandbox_only,
        admin_dashboard_api_key=admin_key,
        calling_event_api_key=TEST_EVENT_KEY,
        calling_event_hmac_secret=TEST_EVENT_SECRET,
        max_calls_per_number_per_day=10,
        call_cooldown_minutes=0,
    )
    app = create_app(settings=settings)
    recorded = mock_calls if mock_calls is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded.append(body)
        idx = len(recorded)
        return httpx.Response(202, json={"call_id": f"cs_admin_{idx}", "status": "initiated"})

    mock_client = TelerClient(
        api_key=TEST_TELER_KEY,
        transport=httpx.MockTransport(handler),
    )
    app.dependency_overrides[get_teler_client] = lambda: mock_client
    return app, settings, db_url, mock_client, recorded


def test_admin_auth_fail_closed_and_unauthorized_rejected(tmp_path: Path) -> None:
    """Admin routes must return 503 if unconfigured and 401 on missing/wrong API key."""
    unconfigured_app, _, _, _, _ = _make_admin_app(tmp_path / "unconf", admin_key=None)
    with TestClient(unconfigured_app) as client:
        assert client.get("/api/admin/overview").status_code == 503

    app, _, _, _, _ = _make_admin_app(tmp_path / "auth")
    with TestClient(app) as client:
        assert client.get("/api/admin/overview").status_code == 401
        assert (
            client.get("/api/admin/overview", headers={"x-admin-api-key": "wrong-key"}).status_code
            == 401
        )
        ok = client.get("/api/admin/overview", headers={"x-admin-api-key": TEST_ADMIN_KEY})
        assert ok.status_code == 200
        assert ok.json()["sandbox_only"] is True
        assert ok.json()["teler_ready"] is True


def test_manual_schedule_cancel_and_scheduler_dispatch(tmp_path: Path) -> None:
    """Scheduled calls must validate safeguards, support cancellation, and dispatch cleanly when due."""
    mock_calls: list[dict] = []
    app, settings, db_url, mock_client, _ = _make_admin_app(tmp_path, mock_calls=mock_calls)
    headers = {"x-admin-api-key": TEST_ADMIN_KEY}

    due_time = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    future_time = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()

    with TestClient(app) as client:
        # Unverified sandbox number blocked
        bad_num = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": "+919999900000",
                "consent_granted": True,
                "call_now": False,
                "scheduled_for": due_time,
            },
        )
        assert bad_num.status_code == 403

        # Missing consent blocked
        no_consent = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": False,
                "call_now": False,
                "scheduled_for": due_time,
            },
        )
        assert no_consent.status_code == 403

        # Valid due scheduled call
        sched_due = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": TEST_VERIFIED_TO,
                "customer_name": "Ananya",
                "language": "auto",
                "context_note": "Follow up on HP laptop search",
                "consent_granted": True,
                "call_now": False,
                "scheduled_for": due_time,
            },
        )
        assert sched_due.status_code == 201
        job_due = sched_due.json()["scheduled_call"]
        assert TEST_VERIFIED_TO not in json.dumps(job_due)
        assert job_due["to_number_masked"].endswith("3210")
        assert job_due["status"] == "scheduled"

        # Valid future job that gets cancelled
        sched_cancel = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "call_now": False,
                "scheduled_for": future_time,
            },
        )
        assert sched_cancel.status_code == 201
        cancel_id = sched_cancel.json()["scheduled_call"]["job_id"]
        cancelled = client.post(f"/api/admin/scheduled-calls/{cancel_id}/cancel", headers=headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        # Run one scheduler tick
        scheduler = CallScheduler(settings, client=mock_client)
        processed = asyncio.run(scheduler.process_due_calls_once())
        assert processed == 1
        assert len(mock_calls) == 1

        # Verify job marked dispatched and linked call exists
        jobs_resp = client.get("/api/admin/scheduled-calls", headers=headers)
        assert jobs_resp.status_code == 200
        jobs_by_id = {j["job_id"]: j for j in jobs_resp.json()["scheduled_calls"]}
        assert jobs_by_id[job_due["job_id"]]["status"] == "dispatched"
        assert jobs_by_id[job_due["job_id"]]["linked_internal_call_id"]

        # Update summary and confirm GET /api/admin/calls returns context & summary
        store = get_call_store(db_url)
        store.update_call_summary(
            call_id="cs_admin_1",
            summary_text="2 message(s) — Caller: HP laptop? | Rusti: ₹24,000 in Bengaluru.",
        )
        calls_resp = client.get("/api/admin/calls", headers=headers)
        assert calls_resp.status_code == 200
        call_item = calls_resp.json()["calls"][0]
        assert call_item["trigger_source"] == "manual"
        assert "HP laptop" in call_item["context_note"]
        assert "2 message(s)" in call_item["summary_text"]


def test_immediate_call_do_not_call_and_events_listing(tmp_path: Path) -> None:
    """Admin immediate call, DND blocking, events list, and prompt context injection must work."""
    mock_calls: list[dict] = []
    app, _settings, _db_url, _client, _ = _make_admin_app(
        tmp_path,
        sandbox_only=False,
        mock_calls=mock_calls,
    )
    headers = {"x-admin-api-key": TEST_ADMIN_KEY}

    # Seed one signed activity event
    event_body = json.dumps(
        {
            "eventId": "evt_admin_1",
            "eventType": "customer.registered",
            "customerId": "cust_42",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "idempotencyKey": "reg:cust_42",
            "callingPolicy": {"consentGranted": True, "optedOut": False},
            "metadata": {"city": "Bengaluru"},
        }
    ).encode("utf-8")
    ts = str(int(datetime.now(timezone.utc).timestamp()))
    sig = hmac.new(
        TEST_EVENT_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + event_body,
        hashlib.sha256,
    ).hexdigest()

    with TestClient(app) as client:
        ev_post = client.post(
            "/api/events",
            content=event_body,
            headers={
                "x-calling-api-key": TEST_EVENT_KEY,
                "x-calling-timestamp": ts,
                "x-calling-signature": f"sha256={sig}",
                "x-event-id": "evt_admin_1",
                "x-idempotency-key": "reg:cust_42",
            },
        )
        assert ev_post.status_code == 202

        ev_list = client.get("/api/admin/events", headers=headers)
        assert ev_list.status_code == 200
        assert ev_list.json()["total"] == 1
        assert ev_list.json()["events"][0]["event_type"] == "customer.registered"

        # Immediate manual call in non-sandbox mode
        imm = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": "+919988776655",
                "customer_name": "Ravi",
                "language": "kn-IN",
                "context_note": "New registration welcome",
                "consent_granted": True,
                "call_now": True,
            },
        )
        assert imm.status_code == 201
        assert imm.json()["mode"] == "immediate"
        assert imm.json()["dispatched_call"]["provider_call_id"] == "cs_admin_1"

        # Add number to Do-Not-Call list and verify future call is blocked (403)
        dnd = client.post(
            "/api/admin/opt-outs",
            headers=headers,
            json={"phone_number": "+919988776655", "reason": "Requested opt-out"},
        )
        assert dnd.status_code == 201
        blocked = client.post(
            "/api/admin/scheduled-calls",
            headers=headers,
            json={
                "to_number": "+919988776655",
                "consent_granted": True,
                "call_now": True,
            },
        )
        assert blocked.status_code == 403

        # Remove from DND
        sha = dnd.json()["phone_sha256"]
        assert client.delete(f"/api/admin/opt-outs/{sha}", headers=headers).status_code == 200

    # Prompt context injection & IST hours check
    msgs = build_initial_messages(
        "auto",
        live_marketplace_enabled=True,
        call_context_note="Searched for Audi A4 in Bengaluru",
    )
    assert "Searched for Audi A4 in Bengaluru" in msgs[0]["content"]
    assert is_within_ist_calling_hours(
        datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc),  # 11:30 IST
        9,
        21,
    ) is True
    assert is_within_ist_calling_hours(
        datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc),  # 23:30 IST
        9,
        21,
    ) is False


def test_stale_dispatching_recovery_and_live_sandbox_flag(tmp_path: Path) -> None:
    """Stale dispatching rows recover to scheduled on startup and obey live sandbox setting."""
    from sqlalchemy import update
    from app.database.engine import SCHEDULED_CALLS, get_cached_engine

    mock_calls: list[dict] = []
    _app, settings, db_url, mock_client, _ = _make_admin_app(
        tmp_path,
        sandbox_only=False,
        mock_calls=mock_calls,
    )
    store = get_call_store(db_url)
    job = store.create_scheduled_call(
        to_number="+919988776655",
        customer_name="Kiran",
        language="auto",
        scheduled_for=datetime.now(timezone.utc) - timedelta(seconds=10),
        trigger_source="manual",
        context_note="Follow up",
        consent_granted=True,
        is_sandbox=True,
    )
    claimed = store.claim_due_scheduled_calls()
    assert len(claimed) == 1

    # Simulate stale dispatching timestamp from before server restart
    engine, _ = get_cached_engine(db_url)
    stale_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    with engine.begin() as conn:
        conn.execute(
            update(SCHEDULED_CALLS)
            .where(SCHEDULED_CALLS.c.job_id == job.job_id)
            .values(updated_at=stale_iso)
        )

    assert store.recover_stale_dispatching_calls(stale_after_secs=120) == 1
    scheduler = CallScheduler(settings, client=mock_client)
    assert asyncio.run(scheduler.process_due_calls_once()) == 1
    assert len(mock_calls) == 1
