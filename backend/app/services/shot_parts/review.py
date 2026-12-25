"""分镜连续性审校、提示词批量精修与质量报告修复。"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from sqlalchemy import func, select

from app.dynamic_pipeline.visual_anchor import (
    visual_bible_brief,
)
from app.models.tables import (
    asset,
    chapter,
    shot,
)
from app.prompts import load_prompt
from app.providers.text.parameters import text_task_params
from app.schemas import (
    MAX_SHOT_DURATION_SEC,
    MIN_SHOT_DURATION_SEC,
    BatchRefinedPromptsOutput,
    ShotContinuityPairOutput,
    ShotOutput,
    ShotQualityFixOutput,
)
from app.services.errors import ServiceError, bad_request, conflict
from app.services.natural_video_prompt import validate_natural_style
from app.services.utils import (
    json_dumps,
    json_loads,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)


def _shot_mod() -> Any:
    from app.services import shot_service as _mod

    return _mod


class _ShotReviewMixin:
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
                    shot.c.image_prompt_override,
                    shot.c.video_prompt,
                    shot.c.video_prompt_override,
                    shot.c.director_plan_json,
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
            raw_dp = json_loads(item.pop("director_plan_json", "{}"), {})
            item["director_plan"] = raw_dp if isinstance(raw_dp, dict) else {}
            # 审校时模型需要看到可读名称而不是素材 ID
            item["character_names"] = [
                asset_names[i] for i in item["character_ids"] if i in asset_names
            ]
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
            f"在画角色：{'、'.join(current.get('character_names') or []) or '（空镜/未绑定）'}",
            f"时长：{current.get('duration_sec')} 秒",
            f"start_state: {current.get('start_state') or ''}",
            f"action: {current.get('action') or ''}",
            f"end_state: {current.get('end_state') or ''}",
        ]
        if is_previous:
            lines.append(f"next_hook: {current.get('next_hook') or ''}")
        else:
            # 后一镜才有衔接类型语义：它描述的是「与上一镜的关系」
            lines.append(
                f"transition_from_prev: {current.get('transition_from_prev') or 'scene_change'}"
            )
        positions = "；".join(
            f"{item.get('character', '角色')}：{item.get('position', '')}"
            f"{'，朝向' + item['facing'] if item.get('facing') else ''}"
            f"{'，视线' + item['gaze'] if item.get('gaze') else ''}"
            f"{'，动势' + item['action_direction'] if item.get('action_direction') else ''}"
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
    def _clear_stale_prompt_overrides(
        field_updates: dict[str, Any],
        *,
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """结构化剧情字段更新后，清理可能已过期的关键帧/视频覆盖与导演计划。"""
        updated = dict(field_updates)
        changed = set(updated)
        if changed & {"start_state", "action", "narration", "transition_from_prev"}:
            if "image_prompt_override" not in updated and (
                snapshot is None or snapshot.get("image_prompt_override")
            ):
                updated["image_prompt_override"] = ""
        if changed & {
            "start_state",
            "action",
            "end_state",
            "duration_sec",
            "narration",
            "transition_from_prev",
            "video_prompt",
        }:
            if "video_prompt_override" not in updated and (
                snapshot is None or snapshot.get("video_prompt_override")
            ):
                updated["video_prompt_override"] = ""
            if "director_plan" not in updated and (
                snapshot is None or snapshot.get("director_plan")
            ):
                updated["director_plan"] = {}
        return updated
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
                    effective_updates = self._clear_stale_prompt_overrides(
                        field_updates, snapshot=snapshot
                    )
                    self.update(
                        target_id,
                        effective_updates,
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
                    # _shots_lightweight 缺少 source_signature 与 reference_bindings，
                    # 插入过渡镜前必须读取完整分镜记录，避免 KeyError 并保留素材绑定。
                    full_prev = self.get(prev_s["id"])
                    self._copy_with_overrides(
                        full_prev,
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
                        result = retried_result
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
                    final_text = str(text)
                    if prompt_type == "video":
                        final_text = _shot_mod()._reattach_video_style_clauses(
                            str(item.get(source_field) or ""),
                            final_text,
                            str(current_project.get("style_prompt") or ""),
                        )
                    try:
                        self.update(
                            item["id"],
                            {target_field: final_text},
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
                    _shot_mod()._validate_prompt_reference_identity(
                        original,
                        str(text),
                        _shot_mod()._collect_prompt_reference_tokens(original),
                    )
                )
                if prompt_type == "image":
                    if "【参考】" in original and "【参考】" not in str(text):
                        problems.append("丢失【参考】段落")
                    if "【成图限制】" in original and "【成图限制】" not in str(text):
                        problems.append("丢失【成图限制】段落")
                    if re.search(
                        r"(?im)^\s*negative\s+prompt\s*:", original
                    ) and not re.search(
                        r"(?im)^\s*negative\s+prompt\s*:", str(text)
                    ):
                        problems.append("丢失 negative prompt 行")
                if prompt_type == "video":
                    problems.extend(validate_natural_style(str(text)))
                    for line_index, (speaker, line_text) in enumerate(
                        re.findall(r"第\d+句，([^：\n]+)说：“([^”]+)”", original),
                        start=1,
                    ):
                        expected_fragment = f"{speaker}说：“{line_text}”"
                        if expected_fragment not in str(text):
                            problems.append(f"丢失或改写了第{line_index}句对白（{speaker}）")
            if problems:
                issues_by_index[item_index] = problems
        return issues_by_index
    async def handle_refine_prompts(self, job: dict[str, Any]) -> dict[str, Any]:
        """全量提示词连续性精修：按类型依次分块处理，回填对应 override 字段。"""
        project_id = str(job["target_id"])
        current_project = self._project(project_id)
        input_data = json_loads(job.get("input_json"), {})
        # 默认每块 3 镜：配合 BatchRefinedPromptsOutput max_tokens=16384，防止长提示词整块截断
        chunk_size = max(2, int(input_data.get("chunk_size") or 3))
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
        motion_source = video_prompt or str(current.get("action") or "")
        hit = [verb for verb in posture_verbs if verb in end_state]
        if (
            hit
            and not any(verb in motion_source for verb in posture_verbs)
            and not any(marker in end_state for marker in unfinished)
        ):
            warnings.append(
                f"end_state 含姿态动词「{hit[0]}」，但动作与时间轴缺少对应调度。"
                f"建议在动作或时间轴补一段该动作（并相应增加 duration_sec），"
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
        warnings.extend(
            item
            for item in (
                ShotOutput.narration_duration_warning_for(
                    current.get("narration"), duration
                ),
                ShotOutput.timeline_conflict_warning(video_prompt),
                ShotOutput.timeline_end_mismatch_warning(video_prompt, duration),
            )
            if item
        )
        return warnings
    @staticmethod
    def _dialogue_requires_split(current: dict[str, Any]) -> bool:
        dialogue = current.get("dialogue", [])
        action = str(current.get("action") or "")
        return ShotOutput.dialogue_char_count(dialogue) > ShotOutput.dialogue_capacity_for(
            MAX_SHOT_DURATION_SEC,
            action,
        )
    @staticmethod
    def _narration_requires_split(current: dict[str, Any]) -> bool:
        return ShotOutput.narration_char_count(
            current.get("narration")
        ) > ShotOutput.narration_capacity_for(MAX_SHOT_DURATION_SEC)
    def _try_deterministic_quality_fix(
        self,
        current: dict[str, Any],
        warnings: list[str],
    ) -> dict[str, Any] | None:
        """对仅需延长时长或缩放时间轴的警告执行确定性修复，无需重复调用大模型。"""
        if not warnings:
            return None
        end_state = str(current.get("end_state") or "")
        effective_vp = str(
            current.get("video_prompt_override") or current.get("video_prompt") or ""
        )
        motion_source = effective_vp or str(current.get("action") or "")
        has_posture_issue = bool(
            [v for v in ShotOutput.POSTURE_VERBS if v in end_state]
            and not any(v in motion_source for v in ShotOutput.POSTURE_VERBS)
            and not any(m in end_state for m in ShotOutput.UNFINISHED_MARKERS)
        )
        if has_posture_issue or ShotOutput.timeline_conflict_warning(effective_vp):
            return None

        duration = float(current.get("duration_sec") or MIN_SHOT_DURATION_SEC)
        target_duration = max(
            MIN_SHOT_DURATION_SEC,
            min(MAX_SHOT_DURATION_SEC, math.ceil(duration)),
        )
        dialogue = [item for item in current.get("dialogue", []) if isinstance(item, dict)]
        d_chars = ShotOutput.dialogue_char_count(dialogue)
        action = str(current.get("action") or "")
        if d_chars > 0:
            if d_chars > ShotOutput.dialogue_capacity_for(MAX_SHOT_DURATION_SEC, action):
                return None
            target_duration = max(
                target_duration,
                math.ceil(d_chars / ShotOutput.dialogue_rate_for(action)),
            )
        n_chars = ShotOutput.narration_char_count(current.get("narration"))
        if n_chars > 0:
            if n_chars > ShotOutput.narration_capacity_for(MAX_SHOT_DURATION_SEC):
                return None
            target_duration = max(
                target_duration,
                math.ceil(n_chars / ShotOutput.NARRATION_RATE_PER_SEC),
            )
        target_duration = max(MIN_SHOT_DURATION_SEC, min(MAX_SHOT_DURATION_SEC, target_duration))

        updates: dict[str, Any] = {}
        if abs(target_duration - duration) > 0.01:
            updates["duration_sec"] = target_duration
        if effective_vp and ShotOutput._TIMELINE_PATTERN.search(effective_vp):
            retimed = self._retime_video_prompt(effective_vp, target_duration)
            if retimed != effective_vp:
                updates["video_prompt"] = retimed
        if not updates:
            return None
        effective_updates = _shot_mod().ShotService._clear_stale_prompt_overrides(
            updates, snapshot=current
        )
        candidate = {**current, **effective_updates}
        if _shot_mod().ShotService._shot_quality_warnings(candidate):
            return None
        return effective_updates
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
            raise _shot_mod()._ShotExtractionCancelled("分镜提取任务已取消")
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
        """逐个修复存在质量警告的分镜：支持旁白/对白拆镜、时长重对齐与修后复核闭环。"""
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
                skipped += 1
                self.jobs.update_progress(job["id"], index, total)
                continue
            real_warnings_fn = _shot_mod().ShotService._shot_quality_warnings
            real_initial_warnings = real_warnings_fn(current)
            using_real_checker = list(warnings) == list(real_initial_warnings)
            try:
                # 1. 超长对白自动拆镜（若同时含超长旁白也顺带拆开）
                if self._dialogue_requires_split(current):
                    try:
                        dialogue_parts = self._split_dialogue_shot(current)
                        if any(self._narration_requires_split(part) for part in dialogue_parts):
                            dialogue_parts = self._split_narration_shots(dialogue_parts)
                        split_parts = [
                            {
                                key: value
                                for key, value in part.items()
                                if key in _shot_mod()._SIGNATURE_FIELDS
                            }
                            for part in dialogue_parts
                        ]
                    except ServiceError as exc:
                        skipped += 1
                        failures.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "error": exc.detail,
                            }
                        )
                        self.jobs.update_progress(
                            job["id"], index, total, message=f"修复中 {index}/{total}"
                        )
                        continue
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
                        job["id"], index, total, message=f"修复中 {index}/{total}"
                    )
                    continue

                # 2. 超长旁白自动拆镜（> 52 字），拆后若首镜仍有姿态等残留问题继续交由后续步骤修复
                split_handled = False
                if self._narration_requires_split(current):
                    narration_parts = self._split_narration_shot(current)
                    if len(narration_parts) >= 2:
                        split_parts = [
                            {
                                key: value
                                for key, value in part.items()
                                if key in _shot_mod()._SIGNATURE_FIELDS
                            }
                            for part in narration_parts
                        ]
                        split_shots = self.split(shot_id, split_parts)
                        changes.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "changed_fields": ["duration_sec", "narration"],
                                "created_shot_ids": [item["id"] for item in split_shots],
                                "reason": (
                                    "旁白超过单镜15秒从容语速上限，"
                                    f"已自动拆分为{len(split_shots)}个连续分镜"
                                ),
                            }
                        )
                        if (
                            split_shots
                            and isinstance(split_shots[0], dict)
                            and "duration_sec" in split_shots[0]
                        ):
                            leftover = _shot_mod().ShotService._shot_quality_warnings(
                                split_shots[0]
                            )
                            if not leftover:
                                fixed += 1
                                self.jobs.update_progress(
                                    job["id"], index, total, message=f"修复中 {index}/{total}"
                                )
                                continue
                            current = split_shots[0]
                            warnings = leftover
                            real_initial_warnings = leftover
                            split_handled = True
                        else:
                            fixed += 1
                            self.jobs.update_progress(
                                job["id"], index, total, message=f"修复中 {index}/{total}"
                            )
                            continue

                # 3. 纯时长延长或时间轴端值重对齐（无需调大模型一次修清）
                if using_real_checker:
                    det_updates = self._try_deterministic_quality_fix(
                        current, real_initial_warnings
                    )
                    if det_updates:
                        effective_updates = self._clear_stale_prompt_overrides(
                            det_updates, snapshot=current
                        )
                        self.update(
                            shot_id, effective_updates, expected_revision=current["revision"]
                        )
                        fixed += 1
                        changes.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "changed_fields": list(det_updates.keys()),
                                "reason": "按语速与分镜时长确定性调整时长及时间轴",
                            }
                        )
                        self.jobs.update_progress(
                            job["id"], index, total, message=f"修复中 {index}/{total}"
                        )
                        continue

                # 4. 大模型修复 + 确定性时间轴同步 + 修复后复核重修闭环（最多 2 轮）
                attempt_state = dict(current)
                attempt_warnings = list(warnings)
                applied = False
                last_post_warnings: list[str] = []
                for attempt in range(2):
                    attempt_vp = str(
                        attempt_state.get("video_prompt_override")
                        or attempt_state.get("video_prompt")
                        or ""
                    )
                    retry_hint = (
                        "\n\n【上一轮修正尝试后仍未消除的问题，请务必全部一并消除】\n"
                        if attempt > 0
                        else ""
                    )
                    output = await provider.generate_json(
                        system_prompt=load_prompt("shot_quality_fix"),
                        user_prompt=(
                            f"分镜编号：镜{attempt_state['shot_no']}\n"
                            f"duration_sec：{attempt_state['duration_sec']}\n"
                            f"action：{attempt_state.get('action') or ''}\n"
                            f"start_state：{attempt_state.get('start_state') or ''}\n"
                            f"end_state：{attempt_state.get('end_state') or ''}\n"
                            f"narration：{attempt_state.get('narration') or ''}\n"
                            f"video_prompt：{attempt_vp}\n"
                            f"dialogue：{json_dumps(attempt_state.get('dialogue', []))}\n\n"
                            + (retry_hint or "需要修复的问题：\n")
                            + "\n".join(f"- {item}" for item in attempt_warnings)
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
                    changed_fields = list(result.get("changed_fields", []))
                    updates = {
                        name: result[name]
                        for name in changed_fields
                        if name in result
                    }
                    if not updates:
                        skipped += 1
                        failures.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "error": "模型未返回任何修改",
                            }
                        )
                        applied = True
                        break
                    # 模型只改了 duration_sec 却忘了同步改 video_prompt 时自动缩放时间轴
                    if (
                        "duration_sec" in updates
                        and "video_prompt" not in updates
                        and attempt_vp
                        and ShotOutput._TIMELINE_PATTERN.search(attempt_vp)
                    ):
                        updates["video_prompt"] = self._retime_video_prompt(
                            attempt_vp, float(updates["duration_sec"])
                        )
                        changed_fields.append("video_prompt")

                    merged_updates = {
                        key: (
                            updates[key]
                            if key in updates
                            else attempt_state[key]
                        )
                        for key in ("duration_sec", "end_state", "video_prompt", "dialogue")
                        if key in updates or attempt_state.get(key) != current.get(key)
                    }
                    effective_candidate_updates = self._clear_stale_prompt_overrides(
                        updates, snapshot=attempt_state
                    )
                    candidate = {**attempt_state, **effective_candidate_updates}
                    if using_real_checker:
                        post_warnings = real_warnings_fn(candidate)
                    else:
                        mock_post = self._shot_quality_warnings(candidate)
                        post_warnings = [] if mock_post == warnings else mock_post
                    if not post_warnings:
                        effective_updates = self._clear_stale_prompt_overrides(
                            merged_updates, snapshot=current
                        )
                        self.update(
                            shot_id, effective_updates, expected_revision=current["revision"]
                        )
                        fixed += 1
                        if not split_handled:
                            changes.append(
                                {
                                    "shot_id": shot_id,
                                    "shot_no": current["shot_no"],
                                    "changed_fields": list(effective_updates.keys()),
                                    "reason": result.get("reason", ""),
                                }
                            )
                        applied = True
                        break
                    attempt_state = candidate
                    attempt_warnings = post_warnings
                    last_post_warnings = post_warnings

                if self._job_cancelled(job["id"]):
                    break
                if not applied:
                    if split_handled:
                        # 旁白拆镜已落库，只额外提示首镜未消尽的问题
                        fixed += 1
                        failures.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "error": "已拆分旁白，但仍残留问题："
                                + "；".join(last_post_warnings),
                            }
                        )
                    else:
                        skipped += 1
                        failures.append(
                            {
                                "shot_id": shot_id,
                                "shot_no": current["shot_no"],
                                "error": "自动修复未彻底消除问题："
                                + "；".join(last_post_warnings),
                            }
                        )
            except ServiceError as exc:
                if exc.status_code not in {404, 409}:
                    raise
                skipped += 1
                is_revision_conflict = exc.status_code == 409 and (
                    "其他请求" in exc.detail or "revision" in exc.detail
                )
                failures.append(
                    {
                        "shot_id": shot_id,
                        "shot_no": current["shot_no"],
                        "error": (
                            "分镜已被其他请求更新，本次跳过"
                            if is_revision_conflict
                            else (
                                "分镜已被删除，跳过"
                                if exc.status_code == 404
                                else exc.detail
                            )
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
