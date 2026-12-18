"""The judge's rubric: what an LLM judge checks in every simulated call (#29)."""

from __future__ import annotations

from typing import Literal, get_args

Criterion = Literal["concise", "polite", "no_invented_facts", "correct_language"]
CRITERIA: tuple[Criterion, ...] = get_args(Criterion)
