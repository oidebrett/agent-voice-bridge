"""A phone call to the real bridge without a phone: macOS only (`say` is the caller).

Starts bridge.py with VOICE_ENGINE=local and two stand-in agent CLIs, connects as Twilio does (signed
media stream, mu-law 8 kHz, playback marks) and holds a short conversation: asks each agent
something, interrupts a reply, says goodbye. Needs a running voice server (VOICE_LOCAL_URL).
Nothing leaves the machine: no provider API is called and the agents are shell scripts.

Run: python tests/simulate_call.py [--log bridge.log]
"""

import argparse
import asyncio
import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import websockets
from twilio.request_validator import RequestValidator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from telephony import decode_mulaw, encode_mulaw  # noqa: E402

TOKEN, HOST = "simulated-token", "voice.example.com"
OPENCLAW = """#!/bin/sh
echo "openclaw $*" >> "$SIM_CALLS"; sleep 2
echo '{"result": {"payloads": [{"text": "Two meetings tomorrow: 10:00 design review with Sam, 14:30 dentist. Event id 8f3ac91."}]}}'
"""
HERMES = """#!/bin/sh
echo "hermes $*" >> "$SIM_CALLS"; sleep 2
echo "The web server is up (HTTP 200), but its disk is 91 percent full."
"""


def speech(text: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        subprocess.run(["say", "-o", f.name, "--data-format=LEI16@8000", text], check=True)
        with wave.open(f.name) as w:
            return encode_mulaw(np.frombuffer(w.readframes(w.getnframes()), dtype="<i2"))


class Caller:
    def __init__(self, ws):
        self.ws, self.queue, self.t0 = ws, bytearray(), time.monotonic()
        self.spoke_at = self.t0          # when the caller last stopped talking
        self.heard = []                  # times of audible frames from the bridge
        self.cleared, self.ended = [], asyncio.Event()
        self.delays = {}

    async def microphone(self):
        next_at = time.monotonic()
        while True:
            talking = bool(self.queue)
            frame = bytes(self.queue[:160]).ljust(160, b"\xff")
            del self.queue[:160]
            if talking:
                self.spoke_at = time.monotonic()
            await self.ws.send(json.dumps({"event": "media", "media": {"payload": base64.b64encode(frame).decode()}}))
            next_at += 0.02
            await asyncio.sleep(max(0, next_at - time.monotonic()))

    async def earpiece(self):
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                if message["event"] == "media":
                    pcm = decode_mulaw(base64.b64decode(message["media"]["payload"])).astype(float)
                    if np.sqrt((pcm ** 2).mean()) > 150:
                        self.heard.append(time.monotonic())
                elif message["event"] == "mark":
                    await self.ws.send(json.dumps(message))
                elif message["event"] == "clear":
                    self.cleared.append(time.monotonic())
        except websockets.ConnectionClosed:
            pass
        self.ended.set()

    async def say(self, text):
        self.queue.extend(speech(text))
        while self.queue:
            await asyncio.sleep(0.02)

    async def hear(self, what, since=None, timeout=25):
        """Wait for the voice to start speaking; note how long the caller waited."""
        since = since or time.monotonic()
        async with asyncio.timeout(timeout):
            while not (self.heard and self.heard[-1] > since):
                await asyncio.sleep(0.02)
        self.delays[what] = next(t for t in self.heard if t > since) - since

    async def quiet(self, gap=1.2):
        while time.monotonic() - self.heard[-1] < gap:
            await asyncio.sleep(0.05)


async def call(port: int, log: Path) -> Caller:
    signature = RequestValidator(TOKEN).compute_signature(f"wss://{HOST}/twilio/media", {})
    async with websockets.connect(f"ws://127.0.0.1:{port}/twilio/media",
                                  additional_headers={"X-Twilio-Signature": signature}) as ws:
        await ws.send(json.dumps({"event": "start", "start": {"streamSid": "MZsim", "callSid": f"CA{time.time_ns()}"}}))
        c = Caller(ws)
        tasks = [asyncio.create_task(c.microphone()), asyncio.create_task(c.earpiece())]
        try:
            await c.hear("greeting")
            await c.quiet()
            for agent, request in (("OpenClaw", "Ask Open Claw what meetings I have tomorrow."),
                                   ("Hermes", "Can you get Hermes to check whether my web server is up?")):
                await c.say(request)
                await c.hear(f"'I've asked {agent}'")
                await c.quiet()
                async with asyncio.timeout(20):
                    while f"<- {agent}" not in log.read_text():
                        await asyncio.sleep(0.05)
                await c.hear(f"{agent}'s answer")
                await c.quiet(2)
            await c.say("Tell me a long story about a dragon.")
            await c.hear("the story")
            await asyncio.sleep(1)
            started = time.monotonic()
            await c.say("Stop. That is enough, thank you.")
            c.delays["(silence after interrupting)"] = next(
                (t for t in c.cleared if t > started), float("inf")) - started
            await c.hear("reply to the interruption")
            await c.quiet(2)
            await c.say("Okay, goodbye.")
            stopped = time.monotonic()
            await asyncio.wait_for(c.ended.wait(), 25)
            c.delays["hang-up"] = time.monotonic() - stopped
        finally:
            for t in tasks:
                t.cancel()
    return c


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", help="keep the bridge's log here")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        home, log = Path(tmp), Path(args.log or f"{tmp}/bridge.log")
        clis = home / ".local/bin"               # first in agents.CLI_PATH
        clis.mkdir(parents=True)
        for name, script in (("openclaw", OPENCLAW), ("hermes", HERMES)):
            (clis / name).write_text(script)
            (clis / name).chmod(0o755)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        calls = home / "calls"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TRELIS_", "TELNYX_", "TWILIO_"))}
        env.update(VOICE_ENGINE="local", VOICE_MODE="openclaw,hermes", TWILIO_AUTH_TOKEN=TOKEN,
                   PUBLIC_BASE_URL=f"https://{HOST}", VOICE_AGENT_HOME=tmp, VOICE_DIR=tmp, SIM_CALLS=str(calls))
        with open(log, "wb") as out:
            bridge = subprocess.Popen([sys.executable, "-m", "uvicorn", "bridge:app", "--port", str(port)],
                                      cwd=ROOT, env=env, stdout=out, stderr=out)
        try:
            for _ in range(100):
                with socket.socket() as s:
                    if s.connect_ex(("127.0.0.1", port)) == 0:
                        break
                await asyncio.sleep(0.1)
            failure = None
            try:
                async with asyncio.timeout(150):
                    c = await call(port, log)
            except Exception as e:  # noqa: BLE001 - show the transcript, then fail
                failure, c = e, None
        finally:
            bridge.terminate()
            bridge.wait(10)
        text = log.read_text()
        for line in re.findall(r"\[twilio\] ((?:CALLER|VOICE|->|<-|the voice|caller |local error|no reply).*)", text):
            print("  ", line[:220])
        asked = calls.read_text().splitlines() if calls.exists() else []
        print("agents really run:", *(f"\n   {a[:200]}" for a in asked))
        if c:
            print("seconds the caller waited:", *(f"\n   {v:5.1f}  {k}" for k, v in c.delays.items()))
        errors = re.findall(r"^(?:ERROR|Traceback|\w+Error).*", text, re.M)
        assert failure is None, repr(failure)
        assert not errors, errors
        assert [a.split()[0] for a in asked] == ["openclaw", "hermes"], "each agent should run exactly once"
        assert c.delays["(silence after interrupting)"] < 3, "interrupting did not stop the voice"
        print("simulated call: ok")


asyncio.run(main())
