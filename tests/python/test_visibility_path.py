"""整条路径要能按记录复查。像素对照直接取模板边长和焦距，不使用投影函数。"""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from mirror_core import layout, targets, visibility as vis
from mirror_core.contracts import ContractError
from mirror_core.transforms import Transform, rotation_from_axis_angle

from .test_pr05_strip_layout import _measurement


class PathPlanningTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.template = targets.build_template("bench_A")
        self.nominal = self.nominal_layout(self.template)
        self.camera = vis.CameraModel(1920, 1080, 1600, 1600, 960, 540, "estimated")

    def nominal_layout(self, template):
        path = self.root / "template.json"
        path.write_text(json.dumps(template), encoding="utf-8")
        return vis.load_layout_for_visibility(path)

    def sweep(self, z, *, y=-0.21, step=0.1, arrangement=None, options=None):
        stations = vis.raster_stations(-0.2, 0.2, step, y, z)
        return vis.evaluate_path(arrangement or self.nominal, self.camera, stations, options=options, raster=True)

    def test_near_partial_and_far_candidates_replay_at_the_exact_printed_distance(self):
        for z in (0.11, 0.3, 1.6, 4.0):
            with self.subTest(z=z):
                report = self.sweep(z)
                self.assertNotEqual(report["summary"]["status"], "ok")
                self.assertAlmostEqual(report["stations"][0]["markers"][0]["min_edge_px"], 1600 * 0.03 / z)
                trial = report["distance_trial"]
                self.assertEqual(trial["status"], "candidate")
                distance = trial["distance_m"]
                self.assertEqual(distance > z, z < 0.6)
                self.assertIn(f"--distance {distance}", "\n".join(vis.summarize_lines(report)))
                replay = self.sweep(distance)
                self.assertEqual(replay["summary"]["ok"], 5)
                self.assertEqual(replay["thresholds"], report["thresholds"])
                self.assertEqual(replay["distance_trial"]["status"], "not_needed")
                for before, after in zip(report["stations"], replay["stations"]):
                    self.assertEqual(before["camera_position_L_m"][:2], after["camera_position_L_m"][:2])
                    self.assertEqual(after["projected_inside_count"], 14)
                    self.assertEqual(sum(after["tags_visible_per_strip"].values()), 14)
                    self.assertAlmostEqual(after["min_tag_px"], 48 / distance)
                self.assertAlmostEqual(trial["worst_min_tag_px"], 48 / distance)

    def test_full_coverage_does_not_replace_quality_or_ever_relax_a_threshold(self):
        # 纵向入画下界 1600 × .555 / 532 > 1.66 m。30 px 上界 1.6 m，无共同可用距离。
        long_layout = self.nominal_layout(targets.build_template("channel_B"))
        long = self.sweep(2.0, y=-0.57, arrangement=long_layout)
        self.assertEqual(long["stations"][0]["projected_inside_count"], 38)
        for report in (long, self.sweep(4.0, options={"min_tag_px": 100})):
            trial = report["distance_trial"]
            self.assertEqual(trial["status"], "not_found")
            self.assertNotIn("distance_m", trial)
            self.assertIn("有限", trial["message"])
            self.assertLessEqual(len(trial["tested_m"]), 40)
        self.assertEqual(self.sweep(4.0, options={"min_tag_px": 100})["thresholds"]["min_tag_px"], 100)

    def test_large_path_has_a_budget_and_invalid_sweeps_stop_before_allocation(self):
        big = self.sweep(4.0, step=0.0002)
        trial = big["distance_trial"]
        self.assertLessEqual(len(trial["tested_m"]) * 2001 * 14, 65536)
        for field, args in (("x_step", (0, 1, 1e-300, 0, 1)), ("x_min", (float("nan"), 1, 1, 0, 1)),
                            ("distance", (0, 1, 1, 0, float("inf")))):
            with self.subTest(field=field), self.assertRaisesRegex(ContractError, field):
                vis.raster_stations(*args)

    def test_custom_pose_and_m_frame_are_reproducible_without_a_raster_advice(self):
        measurement = _measurement(self.template)
        measurement["provenance"] = "synthetic"
        arrangement = layout.build_layout(self.template, measurement)
        transform = Transform.from_pose("C", "M", rotation_from_axis_angle((1, 0, 0), 3.08), (.02, -.81, 4.012))
        stations = [{"station_id": "m", "frame": "M", "T": transform.to_mapping()}]
        report = vis.evaluate_path(arrangement, self.camera, stations)
        self.assertEqual(report["distance_trial"]["status"], "not_applicable")
        self.assertEqual(report["layout_evidence"]["provenance"], "synthetic")
        self.assertEqual(report["layout_evidence"]["mirror_reference"], arrangement["mirror_reference"])
        self.assertEqual(report["stations"][0]["T"], stations[0]["T"])
        self.assertAlmostEqual(report["stations"][0]["T_L_C"]["translation_m"][2], 4)
        again = vis.evaluate_path(arrangement, self.camera, report["stations"])
        self.assertEqual(again["stations"], report["stations"])
        self.assertIn("合成", "\n".join(vis.summarize_lines(report)))

    def test_estimate_and_nominal_plane_are_never_verified_by_a_source_label(self):
        camera = vis.CameraModel.from_mapping(dict(width_px=1920, height_px=1080, hfov_deg=62, source="calibrated"))
        report = vis.evaluate_path(self.nominal, camera, vis.raster_stations(0, 0, .1, -.21, .8))
        self.assertTrue(report["camera_model_is_estimate"])
        self.assertEqual(report["camera_model"]["derived_fields"]["fx_px"], "hfov_deg")
        self.assertFalse(report["calibration_verified"])
        self.assertFalse(report["quantitative"])
        self.assertEqual(report["layout_evidence"]["kind"], "nominal_template")
        self.assertTrue(report["diagnostic_version"])
        self.assertNotIn("来自标定档案", report["disclaimer"])
        lines = "\n".join(vis.summarize_lines(report))
        for word in ("标称", "假定", "未核验", "hfov_deg", "fx_px"):
            self.assertIn(word, lines)
        self.assertEqual(report["layout_evidence"]["strips"][0]["markers"][0]["corners_layout_m"],
                         self.nominal["strips"][0]["markers"][0]["corners_layout_m"])

    def test_ok_at_every_station_is_not_full_or_even_joint_coverage(self):
        long = self.nominal_layout(targets.build_template("channel_B"))
        report = self.sweep(.8, y=-.57, arrangement=long)
        self.assertEqual(report["summary"]["ok"], 5)
        coverage = report["coverage"]
        self.assertEqual((38, 18, 0), (coverage["total_tags"], coverage["seen_tags"], coverage["all_visible_stations"]))
        ends = list(range(5)) + list(range(14, 19))
        self.assertEqual(coverage["never_visible"], {"left": ends, "right": [i + 20 for i in ends]})
        lines = "\n".join(vis.summarize_lines(report))
        self.assertIn("18/38", lines)
        self.assertIn("全程不可见", lines)
        stations = [s for y in (-.28, -.86) for s in vis.raster_stations(-.2, .2, .1, y, 1)]
        both = vis.evaluate_path(long, self.camera, stations)
        self.assertEqual(both["coverage"]["seen_tags"], 38)
        self.assertEqual(both["coverage"]["all_visible_stations"], 0)
        self.assertEqual(both["coverage"]["never_visible"], {})
        self.assertIn("0/10", "\n".join(vis.summarize_lines(both)))
        self.assertEqual(both["distance_trial"]["status"], "not_applicable")

    def test_registered_layout_cannot_claim_an_assumed_identity_plane(self):
        measure = _measurement(self.template)
        measure["provenance"] = "synthetic"
        arrangement = layout.build_layout(self.template, measure)
        arrangement["geometry_source"] = "nominal_template"
        path = self.root / "layout.json"
        path.write_text(json.dumps(arrangement), encoding="utf-8")
        report = self.sweep(.8, arrangement=vis.load_layout_for_visibility(path))
        self.assertEqual(report["layout_evidence"]["kind"], "layout_record")
        self.assertNotIn("假定镜面参考系", "\n".join(vis.summarize_lines(report)))
        for key, bad in (("provenance", []), ("template", "bench_A")):
            with self.subTest(key=key), self.assertRaisesRegex(ContractError, key):
                self.sweep(.8, arrangement={**arrangement, key: bad})

    def test_rounded_redundant_field_is_disclosed_but_contradictory_camera_is_rejected(self):
        # 640 px、60° 的 fx 约为 554.256 px。焦距取 554.3 时推得约 59.996°。
        args = dict(width_px=640, height_px=480, fx_px=554.3, source="calibrated")
        for angle in (60, 60.0, 59.996):
            cam = vis.CameraModel.from_mapping(dict(args, hfov_deg=angle))
            self.assertEqual(cam.fx_px, 554.3)
            self.assertEqual(cam.to_dict()["input_hfov_deg"], angle)
            self.assertIn("fx_px", cam.note)
        with self.assertRaisesRegex(ContractError, "fx_px.*hfov_deg"):
            vis.CameraModel.from_mapping(dict(args, hfov_deg=90))

    def test_nominal_positions_and_registered_edges_have_to_match_the_record(self):
        # 100 mm 基线在 z=.8 m 时投影 200 px，低于 0.15 × 1920。200 mm 则投影 400 px。
        good = self.nominal_layout(targets.build_template("bench_A", center_separation_mm=100))
        self.assertEqual(self.sweep(.8, arrangement=good)["summary"]["degraded"], 5)
        bad = {**self.template, "nominal_center_separation_mm": 100}
        with self.assertRaisesRegex(ContractError, "nominal_center_separation_mm"):
            self.nominal_layout(bad)
        record = _measurement(bad)
        record.update(provenance="synthetic", strip_relations={})
        with self.assertRaisesRegex(ContractError, "nominal_center_separation_mm"):
            self.sweep(.8, arrangement=layout.build_layout(bad, record))

        def registered(side):
            m = _measurement(self.template)
            m.update(provenance="synthetic", strip_relations={})
            for axis in ("horizontal_m", "vertical_m"):
                m["strips"][0]["tag_side"][axis]["measured"]["value"] = side
            return layout.build_layout(self.template, m)

        wide, narrow = registered(.030), registered(.012)
        self.assertEqual(self.sweep(.8, arrangement=narrow)["summary"]["degraded"], 5)
        original = self.sweep(.8, arrangement=wide)
        self.assertEqual(original["summary"]["ok"], 5)
        left = original["layout_evidence"]["strips"][0]["markers"][0]
        self.assertEqual(left["side_length_m"]["measured"]["horizontal_m"], .030)
        for old, small in zip(wide["strips"][0]["markers"], narrow["strips"][0]["markers"]):
            old["side_length_m"] = small["side_length_m"]
        with self.assertRaisesRegex(ContractError, "side_length_m"):
            self.sweep(.8, arrangement=wide)

    def test_reuse_extracted_camera_preserves_derivation_and_rejects_conflicts(self):
        for settings in (dict(hfov_deg=62), dict(hfov_deg=110, cx_px=440), dict(fx_px=1600),
                         dict(fx_px=554.3, width_px=640, height_px=480, hfov_deg=60)):
            with self.subTest(camera=settings):
                data = dict(width_px=1920, height_px=1080, source="calibrated", note="合成测试")
                data.update(settings)
                before = vis.CameraModel.from_mapping(data)
                restored = vis.CameraModel.from_mapping(before.to_dict())
                self.assertEqual(restored.to_dict(), before.to_dict())
                self.assertEqual("fx_px" in dict(restored.derived), "fx_px" not in data)
                with self.assertRaisesRegex(ContractError, "fx_px|hfov_deg"):
                    vis.CameraModel.from_mapping({**before.to_dict(), "fx_px": 1200})

    def test_partial_inventory_must_not_be_counted_as_full_coverage(self):
        template = targets.build_template("channel_B")
        measured = _measurement(template)
        measured.update(provenance="synthetic", strip_relations={})
        record = layout.build_layout(template, measured)
        for original in (template, record):
            self.nominal_layout(original)
            bad = copy.deepcopy(original)
            for strip in bad["strips"]:
                strip["markers"] = strip["markers"][5:14]
            with self.assertRaisesRegex(ContractError, "markers"):
                self.nominal_layout(bad)
        for mutate in ("drop-strip", "swap", "wrong-page", "missing-code"):
            with self.subTest(change=mutate):
                bad = copy.deepcopy(record)
                if mutate == "drop-strip":
                    bad["strips"].pop()
                elif mutate == "swap":
                    a, b = (s["markers"][0] for s in bad["strips"])
                    a["tag_id"], b["tag_id"] = b["tag_id"], a["tag_id"]
                elif mutate == "wrong-page":
                    bad["template"]["strips"][0]["pages"][1]["tag_ids"][0] = 0
                else:
                    del bad["template"]["marker_family"]["printed_codes"]["0"]
                with self.assertRaisesRegex(ContractError, "strips|markers|printed_codes"):
                    self.nominal_layout(bad)

    def test_equal_size_corners_from_different_positions_conflict_with_actual_pose(self):
        def create(gap):
            data = _measurement(self.template)
            data["provenance"] = "synthetic"
            data["strip_relations"]["center_separation_m"]["measured"]["value"] = gap
            return layout.build_layout(self.template, data)

        narrow, wide = create(.1), create(.2)
        self.assertEqual(self.sweep(.8, arrangement=self.nominal_layout(narrow))["summary"]["degraded"], 5)
        self.assertEqual(self.sweep(.8, arrangement=self.nominal_layout(wide))["summary"]["ok"], 5)
        for strip, other in zip(narrow["strips"], wide["strips"]):
            for m, source in zip(strip["markers"], other["markers"]):
                m["corners_layout_m"] = source["corners_layout_m"]
        with self.assertRaisesRegex(ContractError, "T_L_S"):
            self.nominal_layout(narrow)
        with self.assertRaisesRegex(ContractError, "center_separation_m"):
            self.nominal_layout({**narrow, "strips": wide["strips"]})
        # 只移到条带内的错误纵向位置，仍满足平面和横向中线。
        for point in wide["strips"][0]["markers"][5]["corners_layout_m"]:
            point[1] -= .010
        with self.assertRaisesRegex(ContractError, "corners_layout_m"):
            self.nominal_layout(wide)

    def _record(self, dx=.2, dy=0, tilt=0, sx=1, sy=1):
        def reading(value):
            return {"measured": {"value": value}}

        data = _measurement(self.template)
        data.update(provenance="synthetic", strips=[{"strip_id": sid} for sid in ("left", "right")],
                    print_scale={"x": reading(sx), "y": reading(sy)}, strip_relations={
                        "center_separation_m": reading(dx), "longitudinal_origin_offset_m": reading(dy),
                        "relative_tilt": {"axis": [1, 0, 0], "angle_rad": tilt},
                    })
        return data

    def test_swapping_whole_strips_cannot_hide_offset_or_tilt(self):
        aligned = layout.build_layout(self.template, self._record())
        for offset, tilt, seen in ((.2, 0, 12), (.8, 0, 2), (0, 1.1, 14)):
            with self.subTest(offset=offset, tilt=tilt):
                doc = layout.build_layout(self.template, self._record(dy=offset, tilt=tilt))
                report = self.sweep(.8, arrangement=self.nominal_layout(doc))
                self.assertEqual(report["coverage"]["seen_tags"], seen)
                self.assertNotEqual(report["distance_trial"]["status"], "not_needed")
                with self.assertRaisesRegex(ContractError, "longitudinal_origin_offset_m|relative_tilt"):
                    self.nominal_layout({**doc, "strips": aligned["strips"]})
                for section in ("measurement", "strip_relations"):
                    with self.assertRaisesRegex(ContractError, "longitudinal_origin_offset_m|relative_tilt"):
                        self.nominal_layout({**doc, section: aligned[section]})

    def test_direct_and_pose_based_readings_keep_their_own_precision(self):
        data = self._record(dy=.004, tilt=.001)
        rel = data["strip_relations"]
        rel["longitudinal_origin_offset_m"]["measured"]["error_estimate_m"] = .0002
        rel["relative_tilt"]["error_estimate_rad"] = .001
        for strip, x, y in zip(data["strips"], (-.1, .1), (0, .0041)):
            transform = Transform.from_pose("S_" + strip["strip_id"].upper(), "L",
                                            rotation_from_axis_angle([1, 0, 0], 0), (x, y, .02))
            strip["pose"] = {"T_L_S": transform.to_mapping()}
        doc = self.nominal_layout(layout.build_layout(self.template, data))
        self.assertEqual(doc["strip_relations"]["longitudinal_origin_offset_m"], .0041)
        for change in ("pose_measurement", "measurement", "relative_tilt"):
            with self.subTest(change=change):
                bad = copy.deepcopy(doc)
                if change == "pose_measurement":
                    bad["strips"][0]["pose_measurement"]["T_L_S"]["translation_m"][2] += .01
                elif change == "measurement":
                    bad["measurement"]["strip_relations"]["longitudinal_origin_offset_m"]["measured"]["value"] = .04
                else:
                    bad["strip_relations"]["relative_tilt"]["rotation"][0][0] = -1
                with self.assertRaisesRegex(ContractError, "T_L_S|longitudinal_origin_offset_m|relative_tilt"):
                    self.nominal_layout(bad)

    def test_print_scale_applies_only_on_unmeasured_axes(self):
        for key, units in (("x", "horizontal_m"), ("y", "vertical_m")):
            with self.subTest(axis=key):
                data = self._record(dx=.30)
                data["print_scale"][key]["measured"]["value"] = .95
                valid = self.nominal_layout(layout.build_layout(self.template, data))
                report = self.sweep(1.55, arrangement=valid)
                self.assertAlmostEqual(report["summary"]["worst_min_tag_px"], 1600 * .03 * .95 / 1.55)
                self.assertEqual(report["summary"]["degraded"], 5)
                stale = layout.build_layout(self.template, self._record(dx=.30))
                stale["measurement"]["print_scale"] = data["print_scale"]
                with self.assertRaisesRegex(ContractError, "print_scale"):
                    self.nominal_layout(stale)

                for strip in data["strips"]:
                    strip["tag_side"] = {units: {"measured": {"value": .03}}}
                override = self.nominal_layout(layout.build_layout(self.template, data))
                self.assertEqual(self.sweep(1.55, arrangement=override)["summary"]["ok"], 5)
                other = "vertical_m" if key == "x" else "horizontal_m"
                data["strips"][1]["tags"] = {"20": {units: "unknown", other: {"measured": {"value": .03}}}}
                per_tag = layout.build_layout(self.template, data)
                self.assertEqual(self.sweep(1.55, arrangement=self.nominal_layout(per_tag))["summary"]["degraded"], 5)
                per_tag["measurement"]["print_scale"][key]["measured"]["value"] = 1
                with self.assertRaisesRegex(ContractError, "print_scale"):
                    self.nominal_layout(per_tag)

    def test_file_without_redundant_inventory_and_a_real_single_strip_remain_usable(self):
        single = targets.build_template("bench_A", strips=(("center", 0),))
        partial = self.nominal_layout(single)
        self.assertEqual(self.sweep(.8, arrangement=partial)["coverage"]["total_tags"], 7)
        partial.pop("template")
        legacy = self.nominal_layout(partial)
        report = self.sweep(.8, arrangement=legacy)
        self.assertEqual(report["summary"]["ok"], 5)
        self.assertEqual(report["layout_evidence"]["inventory_source"], "listed_markers")
        self.assertIn("仅按输入所列", "\n".join(vis.summarize_lines(report)))

    def test_rounded_pose_still_checks_the_composed_rotation_and_far_end(self):
        # 同一次绕 z 轴 1°、各分量保留 6 位。R·R^T 的偏差会大于任一输入的偏差。
        z = [[.999848, -.017452, 0], [.017452, .999848, 0], [0, 0, 1]]
        # 三轴姿态保留 6 位时，转置反投影的位置误差还随离顶端的距离累积。
        tilted = [[.999513, .000974, .031196], [.000974, .998051, -.062392], [-.031196, .062392, .997564]]
        for name, matrix, count in (("bench_A", z, 2), ("channel_B", tilted, 1)):
            with self.subTest(template=name):
                template = targets.build_template(name)
                data = self._record()
                data["template"] = targets.template_reference(template)
                data["strip_relations"] = {}
                for strip, x in zip(data["strips"][:count], (-.1, .1)):
                    transform = Transform.from_pose("S_" + strip["strip_id"].upper(), "L", matrix, (x, 0, 0))
                    strip["pose"] = {"T_L_S": transform.to_mapping()}
                doc = layout.build_layout(template, data)
                report = self.sweep(.8, y=-.21 if count == 2 else -.57, arrangement=self.nominal_layout(doc))
                if count == 2:
                    self.assertEqual(report["summary"]["ok"], 5)
                    doc["strip_relations"]["relative_tilt"]["rotation"][1][1] -= 1e-5
                    with self.assertRaisesRegex(ContractError, "relative_tilt"):
                        self.nominal_layout(doc)
                else:
                    self.assertAlmostEqual(report["summary"]["worst_min_tag_px"], 55.30764, places=4)
                    for p in doc["strips"][0]["markers"][-1]["corners_layout_m"]:
                        p[0] += .00001
                    with self.assertRaisesRegex(ContractError, "T_L_S"):
                        self.nominal_layout(doc)

    def test_six_decimal_rotations_keep_both_pose_and_custom_station_usable(self):
        # 绕 (1, 1, 0) 旋转 2°，独立舍入到 6 位小数。
        r = [[.999695, .000305, .024678], [.000305, .999695, -.024678], [-.024678, .024678, .999391]]
        pose = Transform.from_pose("S_LEFT", "L", r, (-.1, 0, 0))
        data = self._record()
        data["strip_relations"] = {}
        data["strips"][0]["pose"] = {"T_L_S": pose.to_mapping()}
        with self.subTest(path="layout"):
            doc = self.nominal_layout(layout.build_layout(self.template, data))
            self.assertEqual(self.sweep(.8, arrangement=doc)["summary"]["ok"], 5)
        st = vis.facing_transform("C", "L", 0, -.21, .8).to_mapping()
        st["rotation"] = [[x, -y, -z] for x, y, z in r]
        with self.subTest(path="station"):
            report = vis.evaluate_path(self.nominal, self.camera, [{"T": st}])
            self.assertEqual(report["summary"]["ok"], 1)
        for delta in (.00001, -.00001):
            changed = copy.deepcopy(st)
            changed["rotation"][0][0] += delta
            with self.assertRaisesRegex(ContractError, "rotation"):
                vis.evaluate_path(self.nominal, self.camera, [{"T": changed}])

    def test_invalid_rotation_and_identity_collisions_cannot_look_like_success(self):
        stations = vis.raster_stations(0, .1, .1, -.21, .8)
        for value in (-1, 2):
            broken = copy.deepcopy(stations)
            broken[1]["T"]["rotation"][0][0] = value
            with self.assertRaisesRegex(ContractError, r"stations\[1\].*rotation"):
                vis.evaluate_path(self.nominal, self.camera, broken)
        for field, bad in (("min_tag_px", 0), ("min_foreshortening", 1.1), ("border_px", -1)):
            with self.assertRaisesRegex(ContractError, field):
                self.sweep(.8, options={field: bad})
        broken = copy.deepcopy(self.nominal)
        broken["strips"][1]["strip_id"] = broken["strips"][0]["strip_id"]
        with self.assertRaisesRegex(ContractError, "strip_id"):
            vis.evaluate_path(broken, self.camera, stations)
