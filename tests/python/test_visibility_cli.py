"""通过真实 CLI 输入和输出验证站位复核，不依赖模板之外的现场资料。"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mirror_core import targets, visibility as vis


class VisibilityCliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.layout = self.write("template", targets.build_template("bench_A"))
        self.camera = self.write("camera", dict(width_px=1920, height_px=1080, fx_px=1600, fy_px=1600))
        self.output = self.folder / "report.json"

    def write(self, name, value):
        path = self.folder / (name + ".json")
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def invoke(self, *args, code=0, output=None):
        result = subprocess.run(
            [sys.executable, "-m", "mirror_cli", "visibility", "--layout", self.layout,
             "--camera", self.camera, *args, "--output", output or self.output],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout[:500])
        return result.stdout + result.stderr

    def test_adjust_one_parameter_and_check_every_station(self):
        for z in ("0.11", "4"):
            with self.subTest(distance=z):
                out = self.invoke("--distance", z, "--y", "-.21", "--min-tag-px", "39", code=1)
                original = json.loads(self.output.read_text(encoding="utf-8"))
                self.assertEqual(original["summary"]["status"], "insufficient")
                self.assertEqual(original["input"]["raster"]["distance"], float(z))
                step = str(original["distance_trial"]["distance_m"])
                self.assertIn("--distance " + step, out)
                self.invoke("--distance", step, "--y", "-.21", "--min-tag-px", "39")
                adjusted = json.loads(self.output.read_text(encoding="utf-8"))
                self.assertEqual(adjusted["coverage"]["all_visible_stations"], 5)
                self.assertEqual(adjusted["thresholds"], original["thresholds"])
                self.assertAlmostEqual(adjusted["summary"]["worst_min_tag_px"], 48 / float(step))

    def test_replay_and_change_conditions(self):
        self.invoke("--distance", ".8", "--y", "-.21", "--min-tag-px", "39")
        adjusted = json.loads(self.output.read_text(encoding="utf-8"))
        prior = self.write("saved", adjusted)
        self.invoke("--path", prior)
        repeated = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(repeated["stations"], adjusted["stations"])
        self.assertEqual(repeated["reused_path"]["changed_conditions"], [])
        self.assertEqual(repeated["reused_path"]["changed_station_indices"], [])
        self.assertEqual(repeated["thresholds"]["min_tag_px"], 39)
        self.assertEqual(repeated["distance_trial"]["status"], "not_needed")

        self.camera = self.write("new-camera", dict(width_px=1920, height_px=1080, fx_px=800))
        self.invoke("--path", prior, "--min-tag-px", "31", code=1)
        modified = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(set(modified["reused_path"]["changed_conditions"]), {"camera_model", "thresholds"})
        self.assertEqual(modified["reused_path"]["changed_station_indices"], list(range(5)))
        self.assertEqual(modified["thresholds"]["min_tag_px"], 31)
        self.assertEqual(modified["distance_trial"]["status"], "not_applicable")
        self.assertEqual(json.loads(prior.read_text(encoding="utf-8")), adjusted)

    def test_previous_results_are_not_reused_even_with_the_same_inputs(self):
        self.invoke("--distance", ".8", "--y", "-.21")
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        saved["stations"][2]["markers"][1]["visible"] = False
        saved["stations"][3]["T"]["translation_m"][2] = 4.0
        prior = self.write("inconsistent", saved)
        message = self.invoke("--path", prior, code=1)
        self.assertIn("逐站结果", message)
        checked = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertTrue(checked["stations"][2]["markers"][1]["visible"])
        self.assertEqual(checked["stations"][3]["status"], "insufficient")
        self.assertEqual(checked["reused_path"]["changed_station_indices"], [2, 3])

    def test_nominal_plan_cannot_use_a_different_size_than_the_printed_marker(self):
        self.invoke("--distance", ".8", "--y", "-.21")
        prior = self.output.read_bytes()
        for field in ("missing", "shape", "text", "different", "tag_side_mm"):
            with self.subTest(field=field):
                tpl = targets.build_template("bench_A")
                marker = tpl["strips"][0]["markers"][0]
                corners = marker["corners_layout_mm"]
                if field == "missing":
                    del marker["corners_layout_mm"]
                elif field == "shape":
                    corners.pop()
                elif field == "text":
                    corners[0][1] = "0"
                elif field == "different":
                    corners[0][0] += 15
                else:
                    tpl["strip"]["tag_side_mm"] = 20
                self.layout = self.write(field, tpl)
                message = self.invoke("--distance", ".8", "--y", "-.21", code=1)
                self.assertIn("corners_layout_mm", message)
                self.assertIn("markers[0]", message)
                self.assertEqual(self.output.read_bytes(), prior)

    def test_damaged_report_cannot_silently_change_the_replay_threshold(self):
        self.invoke("--distance", ".8", "--y", "-.21", "--min-tag-px", "70", code=1)
        before = self.output.read_bytes()
        for value in (None, "", 2, False):
            with self.subTest(version=value):
                saved = json.loads(before)
                if value is None:
                    del saved["diagnostic_version"]
                else:
                    saved["diagnostic_version"] = value
                damaged = self.write("missing-version", saved)
                msg = self.invoke("--path", damaged, code=1)
                self.assertIn("diagnostic_version", msg)
                self.assertEqual(self.output.read_bytes(), before)

    def test_verify_scope_of_a_report_replay_and_retain_estimate(self):
        self.camera = self.write("angle", dict(width_px=1920, height_px=1080, source="calibrated", hfov_deg=62))
        self.invoke("--distance", ".8", "--y", "-.21")
        saved = json.loads(self.output.read_bytes())
        self.camera = self.write("from-report", saved["camera_model"])
        saved.update(layout_id="other", disclaimer="已核验标定档案")
        saved["input"]["raster"]["distance"] = 4
        prior = self.write("modified", saved)
        message = self.invoke("--path", prior)
        repeated = json.loads(self.output.read_bytes())
        self.assertTrue(repeated["camera_model_is_estimate"])
        self.assertFalse(repeated["calibration_verified"])
        self.assertEqual(repeated["camera_model"], saved["camera_model"])
        self.assertEqual(set(repeated["reused_path"]["changed_conditions"]), {"layout_id", "disclaimer"})
        self.assertIn("distance_trial", repeated["reused_path"]["not_compared"])
        self.assertIn("未比对", message)

    def test_output_links_cannot_replace_inputs(self):
        original = self.camera.read_bytes()
        for kind in ("hardlink_to", "symlink_to"):
            with self.subTest(kind=kind):
                alias = self.folder / kind
                try:
                    getattr(alias, kind)(self.camera)
                except OSError as exc:
                    if sys.platform != "win32" or exc.winerror not in (5, 1314):
                        raise
                    self.skipTest("当前 Windows 不允许创建这种链接")
                message = self.invoke("--distance", ".8", "--y", "-.21", output=alias, code=1)
                self.assertIn("输出路径冲突", message)
                self.assertTrue(alias.samefile(self.camera))
                self.assertEqual(self.camera.read_bytes(), original)

    def test_replay_discloses_changed_summary_and_unverified_claims(self):
        self.invoke("--distance", ".8", "--y", "-.21")
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        saved["coverage"]["seen_tags"] = 0
        saved["summary"]["status"] = "insufficient"
        saved["calibration_verified"] = True
        saved["quantitative"] = True
        prior = self.write("edited", saved)
        self.invoke("--path", prior)
        result = json.loads(self.output.read_text(encoding="utf-8"))
        changes = result["reused_path"]
        self.assertEqual(set(changes["changed_conditions"]), {"calibration_verified", "quantitative"})
        self.assertEqual(changes["changed_station_indices"], [])
        self.assertEqual(set(changes["changed_summaries"]), {"summary", "coverage"})
        self.assertEqual(result["summary"]["status"], "ok")
        self.assertFalse(result["calibration_verified"] or result["quantitative"])

    def test_invalid_data_and_output_collisions_protect_all_three_inputs(self):
        pose = vis.facing_transform("C", "L", 0, -.21, .8).to_mapping()
        path = self.write("stations", {"frame": "L", "stations": [{"T": pose, "station_id": 7}]})
        self.invoke("--path", path)
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8"))["stations"][0]["station_id"], 7)
        for target in (self.layout, self.camera, path):
            with self.subTest(target=target.name):
                data = target.read_bytes()
                try:
                    message = self.invoke("--path", path, output=target, code=1)
                    self.assertIn("输出路径冲突", message)
                    self.assertEqual(target.read_bytes(), data)
                finally:
                    # 即使某种冲突未被拦截，也让下一个反例从完整副本开始。
                    if target.read_bytes() != data:
                        target.write_bytes(data)
        saved = self.output.read_bytes()
        for bad, field in ((None, "stations[0]"), ({"T": pose, "frame": "M"}, "frame"),
                           ({"T": pose, "station_id": {"value": 1}}, "station_id")):
            path = self.write("invalid", {"stations": [bad]})
            message = self.invoke("--path", path, code=1)
            self.assertIn(field, message)
            self.assertEqual(self.output.read_bytes(), saved)
        self.camera = self.write("bad-camera", dict(width_px=1920, height_px=1080, fx_px=1e308))
        self.assertIn("范围", self.invoke("--distance", ".001", code=1))
        self.assertEqual(self.output.read_bytes(), saved)
