#!/usr/bin/env python3
"""
scene_splitter.py - Scene Segment Splitter launcher

GUI mode (default):
    python scene_splitter.py

CLI mode:
    python scene_splitter.py --cli [options]

CLI options:
    --cli                 Run headless (no GUI)
    --config FILE         Load a JSON config profile (configs/*.json)
    --input PATH          Input folder (default: input_videos)
    --output PATH         Output folder (default: output_videos)
    --csv FILE            Episode list CSV (default: chosen from the show name)
    --preview             Show where files would be cut, write nothing
    --intro-duration N    Fixed intro length in seconds (0 = no intro; default: detect)
    --credits-duration N  Fixed credits length in seconds (0 = none; default: detect)
    --exact               Frame-accurate cuts (re-encodes; default: lossless)
    --if-exists MODE      keep-both | skip | overwrite  (default: keep-both)
    --target-time N       Manual boundary time (implies --no-auto-target)
    --time-margin N       Search margin around the boundary (seconds)
    --no-auto-target      Disable runtime-derived boundary (use --target-time)
    --detection-method M  Detection method (see README)
    --on-failure MODE     copy | midpoint | skip  (default: copy)
    --check-update        Report whether a newer release exists
    --update              Install the latest release
    --version             Print the version

Examples:
    python scene_splitter.py
    python scene_splitter.py --cli --config configs/hey_arnold_config.json
    python scene_splitter.py --cli --input D:/in --output D:/out --csv show.csv
"""

import os
import sys
import json
import argparse

from version import __version__


def _load_config_file(path):
    if not path:
        return {}
    if not os.path.exists(path):
        print(f"ERROR: config file not found: {path}")
        sys.exit(2)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except ValueError as e:
        print(f"ERROR: {path} is not valid JSON: {e}")
        sys.exit(2)


def _ensure_binaries_cli():
    """Download any missing helper binaries, printing progress to the console."""
    try:
        from bootstrap import ensure_binaries, missing_binaries
    except Exception:
        return
    if missing_binaries():
        ensure_binaries(progress=print)


def _ensure_binaries_gui():
    """Download missing binaries behind a small progress window before the main
    GUI opens. Returns True if all tools are present afterward."""
    try:
        from bootstrap import ensure_binaries, missing_binaries
    except Exception:
        return True
    if not missing_binaries():
        return True

    import queue
    import threading
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Scene Segment Splitter - First-time setup")
    root.geometry("560x200")
    try:
        import sv_ttk
        sv_ttk.set_theme("dark")
    except Exception:
        pass
    try:
        root.attributes("-topmost", True)  # keep the setup dialog visible
        root.lift()
    except tk.TclError:
        pass
    ttk.Label(root, text="Downloading required tools (one-time setup)",
              font=("Segoe UI", 12, "bold")).pack(padx=18, pady=(18, 6), anchor="w")
    status = tk.StringVar(value="Starting...")
    ttk.Label(root, textvariable=status, wraplength=520).pack(padx=18, anchor="w")
    bar = ttk.Progressbar(root, mode="indeterminate")
    bar.pack(fill="x", padx=18, pady=16)
    bar.start(12)

    q: "queue.Queue" = queue.Queue()
    result = {"ok": None}

    def work():
        try:
            result["ok"] = ensure_binaries(progress=q.put)
        except Exception as e:
            q.put(f"Setup error: {e}")
            result["ok"] = False
        q.put(None)

    def pump():
        try:
            while True:
                msg = q.get_nowait()
                if msg is None:
                    bar.stop()
                    root.after(500, root.destroy)
                    return
                status.set(str(msg).strip()[:120])
        except queue.Empty:
            pass
        root.after(100, pump)

    threading.Thread(target=work, daemon=True).start()
    root.after(100, pump)
    root.mainloop()
    return result["ok"]


def run_cli(args):
    from datetime import datetime
    from process_videos import CUT_EXACT, VideoProcessor, setup_logging

    if not args.no_download:
        _ensure_binaries_cli()

    config = _load_config_file(args.config)

    # Command-line flags override the config file.
    if args.input is not None:
        config["input_folder"] = args.input
    if args.output is not None:
        config["output_folder"] = args.output
    if args.csv is not None:
        if not os.path.exists(args.csv):
            print(f"ERROR: episode CSV not found: {args.csv}")
            sys.exit(2)
        config["episode_csv"] = args.csv
    if args.intro_duration is not None:
        config["intro_duration"] = args.intro_duration
        config["intro_mode"] = "fixed" if args.intro_duration > 0 else "off"
    if args.credits_duration is not None:
        config["credits_duration"] = args.credits_duration
        config["credits_mode"] = "fixed" if args.credits_duration > 0 else "off"
    if args.exact:
        config["cut_mode"] = CUT_EXACT
    if args.if_exists is not None:
        config["if_exists"] = args.if_exists.replace("-", " ")
    if args.preview:
        config["dry_run"] = True
    if args.target_time is not None:
        config["target_time"] = args.target_time
        config["auto_target"] = False
    if args.time_margin is not None:
        config["time_margin"] = args.time_margin
    if args.no_auto_target:
        config["auto_target"] = False
    if args.detection_method is not None:
        config["detection_method"] = args.detection_method
    if args.on_failure is not None:
        config["on_detection_failure"] = args.on_failure

    input_folder = config.get("input_folder", "input_videos")
    output_folder = config.get("output_folder", "output_videos")

    log_file = setup_logging()
    print(f"Scene Segment Splitter (CLI) - starting {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"Log file: {log_file}")
    try:
        processor = VideoProcessor(input_folder, output_folder, config=config)
    except FileNotFoundError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    processor.process_videos()
    print(f"Done - {datetime.now():%Y-%m-%d %H:%M:%S}")
    if processor.results["failed"]:
        sys.exit(1)


def run_update(install):
    import updater
    try:
        release = updater.check_for_update()
        if not release:
            print(f"You have the latest version (v{updater.__version__}).")
            return
        print(f"Version {release.version} is available (you have {updater.__version__}).")
        if not install:
            print("Install it with: python scene_splitter.py --update")
            return
        result = updater.install_update(release)
        print(f"Updated {len(result['updated'])} file(s).")
        for name in result["kept"]:
            print(f"  Kept your edited version of {name}")
    except updater.UpdateError as e:
        print(f"ERROR: {e}")
        sys.exit(1)


def run_gui(no_download=False):
    try:
        import tkinter  # noqa: F401
        from gui import main as gui_main
    except ImportError as e:
        print(f"Could not start the GUI ({e}).")
        print("tkinter may be missing. On Ubuntu/Debian: sudo apt-get install python3-tk")
        print("You can still run headless: python scene_splitter.py --cli")
        sys.exit(1)
    if not no_download:
        _ensure_binaries_gui()
    sys.exit(gui_main())


def main():
    parser = argparse.ArgumentParser(
        description="Scene Segment Splitter - split multi-episode video files")
    parser.add_argument("--cli", action="store_true", help="Run headless (no GUI)")
    parser.add_argument("--config", type=str, help="JSON config profile to load")
    parser.add_argument("--input", type=str, help="Input folder path")
    parser.add_argument("--output", type=str, help="Output folder path")
    parser.add_argument("--csv", type=str, help="Episode list CSV file")
    parser.add_argument("--intro-duration", type=float, dest="intro_duration",
                        help="Fixed intro length (s), 0 for none; default: detect")
    parser.add_argument("--credits-duration", type=float, dest="credits_duration",
                        help="Fixed end credits length (s), 0 for none; default: detect")
    parser.add_argument("--exact", action="store_true",
                        help="Frame-accurate cuts (re-encodes, drops subtitles)")
    parser.add_argument("--preview", action="store_true",
                        help="Show where files would be cut without writing anything")
    parser.add_argument("--if-exists", dest="if_exists", choices=["keep-both", "skip", "overwrite"],
                        help="What to do when an output file already exists")
    parser.add_argument("--check-update", action="store_true", dest="check_update",
                        help="Report whether a newer release exists")
    parser.add_argument("--update", action="store_true", help="Install the latest release")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--target-time", type=int, dest="target_time", help="Manual boundary time (s)")
    parser.add_argument("--time-margin", type=int, dest="time_margin", help="Search margin (s)")
    parser.add_argument("--no-auto-target", action="store_true", dest="no_auto_target",
                        help="Disable runtime-derived boundary")
    parser.add_argument("--detection-method", type=str, dest="detection_method",
                        help="Detection method name")
    parser.add_argument("--on-failure", type=str, dest="on_failure",
                        choices=["copy", "midpoint", "skip"], help="Behavior when no boundary is found")
    parser.add_argument("--no-download", action="store_true", dest="no_download",
                        help="Do not auto-download missing ffmpeg/mkvmerge binaries")
    args = parser.parse_args()

    if args.check_update or args.update:
        run_update(install=args.update)
    elif args.cli:
        run_cli(args)
    else:
        run_gui(no_download=args.no_download)


if __name__ == "__main__":
    main()
