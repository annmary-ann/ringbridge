"""Find installed providers and check AgentSpecs against them."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from importlib.metadata import entry_points

from ringbridge_agent.providers.base import ID_PATTERN, KINDS, Kind, ProviderError, ProviderFactory
from ringbridge_core.spec import AgentSpec, Issue
from ringbridge_core.spec.issues import Path
from ringbridge_core.spec.models import ProviderRef

ENTRY_POINT_GROUP = "ringbridge.providers"


class Registry:
    def __init__(self, factories: Iterable[ProviderFactory]) -> None:
        self._by_key: dict[tuple[Kind, str], ProviderFactory] = {}
        for f in factories:
            if f.kind not in KINDS:
                raise ProviderError(f"provider '{f.id}' has unknown kind '{f.kind}'")
            if not ID_PATTERN.match(f.id):
                raise ProviderError(f"provider id '{f.id}' must be lowercase letters, digits, -")
            key = (f.kind, f.id)
            if key in self._by_key:
                raise ProviderError(f"two {f.kind} providers are both called '{f.id}'")
            self._by_key[key] = f

    @classmethod
    def discover(cls) -> Registry:
        """Every provider installed in this environment, built-ins included."""
        found: list[ProviderFactory] = []
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            obj = ep.load()
            factory = obj() if isinstance(obj, type) else obj
            if not isinstance(factory, ProviderFactory):
                raise ProviderError(f"entry point '{ep.name}' is not a ProviderFactory")
            found.append(factory)
        return cls(found)

    def __iter__(self) -> Iterator[ProviderFactory]:
        return iter(sorted(self._by_key.values(), key=lambda f: (f.kind, f.id)))

    def ids(self, kind: Kind) -> list[str]:
        return sorted(i for k, i in self._by_key if k == kind)

    def get(self, kind: Kind, provider_id: str) -> ProviderFactory:
        try:
            return self._by_key[(kind, provider_id)]
        except KeyError:
            installed = ", ".join(self.ids(kind)) or "none"
            raise ProviderError(
                f"no {kind} provider '{provider_id}' is installed (installed: {installed})"
            ) from None

    def problems(self, kind: Kind, ref: ProviderRef) -> list[str]:
        try:
            return self.get(kind, ref.provider).problems(ref)
        except ProviderError as e:
            return [str(e)]

    def check_spec(self, spec: AgentSpec) -> list[Issue]:
        """Every provider block in the spec: installed, model given, options valid."""
        issues: list[Issue] = []
        for path, kind, ref in _provider_blocks(spec):
            issues.extend(Issue("error", path, msg) for msg in self.problems(kind, ref))
        return issues


def _provider_blocks(spec: AgentSpec) -> Iterator[tuple[Path, Kind, ProviderRef]]:
    voice = spec.spec.voice
    base: Path = ("spec", "voice")
    for kind in KINDS:
        yield (*base, kind), kind, getattr(voice, kind)
        for i, ref in enumerate(getattr(voice.fallbacks, kind)):
            yield (*base, "fallbacks", kind, i), kind, ref
        for locale, override in voice.overrides.items():
            ref = getattr(override, kind)
            if ref is not None:
                yield (*base, "overrides", locale, kind), kind, ref
