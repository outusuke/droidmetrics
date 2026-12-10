import dataclasses
import threading
import time
from collections import deque

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("Adw", "1")
    from gi.repository import Adw
except (ValueError, ImportError):
    Adw = None

from . import parsers  # noqa: E402
from .adb import Adb, collect, list_entries  # noqa: E402
from .ticks import time_ticks  # noqa: E402

MISSING = "—"
BLUE, ORANGE = (0.21, 0.52, 0.89), (0.90, 0.38, 0.0)
SYSTEM_MIN_SECONDS = 30
HISTORY_LENGTH = 600
AVERAGE_HOURS = (3, 6, 12, 24)

DEVICE_HELP = {
    "unauthorized": ("Device is unauthorized",
                     "Unlock the phone and accept the “Allow USB debugging” prompt."),
    "offline": ("Device is offline",
                "Reconnect the cable, or turn wireless debugging off and on and connect again."),
    "no permissions": ("No permission to use the USB device",
                       "Add udev rules for Android devices (see the README), then replug."),
    "authorizing": ("Waiting for authorization", "Check the phone for a prompt."),
}

SUMMARY_ROWS = [
    ("Resident (RSS)", "In RAM now; shared pages counted in full", lambda m, p: m and m.rss_total),
    ("Swapped (SwapPss)", "Moved to zram/swap; this process's share",
     lambda m, p: m and m.swapped),
    ("Total (RSS + swapped)", "Approximate: shared pages are counted differently",
     lambda m, p: m and m.resident_plus_swapped),
    ("PSS total (includes SwapPss)", "Compare this with Android Settings",
     lambda m, p: m and m.pss_total),
    ("PSS without swap", "PSS total − SwapPss",
     lambda m, p: None if not m or m.pss_total is None or m.swap_pss is None
     else m.pss_total - m.swap_pss),
    ("RSS according to ps", "What `ps` shows; no swap at all", lambda m, p: p.rss),
]

BREAKDOWN_ROWS = [
    ("Private dirty", "In RAM, only this process, modified", lambda m, p: m and m.private_dirty),
    ("Java heap", None, lambda m, p: m and m.java_heap),
    ("Native heap", None, lambda m, p: m and m.native_heap),
    ("Code", None, lambda m, p: m and m.code),
    ("Stack", None, lambda m, p: m and m.stack),
    ("Graphics", None, lambda m, p: m and m.graphics),
    ("Private Other", None, lambda m, p: m and m.private_other),
    ("System", "PSS total − private memory, so it includes SwapPss",
     lambda m, p: m and m.system),
]

EXPLANATION = (
    "<b>ps</b> shows only what is in RAM (RSS). "
    "<b>PSS</b> from dumpsys splits shared pages and includes swapped pages. "
    "<b>Android Settings</b> also counts swapped memory and generally averages PSS over "
    "time, so compare it with PSS total, not with RSS."
)


def hex_color(rgb):
    return "#%02x%02x%02x" % tuple(int(c * 255) for c in rgb)


def short_size(kb):
    return MISSING if kb is None else f"{kb / 1000:,.1f} MB"


def size_cell(kb):
    return short_size(kb), None if kb is None else f"{kb:,} kB"


def text_or_missing(value, suffix=""):
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return f"{value}{suffix}"


def label(text="", *, css=None, xalign=0, wrap=False, selectable=False, markup=False):
    widget = Gtk.Label(xalign=xalign, wrap=wrap, selectable=selectable)
    if markup:
        widget.set_markup(text)
    else:
        widget.set_label(text)
    if css:
        widget.add_css_class(css)
    return widget


def clear(box):
    while child := box.get_first_child():
        box.remove(child)


def vbox(spacing=8, margin=0):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    for side in ("top", "bottom", "start", "end"):
        getattr(box, f"set_margin_{side}")(margin)
    return box


def scrolled(child):
    window = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    window.set_child(child)
    return window


class ProcessRow(Gtk.ListBoxRow):
    def __init__(self, entry):
        super().__init__()
        box = Gtk.Box(spacing=8, margin_start=6, margin_end=6, margin_top=3, margin_bottom=3)
        names = vbox(0)
        names.set_hexpand(True)
        self.title = label()
        self.title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.detail = label(css="dim-label")
        self.detail.add_css_class("caption")
        names.append(self.title)
        names.append(self.detail)
        self.size = label(css="numeric", xalign=1)
        box.append(names)
        box.append(self.size)
        self.set_child(box)
        self.update(entry)

    def update(self, entry):
        self.entry = entry
        self.title.set_label(entry.title)
        self.detail.set_label(entry.detail)
        self.size.set_label(short_size(entry.rss))
        self.get_child().set_margin_start(24 if entry.child else 6)
        summed = (" (summed, so shared pages count more than once)"
                  if "processes" in entry.detail else "")
        self.set_tooltip_text(f"{entry.target.cmdline or entry.title}\nRSS from ps{summed}")


def table(rows, header=None):
    # A (text, extra) cell is a caption under a row title, or a tooltip on a value.
    grid = Gtk.Grid(column_spacing=24, row_spacing=6)
    all_rows = ([header] if header else []) + rows
    for y, row in enumerate(all_rows):
        for x, cell in enumerate(row):
            name, tip = cell if isinstance(cell, tuple) else (cell, None)
            is_heading = len(row) == 1 or (header is not None and y == 0)
            widget = label(name, xalign=0 if x == 0 else 1, selectable=x > 0,
                           css="heading" if is_heading else None)
            if x > 0:
                widget.set_justify(Gtk.Justification.RIGHT)
                widget.add_css_class("numeric")
            if tip and x > 0:
                widget.set_tooltip_text(tip)
            elif tip:
                box = vbox(0)
                box.append(widget)
                hint = label(tip, css="dim-label", wrap=True)
                hint.add_css_class("caption")
                hint.set_max_width_chars(38)
                box.append(hint)
                widget = box
            grid.attach(widget, x, y, 1, 1)
    return grid


class Graph(Gtk.Box):
    def __init__(self, series, unit):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.series, self.unit, self.samples, self.reference = series, unit, [], None
        legend = Gtk.Box(spacing=16)
        for name, color in series:
            legend.append(label(f'<span foreground="{hex_color(color)}">━━</span> {name}',
                                markup=True))
        self.note = label(css="dim-label", wrap=True)
        self.area = Gtk.DrawingArea(content_height=200, hexpand=True)
        self.area.set_draw_func(self.draw)
        self.append(legend)
        self.append(self.note)
        self.append(self.area)

    def set_reference(self, reference, text):
        # reference is (low, average, high, color) drawn as a band with a dashed line.
        self.reference = reference
        marker = (f'<span foreground="{hex_color(reference[3])}">┅┅</span> '
                  if reference else "")
        self.note.set_markup(marker + GLib.markup_escape_text(text))
        self.note.set_visible(bool(text))
        self.area.queue_draw()

    def set_samples(self, samples):
        # (timestamp, one value per series); None leaves a gap.
        self.samples = samples
        self.area.queue_draw()

    def draw(self, area, cr, width, height):
        color = (area.get_color() if hasattr(area, "get_color")
                 else area.get_style_context().get_color())
        values = [v for sample in self.samples for v in sample[1:] if v is not None]
        if self.reference:
            values.append(self.reference[2])
        top = max(values, default=0) * 1.1 or 1
        left, right, upper, lower = 70, width - 8, 8, height - 20
        cr.set_font_size(11)
        cr.set_line_width(1)
        for step in range(5):
            y = lower - (lower - upper) * step / 4
            cr.set_source_rgba(color.red, color.green, color.blue, 0.15)
            cr.move_to(left, y)
            cr.line_to(right, y)
            cr.stroke()
            cr.set_source_rgba(color.red, color.green, color.blue, 0.7)
            cr.move_to(2, y + 4)
            cr.show_text(f"{top * step / 4:,.0f} {self.unit}")
        if self.reference:
            low, average, high, rgb = self.reference

            def level(value):
                return lower - (lower - upper) * value / top

            cr.set_source_rgba(*rgb, 0.12)
            cr.rectangle(left, level(high), right - left, level(low) - level(high))
            cr.fill()
            cr.set_source_rgba(*rgb, 0.9)
            cr.set_line_width(1.5)
            cr.set_dash([6, 4])
            cr.move_to(left, level(average))
            cr.line_to(right, level(average))
            cr.stroke()
            cr.set_dash([])
        if not self.samples:
            return
        first, last = self.samples[0][0], self.samples[-1][0]
        span = last - first or 1
        offset = time.localtime().tm_gmtoff
        for seconds, text in time_ticks(first, last, right - left,
                                        time.time() - time.monotonic(), offset):
            x = left + (right - left) * seconds / span
            cr.set_source_rgba(color.red, color.green, color.blue, 0.15)
            cr.move_to(x, upper)
            cr.line_to(x, lower)
            cr.stroke()
            width_of_text = cr.text_extents(text).width
            if x + width_of_text / 2 < right - 30:
                cr.set_source_rgba(color.red, color.green, color.blue, 0.7)
                cr.move_to(x - width_of_text / 2, height - 4)
                cr.show_text(text)
        cr.set_source_rgba(color.red, color.green, color.blue, 0.7)
        cr.move_to(right - 24, height - 4)
        cr.show_text("now")
        for index, (_name, rgb) in enumerate(self.series, start=1):
            cr.set_source_rgb(*rgb)
            cr.set_line_width(2)
            drawing = False
            for sample in self.samples:
                value = sample[index]
                if value is None:
                    drawing = False
                    continue
                x = left + (right - left) * (sample[0] - first) / span
                y = lower - (lower - upper) * value / top
                if drawing:
                    cr.line_to(x, y)
                else:
                    # A dot keeps isolated samples visible.
                    cr.new_sub_path()
                    cr.arc(x, y, 1, 0, 6.2832)
                    cr.move_to(x, y)
                    drawing = True
            cr.stroke()


class Window(Gtk.ApplicationWindow):
    def __init__(self, app, adb):
        super().__init__(application=app, title="Droid Metrics", default_width=1100,
                         default_height=760)
        self.adb = adb
        self.serial = None
        self.devices = []
        self.rows = {}
        self.group_rank = {}
        self.target = None
        self.history = {}
        self.busy = self.system_busy = self.again = self.updating = False
        self.report = ""
        self.generation = 0
        self.system_fetched = 0
        self.average_fetched = 0
        self.average_busy = False
        self.averages = None  # (hours, {process name: ProcStat})
        self.average_message = ""
        self.timer = None
        self.latest = None

        self.build_header()
        self.build_body()
        self.connect("close-request", self.on_close)
        self.restart_timer()
        self.refresh()

    def build_header(self):
        header = Gtk.HeaderBar()
        self.device_names = Gtk.StringList()
        self.device_dropdown = Gtk.DropDown(model=self.device_names)
        self.device_dropdown.connect("notify::selected", self.on_device_selected)
        header.pack_start(self.device_dropdown)
        wireless = Gtk.Button(label="Wireless…")
        wireless.connect("clicked", self.on_wireless)
        header.pack_start(wireless)

        now = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh now")
        now.connect("clicked", self.on_refresh_now)
        header.pack_end(now)
        self.pause = Gtk.ToggleButton(label="Pause")
        header.pack_end(self.pause)
        self.interval = Gtk.SpinButton.new_with_range(1, 300, 1)
        self.interval.set_value(5)
        self.interval.set_tooltip_text("Auto-refresh interval in seconds")
        self.interval.connect("value-changed", lambda *_: self.restart_timer())
        header.pack_end(label("s"))
        header.pack_end(self.interval)
        header.pack_end(label("Every"))
        self.set_titlebar(header)

    def build_body(self):
        outer = vbox(0)
        self.set_child(outer)
        self.root = Gtk.Stack(vexpand=True)
        outer.append(self.root)

        status = vbox(12, 32)
        status.set_valign(Gtk.Align.CENTER)
        self.status_title = label("Looking for devices…", css="title-1", xalign=0.5, wrap=True)
        self.status_detail = label("", xalign=0.5, wrap=True)
        self.status_detail.set_justify(Gtk.Justification.CENTER)
        status.append(self.status_title)
        status.append(self.status_detail)
        self.root.add_named(status, "status")

        paned = Gtk.Paned(position=300, shrink_start_child=False, shrink_end_child=False)
        self.root.add_named(paned, "main")

        paned.set_start_child(self.build_sidebar())

        right = vbox(8, 8)
        self.heading = label(css="title-2", xalign=0.5)
        self.heading.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        right.append(self.heading)
        self.pages = Gtk.Stack(vexpand=True)
        switcher = Gtk.StackSwitcher(stack=self.pages, halign=Gtk.Align.CENTER)
        right.append(switcher)
        right.append(self.pages)
        paned.set_end_child(right)

        self.add_memory_page()
        self.add_cpu_page()
        self.state_box = self.add_page("state", "Process state")
        self.add_device_page()
        self.pages.connect("notify::visible-child-name", lambda *_: self.on_page_changed())
        self.reset_views()

        self.footer = label("", css="dim-label", wrap=True, selectable=True)
        self.footer.set_margin_start(8)
        self.footer.set_margin_bottom(4)
        outer.append(self.footer)

    def build_sidebar(self):
        sidebar = vbox(6, 8)
        self.search = Gtk.SearchEntry(placeholder_text="Search all processes or pid")
        self.search.connect("search-changed", lambda *_: self.process_list.invalidate_filter())
        sidebar.append(self.search)

        controls = Gtk.Box(spacing=6, homogeneous=True)
        self.scope = Gtk.DropDown.new_from_strings(["Apps", "All processes"])
        self.scope.connect("notify::selected", lambda *_: self.process_list.invalidate_filter())
        self.order = Gtk.DropDown.new_from_strings(["Sort: memory", "Sort: name"])
        self.order.connect("notify::selected", lambda *_: self.resort())
        controls.append(self.scope)
        controls.append(self.order)
        sidebar.append(controls)

        self.process_list = Gtk.ListBox()
        self.process_list.add_css_class("navigation-sidebar")
        self.process_list.set_placeholder(label("No matching process", css="dim-label", xalign=0.5))
        self.process_list.set_filter_func(self.row_visible)
        self.process_list.set_sort_func(self.compare_rows)
        self.process_list.connect("row-activated", self.on_row_activated)
        sidebar.append(scrolled(self.process_list))
        return sidebar

    def add_page(self, name, title):
        box = vbox(10, 12)
        self.pages.add_titled(scrolled(box), name, title)
        return box

    def add_memory_page(self):
        box = self.add_page("memory", "Memory")
        self.memory_box = vbox()
        box.append(self.memory_box)

        self.copy_button = Gtk.Button(label="Copy as text", halign=Gtk.Align.START)
        self.copy_button.connect("clicked", lambda *_: self.get_clipboard().set(self.report))
        box.append(self.copy_button)

        row = Gtk.Box(spacing=8)
        row.append(label("History for", css="heading"))
        self.graph_names = Gtk.StringList()
        self.graph_dropdown = Gtk.DropDown(model=self.graph_names)
        self.graph_dropdown.connect("notify::selected", lambda *_: self.update_graphs())
        row.append(self.graph_dropdown)
        self.average_picker = Gtk.Box(spacing=8, margin_start=16)
        self.average_picker.append(label("Average over", css="heading"))
        self.average_hours = Gtk.DropDown.new_from_strings([f"{h} hours" for h in AVERAGE_HOURS])
        self.average_hours.connect("notify::selected", self.on_average_hours)
        self.average_picker.append(self.average_hours)
        row.append(self.average_picker)
        self.history_box = vbox()
        self.history_box.append(row)
        self.memory_graph = Graph([("Resident (RSS)", BLUE), ("Swapped (SwapPss)", ORANGE)], "MB")
        self.history_box.append(self.memory_graph)
        box.append(self.history_box)

        self.breakdown = Gtk.Expander(label="Breakdown (private dirty, App Summary)")
        box.append(self.breakdown)
        why = Gtk.Expander(label="Why do the tools disagree?")
        why.set_child(label(EXPLANATION, markup=True, wrap=True))
        box.append(why)

    def add_cpu_page(self):
        box = self.add_page("cpu", "CPU")
        box.append(label("Per-process percentages are of one core, so they can exceed 100%. "
                         "Android samples CPU on its own schedule, so a window may repeat "
                         "between refreshes.", wrap=True, css="dim-label"))
        self.cpu_box = vbox()
        box.append(self.cpu_box)
        self.cpu_graph = Graph([("CPU of the process chosen on the Memory page", BLUE)], "%")
        box.append(self.cpu_graph)

    def add_device_page(self):
        box = self.add_page("device", "Device")
        columns = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3,
                              column_spacing=32, row_spacing=24)
        box.append(columns)
        contents = []
        for title in ("System RAM", "Battery", "Thermal"):
            section = vbox()
            section.set_valign(Gtk.Align.START)
            section.append(label(title, css="title-3"))
            content = vbox()
            section.append(content)
            columns.append(section)
            contents.append(content)
        self.system_box, self.battery_box, self.thermal_box = contents

    def row_visible(self, row):
        query = self.search.get_text().strip().lower()
        if query:
            return row.entry.matches(query)
        return row.entry.is_app or self.scope.get_selected() == 1

    def compare_rows(self, first, second):
        def key(row):
            name, rss = self.group_rank[row.entry.group]
            leading = (-rss, name) if self.order.get_selected() == 0 else (name,)
            return (*leading, row.entry.group, row.entry.child, row.entry.title)

        a, b = key(first), key(second)
        return (a > b) - (a < b)

    def resort(self):
        for row in self.rows.values():
            self.group_rank[row.entry.group] = (row.entry.group_name.lower(), row.entry.group_rss)
        self.process_list.invalidate_sort()

    def update_process_list(self):
        snapshot = self.latest
        entries = list_entries((snapshot.processes or []) if snapshot else [])
        # Rows are updated in place so scroll position, selection and clicks survive a refresh.
        for key in self.rows.keys() - {e.key for e in entries}:
            self.process_list.remove(self.rows.pop(key))
        for entry in entries:
            self.group_rank.setdefault(entry.group, (entry.group_name.lower(), entry.group_rss))
            if entry.key in self.rows:
                self.rows[entry.key].update(entry)
            else:
                self.rows[entry.key] = ProcessRow(entry)
                self.process_list.append(self.rows[entry.key])
        self.process_list.invalidate_filter()
        if self.target and not self.process_list.get_selected_row():
            for row in self.rows.values():
                if self.is_target(row.entry.target):
                    self.process_list.select_row(row)
                    break

    def is_target(self, other):
        if (other.name, other.whole_package) != (self.target.name, self.target.whole_package):
            return False
        return other.whole_package or (other.pid, other.cmdline) == (self.target.pid,
                                                                     self.target.cmdline)

    def on_row_activated(self, _list, row):
        self.target = row.entry.target
        self.generation += 1
        for box in (self.memory_box, self.state_box, self.cpu_box):
            clear(box)
        self.reset_averages()
        self.memory_box.append(label("Reading…"))
        self.heading.set_label(self.target.name if row.entry.is_app else row.entry.title)
        if self.pages.get_visible_child_name() == "device":
            self.pages.set_visible_child_name("memory")
        self.refresh()

    def reset_views(self):
        for box in (self.memory_box, self.system_box, self.cpu_box, self.battery_box,
                    self.thermal_box, self.state_box):
            clear(box)
        self.memory_box.append(label("Click an app in the list to see its memory.",
                                     css="title-4"))
        self.heading.set_label("No app selected")
        for widget in (self.copy_button, self.history_box, self.breakdown):
            widget.set_visible(False)

    def on_device_selected(self, dropdown, _param):
        index = dropdown.get_selected()
        if self.updating or index >= len(self.devices):
            return
        self.change_device(self.devices[index].serial)
        self.refresh()

    def change_device(self, serial):
        if serial == self.serial:
            return
        self.serial = serial
        self.generation += 1
        self.target = self.latest = None
        self.history.clear()
        self.system_fetched = 0
        self.reset_averages()
        self.reset_views()
        self.group_rank.clear()
        self.graph_names.splice(0, self.graph_names.get_n_items(), [])
        self.update_graphs()
        self.update_process_list()

    def on_page_changed(self):
        if self.pages.get_visible_child_name() == "device":
            self.refresh_system()
        self.refresh()

    def on_refresh_now(self, *_):
        self.system_fetched = 0
        self.resort()
        self.refresh()

    def restart_timer(self):
        if self.timer:
            GLib.source_remove(self.timer)
        self.timer = GLib.timeout_add_seconds(self.interval.get_value_as_int(), self.on_timer)

    def on_timer(self):
        if not self.pause.get_active():
            self.refresh(queue=False)
        return GLib.SOURCE_CONTINUE

    def run_async(self, function, done):
        def work():
            result = error = None
            try:
                result = function()
            except Exception as caught:
                error = caught
            GLib.idle_add(lambda: done(result, error) and False)

        # Daemon threads let the app quit while a slow adb command is still running.
        threading.Thread(target=work, daemon=True).start()

    def refresh(self, queue=True):
        if self.busy:
            self.again = self.again or queue
            return
        self.busy = True
        generation = self.generation
        wants = {self.pages.get_visible_child_name()}
        args = (self.adb, self.serial, self.target, wants)

        def done(snapshot, error):
            self.busy = False
            if generation == self.generation:
                if error:
                    self.footer.set_label(f"Refresh failed: {error}")
                else:
                    self.apply(snapshot, wants)
            if self.again:
                self.again = False
                self.refresh()

        self.run_async(lambda: collect(*args), done)

    def show_status(self, title, detail):
        self.status_title.set_label(title)
        self.status_detail.set_label(detail)
        self.root.set_visible_child_name("status")

    def apply(self, snapshot, wants):
        if snapshot.adb_missing:
            self.show_status("adb was not found",
                             "Install Android platform-tools, or set the ADB environment "
                             "variable to the adb executable.")
            return
        self.update_devices(snapshot)
        device = next((d for d in snapshot.devices if d.serial == snapshot.serial), None)
        errors = "\n".join(snapshot.errors)
        if device is None or device.state != "device":
            self.add_gap()
        if device is None:
            self.show_status("No device connected",
                             errors or "Plug in a phone with USB debugging enabled, "
                                       "or use “Wireless…”.")
            return
        if device.state != "device":
            title, detail = DEVICE_HELP.get(device.state, (f"Device is {device.state}", ""))
            self.show_status(title, f"{detail}\n{device.serial}")
            return
        self.change_device(snapshot.serial)
        self.root.set_visible_child_name("main")
        self.latest = snapshot
        self.footer.set_label(errors or f"Updated {time.strftime('%H:%M:%S')}")
        if snapshot.processes is not None:
            self.update_process_list()
        self.record_history(snapshot)
        self.update_memory(snapshot)
        self.update_cpu(snapshot)
        self.refresh_averages()
        # Only redraw a page whose data this refresh actually asked for.
        page = self.pages.get_visible_child_name()
        if page == "state" and page in wants:
            self.update_state(snapshot)
        elif page == "device":
            if page in wants:
                self.update_battery(snapshot.battery)
                self.update_thermal(snapshot.thermal)
            self.refresh_system()

    def update_devices(self, snapshot):
        labels = [d.label for d in snapshot.devices]
        names = [(f"{d.label} {d.serial}" if labels.count(d.label) > 1 else d.label)
                 + ("" if d.state == "device" else f" · {d.state}")
                 for d in snapshot.devices]
        current = [self.device_names.get_string(i) for i in range(self.device_names.get_n_items())]
        self.updating = True
        self.devices = snapshot.devices
        if names != current:
            self.device_names.splice(0, len(current), names)
        for index, device in enumerate(snapshot.devices):
            if device.serial == snapshot.serial and self.device_dropdown.get_selected() != index:
                self.device_dropdown.set_selected(index)
            if device.serial == snapshot.serial:
                self.device_dropdown.set_tooltip_text(device.serial)
        self.updating = False

    def cpu_percent(self, snapshot, pid):
        if not snapshot.cpu or not snapshot.cpu.windows:
            return None
        load = snapshot.cpu.windows[-1].processes.get(pid)
        # Idle processes are left out of cpuinfo.
        return load.total if load else 0.0

    def record_history(self, snapshot):
        if not self.target or snapshot.processes is None:
            return
        if not snapshot.selected:
            self.add_gap()
            return
        if not self.target.whole_package:
            self.target = dataclasses.replace(self.target, pid=snapshot.selected[0].pid)
        now = time.monotonic()
        keys = []
        for process in snapshot.selected:
            key = process.cmdline
            if key in keys:
                key = f"{process.cmdline} ({process.pid})"
            keys.append(key)
            series = self.history.setdefault(key, deque(maxlen=HISTORY_LENGTH))
            if series and series[-1][1] != process.pid:
                series.append((now, process.pid, None, None, None))
            memory = snapshot.memory.get(process.pid)
            resident = memory.rss_total if memory else None
            swapped = memory.swapped if memory else None
            series.append((now, process.pid,
                           None if resident is None else resident / 1000,
                           None if swapped is None else swapped / 1000,
                           self.cpu_percent(snapshot, process.pid)))
        names = [self.graph_names.get_string(i) for i in range(self.graph_names.get_n_items())]
        if keys != names:
            item = self.graph_dropdown.get_selected_item()
            previous = item.get_string() if item else None
            self.graph_names.splice(0, len(names), keys)
            if previous in keys:
                self.graph_dropdown.set_selected(keys.index(previous))

    def add_gap(self):
        now = time.monotonic()
        for series in self.history.values():
            if series and series[-1][2:] != (None, None, None):
                series.append((now, series[-1][1], None, None, None))

    def update_graphs(self):
        item = self.graph_dropdown.get_selected_item()
        key = item.get_string() if item else None
        series = self.history.get(key, []) if key else []
        self.memory_graph.set_samples([(s[0], s[2], s[3]) for s in series])
        self.cpu_graph.set_samples([(s[0], s[4]) for s in series])
        self.show_average(key)

    def update_memory(self, snapshot):
        self.update_graphs()
        if not self.target:
            return
        clear(self.memory_box)
        running = bool(snapshot.selected)
        self.copy_button.set_visible(running)
        self.breakdown.set_visible(running)
        self.history_box.set_visible(bool(self.graph_names.get_n_items()))
        if not running:
            self.memory_box.append(label(f"{self.target.name} is not running."))
            return
        header = ["Process"] + [f"{p.name}\npid {p.pid}" for p in snapshot.selected]
        report = ["\t".join(["kB"] + [f"{p.name} ({p.pid})" for p in snapshot.selected])]

        def build(definitions):
            rows = []
            for title, tip, value in definitions:
                values = [value(snapshot.memory.get(p.pid), p) for p in snapshot.selected]
                rows.append([(title, tip), *map(size_cell, values)])
                report.append("\t".join([title] + [MISSING if v is None else str(v)
                                                    for v in values]))
            return rows

        self.memory_box.append(table(build(SUMMARY_ROWS), header))
        self.breakdown.set_child(table(build(BREAKDOWN_ROWS), header))
        self.report = "\n".join(report) + "\n"

    def selected_package(self):
        if not self.latest:
            return None
        return next((p.package for p in self.latest.selected if p.package), None)

    def reset_averages(self):
        self.average_fetched = 0
        self.averages = None
        self.average_message = ""

    def on_average_hours(self, *_):
        self.reset_averages()
        self.update_graphs()
        self.refresh_averages()

    def refresh_averages(self):
        package = self.selected_package()
        self.average_picker.set_visible(package is not None)
        if (package is None or self.pages.get_visible_child_name() != "memory"
                or self.average_busy
                or time.monotonic() - self.average_fetched < SYSTEM_MIN_SECONDS):
            return
        self.average_busy = True
        generation, serial = self.generation, self.serial
        hours = AVERAGE_HOURS[self.average_hours.get_selected()]

        def done(stats, error):
            self.average_busy = False
            if generation != self.generation:
                return
            if hours != AVERAGE_HOURS[self.average_hours.get_selected()]:
                return
            self.average_fetched = time.monotonic()
            if error:
                self.averages, self.average_message = None, f"Average unavailable: {error}"
            else:
                mine = {s.name: s for s in stats
                        if s.name == package or s.name.startswith(f"{package}:")}
                self.averages, self.average_message = (hours, mine), ""
            self.update_graphs()

        self.run_async(lambda: self.adb.procstats(serial, package, hours), done)

    def show_average(self, key):
        graph = self.memory_graph
        if not key or self.selected_package() is None:
            graph.set_reference(None, "")
        elif not self.averages:
            graph.set_reference(None, self.average_message or "Reading the average…")
        else:
            hours, stats = self.averages
            stat = stats.get(key.split(" (")[0])
            if stat is None:
                graph.set_reference(None, f"Android has no {hours} h average for this process.")
                return
            parts = []
            if stat.rss:
                parts.append(f"RSS {short_size(stat.rss[1])} "
                             f"(range {short_size(stat.rss[0])} – {short_size(stat.rss[2])})")
            if stat.pss:
                parts.append(f"PSS {short_size(stat.pss[1])}")
            if stat.running is not None:
                parts.append(f"running {stat.running:g}% of the time")
            reference = (None if not stat.rss
                         else (*(v / 1000 for v in stat.rss), BLUE))
            graph.set_reference(reference, f"{hours} h average: " + ", ".join(parts))

    def update_cpu(self, snapshot):
        clear(self.cpu_box)
        info = snapshot.cpu
        if not info:
            self.cpu_box.append(label("No CPU data."))
            return
        load = " / ".join(f"{v:g}" for v in info.load) if info.load else MISSING
        self.cpu_box.append(label(f"Load average (1 / 5 / 15 min): {load}"))
        for window in info.windows:
            start, end = (None if v is None else v / 1000
                          for v in (window.start_ms_ago, window.end_ms_ago))
            total = text_or_missing(window.total, "%")
            self.cpu_box.append(label(
                f"Window from {start:.0f} s to {end:.0f} s ago · whole device {total}",
                css="heading"))
            if snapshot.selected:
                wanted = [window.processes.get(p.pid)
                          or parsers.CpuLoad(p.pid, p.name, 0.0, 0.0, 0.0)
                          for p in snapshot.selected]
            else:
                wanted = sorted(window.processes.values(), key=lambda c: -c.total)[:15]
            rows = [[f"{c.name}  ({c.pid})", f"{c.total:g}%", text_or_missing(c.user, "%"),
                     text_or_missing(c.kernel, "%")] for c in wanted]
            self.cpu_box.append(table(rows, ["Process", "Total", "User", "Kernel"]))

    def refresh_system(self):
        due = max(SYSTEM_MIN_SECONDS, self.interval.get_value_as_int())
        if self.system_busy or not self.serial or time.monotonic() - self.system_fetched < due:
            return
        self.system_busy = True
        serial = self.serial
        if not self.system_box.get_first_child():
            self.system_box.append(label("Reading… this dump can take several seconds."))

        def done(totals, error):
            self.system_busy = False
            if serial != self.serial:
                return
            self.system_fetched = time.monotonic()
            clear(self.system_box)
            if error:
                self.system_box.append(label(str(error), wrap=True))
            else:
                self.show_system(totals)

        self.run_async(lambda: self.adb.system_meminfo(serial), done)

    def show_system(self, s):
        self.system_box.append(label(
            f"Read at {time.strftime('%H:%M:%S')}. Refreshed at most every "
            f"{SYSTEM_MIN_SECONDS} s because the dump is slow.", css="dim-label", wrap=True))
        entries = [
            ["Memory"],
            [("Total RAM", None), size_cell(s.total)],
            [("Memory pressure status", None), text_or_missing(s.status)],
            [("Free RAM", "Cached processes + kernel cache + unused"), size_cell(s.free)],
            [("Cached processes (PSS)", None), size_cell(s.cached_pss)],
            [("Cached by kernel", None), size_cell(s.cached_kernel)],
            [("Unused", None), size_cell(s.truly_free)],
            [("Used RAM", "Includes swapped pages, so it can exceed total RAM"), size_cell(s.used)],
            [("Lost RAM", "Not attributed to anything; may be negative"), size_cell(s.lost)],
            ["Swap (zram)"],
            [("RAM used by zram", "Compressed size"), size_cell(s.zram_physical)],
            [("Data held in swap", "Uncompressed size"), size_cell(s.zram_in_swap)],
            [("Swap capacity", None), size_cell(s.swap_total)],
        ]
        self.system_box.append(table(entries))

    def update_battery(self, battery):
        clear(self.battery_box)
        if not battery:
            self.battery_box.append(label("No battery data."))
            return
        sources = (None if battery.power_sources is None
                   else ", ".join(battery.power_sources) or "Not plugged in")
        level = None if battery.level is None else f"{battery.level:.0f}%"
        self.battery_box.append(table([
            ["Level", text_or_missing(level)],
            ["Charging state", text_or_missing(battery.status)],
            ["Power source", text_or_missing(sources)],
            ["Temperature", text_or_missing(battery.temperature_c, " °C")],
            ["Voltage", text_or_missing(battery.voltage_mv, " mV")],
            ["Health", text_or_missing(battery.health)],
        ]))

    def update_thermal(self, thermal):
        clear(self.thermal_box)
        if not thermal:
            self.thermal_box.append(label("No thermal data."))
            return
        status = parsers.thermal_status_name(thermal.status)
        self.thermal_box.append(label(f"Throttling status: {text_or_missing(status)}",
                                      css="title-3"))
        if not thermal.temperatures:
            self.thermal_box.append(label("This device reports no temperatures."))
            return
        rows = [[t.name, text_or_missing(t.type),
                 MISSING if t.value_c is None else f"{t.value_c:.1f} °C",
                 text_or_missing(parsers.thermal_status_name(t.status))]
                for t in thermal.temperatures]
        self.thermal_box.append(label(f"Source: {thermal.source}", css="dim-label"))
        self.thermal_box.append(table(rows, ["Sensor", "Type", "Temperature", "Status"]))

    def update_state(self, snapshot):
        expanded = set()
        child = self.state_box.get_first_child()
        while child:
            if isinstance(child, Gtk.Expander) and child.get_expanded():
                expanded.add(child.get_label())
            child = child.get_next_sibling()
        clear(self.state_box)
        if not snapshot.selected or not any(p.package for p in snapshot.selected):
            self.state_box.append(label(
                "Choose an Android app process. Native processes (for example in Termux) "
                "have no activity manager state.", wrap=True))
            return

        pids = {p.pid for p in snapshot.selected}
        states = [s for s in snapshot.states or [] if s.pid in pids]
        for state in states:
            name = None
            if (snapshot.sdk or 0) >= 30 and state.proc_state is not None:
                if state.proc_state < len(parsers.PROC_STATES):
                    name = parsers.PROC_STATES[state.proc_state]
            proc_state = (None if state.proc_state is None
                          else f"{state.proc_state} {name or ''}".strip())
            self.state_box.append(label(f"{state.name}  (pid {state.pid})", css="heading"))
            self.state_box.append(table([
                ["Importance", text_or_missing(parsers.oom_adj_label(state.oom_adj))],
                [("OOM adj", "Higher is killed first"), text_or_missing(state.oom_adj)],
                ["Process state", text_or_missing(proc_state)],
                ["Cached", text_or_missing(state.cached)],
                ["Foreground activities", text_or_missing(state.foreground_activities)],
                ["Foreground services", text_or_missing(state.foreground_services)],
            ]))
            self.add_raw(f"Raw process record, pid {state.pid}", state.raw, expanded)
        if not states:
            self.state_box.append(label("No process record found."))

        self.state_box.append(label("Services", css="title-3"))
        for service in snapshot.services or []:
            foreground = {True: "foreground", False: "background",
                          None: "foreground unknown"}[service.foreground]
            title = f"{service.component} · {service.process or 'not running'} · {foreground}"
            self.add_raw(title, service.raw, expanded)
        if not snapshot.services:
            self.state_box.append(label("No services reported."))

        self.state_box.append(label("Recent exits", css="title-3"))
        if snapshot.sdk is not None and snapshot.sdk < 30:
            self.state_box.append(label("Exit reasons need Android 11 or later."))
        elif snapshot.exits is None:
            self.state_box.append(label("Exit reasons are not available."))
        elif not snapshot.exits:
            self.state_box.append(label("No exits recorded."))
        else:
            rows = [[(parsers.exit_reason_label(e.reason) or MISSING,
                      e.description or (e.subreason if e.subreason != "UNKNOWN" else None)),
                     text_or_missing(e.timestamp), text_or_missing(e.process)]
                    for e in snapshot.exits]
            self.state_box.append(table(rows, ["Reason", "Time", "Process"]))

    def add_raw(self, title, text, expanded):
        expander = Gtk.Expander(label=title, expanded=title in expanded)
        body = label(text, selectable=True)
        body.add_css_class("monospace")
        expander.set_child(Gtk.ScrolledWindow(child=body, propagate_natural_height=True,
                                              vscrollbar_policy=Gtk.PolicyType.NEVER))
        self.state_box.append(expander)

    def on_wireless(self, *_):
        dialog = Gtk.Window(title="Wireless debugging", transient_for=self, modal=True,
                            default_width=460)
        box = vbox(8, 16)
        dialog.set_child(box)
        box.append(label("On the phone: Developer options → Wireless debugging. Pairing is only "
                         "needed once, and its port differs from the connect port.", wrap=True))
        pair_address = Gtk.Entry(placeholder_text="Pairing address, e.g. 192.168.1.20:37123")
        code = Gtk.Entry(placeholder_text="Six-digit pairing code")
        pair = Gtk.Button(label="Pair")
        address = Gtk.Entry(placeholder_text="Connect address, e.g. 192.168.1.20:41789")
        connect = Gtk.Button(label="Connect")
        result = label("", wrap=True, selectable=True)
        for widget in (pair_address, code, pair, address, connect, result):
            box.append(widget)

        def run(button, function, *values):
            values = [v.get_text().strip() for v in values]
            if not all(values):
                result.set_label("Fill in the fields above the button first.")
                return
            button.set_sensitive(False)
            result.set_label("Working…")

            def done(output, error):
                button.set_sensitive(True)
                result.set_label(str(error or output))
                self.refresh()

            self.run_async(lambda: function(*values), done)

        pair.connect("clicked", run, self.adb.pair, pair_address, code)
        connect.connect("clicked", run, self.adb.connect, address)
        dialog.present()

    def on_close(self, *_):
        GLib.source_remove(self.timer)
        return False


def main(argv):
    base = Adw.Application if Adw else Gtk.Application
    app = base(application_id="local.droidmetrics", flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.connect("activate", lambda a: Window(a, Adb()).present())
    return app.run(argv)
