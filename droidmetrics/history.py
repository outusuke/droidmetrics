from dataclasses import dataclass


@dataclass
class Block:
    start: int  # hours ago, newer edge
    end: int  # hours ago, older edge
    rss: float | None = None  # average in kB
    pss: float | None = None


def _average(now, before, added):
    if added <= 0 or now is None or before is None:
        return None
    value = (now - before) / added
    return value if value > 0 else None


def history_blocks(windows, name):
    """procstats windows overlap, so each block is the difference of two cumulative windows."""
    blocks, start = [], 0
    previous = (0, 0.0, 0.0)  # samples, summed RSS, summed PSS
    for hours in sorted(windows):
        stat = windows[hours].get(name)
        current = previous
        if stat and stat.samples:
            current = (stat.samples,
                       stat.rss[1] * stat.samples if stat.rss else None,
                       stat.pss[1] * stat.samples if stat.pss else None)
        added = current[0] - previous[0]
        blocks.append(Block(start, hours, _average(current[1], previous[1], added),
                            _average(current[2], previous[2], added)))
        if added > 0:
            previous = current
        start = hours
    return blocks
