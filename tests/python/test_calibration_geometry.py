"""独立透视公式与镜面交点生成观测，检验 H05 反演。"""
import contextlib
import copy
import io
import json
import math
from pathlib import Path
import tempfile
import unittest

from mirror_core.calibration_geometry import main, solve_geometry

try:
    import cv2
    import numpy as np
except ImportError:
    np = None


def _rotation(x, y, z=0):
    a, b, c = map(math.cos, (x, y, z))
    u, v, w = map(math.sin, (x, y, z))
    return np.array([[c, -w, 0], [w, c, 0], [0, 0, 1]]) @ np.array(
        [[b, 0, v], [0, 1, 0], [-v, 0, b]]
    ) @ np.array([[1, 0, 0], [0, a, -u], [0, u, a]])


def _image(points, fx, fy, k1, k2):
    x, y = (points[:, :2] / points[:, 2:3]).T
    r2 = x*x + y*y
    radial = 1 + k1*r2 + k2*r2*r2
    dx = 2*0.002*x*y - 0.003*(r2 + 2*x*x)
    dy = 0.002*(r2 + 2*y*y) - 2*0.003*x*y
    return np.column_stack((fx*(x*radial + dx) + 641.4, fy*(y*radial + dy) + 472.8))


def synthetic_observations(camera=(802, 791, -.13, .04), mirror_tilt_scale=1):
    device_hash = "b" * 64
    def view(name, i, points, holdout):
        return {"pose_id": f"{name}-{i}", "source": f"synthetic/{name}/{i}/Y",
                "device_config_hash": device_hash, "split": "holdout" if holdout else "fit",
                "image_points_px": _image(points, *camera).tolist()}

    board = np.array([[x*0.035, y*0.035, 0] for x in range(-3, 4) for y in range(-2, 3)])
    board_views = []
    for i, (x, y, tx, ty, tz) in enumerate([
        (0.28, 0.15, -0.09, 0.018, 0.37), (-0.26, 0.36, 0.12, -0.04, 0.42),
        (-0.37, -0.1, 0.1, 0.09, 0.38), (0.12, -0.23, -0.1, -0.06, 0.41),
        (0.36, -0.36, 0.02, 0.03, 0.32), (-0.12, 0.25, 0.035, -0.09, 0.39),
    ]):
        points = board @ _rotation(x, y).T + [tx, ty, tz]
        board_views.append(view("board", i, points, i == 5))

    uv = np.array([[u, v] for u in (0.04, 0.34, 0.68, 0.96) for v in (0.07, 0.5, 0.93)])
    screen = np.column_stack(((uv[:, 0]-0.5)*0.185, (0.5-uv[:, 1])*0.123, np.zeros(len(uv))))
    rotation = _rotation(0.022, -0.015, math.pi-0.01)
    center = np.array([0.013, 0.073, -0.003])
    physical = screen @ rotation.T + center
    mirror_views = []
    # View the physical screen from the reflected camera, intersect that ray with the
    # measured mirror, then project the actual point of incidence in the real camera.
    for i, (x, y, d) in enumerate([(.10,-.05,.44), (-.08,.12,.4), (.02,-.13,.37), (-.11,-.06,.46)]):
        normal = _rotation(x * mirror_tilt_scale, y * mirror_tilt_scale)[:, 2]
        virtual_camera = 2*d*normal
        directions = physical - virtual_camera
        hits = virtual_camera + directions * ((d - virtual_camera @ normal)/(directions @ normal))[:, None]
        row = view("mirror", i, hits, i == 3)
        row["reference_plane"] = {"unit_normal_C": normal.tolist(), "offset_m": d,
                                  "source": f"synthetic/metrology/plane-{i}"}
        mirror_views.append(row)
    return {
        "schema_version": "1.0.0", "provenance": "synthetic", "device_config_hash": device_hash,
        "image_size_px": [1280, 960], "max_pose_rms_px": 0.05,
        "board": {"source": "synthetic/measured-grid", "points_m": board[:, :2].tolist(), "views": board_views},
        "screen": {"source": "synthetic/emitting-area", "width_m": .185, "height_m": .123,
                   "points_uv": uv.tolist(), "views": mirror_views,
                   "independent_center_distance": {"source": "synthetic/baseline",
                       "distance_m": float(np.linalg.norm(center)), "tolerance_m": 0.0002}},
    }, rotation, center


@unittest.skipIf(np is None, "几何求解需要可选的 OpenCV/NumPy")
class CalibrationGeometryTest(unittest.TestCase):
    def setUp(self):
        self.data, self.rotation, self.center = synthetic_observations()

    def test_recovers_true_geometry_in_contract_coordinates(self):
        items = solve_geometry(self.data)
        camera = items["camera_intrinsics"]
        np.testing.assert_allclose(camera["camera_matrix_px"],
            [[802, 0, 641.4], [0, 791, 472.8], [0, 0, 1]], rtol=0, atol=0.002)
        np.testing.assert_allclose(camera["distortion_coefficients"],
            [-.13, .04, .002, -.003, 0], rtol=0, atol=.00005)
        extrinsics = items["screen_extrinsics"]
        pose = extrinsics["T_C_D"]
        self.assertEqual((pose["from_frame"], pose["to_frame"]), ("D", "C"))
        np.testing.assert_allclose(pose["rotation"], self.rotation, rtol=0, atol=2e-4)
        np.testing.assert_allclose(pose["translation_m"], self.center, rtol=0, atol=3e-5)
        for item in items.values():
            self.assertEqual(item["status"], "synthetic")
            self.assertEqual(item["views"][-1]["split"], "holdout")
            self.assertLess(item["views"][-1]["rms_px"], 0.005)

    def test_noisy_measurements_and_display_handedness(self):
        rng = np.random.default_rng(25)
        self.data["max_pose_rms_px"] = 0.3
        for model in ("board", "screen"):
            for row in self.data[model]["views"]:
                px = np.array(row["image_points_px"])
                row["image_points_px"] = (px + rng.normal(0, 0.04, px.shape)).tolist()
        items = solve_geometry(self.data)
        for item in items.values():
            self.assertLess(item["views"][-1]["rms_px"], 0.15)
        self.assertLess(items["screen_extrinsics"]["center_distance_error_m"], 0.00015)
        for row in self.data["screen"]["views"]:
            px = np.array(row["image_points_px"]).reshape(4, 3, 2)
            row["image_points_px"] = px[::-1].reshape(-1, 2).tolist()
        with self.assertRaisesRegex(ValueError, "背面"):
            solve_geometry(self.data)

    def test_parameter_uncertainty_keeps_field_evidence_or_marks_unknown(self):
        reported = {"status": "reported", "basis": "standard_uncertainty", "value": .23,
                    "unit": "px", "source": "synthetic/focal-error-budget"}
        rotation = {"status": "reported", "basis": "absolute_bound", "value": .002,
                    "unit": "rad", "source": "synthetic/fixture-angular-bound"}
        unknown = {"status": "unknown", "unit": "m", "source": "synthetic/fixture",
                   "reason": "缺少光心深度定位误差记录"}
        self.data["board"]["parameter_uncertainty"] = {"fx": reported}
        self.data["screen"]["parameter_uncertainty"] = {"rz": rotation, "tz": unknown}
        items = solve_geometry(self.data)
        camera = items["camera_intrinsics"]["parameter_uncertainty"]
        screen = items["screen_extrinsics"]["parameter_uncertainty"]
        self.assertEqual(set(camera), {"fx", "fy", "cx", "cy", "skew", "k1", "k2", "p1", "p2", "k3"})
        self.assertEqual(set(screen), {"rx", "ry", "rz", "tx", "ty", "tz"})
        self.assertEqual(camera["fx"], reported)
        self.assertEqual(camera["k3"]["status"], "unknown")
        self.assertEqual(camera["k3"]["unit"], "1")
        self.assertTrue(camera["k3"]["reason"] and camera["k3"]["source"])
        self.assertNotIn("value", camera["k3"])
        self.assertEqual(screen["rz"], rotation)
        self.assertEqual(screen["tz"], unknown)
        self.assertIn("delta_r_C", items["screen_extrinsics"]["rotation_uncertainty_convention"])
        self.assertEqual(items["camera_intrinsics"]["status"], "synthetic")

    def test_rejects_invalid_parameter_uncertainty(self):
        valid = {"status": "reported", "basis": "absolute_bound", "value": .002,
                 "unit": "rad", "source": "fixture/axis-bound"}
        for changes in ({"unit": "deg"}, {"value": -1}, {"value": True}, {"value": math.inf},
                        {"source": ""}, {"basis": "rms_px"}, {"status": "unknown", "reason": "missing"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.data["screen"]["parameter_uncertainty"] = {"rx": {**valid, **changes}}
                solve_geometry(self.data)
        with self.assertRaisesRegex(ValueError, "参数名"):
            self.data["screen"]["parameter_uncertainty"] = {"roll": valid}
            solve_geometry(self.data)

    def test_strong_distortion_inverts_to_correct_rays(self):
        data, rotation, center = synthetic_observations((602, 591, -.55, .275), mirror_tilt_scale=3)
        item = solve_geometry(data)["screen_extrinsics"]
        self.assertLess(max(view["rms_px"] for view in item["views"]), 0.05)
        np.testing.assert_allclose(item["T_C_D"]["rotation"], rotation, rtol=0, atol=2e-4)
        np.testing.assert_allclose(item["T_C_D"]["translation_m"], center, rtol=0, atol=3e-5)

    def test_rejects_copied_samples_with_changed_metrology(self):
        rows = self.data["screen"]["views"]
        held = rows.pop()
        held["image_points_px"] = copy.deepcopy(rows[0]["image_points_px"])
        held["reference_plane"]["unit_normal_C"] = rows[0]["reference_plane"]["unit_normal_C"]
        held["reference_plane"]["offset_m"] = rows[0]["reference_plane"]["offset_m"] + .00011
        rows.insert(0, held)
        with self.assertRaisesRegex(ValueError, "像点观测"):
            solve_geometry(self.data)

    def test_refuses_relabelled_and_degenerate_poses(self):
        for key in ("board", "screen"):
            for split in ("fit", "holdout"):
                with self.subTest(key=key, split=split):
                    data = copy.deepcopy(self.data)
                    rows = data[key]["views"]
                    for row in rows[1:]:
                        if row["split"] == split:
                            row["image_points_px"] = rows[0]["image_points_px"]
                            if key == "screen":
                                row["reference_plane"] = rows[0]["reference_plane"]
                    with self.assertRaises(ValueError):
                        solve_geometry(data)

    def test_independent_failed_checks(self):
        for kind in ("baseline", "camera-holdout", "mirror-holdout", "config", "missing", "source"):
            with self.subTest(kind=kind):
                data = copy.deepcopy(self.data)
                if kind == "baseline":
                    data["screen"]["independent_center_distance"]["distance_m"] += 0.01
                elif kind.endswith("holdout"):
                    target = "board" if kind.startswith("camera") else "screen"
                    data[target]["views"][-1]["image_points_px"][0][0] += 5
                elif kind == "config":
                    data["screen"]["views"][0]["device_config_hash"] = "c"*64
                elif kind == "source":
                    data["board"]["views"][-1]["source"] = data["board"]["views"][0]["source"]
                else:
                    data["board"]["views"] = []
                with self.assertRaises(ValueError):
                    solve_geometry(data)

    def test_cli_exports_two_items_only_after_all_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc, target = Path(tmp) / "observations.json", Path(tmp) / "output"
            args = ["--input", str(doc), "--output-dir", str(target)]
            broken = copy.deepcopy(self.data)
            broken["screen"]["views"] = []
            doc.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(args)
            self.assertFalse(target.exists())
            doc.write_text(json.dumps(self.data), encoding="utf-8")
            self.assertEqual(main(args), 0)
            self.assertEqual(sorted(p.stem for p in target.iterdir()), ["camera_intrinsics", "screen_extrinsics"])
            for path in target.iterdir():
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["kind"], path.stem)
