"""素材设定图提示词模板渲染器。

将 ``backend/app/prompts/templates/`` 下的设定图模板渲染为最终提示词正文。

模板语法（极简）：
- ``{slot}``：占位符，渲染时替换为 context 中同名槽位的值；
  模板引用了 context 中不存在的槽位时抛 ``ValueError``。
- ``[[if:slot]]…[[/if:slot]]``：条件块，slot 的值为空（空串或假值）时整块删除；
  支持跨行与段落内嵌，不支持嵌套。
- 段落之间以空行分隔，输出以两个换行符连接，首尾空白被清理。

槽位值在渲染前由 ``prompt_service`` 中的共享上下文函数基于素材档案（profile）计算完成，
保证模板渲染路径与内置兜底函数输出逐字一致。
"""

import re
from pathlib import Path
from typing import Any

from app.services.prompt_service import (
    _asset_detail,
    _build_character_sheet_context,
    _build_prop_sheet_context,
    _build_scene_sheet_context,
)

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "prompts" / "templates"

_SLOT_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_IF_PATTERN = re.compile(
    r"\[\[if:([A-Za-z_][A-Za-z0-9_]*)\]\](.*?)\[\[/if:\1\]\]",
    re.DOTALL,
)


def render_template(template_text: str, context: dict[str, Any]) -> str:
    """渲染模板文本：条件块 → 占位符 → 分段清理。"""
    template_text = template_text.replace("\r\n", "\n")

    def conditional(match: re.Match[str]) -> str:
        slot, body = match.group(1), match.group(2)
        value = context.get(slot)
        if isinstance(value, str):
            keep = bool(value.strip())
        else:
            keep = bool(value)
        return body if keep else ""

    template_text = _IF_PATTERN.sub(conditional, template_text)

    missing: list[str] = []

    def fill(match: re.Match[str]) -> str:
        slot = match.group(1)
        if slot not in context:
            missing.append(slot)
            return ""
        return str(context.get(slot) or "")

    template_text = _SLOT_PATTERN.sub(fill, template_text)
    if missing:
        raise ValueError(f"模板引用了未提供的槽位：{sorted(set(missing))}")

    paragraphs = [part.strip() for part in template_text.split("\n\n")]
    return "\n\n".join(part for part in paragraphs if part)


def render_asset_body(
    *,
    asset_type: str,
    asset_name: str,
    profile: dict[str, Any],
    prompt: str,
    negative_prompt: str,
    consistency_keywords: list[str],
    composition: str,
    style_medium: str = "2d",
    aspect_ratio: str = "16:9",
) -> str:
    """按素材类型读取设定图模板并渲染正文。

    ``negative_prompt`` 应为已合并默认负向的最终值。
    未知素材类型抛 ``ValueError``，由调用方走内置兜底路径。
    """
    detail = _asset_detail(prompt, profile)
    context_builders = {
        "character": _build_character_sheet_context,
        "prop": _build_prop_sheet_context,
        "scene": _build_scene_sheet_context,
    }
    builder = context_builders.get(asset_type)
    if builder is None:
        raise ValueError(f"没有可用的设定图模板：{asset_type}")
    extra_kwargs = {"aspect_ratio": aspect_ratio} if asset_type == "scene" else {}
    context = builder(
        name=asset_name,
        profile=profile,
        detail=detail,
        consistency_keywords=consistency_keywords,
        composition=composition,
        negative_prompt=negative_prompt,
        style_medium=style_medium,
        **extra_kwargs,
    )
    template_path = TEMPLATE_DIR / f"{asset_type}_sheet.md"
    template_text = template_path.read_text(encoding="utf-8")
    return render_template(template_text, context)
