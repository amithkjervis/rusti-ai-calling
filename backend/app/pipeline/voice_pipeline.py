"""Pipecat voice agent pipelines for SmallWebRTCTransport and PSTN WebSocket telephony."""

import asyncio
from collections.abc import Callable
import logging
import re

from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import (
    Frame,
    InterimTranscriptionFrame,
    LLMFullResponseStartFrame,
    LLMRunFrame,
    TextFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIObserverParams
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.transports.websocket.fastapi import FastAPIWebsocketTransport
from pipecat.workers.runner import WorkerRunner

from app.agents import (
    DEFAULT_LANGUAGE_CODE,
    build_initial_messages,
    build_instant_greeting,
    build_marketplace_tools,
    resolve_language_config,
)
from app.config import Settings
from app.pipeline.barge_in import CallerBargeInProcessor
from app.pipeline.turn_strategies import build_user_turn_strategies
from app.pipeline.voice_gender import CallerGenderVoiceSyncProcessor
from app.services import create_llm_service, create_stt_service, create_tts_service

logger = logging.getLogger("rusti_calling.pipeline")

_LANGUAGE_SWITCH_DIRECTIVES: dict[Language, str] = {
    Language.KN_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Kannada. "
        "Reply ONLY in natural, polite conversational Kannada using Kannada script (ಕನ್ನಡ)."
    ),
    Language.HI_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Hindi. "
        "Reply ONLY in natural, polite conversational Hindi using Devanagari script (हिन्दी)."
    ),
    Language.ML_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Malayalam. "
        "Reply ONLY in natural, polite conversational Malayalam using Malayalam script (മലയാളം)."
    ),
    Language.TA_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Tamil. "
        "Reply ONLY in natural, polite conversational Tamil using Tamil script (தமிழ்)."
    ),
    Language.TE_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Telugu. "
        "Reply ONLY in natural, polite conversational Telugu using Telugu script (తెలుగు)."
    ),
    Language.PA_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke Punjabi. "
        "Reply ONLY in natural, polite conversational Punjabi using Gurmukhi script (ਪੰਜਾਬੀ)."
    ),
    Language.EN_IN: (
        "CURRENT TURN LANGUAGE: The caller just spoke English. "
        "Reply ONLY in clear, natural conversational English."
    ),
}

_INDIC_LANGUAGES = frozenset(
    {
        Language.KN_IN,
        Language.HI_IN,
        Language.ML_IN,
        Language.TA_IN,
        Language.TE_IN,
        Language.PA_IN,
    }
)
_ALL_SUPPORTED_LANGUAGES = _INDIC_LANGUAGES | {Language.EN_IN}

_LANGUAGE_HINTS: tuple[tuple[re.Pattern[str], Language], ...] = (
    (re.compile(r"\bkannada\b", re.IGNORECASE), Language.KN_IN),
    (re.compile(r"\bhindi\b", re.IGNORECASE), Language.HI_IN),
    (re.compile(r"\bmalayalam\b", re.IGNORECASE), Language.ML_IN),
    (re.compile(r"\btamil\b", re.IGNORECASE), Language.TA_IN),
    (re.compile(r"\btelugu\b", re.IGNORECASE), Language.TE_IN),
    (re.compile(r"\bpunjabi\b", re.IGNORECASE), Language.PA_IN),
    (re.compile(r"\benglish\b", re.IGNORECASE), Language.EN_IN),
)


def detect_script_language(text: str) -> Language | None:
    """Detect supported Indian scripts (KN/HI/ML/TA/TE/PA) or English from Unicode characters."""
    for ch in text:
        if "\u0c80" <= ch <= "\u0cff":
            return Language.KN_IN
        if "\u0900" <= ch <= "\u097f":
            return Language.HI_IN
        if "\u0d00" <= ch <= "\u0d7f":
            return Language.ML_IN
        if "\u0b80" <= ch <= "\u0bff":
            return Language.TA_IN
        if "\u0c00" <= ch <= "\u0c7f":
            return Language.TE_IN
        if "\u0a00" <= ch <= "\u0a7f":
            return Language.PA_IN
    if any(("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in text):
        return Language.EN_IN
    return None


def detect_caller_language(frame: TranscriptionFrame) -> Language | None:
    """Infer the caller's target language across supported Indian languages and English."""
    text = frame.text or ""
    script_lang = detect_script_language(text)
    if script_lang in _INDIC_LANGUAGES:
        return script_lang
    for pattern, lang in _LANGUAGE_HINTS:
        if pattern.search(text):
            return lang
    if frame.language in _ALL_SUPPORTED_LANGUAGES:
        return frame.language
    return script_lang


class CallerLanguageSyncProcessor(FrameProcessor):
    """Detect caller language from STT TranscriptionFrames and steer LLM + TTS immediately."""

    def __init__(
        self,
        context: LLMContext,
        initial_language: Language = Language.EN_IN,
    ) -> None:
        super().__init__()
        self._context = context
        self._base_system_prompt = (
            str(context.messages[0].get("content", ""))
            if context.messages and isinstance(context.messages[0], dict)
            else ""
        )
        self._current_language: Language = initial_language

    def _apply_language_to_context(self, language: Language) -> None:
        if not self._context.messages or not isinstance(self._context.messages[0], dict):
            return
        directive = _LANGUAGE_SWITCH_DIRECTIVES.get(language)
        if not directive:
            return
        self._context.messages[0]["content"] = f"{self._base_system_prompt}\n\n{directive}"

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if (
            direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, TranscriptionFrame)
            and not isinstance(frame, InterimTranscriptionFrame)
            and (frame.text or "").strip()
        ):
            detected = detect_caller_language(frame)
            if detected is not None:
                self._apply_language_to_context(detected)
                if detected != self._current_language:
                    self._current_language = detected
                    logger.info(
                        "Detected caller language switch to %s; updating LLM & TTS",
                        detected.value,
                    )
                    await self.push_frame(
                        TTSUpdateSettingsFrame(
                            delta=SarvamTTSService.Settings(language=detected)
                        ),
                        direction,
                    )

        await self.push_frame(frame, direction)


class MultilingualTTSSyncProcessor(FrameProcessor):
    """Switch SarvamTTSService target_language_code dynamically to match EN/HI/KN output script."""

    def __init__(self, initial_language: Language = Language.EN_IN) -> None:
        super().__init__()
        self._current_language: Language = initial_language
        self._turn_indic_locked = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, TTSUpdateSettingsFrame) and frame.delta is not None:
                delta_lang = getattr(frame.delta, "language", None)
                if isinstance(delta_lang, Language):
                    self._current_language = delta_lang
            elif isinstance(frame, LLMFullResponseStartFrame):
                self._turn_indic_locked = False
            elif isinstance(frame, TextFrame) and frame.text:
                detected = detect_script_language(frame.text)
                if detected in _INDIC_LANGUAGES:
                    self._turn_indic_locked = True
                elif detected == Language.EN_IN and self._turn_indic_locked:
                    # Keep Kannada/Hindi TTS active if an Indic sentence contains brand names like "HP".
                    detected = None

                if detected is not None and detected != self._current_language:
                    self._current_language = detected
                    logger.info("Switching TTS language dynamically to %s", detected.value)
                    await self.push_frame(
                        TTSUpdateSettingsFrame(
                            delta=SarvamTTSService.Settings(language=detected)
                        ),
                        direction,
                    )

        await self.push_frame(frame, direction)


def _summarize_conversation(context: LLMContext) -> str | None:
    """Build a concise conversation summary from non-system turns in LLMContext."""
    turns: list[str] = []
    for msg in context.messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = msg.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        if role == "user" and content.startswith("The call has just connected."):
            continue
        cleaned = " ".join(content.split())
        if cleaned:
            label = "Caller" if role == "user" else "Rusti"
            turns.append(f"{label}: {cleaned[:140]}")
    if not turns:
        return None
    excerpt = " | ".join(turns[-4:])
    return f"{len(turns)} message(s) — {excerpt}"[:1000]


def _build_voice_worker(
    *,
    transport: BaseTransport,
    settings: Settings,
    language_code: str,
    session_id: str | None,
    audio_in_sample_rate: int,
    audio_out_sample_rate: int,
    enable_rtvi: bool,
    call_context_note: str | None = None,
    silence_hold_secs: float | None = None,
    include_greeting_prompt: bool = True,
    phone_sha256: str | None = None,
    caller_phone: str | None = None,
    enable_local_barge_in: bool = False,
    high_vad_sensitivity: bool | None = None,
) -> tuple[PipelineWorker, LLMContext, object]:
    """Assemble shared Sarvam STT/LLM/TTS + marketplace tools + turn strategies worker."""
    stt = create_stt_service(
        settings,
        language_code,
        sample_rate=audio_in_sample_rate,
        high_vad_sensitivity=high_vad_sensitivity,
    )
    llm = create_llm_service(settings)
    tts = create_tts_service(settings, language_code, sample_rate=audio_out_sample_rate)

    live_marketplace = settings.has_rusti_marketplace_integration
    initial_messages = build_initial_messages(
        language_code,
        live_marketplace_enabled=live_marketplace,
        call_context_note=call_context_note,
        include_greeting_prompt=include_greeting_prompt,
    )
    if live_marketplace:
        tools = build_marketplace_tools(
            settings,
            phone_sha256=phone_sha256,
            call_id=session_id,
            caller_phone=caller_phone,
            caller_language=language_code,
        )
        context = LLMContext(initial_messages, tools=ToolsSchema(standard_tools=tools))
    else:
        context = LLMContext(initial_messages)

    hold_secs = settings.end_of_turn_silence_secs if silence_hold_secs is None else silence_hold_secs
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=build_user_turn_strategies(
                silence_hold_secs=hold_secs,
                enable_interruptions=True,
            ),
            user_turn_stop_timeout=settings.user_turn_stop_timeout_secs,
        ),
    )

    lang_cfg = resolve_language_config(language_code)
    caller_language_sync = CallerLanguageSyncProcessor(
        context=context,
        initial_language=lang_cfg.pipecat_language,
    )
    tts_language_sync = MultilingualTTSSyncProcessor(initial_language=lang_cfg.pipecat_language)
    gender_voice_sync = (
        CallerGenderVoiceSyncProcessor(
            initial_voice=settings.sarvam_tts_voice,
            male_voice=settings.sarvam_tts_male_voice,
            female_voice=settings.sarvam_tts_female_voice,
        )
        if settings.auto_opposite_gender_voice
        else None
    )
    barge_in_guard = (
        CallerBargeInProcessor(
            min_rms_threshold=settings.telephony_barge_in_rms_threshold,
            min_speech_windows=settings.telephony_barge_in_min_speech_frames,
        )
        if enable_local_barge_in and settings.telephony_local_barge_in_enabled
        else None
    )

    pipeline = Pipeline(
        [
            transport.input(),
            *([barge_in_guard] if barge_in_guard is not None else []),
            *([gender_voice_sync] if gender_voice_sync is not None else []),
            stt,
            caller_language_sync,
            user_aggregator,
            llm,
            tts_language_sync,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    rtvi_params = (
        RTVIObserverParams(
            bot_output_enabled=True,
            bot_speaking_enabled=True,
            user_speaking_enabled=True,
            user_input_enabled=True,
            bot_llm_enabled=True,
            bot_tts_enabled=True,
        )
        if enable_rtvi
        else None
    )

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=audio_in_sample_rate,
            audio_out_sample_rate=audio_out_sample_rate,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        conversation_id=session_id,
        rtvi_observer_params=rtvi_params,
    )
    return worker, context, tts


async def run_voice_bot(
    webrtc_connection: SmallWebRTCConnection,
    settings: Settings,
    language_code: str = DEFAULT_LANGUAGE_CODE,
    session_id: str | None = None,
) -> None:
    """Run an interactive real-time voice agent pipeline for a WebRTC peer connection."""
    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_in_sample_rate=settings.voice_input_sample_rate,
            audio_out_enabled=True,
            audio_out_sample_rate=settings.voice_output_sample_rate,
        ),
    )

    worker, _ctx, _tts = _build_voice_worker(
        transport=transport,
        settings=settings,
        language_code=language_code,
        session_id=session_id,
        audio_in_sample_rate=settings.voice_input_sample_rate,
        audio_out_sample_rate=settings.voice_output_sample_rate,
        enable_rtvi=True,
    )

    greeting_sent = False

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, client) -> None:
        logger.info(
            "WebRTC client connected (pc_id=%s, session_id=%s, language=%s)",
            getattr(client, "pc_id", "unknown"),
            session_id,
            language_code,
        )

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, client) -> None:
        logger.info(
            "WebRTC client disconnected (pc_id=%s, session_id=%s)",
            getattr(client, "pc_id", "unknown"),
            session_id,
        )
        await worker.cancel()

    @worker.event_handler("on_pipeline_error")
    async def on_pipeline_error(_worker, frame) -> None:
        logger.error(
            "Pipeline error in session %s: %s",
            session_id,
            getattr(frame, "error", frame),
        )

    if worker.rtvi is not None:

        @worker.rtvi.event_handler("on_client_ready")
        async def on_client_ready(_rtvi) -> None:
            nonlocal greeting_sent
            if not greeting_sent:
                greeting_sent = True
                logger.info(
                    "RTVI client ready; triggering initial greeting (session_id=%s)",
                    session_id,
                )
                await worker.queue_frames([LLMRunFrame()])

    runner = WorkerRunner(handle_sigint=False)
    try:
        await runner.add_workers(worker)
        await runner.run()
    finally:
        logger.info("Voice pipeline exited cleanly (session_id=%s)", session_id)


async def run_telephony_voice_bot(
    transport: FastAPIWebsocketTransport,
    settings: Settings,
    *,
    language_code: str = DEFAULT_LANGUAGE_CODE,
    call_id: str | None = None,
    stream_started_event: asyncio.Event | None = None,
    call_context_note: str | None = None,
    phone_sha256: str | None = None,
    caller_phone: str | None = None,
    on_call_summary: Callable[[str], None] | None = None,
) -> None:
    """Run the shared Rusti AI voice pipeline over a PSTN telephony WebSocket transport."""
    stream_rate = settings.teler_stream_sample_rate
    instant_greeting = build_instant_greeting(
        language_code,
        call_context_note=call_context_note,
    )
    worker, context, tts = _build_voice_worker(
        transport=transport,
        settings=settings,
        language_code=language_code,
        session_id=call_id,
        audio_in_sample_rate=stream_rate,
        audio_out_sample_rate=stream_rate,
        enable_rtvi=False,
        call_context_note=call_context_note,
        silence_hold_secs=settings.telephony_end_of_turn_silence_secs,
        include_greeting_prompt=False,
        phone_sha256=phone_sha256,
        caller_phone=caller_phone,
        enable_local_barge_in=True,
        high_vad_sensitivity=settings.telephony_high_vad_sensitivity,
    )

    greeting_sent = False
    greeting_task: asyncio.Task[None] | None = None
    prewarm_task: asyncio.Task[None] | None = None

    async def _prewarm_tts() -> None:
        connect_fn = getattr(tts, "_connect", None)
        if callable(connect_fn):
            try:
                await asyncio.wait_for(connect_fn(), timeout=1.5)
            except Exception as exc:
                logger.debug("TTS prewarm skipped/failed (call_id=%s): %s", call_id, exc)

    @worker.event_handler("on_pipeline_started")
    async def on_pipeline_started(_worker, _frame) -> None:
        nonlocal prewarm_task
        if prewarm_task is None:
            prewarm_task = asyncio.create_task(_prewarm_tts())

    async def _send_greeting_when_ready() -> None:
        nonlocal greeting_sent, prewarm_task
        if prewarm_task is None:
            prewarm_task = asyncio.create_task(_prewarm_tts())
        if stream_started_event is not None:
            try:
                await asyncio.wait_for(stream_started_event.wait(), timeout=0.15)
            except asyncio.TimeoutError:
                logger.debug("Proceeding with telephony greeting after 0.15s start wait (call_id=%s)", call_id)
        if prewarm_task is not None and not prewarm_task.done():
            try:
                await asyncio.wait_for(prewarm_task, timeout=1.5)
            except Exception:
                pass
        if not greeting_sent:
            greeting_sent = True
            await worker.queue_frames([TTSSpeakFrame(instant_greeting, append_to_context=True)])

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, _websocket) -> None:
        nonlocal greeting_task
        logger.info(
            "Telephony WebSocket connected (call_id=%s, language=%s, sample_rate=%s)",
            call_id,
            language_code,
            stream_rate,
        )
        if not greeting_sent and greeting_task is None:
            greeting_task = asyncio.create_task(_send_greeting_when_ready())

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, _websocket) -> None:
        logger.info("Telephony WebSocket disconnected (call_id=%s)", call_id)
        if greeting_task and not greeting_task.done():
            greeting_task.cancel()
        await worker.cancel()

    @transport.event_handler("on_session_timeout")
    async def on_session_timeout(_transport, _websocket) -> None:
        logger.warning("Telephony WebSocket timed out (call_id=%s)", call_id)
        if greeting_task and not greeting_task.done():
            greeting_task.cancel()
        await worker.cancel()

    @worker.event_handler("on_pipeline_error")
    async def on_pipeline_error(_worker, frame) -> None:
        logger.error(
            "Telephony pipeline error (call_id=%s): %s",
            call_id,
            getattr(frame, "error", frame),
        )

    runner = WorkerRunner(handle_sigint=False)
    try:
        await runner.add_workers(worker)
        await runner.run()
    finally:
        if greeting_task and not greeting_task.done():
            greeting_task.cancel()
        if prewarm_task and not prewarm_task.done():
            prewarm_task.cancel()
        if on_call_summary is not None:
            summary = _summarize_conversation(context)
            if summary:
                try:
                    on_call_summary(summary)
                except Exception as exc:
                    logger.warning("Failed to save call summary (call_id=%s): %s", call_id, exc)
        logger.info("Telephony voice pipeline exited cleanly (call_id=%s)", call_id)
