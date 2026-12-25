"""分镜基础 CRUD、重排、拆合与媒体失效关联。"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from sqlalchemy import and_, cast, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.types import String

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
    shot_subtitle,
    video_version,
)
from app.schemas import (
    MAX_SHOT_DURATION_SEC,
    MIN_SHOT_DURATION_SEC,
    ShotOutput,
)
from app.services.errors import bad_request, conflict, not_found
from app.services.file_service import FileServiceError
from app.services.signature_service import (
    shot_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    new_id,
    row_dict,
    utc_now,
)

logger = logging.getLogger(__name__)


def _shot_mod() -> Any:
    from app.services import shot_service as _mod

    return _mod


class _ShotCrudMixin:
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
        for alias, column in _shot_mod()._JSON_FIELDS.items():
            value = json_loads(result[column], [])
            result[column] = value
            result[alias] = value
        # 导演计划是对象结构（{} 为空），不能套用上面的列表默认值。
        raw_dp = json_loads(result.get("director_plan_json") or "{}", {})
        if not isinstance(raw_dp, dict):
            logger.warning(
                "分镜 %s director_plan_json 非对象结构，已回落空字典",
                result.get("id") or "",
            )
            raw_dp = {}
        result["director_plan"] = raw_dp
        result["scene_no"] = cls._scene_no(result["source_ref"])
        return result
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
            raw_records = [
                self._decode(dict(row._mapping))
                for row in connection.execute(statement)
            ]
            if not raw_records:
                return []
            needs_screenplay_sig = any(
                record["source_type"] != "novel" for record in raw_records
            )
            screenplay_sig = (
                (
                    connection.execute(
                        select(screenplay.c.own_signature).where(
                            screenplay.c.chapter_id == chapter_id
                        )
                    ).scalar()
                    or ""
                )
                if needs_screenplay_sig
                else ""
            )
            shot_ids = [record["id"] for record in raw_records]
            keyframe_map = self._batch_current_media(
                connection, keyframe_version, shot_ids, project_id
            )
            video_map = self._batch_current_media(
                connection, video_version, shot_ids, project_id
            )
            for record in raw_records:
                source_now = (
                    current_chapter["source_signature"]
                    if record["source_type"] == "novel"
                    else screenplay_sig
                )
                record["is_stale"] = bool(
                    record["source_signature"] and record["source_signature"] != source_now
                )
                record["current_keyframe"] = keyframe_map.get(record["id"])
                record["current_video"] = video_map.get(record["id"])
            asset_rows, asset_image_map, keyframe_shot_nos = self._prefetch_prompt_context(
                connection, raw_records
            )
            video_model_cache: dict[tuple[str, str], str] = {}
            video_audio_cache: dict[tuple[str, str], bool] = {}
            # 先收集并批量预取所有分镜关联记录，再按顺序传前一条给 _add_compiled_prompts，
            # 使得 previous_state 能正确使用上一镜的 end_state。
            for i, record in enumerate(raw_records):
                prev = (
                    raw_records[i - 1]
                    if i > 0 and raw_records[i - 1]["chapter_id"] == record["chapter_id"]
                    else None
                )
                self._add_compiled_prompts(
                    connection,
                    current_project,
                    record,
                    prev,
                    video_model_cache=video_model_cache,
                    video_audio_cache=video_audio_cache,
                    asset_rows=asset_rows,
                    asset_image_map=asset_image_map,
                    keyframe_shot_nos=keyframe_shot_nos,
                    video_map=video_map,
                )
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

            raw_records = [
                self._decode(dict(row._mapping))
                for row in connection.execute(statement)
            ]
            if not raw_records:
                return []
            needs_screenplay_sigs = any(
                record["source_type"] != "novel" for record in raw_records
            )
            screenplay_sig_map = (
                {
                    str(row.chapter_id): (row.own_signature or "")
                    for row in connection.execute(
                        select(screenplay.c.chapter_id, screenplay.c.own_signature).where(
                            screenplay.c.chapter_id.in_(list(chapter_map.keys()))
                        )
                    )
                }
                if needs_screenplay_sigs
                else {}
            )
            shot_ids = [record["id"] for record in raw_records]
            keyframe_map = self._batch_current_media(
                connection, keyframe_version, shot_ids, project_id
            )
            video_map = self._batch_current_media(
                connection, video_version, shot_ids, project_id
            )
            for record in raw_records:
                chapter_id = record["chapter_id"]
                chapter_info = chapter_map[chapter_id]
                source_now = (
                    str(chapter_info.get("source_signature") or "")
                    if record["source_type"] == "novel"
                    else screenplay_sig_map.get(chapter_id, "")
                )
                record["is_stale"] = bool(
                    record["source_signature"] and record["source_signature"] != source_now
                )
                record["current_keyframe"] = keyframe_map.get(record["id"])
                record["current_video"] = video_map.get(record["id"])
                record["chapter_no"] = chapter_info["chapter_no"]
                record["chapter_title"] = chapter_info["title"]

            asset_rows, asset_image_map, keyframe_shot_nos = self._prefetch_prompt_context(
                connection, raw_records
            )
            # 计算编译后的提示词（需要前一镜信息）
            video_model_cache: dict[tuple[str, str], str] = {}
            video_audio_cache: dict[tuple[str, str], bool] = {}
            for i, record in enumerate(raw_records):
                prev = (
                    raw_records[i - 1]
                    if i > 0 and raw_records[i - 1]["chapter_id"] == record["chapter_id"]
                    else None
                )
                self._add_compiled_prompts(
                    connection,
                    current_project,
                    record,
                    prev,
                    video_model_cache=video_model_cache,
                    video_audio_cache=video_audio_cache,
                    asset_rows=asset_rows,
                    asset_image_map=asset_image_map,
                    keyframe_shot_nos=keyframe_shot_nos,
                    video_map=video_map,
                )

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
                select(
                    shot.c.id,
                    shot.c.end_state,
                    shot.c.next_hook,
                    shot.c.director_plan_json,
                )
                .where(
                    shot.c.chapter_id == result["chapter_id"],
                    shot.c.shot_order < result["shot_order"],
                )
                .order_by(shot.c.shot_order.desc())
                .limit(1)
            ).first()
            prev_payload: dict[str, Any] | None = None
            if prev_row is not None:
                prev_payload = dict(prev_row._mapping)
                prev_plan = json_loads(prev_payload.pop("director_plan_json", "{}"), {})
                prev_payload["director_plan"] = (
                    prev_plan if isinstance(prev_plan, dict) else {}
                )
            self._add_compiled_prompts(
                connection,
                self._project(result["project_id"]),
                result,
                prev_payload,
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
    def _source_signature(self, chapter_record: dict[str, Any], source_type: str) -> str:
        with self.database.engine.connect() as connection:
            signature = self._current_source_signature(connection, chapter_record, source_type)
        if source_type == "screenplay" and not signature:
            raise conflict("当前章节还没有可用剧本")
        return signature
    def _signature(self, values: dict[str, Any]) -> str:
        return shot_signature({key: values.get(key) for key in _shot_mod()._SIGNATURE_FIELDS})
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
        semantic = {key: values.get(key) for key in _shot_mod()._SIGNATURE_FIELDS if key in values}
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
            for key in _shot_mod()._SIGNATURE_FIELDS:
                value = semantic.get(key)
                column = _shot_mod()._JSON_FIELDS.get(key, key)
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
                    for key in _shot_mod()._SIGNATURE_FIELDS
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
        for key in _shot_mod()._JSON_FIELDS:
            if key in values and values[key] is None:
                values[key] = []
        # 显式传 null 的 NOT NULL 文本列归一化为空串：客户端把 null 当「清空」用，
        # 裸写 None 会触发 IntegrityError 500（scene_asset_id 可为 NULL，保持原样）。
        for key in _shot_mod()._NOT_NULL_TEXT_FIELDS:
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
                # 新增/更换场景、角色或物品时，自动补绑对应素材已完成的当前参考图，
                # 避免编辑分镜更换已有素材后出现「无绑定图」死锁无法生成关键帧。
                added_targets: list[tuple[str, str]] = []
                if (
                    "scene_asset_id" in values
                    and active_scene_id
                    and active_scene_id != current.get("scene_asset_id")
                ):
                    added_targets.append(("scene_layout", str(active_scene_id)))
                if "character_ids" in values:
                    prev_chars = set(current.get("character_ids") or [])
                    for cid in values.get("character_ids") or []:
                        if cid and cid not in prev_chars:
                            added_targets.append(("character_identity", str(cid)))
                if "prop_ids" in values:
                    prev_props = set(current.get("prop_ids") or [])
                    for pid in values.get("prop_ids") or []:
                        if pid and pid not in prev_props:
                            added_targets.append(("prop_identity", str(pid)))
                if added_targets:
                    existing_pairs = {
                        (str(b.get("role") or ""), str(b.get("asset_id") or ""))
                        for b in cleaned_bindings
                        if isinstance(b, dict)
                    }
                    missing_ids = [
                        aid
                        for role, aid in added_targets
                        if (role, aid) not in existing_pairs
                    ]
                    if missing_ids:
                        with self.database.engine.connect() as conn:
                            img_rows = conn.execute(
                                select(asset_image.c.asset_id, asset_image.c.id).where(
                                    asset_image.c.asset_id.in_(missing_ids),
                                    asset_image.c.is_current.is_(True),
                                    asset_image.c.status == "completed",
                                )
                            ).all()
                        current_img_by_asset = {row.asset_id: row.id for row in img_rows}
                        for role, aid in added_targets:
                            if (role, aid) in existing_pairs:
                                continue
                            img_id = current_img_by_asset.get(aid)
                            if img_id:
                                cleaned_bindings.append(
                                    {
                                        "role": role,
                                        "asset_id": aid,
                                        "asset_image_id": img_id,
                                    }
                                )
                                existing_pairs.add((role, aid))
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
            column = _shot_mod()._JSON_FIELDS.get(key, key)
            changes[column] = json_dumps(value or []) if column.endswith("_json") else value
        if values:
            sig_fields = _shot_mod()._SIGNATURE_FIELDS
            semantic = {key: values.get(key, current.get(key)) for key in sig_fields}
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
                # 仅对值实际发生变化的语义字段触发媒体失效，避免无变化全量保存误销毁成品媒体。
                signature_changes = {
                    key
                    for key in values
                    if key in _shot_mod()._SIGNATURE_FIELDS and values[key] != current.get(key)
                }
                director_plan_changed = "director_plan" in values and (
                    (values["director_plan"] if isinstance(values["director_plan"], dict) else {})
                    != (current.get("director_plan") or {})
                )
                if signature_changes:
                    video_only_fields = {"video_prompt", "video_prompt_override"}
                    if signature_changes.issubset(video_only_fields):
                        self._invalidate_media_for_shots(
                            connection, {shot_id}, video_only=True
                        )
                    else:
                        self._invalidate_media_for_shots(connection, {shot_id})
                elif director_plan_changed:
                    # 导演计划只影响视频提示词渲染，仅失效视频，不误伤关键帧。
                    self._invalidate_media_for_shots(
                        connection, {shot_id}, video_only=True
                    )
                if "dialogue" in values and values["dialogue"] != current.get("dialogue"):
                    self._deactivate_stale_dialogue_audio(
                        connection, shot_id, values["dialogue"] or []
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
    @staticmethod
    def _deactivate_stale_dialogue_audio(
        connection: Any,
        shot_id: str,
        new_dialogue: list[Any],
    ) -> None:
        """对白删减或清空后，把超出新对白槽位的当前配音与字幕停用/清理，避免旧台词继续入成片。"""
        valid_line_ids = {f"{shot_id}:line:{idx}" for idx in range(len(new_dialogue))}
        for idx, item in enumerate(new_dialogue):
            if isinstance(item, dict) and str(item.get("id") or "").strip():
                valid_line_ids.add(str(item["id"]).strip())
                valid_line_ids.add(f"{shot_id}:line:{idx}")
        current_rows = connection.execute(
            select(shot_audio.c.id, shot_audio.c.dialogue_line_id).where(
                shot_audio.c.shot_id == shot_id,
                shot_audio.c.is_current == 1,
            )
        ).all()
        stale_audio_ids: list[str] = []
        stale_line_ids: list[str] = []
        for row in current_rows:
            line_id = row.dialogue_line_id
            if not new_dialogue:
                stale_audio_ids.append(row.id)
                if line_id:
                    stale_line_ids.append(line_id)
            elif line_id is not None and line_id not in valid_line_ids:
                stale_audio_ids.append(row.id)
                stale_line_ids.append(line_id)
        if stale_audio_ids:
            connection.execute(
                update(shot_audio)
                .where(shot_audio.c.id.in_(stale_audio_ids))
                .values(is_current=0)
            )
            connection.execute(
                delete(shot_subtitle).where(
                    shot_subtitle.c.shot_id == shot_id,
                    or_(
                        shot_subtitle.c.audio_id.in_(stale_audio_ids),
                        *(
                            [shot_subtitle.c.dialogue_line_id.in_(stale_line_ids)]
                            if stale_line_ids
                            else []
                        ),
                    ),
                )
            )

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
        target_types = ("video",) if video_only else ("keyframe", "video")
        now = utc_now()
        if media_ids:
            # 动态 run 任务随分镜变更取消；普通 legacy 在途任务保留冻结快照，
            # 完成后由列表按 is_stale 标记。
            connection.execute(
                update(job)
                .where(
                    job.c.target_type.in_(target_types),
                    job.c.target_id.in_(media_ids),
                    job.c.workflow_run_id.is_not(None),
                    job.c.status.in_(_shot_mod()._ACTIVE_JOB_STATUSES),
                )
                .values(
                    status="cancelled",
                    message="关联分镜已变更，任务已取消",
                    finished_at=now,
                    updated_at=now,
                )
            )

        # 动态 run (5a-image-prompts 阶段) 产出的媒体由 media_queue_service 写入
        # provenance["workflow_run_id"]。shot 内容变更时只应让 legacy 已激活当前媒体失效，
        # 否则会误伤 6-delivery 依赖的 dynamic 关键帧或正在按冻结快照执行的普通任务。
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
                job.c.status.in_(_shot_mod()._ACTIVE_JOB_STATUSES),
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
                job.c.status.in_(_shot_mod()._ACTIVE_JOB_STATUSES),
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
                                for key in _shot_mod()._SIGNATURE_FIELDS
                            }
                        ),
                        revision=decoded["revision"] + 1,
                        updated_at=utc_now(),
                    )
                )
    def delete(self, shot_id: str) -> None:
        current = self.get(shot_id)
        with self.database.engine.begin() as connection:
            before_rows = connection.execute(
                select(shot.c.id, shot.c.transition_from_prev, shot.c.reference_bindings_json)
                .where(shot.c.chapter_id == current["chapter_id"])
                .order_by(shot.c.shot_order)
            ).all()
            before_ids = [row.id for row in before_rows]
            deleted_idx = before_ids.index(shot_id) if shot_id in before_ids else -1
            successor = (
                before_rows[deleted_idx + 1]
                if 0 <= deleted_idx and deleted_idx + 1 < len(before_rows)
                else None
            )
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
            if successor is not None:
                fresh_succ_row = connection.execute(
                    select(shot).where(shot.c.id == successor.id)
                ).first()
                if fresh_succ_row is not None:
                    succ_decoded = self._decode(dict(fresh_succ_row._mapping))
                    invalidate_successor = succ_decoded["transition_from_prev"] == "continuous"
                    invalidate_successor_keyframe = False
                    succ_updates: dict[str, Any] = {}
                    if deleted_idx == 0 and succ_decoded["transition_from_prev"] == "continuous":
                        succ_updates["transition_from_prev"] = "scene_change"
                        succ_decoded["transition_from_prev"] = "scene_change"
                        invalidate_successor = True
                    succ_bindings = succ_decoded.get("reference_bindings")
                    if isinstance(succ_bindings, list):
                        cleaned = [
                            b
                            for b in succ_bindings
                            if not (isinstance(b, dict) and b.get("role") == "previous_keyframe")
                        ]
                        if len(cleaned) != len(succ_bindings):
                            succ_updates["reference_bindings_json"] = json_dumps(cleaned)
                            succ_decoded["reference_bindings"] = cleaned
                            invalidate_successor = True
                            invalidate_successor_keyframe = True
                    if succ_updates:
                        succ_semantic = {
                            k: succ_decoded.get(k) for k in _shot_mod()._SIGNATURE_FIELDS
                        }
                        succ_updates["own_signature"] = self._signature(succ_semantic)
                        succ_updates["revision"] = succ_decoded["revision"] + 1
                        succ_updates["updated_at"] = utc_now()
                        connection.execute(
                            update(shot).where(shot.c.id == successor.id).values(**succ_updates)
                        )
                    if invalidate_successor:
                        self._invalidate_media_for_shots(
                            connection,
                            {successor.id},
                            video_only=not invalidate_successor_keyframe,
                        )
        # 文件删除失败只记录日志继续清理，不让单个失败中断后续删除或导致 500
        failed_paths: list[str] = []
        for path in media_paths:
            try:
                _shot_mod().file_service.delete_file(current["project_id"], path)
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
            old_rows = connection.execute(
                select(shot.c.id, shot.c.transition_from_prev, shot.c.reference_bindings_json)
                .where(shot.c.chapter_id == chapter_id)
                .order_by(shot.c.shot_order)
            ).all()
            actual = [row.id for row in old_rows]
            if len(ids) != len(actual) or set(ids) != set(actual):
                raise bad_request("ids 必须包含当前章节的全部分镜且不能包含其他分镜")
            old_prev = {
                row.id: (actual[idx - 1] if idx > 0 else None)
                for idx, row in enumerate(old_rows)
            }
            new_prev = {
                sid: (ids[idx - 1] if idx > 0 else None)
                for idx, sid in enumerate(ids)
            }
            invalidate_video_ids: set[str] = set()
            invalidate_full_ids: set[str] = set()
            for sid in ids:
                if old_prev.get(sid) == new_prev.get(sid):
                    continue
                row_full = connection.execute(select(shot).where(shot.c.id == sid)).first()
                if row_full is None:
                    continue
                decoded = self._decode(dict(row_full._mapping))
                bindings = decoded.get("reference_bindings")
                had_prev_kf = False
                if isinstance(bindings, list):
                    cleaned = [
                        b
                        for b in bindings
                        if not (isinstance(b, dict) and b.get("role") == "previous_keyframe")
                    ]
                    had_prev_kf = len(cleaned) != len(bindings)
                else:
                    cleaned = []
                values_to_update: dict[str, Any] = {}
                if had_prev_kf:
                    values_to_update["reference_bindings_json"] = json_dumps(cleaned)
                    decoded["reference_bindings"] = cleaned
                if sid == ids[0] and decoded["transition_from_prev"] == "continuous":
                    values_to_update["transition_from_prev"] = "scene_change"
                    decoded["transition_from_prev"] = "scene_change"
                if values_to_update:
                    semantic = {k: decoded.get(k) for k in _shot_mod()._SIGNATURE_FIELDS}
                    values_to_update["own_signature"] = self._signature(semantic)
                    values_to_update["revision"] = decoded["revision"] + 1
                    values_to_update["updated_at"] = utc_now()
                    connection.execute(
                        update(shot).where(shot.c.id == sid).values(**values_to_update)
                    )
                if had_prev_kf:
                    invalidate_full_ids.add(sid)
                elif decoded["transition_from_prev"] == "continuous":
                    invalidate_video_ids.add(sid)
            affected_for_jobs = invalidate_full_ids | invalidate_video_ids
            if affected_for_jobs:
                self._ensure_no_active_jobs(connection, affected_for_jobs)
            self._renumber(connection, chapter_id, ids)
            if invalidate_full_ids:
                self._invalidate_media_for_shots(
                    connection, invalidate_full_ids, video_only=False
                )
            if invalidate_video_ids:
                self._invalidate_media_for_shots(
                    connection, invalidate_video_ids, video_only=True
                )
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
        # 先做活跃任务快速拦截（返回 409），写事务内会再校验一次防 TOCTOU。
        with self.database.engine.connect() as connection:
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
                "image_prompt": str(part.get("image_prompt") or ""),
                "video_prompt": str(part.get("video_prompt") or ""),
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
        # 将活跃任务校验、原镜更新与后续新镜插入、重排合并在同一原子事务中，消除 TOCTOU 竞态。
        created_ids = [shot_id]
        with self.database.engine.begin() as connection:
            self._ensure_no_active_jobs(connection, {shot_id})
            # 1. 更新原分镜（前半段）
            first_changes = dict(parts[0])
            first_semantic = {
                key: first_changes.get(key, current.get(key))
                for key in _shot_mod()._SIGNATURE_FIELDS
            }
            db_changes: dict[str, Any] = {
                "source_signature": current["source_signature"],
                "own_signature": self._signature(first_semantic),
                "director_plan_json": json_dumps(first_changes.get("director_plan") or {}),
                "revision": current["revision"] + 1,
                "updated_at": utc_now(),
                "status": "ready",
            }
            for key, val in first_changes.items():
                col = _shot_mod()._JSON_FIELDS.get(key, key)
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
            if first_changes.get("dialogue") != current.get("dialogue"):
                self._deactivate_stale_dialogue_audio(
                    connection, shot_id, first_changes.get("dialogue") or []
                )

            # 2. 依次插入后续分镜（剔除原镜的 previous_keyframe 绑定，并清理原后继镜 N+1 绑定）
            ordered = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == current["chapter_id"])
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            insert_idx = ordered.index(shot_id) + 1
            old_successor_id = ordered[insert_idx] if insert_idx < len(ordered) else None
            temp_no = self._temporary_number_start(connection, current["chapter_id"])
            inherited_bindings = [
                b
                for b in (current.get("reference_bindings") or [])
                if not (isinstance(b, dict) and b.get("role") == "previous_keyframe")
            ]
            now = utc_now()
            for offset, part in enumerate(parts[1:]):
                new_id_value = new_id("shot")
                ordered.insert(insert_idx, new_id_value)
                insert_idx += 1
                created_ids.append(new_id_value)
                p_semantic = {
                    key: part.get(
                        key,
                        "scene_change"
                        if key == "transition_from_prev"
                        else (
                            inherited_bindings
                            if key == "reference_bindings"
                            else current.get(key)
                        ),
                    )
                    for key in _shot_mod()._SIGNATURE_FIELDS
                }
                record = {
                    "id": new_id_value,
                    "project_id": current["project_id"],
                    "chapter_id": current["chapter_id"],
                    "shot_no": temp_no + offset,
                    "shot_order": temp_no + offset,
                    "source_signature": current["source_signature"],
                    "own_signature": self._signature(p_semantic),
                    "director_plan_json": json_dumps(part.get("director_plan") or {}),
                    "revision": 1,
                    "created_at": now,
                    "updated_at": now,
                    "status": "ready",
                }
                for key in _shot_mod()._SIGNATURE_FIELDS:
                    col = _shot_mod()._JSON_FIELDS.get(key, key)
                    if col in shot.c:
                        val = p_semantic.get(key)
                        record[col] = json_dumps(val or []) if col.endswith("_json") else val
                connection.execute(insert(shot).values(**record))
            if old_successor_id:
                self._detach_successor_previous_link(connection, old_successor_id)
            self._renumber(connection, current["chapter_id"], ordered)
        return [self.get(item) for item in created_ids]

    def _detach_successor_previous_link(self, connection: Any, successor_id: str) -> None:
        """相邻前镜变更后，清理后继镜过期的 previous_keyframe 绑定并失效其衔接媒体。"""
        succ_row = connection.execute(select(shot).where(shot.c.id == successor_id)).first()
        if succ_row is None:
            return
        decoded = self._decode(dict(succ_row._mapping))
        bindings = decoded.get("reference_bindings")
        had_prev_kf = False
        if isinstance(bindings, list):
            cleaned = [
                b
                for b in bindings
                if not (isinstance(b, dict) and b.get("role") == "previous_keyframe")
            ]
            had_prev_kf = len(cleaned) != len(bindings)
            if had_prev_kf:
                decoded["reference_bindings"] = cleaned
                semantic = {k: decoded.get(k) for k in _shot_mod()._SIGNATURE_FIELDS}
                connection.execute(
                    update(shot)
                    .where(shot.c.id == successor_id)
                    .values(
                        reference_bindings_json=json_dumps(cleaned),
                        own_signature=self._signature(semantic),
                        revision=decoded["revision"] + 1,
                        updated_at=utc_now(),
                    )
                )
        if had_prev_kf:
            self._invalidate_media_for_shots(connection, {successor_id}, video_only=False)
        elif decoded.get("transition_from_prev") == "continuous":
            self._invalidate_media_for_shots(connection, {successor_id}, video_only=True)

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
            old_successor_id = ordered[index] if index < len(ordered) else None
            temp_no = self._temporary_number_start(connection, chapter_id)
            inherited_bindings = [
                b
                for b in (current.get("reference_bindings") or [])
                if not (isinstance(b, dict) and b.get("role") == "previous_keyframe")
            ]
            new_id_value = new_id("shot")
            ordered.insert(index, new_id_value)
            semantic = {
                key: overrides.get(
                    key,
                    "scene_change"
                    if key == "transition_from_prev"
                    else (
                        inherited_bindings
                        if key == "reference_bindings"
                        else current.get(key)
                    ),
                )
                for key in _shot_mod()._SIGNATURE_FIELDS
            }
            now = utc_now()
            record = {
                "id": new_id_value,
                "project_id": project_id,
                "chapter_id": chapter_id,
                "shot_no": temp_no,
                "shot_order": temp_no,
                "source_signature": current.get("source_signature", ""),
                "own_signature": self._signature(semantic),
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            }
            for key in _shot_mod()._SIGNATURE_FIELDS:
                column = _shot_mod()._JSON_FIELDS.get(key, key)
                if column in shot.c:
                    value = semantic.get(key)
                    record[column] = json_dumps(value or []) if column.endswith("_json") else value
            connection.execute(insert(shot).values(**record))
            if old_successor_id:
                self._detach_successor_previous_link(connection, old_successor_id)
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

        def _merge_ordered_ids(field: str) -> list[str]:
            seen: set[str] = set()
            merged_ids: list[str] = []
            for item in records:
                for val in item.get(field) or []:
                    val_str = str(val)
                    if val_str and val_str not in seen:
                        seen.add(val_str)
                        merged_ids.append(val_str)
            return merged_ids

        def _merge_character_entries(field: str) -> list[dict[str, Any]]:
            seen_chars: set[str] = set()
            entries: list[dict[str, Any]] = []
            for item in records:
                for entry in item.get(field) or []:
                    if not isinstance(entry, dict):
                        continue
                    char_name = str(entry.get("character") or "").strip()
                    if char_name and char_name in seen_chars:
                        continue
                    if char_name:
                        seen_chars.add(char_name)
                    entries.append(dict(entry))
            return entries

        merged_bindings: list[dict[str, Any]] = []
        seen_binding_keys: set[tuple[str, str]] = set()
        for idx_rec, item in enumerate(records):
            for binding in item.get("reference_bindings") or []:
                if not isinstance(binding, dict):
                    continue
                role = str(binding.get("role") or "")
                if role == "previous_keyframe" and idx_rec > 0:
                    continue
                aid = str(binding.get("asset_id") or binding.get("keyframe_version_id") or "")
                dedup_key = (role, aid)
                if aid and dedup_key in seen_binding_keys:
                    continue
                if aid:
                    seen_binding_keys.add(dedup_key)
                merged_bindings.append(dict(binding))

        merged = {
            "character_ids": _merge_ordered_ids("character_ids"),
            "prop_ids": _merge_ordered_ids("prop_ids"),
            "reference_bindings": merged_bindings,
            "positions": _merge_character_entries("positions"),
            "expressions": _merge_character_entries("expressions"),
            "start_state": records[0]["start_state"],
            "action": "\n".join(item["action"] for item in records if item["action"]),
            "dialogue": [dialogue for item in records for dialogue in item["dialogue"]],
            "narration": "\n".join(item["narration"] for item in records if item["narration"]),
            "duration_sec": sum(item["duration_sec"] for item in records),
            "end_state": records[-1]["end_state"],
            "next_hook": records[-1]["next_hook"],
            "transition_from_prev": (
                records[0].get("transition_from_prev")
                or target.get("transition_from_prev")
                or "scene_change"
            ),
            "frame_description": "\n".join(
                item["frame_description"] for item in records if item["frame_description"]
            ),
            "image_prompt": "",
            "video_prompt": "",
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
        semantic = {key: merged.get(key, target.get(key)) for key in _shot_mod()._SIGNATURE_FIELDS}
        changes: dict[str, Any] = {"director_plan_json": json_dumps({})}
        for key, value in merged.items():
            column = _shot_mod()._JSON_FIELDS.get(key, key)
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
            before_ordered = list(
                connection.execute(
                    select(shot.c.id)
                    .where(shot.c.chapter_id == target["chapter_id"])
                    .order_by(shot.c.shot_order)
                ).scalars()
            )
            source_successors: set[str] = set()
            for idx_b, sid_b in enumerate(before_ordered):
                if sid_b in source_ids and idx_b + 1 < len(before_ordered):
                    succ_id = before_ordered[idx_b + 1]
                    if succ_id not in affected_ids:
                        source_successors.add(succ_id)
            connection.execute(delete(shot).where(shot.c.id.in_(source_ids)))
            for succ_id in source_successors:
                self._detach_successor_previous_link(connection, succ_id)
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
                _shot_mod().file_service.delete_file(target["project_id"], path)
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
