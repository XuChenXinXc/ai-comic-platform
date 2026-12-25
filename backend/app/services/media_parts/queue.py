"""媒体版本列表与素材图、关键帧、分镜视频入队调度。"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import delete, func, insert, or_, select
from sqlalchemy.exc import IntegrityError

from app.dynamic_pipeline.visual_anchor import (
    compile_visual_bible,
    merge_visual_bible_negative,
    parse_visual_bible,
)
from app.models.tables import (
    asset,
    asset_image,
    job,
    keyframe_version,
    shot,
    video_version,
)
from app.services.director_plan import (
    director_bundle_from_llm,
    validate_shot_consistency,
)
from app.services.errors import bad_request, conflict
from app.services.natural_video_prompt import (
    parse_reference_anchors,
    validate_prompt_references,
)
from app.services.prompt_service import (
    compile_asset_prompt,
    compile_keyframe_prompt,
    compile_video_prompt,
    join_non_empty,
    resolve_asset_negative_prompt,
)
from app.services.setting_service import get_camera_policy
from app.services.signature_service import (
    asset_image_signature,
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


def _media_mod() -> Any:
    from app.services import media_service as _mod

    return _mod


class _MediaQueueMixin:
    def list_asset_images(
        self,
        asset_id: str,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        effective_limit = (
            _media_mod()._MEDIA_VERSION_LIST_LIMIT if limit is None else limit
        )
        current = self._asset(asset_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(asset_image)
                .where(
                    asset_image.c.asset_id == asset_id,
                    asset_image.c.error != _media_mod()._DELETED_MEDIA_ERROR,
                )
                .order_by(asset_image.c.version_no.desc())
            )
            if effective_limit > 0:
                statement = statement.limit(effective_limit)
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
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        effective_limit = (
            _media_mod()._MEDIA_VERSION_LIST_LIMIT if limit is None else limit
        )
        current = self._shot(shot_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(keyframe_version)
                .where(
                    keyframe_version.c.shot_id == shot_id,
                    keyframe_version.c.error != _media_mod()._DELETED_MEDIA_ERROR,
                )
                .order_by(keyframe_version.c.version_no.desc())
            )
            if effective_limit > 0:
                statement = statement.limit(effective_limit)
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
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        effective_limit = (
            _media_mod()._MEDIA_VERSION_LIST_LIMIT if limit is None else limit
        )
        current = self._shot(shot_id)
        with self.database.engine.connect() as connection:
            statement = (
                select(video_version)
                .where(
                    video_version.c.shot_id == shot_id,
                    video_version.c.error != _media_mod()._DELETED_MEDIA_ERROR,
                )
                .order_by(video_version.c.version_no.desc())
            )
            if effective_limit > 0:
                statement = statement.limit(effective_limit)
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
            aspect_ratio=str(current_project.get("aspect_ratio") or ""),
        )
        params = {**config["params"], **request_params}
        references: list[str] = []
        style_spec = compile_visual_bible(
            current_project["style_prompt"], parse_visual_bible(current_project)
        )
        negative_prompt = merge_visual_bible_negative(
            resolve_asset_negative_prompt(
                current["asset_type"],
                current["negative_prompt"],
                style_spec,
            ),
            style_spec,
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
        if not prompt.strip():
            raise bad_request("素材提示词不能为空，请先补充视觉描述或覆盖提示词")
        # 场景族一致性：族成员（非锚点）的场景图必须以锚点场景当前图为参考生成，
        # 提示词追加同族建筑一致性约束；批量/自动调度场景允许挂载在途锚点任务依赖，
        # 执行时在依赖完成后自动回填锚点参考图；单独直接调用仍严格校验防止盲目文生图。
        depends_on: list[str] = [
            str(item).strip()
            for item in (options.get("depends_on") or [])
            if str(item).strip()
        ]
        pending_family_anchor_asset_id = ""
        if current["asset_type"] == "scene":
            allow_pending_anchor = bool(options.get("allow_pending_anchor"))
            anchor_job_map = options.get("anchor_job_map") or {}
            with self.database.engine.connect() as connection:
                located = self._find_family_anchor_row(connection, current)
                if located is not None:
                    family, anchor_row = located
                    if anchor_row is None:
                        raise conflict(
                            f"场景族「{family}」缺少锚点场景（family_anchor=true），"
                            "请先编辑素材档案指定族内锚点"
                        )
                    anchor_id = str(anchor_row.id)
                    anchor_name = str(anchor_row.name)
                    anchor_path = self._family_anchor_image_path(connection, anchor_id)
                    if anchor_path:
                        references.append(anchor_path)
                    elif allow_pending_anchor:
                        anchor_job_id = str(
                            anchor_job_map.get(anchor_id)
                            or self._active_asset_image_job_id(connection, anchor_id)
                            or ""
                        ).strip()
                        if not anchor_job_id:
                            raise conflict(
                                f"场景「{current['name']}」属于场景族「{family}」，需先生成锚点场景"
                                f"「{anchor_name}」的场景图，再生成同族其他空间图，以保证建筑外观一致"
                            )
                        if anchor_job_id not in depends_on:
                            depends_on.append(anchor_job_id)
                        pending_family_anchor_asset_id = anchor_id
                    else:
                        raise conflict(
                            f"场景「{current['name']}」属于场景族「{family}」，需先生成锚点场景"
                            f"「{anchor_name}」的场景图，再生成同族其他空间图，以保证建筑外观一致"
                        )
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
        job_input_data: dict[str, Any] = {
            "asset_id": asset_id,
            "provider_updated_at": str(config.get("updated_at") or ""),
            "params": request_params,
        }
        if pending_family_anchor_asset_id:
            job_input_data["pending_family_anchor_asset_id"] = pending_family_anchor_asset_id
        if depends_on:
            job_input_data["depends_on"] = depends_on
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
                input_data=job_input_data,
                depends_on=depends_on or None,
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
                        asset_image.c.status.in_(_media_mod()._ACTIVE_MEDIA_STATUSES),
                    ),
                )
                .exists()
            )
        with self.database.engine.connect() as connection:
            raw_ids = list(connection.execute(statement).scalars())
        ids = self._sort_asset_ids_anchor_first(
            project_id, raw_ids, include_missing_anchors=False
        )
        batch_id = new_id("batch")
        jobs = []
        failures: list[dict[str, str]] = []
        anchor_job_map: dict[str, str] = {}
        for asset_id in ids:
            try:
                job_record = self.queue_asset_image(
                    asset_id,
                    {
                        "provider_id": options.get("provider_id")
                        or current_project["default_image_provider_id"],
                        "params": options.get("params", {}),
                        "_batch_id": batch_id,
                        "allow_pending_anchor": True,
                        "anchor_job_map": anchor_job_map,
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
            anchor_job_map[asset_id] = str(job_record["id"])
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
            aspect_ratio=str(current_project.get("aspect_ratio") or ""),
        )
        params = {**config["params"], **request_params}
        reference_items = self._binding_reference_items(current["project_id"], bindings)
        reference_anchors = [
            f"@Image{index}：{label}。" for index, (_, label) in enumerate(reference_items, start=1)
        ]
        visual_bible_data = parse_visual_bible(current_project)
        effective_negative_prompt = merge_visual_bible_negative(
            current["negative_prompt"],
            compile_visual_bible(current_project["style_prompt"], visual_bible_data),
        )
        prompt_snapshot = image_prompt_override
        if not prompt_snapshot:
            prompt_snapshot = compile_keyframe_prompt(
                style_prompt=current_project["style_prompt"],
                aspect_ratio=current_project["aspect_ratio"],
                image_prompt=image_prompt,
                anchors=reference_anchors,
                shot_context=self._shot_template_context(current),
                negative_prompt=effective_negative_prompt,
                visual_bible=visual_bible_data,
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
                "negative_prompt_snapshot": effective_negative_prompt,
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
        has_director_plan = bool(current.get("director_plan"))
        if not video_prompt and not has_director_plan:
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
                        job.c.job_type == "generate_keyframe",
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
            transition_from_prev = current.get("transition_from_prev")
            if transition_from_prev in {"continuous", "elliptical", "same_scene_cut"}:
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
                    if transition_from_prev in {"continuous", "elliptical"}:
                        prev_end_state = str(
                            prev_shot_row.end_state or prev_shot_row.next_hook or ""
                        ).strip()
                    # 上一镜导演计划基调：供同场连续镜头（continuous/same_scene_cut）校验光照时段。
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
                    if transition_from_prev == "continuous":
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
        keyframe_path = _media_mod().file_service.resolve_project_path(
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
            provider_params=config.get("params"),
        )
        project_ratio = str(current_project.get("aspect_ratio") or "").strip()
        params = {**config["params"], **options.get("params", {})}
        if (
            project_ratio
            and project_ratio != "16:9"
            and "aspect_ratio" not in params
            and "size" not in params
        ):
            params["aspect_ratio"] = project_ratio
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
        # 按视频供应商 max_reference_files 提前裁剪尾部次要参考图，避免群像镜在执行期才报错
        provider_options = provider._options() if hasattr(provider, "_options") else {}
        max_video_refs = provider_options.get("max_reference_files")
        if max_video_refs is not None and supports_multiple_input_images:
            reserved_slots = 1 + (1 if prev_end_frame_relative else 0)
            allowed_extra = max(0, int(max_video_refs) - reserved_slots)
            if len(reference_items) > allowed_extra:
                reference_items = reference_items[:allowed_extra]
                reference_bindings = reference_bindings[:allowed_extra]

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

        # 音频驱动判定：仅当 Provider 支持音频输入且本镜确有已完成的当前配音文件时才为 True；
        # 否则对支持原生生音的模型（如 Seedance 2.0）默认静音出片（除非用户在 params 显式开启），
        # 避免模型自说自话导致后期与平台 TTS 叠音或画面长出假字幕。
        has_shot_audio = bool(
            self._current_shot_audio_paths(current["project_id"], shot_id)
        )
        supports_audio = bool(getattr(provider, "supports_audio_input", False))
        audio_driven = supports_audio and has_shot_audio
        explicit_generate_audio = (
            "generate_audio" in config.get("params", {})
            or "generate_audio" in (config.get("params", {}).get("default_params") or {})
            or "generate_audio" in options.get("params", {})
        )
        if supports_audio and not has_shot_audio and not explicit_generate_audio:
            params["generate_audio"] = False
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
                audio_driven=audio_driven,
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
        if director_plan_value and not video_prompt_override:
            try:
                bundle = director_bundle_from_llm(director_plan_value)
            except (ValidationError, ValueError, TypeError) as exc:
                raise conflict(
                    f"分镜导演设计结构异常：{exc}。请重新生成导演设计或改用自然语言提示词。"
                ) from exc
            consistency_issues.extend(
                [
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
                        director_plan=bundle.director_plan,
                        timeline=bundle.timeline,
                        dialogue_bindings=bundle.dialogue_bindings,
                        duration_sec=effective_duration,
                        prev_end_state=prev_end_state,
                        prev_visual_tone=prev_visual_tone,
                        camera_policy=get_camera_policy(self.database),
                    )
                ]
            )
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
        if video_prompt_override and prev_end_frame_relative and not prev_end_frame_first:
            # 防止用户覆盖版沿用早期无上一镜末帧时的 @Image2（指向场景/角色/物品）
            # 导致上一镜末帧补齐后 @Image2 语义偏移。
            asset_keywords = [
                kw
                for kw in (
                    str(shot_context.get("scene_name") or "").strip(),
                    *(str(c).strip() for c in shot_context.get("characters") or [] if c),
                    *(str(p).strip() for p in shot_context.get("props") or [] if p),
                    "场景结构",
                    "外貌、发型",
                    "外观与材质",
                )
                if kw
            ]
            for sentence in re.split(r"[。！？\n]+", video_prompt_override):
                if "@Image2" not in sentence:
                    continue
                if (
                    any(kw in sentence for kw in asset_keywords)
                    and "上一镜" not in sentence
                    and "结束帧" not in sentence
                    and "结束画面" not in sentence
                ):
                    raise conflict(
                        "视频提示词素材引用校验未通过：自定义视频提示词中的 @Image2 仍指向"
                        "场景/角色/物品素材而非「上一镜结束帧」，"
                        "请重新生成或修正 @Image 编号后再生成视频。"
                    )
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
                        table.c.status.in_(_media_mod()._ACTIVE_MEDIA_STATUSES),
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
