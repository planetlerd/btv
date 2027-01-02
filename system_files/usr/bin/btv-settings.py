#!/usr/bin/env python3
"""Unified 10-foot bTV Settings app (Themes, Wallpaper, AV)."""
import json
import os
import hashlib
import subprocess
import threading
import sys
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

THEMES_MANIFEST = Path("/usr/share/btv/themes.json")
ACTIVE_CSS = Path.home() / ".config" / "btv" / "theme.css"
ACTIVE_JSON = Path.home() / ".config" / "btv" / "theme.json"
CONVERGENCE_DEFAULT = "/usr/share/wallpapers/convergence.png"
if not Path(CONVERGENCE_DEFAULT).exists():
    CONVERGENCE_DEFAULT = "/usr/share/wallpapers/convergence.jxl"


def detect_display_resolution() -> tuple[int, int]:
    for cmd in (["kscreen-doctor", "-o"], ["wlr-randr"]):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
            out = proc.stdout or ""
            best = (1920, 1080)
            for line in out.splitlines():
                if "x" in line and ("*" in line or "current" in line.lower() or "Geometry:" in line):
                    for tok in line.replace(",", " ").replace("@", " ").split():
                        if "x" in tok:
                            parts = tok.split("x", 1)
                            if parts[0].isdigit() and parts[1].isdigit():
                                w, h = int(parts[0]), int(parts[1])
                                if w >= 1280 and h >= 720 and w * h > best[0] * best[1]:
                                    best = (w, h)
            if best != (1920, 1080):
                return best
        except Exception:
            pass
    return (1920, 1080)


def notify_osd(summary: str, body: str = "", expire_ms: int = 2200):
    cmd = ["notify-send", "-a", "bTV Settings", "-t", str(expire_ms), summary]
    if body:
        cmd.append(body)
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def load_active_theme() -> dict:
    if ACTIVE_JSON.exists():
        try:
            return json.loads(ACTIVE_JSON.read_text())
        except Exception:
            pass
    data = json.loads(THEMES_MANIFEST.read_text())
    return next(p for p in data["presets"] if p["id"] == data["default"])


def _wallpaper_stem_key(path: Path) -> str:
    parts = [x.lower() for x in path.parts]
    stem = path.stem.lower()
    for token in (
        "-3840x2160", "_3840x2160", "-4k", "_4k", "-uhd", "_uhd",
        "-2560x1440", "_2560x1440", "-1920x1080", "_1920x1080",
        "-fhd", "_fhd", "-1080p", "_1080p", "-2160p", "_2160p",
        "-dark", "_dark", "-light", "_light",
    ):
        stem = stem.replace(token, "")
    pkg = ""
    if "wallpapers" in parts:
        idx = parts.index("wallpapers")
        if idx + 1 < len(parts):
            pkg = parts[idx + 1]
    if not pkg:
        parent = path.parent.name.lower()
        pkg = path.parent.parent.name.lower() if parent in ("contents", "images", "images_dark") else parent
    return f"{pkg}:{stem}" if pkg else stem

def _probe_dims(path: Path) -> tuple[int, int]:
    try:
        fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(str(path))
        if fmt is not None and w > 0 and h > 0:
            return (w, h)
    except Exception:
        pass
    name = str(path).lower()
    if "3840" in name or "2160" in name or "4k" in name or "uhd" in name:
        return (3840, 2160)
    return (1920, 1080)


def collect_wallpaper_entries() -> list[dict]:
    exts = {".png", ".jpg", ".jpeg", ".webp", ".jxl"}
    groups: dict[str, dict] = {}
    order: list[str] = []

    def add_candidate(path: Path, label_override: str | None = None):
        if not path.is_file() or path.suffix.lower() not in exts:
            return
        w, h = _probe_dims(path)
        tier = "4k" if (w >= 2560 or h >= 1440) else "1080p"
        key = "__convergence__" if str(path) == CONVERGENCE_DEFAULT else _wallpaper_stem_key(path)
        if key not in groups:
            groups[key] = {
                "key": key,
                "label": label_override or path.stem.replace("-", " ").replace("_", " ").title(),
                "variants": {},
            }
            order.append(key)
        entry = groups[key]
        # Keep the highest-res file within each tier
        existing = entry["variants"].get(tier)
        if existing is None or _probe_dims(Path(existing))[0] < w:
            entry["variants"][tier] = str(path)

    if Path(CONVERGENCE_DEFAULT).exists():
        add_candidate(Path(CONVERGENCE_DEFAULT), "Convergence (Default)")

    root = Path("/usr/share/wallpapers")
    if root.exists():
        for p in sorted(root.rglob("*")):
            if "contents/images" in str(p) and p.parent.name in ("1280x720", "800x600", "1024x768", "1366x768"):
                continue
            add_candidate(p)

    entries = []
    for key in order:
        entry = groups[key]
        if not entry["variants"]:
            continue
        entries.append(entry)
    return entries


def resolve_wallpaper_path(entry: dict, disp_w: int, disp_h: int) -> tuple[str, str]:
    variants = entry["variants"]
    want_4k = disp_w >= 2560 or disp_h >= 1440
    if want_4k and "4k" in variants:
        return variants["4k"], "4K"
    if "1080p" in variants:
        return variants["1080p"], "1080p"
    if "4k" in variants:
        return variants["4k"], "4K (scaled)"
    only_path = next(iter(variants.values()))
    return only_path, "Auto"


def collect_wallpapers() -> list[str]:
    w, h = detect_display_resolution()
    return [resolve_wallpaper_path(e, w, h)[0] for e in collect_wallpaper_entries()]


def list_audio_sinks() -> list[tuple[str, str]]:
    try:
        out = subprocess.check_output(["pactl", "list", "short", "sinks"], text=True, timeout=1.5)
    except Exception:
        return []
    sinks = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            sinks.append((parts[1], parts[1]))
    return sinks


def initial_tab() -> str:
    for arg in sys.argv[1:]:
        if arg.startswith("--tab="):
            return arg.split("=", 1)[1].strip().lower()
    return "audio"


GLib.set_prgname("btv-settings")


class BtvSettingsApp(Gtk.Application):
    def __init__(self, start_tab: str = "theme"):
        super().__init__(application_id="org.bazzite.btv.settings")
        self.current_tab = start_tab if start_tab in ("theme", "wallpaper", "audio", "video") else "theme"
        self.css_provider = None
        self.win = None
        self.content_area = None
        self.tab_buttons = {}
        self.nav_buttons = []
        self.nav_cols = 3
        self.scroller = None

    def apply_css(self):
        if not ACTIVE_CSS.exists():
            subprocess.run(["btv-theme-apply"], check=False)
        display = Gdk.Display.get_default()
        if not display or not ACTIVE_CSS.exists():
            return
        if self.css_provider is None:
            self.css_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display, self.css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        self.css_provider.load_from_data(ACTIVE_CSS.read_bytes())

    def do_activate(self):
        self.apply_css()
        self.win = Gtk.ApplicationWindow(application=self, title="bTV Settings")
        self.win.add_css_class("btv-win")
        self.win.fullscreen()

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        outer.set_margin_top(36)
        outer.set_margin_bottom(36)
        outer.set_margin_start(48)
        outer.set_margin_end(48)
        self.win.set_child(outer)

        # Header + Tab bar
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        title = Gtk.Label(label="bTV Settings")
        title.add_css_class("btv-title")
        title.set_xalign(0.0)
        top.append(title)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        top.append(spacer)

        for tab_id, tab_label in (("theme", "Theme"), ("wallpaper", "Wallpaper"), ("audio", "Audio"), ("video", "Video")):
            tb = Gtk.Button(label=tab_label)
            tb.add_css_class("btv-tab")
            tb.set_focusable(True)
            tb.set_size_request(190, 62)
            tb.connect("clicked", lambda _b, t=tab_id: self.switch_tab(t, focus_zone="tabs"))
            top.append(tb)
            self.tab_buttons[tab_id] = tb
        outer.append(top)

        hint = Gtk.Label(label="D-Pad / Arrows to move  •  A / Enter to apply  •  B / Esc to close  •  L1/R1 switch tabs")
        hint.add_css_class("btv-subtitle")
        hint.set_xalign(0.0)
        outer.append(hint)

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_vexpand(True)
        self.scroller.set_hexpand(True)
        outer.append(self.scroller)
        self.toast_label = Gtk.Label(label="")
        self.toast_label.add_css_class("btv-toast")
        self.toast_label.set_xalign(0.0)
        self.toast_label.set_visible(False)
        outer.append(self.toast_label)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)
        self.scroller.set_child(self.stack)

        self.tab_nav_buttons = {}
        self.tab_nav_cols = {}
        self.theme_cards = {}
        self._thumbs_started = False

        for tid in ("audio", "video", "theme", "wallpaper"):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            page.set_hexpand(True)
            self.stack.add_named(page, tid)
            self.tab_nav_buttons[tid] = []
            self.tab_nav_cols[tid] = 3

        self._built_tabs = set()
        self._ensure_tab_built(self.current_tab)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self.on_key)
        self.win.add_controller(key_ctrl)

        self.switch_tab(self.current_tab, focus_zone="grid")
        self.win.present()

    def _ensure_tab_built(self, tab_id: str):
        if tab_id in self._built_tabs:
            return
        self._built_tabs.add(tab_id)
        page = self.stack.get_child_by_name(tab_id)
        if page is None:
            return
        if tab_id == "theme":
            self.build_theme_view(page)
        elif tab_id == "audio":
            self.build_audio_view(page)
        elif tab_id == "video":
            self.build_video_view(page)
        elif tab_id == "wallpaper":
            self.build_wallpaper_view(page)

    def switch_tab(self, tab_id: str, focus_zone: str = "grid"):
        self._ensure_tab_built(tab_id)
        self.current_tab = tab_id
        self.focus_zone = focus_zone
        for tid, tb in self.tab_buttons.items():
            if tid == tab_id:
                tb.add_css_class("active")
            else:
                tb.remove_css_class("active")
        self.stack.set_visible_child_name(tab_id)
        self.nav_buttons = self.tab_nav_buttons.get(tab_id, [])
        self.nav_cols = self.tab_nav_cols.get(tab_id, 3)
        if tab_id == "wallpaper" and not self._thumbs_started:
            self._thumbs_started = True
            threading.Thread(target=self._load_wallpaper_thumbs_worker, daemon=True).start()
        if focus_zone == "tabs":
            target = self.tab_buttons.get(tab_id)
            if target is not None:
                GLib.idle_add(lambda t=target: (t.grab_focus(), False)[1])
        elif self.nav_buttons:
            GLib.idle_add(lambda b=self.nav_buttons[0]: (b.grab_focus(), False)[1])

    def _refresh_theme_selection(self, active_id: str):
        for pid, entry in getattr(self, "theme_cards", {}).items():
            btn = entry[0] if isinstance(entry, (tuple, list)) else entry
            if pid == active_id:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

    def build_theme_view(self, container):
        self.tab_nav_cols["theme"] = 3
        self.tab_nav_buttons["theme"] = []
        self.theme_cards.clear()
        data = json.loads(THEMES_MANIFEST.read_text())
        active_id = load_active_theme()["id"]
        grid = Gtk.Grid(column_homogeneous=True, row_homogeneous=False, column_spacing=20, row_spacing=20)
        container.append(grid)

        display = Gdk.Display.get_default()
        for idx, preset in enumerate(data["presets"]):
            btn = Gtk.Button()
            btn.add_css_class("btv-tile")
            btn.set_focusable(True)
            btn.set_can_target(True)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            radio = Gtk.Box()
            radio.set_size_request(26, 26)
            radio.set_valign(Gtk.Align.CENTER)
            cls_name = f"btv-radio-{preset['id'].replace('-', '_')}"
            radio.add_css_class("btv-radio-dot")
            radio.add_css_class(cls_name)
            if display is not None:
                sw_prov = Gtk.CssProvider()
                sw_prov.load_from_data(
                    (
                        f".{cls_name} {{ background-color: {preset['canvas']}; "
                        f"border: 3px solid {preset['accent']}; border-radius: 999px; }}\n"
                        f"button.active .{cls_name} {{ background-color: {preset['accent']}; "
                        f"border: 3px solid {preset['accent']}; "
                        f"box-shadow: inset 0 0 0 4px {preset['canvas']}; }}"
                    ).encode()
                )
                Gtk.StyleContext.add_provider_for_display(
                    display, sw_prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
            box.append(radio)

            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            lbl = Gtk.Label(label=preset["name"])
            lbl.add_css_class("btv-caption")
            lbl.set_xalign(0.0)
            text_col.append(lbl)

            sub = Gtk.Label(label=preset["subtitle"])
            sub.add_css_class("btv-subtitle")
            sub.set_xalign(0.0)
            text_col.append(sub)
            box.append(text_col)

            btn.set_child(box)
            btn.connect("clicked", lambda _b, pid=preset["id"]: self.on_pick_theme(pid))
            grid.attach(btn, idx % 3, idx // 3, 1, 1)
            self.tab_nav_buttons["theme"].append(btn)
            self.theme_cards[preset["id"]] = (btn, lbl, preset["name"])

        self._refresh_theme_selection(active_id)

    def show_toast(self, title: str, message: str = "") -> None:
        text = f"{title} — {message}" if message else title
        lbl = getattr(self, "toast_label", None)
        if lbl is not None:
            lbl.set_text(text)
            lbl.set_visible(True)
        timer = getattr(self, "_toast_timer_id", 0)
        if timer:
            GLib.source_remove(timer)
        def _hide():
            self._toast_timer_id = 0
            if getattr(self, "toast_label", None) is not None:
                self.toast_label.set_visible(False)
            return False
        self._toast_timer_id = GLib.timeout_add(3000, _hide)

    def on_pick_theme(self, preset_id: str):
        subprocess.run(["btv-theme-apply", preset_id], check=False)
        self.apply_css()
        self._refresh_theme_selection(preset_id)
        name = self.theme_cards.get(preset_id, (None, None, preset_id))[2]
        notify_osd("Theme Applied", name)
        self.show_toast("Theme Applied", name)

    def _thumb_cache_path(self, src_path: str) -> Path:
        cache_dir = Path.home() / ".cache" / "btv" / "thumbs"
        cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            st = os.stat(src_path)
            key = f"{src_path}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            key = src_path
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        return cache_dir / f"{digest}.png"

    def _load_wallpaper_thumbs_worker(self):
        for path, pic in self._wallpaper_pics:
            cache_file = self._thumb_cache_path(path)
            try:
                if not cache_file.exists():
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 480, 270, False)
                    pb.savev(str(cache_file), "png", [], [])
                tex = Gdk.Texture.new_from_filename(str(cache_file))
                GLib.idle_add(
                    lambda widget=pic, texture=tex: (widget.set_paintable(texture), False)[1],
                    priority=GLib.PRIORITY_LOW,
                )
            except Exception:
                pass

    def build_wallpaper_view(self, container):
        self.tab_nav_cols["wallpaper"] = 3
        self.tab_nav_buttons["wallpaper"] = []
        self._wallpaper_pics = []
        grid = Gtk.Grid(column_homogeneous=True, row_homogeneous=False, column_spacing=20, row_spacing=20)
        container.append(grid)

        disp_w, disp_h = detect_display_resolution()
        for idx, entry in enumerate(collect_wallpaper_entries()):
            path, tier_label = resolve_wallpaper_path(entry, disp_w, disp_h)
            btn = Gtk.Button()
            btn.add_css_class("btv-tile")
            btn.set_focusable(True)
            btn.set_can_target(True)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            frame = Gtk.Frame()
            frame.set_size_request(-1, 160)
            pic = Gtk.Picture()
            pic.set_content_fit(Gtk.ContentFit.COVER)
            pic.set_can_shrink(True)
            pic.set_hexpand(True)
            pic.set_vexpand(True)
            frame.set_child(pic)
            box.append(frame)
            self._wallpaper_pics.append((path, pic))

            caption = f"{entry['label']}  [{tier_label}]"
            lbl = Gtk.Label(label=caption)
            lbl.add_css_class("btv-caption")
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(3)
            box.append(lbl)
            btn.set_child(box)

            btn.connect("clicked", lambda _b, p=path: self.on_pick_wallpaper(p))
            grid.attach(btn, idx % 3, idx // 3, 1, 1)
            self.tab_nav_buttons["wallpaper"].append(btn)

    def on_pick_wallpaper(self, path: str):
        subprocess.run(["plasma-apply-wallpaperimage", path], check=False)
        notify_osd("Wallpaper Applied", os.path.basename(path))
        self.show_toast("Wallpaper Applied", os.path.basename(path))

    def build_audio_view(self, container):
        self.tab_nav_cols["audio"] = 1
        self.tab_nav_buttons["audio"] = []
        sinks = list_audio_sinks()
        if not sinks:
            lbl = Gtk.Label(label="No audio outputs detected via pactl.")
            lbl.add_css_class("btv-caption")
            lbl.set_xalign(0.0)
            container.append(lbl)
            return

        hdr = Gtk.Label(label="Audio Output Sink")
        hdr.add_css_class("btv-caption")
        hdr.set_xalign(0.0)
        container.append(hdr)

        for sink_id, sink_name in sinks:
            btn = Gtk.Button()
            btn.add_css_class("btv-tile")
            btn.set_focusable(True)
            btn.set_can_target(True)
            lbl = Gtk.Label(label=sink_name)
            lbl.add_css_class("btv-caption")
            lbl.set_xalign(0.0)
            btn.set_child(lbl)
            btn.connect("clicked", lambda _b, s=sink_id, n=sink_name: self.on_pick_sink(s, n))
            container.append(btn)
            self.tab_nav_buttons["audio"].append(btn)

    def build_video_view(self, container):
        self.tab_nav_cols["video"] = 2
        self.tab_nav_buttons["video"] = []
        hdr = Gtk.Label(label="UI Scaling")
        hdr.add_css_class("btv-caption")
        hdr.set_xalign(0.0)
        container.append(hdr)

        grid = Gtk.Grid(column_homogeneous=True, row_homogeneous=False, column_spacing=16, row_spacing=16)
        container.append(grid)

        scales = [("100%", "1.0"), ("125%", "1.25"), ("150%", "1.5"), ("200%", "2.0")]
        for idx, (label, factor) in enumerate(scales):
            btn = Gtk.Button()
            btn.add_css_class("btv-tile")
            btn.set_focusable(True)
            btn.set_can_target(True)
            lbl = Gtk.Label(label=label)
            lbl.add_css_class("btv-caption")
            btn.set_child(lbl)
            btn.connect("clicked", lambda _b, f=factor, l=label: self.on_pick_scale(f, l))
            grid.attach(btn, idx % 2, idx // 2, 1, 1)
            self.tab_nav_buttons["video"].append(btn)

    def on_pick_scale(self, factor: str, label: str):
        subprocess.run(
            ["kwriteconfig6", "--file", "kwinrc", "--group", "Xwayland", "--key", "ScaleFactor", factor],
            check=False,
        )
        output_name = ""
        try:
            info = subprocess.check_output(["kscreen-doctor", "-o"], text=True, timeout=2)
            for line in info.splitlines():
                if "Output:" in line:
                    for tok in line.split():
                        if tok.startswith(("HDMI-", "DP-", "eDP-", "VGA-")):
                            output_name = tok
                            break
                    if output_name:
                        break
        except Exception:
            pass
        arg = f"output.{output_name}.scale.{factor}" if output_name else f"scale.{factor}"
        res = subprocess.run(["kscreen-doctor", arg], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            notify_osd("UI Scaling Applied", f"{label} ({output_name or 'default'})")
            self.show_toast("UI Scaling Applied", label)
        else:
            err_lines = [l.strip() for l in (res.stderr or res.stdout or "").splitlines() if l.strip()]
            err = err_lines[-1] if err_lines else "kscreen-doctor failed"
            notify_osd("UI Scaling Note", f"{label}: {err}")
            self.show_toast("UI Scaling Note", err)
    def move_focus(self, delta: int):
        if not self.nav_buttons:
            return
        focused = self.win.get_focus()
        cur = 0
        for i, b in enumerate(self.nav_buttons):
            if b is focused:
                cur = i
                break
        nxt = max(0, min(len(self.nav_buttons) - 1, cur + delta))
        self.nav_buttons[nxt].grab_focus()
        adj = self.scroller.get_vadjustment()
        target = self.nav_buttons[nxt]
        if adj is not None:
            def _ensure_visible(btn=target, vadj=adj):
                alloc = btn.get_allocation()
                if alloc.height <= 0:
                    return False
                top = alloc.y
                bottom = alloc.y + alloc.height
                margin = 24
                cur_val = vadj.get_value()
                page = vadj.get_page_size()
                if top - margin < cur_val:
                    vadj.set_value(max(0.0, top - margin))
                elif bottom + margin > cur_val + page:
                    max_val = max(0.0, vadj.get_upper() - page)
                    vadj.set_value(min(max_val, bottom + margin - page))
                return False
            GLib.idle_add(_ensure_visible)

    def on_key(self, _ctrl, keyval, _keycode, _state):
        tabs = ["theme", "wallpaper", "audio", "video"]
        if keyval in (Gdk.KEY_Escape, Gdk.KEY_BackSpace):
            self.quit()
            return True
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_Page_Down):
            self.switch_tab(tabs[(tabs.index(self.current_tab) + 1) % len(tabs)], focus_zone=self.focus_zone)
            return True
        if keyval in (Gdk.KEY_ISO_Left_Tab, Gdk.KEY_Page_Up):
            self.switch_tab(tabs[(tabs.index(self.current_tab) - 1) % len(tabs)], focus_zone=self.focus_zone)
            return True
        if getattr(self, "focus_zone", "grid") == "tabs":
            cur_t = tabs.index(self.current_tab)
            if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
                nxt_t = tabs[(cur_t - 1) % len(tabs)]
                self.switch_tab(nxt_t, focus_zone="tabs")
                return True
            if keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
                nxt_t = tabs[(cur_t + 1) % len(tabs)]
                self.switch_tab(nxt_t, focus_zone="tabs")
                return True
            if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
                self.focus_zone = "grid"
                if self.nav_buttons:
                    self.nav_buttons[0].grab_focus()
                return True
            if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
                return True
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
            self.move_focus(-1)
            return True
        if keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
            self.move_focus(1)
            return True
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            focused = self.win.get_focus()
            cur = next((i for i, b in enumerate(self.nav_buttons) if b is focused), 0)
            if cur < self.nav_cols:
                self.focus_zone = "tabs"
                tb = self.tab_buttons.get(self.current_tab)
                if tb is not None:
                    tb.grab_focus()
                return True
            self.move_focus(-self.nav_cols)
            return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            self.move_focus(self.nav_cols)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            focused = self.win.get_focus()
            if isinstance(focused, Gtk.Button):
                focused.emit("clicked")
                return True
        return False


if __name__ == "__main__":
    raise SystemExit(BtvSettingsApp(initial_tab()).run([]))
