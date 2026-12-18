"""Tests for FreJun Teler flow, status webhook, WSS serializer, outbound client, and sandbox guard."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
from pipecat.frames.frames import (
    AudioRawFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputTransportMessageFrame,
)
from pydantic import ValidationError
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import pytest
from starlette.websockets import WebSocketDisconnect

from app.api.teler import get_teler_client
from app.config import Settings
from app.config.logging_filters import SensitiveQueryRedactionFilter
from app.database import get_call_store
import app.pipeline.voice_pipeline as voice_pipeline_mod
import app.api.teler as teler_api_mod
from app.telephony import (
    TelerClient,
    TelerClientError,
    TelerFrameSerializer,
    create_teler_outbound_flow_token,
)
from main import create_app

TEST_TELER_KEY = "test-teler-api-key-secret-001"
TEST_TELER_APP_ID = "va_6A7EN0RM2N9VDVZVP18X2CSRV5"
TEST_WEBHOOK_SECRET = "test-teler-webhook-secret-999"
TEST_STATIC_FLOW_TOKEN = "test-static-incoming-flow-token-32-chars-min"
TEST_OUTBOUND_FLOW_SECRET = "test-outbound-per-call-flow-hmac-secret-32"
TEST_FROM_NUMBER = "+918012340000"
TEST_VERIFIED_TO = "+919876543210"
TEST_PUBLIC_URL = "https://sandbox.rusti.test"


def _make_teler_app(
    tmp_path: Path,
    *,
    app_env: str = "test",
    webhook_secret: str | None = TEST_WEBHOOK_SECRET,
    flow_token: str | None = TEST_STATIC_FLOW_TOKEN,
    outbound_flow_secret: str | None = TEST_OUTBOUND_FLOW_SECRET,
    sample_rate: int = 16000,
    max_calls_per_day: int = 3,
    cooldown_minutes: int = 60,
    mock_calls: list[dict] | None = None,
):
    db_url = f"sqlite:///{(tmp_path / 'teler_test.db').as_posix()}"
    settings = Settings(
        _env_file=None,
        app_env=app_env,
        debug=False,
        log_level="INFO",
        database_url=db_url,
        sarvam_api_key="test-sarvam-key",
        frejun_api_key=TEST_TELER_KEY,
        teler_app_id=TEST_TELER_APP_ID,
        teler_webhook_secret=webhook_secret,
        teler_flow_token=flow_token,
        teler_outbound_flow_secret=outbound_flow_secret,
        teler_from_number=TEST_FROM_NUMBER,
        teler_public_base_url=TEST_PUBLIC_URL,
        teler_sandbox_verified_to_number=TEST_VERIFIED_TO,
        teler_stream_sample_rate=sample_rate,
        teler_outbound_sample_rate=8000,
        teler_chunk_size_ms=400,
        max_calls_per_number_per_day=max_calls_per_day,
        call_cooldown_minutes=cooldown_minutes,
    )
    app = create_app(settings=settings)

    if mock_calls is not None:

        def _handler(request: httpx.Request) -> httpx.Response:
            mock_calls.append(
                {
                    "method": request.method,
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(
                202,
                json={"call_id": f"cs_test_{len(mock_calls)}", "status": "queued"},
            )

        app.dependency_overrides[get_teler_client] = lambda: TelerClient(
            api_key=TEST_TELER_KEY,
            base_url=settings.teler_api_base_url,
            transport=httpx.MockTransport(_handler),
        )

    return app, settings, db_url


def _sign_teler_webhook(
    raw_body: bytes,
    *,
    secret: str = TEST_WEBHOOK_SECRET,
    timestamp: str | None = None,
) -> dict[str, str]:
    ts = timestamp or str(int(datetime.now(timezone.utc).timestamp()))
    msg = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Teler-Timestamp": ts,
        "X-Teler-Signature": sig,
    }


def test_teler_flow_endpoint_verifies_hmac_and_returns_signed_stream(tmp_path: Path) -> None:
    """POST /api/telephony/teler/flow should validate signature and return WSS stream JSON."""
    app, _settings, db_url = _make_teler_app(tmp_path, sample_rate=16000)
    raw_body = json.dumps(
        {
            "call_id": "cs_flow_123",
            "from_number": TEST_FROM_NUMBER,
            "to_number": TEST_VERIFIED_TO,
            "direction": "outbound",
        }
    ).encode("utf-8")

    with TestClient(app) as client:
        unauth = client.post("/api/telephony/teler/flow", content=raw_body)
        bad_sig = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Timestamp": "1797500000", "X-Teler-Signature": "0" * 64},
        )
        ok = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers=_sign_teler_webhook(raw_body),
        )

    assert unauth.status_code == 401
    assert bad_sig.status_code == 401
    assert ok.status_code == 200
    body = ok.json()
    assert body["action"] == "stream"
    assert body["chunk_size"] == 400
    assert body["sample_rate"] == "16k"
    assert body["ws_url"].startswith("wss://sandbox.rusti.test/api/telephony/teler/ws?")
    assert "call_id=cs_flow_123" in body["ws_url"]
    assert "token=" in body["ws_url"]

    stored = get_call_store(db_url).get_call_by_provider_id("cs_flow_123")
    assert stored is not None
    assert stored.status == "flow_requested"


def test_teler_status_webhook_hmac_and_deduplication(tmp_path: Path) -> None:
    """POST /api/telephony/teler/status should verify HMAC, persist status, and deduplicate."""
    app, _settings, db_url = _make_teler_app(tmp_path)
    payload_completed = json.dumps(
        {
            "call_id": "cs_status_1",
            "event": "call.completed",
            "status": "completed",
            "event_id": "evt_teler_1",
            "duration": 42,
        }
    ).encode("utf-8")

    stale_ts = str(int((datetime.now(timezone.utc) - timedelta(seconds=310)).timestamp()))
    with TestClient(app) as client:
        stale_resp = client.post(
            "/api/telephony/teler/status",
            content=payload_completed,
            headers=_sign_teler_webhook(payload_completed, timestamp=stale_ts),
        )
        first = client.post(
            "/api/telephony/teler/status",
            content=payload_completed,
            headers=_sign_teler_webhook(payload_completed),
        )
        dup = client.post(
            "/api/telephony/teler/status",
            content=payload_completed,
            headers=_sign_teler_webhook(payload_completed),
        )

    assert stale_resp.status_code == 401
    assert first.status_code == 200
    assert first.json()["duplicate"] is False
    assert first.json()["status"] == "completed"
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True

    store = get_call_store(db_url)
    assert store.count_call_events() == 1
    call_rec = store.get_call_by_provider_id("cs_status_1")
    assert call_rec is not None
    assert call_rec.status == "completed"
    assert call_rec.duration_secs == 42


def test_teler_frame_serializer_audio_resampling_and_clear() -> None:
    """TelerFrameSerializer should handle 16k/8k inbound, 16k->8k outbound TTS, and clear."""
    started_events: list[tuple[str | None, str | None]] = []
    serializer = TelerFrameSerializer(
        call_id="cs_ser_1",
        expected_app_id=TEST_TELER_APP_ID,
        params=TelerFrameSerializer.InputParams(
            audio_in_sample_rate=16000,
            audio_out_sample_rate=8000,
            ignore_rtvi_messages=True,
        ),
        on_stream_started=lambda cid, sid: started_events.append((cid, sid)),
    )

    async def _run() -> None:
        await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000))  # type: ignore[arg-type]

        # 1) Start negotiating 16 kHz inbound audio with matching voice_app_id
        start_16k = json.dumps(
            {
                "type": "start",
                "call_id": "cs_ser_1",
                "stream_id": "ms_ser_1",
                "voice_app_id": TEST_TELER_APP_ID,
                "data": {"encoding": "audio/l16", "sample_rate": 16000, "channels": 1},
            }
        )
        assert await serializer.deserialize(start_16k) is None
        assert started_events == [("cs_ser_1", "ms_ser_1")]

        # 20ms of 16kHz 16-bit mono PCM = 320 samples = 640 bytes -> stays 640 bytes at 16kHz
        pcm_16k = b"\x01\x02" * 320
        in_16k_msg = json.dumps(
            {
                "type": "audio",
                "stream_id": "ms_ser_1",
                "data": {"audio_b64": base64.b64encode(pcm_16k).decode("ascii")},
            }
        )
        in_frame_16k = await serializer.deserialize(in_16k_msg)
        assert isinstance(in_frame_16k, InputAudioRawFrame)
        assert in_frame_16k.sample_rate == 16000
        assert len(in_frame_16k.audio) == len(pcm_16k)

        # 2) Start metadata advertising 8000 must NOT overwrite configured 16000 Hz inbound rate
        start_8k_meta = json.dumps(
            {
                "type": "start",
                "call_id": "cs_ser_1",
                "stream_id": "ms_ser_1",
                "data": {"encoding": "audio/l16", "sample_rate": 8000, "channels": 1},
            }
        )
        assert await serializer.deserialize(start_8k_meta) is None
        in_frame_still_16k = await serializer.deserialize(in_16k_msg)
        assert isinstance(in_frame_still_16k, InputAudioRawFrame)
        assert in_frame_still_16k.sample_rate == 16000
        assert len(in_frame_still_16k.audio) == len(pcm_16k)

        # Separate auto-rate serializer (audio_in_sample_rate=None) adopts start 8 kHz & upsamples to 16 kHz
        auto_serializer = TelerFrameSerializer(
            call_id="cs_ser_auto",
            params=TelerFrameSerializer.InputParams(
                audio_in_sample_rate=None,
                audio_out_sample_rate=8000,
            ),
        )
        await auto_serializer.setup(SimpleNamespace(audio_in_sample_rate=16000))  # type: ignore[arg-type]
        assert await auto_serializer.deserialize(start_8k_meta) is None
        pcm_8k = b"\x01\x02" * 160
        in_8k_msg = json.dumps(
            {
                "type": "audio",
                "stream_id": "ms_ser_1",
                "data": {"audio_b64": base64.b64encode(pcm_8k).decode("ascii")},
            }
        )
        in_frame_8k = await auto_serializer.deserialize(in_8k_msg)
        assert isinstance(in_frame_8k, InputAudioRawFrame)
        assert in_frame_8k.sample_rate == 16000
        assert len(in_frame_8k.audio) > len(pcm_8k)

        # 3) Outbound Sarvam TTS 16 kHz audio (640 bytes = 20ms) -> resampled down to 8 kHz (320 bytes) with unique chunk_id
        pcm_16k_out = b"\x03\x04" * 320
        out_json_1 = await serializer.serialize(
            AudioRawFrame(audio=pcm_16k_out, sample_rate=16000, num_channels=1)
        )
        out_json_2 = await serializer.serialize(
            AudioRawFrame(audio=pcm_16k_out, sample_rate=16000, num_channels=1)
        )
        assert isinstance(out_json_1, str) and isinstance(out_json_2, str)
        parsed_out_1 = json.loads(out_json_1)
        parsed_out_2 = json.loads(out_json_2)
        assert parsed_out_1["type"] == "audio"
        assert isinstance(parsed_out_1.get("chunk_id"), str) and len(parsed_out_1["chunk_id"]) > 0
        assert isinstance(parsed_out_2.get("chunk_id"), str) and len(parsed_out_2["chunk_id"]) > 0
        assert parsed_out_1["chunk_id"] != parsed_out_2["chunk_id"]
        decoded_out = base64.b64decode(parsed_out_1["audio_b64"])
        assert len(decoded_out) == len(pcm_16k_out) // 2

        # 4) Barge-in InterruptionFrame -> {"type": "clear"}
        clear_json = await serializer.serialize(InterruptionFrame())
        assert clear_json == json.dumps({"type": "clear"})

        # 5) RTVI frames must be suppressed
        rtvi_ignored = await serializer.serialize(
            OutputTransportMessageFrame(message={"label": "rtvi-ai", "type": "bot-llm-text"})
        )
        assert rtvi_ignored is None

        # 6) Mismatched voice_app_id in start frame raises ValueError
        bad_app_start = json.dumps(
            {
                "type": "start",
                "call_id": "cs_ser_1",
                "stream_id": "ms_ser_bad",
                "voice_app_id": "va_WRONG_APP_ID",
            }
        )
        with pytest.raises(ValueError, match="Voice App ID"):
            await serializer.deserialize(bad_app_start)

    asyncio.run(_run())


def test_teler_websocket_auth_and_pipeline_handoff(tmp_path: Path, monkeypatch) -> None:
    """WSS /api/telephony/teler/ws should reject invalid tokens and accept signed sessions."""
    app, _settings, db_url = _make_teler_app(tmp_path)
    pipeline_calls: list[dict] = []

    async def _fake_telephony_bot(
        transport,
        settings,
        *,
        language_code="en-IN",
        call_id=None,
        stream_started_event=None,
        **_kwargs,
    ):
        pipeline_calls.append({"language_code": language_code, "call_id": call_id})
        ws = transport._client._websocket
        raw = await ws.receive_text()
        frame = await transport._params.serializer.deserialize(raw)
        assert frame is None  # start frame consumed cleanly
        assert stream_started_event is not None and stream_started_event.is_set()

    monkeypatch.setattr(teler_api_mod, "run_telephony_voice_bot", _fake_telephony_bot)
    monkeypatch.setattr(voice_pipeline_mod, "run_telephony_voice_bot", _fake_telephony_bot)

    flow_body = json.dumps({"call_id": "cs_ws_1"}).encode("utf-8")
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/telephony/teler/ws?call_id=cs_ws_1&token=bad"):
                pass

        flow_resp = client.post(
            "/api/telephony/teler/flow",
            content=flow_body,
            headers=_sign_teler_webhook(flow_body),
        )
        ws_url = flow_resp.json()["ws_url"]
        ws_path = "/api/telephony/teler/ws?" + ws_url.split("?", 1)[1]

        with client.websocket_connect(ws_path) as ws:
            ws.send_text(
                json.dumps(
                    {
                        "type": "start",
                        "call_id": "cs_ws_1",
                        "stream_id": "ms_ws_99",
                        "data": {"encoding": "audio/l16", "sample_rate": 8000, "channels": 1},
                    }
                )
            )

    assert pipeline_calls == [{"language_code": "en-IN", "call_id": "cs_ws_1"}]
    rec = get_call_store(db_url).get_call_by_provider_id("cs_ws_1")
    assert rec is not None
    assert rec.stream_id == "ms_ws_99"
    assert rec.status == "streaming"


def test_teler_client_uses_official_endpoint_and_never_leaks_key() -> None:
    """TelerClient should call POST /api/v1/voice/calls/initiate with x-api-key safely."""
    captured: list[tuple[str, str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (
                request.method,
                str(request.url),
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
            )
        )
        if request.headers.get("x-api-key") == "bad-secret":
            return httpx.Response(403, json={"detail": "Forbidden"})
        return httpx.Response(202, json={"call_id": "cs_mock_1", "status": "queued"})

    ok_client = TelerClient(api_key=TEST_TELER_KEY, transport=httpx.MockTransport(handler))
    res = asyncio.run(
        ok_client.initiate_outbound_call(
            from_number=TEST_FROM_NUMBER,
            to_number=TEST_VERIFIED_TO,
            flow_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/flow",
            status_callback_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/status",
            record=False,
        )
    )
    assert res["call_id"] == "cs_mock_1"
    assert captured[0][0] == "POST"
    assert captured[0][1] == "https://api.frejun.ai/api/v1/voice/calls/initiate"
    assert captured[0][2]["x-api-key"] == TEST_TELER_KEY
    assert set(captured[0][3].keys()) == {
        "from_number",
        "to_number",
        "flow_url",
        "status_callback_url",
        "record",
    }
    assert "voice_app_id" not in captured[0][3]
    assert captured[0][3]["to_number"] == TEST_VERIFIED_TO

    def validation_error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "message": "Validation Error",
                "detail": [
                    {
                        "loc": ["body", "to_number"],
                        "msg": "Invalid destination format",
                        "type": "value_error",
                        "input": TEST_VERIFIED_TO,
                    }
                ],
            },
        )

    err_client = TelerClient(api_key=TEST_TELER_KEY, transport=httpx.MockTransport(validation_error_handler))
    with pytest.raises(TelerClientError) as val_exc:
        asyncio.run(
            err_client.initiate_outbound_call(
                from_number=TEST_FROM_NUMBER,
                to_number=TEST_VERIFIED_TO,
                flow_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/flow",
                status_callback_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/status",
            )
        )
    assert val_exc.value.status_code == 422
    assert "body.to_number: Invalid destination format" in str(val_exc.value)
    assert TEST_VERIFIED_TO not in str(val_exc.value)

    bad_client = TelerClient(api_key="bad-secret", transport=httpx.MockTransport(handler))
    with pytest.raises(TelerClientError) as exc_info:
        asyncio.run(
            bad_client.initiate_outbound_call(
                from_number=TEST_FROM_NUMBER,
                to_number=TEST_VERIFIED_TO,
                flow_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/flow",
                status_callback_url=f"{TEST_PUBLIC_URL}/api/telephony/teler/status",
            )
        )
    assert "bad-secret" not in str(exc_info.value)


def test_sandbox_call_guards_idempotency_limits_and_secret_free_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sandbox endpoint must enforce verified number, consent, opt-out, idempotency, and caps."""
    caplog.set_level(logging.INFO, logger="rusti_calling")
    mock_calls: list[dict] = []
    app, _settings, db_url = _make_teler_app(
        tmp_path,
        max_calls_per_day=2,
        cooldown_minutes=60,
        mock_calls=mock_calls,
    )

    with TestClient(app) as client:
        unverified = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": "+919999988888",
                "consent_granted": True,
                "idempotency_key": "sbx_1",
            },
        )
        no_consent = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": False,
                "idempotency_key": "sbx_2",
            },
        )
        opted_out = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "opted_out": True,
                "idempotency_key": "sbx_3",
            },
        )
        ok = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_ok_1",
                "language": "hi-IN",
            },
        )
        dup = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_ok_1",
                "language": "hi-IN",
            },
        )
        cooldown_blocked = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_ok_2",
            },
        )

    assert unverified.status_code == 403
    assert no_consent.status_code == 403
    assert opted_out.status_code == 403
    assert ok.status_code == 202
    assert ok.json()["duplicate"] is False
    assert ok.json()["provider_call_id"] == "cs_test_1"
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["provider_call_id"] == "cs_test_1"
    assert cooldown_blocked.status_code == 429
    assert len(mock_calls) == 1
    assert get_call_store(db_url).count_calls() == 1

    # Also block sandbox endpoint in production mode
    prod_app, _ps, _pdb = _make_teler_app(tmp_path / "prod", app_env="production", mock_calls=[])
    with TestClient(prod_app) as prod_client:
        prod_resp = prod_client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_prod",
            },
        )
    assert prod_resp.status_code == 403

    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert TEST_TELER_KEY not in logs
    assert TEST_WEBHOOK_SECRET not in logs
    assert TEST_VERIFIED_TO not in logs
    assert set(mock_calls[0]["body"].keys()) == {
        "from_number",
        "to_number",
        "flow_url",
        "status_callback_url",
        "record",
    }
    assert "voice_app_id" not in mock_calls[0]["body"]
    assert ok.json()["voice_app_id"] == TEST_TELER_APP_ID


def test_teler_app_association_nested_status_and_chunk_size_validation(tmp_path: Path) -> None:
    """Verify nested status payloads, voice_app_id checks, and chunk_size % 20 validation."""
    default_settings = Settings(_env_file=None, app_env="test")
    assert default_settings.teler_chunk_size_ms == 400
    assert default_settings.teler_stream_sample_rate == 16000
    assert default_settings.teler_outbound_sample_rate == 8000
    assert default_settings.voice_input_sample_rate == 16000
    assert default_settings.voice_output_sample_rate == 24000

    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="test", teler_chunk_size_ms=250)

    valid_chunk_settings = Settings(_env_file=None, app_env="test", teler_chunk_size_ms=300)
    assert valid_chunk_settings.teler_chunk_size_ms == 300

    app, _settings, db_url = _make_teler_app(tmp_path)
    nested_status_body = json.dumps(
        {
            "event": "call.status",
            "id": "evt_nested_99",
            "occurred_at": "2026-12-17T12:15:00+00:00",
            "data": {
                "call_id": "cs_nested_99",
                "status": "completed",
                "duration_seconds": 87,
                "voice_app_id": TEST_TELER_APP_ID,
            },
        }
    ).encode("utf-8")

    wrong_app_status = json.dumps(
        {
            "call_id": "cs_nested_bad",
            "status": "completed",
            "voice_app_id": "va_WRONG_APP",
        }
    ).encode("utf-8")

    wrong_app_flow = json.dumps(
        {
            "call_id": "cs_flow_bad",
            "call_app_id": "va_WRONG_APP",
        }
    ).encode("utf-8")

    with TestClient(app) as client:
        ok_nested = client.post(
            "/api/telephony/teler/status",
            content=nested_status_body,
            headers=_sign_teler_webhook(nested_status_body),
        )
        dup_nested = client.post(
            "/api/telephony/teler/status",
            content=nested_status_body,
            headers=_sign_teler_webhook(nested_status_body),
        )
        bad_status_app = client.post(
            "/api/telephony/teler/status",
            content=wrong_app_status,
            headers=_sign_teler_webhook(wrong_app_status),
        )
        bad_flow_app = client.post(
            "/api/telephony/teler/flow",
            content=wrong_app_flow,
            headers=_sign_teler_webhook(wrong_app_flow),
        )

    assert ok_nested.status_code == 200
    assert ok_nested.json() == {
        "received": True,
        "duplicate": False,
        "call_id": "cs_nested_99",
        "status": "completed",
    }
    assert dup_nested.status_code == 200
    assert dup_nested.json()["duplicate"] is True
    assert bad_status_app.status_code == 403
    assert bad_flow_app.status_code == 403

    rec = get_call_store(db_url).get_call_by_provider_id("cs_nested_99")
    assert rec is not None
    assert rec.status == "completed"
    assert rec.duration_secs == 87


def test_teler_webhook_auth_failure_diagnostics_and_privacy(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Webhook auth failures must log safe diagnostics without secrets, sigs, or phones."""
    caplog.set_level(logging.WARNING, logger="rusti_calling.teler_security")
    app, _settings, _db = _make_teler_app(tmp_path)
    raw_body = json.dumps(
        {
            "call_id": "cs_diag_1",
            "from_number": TEST_FROM_NUMBER,
            "to_number": TEST_VERIFIED_TO,
            "direction": "outbound",
        }
    ).encode("utf-8")

    valid_headers = _sign_teler_webhook(raw_body)
    wrong_sig = "a" * 64
    stale_ts = str(int((datetime.now(timezone.utc) - timedelta(seconds=360)).timestamp()))

    with TestClient(app) as client:
        r_no_ts = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Signature": valid_headers["X-Teler-Signature"]},
        )
        r_no_sig = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Timestamp": valid_headers["X-Teler-Timestamp"]},
        )
        r_bad_ts = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Timestamp": "not-a-timestamp", "X-Teler-Signature": wrong_sig},
        )
        r_stale = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers=_sign_teler_webhook(raw_body, timestamp=stale_ts),
        )
        r_bad_fmt = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Timestamp": valid_headers["X-Teler-Timestamp"], "X-Teler-Signature": "short"},
        )
        r_mismatch = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers={"X-Teler-Timestamp": valid_headers["X-Teler-Timestamp"], "X-Teler-Signature": wrong_sig},
        )
        r_valid_flow = client.post(
            "/api/telephony/teler/flow",
            content=raw_body,
            headers=valid_headers,
        )

    assert r_no_ts.status_code == 401
    assert r_no_sig.status_code == 401
    assert r_bad_ts.status_code == 401
    assert r_stale.status_code == 401
    assert r_bad_fmt.status_code == 401
    assert r_mismatch.status_code == 401
    assert r_valid_flow.status_code == 200

    diag_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "reason=missing_headers, has_ts=False, has_sig=True" in diag_logs
    assert "reason=missing_headers, has_ts=True, has_sig=False" in diag_logs
    assert "reason=invalid_timestamp" in diag_logs
    assert "reason=stale_timestamp" in diag_logs
    assert "reason=invalid_signature_format" in diag_logs
    assert "reason=signature_mismatch" in diag_logs
    assert TEST_WEBHOOK_SECRET not in diag_logs
    assert valid_headers["X-Teler-Signature"] not in diag_logs
    assert wrong_sig not in diag_logs
    assert TEST_VERIFIED_TO not in diag_logs
    assert TEST_FROM_NUMBER not in diag_logs
    assert "cs_diag_1" not in diag_logs


def test_teler_outbound_per_call_flow_token_lifecycle_and_uniqueness(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each outbound call must mint a unique short-lived flow_call_token accepted by /flow."""
    caplog.set_level(logging.INFO)
    mock_calls: list[dict] = []
    app, settings, _db = _make_teler_app(
        tmp_path,
        max_calls_per_day=5,
        cooldown_minutes=0,
        mock_calls=mock_calls,
    )

    with TestClient(app) as client:
        c1 = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_flow_1",
                "language": "hi-IN",
            },
        )
        c2 = client.post(
            "/api/telephony/teler/sandbox-call",
            json={
                "to_number": TEST_VERIFIED_TO,
                "consent_granted": True,
                "idempotency_key": "sbx_flow_2",
                "language": "kn-IN",
            },
        )
        assert c1.status_code == 202
        assert c2.status_code == 202

        flow_url_1 = mock_calls[0]["body"]["flow_url"]
        flow_url_2 = mock_calls[1]["body"]["flow_url"]
        assert "/api/telephony/teler/flow/c/" in flow_url_1
        assert "/api/telephony/teler/flow/c/" in flow_url_2
        assert flow_url_1 != flow_url_2

        parsed_u1 = urlsplit(flow_url_1)
        assert parsed_u1.hostname == "sandbox.rusti.test"
        assert parsed_u1.path.startswith("/api/telephony/teler/flow/c/")
        assert parsed_u1.query == ""
        token_1 = parsed_u1.path.split("/api/telephony/teler/flow/c/", 1)[1]
        assert len(token_1.split(".")) == 4

        flow_resp = client.post(
            parsed_u1.path,
            json={"call_id": c1.json()["provider_call_id"], "direction": "outbound"},
        )
        assert flow_resp.status_code == 200
        flow_data = flow_resp.json()
        assert flow_data["action"] == "stream"
        assert "lang=hi-IN" in flow_data["ws_url"]

        # Legacy query-param flow_call_token remains supported as well
        legacy_resp = client.post(
            f"/api/telephony/teler/flow?flow_call_token={token_1}",
            json={"call_id": c1.json()["provider_call_id"], "direction": "outbound"},
        )
        assert legacy_resp.status_code == 200

        # Per-call flow_call_token still authenticates if FreJun sends a differing X-Teler-Signature
        signed_other_secret = client.post(
            parsed_u1.path,
            json={"call_id": c1.json()["provider_call_id"], "direction": "outbound"},
            headers={
                "X-Teler-Timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "X-Teler-Signature": "a" * 64,
            },
        )
        assert signed_other_secret.status_code == 200
        assert "lang=hi-IN" in signed_other_secret.json()["ws_url"]

        # Tampered and expired per-call tokens must be rejected even with X-Teler headers
        tampered = client.post(
            parsed_u1.path + "0",
            json={"call_id": "cs_tamper"},
            headers={
                "X-Teler-Timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "X-Teler-Signature": "a" * 64,
            },
        )
        assert tampered.status_code == 401

        expired_tok = create_teler_outbound_flow_token(
            internal_call_id=c1.json()["internal_call_id"],
            settings=settings,
            now_utc=datetime.now(timezone.utc) - timedelta(seconds=350),
        )
        expired_resp = client.post(
            f"/api/telephony/teler/flow/c/{expired_tok}",
            json={"call_id": "cs_expired"},
        )
        assert expired_resp.status_code == 401

    all_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "Initiating FreJun Teler outbound call" in all_logs
    assert "flow_host=sandbox.rusti.test" in all_logs
    assert "flow_path=/api/telephony/teler/flow/c/[REDACTED]" in all_logs
    assert "has_flow_call_token=True" in all_logs
    assert token_1 not in all_logs
    assert TEST_OUTBOUND_FLOW_SECRET not in all_logs
    assert TEST_TELER_KEY not in all_logs
    assert TEST_VERIFIED_TO not in all_logs


def test_teler_static_flow_token_status_hmac_isolation_and_log_redaction(
    tmp_path: Path,
) -> None:
    """Static flow_token works on /flow only; /status stays HMAC-only; logs redact tokens."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="test", teler_flow_token="too-short")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="test", teler_outbound_flow_secret="too-short")

    app, _settings, _db = _make_teler_app(tmp_path)
    with TestClient(app) as client:
        ok_static = client.post(
            f"/api/telephony/teler/flow?flow_token={TEST_STATIC_FLOW_TOKEN}",
            json={"call_id": "cs_inbound_1", "direction": "inbound"},
        )
        bad_static = client.post(
            "/api/telephony/teler/flow?flow_token=wrong-static-token",
            json={"call_id": "cs_inbound_bad"},
        )
        # Invalid HMAC header alongside valid flow_token must NOT bypass HMAC check
        bad_hmac_with_token = client.post(
            f"/api/telephony/teler/flow?flow_token={TEST_STATIC_FLOW_TOKEN}",
            json={"call_id": "cs_inbound_downgrade"},
            headers={"X-Teler-Timestamp": "1797500000", "X-Teler-Signature": "0" * 64},
        )
        # /status must NEVER accept flow_token without HMAC headers
        status_with_token = client.post(
            f"/api/telephony/teler/status?flow_token={TEST_STATIC_FLOW_TOKEN}",
            json={"call_id": "cs_status_reject", "status": "completed"},
        )

    assert ok_static.status_code == 200
    assert ok_static.json()["action"] == "stream"
    assert bad_static.status_code == 401
    assert bad_hmac_with_token.status_code == 401
    assert status_with_token.status_code == 401

    # Verify access log redaction filter strips flow_token, flow_call_token, and ws token
    redactor = SensitiveQueryRedactionFilter()
    access_record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:5000",
            "POST",
            f"/api/telephony/teler/flow?flow_token={TEST_STATIC_FLOW_TOKEN}&token=secret-ws-tok",
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert redactor.filter(access_record) is True
    rendered = access_record.getMessage()
    assert TEST_STATIC_FLOW_TOKEN not in rendered
    assert "secret-ws-tok" not in rendered
    assert "flow_token=[REDACTED]" in rendered
    assert "token=[REDACTED]" in rendered

    path_record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:5000",
            "POST",
            "/api/telephony/teler/flow/c/1797500000.callref.nonce123." + ("a" * 64),
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert redactor.filter(path_record) is True
    assert "nonce123" not in path_record.getMessage()
    assert "/flow/c/[REDACTED]" in path_record.getMessage()


def test_teler_type_status_envelope_form_flow_and_400_diagnostics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Status webhook parses top-level `type`; /flow handles form bodies & logs 400 safely."""
    caplog.set_level(logging.WARNING, logger="rusti_calling.teler")
    app, _settings, db_url = _make_teler_app(tmp_path)

    type_envelope_body = json.dumps(
        {
            "id": "evt_2026_1",
            "type": "call.answered",
            "occurred_at": "2026-12-17T13:00:00Z",
            "call_id": "cs_type_1",
            "data": {},
        }
    ).encode("utf-8")

    with TestClient(app) as client:
        type_resp = client.post(
            "/api/telephony/teler/status",
            content=type_envelope_body,
            headers=_sign_teler_webhook(type_envelope_body),
        )
        form_flow_resp = client.post(
            f"/api/telephony/teler/flow?flow_token={TEST_STATIC_FLOW_TOKEN}",
            content=b"call_id=cs_form_1&direction=outbound",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        bad_json_resp = client.post(
            f"/api/telephony/teler/flow?flow_token={TEST_STATIC_FLOW_TOKEN}",
            content=b"{broken-json-secret-phone-+919999999999",
            headers={"Content-Type": "application/json"},
        )

    assert type_resp.status_code == 200
    assert type_resp.json()["status"] == "call.answered"
    rec = get_call_store(db_url).get_call_by_provider_id("cs_type_1")
    assert rec is not None and rec.status == "call.answered"

    assert form_flow_resp.status_code == 200
    assert form_flow_resp.json()["action"] == "stream"
    assert "call_id=cs_form_1" in form_flow_resp.json()["ws_url"]

    assert bad_json_resp.status_code == 400
    warn_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "Teler webhook rejected malformed JSON" in warn_logs
    assert "+919999999999" not in warn_logs


def test_out_of_order_status_webhook_does_not_regress_terminal_status(tmp_path: Path) -> None:
    """Late non-terminal callbacks must never overwrite call.completed backward."""
    app, _settings, db_url = _make_teler_app(tmp_path)
    completed_body = json.dumps(
        {
            "id": "evt_done_1",
            "type": "call.completed",
            "call_id": "cs_order_1",
            "duration_seconds": 42,
        }
    ).encode("utf-8")
    late_init_body = json.dumps(
        {
            "id": "evt_late_init_1",
            "type": "call.initiated",
            "call_id": "cs_order_1",
        }
    ).encode("utf-8")

    with TestClient(app) as client:
        r1 = client.post(
            "/api/telephony/teler/status",
            content=completed_body,
            headers=_sign_teler_webhook(completed_body),
        )
        r2 = client.post(
            "/api/telephony/teler/status",
            content=late_init_body,
            headers=_sign_teler_webhook(late_init_body),
        )

    assert r1.status_code == 200
    assert r2.status_code == 200
    rec = get_call_store(db_url).get_call_by_provider_id("cs_order_1")
    assert rec is not None
    assert rec.status == "call.completed"
    assert rec.duration_secs == 42
