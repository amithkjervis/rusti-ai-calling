"""Custom Pipecat user turn strategies for natural pause tolerance."""

import asyncio

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    InterimTranscriptionFrame,
    ProposedUserStartedSpeakingFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.turns.user_start import (
    ExternalUserTurnStartStrategy,
    TranscriptionUserTurnStartStrategy,
)
from pipecat.turns.user_stop.external_user_turn_stop_strategy import (
    ExternalUserTurnStopStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies


class PauseTolerantExternalUserTurnStopStrategy(ExternalUserTurnStopStrategy):
    """External turn-stop strategy that waits through natural mid-sentence pauses.

    Sarvam's streaming STT emits ``END_SPEECH`` (``ProposedUserStoppedSpeakingFrame``)
    and ``TranscriptionFrame(..., finalized=True)`` at short pauses. Without a hold
    window, ``ExternalUserTurnStopStrategy`` immediately ends the user turn and
    triggers an LLM request on partial phrases like ``"I want"``.

    This subclass holds the external turn-stop decision for ``silence_hold_secs``
    (default 1.35s). If the user resumes speaking or another transcript arrives
    before the timer expires, the timer is cancelled and all finalized transcripts
    continue accumulating inside ``LLMUserAggregator`` as a single user turn.
    """

    def __init__(
        self,
        *,
        silence_hold_secs: float = 1.35,
        timeout: float = 0.5,
        wait_for_transcript: bool = True,
        **kwargs,
    ):
        super().__init__(timeout=timeout, wait_for_transcript=wait_for_transcript, **kwargs)
        if silence_hold_secs < 0:
            raise ValueError("silence_hold_secs must be non-negative.")
        self._silence_hold_secs = silence_hold_secs
        self._silence_hold_task: asyncio.Task | None = None
        self._pending_enable_user_speaking_frames: bool | None = None
        self._pending_confirms_speculation: bool = False

    @property
    def silence_hold_secs(self) -> float:
        """Configured post-speech silence hold duration in seconds."""
        return self._silence_hold_secs

    @property
    def decision_scheduled(self) -> bool:
        """Report True while our post-speech silence hold timer is active."""
        return self._silence_hold_task is not None and not self._silence_hold_task.done()

    async def _cancel_silence_hold_timer(self) -> None:
        if self._silence_hold_task:
            task, self._silence_hold_task = self._silence_hold_task, None
            await self.cancel_task(task)

    async def _reset(self):
        await self._cancel_silence_hold_timer()
        self._pending_enable_user_speaking_frames = None
        self._pending_confirms_speculation = False
        await super()._reset()

    async def cleanup(self):
        """Cancel any pending silence timer before tearing down."""
        await self._cancel_silence_hold_timer()
        await super().cleanup()

    async def process_frame(self, frame: Frame):
        """Cancel pending silence hold when speech or new transcripts arrive."""
        if isinstance(
            frame,
            (
                ProposedUserStartedSpeakingFrame,
                UserStartedSpeakingFrame,
                VADUserStartedSpeakingFrame,
                InterimTranscriptionFrame,
                TranscriptionFrame,
            ),
        ):
            await self._cancel_silence_hold_timer()

        await super().process_frame(frame)

    async def report_user_turn_stopped(
        self,
        *,
        enable_user_speaking_frames: bool | None = None,
        confirms_speculation: bool = False,
    ):
        """Defer turn-stop emission until ``silence_hold_secs`` of silence elapses."""
        if self._silence_hold_secs <= 0:
            await super().report_user_turn_stopped(
                enable_user_speaking_frames=enable_user_speaking_frames,
                confirms_speculation=confirms_speculation,
            )
            return

        await self._cancel_silence_hold_timer()
        self._pending_enable_user_speaking_frames = enable_user_speaking_frames
        self._pending_confirms_speculation = confirms_speculation
        self._silence_hold_task = self.create_task(
            self._silence_hold_handler(),
            f"{self}::_silence_hold_handler",
        )

    async def _silence_hold_handler(self) -> None:
        await asyncio.sleep(self._silence_hold_secs)
        self._silence_hold_task = None

        if not self._turn_open or self._user_speaking or self._seen_interim_results:
            return

        logger.debug(
            f"{self}: silence hold elapsed ({self._silence_hold_secs:.2f}s); finalizing user turn"
        )
        await super().report_user_turn_stopped(
            enable_user_speaking_frames=self._pending_enable_user_speaking_frames,
            confirms_speculation=self._pending_confirms_speculation,
        )


def build_user_turn_strategies(
    *,
    silence_hold_secs: float = 1.35,
    enable_interruptions: bool = True,
) -> UserTurnStrategies:
    """Build turn strategies preserving immediate barge-in and pause-tolerant turn stops."""
    return UserTurnStrategies(
        start=[
            ExternalUserTurnStartStrategy(enable_interruptions=enable_interruptions),
            TranscriptionUserTurnStartStrategy(enable_interruptions=enable_interruptions),
        ],
        stop=[
            PauseTolerantExternalUserTurnStopStrategy(silence_hold_secs=silence_hold_secs),
        ],
    )
