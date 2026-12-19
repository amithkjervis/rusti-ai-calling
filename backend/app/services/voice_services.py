"""Factory helpers for STT, LLM, and TTS Pipecat services."""

from typing import Any

from pipecat.services.google.llm import GoogleLLMService
from pipecat.services.llm_service import LLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.sarvam.llm import SarvamLLMService
from pipecat.services.sarvam.stt import SarvamSTTService
from pipecat.services.sarvam.tts import SarvamTTSService

from app.agents.rusti_agent import resolve_language_config
from app.config import Settings


class VoiceConfigurationError(RuntimeError):
    """Raised when required voice provider credentials or settings are missing."""


def validate_voice_configuration(settings: Settings) -> None:
    """Validate that required API keys are present before starting a voice session."""
    if not settings.sarvam_api_key:
        raise VoiceConfigurationError(
            "SARVAM_API_KEY is not configured in backend environment variables."
        )

    provider = settings.resolved_llm_provider
    if provider == "sarvam":
        if not (settings.llm_api_key or settings.sarvam_api_key):
            raise VoiceConfigurationError(
                "Sarvam LLM requires SARVAM_API_KEY or LLM_API_KEY in backend environment variables."
            )
    elif provider in {"openai", "google"}:
        if not settings.llm_api_key:
            raise VoiceConfigurationError(
                f"LLM_API_KEY is required when LLM_PROVIDER={provider}."
            )
    else:
        raise VoiceConfigurationError(
            f"Unsupported LLM_PROVIDER '{provider}'. Choose 'sarvam', 'openai', or 'google'."
        )


def create_stt_service(
    settings: Settings,
    language_code: str,
    *,
    sample_rate: int | None = None,
    high_vad_sensitivity: bool | None = None,
) -> SarvamSTTService:
    """Create a configured Sarvam STT service with server-side VAD signals."""
    if not settings.sarvam_api_key:
        raise VoiceConfigurationError("SARVAM_API_KEY is required for Sarvam STT.")

    lang = resolve_language_config(language_code)
    resolved_high_vad = (
        settings.sarvam_high_vad_sensitivity
        if high_vad_sensitivity is None
        else high_vad_sensitivity
    )
    stt_settings = SarvamSTTService.Settings(
        model=settings.sarvam_stt_model,
        language=None if lang.auto_detect_stt else lang.pipecat_language,
        vad_signals=True,
        high_vad_sensitivity=resolved_high_vad,
        positive_speech_threshold=settings.sarvam_positive_speech_threshold,
        min_speech_frames=settings.sarvam_min_speech_frames,
        first_turn_min_speech_frames=settings.sarvam_min_speech_frames,
        interrupt_min_speech_frames=settings.sarvam_interrupt_min_speech_frames,
        negative_frames_count=settings.sarvam_negative_frames_count,
        negative_frames_window=settings.sarvam_negative_frames_window,
    )
    return SarvamSTTService(
        api_key=settings.sarvam_api_key.get_secret_value(),
        sample_rate=sample_rate or settings.voice_input_sample_rate,
        settings=stt_settings,
    )


def create_tts_service(
    settings: Settings,
    language_code: str,
    *,
    sample_rate: int | None = None,
) -> SarvamTTSService:
    """Create a configured Sarvam TTS WebSocket service."""
    if not settings.sarvam_api_key:
        raise VoiceConfigurationError("SARVAM_API_KEY is required for Sarvam TTS.")

    lang = resolve_language_config(language_code)
    return SarvamTTSService(
        api_key=settings.sarvam_api_key.get_secret_value(),
        sample_rate=sample_rate or settings.voice_output_sample_rate,
        settings=SarvamTTSService.Settings(
            model=settings.sarvam_tts_model,
            voice=settings.sarvam_tts_voice,
            language=lang.pipecat_language,
            min_buffer_size=settings.sarvam_tts_min_buffer_size,
        ),
    )


def create_llm_service(settings: Settings) -> LLMService:
    """Create the configured LLM conversation service."""
    validate_voice_configuration(settings)
    provider = settings.resolved_llm_provider

    if provider == "sarvam":
        api_key = (settings.llm_api_key or settings.sarvam_api_key).get_secret_value()  # type: ignore[union-attr]
        model = settings.llm_model or "sarvam-105b"
        effort = settings.llm_reasoning_effort
        if model.startswith("glm") and effort == "none":
            effort = "low"
        llm_settings_kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": settings.llm_max_tokens,
        }
        if model in SarvamLLMService._REASONING_MODELS:
            llm_settings_kwargs["reasoning_effort"] = effort
        return SarvamLLMService(
            api_key=api_key,
            settings=SarvamLLMService.Settings(**llm_settings_kwargs),
        )

    if provider == "openai":
        api_key = settings.llm_api_key.get_secret_value()  # type: ignore[union-attr]
        model = settings.llm_model or "gpt-4o-mini"
        return OpenAILLMService(
            api_key=api_key,
            settings=OpenAILLMService.Settings(model=model),
        )

    if provider == "google":
        api_key = settings.llm_api_key.get_secret_value()  # type: ignore[union-attr]
        model = settings.llm_model or "gemini-2.5-flash"
        return GoogleLLMService(
            api_key=api_key,
            settings=GoogleLLMService.Settings(model=model),
        )

    raise VoiceConfigurationError(f"Unsupported LLM_PROVIDER '{provider}'.")
