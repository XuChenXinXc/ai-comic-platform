"""媒体异步任务执行、质检闭环、全链编排与 Provider 结果落地。"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import and_, or_, select, update

from app.config import settings
from app.dynamic_pipeline.visual_anchor import (
    visual_bible_brief,
)
from app.models.tables import (
    asset,
    asset_image,
    chapter,
    job,
    keyframe_version,
    shot,
    shot_audio,
    video_version,
)
from app.prompts import load_prompt
from app.providers.base import ProviderError
from app.providers.text.parameters import text_task_params
from app.schemas import KeyframeQaOutput, ProviderPollResult
from app.services.constants import MAX_IMAGE_SIZE, MAX_VIDEO_SIZE
from app.services.errors import ServiceError, conflict, not_found
from app.services.ffmpeg_utils import run_in_ffmpeg_executor
from app.services.file_service import (
    FileServiceError,
    atomic_copy,
)
from app.services.signature_service import (
    asset_image_signature,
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


class _MediaHandlersMixin:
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
            pending_anchor_resolved = False
            if kind == "asset_image":
                current = self._asset(version["asset_id"])
                project_id = current["project_id"]
                pending_anchor_id = str(
                    input_data.get("pending_family_anchor_asset_id") or ""
                ).strip()
                if pending_anchor_id and not version.get("reference_files_json"):
                    with self.database.engine.begin() as connection:
                        anchor_path = self._family_anchor_image_path(connection, pending_anchor_id)
                        if not anchor_path:
                            raise conflict(
                                f"场景「{current['name']}」依赖的锚点场景图尚未生成完成，"
                                "请先完成锚点场景生图后再试"
                            )
                        updated_refs = [anchor_path]
                        connection.execute(
                            update(asset_image)
                            .where(asset_image.c.id == version_id)
                            .values(reference_files_json=json_dumps(updated_refs))
                        )
                    version["reference_files_json"] = updated_refs
                    pending_anchor_resolved = True
                # 每项只 resolve 一次；参考图绑定存在但文件缺失/失效时不允许静默降级，
                # 与关键帧路径同口径：直接失败，避免提示词参考数量与实际输入不一致。
                reference_items = list(version["reference_files_json"] or [])
                references = []
                missing_references: list[str] = []
                for item in reference_items:
                    resolved_reference = _media_mod().file_service.resolve_project_path(
                        project_id, item
                    )
                    if resolved_reference.is_file():
                        references.append(resolved_reference)
                    else:
                        missing_references.append(str(item))
                if reference_items and missing_references:
                    raise conflict(
                        "素材图参考文件缺失或失效（素材已绑定参考图，但磁盘文件不存在或"
                        "记录无法解析），请先在素材库重新生成或上传图片后重试"
                    )
                target = _media_mod().file_service.asset_image_path(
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
                target = _media_mod().file_service.keyframe_path(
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
            working_target = _media_mod().file_service.resolve_project_path(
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
            if kind == "asset_image" and pending_anchor_resolved:
                current_project = self._project(project_id)
                recomputed_signature = asset_image_signature(
                    self._effective_asset_signature(current, current_project),
                    config["id"],
                    config["model"],
                    params,
                    list(version["reference_files_json"] or []),
                )
                with self.database.engine.begin() as connection:
                    connection.execute(
                        update(asset_image)
                        .where(asset_image.c.id == version_id)
                        .values(input_signature=recomputed_signature)
                    )
                version["input_signature"] = recomputed_signature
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
            _media_mod().file_service.move_file(project_id, working_target, target)
            target_created = True
            relative = _media_mod().file_service.relative_project_path(project_id, target)
            self._raise_if_job_cancelled(job_record["id"])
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
        except _media_mod().ProviderPollTimeoutError as exc:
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
        except _media_mod().JobCancelledError:
            # 用户取消不是生成失败：清理临时参考图后原样穿透，不改媒体状态。
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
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
            if isinstance(exc, _media_mod().MediaDependencyError):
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
        ordered_asset_ids = self._sort_asset_ids_anchor_first(
            project_id, sorted(asset_ids), include_missing_anchors=True
        )
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(asset.c.id, asset.c.name).where(asset.c.id.in_(ordered_asset_ids))
            ).all()
            covered = {
                row.asset_id
                for row in connection.execute(
                    select(asset_image.c.asset_id)
                    .where(
                        asset_image.c.asset_id.in_(ordered_asset_ids),
                        # 在途版本入队时写的是 is_current=False（只有完成激活才置
                        # True），所以在途判定不能叠加 is_current 条件，否则同一素材
                        # 的 queued/running 任务对后续调用不可见，会被重复入队并产生
                        # 重复付费的生图调用（一章内多分镜共用同一素材时尤为明显）。
                        or_(
                            and_(
                                asset_image.c.is_current.is_(True),
                                asset_image.c.status == "completed",
                            ),
                            asset_image.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
                        ),
                    )
                )
            }
        names = {row.id: str(row.name) for row in rows}
        prepared: list[dict[str, Any]] = []
        anchor_job_map: dict[str, str] = {}
        for asset_id in ordered_asset_ids:
            if asset_id in covered:
                continue
            name = names.get(asset_id, asset_id)
            try:
                job_record = self.queue_asset_image(
                    asset_id,
                    {
                        "provider_id": image_provider_id,
                        "params": {},
                        "allow_pending_anchor": True,
                        "anchor_job_map": anchor_job_map,
                    },
                )
                job_id = str(job_record.get("id") or "")
                if job_id:
                    anchor_job_map[asset_id] = job_id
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
            rows = connection.execute(
                select(shot_audio.c.file_path, shot_audio.c.dialogue_line_id)
                .where(
                    shot_audio.c.shot_id == shot_id,
                    shot_audio.c.is_current.is_(True),
                    shot_audio.c.status == "completed",
                )
                .order_by(shot_audio.c.line_order, shot_audio.c.version_no.desc())
            ).all()
        line_rows = [row for row in rows if row.dialogue_line_id is not None]
        selected_rows = line_rows if line_rows else rows
        paths: list[Path] = []
        for row in selected_rows:
            relative = row.file_path
            if not relative:
                continue
            path = _media_mod().file_service.resolve_project_path(project_id, relative)
            if path.is_file() and path.stat().st_size > 0:
                paths.append(path)
                if len(paths) >= 3:
                    break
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
        continuity_job = _media_mod().ShotService(self.database, self.jobs).queue_continuity_check(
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
        shots_service = _media_mod().ShotService(self.database, self.jobs)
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
                video_prompt_job_id: str | None = None
                if not str(item.get("video_prompt") or "").strip():
                    if not str(item.get("video_prompt_override") or "").strip() and not item.get(
                        "director_plan"
                    ):
                        video_prompt_job_id = str(
                            shots_service.queue_prompt(
                                shot_id,
                                "video",
                                {"mode": "source", "params": params},
                            )["id"]
                        )
                        created.append(video_prompt_job_id)
                if not item.get("director_plan"):
                    # 串行衔接：先落库 video_prompt(mode=source) 再执行导演计划，
                    # 消除同镜 revision 并发写冲突与相互覆盖。
                    created.append(
                        str(
                            shots_service.queue_director_plan(
                                shot_id,
                                {
                                    "params": params,
                                    "depends_on": [video_prompt_job_id]
                                    if video_prompt_job_id
                                    else None,
                                },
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
        shots_service = _media_mod().ShotService(self.database, self.jobs)
        keyframe_jobs: list[str] = []
        failures: list[dict[str, Any]] = []
        skipped_keyframes = 0
        prepared_references = 0
        pending_shots: list[dict[str, Any]] = []
        reference_jobs_by_shot: dict[str, list[str]] = {}
        all_reference_jobs: list[str] = []
        associated_asset_ids: set[str] = set()
        for item in shots_service.list(chapter_id):
            shot_id = str(item["id"])
            with self.database.engine.connect() as connection:
                if self._has_current_media(
                    connection, keyframe_version, "shot_id", shot_id
                ):
                    skipped_keyframes += 1
                    continue
            current = self._shot(shot_id)
            pending_shots.append(current)
            associated_asset_ids.update(self._shot_associated_asset_ids(current))
            prepared = self._ensure_asset_images_for_shot(
                current,
                image_provider_id=current_project["default_image_provider_id"],
            )
            prepared_references += len(prepared)
            shot_ref_jobs = [
                str(entry["job_id"]) for entry in prepared if entry.get("job_id")
            ]
            reference_jobs_by_shot[shot_id] = shot_ref_jobs
            for jid in shot_ref_jobs:
                if jid not in all_reference_jobs:
                    all_reference_jobs.append(jid)

        if associated_asset_ids:
            with self.database.engine.connect() as connection:
                img_ids = list(
                    connection.execute(
                        select(asset_image.c.id).where(
                            asset_image.c.asset_id.in_(sorted(associated_asset_ids))
                        )
                    ).scalars()
                )
                asset_filters = [
                    and_(
                        job.c.target_type == "asset",
                        job.c.target_id.in_(sorted(associated_asset_ids)),
                    )
                ]
                if img_ids:
                    asset_filters.append(
                        and_(
                            job.c.target_type == "asset_image",
                            job.c.target_id.in_(img_ids),
                        )
                    )
                active_asset_jobs = [
                    str(jid)
                    for jid in connection.execute(
                        select(job.c.id).where(
                            job.c.id != str(job_record["id"]),
                            job.c.job_type == "generate_asset_image",
                            job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
                            or_(*asset_filters),
                        )
                    ).scalars()
                ]
            for jid in active_asset_jobs:
                if jid not in all_reference_jobs:
                    all_reference_jobs.append(jid)

        # 有素材图仍在生成时先暂停关键帧入队，派发续接任务待素材图完成后再校验并入队关键帧，
        # 避免 queue_keyframe 在素材图未落盘时立即报 409 缺失参考图。
        media_wait_round = int(input_data.get("media_wait_round") or 0)
        if all_reference_jobs and media_wait_round < 3:
            next_media = self.jobs.create(
                project_id=project_id,
                chapter_id=chapter_id,
                job_type="run_shot_pipeline_media",
                target_type="chapter",
                target_id=chapter_id,
                provider_kind="image",
                provider_id=current_project["default_image_provider_id"],
                input_data={
                    "chapter_id": chapter_id,
                    "params": params,
                    "media_wait_round": media_wait_round + 1,
                },
                depends_on=all_reference_jobs,
            )
            return {
                "status": "waiting_references",
                "prepared_references": prepared_references,
                "reference_jobs": all_reference_jobs,
                "next_media_job": next_media["id"],
                "keyframe_jobs": [],
                "skipped_keyframes": skipped_keyframes,
                "failures": [],
            }

        for current in pending_shots:
            shot_id = str(current["id"])
            try:
                keyframe_jobs.append(
                    str(
                        self.queue_keyframe(
                            shot_id,
                            {
                                "auto_prepare_references": False,
                                "depends_on": reference_jobs_by_shot.get(shot_id) or [],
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
        """第三步：关键帧全部完成后批量生成视频（若仍有视觉 QA/重生成活跃任务则先等待）。"""
        input_data = dict(job_record.get("input_data") or {})
        chapter_id = str(input_data["chapter_id"])
        params = input_data.get("params") or {}
        shots_service = _media_mod().ShotService(self.database, self.jobs)
        chapter_shots = shots_service.list(chapter_id)
        shot_ids = [str(item["id"]) for item in chapter_shots]
        pending_qa_jobs: list[str] = []
        if shot_ids:
            with self.database.engine.connect() as connection:
                kf_ids = list(
                    connection.execute(
                        select(keyframe_version.c.id).where(
                            keyframe_version.c.shot_id.in_(shot_ids)
                        )
                    ).scalars()
                )
                target_filters = [
                    and_(job.c.target_type == "shot", job.c.target_id.in_(shot_ids))
                ]
                if kf_ids:
                    target_filters.append(
                        and_(job.c.target_type == "keyframe", job.c.target_id.in_(kf_ids))
                    )
                pending_qa_jobs = [
                    str(jid)
                    for jid in connection.execute(
                        select(job.c.id).where(
                            job.c.id != str(job_record["id"]),
                            job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
                            job.c.job_type.in_(
                                ("generate_keyframe", "check_keyframe_quality")
                            ),
                            or_(*target_filters),
                        )
                    ).scalars()
                ]
        qa_wait_round = int(input_data.get("qa_wait_round") or 0)
        if pending_qa_jobs and qa_wait_round < (_media_mod()._KEYFRAME_QA_MAX_ATTEMPTS * 2 + 1):
            with self.database.engine.connect() as connection:
                ch_row = row_dict(
                    connection.execute(
                        select(chapter.c.project_id).where(chapter.c.id == chapter_id)
                    ).first()
                )
            if ch_row is not None:
                proj = self._project(str(ch_row["project_id"]))
                next_step = self.jobs.create(
                    project_id=str(ch_row["project_id"]),
                    chapter_id=chapter_id,
                    job_type="run_shot_pipeline_videos",
                    target_type="chapter",
                    target_id=chapter_id,
                    provider_kind="video",
                    provider_id=proj["default_video_provider_id"],
                    input_data={
                        "chapter_id": chapter_id,
                        "params": params,
                        "qa_wait_round": qa_wait_round + 1,
                    },
                    depends_on=pending_qa_jobs,
                )
                return {
                    "status": "waiting_for_keyframe_qa",
                    "waiting_jobs": pending_qa_jobs,
                    "video_job": next_step["id"],
                }

        video_jobs: list[str] = []
        failures: list[dict[str, Any]] = []
        skipped_videos = 0
        for item in chapter_shots:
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
    def _keyframe_qa_attempt_count(
        self,
        shot_id: str,
        *,
        prompt_snapshot: str | None = None,
    ) -> int:
        """该分镜（或当前提示词签名下）已完成视觉质检的关键帧版本数。"""
        with self.database.engine.connect() as connection:
            statement = select(
                keyframe_version.c.provenance_json,
                keyframe_version.c.prompt_snapshot,
            ).where(keyframe_version.c.shot_id == shot_id)
            if prompt_snapshot is not None:
                statement = statement.where(
                    keyframe_version.c.prompt_snapshot == prompt_snapshot
                )
            records = connection.execute(statement).all()
        count = 0
        for raw, _snap in records:
            if isinstance(raw, str) and _media_mod()._KEYFRAME_QA_PROVENANCE_KEY in raw:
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
        version = self._get_version("keyframe", version_id)
        prompt_snapshot = str(version.get("prompt_snapshot") or "")
        if (
            self._keyframe_qa_attempt_count(shot_id, prompt_snapshot=prompt_snapshot)
            >= _media_mod()._KEYFRAME_QA_MAX_ATTEMPTS
        ):
            return
        # 仅保留图像重试所需的生图参数于 image_params；避免将 size/seed 等透传给文本质检模型。
        self.jobs.create(
            project_id=project_id,
            job_type="check_keyframe_quality",
            target_type="keyframe",
            target_id=version_id,
            provider_kind="text",
            provider_id=config["id"],
            input_data={
                "shot_id": shot_id,
                "prompt_snapshot": prompt_snapshot,
                "image_params": dict(input_data.get("params") or {}),
                "params": {},
            },
        )
    def _write_keyframe_qa_result(self, version_id: str, qa: dict[str, Any]) -> None:
        """把质检结果写入关键帧版本 provenance（不覆盖既有字段）。"""
        version = self._get_version("keyframe", version_id)
        provenance = json_loads(version.get("provenance_json"), {})
        provenance[_media_mod()._KEYFRAME_QA_PROVENANCE_KEY] = qa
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
        input_data = dict(
            job_record.get("input_data")
            or json_loads(job_record.get("input_json"), {})
            or {}
        )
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
        keyframe_path = _media_mod().file_service.resolve_project_path(
            project_id, version["file_path"]
        )
        if not keyframe_path.is_file():
            return {
                "version_id": version_id,
                "skipped": True,
                "reason": "关键帧文件不存在",
            }
        all_bindings = list(version.get("reference_bindings") or [])
        character_bindings = [
            binding
            for binding in all_bindings
            if binding.get("role") == "character_identity"
        ]
        other_bindings = [
            binding
            for binding in all_bindings
            if binding.get("role") != "character_identity"
        ]
        ref_paths: list[Path] = []
        ref_labels: list[str] = []
        seen_ref_paths: set[Path] = set()
        for group in (character_bindings, other_bindings):
            for path, label in self._binding_reference_items(project_id, group):
                if path.is_file() and path not in seen_ref_paths:
                    seen_ref_paths.add(path)
                    ref_paths.append(path)
                    ref_labels.append(str(label or "参考图").strip())
        image_legend_lines = ["图1：待检关键帧（主检目标）"]
        for idx, label in enumerate(ref_labels, start=2):
            image_legend_lines.append(f"图{idx}：{label}")
        prompt_snapshot = str(version.get("prompt_snapshot") or "")
        user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n"
            f"{visual_bible_brief(current_project)}"
            "图片清单（按输入顺序严格一一对应）：\n"
            + "\n".join(image_legend_lines)
            + f"\n关键帧画面描述：{prompt_snapshot}\n"
            "请严格对照图片清单逐项完成质检。"
        )
        output = await provider.generate_vision_json(
            system_prompt=load_prompt("keyframe_qa"),
            user_prompt=user_prompt,
            images=[keyframe_path, *ref_paths],
            schema=KeyframeQaOutput,
            params=text_task_params(
                KeyframeQaOutput,
                config["params"],
                input_data.get("params") or {},
            ),
        )
        # 确定性门槛：评分须 >= 85 且无角色漂移、无画风违规，与 keyframe_qa.md 口径一致
        effective_passed = (
            bool(output.passed)
            and int(output.score) >= 85
            and not bool(output.face_drift)
            and not bool(output.style_violation)
        )
        qa = {
            "passed": effective_passed,
            "score": int(output.score),
            "face_drift": bool(output.face_drift),
            "style_violation": bool(output.style_violation),
            "issues": list(output.issues),
            "checked_at": utc_now(),
        }
        self._write_keyframe_qa_result(version_id, qa)
        # 防劣化覆盖：若历史版本已有更高质检评分，保留最高分版本作为当前版本
        if not effective_passed:
            all_versions = self.list_keyframes(str(shot_record["id"]))
            best_version = version
            best_score = int(output.score)
            for candidate in all_versions:
                if candidate["status"] != "completed" or not candidate.get("file_path"):
                    continue
                cand_qa = json_loads(candidate.get("provenance_json"), {}).get(
                    _media_mod()._KEYFRAME_QA_PROVENANCE_KEY
                )
                if isinstance(cand_qa, dict) and isinstance(cand_qa.get("score"), int):
                    if cand_qa["score"] > best_score:
                        best_score = cand_qa["score"]
                        best_version = candidate
            if best_version["id"] != version_id and not best_version.get("is_current"):
                self.set_current("keyframe", str(best_version["id"]))
        result: dict[str, Any] = {"version_id": version_id, "qa": qa}
        if (
            not effective_passed
            and self._keyframe_qa_attempt_count(
                str(shot_record["id"]), prompt_snapshot=prompt_snapshot
            )
            < _media_mod()._KEYFRAME_QA_MAX_ATTEMPTS
        ):
            retry_image_params = dict(
                input_data.get("image_params") or input_data.get("params") or {}
            )
            retry = self.queue_keyframe(
                str(shot_record["id"]),
                {
                    "provider_id": str(version["provider_id"] or "")
                    or current_project["default_image_provider_id"],
                    "params": {
                        **retry_image_params,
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
            keyframe_path = _media_mod().file_service.resolve_project_path(
                project_id, keyframe["file_path"]
            )
            if not keyframe_path.is_file() or keyframe_path.stat().st_size <= 0:
                raise conflict("视频依赖的当前关键帧文件不存在或为空")
            provider, config = self.providers.resolve(
                kind="video",
                provider_id=version["provider_id"],
            )
            params = {**config["params"], **input_data.get("params", {})}
            chapter_no, chapter_title = self._chapter_folder_info(current.get("chapter_id"))
            target = _media_mod().file_service.video_path(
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
            working_target = _media_mod().file_service.resolve_project_path(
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
            _media_mod().file_service.move_file(project_id, working_target, target)
            target_created = True
            relative = _media_mod().file_service.relative_project_path(project_id, target)
            self._raise_if_job_cancelled(job_record["id"])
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
                current_video = _media_mod().file_service.resolve_project_path(
                    project_id,
                    completed["file_path"],
                )
                end_frame_target = current_video.with_name(
                    f"{current_video.stem}-{self._safe_storage_token(version_id)}-end.jpg"
                )
                end_frame_working = _media_mod().file_service.resolve_project_path(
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
                _media_mod().file_service.move_file(project_id, end_frame_working, end_frame_target)
                end_frame_relative = _media_mod().file_service.relative_project_path(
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
        except _media_mod().ProviderPollTimeoutError as exc:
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
        except _media_mod().JobCancelledError:
            # 用户取消不是生成失败：清理临时参考图后原样穿透，不改媒体状态。
            self._cleanup_dynamic_reference_files(project_id, temporary_references)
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
            if isinstance(exc, _media_mod().MediaDependencyError):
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
        except _media_mod().JobCancelledError:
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
            raise _media_mod().ProviderPollTimeoutError(
                "Provider 上游任务已不存在（可能已过期），可点击重试重新生成"
            ) from exc
        except TimeoutError as exc:
            # 轮询超时不代表上游失败：任务可能仍在生成。保留 task_id 由调用方
            # 转入可恢复状态，重试时继续轮询原任务而不会重新提交计费。
            raise _media_mod().ProviderPollTimeoutError(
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
        return any(marker in text for marker in _media_mod()._PROVIDER_TASK_MISSING_MARKERS)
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
                .values(provider_task_id="")
            )
            job_result = connection.execute(
                update(job)
                .where(
                    job.c.id == job_id,
                    job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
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
            raise _media_mod().JobCancelledError("任务已取消")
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
            staged = _media_mod().file_service.write_bytes_atomic(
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
            relative = _media_mod().file_service.relative_project_path(project_id, local_file)
            if relative.startswith("temp/provider-results/"):
                _media_mod().file_service.delete_file(project_id, relative)
        except (FileServiceError, OSError):
            return
    @staticmethod
    def _delete_failed_target(project_id: str, target: Path | None) -> None:
        if target is None:
            return
        try:
            if target.is_file():
                relative = _media_mod().file_service.relative_project_path(project_id, target)
                _media_mod().file_service.delete_file(project_id, relative)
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
        allowed = _media_mod()._ACTIVE_MEDIA_STATUSES if from_statuses is None else from_statuses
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
            from_statuses=_media_mod()._CLAIMABLE_MEDIA_STATUSES,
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
        kind: _media_mod().MediaKind = (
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
            _media_mod().ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        return activated
