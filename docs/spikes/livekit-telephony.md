# Spike: LiveKit calls end to end, at zero cost (#5)

**Question:** does LiveKit (server, SIP bridge, Agents) carry real calls for Ringbridge, through our
own routing, on free local models? This confirms or revises
[ADR-0002](../adr/0002-livekit-agents-runtime.md).

**Answer: yes. ADR-0002 is confirmed.** A SIP call came in through our trunk, dispatch rule and
routing endpoint. It held a 6-turn conversation on CPU-only local models and left a timestamped
transcript in the control plane. A web call worked the same way. Rebinding a number switched agent
versions on the next call without restarting anything. Nothing needed an account or a phone number.

Code and raw results: [`spikes/0005-livekit-telephony`](../../spikes/0005-livekit-telephony/).
Run on 2 Dec 2026.

## Setup

| Part | What ran |
|---|---|
| Media | LiveKit server 1.13.11 and LiveKit SIP 1.25.0 from `compose.yaml` |
| Agent | LiveKit Agents 1.9.0 worker (`worker.py`), in a Linux container |
| Models | Silero VAD, `Systran/faster-whisper-base` STT, `qwen2.5:3b` on Ollama, Piper `en_US-amy-low` TTS, all on CPU through the OpenAI API (`poe up-local`) |
| Control plane | `ringbridge-server` from `main`: trunk, number, routing, call events |
| Caller | `caller.py`, a scripted caller that speaks generated lines and measures what it hears |
| Machine | Windows 11 laptop, 8 CPU cores, 8 GB for Docker, other projects' containers running |

**How a SIP call is made with no phone and no softphone app.** The caller creates an outbound
trunk whose "carrier" is the local SIP bridge itself. It then dials `+914842000123` with
`CreateSIPParticipant`. The INVITE comes back into the same bridge and matches our inbound trunk.
The dispatch rule from #12 creates a `call-*` room and dispatches the `ringbridge` agent. The worker
asks `/internal/calls/inbound` which version answers. The caller sits in a second room joined to
the outbound leg, so everything it says and hears crosses real SIP and RTP (G.711, 8 kHz).

This also covers **outbound calls**: the caller's leg is a `CreateSIPParticipant` call.
A softphone app works the same way; see the spike README.

## Results

### It works

| Check | Result |
|---|---|
| SIP call through trunk → dispatch rule → room → `/internal/calls/inbound` | Answered; greeting heard **2.1 s** after dialling |
| Web call (WebRTC, agent dispatched explicitly) | Answered; greeting heard **1.7 s** after joining |
| 6-turn conversation, SIP and web | 6/6 turns answered in both |
| Call events and transcript in the control plane | Every turn stored with speaker and time (`GET /v1/calls/{id}/transcript`) |
| Rebinding | Published v2 → next call greeted with v2's text. Pinned v1 → the call after used v1. No restart |
| SIP media | 1,024 RTP packets each way, **0 lost**, ~1 ms added inside the bridge |
| LiveKit trunks lost on restart | `POST /v1/sip-trunks/{id}/sync` (#12) recreated them, and calls worked again |

Transcript of the SIP call, as stored (speech-to-text errors included):

```
[00:08] Agent: Hi, this is Asha, Smile Dental's AI assistant. This call is recorded so we can serve you better. How can I help?
[00:17] Caller: I, I would like to book a piece cleaning.
[00:25] Agent: Sure thing! When would you like your appointment scheduled?
[00:31] Caller: Tomorrow morning, it's possible.
[00:41] Agent: Great choice! Tomorrow morning works well for you. Confirming the time and date will complete the booking.
...
[01:38] Agent: You're welcome, Priyanea. Have a great day!
```

### Latency (seconds)

Voice-to-voice is measured by the caller from audio it really heard: from the end of its own speech
to the first audio of the reply. The other rows come from the worker's metrics. "Everything else"
is the remainder.

| Stage | SIP p50 | SIP p95 | Web p50 | Web p95 |
|---|---|---|---|---|
| **Voice-to-voice** | **6.77** | **9.02** | **5.76** | **6.10** |
| End of utterance (silence wait + STT) | 2.75 | 4.50 | 2.43 | 2.63 |
| of which the STT request | 2.16 | 3.81 | 1.84 | 2.01 |
| LLM time to first token | 1.39 | 1.63 | 1.22 | 1.37 |
| TTS time to first audio | 0.31 | 0.71 | 0.19 | 0.66 |
| Everything else | 2.27 | 2.91 | 1.67 | 2.27 |

6 turns each, so p95 is close to the maximum. A 20-turn run is not worth it on this hardware: the
numbers are dominated by CPU model time and by other containers competing for the CPU. The
latency harness (#15) does the long runs.

What the numbers say:

- **On a laptop CPU, a turn takes about 6–7 s.** That is enough to build and test flows, tools and
  transcripts, but it is not a natural call. The architecture target (p50 under 800 ms) needs a GPU
  or hosted models, plus streaming STT.
- **Over SIP it is about 1 s slower than over the web.** Most of that is STT on narrowband 8 kHz
  audio (2.16 s against 1.84 s at p50) plus jitter on the phone leg.
- **"Everything else" (1.7–2.3 s) is the next thing to cut once the models are fast.** It includes
  the VAD's end-of-speech silence (0.55 s by default), and waiting for the LLM's first full
  sentence before TTS starts (the table shows only the first token). It also includes audio
  transport both ways. Tuning endpointing and starting TTS earlier are #10 work.
- **The LiveKit layer itself is cheap.** RTP through the SIP bridge adds about 1 ms. Routing
  through the control plane took 0.39 s once per call, before the greeting, not per turn.

## Findings that change the design

1. **A cold local model never answers.** Loading `qwen2.5:3b` on a CPU takes longer than the agent's
   LLM request timeout. The request times out and the client disconnects, so Ollama aborts the
   load, and the retry starts the load again. The agent stays silent forever. Fix, used in the
   spike: warm the model before speaking, give local LLMs a long timeout (90 s), and don't retry.
   → **#10** must warm up providers at worker start and size timeouts per provider.
2. **LiveKit SIP answers only once the agent session starts.** When the worker crashed before
   `session.start`, the caller heard ringing until "no answer" (SIP 408). → **#10**: answer or reject
   fast. On any setup error, hang up with a reason instead of leaving the call ringing.
3. **The worker can't be the only one to close a call.** When the room was torn down, the worker's
   shutdown hook did not run to completion, so `call.ended` never arrived. The call stayed
   `in_progress`. → The control plane should also take LiveKit's `room_finished` and
   `participant_left` webhooks and close calls itself (**#76**).
4. **LiveKit forgets SIP trunks when its Redis restarts** (the dev stack's Redis does not persist).
   The #12 `/sync` endpoint recreated them, but only when asked. → Reconcile all trunks at server
   start and periodically, not only on API changes (**#77**).
5. **The caller's number appears in room names** (`call-_+15550100_…`), so it lands in LiveKit logs.
   The dispatch rule's `hide_phone_number` hides it everywhere, including the participant
   attribute the worker uses as caller ID. → Decide in #10 how to keep caller ID without putting
   it in room names.
6. **Whisper base mishears phone audio** ("piece cleaning", "Priyanea"). For phone calls, use
   `faster-whisper-small` or a hosted STT, and add the business's own words as STT hints.
   Measure it in the eval suite (#28).
7. **Without tools, the LLM pretends.** The agent said it had booked the appointment. This is
   the case for confirm-before guardrails and real tools (#11, #17), and for evals that catch
   claimed actions with no matching tool call.
8. **On Windows the worker must run in a container.** Smart App Control blocks the PyAV DLLs that
   LiveKit Agents needs. Production runs workers in Linux containers anyway. For development, the
   worker joins LiveKit's network namespace (`--network container:ringbridge-livekit-1`). That way
   the dev LiveKit's media address (`127.0.0.1`) works. Production needs a real `node_ip`.

## Not covered

- **Transfers (SIP REFER, warm transfer).** In the loopback setup, the far end of the call is
  LiveKit's own outbound leg, not a carrier or PBX that follows a REFER, so a test here would
  prove little. It moves to **#26** (human handoff), tested against a second softphone account.
- **Real phone numbers.** They need your own SIP trunk, and the provider must reach SIP 5060 and RTP
  10000–10100/udp. A laptop behind home NAT can't be reached, so production needs a host with a
  public IP, or LiveKit Cloud's SIP endpoint. The setup guide is #33. Nothing in Ringbridge
  changes: the trunk, number and routing APIs are the same.
- **A browser on this machine.** The scripted web caller uses the same WebRTC path as a browser.
  A real browser page comes with the quickstart (#33).

## Decision

ADR-0002 is **confirmed**: LiveKit server + LiveKit SIP + LiveKit Agents, with Ringbridge's
control plane deciding routing. Pipecat stays the documented fallback, with no reason found to use
it. The findings above become work in #10, #76 and #77, and the transfer test moves to #26.
