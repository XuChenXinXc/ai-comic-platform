"""分镜提示词批量预取、模板编译、导演计划与视频提示词优化。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from app.dynamic_pipeline.visual_anchor import (
    compile_visual_bible,
    parse_visual_bible,
    visual_bible_brief,
)
from app.dynamic_pipeline.visual_validator import (
    validate_visual_prompt,
    validate_visual_prompt_lenient,
)
from app.models.tables import (
    asset,
    asset_image,
    keyframe_version,
    shot,
    video_version,
)
from app.prompts import load_prompt
from app.providers.text.parameters import text_task_params
from app.schemas import (
    ShotDirectorPlanOutput,
    ShotImagePromptOutput,
    ShotVideoPromptOptimizeOutput,
    ShotVideoPromptOutput,
)
from app.services.director_plan import (
    director_bundle_from_llm,
    validate_shot_consistency,
)
from app.services.errors import ServiceError, bad_request
from app.services.file_service import project_media_url
from app.services.natural_video_prompt import validate_natural_style
from app.services.prompt_service import (
    compile_keyframe_prompt,
    compile_video_prompt,
    effective_video_duration,
    resolve_keyframe_description,
    resolve_video_description,
    shot_template_context,
)
from app.services.setting_service import get_camera_policy
from app.services.signature_service import (
    shot_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    row_dict,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)


def _shot_mod() -> Any:
    from app.services import shot_service as _mod

    return _mod


class _ShotPromptsMixin:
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
    def _batch_current_media(
        connection: Any,
        table: Any,
        shot_ids: list[str],
        project_id: str,
    ) -> dict[str, dict[str, Any]]:
        """批量预取分镜当前关键帧或当前视频，消除列表接口的 N+1 查询。"""
        if not shot_ids:
            return {}
        result: dict[str, dict[str, Any]] = {}
        for row in connection.execute(
            select(table).where(
                table.c.shot_id.in_(shot_ids),
                table.c.is_current.is_(True),
            )
        ):
            record = dict(row._mapping)
            if record.get("file_path"):
                record["file_url"] = project_media_url(project_id, record["file_path"])
                record["media_url"] = record["file_url"]
            record["is_current"] = bool(record["is_current"])
            result[str(record["shot_id"])] = record
        return result
    @staticmethod
    def _prefetch_prompt_context(
        connection: Any,
        raw_records: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, int]]:
        """批量预取提示词编译所需的素材档案、当前素材图与历史关键帧镜号。"""
        asset_id_set: set[str] = set()
        kf_id_set: set[str] = set()
        for record in raw_records:
            if record.get("scene_asset_id"):
                asset_id_set.add(str(record["scene_asset_id"]))
            for cid in record.get("character_ids") or []:
                if cid:
                    asset_id_set.add(str(cid))
            for pid in record.get("prop_ids") or []:
                if pid:
                    asset_id_set.add(str(pid))
            for binding in record.get("reference_bindings") or []:
                if not isinstance(binding, dict):
                    continue
                if binding.get("asset_id"):
                    asset_id_set.add(str(binding["asset_id"]))
                if binding.get("role") == "previous_keyframe" and binding.get("keyframe_id"):
                    kf_id_set.add(str(binding["keyframe_id"]))

        asset_rows: dict[str, dict[str, Any]] = {}
        asset_image_map: dict[str, str] = {}
        if asset_id_set:
            asset_ids = sorted(asset_id_set)
            for row in connection.execute(
                select(
                    asset.c.id,
                    asset.c.name,
                    asset.c.asset_type,
                    asset.c.profile_json,
                ).where(asset.c.id.in_(asset_ids))
            ):
                profile = json_loads(row.profile_json, {})
                asset_rows[str(row.id)] = {
                    "name": str(row.name or ""),
                    "asset_type": str(row.asset_type or ""),
                    "profile": profile if isinstance(profile, Mapping) else {},
                }
            for row in connection.execute(
                select(asset_image.c.asset_id, asset_image.c.id)
                .where(
                    asset_image.c.asset_id.in_(asset_ids),
                    asset_image.c.is_current.is_(True),
                    asset_image.c.status == "completed",
                )
                .order_by(asset_image.c.asset_id, asset_image.c.version_no.desc())
            ):
                asset_image_map.setdefault(str(row.asset_id), str(row.id))

        keyframe_shot_nos: dict[str, int] = {}
        if kf_id_set:
            for row in connection.execute(
                select(keyframe_version.c.id, shot.c.shot_no)
                .join(keyframe_version, keyframe_version.c.shot_id == shot.c.id)
                .where(keyframe_version.c.id.in_(sorted(kf_id_set)))
            ):
                if row.shot_no:
                    keyframe_shot_nos[str(row.id)] = int(row.shot_no)
        return asset_rows, asset_image_map, keyframe_shot_nos
    @staticmethod
    def _asset_names(
        connection: Any,
        current: dict[str, Any],
        *,
        asset_rows: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, str]:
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
        if asset_rows is not None:
            return {
                str(aid): str(asset_rows[str(aid)]["name"])
                for aid in asset_ids
                if str(aid) in asset_rows
            }
        return {
            row.id: row.name
            for row in connection.execute(
                select(asset.c.id, asset.c.name).where(asset.c.id.in_(asset_ids))
            )
        }
    @staticmethod
    def _character_costumes(
        connection: Any,
        current: dict[str, Any],
        *,
        asset_rows: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        char_ids = [item for item in current.get("character_ids", []) if item]
        if not char_ids:
            return {}
        if asset_rows is not None:
            result: dict[str, str] = {}
            for cid in char_ids:
                info = asset_rows.get(str(cid))
                if not info or info.get("asset_type") != "character":
                    continue
                profile = info.get("profile") or {}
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
                    result[str(info["name"])] = "，".join(parts)
            return result
        result = {}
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
    def _scene_profile(
        connection: Any,
        current: Mapping[str, Any],
        *,
        asset_rows: Mapping[str, dict[str, Any]] | None = None,
    ) -> str:
        """从绑定场景的档案中提取精简空间与光照事实，供关键帧/视频提示词编译复用。"""
        scene_id = str(current.get("scene_asset_id") or "").strip()
        if not scene_id:
            return ""
        if asset_rows is not None:
            info = asset_rows.get(scene_id)
            if not info or info.get("asset_type") != "scene":
                return ""
            profile = info.get("profile")
            if not isinstance(profile, Mapping):
                return ""
        else:
            row = connection.execute(
                select(asset.c.profile_json, asset.c.prompt).where(
                    asset.c.id == scene_id,
                    asset.c.asset_type == "scene",
                )
            ).first()
            if row is None:
                return ""
            profile = json_loads(row.profile_json, {})
            if not isinstance(profile, Mapping):
                return ""
        from app.services.prompt_service import _scene_environment_text

        parts: list[str] = []
        for label, keys in (
            ("建筑风格", ("architecture",)),
            ("空间结构", ("space_keywords", "layout", "regions")),
            ("固定陈设", ("furnishings",)),
            ("主色调", ("main_color", "accent_color")),
            ("光线时段", ("time_of_day", "weather", "light_direction")),
        ):
            vals: list[str] = []
            for k in keys:
                raw = profile.get(k)
                cleaned = _scene_environment_text(raw, "")
                if cleaned and cleaned not in vals:
                    vals.append(cleaned)
            if vals:
                parts.append(f"{label}{'、'.join(vals)}")
        return "；".join(parts)
    @staticmethod
    def _readable_shot_asset_context(
        connection: Any,
        current: Mapping[str, Any],
        bindings: list[dict[str, Any]],
    ) -> str:
        """汇总分镜关联素材的可读身份/外观/空间文本与 @Image 编号对照，辅助提示词模型理解资产。"""
        asset_ids = [
            item
            for item in [
                current.get("scene_asset_id"),
                *(current.get("character_ids") or []),
                *(current.get("prop_ids") or []),
                *(b.get("asset_id") for b in bindings if isinstance(b, Mapping)),
            ]
            if item
        ]
        asset_rows: dict[str, dict[str, Any]] = {}
        if asset_ids:
            for row in connection.execute(
                select(
                    asset.c.id,
                    asset.c.name,
                    asset.c.asset_type,
                    asset.c.prompt,
                    asset.c.profile_json,
                ).where(asset.c.id.in_(list(dict.fromkeys(asset_ids))))
            ):
                asset_rows[str(row.id)] = {
                    "name": str(row.name or ""),
                    "asset_type": str(row.asset_type or ""),
                    "prompt": str(row.prompt or ""),
                    "profile": json_loads(row.profile_json, {}) or {},
                }
        lines: list[str] = []
        for index, binding in enumerate(bindings, start=1):
            if not isinstance(binding, Mapping):
                continue
            role = str(binding.get("role") or "")
            aid = str(binding.get("asset_id") or "")
            info = asset_rows.get(aid)
            if role == "previous_keyframe":
                lines.append(f"- @Image{index}（上一镜关键帧）：用于画面连续衔接参考")
                continue
            if not info:
                continue
            p = info["profile"] if isinstance(info["profile"], Mapping) else {}
            traits: list[str] = []
            if info["asset_type"] == "character":
                for k in ("appearance", "hair", "costume", "main_color", "immutable_features"):
                    v = p.get(k)
                    if v:
                        val = "、".join(str(x) for x in v) if isinstance(v, list) else str(v)
                        if val.strip():
                            traits.append(val.strip())
            elif info["asset_type"] == "scene":
                for k in (
                    "architecture",
                    "layout",
                    "furnishings",
                    "time_of_day",
                    "light_direction",
                ):
                    v = p.get(k)
                    if v:
                        val = "、".join(str(x) for x in v) if isinstance(v, list) else str(v)
                        if val.strip():
                            traits.append(val.strip())
            elif info["asset_type"] == "prop":
                for k in ("description", "silhouette", "material", "color", "special_features"):
                    v = p.get(k)
                    if v:
                        val = "、".join(str(x) for x in v) if isinstance(v, list) else str(v)
                        if val.strip():
                            traits.append(val.strip())
            if not traits and info["prompt"]:
                traits.append(info["prompt"][:120])
            detail_text = "；".join(dict.fromkeys(traits))
            role_zh = {
                "scene_layout": "场景",
                "character_identity": "角色",
                "prop_identity": "道具",
            }.get(role, "素材")
            lines.append(
                f"- @Image{index}（{role_zh}：{info['name']}）"
                + (f"：{detail_text}" if detail_text else "")
            )
        return "\n".join(lines)
    @staticmethod
    def _reference_labels(
        connection: Any,
        bindings: list[dict[str, Any]],
        *,
        asset_rows: Mapping[str, dict[str, Any]] | None = None,
        keyframe_shot_nos: Mapping[str, int] | None = None,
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
                aid = str(binding["asset_id"])
                if asset_rows is not None:
                    name = str((asset_rows.get(aid) or {}).get("name") or "")
                else:
                    name = (
                        connection.execute(
                            select(asset.c.name).where(asset.c.id == aid)
                        ).scalar()
                        or ""
                    )
            elif binding.get("keyframe_id"):
                kf_id = str(binding["keyframe_id"])
                if keyframe_shot_nos is not None:
                    shot_no = keyframe_shot_nos.get(kf_id)
                else:
                    shot_no = connection.execute(
                        select(shot.c.shot_no)
                        .join(keyframe_version, keyframe_version.c.shot_id == shot.c.id)
                        .where(keyframe_version.c.id == kf_id)
                    ).scalar()
                if shot_no:
                    name = f"上一镜分镜 {shot_no}"
            if name:
                result.append(f"{name}，{labels.get(role, '锁定当前参考信息')}")
        return result
    def _compiled_reference_bindings(
        self,
        current: dict[str, Any],
        *,
        asset_image_map: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """按实际媒体入参顺序合并当前素材图与人工参考绑定。"""
        current_bindings, _ = self._current_reference_bindings(
            current,
            asset_image_map=asset_image_map,
        )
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
        cache: dict[tuple[str, str], str] | None = None,
    ) -> float | int:
        """预览编译使用的有效视频时长，与 media_service.queue_video 入队时保持一致。

        provider 解析失败（如尚未配置视频 Provider）时退回原始时长，不影响列表展示。
        仅接受显式传入的请求级 cache dict，避免实例级永久缓存隐藏配置修改。
        """
        cache_key = (
            str(current_project["id"]),
            str(current_project.get("default_video_provider_id") or ""),
        )
        if cache is not None and cache_key in cache:
            model = cache[cache_key]
        else:
            try:
                _, video_config = self.providers.resolve(
                    kind="video",
                    provider_id=current_project["default_video_provider_id"],
                )
                model = str(video_config.get("model", ""))
            except ServiceError:
                model = ""
            if cache is not None:
                cache[cache_key] = model
        return effective_video_duration(model, duration_sec) if model else duration_sec
    def _video_audio_driven(
        self,
        current_project: dict[str, Any],
        cache: dict[tuple[str, str], bool] | None = None,
    ) -> bool:
        """视频 Provider 是否支持音频输入驱动口型（预览编译与入队口径一致）。"""
        cache_key = (
            str(current_project["id"]),
            str(current_project.get("default_video_provider_id") or ""),
        )
        if cache is not None and cache_key in cache:
            return cache[cache_key]
        try:
            provider, _config = self.providers.resolve(
                kind="video",
                provider_id=current_project["default_video_provider_id"],
            )
            supported = bool(getattr(provider, "supports_audio_input", False))
        except ServiceError:
            supported = False
        if cache is not None:
            cache[cache_key] = supported
        return supported
    def _add_compiled_prompts(
        self,
        connection: Any,
        current_project: dict[str, Any],
        current: dict[str, Any],
        prev_shot: dict[str, Any] | None = None,
        *,
        video_model_cache: dict[tuple[str, str], str] | None = None,
        video_audio_cache: dict[tuple[str, str], bool] | None = None,
        asset_rows: Mapping[str, dict[str, Any]] | None = None,
        asset_image_map: Mapping[str, str] | None = None,
        keyframe_shot_nos: Mapping[str, int] | None = None,
        video_map: Mapping[str, dict[str, Any]] | None = None,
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
            self._asset_names(connection, current, asset_rows=asset_rows),
            prev_end_state,
            character_costumes=self._character_costumes(
                connection, current, asset_rows=asset_rows
            ),
            scene_info=self._scene_profile(
                connection, current, asset_rows=asset_rows
            ),
        )
        current["reference_bindings"] = self._compiled_reference_bindings(
            current,
            asset_image_map=asset_image_map,
        )
        labels = self._reference_labels(
            connection,
            current["reference_bindings"],
            asset_rows=asset_rows,
            keyframe_shot_nos=keyframe_shot_nos,
        )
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
            if video_map is not None:
                prev_video = video_map.get(str(prev_shot["id"]))
                has_prev_end_frame = bool(
                    prev_video
                    and prev_video.get("status") == "completed"
                    and prev_video.get("end_frame_path") is not None
                )
            else:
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
            duration_sec=self._preview_video_duration(
                current_project, current["duration_sec"], cache=video_model_cache
            ),
            anchors=video_anchors,
            shot_context=context,
            negative_prompt=current["negative_prompt"],
            director_plan=current.get("director_plan") or None,
            visual_bible=parse_visual_bible(current_project),
            audio_driven=self._video_audio_driven(current_project, cache=video_audio_cache),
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
            try:
                bundle = director_bundle_from_llm(director_plan_value)
            except (ValidationError, ValueError, TypeError) as exc:
                logger.warning(
                    "分镜 %s 导演计划解析失败，已跳过一致性校验：%s",
                    current.get("id") or "",
                    exc,
                )
            else:
                current["consistency_issues"].extend([
                    {
                        "code": issue.code,
                        "severity": issue.severity,
                        "message": issue.message,
                        "details": issue.details,
                    }
                    for issue in validate_shot_consistency(
                        shot={**current, "prop_names": context.get("props") or []},
                        director_plan=bundle.director_plan,
                        timeline=bundle.timeline,
                        dialogue_bindings=bundle.dialogue_bindings,
                        duration_sec=self._preview_video_duration(
                            current_project, current["duration_sec"], cache=video_model_cache
                        ),
                        prev_end_state=prev_end_state,
                        prev_visual_tone=_shot_mod()._prev_plan_visual_tone(prev_shot),
                        camera_policy=get_camera_policy(self.database),
                    )
                ])
    @staticmethod
    def _prompt_guard_signature(current: dict[str, Any], prompt_type: str) -> str:
        values = {field: current.get(field) for field in _shot_mod()._PROMPT_GUARD_FIELDS}
        if prompt_type == "director":
            values["director_plan"] = current.get("director_plan")
        else:
            values[f"{prompt_type}_prompt"] = current.get(f"{prompt_type}_prompt")
            values[f"{prompt_type}_prompt_override"] = current.get(
                f"{prompt_type}_prompt_override"
            )
        return shot_signature(values)
    def _prompt_job_input(
        self,
        current: dict[str, Any],
        prompt_type: str,
        params: dict[str, Any],
        *,
        mode: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "expected_revision": current["revision"],
            "expected_prompt_signature": self._prompt_guard_signature(current, prompt_type),
            "expected_negative_prompt": current["negative_prompt"],
            "expected_status": current["status"],
            "params": params,
        }
        if mode:
            payload["mode"] = mode
        return payload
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
        mode = str(options.get("mode") or "").strip()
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
                mode=mode,
            ),
            depends_on=options.get("depends_on") or None,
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
                "expected_prompt_signature": self._prompt_guard_signature(
                    current, "director"
                ),
                "expected_status": current["status"],
                "params": options.get("params", {}),
            },
            depends_on=options.get("depends_on") or None,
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
                    "expected_prompt_signature": self._prompt_guard_signature(
                        record, "director"
                    ),
                    "expected_status": record["status"],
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
                            mode=(
                                str(options.get("mode") or "").strip()
                                if prompt_type == "video"
                                else ""
                            ),
                        ),
                    }
                )
        return self.jobs.create_batch(items)
    def _current_reference_bindings(
        self,
        current: dict[str, Any],
        *,
        asset_image_map: Mapping[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        bindings: list[dict[str, Any]] = []
        warnings: list[str] = []
        requested = [
            (current.get("scene_asset_id"), "scene_layout"),
            *((item, "character_identity") for item in current["character_ids"]),
            *((item, "prop_identity") for item in current["prop_ids"]),
        ]
        if asset_image_map is not None:
            for asset_id, role in requested:
                if not asset_id:
                    continue
                image_id = asset_image_map.get(str(asset_id))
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
        # 仅在动作明确连续承接（continuous）时自动将上一镜关键帧作为提示词衔接参照
        prev_keyframe = (
            self._prev_keyframe_binding(current)
            if current.get("transition_from_prev") == "continuous"
            else None
        )
        if prev_keyframe:
            # 与 _compiled_reference_bindings 和 queue_keyframe 保持一致：
            # previous_keyframe 放末尾，避免 @Image1/@Image2 编号整体错位。
            prompt_bindings = [*prompt_bindings, prev_keyframe]
            warnings = ["已将上一镜关键帧作为连续性参考注入提示词上下文", *warnings]
        # 注入前后镜衔接信息与可读素材语义摘要，让 LLM 感知剧情节点及资产视觉特征
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
            readable_assets = self._readable_shot_asset_context(
                connection, current, prompt_bindings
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
                    hair = str(profile.get("hair") or "").strip()
                    costume = str(profile.get("costume") or "").strip()
                    main_color = str(
                        profile.get("main_color") or profile.get("color") or ""
                    ).strip()
                    immutable = profile.get("immutable_features")
                    immutable_text = (
                        "、".join(str(x).strip() for x in immutable if str(x).strip())
                        if isinstance(immutable, list)
                        else str(immutable or "").strip()
                    )
                    parts = []
                    if hair:
                        parts.append(f"发型为{hair}")
                    if costume:
                        parts.append(f"服装为{costume}")
                    if main_color:
                        parts.append(f"主色为{main_color}")
                    if immutable_text:
                        parts.append(f"固定特征：{immutable_text}")
                    if parts:
                        char_costume_notes.append(f"{row.name}（{'，'.join(parts)}）")
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n"
            f"{visual_bible_brief(current_project)}"
            + "分镜："
            + json_dumps(
                {key: current.get(key) for key in _shot_mod()._PROMPT_GUARD_FIELDS}
            )
            + f"\n当前参考绑定：{json_dumps(prompt_bindings)}"
            + (f"\n参考素材档案详情：\n{readable_assets}" if readable_assets else "")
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
        # 把诊断反馈给模型自动重写一次，并二次复查校验结果。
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
            post_violations = validate_visual_prompt(
                generated["prompt"],
                style=validator_style,
                path="image_prompt",
            )
            if post_violations:
                post_feedback = "；".join(
                    f"[{item['code']}] {item['message']}" for item in post_violations
                )
                warnings = [*warnings, f"重写后仍存在画风提示（请留意）：{post_feedback}"]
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
        mode = str(input_data.get("mode") or "").strip()
        final_prompt = (
            str(current.get("video_prompt_override") or "").strip()
            or str(current.get("final_video_prompt") or "").strip()
        )
        if final_prompt and mode != "source":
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
        bindings, _ = self._current_reference_bindings(current)
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
            readable_assets = self._readable_shot_asset_context(connection, current, bindings)
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        target_duration = self._preview_video_duration(
            current_project, current["duration_sec"]
        )
        video_user_prompt = (
            f"项目画风：{current_project['style_prompt']}\n"
            f"{visual_bible_brief(current_project)}"
            f"实际时长：{target_duration}\n"
            # 只回传源字段；旧 prompt/negative_prompt 属于历史生成产物，
            # 回传会让“重新生成”锚定在旧文案上，还白白膨胀输入。
            + "分镜："
            + json_dumps(
                {key: current.get(key) for key in _shot_mod()._PROMPT_GUARD_FIELDS}
            )
            + (f"\n参考素材档案详情：\n{readable_assets}" if readable_assets else "")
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
        # 一致性警告自动处置：与图片提示词同口径，越权词自动重写一次并二次复查。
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
        video_warnings: list[str] = []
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
            video_warnings.append(f"已自动重写画风越权提示词：{feedback}")
            post_violations = validate_visual_prompt(
                generated["prompt"],
                style=validator_style,
                path="video_prompt",
            )
            if post_violations:
                post_feedback = "；".join(
                    f"[{item['code']}] {item['message']}" for item in post_violations
                )
                video_warnings.append(f"重写后仍存在画风提示（请留意）：{post_feedback}")
        updated = self._save_generated_prompt(
            current["id"],
            "video",
            input_data,
            expected_revision,
            {
                "video_prompt": generated["prompt"],
                "video_prompt_override": "",
                "director_plan": {},
                "status": "ready",
            },
            generated["negative_prompt"],
        )
        if updated is None:
            return self._skipped_prompt_result(current["id"], generated)
        result_payload: dict[str, Any] = {"shot_id": updated["id"], "prompt": generated}
        if video_warnings:
            result_payload["warnings"] = video_warnings
        return result_payload
    async def handle_director_plan(self, job: dict[str, Any]) -> dict[str, Any]:
        """导演设计层：生成 DirectorPlan + 唯一时间轴 + 对白绑定，写入 director_plan。"""

        current = self.get(job["target_id"])
        current_project = self._project(current["project_id"])
        input_data = json_loads(job.get("input_json"), {})
        expected_revision = self._prompt_expected_revision(input_data, current)
        if (
            "expected_prompt_signature" in input_data
            or expected_revision is not None
        ) and not self._prompt_job_matches(
            input_data, current, "director", expected_revision
        ):
            return self._skipped_prompt_result(current["id"])
        provider, config = self.providers.resolve(kind="text", provider_id=job.get("provider_id"))
        with self.database.engine.connect() as connection:
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
            asset_names = self._asset_names(connection, current)
            scene_info = self._scene_profile(connection, current)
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
        context = shot_template_context(
            current, asset_names, prev_end_state, scene_info=scene_info
        )
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        context_names = {
            key: context.get(key) for key in ("scene_name", "characters", "props")
        }
        effective_duration = float(
            self._preview_video_duration(current_project, current["duration_sec"])
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_director_plan"),
            user_prompt=(
                f"项目画风：{current_project['style_prompt']}\n"
                f"{visual_bible_brief(current_project)}"
                f"实际时长：{effective_duration}\n"
                + "分镜："
                + json_dumps(
                    {key: current.get(key) for key in _shot_mod()._PROMPT_GUARD_FIELDS}
                )
                + f"\n素材名称：{json_dumps(context_names)}"
                + (f"\n场景空间档案：{scene_info}" if scene_info else "")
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
                director_plan=bundle.director_plan,
                timeline=bundle.timeline,
                dialogue_bindings=bundle.dialogue_bindings,
                duration_sec=effective_duration,
                prev_end_state=prev_end_state,
                prev_visual_tone=prev_visual_tone,
                camera_policy=get_camera_policy(self.database),
            )
        ]
        # 导演计划时间轴同样执行画风越权诊断（不阻断落库，暴露 warning 供界面审阅）
        validator_style = {
            "style_prompt": str(current_project.get("style_prompt") or ""),
            **compile_visual_bible(
                current_project.get("style_prompt") or "",
                parse_visual_bible(current_project),
            ).model_dump(),
        }
        timeline_text = "；".join(
            str(seg.action or "") for seg in bundle.timeline if str(seg.action or "").strip()
        )
        for violation in validate_visual_prompt(
            timeline_text,
            style=validator_style,
            path="director_plan.timeline",
        ):
            consistency_issues.append(
                {
                    "code": str(violation.get("code") or "style_violation"),
                    "severity": "warning",
                    "message": str(violation.get("message") or ""),
                    "details": {},
                }
            )
        for _attempt in range(2):
            latest = self.get(current["id"])
            if (
                "expected_prompt_signature" in input_data
                or expected_revision is not None
            ) and not self._prompt_job_matches(
                input_data, latest, "director", expected_revision
            ):
                return self._skipped_prompt_result(current["id"], generated)
            try:
                self.update(
                    current["id"],
                    {"director_plan": generated, "video_prompt_override": ""},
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
            character_costumes = self._character_costumes(connection, current)
            scene_info = self._scene_profile(connection, current)
            # 传入前后镜衔接信息，避免优化时把承接句当作重复描述删除
            prev_data, next_data = self._adjacent_shot_data(
                connection, current["chapter_id"], current["id"]
            )
        prev_end_state = (
            str(prev_data.get("end_state") or prev_data.get("next_hook") or "").strip()
            if prev_data and current.get("transition_from_prev") in {"continuous", "elliptical"}
            else ""
        )
        context = shot_template_context(
            current,
            asset_names,
            prev_end_state=prev_end_state,
            character_costumes=character_costumes,
            scene_info=scene_info,
        )
        effective_duration = float(
            self._preview_video_duration(current_project, current["duration_sec"])
        )
        adjacent_context = self._adjacent_context_text(prev_data, next_data)
        reference_tokens = _shot_mod()._collect_prompt_reference_tokens(original)
        protected = _shot_mod()._reference_token_sentences(original, reference_tokens)
        characters_text = "、".join(
            str(item).strip() for item in (context.get("characters") or []) if str(item).strip()
        )
        props_text = "、".join(
            str(item).strip() for item in (context.get("props") or []) if str(item).strip()
        )
        costume_notes = "；".join(
            f"{name}（{desc}）" for name, desc in character_costumes.items() if desc
        )
        provider, config = self.providers.resolve(
            kind="text",
            provider_id=provider_id or current_project["default_text_provider_id"],
        )
        output = await provider.generate_json(
            system_prompt=load_prompt("shot_video_optimize"),
            user_prompt=(
                f"项目画风：{current_project['style_prompt']}\n{visual_bible_brief(current_project)}"
                f"分镜时长：{effective_duration:g} 秒\n"
                f"场景：{context.get('scene_name', '当前分镜场景')}\n"
                + (f"场景空间档案：{scene_info}\n" if scene_info else "")
                + f"人物：{characters_text or '当前分镜角色'}\n"
                + (f"人物服装锚点：{costume_notes}\n" if costume_notes else "")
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
        issues = _shot_mod()._validate_prompt_reference_identity(
            original, optimized, reference_tokens
        )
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
        optimized = _shot_mod()._reattach_video_style_clauses(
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
                or ("__director_plan__" if record.get("director_plan") else "")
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
                or (
                    bool(item.get("director_plan"))
                    and bool(str(item.get("final_video_prompt") or "").strip())
                )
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
                or str(item.get("final_video_prompt") or "").strip()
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
                # 显式保留最新状态，避免 self.update() 在缺少 status 时默认覆写为 ready。
                changes["status"] = latest["status"]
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
