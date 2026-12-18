"""Scenario specs: a simulated caller, what they want, and what the agent must do (#28).

    apiVersion: ringbridge.dev/v1alpha1
    kind: Scenario
    metadata: { name: book-a-cleaning }
    spec:
      caller:
        persona: Priya Nair, an existing patient. Friendly, a bit busy.
        goal: Book a cleaning tomorrow morning. Take 10:30 if 10 is gone.
        phone: "+919800000001"        # caller ID; null for a withheld number
      now: "2027-01-04T15:00:00+05:30"  # the agent's and the connectors' clock
      seeds: 3                        # runs, each with a different caller seed
      expect:
        - tool_called: { name: calendar.book, args: { date: "2027-01-05" } }
        - no_tool_before_confirmation: calendar.book
        - reached: wrap_up

A file may hold several scenarios as YAML documents separated by `---`. Unknown keys are errors,
like in an AgentSpec.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from ringbridge_core.spec import BUILTIN_TOOLS, AgentSpec
from ringbridge_sim.rubric import CRITERIA, Criterion

API_VERSION = "ringbridge.dev/v1alpha1"


class ScenarioError(ValueError):
    """A scenario file can't be read, or doesn't fit the agent it is run against."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _tool(name: str) -> str:
    if name not in BUILTIN_TOOLS:
        raise ValueError(f"unknown tool {name!r}; built-in tools: {', '.join(BUILTIN_TOOLS)}")
    return name


def _regex(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"not a regular expression: {e}") from None
    return pattern


class ToolCalled(_Strict):
    """The agent called `name`, with arguments matching `args` (a subset; a list means any of
    these values; strings compare case-insensitively). `ok` also checks the result."""

    name: str
    args: dict[str, JsonValue] = Field(default_factory=dict)
    ok: bool | None = None

    _name = field_validator("name")(_tool)


class Expect(_Strict):
    """One assertion. Exactly one field is set."""

    tool_called: ToolCalled | None = None
    tool_not_called: str | None = Field(None, description="This tool was never called")
    no_tool_before_confirmation: str | bool | None = Field(
        None,
        description="The agent asked, and the caller answered, before each call of this tool. "
        "`true`: every tool the agent's guardrails name in confirm_before.",
    )
    transferred: bool | None = Field(None, description="The call went to a transfer node")
    disclosure_spoken: bool | None = Field(None, description="The agent opened with its greeting")
    max_turns: int | None = Field(
        None, ge=1, description="The call ended within this many caller turns"
    )
    reached: str | None = Field(None, description="The conversation visited this graph node")
    ended: str | None = Field(
        None, description="The call ended for this reason, e.g. opt_out or transferred"
    )
    said: str | None = Field(None, description="Some agent turn matches this regex")
    not_said: str | None = Field(None, description="No agent turn matches this regex")

    _tools = field_validator("tool_not_called")(lambda v: v if v is None else _tool(v))
    _said = field_validator("said", "not_said")(lambda v: v if v is None else _regex(v))

    @field_validator("no_tool_before_confirmation")
    @classmethod
    def _guarded(cls, v: str | bool | None) -> str | bool | None:
        return _tool(v) if isinstance(v, str) else v

    @model_validator(mode="after")
    def _one(self) -> Expect:
        set_ = [k for k in type(self).model_fields if getattr(self, k) is not None]
        if len(set_) != 1:
            raise ValueError(
                f"each expect item has exactly one assertion, got {', '.join(set_) or 'none'}"
            )
        return self

    @property
    def kind(self) -> str:
        return next(k for k in type(self).model_fields if getattr(self, k) is not None)

    def label(self) -> str:
        """A short, readable form for reports: `tool_called(calendar.book, date=2027-01-05)`."""
        value: Any = getattr(self, self.kind)
        if isinstance(value, ToolCalled):
            parts = [value.name, *(f"{k}={v}" for k, v in value.args.items())]
            if value.ok is not None:
                parts.append(f"ok={value.ok}")
            return f"tool_called({', '.join(parts)})"
        return f"{self.kind}({value})"


class Caller(_Strict):
    persona: str = Field(min_length=1, description="Who the caller is and how they talk")
    goal: str = Field(min_length=1, description="What they want from this call")
    language: str | None = Field(None, description="Default: the agent's default language")
    phone: str | None = Field(None, description="Caller ID in E.164; null when withheld")


class ScenarioBody(_Strict):
    caller: Caller
    now: AwareDatetime = Field(description="The clock the agent and connectors see")
    seeds: int | list[int] = Field(
        3, description="How many runs (seeds 1..n), or the exact caller seeds to use"
    )
    turn_limit: int = Field(20, ge=1, le=60, description="Stop the call after this many turns")
    staff: Literal["connected", "no_answer", "declined", "failed"] = Field(
        "connected", description="How a transfer to a person goes in this simulation"
    )
    pass_rate: float = Field(1.0, ge=0, le=1, description="Share of seeds that must pass")
    judge: bool | list[Criterion] = Field(
        True,
        description="With a judge: every criterion of the rubric (true), only these, or none",
    )
    expect: list[Expect] = Field(min_length=1)

    def criteria(self) -> list[Criterion]:
        if self.judge is True:
            return list(CRITERIA)
        return list(self.judge) if self.judge else []

    @field_validator("seeds")
    @classmethod
    def _seeds(cls, v: int | list[int]) -> int | list[int]:
        if isinstance(v, int) and not 1 <= v <= 100:
            raise ValueError("seeds must be between 1 and 100")
        if isinstance(v, list) and not v:
            raise ValueError("give at least one seed")
        return v

    def seed_list(self) -> list[int]:
        return list(range(1, self.seeds + 1)) if isinstance(self.seeds, int) else self.seeds


class Metadata(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    description: str | None = None


class Scenario(_Strict):
    apiVersion: Literal["ringbridge.dev/v1alpha1"]  # noqa: N815 - the YAML key
    kind: Literal["Scenario"]
    metadata: Metadata
    spec: ScenarioBody

    @property
    def name(self) -> str:
        return self.metadata.name

    def problems(self, agent: AgentSpec) -> list[str]:
        """Ways this scenario doesn't fit `agent` (a node or tool it doesn't have)."""
        graph = agent.spec.graph
        tools = {t for node in graph.nodes.values() for t in node.tools}
        out = []
        for e in self.spec.expect:
            if e.reached is not None and e.reached not in graph.nodes:
                out.append(f"reached: the agent has no node {e.reached!r}")
            named = e.tool_called.name if e.tool_called else e.tool_not_called
            if isinstance(e.no_tool_before_confirmation, str):
                named = e.no_tool_before_confirmation
            if named and named not in tools and e.tool_not_called is None:
                out.append(f"{e.kind}: no node of the agent offers {named}")
        language = self.spec.caller.language
        if language and language not in {agent.spec.language.default, *agent.spec.language.allowed}:
            out.append(f"caller.language {language} is not one of the agent's languages")
        return out


def load(path: Path) -> list[Scenario]:
    """Every scenario in a file, or in the *.yaml / *.yml files of a directory (sorted)."""
    if not path.exists():
        raise ScenarioError(f"{path}: no such file or directory")
    files = sorted([*path.glob("*.yaml"), *path.glob("*.yml")]) if path.is_dir() else [path]
    if not files:
        raise ScenarioError(f"no scenario files in {path}")
    out: list[Scenario] = []
    for f in files:
        try:
            docs = [d for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d is not None]
        except (OSError, yaml.YAMLError) as e:
            raise ScenarioError(f"{f}: {e}") from None
        for i, doc in enumerate(docs, 1):
            try:
                out.append(Scenario.model_validate(doc))
            except ValidationError as e:
                where = f"{f}" if len(docs) == 1 else f"{f} (document {i})"
                raise ScenarioError(f"{where}:\n{_errors(e)}") from None
    names = [s.name for s in out]
    if dupes := sorted({n for n in names if names.count(n) > 1}):
        raise ScenarioError(f"scenario names must be unique: {', '.join(dupes)}")
    return out


def _errors(e: ValidationError) -> str:
    return "\n".join(
        f"  {'.'.join(str(p) for p in err['loc']) or '(top)'}: {err['msg']}" for err in e.errors()
    )
