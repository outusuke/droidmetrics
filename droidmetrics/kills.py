"""Why processes died: Android's exit records (apps only) merged with kills from the log."""

import re
import time
from dataclasses import dataclass

from . import parsers

# Lines in the log that mean a process was killed or crashed.
LOG_PATTERN = "PhantomProcessRecord|lowmemorykiller: Kill|am_kill|am_crash"
MERGE_SECONDS = 30


@dataclass
class Kill:
    time: float
    pid: int | None
    process: str
    uid: int | None
    reason: str
    detail: str | None = None
    rss_kb: int | None = None
    pss_kb: int | None = None
    swap_kb: int | None = None
    phantom: bool = False


def _uid(user, app_id):
    return int(user) * 100000 + 10000 + int(app_id)


def _size_kb(text):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(KB|MB|GB|B)?", text or "")
    if not match or float(match[1]) == 0:
        return None
    return round(float(match[1]) * parsers._SIZE_KB[match[2] or "B"])


def parse_exit_records(text):
    kills, package = [], None
    blocks = re.split(r"^(?=\s*(?:[Pp]ackage:|ApplicationExitInfo\b))", text, flags=re.M)
    for block in blocks:
        header = re.match(r"\s*[Pp]ackage:\s*(\S+)", block)
        if header:
            package = header[1]
            continue
        stamp = re.search(r"\btimestamp=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", block)
        if not stamp:
            continue
        info = parsers.parse_exit_info(block)[0]
        uid = re.search(r"\bpackageUid=(\d+)", block)
        detail = info.description
        if not detail and info.subreason not in (None, "UNKNOWN"):
            detail = info.subreason.replace("_", " ").lower()
        kills.append(Kill(
            time.mktime(time.strptime(stamp[1], "%Y-%m-%d %H:%M:%S")), info.pid,
            info.process or package or "?", int(uid[1]) if uid else None,
            parsers.exit_reason_label(info.reason) or "Exited", detail,
            rss_kb=_size_kb(re.search(r"\brss=(\S+)", block)[1]) if " rss=" in block else None,
            pss_kb=_size_kb(re.search(r"\bpss=(\S+)", block)[1]) if " pss=" in block else None))
    return kills


def _log_kill(seconds, message):
    match = re.search(
        r"Killing PhantomProcessRecord \{\S+ (\d+):\d+:(.+?)/u(\d+)a(\d+)\}:?\s*(.*)", message)
    if match:
        return Kill(seconds, int(match[1]), match[2].rsplit("/", 1)[-1],
                    _uid(match[3], match[4]), "Phantom process killer", match[5] or None,
                    phantom=True)
    match = re.search(r"lowmemorykiller: Kill '([^']+)' \((\d+)\), uid (\d+), "
                      r"oom_(?:score_)?adj (-?\d+) to free (\d+)kB(?: rss)?(?:, (\d+)kB swap)?"
                      r"(?:; reason: (.*))?", message)
    if match:
        detail = f"lmkd, oom_score_adj {match[4]}" + (f": {match[7]}" if match[7] else "")
        return Kill(seconds, int(match[2]), match[1], int(match[3]), "Low memory", detail,
                    rss_kb=int(match[5]), swap_kb=int(match[6]) if match[6] else None)
    match = re.search(r"am_kill\s*:\s*\[\d+,(\d+),([^,]+),(-?\d+),(.*)\]", message)
    if match:
        return Kill(seconds, int(match[1]), match[2], None, "Killed by Android",
                    f"{match[4]}, oom_adj {match[3]}")
    match = re.search(r"am_crash\s*:\s*\[(\d+),\d+,([^,]+),[^,]*,([^,]+),?(.*?)\]?$", message)
    if match:
        return Kill(seconds, int(match[1]), match[2], None, "Crash",
                    match[3] + (f": {match[4].split(',')[0]}" if match[4] else ""))
    return None


def parse_kill_log(text):
    kills = []
    for line in text.splitlines():
        match = re.match(r"\s*(\d+\.\d+)\s+\S+\s+\S+\s+\w\s+(.*)", line)
        kill = match and _log_kill(float(match[1]), match[2])
        if kill:
            kills.append(kill)
    return kills


def merge(kills):
    """One row per death: exit records and log lines about the same pid are combined."""
    merged = []
    for kill in sorted(kills, key=lambda k: k.time):
        same = next((m for m in merged if kill.pid is not None and m.pid == kill.pid
                     and abs(m.time - kill.time) <= MERGE_SECONDS), None)
        if not same:
            merged.append(kill)
            continue
        for name in ("uid", "rss_kb", "pss_kb", "swap_kb"):
            if getattr(same, name) is None:
                setattr(same, name, getattr(kill, name))
        same.phantom = same.phantom or kill.phantom
        if kill.detail and kill.detail not in (same.detail or ""):
            same.detail = f"{same.detail}; {kill.detail}" if same.detail else kill.detail
        # A specific log reason beats the exit record's generic "Other" or "Signaled".
        if same.reason in ("Other", "Signaled", "Killed by Android") and kill.reason not in (
                "Killed by Android", "Exited"):
            same.reason = kill.reason
        if "." in kill.process and "." not in same.process:
            same.process = kill.process
    return sorted(merged, key=lambda k: -k.time)


def belongs_to(kill, package, uid):
    if uid is not None and kill.uid == uid:
        return True
    return kill.process == package or kill.process.startswith(package + ":")
