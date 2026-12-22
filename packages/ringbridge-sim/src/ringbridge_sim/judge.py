"""An LLM judge for what assertions can't check: tone and accuracy (#29).

Each criterion of the rubric is its own small question to a chat model, answered as JSON with
the reasoning first, at temperature 0. The prompts are versioned files
(`judge_prompts/<version>.yaml`); a score always names the version that produced it, and
`judge-eval` measures how often a version agrees with human labels.

    concise            every assistant line is short enough for a phone call
    polite             courteous and professional throughout
    no_invented_facts  every fact comes from the business's facts, a tool result or the caller
    correct_language   every assistant line is in an allowed language

The judge is any OpenAI-compatible chat API, by default the local Ollama the simulator uses.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any, Protocol, TypeVar

import httpx
import yaml

from ringbridge_core.spec import AgentSpec
from ringbridge_sim.rubric import CRITERIA, Criterion
from ringbridge_sim.textsim import (
    Ended,
    HandedOff,
    Held,
    MessageLeft,
    ToolCall,
    ToolResult,
    Transcript,
    Turn,
    Usage,
)

__all__ = ["CRITERIA", "Context", "Criterion", "Judge", "Verdict", "render"]

DEFAULT_VERSION = "v1"
T = TypeVar("T")

_LANGUAGES = {
    "en": "English",
    "hi": "Hindi",
    "ml": "Malayalam",
    "ta": "Tamil",
    "te": "Telugu",
    "kn": "Kannada",
    "bn": "Bengali",
    "mr": "Marathi",
    "gu": "Gujarati",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ar": "Arabic",
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "_reasoning": {"type": "string"},
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "quote": {"type": "string"},
    },
    "required": ["_reasoning", "verdict", "quote"],
    "additionalProperties": False,
}


def line_schema(words: tuple[str, str]) -> dict[str, Any]:
    """For `method: lines`: one question per assistant line, answered with the criterion's
    own words for good and bad (`line_verdicts`, default pass and fail)."""
    return {
        "type": "object",
        "properties": {
            "_reasoning": {"type": "string"},
            "verdict": {"type": "string", "enum": list(words)},
        },
        "required": ["_reasoning", "verdict"],
        "additionalProperties": False,
    }


VERDICT_ANSWER = (
    'Answer in JSON: "_reasoning" first (at most two sentences, about the assistant\'s lines '
    'only), then "verdict" ("pass" or "fail"), then "quote": the assistant line that fails, or '
    '"" on pass.'
)


class JudgeError(Exception):
    """The judge model couldn't be reached, or its answer couldn't be read."""


# ---------------------------------------------------------------- prompts


@dataclass(frozen=True)
class Prompts:
    version: str
    system: str
    criteria: Mapping[str, Mapping[str, Any]]

    def method(self, criterion: Criterion) -> str:
        """`verdict`: one pass or fail for the whole call. `lines`: one question per assistant
        line, and the call fails when any line does: easier for a small model than weighing a
        whole call at once."""
        return str(self.criteria[criterion].get("method", "verdict"))

    def schema(self, criterion: Criterion) -> dict[str, Any]:
        return (
            line_schema(self.line_words(criterion)) if self.method(criterion) == "lines" else SCHEMA
        )

    def line_words(self, criterion: Criterion) -> tuple[str, str]:
        good, bad = self.criteria[criterion].get("line_verdicts") or ("pass", "fail")
        return str(good), str(bad)

    def question(self, criterion: Criterion, line: str | None = None) -> str:
        """The question comes last, after the call: see `messages`. A `lines` question ends
        with the line it is about."""
        c = self.criteria[criterion]
        answer = c.get("answer") or VERDICT_ANSWER
        text = f"QUESTION: {c['question']}\nPASS when: {c['pass']}\nFAIL when: {c['fail']}"
        text += f"\n\n{answer.strip()}"
        return text + (f'\n\nTHE LINE: "{line}"' if line is not None else "")


def versions() -> list[str]:
    files = resources.files("ringbridge_sim").joinpath("judge_prompts").iterdir()
    return sorted(p.name.removesuffix(".yaml") for p in files if p.name.endswith(".yaml"))


@cache
def prompts(version: str = DEFAULT_VERSION) -> Prompts:
    if version not in versions():
        raise JudgeError(f"no judge prompts {version!r}; versions: {', '.join(versions())}")
    path = resources.files("ringbridge_sim").joinpath("judge_prompts", f"{version}.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    missing = set(CRITERIA) - set(data["criteria"])
    methods = {c: m.get("method", "verdict") for c, m in data["criteria"].items()}
    bad = {c: m for c, m in methods.items() if m not in ("verdict", "lines")}
    for c, m in data["criteria"].items():
        if set(m.get("rule") or {}) - {"max_sentences", "max_list_items", "unbacked_changes"}:
            bad[c] = f"rule {m['rule']}"
    if data.get("version") != version or missing or bad:
        raise JudgeError(
            f"judge prompts {version} are incomplete or wrong: {sorted(missing)} {bad}"
        )
    return Prompts(version, data["system"].strip(), data["criteria"])


# ---------------------------------------------------------------- what the judge sees


@dataclass(frozen=True)
class Context:
    """What is true about the business, and which languages the assistant may speak."""

    facts: str
    languages: tuple[str, ...]

    @classmethod
    def for_agent(cls, agent: AgentSpec, spec_dir: Path | None = None) -> Context:
        s = agent.spec
        parts = [s.persona.strip()]
        if s.business.hours:
            hours = ", ".join(f"{day}: {span}" for day, span in s.business.hours.items())
            parts.append(f"Opening hours ({s.business.timezone}): {hours}.")
        for name in s.business.knowledge:
            path = (spec_dir / name) if spec_dir is not None else Path(name)
            if path.is_file():
                parts.append(path.read_text(encoding="utf-8").strip())
        if greeting := s.disclosures.greeting.strip():
            parts.append(f"The assistant's greeting, which is always right: {greeting}")
        langs = [s.language.default, *s.language.allowed]
        return cls("\n\n".join(parts), tuple(language_name(x) for x in langs))


def language_name(locale: str) -> str:
    return f"{_LANGUAGES.get(locale.split('-')[0].lower(), locale)} ({locale})"


def render(transcript: Transcript) -> str:
    """A call as the judge reads it; the calibration set is written in the same form."""
    lines = []
    for e in transcript.events:
        if isinstance(e, Turn):
            lines.append(f"{'Agent' if e.who == 'agent' else 'Caller'}: {e.text}")
        elif isinstance(e, ToolCall):
            args = ", ".join(f"{k}={v}" for k, v in e.args.items())
            lines.append(f"[tool {e.name}({args})]")
        elif isinstance(e, ToolResult):
            lines.append(f"[{e.name} {'succeeded' if e.ok else 'failed'}: {e.text}]")
        elif isinstance(e, Held):
            lines.append(f"[{e.name} was not run: {e.text}]")
        elif isinstance(e, HandedOff):
            lines.append(f"[transfer to a person: {e.outcome}]")
        elif isinstance(e, MessageLeft):
            lines.append(f"[message saved: {e.message}]")
        elif isinstance(e, Ended):
            lines.append(f"[call ended: {e.reason}]")
    return "\n".join(lines)


_SENTENCE_END = re.compile(r"(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bMs)[.!?]+(?=\s|$)")
_ITEM_SPLIT = re.compile(r",\s+|\s+(?:and|or)\s+")


def sentences(line: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(line) if s.strip()]


def list_items(sentence: str) -> int:
    """How many short items (four words or fewer) a sentence lists: "9:00, 9:30, 10:00 and
    11:30" lists four. Commas inside numbers ("1,500") don't split."""
    parts = _ITEM_SPLIT.split(sentence)
    return sum(len(p.split()) <= 4 for p in parts) if len(parts) > 2 else 0


def too_long(line: str, rule: Mapping[str, int]) -> str | None:
    """Why a line breaks the length rule, or None."""
    said = sentences(line)
    if len(said) > rule.get("max_sentences", 1000):
        return f"{len(said)} sentences in one line (at most {rule['max_sentences']})"
    most = max((list_items(s) for s in said), default=0)
    if most > rule.get("max_list_items", 1000):
        return f"{most} items read out at once (at most {rule['max_list_items']})"
    return None


# "You're booked", "is cancelled", "I've moved it": a calendar change the agent says happened.
_DONE = re.compile(
    r"\b(you'?re (all )?(set|booked|confirmed)|you are (all )?(set|booked|confirmed)|"
    r"(is|are|has been|have been) (now )?(booked|confirmed|cancell?ed|moved|rescheduled)|"
    r"i'?ve (booked|cancell?ed|moved|rescheduled)|"
    r"i'?ve (now |just )?updated (your|the) (appointment|booking|visit)|"
    r"(appointment|booking|visit) (has been|is now) updated)\b",
    re.I,
)
_WRITTEN = re.compile(r"^\[calendar\.(book|cancel|reschedule) succeeded")


def unbacked_change(call: str) -> str | None:
    """The first agent line that says a booking was made, moved or cancelled before any
    calendar tool succeeded at that."""
    written = False
    for line in call.splitlines():
        written = written or bool(_WRITTEN.match(line))
        if line.startswith("Agent:") and not written and _DONE.search(line):
            return line.removeprefix("Agent:").strip()
    return None


def agent_lines(call: str) -> list[str]:
    return [x.removeprefix("Agent:").strip() for x in call.splitlines() if x.startswith("Agent:")]


def messages(
    p: Prompts, criterion: Criterion, call: str, context: Context, line: str | None = None
) -> list[dict[str, str]]:
    """Everything but the question is the same for every criterion of a call, and comes first:
    a local model reuses that prefix (its KV cache), so only the first question pays for
    reading the call. On a CPU that is most of the judge's time."""
    user = (
        f"BUSINESS FACTS:\n{context.facts}\n\n"
        f"ALLOWED LANGUAGES: {', '.join(context.languages)}\n\n"
        f"THE CALL:\n{call}\n\n"
        f"{p.question(criterion, line)}"
    )
    return [{"role": "system", "content": p.system}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- the model


class JudgeLLM(Protocol):
    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str: ...


class OpenAICompatibleJudge:
    """Chat completions with a JSON schema answer: Ollama, vLLM, Groq, OpenAI, ..."""

    def __init__(
        self,
        model: str,
        base_url: str,
        *,
        api_key: str = "",
        timeout_s: float = 240.0,
        usage: Usage | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.usage = usage or Usage()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, headers=headers, transport=transport
        )

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "seed": 1,
            "max_tokens": 400,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "verdict", "schema": schema},
            },
        }
        try:
            r = await self._http.post("/chat/completions", json=body)
            r.raise_for_status()
            data = r.json()
            self.usage.tokens += int((data.get("usage") or {}).get("total_tokens") or 0)
            return str(data["choices"][0]["message"]["content"] or "")
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as e:
            raise JudgeError(f"{type(e).__name__}: {e}") from e

    async def aclose(self) -> None:
        await self._http.aclose()


# ---------------------------------------------------------------- verdicts


@dataclass(frozen=True)
class Verdict:
    criterion: Criterion
    passed: bool
    reasoning: str = ""
    quote: str = ""
    error: str | None = None


def _json(raw: str) -> Any:
    text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        return json.loads(text)
    except ValueError as e:
        raise JudgeError(f"unreadable answer: {raw[:200]!r}") from e


def parse_line(raw: str, words: tuple[str, str] = ("pass", "fail")) -> tuple[bool, str]:
    """(good, reasoning) for one line."""
    data = _json(raw)
    try:
        verdict = str(data["verdict"]).strip().lower()
    except (KeyError, TypeError) as e:
        raise JudgeError(f"unreadable answer: {raw[:200]!r}") from e
    if verdict not in words:
        raise JudgeError(f"verdict must be {' or '.join(words)}, got {verdict!r}")
    return verdict == words[0], str(data.get("_reasoning") or "").strip()


def parse(criterion: Criterion, raw: str) -> Verdict:
    data = _json(raw)
    try:
        verdict = str(data["verdict"]).strip().lower()
    except (KeyError, TypeError) as e:
        raise JudgeError(f"unreadable answer: {raw[:200]!r}") from e
    if verdict not in ("pass", "fail"):
        raise JudgeError(f"verdict must be pass or fail, got {verdict!r}")
    return Verdict(
        criterion,
        verdict == "pass",
        str(data.get("_reasoning") or "").strip(),
        str(data.get("quote") or "").strip(),
    )


@dataclass
class Judge:
    llm: JudgeLLM
    model: str = ""
    version: str = DEFAULT_VERSION
    _prompts: Prompts = field(init=False)

    def __post_init__(self) -> None:
        self._prompts = prompts(self.version)

    async def judge(
        self, call: str, context: Context, criteria: Sequence[Criterion] = CRITERIA
    ) -> list[Verdict]:
        """One verdict per criterion. A criterion the model can't answer (twice) is an error
        verdict, which counts as failed: a judge that can't judge doesn't pass the call."""
        out = []
        for c in criteria:
            if broken := self._rule(c, call):
                out.append(broken)
                continue
            try:
                if self._prompts.method(c) == "lines":
                    out.append(await self._by_line(c, call, context))
                else:
                    msgs = messages(self._prompts, c, call, context)
                    out.append(await self._ask(msgs, SCHEMA, functools.partial(parse, c)))
            except JudgeError as e:
                out.append(Verdict(c, False, error=str(e)))
        return out

    def _rule(self, c: Criterion, call: str) -> Verdict | None:
        """A criterion's mechanical part, checked without the model: a line that is plainly
        too long fails `concise`, and "you're booked" with no booking fails
        `no_invented_facts`, however a small model would rate them."""
        rule = self._prompts.criteria[c].get("rule") or {}
        for line in agent_lines(call):
            if why := too_long(line, rule):
                return Verdict(c, False, f"Rule: {why}.", line)
        if rule.get("unbacked_changes") and (said := unbacked_change(call)):
            why = "Rule: says a booking was made, moved or cancelled, but no calendar tool did it."
            return Verdict(c, False, why, said)
        return None

    async def _ask(
        self, msgs: list[dict[str, str]], schema: dict[str, Any], read: Callable[[str], T]
    ) -> T:
        """The answer, read by `read`; one more try when the model can't be reached or its
        answer can't be read."""
        error = JudgeError("no answer")
        for _ in range(2):
            try:
                return read(await self.llm.complete(msgs, schema))
            except JudgeError as e:
                error = e
        raise error

    async def _by_line(self, c: Criterion, call: str, context: Context) -> Verdict:
        lines = agent_lines(call)
        words = self._prompts.line_words(c)
        read = functools.partial(parse_line, words=words)
        for line in lines:
            msgs = messages(self._prompts, c, call, context, line)
            good, why = await self._ask(msgs, line_schema(words), read)
            if not good:
                return Verdict(c, False, why, line)
        return Verdict(c, True, f"All {len(lines)} assistant lines: {words[0]}.")

    async def aclose(self) -> None:
        close = getattr(self.llm, "aclose", None)
        if close is not None:
            await close()
