"""Runs adb and gathers parsed snapshots. Everything here blocks, so call it off the UI thread."""

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import kills, parsers


class AdbError(Exception):
    pass


class AdbNotFound(AdbError):
    pass


def find_adb():
    explicit = os.environ.get("ADB")
    if explicit:
        return shutil.which(explicit)
    found = shutil.which("adb")
    if found:
        return found
    roots = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
             Path.home() / "Android/Sdk", Path.home() / "Library/Android/sdk"]
    for root in filter(None, roots):
        found = shutil.which("adb", path=str(Path(root) / "platform-tools"))
        if found:
            return found
    return None


class Adb:
    def __init__(self, path=None):
        self.path = path

    def run(self, *args, timeout=20):
        # Looked up on every call until found, so installing adb doesn't need an app restart.
        self.path = self.path or find_adb()
        if not self.path:
            raise AdbNotFound("adb was not found")
        try:
            result = subprocess.run([self.path, *args], capture_output=True, text=True,
                                    errors="replace", timeout=timeout)
        except FileNotFoundError as error:
            self.path = None
            raise AdbNotFound(str(error)) from error
        except subprocess.TimeoutExpired as error:
            raise AdbError(f"adb timed out after {timeout} s") from error
        except OSError as error:
            raise AdbError(str(error)) from error
        if result.returncode != 0:
            raise AdbError((result.stderr or result.stdout).strip()
                           or f"adb exited with {result.returncode}")
        return result.stdout

    def shell(self, serial, *args, timeout=20):
        # The device shell re-parses the command line, so every argument is quoted.
        output = self.run("-s", serial, "shell", shlex.join(map(str, args)), timeout=timeout)
        if output.startswith(("Permission Denial", "Can't find service")):
            raise AdbError(output.splitlines()[0])
        return output

    def devices(self):
        return parsers.parse_devices(self.run("devices", "-l", timeout=10))

    def processes(self, serial):
        return parsers.parse_ps(self.shell(serial, "ps", "-A", "-o", parsers.PS_COLUMNS))

    def swaps(self, serial):
        # sh expands the glob on the device; "; true" tolerates processes exiting mid-read.
        script = "grep -H '^VmSwap:' /proc/[0-9]*/status 2>/dev/null; true"
        return parsers.parse_swap_by_pid(self.shell(serial, "sh", "-c", script))

    def sdk_version(self, serial):
        text = self.shell(serial, "getprop", "ro.build.version.sdk").strip()
        return int(text) if text.isdigit() else None

    def meminfo(self, serial, process):
        results = parsers.parse_meminfo(
            self.shell(serial, "dumpsys", "meminfo", process.pid, timeout=30))
        if not results:
            return None
        memory = results[0]
        memory.pid = memory.pid or process.pid
        memory.name = memory.name or process.name
        return memory

    def system_meminfo(self, serial):
        # Only the unscoped dump contains the device-wide totals; it is slow, so poll it rarely.
        return parsers.parse_system_meminfo(
            self.shell(serial, "dumpsys", "meminfo", timeout=90))

    def cpuinfo(self, serial):
        return parsers.parse_cpuinfo(self.shell(serial, "dumpsys", "cpuinfo"))

    def battery(self, serial):
        return parsers.parse_battery(self.shell(serial, "dumpsys", "battery"))

    def thermal(self, serial):
        return parsers.parse_thermal(self.shell(serial, "dumpsys", "thermalservice"))

    def activity_processes(self, serial, package):
        return parsers.parse_activity_processes(
            self.shell(serial, "dumpsys", "activity", "processes", package))

    def activity_services(self, serial, package):
        return parsers.parse_activity_services(
            self.shell(serial, "dumpsys", "activity", "services", package))

    def exit_info(self, serial, package):
        return parsers.parse_exit_info(
            self.shell(serial, "dumpsys", "activity", "exit-info", package))

    def procstats(self, serial, package, hours):
        return parsers.parse_procstats(
            self.shell(serial, "dumpsys", "procstats", "--hours", hours, package, timeout=60))

    def phone_memory(self, serial, hours, fallback_package=None):
        # The system section prints for any package; "android" keeps the dump small.
        for package in ("android", fallback_package):
            if package:
                found = parsers.parse_procstats_system(self.shell(
                    serial, "dumpsys", "procstats", "--hours", hours, package, timeout=60))
                if found:
                    return found
        return {}

    def kill_history(self, serial):
        found, errors = [], []
        try:
            found += kills.parse_exit_records(
                self.shell(serial, "dumpsys", "activity", "exit-info", timeout=30))
        except AdbError as error:
            errors.append(f"exit records: {error}")
        # Filtered on the phone so a busy log isn't copied over Wi-Fi.
        script = (f"logcat -d -v epoch -b main,system,events 2>/dev/null"
                  f" | grep -E '{kills.LOG_PATTERN}'; true")
        try:
            found += kills.parse_kill_log(self.shell(serial, "sh", "-c", script, timeout=30))
        except AdbError as error:
            errors.append(f"log: {error}")
        if errors and not found:
            raise AdbError("; ".join(errors))
        return kills.merge(found)

    def kill(self, serial, pid):
        try:
            self.shell(serial, "kill", pid)
        except AdbError as error:
            if "not permitted" not in str(error).lower():
                raise
            # adb's shell user can only signal its own processes; su covers rooted phones.
            try:
                self.shell(serial, "su", "-c", f"kill {int(pid)}")
            except AdbError:
                raise AdbError("Android only lets adb kill another app's process on a rooted "
                               "phone. Force stop or restart the app instead.") from error

    def force_stop(self, serial, package):
        self.shell(serial, "am", "force-stop", package)

    def restart(self, serial, package):
        self.force_stop(serial, package)
        output = self.shell(serial, "monkey", "-p", package,
                            "-c", "android.intent.category.LAUNCHER", "1")
        if "aborted" in output:
            raise AdbError(f"{package} was stopped but has no launcher screen to start again")

    def pair(self, address, code):
        return self.run("pair", address, code, timeout=30).strip()

    def connect(self, address):
        return self.run("connect", address, timeout=30).strip()


@dataclass(frozen=True)
class Target:
    """Selected by name rather than pid, so a restarted process is picked up again."""

    name: str
    whole_package: bool = False
    pid: int | None = None
    cmdline: str | None = None  # tells apart native processes sharing a name, e.g. python3

    def matches(self, processes):
        if self.whole_package:
            return [p for p in processes if p.package == self.name]
        named = [p for p in processes if p.name == self.name
                 and self.cmdline in (None, p.cmdline)]
        exact = [p for p in named if p.pid == self.pid]
        return exact or named[:1]


@dataclass
class Entry:
    key: str
    target: Target
    title: str
    detail: str
    rss: int
    is_app: bool
    group: str
    group_name: str
    group_rss: int
    child: bool
    search_text: str
    pids: tuple

    def matches(self, query):
        if query.isdigit():
            return int(query) in self.pids
        return query in self.search_text


def _native_title(process):
    arguments = process.cmdline.split()[1:]
    if process.name.startswith(("python", "node", "java", "sh", "bash", "perl")):
        script = next((a for a in arguments if not a.startswith("-")), None)
        if script:
            return f"{process.name} {script.rsplit('/', 1)[-1]}"
    return process.name


def tree_order(nodes):
    """(position, depth) per pid for (pid, parent pid, sort key) nodes; parents come first."""
    pids = {pid for pid, _, _ in nodes}
    children = {}
    for node in nodes:
        children.setdefault(node[1] if node[1] in pids else None, []).append(node)
    order = {}

    def walk(parent, depth):
        for pid, _, _ in sorted(children.get(parent, []), key=lambda n: n[2]):
            order[pid] = (len(order), depth)
            walk(pid, depth + 1)

    walk(None, 0)
    return order


def list_entries(processes):
    """One row per app or native process; apps with several processes also get child rows."""
    groups = {}
    for process in processes:
        key = process.package or process.owner or f"pid {process.pid}"
        groups.setdefault(key, []).append(process)
    entries = []
    for group, members in groups.items():
        first = members[0]
        package = first.package or first.owner
        name = package or _native_title(first)
        total = sum(p.rss for p in members)
        text = " ".join([name, *(p.cmdline for p in members)]).lower()
        pids = tuple(p.pid for p in members)
        shared = (package is not None, group, name, total)

        def entry(key, target, title, detail, rss, child):
            return Entry(key, target, title, detail, rss, *shared, child, text, pids)

        if not package:
            target = Target(first.name, pid=first.pid, cmdline=first.cmdline)
            entries.append(entry(group, target, name, f"pid {first.pid}", total, False))
            continue
        detail = f"{len(members)} processes" if len(members) > 1 else f"pid {first.pid}"
        entries.append(entry(group, Target(package, whole_package=True), name, detail,
                             total, False))
        if len(members) > 1:
            for process in members:
                if process.package:
                    suffix = process.name[len(package):] or "main process"
                else:
                    suffix = _native_title(process)
                target = Target(process.name, pid=process.pid, cmdline=process.cmdline)
                entries.append(entry(f"pid {process.pid}", target, suffix,
                                     f"pid {process.pid}", process.rss, True))
    return entries


@dataclass
class GroupTotals:
    count: int
    rss: int
    swap: int
    pss: int | None
    pss_missing: int  # started after the last full meminfo, so not in pss
    largest: list  # (title, pid, RSS + swap, PSS or None)


def group_totals(processes, package, swap_by_pid, pss_by_pid, top=5):
    members = [p for p in processes if package in (p.package, p.owner)]
    swap = {p.pid: swap_by_pid.get(p.pid, 0) for p in members}
    known = [pss_by_pid[p.pid] for p in members if p.pid in pss_by_pid]
    largest = sorted(members, key=lambda p: -(p.rss + swap[p.pid]))[:top]
    return GroupTotals(
        len(members), sum(p.rss for p in members), sum(swap.values()),
        sum(known) if pss_by_pid else None, len(members) - len(known) if pss_by_pid else 0,
        [(p.short_name if p.package else _native_title(p), p.pid, p.rss + swap[p.pid],
          pss_by_pid.get(p.pid)) for p in largest])


@dataclass
class Snapshot:
    devices: list = field(default_factory=list)
    serial: str | None = None
    processes: list | None = None
    swap_by_pid: dict = field(default_factory=dict)
    selected: list = field(default_factory=list)
    compared: list = field(default_factory=list)
    memory: dict = field(default_factory=dict)  # pid -> ProcessMemory
    cpu: object = None
    battery: object = None
    thermal: object = None
    states: list | None = None
    services: list | None = None
    exits: list | None = None
    sdk: int | None = None
    adb_missing: bool = False
    errors: list = field(default_factory=list)


def choose_serial(devices, preferred):
    if any(d.serial == preferred for d in devices):
        return preferred
    ready = [d for d in devices if d.state == "device"]
    chosen = ready or devices
    return chosen[0].serial if chosen else None


def collect(adb, serial, target, wants, compare=None):
    """A failing section is recorded and the others still run."""
    snapshot = Snapshot()

    def attempt(label, function, *args):
        try:
            return function(*args)
        except AdbNotFound:
            raise
        except AdbError as error:
            snapshot.errors.append(f"{label}: {error}")
            return None

    try:
        snapshot.devices = attempt("devices", adb.devices) or []
        snapshot.serial = serial = choose_serial(snapshot.devices, serial)
        device = next((d for d in snapshot.devices if d.serial == serial), None)
        if device is None or device.state != "device":
            return snapshot
        snapshot.processes = attempt("ps", adb.processes, serial)
        try:
            snapshot.swap_by_pid = adb.swaps(serial)
        except AdbNotFound:
            raise
        except AdbError:
            pass  # unreadable swap just leaves the RSS + swap sort on plain RSS
        if target and snapshot.processes is not None:
            snapshot.selected = target.matches(snapshot.processes)
            if compare:
                snapshot.compared = [p for p in compare.matches(snapshot.processes)
                                     if p not in snapshot.selected]
            for process in snapshot.selected + snapshot.compared:
                memory = attempt(f"meminfo {process.pid}", adb.meminfo, serial, process)
                if memory:
                    snapshot.memory[process.pid] = memory
        if "cpu" in wants or snapshot.selected:
            snapshot.cpu = attempt("cpuinfo", adb.cpuinfo, serial)
        if "device" in wants:
            snapshot.battery = attempt("battery", adb.battery, serial)
            snapshot.thermal = attempt("thermalservice", adb.thermal, serial)
        if "state" in wants:
            package = next((p.package for p in snapshot.selected if p.package), None)
            if package:
                snapshot.sdk = attempt("getprop", adb.sdk_version, serial)
                snapshot.states = attempt("activity processes",
                                          adb.activity_processes, serial, package)
                snapshot.services = attempt("activity services",
                                            adb.activity_services, serial, package)
                # ApplicationExitInfo was added in Android 11 (API 30).
                if (snapshot.sdk or 0) >= 30:
                    snapshot.exits = attempt("exit-info", adb.exit_info, serial, package)
    except AdbNotFound:
        snapshot.adb_missing = True
    return snapshot
