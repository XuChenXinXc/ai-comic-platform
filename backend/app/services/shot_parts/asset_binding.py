"""分镜提取结果的素材匹配、模糊消歧与落库保存。"""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, insert, select, update

from app.jobs.repository import NON_TERMINAL_STATUSES
from app.models.tables import (
    asset,
    chapter,
    job,
    keyframe_version,
    screenplay,
    shot,
)
from app.schemas import (
    ShotOutput,
)
from app.services.asset_matching import (
    names_match,
    normalize_label,
)
from app.services.errors import bad_request, conflict
from app.services.file_service import FileServiceError
from app.services.prop_utils import is_critical_prop
from app.services.signature_service import (
    screenplay_review_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    new_id,
    utc_now,
)

logger = logging.getLogger(__name__)


def _shot_mod() -> Any:
    from app.services import shot_service as _mod

    return _mod


class _ShotAssetBindingMixin:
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
                        "scene_family": str(profile.get("scene_family") or "").strip(),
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
                for asset_id in _shot_mod().ShotService._match_asset_candidates(lookup, name)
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
            # 两步解耦与精简提示词协议允许模型留空提示词字段；落库时按已冻结结构化字段
            # 生成标准基线描述，确保下游生图/生视频门禁与前端可执行态始终可用。
            if not str(item.get("image_prompt") or "").strip():
                shot_type = str(item.get("shot_type") or "").strip()
                camera_angle = str(item.get("camera_angle") or "").strip()
                framing = "，".join(part for part in (shot_type, camera_angle) if part)
                start_desc = (
                    str(item.get("start_state") or "").strip()
                    or str(item.get("frame_description") or "").strip()
                )
                item["image_prompt"] = (
                    f"{framing}，{start_desc}"
                    if framing and start_desc
                    else (start_desc or framing)
                )
            if not str(item.get("video_prompt") or "").strip():
                duration_val = int(float(item.get("duration_sec") or 6))
                act_desc = str(item.get("action") or "").strip()
                cam_desc = str(item.get("camera_move") or "").strip()
                # 不将 end_state 直接拼入基线 video_prompt，避免绕过 end_state_warning() 姿态质检
                body = "，".join(
                    part
                    for part in (
                        act_desc,
                        f"镜头{cam_desc}" if cam_desc and cam_desc != "固定" else "",
                    )
                    if part
                )
                item["video_prompt"] = (
                    f"0-{duration_val}秒：{body}"
                    if body
                    else f"0-{duration_val}秒：画面保持稳定过渡。"
                )
            if not str(item.get("negative_prompt") or "").strip():
                item["negative_prompt"] = (
                    "身份漂移，服装变化，多余人物，肢体畸形，文字，水印"
                )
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
                    raise _shot_mod()._ShotExtractionCancelled("分镜提取任务已终止，取消保存")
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
                for key in _shot_mod()._SIGNATURE_FIELDS:
                    column = _shot_mod()._JSON_FIELDS.get(key, key)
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
                _shot_mod().file_service.delete_file(project_id, path)
            except (FileServiceError, OSError) as exc:
                logger.warning("覆盖分镜后删除废弃媒体文件失败：%s（%s）", path, exc)
        return {
            "shot_ids": saved_ids,
            "count": len(saved_ids),
            "warnings": [*(quality_warnings or []), *binding_warnings],
        }
