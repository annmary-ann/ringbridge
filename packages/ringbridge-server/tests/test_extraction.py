"""Extraction pieces that need no database: schema, validation, the LLM client, the eval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import OutcomeField
from ringbridge_server import extraction, extraction_eval
from ringbridge_server.extraction import ExtractionError, OpenAICompatibleLLM

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[3]
DENTAL = ROOT / "examples" / "dental-clinic"


def _spec(**llm: Any) -> AgentSpec:
    data = yaml.safe_load((DENTAL / "agent.yaml").read_text(encoding="utf-8"))
    if llm:
        data["spec"]["voice"]["llm"] = llm
    return AgentSpec.model_validate(data)


FIELDS = _spec().spec.post_call.extract


def test_the_schema_asks_for_every_field_and_allows_null() -> None:
    schema = extraction.schema_for(FIELDS)
    assert schema["required"][0] == "_reasoning"  # written first, then dropped
    assert sorted(schema["required"][1:]) == ["existing_patient", "outcome", "summary", "urgent"]
    assert schema["properties"]["urgent"]["type"] == ["boolean", "null"]
    assert None in schema["properties"]["outcome"]["enum"]
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ({"n": True}, "n: must be a number"),
        ({"n": "3"}, "n: must be a number"),
        ({"b": 1}, "b: must be true or false"),
        ({"s": 5}, "s: must be text"),
    ],
)
def test_validation_names_each_wrong_type(value: dict[str, Any], problem: str) -> None:
    fields = {
        "n": OutcomeField(type="number"),
        "b": OutcomeField(type="boolean"),
        "s": OutcomeField(type="string"),
    }
    answer = {"n": 1, "b": False, "s": "x"} | value
    assert extraction.validate(fields, answer) == [problem]
    assert extraction.validate(fields, [answer]) == ["the answer must be a JSON object"]


# ------------------------------------------------------------------ the LLM client


async def test_the_client_asks_for_json_matching_the_schema() -> None:
    seen: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    llm = OpenAICompatibleLLM("http://llm/v1", "m", "k", transport=httpx.MockTransport(server))
    assert await llm.complete([{"role": "user", "content": "hi"}], {"type": "object"}) == "{}"
    assert seen[0]["response_format"]["json_schema"]["schema"] == {"type": "object"}
    assert seen[0]["temperature"] == 0


@pytest.mark.parametrize(
    ("response", "retry"),
    [
        (httpx.Response(503), True),
        (httpx.Response(429), True),
        (httpx.Response(401, text="bad key"), False),
        (httpx.Response(200, json={"choices": []}), False),
    ],
)
async def test_the_client_says_whether_trying_again_may_help(
    response: httpx.Response, retry: bool
) -> None:
    llm = OpenAICompatibleLLM(
        "http://llm/v1", "m", transport=httpx.MockTransport(lambda _: response)
    )
    with pytest.raises(ExtractionError) as e:
        await llm.complete([], {})
    assert e.value.retry is retry


async def test_an_unreachable_llm_is_worth_retrying() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    llm = OpenAICompatibleLLM("http://llm/v1", "m", transport=httpx.MockTransport(down))
    with pytest.raises(ExtractionError) as e:
        await llm.complete([], {})
    assert e.value.retry is True


def test_the_agents_own_llm_is_used() -> None:
    llm = extraction.llm_for(_spec(), {"RINGBRIDGE_OLLAMA_URL": "http://host:11434"})
    assert (llm.base_url, llm.model) == ("http://host:11434/v1", "qwen3:4b-instruct")

    groq = _spec(
        provider="openai-compatible",
        model="llama-3.3-70b-versatile",
        options={"base_url": "https://api.groq.com/openai/v1", "api_key_env": "GROQ_KEY"},
    )
    llm = extraction.llm_for(groq, {"GROQ_KEY": "secret"})
    assert (llm.base_url, llm.api_key) == ("https://api.groq.com/openai/v1", "secret")
    with pytest.raises(ExtractionError, match="GROQ_KEY is not set"):
        extraction.llm_for(groq, {})


def test_another_llm_can_be_chosen_for_every_agent() -> None:
    env = {"RINGBRIDGE_POSTCALL_LLM_URL": "http://big/v1/", "RINGBRIDGE_POSTCALL_LLM_MODEL": "x"}
    llm = extraction.llm_for(_spec(provider="fake"), env)
    assert (llm.base_url, llm.model) == ("http://big/v1", "x")


def test_an_llm_that_is_not_openai_compatible_is_refused_clearly() -> None:
    with pytest.raises(ExtractionError, match="this agent uses 'fake'") as e:
        extraction.llm_for(_spec(provider="fake"), {})
    assert e.value.retry is False


# ------------------------------------------------------------------ the eval set


def test_the_eval_labels_are_valid_answers() -> None:
    cases = extraction_eval.load_cases(DENTAL / "evals" / "post-call.yaml")
    assert len(cases) == 30
    assert len({c["id"] for c in cases}) == 30
    assert extraction_eval.check_labels(FIELDS, cases) == []
    assert extraction_eval.check_labels(FIELDS, [{"id": "x", "expect": {"outcome": "won"}}]) == [
        "x: outcome: 'won' is not one of booked, rescheduled, cancelled, info_only, handoff, "
        "no_answer, voicemail"
    ]


class Oracle:
    """Answers each case with its labels, except where told to be wrong."""

    model = "oracle"

    def __init__(self, cases: list[dict[str, Any]], wrong: dict[str, dict[str, Any]]) -> None:
        self.by_transcript = {c["transcript"].strip(): (c["id"], c["expect"]) for c in cases}
        self.wrong = wrong

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        prompt = messages[1]["content"]
        transcript = prompt.split("Transcript:\n", 1)[1].split("\n\nStart the JSON", 1)[0]
        case_id, expect = self.by_transcript[transcript]
        if case_id in self.wrong:
            return json.dumps(self.wrong[case_id])
        return json.dumps(dict.fromkeys(FIELDS) | {"summary": "ok"} | expect)


async def test_the_eval_scores_fields_and_counts_invalid_answers() -> None:
    cases = extraction_eval.load_cases(DENTAL / "evals" / "post-call.yaml")
    wrong: dict[str, dict[str, Any]] = {
        "hours": {"outcome": "booked", "existing_patient": False, "urgent": False, "summary": "x"},
        "prices": {"nonsense": 1},
    }
    s = await extraction_eval.score(Oracle(cases, wrong), FIELDS, cases)
    assert (s.fields, s.correct) == (89, 85)  # 1 wrong field, 3 fields of an invalid answer
    assert (s.exact_cases, s.invalid) == (28, 1)
    assert s.by_field == {"outcome": 1}
    text = extraction_eval.report(s, "oracle")
    assert "field accuracy  85/89 = 95.5%" in text
    assert "hours: outcome = 'booked', expected 'info_only'" in text


def test_the_eval_command_fails_on_bad_labels(tmp_path: Path, capsys: Any) -> None:
    bad = tmp_path / "cases.yaml"
    bad.write_text("cases:\n  - {id: a, transcript: x, expect: {urgent: maybe}}\n")
    assert extraction_eval.main([str(DENTAL / "agent.yaml"), str(bad)]) == 2
    assert "a: urgent: must be true or false" in capsys.readouterr().err
