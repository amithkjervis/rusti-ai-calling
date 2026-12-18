"""Schemas for WebRTC signaling, session management, and voice configuration."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class LanguageOptionSchema(BaseModel):
    """Supported language metadata exposed to the frontend."""

    code: str
    label: str
    native_label: str


class VoiceConfigResponse(BaseModel):
    """Public voice capability metadata (never contains API keys or secrets)."""

    supported_languages: list[LanguageOptionSchema]
    default_language: str
    llm_provider: str
    voice_ready: bool
    missing_configuration: list[str] = Field(default_factory=list)


class IceServerSchema(BaseModel):
    """WebRTC ICE server descriptor."""

    urls: list[str]
    username: str | None = None
    credential: str | None = None


class IceConfigSchema(BaseModel):
    """WebRTC ICE configuration returned to browser clients."""

    iceServers: list[IceServerSchema]


class StartSessionRequest(BaseModel):
    """Request payload for starting a browser WebRTC voice session."""

    model_config = ConfigDict(extra="allow")

    transport: Literal["webrtc"] = "webrtc"
    language: str = "en-IN"
    enableDefaultIceServers: bool = True
    body: dict[str, Any] = Field(default_factory=dict)


class StartSessionResponse(BaseModel):
    """Response returned by POST /api/start matching Pipecat client-js expectations."""

    sessionId: str
    iceConfig: IceConfigSchema


class WebRTCOfferRequest(BaseModel):
    """Validated SDP offer payload for SmallWebRTC signaling."""

    sdp: str = Field(min_length=10, description="WebRTC Session Description Protocol payload.")
    type: Literal["offer", "answer"]
    pc_id: str | None = None
    restart_pc: bool | None = None
    request_data: dict[str, Any] | None = None
    requestData: dict[str, Any] | None = None


class WebRTCOfferResponse(BaseModel):
    """SDP answer returned by SmallWebRTCRequestHandler."""

    sdp: str
    type: Literal["answer", "offer"]
    pc_id: str


class IceCandidateSchema(BaseModel):
    """Single trickle ICE candidate patch entry."""

    candidate: str
    sdp_mid: str
    sdp_mline_index: int = Field(ge=0)


class WebRTCPatchRequest(BaseModel):
    """Trickle ICE candidate patch request."""

    pc_id: str = Field(min_length=1)
    candidates: list[IceCandidateSchema] = Field(default_factory=list)


class WebRTCPatchResponse(BaseModel):
    """Response returned after applying trickle ICE candidates."""

    status: Literal["success"]
