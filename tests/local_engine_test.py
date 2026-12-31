"""LocalVoiceCall against a scripted Realtime server: no models, no phone, a few seconds.

Run: python tests/local_engine_test.py
"""

import asyncio
import base64
import json
import re
import sys
import unittest
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import local_engine  # noqa: E402
from local_engine import LocalVoiceCall  # noqa: E402
from voice_engine import CallHooks, CallSettings  # noqa: E402

PCM = base64.b64encode(b"\x00\x10" * 8000).decode()   # 500 ms at 16 kHz


class FakeServer:
    """Keeps the server's rules that matter: one reply at a time, no reply without response.create."""

    def __init__(self):
        self.got, self.ws, self.n, self.active, self.hold, self.busy_connects = [], None, 0, None, False, 0

    async def handle(self, ws):
        if self.busy_connects:
            self.busy_connects -= 1
            await ws.send(json.dumps({"type": "error", "error": {"type": "session_limit_reached", "message": "full"}}))
            return
        self.ws = ws
        await self.send(type="session.created", session={"id": "s1"})
        async for raw in ws:
            event = json.loads(raw)
            if event["type"] == "input_audio_buffer.append":
                continue
            self.got.append(event)
            if event["type"] == "response.create":
                if self.active:
                    await self.send(type="error", error={"type": "conversation_already_has_active_response"})
                    continue
                r = event.get("response") or {}
                text = re.search("<text>(.*)</text>", r["input"][0]["content"][0]["text"])[1] if r.get("conversation") == "none" else "Reply."
                await self.begin()
                if not self.hold:
                    await self.say(text)
                    await self.end()

    async def send(self, **event):
        await self.ws.send(json.dumps(event))

    async def begin(self):
        self.n += 1
        self.active = f"r{self.n}"
        await self.send(type="response.created", response={"id": self.active})

    async def say(self, text):
        await self.send(type="response.output_audio_transcript.delta", response_id=self.active, delta=text)
        await self.send(type="response.output_audio.delta", response_id=self.active, delta=PCM)

    async def end(self, status="completed"):
        rid, self.active = self.active, None
        await self.send(type="response.done", response={"id": rid, "status": status})

    async def caller(self, text):
        await self.send(type="input_audio_buffer.speech_started")
        await self.send(type="input_audio_buffer.speech_stopped")
        await self.send(type="conversation.item.input_audio_transcription.completed", transcript=text)

    async def tool(self, name, args="{}"):
        await self.begin()
        await self.send(type="response.function_call_arguments.done", response_id=self.active, call_id=f"c{self.n}",
                        name=name, arguments=args)
        await self.end()

    def items(self, kind):
        return [e["item"] for e in self.got if e["type"] == "conversation.item.create" and e["item"]["type"] == kind]

    def replies(self, out_of_band=False):
        return [e for e in self.got if e["type"] == "response.create"
                and ((e.get("response") or {}).get("conversation") == "none") == out_of_band]


class FakeLine:
    provider = "test"

    def __init__(self):
        self.sent, self.marks, self.stop = [], [], asyncio.Event()

    async def send(self, message):
        self.sent.append(message["event"])
        if message["event"] == "mark":
            self.marks.append(message["mark"]["name"])

    async def media(self, on_mark):
        while not self.stop.is_set():
            await asyncio.sleep(0.02)
            while self.marks:              # played, as the provider reports it
                on_mark(self.marks.pop(0))
            yield b"\xff" * 160


class LocalEngineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        local_engine.CLIPS.clear()
        self.server = FakeServer()
        self.ws_server = await websockets.serve(self.server.handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.ws_server.sockets[0].getsockname()[1]}"
        self.tools_called = []
        self.running = None

    async def asyncTearDown(self):
        if self.running:
            self.line.stop.set()
            await asyncio.wait_for(asyncio.gather(self.running, return_exceptions=True), 8)
        self.ws_server.close()

    async def start(self, greeting=None, tool_result="Started: Jynx is working on it."):
        async def on_tool_call(call_id, name, args):
            self.tools_called.append((name, args))
            return self.call.hang_up() if name == "end_call" else tool_result
        self.line, hooks = FakeLine(), CallHooks(on_tool_call=on_tool_call)
        self.call = LocalVoiceCall("test", self.line, CallSettings(
            api_key="", base_url=self.url, system_prompt="p", greeting=greeting, voice=None, language="en",
            tools=[{"type": "function", "function": {"name": "ask_jynx", "parameters": {}}}],
            silence_nudge_s=60, silence_end_s=60, tool_acks={"ask_jynx": "I've asked Jynx."}), hooks)
        self.running = asyncio.create_task(self.call.run())
        await self.until(lambda: any(e["type"] == "session.update" for e in self.server.got))

    async def until(self, ok, timeout=5):
        async with asyncio.timeout(timeout):
            while not ok():
                await asyncio.sleep(0.01)

    def said(self):
        return [i["content"][0]["text"] for i in self.server.items("message") if i["role"] == "assistant"]

    async def test_greeting_is_read_out_then_replayed_from_memory(self):
        await self.start(greeting="Hi there.")
        await self.until(lambda: self.said() == ["Hi there."] and "media" in self.line.sent)
        self.assertEqual(len(self.server.replies(out_of_band=True)), 1)
        self.line.stop.set()
        await self.running
        self.server.got.clear()
        await self.start(greeting="Hi there.")
        await self.until(lambda: self.said() == ["Hi there."] and "media" in self.line.sent)
        self.assertEqual(self.server.replies(out_of_band=True), [])

    async def test_misread_words_are_not_remembered(self):
        self.server.hold = True
        await self.start(greeting="Hi there.")
        await self.until(lambda: self.server.active)
        await self.server.say("Something else")
        await self.server.end()
        await self.until(self.said)
        self.assertFalse(local_engine.CLIPS)

    async def test_tool_call_is_confirmed_only_when_started(self):
        await self.start()
        await self.server.tool("ask_jynx", '{"request": "x"}')
        await self.until(lambda: self.said() == ["I've asked Jynx."])
        self.assertEqual(self.tools_called, [("ask_jynx", {"request": "x"})])
        self.assertEqual(self.server.replies(), [])

    async def test_failed_tool_is_left_to_the_model(self):
        await self.start(tool_result="That agent is not available.")
        await self.server.tool("ask_jynx")
        await self.until(lambda: len(self.server.replies()) == 1)
        self.assertEqual(self.said(), [])

    async def test_note_waits_for_the_callers_turn_and_reply(self):
        await self.start()
        await self.server.caller("Hello")
        await asyncio.sleep(0.1)
        self.call.say("note")
        await asyncio.sleep(1.5)           # longer than Trelis's caller pause: the model is thinking
        self.assertEqual(self.server.items("message"), [])
        await self.server.begin()
        await self.server.say("Hi.")
        await self.server.end()
        await self.until(lambda: len(self.server.items("message")) == 1 and len(self.server.replies()) == 1)

    async def test_refused_reply_is_asked_for_again(self):
        await self.start()
        self.server.active = "hidden"      # the server is busy and the bridge doesn't know yet
        self.call.say("note")
        await self.until(lambda: len(self.server.replies()) == 1)
        await self.server.end()
        await self.until(lambda: len(self.server.replies()) == 2)
        self.assertEqual(len(self.server.items("message")), 1)

    async def test_barge_in_clears_the_phone_and_drops_late_audio(self):
        self.server.hold = True
        await self.start()
        self.call.say("note")
        await self.until(lambda: self.server.active)
        await self.server.say("A long story")
        await self.until(lambda: "media" in self.line.sent)
        await self.server.send(type="input_audio_buffer.speech_started")
        await self.until(lambda: "clear" in self.line.sent)
        await asyncio.sleep(0.2)
        frames = self.line.sent.count("media")
        await self.server.say("more")
        await self.server.end("cancelled")
        await asyncio.sleep(0.2)
        self.assertEqual(self.line.sent.count("media"), frames)

    async def test_answer_cut_off_by_a_noise_is_spoken_after_all(self):
        self.server.hold = True
        await self.start()
        self.call.say("note")
        await self.until(lambda: self.server.active)
        await self.server.send(type="input_audio_buffer.speech_started")
        await self.server.end("cancelled")
        await self.server.send(type="input_audio_buffer.speech_stopped")
        await self.server.send(type="conversation.item.input_audio_transcription.completed", transcript="")
        await self.until(lambda: len(self.server.replies()) == 2)
        self.assertEqual(len(self.server.items("message")), 1)

    async def test_end_call_says_goodbye_and_hangs_up(self):
        await self.start()
        await self.server.caller("Okay, goodbye.")
        await self.server.tool("end_call")
        await asyncio.wait_for(self.running, 6)
        self.assertEqual(self.said(), ["Goodbye."])
        self.assertIn("media", self.line.sent)

    async def test_end_call_without_a_goodbye_is_doubted_once(self):
        await self.start()
        await self.server.caller("That is enough, thank you.")
        await self.server.tool("end_call")
        await self.until(lambda: len(self.server.replies()) == 1)
        self.assertFalse(self.call.hooks.end_call.is_set())
        await self.server.caller("No, we're finished.")
        await self.server.tool("end_call")
        await asyncio.wait_for(self.running, 6)

    async def test_made_up_request_is_doubted_until_the_caller_speaks(self):
        await self.start()
        ask = lambda request: self.call.doubt_request(request, "Hermes Front")  # noqa: E731
        async def hear(text):
            await self.server.caller(text)
            await self.until(lambda: self.call._last_caller_said == text)
        await hear("Her may's front. Her maze front.")       # the real call of 2026-12-31
        self.assertIn("What should I ask Hermes Front?", ask("Please help me with my task."))
        self.assertIsNotNone(ask("Please help me."))          # the same turn: still not sent
        await hear("Quelle heure est-il ?")                   # sent in other words: only one question
        self.assertIsNone(ask("What time is it?"))
        await hear("Could you ask her move front what version is running?")
        self.assertIsNone(ask("What version is currently running?"))

    async def test_real_requests_are_not_doubted(self):
        for turn, request in (("Ask Hermes what seven times six is please now.", "Calculate 7 x 6"),
                              ("Hermes, restart the staging server.", "Restart staging"),
                              ("Hermes, what can you do?", "What can you do?"),
                              ("Hermes, any news?", "Check the latest news."),
                              ("Is my website up?", "Check whether the website is up.")):
            self.assertFalse(local_engine._invented(request, turn, turn, "Hermes"), (turn, request))
        for turn, request in (("Hermes Front.", "What is your status?"), ("Hermes Front.", "Hermes Front"),
                              ("Can I talk to Open Claw Front?", "Can I talk to Open Claw Front?")):
            agent = "OpenClaw Front" if "Claw" in turn else "Hermes Front"
            self.assertTrue(local_engine._invented(request, turn, turn, agent), (turn, request))

    async def test_farewells(self):
        for text in ("Okay, goodbye.", "Bye!", "Please hang up now.", "That's all, thanks.", "Talk to you later."):
            self.assertRegex(text, local_engine.FAREWELL)
        for text in ("Stop.", "That is enough, thank you.", "Buy milk.", "Remind me later."):
            self.assertNotRegex(text, local_engine.FAREWELL)

    async def test_empty_reply_is_retried_then_admitted(self):
        self.server.hold = True
        await self.start()
        await self.server.caller("Ask Jynx something")
        self.server.active = "unannounced"     # as speech-to-speech ends an empty reply: no response.created
        await self.server.end()
        await self.until(lambda: len(self.server.replies()) == 1 and self.server.active)
        self.server.hold = False
        await self.server.end()
        await self.until(lambda: self.said() == [local_engine.SORRY_TEXT])

    async def test_waits_for_the_last_calls_pipeline(self):
        self.server.busy_connects = 2
        await self.start()
        self.assertEqual(self.call.request_id, "s1")

    async def test_server_going_away_ends_the_call(self):
        await self.start()
        await self.server.ws.close()
        await asyncio.wait_for(self.running, 5)


if __name__ == "__main__":
    unittest.main()
