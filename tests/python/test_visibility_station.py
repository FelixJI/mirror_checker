"""单站针孔投影诊断，使用标称模板和合成位姿。"""

import copy
import math
import tempfile
import unittest
from pathlib import Path

from mirror_core import layout, targets, visibility as vis
from mirror_core.transforms import Transform, rotation_from_axis_angle


def _issue(station, code):
    return next(issue for issue in station["issues"] if issue["code"] == code)


class StationDiagnosticsTests(unittest.TestCase):
    camera = vis.CameraModel(1920, 1080, 1600, 1600, 960, 540, "nominal")

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            path = layout.write_json(Path(tmp) / "template.json", targets.build_template("bench_A"))
            cls.bench = vis.load_layout_for_visibility(path)

    def station(self, z, *, x=-0.2, camera=None, options=None):
        pose = vis.facing_transform("C", "L", x, -0.21, z)
        return vis.evaluate_station(self.bench, camera or self.camera, pose, options)

    def test_no_visible_tags_can_mean_opposite_distance_problems(self):
        near = self.station(0.11)
        self.assertEqual(near["status"], "insufficient")
        self.assertEqual(near["projected_inside_count"], 0)
        self.assertEqual(near["rejection_counts"], {"outside_image": 14})
        self.assertIn("未完整入画", _issue(near, "no_tag_visible")["message"])
        self.assertIn("居中", _issue(near, "no_tag_visible")["hint"])

        for distance, edge in ((4, 12), (5, 9.6)):
            with self.subTest(distance=distance):
                far = self.station(distance)
                self.assertEqual(far["status"], "insufficient")
                self.assertEqual(far["projected_inside_count"], 14)
                self.assertEqual(far["rejection_counts"], {"tag_too_small": 14})
                self.assertIsNone(far["min_tag_px"])  # 原字段只统计可见标记
                self.assertAlmostEqual(far["markers"][0]["min_edge_px"], edge)
                self.assertIn(f"{edge:g} px", _issue(far, "tag_too_small")["message"])
                self.assertIn("15 px", _issue(far, "tag_too_small")["message"])
                self.assertIn("缩短", _issue(far, "tag_too_small")["hint"])
                self.assertNotIn("拉远", str(far["issues"]))

    def test_clipping_does_not_change_status_when_enough_good_tags_remain(self):
        for distance, inside in ((0.8, 14), (0.55, 10)):
            st = self.station(distance)
            self.assertEqual(st["status"], "ok")
            self.assertEqual(st["issues"], [])
            self.assertEqual(st["projected_inside_count"], inside)
            self.assertEqual(st["rejection_counts"].get("outside_image", 0), 14 - inside)
        one = self.station(0.35)
        self.assertEqual(one["tags_visible_per_strip"], {"left": 3})
        self.assertIn("right", _issue(one, "single_side_only")["message"])
        self.assertNotIn("拉远", str(one["issues"]))
        degraded = self.station(2)
        self.assertEqual(degraded["status"], "degraded")
        self.assertEqual(degraded["rejection_counts"], {})
        self.assertIn("30 px", _issue(degraded, "tag_too_small")["message"])

    def test_station_extrema_include_both_strips(self):
        scene = copy.deepcopy(self.bench)
        corners = scene["strips"][0]["markers"][0]["corners_layout_m"]
        for point in corners:
            point[0] = -0.1 + (point[0] + 0.1) * 0.55
        st = vis.evaluate_station(scene, self.camera, vis.facing_transform("C", "L", 0, -0.21, 0.8))
        self.assertEqual(st["status"], "ok")
        self.assertAlmostEqual(st["min_tag_px"], 33)
        self.assertAlmostEqual(st["min_foreshortening"], 0.55)

    def test_behind_camera_and_back_face_are_distinct(self):
        for z, reason, inside in ((0.8, "behind_camera", 0), (-0.8, "back_face", 14)):
            pose = Transform.from_pose("C", "L", ((-1, 0, 0), (0, -1, 0), (0, 0, 1)), (0, -0.21, z))
            st = vis.evaluate_station(self.bench, self.camera, pose)
            self.assertEqual(st["rejection_counts"], {reason: 14})
            self.assertEqual(st["projected_inside_count"], inside)
            self.assertNotIn("拉远", str(st["issues"]))
            self.assertIn("相机后方" if z > 0 else "印刷面", str(st["issues"]))

    def test_offset_principal_point_and_mixed_failures(self):
        camera = vis.CameraModel(1000, 1000, 1000, 1000, 5, 500, "nominal")
        mixed = self.station(4, x=-0.125, camera=camera)
        self.assertAlmostEqual(mixed["framing_distance_range_m"]["max"], 10 / 3)
        self.assertEqual(mixed["rejection_counts"], {"outside_image": 7, "tag_too_small": 7})
        self.assertIn("上界", _issue(mixed, "no_tag_visible")["hint"])
        self.assertNotIn("拉远", str(mixed["issues"]))
        # 即使只出现裁切，已低于可见下限的投影也不应再建议增加距离。
        clipped = self.station(4, x=4)
        self.assertEqual(clipped["rejection_counts"], {"outside_image": 14})
        self.assertNotIn("增加工作距离", str(clipped["issues"]))
        impossible = self.station(0.8, x=0, camera=camera)
        self.assertIsNone(impossible["framing_distance_range_m"])
        self.assertIn("主点", _issue(impossible, "single_side_only")["hint"])
        self.assertNotIn("拉远", str(impossible["issues"]))

    def test_edge_ratio_can_fail_without_excessive_incidence(self):
        for fy, status in ((640, "degraded"), (300, "insufficient")):
            camera = vis.CameraModel(1920, 1080, 1600, fy, 960, 540, "nominal")
            st = self.station(0.8, camera=camera)
            self.assertEqual(st["status"], status)
            message = _issue(st, "grazing_view")["message"]
            self.assertIn("前缩比", message)
            self.assertNotIn("入射角", message)
            self.assertNotIn("拉远", str(st["issues"]))
        # 最短边与边长比同时失败，同一枚标记会被两项分别计数。
        self.assertEqual(st["rejection_counts"], {"foreshortening": 14, "tag_too_small": 14})
        marker = st["markers"][0]
        self.assertEqual((marker["strip_id"], marker["tag_id"]), ("left", 0))
        self.assertCountEqual(marker["rejection_reasons"], ["foreshortening", "tag_too_small"])

    def test_diagonal_tilt_separates_incidence_and_area_proxy(self):
        for angle, limit, status in ((70, 60, "degraded"), (80, 85, "insufficient")):
            rotation = rotation_from_axis_angle([1, 1, 0], math.radians(angle))
            tilt = Transform.from_pose("S", "L", rotation, (0, 0, 0))
            corners = [tilt.apply_point((x * 0.015, y * 0.015, 0)) for x, y in ((-1, 1), (1, 1), (1, -1), (-1, -1))]
            marker = {"tag_id": 3, "corners_layout_m": corners}
            scene = {"strips": [{"strip_id": "left", "markers": [marker]}]}
            options = {"max_incidence_deg": limit, "min_tags_per_strip": 1}
            st = vis.evaluate_station(scene, self.camera, vis.facing_transform("C", "L", 0, 0, 0.8), options)
            self.assertEqual(st["status"], status)
            message = _issue(st, "grazing_view")["message"]
            self.assertNotIn("前缩比", message)
            if angle > limit:
                self.assertIn("入射角", message)
                self.assertNotIn("面积比", message)
            else:
                self.assertEqual(st["rejection_counts"], {"area_ratio": 1})
                self.assertIn("面积比代理", message)
                self.assertNotIn("85°", message)
