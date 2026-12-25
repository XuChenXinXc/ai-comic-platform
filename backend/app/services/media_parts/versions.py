"""媒体文件上传校验、当前版本切换、删除保护与打包导出。"""

from __future__ import annotations

import io
import logging
import os
import time
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError
from sqlalchemy import exists, select, update

from app.config import settings
from app.models.tables import (
    asset,
    asset_image,
    chapter,
    job,
    keyframe_version,
    shot,
    video_version,
    workflow_run,
    workflow_stage,
)
from app.services.constants import MAX_IMAGE_SIZE, MAX_VIDEO_SIZE
from app.services.errors import bad_request, conflict, not_found
from app.services.file_service import (
    FileServiceError,
)
from app.services.signature_service import (
    asset_image_signature,
    keyframe_signature,
    video_signature,
)
from app.services.utils import (
    json_loads,
    new_id,
    row_dict,
    utc_now,
)

logger = logging.getLogger(__name__)


def _media_mod() -> Any:
    from app.services import media_service as _mod

    return _mod


class _MediaVersionsMixin:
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
            probe = _media_mod().subprocess.run(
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
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except (FileNotFoundError, _media_mod().subprocess.TimeoutExpired) as exc:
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
        """从视频中提取真正的最后一帧（短于 1 秒片段自动回退从头解码至末尾）。"""
        def _run_extract(seek_args: list[str]) -> Any:
            return _media_mod().subprocess.run(
                [
                    settings.ffmpeg_path,
                    *seek_args,
                    "-i",
                    str(video_path),
                    "-update",
                    "1",
                    "-q:v",
                    "1",
                    "-y",
                    str(output_path),
                ],
                check=False,
                capture_output=True,
                timeout=30,
            )

        try:
            result = _run_extract(["-sseof", "-1"])
            if (
                result.returncode != 0
                or not output_path.is_file()
                or output_path.stat().st_size <= 0
            ):
                result = _run_extract([])
            if (
                result.returncode != 0
                or not output_path.is_file()
                or output_path.stat().st_size <= 0
            ):
                raise FileServiceError(
                    f"FFmpeg 提取最后一帧失败: {result.stderr.decode('utf-8', errors='ignore')}"
                )
        except (FileNotFoundError, _media_mod().subprocess.TimeoutExpired) as exc:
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
        target = _media_mod().file_service.asset_image_path(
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
        target = _media_mod().file_service.keyframe_path(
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
        target = _media_mod().file_service.video_path(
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
        kind: _media_mod().MediaKind,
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
            return parent["project_id"], _media_mod().file_service.asset_image_path(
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
        files = _media_mod().file_service
        path_builder = files.keyframe_path if kind == "keyframe" else files.video_path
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
                _media_mod().file_service.move_file(project_id, target, source)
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
        if current_job.get("status") not in _media_mod()._ACTIVE_MEDIA_STATUSES:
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
            str(run.get("status")) in _media_mod()._DYNAMIC_PROTECTED_STATUSES
            or str(stage.get("status")) in _media_mod()._DYNAMIC_PROTECTED_STATUSES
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
        kind: _media_mod().MediaKind,
        version_id: str,
        *,
        source_relative: str | None = None,
        complete: bool = False,
        actual_duration_sec: float | None = None,
        job_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        table, parent_column = _media_mod()._MEDIA_TABLES[kind]
        with _media_mod()._MEDIA_VERSION_FILE_LOCK:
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
            source = _media_mod().file_service.resolve_project_path(project_id, record["file_path"])
            moves: list[tuple[Path, Path]] = []
            old_history_relative: str | None = None
            try:
                if old_current and old_current.get("file_path"):
                    _, old_history_target = self._media_version_storage_path(
                        kind,
                        old_current,
                        current=False,
                    )
                    old_source = _media_mod().file_service.resolve_project_path(
                        project_id,
                        old_current["file_path"],
                    )
                    if old_source != old_history_target:
                        _media_mod().file_service.move_file(
                            project_id, old_source, old_history_target
                        )
                        moves.append((old_source, old_history_target))
                    old_history_relative = _media_mod().file_service.relative_project_path(
                        project_id,
                        old_history_target,
                    )
                if source != current_target:
                    _media_mod().file_service.move_file(project_id, source, current_target)
                    moves.append((source, current_target))
                if job_record is not None:
                    input_data = job_record.get("input_data")
                    if not isinstance(input_data, Mapping):
                        input_data = json_loads(job_record.get("input_json"), {})
                    self._validate_dynamic_media_state(job_record, input_data, record)
                current_relative = _media_mod().file_service.relative_project_path(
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
                        table.c.error != _media_mod()._DELETED_MEDIA_ERROR,
                    )
                    if complete:
                        target_update = target_update.where(
                            table.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES))
                        )
                    else:
                        target_update = target_update.where(table.c.status == "completed")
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
                                job.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
                                job.c.input_signature == activation_job.get("input_signature"),
                                workflow_stage.c.id == activation_guard["stage_id"],
                                workflow_stage.c.workflow_run_id == activation_guard["run_id"],
                                workflow_stage.c.attempt == activation_guard["stage_attempt"],
                                workflow_stage.c.input_signature
                                == activation_guard["stage_signature"],
                                workflow_stage.c.status.not_in(
                                    tuple(_media_mod()._DYNAMIC_PROTECTED_STATUSES)
                                ),
                                workflow_run.c.id == activation_guard["run_id"],
                                workflow_run.c.revision == activation_guard["run_revision"],
                                workflow_run.c.status.not_in(
                                    tuple(_media_mod()._DYNAMIC_PROTECTED_STATUSES)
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
                            table.c.status.in_(tuple(_media_mod()._ACTIVE_MEDIA_STATUSES)),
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
        kind: _media_mod().MediaKind,
        version_id: str,
    ) -> dict[str, Any]:
        table, _ = _media_mod()._MEDIA_TABLES[kind]
        with _media_mod()._MEDIA_VERSION_FILE_LOCK:
            with self.database.engine.connect() as connection:
                record = row_dict(
                    connection.execute(select(table).where(table.c.id == version_id)).first()
                )
            if record is None or record["error"] == _media_mod()._DELETED_MEDIA_ERROR:
                raise not_found("媒体版本")
            if not record["is_current"]:
                return self._get_version(kind, version_id)
            project_id, history_target = self._media_version_storage_path(
                kind,
                record,
                current=False,
            )
            source = _media_mod().file_service.resolve_project_path(project_id, record["file_path"])
            moved = source != history_target
            try:
                if moved:
                    _media_mod().file_service.move_file(project_id, source, history_target)
                history_relative = _media_mod().file_service.relative_project_path(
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
                        _media_mod().file_service.move_file(project_id, history_target, source)
                    except FileServiceError as rollback_exc:
                        raise FileServiceError(
                            f"取消当前版本失败，且回滚失败：{rollback_exc}"
                        ) from exc
                raise
        return self._get_version(kind, version_id)
    def _finish_upload(
        self,
        *,
        kind: _media_mod().MediaKind,
        version_id: str,
        project_id: str,
        target: Path,
        data: bytes,
    ) -> dict[str, Any]:
        table, _ = _media_mod()._MEDIA_TABLES[kind]
        relative = _media_mod().file_service.relative_project_path(project_id, target)
        working_target = _media_mod().file_service.resolve_project_path(
            project_id,
            Path("temp")
            / "media-results"
            / f"{self._safe_storage_token(version_id)}{target.suffix}",
        )
        working_relative = _media_mod().file_service.relative_project_path(
            project_id, working_target
        )
        target_created = False
        try:
            _media_mod().file_service.write_bytes_atomic(project_id, working_relative, data)
            _media_mod().file_service.move_file(project_id, working_target, target)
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
            _media_mod().ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        if kind == "video":
            # 手动上传的视频同样提取末帧，保证下一镜可引用
            end_frame_working: Path | None = None
            try:
                current_video = _media_mod().file_service.resolve_project_path(
                    project_id,
                    activated["file_path"],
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
                self._extract_last_frame(current_video, end_frame_working)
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
                    "上传视频提取末帧失败，下一镜将不引用该帧：version=%s error=%s",
                    version_id,
                    frame_exc,
                )
        return activated
    def _get_version(self, kind: _media_mod().MediaKind, version_id: str) -> dict[str, Any]:
        table, parent_column = _media_mod()._MEDIA_TABLES[kind]
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(table).where(table.c.id == version_id)).first()
            )
            if record is None or record["error"] == _media_mod()._DELETED_MEDIA_ERROR:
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
    def set_current(self, kind: _media_mod().MediaKind, version_id: str) -> dict[str, Any]:
        table, _ = _media_mod()._MEDIA_TABLES[kind]
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(table).where(table.c.id == version_id)).first()
            )
            if record is None or record["error"] == _media_mod()._DELETED_MEDIA_ERROR:
                raise not_found("媒体版本")
            if record["status"] != "completed" or not record.get("file_path"):
                raise conflict("只有已完成且文件存在的版本可以设为当前版本")
        activated = self._activate_media_version(kind, version_id)
        if kind == "asset_image":
            _media_mod().ShotService(self.database, self.jobs).sync_asset_image_binding(
                activated["asset_id"],
                version_id,
            )
        return activated
    def unset_current(self, kind: _media_mod().MediaKind, version_id: str) -> dict[str, Any]:
        return self._deactivate_media_version(kind, version_id)
    def delete_version(self, kind: _media_mod().MediaKind, version_id: str) -> None:
        table, parent_column = _media_mod()._MEDIA_TABLES[kind]
        # 与 _activate/_deactivate_media_version 共用同一把锁并做乐观条件更新，
        # 避免与「设置当前版本/任务完成激活」并发时把刚激活的 current 版本删掉。
        with _media_mod()._MEDIA_VERSION_FILE_LOCK:
            with self.database.engine.begin() as connection:
                record = row_dict(
                    connection.execute(select(table).where(table.c.id == version_id)).first()
                )
                if record is None or record["error"] == _media_mod()._DELETED_MEDIA_ERROR:
                    raise not_found("媒体版本")
                if record["is_current"]:
                    raise conflict("当前媒体版本不能直接删除，请先切换其他版本")
                if record["status"] in _media_mod()._ACTIVE_MEDIA_STATUSES:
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
                    "error": _media_mod()._DELETED_MEDIA_ERROR,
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
                        table.c.status.not_in(_media_mod()._ACTIVE_MEDIA_STATUSES),
                    )
                    .values(**values)
                )
                if result.rowcount != 1:
                    raise conflict("媒体版本状态已变化，请刷新后重试")
                other_end_frame_ref = False
                if kind == "video" and record.get("end_frame_path"):
                    other_end_frame_ref = bool(
                        connection.execute(
                            select(video_version.c.id).where(
                                video_version.c.id != version_id,
                                video_version.c.end_frame_path == record["end_frame_path"],
                                video_version.c.error != _media_mod()._DELETED_MEDIA_ERROR,
                            )
                        ).first()
                    )
        if project_id and record.get("file_path"):
            try:
                _media_mod().file_service.delete_file(project_id, record["file_path"])
            except Exception:
                logger.warning("删除已停用版本文件失败（不影响状态）：%s", record["file_path"])
        if (
            kind == "video"
            and project_id
            and record.get("end_frame_path")
            and not other_end_frame_ref
        ):
            try:
                _media_mod().file_service.delete_file(project_id, record["end_frame_path"])
            except Exception:
                logger.warning(
                    "删除已停用视频末帧文件失败（不影响状态）：%s", record["end_frame_path"]
                )
    @staticmethod
    def _ensure_keyframe_not_referenced(connection: Any, keyframe_id: str) -> None:
        video_rows = connection.execute(
            select(video_version.c.id, video_version.c.status).where(
                video_version.c.keyframe_version_id == keyframe_id,
                video_version.c.error != _media_mod()._DELETED_MEDIA_ERROR,
            )
        ).all()
        if any(row.status in _media_mod()._ACTIVE_MEDIA_STATUSES for row in video_rows):
            raise conflict("关键帧仍被生成中的视频引用，不能删除")

        video_ids = {row.id for row in video_rows}
        if video_ids:
            active_video_job = connection.execute(
                select(job.c.id)
                .where(
                    job.c.target_type == "video",
                    job.c.target_id.in_(video_ids),
                    job.c.status.in_(_media_mod()._ACTIVE_MEDIA_STATUSES),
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
        path = _media_mod().file_service.resolve_project_path(
            current["project_id"], record["file_path"]
        )
        if not path.is_file():
            raise not_found("视频文件")
        return path
    def export_current_videos(self, project_id: str) -> Path:
        self._project(project_id)
        with self.database.engine.connect() as connection:
            records = connection.execute(
                select(
                    video_version.c.file_path,
                    chapter.c.chapter_no,
                    shot.c.shot_no,
                    shot.c.id.label("shot_id"),
                )
                .join(shot, shot.c.id == video_version.c.shot_id)
                .join(chapter, chapter.c.id == shot.c.chapter_id)
                .where(
                    shot.c.project_id == project_id,
                    video_version.c.is_current.is_(True),
                    video_version.c.status == "completed",
                )
                .order_by(chapter.c.chapter_no, shot.c.shot_order)
            ).all()
        if not records:
            raise conflict("当前项目没有可导出的当前视频")
        # 流式写出 zip：直接写临时文件而非整体驻留内存 BytesIO，
        # 避免多视频（单个最大 100MB）导出时 OOM；追加唯一导出后缀防止并发导出相互覆盖。
        relative = f"export/current-videos-{utc_now().replace(':', '-')}-{new_id('exp')}.zip"
        target = _media_mod().file_service.resolve_project_path(project_id, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_zip = target.with_name(f"{target.stem}.part")
        wrote_any = False
        try:
            with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for record in records:
                    path = _media_mod().file_service.resolve_project_path(
                        project_id, record.file_path
                    )
                    if path.is_file():
                        archive.write(
                            path,
                            arcname=(
                                f"ch{int(record.chapter_no):02d}_"
                                f"{record.shot_no:03d}_{record.shot_id}{path.suffix.lower()}"
                            ),
                        )
                        wrote_any = True
            if not wrote_any:
                raise conflict("当前视频文件均不存在，无法导出")
            os.replace(temp_zip, target)
        finally:
            temp_zip.unlink(missing_ok=True)
        # 仅清理超过 1 小时的历史遗留 zip，避免误删仍在并发传输中的导出文件；
        # 当前响应文件自身会在 BackgroundTask 中流式完成后删除。
        stale_cutoff = time.time() - 3600
        try:
            for stale in target.parent.glob("current-videos-*.zip"):
                if stale != target and stale.stat().st_mtime < stale_cutoff:
                    stale.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理历史导出 zip 失败：%s", exc)
        return target
