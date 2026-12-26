import contextlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from pulse import ConfigError, Result, Target, check, load_config, open_db, parse_config, record, report

ROOT = Path(__file__).resolve().parents[1]


class LocalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        server.paths.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/never")
            self.end_headers()
        elif self.path == "/slow":
            time.sleep(0.4)
            try:
                self.send_response(200)
                self.end_headers()
            except OSError:
                pass
        else:
            self.send_response(server.status)
            self.end_headers()

    def log_message(self, *_):
        pass


class LocalHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.server.status = 200
        self.server.paths = []

    def test_success_and_latency(self):
        result = check(Target("local", self.base + "/", 2, (200,)))
        self.assertTrue(result.up)
        self.assertEqual(result.status, 200)
        self.assertGreaterEqual(result.latency_ms, 0)
        self.assertIsNone(result.error)

    def test_unexpected_status(self):
        self.server.status = 503
        result = check(Target("local", self.base + "/", 2, (200,)))
        self.assertFalse(result.up)
        self.assertEqual(result.status, 503)
        self.assertIn("503", result.error)

    def test_custom_expected_status(self):
        self.server.status = 204
        result = check(Target("local", self.base + "/", 2, (200, 204)))
        self.assertTrue(result.up)

    def test_no_redirect(self):
        result = check(Target("local", self.base + "/redirect", 2, (302,)))
        self.assertTrue(result.up)
        self.assertEqual(result.status, 302)
        self.assertEqual(self.server.paths, ["/redirect"])

    def test_timeout(self):
        result = check(Target("slow", self.base + "/slow", 0.1, (200,)))
        self.assertFalse(result.up)
        self.assertIsNone(result.status)
        self.assertIsNotNone(result.error)

    def test_connection_refused(self):
        # A bound but non-listening local socket reserves the port without a race.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            target = Target("offline", f"http://127.0.0.1:{sock.getsockname()[1]}", 1, (200,))
            result = check(target)
        self.assertFalse(result.up)
        self.assertIsNone(result.status)
        self.assertIsNotNone(result.error)

    def test_actual_cli_outage_recovery_and_report(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            config = path / "config.json"
            config.write_text(json.dumps({"targets": [{"name": "Demo", "url": self.base + "/"}]}),
                              encoding="utf-8")
            db = path / "history.sqlite3"
            command = [sys.executable, str(ROOT / "pulse.py"), "--db", str(db)]

            def run(*args):
                return subprocess.run(command + list(args), capture_output=True, text=True, timeout=10)

            def check_once():
                return run("run", "--config", str(config), "--once")

            healthy = check_once()
            self.assertEqual(healthy.returncode, 0, healthy.stderr)
            self.assertIn("UP 'Demo' HTTP=200", healthy.stdout)
            self.server.status = 503
            outage = check_once()
            self.assertEqual(outage.returncode, 1, outage.stderr)
            self.assertIn("ALERT OUTAGE", outage.stdout)
            repeat = check_once()
            self.assertEqual(repeat.returncode, 1)
            self.assertNotIn("ALERT OUTAGE", repeat.stdout)
            self.server.status = 200
            recovery = check_once()
            self.assertEqual(recovery.returncode, 0)
            self.assertIn("ALERT RECOVERY", recovery.stdout)
            history = run("report", "--hours", "1")
            self.assertEqual(history.returncode, 0)
            self.assertIn("checks=4 up=2 down=2 availability=50.00%", history.stdout)
            self.assertIn("latest=UP HTTP=200", history.stdout)
            events = run("events")
            self.assertEqual(events.returncode, 0)
            self.assertEqual(events.stdout.count("OUTAGE"), 1)
            self.assertEqual(events.stdout.count("RECOVERY"), 1)


    def test_multiple_targets_report_independent_health(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            config = path / "config.json"
            config.write_text(json.dumps({"workers": 2, "targets": [
                {"name": "Expected redirect", "url": self.base + "/redirect",
                 "expected_status": [302]},
                {"name": "Failed endpoint", "url": self.base + "/",
                 "expected_status": [200]},
            ]}), encoding="utf-8")
            db = path / "history.sqlite3"
            self.server.status = 503
            result = subprocess.run(
                [sys.executable, str(ROOT / "pulse.py"), "--db", str(db),
                 "run", "--config", str(config), "--once"],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("UP 'Expected redirect' HTTP=302", result.stdout)
            self.assertIn("DOWN 'Failed endpoint' HTTP=503", result.stdout)
            self.assertEqual(result.stdout.count("ALERT OUTAGE"), 1)
            with sqlite3.connect(db) as connection:
                rows = connection.execute(
                    "SELECT target, up, http_status FROM checks ORDER BY target").fetchall()
                self.assertEqual(rows, [("Expected redirect", 1, 302),
                                        ("Failed endpoint", 0, 503)])
                self.assertEqual(connection.execute("SELECT count(*) FROM events").fetchone()[0], 1)

    def test_invalid_config_exit_code_and_no_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            config = path / "broken.json"
            config.write_text("{", encoding="utf-8")
            db = path / "unused.sqlite3"
            result = subprocess.run(
                [sys.executable, str(ROOT / "pulse.py"), "--db", str(db),
                 "run", "--config", str(config), "--once"],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("ERROR:", result.stderr)
            self.assertFalse(db.exists())


class ConfigTests(unittest.TestCase):
    def raw(self):
        return {"targets": [{"name": "example", "url": "https://example.test/health"}]}

    def test_defaults(self):
        config = parse_config(self.raw())
        self.assertEqual(config.interval, 60)
        self.assertEqual(config.workers, 4)
        self.assertEqual(config.targets[0].timeout, 5)
        self.assertEqual(config.targets[0].expected, (200,))

    def test_override(self):
        raw = self.raw()
        raw.update(interval_seconds=2, timeout_seconds=2, workers=1)
        raw["targets"][0].update(timeout_seconds=3, expected_status=[200, 204])
        config = parse_config(raw)
        self.assertEqual(config.interval, 2)
        self.assertEqual(config.workers, 1)
        self.assertEqual(config.targets[0].timeout, 3)
        self.assertEqual(config.targets[0].expected, (200, 204))

    def test_bad_urls(self):
        for url in ("file:///etc/passwd", "https://alice:secret@example.test/",
                    "http://example.test/#section", "http://example.test:65536/",
                    "http://example.test:0/", "http://", "http://example.test/\n",
                    "http://example.test/café"):
            raw = self.raw()
            raw["targets"][0]["url"] = url
            with self.subTest(url=url), self.assertRaises(ConfigError):
                parse_config(raw)

    def test_duplicate_names(self):
        raw = self.raw()
        raw["targets"].append(raw["targets"][0].copy())
        with self.assertRaises(ConfigError):
            parse_config(raw)

    def test_invalid_values(self):
        for patch in ({"interval_seconds": 0}, {"timeout_seconds": float("nan")},
                      {"workers": 0}, {"workers": True}, {"targets": []},
                      {"unknown": "key"}):
            raw = dict(self.raw(), **patch)
            with self.subTest(patch=patch), self.assertRaises(ConfigError):
                parse_config(raw)

    def test_invalid_status(self):
        for expected in ([], "200", [200, 200], [True], [600], [200.0]):
            raw = self.raw()
            raw["targets"][0]["expected_status"] = expected
            with self.subTest(expected=expected), self.assertRaises(ConfigError):
                parse_config(raw)

    def test_load_invalid_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = open_db(Path(":memory:"))

    def tearDown(self):
        self.db.close()

    def result(self, up, url="http://example.test", timestamp=None):
        return Result("example", url, timestamp if timestamp is not None else time.time(),
                      up, 200 if up else 503, 10, None if up else "unexpected HTTP status 503")

    def test_first_failure_alert_repeat_recovery(self):
        self.assertEqual(record(self.db, self.result(False)), "OUTAGE")
        self.assertIsNone(record(self.db, self.result(False)))
        self.assertEqual(record(self.db, self.result(True)), "RECOVERY")
        self.assertIsNone(record(self.db, self.result(True)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], 2)

    def test_name_changed_url_separate_history(self):
        self.assertEqual(record(self.db, self.result(False)), "OUTAGE")
        self.assertIsNone(record(self.db, self.result(True, "http://another.test")))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], 1)

    def test_window_report(self):
        record(self.db, self.result(False, timestamp=time.time() - 7200))
        record(self.db, self.result(True))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            report(self.db, hours=1)
        self.assertIn("checks=1 up=1 down=0 availability=100.00%", output.getvalue())


if __name__ == "__main__":
    unittest.main()
