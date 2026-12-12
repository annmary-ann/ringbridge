from typing import Any

import pytest

from ringbridge_sim import stats


def turn(seq: int, speaker: str) -> dict[str, Any]:
    return {"seq": seq, "type": "turn", "payload": {"speaker": speaker, "text": "..."}}


def metric(seq: int, name: str, value: float) -> dict[str, Any]:
    return {"seq": seq, "type": "metric", "payload": {"name": name, "value": value}}


CALL = [
    turn(0, "agent"),  # greeting: not an exchange
    metric(1, "tts_ttfb_ms", 90),
    turn(2, "caller"),
    metric(3, "stt_ms", 120),
    metric(4, "eou_delay_ms", 700),
    turn(5, "agent"),
    metric(6, "llm_ttft_ms", 300),
    metric(7, "tts_ttfb_ms", 150),
    metric(8, "voice_to_voice_ms", 1180),
    turn(9, "caller"),
    metric(10, "eou_delay_ms", 650),
    turn(11, "agent"),
    metric(12, "llm_ttft_ms", 250),
    metric(13, "tts_ttfb_ms", 100),
    {"seq": 14, "type": "call.ended", "payload": {}},
]


def test_exchanges_pair_caller_and_agent_metrics() -> None:
    got = stats.exchanges(reversed(CALL))  # order comes from seq, not the list
    assert got == [
        {
            "stt_ms": 120,
            "eou_delay_ms": 700,
            "llm_ttft_ms": 300,
            "tts_ttfb_ms": 150,
            "voice_to_voice_ms": 1180,
        },
        {"eou_delay_ms": 650, "llm_ttft_ms": 250, "tts_ttfb_ms": 100},
    ]


def test_a_caller_turn_without_a_reply_is_dropped() -> None:
    events = [
        turn(0, "caller"),
        metric(1, "eou_delay_ms", 500),
        turn(2, "caller"),
        metric(3, "eou_delay_ms", 600),
        turn(4, "agent"),
        metric(5, "llm_ttft_ms", 10),
        turn(6, "caller"),  # the call ended before a reply
    ]
    assert stats.exchanges(events) == [{"eou_delay_ms": 600, "llm_ttft_ms": 10}]


def test_combine_adds_heard_and_overhead() -> None:
    worker = stats.exchanges(CALL)
    rows = stats.combine(worker, [1300.0, None])
    assert rows[0]["heard_ms"] == 1300
    assert rows[0]["overhead_ms"] == pytest.approx(1300 - 700 - 300 - 150)
    assert rows[0]["orchestration_ms"] == pytest.approx(1180 - 700 - 300 - 150)
    assert rows[0]["transport_ms"] == pytest.approx(1300 - 1180)
    assert "heard_ms" not in rows[1]
    assert "overhead_ms" not in rows[1]


def test_combine_ignores_replies_that_started_early_and_missing_stages() -> None:
    rows = stats.combine([{"eou_delay_ms": 500}, {"llm_ttft_ms": 1}], [-20.0, 900.0])
    assert "heard_ms" not in rows[0]
    assert rows[1]["heard_ms"] == 900
    assert "overhead_ms" not in rows[1]  # can't split it without every stage
    assert "transport_ms" not in rows[1]


def test_percentile_interpolates() -> None:
    assert stats.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert stats.percentile([5], 0.95) == 5
    assert stats.percentile([10, 0, 20], 1.0) == 20
    with pytest.raises(ValueError, match="no values"):
        stats.percentile([], 0.5)


def test_summarize_and_budget() -> None:
    rows = [{"heard_ms": float(v), "overhead_ms": float(v) / 10} for v in range(100, 1100, 100)]
    rows.append({"eou_delay_ms": 1.0})
    s = stats.summarize(rows)
    assert s.exchanges == 11
    assert s.unheard == 1
    assert s.stages["heard_ms"].n == 10
    assert s.stages["heard_ms"].p50 == 550
    assert s.stages["heard_ms"].max == 1000

    assert stats.check_budget(s, [stats.Budget("overhead_ms", 60, 100)]) == []
    missed = stats.check_budget(
        s, [stats.Budget("overhead_ms", 50, 100), stats.Budget("llm_ttft_ms", 1, 1)]
    )
    assert missed == [
        "overhead_ms p50 55 ms is over the 50 ms budget",
        "llm_ttft_ms: no measurements",
    ]


def test_markdown_table_lists_measured_stages_in_order() -> None:
    s = stats.summarize([{"overhead_ms": 40.0, "heard_ms": 900.0}])
    table = stats.markdown_table(s).splitlines()
    assert table[2].startswith("| Voice-to-voice, heard by the caller | 900 |")
    assert table[3].startswith("| Overhead")
    assert len(table) == 4
