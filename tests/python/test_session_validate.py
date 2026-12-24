"""会话包契约校验测试：验收 PR-01 的各项明确报错。"""

import json
import tempfile
import unittest
from pathlib import Path

from mirror_core import contracts
from mirror_core.canonical import canonical_json_bytes, canonical_sha256, hash_object_excluding
from mirror_core.session import SessionPackage

from .util import edit_json, fixture_bytes, read_entries, rewrite

ATTEMPT_JSON = "patches/P0001/attempts/A001/attempt.json"
OBSERVATIONS_JSON = "patches/P0001/attempts/A001/observations.json"
FRAME_7 = "patches/P0001/attempts/A001/frames/0007.bin"


class ValidSessionTests(unittest.TestCase):
    def test_fixture_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.zip"
            path.write_bytes(fixture_bytes())
            package = SessionPackage.open(path)
        self.assertEqual(package.provenance, "synthetic")
        self.assertEqual(package.capture_status, "complete")
        self.assertEqual(package.calibration_id, "cal-synthetic-0001")
        self.assertEqual(package.total_frames, 18)
        self.assertEqual(len(package.attempts), 1)
        self.assertEqual(package.session_id, "5f2c1a4e-8b3d-4c6a-9e0f-1a2b3c4d5e6f")


    def test_diagnostic_can_record_missing_geometry_and_exposure(self):
        entries = read_entries(fixture_bytes())
        session = json.loads(entries["session.json"])
        device = json.loads(entries["device.json"])
        recipe = json.loads(entries["recipe.json"])
        attempt = json.loads(entries[ATTEMPT_JSON])
        device["camera"]["stream"].update(fps=None, target_fps=30, fps_range_min=15, fps_range_max=30)
        device["display"]["effective_luminous"] = {"present": False}
        device["device_config"]["display"] = device["display"]
        device["device_config_hash"] = canonical_sha256(device["device_config"])
        recipe["applicable_calibration_id"] = None
        recipe["applicable_device_config_hash"] = device["device_config_hash"]
        recipe["camera"]["exposure_time_ns"] = None
        recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
        attempt["calibration_id"] = None
        attempt["device_config_hash"] = device["device_config_hash"]
        attempt["recipe_hash"] = recipe["recipe_hash"]
        attempt["frames"][0]["exposure_time_ns"] = None
        session["device"]["config_hash"] = device["device_config_hash"]
        session["recipe"]["recipe_hash"] = recipe["recipe_hash"]
        session["calibration"] = {"present": False, "calibration_id": None}
        session["layout"] = {"present": False}
        changes = {
            "device.json": canonical_json_bytes(device),
            "recipe.json": canonical_json_bytes(recipe),
            ATTEMPT_JSON: canonical_json_bytes(attempt),
            "layout.json": None,
            **{name: None for name in entries if name.startswith("calibration/")},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.zip"
            changes["session.json"] = canonical_json_bytes(session)
            path.write_bytes(rewrite(fixture_bytes(), changes))
            with self.assertRaisesRegex(contracts.ContractError, "仅诊断会话.*camera.stream.fps"):
                SessionPackage.open(path)
            session["support_status"] = "diagnostic"
            changes["session.json"] = canonical_json_bytes(session)
            path.write_bytes(rewrite(fixture_bytes(), changes))
            package = SessionPackage.open(path)

        self.assertEqual(package.summary()["support_status"], "diagnostic")
        self.assertIsNone(package.device["camera"]["stream"]["fps"])
        self.assertEqual(package.device["camera"]["stream"]["target_fps"], 30)
        self.assertIsNone(package.calibration_id)
        self.assertEqual(package.layout, {})
        self.assertEqual(package.total_frames, 18)


class CaptureRecordTests(unittest.TestCase):
    """清单完整时还要核对尝试索引、原包归属与传感器序列。"""

    def setUp(self):
        self.data = fixture_bytes()
        self.entries = read_entries(self.data)
        self.session = json.loads(self.entries["session.json"])
        self.attempt = json.loads(self.entries[ATTEMPT_JSON])
        self.refs = self.session["patches"][0]["attempts"]
        self.changes = {}

    def open_package(self):
        changes = {"session.json": canonical_json_bytes(self.session),
                   ATTEMPT_JSON: canonical_json_bytes(self.attempt), **self.changes}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capture.zip"
            path.write_bytes(rewrite(self.data, changes))
            return SessionPackage.open(path)

    def test_session_references_and_sources_must_match(self):
        for field in ("device", "recipe", "layout"):
            key = field + "_id"
            ref = self.session[field]
            original = ref[key]
            for value in (None, "another"):
                with self.subTest(field=field, value=value):
                    ref[key] = value
                    with self.assertRaisesRegex(contracts.ContractError, field + ".*重新导出"):
                        self.open_package()
            ref[key] = original
        recipe_id = self.session["recipe"].pop("recipe_id")
        self.assertEqual(self.open_package().recipe["recipe_id"], recipe_id)
        self.session["recipe"]["recipe_id"] = recipe_id
        for name in ("device.json", "recipe.json", "layout.json", "calibration/index.json"):
            for value in (None, "device"):
                with self.subTest(name=name, provenance=value):
                    doc = json.loads(self.entries[name])
                    if value is None:
                        del doc["provenance"]
                    else:
                        doc["provenance"] = value
                    self.changes = {name: canonical_json_bytes(doc)}
                    with self.assertRaisesRegex(contracts.ContractError, name + ".*provenance.*重新导出"):
                        self.open_package()

    def test_camera_rate_outside_floating_point_range_is_a_recoverable_contract_error(self):
        device = json.loads(self.entries["device.json"])
        device["camera"]["stream"]["fps"] = 10 ** 399
        self.changes["device.json"] = canonical_json_bytes(device)
        with self.assertRaisesRegex(contracts.ContractError, "device.json.*camera.stream.fps.*重新导出"):
            self.open_package()

    def test_calibration_index_and_embedded_items_must_agree(self):
        name = "calibration/index.json"
        index = json.loads(self.entries[name])
        first, second = index["items"][:2]
        path = "calibration/" + first["file"]
        body = json.loads(self.entries[path])
        for key, value in (("provenance", "device"), ("status", "validated"), ("kind", second["kind"]),
                           ("calibration_id", "other"), ("device_config_hash", "0" * 64), ("schema_version", "2.0.0")):
            with self.subTest(key=key):
                self.changes = {path: canonical_json_bytes({**body, key: value})}
                with self.assertRaisesRegex(contracts.ContractError, path + ".*" + key):
                    self.open_package()
        for items in ([], [second], [first, first], [first, {**second, "file": first["file"]}],
                      [{**first, "status": "preliminary"}], [{**first, "provenance": "device"}]):
            with self.subTest(items=items):
                self.changes = {name: canonical_json_bytes({**index, "items": items})}
                with self.assertRaisesRegex(contracts.ContractError, "calibration/.*重新导出"):
                    self.open_package()
        conditions = index["applicable_conditions"]
        for source in (None, {}, {"device_id": None}, {"device_id": "  "}, {"device_id": self.session["device"]["device_id"]}):
            conditions["source_device"] = source
            self.changes = {name: canonical_json_bytes(index)}
            self.assertEqual(self.open_package().total_frames, 18)
        conditions["source_device"] = {"device_id": "other"}
        self.changes = {name: canonical_json_bytes(index)}
        with self.assertRaisesRegex(contracts.ContractError, "source_device.device_id"):
            self.open_package()

    def test_same_id_does_not_override_recorded_source_device_conflicts(self):
        device = json.loads(self.entries["device.json"])
        device.update(android={"version_release": "13", "sdk_int": 33}, build_fingerprint="test-firmware-A")
        self.changes["device.json"] = canonical_json_bytes(device)
        name = "calibration/index.json"
        index = json.loads(self.entries[name])
        source = {"device_id": device["device_id"], "model": device["model"], "android": device["android"]}
        index["applicable_conditions"]["source_device"] = source
        self.changes[name] = canonical_json_bytes(index)
        self.assertEqual(self.open_package().total_frames, 18)
        index["applicable_conditions"]["source_device"] = {**source, "android": {"sdk_int": "033"}}
        self.changes[name] = canonical_json_bytes(index)
        self.assertEqual(self.open_package().total_frames, 18)
        for raw in (b"33e0", b"330E-1", b'"33e0"', b'" 33e0 "', b'"\\r330E-1\\n"', b'"+033"', b'"34.0"', b'"2147483648"'):
            with self.subTest(sdk=raw):
                self.changes[name] = canonical_json_bytes(index).replace(b'"033"', raw)
                self.assertEqual(self.open_package().total_frames, 18)
        for raw in (b"34e0", b"340E-1", b"3.4e1", b'"34e0"', b'"0034e+00"', b"2147483648e0",
                    b'" 34e0 "', b'" 34 "', b'"\\t340e-1"', b'"34\\n"'):
            with self.subTest(sdk=raw):
                self.changes[name] = canonical_json_bytes(index).replace(b'"033"', raw)
                with self.assertRaisesRegex(contracts.ContractError, "source_device.android.sdk_int.*重新导出"):
                    self.open_package()
        for field, change in (("model", {"model": "other-model"}),
                              ("version_release", {"android": {"version_release": "14"}}),
                              ("sdk_int", {"android": {"sdk_int": 34}}),
                              ("sdk_int", {"android": {"sdk_int": "34"}}),
                              ("sdk_int", {"android": {"sdk_int": 2147483648}}),
                              ("build_fingerprint", {"android": {"build_fingerprint": "test-firmware-B"}})):
            with self.subTest(field=field):
                index["applicable_conditions"]["source_device"] = {**source, **change}
                self.changes[name] = canonical_json_bytes(index)
                with self.assertRaisesRegex(contracts.ContractError, "source_device.*" + field + ".*重新导出") as error:
                    self.open_package()
                self.assertNotIn("test-firmware-", str(error.exception))

    def test_recipe_applies_to_this_calibration_and_absence_is_explicit(self):
        recipe = json.loads(self.entries["recipe.json"])
        for value in ("another", None):
            recipe["applicable_calibration_id"] = value
            recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
            self.changes = {"recipe.json": canonical_json_bytes(recipe)}
            self.attempt["recipe_hash"] = self.session["recipe"]["recipe_hash"] = recipe["recipe_hash"]
            with self.assertRaisesRegex(contracts.ContractError, "recipe.json.*applicable_calibration_id"):
                self.open_package()

        self.session["support_status"] = "diagnostic"
        self.session["calibration"] = {"present": False, "calibration_id": None}
        self.attempt["calibration_id"] = None
        with self.assertRaisesRegex(contracts.ContractError, "calibration/"):
            self.open_package()
        self.changes.update({k: None for k in self.entries if k.startswith("calibration/")})
        self.assertIsNone(self.open_package().calibration_id)
        self.session["calibration"]["calibration_id"] = "leftover"
        with self.assertRaisesRegex(contracts.ContractError, "calibration_id"):
            self.open_package()
        self.session["calibration"]["calibration_id"] = None
        del self.attempt["calibration_id"]
        with self.assertRaisesRegex(contracts.ContractError, "attempt.json.*calibration_id"):
            self.open_package()

    def test_stream_snapshot_checks_flat_and_nested_fields_before_frame_analysis(self):
        device = json.loads(self.entries["device.json"])
        camera = device["camera"]
        for field in ("camera_id", "width_px", "height_px", "format"):
            with self.subTest(field=field):
                owner = camera if field == "camera_id" else camera["stream"]
                original = owner[field]
                owner[field] = "other" if isinstance(original, str) else original + 1
                self.changes = {"device.json": canonical_json_bytes(device)}
                with self.assertRaisesRegex(contracts.ContractError, "device.json.*" + field + ".*device_config"):
                    self.open_package()
                owner[field] = original

        # 嵌套格式仿安卓导出。保留一致的扁平记录，嵌套矛盾不能被遮住。
        device["device_config"]["stream"] = {**camera["stream"], "width_px": 1}
        device["device_config_hash"] = canonical_sha256(device["device_config"])
        self.session["device"]["config_hash"] = device["device_config_hash"]
        self.changes = {"device.json": canonical_json_bytes(device)}
        with self.assertRaisesRegex(contracts.ContractError, "width_px.*device_config.stream.width_px"):
            self.open_package()

    def test_pattern_id_must_match_the_entire_string(self):
        recipe = json.loads(self.entries["recipe.json"])
        label = "1\n"
        recipe["patterns"][0]["pattern_id"] = label
        recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
        self.changes["recipe.json"] = canonical_json_bytes(recipe)
        self.session["recipe"]["recipe_hash"] = self.attempt["recipe_hash"] = recipe["recipe_hash"]
        self.attempt["expected_frames"][0] = self.attempt["frames"][0]["pattern_id"] = label
        with self.assertRaisesRegex(contracts.ContractError, "recipe.json.*pattern_id"):
            self.open_package()

    def test_missing_or_inconsistent_index_status(self):
        for status in ("aborted", "collecting", None, "unknown", []):
            with self.subTest(status=status):
                self.refs[0]["capture_status"] = status
                with self.assertRaisesRegex(contracts.ContractError, r"attempts\[0\].*capture_status"):
                    self.open_package()
        del self.refs[0]["capture_status"]
        with self.assertRaisesRegex(contracts.ContractError, "capture_status"):
            self.open_package()

    def test_interrupted_status_does_not_mask_contradictory_index(self):
        self.session["capture_status"] = "aborted"
        self.refs[0]["capture_status"] = "collecting"
        with self.assertRaisesRegex(contracts.ContractError, "capture_status.*不一致"):
            self.open_package()
        self.attempt["capture_status"] = "collecting"
        self.session["capture_status"] = "collecting"
        self.assertEqual(self.open_package().capture_status, "collecting")

    def test_unreferenced_patch_entries_even_with_complete_manifest(self):
        for leaf in ("attempt.json", "observations.json", "frames/old.bin"):
            with self.subTest(leaf=leaf):
                extra = "patches/P0001/attempts/A099/" + leaf
                self.session["files"].append({"path": extra})
                self.changes[extra] = b"unused"
                with self.assertRaisesRegex(contracts.ContractError, "A099/.*未.*引用"):
                    self.open_package()
                self.session["files"].pop()
                self.changes.clear()

    def test_empty_or_duplicate_attempts(self):
        self.refs.append(dict(self.refs[0]))
        with self.assertRaisesRegex(contracts.ContractError, "重复.*attempt"):
            self.open_package()
        self.refs.clear()
        with self.assertRaisesRegex(contracts.ContractError, "attempts.*非空"):
            self.open_package()

    def test_empty_session_requires_an_unfinished_status_and_no_leftovers(self):
        self.session["patches"] = []
        self.session["capture_status"] = "aborted"
        with self.assertRaisesRegex(contracts.ContractError, "patches/.*未.*引用"):
            self.open_package()
        self.changes = {path: None for path in self.entries if path.startswith("patches/")}
        for status in ("aborted", "collecting"):
            self.session["capture_status"] = status
            self.assertEqual(self.open_package().total_frames, 0)
        self.session["capture_status"] = "complete"
        with self.assertRaisesRegex(contracts.ContractError, "complete.*至少"):
            self.open_package()

    def test_calibration_file_is_a_single_name_inside_its_directory(self):
        index_path = "calibration/index.json"
        index = json.loads(self.entries[index_path])
        item = index["items"][0]
        old = "calibration/" + item["file"]
        entry = next(e for e in self.session["files"] if e["path"] == old)
        for name in ("-camera.json", ".camera.json", "_camera.json", "sub/camera.json"):
            with self.subTest(name=name):
                item["file"] = name
                entry["path"] = "calibration/" + name
                self.changes = {old: None, entry["path"]: self.entries[old], index_path: canonical_json_bytes(index)}
                if "/" in name:
                    with self.assertRaisesRegex(contracts.ContractError, "items.*file"):
                        self.open_package()
                else:
                    self.assertEqual(self.open_package().total_frames, 18)

    def test_invalid_manifest_paths_cannot_hide_unreferenced_files(self):
        for path in ("./patches/extra", "patches//extra", "patches/../extra", "patches\\extra"):
            with self.subTest(path=path):
                self.session["files"].append({"path": path})
                self.changes[path] = b"unexpected"
                with self.assertRaisesRegex(contracts.ContractError, "files.*相对路径"):
                    self.open_package()
                self.session["files"].pop()
                self.changes.clear()

    def test_unique_file_and_exact_sensor_order(self):
        first, second = self.attempt["frames"][:2]
        for field, value, reason in (
            ("file", first["file"], "重复引用原始文件"),
            ("sensor_timestamp_ns", first["sensor_timestamp_ns"], "严格递增"),
            ("sensor_timestamp_ns", "9", "严格递增"),
            ("sensor_timestamp_ns", "99\n", "十进制数字字符串"),
            ("frame_index", True, "frame_index"),
        ):
            with self.subTest(field=field, value=value):
                before = second[field]
                second[field] = value
                with self.assertRaisesRegex(contracts.ContractError, r"frames\[1\].*" + reason):
                    self.open_package()
                second[field] = before

    def test_distinct_attempts_can_restart_clock_and_reuse_file_names(self):
        base = ATTEMPT_JSON.removesuffix("attempt.json")
        for i, frame in enumerate(self.attempt["frames"]):
            frame.update(timestamp_source="UNKNOWN", sensor_timestamp_ns=str(10**24 - 1 + i))
        # 不同帧允许有相同字节。每个尝试都有独立文件，时钟可以各自从相同时间开始。
        self.changes[base + "frames/0001.bin"] = self.entries[base + "frames/0000.bin"]
        self.refs.append(dict(self.refs[0], attempt_id="A002", path=ATTEMPT_JSON.replace("A001", "A002")))
        for path, data in self.entries.items():
            if path.startswith(base):
                other = path.replace("A001", "A002")
                self.session["files"].append({"path": other})
                if path == ATTEMPT_JSON:
                    data = canonical_json_bytes(dict(self.attempt, attempt_id="A002"))
                self.changes[other] = data
        self.assertEqual(self.open_package().total_frames, 36)


class SessionValidationFailureTests(unittest.TestCase):
    def _assert_error(self, data: bytes, pattern: str):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.zip"
            path.write_bytes(data)
            with self.assertRaisesRegex(contracts.ContractError, pattern):
                SessionPackage.open(path)

    def test_unknown_length_unit(self):
        def mutate(session):
            session["units"]["length"] = "cm"
            return session

        data = rewrite(fixture_bytes(), {"session.json": edit_json(read_entries(fixture_bytes())["session.json"], mutate)})
        self._assert_error(data, "未知长度单位")

    def test_non_json_numbers_in_metadata_are_not_valid_backups(self):
        base = fixture_bytes()
        entries = read_entries(base)
        for path, value in (("session.json", b"NaN"), ("experiment.json", b"-Infinity"),
                            ("calibration/response.json", b"Infinity")):
            with self.subTest(path=path):
                malformed = entries[path].replace(b"{", b'{"extra":' + value + b",", 1)
                self._assert_error(rewrite(base, {path: malformed}), path + ".*JSON 解析失败.*重新导出")

    def test_metadata_depth_matches_android_for_objects_arrays_and_escaped_strings(self):
        base = fixture_bytes()
        entries = read_entries(base)
        session = json.loads(entries["session.json"])
        inner = '["' * 100
        for _ in range(63):
            inner = [inner]
        session["extra"] = inner
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bounded.zip"
            path.write_bytes(rewrite(base, {"session.json": canonical_json_bytes(session)}))
            self.assertEqual(SessionPackage.open(path).total_frames, 18)
        session["extra"] = {"nested": inner}
        self._assert_error(rewrite(base, {"session.json": canonical_json_bytes(session)}), "session.json.*64 层")

    def test_time_unit_is_seconds_even_when_frames_record_nanoseconds(self):
        session = json.loads(read_entries(fixture_bytes())["session.json"])
        session["units"].pop("time")
        for units in (session["units"], {**session["units"], "time": "ms"}):
            data = rewrite(fixture_bytes(), {"session.json": canonical_json_bytes({**session, "units": units})})
            self._assert_error(data, "units.time.*未知时间单位.*重新导出")

    def test_unknown_angle_unit(self):
        def mutate(session):
            session["units"]["angle"] = "deg"
            return session

        data = rewrite(fixture_bytes(), {"session.json": edit_json(read_entries(fixture_bytes())["session.json"], mutate)})
        self._assert_error(data, "未知角度单位")

    def test_unsupported_schema_version(self):
        def mutate(session):
            session["schema_version"] = "0.9.0"
            return session

        data = rewrite(fixture_bytes(), {"session.json": edit_json(read_entries(fixture_bytes())["session.json"], mutate)})
        self._assert_error(data, "不支持的 schema_version")

    def test_missing_manifest_file(self):
        # 清单仍登记该帧，但文件被删除 → 缺文件/缺帧
        data = rewrite(fixture_bytes(), {FRAME_7: None}, fix_manifest=False)
        self._assert_error(data, "在包内不存在")

    def test_missing_frame_after_manifest_fix(self):
        # 清单同步修复后，帧序列与配方不一致 → 缺帧
        def drop_frame(attempt):
            attempt["frames"] = attempt["frames"][:7] + attempt["frames"][8:]
            return attempt

        entries = read_entries(fixture_bytes())
        changes = {
            FRAME_7: None,
            ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], drop_frame),
        }
        data = rewrite(fixture_bytes(), changes)
        self._assert_error(data, "帧序列与配方不一致.*缺少图案帧")

    def test_frame_hash_mismatch(self):
        # 长度保持一致、内容被篡改 → 大小检查通过，哈希检查报错
        data = rewrite(fixture_bytes(), {FRAME_7: b"\x00" * 3072}, fix_manifest=False)
        self._assert_error(data, "SHA-256 与清单不一致")

    def test_extra_unregistered_file(self):
        data = rewrite(fixture_bytes(), {"stray.txt": b"hello"}, fix_manifest=False)
        self._assert_error(data, "未登记文件")

    def test_transform_dimension_error(self):
        def mutate(obs):
            obs["preliminary_pose"]["T_L_C"]["rotation"] = [[1, 0], [0, 1]]
            return obs

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {OBSERVATIONS_JSON: edit_json(entries[OBSERVATIONS_JSON], mutate)})
        self._assert_error(data, "变换维度错误")

    def test_calibration_id_mismatch(self):
        def mutate(attempt):
            attempt["calibration_id"] = "cal-synthetic-0002"
            return attempt

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], mutate)})
        self._assert_error(data, "calibration_id.*标定/配置不匹配")

    def test_device_config_hash_mismatch(self):
        def mutate(device):
            device["device_config"]["display_brightness"] = 200
            return device

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {"device.json": edit_json(entries["device.json"], mutate)})
        self._assert_error(data, "device_config_hash 与 device_config 内容不匹配")

    def test_recipe_hash_mismatch(self):
        def mutate(recipe):
            recipe["patterns"][0]["frequency_cycles_per_pattern"] = 6
            return recipe

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {"recipe.json": edit_json(entries["recipe.json"], mutate)})
        self._assert_error(data, "recipe_hash 与配方内容不匹配")

    def test_frame_size_mismatch(self):
        def mutate(attempt):
            attempt["frames"][7]["width_px"] = 60
            return attempt

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], mutate)})
        self._assert_error(data, "帧尺寸 60x48 与设备流配置 64x48 不一致")

    def test_raw8_byte_length_mismatch(self):
        # 保持宽高声明，替换为错误长度的数据（manifest 同步修复以绕过哈希检查）
        data = rewrite(fixture_bytes(), {FRAME_7: b"\x00" * 100})
        self._assert_error(data, "raw8 帧数据字节数 100 与 64x48")

    def test_timestamp_as_number(self):
        def mutate(attempt):
            attempt["frames"][0]["sensor_timestamp_ns"] = 1773724800000000000
            return attempt

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], mutate)})
        self._assert_error(data, "十进制数字字符串")

    def test_session_complete_but_attempt_aborted(self):
        def mutate(attempt):
            attempt["capture_status"] = "aborted"
            return attempt

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], mutate)})
        self._assert_error(data, "会话标记 complete.*aborted")

    def test_duplicate_frame_pattern(self):
        def mutate(attempt):
            attempt["frames"][8] = dict(attempt["frames"][7])
            attempt["frames"][8]["frame_index"] = 8
            attempt["frames"][8]["file"] = "frames/0007.bin"
            return attempt

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {ATTEMPT_JSON: edit_json(entries[ATTEMPT_JSON], mutate)})
        self._assert_error(data, "帧序列与配方不一致")

    def test_missing_session_json(self):
        data = rewrite(fixture_bytes(), {"session.json": None})
        self._assert_error(data, "缺少 session.json")

    def test_malformed_json(self):
        data = rewrite(fixture_bytes(), {"device.json": b"{ not json"})
        self._assert_error(data, "JSON 解析失败")

    def test_calibration_reference_inconsistent(self):
        def mutate(session):
            session["calibration"]["calibration_id"] = "cal-other"
            return session

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {"session.json": edit_json(entries["session.json"], mutate)})
        self._assert_error(data, "calibration.calibration_id.*不一致")

    def test_coordinate_convention_wrong(self):
        def mutate(session):
            session["coordinate_conventions"]["transform"] = "T_B_A"
            return session

        entries = read_entries(fixture_bytes())
        data = rewrite(fixture_bytes(), {"session.json": edit_json(entries["session.json"], mutate)})
        self._assert_error(data, "变换方向约定错误")


class SampleRegenerationTests(unittest.TestCase):
    def test_regenerated_sample_is_deterministic(self):
        from mirror_core.sample import write_sample_session

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "regen.zip"
            write_sample_session(path)
            self.assertEqual(path.read_bytes(), fixture_bytes())


if __name__ == "__main__":
    unittest.main()
