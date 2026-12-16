"""Score post-call extraction against labelled calls (#23).

    python -m ringbridge_server.extraction_eval examples/dental-clinic/agent.yaml \
        examples/dental-clinic/evals/post-call.yaml

Uses the agent's own LLM, as the server would (`RINGBRIDGE_OLLAMA_URL` and friends apply).
Enum, number and boolean fields are scored exactly against `expect`; strings only have to pass
validation. A case whose answer fails validation after its repair scores zero on every field.
Exits 1 when field accuracy is below `--min` (default 0.95).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import OutcomeField
from ringbridge_server import extraction
from ringbridge_server.extraction import ChatLLM


@dataclass
class Score:
    cases: int = 0
    exact_cases: int = 0
    fields: int = 0
    correct: int = 0
    repaired: int = 0
    invalid: int = 0
    by_field: Counter[str] = field(default_factory=Counter)
    misses: list[str] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.correct / self.fields if self.fields else 1.0


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    return cases


def check_labels(
    fields: Mapping[str, OutcomeField], cases: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Labels that couldn't be a valid answer: a typo in the eval set, not a model error."""
    problems = []
    for case in cases:
        expect = dict(case["expect"])
        for name in fields:
            expect.setdefault(name, None)  # unlabelled fields only have to be valid
        problems += [f"{case['id']}: {p}" for p in extraction.validate(fields, expect)]
    return problems


async def score(
    llm: ChatLLM, fields: Mapping[str, OutcomeField], cases: Sequence[Mapping[str, Any]]
) -> Score:
    s = Score()
    scored = [n for n, f in fields.items() if f.type != "string"]
    for case in cases:
        context = f"Direction: {case.get('direction', 'inbound')}\n"
        if case.get("end_reason"):
            context += f"Ended: {case['end_reason']}\n"
        result = await extraction.extract(
            llm, fields, case["transcript"].strip(), context=context + "\n"
        )
        s.cases += 1
        s.repaired += result.attempts == 2 and result.outcome is not None
        expect = case["expect"]
        names = [n for n in scored if n in expect]
        s.fields += len(names)
        if result.outcome is None:
            s.invalid += 1
            s.misses.append(f"{case['id']}: invalid after repair: {'; '.join(result.problems)}")
            continue
        wrong = [n for n in names if result.outcome.get(n) != expect[n]]
        s.correct += len(names) - len(wrong)
        s.exact_cases += not wrong
        for n in wrong:
            s.by_field[n] += 1
            s.misses.append(
                f"{case['id']}: {n} = {result.outcome.get(n)!r}, expected {expect[n]!r}"
            )
    return s


def report(s: Score, model: str) -> str:
    lines = [
        f"model {model}: {s.cases} calls",
        f"field accuracy  {s.correct}/{s.fields} = {s.accuracy:.1%}",
        f"calls all right {s.exact_cases}/{s.cases}",
        f"repaired {s.repaired}, invalid after repair {s.invalid}",
    ]
    if s.by_field:
        lines.append("misses by field: " + ", ".join(f"{k} {v}" for k, v in s.by_field.items()))
    lines += [f"  {m}" for m in s.misses]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("spec", type=Path, help="agent.yaml")
    parser.add_argument("cases", type=Path, help="labelled calls (YAML with a `cases` list)")
    parser.add_argument("--min", type=float, default=0.95, help="lowest passing field accuracy")
    args = parser.parse_args(argv)

    spec = AgentSpec.model_validate(yaml.safe_load(args.spec.read_text(encoding="utf-8")))
    fields = spec.spec.post_call.extract
    cases = load_cases(args.cases)
    if bad := check_labels(fields, cases):
        print("the labels themselves are invalid:\n" + "\n".join(bad), file=sys.stderr)
        return 2
    llm = extraction.llm_for(spec, os.environ)
    s = asyncio.run(score(llm, fields, cases))
    print(report(s, llm.model))
    return 0 if s.accuracy >= args.min else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
