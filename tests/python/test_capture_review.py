"""原帧复核使用手算的 2×2 亮度样本，另外核对已通过读包器的旧版会话。"""

import copy
import json
import unittest
import zipfile

from mirror_core.capture_review import inspect_capture
from mirror_core.contracts import ContractError
from mirror_core.session import SessionPackage

from .util import FIXTURE


DARK = bytes(4)
LIGHT = bytes([255] * 4)
BANDS = bytes([0, 255, 0, 255])


def _sample(*groups, kinds=("black", "white"), status="complete"):
    """按读包器的顺序提供内存原帧，不要求分析器自行开包。不同区域复用同一文件名。"""
    package = SessionPackage(FIXTURE)
    package.session = {"capture_status": status}
    patterns = [
        {"pattern_id": f"p{i}", "display_order": i, "kind": kind}
        for i, kind in enumerate(kinds)
    ]
    repeats = len(groups[0]) // len(kinds) if groups else 1
    package.recipe = {"patterns": patterns[::-1], "repeats": repeats, "camera": {"mode": "auto"}}
    files = {}
    for patch, images in enumerate(groups, 1):
        patch_id = f"P{len(groups) - patch + 1}"
        base = f"patches/{patch_id}/attempts/A"
        frames = []
        for i, pixels in enumerate(images):
            name = f"frames/{i}.bin"
            files[f"{base}/{name}"] = pixels
            frames.append({
                "frame_index": i, "pattern_id": patterns[i % len(kinds)]["pattern_id"],
                "file": name, "format": "raw8", "width_px": 2, "height_px": 2,
                "sensor_timestamp_ns": str(9007199254740993 + i),
                "timestamp_source": "REALTIME", "exposure_time_ns": "12345",
            })
        package.attempts.append({
            "_path": f"{base}/attempt.json", "patch_id": patch_id, "attempt_id": "A",
            "capture_status": status, "frames": frames,
        })
    return package, files


class CaptureReviewTests(unittest.TestCase):
    def test_real_legacy_archive_without_black_white_or_registered_stats(self):
        package = SessionPackage.open(FIXTURE)
        with zipfile.ZipFile(FIXTURE) as archive:
            summary, rows = inspect_capture(package, archive.read)
        self.assertEqual("raw8-1", summary["version"])
        self.assertEqual("review", summary["action"])
        self.assertEqual(0, summary["pairs"])
        self.assertIsNone(summary["first_pair"])
        self.assertEqual(0, summary["conflict_frames"])
        self.assertEqual(package.total_frames, len(rows))
        self.assertEqual(("gray", 127, 127), (rows[-1]["kind"], rows[-1]["y_min"], rows[-1]["y_max"]))

    def test_original_sequence_paths_and_counts_from_bytes(self):
        package, files = _sample(
            (bytes([0, 1, 2, 255]), BANDS, bytes([16] * 4)), kinds=("white", "gray", "black"),
        )
        frame = package.attempts[0]["frames"][0]
        frame.update(y_min=0, y_max=255, y_zero_pixels=1, y_full_scale_pixels=1)
        before = copy.deepcopy(package.attempts)
        summary, rows = inspect_capture(package, files.__getitem__)
        self.assertEqual(before, package.attempts)
        self.assertEqual((summary, rows), inspect_capture(package, files.__getitem__))
        self.assertEqual(["p0", "p1", "p2"], [r["pattern_id"] for r in rows])
        self.assertEqual(["white", "gray", "black"], [r["kind"] for r in rows])
        self.assertEqual([64.5, 127.5, 16], [r["mean_y"] for r in rows])
        self.assertEqual([0, 0, 16], [r["y_min"] for r in rows])
        self.assertEqual([255, 255, 16], [r["y_max"] for r in rows])
        self.assertEqual([1, 2, 0], [r["y_zero_pixels"] for r in rows])
        self.assertEqual([1, 2, 0], [r["y_full_scale_pixels"] for r in rows])
        self.assertEqual(3, summary["y_zero_pixels"])
        self.assertEqual(3, summary["y_full_scale_pixels"])
        self.assertEqual("9007199254740993", rows[0]["sensor_timestamp_ns"])
        self.assertEqual("12345", rows[0]["exposure_time_ns"])
        self.assertEqual("review", summary["action"])
        self.assertEqual({}, rows[0]["conflicts"])
        self.assertIsNone(rows[1]["pair"])
        pair = {
            "attempt_index": 0, "cycle_index": 0, "black_frame_index": 2, "white_frame_index": 0,
            "black_mean_y": 16, "white_mean_y": 64.5, "unchanged": False,
        }
        self.assertEqual(pair, summary["first_pair"])
        self.assertEqual(pair, rows[0]["pair"])
        self.assertEqual(pair, rows[2]["pair"])

    def test_changed_black_white_including_same_mean_and_inversion_only_prompt_review(self):
        for images in (
            (DARK, LIGHT), (LIGHT, DARK), (bytes([16] * 4), bytes([235] * 4)),
            (BANDS, BANDS[::-1]), (DARK, bytes([0, 0, 0, 1])),
        ):
            with self.subTest(images=images):
                package, files = _sample(images)
                summary, _ = inspect_capture(package, files.__getitem__)
                self.assertEqual("review", summary["action"])
                self.assertEqual(1, summary["pairs"])
                self.assertEqual(0, summary["unchanged_pairs"])
                self.assertIsNone(summary["first_unchanged_pair"])
                self.assertEqual(int(images == (LIGHT, DARK)), summary["lower_white_pairs"])

    def test_later_lower_white_pair_is_located_without_a_retake_verdict(self):
        package, files = _sample((DARK, LIGHT, BANDS, BANDS[::-1]), (DARK, LIGHT, LIGHT, DARK))
        summary, rows = inspect_capture(package, files.__getitem__)
        self.assertEqual("review", summary["action"])
        self.assertEqual(1, summary["lower_white_pairs"])
        point = summary["first_lower_white_pair"]
        self.assertEqual((1, 1, 2, 3), (point["attempt_index"], point["cycle_index"],
                                       point["black_frame_index"], point["white_frame_index"]))
        self.assertEqual(point, rows[6]["pair"])

    def test_identical_uniform_black_and_white_are_located_even_without_endpoints(self):
        for image, zeros, full in ((DARK, 8, 0), (LIGHT, 0, 8), (bytes([64] * 4), 0, 0)):
            with self.subTest(image=image):
                package, files = _sample((image, image))
                summary, rows = inspect_capture(package, files.__getitem__)
                self.assertEqual("retake", summary["action"])
                self.assertEqual(zeros, summary["y_zero_pixels"])
                self.assertEqual(full, summary["y_full_scale_pixels"])
                self.assertEqual(1, summary["unchanged_pairs"])
                self.assertEqual(summary["first_unchanged_pair"], rows[0]["pair"])
                self.assertEqual(summary["first_unchanged_pair"], rows[1]["pair"])

    def test_never_make_a_pair_from_ambiguous_or_missing_roles(self):
        for kinds in (("black",), ("gray", "white"), ("black", "black", "white")):
            with self.subTest(kinds=kinds):
                package, files = _sample((DARK,) * len(kinds), kinds=kinds)
                summary, rows = inspect_capture(package, files.__getitem__)
                self.assertEqual("review", summary["action"])
                self.assertEqual(0, summary["pairs"])
                self.assertTrue(all(r["pair"] is None for r in rows))

    def test_pairs_never_cross_attempts_or_repeats_and_retake_is_located(self):
        package, files = _sample((DARK, LIGHT, LIGHT, DARK), (DARK, LIGHT, BANDS, BANDS))
        reads = []

        def read(path):
            reads.append(path)
            return files[path]

        summary, rows = inspect_capture(package, read)
        self.assertEqual(list(files), reads)
        self.assertEqual(reads, [r["path"] for r in rows])
        self.assertEqual(["P2"] * 4 + ["P1"] * 4, [r["patch_id"] for r in rows])
        self.assertEqual(2, summary["attempts"])
        self.assertEqual(8, summary["frames"])
        self.assertEqual(4, summary["pairs"])
        self.assertEqual(1, summary["unchanged_pairs"])
        self.assertEqual("retake", summary["action"])
        evidence = summary["first_unchanged_pair"]
        self.assertEqual(1, evidence["attempt_index"])
        self.assertEqual(1, evidence["cycle_index"])
        self.assertEqual((2, 3), (evidence["black_frame_index"], evidence["white_frame_index"]))
        self.assertEqual(evidence, rows[-1]["pair"])
        self.assertTrue(evidence["unchanged"])

    def test_conflict_anywhere_precedes_retake_and_counts_frames_not_fields(self):
        package, files = _sample((DARK, DARK), (BANDS, LIGHT))
        first, second = package.attempts[1]["frames"]
        first.update(y_min=1, y_max=3, y_zero_pixels=1, y_full_scale_pixels=0)
        second.update(y_zero_pixels=0, y_full_scale_pixels=1)
        summary, rows = inspect_capture(package, files.__getitem__)
        self.assertEqual("check_export", summary["action"])
        self.assertEqual(2, summary["conflict_frames"])
        self.assertEqual(1, summary["unchanged_pairs"])
        self.assertEqual(10, summary["y_zero_pixels"])
        self.assertEqual(6, summary["y_full_scale_pixels"])
        conflicts = {
            "y_min": {"registered": 1, "actual": 0}, "y_max": {"registered": 3, "actual": 255},
            "y_zero_pixels": {"registered": 1, "actual": 2},
            "y_full_scale_pixels": {"registered": 0, "actual": 2},
        }
        self.assertEqual(conflicts, rows[2]["conflicts"])
        self.assertEqual({"attempt_index": 1, "frame_index": 0, "conflicts": conflicts},
                         summary["first_conflict"])
        self.assertEqual(["y_full_scale_pixels"], list(rows[3]["conflicts"]))

    def test_invalid_registration_cannot_masquerade_as_zero_or_inflate_the_report(self):
        package, files = _sample((DARK, DARK) * 100)
        for frame in package.attempts[0]["frames"]:
            frame.update(y_min=False, y_max={"bad": "x" * 10000}, y_full_scale_pixels=float("nan"))
        summary, rows = inspect_capture(package, files.__getitem__)
        self.assertEqual("check_export", summary["action"])
        self.assertEqual(200, summary["conflict_frames"])
        self.assertEqual(100, summary["unchanged_pairs"])
        self.assertEqual(800, summary["y_zero_pixels"])
        self.assertEqual({"y_min", "y_max", "y_full_scale_pixels"}, set(rows[-1]["conflicts"]))
        self.assertLess(len(json.dumps(summary, allow_nan=False)), 2048)
        json.dumps(rows, allow_nan=False)

    def test_state_precedes_conflicts_and_no_change_including_no_attempts(self):
        for status, action in (("collecting", "wait"), ("aborted", "recover")):
            with self.subTest(status=status):
                package, files = _sample(status=status)
                summary, rows = inspect_capture(package, files.__getitem__)
                self.assertEqual(action, summary["action"])
                self.assertEqual([], rows)
                self.assertEqual(0, summary["frames"])
                self.assertEqual(0, summary["missing_exposure_frames"])
                self.assertEqual(0, summary["unknown_clock_frames"])
                package, files = _sample((DARK, DARK), status=status)
                package.attempts[0]["frames"][1].update(y_max=1)
                summary, rows = inspect_capture(package, files.__getitem__)
                self.assertEqual(action, summary["action"])
                self.assertEqual(status, rows[1]["capture_status"])
                self.assertEqual(1, summary["unchanged_pairs"])
                self.assertEqual(1, summary["conflict_frames"])

    def test_actual_exposure_and_clock_limits_are_local_to_each_attempt(self):
        package, files = _sample((DARK, LIGHT), (DARK, LIGHT), (DARK, LIGHT))
        package.recipe["camera"]["exposure_time_ns"] = "12345"
        for frame in package.attempts[0]["frames"]:
            frame.update(timestamp_source="UNKNOWN")
        package.attempts[2]["frames"][1].update(timestamp_source="UNKNOWN", exposure_time_ns=None)
        summary, rows = inspect_capture(package, files.__getitem__)
        self.assertEqual("review", summary["action"])
        self.assertIsNone(rows[-1]["exposure_time_ns"])
        self.assertEqual(1, summary["missing_exposure_frames"])
        self.assertEqual(3, summary["unknown_clock_frames"])
        self.assertEqual(1, summary["mixed_clock_attempts"])
        self.assertEqual(0, summary["first_unknown_clock"]["attempt_index"])
        self.assertEqual(2, summary["first_missing_exposure"]["attempt_index"])
        self.assertEqual(1, summary["first_missing_exposure"]["frame_index"])
        self.assertEqual(2, summary["first_mixed_clock"]["attempt_index"])
        self.assertEqual(1, summary["first_mixed_clock"]["frame_index"])
        self.assertEqual(0, summary["first_zero"]["frame_index"])
        self.assertEqual(1, summary["first_full_scale"]["frame_index"])

    def test_transfer_in_progress_precedes_retake(self):
        package, files = _sample((DARK, DARK))
        package.session["transfer_status"] = "transferring"
        summary, _ = inspect_capture(package, files.__getitem__)
        self.assertEqual("check_transfer", summary["action"])
        self.assertEqual(1, summary["unchanged_pairs"])

    def test_failed_raw_read_produces_no_advice(self):
        package, _ = _sample((DARK, DARK))
        with self.assertRaisesRegex(ContractError, "frames/0.bin"):
            inspect_capture(package, lambda path: bytes(3))
