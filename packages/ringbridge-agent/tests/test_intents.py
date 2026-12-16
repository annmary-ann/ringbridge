"""Global intents: what the caller said that every step must act on (#17)."""

from __future__ import annotations

import pytest

from ringbridge_agent.graph.intents import Intent, detect, emergency_say


@pytest.mark.parametrize(
    ("said", "intent"),
    [
        # a person
        ("Can I speak to a person please?", "human"),
        ("I want to talk to someone at the front desk.", "human"),
        ("Just connect me to the receptionist.", "human"),
        ("Transfer me to a real person.", "human"),
        ("I'd like to speak to a human.", "human"),
        ("Real person, please.", "human"),
        ("Kisi insaan se baat karni hai.", "human"),
        ("I need someone to look at my tooth.", None),  # wants care, not a transfer
        ("I don't need to talk to a person, you're fine.", None),
        ("No need for a human, thanks.", None),
        # opt-out
        ("Please stop calling me.", "opt_out"),
        ("Don't call me again.", "opt_out"),
        ("Take my number off your list.", "opt_out"),
        ("Remove me from your calling list, I want a person.", "opt_out"),  # opt-out wins
        ("Mujhe phone mat karo.", "opt_out"),
        ("Do not call this number again.", "opt_out"),
        ("Can you call me back later?", None),
        # are you a robot?
        ("Are you a robot?", "robot"),
        ("Am I talking to a real person?", "robot"),
        ("Is this a recording", "robot"),  # speech-to-text drops the "?"
        ("Wait, are you human?", "robot"),
        ("Kya aap robot ho?", "robot"),
        ("Is this the clinic?", None),
        ("You're a person who knows the schedule. When are you open?", None),
        # emergency
        ("My gum is bleeding and won't stop.", "emergency"),
        ("The bleeding just doesn't stop.", "emergency"),
        ("My father has chest pain and can't breathe.", "emergency"),
        ("This is an emergency!", "emergency"),
        ("I think he's unconscious.", "emergency"),
        ("I had some bleeding after brushing but it stopped.", None),
        ("I'd like a cleaning tomorrow morning.", None),
    ],
)
def test_detect(said: str, intent: Intent | None) -> None:
    assert detect(said) == intent


def test_an_emergency_outranks_everything() -> None:
    assert detect("Stop calling me, this is an emergency, get me a person!") == "emergency"


@pytest.mark.parametrize(
    ("language", "number"),
    [("en-IN", "112"), ("hi-IN", "112"), ("en-US", "911"), ("en-GB", "999"), ("ml", None)],
)
def test_the_emergency_number_follows_the_agents_country(language: str, number: str | None) -> None:
    said = emergency_say(language)
    assert said.startswith("That sounds urgent.")
    assert f"call {number or 'your local emergency number'}." in said
