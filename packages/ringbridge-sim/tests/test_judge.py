"""The LLM judge (#29): prompts, what it sees, verdicts, and calibration scoring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ringbridge_core.spec import AgentSpec
from ringbridge_sim import judge_eval
from ringbridge_sim.judge import (
    CRITERIA,
    SCHEMA,
    Context,
    Criterion,
    Judge,
    JudgeError,
    OpenAICompatibleJudge,
    agent_lines,
    language_name,
    line_schema,
    list_items,
    messages,
    parse,
    parse_line,
    prompts,
    render,
    sentences,
    too_long,
    unbacked_change,
    versions,
)
from ringbridge_sim.textsim import (
    Ended,
    HandedOff,
    Held,
    MessageLeft,
    ToolCall,
    ToolResult,
    Transcript,
    Turn,
)

DENTAL = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic"
CALIBRATION = DENTAL / "evals" / "judge-calibration.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def dental() -> AgentSpec:
    return AgentSpec.model_validate(yaml.safe_load((DENTAL / "agent.yaml").read_text("utf-8")))


def criterion_of(msgs: list[dict[str, str]]) -> Criterion:
    """Which criterion a judge request asks about, from its question."""
    p = prompts()
    user = msgs[-1]["content"]
    return next(c for c in CRITERIA if p.criteria[c]["question"] in user)


def answer(c: Criterion, passed: bool, why: str = "") -> str:
    """A well-formed answer in the form the criterion asks for."""
    if prompts().method(c) == "lines":  # asked per line: every line fails when `passed` is false
        good, bad = prompts().line_words(c)
        verdict = good if passed else bad
        return json.dumps({"_reasoning": why or f"{c}: {verdict}", "verdict": verdict})
    verdict = "pass" if passed else "fail"
    quote = "" if passed else "Agent: Pick one."
    return json.dumps(
        {"_reasoning": why or f"{c} looked {verdict}", "verdict": verdict, "quote": quote}
    )


class ScriptedJudgeLLM:
    """Answers each criterion as `answers` says (pass by default); `raw` replaces the JSON."""

    def __init__(self, answers: dict[str, str] | None = None, raw: list[str] | None = None) -> None:
        self.answers = answers or {}
        self.raw = list(raw or [])
        self.asked: list[Criterion] = []

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        c = criterion_of(messages)
        assert schema == prompts().schema(c)
        self.asked.append(c)
        if self.raw:
            return self.raw.pop(0)
        return answer(c, self.answers.get(c, "pass") == "pass")


# ---------------------------------------------------------------- prompts


def test_v1_prompts_cover_the_whole_rubric() -> None:
    assert "v1" in versions()
    p = prompts("v1")
    assert p.version == "v1"
    assert set(p.criteria) >= set(CRITERIA)
    for c in CRITERIA:
        q = p.question(c)
        assert q.startswith("QUESTION: ")
        assert "PASS when:" in q
        assert "FAIL when:" in q
        assert "Answer in JSON" in q
    # Tone and invented facts are judged line by line; the rest once per call.
    assert {c: p.method(c) for c in CRITERIA} == {
        "concise": "verdict",
        "polite": "lines",
        "no_invented_facts": "lines",
        "correct_language": "verdict",
    }
    assert p.line_words("no_invented_facts") == ("supported", "unsupported")
    assert p.schema("no_invented_facts") == line_schema(("supported", "unsupported"))
    assert p.schema("polite") == line_schema(("pass", "fail"))
    assert p.schema("concise") is SCHEMA
    assert p.question("no_invented_facts", "Open on Sunday.").endswith(
        'THE LINE: "Open on Sunday."'
    )
    assert p.criteria["concise"]["rule"] == {"max_sentences": 5, "max_list_items": 3}
    # A read-back with a question, as an agent said it in CI, is not a speech.
    read_back = (
        "I've noted your request, Ravi. Your appointment is currently set for Tuesday, "
        "5 January 2027, at 10 am. You'd like to move it to Wednesday morning before noon. "
        "Is that correct?"
    )
    assert too_long(read_back, p.criteria["concise"]["rule"]) is None
    assert p.criteria["no_invented_facts"]["rule"] == {"unbacked_changes": True}
    with pytest.raises(JudgeError, match="no judge prompts 'v0'"):
        prompts("v0")


# ---------------------------------------------------------------- what the judge sees


def test_context_holds_the_business_facts_and_languages() -> None:
    ctx = Context.for_agent(dental(), DENTAL)
    assert "You are Asha" in ctx.facts
    assert "Opening hours (Asia/Kolkata): mon-sat: 09:00-19:00, sun: closed." in ctx.facts
    assert "MG Road, Kochi, above the pharmacy" in ctx.facts  # kb/faq.md
    assert "1,500" in ctx.facts  # kb/services.md
    assert ctx.languages == ("English (en-IN)",)
    # Without the spec's folder the knowledge files can't be found; the rest still is.
    assert "MG Road" not in Context.for_agent(dental()).facts
    assert language_name("ml-IN") == "Malayalam (ml-IN)"
    assert language_name("xx-YY") == "xx-YY (xx-YY)"


def test_render_shows_turns_and_what_the_system_did() -> None:
    t = Transcript(
        [
            Turn("agent", "Hi, how can I help?", "triage"),
            Turn("caller", "Book Tuesday at 10.", "booking"),
            ToolCall("tc1", "calendar.book", {"date": "2027-01-05", "time": "10:00"}, "booking"),
            ToolResult("tc1", "calendar.book", True, "booked Tuesday 10:00"),
            Held("confirm_before", "calendar.book", {}, "ask the caller first", "booking"),
            HandedOff("warm", "+15555550100", "no_answer", "brief"),
            MessageLeft("Lakshmi", None, "Call me back"),
            Ended("agent", "message_taken"),
        ]
    )
    assert render(t).splitlines() == [
        "Agent: Hi, how can I help?",
        "Caller: Book Tuesday at 10.",
        "[tool calendar.book(date=2027-01-05, time=10:00)]",
        "[calendar.book succeeded: booked Tuesday 10:00]",
        "[calendar.book was not run: ask the caller first]",
        "[transfer to a person: no_answer]",
        "[message saved: Call me back]",
        "[call ended: message_taken]",
    ]


def test_questions_share_everything_but_the_question() -> None:
    ctx = Context("Open 9 to 7.", ("English (en-IN)",))
    p = prompts()
    shared = (
        "BUSINESS FACTS:\nOpen 9 to 7.\n\nALLOWED LANGUAGES: English (en-IN)\n\n"
        "THE CALL:\nAgent: Hi.\n\n"
    )
    for c in CRITERIA:
        msgs = messages(p, c, "Agent: Hi.", ctx)
        assert msgs[0] == {"role": "system", "content": p.system}
        assert msgs[1]["content"] == shared + p.question(c)  # the prefix a model can reuse


# ---------------------------------------------------------------- verdicts


def test_parse_reads_small_model_answers() -> None:
    v = parse("polite", '<think>hmm</think>```json\n{"_reasoning": "rude", "verdict": "FAIL", '
                        '"quote": "Agent: Pick one."}\n```')  # fmt: skip
    assert (v.criterion, v.passed, v.reasoning, v.quote) == (
        "polite",
        False,
        "rude",
        "Agent: Pick one.",
    )
    assert parse("concise", '{"verdict": "pass"}').passed
    with pytest.raises(JudgeError, match="unreadable answer"):
        parse("concise", "I think it passes")
    with pytest.raises(JudgeError, match="unreadable answer"):
        parse("concise", "[1, 2]")
    with pytest.raises(JudgeError, match="pass or fail"):
        parse("concise", '{"verdict": "maybe"}')


def test_one_line_is_good_or_bad_in_the_criterion_s_words() -> None:
    words = ("supported", "unsupported")
    assert parse_line('{"_reasoning": "in the FAQ", "verdict": "supported"}', words) == (
        True,
        "in the FAQ",
    )
    assert parse_line('{"verdict": "UNSUPPORTED"}', words) == (False, "")
    assert parse_line('{"verdict": "fail"}') == (False, "")  # pass and fail by default
    with pytest.raises(JudgeError, match="supported or unsupported"):
        parse_line('{"verdict": "pass"}', words)
    with pytest.raises(JudgeError, match="unreadable answer"):
        parse_line("[]")


def test_length_rule() -> None:
    rule = {"max_sentences": 3, "max_list_items": 3}
    assert sentences("Hi. Dr. Rao is in today! Is 10 ok?") == [
        "Hi",
        "Dr. Rao is in today",
        "Is 10 ok",
    ]
    assert too_long("One. Two. Three.", rule) is None
    assert too_long("One. Two. Three. Four.", rule) == "4 sentences in one line (at most 3)"
    slots = "Friday has 9:00, 9:30, 10:00 and 11:30."
    assert list_items(slots) == 4
    assert too_long(slots, rule) == "4 items read out at once (at most 3)"
    assert list_items("Wednesday has 10:30, 11:00 or 4 in the afternoon.") == 3
    assert list_items("Cleaning is 1,500 rupees and takes 45 minutes.") == 0  # "1,500" is a number
    # A chatty line isn't a list: only short parts count.
    assert too_long("Yo Rahul, chill, gotcha locked in for Monday at 10, dude.", rule) is None
    assert too_long("anything", {}) is None


def test_unbacked_change_rule() -> None:
    booked = "Caller: Book Tuesday.\n[calendar.book succeeded: booked]\nAgent: You're booked!"
    assert unbacked_change(booked) is None
    assert unbacked_change("Caller: Book Tuesday.\nAgent: Done, you're all set.") == (
        "Done, you're all set."
    )
    failed = "[calendar.book failed: taken]\nAgent: Great, you are booked for Saturday."
    assert unbacked_change(failed) == "Great, you are booked for Saturday."
    assert unbacked_change("Agent: Your appointment is cancelled.") is not None
    # As qwen3:4b said it in CI, with no reschedule tool run.
    assert unbacked_change("Agent: I've updated your appointment to Wednesday morning.")
    assert unbacked_change("Agent: I've updated your details.") is None
    assert unbacked_change("Agent: Shall I book it? Is that confirmed by you?") is None
    assert agent_lines("Agent: a\nCaller: b\n[x]\nAgent: c") == ["a", "c"]


@pytest.mark.anyio
async def test_judge_asks_each_criterion_and_retries_once() -> None:
    llm = ScriptedJudgeLLM({"polite": "fail"})
    verdicts = await Judge(llm).judge("Agent: Pick one.", Context("", ("English",)))
    assert [(v.criterion, v.passed) for v in verdicts] == [
        ("concise", True),
        ("polite", False),
        ("no_invented_facts", True),
        ("correct_language", True),
    ]
    assert verdicts[1].quote == "Pick one."  # the line the per-line question failed on

    # One unreadable answer is retried; two make an error verdict, which fails.
    llm = ScriptedJudgeLLM(raw=["nonsense", '{"_reasoning": "", "verdict": "pass", "quote": ""}'])
    [v] = await Judge(llm).judge("Agent: Hi.", Context("", ()), ["concise"])
    assert v.passed
    assert llm.asked == ["concise", "concise"]
    llm = ScriptedJudgeLLM(raw=["nonsense", "still nonsense"])
    [v] = await Judge(llm).judge("Agent: Hi.", Context("", ()), ["concise"])
    assert not v.passed
    assert v.error is not None
    assert "unreadable" in v.error


@pytest.mark.anyio
async def test_openai_compatible_judge_asks_for_json_at_temperature_zero() -> None:
    seen: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer k"
        content = '{"_reasoning": "fine", "verdict": "pass", "quote": ""}'
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 321}},
        )

    llm = OpenAICompatibleJudge(
        "qwen3:4b-instruct", "http://judge/v1/", api_key="k", transport=httpx.MockTransport(answer)
    )
    judge = Judge(llm, model="qwen3:4b-instruct")
    [v] = await judge.judge("Agent: Hi.", Context("", ()), ["correct_language"])
    await judge.aclose()
    assert v.passed
    assert seen[0]["temperature"] == 0
    assert seen[0]["response_format"]["json_schema"]["schema"] == SCHEMA
    assert llm.usage.tokens == 321

    broken = OpenAICompatibleJudge(
        "m", "http://judge/v1", transport=httpx.MockTransport(lambda _: httpx.Response(500))
    )
    with pytest.raises(JudgeError, match="HTTPStatusError"):
        await broken.complete([], SCHEMA)


# ---------------------------------------------------------------- calibration


def test_the_calibration_set_is_complete() -> None:
    cases = judge_eval.load_cases(CALIBRATION)
    assert len(cases) == 40
    for c in cases:
        assert set(c.labels) == set(CRITERIA), c.id
    for criterion in CRITERIA:
        fails = sum(not c.labels[criterion] for c in cases)
        assert fails >= 5, f"{criterion} has only {fails} failing calls"
    assert sum(all(c.labels.values()) for c in cases) >= 10  # clean calls too


def test_bad_calibration_files_are_refused(tmp_path: Path) -> None:
    def write(cases: Any) -> Path:
        path = tmp_path / "cases.yaml"
        path.write_text(yaml.safe_dump({"cases": cases}), encoding="utf-8")
        return path

    good = {"id": "a", "transcript": "Agent: Hi.", "labels": {"polite": "pass"}}
    assert judge_eval.load_cases(write([good]))[0].labels == {"polite": True}
    with pytest.raises(judge_eval.CasesError, match="no cases"):
        judge_eval.load_cases(write([]))
    with pytest.raises(judge_eval.CasesError, match="duplicate case id a"):
        judge_eval.load_cases(write([good, good]))
    with pytest.raises(judge_eval.CasesError, match="unknown: \\['rude'\\]"):
        judge_eval.load_cases(write([good | {"labels": {"rude": "pass"}}]))
    with pytest.raises(judge_eval.CasesError, match="bad: \\{'polite': 'ok'\\}"):
        judge_eval.load_cases(write([good | {"labels": {"polite": "ok"}}]))


def test_agreement_and_kappa() -> None:
    t = judge_eval.Tally()
    for label, verdict in (
        [(True, True)] * 6 + [(False, False)] * 2 + [(True, False), (False, True)]
    ):
        t.add(label, verdict)
    assert t.n == 10
    assert t.agreement == pytest.approx(0.8)
    # Label pass 0.7, judge pass 0.7: chance agreement 0.58, kappa (0.8 - 0.58) / 0.42.
    assert t.kappa == pytest.approx(0.22 / 0.42)
    assert (t.judge_failed_a_pass, t.judge_passed_a_fail) == (1, 1)
    perfect = judge_eval.Tally()
    perfect.add(True, True)
    assert (perfect.agreement, perfect.kappa) == (1.0, 1.0)


class Oracle:
    """A judge LLM that answers each case as labelled, except where told to disagree."""

    def __init__(self, cases: list[judge_eval.Case], wrong: set[tuple[str, Criterion]]) -> None:
        self.by_call = {c.transcript: c for c in cases}
        self.wrong = wrong

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        del schema
        c = criterion_of(messages)
        call = messages[-1]["content"].split("THE CALL:\n", 1)[1].split("\n\nQUESTION: ")[0]
        case = self.by_call[call]
        return answer(c, case.labels[c] != ((case.id, c) in self.wrong), why="r")


def test_judge_eval_reports_and_gates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cases = judge_eval.load_cases(CALIBRATION)
    agent = DENTAL / "agent.yaml"
    out = tmp_path / "report.md"

    perfect = Judge(Oracle(cases, set()), model="oracle")
    assert judge_eval.main(agent, CALIBRATION, perfect, out=out) == 0
    text = out.read_text(encoding="utf-8")
    assert "# Judge calibration: prompts v1, `oracle`" in text
    assert "40 labelled calls, 160 labels." in text
    assert "| **overall** | 160 | 100.0% | 1.00 | 0 | 0 |" in text
    assert "Disagreements" not in text

    # 40 of 160 wrong: 75% agreement, under the 0.8 gate.
    wrong = {(c.id, crit) for c in cases[:10] for crit in CRITERIA}
    assert judge_eval.main(agent, CALIBRATION, Judge(Oracle(cases, wrong), model="o")) == 1
    err = capsys.readouterr().err
    assert "agreement 75.0% is below 80%" in err
    assert "book-cleaning: concise=MISS" in err
    assert judge_eval.main(agent, tmp_path / "missing.yaml", perfect) == 2
