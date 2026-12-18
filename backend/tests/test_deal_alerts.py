"""Tests for AI Price Drop & Match Deal Alerts: matcher, voice tool, events, and admin API."""

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.agents.marketplace_tools import build_marketplace_tools
from app.config import Settings
from app.database import get_call_store
from app.database.deal_matcher import ListingMatchCandidate, alert_matches_listing
from main import create_app

TEST_EVENT_KEY = "test-deal-event-key"
TEST_EVENT_SECRET = "test-deal-event-secret"
TEST_ADMIN_KEY = "test-admin-deal-key-32-chars-xyz"
TEST_VERIFIED_TO = "+919876543210"
TEST_OTHER_BUYER = "+919900112233"


def _make_app(tmp_path: Path, *, sandbox_only: bool = True):
    db_path = (tmp_path / "deal_alerts.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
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
        rusti_marketplace_base_url="https://rusti.test",
        rusti_assistant_api_key="test-assistant-key",
        max_calls_per_number_per_day=5,
        call_cooldown_minutes=0,
    )
    return create_app(settings=settings), settings, db_url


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


def _post_catalog_event(client: TestClient, event_id: str, event_type: str, metadata: dict) -> dict:
    ts = str(int(datetime.now(timezone.utc).timestamp()))
    idem = f"idem_{event_id}"
    payload = {
        "eventId": event_id,
        "eventType": event_type,
        "customerId": "catalog_seller_1",
        "timestamp": ts,
        "idempotencyKey": idem,
        "callingPolicy": {
            "consentGranted": False,
            "optedOut": False,
            "reason": "catalog_deal_alert_match",
        },
        "metadata": metadata,
    }
    raw = json.dumps(payload).encode("utf-8")
    headers = _sign_event(raw, ts)
    headers["x-event-id"] = event_id
    headers["x-idempotency-key"] = idem
    resp = client.post("/api/events", content=raw, headers=headers)
    assert resp.status_code == 202, resp.text
    return resp.json()


def test_deal_matcher_city_synonyms_price_and_word_boundaries() -> None:
    iphone_listing = ListingMatchCandidate(
        title="Apple iPhone 13 128GB Blue",
        description="Clean single-owner device",
        brand="Apple",
        category_slug="mobiles",
        category_name="Mobiles",
        location="Bengaluru",
        price=32000.0,
    )
    macbook_listing = ListingMatchCandidate(
        title="Apple MacBook Air M1",
        description="Used laptop in good shape",
        brand="Apple",
        category_slug="electronics",
        category_name="Electronics",
        location="Bengaluru",
        price=48000.0,
    )

    assert alert_matches_listing(
        alert_query="phone",
        alert_category_slug="mobiles",
        alert_location="Bangalore",
        alert_max_price=35000.0,
        listing=iphone_listing,
    )
    assert not alert_matches_listing(
        alert_query="iphone 13",
        alert_category_slug="mobiles",
        alert_location="Bangalore",
        alert_max_price=25000.0,
        listing=iphone_listing,
    )
    assert not alert_matches_listing(
        alert_query="ac",
        alert_category_slug=None,
        alert_location="Bengaluru",
        alert_max_price=None,
        listing=macbook_listing,
    )
    assert not alert_matches_listing(
        alert_query="iphone",
        alert_category_slug="mobiles",
        alert_location="Mumbai",
        alert_max_price=40000.0,
        listing=iphone_listing,
    )


def test_voice_tool_creates_price_match_alert_and_respects_dnd(tmp_path: Path) -> None:
    _, settings, db_url = _make_app(tmp_path, sandbox_only=True)
    tools = build_marketplace_tools(
        settings,
        caller_phone=TEST_VERIFIED_TO,
        caller_language="kn-IN",
    )
    alert_tool = next(t for t in tools if t.name == "create_price_match_alert")

    captured: list[dict] = []

    class _FakeParams:
        def __init__(self, arguments: dict) -> None:
            self.arguments = arguments

        async def result_callback(self, result: dict) -> None:
            captured.append(result)

    asyncio.run(
        alert_tool.handler(
            _FakeParams(
                {
                    "query": "iPhone 13",
                    "max_price": 35000,
                    "location": "Bengaluru",
                    "category": "mobiles",
                }
            )
        )
    )
    assert len(captured) == 1
    assert captured[0]["saved"] is True
    assert captured[0]["created"] is True
    assert TEST_VERIFIED_TO not in json.dumps(captured[0])

    # DND blocks future voice alert creation
    store = get_call_store(db_url)
    store.add_opt_out(phone_number=TEST_VERIFIED_TO, reason="DND test")
    asyncio.run(alert_tool.handler(_FakeParams({"query": "Enfield Classic", "max_price": 120000})))
    assert captured[1]["saved"] is False
    assert "Do-Not-Call" in captured[1]["error"]


def test_listing_created_and_price_dropped_trigger_callbacks_and_admin_apis(tmp_path: Path) -> None:
    app, _settings, db_url = _make_app(tmp_path, sandbox_only=True)
    admin_headers = {"x-admin-api-key": TEST_ADMIN_KEY}

    with TestClient(app) as client:
        # 1. Admin creates Deal Alert for verified buyer & non-verified buyer
        r1 = client.post(
            "/api/admin/alerts",
            headers=admin_headers,
            json={
                "to_number": TEST_VERIFIED_TO,
                "query": "iPhone 13",
                "location": "Bangalore",
                "max_price": 35000,
                "language": "en-IN",
            },
        )
        assert r1.status_code == 201, r1.text
        alert_verified = r1.json()
        assert TEST_VERIFIED_TO not in json.dumps(alert_verified)
        assert alert_verified["status"] == "active"

        r2 = client.post(
            "/api/admin/alerts",
            headers=admin_headers,
            json={
                "to_number": TEST_OTHER_BUYER,
                "query": "Royal Enfield",
                "location": "Mumbai",
                "max_price": 130000,
                "language": "hi-IN",
            },
        )
        assert r2.status_code == 201

        ov = client.get("/api/admin/overview", headers=admin_headers).json()
        assert ov["active_alerts"] == 2

        # 2. New listing above max_price (Rs 42000 > Rs 35000) does NOT trigger callback
        ev1 = _post_catalog_event(
            client,
            "evt_list_above_1",
            "listing.created",
            {
                "productId": "prod_iphone_1",
                "title": "Apple iPhone 13 128GB",
                "brand": "Apple",
                "categorySlug": "mobiles",
                "categoryName": "Mobiles",
                "location": "Bengaluru",
                "price": 42000,
            },
        )
        assert ev1["status"] == "no_matching_deal_alerts"

        # 3. Seller drops price to Rs 33500 -> triggers callback and marks alert triggered
        ev2 = _post_catalog_event(
            client,
            "evt_drop_match_2",
            "listing.price_dropped",
            {
                "productId": "prod_iphone_1",
                "title": "Apple iPhone 13 128GB",
                "brand": "Apple",
                "categorySlug": "mobiles",
                "categoryName": "Mobiles",
                "location": "Bengaluru",
                "price": 33500,
                "previousPrice": 42000,
            },
        )
        assert ev2["status"] == "deal_alert_calls_scheduled"

        sched = client.get("/api/admin/scheduled-calls", headers=admin_headers).json()
        assert sched["total"] == 1
        assert "33500" in (sched["scheduled_calls"][0]["context_note"] or "")
        assert "42000" in (sched["scheduled_calls"][0]["context_note"] or "")

        alerts_resp = client.get("/api/admin/alerts", headers=admin_headers).json()
        by_id = {a["alert_id"]: a for a in alerts_resp["alerts"]}
        assert by_id[alert_verified["alert_id"]]["status"] == "triggered"
        assert by_id[alert_verified["alert_id"]]["matched_price"] == 33500.0
        assert TEST_VERIFIED_TO not in json.dumps(alerts_resp)
        assert TEST_OTHER_BUYER not in json.dumps(alerts_resp)

        # 4. Sandbox filter protects non-verified number (leaves alert active)
        ev3 = _post_catalog_event(
            client,
            "evt_list_sandbox_3",
            "listing.created",
            {
                "productId": "prod_bike_1",
                "title": "Royal Enfield Classic 350",
                "categorySlug": "bikes",
                "location": "Mumbai",
                "price": 120000,
            },
        )
        assert ev3["status"] == "skipped_sandbox_filter"

        # 5. Admin cancel works
        other_id = r2.json()["alert_id"]
        cancel_res = client.post(f"/api/admin/alerts/{other_id}/cancel", headers=admin_headers)
        assert cancel_res.status_code == 200
        assert cancel_res.json()["status"] == "cancelled"

        # Verify raw store persists DND safety
        assert get_call_store(db_url).list_deal_alerts()[1] == 2
