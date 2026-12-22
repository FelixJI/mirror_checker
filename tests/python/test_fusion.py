import copy
import unittest

from mirror_core.contracts import ContractError
from mirror_core.fusion import fuse_stations, simulate_fusion, simulation_blocks


class FusionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blocks, cls.grid = simulation_blocks("saddle")

    def test_paths_and_holes(self):
        report = fuse_stations(self.blocks, self.grid)
        self.assertEqual(report, fuse_stations(self.blocks[::-1], self.grid))
        revisit = dict(self.blocks[0], station_id="return")
        loop = fuse_stations([*self.blocks, revisit], self.grid)
        for result in (report, loop):
            self.assertAlmostEqual(result["fit"]["cxx"], .001, delta=1e-7)
            self.assertAlmostEqual(result["fit"]["cyy"], -.001, delta=1e-7)
            self.assertEqual(len(result["missing"]), 32)
            self.assertFalse(any(p["site_id"].startswith("24-") for p in result["samples"]))
            self.assertIsNone(result["fit"]["z0"])

    def test_weak_cylinder(self):
        report = simulate_fusion("cylinder_y")
        self.assertAlmostEqual(report["fit"]["cyy"], .0025, delta=1e-7)
        self.assertAlmostEqual(report["fit"]["cxx"], 0, delta=1e-7)

    def test_constrained_correction(self):
        blocks = copy.deepcopy(self.blocks)
        blocks[1]["T_M_P"]["translation_m"][2] = 5e-6
        report = fuse_stations(blocks, self.grid)
        corrected = report["poses"][1]["corrected_T_M_P"]
        self.assertLess(abs(corrected["translation_m"][2]), 2e-6)
        self.assertLess(report["max_overlap_sigma"], .1)
        blocks[1]["T_M_P"]["translation_m"][2] = .001
        with self.assertRaisesRegex(ContractError, "约束"):
            fuse_stations(blocks, self.grid)

    def test_reject_incompatible_or_disconnected(self):
        for field, value in (("layout_id", "other"), ("pose_sigma", None),
                             ("provenance", "device"), ("sigma_slope", float("nan"))):
            with self.subTest(field=field), self.assertRaises(ContractError):
                fuse_stations([dict(self.blocks[0], **{field: value}), *self.blocks[1:]], self.grid)
        with self.assertRaisesRegex(ContractError, "重叠"):
            fuse_stations(self.blocks[::2], self.grid)
        blocks = copy.deepcopy(self.blocks)
        blocks[1]["pixels"][0]["point_p_m"][2] += 2e-5
        with self.assertRaisesRegex(ContractError, "残差"):
            fuse_stations(blocks, self.grid)
