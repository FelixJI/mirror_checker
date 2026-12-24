"""用本批打印件的真实离线脚本构造测量记录，并通过登记契约验证。"""

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from mirror_core import layout, targets
from mirror_core.contracts import ContractError, SCHEMA_VERSION
from mirror_core.markers import builtin_family
from mirror_core.layout_geometry import check_layout_geometry


def printed_page(template, root):
    targets.write_template(template, root, svg=False)
    return (root / "measurement-form.html").read_text(encoding="utf-8")


def reference(html):
    return re.search(r'<script type="application/json" id="template">(.*?)</script>', html, re.S)[1]


def run_sheet(html, actions, **payload):
    """在本机 Node 里运行同一份纯输入逻辑，无 DOM、网络或外部 JS 包。"""
    if not shutil.which("node"):
        raise unittest.SkipTest("此机无 Node，仅跳过离线脚本交互。最终使用在浏览器中完成")
    model = html.split("<script>", 1)[1].split("const byId=", 1)[0]
    code = model + """
const {raw,version,payload}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const page=measurementSheet(raw,version);
const values=Object.fromEntries([...page.fields.keys()].map(key=>[key,'']));
const run=()=>{
""" + actions + """
};
process.stdout.write(JSON.stringify(run()));
"""
    result = subprocess.run(
        ["node", "-e", code], input=json.dumps({"raw": reference(html), "version": SCHEMA_VERSION, "payload": payload}),
        text=True, encoding="utf-8", capture_output=True, timeout=15,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def synthetic():
    return dict(provenance="synthetic", operator="演练人", layout="bench-A", installation="fresh_01",
                utc="2024-02-29 12:04", method="合成坐标系", rotation="aligned", tX="0", tY="-600", tZ="12",
                poseTool="示例量具", poseRes="0.1", poseErr="0.2")


def filled_readings():
    v = synthetic()
    v.update(scaleX="100.2", scaleY="99.8", leftX="30.1", leftY="29.9", left0X="30.3",
             right20Y="31.1", leftGap1="31.5", rightGap1="0", separation="201.5", offset="-4.0",
             plane="not_coplanar", axis="x", angle="1", thickness="5.5")
    for group in ("scale", "leftSide", "rightSide", "leftSeam", "rightSeam", "spacing", "tilt", "glass"):
        v[group + "Tool"] = "示例量具"
        v[group + "Res"] = "0.1"
        v[group + "Err"] = "0.2"
    return v


class FormTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bench = targets.build_template("bench_A")
        self.page = printed_page(self.bench, self.root / "short")

    def test_local_form_uses_complete_escaped_reference(self):
        codes_path = self.root / "family.json"
        codes_path.write_text(json.dumps(dict(family="demo", grid_size=10, border_cells=1,
                                               detector="</script><b>&", codes=[2**63 + 513 + i for i in range(39)])),
                              encoding="utf-8")
        template = targets.build_template("bench_A", codes_file=codes_path)
        html = printed_page(template, self.root / "external")
        self.assertNotIn("</script><b>", html)
        self.assertNotRegex(html, r"%%[A-Z_]+%%")
        self.assertEqual(json.loads(reference(html)), targets.template_reference(template))
        text = run_sheet(html, "return page.collect({...values,...payload.v}).json", v=synthetic())
        doc = json.loads(text)
        self.assertEqual(doc["template"]["marker_family"]["printed_codes"]["0"], 2**63 + 513)
        self.assertEqual(layout.build_layout(template, doc)["layout_id"], "bench-A--fresh_01")

    def test_draft_restores_partial_values_without_creating_facts(self):
        state = run_sheet(self.page, """
const original=page.collect(values);
values.left0X='-';
values.operator='小 王';
const draft=page.saveDraft(values,1);
const loaded=page.readDraft(draft);
return {original,draft,loaded,invalid:page.collect(loaded.values)};
""")
        self.assertFalse(state["original"]["readings"])
        for key in ("original", "invalid"):
            self.assertIsNone(state[key]["json"])
            self.assertIn("provenance", [e["key"] for e in state[key]["issues"]])
        self.assertEqual(state["loaded"]["step"], 1)
        self.assertEqual(state["loaded"]["values"]["left0X"], "-")
        self.assertEqual(state["loaded"]["values"]["operator"], "小 王")
        with self.assertRaises(ContractError):
            layout.build_layout(self.bench, json.loads(state["draft"]))

    def test_rejects_other_codes_pages_measurements_and_incomplete_drafts(self):
        other = targets.build_template("bench_A", family=builtin_family("sofast16h4"))
        foreign = [reference(printed_page(t, self.root / str(i))) for i, t in enumerate(
            (other, targets.build_template("bench_A", page_size="A3"), targets.build_template("channel_B")))]
        results = run_sheet(self.page, """
values.installation='keep';
const saved=JSON.parse(page.saveDraft(values,0));
return ['{',payload.advanced, JSON.stringify({...saved,step:18}),
        JSON.stringify({...saved,values:{installation:'x'}}),
        JSON.stringify({...saved,values:{...values,axis:'other'}}),
        ...payload.foreign.map(reference=>JSON.stringify({...saved,reference}))].map(text=>{
  try {page.readDraft(text);return false} catch {return values.installation==='keep'}
});
""", foreign=foreign, advanced=json.dumps({"schema_version": SCHEMA_VERSION, "strips": [{"pose": {}}]}))
        self.assertEqual(results, [True] * 8)

    def test_unknowns_explicit_coordinates_and_conflicts(self):
        invalid = dict(utc="2026-02-29 25:00", installation="A--B", layout="含空格", provenance="",
                       tX="", tY="1e999", tZ="0x10", angle="1", axis="x", plane="checked_coplanar",
                       offset="1e-400", separation="0", scaleX="89", leftGap1="-1", rightY="-2",
                       thickness="2", poseErr="0", scaleRes="NaN")
        result = run_sheet(self.page, """
const ok={...values,...payload.v};
const errors=patch=>page.collect({...ok,...patch}).issues.map(i=>i.key);
return {empty:page.collect(ok),bad:errors(payload.invalid),parallel:errors({plane:'not_coplanar',axis:'z',angle:'5'}),
        reflected:errors({rotation:'matrix',r11:'1',r12:'0',r13:'0',r21:'0',r22:'1',r23:'0',
                          r31:'0',r32:'0',r33:'-1'})};
""", v=synthetic(), invalid=invalid)
        doc = json.loads(result["empty"]["json"])
        self.assertEqual(doc["strips"][0]["seams"][0]["edge_gap_m"], "unknown")
        self.assertEqual(doc["print_scale"], {"x": "unknown", "y": "unknown"})
        self.assertEqual(doc["strip_relations"]["relative_tilt"], "unknown")
        self.assertTrue(layout.build_layout(self.bench, doc)["measurement"]["assumptions"])
        self.assertTrue(set(invalid).difference({"axis", "angle", "thickness"}) <= set(result["bad"]))
        for key in ("glassTool", "glassRes", "glassErr", "tiltTool", "scaleTool", "rightSideRes"):
            self.assertIn(key, result["bad"])
        self.assertIn("plane", result["parallel"])
        self.assertIn("r11", result["reflected"])

    def test_independent_lengths_pose_seam_and_two_templates(self):
        for preset, family, pages in (("bench_A", "sofast16h5", 2), ("channel_B", "sofast16h4", 5)):
            with self.subTest(preset=preset):
                template = targets.build_template(preset, family=builtin_family(family))
                html = printed_page(template, self.root / preset)
                response = run_sheet(html, """
const data=page.readDraft(page.saveDraft({...values,...payload.v},2));
return {result:page.collect(data.values), pages:page.ref.strips.map(s=>s.pages.length),
        seams:page.ref.strips.map(s=>s.seams.length)};
""", v=filled_readings())
                self.assertEqual(response["pages"], [pages] * 2)
                self.assertEqual(response["seams"], [pages - 1] * 2)
                self.assertFalse(response["result"]["issues"])
                doc = json.loads(response["result"]["json"])
                self.assertEqual(doc["template"], targets.template_reference(template))
                self.assertEqual(doc["installation"]["installed_utc"], "2024-02-29T12:04:00Z")
                self.assertAlmostEqual(doc["print_scale"]["x"]["measured"]["value"], 1.002)
                self.assertAlmostEqual(doc["print_scale"]["y"]["measured"]["value"], .998)
                self.assertAlmostEqual(doc["print_scale"]["x"]["measured"]["resolution_m"], .0001)
                self.assertAlmostEqual(doc["strip_relations"]["relative_tilt"]["angle_rad"], .01745329252)
                self.assertEqual(doc["strip_relations"]["relative_tilt"]["axis"], [1, 0, 0])
                self.assertEqual(doc["strips"][1]["seams"][0]["edge_gap_m"]["measured"]["value"], 0)
                registered = layout.build_layout(template, doc)
                self.assertEqual(registered["provenance"], "synthetic")
                self.assertEqual(registered["mirror_reference"]["T_M_L"]["translation_m"], [0, -.6, .012])
                self.assertAlmostEqual(registered["mirror_reference"]["glass_thickness"], .0055)
                left, right = registered["strips"]
                self.assertEqual(left["T_L_S"]["translation_m"], [-.10075, .002, 0])
                self.assertEqual(right["T_L_S"]["translation_m"], [.10075, -.002, 0])
                markers = left["markers"]
                # #0 单独测横向，纵向继承均值。#3 与 #4 之间直接量黑边间距。
                first = markers[0]["corners_layout_m"]
                self.assertAlmostEqual(first[1][0] - first[0][0], .0303)
                self.assertAlmostEqual(first[0][1] - first[3][1], .0299)
                self.assertAlmostEqual(markers[3]["corners_layout_m"][3][1]
                                       - markers[4]["corners_layout_m"][0][1], .0315)
                other = right["markers"][0]["side_length_m"]["measured"]
                self.assertAlmostEqual(other["horizontal_m"], .03 * 1.002)
                self.assertAlmostEqual(other["vertical_m"], .0311)
                self.assertAlmostEqual(other["vertical"]["error_estimate_m"], .0002)
                self.assertIn("非实测", other["horizontal"]["source"])

    def test_single_strip_has_its_own_origin_and_no_implied_second_strip(self):
        template = targets.build_template("bench_A", strips=(("center", 0),))
        html = printed_page(template, self.root / "single")
        result = run_sheet(html, """
return {titles:page.sections.flat().map(group=>group.title),
        keys:[...page.fields.keys()],data:page.collect({...values,...payload.v})};
""", v=synthetic())
        self.assertNotIn("separation", result["keys"])
        self.assertFalse(any("双条" in item for item in result["titles"]))
        self.assertFalse(any("间距" in item for item in result["data"]["unknown"]))
        doc = json.loads(result["data"]["json"])
        self.assertFalse(doc["strip_relations"])
        self.assertEqual(layout.build_layout(template, doc)["strips"][0]["T_L_S"]["translation_m"], [0, 0, 0])

    def test_reserved_side_names_and_custom_strips_survive_registration(self):
        for ids, expected in ((("main", "left"), [100, -100]), (("right", "main"), [100, -100]),
                              (("left",), [0]), (("right",), [0])):
            with self.subTest(ids=ids):
                template = targets.build_template("bench_A", strips=tuple((sid, i*20) for i, sid in enumerate(ids)))
                html = printed_page(template, self.root / "_".join(ids))
                self.assertEqual([s["x_center_layout_mm"] for s in template["strips"]], expected)
                result = run_sheet(html, """
const data=page.collect({...values,...payload.v});
return {sides:page.sides, doc:JSON.parse(data.json)};
""", v=synthetic())
                self.assertEqual(len(set(result["sides"].values())), len(ids))
                doc = layout.build_layout(template, result["doc"])
                check_layout_geometry(doc)
                self.assertEqual([s["T_L_S"]["translation_m"][0] * 1000 for s in doc["strips"]], sorted(expected))

        for ids in (("main-a", "main-b"), ("left", "LEFT"), ("a", "b", "c")):
            with self.subTest(ids=ids), self.assertRaises(ContractError):
                targets.build_template("bench_A", strips=tuple((sid, i*10) for i, sid in enumerate(ids)))

    def test_fields_are_distinct_for_strip_names_ending_in_digits(self):
        template = targets.build_template("bench_A", strips=(("main", 0), ("main2", 20)))
        html = printed_page(template, self.root / "custom")
        result = run_sheet(html, """
const all=page.sections.flat().flatMap(group=>[...group.fields,...(group.tools||[])]);
return {unique:page.fields.size,shown:all.length};
""")
        self.assertEqual(result["unique"], result["shown"])

    def test_hidden_matrix_and_unrepresentable_readings_need_attention(self):
        report = run_sheet(self.page, """
const v={...values,...payload.v};
const issues=patch=>page.collect({...v,...patch}).issues.map(item=>item.key);
return {hidden:issues({r12:'-1'}), range:issues({left0X:'0.00000001', tY:'1e300',separation:'1e-6'})};
""", v=filled_readings())
        self.assertIn("rotation", report["hidden"])
        self.assertTrue({"left0X", "separation", "tY"} <= set(report["range"]))

    def test_six_decimal_rotation_matches_layout_diagnostics(self):
        data = synthetic()
        data.update(rotation="matrix", r11=".999695", r12=".000305", r13=".024678",
                    r21=".000305", r22=".999695", r23="-.024678", r31="-.024678", r32=".024678", r33=".999391")
        result = run_sheet(self.page, """
const measured={...values,...payload.v};
return [page.collect(measured),page.collect({...measured,r11:'.999705'})];
""", v=data)
        self.assertFalse(result[0]["issues"])
        self.assertIn("r11", [issue["key"] for issue in result[1]["issues"]])

    def test_overlapping_black_edges_link_to_the_mean_or_individual_reading(self):
        results = run_sheet(self.page, """
const v={...values,...payload.v};
return [{leftY:'300'},{left1Y:'100'},{leftY:'59.88'},{left3Y:'70',left4Y:'70',leftGap1:'0'}]
  .map(p=>page.collect({...v,...p}));
""", v=filled_readings())
        for result, key in zip(results[:2], ("leftY", "left1Y")):
            self.assertIsNone(result["json"])
            self.assertIn(key, [item["key"] for item in result["issues"] if "重叠" in item["message"]])
        for result in results[2:]:
            self.assertEqual(result["issues"], [])
            layout.build_layout(self.bench, json.loads(result["json"]))

    def test_overlap_links_to_each_reading_including_an_inherited_mean(self):
        keys = run_sheet(self.page, """
const v={...values,...payload.v};
return [{left5Y:'30',left6Y:'100'},
        {leftY:'100',left0Y:'29',left2Y:'29',left3Y:'29',left4Y:'29',left5Y:'29',left6Y:'29'},
        {leftY:'',left6Y:'100'},{leftY:'300'}].map(p=>page.collect({...v,...p}).issues
          .filter(i=>i.message.includes('重叠')).map(i=>i.key));
""", v=filled_readings())
        self.assertEqual(keys, [["left5Y", "left6Y"], ["left0Y", "leftY", "left2Y"],
                                ["scaleY", "left6Y"], ["leftY"]])

    def test_coplanar_rectangles_must_be_separated_on_at_least_one_axis(self):
        v = dict(synthetic(), separation="2", offset="0", plane="checked_coplanar",
                 spacingTool="演练尺", spacingRes=".1", spacingErr=".1",
                 axis="z", angle="0", tiltTool="演练量角器", tiltRes=".1", tiltErr=".1")
        # 间距 2 mm、边长 30 mm，重叠 28 mm。高差 30 mm 时仅相接。
        # 右条绕 z 轴 −90° 后 #20 中心移到左侧 30 mm 处，高差 −30 mm 则正好遮住左 #0。
        results = run_sheet(self.page, """
return [{},{offset:'30'},{separation:'30'},{separation:'30',offset:'-30',angle:'-90'},
        {separation:'30',offset:'-30',angle:'90'}].map(p=>page.collect({...values,...payload.v,...p}));
""", v=v)
        for i in (0, 3):
            self.assertIsNone(results[i]["json"])
            self.assertIn("#20", next(e["message"] for e in results[i]["issues"] if e["key"] == "separation"))
        for i in (1, 2, 4):
            self.assertFalse(results[i]["issues"])
            check_layout_geometry(layout.build_layout(self.bench, json.loads(results[i]["json"])))
        # 以实测接缝改变页间距，重叠判断不能继续按标称节距。
        v.update(offset="30", leftGap1="0", leftSeamTool="演练尺", leftSeamRes=".1", leftSeamErr=".1")
        state = run_sheet(self.page, "return page.collect({...values,...payload.v})", v=v)
        self.assertTrue(any("#4 " in e["message"] and "#24 " in e["message"] for e in state["issues"]))

    def test_known_rotation_and_signed_pose(self):
        v = synthetic()
        v.update(rotation="matrix", tX="-1.5", r11="0", r12="-1", r13="0", r21="1", r22="0",
                 r23="0", r31="0", r32="0", r33="1")
        report = run_sheet(self.page, "return page.collect({...values,...payload.v});", v=v)
        self.assertFalse(report["issues"])
        rec = layout.build_layout(self.bench, json.loads(report["json"]))
        transform = rec["mirror_reference"]["T_M_L"]
        self.assertEqual(transform["translation_m"], [-.0015, -.6, .012])
        self.assertEqual(transform["rotation"], [[0, -1, 0], [1, 0, 0], [0, 0, 1]])
