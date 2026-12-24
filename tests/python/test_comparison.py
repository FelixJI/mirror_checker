"""用真实本地任务和环回 HTTP 检查归档对照的允许条件与拒绝路径。"""
from contextlib import closing
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mirror_cli.workbench import Handler, Workbench
from mirror_core.jobs import Jobs, example, pack

from .util import fixture_bytes, read_entries, rewrite


class WorkbenchStateTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "页面交互测试需要 Node.js")
    def test_restore_original_and_baseline_after_switching_directory(self):
        script = Path(__file__).resolve().parents[1] / "workbench_restore.cjs"
        subprocess.run(["node", str(script)], check=True, timeout=15)


class ComparisonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        jobs = cls.jobs = Jobs(temp.name)
        cls.data = example("cylinder_y")
        cls.baseline = jobs.submit(cls.data)
        cls.current = jobs.submit(cls.data, eye=1.5)
        jobs.process(cls.baseline)
        jobs.process(cls.current)
        cls.original = jobs.read(cls.current, "report")

        server = Workbench(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(server.server_close)
        server.jobs = jobs
        cls.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.shutdown)

    def get(self, path, **headers):
        with urlopen(Request(self.url + path, headers=headers), timeout=10) as response:
            return json.load(response)

    def rejected(self, path):
        with self.assertRaises(HTTPError) as caught:
            self.get(path)
        with caught.exception as error:
            self.assertIn(error.code, (400, 404))
            body = json.load(error)
            self.assertEqual(set(body), {"error"})
            self.assertIn("请", body["error"])

    def replace_report(self, data, job_id=None):
        with closing(sqlite3.connect(self.jobs.db)) as db, db:
            db.execute("UPDATE jobs SET report=? WHERE id=?", (data, job_id or self.current))

    def test_reopen_and_compare_distances_in_both_directions(self):
        jobs = Jobs(self.jobs.db.parent)
        self.assertEqual(jobs.submit(self.data, eye=1.5), self.current)
        self.assertNotEqual(self.baseline, self.current)
        self.assertNotIn("result_kind", jobs.list()[0])  # CLI job.json 保持原样
        row = next(item for item in self.get("/jobs") if item["job_id"] == self.current)
        self.assertEqual((row["result_kind"], row["source_label"]), ("simulation", "cylinder_y"))
        pair = self.get(f"/compare/{self.baseline}/{self.current}")
        self.assertEqual(pair["baseline"], self.get(f"/{self.baseline}/report.json"))
        self.assertEqual(pair["current"], json.loads(self.original))
        self.assertEqual(pair["changes"], ["eye_distance_m"])
        self.assertAlmostEqual(pair["baseline"]["observation"]["metrics"]["ratio"], 0.995, places=6)
        self.assertAlmostEqual(pair["current"]["observation"]["metrics"]["ratio"], 0.994, places=6)
        self.assertAlmostEqual(pair["delta"]["Mx"], 0, places=6)
        self.assertGreater(pair["delta"]["My"], 0)
        self.assertAlmostEqual(pair["delta"]["ratio_change_pp"], -0.1, places=5)
        reverse = self.get(f"/compare/{self.current}/{self.baseline}")
        self.assertEqual(reverse["delta"], {k: -v for k, v in pair["delta"].items()})
        other = jobs.submit(self.data, target=1.5)
        jobs.process(other)
        target = self.get(f"/compare/{self.baseline}/{other}")
        self.assertEqual(target["changes"], ["target_distance_m"])
        self.assertAlmostEqual(target["delta"]["ratio_change_pp"], -0.1, places=5)

    def test_different_packages_session_and_unavailable_keep_both_reports(self):
        doc = json.loads(read_entries(self.data)["station.json"])
        # 相同几何与站名，仅改 JSON 排版重新打包，也不应视为同一原包。
        for kind, offset in (("simulation", [0, 0, 0]), ("unavailable", [1, 0, 0]), ("inspection_only", None)):
            with self.subTest(kind=kind):
                if offset:
                    doc["T_M_P"]["translation_m"] = offset
                    data = pack({"station.json": json.dumps(doc).encode()})
                else:
                    data = fixture_bytes()
                other = self.jobs.submit(data)
                self.jobs.process(other)
                row = self.get("/jobs")[0]
                self.assertEqual((row["job_id"], row["result_kind"]), (other, kind))
                pair = self.get(f"/compare/{self.baseline}/{other}")
                self.assertIsNone(pair["delta"])
                self.assertEqual(pair["baseline"]["job_id"], self.baseline)
                self.assertEqual(pair["current"]["job_id"], other)
                self.assertIn("session_sha256", pair["changes"])
                self.assertIn("请", pair["reason"])
                label = "cylinder_y" if offset else pair["current"]["source"]["session_id"]
                self.assertEqual(row["source_label"], label)
                if kind == "simulation":
                    self.assertEqual(pair["changes"], ["session_sha256"])
                if kind == "unavailable":
                    self.assertIn("不可用", pair["reason"])
                if kind == "inspection_only":
                    self.assertIn("仅检查", pair["reason"])

    def test_only_distance_may_vary(self):
        for field, replacement in (("commit", "1" * 40), ("lock", "2" * 64)):
            with self.subTest(field=field), patch.object(self.jobs, field, replacement):
                other = self.jobs.submit(self.data)
                self.jobs.process(other)
                pair = self.get(f"/compare/{self.baseline}/{other}")
                self.assertIsNone(pair["delta"])
                self.assertEqual(pair["changes"], ["code_commit" if field == "commit" else "dependency_lock_sha256"])

        self.addCleanup(self.replace_report, self.original)
        for key, field, value in (("metric_version", None, "local-angular-2"),
                                  ("reference_plane", "point_m", [0, 0, 1]),
                                  ("T_M_P", "translation_m", [1, 0, 0]),
                                  ("target_axes", None, ["+Y", "+X"]),
                                  ("scene", "distance_step_m", 0.005)):
            with self.subTest(key=key):
                report = json.loads(self.original)
                obs = report["observation"]
                if field:
                    obs[key][field] = value
                else:
                    obs[key] = value
                self.replace_report(json.dumps(report).encode())
                pair = self.get(f"/compare/{self.baseline}/{self.current}")
                self.assertIn(key, pair["changes"])
                self.assertIsNone(pair["delta"])
                if key in ("reference_plane", "T_M_P"):
                    self.assertIsNone(pair["current"])
                    self.assertIn("复算", pair["reason"])
                    self.rejected(f"/{self.current}/report.json")

    def test_corrupt_or_contradictory_report_never_supplies_numbers(self):
        self.addCleanup(self.replace_report, self.original)
        path = f"/compare/{self.baseline}/{self.current}"
        for field, value in (("job_id", self.baseline), ("input.recipe_hash", "f" * 64),
                             ("parameters.eye_distance_m", 1), ("quantitative", True),
                             ("observation.scene.eye_m", [0, 0, 1]), ("observation.station_id", "plane"),
                             ("observation.metrics.actual.G_rad_per_m", [[1], [1]]),
                             ("observation.metrics.Mx", True), ("observation.metrics.My", 0),
                             ("observation.metrics.ratio_change", 0), ("observation.metrics.Mx", float("nan")),
                             ("observation.intervals.My", [1, 1]), ("observation.status", "unavailable"),
                             ("source.provenance", "device"), ("quality.active_pixels", 0),
                             ("observation.reference_plane", None)):
            with self.subTest(field=field, value=value):
                report = json.loads(self.original)
                node = report
                *keys, last = field.split(".")
                for key in keys:
                    node = node[key]
                node[last] = value
                self.replace_report(json.dumps(report).encode())
                self.rejected(path)
        self.replace_report(b"{")
        self.rejected(path)
        self.rejected(f"/{self.current}/report.json")
        self.rejected(f"/{self.current}/report.zip")
        history = {row["job_id"]: row for row in self.get("/jobs")}
        self.assertIsNone(history[self.current]["result_kind"])
        self.assertEqual(history[self.baseline]["source_label"], "cylinder_y")

    def test_overlapping_intervals_do_not_allow_metrics_from_another_distance(self):
        nearby = self.jobs.submit(self.data, eye=1.001)
        self.jobs.process(nearby)
        pair = self.get(f"/compare/{self.baseline}/{nearby}")
        self.assertAlmostEqual(pair["delta"]["ratio_change_pp"], -0.000249875, places=8)
        # 1 m 与 1.001 m 的区间重叠。四个量彼此一致，但与这份报告的光路矩阵不一致。
        report = pair["current"]
        self.addCleanup(self.replace_report, self.jobs.read(nearby, "report"), nearby)
        metrics = pair["baseline"]["observation"]["metrics"]
        for key in ("Mx", "My", "ratio", "ratio_change"):
            report["observation"]["metrics"][key] = metrics[key]
        self.replace_report(json.dumps(report).encode(), nearby)
        self.rejected(f"/compare/{self.baseline}/{nearby}")
        # 正对镜面，两次的单位视线相同。连矩阵一起拿错时还需要核对距离。
        report["observation"]["metrics"] = metrics
        self.replace_report(json.dumps(report).encode(), nearby)
        self.rejected(f"/compare/{self.baseline}/{nearby}")

    def test_constant_total_distance_still_needs_the_right_fitted_path(self):
        other = self.jobs.submit(self.data, eye=1.001, target=0.999)
        self.jobs.process(other)
        pair = self.get(f"/compare/{self.baseline}/{other}")
        self.assertAlmostEqual(pair["delta"]["ratio_change_pp"], 5e-7, places=10)
        report = pair["current"]
        self.addCleanup(self.replace_report, self.jobs.read(other, "report"), other)
        report["observation"]["metrics"] = pair["baseline"]["observation"]["metrics"]
        self.replace_report(json.dumps(report).encode(), other)
        self.rejected(f"/compare/{self.baseline}/{other}")
        self.rejected(f"/{other}/report.json")
        self.rejected(f"/{other}/report.zip")

    def test_tilted_station_needs_the_recorded_eye_for_both_rays(self):
        doc = json.loads(read_entries(self.data)["station.json"])
        c, s = math.cos(0.004), math.sin(0.004)
        doc["T_M_P"]["rotation"] = [[1, 0, 0], [0, c, -s], [0, s, c]]
        data = pack({"station.json": json.dumps(doc).encode()})
        a, b = (self.jobs.submit(data, eye=d) for d in (1, 1.001))
        for job_id in (a, b):
            self.jobs.process(job_id)
        pair = self.get(f"/compare/{a}/{b}")
        self.assertAlmostEqual(pair["delta"]["ratio_change_pp"], -0.000249861, places=8)
        self.addCleanup(self.replace_report, self.jobs.read(b, "report"), b)
        for key in ("actual", "ideal"):
            with self.subTest(key=key):
                report = json.loads(json.dumps(pair["current"]))
                report["observation"]["metrics"][key]["ray"] = pair["baseline"]["observation"]["metrics"][key]["ray"]
                self.replace_report(json.dumps(report).encode(), b)
                self.rejected(f"/compare/{a}/{b}")

    def test_matching_unknown_versions_are_readable_without_a_delta(self):
        for job_id in (self.baseline, self.current):
            self.addCleanup(self.replace_report, self.jobs.read(job_id, "report"), job_id)
            report = self.jobs.report(job_id)
            report["observation"]["metric_version"] = "future"
            self.replace_report(json.dumps(report).encode(), job_id)
        pair = self.get(f"/compare/{self.baseline}/{self.current}")
        self.assertIsNone(pair["delta"])
        self.assertIn("版本", pair["reason"])

    def test_session_label_preserved_in_download(self):
        data = fixture_bytes()
        manifest = json.loads(read_entries(data)["session.json"])
        manifest["session_id"] = "   "
        other = self.jobs.submit(rewrite(data, {"session.json": json.dumps(manifest).encode()}))
        self.jobs.process(other)
        with urlopen(self.url + f"/{other}/report.zip", timeout=10) as response:
            report = json.loads(read_entries(response.read())["report.json"])
        self.assertEqual(report["status"], "inspection_only")
        self.assertEqual(report["source"]["session_id"], "   ")
        self.assertIsNone(self.get(f"/compare/{other}/{self.current}")["delta"])

    def test_missing_pending_failed_and_wrong_origin(self):
        doc = json.loads(read_entries(self.data)["station.json"])
        doc["frames"].pop()
        failed = self.jobs.submit(pack({"station.json": json.dumps(doc).encode()}))
        for other in ("0" * 32, self.current[:8], failed):
            self.rejected(f"/compare/{self.baseline}/{other}")
        self.assertIn(failed, self.jobs.recover())
        self.jobs.process(failed)
        self.rejected(f"/compare/{failed}/{self.current}")
        row = self.get("/jobs")[0]
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["result_kind"])
        self.assertIsNone(row["source_label"])
        for header in ({"Host": "example.org"}, {"Origin": "https://example.org"}):
            with self.assertRaises(HTTPError) as caught:
                self.get(f"/compare/{self.baseline}/{self.current}", **header)
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
