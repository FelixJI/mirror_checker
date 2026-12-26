"""外部几何条目应在生成、平铺重开和嵌入另一会话时接受同一套证据检查。"""

import json

from mirror_core import calibration as cal
from mirror_core.contracts import ContractError
from mirror_core.geometry_evidence import check_geometry_evidence
from mirror_core.session import SessionPackage

from .test_calibration_evidence import with_calibration
from .test_calibration_profile import TempCase, _dumps, _write, _zip, geometry_bytes, measurement_doc
from .util import FIXTURE, fixture_bytes, read_entries

CAMERA = "camera_intrinsics"
SCREEN = "screen_extrinsics"


class GeometryEvidenceTests(TempCase):
    def setUp(self):
        super().setUp()
        self.package = SessionPackage.open(FIXTURE)
        self.geometry = {k: geometry_bytes(k, source={"session_id": f"synthetic-{k}"}) for k in (CAMERA, SCREEN)}

    def reopen(self, files):
        checked = cal.open_profile(_write(_zip(files), self.tmp / "flat.zip"))
        embedded = SessionPackage.open(_write(with_calibration(files), self.tmp / "embedded.zip"))
        self.assertNotEqual(self.package.session_id, embedded.session_id)
        return checked

    def rejected(self, files, kind, field):
        for embedded in (False, True):
            with self.subTest(embedded=embedded):
                data = with_calibration(files) if embedded else _zip(files)
                path = _write(data, self.tmp / "rejected.zip")
                with self.assertRaises(ContractError) as error:
                    (SessionPackage.open if embedded else cal.open_profile)(path)
                self.assertIn(kind + ".json", str(error.exception))
                self.assertIn(field, str(error.exception))

    def test_corner_coordinates_and_absolute_distance_at_limits(self):
        camera, screen = (json.loads(self.geometry[k]) for k in (CAMERA, SCREEN))
        camera["camera_matrix_px"] = [[500, 0, 64], [0, 510, 48], [0, 0, 1]]
        camera["observability_ratio"] = 1
        # 三轴平移模 13/128 m。测距比它短 1/8192 m，恰好等于容差。
        screen["T_C_D"].update(rotation=[[0, -1, 0], [1, 0, 0], [0, 0, 1]], translation_m=[3/128, 4/128, -12/128])
        screen["independent_center_distance"].update(distance_m=13/128 - 1/8192, tolerance_m=1/8192)
        screen["center_distance_error_m"] = 1/8192
        for doc in (camera, screen):
            doc["views"][-1]["rms_px"] = doc["max_pose_rms_px"]
        path = self.build(fixture_bytes(), geometry={CAMERA: _dumps(camera), SCREEN: _dumps(screen)})
        files = read_entries(path.read_bytes())
        checked = self.reopen(files)
        camera["observability_ratio"] = 1e-6
        self.reopen({**files, CAMERA + ".json": _dumps(camera)})
        summary = cal.geometry_summary(checked["entries"][SCREEN + ".json"])
        self.assertEqual(summary["screen"]["translation_norm_m"], 13/128)
        self.assertEqual(summary["views"]["max_rms_px_holdout"], 0.05)
        # 申报值与实算值之差在舍入容限内，但实算偏差已超过测距容差。
        screen["independent_center_distance"]["distance_m"] -= 1e-14
        self.rejected({**files, SCREEN + ".json": _dumps(screen)}, SCREEN, "tolerance_m")

        # 测距与平移模相等，负误差再小也不能被舍入容限放过。
        screen["independent_center_distance"]["distance_m"] = 13/128
        screen["center_distance_error_m"] = 0
        self.reopen({**files, SCREEN + ".json": _dumps(screen)})
        screen["center_distance_error_m"] = -1e-15
        self.rejected({**files, SCREEN + ".json": _dumps(screen)}, SCREEN, "center_distance_error_m")

    def test_legacy_geometry_does_not_claim_holdout_or_bypass_generation(self):
        path = self.build(fixture_bytes(), geometry=self.geometry)
        files = read_entries(path.read_bytes())
        for kind, doc in (
            (CAMERA, {"K": [500, 500, 32, 24], "distortion": [0], "image_size_px": [64, 48]}),
            (SCREEN, {"width_m": 0.2, "height_m": 0.135, "rms_px": 0.01}),
        ):
            tool = json.loads(self.geometry[kind])
            for key in ("schema_version", "kind", "status", "provenance", "device_config_hash", "image_size_px"):
                doc[key] = tool[key]
            self.assertFalse(check_geometry_evidence(kind, doc, kind))
            files[kind + ".json"] = _dumps(doc)
            with self.assertRaisesRegex(ContractError, "max_pose_rms_px"):
                cal.build_profile(self.package, measurement_doc(), {kind: _dumps(doc)})
        lines = "\n".join(cal.summarize(self.reopen(files)))
        self.assertNotIn("留出最大 RMS", lines)
        self.assertIn("旧版条目", lines)

    def test_tool_fields_cannot_be_downgraded_to_legacy(self):
        for kind, raw in self.geometry.items():
            doc = json.loads(raw)
            self.assertTrue(check_geometry_evidence(kind, doc, kind))
            for key in doc.keys() - {"source"}:
                with self.subTest(kind=kind, missing=key), self.assertRaisesRegex(ContractError, key):
                    check_geometry_evidence(kind, {k: v for k, v in doc.items() if k != key}, kind)
        for kind, keys in (
            (CAMERA, ("views", "max_pose_rms_px", "camera_matrix_px", "observability_ratio")),
            (SCREEN, ("T_C_D", "independent_center_distance", "center_distance_error_m")),
        ):
            for key in keys:
                with self.subTest(only=key), self.assertRaises(ContractError):
                    check_geometry_evidence(kind, {key: None}, kind)

    def test_invalid_geometry_rejected_in_both_archives(self):
        path = self.build(fixture_bytes(), geometry=self.geometry)
        files = read_entries(path.read_bytes())
        for kind, field, value, message in (
            (SCREEN, "views.3.rms_px", 0.07, "rms_px"),
            (CAMERA, "views.0.rms_px", -0.01, "rms_px"),
            (CAMERA, "views.2.rms_px", 10**400, "rms_px"),
            (SCREEN, "views.3.split", "fit", "holdout"),
            (CAMERA, "views.1.split", "holdout", "fit"),
            (CAMERA, "views.3.pose_id", "board-0", "pose_id"),
            (SCREEN, "views.3.source", "synthetic/mirror/1/Y", "source"),
            (SCREEN, "views.3.reference_plane.offset_m", 0.44009, "reference_plane"),
            (SCREEN, "views.0.reference_plane.unit_normal_C", [0, 0, 2], "unit_normal_C"),
            (CAMERA, "camera_matrix_px.0.0", 0, "fx"),
            (CAMERA, "camera_matrix_px.1.2", 48.1, "主点"),
            (CAMERA, "pixel_origin", "center", "pixel_origin"),
            (CAMERA, "distortion_model", "fisheye", "distortion_model"),
            (CAMERA, "distortion_order.0", "k2", "distortion_order"),
            (CAMERA, "distortion_coefficients.4", 0.1, "fixed_zero"),
            (CAMERA, "fixed_zero.1", " ", "fixed_zero"),
            (CAMERA, "fixed_zero", ["k3", "skew", "fx"], "fixed_zero"),
            (CAMERA, "distortion_order.0", "fx", "distortion_order"),
            (SCREEN, "screen_axes", "origin at top left; x left, y down, z away from viewer", "screen_axes"),
            (CAMERA, "observability_ratio", 1.01, "observability_ratio"),
            (CAMERA, "observability_ratio", 1e-9, "observability_ratio"),
            (CAMERA, "parameter_uncertainty", {}, "parameter_uncertainty"),
            (SCREEN, "T_C_D.from_frame", "C", "from_frame"),
            (SCREEN, "T_C_D.rotation.0.0", 1, "行列式"),
            (SCREEN, "T_C_D.rotation.0.1", 0.01, "正交"),
            (SCREEN, "T_C_D.translation_m.0", 10**400, "T_C_D"),
            (SCREEN, "T_C_D.translation_m.2", 0.1, "平移模"),
            (SCREEN, "center_distance_error_m", 0.01, "center_distance_error_m"),
            (SCREEN, "center_distance_error_m", 0.0001, "center_distance_error_m"),
        ):
            with self.subTest(kind=kind, field=field, value=value):
                name = kind + ".json"
                doc = node = json.loads(files[name])
                *parts, key = field.split(".")
                for part in parts:
                    node = node[int(part) if isinstance(node, list) else part]
                node[int(key) if isinstance(node, list) else key] = value
                self.rejected({**files, name: _dumps(doc)}, kind, message)
        name = SCREEN + ".json"
        overflow = files[name].replace(b'"rms_px": 0.008', b'"rms_px": 1e999')
        self.rejected({**files, name: overflow}, SCREEN, "rms_px")

    def test_invalid_geometry_cannot_replace_existing_valid_profile(self):
        path = self.build(fixture_bytes(), geometry=self.geometry)
        original = path.read_bytes()
        entries = read_entries(original)
        index = json.loads(entries.pop("index.json"))
        doc = json.loads(entries[SCREEN + ".json"])
        del doc["views"]
        entries[SCREEN + ".json"] = _dumps(doc)
        with self.assertRaisesRegex(ContractError, "views"):
            cal.write_profile_zip(path, index, entries)
        self.assertEqual(path.read_bytes(), original)
        cal.open_profile(path)
