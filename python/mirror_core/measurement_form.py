"""把本次打印引用和录入逻辑封装到本地 HTML。运行表单不需要服务端。"""

import json
from pathlib import Path

from .contracts import SCHEMA_VERSION


def render_measurement_form(reference: dict) -> str:
    # 摘录自 template_reference。保持原数值文本，避免浏览器处理外部大码字时损失整数精度。
    raw = json.dumps(reference, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    raw = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    html = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    script = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
    return (html.replace("%%SCHEMA_VERSION%%", SCHEMA_VERSION)
            .replace("%%MODEL%%", script)
            .replace("%%REFERENCE%%", raw))
