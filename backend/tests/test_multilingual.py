"""Tests for trilingual (English, Kannada, Hindi) STT auto-detect and dynamic TTS switching."""

import asyncio

from pipecat.frames.frames import (
    EndFrame,
    Frame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.workers.runner import WorkerRunner

from app.agents.rusti_agent import (
    build_initial_messages,
    build_instant_greeting,
    resolve_language_config,
)
from app.config import Settings
from app.pipeline.voice_pipeline import (
    CallerLanguageSyncProcessor,
    MultilingualTTSSyncProcessor,
    detect_caller_language,
    detect_script_language,
)
from app.schemas.teler import SandboxOutboundCallRequest
from app.services.voice_services import create_llm_service, create_stt_service, create_tts_service


class _FrameCollector(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.frames: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


def test_auto_language_config_and_stt_tts_factories() -> None:
    """language='auto' should configure Sarvam STT auto-detect and trilingual prompt."""
    cfg = resolve_language_config("auto")
    assert cfg.code == "auto"
    assert cfg.auto_detect_stt is True

    req = SandboxOutboundCallRequest(
        to_number="+919876543210",
        consent_granted=True,
        idempotency_key="auto_lang_default_1",
    )
    assert req.language == "auto"

    settings = Settings(_env_file=None, app_env="test", sarvam_api_key="test-sarvam-key")
    stt = create_stt_service(settings, "auto")
    tts = create_tts_service(settings, "auto")
    assert stt._settings.language is None
    assert stt._get_language_string() == "unknown"
    assert tts._settings.language == "en-IN"

    msgs = build_initial_messages("auto", live_marketplace_enabled=True)
    prompt = msgs[0]["content"]
    assert "English" in prompt
    assert "Kannada" in prompt
    assert "Hindi" in prompt


def test_detect_script_language_and_dynamic_tts_switching() -> None:
    """MultilingualTTSSyncProcessor should switch TTS across Kannada, Hindi, and English turns."""
    assert detect_script_language("ನಮಸ್ಕಾರ") == Language.KN_IN
    assert detect_script_language("नमस्ते") == Language.HI_IN
    assert detect_script_language("Hello") == Language.EN_IN
    assert detect_script_language("15,000 ") is None

    async def _run() -> list[Frame]:
        sync = MultilingualTTSSyncProcessor(initial_language=Language.EN_IN)
        collector = _FrameCollector()
        pipeline = Pipeline([sync, collector])
        worker = PipelineWorker(pipeline, params=PipelineParams())
        runner = WorkerRunner(handle_sigint=False)

        async def _drive() -> None:
            await asyncio.sleep(0.05)
            await worker.queue_frames(
                [
                    # Turn 1: Kannada response with an embedded English brand ("HP") and digits
                    LLMFullResponseStartFrame(),
                    LLMTextFrame("ನಮಸ್ಕಾರ, ಈ "),
                    LLMTextFrame("HP ಫೋನ್ ಬೆಲೆ ₹15,000."),
                    # Turn 2: Hindi response
                    LLMFullResponseStartFrame(),
                    LLMTextFrame("जी हाँ, कीमत ₹15,000 है।"),
                    # Turn 3: Back to English
                    LLMFullResponseStartFrame(),
                    LLMTextFrame("Sure, let me check phones for you."),
                    EndFrame(),
                ]
            )

        await runner.add_workers(worker)
        await asyncio.gather(runner.run(), _drive())
        return collector.frames

    frames = asyncio.run(_run())
    updates = [f.delta.language for f in frames if isinstance(f, TTSUpdateSettingsFrame) and f.delta is not None]
    assert updates == [Language.KN_IN, Language.HI_IN, Language.EN_IN]


def test_caller_language_sync_steers_llm_and_tts() -> None:
    """CallerLanguageSyncProcessor should update LLM system prompt and TTS based on caller speech."""
    kn_frame = TranscriptionFrame("ನನಗೆ ಫೋನ್ ಬೇಕು", "user", "2026-01-01T00:00:00Z", language=Language.KN_IN)
    hi_frame = TranscriptionFrame("मुझे लैपटॉप दिखाओ", "user", "2026-01-01T00:00:01Z", language=Language.HI_IN)
    en_frame = TranscriptionFrame("Show me cars", "user", "2026-01-01T00:00:02Z", language=Language.EN_IN)
    hint_kn_frame = TranscriptionFrame("Please talk in Kannada", "user", "2026-01-01T00:00:03Z", language=Language.EN_IN)

    assert detect_caller_language(kn_frame) == Language.KN_IN
    assert detect_caller_language(hi_frame) == Language.HI_IN
    assert detect_caller_language(en_frame) == Language.EN_IN
    assert detect_caller_language(hint_kn_frame) == Language.KN_IN

    ctx = LLMContext(build_initial_messages("auto", live_marketplace_enabled=True))
    prompt_snapshots: list[str] = []

    async def _run() -> list[Frame]:
        sync = CallerLanguageSyncProcessor(context=ctx, initial_language=Language.EN_IN)
        collector = _FrameCollector()
        pipeline = Pipeline([sync, collector])
        worker = PipelineWorker(pipeline, params=PipelineParams())
        runner = WorkerRunner(handle_sigint=False)

        async def _drive() -> None:
            await asyncio.sleep(0.05)
            await worker.queue_frames([kn_frame])
            await asyncio.sleep(0.03)
            prompt_snapshots.append(ctx.messages[0]["content"])
            await worker.queue_frames([hi_frame])
            await asyncio.sleep(0.03)
            prompt_snapshots.append(ctx.messages[0]["content"])
            await worker.queue_frames([en_frame])
            await asyncio.sleep(0.03)
            prompt_snapshots.append(ctx.messages[0]["content"])
            await worker.queue_frames([EndFrame()])

        await runner.add_workers(worker)
        await asyncio.gather(runner.run(), _drive())
        return collector.frames

    frames = asyncio.run(_run())
    updates = [f.delta.language for f in frames if isinstance(f, TTSUpdateSettingsFrame) and f.delta is not None]
    assert updates == [Language.KN_IN, Language.HI_IN, Language.EN_IN]
    assert "spoke Kannada" in prompt_snapshots[0]
    assert "spoke Hindi" in prompt_snapshots[1]
    assert "spoke English" in prompt_snapshots[2]


def test_low_latency_telephony_defaults_and_instant_greeting() -> None:
    """Verify fast-turn defaults: non-reasoning LLM, 0.45s PSTN hold, 12-char TTS buffer, instant greeting."""
    settings = Settings(_env_file=None, app_env="test", sarvam_api_key="test-sarvam-key")
    assert settings.llm_reasoning_effort == "none"
    assert settings.llm_max_tokens == 180
    assert settings.telephony_end_of_turn_silence_secs == 0.45
    assert settings.sarvam_tts_min_buffer_size == 12
    assert settings.end_of_turn_silence_secs == 1.35  # browser hold preserved

    llm = create_llm_service(settings)
    assert llm._settings.model == "sarvam-105b"
    assert llm._settings.reasoning_effort == "none"
    assert llm._settings.max_tokens == 180

    glm_llm = create_llm_service(
        Settings(_env_file=None, app_env="test", sarvam_api_key="test-sarvam-key", llm_model="glm5.3")
    )
    assert glm_llm._settings.reasoning_effort == "low"

    greeting_reg = build_instant_greeting("auto", call_context_note="New customer registered on Rusti")
    assert "Rusti" in greeting_reg
    assert len(build_initial_messages("auto", include_greeting_prompt=False)) == 1


def test_extended_indian_languages_detection_and_greetings() -> None:
    """Verify Malayalam, Tamil, Telugu, and Punjabi detection, greetings, and TTS updates."""
    assert detect_script_language("നമസ്കാരം") == Language.ML_IN
    assert detect_script_language("வணக்கம்") == Language.TA_IN
    assert detect_script_language("నమస్కారం") == Language.TE_IN
    assert detect_script_language("ਸਤ ਸ੍ਰੀ ਅਕਾਲ") == Language.PA_IN

    assert "റസ്റ്റി" in build_instant_greeting("ml-IN")
    assert "ரஸ்டி" in build_instant_greeting("ta-IN")
    assert "రస్టీ" in build_instant_greeting("te-IN")
    assert "ਰਸਟੀ" in build_instant_greeting("pa-IN")

    for code, expected_lang in (
        ("ml-IN", Language.ML_IN),
        ("ta-IN", Language.TA_IN),
        ("te-IN", Language.TE_IN),
        ("pa-IN", Language.PA_IN),
    ):
        cfg = resolve_language_config(code)
        assert cfg.pipecat_language == expected_lang
        frame = TranscriptionFrame(f"Please reply in {cfg.label}", "user", "2026-01-01T00:00:00Z", finalized=True)
        assert detect_caller_language(frame) == expected_lang



