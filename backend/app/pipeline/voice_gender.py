"""Real-time acoustic pitch (F0) analysis for opposite-gender AI voice switching."""

from collections import deque
from collections.abc import Sequence
import logging
import time
from typing import Literal

import numpy as np

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.tts import SarvamTTSService

logger = logging.getLogger("rusti_calling.voice_gender")

_MIN_F0_HZ = 80.0
_MAX_F0_HZ = 310.0
_MALE_MAX_HZ = 160.0
_FEMALE_MIN_HZ = 180.0
_MIN_RMS_INT16 = 350.0
_MIN_PERIODICITY = 0.45
_ANALYSIS_WINDOW_SECS = 0.035
_DEFAULT_BOT_ECHO_COOLDOWN_SECS = 0.40


def estimate_pitch_hz(
    pcm_bytes: bytes,
    sample_rate: int,
    *,
    num_channels: int = 1,
) -> float | None:
    """Estimate voiced fundamental frequency (F0) from 16-bit PCM using McLeod peak-picking."""
    if not pcm_bytes or sample_rate < 8000 or len(pcm_bytes) < 4:
        return None

    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 4:
        return None

    samples = np.frombuffer(pcm_bytes[:usable_len], dtype=np.int16)
    if num_channels > 1:
        frame_count = len(samples) // num_channels
        if frame_count <= 0:
            return None
        samples = samples[: frame_count * num_channels].reshape(-1, num_channels).mean(axis=1)

    if len(samples) < int(sample_rate * 0.025):
        return None

    x = samples.astype(np.float64)
    x = x - np.mean(x)
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < _MIN_RMS_INT16:
        return None

    min_lag = max(2, int(sample_rate / _MAX_F0_HZ))
    max_lag = min(len(x) // 2 - 1, int(sample_rate / _MIN_F0_HZ))
    if max_lag <= min_lag + 2:
        return None

    n = len(x)
    corrs = np.zeros(max_lag + 1, dtype=np.float64)
    for lag in range(min_lag, max_lag + 1):
        a = x[: n - lag]
        b = x[lag:]
        denom = float(np.sqrt(np.dot(a, a) * np.dot(b, b)))
        if denom > 1e-9:
            corrs[lag] = float(np.dot(a, b) / denom)

    max_r = float(np.max(corrs[min_lag : max_lag + 1]))
    if max_r < _MIN_PERIODICITY:
        return None

    # First-significant-peak rule selects true F0 even when harmonics double or PSTN attenuates <300 Hz.
    threshold = 0.85 * max_r
    for lag in range(min_lag + 1, max_lag):
        if corrs[lag] >= threshold and corrs[lag] >= corrs[lag - 1] and corrs[lag] >= corrs[lag + 1]:
            return float(sample_rate) / float(lag)

    best_lag = int(min_lag + np.argmax(corrs[min_lag : max_lag + 1]))
    return float(sample_rate) / float(best_lag)


def classify_caller_voice_gender(
    pitch_samples_hz: Sequence[float],
    *,
    min_samples: int = 4,
) -> Literal["male", "female"] | None:
    """Classify caller gender from median voiced pitch with a hysteresis deadzone (160-180 Hz)."""
    if len(pitch_samples_hz) < min_samples:
        return None
    median_hz = float(np.median(np.asarray(pitch_samples_hz, dtype=np.float64)))
    if median_hz <= _MALE_MAX_HZ:
        return "male"
    if median_hz >= _FEMALE_MIN_HZ:
        return "female"
    return None


class CallerGenderVoiceSyncProcessor(FrameProcessor):
    """Detect caller voice pitch (male/female) and switch Sarvam TTS to the opposite gender."""

    def __init__(
        self,
        *,
        initial_voice: str,
        male_voice: str = "shubh",
        female_voice: str = "priya",
        min_voiced_frames: int = 4,
        turn_reset_gap_secs: float = 1.0,
        bot_echo_cooldown_secs: float = _DEFAULT_BOT_ECHO_COOLDOWN_SECS,
    ) -> None:
        super().__init__()
        self._current_voice = initial_voice
        self._male_voice = male_voice
        self._female_voice = female_voice
        self._min_voiced_frames = min_voiced_frames
        self._turn_reset_gap_secs = turn_reset_gap_secs
        self._bot_echo_cooldown_secs = max(0.0, bot_echo_cooldown_secs)

        self._pcm_buffer = bytearray()
        self._buffer_sample_rate: int = 16000
        self._buffer_channels: int = 1
        self._pitch_history: deque[float] = deque(maxlen=12)
        self._last_voiced_at: float | None = None
        self._bot_speaking: bool = False
        self._bot_stopped_at: float | None = None

    def _clear_audio_buffers(self) -> None:
        self._pcm_buffer.clear()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
            self._bot_stopped_at = None
            self._clear_audio_buffers()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
            self._bot_stopped_at = time.monotonic()
            self._clear_audio_buffers()
        elif isinstance(frame, InterruptionFrame):
            self._bot_speaking = False
            self._bot_stopped_at = None
            self._clear_audio_buffers()
        elif direction == FrameDirection.DOWNSTREAM and isinstance(frame, InputAudioRawFrame):
            in_echo_cooldown = (
                self._bot_stopped_at is not None
                and (time.monotonic() - self._bot_stopped_at) < self._bot_echo_cooldown_secs
            )
            if not self._bot_speaking and not in_echo_cooldown:
                await self._handle_input_audio(frame)

        await self.push_frame(frame, direction)

    async def _handle_input_audio(self, frame: InputAudioRawFrame) -> None:
        if not frame.audio or frame.sample_rate < 8000:
            return

        if frame.sample_rate != self._buffer_sample_rate or frame.num_channels != self._buffer_channels:
            self._pcm_buffer.clear()
            self._buffer_sample_rate = frame.sample_rate
            self._buffer_channels = max(1, frame.num_channels)

        self._pcm_buffer.extend(frame.audio)
        target_bytes = int(self._buffer_sample_rate * _ANALYSIS_WINDOW_SECS) * 2 * self._buffer_channels
        if len(self._pcm_buffer) < target_bytes:
            return

        chunk = bytes(self._pcm_buffer[:target_bytes])
        del self._pcm_buffer[:target_bytes]

        pitch_hz = estimate_pitch_hz(
            chunk,
            self._buffer_sample_rate,
            num_channels=self._buffer_channels,
        )
        if pitch_hz is None:
            return

        now = time.monotonic()
        if self._last_voiced_at is not None and (now - self._last_voiced_at) > self._turn_reset_gap_secs:
            self._pitch_history.clear()
        self._last_voiced_at = now
        self._pitch_history.append(pitch_hz)

        detected_gender = classify_caller_voice_gender(
            list(self._pitch_history),
            min_samples=self._min_voiced_frames,
        )
        if detected_gender is None:
            return

        target_voice = self._female_voice if detected_gender == "male" else self._male_voice
        if target_voice != self._current_voice:
            self._current_voice = target_voice
            median_hz = float(np.median(np.asarray(self._pitch_history, dtype=np.float64)))
            logger.info(
                "Detected %s caller voice (median_f0=%.1f Hz); switching TTS speaker to '%s'",
                detected_gender,
                median_hz,
                target_voice,
            )
            await self.push_frame(
                TTSUpdateSettingsFrame(
                    delta=SarvamTTSService.Settings(voice=target_voice)
                ),
                FrameDirection.DOWNSTREAM,
            )
