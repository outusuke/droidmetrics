from droidmetrics.history import Block, history_blocks
from droidmetrics.parsers import ProcStat


def stat(samples, rss, pss):
    return ProcStat("a", 50, (0, pss, 0), None, (0, rss, 0) if rss else None, samples)


def test_blocks_are_differences_of_cumulative_windows():
    windows = {3: {"a": stat(10, 200, 300)}, 6: {"a": stat(30, 400, 500)},
               12: {"a": stat(30, 400, 500)}, 24: {}}
    assert history_blocks(windows, "a") == [
        Block(0, 3, 200, 300), Block(3, 6, 500, 600), Block(6, 12), Block(12, 24)]


def test_unknown_process_has_no_blocks_with_data():
    blocks = history_blocks({3: {}, 6: {}}, "a")
    assert [(b.rss, b.pss) for b in blocks] == [(None, None), (None, None)]


def test_missing_rss_keeps_pss():
    [block] = history_blocks({3: {"a": stat(4, None, 300)}}, "a")
    assert (block.rss, block.pss) == (None, 300)
