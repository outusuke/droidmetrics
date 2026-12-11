from pathlib import Path

import pytest

from droidmetrics import parsers as p

SAMPLES = Path(__file__).parent / "samples"


def sample(name):
    return (SAMPLES / name).read_text()


def test_meminfo_user_sample():
    [m] = p.parse_meminfo(sample("meminfo_ha.txt"))
    assert (m.pid, m.name) == (20193, "dev.hacore.android:ha")
    assert m.pss_total == 320230
    assert m.private_dirty == 36796
    assert m.private_clean == 5492
    assert m.swap_pss == 277225
    assert m.rss_total == 88752
    assert m.resident_plus_swapped == 365977
    assert (m.java_heap, m.native_heap, m.code, m.stack) == (0, 8520, 6580, 264)
    assert (m.private_other, m.system) == (26924, 277942)
    assert m.summary_rss["java_heap"] == 6312


def test_system_row_is_pss_minus_private():
    [m] = p.parse_meminfo(sample("meminfo_ha.txt"))
    assert m.system == m.pss_total - m.private_dirty - m.private_clean


def test_meminfo_old_format_without_rss_or_swappss():
    [m] = p.parse_meminfo(sample("meminfo_old.txt"))
    assert m.pss_total == 9000
    assert m.rss_total is None
    assert m.swap_pss is None
    assert m.swapped == 300
    assert m.resident_plus_swapped is None
    assert m.code is None


def test_meminfo_several_processes():
    text = sample("meminfo_ha.txt")
    both = p.parse_meminfo(text + "\n" + text.replace("20193", "20100").replace(":ha]", "]"))
    assert [m.pid for m in both] == [20193, 20100]
    assert both[1].name == "dev.hacore.android"


def test_meminfo_native_process_without_banner():
    [m] = p.parse_meminfo(sample("meminfo_ha.txt").split("\n", 1)[1])
    assert m.pid is None
    assert m.rss_total == 88752


@pytest.mark.parametrize("text", ["", "No process found for: 1\n", "garbage\nTOTAL"])
def test_meminfo_unusable_output(text):
    assert p.parse_meminfo(text) == []


def test_truncated_meminfo_keeps_what_it_can():
    [m] = p.parse_meminfo("\n".join(sample("meminfo_ha.txt").splitlines()[:6]))
    assert m.pss_total == 320230
    assert m.java_heap is None


def test_system_meminfo():
    s = p.parse_system_meminfo(sample("meminfo_system.txt"))
    assert (s.total, s.status) == (7812340, "normal")
    assert (s.free, s.cached_pss, s.cached_kernel, s.truly_free) == (3100500, 900200, 1900100, 300200)
    assert (s.used, s.used_pss, s.kernel, s.lost) == (4200000, 3400000, 800000, -12340)
    assert (s.zram_physical, s.zram_in_swap, s.swap_total) == (600000, 2100000, 4194300)


def test_pss_by_process():
    sizes = p.parse_system_meminfo(sample("meminfo_system.txt")).pss_by_pid
    assert sizes == {20193: 320230, 1900: 101500, 31337: 48010}
    assert p.parse_pss_by_process("") == {}


def test_swap_by_pid():
    text = ("/proc/1/status:VmSwap:\t       0 kB\n/proc/20193/status:VmSwap:\t   5700 kB\n"
            "/proc/9/status:Name:\tx\n")
    assert p.parse_swap_by_pid(text) == {1: 0, 20193: 5700}
    assert p.parse_swap_by_pid("") == {}


def test_cpuinfo():
    info = p.parse_cpuinfo(sample("cpuinfo.txt"))
    assert info.load == (8.32, 7.9, 7.51)
    [window] = info.windows
    assert (window.start_ms_ago, window.end_ms_ago, window.total) == (65244, 5236, 18.0)
    assert window.processes[20193].total == 112
    assert window.processes[20193].kernel == 22
    assert window.processes[30111].name == "kworker/u16:3"
    assert window.processes[29999].total == 0.1
    assert 1700 not in window.processes


def test_cpuinfo_multiple_windows():
    text = sample("cpuinfo.txt")
    assert len(p.parse_cpuinfo(text + text.split("\n", 1)[1]).windows) == 2


def test_battery():
    b = p.parse_battery(sample("battery.txt"))
    assert (b.level, b.temperature_c, b.voltage_mv) == (71, 31.2, 4012)
    assert (b.status, b.health, b.power_sources) == ("Charging", "Good", ["USB"])


def test_thermal_prefers_hal_and_ignores_thresholds():
    t = p.parse_thermal(sample("thermal.txt"))
    assert (t.status, t.source) == (1, "HAL")
    assert [x.name for x in t.temperatures] == ["CPU0", "skin", "GPU0"]
    assert t.temperatures[1].type == "Skin"
    assert t.temperatures[2].value_c is None


def test_thermal_falls_back_to_cache():
    text = sample("thermal.txt").split("HAL Ready")[0]
    assert p.parse_thermal(text).source == "cached"


def test_activity_processes():
    ha, main = p.parse_activity_processes(sample("activity_processes.txt"))
    assert (ha.pid, ha.name, ha.oom_adj, ha.proc_state) == (20193, "dev.hacore.android:ha", 200, 4)
    assert (ha.cached, ha.foreground_services) == (False, True)
    assert (main.oom_adj, main.cached) == (905, True)
    assert main.foreground_services is None
    assert "LRU" not in main.raw


def test_activity_services():
    core, idle = p.parse_activity_services(sample("activity_services.txt"))
    assert core.component == "dev.hacore.android/.CoreService"
    assert (core.process, core.pid) == ("dev.hacore.android:ha", 20193)
    assert (core.foreground, core.started) == (True, True)
    assert (idle.pid, idle.foreground, idle.started) == (None, None, False)


def test_exit_info():
    low_memory, crash, other = p.parse_exit_info(sample("exit_info.txt"))
    assert (low_memory.reason, low_memory.process, low_memory.pid) == (
        "LOW_MEMORY", "dev.hacore.android:ha", 20001)
    assert (low_memory.timestamp, low_memory.description) == ("2026-12-09 03:12:44", "lmkd")
    assert (crash.reason, crash.status, crash.description) == ("CRASH_NATIVE", 11, None)
    assert (other.process, other.subreason, other.description) == (None, "TOO_MANY_CACHED", None)


def test_procstats_lists_each_process_once():
    app, webview = p.parse_procstats(sample("procstats.txt"))
    assert (app.name, app.running, app.samples) == (
        "app.morphe.android.apps.youtube.music", 23, 75)
    assert app.pss == (286720, 340992, 438272)
    assert app.uss == (39936, 171008, 340992)
    assert app.rss == (114688, 257024, 429056)
    assert webview.name.startswith("com.google.android.webview:js_sandboxed_process0:")
    assert (webview.pss, webview.uss) == ((22528, 25600, 32768), (296, 1638, 8090))


def test_procstats_ignores_packages_without_a_total():
    names = [s.name for s in p.parse_procstats(sample("procstats.txt"))]
    assert "app.revanced.android.gms" not in names


def test_procstats_single_values_and_missing_rss():
    [stat] = p.parse_procstats("  * a.b / u0a1 / v1:\n  TOTAL: 50% (12MB/9MB over 4)\n")
    assert (stat.pss, stat.uss, stat.rss) == ((12288,) * 3, (9216,) * 3, None)
    assert p.parse_procstats("") == []
    assert p.parse_procstats("  * a.b / u0a1 / v1:\n") == []


def test_procstats_system_memory():
    system = p.parse_procstats_system(sample("procstats_system.txt"))
    assert sorted(system) == ["Cached", "Free", "Kernel", "Native"]
    assert system["Cached"] == (310 * 1024, 558 * 1024, round(1.1 * 1024 * 1024))
    assert system["Free"] == (31 * 1024, 57 * 1024, 128 * 1024)
    assert system["Kernel"][1:] == (485 * 1024, 525 * 1024)
    assert p.parse_procstats_system("") == {}


def test_short_process_names():
    app = p.Process(1, 10, "dev.hacore.android:ha", "dev.hacore.android:ha", True)
    main = p.Process(2, 10, "dev.hacore.android", "dev.hacore.android", True)
    native = p.Process(3, 10, "python3", "python3 hass", False)
    assert (app.short_name, main.short_name, native.short_name) == (":ha", "main process", "python3")


def test_exit_reason_labels():
    assert p.exit_reason_label("LOW_MEMORY") == "Low memory"
    assert p.exit_reason_label("CRASH_NATIVE") == "Native crash"
    assert p.exit_reason_label(None) is None


@pytest.mark.parametrize("adj,label", [(-800, "System / persistent"), (0, "Foreground"),
                                       (200, "Perceptible"), (905, "Cached"), (None, None)])
def test_oom_labels(adj, label):
    assert p.oom_adj_label(adj) == label


def test_missing_input_gives_none_everywhere():
    assert p.parse_battery("").level is None
    assert p.parse_battery("").power_sources is None
    assert p.parse_thermal("").status is None
    assert p.parse_system_meminfo("").total is None
    assert p.parse_cpuinfo("").load is None
    assert p.parse_activity_processes("") == []
    assert p.parse_activity_services("") == []
    assert p.parse_exit_info("") == []


def test_devices():
    text = ("* daemon started successfully\nList of devices attached\n"
            "R5CT123 device usb:1-2 product:x model:SM_G991B transport_id:1\n"
            "192.168.1.20:37001 unauthorized\nemulator-5554 offline\n"
            "ABC no permissions (user in plugdev group?); see [url]\n\n")
    devices = p.parse_devices(text)
    assert [d.state for d in devices] == ["device", "unauthorized", "offline", "no permissions"]
    assert devices[0].model == "SM_G991B"
    assert [d.label for d in devices[:3]] == [
        "SM G991B (USB)", "192.168.1.20:37001 (Wi-Fi)", "emulator-5554 (Emulator)"]


def test_ps():
    text = ("  PID  PPID   RSS ARGS\n    2     0     0 [kthreadd]\n  700     1 90000 zygote64\n"
            "20193   700 88752 dev.hacore.android:ha\n"
            "  867     1  3000 android.hardware.atrace@1.0-service\n"
            "21000   900 375808 /data/data/com.termux/files/usr/bin/python3.12 /data/x/bin/hass\n"
            "30001   901  3000 ps -A -o PID,PPID,RSS,ARGS\n")
    zygote, ha, hal, hass = p.parse_ps(text)
    assert (zygote.package, hal.package) == (None, None)
    assert (ha.package, ha.rss) == ("dev.hacore.android", 88752)
    assert (hass.name, hass.package) == ("python3.12", None)
