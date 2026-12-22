import json
import math
import unittest
from dataclasses import replace

from mirror_core.contracts import ContractError
from mirror_core.observation import Scene, observe_case, observe_solution, observe_surface
from mirror_core.optics.cases import run_case
from mirror_core.optics.surfaces import (
    CylinderSurface, HeightSurface, PlaneSurface, SphereSurface, TiltedPlaneSurface,
)


def observe(surface, scene=Scene(), **kwargs):
    return observe_surface(surface, scene, reference_plane=surface.reference_plane,
                           bounds_m=(-0.1, 0.1, -0.1, 0.1), **kwargs)


class ObservationTest(unittest.TestCase):
    def test_same_target_and_reference_tilt(self):
        scene = Scene((0.02, -0.03, 0.6), (0.04, 0.01, 1.2))
        for surface in (PlaneSurface(), TiltedPlaneSurface(0.02, -0.01)):
            result = observe(surface, scene)["metrics"]
            self.assertAlmostEqual(result["Mx"], 1)
            self.assertAlmostEqual(result["My"], 1)
            self.assertAlmostEqual(result["shear_rad"], 0)
        result = observe(CylinderSurface(10), scene)["metrics"]
        self.assertNotAlmostEqual(result["actual"]["hit_m"][0], result["ideal"]["hit_m"][0])
        # 平面镜等效于 z=-1.2 的虚目标。
        self.assertAlmostEqual(result["ideal"]["hit_m"][0], 0.02 + 0.02/3)

    def test_analytic_inverse_not_backward_scale(self):
        scene = Scene((0, 0, 0.5), (0, 0, 1.5))
        for sign in (-1, 1):
            expected_j = 2 - 2*0.5*1.5*sign/10
            expected = 2/expected_j
            for axis in ("x", "y"):
                result = observe(CylinderSurface(10, sign, axis), scene)["metrics"]
                index = int(axis == "y")
                self.assertAlmostEqual(result["actual"]["J_m_per_rad"][index][index], expected_j)
                self.assertAlmostEqual(result["Mx"], expected if axis == "x" else 1)
                self.assertAlmostEqual(result["My"], expected if axis == "y" else 1)
            sphere = observe(SphereSurface(10, sign), scene)["metrics"]
            self.assertAlmostEqual(sphere["Mx"], expected)
            self.assertAlmostEqual(sphere["My"], expected)
            self.assertAlmostEqual(sphere["ratio"], 1)

    def test_cross_term_produces_shear(self):
        class CrossTerm(HeightSurface):
            def height(self, x, y):
                return 0.05*x*y

            def gradient(self, x, y):
                return 0.05*y, 0.05*x

        metrics = observe(CrossTerm())["metrics"]
        self.assertAlmostEqual(metrics["shear_rad"], 2*math.atan(0.05))
        self.assertAlmostEqual(metrics["rotation_rad"], 0)

    def test_fold_outside_and_missing(self):
        for result in (observe(SphereSurface(1)), observe(CylinderSurface(0.9)),
                       observe(PlaneSurface(), Scene(target_m=(2, 0, 1))),
                       observe(PlaneSurface(), supported=lambda x, y: False)):
            self.assertEqual(result["status"], "unavailable")
            self.assertIsNone(result["metrics"])
        for distance in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ContractError):
                Scene(eye_m=(0, 0, distance))

    def test_case_fit_and_intervals(self):
        result = observe_case("cylinder_neg")
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["status"], "model_inference")
        self.assertFalse(result["quantitative"])
        self.assertAlmostEqual(result["metrics"]["Mx"], 200/201, places=6)
        low, high = result["intervals"]["ratio"]
        self.assertLess(low, result["metrics"]["ratio"])
        self.assertGreater(high, result["metrics"]["ratio"])

    def test_gap_inside_bounding_box(self):
        solution = run_case("plane").solve_result
        pixels = tuple(p for p in solution.pixels if abs(p.intersection_m[0]) > 0.01)
        result = observe_solution(replace(solution, pixels=pixels), Scene())
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["metrics"])

    def test_station_mounting_rotation(self):
        from mirror_core.station import make_station
        from mirror_core.observation import observe_station

        doc = make_station("cylinder_pos")
        doc["T_M_P"]["rotation"] = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        result = observe_station(doc)
        self.assertAlmostEqual(result["metrics"]["My"], 200/199, places=6)
        self.assertAlmostEqual(result["metrics"]["Mx"], 1, places=6)
        doc["T_M_P"]["translation_m"] = [0, 0, 0.1]
        shifted = observe_station(doc)
        self.assertAlmostEqual(shifted["metrics"]["My"], 200/199.1, places=6)
        self.assertEqual(shifted["reference_plane"]["point_m"], (0, 0, 0.1))

    def test_tilted_reference_follows_pose_without_station_name(self):
        from mirror_core.station import make_station
        from mirror_core.observation import observe_station

        doc = make_station("tilted_plane")
        doc["station_id"] = "independent"
        for angle in (0, 0.01):
            c, s = math.cos(angle), math.sin(angle)
            doc["T_M_P"]["rotation"] = [[c, 0, s], [0, 1, 0], [-s, 0, c]]
            doc["T_M_P"]["translation_m"] = [0.001, 0.002, 0.01]
            report = observe_station(doc)
            metrics = report["metrics"]
            self.assertAlmostEqual(metrics["Mx"], 1, places=8)
            self.assertAlmostEqual(metrics["My"], 1, places=8)
            self.assertAlmostEqual(metrics["shear_rad"], 0, places=8)
            nx, _, nz = doc["reference_plane_p"]["normal"]
            self.assertAlmostEqual(report["reference_plane"]["normal"][0], c*nx+s*nz)

    def test_ripple_aliases_coarse_grid(self):
        from mirror_core.optics.surfaces import RippleSurface

        for wavelength in (0.01, 0.0001, 1e-6):
            report = observe(RippleSurface(0, 1e-4, wavelength))
            self.assertEqual(report["status"], "unavailable")
            self.assertIsNone(report["metrics"])
        self.assertEqual(observe(RippleSurface(0, 1e-7, 0.01))["status"], "model_inference")
