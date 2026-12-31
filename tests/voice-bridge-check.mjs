// Invariants for agent-voice-bridge (phone calls -> Trelis voice agent -> OpenClaw/Hermes). See README.md.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { spawnSync } from 'node:child_process'

const read = (f) => readFileSync(new URL(`../${f}`, import.meta.url), 'utf8')
const bridge = read('bridge.py')
const engine = read('voice_engine.py')
const telephony = read('telephony.py')
const agents = read('agents.py')
const route = read('ensure-route.sh')
const install = read('install.sh')
const reqs = read('requirements.txt')
const instructions = read('instructions.md')

// Only the provider paths are public, on the box's existing host.
assert.match(route, /PathPrefix\(\\`\/telnyx\/\\`\) \|\| PathPrefix\(\\`\/twilio\/\\`\)/, 'route must expose only /telnyx/* and /twilio/*')
assert.doesNotMatch(route, /PathPrefix\(\\`\/\\`\)/, 'route must never take the whole host')
// ufw (INPUT DROP on AgentGateway boxes) must let Traefik's Docker networks — and only them — reach the bridge.
assert.match(route, /ufw allow proto tcp from 172\.16\.0\.0\/12 to any port "\$PORT"/, 'route keeper must open the bridge port to Docker networks when ufw is active')

// Every provider entry point verifies its signature before doing anything.
for (const [path, check] of [
  ['/telnyx/voice', 'telnyx_signature_is_valid'], ['/telnyx/media', 'telnyx_signature_is_valid'],
  ['/twilio/voice', '_twilio_form'], ['/twilio/stream-status', '_twilio_form'], ['/twilio/media', 'twilio_signature_is_valid'],
]) {
  const decorator = bridge.match(new RegExp(`@app\\.(?:post|websocket)\\("${path.replace(/\//g, '\\/')}"`))
  assert.ok(decorator, `bridge must serve ${path}`)
  const body = bridge.slice(decorator.index, decorator.index + 700)
  assert.ok(body.includes(check), `${path} must verify the provider signature (${check})`)
}
assert.match(bridge, /HTTPException\(403, "invalid Telnyx signature"\)/)
assert.match(bridge, /HTTPException\(403, "invalid Twilio signature"\)/)

// Agents are reached through their CLI (sandbox exec / host), never an exposed API or port.
assert.match(agents, /"sandbox", "exec", "-n", agent\.sandbox/, 'sandboxed agents must be reached via openshell sandbox exec')
assert.doesNotMatch(agents, /127\.0\.0\.1:\d+|\/v1\/responses|API_SERVER_KEY/, 'agents.py must not use agent network APIs or keys')
assert.match(agents, /stdin=asyncio\.subprocess\.DEVNULL/, 'agent subprocesses must not inherit stdin')
assert.match(agents, /_ready_sandboxes/, 'discovery must skip registry entries whose sandbox is gone')
// OAE Agents: the gateway pod's oae.dev/runtime label picks the CLI and container (2026-12-22):
// Hermes runs `hermes` in its `hermes` container; Claude Gateway (no shell) is never offered;
// Dedicated (Codex) Agents answer through their gateway like Embedded ones.
assert.match(agents, /OAE_RUNTIMES = \{"hermes": \("hermes", "hermes"\)\}/)
assert.match(agents, /OAE_NOT_CALLABLE = frozenset\(\{"claude-gateway"\}\)/)
assert.match(agents, /OCE_EXECUTION_MODES = frozenset\(\{"embedded", "dedicated"\}\)/)
assert.match(agents, /"-c", target\[2\], "--", "sh", "-c", inner/, 'OCE requests must run in the container the pod calls for')

// Voice engine: Trelis, and nothing left of the retired engine. Caller audio goes as PCM16 8 kHz: the documented
// `mulaw` input value is refused with HTTP 403 (2026-12-22).
assert.doesNotMatch(read('requirements.txt') + bridge + engine, /dialt_recipes|from dialt |dialt-sdk|DIALT_API_KEY/, 'no Dialt code or settings left')
assert.match(engine, /voice_agent\([\s\S]{0,200}input_encoding="pcm_s16le",\s+input_sample_rate=LINE_SR/)
assert.match(bridge, /TRELIS_API_KEY is required/)
// Agent jobs run in the background: Trelis gives a tool 30 s, an agent takes minutes. The tool
// answers at once; the answer comes back later as a note the voice speaks.
assert.match(engine, /asyncio\.wait_for\(self\.hooks\.on_tool_call\(call_id, name, args\), 25\)/, 'tool results must beat Trelis\'s 30 s window')
assert.match(bridge, /job = asyncio\.create_task\(run_agent\(agent, request\)\)[\s\S]{0,200}return \(f"Started: /, 'agent tools must return at once and run the agent in the background')
assert.match(bridge, /call\.say\(note\(f"\{agent\.spoken\} has answered/, 'an agent\'s answer must be handed to the voice')
assert.match(bridge, /call\.say\(note\(f"\{agent\.spoken\} could not finish/, 'a failed agent must be reported to the caller')
// Notes never interrupt: text sent during a reply cuts it off (a barge-in).
assert.match(engine, /while self\._responding or self\._caller_talking\(\) or self\.player\.buffered_ms\(\) >= 200:/)
assert.match(read('instructions.md'), /\[System note, not the caller:/, 'the prompt must explain the bridge\'s notes')
// Barge-in: Trelis stops talking; the phone's queued audio must be cleared too.
assert.match(engine, /interrupted = event\.get\("reason"\) == "barge_in"\s+if interrupted:\s+await self\.player\.clear\(\)/)
assert.match(telephony, /await self\.line\.send\(\{"event": "clear"\}\)/)
// Outbound audio is paced at the line's rate (bursts lost a fifth of the frames).
assert.match(telephony, /OUTBOUND_LEAD_MS = 200/)
// Caps + allowlist switch exist.
assert.match(bridge, /VOICE_ALLOWED_CALLERS/)
assert.match(bridge, /VOICE_MAX_CALLS/)
assert.match(bridge, /VOICE_MAX_CALL_SECONDS/)
// A call never just goes dead: check-in after silence, then sign off; every event is logged.
assert.match(bridge, /silence_nudge_s=CONFIG\.silence_nudge_s, silence_end_s=CONFIG\.silence_end_s/)
assert.match(engine, /def _watch_silence/)
assert.match(engine, /if kind not in QUIET_EVENTS:/)
// The call ends: an end_call tool, and a goodbye safety net when the voice forgets it.
assert.match(bridge, /END_CALL_TOOL = "end_call"/)
assert.match(engine, /caller and voice said goodbye: ending the call/)
// end_call after a goodbye sends NO tool result: any result set off "Call ended." (2026-12-22).
// Without a goodbye it asks for one, or Trelis holds the reply open in silence.
assert.match(bridge, /return call\.hang_up\(\) if call is not None else None/)
assert.match(engine, /if content is not None:/, 'a None tool result must not be sent')
assert.match(engine, /return "Say a short goodbye now and nothing else\."/)
assert.match(engine, /if self\._goodbye_said:/, 'after a goodbye, hang up on its audio, not on a reply end')
// Spoken style: no codes read out, short waits (2026-12-22 calls spelled build hashes).
assert.match(instructions, /Never spell out codes, hashes, IDs/)
assert.match(instructions, /never announce that the call has ended/)
// Long agent jobs: the caller hears periodic updates, and the log says how long the agent took.
assert.match(bridge, /async def keep_caller_posted\(\)[\s\S]{0,600}call\.line_free\(\)/, 'agent jobs must post spoken progress, only when the line is free')
assert.match(bridge, /call ended while %s was still working/)
// Each call's engine and request id and cost are logged (the way to ask Trelis about a call).
assert.match(engine, /%s session request_id=%s/)
// VOICE_ENGINE=local: a self-hosted voice server; Trelis stays the default and keeps its own prompt.
const local = read('local_engine.py')
assert.match(bridge, /os\.environ\.get\("VOICE_ENGINE", ""\)\.strip\(\)\.lower\(\) or "trelis"/)
assert.match(bridge, /"instructions\.local\.md" if ENGINE == "local" else "instructions\.md"/)
assert.doesNotMatch(read('instructions.local.md'), /I've asked/, 'small local models copy that phrase instead of calling the tool')
assert.match(local, /if ack and content\.startswith\("Started:"\):/, 'the caller hears "I\'ve asked X" only once the agent was started')
// Audio diagnostics are opt-in, root-only, and never on by default.
assert.match(bridge, /DEBUG_AUDIO = os\.environ\.get\("VOICE_DEBUG_AUDIO", ""\)/)
assert.match(bridge, /os\.O_CREAT \| os\.O_TRUNC, 0o600/)
// Outbound Telnyx calls stream only once answered, else the greeting plays into the ringing.
assert.match(bridge, /"call\.answered" and _client_state\(payload\) == RING_CLIENT_STATE:[\s\S]{0,600}"streaming_start", \*\*telnyx_stream_params\(\)/, 'only our own outbound Telnyx calls start streaming on call.answered')
assert.match(read('ring.py'), /"client_state": base64\.b64encode\(b"agent-voice-ring"\)/, 'ring.py must tag its calls')
assert.doesNotMatch(read('ring.py'), /"stream_url"/, 'ring.py must not stream from the dial (greeting lost while ringing)')
// Caller audio is held until the greeting starts, else an early "Hello?" barges in on it.
assert.match(engine, /if not self\._greeting_started\.is_set\(\):\s+if self\._loop\.time\(\) < hold_until:\s+continue/, 'calls must hold caller audio until the greeting starts')
assert.match(engine, /hold_caller_s: float = /, 'the hold must have a cut-off')
assert.match(bridge, /hooks\.caller_filter = caller_filter/, 'caller audio must pass through the A-law fix')
assert.match(bridge, /data\.translate\(ALAW_TO_MULAW\)/, 'A-law caller audio (Telnyx labels it PCMU) must be converted to mu-law')
// The dashboard sets/resets the greeting by writing this file; it must be read per call (no restart).
assert.match(bridge, /os\.environ\.get\("VOICE_DIR", "\/opt\/agent-voice"\), "greeting\.txt"/, 'bridge must read the dashboard greeting file (in VOICE_DIR)')
assert.match(bridge, /def greeting\(found[^)]*\)[^\n]*\n(?:\s*#.*\n)*\s*if custom := custom_greeting\(\)/, 'greeting must be read on every call')

// The installer ships every module the bridge imports.
for (const f of ['bridge.py', 'voice_engine.py', 'local_engine.py', 'instructions.local.md', 'telephony.py', 'agents.py']) assert.ok(install.includes(f), `install.sh must install ${f}`)
// A reinstall must restart the bridge, or the old code keeps answering calls.
assert.match(install, /systemctl restart agent-voice\n/, 'install.sh must restart agent-voice so a reinstall takes effect')

// No-systemd hosts (Upstash Box: a container, no root): VOICE_SERVICE=none writes a start
// script instead of units, binds for the host's own public URL, and stops before any systemd step.
assert.match(install, /SERVICE=\$\{VOICE_SERVICE:-systemd\}/)
assert.match(install, /DIR=\$\{VOICE_DIR:-\/opt\/agent-voice\}/)
const noSystemd = install.slice(install.indexOf('if [ "$SERVICE" = none ]; then'), install.indexOf('\nfi\n', install.indexOf('if [ "$SERVICE" = none ]; then')))
assert.ok(noSystemd.includes('cat > "$DIR/start.sh"') && noSystemd.includes('exit 0'), 'VOICE_SERVICE=none must write start.sh and stop')
assert.doesNotMatch(noSystemd, /systemctl|\/etc\/systemd/, 'VOICE_SERVICE=none must not touch systemd')
assert.match(noSystemd, /grep -q uvicorn "\/proc\/\\\$PID\/cmdline"/, 'start.sh must only kill a pid that is really the bridge')
assert.match(install, /\[ "\$SERVICE" = systemd \] \|\| echo "VOICE_BIND=/, 'VOICE_BIND goes in .env only without systemd (the unit binds loopback)')
assert.match(install, /Environment=VOICE_BIND=127\.0\.0\.1/, 'the systemd bridge stays on loopback behind Traefik')
// Standalone agents run as root on VMs but as boxuser on Upstash: no hard-coded /root.
assert.match(agents, /AGENT_HOME = os\.environ\.get\("VOICE_AGENT_HOME", "\/root"\)/)
assert.doesNotMatch(agents, /"cd \/root && "|"HOME": "\/root"/, 'agents.py must use AGENT_HOME, not /root')

// Secrets: root-only env file on the host.
assert.match(install, /umask 077/)
assert.match(install, /chmod 600 "\$DIR\/\.env"/)

// Dependencies pinned exactly.
for (const line of reqs.split('\n').filter((l) => l && !l.startsWith('#'))) {
  assert.ok(/==|@[0-9a-f]{40}$/.test(line), `unpinned requirement: ${line}`)
}
assert.match(reqs, /python-multipart==/, 'Twilio form webhooks need python-multipart')

// Python sources at least compile (skipped where python3 is missing).
const py = spawnSync('python3', ['-c', 'import ast,sys\nfor f in sys.argv[1:]: ast.parse(open(f).read(), f)',
  ...['bridge.py', 'voice_engine.py', 'local_engine.py', 'telephony.py', 'agents.py', 'provision.py', 'ring.py', 'envfile.py'].map((f) => new URL(`../${f}`, import.meta.url).pathname)])
if (!py.error) assert.equal(py.status, 0, `python syntax: ${py.stderr}`)
const sh = spawnSync('bash', ['-n', new URL('../install.sh', import.meta.url).pathname])
if (!sh.error) assert.equal(sh.status, 0, `install.sh syntax: ${sh.stderr}`)

console.log('voice-bridge-check: ok')
