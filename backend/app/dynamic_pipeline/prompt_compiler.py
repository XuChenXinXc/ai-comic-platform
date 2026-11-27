"""结构化提示词唯一编译出口（冻结）。

唯一真相源：``VisualStyleSpec``（``prompt_ir.py``）+ ``compile_visual_bible`` /
``render_visual_style_spec``（``visual_anchor.py``）+ ``visual_validator``
只读校验。本模块只做薄 re-export，不拼新字符串：旧链路
``services/prompt_service.py::style_anchor`` 必须经由此处渲染结构化段，
诊断统一走 ``validate_visual_prompt*``，不改旧文本、只暴露诊断。

注意：本模块不在运行时被旧链路导入（旧链路直接用 visual_anchor /
visual_validator，避免 prompt_ir ↔ visual_anchor 的导入环）；它只作为
“冻结出口”的文档化锚点与测试导入点。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查与文档锚定
    from app.dynamic_pipeline.prompt_ir import VisualStyleSpec
    from app.dynamic_pipeline.visual_anchor import (
        compile_visual_bible,
        merge_visual_bible_negative,
        parse_visual_bible,
        render_visual_style_spec,
    )
    from app.dynamic_pipeline.visual_validator import (
        validate_visual_prompt,
        validate_visual_prompt_lenient,
    )

__all__ = [
    "VisualStyleSpec",
    "compile_visual_bible",
    "merge_visual_bible_negative",
    "parse_visual_bible",
    "render_visual_style_spec",
    "validate_visual_prompt",
    "validate_visual_prompt_lenient",
]
