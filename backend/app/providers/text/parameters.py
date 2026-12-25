import json
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

# 按任务复杂度设置默认值；接口配置及单次任务的显式参数仍可覆盖。
TEXT_TASK_DEFAULTS: dict[str, tuple[str, int]] = {
    "NovelAnalysisOutput": ("high", 8192),
    "ScreenplayOutput": ("high", 16384),
    "ScreenplayScene": ("high", 8192),
    "StoryReviewOutput": ("high", 8192),
    "AssetExtractionOutput": ("low", 16384),
    "AssetPromptOutput": ("medium", 8192),
    "ShotExtractionOutput": ("none", 16384),
    "ShotBeatPlanOutput": ("low", 12288),
    "ShotStagingOutput": ("medium", 8192),
    "ShotReviewPatchOutput": ("high", 8192),
    "ShotImagePromptOutput": ("medium", 8192),
    "ShotVideoPromptOutput": ("high", 8192),
    "ShotDirectorPlanOutput": ("high", 8192),
    "ShotVideoPromptOptimizeOutput": ("medium", 8192),
    "ShotContinuityPairOutput": ("high", 8192),
    "BatchRefinedPromptsOutput": ("medium", 16384),
    "ShotQualityFixOutput": ("high", 8192),
    "KeyframeQaOutput": ("high", 8192),
}


@lru_cache(maxsize=32)
def schema_instructions(schema: type[BaseModel]) -> str:
    """移除纯展示用标题并紧凑序列化，保留字段名称及全部校验约束。"""
    def compact(value: Any) -> Any:
        if isinstance(value, list):
            return [compact(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key == "title":
                continue
            if key in {"default", "const", "enum", "examples"}:
                result[key] = item
                continue
            if key == "properties":
                result[key] = {
                    name: compact(child)
                    for name, child in item.items()
                    if not (isinstance(child, dict) and child.get("deprecated") is True)
                }
            elif key in {"$defs", "definitions", "patternProperties"}:
                result[key] = {name: compact(child) for name, child in item.items()}
            else:
                result[key] = compact(item)
        return result

    return json.dumps(
        compact(schema.model_json_schema()), ensure_ascii=False, separators=(",", ":"),
    )


def text_task_params(
    schema: type[BaseModel], *overrides: dict[str, Any],
) -> dict[str, Any]:
    """合并任务默认值，避免同时发送两种互斥的输出预算字段。"""
    effort, tokens = TEXT_TASK_DEFAULTS.get(schema.__name__, ("high", 8192))
    options: dict[str, Any] = {}
    for values in overrides:
        options.update(values)
        if "max_completion_tokens" in values:
            options.pop("max_tokens", None)
        elif "max_tokens" in values:
            options.pop("max_completion_tokens", None)
    if "reasoning_effort" not in options:
        options["reasoning_effort"] = effort
    elif options["reasoning_effort"] in (None, ""):
        # 允许显式传空关闭 reasoning_effort，以适配不支持该字段的兼容网关。
        options.pop("reasoning_effort", None)
    if "max_tokens" not in options and "max_completion_tokens" not in options:
        options["max_tokens"] = tokens
    return options
