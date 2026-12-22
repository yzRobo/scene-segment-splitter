"""
gui.py - Scene Segment Splitter GUI

A modern tkinter front-end for the shared VideoProcessor engine:
  * pick input/output folders (the episode list is chosen from the show name),
  * preview where every file would be cut, then split with real-time progress,
  * tune the intro, credits and detection when the automatics need help,
  * build episode-list CSVs from pasted text, and
  * update itself from the latest GitHub release.

Threading: all Tk widget access happens on the main thread. The worker thread
only pushes messages onto a queue (drained by check_ui_queue via root.after) and
never touches a widget directly.

Theme: uses the Sun Valley ttk theme (sv-ttk) when installed, with a light/dark
toggle, and falls back gracefully to a built-in ttk theme otherwise.
"""

import os
import sys
import json
import queue
import subprocess
import threading
import traceback
import webbrowser
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import ttk, filedialog, messagebox

from video_processor_gui import VideoProcessorGUI
from episode_formatter import EpisodeFormatter
from process_videos import AUTO_LIST, CUT_LOSSLESS, CUT_EXACT, setup_logging
from version import __version__
import updater

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
LISTS_DIR = os.path.join(APP_DIR, "episode_lists")
AUTO_LIST_LABEL = "Auto (match the show name)"

DETECTION_METHODS = [
    "Comprehensive (All Methods)",
    "Standard Blackdetect Only",
    "Histogram Analysis",
    "Scene Change Detection",
]
TRANSITION_MODES = ["Smart", "Select Latest Transition", "Select Earliest Transition"]
SPLIT_POINTS = ["At Start of Fade", "After Fade"]
CUT_MODES = [CUT_LOSSLESS, CUT_EXACT]
# Shown text -> value stored in configs.
EXTRA_MODES = {"Auto-detect": "auto", "Fixed length": "fixed", "Off": "off"}
FAILURE_MODES = {"Copy the file unsplit": "copy", "Split at the estimate": "midpoint",
                 "Skip the file": "skip"}
EXISTS_MODES = {"Keep both": "keep both", "Skip": "skip", "Overwrite": "overwrite"}

DEFAULTS = {
    "input_folder": os.path.join(APP_DIR, "input_videos"),
    "output_folder": os.path.join(APP_DIR, "output_videos"),
    "episode_csv": AUTO_LIST,
    "intro_mode": "auto", "intro_duration": 0,
    "credits_mode": "auto", "credits_duration": 0,
    "auto_target": True, "target_time": 710, "time_margin": 120,
    "black_duration": "0.2", "pixel_threshold": "0.15", "picture_threshold": "0.95",
    "transition_selection": TRANSITION_MODES[0], "split_point": SPLIT_POINTS[0],
    "detection_method": DETECTION_METHODS[0], "cut_mode": CUT_LOSSLESS,
    "on_detection_failure": "copy", "if_exists": "keep both",
}


def _label_for(mapping, value):
    """The shown text for a stored value (the first one if it is unknown)."""
    return next((k for k, v in mapping.items() if v == value), next(iter(mapping)))


class VideoSplitterGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Scene Segment Splitter")
        height = min(820, self.root.winfo_screenheight() - 100)
        self.root.geometry(f"980x{height}")
        self.root.minsize(860, min(600, height))

        # State (filled from DEFAULTS / settings.json by _apply_config)
        self.input_folder = tk.StringVar()
        self.output_folder = tk.StringVar()
        self.episode_csv = tk.StringVar()
        self.intro_mode_var = tk.StringVar()
        self.intro_duration = tk.StringVar()
        self.credits_mode_var = tk.StringVar()
        self.credits_duration = tk.StringVar()
        self.auto_target = tk.BooleanVar()
        self.target_time = tk.StringVar()
        self.time_margin = tk.StringVar()
        self.black_duration = tk.StringVar()
        self.pixel_threshold = tk.StringVar()
        self.picture_threshold = tk.StringVar()
        self.detection_method_var = tk.StringVar()
        self.transition_selection_var = tk.StringVar()
        self.split_point_var = tk.StringVar()
        self.cut_mode_var = tk.StringVar()
        self.failure_mode_var = tk.StringVar()
        self.exists_mode_var = tk.StringVar()

        saved = self._read_settings()
        self.theme = "light" if saved.get("theme") == "light" else "dark"
        self.check_updates_var = tk.BooleanVar(value=bool(saved.get("check_updates", True)))
        self.exit_code = 0
        self.release = None
        self.updating = False

        self.processing = False
        self.processor_thread = None
        self.processor_instance = None
        self.ui_queue: "queue.Queue" = queue.Queue()

        self._init_theme()
        self._init_fonts()
        self._build_ui()
        self._apply_config({**DEFAULTS, **saved})

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.check_ui_queue)
        if self.check_updates_var.get() and not updater.is_git_checkout():
            self.check_for_updates(manual=False)

    # ------------------------------------------------------------- settings
    @staticmethod
    def _read_settings():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_settings(self):
        data = {**self.get_current_config(), "theme": self.theme,
                "check_updates": bool(self.check_updates_var.get())}
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
        except OSError:
            pass  # not worth interrupting anyone for

    # ---------------------------------------------------------------- theme
    def _init_theme(self):
        self._sv_ttk = None
        try:
            import sv_ttk
            sv_ttk.set_theme(self.theme)
            self._sv_ttk = sv_ttk
        except Exception:
            try:
                ttk.Style().theme_use("clam")
            except tk.TclError:
                pass

    def _init_fonts(self):
        self.font_title = tkfont.Font(family="Segoe UI", size=20, weight="bold")
        self.font_sub = tkfont.Font(family="Segoe UI", size=10)
        self.font_mono = tkfont.Font(family="Consolas", size=10)
        self._init_styles()

    def _init_styles(self):
        style = ttk.Style()
        style.configure("Title.TLabel", font=self.font_title)
        style.configure("Sub.TLabel", font=self.font_sub, foreground="#8a8a8a")
        style.configure("Section.TLabelframe.Label", font=("Segoe UI", 10, "bold"))

    def toggle_theme(self):
        if self._sv_ttk:
            self._sv_ttk.toggle_theme()
            self.theme = self._sv_ttk.get_theme()
            self.theme_btn.config(text=self._theme_label())
            self._init_styles()  # a theme switch resets custom styles

    def _theme_label(self):
        return "Light mode" if self.theme == "dark" else "Dark mode"

    # ------------------------------------------------------------------- UI
    def _build_ui(self):
        header = ttk.Frame(self.root, padding=(16, 12, 16, 4))
        header.pack(fill="x")
        titles = ttk.Frame(header)
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="Scene Segment Splitter", style="Title.TLabel").pack(anchor="w")
        ttk.Label(titles, text="Split multi-episode video files into complete, correctly named episodes",
                  style="Sub.TLabel").pack(anchor="w")
        if self._sv_ttk:
            self.theme_btn = ttk.Button(header, text=self._theme_label(), command=self.toggle_theme)
            self.theme_btn.pack(side=tk.RIGHT, anchor="n")

        # Shown only when an update is available.
        self.update_bar = ttk.Frame(self.root, padding=(16, 4))
        self.update_label = ttk.Label(self.update_bar, font=("Segoe UI", 10, "bold"))
        self.update_label.pack(side=tk.LEFT)
        self.update_button = ttk.Button(self.update_bar, text="Update now",
                                        style="Accent.TButton", command=self.start_update)
        self.update_button.pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(self.update_bar, text="What's new",
                   command=self.open_release_page).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(self.update_bar, text="Later",
                   command=self.update_bar.pack_forget).pack(side=tk.LEFT, padx=(8, 0))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=16, pady=(8, 8))
        self.main_tab = ttk.Frame(self.notebook)
        self.config_tab = ttk.Frame(self.notebook)
        self.advanced_tab = ttk.Frame(self.notebook)
        self.episode_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.main_tab, text="  Process  ")
        self.notebook.add(self.config_tab, text="  Settings  ")
        self.notebook.add(self.advanced_tab, text="  Advanced  ")
        self.notebook.add(self.episode_tab, text="  Episode Lists  ")
        self._build_main_tab()
        self._build_config_tab()
        self._build_advanced_tab()
        self._build_episode_tab()

        footer = ttk.Frame(self.root, padding=(16, 0, 16, 8))
        footer.pack(side=tk.BOTTOM, fill=tk.X, before=self.notebook)
        self.status_bar = ttk.Label(footer, text="Ready", anchor="w")
        self.status_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.check_button = ttk.Button(footer, text="Check for updates",
                                       command=lambda: self.check_for_updates(manual=True))
        self.check_button.pack(side=tk.RIGHT)
        ttk.Label(footer, text=f"v{__version__}", style="Sub.TLabel").pack(side=tk.RIGHT, padx=(0, 10))

    def _build_main_tab(self):
        folders = ttk.LabelFrame(self.main_tab, text="Folders & Episode List",
                                 style="Section.TLabelframe", padding=12)
        folders.pack(fill="x", padx=12, pady=(12, 6))
        folders.columnconfigure(1, weight=1)
        self._path_row(folders, 0, "Input folder", self.input_folder,
                       lambda: self._browse_folder(self.input_folder))
        self._path_row(folders, 1, "Output folder", self.output_folder,
                       lambda: self._browse_folder(self.output_folder))
        ttk.Label(folders, text="Episode list:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        self.list_combo = ttk.Combobox(folders, textvariable=self.episode_csv,
                                       postcommand=self._refresh_lists)
        self.list_combo.grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Button(folders, text="Browse…", command=self._browse_csv, width=10).grid(
            row=2, column=2, padx=(8, 0), pady=4)
        ttk.Label(folders, style="Sub.TLabel",
                  text="Name files like:  Show Name - S01E01-02 - Title A + Title B.mkv").grid(
            row=3, column=1, columnspan=2, sticky="w", pady=(2, 0))

        controls = ttk.Frame(self.main_tab, padding=(12, 6))
        controls.pack(fill="x")
        self.process_button = ttk.Button(controls, text="▶  Start Processing",
                                         command=self.start_processing, style="Accent.TButton")
        self.process_button.pack(side=tk.LEFT)
        self.preview_button = ttk.Button(controls, text="Preview (writes nothing)",
                                         command=lambda: self.start_processing(preview=True))
        self.preview_button.pack(side=tk.LEFT, padx=(8, 0))
        self.stop_button = ttk.Button(controls, text="■  Stop", command=self.stop_processing,
                                      state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(controls, text="Clear log", command=self.clear_log).pack(side=tk.RIGHT)
        ttk.Button(controls, text="Open output folder",
                   command=self.open_output_folder).pack(side=tk.RIGHT, padx=(0, 8))

        prog = ttk.Frame(self.main_tab, padding=(12, 0))
        prog.pack(fill="x")
        self.progress = ttk.Progressbar(prog, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill="x", expand=True)
        self.progress_label = ttk.Label(prog, text="0%", width=6, anchor="e")
        self.progress_label.pack(side=tk.LEFT, padx=(8, 0))

        logf = ttk.LabelFrame(self.main_tab, text="Processing Log",
                              style="Section.TLabelframe", padding=8)
        logf.pack(fill="both", expand=True, padx=12, pady=(6, 12))
        frame, self.log_text = self._text_box(logf, height=12, wrap=tk.WORD)
        frame.pack(fill="both", expand=True)

    def _path_row(self, parent, row, label, var, command):
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", pady=4)
        ttk.Button(parent, text="Browse…", command=command, width=10).grid(
            row=row, column=2, padx=(8, 0), pady=4)

    def _build_config_tab(self):
        outer = ttk.Frame(self.config_tab, padding=12)
        outer.pack(fill="both", expand=True)

        extras = ttk.LabelFrame(outer, text="Make every episode complete",
                                style="Section.TLabelframe", padding=12)
        extras.pack(fill="x", pady=(0, 8))
        self._mode_row(extras, 0, "Intro", self.intro_mode_var, self.intro_duration,
                       "Added to the start of every episode after the first.")
        self._mode_row(extras, 1, "End credits", self.credits_mode_var, self.credits_duration,
                       "Added to the end of every episode before the last.")
        ttk.Label(extras, style="Sub.TLabel", justify="left", text=(
            "With Auto-detect, the length is optional: it is used when nothing can be detected.\n"
            "Leave it at 0 if you do not know it.")).grid(
            row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

        split = ttk.LabelFrame(outer, text="Splitting", style="Section.TLabelframe", padding=12)
        split.pack(fill="x", pady=(0, 8))
        self._combo_row(split, 0, "Cutting", self.cut_mode_var, CUT_MODES,
                        "Lossless can be off by a few seconds. Exact is slow, no subtitles.")
        self._combo_row(split, 1, "If no boundary is found", self.failure_mode_var,
                        list(FAILURE_MODES), "What to do with files that cannot be split reliably.")
        self._combo_row(split, 2, "If a file already exists", self.exists_mode_var,
                        list(EXISTS_MODES), "Skip lets you continue an interrupted batch.")

        btns = ttk.Frame(outer)
        btns.pack(fill="x", pady=(0, 8))
        ttk.Button(btns, text="Save profile…", command=self.save_config).pack(side=tk.LEFT)
        ttk.Button(btns, text="Load profile…", command=self.load_config).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btns, text="Reset to defaults", command=self.reset_config).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Checkbutton(btns, text="Check for updates at startup",
                        variable=self.check_updates_var).pack(side=tk.RIGHT)

    def _build_advanced_tab(self):
        adv = ttk.LabelFrame(self.advanced_tab, text="Finding the boundary between episodes",
                             style="Section.TLabelframe", padding=12)
        adv.pack(fill="x", padx=12, pady=12)
        ttk.Checkbutton(adv, text="Estimate the boundary from the runtime (recommended)",
                        variable=self.auto_target, command=self._sync_states).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 2))
        self.target_spin = self._spin_row(adv, 1, "Boundary time (s)", self.target_time, 0, 7200,
                                          "Where two-episode files are split, roughly.")
        self._spin_row(adv, 2, "Search margin (±s)", self.time_margin, 0, 900,
                       "How far from the expected boundary to look for a fade.")
        self._combo_row(adv, 3, "Detection method", self.detection_method_var, DETECTION_METHODS,
                        "Comprehensive falls back when one finds nothing.")
        self._combo_row(adv, 4, "Transition logic", self.transition_selection_var, TRANSITION_MODES,
                        "Smart favors the long fade nearest the boundary.")
        self._combo_row(adv, 5, "Split point", self.split_point_var, SPLIT_POINTS,
                        "Whether the next episode starts with the fade.")
        self._spin_row(adv, 6, "Black duration (s)", self.black_duration, 0.05, 10,
                       "Shortest fade to consider.", 0.05)
        self._spin_row(adv, 7, "Pixel threshold", self.pixel_threshold, 0, 1,
                       "How dark a pixel counts as black (0 to 1).", 0.05)
        self._spin_row(adv, 8, "Picture threshold", self.picture_threshold, 0, 1,
                       "How much of the frame must be black (0 to 1).", 0.05)

    def _mode_row(self, parent, row, label, mode_var, length_var, hint):
        parent.columnconfigure(4, weight=1)
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        combo = ttk.Combobox(parent, textvariable=mode_var, values=list(EXTRA_MODES),
                             state="readonly", width=14)
        combo.grid(row=row, column=1, sticky="w", pady=4)
        ttk.Label(parent, text="Length (s):").grid(row=row, column=2, padx=(12, 6))
        spin = ttk.Spinbox(parent, from_=0, to=600, textvariable=length_var, width=7)
        spin.grid(row=row, column=3, sticky="w", pady=4)
        mode_var.trace_add("write", lambda *_: spin.config(
            state=tk.DISABLED if mode_var.get() == "Off" else tk.NORMAL))
        ttk.Label(parent, text=hint, style="Sub.TLabel").grid(row=row, column=4, sticky="w", padx=(12, 0))

    def _spin_row(self, parent, row, label, var, lo, hi, hint, step=1):
        parent.columnconfigure(2, weight=1)
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        sp = ttk.Spinbox(parent, from_=lo, to=hi, increment=step, textvariable=var, width=10)
        sp.grid(row=row, column=1, sticky="w", pady=4)
        ttk.Label(parent, text=hint, style="Sub.TLabel").grid(row=row, column=2, sticky="w", padx=(12, 0))
        return sp

    def _combo_row(self, parent, row, label, var, values, hint):
        parent.columnconfigure(2, weight=1)
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Combobox(parent, textvariable=var, values=values, state="readonly", width=28).grid(
            row=row, column=1, sticky="w", pady=4)
        ttk.Label(parent, text=hint, style="Sub.TLabel").grid(row=row, column=2, sticky="w", padx=(12, 0))

    def _sync_states(self):
        """The manual boundary time only matters without the estimate."""
        self.target_spin.config(state=tk.DISABLED if self.auto_target.get() else tk.NORMAL)

    def _text_box(self, parent, **options):
        """A text widget with a themed scrollbar; returns (frame, text)."""
        frame = ttk.Frame(parent)
        text = tk.Text(frame, font=self.font_mono, relief="flat", borderwidth=0,
                       padx=8, pady=6, **options)
        bar = ttk.Scrollbar(frame, command=text.yview)
        text.config(yscrollcommand=bar.set)
        bar.pack(side=tk.RIGHT, fill="y")
        text.pack(side=tk.LEFT, fill="both", expand=True)
        return frame, text

    def _build_episode_tab(self):
        outer = ttk.Frame(self.episode_tab, padding=12)
        outer.pack(fill="both", expand=True)
        instr = ttk.LabelFrame(outer, text="Build an episode list from pasted text",
                               style="Section.TLabelframe", padding=12)
        instr.pack(fill="x")
        ttk.Label(instr, justify="left", style="Sub.TLabel", text=(
            "Paste an episode list in any common format and click Convert:\n"
            "  •  S01E01 - Title   /   1x01 - Title\n"
            "  •  Season 1, Episode 1: Title\n"
            "  •  1. Title   (set a default season)\n"
            "  •  Wikipedia / IMDb / TheTVDB rows")).pack(anchor="w")

        meta = ttk.Frame(outer, padding=(0, 8))
        meta.pack(fill="x")
        ttk.Label(meta, text="Show name (for Auto matching):").pack(side=tk.LEFT)
        self.show_name_var = tk.StringVar()
        ttk.Entry(meta, textvariable=self.show_name_var, width=28).pack(side=tk.LEFT, padx=(6, 20))
        ttk.Label(meta, text="Default season:").pack(side=tk.LEFT)
        self.default_season_var = tk.IntVar(value=1)
        ttk.Spinbox(meta, from_=1, to=100, textvariable=self.default_season_var, width=5).pack(side=tk.LEFT, padx=6)

        panes = ttk.Frame(outer)
        panes.pack(fill="both", expand=True)
        panes.columnconfigure(0, weight=1)
        panes.columnconfigure(1, weight=1)
        panes.rowconfigure(1, weight=1)

        ttk.Label(panes, text="Paste episode list").grid(row=0, column=0, sticky="w")
        ttk.Label(panes, text="CSV preview").grid(row=0, column=1, sticky="w", padx=(8, 0))
        frame, self.episode_input_text = self._text_box(panes, width=30, height=10, wrap=tk.WORD)
        frame.grid(row=1, column=0, sticky="nsew", pady=(2, 0))
        frame, self.csv_preview_text = self._text_box(panes, width=30, height=10, wrap=tk.NONE)
        frame.grid(row=1, column=1, sticky="nsew", padx=(8, 0), pady=(2, 0))

        actions = ttk.Frame(outer, padding=(0, 10, 0, 0))
        actions.pack(fill="x")
        ttk.Button(actions, text="Convert to CSV ▶", command=self.convert_episodes,
                   style="Accent.TButton").pack(side=tk.LEFT)
        ttk.Button(actions, text="Load Sample", command=self.load_sample_episodes).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(actions, text="Clear",
                   command=lambda: self.episode_input_text.delete(1.0, tk.END)).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Separator(actions, orient="vertical").pack(side=tk.LEFT, fill="y", padx=12)
        ttk.Button(actions, text="Import CSV…", command=self.import_episode_csv).pack(side=tk.LEFT)
        ttk.Button(actions, text="Export CSV…", command=self.export_episode_csv).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(actions, text="Use in Process tab ▶", command=self.load_csv_to_main).pack(side=tk.RIGHT)

    # -------------------------------------------------------------- helpers
    def _browse_folder(self, var):
        folder = filedialog.askdirectory(initialdir=var.get() or ".")
        if folder:
            var.set(folder)

    def _browse_csv(self):
        start = os.path.dirname(self.episode_csv.get()) or "."
        file = filedialog.askopenfilename(initialdir=start, filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if file:
            self.episode_csv.set(file)

    def _refresh_lists(self):
        try:
            names = sorted(n for n in os.listdir(LISTS_DIR) if n.lower().endswith(".csv"))
        except OSError:
            names = []
        self.list_combo["values"] = [AUTO_LIST_LABEL] + [f"episode_lists/{n}" for n in names]

    def open_output_folder(self):
        folder = os.path.abspath(self.output_folder.get() or ".")
        if not os.path.isdir(folder):
            messagebox.showinfo("Output folder", "The output folder does not exist yet.")
        elif sys.platform == "win32":
            os.startfile(folder)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])

    def clear_log(self):
        self.log_text.delete(1.0, tk.END)

    def update_status(self, message):
        self.status_bar.config(text=message)

    # --------------------------------------------------------- thread-safe UI
    def on_progress(self, message, percentage=None):
        """Called from the worker thread (and log handler). Just enqueue."""
        self.ui_queue.put(("log", message, percentage))

    def check_ui_queue(self):
        try:
            while True:
                kind, payload, extra = self.ui_queue.get_nowait()
                if kind == "log":
                    if payload:
                        self.log_text.insert(tk.END, payload + "\n")
                        self.log_text.see(tk.END)
                    if extra is not None:
                        pct = max(0, min(100, int(extra)))
                        self.progress["value"] = pct
                        self.progress_label.config(text=f"{pct}%")
                elif kind == "done":
                    self.on_processing_finished()
                elif kind == "update":
                    self._on_update_checked(payload, manual=extra)
                elif kind == "update_progress":
                    self.update_status(payload if extra is None else f"{payload} {extra}%")
                elif kind == "update_done":
                    self._on_update_installed(payload, extra)
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self.check_ui_queue)

    def _get_int(self, var, default):
        try:
            return int(float(str(var.get()).replace(",", ".")))
        except (tk.TclError, ValueError):
            return default

    def _get_seconds(self, var):
        try:
            value = max(0.0, float(var.get().replace(",", ".")))
            return int(value) if value == int(value) else value
        except (ValueError, OverflowError):
            return 0

    def get_current_config(self):
        episode_csv = self.episode_csv.get().strip()
        return {
            "input_folder": self.input_folder.get().strip(),
            "output_folder": self.output_folder.get().strip(),
            "episode_csv": AUTO_LIST if episode_csv in ("", AUTO_LIST_LABEL) else episode_csv,
            "intro_mode": EXTRA_MODES[self.intro_mode_var.get()],
            "intro_duration": self._get_seconds(self.intro_duration),
            "credits_mode": EXTRA_MODES[self.credits_mode_var.get()],
            "credits_duration": self._get_seconds(self.credits_duration),
            "auto_target": bool(self.auto_target.get()),
            "target_time": self._get_int(self.target_time, 710),
            "time_margin": self._get_int(self.time_margin, 120),
            "black_duration": self.black_duration.get() or "0.2",
            "pixel_threshold": self.pixel_threshold.get() or "0.15",
            "picture_threshold": self.picture_threshold.get() or "0.95",
            "transition_selection": self.transition_selection_var.get(),
            "split_point": self.split_point_var.get(),
            "detection_method": self.detection_method_var.get(),
            "cut_mode": self.cut_mode_var.get(),
            "on_detection_failure": FAILURE_MODES[self.failure_mode_var.get()],
            "if_exists": EXISTS_MODES[self.exists_mode_var.get()],
        }

    def _apply_config(self, cfg):
        """Show a complete config (see DEFAULTS) in the widgets."""
        def choice(key, allowed):
            return cfg[key] if cfg[key] in allowed else allowed[0]
        self.input_folder.set(cfg["input_folder"])
        self.output_folder.set(cfg["output_folder"])
        listed = str(cfg["episode_csv"] or AUTO_LIST)
        self.episode_csv.set(AUTO_LIST_LABEL if listed.lower() == AUTO_LIST.lower() else listed)
        self.intro_mode_var.set(_label_for(EXTRA_MODES, cfg["intro_mode"]))
        self.intro_duration.set(cfg["intro_duration"])
        self.credits_mode_var.set(_label_for(EXTRA_MODES, cfg["credits_mode"]))
        self.credits_duration.set(cfg["credits_duration"])
        self.auto_target.set(bool(cfg["auto_target"]))
        self.target_time.set(cfg["target_time"])
        self.time_margin.set(cfg["time_margin"])
        self.black_duration.set(cfg["black_duration"])
        self.pixel_threshold.set(cfg["pixel_threshold"])
        self.picture_threshold.set(cfg["picture_threshold"])
        self.detection_method_var.set(choice("detection_method", DETECTION_METHODS))
        self.transition_selection_var.set(choice("transition_selection", TRANSITION_MODES))
        self.split_point_var.set(choice("split_point", SPLIT_POINTS))
        self.cut_mode_var.set(choice("cut_mode", CUT_MODES))
        self.failure_mode_var.set(_label_for(FAILURE_MODES, cfg["on_detection_failure"]))
        self.exists_mode_var.set(_label_for(EXISTS_MODES, cfg["if_exists"]))
        self._sync_states()

    # --------------------------------------------------------- processing
    def start_processing(self, preview=False):
        if self.processing or self.updating:
            return
        config = self.get_current_config()
        config["dry_run"] = preview
        if not os.path.isdir(config["input_folder"]):
            messagebox.showerror("Error", "The input folder does not exist.")
            return
        if not config["output_folder"]:
            messagebox.showerror("Error", "Please choose an output folder.")
            return
        csv_path = config["episode_csv"]
        if csv_path != AUTO_LIST and not any(
                os.path.isfile(p) for p in (csv_path, os.path.join(APP_DIR, csv_path))):
            messagebox.showerror("Error", f"The episode list was not found:\n{csv_path}\n\n"
                                          f"Choose \"{AUTO_LIST_LABEL}\" to pick one automatically.")
            return
        self._save_settings()

        # Install the log handler BEFORE constructing the processor so setup
        # diagnostics ("Loaded N episodes", CSV-not-found) reach the log.
        self._install_log_handler()

        # Build config + processor on the MAIN thread (no Tk access in worker).
        try:
            self.processor_instance = VideoProcessorGUI(
                config["input_folder"], config["output_folder"], config=config)
        except FileNotFoundError as e:
            # Distinguish a missing binary from a bad output path.
            msg = str(e)
            if "not found" in msg and ("ffmpeg" in msg or "ffprobe" in msg or "mkvmerge" in msg):
                messagebox.showerror("Missing dependency", msg)
            else:
                messagebox.showerror("Error", f"Could not start: {msg}")
            return
        except Exception as e:
            messagebox.showerror("Error", f"Could not start: {e}")
            return
        self.processor_instance.set_progress_callback(self.on_progress)

        self.processing = True
        self.process_button.config(state=tk.DISABLED)
        self.preview_button.config(state=tk.DISABLED)
        self.update_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.NORMAL)
        self.progress["value"] = 0
        self.progress_label.config(text="0%")
        self.update_status("Previewing…" if preview else "Processing…")

        self.processor_thread = threading.Thread(target=self.run_processor, daemon=True)
        self.processor_thread.start()

    def _install_log_handler(self):
        import logging
        gui = self

        class GUILogHandler(logging.Handler):
            def emit(self, record):
                gui.ui_queue.put(("log", self.format(record), None))

        handler = GUILogHandler()
        setup_logging(extra_handler=handler)  # also writes a file in logs/

    def run_processor(self):
        try:
            self.processor_instance.process_videos()
        except Exception as e:
            self.ui_queue.put(("log", f"CRITICAL ERROR: {e}\n{traceback.format_exc()}", None))
        finally:
            self.ui_queue.put(("done", None, None))

    def stop_processing(self):
        if self.processing and self.processor_instance:
            self.update_status("Stopping…")
            self.processor_instance.cancel_processing()

    def on_processing_finished(self):
        self.processing = False
        self.process_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)
        self.preview_button.config(state=tk.NORMAL)
        self.update_button.config(state=tk.NORMAL)
        proc = self.processor_instance
        if proc.cancel_requested:
            self.update_status("Stopped.")
            return
        self.progress["value"] = 100
        self.progress_label.config(text="100%")
        done = "Preview" if proc.dry_run else "Finished"
        counts = [f"{len(proc.results['written'])} episode(s) "
                  + ("planned" if proc.dry_run else "written")]
        for key, text in (("existing", "already there"), ("unsplit", "copied unsplit"),
                          ("skipped", "skipped"), ("failed", "failed"),
                          ("no_intro", "without an intro"), ("no_credits", "without credits"),
                          ("check_names", "name(s) to check")):
            if proc.results[key]:
                counts.append(f"{len(proc.results[key])} {text}")
        self.update_status(f"{done}: {', '.join(counts)}. See the log for details.")

    def on_close(self):
        if self.processing:
            if not messagebox.askyesno("Quit", "Processing is running. Stop and quit?"):
                return
            if self.processor_instance:
                self.processor_instance.cancel_processing()
            if self.processor_thread:
                self.processor_thread.join(timeout=5)  # let it remove temp files
        if self.updating:
            messagebox.showinfo("Update", "An update is being installed. Please wait a moment.")
            return
        self._save_settings()
        self.root.destroy()

    # -------------------------------------------------------------- updates
    def check_for_updates(self, manual):
        """Look for a newer release in the background. Automatic checks are
        silent unless there is one."""
        self.check_button.config(state=tk.DISABLED)
        if manual:
            self.update_status("Checking for updates…")

        def work():
            try:
                result = updater.check_for_update()
            except Exception as e:
                result = e
            self.ui_queue.put(("update", result, manual))
        threading.Thread(target=work, daemon=True).start()

    def _on_update_checked(self, result, manual):
        self.check_button.config(state=tk.NORMAL)
        if isinstance(result, Exception):
            if manual:
                self.update_status("Could not check for updates.")
                messagebox.showwarning("Updates", f"{result}\n\nPlease try again later.")
        elif result is None:
            if manual:
                self.update_status(f"You have the latest version (v{__version__}).")
        else:
            self.release = result
            self.update_label.config(text=f"Version {result.version} is available")
            self.update_bar.pack(fill="x", before=self.notebook)
            if manual:
                self.update_status(f"Version {result.version} is available.")

    def open_release_page(self):
        page = self.release.page if self.release else updater.RELEASES_PAGE
        if page.startswith("https://"):
            webbrowser.open(page)

    def start_update(self):
        if self.processing or self.updating or not self.release:
            return
        if updater.is_git_checkout():
            messagebox.showinfo("Update", "This copy is a git checkout. Update it with 'git pull'.")
            return
        if not messagebox.askyesno(
                "Update", f"Install version {self.release.version} and restart now?\n\n"
                          "Your videos, settings and edited episode lists are kept."):
            return
        self._save_settings()
        self.updating = True
        for button in (self.update_button, self.process_button, self.preview_button):
            button.config(state=tk.DISABLED)

        def work():
            try:
                result, error = updater.install_update(
                    self.release, lambda msg, pct=None: self.ui_queue.put(
                        ("update_progress", msg, pct))), None
            except Exception as e:
                result, error = None, e
            self.ui_queue.put(("update_done", result, error))
        threading.Thread(target=work, daemon=True).start()

    def _on_update_installed(self, result, error):
        self.updating = False
        for button in (self.update_button, self.process_button, self.preview_button):
            button.config(state=tk.NORMAL)
        if error:
            self.update_status("The update was not installed.")
            if messagebox.askyesno("Update failed", f"{error}\n\nOpen the download page instead?"):
                self.open_release_page()
            return
        if result["kept"]:
            messagebox.showinfo("Update installed", "These files were edited by you and were kept "
                                "as they are:\n\n" + "\n".join(result["kept"][:15]))
        self.exit_code = updater.restart_app()
        self.root.destroy()

    # ----------------------------------------------------------- config I/O
    def save_config(self):
        configs_dir = os.path.join(APP_DIR, "configs")
        os.makedirs(configs_dir, exist_ok=True)
        file = filedialog.asksaveasfilename(initialdir=configs_dir, defaultextension=".json",
                                            filetypes=[("JSON files", "*.json")])
        if not file:
            return
        try:
            with open(file, "w", encoding="utf-8") as f:
                json.dump(self.get_current_config(), f, indent=4)
            self.update_status(f"Profile saved to {os.path.basename(file)}")
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save configuration: {e}")

    def load_config(self):
        configs_dir = os.path.join(APP_DIR, "configs")
        os.makedirs(configs_dir, exist_ok=True)
        file = filedialog.askopenfilename(initialdir=configs_dir, filetypes=[("JSON files", "*.json")])
        if not file:
            return
        try:
            with open(file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to load configuration: {e}")
            return
        if not isinstance(cfg, dict):
            messagebox.showerror("Error", "That file is not a settings profile.")
            return
        # Older profiles have no modes: an intro length alone meant "fixed".
        if "intro_mode" not in cfg and "intro_duration" in cfg:
            cfg["intro_mode"] = "fixed"
        if "auto_target" not in cfg and "target_time" in cfg:
            cfg["auto_target"] = False
        # Profiles describe a show; keep the folders unless they name real ones.
        for key in ("input_folder", "output_folder"):
            if not os.path.isabs(str(cfg.get(key) or "")):
                cfg[key] = self.get_current_config()[key]
        self._apply_config({**DEFAULTS, **cfg})
        self.update_status(f"Profile loaded from {os.path.basename(file)}")

    def reset_config(self):
        current = self.get_current_config()
        self._apply_config({**DEFAULTS, "input_folder": current["input_folder"],
                            "output_folder": current["output_folder"]})
        self.update_status("Settings reset to defaults.")

    # ------------------------------------------------------- episode manager
    def convert_episodes(self):
        text = self.episode_input_text.get(1.0, tk.END).strip()
        if not text:
            messagebox.showwarning("Nothing to convert", "Paste an episode list first!")
            return
        try:
            formatter = EpisodeFormatter()
            episodes = formatter.parse_episode_list(text, default_season=self._get_int(self.default_season_var, 1))
            csv_text = formatter.generate_csv(episodes)
        except Exception as e:
            messagebox.showerror("Error", f"Could not parse episode list: {e}")
            return
        if not episodes:
            messagebox.showwarning("Nothing recognized", "No episodes were recognized. Use one "
                                   "episode per line, for example: S01E01 - Title")
            return
        self.csv_preview_text.delete(1.0, tk.END)
        self.csv_preview_text.insert(1.0, csv_text)
        self.update_status(f"Converted {len(episodes)} episode(s).")

    def load_sample_episodes(self):
        self.episode_input_text.delete(1.0, tk.END)
        self.episode_input_text.insert(1.0,
            "S01E01 - Downtown as Fruits\n"
            "S01E02 - Eugene's Bike\n"
            "Season 2\n"
            "1. Save the Tree\n2. New Teacher")

    def import_episode_csv(self):
        file = filedialog.askopenfilename(title="Import Episode CSV", filetypes=[("CSV files", "*.csv")])
        if not file:
            return
        content = None
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                with open(file, "r", encoding=enc) as f:
                    content = f.read()
                break
            except (UnicodeDecodeError, OSError):
                continue
        if content is None:
            messagebox.showerror("Error", "Could not read that CSV file.")
            return
        self.csv_preview_text.delete(1.0, tk.END)
        self.csv_preview_text.insert(1.0, content)
        self.update_status(f"Imported {os.path.basename(file)}")

    def export_episode_csv(self):
        content = self.csv_preview_text.get(1.0, tk.END).strip()
        if not content:
            messagebox.showwarning("Nothing to export", "No CSV content to export!")
            return
        lists_dir = os.path.join(APP_DIR, "episode_lists")
        os.makedirs(lists_dir, exist_ok=True)
        show = self.show_name_var.get().strip().lower().replace(" ", "_")
        default_name = f"{show}_episodes.csv" if show else "episode_list.csv"
        file = filedialog.asksaveasfilename(title="Export Episode CSV", initialdir=lists_dir,
                                            defaultextension=".csv", initialfile=default_name,
                                            filetypes=[("CSV files", "*.csv")])
        if not file:
            return
        try:
            with open(file, "w", encoding="utf-8", newline="") as f:
                f.write(content + "\n")
            self.update_status(f"Exported to {os.path.basename(file)}")
        except Exception as e:
            messagebox.showerror("Error", f"Failed to export: {e}")

    def load_csv_to_main(self):
        content = self.csv_preview_text.get(1.0, tk.END).strip()
        if not content:
            messagebox.showwarning("Nothing to load", "No CSV content to load!")
            return
        lists_dir = os.path.join(APP_DIR, "episode_lists")
        os.makedirs(lists_dir, exist_ok=True)
        show = self.show_name_var.get().strip().lower().replace(" ", "_")
        name = f"{show}_episodes.csv" if show else \
            f"pasted_episodes_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path = os.path.join(lists_dir, name)
        if os.path.exists(path) and not messagebox.askyesno(
                "Replace list", f"{name} already exists. Replace it?"):
            return
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content + "\n")
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save CSV: {e}")
            return
        self.episode_csv.set(path)
        self.notebook.select(0)
        self.update_status(f"Loaded {os.path.basename(path)} into the Process tab.")


def main():
    root = tk.Tk()
    app = VideoSplitterGUI(root)
    root.mainloop()
    return app.exit_code


if __name__ == "__main__":
    sys.exit(main())
