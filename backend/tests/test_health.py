"""Tests for root and health endpoints."""

import socket
import time

from fastapi.testclient import TestClient
import httpx

from app.config import Settings
from main import create_app


def _make_test_client() -> TestClient:
    """Create a TestClient with isolated test settings."""
    test_settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
    )
    app = create_app(settings=test_settings)
    return TestClient(app)


def test_root_endpoint() -> None:
    """Root endpoint should return service metadata and links."""
    client = _make_test_client()
    response = client.get("/")

    assert response.status_code == 200
    payload = response.json()
    assert payload["service"] == "Rusti AI Calling Assistant"
    assert payload["status"] == "running"
    assert payload["version"] == "0.1.0"
    assert payload["environment"] == "test"
    assert payload["docs_url"] == "/docs"
    assert payload["health_url"] == "/health"


def test_health_endpoint() -> None:
    """Health endpoint should return ok liveness status and UTC timestamp."""
    client = _make_test_client()
    response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "Rusti AI Calling Assistant"
    assert "timestamp" in payload


def test_readiness_endpoint() -> None:
    """Readiness endpoint should report configuration ok and unconfigured Phase 3+ providers."""
    client = _make_test_client()
    response = client.get("/health/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["checks"]["configuration"] == "ok"
    assert payload["checks"]["sarvam_stt_tts"] == "not_configured"
    assert payload["checks"]["llm_provider"] == "not_configured"
    assert payload["checks"]["teler_telephony"] == "not_configured"
    assert payload["checks"]["exotel_telephony"] == "not_configured"


def test_teler_settings_frejun_fallback_and_readiness(monkeypatch) -> None:
    """FREJUN_API_KEY should populate teler_api_key and /health/ready should reflect Teler status."""
    monkeypatch.setenv("FREJUN_API_KEY", "test-frejun-key-do-not-print")
    monkeypatch.delenv("TELER_API_KEY", raising=False)

    partial_settings = Settings(_env_file=None, app_env="test", debug=False, log_level="WARNING")
    assert partial_settings.teler_api_key is not None
    assert partial_settings.teler_api_key.get_secret_value() == "test-frejun-key-do-not-print"
    assert partial_settings.teler_stream_sample_rate == 16000
    assert partial_settings.teler_chunk_size_ms == 400
    assert partial_settings.has_teler_telephony is False

    partial_client = TestClient(create_app(settings=partial_settings))
    partial_ready = partial_client.get("/health/ready")
    assert partial_ready.status_code == 200
    assert partial_ready.json()["checks"]["teler_telephony"] == "not_configured"

    full_settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
        teler_webhook_secret="test-teler-webhook-secret",
        teler_outbound_flow_secret="test-teler-outbound-flow-secret-32chars",
        teler_from_number="+918012345678",
        teler_public_base_url="https://sandbox.example.com/",
        teler_stream_sample_rate=8000,
        teler_chunk_size_ms=200,
    )
    assert full_settings.teler_api_key is not None
    assert full_settings.teler_api_key.get_secret_value() == "test-frejun-key-do-not-print"
    assert full_settings.teler_public_base_url == "https://sandbox.example.com"
    assert full_settings.teler_stream_sample_rate == 8000
    assert full_settings.teler_chunk_size_ms == 200
    assert full_settings.has_teler_telephony is True

    full_client = TestClient(create_app(settings=full_settings))
    full_ready = full_client.get("/health/ready")
    assert full_ready.status_code == 200
    assert full_ready.json()["checks"]["teler_telephony"] == "configured"


def test_health_responds_within_two_seconds_without_external_network(monkeypatch) -> None:
    """GET /health and /health/ready must return within 2s without external API calls."""

    def _forbid_external_network(*_args, **_kwargs):
        raise AssertionError("Health endpoints must not perform external network calls.")

    test_settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
        sarvam_api_key="test-sarvam-key",
        rusti_marketplace_base_url="http://192.0.2.1:3000",
        rusti_assistant_api_key="test-marketplace-key",
    )

    with TestClient(create_app(settings=test_settings)) as client:
        monkeypatch.setattr(socket.socket, "connect", _forbid_external_network)
        monkeypatch.setattr(httpx.AsyncClient, "request", _forbid_external_network)
        monkeypatch.setattr(httpx.Client, "request", _forbid_external_network)

        start = time.monotonic()
        health_resp = client.get("/health")
        ready_resp = client.get("/health/ready")
        elapsed = time.monotonic() - start

    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"
    assert ready_resp.status_code == 200
    assert ready_resp.json()["checks"]["rusti_marketplace"] == "configured"
    assert elapsed < 2.0
