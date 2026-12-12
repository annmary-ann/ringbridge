"""Connector factories and the registry that finds them (ADR-0007).

A connector package registers a `ConnectorFactory` under the `ringbridge.connectors` entry
point group. Given the AgentSpec's `connectors.<kind>` block, the factory builds a provider
(`CalendarProvider`, `CRMProvider` or `MessagingProvider`). Secrets come from the environment
through `ConnectorContext`, never from the spec, so specs can be shared and versioned.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import entry_points
from typing import Any
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator

from ringbridge_core.connectors.errors import ConfigError
from ringbridge_core.connectors.hours import OpeningHours
from ringbridge_core.connectors.protocols import (
    AnyProvider,
    CalendarProvider,
    CRMProvider,
    MessagingProvider,
)
from ringbridge_core.connectors.types import KINDS, Kind
from ringbridge_core.spec.issues import Issue
from ringbridge_core.spec.models import AgentSpec, ConnectorRef

ENTRY_POINT_GROUP = "ringbridge.connectors"
ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
PROTOCOLS: dict[Kind, type] = {
    "calendar": CalendarProvider,
    "crm": CRMProvider,
    "messaging": MessagingProvider,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ConnectorContext:
    """What a factory may use besides the spec block."""

    env: Mapping[str, str] = field(default_factory=dict)
    timezone: str = "UTC"  # the business's IANA time zone, from spec.business.timezone
    hours: Mapping[str, str] = field(default_factory=dict)  # spec.business.hours
    now: Callable[[], datetime] = _utc_now  # a clock tests and simulations can fix

    @classmethod
    def for_spec(cls, spec: AgentSpec, env: Mapping[str, str]) -> ConnectorContext:
        business = spec.spec.business
        return cls(env=env, timezone=business.timezone, hours=dict(business.hours))

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def opening_hours(self) -> OpeningHours:
        return OpeningHours.parse(self.hours, self.tz)

    def secret(self, name: str) -> str:
        value = self.env.get(name, "")
        if not value:
            raise ConfigError(f"environment variable {name} is not set")
        return value


class ConnectorFactory(ABC):
    """Subclass this to add a connector, and register an instance under `ringbridge.connectors`.

    One factory may serve several kinds (a CRM that also books meetings, say).
    """

    id: str
    kinds: frozenset[Kind]
    description: str = ""

    def options_schema(self, kind: Kind) -> dict[str, Any]:  # noqa: ARG002 - for overrides
        """JSON Schema for the block's `options`. Unknown options are rejected by default."""
        return {"type": "object", "properties": {}, "additionalProperties": False}

    def problems(self, kind: Kind, ref: ConnectorRef) -> list[str]:
        """Everything wrong with this block, as readable messages."""
        if kind not in self.kinds:
            supported = ", ".join(sorted(self.kinds))
            return [f"connector '{self.id}' is not a {kind} connector (it supports: {supported})"]
        validator = Draft202012Validator(self.options_schema(kind))
        out = []
        for err in sorted(validator.iter_errors(ref.options), key=lambda e: list(e.path)):
            where = ".".join(str(p) for p in err.path)
            out.append(f"options{'.' + where if where else ''}: {err.message}")
        return out

    @abstractmethod
    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> AnyProvider:
        """Build the provider. Import heavy client libraries here, not at module level."""


class Registry:
    def __init__(self, factories: Iterable[ConnectorFactory]) -> None:
        self._by_id: dict[str, ConnectorFactory] = {}
        for f in factories:
            if not ID_PATTERN.match(f.id):
                raise ConfigError(f"connector id '{f.id}' must be lowercase letters, digits, -")
            unknown = set(f.kinds) - set(KINDS)
            if not f.kinds or unknown:
                raise ConfigError(f"connector '{f.id}' has unknown kinds: {sorted(unknown)}")
            if f.id in self._by_id:
                raise ConfigError(f"two connectors are both called '{f.id}'")
            self._by_id[f.id] = f

    @classmethod
    def discover(cls) -> Registry:
        """Every connector installed in this environment, built-ins included."""
        found: list[ConnectorFactory] = []
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            obj = ep.load()
            factory = obj() if isinstance(obj, type) else obj
            if not isinstance(factory, ConnectorFactory):
                raise ConfigError(f"entry point '{ep.name}' is not a ConnectorFactory")
            found.append(factory)
        return cls(found)

    def __iter__(self) -> Iterator[ConnectorFactory]:
        return iter(sorted(self._by_id.values(), key=lambda f: f.id))

    def ids(self, kind: Kind | None = None) -> list[str]:
        return sorted(i for i, f in self._by_id.items() if kind is None or kind in f.kinds)

    def get(self, connector_id: str) -> ConnectorFactory:
        try:
            return self._by_id[connector_id]
        except KeyError:
            installed = ", ".join(self.ids()) or "none"
            raise ConfigError(
                f"no connector '{connector_id}' is installed (installed: {installed})"
            ) from None

    def problems(self, kind: Kind, ref: ConnectorRef) -> list[str]:
        try:
            return self.get(ref.provider).problems(kind, ref)
        except ConfigError as e:
            return [str(e)]

    def build(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> AnyProvider:
        """The provider for one spec block, checked against its protocol."""
        if problems := self.problems(kind, ref):
            raise ConfigError(f"connectors.{kind}: " + "; ".join(problems))
        provider = self.get(ref.provider).create(kind, ref, ctx)
        if not isinstance(provider, PROTOCOLS[kind]):
            raise ConfigError(
                f"connector '{ref.provider}' built a {type(provider).__name__}, "
                f"which is not a {PROTOCOLS[kind].__name__}"
            )
        return provider

    def check_spec(self, spec: AgentSpec) -> list[Issue]:
        """Every connector block in the spec: installed, right kind, options valid."""
        issues: list[Issue] = []
        for kind in KINDS:
            ref = getattr(spec.spec.connectors, kind)
            if ref is not None:
                path = ("spec", "connectors", kind)
                issues.extend(Issue("error", path, msg) for msg in self.problems(kind, ref))
        return issues
