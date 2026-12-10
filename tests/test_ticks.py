import calendar

from droidmetrics.ticks import time_ticks

NOON = calendar.timegm((2026, 12, 10, 12, 0, 3))


def test_minute_ticks_are_aligned_to_the_clock():
    ticks = time_ticks(0, 600, 800, NOON, 0)
    assert len(ticks) == 10
    assert ticks[0] == (57, "12:01")
    assert ticks[-1] == (597, "12:10")


def test_labels_use_the_local_offset():
    assert time_ticks(0, 600, 800, NOON, 7200)[0] == (57, "14:01")


def test_short_spans_show_seconds():
    ticks = time_ticks(0, 60, 800, NOON, 0)
    assert ticks[0] == (7, "12:00:10")
    assert [label for _, label in ticks][:3] == ["12:00:10", "12:00:20", "12:00:30"]


def test_long_spans_use_round_half_hours():
    labels = [label for _, label in time_ticks(0, 18000, 900, NOON, 0)]
    assert labels and all(label.endswith((":00", ":30")) for label in labels)


def test_no_span_no_ticks():
    assert time_ticks(5, 5, 800, NOON, 0) == []
