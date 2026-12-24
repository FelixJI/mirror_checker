"""通过临时任务库、真实 ZIP 和环回 HTTP 对照从原帧到离线报告的路径。"""

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mirror_cli.workbench import Handler, Workbench
from mirror_core.contracts import ContractError
from mirror_core.jobs import Jobs, example, report_zip

from .test_calibration_profile import BASE_DIR, _rewrite_full, gray_session
from .util import fixture_bytes, read_entries


def two_attempts():
    """第二次用相同帧号，黑白画面均只有一个 255 像素，其他位置为 0。"""
    data = gray_session([0, 255])
    entries = read_entries(data)
    target = BASE_DIR.rsplit("/", 1)[0] + "/A002"
    attempt = json.loads(entries[BASE_DIR + "/attempt.json"])
    attempt["attempt_id"] = "A002"
    files = {target + "/observations.json": entries[BASE_DIR + "/observations.json"]}
    for frame in attempt["frames"]:
        files[target + "/" + frame["file"]] = bytes([255]) + bytes(64 * 48 - 1)
    files[target + "/attempt.json"] = json.dumps(attempt).encode()

    def patch(session):
        attempts = session["patches"][0]["attempts"]
        attempts.append(dict(attempts[0], attempt_id="A002", path=target + "/attempt.json"))

    return _rewrite_full(data, files, session_patch=patch)


class CaptureWorkbenchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = Jobs(self.root)
        self.data = two_attempts()
        self.ident = self.process(self.data)

    def process(self, data):
        ident = self.jobs.submit(data)
        self.jobs.process(ident)
        return ident

    def test_reopen_reuse_and_read_cli_export(self):
        source = self.root / "capture.zip"
        source.write_bytes(self.data)
        command = [sys.executable, "-m", "mirror_cli", "solve", str(source), "--output", str(self.root)]
        result = subprocess.run(command, text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(0, result.returncode, result.stderr)
        reopened = Jobs(self.root)
        self.assertEqual([self.ident], [j["job_id"] for j in reopened.list()])
        self.assertEqual({"attempts": 2, "frames": 4, "capture_status": "complete"},
                         reopened.list(summaries=True)[0]["capture_hint"])
        report = reopened.report(self.ident)
        review = report["capture_review"]
        self.assertEqual(("inspection_only", "diagnostic", False),
                         (report["status"], report["support_status"], report["quantitative"]))
        self.assertNotIn("observation", report)
        self.assertEqual(("retake", 2, 1, 6142, 2),
                         (review["action"], review["pairs"], review["unchanged_pairs"],
                          review["y_zero_pixels"], review["y_full_scale_pixels"]))
        self.assertEqual(1, review["first_unchanged_pair"]["attempt_index"])
        archive = read_entries((self.root / self.ident / "report.zip").read_bytes())
        self.assertEqual({"report.json", "report.html"}, set(archive))
        self.assertEqual(report, json.loads(archive["report.json"]))
        for value in (review["title"], review["next_step"], review["limits"], "第 2 次尝试", "P0001 / A002", "raw8-1"):
            self.assertIn(value, result.stdout)
            self.assertIn(value, archive["report.html"].decode())
        self.assertEqual("A002", reopened.capture_frames(self.ident)[2]["attempt_id"])
        self.assertFalse((self.root / self.ident / "result.json").exists())

    def test_lower_white_mean_in_offline_report_is_an_observation_only(self):
        data = gray_session([0, 255])
        entries = read_entries(data)
        frames = json.loads(entries[BASE_DIR + "/attempt.json"])["frames"]
        files = {BASE_DIR + "/" + frame["file"]: bytes([value]) * (64 * 48)
                 for frame, value in zip(frames, [235, 16])}
        report = self.jobs.report(self.process(_rewrite_full(data, files)))
        self.assertEqual("review", report["capture_review"]["action"])
        page = read_entries(report_zip(report))["report.html"].decode()
        self.assertIn("白帧均值低于黑帧", page)
        self.assertIn("P0001 / A001", page)
        self.assertIn("235.00", page)
        self.assertIn("16.00", page)

    def test_loopback_switching_attempts_and_no_source_paths_from_client(self):
        other = self.process(fixture_bytes())
        sim = self.process(example("plane"))
        with Workbench(("127.0.0.1", 0), Handler) as server:
            server.jobs = Jobs(self.root)
            base = f"http://127.0.0.1:{server.server_port}/"
            url = base + self.ident + "/capture"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(url, timeout=5) as res:
                    rows = json.load(res)
                self.assertEqual([("A001", 0), ("A001", 1), ("A002", 0), ("A002", 1)],
                                 [(r["attempt_id"], r["frame_index"]) for r in rows])
                entries = read_entries(self.data)
                for i in (3, 0, 1, 2):
                    with urlopen(f"{url}/{i}.raw8", timeout=5) as res:
                        self.assertEqual("application/octet-stream", res.headers.get_content_type())
                        self.assertEqual("no-store", res.headers["Cache-Control"])
                        self.assertEqual(entries[rows[i]["path"]], res.read())
                for path in (url + "/4.raw8", url + "/-1.raw8", url + "/attempt.json",
                             base + sim + "/capture", base + sim + "/capture/0.raw8"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(path, timeout=5)
                    with error.exception as res:
                        self.assertIn(res.code, (400, 404))
                for link in (url, url + "/0.raw8"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(link, headers={"Origin": "https://example.org"}), timeout=5)
                    with error.exception as res:
                        self.assertEqual(403, res.code)
                for a, b in ((other, self.ident), (self.ident, other)):
                    with urlopen(f"{base}compare/{a}/{b}", timeout=5) as res:
                        pair = json.load(res)
                    self.assertIsNone(pair["delta"])
                    self.assertEqual(a, pair["baseline"]["job_id"])
                    self.assertEqual(b, pair["current"]["job_id"])
            finally:
                server.shutdown()
                thread.join()

    def replace(self, report):
        with closing(sqlite3.connect(self.jobs.db)) as db, db:
            db.execute("UPDATE jobs SET report=? WHERE id=?", (json.dumps(report).encode(), self.ident))

    def must_reject(self, other):
        for read in (self.jobs.report, self.jobs.capture_frames, lambda i: self.jobs.capture_frame(i, 0),
                     lambda i: self.jobs.compare(other, i)):
            with self.assertRaisesRegex(ContractError, "请"):
                read(self.ident)

    def test_cache_never_masks_source_replacement_or_missing_input(self):
        original = self.jobs.report(self.ident)
        other = self.process(fixture_bytes())
        digest = original["input"]["session_sha256"]
        self.jobs.capture_frame(self.ident, 0)
        for data in (fixture_bytes(), None):
            with closing(sqlite3.connect(self.jobs.db)) as db, db:
                if data is not None:
                    db.execute("UPDATE sources SET data=? WHERE digest=?", (data, digest))
                else:
                    db.execute("DELETE FROM sources WHERE digest=?", (digest,))
            self.must_reject(other)
            with self.assertRaisesRegex(ContractError, "原包"):
                self.jobs.read(self.ident, "source")
            self.assertEqual(18, self.jobs.report(other)["source"]["frames"])

    def test_report_changes_do_not_authorize_advice_or_frame_access(self):
        original = self.jobs.report(self.ident)
        other = self.process(fixture_bytes())
        for section, key, value in (
            ("capture_review", "action", "review"), ("capture_review", "unchanged_pairs", True),
            ("capture_review", "next_step", "立即重采"), ("capture_review", "version", "later"),
            ("source", "session_id", "another"), ("source", "capture_status", "aborted"),
            ("source", "device_id", "other-device"), ("source", "layout_id", "other-layout"),
        ):
            with self.subTest(key=key):
                changed = deepcopy(original)
                changed[section][key] = value
                self.replace(changed)
                self.must_reject(other)
        del original["capture_review"]
        self.replace(original)
        self.must_reject(other)

        # 旧版本没有这些登记字段。可以读回归档，但不能臆造复核结果。
        for key in ("device_config_hash", "recipe_id", "device_id", "layout_id"):
            del original["source"][key]
        original["reason"] = "仅完成会话契约检查，实测光学求解待 G0"
        self.replace(original)
        self.assertEqual(original, self.jobs.report(self.ident))
        self.assertIsNone(self.jobs.compare(self.ident, other)["delta"])
        with self.assertRaises(ContractError):
            self.jobs.capture_frames(self.ident)

    def test_empty_interrupted_record_and_html_escaping(self):
        data = _rewrite_full(self.data, {k: None for k in read_entries(self.data) if k.startswith("patches/")},
                             session_patch=lambda s: s.update(patches=[], capture_status="collecting",
                                                              session_id="<h2>other</h2>"))
        job = self.process(data)
        report = self.jobs.report(job)
        self.assertEqual("wait", report["capture_review"]["action"])
        self.assertEqual([], self.jobs.capture_frames(job))
        with self.assertRaises(ContractError):
            self.jobs.capture_frame(job, 0)
        page = read_entries(report_zip(report))["report.html"].decode()
        self.assertNotIn("<h2>other</h2>", page)
        self.assertIn("&lt;h2&gt;other&lt;/h2&gt;", page)
