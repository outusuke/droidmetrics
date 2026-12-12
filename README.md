# Droid Metrics

A GTK4 front end for `adb` that shows Android memory, CPU, battery, thermal and process state. It
runs on the PC and talks to the phone over USB or wireless debugging.

## Requirements

- Python 3.10+
- GTK 4 (4.6 or later; developed on 4.14)
- PyGObject with Cairo support
- `adb` (Android platform-tools)
- libadwaita (optional, used for styling if present)
- pytest 7+ (tests only)

Distribution packages are the easiest way to get GTK and PyGObject:

| System | Command |
|---|---|
| Debian, Ubuntu | `sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 adb python3-pytest` |
| Fedora | `sudo dnf install python3-gobject python3-cairo gtk4 libadwaita android-tools python3-pytest` |
| Arch | `sudo pacman -S python-gobject python-cairo gtk4 libadwaita android-tools python-pytest` |

`requirements.txt` lists the Python packages if you prefer pip; GTK itself still comes from the
system.

## Run

From this directory (or give the full path to `run.py` from anywhere):

    ./run.py          # or: python3 run.py

Use the system Python. A separately installed Python (pyenv, conda, `/usr/local`) usually cannot
import the distribution's `gi` module.

`adb` is taken from `$ADB`, then `PATH`, then the Android SDK's `platform-tools`.

## Connect the phone

Enable Developer options, then either:

- **USB:** turn on USB debugging, plug in, and accept the prompt on the phone. If the device shows
  "no permissions" on Linux, install your distribution's Android udev rules.
- **Wireless (Android 11+):** turn on Wireless debugging and use the app's "Wireless…" button. Pair
  once with the pairing address and code, then connect with the address on the main Wireless
  debugging screen.

## Reading the memory numbers

| Label | Source | Includes swapped memory | Shared pages |
|---|---|---|---|
| RSS according to ps | `ps` | No | Counted in full |
| Resident (RSS) | `dumpsys meminfo` | No | Counted in full |
| Swapped (SwapPss) | `dumpsys meminfo` | Only swapped memory | Proportional |
| Total (RSS + swapped) | computed | Yes | Mixed, so approximate |
| PSS total | `dumpsys meminfo` | Yes (SwapPss) | Proportional |

- Android Settings counts swapped memory and generally shows an average over time, so compare it
  with PSS total. It will not match exactly, and vendors differ. The Memory page's "View" menu can
  show Android's own averages from `procstats` for the last 6, 12 or 24 hours, which are closer to
  Settings.
- The App Summary **System** row is PSS total minus private memory. It therefore contains SwapPss:
  in a dump with 320,230 kB PSS and 277,225 kB SwapPss, System is 277,942 kB, almost all of it the
  app's own swapped memory.
- "MB" is Android's kB divided by 1000. Hover a figure to see the exact kB.

## Using the app

The list on the left has one row per app, largest first; apps with several processes (such as `app`
and `app:ha`) also show each one underneath. Click a row to see its Memory, CPU and Process state
pages. The Device page covers system RAM, battery and thermal.

"Sort: PSS + swap" ranks by the PSS in the unscoped `dumpsys meminfo` (the figure that includes
SwapPss), read at most every 30 seconds. Until it arrives the order stays RSS-based, and
processes missing from it count as zero.

"Sort: RSS + swap", the default, adds each process's `VmSwap` from `/proc/<pid>/status` to its `ps`
RSS. It is approximate (shared pages count in full) but needs no slow dump and updates on every
refresh.

The Device page's "Memory history" shows whole-phone Cached, Free, Kernel and Native memory
(minimum, average, maximum) for the last 6, 12 or 24 hours, from `dumpsys procstats`.

Native processes, such as `hass` inside Termux, are under "All processes". Searching always covers
all of them. Their RSS-sorted position is fixed until you press the refresh button, so rows don't
move while you are clicking.

History is kept while the app runs, for processes you have selected, up to 600 samples each. It
only grows while the process is selected.

## What it runs

Per refresh: `devices -l`, `ps`, a `grep` of `VmSwap` over `/proc/*/status`, `dumpsys meminfo <pid>` for each selected process, and
`dumpsys cpuinfo`. The Process state page adds `dumpsys activity processes|services|exit-info
<package>` (exit-info only on Android 11+), and the Device page adds `dumpsys battery` and
`dumpsys thermalservice`, only while open.

The Device page also needs the unscoped `dumpsys meminfo`, the only source of device-wide totals.
It is slow, so it runs only while that page is open, at most every 30 seconds. batterystats is
never called. `dumpsys procstats --hours N <package>` for N = 3, 6, 12 and 24 (up to the chosen
view) runs only while the Memory page shows an app in an hours view, at most every two minutes.
The Device page's memory history runs `dumpsys procstats --hours N android` the same way.

## Tests

    python3 -m pytest -v

`tests/test_parsers.py` covers the parsers and `tests/test_adb.py` the command scoping and error
handling. Neither needs GTK or a phone.

`meminfo_ha.txt` and `procstats.txt` are real (trimmed) dumps. **The other files in
`tests/samples/` are hand-written from the formats in Android's source, not captured from a
device.** To check against your phone, replace them with real output and run the tests again (the
assertions on specific values will need updating):

    adb shell dumpsys meminfo > tests/samples/meminfo_system.txt
    adb shell dumpsys cpuinfo > tests/samples/cpuinfo.txt
    adb shell dumpsys battery > tests/samples/battery.txt
    adb shell dumpsys thermalservice > tests/samples/thermal.txt
    adb shell dumpsys activity processes dev.hacore.android > tests/samples/activity_processes.txt
    adb shell dumpsys activity services dev.hacore.android > tests/samples/activity_services.txt
    adb shell dumpsys activity exit-info dev.hacore.android > tests/samples/exit_info.txt
    adb shell dumpsys procstats --hours 12 dev.hacore.android \
        | grep -E 'AGGREGATED|^ *\* |TOTAL:' > tests/samples/procstats.txt

Real dumps contain package names and other device details, so review them before sharing.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
