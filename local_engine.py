"""One phone call through a self-hosted voice server that speaks the OpenAI Realtime protocol
(huggingface/speech-to-speech, `speech-to-speech serve`), instead of the Trelis voice agent.

`LocalSession` gives such a server the shape of a Trelis session (same events, same send methods),
so `VoiceCall` keeps doing the phone side: paced playback, notes, silence check-ins, hang-up.
What differs from Trelis is handled here:

- audio is PCM16 16 kHz both ways;
- the server has no greeting, and text only gets a reply after `response.create`, which it refuses
  while another reply is in progress: the request is then repeated when that reply ends;
- a small local model is slow (seconds) and unreliable at saying fixed words, so the greeting, "I've
  asked <agent>." and the goodbye are not left to the conversation. `speak()` has the server read
  them out in an out-of-band response (short prompt, no history) and then tells the conversation
  they were said. Clips are kept in memory, so repeats play at once;
- "I've asked <agent>." is spoken only when the bridge has really started that agent.

The server has no login: reach it over loopback, a private network or a tunnel only.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

import numpy as np
import soxr
import websockets

from telephony import LINE_SR
from voice_engine import VoiceCall

logger = logging.getLogger("agent_voice")

SERVER_SR = 16_000          # the server's native rate, used when a session names no format
CONNECT_TIMEOUT_S = 10.0    # includes waiting for the previous call's pipeline to be released
CALLER_TURN_MAX_S = 30.0    # a lost end-of-speech or reply can't block notes for longer than this
SPEAK_TIMEOUT_S = 20.0
GOODBYE_TEXT = "Goodbye."
SORRY_TEXT = "Sorry, I didn't get that. Could you say it again?"
# What a caller who means to hang up says. A small model also ends the call on "that is enough,
# thank you" whatever its prompt says (2026-12-31), so end_call alone is not believed at once.
FAREWELL = re.compile(r"\b(good ?bye|bye|hang up|good ?night|see you|(end|finish|stop) (the|this) call|"
                      r"(talk|speak) (to you )?(later|soon)|that(['’]s| is| will be|['’]ll be) all)\b", re.IGNORECASE)
READ_ALOUD = ("You read text aloud. Reply with exactly the text between <text> and </text>, word for word, "
              "without the tags. Never answer it or add anything.")
# The phone-side resampler holds back the end of what it is given until more audio follows, which
# would clip a reply's last sound and play it at the start of the next one: follow with silence.
TAIL = bytes(SERVER_SR // 1000 * 200 * 2)   # 200 ms
MAX_CLIPS = 64
CLIPS: OrderedDict[tuple[str, str], bytes] = OrderedDict()   # (server, text) -> PCM16 at SERVER_SR


# A caller who said only an agent's name had "Please help me with my task." sent to it (2026-12-31).
# After a turn this short, a request must share a word that means something with the caller's words.
SHORT_TURN_WORDS = 8
FILLER = frozenset("a an and at can connect could d do for from get i in is it like me my of on or please put speak "
                   "talk tell that the this through to use want with would you your".split())


def _invented(request: str, turn: str, heard: str, agent: str) -> bool:
    if len(_words(turn)) > SHORT_TURN_WORDS:
        return False
    stems = lambda text: {w[:4] for w in _words(text) if w not in FILLER}  # noqa: E731
    asked = stems(request) - stems(agent) - stems(re.sub("(?=[A-Z])", " ", agent))   # OpenClaw, Open Claw
    return not asked & stems(heard)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


class LocalSession:
    """A Realtime websocket with the parts of a Trelis session that VoiceCall uses."""

    output_sample_rate = SERVER_SR

    def __init__(self, ws: Any, url: str, tool_acks: dict[str, str], on_reply_start: Callable[[], None]) -> None:
        self._ws, self._url, self._acks, self._on_reply_start = ws, url, tool_acks, on_reply_start
        self.request_id: str | None = None
        self._up = soxr.ResampleStream(LINE_SR, SERVER_SR, 1, dtype="int16", quality="HQ")
        self._clock = asyncio.get_running_loop().time
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._speech_since: float | None = None   # the caller is talking
        self._turn_since: float | None = None     # they stopped; the server owes a reply
        self._active: str | None = None           # response in progress
        self._cut: set[str] = set()               # responses the caller interrupted
        self._heard: set[str] = set()             # responses that have produced audio
        self._filled: set[str] = set()            # responses that said something or called a tool
        self._empty = 0                           # replies in a row with nothing in them
        self._idle = asyncio.Event()
        self._idle.set()
        self._reply_wanted = False                # a refused response.create to repeat
        self._note_reply = False                  # the reply asked for last answers a note
        self._note_unheard = False                # it was cut off before the caller heard any of it
        self._tool_names: dict[str, str] = {}
        self._clip: dict[str, Any] | None = None  # the out-of-band reading in progress
        self._speak_lock = asyncio.Lock()
        self._interrupted = asyncio.Event()       # the caller has spoken since speak() began
        self._tasks: set[asyncio.Task] = set()

    # --- what VoiceCall uses ---------------------------------------------------------------

    async def send_audio(self, pcm: bytes) -> None:
        wide = self._up.resample_chunk(np.frombuffer(pcm, dtype="<i2"))
        if wide.size:
            await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(wide.tobytes()).decode()})

    async def send_text(self, text: str) -> None:
        await self._item({"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
        self._note_reply = True
        await self._ask_reply()

    async def send_tool_result(self, call_id: str, content: str) -> None:
        await self._item({"type": "function_call_output", "call_id": call_id, "output": content})
        ack = self._acks.get(self._tool_names.pop(call_id, ""))
        if ack and content.startswith("Started:"):
            await self.speak(ack)
        else:
            await self._idle.wait()   # the reply that made the call has to end first
            await self._ask_reply()

    async def finish(self) -> None:
        await self._ws.close()

    def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[dict[str, Any]]:
        while (event := await self._events.get()) is not None:
            yield event

    # --- fixed words -----------------------------------------------------------------------

    async def speak(self, text: str) -> None:
        """Say exactly this, once the reply in progress has ended; skipped if the caller speaks."""
        async with self._speak_lock:
            self._interrupted.clear()
            await self._idle.wait()
            if self._interrupted.is_set():
                return
            clip = CLIPS.get((self._url, text))
            if clip is None:
                await self._read_aloud(text)
            else:
                self._on_reply_start()
                self._emit("agent.text.delta", delta=text)
                self._audio(clip + TAIL)
                self._emit("agent.speech.pause", reason="end_of_turn")
            if not self._interrupted.is_set():
                await self._item({"type": "message", "role": "assistant",
                                  "content": [{"type": "output_text", "text": text}]})

    async def _read_aloud(self, text: str) -> None:
        clip = self._clip = {"text": text, "audio": bytearray(), "said": "", "id": None, "over": asyncio.Event()}
        self._on_reply_start()
        try:
            await self._send({"type": "response.create", "response": {
                "conversation": "none", "instructions": READ_ALOUD, "tools": [], "tool_choice": "none",
                "input": [{"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": f"Read this aloud: <text>{text}</text>"}]}]}})
            await asyncio.wait_for(clip["over"].wait(), SPEAK_TIMEOUT_S)
        except TimeoutError:
            logger.warning("local voice did not say %r within %.0f s", text[:80], SPEAK_TIMEOUT_S)
            self._emit("agent.speech.pause", reason="timeout")
        finally:
            self._clip = None

    # --- turn state ------------------------------------------------------------------------

    def caller_turn(self) -> bool:
        """The caller is talking, or has stopped and is owed a reply: notes must wait."""
        since = self._speech_since if self._speech_since is not None else self._turn_since
        return since is not None and self._clock() - since < CALLER_TURN_MAX_S

    # --- the wire --------------------------------------------------------------------------

    async def _send(self, event: dict[str, Any]) -> None:
        await self._ws.send(json.dumps(event))

    async def _item(self, item: dict[str, Any]) -> None:
        await self._send({"type": "conversation.item.create", "item": item})

    async def _ask_reply(self) -> None:
        if self._active is not None:
            self._reply_wanted = True
        else:
            await self._send({"type": "response.create"})

    def _emit(self, kind: str, **fields: Any) -> None:
        self._events.put_nowait({"type": kind, **fields})

    def _audio(self, pcm: bytes) -> None:
        self._emit("agent.audio.delta", audio=base64.b64encode(pcm).decode())

    async def receive(self) -> None:
        """Translate the server's events until it hangs up."""
        try:
            async for raw in self._ws:
                await self._on_event(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        finally:
            self._idle.set()
            self._events.put_nowait(None)

    async def _on_event(self, event: dict[str, Any]) -> None:
        kind, rid = event.get("type"), event.get("response_id")
        if kind == "input_audio_buffer.speech_started":
            self._speech_since, self._turn_since = self._clock(), None
            self._interrupted.set()
            if self._active is not None:
                self._cut.add(self._active)
            # Always: a reply is generated faster than it plays, so it may be over but still audible.
            self._emit("agent.speech.pause", reason="barge_in")
        elif kind == "input_audio_buffer.speech_stopped":
            self._speech_since, self._turn_since = None, self._clock()
        elif kind == "conversation.item.input_audio_transcription.completed":
            text = (event.get("transcript") or "").strip()
            if text:
                # The reply to these words has any waiting note in its history: no second one.
                self._note_unheard = self._reply_wanted = False
                self._emit("user.text.delta", delta=text)
                self._emit("user.speech.pause")
            else:                              # a noise: no reply will come
                self._turn_since = None
                if self._note_unheard or self._reply_wanted:
                    self._note_unheard = self._reply_wanted = False
                    self._note_reply = True
                    await self._ask_reply()
        elif kind == "response.created":
            self._active = event["response"]["id"]
            self._idle.clear()
            self._turn_since = None
            if self._clip is not None and self._clip["id"] is None:
                self._clip["id"] = self._active
            self._on_reply_start()
        elif kind == "response.output_audio.delta":
            if rid not in self._cut:
                self._heard.add(rid)
                if self._clip is not None and rid == self._clip["id"]:
                    self._clip["audio"] += base64.b64decode(event["delta"])
                self._emit("agent.audio.delta", audio=event["delta"])
        elif kind == "response.output_audio_transcript.delta":
            if self._clip is not None and rid == self._clip["id"]:
                self._clip["said"] += event["delta"]
            self._filled.add(rid)
            self._emit("agent.text.delta", delta=event["delta"])
        elif kind == "response.function_call_arguments.done":
            self._filled.add(rid)
            self._tool_names[event["call_id"]] = event["name"]
            self._emit("agent.tool_call", call_id=event["call_id"], name=event["name"], arguments=event["arguments"])
        elif kind == "response.done":
            await self._on_reply_done(event["response"])
        elif kind == "error":
            await self._on_error(event.get("error") or {})

    async def _on_reply_done(self, response: dict[str, Any]) -> None:
        rid, status = response["id"], response.get("status")
        cut, heard, filled = rid in self._cut, rid in self._heard, rid in self._filled
        for seen in (self._cut, self._heard, self._filled):
            seen.discard(rid)
        self._active = None
        if not cut:
            self._turn_since = None   # an empty reply can end without ever being announced
        clip = self._clip
        if clip is not None and rid == clip["id"]:
            if status == "completed" and not cut and _words(clip["said"]) == _words(clip["text"]):
                CLIPS[(self._url, clip["text"])] = bytes(clip["audio"])
                while len(CLIPS) > MAX_CLIPS:
                    CLIPS.popitem(last=False)
            clip["over"].set()
        elif self._note_reply:
            self._note_reply = False
            self._note_unheard = cut and not heard
        if heard and not cut:
            self._audio(TAIL)
        self._emit("agent.speech.pause", reason="barge_in" if cut else "end_of_turn", status=status)
        self._idle.set()
        if self.caller_turn():
            return
        if filled or cut or (clip is not None and rid == clip["id"]):
            self._empty = 0
        else:
            # Nothing said and no tool called (e.g. a malformed call the server dropped): the
            # caller would hear silence. Ask once more, then own up.
            self._empty += 1
            logger.warning("local voice gave an empty reply (%s)", status)
            if self._empty == 1:
                self._reply_wanted = True
            else:
                self._empty = 0
                task = asyncio.create_task(VoiceCall._quietly(self.speak(SORRY_TEXT)))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        if self._reply_wanted:
            self._reply_wanted = False
            await self._ask_reply()

    async def _on_error(self, error: dict[str, Any]) -> None:
        if error.get("type") == "conversation_already_has_active_response":
            if self._clip is not None and self._clip["id"] is None:
                self._clip["over"].set()       # the caller got in first: leave the fixed words out
            else:
                self._reply_wanted = True
            return
        self._emit("error", error=error)


class LocalVoiceCall(VoiceCall):
    """VoiceCall on a self-hosted Realtime server. `settings.base_url` is its websocket URL."""

    engine = "local"

    @asynccontextmanager
    async def _open_session(self) -> AsyncIterator[LocalSession]:
        s = self.settings
        ws, session_id = await self._connect(s.base_url)
        session = LocalSession(ws, s.base_url, s.tool_acks, self._start_reply)
        session.request_id = session_id
        tools = [{"type": "function", **t["function"]} for t in s.tools]
        receiver = asyncio.create_task(session.receive())
        greeter = None
        try:
            await session._send({"type": "session.update", "session": {
                "type": "realtime", "instructions": s.system_prompt, "tools": tools}})
            if s.greeting:
                greeter = asyncio.create_task(self._quietly(session.speak(s.greeting)))
            yield session
        finally:
            tasks = [t for t in (receiver, greeter, *session._tasks) if t is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await ws.close()

    @staticmethod
    async def _connect(url: str) -> tuple[Any, str | None]:
        """Connect and claim a pipeline. The server frees the last call's a moment after it ends."""
        deadline = asyncio.get_running_loop().time() + CONNECT_TIMEOUT_S
        while True:
            ws = await websockets.connect(url, open_timeout=CONNECT_TIMEOUT_S, max_size=None)
            try:
                first = json.loads(await asyncio.wait_for(ws.recv(), CONNECT_TIMEOUT_S))
            except BaseException:
                await ws.close()
                raise
            if first.get("type") == "session.created":
                return ws, (first.get("session") or {}).get("id")
            await ws.close()
            error = first.get("error") or {}
            if error.get("type") != "session_limit_reached" or asyncio.get_running_loop().time() > deadline:
                raise ConnectionError(f"local voice server refused the call: {error.get('message') or first}")
            await asyncio.sleep(0.5)

    def _caller_talking(self) -> bool:
        return self._session is not None and self._session.caller_turn()

    _heard = ""            # everything the caller has said
    _request_doubted = ""  # _heard when a request was last doubted

    def _log_caller(self) -> None:
        if said := self._caller_text.strip():
            self._heard += " " + said
        super()._log_caller()

    def doubt_request(self, request: str, agent: str) -> str | None:
        """A request with nothing of the caller's in it: have the voice ask what they want. Once they
        have spoken again the next one is sent, so a paraphrase or translation can't be stuck."""
        spoken_since = self._request_doubted and self._heard != self._request_doubted
        if spoken_since or not _invented(request, self._last_caller_said, self._heard, agent):
            self._request_doubted = ""
            return None
        self._request_doubted = self._heard
        return f"Not sent: the caller has not said what they want. Say only: What should I ask {agent}?"

    _hang_up_doubted = False

    def hang_up(self) -> str | None:
        """The model called end_call. If the caller's words don't sound like a goodbye, keep the
        line open the first time; otherwise say goodbye ourselves if the model hasn't and hang up,
        with no tool result: the conversation is over."""
        if not FAREWELL.search(self._last_caller_said) and not self._hang_up_doubted:
            self._hang_up_doubted = True
            logger.info("[%s] not ending the call on %r", self.provider, self._last_caller_said[:100])
            return "Not done: the caller has not said goodbye. Say only: Okay, what else can I do for you?"
        if not self._end_requested:
            self._end_requested = True
            self._sign_off = asyncio.create_task(self._say_goodbye(self._said_goodbye()))
        return None

    async def _say_goodbye(self, already_said: bool) -> None:
        try:
            if not already_said and self._session is not None:
                await self._quietly(self._session.speak(GOODBYE_TEXT))
            else:
                await asyncio.sleep(0.5)       # let the last of the goodbye arrive
        finally:
            self.hooks.end_call.set()          # run() plays out what is queued before closing
