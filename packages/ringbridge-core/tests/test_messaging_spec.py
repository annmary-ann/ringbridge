"""Follow-up conditions, message templates and their publish-time checks (#22)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from ringbridge_core.connectors import ChannelRouter, ConnectorContext, Message, Registry
from ringbridge_core.connectors.errors import InvalidRequestError
from ringbridge_core.spec import load_text
from ringbridge_core.spec.expressions import ExpressionError, evaluate, names
from ringbridge_core.spec.templates import placeholders, render

DENTAL = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


# ------------------------------------------------------------------ conditions


@pytest.mark.parametrize(
    ("expr", "env", "expected"),
    [
        ("outcome == 'booked'", {"outcome": "booked"}, True),
        ("outcome in ('booked', 'rescheduled') and not urgent", {"outcome": "booked"}, True),
        ("outcome in ['booked'] and not urgent", {"outcome": "booked", "urgent": True}, False),
        ("outcome == 'no_answer' and attempt < 3", {"outcome": "no_answer", "attempt": 1}, True),
        ("urgent is true or existing_patient", {"urgent": None, "existing_patient": False}, False),
        ("urgent is not none", {"urgent": False}, True),
        ("duration_s >= 60", {"duration_s": None}, False),  # ordering against null is false
        ("1 < attempt < 3", {"attempt": 2}, True),
        ("outcome != 'booked' or True", {}, True),
    ],
)
def test_conditions(expr: str, env: dict[str, Any], expected: bool) -> None:
    assert evaluate(expr, env) is expected


@pytest.mark.parametrize(
    "expr",
    [
        "__import__('os').system('x')",
        "outcome.upper() == 'BOOKED'",
        "attempt + 1 > 2",
        "outcome[0] == 'b'",
        "lambda: 1",
        "outcome ==",
    ],
)
def test_conditions_cannot_run_code(expr: str) -> None:
    with pytest.raises(ExpressionError):
        evaluate(expr, {"outcome": "booked", "attempt": 1})


def test_condition_names() -> None:
    assert names("urgent is true or outcome in ('a', \"b\") and attempt < 3") == [
        "urgent",
        "outcome",
        "attempt",
    ]


# ------------------------------------------------------------------ templates


def test_templates_fill_only_plain_names() -> None:
    text = "Hi {caller_name}, {{literally}} booked: {appointment}. Urgent: {urgent}"
    assert placeholders(text) == ["caller_name", "appointment", "urgent"]
    filled = render(text, {"caller_name": "Asha", "appointment": None, "urgent": True})
    assert filled == "Hi Asha, {literally} booked: . Urgent: yes"


@pytest.mark.parametrize("bad", ["{caller.name}", "{0}", "{x!r}", "{name:>10}", "a } b", "{ x"])
def test_malformed_placeholders_are_refused(bad: str) -> None:
    with pytest.raises(ValueError, match=r"variable|brace"):
        placeholders(bad)


# ------------------------------------------------------------------ publish checks


def _dental(change: Any) -> list[str]:
    data = yaml.safe_load(DENTAL.read_text(encoding="utf-8"))
    change(data["spec"])
    report = load_text(yaml.safe_dump(data))
    return [f"{i.severity}: {i.dotted}: {i.message}" for i in report.issues]


def test_the_dental_example_is_clean() -> None:
    assert _dental(lambda s: None) == []


def test_template_problems_are_reported_where_they_are() -> None:
    def break_templates(spec: dict[str, Any]) -> None:
        en = spec["templates"]["booking-confirmation"]["en-IN"]
        en["sms"] = "Hi {caller_nmae}"
        en["email"] = {"body": "no subject"}
        en["whatsapp"] = {"subject": "x", "body": "y {"}
        spec["templates"]["booking-updated"]["fr-FR"] = {"sms": "Bonjour"}

    issues = _dental(break_templates)
    base = "spec.templates.booking-confirmation.en-IN"
    assert f"error: {base}.email: an email template needs a subject" in issues
    assert f"error: {base}.whatsapp.subject: only email templates have a subject" in issues
    assert any(
        i.startswith(f"error: {base}.sms.body: unknown variable {{caller_nmae}}") for i in issues
    )
    assert any(i.startswith(f"error: {base}.whatsapp.body: unmatched brace") for i in issues)
    assert (
        "warning: spec.templates.booking-updated.fr-FR: 'fr-FR' is not the default or an "
        "allowed locale; it is never used"
    ) in issues


def test_follow_up_problems_are_reported() -> None:
    def break_follow_ups(spec: dict[str, Any]) -> None:
        rules = spec["post_call"]["follow_ups"]
        rules[0]["when"] = "outcome.lower() == 'booked'"
        rules[1]["send"]["template"] = "nope"
        rules.append(
            {"when": "urgent", "send": {"channel": "email", "template": "booking-updated"}}
        )
        del spec["connectors"]["messaging"]

    issues = _dental(break_follow_ups)
    fu = "spec.post_call.follow_ups"
    assert f"error: {fu}[0].when: call is not allowed in a condition" in issues
    assert (
        f"error: {fu}[1].send.template: no template 'nope'; known: booking-confirmation, "
        "booking-updated"
    ) in issues
    assert (
        f"error: {fu}[3].send.template: template 'booking-updated' has no email text for the "
        "default locale 'en-IN'"
    ) in issues
    assert any(
        i.startswith(f"warning: {fu}[0].send: sending needs a messaging connector") for i in issues
    )


# ------------------------------------------------------------------ a connector per channel


class Sends:
    def __init__(self, *channels: str) -> None:
        self.channels = frozenset(channels)
        self.sent: list[Message] = []
        self.closed = False

    async def send(self, message: Message, *, idem_key: str) -> Any:
        self.sent.append(message)
        return idem_key

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_a_router_sends_each_channel_through_its_own_connector() -> None:
    email, sms = Sends("email"), Sends("sms", "whatsapp")
    router = ChannelRouter({"email": email, "sms": sms, "whatsapp": Sends("sms")})  # type: ignore[dict-item]
    assert router.channels == {"email", "sms"}  # whatsapp's connector can't send whatsapp
    await router.send(Message(channel="sms", to="+919800000001", body="hi"), idem_key="k")
    assert [m.channel for m in sms.sent] == ["sms"]
    with pytest.raises(InvalidRequestError, match="can't send by whatsapp"):
        await router.send(Message(channel="whatsapp", to="+919800000001", body="hi"), idem_key="k")
    await router.aclose()
    assert email.closed
    assert sms.closed


def test_a_spec_can_name_a_connector_per_channel() -> None:
    registry = Registry.discover()
    block = {
        "email": {"provider": "fake", "options": {"channels": ["email"]}},
        "sms": {"provider": "fake", "options": {"channels": ["sms"]}},
    }

    def per_channel(spec: dict[str, Any]) -> None:
        spec["connectors"]["messaging"] = block

    assert _dental(per_channel) == []
    data = yaml.safe_load(DENTAL.read_text(encoding="utf-8"))
    per_channel(data["spec"])
    spec = load_text(yaml.safe_dump(data)).spec
    assert spec is not None
    built = registry.build("messaging", spec.spec.connectors.messaging, ConnectorContext())  # type: ignore[arg-type]
    assert built.channels == {"email", "sms"}  # type: ignore[union-attr]
    assert registry.problems("calendar", spec.spec.connectors.messaging) == [  # type: ignore[arg-type]
        "only messaging can name a connector per channel, not calendar"
    ]
