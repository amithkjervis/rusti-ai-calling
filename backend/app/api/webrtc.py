"""SmallWebRTC signaling, session management, and voice configuration endpoints."""

import asyncio
import logging
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pipecat.transports.smallwebrtc.connection import IceServer, SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    IceCandidate,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)

from app.agents import DEFAULT_LANGUAGE_CODE, SUPPORTED_LANGUAGES, resolve_language_config
from app.config import Settings, get_settings
from app.pipeline import run_voice_bot
from app.schemas import (
    IceConfigSchema,
    IceServerSchema,
    LanguageOptionSchema,
    StartSessionRequest,
    StartSessionResponse,
    VoiceConfigResponse,
    WebRTCOfferRequest,
    WebRTCOfferResponse,
    WebRTCPatchRequest,
    WebRTCPatchResponse,
)
from app.services import VoiceConfigurationError, validate_voice_configuration

logger = logging.getLogger("rusti_calling.webrtc")

router = APIRouter(tags=["Voice & WebRTC"])


class WebRTCSessionManager:
    """Manages active SmallWebRTC peer connections, sessions, and bot pipeline tasks."""

    def __init__(self, ice_server_urls: list[str] | None = None) -> None:
        self._ice_server_urls = ice_server_urls or ["stun:stun.l.google.com:19302"]
        ice_servers = [IceServer(urls=url) for url in self._ice_server_urls]
        self._handler = SmallWebRTCRequestHandler(ice_servers=ice_servers)
        self._active_sessions: dict[str, dict[str, Any]] = {}
        self._bot_tasks: set[asyncio.Task[None]] = set()

    def create_session(self, language_code: str, body: dict[str, Any] | None = None) -> str:
        """Register a new voice session with validated language configuration."""
        lang = resolve_language_config(language_code)
        session_id = str(uuid.uuid4())
        self._active_sessions[session_id] = {
            "language": lang.code,
            "body": body or {},
        }
        return session_id

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Return stored session metadata for session_id, if present."""
        return self._active_sessions.get(session_id)

    def ice_config(self) -> IceConfigSchema:
        """Return ICE servers formatted for Pipecat client-js."""
        return IceConfigSchema(
            iceServers=[IceServerSchema(urls=list(self._ice_server_urls))]
        )

    def _track_task(self, task: asyncio.Task[None], session_id: str) -> None:
        self._bot_tasks.add(task)

        def _on_done(done_task: asyncio.Task[None]) -> None:
            self._bot_tasks.discard(done_task)
            self._active_sessions.pop(session_id, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.error("Voice bot task failed (session_id=%s): %s", session_id, exc)

        task.add_done_callback(_on_done)

    async def handle_offer(
        self,
        payload: WebRTCOfferRequest,
        settings: Settings,
        session_id: str | None = None,
    ) -> dict[str, str]:
        """Process a WebRTC SDP offer and spawn the Pipecat voice pipeline."""
        if payload.type != "offer":
            raise HTTPException(status_code=400, detail="WebRTC signaling requires an SDP offer.")

        try:
            validate_voice_configuration(settings)
        except VoiceConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        session_meta = self._active_sessions.get(session_id) if session_id else None
        raw_request_data = payload.request_data or payload.requestData or {}
        requested_language = (
            raw_request_data.get("language")
            or (session_meta or {}).get("language")
            or DEFAULT_LANGUAGE_CODE
        )
        try:
            lang = resolve_language_config(requested_language)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        resolved_session_id = session_id or str(uuid.uuid4())
        self._active_sessions.setdefault(resolved_session_id, {"language": lang.code, "body": {}})

        async def on_connection(connection: SmallWebRTCConnection) -> None:
            task = asyncio.create_task(
                run_voice_bot(
                    webrtc_connection=connection,
                    settings=settings,
                    language_code=lang.code,
                    session_id=resolved_session_id,
                ),
                name=f"voice-bot-{resolved_session_id}",
            )
            self._track_task(task, resolved_session_id)

        small_request = SmallWebRTCRequest(
            sdp=payload.sdp,
            type=payload.type,
            pc_id=payload.pc_id,
            restart_pc=payload.restart_pc,
            request_data=raw_request_data,
        )
        try:
            answer = await self._handler.handle_web_request(
                request=small_request,
                webrtc_connection_callback=on_connection,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to handle SmallWebRTC offer: %s", exc)
            raise HTTPException(status_code=400, detail=f"Invalid WebRTC offer: {exc}") from exc

        if not answer:
            raise HTTPException(status_code=500, detail="Failed to generate WebRTC SDP answer.")
        return answer

    async def handle_patch(self, payload: WebRTCPatchRequest) -> None:
        """Process trickle ICE candidates for an active peer connection."""
        patch_request = SmallWebRTCPatchRequest(
            pc_id=payload.pc_id,
            candidates=[
                IceCandidate(
                    candidate=c.candidate,
                    sdp_mid=c.sdp_mid,
                    sdp_mline_index=c.sdp_mline_index,
                )
                for c in payload.candidates
            ],
        )
        await self._handler.handle_patch_request(patch_request)

    async def close(self) -> None:
        """Close all peer connections and cancel any running voice bot tasks."""
        try:
            await asyncio.wait_for(self._handler.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for SmallWebRTC connections to close on shutdown.")
        except Exception as exc:
            logger.warning("Error closing SmallWebRTC connections on shutdown: %s", exc)

        if self._bot_tasks:
            for task in list(self._bot_tasks):
                task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._bot_tasks, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for voice bot tasks to cancel on shutdown.")
            self._bot_tasks.clear()
        self._active_sessions.clear()


webrtc_manager = WebRTCSessionManager(ice_server_urls=get_settings().ice_server_urls)


def _missing_configuration(settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.sarvam_api_key:
        missing.append("SARVAM_API_KEY")
    provider = settings.resolved_llm_provider
    if provider != "sarvam" and not settings.llm_api_key:
        missing.append("LLM_API_KEY")
    return missing


@router.get("/api/voice/config", response_model=VoiceConfigResponse)
async def get_voice_config(settings: Settings = Depends(get_settings)) -> VoiceConfigResponse:
    """Expose non-sensitive voice capabilities and configuration readiness."""
    missing = _missing_configuration(settings)
    return VoiceConfigResponse(
        supported_languages=[
            LanguageOptionSchema(
                code=lang.code,
                label=lang.label,
                native_label=lang.native_label,
            )
            for lang in SUPPORTED_LANGUAGES.values()
        ],
        default_language=DEFAULT_LANGUAGE_CODE,
        llm_provider=settings.resolved_llm_provider,
        voice_ready=len(missing) == 0,
        missing_configuration=missing,
    )


@router.post("/api/start", response_model=StartSessionResponse)
async def start_voice_session(
    request: StartSessionRequest,
    settings: Settings = Depends(get_settings),
) -> StartSessionResponse:
    """Validate configuration & language and register a SmallWebRTC voice session."""
    try:
        validate_voice_configuration(settings)
    except VoiceConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    requested_language = (
        request.body.get("language") if isinstance(request.body, dict) else None
    ) or request.language
    try:
        lang = resolve_language_config(requested_language)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    session_id = webrtc_manager.create_session(language_code=lang.code, body=request.body)
    return StartSessionResponse(
        sessionId=session_id,
        iceConfig=webrtc_manager.ice_config(),
    )


@router.post("/api/offer", response_model=WebRTCOfferResponse)
async def webrtc_offer(
    request: WebRTCOfferRequest,
    settings: Settings = Depends(get_settings),
) -> WebRTCOfferResponse:
    """Handle direct SmallWebRTC SDP offer exchange."""
    answer = await webrtc_manager.handle_offer(payload=request, settings=settings)
    return WebRTCOfferResponse(**answer)


@router.patch("/api/offer", response_model=WebRTCPatchResponse)
async def webrtc_ice_patch(request: WebRTCPatchRequest) -> WebRTCPatchResponse:
    """Handle direct SmallWebRTC trickle ICE candidates."""
    await webrtc_manager.handle_patch(request)
    return WebRTCPatchResponse(status="success")


@router.post("/sessions/{session_id}/api/offer", response_model=WebRTCOfferResponse)
async def session_webrtc_offer(
    session_id: str,
    request: WebRTCOfferRequest,
    settings: Settings = Depends(get_settings),
) -> WebRTCOfferResponse:
    """Handle session-scoped SmallWebRTC SDP offer exchange (used by Pipecat startBotAndConnect)."""
    if webrtc_manager.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Unknown or expired voice session.")
    answer = await webrtc_manager.handle_offer(
        payload=request,
        settings=settings,
        session_id=session_id,
    )
    return WebRTCOfferResponse(**answer)


@router.patch("/sessions/{session_id}/api/offer", response_model=WebRTCPatchResponse)
async def session_webrtc_ice_patch(
    session_id: str,
    request: WebRTCPatchRequest,
) -> WebRTCPatchResponse:
    """Handle session-scoped SmallWebRTC trickle ICE candidates."""
    if webrtc_manager.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Unknown or expired voice session.")
    await webrtc_manager.handle_patch(request)
    return WebRTCPatchResponse(status="success")
