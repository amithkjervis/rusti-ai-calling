"""Low-latency local PSTN speech-onset barge-in detector for telephony calls."""

import logging
import time

import numpy as np

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    ProposedUserStartedSpeakingFrame,
    UserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.pipeline.voice_gender import estimate_pitch_hz

logger = logging.getLogger("rusti_calling.barge_in")

_WINDOW_SECS = 0.030
_START_SPEAKING_GUARD_SECS = 0.15
_REFRACTORY_COOLDOWN_SECS = 0.90
_STRONG_SPEECH_RMS_MULTIPLIER = 1.85


def is_speech_interrupt_window(
    pcm_bytes: bytes,
    sample_rate: int,
    *,
    num_channels: int = 1,
    min_rms_threshold: float = 950.0,
) -> bool:
    """Return True if a ~30ms PCM window shows voiced or high-energy human speech."""
    if not pcm_bytes or sample_rate < 8000 or len(pcm_bytes) < 4:
        return False

    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 4:
        return False

    samples = np.frombuffer(pcm_bytes[:usable_len], dtype=np.int16)
    if num_channels > 1:
        frame_count = len(samples) // num_channels
        if frame_count <= 0:
            return False
        samples = samples[: frame_count * num_channels].reshape(-1, num_channels).mean(axis=1)

    if len(samples) < int(sample_rate * 0.020):
        return False

    x = samples.astype(np.float64)
    x = x - np.mean(x)
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < min_rms_threshold:
        return False

    # Strongly energetic unvoiced bursts (e.g. consonants like "s", "sh", "wait") or voiced pitch both count.
    if rms >= (min_rms_threshold * _STRONG_SPEECH_RMS_MULTIPLIER):
        return True

    return estimate_pitch_hz(pcm_bytes, sample_rate, num_channels=num_channels) is not None


class CallerBargeInProcessor(FrameProcessor):
    """Emit ProposedUserStartedSpeakingFrame immediately when a caller speaks over the bot.

    FreJun PSTN audio runs without local Silero/ONNX VAD, so relying solely on remote
    Sarvam STT VAD can delay barge-in over ongoing bot audio. This lightweight pure-numpy
    detector monitors incoming PCM only while the bot is actively speaking and signals
    Pipecat's ExternalUserTurnStartStrategy within ~90ms of real speech onset.
    """

    def __init__(
        self,
        *,
        min_rms_threshold: float = 950.0,
        min_speech_windows: int = 3,
        start_speaking_guard_secs: float = _START_SPEAKING_GUARD_SECS,
        refractory_secs: float = _REFRACTORY_COOLDOWN_SECS,
    ) -> None:
        super().__init__()
        self._min_rms_threshold = float(min_rms_threshold)
        self._min_speech_windows = max(1, int(min_speech_windows))
        self._start_speaking_guard_secs = max(0.0, float(start_speaking_guard_secs))
        self._refractory_secs = max(0.1, float(refractory_secs))

        self._bot_speaking = False
        self._bot_started_at: float | None = None
        self._last_triggered_at: float | None = None
        self._consecutive_speech_windows = 0
        self._pcm_buffer = bytearray()
        self._buffer_sample_rate = 16000
        self._buffer_channels = 1

    def _reset_detection(self) -> None:
        self._pcm_buffer.clear()
        self._consecutive_speech_windows = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
            self._bot_started_at = time.monotonic()
            self._reset_detection()
        elif isinstance(frame, (BotStoppedSpeakingFrame, InterruptionFrame)):
            self._bot_speaking = False
            self._bot_started_at = None
            self._reset_detection()
        elif isinstance(frame, (ProposedUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            self._consecutive_speech_windows = 0
        elif direction == FrameDirection.DOWNSTREAM and isinstance(frame, InputAudioRawFrame):
            if self._bot_speaking:
                await self._check_barge_in(frame)

        await self.push_frame(frame, direction)

    async def _check_barge_in(self, frame: InputAudioRawFrame) -> None:
        now = time.monotonic()
        if (
            self._bot_started_at is not None
            and (now - self._bot_started_at) < self._start_speaking_guard_secs
        ):
            return
        if (
            self._last_triggered_at is not None
            and (now - self._last_triggered_at) < self._refractory_secs
        ):
            return

        if frame.sample_rate < 8000 or not frame.audio:
            return
        if frame.sample_rate != self._buffer_sample_rate or frame.num_channels != self._buffer_channels:
            self._reset_detection()
            self._buffer_sample_rate = frame.sample_rate
            self._buffer_channels = max(1, frame.num_channels)

        self._pcm_buffer.extend(frame.audio)
        window_bytes = int(self._buffer_sample_rate * _WINDOW_SECS) * 2 * self._buffer_channels
        if window_bytes <= 0:
            return

        while len(self._pcm_buffer) >= window_bytes:
            chunk = bytes(self._pcm_buffer[:window_bytes])
            del self._pcm_buffer[:window_bytes]
            if is_speech_interrupt_window(
                chunk,
                self._buffer_sample_rate,
                num_channels=self._buffer_channels,
                min_rms_threshold=self._min_rms_threshold,
            ):
                self._consecutive_speech_windows += 1
                if self._consecutive_speech_windows >= self._min_speech_windows:
                    self._last_triggered_at = time.monotonic()
                    self._reset_detection()
                    logger.info("Local PSTN barge-in detected; interrupting bot speech immediately")
                    await self.broadcast_frame(ProposedUserStartedSpeakingFrame)
                    return
            else:
                self._consecutive_speech_windows = 0
