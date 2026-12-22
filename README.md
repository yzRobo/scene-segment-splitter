# Scene Segment Splitter

Split video files that contain **two (or more) episodes** into correctly named,
per-episode files - without re-encoding. The shared intro is added to the start of
every episode after the first, and the end credits to the end of every episode
before the last, so each file plays like a full episode.

Originally built for classic Nickelodeon / Cartoon Network cartoons (Hey Arnold!,
Ed Edd n Eddy, Rugrats, etc.) where a single "half-hour" file holds two ~11-minute
segments joined by a fade to black.

---

## Contents
- [How it works](#how-it-works)
- [What's new in this release](#whats-new-in-this-release)
- [Requirements](#requirements)
- [Setup](#setup)
- [FFmpeg / mkvmerge binaries](#ffmpeg--mkvmerge-binaries)
- [Usage (GUI)](#usage-gui)
- [Usage (CLI)](#usage-cli)
- [Updating](#updating)
- [Episode lists](#episode-lists)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [License](#license)

---

## How it works

1. **Parse the filename** - `Show Name - S01E15-16 - Title A + Title B` - to get the
 show, season, source episode number(s) and the per-segment titles.
2. **Detect the boundary** - scan the whole file for black frames and pick the
 long fade nearest the expected midpoint. Inter-episode boundaries are *long*
 fades (typically 3-6 s); short act-break fades are ignored. The expected
 boundary is derived from the runtime without intro and credits:
 `intro + j*(duration-intro-credits)/N` for N segments. The fade after the title
 sequence and the fade before the end credits are found in the same pass.
3. **Look up the real episode** by **title** in your episode-list CSV. Source
 files often carry the *wrong* episode number, so the title is authoritative - 
 the tool corrects the numbering and names each output from the list.
4. **Split losslessly** with `ffmpeg` and `mkvmerge`, and join intro, episode and
 credits into each output.

The result: `Show Name - S01E15 - Who, What, Where, Ed.mkv` and
`Show Name - S01E16 - Keeping Up with the Eds.mkv`.

## What's new in this release

- **End credits on every episode.** They used to exist only on the last episode of
 each file, because that is where the source has them. They are detected
 automatically, or you can set a length.
- **Works out the show by itself.** The episode list is chosen from the show name,
 and the intro length is detected. No more Hey Arnold! defaults, and a show
 without a list keeps the titles from its filenames.
- **Cleaner cuts.** Episodes no longer run a few seconds into the next title card.
 *Exact* mode gives frame-accurate cuts when lossless is not close enough.
- **Preview** shows the cuts and names before anything is written.
- **In-app updates** from the latest GitHub release.
- **More filenames and formats** - `Show.Name.S01E01E02`, `1x01-02`, `S01E01-03`,
 names without titles, and `.ts .m2ts .mpg .mpeg .webm .wmv` files.
- **Nothing gets lost** - all audio tracks are kept, subtitles too in lossless mode,
 Stop works immediately, settings are remembered, and every run ends with a
 summary and a log file.

## Requirements

- Python 3.10+
- `ffmpeg`, `ffprobe`, `mkvmerge` (see [below](#ffmpeg--mkvmerge-binaries))
- `tkinter` for the GUI (bundled with Python on Windows/macOS; on Linux install
 `python3-tk`)

## Setup

```bash
# 1) create and activate a virtual environment
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

# 2) install dependencies (optional modern theme)
pip install -r requirements.txt
```

Then launch the GUI: double-click **`run_gui.bat`** (Windows) or run
**`./run_gui.sh`** (macOS/Linux).

## FFmpeg / mkvmerge binaries

The three helper binaries (`ffmpeg`, `ffprobe`, `mkvmerge`) are **not** committed
to this repo, but you do **not** need to fetch them by hand:

- **Automatic (Windows):** on first launch the app downloads them into `./bin`
  for you (a small one-time setup window in the GUI, or console progress in the
  CLI). Nothing to do. Pass `--no-download` to opt out.
- **macOS/Linux:** install them with your package manager, e.g.
  `brew install ffmpeg mkvtoolnix` or `sudo apt-get install ffmpeg mkvtoolnix`.
- **Manual (any OS):** drop the binaries into `./bin` yourself.

The app checks `bin/` first, then your system `PATH`, so a system-wide install
also works.

## Usage (GUI)

1. **Process tab** - set the input folder (your multi-episode files) and the output
 folder. Leave the episode list on *Auto*.
2. Click **Preview** to see where files would be cut and how they would be named.
3. Click **Start Processing**.

If the intro or credits are not found, enter their length in the **Settings** tab.
See [GUI_README.md](GUI_README.md) for every option.

Name your source files `Show Name - SxxExx - Title A + Title B.ext`.
Titles are optional, but must be in the order the episodes play.
Supported inputs: `.mkv .mp4 .avi .m4v .mov .webm .ts .m2ts .mpg .mpeg .wmv`
(outputs are `.mkv`).

## Usage (CLI)

```bash
# detect everything, but only show the plan
python scene_splitter.py --cli --preview

# use a saved show profile
python scene_splitter.py --cli --config configs/hey_arnold_config.json

# or pass options directly
python scene_splitter.py --cli --input "D:/in" --output "D:/out" --csv show.csv \
 --intro-duration 30 --credits-duration 28

python scene_splitter.py --cli --help # full option list
```

## Updating

The GUI checks for a new release at startup and offers **Update now**. From the
command line: `python scene_splitter.py --check-update` and `--update`.

An update keeps your videos, `settings.json`, the tools in `bin/`, and any episode
lists or profiles you edited. Replaced files are saved in `backups/`. A git
checkout is never touched; use `git pull` there.

Version 1.0.0 has no updater, so moving on from it takes one manual download.

**For maintainers:** set `__version__` in `version.py`, then publish a release tagged
`v<that version>`. Attach a zip of the repository
(`git archive --format=zip --prefix=Scene-Segment-Splitter/ -o release.zip v1.1.1`)
or attach nothing, in which case GitHub's own source zip is used. Drafts and
pre-releases are not offered to users.

## Episode lists

By default each file uses the list in `episode_lists/` whose name matches its show
(`heyarnold_episodes.csv` for *Hey Arnold!*).


CSV format:

```csv
SeasonNumber,EpisodeNumber,EpisodeName,AbbvCombo
1,15,"Who, What, Where, Ed",S01E15
1,16,Keeping Up with the Eds,S01E16
```

Ready-made lists for many shows live in `episode_lists/`. Build your own from
pasted text in the GUI's **Episode Lists** tab, or with
`python episode_formatter.py`. Titles containing commas are quoted automatically.

## Configuration reference

Saved as JSON in `configs/`. See `configs/sample_config.json` for an annotated
template. Key fields:

| Field | Meaning |
|-------|---------|
| `episode_csv` | `Auto` (match the show name) or a path |
| `intro_mode`, `credits_mode` | `auto` \| `fixed` \| `off` |
| `intro_duration` | Seconds of intro added to later episodes; in `auto`, the expected length (0 = unknown) |
| `credits_duration` | Seconds of credits added to earlier episodes; same rules |
| `cut_mode` | `Lossless (fast)` \| `Exact (re-encode)` |
| `if_exists` | `keep both` \| `skip` \| `overwrite` |
| `auto_target` | Derive the boundary from runtime (recommended) |
| `target_time` | Manual boundary time; used only when `auto_target` is false |
| `time_margin` | ± seconds to search around the expected boundary |
| `transition_selection` | `Smart` \| `Select Latest Transition` \| `Select Earliest Transition` |
| `split_point` | `At Start of Fade` \| `After Fade` |
| `detection_method` | `Comprehensive (All Methods)` \| `Standard Blackdetect Only` \| `Histogram Analysis` \| `Scene Change Detection` |
| `on_detection_failure` | `copy` \| `midpoint` \| `skip` |

## Troubleshooting

- **"mkvmerge/ffmpeg not found"** - put the binaries in `bin/` or on your `PATH`.
- **Credits or intro missing** - the summary at the end of the log lists these files.
 Set a length in Settings (or `--credits-duration` / `--intro-duration`).
- **Split at the wrong point** - increase `time_margin`, or set `auto_target`
 off with a manual `target_time`; try `Select Earliest/Latest Transition`.
- **"CHECK" lines in the log** - the episode list and the filename disagree, or two
 files got the same number. Lists follow different numbering schemes (air date,
 DVD, streaming); edit the list in `episode_lists/` to match your library.
- **Episode not renamed** - make sure the title in the filename matches a title
 in your episode-list CSV (matching is fuzzy but not magic).
- **`tkinter not found`** - Windows: reinstall Python with "tcl/tk"; Ubuntu:
 `sudo apt-get install python3-tk`.
- Check the timestamped log in `logs/` for details.

## Credits

Most bundled episode lists are based on [TVMaze](https://www.tvmaze.com) data. The
SpongeBob SquarePants, The Fairly OddParents and Invader Zim lists are based on
[Wikipedia](https://en.wikipedia.org), which was also used to check the others.
Both are licensed CC BY-SA. Each segment gets its own number, and some specials are
listed as season 0.

## License

See [LICENSE](LICENSE).
