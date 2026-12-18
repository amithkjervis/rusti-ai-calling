"""Tests for pause-tolerant user turn detection, interim transcripts, and barge-in."""

import asyncio

from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    StartFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.workers.runner import WorkerRunner

from app.config import Settings
from app.pipeline import build_user_turn_strategies
from app.services import create_stt_service


class _FrameRecorder(FrameProcessor):
    """Downstream processor recording emitted LLMContextFrames and InterruptionFrames."""

    def __init__(self) -> None:
        super().__init__()
        self.context_messages: list[list[dict]] = []
        self.interruptions: int = 0
        self.pushed_frames: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.pushed_frames.append(frame)
        if isinstance(frame, InterruptionFrame):
            self.interruptions += 1
        elif isinstance(frame, LLMContextFrame):
            self.context_messages.append(
                [dict(m) for m in frame.context.messages]  # snapshot per turn
            )
        await self.push_frame(frame, direction)


async def _run_scenario(actions) -> _FrameRecorder:
    """Run an async sequence of frames through LLMUserAggregator and record outputs."""
    context = LLMContext([{"role": "system", "content": "Rusti AI Assistant"}])
    recorder = _FrameRecorder()
    user_aggregator, _assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=build_user_turn_strategies(
                silence_hold_secs=0.35,
                enable_interruptions=True,
            ),
            user_turn_stop_timeout=4.0,
        ),
    )

    pipeline = Pipeline([user_aggregator, recorder])
    worker = PipelineWorker(
        pipeline,
        enable_rtvi=False,
        idle_timeout_secs=None,
        params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
    )
    runner = WorkerRunner(handle_sigint=False)

    async def _drive() -> None:
        await asyncio.sleep(0.05)
        await actions(worker)
        await worker.queue_frames([EndFrame()])

    await runner.add_workers(worker)
    await asyncio.gather(runner.run(), _drive())
    return recorder


def test_default_vad_and_silence_threshold_settings() -> None:
    """Verify high_vad_sensitivity is False and end-of-turn hold is 1.2-1.5s across languages."""
    settings = Settings(
        _env_file=None,
        app_env="test",
        sarvam_api_key="test-key",
    )
    assert settings.sarvam_high_vad_sensitivity is False
    assert 1.2 <= settings.end_of_turn_silence_secs <= 1.5

    for code, expected_lang in (
        ("en-IN", Language.EN_IN),
        ("hi-IN", Language.HI_IN),
        ("kn-IN", Language.KN_IN),
    ):
        stt = create_stt_service(settings, code)
        assert stt._settings.vad_signals is True
        assert stt._settings.high_vad_sensitivity is False
        assert stt._settings.language == expected_lang


def test_short_pause_combines_phrases_into_single_turn() -> None:
    """Short pause mid-sentence ('I want' -> pause -> 'help') must produce one LLM turn."""

    async def _actions(worker: PipelineWorker) -> None:
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                TranscriptionFrame("I want", "user", "2026-01-01T00:00:00Z", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        # Brief 0.15s thinking pause (< 0.35s hold)
        await asyncio.sleep(0.15)
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                TranscriptionFrame("help", "user", "2026-01-01T00:00:01Z", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        # Wait past the 0.35s hold after user finishes speaking
        await asyncio.sleep(0.55)

    recorder = asyncio.run(_run_scenario(_actions))
    assert len(recorder.context_messages) == 1
    user_messages = [m for m in recorder.context_messages[0] if m["role"] == "user"]
    assert user_messages == [{"role": "user", "content": "I want help"}]


def test_longer_pause_separates_distinct_turns() -> None:
    """Pauses longer than the hold window should finalize the first turn cleanly."""

    async def _actions(worker: PipelineWorker) -> None:
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                TranscriptionFrame("Hello", "user", "2026-01-01T00:00:00Z", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.sleep(0.55)
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                TranscriptionFrame(
                    "Check order RST-1042", "user", "2026-01-01T00:00:02Z", finalized=True
                ),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.sleep(0.55)

    recorder = asyncio.run(_run_scenario(_actions))
    assert len(recorder.context_messages) == 2
    final_user_msgs = [m["content"] for m in recorder.context_messages[-1] if m["role"] == "user"]
    assert final_user_msgs == ["Hello", "Check order RST-1042"]


def test_interim_transcripts_do_not_trigger_llm() -> None:
    """Interim STT transcripts must keep the turn open without invoking the LLM."""

    async def _actions(worker: PipelineWorker) -> None:
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                InterimTranscriptionFrame("I", "user", "2026-01-01T00:00:00Z"),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.sleep(0.15)
        await worker.queue_frames(
            [
                InterimTranscriptionFrame("I want", "user", "2026-01-01T00:00:01Z"),
            ]
        )
        await asyncio.sleep(0.25)
        # Still no LLM call until final TranscriptionFrame arrives and silence elapses
        await worker.queue_frames(
            [
                TranscriptionFrame(
                    "I want my order status", "user", "2026-01-01T00:00:02Z", finalized=True
                ),
            ]
        )
        await asyncio.sleep(0.55)

    recorder = asyncio.run(_run_scenario(_actions))
    assert len(recorder.context_messages) == 1
    user_messages = [m for m in recorder.context_messages[0] if m["role"] == "user"]
    assert user_messages == [{"role": "user", "content": "I want my order status"}]


def test_barge_in_interruption_is_immediate_while_turn_stop_waits() -> None:
    """Speech onset must broadcast InterruptionFrame immediately without premature turn stop."""

    async def _actions(worker: PipelineWorker) -> None:
        await worker.queue_frames([ProposedUserStartedSpeakingFrame()])
        await asyncio.sleep(0.05)
        await worker.queue_frames(
            [
                TranscriptionFrame("Wait", "user", "2026-01-01T00:00:00Z", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.sleep(0.15)
        await worker.queue_frames(
            [
                ProposedUserStartedSpeakingFrame(),
                TranscriptionFrame("check order", "user", "2026-01-01T00:00:01Z", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.sleep(0.55)

    recorder = asyncio.run(_run_scenario(_actions))
    assert recorder.interruptions >= 1
    assert len(recorder.context_messages) == 1
    user_messages = [m for m in recorder.context_messages[0] if m["role"] == "user"]
    assert user_messages == [{"role": "user", "content": "Wait check order"}]
