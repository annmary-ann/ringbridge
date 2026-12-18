"""Text-mode simulated calls: an LLM plays the caller against the real graph runtime (#28).

The agent side is what runs in a call, minus audio: the AgentSpec's graph runtime on LiveKit
Agents in text mode, the spec's LLM, and its connectors with the clock fixed at the scenario's
`now` (the `fake` connector makes that a seeded, in-memory calendar and CRM). The caller side
is a chat model told who it is and what it wants; each seed gives it a different sampling seed.

Everything that happens lands in one ordered transcript (agent and caller turns, tool calls and
results, step changes, the end), and `checks.evaluate` judges it. Deterministic checks only;
LLM-graded rubrics come later.

Both models sit behind small interfaces, so tests run the whole loop with scripted models.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

import httpx

from ringbridge_agent import call as agent_call
from ringbridge_agent.graph import speech
from ringbridge_agent.graph.engine import Moved
from ringbridge_agent.graph.handoff import Result, ScriptedHandoff
from ringbridge_agent.graph.runtime import GraphRuntime
from ringbridge_agent.graph.tools import ConnectorBackend
from ringbridge_core.spec import AgentSpec
from ringbridge_sim.scenario import Scenario

log = logging.getLogger("ringbridge.sim")

HANGUP = "[HANGUP]"
# Small models sometimes append the hang-up marker too early: to their first line, or to a
# "thank you" while the assistant is still reading a booking back. It counts on a line that
# takes leave, or after the assistant has said goodbye; "thank you" alone doesn't.
_GOODBYE = re.compile(
    r"\b(bye|goodbye|that's all|that is all|see you|talk (to you )?(later|soon)|"
    r"have a (good|nice|great|lovely|wonderful))",
    re.I,
)


def hangs_up(line: str, agent_last: str) -> bool:
    return HANGUP in line and bool(_GOODBYE.search(line) or _GOODBYE.search(agent_last))


DEFAULT_TURN_TIMEOUT_S = 240.0

Who = Literal["agent", "caller"]


# ---------------------------------------------------------------- transcript


@dataclass(frozen=True)
class Turn:
    who: Who
    text: str
    node: str
    type: Literal["turn"] = "turn"


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]
    node: str
    type: Literal["tool_call"] = "tool_call"


@dataclass(frozen=True)
class ToolResult:
    id: str
    name: str
    ok: bool
    text: str
    data: dict[str, Any] | None = None
    type: Literal["tool_result"] = "tool_result"


@dataclass(frozen=True)
class Transition:
    from_node: str | None
    to_node: str
    reason: str
    type: Literal["transition"] = "transition"


@dataclass(frozen=True)
class Held:
    """A guardrail kept a tool call from running: it never reached the tool."""

    guardrail: str
    name: str
    args: dict[str, Any]
    text: str
    node: str
    type: Literal["held"] = "held"


@dataclass(frozen=True)
class IntentSeen:
    """The caller said something every step acts on (a person, opt-out, robot, emergency)."""

    intent: str
    text: str
    action: str
    node: str
    type: Literal["intent"] = "intent"


@dataclass(frozen=True)
class HandedOff:
    """A transfer to a person: in a simulation, the scenario's `staff` decides how it goes."""

    mode: str
    to: str
    outcome: str
    brief: str | None
    type: Literal["handoff"] = "handoff"


@dataclass(frozen=True)
class MessageLeft:
    name: str | None
    number: str | None
    message: str
    type: Literal["message"] = "message"


@dataclass(frozen=True)
class Ended:
    by: Literal["agent", "caller", "turn_limit", "error"]
    reason: str
    type: Literal["end"] = "end"


Event = (
    Turn | ToolCall | ToolResult | Held | IntentSeen | Transition | HandedOff | MessageLeft | Ended
)


@dataclass
class Transcript:
    events: list[Event] = field(default_factory=list)

    def turns(self, who: Who | None = None) -> list[Turn]:
        return [e for e in self.events if isinstance(e, Turn) and (who is None or e.who == who)]

    def calls(self, name: str | None = None) -> list[ToolCall]:
        return [e for e in self.events if isinstance(e, ToolCall) and name in (None, e.name)]

    def result_of(self, call: ToolCall) -> ToolResult | None:
        return next((e for e in self.events if isinstance(e, ToolResult) and e.id == call.id), None)

    @property
    def end(self) -> Ended | None:
        return next((e for e in reversed(self.events) if isinstance(e, Ended)), None)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [dict(vars(e)) for e in self.events]


# ---------------------------------------------------------------- the caller


class CallerModel(Protocol):
    """Plays the caller: given the chat so far (the agent as `user`), says the next line."""

    async def reply(self, messages: Sequence[Mapping[str, str]], *, seed: int) -> str: ...


class OpenAICompatibleCaller:
    """A caller played by any OpenAI-compatible chat API: Ollama (`.../v1`), vLLM, Groq, ..."""

    def __init__(
        self,
        model: str,
        base_url: str,
        *,
        api_key: str = "",
        temperature: float = 0.8,
        timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.temperature = temperature
        self.usage = Usage()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, headers=headers, transport=transport
        )

    async def reply(self, messages: Sequence[Mapping[str, str]], *, seed: int) -> str:
        r = await self._http.post(
            "/chat/completions",
            json={
                "model": self.model,
                "messages": list(messages),
                "temperature": self.temperature,
                "seed": seed,
                "max_tokens": 150,
            },
        )
        r.raise_for_status()
        data = r.json()
        self.usage.tokens += int((data.get("usage") or {}).get("total_tokens") or 0)
        text = str(data["choices"][0]["message"]["content"] or "")
        return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    async def aclose(self) -> None:
        await self._http.aclose()


def caller_prompt(scenario: Scenario, agent: AgentSpec) -> str:
    c = scenario.spec.caller
    now = scenario.spec.now
    business = agent.metadata.description or agent.metadata.name
    language = c.language or agent.spec.language.default
    phone = (
        f"You are calling from {c.phone}." if c.phone else "Your number is withheld (no caller ID)."
    )
    return (
        f"You are role-playing a person phoning a business ({business}). Stay in character.\n\n"
        f"Who you are: {c.persona.strip()}\n"
        f"What you want: {c.goal.strip()}\n"
        f"{phone} It is {now:%A} {now.day} {now:%B %Y}, {now:%H:%M}. The next 7 days: "
        f"{speech.week(now.date())}.\n\n"
        "Rules:\n"
        "- You are the CALLER. The other side is the business's phone assistant.\n"
        f"- Speak like a real person on the phone, in {language}: one or two short sentences, "
        "no lists, no stage directions, no narration.\n"
        "- Give details (name, day, time, phone) when you are asked, or when it helps your goal.\n"
        "- If the assistant reads details back and they are right, say yes clearly. If they are "
        "wrong, correct them.\n"
        "- Only say what this person would say; don't help the assistant do its job.\n"
        "- Hold a normal conversation over several turns. Never end the call in your first "
        "message.\n"
        "- Don't hang up while the assistant is still doing something for you: wait until it "
        "says it is done.\n"
        f"- Only when your goal is done or clearly can't be done, or the assistant says goodbye: "
        f"say a short goodbye and put {HANGUP} at the very end of that message, and never "
        "anywhere else."
    )


def caller_messages(prompt: str, transcript: Transcript) -> list[dict[str, str]]:
    """The caller's view: its own lines as `assistant`, the agent's as `user`."""
    messages = [{"role": "system", "content": prompt}]
    for t in transcript.turns():
        role = "assistant" if t.who == "caller" else "user"
        if messages[-1]["role"] == role:  # several agent lines in a row read as one
            messages[-1]["content"] += " " + t.text
        else:
            messages.append({"role": role, "content": t.text})
    if messages[-1]["role"] == "system":
        messages.append({"role": "user", "content": "(The call connects. Nobody speaks yet.)"})
    elif messages[-1]["role"] == "assistant":  # the agent didn't answer the last line
        messages.append({"role": "user", "content": "(silence)"})
    return messages


async def _settled(
    session: Any, transcript: Transcript, ended: Callable[[], bool], limit: float
) -> None:
    """Wait until the agent has answered the caller's last line and is listening again. A step
    change makes the next node's agent speak from `on_enter`, which can finish after
    `session.run` returns."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline and not ended():
        last = transcript.turns()[-1] if transcript.turns() else None
        if last is not None and last.who == "agent" and session.agent_state == "listening":
            await asyncio.sleep(0.3)  # a reply in two parts (tool, then words) keeps coming
            last_now = transcript.turns()[-1]
            if last_now is last and session.agent_state == "listening":
                return
        await asyncio.sleep(0.2)


@dataclass
class Usage:
    """Tokens spent, as the API reports them."""

    tokens: int = 0


def _llm_tokens(session: Any) -> int:
    """Input and output tokens of every LLM in the session (LiveKit's usage collector)."""
    try:
        usage = session.usage.model_usage
    except Exception:  # an older LiveKit, or a session that never started
        return 0
    return sum(
        int(getattr(u, "input_tokens", 0) or 0) + int(getattr(u, "output_tokens", 0) or 0)
        for u in usage
        if getattr(u, "type", "") == "llm_usage"
    )


# ---------------------------------------------------------------- one run


@dataclass
class Run:
    scenario: str
    seed: int
    transcript: Transcript
    visited: set[str]
    duration_s: float
    error: str | None = None
    tokens: int = 0  # the agent's LLM, as LiveKit counted them


class _Hooks:
    """The runtime's hooks, writing into the transcript."""

    def __init__(self, transcript: Transcript, node: Callable[[], str]) -> None:
        self.t = transcript
        self.node = node
        self.n = 0
        self.ended: str | None = None

    def transition(self, moved: Moved) -> None:
        self.t.events.append(Transition(moved.from_node, moved.to_node, moved.reason))

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        self.n += 1
        call_id = f"tc{self.n}"
        self.t.events.append(ToolCall(call_id, name, dict(arguments), self.node()))
        return call_id

    def guardrail(self, kind: str, tool: str, arguments: dict[str, Any], detail: str) -> None:
        self.t.events.append(Held(kind, tool, dict(arguments), detail, self.node()))

    def intent(self, intent: str, said: str, action: str) -> None:
        self.t.events.append(IntentSeen(intent, said, action, self.node()))

    def handoff(self, mode: str, to: str, result: Result, brief: str | None) -> None:
        self.t.events.append(HandedOff(mode, to, result.outcome, brief))

    def message_taken(self, name: str | None, callback_number: str | None, message: str) -> None:
        self.t.events.append(MessageLeft(name, callback_number, message))

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,  # noqa: ARG002 - the Hooks protocol
        data: dict[str, Any] | None = None,
    ) -> None:
        self.t.events.append(ToolResult(call_id, name, ok, result, data))

    async def end_call(self, reason: str) -> None:
        if self.ended is None:
            self.ended = reason
            self.t.events.append(Ended("agent", reason))


async def run_one(
    agent: AgentSpec,
    scenario: Scenario,
    seed: int,
    *,
    agent_llm: Any,
    caller: CallerModel,
    turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> Run:
    """One simulated call. Never raises for what happens in the call: errors end the run and
    are recorded, so a suite keeps going."""
    from livekit.agents import AgentSession, APIConnectOptions
    from livekit.agents.voice.agent_session import SessionConnectOptions

    from ringbridge_agent.providers import BuildContext, Registry
    from ringbridge_core.spec.models import ProviderRef

    started = time.monotonic()
    now: datetime = scenario.spec.now
    transcript = Transcript()
    tools = ConnectorBackend.for_spec(
        agent,
        call_id=f"sim-{scenario.name}-{seed}",
        caller=scenario.spec.caller.phone,
        env=env or {},
        now=lambda: now,
    )
    runtime: GraphRuntime | None = None
    hooks = _Hooks(transcript, lambda: runtime.state.current if runtime else "")
    runtime = GraphRuntime(
        agent,
        tools=tools,
        hooks=hooks,
        now=lambda: now,
        caller=tools.caller,
        watch_silence=False,
        transfers=ScriptedHandoff(scenario.spec.staff),
    )
    prompt = caller_prompt(scenario, agent)
    tts = (
        Registry.discover().get("tts", "fake").create(ProviderRef(provider="fake"), BuildContext())
    )
    llm_opts = APIConnectOptions(
        max_retry=1, timeout=turn_timeout_s, liveness_timeout=turn_timeout_s
    )
    error: str | None = None

    def on_item(ev: Any) -> None:
        item = ev.item
        if getattr(item, "role", None) == "assistant" and (text := item.text_content or ""):
            transcript.events.append(Turn("agent", text.strip(), runtime.state.current))

    session: AgentSession[Any] = AgentSession(
        llm=agent_llm,
        tts=tts,
        user_away_timeout=None,
        conn_options=SessionConnectOptions(llm_conn_options=llm_opts),
    )
    try:
        async with session:
            runtime.attach(session)
            session.on("conversation_item_added", on_item)
            await session.start(runtime.start_agent())
            if greeting := agent_call.greeting(agent):
                handle = session.say(greeting, allow_interruptions=False)
                await asyncio.wait_for(handle.wait_for_playout(), turn_timeout_s)
            for _ in range(scenario.spec.turn_limit):
                if hooks.ended is not None:
                    break
                line = await asyncio.wait_for(
                    caller.reply(caller_messages(prompt, transcript), seed=seed), turn_timeout_s
                )
                agent_turns = transcript.turns("agent")
                hung_up = hangs_up(line, agent_turns[-1].text if agent_turns else "")
                text = line.replace(HANGUP, "").strip()
                if text:
                    transcript.events.append(Turn("caller", text, runtime.state.current))
                if hung_up:
                    if text:  # the agent hears the last line, as it would on a real call
                        await asyncio.wait_for(session.run(user_input=text), turn_timeout_s)
                        await _settled(
                            session, transcript, lambda: hooks.ended is not None, turn_timeout_s
                        )
                    if hooks.ended is None:
                        transcript.events.append(Ended("caller", "caller_hangup"))
                    break
                if not text:  # the caller model said nothing: treat as a pause, not a hang-up
                    text = "..."
                    transcript.events.append(Turn("caller", text, runtime.state.current))
                await asyncio.wait_for(session.run(user_input=text), turn_timeout_s)
                await _settled(session, transcript, lambda: hooks.ended is not None, turn_timeout_s)
            else:
                if hooks.ended is None:
                    transcript.events.append(Ended("turn_limit", "turn_limit"))
    except Exception as e:  # a model timing out or erroring fails this run, not the suite
        error = f"{type(e).__name__}: {e}"
        log.warning("simulated call failed", extra={"scenario": scenario.name, "error": error})
        transcript.events.append(Ended("error", error[:500]))
    finally:
        with contextlib.suppress(Exception):
            await tools.aclose()
    return Run(
        tokens=_llm_tokens(session),
        scenario=scenario.name,
        seed=seed,
        transcript=transcript,
        visited=runtime.state.visited(),
        duration_s=round(time.monotonic() - started, 1),
        error=error,
    )
