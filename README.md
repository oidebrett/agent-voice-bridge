# agent-voice-bridge — phone calls to OpenClaw / Hermes agents

Moved out of `ivobrett/openshell_controller` (`voice-bridge/`, history kept) so AgentGateway,
standalone OpenClaw / Hermes and OpenClaw Enterprise boxes all install the same pinned bridge.

User guide: [SETUP-GUIDE.md](SETUP-GUIDE.md). Plan and decisions:
`manidae-cloud/docs/voice-calling-plan.md`.

```
Phone ⇄ Telnyx | Twilio ──webhook + media stream──▶ bridge.py (host, /opt/agent-voice)
                                                       ├─ outbound wss ─▶ Trelis voice agent (api.trelis.com),
                                                       │                  or your own voice server
                                                       └─ CLI ─▶ OpenClaw / Hermes (sandboxed or standalone)
```

- **Only the bridge is public**, and only `/telnyx/*` + `/twilio/*` on the box's existing host
  (`ensure-route.sh` writes the Traefik rule). Every request must carry a valid provider signature.
- **Agents are never exposed.** `agents.py` runs `openclaw agent` / `hermes chat -q` — inside the
  sandbox via `openshell sandbox exec` on an AgentGateway, on the host for standalone boxes. No
  agent API, port, key or config change is needed (NemoClaw disables OpenClaw config hot-reload, so
  enabling `/v1/responses` would need a gateway restart — avoided).
- **Voice engine: the Trelis cascaded voice agent** (`wss://api.trelis.com/v1/duplex/speech`,
  `voice_engine.py`). Trelis does speech, the language model, the voice, turn-taking, barge-in detection and the greeting; the
  bridge converts the audio (caller μ-law 8 kHz → PCM16 8 kHz; voice 24 kHz → μ-law 8 kHz, paced),
  clears the phone's buffer on barge-in, and does silence check-ins and hang-up itself.
- **AgentGateway:** one shared number; agents are discovered per call from the NemoClaw registry
  ∩ Ready sandboxes, one tool per sandbox; the caller picks by name.
- **Agents run in the background.** Trelis gives a tool 30 s and agents take minutes, so an agent
  tool returns "started" at once; the voice says it has asked and keeps talking. When the agent
  answers, the bridge sends the answer as a `[System note, not the caller: …]` text turn, only
  when nobody is speaking (text sent mid-reply would cut the reply off), and the voice speaks it.
  While an agent works the caller hears a short update every `VOICE_PROGRESS_SECONDS` (20).
- **Providers** are enabled by credentials; both share the same engine (`telephony.PhoneLine`).
  `telephony.py` holds the provider plumbing, adapted from Trelis Research's open-source telephony
  recipes (Apache-2.0; licence and notice in `third_party/`).
- **Ending a call:** the voice has an `end_call` tool; if it says goodbye without using it, a
  short goodbye from the caller answered by one from the voice ends the call.
- **Access defaults to open** (user decision 2026-10-22). Lockdown switches exist:
  `VOICE_ALLOWED_CALLERS`, `VOICE_MAX_CALLS` (3), `VOICE_MAX_CALL_SECONDS` (1200).
- **Silence:** after `VOICE_SILENCE_NUDGE_SECONDS` (8) of caller silence the voice checks in; after
  `VOICE_SILENCE_END_SECONDS` (30) more it signs off and hangs up. Every Trelis event is logged
  (`journalctl -u agent-voice`), with the call's Trelis `request_id` and cost.
- **Greeting:** read per call from `/opt/agent-voice/greeting.txt` (written by the manidae
  dashboard over SSH; no restart), then `VOICE_GREETING`, then a generated one naming the agents.
  Max 300 characters. By default it names the agents, or asks which one if there are more than four.
  Names are split into words (`CodexFront2` -> "Codex Front 2"); set others with
  `VOICE_AGENT_NAMES=HermesFront=Hermes,CodexFront2=Codex`. Caller audio is held back until the
  greeting starts (at most 6 s), so the caller's "Hello?" doesn't interrupt it.
- **Voice:** `TRELIS_VOICE` = aoife (default), conor, claire, hannah, oliver, maya, ethan or arjun.
- **Limits of the Trelis preview** (2026-12-22): English only; limited capacity (a full service
  fails the call at start, `backend_unavailable`); a dropped Trelis connection ends the call.
- **Known problem on Trelis** (2026-12-31, open): now and then the voice says "I've asked <agent>"
  without calling the tool, so no answer comes (2 of 13 short simulated calls, on old and new code
  alike). Asking again works. The local engine can't do this: the bridge says those words itself.
- **One number, one box:** the installer points the number at the box it runs on, so the last install
  wins. If calls just ring, check the webhook URL on the Telnyx app (or the Twilio number) first.

## Local voice engine (experimental)

`VOICE_ENGINE=local` swaps Trelis for your own voice server: any that speaks the OpenAI Realtime
protocol the way [speech-to-speech](https://github.com/huggingface/speech-to-speech) does
(`local_engine.py`). Telnyx / Twilio, agents, caps and greeting work as before. Trelis stays the default.

On an Apple Silicon Mac, from a speech-to-speech checkout with its `.venv` installed:

```bash
.venv/bin/mlx_lm.server --model mlx-community/Qwen3.5-4B-4bit --port 8081 \
  --chat-template-args '{"enable_thinking":false}'
.venv/bin/speech-to-speech serve -f <this repo>/local-voice-mac.yaml
```

Then set `VOICE_ENGINE=local` and, if the server is elsewhere, `VOICE_LOCAL_URL`
(default `ws://127.0.0.1:8765/v1/realtime`). `TRELIS_API_KEY` is not needed.

- **Keep it private.** The voice server has no login: loopback, private network or tunnel only. From a
  Mac to a remote bridge, `ssh -N -R 127.0.0.1:8765:127.0.0.1:8765 <user>@<bridge host>` makes the
  default `VOICE_LOCAL_URL` work there. Calls fail while the Mac sleeps (`caffeinate -i`).
- **Tried on** (2026-12-31): an M4 Mac with 24 GB behind such a tunnel, one real Telnyx call to an Open
  Agents Enterprise Hermes agent. Greeting after about 3 s, "I've asked" after about 4 s (8-9 s for
  the first request). It mishears agent names on a phone line, though it still picked the right one.
- **One call at a time** per server pipeline (`num_pipelines`); `VOICE_MAX_CALLS` defaults to 1 here.
- **Don't use speech-to-speech's built-in `mlx-lm` runner.** It re-reads the whole prompt for every
  reply, and with Qwen3.5-4B its text-based tool calls are unreliable (2026-12-31: it called the
  prompt's example `function_name`, and promised to ask an agent without calling it).
- **Not left to the model:** the greeting, "I've asked <agent>." (only once the agent has started) and
  "Goodbye." are fixed words; `end_call` is doubted once unless the caller said something like goodbye;
  an empty reply is retried, then apologised for.
- **Made-up requests are held back:** when the caller has only named an agent, a request with none of
  their words in it isn't sent; the voice asks what they want. A check on words, not on meaning.
- `instructions.local.md` is its prompt; `TRELIS_VOICE` and `VOICE_LANGUAGE` don't apply (set the voice on the server).

`python tests/simulate_call.py` holds a whole call with the running server: real bridge, signed Twilio
stream, macOS `say` as the caller, shell scripts as agents.

## Install / reconfigure

manidae-cloud runs this automatically when the Phone calls (voice) card is filled in. By hand:

```bash
VOICE_MODE=agentgateway VOICE_PROVIDER=telnyx VOICE_PUBLIC_HOST=openshell-controller.example.com \
VOICE_PHONE_NUMBER=+35319646444 TRELIS_API_KEY=tk_live_... TELNYX_API_KEY=KEY... \
VOICE_REF=<tag or commit> bash -c "$(curl -fsSL https://raw.githubusercontent.com/oidebrett/agent-voice-bridge/<tag or commit>/install.sh)"
```

Or from a checkout of this repo: `VOICE_SRC=$PWD bash install.sh` (same variables).

No systemd or root (an Upstash Box container): run as the agent's user with
`VOICE_SERVICE=none VOICE_DIR=$HOME/agent-voice VOICE_AGENT_HOME=$HOME` plus the variables above,
and `VOICE_PUBLIC_HOST` set to the host's own public URL for the bridge port (8095). The bridge then
listens on `0.0.0.0` (every request still needs a valid Telnyx/Twilio signature) and
`$VOICE_DIR/start.sh` restarts it — run that on every container start. Logs: `$VOICE_DIR/bridge.log`.

Tests: `node tests/voice-bridge-check.mjs` and `python tests/local_engine_test.py` (needs `requirements.txt`)

Then `agent-voice-ring +353...` to test; logs: `journalctl -u agent-voice -f`.
Turn off: `systemctl disable --now agent-voice agent-voice-route.timer && rm /etc/komodo/stacks/*/config/traefik/rules/agent-voice.yml`.

## Files

| File | Role |
|---|---|
| `bridge.py` | FastAPI app: Telnyx + Twilio webhooks/media, agent tools, prompt + greeting, caps |
| `voice_engine.py` | One call through the Trelis voice agent: audio, barge-in, tool calls, notes, silence, hang-up |
| `local_engine.py` | The same call on a self-hosted Realtime voice server (`VOICE_ENGINE=local`) |
| `telephony.py` | Provider plumbing: signatures, stream handshakes, G.711 μ-law, paced playback |
| `agents.py` | Agent discovery + CLI adapters |
| `provision.py` | Points the number at this box via the provider API (Telnyx app/webhook/public key; Twilio VoiceUrl) |
| `ring.py` | Outbound test call (`agent-voice-ring`) |
| `ensure-route.sh` | Traefik rule + listen address, re-checked by `agent-voice-route.timer` |
| `install.sh` | Idempotent installer used by manidae cloud + BYOVPS scripts |

## Debugging caller audio

`VOICE_DEBUG_AUDIO=1` in `/opt/agent-voice/.env` (then `systemctl restart agent-voice`) keeps, per call,
the raw caller payload exactly as the provider streamed it (`/var/lib/agent-voice/debug/*.ulaw`, 8 kHz
mu-law) and, on Telnyx, Telnyx's own dual-channel recording of the call (`telnyx-recording-*.wav`).
Convert the dump with `ffmpeg -f mulaw -ar 8000 -ac 1 -i x.ulaw x.wav`. These files hold callers'
voices: turn the flag off and delete them after the test.
