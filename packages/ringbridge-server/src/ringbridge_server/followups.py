"""Follow-ups: what to send once a call's outcome is known (#22).

`plan` is pure: given the spec, the call, its validated outcome and its events, it decides
for each `post_call.follow_ups` rule whether it matches, which channel and locale to use,
who to send to and what the message says. Post-call writes the messages to the outbox in the
same transaction as the outcome (`postcall._settle`), so either both are stored or neither,
and the outbox delivers each once in effect.

Choosing a channel: the rule's `channel`, or its `fallback` when the channel can't be used:
the messaging connector doesn't send on it, the template has no text for it, or there is no
address (an email needs one from the booking or the CRM; a phone message goes to the
booking's number, else the caller's). A delivery that fails later is not moved to the
fallback; it is retried and dead-lettered like any outbox row.

Variables come from the outcome fields and the call: `caller_name`, `caller_phone`,
`caller_email`, `appointment` and its `appointment_date` / `appointment_time` in the business's
time zone, `service` and `direction`, from the last successful `calendar.book` or
`calendar.reschedule` and the CRM contact the agent looked up.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ringbridge_core.connectors import Channel, Message
from ringbridge_core.spec import AgentSpec, expressions
from ringbridge_core.spec.models import SendAction, TemplateText
from ringbridge_core.spec.templates import render
from ringbridge_server.models import Call, CallEvent

APPOINTMENT_TOOLS = ("calendar.book", "calendar.reschedule")
NOT_SUPPORTED_CALLS = "scheduling calls arrives with outbound campaigns (M3)"


@dataclass(frozen=True)
class Planned:
    record: dict[str, Any]  # stored on the post-call run
    message: Message | None = None  # set when the rule queues a message
    idem_key: str | None = None


def idem_key(call_id: Any, index: int) -> str:
    return f"followup:{call_id}:{index}"


def plan(
    spec: AgentSpec,
    call: Call,
    outcome: Mapping[str, Any],
    events: Iterable[CallEvent],
    *,
    channels: frozenset[Channel],
    unavailable: str | None = None,
) -> list[Planned]:
    """`channels`: what the agent's messaging connector sends on; `unavailable`: why there is
    no connector, when it couldn't be built."""
    body = spec.spec
    tz = ZoneInfo(body.business.timezone)
    facts = call_facts(call, list(events), tz)
    variables = {**facts, **outcome, "attempt": 1}
    out: list[Planned] = []
    for i, rule in enumerate(body.post_call.follow_ups):
        record: dict[str, Any] = {"index": i, "when": rule.when}
        try:
            matched = expressions.evaluate(rule.when, variables)
        except expressions.ExpressionError as e:  # pragma: no cover - checked at publish
            out.append(Planned(record | {"status": "skipped", "reason": str(e)}))
            continue
        if not matched:
            out.append(Planned(record | {"status": "not_matched"}))
            continue
        if rule.send is None:
            record |= {"action": "schedule_call", "status": "not_supported"}
            out.append(Planned(record | {"reason": NOT_SUPPORTED_CALLS}))
            continue
        out.append(_send(spec, rule.send, record, variables, facts, channels, unavailable, call, i))
    return out


def _send(
    spec: AgentSpec,
    send: SendAction,
    record: dict[str, Any],
    variables: Mapping[str, Any],
    facts: Mapping[str, Any],
    channels: frozenset[Channel],
    unavailable: str | None,
    call: Call,
    index: int,
) -> Planned:
    record |= {"action": "send", "template": send.template}
    template = spec.spec.templates.get(send.template, {})
    locale = _locale(spec, template, facts.get("language"))
    texts = template.get(locale, {}) if locale else {}
    reasons: list[str] = []
    for channel in [c for c in (send.channel, send.fallback) if c is not None]:
        to = facts.get("caller_email") if channel == "email" else facts.get("caller_phone")
        if unavailable is not None:
            reasons.append(unavailable)
            break
        if channel not in channels:
            reasons.append(f"the messaging connector doesn't send {channel}")
        elif channel not in texts:
            reasons.append(f"the template has no {channel} text for {locale}")
        elif not to:
            reasons.append(
                "no email address for the caller" if channel == "email" else "no phone number"
            )
        else:
            text = texts[channel]
            t = text if isinstance(text, TemplateText) else TemplateText(body=text)
            message = Message(
                channel=channel,
                to=str(to),
                body=render(t.body, variables),
                subject=render(t.subject, variables) if t.subject else None,
            )
            key = idem_key(call.id, index)
            record |= {"status": "queued", "channel": channel, "locale": locale, "to": to}
            if channel != send.channel:
                record["fallback_because"] = reasons[-1]
            return Planned(record | {"idem_key": key}, message, key)
    return Planned(record | {"status": "skipped", "reason": "; ".join(reasons)})


def _locale(spec: AgentSpec, template: Mapping[str, Any], spoken: Any) -> str | None:
    """The language the caller spoke, if the template has it; else the agent's default."""
    for candidate in (spoken, spec.spec.language.default):
        if isinstance(candidate, str):
            if candidate in template:
                return candidate
            same_language = [loc for loc in template if loc.split("-")[0] == candidate[:2]]
            if same_language:
                return same_language[0]
    return next(iter(template), None)


# ------------------------------------------------------------------ facts from the call


def call_facts(call: Call, events: list[CallEvent], tz: ZoneInfo) -> dict[str, Any]:
    ordered = sorted(events, key=lambda e: (e.seq, e.occurred_at))
    facts: dict[str, Any] = {
        "direction": call.direction,
        "caller_phone": call.to_number if call.direction == "outbound" else call.from_number,
        "duration_s": _duration(call),
    }
    contact: Mapping[str, Any] = {}
    appointment: Mapping[str, Any] | None = None
    for e in ordered:
        p = e.payload
        if e.type == "turn" and p.get("speaker") == "caller" and p.get("language"):
            facts["language"] = p["language"]
        if e.type != "tool_result" or not p.get("ok") or not isinstance(p.get("result"), dict):
            continue
        result = p["result"]
        if p.get("name") == "crm.lookup_contact" and isinstance(result.get("contact"), dict):
            contact = result["contact"]
        if p.get("name") in APPOINTMENT_TOOLS and isinstance(result.get("appointment"), dict):
            appointment = result["appointment"]
    attendee = (appointment or {}).get("attendee") or {}
    facts["caller_name"] = attendee.get("name") or contact.get("name")
    facts["caller_email"] = attendee.get("email") or contact.get("email")
    facts["caller_phone"] = attendee.get("phone") or contact.get("phone") or facts["caller_phone"]
    if appointment and appointment.get("start"):
        start = datetime.fromisoformat(str(appointment["start"])).astimezone(tz)
        facts["appointment_date"] = f"{start:%a} {start.day} {start:%b}"
        facts["appointment_time"] = f"{start.hour % 12 or 12}:{start:%M} {start:%p}"
        facts["appointment"] = f"{facts['appointment_date']}, {facts['appointment_time']}"
        facts["service"] = appointment.get("service")
    return facts


def _duration(call: Call) -> float | None:
    start = call.answered_at or call.started_at
    if start is None or call.ended_at is None:
        return None
    return (call.ended_at - start).total_seconds()
