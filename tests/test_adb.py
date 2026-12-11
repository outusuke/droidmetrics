from pathlib import Path

from droidmetrics import adb as adb_module
from droidmetrics.adb import Adb, AdbError, AdbNotFound, Target, collect, list_entries
from droidmetrics.parsers import DeviceInfo, parse_ps

SAMPLES = Path(__file__).parent / "samples"
PS = ("700 1 90000 zygote64\n20193 700 88752 dev.hacore.android:ha\n"
      "20100 700 50000 dev.hacore.android\n")


class FakeAdb(Adb):
    def __init__(self, state="device", fail=(), sdk="34"):
        super().__init__("adb")
        self.state, self.fail, self.sdk, self.commands = state, fail, sdk, []

    def run(self, *args, timeout=20):
        if args[0] == "devices":
            return f"List of devices attached\nSER {self.state}\n"
        command = args[-1]
        self.commands.append(command)
        if any(word in command for word in self.fail):
            raise AdbError("boom")
        if command.startswith("ps"):
            return PS
        if command.startswith("sh -c"):
            return "/proc/20193/status:VmSwap:\t   5700 kB\n"
        if command.startswith("getprop"):
            return self.sdk
        if "procstats" in command:
            return (SAMPLES / "procstats.txt").read_text()
        if "exit-info" in command:
            return (SAMPLES / "exit_info.txt").read_text()
        if command.startswith("dumpsys meminfo"):
            return (SAMPLES / "meminfo_ha.txt").read_text()
        return ""


def test_package_target_scopes_every_dumpsys():
    adb = FakeAdb()
    snapshot = collect(adb, None, Target("dev.hacore.android", whole_package=True), {"state"})
    assert [p.pid for p in snapshot.selected] == [20193, 20100]
    assert "dumpsys meminfo 20193" in adb.commands
    assert "dumpsys activity processes dev.hacore.android" in adb.commands
    assert "dumpsys activity services dev.hacore.android" in adb.commands
    assert "dumpsys meminfo" not in adb.commands


def test_swap_is_read_with_the_process_list():
    snapshot = collect(FakeAdb(), None, None, set())
    assert snapshot.swap_by_pid == {20193: 5700}


def test_unreadable_swap_is_not_an_error():
    snapshot = collect(FakeAdb(fail=("VmSwap",)), None, None, set())
    assert snapshot.swap_by_pid == {} and snapshot.errors == []


def test_exit_info_is_read_on_android_11_and_later():
    adb = FakeAdb()
    snapshot = collect(adb, None, Target("dev.hacore.android", whole_package=True), {"state"})
    assert "dumpsys activity exit-info dev.hacore.android" in adb.commands
    assert [e.reason for e in snapshot.exits] == ["LOW_MEMORY", "CRASH_NATIVE", "OTHER"]


def test_exit_info_is_skipped_before_android_11():
    adb = FakeAdb(sdk="29")
    snapshot = collect(adb, None, Target("dev.hacore.android", whole_package=True), {"state"})
    assert snapshot.exits is None
    assert not any("exit-info" in c for c in adb.commands)


def test_procstats_is_scoped_to_one_package():
    adb = FakeAdb()
    stats = adb.procstats("SER", "dev.hacore.android", 6)
    assert adb.commands == ["dumpsys procstats --hours 6 dev.hacore.android"]
    assert stats[0].name == "app.morphe.android.apps.youtube.music"


class PhoneAdb(FakeAdb):
    def __init__(self, empty=("android",)):
        super().__init__()
        self.empty = empty

    def run(self, *args, timeout=20):
        command = args[-1]
        if command.startswith("dumpsys procstats"):
            self.commands.append(command)
            if command.split()[-1] in self.empty:
                return ""
            return (SAMPLES / "procstats_system.txt").read_text()
        return super().run(*args, timeout=timeout)


def test_phone_memory_asks_for_the_android_package():
    adb = PhoneAdb(empty=())
    memory = adb.phone_memory("SER", 12, "dev.hacore.android")
    assert adb.commands == ["dumpsys procstats --hours 12 android"]
    assert "Kernel" in memory


def test_phone_memory_falls_back_to_the_selected_app():
    adb = PhoneAdb()
    memory = adb.phone_memory("SER", 6, "dev.hacore.android")
    assert adb.commands == ["dumpsys procstats --hours 6 android",
                            "dumpsys procstats --hours 6 dev.hacore.android"]
    assert "Kernel" in memory
    assert PhoneAdb(empty=("android",)).phone_memory("SER", 6) == {}


def test_procstats_is_not_part_of_a_refresh():
    adb = FakeAdb()
    collect(adb, None, Target("dev.hacore.android", whole_package=True), {"memory", "state"})
    assert not any("procstats" in c for c in adb.commands)


def test_one_failure_does_not_stop_the_rest():
    adb = FakeAdb(fail=("cpuinfo",))
    snapshot = collect(adb, "SER", Target("dev.hacore.android:ha"), {"device"})
    assert snapshot.memory
    assert snapshot.battery is not None
    assert snapshot.errors == ["cpuinfo: boom"]


def test_unauthorized_device_runs_no_shell_commands():
    adb = FakeAdb(state="unauthorized")
    snapshot = collect(adb, None, None, {"device"})
    assert snapshot.devices == [DeviceInfo("SER", "unauthorized")]
    assert adb.commands == []


def test_missing_adb(monkeypatch):
    monkeypatch.setattr(adb_module, "find_adb", lambda: None)
    assert collect(Adb(), None, None, set()).adb_missing
    try:
        Adb().devices()
    except AdbNotFound:
        pass
    else:
        raise AssertionError("expected AdbNotFound")


def test_restarted_process_is_found_by_name():
    processes = parse_ps(PS.replace("20193", "31000"))
    [found] = Target("dev.hacore.android:ha", pid=20193).matches(processes)
    assert found.pid == 31000


def test_shell_arguments_are_quoted():
    adb = FakeAdb()
    adb.shell("SER", "dumpsys", "activity", "services", "a.b; reboot")
    assert adb.commands == ["dumpsys activity services 'a.b; reboot'"]


def test_one_row_per_app_with_children_for_extra_processes():
    entries = list_entries(parse_ps(
        PS + "21000 900 375808 /data/usr/bin/python3.12 -u /data/usr/bin/hass\n"))
    app = next(e for e in entries if e.target.whole_package)
    assert (app.title, app.detail, app.rss) == ("dev.hacore.android", "2 processes", 138752)
    assert [e.title for e in entries if e.child] == [":ha", "main process"]
    hass = next(e for e in entries if e.title == "python3.12 hass")
    assert not hass.is_app
    assert hass.matches("hass") and hass.matches("21000") and not hass.matches("2100")
    assert app.matches("20193")
