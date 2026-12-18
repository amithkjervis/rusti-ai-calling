"""Tests for acoustic caller gender detection and opposite-gender TTS voice switching."""

import asyncio

import numpy as np
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from app.pipeline.voice_gender import (
    CallerGenderVoiceSyncProcessor,
    classify_caller_voice_gender,
    estimate_pitch_hz,
)


class _FrameCollector(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.frames: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


def _synth_pstn_voice_bytes(f0_hz: float, *, sample_rate: int = 16000, duration_secs: float = 0.04) -> bytes:
    """Synthesize voiced speech with PSTN <300 Hz fundamental attenuation."""
    t = np.arange(int(sample_rate * duration_secs)) / sample_rate
    signal = np.zeros_like(t)
    for harmonic in range(1, 10):
        freq = harmonic * f0_hz
        if freq < 3400.0:
            gain = 0.08 if freq < 300.0 else (1.0 / harmonic)
            signal += gain * np.sin(2.0 * np.pi * freq * t)
    signal = signal / (np.max(np.abs(signal)) + 1e-9) * 8000.0
    return signal.astype(np.int16).tobytes()


def test_pitch_estimation_and_gender_classification() -> None:
    """Verify PSTN harmonic male and female voices classify accurately while noise is ignored."""
    male_pitch = estimate_pitch_hz(_synth_pstn_voice_bytes(120.0), 16000)
    female_pitch = estimate_pitch_hz(_synth_pstn_voice_bytes(215.0), 16000)
    assert male_pitch is not None and 110.0 <= male_pitch <= 130.0
    assert female_pitch is not None and 205.0 <= female_pitch <= 225.0

    assert classify_caller_voice_gender([118.0, 121.0, 120.0, 119.0]) == "male"
    assert classify_caller_voice_gender([210.0, 218.0, 214.0, 216.0]) == "female"
    # Overlap deadzone (160-180 Hz) stays undecided rather than flipping erratically
    assert classify_caller_voice_gender([168.0, 170.0, 171.0, 169.0]) is None

    rng = np.random.default_rng(42)
    noise_pcm = (rng.normal(0.0, 2500.0, size=640)).astype(np.int16).tobytes()
    assert estimate_pitch_hz(noise_pcm, 16000) is None
    silence_pcm = np.zeros(640, dtype=np.int16).tobytes()
    assert estimate_pitch_hz(silence_pcm, 16000) is None


def test_caller_gender_switches_ai_voice_dynamically_and_blocks_bot_echo() -> None:
    """Male speech switches TTS to female ('priya'), female speech switches to male ('shubh')."""
    male_chunk = _synth_pstn_voice_bytes(118.0, sample_rate=16000, duration_secs=0.04)
    female_chunk = _synth_pstn_voice_bytes(220.0, sample_rate=16000, duration_secs=0.04)

    async def _run() -> list[Frame]:
        processor = CallerGenderVoiceSyncProcessor(
            initial_voice="shubh",
            male_voice="shubh",
            female_voice="priya",
            min_voiced_frames=4,
            turn_reset_gap_secs=0.12,
            bot_echo_cooldown_secs=0.05,
        )
        collector = _FrameCollector()
        pipeline = Pipeline([processor, collector])
        worker = PipelineWorker(pipeline, params=PipelineParams())
        runner = WorkerRunner(handle_sigint=False)

        async def _drive() -> None:
            await asyncio.sleep(0.05)

            # While bot is speaking AND during post-stop echo cooldown, female-pitched echo must be ignored
            await worker.queue_frames([BotStartedSpeakingFrame()])
            for _ in range(5):
                await worker.queue_frames([InputAudioRawFrame(female_chunk, sample_rate=16000, num_channels=1)])
            await worker.queue_frames([BotStoppedSpeakingFrame()])
            await asyncio.sleep(0.01)
            for _ in range(5):
                await worker.queue_frames([InputAudioRawFrame(female_chunk, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.06)

            # Male caller speaks -> switches AI to female ('priya')
            for _ in range(5):
                await worker.queue_frames([InputAudioRawFrame(male_chunk, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.16)  # > turn_reset_gap_secs

            # Female caller speaks -> switches AI to male ('shubh')
            for _ in range(5):
                await worker.queue_frames([InputAudioRawFrame(female_chunk, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.05)
            await worker.queue_frames([EndFrame()])

        await runner.add_workers(worker)
        await asyncio.gather(runner.run(), _drive())
        return collector.frames

    frames = asyncio.run(_run())
    voice_updates = [
        f.delta.voice
        for f in frames
        if isinstance(f, TTSUpdateSettingsFrame) and f.delta is not None and f.delta.voice
    ]
    assert voice_updates == ["priya", "shubh"]
