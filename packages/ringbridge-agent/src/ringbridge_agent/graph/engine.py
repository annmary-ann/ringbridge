"""The conversation graph, as plain state (ADR-0005).

The LLM proposes, the engine decides. The LLM can ask to record a slot or to move to another node.
The engine validates the value against the slot's type, and allows a move only along the
node's transitions, and only once every required slot of the current node is filled. Nothing here
knows about LiveKit, so the rules are tested directly (including property tests).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ringbridge_core.spec.models import Graph, Node, SlotSpec

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")
_TIME = re.compile(r"^([01]?[0-9]|2[0-3]):([0-5][0-9])$")  # 9:05 and 09:05
_TRUE = {"true", "yes", "y", "1"}
_FALSE = {"false", "no", "n", "0"}


class SlotError(ValueError):
    """A value the slot's type does not allow; the message is said back to the LLM."""


def coerce(spec: SlotSpec, raw: Any) -> Any:
    """Normalise `raw` to the slot's type, or raise SlotError with a reason the LLM can act on."""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        raise SlotError("the value is empty")
    match spec.type:
        case "string" | "datetime_window":
            # A datetime window is kept as the caller said it ("tomorrow morning"); the calendar
            # tool resolves it against the business's time zone.
            return text
        case "enum":
            values = spec.values or []
            for v in values:
                if v.lower() == text.lower():
                    return v
            raise SlotError(f"must be one of: {', '.join(values)}")
        case "number":
            try:
                n = float(text)
            except ValueError:
                raise SlotError("must be a number") from None
            return int(n) if n.is_integer() else n
        case "boolean":
            if text.lower() in _TRUE:
                return True
            if text.lower() in _FALSE:
                return False
            raise SlotError("must be yes or no")
        case "date":
            try:
                return date.fromisoformat(text).isoformat()
            except ValueError:
                raise SlotError("must be a date as YYYY-MM-DD") from None
        case "time":
            m = _TIME.match(text)
            if not m:
                raise SlotError("must be a time as HH:MM (24-hour)")
            hour, minute = int(m.group(1)), int(m.group(2))
            return f"{hour:02d}:{minute:02d}"
        case "phone":
            digits = re.sub(r"[\s\-().]", "", text)
            if not _E164.match(digits):
                raise SlotError("must be a phone number with country code, like +919876543210")
            return digits
        case "email":
            if not _EMAIL.match(text):
                raise SlotError("must be an email address")
            return text.lower()
    raise SlotError(f"unknown slot type {spec.type}")  # pragma: no cover - SlotType is closed


@dataclass(frozen=True)
class Moved:
    from_node: str
    to_node: str
    reason: str


@dataclass(frozen=True)
class Refused:
    """Why a move or a value was not accepted; said back to the LLM so it can fix it."""

    message: str


@dataclass
class GraphState:
    graph: Graph
    current: str = ""
    slots: dict[str, Any] = field(default_factory=dict)
    turns_in_node: int = 0
    history: list[Moved] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.current = self.current or self.graph.start

    @property
    def node(self) -> Node:
        return self.graph.nodes[self.current]

    # ---------------------------------------------------------------- slots

    def node_slots(self, node_id: str | None = None) -> dict[str, SlotSpec]:
        return dict(self.graph.nodes[node_id or self.current].collect)

    def missing(self, node_id: str | None = None) -> list[str]:
        """Required slots of the node that are still empty."""
        return [
            name
            for name, spec in self.node_slots(node_id).items()
            if spec.required and name not in self.slots
        ]

    def record(self, name: str, raw: Any) -> Any | Refused:
        """Store a slot of the current node. Slots of other nodes can't be set from here."""
        spec = self.node.collect.get(name)
        if spec is None:
            allowed = ", ".join(self.node.collect) or "none"
            return Refused(f"'{name}' is not collected here (this step collects: {allowed})")
        try:
            value = coerce(spec, raw)
        except SlotError as e:
            return Refused(f"{name} {e}")
        self.slots[name] = value
        return value

    # ---------------------------------------------------------------- moves

    def targets(self) -> dict[str, str]:
        """Where the current node may go, with each transition's condition."""
        return {t.to: t.when for t in self.node.transitions}

    def move(self, to: str, reason: str = "") -> Moved | Refused:
        """Follow a transition, if it exists and the current node's required slots are filled."""
        if to not in self.targets():
            options = ", ".join(self.targets()) or "none"
            return Refused(f"can't go to '{to}' from here (options: {options})")
        if missing := self.missing():
            return Refused(f"collect these first: {', '.join(missing)}")
        moved = Moved(self.current, to, reason)
        self.current, self.turns_in_node = to, 0
        self.history.append(moved)
        return moved

    # ---------------------------------------------------------------- limits

    def user_turn(self) -> bool:
        """Count a caller turn in this node. Returns False once the node's max_turns is used up."""
        self.turns_in_node += 1
        limit = self.node.max_turns
        return limit is None or self.turns_in_node <= limit

    def escape_route(self) -> str | None:
        """Where to go when a node's limit is hit: a transition to a person if there is one."""
        for target in self.targets():
            if self.graph.nodes[target].action == "transfer":
                return target
        return None

    def person_node(self) -> str | None:
        """Where a caller who asks for a person goes from anywhere: a transfer node this step
        leads to, else any transfer node in the graph."""
        if (target := self.escape_route()) is not None:
            return target
        return next((n for n, node in self.graph.nodes.items() if node.action == "transfer"), None)

    def escape(self, reason: str, target: str | None = None) -> Moved | None:
        """Leave for a person even with slots missing: a stuck caller beats complete data."""
        target = target or self.escape_route()
        if target is None:
            return None
        moved = Moved(self.current, target, reason)
        self.current, self.turns_in_node = target, 0
        self.history.append(moved)
        return moved

    def is_action(self) -> bool:
        return self.node.action is not None

    def visited(self) -> set[str]:
        return {self.graph.start, *(m.to_node for m in self.history)}
