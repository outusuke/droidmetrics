import dataclasses
import threading
import time
from collections import deque

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("Adw", "1")
    from gi.repository import Adw
except (ValueError, ImportError):
    Adw = None

from . import __version__, kills, parsers  # noqa: E402
from .adb import Adb, collect, group_totals, list_entries, tree_order  # noqa: E402
from .history import history_blocks  # noqa: E402
from .ticks import time_ticks  # noqa: E402

WEBSITE = "https://github.com/outusuke/droidmetrics"
MISSING = "—"
BLUE, ORANGE, GREEN = (0.21, 0.52, 0.89), (0.90, 0.38, 0.0), (0.15, 0.65, 0.35)
SYSTEM_MIN_SECONDS = 30
HISTORY_LENGTH = 600
VIEWS = (None, 6, 12, 24)  # hours of procstats history; None is the live graph
WINDOW_HOURS = (3, 6, 12, 24)
DUMP_MIN_SECONDS = 120
KILLS_MIN_SECONDS = 60
KILLS_SHOWN = 200
PHANTOM_HINT = (
    "Android 12 and later stop extra processes that apps start (Termux's shells, python…) "
    "with its “phantom process killer”. To turn it off on Android 14+: Developer options → "
    "Disable child process restrictions. On Android 12L and 13 run:\n"
    "adb shell settings put global settings_enable_monitor_phantom_procs false")
PSS_ORDER, SWAP_ORDER, NAME_ORDER = 1, 2, 3
PHONE_HOURS = (6, 12, 24)
PHONE_MIN_SECONDS = 120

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
    def __init__(self, entry, on_toggle, actions):
        super().__init__()
        self.actions = actions
        box = Gtk.Box(spacing=8, margin_start=6, margin_end=6, margin_top=3, margin_bottom=3)
        self.arrow = Gtk.Button(icon_name="pan-end-symbolic", valign=Gtk.Align.CENTER)
        self.arrow.add_css_class("flat")
        self.arrow.connect("clicked", lambda *_: on_toggle(self.entry.group))
        box.append(self.arrow)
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
        click = Gtk.GestureClick(button=3)
        click.connect("pressed", lambda *_: self.show_menu())
        self.add_controller(click)
        press = Gtk.GestureLongPress()
        press.connect("pressed", lambda *_: self.show_menu())
        self.add_controller(press)

    def copy_items(self):
        entry = self.entry
        pids = (entry.target.pid,) if entry.child or not entry.is_app else entry.pids
        items = []
        if entry.target.cmdline:
            items.append(("Copy command line", entry.target.cmdline))
        items.append(("Copy name", entry.target.name))
        label_text = "Copy PIDs" if len(pids) > 1 else "Copy PID"
        items.append((label_text, " ".join(map(str, pids))))
        return items

    def copy(self, text):
        self.get_clipboard().set(text)

    def show_menu(self):
        popover = Gtk.Popover(has_arrow=True)
        popover.set_parent(self)
        box = vbox(0)
        for title, text in self.copy_items():
            button = Gtk.Button(label=title)
            button.add_css_class("flat")
            button.get_child().set_xalign(0)
            button.connect("clicked", lambda _b, t=text: (self.copy(t), popover.popdown()))
            box.append(button)
        actions = self.actions(self.entry)
        if actions:
            box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        for title, function in actions:
            button = Gtk.Button(label=title)
            button.add_css_class("flat")
            button.get_child().set_xalign(0)
            button.connect("clicked", lambda _b, f=function: (popover.popdown(), f()))
            box.append(button)
        popover.set_child(box)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def set_expanded(self, expanded):
        self.arrow.set_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")

    def update(self, entry, size=None, source="RSS from ps"):
        self.entry = entry
        self.title.set_label(entry.title)
        self.detail.set_label(entry.detail)
        self.size.set_label(short_size(entry.rss if size is None else size))
        self.get_child().set_margin_start(24 if entry.child else 6)
        # Kept but invisible on other rows so titles stay aligned.
        expandable = not entry.child and len(entry.pids) > 1
        self.arrow.set_opacity(1 if expandable else 0)
        self.arrow.set_can_target(expandable)
        summed = (" (summed, so shared pages count more than once)"
                  if "processes" in entry.detail else "")
        self.set_tooltip_text(
            f"{entry.target.cmdline or entry.title}\n{source}{summed}\nRight-click to copy")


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
        self.series, self.unit, self.samples = series, unit, []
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

    def set_note(self, text):
        self.note.set_label(text)
        self.note.set_visible(bool(text))

    def set_samples(self, samples):
        # (timestamp, one value per series); None leaves a gap.
        self.samples = samples
        self.area.queue_draw()

    def draw(self, area, cr, width, height):
        color = (area.get_color() if hasattr(area, "get_color")
                 else area.get_style_context().get_color())
        values = [v for sample in self.samples for v in sample[1:] if v is not None]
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


def show_about(parent):
    details = dict(version=__version__, website=WEBSITE, license_type=Gtk.License.GPL_3_0,
                   copyright="© 2026 outusuke")
    # Adw.AboutDialog needs libadwaita 1.5; anything older falls back to GTK's own.
    if Adw and hasattr(Adw, "AboutDialog"):
        Adw.AboutDialog(application_name="Droid Metrics", developer_name="outusuke",
                        issue_url=WEBSITE + "/issues", **details).present(parent)
    else:
        Gtk.AboutDialog(transient_for=parent, modal=True, program_name="Droid Metrics",
                        authors=["outusuke"], **details).present()


class Window(Gtk.ApplicationWindow):
    def __init__(self, app, adb):
        super().__init__(application=app, title="Droid Metrics", default_width=1100,
                         default_height=760)
        self.adb = adb
        self.serial = None
        self.devices = []
        self.rows = {}
        self.group_rank = {}
        self.expanded = set()
        self.tree = {}
        self.target = self.compare = None
        self.target_title = self.compare_title = ""
        self.compare_history = deque(maxlen=HISTORY_LENGTH)
        self.history = {}
        self.busy = self.system_busy = self.again = self.updating = False
        self.report = ""
        self.generation = 0
        self.system_fetched = 0
        self.phone_fetched = 0
        self.phone_busy = False
        self.pss_fetched = 0
        self.pss_by_pid = {}
        self.swap_by_pid = {}
        self.pss_busy = self.pss_resort = False
        self.dump_fetched = 0
        self.dump_busy = False
        self.dump = None  # (read at, {window hours: {process name: ProcStat}})
        self.dump_message = ""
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

        menu = Gio.Menu()
        menu.append("About Droid Metrics", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu"))
        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", lambda *_: show_about(self))
        self.add_action(about)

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
        self.add_kills_page()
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
        self.order = Gtk.DropDown.new_from_strings(
            ["Sort: memory", "Sort: PSS + swap", "Sort: RSS + swap", "Sort: name"])
        self.order.set_selected(SWAP_ORDER)
        self.order.connect("notify::selected", lambda *_: self.on_order_changed())
        controls.append(self.scope)
        controls.append(self.order)
        self.tree_button = Gtk.ToggleButton(
            label="Tree", tooltip_text="Nest each process under the one that started it")
        self.tree_button.connect("toggled", lambda *_: self.resort())
        line = Gtk.Box(spacing=6)
        controls.set_hexpand(True)
        line.append(controls)
        line.append(self.tree_button)
        sidebar.append(line)

        self.process_list = Gtk.ListBox()
        self.process_list.add_css_class("navigation-sidebar")
        self.process_list.set_placeholder(label("No matching process", css="dim-label", xalign=0.5))
        self.process_list.set_filter_func(self.row_visible)
        self.process_list.set_sort_func(self.compare_rows)
        self.process_list.connect("row-activated", self.on_row_activated)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_list_key)
        self.process_list.add_controller(keys)
        sidebar.append(scrolled(self.process_list))
        return sidebar

    def add_page(self, name, title):
        box = vbox(10, 12)
        self.pages.add_titled(scrolled(box), name, title)
        return box

    def add_memory_page(self):
        box = self.add_page("memory", "Memory")
        self.combine_switch = Gtk.Box(halign=Gtk.Align.START)
        self.combine_switch.add_css_class("linked")
        separate = Gtk.ToggleButton(label="Per process", active=True)
        self.combine = Gtk.ToggleButton(label="Combined", group=separate)
        self.combine.connect("toggled", lambda *_: self.latest and self.update_memory(self.latest))
        self.combine_switch.append(separate)
        self.combine_switch.append(self.combine)
        box.append(self.combine_switch)
        self.memory_box = vbox()
        box.append(self.memory_box)

        self.copy_button = Gtk.Button(label="Copy as text", halign=Gtk.Align.START)
        self.copy_button.connect("clicked", lambda *_: self.get_clipboard().set(self.report))
        box.append(self.copy_button)

        self.compare_box = vbox()
        top = Gtk.Box(spacing=8)
        top.append(label("Comparison", css="heading"))
        stop = Gtk.Button(label="Stop comparing")
        stop.connect("clicked", lambda *_: self.stop_compare())
        top.append(stop)
        self.compare_box.append(top)
        self.compare_summary = label(wrap=True, selectable=True)
        self.compare_box.append(self.compare_summary)
        self.compare_graph = None
        box.append(self.compare_box)

        row = Gtk.Box(spacing=8)
        row.append(label("History for", css="heading"))
        self.graph_names = Gtk.StringList()
        self.graph_dropdown = Gtk.DropDown(model=self.graph_names)
        self.graph_dropdown.connect("notify::selected", lambda *_: self.update_graphs())
        row.append(self.graph_dropdown)
        self.view_picker = Gtk.Box(spacing=8, margin_start=16)
        self.view_picker.append(label("View", css="heading"))
        self.view = Gtk.DropDown.new_from_strings(
            ["Live"] + [f"Last {h} hours (Android)" for h in VIEWS[1:]])
        self.view.connect("notify::selected", self.on_view_changed)
        self.view_picker.append(self.view)
        row.append(self.view_picker)
        self.history_box = vbox()
        self.history_box.append(row)
        self.memory_graph = Graph([("Resident (RSS)", BLUE), ("Swapped (SwapPss)", ORANGE)], "MB")
        self.history_box.append(self.memory_graph)
        self.dump_graph = Graph([("Average RSS", BLUE), ("Average PSS (includes swap)", GREEN)],
                                "MB")
        self.dump_graph.set_visible(False)
        self.history_box.append(self.dump_graph)
        box.append(self.history_box)

        self.breakdown = Gtk.Expander(label="Breakdown (private dirty, App Summary)")
        box.append(self.breakdown)
        why = Gtk.Expander(label="Why do the tools disagree?")
        why.set_child(label(EXPLANATION, markup=True, wrap=True))
        box.append(why)

    def add_kills_page(self):
        box = self.add_page("kills", "Kills")
        top = Gtk.Box(spacing=12)
        self.kills_only = Gtk.CheckButton(label="Only the selected app")
        self.kills_only.connect("toggled", lambda *_: self.show_kills())
        top.append(self.kills_only)
        refresh = Gtk.Button(label="Refresh")
        refresh.connect("clicked", lambda *_: self.refresh_kills(force=True))
        top.append(refresh)
        box.append(top)
        box.append(label("From Android's exit records, which cover apps, and the system log, "
                         "which also covers processes apps start, like Termux's. The log is "
                         "small, so its older entries roll off.", wrap=True, css="dim-label"))
        self.phantom_hint = label(PHANTOM_HINT, wrap=True, selectable=True)
        self.phantom_hint.add_css_class("card")
        self.phantom_hint.set_visible(False)
        box.append(self.phantom_hint)
        self.kills_box = vbox()
        box.append(self.kills_box)
        self.kills, self.kills_message = None, "Reading…"
        self.kills_fetched, self.kills_busy = 0, False

    def refresh_kills(self, force=False):
        if (self.pages.get_visible_child_name() != "kills" or self.kills_busy or not self.serial
                or (not force and time.monotonic() - self.kills_fetched < KILLS_MIN_SECONDS)):
            return
        self.kills_busy = True
        generation, serial = self.generation, self.serial

        def done(result, error):
            self.kills_busy = False
            if generation != self.generation:
                return
            self.kills_fetched = time.monotonic()
            self.kills = result
            self.kills_message = f"Could not read kills: {error}" if error else ""
            self.show_kills()

        self.run_async(lambda: self.adb.kill_history(serial), done)

    def kills_filter(self):
        if not self.target or not self.latest:
            return None
        package = self.target.name.split(":")[0]
        if not self.target.whole_package:
            selected = next(iter(self.latest.selected), None)
            package = (selected.package or selected.owner or package) if selected else package
        uid = next((p.uid for p in self.latest.processes or []
                    if package in (p.package, p.owner)), None)
        return package, uid

    def show_kills(self):
        clear(self.kills_box)
        found = self.kills_filter()
        self.kills_only.set_sensitive(found is not None)
        self.kills_only.set_label(f"Only {found[0]}" if found else "Only the selected app")
        if self.kills is None:
            self.kills_box.append(label(self.kills_message or "Reading…"))
            return
        shown = self.kills
        if found and self.kills_only.get_active():
            shown = [k for k in shown if kills.belongs_to(k, *found)]
        self.phantom_hint.set_visible(any(k.phantom for k in shown))
        if not shown:
            self.kills_box.append(label("No kills or crashes found."))
            return
        grid = Gtk.Grid(column_spacing=24, row_spacing=8)
        for x, title in enumerate(["When", "Process", "Why", "Memory"]):
            grid.attach(label(title, css="heading"), x, 0, 1, 1)
        for y, kill in enumerate(shown[:KILLS_SHOWN], start=1):
            moment = time.localtime(kill.time)
            same_year = moment.tm_year == time.localtime().tm_year
            when = label(time.strftime("%b %d %H:%M:%S" if same_year else "%b %d %Y %H:%M",
                                       moment))
            when.add_css_class("numeric")
            grid.attach(when, 0, y, 1, 1)
            process = vbox(0)
            process.append(label(kill.process, selectable=True))
            pid = label(f"pid {kill.pid}" if kill.pid else "", css="dim-label")
            pid.add_css_class("caption")
            process.append(pid)
            grid.attach(process, 1, y, 1, 1)
            why = vbox(0)
            why.append(label(kill.reason))
            if kill.detail:
                note = label(kill.detail, css="dim-label", wrap=True, selectable=True)
                note.add_css_class("caption")
                note.set_max_width_chars(48)
                why.append(note)
            grid.attach(why, 2, y, 1, 1)
            sizes = [f"{name} {short_size(kb)}" for name, kb in
                     (("RSS", kill.rss_kb), ("PSS", kill.pss_kb), ("swap", kill.swap_kb)) if kb]
            grid.attach(label("\n".join(sizes) or MISSING), 3, y, 1, 1)
        self.kills_box.append(grid)
        if len(shown) > KILLS_SHOWN:
            self.kills_box.append(label(f"Showing the newest {KILLS_SHOWN} of {len(shown)}.",
                                        css="dim-label"))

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

        section = vbox()
        section.set_valign(Gtk.Align.START)
        section.append(label("Memory history", css="title-3"))
        picker = Gtk.Box(spacing=8)
        picker.append(label("Whole phone, last"))
        self.phone_hours = Gtk.DropDown.new_from_strings([f"{h} hours" for h in PHONE_HOURS])
        self.phone_hours.set_selected(1)
        self.phone_hours.connect("notify::selected", self.on_phone_hours_changed)
        picker.append(self.phone_hours)
        section.append(picker)
        self.phone_box = vbox()
        section.append(self.phone_box)
        columns.append(section)

    def row_visible(self, row):
        query = self.search.get_text().strip().lower()
        if query:
            return row.entry.matches(query)
        if row.entry.child and row.entry.group not in self.expanded:
            return False
        return row.entry.is_app or self.scope.get_selected() == 1

    def on_list_key(self, _controller, keyval, _code, state):
        row = self.process_list.get_selected_row()
        control = state & Gdk.ModifierType.CONTROL_MASK
        if not (row and control and keyval in (Gdk.KEY_c, Gdk.KEY_C)):
            return False
        row.copy(row.copy_items()[0][1])
        return True

    def row_actions(self, entry):
        serial, actions = self.serial, []
        if self.target and not self.is_target(entry.target):
            actions.append((f"Compare with {self.target_title}",
                            lambda: self.start_compare(entry)))
        if entry.child or not entry.is_app:
            pid, name = entry.target.pid, entry.title
            actions.append(("Kill process…", lambda: self.confirm(
                f"Kill {name}?", f"Sends SIGTERM to pid {pid}. Unsaved work in it may be lost.",
                "Kill", lambda: self.adb.kill(serial, pid))))
        if entry.is_app:
            package = entry.group
            actions.append(("Restart app…", lambda: self.confirm(
                f"Restart {package}?", "Stops every process of the app, then opens it again.",
                "Restart", lambda: self.adb.restart(serial, package))))
            actions.append(("Force stop app…", lambda: self.confirm(
                f"Force stop {package}?", "Stops every process of the app until it is opened "
                "again. Its alarms and background jobs are cancelled too.",
                "Force stop", lambda: self.adb.force_stop(serial, package))))
        return actions

    def confirm(self, title, message, action, function):
        dialog = Gtk.Window(title=title, transient_for=self, modal=True, default_width=380)
        box = vbox(12, 16)
        dialog.set_child(box)
        text = label(message, wrap=True, selectable=True)
        box.append(text)
        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="Cancel")
        go = Gtk.Button(label=action)
        go.add_css_class("destructive-action")
        buttons.append(cancel)
        buttons.append(go)
        box.append(buttons)
        cancel.connect("clicked", lambda *_: dialog.close())

        def run(*_):
            go.set_sensitive(False)
            text.set_label("Working…")

            def done(_result, error):
                self.refresh()
                if error is None:
                    dialog.close()
                    return
                go.set_sensitive(True)
                text.set_label(str(error))

            self.run_async(function, done)

        go.connect("clicked", run)
        dialog.present()
        cancel.grab_focus()

    def toggle_group(self, group):
        self.expanded ^= {group}
        for row in self.rows.values():
            if row.entry.group == group and not row.entry.child:
                row.set_expanded(group in self.expanded)
        self.process_list.invalidate_filter()

    def compare_rows(self, first, second):
        by_name = self.order.get_selected() == NAME_ORDER

        def key(row):
            entry = row.entry
            name, size = self.group_rank[entry.group]
            leading = (name,) if by_name else (-size, name)
            own = 0 if by_name else -(self.shown_size(entry) or entry.rss)
            if entry.child and entry.target.pid in self.tree:
                own = self.tree[entry.target.pid][0]
            return (*leading, entry.group, entry.child, own, entry.title)

        a, b = key(first), key(second)
        return (a > b) - (a < b)

    def using_pss(self):
        return self.order.get_selected() == PSS_ORDER and bool(self.pss_by_pid)

    def own_pids(self, entry):
        return (entry.target.pid,) if entry.child else entry.pids

    def swap_of(self, pids):
        return sum(self.swap_by_pid.get(pid, 0) for pid in pids)

    def shown_size(self, entry):
        if self.using_pss():
            return sum(self.pss_by_pid.get(pid, 0) for pid in self.own_pids(entry))
        if self.order.get_selected() == SWAP_ORDER:
            return entry.rss + self.swap_of(self.own_pids(entry))
        return None

    def size_source(self):
        if self.using_pss():
            return "PSS including swap, from dumpsys meminfo"
        if self.order.get_selected() == SWAP_ORDER:
            return "RSS from ps plus VmSwap from /proc"
        return "RSS from ps"

    def show(self, row, entry):
        row.update(entry, self.shown_size(entry), self.size_source())
        depth = self.tree.get(entry.target.pid, (0, 0))[1] if entry.child else 0
        if depth:
            row.get_child().set_margin_start(24 + 16 * depth)

    def update_tree(self, entries):
        self.tree = {}
        if not self.tree_button.get_active() or not self.latest:
            return
        parents = {p.pid: p.ppid for p in self.latest.processes or []}
        by_name = self.order.get_selected() == NAME_ORDER
        groups = {}
        for entry in entries:
            if entry.child:
                key = entry.title.lower() if by_name else -(self.shown_size(entry) or entry.rss)
                groups.setdefault(entry.group, []).append(
                    (entry.target.pid, parents.get(entry.target.pid), key))
        for nodes in groups.values():
            self.tree.update(tree_order(nodes))


    def rank(self, entry):
        if self.using_pss():
            size = sum(self.pss_by_pid.get(pid, 0) for pid in entry.pids)
        elif self.order.get_selected() == SWAP_ORDER:
            size = entry.group_rss + self.swap_of(entry.pids)
        else:
            size = entry.group_rss
        return entry.group_name.lower(), size

    def resort(self):
        self.update_tree([row.entry for row in self.rows.values()])
        for row in self.rows.values():
            self.group_rank[row.entry.group] = self.rank(row.entry)
            self.show(row, row.entry)
        self.process_list.invalidate_sort()

    def update_sizes(self):
        for row in self.rows.values():
            self.show(row, row.entry)

    def on_order_changed(self):
        self.resort()
        if self.order.get_selected() == PSS_ORDER:
            self.refresh_pss(resort=True)

    def refresh_pss(self, resort=False):
        if self.pss_busy:
            self.pss_resort = self.pss_resort or resort
            return
        if not self.serial or time.monotonic() - self.pss_fetched < SYSTEM_MIN_SECONDS:
            return
        self.pss_busy = True
        self.pss_resort = resort
        serial = self.serial

        def done(totals, error):
            self.pss_busy = False
            if serial != self.serial:
                return
            self.pss_fetched = time.monotonic()
            if totals:
                self.pss_by_pid = totals.pss_by_pid
            if self.pss_resort:
                self.pss_resort = False
                self.resort()
            else:
                self.update_sizes()

        self.run_async(lambda: self.adb.system_meminfo(serial), done)

    def update_process_list(self):
        snapshot = self.latest
        entries = list_entries((snapshot.processes or []) if snapshot else [])
        # Rows are updated in place so scroll position, selection and clicks survive a refresh.
        for key in self.rows.keys() - {e.key for e in entries}:
            self.process_list.remove(self.rows.pop(key))
        self.update_tree(entries)
        for entry in entries:
            self.group_rank.setdefault(entry.group, self.rank(entry))
            if entry.key in self.rows:
                self.show(self.rows[entry.key], entry)
            else:
                self.rows[entry.key] = ProcessRow(entry, self.toggle_group, self.row_actions)
                self.rows[entry.key].set_expanded(entry.group in self.expanded)
                self.show(self.rows[entry.key], entry)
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

    def display_name(self, entry):
        # App processes read best by full name; natives by their title, e.g. "python3 hass".
        if entry.is_app and entry.target.name.startswith(entry.group):
            return entry.target.name
        return entry.title

    def update_heading(self):
        if self.compare:
            self.heading.set_label(f"{self.target_title}  vs  {self.compare_title}")
        else:
            self.heading.set_label(self.target_title)

    def start_compare(self, entry):
        self.compare = entry.target
        self.compare_title = self.display_name(entry)
        self.reset_compare()
        if self.pages.get_visible_child_name() != "memory":
            self.pages.set_visible_child_name("memory")
        self.refresh()

    def reset_compare(self):
        self.compare_history.clear()
        if self.compare_graph:
            self.compare_box.remove(self.compare_graph)
        self.compare_graph = Graph([(self.target_title, BLUE), (self.compare_title, ORANGE)],
                                   "MB")
        self.compare_graph.set_note("PSS total (includes swap), summed over each side's processes")
        self.compare_box.append(self.compare_graph)
        self.compare_summary.set_label("Reading…")
        self.update_heading()

    def stop_compare(self):
        self.compare = None
        self.compare_box.set_visible(False)
        self.update_heading()
        self.refresh()

    def record_compare(self, snapshot):
        if not self.compare:
            return

        def pss(processes):
            values = [snapshot.memory.get(p.pid) for p in processes]
            if not values or any(m is None or m.pss_total is None for m in values):
                return None
            return sum(m.pss_total for m in values)

        a, b = pss(snapshot.selected), pss(snapshot.compared)
        self.compare_history.append((time.monotonic(),
                                     *(None if v is None else v / 1000 for v in (a, b))))
        self.compare_graph.set_samples(list(self.compare_history))
        if a is None or b is None:
            missing = self.target_title if a is None else self.compare_title
            self.compare_summary.set_label(f"No PSS for {missing} (not running?)")
            return
        diff = b - a
        more = self.compare_title if diff > 0 else self.target_title
        verdict = f"{more} uses {short_size(abs(diff))} more" if diff else "Same PSS"
        self.compare_summary.set_label(f"PSS total: {self.target_title} {short_size(a)} · "
                                       f"{self.compare_title} {short_size(b)} — {verdict}")

    def on_row_activated(self, _list, row):
        self.target = row.entry.target
        self.target_title = self.display_name(row.entry)
        if self.compare and self.is_target(self.compare):
            self.compare = None
        if self.compare:
            self.reset_compare()
        self.generation += 1
        for box in (self.memory_box, self.state_box, self.cpu_box):
            clear(box)
        self.reset_dump()
        self.memory_box.append(label("Reading…"))
        self.update_heading()
        if self.pages.get_visible_child_name() == "device":
            self.pages.set_visible_child_name("memory")
        self.refresh()

    def reset_views(self):
        for box in (self.memory_box, self.system_box, self.phone_box, self.cpu_box,
                    self.battery_box, self.thermal_box, self.state_box):
            clear(box)
        self.memory_box.append(label("Click an app in the list to see its memory.",
                                     css="title-4"))
        self.heading.set_label("No app selected")
        for widget in (self.copy_button, self.history_box, self.breakdown, self.compare_box,
                       self.combine_switch):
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
        self.target = self.compare = self.latest = None
        self.kills, self.kills_message, self.kills_fetched = None, "Reading…", 0
        self.history.clear()
        self.system_fetched = self.phone_fetched = 0
        self.reset_dump()
        self.reset_views()
        self.group_rank.clear()
        self.pss_by_pid = {}
        self.swap_by_pid = {}
        self.pss_fetched = 0
        self.graph_names.splice(0, self.graph_names.get_n_items(), [])
        self.update_graphs()
        self.update_process_list()

    def on_page_changed(self):
        if self.pages.get_visible_child_name() == "device":
            self.refresh_system()
            self.refresh_phone()
        self.refresh()

    def on_refresh_now(self, *_):
        self.system_fetched = self.pss_fetched = 0
        self.resort()
        if self.order.get_selected() == PSS_ORDER:
            self.refresh_pss(resort=True)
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
        args = (self.adb, self.serial, self.target, wants, self.compare)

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
            self.swap_by_pid = snapshot.swap_by_pid
            self.update_process_list()
            # Read once up front so choosing the PSS sort doesn't wait on the slow dump.
            if self.order.get_selected() == PSS_ORDER or not self.pss_fetched:
                self.refresh_pss()
        self.record_history(snapshot)
        self.record_compare(snapshot)
        self.update_memory(snapshot)
        self.update_cpu(snapshot)
        self.refresh_dump()
        # Only redraw a page whose data this refresh actually asked for.
        page = self.pages.get_visible_child_name()
        if page == "kills":
            self.show_kills()
            self.refresh_kills()
        if page == "state" and page in wants:
            self.update_state(snapshot)
        elif page == "device":
            if page in wants:
                self.update_battery(snapshot.battery)
                self.update_thermal(snapshot.thermal)
            self.refresh_system()
            self.refresh_phone()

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
        self.show_dump(key)

    def update_memory(self, snapshot):
        self.update_graphs()
        if not self.target:
            return
        clear(self.memory_box)
        self.compare_box.set_visible(bool(self.compare))
        processes = snapshot.selected + snapshot.compared
        running = bool(processes)
        self.combine_switch.set_visible(len(processes) > 1)
        self.copy_button.set_visible(running)
        self.breakdown.set_visible(running)
        self.history_box.set_visible(bool(self.graph_names.get_n_items()))
        if not running:
            self.memory_box.append(label(f"{self.target.name} is not running."))
            return
        if self.combine.get_active():
            sides = [(self.target_title, snapshot.selected),
                     (self.compare_title, snapshot.compared)]
            columns = [(f"{title}\n{len(group)} processes" if len(group) > 1 else title,
                        "Summed, so RSS counts shared pages once per process", group, title)
                       for title, group in sides if group]
        else:
            columns = [(f"{p.short_name}\npid {p.pid}", p.name, [p], f"{p.name} ({p.pid})")
                       for p in processes]
        header = ["Process"] + [(name, tip) for name, tip, _, _ in columns]
        report = ["\t".join(["kB"] + [name for _, _, _, name in columns])]

        def total(value, group):
            values = [value(snapshot.memory.get(p.pid), p) for p in group]
            return None if None in values else sum(values)

        def build(definitions):
            rows = []
            for title, tip, value in definitions:
                values = [total(value, group) for _, _, group, _ in columns]
                rows.append([(title, tip), *map(size_cell, values)])
                report.append("\t".join([title] + [MISSING if v is None else str(v)
                                                    for v in values]))
            return rows

        self.memory_box.append(table(build(SUMMARY_ROWS), header))
        self.breakdown.set_child(table(build(BREAKDOWN_ROWS), header))
        if self.target.whole_package:
            report += self.show_group(snapshot)
        self.report = "\n".join(report) + "\n"

    def show_group(self, snapshot):
        totals = group_totals(snapshot.processes or [], self.target.name, self.swap_by_pid,
                              self.pss_by_pid)
        # Without native processes this would repeat the table above.
        if totals.count <= len(snapshot.selected):
            return []
        self.refresh_pss()
        pss_tip = (f"{totals.pss_missing} newer processes are not counted yet"
                   if totals.pss_missing else None)
        rows = [
            [("Resident (RSS)", "Summed, so shared pages count more than once"),
             size_cell(totals.rss)],
            [("Swapped (VmSwap)", None), size_cell(totals.swap)],
            [("Total (RSS + swapped)", None), size_cell(totals.rss + totals.swap)],
            [("PSS total (includes swap)", "From the full dumpsys meminfo, read every 30 s"),
             (short_size(totals.pss), pss_tip)],
        ]
        self.memory_box.append(label(f"Whole group ({totals.count} processes)", css="heading"))
        self.memory_box.append(table(rows))
        largest = [[(title, f"pid {pid}"), size_cell(size), size_cell(pss)]
                   for title, pid, size, pss in totals.largest]
        self.memory_box.append(table(largest, ["Largest processes", "RSS + swap", "PSS"]))
        values = (totals.rss, totals.swap, totals.rss + totals.swap, totals.pss)
        return ["", f"Whole group\t{totals.count} processes"] + [
            f"{row[0][0]}\t{MISSING if v is None else v}" for row, v in zip(rows, values)]

    def selected_package(self):
        if not self.latest:
            return None
        return next((p.package for p in self.latest.selected if p.package), None)

    def view_hours(self):
        return VIEWS[self.view.get_selected()]

    def reset_dump(self):
        self.dump_fetched = 0
        self.dump = None
        self.dump_message = ""

    def on_view_changed(self, *_):
        self.reset_dump()
        self.update_graphs()
        self.refresh_dump()

    def refresh_dump(self):
        package = self.selected_package()
        hours = self.view_hours()
        self.view_picker.set_visible(package is not None)
        if (package is None or hours is None or self.pages.get_visible_child_name() != "memory"
                or self.dump_busy or time.monotonic() - self.dump_fetched < DUMP_MIN_SECONDS):
            return
        self.dump_busy = True
        generation, serial = self.generation, self.serial
        windows = [w for w in WINDOW_HOURS if w <= hours]

        def work():
            return {w: self.adb.procstats(serial, package, w) for w in windows}

        def done(result, error):
            self.dump_busy = False
            if generation != self.generation or hours != self.view_hours():
                return
            self.dump_fetched = time.monotonic()
            if error:
                self.dump, self.dump_message = None, f"History unavailable: {error}"
            else:
                self.dump = (time.monotonic(), {
                    w: {s.name: s for s in stats
                        if s.name == package or s.name.startswith(f"{package}:")}
                    for w, stats in result.items()})
                self.dump_message = ""
            self.update_graphs()

        self.run_async(work, done)

    def show_dump(self, key):
        hours = self.view_hours() if self.selected_package() else None
        self.memory_graph.set_visible(hours is None)
        self.dump_graph.set_visible(hours is not None)
        if hours is None:
            return
        graph = self.dump_graph
        graph.set_samples([])
        if not self.dump:
            graph.set_note(self.dump_message
                           or "Reading Android's history… this can take several seconds.")
            return
        now, windows = self.dump
        blocks = history_blocks(windows, key.split(" (")[0]) if key else []
        if not any(b.rss is not None or b.pss is not None for b in blocks):
            graph.set_note("Android has no history for this process.")
            return
        samples = []
        for block in reversed(blocks):
            start, end = now - block.end * 3600, now - block.start * 3600
            if block.rss is None and block.pss is None:
                samples.append((start, None, None))
                continue
            values = tuple(None if v is None else v / 1000 for v in (block.rss, block.pss))
            samples += [(start, *values), (end, *values)]
        samples.append((now, None, None))
        graph.set_samples(samples)
        graph.set_note(f"Averages Android kept for each block of a few hours, read at "
                       f"{time.strftime('%H:%M:%S')}. Block edges are approximate.")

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

    def phone_window(self):
        return PHONE_HOURS[self.phone_hours.get_selected()]

    def on_phone_hours_changed(self, *_):
        self.phone_fetched = 0
        clear(self.phone_box)
        self.refresh_phone()

    def refresh_phone(self):
        if self.phone_busy or not self.serial or (
                time.monotonic() - self.phone_fetched < PHONE_MIN_SECONDS):
            return
        self.phone_busy = True
        serial, hours = self.serial, self.phone_window()
        package = self.selected_package()
        if not self.phone_box.get_first_child():
            self.phone_box.append(label("Reading… this can take several seconds."))

        def done(memory, error):
            self.phone_busy = False
            if serial != self.serial or hours != self.phone_window():
                return
            self.phone_fetched = time.monotonic()
            clear(self.phone_box)
            if error:
                self.phone_box.append(label(f"History unavailable: {error}", wrap=True))
            else:
                self.show_phone(memory)

        self.run_async(lambda: self.adb.phone_memory(serial, hours, package), done)

    def show_phone(self, memory):
        if not memory:
            self.phone_box.append(label("Android has no history for this period.", wrap=True))
            return
        self.phone_box.append(label(
            f"Read at {time.strftime('%H:%M:%S')} from Android's procstats. Refreshed at most "
            f"every {PHONE_MIN_SECONDS} s.", css="dim-label", wrap=True))
        rows = [[name, *(size_cell(kb) for kb in memory[name])]
                for name in parsers.SYSTEM_FIELDS if name in memory]
        self.phone_box.append(table(rows, ["", "Minimum", "Average", "Maximum"]))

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
