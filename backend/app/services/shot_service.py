from __future__ import annotations

import logging
import re
from typing import Any

from app.db import Database, db
from app.models.tables import shot as shot
from app.services.file_service import file_service as file_service
from app.services.job_service import JobService
from app.services.provider_service import ProviderService
from app.services.shot_parts.asset_binding import _ShotAssetBindingMixin
from app.services.shot_parts.crud import _ShotCrudMixin
from app.services.shot_parts.extraction import _ShotExtractionMixin
from app.services.shot_parts.prompts import _ShotPromptsMixin
from app.services.shot_parts.review import _ShotReviewMixin

logger = logging.getLogger(__name__)


class _ShotExtractionCancelled(RuntimeError):
    """分镜提取任务已被用户取消。"""

_JSON_FIELDS = {
    "character_ids": "character_ids_json",
    "prop_ids": "prop_ids_json",
    "positions": "positions_json",
    "expressions": "expressions_json",
    "dialogue": "dialogue_json",
    "reference_bindings": "reference_bindings_json",
}

# update 允许写入且为 NOT NULL 的纯文本列：显式传 null 时归一化为空串，
# 避免把 None 写进 NOT NULL 列触发 IntegrityError 500。
_NOT_NULL_TEXT_FIELDS = (
    "source_ref",
    "start_state",
    "action",
    "narration",
    "shot_type",
    "camera_angle",
    "camera_move",
    "end_state",
    "next_hook",
    "transition_from_prev",
    "frame_description",
    "image_prompt",
    "image_prompt_override",
    "video_prompt",
    "video_prompt_override",
    "negative_prompt",
)

_SIGNATURE_FIELDS = (
    "source_type",
    "source_ref",
    "scene_asset_id",
    "character_ids",
    "prop_ids",
    "positions",
    "start_state",
    "action",
    "expressions",
    "dialogue",
    "narration",
    "shot_type",
    "camera_angle",
    "camera_move",
    "duration_sec",
    "end_state",
    "next_hook",
    "transition_from_prev",
    "frame_description",
    "image_prompt",
    "image_prompt_override",
    "video_prompt",
    "video_prompt_override",
    "negative_prompt",
    "reference_bindings",
)

_ACTIVE_JOB_STATUSES = {"queued", "running", "waiting_provider", "downloading"}
# 分镜提取「缺失素材 → 补素材 → 重新提取」的最大补建轮数：每轮调用一次素材补全
# 模型，补建后必然再调用一次分镜模型重新提取验证；超过轮数后按最后一次提取
# 结果报缺失清单，交由用户决定补建。
_MAX_MISSING_REFILL_ROUNDS = 2
# 剧情覆盖校验失败时的总调用次数：初次生成 + 2 次针对性修复。普通结构/连续性
# 错误仍只给一次修复机会，避免无依据放大模型调用。
_COVERAGE_REPAIR_MAX_ATTEMPTS = 3
_PROMPT_GENERATED_FIELDS = {
    "image_prompt",
    "image_prompt_override",
    "video_prompt",
    "video_prompt_override",
    "negative_prompt",
}
_PROMPT_GUARD_FIELDS = tuple(
    field for field in _SIGNATURE_FIELDS if field not in _PROMPT_GENERATED_FIELDS
)

_IMAGE_TOKEN_RE = re.compile(r"@Image(\d+)")


def _collect_prompt_reference_tokens(prompt: str) -> list[str]:
    """按出现顺序收集提示词中的 @ImageN 引用（该编号由入队时的参考图数组决定）。"""
    seen: list[str] = []
    for number in _IMAGE_TOKEN_RE.findall(prompt or ""):
        token = f"@Image{number}"
        if token not in seen:
            seen.append(token)
    return seen


def _reference_token_sentences(prompt: str, tokens: list[str]) -> str:
    """提取每个 @ImageN 所在的整句，作为优化时的只读引用说明。"""
    lines: list[str] = []
    for token in tokens:
        pattern = re.compile(re.escape(token))
        for match in pattern.finditer(prompt):
            start = prompt.rfind("。", 0, match.start()) + 1
            end = prompt.find("。", match.end())
            if end < 0:
                end = len(prompt)
            sentence = prompt[start : end + 1].strip()
            if sentence:
                lines.append(sentence)
            break
    return "\n".join(lines)


def _validate_prompt_reference_identity(
    original: str,
    optimized: str,
    reference_tokens: list[str],
) -> list[str]:
    """确定性校验优化前后的素材引用集合一致，返回问题列表。

    优化只允许调整引用在句子中的表达位置，不允许新增、删除或改号。
    """
    issues: list[str] = []
    original_set = _collect_prompt_reference_tokens(original)
    optimized_set = _collect_prompt_reference_tokens(optimized)
    missing = [token for token in original_set if token not in optimized_set]
    added = [token for token in optimized_set if token not in original_set]
    if missing:
        issues.append(f"丢失引用：{'、'.join(missing)}")
    if added:
        issues.append(f"凭空新增引用：{'、'.join(added)}")
    # 编号顺序含义由参考图数组决定，优化不得改变原有出现顺序的相对关系；
    # 按两份文本中的真实出现顺序比较（只比较原提示词中已存在的引用）。
    original_ordered = _collect_prompt_reference_tokens(original)
    optimized_ordered = _collect_prompt_reference_tokens(optimized)
    shared_original = [token for token in original_ordered if token in optimized_set]
    shared_optimized = [token for token in optimized_ordered if token in original_set]
    if (
        not issues
        and len(shared_original) > 1
        and shared_optimized != shared_original
    ):
        issues.append(
            "引用出现顺序被改变："
            + "→".join(shared_original)
            + " 变为 "
            + "→".join(shared_optimized)
        )
    return issues


_VIDEO_PROTOCOL_START_RE = re.compile(
    r"^\s*(?:Negative|Motion style lock|Animation cadence lock)\s*:",
    re.MULTILINE,
)


def _extract_protocol_tail(prompt: str) -> str:
    """提取渲染器出口注入的协议尾段（从首个协议行到结尾，逐字保留）。"""
    match = _VIDEO_PROTOCOL_START_RE.search(prompt or "")
    if not match:
        return ""
    return prompt[match.start() :]


def _strip_protocol_tail(prompt: str) -> str:
    """移除正文中可能残留的协议行（含 LLM 改写后的版本），供回补前清理。"""
    match = _VIDEO_PROTOCOL_START_RE.search(prompt or "")
    if not match:
        return (prompt or "").rstrip()
    return prompt[: match.start()].rstrip()


def _reattach_video_style_clauses(
    original: str,
    optimized: str,
    style_prompt: str,
) -> str:
    """把优化器可能删除的画风句与协议尾段回补到优化结果。

    - 协议尾段（Negative / Motion style lock / Animation cadence lock）是渲染器
      出口的系统级画风约束，优化结果中的任何残留版本一律删除，改回原文逐字文本；
    - 画风延续句：原提示词含项目画风文本时，优化结果丢失画风文本则补回
      「整体延续……的风格」句，避免 override 生效后画风约束被 LLM 改写或删除。
    """
    protocol = _extract_protocol_tail(original)
    body = _strip_protocol_tail(optimized)
    if protocol:
        body = f"{body}\n\n{protocol}" if body else protocol
    style_key = (style_prompt or "").strip().rstrip("。")
    if (
        style_key
        and style_key in original
        and style_key not in body
    ):
        prefix = f"整体延续{style_key}的风格。"
        body = f"{prefix}\n\n{body}" if body else prefix
    return body
def _prev_plan_visual_tone(prev_shot: dict[str, Any] | None) -> list[str]:
    """从上一镜记录中取导演计划的影像基调，供同场镜头光照时段一致性校验。"""
    if not prev_shot:
        return []
    plan = prev_shot.get("director_plan") or {}
    if not isinstance(plan, dict):
        return []
    tone = plan.get("visualTone") or plan.get("visual_tone") or []
    return [str(item) for item in tone] if isinstance(tone, list) else []


class ShotService(
    _ShotCrudMixin,
    _ShotPromptsMixin,
    _ShotExtractionMixin,
    _ShotAssetBindingMixin,
    _ShotReviewMixin,
):
    _ASSET_ID_REPAIR_DISTANCE = 6
    _REFINE_SEPARATOR = "\n\n===分镜分隔===\n\n"

    def __init__(
        self,
        database: Database | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self.database = database or db
        self.jobs = jobs or JobService(self.database)
        self.providers = ProviderService(self.database)
