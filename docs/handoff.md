# Human handoff

A caller can always reach a person, and the person knows why before they say hello. When the
conversation reaches a node with `action: transfer`, the agent hands the call to someone on the
team. If nobody takes it, the agent takes a message and the control plane opens a **callback**:
a task for someone to ring the caller back.

```yaml
nodes:
  handoff:
    action: transfer
    transfer:
      mode: warm            # warm: brief the person first. cold: SIP REFER, no brief
      to: "+15555550100"    # who to ring, in E.164
      brief: true           # warm only: say who is calling and why
      fallback: take_message  # or end_call: promise a call back and hang up
      ring_timeout_s: 25    # how long to ring before giving up (5-120)
      hours: business       # business: only dial while spec.business.hours are open. always: any time
```

The transition into the node decides when to transfer. The dental example
([agent.yaml](../examples/dental-clinic/agent.yaml)) sends callers there when they ask for a
person, when it sounds urgent, or when the conversation runs out of turns.

## Warm transfer

1. The agent tells the caller *"Please stay on the line while I connect you."* and puts them on
   hold music.
2. It rings `to` through the phone number's own trunk, from the number the caller dialled.
3. When the person answers, the agent speaks the brief to them alone. The caller hears only the
   hold music.
4. The person says yes or no. On yes, the agent says *"Thank you, connecting you now"*, connects
   them to the caller, and leaves. The call ends `transferred`.
5. On no, no answer within `ring_timeout_s`, or a failed dial, the caller comes off hold and the
   fallback runs.

The brief is built from what the call already knows, not written by the LLM, so it is the same
every time and can't invent anything:

> Hello, this is the AI assistant. I have a caller on the line, calling from 9 8 6 6 6, 6 7 7 7 7.
> They asked to speak to a person. In their words: "Hi, can I talk to a person please? It's about
> my bill." Say yes to take the call, or no if you can't.

It names the caller ID (digit by digit, so it can be written down), the slots collected so far
(*"They told me: name Lakshmi, service cleaning."*), why the call came here (*"It sounds
urgent."*, *"They asked to speak to a person."*, *"I couldn't sort out what they need."*) and the
caller's last words.

**Yes or no.** The answer is read by matching words, not by the LLM: *yes, sure, okay, put them
through, haan, sheri* and the like, or *no, busy, can't, call back later, venda*. If the answer
is unclear the agent asks once more (*"Shall I put the caller through? Please say yes or no."*).
Silence, a voicemail greeting or a second unclear answer counts as no. A voicemail is never
connected to the caller.

**How it works in LiveKit.** Self-hosted LiveKit can't move a participant between rooms (that is
a LiveKit Cloud feature), so the person joins the caller's room and subscriptions keep the two
apart until the bridge: the caller is subscribed only to the hold music and the person only to
the agent. Bridging subscribes everyone to everyone; the agent then leaves without closing the
room. Once the call is `transferred`, the control plane ends it for both sides when either one
hangs up, which needs LiveKit's webhooks pointed at the control plane
([control-plane.md](control-plane.md)). The person's leg joins as `ringbridge-staff-<id>`; its
coming and going never ends the caller's call.

The trunk must be able to place calls: `direction: both` (or `outbound`) with a `sip_address`.
Without one, and for web calls that have no phone line, the transfer fails at once and the
fallback runs.

## Cold transfer

`mode: cold` sends a SIP REFER: the agent says *"I'm transferring you now"* and the call leaves
Ringbridge for `to`. There is no brief and no fallback once the REFER is accepted, and the call
ends `transferred`. The SIP trunk provider must support REFER (most do; check yours). If the
REFER is refused the fallback runs.

REFER can't be exercised on the dev stack, where LiveKit's SIP bridge calls itself, so cold
transfer is covered by tests with fakes, not by the demo below.

## Outside business hours

With `hours: business` (the default), outside `spec.business.hours` nobody is dialled. The agent
says when the team is back (*"The team isn't in right now; they're back tomorrow at 9:00."*) and
runs the fallback. Use `hours: always` for a number that is answered around the clock.

## Fallback and callbacks

| `fallback` | The agent | The call ends |
|---|---|---|
| `take_message` | Says why (*"nobody from the team could take your call right now"*), then asks what to pass on. Once it knows, it saves the message, says goodbye and hangs up. | `message_taken` |
| `end_call` | Says *"Someone will call you back as soon as possible"* and hangs up | `handoff_requested` |

The caller ID is the call-back number unless the caller gives another. If they hang up before
the message is saved, what they said while leaving it is kept as the message.

Every transfer that didn't connect opens a callback, with the reason (`no_answer`, `declined`,
`failed` or `after_hours`), the number and the message:

```console
$ ringbridge callbacks list
67ab0c75  2026-12-17T07:21  Lakshmi Iyer +919866667777  declined: wants to speak to someone about her insurance claim.
$ ringbridge callbacks done 67ab0c75
callback 67ab0c75 done
```

or `GET /v1/callbacks?status=open|done|all` and `POST /v1/callbacks/{call_id}/done`. When the
call ends, the control plane sends the `callback.requested` webhook once
([webhooks.md](webhooks.md)), so the call back can land in a helpdesk or a team chat.

Every transfer is a `handoff` event on the call (mode, number, outcome, the brief) and a span
event in the trace; a saved message is a `message.taken` event.

## Demo

[`scripts/demo-handoff.py`](../scripts/demo-handoff.py) runs both endings over real SIP on the
dev stack: a scripted caller rings the dental agent, asks for a person, and a scripted "front
desk" answers the transfer. Each side's audio is saved to a WAV. A run on 17 Dec 2026, with
local models only (Speaches for speech, Ollama `qwen3:4b-instruct`):

**The person says yes.** What the front desk heard:

> Hello, this is the AI assistant. I have a caller on the line, calling from 9 8 6 6 6, 6 7 7 7 7.
> They asked to speak to a person. In their words: "Hi, can I talk to a person please? It's about
> my bill." Say yes to take the call, or no if you can't. *(Yes, put them through.)* Thank you,
> connecting you now. *(caller:)* Hi Maya, thanks. It's about my insurance claim.

What the caller heard: the greeting, *"Of course, let me get someone from the team for you.
Please stay on the line while I connect you."*, hold music, then *"Hello, this is Maya at the
front desk. How can I help with your bill?"*. Never the brief. The call ended `transferred`.

**The person says no.** *"No, sorry, I'm with a patient right now."* The caller heard *"I'm
sorry, nobody from the team could take your call right now. I can take a message..."*, left one,
and the call ended `message_taken` with an open callback: reason `declined`, the caller ID, and
*"wants to speak to someone about her insurance claim"*.

To run it: start the dev stack with the `sip` and `local` profiles, the control plane and an
agent worker (see the script's docstring), then

```console
python scripts/demo-handoff.py accept demo-out/   # or: decline
```
