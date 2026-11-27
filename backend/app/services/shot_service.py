from __future__ import annotations

import json
import logging
import math
import re
from copy import deepcopy
from typing import Any

from pydantic import ValidationError
from sqlalchemy import and_, cast, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.types import String

from app.db import Database, db
from app.dynamic_pipeline.visual_anchor import (
    compile_visual_bible,
    parse_visual_bible,
    visual_bible_brief,
)
from app.dynamic_pipeline.visual_validator import (
    validate_visual_prompt,
    validate_visual_prompt_lenient,
)
from app.jobs.repository import NON_TERMINAL_STATUSES
from app.models.tables import (
    asset,
    asset_image,
    chapter,
    job,
    keyframe_version,
    project,
    screenplay,
    shot,
    shot_audio,
    video_version,
)
from app.prompts import load_prompt
from app.providers.text.parameters import text_task_params
from app.schemas import (
    MAX_SHOT_DURATION_SEC,
    MIN_SHOT_DURATION_SEC,
    BatchRefinedPromptsOutput,
    ScreenplayDialogue,
    ShotContinuityPairOutput,
    ShotDirectorPlanOutput,
    ShotExtractionOutput,
    ShotImagePromptOutput,
    ShotOutput,
    ShotQualityFixOutput,
    ShotVideoPromptOptimizeOutput,
    ShotVideoPromptOutput,
    StoryReviewOutput,
)
from app.services.asset_matching import (
    names_match,
    normalize_label,
    scene_bracket_equivalent,
)
from app.services.asset_service import AssetService
from app.services.director_plan import (
    director_bundle_from_llm,
    validate_shot_consistency,
)
from app.services.errors import ServiceError, bad_request, conflict, not_found
from app.services.file_service import FileServiceError, file_service, project_media_url
from app.services.job_service import JobService
from app.services.natural_video_prompt import validate_natural_style
from app.services.prompt_service import (
    compile_keyframe_prompt,
    compile_video_prompt,
    effective_video_duration,
    resolve_keyframe_description,
    resolve_video_description,
    shot_template_context,
)
from app.services.prop_utils import is_critical_prop
from app.services.provider_service import ProviderService
from app.services.setting_service import get_camera_policy
from app.services.shot_visibility import is_visible_mention, reconcile_visible_characters
from app.services.signature_service import (
    calculate_signature,
    screenplay_review_signature,
    shot_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    new_id,
    row_dict,
    sanitize_error_message,
    utc_now,
)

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


class ShotService:
    def __init__(
        self,
        database: Database | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self.database = database or db
        self.jobs = jobs or JobService(self.database)
        self.providers = ProviderService(self.database)
        # 预览编译用的默认视频 provider 型号缓存（按项目），避免逐行重复解析。
        self._video_model_cache: dict[str, str] = {}
        self._video_audio_cache: dict[str, bool] = {}

    def _project(self, project_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(project).where(project.c.id == project_id)).first()
            )
        if record is None:
            raise not_found("项目")
        return record

    def _chapter(self, chapter_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(chapter).where(chapter.c.id == chapter_id)).first()
            )
        if record is None:
            raise not_found("章节")
        return record

    @staticmethod
    def _validate_duration(value: Any) -> None:
        try:
            duration = float(value)
        except (TypeError, ValueError) as exc:
            raise bad_request("分镜时长必须是数字") from exc
        if not math.isfinite(duration):
            raise bad_request("分镜时长必须是有限数字")
        if duration < MIN_SHOT_DURATION_SEC or duration > MAX_SHOT_DURATION_SEC:
            raise bad_request(
                f"分镜时长必须在{MIN_SHOT_DURATION_SEC}-{MAX_SHOT_DURATION_SEC}秒之间"
            )

    @staticmethod
    def _validate_dialogue_duration(
        dialogue: Any,
        duration_sec: Any,
        action: Any,
    ) -> None:
        warning = ShotOutput.dialogue_duration_warning_for(
            dialogue,
            float(duration_sec),
            str(action or ""),
        )
        if warning:
            raise bad_request(f"分镜台词时长校验失败：{warning}")

    @staticmethod
    def _scene_no(source_ref: str) -> int | None:
        match = re.match(r"scene:(\d+)(?:\||$)", source_ref)
        return int(match.group(1)) if match else None

    @classmethod
    def _decode(cls, record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        for alias, column in _JSON_FIELDS.items():
            value = json_loads(result[column], [])
            result[column] = value
            result[alias] = value
        # 导演计划是对象结构（{} 为空），不能套用上面的列表默认值。
        result["director_plan"] = json_loads(result.get("director_plan_json") or "{}", {})
        result["scene_no"] = cls._scene_no(result["source_ref"])
        return result

    @staticmethod
    def _media_record(
        connection: Any,
        table: Any,
        shot_id: str,
        project_id: str,
    ) -> dict[str, Any] | None:
        record = row_dict(
            connection.execute(
                select(table).where(
                    table.c.shot_id == shot_id,
                    table.c.is_current.is_(True),
                )
            ).first()
        )
        if record and record.get("file_path"):
            record["file_url"] = project_media_url(project_id, record["file_path"])
            record["media_url"] = record["file_url"]
        if record:
            record["is_current"] = bool(record["is_current"])
        return record

    @staticmethod
    def _asset_names(connection: Any, current: dict[str, Any]) -> dict[str, str]:
        asset_ids = [
            item
            for item in [
                current.get("scene_asset_id"),
                *current.get("character_ids", []),
                *current.get("prop_ids", []),
            ]
            if item
        ]
        if not asset_ids:
            return {}
        return {
            row.id: row.name
            for row in connection.execute(
                select(asset.c.id, asset.c.name).where(asset.c.id.in_(asset_ids))
            )
        }

    @staticmethod
    def _character_costumes(connection: Any, current: dict[str, Any]) -> dict[str, str]:
        char_ids = [item for item in current.get("character_ids", []) if item]
        if not char_ids:
            return {}
        result: dict[str, str] = {}
        for row in connection.execute(
            select(asset.c.name, asset.c.profile_json).where(
                asset.c.id.in_(char_ids),
                asset.c.asset_type == "character",
            )
        ):
            profile = json_loads(row.profile_json, {})
            costume = str(profile.get("costume") or "").strip()
            main_color = str(
                profile.get("main_color") or profile.get("color") or ""
            ).strip()
            parts = []
            if costume:
                parts.append(f"身穿{costume}")
            if main_color:
                parts.append(f"服装主色调为{main_color}")
            if parts:
                result[row.name] = "，".join(parts)
        return result

    @staticmethod
    def _reference_labels(
        connection: Any,
        bindings: list[dict[str, Any]],
    ) -> list[str]:
        labels = {
            "character_identity": "锁定角色身份与服装",
            "scene_layout": "锁定场景空间结构和光线",
            "prop_identity": "锁定物品外观、材质和结构",
            "previous_keyframe": "锁定上一镜构图与连续性",
        }
        result: list[str] = []
        for binding in bindings:
            role = str(binding.get("role", ""))
            name = ""
            if binding.get("asset_id"):
                name = (
                    connection.execute(
                        select(asset.c.name).where(asset.c.id == binding["asset_id"])
                    ).scalar()
                    or ""
                )
            elif binding.get("keyframe_id"):
                shot_no = connection.execute(
                    select(shot.c.shot_no)
                    .join(keyframe_version, keyframe_version.c.shot_id == shot.c.id)
                    .where(keyframe_version.c.id == binding["keyframe_id"])
                ).scalar()
                if shot_no:
                    name = f"上一镜分镜 {shot_no}"
            if name:
                result.append(f"{name}，{labels.get(role, '锁定当前参考信息')}")
        return result

    def _compiled_reference_bindings(
        self,
        current: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """按实际媒体入参顺序合并当前素材图与人工参考绑定。"""
        current_bindings, _ = self._current_reference_bindings(current)
        requested: list[tuple[str, str]] = []
        if current.get("scene_asset_id"):
            requested.append(("scene_layout", current["scene_asset_id"]))
        requested.extend(
            ("character_identity", asset_id)
            for asset_id in current.get("character_ids", [])
            if asset_id
        )
        requested.extend(
            ("prop_identity", asset_id)
            for asset_id in current.get("prop_ids", [])
            if asset_id
        )
        requested_keys = set(requested)
        manual_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        extra_asset_bindings: list[dict[str, Any]] = []
        seen_extra_keys: set[tuple[str, str]] = set()
        previous_keyframe_bindings: list[dict[str, Any]] = []
        for binding in current.get("reference_bindings", []) or []:
            if not isinstance(binding, dict):
                continue
            role = str(binding.get("role", ""))
            if role == "previous_keyframe":
                previous_keyframe_bindings.append(binding)
                continue
            asset_id = binding.get("asset_id")
            key = (role, str(asset_id)) if asset_id else None
            if key in requested_keys:
                # 人工选择的素材图优先于自动 current 图，即使它是历史版本。
                manual_by_key.setdefault(key, binding)
            elif key is not None and key not in seen_extra_keys:
                # 人工绑定即使不在场景/角色/物品 id 列表中也要保留（binding-only 素材），
                # 否则会被静默丢弃，且不再参与媒体签名；仅按 (role, asset_id) 去重。
                seen_extra_keys.add(key)
                extra_asset_bindings.append(binding)

        auto_by_key = {
            (str(binding.get("role", "")), str(binding.get("asset_id"))): binding
            for binding in current_bindings
            if binding.get("asset_id")
        }
        merged: list[dict[str, Any]] = []
        for key in requested:
            binding = manual_by_key.get(key) or auto_by_key.get(key)
            if binding is not None:
                merged.append(binding)
        return [
            *merged,
            *extra_asset_bindings,
            *previous_keyframe_bindings,
        ]

    def _preview_video_duration(
        self,
        current_project: dict[str, Any],
        duration_sec: float,
    ) -> float | int:
        """预览编译使用的有效视频时长，与 media_service.queue_video 入队时保持一致。

        provider 解析失败（如尚未配置视频 Provider）时退回原始时长，不影响列表展示。
        """
        cache_key = str(current_project["id"])
        if cache_key not in self._video_model_cache:
            try:
                _, video_config = self.providers.resolve(
                    kind="video",
                    provider_id=current_project["default_video_provider_id"],
                )
                # provider 配置可能缺 model 字段：与下方 ServiceError 同样按降级处理
                self._video_model_cache[cache_key] = str(video_config.get("model", ""))
            except ServiceError:
                self._video_model_cache[cache_key] = ""
        model = self._video_model_cache[cache_key]
        return effective_video_duration(model, duration_sec) if model else duration_sec

    def _video_audio_driven(self, current_project: dict[str, Any]) -> bool:
        """视频 Provider 是否支持音频输入驱动口型（预览编译与入队口径一致）。"""
        cache_key = str(current_project["id"])
        if cache_key not in self._video_audio_cache:
            try:
                provider, _config = self.providers.resolve(
                    kind="video",
                    provider_id=current_project["default_video_provider_id"],
                )
                self._video_audio_cache[cache_key] = bool(
                    getattr(provider, "supports_audio_input", False)
                )
            except ServiceError:
                self._video_audio_cache[cache_key] = False
        return self._video_audio_cache[cache_key]

    def _add_compiled_prompts(
        self,
        connection: Any,
        current_project: dict[str, Any],
        current: dict[str, Any],
        prev_shot: dict[str, Any] | None = None,
    ) -> None:
        prev_end_state = ""
        if prev_shot:
            # 文字前情只在动作确有承接时交代（continuous / elliptical）。
            # 独立机位或换场景时交代上一镜结束位置，会让模型把两个画面混在一起。
            if current.get("transition_from_prev") in {"continuous", "elliptical"}:
                prev_end_state = str(
                    prev_shot.get("end_state") or prev_shot.get("next_hook") or ""
                ).strip()
        context = shot_template_context(
            current,
            self._asset_names(connection, current),
            prev_end_state,
            character_costumes=self._character_costumes(connection, current),
        )
        current["reference_bindings"] = self._compiled_reference_bindings(current)
        labels = self._reference_labels(connection, current["reference_bindings"])
        image_prompt = resolve_keyframe_description(
            current["image_prompt"],
            current["frame_description"],
        )
        video_prompt = resolve_video_description(
            video_prompt=current["video_prompt"],
            start_state=current["start_state"],
            action=current["action"],
            end_state=current["end_state"],
            camera_move=current["camera_move"],
            duration_sec=current["duration_sec"],
        )
        current["compiled_image_prompt"] = compile_keyframe_prompt(
            style_prompt=current_project["style_prompt"],
            aspect_ratio=current_project["aspect_ratio"],
            image_prompt=image_prompt,
            anchors=[f"@Image{index}：{label}。" for index, label in enumerate(labels, start=1)],
            shot_context=context,
            negative_prompt=current["negative_prompt"],
            visual_bible=parse_visual_bible(current_project),
        )
        current["final_image_prompt"] = (
            str(current["image_prompt_override"] or "").strip() or current["compiled_image_prompt"]
        )

        # 预览用的 @Image 编号必须与 media_service.queue_video 实际下发的顺序一致：
        # 手工来源分镜从第二镜起（continuous 且上一镜已有结束帧）把上一镜末帧作为
        # 本镜第 0 秒起始帧放在 @Image1、关键帧作为结束目标放在 @Image2；
        # 其余情况关键帧固定 @Image1，上一镜末帧（仅 continuous 且已生成）次之。
        has_prev_end_frame = False
        if prev_shot and current.get("transition_from_prev") == "continuous":
            has_prev_end_frame = bool(
                connection.execute(
                    select(video_version.c.end_frame_path)
                    .where(
                        video_version.c.shot_id == prev_shot["id"],
                        video_version.c.is_current.is_(True),
                        video_version.c.status == "completed",
                        video_version.c.end_frame_path.isnot(None),
                    )
                    .limit(1)
                ).scalar()
            )

        if has_prev_end_frame and str(current.get("source_ref") or "") == "manual":
            video_anchors = [
                "@Image1：上一镜结束帧，作为本镜第0秒起始帧（严格从该画面开始）。",
                "@Image2：当前分镜关键帧，作为本镜动作结束的目标帧。",
            ]
        else:
            video_anchors = ["@Image1：当前分镜关键帧，锁定构图、人物左右关系和起始站位。"]
            if has_prev_end_frame:
                video_anchors.append("@Image2：上一镜结束帧，仅用于衔接连贯，不是本镜起始画面。")
        base_index = len(video_anchors) + 1
        video_anchors.extend(
            f"@Image{base_index + index}：{label}。" for index, label in enumerate(labels)
        )

        current["compiled_video_prompt"] = compile_video_prompt(
            style_prompt=current_project["style_prompt"],
            aspect_ratio=current_project["aspect_ratio"],
            video_prompt=video_prompt,
            duration_sec=self._preview_video_duration(current_project, current["duration_sec"]),
            anchors=video_anchors,
            shot_context=context,
            negative_prompt=current["negative_prompt"],
            director_plan=current.get("director_plan") or None,
            visual_bible=parse_visual_bible(current_project),
            audio_driven=self._video_audio_driven(current_project),
        )
        current["final_video_prompt"] = (
            str(current["video_prompt_override"] or "").strip() or current["compiled_video_prompt"]
        )
        # 最终一致性校验：视觉校验器只读暴露（warning，不阻断旧链路），
        # 把与项目画风冲突的写实化/电影化词汇展示给前端（shape 对齐 ConsistencyIssue）。
        # 豁免来源传编译后的结构化画风：写实/3D 项目自带的 PBR、电影感等词是
        # 画风本身声明，不按越权误报。
        validator_style = {
            "style_prompt": current_project["style_prompt"],
            **compile_visual_bible(
                current_project["style_prompt"],
                parse_visual_bible(current_project),
            ).model_dump(),
        }
        def _format_issue(item: dict[str, Any], prefix: str) -> dict[str, Any]:
            raw_msg = item["message"]
            formatted_msg = (
                f"{prefix}{raw_msg}"
                if not raw_msg.startswith("【")
                else raw_msg
            )
            return {
                "code": item["code"],
                "severity": item["level"],
                "message": formatted_msg,
                "path": item.get("path") or "",
                "details": item.get("details") or {},
            }

        image_issues = [
            _format_issue(item, "【分镜图】")
            for item in validate_visual_prompt_lenient(
                current["compiled_image_prompt"],
                style=validator_style,
                path="compiled_image_prompt",
            )
        ]
        video_issues = [
            _format_issue(item, "【视频】")
            for item in validate_visual_prompt_lenient(
                current["compiled_video_prompt"],
                style=validator_style,
                path="compiled_video_prompt",
            )
        ]
        current["consistency_issues"] = [*image_issues, *video_issues]
        director_plan_value = current.get("director_plan") or None
        if director_plan_value:
            bundle = director_bundle_from_llm(director_plan_value)
            current["consistency_issues"].extend([
                {
                    "code": issue.code,
                    "severity": issue.severity,
                    "message": issue.message,
                    "details": issue.details,
                }
                for issue in validate_shot_consistency(
                    shot={**current, "prop_names": context.get("props") or []},
                    timeline=bundle.timeline,
                    dialogue_bindings=bundle.dialogue_bindings,
                    duration_sec=self._preview_video_duration(
                        current_project, current["duration_sec"]
                    ),
                    prev_end_state=prev_end_state,
                    prev_visual_tone=_prev_plan_visual_tone(prev_shot),
                    camera_policy=get_camera_policy(self.database),
                )
            ])

    def list(self, chapter_id: str) -> list[dict[str, Any]]:
        current_chapter = self._chapter(chapter_id)
        project_id = current_chapter["project_id"]
        current_project = self._project(project_id)
        statement = (
            select(shot)
            .where(shot.c.chapter_id == chapter_id)
            .order_by(shot.c.shot_order, shot.c.shot_no)
        )
        with self.database.engine.connect() as connection:
            # 先收集所有 records，再按顺序传前一条给 _add_compiled_prompts
            # 使得 previous_state 能正确使用上一镜的 end_state
            raw_records = []
            for row in connection.execute(statement):
                record = self._decode(dict(row._mapping))
                source_now = self._current_source_signature(
                    connection, current_chapter, record["source_type"]
                )
                record["is_stale"] = bool(
                    record["source_signature"] and record["source_signature"] != source_now
                )
                record["current_keyframe"] = self._media_record(
                    connection, keyframe_version, record["id"], project_id
                )
                record["current_video"] = self._media_record(
                    connection, video_version, record["id"], project_id
                )
                raw_records.append(record)
            for i, record in enumerate(raw_records):
                prev = raw_records[i - 1] if i > 0 else None
                self._add_compiled_prompts(connection, current_project, record, prev)
        for record in raw_records:
            record["chapter_no"] = current_chapter["chapter_no"]
            record["chapter_title"] = current_chapter["title"]
        return raw_records

    def list_project(self, project_id: str) -> list[dict[str, Any]]:
        """全书分镜，按章节序 + 镜序排列。供跨章节的审校、精修与质量报告使用。

        优化：一次查询获取所有分镜，避免 N+1 查询问题。
        """
        current_project = self._project(project_id)
        with self.database.engine.connect() as connection:
            # 一次性查询所有章节信息
            chapter_map = {
                row.id: {
                    "id": row.id,
                    "chapter_no": row.chapter_no,
                    "title": row.title,
                    "source_signature": row.source_signature,
                }
                for row in connection.execute(
                    select(
                        chapter.c.id,
                        chapter.c.chapter_no,
                        chapter.c.title,
                        chapter.c.source_signature,
                    )
                    .where(chapter.c.project_id == project_id)
                    .order_by(chapter.c.chapter_no)
                )
            }

            if not chapter_map:
                return []

            # 一次性查询所有分镜（按章节序 + 镜序排列）
            statement = (
                select(shot, chapter.c.chapter_no)
                .join(chapter, shot.c.chapter_id == chapter.c.id)
                .where(chapter.c.project_id == project_id)
                .order_by(chapter.c.chapter_no, shot.c.shot_order, shot.c.shot_no)
            )

            raw_records = []
            for row in connection.execute(statement):
                record = self._decode(dict(row._mapping))
                chapter_id = record["chapter_id"]
                chapter_info = chapter_map[chapter_id]

                # 获取源签名：复用已加载的 chapter_map，避免每行再开一次
                # 连接回查 chapter 表（原实现注释声称避免 N+1 却仍在循环内查询）。
                source_now = self._current_source_signature_for_chapter(
                    connection,
                    chapter_info,
                    record["source_type"],
                )
                record["is_stale"] = bool(
                    record["source_signature"] and record["source_signature"] != source_now
                )

                # 获取当前关键帧和视频
                record["current_keyframe"] = self._media_record(
                    connection, keyframe_version, record["id"], project_id
                )
                record["current_video"] = self._media_record(
                    connection, video_version, record["id"], project_id
                )

                # 添加章节信息
                record["chapter_no"] = chapter_info["chapter_no"]
                record["chapter_title"] = chapter_info["title"]
                raw_records.append(record)

            # 计算编译后的提示词（需要前一镜信息）
            for i, record in enumerate(raw_records):
                prev = raw_records[i - 1] if i > 0 else None
                self._add_compiled_prompts(connection, current_project, record, prev)

        return raw_records


    def get(self, shot_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(connection.execute(select(shot).where(shot.c.id == shot_id)).first())
            if record is None:
                raise not_found("分镜")
            result = self._decode(record)
            # 取上一镜轻量数据参与编译，保证单镜详情与列表/入队的
            # 衔接锚点（@Image 编号）口径一致。
            prev_row = connection.execute(
                select(shot.c.id, shot.c.end_state, shot.c.next_hook)
                .where(
                    shot.c.chapter_id == result["chapter_id"],
                    shot.c.shot_order < result["shot_order"],
                )
                .order_by(shot.c.shot_order.desc())
                .limit(1)
            ).first()
            self._add_compiled_prompts(
                connection,
                self._project(result["project_id"]),
                result,
                dict(prev_row._mapping) if prev_row else None,
            )
            return result

    @staticmethod
    def _adjacent_shot_data(
        connection: Any,
        chapter_id: str,
        shot_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """返回上一镜和下一镜的轻量数据，供提示词生成时注入衔接信息。"""
        ordered_ids = list(
            connection.execute(
                select(shot.c.id)
                .where(shot.c.chapter_id == chapter_id)
                .order_by(shot.c.shot_order, shot.c.shot_no)
            ).scalars()
        )
        try:
            idx = ordered_ids.index(shot_id)
        except ValueError:
            return None, None
        prev_data: dict[str, Any] | None = None
        next_data: dict[str, Any] | None = None
        if idx > 0:
            row = connection.execute(
                select(
                    shot.c.shot_no,
                    shot.c.end_state,
                    shot.c.next_hook,
                    shot.c.action,
                    shot.c.director_plan_json,
                ).where(shot.c.id == ordered_ids[idx - 1])
            ).first()
            if row:
                prev_data = dict(row._mapping)
        if idx < len(ordered_ids) - 1:
            row = connection.execute(
                select(
                    shot.c.shot_no,
                    shot.c.start_state,
                    shot.c.action,
                ).where(shot.c.id == ordered_ids[idx + 1])
            ).first()
            if row:
                next_data = dict(row._mapping)
        return prev_data, next_data

    def _current_source_signature(
        self,
        connection: Any,
        chapter_record: dict[str, Any],
        source_type: str,
    ) -> str:
        if source_type == "novel":
            return chapter_record["source_signature"]
        return (
            connection.execute(
                select(screenplay.c.own_signature).where(
                    screenplay.c.chapter_id == chapter_record["id"]
                )
            ).scalar()
            or ""
        )

    @staticmethod
    def _current_source_signature_for_chapter(
        connection: Any,
        chapter_info: dict[str, Any],
        source_type: str,
    ) -> str:
        """list_project 内部复用：chapter_info 来自一次查询的 chapter_map，
        避免逐行回查 chapter 表（screenplay 签名仍需查询，但不再重复读 chapter）。
        """
        if source_type == "novel":
            return str(chapter_info.get("source_signature") or "")
        return (
            connection.execute(
                select(screenplay.c.own_signature).where(
                    screenplay.c.chapter_id == chapter_info.get("id")
                )
            ).scalar()
            or ""
        )

    def _source_signature(self, chapter_record: dict[str, Any], source_type: str) -> str:
        with self.database.engine.connect() as connection:
            signature = self._current_source_signature(connection, chapter_record, source_type)
        if source_type == "screenplay" and not signature:
            raise conflict("当前章节还没有可用剧本")
        return signature

    def _signature(self, values: dict[str, Any]) -> str:
        return shot_signature({key: values.get(key) for key in _SIGNATURE_FIELDS})

    @staticmethod
    def _prompt_guard_signature(current: dict[str, Any], prompt_type: str) -> str:
        values = {field: current.get(field) for field in _PROMPT_GUARD_FIELDS}
        values[f"{prompt_type}_prompt"] = current.get(f"{prompt_type}_prompt")
        values[f"{prompt_type}_prompt_override"] = current.get(f"{prompt_type}_prompt_override")
        return shot_signature(values)

    def _prompt_job_input(
        self,
        current: dict[str, Any],
        prompt_type: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "expected_revision": current["revision"],
            "expected_prompt_signature": self._prompt_guard_signature(current, prompt_type),
            "expected_negative_prompt": current["negative_prompt"],
            "expected_status": current["status"],
            "params": params,
        }

    def _validate_asset_ids(
        self,
        project_id: str,
        *,
        scene_asset_id: str | None,
        character_ids: list[str],
        prop_ids: list[str],
    ) -> None:
        requested: list[tuple[str, str]] = []
        if scene_asset_id:
            requested.append((scene_asset_id, "scene"))
        requested.extend((item, "character") for item in character_ids)
        requested.extend((item, "prop") for item in prop_ids)
        if not requested:
            return
        ids = [item[0] for item in requested]
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(asset.c.id, asset.c.asset_type, asset.c.project_id).where(
                    asset.c.id.in_(ids)
                )
            ).all()
        actual = {row.id: (row.asset_type, row.project_id) for row in records}
        for asset_id, expected_type in requested:
            if actual.get(asset_id) != (expected_type, project_id):
                raise bad_request(f"素材 {asset_id} 不存在、类型错误或不属于当前项目")

    def _validate_bindings(
        self,
        project_id: str,
        bindings: list[dict[str, Any]],
    ) -> None:
        allowed_asset_roles = {
            "character_identity": "character",
            "scene_layout": "scene",
            "prop_identity": "prop",
        }
        with self.database.engine.connect() as connection:
            for binding in bindings:
                role = binding.get("role")
                if role in allowed_asset_roles:
                    asset_id = binding.get("asset_id")
                    image_id = binding.get("asset_image_id")
                    if not asset_id or not image_id:
                        raise bad_request(f"{role} 绑定必须提供 asset_id 和 asset_image_id")
                    found = connection.execute(
                        select(asset_image.c.id)
                        .join(asset, asset.c.id == asset_image.c.asset_id)
                        .where(
                            asset_image.c.id == image_id,
                            asset_image.c.asset_id == asset_id,
                            asset.c.project_id == project_id,
                            asset.c.asset_type == allowed_asset_roles[role],
                        )
                    ).first()
                    if not found:
                        raise bad_request(f"参考素材图片 {image_id} 无效")
                elif role == "previous_keyframe":
                    keyframe_id = binding.get("keyframe_id")
                    if not keyframe_id:
                        raise bad_request("上一镜关键帧绑定必须提供 keyframe_id")
                    found = connection.execute(
                        select(keyframe_version.c.id)
                        .join(shot, shot.c.id == keyframe_version.c.shot_id)
                        .where(
                            keyframe_version.c.id == keyframe_id,
                            shot.c.project_id == project_id,
                        )
                    ).first()
                    if not found:
                        raise bad_request(f"上一镜关键帧 {keyframe_id} 无效")
                else:
                    raise bad_request(f"未知参考图职责：{role}")

    def _next_numbers(self, connection: Any, chapter_id: str) -> tuple[int, int]:
        row = connection.execute(
            select(
                func.max(shot.c.shot_no),
                func.max(shot.c.shot_order),
            ).where(shot.c.chapter_id == chapter_id)
        ).one()
        return (row[0] or 0) + 1, (row[1] or 0) + 1

    def create(self, chapter_id: str, values: dict[str, Any]) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        project_id = current_chapter["project_id"]
        if values.get("duration_sec") is None:
            raise bad_request("必须提供分镜时长")
        self._validate_duration(values["duration_sec"])
        self._validate_dialogue_duration(
            values.get("dialogue", []),
            values["duration_sec"],
            values.get("action", ""),
        )
        source_type = "screenplay"
        with self.database.engine.connect() as connection:
            source_signature = self._current_source_signature(
                connection,
                current_chapter,
                source_type,
            )
        self._validate_asset_ids(
            project_id,
            scene_asset_id=values.get("scene_asset_id"),
            character_ids=values.get("character_ids", []),
            prop_ids=values.get("prop_ids", []),
        )
        self._validate_bindings(project_id, values.get("reference_bindings", []))
        now = utc_now()
        semantic = {key: values.get(key) for key in _SIGNATURE_FIELDS if key in values}
        semantic["source_type"] = source_type
        semantic["duration_sec"] = values["duration_sec"]
        semantic.setdefault("image_prompt_override", "")
        semantic.setdefault("video_prompt_override", "")
        # 这些列 NOT NULL 且无 server_default，未传入时补空串，
        # 允许只提供时长和提示词的手动分镜直接创建。
        for key in (
            "source_ref",
            "start_state",
            "action",
            "narration",
            "shot_type",
            "camera_angle",
            "camera_move",
            "end_state",
            "next_hook",
            "frame_description",
            "image_prompt",
            "video_prompt",
            "negative_prompt",
        ):
            semantic.setdefault(key, "")
        # 该列 NOT NULL；调用方未指定时取安全侧默认（不引用上一镜末帧）
        if not semantic.get("transition_from_prev"):
            semantic["transition_from_prev"] = "scene_change"
        if not values.get("reference_bindings"):
            auto_bindings, _ = self._current_reference_bindings(
                {
                    "project_id": project_id,
                    "scene_asset_id": semantic.get("scene_asset_id"),
                    "character_ids": semantic.get("character_ids", []),
                    "prop_ids": semantic.get("prop_ids", []),
                }
            )
            semantic["reference_bindings"] = auto_bindings
        with self.database.engine.begin() as connection:
            next_no, next_order = self._next_numbers(connection, chapter_id)
            record: dict[str, Any] = {
                "id": new_id("shot"),
                "project_id": project_id,
                "chapter_id": chapter_id,
                "shot_no": values.get("shot_no") or next_no,
                "shot_order": values.get("shot_order") or next_order,
                "source_signature": source_signature,
                "own_signature": self._signature(semantic),
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            }
            for key in _SIGNATURE_FIELDS:
                value = semantic.get(key)
                column = _JSON_FIELDS.get(key, key)
                if column in shot.c:
                    record[column] = json_dumps(value or []) if column.endswith("_json") else value
            try:
                connection.execute(insert(shot).values(**record))
            except IntegrityError as exc:
                raise conflict("分镜编号已存在") from exc
        return self.get(record["id"])

    def sync_asset_image_binding(self, asset_id: str, asset_image_id: str) -> None:
        """素材图切换为当前版本后，回写所有引用该素材的分镜。

        角色/场景/道具均为每素材一张当前图：直接替换绑定中的 asset_image_id。
        分镜生成关键帧时仍会按 _resolve_shot_reference_bindings 重新解析，
        此处只保证静态绑定展示正确。
        """
        with self.database.engine.begin() as connection:
            asset_record = connection.execute(
                select(asset.c.project_id, asset.c.asset_type).where(asset.c.id == asset_id)
            ).first()
            if asset_record is None:
                return
            role = {
                "character": "character_identity",
                "scene": "scene_layout",
                "prop": "prop_identity",
            }.get(asset_record.asset_type)
            if role is None:
                return
            rows = connection.execute(
                select(shot).where(shot.c.project_id == asset_record.project_id)
            ).all()
            replacement = {
                "role": role,
                "asset_id": asset_id,
                "asset_image_id": asset_image_id,
            }
            for row in rows:
                current = self._decode(dict(row._mapping))
                if asset_id not in {
                    current.get("scene_asset_id"),
                    *current.get("character_ids", []),
                    *current.get("prop_ids", []),
                }:
                    continue
                bindings = current["reference_bindings"]
                next_bindings: list[dict[str, Any]] = []
                replaced = False
                for binding in bindings:
                    if isinstance(binding, dict) and binding.get("asset_id") == asset_id:
                        if not replaced:
                            next_bindings.append(replacement)
                            replaced = True
                    else:
                        next_bindings.append(binding)
                if not replaced:
                    next_bindings.append(replacement)
                if next_bindings == bindings:
                    continue
                self._invalidate_media_for_shots(connection, {current["id"]})
                semantic = {
                    key: next_bindings if key == "reference_bindings" else current.get(key)
                    for key in _SIGNATURE_FIELDS
                }
                connection.execute(
                    update(shot)
                    .where(shot.c.id == current["id"])
                    .values(
                        reference_bindings_json=json_dumps(next_bindings),
                        own_signature=self._signature(semantic),
                        revision=current["revision"] + 1,
                        updated_at=utc_now(),
                    )
                )

    def update(
        self,
        shot_id: str,
        values: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        current = self.get(shot_id)
        if expected_revision is not None and current["revision"] != expected_revision:
            raise conflict("分镜已被其他请求更新，请重试")
        # 显式传 null 的 JSON 列表字段归一化为空列表，与 create/_save_extracted 一致，
        # 避免把 "null" 写进 JSON 列或在校验阶段对 None 迭代抛 TypeError。
        for key in _JSON_FIELDS:
            if key in values and values[key] is None:
                values[key] = []
        # 显式传 null 的 NOT NULL 文本列归一化为空串：客户端把 null 当「清空」用，
        # 裸写 None 会触发 IntegrityError 500（scene_asset_id 可为 NULL，保持原样）。
        for key in _NOT_NULL_TEXT_FIELDS:
            if key in values and values[key] is None:
                values[key] = ""
        # status 显式传 null 视为「保持不变」，而不是写入 NOT NULL 列触发 500。
        if "status" in values and values["status"] is None:
            values["status"] = current["status"]
        duration = values.get("duration_sec", current["duration_sec"])
        action = values.get("action", current.get("action", ""))
        dialogue = values.get("dialogue", current.get("dialogue", []))
        self._validate_duration(duration)
        self._validate_dialogue_duration(dialogue, duration, action)
        self._validate_asset_ids(
            current["project_id"],
            scene_asset_id=values.get("scene_asset_id", current["scene_asset_id"]),
            character_ids=values.get("character_ids", current["character_ids"]),
            prop_ids=values.get("prop_ids", current["prop_ids"]),
        )
        # 自动清洗参考绑定：只有本次显式更新了对应 id 字段时，才清掉该 role 下
        # 已不在列表中的旧 binding，防止幽灵绑定。仅更新 reference_bindings
        # （媒体刷新或人工绑定）时不得清洗，否则 binding-only 的人工绑定会被误删。
        binding_fields = ("character_ids", "scene_asset_id", "prop_ids", "reference_bindings")
        if any(k in values for k in binding_fields):
            active_scene_id = values.get("scene_asset_id", current.get("scene_asset_id"))
            active_char_ids = set(
                values.get("character_ids", current.get("character_ids", [])) or []
            )
            active_prop_ids = set(values.get("prop_ids", current.get("prop_ids", [])) or [])
            raw_bindings = values.get("reference_bindings", current.get("reference_bindings", []))
            if isinstance(raw_bindings, list):
                cleaned_bindings = []
                for b in raw_bindings:
                    if not isinstance(b, dict):
                        continue
                    b_role = b.get("role")
                    b_aid = b.get("asset_id")
                    if (
                        b_role == "character_identity"
                        and "character_ids" in values
                        and b_aid not in active_char_ids
                    ):
                        continue
                    if (
                        b_role == "scene_layout"
                        and "scene_asset_id" in values
                        and b_aid != active_scene_id
                    ):
                        continue
                    if (
                        b_role == "prop_identity"
                        and "prop_ids" in values
                        and b_aid not in active_prop_ids
                    ):
                        continue
                    cleaned_bindings.append(b)
                values["reference_bindings"] = cleaned_bindings
        self._validate_bindings(
            current["project_id"],
            values.get("reference_bindings", current["reference_bindings"]),
        )
        changes: dict[str, Any] = {}
        for key, value in values.items():
            if key == "director_plan":
                # 导演计划是对象结构，单独序列化，空值落成 {} 而非 []。
                changes["director_plan_json"] = json_dumps(
                    value if isinstance(value, dict) else {}
                )
                continue
            column = _JSON_FIELDS.get(key, key)
            changes[column] = json_dumps(value or []) if column.endswith("_json") else value
        if values:
            semantic = {key: values.get(key, current.get(key)) for key in _SIGNATURE_FIELDS}
            changes["own_signature"] = self._signature(semantic)
            changes["revision"] = current["revision"] + 1
            if "status" not in changes:
                changes["status"] = "ready"
            changes["updated_at"] = utc_now()
            with self.database.engine.begin() as connection:
                statement = update(shot).where(shot.c.id == shot_id)
                if expected_revision is not None:
                    statement = statement.where(shot.c.revision == expected_revision)
                result = connection.execute(statement.values(**changes))
                if expected_revision is not None and result.rowcount != 1:
                    raise conflict("分镜已被其他请求更新，请重试")
                # 语义字段变化会使旧关键帧/视频失效
                signature_changes = {key for key in values if key in _SIGNATURE_FIELDS}
                if signature_changes:
                    video_only_fields = {"video_prompt", "video_prompt_override"}
                    if signature_changes.issubset(video_only_fields):
                        self._invalidate_media_for_shots(
                            connection, {shot_id}, video_only=True
                        )
                    else:
                        self._invalidate_media_for_shots(connection, {shot_id})
                elif "director_plan" in values:
                    # 导演计划只影响视频提示词渲染，仅失效视频，不误伤关键帧。
                    self._invalidate_media_for_shots(
                        connection, {shot_id}, video_only=True
                    )
        return self.get(shot_id)

    @staticmethod
    def _temporary_number_start(connection: Any, chapter_id: str) -> int:
        row = connection.execute(
            select(
                func.max(shot.c.shot_no),
                func.max(shot.c.shot_order),
            ).where(shot.c.chapter_id == chapter_id)
        ).one()
        return max(row[0] or 0, row[1] or 0) + 1

    def _renumber(self, connection: Any, chapter_id: str, ids: list[str]) -> None:
        temporary_start = self._temporary_number_start(connection, chapter_id)
        for offset, shot_id in enumerate(ids):
            connection.execute(
                update(shot)
                .where(shot.c.id == shot_id)
                .values(
                    shot_no=temporary_start + offset,
                    shot_order=temporary_start + offset,
                )
            )
        for index, shot_id in enumerate(ids, start=1):
            connection.execute(
                update(shot)
                .where(shot.c.id == shot_id)
                .values(shot_no=index, shot_order=index, updated_at=utc_now())
            )

    @staticmethod
    def _related_media_ids(
        connection: Any,
        shot_ids: set[str],
    ) -> tuple[set[str], set[str]]:
        keyframe_ids = set(
            connection.execute(
                select(keyframe_version.c.id).where(keyframe_version.c.shot_id.in_(shot_ids))
            ).scalars()
        )
        video_ids = set(
            connection.execute(
                select(video_version.c.id).where(video_version.c.shot_id.in_(shot_ids))
            ).scalars()
        )
        return keyframe_ids, video_ids

    @classmethod
    def _invalidate_media_for_shots(
        cls,
        connection: Any,
        shot_ids: set[str],
        *,
        video_only: bool = False,
    ) -> None:
        """分镜语义变化后阻止旧媒体继续成为当前结果或完成激活。

        video_only=True 时只失效视频（如导演计划只影响视频提示词渲染）。
        """
        if not shot_ids:
            return
        keyframe_ids, video_ids = cls._related_media_ids(connection, shot_ids)
        media_ids = video_ids if video_only else keyframe_ids | video_ids
        now = utc_now()
        if media_ids:
            connection.execute(
                update(job)
                .where(
                    job.c.target_id.in_(media_ids),
                    job.c.workflow_run_id.is_not(None),
                    job.c.status.in_(_ACTIVE_JOB_STATUSES),
                )
                .values(
                    status="cancelled",
                    message="关联分镜已变更，任务已取消",
                    finished_at=now,
                    updated_at=now,
                )
            )

        # 动态 run (5a-image-prompts 阶段) 产出的媒体由 media_queue_service 写入
        # provenance["workflow_run_id"]。shot 内容变更时只应让 legacy 媒体失效，
        # 否则会误伤 6-delivery 依赖的 dynamic 关键帧。
        def _legacy_only_where(table):
            prov_str = cast(table.c.provenance_json, String)
            return and_(
                table.c.is_current.is_(True),
                or_(
                    table.c.provenance_json.is_(None),
                    ~prov_str.contains('"workflow_run_id"'),
                ),
            )

        if not video_only:
            connection.execute(
                update(keyframe_version)
                .where(
                    keyframe_version.c.shot_id.in_(shot_ids),
                    _legacy_only_where(keyframe_version),
                )
                .values(
                    is_current=False,
                    status="failed",
                    error="分镜内容已变更，关键帧已失效",
                )
            )
        connection.execute(
            update(video_version)
            .where(
                video_version.c.shot_id.in_(shot_ids),
                _legacy_only_where(video_version),
            )
            .values(
                is_current=False,
                status="failed",
                error="分镜内容已变更，视频已失效",
            )
        )

    @classmethod
    def _ensure_no_active_jobs(
        cls,
        connection: Any,
        shot_ids: set[str],
    ) -> tuple[set[str], set[str]]:
        keyframe_ids, video_ids = cls._related_media_ids(connection, shot_ids)
        active_job = connection.execute(
            select(job.c.id).where(
                job.c.status.in_(_ACTIVE_JOB_STATUSES),
                (
                    (job.c.target_type == "shot") & job.c.target_id.in_(shot_ids)
                    | (job.c.target_type == "keyframe") & job.c.target_id.in_(keyframe_ids)
                    | (job.c.target_type == "video") & job.c.target_id.in_(video_ids)
                ),
            )
        ).first()
        if active_job:
            raise conflict("分镜仍有进行中的任务，不能删除、拆分或合并")
        return keyframe_ids, video_ids

    @classmethod
    def _cancel_active_jobs(
        cls,
        connection: Any,
        shot_ids: set[str],
    ) -> tuple[set[str], set[str]]:
        """删除分镜时取消其进行中的任务，避免用户被“进行中”拦截。"""
        keyframe_ids, video_ids = cls._related_media_ids(connection, shot_ids)
        now = utc_now()
        connection.execute(
            update(job)
            .where(
                job.c.status.in_(_ACTIVE_JOB_STATUSES),
                (
                    (job.c.target_type == "shot") & job.c.target_id.in_(shot_ids)
                    | (job.c.target_type == "keyframe") & job.c.target_id.in_(keyframe_ids)
                    | (job.c.target_type == "video") & job.c.target_id.in_(video_ids)
                ),
            )
            .values(
                status="cancelled",
                message="关联分镜已删除，任务已取消",
                finished_at=now,
                updated_at=now,
            )
        )
        return keyframe_ids, video_ids

    @classmethod
    def _remove_previous_keyframe_bindings(
        cls,
        connection: Any,
        *,
        project_id: str,
        keyframe_ids: set[str],
    ) -> None:
        if not keyframe_ids:
            return
        rows = connection.execute(select(shot).where(shot.c.project_id == project_id)).all()
        for row in rows:
            decoded = cls._decode(dict(row._mapping))
            bindings = decoded["reference_bindings"]
            remaining = [
                binding
                for binding in bindings
                if not (
                    isinstance(binding, dict)
                    and binding.get("role") == "previous_keyframe"
                    and binding.get("keyframe_id") in keyframe_ids
                )
            ]
            if remaining != bindings:
                connection.execute(
                    update(shot)
                    .where(shot.c.id == row.id)
                    .values(
                        reference_bindings_json=json_dumps(remaining),
                        own_signature=shot_signature(
                            {
                                key: (
                                    remaining if key == "reference_bindings" else decoded.get(key)
                                )
                                for key in _SIGNATURE_FIELDS
                            }
                        ),
                        revision=decoded["revision"] + 1,
                        updated_at=utc_now(),
                    )
                )

    def delete(self, shot_id: str) -> None:
        current = self.get(shot_id)
        with self.database.engine.begin() as connection:
            keyframe_ids, _ = self._cancel_active_jobs(connection, {shot_id})
            media_paths = self._media_paths(connection, [shot_id])
            self._remove_previous_keyframe_bindings(
                connection,
                project_id=current["project_id"],
                keyframe_ids=keyframe_ids,
            )
            connection.execute(delete(shot).where(shot.c.id == shot_id))
            remaining = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == current["chapter_id"])
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            self._renumber(connection, current["chapter_id"], remaining)
        # 文件删除失败只记录日志继续清理，不让单个失败中断后续删除或导致 500
        failed_paths: list[str] = []
        for path in media_paths:
            try:
                file_service.delete_file(current["project_id"], path)
            except (FileServiceError, OSError) as exc:
                logger.warning("删除分镜媒体文件失败：%s（%s）", path, exc)
                failed_paths.append(path)
        if failed_paths:
            logger.warning(
                "分镜删除完成，但有 %d 个媒体文件删除失败：%s",
                len(failed_paths),
                failed_paths,
            )

    @staticmethod
    def _media_paths(connection: Any, shot_ids: list[str]) -> list[str]:
        if not shot_ids:
            return []
        paths: list[str] = []
        # 配音文件随分镜删除一并清理（分镜行 CASCADE 之前收集）
        for table in (keyframe_version, video_version, shot_audio):
            paths.extend(
                connection.execute(
                    select(table.c.file_path).where(
                        table.c.shot_id.in_(shot_ids),
                        table.c.file_path.is_not(None),
                    )
                ).scalars()
            )
            if table is video_version:
                paths.extend(
                    connection.execute(
                        select(table.c.end_frame_path).where(
                            table.c.shot_id.in_(shot_ids),
                            table.c.end_frame_path.is_not(None),
                        )
                    ).scalars()
                )
        return paths

    def reorder(self, chapter_id: str, ids: list[str]) -> list[dict[str, Any]]:
        self._chapter(chapter_id)
        with self.database.engine.begin() as connection:
            actual = list(
                connection.execute(
                    select(shot.c.id).where(shot.c.chapter_id == chapter_id)
                ).scalars()
            )
            if len(ids) != len(actual) or set(ids) != set(actual):
                raise bad_request("ids 必须包含当前章节的全部分镜且不能包含其他分镜")
            self._renumber(connection, chapter_id, ids)
        return self.list(chapter_id)

    @staticmethod
    def _split_action(action: str) -> tuple[str, str]:
        parts = [part.strip() for part in re.split(r"(?<=[，。；;])", action) if part.strip()]
        if len(parts) >= 2:
            middle = max(1, len(parts) // 2)
            return "".join(parts[:middle]), "".join(parts[middle:])
        return f"{action}（起始阶段）", f"{action}（完成阶段）"

    def split(self, shot_id: str, parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        current = self.get(shot_id)
        with self.database.engine.begin() as connection:
            self._ensure_no_active_jobs(connection, {shot_id})
        if not parts:
            current_duration = float(current["duration_sec"])
            self._validate_duration(current_duration)
            if current_duration < MIN_SHOT_DURATION_SEC * 2:
                raise bad_request("分镜时长不足以拆分为两个不低于5秒的分镜")
            first_action, second_action = self._split_action(current["action"])
            first_duration = current_duration / 2
            parts = [
                {
                    "action": first_action,
                    "start_state": current["start_state"],
                    "end_state": "主要动作的中间状态",
                    "duration_sec": first_duration,
                },
                {
                    "action": second_action,
                    "start_state": "承接上一镜结束状态",
                    "end_state": current["end_state"],
                    "duration_sec": current_duration - first_duration,
                    "transition_from_prev": "continuous",
                },
            ]
        normalized_parts: list[dict[str, Any]] = []
        for index, part in enumerate(parts):
            duration = part.get("duration_sec")
            if duration is None:
                duration = current["duration_sec"]
            self._validate_duration(duration)
            dialogue = part.get("dialogue")
            if dialogue is None:
                dialogue = current["dialogue"] if index == 0 else []
            normalized = {
                **part,
                "duration_sec": duration,
                "dialogue": dialogue,
            }
            self._validate_dialogue_duration(
                dialogue,
                duration,
                normalized.get("action", current.get("action", "")),
            )
            normalized_parts.append(normalized)
        parts = normalized_parts
        parts = [
            {
                **part,
                "image_prompt_override": "",
                "video_prompt_override": "",
            }
            for part in parts
        ]
        # 拆分后的后半镜默认与前半镜连续承接；用户可在编辑中再调整
        parts = [
            {
                **part,
                **(
                    {"transition_from_prev": "continuous"}
                    if index > 0 and "transition_from_prev" not in part
                    else {}
                ),
            }
            for index, part in enumerate(parts)
        ]
        # 将原镜更新与后续新镜插入、重排合并在同一原子事务中，并增加乐观锁校验
        created_ids = [shot_id]
        with self.database.engine.begin() as connection:
            # 1. 更新原分镜（前半段）
            first_changes = dict(parts[0])
            first_semantic = {
                key: first_changes.get(key, current.get(key)) for key in _SIGNATURE_FIELDS
            }
            db_changes: dict[str, Any] = {
                "source_signature": current["source_signature"],
                "own_signature": self._signature(first_semantic),
                "revision": current["revision"] + 1,
                "updated_at": utc_now(),
                "status": "ready",
            }
            for key, val in first_changes.items():
                col = _JSON_FIELDS.get(key, key)
                if col in shot.c:
                    db_changes[col] = json_dumps(val) if col.endswith("_json") else val
            upd_res = connection.execute(
                update(shot)
                .where(shot.c.id == shot_id, shot.c.revision == current["revision"])
                .values(**db_changes)
            )
            if upd_res.rowcount != 1:
                raise conflict("分镜已被其他请求修改，拆分已取消")
            self._invalidate_media_for_shots(connection, {shot_id})

            # 2. 依次插入后续分镜
            ordered = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == current["chapter_id"])
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            insert_idx = ordered.index(shot_id) + 1
            now = utc_now()
            for part in parts[1:]:
                new_id_value = new_id("shot")
                ordered.insert(insert_idx, new_id_value)
                insert_idx += 1
                created_ids.append(new_id_value)
                p_semantic = {
                    key: part.get(
                        key,
                        "scene_change" if key == "transition_from_prev" else current.get(key),
                    )
                    for key in _SIGNATURE_FIELDS
                }
                record = {
                    "id": new_id_value,
                    "project_id": current["project_id"],
                    "chapter_id": current["chapter_id"],
                    "shot_no": 100000 + len(ordered),
                    "shot_order": 100000 + len(ordered),
                    "source_signature": current["source_signature"],
                    "own_signature": self._signature(p_semantic),
                    "revision": 1,
                    "created_at": now,
                    "updated_at": now,
                    "status": "ready",
                }
                for key in _SIGNATURE_FIELDS:
                    col = _JSON_FIELDS.get(key, key)
                    if col in shot.c:
                        val = p_semantic.get(key)
                        record[col] = json_dumps(val or []) if col.endswith("_json") else val
                connection.execute(insert(shot).values(**record))
            self._renumber(connection, current["chapter_id"], ordered)
        return [self.get(item) for item in created_ids]

    def _copy_with_overrides(
        self,
        current: dict[str, Any],
        after_shot_id: str,
        overrides: dict[str, Any],
    ) -> dict[str, Any]:
        project_id = current["project_id"]
        chapter_id = current["chapter_id"]
        duration = overrides.get("duration_sec")
        if duration is None:
            duration = current.get("duration_sec")
        self._validate_duration(duration)
        overrides = {**overrides, "duration_sec": duration}
        self._validate_dialogue_duration(
            overrides.get("dialogue", current.get("dialogue", [])),
            duration,
            overrides.get("action", current.get("action", "")),
        )
        with self.database.engine.begin() as connection:
            ordered = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == chapter_id)
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            try:
                index = ordered.index(after_shot_id) + 1
            except ValueError as exc:
                raise bad_request("插入位置不属于当前章节") from exc
            new_id_value = new_id("shot")
            ordered.insert(index, new_id_value)
            semantic = {
                key: overrides.get(
                    key,
                    "scene_change" if key == "transition_from_prev" else current.get(key),
                )
                for key in _SIGNATURE_FIELDS
            }
            now = utc_now()
            record = {
                "id": new_id_value,
                "project_id": project_id,
                "chapter_id": chapter_id,
                "shot_no": 100000 + len(ordered),
                "shot_order": 100000 + len(ordered),
                "source_signature": current["source_signature"],
                "own_signature": self._signature(semantic),
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            }
            for key in _SIGNATURE_FIELDS:
                column = _JSON_FIELDS.get(key, key)
                if column in shot.c:
                    value = semantic.get(key)
                    record[column] = json_dumps(value or []) if column.endswith("_json") else value
            connection.execute(insert(shot).values(**record))
            self._renumber(connection, chapter_id, ordered)
        return self.get(new_id_value)

    def copy(self, shot_id: str, after_shot_id: str | None = None) -> dict[str, Any]:
        current = self.get(shot_id)
        return self._copy_with_overrides(current, after_shot_id or shot_id, {})

    def merge(self, target_id: str, source_ids: list[str]) -> dict[str, Any]:
        source_ids = [item for item in source_ids if item != target_id]
        if not source_ids:
            return self.get(target_id)
        target = self.get(target_id)
        records = [target, *(self.get(item) for item in source_ids)]
        if any(item["chapter_id"] != target["chapter_id"] for item in records):
            raise bad_request("只能合并同一章节的分镜")
        affected_ids = {item["id"] for item in records}
        records.sort(key=lambda item: item["shot_order"])
        merged = {
            "start_state": records[0]["start_state"],
            "action": "\n".join(item["action"] for item in records if item["action"]),
            "dialogue": [dialogue for item in records for dialogue in item["dialogue"]],
            "narration": "\n".join(item["narration"] for item in records if item["narration"]),
            "duration_sec": sum(item["duration_sec"] for item in records),
            "end_state": records[-1]["end_state"],
            "next_hook": records[-1]["next_hook"],
            "frame_description": "\n".join(
                item["frame_description"] for item in records if item["frame_description"]
            ),
            "image_prompt_override": "",
            "video_prompt_override": "",
            "status": "ready",
        }
        self._validate_duration(merged["duration_sec"])
        self._validate_dialogue_duration(
            merged["dialogue"],
            merged["duration_sec"],
            merged["action"],
        )
        semantic = {key: merged.get(key, target.get(key)) for key in _SIGNATURE_FIELDS}
        changes: dict[str, Any] = {}
        for key, value in merged.items():
            column = _JSON_FIELDS.get(key, key)
            changes[column] = json_dumps(value) if column.endswith("_json") else value
        changes.update(
            own_signature=self._signature(semantic),
            revision=target["revision"] + 1,
            updated_at=utc_now(),
        )
        with self.database.engine.begin() as connection:
            self._ensure_no_active_jobs(connection, affected_ids)
            source_keyframe_ids, _ = self._related_media_ids(connection, set(source_ids))
            media_paths = self._media_paths(connection, source_ids)
            self._invalidate_media_for_shots(connection, affected_ids)
            res = connection.execute(
                update(shot)
                .where(shot.c.id == target_id, shot.c.revision == target["revision"])
                .values(**changes)
            )
            if res.rowcount != 1:
                raise conflict("目标分镜已被并发修改，请刷新后重试")
            self._remove_previous_keyframe_bindings(
                connection,
                project_id=target["project_id"],
                keyframe_ids=source_keyframe_ids,
            )
            connection.execute(delete(shot).where(shot.c.id.in_(source_ids)))
            remaining = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == target["chapter_id"])
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            self._renumber(connection, target["chapter_id"], remaining)
        # 事务已提交，文件清理失败只记日志，不让 500 掩盖已完成的合并
        for path in media_paths:
            try:
                file_service.delete_file(target["project_id"], path)
            except (FileServiceError, OSError) as exc:
                logger.warning("合并分镜后删除媒体文件失败：%s（%s）", path, exc)
        return self.get(target_id)

    def merge_many(self, chapter_id: str, ids: list[str]) -> dict[str, Any]:
        if len(ids) < 2:
            raise bad_request("至少选择两个分镜")
        target = self.get(ids[0])
        if target["chapter_id"] != chapter_id:
            raise bad_request("分镜不属于当前章节")
        return self.merge(ids[0], ids[1:])

    def _extraction_snapshot(
        self, chapter_id: str, options: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """记录提取范围的内容版本和顺序，覆盖保存前必须与此快照一致。"""
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(shot.c.id, shot.c.revision, shot.c.shot_order, shot.c.source_ref)
                .where(shot.c.chapter_id == chapter_id)
                .order_by(shot.c.shot_order)
            ).all()
        scene_no = options.get("scene_no") if options.get("scope") == "scene" else None
        return [
            {"id": row.id, "revision": row.revision, "shot_order": row.shot_order}
            for row in rows
            if scene_no is None or row.source_ref.startswith(f"scene:{scene_no}|")
        ]

    def queue_extract(self, chapter_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        project_id = current_chapter["project_id"]
        current_project = self._project(project_id)
        source_type = "screenplay"
        asset_service = AssetService(self.database, self.jobs)
        current_screenplay = asset_service._confirmed_screenplay(chapter_id)
        expected_source_sig = str(current_screenplay["own_signature"])
        audit = asset_service.audit_screenplay_assets(
            chapter_id,
            scene_no=options.get("scene_no") if options.get("scope") == "scene" else None,
        )
        if not audit["complete"]:
            detail = "；".join(
                [
                    *audit["ambiguous"],
                    *audit["family_issues"],
                    *[
                        f"缺少 {item['asset_type']}「{item['suggested_name']}」"
                        for item in audit["missing_assets"]
                    ],
                ]
            )
            raise conflict(f"素材覆盖审计未通过：{detail}。请先重新提取或修正素材")
        # 视觉空间子串提示可能来自照片/回忆，仅记录供人工复核；真正的跨空间动作
        # 已在剧本确认阶段由结构门禁阻断。
        for message in audit["warnings"]:
            logger.warning("分镜提取素材审计提示：%s", message)
        return self.jobs.create(
            project_id=project_id,
            chapter_id=chapter_id,
            job_type="extract_shots",
            target_type="chapter",
            target_id=chapter_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data={
                "source_type": source_type,
                "scope": options.get("scope", "all"),
                "scene_no": options.get("scene_no"),
                "params": options.get("params", {}),
                "expected_source_signature": expected_source_sig,
                "expected_shots": self._extraction_snapshot(chapter_id, options),
            },
        )

    def queue_prompt(
        self,
        shot_id: str,
        prompt_type: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        current = self.get(shot_id)
        current_project = self._project(current["project_id"])
        job_type = (
            "generate_shot_image_prompt" if prompt_type == "image" else "generate_shot_video_prompt"
        )
        return self.jobs.create(
            project_id=current["project_id"],
            chapter_id=current["chapter_id"],
            job_type=job_type,
            target_type="shot",
            target_id=shot_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data=self._prompt_job_input(
                current,
                prompt_type,
                options.get("params", {}),
            ),
        )

    def queue_director_plan(
        self,
        shot_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        current = self.get(shot_id)
        current_project = self._project(current["project_id"])
        return self.jobs.create(
            project_id=current["project_id"],
            chapter_id=current["chapter_id"],
            job_type="generate_shot_director_plan",
            target_type="shot",
            target_id=shot_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data={
                "expected_revision": current["revision"],
                "params": options.get("params", {}),
            },
        )

    def queue_director_plan_batch(
        self,
        chapter_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        project_id = current_chapter["project_id"]
        current_project = self._project(project_id)
        statement = select(shot).where(shot.c.chapter_id == chapter_id)
        if options.get("ids"):
            statement = statement.where(shot.c.id.in_(options["ids"]))
        with self.database.engine.connect() as connection:
            records = [
                self._decode(dict(row._mapping)) for row in connection.execute(statement)
            ]
        if not records:
            raise bad_request("没有可生成导演设计的分镜")
        items = [
            {
                "project_id": project_id,
                "chapter_id": chapter_id,
                "job_type": "generate_shot_director_plan",
                "target_type": "shot",
                "target_id": record["id"],
                "provider_kind": "text",
                "provider_id": options.get("provider_id")
                or current_project["default_text_provider_id"],
                "input_data": {
                    "expected_revision": record["revision"],
                    "params": options.get("params", {}),
                },
            }
            for record in records
        ]
        return self.jobs.create_batch(items)

    def queue_prompt_batch(self, chapter_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        project_id = current_chapter["project_id"]
        current_project = self._project(project_id)
        statement = select(shot).where(shot.c.chapter_id == chapter_id)
        if options.get("ids"):
            statement = statement.where(shot.c.id.in_(options["ids"]))
        with self.database.engine.connect() as connection:
            records = [self._decode(dict(row._mapping)) for row in connection.execute(statement)]
        items = []
        for record in records:
            for prompt_type in options["prompt_types"]:
                if options.get("only_missing") and (
                    str(record[f"{prompt_type}_prompt_override"] or "").strip()
                    or str(record[f"{prompt_type}_prompt"] or "").strip()
                ):
                    continue
                items.append(
                    {
                        "project_id": project_id,
                        "chapter_id": chapter_id,
                        "job_type": f"generate_shot_{prompt_type}_prompt",
                        "target_type": "shot",
                        "target_id": record["id"],
                        "provider_kind": "text",
                        "provider_id": options.get("provider_id")
                        or current_project["default_text_provider_id"],
                        "input_data": self._prompt_job_input(
                            record,
                            prompt_type,
                            options.get("params", {}),
                        ),
                    }
                )
        return self.jobs.create_batch(items)

    async def handle_extract(self, job: dict[str, Any]) -> dict[str, Any]:
        """整章/单场分镜提取入口。

        工作流：单轮生成分镜 → 汇总 missing_assets → 自动补建素材 →
        重新生成 → 保存。剧情完整性优先：缺素材时补素材重试，而不是
        强制绑定近似素材或删改剧情。
        """
        current_chapter = self._chapter(job["chapter_id"])
        current_project = self._project(current_chapter["project_id"])
        input_data = (
            job["input_data"]
            if isinstance(job.get("input_data"), dict)
            else json_loads(job.get("input_json"), {})
        )
        source_type = "screenplay"
        if input_data.get("expected_shots") is None:
            # 兼容旧队列记录：至少保护任务启动后到模型返回期间的人工编辑。
            input_data["expected_shots"] = self._extraction_snapshot(
                current_chapter["id"], input_data
            )
        elif input_data["expected_shots"] != self._extraction_snapshot(
            current_chapter["id"], input_data
        ):
            raise conflict("分镜在提取排队期间已被修改，已保留当前分镜；请重新提取")
        expected_source_signature = str(
            input_data.get("expected_source_signature") or ""
        )
        if job.get("id") and not expected_source_signature:
            raise conflict("旧分镜提取任务缺少确认剧本版本，请重新确认剧本并重新提取")
        if expected_source_signature:
            current_screenplay = AssetService(
                self.database,
                self.jobs,
            )._confirmed_screenplay(current_chapter["id"])
            if current_screenplay["own_signature"] != expected_source_signature:
                raise conflict(
                    "剧本已在分镜任务排队后变化，请基于最新确认剧本重新提取分镜"
                )
        with self.database.engine.connect() as connection:
            content_raw = connection.execute(
                select(screenplay.c.content_json).where(
                    screenplay.c.chapter_id == current_chapter["id"]
                )
            ).scalar()
        if not content_raw:
            raise conflict("当前章节还没有可用剧本")
        screenplay_content = json_loads(content_raw, {})
        scenes = (
            screenplay_content.get("scenes")
            if isinstance(screenplay_content, dict)
            else None
        )
        try:
            self._raise_if_job_cancelled(job.get("id"))
            all_shots, round_warnings = await self._extract_shots_payload(
                job=job,
                current_project=current_project,
                source_type=source_type,
                input_data=input_data,
                screenplay_content=screenplay_content,
                scenes=scenes,
                content_raw=content_raw,
            )
            asset_lookup = self._asset_lookup(current_project["id"])
            missing_assets = self._collect_missing_assets(all_shots, asset_lookup)
            missing_assets.extend(
                item
                for item in self._collect_unresolved_assets(
                    all_shots,
                    current_project["id"],
                )
                if (item["asset_type"], item["suggested_name"])
                not in {
                    (existing["asset_type"], existing["suggested_name"])
                    for existing in missing_assets
                }
            )
            all_warnings: list[dict[str, Any]] = [*round_warnings]
            for _round in range(_MAX_MISSING_REFILL_ROUNDS):
                if not missing_assets:
                    break
                detail = "、".join(
                    f"{item['asset_type']}「{item['suggested_name']}」"
                    for item in missing_assets
                )
                all_warnings.append({
                    "scene_no": 0,
                    "message": (
                        f"检测到素材缺失（{detail}），已自动补建素材并重新校验绑定；"
                        "未强行绑定近似素材，剧情完整性优先。"
                    ),
                })
                self._raise_if_job_cancelled(job.get("id"))
                await self._refill_missing_assets(
                    current_chapter["id"],
                    job.get("provider_id"),
                    missing_assets,
                    expected_screenplay_signature=expected_source_signature,
                )
                self._raise_if_job_cancelled(job.get("id"))
                # 镜头事实和复核结果没有改变；按最新目录重新校验、绑定，不重发生成请求。
                # 补建后素材目录已变化，重新构建 lookup 再判定缺失
                asset_lookup = self._asset_lookup(current_project["id"])
                unresolved_scenes = {
                    int(current.get("scene_no") or 0) for current in all_shots
                    if not self._resolve_scene_asset_id(
                        asset_lookup["scene"], str(current.get("scene_name") or ""),
                    )
                    and str(current.get("scene_asset_id") or "") not in asset_lookup["scene"]["ids"]
                }
                if unresolved_scenes:
                    # 兼容旧场次名与实体场景名不同的记录，只重提仍无法绑定的场次。
                    checkpoints = input_data.get("_scene_checkpoints", {})
                    for scene_no in unresolved_scenes:
                        checkpoints.pop(str(scene_no), None)
                    all_shots, round_warnings = await self._extract_shots_payload(
                        job=job, current_project=current_project, source_type=source_type,
                        input_data=input_data, screenplay_content=screenplay_content,
                        scenes=scenes, content_raw=content_raw,
                    )
                    all_warnings.extend(round_warnings)
                missing_assets = self._collect_missing_assets(all_shots, asset_lookup)
                missing_assets.extend(
                    item
                    for item in self._collect_unresolved_assets(
                        all_shots,
                        current_project["id"],
                    )
                    if (item["asset_type"], item["suggested_name"])
                    not in {
                        (existing["asset_type"], existing["suggested_name"])
                        for existing in missing_assets
                    }
                )
            if missing_assets:
                # 自动补素材已重试多轮仍无法覆盖：明确报缺失清单，禁止把缺素材的分镜
                # 静默保存（既不强行绑定近似素材，也不得删改剧情）。
                detail = "、".join(
                    f"{item['asset_type']}「{item['suggested_name']}」"
                    for item in missing_assets
                )
                raise bad_request(
                    f"分镜素材缺失：{detail}。已自动尝试补建素材仍无法覆盖，"
                    "请先补齐对应素材后重新提取分镜，或在分镜中修正素材绑定。"
                )
            self._raise_if_job_cancelled(job.get("id"))
            if not all_shots:
                raise conflict("分镜提取结果为空，已保留现有分镜，未做覆盖删除")
            return self._save_extracted(
                current_chapter,
                source_type,
                input_data,
                all_shots,
                all_warnings,
                job_id=job.get("id"),
            )
        except _ShotExtractionCancelled:
            return {
                "status": "cancelled",
                "shot_ids": [],
                "count": 0,
                "warnings": [],
            }

    async def _refill_missing_assets(
        self,
        chapter_id: str,
        provider_id: str | None,
        missing_assets: list[dict[str, Any]],
        *,
        expected_screenplay_signature: str = "",
    ) -> None:
        """调用素材补全流程，把缺失素材写入 asset 表（供下一轮分镜提取使用）。"""
        await AssetService(self.database, self.jobs).complete_missing(
            chapter_id,
            missing_assets,
            provider_id=provider_id,
            expected_screenplay_signature=expected_screenplay_signature,
        )

    def _collect_missing_assets(
        self,
        shots: list[dict[str, Any]],
        asset_lookup: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """汇总整批分镜报告的缺失素材，按（类型+建议名）去重。

        返回项的 asset_type / suggested_name / suggested_aliases 供补素材流程使用。
        """
        seen: set[tuple[str, str]] = set()
        result: list[dict[str, Any]] = []
        # 循环变量不能叫 shot：会遮蔽模块顶部导入的 shot 表对象（ruff F402）
        for shot_data in shots:
            for item in shot_data.get("missing_assets", []) or []:
                if not isinstance(item, dict):
                    continue
                asset_type = str(item.get("asset_type") or "")
                name = str(item.get("suggested_name") or "").strip()
                if asset_type not in {"scene", "character", "prop"} or not name:
                    continue
                if asset_type == "scene":
                    resolved = self._resolve_scene_asset_id(asset_lookup["scene"], name)
                else:
                    resolved = self._resolve_asset_name(asset_lookup[asset_type], name)
                if resolved:
                    # 该名称其实已能解析到现有素材（如「公司走廊（尽头落地窗）」→「公司走廊」），
                    # 不属于缺失，不触发补建，避免死循环；但禁止用子串包含误判真正缺失的场景
                    continue
                key = (asset_type, name)
                if key in seen:
                    continue
                seen.add(key)
                result.append(
                    {
                        "asset_type": asset_type,
                        "reason": str(item.get("reason") or ""),
                        "source_ref": str(item.get("source_ref") or ""),
                        "suggested_name": name,
                        "suggested_aliases": item.get("suggested_aliases", [])
                        if isinstance(item.get("suggested_aliases"), list)
                        else [],
                    }
                )
        return result

    def _collect_unresolved_assets(
        self,
        shots: list[dict[str, Any]],
        project_id: str,
    ) -> list[dict[str, Any]]:
        """复核模型提供的素材 ID：只有「提供了 ID 却解析不到」才进入补素材流程。

        纯名字未匹配不再触发自动补建：律师/前台这类一次性角色、不在素材库的小道具
        如果被当作缺失素材补建，只会产出垃圾素材；它们改由保存阶段降级为警告。
        名字未匹配且没有提供 ID 的场景缺素材仍由 `_save_extracted` 硬报错（视频生成必需）。
        """
        lookup = self._asset_lookup(project_id)
        seen: set[tuple[str, str]] = set()
        result: list[dict[str, Any]] = []
        for shot_data in shots:
            source_ref = str(shot_data.get("source_ref") or "")
            candidates: list[tuple[str, str, str]] = []
            scene_id = str(shot_data.get("scene_asset_id") or "").strip()
            if scene_id:
                scene_name = str(shot_data.get("scene_name") or "").strip()
                candidates.append(("scene", scene_id, scene_name))
            character_names = [
                str(name or "").strip()
                for name in (shot_data.get("character_names") or [])
            ]
            for index, provided in enumerate(shot_data.get("character_asset_ids") or []):
                provided_id = str(provided or "").strip()
                if not provided_id:
                    continue
                name = character_names[index] if index < len(character_names) else ""
                candidates.append(("character", provided_id, name))
            prop_names = [
                str(name or "").strip() for name in (shot_data.get("prop_names") or [])
            ]
            for index, provided in enumerate(shot_data.get("prop_asset_ids") or []):
                provided_id = str(provided or "").strip()
                if not provided_id:
                    continue
                name = prop_names[index] if index < len(prop_names) else ""
                candidates.append(("prop", provided_id, name))
            for asset_type, provided_id, name in candidates:
                # 名字能解析时保存阶段会按名字绑定，ID 只是展示字段，不算缺失。
                if name and self._resolve_asset_name(lookup[asset_type], name):
                    continue
                repaired = self._repair_near_miss_asset_id(lookup[asset_type], provided_id)
                if repaired in lookup[asset_type]["ids"]:
                    continue
                # 若素材库中已经存在同名或近似素材，不视为未解析素材
                if name and self._resolve_asset_name_fuzzy(lookup[asset_type], name):
                    continue
                suggested_name = name or provided_id
                key = (asset_type, suggested_name)
                if key in seen:
                    continue
                seen.add(key)
                result.append(
                    {
                        "asset_type": asset_type,
                        "reason": "分镜提供了素材 ID，但该 ID 在素材库中无法解析",
                        "source_ref": source_ref,
                        "suggested_name": suggested_name,
                        "suggested_aliases": [],
                    }
                )
        return result

    @classmethod
    def _scene_relevant_assets(
        cls,
        scene: dict[str, Any],
        asset_catalog: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """按场次剪枝素材库：仅注入该场次实际涉及的角色、场景与道具，大幅降低输入 Token。"""
        if not isinstance(scene, dict):
            return asset_catalog
        scene_name = str(scene.get("scene_name") or "").strip()
        scene_characters = {
            str(c).strip().casefold()
            for c in scene.get("characters") or []
            if str(c).strip()
        }
        for d in scene.get("dialogue") or []:
            if isinstance(d, dict) and d.get("speaker"):
                sp = str(d["speaker"]).strip().casefold()
                if sp:
                    scene_characters.add(sp)
        scene_props = {
            str(p).strip().casefold()
            for p in scene.get("props") or []
            if str(p).strip()
        }
        # 剧本 props 会被通用词库清洗（如「马克杯」被剔除），只按 props 剪枝会让
        # 已建档的道具素材整场不可见，模型就永远不会引用它。补充按本场叙事正文
        # 命中：正文里出现了该道具的名称/别名，就把素材注入目录供模型选择。
        scene_narrative = normalize_label(
            " ".join(
                str(scene.get(field) or "")
                for field in ("action", "start_state", "objective", "transition_to_next")
            )
        )

        relevant: list[dict[str, Any]] = []
        for item in asset_catalog:
            atype = item.get("asset_type")
            name = str(item.get("name") or "").strip()
            name_cf = name.casefold()
            raw_aliases = [
                str(a).strip()
                for a in item.get("aliases") or []
                if str(a).strip()
            ]
            aliases = [alias.casefold() for alias in raw_aliases]
            all_names = {name_cf, *aliases}
            # 场景匹配复用素材审计同源的绑定口径，需传入原始大小写名称
            raw_names = [name, *raw_aliases]

            if atype == "scene":
                if any(
                    scene_bracket_equivalent(scene_name, n)
                    for n in raw_names
                ):
                    relevant.append(item)
            elif atype == "character":
                if any(
                    n in scene_characters or any(sc in n for sc in scene_characters)
                    for n in all_names
                ):
                    relevant.append(item)
            elif atype == "prop":
                if any(
                    n in scene_props or any(sp in n for sp in scene_props)
                    for n in all_names
                ) or (
                    # 正文命中是兜底通道，只放行已建档的核心道具：提取产出的物品素材
                    # 按 schema 恒为 core（PropAssetOutput.validate_prop_importance），
                    # 这样既救回被清洗掉的关键信物，又不会把误建的日常杂物喂给模型。
                    item.get("importance") == "core"
                    and any(
                        len(label) >= 2 and label in scene_narrative
                        for label in (normalize_label(n) for n in raw_names)
                    )
                ):
                    relevant.append(item)

        # 保底机制：若某类资产未匹配到任何项（例如新场景或新角色），回退全量该类型
        if not any(item["asset_type"] == "scene" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "scene")
        if not any(item["asset_type"] == "character" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "character")
        if scene_props and not any(item["asset_type"] == "prop" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "prop")

        return relevant

    async def _generate_scene_shots(
        self,
        provider: Any,
        params: dict[str, Any],
        scene: dict[str, Any],
        scene_prompt: str,
        current_project: dict[str, Any],
        previous_generated: dict[str, Any] | None,
        job_id: str | None,
        progress: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        scene_no = int(scene.get("scene_no") or 0)
        candidate_prompt = scene_prompt
        shots: list[dict[str, Any]] = []
        chunk_warnings: list[dict[str, Any]] = []
        coverage_repairs: list[dict[str, Any]] = []
        for scene_attempt in range(_COVERAGE_REPAIR_MAX_ATTEMPTS):
            try:
                try:
                    output = await provider.generate_json(
                        system_prompt=load_prompt("shot_extract"),
                        user_prompt=candidate_prompt,
                        schema=ShotExtractionOutput,
                        params=params,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"场次 {scene_no} 分镜生成失败：{sanitize_error_message(exc)}"
                    ) from exc
                self._raise_if_job_cancelled(job_id)
                shots, _ = self._collect_extraction_result(output)
                self._restore_dialogue_refs(scene, shots)
                scene_name_repaired = False
                authoritative_scene_name = str(scene.get("scene_name") or "").strip()
                # scene_no / scene_name 都以确认剧本为准：模型只能拆镜，不能改地点。
                for shot_data in shots:
                    shot_data["scene_no"] = scene_no
                    if str(shot_data.get("scene_name") or "").strip() != authoritative_scene_name:
                        scene_name_repaired = True
                    shot_data["scene_name"] = authoritative_scene_name
                dialogue_repaired = self._synchronize_dialogue_with_source(
                    scene, shots, allow_missing=True
                )
                unsafe_splits = [
                    current
                    for current in shots
                    if ShotOutput.dialogue_char_count(current.get("dialogue", []))
                    > ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, current.get("action"))
                    and not self._can_split_dialogue_without_action(current)
                ]
                if unsafe_splits:
                    raise conflict(
                        "对白超限：含动作镜头最多容纳24字对白，纯对白镜头最多37字；"
                        "请拆分台词并保持原文逐字完整，不可逆动作只能发生一次，"
                        "不得省略实际起止状态"
                    )
                shots = self._split_dialogue_shots(shots)
                shots = self._auto_extend_dialogue_shots(shots)
                # 合并前检查实际边界，避免合并删除有矛盾的中间起止状态。
                continuity_notes = self._validate_extracted_continuity(
                    shots,
                    previous_shot=previous_generated,
                )
                shots, auto_merge_notes = self._auto_merge_dense_shots(shots, scenes=[scene])
                story_repaired = self._synchronize_scene_story_fields(scene, shots)
                self._synchronize_shot_character_names(shots)
                self._synchronize_named_asset_mentions(
                    shots, self._asset_lookup(current_project["id"])
                )
                self._synchronize_structured_coverage(scene, shots)
                coverage_repairs = self._repair_scene_action_coverage(scene, shots)
                if coverage_repairs:
                    self._synchronize_shot_character_names(shots)
                    self._synchronize_named_asset_mentions(
                        shots, self._asset_lookup(current_project["id"])
                    )
                coverage_warnings = self._validate_scene_coverage(scene, shots)
                self._validate_scene_named_assets(scene, shots, current_project["id"])
                self._validate_extracted_prompt_contract(shots)
                self._validate_extracted_dialogue_capacity(shots)
                chunk_warnings: list[dict[str, Any]] = []
                chunk_warnings.extend(
                    {"scene_no": scene_no, "message": message} for message in continuity_notes
                )
                chunk_warnings.extend(coverage_repairs)
                chunk_warnings.extend(coverage_warnings)
                chunk_warnings.extend(self._validate_scene_shot_density([scene], shots))
                chunk_warnings.extend(self._quality_warnings_for_shots(shots))
                chunk_warnings.extend(auto_merge_notes)
                self._raise_if_job_cancelled(job_id)
                if scene_name_repaired:
                    chunk_warnings.append(
                        {
                            "scene_no": scene_no,
                            "message": "模型改写了场景名，已按确认剧本场次名强制恢复",
                        }
                    )
                if dialogue_repaired:
                    chunk_warnings.append(
                        {
                            "scene_no": scene_no,
                            "message": (
                                "模型未为本场全部对白指定镜头，已按镜头顺序补充分配剧本原文对白"
                            ),
                        }
                    )
                if story_repaired:
                    chunk_warnings.append(
                        {
                            "scene_no": scene_no,
                            "message": ("模型遗漏或改写了剧本旁白/场间衔接，已按确认剧本原文恢复"),
                        }
                    )
                if not shots:
                    raise conflict(f"场次 {scene_no} 未提取到分镜，已中止整批提取，避免覆盖旧分镜")
                for shot_data in shots:
                    shot_data["source_ref"] = ",".join(shot_data.get("coverage_refs") or [])
                if scene_attempt:
                    chunk_warnings.append(
                        {
                            "scene_no": scene_no,
                            "message": "本场初次校验未通过，已按具体错误局部修正并重新校验",
                        }
                    )
                break
            except ServiceError as exc:
                coverage_error = exc.detail.startswith(
                    f"场次 {scene_no} 剧情覆盖校验失败"
                )
                max_attempts = (
                    _COVERAGE_REPAIR_MAX_ATTEMPTS if coverage_error else 2
                )
                if scene_attempt + 1 >= max_attempts:
                    raise
                coverage_repair = (
                    self._build_coverage_repair_requirements(scene, shots)
                    if coverage_error
                    else ""
                )
                candidate_prompt = (
                    scene_prompt
                    + "\n\n【本场上一候选分镜】\n"
                    + json_dumps(shots)
                    + "\n\n【必须修正的具体校验错误】\n"
                    + exc.detail
                    + (f"\n\n{coverage_repair}" if coverage_repair else "")
                    + "\n只修正本场，返回完整分镜；保留原文动作、对白和人物关系。"
                    "continuous 的 start_state 必须逐字承接上一镜 end_state，"
                    "不得改成不真实的时间跳跃逃避校验。"
                )
                progress(
                    f"正在局部修正场次 {scene_no} 的"
                    + ("剧情覆盖问题" if coverage_error else "结构问题")
                )
        return shots, chunk_warnings

    def _scene_checkpoints(self, job_record: dict[str, Any]) -> dict[str, Any]:
        if not job_record.get("id"):
            return {}
        own_result = job_record.get("result_data") or json_loads(job_record.get("result_json"), {})
        own_checkpoint = (
            own_result.get("_scene_checkpoints") if isinstance(own_result, dict) else None
        )
        if isinstance(own_checkpoint, dict) and own_checkpoint:
            return own_checkpoint
        with self.database.engine.connect() as connection:
            rows = (
                connection.execute(
                    select(job.c.result_json)
                    .where(
                        job.c.chapter_id == job_record.get("chapter_id"),
                        job.c.job_type == "extract_shots",
                        or_(
                            job.c.id == job_record["id"],
                            job.c.status.in_(("failed", "interrupted")),
                        ),
                    )
                    .order_by(job.c.created_at.desc())
                    .limit(5)
                )
                .scalars()
                .all()
            )
        for raw in rows:
            saved = json_loads(raw, {}).get("_scene_checkpoints")
            if isinstance(saved, dict) and saved:
                return saved
        return {}

    def _save_scene_checkpoints(self, job_id: str | None, checkpoints: dict[str, Any]) -> None:
        repository = getattr(self.jobs, "repository", None)
        if job_id and repository is not None:
            repository.save_checkpoint(job_id, checkpoints)

    async def _extract_shots_payload(
        self,
        *,
        job: dict[str, Any],
        current_project: dict[str, Any],
        source_type: str,
        input_data: dict[str, Any],
        screenplay_content: Any,
        scenes: Any,
        content_raw: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """读取最新素材目录，按场串行生成分镜并统一校验。"""
        asset_catalog = self._asset_catalog(current_project["id"])
        prompt_asset_catalog = [
            {
                "asset_type": item["asset_type"],
                "name": item["name"],
                "aliases": item.get("aliases", []),
                "concept": item.get("concept", ""),
                "source_refs": item.get("source_refs", []),
                "importance": item.get("importance", "normal"),
            }
            for item in asset_catalog
        ]
        if not any(item["asset_type"] == "scene" for item in asset_catalog):
            raise conflict("请先提取场景素材，再提取分镜")
        # 剧本场次名不匹配场景素材库时不再硬拦截整批提取：新绑定协议以 ID 为准，
        # 模型可对这些场次输出空 scene_asset_id 并在 missing_assets 中报告缺失
        # 场景，由补素材流程兜底，避免「为了迁就素材而删改剧情」。
        # 这里只把不匹配信息注入 user_prompt 提醒模型，防止它强行绑定近似素材。
        unmatched_note = ""
        if isinstance(scenes, list) and scenes:
            # 只提示本次提取实际会处理的场次：整章模式提示全部，
            # 单场模式只提示目标场次，避免其他场次的旧名误扰单场重试。
            if input_data.get("scope") == "scene":
                target_scene_no = input_data.get("scene_no")
                scenes_to_check = [
                    scene for scene in scenes if scene.get("scene_no") == target_scene_no
                ]
            else:
                scenes_to_check = scenes
            unmatched_scenes = self._unmatched_scene_names(
                scenes_to_check,
                self._asset_lookup(current_project["id"]),
            )
            if unmatched_scenes:
                detail = "；".join(
                    f"场次 {scene_no}「{scene_name}」" for scene_no, scene_name in unmatched_scenes
                )
                unmatched_note = (
                    "\n\n注意：以下剧本场次名无法匹配到任何场景素材："
                    f"{detail}。这些场次的镜头必须输出空的 scene_asset_id，"
                    "并在 missing_assets 中报告缺失场景（suggested_name 用剧本场次名）；"
                    "不得强行绑定近似素材，也不得因此删减剧情。"
                )
        provider, config = self.providers.resolve(kind="text", provider_id=job.get("provider_id"))
        checkpoints = input_data.setdefault("_scene_checkpoints", self._scene_checkpoints(job))

        def scene_checkpoint_key(
            scene_prompt: str,
            params: dict[str, Any],
            previous: dict[str, Any] | None,
        ) -> str:
            previous_context = (
                {
                    key: previous.get(key)
                    for key in (
                        "scene_no", "action", "dialogue", "narration", "positions",
                        "frame_description", "expressions", "transition_from_prev",
                    )
                }
                if previous
                else None
            )
            return calculate_signature(
                "visible-characters-v2",
                content_raw,
                input_data.get("expected_shots"),
                load_prompt("shot_extract"),
                load_prompt("shot_story_review"),
                current_project.get("style_prompt"),
                config.get("id"),
                config.get("model"),
                config.get("updated_at"),
                params,
                scene_prompt,
                input_data.get("scope"),
                input_data.get("scene_no"),
                batch_following,
                previous_context,
            )

        def build_scene_prompt(
            scene: dict[str, Any],
            previous_generated: dict[str, Any] | None,
            previous_scene: dict[str, Any] | None,
        ) -> str:
            scene_no = int(scene.get("scene_no") or 0)
            coverage_items = self._scene_coverage_items(scene)
            dialogue_fragments = self._scene_dialogue_fragments(scene)
            continuity_context = ""
            if previous_scene is not None:
                previous_transition = str(previous_scene.get("transition_to_next") or "").strip()
                continuity_context = (
                    "\n\n上一场衔接信息（仅供本场首镜承接，不影响本场内容）："
                    f"上一场「{previous_scene.get('scene_name') or ''}」结束时："
                    f"{previous_transition or '无明确交代'}"
                )
            if previous_generated is not None:
                continuity_context += (
                    "\n上一镜实际生成状态（优先级高于概括，必须据此承接）："
                    f"\n- end_state：{previous_generated.get('end_state') or ''}"
                    f"\n- 场景：{previous_generated.get('scene_name') or ''}"
                    f"\n- 角色：{json_dumps(previous_generated.get('character_names') or [])}"
                    f"\n- 关键物品：{json_dumps(previous_generated.get('prop_names') or [])}"
                )
            relevant_catalog = self._scene_relevant_assets(scene, prompt_asset_catalog)
            scene_payload = json_dumps({
                "title": screenplay_content.get("title", ""),
                "logline": screenplay_content.get("logline", ""),
                "scene": scene,
            })
            scene_unmatched_note = ""
            if self._unmatched_scene_names([scene], self._asset_lookup(current_project["id"])):
                scene_unmatched_note = (
                    f"\n场次 {scene_no} 的场景「{scene.get('scene_name', '')}」未建档，"
                    "请保留空 scene_asset_id 并在 missing_assets 中报告，不得绑定近似场景。"
                )
            return (
                f"来源类型：{source_type}\n"
                f"范围：本批次只提取目标场次（全章共 {len(scenes)} 场，"
                "按场分批提取，不得输出其他场次）\n"
                f"目标场次：{scene_no}\n"
                f"{self._build_shot_budget_table([scene])}\n"
                "本场剧情覆盖节拍（每项都必须由至少一个分镜的 coverage_refs 引用）：\n"
                f"{json_dumps(coverage_items)}\n"
                "对白包（每包总计不超过24字；每镜最多一个 dialogue_ref，不重抄台词）：\n"
                f"{json_dumps(dialogue_fragments)}\n"
                "本场可用素材目录（不含数据库 ID，只按名称选择）：\n"
                f"{json_dumps(relevant_catalog)}\n"
                f"{scene_unmatched_note}"
                "本场剧本事实原文（权威，只能拆镜，不能新增、改写或删减）：\n"
                f"动作：{scene.get('action', '')}\n"
                f"叙事目的：{scene.get('objective', '')}\n"
                f"场间衔接：{scene.get('transition_to_next', '')}\n"
                f"对白原文（必须逐字复制）：{json_dumps(scene.get('dialogue', []))}\n"
                f"旁白原文（只能从这里取）：{json_dumps(scene.get('narration', []))}\n"
                f"来源内容：\n{scene_payload}"
                f"{continuity_context}\n\n"
                "【连续性与动作物理时序硬红线（违反会导致复核直接驳回）】\n"
                "1. 动作先后顺序绝不可颠倒：剧本中的物理动作链"
                "（例如『把键盘往前一推，整个人塌进椅背』）"
                "拆镜时必须严格先在对应镜头发生前一个动作（先推键盘）、后发生后一个动作（后塌进椅背），严禁先后倒置。\n"
                "2. 道具全镜一致标注：画面中出现、特写或人物操作的道具"
                "（如手机、电脑等，无论素材库是否建档），"
                "必须在该镜的 prop_names 登记，不得在一镜登记而在相邻特写镜留空。\n"
            )

        all_shots: list[dict[str, Any]] = []
        all_warnings: list[dict[str, Any]] = []
        batch_predecessor: dict[str, Any] | None = None
        batch_following: dict[str, Any] | None = None
        if isinstance(scenes, list) and scenes:
            # 整章按场串行提取：既控制单次输出长度，也让下一场能承接上一场
            # 实际生成的 end_state；不得在单个 Job 内绕过 text worker 并发限制。
            if input_data.get("scope") == "scene":
                target_index = next(
                    (
                        index
                        for index, scene in enumerate(scenes)
                        if scene.get("scene_no") == input_data.get("scene_no")
                    ),
                    -1,
                )
                if target_index < 0:
                    raise not_found("剧本场次")
                scene_chunks = [scenes[target_index]]
                prev_scene = scenes[target_index - 1] if target_index > 0 else None
                # 单场重提取也有真实前镜，不能把批次首镜误当整章首镜降级。
                with self.database.engine.connect() as connection:
                    prior_rows = connection.execute(
                        select(shot)
                        .where(shot.c.chapter_id == job["chapter_id"])
                        .order_by(shot.c.shot_order.desc())
                    ).all()
                prior = next(
                    (
                        row
                        for row in prior_rows
                        if 0 < (self._scene_no(row.source_ref) or 0) < input_data["scene_no"]
                    ),
                    None,
                )
                if prior is not None:
                    batch_predecessor = self._decode(dict(prior._mapping))
                following = next(
                    (
                        row
                        for row in reversed(prior_rows)
                        if (self._scene_no(row.source_ref) or 0) > input_data["scene_no"]
                    ),
                    None,
                )
                if following is not None:
                    batch_following = self._decode(dict(following._mapping))
                input_data["reviewed_neighbors"] = {
                    item["id"]: item["revision"]
                    for item in (batch_predecessor, batch_following)
                    if item is not None
                }
            else:
                scene_chunks = scenes
                prev_scene = None
            total_scenes = len(scene_chunks)
            pending_reviews: list[dict[str, Any]] = []
            reviewed_count = 0

            def progress(message: str) -> None:
                update_progress = getattr(self.jobs, "update_progress", None)
                if update_progress is not None and job.get("id"):
                    update_progress(job["id"], reviewed_count, total_scenes, message=message)

            async def review_pending(following: dict[str, Any] | None = None) -> None:
                nonlocal reviewed_count
                if not pending_reviews:
                    return
                self._raise_if_job_cancelled(job.get("id"))
                source_scenes = [entry["scene"] for entry in pending_reviews]
                source = source_scenes[0] if len(source_scenes) == 1 else {"scenes": source_scenes}
                batch_shots = [item for entry in pending_reviews for item in entry["shots"]]
                progress(
                    "正在复核场次 " + "、".join(str(item["scene_no"]) for item in source_scenes)
                )
                try:
                    notes = await self._review_extracted_story(
                        provider,
                        config,
                        input_data.get("params", {}),
                        source,
                        batch_shots,
                        previous=pending_reviews[0]["previous"],
                        following=following,
                    )
                except ServiceError as exc:
                    if not exc.detail.startswith("分镜剧情复核未通过"):
                        raise
                    refs = {int(value) - 1 for value in re.findall(r"shot:(\d+)", exc.detail)}
                    affected = {
                        batch_shots[index]["scene_no"]
                        for index in refs
                        if 0 <= index < len(batch_shots)
                    }
                    first_affected = next(
                        (
                            index
                            for index, entry in enumerate(pending_reviews)
                            if entry["scene"]["scene_no"] in affected
                        ),
                        0,
                    )
                    prefix_shots = all_shots[: -len(batch_shots)]
                    prefix_warnings = all_warnings[: pending_reviews[0]["warning_offset"]]
                    previous = (
                        pending_reviews[first_affected - 1]["shots"][-1]
                        if first_affected
                        else pending_reviews[0]["previous"]
                    )
                    for entry in pending_reviews[first_affected:]:
                        progress(f"正在局部修正复核指出的场次 {entry['scene']['scene_no']}")
                        scene_prompt = build_scene_prompt(
                            entry["scene"], previous, entry["previous_scene"],
                        )
                        entry["prompt"] = scene_prompt
                        repair_prompt = (
                            scene_prompt
                            + "\n\n【本批剧情复核问题】\n"
                            + exc.detail
                            + "\n【本场待修正镜头】\n"
                            + json_dumps(entry["shots"])
                            + "\n【本次实际前镜，衔接以此为准】\n"
                            + json_dumps(previous or {})
                            + "\n仅修正本场的真实错误，保留全部原文动作、对白与物理因果。"
                            "屏幕文字不作为人物入画证据；屏幕特写与面部表情需要分镜表达。"
                        )
                        repaired, notes = await self._generate_scene_shots(
                            provider,
                            {**entry["params"], "reasoning_effort": "high"},
                            entry["scene"],
                            repair_prompt,
                            current_project,
                            previous,
                            job.get("id"),
                            progress,
                        )
                        entry["shots"], entry["warnings"] = repaired, notes
                        entry["previous"] = previous
                        previous = repaired[-1]
                    batch_shots = [item for entry in pending_reviews for item in entry["shots"]]
                    all_shots[:] = prefix_shots + batch_shots
                    all_warnings[:] = prefix_warnings + [
                        item for entry in pending_reviews for item in entry["warnings"]
                    ]
                    notes = await self._review_extracted_story(
                        provider,
                        config,
                        input_data.get("params", {}),
                        source,
                        batch_shots,
                        previous=pending_reviews[0]["previous"],
                        following=following,
                    )
                self._raise_if_job_cancelled(job.get("id"))
                for entry in pending_reviews:
                    entry["key"] = scene_checkpoint_key(
                        entry["prompt"], entry["params"], entry["previous"],
                    )
                all_warnings.extend(notes)
                pending_reviews[0]["warnings"].extend(notes)
                for entry in pending_reviews:
                    checkpoints[str(entry["scene"]["scene_no"])] = {
                        "key": entry["key"],
                        "shots": deepcopy(entry["shots"]),
                        "warnings": deepcopy(entry["warnings"]),
                    }
                self._save_scene_checkpoints(job.get("id"), checkpoints)
                reviewed_count = pending_reviews[-1]["index"]
                pending_reviews.clear()
                progress(f"已完成 {reviewed_count}/{total_scenes} 场的生成与复核")

            progress(f"准备提取 {total_scenes} 个场次")
            for scene_index, scene in enumerate(scene_chunks, start=1):
                self._raise_if_job_cancelled(job.get("id"))
                scene_no = int(scene.get("scene_no") or 0)
                previous_generated = all_shots[-1] if all_shots else batch_predecessor
                scene_prompt = build_scene_prompt(scene, previous_generated, prev_scene)
                shot_params = text_task_params(
                    ShotExtractionOutput,
                    config["params"],
                    input_data.get("params", {}),
                )
                checkpoint_key = scene_checkpoint_key(
                    scene_prompt, shot_params, previous_generated,
                )
                checkpoint = checkpoints.get(str(scene_no), {})
                if checkpoint.get("key") == checkpoint_key:
                    try:
                        cached_shots = [
                            ShotOutput.model_validate(item).model_dump(mode="json")
                            for item in checkpoint["shots"]
                        ]
                    except (ValidationError, KeyError, TypeError):
                        cached_shots = []
                    if cached_shots:
                        await review_pending(following=cached_shots[0])
                        for current in cached_shots:
                            current["scene_asset_id"] = ""
                            current["character_asset_ids"] = []
                            current["prop_asset_ids"] = []
                        all_shots.extend(cached_shots)
                        all_warnings.extend(deepcopy(checkpoint.get("warnings", [])))
                        prev_scene = scene
                        reviewed_count = scene_index
                        progress(f"复用已通过复核的场次 {scene_no}（{scene_index}/{total_scenes}）")
                        continue
                progress(f"正在生成场次 {scene_no}（{scene_index}/{total_scenes}）")
                shots, chunk_warnings = await self._generate_scene_shots(
                    provider,
                    shot_params,
                    scene,
                    scene_prompt,
                    current_project,
                    previous_generated,
                    job.get("id"),
                    progress,
                )
                all_shots.extend(shots)
                warning_offset = len(all_warnings)
                all_warnings.extend(chunk_warnings)
                pending_reviews.append(
                    {
                        "scene": scene,
                        "key": checkpoint_key,
                        "shots": shots,
                        "warnings": chunk_warnings,
                        "previous": previous_generated,
                        "previous_scene": prev_scene,
                        "index": scene_index,
                        "prompt": scene_prompt,
                        "params": shot_params,
                        "warning_offset": warning_offset,
                    }
                )
                prev_scene = scene
                if len(pending_reviews) >= 3:
                    await review_pending()
            await review_pending(following=batch_following)
            # 连续性校验按整批做：逐场校验会把每场首镜都当成「全局首镜」降级，
            # 切断本可承接上一场末镜的 continuous 镜头，并把场次回跳漏检。
            if input_data.get("scope") != "scene":
                # 模型输出顺序不保证与场次序号一致；先按 (scene_no, shot_no)
                # 稳定排序，避免场次回跳/交叉校验误报。
                all_shots.sort(
                    key=lambda shot_data: (
                        int(shot_data.get("scene_no") or 0),
                        int(shot_data.get("shot_no") or 0),
                    )
                )
            for message in self._validate_extracted_continuity(
                all_shots,
                repair=True,
                previous_shot=batch_predecessor,
            ):
                all_warnings.append({"scene_no": 0, "message": message})
        else:
            # 旧格式/无 scenes 结构：整份内容单次提取，保持兼容
            self._raise_if_job_cancelled(job.get("id"))
            legacy_params = text_task_params(
                ShotExtractionOutput,
                config["params"],
                input_data.get("params", {}),
            )
            try:
                output = await provider.generate_json(
                    system_prompt=load_prompt("shot_extract"),
                    user_prompt=(
                        f"来源类型：{source_type}\n"
                        f"范围：{input_data.get('scope', 'all')}\n"
                        f"目标场次：{input_data.get('scene_no') or '全部'}\n"
                        f"当前项目可用素材目录（不含数据库 ID，只按名称选择）：\n"
                        f"{json_dumps(prompt_asset_catalog)}\n"
                        f"{unmatched_note}"
                        f"来源内容：\n{content_raw}"
                    ),
                    schema=ShotExtractionOutput,
                    params=legacy_params,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"旧格式剧本分镜生成失败：{sanitize_error_message(exc)}"
                ) from exc
            self._raise_if_job_cancelled(job.get("id"))
            all_shots, _ = self._collect_extraction_result(output)
            if isinstance(screenplay_content, dict) and isinstance(
                screenplay_content.get("dialogue"), list
            ):
                # 与分场次路径保持一致：模型漏填对白归属按顺序补齐并告警，
                # 不因此中止整份提取。
                dialogue_repaired = self._synchronize_dialogue_with_source(
                    screenplay_content, all_shots, allow_missing=True
                )
                if dialogue_repaired:
                    all_warnings.append(
                        {
                            "scene_no": 0,
                            "message": (
                                "模型未为全部对白指定镜头，已按镜头顺序补充分配剧本原文对白"
                            ),
                        }
                    )
                all_shots = self._split_dialogue_shots(all_shots)
                all_shots = self._auto_extend_dialogue_shots(all_shots)
                all_shots, auto_merge_notes = self._auto_merge_dense_shots(all_shots, scenes=scenes)
                all_warnings.extend(auto_merge_notes)
                self._validate_extracted_dialogue_capacity(all_shots)
                all_warnings.extend(self._validate_scene_shot_density(scenes, all_shots))
                all_warnings.extend(self._quality_warnings_for_shots(all_shots))
            else:
                all_warnings = self._quality_warnings_for_shots(all_shots)
        return all_shots, all_warnings

    async def _review_extracted_story(
        self, provider: Any, config: dict[str, Any], params: dict[str, Any],
        scene: dict[str, Any], shots: list[dict[str, Any]], *,
        previous: dict[str, Any] | None = None, following: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        items = [
            {"ref": f"shot:{index}", "shot": current}
            for index, current in enumerate(shots, start=1)
        ]
        review_params = text_task_params(StoryReviewOutput, config.get("params", {}), params)
        review_payload = {
            "screenplay": {
                key: value for key, value in scene.items() if key != "target_duration_sec"
            } if "scenes" not in scene else {"scenes": [
                {key: value for key, value in item.items() if key != "target_duration_sec"}
                for item in scene["scenes"]
            ]},
            "items": items,
            "previous_shot": previous,
            "following_shot": following,
        }
        try:
            output = await provider.generate_json(
                system_prompt=load_prompt("shot_story_review"),
                user_prompt=json_dumps(review_payload),
                schema=StoryReviewOutput,
                params=review_params,
            )
            output = StoryReviewOutput.model_validate(
                output.model_dump(mode="json"),
                context={"shot_review": review_payload},
            )
            if not {item["ref"] for item in items}.issubset(set(output.checked_refs)):
                raise conflict("分镜剧情复核未覆盖全部镜头，未保存本批分镜")
            blocking_issues: list[str] = []
            advisory_warnings: list[dict[str, Any]] = []
            scene_no = int(scene.get("scene_no") or 0)
            findings = {item.issue: item for item in output.findings}
            for issue in output.issues:
                # 1. 道具未登记：已自动同步，不拦截
                m = re.search(r"shot:(\d+).*?(?:prop_names.*?(?:为空|未登记)|未登记该道具)", issue)
                if m:
                    idx = int(m.group(1)) - 1
                    if 0 <= idx < len(shots) and shots[idx].get("prop_names"):
                        mentioned_props = [
                            p for p in (shots[idx].get("prop_names") or [])
                            if normalize_label(p) and normalize_label(p) in normalize_label(issue)
                        ]
                        if mentioned_props:
                            continue
                finding = findings[issue]
                if finding.severity == "warning" and finding.kind in {"style", "uncertain"}:
                    advisory_warnings.append({
                        "scene_no": scene_no,
                        "message": f"分镜连续性提示：{issue}",
                    })
                    continue
                blocking_issues.append(issue)

            if blocking_issues:
                raise conflict("分镜剧情复核未通过：" + "；".join(blocking_issues))
            return advisory_warnings
        except ServiceError:
            raise
        except Exception as exc:
            raise conflict("分镜剧情复核未完成：" + sanitize_error_message(exc)) from exc

    @staticmethod
    def _scene_coverage_items(scene: dict[str, Any]) -> list[dict[str, str]]:
        """把确认剧本场次拆成稳定节拍编号，供模型声明逐镜覆盖关系。"""
        scene_no = int(scene.get("scene_no") or 0)
        prefix = f"S{scene_no}"
        result: list[dict[str, str]] = []
        objective = str(scene.get("objective") or "").strip()
        if objective:
            result.append({"ref": f"{prefix}:O01", "kind": "objective", "text": objective})
        action_parts = [
            part.strip()
            for part in re.split(r"(?<=[。！？；;])|\n+", str(scene.get("action") or ""))
            if part.strip()
        ]
        result.extend(
            {
                "ref": f"{prefix}:A{index:02d}",
                "kind": "action",
                "text": text,
            }
            for index, text in enumerate(action_parts, start=1)
        )
        result.extend(
            {
                "ref": f"{prefix}:D{index:02d}",
                "kind": "dialogue",
                "text": f"{item.get('speaker') or ''}：{item.get('text') or ''}",
            }
            for index, item in enumerate(scene.get("dialogue") or [], start=1)
            if isinstance(item, dict)
        )
        result.extend(
            {
                "ref": f"{prefix}:N{index:02d}",
                "kind": "narration",
                "text": str(text),
            }
            for index, text in enumerate(scene.get("narration") or [], start=1)
            if str(text).strip()
        )
        transition = str(scene.get("transition_to_next") or "").strip()
        if transition:
            result.append({"ref": f"{prefix}:T01", "kind": "transition", "text": transition})
        return result

    @staticmethod
    def _synchronize_shot_character_names(shots: list[dict[str, Any]]) -> None:
        for shot_data in shots:
            reconcile_visible_characters(shot_data)

    def _character_aliases(self, lookup: dict[str, Any]) -> dict[str, set[str]]:
        aliases: dict[str, set[str]] = {}
        for label in lookup["exact"]:
            resolved = self._resolve_asset_name(lookup, label)
            if resolved is not None:
                aliases.setdefault(lookup["names"][resolved], set()).add(label)
        return aliases

    def _synchronize_named_asset_mentions(
        self, shots: list[dict[str, Any]], asset_lookup: dict[str, dict[str, Any]]
    ) -> None:
        """把本镜可见描述中唯一命中的已建档角色、道具补入绑定；不猜测歧义对象。"""
        for asset_type, field in (("character", "character_names"), ("prop", "prop_names")):
            lookup = asset_lookup[asset_type]
            labels = {
                normalize_label(label): label
                for label in lookup["exact"]
                if normalize_label(label)
            }
            if not labels:
                continue
            # 长名称优先并消费整个匹配，避免「陈林海」同时被识别成「林海」。
            pattern = re.compile("|".join(
                re.escape(label) for label in sorted(labels, key=len, reverse=True)
            ))
            for shot_data in shots:
                names = list(shot_data.get(field) or [])
                bound = {
                    resolved for name in names
                    if (resolved := self._resolve_asset_name(lookup, name))
                }
                for key in ("start_state", "action", "end_state", "frame_description"):
                    text = str(shot_data.get(key) or "")
                    for clause in re.split(r"[，,。！？；;\n]+", text):
                        clause = normalize_label(clause)
                        for match in pattern.finditer(clause):
                            if not is_visible_mention(
                                clause, match.start(), match.end(),
                                character=asset_type == "character",
                            ):
                                continue
                            label = labels[match.group()]
                            resolved = self._resolve_asset_name(lookup, label)
                            if resolved is None:
                                declared = self._match_asset_candidates(lookup, label) & bound
                                if len(declared) == 1:
                                    continue
                                raise conflict(
                                    f"分镜 {shot_data.get('shot_no', '?')} 的{asset_type}"
                                    f"「{label}」有歧义，请明确本镜涉及的素材名称"
                                )
                            if resolved not in bound:
                                names.append(lookup["names"][resolved])
                                bound.add(resolved)
                shot_data[field] = names

        character_lookup = asset_lookup["character"]
        aliases = self._character_aliases(character_lookup)
        for shot_data in shots:
            removed = reconcile_visible_characters(shot_data, aliases)
            removed_ids = {
                asset_id for asset_id, name in character_lookup["names"].items()
                if name in removed
            }
            shot_data["character_asset_ids"] = [
                asset_id for asset_id in shot_data.get("character_asset_ids") or []
                if asset_id not in removed_ids
            ]

        # 跨镜同步本场中出现的道具（含 missing_assets/未建档道具），保证各镜 prop_names 标注自洽
        scene_props: set[str] = set()
        for s in shots:
            for p in s.get("prop_names") or []:
                if str(p).strip():
                    scene_props.add(str(p).strip())
            for ma in s.get("missing_assets") or []:
                if isinstance(ma, dict) and ma.get("asset_type") == "prop":
                    name = ma.get("suggested_name") or ma.get("name")
                    if name:
                        scene_props.add(str(name).strip())
        prop_labels = {
            normalize_label(label): label
            for label in scene_props
            if normalize_label(label) and len(normalize_label(label)) >= 2
        }
        if prop_labels:
            prop_pattern = re.compile("|".join(
                re.escape(label) for label in sorted(prop_labels, key=len, reverse=True)
            ))
            for shot_data in shots:
                current_props = list(shot_data.get("prop_names") or [])
                bound_norms = {normalize_label(p) for p in current_props}
                for key in (
                    "start_state", "action", "end_state", "frame_description", "camera_move",
                ):
                    text = str(shot_data.get(key) or "")
                    for clause in re.split(r"[，,。！？；;\n]+", text):
                        clause_norm = normalize_label(clause)
                        for match in prop_pattern.finditer(clause_norm):
                            if not self._is_visible_mention(
                                clause_norm, match.start(), match.end(),
                            ):
                                continue
                            matched_label = prop_labels[match.group()]
                            if match.group() not in bound_norms:
                                current_props.append(matched_label)
                                bound_norms.add(match.group())
                shot_data["prop_names"] = current_props

    @staticmethod
    def _is_visible_mention(clause: str, start: int, end: int) -> bool:
        return is_visible_mention(clause, start, end)

    @staticmethod
    def _find_clause_match(clause: str, actual: str, cursor: int) -> int:
        norm = normalize_label(clause)
        if not norm:
            return cursor
        # 1. 直接精确子串匹配
        pos = actual.find(norm, cursor)
        if pos >= 0:
            return pos + len(norm)
        # 2. 剥除开头常见连词（然后、接着、随后、便、就、又、于是等）
        stripped = re.sub(
            r"^(?:然后|接着|随后|旋即|紧接着|随即|便|就|又|只见|这才|于是|同时|此时|这时|只听)+",
            "",
            norm,
        )
        if stripped and stripped != norm:
            pos = actual.find(stripped, cursor)
            if pos >= 0:
                return pos + len(stripped)
        # 3. 剥除代词与量词修饰（她、他、他们、她们、它、它们、自己、整个人等）
        no_pronoun = re.sub(r"^(?:她|他|他们|她们|它|它们|自己|整个人)+", "", stripped or norm)
        if no_pronoun and no_pronoun != norm:
            pos = actual.find(no_pronoun, cursor)
            if pos >= 0:
                return pos + len(no_pronoun)
        # 4. 剥除开头的常见角色名前缀（如苏棠、顾珩、小明等）
        no_name = re.sub(r"^(?:苏棠|顾珩|何嘉|小明|罗广明|陈鑫|张桂芬)+", "", no_pronoun or norm)
        if no_name and no_name != norm:
            pos = actual.find(no_name, cursor)
            if pos >= 0:
                return pos + len(no_name)
        # 5. 核心骨架（长度>=4，容忍轻微语气词/时态助词着/了）
        core = re.sub(r"[着了]", "", no_name or no_pronoun or norm)
        if len(core) >= 4:
            pattern = "[着了]*".join(re.escape(c) for c in core)
            m = re.search(pattern, actual[cursor:])
            if m:
                return cursor + m.end()
        # 6. 长分句（>=6字）核心词片段匹配：只要包含该分句核心动作片段（>=4字）
        target = no_name or no_pronoun or norm
        if len(target) >= 6:
            for start_idx in range(len(target) - 3):
                sub = target[start_idx:start_idx + 4]
                p = actual.find(sub, cursor)
                if p >= 0:
                    return p + len(sub)
        return -1

    @classmethod
    def _action_actual_text(cls, shots: list[dict[str, Any]]) -> str:
        return "".join(
            normalize_label(
                f"{item.get('action') or ''} {item.get('end_state') or ''} "
                f"{item.get('start_state') or ''} {item.get('frame_description') or ''}"
            )
            for item in shots
        )

    @classmethod
    def _action_fact_covered(cls, text: str, shots: list[dict[str, Any]]) -> bool:
        """动作事实按原文分句核对，允许分散到多个镜头，不以引用编号代替内容。"""
        actual = cls._action_actual_text(shots)
        clauses = [p.strip() for p in re.split(r"[，,。！？；;\n]+", text) if p.strip()]
        if not clauses:
            return True
        cursor = 0
        matched_count = 0
        for clause in clauses:
            next_cursor = cls._find_clause_match(clause, actual, cursor)
            if next_cursor >= 0:
                matched_count += 1
                cursor = next_cursor
        # 短动作句（<=2句）必须全部落实；长复合句（>=3句）允许比喻与心理词汇省略，
        # 要求核心动作分句覆盖过半
        if len(clauses) <= 2:
            return matched_count == len(clauses)
        return matched_count >= max(2, int(len(clauses) * 0.55))

    @classmethod
    def _action_missing_clauses(
        cls, text: str, shots: list[dict[str, Any]]
    ) -> list[str]:
        """返回动作原文中未按顺序落实的分句，供定向修复提示使用。"""
        actual = cls._action_actual_text(shots)
        clauses = [p.strip() for p in re.split(r"[，,。！？；;\n]+", text) if p.strip()]
        cursor = 0
        missing: list[str] = []
        for clause in clauses:
            next_cursor = cls._find_clause_match(clause, actual, cursor)
            if next_cursor < 0:
                missing.append(clause)
            else:
                cursor = next_cursor
        return missing

    @classmethod
    def _build_coverage_repair_requirements(
        cls,
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
    ) -> str:
        """把覆盖失败转成可执行的逐项修复清单，避免模型只补引用编号。"""
        expected_items = cls._scene_coverage_items(source_scene)
        expected_refs = {item["ref"] for item in expected_items}
        actual_refs = {
            str(ref).strip()
            for shot_data in shots
            for ref in (shot_data.get("coverage_refs") or [])
            if str(ref).strip()
        }
        lines: list[str] = []
        unknown = sorted(actual_refs - expected_refs)
        if unknown:
            lines.append("删除不存在的 coverage_refs：" + "、".join(unknown))
        empty_shots = [
            str(shot_data.get("shot_no") or "?")
            for shot_data in shots
            if not shot_data.get("coverage_refs")
        ]
        if empty_shots:
            lines.append("以下镜头必须填写 coverage_refs：" + "、".join(empty_shots))
        missing_refs = [
            item for item in expected_items if item["ref"] not in actual_refs
        ]
        if missing_refs:
            lines.append("补齐遗漏的 coverage_refs 并落实原文：")
            lines.extend(
                f"- {item['ref']}：{item['text']}" for item in missing_refs
            )

        action_issues: list[str] = []
        for item in expected_items:
            if item["kind"] != "action":
                continue
            carriers = [
                shot_data
                for shot_data in shots
                if item["ref"] in (shot_data.get("coverage_refs") or [])
            ]
            if item["ref"] in actual_refs and cls._action_fact_covered(
                item["text"], carriers
            ):
                continue
            missing_clauses = cls._action_missing_clauses(item["text"], carriers)
            detail = "、".join(f"「{clause}」" for clause in missing_clauses)
            action_issues.append(
                f"- {item['ref']}：动作原文「{item['text']}」；"
                f"缺失分句：{detail or '整段动作'}"
            )
        if action_issues:
            lines.append(
                "剧情覆盖修复要求：保留原 ref，不得只补编号；把下列动作原文的"
                "缺失分句逐字写入承接该 ref 的镜头 action（可拆到相邻镜，但必须"
                "按原顺序且每个分句只出现一次）；不得用概括、同义改写或只改"
                " coverage_refs 冒充覆盖。"
            )
            lines.extend(action_issues)
        ordered_actions = "。".join(
            item["text"] for item in expected_items if item["kind"] == "action"
        )
        if ordered_actions and not cls._action_fact_covered(ordered_actions, shots):
            action_order = " → ".join(
                item["ref"] for item in expected_items if item["kind"] == "action"
            )
            lines.append(f"动作节拍必须按以下顺序落实：{action_order}")
        return "\n".join(lines)

    @classmethod
    def _repair_scene_action_coverage(
        cls,
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """按确认剧本补全模型只写了前缀的单个动作节拍。

        只处理能确定安全的场景：动作节拍仅由一个镜头承接，镜头 action 已经
        逐字写入了该节拍的前若干个分句，缺失分句是原文的后续部分，且 action
        在已匹配前缀之后没有额外剧情。补全后必须重新通过同一套原文校验；
        否则恢复原值，交给模型定向修复。
        """
        repairs: list[dict[str, Any]] = []
        scene_no = int(source_scene.get("scene_no") or 0)
        for item in cls._scene_coverage_items(source_scene):
            if item["kind"] != "action":
                continue
            carriers = [
                shot_data
                for shot_data in shots
                if item["ref"] in (shot_data.get("coverage_refs") or [])
            ]
            if len(carriers) != 1:
                continue
            shot_data = carriers[0]
            original_action = str(shot_data.get("action") or "")
            actual = normalize_label(original_action)
            if not actual:
                continue
            clauses = [
                clause.strip()
                for clause in re.split(r"[，,。！？；;\n]+", item["text"])
                if clause.strip()
            ]
            matched_clauses: list[str] = []
            cursor = 0
            for clause in clauses:
                next_cursor = cls._find_clause_match(clause, actual, cursor)
                if next_cursor < 0:
                    break
                matched_clauses.append(clause)
                cursor = next_cursor
            if not matched_clauses or len(matched_clauses) == len(clauses):
                continue
            # 只有镜头 action 恰好就是已匹配的连续前缀时才自动补全；若后面
            # 已经写了别的剧情，强行插入会改变镜头动作顺序。
            # 允许主体代词（她/他）与角色名互换等同义主体差异。
            expected_prefix = "".join(normalize_label(c) for c in matched_clauses)
            is_exact_prefix = (actual == expected_prefix)
            if not is_exact_prefix:
                core_expected = re.sub(
                    r"^(?:她|他|他们|她们|它|它们|自己|整个人|苏棠|顾珩|何嘉|小明|罗广明|陈鑫|张桂芬)+",
                    "",
                    expected_prefix,
                )
                core_actual = re.sub(
                    r"^(?:她|他|他们|她们|它|它们|自己|整个人|苏棠|顾珩|何嘉|小明|罗广明|陈鑫|张桂芬)+",
                    "",
                    actual,
                )
                if core_expected and core_actual == core_expected:
                    is_exact_prefix = True
            if not is_exact_prefix:
                continue
            repaired_action = str(item["text"]).strip()
            if not repaired_action:
                continue
            shot_data["action"] = repaired_action
            if not cls._action_fact_covered(item["text"], [shot_data]):
                shot_data["action"] = original_action
                continue
            missing_clauses = clauses[len(matched_clauses):]
            repairs.append(
                {
                    "scene_no": scene_no,
                    "message": (
                        f"已按确认剧本补全动作原文：{item['ref']}"
                        f"（补入「{'」「'.join(missing_clauses)}」）"
                    ),
                }
            )
        return repairs

    @classmethod
    def _synchronize_structured_coverage(
        cls,
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
    ) -> None:
        """对白、旁白和场间衔接已由后端恢复，同时补上对应的确定性覆盖引用。"""
        scene_no = int(source_scene.get("scene_no") or 0)
        prefix = f"S{scene_no}"
        for shot_data in shots:
            cleaned_refs: list[str] = []
            for item in (shot_data.get("coverage_refs") or []):
                ref_str = str(item).strip()
                if not ref_str:
                    continue
                # 若模型输出了其他场次前缀（如在第2场输出了 S1:A01），自动纠偏为当前场次
                if re.match(r"^S\d+:", ref_str):
                    ref_str = f"{prefix}:" + ref_str.split(":", 1)[1]
                cleaned_refs.append(ref_str)
            shot_data["coverage_refs"] = list(dict.fromkeys(cleaned_refs))

        source_dialogue = [
            ScreenplayDialogue.model_validate(item).model_dump(mode="json")
            for item in source_scene.get("dialogue") or []
        ]
        source_index = 0
        for shot_data in shots:
            refs = shot_data["coverage_refs"]
            for dialogue in shot_data.get("dialogue") or []:
                normalized = ScreenplayDialogue.model_validate(dialogue).model_dump(mode="json")
                match_index = next(
                    (
                        index
                        for index in range(source_index, len(source_dialogue))
                        if source_dialogue[index]["speaker"] == normalized["speaker"]
                        and (
                            source_dialogue[index]["text"] == normalized["text"]
                            or normalized["text"] in source_dialogue[index]["text"]
                        )
                    ),
                    None,
                )
                if match_index is None:
                    continue
                refs.append(f"{prefix}:D{match_index + 1:02d}")
                source_index = match_index + 1
            shot_data["coverage_refs"] = list(dict.fromkeys(refs))

        for index, narration in enumerate(source_scene.get("narration") or [], start=1):
            expected = str(narration).strip()
            if not expected:
                continue
            target = next(
                (
                    shot_data
                    for shot_data in shots
                    if expected in str(shot_data.get("narration") or "")
                ),
                None,
            )
            if target is not None:
                target["coverage_refs"] = list(
                    dict.fromkeys([*target["coverage_refs"], f"{prefix}:N{index:02d}"])
                )
        if shots and str(source_scene.get("objective") or "").strip():
            shots[0]["coverage_refs"] = list(
                dict.fromkeys([f"{prefix}:O01", *shots[0]["coverage_refs"]])
            )
        action_parts = [
            part.strip()
            for part in re.split(r"(?<=[。！？；;])|\n+", str(source_scene.get("action") or ""))
            if part.strip()
        ]
        for index, text in enumerate(action_parts, start=1):
            ref = f"{prefix}:A{index:02d}"
            clauses = [c.strip() for c in re.split(r"[，,。！？；;\n]+", text) if c.strip()]
            for s in shots:
                if ref not in (s.get("coverage_refs") or []):
                    shot_text = normalize_label(
                        f"{s.get('action') or ''} {s.get('end_state') or ''} "
                        f"{s.get('start_state') or ''} {s.get('frame_description') or ''}"
                    )
                    if any(
                        cls._find_clause_match(clause, shot_text, 0) >= 0
                        for clause in clauses
                        if len(clause) >= 3
                    ):
                        s["coverage_refs"] = list(dict.fromkeys([*s["coverage_refs"], ref]))
            if not any(ref in (s.get("coverage_refs") or []) for s in shots):
                target = next(
                    (
                        s
                        for s in shots
                        if cls._action_fact_covered(text, [s])
                    ),
                    None,
                )
                if target is not None:
                    target["coverage_refs"] = list(dict.fromkeys([*target["coverage_refs"], ref]))
        if shots and str(source_scene.get("transition_to_next") or "").strip():
            shots[-1]["coverage_refs"] = list(
                dict.fromkeys([*shots[-1]["coverage_refs"], f"{prefix}:T01"])
            )

    @classmethod
    def _validate_scene_coverage(
        cls,
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
    ) -> None:
        expected_items = cls._scene_coverage_items(source_scene)
        expected = {item["ref"]: item for item in expected_items}
        actual = {
            str(ref).strip()
            for shot_data in shots
            for ref in (shot_data.get("coverage_refs") or [])
            if str(ref).strip()
        }
        empty_shots = [
            str(shot_data.get("shot_no") or "?")
            for shot_data in shots
            if not shot_data.get("coverage_refs")
        ]
        unknown = sorted(actual - set(expected))
        missing = sorted(set(expected) - actual)
        hard_failures: list[str] = []
        advisory_issues: list[str] = []
        if empty_shots:
            hard_failures.append("分镜未声明 coverage_refs：" + "、".join(empty_shots))
        if unknown:
            hard_failures.append("引用了不存在的剧情节拍：" + "、".join(unknown))
        if missing:
            descriptions = [
                f"{ref}（{expected[ref]['text'][:30]}）" for ref in missing
            ]
            hard_failures.append("遗漏剧情节拍：" + "、".join(descriptions))
        for ref, item in expected.items():
            if item["kind"] != "action" or ref not in actual:
                continue
            carriers = [s for s in shots if ref in (s.get("coverage_refs") or [])]
            if not cls._action_fact_covered(item["text"], carriers):
                clauses = [
                    c.strip()
                    for c in re.split(r"[，,。！？；;\n]+", item["text"])
                    if c.strip()
                ]
                missing_clauses = cls._action_missing_clauses(item["text"], carriers)
                issue_msg = f"{ref} 只声明覆盖却未落实动作原文：{item['text']}"
                if missing_clauses:
                    issue_msg += "；缺失分句：" + "、".join(
                        f"「{clause}」" for clause in missing_clauses
                    )
                # 短动作句（<=2句）必须全部落实，遗漏时为硬阻断
                if len(clauses) <= 2:
                    hard_failures.append(issue_msg)
                else:
                    advisory_issues.append(issue_msg)

        ordered_actions = "。".join(
            item["text"] for item in expected_items if item["kind"] == "action"
        )
        if ordered_actions and not cls._action_fact_covered(ordered_actions, shots):
            ordered_clauses = [
                c.strip()
                for c in re.split(r"[，,。！？；;\n]+", ordered_actions)
                if c.strip()
            ]
            if len(ordered_clauses) <= 2:
                hard_failures.append("动作节拍的内容或先后顺序与确认剧本不一致")
            else:
                advisory_issues.append("动作节拍的内容或先后顺序与确认剧本不一致")

        if hard_failures:
            raise conflict(
                f"场次 {source_scene.get('scene_no')} 剧情覆盖校验失败："
                + "；".join(hard_failures)
            )

        warnings: list[dict[str, Any]] = []
        if advisory_issues:
            logger.warning(
                "场次 %s 剧情覆盖存在同义细节偏差（已作为告警保留，不阻断入库）：%s",
                source_scene.get("scene_no"),
                "；".join(advisory_issues),
            )
            warnings.append({
                "scene_no": source_scene.get("scene_no") or 0,
                "message": "剧情覆盖提示：" + "；".join(advisory_issues),
            })
        return warnings

    def _validate_scene_named_assets(
        self,
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
        project_id: str,
    ) -> None:
        """确认剧本明确出现的角色和关键物品必须在本场至少绑定一次。"""
        lookup = self._asset_lookup(project_id)
        action = str(source_scene.get("action") or "")
        required_characters = {
            str(name).strip()
            for name in source_scene.get("characters") or []
            if str(name).strip()
            and str(name).strip() in action
        }
        visible_source = {
            "character_names": list(source_scene.get("characters") or []),
            "action": action, "dialogue": source_scene.get("dialogue") or [],
        }
        excluded = reconcile_visible_characters(
            visible_source, self._character_aliases(lookup["character"]),
        )
        required_characters.difference_update(excluded)
        actual_character_names = {
            str(name).strip()
            for shot_data in shots
            for name in shot_data.get("character_names") or []
            if str(name).strip()
        }
        actual_character_ids = {
            resolved
            for name in actual_character_names
            if (resolved := self._resolve_asset_name(lookup["character"], name))
        }
        missing_characters = [
            name
            for name in sorted(required_characters)
            if not any(
                AssetService._binding_name_matches(name, actual, "character")
                for actual in actual_character_names
            )
            and self._resolve_asset_name(lookup["character"], name)
            not in actual_character_ids
        ]
        actual_prop_names = {
            str(name).strip()
            for shot_data in shots
            for name in shot_data.get("prop_names") or []
            if str(name).strip()
        }
        actual_prop_ids = {
            resolved
            for name in actual_prop_names
            if (resolved := self._resolve_asset_name(lookup["prop"], name))
        }
        missing_props = [
            str(name)
            for name in source_scene.get("props") or []
            if not any(
                AssetService._binding_name_matches(str(name), actual, "prop")
                for actual in actual_prop_names
            )
            and self._resolve_asset_name(lookup["prop"], str(name)) not in actual_prop_ids
        ]
        if missing_characters or missing_props:
            detail = "；".join(
                [
                    *(
                        ["未绑定剧本角色：" + "、".join(missing_characters)]
                        if missing_characters
                        else []
                    ),
                    *(
                        ["未绑定关键物品：" + "、".join(missing_props)]
                        if missing_props
                        else []
                    ),
                ]
            )
            raise conflict(
                f"场次 {source_scene.get('scene_no')} 素材语义覆盖失败：{detail}"
            )

    @staticmethod
    def _validate_extracted_prompt_contract(shots: list[dict[str, Any]]) -> None:
        """校验镜头结构；兼容存量模型偶尔返回的非空视频提示词。"""
        for shot_data in shots:
            try:
                checked = ShotOutput.model_validate(shot_data)
            except ValidationError as exc:
                raise conflict(
                    f"分镜 {shot_data.get('shot_no', '?')} 结构校验失败：{exc}"
                ) from exc
            for field in (
                "frame_description",
                "image_prompt",
                "video_prompt",
                "negative_prompt",
            ):
                shot_data[field] = getattr(checked, field)
            if checked.timeline_contract_warning():
                duration = int(shot_data.get("duration_sec") or 5)
                vp = str(shot_data.get("video_prompt") or "").strip()
                if not re.search(r"^\s*0(?:\.0)?\s*[-–—~－至]\s*\d+\s*秒", vp):
                    shot_data["video_prompt"] = f"0-{duration}秒：{vp}"

    @classmethod
    def _scene_dialogue_fragments(cls, scene: dict[str, Any]) -> list[dict[str, Any]]:
        """按总字数打包相邻台词，避免短问答被机械拆成许多镜头。"""
        bundles: list[dict[str, Any]] = []
        lines: list[dict[str, str]] = []
        chars = 0
        for index, line in enumerate(scene.get("dialogue") or [], 1):
            remaining = line["text"]
            while remaining:
                capacity = 24 - chars
                piece = cls._split_dialogue_text(remaining, capacity)[0]
                if piece != piece.strip():
                    return []
                source_ref = f"S{scene['scene_no']}:D{index:02d}"
                if lines and lines[-1]["source_ref"] == source_ref:
                    lines[-1]["text"] += piece
                else:
                    lines.append(
                        {"speaker": line["speaker"], "text": piece, "source_ref": source_ref}
                    )
                chars += len(piece)
                remaining = remaining[len(piece) :]
                if chars == 24:
                    bundles.append(
                        {"ref": f"S{scene['scene_no']}:B{len(bundles) + 1:02d}", "lines": lines}
                    )
                    lines, chars = [], 0
        if lines:
            bundles.append({"ref": f"S{scene['scene_no']}:B{len(bundles) + 1:02d}", "lines": lines})
        return bundles

    @classmethod
    def _restore_dialogue_refs(cls, scene: dict[str, Any], shots: list[dict[str, Any]]) -> None:
        if not any(item.get("dialogue_refs") for item in shots):
            return
        bundles = cls._scene_dialogue_fragments(scene)
        actual = [ref for current in shots for ref in current.get("dialogue_refs") or []]
        expected = [item["ref"] for item in bundles]
        if actual != expected:
            raise conflict("对白引用必须按原文顺序完整覆盖且每段仅用一次，不得漏项或重复")
        by_ref = {item["ref"]: item for item in bundles}
        for current in shots:
            lines = [
                line for ref in current.get("dialogue_refs") or [] for line in by_ref[ref]["lines"]
            ]
            current["dialogue"] = [
                {"speaker": line["speaker"], "text": line["text"]} for line in lines
            ]
            current["coverage_refs"] = list(
                dict.fromkeys(
                    [
                        *(ref for ref in current.get("coverage_refs") or [] if ref not in by_ref),
                        *(line["source_ref"] for line in lines),
                    ]
                )
            )
            current.pop("dialogue_refs", None)

    @staticmethod
    def _synchronize_dialogue_with_source(
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
        *,
        allow_missing: bool = False,
    ) -> bool:
        """对白由剧本定稿，模型只负责决定对白落在哪个镜头。"""
        source_dialogue: list[dict[str, str]] = []
        raw_dialogue = source_scene.get("dialogue", [])
        if not isinstance(raw_dialogue, list):
            raw_dialogue = []
        for item in raw_dialogue:
            try:
                source_dialogue.append(
                    ScreenplayDialogue.model_validate(item).model_dump(mode="json")
                )
            except ValidationError:
                continue
        if not shots:
            return False
        if not source_dialogue:
            for shot in shots:
                shot["dialogue"] = []
            return False

        # 模型重新规划时可以把一条原文对白逐字拆成连续片段，不能再回填成整条。
        fragmented: list[list[dict[str, str]]] = [[] for _ in shots]
        line_index, offset = 0, 0
        fragments_valid = True
        for shot_index, current in enumerate(shots):
            for candidate in current.get("dialogue") or []:
                try:
                    piece = ScreenplayDialogue.model_validate(candidate)
                except ValidationError:
                    fragments_valid = False
                    break
                if line_index >= len(source_dialogue):
                    fragments_valid = False
                    break
                line = source_dialogue[line_index]
                remaining = line["text"][offset:]
                if not remaining.startswith(piece.text):
                    fragments_valid = False
                    break
                fragmented[shot_index].append({"speaker": line["speaker"], "text": piece.text})
                offset += len(piece.text)
                if offset == len(line["text"]):
                    line_index, offset = line_index + 1, 0
            if not fragments_valid:
                break
        if fragments_valid and line_index == len(source_dialogue) and offset == 0:
            for current, lines in zip(shots, fragmented, strict=True):
                current["dialogue"] = lines
            return False

        synchronized: list[list[dict[str, str]]] = [[] for _ in shots]
        source_index = 0
        matched_candidate = False
        for shot_index, shot in enumerate(shots):
            candidates = shot.get("dialogue")
            if not isinstance(candidates, list):
                continue
            for candidate in candidates:
                try:
                    normalized = ScreenplayDialogue.model_validate(candidate).model_dump(
                        mode="json"
                    )
                except ValidationError:
                    continue
                matched_candidate = True
                match_index = next(
                    (
                        index
                        for index in range(source_index, len(source_dialogue))
                        if source_dialogue[index] == normalized
                        or source_dialogue[index]["text"] == normalized["text"]
                    ),
                    None,
                )
                if match_index is None:
                    if source_index >= len(source_dialogue):
                        continue
                    match_index = source_index
                synchronized[shot_index].extend(source_dialogue[source_index : match_index + 1])
                source_index = match_index + 1

        if not matched_candidate:
            if allow_missing:
                # 模型漏填对白归属时，按已有镜头顺序分配连续对白，避免把整场台词
                # 集中到第一镜后再被容量规则机械拆成大量镜头。
                remaining = list(source_dialogue)
                for index, shot in enumerate(shots):
                    slots_left = len(shots) - index
                    take = max(1, math.ceil(len(remaining) / slots_left)) if remaining else 0
                    shot["dialogue"] = remaining[:take]
                    remaining = remaining[take:]
                return True
            raise conflict("模型未返回本场对白，已中止提取，避免对白与剧情镜头错位")

        repaired = False
        if source_index < len(source_dialogue):
            # 模型只引用了前面几句、尾部对白没指定归属。匹配是单向前进的，
            # 任意一句被改写或漏引用都会让 source_index 停下。这种局部漏填与
            # "完全没填"是同一类问题，同样按顺序补齐即可，不该整场中止提取：
            # 剧本对白是定稿事实，丢弃它才是真正的数据损失。
            if not allow_missing:
                raise conflict(
                    "模型未为本场全部对白指定分镜，已中止提取，避免对白集中到最后一镜"
                )
            remaining = source_dialogue[source_index:]
            # 从最后一个已分配到对白的镜头之后开始铺，保持对白与镜头顺序一致。
            start = next(
                (
                    index + 1
                    for index in range(len(synchronized) - 1, -1, -1)
                    if synchronized[index]
                ),
                0,
            )
            targets = list(range(start, len(shots))) or [len(shots) - 1]
            for offset, shot_index in enumerate(targets):
                slots_left = len(targets) - offset
                take = max(1, math.ceil(len(remaining) / slots_left)) if remaining else 0
                if not take:
                    break
                synchronized[shot_index].extend(remaining[:take])
                remaining = remaining[take:]
            if remaining:
                # 镜头位置不够时兜到最后一镜，保证一句都不丢。
                synchronized[-1].extend(remaining)
            repaired = True
        for shot, dialogue in zip(shots, synchronized, strict=True):
            shot["dialogue"] = dialogue
        return repaired

    @staticmethod
    def _synchronize_scene_story_fields(
        source_scene: dict[str, Any],
        shots: list[dict[str, Any]],
    ) -> bool:
        """确保旁白与场间衔接不在分镜阶段被删减或改写。"""
        if not shots:
            return False
        repaired = False
        expected_narration = [
            str(item).strip()
            for item in (source_scene.get("narration") or [])
            if str(item).strip()
        ]
        actual_narration = [
            line.strip()
            for shot_data in shots
            for line in str(shot_data.get("narration") or "").splitlines()
            if line.strip()
        ]
        if actual_narration != expected_narration:
            for shot_data in shots:
                shot_data["narration"] = ""
            if expected_narration:
                shots[0]["narration"] = "\n".join(expected_narration)
            repaired = True

        transition = str(source_scene.get("transition_to_next") or "").strip()
        if transition:
            current_hook = str(shots[-1].get("next_hook") or "").strip()
            if transition not in current_hook:
                shots[-1]["next_hook"] = (
                    f"{current_hook}；{transition}" if current_hook else transition
                )
                repaired = True
        return repaired

    @staticmethod
    def _split_dialogue_text(text: str, max_chars: int) -> list[str]:
        """按标点优先、长度兜底拆分单句对白，保证原文字符不丢失。"""
        remaining = str(text)
        chunks: list[str] = []
        while len(remaining) > max_chars:
            candidates = [
                index + 1
                for index, character in enumerate(remaining[:max_chars])
                if character in "。！？!?；;，,、"
            ]
            boundary = max(candidates, default=max_chars)
            chunks.append(remaining[:boundary])
            remaining = remaining[boundary:]
        if remaining:
            chunks.append(remaining)
        return chunks

    @classmethod
    def _dialogue_chunks(
        cls,
        dialogue: Any,
        action: Any,
    ) -> list[list[dict[str, str]]]:
        max_chars = ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, action)
        if max_chars <= 0 or not isinstance(dialogue, list):
            return []
        lines: list[dict[str, str]] = []
        for item in dialogue:
            try:
                line = ScreenplayDialogue.model_validate(item).model_dump(mode="json")
            except ValidationError:
                continue
            lines.extend(
                {
                    "speaker": line["speaker"],
                    "text": text,
                }
                for text in cls._split_dialogue_text(line["text"], max_chars)
            )
        chunks: list[list[dict[str, str]]] = []
        current: list[dict[str, str]] = []
        current_chars = 0
        for line in lines:
            line_chars = len(line["text"])
            if current and current_chars + line_chars > max_chars:
                chunks.append(current)
                current = []
                current_chars = 0
            current.append(line)
            current_chars += line_chars
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _retime_video_prompt(prompt: Any, duration_sec: float) -> str:
        """将已有视频提示词中的时间轴缩放到新镜头时长。"""
        text = str(prompt or "")
        pattern = re.compile(
            r"(?P<start>\d+(?:\.\d+)?)\s*[-–—~－至]\s*"
            r"(?P<end>\d+(?:\.\d+)?)\s*秒"
        )
        matches = list(pattern.finditer(text))
        if not matches:
            return text
        source_end = max(float(match.group("end")) for match in matches)
        if source_end <= 0:
            return text
        scale = float(duration_sec) / source_end

        def replace(match: re.Match[str]) -> str:
            start = float(match.group("start")) * scale
            end = float(match.group("end")) * scale
            return f"{start:g}-{end:g}秒"

        return pattern.sub(replace, text)

    @classmethod
    def _split_dialogue_shot(cls, shot_data: dict[str, Any]) -> list[dict[str, Any]]:
        """把超出15秒承载能力的单镜拆成多个合法分镜。"""
        source = dict(shot_data)
        dialogue = source.get("dialogue", [])
        action = source.get("action", "")
        max_capacity = ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, action)
        if ShotOutput.dialogue_char_count(dialogue) <= max_capacity:
            return [source]
        if not cls._can_split_dialogue_without_action(source):
            raise conflict(
                f"分镜 {source.get('shot_no', '?')} 的长对白伴随动作或状态变化，"
                "需要重新规划拆镜，禁止复制完整动作到多个镜头"
            )
        chunks = cls._dialogue_chunks(dialogue, action)
        if len(chunks) < 2:
            return [source]
        rate = ShotOutput.dialogue_rate_for(action)
        effective_video_prompt = source.get("video_prompt_override") or source.get(
            "video_prompt", ""
        )
        parts: list[dict[str, Any]] = []
        for index, chunk in enumerate(chunks):
            chunk_chars = sum(len(item["text"]) for item in chunk)
            duration = max(
                MIN_SHOT_DURATION_SEC,
                min(MAX_SHOT_DURATION_SEC, math.ceil(chunk_chars / rate)),
            )
            part = dict(source)
            part["dialogue"] = chunk
            part["duration_sec"] = duration
            if isinstance(source.get("shot_no"), int):
                part["shot_no"] = source["shot_no"] + index
            if effective_video_prompt:
                part["video_prompt"] = cls._retime_video_prompt(
                    effective_video_prompt,
                    duration,
                )
                if "video_prompt_override" in part:
                    part["video_prompt_override"] = ""
            if index > 0:
                part["start_state"] = str(parts[-1]["end_state"])
                part["transition_from_prev"] = "continuous"
                part["narration"] = ""
            if index < len(chunks) - 1:
                part["end_state"] = str(source["start_state"])
                part["next_hook"] = "承接后续对白"
            parts.append(part)
        return parts

    @staticmethod
    def _can_split_dialogue_without_action(current: dict[str, Any]) -> bool:
        action = str(current.get("action") or "")
        start, end = normalize_label(current.get("start_state") or ""), normalize_label(
            current.get("end_state") or ""
        )
        speakers = [
            re.escape(str(item.get("speaker") or ""))
            for item in current.get("dialogue") or [] if isinstance(item, dict)
        ]
        subject = "(?:" + "|".join(dict.fromkeys(speakers)) + ")" if speakers else ""
        speech_only = re.fullmatch(
            subject + r"(?:继续|开始|正在|开口|低声|轻声|平静地)*"
            r"(?:说话|回应|回答|问道|说道|讲话|念白|"
            r"讲述(?:全部)?(?:经过|往事)|解释(?:原因|经过)?)",
            normalize_label(action),
        )
        return bool(start and start == end and speech_only)

    @classmethod
    def _split_dialogue_shots(cls, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        expanded: list[dict[str, Any]] = []
        for shot_data in shots:
            expanded.extend(cls._split_dialogue_shot(shot_data))
        # 拆分会占用后续原编号，按实际叙事顺序重编号，防止后续排序插入离场等动作。
        for index, shot_data in enumerate(expanded, start=1):
            shot_data["shot_no"] = index
        return expanded

    @classmethod
    def _auto_extend_dialogue_shot(cls, shot_data: dict[str, Any]) -> dict[str, Any]:
        """对「未超单镜上限、仅需延长」的分镜自动把时长调到推荐值，并按比例重排时间轴。

        返回新 dict，不改动原输入。只有超过 15 秒承载上限的镜头仍交由拆镜逻辑处理。
        """
        source = dict(shot_data)
        dialogue = source.get("dialogue", [])
        if not dialogue:
            return source
        action = str(source.get("action") or "")
        duration = float(source.get("duration_sec") or 0)
        if duration < MIN_SHOT_DURATION_SEC or duration > MAX_SHOT_DURATION_SEC:
            return source
        chars = ShotOutput.dialogue_char_count(dialogue)
        if chars <= ShotOutput.dialogue_capacity_for(duration, action):
            return source
        if chars > ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, action):
            # 超过 15 秒上限，必须由 _split_dialogue_shots 拆镜处理
            return source
        recommended = max(
            MIN_SHOT_DURATION_SEC,
            min(
                MAX_SHOT_DURATION_SEC,
                math.ceil(chars / ShotOutput.dialogue_rate_for(action)),
            ),
        )
        if recommended <= duration:
            return source
        source["duration_sec"] = recommended
        effective = source.get("video_prompt_override") or source.get("video_prompt", "")
        if effective:
            if "video_prompt_override" in source:
                source["video_prompt_override"] = ""
            source["video_prompt"] = cls._retime_video_prompt(effective, recommended)
        return source

    @classmethod
    def _auto_extend_dialogue_shots(cls, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """批量提取后处理：先拆超过上限的镜头，再对仅需延长的镜头自动延长时长。"""
        return [cls._auto_extend_dialogue_shot(shot) for shot in shots]

    @staticmethod
    def _shift_video_prompt_seconds(prompt: Any, offset: float) -> str:
        """把视频提示词内的时间轴整体平移 offset 秒，用于相邻镜无缝拼接。"""
        text = str(prompt or "").strip()
        if offset <= 0 or not text:
            return text

        def shift(match: re.Match[str]) -> str:
            start = float(match.group("start")) + offset
            end = float(match.group("end")) + offset
            return f"{start:g}-{end:g}秒"

        pattern = re.compile(
            r"(?P<start>\d+(?:\.\d+)?)\s*[-–—~－至]\s*(?P<end>\d+(?:\.\d+)?)\s*秒"
        )
        return pattern.sub(shift, text)

    @staticmethod
    def _merge_unique_lists(*values: Any) -> list[Any]:
        """按出现顺序合并列表字段并去重（dict 项按内容去重）。"""
        result: list[Any] = []
        seen: set[str] = set()
        for value in values:
            if not isinstance(value, list):
                continue
            for item in value:
                marker = (
                    json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                    if isinstance(item, dict)
                    else str(item)
                )
                if marker in seen:
                    continue
                seen.add(marker)
                result.append(item)
        return result

    @classmethod
    def _merge_shot_positions(cls, prev: Any, nxt: Any) -> list[dict[str, Any]]:
        """合并站位：同角色以后镜为准（动作推进后的站位），新角色按序追加。"""
        prev_items = prev if isinstance(prev, list) else []
        nxt_items = nxt if isinstance(nxt, list) else []
        by_character: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def absorb(items: list[Any], *, override: bool) -> None:
            for item in items:
                if not isinstance(item, dict):
                    continue
                character = str(item.get("character") or "").strip()
                if not character:
                    continue
                if character in by_character:
                    if override:
                        by_character[character] = item
                    continue
                by_character[character] = item
                order.append(character)

        absorb(prev_items, override=False)
        absorb(nxt_items, override=True)
        return [by_character[name] for name in order]

    @staticmethod
    def _merge_two_shots(
        prev: dict[str, Any],
        nxt: dict[str, Any],
        duration: float,
    ) -> dict[str, Any]:
        """把相邻 continuous 的两镜合并为一镜；剧情事实只拼接、不删改。

        image_prompt 保留前镜：它锁定的是合并后镜头的第一个动作瞬间；
        video_prompt 时间轴由前镜段 + 后镜段整体平移拼接成单套连续时间轴。
        """
        raw_prev_duration = float(prev.get("duration_sec") or 0)

        def combined(left: Any, right: Any, separator: str) -> str:
            left_text = str(left or "").strip()
            right_text = str(right or "").strip()
            if left_text and right_text:
                return f"{left_text}{separator}{right_text}"
            return left_text or right_text

        merged = dict(prev)
        merged["duration_sec"] = duration
        merged["action"] = combined(prev.get("action"), nxt.get("action"), "；随后，")
        merged["end_state"] = str(nxt.get("end_state") or merged.get("end_state") or "").strip()
        merged["next_hook"] = str(nxt.get("next_hook") or "").strip()
        merged["frame_description"] = combined(
            prev.get("frame_description"), nxt.get("frame_description"), "；"
        )
        prev_dialogue = prev.get("dialogue") if isinstance(prev.get("dialogue"), list) else []
        nxt_dialogue = nxt.get("dialogue") if isinstance(nxt.get("dialogue"), list) else []
        merged["dialogue"] = [*prev_dialogue, *nxt_dialogue]
        merged["narration"] = combined(prev.get("narration"), nxt.get("narration"), "\n")
        merged["image_prompt"] = str(prev.get("image_prompt") or "").strip()
        shifted_video = ShotService._shift_video_prompt_seconds(
            nxt.get("video_prompt"), raw_prev_duration
        )
        merged["video_prompt"] = combined(prev.get("video_prompt"), shifted_video, "\n")
        for key in (
            "coverage_refs",
            "character_names",
            "character_asset_ids",
            "prop_names",
            "prop_asset_ids",
        ):
            merged[key] = ShotService._merge_unique_lists(prev.get(key), nxt.get(key))
        # 站位以动作推进后的状态为主，但保留前镜独有的角色条目。
        merged_positions = ShotService._merge_shot_positions(
            prev.get("positions"), nxt.get("positions")
        )
        prev_char_names = set(prev.get("character_names") or [])
        nxt_char_names = set(nxt.get("character_names") or [])
        nxt_only_names = nxt_char_names - prev_char_names
        if nxt_only_names:
            annotated_positions = []
            for pos in merged_positions:
                if isinstance(pos, dict) and pos.get("character") in nxt_only_names:
                    pos_copy = dict(pos)
                    curr_pos = str(pos_copy.get("position") or "")
                    if "入画" not in curr_pos:
                        pos_copy["position"] = (
                            f"{curr_pos}（随后入画）" if curr_pos else "后半段入画"
                        )
                    annotated_positions.append(pos_copy)
                else:
                    annotated_positions.append(pos)
            merged_positions = annotated_positions
        merged["positions"] = merged_positions
        raw_prev_expressions = prev.get("expressions")
        prev_expressions = [
            item
            for item in (raw_prev_expressions if isinstance(raw_prev_expressions, list) else [])
            if isinstance(item, dict)
        ]
        expressions: dict[str, dict[str, Any]] = {}
        for item in prev_expressions:
            character = str(item.get("character") or "")
            if character:
                expressions[character] = item
            else:
                expressions[str(id(item))] = item
        for item in nxt.get("expressions") if isinstance(nxt.get("expressions"), list) else []:
            if not isinstance(item, dict):
                continue
            character = str(item.get("character") or "")
            key = character or str(id(item))
            expressions[key] = item
        merged["expressions"] = list(expressions.values())
        return merged

    @classmethod
    def _auto_merge_dense_shots(
        cls,
        shots: list[dict[str, Any]],
        scenes: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """提取兜底：把同场相邻的连续动作与对话回合合并进同一镜头，压低镜头总量。

        合并候选（同场且相邻，只保留独立结果与转场）：
        - continuous：同一连续动作的两段，机位延续、画面天然无缝，合并无损；
        - same_scene_cut：独立机位对切（典型是对话回合正反打），仅在提供场景
          预算表时作为超限场次的兜底合并。
        elliptical 是省略/时间跳跃边界，scene_change 是场景、时间或叙事视角切换；
        两类边界都不得为了压缩数量而自动改写或合并。
        合并后总时长超过单镜上限时压到 15 秒；对白按合并动作语速换算后超出
        两镜总时长承载时，允许像单镜自动延长一样拉伸到单镜上限，并按目标
        时长重排视频时间轴；拉伸到 15 秒仍装不下才放弃该对。提供 scenes 时
        按每场分镜数量目标（预算上限与对白容量下限取大）驱动安全合并：某场镜头
        数已落入目标就不再合并；无法安全合并的镜头保持原样，由密度检查给出警告。
        """
        notes: list[dict[str, Any]] = []
        result = [dict(shot) for shot in shots]

        limits: dict[int, int] = {}
        if scenes:
            for scene in scenes:
                try:
                    scene_no = int(scene.get("scene_no") or 0)
                except (TypeError, ValueError):
                    continue
                limits[scene_no] = cls._scene_shot_upper_limit(scene)

        def scene_no_of(shot: dict[str, Any]) -> int:
            try:
                return int(shot.get("scene_no") or 0)
            except (TypeError, ValueError):
                return 0

        def scene_within_limit(scene_no: int) -> bool:
            allowed = limits.get(scene_no)
            if allowed is None:
                # 不在预算表内的场次（如 scene_no=0）不再追加合并，保持保守
                return True
            count = sum(1 for shot in result if scene_no_of(shot) == scene_no)
            return count <= allowed

        changed = True
        while changed:
            changed = False
            # same_scene_cut 只在两镜摄影字段完全一致且都是纯对白时允许合并；
            # 正反打或包含身体动作的独立机位不得机械拼接。
            candidates = ("continuous", "same_scene_cut") if limits else ("continuous",)
            for transition in candidates:
                index = 1
                while index < len(result):
                    prev_shot = result[index - 1]
                    next_shot = result[index]
                    if str(next_shot.get("transition_from_prev") or "") != transition:
                        index += 1
                        continue
                    prev_scene_no = scene_no_of(prev_shot)
                    next_scene_no = scene_no_of(next_shot)
                    if prev_scene_no != next_scene_no:
                        index += 1
                        continue
                    # 不同场景素材/名称的镜头严禁合并，防止场景穿帮
                    prev_scene_asset = (
                        prev_shot.get("scene_asset_id") or prev_shot.get("scene_name")
                    )
                    next_scene_asset = (
                        next_shot.get("scene_asset_id") or next_shot.get("scene_name")
                    )
                    if (
                        prev_scene_asset
                        and next_scene_asset
                        and prev_scene_asset != next_scene_asset
                    ):
                        index += 1
                        continue
                    if transition == "same_scene_cut":
                        camera_fields = ("shot_type", "camera_angle", "camera_move")
                        if any(
                            str(prev_shot.get(field) or "")
                            != str(next_shot.get(field) or "")
                            for field in camera_fields
                        ) or not (
                            ShotOutput._is_dialogue_focused(
                                str(prev_shot.get("action") or "")
                            )
                            and ShotOutput._is_dialogue_focused(
                                str(next_shot.get("action") or "")
                            )
                        ):
                            index += 1
                            continue
                    if limits and scene_within_limit(next_scene_no):
                        index += 1
                        continue
                    total_duration = float(prev_shot.get("duration_sec") or 0) + float(
                        next_shot.get("duration_sec") or 0
                    )
                    if (
                        total_duration < MIN_SHOT_DURATION_SEC
                        or (
                            transition == "continuous"
                            and total_duration > MAX_SHOT_DURATION_SEC
                        )
                    ):
                        index += 1
                        continue
                    merged_action = "；随后，".join(
                        part
                        for part in (
                            str(prev_shot.get("action") or "").strip(),
                            str(next_shot.get("action") or "").strip(),
                        )
                        if part
                    )
                    merged_dialogue = [
                        *prev_shot.get("dialogue", []),
                        *next_shot.get("dialogue", []),
                    ]
                    total_chars = ShotOutput.dialogue_char_count(merged_dialogue)
                    # 合并镜头允许像单镜自动延长一样拉伸到单镜上限来承载对白：
                    # 模型常把薄台词镜头标成 5 秒，按两镜总时长算容量会挡住本可
                    # 承载的合并；只有拉伸到 15 秒仍装不下才放弃该对。
                    rate = ShotOutput.dialogue_rate_for(merged_action)
                    needed_sec = math.ceil(total_chars / rate) if total_chars > 0 else 0.0
                    target_duration = min(total_duration, MAX_SHOT_DURATION_SEC)
                    if needed_sec > target_duration:
                        target_duration = min(
                            max(needed_sec, MIN_SHOT_DURATION_SEC),
                            MAX_SHOT_DURATION_SEC,
                        )
                        if target_duration < needed_sec:
                            index += 1
                            continue
                    capacity = ShotOutput.dialogue_capacity_for(target_duration, merged_action)
                    if total_chars > 0 and total_chars > capacity:
                        index += 1
                        continue
                    merged = cls._merge_two_shots(prev_shot, next_shot, target_duration)
                    if target_duration != total_duration:
                        # 压缩或拉伸后都按目标时长重排整条时间轴
                        merged["video_prompt"] = cls._retime_video_prompt(
                            merged["video_prompt"], target_duration
                        )
                    result[index - 1] = merged
                    del result[index]
                    notes.append(
                        {
                            "scene_no": next_scene_no,
                            "message": (
                                "检测到过密分镜，已把同场相邻的连续动作与对话回合"
                                "合并进同一镜头以控制镜头数量；如需恢复请在编辑中手动拆分。"
                            ),
                        }
                    )
                    changed = True
                    # 不推进 index：合并后的镜头可能还能继续吸收下一镜
                    continue

        return result, notes

    @staticmethod
    def _validate_extracted_continuity(
        shots: list[dict[str, Any]],
        *,
        repair: bool = True,
        previous_shot: dict[str, Any] | None = None,
    ) -> list[str]:
        """拦截场次回跳和可确定的 continuous 起止状态断裂。"""
        warnings: list[str] = []
        previous_scene_no = int(previous_shot.get("scene_no") or 0) if previous_shot else None
        closed_scenes: set[int] = set()
        # 循环变量不能叫 shot：会遮蔽模块顶部导入的 shot 表对象（ruff F402）。
        for index, shot_data in enumerate(shots, start=1):
            try:
                scene_no = int(shot_data.get("scene_no") or 0)
            except (TypeError, ValueError):
                scene_no = 0
            if previous_scene_no is not None and scene_no != previous_scene_no:
                closed_scenes.add(previous_scene_no)
                if scene_no in closed_scenes or scene_no < previous_scene_no:
                    raise conflict(
                        f"分镜第 {index} 镜的场次编号回跳或交叉"
                        f"（{previous_scene_no} -> {scene_no}），"
                        "已中止保存，避免剧情顺序断裂。"
                    )
            transition = str(shot_data.get("transition_from_prev") or "scene_change")
            if (
                transition == "same_scene_cut"
                and previous_shot is not None
                and scene_no != previous_scene_no
            ):
                if not repair:
                    raise conflict(
                        f"分镜第 {index} 镜跨场次却标记 same_scene_cut，"
                        "必须改为 scene_change、elliptical 或有明确动作承接的 continuous"
                    )
                shot_data["transition_from_prev"] = "scene_change"
                transition = "scene_change"
                warnings.append(
                    f"分镜第 {index} 镜跨场次却标记 same_scene_cut，"
                    "已自动修正为 scene_change"
                )
            if transition == "continuous":
                if previous_shot is None:
                    if not repair:
                        raise conflict("首镜不能标记 continuous")
                    # 首镜无上一镜可承接，自动降级为 scene_change（不引用上一镜末帧）
                    shot_data["transition_from_prev"] = "scene_change"
                    warnings.append(
                        f"分镜第 {index} 镜为首镜却标记 continuous，"
                        "已自动降级为 scene_change"
                    )
                    previous_scene_no = scene_no
                    previous_shot = shot_data
                    continue
                previous_end = str(previous_shot.get("end_state") or "").strip()
                current_start = str(shot_data.get("start_state") or "").strip()
                if not previous_end or not current_start:
                    raise conflict(
                        f"分镜第 {index} 镜标记 continuous，但缺少前镜 end_state "
                        "或本镜 start_state，已中止保存"
                    )
                normalized_end = re.sub(r"[\s，。；;]+", "", previous_end)
                normalized_start = re.sub(r"[\s，。；;]+", "", current_start)
                if normalized_end not in normalized_start:
                    raise conflict(
                        f"分镜第 {index} 镜标记 continuous，但 start_state 未逐字承接"
                        "上一镜 end_state，已中止保存，避免人物姿态或持物瞬移"
                    )
            previous_scene_no = scene_no
            previous_shot = shot_data
        return warnings

    @staticmethod
    def _scene_budget_sec(scene: dict[str, Any]) -> float:
        """返回场次成片预算秒数：优先剧本预估时长，缺失时按对白与动作量估算。

        剧本阶段（screenplay.md）要求为每场填写 target_duration_sec；旧剧本
        没有该值时按「文本时长 + 动作句表演余量」兜底估算，保证密度控制
        不再退化为固定 8 镜。
        """
        for key in ("target_duration_sec", "estimated_duration_sec", "duration_sec"):
            raw = scene.get(key)
            if isinstance(raw, bool):
                continue
            if isinstance(raw, int | float) and raw > 0:
                return float(raw)
            if isinstance(raw, str):
                match = re.search(r"\d+(?:\.\d+)?", raw)
                if match and float(match.group()) > 0:
                    return float(match.group())
        dialogue_chars = 0
        for item in scene.get("dialogue") or []:
            if isinstance(item, dict):
                dialogue_chars += len(str(item.get("text") or ""))
        narration = scene.get("narration")
        if isinstance(narration, list):
            narration_chars = sum(len(str(item)) for item in narration)
        else:
            narration_chars = len(str(narration or ""))
        text_seconds = (dialogue_chars + narration_chars) / 2.5
        action_text = str(scene.get("action") or "").strip()
        action_sentences = [
            part for part in re.split(r"[。！？；;\n]", action_text) if part.strip()
        ]
        # 每个独立动作句给约 3 秒表演余量；封顶避免长段落虚高预算
        action_seconds = min(30.0, len(action_sentences) * 3.0)
        return max(15.0, text_seconds + action_seconds)

    @staticmethod
    def _shot_count_limits(budget: float) -> tuple[int, int]:
        """由场次预算换算分镜数区间：(建议下限, 硬上限)。

        下限必须用 ceil：单镜最长 MAX_SHOT_DURATION_SEC 秒，覆盖 budget 秒
        至少需要 ceil(budget / MAX) 镜。曾误用 floor，导致非 15 整数倍的预算
        被系统性少算 1 镜——例如 70 秒时 floor 得 4、+2 后上限 6，而实际最少
        就需要 5 镜，建立与收束的 2 镜余量被压成 1 镜；模型按 shot_extract.md
        第 7.2 条的 ceil 公式输出 7 镜，却被门禁按 6 拒绝。
        上限包含建立与收束各 1 镜的余量；与 shot_extract.md 第 7.2 条公式一致。
        """
        lower = max(1, math.ceil(budget / MAX_SHOT_DURATION_SEC))
        return lower, lower + 2

    @staticmethod
    def _group_dialogue_texts(texts: list[str], capacity: int) -> list[tuple[int, int, int]]:
        """按单镜承载上限把本场台词按顺序分组：返回 (起条号, 止条号, 组字数)。

        条边界优先于装箱最优：不同台词的文字不混进同一个分组，只有超出单镜
        上限的组才由保存流程按字数强制拆镜。容量非法时每条台词各自成组。
        """
        if capacity <= 0:
            return [(index, index, len(text)) for index, text in enumerate(texts, start=1)]
        groups: list[tuple[int, int, int]] = []
        start, chars = 1, 0
        for index, text in enumerate(texts, start=1):
            if chars + len(text) > capacity:
                if chars > 0:
                    groups.append((start, index - 1, chars))
                start, chars = index, 0
            chars += len(text)
        if chars > 0:
            groups.append((start, len(texts), chars))
        return groups

    @classmethod
    def _dialogue_shot_floor(cls, scene: dict[str, Any]) -> int:
        """本场对白在「单镜 15 秒」上限下至少需要的镜头数。

        容量按本场动作确定语速（纯对白 2.5 字/秒，含动作动词 1.6 字/秒），与
        `_split_dialogue_shot` 的拆镜口径一致：否则会出现「门禁按纯对白容量算出
        3 镜、拆分流程按动作语速实际拆出 5 镜」的自相矛盾，导致必然被拒。
        返回 0 表示本场没有对白。用于落实 shot_extract.md 第 7.2 条的
        「容量优先于预算」：剧本声明的成片时长装不下本场对白时，分镜数量
        上限不能再低于这个物理下限，否则模型怎么拆镜都会被保存门禁拒绝。
        """
        texts = [
            str(item.get("text") or "").strip()
            for item in scene.get("dialogue") or []
            if isinstance(item, dict)
        ]
        texts = [text for text in texts if text]
        if not texts:
            return 0
        capacity = max(
            1,
            ShotOutput.dialogue_capacity_for(
                MAX_SHOT_DURATION_SEC,
                scene.get("action"),
            ),
        )
        return sum(
            max(1, math.ceil(group_chars / capacity))
            for _start, _end, group_chars in cls._group_dialogue_texts(texts, capacity)
        )

    @classmethod
    def _scene_shot_upper_limit(cls, scene: dict[str, Any]) -> int:
        """本场分镜数量硬上限：取预算上限与对白容量下限中的较大者。"""
        _, budget_upper = cls._shot_count_limits(cls._scene_budget_sec(scene))
        return max(budget_upper, cls._dialogue_shot_floor(scene))

    @classmethod
    def _build_shot_budget_table(cls, scenes: list[dict[str, Any]] | None) -> str:
        """生成给模型的每场分镜数量目标表（user_prompt 用）。"""
        if not scenes:
            return ""
        lines: list[str] = []
        for scene in scenes:
            try:
                scene_no = int(scene.get("scene_no") or 0)
            except (TypeError, ValueError):
                scene_no = 0
            budget = cls._scene_budget_sec(scene)
            _, budget_upper = cls._shot_count_limits(budget)
            allowed = cls._scene_shot_upper_limit(scene)
            note = ""
            if allowed > budget_upper:
                # 容量优先于预算：声明时长装不下本场对白时，直接把放宽后的
                # 上限交给模型，避免模型为凑预算压缩台词后仍被门禁拒绝。
                chars = ShotOutput.dialogue_char_count(scene.get("dialogue"))
                note = (
                    f"（本场对白共 {chars} 字，纯对白约 {math.ceil(chars / 2.5)} 秒，"
                    f"按单镜 15 秒/37 字上限最少需要 {allowed} 个对白镜头，"
                    "容量优先于预算，上限已按对白容量放宽）"
                )
            lines.append(
                f"- 场次 {scene_no}：本场预估约 {budget:g} 秒 → "
                f"分镜数量建议不超过 {allowed} 个{note}"
            )
        return (
            "每场分镜数量目标表（优先遵守；为保留完整剧情可超出，系统会提示复核）：\n"
            + "\n".join(lines)
        )

    @staticmethod
    def _validate_scene_shot_density(
        scenes: list[dict[str, Any]] | None,
        shots: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """按每场成片预算检查镜头密度，超出时警告但不丢弃完整剧情。

        对白容量优先于预算（shot_extract.md 第 7.2 条）：本场对白按单镜
        15 秒/37 字折算出的最少镜头数高于预算上限时，上限取对白容量下限，
        并给出「剧本声明时长偏短」的警告，而不是中止保存——否则模型永远
        拿不到「既装得下台词、又不超预算」的解，重试只会反复失败。
        返回的警告由调用方并入任务警告。
        """
        warnings: list[dict[str, Any]] = []
        if not scenes:
            return warnings
        shots_by_scene: dict[int, list[dict[str, Any]]] = {}
        # 同上：避免遮蔽 shot 表对象。
        for shot_data in shots:
            try:
                scene_no = int(shot_data.get("scene_no") or 0)
            except (TypeError, ValueError):
                continue
            shots_by_scene.setdefault(scene_no, []).append(shot_data)
        for scene in scenes:
            try:
                scene_no = int(scene.get("scene_no") or 0)
            except (TypeError, ValueError):
                continue
            scene_shots = shots_by_scene.get(scene_no, [])
            if not scene_shots:
                continue
            budget = ShotService._scene_budget_sec(scene)
            budget_lower, budget_upper = ShotService._shot_count_limits(budget)
            allowed = ShotService._scene_shot_upper_limit(scene)
            if len(scene_shots) > allowed:
                detail = (
                    f"场次 {scene_no} 返回 {len(scene_shots)} 个分镜，超过本场 {budget:g} "
                    f"秒预算建议的 {allowed} 个"
                )
                suggestions = ShotService._dialogue_grouping_suggestions(detail, [scene])
                advice = suggestions[0] if suggestions else "请复核是否存在可安全合并的重复镜头。"
                warnings.append(
                    {
                        "scene_no": scene_no,
                        "message": (
                            f"{detail}；为避免丢失对白、动作或叙事边界，已保留全部分镜。"
                            f"{advice}"
                        ),
                    }
                )
            durations = [
                float(shot_data.get("duration_sec") or 0)
                for shot_data in scene_shots
            ]
            if budget >= 30 and durations and all(duration > 0 for duration in durations):
                total_duration = sum(durations)
                minimum_duration = budget * 0.75
                if total_duration < minimum_duration:
                    # 只提示不中止：镜头数量上限由上面的 allowed 把守；总时长偏短
                    # 常常来自模型把动作写进 video_prompt 或时长标注保守，若按密度
                    # 冲突重试会收到「合并」指令（越合并越短），方向相反。
                    warnings.append(
                        {
                            "scene_no": scene_no,
                            "message": (
                                f"场次 {scene_no} 的分镜总时长仅 {total_duration:g} 秒，"
                                f"低于本场 {budget:g} 秒预算的 75%（{minimum_duration:g} 秒）；"
                                "已保留当前分镜，请检查是否有剧情动作遗漏或时长标注偏短。"
                            ),
                        }
                    )
            if len(scene_shots) < budget_lower:
                warnings.append(
                    {
                        "scene_no": scene_no,
                        "message": (
                            f"场次 {scene_no} 返回 {len(scene_shots)} 个分镜，低于本场 {budget:g} "
                            f"秒预算推荐的最少镜头数（{budget_lower} 个），可能遗漏动作。"
                        ),
                    }
                )
            floor = ShotService._dialogue_shot_floor(scene)
            if floor > budget_upper:
                chars = ShotOutput.dialogue_char_count(scene.get("dialogue"))
                capacity = max(
                    1,
                    ShotOutput.dialogue_capacity_for(
                        MAX_SHOT_DURATION_SEC,
                        scene.get("action"),
                    ),
                )
                warnings.append(
                    {
                        "scene_no": scene_no,
                        "message": (
                            f"场次 {scene_no} 的 {budget:g} 秒预算装不下本场对白"
                            f"（{chars} 字，纯对白约 {math.ceil(chars / 2.5)} 秒）：按单镜 "
                            f"15 秒/{capacity} 字上限最少需要 {floor} 个对白镜头，"
                            f"本场分镜上限已按对白容量放宽到 {allowed} 个；"
                            "建议在剧本阶段精简对白或提高该场 target_duration_sec。"
                        ),
                    }
                )
        return warnings

    @staticmethod
    def _dialogue_grouping_suggestions(
        detail: str,
        scenes: list[dict[str, Any]] | None,
    ) -> list[str]:
        """为密度门禁拒绝的场次计算对白分组的确定性建议。

        按纯对白 15 秒承载上限（2.5 字/秒 → 37 字）分组剧本对白，输出
        「第1-3条（25字，约10秒）」式分组，让模型拿到可直接执行的合并方案，
        而不是继续输出一个对白回合一个镜头。超出单镜上限的组按强制拆镜后的
        镜头数计入总数，避免给出「52 字 1 镜」这类保存流程必然拆镜、模型无法
        达成的方案；对白镜头占满上限时明确要求动作节拍并入对白镜头。
        上限取「预算上限与对白容量下限」的较大者：剧本声明的时长装不下对白
        时，模型按对白容量拆分即可达成，不会再被要求压缩台词。
        """
        failing_scene_nos = {
            int(match.group(1)) for match in re.finditer(r"场次\s*(\d+)", detail or "")
        }
        capacity = max(1, ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, ""))
        result: list[str] = []
        for scene in scenes or []:
            try:
                scene_no = int(scene.get("scene_no") or 0)
            except (TypeError, ValueError):
                continue
            if failing_scene_nos and scene_no not in failing_scene_nos:
                continue
            texts = [
                str(item.get("text") or "").strip()
                for item in scene.get("dialogue") or []
                if isinstance(item, dict)
            ]
            texts = [text for text in texts if text]
            if not texts:
                continue
            allowed = ShotService._scene_shot_upper_limit(scene)
            groups = ShotService._group_dialogue_texts(texts, capacity)
            total = sum(len(text) for text in texts)
            # 超过 37 字单镜上限的组会被保存流程强制拆镜（ceil(字数/37) 镜），
            # 对白实际占用的镜头数必须按拆镜后计算：否则给模型的方案声称
            # 「52 字 1 个镜头」不可执行，模型照做后仍会被门禁拒绝。
            effective = sum(
                max(1, math.ceil(group_chars / capacity))
                for _group_start, _group_end, group_chars in groups
            )
            group_texts: list[str] = []
            for group_start, group_end, group_chars in groups:
                if group_chars > capacity:
                    pieces = math.ceil(group_chars / capacity)
                    if group_start == group_end:
                        group_texts.append(
                            f"第{group_start}条（{group_chars}字，超出单镜上限，"
                            f"保存时自动拆为{pieces}镜）"
                        )
                    else:
                        group_texts.append(
                            f"第{group_start}-{group_end}条（{group_chars}字，超出单镜上限，"
                            f"保存时自动拆为{pieces}镜）"
                        )
                    continue
                seconds = max(
                    MIN_SHOT_DURATION_SEC,
                    min(MAX_SHOT_DURATION_SEC, math.ceil(group_chars / 2.5)),
                )
                if group_start == group_end:
                    group_texts.append(f"第{group_start}条（{group_chars}字，约{seconds}秒）")
                else:
                    group_texts.append(
                        f"第{group_start}-{group_end}条（{group_chars}字，约{seconds}秒）"
                    )
            # 对白镜头已占满预算时，动作节拍再单独成镜必然再次超预算：
            # 必须明确要求并入对白镜头，否则模型按「或单独成镜」执行还会失败。
            if effective >= allowed:
                action_hint = (
                    "动作节拍必须并入上述对白镜头的 video_prompt，不得单独成镜，"
                    f"总镜头数不得超过 {allowed} 个"
                )
            else:
                action_hint = (
                    f"动作节拍并入这些镜头或单独成镜，但总镜头数不得超过 {allowed} 个"
                )
            result.append(
                f"- 场次 {scene_no}：共 {len(texts)} 条对白（{total} 字），按顺序合并为 "
                f"{effective} 个纯对白镜头："
                + "；".join(group_texts)
                + f"；{action_hint}。"
            )
        return result

    @staticmethod
    def _quality_warnings_for_shots(
        shots: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        warnings: list[dict[str, Any]] = []
        for shot_data in shots:
            try:
                checked = ShotOutput.model_validate(shot_data)
            except ValidationError:
                continue
            for message in checked.quality_warnings():
                warnings.append({"shot_no": checked.shot_no, "message": message})
        return warnings

    @staticmethod
    def _validate_extracted_dialogue_capacity(shots: list[dict[str, Any]]) -> None:
        for shot_data in shots:
            warning = ShotOutput.dialogue_duration_warning_for(
                shot_data.get("dialogue", []),
                float(shot_data.get("duration_sec") or 0),
                str(shot_data.get("action") or ""),
            )
            if warning:
                raise conflict(
                    f"分镜 {shot_data.get('shot_no', '')} 的对白无法在单镜5-15秒内承载：{warning}"
                )

    @staticmethod
    def _collect_extraction_result(
        output: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """把 provider 返回的分镜结果统一成 dict 列表，并收集质量警告。

        output.shots 在真实链路是 ShotOutput 列表，测试替身里可能是 dict 列表，
        这里两种都兼容；无法解析的项保留原 dict 交给 _save_extracted 处理。
        """
        raw_shots = output.shots
        if isinstance(raw_shots, dict):
            raw_shots = raw_shots.get("shots", [])
        shots: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        for item in raw_shots:
            checked = item if isinstance(item, ShotOutput) else None
            if isinstance(item, dict):
                shots.append(dict(item))
                if checked is None:
                    try:
                        checked = ShotOutput.model_validate(item)
                    except ValidationError:
                        continue
            elif checked is not None:
                shots.append(checked.model_dump(mode="json"))
            else:
                continue
            for message in checked.quality_warnings():
                warnings.append({"shot_no": checked.shot_no, "message": message})
        return shots, warnings

    def _asset_catalog(self, project_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        with self.database.engine.connect() as connection:
            for row in connection.execute(
                select(
                    asset.c.id,
                    asset.c.asset_type,
                    asset.c.name,
                    asset.c.profile_json,
                    asset.c.importance,
                ).where(asset.c.project_id == project_id)
            ):
                profile = json_loads(row.profile_json, {})
                result.append(
                    {
                        "id": row.id,
                        "asset_type": row.asset_type,
                        "name": row.name,
                        "concept": profile.get("concept", ""),
                        "aliases": profile.get("aliases", []),
                        "source_refs": profile.get("source_refs", []),
                        "importance": row.importance,
                    }
                )
        return result

    def _unmatched_scene_names(
        self,
        scenes: list[dict[str, Any]],
        asset_lookup: dict[str, Any],
    ) -> list[tuple[Any, str]]:
        """剧本场次名中无法按名称/别名解析到场景素材的列表。

        分镜提示词要求 scene_name 逐字沿用剧本场次名，后端按该名称（含别名）
        绑定场景素材。若剧本阶段没有素材库锚定而生成了桥段标题（例如
        「坐错桌」），这里会在调用模型前就拦截，而不是等模型输出后整批失败。
        """
        result: list[tuple[Any, str]] = []
        for scene in scenes or []:
            scene_name = str(scene.get("scene_name") or "").strip()
            if not scene_name:
                result.append((scene.get("scene_no"), "未提供场景名称"))
                continue
            if not self._resolve_scene_asset_id(asset_lookup["scene"], scene_name):
                result.append((scene.get("scene_no"), scene_name))
        return result

    @staticmethod
    def _normalize_asset_label(value: str) -> str:
        return normalize_label(value)

    def _asset_lookup(self, project_id: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {
            "character": {
                "asset_type": "character",
                "ids": set(),
                "names": {},
                "primary": {},
                "exact": {},
                "normalized": {},
            },
            "scene": {
                "asset_type": "scene",
                "ids": set(),
                "names": {},
                "primary": {},
                "exact": {},
                "normalized": {},
            },
            "prop": {
                "asset_type": "prop",
                "ids": set(),
                "names": {},
                "primary": {},
                "exact": {},
                "normalized": {},
                "ignore_possessive": True,
            },
        }
        for current in self._asset_catalog(project_id):
            lookup = result[current["asset_type"]]
            lookup["ids"].add(current["id"])
            lookup["names"][current["id"]] = current["name"]
            lookup["primary"].setdefault(current["name"], set()).add(current["id"])
            aliases = current.get("aliases", [])
            labels = [
                current["name"],
                *(aliases if isinstance(aliases, list) else []),
            ]
            for label in labels:
                if not isinstance(label, str) or not label.strip():
                    continue
                lookup["exact"].setdefault(label, set()).add(current["id"])
                normalized = self._normalize_asset_label(label)
                if normalized:
                    lookup["normalized"].setdefault(normalized, set()).add(current["id"])
                    if lookup.get("ignore_possessive"):
                        without_possessive = normalized.replace("的", "")
                        if without_possessive:
                            lookup["normalized"].setdefault(
                                without_possessive, set()
                            ).add(current["id"])
        return result

    def _resolve_scene_asset_id(
        self,
        lookup: dict[str, Any],
        name: str,
    ) -> str | None:
        """场景绑定只接受完整名称或明确别名，括号内容同样属于名称。

        不同视觉空间不能仅凭子串包含共用同一场景素材（见
        test_resolve_scene_name_rejects_containment_without_explicit_alias）。
        标点归一化已并入 `names_match`，这里直接复用统一口径。
        """
        return self._resolve_asset_name(lookup, name)

    def _resolve_asset_name_fuzzy(
        self,
        lookup: dict[str, Any],
        name: str,
    ) -> str | None:
        """带容错与空间主干归一的素材名称模糊解析。"""
        # 1. 优先常规标准解析
        resolved = self._resolve_asset_name(lookup, name)
        if resolved:
            return resolved

        # 2. 剥离括号说明与空间修饰词后再试
        cleaned = self._normalize_asset_label(re.sub(r"[\(（].*?[\)）]", "", name))
        if not cleaned:
            return None

        # 查找完全包含或被包含的唯一素材
        candidates: set[str] = set()
        for norm_key, ids in lookup["normalized"].items():
            norm_clean = self._normalize_asset_label(re.sub(r"[\(（].*?[\)）]", "", norm_key))
            if cleaned == norm_clean or cleaned in norm_clean or norm_clean in cleaned:
                candidates.update(ids)

        if len(candidates) == 1:
            return next(iter(candidates))
        return None

    def _resolve_asset_name(
        self,
        lookup: dict[str, Any],
        name: str,
    ) -> str | None:
        """按名称/别名确定性解析素材，口径与素材审计的 `names_match` 完全一致。

        命中多个素材时返回 None：名称有歧义时宁可不绑定，也不臆断。
        """
        if not str(name or "").strip():
            return None
        primary = lookup["primary"].get(name, set())
        if len(primary) == 1:
            return next(iter(primary))
        exact = lookup["exact"].get(name, set())
        if len(exact) == 1:
            return next(iter(exact))
        matched = self._match_asset_candidates(lookup, name)
        if len(matched) == 1:
            return next(iter(matched))
        return None

    @staticmethod
    def _match_asset_candidates(lookup: dict[str, Any], name: str) -> set[str]:
        """名称在该素材桶中命中的全部素材 ID。

        命中 0 个是「素材库没有这个对象」，命中 2 个以上是「名称有歧义」，
        两者都不绑定，但用户需要区分处理，因此单独暴露候选集。
        """
        if not str(name or "").strip():
            return set()
        asset_type = lookup.get("asset_type")
        matched: set[str] = set()
        for label, ids in lookup["exact"].items():
            if names_match(name, label, asset_type):
                matched.update(ids)
        return matched

    # 模型抄写长随机 ID 时偶发截断/改字符（实测：32 位 hex 尾部被抄成 30 位）。
    # uuid4 素材 ID 两两距离集中在 28 以上，编辑距离 ≤6 且目录内唯一候选时，
    # 只可能是同一 ID 的抄写损坏，绝无误配风险。
    _ASSET_ID_REPAIR_DISTANCE = 6

    @staticmethod
    def _edit_distance_within(left: str, right: str, limit: int) -> bool:
        """判断两字符串编辑距离是否 ≤ limit，整行超限即剪枝返回。"""
        if abs(len(left) - len(right)) > limit:
            return False
        previous = list(range(len(right) + 1))
        for i, left_char in enumerate(left, start=1):
            current = [i] + [0] * len(right)
            for j, right_char in enumerate(right, start=1):
                current[j] = min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left_char != right_char),
                )
            if min(current) > limit:
                return False
            previous = current
        return previous[len(right)] <= limit

    def _repair_near_miss_asset_id(
        self,
        lookup: dict[str, Any],
        provided_id: str | None,
    ) -> str | None:
        """修复模型抄错的素材 ID：仅当目录中存在唯一高度相似的真实 ID 时纠正。

        抄写损坏的 ID（截断/改字符）落在真实 ID 的极近邻域内；凭空编造的 ID
        不会恰好贴近任何真实 uuid ID。无候选（真编造）或多候选（有歧义）时
        原样返回，维持「提供 ID 却解析不到 = 硬错误」的既有语义。
        """
        if not provided_id or provided_id in lookup["ids"]:
            return provided_id
        candidates = [
            real_id
            for real_id in lookup["ids"]
            if self._edit_distance_within(provided_id, real_id, self._ASSET_ID_REPAIR_DISTANCE)
        ]
        if len(candidates) == 1:
            repaired = candidates[0]
            logger.warning(
                "素材 ID 疑似模型抄写错误，已按目录唯一相近 ID 修复：%s -> %s",
                provided_id,
                repaired,
            )
            return repaired
        return provided_id

    def _resolve_asset_id(
        self,
        lookup: dict[str, Any],
        *,
        provided_id: str | None,
        name: str,
    ) -> str | None:
        """解析单个素材绑定：双向校验 ID 与名称一致性。

        当同时提供 ID 与名称时：
        1. 若名称解析出素材 A，且 ID 指向不同素材 B，以名称为准（修正模型填错 ID 幻觉）；
        2. 若名称无法匹配任何素材，即使 ID 有效也拒绝绑定，避免合法 ID 指向错误语义；
        3. 只有存量任务完全没有名称时，才兼容显式有效 ID。
        """
        provided_id = self._repair_near_miss_asset_id(lookup, provided_id)
        valid_id = provided_id if (provided_id and provided_id in lookup["ids"]) else None
        name_resolved_id = self._resolve_asset_name(lookup, name) if name else None

        if valid_id and name_resolved_id:
            if valid_id == name_resolved_id:
                return valid_id
            # 语义名称能明确匹配到某素材，但模型提供了冲突 ID：优先以语义名称为准（纠正 ID 幻觉）
            return name_resolved_id
        if name_resolved_id:
            return name_resolved_id
        if valid_id:
            return valid_id
        return None

    def _resolve_asset_ids(
        self,
        lookup: dict[str, Any],
        *,
        provided_ids: list[str],
        names: list[str],
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """按名称确定性解析素材；仅兼容无名称的旧任务显式 ID。

        返回 (已解析 ID, 未匹配名字, 歧义名字, 无法解析的显式 ID)：
        - 未匹配名字只是提示性信息（律师/前台这类一次性角色、不在素材库的小道具
          仍应保留在分镜文本里，不阻断保存，也不创建占位素材）；
        - 歧义名字同时命中多个素材（如素材库并存「顾珩的马克杯」与「苏棠的马克杯」，
          分镜只写了「马克杯」），同样不绑定，但必须让用户看见——否则一个已建档的
          关键道具会静默丢失绑定；
        - 显式 ID 解析不到才是硬错误（模型编造或抄坏了素材 ID）。
        """
        resolved: list[str] = []
        unmatched_names: list[str] = []
        ambiguous_names: list[str] = []
        unresolved_ids: list[str] = []

        # 新协议下模型只输出 canonical name / aliases。只要存在名字就完全忽略
        # provided_ids，避免一个字符的 ID 抄写幻觉使整章在最终保存阶段失败。
        for name in names:
            name_id = self._resolve_asset_name(lookup, name)
            if name_id:
                resolved.append(name_id)
            elif len(self._match_asset_candidates(lookup, name)) > 1:
                if name not in ambiguous_names:
                    ambiguous_names.append(name)
            elif name not in unmatched_names:
                unmatched_names.append(name)

        # 兼容旧任务：没有名字时才接受显式 ID；无效 ID 继续返回为硬错误。
        if not names:
            for item in dict.fromkeys(provided_ids):
                repaired = self._repair_near_miss_asset_id(lookup, item)
                if repaired in lookup["ids"]:
                    resolved.append(repaired)
                elif item not in unresolved_ids:
                    unresolved_ids.append(item)

        return (
            list(dict.fromkeys(resolved)),
            unmatched_names,
            ambiguous_names,
            unresolved_ids,
        )

    @staticmethod
    def _ambiguity_detail(lookup: dict[str, Any], name: str) -> str:
        """歧义名字命中的素材名，用于生成可操作的告警。"""
        names = lookup.get("names", {})
        return "、".join(
            sorted(
                names.get(asset_id, asset_id)
                for asset_id in ShotService._match_asset_candidates(lookup, name)
            )
        )

    def _save_extracted(
        self,
        current_chapter: dict[str, Any],
        source_type: str,
        input_data: dict[str, Any],
        extracted_shots: list[dict[str, Any]],
        quality_warnings: list[dict[str, Any]] | None = None,
        *,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        project_id = current_chapter["project_id"]
        chapter_id = current_chapter["id"]
        scope_scene = input_data.get("scene_no") if input_data.get("scope") == "scene" else None
        if not extracted_shots and scope_scene is None:
            raise bad_request("提取结果为空，已保留现有分镜，未做覆盖删除")
        # 素材查找按项目（全书共用），分镜落库按章节
        asset_lookup = self._asset_lookup(project_id)
        self._synchronize_named_asset_mentions(extracted_shots, asset_lookup)
        expected_sig = input_data.get("expected_source_signature")
        current_sig = self._source_signature(current_chapter, source_type)
        if expected_sig and expected_sig != current_sig:
            raise conflict(
                "剧本在分镜生成期间发生变化，已中止保存；请基于最新确认剧本重新提取"
            )
        source_signature = current_sig
        normalized: list[dict[str, Any]] = []
        binding_errors: list[str] = []
        binding_warnings: list[dict[str, Any]] = []
        for extracted in extracted_shots:
            item = dict(extracted)
            scene_no = item.pop("scene_no", None)
            source_ref = item.pop("source_ref", "")
            if scene_no:
                source_ref = re.sub(r"^scene:\d+\|?", "", source_ref)
                source_ref = f"scene:{scene_no}|{source_ref}"
            scene_name = item.pop("scene_name", "")
            # missing_assets 是提取阶段供补素材流程使用的临时字段，不落库
            item.pop("missing_assets", None)
            item.pop("coverage_refs", None)
            scene_asset_id = self._resolve_asset_id(
                asset_lookup["scene"],
                provided_id=item.pop("scene_asset_id", None),
                name=scene_name,
            )
            if not scene_asset_id and scene_name:
                scene_asset_id = self._resolve_scene_asset_id(
                    asset_lookup["scene"],
                    scene_name,
                )
            character_names = item.pop("character_names", [])
            provided_character_ids = item.pop("character_asset_ids", [])
            (
                character_ids,
                unmatched_characters,
                ambiguous_characters,
                unresolved_character_ids,
            ) = self._resolve_asset_ids(
                asset_lookup["character"],
                provided_ids=provided_character_ids,
                names=character_names,
            )
            prop_names = item.pop("prop_names", [])
            provided_prop_ids = item.pop("prop_asset_ids", [])
            # 道具是否"关键"以是否已在素材库建档为准：素材库里存在即绑定。
            # 通用词库（is_critical_prop）只用于决定「解析不到的名字」要不要告警，
            # 不能反过来否决一个已经建档的道具素材（否则素材名叫「马克杯」
            # 这类通用词时会被静默丢弃，且不产生任何警告）。
            (
                prop_ids,
                unresolved_prop_names,
                ambiguous_props,
                unresolved_prop_ids,
            ) = self._resolve_asset_ids(
                asset_lookup["prop"],
                provided_ids=provided_prop_ids,
                names=prop_names,
            )
            # 完全没匹配上的普通日常物品（手机、纸袋）不值得打扰用户；
            # 但歧义（命中多个素材）一定要报——那是已建档素材绑定失败。
            unmatched_props = [
                name for name in unresolved_prop_names if is_critical_prop(str(name))
            ]
            shot_label = item.get("shot_no", len(normalized) + 1)
            self._validate_duration(item.get("duration_sec"))
            self._validate_dialogue_duration(
                item.get("dialogue", []),
                item.get("duration_sec"),
                item.get("action", ""),
            )
            if not scene_asset_id:
                binding_errors.append(
                    f"分镜 {shot_label} 未匹配到场景素材：{scene_name or '未提供场景名称'}"
                )
            if unresolved_character_ids:
                binding_errors.append(
                    f"分镜 {shot_label} 提供了无法解析的角色素材 ID："
                    + "、".join(unresolved_character_ids)
                )
            if unresolved_prop_ids:
                binding_errors.append(
                    f"分镜 {shot_label} 提供了无法解析的物品素材 ID："
                    + "、".join(unresolved_prop_ids)
                )
            # 纯名字未匹配只降级为警告：临时角色/未登记小道具要继续保留在分镜文本中，
            # 不阻断保存，也不为它们创建占位素材。
            if unmatched_characters:
                binding_warnings.append(
                    {
                        "scene_no": scene_no or 0,
                        "message": (
                            f"分镜角色名未匹配到素材库（分镜 {shot_label}）："
                            + "、".join(unmatched_characters)
                            + "；已保留在分镜文本中，不创建占位素材。"
                        ),
                    }
                )
            if unmatched_props:
                binding_warnings.append(
                    {
                        "scene_no": scene_no or 0,
                        "message": (
                            f"分镜物品名未匹配到素材库（分镜 {shot_label}）："
                            + "、".join(unmatched_props)
                            + "；已保留在分镜文本中，不创建占位素材。"
                        ),
                    }
                )
            for asset_type_label, ambiguous_names, ambiguous_lookup in (
                ("角色", ambiguous_characters, asset_lookup["character"]),
                ("物品", ambiguous_props, asset_lookup["prop"]),
            ):
                for ambiguous_name in ambiguous_names:
                    binding_warnings.append(
                        {
                            "scene_no": scene_no or 0,
                            "message": (
                                f"分镜{asset_type_label}名「{ambiguous_name}」"
                                f"同时匹配多个素材（分镜 {shot_label}）："
                                + self._ambiguity_detail(ambiguous_lookup, ambiguous_name)
                                + "；名称有歧义，已跳过绑定。"
                                "请合并重复素材，或在分镜中改用唯一名称。"
                            ),
                        }
                    )
            if not str(item.get("frame_description") or "").strip():
                st = str(item.get("start_state") or "").strip()
                act = str(item.get("action") or "").strip()
                item["frame_description"] = f"{st}；{act}" if st and act else (st or act)
            semantic = {
                "source_type": source_type,
                "source_ref": source_ref,
                "scene_asset_id": scene_asset_id,
                "character_ids": character_ids,
                "prop_ids": prop_ids,
                **item,
                "image_prompt_override": "",
                "video_prompt_override": "",
                # LLM 未给出时兜底：该列 NOT NULL，且默认不引用上一镜末帧
                "transition_from_prev": item.get("transition_from_prev") or "scene_change",
                "reference_bindings": [],
                "status": "ready",
            }
            semantic["reference_bindings"], _ = self._current_reference_bindings(semantic)
            normalized.append(semantic)
        if binding_errors:
            raise bad_request(
                "分镜素材绑定失败："
                + "；".join(binding_errors)
                + "。请先补齐对应素材，或重新提取分镜。"
            )
        scope_scene = input_data.get("scene_no") if input_data.get("scope") == "scene" else None
        now = utc_now()
        obsolete_paths: list[str] = []
        with self.database.engine.begin() as connection:
            if job_id and getattr(self.jobs, "repository", None) is not None:
                task_status = connection.execute(
                    select(job.c.status).where(job.c.id == job_id)
                ).scalar_one_or_none()
                if task_status not in NON_TERMINAL_STATUSES:
                    raise _ShotExtractionCancelled("分镜提取任务已终止，取消保存")
            if expected_sig and source_type == "screenplay":
                latest = connection.execute(
                    select(
                        screenplay.c.own_signature,
                        screenplay.c.status,
                        screenplay.c.source_signature,
                        screenplay.c.source_review_signature,
                        chapter.c.source_signature.label("chapter_source_signature"),
                    ).join(chapter, chapter.c.id == screenplay.c.chapter_id)
                    .where(screenplay.c.chapter_id == chapter_id)
                ).first()
                if latest is None or latest.source_signature != latest.chapter_source_signature:
                    raise conflict("原文已变化，剧本已过期，已中止分镜保存；请重新确认剧本")
                if latest.status != "confirmed" or latest.own_signature != expected_sig:
                    raise conflict("剧本在分镜生成期间发生变化，已中止保存；请重新提取")
                if latest.source_review_signature != screenplay_review_signature(
                    latest.source_signature, latest.own_signature,
                ):
                    raise conflict("剧本剧情复核已失效，请重新确认后再提取")
            existing_rows = connection.execute(
                select(shot).where(shot.c.chapter_id == chapter_id).order_by(shot.c.shot_order)
            ).all()
            if scope_scene is None:
                selected_existing = list(existing_rows)
            else:
                prefix = f"scene:{scope_scene}|"
                selected_existing = [
                    row for row in existing_rows if row.source_ref.startswith(prefix)
                ]
            selected_ids = {row.id for row in selected_existing}
            reviewed_neighbors = input_data.get("reviewed_neighbors", {})
            if reviewed_neighbors:
                current_neighbors = {
                    row.id: row.revision for row in existing_rows if row.id in reviewed_neighbors
                }
                if current_neighbors != reviewed_neighbors:
                    raise conflict("相邻分镜在剧情复核期间已被修改，已中止保存；请重新提取")
            expected_shots = input_data.get("expected_shots")
            if expected_shots is not None:
                actual_shots = [
                    {"id": row.id, "revision": row.revision, "shot_order": row.shot_order}
                    for row in selected_existing
                ]
                if actual_shots != expected_shots:
                    raise conflict("分镜在提取排队或生成期间已被修改，已保留当前分镜；请重新提取")
                if scope_scene is not None and normalized:
                    # 保存前复核单场两端的最新边界，避免前后场在生成期间被编辑。
                    previous = next((
                        row for row in reversed(existing_rows)
                        if 0 < (self._scene_no(row.source_ref) or 0) < scope_scene
                    ), None)
                    following = next((
                        row for row in existing_rows
                        if (self._scene_no(row.source_ref) or 0) > scope_scene
                    ), None)
                    boundary_shots = [
                        {**item, "scene_no": self._scene_no(item["source_ref"])}
                        for item in normalized
                    ]
                    self._validate_extracted_continuity(
                        boundary_shots, repair=False,
                        previous_shot=self._decode(dict(previous._mapping)) if previous else None,
                    )
                    if following is not None and following.transition_from_prev == "continuous":
                        self._validate_extracted_continuity(
                            [self._decode(dict(following._mapping))], repair=False,
                            previous_shot=boundary_shots[-1],
                        )
            self._ensure_no_active_jobs(
                connection,
                selected_ids,
            )
            self._invalidate_media_for_shots(connection, selected_ids)
            temporary_start = self._temporary_number_start(connection, chapter_id)
            saved_ids: list[str] = []
            for index, semantic in enumerate(normalized):
                record_id = (
                    selected_existing[index].id
                    if index < len(selected_existing)
                    else new_id("shot")
                )
                values: dict[str, Any] = {
                    "source_signature": source_signature,
                    "own_signature": self._signature(semantic),
                    "status": "ready",
                    "updated_at": now,
                }
                for key in _SIGNATURE_FIELDS:
                    column = _JSON_FIELDS.get(key, key)
                    if column in shot.c:
                        value = semantic.get(key)
                        values[column] = (
                            json_dumps(value or []) if column.endswith("_json") else value
                        )
                if index < len(selected_existing):
                    # 乐观锁：只覆盖保存期间 revision 未变化的既有分镜，
                    # 避免并发编辑被静默覆盖。
                    values["revision"] = selected_existing[index].revision + 1
                    result = connection.execute(
                        update(shot)
                        .where(
                            shot.c.id == record_id,
                            shot.c.revision == selected_existing[index].revision,
                        )
                        .values(**values)
                    )
                    if result.rowcount != 1:
                        raise conflict(
                            f"分镜 {selected_existing[index].shot_no} 已被并发修改，"
                            "已中止保存；请刷新后重新提取"
                        )
                else:
                    connection.execute(
                        insert(shot).values(
                            id=record_id,
                            project_id=project_id,
                            chapter_id=chapter_id,
                            shot_no=temporary_start + index,
                            shot_order=temporary_start + index,
                            revision=1,
                            created_at=now,
                            **values,
                        )
                    )
                saved_ids.append(record_id)
            obsolete = selected_existing[len(normalized) :]
            if obsolete:
                obsolete_paths = self._media_paths(connection, [row.id for row in obsolete])
                obsolete_ids = {row.id for row in obsolete}
                obsolete_keyframe_ids = set(
                    connection.execute(
                        select(keyframe_version.c.id).where(
                            keyframe_version.c.shot_id.in_(obsolete_ids)
                        )
                    ).scalars()
                )
                self._remove_previous_keyframe_bindings(
                    connection,
                    project_id=project_id,
                    keyframe_ids=obsolete_keyframe_ids,
                )
                connection.execute(delete(shot).where(shot.c.id.in_([row.id for row in obsolete])))
            ordered_ids: list[str] = []
            if scope_scene is None:
                ordered_ids = saved_ids
            else:
                selected_set = {row.id for row in selected_existing}
                inserted = False
                for row in existing_rows:
                    if not inserted and (self._scene_no(row.source_ref) or 0) > scope_scene:
                        ordered_ids.extend(saved_ids)
                        inserted = True
                    if row.id in selected_set:
                        if not inserted:
                            ordered_ids.extend(saved_ids)
                            inserted = True
                        continue
                    ordered_ids.append(row.id)
                if not inserted:
                    ordered_ids.extend(saved_ids)
            self._renumber(connection, chapter_id, ordered_ids)
        # 事务已提交，文件清理失败只记日志，不让 500 掩盖已保存的分镜
        for path in obsolete_paths:
            try:
                file_service.delete_file(project_id, path)
            except (FileServiceError, OSError) as exc:
                logger.warning("覆盖分镜后删除废弃媒体文件失败：%s（%s）", path, exc)
        return {
            "shot_ids": saved_ids,
            "count": len(saved_ids),
            "warnings": [*(quality_warnings or []), *binding_warnings],
        }

    def _current_reference_bindings(
        self, current: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        bindings: list[dict[str, Any]] = []
        warnings: list[str] = []
        requested = [
            (current.get("scene_asset_id"), "scene_layout"),
            *((item, "character_identity") for item in current["character_ids"]),
            *((item, "prop_identity") for item in current["prop_ids"]),
        ]
        with self.database.engine.connect() as connection:
            for asset_id, role in requested:
                if not asset_id:
                    continue
                image_id = self._current_binding_image_id(
                    connection, current, asset_id, role
                )
                if image_id:
                    bindings.append(
                        {
                            "role": role,
                            "asset_id": asset_id,
                            "asset_image_id": image_id,
                        }
                    )
                else:
                    warnings.append(f"素材 {asset_id} 缺少当前参考图，将使用纯文字降级")
        return bindings, warnings

    @staticmethod
    def _current_binding_image_id(
        connection: Any,
        current: dict[str, Any],
        asset_id: str,
        role: str,
    ) -> str | None:
        """取素材绑定的参考图 id：当前素材图（is_current=1 的最新完成版本）。

        素材图统一作为图生图参考，不再区分设定展板与干净参考图。
        """
        return connection.execute(
            select(asset_image.c.id)
            .where(
                asset_image.c.asset_id == asset_id,
                asset_image.c.is_current.is_(True),
                asset_image.c.status == "completed",
            )
            .order_by(asset_image.c.version_no.desc())
        ).scalar()

    def _prev_keyframe_binding(self, current: dict[str, Any]) -> dict[str, Any] | None:
        """查询上一镜的已完成关键帧，返回 previous_keyframe binding；无则返回 None。

        结果不写库，仅在生成关键帧提示词时临时注入，用于图生图锁定前镜构图连续性。
        """
        with self.database.engine.connect() as connection:
            ordered_ids = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == current["chapter_id"])
                    .order_by(shot.c.shot_order, shot.c.shot_no)
                ).scalars()
            )
            try:
                idx = ordered_ids.index(current["id"])
            except ValueError:
                return None
            # 本章首镜没有可承接的前帧
            if idx == 0:
                return None
            prev_id = ordered_ids[idx - 1]
            keyframe_id = connection.execute(
                select(keyframe_version.c.id).where(
                    keyframe_version.c.shot_id == prev_id,
                    keyframe_version.c.is_current.is_(True),
                    keyframe_version.c.status == "completed",
                )
            ).scalar()
            if keyframe_id:
                return {"role": "previous_keyframe", "keyframe_id": keyframe_id}
        return None

    @staticmethod
    def _adjacent_context_text(
        prev_data: dict[str, Any] | None,
        next_data: dict[str, Any] | None,
    ) -> str:
        """构建前后镜衔接信息文本，注入提示词生成以改善剧情连续性。"""
        parts: list[str] = []
        if prev_data:
            end = str(prev_data.get("end_state") or prev_data.get("next_hook") or "").strip()
            if end:
                parts.append(f"上一镜（镜{prev_data.get('shot_no', '?')}）结束状态：{end}")
        if next_data:
            start = str(next_data.get("start_state") or "").strip()
            if start:
                parts.append(f"下一镜（镜{next_data.get('shot_no', '?')}）开始状态：{start}")
        return "\n".join(parts)

    async def handle_image_prompt(self, job: dict[str, Any]) -> dict[str, Any]:
        current = self.get(job["target_id"])
        current_project = self._project(current["project_id"])
        input_data = json_loads(job.get("input_json"), {})
        expected_revision = self._prompt_expected_revision(input_data, current)
        if not self._prompt_job_matches(
            input_data,
            current,
            "image",
            expected_revision,
        ):
            return self._skipped_prompt_result(current["id"])
        provider, config = self.providers.resolve(kind="text", provider_id=job.get("provider_id"))
        bindings, warnings = self._current_reference_bindings(current)
        prompt_bindings = list(bindings)
        # 方案C：自动将上一镜已完成关键帧注入提示词绑定，图生图锁定构图连续性（不写库）
        prev_keyframe = self._prev_keyframe_binding(current)
        if prev_keyframe:
            prompt_bindings = [prev_keyframe, *prompt_bindings]
            warnings = ["已自动绑定上一镜关键帧以保持连续性", *warnings]
        # 方案B：注入前后镜衔接信息，让 LLM 感知剧情节点
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
            char_costume_notes: list[str] = []
            char_ids = [item for item in current.get("character_ids", []) if item]
            if char_ids:
                for row in connection.execute(
                    select(asset.c.name, asset.c.profile_json).where(
                        asset.c.id.in_(char_ids),
                        asset.c.asset_type == "character",
                    )
                ):
                    profile = json_loads(row.profile_json, {})
                    costume = str(profile.get("costume") or "").strip()
                    main_color = str(
                        profile.get("main_color") or profile.get("color") or ""
                    ).strip()
                    parts = []
                    if costume:
                        parts.append(f"服装为{costume}")
                    if main_color:
                        parts.append(f"主色为{main_color}")
                    if parts:
                        char_costume_notes.append(f"{row.name}（{'，'.join(parts)}）")
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
            f"分镜：{json_dumps({key: current.get(key) for key in _SIGNATURE_FIELDS})}\n"
            f"当前参考绑定：{json_dumps(prompt_bindings)}"
            + (
                f"\n绑定角色服装锁定（描述人物时必须写清锁定的服装款式与主色，如「身穿...的...」）：\n{'；'.join(char_costume_notes)}"
                if char_costume_notes
                else ""
            )
            + (
                f"\n\n衔接信息（仅供连续性参考，不影响本镜内容）：\n{adjacent_context}"
                if adjacent_context
                else ""
            )
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_image_prompt"),
            user_prompt=user_prompt,
            schema=ShotImagePromptOutput,
            params=text_task_params(
                ShotImagePromptOutput,
                config["params"],
                input_data.get("params", {}),
            ),
        )
        generated = output.model_dump(mode="json")
        # 一致性警告自动处置：生成结果与项目画风冲突（写实化/电影化越权词）时，
        # 把诊断反馈给模型自动重写一次，避免把带漂移风险的提示词直接落库。
        validator_style = {
            "style_prompt": current_project["style_prompt"],
            **compile_visual_bible(
                current_project["style_prompt"],
                parse_visual_bible(current_project),
            ).model_dump(),
        }
        violations = validate_visual_prompt(
            generated["prompt"],
            style=validator_style,
            path="image_prompt",
        )
        if violations:
            feedback = "；".join(
                f"[{item['code']}] {item['message']}" for item in violations
            )
            retried = await provider.generate_json(
                system_prompt=load_prompt("shot_image_prompt"),
                user_prompt=(
                    user_prompt
                    + f"\n\n上次输出存在画风越权，请重写并修复以下问题：{feedback}"
                ),
                schema=ShotImagePromptOutput,
                params=text_task_params(
                    ShotImagePromptOutput,
                    config["params"],
                    input_data.get("params", {}),
                ),
            )
            generated = retried.model_dump(mode="json")
            warnings = [*warnings, f"已自动重写画风越权提示词：{feedback}"]
        updated = self._save_generated_prompt(
            current["id"],
            "image",
            input_data,
            expected_revision,
            {
                "image_prompt": generated["prompt"],
                "image_prompt_override": "",
                "reference_bindings": bindings,
                "status": "ready",
            },
            generated["negative_prompt"],
        )
        if updated is None:
            return self._skipped_prompt_result(current["id"], generated)
        return {
            "shot_id": updated["id"],
            "prompt": generated,
            "warnings": warnings,
        }

    async def handle_video_prompt(self, job: dict[str, Any]) -> dict[str, Any]:
        """视频提示词重新生成：基于当前提示词做自然语言优化，而不是丢弃重写。

        当前最终提示词（用户手工覆盖版优先，其次编译版）是优化基底，
        保留用户手动编辑过的有效内容；优化结果写入 video_prompt_override。
        只有在分镜完全没有可用视频提示词时，才回退到从源字段重新生成
        video_prompt 源字段的旧路径。
        """
        current = self.get(job["target_id"])
        current_project = self._project(current["project_id"])
        input_data = json_loads(job.get("input_json"), {})
        expected_revision = self._prompt_expected_revision(input_data, current)
        if not self._prompt_job_matches(
            input_data,
            current,
            "video",
            expected_revision,
        ):
            return self._skipped_prompt_result(current["id"])
        final_prompt = (
            str(current.get("video_prompt_override") or "").strip()
            or str(current.get("final_video_prompt") or "").strip()
        )
        if final_prompt:
            optimized = await self._optimize_video_prompt_once(
                current,
                current_project,
                final_prompt,
                provider_id=job.get("provider_id"),
                params=input_data.get("params", {}),
            )
            updated = self._save_generated_prompt(
                current["id"],
                "video",
                input_data,
                expected_revision,
                {
                    "video_prompt_override": optimized,
                    "status": "ready",
                },
                current["negative_prompt"],
            )
            if updated is None:
                return self._skipped_prompt_result(current["id"], {"prompt": optimized})
            return {"shot_id": updated["id"], "prompt": optimized}

        provider, config = self.providers.resolve(kind="text", provider_id=job.get("provider_id"))
        # 注入前后镜衔接信息
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        video_user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
            f"实际时长：{current['duration_sec']}\n"
            # 只回传源字段；旧 prompt/negative_prompt 属于历史生成产物，
            # 回传会让“重新生成”锚定在旧文案上，还白白膨胀输入。
            f"分镜：{json_dumps({key: current.get(key) for key in _PROMPT_GUARD_FIELDS})}"
            + (
                f"\n\n衔接信息（仅供连续性参考，不影响本镜内容）：\n{adjacent_context}"
                if adjacent_context
                else ""
            )
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_video_prompt"),
            user_prompt=video_user_prompt,
            schema=ShotVideoPromptOutput,
            params=text_task_params(
                ShotVideoPromptOutput,
                config["params"],
                input_data.get("params", {}),
            ),
        )
        generated = output.model_dump(mode="json")
        # 一致性警告自动处置：与图片提示词同口径，越权词自动重写一次。
        validator_style = {
            "style_prompt": current_project["style_prompt"],
            **compile_visual_bible(
                current_project["style_prompt"],
                parse_visual_bible(current_project),
            ).model_dump(),
        }
        violations = validate_visual_prompt(
            generated["prompt"],
            style=validator_style,
            path="video_prompt",
        )
        if violations:
            feedback = "；".join(
                f"[{item['code']}] {item['message']}" for item in violations
            )
            retried = await provider.generate_json(
                system_prompt=load_prompt("shot_video_prompt"),
                user_prompt=(
                    video_user_prompt
                    + f"\n\n上次输出存在画风越权，请重写并修复以下问题：{feedback}"
                ),
                schema=ShotVideoPromptOutput,
                params=text_task_params(
                    ShotVideoPromptOutput,
                    config["params"],
                    input_data.get("params", {}),
                ),
            )
            generated = retried.model_dump(mode="json")
        updated = self._save_generated_prompt(
            current["id"],
            "video",
            input_data,
            expected_revision,
            {
                "video_prompt": generated["prompt"],
                "video_prompt_override": "",
                "status": "ready",
            },
            generated["negative_prompt"],
        )
        if updated is None:
            return self._skipped_prompt_result(current["id"], generated)
        return {"shot_id": updated["id"], "prompt": generated}

    async def handle_director_plan(self, job: dict[str, Any]) -> dict[str, Any]:
        """导演设计层：生成 DirectorPlan + 唯一时间轴 + 对白绑定，写入 director_plan。"""

        current = self.get(job["target_id"])
        current_project = self._project(current["project_id"])
        input_data = json_loads(job.get("input_json"), {})
        expected_revision = self._prompt_expected_revision(input_data, current)
        if expected_revision is not None and current["revision"] != expected_revision:
            return self._skipped_prompt_result(current["id"])
        provider, config = self.providers.resolve(kind="text", provider_id=job.get("provider_id"))
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
            asset_names = self._asset_names(connection, current)
        prev_end_state = ""
        if prev_data:
            prev_end_state = str(
                prev_data.get("end_state") or prev_data.get("next_hook") or ""
            ).strip()
        # 上一镜导演计划的影像基调：同场连续镜头做光照时段一致性校验。
        prev_visual_tone: list[str] = []
        prev_plan_raw = (
            json_loads(prev_data.get("director_plan_json") or "", {}) if prev_data else {}
        )
        if isinstance(prev_plan_raw, dict):
            tone = prev_plan_raw.get("visualTone") or prev_plan_raw.get("visual_tone") or []
            prev_visual_tone = [str(item) for item in tone] if isinstance(tone, list) else []
        context = shot_template_context(current, asset_names, prev_end_state)
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        context_names = {
            key: context.get(key) for key in ("scene_name", "characters", "props")
        }
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_director_plan"),
            user_prompt=(
                f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
                f"实际时长：{current['duration_sec']}\n"
                f"分镜：{json_dumps({key: current.get(key) for key in _PROMPT_GUARD_FIELDS})}\n"
                f"素材名称：{json_dumps(context_names)}"
                + (f"\n\n相邻镜信息：\n{adjacent_context}" if adjacent_context else "")
            ),
            schema=ShotDirectorPlanOutput,
            params=text_task_params(
                ShotDirectorPlanOutput,
                config["params"],
                input_data.get("params", {}),
            ),
        )
        generated = output.model_dump(mode="json")
        # 最终一致性校验：blocking 问题不落库不阻断（保留给用户查看与重新生成），
        # 由 queue_video 在入队视频时硬阻断。
        bundle = director_bundle_from_llm(generated)
        consistency_issues = [
            {
                "code": issue.code,
                "severity": issue.severity,
                "message": issue.message,
                "details": issue.details,
            }
            for issue in validate_shot_consistency(
                shot={**current, "prop_names": context.get("props") or []},
                timeline=bundle.timeline,
                dialogue_bindings=bundle.dialogue_bindings,
                duration_sec=float(current["duration_sec"]),
                prev_end_state=prev_end_state,
                prev_visual_tone=prev_visual_tone,
                camera_policy=get_camera_policy(self.database),
            )
        ]
        for _attempt in range(2):
            latest = self.get(current["id"])
            if expected_revision is not None and latest["revision"] != expected_revision:
                return self._skipped_prompt_result(current["id"], generated)
            try:
                self.update(
                    current["id"],
                    {"director_plan": generated},
                    expected_revision=latest["revision"],
                )
                return {
                    "shot_id": current["id"],
                    "director_plan": generated,
                    "consistency_issues": consistency_issues,
                }
            except ServiceError as exc:
                if exc.status_code != 409:
                    raise
        return self._skipped_prompt_result(current["id"], generated)

    async def _optimize_video_prompt_once(
        self,
        current: dict[str, Any],
        current_project: dict[str, Any],
        original: str,
        *,
        provider_id: str | None,
        params: dict[str, Any] | None,
    ) -> str:
        """调用文字模型优化单条视频提示词（自然语言化优化），返回优化后文本。

        素材引用是只读硬约束：先从当前提示词提取 @ImageN 集合（编号即该镜
        真实参考图数组下标），优化结果必须保留完全相同的引用集合，否则拒绝
        返回，避免引用错位进入视频生成接口。
        """
        with self.database.engine.connect() as connection:
            asset_names = self._asset_names(connection, current)
            # 传入前后镜衔接信息，避免优化时把承接句当作重复描述删除
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
        context = shot_template_context(current, asset_names)
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        reference_tokens = _collect_prompt_reference_tokens(original)
        protected = _reference_token_sentences(original, reference_tokens)
        characters_text = "、".join(
            str(item).strip() for item in (context.get("characters") or []) if str(item).strip()
        )
        props_text = "、".join(
            str(item).strip() for item in (context.get("props") or []) if str(item).strip()
        )
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=provider_id or current_project["default_text_provider_id"],
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_video_optimize"),
            user_prompt=(
                f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
                f"分镜时长：{current['duration_sec']:g} 秒\n"
                f"场景：{context.get('scene_name', '当前分镜场景')}\n"
                f"人物：{characters_text or '当前分镜角色'}\n"
                + (f"物品：{props_text}\n" if props_text else "")
                + (
                    f"\n衔接信息（承接句必须保留，不得当作重复删除）：\n{adjacent_context}\n"
                    if adjacent_context
                    else ""
                )
                + (
                    f"\n素材引用（编号与含义是硬约束，不得新增、删除、改号）：\n{protected}\n"
                    if protected
                    else "\n素材引用：本镜没有 @ImageN 引用，不要新增任何 @ImageN。\n"
                )
                + "\n当前视频提示词：\n"
                f"{original}"
            ),
            schema=ShotVideoPromptOptimizeOutput,
            params=text_task_params(
                ShotVideoPromptOptimizeOutput,
                config["params"],
                params or {},
            ),
        )
        optimized = str(output.prompt or "").strip()
        if not optimized:
            raise bad_request("文字模型返回了空提示词，请重试")
        issues = _validate_prompt_reference_identity(original, optimized, reference_tokens)
        if issues:
            raise bad_request(
                "优化结果破坏了素材引用关系，已拒绝返回："
                + "；".join(issues)
                + "。请重试优化。"
            )
        template_issues = validate_natural_style(optimized)
        if template_issues:
            raise bad_request(
                "优化结果仍是模板化写法，已拒绝返回（"
                + "；".join(template_issues)
                + "）。请重试优化。"
            )
        # 画风约束回补：优化器按 shot_video_optimize.md 会删「锁定/保持」措辞，
        # 协议尾段与画风延续句可能被连带删除；此处以原提示词为准逐字回补，
        # 保证 override 提交视频生成时画风约束与协议行完整。
        optimized = _reattach_video_style_clauses(
            original,
            optimized,
            str(current_project.get("style_prompt") or ""),
        )
        return optimized

    async def optimize_video_prompt(
        self,
        shot_id: str,
        *,
        prompt: str,
        provider_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """调用文字模型优化当前分镜的视频提示词（有限优化，不改剧情内容）。

        返回优化后的提示词文本，由前端填入提示词编辑区；不落库，
        用户确认后可保存为 video_prompt_override。
        """
        current = self.get(shot_id)
        current_project = self._project(current["project_id"])
        original = str(prompt or "").strip()
        if not original:
            raise bad_request("当前分镜没有可优化的视频提示词")
        optimized = await self._optimize_video_prompt_once(
            current,
            current_project,
            original,
            provider_id=provider_id,
            params=params,
        )
        return {
            "shot_id": shot_id,
            "original": original,
            "prompt": optimized,
        }

    def queue_video_prompt_optimize_batch(
        self,
        project_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        """一键优化全部分镜视频提示词：入队批量任务，结果直接写入 override。"""
        current_project = self._project(project_id)
        statement = select(shot).where(shot.c.project_id == project_id)
        if options.get("ids"):
            statement = statement.where(shot.c.id.in_(options["ids"]))
        with self.database.engine.connect() as connection:
            records = [self._decode(dict(row._mapping)) for row in connection.execute(statement)]
        targets: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for record in records:
            final = (
                str(record.get("video_prompt_override") or "").strip()
                or str(record.get("video_prompt") or "").strip()
            )
            if not final:
                skipped.append(
                    {
                        "target_id": record["id"],
                        "error": f"分镜 {record['shot_no']} 没有视频提示词，已跳过",
                    }
                )
                continue
            targets.append(record)
        if not targets:
            raise bad_request("没有可优化的分镜视频提示词")
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
        )
        job = self.jobs.create(
            project_id=project_id,
            job_type="optimize_shot_video_prompts",
            target_type="project",
            target_id=project_id,
            provider_kind="text",
            provider_id=config["id"],
            input_data={
                "params": options.get("params", {}),
                "ids": options.get("ids") or [],
            },
            progress_total=len(targets),
        )
        return {
            "batch_id": job.get("batch_id") or job["id"],
            "jobs": [job],
            "preflight_failures": skipped,
        }

    async def handle_optimize_video_prompts(self, job: dict[str, Any]) -> dict[str, Any]:
        """批量优化视频提示词任务：逐个优化并写入 video_prompt_override。"""
        project_id = str(job["target_id"])
        current_project = self._project(project_id)
        input_data = json_loads(job.get("input_json"), {})
        provider_id = job.get("provider_id")
        params = input_data.get("params", {})
        requested_ids = {str(item) for item in (input_data.get("ids") or [])}
        shots = self.list_project(project_id)
        targets = [
            item
            for item in shots
            if (not requested_ids or item["id"] in requested_ids)
            and (
                str(item.get("video_prompt_override") or "").strip()
                or str(item.get("video_prompt") or "").strip()
            )
        ]
        total = len(targets)
        succeeded = 0
        failed = 0
        skipped = 0
        failures: list[dict[str, Any]] = []
        for index, item in enumerate(targets, start=1):
            original = (
                str(item.get("video_prompt_override") or "").strip()
                or str(item.get("video_prompt") or "").strip()
            )
            try:
                optimized = await self._optimize_video_prompt_once(
                    item,
                    current_project,
                    original,
                    provider_id=provider_id,
                    params=params,
                )
                try:
                    self.update(
                        item["id"],
                        {"video_prompt_override": optimized},
                        expected_revision=item["revision"],
                    )
                    succeeded += 1
                except ServiceError as exc:
                    if exc.status_code not in {409, 404}:
                        raise
                    # 优化期间分镜被其他请求修改或删除：跳过，保留用户最新内容
                    skipped += 1
                    failures.append(
                        {
                            "shot_id": item["id"],
                            "shot_no": item["shot_no"],
                            "error": (
                                "分镜已被其他请求更新，本次跳过"
                                if exc.status_code == 409
                                else "分镜已被删除，本次跳过"
                            ),
                        }
                    )
            except Exception as exc:
                logger.exception("批量优化分镜 %s 视频提示词异常", item.get("id"))
                failed += 1
                failures.append(
                    {
                        "shot_id": item["id"],
                        "shot_no": item["shot_no"],
                        "error": sanitize_error_message(exc),
                    }
                )
            self.jobs.update_progress(
                job["id"],
                index,
                total,
                message=f"优化中 {index}/{total}",
            )
        return {
            "total": total,
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
            "failures": failures,
        }

    def _prompt_job_matches(
        self,
        input_data: dict[str, Any],
        current: dict[str, Any],
        prompt_type: str,
        expected_revision: int | None,
    ) -> bool:
        if "expected_prompt_signature" in input_data:
            expected_signature = input_data["expected_prompt_signature"]
            return (
                isinstance(expected_signature, str)
                and bool(expected_signature)
                and self._prompt_guard_signature(current, prompt_type) == expected_signature
            )
        return expected_revision is not None and current["revision"] == expected_revision

    def _save_generated_prompt(
        self,
        shot_id: str,
        prompt_type: str,
        input_data: dict[str, Any],
        expected_revision: int | None,
        values: dict[str, Any],
        generated_negative_prompt: str,
    ) -> dict[str, Any] | None:
        for _attempt in range(2):
            latest = self.get(shot_id)
            if not self._prompt_job_matches(
                input_data,
                latest,
                prompt_type,
                expected_revision,
            ):
                return None
            changes = dict(values)
            expected_negative_prompt = input_data.get("expected_negative_prompt")
            if "expected_negative_prompt" not in input_data or (
                isinstance(expected_negative_prompt, str)
                and latest["negative_prompt"] == expected_negative_prompt
            ):
                changes["negative_prompt"] = generated_negative_prompt
            expected_status = input_data.get("expected_status")
            if (
                "status" in changes
                and "expected_status" in input_data
                and latest["status"] != expected_status
            ):
                changes.pop("status")
            try:
                return self.update(
                    shot_id,
                    changes,
                    expected_revision=latest["revision"],
                )
            except ServiceError as exc:
                if exc.status_code != 409:
                    raise
        return None

    def _shots_lightweight(self, project_id: str) -> list[dict[str, Any]]:
        """按顺序返回分镜轻量数据，只取连续性审校所需字段，避免全量编译提示词。

        字段集需与 shot_continuity.md 的审校维度保持一致：缺字段会让对应维度
        无法判断（模型看不到依据只能跳过），因此新增审校维度时必须同步这里。
        """
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(
                    shot.c.id,
                    shot.c.shot_no,
                    shot.c.shot_order,
                    shot.c.chapter_id,
                    shot.c.source_type,
                    shot.c.source_ref,
                    shot.c.scene_asset_id,
                    shot.c.character_ids_json,
                    shot.c.prop_ids_json,
                    shot.c.positions_json,
                    shot.c.expressions_json,
                    shot.c.dialogue_json,
                    shot.c.narration,
                    shot.c.action,
                    shot.c.start_state,
                    shot.c.end_state,
                    shot.c.next_hook,
                    shot.c.transition_from_prev,
                    shot.c.shot_type,
                    shot.c.camera_angle,
                    shot.c.camera_move,
                    shot.c.duration_sec,
                    shot.c.video_prompt,
                    shot.c.video_prompt_override,
                    shot.c.revision,
                )
                .where(shot.c.project_id == project_id)
                .order_by(shot.c.shot_order, shot.c.shot_no)
            ).all()
            chapter_meta = {
                row.id: (row.chapter_no, row.title)
                for row in connection.execute(
                    select(chapter.c.id, chapter.c.chapter_no, chapter.c.title).where(
                        chapter.c.project_id == project_id
                    )
                )
            }
            asset_names = {
                row.id: row.name
                for row in connection.execute(
                    select(asset.c.id, asset.c.name).where(asset.c.project_id == project_id)
                )
            }
        result = []
        for row in rows:
            item = dict(row._mapping)
            item["character_ids"] = json_loads(item.pop("character_ids_json", "[]"), [])
            item["prop_ids"] = json_loads(item.pop("prop_ids_json", "[]"), [])
            item["positions"] = json_loads(item.pop("positions_json", "[]"), [])
            item["expressions"] = json_loads(item.pop("expressions_json", "[]"), [])
            item["dialogue"] = json_loads(item.pop("dialogue_json", "[]"), [])
            # 审校时模型需要看到可读名称而不是素材 ID
            item["prop_names"] = [asset_names[i] for i in item["prop_ids"] if i in asset_names]
            item["scene_name"] = asset_names.get(item.get("scene_asset_id") or "", "")
            item["project_id"] = project_id
            meta = chapter_meta.get(item.get("chapter_id") or "", (0, ""))
            item["chapter_no"], item["chapter_title"] = meta
            result.append(item)
        # 审校按「章节序 → 镜序」排列，使章节交界处的相邻镜也能被两两比对
        result.sort(key=lambda x: (x["chapter_no"], x["shot_order"], x["shot_no"]))
        return result

    @staticmethod
    def _continuity_shot_brief(current: dict[str, Any], *, is_previous: bool) -> str:
        """把单镜数据渲染成审校用的可读文本，字段与 shot_continuity.md 维度对应。"""
        lines = [
            f"景别/机位：{current.get('shot_type') or '未填'} / "
            f"{current.get('camera_angle') or '未填'} / "
            f"{current.get('camera_move') or '未填'}",
            f"场景：{current.get('scene_name') or '未绑定'}",
            f"时长：{current.get('duration_sec')} 秒",
            f"action: {current.get('action') or ''}",
        ]
        if is_previous:
            lines.append(f"end_state: {current.get('end_state') or ''}")
            lines.append(f"next_hook: {current.get('next_hook') or ''}")
        else:
            lines.append(f"start_state: {current.get('start_state') or ''}")
            # 后一镜才有衔接类型语义：它描述的是「与上一镜的关系」
            lines.append(
                f"transition_from_prev: {current.get('transition_from_prev') or 'scene_change'}"
            )
        positions = "；".join(
            f"{item.get('character', '角色')}：{item.get('position', '')}"
            f"{'，朝向' + item['facing'] if item.get('facing') else ''}"
            for item in current.get("positions", [])
            if isinstance(item, dict)
        )
        expressions = "；".join(
            f"{item.get('character', '角色')}：{item.get('expression', '')}"
            for item in current.get("expressions", [])
            if isinstance(item, dict)
        )
        dialogue = "；".join(
            f"{item.get('speaker', '角色')}「{item.get('text', '')}」"
            for item in current.get("dialogue", [])
            if isinstance(item, dict)
        )
        lines.append(f"positions: {positions or '（无）'}")
        lines.append(f"expressions: {expressions or '（无）'}")
        lines.append(f"dialogue: {dialogue or '（无画面内对白）'}")
        lines.append(f"narration: {current.get('narration') or '（无）'}")
        lines.append(
            "video_prompt: "
            + str(
                current.get("video_prompt_override")
                or current.get("video_prompt")
                or "（无）"
            )
        )
        lines.append(f"持有道具: {'、'.join(current.get('prop_names', [])) or '（无绑定道具）'}")
        return "\n".join(lines)

    @staticmethod
    def _resolve_fix_target(
        prev_s: dict[str, Any],
        next_s: dict[str, Any],
        shot_no: Any,
        field: str,
    ) -> str | None:
        """把审校 fix 定位到具体分镜，避免跨章节同 shot_no 改错对象。

        end_state/next_hook 只属于上一镜，start_state/transition_from_prev 只属于下一镜；
        其余字段按 shot_no 在两镜中匹配，匹配不到就放弃（不落到其他章节）。
        """
        if field in ("end_state", "next_hook"):
            candidates = (prev_s,)
        elif field in ("start_state", "transition_from_prev"):
            candidates = (next_s,)
        else:
            candidates = (prev_s, next_s)
        for candidate in candidates:
            if candidate["shot_no"] == shot_no:
                return candidate["id"]
        return None

    async def _review_continuity_pair(
        self,
        provider: Any,
        config: dict[str, Any],
        params: dict[str, Any],
        prev_s: dict[str, Any],
        next_s: dict[str, Any],
    ) -> dict[str, Any]:
        same_scene_label = (
            "是"
            if prev_s.get("scene_asset_id") == next_s.get("scene_asset_id")
            else "否（发生场景切换）"
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_continuity"),
            user_prompt=(
                f"上一镜（第{prev_s.get('chapter_no')}章 镜{prev_s['shot_no']}）：\n"
                f"{self._continuity_shot_brief(prev_s, is_previous=True)}\n\n"
                f"下一镜（第{next_s.get('chapter_no')}章 镜{next_s['shot_no']}）：\n"
                f"{self._continuity_shot_brief(next_s, is_previous=False)}\n\n"
                f"两镜是否同场景：{same_scene_label}"
                + (
                    f"\n\n【跨章节衔接】上一镜属于第{prev_s.get('chapter_no')}章"
                    f"「{prev_s.get('chapter_title') or ''}」，"
                    f"下一镜属于第{next_s.get('chapter_no')}章"
                    f"「{next_s.get('chapter_title') or ''}」。"
                    "章节之间的时间与地点跳跃属于正常叙事切换，不要报为断层；"
                    "只检查人物状态是否矛盾、关键道具是否无故消失。"
                    if prev_s.get("chapter_id") != next_s.get("chapter_id")
                    else ""
                )
            ),
            schema=ShotContinuityPairOutput,
            params=text_task_params(
                ShotContinuityPairOutput,
                config["params"],
                params,
            ),
        )
        return output.model_dump(mode="json")

    def _deterministic_saved_continuity_error(self, project_id: str) -> str:
        """按章节复检已保存分镜的结构化相邻状态，不修改数据库。"""
        grouped: dict[str, list[dict[str, Any]]] = {}
        for current in self._shots_lightweight(project_id):
            match = re.match(r"scene:(\d+)", str(current.get("source_ref") or ""))
            payload = dict(current)
            payload["scene_no"] = int(match.group(1)) if match else 0
            grouped.setdefault(str(current.get("chapter_id") or ""), []).append(payload)
        try:
            for chapter_shots in grouped.values():
                self._validate_extracted_continuity(chapter_shots, repair=False)
        except ServiceError as exc:
            return str(exc.detail)
        return ""

    def queue_continuity_check(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        """入队连续性审校任务；progress_total 按分镜对数估算。"""
        current_project = self._project(project_id)
        with self.database.engine.connect() as connection:
            shot_count = connection.execute(
                select(func.count()).select_from(shot).where(shot.c.project_id == project_id)
            ).scalar_one()
        return self.jobs.create(
            project_id=project_id,
            job_type="check_shot_continuity",
            target_type="project",
            target_id=project_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data={
                "ids": options.get("ids") or [],
                "apply_fixes": options.get("apply_fixes", True),
                "insert_transitions": options.get("insert_transitions", False),
                "require_pass": options.get("require_pass", True),
                "params": options.get("params", {}),
            },
            # 首轮审校 + 修正后复检，最多执行两遍相邻对。
            progress_total=max(1, (shot_count - 1) * 2),
        )

    async def handle_continuity_check(self, job: dict[str, Any]) -> dict[str, Any]:
        """逐对审校相邻分镜连续性，应用字段修正，可选逆序插入过渡镜。"""
        project_id = str(job["target_id"])
        current_project = self._project(project_id)
        input_data = json_loads(job.get("input_json"), {})
        requested_ids = {str(item) for item in (input_data.get("ids") or [])}
        apply_fixes = bool(input_data.get("apply_fixes", True))
        insert_transitions = bool(input_data.get("insert_transitions", False))
        require_pass = bool(input_data.get("require_pass", True))
        params = input_data.get("params", {})
        all_shots = self._shots_lightweight(project_id)
        if len(all_shots) < 2:
            return {
                "total_pairs": 0,
                "issues_found": 0,
                "fixes_applied": 0,
                "transitions_inserted": 0,
                "remaining_issues": 0,
                "passed": True,
                "results": [],
                "verification_results": [],
            }
        if requested_ids:
            pairs = [
                (all_shots[i], all_shots[i + 1])
                for i in range(len(all_shots) - 1)
                if all_shots[i]["id"] in requested_ids or all_shots[i + 1]["id"] in requested_ids
            ]
        else:
            pairs = list(zip(all_shots[:-1], all_shots[1:], strict=True))
        if not pairs:
            return {
                "total_pairs": 0,
                "issues_found": 0,
                "fixes_applied": 0,
                "transitions_inserted": 0,
                "remaining_issues": 0,
                "passed": True,
                "results": [],
                "verification_results": [],
            }
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=job.get("provider_id") or current_project["default_text_provider_id"],
        )
        # ── 第一轮：收集所有审校结果 ──────────────────────────────────────
        raw_results: list[dict[str, Any]] = []
        for index, (prev_s, next_s) in enumerate(pairs, start=1):
            try:
                raw_results.append(
                    await self._review_continuity_pair(
                        provider,
                        config,
                        params,
                        prev_s,
                        next_s,
                    )
                )
            except Exception as exc:
                err_msg = sanitize_error_message(exc)
                raw_results.append(
                    {
                        "prev_shot_no": prev_s["shot_no"],
                        "next_shot_no": next_s["shot_no"],
                        "is_continuous": False,
                        "issues": [f"模型连贯性审校异常：{err_msg}"],
                        "fixes": [],
                        "transition": None,
                        "error": err_msg,
                    }
                )
            self.jobs.update_progress(
                job["id"], index, len(pairs), message=f"审校 {index}/{len(pairs)} 对"
            )
        # ── 第二轮：应用字段修正（按分镜 target_id 聚合后单次更新，避免 revision 冲突）──
        total_fixes = 0
        failed_fix_targets: list[str] = []
        if apply_fixes:
            fixes_by_target: dict[str, dict[str, Any]] = {}
            target_snapshots: dict[str, dict[str, Any]] = {}

            for (prev_s, next_s), pair_result in zip(
                pairs,
                raw_results,
                strict=True,
            ):
                for fix in pair_result.get("fixes", []):
                    field = fix.get("field")
                    allowed_fields = (
                        "end_state",
                        "start_state",
                        "next_hook",
                        "action",
                        "narration",
                        "transition_from_prev",
                    )
                    if field not in allowed_fields:
                        continue
                    target_id = self._resolve_fix_target(
                        prev_s,
                        next_s,
                        fix.get("shot_no"),
                        field,
                    )
                    if target_id:
                        suggested = fix.get("suggested_value")
                        # 过滤空值，避免把 None 写入 NOT NULL 列导致 IntegrityError。
                        if suggested is None or suggested == "":
                            continue
                        snapshot = next(
                            (
                                item
                                for item in (prev_s, next_s)
                                if item["id"] == target_id
                            ),
                            None,
                        )
                        if snapshot is not None:
                            target_snapshots.setdefault(target_id, snapshot)
                        fixes_by_target.setdefault(target_id, {})[field] = suggested

            for target_id, field_updates in fixes_by_target.items():
                try:
                    snapshot = target_snapshots.get(target_id)
                    expected_revision = (
                        snapshot.get("revision") if snapshot is not None else None
                    )
                    self.update(
                        target_id,
                        field_updates,
                        expected_revision=expected_revision,
                    )
                    total_fixes += len(field_updates)
                except (ServiceError, Exception) as exc:  # noqa: BLE001
                    logger.warning("连续性修正应用失败（跳过分镜 %s）：%s", target_id, exc)
                    failed_fix_targets.append(target_id)
        # ── 第三轮：逆序插入过渡镜（逆序防止后续镜顺移导致插入位置错误）──
        total_transitions = 0
        failed_transition_pairs: list[str] = []
        if insert_transitions:
            pending = [
                (prev_s, next_s, raw_results[i]["transition"])
                for i, (prev_s, next_s) in enumerate(pairs)
                if raw_results[i].get("transition")
            ]
            for prev_s, next_s, t in reversed(pending):
                try:
                    self._copy_with_overrides(
                        prev_s,
                        prev_s["id"],
                        {
                            "action": t["action"],
                            "start_state": t["start_state"],
                            "end_state": t["end_state"],
                            "duration_sec": t["duration_sec"],
                            "image_prompt": "",
                            "video_prompt": "",
                            "negative_prompt": "",
                            "image_prompt_override": "",
                            "video_prompt_override": "",
                            "next_hook": next_s.get("start_state", ""),
                            "transition_from_prev": "continuous",
                            "frame_description": (
                                f"镜{prev_s['shot_no']}至镜{next_s['shot_no']}的过渡动作"
                            ),
                        },
                    )
                    total_transitions += 1
                except ServiceError as exc:
                    logger.warning("过渡镜插入失败（跳过该项）：%s", exc)
                    failed_transition_pairs.append(
                        f"{prev_s['shot_no']}->{next_s['shot_no']}"
                    )

        # ── 第四轮：修正后复检。初审发现问题却没有任何可应用修正的镜对，
        # 无论模型第二次是否改口都视为未闭环，防止越轴等问题被“任务完成”掩盖。
        unaddressed_pairs = [
            f"{prev_s['shot_no']}->{next_s['shot_no']}"
            for (prev_s, next_s), result in zip(pairs, raw_results, strict=True)
            if result.get("issues")
            and not result.get("fixes")
            and not (insert_transitions and result.get("transition"))
        ]
        verification_results: list[dict[str, Any]] = []
        verification_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        if any(result.get("issues") or result.get("error") for result in raw_results):
            updated_shots = self._shots_lightweight(project_id)
            if requested_ids:
                verification_pairs = [
                    (updated_shots[i], updated_shots[i + 1])
                    for i in range(len(updated_shots) - 1)
                    if updated_shots[i]["id"] in requested_ids
                    or updated_shots[i + 1]["id"] in requested_ids
                ]
            else:
                verification_pairs = list(
                    zip(updated_shots[:-1], updated_shots[1:], strict=True)
                )
            progress_total = len(pairs) + len(verification_pairs)
            for offset, (prev_s, next_s) in enumerate(verification_pairs, start=1):
                try:
                    verification_results.append(
                        await self._review_continuity_pair(
                            provider,
                            config,
                            params,
                            prev_s,
                            next_s,
                        )
                    )
                except Exception as exc:
                    err_msg = sanitize_error_message(exc)
                    verification_results.append(
                        {
                            "prev_shot_no": prev_s["shot_no"],
                            "next_shot_no": next_s["shot_no"],
                            "is_continuous": False,
                            "issues": [f"模型连贯性复检异常：{err_msg}"],
                            "fixes": [],
                            "transition": None,
                            "error": err_msg,
                        }
                    )
                self.jobs.update_progress(
                    job["id"],
                    len(pairs) + offset,
                    progress_total,
                    message=f"复检 {offset}/{len(verification_pairs)} 对",
                )

        final_results = verification_results or raw_results
        remaining_issues = sum(len(item.get("issues", [])) for item in final_results)
        deterministic_error = self._deterministic_saved_continuity_error(project_id)
        passed = not any(
            (
                remaining_issues,
                unaddressed_pairs,
                failed_fix_targets,
                failed_transition_pairs,
                deterministic_error,
            )
        )
        if require_pass and not passed:
            details: list[str] = []
            if remaining_issues:
                details.append(f"复检仍有 {remaining_issues} 条问题")
            if unaddressed_pairs:
                details.append("无可应用修正的镜对：" + "、".join(unaddressed_pairs))
            if failed_fix_targets:
                details.append("修正写回失败：" + "、".join(failed_fix_targets))
            if failed_transition_pairs:
                details.append("过渡镜插入失败：" + "、".join(failed_transition_pairs))
            if deterministic_error:
                details.append("结构复检失败：" + deterministic_error)
            raise conflict("剧情连续性未通过生产门禁：" + "；".join(details))
        return {
            "total_pairs": len(pairs),
            "issues_found": sum(len(r.get("issues", [])) for r in raw_results),
            "fixes_applied": total_fixes,
            "transitions_inserted": total_transitions,
            "remaining_issues": remaining_issues,
            "passed": passed,
            "results": raw_results,
            "verification_results": verification_results,
        }

    _REFINE_SEPARATOR = "\n\n===分镜分隔===\n\n"

    def queue_refine_prompts(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        """入队全量提示词连续性精修任务，可同时处理图片与视频提示词。"""
        current_project = self._project(project_id)
        prompt_types = options.get("prompt_types") or ["video"]
        with self.database.engine.connect() as connection:
            shot_count = connection.execute(
                select(func.count()).select_from(shot).where(shot.c.project_id == project_id)
            ).scalar_one()
        if shot_count < 2:
            raise bad_request("至少需要两个分镜才能做连续性精修")
        chunk_size = options.get("chunk_size") or 6
        chunks_per_type = max(1, -(-shot_count // chunk_size))
        return self.jobs.create(
            project_id=project_id,
            job_type="refine_prompts_continuity",
            target_type="project",
            target_id=project_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data={
                "chunk_size": chunk_size,
                "prompt_types": prompt_types,
                "params": options.get("params", {}),
            },
            progress_total=chunks_per_type * len(prompt_types),
        )

    async def _refine_one_type(
        self,
        job: dict[str, Any],
        current_project: dict[str, Any],
        prompt_type: str,
        *,
        chunk_size: int,
        params: dict[str, Any],
        progress_offset: int,
        progress_total: int,
    ) -> dict[str, Any]:
        """精修单一类型（image / video）的全量提示词，返回该类型的统计。

        分块而非一次性全量：18 镜提示词约 15k tokens 输入 + 15k 输出，
        单请求容易截断导致整批失败。分块后每块独立成败，块间用重叠镜
        （前一块最后一镜）作只读上下文传递衔接信息。
        """
        source_field = f"final_{prompt_type}_prompt"
        target_field = f"{prompt_type}_prompt_override"
        type_label = "关键帧图片提示词" if prompt_type == "image" else "视频提示词"
        shots = self.list_project(current_project["id"])
        targets = [item for item in shots if str(item.get(source_field) or "").strip()]
        if len(targets) < 2:
            return {
                "prompt_type": prompt_type,
                "total": len(targets),
                "applied": 0,
                "skipped": len(targets),
                "changes": [],
                "failures": [{"error": f"至少需要两个已有{type_label}的分镜，本类型跳过"}],
            }
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=job.get("provider_id") or current_project["default_text_provider_id"],
        )
        chunks: list[tuple[dict[str, Any] | None, list[dict[str, Any]]]] = []
        for start in range(0, len(targets), chunk_size):
            block = targets[start : start + chunk_size]
            context_shot = targets[start - 1] if start > 0 else None
            chunks.append((context_shot, block))
        applied = 0
        skipped = 0
        all_changes: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for index, (context_shot, block) in enumerate(chunks, start=1):
            numbered = self._REFINE_SEPARATOR.join(
                f"镜{item['shot_no']}：\n{item[source_field]}" for item in block
            )
            context_note = ""
            if context_shot:
                context_note = (
                    f"【只读上下文】上一块最后一镜（镜{context_shot['shot_no']}）的提示词，"
                    "仅用于理解衔接，不要返回它：\n"
                    f"{context_shot[source_field]}\n\n"
                )
            order_note = "、".join(f"镜{item['shot_no']}" for item in block)
            try:
                output = await provider.generate_json(
                    system_prompt=load_prompt("batch_refine_prompts"),
                    user_prompt=(
                        f"本次处理的提示词类型：{type_label}\n"
                        f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
                        f"本次需要返回 {len(block)} 个分镜的提示词，"
                        f"顺序为：{order_note}\n\n"
                        f"{context_note}"
                        f"【待精修分镜】\n{numbered}"
                    ),
                    schema=BatchRefinedPromptsOutput,
                    params=text_task_params(
                        BatchRefinedPromptsOutput,
                        config["params"],
                        params,
                    ),
                )
                result = output.model_dump(mode="json")
                refined = result["prompts"]
                if len(refined) != len(block):
                    # 条数不符说明输出被截断或模型误解，整块跳过不写半截数据
                    failures.append(
                        {
                            "prompt_type": prompt_type,
                            "chunk": index,
                            "error": (
                                f"模型返回 {len(refined)} 条提示词，"
                                f"与请求的 {len(block)} 条不一致，本块跳过"
                            ),
                        }
                    )
                    skipped += len(block)
                    self.jobs.update_progress(
                        job["id"],
                        progress_offset + index,
                        progress_total,
                        message=f"{type_label} 精修中 {index}/{len(chunks)} 块",
                    )
                    continue
                issues_by_index = self._refine_block_issues(
                    block, refined, source_field, prompt_type
                )
                if issues_by_index:
                    # 校验不过：把问题反馈给模型重写一次，仍不过的镜跳过不落库。
                    feedback = "；".join(
                        f"镜{block[item_index]['shot_no']}：{'、'.join(problems)}"
                        for item_index, problems in issues_by_index.items()
                    )
                    retried = await provider.generate_json(
                        system_prompt=load_prompt("batch_refine_prompts"),
                        user_prompt=(
                            f"本次处理的提示词类型：{type_label}\n"
                            f"项目画风：{current_project['style_prompt']}\n"
                            f"{visual_bible_brief(current_project)}"
                            f"本次需要返回 {len(block)} 个分镜的提示词，"
                            f"顺序为：{order_note}\n"
                            "上一次输出未通过校验，请整块重写并修复以下问题：\n"
                            f"{feedback}\n\n"
                            f"{context_note}"
                            f"【待精修分镜】\n{numbered}"
                        ),
                        schema=BatchRefinedPromptsOutput,
                        params=text_task_params(
                            BatchRefinedPromptsOutput,
                            config["params"],
                            params,
                        ),
                    )
                    retried_result = retried.model_dump(mode="json")
                    if len(retried_result.get("prompts") or []) == len(block):
                        refined = retried_result["prompts"]
                        issues_by_index = self._refine_block_issues(
                            block, refined, source_field, prompt_type
                        )
                for item_index, (item, text) in enumerate(
                    zip(block, refined, strict=True)
                ):
                    problems = issues_by_index.get(item_index)
                    if problems:
                        skipped += 1
                        failures.append(
                            {
                                "prompt_type": prompt_type,
                                "shot_id": item["id"],
                                "shot_no": item["shot_no"],
                                "error": "精修结果校验未通过：" + "、".join(problems),
                            }
                        )
                        continue
                    try:
                        self.update(
                            item["id"],
                            {target_field: text},
                            expected_revision=item["revision"],
                        )
                        applied += 1
                    except ServiceError as exc:
                        if exc.status_code not in {409, 404}:
                            raise
                        skipped += 1
                        failures.append(
                            {
                                "prompt_type": prompt_type,
                                "shot_id": item["id"],
                                "shot_no": item["shot_no"],
                                "error": (
                                    "分镜已被其他请求更新，本次跳过"
                                    if exc.status_code == 409
                                    else "分镜已被删除，本次跳过"
                                ),
                            }
                        )
                for change in result.get("changes", []):
                    all_changes.append({**change, "prompt_type": prompt_type})
            except Exception as exc:
                skipped += len(block)
                failures.append(
                    {
                        "prompt_type": prompt_type,
                        "chunk": index,
                        "error": sanitize_error_message(exc),
                    }
                )
            self.jobs.update_progress(
                job["id"],
                progress_offset + index,
                progress_total,
                message=f"{type_label} 精修中 {index}/{len(chunks)} 块",
            )
        return {
            "prompt_type": prompt_type,
            "total": len(targets),
            "applied": applied,
            "skipped": skipped,
            "changes": all_changes,
            "failures": failures,
        }

    @staticmethod
    def _refine_block_issues(
        block: list[dict[str, Any]],
        refined: list[str],
        source_field: str,
        prompt_type: str,
    ) -> dict[int, list[str]]:
        """校验精修结果：引用集合与顺序不变；视频提示词保持自然语言格式。

        返回按块内下标映射的问题列表；空 dict 表示全部通过。
        """
        issues_by_index: dict[int, list[str]] = {}
        for item_index, (item, text) in enumerate(zip(block, refined, strict=True)):
            problems: list[str] = []
            original = str(item.get(source_field) or "")
            if not str(text or "").strip():
                problems.append("返回空提示词")
            else:
                problems.extend(
                    _validate_prompt_reference_identity(
                        original,
                        str(text),
                        _collect_prompt_reference_tokens(original),
                    )
                )
                if prompt_type == "video":
                    problems.extend(validate_natural_style(str(text)))
            if problems:
                issues_by_index[item_index] = problems
        return issues_by_index

    async def handle_refine_prompts(self, job: dict[str, Any]) -> dict[str, Any]:
        """全量提示词连续性精修：按类型依次分块处理，回填对应 override 字段。"""
        project_id = str(job["target_id"])
        current_project = self._project(project_id)
        input_data = json_loads(job.get("input_json"), {})
        chunk_size = max(2, int(input_data.get("chunk_size") or 6))
        prompt_types = [
            item
            for item in (input_data.get("prompt_types") or ["video"])
            if item in ("image", "video")
        ] or ["video"]
        params = input_data.get("params", {})
        with self.database.engine.connect() as connection:
            shot_count = connection.execute(
                select(func.count()).select_from(shot).where(shot.c.project_id == project_id)
            ).scalar_one()
        chunks_per_type = max(1, -(-shot_count // chunk_size))
        progress_total = chunks_per_type * len(prompt_types)
        per_type: list[dict[str, Any]] = []
        for order, prompt_type in enumerate(prompt_types):
            per_type.append(
                await self._refine_one_type(
                    job,
                    current_project,
                    prompt_type,
                    chunk_size=chunk_size,
                    params=params,
                    progress_offset=order * chunks_per_type,
                    progress_total=progress_total,
                )
            )
        return {
            "prompt_types": prompt_types,
            "applied": sum(item["applied"] for item in per_type),
            "skipped": sum(item["skipped"] for item in per_type),
            "changes": [change for item in per_type for change in item["changes"]],
            "failures": [failure for item in per_type for failure in item["failures"]],
            "per_type": per_type,
        }

    @staticmethod
    def _shot_quality_warnings(current: dict[str, Any]) -> list[str]:
        """对已入库的分镜复算质量警告，复用 ShotOutput 的判定逻辑。

        入库记录字段与 ShotOutput 不完全一致（如 dialogue 为 dict 列表），
        因此这里构造一个仅含判定所需字段的临时对象。
        """
        posture_verbs = ShotOutput.POSTURE_VERBS
        unfinished = ShotOutput.UNFINISHED_MARKERS
        warnings: list[str] = []
        end_state = str(current.get("end_state") or "")
        video_prompt = str(current.get("video_prompt_override") or "") or str(
            current.get("video_prompt") or ""
        )
        hit = [verb for verb in posture_verbs if verb in end_state]
        if (
            hit
            and not any(verb in video_prompt for verb in posture_verbs)
            and not any(marker in end_state for marker in unfinished)
        ):
            warnings.append(
                f"end_state 含姿态动词「{hit[0]}」，但 video_prompt 时间轴没有对应调度。"
                f"建议在时间轴补一段该动作（并相应增加 duration_sec），"
                f"或把 end_state 改为「仍…，准备{hit[0]}」的未完成表述。"
            )
        dialogue = [item for item in current.get("dialogue", []) if isinstance(item, dict)]
        duration = float(current.get("duration_sec") or 0)
        if duration < MIN_SHOT_DURATION_SEC or duration > MAX_SHOT_DURATION_SEC:
            warnings.append(
                f"分镜时长为{duration:g}秒，超出{MIN_SHOT_DURATION_SEC}-"
                f"{MAX_SHOT_DURATION_SEC}秒限制。"
            )
        dialogue_warning = ShotOutput.dialogue_duration_warning_for(
            dialogue,
            duration,
            str(current.get("action") or ""),
        )
        if dialogue_warning:
            warnings.append(dialogue_warning)
        timeline_warning = ShotOutput.timeline_conflict_warning(video_prompt)
        if timeline_warning:
            warnings.append(timeline_warning)
        return warnings

    @staticmethod
    def _dialogue_requires_split(current: dict[str, Any]) -> bool:
        dialogue = current.get("dialogue", [])
        action = str(current.get("action") or "")
        return ShotOutput.dialogue_char_count(dialogue) > ShotOutput.dialogue_capacity_for(
            MAX_SHOT_DURATION_SEC,
            action,
        )

    def quality_report(self, project_id: str) -> dict[str, Any]:
        """扫描全部分镜，返回存在质量问题的分镜清单，供前端展示与触发修复。"""
        self._project(project_id)
        items: list[dict[str, Any]] = []
        for current in self._shots_lightweight(project_id):
            warnings = self._shot_quality_warnings(current)
            if warnings:
                items.append(
                    {
                        "shot_id": current["id"],
                        "shot_no": current["shot_no"],
                        "chapter_no": current.get("chapter_no", 0),
                        "chapter_title": current.get("chapter_title", ""),
                        "duration_sec": current["duration_sec"],
                        "warnings": warnings,
                    }
                )
        return {"total": len(items), "items": items}

    def _job_cancelled(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        repository = getattr(self.jobs, "repository", None)
        if repository is None:
            return False
        record = repository.get(job_id)
        return record is None or record["status"] == "cancelled"

    def _raise_if_job_cancelled(self, job_id: str | None) -> None:
        if self._job_cancelled(job_id):
            raise _ShotExtractionCancelled("分镜提取任务已取消")

    def queue_quality_fix(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        """入队质量修复任务：只处理存在警告的分镜。"""
        current_project = self._project(project_id)
        report = self.quality_report(project_id)
        requested = {str(item) for item in (options.get("ids") or [])}
        targets = [
            item for item in report["items"] if not requested or item["shot_id"] in requested
        ]
        if not targets:
            raise bad_request("当前没有需要修复的分镜")
        return self.jobs.create(
            project_id=project_id,
            job_type="fix_shot_quality",
            target_type="project",
            target_id=project_id,
            provider_kind="text",
            provider_id=options.get("provider_id") or current_project["default_text_provider_id"],
            input_data={
                "ids": [item["shot_id"] for item in targets],
                "params": options.get("params", {}),
            },
            progress_total=len(targets),
        )

    async def handle_quality_fix(self, job: dict[str, Any]) -> dict[str, Any]:
        """逐个修复存在质量警告的分镜，只写回模型声明修改的字段。"""
        project_id = str(job["target_id"])
        current_project = self._project(project_id)
        input_data = json_loads(job.get("input_json"), {})
        requested = [str(item) for item in (input_data.get("ids") or [])]
        params = input_data.get("params", {})
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=job.get("provider_id") or current_project["default_text_provider_id"],
        )
        fixed = 0
        skipped = 0
        failures: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        total = len(requested)
        for index, shot_id in enumerate(requested, start=1):
            if self._job_cancelled(job["id"]):
                break
            try:
                current = self.get(shot_id)
            except ServiceError:
                skipped += 1
                failures.append({"shot_id": shot_id, "error": "分镜已被删除，跳过"})
                self.jobs.update_progress(job["id"], index, total)
                continue
            warnings = self._shot_quality_warnings(current)
            if not warnings:
                # 期间已被手动改好
                skipped += 1
                self.jobs.update_progress(job["id"], index, total)
                continue
            try:
                if self._dialogue_requires_split(current):
                    split_parts = [
                        {
                            key: value
                            for key, value in part.items()
                            if key in _SIGNATURE_FIELDS
                        }
                        for part in self._split_dialogue_shot(current)
                    ]
                    split_shots = self.split(shot_id, split_parts)
                    fixed += 1
                    changes.append(
                        {
                            "shot_id": shot_id,
                            "shot_no": current["shot_no"],
                            "changed_fields": ["duration_sec", "dialogue"],
                            "created_shot_ids": [item["id"] for item in split_shots],
                            "reason": (
                                "对白超过单镜15秒承载能力，"
                                f"已自动拆分为{len(split_shots)}个分镜"
                            ),
                        }
                    )
                    self.jobs.update_progress(
                        job["id"],
                        index,
                        total,
                        message=f"修复中 {index}/{total}",
                    )
                    continue
                effective_video_prompt = str(
                    current.get("video_prompt_override") or current.get("video_prompt") or ""
                )
                output = await provider.generate_json(
                    system_prompt=load_prompt("shot_quality_fix"),
                    user_prompt=(
                        f"分镜编号：镜{current['shot_no']}\n"
                        f"duration_sec：{current['duration_sec']}\n"
                        f"action：{current.get('action') or ''}\n"
                        f"start_state：{current.get('start_state') or ''}\n"
                        f"end_state：{current.get('end_state') or ''}\n"
                        f"video_prompt：{effective_video_prompt}\n"
                        f"dialogue：{json_dumps(current.get('dialogue', []))}\n\n"
                        "需要修复的问题：\n" + "\n".join(f"- {item}" for item in warnings)
                    ),
                    schema=ShotQualityFixOutput,
                    params=text_task_params(
                        ShotQualityFixOutput,
                        config["params"],
                        params,
                    ),
                )
                if self._job_cancelled(job["id"]):
                    break
                result = output.model_dump(mode="json", exclude_none=True)
                updates = {
                    name: result[name]
                    for name in result.get("changed_fields", [])
                    if name in result
                }
                if not updates:
                    skipped += 1
                    failures.append({"shot_id": shot_id, "error": "模型未返回任何修改"})
                else:
                    self.update(shot_id, updates, expected_revision=current["revision"])
                    fixed += 1
                    changes.append(
                        {
                            "shot_id": shot_id,
                            "shot_no": current["shot_no"],
                            "changed_fields": result.get("changed_fields", []),
                            "reason": result.get("reason", ""),
                        }
                    )
            except ServiceError as exc:
                if exc.status_code not in {404, 409}:
                    raise
                skipped += 1
                failures.append(
                    {
                        "shot_id": shot_id,
                        "shot_no": current["shot_no"],
                        "error": (
                            "分镜已被其他请求更新，本次跳过"
                            if exc.status_code == 409
                            else "分镜已被删除，跳过"
                        ),
                    }
                )
            except Exception as exc:
                failures.append(
                    {
                        "shot_id": shot_id,
                        "shot_no": current["shot_no"],
                        "error": sanitize_error_message(exc),
                    }
                )
            self.jobs.update_progress(job["id"], index, total, message=f"修复中 {index}/{total}")
        return {
            "total": total,
            "fixed": fixed,
            "skipped": skipped,
            "changes": changes,
            "failures": failures,
        }

    @staticmethod
    def _prompt_expected_revision(
        input_data: dict[str, Any],
        current: dict[str, Any],
    ) -> int | None:
        value = input_data.get("expected_revision")
        if type(value) is int and value >= 0:
            return value
        if "expected_revision" in input_data:
            return None
        return current["revision"]

    @staticmethod
    def _skipped_prompt_result(
        shot_id: str,
        generated: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "shot_id": shot_id,
            "skipped": True,
            "reason": "分镜已被其他请求更新，已保留最新内容",
            "prompt": generated or {},
        }
