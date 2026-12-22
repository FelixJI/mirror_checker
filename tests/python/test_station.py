import copy
import json
import unittest

from mirror_core.contracts import ContractError
from mirror_core.station import make_station, replay_station, solve_station


class StationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = make_station("cylinder_pos")

    def test_replay_reads_frames_and_rotates_normals_without_translation(self):
        doc = json.loads(json.dumps(self.doc))
        doc["station_id"] = "anonymous"
        doc["T_M_P"]["rotation"] = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        doc["T_M_P"]["translation_m"] = [0.1, -0.3, 1.0]
        result = replay_station(doc)
        self.assertEqual(result, replay_station(doc))
        self.assertAlmostEqual(result["fit"]["cxx"], 1/400, delta=2e-8)
        self.assertAlmostEqual(result["fit"]["cyy"], 0, delta=2e-8)
        self.assertEqual(result["point_geometry_provenance"], "model_intersection")
        self.assertFalse(result["quality"]["quantitative"])
        p = result["pixels"][0]
        x, y, z = p["point_p_m"]
        self.assertEqual(p["point_m"], [-y + 0.1, x - 0.3, z + 1])
        nx, ny, nz = p["normal_p"]
        self.assertEqual(p["normal_m"], [-ny, nx, nz])
        self.assertEqual(p["pixel"], [4, 0])
        self.assertLess(p["screen_uv"][0], 0.5)
        self.assertGreater(p["screen_uv"][1], 0.5)

    def test_rejects_bad_geometry_direction_marker_and_phase(self):
        for mutate in (
            lambda d: d.pop("reference_plane_p"),
            lambda d: d["reference_plane_p"].update(normal=[0, 0, True]),
            lambda d: d["reference_plane_p"].update(normal=[0, 0, -1]),
            lambda d: d["reference_plane_p"].update(point_m=[0, 0, 0.2]),
            lambda d: d.update(provenance="device"),
            lambda d: d.update(image_axes="mirrored"),
            lambda d: d["distance"].update(value_m=0.18),
            lambda d: d["distance"]["end"].update(frame="C"),
            lambda d: d["T_M_P"]["rotation"][0].__setitem__(0, -1),
            lambda d: d["frames"].pop(),
            lambda d: d["frames"][2].update(pattern="x/0.9/0"),
            lambda d: d["frames"][-1]["intensities"].__setitem__(96, 0),
            lambda d: d["frames"][5]["intensities"].__setitem__(10, 0.3),
            lambda d: d["frames"][1]["intensities"].__setitem__(55, float("nan")),
        ):
            doc = copy.deepcopy(self.doc)
            mutate(doc)
            with self.assertRaises(ContractError):
                solve_station(doc)

    def test_missing_pixels_not_filled(self):
        doc = copy.deepcopy(self.doc)
        for frame in doc["frames"]:
            frame["intensities"][4] = 0
        self.assertNotIn((4, 0), {p.pixel for p in solve_station(doc).pixels})
