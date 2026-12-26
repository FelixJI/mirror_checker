"""把本次打印引用和录入逻辑封装到本地 HTML。运行表单不需要服务端。"""

from importlib.resources import files
import json
from zipfile import BadZipFile

from .contracts import ContractError, SCHEMA_VERSION


def render_measurement_form(reference: dict) -> str:
    # 摘录自 template_reference。保持原数值文本，避免浏览器处理外部大码字时损失整数精度。
    raw = json.dumps(reference, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    raw = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    try:
        resources = files("mirror_core")
        html = resources.joinpath("measurement_form.html").read_text(encoding="utf-8")
        script = resources.joinpath("measurement_form.js").read_text(encoding="utf-8")
        if not script.strip() or any(html.count(token) != 1 for token in
                                     ("%%SCHEMA_VERSION%%", "%%MODEL%%", "%%REFERENCE%%")):
            raise ValueError("表单资源不完整")
    except (OSError, KeyError, ValueError, BadZipFile) as exc:
        raise ContractError("缺少完整测量表单，请使用完整的离线包或重新取得仓库文件。") from exc
    return (html.replace("%%SCHEMA_VERSION%%", SCHEMA_VERSION)
            .replace("%%MODEL%%", script)
            .replace("%%REFERENCE%%", raw))
