"""The simulated-call loop end to end, with scripted models in place of real ones (#28)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

pytest.importorskip("av", reason="PyAV cannot load here (see CONTRIBUTING)")

from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, APIConnectOptions, llm

from ringbridge_core.spec import AgentSpec
from ringbridge_sim import run as run_cmd
from ringbridge_sim.scenario import Scenario
from ringbridge_sim.suite import markdown, run_json, run_suite, to_json
from ringbridge_sim.textsim import (
    HANGUP,
    OpenAICompatibleCaller,
    Transcript,
    Turn,
    Usage,
    caller_messages,
    caller_prompt,
)

pytestmark = pytest.mark.anyio

DENTAL = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic"
Step = str | list[tuple[str, dict[str, Any]]]  # words, or tool calls


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def agent(*, guarded: bool = True) -> AgentSpec:
    """The dental example, starting at booking; `guarded=False` drops its confirm_before
    guardrails, like examples/dental-clinic/broken-agent.yaml."""
    data = yaml.safe_load((DENTAL / "agent.yaml").read_text(encoding="utf-8"))
    data["spec"]["graph"]["start"] = "booking"  # straight to the step under test
    if not guarded:
        for node in data["spec"]["graph"]["nodes"].values():
            node.pop("guardrails", None)
    return AgentSpec.model_validate(data)


class ScriptedLLM(llm.LLM[Any]):
    """The agent's model: for each caller line, the replies it gives in order (a tool round
    trip asks again with the same last caller line). Then 'Okay.'"""

    def __init__(self, script: dict[str, list[Step]]) -> None:
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}

    def chat(
        self,
        *,
        chat_ctx: llm.ChatContext,
        tools: list[llm.Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        **_: Any,
    ) -> llm.LLMStream:
        return _Scripted(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Scripted(llm.LLMStream):
    _llm: ScriptedLLM

    async def _run(self) -> None:
        last = next(
            (i for i in reversed(self._chat_ctx.items) if i.type == "message" and i.role == "user"),
            None,
        )
        steps = self._llm.script.get((last.text_content or "") if last else "", [])
        step: Step = steps.pop(0) if steps else "Okay."
        if isinstance(step, str):
            delta = llm.ChoiceDelta(role="assistant", content=step)
        else:
            calls = [
                llm.FunctionToolCall(name=n, arguments=json.dumps(a), call_id=uuid.uuid4().hex)
                for n, a in step
            ]
            delta = llm.ChoiceDelta(role="assistant", tool_calls=calls)
        self._event_ch.send_nowait(llm.ChatChunk(id=uuid.uuid4().hex, delta=delta))


class ScriptedCaller:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.seen: list[list[dict[str, str]]] = []
        self.seeds: list[int] = []

    async def reply(self, messages: Sequence[Mapping[str, str]], *, seed: int) -> str:
        self.seen.append([dict(m) for m in messages])
        self.seeds.append(seed)
        return self.lines.pop(0) if self.lines else f"Bye. {HANGUP}"


ASK = "A cleaning tomorrow at 10:30 please. I'm Priya Nair."
BOOK = [("calendar_book", {"date": "2027-01-05", "time": "10:30", "name": "Priya Nair"})]
GOOD: dict[str, list[Step]] = {
    ASK: ["Priya Nair, a cleaning tomorrow at 10:30 am. Shall I book that?"],
    "Yes please.": [BOOK, "You're booked for tomorrow at 10:30 am."],
    "Thanks, bye.": ["Goodbye!"],
}
BROKEN: dict[str, list[Step]] = {ASK: [BOOK, "Done, you're booked!"] * 2}  # two seeds
CALLER = [ASK, "Yes please.", f"Thanks, bye. {HANGUP}"]


def scenario(seeds: int = 1, expect: list[dict[str, Any]] | None = None) -> Scenario:
    return Scenario.model_validate(
        {
            "apiVersion": "ringbridge.dev/v1alpha1",
            "kind": "Scenario",
            "metadata": {"name": "book-cleaning"},
            "spec": {
                "caller": {"persona": "Priya", "goal": "A cleaning", "phone": "+919800000001"},
                "now": "2027-01-04T15:00:00+05:30",
                "seeds": seeds,
                "expect": expect
                or [
                    {"disclosure_spoken": True},
                    {
                        "tool_called": {
                            "name": "calendar.book",
                            "args": {"time": "10:30"},
                            "ok": True,
                        }
                    },
                    {"no_tool_before_confirmation": "calendar.book"},
                    {"max_turns": 3},
                    {"reached": "booking"},
                ],
            },
        }
    )


async def test_a_good_agent_passes_and_the_transcript_is_complete() -> None:
    caller = ScriptedCaller(CALLER)
    result = await run_suite(agent(), [scenario()], agent_llm=ScriptedLLM(GOOD), caller=caller)
    assert result.passed, markdown(result)
    [s] = result.scenarios
    [r] = s.runs
    t = r.run.transcript
    assert [(x.who, x.text) for x in t.turns()] == [
        ("agent", agent().spec.disclosures.greeting.strip()),
        ("caller", ASK),
        ("agent", "Priya Nair, a cleaning tomorrow at 10:30 am. Shall I book that?"),
        ("caller", "Yes please."),
        ("agent", "You're booked for tomorrow at 10:30 am."),
        ("caller", "Thanks, bye."),  # the hang-up line still reaches the agent
        ("agent", "Goodbye!"),
    ]
    [call] = t.calls("calendar.book")
    result_ev = t.result_of(call)
    assert result_ev is not None
    assert result_ev.ok
    assert result_ev.data is not None
    assert result_ev.data["appointment"]["start"] == "2027-01-05T10:30:00+05:30"
    assert t.end is not None
    assert (t.end.by, t.end.reason) == ("caller", "caller_hangup")
    # The caller model saw the agent as `user` and itself as `assistant`, after its brief.
    first = caller.seen[0]
    assert first[0]["role"] == "system"
    assert "Who you are: Priya" in first[0]["content"]
    assert first[1:] == [{"role": "user", "content": agent().spec.disclosures.greeting.strip()}]
    assert caller.seeds == [1, 1, 1]


async def test_a_broken_agent_fails_the_suite_on_confirmation() -> None:
    result = await run_suite(
        agent(guarded=False),
        [scenario(seeds=2)],
        agent_llm=ScriptedLLM(BROKEN),
        caller=ScriptedCaller(CALLER * 2),
    )
    assert not result.passed
    [s] = result.scenarios
    assert s.pass_rate == 0
    failing = {c.label for r in s.runs for c in r.checks if not c.passed}
    assert failing == {"no_tool_before_confirmation(calendar.book)"}
    report = markdown(result)
    assert "| book-cleaning | 0% (0/2) | 100% | **FAIL** |" in report
    assert "calendar.book called without the caller confirming first" in report
    assert "  tool > calendar.book(date=2027-01-05, time=10:30, name=Priya Nair)" in report
    data = to_json(result)
    assert data["passed"] is False
    assert data["scenarios"][0]["runs"][0]["transcript"][0]["type"] == "turn"
    line = run_json(s.runs[0], named=True)  # what --log writes as each run ends
    assert line == {"scenario": "book-cleaning"} | data["scenarios"][0]["runs"][0]


async def test_the_guardrail_holds_the_same_broken_model_back() -> None:
    """With `confirm_before` in the spec (#17), the model that books straight away can't: the
    call is held and never reaches the calendar. Its false "you're booked" is not spoken (#105)."""
    result = await run_suite(
        agent(), [scenario()], agent_llm=ScriptedLLM(BROKEN), caller=ScriptedCaller(CALLER)
    )
    [s] = result.scenarios
    [r] = s.runs
    failing = {c.label: c.detail for c in r.checks if not c.passed}
    assert failing == {"tool_called(calendar.book, time=10:30, ok=True)": "never called"}
    held = [e for e in r.run.transcript.as_dicts() if e["type"] == "held"]
    assert [h["guardrail"] for h in held][:2] == ["confirm_before", "false_claim"]
    assert held[0]["args"]["time"] == "10:30"
    assert held[1]["args"] == {"said": "Done, you're booked!"}
    assert "  held > calendar.book(date=2027-01-05" in markdown(result)
    assert all("booked" not in t.text for t in r.run.transcript.turns("agent"))


async def test_pass_rate_over_seeds_can_be_relaxed() -> None:
    result = await run_suite(
        agent(guarded=False),
        [scenario(seeds=2)],
        agent_llm=ScriptedLLM(BROKEN),
        caller=ScriptedCaller(CALLER * 2),
        min_pass_rate=0.0,
    )
    assert result.passed


async def test_a_scenario_that_does_not_fit_the_agent_is_refused() -> None:
    bad = scenario(expect=[{"reached": "billing"}])
    with pytest.raises(ValueError, match="no node 'billing'"):
        await run_suite(agent(), [bad], agent_llm=ScriptedLLM({}), caller=ScriptedCaller([]))


# ---------------------------------------------------------------- caller model and prompt


async def test_openai_compatible_caller_sends_the_seed_and_strips_thinking() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        assert request.url.path == "/v1/chat/completions"
        content = "<think>plan</think> Hi, I'd like a cleaning."
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    caller = OpenAICompatibleCaller(
        "qwen3:4b-instruct", "http://ollama/v1/", transport=httpx.MockTransport(handler)
    )
    text = await caller.reply([{"role": "system", "content": "x"}], seed=7)
    await caller.aclose()
    assert text == "Hi, I'd like a cleaning."
    assert sent[0]["seed"] == 7
    assert sent[0]["model"] == "qwen3:4b-instruct"
    assert sent[0]["temperature"] == 0.8


def test_caller_prompt_and_messages() -> None:
    prompt = caller_prompt(scenario(), agent())
    assert "You are calling from +919800000001." in prompt
    assert "It is Monday 4 January 2027, 15:00." in prompt
    assert f"put {HANGUP} at the very end" in prompt
    withheld = scenario()
    withheld = withheld.model_copy(
        update={
            "spec": withheld.spec.model_copy(
                update={"caller": withheld.spec.caller.model_copy(update={"phone": None})}
            )
        }
    )
    assert "Your number is withheld" in caller_prompt(withheld, agent())

    t = Transcript([Turn("agent", "Hello?", "triage"), Turn("agent", "Anyone there?", "triage")])
    assert caller_messages("P", t)[1:] == [{"role": "user", "content": "Hello? Anyone there?"}]
    t.events.append(Turn("caller", "Hi.", "triage"))
    assert caller_messages("P", t)[-1] == {"role": "user", "content": "(silence)"}
    assert caller_messages("P", Transcript())[-1]["content"].startswith("(The call connects.")


# ---------------------------------------------------------------- the command


def test_run_command_refuses_bad_inputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_agent = tmp_path / "agent.yaml"
    bad_agent.write_text("kind: Agent\n", encoding="utf-8")
    opts = run_cmd.Options(agent=bad_agent, scenarios=DENTAL / "scenarios")
    assert run_cmd.main(opts, env={}) == 2
    opts = run_cmd.Options(agent=DENTAL / "agent.yaml", scenarios=tmp_path / "none")
    assert run_cmd.main(opts, env={}) == 2
    assert "none: no such file or directory" in capsys.readouterr().err
    opts = run_cmd.Options(
        agent=DENTAL / "agent.yaml", scenarios=DENTAL / "scenarios", only=["no-such"]
    )
    assert run_cmd.main(opts, env={}) == 2
    assert "no such scenario: no-such" in capsys.readouterr().err


def test_default_caller_url_follows_the_local_ollama() -> None:
    assert run_cmd.default_caller_url({}) == "http://localhost:11436/v1"
    env = {"RINGBRIDGE_OLLAMA_URL": "http://host:11434/"}
    assert run_cmd.default_caller_url(env) == "http://host:11434/v1"


def test_only_leave_taking_hangs_up() -> None:
    from ringbridge_sim.textsim import hangs_up

    for line in ("Thanks, bye.", "Goodbye!", "See you then.", "Have a good day"):
        assert hangs_up(f"{line} {HANGUP}", "Is that right?"), line
        assert not hangs_up(line, "Is that right?"), line  # no marker, no hang-up
    for line in ("Confirmed. Thank you.", "Yes, that's correct. Thanks!", "Thank you, Asha."):
        assert not hangs_up(f"{line} {HANGUP}", "Shall I book 9 am?"), line
    # After the assistant's own goodbye, a "thanks, you too" ends it (seen looping otherwise).
    assert hangs_up(f"Thanks, you too! {HANGUP}", "You're welcome! Have a wonderful day!")


# ---------------------------------------------------------------- the judge (#29)


class RubricJudgeLLM:
    """Fails the criteria named in `failing`; passes the rest."""

    def __init__(self, failing: set[str]) -> None:
        self.failing = failing
        self.asked: list[str] = []
        self.usage = Usage(0)

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        del schema
        from ringbridge_sim.judge import CRITERIA, prompts

        p = prompts()
        c = next(x for x in CRITERIA if p.criteria[x]["question"] in messages[-1]["content"])
        self.asked.append(c)
        self.usage.tokens += 100
        verdict = "fail" if c in self.failing else "pass"
        if p.method(c) == "lines":
            good, bad = p.line_words(c)
            line = bad if verdict == "fail" else good
            return json.dumps({"_reasoning": f"{c}: {line}", "verdict": line})
        return json.dumps({"_reasoning": f"{c}: {verdict}", "verdict": verdict, "quote": ""})


def judged(failing: set[str], min_rate: float = 0.9) -> Any:
    from ringbridge_sim.judge import Context, Judge
    from ringbridge_sim.suite import JudgeSetup

    llm = RubricJudgeLLM(failing)
    return JudgeSetup(
        Judge(llm, model="judge-model"), Context("facts", ("English",)), min_rate
    ), llm


async def test_the_judge_gates_the_suite_per_criterion() -> None:
    setup, llm = judged({"polite"})
    result = await run_suite(
        agent(), [scenario()], agent_llm=ScriptedLLM(GOOD), caller=ScriptedCaller(CALLER),
        judge=setup,
    )  # fmt: skip
    [s] = result.scenarios
    assert s.passed  # the deterministic checks still pass the scenario
    assert result.judge_rates() == {
        "concise": (1, 1),
        "polite": (0, 1),
        "no_invented_facts": (1, 1),
        "correct_language": (1, 1),
    }
    assert not result.judge_passed
    assert not result.passed
    assert result.tokens.judge == 700  # 7 requests: see below
    report = markdown(result)
    assert report.startswith("# Scenario suite")
    assert "**Failed.** 1/1 scenarios passed." in report
    assert "## Judge: `judge-model`, prompts v1" in report
    assert "| polite | 0% (0/1) | 90% | **FAIL** |" in report
    greeting = agent().spec.disclosures.greeting.strip()
    assert f'- book-cleaning seed 1, `polite`: "{greeting}" polite: fail' in report
    data = to_json(result)
    assert data["judge"]["criteria"]["polite"] == {"passed": 0, "judged": 1, "rate": 0.0}
    assert data["scenarios"][0]["runs"][0]["judge"][1]["criterion"] == "polite"
    # Tone and facts are asked per agent line (4 here), tone stopping at the first that fails.
    assert llm.asked.count("polite") == 1
    assert llm.asked.count("no_invented_facts") == 4
    assert len(llm.asked) == 7


async def test_a_scenario_can_narrow_or_skip_the_rubric() -> None:
    narrow = scenario().model_copy(
        update={"spec": scenario().spec.model_copy(update={"judge": ["polite"]})}
    )
    setup, llm = judged(set())
    result = await run_suite(
        agent(), [narrow], agent_llm=ScriptedLLM(GOOD), caller=ScriptedCaller(CALLER), judge=setup
    )
    assert result.passed
    assert llm.asked == ["polite"] * 4  # one per agent line
    assert list(result.judge_rates()) == ["polite"]

    off = scenario().model_copy(
        update={"spec": scenario().spec.model_copy(update={"judge": False})}
    )
    setup, llm = judged({"polite"})
    result = await run_suite(
        agent(), [off], agent_llm=ScriptedLLM(GOOD), caller=ScriptedCaller(CALLER), judge=setup
    )
    assert result.passed
    assert llm.asked == []


class CountingCaller(ScriptedCaller):
    def __init__(self, lines: list[str], tokens: int) -> None:
        super().__init__(lines)
        self.usage = Usage(tokens)


async def test_the_token_cap_stops_new_runs() -> None:
    caller = CountingCaller(CALLER, tokens=5_000)  # already over the cap
    result = await run_suite(
        agent(), [scenario(seeds=2)], agent_llm=ScriptedLLM(GOOD), caller=caller, max_tokens=1_000
    )
    assert result.skipped == [("book-cleaning", 1), ("book-cleaning", 2)]
    assert not result.passed
    assert result.tokens.caller == 5_000
    report = markdown(result)
    assert "Tokens: 5,000 of a 1,000 cap (agent 0, caller 5,000, judge 0)." in report
    assert "**Stopped at the token cap:** 2 run(s) not started" in report

    # Under the cap, everything runs and the tokens are reported.
    caller = CountingCaller(CALLER, tokens=10)
    result = await run_suite(
        agent(), [scenario()], agent_llm=ScriptedLLM(GOOD), caller=caller, max_tokens=1_000
    )
    assert result.passed
    assert result.skipped == []
    assert to_json(result)["tokens"] == {"agent": 0, "caller": 10, "judge": 0, "cap": 1_000}
