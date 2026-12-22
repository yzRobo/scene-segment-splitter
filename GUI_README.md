# Scene Segment Splitter - GUI Quick Start

## Launch

- **Windows:** double-click `run_gui.bat`
- **macOS/Linux:** `chmod +x run_gui.sh && ./run_gui.sh`

Both launchers use the project virtual environment (`.venv`) if present, create
the working folders, and install the optional theme. On first launch the app
downloads the required `ffmpeg`/`ffprobe`/`mkvmerge` binaries automatically
(Windows); on macOS/Linux install them via your package manager.

## Folders created on first run

```
scene-segment-splitter/
├── input_videos/ # put your double-episode files here
├── output_videos/ # split episodes are written here
├── configs/ # saved JSON configuration profiles
├── episode_lists/ # per-show episode CSVs
├── logs/ # timestamped processing logs
├── backups/ # files replaced by an update, in case you need them back
├── settings.json # your last used settings (delete it to start over)
└── bin/ # ffmpeg / ffprobe / mkvmerge (not committed)
```

## The four tabs

### Process
- **Input / Output folders**.
- **Episode list** - leave it on *Auto*: each file uses the list in
  `episode_lists/` that matches its show name, so a folder may mix shows.
- **Preview** - shows exactly what would be cut and how files would be named,
  without writing anything. Try it first on a new show.
- **Start Processing** / **Stop**, a live progress bar, and a scrolling log.

### Settings
- **Intro** - added to the start of every episode after the first.
- **End credits** - added to the end of every episode before the last.
  Both can be *Auto-detect*, a *Fixed length*, or *Off*. With Auto-detect, a
  length is optional: it tells the app what to expect and is used when no fade
  is found. Enter one if you want the credits added no matter what.
- **Cutting** - *Lossless* copies the video as is, but can only start a cut on a
  keyframe, so a cut may be off by a few seconds (the log tells you). *Exact*
  re-encodes to H.264: frame accurate, much slower, and without subtitles.
- **If no boundary is found** - copy the file unsplit, split at the estimate, or
  skip it.
- **If a file already exists** - keep both, skip (to continue an interrupted
  batch), or overwrite.
- **Save / Load profile** - per show. A profile saved as
  `configs/<show>_config.json` also supplies its intro and credits length
  automatically whenever that show is processed.

### Advanced
- How the boundary between episodes is found. The defaults suit most shows.
- **Estimate the boundary from the runtime** (recommended) - turn it off to enter
  a **Boundary time** yourself.
- **Search margin**, **Detection method**, **Transition logic**, **Split point**
  and the black-frame thresholds.

### Episode Lists
- Paste an episode list (Wikipedia / IMDb / TheTVDB / plain text) and
 **Convert to CSV**. Recognizes `S01E01 - Title`, `1x01 - Title`,
 `Season 1, Episode 1: Title`, `1. Title`, bare numbered rows, and more.
- **Import / Export** a CSV, or **Use in Process tab** to load it immediately.
- Commas in titles are quoted correctly.

## File naming

Name inputs `Show Name - SxxExx - Title A + Title B.ext`. `Show.Name.S01E01E02`
and `Show 1x01-02` work too, and titles are optional. Titles may also be joined
with `&`, `and`, or `_` when the episode list knows them. Titles must be in the
order the episodes play. The tool looks up each title in the episode
list and names the outputs from the **list** (correcting the source numbering).

## Updates

The app looks for a new release at startup and shows an **Update now** button when
there is one. It downloads the release, checks it, installs it and restarts. Your
videos, settings, and any episode lists or profiles you edited are kept. Turn the
startup check off in Settings, or use **Check for updates** at the bottom.

## Command line

```bash
python scene_splitter.py --cli --config configs/hey_arnold_config.json
python scene_splitter.py --cli --help
```

## Troubleshooting

- **`tkinter not found`** - Windows: reinstall Python with the "tcl/tk" option;
 Ubuntu/Debian: `sudo apt-get install python3-tk`.
- **Credits or intro missing** - enter the length in Settings.
- **Wrong split point** - raise the search margin, or switch transition logic
 (Advanced tab).
- **Episode not renamed** - the filename title must match a title in the CSV.
- See the newest file in `logs/` for a full trace.
