"""Decisions about one call, kept free of LiveKit so they are easy to test."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ringbridge_agent.controlplane import Route
from ringbridge_agent.pipeline import Plan, check, plan
from ringbridge_agent.providers import ProviderError, Registry
from ringbridge_core.spec import AgentSpec

# Said when the agent can no longer go on. Kept short: it may be the last thing the caller hears.
APOLOGY = "Sorry, I'm having trouble right now. Please call back in a few minutes. Goodbye."


@dataclass(frozen=True)
class Numbers:
    dialled: str
    caller: str | None


def numbers_for(kind: str, attributes: Mapping[str, str], job_metadata: str) -> Numbers | None:
    """SIP calls carry the numbers as participant attributes; web calls get them from dispatch.

    `kind` is "sip" for a SIP participant, anything else otherwise.
    """
    if kind == "sip":
        dialled = attributes.get("sip.trunkPhoneNumber", "")
        return Numbers(dialled, attributes.get("sip.phoneNumber")) if dialled else None
    try:
        meta = json.loads(job_metadata or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict) or not meta.get("to_number"):
        return None
    return Numbers(str(meta["to_number"]), meta.get("from_number"))


def outbound_call_id(job_metadata: str) -> str | None:
    """An outbound call the control plane placed carries its call id in the dispatch."""
    try:
        meta = json.loads(job_metadata or "{}")
    except json.JSONDecodeError:
        return None
    if isinstance(meta, dict) and meta.get("direction") == "outbound" and meta.get("call_id"):
        return str(meta["call_id"])
    return None


@dataclass(frozen=True)
class Answer:
    spec: AgentSpec
    plan: Plan


@dataclass(frozen=True)
class Reject:
    reason: str
    detail: str = ""


def prepare(route: Route, registry: Registry) -> Answer | Reject:
    """Answer only if the control plane says so and this worker can run the agent as written.

    Everything is checked before the caller hears anything: once LiveKit SIP answers, a failure
    means a caller hearing silence. A call this worker can't serve is rejected fast instead of
    ringing until "no answer" (telephony spike, #5).
    """
    if route.action != "answer" or route.agent is None:
        return Reject(route.reason or "rejected by the control plane")
    try:
        spec = AgentSpec.model_validate(route.agent.spec)
        p = plan(spec)
    except (ValidationError, ProviderError) as e:
        return Reject("invalid_spec", str(e)[:500])
    if problems := check(p, registry):
        return Reject("provider_unavailable", "; ".join(problems)[:500])
    return Answer(spec, p)


def greeting(spec: AgentSpec) -> str:
    """The disclosure greeting. The validator makes sure there is one unless explicitly waived."""
    return spec.spec.disclosures.greeting.strip()


def metric_points(m: Any) -> list[tuple[str, float]]:
    """LiveKit Agents metrics worth keeping per call, in milliseconds."""
    kind = getattr(m, "type", "")
    if kind == "llm_metrics" and getattr(m, "ttft", -1) >= 0:
        return [("llm_ttft_ms", float(m.ttft) * 1000)]
    if kind == "tts_metrics":
        return [("tts_ttfb_ms", float(getattr(m, "ttfb", 0)) * 1000)]
    if kind == "stt_metrics" and getattr(m, "duration", 0) > 0:
        return [("stt_ms", float(m.duration) * 1000)]
    if kind == "eou_metrics":
        return [("eou_delay_ms", float(getattr(m, "end_of_utterance_delay", 0)) * 1000)]
    return []
