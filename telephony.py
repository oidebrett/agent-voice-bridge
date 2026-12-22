"""Phone-provider plumbing: webhook signatures, media-stream handshakes, G.711 and paced playback.

Adapted from dialt-recipes (github.com/TrelisResearch/dialt-recipes @ e2a096e, Apache-2.0):
`telnyx.py`, `telephony_audio.py` and the transport half of `twilio.py`. Dialt has been retired, so
the recipes' engine (which spoke to api.dialt.com) is gone; these provider-side pieces are kept
here because they don't depend on the voice engine at all.

Outbound audio is paced at the line's own rate: one 20 ms frame per 20 ms, at most
OUTBOUND_LEAD_MS ahead, with a playback mark every MARK_EVERY_MS. The recipe authors measured
(Twilio dual-channel recording, 2026-09-04) that bursting replies lost a fifth of the frames;
pacing removed every hole longer than 180 ms.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import json
import time
from collections import OrderedDict
from typing import Any, Callable

import numpy as np
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from twilio.request_validator import RequestValidator

LINE_SR = 8_000                 # both providers stream 8 kHz G.711 mu-law
FRAME_MS = 20
FRAME_BYTES = LINE_SR * FRAME_MS // 1_000   # 160 mu-law bytes
OUTBOUND_LEAD_MS = 200
MARK_EVERY_MS = 100
MAX_WS_MESSAGE_CHARS = 65_536
MAX_MULAW_FRAME_BYTES = 4_096


# --- signatures ------------------------------------------------------------------------------

def telnyx_signature_is_valid(public_key: str, payload: bytes, timestamp: str | None,
                              signature: str | None) -> bool:
    """Telnyx signs `timestamp|body` (or the stream URL) with Ed25519; 5-minute window."""
    if not timestamp or not signature:
        return False
    try:
        if abs(time.time() - int(timestamp)) > 300:
            return False
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), timestamp.encode() + b"|" + payload)
    except (ValueError, binascii.Error, InvalidSignature):
        return False
    return True


def twilio_signature_is_valid(auth_token: str, url: str, params: dict[str, Any],
                              signature: str | None) -> bool:
    """Twilio signs the exact external URL it called, form params included for POSTs."""
    if not signature:
        return False
    return RequestValidator(auth_token).validate(url, params, signature)


def connect_stream_twiml(media_url: str, status_url: str) -> str:
    """TwiML that connects the call to the bridge's media websocket, then hangs up after it."""
    media, status = html.escape(media_url, quote=True), html.escape(status_url, quote=True)
    return (f'<Response><Connect><Stream url="{media}" statusCallback="{status}" '
            'statusCallbackMethod="POST" /></Connect><Hangup /></Response>')


# --- media-stream handshakes -----------------------------------------------------------------

async def telnyx_stream_start(websocket: Any) -> tuple[str, str, dict[str, Any]]:
    """Wait for Telnyx's `start`; return (stream_id, call_control_id, media_format)."""
    while True:
        raw = await websocket.receive_text()
        if len(raw) > MAX_WS_MESSAGE_CHARS:
            raise ValueError("Telnyx message too large")
        message = json.loads(raw)
        if message.get("event") == "start":
            start = message.get("start", {})
            stream_id, call_id = message.get("stream_id"), start.get("call_control_id")
            if not isinstance(stream_id, str) or not stream_id or not isinstance(call_id, str) or not call_id:
                raise ValueError("Telnyx start requires stream_id and call_control_id")
            return stream_id, call_id, start.get("media_format", {})
        if message.get("event") in {"stop", "error"}:
            raise ConnectionError("Telnyx stream ended before start")


async def twilio_stream_start(websocket: Any) -> dict[str, Any]:
    """Wait for Twilio's `start` message and return it."""
    while True:
        raw = await websocket.receive_text()
        if len(raw) > MAX_WS_MESSAGE_CHARS:
            raise ValueError("Twilio message too large")
        message = json.loads(raw)
        if message.get("event") == "start":
            start = message.get("start")
            if not isinstance(start, dict) or not start.get("streamSid"):
                raise ValueError("Twilio start message missing streamSid")
            return start
        if message.get("event") == "stop":
            raise ConnectionError("Twilio stream stopped before it started")


class PhoneLine:
    """One provider media websocket in Twilio's message shape (Telnyx differs only slightly).

    Yields the caller's mu-law frames and handles marks, playback clears and outbound media.
    """

    def __init__(self, websocket: Any, provider: str, stream_id: str) -> None:
        self.websocket, self.provider, self.stream_id = websocket, provider, stream_id

    async def send(self, message: dict[str, Any]) -> None:
        if self.provider == "twilio":
            message = {**message, "streamSid": self.stream_id}
        await self.websocket.send_json(message)

    async def media(self, on_mark: Callable[[str], None]):
        """Caller audio as mu-law bytes, until the provider stops the stream."""
        async for raw in self.websocket.iter_text():
            if len(raw) > MAX_WS_MESSAGE_CHARS:
                raise ValueError(f"{self.provider} message too large")
            message = json.loads(raw)
            event = message.get("event")
            if event == "media":
                media = message.get("media", {})
                if self.provider == "telnyx" and media.get("track") != "inbound":
                    continue
                payload = media.get("payload")
                if isinstance(payload, str):
                    data = base64.b64decode(payload, validate=True)
                    if len(data) > MAX_MULAW_FRAME_BYTES:
                        raise ValueError(f"{self.provider} media frame too large")
                    yield data
            elif event == "mark":
                name = message.get("mark", {}).get("name")
                if isinstance(name, str):
                    on_mark(name)
            elif event == "error":
                raise ConnectionError(f"{self.provider} reported a media stream error")
            elif event == "stop":
                return


# --- G.711 mu-law ----------------------------------------------------------------------------

_MULAW_BIAS = 0x84
_MULAW_CLIP = 32_635


def decode_mulaw(data: bytes) -> np.ndarray:
    """G.711 mu-law bytes -> signed 16-bit PCM samples."""
    if not data:
        return np.empty(0, dtype="<i2")
    value = np.bitwise_not(np.frombuffer(data, dtype=np.uint8)).astype(np.int32)
    sign, exponent, mantissa = value & 0x80, (value >> 4) & 0x07, value & 0x0F
    decoded = (((mantissa << 3) + _MULAW_BIAS) << exponent) - _MULAW_BIAS
    return np.where(sign != 0, -decoded, decoded).astype("<i2")


def encode_mulaw(samples: np.ndarray) -> bytes:
    """Signed PCM samples -> G.711 mu-law bytes."""
    if samples.size == 0:
        return b""
    pcm = np.asarray(samples, dtype=np.int32)
    sign = np.where(pcm < 0, 0x80, 0).astype(np.int32)
    magnitude = np.minimum(np.abs(pcm), _MULAW_CLIP) + _MULAW_BIAS
    exponent = np.clip(np.floor(np.log2(magnitude)).astype(np.int32) - 7, 0, 7)
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return (np.bitwise_not(sign | (exponent << 4) | mantissa) & 0xFF).astype(np.uint8).tobytes()


# --- paced playback --------------------------------------------------------------------------

class PlaybackLedger:
    """Audio sent to the provider but not yet acknowledged as played, by mark name."""

    def __init__(self) -> None:
        self._pending: OrderedDict[str, float] = OrderedDict()
        self._sequence = 0
        self.changed = asyncio.Event()

    def add(self, duration_ms: float) -> str:
        self._sequence += 1
        name = f"voice-{self._sequence}"
        self._pending[name] = duration_ms
        self.changed.set()
        return name

    def acknowledge(self, name: str) -> None:
        if self._pending.pop(name, None) is not None:
            self.changed.set()

    def pending_ms(self) -> float:
        return sum(self._pending.values())

    def clear(self) -> None:
        self._pending.clear()
        self.changed.set()


class PacedPlayer:
    """Queue mu-law for the caller and send it at the line's rate, with playback marks."""

    def __init__(self, line: PhoneLine) -> None:
        self.line = line
        self.ledger = PlaybackLedger()
        self._buffer = bytearray()
        self._ready = asyncio.Event()
        self._last_sent_at = 0.0

    def queue(self, mulaw: bytes) -> None:
        if mulaw:
            self._buffer.extend(mulaw)
            self._ready.set()

    def buffered_ms(self) -> float:
        return len(self._buffer) * 1_000 / LINE_SR

    async def clear(self) -> None:
        """Barge-in: drop everything queued or already on its way to the caller."""
        self._buffer.clear()
        self.ledger.clear()
        await self.line.send({"event": "clear"})

    def idle(self) -> bool:
        """Nothing queued, and everything sent has been played: confirmed by the provider's
        marks, or 1 s after the last frame (frames go out in real time, at most 200 ms ahead),
        so a provider that never echoes a mark can't keep the line "busy" forever."""
        if self._buffer:
            return False
        return not self.ledger.pending_ms() or asyncio.get_running_loop().time() - self._last_sent_at > 1.0

    async def drain(self, timeout_s: float) -> None:
        try:
            async with asyncio.timeout(timeout_s):
                while not self.idle():
                    self.ledger.changed.clear()
                    if self.idle():
                        return
                    await self.ledger.changed.wait()
        except TimeoutError:
            pass

    async def _mark(self, duration_ms: float) -> None:
        await self.line.send({"event": "mark", "mark": {"name": self.ledger.add(duration_ms)}})

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_at, unmarked_ms = loop.time(), 0.0
        while True:
            if len(self._buffer) < FRAME_BYTES:
                if self._buffer:
                    # A partial frame: more of the reply usually follows within a few ms. Pad it
                    # with silence only when nothing does, i.e. it is the end of the reply.
                    self._ready.clear()
                    try:
                        await asyncio.wait_for(self._ready.wait(), 0.1)
                    except TimeoutError:
                        if 0 < len(self._buffer) < FRAME_BYTES:
                            self._buffer.extend(b"\xff" * (FRAME_BYTES - len(self._buffer)))
                    continue
                if unmarked_ms:
                    await self._mark(unmarked_ms)
                    unmarked_ms = 0.0
                self._ready.clear()
                await self._ready.wait()
                next_at = loop.time()
                continue
            chunk = bytes(self._buffer[:FRAME_BYTES])
            del self._buffer[:FRAME_BYTES]
            await self.line.send({"event": "media", "media": {"payload": base64.b64encode(chunk).decode("ascii")}})
            self._last_sent_at = loop.time()
            unmarked_ms += FRAME_MS
            if unmarked_ms >= MARK_EVERY_MS:
                await self._mark(unmarked_ms)
                unmarked_ms = 0.0
            next_at += FRAME_MS / 1_000
            delay = next_at - loop.time() - OUTBOUND_LEAD_MS / 1_000
            if delay > 0:
                await asyncio.sleep(delay)
