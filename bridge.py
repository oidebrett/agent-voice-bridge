"""Agent voice bridge: phone calls (Telnyx or Twilio) -> voice engine -> OpenClaw / Hermes.

The voice engine holds the conversation: the Trelis cascaded voice agent (voice_engine.py) or, with
VOICE_ENGINE=local, a self-hosted voice server (local_engine.py). This file is the host:
provider webhooks and media streams, which agents a call can reach, and what their tools do. A
provider is enabled when its credentials are in the environment (/opt/agent-voice/.env).

Agents run in the background: Trelis gives a tool 30 s, an agent can take minutes. The agent tool
answers at once ("started"), the voice tells the caller it has asked and keeps talking, and when
the agent answers the bridge hands the answer to the voice as a note, which it speaks as soon as
the line is free. See agents.py for how agents are reached.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
import numpy as np
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect

import agents
from telephony import (
    PhoneLine, connect_stream_twiml, decode_mulaw, encode_mulaw, telnyx_signature_is_valid,
    telnyx_stream_start, twilio_signature_is_valid, twilio_stream_start,
)
from local_engine import LocalVoiceCall
from voice_engine import CallHooks, CallSettings, VoiceCall

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("agent_voice")

# trelis | local. Each has its own prompt: small local models copy "I've asked Jynx." from the Trelis
# one without calling the tool (2026-12-31, Qwen3.5-4B: 0 of 6 requests reached an agent).
ENGINE = os.environ.get("VOICE_ENGINE", "").strip().lower() or "trelis"
if ENGINE not in ("trelis", "local"):
    raise RuntimeError(f"VOICE_ENGINE={ENGINE} is not trelis or local")
DEFAULT_LOCAL_URL = "ws://127.0.0.1:8765/v1/realtime"
DEFAULT_INSTRUCTIONS = (Path(__file__).parent / (
    "instructions.local.md" if ENGINE == "local" else "instructions.md")).read_text().strip()
# The opener, set and reset from the hostmyagents dashboard (over SSH). Read on every call, so a
# change needs no restart and never drops a call in progress. Absent or empty = the default.
GREETING_FILE = Path(os.environ.get("VOICE_GREETING_FILE",
                                    os.path.join(os.environ.get("VOICE_DIR", "/opt/agent-voice"), "greeting.txt")))
GREETING_MAX_CHARS = 300  # the dashboard's limit; a greeting is one short spoken sentence or two
# Trelis voice presets (2026-12-22). Anything else falls back to the default with a warning.
TRELIS_VOICES = ("aoife", "conor", "claire", "hannah", "oliver", "maya", "ethan", "arjun")
END_CALL_TOOL = "end_call"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Config:
    trelis_api_key: str
    trelis_url: str
    local_url: str                # VOICE_ENGINE=local: the voice server's Realtime websocket
    public_base_url: str
    voice: str | None
    language: str
    greeting: str | None          # None = generated from the agent list
    allowed_callers: frozenset[str]  # empty = anyone may call (allowlist off)
    max_calls: int
    max_call_seconds: int
    silence_nudge_s: float   # caller silent this long -> the voice checks in ("Are you still there?")
    silence_end_s: float     # still silent this long after the check-in -> sign off and hang up

    def http_url(self, path: str) -> str:
        return self.public_base_url + path

    def ws_url(self, path: str) -> str:
        return self.public_base_url.replace("https://", "wss://", 1) + path


def load_config() -> Config:
    base = _env("PUBLIC_BASE_URL").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query:
        raise RuntimeError("PUBLIC_BASE_URL must be an HTTPS origin, e.g. https://agents.example.com")
    local_url = _env("VOICE_LOCAL_URL") or DEFAULT_LOCAL_URL
    if ENGINE == "local":
        if urlsplit(local_url).scheme not in ("ws", "wss") or not urlsplit(local_url).hostname:
            raise RuntimeError("VOICE_LOCAL_URL must be a ws:// or wss:// URL, e.g. " + DEFAULT_LOCAL_URL)
    elif not _env("TRELIS_API_KEY"):
        raise RuntimeError("TRELIS_API_KEY is required (console.trelis.com)")
    voice = _env("TRELIS_VOICE").lower() or None
    if voice and voice not in TRELIS_VOICES:
        logger.warning("TRELIS_VOICE=%s is not a Trelis voice (%s); using the default", voice, ", ".join(TRELIS_VOICES))
        voice = None
    callers = frozenset(n.strip().replace(" ", "") for n in _env("VOICE_ALLOWED_CALLERS").split(",") if n.strip())
    return Config(trelis_api_key=_env("TRELIS_API_KEY"), trelis_url=_env("TRELIS_URL") or "https://api.trelis.com",
                  local_url=local_url,
                  public_base_url=base, voice=voice, language=_env("VOICE_LANGUAGE") or "en",
                  greeting=_env("VOICE_GREETING") or None, allowed_callers=callers,
                  # A local server takes one call per pipeline, and starts with one.
                  max_calls=int(_env("VOICE_MAX_CALLS", "1" if ENGINE == "local" else "3")),
                  max_call_seconds=int(_env("VOICE_MAX_CALL_SECONDS", "1200")),
                  silence_nudge_s=float(_env("VOICE_SILENCE_NUDGE_SECONDS", "8")),
                  silence_end_s=float(_env("VOICE_SILENCE_END_SECONDS", "30")))


CONFIG = load_config()
TELNYX_ON = bool(_env("TELNYX_API_KEY") and _env("TELNYX_PUBLIC_KEY"))
TWILIO_ON = bool(_env("TWILIO_AUTH_TOKEN"))
if not (TELNYX_ON or TWILIO_ON):
    raise RuntimeError("configure a phone provider: TELNYX_API_KEY + TELNYX_PUBLIC_KEY, or TWILIO_AUTH_TOKEN")
if TELNYX_ON:
    Ed25519PublicKey.from_public_bytes(base64.b64decode(_env("TELNYX_PUBLIC_KEY"), validate=True))
logger.info("engine=%s providers: telnyx=%s twilio=%s mode=%s allowlist=%s", ENGINE, TELNYX_ON, TWILIO_ON, agents.MODE,
            "on" if CONFIG.allowed_callers else "off (anyone may call)")

ACTIVE_CALLS: set[str] = set()


def caller_allowed(number: str | None) -> bool:
    return not CONFIG.allowed_callers or (number or "").replace(" ", "") in CONFIG.allowed_callers


# --- the conversation: prompt, greeting and tools built from the agents reachable right now ----

def tool_manifest(found: list[agents.Agent]) -> list[dict]:
    tools = [{"type": "function", "function": {
        "name": a.tool,
        "description": f"Send a task or question to the caller's {a.kind.capitalize()} agent '{a.spoken}'. "
                       "It can browse, use tools and take minutes, so it runs in the background: this "
                       "returns at once, and the answer arrives later as a system note.",
        "parameters": {"type": "object", "required": ["request"], "properties": {
            "request": {"type": "string", "description": "Full, self-contained instruction for the agent."}}},
    }} for a in found]
    tools.append({"type": "function", "function": {
        "name": END_CALL_TOOL,
        "description": "Hang up. Use only after the caller says goodbye or asks to end the call, and "
                       "after you have said goodbye.",
        "parameters": {"type": "object", "properties": {}},
    }})
    return tools


def instructions(found: list[agents.Agent]) -> str:
    if not found:
        roster = "No agents are reachable right now: apologise and suggest calling back later."
    else:
        roster = "The caller's agents (use the matching tool):\n" + "\n".join(
            f"- {a.spoken} ({a.kind.capitalize()}): {a.tool}" for a in found)
        if len(found) > 1:
            roster += ("\nIf it is not clear which agent the caller wants, ask them to choose. "
                       "They may switch agents at any time during the call.")
    return f"{_env('VOICE_INSTRUCTIONS') or DEFAULT_INSTRUCTIONS}\n\n{roster}"


def custom_greeting() -> str | None:
    try:
        text = " ".join(GREETING_FILE.read_text().split())
    except OSError:
        text = ""
    return (text or CONFIG.greeting or "")[:GREETING_MAX_CHARS] or None


MAX_NAMES_IN_GREETING = 4   # six names took 6 s to read out (2026-12-31)


def greeting(found: list[agents.Agent]) -> str:
    if custom := custom_greeting():
        return custom
    if len(found) > MAX_NAMES_IN_GREETING:
        return "Hi, you've reached your agents. Which one would you like? If you're not sure, ask me who's here."
    if len(found) > 1:
        names = ", ".join(a.spoken for a in found[:-1]) + f" or {found[-1].spoken}"
        return f"Hi, you've reached your agents. Would you like {names}?"
    if found:
        return f"Hi, you're through to {found[0].spoken}. What can I do for you?"
    return "Hi. Sorry, none of your agents are available right now."


# --- caller audio ------------------------------------------------------------------------------

def _alaw_to_mulaw_table() -> bytes:
    """G.711 A-law byte -> mu-law byte, via linear PCM (ITU-T G.711 A-law expansion)."""
    a = np.arange(256, dtype=np.int32) ^ 0x55
    exponent, mantissa = (a >> 4) & 0x07, a & 0x0F
    magnitude = np.where(exponent == 0, (mantissa << 4) + 8, ((mantissa << 4) + 0x108) << (exponent - 1))
    return encode_mulaw(np.where(a & 0x80, magnitude, -magnitude))


ALAW_TO_MULAW = _alaw_to_mulaw_table()


class CallerCodec:
    """Telnyx says PCMU but can send the caller leg's A-law untouched (2026-11-01, Irish mobile).

    Decoded as mu-law, A-law sounds mumbled and clipped, with a -34 dB hiss over every pause, so
    speech detection rarely hears the caller stop and the call seems to go deaf. Decide from the
    bytes themselves: the right decoding has the quieter pauses (A-law silence is 0xD5/0x55, which
    mu-law reads as about +/-700). Frames before the decision pass through.
    """

    DECIDE_AFTER = 25  # frames (~0.5 s; the greeting hold drops these anyway)

    def __init__(self, provider: str) -> None:
        self.provider, self.alaw, self._seen = provider, None, []

    def to_mulaw(self, data: bytes) -> bytes:
        if self.alaw is None:
            self._seen.append(data)
            if len(self._seen) < self.DECIDE_AFTER:
                return data
            self.alaw = self._looks_like_alaw(b"".join(self._seen))
            self._seen = []
            logger.info("[%s] caller audio is %s", self.provider,
                        "A-law (converting to mu-law)" if self.alaw else "mu-law")
        return data.translate(ALAW_TO_MULAW) if self.alaw else data

    @staticmethod
    def _looks_like_alaw(data: bytes) -> bool:
        def quiet_floor(pcm: np.ndarray) -> float:
            frames = pcm[: len(pcm) // 160 * 160].astype(np.float64).reshape(-1, 160)
            return float(np.percentile(np.sqrt((frames ** 2).mean(axis=1)), 20))
        as_mulaw = decode_mulaw(data)
        as_alaw = decode_mulaw(data.translate(ALAW_TO_MULAW))
        return quiet_floor(as_alaw) < quiet_floor(as_mulaw) / 4


# Diagnostics for bad caller audio (2026-11-01: the voice engine's copy of the caller audio was
# loud, clipped and had a steady tone). With VOICE_DEBUG_AUDIO=1 each call keeps the raw
# media-stream payload exactly as the phone provider sent it, and Telnyx records the call itself
# (dual channel), so the two can be compared. Recordings hold caller audio: off by default,
# root-only, for tests.
DEBUG_AUDIO = os.environ.get("VOICE_DEBUG_AUDIO", "").strip().lower() in ("1", "true", "yes")
DEBUG_DIR = Path(os.environ.get("VOICE_DEBUG_DIR", "/var/lib/agent-voice/debug"))

# Seconds between spoken "still working" updates while an agent runs.
PROGRESS_EVERY_S = float(os.environ.get("VOICE_PROGRESS_SECONDS", "20"))


# --- one call ----------------------------------------------------------------------------------

def note(text: str) -> str:
    """A message for the voice from the bridge, never the caller's words (see instructions.md)."""
    return f"[System note, not the caller: {text}]"


async def bridge_call(provider: str, line: PhoneLine, call_id: str) -> None:
    """Run one call: agent tools in the background, caps, transcript and timing logs."""
    session_id = hashlib.sha256(f"{provider}:{call_id}".encode()).hexdigest()
    agent_session = f"voice-{session_id[:16]}"
    found = await agents.discover()
    by_tool = {a.tool: a for a in found}
    jobs: set[asyncio.Task] = set()
    hooks = CallHooks(on_tool_call=lambda cid, name, args: on_tool_call(cid, name, args),
                      busy=lambda: bool(jobs))
    call: VoiceCall | None = None

    async def run_agent(agent: agents.Agent, request: str) -> None:
        started = asyncio.get_running_loop().time()

        async def keep_caller_posted() -> None:
            """Without updates the caller hears nothing between "I've asked" and the answer: on
            2026-10-31 that was 45 s of dead air and the caller hung up. Only when the line is
            free, so it never talks over the caller or another answer."""
            while True:
                await asyncio.sleep(PROGRESS_EVERY_S)
                if call is not None and call.line_free():
                    waited = int(asyncio.get_running_loop().time() - started)
                    call.say(note(f"{agent.spoken} is still working on it ({waited} s so far); no answer "
                                  "yet. Tell the caller in under ten words that it's still working."),
                             retry=False)

        posted = asyncio.create_task(keep_caller_posted())
        try:
            reply = await agents.ask(agent, request, agent_session)
        except asyncio.CancelledError:
            logger.info("[%s] call ended while %s was still working (%.0f s)", provider, agent.name,
                        asyncio.get_running_loop().time() - started)
            raise
        except Exception:  # noqa: BLE001 - the details stay in our log, not the caller's ear
            logger.exception("[%s] %s failed after %.0f s", provider, agent.name,
                             asyncio.get_running_loop().time() - started)
            if call is not None:
                call.say(note(f"{agent.spoken} could not finish the request \"{request[:200]}\". "
                              "Tell the caller plainly and offer to try again."))
            return
        finally:
            posted.cancel()
        logger.info("[%s] <- %s (%.0f s): %s", provider, agent.name,
                    asyncio.get_running_loop().time() - started, reply[:300])
        if call is not None:
            call.say(note(f"{agent.spoken} has answered the request \"{request[:200]}\": {reply[:3000]}\n"
                          "Tell the caller what it found in one or two spoken sentences. Leave out "
                          "hashes, IDs, URLs and other codes unless the caller asked for them."))

    async def on_tool_call(tool_call_id: str, name: str, args: dict) -> str | None:
        if name == END_CALL_TOOL:
            logger.info("[%s] the voice ended the call", provider)
            return call.hang_up() if call is not None else None
        agent = by_tool.get(name)
        if agent is None:
            return "That agent is not available."
        request = str(args.get("request", ""))[:4000]
        if call is not None and (doubt := call.doubt_request(request, agent.spoken)):
            logger.info("[%s] not sent to %s, the caller didn't say it: %s", provider, agent.name, request[:200])
            return doubt
        logger.info("[%s] -> %s: %s", provider, agent.name, request[:200])
        job = asyncio.create_task(run_agent(agent, request))
        jobs.add(job)
        job.add_done_callback(jobs.discard)
        return (f"Started: {agent.spoken} is working on it in the background. Tell the caller in a few "
                "words that you've asked, then wait. Its answer will arrive as a system note; never "
                "guess it.")

    async def call_timer() -> None:
        await asyncio.sleep(CONFIG.max_call_seconds)
        logger.info("[%s] max call length reached; ending call", provider)
        hooks.end_call.set()

    dump = None
    if DEBUG_AUDIO:
        DEBUG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        dump_path = DEBUG_DIR / f"{provider}-{session_id[:16]}.ulaw"
        dump = open(os.open(dump_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
        logger.info("[%s] debug: raw caller payload -> %s (8 kHz mu-law)", provider, dump_path)
    codec = CallerCodec(provider)

    def caller_filter(data: bytes) -> bytes:
        if dump is not None:
            dump.write(data)
        return codec.to_mulaw(data)

    hooks.caller_filter = caller_filter

    async def audio_meter() -> None:
        """Every 10 s: how much caller audio arrived and how much went to the voice engine. Distinguishes
        "the voice stopped answering" from "the caller's audio stopped arriving"."""
        last_in = last_sent = 0
        while True:
            await asyncio.sleep(10)
            if call is not None:
                logger.info("[%s] caller audio: %d frames in 10 s, %d sent to the voice", provider,
                            call.frames_in - last_in, call.frames_sent - last_sent)
                last_in, last_sent = call.frames_in, call.frames_sent

    settings = CallSettings(
        api_key=CONFIG.trelis_api_key, base_url=CONFIG.local_url if ENGINE == "local" else CONFIG.trelis_url,
        tool_acks={a.tool: f"I've asked {a.spoken}." for a in found}, system_prompt=instructions(found),
        greeting=greeting(found), voice=CONFIG.voice, language=CONFIG.language, tools=tool_manifest(found),
        silence_nudge_s=CONFIG.silence_nudge_s, silence_end_s=CONFIG.silence_end_s)
    timer = asyncio.create_task(call_timer())
    meter = asyncio.create_task(audio_meter())
    ACTIVE_CALLS.add(session_id)
    try:
        call = (LocalVoiceCall if ENGINE == "local" else VoiceCall)(provider, line, settings, hooks)
        await call.run()
    finally:
        timer.cancel()
        meter.cancel()
        for job in list(jobs):
            job.cancel()
        ACTIVE_CALLS.discard(session_id)
        if dump is not None:
            dump.close()
        logger.info("[%s] call ended; %s request_id=%s cost=$%s", provider, ENGINE,
                    call.request_id if call else None, call.cost_usd if call else None)


app = FastAPI(title="Agent voice bridge")


@app.get("/healthz")
async def health() -> dict:
    return {"status": "ok", "engine": ENGINE, "telnyx": TELNYX_ON, "twilio": TWILIO_ON, "active_calls": len(ACTIVE_CALLS)}


# --- Telnyx: Call Control + bidirectional media streaming --------------------------------------

async def telnyx_command(call_id: str, action: str, **params) -> None:
    command_id = str(uuid5(NAMESPACE_URL, f"agent-voice:{call_id}:{action}"))  # dedupes webhook retries
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(f"https://api.telnyx.com/v2/calls/{quote(call_id, safe='')}/actions/{action}",
                              headers={"Authorization": f"Bearer {_env('TELNYX_API_KEY')}"},
                              json={"command_id": command_id, **params})
        if action in ("hangup", "reject") and r.status_code == 422:
            return  # the call already ended
        r.raise_for_status()


# ring.py sets this Telnyx client_state on the calls it places (base64 of the text).
RING_CLIENT_STATE = "agent-voice-ring"


def _client_state(payload: dict) -> str:
    try:
        return base64.b64decode(payload.get("client_state") or "").decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def telnyx_stream_params() -> dict:
    return {"stream_url": CONFIG.ws_url("/telnyx/media"), "stream_track": "inbound_track",
            "stream_codec": "PCMU", "stream_bidirectional_mode": "rtp",
            "stream_bidirectional_codec": "PCMU", "stream_bidirectional_target_legs": "self"}


@app.post("/telnyx/voice")
async def telnyx_voice(request: Request) -> Response:
    if not TELNYX_ON:
        raise HTTPException(404)
    raw = await request.body()
    if not telnyx_signature_is_valid(_env("TELNYX_PUBLIC_KEY"), raw, request.headers.get("telnyx-timestamp"),
                                     request.headers.get("telnyx-signature-ed25519")):
        raise HTTPException(403, "invalid Telnyx signature")
    event = json.loads(raw)["data"]
    payload = event["payload"]
    try:
        if event["event_type"] == "call.initiated" and payload.get("direction") == "incoming":
            caller = payload.get("from")
            if not caller_allowed(caller) or len(ACTIVE_CALLS) >= CONFIG.max_calls:
                logger.info("[telnyx] rejecting call from %s (allowlist or call cap)", caller)
                await telnyx_command(payload["call_control_id"], "reject", cause="CALL_REJECTED")
            else:
                logger.info("[telnyx] answering call from %s", caller)
                await telnyx_command(payload["call_control_id"], "answer", **telnyx_stream_params())
        elif event["event_type"] == "call.answered" and _client_state(payload) == RING_CLIENT_STATE:
            # Outbound (agent-voice-ring tags its calls): start the media stream only now.
            # Streaming from the dial itself connects the voice while the phone is still ringing,
            # so the greeting is spoken into the ring (2026-10-22 call). Not for inbound calls:
            # `answer` already streams, and call.answered's direction is not "incoming", so a
            # direction check started a second stream (Telnyx 422, then 202; 2026-12-22 call).
            await telnyx_command(payload["call_control_id"], "streaming_start", **telnyx_stream_params())
        elif event["event_type"] == "streaming.failed":
            await telnyx_command(payload["call_control_id"], "hangup")
        elif event["event_type"] == "call.recording.saved" and DEBUG_AUDIO:
            asyncio.create_task(save_telnyx_recording(payload))
        if event["event_type"] == "call.answered" and DEBUG_AUDIO:
            # Telnyx's own recording of the call, before any media streaming (both directions).
            await telnyx_command(payload["call_control_id"], "record_start", format="wav", channels="dual")
    except httpx.HTTPError:
        logger.exception("Telnyx call command failed")
        raise HTTPException(503) from None
    return Response(status_code=200)


async def save_telnyx_recording(payload: dict) -> None:
    """VOICE_DEBUG_AUDIO: keep Telnyx's recording next to the raw stream dump (its URL expires)."""
    url = (payload.get("recording_urls") or {}).get("wav") or (payload.get("public_recording_urls") or {}).get("wav")
    if not url:
        logger.warning("[telnyx] debug: recording saved without a wav URL")
        return
    path = DEBUG_DIR / f"telnyx-recording-{str(payload.get('call_control_id', 'call'))[-16:]}.wav"
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            r = await client.get(url)
            r.raise_for_status()
        DEBUG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(r.content)
        logger.info("[telnyx] debug: Telnyx recording -> %s (%d bytes)", path, len(r.content))
    except (httpx.HTTPError, OSError):
        logger.exception("[telnyx] debug: could not save the Telnyx recording")


@app.websocket("/telnyx/media")
async def telnyx_media(websocket: WebSocket) -> None:
    if not TELNYX_ON or not telnyx_signature_is_valid(
            _env("TELNYX_PUBLIC_KEY"), CONFIG.ws_url("/telnyx/media").encode(),
            websocket.headers.get("telnyx-timestamp"), websocket.headers.get("telnyx-signature-ed25519")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    call_id = None
    try:
        async with asyncio.timeout(10):
            stream_id, call_id, media_format = await telnyx_stream_start(websocket)
        if media_format != {"encoding": "PCMU", "sample_rate": 8000, "channels": 1}:
            raise ValueError("Telnyx stream requires mono PCMU at 8000 Hz")
        await bridge_call("telnyx", PhoneLine(websocket, "telnyx", stream_id), call_id)
    except (WebSocketDisconnect, ConnectionError):
        pass
    except Exception:
        logger.exception("Telnyx bridge failed")
    finally:
        if call_id:  # closing the media stream alone leaves the phone call up
            try:
                await telnyx_command(call_id, "hangup")
            except httpx.HTTPError:
                logger.exception("Telnyx hangup failed")
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


# --- Twilio: TwiML <Connect><Stream> + Media Streams -------------------------------------------

def twilio_twiml() -> str:
    return connect_stream_twiml(CONFIG.ws_url("/twilio/media"), CONFIG.http_url("/twilio/stream-status"))


async def _twilio_form(request: Request, path: str) -> dict:
    form = dict(await request.form())
    if not twilio_signature_is_valid(_env("TWILIO_AUTH_TOKEN"), CONFIG.http_url(path), form,
                                     request.headers.get("x-twilio-signature")):
        raise HTTPException(403, "invalid Twilio signature")
    return form


@app.post("/twilio/voice")
async def twilio_voice(request: Request) -> Response:
    if not TWILIO_ON:
        raise HTTPException(404)
    form = await _twilio_form(request, "/twilio/voice")
    caller = form.get("From")
    if form.get("Direction", "inbound") == "inbound" and (
            not caller_allowed(caller) or len(ACTIVE_CALLS) >= CONFIG.max_calls):
        logger.info("[twilio] rejecting call from %s (allowlist or call cap)", caller)
        return Response("<Response><Reject /></Response>", media_type="application/xml")
    logger.info("[twilio] connecting call %s from %s", form.get("CallSid"), caller)
    return Response(twilio_twiml(), media_type="application/xml")


@app.post("/twilio/stream-status", status_code=204)
async def twilio_stream_status(request: Request) -> Response:
    if not TWILIO_ON:
        raise HTTPException(404)
    form = await _twilio_form(request, "/twilio/stream-status")
    logger.info("[twilio] stream %s %s %s", form.get("StreamEvent"), form.get("CallSid"), form.get("StreamError") or "")
    return Response(status_code=204)


@app.websocket("/twilio/media")
async def twilio_media(websocket: WebSocket) -> None:
    if not TWILIO_ON or not twilio_signature_is_valid(
            _env("TWILIO_AUTH_TOKEN"), CONFIG.ws_url("/twilio/media"), {},
            websocket.headers.get("x-twilio-signature")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        start = await twilio_stream_start(websocket)
        stream_sid = str(start["streamSid"])
        await bridge_call("twilio", PhoneLine(websocket, "twilio", stream_sid), str(start.get("callSid") or stream_sid))
    except (WebSocketDisconnect, ConnectionError):
        pass
    except Exception:
        logger.exception("Twilio bridge failed")
    finally:  # Twilio ends the call itself: <Hangup/> follows the <Connect>
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
