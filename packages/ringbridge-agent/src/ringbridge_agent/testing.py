"""The provider contract: what every provider package must pass (ADR-0016).

In a provider package's tests:

    from ringbridge_agent.testing import check_provider_contract
    from my_package import DEEPGRAM_STT

    def test_contract():
        check_provider_contract(DEEPGRAM_STT, env={"RINGBRIDGE_PROVIDER_DEEPGRAM_API_KEY": "x"})

It needs no network: building a component must not connect anywhere.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from ringbridge_agent.providers.base import ID_PATTERN, KINDS, BuildContext, ProviderFactory
from ringbridge_core.spec.models import LLMRef, ProviderRef


class ContractError(AssertionError):
    """A provider breaks the contract; the message says how."""


def _fail(factory: ProviderFactory, problem: str) -> ContractError:
    return ContractError(f"{getattr(factory, 'kind', '?')} provider '{factory.id}': {problem}")


def check_provider_contract(
    factory: ProviderFactory,
    sample: ProviderRef | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Any:
    """Check `factory` and return the component it built from `sample`."""
    if factory.kind not in KINDS:
        raise _fail(factory, f"kind must be one of {KINDS}")
    if not ID_PATTERN.match(factory.id):
        raise _fail(factory, "id must be lowercase letters, digits and '-', 2-41 characters")
    if not factory.description.strip():
        raise _fail(factory, "needs a description (shown by `ringbridge providers`)")

    schema = factory.options_schema()
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise _fail(factory, f"options_schema is not valid JSON Schema: {e.message}") from e
    if schema.get("additionalProperties") is not False:
        raise _fail(factory, "options_schema must set additionalProperties: false (typos)")

    ref_type = LLMRef if factory.kind == "llm" else ProviderRef
    ref = sample or ref_type(provider=factory.id, model="contract-test-model")
    if problems := factory.problems(ref):
        raise _fail(factory, f"rejects its own sample config: {problems}")
    typo = ref.model_copy(update={"options": {**ref.options, "no_such_option_xyz": 1}})
    if not factory.problems(typo):
        raise _fail(factory, "accepts unknown options")

    component = factory.create(ref, BuildContext(env=dict(env or {}), language="en"))
    expected = _livekit_base(factory.kind)
    if not isinstance(component, expected):
        raise _fail(factory, f"create() returned {type(component).__name__}, not {expected}")
    return component


def _livekit_base(kind: str) -> type:
    from livekit.agents import llm, stt, tts

    bases: dict[str, type] = {"stt": stt.STT, "llm": llm.LLM, "tts": tts.TTS}
    return bases[kind]
