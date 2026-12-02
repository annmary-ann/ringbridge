# Spike #5: LiveKit calls end to end, at zero cost

Answers: does LiveKit (server, SIP, Agents) carry real calls for Ringbridge, through our own
routing, on free local models? Write-up: [docs/spikes/livekit-telephony.md](../../docs/spikes/livekit-telephony.md).

- `worker.py`: a minimal agent worker. It asks the control plane which agent version answers,
  runs Silero VAD + faster-whisper + Ollama + Piper (all through the OpenAI API), reports call
  events, and writes per-stage metrics to `out/`.
- `caller.py`: a scripted caller, so no person or softphone app is needed. `--mode sip` dials
  through an outbound trunk that points back at the local SIP bridge, so the call comes in
  through the real inbound path (trunk, dispatch rule, room, routing). `--mode web` joins over
  WebRTC like a browser. It speaks scripted lines and measures voice-to-voice latency from the
  audio it hears.
- `analyze.py`: per-stage latency table for one run.

## Run it

Both scripts run in Linux containers. On Windows, Smart App Control blocks the PyAV DLLs that
LiveKit Agents needs, and in production the worker runs in a container anyway. They share the
LiveKit container's network, so LiveKit's media address (127.0.0.1) works for them.

```sh
uv run poe up-sip && docker compose up -d --wait speech ollama     # stack + local models
uv run poe models                                                  # once
RINGBRIDGE_WORKER_TOKEN=dev-worker-token-change-me \
  uv run python -m ringbridge_server serve --host 0.0.0.0          # control plane

# register: agent + published example, an inbound trunk, number +914842000123 bound to the agent
# (see docs/control-plane.md for the curl calls)

RUN="docker run --rm --network container:ringbridge-livekit-1 -v $PWD:/w -v $PWD/out:/out \
  -v rb-spike-uv-cache:/root/.cache/uv -w /w ghcr.io/astral-sh/uv:0.10.12-python3.12-trixie-slim"
$RUN -e RINGBRIDGE_OLLAMA_URL=http://ollama:11434 uv run --script worker.py start   # leave running
$RUN uv run --script caller.py --mode sip --turns 6
$RUN uv run --script caller.py --mode web --turns 6
uv run --script analyze.py out/result-<caller room>.json out/metrics-<agent room>.jsonl
```

A softphone app (Linphone, MicroSIP) works the same way: register nothing, just call
`sip:+914842000123@<this machine's IP>:5060` from an address the trunk allows.
