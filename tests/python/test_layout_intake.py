"""从真实登记命令检查原件保护、来源说明、旧档和分轴回退。"""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mirror_core import layout, targets
from mirror_core.contracts import ContractError

from .test_pr05_strip_layout import _measurement


class LayoutIntakeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.template = targets.build_template("bench_A")
        self.tpl = self.save("template", self.template)
        self.record = _measurement(self.template)
        self.record["provenance"] = "synthetic"
        self.source = self.save("measurement", self.record)
        self.registry = self.root / "layouts"

    def save(self, stem, doc):
        return layout.write_json(self.root / (stem + ".json"), doc)

    def command(self, *args, code=0):
        result = subprocess.run([sys.executable, "-m", "mirror_cli", *args], capture_output=True,
                                text=True, encoding="utf-8", timeout=30)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def register(self, path, *, template=None, code=0):
        return self.command("register", "--template", template or self.tpl, "--measurement", path,
                            "--output", self.registry, code=code)

    def test_protect_both_inputs_and_unrelated_index_before_writing(self):
        self.registry.mkdir()
        index = self.registry / "index.json"
        for source in (self.source, self.tpl):
            with self.subTest(path=source.name):
                index.write_bytes(source.read_bytes())
                self.register(index if source == self.source else self.source,
                              template=index if source == self.tpl else self.tpl, code=1)
                self.assertEqual(index.read_bytes(), source.read_bytes())
                self.assertEqual(list(self.registry.iterdir()), [index])
        index.write_text('{"name":"other project"}', encoding="utf-8")
        self.assertIn("index.json", self.register(self.source, code=1))
        self.assertEqual(list(self.registry.iterdir()), [index])
        self.assertEqual(json.loads(index.read_text(encoding="utf-8")), {"name": "other project"})

    def test_registry_preserves_similarly_named_documents_and_recovers_a_stale_index(self):
        self.registry.mkdir()
        index = self.registry / "index.json"
        original = {"schema_version": self.record["schema_version"], "layouts": []}
        for extra in ({"layouts": [{"layout_id": "fiction", "path": "other.json", "notes": "only copy"}]},
                      {"unreadable": "preserve this original"}, {"unreadable": ["../../notes.json"]}):
            before = json.dumps({**original, **extra})
            index.write_text(before, encoding="utf-8")
            self.assertIn("index.json", self.register(self.source, code=1))
            self.assertEqual(index.read_text(encoding="utf-8"), before)
            self.assertEqual(list(self.registry.iterdir()), [index])
        index.write_text(json.dumps(original), encoding="utf-8")
        (self.registry / "partial.json").write_text("{", encoding="utf-8")
        self.register(self.source)
        self.register(self.source)
        rebuilt = json.loads(index.read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["unreadable"], ["partial.json"])
        self.assertEqual(len(rebuilt["layouts"]), 1)
        index.write_bytes(b"{torn")
        self.register(self.source)
        self.assertEqual((self.registry / "index.json.damaged").read_bytes(), b"{torn")
        self.assertEqual(json.loads(index.read_text(encoding="utf-8")), rebuilt)
        index.write_bytes(b"{other")
        self.register(self.source, code=1)
        self.assertEqual(index.read_bytes(), b"{other")
        self.assertEqual((self.registry / "index.json.damaged").read_bytes(), b"{torn")

    def test_foreign_json_cannot_poison_the_registrys_own_index(self):
        self.registry.mkdir()
        other = self.registry / "sample.json"
        original = '{"layout_id":"other","template":{"template_version":"1"}}'
        other.write_text(original, encoding="utf-8")
        self.assertIn("sample.json", self.register(self.source))
        self.assertIn("幂等", self.register(self.source))
        self.record["installation"]["installation_id"] = "moved"
        self.register(self.save("moved", self.record))
        index = layout.load_registry(self.registry)
        self.assertEqual(index["unreadable"], ["sample.json"])
        self.assertEqual(len(index["layouts"]), 2)
        self.assertEqual(other.read_text(encoding="utf-8"), original)

    def test_drafts_damaged_templates_and_zero_count_do_not_start_an_installation(self):
        draft = self.save("unfinished", {"kind": "mirror_checker.layout_draft", "version": 1})
        message = self.register(draft, code=1)
        self.assertIn("草稿", message)
        self.assertIn("measurement.json", message)
        for i, broken in enumerate((None, {}, {**self.template, "strips": [{}]})):
            with self.subTest(i=i):
                self.register(self.source, template=self.save("bad", broken), code=1)
        self.command("template", "--tags-per-strip", "0", "--output", self.registry, code=1)
        self.assertFalse(self.registry.exists())

    def test_check_shows_declared_source_and_does_not_clear_conflicting_corners(self):
        created = self.register(self.source)
        path = self.registry / "bench-A-01--inst-01.json"
        checked = self.command("check", path)
        for answer in (created, checked):
            self.assertIn("合成", answer)
            self.assertIn("inst-01", answer)
            self.assertIn("right", answer)
            self.assertIn("未实测", answer)
            self.assertIn("visibility", answer)
        doc = json.loads(path.read_bytes())
        doc["strips"][1]["markers"][2]["corners_layout_m"][2][1] += .03
        self.assertIn("corners_layout_m", self.command("check", self.save("moved", doc), code=1))
        device_label = self.save("declared", {**self.record, "provenance": "device",
                                               "installation": {**self.record["installation"], "installation_id": "inst-02"}})
        self.assertIn("未核验", self.register(device_label))

    def test_rejects_overlapping_edges_before_registration_and_on_reopen(self):
        self.record["strips"][0]["tags"] = {"1": {"vertical_m": {"measured": {"value": .2}}}}
        error = self.register(self.save("overlap", self.record), code=1)
        self.assertFalse(self.registry.exists())
        # 旧登记器可能已写出这样的布局。重开也应指出位置，不应认可旧档。
        archived = self.save("archived", layout.build_layout(self.template, self.record))
        for result in (error, self.command("check", archived, code=1)):
            self.assertIn("重叠", result)
            self.assertIn("#1", result)
            self.assertNotIn("通过", result)

    def test_invalid_notes_do_not_first_announce_success(self):
        record = layout.build_layout(self.template, self.record)
        for notes in (None, ["right.tag_side 未实测的标记数为横向 0/7、纵向 7/7"]):
            record["measurement"]["assumptions"] = notes
            message = self.command("check", self.save("wrong", record), code=1)
            self.assertIn("assumptions", message)
            self.assertNotIn("通过", message)

    def test_reopen_rejects_conflicting_axes_claims_inventory_and_duplicate_footprints(self):
        registered = layout.build_layout(self.template, self.record)

        def no_scale(doc):
            del doc["measurement"]["print_scale"]["y"]
            markers = doc["strips"][0]["markers"]
            markers[2] = {**markers[1], "tag_id": markers[2]["tag_id"]}

        def mark(doc):
            return doc["strips"][0]["markers"][0]

        for name, mutate, field in (
            ("axis", lambda r: mark(r)["side_length_m"]["measured"].update(horizontal=None), "horizontal"),
            ("mean", lambda r: mark(r)["side_length_m"]["measured"].update(value=1000), "measured.value"),
            ("bad", lambda r: mark(r).update(side_length_m="bad"), "side_length_m"),
            ("overlap", no_scale, "重叠"),
            ("family", lambda r: r["template"]["marker_family"].update(family="sofast16h4"), "marker_family.family"),
        ):
            with self.subTest(name=name):
                doc = copy.deepcopy(registered)
                mutate(doc)
                answer = self.command("check", self.save(name, doc), code=1)
                self.assertIn(field, answer)
                self.assertNotIn("通过", answer)

    def test_reopen_uses_each_surviving_source_of_geometry(self):
        self.record["mirror_reference"]["glass_thickness"] = {"measured": {"value": .0055}}
        record = layout.build_layout(self.template, self.record)
        # 旧资料缺原始缩放和条带关系，并不妨碍从已有角点验证接缝，或从两份位姿验证平面。
        record["measurement"]["print_scale"].pop("y")
        record["measurement"].pop("strip_relations")
        self.command("check", self.save("partial", record))

        def seam(doc):
            return doc["strips"][0]["seams"][0]

        def axis(doc):
            return doc["strips"][0]["markers"][0]["side_length_m"]["measured"]["horizontal"]

        for name, mutate, field in (
            ("index-bad", lambda r: seam(r).update(seam_index=51, between_pages=[50, 51]), "seam_index"),
            ("page", lambda r: seam(r).update(between_pages=[0, 2]), "between_pages"),
            ("above", lambda r: r["template"]["strips"][0]["seams"][0].update(tag_above=1), "tag_above"),
            ("gap", lambda r: seam(r)["edge_gap_m"]["measured"].update(value=.1), "edge_gap_m"),
            ("plane", lambda r: r["strip_relations"].update(coplanar_assumption=True), "coplanar_assumption"),
            ("axis", lambda r: axis(r).update(error_estimate_m=-1), "error_estimate_m"),
            ("ruler", lambda r: r["measurement"]["print_scale"]["x"]["measured"].update(resolution_m=-1),
             "resolution_m"),
            ("seam", lambda r: seam(r)["edge_gap_m"]["measured"].update(resolution_m=-1), "left 接缝 1"),
            ("glass", lambda r: r["mirror_reference"].update(glass_thickness=2.), "glass_thickness"),
        ):
            with self.subTest(mistake=name):
                doc = copy.deepcopy(record)
                mutate(doc)
                answer = self.command("check", self.save(name, doc), code=1)
                self.assertIn(field, answer)
                self.assertNotIn("通过", answer)

    def test_instruments_and_displayed_fields_are_checked_before_reporting_success(self):
        mirror = self.record["mirror_reference"]
        mirror["uncertainty"] = {"translation_m": {"resolution_m": -1, "tool": "ruler"}}
        self.assertIn("uncertainty.translation_m", self.register(self.save("raw", self.record), code=1))
        self.assertFalse(self.registry.exists())
        mirror["uncertainty"]["translation_m"]["resolution_m"] = .001
        self.record["strip_relations"]["relative_tilt"].update(tool="level", resolution_rad=.002)
        original = json.dumps(layout.build_layout(self.template, self.record))
        for name, mutate, field in (
            ("ruler", lambda r: r["mirror_reference"]["uncertainty"]["translation_m"].update(tool=False),
             "uncertainty.translation_m"),
            ("tilt", lambda r: r["strip_relations"]["relative_tilt"].update(error_estimate_rad=-1),
             "error_estimate_rad"),
            ("resolution", lambda r: r["strip_relations"]["relative_tilt"].update(resolution_rad=.1),
             "resolution_rad"),
            ("method", lambda r: r["mirror_reference"].update(method=[]), "method"),
            ("operator", lambda r: r["installation"].update(operator={}), "operator"),
            ("nominal", lambda r: r["template"]["nominal"].update(pitch_mm=300), "pitch_mm"),
        ):
            with self.subTest(field=field):
                record = json.loads(original)
                mutate(record)
                answer = self.command("check", self.save(name, record), code=1)
                self.assertIn(field, answer)
                self.assertNotIn("通过", answer)

    def test_cross_strip_overlap_is_rejected_but_separate_planes_remain_valid(self):
        m = self.record
        m["strips"] = [{"strip_id": name} for name in ("left", "right")]
        m["strip_relations"] = {"center_separation_m": {"measured": {"value": .002}}}
        answer = self.register(self.save("close", m), code=1)
        self.assertIn("重叠", answer)
        self.assertFalse(self.registry.exists())

        for i, strip in enumerate(m["strips"]):
            pose = {"from_frame": "S_" + strip["strip_id"].upper(), "to_frame": "L", "convention": "T_A_B",
                    "rotation": [[1, 0, 0], [0, 1, 0], [0, 0, 1]], "translation_m": [i*.002, 0, i*.005]}
            strip["pose"] = {"T_L_S": pose}
        m["strip_relations"]["coplanarity"] = "not_coplanar"
        self.assertIn("登记为不共面", self.register(self.save("separate", m)))

    def test_per_tag_coverage_and_historical_retry_do_not_change_originals(self):
        # 逐枚提供两轴，不填条带均值。旧版在这种情况下仍给出整条未测提示。
        data = self.record
        for strip, drawing in zip(data["strips"], self.template["strips"]):
            strip.pop("tag_side")
            strip["tags"] = {
                str(m["tag_id"]): {k: {"measured": {"value": .03}} for k in ("horizontal_m", "vertical_m")}
                for m in drawing["markers"]
            }
        complete = layout.build_layout(self.template, data)
        notes = complete["measurement"]["assumptions"]
        self.assertFalse(any("tag_side" in s for s in notes))
        old = copy.deepcopy(complete)
        old_notes = old["measurement"]["assumptions"]
        for sid in ("left", "right"):
            at = next((i for i, line in enumerate(old_notes) if line.startswith(sid + " 接缝")), len(old_notes))
            old_notes.insert(at, f"{sid}.tag_side 未实测：按标称边长 × 打印缩放处理（非实测）")
        path, _, _ = layout.register_layout(old, self.registry)
        before = path.read_bytes()
        retry = self.register(self.save("complete", data))
        self.assertIn("幂等", retry)
        self.assertNotIn("tag_side 未实测", retry)
        self.assertNotIn("tag_side 未实测", self.command("check", path))
        self.assertEqual(path.read_bytes(), before)

        # 明确改成 unknown 的一个方向只回退这一项，仍然是一次内容变化。
        data["strips"][1]["tags"]["20"]["vertical_m"] = "unknown"
        partial = layout.build_layout(self.template, data)
        notes = [line for line in partial["measurement"]["assumptions"] if "tag_side" in line]
        self.assertEqual(len(notes), 1)
        self.assertIn("right", notes[0])
        self.assertIn("纵向 1", notes[0])
        with self.assertRaisesRegex(ContractError, "不覆盖历史"):
            layout.register_layout(partial, self.registry)
        self.assertEqual(path.read_bytes(), before)
