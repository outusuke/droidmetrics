"""Pure parsers for adb output. Sizes are kB as Android reports them; missing values are None."""

import re
from dataclasses import dataclass, field


def _int(text):
    if text is None:
        return None
    try:
        return int(str(text).replace(",", ""))
    except ValueError:
        return None


def _float(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value == value else None  # drops NaN


def _bool(text):
    return {"true": True, "false": False}.get(text)


def _find(pattern, text, flags=re.M):
    match = re.search(pattern, text, flags)
    return match.group(1) if match else None


@dataclass
class DeviceInfo:
    serial: str
    state: str
    model: str | None = None

    @property
    def label(self):
        name = self.model.replace("_", " ") if self.model else self.serial
        if self.serial.startswith("emulator-"):
            link = "Emulator"
        elif ":" in self.serial or "_adb-tls" in self.serial:
            link = "Wi-Fi"
        else:
            link = "USB"
        return f"{name} ({link})"


def parse_devices(text):
    devices = []
    listing = False
    for line in text.splitlines():
        if line.startswith("List of devices"):
            listing = True
            continue
        parts = line.split()
        if not listing or len(parts) < 2 or line.startswith("*"):
            continue
        state = "no permissions" if parts[1] == "no" else parts[1]
        devices.append(DeviceInfo(parts[0], state, _find(r"\bmodel:(\S+)", line)))
    return devices


@dataclass
class Process:
    pid: int
    rss: int | None
    name: str
    cmdline: str
    from_zygote: bool = False
    owner: str | None = None  # app a native process runs as, e.g. python3 under com.termux
    uid: int | None = None
    ppid: int | None = None

    @property
    def package(self):
        # Android HAL daemons have dotted names too; only apps are forked from a zygote.
        base = self.name.split(":")[0]
        return base if self.from_zygote and "." in base else None

    @property
    def short_name(self):
        if not self.package:
            return self.name
        return self.name[len(self.package):] or "main process"


PS_COLUMNS = "PID,PPID,UID,RSS,ARGS"


def parse_ps(text):
    rows = []
    for line in text.splitlines():
        match = re.match(r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\S.*?)\s*$", line)
        if match:
            rows.append((int(match[1]), int(match[2]), int(match[3]), int(match[4]), match[5]))
    zygotes = {pid for pid, _, _, _, cmdline in rows
               if re.match(r"\S*(zygote(64)?|usap(32|64))$", cmdline.split()[0])}
    processes, uids = [], {}
    for pid, parent, uid, rss, cmdline in rows:
        # Kernel threads, and our own ps, which would otherwise be a "new" process every refresh.
        if rss == 0 or cmdline.startswith("[") or cmdline.endswith(PS_COLUMNS):
            continue
        name = cmdline.split()[0].rsplit("/", 1)[-1]
        process = Process(pid, rss, name, cmdline, parent in zygotes, uid=uid, ppid=parent)
        processes.append((uid, process))
        if process.package:
            uids.setdefault(uid, set()).add(process.package)
    # Below 10000 are system uids that many packages share.
    for uid, process in processes:
        if not process.package and uid >= 10000:
            process.owner = _uid_owner(uids.get(uid, ()))
    return [process for _, process in processes]


def _uid_owner(packages):
    # Plugins like com.termux.api share their app's uid; the base package owns the natives.
    base = min(packages, key=len, default=None)
    if base and all(p == base or p.startswith(base + ".") for p in packages):
        return base
    return None


@dataclass
class ProcessMemory:
    pid: int | None = None
    name: str | None = None
    pss_total: int | None = None
    private_dirty: int | None = None
    private_clean: int | None = None
    swap_pss: int | None = None
    swap: int | None = None  # only on kernels without SwapPss
    rss_total: int | None = None
    java_heap: int | None = None
    native_heap: int | None = None
    code: int | None = None
    stack: int | None = None
    graphics: int | None = None
    private_other: int | None = None
    system: int | None = None
    summary_rss: dict = field(default_factory=dict)

    @property
    def swapped(self):
        return self.swap_pss if self.swap_pss is not None else self.swap

    @property
    def resident_plus_swapped(self):
        if self.rss_total is None or self.swapped is None:
            return None
        return self.rss_total + self.swapped


_SUMMARY_FIELDS = {
    "Java Heap": "java_heap",
    "Native Heap": "native_heap",
    "Code": "code",
    "Stack": "stack",
    "Graphics": "graphics",
    "Private Other": "private_other",
    "System": "system",
}


def _table_columns(top, bottom):
    """Column names come from the two header lines, so extra or absent columns don't shift values."""
    return [f"{a} {b}".lower() for a, b in zip(top.split(), bottom.split())]


def _parse_meminfo_block(block, memory):
    lines = block.splitlines()
    columns, totals = [], {}
    in_summary = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not columns and stripped.startswith("Pss ") and index + 1 < len(lines):
            columns = _table_columns(stripped, lines[index + 1])
        elif stripped == "App Summary":
            in_summary = True
        elif not in_summary and re.match(r"TOTAL\s+\d", stripped):
            totals = dict(zip(columns, map(int, re.findall(r"\d+", stripped))))
        elif in_summary:
            match = re.match(r"([A-Z][A-Za-z ]+):\s*(\d+)(?:\s+(\d+))?$", stripped)
            if match and match[1] in _SUMMARY_FIELDS:
                setattr(memory, _SUMMARY_FIELDS[match[1]], int(match[2]))
                if match[3]:
                    memory.summary_rss[_SUMMARY_FIELDS[match[1]]] = int(match[3])

    def column(*prefixes):
        return next((v for k, v in totals.items() if k.startswith(prefixes)), None)

    def summary_total(label):
        return _int(_find(rf"\b{label}:\s*(\d+)", block))

    def first(*values):
        return next((v for v in values if v is not None), None)

    memory.pss_total = first(summary_total("TOTAL PSS"), column("pss total"), summary_total("TOTAL"))
    memory.rss_total = first(summary_total("TOTAL RSS"), column("rss"))
    memory.private_dirty = column("private dirty")
    memory.private_clean = column("private clean")
    memory.swap_pss = first(summary_total("TOTAL SWAP PSS"), column("swappss"))
    if memory.swap_pss is None:
        memory.swap = first(summary_total(r"TOTAL SWAP \(KB\)"), column("swap"))
    return memory


def parse_meminfo(text):
    headers = list(re.finditer(r"\*\* MEMINFO in pid (\d+) \[(.*?)\] \*\*", text))
    if not headers:
        # Native processes are dumped without the "** MEMINFO" banner.
        memory = _parse_meminfo_block(text, ProcessMemory())
        found = memory.pss_total is not None or memory.rss_total is not None
        return [memory] if found else []
    results = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        memory = ProcessMemory(pid=int(header[1]), name=header[2])
        results.append(_parse_meminfo_block(text[header.end():end], memory))
    return results


def parse_swap_by_pid(text):
    return {int(m[1]): int(m[2])
            for m in re.finditer(r"^/proc/(\d+)/status:VmSwap:\s*(\d+)\s*kB", text, re.M)}


@dataclass
class SystemMemory:
    total: int | None = None
    free: int | None = None
    cached_pss: int | None = None
    cached_kernel: int | None = None
    truly_free: int | None = None
    used: int | None = None
    used_pss: int | None = None
    kernel: int | None = None
    lost: int | None = None
    zram_physical: int | None = None
    zram_in_swap: int | None = None
    swap_total: int | None = None
    status: str | None = None
    pss_by_pid: dict = field(default_factory=dict)


def parse_pss_by_process(text):
    section = _find(r"^Total PSS by process:\n((?:[ \t]+\S.*\n?)*)", text) or ""
    sizes = {}
    for line in section.splitlines():
        match = re.match(r"\s*([\d,]+)K: .*\(pid (\d+)", line)
        if match:
            sizes[int(match[2])] = _int(match[1])
    return sizes


def parse_system_meminfo(text):
    size = r"(-?[\d,]+)\s*(?:K|kB)"

    def value(pattern):
        return _int(_find(pattern.replace("N", size), text))

    return SystemMemory(
        total=value(r"Total RAM:\s*N"),
        status=_find(r"Total RAM:.*\(status (\w+)", text),
        free=value(r"Free RAM:\s*N"),
        cached_pss=value(r"Free RAM:.*?N cached pss"),
        cached_kernel=value(r"Free RAM:.*?N cached kernel"),
        truly_free=value(r"Free RAM:.*?N free\)"),
        used=value(r"Used RAM:\s*N"),
        used_pss=value(r"Used RAM:.*?N used pss"),
        kernel=value(r"Used RAM:.*?N kernel\)"),
        lost=value(r"Lost RAM:\s*N"),
        zram_physical=value(r"ZRAM:\s*N physical"),
        zram_in_swap=value(r"ZRAM:.*?N in swap"),
        swap_total=value(r"ZRAM:.*?N total swap"),
        pss_by_pid=parse_pss_by_process(text),
    )


@dataclass
class CpuLoad:
    pid: int
    name: str
    total: float
    user: float | None = None
    kernel: float | None = None


@dataclass
class CpuWindow:
    start_ms_ago: int | None
    end_ms_ago: int | None
    processes: dict = field(default_factory=dict)  # pid -> CpuLoad
    total: float | None = None


@dataclass
class CpuInfo:
    load: tuple | None = None
    windows: list = field(default_factory=list)


def parse_cpuinfo(text):
    info = CpuInfo()
    load = re.search(r"^Load:\s*([\d.]+)\s*/\s*([\d.]+)\s*/\s*([\d.]+)", text, re.M)
    if load:
        info.load = tuple(float(v) for v in load.groups())
    window = None
    for line in text.splitlines():
        header = re.match(r"CPU usage from (\d+)ms to (\d+)ms (ago|later)", line)
        if header:
            sign = 1 if header[3] == "ago" else -1
            window = CpuWindow(sign * int(header[1]), sign * int(header[2]))
            info.windows.append(window)
            continue
        if window is None:
            continue
        total = re.match(r"\s*([\d.]+)% TOTAL:", line)
        if total:
            window.total = float(total[1])
            continue
        # Per-thread rows are indented further and are ignored.
        row = re.match(r" {0,2}(?:[+-] ?)?([\d.]+)% (\d+)/(.+?): (.*)", line)
        if row:
            pid = int(row[2])
            window.processes[pid] = CpuLoad(
                pid, row[3], float(row[1]),
                _float(_find(r"([\d.]+)% user", row[4])),
                _float(_find(r"([\d.]+)% kernel", row[4])),
            )
    return info


BATTERY_STATUS = {1: "Unknown", 2: "Charging", 3: "Discharging", 4: "Not charging", 5: "Full"}
BATTERY_HEALTH = {1: "Unknown", 2: "Good", 3: "Overheat", 4: "Dead", 5: "Over voltage",
                  6: "Failure", 7: "Cold"}


@dataclass
class Battery:
    level: float | None = None
    temperature_c: float | None = None
    voltage_mv: int | None = None
    status: str | None = None
    health: str | None = None
    power_sources: list | None = None


def parse_battery(text):
    def value(key):
        return _find(rf"^\s*{key}:\s*(\S+)\s*$", text)

    level, scale = _int(value("level")), _int(value("scale"))
    temperature = _int(value("temperature"))
    powered = {name: _bool(value(f"{name} powered")) for name in ("AC", "USB", "Wireless", "Dock")}
    known = any(v is not None for v in powered.values())
    return Battery(
        level=level * 100 / scale if level is not None and scale else level,
        temperature_c=temperature / 10 if temperature is not None else None,
        voltage_mv=_int(value("voltage")),
        status=BATTERY_STATUS.get(_int(value("status"))),
        health=BATTERY_HEALTH.get(_int(value("health"))),
        power_sources=[name for name, on in powered.items() if on] if known else None,
    )


THERMAL_STATUS = ["None", "Light", "Moderate", "Severe", "Critical", "Emergency", "Shutdown"]
THERMAL_TYPES = {0: "CPU", 1: "GPU", 2: "Battery", 3: "Skin", 4: "USB port",
                 5: "Power amplifier", 6: "BCL voltage", 7: "BCL current", 8: "BCL percentage",
                 9: "NPU", 10: "TPU", 11: "Display", 12: "Modem", 13: "SoC", 14: "Wi-Fi",
                 15: "Camera", 16: "Flashlight", 17: "Speaker", 18: "Ambient", 19: "Pogo"}


def thermal_status_name(status):
    if status is None or not 0 <= status < len(THERMAL_STATUS):
        return None
    return THERMAL_STATUS[status]


@dataclass
class Temperature:
    name: str
    value_c: float | None
    type: str | None
    status: int | None


@dataclass
class Thermal:
    status: int | None = None
    temperatures: list = field(default_factory=list)
    source: str | None = None


def parse_thermal(text):
    thermal = Thermal(status=_int(_find(r"^\s*Thermal Status:\s*(\d+)", text)))
    sections, current = {}, None
    for line in text.splitlines():
        if line and not line[0].isspace():
            current = line.strip()
            continue
        item = re.search(r"\bTemperature\{(.*)\}", line)
        if not item or current is None:
            continue
        fields = dict(re.findall(r"(m\w+)=([^,}]*)", item[1]))
        sections.setdefault(current, []).append(Temperature(
            name=fields.get("mName", "?"),
            value_c=_float(fields.get("mValue")),
            type=THERMAL_TYPES.get(_int(fields.get("mType"))),
            status=_int(fields.get("mStatus")),
        ))
    for header, source in (("Current temperatures from HAL:", "HAL"),
                           ("Cached temperatures:", "cached")):
        if sections.get(header):
            thermal.temperatures, thermal.source = sections[header], source
            break
    return thermal


# Android 11 and later; earlier releases number these differently.
PROC_STATES = ["PERSISTENT", "PERSISTENT_UI", "TOP", "BOUND_TOP", "FOREGROUND_SERVICE",
               "BOUND_FOREGROUND_SERVICE", "IMPORTANT_FOREGROUND", "IMPORTANT_BACKGROUND",
               "TRANSIENT_BACKGROUND", "BACKUP", "SERVICE", "RECEIVER", "TOP_SLEEPING",
               "HEAVY_WEIGHT", "HOME", "LAST_ACTIVITY", "CACHED_ACTIVITY",
               "CACHED_ACTIVITY_CLIENT", "CACHED_RECENT", "CACHED_EMPTY"]


def oom_adj_label(adj):
    if adj is None:
        return None
    if adj < 0:
        return "System / persistent"
    for floor, label in ((900, "Cached"), (800, "B service"), (700, "Previous app"),
                         (600, "Home"), (500, "Service"), (400, "Heavy-weight"),
                         (300, "Backup"), (200, "Perceptible"), (100, "Visible")):
        if adj >= floor:
            return label
    return "Foreground" if adj == 0 else "Recently foreground"


@dataclass
class ProcessState:
    pid: int
    name: str
    oom_adj: int | None = None
    proc_state: int | None = None
    cached: bool | None = None
    empty: bool | None = None
    foreground_activities: bool | None = None
    foreground_services: bool | None = None
    raw: str = ""


def parse_activity_processes(text):
    header = re.compile(r"^\s*\*(?:APP|PERS)\* UID \d+ ProcessRecord\{\S+ (\d+):([^/}]+)/")
    blocks, current = [], None
    for line in text.splitlines():
        match = header.match(line)
        if match:
            current = (int(match[1]), match[2], [line])
            blocks.append(current)
        elif line.strip() and len(line) - len(line.lstrip()) <= 2:
            current = None
        elif current:
            current[2].append(line)

    states = []
    for pid, name, lines in blocks:
        raw = "\n".join(lines)
        adj = _find(r"^\s*oom(?: adj)?:.*\bset=(-?\d+)", raw)
        services = _find(r"\b(?:mHasForegroundServices|foregroundServices|hasForegroundServices)"
                         r"=(true|false)", raw)
        states.append(ProcessState(
            pid, name,
            oom_adj=_int(adj),
            proc_state=_int(_find(r"\bcurProcState=(\d+)", raw)),
            cached=_bool(_find(r"\bcached=(true|false)", raw)),
            empty=_bool(_find(r"\bempty=(true|false)", raw)),
            foreground_activities=_bool(_find(r"\bforegroundActivities=(true|false)", raw)),
            foreground_services=_bool(services),
            raw=raw,
        ))
    return states


@dataclass
class Service:
    component: str
    process: str | None = None
    pid: int | None = None
    foreground: bool | None = None
    started: bool | None = None
    raw: str = ""


def parse_activity_services(text):
    header = re.compile(r"^\s*\* ServiceRecord\{\S+(?: u-?\d+)? ([^\s}]+)[^}]*\}", re.M)
    matches = list(header.finditer(text))
    services = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        raw = text[match.start():end].rstrip()
        app = re.search(r"^\s*app=ProcessRecord\{\S+ (\d+):([^/}]+)/", raw, re.M)
        services.append(Service(
            component=match[1],
            process=_find(r"^\s*processName=(\S+)", raw) or (app[2] if app else None),
            pid=int(app[1]) if app else None,
            foreground=_bool(_find(r"\bisForeground=(true|false)", raw)),
            started=_bool(_find(r"\b(?:startRequested|started)=(true|false)", raw)),
            raw=raw,
        ))
    return services


EXIT_LABELS = {"CRASH_NATIVE": "Native crash", "ANR": "App not responding",
               "EXIT_SELF": "Exited on its own"}


def exit_reason_label(name):
    if name is None:
        return None
    return EXIT_LABELS.get(name, name.replace("_", " ").capitalize())


@dataclass
class ExitInfo:
    timestamp: str | None = None
    pid: int | None = None
    process: str | None = None
    reason: str | None = None
    subreason: str | None = None
    status: int | None = None
    importance: int | None = None
    description: str | None = None


def parse_exit_info(text):
    blocks = re.split(r"^\s*ApplicationExitInfo\b.*$", text, flags=re.M)[1:]
    exits = []
    for block in blocks:
        description = _find(r"\bdescription=(.*?)(?=\s+state=|\s*$)", block)
        process = _find(r"\bprocess=(\S+)", block)
        exits.append(ExitInfo(
            timestamp=_find(r"\btimestamp=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", block),
            pid=_int(_find(r"\bpid=(\d+)", block)),
            process=None if process == "null" else process,
            reason=_find(r"\breason=\d+ \((\w+)\)", block),
            subreason=_find(r"\bsubreason=\d+ \((\w+)\)", block),
            status=_int(_find(r"\bstatus=(-?\d+)", block)),
            importance=_int(_find(r"\bimportance=(\d+)", block)),
            description=description if description not in (None, "", "null") else None,
        ))
    return exits


_SIZE = re.compile(r"(\d+(?:\.\d+)?)(KB|MB|GB|B)")
# procstats prints binary units.
_SIZE_KB = {"B": 1 / 1024, "KB": 1, "MB": 1024, "GB": 1024 * 1024}


@dataclass
class ProcStat:
    name: str
    running: float | None = None
    pss: tuple | None = None  # (min, average, max) in kB
    uss: tuple | None = None
    rss: tuple | None = None
    samples: int | None = None


def _procstats_sizes(text):
    values = [round(float(number) * _SIZE_KB[unit]) for number, unit in _SIZE.findall(text)]
    if len(values) == 3:
        return tuple(values)
    # Android prints one value when minimum, average and maximum are equal.
    return (values[0],) * 3 if len(values) == 1 else None


def parse_procstats(text):
    # Process lines appear twice: under their package as "* Prc name", and in the final summary.
    header = re.compile(r"^\s*\* (?:Prc )?(\S+) / (\S+) / (v\d+):\s*$")
    total = re.compile(r"^\s*TOTAL:\s*([\d.]+)%\s*\((.*?)\s+over\s+(\d+)\)")
    stats, seen, pending = [], set(), None
    for line in text.splitlines():
        if not line.strip():
            continue
        match = header.match(line)
        if match:
            pending = match.groups()
            continue
        match = total.match(line)
        if match and pending and pending not in seen:
            seen.add(pending)
            groups = match[2].split("/") + [""] * 3
            pss, uss, rss = (_procstats_sizes(g) for g in groups[:3])
            stats.append(ProcStat(pending[0], _float(match[1]), pss, uss, rss, int(match[3])))
        pending = None
    return stats


SYSTEM_FIELDS = ("Cached", "Free", "Kernel", "Native")


def _procstats_kb(text):
    match = _SIZE.search(text)
    return round(float(match[1]) * _SIZE_KB[match[2]]) if match else None


def parse_procstats_system(text):
    """Whole-phone (min, average, max) in kB, merged over screen and memory-pressure states."""
    section = _find(r"^System memory usage:\n((?:[ \t]+\S.*\n?)*)", text) or ""
    spans = {}
    for row in section.splitlines():
        match = re.match(r"\s+(\w+): (.*) min, .* avg, (.*) max\s*$", row)
        if match and match[1] in SYSTEM_FIELDS:
            low, high = _procstats_kb(match[2]), _procstats_kb(match[3])
            old = spans.get(match[1], (low, high))
            spans[match[1]] = (min(old[0], low), max(old[1], high))
    averages = {m[1]: _procstats_kb(m[2]) for m in re.finditer(
        r"^\s+(Cached|Free|Kernel|Native)\s+: (\S+) \(", text, re.M)}
    return {name: (low, averages.get(name), high) for name, (low, high) in spans.items()}
