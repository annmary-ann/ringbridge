# ruff: noqa: ARG001, ARG002 - handlers and backends share one signature, used or not
"""Spec tools during a call: typed arguments for the LLM, and connectors behind them (#95).

`parameters(name)` is the JSON Schema an LLM sees for a built-in tool. Times are a local date and
a 24-hour clock in the business's time zone, the way a caller and a small model think about
them; the backend turns them into the SDK's timezone-aware types (ADR-0007), and the SDK models
then validate them (a bad phone number comes back as something the LLM can ask about).

`ConnectorBackend` builds the providers named in `spec.connectors` at the start of a call and
calls them with an idempotency key of `call_id:tool_call_id` (ADR-0010). Each result is a
`ToolOutcome`: what the LLM should say, phrased for speech, plus structured data for the call's
events (a `calendar.book` result carries the appointment, which is what `booking.created`
webhooks are built from). Connector errors become short instructions the LLM can act on: a taken
slot comes back with the nearest free ones, an outage with an apology and a call-back offer.
Tools whose connector is missing or failed to build keep the honest "not connected" answer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, get_args
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from ringbridge_agent.graph import speech
from ringbridge_agent.graph.engine import GraphState
from ringbridge_core.connectors import (
    KINDS,
    AnyProvider,
    Appointment,
    Attendee,
    AuthError,
    AvailabilityQuery,
    BookingRequest,
    CalendarProvider,
    Channel,
    ConfigError,
    ConflictError,
    ConnectorContext,
    ConnectorError,
    CRMProvider,
    InvalidRequestError,
    Kind,
    Message,
    MessagingProvider,
    NotFoundError,
    Registry,
    TimeSlot,
    UnavailableError,
    e164,
)
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.tools import TOOL_CONNECTOR

log = logging.getLogger("ringbridge.agent.tools")

DEFAULT_DURATION_MIN = 30
MAX_SLOTS_SAID = 6
ALTERNATIVES = 3

_DATE = {"type": "string", "description": "A date as YYYY-MM-DD (business time zone)."}
_TIME = {"type": "string", "description": "A time as HH:MM, 24-hour (business time zone)."}
_PHONE = {
    "type": "string",
    "description": "Leave this out to use the number they are calling from. Only set it when "
    "the caller gives a different number, with its country code (+...).",
}
_DURATION = {"type": "integer", "minimum": 5, "maximum": 480, "description": "Minutes; default 30."}


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


PARAMETERS: dict[str, dict[str, Any]] = {
    "calendar.availability": _obj(
        {
            "date": _DATE | {"description": "First day to look at, YYYY-MM-DD."},
            "days": {"type": "integer", "minimum": 1, "maximum": 7, "description": "Default 1."},
            "from_time": _TIME | {"description": "Earliest start, HH:MM. Optional."},
            "to_time": _TIME | {"description": "Latest end on the last day, HH:MM. Optional."},
            "duration_min": _DURATION,
        },
        ["date"],
    ),
    "calendar.book": _obj(
        {
            "date": _DATE,
            "time": _TIME,
            "name": {"type": "string", "description": "The caller's full name."},
            "phone": _PHONE,
            "email": {"type": "string", "description": "Optional."},
            "service": {"type": "string", "description": "What the appointment is for."},
            "notes": {"type": "string", "description": "Anything the business should know."},
            "duration_min": _DURATION,
        },
        ["date", "time", "name"],
    ),
    "calendar.reschedule": _obj(
        {
            "new_date": _DATE,
            "new_time": _TIME,
            "phone": _PHONE
            | {"description": "Number the appointment is under; default caller ID."},
            "current_date": _DATE
            | {"description": "Date of the appointment to move, if they have more than one."},
        },
        ["new_date", "new_time"],
    ),
    "calendar.cancel": _obj(
        {
            "phone": _PHONE
            | {"description": "Number the appointment is under; default caller ID."},
            "date": _DATE | {"description": "Date of the appointment, if they have more than one."},
        }
    ),
    "crm.lookup_contact": _obj(
        {"phone": _PHONE, "email": {"type": "string", "description": "Optional."}}
    ),
    "message.send": _obj(
        {
            "channel": {"type": "string", "enum": list(get_args(Channel))},
            "body": {"type": "string", "description": "The message, written out in full."},
            "to": {
                "type": "string",
                "description": "Phone number or email. Leave out to text the caller ID.",
            },
            "subject": {"type": "string", "description": "Email only."},
        },
        ["channel", "body"],
    ),
    "call.transfer": _obj(
        {"reason": {"type": "string", "description": "Why they need a person, in a few words."}}
    ),
    "call.end": _obj({}),
}


def parameters(spec_name: str) -> dict[str, Any]:
    """The LLM's argument schema for a spec tool."""
    return PARAMETERS.get(spec_name, _obj({}))


@dataclass(frozen=True)
class ToolOutcome:
    """A tool's answer. `say` goes to the LLM; `data` into the call's tool_result event."""

    say: str
    ok: bool = True
    data: dict[str, Any] | None = None


def not_connected(spec_name: str) -> ToolOutcome:
    return ToolOutcome(
        f"The {spec_name} tool is not connected yet. Do not claim it was done. Tell the caller "
        "a team member will follow up to complete this."
    )


class _AskAgainError(Exception):
    """Arguments the LLM should fix with the caller; the message says what."""


class ConnectorBackend:
    """Runs a call's spec tools against the providers its AgentSpec names."""

    def __init__(
        self,
        providers: Mapping[Kind, AnyProvider],
        *,
        call_id: str,
        timezone: str = "UTC",
        caller: str | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.providers = dict(providers)
        self.call_id = call_id
        self.tz = ZoneInfo(timezone)
        self.now = now or ConnectorContext().now
        self.caller = _phone_or_none(caller)

    @classmethod
    def for_spec(
        cls,
        spec: AgentSpec,
        *,
        call_id: str,
        caller: str | None = None,
        env: Mapping[str, str] | None = None,
        registry: Registry | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> ConnectorBackend:
        """Build every connector the spec names. One that can't be built is logged and left out,
        so its tools answer "not connected" and the rest of the call still works."""
        ctx = ConnectorContext.for_spec(spec, env or {})
        if now is not None:
            ctx = replace(ctx, now=now)
        providers: dict[Kind, AnyProvider] = {}
        block = spec.spec.connectors
        if block is not None:
            registry = registry or Registry.discover()
            for kind in KINDS:
                ref = getattr(block, kind)
                if ref is None:
                    continue
                try:
                    providers[kind] = registry.build(kind, ref, ctx)
                except Exception as e:  # a bad connector must not stop the call
                    log.error(
                        "connector not built",
                        extra={"kind": kind, "provider": _provider_ids(ref), "error": repr(e)},
                    )
        return cls(providers, call_id=call_id, timezone=ctx.timezone, caller=caller, now=ctx.now)

    async def aclose(self) -> None:
        for provider in self.providers.values():
            try:
                await provider.aclose()
            except Exception as e:
                log.warning("connector close failed", extra={"error": repr(e)})

    # ---------------------------------------------------------------- dispatch

    async def call(
        self, name: str, arguments: dict[str, Any], state: GraphState, tool_call_id: str
    ) -> ToolOutcome:
        kind = TOOL_CONNECTOR.get(name)
        provider = self.providers.get(kind) if kind else None
        handler = _HANDLERS.get(name)
        if provider is None or handler is None:
            return not_connected(name)
        key = f"{self.call_id}:{tool_call_id}"
        system = {"calendar": "booking system", "crm": "records system"}.get(kind or "", "system")
        try:
            return await handler(self, provider, arguments, key)
        except (_AskAgainError, InvalidRequestError) as e:
            return ToolOutcome(f"{e} Check this with the caller, then try again.", ok=False)
        except ValidationError as e:
            problem = "; ".join(err["msg"] for err in e.errors()[:3])
            return ToolOutcome(
                f"Some details are not valid: {problem}. Check them with the caller, then try "
                "again.",
                ok=False,
            )
        except NotFoundError:
            return ToolOutcome(
                "That could not be found. Check the details with the caller.", ok=False
            )
        except (AuthError, ConfigError) as e:
            log.error("connector misconfigured", extra={"tool": name, "error": repr(e)})
            return ToolOutcome(
                f"The {system} isn't set up correctly right now. Apologise, do not say it was "
                "done, and say a team member will follow up.",
                ok=False,
            )
        except (UnavailableError, ConnectorError) as e:
            log.warning("connector failed", extra={"tool": name, "error": repr(e)})
            return ToolOutcome(
                f"The {system} isn't responding right now. Apologise, do not say it was done, "
                "and offer that the team will call them back.",
                ok=False,
            )

    # ---------------------------------------------------------------- helpers

    def _today(self) -> date:
        return self.now().astimezone(self.tz).date()

    def _at(self, day: date, at: time) -> datetime:
        return datetime.combine(day, at, tzinfo=self.tz)

    def _when(self, dt: datetime) -> str:
        return speech.when(dt, self.tz, self.now())

    def _slot_list(self, slots: list[TimeSlot]) -> str:
        return "; ".join(f"{self._when(s.start)} {speech.exact(s.start, self.tz)}" for s in slots)

    def _person(self, arguments: Mapping[str, Any]) -> tuple[str | None, str | None]:
        phone = _text(arguments, "phone")
        email = _text(arguments, "email")
        number = _parse_phone(phone) if phone else self.caller
        return number, email

    async def _nearby(
        self, calendar: CalendarProvider, start: datetime, minutes: int
    ) -> list[TimeSlot]:
        """Free slots closest after a taken time: that day and the next."""
        lo = max(self.now(), start - timedelta(hours=2))
        hi = self._at(start.astimezone(self.tz).date() + timedelta(days=2), time())
        return await calendar.availability(
            AvailabilityQuery(start=lo, end=hi, duration_min=minutes, limit=ALTERNATIVES)
        )

    async def _taken(
        self, calendar: CalendarProvider, start: datetime, minutes: int
    ) -> ToolOutcome:
        nearby = await self._nearby(calendar, start, minutes)
        if not nearby:
            return ToolOutcome(
                f"{self._when(start)} is not free, and nothing close to it is. Ask the caller for "
                "another day.",
                ok=False,
            )
        return ToolOutcome(
            f"{self._when(start)} is not free. The nearest free times are: "
            f"{self._slot_list(nearby)}. Offer these; book only after the caller picks one.",
            ok=False,
        )

    async def _their_appointment(
        self, calendar: CalendarProvider, arguments: Mapping[str, Any], date_field: str
    ) -> Appointment | ToolOutcome:
        phone, email = self._person(arguments)
        if not phone and not email:
            raise _AskAgainError("I need the phone number the appointment was booked under.")
        found = await calendar.find_appointments(phone=phone, email=email, after=self.now())
        if (wanted := _text(arguments, date_field)) is not None:
            day = _parse_date(wanted)
            found = [a for a in found if a.start.astimezone(self.tz).date() == day]
        if not found:
            under = f"the number {phone}" if phone else email
            return ToolOutcome(
                f"No upcoming appointment was found under {under}. Ask whether it was booked "
                "under another number.",
                ok=False,
            )
        if len(found) > 1:
            listed = "; ".join(self._when(a.start) for a in found)
            return ToolOutcome(
                f"They have more than one upcoming appointment: {listed}. Ask which one, then "
                f"call again with {date_field}.",
                ok=False,
            )
        return found[0]


# -------------------------------------------------------------------- handlers


async def _availability(
    b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str
) -> ToolOutcome:
    calendar: CalendarProvider = p
    first = _parse_date(_required(args, "date"))
    days = _int(args, "days", 1, 1, 7)
    minutes = _int(args, "duration_min", DEFAULT_DURATION_MIN, 5, 480)
    start = b._at(first, _parse_time(args["from_time"]) if _text(args, "from_time") else time())
    last = first + timedelta(days=days - 1)
    end = (
        b._at(last, _parse_time(args["to_time"]))
        if _text(args, "to_time")
        else b._at(last + timedelta(days=1), time())
    )
    start = max(start, b.now())
    if end <= start:
        raise _AskAgainError("That time has already passed.")
    slots = await calendar.availability(
        AvailabilityQuery(start=start, end=end, duration_min=minutes, limit=MAX_SLOTS_SAID)
    )
    data = {"slots": [s.model_dump(mode="json") for s in slots]}
    if not slots:
        return ToolOutcome(
            f"Nothing is free between {b._when(start)} and {b._when(end)}. Offer to look at "
            "another day.",
            data=data,
        )
    return ToolOutcome(
        f"Free times: {b._slot_list(slots)}. Offer two or three of these in words; book only "
        "after the caller picks one and confirms.",
        data=data,
    )


async def _book(b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str) -> ToolOutcome:
    calendar: CalendarProvider = p
    start = b._at(_parse_date(_required(args, "date")), _parse_time(_required(args, "time")))
    minutes = _int(args, "duration_min", DEFAULT_DURATION_MIN, 5, 480)
    phone, email = b._person(args)
    if phone is None and email is None:  # nobody could reach them about the booking
        raise _AskAgainError("There is no caller ID. Ask for their phone number and pass it.")
    attendee = Attendee(name=_required(args, "name"), phone=phone, email=email)
    request = BookingRequest(
        start=start,
        duration_min=minutes,
        attendee=attendee,
        service=_text(args, "service"),
        notes=_text(args, "notes"),
    )
    try:
        appt = await calendar.book(request, idem_key=key)
    except ConflictError:
        # The LLM may call book twice for one confirmation; their own booking is not a clash.
        mine = await calendar.find_appointments(phone=phone, email=email, after=b.now())
        appt_or_none = next((a for a in mine if a.start == start), None)
        if appt_or_none is None:
            return await b._taken(calendar, start, minutes)
        appt = appt_or_none
    return ToolOutcome(
        f"Booked for {appt.attendee.name}, {b._when(appt.start)}. Tell the caller it is confirmed.",
        data={"appointment": appt.model_dump(mode="json")},
    )


async def _reschedule(
    b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str
) -> ToolOutcome:
    calendar: CalendarProvider = p
    new = b._at(_parse_date(_required(args, "new_date")), _parse_time(_required(args, "new_time")))
    found = await b._their_appointment(calendar, args, "current_date")
    if isinstance(found, ToolOutcome):
        return found
    try:
        moved = await calendar.reschedule(found.id, new, idem_key=key)
    except ConflictError:
        minutes = round((found.end - found.start).total_seconds() / 60)
        return await b._taken(calendar, new, minutes)
    return ToolOutcome(
        f"Moved from {b._when(found.start)} to {b._when(moved.start)}. Tell the caller.",
        data={
            "appointment": moved.model_dump(mode="json"),
            "previous_start": found.start.isoformat(),
        },
    )


async def _cancel(b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str) -> ToolOutcome:
    calendar: CalendarProvider = p
    found = await b._their_appointment(calendar, args, "date")
    if isinstance(found, ToolOutcome):
        return found
    cancelled = await calendar.cancel(found.id, idem_key=key)
    return ToolOutcome(
        f"Cancelled the appointment {b._when(cancelled.start)}. Tell the caller.",
        data={"appointment": cancelled.model_dump(mode="json")},
    )


async def _lookup(b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str) -> ToolOutcome:
    crm: CRMProvider = p
    phone, email = b._person(args)
    if not phone and not email:
        raise _AskAgainError("There is no caller ID. Ask for their phone number.")
    contact = await crm.find_contact(phone=phone, email=email)
    if contact is None:
        return ToolOutcome(
            "No record for them: treat them as a new caller and don't ask whether they are in "
            "the system."
        )
    notes = f" Notes: {contact.notes}" if contact.notes else ""
    return ToolOutcome(
        f"Found: {contact.name or 'a contact with no name'}.{notes} Greet them by name.",
        data={"contact": contact.model_dump(mode="json")},
    )


async def _send(b: ConnectorBackend, p: Any, args: Mapping[str, Any], key: str) -> ToolOutcome:
    messaging: MessagingProvider = p
    channel = _required(args, "channel")
    if channel not in messaging.channels:
        can = ", ".join(sorted(messaging.channels)) or "nothing"
        return ToolOutcome(f"Can't send by {channel}; this business can send by {can}.", ok=False)
    to = _text(args, "to")
    if to is None:
        if channel == "email" or b.caller is None:
            raise _AskAgainError(
                f"I need the {'email address' if channel == 'email' else 'number'}."
            )
        to = b.caller
    elif channel != "email":
        to = _parse_phone(to)
    sent = await messaging.send(
        Message(
            channel=channel, to=to, body=_required(args, "body"), subject=_text(args, "subject")
        ),
        idem_key=key,
    )
    if sent.status == "failed":
        return ToolOutcome(
            "The message could not be sent. Apologise and offer another way.",
            ok=False,
            data={"message": sent.model_dump(mode="json")},
        )
    return ToolOutcome(
        f"Sent by {channel}. Tell the caller it is on its way.",
        data={"message": sent.model_dump(mode="json")},
    )


_HANDLERS = {
    "calendar.availability": _availability,
    "calendar.book": _book,
    "calendar.reschedule": _reschedule,
    "calendar.cancel": _cancel,
    "crm.lookup_contact": _lookup,
    "message.send": _send,
}


# -------------------------------------------------------------------- argument parsing


def _text(args: Mapping[str, Any], name: str) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _required(args: Mapping[str, Any], name: str) -> str:
    if (value := _text(args, name)) is None:
        raise _AskAgainError(f"The {name.replace('_', ' ')} is missing.")
    return value


def _int(args: Mapping[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    value = args.get(name)
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _AskAgainError(f"{name} should be a whole number.") from None
    return min(max(number, lo), hi)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        raise _AskAgainError(f"{raw!r} is not a date as YYYY-MM-DD.") from None


def _parse_time(raw: str) -> time:
    text = raw.strip()
    try:
        return time.fromisoformat(text if len(text) > 2 else f"{int(text):02d}:00")
    except ValueError:
        raise _AskAgainError(f"{raw!r} is not a time as HH:MM.") from None


def _parse_phone(raw: str) -> str:
    try:
        return e164(raw)
    except ValueError:
        raise _AskAgainError(
            f"{raw!r} is not a full phone number; it needs the country code, e.g. +91."
        ) from None


def _phone_or_none(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return e164(raw)
    except ValueError:
        return None  # a SIP URI or a withheld number: no caller ID to use


def _provider_ids(ref: Any) -> str:
    if isinstance(ref, Mapping):
        return ", ".join(f"{ch}: {r.provider}" for ch, r in ref.items())
    return str(ref.provider)
