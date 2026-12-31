"""Run large_upload.py against a fake YouTube server that drops, refuses and expires uploads."""
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import large_upload

CHUNK = 256 * 1024


class FakeYouTube(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=None, **headers):
        data = json.dumps(body or {}).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        s = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/token":
            return self.reply(400, {"error": "invalid_grant"}) if s.bad_login else self.reply(200, {"access_token": "T"})
        assert self.headers["Authorization"] == "Bearer T"
        if s.refuse_start:
            return self.reply(400, {"error": {"errors": [{"reason": s.refuse_start}]}})
        s.sessions.append(dict(meta=json.loads(body), size=int(self.headers["X-Upload-Content-Length"]), data=b""))
        self.reply(200, Location=f"http://127.0.0.1:{s.server_port}/s/{len(s.sessions) - 1}")

    def do_PUT(self):
        s = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        number = int(self.path.rsplit("/", 1)[1])
        event = s.events.pop(0) if s.events else "ok"
        if event == "expire":
            return self.reply(404)
        session = s.sessions[number]
        if event != "refuse" and body:
            start = int(re.match(r"bytes (\d+)-", self.headers["Content-Range"]).group(1))
            assert start == len(session["data"]), "gap or repeated bytes"
            session["data"] += body[: len(body) // 2 // CHUNK * CHUNK] if event == "half" else body
        if event in ("drop", "refuse"):
            self.close_connection = True
            return self.connection.close()
        if event == "503":
            return self.reply(503)
        if len(session["data"]) == session["size"]:
            return self.reply(200, {"id": f"video{number}"})
        got = len(session["data"])
        self.reply(308, **({"Range": f"bytes=0-{got - 1}"} if got else {}))


class LargeUploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.large, self.done = os.path.join(self.tmp, "Large"), os.path.join(self.tmp, "Complete")
        os.mkdir(self.large), os.mkdir(self.done)
        self.state, self.db = os.path.join(self.tmp, "state.json"), os.path.join(self.tmp, "sjva.db")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE youtube_upload_setting (key TEXT, value TEXT)")
            db.executemany("INSERT INTO youtube_upload_setting VALUES (?, ?)", dict(
                client_id="i", client_secret="s", refresh_token="r", category_id="22", privacy_status="private").items())
        self.server = HTTPServer(("127.0.0.1", 0), FakeYouTube)
        self.server.handle_error = lambda *args: None  # 일부러 끊은 연결의 오류 출력은 숨김
        self.server.events, self.server.sessions = [], []
        self.server.bad_login = self.server.refuse_start = None
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        base = f"http://127.0.0.1:{self.server.server_port}"
        patch = mock.patch.multiple(large_upload, TOKEN_URL=base + "/token", UPLOAD_URL=base + "/upload",
                                    CHUNK=CHUNK, WAIT=0, TIMEOUT=5)
        patch.start()
        self.addCleanup(patch.stop)

    def video(self, name, size=CHUNK * 4 + 123):
        data = os.urandom(size)
        with open(os.path.join(self.large, name), "wb") as f:
            f.write(data)
        return data

    def run_upload(self, *events, minutes=1):
        self.server.events = list(events)
        self.err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.err):
            return large_upload.upload_folder(self.large, self.done, self.db, self.state, minutes)

    def saved(self):
        with open(self.state) as f:
            return json.load(f)

    def test_uploads_one_video_with_title_and_privacy(self):
        data = self.video("[261222] IMG_9659.MOV")
        self.assertEqual(self.run_upload(), (1, 0))
        session, = self.server.sessions
        self.assertEqual(session["data"], data)
        self.assertRegex(session["meta"]["snippet"]["title"], r"^\[261222\] IMG_9659_\d{4}-\d\d-\d\d_\d{6}$")
        self.assertEqual(session["meta"]["status"]["privacyStatus"], "private")
        self.assertEqual(os.listdir(self.done), ["[261222] IMG_9659.MOV"])
        self.assertEqual((os.listdir(self.large), self.saved()), ([], {}))

    def test_continues_after_drops_and_server_errors(self):
        data = self.video("a.MOV")
        self.assertEqual(self.run_upload("ok", "ok", "drop", "refuse", "ok", "503", "ok", "half"), (1, 0))
        self.assertEqual([s["data"] for s in self.server.sessions], [data])

    def test_next_run_resumes_the_same_upload(self):
        data = self.video("a.MOV")
        self.assertEqual(self.run_upload("ok", "ok", "ok", *["refuse"] * 20), (0, 1))
        self.assertEqual(os.stat(self.state).st_mode & 0o777, 0o600)
        self.assertEqual(self.run_upload(), (1, 0))
        self.assertEqual([s["data"] for s in self.server.sessions], [data])

    def test_lost_final_reply_does_not_upload_twice(self):
        self.video("a.MOV", CHUNK)
        self.assertEqual(self.run_upload("ok", "drop"), (1, 0))
        self.assertEqual(len(self.server.sessions), 1)

    def test_failed_move_does_not_upload_twice(self):
        self.video("a.MOV")
        with mock.patch.object(large_upload.os, "replace", side_effect=self.fail_move(os.replace)):
            self.assertEqual(self.run_upload(), (0, 1))
        self.assertEqual(self.run_upload(), (1, 0))
        self.assertEqual(len(self.server.sessions), 1)

    def fail_move(self, real):
        def replace(src, dst):
            if dst.startswith(self.done):
                raise OSError("disk")
            return real(src, dst)
        return replace

    def test_expired_address_starts_over(self):
        data = self.video("a.MOV")
        self.assertEqual(self.run_upload("ok", "expire"), (1, 0))
        self.assertEqual(self.server.sessions[1]["data"], data)

    def test_time_limit_keeps_progress(self):
        self.video("a.MOV")
        self.assertEqual(self.run_upload(minutes=0), (0, 1))
        self.assertIn("a.MOV", self.saved())
        self.assertEqual(self.run_upload(), (1, 0))
        self.assertEqual(len(self.server.sessions), 1)

    def test_quota_and_login_errors_stop_without_leaking(self):
        self.video("a.MOV"), self.video("b.MOV")
        self.server.refuse_start = "uploadLimitExceeded"
        self.assertEqual(self.run_upload(), (0, 2))
        self.assertEqual(self.err.getvalue().count("uploadLimitExceeded"), 1)
        self.server.bad_login = True
        self.assertEqual(self.run_upload(), (0, 2))
        self.assertIn("invalid_grant", self.err.getvalue())

    def test_one_bad_video_does_not_block_the_next(self):
        self.video("a.MOV"), self.video("b.MOV")
        self.assertEqual(self.run_upload("expire", "expire"), (1, 1))
        self.assertEqual(os.listdir(self.done), ["b.MOV"])


if __name__ == "__main__":
    unittest.main()
