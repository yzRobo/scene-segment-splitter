"""
process_videos.py - Scene Segment Splitter core engine

A single, reliable engine used by BOTH the CLI (scene_splitter.py --cli) and the
GUI (video_processor_gui.py / gui.py). It:

  * picks the episode list that belongs to each file's show (or uses a given one),
  * parses show / season / episode(s) / titles out of the filename,
  * locates the shared intro, the inter-episode fades and the end credits,
  * splits the source into per-episode files (lossless by default),
  * adds the shared intro to every episode after the first, and the end credits
    to every episode before the last, so each output looks like a full episode.

Design notes
------------
Inter-episode boundaries are LONG fades (typically 3-6s), while act/commercial
breaks are short (~0.3-1.5s). The detector therefore scores candidates by black
duration (longer = better) and proximity to the expected boundary. For an
N-segment file with one intro and one set of credits the boundaries are expected
at  intro + j * (duration - intro - credits) / N .

Cutting: a stream copy can END on any frame but can only START on a keyframe.
Every start is therefore placed deliberately on a keyframe inside the black
fade when there is one, otherwise on the closest keyframe. "Exact" mode
re-encodes instead and is frame accurate everywhere.
"""

import os
import re
import sys
import csv
import hashlib
import json
import shutil
import logging
import platform
import tempfile
import unicodedata
import subprocess
from pathlib import Path
from datetime import datetime
from difflib import SequenceMatcher
from typing import Callable, List, NamedTuple, Tuple, Optional, Dict

# Directory this module lives in - used to resolve bundled binaries, the
# episode lists and relative config paths regardless of the current directory.
APP_DIR = os.path.dirname(os.path.abspath(__file__))

# Value of "episode_csv" that means "pick the list from the show name".
AUTO_LIST = "Auto"

CUT_LOSSLESS = "Lossless (fast)"
CUT_EXACT = "Exact (re-encode)"

Black = Tuple[float, float, float]  # start, end, duration


class Segment(NamedTuple):
    """One planned output: which episode it is and which source ranges to join."""
    title: Optional[str]
    number: int
    info: Optional[dict]
    parts: List[Tuple[str, float, float]]  # (kind, start, end)


# Release-metadata / quality tags that may appear in a filename but never in a
# real episode title. Stripped (case-insensitively) before matching. Only clear
# technical tokens are listed - ambiguous English words (e.g. "proper",
# "internal") are deliberately excluded so real titles are never corrupted.
_TAG_PATTERN = re.compile(
    r'\b('
    r'\d{3,4}p|x26[45]|h\.?26[45]|hevc|xvid|divx|'
    r'web-?dl|web-?rip|bluray|blu-ray|bdrip|brrip|dvdrip|hdtv|amzn|dsnp|hmax|'
    r'aac\d?|ac3|dd5\.1|ddp5\.1|flac|10bit|remux|repack'
    r')\b',
    re.IGNORECASE,
)
# A trailing release-group tag in brackets, e.g. "[GROUP]" or "{grp}". Kept
# strict (bracketed only) so legitimate hyphenated titles such as
# "The Ed-touchables" or "Mission Ed-Possible" are never truncated.
_SOURCE_PATTERN = re.compile(r'\s+(DVD|TVRip|VHSRip)\s*$', re.IGNORECASE)
_GROUP_PATTERN = re.compile(r'\s*[\[\{][^\]\}]{1,40}[\]\}]\s*$')

# Candidate separators between two (or more) episode titles in a filename.
# Order matters: multi-character separators are tried before single characters.
_SEGMENT_SEPARATORS = [' + ', '+', ' & ', ' and ', ' / ', ' _ ', '_']

# "Show - S01E15-16 - Titles", "Show.S01E01E02.Titles", "Show 1x01 Title", ...
_FILENAME_PATTERN = re.compile(
    r'^(?P<show>.*?)(?<![A-Za-z0-9])'
    r'(?:S(?P<s1>\d{1,2})\s*E(?P<e1>\d{1,3})|(?P<s2>\d{1,2})x(?P<e2>\d{2,3}))(?!\d)'
    r'(?P<extra>(?:\s*[-+&]?\s*(?:S\d{1,2})?\s*E\d{1,3}(?!\w)'
    r'|\s*[-+&]?\s*(?:S\d{1,2})?E\d{1,3}(?=E\d)'
    r'|-\d{1,3}(?!\w)'
    r'|\s+-\s+\d{1,3}(?=\s+-\s))*)'
    r'(?:[\s\-:]+(?P<rest>.*))?$',
    re.IGNORECASE)


# SHA-1 of every episode_list.csv released so far (LF line ends, stripped). An
# unedited one must not count as the user's own list, whatever happened to the
# Hey Arnold list it was copied from.
SHIPPED_DEFAULT_LISTS = {
    "1e94c6a3c24c24dc8970a80e35a264651a885965",
    "e7dcb68c2a2dfc219077a663ae0d4b5627b1121c",
}


def show_key(name: str) -> str:
    """Reduce a show name to a comparable key ("The Ed, Edd n Eddy" etc.)."""
    name = unicodedata.normalize('NFKD', name)
    name = ''.join(c for c in name if not unicodedata.combining(c)).lower()
    name = re.sub(r'\((19|20)\d\d\)', ' ', name).replace('&', ' and ')
    name = re.sub(r'^\s*the\b', ' ', name)
    key = re.sub(r'[^a-z0-9]', '', name)
    # File stems have no spaces ("thepowerpuffgirls"), so drop the article there too.
    return key[3:] if key.startswith('the') and len(key) > 6 else key


def find_for_show(show: str, folder: str, suffix: str, ext: str) -> Optional[str]:
    """Find `<show><suffix><ext>` in folder by (slightly fuzzy) show name."""
    key = show_key(show)
    if not key or not os.path.isdir(folder):
        return None
    best, best_ratio = None, 0.0
    for name in sorted(os.listdir(folder)):
        stem, e = os.path.splitext(name)
        if e.lower() != ext:
            continue
        stem = re.sub(re.escape(suffix) + r'$', '', stem.lower())
        ratio = SequenceMatcher(None, key, show_key(stem)).ratio()
        if ratio > best_ratio:
            best, best_ratio = os.path.join(folder, name), ratio
    return best if best_ratio >= 0.88 else None


def setup_logging(log_dir: Optional[str] = None, extra_handler=None) -> Optional[str]:
    """Log to a timestamped file under log_dir (default: logs/ next to the app)
    and to extra_handler if given, else stdout. Returns the log path."""
    log_dir = log_dir or os.path.join(APP_DIR, "logs")
    handlers = [extra_handler or logging.StreamHandler(sys.stdout)]
    log_filename = None
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_filename = os.path.join(
            log_dir, f"video_processing_{datetime.now():%Y%m%d_%H%M%S}.log")
        handlers.insert(0, logging.FileHandler(log_filename, encoding='utf-8'))
    except OSError:
        log_filename = None  # read-only install: carry on without a file
    logging.basicConfig(level=logging.INFO, format='%(message)s',
                        handlers=handlers, force=True)
    return log_filename


class VideoProcessor:
    SUPPORTED_FORMATS = ('.mkv', '.mp4', '.avi', '.m4v', '.mov', '.webm',
                         '.ts', '.m2ts', '.mpg', '.mpeg', '.wmv')

    # Limits for automatic intro/credits detection (seconds).
    INTRO_RANGE = (12.0, 75.0)
    CREDITS_RANGE = (15.0, 75.0)

    def __init__(self, input_folder: str, output_folder: str,
                 config: Optional[dict] = None, progress_callback=None):
        self.input_folder = input_folder
        self.output_folder = output_folder
        self.progress_callback = progress_callback
        self.cancel_requested = False
        self.temp_folder: Optional[str] = None
        self._proc: Optional[subprocess.Popen] = None
        self._file_index, self._file_total = 0, 1
        self._list_cache: Dict[str, tuple] = {}
        self._credits_seen: Dict[str, List[float]] = {}
        self.results: Dict[str, List[str]] = {}
        self._reset_results()

        # Resolve binaries once (bundled bin/ first, then system PATH).
        self.ffmpeg_path = self._get_binary_path('ffmpeg')
        self.ffprobe_path = self._get_binary_path('ffprobe')
        self.mkvmerge_path = self._get_binary_path('mkvmerge')

        # Config-driven parameters (with sensible defaults).
        self.episode_map: Dict[str, List[dict]] = {}
        self._episode_by_number: Dict[Tuple[int, int], dict] = {}
        self.apply_config(config or {})
        if not self.dry_run:
            os.makedirs(output_folder, exist_ok=True)

    def _reset_results(self) -> None:
        self.results = {k: [] for k in
                        ('written', 'existing', 'unsplit', 'skipped', 'failed',
                         'no_credits', 'no_intro', 'check_names')}
        self._codes_used: Dict[Tuple[str, int, int], str] = {}

    # ------------------------------------------------------------------ config
    def apply_config(self, config: dict) -> None:
        # Intro: "auto" finds the fade after the title sequence (intro_duration,
        # if given, is the expected length), "fixed" uses intro_duration as is,
        # "off" adds none. A config that only has intro_duration (written before
        # modes existed) keeps meaning "fixed".
        self.intro_mode = str(config.get(
            'intro_mode', 'fixed' if 'intro_duration' in config else 'auto')).lower()
        self.intro_duration = max(0.0, float(config.get('intro_duration') or 0))
        # Credits: same modes. In "auto", a non-zero credits_duration is the
        # expected length, used to choose between fades and as the fallback.
        self.credits_mode = str(config.get('credits_mode', 'auto')).lower()
        self.credits_duration = max(0.0, float(config.get('credits_duration') or 0))
        # auto_target: derive the expected boundary from runtime. Defaults to
        # True unless a legacy config pins an explicit target_time.
        self.auto_target = bool(config.get('auto_target', 'target_time' not in config))
        self.target_time = float(config.get('target_time', 710))
        self.time_margin = float(config.get('time_margin', 120))
        self.black_duration = self._number(config, 'black_duration', "0.2")
        self.pixel_threshold = self._number(config, 'pixel_threshold', "0.15")
        self.picture_threshold = self._number(config, 'picture_threshold', "0.95")
        # "Smart" (duration/proximity scoring) is the robust default; the two
        # positional modes are kept for backward compatibility with old configs.
        self.transition_selection = config.get('transition_selection', "Smart")
        self.split_point = config.get('split_point', "At Start of Fade")
        self.detection_method = config.get('detection_method', "Comprehensive (All Methods)")
        self.cut_mode = config.get('cut_mode', CUT_LOSSLESS)
        # What to do when no boundary can be found: copy the source through
        # unsplit (safe default), split at the derived midpoint, or skip.
        self.on_detection_failure = config.get('on_detection_failure', "copy")
        # Output already there: "keep both" (adds " (2)"), "skip", "overwrite".
        self.if_exists = config.get('if_exists', "keep both")
        # Analyze and report the plan, but write nothing.
        self.dry_run = bool(config.get('dry_run', False))

        self.explicit_list = False
        episode_csv = str(config.get('episode_csv') or AUTO_LIST).strip()
        if episode_csv.lower() != AUTO_LIST.lower():
            resolved = self._resolve_path(episode_csv)
            if os.path.exists(resolved):
                self._set_episode_list(resolved)
                self.explicit_list = True
            else:
                logging.warning(f"Episode list not found: {episode_csv}. "
                                f"Choosing one from the show name instead.")

    @staticmethod
    def _number(config: dict, key: str, default: str) -> str:
        """A numeric setting as text; a typo must not end up inside a filter."""
        value = str(config.get(key) or default).strip().replace(',', '.')
        try:
            float(value)
            return value
        except ValueError:
            logging.warning(f"Ignoring invalid {key} '{value}'; using {default}.")
            return default

    def _resolve_path(self, path: str) -> str:
        """Resolve a possibly-relative path against CWD then the app directory."""
        if os.path.isabs(path):
            return path
        if os.path.exists(path):
            return os.path.abspath(path)
        candidate = os.path.join(APP_DIR, path)
        return candidate if os.path.exists(candidate) else path

    # ------------------------------------------------------------- progress/log
    def _progress(self, message: str, percentage: Optional[float] = None) -> None:
        """Emit a progress message (to the log) and an optional percentage
        (to the GUI callback). Safe to call from the base/CLI too."""
        if message:
            logging.info(message)
        if self.progress_callback and percentage is not None:
            self.progress_callback(None, percentage)

    def _file_progress(self, fraction: float) -> None:
        """Overall percentage when `fraction` of the current file is done."""
        fraction = max(0.0, min(1.0, fraction))
        self._progress("", (self._file_index + fraction) / self._file_total * 100)

    def set_progress_callback(self, callback) -> None:
        self.progress_callback = callback

    def cancel_processing(self) -> None:
        """Stop now: also ends the ffmpeg/mkvmerge process that is running."""
        self.cancel_requested = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        self._progress("Cancellation requested...")

    # -------------------------------------------------------------- processes
    def _run(self, cmd: List[str], on_line: Optional[Callable[[str], None]] = None,
             merge_stderr: bool = True) -> Tuple[int, str]:
        """Run a tool, returning (exit code, output). Output is always decoded
        as UTF-8 (the Windows default codepage breaks on many filenames)."""
        if self.cancel_requested:
            return -1, ""
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        lines: List[str] = []
        with subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
                encoding='utf-8', errors='replace', creationflags=flags) as proc:
            self._proc = proc
            if self.cancel_requested:  # requested between the check and the start
                proc.kill()
            for line in proc.stdout:
                if on_line:
                    on_line(line)
                lines.append(line)
                if on_line and len(lines) > 400:
                    del lines[:200]  # a filter log can be huge; keep the tail
        self._proc = None
        return proc.returncode, ''.join(lines)

    def _run_ffmpeg_filter(self, video_path: str, vf: str, duration: float,
                           on_line: Callable[[str], None]) -> bool:
        """Decode the video through `vf`, feeding log lines to on_line."""
        def handle(line: str) -> None:
            if line.startswith('out_time_us='):
                value = line.split('=', 1)[1].strip()
                if value.isdigit() and duration:
                    self._file_progress(0.7 * int(value) / 1e6 / duration)
                return
            on_line(line)
        code, out = self._run(
            [self.ffmpeg_path, "-hide_banner", "-nostats", "-progress", "pipe:2",
             "-i", self._abs(video_path), "-map", "0:v:0", "-vf", vf,
             "-an", "-sn", "-f", "null", "-"], on_line=handle)
        if code != 0 and not self.cancel_requested:
            logging.error(f"Video analysis failed: {out[-600:].strip()}")
        return code == 0

    @staticmethod
    def _abs(path: str) -> str:
        return str(Path(path).resolve())

    # -------------------------------------------------------------- binaries
    def _get_binary_path(self, binary_name: str) -> str:
        """Locate a helper binary: bundled bin/ first, then the system PATH."""
        ext = '.exe' if platform.system().lower() == 'windows' else ''
        bundled = os.path.join(APP_DIR, 'bin', binary_name + ext)
        if os.path.exists(bundled):
            return bundled
        on_path = shutil.which(binary_name)
        if on_path:
            return on_path
        raise FileNotFoundError(
            f"'{binary_name}' not found. It is normally downloaded automatically "
            f"on first launch; if that failed, place {binary_name}{ext} in the "
            f"'bin' folder or install it and add it to your PATH."
        )

    # --------------------------------------------------------- episode list
    def _set_episode_list(self, path: str) -> None:
        if path not in self._list_cache:
            self._list_cache[path] = self._load_episode_list(path)
        self.episode_map, self._episode_by_number = self._list_cache[path]

    def _load_episode_list(self, episode_list_path: str) -> Tuple[Dict[str, List[dict]], Dict[Tuple[int, int], dict]]:
        """Load an episode list into (title_map, number_map).

        title_map maps a normalized title to the LIST of episodes bearing that
        title (duplicate titles - reruns, same-season repeats - are common), so
        lookups can disambiguate rather than silently overwrite.

        Tolerant of malformed rows: rows with unquoted commas in the title (a
        very common defect in scraped lists) are reconstructed by treating the
        first two columns as season/episode, the last column as the SxxExx code,
        and *everything in between* as the title.
        """
        by_title: Dict[str, List[dict]] = {}
        by_number: Dict[Tuple[int, int], dict] = {}
        malformed = 0
        try:
            with open(episode_list_path, 'r', encoding='utf-8-sig', newline='') as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if not header:
                    logging.warning(f"Episode list is empty: {episode_list_path}")
                    return by_title, by_number
                for row in reader:
                    if not row or all(not c.strip() for c in row):
                        continue
                    parsed = self._parse_csv_row(row)
                    if not parsed:
                        malformed += 1
                        continue
                    season, episode, name = parsed
                    if len(row) > 4:
                        malformed += 1  # had unquoted commas; reconstructed
                    info = {'season': season, 'episode': episode, 'full_name': name}
                    # Key with the SAME transform used at lookup time so a clean
                    # title matches regardless of release tags on either side.
                    key = self._normalize_title(self._strip_tags(name))
                    by_title.setdefault(key, []).append(info)
                    by_number[(season, episode)] = info
        except Exception as e:
            logging.error(f"Error loading episode list '{episode_list_path}': {e}")
            return {}, {}

        logging.info(f"Loaded {len(by_number)} episodes from {os.path.basename(episode_list_path)}"
                     + (f" ({malformed} row(s) reconstructed/skipped)" if malformed else ""))
        return by_title, by_number

    @staticmethod
    def _parse_csv_row(row: List[str]) -> Optional[Tuple[int, int, str]]:
        """Return (season, episode, name) from a CSV row, reconstructing the
        title if unquoted commas split it across extra columns."""
        cells = [c.strip() for c in row]
        if len(cells) < 3:
            return None
        try:
            season = int(cells[0])
            episode = int(cells[1])
        except (ValueError, IndexError):
            return None
        if len(cells) == 3:
            name = cells[2]
        else:
            # Columns 2..n: the title plus a trailing SxxExx code (AbbvCombo).
            tail = cells[2:]
            if re.fullmatch(r'S\d{1,2}E\d{1,3}', tail[-1], re.IGNORECASE):
                tail = tail[:-1]
            name = ", ".join(t for t in tail if t)
        return (season, episode, name.strip()) if name.strip() else None

    # -------------------------------------------------------- normalization
    def _normalize_title(self, title: str) -> str:
        """Normalize a title for matching: fold accents, expand common symbols,
        drop punctuation, collapse whitespace."""
        # Fold accents/diacritics to ASCII so "à la Mode" == "a la Mode".
        working = unicodedata.normalize('NFKD', title)
        working = ''.join(c for c in working if not unicodedata.combining(c))

        replacements = {
            r'Mr\.': 'Mr', r'Mrs\.': 'Mrs', r'Ms\.': 'Ms', r'Dr\.': 'Dr',
            r'Jr\.': 'Jr', r'Sr\.': 'Sr', r'St\.': 'St', r'vs\.': 'vs',
            r'\.\.\.': ' ',
            r'\s*&\s*': ' and ',
            r'\s*\+\s*': ' and ',
            r'\s*♥\s*': ' heart ',   # ♥
            r'(\w)-(\w)': r'\1\2',
        }
        for pattern, repl in replacements.items():
            working = re.sub(pattern, repl, working)

        working = working.lower()
        working = re.sub(r'[^\w\s]', '', working)
        working = re.sub(r'\s+', ' ', working).strip()
        return working

    @staticmethod
    def _strip_tags(text: str) -> str:
        """Remove release/quality metadata and a trailing group tag."""
        text = _TAG_PATTERN.sub(' ', text)
        text = _GROUP_PATTERN.sub('', text)
        text = _SOURCE_PATTERN.sub('', text)
        return re.sub(r'\s+', ' ', text).strip()

    def _sanitize_filename(self, filename: str) -> str:
        filename = filename.replace('?', '')
        return re.sub(r'[<>:"/\\|*]', '_', filename)

    # --------------------------------------------- per-show lists and profiles
    def _use_list_for(self, show: str) -> None:
        """In Auto mode, switch to the episode list that belongs to `show`."""
        if self.explicit_list:
            return
        path = find_for_show(show, os.path.join(APP_DIR, 'episode_lists'), '_episodes', '.csv')
        if not path:
            path = self._custom_default_list()
        if path:
            self._set_episode_list(path)
        else:
            self.episode_map, self._episode_by_number = {}, {}
            self._progress(f"NOTE: No episode list for '{show}'; titles and numbers will "
                           f"come from the filename. (Add one in the Episode Manager.)")

    def _custom_default_list(self) -> Optional[str]:
        """episode_list.csv, but only if the user replaced it with their own.
        The bundled copy is the Hey Arnold list and must not name other shows."""
        path = os.path.join(APP_DIR, 'episode_list.csv')
        bundled = os.path.join(APP_DIR, 'episode_lists', 'heyarnold__episodes.csv')
        try:
            with open(path, 'rb') as f:
                mine = f.read().replace(b'\r\n', b'\n').strip()
            if not mine or hashlib.sha1(mine).hexdigest() in SHIPPED_DEFAULT_LISTS:
                return None
            if os.path.exists(bundled):
                with open(bundled, 'rb') as f:
                    if f.read().replace(b'\r\n', b'\n').strip() == mine:
                        return None
            return path
        except OSError:
            return None

    def _show_hints(self, show: str) -> dict:
        """Known intro/credits lengths from configs/<show>_config.json."""
        path = find_for_show(show, os.path.join(APP_DIR, 'configs'), '_config', '.json')
        if not path:
            return {}
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                cfg = json.load(f)
            return {k: float(cfg.get(k) or 0) for k in ('intro_duration', 'credits_duration')}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    # ----------------------------------------------------- filename parsing
    def _get_episode_info(self, filename: str) -> Tuple[Optional[str], Optional[int], Optional[List[int]], Optional[str]]:
        """Parse show / season / episodes / titles from a filename.

        Accepts S01E15-16, S01E15-E16, S01E01E02, S01E01-S01E02 and 1x01, with
        " - ", spaces, dots or underscores around them; titles are optional.
        Returns (show_name, season, [episode_numbers], remainder).
        """
        stem = os.path.splitext(filename)[0]
        dotted = ' ' not in stem
        if dotted:  # scene style: Show.Name.S01E01E02.Title.1080p.WEB-GRP
            stem = re.sub(r'[._]+', ' ', stem)
        match = _FILENAME_PATTERN.match(stem.strip())
        if not match or not match.group('show').strip(' -_.'):
            return None, None, None, None
        show = match.group('show').strip(' -_')
        season = int(match.group('s1') or match.group('s2'))
        first = int(match.group('e1') or match.group('e2'))
        extra = re.sub(r'S\d{1,2}(?=\s*E)', '', match.group('extra') or '', flags=re.IGNORECASE)
        rest = (match.group('rest') or '').strip(' -')
        if dotted:
            tag = _TAG_PATTERN.search(rest)
            rest = rest[:tag.start()].strip(' -') if tag else rest

        episodes = [first]
        for dash, num in re.findall(r'(-?)\s*E?(\d{1,3})', extra, re.IGNORECASE):
            n = int(num)
            if n <= episodes[-1] or n - episodes[-1] > 9:
                continue  # not a range or list (e.g. a number from the title)
            # "E01-03" is a range: include the episodes in between.
            episodes.extend(range(episodes[-1] + 1, n + 1) if dash else [n])
        return show, season, episodes, rest

    def _split_segments(self, remainder: str, season: Optional[int]) -> List[str]:
        """Split the title remainder into per-episode titles.

        CSV-guided: a separator is only accepted when *every* resulting part
        matches an episode in the map (so 'Arnold & Lila' stays one title but
        'Dog Gone & All You Cant Eat' splits correctly). Falls back to a plain
        '+' split, then to a single title.
        """
        remainder = self._strip_tags(remainder)

        best: Optional[List[str]] = None
        if self.episode_map and not self.episode_map.get(self._normalize_title(remainder)):
            for sep in _SEGMENT_SEPARATORS:
                if sep not in remainder:
                    continue
                parts = [p.strip() for p in remainder.split(sep) if p.strip()]
                if len(parts) < 2:
                    continue
                if all(self._find_matching_episode(p, season) for p in parts):
                    if best is None or len(parts) > len(best):
                        best = parts
        if best:
            return best

        # Fallback: literal '+' (the repo's historical convention).
        if '+' in remainder:
            parts = [p.strip() for p in remainder.split('+') if p.strip()]
            if len(parts) >= 2:
                return parts
        return [remainder.strip()] if remainder.strip() else []

    @staticmethod
    def _pick_from(cands: List[dict], season: Optional[int],
                   number: Optional[int]) -> Optional[dict]:
        """Disambiguate when a title matches several episodes: prefer the
        filename's (season, number), then the same season, then the first."""
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        if season is not None and number is not None:
            for c in cands:
                if c['season'] == season and c['episode'] == number:
                    return c
        if season is not None:
            same = [c for c in cands if c['season'] == season]
            if same:
                return same[0]
        return cands[0]

    def _find_matching_episode(self, episode_name: str,
                               season: Optional[int] = None,
                               number: Optional[int] = None) -> Optional[dict]:
        """Find the episode that best matches a title.

        Prefers an exact normalized match, then a season-scoped fuzzy match that
        clears 0.75 AND beats the runner-up by a margin. Duplicate titles are
        disambiguated via (season, number) - see _pick_from.
        """
        if not episode_name:
            return None
        search = self._normalize_title(self._strip_tags(episode_name))
        if not search:
            return None

        # Exact normalized match (season-scoped first).
        cands = self.episode_map.get(search)
        if cands:
            scoped = [c for c in cands if season is None or c['season'] == season]
            return self._pick_from(scoped or cands, season, number)

        # "Rasslor" for a list entry "Dial M for Monkey: Rasslor".
        short = [i for lst in self.episode_map.values() for i in lst if ': ' in i['full_name']
                 and self._normalize_title(i['full_name'].split(': ', 1)[1]) == search]
        if len(short) == 1:
            return short[0]

        # Fuzzy match: return the best key clearing the threshold + margin.
        def best_key(keys):
            scored = sorted(((SequenceMatcher(None, search, k).ratio(), k) for k in keys),
                            key=lambda x: x[0], reverse=True)
            if not scored:
                return None
            top_ratio, top_key = scored[0]
            second = scored[1][0] if len(scored) > 1 else 0.0
            if top_ratio >= 0.90 or (top_ratio > 0.75 and (top_ratio - second) >= 0.03):
                return top_key
            return None

        if season is not None:
            scoped_keys = [k for k, lst in self.episode_map.items()
                           if any(i['season'] == season for i in lst)]
            k = best_key(scoped_keys)
            if k:
                same = [c for c in self.episode_map[k] if c['season'] == season]
                return self._pick_from(same or self.episode_map[k], season, number)
        k = best_key(list(self.episode_map.keys()))
        return self._pick_from(self.episode_map[k], season, number) if k else None

    def _lookup_episode(self, season: int, number: Optional[int],
                        title: Optional[str]) -> Optional[dict]:
        """Resolve a segment to its authoritative episode entry.

        The TITLE is authoritative here: this tool exists to *correct* episode
        numbering to match the list, and source filenames routinely carry other
        numbers (lists follow air date, DVD or streaming order). The number is only used when the
        filename gives no title: a title the list does not know means the number
        would probably name the wrong episode.
        """
        if title:
            return self._find_matching_episode(title, season, number)
        return self._episode_by_number.get((season, number))

    # ------------------------------------------------------------ time utils
    def _seconds_to_time(self, seconds: float) -> str:
        ms = int(round(max(0.0, float(seconds)) * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        return f"{h:02d}:{m:02d}:{ms // 1000:02d}.{ms % 1000:03d}"

    def get_video_duration(self, video_path: str) -> Optional[float]:
        _, out = self._run([self.ffprobe_path, "-v", "quiet", "-print_format", "json",
                            "-show_format", self._abs(video_path)], merge_stderr=False)
        try:
            return float(json.loads(out)['format']['duration'])
        except (ValueError, KeyError, TypeError):
            return None

    # --------------------------------------------------------- detection
    def _run_blackdetect(self, video_path: str, duration: float,
                         d: str, pix: str, pic: str) -> List[Black]:
        """Return all (start, end, duration) black intervals in the whole file."""
        blacks: List[Black] = []

        def on_line(line: str) -> None:
            m = re.search(r'black_start:([\d.]+)\s+black_end:([\d.]+)', line)
            if m:
                start, end = float(m.group(1)), float(m.group(2))
                blacks.append((start, end, end - start))
        self._run_ffmpeg_filter(
            video_path, f"blackdetect=d={d}:pix_th={pix}:pic_th={pic}", duration, on_line)
        return blacks

    def _expected_boundaries(self, duration: float, num_segments: int,
                             intro: float = 0.0, credits: float = 0.0) -> List[float]:
        """Expected boundary time(s): the runtime without intro and credits,
        divided evenly between the segments."""
        if self.auto_target or num_segments != 2:
            body = max(1.0, (duration - intro - credits) / num_segments)
            return [intro + j * body for j in range(1, num_segments)]
        # Explicit target (two-segment only).
        return [self.target_time]

    def _in_reach(self, blacks: List[Black], targets: List[float]) -> bool:
        return all(any(abs(b[0] - t) <= self.time_margin for b in blacks) for t in targets)

    def _pick_candidate(self, blacks: List[Black], target: float,
                        allow_hard_cut: bool = False) -> Optional[Black]:
        """Choose the best black interval near `target`.

        Zero-duration entries are hard cuts (from scene-change detection) and are
        NOT treated as real inter-episode fades unless allow_hard_cut is set, so
        dense hard cuts can never silently masquerade as a boundary.
        """
        window = [b for b in blacks if abs(b[0] - target) <= self.time_margin]
        if not allow_hard_cut:
            window = [b for b in window if b[2] > 0.0]
        if not window:
            return None

        if self.transition_selection == "Select Earliest Transition":
            return min(window, key=lambda b: b[0])
        if self.transition_selection == "Select Latest Transition":
            return max(window, key=lambda b: b[0])

        # Smart: prefer long fades close to the target. Duration dominates,
        # proximity breaks ties. (cap keeps end-credits fades from dominating.)
        margin = max(self.time_margin, 1.0)

        def score(b):
            start, _end, dur = b
            return min(dur, 8.0) - 1.5 * (abs(start - target) / margin)
        return max(window, key=score)

    def _choose_boundaries(self, blacks: List[Black], targets: List[float],
                           allow_hard_cut: bool = False) -> List[Black]:
        """Pick one distinct candidate per expected boundary target."""
        chosen: List[Black] = []
        used: set = set()
        for target in targets:
            pick = self._pick_candidate(
                [b for b in blacks if b[0] not in used], target, allow_hard_cut)
            if pick:
                used.add(pick[0])
                chosen.append(pick)
        chosen.sort(key=lambda b: b[0])
        return chosen

    @staticmethod
    def _merge_blacks(blacks: List[Black], gap: float = 1.0) -> List[Black]:
        """Join black intervals separated by less than `gap` seconds."""
        merged: List[Black] = []
        for start, end, _ in sorted(blacks):
            if merged and start - merged[-1][1] < gap:
                start = merged[-1][0]
                merged.pop()
            merged.append((start, end, end - start))
        return merged

    def _find_intro(self, blacks: List[Black], hint: float) -> float:
        """End of the shared intro in seconds; 0 when there is none to add."""
        if self.intro_mode == 'off':
            return 0.0
        if self.intro_mode == 'fixed':
            return self.intro_duration
        fades = self._merge_blacks([b for b in blacks if b[2] >= 0.2])
        if hint:  # known length: only snap to a fade right next to the known length
            near = [b for b in fades if b[0] - 5 <= hint <= b[1] + 5]
            if not near:
                return hint
            fades = [min(near, key=lambda b: abs(b[0] - hint))]
        lo, hi = (0.0, float('inf')) if hint else self.INTRO_RANGE
        for start, _end, dur in fades:
            if lo <= start <= hi:
                return start + min(0.5, dur / 2)
        return 0.0

    def _find_credits(self, blacks: List[Black], duration: float,
                      hint: float) -> Optional[Tuple[float, float]]:
        """(fade start, fade end) of the fade that leads into the end credits.

        Without a known length this is the LAST fade that still leaves a
        plausible credits length after it: closer to the end there are only
        logo cards, further away there are act breaks.
        """
        if self.credits_mode == 'off':
            return None
        fades = self._merge_blacks([b for b in blacks if b[2] >= 0.2])

        if self.credits_mode == 'fixed' or hint:
            if not hint or hint >= duration / 2:
                return None
            reach = 5.0 if self.credits_mode == 'fixed' else 12.0
            near = [b for b in fades if abs(duration - b[1] - hint) <= reach
                    and duration - b[1] > 3.0]
            if near:
                best = min(near, key=lambda b: abs(duration - b[1] - hint))
                return best[0], best[1]
            return duration - hint, duration - hint

        lo, hi = self.CREDITS_RANGE
        hi = min(hi, duration * 0.15)
        for start, end, _ in reversed(fades):
            if lo <= duration - end <= hi:
                return start, end
        return None

    def _detect_via_histogram(self, video_path: str, duration: float) -> List[Black]:
        """Luminance-based black detection (fallback for faint fades).

        Uses signalstats+metadata=print and parses lavfi.signalstats.YAVG.
        """
        self._progress("Running luminance (signalstats) analysis...")
        blacks: List[Black] = []
        min_dur = float(self.black_duration)
        state = {'time': 0.0, 'start': None}

        def close() -> None:
            start = state['start']
            if start is not None and state['time'] - start >= min_dur:
                blacks.append((start, state['time'], state['time'] - start))
            state['start'] = None

        def on_line(line: str) -> None:
            m = re.search(r'pts_time:(\d+\.?\d*)', line)
            if m:
                state['time'] = float(m.group(1))
                return
            m = re.search(r'lavfi\.signalstats\.YAVG=(\d+\.?\d*)', line)
            if m:
                # Limited-range video (nearly all of it) has black at Y=16.
                if float(m.group(1)) < 20:
                    if state['start'] is None:
                        state['start'] = state['time']
                else:
                    close()
        self._run_ffmpeg_filter(
            video_path, "fps=10,format=yuv420p,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
            duration, on_line)
        close()
        return blacks

    def _detect_via_scene_change(self, video_path: str, duration: float) -> List[Black]:
        """Scene-change detection for hard cuts (no fade)."""
        self._progress("Running scene-change detection...")
        cuts: List[Black] = []

        def on_line(line: str) -> None:
            m = re.search(r'pts_time:(\d+\.?\d*)', line)
            if m:
                t = float(m.group(1))
                cuts.append((t, t, 0.0))  # a hard cut has no measurable fade
        self._run_ffmpeg_filter(
            video_path, "select='gt(scene,0.4)',metadata=print", duration, on_line)
        return cuts

    def _analyze(self, video_path: str, duration: float, num_segments: int,
                 show: str) -> Tuple[float, Optional[Tuple[float, float]], List[Black], List[float]]:
        """Locate everything needed to cut: (intro end, credits fade,
        boundaries, expected boundary targets).

        Fewer boundaries than expected may come back; the caller then applies
        the on_detection_failure policy instead of cutting at a random spot.
        """
        self._progress("Analyzing video (this reads the whole file)...")
        method = self.detection_method
        if method == "Histogram Analysis":
            blacks = self._detect_via_histogram(video_path, duration)
        else:
            blacks = self._run_blackdetect(video_path, duration, self.black_duration,
                                           self.pixel_threshold, self.picture_threshold)

        hints = self._show_hints(show) if self.intro_mode == 'auto' or self.credits_mode == 'auto' else {}
        intro = min(self._find_intro(
            blacks, self.intro_duration or hints.get('intro_duration', 0.0)), duration / 2)
        # Credits have the same length all season, so files already processed
        # are the next best hint after an explicit or per-show length.
        seen = sorted(self._credits_seen.get(show_key(show), []))
        hint = (self.credits_duration or hints.get('credits_duration')
                or (seen[len(seen) // 2] if seen else 0.0))
        credits = self._find_credits(blacks, duration, hint)
        credits_len = duration - credits[1] if credits else 0.0
        if credits:
            self._credits_seen.setdefault(show_key(show), []).append(credits_len)

        targets = self._expected_boundaries(duration, num_segments, intro, credits_len)

        # The boundary can be neither the intro's fade nor the credits' fade.
        body_end = credits[0] if credits else duration - 5

        def inside(found: List[Black]) -> List[Black]:
            return [b for b in found if b[0] > intro + 5 and b[1] < body_end]

        if method == "Scene Change Detection":
            cuts = inside(self._detect_via_scene_change(video_path, duration))
            chosen = self._choose_boundaries(cuts, targets, allow_hard_cut=True)
        else:
            usable = inside(blacks)
            if method != "Histogram Analysis" and not self._in_reach(usable, targets):
                # Relax until a fade shows up near every expected boundary.
                for d, pix, pic in (("0.1", "0.20", "0.92"), ("0.05", "0.30", "0.85")):
                    if self.cancel_requested:
                        break
                    self._progress(f"  No fade near the boundary; retrying with relaxed "
                                   f"thresholds (d={d} pix={pix} pic={pic})...")
                    usable = inside(self._run_blackdetect(video_path, duration, d, pix, pic))
                    if self._in_reach(usable, targets):
                        break
            chosen = self._choose_boundaries(usable, targets)
            if (len(chosen) < len(targets) and method == "Comprehensive (All Methods)"
                    and not self.cancel_requested):
                usable += inside(self._detect_via_histogram(video_path, duration))
                chosen = self._choose_boundaries(usable, targets)
        return intro, credits, chosen, targets

    # --------------------------------------------------------- cut points
    def _get_keyframes(self, video_path: str) -> List[float]:
        times: List[float] = []

        def on_line(line: str) -> None:
            cells = line.strip().split(',')
            if len(cells) >= 2 and 'K' in cells[1]:
                try:
                    times.append(float(cells[0]))
                except ValueError:
                    pass  # "N/A"
        self._run([self.ffprobe_path, "-v", "quiet", "-select_streams", "v:0",
                   "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0",
                   self._abs(video_path)], on_line=on_line, merge_stderr=False)
        return sorted(times)

    def _start_point(self, lo: float, hi: float, keyframes: List[float],
                     early_cost: float = 1.0) -> float:
        """Where to start a part whose content begins after the fade [lo, hi].

        Exact mode can start anywhere. A lossless cut needs a keyframe: one
        inside the fade is perfect, otherwise take the closest one, which
        shows a moment of the previous scene or loses a moment of the new one.
        early_cost > 1 makes the former less acceptable.
        """
        after_fade = self.split_point == "After Fade"
        if self.cut_mode == CUT_EXACT:
            return hi if after_fade else lo
        if not keyframes:
            return lo
        inside = [k for k in keyframes if lo <= k <= hi]
        if inside:
            return inside[-1] if after_fade else inside[0]
        best = min(keyframes, key=lambda k: (lo - k) * early_cost if k < lo else k - hi)
        off = lo - best if best < lo else best - hi
        if off > 0.25:
            what = "early" if best < lo else "late"
            self._progress(f"  Closest lossless cut to {self._seconds_to_time(lo if best < lo else hi)} is "
                           f"{off:.1f}s {what}; use Exact cutting for a frame-accurate cut.")
        return best

    def _build_segments(self, boundaries: List[Black], duration: float, intro: float,
                        credits: Optional[Tuple[float, float]], keyframes: List[float],
                        titles: List[str], episodes: List[int], season: int) -> List[Segment]:
        """Turn the detected times into one Segment per episode."""
        starts, ends = [0.0], []
        for start, end, dur in boundaries:
            # Keep a moment of black so the ending does not feel clipped.
            ends.append(start + min(1.0, dur / 2))
            starts.append(self._start_point(start, end, keyframes))
        ends.append(duration)
        # Rather lose a moment of credits than show another episode's ending.
        credits_start = (self._start_point(credits[0], credits[1], keyframes, early_cost=4.0)
                         if credits else None)

        segments = []
        count = len(starts)
        for i in range(count):
            title = titles[i] if i < len(titles) else None
            number = episodes[i] if i < len(episodes) else episodes[-1] + i - len(episodes) + 1
            if len(titles) == 1 and count > 1:
                # One title for a multi-part file ("Pilot" S01E01-02).
                info = self._lookup_episode(season, number, None)
                title = f"{titles[0]} (Part {i + 1})"
            else:
                info = self._lookup_episode(season, number, title)
            parts = []
            if i > 0 and intro > 0:
                parts.append(("intro", 0.0, intro))
            parts.append(("episode", starts[i], ends[i]))
            if i < count - 1 and credits_start is not None:
                parts.append(("credits", credits_start, duration))
            segments.append(Segment(title, number, info, parts))
        return segments

    # --------------------------------------------------------- splitting
    def _stream_info(self, video_path: str) -> List[dict]:
        _, out = self._run([self.ffprobe_path, "-v", "quiet", "-print_format", "json",
                            "-show_streams", self._abs(video_path)], merge_stderr=False)
        try:
            return json.loads(out).get('streams', [])
        except ValueError:
            return []

    def _write_lossless(self, video_path: str, parts, out_file: str) -> bool:
        """Copy each part without re-encoding, then join them.

        mkvmerge starts exactly on the chosen keyframe (an ffmpeg seek can land
        one keyframe early with B-frames) but only ends on keyframes, so ffmpeg
        then trims the end to the exact frame.
        """
        pieces = []
        for n, (_kind, start, end) in enumerate(parts):
            source, piece = video_path, f"{out_file}.{n}.mkv"
            if start > 0:
                source = f"{out_file}.{n}.start.mkv"
                # 1 ms of slack: the split happens at the first keyframe from here.
                code, out = self._run([
                    self.mkvmerge_path, "--output", self._abs(source), "--split",
                    f"parts:{self._seconds_to_time(start - 0.001)}-{self._seconds_to_time(end)}",
                    self._abs(video_path)])
                if code not in (0, 1) or not os.path.exists(source):
                    if not self.cancel_requested:
                        logging.error(f"Could not extract part {n + 1}: {out[-600:].strip()}")
                    return False
            code, out = self._run([
                self.ffmpeg_path, "-hide_banner", "-v", "error", "-y", "-i", self._abs(source),
                "-t", f"{end - start:.6f}", "-map", "0", "-c", "copy", self._abs(piece)])
            if source != video_path:
                os.remove(source)
            if code != 0 or not os.path.exists(piece):
                if not self.cancel_requested:
                    logging.error(f"Could not extract part {n + 1}: {out[-600:].strip()}")
                return False
            pieces.append(piece)
        cmd = [self.mkvmerge_path, "--output", self._abs(out_file), self._abs(pieces[0])]
        for piece in pieces[1:]:
            cmd += ["+", self._abs(piece)]
        code, out = self._run(cmd)
        for piece in pieces:
            os.remove(piece)
        if code not in (0, 1):  # 1 = warnings, output still made
            if not self.cancel_requested:
                logging.error(f"mkvmerge error: {out[-600:].strip()}")
            return False
        return os.path.exists(out_file)

    def _write_exact(self, video_path: str, parts, out_file: str) -> bool:
        """Re-encode the parts into one file with frame-accurate cuts."""
        streams = self._stream_info(video_path)
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        video = next((s for s in streams if s.get('codec_type') == 'video'), {})
        cmd = [self.ffmpeg_path, "-hide_banner", "-v", "error", "-y"]
        pads = ""
        for n, (_kind, start, end) in enumerate(parts):
            cmd += ["-ss", f"{start:.6f}", "-t", f"{end - start:.6f}", "-i", self._abs(video_path)]
            pads += f"[{n}:v:0]" + "".join(f"[{n}:a:{a}]" for a in range(len(audio)))
        outs = "[v]" + "".join(f"[a{a}]" for a in range(len(audio)))
        cmd += ["-filter_complex", f"{pads}concat=n={len(parts)}:v=1:a={len(audio)}{outs}",
                "-map", "[v]", "-c:v", "libx264", "-crf", "18", "-preset", "medium"]
        if video.get('field_order') in ('tt', 'bb', 'tb', 'bt'):
            cmd += ["-flags", "+ilme+ildct"]
        for a, stream in enumerate(audio):
            cmd += ["-map", f"[a{a}]"]
            language = (stream.get('tags') or {}).get('language')
            if language:
                cmd += [f"-metadata:s:a:{a}", f"language={language}"]
        cmd += ["-c:a", "aac", "-b:a", "192k", "-map_chapters", "-1", self._abs(out_file)]
        code, out = self._run(cmd)
        if code != 0:
            if not self.cancel_requested:
                logging.error(f"Encoding failed: {out[-600:].strip()}")
            return False
        return os.path.exists(out_file)

    def _output_path(self, name: str) -> Optional[str]:
        """Final path for an output, honoring if_exists. None = leave as is."""
        path = os.path.join(self.output_folder, self._sanitize_filename(name))
        if not os.path.exists(path) or self.if_exists == "overwrite":
            return path
        if self.if_exists == "skip":
            self._progress(f"Already exists, skipped: {os.path.basename(path)}")
            self.results['existing'].append(os.path.basename(path))
            return None
        base, ext = os.path.splitext(path)
        i = 2
        while os.path.exists(f"{base} ({i}){ext}"):
            i += 1
        return f"{base} ({i}){ext}"

    def _copy_out(self, src: str, name: str) -> Optional[str]:
        """Copy a source file to the output folder; returns the new path."""
        dest = self._output_path(name)
        if not dest:
            return None
        if self.dry_run:
            return dest
        if os.path.abspath(dest) == os.path.abspath(src):
            return dest  # output folder is the input folder
        shutil.copy2(src, dest)
        return dest

    def _check_names(self, file: str, show: str, season: int, segments: List[Segment]) -> None:
        """Report numbering that looks doubtful. Nothing is changed: only the
        user can tell whether the filename or the episode list is right."""
        notes = []
        for seg in segments:
            s, e = ((seg.info['season'], seg.info['episode']) if seg.info
                    else (season, seg.number))
            name = seg.info['full_name'] if seg.info else seg.title or ""
            if not seg.info and seg.title and self.episode_map:
                notes.append(f"'{name}' is not in the episode list; "
                             f"S{s:02d}E{e:02d} comes from the filename")
            elif seg.info and s != season:
                notes.append(f"'{name}' is S{s:02d}E{e:02d} in the episode list, "
                             f"but the filename says season {season}")
            other = self._codes_used.setdefault((show_key(show), s, e), name)
            if other != name:
                notes.append(f"S{s:02d}E{e:02d} is used for both '{other}' and '{name}'")
        order = [(x.info['season'], x.info['episode']) for x in segments if x.info]
        if order != sorted(order):
            notes.append("the titles are not in episode order; if the video plays them the "
                         "other way around, swap them in the filename")
        for note in notes:
            self._progress(f"  CHECK: {note}.")
            self.results['check_names'].append(f"{file}: {note}")

    def split_video(self, video_path: str, segments: List[Segment],
                    show: str, season: int) -> int:
        """Write each segment. Returns the number of files written (or, in a
        preview, planned)."""
        written = 0
        for i, seg in enumerate(segments):
            if self.cancel_requested:
                break
            if seg.info:
                name = (f"{show} - S{seg.info['season']:02d}E{seg.info['episode']:02d} "
                        f"- {seg.info['full_name']}.mkv")
            else:
                name = f"{show} - S{season:02d}E{seg.number:02d}"
                name += f" - {seg.title}.mkv" if seg.title else ".mkv"
            output_file = self._output_path(name)
            if not output_file:
                continue
            total = sum(end - start for _k, start, end in seg.parts)
            label = "Would write" if self.dry_run else "Writing"
            self._progress(f"{label}: {os.path.basename(output_file)}  "
                           f"[{self._seconds_to_time(total)}]")
            for kind, start, end in seg.parts:
                self._progress(f"    {kind:<8}{self._seconds_to_time(start)} - "
                               f"{self._seconds_to_time(end)}")
            if not self.dry_run:
                temp_out = os.path.join(self.temp_folder, f"seg_{i}.mkv")
                write = self._write_exact if self.cut_mode == CUT_EXACT else self._write_lossless
                if not write(video_path, seg.parts, temp_out):
                    if not self.cancel_requested:
                        self.results['failed'].append(os.path.basename(output_file))
                    continue
                if os.path.exists(output_file):
                    os.remove(output_file)  # if_exists == "overwrite"
                shutil.move(temp_out, output_file)
            self.results['written'].append(os.path.basename(output_file))
            written += 1
            self._file_progress(0.7 + 0.3 * (i + 1) / len(segments))
        return written

    # ------------------------------------------------------------- orchestrate
    def process_videos(self) -> None:
        self._reset_results()
        try:
            files = sorted(f for f in os.listdir(self.input_folder)
                           if f.lower().endswith(self.SUPPORTED_FORMATS))
        except OSError:
            self._progress(f"Input folder not found: {self.input_folder}")
            return
        if not files:
            self._progress(f"No supported video files found in {self.input_folder}. "
                           f"Supported: {', '.join(self.SUPPORTED_FORMATS)}")
            return

        self._file_total = len(files)
        for index, file in enumerate(files):
            if self.cancel_requested:
                break
            self._file_index = index
            self._progress(f"\n--- {'Previewing' if self.dry_run else 'Processing'} "
                           f"{index + 1}/{len(files)}: {file} ---", index / len(files) * 100)
            self.temp_folder = tempfile.mkdtemp(prefix="sss_")
            try:
                self._process_one(file)
            except Exception as e:
                logging.error(f"Error processing {file}: {e}", exc_info=True)
                self.results['failed'].append(file)
            finally:
                shutil.rmtree(self.temp_folder, ignore_errors=True)
                self.temp_folder = None
        self._report()

    def _report(self) -> None:
        r = self.results
        if self.cancel_requested:
            self._progress("\nProcessing stopped.")
        else:
            self._progress("\nPreview finished. No files were written." if self.dry_run
                           else "\nAll videos processed!", 100)
        self._progress(f"  Episodes {'planned' if self.dry_run else 'written'}: {len(r['written'])}")
        for key, text in (
                ('existing', "Already there, left as is"),
                ('unsplit', "Copied without splitting (no boundary found)"),
                ('skipped', "Skipped"),
                ('failed', "FAILED"),
                ('check_names', "Please check these names"),
                ('no_intro', "No intro found, so none was added"),
                ('no_credits', "No end credits found, so none were added (set a Credits "
                               "length in the settings to always add them)")):
            if r[key]:
                self._progress(f"  {text}: {len(r[key])}")
                for name in r[key]:
                    self._progress(f"    - {name}")

    def _process_one(self, file: str) -> None:
        src_path = os.path.join(self.input_folder, file)
        show, season, episodes, remainder = self._get_episode_info(file)
        if not show or season is None:
            self._progress("WARNING: Skipped, because the name has no show and episode "
                           "number. Rename it like: Show Name - S01E01-02 - Title A + Title B")
            self.results['skipped'].append(file)
            return

        self._use_list_for(show)
        titles = self._split_segments(remainder, season)
        # Several titles are the best evidence of how many episodes there are.
        num_segments = len(titles) if len(titles) > 1 else len(episodes)

        # Single-episode file: copy through, named from the list when matched.
        if num_segments < 2:
            info = self._lookup_episode(season, episodes[0], titles[0] if titles else None)
            name = file
            if info:
                name = (f"{show} - S{info['season']:02d}E{info['episode']:02d} "
                        f"- {info['full_name']}{os.path.splitext(file)[1]}")
            else:
                self._progress("NOTE: Not in the episode list; keeping the original name.")
            dest = self._copy_out(src_path, name)
            if dest:
                self._progress(f"Single episode -> {os.path.basename(dest)}")
                self.results['written'].append(os.path.basename(dest))
            return

        # Work on an MKV remux (no re-encode) so every container cuts the same.
        video_path = src_path
        if not file.lower().endswith('.mkv'):
            video_path = os.path.join(self.temp_folder, 'source.mkv')
            if not self.convert_to_mkv(src_path, video_path):
                if not self.cancel_requested:
                    self._progress(f"WARNING: Could not read {file}. Skipped.")
                    self.results['failed'].append(file)
                return

        duration = self.get_video_duration(video_path)
        if not duration:
            if not self.cancel_requested:
                self._progress(f"WARNING: Could not read the duration of {file}. Skipped.")
                self.results['failed'].append(file)
            return
        self._progress(f"Duration: {self._seconds_to_time(duration)} "
                       f"({duration/60:.1f} min); expecting {num_segments} episodes.")

        intro, credits, boundaries, targets = self._analyze(
            video_path, duration, num_segments, show)
        if self.cancel_requested:
            return

        if len(boundaries) < num_segments - 1:
            self._progress(f"WARNING: Found only {len(boundaries)} of {num_segments - 1} "
                           f"transition(s) for {file}.")
            if self.on_detection_failure == "skip":
                self._progress("Skipping (as set for files without a boundary).")
                self.results['skipped'].append(file)
                return
            if self.on_detection_failure != "midpoint":
                dest = self._copy_out(src_path, file)
                if dest:
                    self._progress(f"Copied source unsplit -> {os.path.basename(dest)}")
                    self.results['unsplit'].append(file)
                return
            self._progress("Splitting at the estimated boundary instead.")
            boundaries = [(t, t, 0.0) for t in targets]

        if intro > 0:
            self._progress(f"  Intro:    first {intro:.1f}s")
        elif self.intro_mode == 'auto':
            self.results['no_intro'].append(file)
        for start, _end, dur in boundaries:
            kind = "cut" if dur <= 0 else f"fade {dur:.2f}s"
            self._progress(f"  Boundary: {self._seconds_to_time(start)} ({kind})")
        if credits:
            self._progress(f"  Credits:  last {duration - credits[1]:.1f}s")
        elif self.credits_mode != 'off':
            self.results['no_credits'].append(file)

        keyframes = [] if self.cut_mode == CUT_EXACT else self._get_keyframes(video_path)
        segments = self._build_segments(boundaries, duration, intro, credits, keyframes,
                                        titles, episodes, season)
        self._check_names(file, show, season, segments)
        self.split_video(video_path, segments, show, season)

    def convert_to_mkv(self, input_video: str, output_video: str) -> bool:
        """Remux to MKV keeping every audio track, and subtitles if possible."""
        base = [self.ffmpeg_path, "-hide_banner", "-v", "error", "-y",
                "-fflags", "+genpts", "-i", self._abs(input_video),
                "-map", "0:v:0", "-map", "0:a?"]
        out = ""
        # MP4 text subtitles must become SRT in MKV; image ones can only be copied.
        for subs in (["-map", "0:s?", "-c:s", "srt"], ["-map", "0:s?"], ["-sn"]):
            code, out = self._run(base + ["-c", "copy"] + subs + [self._abs(output_video)])
            if code == 0:
                return True
            if self.cancel_requested:
                return False
        logging.error(f"Error converting to MKV: {out[-600:].strip()}")
        return False


if __name__ == "__main__":
    setup_logging()
    VideoProcessor("input_videos", "output_videos").process_videos()
