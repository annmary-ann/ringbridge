"""The handoff's fixed parts (#26): the brief, reading yes or no, and opening hours."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ringbridge_agent.graph.handoff import (
    answer_of,
    brief_text,
    next_opening,
    open_now,
    spoken_number,
)
from ringbridge_core.connectors.hours import OpeningHours

IST = ZoneInfo("Asia/Kolkata")
HOURS = OpeningHours.parse({"mon-fri": "09:00-18:00", "sat": "10:00-14:00", "sun": "closed"}, IST)


def test_brief_says_who_why_and_what() -> None:
    brief = brief_text(
        caller="+919855556666",
        details={"name": "Anil", "reason": "bleeding gum", "preferred_time": None},
        reason="caller: emergency",
        said=["Hello?", "My gum has been bleeding for an hour."],
    )
    assert brief == (
        "Hello, this is the AI assistant. I have a caller on the line, Anil, calling from "
        "9 8 5 5 5, 5 6 6 6 6. It sounds urgent. They told me: reason bleeding gum. "
        'In their words: "Hello? My gum has been bleeding for an hour." '
        "Say yes to take the call, or no if you can't."
    )


def test_brief_without_anything_known() -> None:
    assert brief_text(caller=None, details={}, reason=None, said=[]) == (
        "Hello, this is the AI assistant. I have a caller on the line. "
        "Say yes to take the call, or no if you can't."
    )


def test_long_words_are_cut_at_a_word() -> None:
    brief = brief_text(caller=None, details={}, reason=None, said=["word " * 100])
    quoted = brief.split('"')[1]
    assert len(quoted) <= 300
    assert quoted.endswith("word...")


@pytest.mark.parametrize(
    ("number", "spoken"),
    [("+919855556666", "9 8 5 5 5, 5 6 6 6 6"), ("+15555550100", "5 5 5 5 5, 5 0 1 0 0"),
     ("12345", "1 2 3 4 5")],
)  # fmt: skip
def test_spoken_number(number: str, spoken: str) -> None:
    assert spoken_number(number) == spoken


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("Yes, put them through.", True),
        ("Okay, go ahead", True),
        ("haan ji", True),
        ("No, I'm with a patient.", False),
        ("Sorry, I can't right now, call them back later", False),
        ("nahi", False),
        ("Hello?", None),
        ("No, wait, yes", None),
        # A voicemail greeting must never connect the caller.
        ("Hi, you've reached Dr Rao. I can't take your call, please leave a message.", False),
        ("The person you are calling is not available. Please leave a message after the tone.",
         None),
    ],
)  # fmt: skip
def test_answer_of(text: str, answer: bool | None) -> None:
    assert answer_of(text) is answer


@pytest.mark.parametrize(
    ("now", "is_open", "next_in"),
    [
        (datetime(2027, 1, 4, 15, 0, tzinfo=IST), True, "tomorrow at 9:00"),  # Monday afternoon
        (datetime(2027, 1, 4, 7, 30, tzinfo=IST), False, "today at 9:00"),
        (datetime(2027, 1, 8, 19, 0, tzinfo=IST), False, "tomorrow at 10:00"),  # Friday evening
        (datetime(2027, 1, 9, 15, 0, tzinfo=IST), False, "on Monday at 9:00"),  # Saturday after
    ],
)
def test_hours(now: datetime, is_open: bool, next_in: str) -> None:
    assert open_now(HOURS, now) is is_open
    assert next_opening(HOURS, now) == next_in


def test_never_open() -> None:
    closed = OpeningHours({}, IST)
    assert next_opening(closed, datetime(2027, 1, 4, 15, 0, tzinfo=IST)) is None
