"""Node-level silence timeouts. No LiveKit: the watch is plain asyncio."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from ringbridge_agent.graph.engine import GraphState
from ringbridge_agent.graph.silence import DEFAULT_SILENCE_S, SilenceWatch
from ringbridge_core.spec import AgentSpec

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Log:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def reprompt(self) -> None:
        self.events.append("still there?")

    async def give_up(self) -> None:
        self.events.append("goodbye")


async def settle(seconds: float = 0.08) -> None:
    await asyncio.sleep(seconds)


@pytest.mark.anyio
async def test_reprompt_then_give_up() -> None:
    log = Log()
    w = SilenceWatch(lambda: 0.02, log.reprompt, log.give_up)
    w.agent_listening()
    await settle()
    assert log.events == ["still there?"]
    w.agent_listening()  # the agent asked; it listens again and still hears nothing
    await settle()
    assert log.events == ["still there?", "goodbye"]
    assert w.stopped
    w.agent_listening()  # after giving up, nothing more happens
    await settle()
    assert log.events == ["still there?", "goodbye"]


@pytest.mark.anyio
async def test_caller_speech_resets_the_count() -> None:
    log = Log()
    w = SilenceWatch(lambda: 0.02, log.reprompt, log.give_up)
    w.agent_listening()
    await settle()
    w.caller_spoke()  # they answered the reprompt
    assert not w.reprompted
    w.agent_listening()
    await settle()
    assert log.events == ["still there?", "still there?"]  # a fresh reprompt, not a goodbye


@pytest.mark.anyio
async def test_speaking_before_the_timeout_cancels_it() -> None:
    log = Log()
    w = SilenceWatch(lambda: 0.05, log.reprompt, log.give_up)
    w.agent_listening()
    await asyncio.sleep(0.01)
    w.caller_spoke()
    await settle(0.1)
    assert log.events == []


@pytest.mark.anyio
async def test_stop_cancels_a_pending_timer() -> None:
    log = Log()
    w = SilenceWatch(lambda: 0.02, log.reprompt, log.give_up)
    w.agent_listening()
    w.stop()
    await settle()
    assert log.events == []


def test_timeout_comes_from_the_current_node() -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["spec"]["graph"]["nodes"]["booking"]["silence_timeout_s"] = 8
    state = GraphState(AgentSpec.model_validate(data).spec.graph)

    def timeout() -> float:  # mirrors GraphRuntime.silence_timeout_s
        return state.node.silence_timeout_s or DEFAULT_SILENCE_S

    assert timeout() == DEFAULT_SILENCE_S
    state.move("booking")
    assert timeout() == 8


@pytest.mark.anyio
async def test_caller_talking_over_the_goodbye_does_not_cancel_the_hang_up() -> None:
    """Found in a real call: the caller kept talking while the agent said goodbye, which
    cancelled the timer task in the middle of its goodbye, so the call never hung up."""
    ended: list[str] = []
    w: SilenceWatch

    async def give_up() -> None:
        w.caller_spoke()  # the caller talks while the goodbye plays
        await asyncio.sleep(0.02)
        ended.append("hung up")

    async def reprompt() -> None:
        pass

    w = SilenceWatch(lambda: 0.01, reprompt, give_up)
    w.agent_listening()
    await settle(0.05)  # first silence: reprompt
    w.agent_listening()
    await settle(0.1)  # second silence: goodbye, talked over, and still hangs up
    assert ended == ["hung up"]
