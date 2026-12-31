"""One phone call through the Trelis cascaded voice agent (wss://api.trelis.com/v1/duplex/speech).

Trelis holds the conversation: speech recognition, the language model, the voice, turn-taking and
barge-in detection, and the greeting. This module joins it to the phone line:

- caller mu-law 8 kHz -> PCM16 8 kHz -> Trelis (`input_encoding=pcm_s16le&input_sample_rate=8000`;
  the documented `mulaw` value is refused with HTTP 403, 2026-12-22);
- Trelis `agent.audio.delta` (24 kHz PCM16, base64) -> 8 kHz mu-law, paced to the phone line;
- `agent.speech.pause` with reason `barge_in` -> clear the phone's playback buffer;
- `agent.tool_call` -> the host's handler, whose quick result is sent as `tool.result`.

Trelis gives a tool 30 s, and our agents take minutes, so long work is the host's business: it
answers the tool call at once ("started") and later calls `say()` with the outcome. `say()` sends a
`user.text` note only when the line is free, because text sent during a reply cuts that reply off.
Silence check-ins and hang-up after a goodbye are also done here (Trelis has neither).

`LocalVoiceCall` (local_engine.py) runs the same call on a self-hosted voice server instead.

Verified against the live API on 2026-12-22 (greeting, 8 kHz speech -> transcript -> tool call,
late answer injected as user.text and spoken within 1 s, barge-in on caller speech).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

import numpy as np
import soxr
from trelis import AsyncTrelisClient

from telephony import LINE_SR, PacedPlayer, PhoneLine, decode_mulaw, encode_mulaw

logger = logging.getLogger("agent_voice")

# Events too frequent to log one line each (their text is logged as CALLER / VOICE lines).
QUIET_EVENTS = frozenset({"agent.audio.delta", "agent.text.delta", "user.text.delta"})
CALLER_PAUSE_S = 1.2     # no transcript for this long = the caller has stopped talking
REPLY_START_S = 8.0      # a note that gets no reply within this long is sent once more
PLAYBACK_DRAIN_S = 10.0
# The voice sometimes says goodbye without calling end_call (2026-12-22 test): the line then
# stayed open until the silence check-in. A short goodbye from the caller answered by one from the
# voice ends the call.
GOODBYE = re.compile(r"\b(good ?bye|bye)\b", re.IGNORECASE)
GOODBYE_MAX_WORDS = 10


@dataclass
class CallSettings:
    api_key: str
    base_url: str
    system_prompt: str
    greeting: str | None
    voice: str | None
    language: str
    tools: list[dict[str, Any]]
    silence_nudge_s: float
    silence_end_s: float
    # Caller audio is dropped until the greeting starts (at most this long): an early "Hello?"
    # would only barge in on it (seen 2026-10-23; Trelis's Pipecat plugin does the same).
    hold_caller_s: float = 6.0
    # Tool name -> what the caller hears once that agent has been started (local engine only).
    tool_acks: dict[str, str] = field(default_factory=dict)


@dataclass
class CallHooks:
    # (call_id, name, arguments) -> content sent back as tool.result within Trelis's 30 s.
    on_tool_call: Callable[[str, str, dict[str, Any]], Awaitable[str | None]]  # None = no result
    # Caller mu-law frame -> mu-law frame (A-law fix, debug dump). Identity if None.
    caller_filter: Callable[[bytes], bytes] | None = None
    # True while background work is running: no silence check-ins then (progress notes cover it).
    busy: Callable[[], bool] = lambda: False
    end_call: asyncio.Event = field(default_factory=asyncio.Event)


class VoiceCall:
    engine = "trelis"

    def __init__(self, provider: str, line: PhoneLine, settings: CallSettings, hooks: CallHooks) -> None:
        self.provider, self.line, self.settings, self.hooks = provider, line, settings, hooks
        self.player = PacedPlayer(line)
        self.request_id: str | None = None
        self.cost_usd: float | None = None
        self.frames_in = 0
        self.frames_sent = 0
        self._session = None
        self._loop = asyncio.get_running_loop()
        self._greeting_started = asyncio.Event()
        self._responding = False          # a reply is being generated (or a note awaits one)
        self._reply_started = asyncio.Event()
        self._caller_text = ""
        self._last_caller_said = ""
        self._agent_text = ""
        self._last_caller_at = 0.0
        self._quiet_since = self._loop.time()
        self._notes: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
        self._end_requested = False
        self._goodbye_said = False        # the voice has said goodbye: hang up once it has played
        self._last_reply = ""
        self._last_reply_at = 0.0
        self._last_audio_at = 0.0

    # --- what the host calls -------------------------------------------------------------

    def say(self, note: str, *, retry: bool = True) -> None:
        """Have the voice react to a note (e.g. an agent's answer) as soon as the line is free."""
        self._notes.put_nowait((note, retry))

    def line_free(self) -> bool:
        return (self._session is not None and not self._responding and not self._caller_talking()
                and self._notes.empty() and self.player.buffered_ms() < 200)

    def hang_up(self) -> str | None:
        """The voice called end_call. Returns the tool result to send: None once it has said
        goodbye, because any result, even "", sets off one more reply ("Call ended.", "The call
        has ended."); otherwise a prompt for a short goodbye, because with no result Trelis holds
        the reply open and the caller hears silence (2026-12-22 tests)."""
        if self._said_goodbye():
            self._goodbye_said = True
            self.end_after_reply()
            return None
        self.end_after_reply()
        return "Say a short goodbye now and nothing else."

    def doubt_request(self, request: str, agent: str) -> str | None:
        """What to tell the model instead of sending an agent this request; None = send it."""
        return None

    def _said_goodbye(self) -> bool:
        recent = self._loop.time() - self._last_reply_at < 15
        return bool(GOODBYE.search(self._agent_text) or (recent and GOODBYE.search(self._last_reply)))

    def end_after_reply(self) -> None:
        """Hang up once the voice has finished speaking (its goodbye). Safe to call twice."""
        if not self._end_requested:
            self._end_requested = True
            asyncio.create_task(self._end_after_reply())

    # --- the call --------------------------------------------------------------------------

    @asynccontextmanager
    async def _open_session(self) -> AsyncIterator[Any]:
        s = self.settings
        client = AsyncTrelisClient(api_key=s.api_key, base_url=s.base_url)
        try:
            session_cm = client.realtime.voice_agent(
                model="cascade", language=s.language, input_encoding="pcm_s16le",
                input_sample_rate=LINE_SR, system_prompt=s.system_prompt, voice_preset=s.voice,
                greeting=s.greeting, tools=s.tools or None)
            async with session_cm as session:
                yield session
        finally:
            await client.aclose()

    async def run(self) -> None:
        try:
            async with self._open_session() as session:
                self._session = session
                self.request_id = session.request_id
                out_sr = session.output_sample_rate or 24_000
                self._resampler = soxr.ResampleStream(out_sr, LINE_SR, 1, dtype="int16", quality="HQ")
                logger.info("[%s] %s session request_id=%s output=%d Hz", self.provider, self.engine,
                            self.request_id, out_sr)
                if not self.settings.greeting:
                    self._greeting_started.set()
                await self._run_session(session)
        finally:
            self._session = None

    async def _run_session(self, session) -> None:
        agent = asyncio.create_task(self._from_agent(session))
        caller = asyncio.create_task(self._from_caller(session))
        ended = asyncio.create_task(self.hooks.end_call.wait())
        helpers = [asyncio.create_task(self.player.run()), asyncio.create_task(self._send_notes(session)),
                   asyncio.create_task(self._watch_silence())]
        try:
            done, _ = await asyncio.wait({agent, caller, ended}, return_when=asyncio.FIRST_COMPLETED)
            if ended in done or caller in done:
                if caller in done:
                    caller.result()  # re-raise a provider-side error
                await self.player.drain(PLAYBACK_DRAIN_S if ended in done else 0)
                await self._quietly(session.finish())
                try:  # Trelis answers `end` with `done` (connected seconds, cost)
                    await asyncio.wait_for(agent, 3)
                except (TimeoutError, asyncio.CancelledError):
                    pass
            else:
                agent.result()
                await self.player.drain(PLAYBACK_DRAIN_S)
        finally:
            for task in (agent, caller, ended, *helpers):
                task.cancel()
            await asyncio.gather(agent, caller, ended, *helpers, return_exceptions=True)

    @staticmethod
    async def _quietly(send: Awaitable[None]) -> None:
        try:
            await send
        except Exception:  # noqa: BLE001 - the connection is closing; the receive side reports it
            pass

    # caller -> Trelis

    async def _from_caller(self, session) -> None:
        hold_until = self._loop.time() + self.settings.hold_caller_s
        async for mulaw in self.line.media(self.player.ledger.acknowledge):
            self.frames_in += 1
            if self.hooks.caller_filter is not None:
                mulaw = self.hooks.caller_filter(mulaw)
            if not self._greeting_started.is_set():
                if self._loop.time() < hold_until:
                    continue
                self._greeting_started.set()
            await session.send_audio(decode_mulaw(mulaw).tobytes())
            self.frames_sent += 1

    # Trelis -> caller

    async def _from_agent(self, session) -> None:
        async for event in session:
            kind = event.get("type")
            if kind not in QUIET_EVENTS:
                logger.info("[%s] %s %s %s", self.provider, self.engine, kind,
                            json.dumps({k: v for k, v in event.items() if k != "type"}, default=str)[:240])
            if kind == "agent.audio.delta":
                self._start_reply()
                self._last_audio_at = self._loop.time()
                self._greeting_started.set()
                pcm = np.frombuffer(base64.b64decode(event.get("audio", "")), dtype="<i2")
                self.player.queue(encode_mulaw(self._resampler.resample_chunk(pcm)))
            elif kind == "agent.text.delta":
                self._start_reply()
                self._agent_text += event.get("delta", "")
            elif kind == "agent.speech.pause":
                interrupted = event.get("reason") == "barge_in"
                if interrupted:
                    await self.player.clear()
                self._end_reply(interrupted)
            elif kind == "user.text.delta":
                self._caller_text += event.get("delta", "")
                self._last_caller_at = self._loop.time()
            elif kind == "user.speech.pause":
                self._log_caller()
            elif kind == "agent.tool_call":
                asyncio.create_task(self._tool_call(session, event))
            elif kind == "error":
                logger.warning("[%s] %s error %s", self.provider, self.engine, str(event)[:300])
            elif kind == "done":
                self.cost_usd = event.get("cost_usd")
                logger.info("[%s] trelis done: %s s connected, $%s", self.provider,
                            event.get("connected_seconds"), self.cost_usd)
                return

    async def _tool_call(self, session, event: dict[str, Any]) -> None:
        call_id, name = str(event.get("call_id")), str(event.get("name"))
        args = event.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        try:
            content = await asyncio.wait_for(self.hooks.on_tool_call(call_id, name, args), 25)
        except Exception:  # noqa: BLE001 - a failed tool is a result, not a crashed call
            logger.exception("[%s] tool %s failed", self.provider, name)
            content = "That tool failed. Tell the caller plainly."
        if content is not None:  # None: answer nothing (end_call; a result would set off a reply)
            await self._quietly(session.send_tool_result(call_id, content))

    def _start_reply(self) -> None:
        self._responding = True
        self._reply_started.set()
        self._quiet_since = self._loop.time()

    def _end_reply(self, interrupted: bool) -> None:
        self._log_caller()
        said = self._agent_text.strip()
        if said:
            logger.info("[%s] VOICE: %s%s", self.provider, said[:300], " [interrupted]" if interrupted else "")
        if (not interrupted and GOODBYE.search(said) and GOODBYE.search(self._last_caller_said)
                and len(self._last_caller_said.split()) <= GOODBYE_MAX_WORDS):
            logger.info("[%s] caller and voice said goodbye: ending the call", self.provider)
            self.end_after_reply()
        if said:
            self._last_reply, self._last_reply_at = said, self._loop.time()
        self._agent_text = ""
        self._responding = False
        self._quiet_since = self._loop.time()

    def _log_caller(self) -> None:
        if self._caller_text.strip():
            self._last_caller_said = self._caller_text.strip()
            logger.info("[%s] CALLER: %s", self.provider, self._last_caller_said[:300])
            self._caller_text = ""

    def _caller_talking(self) -> bool:
        return self._loop.time() - self._last_caller_at < CALLER_PAUSE_S

    # notes (agent answers, progress, check-ins) -> Trelis, one at a time, never mid-reply

    async def _send_notes(self, session) -> None:
        while True:
            note, retry = await self._notes.get()
            for attempt in range(2 if retry else 1):
                while self._responding or self._caller_talking() or self.player.buffered_ms() >= 200:
                    await asyncio.sleep(0.2)
                self._reply_started.clear()
                self._responding = True  # until the reply ends; a second note now would merge
                await self._quietly(session.send_text(note))
                try:
                    await asyncio.wait_for(self._reply_started.wait(), REPLY_START_S)
                    break
                except TimeoutError:
                    self._responding = False
                    logger.warning("[%s] no reply to a note within %.0f s%s", self.provider,
                                   REPLY_START_S, "; sending it again" if attempt == 0 and retry else "")
            while self._responding:  # let this reply finish before the next note
                await asyncio.sleep(0.2)

    # silence: check in, then sign off and hang up

    async def _watch_silence(self) -> None:
        s = self.settings
        nudged = False
        while not self._end_requested:
            await asyncio.sleep(0.5)
            now = self._loop.time()
            if self._caller_talking():
                nudged = False
            if (self._responding or self._caller_talking() or not self.player.idle()
                    or not self._notes.empty() or self.hooks.busy()):
                self._quiet_since = now
                continue
            quiet = now - self._quiet_since
            if not nudged and quiet >= s.silence_nudge_s:
                nudged = True
                logger.info("[%s] caller silent %.0f s: checking in", self.provider, quiet)
                self.say("[System note, not the caller: the caller has said nothing for a while. "
                         "Briefly check whether they are still there.]", retry=False)
            elif nudged and quiet >= s.silence_end_s:
                logger.info("[%s] caller still silent after the check-in: ending the call", self.provider)
                self.say("[System note, not the caller: the caller has gone quiet. "
                         "Say a short, friendly goodbye.]", retry=False)
                self.end_after_reply()
                return

    async def _end_after_reply(self) -> None:
        await asyncio.sleep(1.5)  # let the goodbye start
        for _ in range(100):      # at most ~20 s of goodbye
            if self._goodbye_said:  # no reply will end it (no tool result): wait for its audio
                if self.player.idle() and self._loop.time() - self._last_audio_at > 0.8:
                    break
            elif not self._responding and self._notes.empty():
                break
            await asyncio.sleep(0.2)
        self.hooks.end_call.set()
