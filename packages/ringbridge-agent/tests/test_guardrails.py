"""`confirm_before` enforced in code (#17): the classifier, the read-back check, the gate."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from ringbridge_agent.graph.guardrails import (
    ConfirmGate,
    classify,
    key_of,
    mentions_time,
    read_back_in,
    readback,
)

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=IST)  # Monday afternoon
BOOK = "calendar.book"
GUARDED = {BOOK, "calendar.reschedule", "calendar.cancel"}
NINE = {"date": "2027-01-05", "time": "09:00", "name": "Priya Nair", "service": "cleaning"}


def gate() -> ConfirmGate:
    return ConfirmGate(readback(IST, lambda: NOW))


@pytest.mark.parametrize(
    "text",
    ["Yes", "yes please", "Yeah, that's right.", "Sure, go ahead", "OK", "Correct!",
     "Perfect, thank you", "Yes, no problem", "yes, cancel it", "Haan ji", "theek hai",
     "bilkul", "That's it, book it"],
)  # fmt: skip
def test_a_plain_yes(text: str) -> None:
    assert classify(text) == "yes"


@pytest.mark.parametrize(
    "text",
    ["No", "Sure... actually, wait", "Yes but make it 10", "Hmm, let me think",
     "Hold on", "Not that one", "Okay, actually Wednesday instead", "no, that's wrong",
     "Rather 11", "Don't book it yet", "nahi", "ruko ek minute", "one sec"],
)  # fmt: skip
def test_hedges_and_changes_are_not_a_yes(text: str) -> None:
    assert classify(text) == "no"


@pytest.mark.parametrize("text", ["What time was that?", "Priya Nair", "", "um... 9?"])
def test_anything_else_is_unclear(text: str) -> None:
    assert classify(text) in ("unclear", "no")
    assert classify(text) != "yes"


@pytest.mark.parametrize(
    ("text", "at", "said"),
    [
        ("Tomorrow at 9 am, shall I book it?", time(9), True),
        ("9:00 tomorrow?", time(9), True),
        ("nine o'clock, okay?", time(9), True),
        ("Tomorrow at 9:30 am, shall I book it?", time(9), False),  # a different time
        ("Tuesday at 10:30 am, is that right?", time(10, 30), True),
        ("half past ten on Tuesday?", time(10, 30), True),
        ("10.30?", time(10, 30), True),
        ("Shall I book it for 4 pm?", time(16), True),
        ("Shall I book it for 14:00?", time(14), True),
        ("quarter to five?", time(16, 45), True),
        ("Shall I book it?", time(9), False),  # no time at all
    ],
)
def test_mentions_time(text: str, at: time, said: bool) -> None:
    assert mentions_time(text, at) is said


def test_a_read_back_is_a_question_naming_what_will_happen() -> None:
    assert read_back_in("Priya, cleaning, tomorrow at 9 am. Shall I book that?", BOOK, NINE)
    assert not read_back_in("Booking tomorrow at 9 am.", BOOK, NINE)  # not a question
    assert not read_back_in("Which time suits you: 9 or 9:30?", BOOK, NINE | {"time": "11:00"})
    # A choice is not a read-back, even if the chosen time is in it (seen with qwen3:4b).
    five = NINE | {"time": "17:00"}
    offer = "I found two slots for Wednesday: 5 PM and 5:30 PM. Which one would you like, Kiran?"
    assert not read_back_in(offer, BOOK, five)
    assert not read_back_in("Is 5 pm or 5:30 pm better for you?", BOOK, five)
    assert not read_back_in("What time would you prefer, 5 pm?", BOOK, five)
    assert read_back_in("Kiran Das, cleaning, Wednesday at 5 PM. Shall I book it?", BOOK, five)
    assert read_back_in("Wednesday 6 January at 5:00 pm, is that right?", BOOK, five)
    cancel = {"current_date": "2027-01-05"}
    assert read_back_in("Shall I cancel Tuesday's appointment?", "calendar.cancel", cancel)
    assert not read_back_in("Anything else?", "calendar.cancel", cancel)
    move = {"new_date": "2027-01-06", "new_time": "11:00"}
    assert read_back_in("Move it to Wednesday at 11 am?", "calendar.reschedule", move)
    assert read_back_in("Is that OK?", "crm.log_call", {})  # no read-back known: a question
    assert not read_back_in("Logged.", "crm.log_call", {})


def test_unguarded_tools_always_run() -> None:
    g = gate()
    assert g.check("calendar.availability", {"date": "2027-01-05"}, GUARDED) is None
    assert g.check(BOOK, NINE, set()) is None


def test_the_agents_own_read_back_and_a_yes_let_one_call_through() -> None:
    g = gate()
    g.agent_said("Priya Nair, a cleaning tomorrow at 9 am. Shall I book that?")
    g.caller_said("Yes please.")
    assert g.check(BOOK, NINE, GUARDED) is None
    held = g.check(BOOK, NINE, GUARDED)  # a second booking needs a second yes
    assert held is not None
    assert held.startswith("Not done yet")


def test_a_call_without_a_read_back_is_held_until_the_caller_says_yes() -> None:
    g = gate()
    g.agent_said("Which of these works: 9 or 9:30?")
    g.caller_said("9 works.")
    held = g.check(BOOK, NINE, GUARDED)
    assert held == (
        "Not done yet: calendar.book needs the caller's yes first. Read this back and ask if it "
        'is right: "Priya Nair, cleaning, tomorrow, Tuesday 5 January at 9 am". When they '
        "clearly say yes, it will be done and you will get the result; don't say it is done "
        "before then."
    )
    # Called again before the caller answered: still held.
    still = g.check(BOOK, NINE, GUARDED)
    assert still is not None
    assert "waiting for the caller's answer" in still
    assert g.take_confirmed() is None
    g.agent_said("Priya Nair, cleaning, tomorrow, Tuesday 5 January at 9 am. Is that right?")
    g.caller_said("Yes.")
    # The runtime runs the held call itself, once, then answers a repeat without running it.
    assert g.take_confirmed() == (BOOK, NINE)
    assert g.take_confirmed() is None
    g.ran(BOOK, NINE, "Booked for Priya Nair.")
    again = g.already(BOOK, NINE | {"time": "9:00"})
    assert again == (
        "Already done when the caller said yes: Booked for Priya Nair. Don't call calendar.book "
        "again for this."
    )
    assert g.already(BOOK, NINE | {"time": "10:00"}) is None
    g.caller_said("Thanks!")  # a new turn: the result no longer answers repeat calls
    assert g.already(BOOK, NINE) is None


def test_a_yes_counts_only_after_the_held_call_was_read_back() -> None:
    g = gate()
    assert g.check(BOOK, NINE, GUARDED) is not None
    g.agent_said("Done, you're booked!")  # the model ignored the hold: no read-back
    g.caller_said("Yes please.")
    assert g.take_confirmed() is None


def test_sure_actually_wait_never_books() -> None:
    """#17's done-when, at unit level: a hedge after a read-back is not a yes."""
    for answer in ("Sure... actually, wait", "Yes. Hmm, no, hold on", "Okay but not 9"):
        g = gate()
        g.agent_said("Tomorrow at 9 am, shall I book it?")
        g.caller_said(answer)
        held = g.check(BOOK, NINE, GUARDED)
        assert held is not None, answer
        g.agent_said("Okay, tomorrow at 9 am. Shall I book it?")
        g.caller_said("Yes")
        g.caller_said("wait, no")  # the latest answer counts
        assert g.check(BOOK, NINE, GUARDED) is not None, answer


def test_a_no_to_a_held_call_asks_again_with_what_they_said() -> None:
    g = gate()
    assert g.check(BOOK, NINE, GUARDED) is not None
    g.agent_said("Priya Nair, cleaning, tomorrow at 9 am. Is that right?")
    g.caller_said("No, make it 10")
    again = g.check(BOOK, NINE, GUARDED)
    assert again is not None
    assert again.startswith('Not done: the caller did not clearly say yes (they said: "No, make')


def test_a_yes_to_one_time_does_not_book_another() -> None:
    g = gate()
    g.agent_said("Tomorrow at 9 am, shall I book it?")
    g.caller_said("Yes")
    assert g.check(BOOK, NINE | {"time": "10:00"}, GUARDED) is not None


def test_keys_ignore_details_that_do_not_change_the_action() -> None:
    a = key_of(BOOK, NINE)
    assert a == key_of(BOOK, NINE | {"time": "9:00", "service": "checkup", "notes": "x"})
    assert a != key_of(BOOK, NINE | {"date": "2027-01-06"})
    assert key_of("crm.log_call", {"summary": "A"}) != key_of("crm.log_call", {"summary": "B"})


def test_read_backs_in_words() -> None:
    say = readback(IST, lambda: NOW)
    assert say(BOOK, {"date": "2027-01-07", "time": "14:30", "name": "Arjun"}) == (
        "Arjun, an appointment, Thursday 7 January at 2:30 pm"
    )
    move = {"current_date": "2027-01-05", "new_date": "2027-01-06", "new_time": "11:00"}
    assert say("calendar.reschedule", move) == (
        "move the appointment from tomorrow, Tuesday 5 January to Wednesday 6 January at 11 am"
    )
    assert say("calendar.cancel", {}) == "cancel the appointment"
    assert say("message.send", {"channel": "sms", "body": "See you at 9."}) == (
        "send a message by sms to this number: See you at 9."
    )
    assert say(BOOK, {"date": "Tuesday", "time": "9"}) == "an appointment, Tuesday at 9"


def test_a_move_can_name_the_time_it_moves_from() -> None:
    """Seen with qwen3:4b: the caller's yes to this never counted, so nothing moved."""
    args = {"new_date": "2027-01-06", "new_time": "12:00", "current_date": "2027-01-05"}
    turn = (
        "So, I'll move your appointment from Tuesday, 5 January 2027, at 10 am to Wednesday, "
        "6 January 2027, at 12 pm. Is that correct?"
    )
    assert read_back_in(turn, "calendar.reschedule", args)
    # Still not for a booking, and still not when a move offers a choice.
    assert not read_back_in(
        "From 10 am to 12 pm, shall I book it?", "calendar.book", {"time": "12:00"}
    )
    assert not read_back_in(
        "I can move it to 11 am or 12 pm, which would you like?", "calendar.reschedule", args
    )
