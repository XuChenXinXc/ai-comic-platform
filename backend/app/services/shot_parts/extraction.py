"""分镜提取编排、剧情覆盖校验修复、节拍拆合与密度控制。"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any

from pydantic import ValidationError
from sqlalchemy import or_, select

from app.models.tables import (
    job,
    screenplay,
    shot,
)
from app.prompts import load_prompt
from app.providers.text.parameters import text_task_params
from app.schemas import (
    MAX_SHOT_DURATION_SEC,
    MIN_SHOT_DURATION_SEC,
    ScreenplayDialogue,
    ShotBeatPlanOutput,
    ShotExtractionOutput,
    ShotOutput,
    ShotReviewPatchOutput,
    ShotStagingOutput,
    StoryReviewOutput,
)
from app.services.asset_matching import (
    normalize_label,
    scene_bracket_equivalent,
)
from app.services.asset_service import AssetService
from app.services.errors import ServiceError, bad_request, conflict, not_found
from app.services.prop_utils import is_critical_prop
from app.services.shot_visibility import (
    PRIMARY_VISUAL_FIELDS,
    is_offscreen_position,
    is_visible_mention,
    reconcile_visible_characters,
)
from app.services.signature_service import (
    calculate_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)


def _shot_mod() -> Any:
    from app.services import shot_service as _mod

    return _mod


class _ShotExtractionMixin:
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
            for _round in range(_shot_mod()._MAX_MISSING_REFILL_ROUNDS):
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
        except _shot_mod()._ShotExtractionCancelled:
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
        raw_scene_characters = [
            str(c).strip()
            for c in scene.get("characters") or []
            if str(c).strip()
        ]
        for d in scene.get("dialogue") or []:
            if isinstance(d, dict) and d.get("speaker"):
                sp = str(d["speaker"]).strip()
                if sp:
                    raw_scene_characters.append(sp)
        scene_characters_cf = {c.casefold() for c in raw_scene_characters}
        scene_characters_norm = {
            norm for norm in (normalize_label(c) for c in raw_scene_characters) if norm
        }
        scene_props = {
            str(p).strip().casefold()
            for p in scene.get("props") or []
            if str(p).strip()
        }
        # 剧本 props 会被通用词库清洗，仅按 props 剪枝会让已在对白/旁白/动作中
        # 提及的已建档核心道具不可见；正文扫描一并覆盖 dialogue 与 narration。
        dialogue_text = " ".join(
            str(d.get("text") or "")
            for d in scene.get("dialogue") or []
            if isinstance(d, dict)
        )
        narration_text = " ".join(str(n) for n in scene.get("narration") or [])
        scene_narrative = normalize_label(
            " ".join(
                [
                    *(
                        str(scene.get(field) or "")
                        for field in ("action", "start_state", "objective", "transition_to_next")
                    ),
                    dialogue_text,
                    narration_text,
                ]
            )
        )
        transition_action_norm = normalize_label(
            f"{scene.get('action') or ''} {scene.get('transition_to_next') or ''}"
        )

        relevant: list[dict[str, Any]] = []
        matched_scene_ids: set[str] = set()
        matched_families: set[str] = set()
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
                    matched_key = str(item.get("id") or f"scene:{name_cf}")
                    matched_scene_ids.add(matched_key)
                    family = str(
                        item.get("scene_family")
                        or (item.get("profile") or {}).get("scene_family")
                        or ""
                    ).strip()
                    if family:
                        matched_families.add(family)
            elif atype == "character":
                if any(
                    n in scene_characters_cf
                    or any(
                        (len(n) >= 2 and len(sc) >= 2 and (sc in n or n in sc))
                        for sc in scene_characters_cf
                    )
                    or (
                        (n_norm := normalize_label(n))
                        and (
                            n_norm in scene_characters_norm
                            or any(
                                len(n_norm) >= 2
                                and len(sc_norm) >= 2
                                and (sc_norm in n_norm or n_norm in sc_norm)
                                for sc_norm in scene_characters_norm
                            )
                        )
                    )
                    for n in all_names
                ):
                    relevant.append(item)
            elif atype == "prop":
                if any(
                    n in scene_props
                    or any(
                        len(n) >= 2 and len(sp) >= 2 and (sp in n or n in sp)
                        for sp in scene_props
                    )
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

        if matched_families and transition_action_norm:
            for item in asset_catalog:
                if item.get("asset_type") != "scene":
                    continue
                item_key = str(
                    item.get("id") or f"scene:{str(item.get('name') or '').strip().casefold()}"
                )
                if item_key in matched_scene_ids:
                    continue
                family = str(
                    item.get("scene_family")
                    or (item.get("profile") or {}).get("scene_family")
                    or ""
                ).strip()
                if family not in matched_families:
                    continue
                raw_names = [
                    str(item.get("name") or "").strip(),
                    *(str(a).strip() for a in item.get("aliases") or [] if str(a).strip()),
                ]
                if any(
                    len(label) >= 2 and label in transition_action_norm
                    for label in (normalize_label(n) for n in raw_names)
                ):
                    relevant.append(item)
                    matched_scene_ids.add(item_key)

        # 保底机制：若某类资产未匹配到任何项（例如新场景或新角色），回退全量该类型
        if not any(item["asset_type"] == "scene" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "scene")
        if not any(item["asset_type"] == "character" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "character")
        if scene_props and not any(item["asset_type"] == "prop" for item in relevant):
            relevant.extend(item for item in asset_catalog if item["asset_type"] == "prop")

        return relevant
    @staticmethod
    def _should_use_staged_extraction(
        provider: Any,
        params: Mapping[str, Any] | None = None,
    ) -> bool:
        """判断是否启用两步解耦分镜提取（Stage 1 剧情拆镜 → Stage 2 画面调度绑定）。"""
        explicit = str((params or {}).get("extraction_mode") or "").strip().lower()
        if explicit == "staged":
            return True
        if explicit == "single":
            return False
        return bool(getattr(provider, "supports_staged_extraction", False))

    @staticmethod
    def _supports_review_patch(
        provider: Any,
        params: Mapping[str, Any] | None = None,
    ) -> bool:
        """判断当前 Provider 是否支持外科手术式复核补丁（ShotReviewPatchOutput）。"""
        explicit = (params or {}).get("review_patch")
        if explicit is False:
            return False
        if explicit is True:
            return True
        return bool(getattr(provider, "supports_review_patch", False))

    @staticmethod
    def _merge_beat_and_staging(
        beats: list[dict[str, Any]],
        stagings: list[dict[str, Any]],
        scene: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """把 Stage 1 冻结的剧情骨架与 Stage 2 的调度/可见性绑定合并成标准分镜。"""
        scene_no = int(scene.get("scene_no") or 0)
        authoritative_scene_name = str(scene.get("scene_name") or "").strip()
        by_no: dict[int, dict[str, Any]] = {}
        for item in stagings:
            try:
                no = int(item.get("shot_no") or 0)
            except (TypeError, ValueError):
                no = 0
            if no and no not in by_no:
                by_no[no] = item
        merged: list[dict[str, Any]] = []
        for idx, beat in enumerate(beats, start=1):
            shot_no = int(beat.get("shot_no") or idx)
            stage = by_no.get(shot_no) or (
                stagings[idx - 1] if idx - 1 < len(stagings) else {}
            )
            combined = {
                "shot_no": shot_no,
                "scene_no": scene_no,
                "source_ref": str(beat.get("source_ref") or ""),
                "coverage_refs": list(beat.get("coverage_refs") or []),
                "scene_name": authoritative_scene_name or str(beat.get("scene_name") or ""),
                "scene_asset_id": "",
                "character_names": list(stage.get("character_names") or []),
                "off_screen_characters": list(stage.get("off_screen_characters") or []),
                "character_asset_ids": [],
                "prop_names": list(stage.get("prop_names") or []),
                "prop_asset_ids": [],
                "missing_assets": list(stage.get("missing_assets") or []),
                "positions": list(stage.get("positions") or []),
                "start_state": str(beat.get("start_state") or ""),
                "action": str(beat.get("action") or ""),
                "expressions": list(stage.get("expressions") or []),
                "dialogue": list(beat.get("dialogue") or []),
                "dialogue_refs": list(beat.get("dialogue_refs") or []),
                "narration": str(beat.get("narration") or ""),
                "shot_type": str(stage.get("shot_type") or "中景"),
                "camera_angle": str(stage.get("camera_angle") or "平视"),
                "camera_move": str(stage.get("camera_move") or ""),
                "duration_sec": int(beat.get("duration_sec") or 6),
                "end_state": str(beat.get("end_state") or ""),
                "next_hook": str(beat.get("next_hook") or ""),
                "transition_from_prev": str(
                    beat.get("transition_from_prev") or "scene_change"
                ),
                "frame_description": "",
                "image_prompt": "",
                "video_prompt": "",
                "negative_prompt": "",
            }
            merged.append(combined)
        return merged

    async def _generate_scene_shots_staged(
        self,
        provider: Any,
        config: dict[str, Any],
        user_params: dict[str, Any],
        scene: dict[str, Any],
        beat_prompt: str,
        relevant_catalog: list[dict[str, Any]],
        current_project: dict[str, Any],
        previous_generated: dict[str, Any] | None,
        job_id: str | None,
        progress: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """两步解耦分镜提取：Stage 1 专注剧情节拍拆镜，Stage 2 专注可见性、站位与素材绑定。"""
        scene_no = int(scene.get("scene_no") or 0)
        beat_params = text_task_params(
            ShotBeatPlanOutput, config.get("params", {}), user_params
        )
        staging_params = text_task_params(
            ShotStagingOutput, config.get("params", {}), user_params
        )
        candidate_beat_prompt = beat_prompt
        beats: list[dict[str, Any]] = []
        continuity_notes: list[str] = []
        auto_merge_notes: list[dict[str, Any]] = []
        coverage_repairs: list[dict[str, Any]] = []
        coverage_warnings: list[dict[str, Any]] = []
        scene_name_repaired = False
        dialogue_repaired = False
        story_repaired = False
        beat_repaired = False

        # ── Stage 1：剧情节拍拆镜与物理连续性规划 ──
        for attempt in range(_shot_mod()._COVERAGE_REPAIR_MAX_ATTEMPTS):
            try:
                try:
                    beat_output = await provider.generate_json(
                        system_prompt=load_prompt("shot_beat_plan"),
                        user_prompt=candidate_beat_prompt,
                        schema=ShotBeatPlanOutput,
                        params=beat_params,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"场次 {scene_no} 剧情拆镜（Stage 1）失败：{sanitize_error_message(exc)}"
                    ) from exc
                self._raise_if_job_cancelled(job_id)
                beats = [item.model_dump(mode="json") for item in beat_output.shots]
                self._restore_dialogue_refs(scene, beats)
                scene_name_repaired = False
                authoritative_scene_name = str(scene.get("scene_name") or "").strip()
                for item in beats:
                    item["scene_no"] = scene_no
                    if str(item.get("scene_name") or "").strip() != authoritative_scene_name:
                        scene_name_repaired = True
                    item["scene_name"] = authoritative_scene_name
                dialogue_repaired = self._synchronize_dialogue_with_source(
                    scene, beats, allow_missing=True
                )
                unsafe_splits = [
                    current
                    for current in beats
                    if ShotOutput.dialogue_char_count(current.get("dialogue", []))
                    > ShotOutput.dialogue_capacity_for(
                        MAX_SHOT_DURATION_SEC, current.get("action")
                    )
                    and not self._can_split_dialogue_without_action(current)
                ]
                if unsafe_splits:
                    raise conflict(
                        "对白超限：含动作镜头最多容纳24字对白，纯对白镜头最多37字；"
                        "请拆分台词并保持原文逐字完整，不可逆动作只能发生一次，"
                        "不得省略实际起止状态"
                    )
                beats = self._split_dialogue_shots(beats)
                beats = self._auto_extend_dialogue_shots(beats)
                continuity_notes = self._validate_extracted_continuity(
                    beats, previous_shot=previous_generated
                )
                beats, auto_merge_notes = self._auto_merge_dense_shots(beats, scenes=[scene])
                story_repaired = self._synchronize_scene_story_fields(scene, beats)
                self._synchronize_structured_coverage(scene, beats)
                beats = self._split_narration_shots(beats)
                beats = self._auto_extend_narration_shots(beats)
                coverage_repairs = self._repair_scene_action_coverage(scene, beats)
                coverage_warnings = self._validate_scene_coverage(scene, beats)
                self._validate_extracted_dialogue_capacity(beats)
                if not beats:
                    raise conflict(
                        f"场次 {scene_no} 未提取到分镜骨架，已中止整批提取，避免覆盖旧分镜"
                    )
                beat_repaired = attempt > 0
                break
            except ServiceError as exc:
                coverage_error = exc.detail.startswith(f"场次 {scene_no} 剧情覆盖校验失败")
                max_attempts = (
                    _shot_mod()._COVERAGE_REPAIR_MAX_ATTEMPTS if coverage_error else 2
                )
                if attempt + 1 >= max_attempts:
                    raise
                coverage_repair = (
                    self._build_coverage_repair_requirements(scene, beats)
                    if coverage_error
                    else ""
                )
                candidate_beat_prompt = (
                    beat_prompt
                    + "\n\n【本场上一候选剧情骨架】\n"
                    + json_dumps(beats)
                    + "\n\n【必须修正的具体校验错误】\n"
                    + exc.detail
                    + (f"\n\n{coverage_repair}" if coverage_repair else "")
                    + "\n只修正本场剧情骨架，返回完整分镜；保留原文动作、对白和人物关系。"
                    "continuous 的 start_state 必须逐字承接上一镜 end_state。"
                )
                progress(
                    f"正在局部修正场次 {scene_no} 的"
                    + ("剧情覆盖问题" if coverage_error else "拆镜连续性问题")
                )

        # ── Stage 2：基于冻结剧情骨架执行画面可见性判定、站位表情与素材绑定 ──
        progress(f"正在规划场次 {scene_no} 的人物可见性与画面调度（Stage 2）")
        frozen_beats_payload = [
            {
                "shot_no": item["shot_no"],
                "scene_no": item["scene_no"],
                "scene_name": item["scene_name"],
                "duration_sec": item["duration_sec"],
                "transition_from_prev": item.get("transition_from_prev", "scene_change"),
                "start_state": item.get("start_state", ""),
                "action": item.get("action", ""),
                "end_state": item.get("end_state", ""),
                "dialogue": item.get("dialogue", []),
                "narration": item.get("narration", ""),
            }
            for item in beats
        ]
        asset_lookup = self._asset_lookup(current_project["id"])
        scene_unmatched_note = ""
        if self._unmatched_scene_names([scene], asset_lookup):
            scene_unmatched_note = (
                f"\n注意：场次 {scene_no} 的场景「{scene.get('scene_name', '')}」未建档，"
                '请在 `missing_assets` 中报告缺失场景（`asset_type="scene"`），'
                "不得绑定近似场景。\n"
            )
        prev_staging_context = ""
        if previous_generated is not None:
            prev_payload = json_dumps(
                {
                    "scene_name": previous_generated.get("scene_name") or "",
                    "character_names": previous_generated.get("character_names") or [],
                    "off_screen_characters": (
                        previous_generated.get("off_screen_characters") or []
                    ),
                    "prop_names": previous_generated.get("prop_names") or [],
                    "positions": previous_generated.get("positions") or [],
                    "end_state": previous_generated.get("end_state") or "",
                }
            )
            prev_staging_context = (
                "\n【上一镜画面调度承接（continuous 首镜须延续左右轴线、在画角色与持物）】\n"
                f"{prev_payload}\n"
            )
        project_ratio = str(current_project.get("aspect_ratio") or "16:9").strip() or "16:9"
        base_staging_prompt = (
            f"项目画幅：{project_ratio}\n"
            f"目标场次：{scene_no}（{scene.get('scene_name', '')}）\n"
            f"剧本本场声明角色：{json_dumps(scene.get('characters') or [])}\n"
            f"剧本本场声明关键道具：{json_dumps(scene.get('props') or [])}\n"
            "本场可用素材目录（不含数据库 ID，只按名称选择）：\n"
            f"{json_dumps(relevant_catalog)}\n"
            f"{scene_unmatched_note}"
            f"{prev_staging_context}"
            "【已冻结的本场逐镜剧情骨架（只读，禁止改写剧情）】\n"
            f"{json_dumps(frozen_beats_payload)}\n\n"
            "请为上述每个 shot_no 逐一判定：谁真正入画（character_names）、"
            "谁仅被提及/画外/已离场/所有格归属（off_screen_characters）、"
            "画内站位/朝向/视线/表情、可见关键道具与镜头语言。"
        )
        candidate_staging_prompt = base_staging_prompt
        shots: list[dict[str, Any]] = []
        for stage_attempt in range(2):
            try:
                try:
                    staging_output = await provider.generate_json(
                        system_prompt=load_prompt("shot_staging"),
                        user_prompt=candidate_staging_prompt,
                        schema=ShotStagingOutput,
                        params=staging_params,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"场次 {scene_no} 画面调度绑定（Stage 2）失败："
                        f"{sanitize_error_message(exc)}"
                    ) from exc
                self._raise_if_job_cancelled(job_id)
                stagings = [item.model_dump(mode="json") for item in staging_output.stagings]
                shots = self._merge_beat_and_staging(beats, stagings, scene)
                self._synchronize_shot_character_names(shots)
                self._synchronize_named_asset_mentions(shots, asset_lookup)
                self._validate_scene_named_assets(scene, shots, current_project["id"])
                self._validate_extracted_prompt_contract(shots)
                break
            except ServiceError as exc:
                if stage_attempt >= 1:
                    raise
                candidate_staging_prompt = (
                    base_staging_prompt
                    + "\n\n【上一轮调度绑定存在以下问题，请定向修正】\n"
                    + exc.detail
                    + "\n请保持所有 shot_no 一一对应，确保剧本明确出镜角色与关键道具"
                    "在对应镜头正确绑定，"
                    "同时保持已离场/画外/所有格角色仅列入 off_screen_characters。"
                )
                progress(f"正在局部修正场次 {scene_no} 的画面绑定问题")

        chunk_warnings: list[dict[str, Any]] = []
        chunk_warnings.extend(
            {"scene_no": scene_no, "message": message} for message in continuity_notes
        )
        chunk_warnings.extend(coverage_repairs)
        chunk_warnings.extend(coverage_warnings)
        chunk_warnings.extend(self._validate_scene_shot_density([scene], shots))
        chunk_warnings.extend(self._quality_warnings_for_shots(shots))
        chunk_warnings.extend(auto_merge_notes)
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
                    "message": "模型未为本场全部对白指定镜头，已按镜头顺序补充分配剧本原文对白",
                }
            )
        if story_repaired:
            chunk_warnings.append(
                {
                    "scene_no": scene_no,
                    "message": "模型遗漏或改写了剧本旁白/场间衔接，已按确认剧本原文恢复",
                }
            )
        for shot_data in shots:
            shot_data["source_ref"] = ",".join(shot_data.get("coverage_refs") or [])
        if beat_repaired:
            chunk_warnings.append(
                {
                    "scene_no": scene_no,
                    "message": "本场初次拆镜校验未通过，已按具体错误局部修正并重新校验",
                }
            )
        return shots, chunk_warnings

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
        for scene_attempt in range(_shot_mod()._COVERAGE_REPAIR_MAX_ATTEMPTS):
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
                shots = self._split_narration_shots(shots)
                shots = self._auto_extend_narration_shots(shots)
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
                    _shot_mod()._COVERAGE_REPAIR_MAX_ATTEMPTS if coverage_error else 2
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
                "id": item["id"],
                "asset_type": item["asset_type"],
                "name": item["name"],
                "aliases": item.get("aliases", []),
                "scene_family": item.get("scene_family", ""),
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
                        "end_state", "character_names", "off_screen_characters",
                    )
                }
                if previous
                else None
            )
            use_staged = self._should_use_staged_extraction(provider, input_data.get("params", {}))
            return calculate_signature(
                "visible-characters-v3-staged" if use_staged else "visible-characters-v3-single",
                content_raw,
                input_data.get("expected_shots"),
                load_prompt("shot_beat_plan") if use_staged else load_prompt("shot_extract"),
                load_prompt("shot_staging") if use_staged else "",
                load_prompt("shot_review_patch"),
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

        def build_beat_prompt(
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
                    "\n上一镜实际生成状态（优先级高于概括，必须据此承接；"
                    "已在上一场或上一镜演完的不可逆动作不得重复执行）："
                    f"\n- 上一镜动作：{previous_generated.get('action') or ''}"
                    f"\n- end_state：{previous_generated.get('end_state') or ''}"
                    f"\n- next_hook：{previous_generated.get('next_hook') or ''}"
                    f"\n- 场景：{previous_generated.get('scene_name') or ''}"
                    f"\n- 在画角色：{json_dumps(previous_generated.get('character_names') or [])}"
                    "\n- 已离场/画外角色："
                    f"{json_dumps(previous_generated.get('off_screen_characters') or [])}"
                )
            scene_meta = json_dumps({
                "title": screenplay_content.get("title", ""),
                "logline": screenplay_content.get("logline", ""),
                "scene_no": scene_no,
                "scene_name": scene.get("scene_name", ""),
                "time_weather": scene.get("time_weather", ""),
                "characters": scene.get("characters") or [],
                "props": scene.get("props") or [],
                "emotion": scene.get("emotion", ""),
                "objective": scene.get("objective", ""),
                "transition_to_next": scene.get("transition_to_next", ""),
            })
            dialogue_block = (
                "对白包（每包总计不超过24字；每镜最多一个 dialogue_ref，不重抄台词）：\n"
                f"{json_dumps(dialogue_fragments)}\n"
                if dialogue_fragments
                else f"对白原文（必须逐字复制）：{json_dumps(scene.get('dialogue', []))}\n"
            )
            return (
                f"来源类型：{source_type}\n"
                f"范围：Stage 1 剧情节拍拆镜（全章共 {len(scenes)} 场，只处理目标场次）\n"
                f"目标场次：{scene_no}\n"
                f"{self._build_shot_budget_table([scene])}\n"
                "本场元信息：\n"
                f"{scene_meta}\n"
                "本场剧情覆盖节拍（权威原文，每项至少由一个分镜的 coverage_refs 引用）：\n"
                f"{json_dumps(coverage_items)}\n"
                f"{dialogue_block}"
                f"旁白原文（只能从这里取）：{json_dumps(scene.get('narration', []))}"
                f"{continuity_context}\n"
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
                    "\n上一镜实际生成状态（优先级高于概括，必须据此承接；"
                    "已在上一场或上一镜演完的不可逆动作如取出物品或走近某人，本场首镜不得重复执行）："
                    f"\n- 上一镜动作：{previous_generated.get('action') or ''}"
                    f"\n- end_state：{previous_generated.get('end_state') or ''}"
                    f"\n- next_hook：{previous_generated.get('next_hook') or ''}"
                    f"\n- 场景：{previous_generated.get('scene_name') or ''}"
                    f"\n- 角色：{json_dumps(previous_generated.get('character_names') or [])}"
                    f"\n- 关键物品：{json_dumps(previous_generated.get('prop_names') or [])}"
                )
            raw_relevant_catalog = self._scene_relevant_assets(scene, prompt_asset_catalog)
            relevant_catalog = [
                {k: v for k, v in item.items() if k not in {"id", "scene_family"}}
                for item in raw_relevant_catalog
            ]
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
                "2. 道具全镜一致标注：剧本 props 已声明的道具、以及承担跨镜外观一致性"
                "或特写交互的道具，"
                "必须在该镜及相邻特写镜的 prop_names 中保持一致登记"
                "（纯背景一次性消耗杂物除外），"
                "严禁在同一道具的相邻/特写镜头中一镜登记而另一镜留空。\n"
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
                asset_lookup = self._asset_lookup(current_project["id"])
                # 前置确定性守卫：送审前先收口所有镜内三元组可见性与画外角色，消灭明显机械冲突
                self._apply_pre_review_guards(batch_shots, asset_lookup)
                progress(
                    "正在复核场次 " + "、".join(str(item["scene_no"]) for item in source_scenes)
                )

                async def _run_scene_regeneration_repair(exc: ServiceError) -> None:
                    nonlocal batch_shots
                    exc_data = getattr(exc, "data", None) or {}
                    affected: set[int] = set()
                    for scene_value in exc_data.get("affected_scenes") or []:
                        try:
                            affected.add(int(scene_value))
                        except (TypeError, ValueError):
                            pass
                    raw_refs = [*list(exc_data.get("blocking_refs") or []), exc.detail]
                    for raw_text in raw_refs:
                        for value in re.findall(r"(?:shot:|镜头\s*|第\s*)(\d+)", str(raw_text)):
                            index = int(value) - 1
                            if 0 <= index < len(batch_shots):
                                affected.add(batch_shots[index]["scene_no"])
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
                    findings_detail = exc_data.get("findings") or []
                    findings_text = (
                        f"\n【复核定位明细】\n{json_dumps(findings_detail)}"
                        if findings_detail
                        else ""
                    )
                    prev_end_changed = False
                    for offset, entry in enumerate(pending_reviews[first_affected:]):
                        entry_scene_no = int(entry["scene"].get("scene_no") or 0)
                        if offset > 0 and entry_scene_no not in affected and not prev_end_changed:
                            entry["previous"] = previous
                            previous = entry["shots"][-1]
                            continue
                        old_end_state = str(entry["shots"][-1].get("end_state") or "")
                        progress(f"正在局部修正复核指出的场次 {entry_scene_no}")
                        scene_prompt = build_scene_prompt(
                            entry["scene"], previous, entry["previous_scene"],
                        )
                        entry["prompt"] = (
                            build_beat_prompt(
                                entry["scene"], previous, entry["previous_scene"],
                            )
                            if self._should_use_staged_extraction(
                                provider, input_data.get("params", {})
                            )
                            else scene_prompt
                        )
                        repair_prompt = (
                            scene_prompt
                            + "\n\n【本批剧情复核问题】\n"
                            + exc.detail
                            + findings_text
                            + "\n【本场待修正镜头】\n"
                            + json_dumps(entry["shots"])
                            + "\n【本次实际前镜，衔接以此为准】\n"
                            + json_dumps(previous or {})
                            + "\n仅修正本场的真实错误，保留全部原文动作、对白与物理因果。"
                            "若问题指出某角色已离场/不可见/画外却出现在 character_names，"
                            "必须移入 off_screen_characters 并从 "
                            "character_names/positions/expressions 删除。"
                            "若问题指出 next_hook、end_state 或某镜 action 重复了前序镜头或前场"
                            "已经执行完毕的不可逆动作，必须删除重复动作描述，末镜 next_hook 只保留"
                            "结束时刻之后真正未发生的下一镜或下一场承接起点。"
                            "屏幕文字不作为人物入画证据；屏幕特写与面部表情需要分镜表达。"
                        )
                        regen_params = text_task_params(
                            ShotExtractionOutput,
                            config["params"],
                            {**input_data.get("params", {}), "reasoning_effort": "high"},
                        )
                        repaired, repair_notes = await self._generate_scene_shots(
                            provider,
                            regen_params,
                            entry["scene"],
                            repair_prompt,
                            current_project,
                            previous,
                            job.get("id"),
                            progress,
                        )
                        entry["shots"], entry["warnings"] = repaired, repair_notes
                        entry["previous"] = previous
                        prev_end_changed = (
                            str(repaired[-1].get("end_state") or "") != old_end_state
                        )
                        previous = repaired[-1]
                    batch_shots = [item for entry in pending_reviews for item in entry["shots"]]
                    all_shots[:] = prefix_shots + batch_shots
                    all_warnings[:] = prefix_warnings + [
                        item for entry in pending_reviews for item in entry["warnings"]
                    ]

                notes: list[dict[str, Any]] = []
                max_review_repairs = (
                    2 if self._supports_review_patch(provider, input_data.get("params", {})) else 1
                )
                for review_round in range(max_review_repairs + 1):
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
                        break
                    except ServiceError as exc:
                        if (
                            not exc.detail.startswith("分镜剧情复核未通过")
                            or review_round >= max_review_repairs
                        ):
                            raise
                        exc_data = getattr(exc, "data", None) or {}
                        findings = list(exc_data.get("findings") or [])
                        # 第一轮优先走外科手术式单镜 Patch（不推倒整场重生成，避免修 A 坏 B）
                        if review_round == 0 and self._can_apply_surgical_patch(
                            findings,
                            batch_shots,
                            provider,
                            input_data.get("params", {}),
                        ):
                            progress("正在按复核定位执行单镜外科手术式局部修补")
                            patched = await self._try_surgical_review_patch(
                                provider=provider,
                                config=config,
                                user_params=input_data.get("params", {}),
                                source=source,
                                pending_reviews=pending_reviews,
                                batch_shots=batch_shots,
                                findings=findings,
                                issue_summary=exc.detail,
                                asset_lookup=asset_lookup,
                                previous=pending_reviews[0]["previous"],
                                following=following,
                            )
                            if patched:
                                batch_shots = [
                                    item for entry in pending_reviews for item in entry["shots"]
                                ]
                                all_shots[-len(batch_shots) :] = batch_shots
                                all_warnings[pending_reviews[0]["warning_offset"] :] = [
                                    item for entry in pending_reviews for item in entry["warnings"]
                                ]
                                continue
                        # Patch 不适用或 Patch 后仍存在结构问题时，降级精准单场局部重规划
                        await _run_scene_regeneration_repair(exc)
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
            use_staged_pipeline = self._should_use_staged_extraction(
                provider, input_data.get("params", {})
            )
            for scene_index, scene in enumerate(scene_chunks, start=1):
                self._raise_if_job_cancelled(job.get("id"))
                scene_no = int(scene.get("scene_no") or 0)
                previous_generated = all_shots[-1] if all_shots else batch_predecessor
                scene_prompt = (
                    build_beat_prompt(scene, previous_generated, prev_scene)
                    if use_staged_pipeline
                    else build_scene_prompt(scene, previous_generated, prev_scene)
                )
                shot_params = text_task_params(
                    ShotBeatPlanOutput if use_staged_pipeline else ShotExtractionOutput,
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
                        # 复核上一批时若局部重写了上一镜，必须用最新前镜重算 checkpoint_key。
                        refreshed_prev = all_shots[-1] if all_shots else batch_predecessor
                        refreshed_prompt = (
                            build_beat_prompt(scene, refreshed_prev, prev_scene)
                            if use_staged_pipeline
                            else build_scene_prompt(scene, refreshed_prev, prev_scene)
                        )
                        refreshed_key = scene_checkpoint_key(
                            refreshed_prompt, shot_params, refreshed_prev,
                        )
                        if refreshed_key == checkpoint_key:
                            for current in cached_shots:
                                current["scene_asset_id"] = ""
                                current["character_asset_ids"] = []
                                current["prop_asset_ids"] = []
                            all_shots.extend(cached_shots)
                            all_warnings.extend(deepcopy(checkpoint.get("warnings", [])))
                            prev_scene = scene
                            reviewed_count = scene_index
                            progress(
                                f"复用已通过复核的场次 {scene_no}（{scene_index}/{total_scenes}）"
                            )
                            continue
                        scene_prompt = refreshed_prompt
                        checkpoint_key = refreshed_key
                progress(f"正在生成场次 {scene_no}（{scene_index}/{total_scenes}）")
                if use_staged_pipeline:
                    raw_relevant_catalog = self._scene_relevant_assets(scene, prompt_asset_catalog)
                    relevant_catalog = [
                        {k: v for k, v in item.items() if k not in {"id", "scene_family"}}
                        for item in raw_relevant_catalog
                    ]
                    shots, chunk_warnings = await self._generate_scene_shots_staged(
                        provider,
                        config,
                        input_data.get("params", {}),
                        scene,
                        scene_prompt,
                        relevant_catalog,
                        current_project,
                        previous_generated,
                        job.get("id"),
                        progress,
                    )
                else:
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
                all_shots = self._split_narration_shots(all_shots)
                all_shots = self._auto_extend_narration_shots(all_shots)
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
        empty_noise_fields = {
            "frame_description",
            "image_prompt",
            "video_prompt",
            "negative_prompt",
            "scene_asset_id",
            "character_asset_ids",
            "prop_asset_ids",
        }
        items = []
        for index, current in enumerate(shots, start=1):
            compact_shot = {
                key: value
                for key, value in current.items()
                if not (key in empty_noise_fields and not value)
            }
            compact_shot["shot_no"] = index
            items.append({"ref": f"shot:{index}", "shot": compact_shot})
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
            blocking_findings: list[Any] = []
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
                blocking_findings.append(finding)

            if blocking_issues:
                raise ServiceError(
                    409,
                    "分镜剧情复核未通过：" + "；".join(blocking_issues),
                    data={
                        "affected_scenes": sorted(
                            {int(item.scene_no) for item in blocking_findings if item.scene_no}
                        ),
                        "blocking_refs": sorted(
                            {str(item.ref) for item in blocking_findings if item.ref}
                        ),
                        "findings": [item.model_dump(mode="json") for item in blocking_findings],
                    },
                )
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
    def _can_apply_surgical_patch(
        self,
        findings: list[dict[str, Any]],
        batch_shots: list[dict[str, Any]],
        provider: Any,
        params: Mapping[str, Any] | None = None,
    ) -> bool:
        """判断复核错误是否适合采用单镜外科手术式 Patch（而非整场重生成）。"""
        if not self._supports_review_patch(provider, params):
            return False
        if not findings or not batch_shots:
            return False
        for item in findings:
            if not isinstance(item, Mapping):
                return False
            # 遗漏剧情节拍与说话人归属错误（Patch 不改 dialogue）交由单场重规划更稳妥
            if item.get("kind") in {"missing", "speaker"}:
                return False
            ref = str(item.get("ref") or "")
            match = re.fullmatch(r"shot:(\d+)", ref)
            if not match:
                return False
            idx = int(match.group(1)) - 1
            if idx < 0 or idx >= len(batch_shots):
                return False
        return True

    def _apply_pre_review_guards(
        self,
        shots: list[dict[str, Any]],
        asset_lookup: dict[str, dict[str, Any]],
    ) -> None:
        """送交 LLM 剧情复核前的前置确定性不变量自净（零延迟消除镜内可见性矛盾）。"""
        character_lookup = asset_lookup["character"]
        aliases = self._character_aliases(character_lookup)
        for shot_data in shots:
            removed = reconcile_visible_characters(shot_data, aliases)
            if removed:
                removed_ids = {
                    asset_id
                    for asset_id, name in character_lookup["names"].items()
                    if name in removed
                }
                shot_data["character_asset_ids"] = [
                    asset_id
                    for asset_id in shot_data.get("character_asset_ids") or []
                    if asset_id not in removed_ids
                ]

    async def _try_surgical_review_patch(
        self,
        *,
        provider: Any,
        config: dict[str, Any],
        user_params: dict[str, Any],
        source: dict[str, Any],
        pending_reviews: list[dict[str, Any]],
        batch_shots: list[dict[str, Any]],
        findings: list[dict[str, Any]],
        issue_summary: str,
        asset_lookup: dict[str, dict[str, Any]],
        previous: dict[str, Any] | None,
        following: dict[str, Any] | None,
    ) -> bool:
        """针对复核命中的特定镜头执行最小字段补丁，避免推倒整场重生成造成打地鼠效应。"""
        target_indices: set[int] = set()
        for item in findings:
            match = re.fullmatch(r"shot:(\d+)", str(item.get("ref") or ""))
            if match:
                idx = int(match.group(1)) - 1
                if 0 <= idx < len(batch_shots):
                    target_indices.add(idx)
        if not target_indices:
            return False

        context_indices = sorted(
            {
                neighbor
                for idx in target_indices
                for neighbor in (idx - 1, idx, idx + 1)
                if 0 <= neighbor < len(batch_shots)
            }
        )
        context_items = [
            {
                "ref": f"shot:{idx + 1}",
                "editable": idx in target_indices,
                "shot": batch_shots[idx],
            }
            for idx in context_indices
        ]
        patch_payload = {
            "screenplay": source,
            "previous_shot": previous,
            "following_shot": following,
            "issue_summary": issue_summary,
            "findings": findings,
            "shots_context": context_items,
        }
        patch_params = text_task_params(
            ShotReviewPatchOutput, config.get("params", {}), user_params
        )
        try:
            patch_output = await provider.generate_json(
                system_prompt=load_prompt("shot_review_patch"),
                user_prompt=json_dumps(patch_payload),
                schema=ShotReviewPatchOutput,
                params=patch_params,
            )
        except Exception as exc:
            logger.warning(
                "分镜外科手术式局部补丁生成失败，将回退单场重规划：%s",
                sanitize_error_message(exc),
            )
            return False

        # 先在深拷贝上应用补丁与不变量检验，全部通过再原子落回 pending_reviews
        cloned_entries = deepcopy(pending_reviews)
        cloned_batch = [item for entry in cloned_entries for item in entry["shots"]]
        applied_any = False
        character_lookup = asset_lookup["character"]
        aliases = self._character_aliases(character_lookup)

        for patch in patch_output.patches:
            match = re.fullmatch(r"shot:(\d+)", str(patch.shot_ref or ""))
            if not match:
                continue
            idx = int(match.group(1)) - 1
            if idx not in target_indices:
                continue
            target = cloned_batch[idx]
            patch_data = patch.model_dump(mode="json")
            old_chars = list(target.get("character_names") or [])
            for field in patch.changed_fields:
                value = patch_data.get(field)
                if value is None:
                    continue
                target[field] = value
                applied_any = True
            # 若补丁从 character_names 移除了某角色，自动同步进 off_screen_characters
            # 并清理 positions / expressions，防止后续守卫或绑定误回填。
            if "character_names" in patch.changed_fields:
                new_norm = {normalize_label(n) for n in (target.get("character_names") or [])}
                dropped = [
                    name
                    for name in old_chars
                    if normalize_label(name) and normalize_label(name) not in new_norm
                ]
                if dropped:
                    off_list = list(target.get("off_screen_characters") or [])
                    target["off_screen_characters"] = list(dict.fromkeys([*off_list, *dropped]))
                    dropped_norm = {normalize_label(n) for n in dropped}
                    target["positions"] = [
                        item
                        for item in target.get("positions") or []
                        if not isinstance(item, dict)
                        or normalize_label(str(item.get("character") or "")) not in dropped_norm
                    ]
                    target["expressions"] = [
                        item
                        for item in target.get("expressions") or []
                        if not isinstance(item, dict)
                        or normalize_label(str(item.get("character") or "")) not in dropped_norm
                    ]
            reconcile_visible_characters(target, aliases)

        if not applied_any:
            return False

        # 局部补丁必须通过全部既有结构、覆盖、容量与连续性校验，否则放弃补丁回退重规划
        try:
            prev_cursor = cloned_entries[0]["previous"]
            for entry in cloned_entries:
                scene_shots = entry["shots"]
                self._synchronize_scene_story_fields(entry["scene"], scene_shots)
                self._synchronize_structured_coverage(entry["scene"], scene_shots)
                self._validate_scene_coverage(entry["scene"], scene_shots)
                self._validate_extracted_continuity(
                    scene_shots, repair=False, previous_shot=prev_cursor
                )
                self._validate_extracted_prompt_contract(scene_shots)
                self._validate_extracted_dialogue_capacity(scene_shots)
                for current in scene_shots:
                    current["source_ref"] = ",".join(current.get("coverage_refs") or [])
                entry["previous"] = prev_cursor
                prev_cursor = scene_shots[-1]
        except ServiceError as exc:
            logger.warning("分镜外科补丁未通过局部结构校验，回退单场重规划：%s", exc.detail)
            return False

        for dest, src in zip(pending_reviews, cloned_entries, strict=True):
            dest["shots"] = src["shots"]
            dest["previous"] = src["previous"]
            dest["warnings"].append(
                {
                    "scene_no": int(dest["scene"].get("scene_no") or 0),
                    "message": "复核发现局部冲突，已通过单镜外科补丁精准修正",
                }
            )
        return True

    def _synchronize_named_asset_mentions(
        self, shots: list[dict[str, Any]], asset_lookup: dict[str, dict[str, Any]]
    ) -> None:
        """把本镜可见描述中唯一命中的已建档角色、道具补入绑定；不猜测歧义对象。

        关键边界（根治已离场人物反向污染）：
        - 角色同步只扫描主视觉字段（start_state / action / frame_description），
          严禁仅因 end_state 里的离场/没入不可见尾句向 character_names 倒灌人物；
        - 显式列入 off_screen_characters 或画外 positions 的角色绝对禁止倒灌。
        """
        character_lookup = asset_lookup["character"]
        character_aliases = self._character_aliases(character_lookup)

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
            scan_fields = (
                PRIMARY_VISUAL_FIELDS
                if asset_type == "character"
                else ("start_state", "action", "end_state", "frame_description")
            )
            for shot_data in shots:
                names = list(shot_data.get(field) or [])
                bound = {
                    resolved for name in names
                    if (resolved := self._resolve_asset_name(lookup, name))
                }
                excluded_ids: set[str] = set()
                if asset_type == "character":
                    for off_name in shot_data.get("off_screen_characters") or []:
                        if resolved_off := self._resolve_asset_name(lookup, str(off_name)):
                            excluded_ids.add(resolved_off)
                    for pos in shot_data.get("positions") or []:
                        if (
                            isinstance(pos, dict)
                            and is_offscreen_position(str(pos.get("position") or ""))
                        ):
                            pos_char = str(pos.get("character") or "")
                            if resolved_off := self._resolve_asset_name(lookup, pos_char):
                                excluded_ids.add(resolved_off)
                for key in scan_fields:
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
                            if resolved in excluded_ids:
                                continue
                            if resolved not in bound:
                                names.append(lookup["names"][resolved])
                                bound.add(resolved)
                shot_data[field] = names

        for shot_data in shots:
            removed = reconcile_visible_characters(shot_data, character_aliases)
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
                for key in ("start_state", "action", "frame_description"):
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
    def _scene_character_names(
        source_scene: Mapping[str, Any] | None,
        shots: list[dict[str, Any]],
    ) -> list[str]:
        """收集场次与分镜中的人物规范名，用于动态剥离动作主语前缀。"""
        names: set[str] = set()
        if source_scene:
            for item in source_scene.get("characters") or []:
                label = str(item or "").strip()
                if label:
                    names.add(label)
            for item in source_scene.get("dialogue") or []:
                if isinstance(item, Mapping):
                    sp = str(item.get("speaker") or "").strip()
                    if sp:
                        names.add(sp)
        for shot_data in shots:
            for item in shot_data.get("character_names") or []:
                label = str(item or "").strip()
                if label:
                    names.add(label)
            for item in shot_data.get("dialogue") or []:
                if isinstance(item, Mapping):
                    sp = str(item.get("speaker") or "").strip()
                    if sp:
                        names.add(sp)
        return sorted(names, key=len, reverse=True)
    @staticmethod
    def _strip_subject_prefix(
        text: str,
        character_names: Iterable[str] = (),
    ) -> str:
        """从归一化分句头部剥除代词与本场角色名（避免硬编码小说人名）。"""
        current = str(text or "")
        normalized_names = [
            norm
            for norm in (normalize_label(str(name)) for name in character_names)
            if norm
        ]
        normalized_names = sorted(set(normalized_names), key=len, reverse=True)
        name_group = "|".join(re.escape(n) for n in normalized_names)
        pronoun_group = r"她|他|他们|她们|它|它们|自己|整个人"
        pattern = (
            re.compile(rf"^(?:{pronoun_group}|{name_group})+")
            if name_group
            else re.compile(rf"^(?:{pronoun_group})+")
        )
        return pattern.sub("", current)
    @staticmethod
    def _find_clause_match(
        clause: str,
        actual: str,
        cursor: int,
        *,
        character_names: Iterable[str] = (),
    ) -> int:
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
        no_pronoun = _shot_mod().ShotService._strip_subject_prefix(stripped or norm)
        if no_pronoun and no_pronoun != norm:
            pos = actual.find(no_pronoun, cursor)
            if pos >= 0:
                return pos + len(no_pronoun)
        # 4. 动态剥除开头的本场/分镜角色名前缀
        no_name = _shot_mod().ShotService._strip_subject_prefix(
            stripped or norm, character_names
        )
        if no_name and no_name != (no_pronoun or norm):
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
    def _action_fact_covered(
        cls,
        text: str,
        shots: list[dict[str, Any]],
        *,
        character_names: Iterable[str] = (),
    ) -> bool:
        """动作事实按原文分句核对，允许分散到多个镜头，不以引用编号代替内容。"""
        actual = cls._action_actual_text(shots)
        clauses = [p.strip() for p in re.split(r"[，,。！？；;\n]+", text) if p.strip()]
        if not clauses:
            return True
        effective_names = list(character_names) or cls._scene_character_names(None, shots)
        cursor = 0
        matched_count = 0
        for clause in clauses:
            next_cursor = cls._find_clause_match(
                clause, actual, cursor, character_names=effective_names
            )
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
        cls,
        text: str,
        shots: list[dict[str, Any]],
        *,
        character_names: Iterable[str] = (),
    ) -> list[str]:
        """返回动作原文中未按顺序落实的分句，供定向修复提示使用。"""
        actual = cls._action_actual_text(shots)
        clauses = [p.strip() for p in re.split(r"[，,。！？；;\n]+", text) if p.strip()]
        effective_names = list(character_names) or cls._scene_character_names(None, shots)
        cursor = 0
        missing: list[str] = []
        for clause in clauses:
            next_cursor = cls._find_clause_match(
                clause, actual, cursor, character_names=effective_names
            )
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
        character_names = cls._scene_character_names(source_scene, shots)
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
                item["text"], carriers, character_names=character_names
            ):
                continue
            missing_clauses = cls._action_missing_clauses(
                item["text"], carriers, character_names=character_names
            )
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
        if ordered_actions and not cls._action_fact_covered(
            ordered_actions, shots, character_names=character_names
        ):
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
        character_names = cls._scene_character_names(source_scene, shots)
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
                next_cursor = cls._find_clause_match(
                    clause, actual, cursor, character_names=character_names
                )
                if next_cursor < 0:
                    break
                matched_clauses.append(clause)
                cursor = next_cursor
            if not matched_clauses or len(matched_clauses) == len(clauses):
                continue
            # 只有镜头 action 恰好就是已匹配的连续前缀时才自动补全；若后面
            # 已经写了别的剧情，强行插入会改变镜头动作顺序。
            # 允许主体代词（她/他）与本场角色名互换等同义主体差异。
            expected_prefix = "".join(normalize_label(c) for c in matched_clauses)
            is_exact_prefix = (actual == expected_prefix)
            if not is_exact_prefix:
                core_expected = cls._strip_subject_prefix(expected_prefix, character_names)
                core_actual = cls._strip_subject_prefix(actual, character_names)
                if core_expected and core_actual == core_expected:
                    is_exact_prefix = True
            if not is_exact_prefix:
                continue
            repaired_action = str(item["text"]).strip()
            if not repaired_action:
                continue
            shot_data["action"] = repaired_action
            if not cls._action_fact_covered(
                item["text"], [shot_data], character_names=character_names
            ):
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
        character_names = cls._scene_character_names(source_scene, shots)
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
                        cls._find_clause_match(
                            clause, shot_text, 0, character_names=character_names
                        )
                        >= 0
                        for clause in clauses
                        if len(clause) >= 3
                    ):
                        s["coverage_refs"] = list(dict.fromkeys([*s["coverage_refs"], ref]))
            if not any(ref in (s.get("coverage_refs") or []) for s in shots):
                target = next(
                    (
                        s
                        for s in shots
                        if cls._action_fact_covered(
                            text, [s], character_names=character_names
                        )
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
    ) -> list[dict[str, Any]]:
        character_names = cls._scene_character_names(source_scene, shots)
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
            if not cls._action_fact_covered(
                item["text"], carriers, character_names=character_names
            ):
                clauses = [
                    c.strip()
                    for c in re.split(r"[，,。！？；;\n]+", item["text"])
                    if c.strip()
                ]
                missing_clauses = cls._action_missing_clauses(
                    item["text"], carriers, character_names=character_names
                )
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
        if ordered_actions and not cls._action_fact_covered(
            ordered_actions, shots, character_names=character_names
        ):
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
            if (
                is_critical_prop(str(name))
                or self._resolve_asset_name(lookup["prop"], str(name)) is not None
            )
            and not any(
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
            remaining = str(line["text"] or "")
            speaker = str(line.get("speaker") or "")
            prev_speaker = str(lines[-1]["speaker"]) if lines else ""
            # 跨说话人且合计超过 12 字时优先按说话人分包（便于漫剧正反打与清晰口型），
            # 极短快节奏问答（总计 <= 12 字，如「烧掉吗？」「烧掉。」）仍可同镜保留。
            if (
                lines
                and remaining
                and (
                    (speaker != prev_speaker and chars + len(remaining) > 12)
                    or (len(remaining) <= 24 and chars + len(remaining) > 24)
                )
            ):
                bundles.append(
                    {"ref": f"S{scene['scene_no']}:B{len(bundles) + 1:02d}", "lines": lines}
                )
                lines, chars = [], 0
            while remaining:
                remaining = remaining.lstrip()
                if not remaining:
                    break
                capacity = 24 - chars
                piece = cls._split_dialogue_text(remaining, capacity)[0]
                if not piece:
                    return []
                trimmed_piece = piece.strip()
                if not trimmed_piece:
                    remaining = remaining[len(piece) :]
                    continue
                source_ref = f"S{scene['scene_no']}:D{index:02d}"
                if lines and lines[-1]["source_ref"] == source_ref:
                    lines[-1]["text"] += piece
                else:
                    lines.append(
                        {
                            "speaker": line["speaker"],
                            "text": trimmed_piece,
                            "source_ref": source_ref,
                        }
                    )
                chars += len(trimmed_piece)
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
    @classmethod
    def _synchronize_scene_story_fields(
        cls,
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
        actual_entries = [
            (shot_idx, line.strip())
            for shot_idx, shot_data in enumerate(shots)
            for line in str(shot_data.get("narration") or "").splitlines()
            if line.strip()
        ]
        actual_narration = [line for _, line in actual_entries]
        if actual_narration != expected_narration:
            if not expected_narration:
                for shot_data in shots:
                    if str(shot_data.get("narration") or "").strip():
                        shot_data["narration"] = ""
                        repaired = True
            else:
                expected_joined = "".join(normalize_label(item) for item in expected_narration)
                actual_cleaned_lines = [
                    (
                        shot_idx,
                        re.sub(
                            r"^(?:画外旁白|画外音|旁白|OS|内心独白)\s*[:：]\s*",
                            "",
                            raw_line,
                        ).strip(),
                    )
                    for shot_idx, raw_line in actual_entries
                ]
                actual_joined = "".join(
                    normalize_label(line) for _, line in actual_cleaned_lines
                )
                is_one_to_one_match = len(actual_cleaned_lines) == len(
                    expected_narration
                ) and all(
                    normalize_label(clean_line) == normalize_label(exp_text)
                    for (_, clean_line), exp_text in zip(
                        actual_cleaned_lines, expected_narration, strict=True
                    )
                )
                if expected_joined and actual_joined == expected_joined and not is_one_to_one_match:
                    per_shot: list[list[str]] = [[] for _ in shots]
                    for shot_idx, clean_line in actual_cleaned_lines:
                        per_shot[shot_idx].append(clean_line)
                    for shot_idx, shot_data in enumerate(shots):
                        new_val = "\n".join(per_shot[shot_idx])
                        if str(shot_data.get("narration") or "").strip() != new_val:
                            shot_data["narration"] = new_val
                            repaired = True
                else:
                    expected_norms = [normalize_label(item) for item in expected_narration]
                    matched_shot_idx: dict[int, int] = {}
                    actual_cursor = 0
                    for exp_idx, exp_norm in enumerate(expected_norms):
                        if not exp_norm:
                            continue
                        for idx in range(actual_cursor, len(actual_entries)):
                            shot_idx, raw_line = actual_entries[idx]
                            raw_clean = re.sub(
                                r"^(?:画外旁白|画外音|旁白|OS|内心独白)\s*[:：]\s*",
                                "",
                                raw_line,
                            )
                            raw_norm = normalize_label(raw_clean)
                            if raw_norm == exp_norm or (
                                raw_norm and (exp_norm in raw_norm or raw_norm in exp_norm)
                            ):
                                matched_shot_idx[exp_idx] = shot_idx
                                actual_cursor = idx + 1
                                break
                    if matched_shot_idx:
                        assignments: list[list[str]] = [[] for _ in shots]
                        last_matched_shot = 0
                        for exp_idx, exp_text in enumerate(expected_narration):
                            target_idx = matched_shot_idx.get(exp_idx)
                            if target_idx is not None:
                                assignments[target_idx].append(exp_text)
                                last_matched_shot = target_idx
                            else:
                                assignments[last_matched_shot].append(exp_text)
                        for shot_idx, shot_data in enumerate(shots):
                            new_val = "\n".join(assignments[shot_idx])
                            if str(shot_data.get("narration") or "").strip() != new_val:
                                shot_data["narration"] = new_val
                                repaired = True
                    else:
                        for shot_data in shots:
                            shot_data["narration"] = ""
                        shots[0]["narration"] = "\n".join(expected_narration)
                        repaired = True

        transition = str(source_scene.get("transition_to_next") or "").strip()
        if transition:
            clauses = [
                clause.strip()
                for clause in re.split(r"[，,。！？；;\n]+", transition)
                if clause.strip()
            ]
            character_names = cls._scene_character_names(source_scene, shots)
            executed_text = "".join(
                normalize_label(f"{s.get('action') or ''} {s.get('end_state') or ''}")
                for s in shots
            )
            last_executed_idx = -1
            for idx, clause in enumerate(clauses):
                norm_clause = normalize_label(clause)
                if not norm_clause or len(norm_clause) < 3:
                    continue
                core_clause = cls._strip_subject_prefix(norm_clause, character_names)
                if norm_clause in executed_text or (
                    len(core_clause) >= 4 and core_clause in executed_text
                ):
                    last_executed_idx = idx
            current_hook = str(shots[-1].get("next_hook") or "").strip()
            if last_executed_idx < 0:
                if transition not in current_hook:
                    shots[-1]["next_hook"] = (
                        f"{current_hook}；{transition}" if current_hook else transition
                    )
                    repaired = True
            else:
                remaining_clauses = clauses[last_executed_idx + 1 :]
                remaining_transition = "，".join(remaining_clauses)
                executed_clauses = clauses[: last_executed_idx + 1]
                executed_transition_norm = "".join(
                    normalize_label(c) for c in executed_clauses
                )
                hook_clauses = [
                    p.strip()
                    for p in re.split(r"[，,。！？；;\n]+", current_hook)
                    if p.strip()
                ]
                kept_clauses: list[str] = []
                stripped_any = False
                for hc in hook_clauses:
                    norm_hc = normalize_label(hc)
                    core_hc = cls._strip_subject_prefix(norm_hc, character_names)
                    is_redundant = bool(
                        norm_hc
                        and (
                            norm_hc in executed_transition_norm
                            or (len(core_hc) >= 4 and core_hc in executed_transition_norm)
                        )
                    )
                    if is_redundant:
                        stripped_any = True
                    else:
                        kept_clauses.append(hc)
                cleaned_hook = "，".join(kept_clauses) if stripped_any else current_hook
                if remaining_transition:
                    if not cleaned_hook:
                        next_hook = remaining_transition
                    elif normalize_label(remaining_transition) not in normalize_label(
                        cleaned_hook
                    ):
                        next_hook = f"{cleaned_hook}；{remaining_transition}"
                    else:
                        next_hook = cleaned_hook
                else:
                    next_hook = cleaned_hook or str(shots[-1].get("end_state") or "").strip()
                if next_hook != current_hook:
                    shots[-1]["next_hook"] = next_hook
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
    @classmethod
    def _split_narration_text(cls, text: str, max_chars: int) -> list[str]:
        """按句读优先、有效字数受控拆分超长旁白，确保原文字符零丢失。"""
        raw = str(text or "").strip()
        if not raw or ShotOutput.narration_char_count(raw) <= max_chars:
            return [raw] if raw else []
        # 保留句末标点分组：先按大句读拆，单句仍超标再按逗号/顿号拆，最后才兜底截断。
        sentences = [
            item.strip()
            for item in re.split(r"(?<=[。！？!?；;\n])", raw)
            if item.strip()
        ]
        clauses: list[str] = []
        for sentence in sentences:
            if ShotOutput.narration_char_count(sentence) <= max_chars:
                clauses.append(sentence)
                continue
            sub_parts = [
                sub.strip()
                for sub in re.split(r"(?<=[，,、])", sentence)
                if sub.strip()
            ]
            for sub in sub_parts:
                if ShotOutput.narration_char_count(sub) <= max_chars:
                    clauses.append(sub)
                else:
                    clauses.extend(cls._split_dialogue_text(sub, max_chars))
        chunks: list[str] = []
        current = ""
        for clause in clauses:
            candidate = f"{current}{clause}" if current else clause
            if current and ShotOutput.narration_char_count(candidate) > max_chars:
                chunks.append(current.strip())
                current = clause
            else:
                current = candidate
        if current.strip():
            chunks.append(current.strip())
        return chunks
    @classmethod
    def _split_narration_shot(cls, shot_data: dict[str, Any]) -> list[dict[str, Any]]:
        """把超过 15 秒旁白容量（52 有效字）的单镜拆为连续延展分镜。"""
        source = dict(shot_data)
        narration = str(source.get("narration") or "").strip()
        max_capacity = ShotOutput.narration_capacity_for(MAX_SHOT_DURATION_SEC)
        if not narration or ShotOutput.narration_char_count(narration) <= max_capacity:
            return [source]
        chunks = cls._split_narration_text(narration, max_capacity)
        if len(chunks) < 2:
            return [source]
        effective_vp = str(
            source.get("video_prompt_override") or source.get("video_prompt") or ""
        ).strip()
        action = str(source.get("action") or "")
        dialogue = [item for item in (source.get("dialogue") or []) if isinstance(item, dict)]
        d_chars = ShotOutput.dialogue_char_count(dialogue)
        d_rate = ShotOutput.dialogue_rate_for(action)
        dialogue_needed = math.ceil(d_chars / d_rate) if d_chars > 0 else 0
        hold_state = str(
            source.get("end_state") or source.get("start_state") or ""
        ).strip()
        orig_refs = list(source.get("coverage_refs") or [])
        narration_refs = [ref for ref in orig_refs if ":N" in str(ref)]
        fallback_refs = narration_refs or orig_refs

        parts: list[dict[str, Any]] = []
        for index, chunk in enumerate(chunks):
            chunk_chars = ShotOutput.narration_char_count(chunk)
            nar_needed = math.ceil(chunk_chars / ShotOutput.NARRATION_RATE_PER_SEC)
            part = dict(source)
            part["narration"] = chunk
            if isinstance(source.get("shot_no"), int):
                part["shot_no"] = source["shot_no"] + index
            if index == 0:
                duration = max(
                    MIN_SHOT_DURATION_SEC,
                    min(MAX_SHOT_DURATION_SEC, max(nar_needed, dialogue_needed)),
                )
                part["duration_sec"] = duration
                if effective_vp:
                    part["video_prompt"] = cls._retime_video_prompt(effective_vp, duration)
                    if "video_prompt_override" in part:
                        part["video_prompt_override"] = ""
            else:
                duration = max(MIN_SHOT_DURATION_SEC, min(MAX_SHOT_DURATION_SEC, nar_needed))
                part["duration_sec"] = duration
                part["dialogue"] = []
                part["start_state"] = hold_state
                part["end_state"] = hold_state
                part["action"] = "画面延续上一镜结尾状态并保持环境氛围，配合后续旁白推进。"
                part["transition_from_prev"] = "continuous"
                if fallback_refs:
                    part["coverage_refs"] = list(fallback_refs)
                if "image_prompt" in part:
                    part["image_prompt"] = ""
                if "image_prompt_override" in part:
                    part["image_prompt_override"] = ""
                if "video_prompt_override" in part:
                    part["video_prompt_override"] = ""
                part["video_prompt"] = (
                    f"0-{duration}秒：画面延续上一镜结尾构图，人物与环境氛围稳定过渡，承接画外旁白。"
                    if effective_vp
                    else ""
                )
                # 延续镜以原镜 end_state 起幅：重新收口可见性，剥离已在前镜末段离场的角色
                reconcile_visible_characters(part)
            if index < len(chunks) - 1:
                part["next_hook"] = "承接后续旁白"
            parts.append(part)
        return parts
    @classmethod
    def _split_narration_shots(cls, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        expanded: list[dict[str, Any]] = []
        for shot_data in shots:
            expanded.extend(cls._split_narration_shot(shot_data))
        for index, shot_data in enumerate(expanded, start=1):
            shot_data["shot_no"] = index
        return expanded
    @classmethod
    def _auto_extend_narration_shot(cls, shot_data: dict[str, Any]) -> dict[str, Any]:
        """对未超 15 秒上限但超当前时长语速的旁白自动延长时长并缩放时间轴。"""
        source = dict(shot_data)
        narration = str(source.get("narration") or "").strip()
        if not narration:
            return source
        duration = float(source.get("duration_sec") or 0)
        if duration < MIN_SHOT_DURATION_SEC or duration > MAX_SHOT_DURATION_SEC:
            return source
        chars = ShotOutput.narration_char_count(narration)
        if chars <= ShotOutput.narration_capacity_for(duration):
            return source
        if chars > ShotOutput.narration_capacity_for(MAX_SHOT_DURATION_SEC):
            return source
        recommended = max(
            MIN_SHOT_DURATION_SEC,
            min(
                MAX_SHOT_DURATION_SEC,
                math.ceil(chars / ShotOutput.NARRATION_RATE_PER_SEC),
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
    def _auto_extend_narration_shots(cls, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [cls._auto_extend_narration_shot(shot) for shot in shots]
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
        """合并站位：保留前镜起始站位（作为合并后起幅/关键帧），只追加后续新入画角色。"""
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
        absorb(nxt_items, override=False)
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
        shifted_video = _shot_mod().ShotService._shift_video_prompt_seconds(
            nxt.get("video_prompt"), raw_prev_duration
        )
        merged["video_prompt"] = combined(prev.get("video_prompt"), shifted_video, "\n")
        for key in (
            "coverage_refs",
            "character_names",
            "off_screen_characters",
            "character_asset_ids",
            "prop_names",
            "prop_asset_ids",
            "missing_assets",
        ):
            merged[key] = _shot_mod().ShotService._merge_unique_lists(
                prev.get(key), nxt.get(key)
            )
        # 若某角色在前/后镜之一真实出镜，合并后优先保留在 character_names 并从画外集合剔除
        merged_on_norm = {normalize_label(str(n)) for n in merged.get("character_names") or []}
        merged["off_screen_characters"] = [
            name
            for name in merged.get("off_screen_characters") or []
            if normalize_label(str(name)) not in merged_on_norm
        ]
        # 站位保留前镜作为合镜起始构图基准，后镜新出现角色以「随后入画」追加。
        merged_positions = _shot_mod().ShotService._merge_shot_positions(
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
            if key not in expressions:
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
                    merged_narration = "\n".join(
                        part
                        for part in (
                            str(prev_shot.get("narration") or "").strip(),
                            str(next_shot.get("narration") or "").strip(),
                        )
                        if part
                    )
                    total_chars = ShotOutput.dialogue_char_count(merged_dialogue)
                    nar_chars = ShotOutput.narration_char_count(merged_narration)
                    # 合并镜头允许像单镜自动延长一样拉伸到单镜上限来承载对白/旁白：
                    # 模型常把薄台词镜头标成 5 秒，按两镜总时长算容量会挡住本可
                    # 承载的合并；只有拉伸到 15 秒仍装不下才放弃该对。
                    rate = ShotOutput.dialogue_rate_for(merged_action)
                    needed_dialogue_sec = math.ceil(total_chars / rate) if total_chars > 0 else 0.0
                    needed_narration_sec = (
                        math.ceil(nar_chars / ShotOutput.NARRATION_RATE_PER_SEC)
                        if nar_chars > 0
                        else 0.0
                    )
                    needed_sec = max(needed_dialogue_sec, needed_narration_sec)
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
                    nar_capacity = ShotOutput.narration_capacity_for(target_duration)
                    if nar_chars > 0 and nar_chars > nar_capacity:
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
                # 容量优先于预算：声明时长装不下本场对白时，按当前场次含动作/纯对白口径
                # 动态计算单镜容纳上限，避免把带动作场景误报成 37 字。
                max_sec = int(MAX_SHOT_DURATION_SEC)
                capacity = max(
                    1,
                    ShotOutput.dialogue_capacity_for(max_sec, scene.get("action")),
                )
                rate = round(capacity / max_sec, 1)
                chars = ShotOutput.dialogue_char_count(scene.get("dialogue"))
                speech_secs = math.ceil(chars / max(rate, 0.1))
                note = (
                    f"（本场对白共 {chars} 字，按本场语速约 {speech_secs} 秒，"
                    f"按单镜 {max_sec} 秒/{capacity} 字上限最少需要 {allowed} 个对白镜头，"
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
            budget = _shot_mod().ShotService._scene_budget_sec(scene)
            budget_lower, budget_upper = _shot_mod().ShotService._shot_count_limits(budget)
            allowed = _shot_mod().ShotService._scene_shot_upper_limit(scene)
            if len(scene_shots) > allowed:
                detail = (
                    f"场次 {scene_no} 返回 {len(scene_shots)} 个分镜，超过本场 {budget:g} "
                    f"秒预算建议的 {allowed} 个"
                )
                suggestions = _shot_mod().ShotService._dialogue_grouping_suggestions(
                    detail, [scene]
                )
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
            floor = _shot_mod().ShotService._dialogue_shot_floor(scene)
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
            allowed = _shot_mod().ShotService._scene_shot_upper_limit(scene)
            groups = _shot_mod().ShotService._group_dialogue_texts(texts, capacity)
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
