# ruff: noqa: ARG001, ARG002 - tool and hook signatures are fixed by LiveKit Agents and our protocols
"""Run a conversation graph on LiveKit Agents: one Agent per node, handoffs as transitions.

Each node's agent sees only its own tools:

- `record_details`: the node's slots, typed from the spec (enum values, numbers, ...);
- `go_to`: the node's transitions. The engine refuses a move while required slots are
  missing, and the refusal goes back to the LLM as a tool error it can act on;
- the node's spec tools (calendar, CRM, ...), with typed arguments, through a ToolBackend:
  in a call, `tools.ConnectorBackend` on the connectors the spec names (#95); without one,
  every tool answers that it isn't connected.

A node's `confirm_before` guardrails are enforced here, not left to the prompt: a guarded tool
runs only after a read-back the caller said yes to (`guardrails.ConfirmGate`). The agent never
says an action was done unless a tool did it (`claims.ClaimFilter`). Global intents (a person,
opt-out, "are you a robot?", an emergency) are acted on in code on every turn (`intents`).

`call.end` ends the call. Entering an `action: transfer` node hands the call to a person
(`transfer`, #26): warm with a brief or cold, within business hours, and when nobody takes it,
a message for a call back (`TakeMessageAgent`) or a promise of one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from livekit.agents import (
    Agent,
    AgentSession,
    FlushSentinel,
    ModelSettings,
    RunContext,
    ToolError,
    function_tool,
    llm,
)

from ringbridge_agent.graph import claims, guardrails, handoff, intents, speech
from ringbridge_agent.graph.engine import GraphState, Moved, Refused
from ringbridge_agent.graph.silence import DEFAULT_SILENCE_S, SilenceWatch
from ringbridge_agent.graph.tools import ToolOutcome, not_connected, parameters
from ringbridge_core.connectors.hours import OpeningHours
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import Node, SlotSpec, TransferConfig

log = logging.getLogger("ringbridge.agent.graph")

LIMIT_SAY = "I'm sorry, I'm not able to sort this out right now. Someone will call you back."
SILENT_SAY = "I can't hear anything, so I'll end the call now. Please call back anytime."
CONTINUE = (
    "You have just moved to this step. Continue the conversation from where it is: "
    "don't greet again and don't repeat questions already answered."
)
STILL_THERE = "The caller has gone quiet. Briefly ask if they are still there."

_FORMATS = {
    "date": "a date as YYYY-MM-DD",
    "time": "a time as HH:MM (24-hour)",
    "phone": "a phone number with country code, e.g. +919876543210",
    "email": "an email address",
    "datetime_window": "when, in the caller's words, e.g. 'tomorrow morning'",
}


class ToolBackend(Protocol):
    async def call(
        self, name: str, arguments: dict[str, Any], state: GraphState, tool_call_id: str
    ) -> ToolOutcome: ...


class NotConnected:
    """No connectors: tools answer honestly that they are not set up."""

    async def call(
        self, name: str, arguments: dict[str, Any], state: GraphState, tool_call_id: str
    ) -> ToolOutcome:
        return not_connected(name)


class Hooks(Protocol):
    """What the runtime reports and asks of the worker."""

    def transition(self, moved: Moved) -> None: ...

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        """Record a tool call; returns an id the matching tool_result refers to."""
        ...

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,
        data: dict[str, Any] | None = None,
    ) -> None: ...

    async def end_call(self, reason: str) -> None: ...

    def guardrail(self, kind: str, tool: str, arguments: dict[str, Any], detail: str) -> None:
        """A guardrail held a tool call back (e.g. kind `confirm_before`); `detail` is what the
        LLM was told instead."""
        ...

    def intent(self, intent: str, said: str, action: str) -> None:
        """The caller said something every step must act on (`intents.Intent`): what they
        said, and what the runtime did (`handoff`, `end`, `answered`, `told_llm`)."""
        ...

    def handoff(self, mode: str, to: str, result: handoff.Result, brief: str | None) -> None:
        """A transfer to a person was tried: how it went (#26)."""
        ...

    def message_taken(self, name: str | None, callback_number: str | None, message: str) -> None:
        """The caller left a message for a call back."""
        ...


class NoHooks:
    def transition(self, moved: Moved) -> None:
        pass

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        return ""

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,
        data: dict[str, Any] | None = None,
    ) -> None:
        pass

    async def end_call(self, reason: str) -> None:
        pass

    def guardrail(self, kind: str, tool: str, arguments: dict[str, Any], detail: str) -> None:
        pass

    def intent(self, intent: str, said: str, action: str) -> None:
        pass

    def handoff(self, mode: str, to: str, result: handoff.Result, brief: str | None) -> None:
        pass

    def message_taken(self, name: str | None, callback_number: str | None, message: str) -> None:
        pass


def tool_id(spec_name: str) -> str:
    """`calendar.book` -> `calendar_book`: LLM tool names can't contain dots."""
    return spec_name.replace(".", "_")


def _slot_schema(spec: SlotSpec) -> dict[str, Any]:
    schema: dict[str, Any]
    if spec.type == "enum":
        schema = {"type": "string", "enum": list(spec.values or [])}
    elif spec.type == "number":
        schema = {"type": "number"}
    elif spec.type == "boolean":
        schema = {"type": "boolean"}
    else:
        schema = {"type": "string"}
    hint = spec.description or ""
    if spec.type in _FORMATS:
        hint = f"{hint} Give {_FORMATS[spec.type]}.".strip()
    if hint:
        schema["description"] = hint
    return schema


class GraphRuntime:
    def __init__(
        self,
        spec: AgentSpec,
        *,
        tools: ToolBackend | None = None,
        hooks: Hooks | None = None,
        now: Callable[[], datetime] | None = None,
        caller: str | None = None,
        watch_silence: bool = True,
        transfers: handoff.Handoff | None = None,
    ) -> None:
        self.spec = spec
        self.transfers = transfers or handoff.NoHandoff()
        self.said: list[str] = []  # the caller's turns, for the brief
        # While a message is being taken: what the caller said, kept if they hang up first.
        self.message_words: list[str] | None = None
        self.caller = caller  # caller ID in E.164, when known
        self.now = now or (lambda: datetime.now(UTC))
        self.tz = ZoneInfo(spec.spec.business.timezone)
        self.state = GraphState(spec.spec.graph)
        self.backend = tools or NotConnected()
        self.hooks = hooks or NoHooks()
        self._session: AgentSession[Any] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.gate = guardrails.ConfirmGate(guardrails.readback(self.tz, self.now))
        self._heard_ids: set[str] = set()  # caller turns the gate has heard
        self._intent: tuple[intents.Intent, str] | None = None  # in the caller's last turn
        self._tool_names = {
            tool_id(t): t for node in spec.spec.graph.nodes.values() for t in node.tools
        }
        self.claims = claims.ClaimFilter(
            tool_for=self._tool_names.get,
            hint=self._hint,
            on_claim=self._report_claim,
            existing=lambda: bool(
                {"calendar.reschedule", "calendar.cancel"} & set(self.state.node.tools)
            ),
        )
        self.silence = SilenceWatch(self.silence_timeout_s, self._reprompt, self._silent_goodbye)
        if not watch_silence:  # text simulations: the simulated caller's think time isn't silence
            self.silence.stop()

    # ---------------------------------------------------------------- session

    def attach(self, session: AgentSession[Any]) -> None:
        """Watch the session for node limits: caller turns (`conversation_item_added` fires for
        every caller turn in voice and text mode alike; `on_user_turn_completed` is skipped in
        text mode) and silence (agent and caller speaking states)."""
        self._session = session
        session.on("conversation_item_added", self._on_item)
        session.on("agent_state_changed", self._on_agent_state)
        session.on("user_state_changed", self._on_user_state)

    async def end(self, reason: str) -> None:
        """Every way the graph ends a call goes through here, so no timer outlives it."""
        self.silence.stop()
        await self.hooks.end_call(reason)

    def silence_timeout_s(self) -> float:
        return self.state.node.silence_timeout_s or DEFAULT_SILENCE_S

    def _on_agent_state(self, ev: Any) -> None:
        if getattr(ev, "new_state", None) == "listening" and not self.state.is_action():
            self.silence.agent_listening()

    def _on_user_state(self, ev: Any) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            self.silence.caller_spoke()

    async def _reprompt(self) -> None:
        if self._session is not None:
            self._session.generate_reply(instructions=STILL_THERE)

    async def _silent_goodbye(self) -> None:
        if self._session is not None:
            handle = self._session.say(SILENT_SAY, allow_interruptions=False)
            await handle.wait_for_playout()
        await self.end("caller_silent")

    def _on_item(self, ev: Any) -> None:
        role = getattr(ev.item, "role", None)
        text = getattr(ev.item, "text_content", None) or ""
        if role == "assistant":
            self.gate.agent_said(text)
        if role != "user":
            return
        self._hear(ev.item)
        if self.state.is_action():
            return
        if not self.state.user_turn():
            task = asyncio.create_task(self._over_limit())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _over_limit(self) -> None:
        """The node's max_turns is used up: to a person if possible, else end politely."""
        session = self._session
        if session is None:  # pragma: no cover - only reachable through attach()
            return
        session.interrupt()
        if moved := self.state.escape("max_turns"):
            self.hooks.transition(moved)
            session.update_agent(self.agent_for(moved.to_node, chat_ctx=self.history(session)))
            return
        handle = session.say(LIMIT_SAY, allow_interruptions=False)
        await handle.wait_for_playout()
        await self.end("max_turns")

    # ---------------------------------------------------------------- agents

    def start_agent(self) -> NodeAgent:
        return self.agent_for(self.state.current, first=True)

    def agent_for(
        self, node_id: str, *, first: bool = False, chat_ctx: llm.ChatContext | None = None
    ) -> NodeAgent:
        return NodeAgent(self, node_id, first=first, chat_ctx=chat_ctx)

    @staticmethod
    def history(session: AgentSession[Any]) -> llm.ChatContext:
        """The conversation so far, for the next node's agent. LiveKit starts a new agent with an
        empty history unless it's handed over, and then the agent greets again and asks for
        details the caller already gave. The old node's instructions are left out."""
        return session.current_agent.chat_ctx.copy(exclude_instructions=True, exclude_handoff=True)

    def instructions(self, node_id: str) -> str:
        body = self.spec.spec
        node = body.graph.nodes[node_id]
        parts = [body.persona.strip(), f"Current step: {node_id}. Goal: {node.goal or ''}"]
        if node.collect:
            wanted = []
            for name, s in node.collect.items():
                need = "required" if s.required else "optional"
                about = f" ({s.description})" if s.description else ""
                wanted.append(f"- {name}: {s.type}, {need}{about}")
            parts.append(
                "Collect these details. Whenever the caller gives one, call record_details with it "
                "before you reply. Then ask for the next missing one, one at a time.\n"
                + "\n".join(wanted)
            )
        if self.state.slots:
            known = ", ".join(f"{k}={v}" for k, v in self.state.slots.items())
            parts.append(f"Already known: {known}. Don't ask for these again.")
        if node.transitions:
            moves = "\n".join(f"- {t.to}: when {t.when}" for t in node.transitions)
            parts.append(
                "When one of these is true, call go_to with that step. Required details must be "
                "saved first.\n" + moves
            )
        for g in node.guardrails:
            parts.append(
                f"Before using {g.confirm_before}, read the details back and get a clear yes. "
                f"{g.confirm_before} will not run until the caller has said yes to the read-back."
            )
        if node.tools:
            parts.append(
                "Never say something was done unless a tool result says it was. "
                "Speak in short sentences; this is a phone call."
            )
            if self.caller and any(t.split(".")[0] in ("calendar", "crm") for t in node.tools):
                parts.append(
                    f"The caller ID is {self.caller}. Don't ask for their phone number, and leave "
                    "phone out of tool calls unless they give a different number."
                )
            elif any(t.split(".")[0] in ("calendar", "crm") for t in node.tools):
                parts.append(
                    "There is no caller ID. Get the caller's phone number before booking, and "
                    "pass it as phone in every tool call."
                )
            if any(t.startswith("calendar.") for t in node.tools):
                parts.append(
                    speech.today_line(self.now(), self.tz)
                    + " Say dates and times in words; pass them to tools exactly as the "
                    "[date ..., time ...] values in tool results."
                )
        return "\n\n".join(parts)

    def tools(self, node_id: str) -> list[llm.Tool | llm.Toolset]:
        node = self.spec.spec.graph.nodes[node_id]
        out: list[llm.Tool | llm.Toolset] = []
        if node.collect:
            out.append(self._record_tool(node))
        if node.transitions:
            out.append(self._go_to_tool(node))
        out.extend(self._spec_tool(name) for name in node.tools)
        return out

    # ---------------------------------------------------------------- tools

    def _record_tool(self, node: Node) -> llm.Tool:
        schema = {
            "type": "function",
            "name": "record_details",
            "description": "Save details the caller has given. Pass only the ones you know.",
            "parameters": {
                "type": "object",
                "properties": {n: _slot_schema(s) for n, s in node.collect.items()},
                "additionalProperties": False,
            },
        }

        async def record_details(raw_arguments: dict[str, Any], context: RunContext[Any]) -> str:
            saved, problems = [], []
            for name, value in raw_arguments.items():
                result = self.state.record(name, value)
                if isinstance(result, Refused):
                    problems.append(result.message)
                else:
                    saved.append(f"{name}={result}")
            missing = self.state.missing()
            reply = [
                f"Saved: {', '.join(saved)}." if saved else "Nothing saved.",
                *problems,
                f"Still needed: {', '.join(missing)}."
                if missing
                else "All required details are in.",
            ]
            return " ".join(reply)

        return function_tool(record_details, raw_schema=schema)

    def _go_to_tool(self, node: Node) -> llm.Tool:
        schema = {
            "type": "function",
            "name": "go_to",
            "description": "Move the conversation to the next step.",
            "parameters": {
                "type": "object",
                "properties": {
                    "step": {"type": "string", "enum": [t.to for t in node.transitions]},
                    "reason": {"type": "string", "description": "Why, in a few words."},
                },
                "required": ["step"],
                "additionalProperties": False,
            },
        }

        async def go_to(raw_arguments: dict[str, Any], context: RunContext[Any]) -> NodeAgent:
            result = self.state.move(
                str(raw_arguments.get("step", "")), str(raw_arguments.get("reason", ""))
            )
            if isinstance(result, Refused):
                raise ToolError(result.message)
            self.hooks.transition(result)
            return self.agent_for(result.to_node, chat_ctx=self.history(context.session))

        return function_tool(go_to, raw_schema=schema)

    def _spec_tool(self, spec_name: str) -> llm.Tool:
        schema = {
            "type": "function",
            "name": tool_id(spec_name),
            "description": _describe(spec_name),
            "parameters": parameters(spec_name),
        }

        async def call_tool(raw_arguments: dict[str, Any], context: RunContext[Any]) -> str:
            if (already := self.gate.already(spec_name, raw_arguments)) is not None:
                return already
            guarded = {g.confirm_before for g in self.state.node.guardrails}
            held = self.gate.check(spec_name, raw_arguments, guarded)
            if held is not None:  # nothing ran: the LLM gets the read-back to say instead
                self.hooks.guardrail("confirm_before", spec_name, raw_arguments, held)
                return held
            if spec_name == "call.end":
                call_id = self.hooks.tool_call(spec_name, raw_arguments)
                self.hooks.tool_result(call_id, spec_name, True, "ending", 0.0)
                await self.end("agent_ended")
                return "The call is ending. Say nothing more."
            outcome = await self._execute(spec_name, raw_arguments)
            if not outcome.ok:
                raise ToolError(outcome.say)
            return outcome.say

        return function_tool(call_tool, raw_schema=schema)

    async def _execute(self, spec_name: str, arguments: dict[str, Any]) -> ToolOutcome:
        """Run a spec tool on the backend, reported through the hooks. Never raises."""
        call_id = self.hooks.tool_call(spec_name, arguments)
        started = time.monotonic()
        try:
            outcome = await self.backend.call(spec_name, arguments, self.state, call_id)
        except Exception as e:  # a broken connector must not break the call
            log.warning("tool failed", extra={"tool": spec_name, "error": repr(e)})
            ms = (time.monotonic() - started) * 1000
            self.hooks.tool_result(call_id, spec_name, False, repr(e), ms)
            return ToolOutcome(f"{spec_name} failed; apologise and offer a call back.", ok=False)
        ms = (time.monotonic() - started) * 1000
        self.hooks.tool_result(call_id, spec_name, outcome.ok, outcome.say, ms, outcome.data)
        if outcome.ok:
            self.claims.succeeded.add(spec_name)
        return outcome

    def _hint(self, tool: str) -> str:
        """How the LLM can get `tool` done from the current step; for "" (a promise no tool
        keeps, like "I'll check your claim and update you"), how to stop promising it."""
        node = self.state.node
        if not tool:
            person = self.state.escape_route()
            offer = (
                f"offer to put them through to a person (go_to step {person})"
                if person
                else "offer to take a message so someone can call them back"
            )
            return (
                "None of your tools can do that, so it isn't happening: don't say you are "
                f"working on it. Tell the caller plainly that you can't do it here, and {offer}."
            )
        if tool in node.tools:
            return f"Use {tool} now."
        nodes = self.spec.spec.graph.nodes
        for t in node.transitions:
            if tool in nodes[t.to].tools:
                return f"Call go_to with step {t.to} first, then use {tool} there."
        return (
            f"This step can't use {tool}. Tell the caller honestly what you can and can't do, "
            "or offer to pass them to a person."
        )

    def _report_claim(self, kind: str, tool: str, sentence: str) -> None:
        self.hooks.guardrail(kind, tool, {"said": sentence}, "")

    def take_intent(self) -> tuple[str | None, str | None]:
        """Act on a global intent in the caller's last turn, once. Returns what to say instead
        of the LLM's reply (None: let the LLM reply) and a note for the LLM, if any. A handoff
        or hang-up happens after the reply is heard."""
        if self._intent is None or self.state.is_action():
            return None, None
        intent, text = self._intent
        self._intent = None
        target = self.state.person_node()
        if intent == "robot":
            self.hooks.intent(intent, text, "answered")
            return intents.ROBOT_SAY, intents.ROBOT_NOTE
        if intent == "opt_out":
            self.hooks.intent(intent, text, "end")
            self._after_reply(self.end("opt_out"))
            return intents.OPT_OUT_SAY, None
        if intent == "human" and target is None:
            self.hooks.intent(intent, text, "told_llm")
            return None, intents.HUMAN_NONE
        if target is not None:
            self.hooks.intent(intent, text, "handoff")
            self._after_reply(self._hand_off(target, intent))
        else:
            self.hooks.intent(intent, text, "told_llm")
        if intent == "emergency":
            say = intents.emergency_say(self.spec.spec.language.default)
            note = None if target else "This is an emergency: urge the caller to get help now."
            return (say + (" I'm getting someone for you now." if target else "")), note
        return intents.HUMAN_SAY, None

    async def _hand_off(self, target: str, intent: str) -> None:
        session = self._session
        if session is None:  # pragma: no cover - only reachable through attach()
            return
        moved = self.state.escape(f"caller: {intent}", target)
        if moved is None:  # pragma: no cover - target exists
            return
        self.hooks.transition(moved)
        session.update_agent(self.agent_for(target, chat_ctx=self.history(session)))

    # ---------------------------------------------------------------- handoff

    def start_transfer(self, config: TransferConfig) -> None:
        """Run `transfer` beside the agent: it waits on telephony and may switch agents."""
        task = asyncio.create_task(self.transfer(config))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def transfer(self, config: TransferConfig) -> None:
        """Hand the call to a person, or say why not and fall back (#26)."""
        session = self._session
        if session is None:  # pragma: no cover - only reachable through attach()
            return
        business = self.spec.spec.business
        hours = OpeningHours.parse(business.hours, self.tz)
        brief: str | None = None
        if (
            config.hours == "business"
            and business.hours
            and not handoff.open_now(hours, self.now())
        ):
            result = handoff.Result("after_hours")
            lead = handoff.after_hours_say(handoff.next_opening(hours, self.now()))
        elif config.mode == "cold":
            await self._say(handoff.COLD_SAY)
            result = await self.transfers.cold(config.to)
            lead = handoff.FAILED_SAY
        else:
            await self._say(handoff.HOLD_SAY)
            brief = (
                self.brief()
                if config.brief
                else handoff.brief_text(caller=None, details={}, reason=None, said=[])
            )
            result = await self.transfers.warm(config.to, brief, config.ring_timeout_s)
            lead = handoff.FAILED_SAY if result.outcome == "failed" else handoff.NOT_REACHED_SAY
        self.hooks.handoff(config.mode, config.to, result, brief)
        if result.outcome == "connected":
            await self.end("transferred")
        elif config.fallback == "take_message":
            session.update_agent(TakeMessageAgent(self, lead, chat_ctx=self.history(session)))
        else:
            await self._say(f"{lead} {handoff.CALL_BACK_SAY}")
            await self.end("handoff_requested")

    def brief(self) -> str:
        reason = next((m.reason for m in reversed(self.state.history) if m.reason), None)
        return handoff.brief_text(
            caller=self.caller, details=self.state.slots, reason=reason, said=self.said
        )

    async def _say(self, text: str) -> None:
        if self._session is not None:
            handle = self._session.say(text, allow_interruptions=False)
            await handle.wait_for_playout()

    def message_instructions(self) -> str:
        number = (
            f"The caller ID is {self.caller} and is used for the call back. Don't read it out "
            "or ask to confirm it; only if they give another number, pass that one."
            if self.caller
            else "There is no caller ID: ask for the number to call back."
        )
        return "\n\n".join(
            [
                self.spec.spec.persona.strip(),
                "Nobody from the team could take this call. Take a message so someone calls the "
                f"caller back: what it's about, and their name if they give it. {number}",
                "As soon as you know what it's about, call save_message. Don't ask more "
                "questions than you need. Don't promise a time for the call back. Speak in "
                "short sentences; this is a phone call.",
            ]
        )

    def save_message_tool(self) -> llm.Tool:
        schema = {
            "type": "function",
            "name": "save_message",
            "description": "Pass the caller's message on to the team, for a call back.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "What to pass on"},
                    "name": {"type": "string", "description": "The caller's name"},
                    "callback_number": {
                        "type": "string",
                        "description": "Number to call back, with country code; leave it out "
                        "to use the caller ID",
                    },
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        }

        async def save_message(raw_arguments: dict[str, Any], context: RunContext[Any]) -> None:
            message = str(raw_arguments.get("message") or "").strip()
            if not message:
                raise ToolError("The message is empty: ask what to pass on.")
            name = str(raw_arguments.get("name") or "").strip() or self.state.slots.get("name")
            number = str(raw_arguments.get("callback_number") or "").strip() or self.caller
            self.message_words = None
            self.hooks.message_taken(name, number, message)
            # The goodbye is fixed and the call ends; the LLM isn't asked to reply.
            self._after_reply(self._goodbye(handoff.MESSAGE_SAVED_SAY, "message_taken"))

        return function_tool(save_message, raw_schema=schema)

    def keep_unsaved_message(self) -> None:
        """The caller hung up while leaving a message: keep what they said, so it isn't lost."""
        words, self.message_words = self.message_words, None
        if words:
            message = " ".join(words)[:2000]
            self.hooks.message_taken(self.state.slots.get("name"), self.caller, message)

    async def _goodbye(self, text: str, reason: str) -> None:
        await self._say(text)
        await self.end(reason)

    def _after_reply(self, then: Any) -> None:
        """Run `then` (a coroutine) once the reply being spoken now has been heard."""
        session = self._session
        if session is None:
            then.close()
            return

        async def later() -> None:
            current = session.current_speech
            if current is not None:
                await current.wait_for_playout()
            await then

        task = asyncio.create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def steer(self, instruction: str) -> None:
        """After the reply being spoken now, have the LLM reply again with this instruction."""
        session = self._session
        if session is None:
            return

        agent = session.current_agent

        async def later() -> None:
            current = session.current_speech
            if current is not None:
                await current.wait_for_playout()
            if session.current_agent is not agent:
                return  # the call moved on (a handoff, say): the instruction is stale
            try:
                session.generate_reply(instructions=instruction)
            except RuntimeError as e:  # the agent is being replaced or the call is ending
                log.debug("steer dropped", extra={"error": str(e)})

        task = asyncio.create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _hear(self, item: Any) -> None:
        """Tell the gate what the caller said, once per turn. It is called from two places:
        LiveKit can start the agent's reply before `conversation_item_added` announces the
        caller's turn, so `catch_up` reads it from the reply's chat context too."""
        item_id = getattr(item, "id", None)
        if item_id is not None:
            if item_id in self._heard_ids:
                return
            self._heard_ids.add(item_id)
        text = getattr(item, "text_content", None) or ""
        if text.strip():
            self.said = [*self.said[-9:], text.strip()]
            if self.message_words is not None:
                self.message_words.append(text.strip())
        self.gate.caller_said(text)
        self._intent = (found, text) if (found := intents.detect(text)) else None

    def catch_up(self, chat_ctx: llm.ChatContext) -> None:
        last_user = next(
            (i for i in reversed(chat_ctx.items) if i.type == "message" and i.role == "user"),
            None,
        )
        if last_user is not None:
            self._hear(last_user)

    async def run_confirmed(self) -> str | None:
        """Before each LLM reply: if the caller has just said yes to a held call's read-back,
        run it now, and return what the LLM must tell the caller. Small models tend to say
        "you're booked" instead of calling the tool again."""
        confirmed = self.gate.take_confirmed()
        if confirmed is None:
            return None
        tool, arguments = confirmed
        outcome = await self._execute(tool, arguments)
        self.gate.ran(tool, arguments, outcome.say)
        if outcome.ok:
            return f"The caller said yes, so {tool} was run. Result: {outcome.say}"
        return f"The caller said yes, but {tool} could not be done. Result: {outcome.say}"


def _describe(spec_name: str) -> str:
    from ringbridge_core.spec import BUILTIN_TOOLS

    return BUILTIN_TOOLS.get(spec_name, spec_name)


class NodeAgent(Agent):
    def __init__(
        self,
        runtime: GraphRuntime,
        node_id: str,
        *,
        first: bool = False,
        chat_ctx: llm.ChatContext | None = None,
    ) -> None:
        super().__init__(
            instructions=runtime.instructions(node_id),
            tools=runtime.tools(node_id),
            id=node_id,
            chat_ctx=chat_ctx,
        )
        self.runtime = runtime
        self.node_id = node_id
        self.first = first

    async def on_enter(self) -> None:
        node = self.runtime.spec.spec.graph.nodes[self.node_id]
        if node.action == "transfer" and node.transfer is not None:
            self.runtime.start_transfer(node.transfer)
        elif not self.first:
            # Carry on after the handoff without waiting for the caller, and without greeting
            # again: this agent has the conversation so far.
            self.session.generate_reply(instructions=CONTINUE)

    async def llm_node(
        self, chat_ctx: llm.ChatContext, tools: list[llm.Tool], model_settings: ModelSettings
    ) -> AsyncIterable[llm.ChatChunk | str | FlushSentinel]:
        """A held call the caller just said yes to runs first; the LLM is told the result."""
        self.runtime.catch_up(chat_ctx)
        say, note = self.runtime.take_intent()
        if note is not None:
            chat_ctx.add_message(role="system", content=note)
        if say is not None and note is None:  # the fixed line is the whole reply
            return _words(say)
        if (result := await self.runtime.run_confirmed()) is not None:
            chat_ctx.add_message(role="system", content=result)
        reply = Agent.default.llm_node(self, chat_ctx, tools, model_settings)
        filtered = self.runtime.claims.filter(reply, self.runtime.steer)
        return filtered if say is None else _words(say + " ", then=filtered)


async def _words(
    text: str, then: AsyncIterable[Any] | None = None
) -> AsyncIterable[llm.ChatChunk | str | FlushSentinel]:
    """A reply said in code, optionally followed by the LLM's."""
    yield text
    if then is not None:
        async for chunk in then:
            yield chunk


class TakeMessageAgent(Agent):
    """After a transfer that didn't connect: say why, then take a message for a call back."""

    def __init__(self, runtime: GraphRuntime, lead: str, *, chat_ctx: llm.ChatContext) -> None:
        super().__init__(
            instructions=runtime.message_instructions(),
            tools=[runtime.save_message_tool()],
            id="take_message",
            chat_ctx=chat_ctx,
        )
        self.runtime = runtime
        self.lead = lead

    async def on_enter(self) -> None:
        self.runtime.message_words = []
        self.session.say(f"{self.lead} {handoff.TAKE_MESSAGE_SAY}", allow_interruptions=False)
