import asyncio
import base64
import io
import logging
import os
import random
import re
import subprocess
import time
import zipfile
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from PIL import Image, UnidentifiedImageError
from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import Database, db
from app.dynamic_pipeline.visual_anchor import (
    compile_visual_bible,
    parse_visual_bible,
    visual_bible_brief,
)
from app.dynamic_pipeline.visual_validator import validate_visual_prompt_lenient
from app.models.tables import (
    api_provider,
    asset,
    asset_image,
    chapter,
    job,
    keyframe_version,
    project,
    shot,
    shot_audio,
    video_version,
    workflow_run,
    workflow_stage,
)
from app.prompts import load_prompt
from app.providers.base import ProviderError
from app.providers.text.parameters import text_task_params
from app.schemas import KeyframeQaOutput, ProviderPollResult
from app.services.constants import MAX_IMAGE_SIZE, MAX_VIDEO_SIZE
from app.services.director_plan import (
    director_bundle_from_llm,
    validate_shot_consistency,
)
from app.services.errors import ServiceError, bad_request, conflict, not_found
from app.services.ffmpeg_utils import run_in_ffmpeg_executor
from app.services.file_service import (
    FileServiceError,
    atomic_copy,
    download_url_atomic,
    file_service,
    project_media_url,
)
from app.services.job_service import JobService
from app.services.natural_video_prompt import (
    parse_reference_anchors,
    validate_prompt_references,
)
from app.services.prompt_service import (
    VISUAL_PROMPT_TEMPLATE_VERSION,
    compile_asset_prompt,
    compile_keyframe_prompt,
    compile_video_prompt,
    effective_video_duration,
    join_non_empty,
    resolve_asset_negative_prompt,
    resolve_video_description,
    resolve_visual_aspect_ratio,
    shot_template_context,
)
from app.services.provider_service import ProviderService
from app.services.setting_service import get_camera_policy
from app.services.shot_service import ShotService
from app.services.signature_service import (
    asset_image_signature,
    calculate_signature,
    is_stale,
    keyframe_signature,
    video_signature,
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

MediaKind = Literal["asset_image", "keyframe", "video"]


class JobCancelledError(RuntimeError):
    """任务被用户取消，媒体处理器应尽快中止轮询。"""


class MediaDependencyError(ServiceError):
    """媒体任务的前置依赖不存在或未成功完成。"""

    def __init__(self, detail: str) -> None:
        super().__init__(409, detail)


class ProviderPollTimeoutError(RuntimeError):
    """Provider 轮询无法继续但上游并非确认失败（超时，或任务已不存在）。

    两种情况都不应判定为最终失败：超时任务可能仍在生成；任务不存在时结果可能
    早已产出。调用方统一转入可重试的 interrupted 状态。
    """


_MEDIA_TABLES = {
    "asset_image": (asset_image, "asset_id"),
    "keyframe": (keyframe_version, "shot_id"),
    "video": (video_version, "shot_id"),
}

# 关键帧视觉质检：文字 Provider 启用视觉能力后，关键帧生成完成即自动质检；
# 不通过时自动换 seed 重新生成，同一分镜最多尝试 KEYFRAME_QA_MAX_ATTEMPTS 次。
_KEYFRAME_QA_MAX_ATTEMPTS = 3
_KEYFRAME_QA_PASS_SCORE = 70
_KEYFRAME_QA_PROVENANCE_KEY = "keyframe_qa"

_DELETED_MEDIA_ERROR = "__deleted_by_user__"
_ACTIVE_MEDIA_STATUSES = {"queued", "running", "waiting_provider", "downloading"}
# 允许被「提交前抢占」的媒体状态：queued 是首次提交，waiting_provider/downloading
# 是可重入的恢复态（重试继续轮询/下载，不重新提交 Provider）。
# 刻意不含 running：running 表示该版本已被某个执行流持有。
_CLAIMABLE_MEDIA_STATUSES = {"queued", "waiting_provider", "downloading"}
# gpt-image-2 及其已知渠道衍生模型前缀（不包含官方 gpt-image-1/-mini）。
_GPT_IMAGE_2_MODEL_PREFIXES = ("gpt-image-2",)
# 单个父级的媒体版本列表上限：列表用于版本切换，无需返回全部历史版本。
_MEDIA_VERSION_LIST_LIMIT = 200
# 动态依赖唤醒的单次扫描上限（该表当前无写入方的死路径，仅作防御）。
_DYNAMIC_DEPENDENT_QUERY_LIMIT = 500
# 「上游任务不存在」判定标记：适配器把 HTTP 失败统一包装为 ProviderError，
# 文本形如 "Provider 请求失败（HTTP 404）..."，据此降级为可重试状态。
_PROVIDER_TASK_MISSING_MARKERS = ("http 404", "http 410", "not found", "任务不存在")
_TERMINAL_JOB_STATUSES = {"completed", "failed", "cancelled", "interrupted"}
_DYNAMIC_PROTECTED_STATUSES = {
    "blocked",
    "cancelled",
    "failed",
    "interrupted",
    "partial_failed",
    "stale",
}
_MEDIA_VERSION_FILE_LOCK = RLock()


class _MediaSignaturePrefetch:
    """媒体版本列表签名计算的共享数据缓存。

    列表接口的签名需要项目记录、Job 输入快照和 Provider 参数，这些数据在同一
    父级下对所有版本行是共享的。逐行查询会产生 N+1；这里在列表开始时一次性
    预取，签名计算只做纯函数运算。
    """

    def __init__(self, project_record: dict[str, Any] | None) -> None:
        self.project_record = project_record
        self.job_inputs: dict[str, dict[str, Any]] = {}
        self.provider_params: dict[str, dict[str, Any]] = {}
        self.provider_records: dict[str, tuple[str, str]] = {}
        # 关键帧列表：分镜维度的有效签名与版本行无关，预取一次即可。
        self.shot_signature: str | None = None
        # 素材列表：场景族锚点路径与版本行无关，预取一次即可。
        self.family_anchor_resolved = False
        self.family_anchor_path: str | None = None

_GPT_IMAGE_2_SIZES = {
    # apib 按分辨率档位出图：这些像素尺寸只作为比例提示，
    # resolution=2k 时实际输出 2048 宽（3:2 / 16:9 保持）。
    # 实测 ai.rjk66.cn（OpenAI 兼容 relay）：请求 2560x1707 实际返回
    # 1536x1024、请求 2560x1440 实际返回 1672x941，即大尺寸会被静默缩图；
    # 只有 2048x1360 / 2048x1152 会按原尺寸输出真 2K，因此统一用这两个值。
    "character": "2048x1360",
    "scene": "2048x1152",
    "prop": "2048x1360",
    "keyframe": "2048x1152",
}
_ASSET_VISUAL_PROFILE_FIELDS = {
    "character": (
        "appearance",
        "face",
        "hair",
        "eyes",
        "body",
        "costume",
        "immutable_features",
    ),
    "scene": (
        "layout",
        "architecture",
        "space_keywords",
        "regions",
        "furnishings",
        "main_view",
    ),
    "prop": (
        "description",
        "silhouette",
        "front_structure",
        "material",
        "special_features",
    ),
}


class MediaService:
    def __init__(
        self,
        database: Database | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self.database = database or db
        self.jobs = jobs or JobService(self.database)
        self.providers = ProviderService(self.database)

    @staticmethod
    def _is_gpt_image_2_model(model: str) -> bool:
        """是否为 gpt-image-2 系（含渠道衍生名，如 gpt-image-2.5-sunburst）。

        刻意不使用宽泛的 "gpt-image" 前缀：官方 gpt-image-1 / gpt-image-1-mini
        走的是通用响应格式，套用 gpt-image-2 的 size/协议适配会产生错误请求。
        """
        normalized = model.strip().lower()
        return any(
            normalized.startswith(prefix) for prefix in _GPT_IMAGE_2_MODEL_PREFIXES
        )

    @staticmethod
    def _image_generation_params(
        model: str,
        target_type: str,
        params: dict[str, Any],
        *,
        provider_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = dict(params)
        # gpt-image-2 系列（含渠道衍生名如 gpt-image-2.5-sunburst）共用尺寸档位适配，
        # 与 http_image 适配器的 _is_gpt_image_model 判定保持一致。
        if MediaService._is_gpt_image_2_model(model):
            size = _GPT_IMAGE_2_SIZES.get(target_type)
            if size:
                result["size"] = (
                    size
                    if (
                        MediaService._provider_supports_gpt_image_2_2k(provider_config)
                        or target_type == "keyframe"
                    )
                    else "1536x1024"
                )
        return result

    @staticmethod
    def _provider_uses_apib(provider_config: dict[str, Any] | None) -> bool:
        if not provider_config:
            return False
        base_url = str(provider_config.get("base_url") or "").lower()
        protocol = str((provider_config.get("params") or {}).get("protocol") or "").lower()
        return protocol in {"apib", "apimart"} or "apib.ai" in base_url or "apimart.ai" in base_url

    @staticmethod
    def _provider_supports_gpt_image_2_2k(provider_config: dict[str, Any] | None) -> bool:
        """天悦 gpt-image-2 与 apib 一样支持 2K 档，按域名/协议识别。"""
        if not provider_config:
            return False
        if MediaService._provider_uses_apib(provider_config):
            return True
        base_url = str(provider_config.get("base_url") or "").lower()
        protocol = str((provider_config.get("params") or {}).get("protocol") or "").lower()
        return (
            protocol == "tianyue"
            or "api.tianyue.xyz" in base_url
            or "tianyue.xyz" in base_url
        )

    @staticmethod
    def _supports_multiple_video_inputs(provider: Any) -> bool:
        capability = getattr(provider, "supports_multiple_input_images", False)
        if callable(capability):
            capability = capability()
        return bool(capability) and callable(getattr(provider, "prepare_input_images", None))

    @staticmethod
    def _effective_video_duration(model: str, duration_sec: float) -> float | int:
        return effective_video_duration(model, duration_sec)

    @staticmethod
    def _has_visual_value(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            return any(MediaService._has_visual_value(item) for item in value.values())
        if isinstance(value, list):
            return any(MediaService._has_visual_value(item) for item in value)
        return value is not None

    @classmethod
    def _asset_has_generation_content(cls, current: dict[str, Any]) -> bool:
        if cls._has_visual_value(current.get("prompt")):
            return True
        profile = current.get("profile", {})
        if not isinstance(profile, dict):
            return False
        return any(
            cls._has_visual_value(profile.get(field_name))
            for field_name in _ASSET_VISUAL_PROFILE_FIELDS.get(current["asset_type"], ())
        )

    def _project(self, project_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(project).where(project.c.id == project_id)).first()
            )
        if record is None:
            raise not_found("项目")
        return record

    @staticmethod
    def _override_style_diagnostics(
        project_record: dict[str, Any],
        prompt: str,
    ) -> list[dict[str, Any]]:
        """用户覆盖提示词的画风冲突只读诊断（warning，不阻断用户自己的文案）。

        override 会直接替换编译提示词提交模型，不再注入 STYLE_ANCHOR；
        此处按项目画风（含结构化推导）做一次豁免口径的越权检查，
        结果由调用方以告警形式记录或返回给前端。
        """
        try:
            style_spec = compile_visual_bible(
                str(project_record.get("style_prompt") or ""),
                parse_visual_bible(project_record),
            )
            validator_style = {
                "style_prompt": str(project_record.get("style_prompt") or ""),
                **style_spec.model_dump(),
            }
            return [
                {
                    "code": item["code"],
                    "severity": item["level"],
                    "message": item["message"],
                    "details": item.get("details") or {},
                }
                for item in validate_visual_prompt_lenient(
                    prompt,
                    style=validator_style,
                    path="prompt_override",
                )
            ]
        except Exception:
            logger.exception("覆盖提示词画风校验失败")
            return []

    def _project_storage_name(self, project_id: str) -> str:
        current = self._project(project_id)
        return str(current.get("storage_name") or current["name"])

    def _asset(self, asset_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(asset).where(asset.c.id == asset_id)).first()
            )
        if record is None:
            raise not_found("素材")
        record["profile"] = json_loads(record["profile_json"], {})
        record["consistency_keywords"] = json_loads(record["consistency_json"], [])
        return record

    def _shot(self, shot_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(connection.execute(select(shot).where(shot.c.id == shot_id)).first())
        if record is None:
            raise not_found("分镜")
        for column in (
            "character_ids_json",
            "prop_ids_json",
            "positions_json",
            "expressions_json",
            "dialogue_json",
            "reference_bindings_json",
        ):
            record[column.removesuffix("_json")] = json_loads(record[column], [])
        record["director_plan"] = json_loads(record.get("director_plan_json") or "{}", {})
        return record

    def _chapter_folder_info(self, chapter_id: str | None) -> tuple[int | None, str]:
        """分镜媒体按章节分目录，这里取章号与标题用于拼路径。"""
        if not chapter_id:
            return None, ""
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(chapter.c.chapter_no, chapter.c.title).where(chapter.c.id == chapter_id)
            ).first()
        if row is None:
            return None, ""
        return int(row.chapter_no), str(row.title or "")

    def _chapter_project_id(self, chapter_id: str) -> str:
        """章节所属项目 ID，不存在时抛 404。"""
        with self.database.engine.connect() as connection:
            project_id = connection.execute(
                select(chapter.c.project_id).where(chapter.c.id == chapter_id)
            ).scalar()
        if not project_id:
            raise not_found("章节")
        return str(project_id)

    @staticmethod
    def _reference_role_label(role: str, name: str) -> str:
        labels = {
            "character_identity": "锁定角色身份与服装",
            "scene_layout": "锁定场景空间结构和光线",
            "prop_identity": "锁定物品外观、材质和结构",
            "previous_keyframe": "锁定上一镜构图与连续性",
        }
        return f"{name}，{labels.get(role, '锁定当前参考信息')}"

    @staticmethod
    def _readable_project_file(project_id: str, relative_path: str) -> Path | None:
        """项目内相对路径可读时返回绝对路径，否则返回 None（不抛异常）。"""
        try:
            path = file_service.resolve_project_path(project_id, relative_path)
        except (FileServiceError, OSError, ValueError):
            return None
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            return None
        return None

    @staticmethod
    def _is_dynamic_media_input(input_data: Mapping[str, Any]) -> bool:
        return bool(
            input_data.get("workflow_run_id")
            and input_data.get("workflow_stage_id")
            and (
                input_data.get("plan")
                or input_data.get("reference_plan")
                or input_data.get("reference_inputs")
            )
        )

    @staticmethod
    def _dynamic_reference_plan(input_data: Mapping[str, Any]) -> dict[str, Any]:
        direct = input_data.get("reference_plan")
        if isinstance(direct, Mapping):
            return dict(direct)
        plan = input_data.get("plan")
        if isinstance(plan, Mapping):
            provenance = plan.get("provenance_json") or plan.get("provenance")
            if isinstance(provenance, Mapping):
                reference_plan = provenance.get("reference_plan")
                if isinstance(reference_plan, Mapping):
                    return dict(reference_plan)
        provenance = input_data.get("provenance_json") or input_data.get("provenance")
        if isinstance(provenance, Mapping) and isinstance(
            provenance.get("reference_plan"), Mapping
        ):
            return dict(provenance["reference_plan"])
        return {}

    @classmethod
    def _dynamic_reference_sources(
        cls,
        input_data: Mapping[str, Any],
    ) -> list[tuple[str, str]]:
        """按 ReferencePlan index 保留本地文件和 URL 的混合顺序。"""
        reference_plan = cls._dynamic_reference_plan(input_data)
        raw_bindings = input_data.get("reference_bindings")
        slots = reference_plan.get("slots")
        if not isinstance(slots, list):
            slots = raw_bindings if isinstance(raw_bindings, list) else []
        mapping = reference_plan.get("text_mapping")
        mapping = mapping if isinstance(mapping, Mapping) else {}

        result: list[tuple[str, str]] = []
        consumed_local: set[str] = set()
        consumed_url: set[str] = set()
        ordered_slots = sorted(
            (item for item in slots if isinstance(item, Mapping)),
            key=lambda item: int(item.get("index", 0) or 0),
        )
        for slot in ordered_slots:
            index = int(slot.get("index", 0) or 0)
            mapped = mapping.get(f"@Image{index}", {})
            mapped = mapped if isinstance(mapped, Mapping) else {}
            source = str(mapped.get("source") or "").strip().casefold()
            local = str(
                mapped.get("local_file")
                or mapped.get("local")
                or mapped.get("path")
                or (slot.get("relative_path") or "")
            ).strip()
            url = str(
                mapped.get("url")
                or (slot.get("provider_url") or "")
            ).strip()
            if source == "url" and url:
                result.append(("url", url))
                consumed_url.add(url)
            elif source == "local" and local:
                result.append(("local", local))
                consumed_local.add(local)
            elif local:
                result.append(("local", local))
                consumed_local.add(local)
            elif url:
                result.append(("url", url))
                consumed_url.add(url)

        raw_inputs = input_data.get("reference_inputs")
        if isinstance(raw_inputs, Mapping):
            local_values = raw_inputs.get("local", [])
            url_values = raw_inputs.get("url", [])
        else:
            local_values = input_data.get("reference_files", [])
            url_values = input_data.get("reference_urls", [])
        for value in local_values if isinstance(local_values, list) else []:
            text = str(value or "").strip()
            if text and text not in consumed_local:
                result.append(("local", text))
                consumed_local.add(text)
        for value in url_values if isinstance(url_values, list) else []:
            text = str(value or "").strip()
            if text and text not in consumed_url:
                result.append(("url", text))
                consumed_url.add(text)
        return result

    @staticmethod
    def _dynamic_local_path(project_id: str, value: str) -> Path | None:
        candidate = Path(value)
        if not candidate.is_absolute():
            return MediaService._readable_project_file(project_id, value)
        try:
            root = file_service.project_path(project_id).resolve()
            resolved = candidate.resolve()
            resolved.relative_to(root)
            if resolved.is_file() and resolved.stat().st_size > 0:
                return resolved
        except (FileServiceError, OSError, ValueError):
            return None
        return None

    async def _dynamic_reference_files(
        self,
        project_id: str,
        job_id: str,
        input_data: Mapping[str, Any],
    ) -> tuple[list[Path], list[str]]:
        """将动态 ReferencePlan 的本地路径和 URL 转为有序的本地输入文件。"""
        sources = self._dynamic_reference_sources(input_data)
        paths: list[Path] = []
        temporary: list[str] = []
        for index, (kind, value) in enumerate(sources, start=1):
            if kind == "local":
                path = self._dynamic_local_path(project_id, value)
                if path is None:
                    raise conflict(f"动态参考图文件不存在或为空：{value}")
                paths.append(path)
                continue
            if not self._provider_url_usable(value):
                raise conflict(f"动态参考图 URL 无效或已过期：{value}")
            relative = (
                Path("temp")
                / "dynamic-references"
                / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', job_id)}-{index}.img"
            ).as_posix()
            try:
                target = await asyncio.to_thread(
                    download_url_atomic,
                    value,
                    file_service.resolve_project_path(project_id, relative),
                    timeout=120,
                )
            except (FileServiceError, OSError) as exc:
                raise conflict(f"动态参考图 URL 下载失败：{value}") from exc
            if not target.is_file() or target.stat().st_size <= 0:
                raise conflict(f"动态参考图 URL 下载后为空：{value}")
            paths.append(target)
            temporary.append(relative)
        return paths, temporary

    @staticmethod
    def _cleanup_dynamic_reference_files(project_id: str, paths: list[str]) -> None:
        for relative in paths:
            try:
                file_service.delete_file(project_id, relative)
            except (FileServiceError, OSError) as exc:
                # 不抛错导致任务失败：临时文件残留可以下次清理，
                # 但要日志可见，便于巡检 /workspace/projects/<id>/temp/dynamic-references。
                logger.warning(
                    "动态参考图临时文件清理失败：project=%s path=%s error=%s",
                    project_id,
                    relative,
                    sanitize_error_message(exc),
                )

    @staticmethod
    def _prompt_reference_count(prompt: str) -> int:
        indexes = [int(value) for value in re.findall(r"@Image(\d+)", prompt or "")]
        return max(indexes, default=0)

    @staticmethod
    def _safe_storage_token(value: Any) -> str:
        raw = str(value or "")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw) or "media"
        return safe if len(safe) <= 80 else f"media-{calculate_signature(raw)[:40]}"

    async def _wait_for_job_dependencies(self, job_record: Mapping[str, Any]) -> None:
        raw_dependencies = job_record.get("depends_on")
        if not isinstance(raw_dependencies, list):
            input_data = job_record.get("input_data")
            raw_dependencies = (
                input_data.get("depends_on", [])
                if isinstance(input_data, Mapping)
                else []
            )
        dependencies = [str(item).strip() for item in raw_dependencies if str(item).strip()]
        if not dependencies:
            return
        async with asyncio.timeout(120):
            while True:
                pending = False
                for dependency_id in dependencies:
                    dependency = self.jobs.repository.get(dependency_id)
                    if dependency is None:
                        raise MediaDependencyError(f"媒体任务依赖不存在：{dependency_id}")
                    status = str(dependency.get("status") or "")
                    if status == "completed":
                        continue
                    if status in _TERMINAL_JOB_STATUSES:
                        raise MediaDependencyError(
                            f"媒体任务依赖未成功完成：{dependency_id}（{status}）"
                        )
                    pending = True
                if not pending:
                    return
                await asyncio.sleep(settings.provider_poll_interval_sec)

    def _record_dynamic_media_failure(
        self,
        job_record: Mapping[str, Any],
        input_data: Mapping[str, Any],
        error: Any,
    ) -> None:
        run_id = str(job_record.get("workflow_run_id") or input_data.get("workflow_run_id") or "")
        stage_id = str(
            job_record.get("workflow_stage_id") or input_data.get("workflow_stage_id") or ""
        )
        if not run_id or not stage_id:
            return
        message = sanitize_error_message(error) or "动态媒体任务失败"
        job_id = str(job_record.get("id") or "")
        try:
            with self.database.engine.begin() as connection:
                current_job = row_dict(
                    connection.execute(select(job).where(job.c.id == job_id)).first()
                )
                run = row_dict(
                    connection.execute(
                        select(workflow_run).where(workflow_run.c.id == run_id)
                    ).first()
                )
                stage = row_dict(
                    connection.execute(
                        select(workflow_stage).where(
                            workflow_stage.c.id == stage_id,
                            workflow_stage.c.workflow_run_id == run_id,
                        )
                    ).first()
                )
                if (
                    current_job is None
                    or run is None
                    or stage is None
                    or current_job.get("status") not in _ACTIVE_MEDIA_STATUSES
                    or str(current_job.get("input_signature") or "")
                    != str(job_record.get("input_signature") or "")
                ):
                    return
                latest = row_dict(
                    connection.execute(
                        select(workflow_stage)
                        .where(
                            workflow_stage.c.workflow_run_id == run_id,
                            workflow_stage.c.stage_key == stage.get("stage_key"),
                        )
                        .order_by(
                            workflow_stage.c.attempt.desc(),
                            workflow_stage.c.updated_at.desc(),
                            workflow_stage.c.id.desc(),
                        )
                        .limit(1)
                    ).first())
                expected_signature = str(
                    input_data.get("workflow_stage_input_signature")
                    or json_loads(
                        stage.get("provenance_json") if stage else None,
                        {},
                    ).get("upstream_input_signature", "")
                )
                if (
                    latest is None
                    or latest.get("id") != stage_id
                    or (
                        expected_signature
                        and str(stage.get("input_signature") or "") != expected_signature
                    )
                    or str(run.get("status")) in {"cancelled", "stale", "blocked"}
                    or str(stage.get("status")) in {"cancelled", "stale", "blocked"}
                ):
                    return
                now = utc_now()
                failure_ref = {
                    "capture_mode": "dynamic_media_failure",
                    "job_id": job_id,
                    "input_signature": current_job.get("input_signature") or "",
                    "error": message,
                }
                output_refs = json_loads(stage.get("output_refs_json"), [])
                output_refs = output_refs if isinstance(output_refs, list) else []
                output_refs.append(failure_ref)
                stage_result = connection.execute(
                    update(workflow_stage)
                    .where(
                        workflow_stage.c.id == stage_id,
                        workflow_stage.c.workflow_run_id == run_id,
                        workflow_stage.c.attempt == latest.get("attempt"),
                        workflow_stage.c.input_signature == stage.get("input_signature"),
                        workflow_stage.c.updated_at == stage.get("updated_at"),
                        workflow_stage.c.status.not_in(("cancelled", "stale", "blocked")),
                    )
                    .values(
                        status="partial_failed",
                        error=f"媒体任务 {job_id} 失败：{message}",
                        output_refs_json=json_dumps(output_refs),
                        finished_at=now,
                        updated_at=now,
                    )
                )
                if stage_result.rowcount != 1:
                    # stage 状态已并发变化：抛错回滚整个事务，避免 stage 已更新
                    # 而 run 未更新的半提交状态（外层 except 兜底返回）。
                    raise RuntimeError("workflow stage 状态已变化，放弃失败汇总更新")
                run_result = connection.execute(
                    update(workflow_run)
                    .where(
                        workflow_run.c.id == run_id,
                        workflow_run.c.revision == run.get("revision"),
                        workflow_run.c.updated_at == run.get("updated_at"),
                        workflow_run.c.status.not_in(("cancelled", "stale", "blocked")),
                    )
                    .values(
                        status="partial_failed",
                        error=f"动态媒体任务 {job_id} 失败：{message}",
                        # revision 只在状态发生实质变化时 +1：partial_failed 重复
                        # 写入同一状态时不再重复 bump，避免无意义的 revision 膨胀。
                        revision=workflow_run.c.revision
                        + (
                            1
                            if str(run.get("status") or "") != "partial_failed"
                            else 0
                        ),
                        updated_at=now,
                    )
                )
                if run_result.rowcount != 1:
                    # run 状态已并发变化：回滚已执行的 stage 更新，避免半提交。
                    raise RuntimeError("workflow run 状态已变化，放弃失败汇总更新")
        except Exception:
            # 媒体 Job 的原始失败仍由 Runner 记录；状态汇总失败不能掩盖原始错误。
            return

    def _enqueue_dynamic_dependents(self, completed_job_id: str) -> None:
        runner = getattr(self.jobs, "runner", None)
        enqueue = getattr(runner, "enqueue", None)
        if not callable(enqueue):
            return
        try:
            with self.database.engine.connect() as connection:
                project_id = connection.scalar(
                    select(job.c.project_id).where(job.c.id == completed_job_id)
                )
                if not project_id:
                    return
                rows = connection.execute(
                    select(job)
                    .where(
                        job.c.workflow_run_id.is_not(None),
                        # 依赖唤醒只需要看同一项目：全表扫描会跨项目拉取，
                        # 项目多时是明显的无用负载。
                        job.c.project_id == project_id,
                        job.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES | {"queued"})),
                    )
                    .order_by(job.c.created_at.desc())
                    .limit(_DYNAMIC_DEPENDENT_QUERY_LIMIT)
                ).all()
            for row in rows:
                record = row_dict(row) or {}
                dependencies = json_loads(record.get("depends_on_json"), [])
                if not isinstance(dependencies, list) or completed_job_id not in dependencies:
                    continue
                all_completed = True
                with self.database.engine.connect() as connection:
                    for dependency_id in dependencies:
                        status = (
                            "completed"
                            if str(dependency_id) == completed_job_id
                            else connection.scalar(
                                select(job.c.status).where(job.c.id == str(dependency_id))
                            )
                        )
                        if status != "completed":
                            all_completed = False
                            break
                if all_completed and record.get("status") == "queued":
                    try:
                        enqueue(str(record["id"]))
                    except Exception:
                        # 入队失败不掩盖主流程；记录告警后交给恢复流程重新入队。
                        logger.warning(
                            "动态媒体任务 %s 入队失败，等待恢复流程重新入队",
                            record["id"],
                            exc_info=True,
                        )
        except Exception:
            return

    def _complete_dynamic_media_job(
        self,
        job_record: Mapping[str, Any],
        input_data: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> bool:
        if not self._is_dynamic_media_input(input_data):
            return False
        job_id = str(job_record.get("id") or "")
        if not job_id:
            return False
        try:
            with self.database.engine.begin() as connection:
                updated = connection.execute(
                    update(job)
                    .where(
                        job.c.id == job_id,
                        job.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES)),
                        job.c.input_signature == job_record.get("input_signature"),
                    )
                    .values(
                        status="completed",
                        progress_current=job.c.progress_total,
                        message="任务完成",
                        error="",
                        result_json=json_dumps(dict(result)),
                        finished_at=utc_now(),
                        updated_at=utc_now(),
                    )
                )
            return updated.rowcount == 1
        except Exception:
            return False

    def _validate_dynamic_media_state(
        self,
        job_record: Mapping[str, Any],
        input_data: Mapping[str, Any],
        version: Mapping[str, Any],
    ) -> None:
        run_id = str(job_record.get("workflow_run_id") or input_data.get("workflow_run_id") or "")
        stage_id = str(
            job_record.get("workflow_stage_id") or input_data.get("workflow_stage_id") or ""
        )
        if not run_id and not stage_id:
            return
        if not run_id or not stage_id:
            raise conflict("动态媒体任务缺少完整的 run/stage 关联")
        provenance = json_loads(version.get("provenance_json"), {})
        expected_signature = str(
            input_data.get("workflow_stage_input_signature")
            or (
                provenance.get("upstream_input_signature", "")
                if isinstance(provenance, dict)
                else ""
            )
            or ""
        )
        with self.database.engine.connect() as connection:
            run = connection.execute(
                select(workflow_run).where(workflow_run.c.id == run_id)
            ).first()
            stage = connection.execute(
                select(workflow_stage).where(
                    workflow_stage.c.id == stage_id,
                    workflow_stage.c.workflow_run_id == run_id,
                )
            ).first()
            latest_stage = None
            if stage is not None:
                latest_stage = connection.execute(
                    select(workflow_stage)
                    .where(
                        workflow_stage.c.workflow_run_id == run_id,
                        workflow_stage.c.stage_key == stage.stage_key,
                    )
                    .order_by(
                        workflow_stage.c.attempt.desc(),
                        workflow_stage.c.updated_at.desc(),
                        workflow_stage.c.id.desc(),
                    )
                    .limit(1)
                ).first()
            current_job = connection.execute(
                select(
                    job.c.input_signature,
                    job.c.workflow_run_id,
                    job.c.workflow_stage_id,
                    job.c.status,
                ).where(job.c.id == job_record.get("id"))
            ).first()
        if run is None or stage is None or latest_stage is None:
            raise conflict("动态媒体任务关联的 run/stage 不存在")
        if str(latest_stage.id) != stage_id:
            raise conflict("动态媒体任务关联的 stage attempt 已过期，拒绝覆盖新结果")
        if current_job is None or str(current_job.workflow_stage_id or "") != stage_id:
            raise conflict("动态媒体任务关联的 Job 已切换到新的 stage，拒绝覆盖新结果")
        if str(current_job.workflow_run_id or "") != run_id:
            raise conflict("动态媒体任务关联的 Job 已切换到新的 run，拒绝覆盖新结果")
        if str(current_job.status or "") not in _ACTIVE_MEDIA_STATUSES:
            raise conflict("动态媒体 Job 已不处于可提交状态，拒绝激活旧结果")
        job_signature = str(current_job.input_signature or input_data.get("input_signature") or "")
        version_signature = str(version.get("input_signature") or "")
        if job_signature and str(
            job_record.get("input_signature") or job_signature
        ) != job_signature:
            raise conflict("动态媒体 Job input_signature 已变化，拒绝覆盖新结果")
        if version_signature and job_signature and version_signature != job_signature:
            raise conflict("动态媒体版本与 Job input_signature 不一致，拒绝覆盖新结果")
        if (
            str(run.status) in _DYNAMIC_PROTECTED_STATUSES
            or str(stage.status) in _DYNAMIC_PROTECTED_STATUSES
        ):
            raise conflict("动态媒体任务关联的 run/stage 已取消或过期，拒绝激活旧媒体")
        if expected_signature and str(stage.input_signature or "") != expected_signature:
            raise conflict("动态媒体任务的 stage 签名已变化，拒绝激活旧媒体")
        expected_attempt = input_data.get("workflow_stage_attempt") or (
            provenance.get("workflow_stage_attempt") if isinstance(provenance, dict) else None
        )
        if expected_attempt is not None and str(latest_stage.attempt) != str(expected_attempt):
            raise conflict("动态媒体任务的 stage attempt 已变化，拒绝激活旧媒体")

    def _binding_reference_items(
        self,
        project_id: str,
        bindings: list[dict[str, Any]],
    ) -> list[tuple[Path, str]]:
        return [
            (Path(item["path"]), item["label"])
            for item in self._binding_reference_sources(project_id, bindings)
        ]

    def _binding_reference_sources(
        self,
        project_id: str,
        bindings: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        with self.database.engine.connect() as connection:
            for binding in bindings:
                role = str(binding.get("role", ""))
                if binding.get("asset_image_id"):
                    record = connection.execute(
                        select(
                            asset_image.c.file_path,
                            asset_image.c.provider_url,
                            asset.c.name,
                        )
                        .join(asset, asset.c.id == asset_image.c.asset_id)
                        .where(
                            asset_image.c.id == binding["asset_image_id"],
                            asset.c.project_id == project_id,
                        )
                    ).first()
                    relative = record.file_path if record else ""
                    name = str(record.name) if record else ""
                    url = str(record.provider_url or "") if record else ""
                elif binding.get("keyframe_id"):
                    record = connection.execute(
                        select(
                            keyframe_version.c.file_path,
                            keyframe_version.c.provider_url,
                            shot.c.shot_no,
                        )
                        .join(shot, shot.c.id == keyframe_version.c.shot_id)
                        .where(
                            keyframe_version.c.id == binding["keyframe_id"],
                            shot.c.project_id == project_id,
                        )
                    ).first()
                    relative = record.file_path if record else ""
                    name = f"上一镜分镜 {record.shot_no}" if record else ""
                    url = str(record.provider_url or "") if record else ""
                else:
                    relative = ""
                    name = ""
                    url = ""
                if not relative:
                    continue
                path = file_service.resolve_project_path(project_id, relative)
                if path.is_file() and path.stat().st_size > 0:
                    items.append(
                        {
                            "path": path,
                            "label": self._reference_role_label(role, name),
                            "url": url,
                        }
                    )
        return items

    @staticmethod
    def _provider_url_usable(url: str) -> bool:
        if not str(url or "").startswith(("http://", "https://")):
            return False
        try:
            query = parse_qs(urlsplit(url).query)
            expires = query.get("Expires", [])
            if not expires:
                return True
            expires_value = str(expires[0])
            try:
                expires_epoch = int(expires_value)
            except ValueError:
                # 支持 HTTP-date（如 "Wed, 21 Oct 2026 07:28:00 GMT"）：
                # 解析失败时按「无过期时间」处理，避免误判 URL 不可用。
                parsed = parsedate_to_datetime(expires_value)
                expires_epoch = int(parsed.timestamp()) if parsed is not None else 0
            if expires_epoch and expires_epoch <= int(time.time()):
                return False
        except (TypeError, ValueError):
            return False
        return True

    def _store_provider_url(self, table: Any, version_id: str, url: str) -> None:
        if not self._provider_url_usable(url):
            return
        with self.database.engine.begin() as connection:
            result = connection.execute(
                update(table)
                .where(table.c.id == version_id)
                .values(provider_url=str(url))
            )
        if result.rowcount != 1:
            # 版本行可能已被并发删除：不能静默丢弃，记录后由调用方继续。
            logger.warning("媒体版本 provider_url 写入未命中：version=%s", version_id)

    def _resolve_shot_reference_bindings(
        self,
        current: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if not current.get("scene_asset_id"):
            # 手动分镜可以不绑定任何素材直接生成；
            # 只要存在角色/物品/参考绑定，仍必须提供场景素材。
            if (
                current.get("character_ids")
                or current.get("prop_ids")
                or current.get("reference_bindings")
            ):
                raise conflict("分镜尚未绑定场景素材，请先在分镜编辑中绑定场景素材")
            return []
        requested: list[tuple[str, str]] = [
            (current["scene_asset_id"], "scene_layout"),
            *((item, "character_identity") for item in current["character_ids"]),
            *((item, "prop_identity") for item in current["prop_ids"]),
        ]
        requested_keys = {(role, asset_id) for asset_id, role in requested if asset_id}
        for binding in current["reference_bindings"]:
            role = str(binding.get("role", ""))
            asset_id = binding.get("asset_id")
            key = (role, asset_id)
            # 只排除 previous_keyframe：上一镜末帧由连续性单独管理，不属于素材绑定。
            # 其余 role 必须保留（即使不在 scene_asset_id/character_ids/prop_ids 中）：
            # 那是用户的人工绑定，丢弃后会被 _refresh_shot_reference_bindings 落库删除，
            # 且不再参与媒体签名，导致素材改名后媒体不再标记 stale。
            # 重复项按 (role, asset_id) 去重，已有绑定不重复追加。
            if asset_id and role != "previous_keyframe" and key not in requested_keys:
                requested.append((asset_id, role))
                requested_keys.add(key)

        refreshed: list[dict[str, Any]] = []
        missing: list[str] = []
        type_labels = {
            "character_identity": "角色",
            "scene_layout": "场景",
            "prop_identity": "物品",
        }
        with self.database.engine.connect() as connection:
            for asset_id, role in requested:
                if not asset_id:
                    continue
                asset_record = connection.execute(
                    select(asset.c.name).where(
                        asset.c.id == asset_id,
                        asset.c.project_id == current["project_id"],
                    )
                ).first()
                image_record = self._current_scene_image_for_shot(
                    connection,
                    current,
                    asset_id,
                    role,
                )
                image_path = (
                    file_service.resolve_project_path(
                        current["project_id"],
                        image_record.file_path,
                    )
                    if image_record and image_record.file_path
                    else None
                )
                if (
                    asset_record is None
                    or image_record is None
                    or image_path is None
                    or not image_path.is_file()
                    or image_path.stat().st_size <= 0
                ):
                    name = str(asset_record.name) if asset_record else str(asset_id)
                    missing.append(f"{type_labels.get(role, '素材')}「{name}」")
                    continue
                refreshed.append(
                    {
                        "role": role,
                        "asset_id": asset_id,
                        "asset_image_id": image_record.id,
                    }
                )
        if missing:
            raise conflict(
                f"以下分镜素材缺少已完成的当前图片：{'、'.join(missing)}。"
                "请先在素材库生成或上传图片"
            )

        previous_bindings = [
            binding
            for binding in current["reference_bindings"]
            if binding.get("role") == "previous_keyframe"
        ]
        with self.database.engine.connect() as connection:
            for binding in previous_bindings:
                record = connection.execute(
                    select(keyframe_version.c.file_path)
                    .join(shot, shot.c.id == keyframe_version.c.shot_id)
                    .where(
                        keyframe_version.c.id == binding.get("keyframe_id"),
                        shot.c.project_id == current["project_id"],
                    )
                ).first()
                path = (
                    file_service.resolve_project_path(
                        current["project_id"],
                        record.file_path,
                    )
                    if record and record.file_path
                    else None
                )
                if path is None or not path.is_file() or path.stat().st_size <= 0:
                    raise conflict("上一镜关键帧参考图文件不存在或为空，请重新生成或上传关键帧")
        refreshed.extend(previous_bindings)
        return refreshed

    def _current_scene_image_for_shot(
        self,
        connection: Any,
        current: dict[str, Any],
        asset_id: str,
        role: str,
    ) -> Any | None:
        """返回分镜生成关键帧时应使用的素材参考图记录。

        统一使用当前素材图（is_current=1 的最新完成版本）作为图生图参考，
        不再区分设定展板与干净参考图。
        """
        return connection.execute(
            select(asset_image.c.id, asset_image.c.file_path)
            .where(
                asset_image.c.asset_id == asset_id,
                asset_image.c.is_current.is_(True),
                asset_image.c.status == "completed",
            )
            .order_by(asset_image.c.version_no.desc())
        ).first()

    def _refresh_shot_reference_bindings(self, current: dict[str, Any]) -> dict[str, Any]:
        latest = current
        for attempt in range(3):
            refreshed = self._resolve_shot_reference_bindings(latest)
            if refreshed == latest["reference_bindings"]:
                confirmed = self._shot(latest["id"])
                if confirmed["revision"] == latest["revision"]:
                    return confirmed
                latest = confirmed
                continue
            try:
                return ShotService(self.database, self.jobs).update(
                    latest["id"],
                    {"reference_bindings": refreshed},
                    expected_revision=latest["revision"],
                )
            except ServiceError as exc:
                if exc.status_code != 409 or attempt == 2:
                    raise
                latest = self._shot(latest["id"])
        raise conflict("分镜参考图绑定正在变化，请稍后重试")

    def _shot_template_context(
        self,
        current: dict[str, Any],
        prev_end_state: str = "",
    ) -> dict[str, Any]:
        asset_ids = [
            item
            for item in [
                current.get("scene_asset_id"),
                *current.get("character_ids", []),
                *current.get("prop_ids", []),
            ]
            if item
        ]
        names: dict[str, str] = {}
        character_costumes: dict[str, str] = {}
        if asset_ids:
            with self.database.engine.connect() as connection:
                for row in connection.execute(
                    select(
                        asset.c.id,
                        asset.c.name,
                        asset.c.asset_type,
                        asset.c.profile_json,
                    ).where(asset.c.id.in_(asset_ids))
                ):
                    names[row.id] = row.name
                    if row.asset_type == "character":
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
                            character_costumes[row.name] = "，".join(parts)
        return shot_template_context(
            current, names, prev_end_state, character_costumes=character_costumes
        )

    @staticmethod
    def _decode_version(record: dict[str, Any], project_id: str) -> dict[str, Any]:
        result = dict(record)
        result["is_current"] = bool(result["is_current"])
        if result.get("error") != _DELETED_MEDIA_ERROR:
            result["error"] = sanitize_error_message(result.get("error", ""))
        for column in ("reference_files_json", "reference_bindings_json"):
            if column in result:
                result[column] = json_loads(result[column], [])
                result[column.removesuffix("_json")] = result[column]
        if result.get("file_path"):
            result["file_url"] = project_media_url(project_id, result["file_path"])
            result["media_url"] = result["file_url"]
        return result

    def _build_signature_prefetch(
        self,
        connection: Any,
        project_id: str,
        records: list[dict[str, Any]],
    ) -> _MediaSignaturePrefetch:
        """一次性预取列表签名所需的共享数据（项目、Job 输入、Provider 参数）。"""
        prefetch = _MediaSignaturePrefetch(
            row_dict(
                connection.execute(select(project).where(project.c.id == project_id)).first()
            )
        )
        version_ids = [str(record["id"]) for record in records]
        if version_ids:
            # 同一 version 可能有多次任务（重试）：按 created_at 升序覆盖，
            # 保留最后一次入队的 input_json，与 _job_input 的 desc+limit(1) 等价。
            for row in connection.execute(
                select(job.c.target_id, job.c.input_json)
                .where(job.c.target_id.in_(version_ids))
                .order_by(job.c.created_at.asc())
            ):
                prefetch.job_inputs[str(row.target_id)] = json_loads(row.input_json, {})
        provider_ids = sorted(
            {str(record["provider_id"]) for record in records if record.get("provider_id")}
        )
        if provider_ids:
            for row in connection.execute(
                select(
                    api_provider.c.id,
                    api_provider.c.model,
                    api_provider.c.updated_at,
                    api_provider.c.params_json,
                ).where(api_provider.c.id.in_(provider_ids))
            ):
                key = str(row.id)
                prefetch.provider_records[key] = (
                    str(row.model or ""),
                    str(row.updated_at or ""),
                )
                prefetch.provider_params[key] = json_loads(row.params_json, {})
        return prefetch

    @staticmethod
    def _job_input(
        connection: Any,
        version_id: str,
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> dict[str, Any]:
        if prefetch is not None:
            return prefetch.job_inputs.get(str(version_id), {})
        raw = connection.execute(
            select(job.c.input_json)
            .where(job.c.target_id == version_id)
            .order_by(job.c.created_at.desc())
            .limit(1)
        ).scalar()
        return json_loads(raw, {})

    @staticmethod
    def _job_params(
        connection: Any,
        input_data: dict[str, Any],
        provider_id: str | None,
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> dict[str, Any]:
        overrides = input_data.get("params", {})
        if not provider_id:
            return overrides
        if prefetch is not None:
            provider_params = prefetch.provider_params.get(str(provider_id), {})
        else:
            provider_params = json_loads(
                connection.execute(
                    select(api_provider.c.params_json).where(api_provider.c.id == provider_id)
                ).scalar(),
                {},
            )
        return {**provider_params, **overrides}

    def _provider_model_value(
        self,
        connection: Any,
        provider_id: str | None,
        fallback: str,
        input_data: dict[str, Any],
        created_at: str,
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> str:
        if not provider_id:
            return fallback
        if prefetch is not None:
            cached = prefetch.provider_records.get(str(provider_id))
            if cached is None:
                return fallback
            return self._provider_model_value_from_record(
                cached[0],
                cached[1],
                fallback,
                input_data,
                created_at,
            )
        provider_record = connection.execute(
            select(api_provider.c.model, api_provider.c.updated_at).where(
                api_provider.c.id == provider_id
            )
        ).first()
        if provider_record is None:
            return fallback
        return self._provider_model_value_from_record(
            str(provider_record.model or ""),
            str(provider_record.updated_at or ""),
            fallback,
            input_data,
            created_at,
        )

    @staticmethod
    def _provider_model_value_from_record(
        model: str,
        updated_at: str,
        fallback: str,
        input_data: dict[str, Any],
        created_at: str,
    ) -> str:
        queued_provider_updated_at = input_data.get("provider_updated_at")
        if isinstance(queued_provider_updated_at, str) and queued_provider_updated_at:
            if updated_at == queued_provider_updated_at:
                return fallback
            return str(model or fallback)
        if updated_at > created_at:
            return str(model or fallback)
        return fallback

    def _asset_expected_signature(
        self,
        connection: Any,
        record: dict[str, Any],
        current: dict[str, Any],
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> str:
        input_data = self._job_input(connection, record["id"], prefetch)
        params = self._job_params(connection, input_data, record["provider_id"], prefetch)
        project_record = self._signature_project_record(connection, current, prefetch)
        # 场景族成员：期望参考按当前锚点图重算，锚点图重生成后成员图应标记 stale。
        reference_files = record["reference_files_json"]
        if prefetch is not None and prefetch.family_anchor_resolved:
            family_anchor_path = prefetch.family_anchor_path
        else:
            family_anchor_path = self._expected_family_anchor_path(connection, record, current)
        if family_anchor_path is not None:
            reference_files = [family_anchor_path] if family_anchor_path else []
        return asset_image_signature(
            self._effective_asset_signature(current, project_record),
            record["provider_id"] or "uploaded",
            self._provider_model_value(
                connection,
                record["provider_id"],
                record["model"],
                input_data,
                record["created_at"],
                prefetch,
            ),
            params,
            reference_files,
        )

    def _signature_project_record(
        self,
        connection: Any,
        current: dict[str, Any],
        prefetch: _MediaSignaturePrefetch | None,
    ) -> dict[str, Any]:
        project_record = (
            prefetch.project_record
            if prefetch is not None
            else row_dict(
                connection.execute(
                    select(project).where(project.c.id == current["project_id"])
                ).first()
            )
        )
        if project_record is None:
            raise not_found("项目")
        return project_record

    def _keyframe_expected_signature(
        self,
        connection: Any,
        record: dict[str, Any],
        current: dict[str, Any],
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> str:
        input_data = self._job_input(connection, record["id"], prefetch)
        params = self._job_params(connection, input_data, record["provider_id"], prefetch)
        project_record = self._signature_project_record(connection, current, prefetch)
        effective_shot = (
            prefetch.shot_signature
            if prefetch is not None and prefetch.shot_signature is not None
            else self._effective_shot_signature(current, project_record)
        )
        # 参考绑定与入队口径一致，感知分镜绑定的真实变化。
        expected_bindings = current["reference_bindings"]
        return keyframe_signature(
            effective_shot,
            expected_bindings,
            record["provider_id"] or "uploaded",
            self._provider_model_value(
                connection,
                record["provider_id"],
                record["model"],
                input_data,
                record["created_at"],
                prefetch,
            ),
            params,
        )

    def _video_expected_signature(
        self,
        connection: Any,
        record: dict[str, Any],
        current: dict[str, Any],
        prefetch: _MediaSignaturePrefetch | None = None,
    ) -> str:
        input_data = self._job_input(connection, record["id"], prefetch)
        params = self._job_params(connection, input_data, record["provider_id"], prefetch)
        project_record = self._signature_project_record(connection, current, prefetch)
        # 参考绑定基于「当前分镜绑定」，感知分镜绑定变化。
        supports_multiple_input_images = bool(
            input_data.get("supports_multiple_input_images") is True
        )
        if supports_multiple_input_images:
            snapshot_bindings = current["reference_bindings"]
        else:
            snapshot_bindings = []
        current_model = self._provider_model_value(
            connection,
            record["provider_id"],
            record["model"],
            input_data,
            record["created_at"],
            prefetch,
        )
        effective_duration = self._effective_video_duration(
            current_model,
            current["duration_sec"],
        )
        generation_current = {**current, "duration_sec": effective_duration}
        # 与 queue_video 同口径重算上一镜结束状态/结束帧：它们参与视频提示词
        # 渲染与入队签名，expected 侧不重算会让连续镜头视频恒判 stale。
        prev_end_state = ""
        prev_end_frame_relative = None
        if current.get("transition_from_prev") in {"continuous", "elliptical"}:
            prev_shot_row = connection.execute(
                select(shot.c.id, shot.c.end_state, shot.c.next_hook)
                .where(
                    shot.c.chapter_id == current["chapter_id"],
                    shot.c.shot_order < current["shot_order"],
                )
                .order_by(shot.c.shot_order.desc())
                .limit(1)
            ).first()
            if prev_shot_row:
                prev_end_state = str(
                    prev_shot_row.end_state or prev_shot_row.next_hook or ""
                ).strip()
                if current.get("transition_from_prev") == "continuous":
                    prev_video_row = connection.execute(
                        select(video_version.c.end_frame_path)
                        .where(
                            video_version.c.shot_id == prev_shot_row.id,
                            video_version.c.is_current.is_(True),
                            video_version.c.status == "completed",
                            video_version.c.end_frame_path.isnot(None),
                        )
                        .limit(1)
                    ).first()
                    if prev_video_row and prev_video_row.end_frame_path:
                        prev_end_frame_relative = str(prev_video_row.end_frame_path)
        return video_signature(
            record["keyframe_version_id"] or "",
            self._effective_video_prompt(
                generation_current,
                project_record,
                reference_bindings=snapshot_bindings,
                prev_end_state=prev_end_state,
                prev_end_frame_path=prev_end_frame_relative,
            ),
            effective_duration,
            record["provider_id"] or "uploaded",
            current_model,
            params,
            snapshot_bindings,
        )

    @staticmethod
    def _effective_asset_signature(
        current: dict[str, Any],
        project_record: dict[str, Any],
        *,
        extra: Any = None,
    ) -> str:
        style_spec = compile_visual_bible(
            str(project_record.get("style_prompt") or ""),
            parse_visual_bible(project_record),
        )
        values = [
            VISUAL_PROMPT_TEMPLATE_VERSION,
            current["asset_type"],
            current["name"],
            current["profile"],
            current["prompt"],
            resolve_asset_negative_prompt(
                current["asset_type"],
                current["negative_prompt"],
                style_spec,
            ),
            current["consistency_keywords"],
            current["composition"],
            project_record["style_prompt"],
            resolve_visual_aspect_ratio(current["asset_type"], project_record["aspect_ratio"]),
            parse_visual_bible(project_record),
        ]
        # 与分镜 override 语义一致：非空覆盖值纳入签名，空串（未编辑）不参与
        prompt_override = str(current.get("prompt_override") or "").strip()
        if prompt_override:
            values.append(prompt_override)
        return calculate_signature(*values)

    @staticmethod
    def _family_anchor_image_path(connection: Any, anchor_id: str) -> str | None:
        """锚点场景的当前素材图路径。"""
        return connection.execute(
            select(asset_image.c.file_path)
            .where(
                asset_image.c.asset_id == anchor_id,
                asset_image.c.is_current.is_(True),
                asset_image.c.status == "completed",
            )
            .order_by(asset_image.c.version_no.desc())
        ).scalar()

    def _scene_family_anchor(
        self,
        connection: Any,
        current: dict[str, Any],
    ) -> tuple[str, str, str] | None:
        """场景族锚点：族成员返回 (family, anchor_name, anchor_image_path)；其余返回 None。

        场景族声明后（profile.scene_family 非空且非锚点），锚点场景缺失或尚未生成
        场景图时抛 conflict：族成员不允许退化为独立文生图，保证同一建筑群的
        不同视觉空间外观一致。
        """
        if current.get("asset_type") != "scene":
            return None
        profile = current.get("profile") or {}
        family = str(profile.get("scene_family") or "").strip()
        if not family or profile.get("family_anchor"):
            return None
        anchor_row = None
        for row in connection.execute(
            select(asset.c.id, asset.c.name, asset.c.profile_json).where(
                asset.c.project_id == current["project_id"],
                asset.c.asset_type == "scene",
            )
        ):
            other = json_loads(row.profile_json, {})
            if (
                str(other.get("scene_family") or "").strip() == family
                and other.get("family_anchor")
            ):
                anchor_row = row
                break
        if anchor_row is None:
            raise conflict(
                f"场景族「{family}」缺少锚点场景（family_anchor=true），"
                "请先编辑素材档案指定族内锚点"
            )
        anchor_name = str(anchor_row.name)
        anchor_path = self._family_anchor_image_path(connection, str(anchor_row.id))
        if not anchor_path:
            raise conflict(
                f"场景「{current['name']}」属于场景族「{family}」，需先生成锚点场景"
                f"「{anchor_name}」的场景图，再生成同族其他空间图，以保证建筑外观一致"
            )
        return family, anchor_name, anchor_path

    def _expected_family_anchor_path(
        self,
        connection: Any,
        record: dict[str, Any],
        current: dict[str, Any],
    ) -> str | None:
        """族成员的期望参考图路径：按当前锚点图重算，锚点变化即标记 stale。

        非族成员或族锚点本身返回 None（沿用入库时参考）；
        锚点场景缺失或暂无图返回空串（与已存参考不一致 → stale）。
        """
        if current.get("asset_type") != "scene":
            return None
        profile = current.get("profile") or {}
        family = str(profile.get("scene_family") or "").strip()
        if not family or profile.get("family_anchor"):
            return None
        anchor_id = None
        for row in connection.execute(
            select(asset.c.id, asset.c.profile_json).where(
                asset.c.project_id == current["project_id"],
                asset.c.asset_type == "scene",
            )
        ):
            other = json_loads(row.profile_json, {})
            if (
                str(other.get("scene_family") or "").strip() == family
                and other.get("family_anchor")
            ):
                anchor_id = str(row.id)
                break
        if anchor_id is None:
            return ""
        return self._family_anchor_image_path(connection, anchor_id) or ""

    def _effective_shot_signature(
        self,
        current: dict[str, Any],
        project_record: dict[str, Any],
    ) -> str:
        reference_labels = [
            label
            for _, label in self._binding_reference_items(
                current["project_id"],
                current["reference_bindings"],
            )
        ]
        return calculate_signature(
            VISUAL_PROMPT_TEMPLATE_VERSION,
            current["own_signature"],
            self._shot_template_context(current),
            reference_labels,
            project_record["style_prompt"],
            resolve_visual_aspect_ratio("keyframe", project_record["aspect_ratio"]),
            parse_visual_bible(project_record),
        )

    def _effective_video_prompt(
        self,
        current: dict[str, Any],
        project_record: dict[str, Any],
        *,
        reference_bindings: list[dict[str, Any]] | None = None,
        prev_end_state: str = "",
        prev_end_frame_path: str | None = None,
    ) -> str:
        video_prompt = str(
            current.get("video_prompt_override") or ""
        ).strip() or resolve_video_description(
            video_prompt=current["video_prompt"],
            start_state=current["start_state"],
            action=current["action"],
            end_state=current["end_state"],
            camera_move=current["camera_move"],
            duration_sec=current["duration_sec"],
        )
        reference_labels = [
            label
            for _, label in self._binding_reference_items(
                current["project_id"],
                reference_bindings or [],
            )
        ]
        return calculate_signature(
            VISUAL_PROMPT_TEMPLATE_VERSION,
            video_prompt,
            current["negative_prompt"],
            self._shot_template_context(current),
            current.get("director_plan") or {},
            reference_labels,
            prev_end_state,
            prev_end_frame_path or "",
            project_record["style_prompt"],
            resolve_visual_aspect_ratio("video", project_record["aspect_ratio"]),
            parse_visual_bible(project_record),
        )

    def list_asset_images(
        self,
        asset_id: str,
        *,
        limit: int = _MEDIA_VERSION_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        current = self._asset(asset_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(asset_image)
                .where(
                    asset_image.c.asset_id == asset_id,
                    asset_image.c.error != _DELETED_MEDIA_ERROR,
                )
                .order_by(asset_image.c.version_no.desc())
            )
            if limit > 0:
                statement = statement.limit(limit)
            raw_records = [dict(row._mapping) for row in connection.execute(statement)]
            prefetch = self._build_signature_prefetch(
                connection,
                current["project_id"],
                raw_records,
            )
            if raw_records:
                # 场景族锚点路径只与当前素材有关，与具体版本行无关：预取一次。
                prefetch.family_anchor_path = self._expected_family_anchor_path(
                    connection,
                    raw_records[0],
                    current,
                )
                prefetch.family_anchor_resolved = True
            records = []
            for raw in raw_records:
                record = self._decode_version(raw, current["project_id"])
                expected = self._asset_expected_signature(
                    connection, record, current, prefetch
                )
                record["is_stale"] = is_stale(record["input_signature"], expected)
                record["stale_reason"] = (
                    "素材描述、提示词或 Provider 参数已变化" if record["is_stale"] else ""
                )
                records.append(record)
        return records

    def list_keyframes(
        self,
        shot_id: str,
        *,
        limit: int = _MEDIA_VERSION_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        current = self._shot(shot_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(keyframe_version)
                .where(
                    keyframe_version.c.shot_id == shot_id,
                    keyframe_version.c.error != _DELETED_MEDIA_ERROR,
                )
                .order_by(keyframe_version.c.version_no.desc())
            )
            if limit > 0:
                statement = statement.limit(limit)
            raw_records = [dict(row._mapping) for row in connection.execute(statement)]
            prefetch = self._build_signature_prefetch(
                connection,
                current["project_id"],
                raw_records,
            )
            if prefetch.project_record is not None:
                # 分镜维度的有效签名对所有版本行相同：预取一次，避免逐行
                # 重算 _shot_template_context / _binding_reference_items。
                prefetch.shot_signature = self._effective_shot_signature(
                    current,
                    prefetch.project_record,
                )
            records = []
            for raw in raw_records:
                record = self._decode_version(raw, current["project_id"])
                expected = self._keyframe_expected_signature(
                    connection, record, current, prefetch
                )
                record["is_stale"] = is_stale(record["input_signature"], expected)
                record["stale_reason"] = (
                    "分镜、提示词或参考图绑定已变化" if record["is_stale"] else ""
                )
                records.append(record)
        return records

    def list_videos(
        self,
        shot_id: str,
        *,
        limit: int = _MEDIA_VERSION_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        current = self._shot(shot_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(video_version)
                .where(
                    video_version.c.shot_id == shot_id,
                    video_version.c.error != _DELETED_MEDIA_ERROR,
                )
                .order_by(video_version.c.version_no.desc())
            )
            if limit > 0:
                statement = statement.limit(limit)
            raw_records = [dict(row._mapping) for row in connection.execute(statement)]
            prefetch = self._build_signature_prefetch(
                connection,
                current["project_id"],
                raw_records,
            )
            records = []
            for raw in raw_records:
                record = self._decode_version(raw, current["project_id"])
                expected = self._video_expected_signature(
                    connection, record, current, prefetch
                )
                record["is_stale"] = is_stale(record["input_signature"], expected)
                record["stale_reason"] = (
                    "关键帧、视频提示词、时长或 Provider 参数已变化" if record["is_stale"] else ""
                )
                records.append(record)
        return records

    @staticmethod
    def _is_version_no_conflict(error: IntegrityError) -> bool:
        """仅识别 (parent_id, version_no) 唯一约束冲突，其他完整性错误照常抛出。"""
        original = getattr(error, "orig", None)
        return "version_no" in str(original if original is not None else error).lower()

    def _insert_version(
        self,
        *,
        table: Any,
        parent_column: str,
        parent_id: str,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        version_id = new_id(
            "asset_image"
            if table is asset_image
            else "keyframe"
            if table is keyframe_version
            else "video"
        )
        last_error: IntegrityError | None = None
        # MAX(version_no)+1 在并发插入下可能重复；唯一约束冲突时重新取号重试，
        # 保持既有 UNIQUE(parent_id, version_no) 语义不变。
        for attempt in range(3):
            try:
                with self.database.engine.begin() as connection:
                    version_no = (
                        connection.execute(
                            select(func.max(table.c.version_no)).where(
                                table.c[parent_column] == parent_id
                            )
                        ).scalar()
                        or 0
                    ) + 1
                    record = {
                        "id": version_id,
                        parent_column: parent_id,
                        "version_no": version_no,
                        "created_at": utc_now(),
                        **values,
                    }
                    connection.execute(insert(table).values(**record))
                return record
            except IntegrityError as error:
                if not self._is_version_no_conflict(error) or attempt == 2:
                    raise
                last_error = error
        raise conflict("媒体版本号分配冲突，请稍后重试") from last_error

    def queue_asset_image(self, asset_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current = self._asset(asset_id)
        if not str(current.get("name") or "").strip():
            raise bad_request("素材名称不能为空")
        if not self._asset_has_generation_content(current):
            raise bad_request("素材缺少可用于生图的真实视觉描述")
        current_project = self._project(current["project_id"])
        _, config = self.providers.resolve(
            kind="image",
            provider_id=options.get("provider_id") or current_project["default_image_provider_id"],
        )
        request_params = self._image_generation_params(
            config["model"],
            current["asset_type"],
            options.get("params", {}),
            provider_config=config,
        )
        params = {**config["params"], **request_params}
        references: list[str] = []
        negative_prompt = resolve_asset_negative_prompt(
            current["asset_type"],
            current["negative_prompt"],
            compile_visual_bible(
                current_project["style_prompt"], parse_visual_bible(current_project)
            ),
        )
        prompt_override = str(current.get("prompt_override") or "").strip()
        if current_project.get("is_free_create"):
            # 自由制作直接使用用户填写的素材提示词生图，不套模板、不追加风格设定
            prompt = str(current.get("prompt") or "").strip()
        else:
            prompt = compile_asset_prompt(
                style_prompt=current_project["style_prompt"],
                aspect_ratio=current_project["aspect_ratio"],
                asset_type=current["asset_type"],
                asset_name=current["name"],
                profile=current["profile"],
                prompt=current["prompt"],
                negative_prompt=negative_prompt,
                consistency_keywords=current["consistency_keywords"],
                composition=current["composition"],
                visual_bible=parse_visual_bible(current_project),
            )
        if prompt_override:
            # 用户编辑过的最终提示词优先，不再按模板重新编译
            prompt = prompt_override
            for issue in self._override_style_diagnostics(current_project, prompt):
                logger.warning(
                    "素材提示词覆盖版与项目画风冲突（warning 不阻断）："
                    "project=%s asset=%s issue=%s",
                    current["project_id"],
                    asset_id,
                    issue,
                )
        # 场景族一致性：族成员（非锚点）的场景图必须以锚点场景当前图为参考生成，
        # 提示词追加同族建筑一致性约束；锚点图缺失直接拒绝，
        # 避免族内空间各自独立文生图导致建筑外观对不上。
        if current["asset_type"] == "scene":
            with self.database.engine.connect() as connection:
                family_info = self._scene_family_anchor(connection, current)
            if family_info is not None:
                family, anchor_name, anchor_path = family_info
                references.append(anchor_path)
                prompt = join_non_empty(
                    [
                        prompt,
                        f"【场景族一致性】本图与参考图是同一空间群「{family}」的不同视觉空间"
                        f"（本图空间：「{current['name']}」，参考图空间：「{anchor_name}」）。"
                        "建筑材料、砖色、配色、门窗样式、材质与整体建筑风格必须与参考图"
                        "完全一致，只改变空间结构与视角，不得重新设计建筑外观。",
                    ]
                )
        version_values: dict[str, Any] = {
            "file_path": None,
            "prompt_snapshot": prompt,
            "negative_prompt_snapshot": negative_prompt,
            "reference_files_json": json_dumps(references),
            "provider_id": config["id"],
            "model": config["model"],
            "provider_task_id": "",
            "status": "queued",
            "is_current": False,
            "input_signature": asset_image_signature(
                self._effective_asset_signature(current, current_project),
                config["id"],
                config["model"],
                params,
                references,
            ),
            "source": "generated",
            "error": "",
        }
        version = self._insert_version(
            table=asset_image,
            parent_column="asset_id",
            parent_id=asset_id,
            values=version_values,
        )
        return self._create_version_job_or_cleanup(
            asset_image,
            version["id"],
            lambda: self.jobs.create(
                project_id=current["project_id"],
                job_type="generate_asset_image",
                target_type="asset_image",
                target_id=version["id"],
                provider_kind="image",
                provider_id=config["id"],
                input_data={
                    "asset_id": asset_id,
                    "provider_updated_at": str(config.get("updated_at") or ""),
                    "params": request_params,
                },
                batch_id=options.get("_batch_id"),
            ),
        )

    def queue_asset_image_batch(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current_project = self._project(project_id)
        statement = select(asset.c.id).where(asset.c.project_id == project_id)
        if options.get("ids"):
            statement = statement.where(asset.c.id.in_(options["ids"]))
        if options.get("asset_type"):
            statement = statement.where(asset.c.asset_type == options["asset_type"])
        if options.get("only_missing"):
            statement = statement.where(
                ~select(asset_image.c.id)
                .where(
                    asset_image.c.asset_id == asset.c.id,
                    or_(
                        asset_image.c.is_current.is_(True),
                        asset_image.c.status.in_(_ACTIVE_MEDIA_STATUSES),
                    ),
                )
                .exists()
            )
        with self.database.engine.connect() as connection:
            ids = list(connection.execute(statement).scalars())
        batch_id = new_id("batch")
        jobs = []
        failures: list[dict[str, str]] = []
        for asset_id in ids:
            try:
                job_record = self.queue_asset_image(
                    asset_id,
                    {
                        "provider_id": options.get("provider_id")
                        or current_project["default_image_provider_id"],
                        "params": options.get("params", {}),
                        "_batch_id": batch_id,
                    },
                )
            except Exception as exc:
                failures.append(
                    {
                        "target_id": asset_id,
                        "error": sanitize_error_message(exc),
                    }
                )
                continue
            jobs.append(job_record)
        return {"batch_id": batch_id, "jobs": jobs, "preflight_failures": failures}

    def queue_keyframe(self, shot_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current = self._shot(shot_id)
        current_project = self._project(current["project_id"])
        image_prompt_override = str(current.get("image_prompt_override") or "").strip()
        image_prompt = image_prompt_override or str(current["image_prompt"] or "").strip()
        if not image_prompt:
            raise bad_request("分镜缺少明确的关键帧提示词")
        # 缺素材图的前置拦截（显式开启）：auto_prepare_references=True 时，
        # 绑定的素材没有任何已完成的当前素材图则自动入队素材图生成并中止本次
        # 关键帧入队；素材图完成后重试即可。默认关闭以保持存量项目行为不变，
        # 一键全链编排路径由编排器统一补齐素材图并建立任务依赖。
        if options.get("auto_prepare_references", False):
            prepared = self._ensure_asset_images_for_shot(
                current,
                image_provider_id=options.get("provider_id")
                or current_project["default_image_provider_id"],
            )
            if prepared:
                raise conflict(
                    "以下素材缺少素材图，已自动入队生成："
                    + "、".join(entry["name"] for entry in prepared)
                    + "。素材图完成后请重新生成关键帧。"
                )
        current = self._refresh_shot_reference_bindings(current)
        bindings = current["reference_bindings"]
        _, config = self.providers.resolve(
            kind="image",
            provider_id=options.get("provider_id") or current_project["default_image_provider_id"],
        )
        request_params = self._image_generation_params(
            config["model"],
            "keyframe",
            options.get("params", {}),
            provider_config=config,
        )
        params = {**config["params"], **request_params}
        reference_items = self._binding_reference_items(current["project_id"], bindings)
        reference_anchors = [
            f"@Image{index}：{label}。" for index, (_, label) in enumerate(reference_items, start=1)
        ]
        prompt_snapshot = image_prompt_override
        if not prompt_snapshot:
            prompt_snapshot = compile_keyframe_prompt(
                style_prompt=current_project["style_prompt"],
                aspect_ratio=current_project["aspect_ratio"],
                image_prompt=image_prompt,
                anchors=reference_anchors,
                shot_context=self._shot_template_context(current),
                negative_prompt=current["negative_prompt"],
                visual_bible=parse_visual_bible(current_project),
            )
        else:
            for issue in self._override_style_diagnostics(current_project, prompt_snapshot):
                logger.warning(
                    "关键帧提示词覆盖版与项目画风冲突（warning 不阻断）："
                    "project=%s shot=%s issue=%s",
                    current["project_id"],
                    shot_id,
                    issue,
                )
        version = self._insert_version(
            table=keyframe_version,
            parent_column="shot_id",
            parent_id=shot_id,
            values={
                "file_path": None,
                "prompt_snapshot": prompt_snapshot,
                "negative_prompt_snapshot": current["negative_prompt"],
                "reference_bindings_json": json_dumps(bindings),
                "provider_id": config["id"],
                "model": config["model"],
                "provider_task_id": "",
                "status": "queued",
                "is_current": False,
                "input_signature": keyframe_signature(
                    self._effective_shot_signature(current, current_project),
                    bindings,
                    config["id"],
                    config["model"],
                    params,
                ),
                "source": "generated",
                "error": "",
            },
        )
        return self._create_version_job_or_cleanup(
            keyframe_version,
            version["id"],
            lambda: self.jobs.create(
                project_id=current["project_id"],
                chapter_id=current["chapter_id"],
                job_type="generate_keyframe",
                target_type="keyframe",
                target_id=version["id"],
                provider_kind="image",
                provider_id=config["id"],
                input_data={
                    "shot_id": shot_id,
                    "provider_updated_at": str(config.get("updated_at") or ""),
                    "params": request_params,
                },
                depends_on=options.get("depends_on") or None,
                batch_id=options.get("_batch_id"),
            ),
        )

    def _create_version_job_or_cleanup(
        self,
        table: Any,
        version_id: str,
        create_job: Any,
    ) -> dict[str, Any]:
        """建 Job 失败时清理刚插入的孤立版本行。

        版本行与 Job 分属两个事务（Provider 调用与文件写入都在 Job 之后），
        建 Job 失败会留下永远无人执行的 queued 版本；这里显式补偿删除。
        """
        try:
            return create_job()
        except Exception:
            try:
                with self.database.engine.begin() as connection:
                    result = connection.execute(delete(table).where(table.c.id == version_id))
                if result.rowcount != 1:
                    logger.warning(
                        "媒体任务创建失败后清理孤立版本未命中：version=%s", version_id
                    )
            except Exception:
                logger.exception(
                    "媒体任务创建失败后清理孤立版本出错：version=%s", version_id
                )
            raise

    def queue_keyframe_batch(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        return self._queue_shot_media_batch(project_id, options, media_kind="keyframe")

    def queue_keyframe_batch_chapter(
        self,
        chapter_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        return self._queue_shot_media_batch(
            "",
            options,
            media_kind="keyframe",
            chapter_id=chapter_id,
        )

    def queue_video(self, shot_id: str, options: dict[str, Any]) -> dict[str, Any]:
        current = self._shot(shot_id)
        current_project = self._project(current["project_id"])
        video_prompt_override = str(current.get("video_prompt_override") or "").strip()
        video_prompt = video_prompt_override or str(current["video_prompt"] or "").strip()
        if not video_prompt:
            raise bad_request("分镜缺少明确的视频提示词")
        depends_on: list[str] = []
        with self.database.engine.connect() as connection:
            keyframe = row_dict(
                connection.execute(
                    select(keyframe_version).where(
                        keyframe_version.c.shot_id == shot_id,
                        keyframe_version.c.is_current.is_(True),
                        keyframe_version.c.status == "completed",
                    )
                ).first()
            )
            if keyframe is not None:
                keyframe_job_id = connection.execute(
                    select(job.c.id)
                    .where(
                        job.c.target_type == "keyframe",
                        job.c.target_id == keyframe["id"],
                    )
                    .order_by(job.c.created_at.desc(), job.c.id.desc())
                    .limit(1)
                ).scalar()
                if keyframe_job_id:
                    depends_on.append(str(keyframe_job_id))

            # 上一镜视频末帧：仅在本镜声明动作与上一镜连续（continuous）时引用。
            # 不能用「场景素材是否相同」推断——同场景可能是对切或时间跳跃，
            # 跨场景也可能是连续动作（如推门从室内走到室外）。
            prev_end_frame_relative = None
            prev_end_state = ""
            prev_visual_tone: list[str] = []
            if current.get("transition_from_prev") in {"continuous", "elliptical"}:
                prev_shot_row = connection.execute(
                    select(
                        shot.c.id,
                        shot.c.end_state,
                        shot.c.next_hook,
                        shot.c.director_plan_json,
                    )
                    .where(
                        shot.c.chapter_id == current["chapter_id"],
                        shot.c.shot_order < current["shot_order"],
                    )
                    .order_by(shot.c.shot_order.desc())
                    .limit(1)
                ).first()

                if prev_shot_row:
                    prev_end_state = str(
                        prev_shot_row.end_state or prev_shot_row.next_hook or ""
                    ).strip()
                    # 上一镜导演计划的影像基调：供同场镜头光照时段一致性校验。
                    prev_plan_raw = json_loads(prev_shot_row.director_plan_json or "", {})
                    if isinstance(prev_plan_raw, dict):
                        tone = (
                            prev_plan_raw.get("visualTone")
                            or prev_plan_raw.get("visual_tone")
                            or []
                        )
                        prev_visual_tone = (
                            [str(item) for item in tone] if isinstance(tone, list) else []
                        )
                    if current.get("transition_from_prev") == "continuous":
                        prev_video_row = connection.execute(
                            select(video_version.c.id, video_version.c.end_frame_path)
                            .where(
                                video_version.c.shot_id == prev_shot_row.id,
                                video_version.c.is_current.is_(True),
                                video_version.c.status == "completed",
                                video_version.c.end_frame_path.isnot(None),
                            )
                            .limit(1)
                        ).first()

                        if prev_video_row and prev_video_row.end_frame_path:
                            prev_end_frame_relative = str(prev_video_row.end_frame_path)
                            previous_video_job_id = connection.execute(
                                select(job.c.id)
                                .where(
                                    job.c.target_type == "video",
                                    job.c.target_id == prev_video_row.id,
                                )
                                .order_by(job.c.created_at.desc(), job.c.id.desc())
                                .limit(1)
                            ).scalar()
                            if previous_video_job_id:
                                depends_on.append(str(previous_video_job_id))

        if keyframe is None or not keyframe.get("file_path"):
            raise conflict("分镜缺少已完成的当前关键帧")
        keyframe_path = file_service.resolve_project_path(
            current["project_id"],
            keyframe["file_path"],
        )
        if not keyframe_path.is_file() or keyframe_path.stat().st_size <= 0:
            raise conflict("当前分镜关键帧文件不存在或为空，请重新生成或上传关键帧")
        # 入队即校验：路径失效时当场放弃该引用。prompt 一旦快照就无法改 @Image 编号，
        # 留到执行期才发现对不上只能整单失败
        if prev_end_frame_relative and not self._readable_project_file(
            current["project_id"],
            prev_end_frame_relative,
        ):
            logger.warning(
                "上一镜结束帧文件失效，本次视频不引用：project=%s path=%s",
                current["project_id"],
                prev_end_frame_relative,
            )
            prev_end_frame_relative = None
        current = self._refresh_shot_reference_bindings(current)
        provider, config = self.providers.resolve(
            kind="video",
            provider_id=options.get("provider_id") or current_project["default_video_provider_id"],
        )
        effective_duration = self._effective_video_duration(
            config["model"],
            current["duration_sec"],
        )
        params = {**config["params"], **options.get("params", {})}
        generation_current = {**current, "duration_sec": effective_duration}
        supports_multiple_input_images = self._supports_multiple_video_inputs(provider)
        if supports_multiple_input_images:
            reference_bindings = current["reference_bindings"]
        else:
            reference_bindings = []
        if not supports_multiple_input_images:
            # 单图 Provider 只下发首图，不能引用上一镜末帧，否则 @Image2 会悬空
            prev_end_frame_relative = None
        reference_items = self._binding_reference_items(
            current["project_id"],
            reference_bindings,
        )

        # 自由制作分镜从第二镜起默认「连续承接」：上一镜末帧作为本镜第 0 秒起始帧，
        # 当前关键帧作为结束目标帧。其余分镜保持关键帧为首图的旧语义。
        prev_end_frame_first = (
            current.get("source_ref") == "manual"
            and bool(prev_end_frame_relative)
        )
        reference_anchors = (
            [
                "@Image1：上一镜结束帧，作为本镜第0秒起始帧（严格从该画面开始）。",
                "@Image2：当前分镜关键帧，作为本镜动作结束的目标帧。",
            ]
            if prev_end_frame_first
            else [
                "@Image1：当前分镜关键帧，锁定构图、人物左右关系和起始站位。",
            ]
        )
        if prev_end_frame_relative and not prev_end_frame_first:
            reference_anchors.append(
                "@Image2：上一镜结束帧，仅用于衔接连贯，不是本镜起始画面。"
            )
        # 先算基准编号：extend 的生成器里取 len() 会随列表增长而漂移
        base_index = len(reference_anchors) + 1
        reference_anchors.extend(
            f"@Image{base_index + index}：{label}。"
            for index, (_, label) in enumerate(reference_items)
        )

        shot_context = self._shot_template_context(
            generation_current,
            prev_end_state=prev_end_state,
        )
        prompt = video_prompt_override
        if not prompt:
            prompt = compile_video_prompt(
                style_prompt=current_project["style_prompt"],
                aspect_ratio=current_project["aspect_ratio"],
                video_prompt=video_prompt,
                duration_sec=effective_duration,
                anchors=reference_anchors,
                shot_context=shot_context,
                negative_prompt=current["negative_prompt"],
                director_plan=generation_current.get("director_plan") or None,
                visual_bible=parse_visual_bible(current_project),
                audio_driven=getattr(provider, "supports_audio_input", False),
            )
        # 最终一致性校验：导演计划存在时执行硬校验，blocking 问题直接阻断入队。
        consistency_issues: list[dict[str, Any]] = []
        if video_prompt_override:
            # 覆盖版不再注入 STYLE_ANCHOR：按项目画风做豁免口径的越权诊断，
            # 以 warning 返回给前端展示，不阻断用户自己的文案。
            consistency_issues.extend(
                self._override_style_diagnostics(current_project, prompt)
            )
        director_plan_value = generation_current.get("director_plan") or None
        if director_plan_value:
            bundle = director_bundle_from_llm(director_plan_value)
            consistency_issues = [
                {
                    "code": issue.code,
                    "severity": issue.severity,
                    "message": issue.message,
                    "details": issue.details,
                }
                for issue in validate_shot_consistency(
                    shot={
                        **generation_current,
                        "prop_names": shot_context.get("props") or [],
                    },
                    timeline=bundle.timeline,
                    dialogue_bindings=bundle.dialogue_bindings,
                    duration_sec=effective_duration,
                    prev_end_state=prev_end_state,
                    prev_visual_tone=prev_visual_tone,
                    camera_policy=get_camera_policy(self.database),
                )
            ]
            blocking_issues = [
                issue for issue in consistency_issues if issue["severity"] == "blocking"
            ]
            if blocking_issues:
                raise conflict(
                    "导演设计一致性校验未通过："
                    + "；".join(
                        f"[{issue['code']}] {issue['message']}"
                        for issue in blocking_issues
                    )
                    + "。请重新生成导演设计或修改分镜。"
                )
        # 素材引用确定性校验：@Image 编号必须与本次实际下发的参考图数组一一对应。
        # 出现悬空编号时拒绝入队，避免把错误引用送给视频模型。
        reference_tokens = parse_reference_anchors(reference_anchors)
        reference_validation = validate_prompt_references(
            prompt,
            reference_tokens,
            require_keyframe=not bool(video_prompt_override),
        )
        for issue in reference_validation.issues:
            if bool(video_prompt_override):
                # 用户手工覆盖版：关键帧引用缺失只记录告警，不阻断用户自己的文案；
                # 悬空编号（引用了不存在的图片）仍然阻断。
                if issue.startswith("当前分镜关键帧引用"):
                    logger.warning(
                        "视频提示词覆盖版缺少关键帧引用：project=%s shot=%s",
                        current["project_id"],
                        shot_id,
                    )
                    continue
                logger.warning(
                    "视频提示词覆盖版引用校验失败：project=%s shot=%s issue=%s",
                    current["project_id"],
                    shot_id,
                    issue,
                )
            raise conflict(
                "视频提示词素材引用校验未通过："
                + issue
                + "。请重新生成或手动修正视频提示词后再生成视频。"
            )
        version = self._insert_version(
            table=video_version,
            parent_column="shot_id",
            parent_id=shot_id,
            values={
                "keyframe_version_id": keyframe["id"],
                "file_path": None,
                "prompt_snapshot": prompt,
                "negative_prompt_snapshot": current["negative_prompt"],
                "requested_duration_sec": effective_duration,
                "actual_duration_sec": None,
                "provider_id": config["id"],
                "model": config["model"],
                "provider_task_id": "",
                "status": "queued",
                "is_current": False,
                "input_signature": video_signature(
                    keyframe["id"],
                    self._effective_video_prompt(
                        generation_current,
                        current_project,
                        reference_bindings=reference_bindings,
                        prev_end_state=prev_end_state,
                        prev_end_frame_path=prev_end_frame_relative,
                    ),
                    effective_duration,
                    config["id"],
                    config["model"],
                    params,
                    reference_bindings,
                ),
                "source": "generated",
                "cost_estimate": 0,
                "error": "",
            },
        )
        created_job = self._create_version_job_or_cleanup(
            video_version,
            version["id"],
            lambda: self.jobs.create(
                project_id=current["project_id"],
                chapter_id=current["chapter_id"],
                job_type="generate_video",
                target_type="video",
                target_id=version["id"],
                provider_kind="video",
                provider_id=config["id"],
                input_data={
                    "shot_id": shot_id,
                    "keyframe_version_id": keyframe["id"],
                    "reference_bindings": reference_bindings,
                    # 项目内相对路径；为空表示本镜不引用上一镜结束帧
                    "prev_end_frame_path": prev_end_frame_relative,
                    "prev_end_frame_first": prev_end_frame_first,
                    "supports_multiple_input_images": supports_multiple_input_images,
                    "depends_on": depends_on,
                    "provider_updated_at": str(config.get("updated_at") or ""),
                    "params": options.get("params", {}),
                },
                depends_on=depends_on,
                batch_id=options.get("_batch_id"),
            ),
        )
        if consistency_issues:
            created_job["consistency_issues"] = consistency_issues
        return created_job

    def queue_video_batch(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        return self._queue_shot_media_batch(project_id, options, media_kind="video")

    def queue_video_batch_chapter(
        self,
        chapter_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        return self._queue_shot_media_batch(
            "",
            options,
            media_kind="video",
            chapter_id=chapter_id,
        )

    def _queue_shot_media_batch(
        self,
        project_id: str,
        options: dict[str, Any],
        *,
        media_kind: Literal["keyframe", "video"],
        chapter_id: str | None = None,
    ) -> dict[str, Any]:
        if chapter_id:
            project_id = self._chapter_project_id(chapter_id)
        self._project(project_id)
        statement = select(shot.c.id).where(shot.c.project_id == project_id)
        if chapter_id:
            statement = statement.where(shot.c.chapter_id == chapter_id)
        if options.get("ids"):
            statement = statement.where(shot.c.id.in_(options["ids"]))
        if options.get("scene_no"):
            # 转义 LIKE 通配符（%/_），避免 scene_no 含这些字符时意外匹配其他分镜。
            escaped = (
                str(options["scene_no"])
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            statement = statement.where(
                shot.c.source_ref.like(f"scene:{escaped}|%", escape="\\")
            )
        table = keyframe_version if media_kind == "keyframe" else video_version
        if options.get("only_missing"):
            statement = statement.where(
                ~select(table.c.id)
                .where(
                    table.c.shot_id == shot.c.id,
                    or_(
                        table.c.is_current.is_(True),
                        table.c.status.in_(_ACTIVE_MEDIA_STATUSES),
                    ),
                )
                .exists()
            )
        with self.database.engine.connect() as connection:
            ids = list(connection.execute(statement).scalars())
        batch_id = new_id("batch")
        records: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        queue_one = self.queue_keyframe if media_kind == "keyframe" else self.queue_video
        for shot_id in ids:
            try:
                records.append(queue_one(shot_id, {**options, "_batch_id": batch_id}))
            except Exception as exc:
                failures.append(
                    {
                        "target_id": shot_id,
                        "error": sanitize_error_message(exc),
                    }
                )
        return {
            "batch_id": batch_id,
            "jobs": records,
            "preflight_failures": failures,
        }

    @staticmethod
    def _image_suffix(filename: str) -> str:
        suffix = Path(filename).suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise bad_request("图片仅支持 PNG、JPG、JPEG 或 WEBP")
        return suffix

    @staticmethod
    def _verify_image(data: bytes) -> None:
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
        except (UnidentifiedImageError, OSError) as exc:
            raise bad_request("上传内容不是可解码图片") from exc

    @staticmethod
    def _video_suffix(filename: str) -> str:
        suffix = Path(filename).suffix.lower()
        if suffix not in {".mp4", ".webm", ".mov"}:
            raise bad_request("视频仅支持 MP4、WEBM 或 MOV")
        return suffix

    @staticmethod
    def _verify_video(path: Path) -> float:
        try:
            probe = subprocess.run(
                [
                    settings.ffprobe_path,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type",
                    "-of",
                    "json",
                    str(path),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise bad_request("无法校验视频，请确认 FFmpeg 已安装且可用") from exc
        payload = json_loads(probe.stdout, {})
        streams = payload.get("streams", [])
        try:
            duration = float(payload.get("format", {}).get("duration", 0))
        except (TypeError, ValueError):
            duration = 0
        if (
            probe.returncode != 0
            or duration <= 0
            or not any(stream.get("codec_type") == "video" for stream in streams)
        ):
            raise bad_request("视频文件无法解码")
        return duration

    @staticmethod
    def _extract_last_frame(video_path: Path, output_path: Path) -> None:
        """从视频中提取最后一帧"""
        try:
            result = subprocess.run(
                [
                    settings.ffmpeg_path,
                    "-sseof",
                    "-1",  # 从视频末尾倒数
                    "-i",
                    str(video_path),
                    "-update",
                    "1",
                    "-q:v",
                    "1",  # 高质量
                    "-vframes",
                    "1",
                    "-y",  # 覆盖输出文件
                    str(output_path),
                ],
                check=False,
                capture_output=True,
                timeout=30,
            )
            if (
                result.returncode != 0
                or not output_path.is_file()
                or output_path.stat().st_size <= 0
            ):
                raise FileServiceError(
                    f"FFmpeg 提取最后一帧失败: {result.stderr.decode('utf-8', errors='ignore')}"
                )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise FileServiceError("无法提取视频最后一帧，请确认 FFmpeg 已安装且可用") from exc

    def upload_asset_image(
        self,
        asset_id: str,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        del content_type
        if len(data) > MAX_IMAGE_SIZE:
            raise bad_request("图片大小超过限制（最大 10MB）")
        self._verify_image(data)
        current = self._asset(asset_id)
        suffix = self._image_suffix(filename)
        version = self._insert_version(
            table=asset_image,
            parent_column="asset_id",
            parent_id=asset_id,
            values={
                "file_path": None,
                "prompt_snapshot": current["prompt"],
                "negative_prompt_snapshot": current["negative_prompt"],
                "reference_files_json": "[]",
                "provider_id": None,
                "model": "",
                "provider_task_id": "",
                # 上传版先落「进行中」：文件写入与激活成功后才由
                # _activate_media_version(complete=True) 置 completed。
                # 先落 completed(file_path=NULL) 会在写文件失败时留下
                # 「已完成但没有文件」的坏版本。
                "status": "running",
                "is_current": False,
                "input_signature": asset_image_signature(
                    self._effective_asset_signature(current, self._project(current["project_id"])),
                    "uploaded",
                    "",
                    {},
                    [],
                ),
                "source": "uploaded",
                "error": "",
            },
        )
        target = file_service.asset_image_path(
            current["project_id"],
            current["asset_type"],
            asset_id,
            version["version_no"],
            suffix,
            asset_name=current["name"],
            storage_name=self._project_storage_name(current["project_id"]),
        )
        return self._finish_upload(
            kind="asset_image",
            version_id=version["id"],
            project_id=current["project_id"],
            target=target,
            data=data,
        )

    def upload_keyframe(
        self,
        shot_id: str,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        del content_type
        if len(data) > MAX_IMAGE_SIZE:
            raise bad_request("图片大小超过限制（最大 10MB）")
        self._verify_image(data)
        current = self._shot(shot_id)
        suffix = self._image_suffix(filename)
        version = self._insert_version(
            table=keyframe_version,
            parent_column="shot_id",
            parent_id=shot_id,
            values={
                "file_path": None,
                "prompt_snapshot": str(
                    current.get("image_prompt_override") or current["image_prompt"] or ""
                ).strip(),
                "negative_prompt_snapshot": current["negative_prompt"],
                "reference_bindings_json": current["reference_bindings_json"],
                "provider_id": None,
                "model": "",
                "provider_task_id": "",
                # 同 upload_asset_image：先「进行中」，写文件成功后再置 completed。
                "status": "running",
                "is_current": False,
                "input_signature": keyframe_signature(
                    self._effective_shot_signature(current, self._project(current["project_id"])),
                    current["reference_bindings"],
                    "uploaded",
                    "",
                    {},
                ),
                "source": "uploaded",
                "error": "",
            },
        )
        chapter_no, chapter_title = self._chapter_folder_info(current.get("chapter_id"))
        target = file_service.keyframe_path(
            current["project_id"],
            shot_id,
            version["version_no"],
            suffix,
            shot_no=current["shot_no"],
            storage_name=self._project_storage_name(current["project_id"]),
            chapter_no=chapter_no,
            chapter_title=chapter_title,
        )
        return self._finish_upload(
            kind="keyframe",
            version_id=version["id"],
            project_id=current["project_id"],
            target=target,
            data=data,
        )

    def upload_video(
        self,
        shot_id: str,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        del content_type
        if not data:
            raise bad_request("上传视频不能为空")
        if len(data) > MAX_VIDEO_SIZE:
            raise bad_request("视频大小超过限制（最大 100MB）")
        current = self._shot(shot_id)
        suffix = self._video_suffix(filename)
        with self.database.engine.connect() as connection:
            keyframe_id = connection.execute(
                select(keyframe_version.c.id).where(
                    keyframe_version.c.shot_id == shot_id,
                    keyframe_version.c.is_current.is_(True),
                )
            ).scalar()
        version = self._insert_version(
            table=video_version,
            parent_column="shot_id",
            parent_id=shot_id,
            values={
                "keyframe_version_id": keyframe_id,
                "file_path": None,
                "prompt_snapshot": str(
                    current.get("video_prompt_override") or current["video_prompt"] or ""
                ).strip(),
                "negative_prompt_snapshot": current["negative_prompt"],
                "requested_duration_sec": current["duration_sec"],
                "actual_duration_sec": None,
                "provider_id": None,
                "model": "",
                "provider_task_id": "",
                # 同 upload_asset_image：先「进行中」，写文件成功后再置 completed。
                "status": "running",
                "is_current": False,
                "input_signature": video_signature(
                    keyframe_id or "",
                    self._effective_video_prompt(current, self._project(current["project_id"])),
                    current["duration_sec"],
                    "uploaded",
                    "",
                    {},
                ),
                "source": "uploaded",
                "cost_estimate": 0,
                "error": "",
            },
        )
        chapter_no, chapter_title = self._chapter_folder_info(current.get("chapter_id"))
        target = file_service.video_path(
            current["project_id"],
            shot_id,
            version["version_no"],
            suffix,
            shot_no=current["shot_no"],
            storage_name=self._project_storage_name(current["project_id"]),
            chapter_no=chapter_no,
            chapter_title=chapter_title,
        )
        return self._finish_upload(
            kind="video",
            version_id=version["id"],
            project_id=current["project_id"],
            target=target,
            data=data,
        )

    def _media_version_storage_path(
        self,
        kind: MediaKind,
        record: dict[str, Any],
        *,
        current: bool,
    ) -> tuple[str, Path]:
        file_path = str(record.get("file_path") or "")
        suffix = Path(file_path).suffix
        if not suffix:
            raise FileServiceError("媒体文件缺少扩展名")
        if kind == "asset_image":
            parent = self._asset(record["asset_id"])
            return parent["project_id"], file_service.asset_image_path(
                parent["project_id"],
                parent["asset_type"],
                parent["id"],
                record["version_no"],
                suffix,
                asset_name=parent["name"],
                current=current,
                storage_name=self._project_storage_name(parent["project_id"]),
            )
        parent = self._shot(record["shot_id"])
        chapter_no, chapter_title = self._chapter_folder_info(parent.get("chapter_id"))
        path_builder = file_service.keyframe_path if kind == "keyframe" else file_service.video_path
        provenance = json_loads(record.get("provenance_json"), {})
        storage_shot_id = parent["id"]
        if isinstance(provenance, Mapping) and provenance.get("workflow_run_id"):
            storage_shot_id = self._safe_storage_token(storage_shot_id)
        return parent["project_id"], path_builder(
            parent["project_id"],
            storage_shot_id,
            record["version_no"],
            suffix,
            shot_no=parent["shot_no"],
            current=current,
            storage_name=self._project_storage_name(parent["project_id"]),
            chapter_no=chapter_no,
            chapter_title=chapter_title,
        )

    @staticmethod
    def _rollback_media_moves(
        project_id: str,
        moves: list[tuple[Path, Path]],
    ) -> None:
        errors: list[str] = []
        for source, target in reversed(moves):
            if not target.exists():
                continue
            try:
                file_service.move_file(project_id, target, source)
            except FileServiceError as exc:
                errors.append(str(exc))
        if errors:
            raise FileServiceError("媒体文件回滚失败：" + "；".join(errors))

    def _dynamic_activation_guard(
        self,
        connection: Any,
        job_record: Mapping[str, Any],
        input_data: Mapping[str, Any],
        version: Mapping[str, Any],
    ) -> dict[str, Any]:
        """在激活事务内读取并固定当前 Job/stage/run 的条件快照。"""
        run_id = str(
            job_record.get("workflow_run_id") or input_data.get("workflow_run_id") or ""
        )
        stage_id = str(
            job_record.get("workflow_stage_id") or input_data.get("workflow_stage_id") or ""
        )
        if not run_id or not stage_id:
            raise conflict("动态媒体任务缺少完整的 run/stage 关联")
        current_job = row_dict(
            connection.execute(select(job).where(job.c.id == job_record.get("id"))).first()
        )
        run = row_dict(
            connection.execute(select(workflow_run).where(workflow_run.c.id == run_id)).first()
        )
        stage = row_dict(
            connection.execute(
                select(workflow_stage).where(
                    workflow_stage.c.id == stage_id,
                    workflow_stage.c.workflow_run_id == run_id,
                )
            ).first()
        )
        if current_job is None or run is None or stage is None:
            raise conflict("动态媒体任务关联的 run/stage 不存在")
        if current_job.get("status") not in _ACTIVE_MEDIA_STATUSES:
            raise conflict("动态媒体 Job 已不处于可提交状态，拒绝激活旧结果")
        if (
            str(current_job.get("workflow_run_id") or "") != run_id
            or str(current_job.get("workflow_stage_id") or "") != stage_id
            or str(current_job.get("input_signature") or "")
            != str(job_record.get("input_signature") or "")
        ):
            raise conflict("动态媒体 Job 关联或 input_signature 已发生变化")

        latest = row_dict(
            connection.execute(
                select(workflow_stage)
                .where(
                    workflow_stage.c.workflow_run_id == run_id,
                    workflow_stage.c.stage_key == stage.get("stage_key"),
                )
                .order_by(
                    workflow_stage.c.attempt.desc(),
                    workflow_stage.c.updated_at.desc(),
                    workflow_stage.c.id.desc(),
                )
                .limit(1)
            ).first()
        )
        if latest is None or latest.get("id") != stage_id:
            raise conflict("动态媒体任务关联的 stage attempt 已过期，拒绝激活旧结果")
        provenance = json_loads(version.get("provenance_json"), {})
        expected_signature = str(
            input_data.get("workflow_stage_input_signature")
            or (
                provenance.get("upstream_input_signature", "")
                if isinstance(provenance, Mapping)
                else ""
            )
            or ""
        )
        if expected_signature and str(stage.get("input_signature") or "") != expected_signature:
            raise conflict("动态媒体任务的 stage 签名已变化，拒绝激活旧媒体")
        expected_attempt = input_data.get("workflow_stage_attempt") or (
            provenance.get("workflow_stage_attempt")
            if isinstance(provenance, Mapping)
            else None
        )
        if expected_attempt is not None and str(latest.get("attempt")) != str(expected_attempt):
            raise conflict("动态媒体任务的 stage attempt 已变化，拒绝激活旧媒体")
        if (
            str(run.get("status")) in _DYNAMIC_PROTECTED_STATUSES
            or str(stage.get("status")) in _DYNAMIC_PROTECTED_STATUSES
        ):
            raise conflict("动态媒体任务关联的 run/stage 已取消或过期，拒绝激活旧媒体")
        if (
            str(version.get("input_signature") or "")
            != str(current_job.get("input_signature") or "")
        ):
            raise conflict("动态媒体版本与 Job input_signature 不一致，拒绝激活旧媒体")
        return {
            "run_id": run_id,
            "stage_id": stage_id,
            "run_revision": run.get("revision"),
            "stage_key": stage.get("stage_key"),
            "stage_attempt": latest.get("attempt"),
            "stage_signature": stage.get("input_signature"),
        }

    def _media_view_condition(self, table: Any, record: Mapping[str, Any]):
        """asset_image 的 current 分区条件（历史遗留，恒返回 None）。

        Scene Views 已移除：所有媒体版本均按「每父级一条当前记录」分区，
        无需额外过滤条件。调用方 _activate_media_version 已用
        `if view_condition is not None` 守卫，保留此函数仅为兼容旧调用形状，
        删除它需要同时去掉守卫并调整缩进，收益不足以触及 current 激活关键路径。
        """
        del table, record
        return None

    def _activate_media_version(
        self,
        kind: MediaKind,
        version_id: str,
        *,
        source_relative: str | None = None,
        complete: bool = False,
        actual_duration_sec: float | None = None,
        job_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        table, parent_column = _MEDIA_TABLES[kind]
        with _MEDIA_VERSION_FILE_LOCK:
            with self.database.engine.connect() as connection:
                record = row_dict(
                    connection.execute(select(table).where(table.c.id == version_id)).first()
                )
                if record is None:
                    raise not_found("媒体版本")
                if source_relative is not None:
                    record["file_path"] = source_relative
                if not record.get("file_path"):
                    raise FileServiceError("媒体版本缺少文件路径")
                if job_record is not None:
                    input_data = job_record.get("input_data")
                    if not isinstance(input_data, Mapping):
                        input_data = json_loads(job_record.get("input_json"), {})
                    self._validate_dynamic_media_state(job_record, input_data, record)
                view_condition = self._media_view_condition(table, record)
                old_current_statement = select(table).where(
                    table.c[parent_column] == record[parent_column],
                    table.c.is_current.is_(True),
                    table.c.id != version_id,
                )
                if view_condition is not None:
                    old_current_statement = old_current_statement.where(view_condition)
                old_current = row_dict(
                    connection.execute(old_current_statement).first()
                )

            project_id, current_target = self._media_version_storage_path(
                kind,
                record,
                current=True,
            )
            source = file_service.resolve_project_path(project_id, record["file_path"])
            moves: list[tuple[Path, Path]] = []
            old_history_relative: str | None = None
            try:
                if old_current and old_current.get("file_path"):
                    _, old_history_target = self._media_version_storage_path(
                        kind,
                        old_current,
                        current=False,
                    )
                    old_source = file_service.resolve_project_path(
                        project_id,
                        old_current["file_path"],
                    )
                    if old_source != old_history_target:
                        file_service.move_file(project_id, old_source, old_history_target)
                        moves.append((old_source, old_history_target))
                    old_history_relative = file_service.relative_project_path(
                        project_id,
                        old_history_target,
                    )
                if source != current_target:
                    file_service.move_file(project_id, source, current_target)
                    moves.append((source, current_target))
                if job_record is not None:
                    input_data = job_record.get("input_data")
                    if not isinstance(input_data, Mapping):
                        input_data = json_loads(job_record.get("input_json"), {})
                    self._validate_dynamic_media_state(job_record, input_data, record)
                current_relative = file_service.relative_project_path(
                    project_id,
                    current_target,
                )
                values: dict[str, Any] = {
                    "file_path": current_relative,
                    "is_current": True,
                }
                if complete:
                    values.update(status="completed", error="")
                if kind == "video" and complete:
                    values["actual_duration_sec"] = actual_duration_sec
                with self.database.engine.begin() as connection:
                    activation_guard = None
                    activation_job: Mapping[str, Any] | None = None
                    if job_record is not None:
                        activation_job = job_record
                        input_data = job_record.get("input_data")
                        if not isinstance(input_data, Mapping):
                            input_data = json_loads(job_record.get("input_json"), {})
                        activation_guard = self._dynamic_activation_guard(
                            connection,
                            activation_job,
                            input_data,
                            record,
                        )
                    current_update = update(table).where(
                        table.c[parent_column] == record[parent_column],
                        table.c.is_current.is_(True),
                    )
                    target_update = update(table).where(
                        table.c.id == version_id,
                        table.c[parent_column] == record[parent_column],
                    )
                    if view_condition is not None:
                        # 场景图按 Scene View 分区激活：只影响同一视图内的 current，
                        # 不触碰其他视图或旧版场景图（NULL 分区）。
                        current_update = current_update.where(view_condition)
                        target_update = target_update.where(view_condition)
                    if old_current is not None:
                        current_update = current_update.where(table.c.id == old_current["id"])
                    else:
                        no_current_statement = select(table.c.id).where(
                            table.c[parent_column] == record[parent_column],
                            table.c.is_current.is_(True),
                        )
                        if view_condition is not None:
                            no_current_statement = no_current_statement.where(view_condition)
                        target_update = target_update.where(~exists(no_current_statement))
                    if activation_guard is not None:
                        if activation_job is None:
                            raise FileServiceError("动态媒体激活缺少 Job 条件")
                        active_state = (
                            select(job.c.id)
                            .select_from(
                                job.join(
                                    workflow_stage,
                                    job.c.workflow_stage_id == workflow_stage.c.id,
                                ).join(
                                    workflow_run,
                                    job.c.workflow_run_id == workflow_run.c.id,
                                )
                            )
                            .where(
                                job.c.id == activation_job.get("id"),
                                job.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES)),
                                job.c.input_signature == activation_job.get("input_signature"),
                                workflow_stage.c.id == activation_guard["stage_id"],
                                workflow_stage.c.workflow_run_id == activation_guard["run_id"],
                                workflow_stage.c.attempt == activation_guard["stage_attempt"],
                                workflow_stage.c.input_signature
                                == activation_guard["stage_signature"],
                                workflow_stage.c.status.not_in(
                                    tuple(_DYNAMIC_PROTECTED_STATUSES)
                                ),
                                workflow_run.c.id == activation_guard["run_id"],
                                workflow_run.c.revision == activation_guard["run_revision"],
                                workflow_run.c.status.not_in(
                                    tuple(_DYNAMIC_PROTECTED_STATUSES)
                                ),
                                ~exists(
                                    select(workflow_stage.c.id).where(
                                        workflow_stage.c.workflow_run_id
                                        == activation_guard["run_id"],
                                        workflow_stage.c.stage_key
                                        == activation_guard["stage_key"],
                                        workflow_stage.c.attempt
                                        > activation_guard["stage_attempt"],
                                    )
                                ),
                            )
                            .exists()
                        )
                        current_update = current_update.where(active_state)
                        target_update = target_update.where(active_state)
                        target_update = target_update.where(
                            table.c.input_signature == activation_job.get("input_signature"),
                            table.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES)),
                            table.c.is_current.is_(False),
                        )
                    current_result = connection.execute(current_update.values(is_current=False))
                    if old_current and current_result.rowcount != 1:
                        raise FileServiceError("旧媒体 current 条件更新未命中")
                    if old_current and old_history_relative:
                        history_result = connection.execute(
                            update(table)
                            .where(table.c.id == old_current["id"])
                            .values(file_path=old_history_relative)
                        )
                        if history_result.rowcount != 1:
                            raise FileServiceError("旧媒体历史路径更新未命中")
                    activation_result = connection.execute(target_update.values(**values))
                    if activation_result.rowcount != 1:
                        # 手动与动态路径统一校验：条件更新未命中说明并发下状态已变化，
                        # 抛错以回滚已做的文件移动，避免文件与数据库状态错位。
                        raise FileServiceError("媒体版本激活条件未命中，结果已过期")
            except Exception as exc:
                try:
                    self._rollback_media_moves(project_id, moves)
                except FileServiceError as rollback_exc:
                    raise FileServiceError(f"媒体版本切换失败，且回滚失败：{rollback_exc}") from exc
                raise
        return self._get_version(kind, version_id)

    def _deactivate_media_version(
        self,
        kind: MediaKind,
        version_id: str,
    ) -> dict[str, Any]:
        table, _ = _MEDIA_TABLES[kind]
        with _MEDIA_VERSION_FILE_LOCK:
            with self.database.engine.connect() as connection:
                record = row_dict(
                    connection.execute(select(table).where(table.c.id == version_id)).first()
                )
            if record is None or record["error"] == _DELETED_MEDIA_ERROR:
                raise not_found("媒体版本")
            if not record["is_current"]:
                return self._get_version(kind, version_id)
            project_id, history_target = self._media_version_storage_path(
                kind,
                record,
                current=False,
            )
            source = file_service.resolve_project_path(project_id, record["file_path"])
            moved = source != history_target
            try:
                if moved:
                    file_service.move_file(project_id, source, history_target)
                history_relative = file_service.relative_project_path(
                    project_id,
                    history_target,
                )
                with self.database.engine.begin() as connection:
                    result = connection.execute(
                        update(table)
                        .where(table.c.id == version_id)
                        .values(file_path=history_relative, is_current=False)
                    )
                if result.rowcount != 1:
                    # 条件 UPDATE 未命中：文件已改名为历史版而数据库未更新，
                    # 抛错触发下面的文件回滚，避免文件与数据库状态错位。
                    raise FileServiceError("取消当前版本条件未命中")
            except Exception as exc:
                if moved and history_target.exists():
                    try:
                        file_service.move_file(project_id, history_target, source)
                    except FileServiceError as rollback_exc:
                        raise FileServiceError(
                            f"取消当前版本失败，且回滚失败：{rollback_exc}"
                        ) from exc
                raise
        return self._get_version(kind, version_id)

    def _finish_upload(
        self,
        *,
        kind: MediaKind,
        version_id: str,
        project_id: str,
        target: Path,
        data: bytes,
    ) -> dict[str, Any]:
        table, _ = _MEDIA_TABLES[kind]
        relative = file_service.relative_project_path(project_id, target)
        working_target = file_service.resolve_project_path(
            project_id,
            Path("temp")
            / "media-results"
            / f"{self._safe_storage_token(version_id)}{target.suffix}",
        )
        working_relative = file_service.relative_project_path(project_id, working_target)
        target_created = False
        try:
            file_service.write_bytes_atomic(project_id, working_relative, data)
            file_service.move_file(project_id, working_target, target)
            target_created = True
            actual_duration_sec = self._verify_video(target) if kind == "video" else None
            activated = self._activate_media_version(
                kind,
                version_id,
                source_relative=relative,
                complete=True,
                actual_duration_sec=actual_duration_sec,
            )
        except Exception as exc:
            self._delete_failed_target(project_id, working_target)
            if target_created:
                self._delete_failed_target(project_id, target)
            if not self._set_media_status(table, version_id, "failed", str(exc)):
                # 版本已脱离在途态（例如已被并发激活为 completed）：不能删行，
                # 也不能假装失败，记录告警后按原异常上抛。
                logger.warning(
                    "上传失败但媒体版本状态未更新（版本已非在途态）：version=%s",
                    version_id,
                )
            raise
        if kind == "asset_image":
            ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        if kind == "video":
            # 手动上传的视频同样提取末帧，保证下一镜可引用
            end_frame_working: Path | None = None
            try:
                current_video = file_service.resolve_project_path(
                    project_id,
                    activated["file_path"],
                )
                end_frame_target = current_video.with_name(f"{current_video.stem}-end.jpg")
                end_frame_working = file_service.resolve_project_path(
                    project_id,
                    Path("temp")
                    / "media-results"
                    / f"{self._safe_storage_token(version_id)}-end.jpg",
                )
                end_frame_working.parent.mkdir(parents=True, exist_ok=True)
                self._extract_last_frame(current_video, end_frame_working)
                file_service.move_file(project_id, end_frame_working, end_frame_target)
                end_frame_relative = file_service.relative_project_path(
                    project_id,
                    end_frame_target,
                )
                with self.database.engine.begin() as connection:
                    connection.execute(
                        update(video_version)
                        .where(video_version.c.id == version_id)
                        .values(end_frame_path=end_frame_relative)
                    )
            except Exception as frame_exc:
                if end_frame_working is not None:
                    self._delete_failed_target(project_id, end_frame_working)
                logger.warning(
                    "上传视频提取末帧失败，下一镜将不引用该帧：version=%s error=%s",
                    version_id,
                    frame_exc,
                )
        return activated

    def _get_version(self, kind: MediaKind, version_id: str) -> dict[str, Any]:
        table, parent_column = _MEDIA_TABLES[kind]
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(table).where(table.c.id == version_id)).first()
            )
            if record is None or record["error"] == _DELETED_MEDIA_ERROR:
                raise not_found("媒体版本")
            if kind == "asset_image":
                project_id = connection.execute(
                    select(asset.c.project_id).where(asset.c.id == record[parent_column])
                ).scalar()
            else:
                project_id = connection.execute(
                    select(shot.c.project_id).where(shot.c.id == record[parent_column])
                ).scalar()
        if not project_id:
            raise not_found("媒体所属项目")
        return self._decode_version(record, project_id)

    def set_current(self, kind: MediaKind, version_id: str) -> dict[str, Any]:
        table, _ = _MEDIA_TABLES[kind]
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(table).where(table.c.id == version_id)).first()
            )
            if record is None or record["error"] == _DELETED_MEDIA_ERROR:
                raise not_found("媒体版本")
            if record["status"] != "completed" or not record.get("file_path"):
                raise conflict("只有已完成且文件存在的版本可以设为当前版本")
        activated = self._activate_media_version(kind, version_id)
        if kind == "asset_image":
            ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        return activated

    def unset_current(self, kind: MediaKind, version_id: str) -> dict[str, Any]:
        return self._deactivate_media_version(kind, version_id)

    def delete_version(self, kind: MediaKind, version_id: str) -> None:
        table, parent_column = _MEDIA_TABLES[kind]
        # 与 _activate/_deactivate_media_version 共用同一把锁并做乐观条件更新，
        # 避免与「设置当前版本/任务完成激活」并发时把刚激活的 current 版本删掉。
        with _MEDIA_VERSION_FILE_LOCK:
            with self.database.engine.begin() as connection:
                record = row_dict(
                    connection.execute(select(table).where(table.c.id == version_id)).first()
                )
                if record is None or record["error"] == _DELETED_MEDIA_ERROR:
                    raise not_found("媒体版本")
                if record["is_current"]:
                    raise conflict("当前媒体版本不能直接删除，请先切换其他版本")
                if record["status"] in _ACTIVE_MEDIA_STATUSES:
                    raise conflict("正在执行的媒体版本不能删除，请等待任务结束")
                if kind == "keyframe":
                    self._ensure_keyframe_not_referenced(connection, version_id)
                if kind == "asset_image":
                    project_id = connection.execute(
                        select(asset.c.project_id).where(asset.c.id == record[parent_column])
                    ).scalar()
                else:
                    project_id = connection.execute(
                        select(shot.c.project_id).where(shot.c.id == record[parent_column])
                    ).scalar()
                values: dict[str, Any] = {
                    "file_path": None,
                    "status": "failed",
                    "is_current": False,
                    "error": _DELETED_MEDIA_ERROR,
                }
                if kind == "video":
                    values["end_frame_path"] = None
                # 乐观条件：仅当版本仍处于读取时的非激活、非执行状态时才删除，
                # 防止读取后被 set_current/任务完成激活的版本被误删。
                result = connection.execute(
                    update(table)
                    .where(
                        table.c.id == version_id,
                        table.c.is_current.is_(False),
                        table.c.status.not_in(_ACTIVE_MEDIA_STATUSES),
                    )
                    .values(**values)
                )
                if result.rowcount != 1:
                    raise conflict("媒体版本状态已变化，请刷新后重试")
        if project_id and record.get("file_path"):
            try:
                file_service.delete_file(project_id, record["file_path"])
            except Exception:
                logger.warning("删除已停用版本文件失败（不影响状态）：%s", record["file_path"])
        if kind == "video" and project_id and record.get("end_frame_path"):
            try:
                file_service.delete_file(project_id, record["end_frame_path"])
            except Exception:
                logger.warning(
                    "删除已停用视频末帧文件失败（不影响状态）：%s", record["end_frame_path"]
                )

    @staticmethod
    def _ensure_keyframe_not_referenced(connection: Any, keyframe_id: str) -> None:
        video_rows = connection.execute(
            select(video_version.c.id, video_version.c.status).where(
                video_version.c.keyframe_version_id == keyframe_id,
                video_version.c.error != _DELETED_MEDIA_ERROR,
            )
        ).all()
        if any(row.status in _ACTIVE_MEDIA_STATUSES for row in video_rows):
            raise conflict("关键帧仍被生成中的视频引用，不能删除")

        video_ids = {row.id for row in video_rows}
        if video_ids:
            active_video_job = connection.execute(
                select(job.c.id)
                .where(
                    job.c.target_type == "video",
                    job.c.target_id.in_(video_ids),
                    job.c.status.in_(_ACTIVE_MEDIA_STATUSES),
                )
                .limit(1)
            ).first()
            if active_video_job:
                raise conflict("关键帧仍被活动视频任务引用，不能删除")

        # 按项目收敛扫描范围：关键帧所属分镜的项目，避免全表扫描所有分镜。
        project_id = connection.execute(
            select(shot.c.project_id)
            .select_from(keyframe_version)
            .join(shot, shot.c.id == keyframe_version.c.shot_id)
            .where(keyframe_version.c.id == keyframe_id)
        ).scalar()
        project_statement = select(shot.c.reference_bindings_json)
        if project_id is not None:
            project_statement = project_statement.where(shot.c.project_id == project_id)
        for raw_bindings in connection.scalars(project_statement):
            bindings = json_loads(raw_bindings, [])
            if not isinstance(bindings, list):
                continue
            if any(
                isinstance(binding, dict)
                and binding.get("role") == "previous_keyframe"
                and binding.get("keyframe_id") == keyframe_id
                for binding in bindings
            ):
                raise conflict("关键帧仍被后续分镜引用，不能删除")

    def resolve_video_download(self, video_id: str) -> Path:
        record = self._get_version("video", video_id)
        if record["status"] != "completed" or not record.get("file_path"):
            raise conflict("视频尚未完成")
        current = self._shot(record["shot_id"])
        path = file_service.resolve_project_path(current["project_id"], record["file_path"])
        if not path.is_file():
            raise not_found("视频文件")
        return path

    def export_current_videos(self, project_id: str) -> Path:
        self._project(project_id)
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(
                    video_version.c.file_path,
                    shot.c.shot_no,
                    shot.c.id.label("shot_id"),
                )
                .join(shot, shot.c.id == video_version.c.shot_id)
                .where(
                    shot.c.project_id == project_id,
                    video_version.c.is_current.is_(True),
                    video_version.c.status == "completed",
                )
                .order_by(shot.c.shot_order)
            ).all()
        if not records:
            raise conflict("当前项目没有可导出的当前视频")
        # 流式写出 zip：直接写临时文件而非整体驻留内存 BytesIO，
        # 避免多视频（单个最大 100MB）导出时 OOM。
        relative = f"export/current-videos-{utc_now().replace(':', '-')}.zip"
        target = file_service.resolve_project_path(project_id, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_zip = target.with_name(f"{target.stem}.part")
        wrote_any = False
        try:
            with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for record in records:
                    path = file_service.resolve_project_path(project_id, record.file_path)
                    if path.is_file():
                        archive.write(
                            path,
                            arcname=f"{record.shot_no:03d}_{record.shot_id}{path.suffix.lower()}",
                        )
                        wrote_any = True
            if not wrote_any:
                raise conflict("当前视频文件均不存在，无法导出")
            os.replace(temp_zip, target)
        finally:
            temp_zip.unlink(missing_ok=True)
        # 清理历史导出的时间戳 zip：该目录会被多次导出反复堆积，
        # 保留本次结果、删除其余 current-videos-*.zip 即可。
        try:
            for stale in target.parent.glob("current-videos-*.zip"):
                if stale != target:
                    stale.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理历史导出 zip 失败：%s", exc)
        return target

    async def handle_asset_image(self, job_record: dict[str, Any]) -> dict[str, Any]:
        return await self._handle_image_job(job_record, kind="asset_image")

    async def handle_keyframe(self, job_record: dict[str, Any]) -> dict[str, Any]:
        return await self._handle_image_job(job_record, kind="keyframe")

    async def _handle_image_job(
        self, job_record: dict[str, Any], *, kind: Literal["asset_image", "keyframe"]
    ) -> dict[str, Any]:
        table = asset_image if kind == "asset_image" else keyframe_version
        version_id = job_record["target_id"]
        version = self._get_version(kind, version_id)
        project_id = ""
        target: Path | None = None
        working_target: Path | None = None
        target_created = False
        media_completed = False
        temporary_references: list[str] = []
        input_data: dict[str, Any] = {}
        try:
            raw_input = job_record.get("input_data")
            input_data = (
                dict(raw_input)
                if isinstance(raw_input, Mapping)
                else json_loads(job_record.get("input_json"), {})
            )
            await self._wait_for_job_dependencies(job_record)
            version = self._get_version(kind, version_id)
            self._validate_dynamic_media_state(job_record, input_data, version)
            if kind == "asset_image":
                current = self._asset(version["asset_id"])
                project_id = current["project_id"]
                # 每项只 resolve 一次；参考图绑定存在但文件缺失/失效时不允许静默降级，
                # 与关键帧路径同口径：直接失败，避免提示词参考数量与实际输入不一致。
                reference_items = list(version["reference_files_json"] or [])
                references = []
                missing_references: list[str] = []
                for item in reference_items:
                    resolved_reference = file_service.resolve_project_path(project_id, item)
                    if resolved_reference.is_file():
                        references.append(resolved_reference)
                    else:
                        missing_references.append(str(item))
                if reference_items and missing_references:
                    raise conflict(
                        "素材图参考文件缺失或失效（素材已绑定参考图，但磁盘文件不存在或"
                        "记录无法解析），请先在素材库重新生成或上传图片后重试"
                    )
                target = file_service.asset_image_path(
                    project_id,
                    current["asset_type"],
                    current["id"],
                    version["version_no"],
                    asset_name=current["name"],
                    storage_name=self._project_storage_name(project_id),
                )
            else:
                current = self._shot(version["shot_id"])
                project_id = current["project_id"]
                if self._is_dynamic_media_input(input_data):
                    references, temporary_references = await self._dynamic_reference_files(
                        project_id,
                        str(job_record["id"]),
                        input_data,
                    )
                    expected_references = self._prompt_reference_count(
                        str(version.get("prompt_snapshot") or "")
                    )
                    if expected_references and len(references) < expected_references:
                        raise conflict(
                            "动态关键帧参考图输入不完整，提示词中的 @Image 编号无法对应"
                        )
                else:
                    bound_items = self._binding_reference_items(
                        project_id,
                        version.get("reference_bindings") or [],
                    )
                    references = [path for path, _ in bound_items]
                    if (version.get("reference_bindings") or []) and len(bound_items) < len(
                        version.get("reference_bindings") or []
                    ):
                        # 参考图绑定存在但文件缺失/记录失效：不允许静默降级（含部分缺失）
                        raise conflict(
                            "关键帧参考图文件缺失或失效（分镜已绑定素材图，但磁盘文件不存在或"
                            "记录无法解析），请先在素材库重新生成或上传图片后重试"
                        )
                chapter_no, chapter_title = self._chapter_folder_info(current.get("chapter_id"))
                target = file_service.keyframe_path(
                    project_id,
                    self._safe_storage_token(current["id"])
                    if self._is_dynamic_media_input(input_data)
                    else current["id"],
                    version["version_no"],
                    shot_no=current["shot_no"],
                    storage_name=self._project_storage_name(project_id),
                    chapter_no=chapter_no,
                    chapter_title=chapter_title,
                )
            working_target = file_service.resolve_project_path(
                project_id,
                Path("temp")
                / "media-results"
                / f"{self._safe_storage_token(version_id)}{target.suffix}",
            )
            provider, config = self.providers.resolve(
                kind="image",
                provider_id=version["provider_id"],
            )
            target_type = current["asset_type"] if kind == "asset_image" else "keyframe"
            request_params = self._image_generation_params(
                config["model"],
                target_type,
                input_data.get("params", {}),
                provider_config=config,
            )
            params = {**config["params"], **request_params}
            replayed = self._claim_media_version_or_replay(
                table, version_id, job_record, input_data
            )
            if replayed is not None:
                # 版本已在别的执行流里完成：幂等返回既有产物，不向 Provider 二次提交。
                self._cleanup_dynamic_reference_files(project_id, temporary_references)
                return replayed
            if self._has_saved_result(job_record):
                result = ProviderPollResult.model_validate(job_record["result_data"])
            elif job_record.get("provider_task_id") or version["provider_task_id"]:
                result = await self._poll_existing(
                    provider,
                    job_record,
                    table,
                    version_id,
                    job_record.get("provider_task_id") or version["provider_task_id"],
                    config["timeout_sec"],
                )
            else:
                submission = await provider.submit(
                    prompt=version["prompt_snapshot"],
                    negative_prompt=version["negative_prompt_snapshot"],
                    reference_files=references,
                    params=params,
                )
                result = await self._await_provider_result(
                    provider,
                    job_record,
                    table,
                    version_id,
                    submission,
                    config["timeout_sec"],
                )
            await self._download_provider_result(provider, result, working_target)
            self._verify_image(working_target.read_bytes())
            file_service.move_file(project_id, working_target, target)
            target_created = True
            relative = file_service.relative_project_path(project_id, target)
            self._validate_dynamic_media_state(job_record, input_data, version)
            completed = self._complete_media(
                table,
                version_id,
                relative,
                job_record=job_record,
            )
            media_completed = True
            self._store_provider_url(table, version_id, result.result_url)
            if kind == "keyframe":
                # 关键帧生成完成后自动视觉质检（文字 Provider 启用视觉能力时）；
                # 质检不通过会换 seed 自动重生成，新版本完成时再次质检，
                # 直到通过或达到最大尝试次数。质检入队失败不得影响关键帧主线。
                try:
                    self._maybe_queue_keyframe_qa(
                        project_id=project_id,
                        shot_id=str(current["id"]),
                        version_id=str(version_id),
                        input_data=input_data,
                    )
                except Exception:
                    logger.exception(
                        "关键帧质检任务入队失败，已跳过（shot=%s）", current["id"]
                    )
            self._delete_staged_provider_result(project_id, result)
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            completed_result = {"version_id": version_id, "file_path": completed["file_path"]}
            if self._complete_dynamic_media_job(job_record, input_data, completed_result):
                self._enqueue_dynamic_dependents(str(job_record["id"]))
            return completed_result
        except ProviderPollTimeoutError as exc:
            # 轮询超时或上游任务已不存在：都不按最终失败处理。版本保留在
            # waiting_provider，Job 置 interrupted（可手动重试）。上游任务不存在时
            # _poll_existing 已清空 provider_task_id，重试会重新提交 Provider；
            # 超时情况则保留 task_id，重试继续轮询原任务。
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            self._set_media_status(table, version_id, "waiting_provider")
            self._record_dynamic_media_failure(job_record, input_data, exc)
            self.jobs.repository.interrupt(str(job_record["id"]), str(exc))
            return {
                "status": "interrupted",
                "version_id": version_id,
                "error": sanitize_error_message(exc),
            }
        except JobCancelledError:
            # 用户取消不是生成失败：不改媒体状态、不删已产生的文件，原样穿透。
            raise
        except Exception as exc:
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            self._fail_media_version_cleanup(
                table=table,
                version_id=version_id,
                project_id=project_id,
                working_target=working_target,
                target=target,
                target_created=target_created,
                completed=media_completed,
                error=str(exc),
            )
            self._record_dynamic_media_failure(job_record, input_data, exc)
            if isinstance(exc, MediaDependencyError):
                self.jobs.repository.fail(str(job_record["id"]), str(exc))
                return {
                    "status": "failed",
                    "version_id": version_id,
                    "error": sanitize_error_message(exc),
                }
            raise

    def _resolve_binding_files(self, project_id: str, bindings: list[dict[str, Any]]) -> list[Path]:
        return [path for path, _ in self._binding_reference_items(project_id, bindings)]

    def _shot_associated_asset_ids(self, current: dict[str, Any]) -> set[str]:
        """收集分镜声明关联的所有素材 ID（场景、角色、道具及参考绑定）。"""
        asset_ids = {
            current.get("scene_asset_id"),
            *(current.get("character_ids") or []),
            *(current.get("prop_ids") or []),
            *[
                b.get("asset_id")
                for b in (current.get("reference_bindings") or [])
                if b.get("role") != "previous_keyframe"
            ],
        }
        return {str(item) for item in asset_ids if item}

    def _ensure_asset_images_for_asset_ids(
        self,
        project_id: str,
        asset_ids: set[str],
        *,
        image_provider_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """为缺少素材图的素材入队素材图生成。

        素材图统一作为图生图参考，不再区分设定展板与干净参考图；
        已有当前完成图（is_current=1 且 completed）或任意在途版本
        （queued/running/waiting_provider/downloading）时不重复入队；
        入队失败只记录日志，不阻断调用方。
        """
        if not asset_ids:
            return []
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(asset.c.id, asset.c.name).where(asset.c.id.in_(asset_ids))
            ).all()
            covered = {
                row.asset_id
                for row in connection.execute(
                    select(asset_image.c.asset_id)
                    .where(
                        asset_image.c.asset_id.in_(asset_ids),
                        # 在途版本入队时写的是 is_current=False（只有完成激活才置
                        # True），所以在途判定不能叠加 is_current 条件，否则同一素材
                        # 的 queued/running 任务对后续调用不可见，会被重复入队并产生
                        # 重复付费的生图调用（一章内多分镜共用同一素材时尤为明显）。
                        or_(
                            and_(
                                asset_image.c.is_current.is_(True),
                                asset_image.c.status == "completed",
                            ),
                            asset_image.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES)),
                        ),
                    )
                )
            }
        names = {row.id: str(row.name) for row in rows}
        prepared: list[dict[str, Any]] = []
        for asset_id in sorted(asset_ids):
            if asset_id in covered:
                continue
            name = names.get(asset_id, asset_id)
            try:
                job_record = self.queue_asset_image(
                    asset_id,
                    {
                        "provider_id": image_provider_id,
                        "params": {},
                    },
                )
                prepared.append({"name": name, "job_id": job_record.get("id")})
            except Exception:
                logger.exception("自动补生成素材图失败：asset=%s", asset_id)
        return prepared

    def _ensure_asset_images_for_shot(
        self,
        current: dict[str, Any],
        *,
        image_provider_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """为当前分镜声明关联的全部素材检查并补齐素材图。"""
        asset_ids = self._shot_associated_asset_ids(current)
        return self._ensure_asset_images_for_asset_ids(
            current["project_id"], asset_ids, image_provider_id=image_provider_id
        )

    def _current_shot_audio_paths(self, project_id: str, shot_id: str) -> list[Path]:
        """当前配音音频文件（按对白行顺序，最多 3 段）。

        供支持音频参考输入的视频模型（Seedance 2.0 等）驱动口型；
        无当前配音时返回空列表，由 Provider 自行决定是否开 generate_audio。
        """
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(shot_audio.c.file_path)
                .where(
                    shot_audio.c.shot_id == shot_id,
                    shot_audio.c.is_current.is_(True),
                    shot_audio.c.status == "completed",
                )
                .order_by(shot_audio.c.line_order)
                .limit(3)
            ).scalars()
        paths: list[Path] = []
        for relative in records:
            if not relative:
                continue
            path = file_service.resolve_project_path(project_id, relative)
            if path.is_file() and path.stat().st_size > 0:
                paths.append(path)
        return paths

    @staticmethod
    def _text_provider_supports_vision(config: Mapping[str, Any]) -> bool:
        """文字 Provider 是否声明支持图片输入（视觉质检能力）。"""
        params = config.get("params") or {}
        return str(params.get("supports_vision") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    # ---- 一键全链编排：提示词/导演计划 → 关键帧 → 视频 ----

    def queue_shot_pipeline(
        self,
        chapter_id: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        """一键全链编排入口：三步链式任务（提示词 → 关键帧 → 视频）。

        第一步补齐缺失的图/视频提示词与导演计划；第二步等待提示词完成后
        补齐缺失素材图并批量生成关键帧（依赖素材图任务）；第三步等待关键帧
        完成后批量生成视频。
        """
        with self.database.engine.connect() as connection:
            chapter_record = row_dict(
                connection.execute(
                    select(chapter).where(chapter.c.id == chapter_id)
                ).first()
            )
        if chapter_record is None:
            raise not_found("章节")
        current_project = self._project(chapter_record["project_id"])
        with self.database.engine.connect() as connection:
            shot_ids = list(
                connection.execute(
                    select(shot.c.id).where(shot.c.chapter_id == chapter_id)
                ).scalars()
            )
        continuity_job = ShotService(self.database, self.jobs).queue_continuity_check(
            current_project["id"],
            {
                "ids": shot_ids,
                "apply_fixes": True,
                "insert_transitions": False,
                "require_pass": True,
                "provider_id": options.get("provider_id")
                or current_project["default_text_provider_id"],
                "params": options.get("params", {}),
            },
        )
        return self.jobs.create(
            project_id=current_project["id"],
            chapter_id=chapter_id,
            job_type="run_shot_pipeline",
            target_type="chapter",
            target_id=chapter_id,
            provider_kind="text",
            provider_id=options.get("provider_id")
            or current_project["default_text_provider_id"],
            input_data={
                "chapter_id": chapter_id,
                "params": options.get("params", {}),
                "continuity_job_id": continuity_job["id"],
            },
            depends_on=[continuity_job["id"]],
        )

    async def handle_shot_pipeline(self, job_record: dict[str, Any]) -> dict[str, Any]:
        """第一步：为缺失提示词/导演计划的分镜入队生成任务，并链式触发第二步。"""
        input_data = dict(job_record.get("input_data") or {})
        chapter_id = str(input_data["chapter_id"])
        params = input_data.get("params") or {}
        with self.database.engine.connect() as connection:
            chapter_record = row_dict(
                connection.execute(
                    select(chapter).where(chapter.c.id == chapter_id)
                ).first()
            )
        if chapter_record is None:
            return {"status": "failed", "error": "章节不存在"}
        project_id = chapter_record["project_id"]
        current_project = self._project(project_id)
        shots_service = ShotService(self.database, self.jobs)
        created: list[str] = []
        failures: list[dict[str, Any]] = []
        for item in shots_service.list(chapter_id):
            shot_id = str(item["id"])
            try:
                if not str(item.get("image_prompt") or "").strip():
                    created.append(
                        str(
                            shots_service.queue_prompt(
                                shot_id, "image", {"params": params}
                            )["id"]
                        )
                    )
                if not str(item.get("video_prompt") or "").strip():
                    created.append(
                        str(
                            shots_service.queue_prompt(
                                shot_id, "video", {"params": params}
                            )["id"]
                        )
                    )
                if not item.get("director_plan"):
                    created.append(
                        str(
                            shots_service.queue_director_plan(
                                shot_id, {"params": params}
                            )["id"]
                        )
                    )
            except Exception as exc:
                failures.append(
                    {"shot_id": shot_id, "error": sanitize_error_message(exc)}
                )
        media_step = self.jobs.create(
            project_id=project_id,
            chapter_id=chapter_id,
            job_type="run_shot_pipeline_media",
            target_type="chapter",
            target_id=chapter_id,
            provider_kind="image",
            provider_id=current_project["default_image_provider_id"],
            input_data={"chapter_id": chapter_id, "params": params},
            depends_on=created or None,
        )
        return {
            "status": "media_step_queued",
            "prompt_jobs": created,
            "media_job": media_step["id"],
            "failures": failures,
        }

    @staticmethod
    def _has_current_media(
        connection: Any,
        table: Any,
        parent_column: str,
        parent_id: str,
    ) -> bool:
        return bool(
            connection.execute(
                select(table.c.id).where(
                    table.c[parent_column] == parent_id,
                    table.c.is_current.is_(True),
                    table.c.status == "completed",
                )
            ).first()
        )

    async def handle_shot_pipeline_media(
        self, job_record: dict[str, Any]
    ) -> dict[str, Any]:
        """第二步：补齐缺失素材图并批量生成关键帧，链式触发第三步。"""
        input_data = dict(job_record.get("input_data") or {})
        chapter_id = str(input_data["chapter_id"])
        params = input_data.get("params") or {}
        with self.database.engine.connect() as connection:
            chapter_record = row_dict(
                connection.execute(
                    select(chapter).where(chapter.c.id == chapter_id)
                ).first()
            )
        if chapter_record is None:
            return {"status": "failed", "error": "章节不存在"}
        project_id = chapter_record["project_id"]
        current_project = self._project(project_id)
        shots_service = ShotService(self.database, self.jobs)
        keyframe_jobs: list[str] = []
        failures: list[dict[str, Any]] = []
        skipped_keyframes = 0
        prepared_references = 0
        for item in shots_service.list(chapter_id):
            shot_id = str(item["id"])
            with self.database.engine.connect() as connection:
                if self._has_current_media(
                    connection, keyframe_version, "shot_id", shot_id
                ):
                    skipped_keyframes += 1
                    continue
            current = self._shot(shot_id)
            prepared = self._ensure_asset_images_for_shot(
                current,
                image_provider_id=current_project["default_image_provider_id"],
            )
            prepared_references += len(prepared)
            reference_jobs = [
                str(entry["job_id"]) for entry in prepared if entry.get("job_id")
            ]
            try:
                keyframe_jobs.append(
                    str(
                        self.queue_keyframe(
                            shot_id,
                            {
                                "auto_prepare_references": False,
                                "depends_on": reference_jobs,
                                "params": params,
                            },
                        )["id"]
                    )
                )
            except ServiceError as exc:
                failures.append(
                    {"shot_id": shot_id, "error": sanitize_error_message(exc)}
                )
        videos_step = self.jobs.create(
            project_id=project_id,
            chapter_id=chapter_id,
            job_type="run_shot_pipeline_videos",
            target_type="chapter",
            target_id=chapter_id,
            provider_kind="video",
            provider_id=current_project["default_video_provider_id"],
            input_data={"chapter_id": chapter_id, "params": params},
            depends_on=keyframe_jobs or None,
        )
        return {
            "status": "video_step_queued",
            "prepared_references": prepared_references,
            "keyframe_jobs": keyframe_jobs,
            "skipped_keyframes": skipped_keyframes,
            "video_job": videos_step["id"],
            "failures": failures,
        }

    async def handle_shot_pipeline_videos(
        self, job_record: dict[str, Any]
    ) -> dict[str, Any]:
        """第三步：关键帧全部完成后批量生成视频。"""
        input_data = dict(job_record.get("input_data") or {})
        chapter_id = str(input_data["chapter_id"])
        params = input_data.get("params") or {}
        shots_service = ShotService(self.database, self.jobs)
        video_jobs: list[str] = []
        failures: list[dict[str, Any]] = []
        skipped_videos = 0
        for item in shots_service.list(chapter_id):
            shot_id = str(item["id"])
            with self.database.engine.connect() as connection:
                if self._has_current_media(connection, video_version, "shot_id", shot_id):
                    skipped_videos += 1
                    continue
            try:
                video_jobs.append(
                    str(self.queue_video(shot_id, {"params": params})["id"])
                )
            except ServiceError as exc:
                failures.append(
                    {"shot_id": shot_id, "error": sanitize_error_message(exc)}
                )
        return {
            "status": "completed",
            "video_jobs": video_jobs,
            "skipped_videos": skipped_videos,
            "failures": failures,
        }

    def _keyframe_qa_attempt_count(self, shot_id: str) -> int:
        """该分镜已完成视觉质检的关键帧版本数（用于限制自动重试次数）。"""
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(keyframe_version.c.provenance_json).where(
                    keyframe_version.c.shot_id == shot_id
                )
            ).scalars()
        count = 0
        for raw in records:
            if isinstance(raw, str) and _KEYFRAME_QA_PROVENANCE_KEY in raw:
                count += 1
        return count

    def _maybe_queue_keyframe_qa(
        self,
        *,
        project_id: str,
        shot_id: str,
        version_id: str,
        input_data: Mapping[str, Any],
    ) -> None:
        """关键帧完成后，若文字 Provider 支持视觉能力则入队质检任务。

        不满足条件时静默跳过：质检是可选的增强路径，不影响关键帧主线。
        """
        current_project = self._project(project_id)
        try:
            _, config = self.providers.resolve(
                kind="text",
                provider_id=current_project.get("default_text_provider_id"),
            )
        except ServiceError:
            return
        if not self._text_provider_supports_vision(config):
            return
        if self._keyframe_qa_attempt_count(shot_id) >= _KEYFRAME_QA_MAX_ATTEMPTS:
            return
        self.jobs.create(
            project_id=project_id,
            job_type="check_keyframe_quality",
            target_type="keyframe",
            target_id=version_id,
            provider_kind="text",
            provider_id=config["id"],
            input_data={"shot_id": shot_id, "params": input_data.get("params", {})},
        )

    def _write_keyframe_qa_result(self, version_id: str, qa: dict[str, Any]) -> None:
        """把质检结果写入关键帧版本 provenance（不覆盖既有字段）。"""
        version = self._get_version("keyframe", version_id)
        provenance = json_loads(version.get("provenance_json"), {})
        provenance[_KEYFRAME_QA_PROVENANCE_KEY] = qa
        with self.database.engine.begin() as connection:
            connection.execute(
                update(keyframe_version)
                .where(keyframe_version.c.id == version_id)
                .values(provenance_json=json_dumps(provenance))
            )

    async def handle_keyframe_qa(self, job_record: dict[str, Any]) -> dict[str, Any]:
        """关键帧视觉质检：角色身份/画风合规/画面可用性，失败自动换 seed 重生成。"""
        version_id = job_record["target_id"]
        version = self._get_version("keyframe", version_id)
        if version["status"] != "completed" or not version.get("file_path"):
            return {
                "version_id": version_id,
                "skipped": True,
                "reason": "关键帧未完成或文件缺失，跳过质检",
            }
        input_data = dict(job_record.get("input_data") or {})
        shot_record = self._shot(str(version["shot_id"]))
        project_id = shot_record["project_id"]
        current_project = self._project(project_id)
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=job_record.get("provider_id")
            or current_project["default_text_provider_id"],
        )
        if not self._text_provider_supports_vision(config) or not hasattr(
            provider, "generate_vision_json"
        ):
            return {
                "version_id": version_id,
                "skipped": True,
                "reason": "文字 Provider 未启用视觉能力",
            }
        keyframe_path = file_service.resolve_project_path(project_id, version["file_path"])
        if not keyframe_path.is_file():
            return {
                "version_id": version_id,
                "skipped": True,
                "reason": "关键帧文件不存在",
            }
        character_bindings = [
            binding
            for binding in (version.get("reference_bindings") or [])
            if binding.get("role") == "character_identity"
        ]
        character_refs = [
            path
            for path, _ in self._binding_reference_items(project_id, character_bindings)
            if path.is_file()
        ]
        user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n"
            f"{visual_bible_brief(current_project)}"
            f"关键帧画面描述：{version.get('prompt_snapshot') or ''}\n"
            "请按第一张图（关键帧）与后续角色参考图对比质检。"
        )
        output = await provider.generate_vision_json(
            system_prompt=load_prompt("keyframe_qa"),
            user_prompt=user_prompt,
            images=[keyframe_path, *character_refs],
            schema=KeyframeQaOutput,
            params=text_task_params(
                KeyframeQaOutput,
                config["params"],
                input_data.get("params") or {},
            ),
        )
        qa = {
            "passed": bool(output.passed),
            "score": int(output.score),
            "face_drift": bool(output.face_drift),
            "style_violation": bool(output.style_violation),
            "issues": list(output.issues),
            "checked_at": utc_now(),
        }
        self._write_keyframe_qa_result(version_id, qa)
        result: dict[str, Any] = {"version_id": version_id, "qa": qa}
        if (
            not output.passed
            and self._keyframe_qa_attempt_count(str(shot_record["id"]))
            < _KEYFRAME_QA_MAX_ATTEMPTS
        ):
            retry = self.queue_keyframe(
                str(shot_record["id"]),
                {
                    "provider_id": str(version["provider_id"] or "")
                    or current_project["default_image_provider_id"],
                    "params": {
                        **input_data.get("params", {}),
                        "seed": random.randint(1, 2**31 - 1),
                    },
                },
            )
            result["auto_retry"] = {
                "job_id": retry.get("id") or retry.get("batch_id"),
                "reason": f"质检未通过（score={output.score}），自动换 seed 重新生成",
            }
        return result

    async def handle_video(self, job_record: dict[str, Any]) -> dict[str, Any]:
        version_id = job_record["target_id"]
        version = self._get_version("video", version_id)
        project_id = ""
        target: Path | None = None
        working_target: Path | None = None
        target_created = False
        media_completed = False
        temporary_references: list[str] = []
        input_data: dict[str, Any] = {}
        try:
            current = self._shot(version["shot_id"])
            project_id = current["project_id"]
            raw_input = job_record.get("input_data")
            input_data = (
                dict(raw_input)
                if isinstance(raw_input, Mapping)
                else json_loads(job_record.get("input_json"), {})
            )
            # 视频只能在关键帧和上一镜视频依赖成功后读取任何媒体路径；否则
            # 失败依赖也会被误读成文件缺失，甚至提前触发 Provider。
            await self._wait_for_job_dependencies(job_record)
            self._validate_dynamic_media_state(job_record, input_data, version)
            # 依赖完成后重新读取关键帧版本，避免等待期间完成的新文件仍被旧快照遮蔽。
            keyframe = self._get_version("keyframe", version["keyframe_version_id"])
            version = self._get_version("video", version_id)
            self._validate_dynamic_media_state(job_record, input_data, version)
            dynamic_input = self._is_dynamic_media_input(input_data)
            dynamic_paths: list[Path] = []
            legacy_reference_sources: list[dict[str, Any]] = []
            if dynamic_input:
                dynamic_paths, temporary_references = await self._dynamic_reference_files(
                    project_id,
                    str(job_record["id"]),
                    input_data,
                )
            else:
                bindings = input_data.get("reference_bindings")
                if not isinstance(bindings, list):
                    bindings = current["reference_bindings"]
                if bindings:
                    legacy_reference_sources = self._binding_reference_sources(
                        project_id,
                        bindings,
                    )
                    if len(legacy_reference_sources) < len(bindings):
                        raise conflict(
                            "视频参考图文件缺失或失效（分镜已绑定素材图，但磁盘文件不存在或"
                            "记录无法解析），请先在素材库重新生成或上传图片后重试"
                        )
            if not keyframe.get("file_path"):
                raise conflict("视频依赖的关键帧缺少文件路径")
            keyframe_path = file_service.resolve_project_path(project_id, keyframe["file_path"])
            if not keyframe_path.is_file() or keyframe_path.stat().st_size <= 0:
                raise conflict("视频依赖的当前关键帧文件不存在或为空")
            provider, config = self.providers.resolve(
                kind="video",
                provider_id=version["provider_id"],
            )
            params = {**config["params"], **input_data.get("params", {})}
            chapter_no, chapter_title = self._chapter_folder_info(current.get("chapter_id"))
            target = file_service.video_path(
                project_id,
                self._safe_storage_token(current["id"])
                if dynamic_input
                else current["id"],
                version["version_no"],
                shot_no=current["shot_no"],
                storage_name=self._project_storage_name(project_id),
                chapter_no=chapter_no,
                chapter_title=chapter_title,
            )
            working_target = file_service.resolve_project_path(
                project_id,
                Path("temp")
                / "media-results"
                / f"{self._safe_storage_token(version_id)}{target.suffix}",
            )
            replayed = self._claim_media_version_or_replay(
                video_version, version_id, job_record, input_data
            )
            if replayed is not None:
                # 版本已在别的执行流里完成：幂等返回既有产物，不向 Provider 二次提交。
                self._cleanup_dynamic_reference_files(project_id, temporary_references)
                return replayed
            if self._has_saved_result(job_record):
                result = ProviderPollResult.model_validate(job_record["result_data"])
            elif job_record.get("provider_task_id") or version["provider_task_id"]:
                result = await self._poll_existing(
                    provider,
                    job_record,
                    video_version,
                    version_id,
                    job_record.get("provider_task_id") or version["provider_task_id"],
                    config["timeout_sec"],
                )
            else:
                supports_multiple_input_images = input_data.get("supports_multiple_input_images")
                runtime_supports_multiple = self._supports_multiple_video_inputs(provider)
                if supports_multiple_input_images is None:
                    supports_multiple_input_images = runtime_supports_multiple
                if supports_multiple_input_images and not runtime_supports_multiple:
                    raise RuntimeError("视频 Provider 当前不支持任务所需的多参考图输入")
                prepare_multiple = getattr(provider, "prepare_input_images", None)
                prefer_public_urls = bool(
                    getattr(provider, "prefers_public_reference_urls", False)
                )
                if dynamic_input:
                    all_input_paths = [keyframe_path, *dynamic_paths]
                    expected_references = self._prompt_reference_count(
                        str(version.get("prompt_snapshot") or "")
                    )
                    if expected_references and len(all_input_paths) < expected_references:
                        raise conflict(
                            "动态视频参考图输入不完整，提示词中的 @Image 编号无法对应"
                        )
                    if len(all_input_paths) > 1 and not supports_multiple_input_images:
                        raise RuntimeError("动态视频任务需要 Provider 支持多参考图输入")
                    if len(all_input_paths) > 1:
                        if prepare_multiple is None:
                            raise RuntimeError("视频 Provider 缺少多参考图准备方法")
                        prepared = await prepare_multiple(all_input_paths)
                    else:
                        prepared = await provider.prepare_input_image(keyframe_path)
                elif supports_multiple_input_images:
                    bindings = input_data.get("reference_bindings")
                    if not isinstance(bindings, list):
                        bindings = current["reference_bindings"]
                    reference_sources = legacy_reference_sources or self._binding_reference_sources(
                        project_id,
                        bindings,
                    )
                    reference_paths = [Path(item["path"]) for item in reference_sources]
                    if bindings and len(reference_paths) < len(bindings):
                        # 参考图绑定存在但文件缺失/记录失效：不允许静默降级（含部分缺失）
                        raise conflict(
                            "视频参考图文件缺失或失效（分镜已绑定素材图，但磁盘文件不存在或"
                            "记录无法解析），请先在素材库重新生成或上传图片后重试"
                        )

                    # 图片顺序必须与 queue_video 写进 prompt 的 @Image 编号一一对应：
                    # 自由制作连续承接时为「上一镜结束帧 → 关键帧 → 各素材绑定」，
                    # 其他分镜保持「关键帧 → 上一镜结束帧（可选）→ 各素材绑定」。
                    prev_end_frame_path = input_data.get("prev_end_frame_path")
                    resolved_prev: Path | None = None
                    if prev_end_frame_path:
                        resolved_prev = self._readable_project_file(
                            project_id,
                            str(prev_end_frame_path),
                        )
                        if resolved_prev is None:
                            # prompt 已快照且声明了该图，缺图会让后续 @Image 编号整体错位，
                            # 与素材绑定缺失同样按失败处理，不静默降级
                            raise conflict(
                                "上一镜结束帧文件缺失或失效，提示词中的参考图编号将无法对应。"
                                "请重新生成上一镜视频，或重新生成本镜视频提示词后重试"
                            )
                    all_input_paths: list[Path] = []
                    all_input_urls: list[str] = []
                    if resolved_prev is not None and input_data.get(
                        "prev_end_frame_first"
                    ):
                        all_input_paths.append(resolved_prev)
                        all_input_urls.append("")
                    all_input_paths.append(keyframe_path)
                    all_input_urls.append(str(keyframe.get("provider_url") or ""))
                    if resolved_prev is not None and not input_data.get(
                        "prev_end_frame_first"
                    ):
                        all_input_paths.append(resolved_prev)
                        all_input_urls.append("")
                    all_input_paths.extend(reference_paths)
                    all_input_urls.extend(str(item.get("url") or "") for item in reference_sources)
                    if prefer_public_urls:
                        values: list[str] = []
                        for path, url in zip(
                            all_input_paths,
                            all_input_urls,
                            strict=True,
                        ):
                            if self._provider_url_usable(url):
                                values.append(url)
                            else:
                                values.append(
                                    (await provider.prepare_input_image(path))["value"]
                                )
                        prepared = {"values": values, "mode": "url"}
                    else:
                        if prepare_multiple is None:
                            raise RuntimeError("视频 Provider 缺少多参考图准备方法")
                        prepared = await prepare_multiple(all_input_paths)
                else:
                    prepared = await provider.prepare_input_image(keyframe_path)
                submit_prompt = str(version["prompt_snapshot"] or "")
                audio_files: list[Path] | None = None
                if getattr(provider, "supports_audio_input", False):
                    audio_files = self._current_shot_audio_paths(
                        project_id,
                        str(version["shot_id"]),
                    )
                if audio_files:
                    submission = await provider.submit(
                        prompt=submit_prompt,
                        input_image=prepared,
                        duration_sec=version["requested_duration_sec"],
                        params=params,
                        audio_files=audio_files,
                    )
                else:
                    submission = await provider.submit(
                        prompt=submit_prompt,
                        input_image=prepared,
                        duration_sec=version["requested_duration_sec"],
                        params=params,
                    )
                result = await self._await_provider_result(
                    provider,
                    job_record,
                    video_version,
                    version_id,
                    submission,
                    config["timeout_sec"],
                )
            self._set_media_status(video_version, version_id, "downloading")
            self.jobs.repository.set_status(
                job_record["id"], "downloading", message="正在下载视频结果"
            )
            await self._download_provider_result(provider, result, working_target)
            if not working_target.is_file() or working_target.stat().st_size <= 0:
                raise FileServiceError("视频文件为空")
            # 同步 ffprobe 校验放入 FFmpeg 线程池，避免阻塞事件循环
            actual_duration_sec = await run_in_ffmpeg_executor(
                self._verify_video, working_target
            )
            file_service.move_file(project_id, working_target, target)
            target_created = True
            relative = file_service.relative_project_path(project_id, target)
            self._validate_dynamic_media_state(job_record, input_data, version)
            completed = self._complete_media(
                video_version,
                version_id,
                relative,
                actual_duration_sec=actual_duration_sec,
                job_record=job_record,
            )
            media_completed = True

            # 提取视频末帧，供下一镜衔接引用。失败不影响本次视频生成成功
            end_frame_working: Path | None = None
            try:
                # 与视频同目录同名，仅扩展名不同：自动跟随项目存储布局与章节分目录，
                # 激活后文件可能已被移动到 current 路径，须以 completed.file_path 为准
                current_video = file_service.resolve_project_path(
                    project_id,
                    completed["file_path"],
                )
                end_frame_target = current_video.with_name(f"{current_video.stem}-end.jpg")
                end_frame_working = file_service.resolve_project_path(
                    project_id,
                    Path("temp")
                    / "media-results"
                    / f"{self._safe_storage_token(version_id)}-end.jpg",
                )
                end_frame_working.parent.mkdir(parents=True, exist_ok=True)
                # 同步 ffmpeg 提取放入 FFmpeg 线程池，避免阻塞事件循环
                await run_in_ffmpeg_executor(
                    self._extract_last_frame,
                    current_video,
                    end_frame_working,
                )
                file_service.move_file(project_id, end_frame_working, end_frame_target)
                end_frame_relative = file_service.relative_project_path(
                    project_id,
                    end_frame_target,
                )
                with self.database.engine.begin() as connection:
                    connection.execute(
                        update(video_version)
                        .where(video_version.c.id == version_id)
                        .values(end_frame_path=end_frame_relative)
                    )
            except Exception as frame_exc:
                if end_frame_working is not None:
                    self._delete_failed_target(project_id, end_frame_working)
                logger.warning(
                    "提取视频末帧失败，下一镜将不引用该帧：version=%s error=%s",
                    version_id,
                    frame_exc,
                )

            self._delete_staged_provider_result(project_id, result)
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            completed_result = {"version_id": version_id, "file_path": completed["file_path"]}
            if self._complete_dynamic_media_job(job_record, input_data, completed_result):
                self._enqueue_dynamic_dependents(str(job_record["id"]))
            return completed_result
        except ProviderPollTimeoutError as exc:
            # 轮询超时：上游任务可能仍在生成，不按最终失败处理。
            # version 保留 provider_task_id 置回 waiting_provider；job 置
            # interrupted（可手动重试，重试走 _poll_existing 继续轮询原任务，
            # 不会重新提交）。动态 stage/run 照常汇总为 partial_failed，
            # 由流水线的恢复流程或 Job 面板的重试按钮继续推进。
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            self._set_media_status(video_version, version_id, "waiting_provider")
            self._record_dynamic_media_failure(job_record, input_data, exc)
            self.jobs.repository.interrupt(str(job_record["id"]), str(exc))
            return {
                "status": "interrupted",
                "version_id": version_id,
                "error": sanitize_error_message(exc),
            }
        except JobCancelledError:
            # 用户取消不是生成失败：不改媒体状态、不删已产生的文件，原样穿透。
            raise
        except Exception as exc:
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
            self._fail_media_version_cleanup(
                table=video_version,
                version_id=version_id,
                project_id=project_id,
                working_target=working_target,
                target=target,
                target_created=target_created,
                completed=media_completed,
                error=str(exc),
            )
            self._record_dynamic_media_failure(job_record, input_data, exc)
            if isinstance(exc, MediaDependencyError):
                self.jobs.repository.fail(str(job_record["id"]), str(exc))
                return {
                    "status": "failed",
                    "version_id": version_id,
                    "error": sanitize_error_message(exc),
                }
            raise

    async def _await_provider_result(
        self,
        provider: Any,
        job_record: dict[str, Any],
        table: Any,
        version_id: str,
        submission: Any,
        timeout_sec: int,
    ) -> ProviderPollResult:
        self._raise_if_job_cancelled(job_record["id"])
        task_id = submission.task_id
        if task_id:
            self._set_media_status(table, version_id, "waiting_provider", provider_task_id=task_id)
            self.jobs.repository.set_provider_task(
                job_record["id"], task_id, status="waiting_provider"
            )
        if submission.status == "completed":
            result = ProviderPollResult(
                task_id=task_id,
                status="completed",
                **submission.result,
            )
            return self._save_provider_result(job_record["id"], result)
        if not task_id:
            raise RuntimeError(submission.message or "Provider 未返回任务 ID")
        return await self._poll_existing(
            provider,
            job_record,
            table,
            version_id,
            task_id,
            timeout_sec,
        )

    async def _poll_existing(
        self,
        provider: Any,
        job_record: dict[str, Any],
        table: Any,
        version_id: str,
        task_id: str,
        timeout_sec: int,
    ) -> ProviderPollResult:
        self._raise_if_job_cancelled(job_record["id"])
        self._set_media_status(table, version_id, "waiting_provider", provider_task_id=task_id)
        self.jobs.repository.set_provider_task(job_record["id"], task_id, status="waiting_provider")
        try:
            async with asyncio.timeout(timeout_sec):
                while True:
                    self._raise_if_job_cancelled(job_record["id"])
                    result = await provider.poll(task_id)
                    if result.status == "completed":
                        return self._save_provider_result(job_record["id"], result)
                    if result.status == "failed":
                        raise RuntimeError(result.error or "Provider 任务失败")
                    await asyncio.sleep(settings.provider_poll_interval_sec)
        except JobCancelledError:
            # 取消是可恢复的用户意图，不是 Provider 失败：原样穿透，由调用方按
            # 取消处理，不在这里改写媒体状态或让上层误记为 failed。
            raise
        except ProviderError as exc:
            if not self._is_provider_task_missing_error(exc):
                raise
            # 上游任务已不存在（过期/被清理）：继续轮询永远拿不到结果，也不能
            # 当作生成失败（结果可能早已产出）。降级为可重试状态：清掉已失效的
            # task_id，交由调用方的 interrupted 分支收口；用户重试时会重新提交
            # Provider（而不是继续轮询一个不存在的任务）。
            logger.warning(
                "Provider 轮询任务已不存在，转为可重试状态：version=%s task=%s",
                version_id,
                task_id,
            )
            self._clear_provider_task_reference(table, version_id, str(job_record["id"]))
            raise ProviderPollTimeoutError(
                "Provider 上游任务已不存在（可能已过期），可点击重试重新生成"
            ) from exc
        except TimeoutError as exc:
            # 轮询超时不代表上游失败：任务可能仍在生成。保留 task_id 由调用方
            # 转入可恢复状态，重试时继续轮询原任务而不会重新提交计费。
            raise ProviderPollTimeoutError(
                "Provider 轮询超时，任务可能仍在生成；"
                "可稍后点击重试继续轮询原任务（不会重复提交计费）"
            ) from exc

    @staticmethod
    def _is_provider_task_missing_error(error: Exception) -> bool:
        """判断轮询异常是否为「上游任务不存在」（404/410/not found）。

        适配器把 HTTP 失败统一包成 ProviderError 并附带
        「Provider 请求失败（HTTP 404）」前缀，因此这里按该文本判定。
        """
        text = str(error).lower()
        return any(marker in text for marker in _PROVIDER_TASK_MISSING_MARKERS)

    def _clear_provider_task_reference(
        self,
        table: Any,
        version_id: str,
        job_id: str,
    ) -> None:
        """清空版本与 Job 上已失效的 provider_task_id，使重试重新提交 Provider。"""
        now = utc_now()
        with self.database.engine.begin() as connection:
            version_result = connection.execute(
                update(table)
                .where(table.c.id == version_id)
                .values(provider_task_id="", updated_at=now)
            )
            job_result = connection.execute(
                update(job)
                .where(
                    job.c.id == job_id,
                    job.c.status.in_(tuple(_ACTIVE_MEDIA_STATUSES)),
                )
                .values(provider_task_id="", updated_at=now)
            )
        if version_result.rowcount != 1:
            logger.warning(
                "清理失效 provider_task_id 未命中媒体版本：version=%s", version_id
            )
        if job_result.rowcount != 1:
            logger.warning("清理失效 provider_task_id 未命中任务：job=%s", job_id)

    def _raise_if_job_cancelled(self, job_id: str) -> None:
        record = self.jobs.repository.get(job_id)
        if record is None or record["status"] == "cancelled":
            raise JobCancelledError("任务已取消")

    def _save_provider_result(
        self,
        job_id: str,
        result: ProviderPollResult,
    ) -> ProviderPollResult:
        payload = result.model_dump(mode="json")
        data: dict[str, Any] = {}
        if result.data.get("local_file"):
            data["local_file"] = result.data["local_file"]
        if result.content_base64:
            encoded = result.content_base64
            if encoded.startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            # 解码前按任务类型预估上限拦截：Base64 约为原始字节的 4/3，
            # 防止恶意/异常 Provider 返回超大 base64 耗尽内存。
            job_type = str(self.jobs.repository.require(job_id).get("job_type") or "")
            is_video = "video" in job_type
            byte_limit = MAX_VIDEO_SIZE if is_video else MAX_IMAGE_SIZE
            if len(encoded) > (byte_limit * 4 // 3) + 1024:
                raise FileServiceError("Provider 返回的 Base64 文件超过大小上限")
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise FileServiceError("Provider 返回的 Base64 文件无效") from exc
            if len(content) > byte_limit:
                raise FileServiceError("Provider 返回的 Base64 文件超过大小上限")
            job_record = self.jobs.repository.require(job_id)
            safe_job_id = re.sub(r"[^A-Za-z0-9_.-]", "_", job_id)
            relative = f"temp/provider-results/{safe_job_id}.bin"
            staged = file_service.write_bytes_atomic(
                job_record["project_id"],
                relative,
                content,
            )
            data["local_file"] = str(staged)
            payload["content_base64"] = ""
        payload["data"] = data
        self.jobs.repository.save_result(job_id, payload)
        return ProviderPollResult.model_validate(payload)

    @staticmethod
    async def _download_provider_result(
        provider: Any,
        result: ProviderPollResult,
        target: Path,
    ) -> None:
        local_file = result.data.get("local_file")
        if local_file:
            await asyncio.to_thread(atomic_copy, local_file, target)
            return
        await provider.download(result, target)

    @staticmethod
    def _delete_staged_provider_result(
        project_id: str,
        result: ProviderPollResult,
    ) -> None:
        local_file = result.data.get("local_file")
        if not local_file:
            return
        try:
            relative = file_service.relative_project_path(project_id, local_file)
            if relative.startswith("temp/provider-results/"):
                file_service.delete_file(project_id, relative)
        except (FileServiceError, OSError):
            return

    @staticmethod
    def _delete_failed_target(project_id: str, target: Path | None) -> None:
        if target is None:
            return
        try:
            if target.is_file():
                relative = file_service.relative_project_path(project_id, target)
                file_service.delete_file(project_id, relative)
        except (FileServiceError, OSError):
            return

    def _fail_media_version_cleanup(
        self,
        *,
        table: Any,
        version_id: str,
        project_id: str,
        working_target: Path | None,
        target: Path | None,
        target_created: bool,
        completed: bool,
        error: str,
    ) -> None:
        """媒体生成失败时的收尾：把版本置为 failed，并清理半成品文件。

        ``completed=True`` 表示版本已经由 _complete_media 落库为 completed：
        此时绝不能删除正式文件（否则 DB 记录 completed + file_path 而磁盘文件
        消失，当前版本会变成坏图/坏视频），也不能把状态改回 failed（条件 UPDATE
        命中不了终态行）。只记录告警，由调用方按失败收口 Job；用户重试时会走
        _claim_media_version_or_replay 的重放路径，不会重复提交 Provider。
        """
        # 中间产物（temp 目录）无论成败都应清理；正式文件只在版本确实标为
        # failed 后才删除。
        self._delete_failed_target(project_id, working_target)
        if completed:
            logger.warning(
                "媒体版本已落库 completed，后续步骤异常，保留正式文件不删除："
                "version=%s error=%s",
                version_id,
                sanitize_error_message(error),
            )
            return
        if not self._set_media_status(table, version_id, "failed", error):
            # 条件 UPDATE 未命中：版本已被其他执行流推进到终态。删除正式文件会
            # 与数据库记录错位，因此只记告警，保留文件交由恢复/人工确认。
            logger.warning(
                "媒体版本失败状态更新未命中（版本已非在途态），保留正式文件：version=%s",
                version_id,
            )
            return
        if target_created:
            self._delete_failed_target(project_id, target)

    @staticmethod
    def _has_saved_result(job_record: dict[str, Any]) -> bool:
        result = job_record.get("result_data") or {}
        return any(
            result.get(key)
            for key in ("result_url", "content_base64", "local_file", "download_url")
        ) or bool(result.get("data", {}).get("local_file"))

    def _set_media_status(
        self,
        table: Any,
        version_id: str,
        status: str,
        error: str = "",
        *,
        provider_task_id: str | None = None,
        from_statuses: set[str] | None = None,
    ) -> bool:
        """把仍在途的媒体版本推进到新状态；返回是否真的命中了行。

        条件 UPDATE 默认只命中 _ACTIVE_MEDIA_STATUSES。命中 0 行说明版本已脱离在途态
        （completed/failed 等终态），调用方必须据此中止，否则会对已完成/已失败的
        版本重复提交 Provider 任务，白花一次生成费用。

        ``from_statuses`` 允许调用方收窄可命中的来源状态（如「提交前抢占」只允许
        从 queued/可恢复态接管），使条件 UPDATE 成为真正的 CAS。
        """
        values: dict[str, Any] = {
            "status": status,
            "error": sanitize_error_message(error),
        }
        if provider_task_id is not None:
            values["provider_task_id"] = provider_task_id
        allowed = _ACTIVE_MEDIA_STATUSES if from_statuses is None else from_statuses
        with self.database.engine.begin() as connection:
            result = connection.execute(
                update(table)
                .where(
                    table.c.id == version_id,
                    table.c.status.in_(tuple(allowed)),
                )
                .values(**values)
            )
            return int(result.rowcount or 0) > 0

    def _claim_media_version(self, table: Any, version_id: str) -> bool:
        """提交 Provider 前抢占媒体版本（真 CAS）。

        只允许从 queued 或明确可重入的恢复态（waiting_provider/downloading）
        接管。running 表示该版本已被某个执行流持有：命中 0 行由调用方按冲突
        处理，避免向 Provider 重复提交（重复计费）。
        """
        return self._set_media_status(
            table,
            version_id,
            "running",
            from_statuses=_CLAIMABLE_MEDIA_STATUSES,
        )

    def _claim_media_version_or_replay(
        self,
        table: Any,
        version_id: str,
        job_record: Mapping[str, Any],
        input_data: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """提交 Provider 前抢占媒体版本；版本已终态时按重放处理，不重复付费提交。

        返回 None 表示抢占成功（版本已推进到 running），调用方继续正常提交流程。
        返回 dict 表示版本早已 completed：直接把既有产物当作本次结果返回，Job 正常
        complete，不触发依赖级联失败。版本停在 failed 等其他终态（或已被其他执行流
        置为 running）时抛 conflict——那是真实异常状态，不能静默当成功，更不能
        重复提交 Provider。
        """
        if self._claim_media_version(table, version_id):
            return None
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(table.c.status, table.c.file_path).where(table.c.id == version_id)
            ).first()
        status = str((row.status if row is not None else "") or "")
        if status != "completed":
            raise conflict(
                f"媒体版本已处于不可重入状态（{status or '记录缺失'}），拒绝重复提交生成任务"
            )
        file_path = str((row.file_path if row is not None else "") or "")
        if not file_path:
            raise conflict("媒体版本标记为已完成但缺少文件路径，请重新生成该版本")
        logger.warning(
            "媒体版本已完成，按幂等重放处理，跳过 Provider 提交：version=%s", version_id
        )
        replayed = {"version_id": version_id, "file_path": file_path}
        # 动态管线的 stage 也要收口，否则 workflow_stage 会永远停在 queued。
        if self._complete_dynamic_media_job(job_record, input_data, replayed):
            self._enqueue_dynamic_dependents(str(job_record["id"]))
        return replayed

    def _complete_media(
        self,
        table: Any,
        version_id: str,
        relative: str,
        *,
        actual_duration_sec: float | None = None,
        job_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        kind: MediaKind = (
            "asset_image"
            if table is asset_image
            else "video"
            if table is video_version
            else "keyframe"
        )
        activation_job = job_record
        if activation_job is not None:
            activation_input = activation_job.get("input_data")
            if not isinstance(activation_input, Mapping):
                activation_input = json_loads(activation_job.get("input_json"), {})
            if not self._is_dynamic_media_input(activation_input):
                activation_job = None
        activated = self._activate_media_version(
            kind,
            version_id,
            source_relative=relative,
            complete=True,
            actual_duration_sec=actual_duration_sec,
            job_record=activation_job,
        )
        if kind == "asset_image":
            ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        return activated
