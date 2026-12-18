"""Tests for Phase 2 voice configuration, WebRTC signaling validation, and service factories."""

import asyncio

from aiortc import RTCPeerConnection
from fastapi.testclient import TestClient

from app.agents import build_initial_messages
from app.config import Settings
from app.services import (
    VoiceConfigurationError,
    create_llm_service,
    create_stt_service,
    create_tts_service,
)
from main import create_app


def _make_client(*, sarvam_key: str | None = None, llm_provider: str = "sarvam") -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        debug=False,
        log_level="WARNING",
        sarvam_api_key=sarvam_key,
        llm_provider=llm_provider,
    )
    return TestClient(create_app(settings=settings))


def test_voice_config_does_not_expose_keys() -> None:
    """Voice config endpoint should advertise languages without exposing secrets."""
    client = _make_client(sarvam_key="secret-sarvam-key")
    response = client.get("/api/voice/config")

    assert response.status_code == 200
    payload = response.json()
    codes = {lang["code"] for lang in payload["supported_languages"]}
    assert codes == {"en-IN", "hi-IN", "kn-IN", "ml-IN", "ta-IN", "te-IN", "pa-IN"}
    assert payload["default_language"] == "en-IN"
    assert payload["voice_ready"] is True
    assert "secret-sarvam-key" not in response.text


def test_start_requires_api_keys() -> None:
    """POST /api/start must fail cleanly with 503 when SARVAM_API_KEY is missing."""
    client = _make_client(sarvam_key=None)
    response = client.post("/api/start", json={"language": "en-IN"})

    assert response.status_code == 503
    assert "SARVAM_API_KEY" in response.json()["detail"]


def test_start_rejects_unsupported_language() -> None:
    """POST /api/start must reject unsupported languages with 400."""
    client = _make_client(sarvam_key="test-key")
    response = client.post("/api/start", json={"language": "fr-FR"})

    assert response.status_code == 400
    assert "Unsupported language" in response.json()["detail"]


def test_start_creates_session_for_supported_languages() -> None:
    """POST /api/start should return sessionId and iceConfig for all supported languages."""
    client = _make_client(sarvam_key="test-key")
    for code in ("en-IN", "hi-IN", "kn-IN", "ml-IN", "ta-IN", "te-IN", "pa-IN"):
        response = client.post("/api/start", json={"language": code})
        assert response.status_code == 200
        payload = response.json()
        assert payload["sessionId"]
        assert payload["iceConfig"]["iceServers"]


def test_offer_validation_and_unknown_session() -> None:
    """WebRTC signaling endpoints should validate payloads and reject unknown session IDs."""
    client = _make_client(sarvam_key="test-key")

    bad_payload = client.post("/api/offer", json={"sdp": "short", "type": "offer"})
    assert bad_payload.status_code == 422

    unknown_session = client.post(
        "/sessions/non-existent-session/api/offer",
        json={"sdp": "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n", "type": "offer"},
    )
    assert unknown_session.status_code == 404


def test_voice_service_factories_instantiate_for_all_languages() -> None:
    """STT, TTS, and LLM service factories should instantiate cleanly with valid settings."""
    settings = Settings(
        app_env="test",
        sarvam_api_key="test-sarvam-key",
        llm_provider="sarvam",
        llm_model="sarvam-105b",
    )
    for code in ("en-IN", "hi-IN", "kn-IN", "ml-IN", "ta-IN", "te-IN", "pa-IN"):
        stt = create_stt_service(settings, code)
        tts = create_tts_service(settings, code)
        assert stt is not None
        assert tts is not None

    llm = create_llm_service(settings)
    assert llm is not None


def test_llm_factory_requires_llm_key_for_non_sarvam_providers() -> None:
    """OpenAI and Google LLM providers must require LLM_API_KEY."""
    settings = Settings(
        app_env="test",
        sarvam_api_key="test-sarvam-key",
        llm_provider="openai",
        llm_api_key=None,
    )
    try:
        create_llm_service(settings)
        raise AssertionError("Expected VoiceConfigurationError")
    except VoiceConfigurationError as exc:
        assert "LLM_API_KEY" in str(exc)


def test_webrtc_sdp_offer_answer_exchange() -> None:
    """SmallWebRTC signaling should negotiate a real aiortc SDP answer and clean up on close."""

    async def _create_offer() -> tuple[str, str]:
        pc = RTCPeerConnection()
        try:
            pc.addTransceiver("audio", direction="sendrecv")
            pc.createDataChannel("rtvi")
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            return pc.localDescription.sdp, pc.localDescription.type
        finally:
            await pc.close()

    sdp, offer_type = asyncio.run(_create_offer())
    settings = Settings(
        app_env="test",
        debug=False,
        log_level="WARNING",
        sarvam_api_key="test-sarvam-key",
        llm_provider="sarvam",
    )
    with TestClient(create_app(settings=settings)) as client:
        start_res = client.post("/api/start", json={"language": "en-IN"})
        assert start_res.status_code == 200
        session_id = start_res.json()["sessionId"]

        offer_res = client.post(
            f"/sessions/{session_id}/api/offer",
            json={"sdp": sdp, "type": offer_type},
        )
        assert offer_res.status_code == 200
        answer = offer_res.json()
        assert answer["type"] == "answer"
        assert answer["pc_id"]
        assert "v=0" in answer["sdp"]


def test_agent_prompt_includes_rusti_assistant_and_mock_data() -> None:
    """Agent prompt must introduce Rusti AI Assistant and include clearly labelled mock data."""
    messages = build_initial_messages("en-IN")
    system_prompt = messages[0]["content"]
    assert "Rusti AI Assistant" in system_prompt
    assert "MOCK MARKETPLACE DATA" in system_prompt
    assert "RST-1042" in system_prompt
