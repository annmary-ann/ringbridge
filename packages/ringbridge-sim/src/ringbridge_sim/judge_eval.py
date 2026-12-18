"""How often the judge agrees with people: labelled calls scored against its verdicts (#29).

    python -m ringbridge_sim judge-eval examples/dental-clinic/agent.yaml \\
        examples/dental-clinic/evals/judge-calibration.yaml

Each case is a call in the judge's own transcript form with a human label (pass or fail) per
criterion. The report gives agreement (share of labels the judge matched) and Cohen's kappa
(agreement beyond chance) per criterion and overall. Exits 1 when overall agreement is below
`--min` (default 0.8).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ringbridge_sim.judge import CRITERIA, Context, Criterion, Judge, Verdict


class CasesError(ValueError):
    """The labelled calls can't be read."""


@dataclass(frozen=True)
class Case:
    id: str
    transcript: str
    labels: Mapping[Criterion, bool]  # True: pass


def load_cases(path: Path) -> list[Case]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise CasesError(f"{path}: {e}") from None
    out, seen = [], set()
    for i, c in enumerate((raw or {}).get("cases") or [], 1):
        cid = str(c.get("id") or f"#{i}")
        if cid in seen:
            raise CasesError(f"{path}: duplicate case id {cid}")
        seen.add(cid)
        labels = c.get("labels") or {}
        unknown = set(labels) - set(CRITERIA)
        bad = {k: v for k, v in labels.items() if v not in ("pass", "fail")}
        if unknown or bad or not labels or not str(c.get("transcript") or "").strip():
            raise CasesError(
                f"{path}: case {cid} needs a transcript and labels pass|fail for "
                f"{', '.join(CRITERIA)} (unknown: {sorted(unknown)}, bad: {bad})"
            )
        out.append(
            Case(cid, str(c["transcript"]).strip(), {k: v == "pass" for k, v in labels.items()})
        )
    if not out:
        raise CasesError(f"{path}: no cases")
    return out


@dataclass
class Tally:
    """A 2x2 table: the label (pass/fail) against the judge's verdict."""

    both_pass: int = 0
    both_fail: int = 0
    judge_failed_a_pass: int = 0  # too strict
    judge_passed_a_fail: int = 0  # too lenient

    def add(self, label: bool, verdict: bool) -> None:
        if label and verdict:
            self.both_pass += 1
        elif not label and not verdict:
            self.both_fail += 1
        elif label:
            self.judge_failed_a_pass += 1
        else:
            self.judge_passed_a_fail += 1

    @property
    def n(self) -> int:
        return self.both_pass + self.both_fail + self.judge_failed_a_pass + self.judge_passed_a_fail

    @property
    def agreement(self) -> float:
        return (self.both_pass + self.both_fail) / self.n if self.n else 1.0

    @property
    def kappa(self) -> float:
        """Cohen's kappa: 1 is perfect, 0 is what chance would give."""
        n = self.n
        if not n:
            return 1.0
        label_pass = (self.both_pass + self.judge_failed_a_pass) / n
        judge_pass = (self.both_pass + self.judge_passed_a_fail) / n
        chance = label_pass * judge_pass + (1 - label_pass) * (1 - judge_pass)
        return 1.0 if chance >= 1 else (self.agreement - chance) / (1 - chance)


@dataclass
class Report:
    version: str
    model: str
    by_criterion: dict[Criterion, Tally] = field(default_factory=dict)
    misses: list[tuple[str, Verdict, bool]] = field(default_factory=list)  # (case, verdict, label)

    @property
    def overall(self) -> Tally:
        t = Tally()
        for x in self.by_criterion.values():
            t.both_pass += x.both_pass
            t.both_fail += x.both_fail
            t.judge_failed_a_pass += x.judge_failed_a_pass
            t.judge_passed_a_fail += x.judge_passed_a_fail
        return t


async def evaluate(
    judge: Judge, context: Context, cases: Sequence[Case], *, progress: Any = None
) -> Report:
    report = Report(judge.version, judge.model)
    for case in cases:
        verdicts = await judge.judge(case.transcript, context, list(case.labels))
        for v in verdicts:
            label = case.labels[v.criterion]
            report.by_criterion.setdefault(v.criterion, Tally()).add(label, v.passed)
            if v.passed != label:
                report.misses.append((case.id, v, label))
        if progress is not None:
            progress(case, verdicts)
    return report


def markdown(report: Report, cases: int) -> str:
    lines = [
        f"# Judge calibration: prompts {report.version}, `{report.model}`",
        "",
        f"{cases} labelled calls, {report.overall.n} labels.",
        "",
        "| Criterion | Labels | Agreement | Kappa | Too strict | Too lenient |",
        "|---|---|---|---|---|---|",
    ]
    rows = [*report.by_criterion.items(), ("**overall**", report.overall)]
    for name, t in rows:
        lines.append(
            f"| {name} | {t.n} | {t.agreement:.1%} | {t.kappa:.2f} | "
            f"{t.judge_failed_a_pass} | {t.judge_passed_a_fail} |"
        )
    if report.misses:
        lines += ["", "## Disagreements", ""]
        for cid, v, label in report.misses:
            said = "pass" if label else "fail"
            why = v.error or v.reasoning
            lines.append(f"- `{cid}` {v.criterion}: labelled {said}, judge said "
                         f"{'pass' if v.passed else 'fail'}. {why}")  # fmt: skip
    return "\n".join(lines) + "\n"


def main(
    agent_file: Path,
    cases_file: Path,
    judge: Judge,
    *,
    minimum: float = 0.8,
    out: Path | None = None,
) -> int:
    import sys

    from ringbridge_core.spec import load_file

    spec = load_file(agent_file)
    if spec.spec is None or spec.errors:
        print(spec.format() or f"{agent_file}: not a valid AgentSpec", file=sys.stderr)
        return 2
    try:
        cases = load_cases(cases_file)
    except CasesError as e:
        print(e, file=sys.stderr)
        return 2
    context = Context.for_agent(spec.spec, agent_file.parent)

    def progress(case: Case, verdicts: list[Verdict]) -> None:
        marks = " ".join(
            f"{v.criterion}={'ok' if v.passed == case.labels[v.criterion] else 'MISS'}"
            for v in verdicts
        )
        print(f"{case.id}: {marks}", file=sys.stderr)

    async def go() -> Report:
        try:
            return await evaluate(judge, context, cases, progress=progress)
        finally:
            await judge.aclose()

    report = asyncio.run(go())
    text = markdown(report, len(cases))
    if out is not None:
        out.write_text(text, encoding="utf-8")
    print(text)
    overall = report.overall.agreement
    if overall < minimum:
        print(f"agreement {overall:.1%} is below {minimum:.0%}", file=sys.stderr)
        return 1
    return 0
