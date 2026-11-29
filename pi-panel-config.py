#!/usr/bin/env python3
"""Pi Panel Config - settings GUI for Pi Panel.

A normal desktop window (not pinned to the small panel) with a
desktop shortcut and a menu entry, installed by install.sh, and
also launched by the CONFIG button on the dashboard itself.

Tabs:
  Displays  Every screen the compositor reports, discovered live -
            nothing hardcoded. Per screen: rotation 0/90/180/270,
            mirror (flip), scale, on/off, with quick presets for
            "Upside down" (the stand-it-on-the-other-flat-side case)
            and "Portrait". Applying is live via wlr-randr and is
            saved to ~/.config/pi-panel/config.json, so the choice
            survives reboots and is honoured by the display layout
            script instead of being reverted by it. Every apply is
            guarded by a 15-second keep/revert prompt, the way real
            display settings work: rotate the wrong way on a
            touch-only panel and it undoes itself if you can't
            confirm.
  Panel     Dashboard preferences the panel app reads from the
            same config file: temperature unit, 12/24h clock,
            refresh interval, start-on-boot.
  System    Live SoC temperature and the decoded power/thermal
            history (vcgencmd get_throttled) in plain words - the
            "was that heat or was that power?" answer, on screen.
  Update    One button. It runs pi-panel-update, a small permanent
            stub whose only job is to fetch the CURRENT installer
            from GitHub and run it - the update logic is never a
            stale local copy, so the updater is never one update
            behind. Output streams into the tab; when it finishes,
            a button restarts the dashboard on the new version.

Usage: pi-panel-config.py [--selftest] [--apply-saved]
Buttons fire on press, like the dashboard's - resistive touch can
drift during a hold and cancel a release.
"""

import os
import queue
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pipanel_common as pc

BIN_DIR = os.path.expanduser("~/.local/bin")
UPDATE_STUB = os.path.join(BIN_DIR, "pi-panel-update")
AUTOSTART = os.path.expanduser("~/.config/labwc/autostart")
KEEP_TIMEOUT_S = 15

BG = "#101418"
TILE = "#1a2129"
TEXT = "#e8eef4"
MUTED = "#8fa3b5"
GREEN = "#57d977"
AMBER = "#f5b942"
RED = "#f0564a"
ACCENT = "#4da3ff"
BTN = "#2a3542"
FONT = "DejaVu Sans"


def press_button(parent, command, **kw):
    import tkinter as tk
    b = tk.Button(parent, **kw)
    b.bind("<ButtonPress-1>", lambda e: command())
    return b


class OutputCard:
    """Controls for one live output, seeded from its saved settings
    if it has any, else from its current live state."""

    def __init__(self, app, parent, out):
        import tkinter as tk
        self.app = app
        self.tk = tk
        self.out = out
        name = out["name"]
        saved = pc.saved_display(app.cfg, name)
        if saved:
            rot, mir = int(saved.get("rotation", 0)), \
                bool(saved.get("mirror", False))
            scale, enabled = float(saved.get("scale", out["scale"])), \
                bool(saved.get("enabled", out["enabled"]))
        else:
            rot, mir = pc.parse_transform(out["transform"])
            scale, enabled = out["scale"], out["enabled"]
        self.rotation = tk.IntVar(value=rot)
        self.mirror = tk.BooleanVar(value=mir)
        self.scale = tk.DoubleVar(value=scale)
        self.enabled = tk.BooleanVar(value=enabled)

        frame = tk.Frame(parent, bg=TILE, padx=10, pady=8)
        frame.pack(fill="x", padx=6, pady=5)
        title = name + ("  —  " + out["description"] if out["description"]
                        else "")
        tk.Label(frame, text=title, bg=TILE, fg=TEXT,
                 font=(FONT, 12, "bold"), anchor="w").pack(fill="x")
        mode = out["current_mode"]
        state = "off" if not out["enabled"] else \
            "%dx%d at %s, now %s" % (mode[0], mode[1],
                                     out["position"], out["transform"]) \
            if mode and out["position"] else "on"
        tk.Label(frame, text=state, bg=TILE, fg=MUTED,
                 font=(FONT, 9), anchor="w").pack(fill="x")

        row = tk.Frame(frame, bg=TILE)
        row.pack(fill="x", pady=(6, 0))
        tk.Label(row, text="Rotate:", bg=TILE, fg=MUTED,
                 font=(FONT, 10, "bold")).pack(side="left")
        for r in pc.ROTATIONS:
            tk.Radiobutton(row, text="%d°" % r, variable=self.rotation,
                           value=r, bg=TILE, fg=TEXT, selectcolor=BTN,
                           activebackground=TILE, activeforeground=TEXT,
                           font=(FONT, 10)).pack(side="left")
        tk.Checkbutton(row, text="Mirror (flip)", variable=self.mirror,
                       bg=TILE, fg=TEXT, selectcolor=BTN,
                       activebackground=TILE, activeforeground=TEXT,
                       font=(FONT, 10)).pack(side="left", padx=(10, 0))

        row2 = tk.Frame(frame, bg=TILE)
        row2.pack(fill="x", pady=(4, 0))
        tk.Label(row2, text="Scale:", bg=TILE, fg=MUTED,
                 font=(FONT, 10, "bold")).pack(side="left")
        tk.OptionMenu(row2, self.scale, *pc.SCALES).pack(side="left")
        tk.Checkbutton(row2, text="Screen on", variable=self.enabled,
                       bg=TILE, fg=TEXT, selectcolor=BTN,
                       activebackground=TILE, activeforeground=TEXT,
                       font=(FONT, 10)).pack(side="left", padx=(10, 0))
        press_button(row2, lambda: self.preset(180, False),
                     text="Upside down", bg=BTN, fg=TEXT, bd=0,
                     activebackground="#3a4a5c", activeforeground=TEXT,
                     font=(FONT, 10, "bold")).pack(side="right", padx=3)
        press_button(row2, lambda: self.preset(90, False),
                     text="Portrait", bg=BTN, fg=TEXT, bd=0,
                     activebackground="#3a4a5c", activeforeground=TEXT,
                     font=(FONT, 10, "bold")).pack(side="right", padx=3)
        press_button(row2, self.apply,
                     text="APPLY", bg=ACCENT, fg="#08131f", bd=0,
                     activebackground="#79bcff", activeforeground="#08131f",
                     font=(FONT, 11, "bold")).pack(side="right", padx=3)

    def preset(self, rotation, mirror):
        self.rotation.set(rotation)
        self.mirror.set(mirror)
        self.apply()

    def apply(self):
        app = self.app
        name = self.out["name"]
        old = {"transform": self.out["transform"],
               "scale": self.out["scale"], "enabled": self.out["enabled"]}
        new_transform = pc.transform_for(self.rotation.get(),
                                         self.mirror.get())
        ok, msg = pc.apply_output(name, transform=new_transform,
                                  scale=self.scale.get(),
                                  enabled=self.enabled.get())
        if not ok:
            app.status("%s: %s" % (name, msg), RED)
            pc.log("apply %s failed: %s" % (name, msg))
            return
        app.cfg.setdefault("displays", {})[name] = {
            "rotation": self.rotation.get(), "mirror": self.mirror.get(),
            "scale": self.scale.get(), "enabled": self.enabled.get()}
        pc.save_config(app.cfg)
        pc.log("applied %s -> %s scale %g enabled %s"
               % (name, new_transform, self.scale.get(),
                  self.enabled.get()))
        app.status("%s set to %s — saved." % (name, new_transform), GREEN)
        if self.enabled.get():
            app.keep_or_revert(self, old)


class App:
    def __init__(self, root):
        import tkinter as tk
        import tkinter.ttk as ttk
        self.tk = tk
        self.root = root
        self.cfg = pc.load_config()
        self.cards = []
        self.update_q = queue.Queue()
        self.update_running = False

        root.title("Pi Panel Config")
        root.configure(bg=BG)
        root.geometry("700x540")
        root.minsize(480, 320)

        header = tk.Frame(root, bg=BG)
        header.pack(fill="x", padx=10, pady=(8, 0))
        tk.Label(header, text="Pi Panel Config", bg=BG, fg=TEXT,
                 font=(FONT, 15, "bold")).pack(side="left")
        tk.Label(header, text="v%s  ·  Trinity Nexus" % pc.VERSION,
                 bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left",
                                                         padx=8)
        self.status_label = tk.Label(root, text="", bg=BG, fg=MUTED,
                                     font=(FONT, 10), anchor="w")
        self.status_label.pack(fill="x", padx=10)

        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.tab_displays = tk.Frame(nb, bg=BG)
        self.tab_panel = tk.Frame(nb, bg=BG)
        self.tab_widgets = tk.Frame(nb, bg=BG)
        self.tab_system = tk.Frame(nb, bg=BG)
        self.tab_update = tk.Frame(nb, bg=BG)
        nb.add(self.tab_displays, text="Displays")
        nb.add(self.tab_panel, text="Panel")
        nb.add(self.tab_widgets, text="Widgets")
        nb.add(self.tab_system, text="System")
        nb.add(self.tab_update, text="Update")

        self._build_displays_tab()
        self._build_panel_tab()
        self._build_widgets_tab()
        self._build_system_tab()
        self._build_update_tab()

    def status(self, text, color=MUTED):
        self.status_label.config(text=text, fg=color)

    # ---------------------------------------------------------- Displays
    def _build_displays_tab(self):
        tk = self.tk
        top = tk.Frame(self.tab_displays, bg=BG)
        top.pack(fill="x", padx=6, pady=6)
        tk.Label(top, text="Every connected screen. Changes apply live "
                           "and are saved — they come back after reboot.",
                 bg=BG, fg=MUTED, font=(FONT, 9),
                 wraplength=520, justify="left").pack(side="left")
        press_button(top, self.refresh_displays, text="Refresh list",
                     bg=BTN, fg=TEXT, bd=0, activebackground="#3a4a5c",
                     activeforeground=TEXT,
                     font=(FONT, 10, "bold")).pack(side="right")
        # scrollable card list: on the 480x320 panel itself, two
        # screens' worth of cards do not fit without scrolling
        canvas = tk.Canvas(self.tab_displays, bg=BG,
                           highlightthickness=0)
        bar = tk.Scrollbar(self.tab_displays, orient="vertical",
                           command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.cards_frame = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=self.cards_frame,
                                   anchor="nw")

        def _on_cfg(_e):
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfigure(win, width=canvas.winfo_width())
        self.cards_frame.bind("<Configure>", _on_cfg)
        canvas.bind("<MouseWheel>", lambda e: canvas.yview_scroll(
            -1 if e.delta > 0 else 1, "units"))
        canvas.bind("<Button-4>", lambda e: canvas.yview_scroll(
            -1, "units"))
        canvas.bind("<Button-5>", lambda e: canvas.yview_scroll(
            1, "units"))
        self.refresh_displays()

    def refresh_displays(self):
        for w in self.cards_frame.winfo_children():
            w.destroy()
        self.cards = []
        outs = pc.list_outputs()
        if not outs:
            self.tk.Label(self.cards_frame,
                          text="No screens found (wlr-randr gave "
                               "nothing back).", bg=BG, fg=AMBER,
                          font=(FONT, 11)).pack(padx=10, pady=10)
            return
        for out in outs:
            if out["name"] == "BothScreens" or \
                    out["name"].startswith("HEADLESS"):
                continue  # virtual Pi Connect output: not a real screen
            self.cards.append(OutputCard(self, self.cards_frame, out))

    def keep_or_revert(self, card, old):
        """15 s safety net after a live orientation change."""
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("Keep this orientation?")
        win.configure(bg=BG)
        label = tk.Label(win, text="", bg=BG, fg=TEXT,
                         font=(FONT, 12, "bold"))
        label.pack(padx=16, pady=(14, 6))
        row = tk.Frame(win, bg=BG)
        row.pack(pady=(0, 14))
        state = {"done": False}

        def keep():
            state["done"] = True
            win.destroy()
            self.refresh_displays()

        def revert():
            if state["done"]:
                return
            state["done"] = True
            pc.apply_output(card.out["name"], transform=old["transform"],
                            scale=old["scale"], enabled=old["enabled"])
            rot, mir = pc.parse_transform(old["transform"])
            self.cfg.setdefault("displays", {})[card.out["name"]] = {
                "rotation": rot, "mirror": mir, "scale": old["scale"],
                "enabled": old["enabled"]}
            pc.save_config(self.cfg)
            pc.log("reverted %s to %s (not confirmed)"
                   % (card.out["name"], old["transform"]))
            try:
                win.destroy()
            except tk.TclError:
                pass
            self.status("%s reverted to %s."
                        % (card.out["name"], old["transform"]), AMBER)
            self.refresh_displays()

        press_button(row, keep, text="KEEP IT", bg=GREEN, fg="#08130a",
                     bd=0, activebackground="#7ae78f",
                     activeforeground="#08130a",
                     font=(FONT, 12, "bold"), width=10).pack(side="left",
                                                             padx=6)
        press_button(row, revert, text="REVERT", bg=BTN, fg=TEXT, bd=0,
                     activebackground="#3a4a5c", activeforeground=TEXT,
                     font=(FONT, 12, "bold"), width=10).pack(side="left",
                                                             padx=6)

        def countdown(n):
            if state["done"]:
                return
            if n <= 0:
                revert()
                return
            label.config(text="Keep %s at this orientation?\n"
                              "Reverting in %d s…"
                              % (card.out["name"], n))
            win.after(1000, countdown, n - 1)
        countdown(KEEP_TIMEOUT_S)

    # ---------------------------------------------------------- Panel
    def _build_panel_tab(self):
        tk = self.tk
        p = self.cfg.setdefault("panel", {})
        f = tk.Frame(self.tab_panel, bg=BG, padx=12, pady=10)
        f.pack(fill="both", expand=True)
        self.p_temp_unit = tk.StringVar(value=p.get("temp_unit", "C"))
        self.p_clock24 = tk.BooleanVar(value=bool(p.get("clock_24h",
                                                        False)))
        self.p_refresh = tk.IntVar(value=int(p.get("refresh_seconds", 1)))
        self.p_autostart = tk.BooleanVar(value=self._autostart_present())
        _scr = p.get("screen")
        if _scr not in ("touchscreen", "hdmi", "both"):
            _scr = "both" if p.get("fallback_hdmi", True) \
                else "touchscreen"
        self.p_screen = tk.StringVar(value=_scr)
        self.p_movable = tk.BooleanVar(
            value=bool(p.get("movable", False)))
        self.p_topmost = tk.BooleanVar(
            value=bool(p.get("always_on_top", False)))

        def row(label):
            r = tk.Frame(f, bg=BG)
            r.pack(fill="x", pady=5)
            tk.Label(r, text=label, bg=BG, fg=MUTED,
                     font=(FONT, 11, "bold"), width=20,
                     anchor="w").pack(side="left")
            return r
        r = row("Temperature shows as")
        for val, txt in (("F", "°F"), ("C", "°C")):
            tk.Radiobutton(r, text=txt, variable=self.p_temp_unit,
                           value=val, bg=BG, fg=TEXT, selectcolor=BTN,
                           activebackground=BG, activeforeground=TEXT,
                           font=(FONT, 11)).pack(side="left")
        r = row("Clock")
        tk.Radiobutton(r, text="12-hour", variable=self.p_clock24,
                       value=False, bg=BG, fg=TEXT, selectcolor=BTN,
                       activebackground=BG, activeforeground=TEXT,
                       font=(FONT, 11)).pack(side="left")
        tk.Radiobutton(r, text="24-hour", variable=self.p_clock24,
                       value=True, bg=BG, fg=TEXT, selectcolor=BTN,
                       activebackground=BG, activeforeground=TEXT,
                       font=(FONT, 11)).pack(side="left")
        r = row("Stats refresh")
        for s in (1, 2, 5):
            tk.Radiobutton(r, text="%ds" % s, variable=self.p_refresh,
                           value=s, bg=BG, fg=TEXT, selectcolor=BTN,
                           activebackground=BG, activeforeground=TEXT,
                           font=(FONT, 11)).pack(side="left")
        r = row("Dashboard")
        tk.Checkbutton(r, text="Start on boot", variable=self.p_autostart,
                       bg=BG, fg=TEXT, selectcolor=BTN,
                       activebackground=BG, activeforeground=TEXT,
                       font=(FONT, 11)).pack(side="left")
        r = row("Panel screen")
        for val, txt in (("touchscreen", "Touchscreen"),
                         ("hdmi", "HDMI"),
                         ("both", "Both (auto)")):
            tk.Radiobutton(r, text=txt, variable=self.p_screen,
                           value=val, bg=BG, fg=TEXT, selectcolor=BTN,
                           activebackground=BG,
                           activeforeground=TEXT,
                           font=(FONT, 11)).pack(side="left")
        r = row("Window")
        tk.Checkbutton(r, text="Movable", variable=self.p_movable,
                       bg=BG, fg=TEXT, selectcolor=BTN,
                       activebackground=BG, activeforeground=TEXT,
                       font=(FONT, 11)).pack(side="left")
        tk.Checkbutton(r, text="Always on top",
                       variable=self.p_topmost,
                       bg=BG, fg=TEXT, selectcolor=BTN,
                       activebackground=BG, activeforeground=TEXT,
                       font=(FONT, 11)).pack(side="left")
        press_button(f, self.save_panel_prefs, text="SAVE PANEL SETTINGS",
                     bg=ACCENT, fg="#08131f", bd=0,
                     activebackground="#79bcff", activeforeground="#08131f",
                     font=(FONT, 12, "bold")).pack(pady=14)
        tk.Label(f, text="The dashboard picks changes up within a few "
                         "seconds — no restart needed.",
                 bg=BG, fg=MUTED, font=(FONT, 9)).pack()

    def _autostart_present(self):
        try:
            with open(AUTOSTART) as fh:
                return "pi-panel.py" in fh.read()
        except OSError:
            return False

    def _set_autostart(self, on):
        try:
            lines = []
            if os.path.exists(AUTOSTART):
                with open(AUTOSTART) as fh:
                    lines = fh.read().splitlines()
            lines = [l for l in lines if "pi-panel.py" not in l]
            if on:
                lines.append("python3 %s/pi-panel.py >/dev/null 2>&1 &"
                             % BIN_DIR)
            os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
            with open(AUTOSTART, "w") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as e:
            self.status("Autostart change failed: %s" % e, RED)

    def save_panel_prefs(self):
        self.cfg.setdefault("panel", {}).update({
            "temp_unit": self.p_temp_unit.get(),
            "clock_24h": bool(self.p_clock24.get()),
            "refresh_seconds": int(self.p_refresh.get()),
            "screen": self.p_screen.get(),
            "fallback_hdmi": self.p_screen.get() != "touchscreen",
            "movable": bool(self.p_movable.get()),
            "always_on_top": bool(self.p_topmost.get())})
        pc.save_config(self.cfg)
        self._set_autostart(bool(self.p_autostart.get()))
        pc.log("panel prefs saved: %s autostart=%s"
               % (self.cfg["panel"], self.p_autostart.get()))
        self.status("Panel settings saved.", GREEN)

    # ---------------------------------------------------------- Widgets
    def _build_widgets_tab(self):
        tk = self.tk
        p = self.cfg.setdefault("panel", {})
        self.w_selected = list(p.get("widgets", pc.DEFAULT_WIDGETS))
        self.w_cols = tk.IntVar(value=int(p.get("grid_columns", 0)))
        f = tk.Frame(self.tab_widgets, bg=BG, padx=12, pady=10)
        f.pack(fill="both", expand=True)
        tk.Label(f, text="Pick what the dashboard shows — up to %d "
                         "widgets in a grid no bigger than 5 across x "
                         "2 down. The header and the REBOOT / SHUTDOWN "
                         "buttons always stay. Order here is the order "
                         "on the panel, left to right, top row first."
                 % pc.MAX_WIDGETS, bg=BG, fg=MUTED, font=(FONT, 9),
                 wraplength=560, justify="left").pack(anchor="w")

        lists = tk.Frame(f, bg=BG)
        lists.pack(fill="x", pady=8)
        left = tk.Frame(lists, bg=BG)
        left.pack(side="left", fill="both", expand=True)
        tk.Label(left, text="On the panel (in order)", bg=BG, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(anchor="w")
        self.w_sel_list = tk.Listbox(left, height=8, bg=TILE, fg=TEXT,
                                     selectbackground=ACCENT,
                                     font=(FONT, 10))
        self.w_sel_list.pack(fill="both", expand=True)
        mid = tk.Frame(lists, bg=BG, padx=6)
        mid.pack(side="left")
        for txt, cmd in (("↑ Up", lambda: self._w_move(-1)),
                         ("↓ Down", lambda: self._w_move(1)),
                         ("← Add", self._w_add),
                         ("Remove →", self._w_remove)):
            press_button(mid, cmd, text=txt, bg=BTN, fg=TEXT, bd=0,
                         activebackground="#3a4a5c",
                         activeforeground=TEXT, font=(FONT, 10, "bold"),
                         width=9).pack(pady=2)
        right = tk.Frame(lists, bg=BG)
        right.pack(side="left", fill="both", expand=True)
        tk.Label(right, text="Available", bg=BG, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(anchor="w")
        self.w_avail_list = tk.Listbox(right, height=8, bg=TILE,
                                       fg=TEXT, selectbackground=ACCENT,
                                       font=(FONT, 10))
        self.w_avail_list.pack(fill="both", expand=True)

        cols = tk.Frame(f, bg=BG)
        cols.pack(fill="x", pady=2)
        tk.Label(cols, text="Columns:", bg=BG, fg=MUTED,
                 font=(FONT, 10, "bold")).pack(side="left")
        for val, txt in ((0, "Auto"), (1, "1"), (2, "2"), (3, "3"),
                         (4, "4"), (5, "5")):
            tk.Radiobutton(cols, text=txt, variable=self.w_cols,
                           value=val, bg=BG, fg=TEXT, selectcolor=BTN,
                           activebackground=BG, activeforeground=TEXT,
                           font=(FONT, 10),
                           command=self._w_refresh).pack(side="left")
        self.w_info = tk.Label(f, text="", bg=BG, fg=MUTED,
                               font=(FONT, 9))
        self.w_info.pack(anchor="w", pady=2)
        press_button(f, self.save_widgets, text="SAVE WIDGETS",
                     bg=ACCENT, fg="#08131f", bd=0,
                     activebackground="#79bcff", activeforeground="#08131f",
                     font=(FONT, 12, "bold")).pack(pady=6)
        self._w_refresh()

    def _w_refresh(self):
        names = dict((wid, name) for wid, name, _ in pc.WIDGET_CATALOG)
        self.w_sel_list.delete(0, "end")
        for wid in self.w_selected:
            self.w_sel_list.insert("end", names.get(wid, wid))
        self.w_avail_list.delete(0, "end")
        self._w_avail_ids = [wid for wid, _, _ in pc.WIDGET_CATALOG
                             if wid not in self.w_selected]
        for wid in self._w_avail_ids:
            self.w_avail_list.insert("end", names[wid])
        import math
        n = max(1, len(self.w_selected))
        cols = self.w_cols.get() or (math.ceil(n / (1 if n <= 3 else 2)))
        cols = min(cols, n, 5)
        rows = math.ceil(n / cols)
        self.w_info.config(text="Grid: %d across x %d down  ·  "
                                "%d of %d widgets picked"
                           % (cols, rows, len(self.w_selected),
                              pc.MAX_WIDGETS))

    def _w_add(self):
        sel = self.w_avail_list.curselection()
        if not sel:
            return
        if len(self.w_selected) >= pc.MAX_WIDGETS:
            self.status("That's the full 5x2 grid — remove one first.",
                        AMBER)
            return
        self.w_selected.append(self._w_avail_ids[sel[0]])
        self._w_refresh()

    def _w_remove(self):
        sel = self.w_sel_list.curselection()
        if not sel:
            return
        if len(self.w_selected) <= 1:
            self.status("The panel needs at least one widget.", AMBER)
            return
        del self.w_selected[sel[0]]
        self._w_refresh()

    def _w_move(self, delta):
        sel = self.w_sel_list.curselection()
        if not sel:
            return
        i = sel[0]
        j = i + delta
        if not (0 <= j < len(self.w_selected)):
            return
        self.w_selected[i], self.w_selected[j] = \
            self.w_selected[j], self.w_selected[i]
        self._w_refresh()
        self.w_sel_list.selection_set(j)

    def save_widgets(self):
        self.cfg.setdefault("panel", {})["widgets"] = \
            list(self.w_selected)
        self.cfg["panel"]["grid_columns"] = int(self.w_cols.get())
        pc.save_config(self.cfg)
        pc.log("widgets saved: %s cols=%s"
               % (self.w_selected, self.w_cols.get()))
        self.status("Widgets saved — the panel rebuilds its grid "
                    "within a few seconds.", GREEN)

    # ---------------------------------------------------------- System
    def _build_system_tab(self):
        tk = self.tk
        f = tk.Frame(self.tab_system, bg=BG, padx=12, pady=10)
        f.pack(fill="both", expand=True)
        self.sys_text = tk.Label(f, text="", bg=BG, fg=TEXT,
                                 font=(FONT, 11), justify="left",
                                 anchor="nw")
        self.sys_text.pack(fill="both", expand=True)
        press_button(f, self.refresh_system, text="REFRESH", bg=BTN,
                     fg=TEXT, bd=0, activebackground="#3a4a5c",
                     activeforeground=TEXT,
                     font=(FONT, 11, "bold")).pack(pady=6)
        self.refresh_system()

    def refresh_system(self):
        import pipanel_common as _pc
        lines = []
        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as fh:
                c = int(fh.read().strip()) / 1000.0
            lines.append("SoC temperature: %.0f°C / %.0f°F"
                         % (c, c * 9 / 5 + 32))
            lines.append("Throttling starts around 80-85°C — the Pi "
                         "slows down before it would shut off.\n")
        except (OSError, ValueError):
            pass
        val, decoded = _pc.throttled_status()
        if val is None:
            lines.append("Power/thermal history: vcgencmd not "
                         "available on this system.")
        else:
            lines.append("Power / thermal history since boot "
                         "(0x%x):" % val)
            lines += ["  • " + d for d in decoded]
            if val & 0x10001:
                lines.append("\nUndervoltage in that list = the power "
                             "supply or cable sagged. A Pi that cuts "
                             "out with NO slowdown first is almost "
                             "always this, not heat.")
        self.sys_text.config(text="\n".join(lines))

    # ---------------------------------------------------------- Update
    def _build_update_tab(self):
        tk = self.tk
        f = tk.Frame(self.tab_update, bg=BG, padx=12, pady=10)
        f.pack(fill="both", expand=True)
        tk.Label(f, text="Installed version: %s" % pc.VERSION, bg=BG,
                 fg=TEXT, font=(FONT, 12, "bold")).pack(anchor="w")
        tk.Label(f, text="Update fetches the current Pi Panel from "
                         "GitHub and runs its installer — fresh every "
                         "time, never a stored copy. The dashboard "
                         "restarts on the new version when it's done.",
                 bg=BG, fg=MUTED, font=(FONT, 9), wraplength=540,
                 justify="left").pack(anchor="w", pady=(2, 8))
        self.update_btn = press_button(f, self.run_update,
                                       text="UPDATE PI PANEL NOW",
                                       bg=ACCENT, fg="#08131f", bd=0,
                                       activebackground="#79bcff",
                                       activeforeground="#08131f",
                                       font=(FONT, 13, "bold"))
        self.update_btn.pack(anchor="w")
        self.update_out = tk.Text(f, bg=TILE, fg=TEXT, font=(FONT, 9),
                                  height=12, wrap="word")
        self.update_out.pack(fill="both", expand=True, pady=8)
        self.restart_btn = press_button(f, self.restart_panel,
                                        text="RESTART DASHBOARD",
                                        bg=GREEN, fg="#08130a", bd=0,
                                        activebackground="#7ae78f",
                                        activeforeground="#08130a",
                                        font=(FONT, 11, "bold"))
        # shown only after a successful update (packed by poller)

    def run_update(self):
        if self.update_running:
            return
        stub = UPDATE_STUB
        if not os.path.exists(stub):
            # running from a repo checkout, not an install
            stub = os.path.join(os.path.dirname(
                os.path.abspath(__file__)), "pi-panel-update.sh")
        if not os.path.exists(stub):
            self._update_line("Update stub not found — reinstall "
                              "Pi Panel first.")
            return
        self.update_running = True
        self.update_btn.config(state="disabled")
        self._update_line("Starting update (fetching from GitHub)…")

        def worker():
            try:
                proc = subprocess.Popen(["sh", stub],
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT,
                                        text=True)
                for line in proc.stdout:
                    self.update_q.put(line.rstrip())
                rc = proc.wait()
                self.update_q.put(("__done__", rc))
            except OSError as e:
                self.update_q.put(("__done__", "error: %r" % e))
        threading.Thread(target=worker, daemon=True).start()
        self.root.after(150, self._poll_update)

    def _update_line(self, text):
        self.update_out.insert("end", text + "\n")
        self.update_out.see("end")

    def _poll_update(self):
        done = None
        while True:
            try:
                item = self.update_q.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, tuple):
                done = item[1]
            else:
                self._update_line(item)
        if done is None:
            self.root.after(150, self._poll_update)
            return
        self.update_running = False
        self.update_btn.config(state="normal")
        if done == 0:
            self._update_line("Update finished. Restart the dashboard "
                              "to run the new version.")
            self.restart_btn.pack(anchor="w")
            pc.log("update via GUI succeeded")
        else:
            self._update_line("Update FAILED (exit %s). Nothing was "
                              "restarted; the old version is still "
                              "running." % (done,))
            pc.log("update via GUI failed: %r" % (done,))

    def restart_panel(self):
        subprocess.run(["pkill", "-f", "pi-panel\\.py"],
                       capture_output=True)
        subprocess.Popen(["python3", os.path.join(BIN_DIR,
                                                  "pi-panel.py")],
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         start_new_session=True)
        self.status("Dashboard restarting on the new version.", GREEN)


def selftest():
    outs = pc.list_outputs()
    print("outputs:", [(o["name"], o["transform"]) for o in outs])
    print("config:", pc.load_config())
    print("throttled:", pc.throttled_status())
    # build the full UI headlessly (under Xvfb) and tear it down
    import tkinter as tk
    root = tk.Tk()
    app = App(root)
    print("cards built:", len(app.cards))
    root.after(300, root.destroy)
    root.mainloop()
    print("ui selftest ok")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    if "--apply-saved" in sys.argv:
        for line in pc.apply_saved():
            pc.log("apply-saved: " + line)
        return 0
    import tkinter as tk
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
