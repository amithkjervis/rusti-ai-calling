"""Tests for low-latency telephony pickup greetings, Sarvam barge-in tuning, and local PSTN barge-in."""

import asyncio
import math

import numpy as np
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    UserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from app.agents import build_instant_greeting
from app.config import Settings
from app.pipeline.barge_in import CallerBargeInProcessor
from app.pipeline.turn_strategies import build_user_turn_strategies
from app.services.voice_services import create_stt_service


def _sine_pcm(freq_hz: float, *, amplitude: int, duration_ms: int = 120, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    t = np.arange(n, dtype=np.float64) / sample_rate
    wave = amplitude * np.sin(2.0 * math.pi * freq_hz * t)
    return wave.astype(np.int16).tobytes()


class _FrameCollector(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.frames: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


def test_telephony_low_latency_and_barge_in_defaults() -> None:
    settings = Settings(_env_file=None, app_env="test", sarvam_api_key="test-sarvam-key")
    assert settings.teler_chunk_size_ms == 100
    assert settings.telephony_high_vad_sensitivity is True
    assert settings.sarvam_interrupt_min_speech_frames == 2
    assert settings.sarvam_min_speech_frames == 2
    assert settings.sarvam_positive_speech_threshold == 0.40
    assert settings.telephony_local_barge_in_enabled is True

    stt = create_stt_service(
        settings,
        "auto",
        sample_rate=16000,
        high_vad_sensitivity=settings.telephony_high_vad_sensitivity,
    )
    assert stt._settings.vad_signals is True
    assert stt._settings.high_vad_sensitivity is True
    assert stt._settings.interrupt_min_speech_frames == 2
    assert stt._settings.min_speech_frames == 2
    assert stt._settings.positive_speech_threshold == 0.40

    greeting = build_instant_greeting("auto")
    assert len(greeting) <= 65


def test_local_barge_in_emits_interruption_frame_when_caller_talks_over_bot() -> None:
    loud_voice = _sine_pcm(140.0, amplitude=3500, duration_ms=120)
    quiet_echo = _sine_pcm(140.0, amplitude=350, duration_ms=120)

    async def _run() -> list[Frame]:
        barge_in = CallerBargeInProcessor(
            min_rms_threshold=950.0,
            min_speech_windows=3,
            start_speaking_guard_secs=0.0,
            refractory_secs=0.5,
        )
        context = LLMContext([{"role": "system", "content": "test"}])
        user_agg, _assistant_agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                user_turn_strategies=build_user_turn_strategies(
                    silence_hold_secs=0.45,
                    enable_interruptions=True,
                ),
            ),
        )
        collector = _FrameCollector()
        pipeline = Pipeline([barge_in, user_agg, collector])
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=16000),
        )
        runner = WorkerRunner(handle_sigint=False)

        async def _drive() -> None:
            await asyncio.sleep(0.05)

            # Bot starts speaking -> quiet echo below threshold must NOT trigger barge-in
            await worker.queue_frames([BotStartedSpeakingFrame()])
            await asyncio.sleep(0.02)
            await worker.queue_frames([InputAudioRawFrame(audio=quiet_echo, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.04)

            # Caller talks over the bot -> triggers ProposedUserStartedSpeakingFrame -> InterruptionFrame
            await worker.queue_frames([InputAudioRawFrame(audio=loud_voice, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.08)

            await worker.queue_frames([BotStoppedSpeakingFrame(), EndFrame()])

        await runner.add_workers(worker)
        await asyncio.gather(runner.run(), _drive())
        return collector.frames

    frames = asyncio.run(_run())
    assert any(isinstance(f, UserStartedSpeakingFrame) for f in frames)
    assert sum(1 for f in frames if isinstance(f, InterruptionFrame)) == 1
