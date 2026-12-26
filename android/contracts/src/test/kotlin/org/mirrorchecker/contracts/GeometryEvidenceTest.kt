package org.mirrorchecker.contracts

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

private const val CAMERA = "camera_intrinsics"
private const val SCREEN = "screen_extrinsics"

class GeometryEvidenceTest {
    private fun record(kind: String, fields: String): JsonObject {
        val views = (0..3).joinToString { i ->
            val split = if (i == 3) "holdout" else "fit"
            val plane = if (kind == SCREEN) {
                """, "reference_plane":{"source":"synthetic/ref-$i","unit_normal_C":[0,0,1],"offset_m":0.4$i}"""
            } else ""
            """{"pose_id":"p$i","source":"synthetic/frame-$i","split":"$split","rms_px":0.05$plane}"""
        }
        return ContractMetadata.parseObject(
            """{
                "kind":"$kind", "schema_version":"1.0.0", "status":"synthetic", "provenance":"synthetic",
                "device_config_hash":"${"a".repeat(64)}", "image_size_px":[64,48], "max_pose_rms_px":0.05,
                "views":[$views], $fields
            }""".encodeToByteArray(), "$kind.json"
        )
    }

    private val camera = record(CAMERA, """
        "camera_matrix_px":[[500,0,32],[0,510,24],[0,0,1]], "pixel_origin":"top_left_pixel_corner",
        "distortion_model":"brown_conrady", "distortion_order":["k1","k2","p1","p2","k3"],
        "distortion_coefficients":[-0.1,0.04,0.002,-0.003,0], "fixed_zero":["k3","skew"],
        "board_source":"synthetic/board", "observability_ratio":0.5
    """)

    // 三轴平移 (3,4,-12)/128 m 的模是 13/128 m。测距比它短 1/8192 m，恰等于容差。
    private val screen = record(SCREEN, """
        "T_C_D":{"from_frame":"D", "to_frame":"C", "convention":"T_A_B",
            "rotation":[[0,-1,0],[1,0,0],[0,0,1]], "translation_m":[0.0234375,0.03125,-0.09375]},
        "screen_axes":"center; x right, y up, z toward viewer", "width_m":0.2, "height_m":0.135,
        "display_measurement_source":"synthetic/display",
        "independent_center_distance":{"source":"synthetic/baseline",
            "distance_m":0.1014404296875, "tolerance_m":0.0001220703125},
        "center_distance_error_m":0.0001220703125
    """)

    private fun JsonObject.with(key: String, json: String) =
        JsonObject(this + (key to Json.parseToJsonElement(json)))

    private fun JsonObject.inside(parent: String, key: String, json: String) =
        JsonObject(this + (parent to requireObject(parent, "test").with(key, json)))

    private fun JsonObject.view(key: String, json: String, i: Int = 3): JsonObject {
        val views = requireArray("views", "test").toMutableList()
        views[i] = (views[i] as JsonObject).with(key, json)
        return JsonObject(this + ("views" to JsonArray(views)))
    }

    private fun JsonObject.check(kind: String = requireString("kind", "test")) =
        checkGeometryEvidence(kind, this, "calibration/$kind.json")

    private fun JsonObject.rejected(field: String, kind: String = requireString("kind", "test")) {
        val error = assertThrows(ContractException::class.java) { check(kind) }
        val message = error.message.orEmpty()
        assertTrue("期望 $kind.json 和 $field，实际 $message", message.startsWith("calibration/$kind.json") && field in message)
    }

    @Test
    fun `仅旧字段没有解算证据 任一工具字段即使为 null 也不能冒充旧档`() {
        fun legacy(json: String) = ContractMetadata.parseObject(json.encodeToByteArray(), "legacy")
        assertFalse(legacy("{}").check(CAMERA))
        assertFalse(legacy("""{"K":[1,2,3],"distortion":[0],"image_size_px":[64,48]}""").check(CAMERA))
        assertFalse(legacy("""{"width_m":0.2,"height_m":0.135,"rms_px":0.01}""").check(SCREEN))
        for (key in listOf("views", "max_pose_rms_px", "camera_matrix_px", "observability_ratio",
            "T_C_D", "independent_center_distance", "center_distance_error_m")) {
            val kind = if (key == "T_C_D" || "distance" in key) SCREEN else CAMERA
            assertThrows(key, ContractException::class.java) { JsonObject(mapOf(key to JsonNull)).check(kind) }
        }
    }

    @Test
    fun `外参不确定度必须完整且符合单位与依据`() {
        val entries = listOf("rx", "ry", "rz", "tx", "ty", "tz").joinToString { key ->
            val unit = if (key.startsWith("r")) "rad" else "m"
            """"$key":{"status":"unknown","source":"fixture","unit":"$unit","reason":"未提供"}"""
        }
        val doc = screen.with("parameter_uncertainty", "{$entries}")
        doc.rejected("rotation_uncertainty_convention")
        val valid = doc.with("rotation_uncertainty_convention", """"R_true = Exp([delta_r_C]x) @ R_C_D"""")
        assertTrue(valid.check())
        valid.with("parameter_uncertainty", "{}").rejected("parameter_uncertainty")
        val value = """{"status":"reported","source":"fixture","unit":"m","basis":"absolute_bound","value":0.01}"""
        assertTrue(valid.inside("parameter_uncertainty", "tx", value).check())
        valid.inside("parameter_uncertainty", "rx", value).rejected("rx")
        valid.inside("parameter_uncertainty", "ty", value.replace("0.01", "0")).rejected("ty")
    }

    @Test
    fun `各记录独立核对且不得删除工具必需项`() {
        for (doc in listOf(camera, screen)) {
            assertTrue(doc.check())
            val kind = doc.requireString("kind", "test")
            for (field in doc.keys) JsonObject(doc - field).rejected(field, kind)
        }
        camera.rejected("kind", SCREEN)
        screen.with("image_size_px", """["64",48]""").rejected("image_size_px[0]")
        camera.with("image_size_px", "[64,0]").rejected("image_size_px[1]")
    }

    @Test
    fun `逐姿态含留出独立检查上限与来源`() {
        camera.with("max_pose_rms_px", "0").rejected("max_pose_rms_px")
        camera.view("rms_px", "0.07").rejected("views[3]: rms_px")
        screen.view("rms_px", "1e999", 0).rejected("rms_px")
        camera.view("rms_px", "-0.001").rejected("rms_px")
        camera.view("rms_px", "\"0.01\"").rejected("rms_px")
        screen.view("split", "\"fit\"").rejected("holdout")
        camera.view("split", "\"holdout\"", 1).rejected("fit")
        camera.view("split", "\"validation\"").rejected("split")
        camera.view("pose_id", "\"p1\"").rejected("pose_id")
        screen.view("source", "\"synthetic/frame-0\"").rejected("source")
        camera.view("source", "\"  \"").rejected("source")
    }

    @Test
    fun `参考平面须有依据且不能用小扰动重复拟合姿态`() {
        fun plane(normal: String, offset: String) = screen.view(
            "reference_plane", """{"source":"other","unit_normal_C":$normal,"offset_m":$offset}"""
        )
        screen.view("reference_plane", "null").rejected("reference_plane")
        plane("[0,0,2]", "0.43").rejected("unit_normal_C")
        plane("[0,0,1]", "0").rejected("offset_m")
        plane("[0.0009,0,1]", "0.40009").rejected("reference_plane")
        assertTrue(plane("[0.001,0,1]", "0.40009").check())
        assertTrue(plane("[0.0009,0,1]", "0.40011").check())
    }

    @Test
    fun `内参遵守像素边界原点与系数顺序`() {
        fun matrix(value: String) = camera.with("camera_matrix_px", value)
        assertTrue(matrix("[[500,0,64],[0,510,48],[0,0,1]]").check())
        matrix("[[0,0,32],[0,510,24],[0,0,1]]").rejected("fx")
        matrix("[[500,0,32],[0,510,48.1],[0,0,1]]").rejected("主点")
        matrix("[[500,1,32],[0,510,24],[0,0,1]]").rejected("camera_matrix_px")
        matrix("[[500,0,32],[0,510,24],[0,0,true]]").rejected("camera_matrix_px[2][2]")
        camera.with("pixel_origin", "\"center\"").rejected("pixel_origin")
        camera.with("distortion_model", "\"fisheye\"").rejected("distortion_model")
        camera.with("distortion_order", """["k1","k2","p1","p2","k2"]""").rejected("distortion_order")
        camera.with("distortion_coefficients", "[0]").rejected("distortion_coefficients")
        camera.with("distortion_coefficients", "[0,0,0,0,0.01]").rejected("fixed_zero")
        camera.with("fixed_zero", "[false]").rejected("fixed_zero")
        camera.with("fixed_zero", """["k3","skew","fx"]""").rejected("fixed_zero")
        camera.with("distortion_order", """["fx","k2","p1","p2","k3"]""").rejected("distortion_order")
        screen.with("screen_axes", """"origin at top left; x left, y down, z away from viewer"""").rejected("screen_axes")
        camera.with("observability_ratio", "0").rejected("observability_ratio")
        camera.with("observability_ratio", "1e-9").rejected("observability_ratio")
        assertTrue(camera.with("observability_ratio", "1e-6").check())
        assertTrue(camera.with("observability_ratio", "1").check())
        camera.with("observability_ratio", "1.01").rejected("observability_ratio")
    }

    @Test
    fun `外参必须从屏幕到相机且满足右手正交旋转`() {
        screen.inside("T_C_D", "from_frame", "\"C\"").rejected("from_frame")
        screen.inside("T_C_D", "convention", "\"T_B_A\"").rejected("convention")
        screen.inside("T_C_D", "rotation", "[[1,0.01,0],[0,1,0],[0,0,1]]").rejected("正交")
        screen.inside("T_C_D", "rotation", "[[-1,0,0],[0,1,0],[0,0,1]]").rejected("行列式")
        screen.inside("T_C_D", "translation_m", "[0,0,1e999]").rejected("translation_m")
    }

    @Test
    fun `平移模的实际偏差和申报偏差各自受容差限制且须相符`() {
        screen.inside("T_C_D", "translation_m", "[0.0234375,0.03125,0]").rejected("translation_m")
        screen.inside("independent_center_distance", "distance_m", "0.10144042968749").rejected("tolerance_m")
        screen.inside("independent_center_distance", "tolerance_m", "0").rejected("tolerance_m")
        screen.with("center_distance_error_m", "0.01").rejected("center_distance_error_m")
        screen.with("center_distance_error_m", "0.0001").rejected("center_distance_error_m")
        val exact = screen.inside("independent_center_distance", "distance_m", "0.1015625")
        assertTrue(exact.with("center_distance_error_m", "0").check())
        exact.with("center_distance_error_m", "-1e-15").rejected("center_distance_error_m")
    }
}
