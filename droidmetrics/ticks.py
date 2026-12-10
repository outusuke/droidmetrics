import math
import time

STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200,
         86400)


def time_ticks(first, last, pixels, wall_offset, utc_offset, min_gap=80):
    """(seconds after first, clock label) pairs aligned to round local times."""
    span = last - first
    if span <= 0 or pixels <= 0:
        return []
    step = next((s for s in STEPS if s * pixels / span >= min_gap), STEPS[-1])
    pattern = "%H:%M" if step >= 60 else "%H:%M:%S"
    start = first + wall_offset
    tick = math.ceil((start + utc_offset) / step) * step - utc_offset
    ticks = []
    while tick - wall_offset <= last:
        ticks.append((tick - start, time.strftime(pattern, time.gmtime(tick + utc_offset))))
        tick += step
    return ticks
