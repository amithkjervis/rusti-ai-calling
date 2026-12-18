"""Custom Pipecat FrameSerializer for FreJun Teler bidirectional audio WebSockets."""

import base64
import binascii
from collections.abc import Awaitable, Callable
import json
import logging
from typing import Any
import uuid

from pipecat.frames.frames import (
    AudioRawFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

logger = logging.getLogger("rusti_calling.teler_serializer")


class TelerFrameSerializer(FrameSerializer):
    """Serializer for FreJun Teler WebSocket `audio/l16` JSON streaming protocol.

    Protocol details verified against FreJun Teler documentation:
    - Inbound `start`: sets stream_id, call_id, and active wire `sample_rate` (8000 or 16000 Hz)
    - Inbound `audio`: JSON containing Base64 PCM (`data.audio_b64` or top-level `audio_b64`)
    - Outbound `audio`: `{"type": "audio", "audio_b64": "<base64 PCM>"}`
    - Outbound barge-in: `{"type": "clear"}` on `InterruptionFrame`
    """

    class InputParams(FrameSerializer.InputParams):
        """Sample rate and RTVI filtering defaults for FreJun Teler."""

        audio_in_sample_rate: int | None = 16000
        audio_out_sample_rate: int = 8000
        ignore_rtvi_messages: bool = True

    def __init__(
        self,
        *,
        call_id: str | None = None,
        stream_id: str | None = None,
        expected_app_id: str | None = None,
        params: InputParams | None = None,
        on_stream_started: Callable[[str | None, str | None], Awaitable[None] | None] | None = None,
    ) -> None:
        resolved_params = params or TelerFrameSerializer.InputParams()
        super().__init__(resolved_params)
        self._params: TelerFrameSerializer.InputParams = resolved_params
        self.call_id = call_id
        self.stream_id = stream_id
        self._expected_app_id = expected_app_id.strip() if expected_app_id else None
        self._on_stream_started = on_stream_started
        self._outbound_chunk_seq = 0

    @staticmethod
    def _extract_start_sample_rate(message: dict[str, Any]) -> int | None:
        data_block = message.get("data")
        if isinstance(data_block, dict) and isinstance(data_block.get("sample_rate"), int):
            return int(data_block["sample_rate"])
        start_block = message.get("start")
        if isinstance(start_block, dict):
            media_fmt = start_block.get("media_format")
            if isinstance(media_fmt, dict) and isinstance(media_fmt.get("sample_rate"), int):
                return int(media_fmt["sample_rate"])
        return None

    async def serialize(self, frame: Frame) -> str | bytes | None:
        """Convert Pipecat frames into FreJun Teler WebSocket JSON messages."""
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"type": "clear"})

        if isinstance(frame, AudioRawFrame):
            pcm_bytes = await self._resample_audio_out(frame)
            if not pcm_bytes:
                return None
            self._outbound_chunk_seq += 1
            chunk_id = f"{self.stream_id or self.call_id or 'teler'}-{self._outbound_chunk_seq}-{uuid.uuid4().hex[:8]}"
            audio_b64 = base64.b64encode(pcm_bytes).decode("ascii")
            return json.dumps(
                {
                    "type": "audio",
                    "audio_b64": audio_b64,
                    "chunk_id": chunk_id,
                }
            )

        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            if self.should_ignore_frame(frame):
                return None
            return json.dumps(frame.message)

        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        """Convert FreJun Teler WebSocket JSON messages into Pipecat frames."""
        try:
            text = data.decode("utf-8") if isinstance(data, bytes) else data
            message = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring non-JSON Teler WebSocket frame")
            return None

        if not isinstance(message, dict):
            return None

        msg_type = message.get("type") or message.get("event")

        if msg_type == "start":
            start_block = message.get("start") if isinstance(message.get("start"), dict) else {}
            incoming_app_id = (
                message.get("voice_app_id")
                or message.get("call_app_id")
                or start_block.get("voice_app_id")
                or start_block.get("call_app_id")
            )
            if (
                self._expected_app_id
                and isinstance(incoming_app_id, str)
                and incoming_app_id.strip()
                and incoming_app_id.strip() != self._expected_app_id
            ):
                logger.warning(
                    "Teler start frame voice_app_id mismatch (call_id=%s)",
                    self.call_id,
                )
                raise ValueError("Mismatched FreJun Voice App ID in WebSocket start frame.")

            self.stream_id = (
                message.get("stream_id")
                or start_block.get("stream_id")
                or self.stream_id
            )
            self.call_id = (
                message.get("call_id")
                or start_block.get("call_id")
                or self.call_id
            )
            negotiated_rate = self._extract_start_sample_rate(message)
            # FreJun `start` metadata may still report 8000 Hz even when `/flow` configured "16k".
            # Only adopt `start` sample_rate if input rate was not explicitly configured.
            if self._params.audio_in_sample_rate is None and negotiated_rate in (8000, 16000):
                self._params.audio_in_sample_rate = negotiated_rate
            logger.info(
                "Teler media stream started (call_id=%s, stream_id=%s, wire_in_rate=%s, start_reported_rate=%s)",
                self.call_id,
                self.stream_id,
                self._params.audio_in_sample_rate,
                negotiated_rate,
            )
            if self._on_stream_started is not None:
                maybe_coro = self._on_stream_started(self.call_id, self.stream_id)
                if maybe_coro is not None:
                    await maybe_coro
            return None

        if msg_type in ("audio", "media"):
            data_block = message.get("data")
            audio_b64: str | None = None
            if isinstance(data_block, dict) and isinstance(data_block.get("audio_b64"), str):
                audio_b64 = data_block["audio_b64"]
            elif isinstance(message.get("audio_b64"), str):
                audio_b64 = message["audio_b64"]
            elif isinstance(message.get("media"), dict) and isinstance(
                message["media"].get("payload"), str
            ):
                audio_b64 = message["media"]["payload"]

            if not audio_b64:
                return None

            try:
                raw_pcm = base64.b64decode(audio_b64, validate=True)
            except (binascii.Error, ValueError):
                logger.warning("Ignoring invalid base64 audio chunk from Teler")
                return None

            if not raw_pcm:
                return None

            target_rate = self._sample_rate or self._params.audio_in_sample_rate
            if self._sample_rate:
                pcm_audio = await self._resample_audio_in(raw_pcm)
            else:
                pcm_audio = raw_pcm
            if not pcm_audio:
                return None

            return InputAudioRawFrame(
                audio=pcm_audio,
                num_channels=1,
                sample_rate=target_rate,
            )

        return None
