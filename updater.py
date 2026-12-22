"""
updater.py - Check GitHub for a newer release and install it in place.

  check_for_update()  asks the GitHub API for the latest published release,
  install_update()    downloads it, verifies it and replaces the app's files,
  restart_app()       starts the new version.

What an update never touches: videos, logs, the downloaded tools in bin/, the
virtual environment and settings.json. Episode lists and show profiles that the
user changed are kept too; unchanged ones are updated. Every file that is
replaced is first copied to backups/, and a failed install is rolled back.

Uses only the standard library.
"""

import os
import re
import sys
import json
import shutil
import hashlib
import tempfile
import zipfile
import subprocess
import urllib.request
from datetime import datetime
from pathlib import PurePosixPath
from typing import Callable, Dict, NamedTuple, Optional

from version import __version__

APP_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = "yzRobo/scene-segment-splitter"
API_URL = f"https://api.github.com/repos/{REPO}"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
RESTART_CODE = 42  # run_gui.bat starts the app again on this exit code

_UA = {"User-Agent": "scene-segment-splitter-updater"}
# A download without these is not this app.
_REQUIRED = {"scene_splitter.py", "process_videos.py", "gui.py", "version.py"}
# Never written by an update, even if a release zip contains them.
_PROTECTED = {"input_videos", "output_videos", "logs", "bin", "backups",
              ".venv", "venv", ".git", "settings.json"}
_USER_DATA = ("configs/", "episode_lists/", "episode_list.csv")
_MAX_UNPACKED = 200 * 1024 * 1024


class UpdateError(Exception):
    """An update problem, with a message fit to show the user."""


class Release(NamedTuple):
    version: str
    notes: str
    page: str
    url: str
    sha256: Optional[str]


def parse_version(text: str) -> tuple:
    """'v1.10.2' -> (1, 10, 2); trailing zeros do not matter."""
    m = re.match(r'\s*[vV]?(\d+(?:\.\d+)*)', text or '')
    if not m:
        return ()
    parts = [int(p) for p in m.group(1).split('.')]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _get_json(url: str, timeout: float = 10):
    req = urllib.request.Request(url, headers={**_UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_for_update(current: str = __version__, api_url: str = API_URL) -> Optional[Release]:
    """Return the latest release if it is newer than `current`, else None."""
    try:
        data = _get_json(f"{api_url}/releases/latest")
    except Exception as e:
        raise UpdateError(f"Could not check for updates: {e}") from e
    tag = data.get("tag_name") or ""
    if parse_version(tag) <= parse_version(current):
        return None
    # Prefer the zip attached to the release; GitHub's source zip works too.
    url, sha = data.get("zipball_url"), None
    for asset in data.get("assets") or []:
        if asset.get("name", "").lower().endswith(".zip"):
            url = asset["browser_download_url"]
            digest = asset.get("digest") or ""
            sha = digest[7:].lower() if digest.startswith("sha256:") else None
            break
    if not url:
        raise UpdateError("The latest release has no download.")
    return Release(tag.lstrip("vV"), data.get("body") or "",
                   data.get("html_url") or RELEASES_PAGE, url, sha)


def is_git_checkout(app_dir: str = APP_DIR) -> bool:
    return os.path.exists(os.path.join(app_dir, ".git"))


def _download(release: Release, dest: str, progress: Callable) -> None:
    digest = hashlib.sha256()
    try:
        req = urllib.request.Request(release.url, headers=_UA)
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while chunk := resp.read(65536):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                progress("Downloading update...", done * 100 // total if total else None)
        if total and done != total:
            raise UpdateError("The download was incomplete. Please try again.")
    except UpdateError:
        raise
    except Exception as e:
        raise UpdateError(f"The download failed: {e}") from e
    if release.sha256 and digest.hexdigest() != release.sha256:
        raise UpdateError("The download is damaged (checksum mismatch). Nothing was changed.")


def _unpack(zip_path: str, dest: str) -> Dict[str, str]:
    """Unpack the release to dest; returns {relative path: unpacked path}."""
    files: Dict[str, str] = {}
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if sum(m.file_size for m in members) > _MAX_UNPACKED:
                raise UpdateError("The update is unexpectedly large. Nothing was changed.")
            names = [PurePosixPath(m.filename.replace("\\", "/")) for m in members]
            # Release zips wrap everything in one folder.
            tops = {n.parts[0] for n in names if n.parts}
            strip = 1 if len(tops) == 1 and all(len(n.parts) > 1 for n in names) else 0
            for member, name in zip(members, names):
                parts = name.parts[strip:]
                if name.is_absolute() or not parts or any(
                        p in ("..", "") or ":" in p for p in parts):
                    raise UpdateError("The update contains an unsafe path. Nothing was changed.")
                target = os.path.join(dest, *parts)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(member) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                files["/".join(parts)] = target
    except (zipfile.BadZipFile, OSError) as e:
        raise UpdateError(f"The update could not be unpacked: {e}") from e
    return files


def _validate(files: Dict[str, str], version: str) -> None:
    missing = _REQUIRED - set(files)
    if missing:
        raise UpdateError(f"The update is incomplete (missing {', '.join(sorted(missing))}).")
    for rel, path in files.items():
        if rel.endswith(".py"):
            with open(path, "rb") as f:
                try:
                    compile(f.read(), rel, "exec")
                except (SyntaxError, ValueError) as e:
                    raise UpdateError(f"The update does not run on this Python version: {e}") from e
    with open(files["version.py"], encoding="utf-8") as f:
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)', f.read())
    if not m or parse_version(m.group(1)) != parse_version(version):
        # Installing it would offer the same update again on every start.
        raise UpdateError(f"The release is labeled {version} but contains version "
                          f"{m.group(1) if m else 'unknown'}.")


def _read_lf(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


def _shipped_hashes(version: str, api_url: str) -> Dict[str, str]:
    """Git hashes of the files shipped with the installed version, used to
    tell whether the user edited a list. Empty if they cannot be fetched."""
    try:
        tree = _get_json(f"{api_url}/git/trees/v{version}?recursive=1")
        return {e["path"]: e["sha"] for e in tree.get("tree", []) if e.get("type") == "blob"}
    except Exception:
        return {}


def _user_changed(path: str, shipped_sha: Optional[str]) -> bool:
    if not shipped_sha:
        return True  # unknown: assume it is theirs
    data = _read_lf(path)
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != shipped_sha


def install_update(release: Release, progress: Callable = lambda msg, pct=None: None,
                   app_dir: str = APP_DIR, current: str = __version__,
                   api_url: str = API_URL) -> Dict[str, list]:
    """Download and install `release` into app_dir.

    Returns {"updated": [...], "kept": [...]} where "kept" lists the user's own
    versions of lists/profiles that differ from the new ones. On any error
    app_dir is left (or put back) as it was and UpdateError is raised.
    """
    if is_git_checkout(app_dir):
        raise UpdateError("This copy is a git checkout. Update it with 'git pull' instead.")
    with tempfile.TemporaryDirectory(prefix="sss_update_") as tmp:
        zip_path = os.path.join(tmp, "update.zip")
        _download(release, zip_path, progress)
        progress("Checking update...", None)
        files = _unpack(zip_path, os.path.join(tmp, "new"))
        _validate(files, release.version)

        updated, kept, shipped = [], [], None
        for rel, new in sorted(files.items()):
            if rel.split("/")[0].lower() in _PROTECTED:
                continue
            old = os.path.join(app_dir, *rel.split("/"))
            if os.path.exists(old):
                if _read_lf(old) == _read_lf(new):
                    continue
                if rel.startswith(_USER_DATA):
                    if shipped is None:
                        shipped = _shipped_hashes(current, api_url)
                    if _user_changed(old, shipped.get(rel)):
                        kept.append(rel)
                        continue
            updated.append(rel)

        progress("Installing update...", None)
        backup = os.path.join(app_dir, "backups",
                              f"v{current}_{datetime.now():%Y%m%d_%H%M%S}")
        done = []
        try:
            # version.py last: a half-finished install still counts as the old one.
            for rel in sorted(updated, key=lambda r: r == "version.py"):
                old = os.path.join(app_dir, *rel.split("/"))
                existed = os.path.exists(old)
                if existed:
                    saved = os.path.join(backup, *rel.split("/"))
                    os.makedirs(os.path.dirname(saved), exist_ok=True)
                    shutil.copy2(old, saved)
                os.makedirs(os.path.dirname(old), exist_ok=True)
                done.append((rel, existed))
                shutil.copyfile(files[rel], old + ".new")
                if rel.endswith(".sh"):
                    os.chmod(old + ".new", 0o755)
                os.replace(old + ".new", old)
        except OSError as e:
            for rel, existed in done:
                old = os.path.join(app_dir, *rel.split("/"))
                try:
                    if os.path.exists(old + ".new"):
                        os.remove(old + ".new")
                    if existed:
                        shutil.copy2(os.path.join(backup, *rel.split("/")), old)
                    elif os.path.exists(old):
                        os.remove(old)
                except OSError:
                    raise UpdateError(f"The update failed ({e}) and could not be fully undone. "
                                      f"Your previous files are in {backup}") from e
            raise UpdateError(f"The update could not be installed: {e}. "
                              f"Your previous version was restored.") from e
    return {"updated": updated, "kept": kept}


def restart_app() -> int:
    """Arrange a restart; returns the exit code the process should end with."""
    if os.environ.get("SSS_LAUNCHER") == "bat":
        return RESTART_CODE  # the launcher starts the new version
    subprocess.Popen([sys.executable, os.path.join(APP_DIR, "scene_splitter.py")], cwd=APP_DIR)
    return 0
