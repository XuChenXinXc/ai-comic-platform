"""媒体参考图解析、场景族锚点、模型参数与输入签名计算。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select, update

from app.config import settings
from app.dynamic_pipeline.visual_anchor import (
    compile_visual_bible,
    parse_visual_bible,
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
    video_version,
    workflow_run,
    workflow_stage,
)
from app.services.errors import ServiceError, conflict, not_found
from app.services.file_service import (
    FileServiceError,
    download_url_atomic,
    project_media_url,
)
from app.services.prompt_service import (
    VISUAL_PROMPT_TEMPLATE_VERSION,
    effective_video_duration,
    resolve_asset_negative_prompt,
    resolve_video_description,
    resolve_visual_aspect_ratio,
    shot_template_context,
)
from app.services.signature_service import (
    asset_image_signature,
    calculate_signature,
    keyframe_signature,
    video_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    row_dict,
    sanitize_error_message,
    utc_now,
)

logger = logging.getLogger(__name__)


def _media_mod() -> Any:
    from app.services import media_service as _mod

    return _mod


class _MediaReferencesMixin:
    @staticmethod
    def _is_gpt_image_2_model(model: str) -> bool:
        """是否为 gpt-image-2 系（含渠道衍生名，如 gpt-image-2.5-sunburst）。

        刻意不使用宽泛的 "gpt-image" 前缀：官方 gpt-image-1 / gpt-image-1-mini
        走的是通用响应格式，套用 gpt-image-2 的 size/协议适配会产生错误请求。
        """
        normalized = model.strip().lower()
        return any(
            normalized.startswith(prefix) for prefix in _media_mod()._GPT_IMAGE_2_MODEL_PREFIXES
        )
    @staticmethod
    def _image_generation_params(
        model: str,
        target_type: str,
        params: dict[str, Any],
        *,
        provider_config: dict[str, Any] | None = None,
        aspect_ratio: str = "",
    ) -> dict[str, Any]:
        result = dict(params)
        # gpt-image-2 系列（含渠道衍生名如 gpt-image-2.5-sunburst）共用尺寸档位适配，
        # 与 http_image 适配器的 _is_gpt_image_model 判定保持一致。
        if _media_mod().MediaService._is_gpt_image_2_model(model):
            normalized_ratio = str(aspect_ratio or "").strip()
            if target_type in {"scene", "keyframe"} and normalized_ratio:
                size = _media_mod()._GPT_IMAGE_2_ASPECT_SIZES.get(
                    normalized_ratio,
                    _media_mod()._GPT_IMAGE_2_SIZES.get(target_type),
                )
            else:
                size = _media_mod()._GPT_IMAGE_2_SIZES.get(target_type)
            if size:
                result["size"] = (
                    size
                    if (
                        _media_mod().MediaService._provider_supports_gpt_image_2_2k(provider_config)
                        or target_type == "keyframe"
                    )
                    else (
                        "1024x1536"
                        if normalized_ratio in {"9:16", "2:3", "3:4"}
                        and target_type == "scene"
                        else "1536x1024"
                    )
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
        if _media_mod().MediaService._provider_uses_apib(provider_config):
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
    def _effective_video_duration(
        model: str,
        duration_sec: float,
        *,
        provider_params: dict[str, Any] | None = None,
    ) -> float | int:
        return effective_video_duration(
            model, duration_sec, provider_params=provider_params
        )
    @staticmethod
    def _has_visual_value(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            return any(_media_mod().MediaService._has_visual_value(item) for item in value.values())
        if isinstance(value, list):
            return any(_media_mod().MediaService._has_visual_value(item) for item in value)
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
            for field_name in _media_mod()._ASSET_VISUAL_PROFILE_FIELDS.get(
                current["asset_type"], ()
            )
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
        raw_director_plan = json_loads(record.get("director_plan_json") or "{}", {})
        if not isinstance(raw_director_plan, dict):
            logger.warning(
                "分镜 %s director_plan_json 非对象结构，已回落空字典",
                shot_id,
            )
            raw_director_plan = {}
        record["director_plan"] = raw_director_plan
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
            path = _media_mod().file_service.resolve_project_path(project_id, relative_path)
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
            return _media_mod().MediaService._readable_project_file(project_id, value)
        try:
            root = _media_mod().file_service.project_path(project_id).resolve()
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
        try:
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
                        _media_mod().file_service.resolve_project_path(project_id, relative),
                        timeout=120,
                    )
                except (FileServiceError, OSError) as exc:
                    raise conflict(f"动态参考图 URL 下载失败：{value}") from exc
                if not target.is_file() or target.stat().st_size <= 0:
                    raise conflict(f"动态参考图 URL 下载后为空：{value}")
                paths.append(target)
                temporary.append(relative)
        except Exception:
            self._cleanup_dynamic_reference_files(project_id, temporary)
            raise
        return paths, temporary
    @staticmethod
    def _cleanup_dynamic_reference_files(project_id: str, paths: list[str]) -> None:
        for relative in paths:
            try:
                _media_mod().file_service.delete_file(project_id, relative)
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
        current_job_id = str(job_record.get("id") or "").strip()
        async with asyncio.timeout(120):
            while True:
                if current_job_id:
                    self._raise_if_job_cancelled(current_job_id)
                pending = False
                for dependency_id in dependencies:
                    dependency = self.jobs.repository.get(dependency_id)
                    if dependency is None:
                        raise _media_mod().MediaDependencyError(
                            f"媒体任务依赖不存在：{dependency_id}"
                        )
                    status = str(dependency.get("status") or "")
                    if status == "completed":
                        continue
                    if status in _media_mod()._TERMINAL_JOB_STATUSES:
                        raise _media_mod().MediaDependencyError(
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
                    or current_job.get("status") not in _media_mod()._ACTIVE_MEDIA_STATUSES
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
                        job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES | {"queued"})),
                    )
                    .order_by(job.c.created_at.desc())
                    .limit(_media_mod()._DYNAMIC_DEPENDENT_QUERY_LIMIT)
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
                        job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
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
        if str(current_job.status or "") not in _media_mod()._ACTIVE_MEDIA_STATUSES:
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
            str(run.status) in _media_mod()._DYNAMIC_PROTECTED_STATUSES
            or str(stage.status) in _media_mod()._DYNAMIC_PROTECTED_STATUSES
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
                path = _media_mod().file_service.resolve_project_path(project_id, relative)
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
            raw_query = parse_qs(urlsplit(url).query)
            query = {key.lower(): values for key, values in raw_query.items()}
            now_epoch = int(time.time())
            # 支持 AWS/OSS SigV4 签名 URL（X-Amz-Date + X-Amz-Expires）
            amz_date = query.get("x-amz-date", [])
            amz_expires = query.get("x-amz-expires", [])
            if amz_date and amz_expires:
                try:
                    signed_at = datetime.strptime(
                        str(amz_date[0]).strip(), "%Y%m%dT%H%M%SZ"
                    ).replace(tzinfo=UTC)
                    ttl = int(str(amz_expires[0]).strip())
                    if int(signed_at.timestamp()) + ttl <= now_epoch:
                        return False
                except (TypeError, ValueError):
                    pass
            expires = query.get("expires", [])
            if not expires:
                return True
            expires_value = str(expires[0]).strip()
            expires_epoch = 0
            try:
                expires_epoch = int(expires_value)
            except ValueError:
                # 支持 HTTP-date（如 "Wed, 21 Oct 2026 07:28:00 GMT"）：
                # 解析失败时按「无过期时间」处理，避免误判 URL 不可用。
                try:
                    parsed = parsedate_to_datetime(expires_value)
                    if parsed is not None:
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=UTC)
                        expires_epoch = int(parsed.timestamp())
                except (TypeError, ValueError):
                    expires_epoch = 0
            if expires_epoch and expires_epoch <= now_epoch:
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
                    _media_mod().file_service.resolve_project_path(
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
                    _media_mod().file_service.resolve_project_path(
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
                return _media_mod().ShotService(self.database, self.jobs).update(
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
        with self.database.engine.connect() as connection:
            scene_info = _media_mod().ShotService._scene_profile(connection, current)
            if asset_ids:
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
            current,
            names,
            prev_end_state,
            character_costumes=character_costumes,
            scene_info=scene_info,
        )
    @staticmethod
    def _decode_version(record: dict[str, Any], project_id: str) -> dict[str, Any]:
        result = dict(record)
        result["is_current"] = bool(result["is_current"])
        if result.get("error") != _media_mod()._DELETED_MEDIA_ERROR:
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
    ) -> _media_mod()._MediaSignaturePrefetch:
        """一次性预取列表签名所需的共享数据（项目、Job 输入、Provider 参数）。"""
        prefetch = _media_mod()._MediaSignaturePrefetch(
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
        prefetch: _media_mod()._MediaSignaturePrefetch | None = None,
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
                if (
                    supports_multiple_input_images
                    and current.get("transition_from_prev") == "continuous"
                ):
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
        prompt_override = str(current.get("prompt_override") or "").strip()
        if project_record.get("is_free_create"):
            # 自由制作直发原始 prompt/override，不套用模板、画风与 visual_bible。
            free_values: list[Any] = [
                "free_create",
                current["asset_type"],
                current["name"],
                str(current.get("prompt") or "").strip(),
            ]
            if prompt_override:
                free_values.append(prompt_override)
            return calculate_signature(*free_values)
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
    def _find_family_anchor_row(
        self,
        connection: Any,
        current: Mapping[str, Any],
    ) -> tuple[str, Any] | None:
        """查询当前场景所属场景族及其锚点行；非族成员或锚点自身返回 None。"""
        if current.get("asset_type") != "scene":
            return None
        profile = current.get("profile") or {}
        family = str(profile.get("scene_family") or "").strip()
        if not family or profile.get("family_anchor"):
            return None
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
                return family, row
        return family, None
    @staticmethod
    def _active_asset_image_job_id(connection: Any, asset_id: str) -> str | None:
        """查询素材当前在途的素材图生成任务 ID（若无返回 None）。"""
        row = connection.execute(
            select(job.c.id)
            .join(asset_image, asset_image.c.id == job.c.target_id)
            .where(
                job.c.job_type == "generate_asset_image",
                job.c.target_type == "asset_image",
                asset_image.c.asset_id == asset_id,
                job.c.status.notin_(tuple(_media_mod()._TERMINAL_JOB_STATUSES)),
                asset_image.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
            )
            .order_by(job.c.created_at.desc())
            .limit(1)
        ).first()
        return str(row.id) if row is not None else None
    def _sort_asset_ids_anchor_first(
        self,
        project_id: str,
        asset_ids: Iterable[str],
        *,
        include_missing_anchors: bool = False,
    ) -> list[str]:
        """将同批素材按「非成员 / 场景族锚点优先、族成员靠后」稳定重排。

        include_missing_anchors=True 时，若集合含族成员且其同族锚点尚未产出当前图，
        一并补入缺失的锚点资产 ID，确保自动备图场景也能一次排齐依赖链。
        """
        ordered_ids = list(dict.fromkeys(str(item) for item in asset_ids if item))
        if not ordered_ids:
            return []
        with self.database.engine.connect() as connection:
            scene_rows = connection.execute(
                select(asset.c.id, asset.c.profile_json).where(
                    asset.c.project_id == project_id,
                    asset.c.asset_type == "scene",
                )
            ).all()
            anchor_by_family: dict[str, str] = {}
            member_family_by_id: dict[str, str] = {}
            for row in scene_rows:
                profile = json_loads(row.profile_json, {})
                family = str(profile.get("scene_family") or "").strip()
                if not family:
                    continue
                if profile.get("family_anchor"):
                    anchor_by_family.setdefault(family, str(row.id))
                else:
                    member_family_by_id[str(row.id)] = family
            if include_missing_anchors:
                existing = set(ordered_ids)
                for aid in list(ordered_ids):
                    family = member_family_by_id.get(aid)
                    anchor_id = anchor_by_family.get(family or "") if family else None
                    if (
                        anchor_id
                        and anchor_id not in existing
                        and not self._family_anchor_image_path(connection, anchor_id)
                    ):
                        ordered_ids.append(anchor_id)
                        existing.add(anchor_id)
        return sorted(ordered_ids, key=lambda aid: 1 if aid in member_family_by_id else 0)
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
        located = self._find_family_anchor_row(connection, current)
        if located is None:
            return None
        family, anchor_row = located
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
        located = self._find_family_anchor_row(connection, current)
        if located is None:
            return None
        _, anchor_row = located
        if anchor_row is None:
            return ""
        return self._family_anchor_image_path(connection, str(anchor_row.id)) or ""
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
