"""Tests for the updater, against a local stand-in for the GitHub API."""

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import updater  # noqa: E402

OLD = {"scene_splitter.py": "old = 1\n", "process_videos.py": "old = 1\n", "gui.py": "old = 1\n",
       "version.py": '__version__ = "1.0.0"\n', "episode_lists/a_episodes.csv": "a,1\n",
       "episode_lists/b_episodes.csv": "b,1\n", "same.txt": "same\n"}
NEW = {**OLD, "scene_splitter.py": "new = 2\n", "version.py": '__version__ = "1.2.0"\n',
       "episode_lists/a_episodes.csv": "a,2\n", "episode_lists/b_episodes.csv": "b,2\n",
       "extra/added.py": "added = 1\n", "input_videos/.gitkeep": "x", "settings.json": "{}"}


def blob(text):
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def make_zip(files, top="App_v1.2.0/"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(top + name, text)
    return buf.getvalue()


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.routes = {}
        routes = self.routes

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = routes.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = tmp.name
        for name, text in OLD.items():
            self.write(name, text)
        self.write("episode_lists/b_episodes.csv", "b,mine\n")
        self.write("settings.json", '{"mine": 1}')
        self.routes["/git/trees/v1.0.0?recursive=1"] = json.dumps(
            {"tree": [{"path": n, "type": "blob", "sha": blob(t)} for n, t in OLD.items()]}).encode()

    def write(self, name, text):
        path = os.path.join(self.app, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.app, *name.split("/"))) as f:
            return f.read()

    def publish(self, data, tag="v1.2.0", sha=None):
        self.routes["/app.zip"] = data
        self.routes["/releases/latest"] = json.dumps({
            "tag_name": tag, "body": "notes", "html_url": "https://example.com",
            "zipball_url": self.url + "/source.zip",
            "assets": [{"name": "App.zip", "browser_download_url": self.url + "/app.zip",
                        "digest": "sha256:" + (sha or hashlib.sha256(data).hexdigest())}]}).encode()
        return updater.check_for_update("1.0.0", self.url)

    def install(self, release):
        return updater.install_update(release, app_dir=self.app, current="1.0.0", api_url=self.url)

    def assert_unchanged(self):
        self.assertEqual(self.read("scene_splitter.py"), OLD["scene_splitter.py"])
        self.assertEqual(self.read("version.py"), OLD["version.py"])
        self.assertFalse(os.path.exists(os.path.join(self.app, "extra", "added.py")))

    def test_versions(self):
        v = updater.parse_version
        self.assertGreater(v("v1.10.0"), v("1.9.9"))
        self.assertEqual(v("v1.1"), v("1.1.0"))
        self.assertEqual(v("nightly"), ())
        self.publish(make_zip(NEW))
        self.assertIsNone(updater.check_for_update("1.2.0", self.url))
        self.assertIsNone(updater.check_for_update("2.0", self.url))

    def test_offline(self):
        with self.assertRaises(updater.UpdateError):
            updater.check_for_update("1.0.0", self.url + "/nothing")

    def test_install(self):
        result = self.install(self.publish(make_zip(NEW)))
        self.assertEqual(self.read("scene_splitter.py"), "new = 2\n")
        self.assertEqual(self.read("extra/added.py"), "added = 1\n")
        self.assertEqual(self.read("episode_lists/a_episodes.csv"), "a,2\n")     # untouched: updated
        self.assertEqual(self.read("episode_lists/b_episodes.csv"), "b,mine\n")  # edited: kept
        self.assertEqual(result["kept"], ["episode_lists/b_episodes.csv"])
        self.assertEqual(self.read("settings.json"), '{"mine": 1}')
        self.assertFalse(os.path.exists(os.path.join(self.app, "input_videos")))
        backup = os.path.join(self.app, "backups")
        with open(os.path.join(backup, os.listdir(backup)[0], "scene_splitter.py")) as f:
            self.assertEqual(f.read(), "old = 1\n")

    def test_edited_lists_are_kept_when_origin_is_unknown(self):
        del self.routes["/git/trees/v1.0.0?recursive=1"]
        self.assertEqual(len(self.install(self.publish(make_zip(NEW)))["kept"]), 2)

    def test_rejected_downloads_change_nothing(self):
        broken = {**NEW, "gui.py": "def (:\n"}
        partial = {k: v for k, v in NEW.items() if k != "gui.py"}
        for name, data, kwargs in (
                ("checksum", make_zip(NEW), {"sha": "0" * 64}),
                ("not a zip", b"<html>", {}),
                ("syntax error", make_zip(broken), {}),
                ("missing file", make_zip(partial), {}),
                ("mislabeled", make_zip(NEW), {"tag": "v1.3.0"}),
                ("path traversal", make_zip({**NEW, "../../evil.py": "x = 1"}), {}),
                ("drive path", make_zip({**NEW, "C:/evil.py": "x = 1"}), {})):
            with self.subTest(name), self.assertRaises(updater.UpdateError):
                self.install(self.publish(data, **kwargs))
            self.assert_unchanged()

    def test_failed_install_is_rolled_back(self):
        release = self.publish(make_zip(NEW))
        real = os.replace

        def fail_on_version(src, dst):
            if dst.endswith("version.py"):
                raise PermissionError("in use")
            real(src, dst)
        with mock.patch("updater.os.replace", fail_on_version), \
                self.assertRaises(updater.UpdateError):
            self.install(release)
        self.assert_unchanged()
        self.assertEqual(self.read("episode_lists/a_episodes.csv"), "a,1\n")

    def test_git_checkout_is_refused(self):
        os.mkdir(os.path.join(self.app, ".git"))
        with self.assertRaises(updater.UpdateError):
            self.install(self.publish(make_zip(NEW)))
        self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
