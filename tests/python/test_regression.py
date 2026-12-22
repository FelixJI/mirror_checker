import unittest

from mirror_core.contracts import ContractError
from mirror_core.optics.cases import CASES
from mirror_core.regression import run_regression


def record(sample, ratio, **changes):
    return dict(device="tablet", device_id="t1", config_id="c", scene_id="s", cell_id="a",
                sample_id=sample, ratio=ratio, role="repeat") | changes


class RegressionTest(unittest.TestCase):
    def test_separate_evidence(self):
        report = run_regression({"fit_ids": ["f"], "records": [
            record("a", 0.99), record("b", 1.01),
            record("c", 1.02, role="independent", reference_id="r", reference_ratio=1),
            record("d", 0.99, role="independent", reference_id="r", reference_ratio=1),
            record("e", 1, config_id="other"),
        ]})
        self.assertFalse(report["quantitative"])
        self.assertTrue(report["all_passed"], [r for r in report["synthetic"] if not r["passed"]])
        self.assertEqual({r["case"] for r in report["synthetic"]}, set(CASES))
        self.assertEqual(report["devices"]["phone"]["status"], "missing")
        first, second = report["devices"]["tablet"]["groups"]
        self.assertAlmostEqual(first["repeat_sd_pp"], 2**0.5)
        self.assertAlmostEqual(first["worst_abs_pp"], 2)
        self.assertAlmostEqual(first["mean_signed_pp"], 0.5)
        self.assertIsNone(second["repeat_sd_pp"])
        self.assertIsNone(second["worst_abs_pp"])

    def test_evidence_overlap_and_nonfinite(self):
        for rows in ([record("f", 1)], [record("a", 1), record("a", 1)],
                     [record("a", 1, role="independent", reference_id="f", reference_ratio=1)],
                     [record("a", 1, role="independent", reference_id="a", reference_ratio=1)],
                     [record("a", float("nan"))]):
            with self.assertRaises(ContractError):
                run_regression({"fit_ids": ["f"], "records": rows})
