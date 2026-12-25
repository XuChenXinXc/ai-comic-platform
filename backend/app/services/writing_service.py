import asyncio
import concurrent.futures
import logging
import re
from collections.abc import Coroutine
from contextlib import nullcontext
from copy import deepcopy
from typing import Any

from pydantic import ValidationError
from sqlalchemy import insert, select, update

from app.db import Database, begin_immediate, db
from app.jobs.repository import NON_TERMINAL_STATUSES
from app.models.tables import asset, chapter, novel_analysis, project, screenplay
from app.models.tables import job as job_table
from app.prompts import load_prompt
from app.providers.base import ProviderError
from app.providers.text.parameters import text_task_params
from app.schemas import (
    NovelAnalysisOutput,
    ScreenplayOutput,
    ScreenplayScene,
    StoryReviewOutput,
)
from app.services.asset_matching import names_match
from app.services.errors import ServiceError, bad_request, conflict, not_found
from app.services.job_service import JobService
from app.services.provider_service import ProviderService
from app.services.signature_service import (
    normalize_text,
    screenplay_review_signature,
    screenplay_signature,
)
from app.services.utils import (
    json_dumps,
    json_loads,
    row_dict,
    sanitize_error_message,
    utc_now,
)

logger = logging.getLogger(__name__)

_REVISION_CONFLICT_REASON = "内容在生成期间已被编辑，生成结果未覆盖当前版本"
_JOB_STOPPED_REASON = "写作任务已取消或终止，已停止处理且未写入结果"

# 提取和确认共用有界修正流程，每轮都重新校验覆盖、空间和原文事实。
_STORY_REPAIR_MAX_ROUNDS = 3
_SOURCE_REVIEW_BATCH_SIZE = 4
_SOURCE_EXTRACTION_BATCH_SIZE = 4
# 中转线路 TLS 抖动、网关断连会让单次调用失败；同一轮内允许有界重试。
# 模型请求可能已被供应商计费，不能把重试当作免费调用或无限扩大次数。
_REVIEW_CALL_ATTEMPTS = 2
_REPAIR_CALL_ATTEMPTS = 2
_RETRY_DELAY_SECONDS = 1.0


class _WritingJobStopped(Exception):
    """任务已取消或终止，处理器不得继续调用模型或回写状态。"""


def screenplay_source_passages(
    source_text: str,
    *,
    max_chars: int = 420,
) -> list[dict[str, str]]:
    """把原文按自然段聚合为有长度上限的可追踪片段。"""
    if max_chars < 2:
        raise ValueError("max_chars 必须至少为 2")
    blocks = [
        block.strip()
        for block in re.split(r"\n\s*\n", normalize_text(str(source_text or "")))
        if block.strip() and block.strip() != "——"
    ]
    grouped: list[str] = []
    current = ""
    for block in blocks:
        while block:
            if len(block) > max_chars:
                # 长自然段也要拆分，否则整章无空行时只产生一个 P 编号。
                cut = max(block.rfind(mark, 0, max_chars + 1) + 1 for mark in "。！？；")
                if cut < max_chars // 2:
                    cut = max(block.rfind(mark, 0, max_chars + 1) + 1 for mark in "，,\n")
                if cut < max_chars // 2:
                    cut = max_chars
                part, block = block[:cut].strip(), block[cut:].strip()
            else:
                part, block = block, ""
            candidate = f"{current}\n\n{part}" if current else part
            if current and len(candidate) > max_chars:
                grouped.append(current)
                current = part
            else:
                current = candidate
    if current:
        grouped.append(current)
    return [
        {"source_ref": f"P{index:03d}", "text": text}
        for index, text in enumerate(grouped, start=1)
    ]


def validate_screenplay_source_coverage(
    content: dict[str, Any],
    source_text: str,
) -> list[str]:
    """收集覆盖问题，交给修正流程处理；未解决时不得确认。"""
    expected = {
        item["source_ref"] for item in screenplay_source_passages(source_text)
    }
    actual = {
        str(source_ref).strip()
        for scene in content.get("scenes", [])
        if isinstance(scene, dict)
        for source_ref in (scene.get("source_refs") or [])
        if str(source_ref).strip()
    }
    missing = sorted(expected - actual)
    unknown = sorted(actual - expected)
    warnings: list[str] = []
    if missing:
        warnings.append("剧本未覆盖原文段落：" + "、".join(missing))
    if unknown:
        warnings.append("剧本引用了不存在的原文段落：" + "、".join(unknown))
    return warnings


_SPATIAL_PAIR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("客厅", "厨房"),
    ("卧室", "客厅"),
    ("玄关", "公共走廊"),
    ("门外", "门内"),
    ("屋外", "屋内"),
    ("室外", "室内"),
    ("店门口", "店内"),
    ("楼外", "大堂"),
    ("走廊", "办公室"),
    ("走廊", "病房"),
    ("走廊", "教室"),
    ("院内", "屋内"),
    ("院外", "院内"),
    ("殿外", "殿内"),
    ("堂外", "堂内"),
    ("楼道", "屋内"),
    ("车外", "车内"),
    ("门廊", "室内"),
)
# 量词用惰性：贪婪匹配会把 end() 推到句尾的第二个「门」之后
# （「他推开门走进店内，门在身后合上」→ tail 只剩「在身后合上」），
# 使跨空间描述被整段跳过，检测结果取决于句中是否恰好再出现一次「门」。
_DOOR_CROSSING_PATTERN = re.compile(
    r"(?:打开|推开|拉开|解开|开启|开了)[^。！？\n]{0,40}?(?:门|锁)"
    r"|(?:门|锁)[^。！？\n]{0,40}?(?:打开|推开|拉开|解开|开启|开了)"
)
_NON_ROOM_DOOR_OR_LOCK_PATTERN = re.compile(
    r"(?:手机|屏幕|密码|抽屉|柜子?|衣柜|橱柜|冰箱|箱子?|行李箱|手提箱|保险箱|日记本|笔记本|电脑|平板|锁屏)[门的]?[门锁]"
    r"|(?:柜门|抽屉锁|冰箱门|手机锁|屏幕锁|密码锁)"
)
# 「走进来」「进门」是进入本场自身空间（例如玄关场次里客人进门），不构成跨空间，
# 因此在动词后排除「来」「门」。
_ENTER_SPACE_VERB_PATTERN = re.compile(r"(?:走进|进入|跨进|冲进|跑进)(?![来门])")
_NON_SPACE_ENTER_TARGETS = (
    "界面",
    "页面",
    "聊天",
    "系统",
    "状态",
    "模式",
    "程序",
    "应用",
    "视野",
    "眼帘",
    "梦境",
    "回忆",
    "话题",
    "正题",
)
_INTERIOR_MENTION_PATTERN = re.compile(
    r"店里|店内|屋里|屋内|室内|大堂内|殿内|堂内|车内|办公室内|病房内|教室内|房间内|房内"
)
_INTERIOR_ROOM_KEYWORDS = (
    "客厅",
    "卧室",
    "厨房",
    "书房",
    "餐厅",
    "卫生间",
    "浴室",
    "阳台",
    "玄关",
    "办公室",
    "会议室",
    "病房",
    "教室",
    "公寓",
    "宿舍",
    "房间",
    "屋内",
    "室内",
    "屋",
    "室",
    "房",
    "厅",
    "馆",
    "店",
    "阁",
    "堂",
    "殿",
)
_INTERIOR_NON_PERSON_MOTION_PATTERN = re.compile(
    r"(?:风|冷风|寒风|微风|雨|光|阳光|月光|灯光|暖光|冷光|声音|雾|气息|烟|香味)[^。！？\n]{0,8}(?:吹|照|洒|透|灌|飘|涌|漫|传)进"
)


def _crossed_space_after_door(tail: str, scene_name: str) -> bool:
    """开门/开锁后是否进入了与本场不同的视觉空间。

    进入的空间名若已包含在本场 `scene_name` 里（玄关场次写「走进玄关」、客厅
    场次写「走进客厅」），说明人物进的就是本场空间，不需要拆场。
    """
    name = str(scene_name or "")

    def _is_own_space(text: str) -> bool:
        for size in (4, 3, 2):
            candidate = text[:size]
            if not candidate:
                continue
            if candidate in name:
                return True
            # 「店内」「大堂内」这类带方位后缀的说法，与场次名的地点本体比对：
            # 「烧烤店」是同一空间，「烧烤店门口」在门外，仍属跨空间。
            trimmed = candidate.rstrip("内里中")
            if trimmed and trimmed != candidate and name.endswith(trimmed):
                return True
        if text[:2] in {"屋内", "屋里", "室内", "房内", "房间"}:
            # 场次名本身是室内空间（且非门口/门外/走廊/过道等外部区域）时，「屋内/室内」指本场自身。
            is_exterior_scene = any(
                ext in name
                for ext in (
                    "门外",
                    "门口",
                    "屋外",
                    "室外",
                    "走廊",
                    "楼道",
                    "院外",
                    "街",
                )
            )
            if not is_exterior_scene and any(room in name for room in _INTERIOR_ROOM_KEYWORDS):
                return True
        return False

    for match in _ENTER_SPACE_VERB_PATTERN.finditer(tail):
        after = tail[match.end() : match.end() + 6]
        if any(after.startswith(non_space) for non_space in _NON_SPACE_ENTER_TARGETS):
            continue
        if _is_own_space(after[:4]):
            continue
        return True
    for match in _INTERIOR_MENTION_PATTERN.finditer(tail):
        if _is_own_space(match.group()):
            continue
        # 寒风吹进屋内、光透进室内等非人物移动描述不视为人物跨空间。
        prefix = tail[max(0, match.start() - 16) : match.start()]
        if _INTERIOR_NON_PERSON_MOTION_PATTERN.search(prefix):
            continue
        return True
    return False


def screenplay_spatial_issues(content: dict[str, Any]) -> list[str]:
    """识别一个场次中可确定的跨视觉空间动作，避免单场绑定多张场景图。"""
    issues: list[str] = []
    for scene in content.get("scenes", []):
        if not isinstance(scene, dict):
            continue
        action = str(scene.get("action") or "").strip()
        if not action:
            continue
        reasons: list[str] = []
        scene_name = str(scene.get("scene_name") or "")
        for left, right in _SPATIAL_PAIR_PATTERNS:
            if left in action and right in action:
                crossed = any(
                    target not in scene_name
                    and re.search(
                        rf"(?:走进|进入|跨进|冲进|跑进|来到|走到|端到|移到|涌入)"
                        rf"[^。！？\n]{{0,8}}{re.escape(target)}",
                        action,
                    )
                    for target in (left, right)
                )
                if crossed or (left in scene_name and right in scene_name):
                    reasons.append(f"同时出现“{left}”与“{right}”")
        for door_match in _DOOR_CROSSING_PATTERN.finditer(action):
            if _NON_ROOM_DOOR_OR_LOCK_PATTERN.search(door_match.group()):
                continue
            tail = action[door_match.end() : door_match.end() + 120]
            if _crossed_space_after_door(tail, scene.get("scene_name") or ""):
                reasons.append("开门或开锁后进入了另一视觉空间")
                break
        if reasons:
            issues.append(
                f"场次 {scene.get('scene_no')}「{scene.get('scene_name') or '未命名'}」"
                f"疑似跨越多个视觉空间：{'、'.join(dict.fromkeys(reasons))}。"
                "请从空间变化处拆成新场次，并用 transition_to_next 承接动作"
            )
    return issues


def screenplay_identity_issues(content: dict[str, Any]) -> list[str]:
    """角色字段只保留单一规范姓名，避免解释性名称流入素材与对白绑定。"""
    issues: list[str] = []
    for scene in content.get("scenes", []):
        if not isinstance(scene, dict):
            continue
        names = list(scene.get("characters") or []) + [
            item.get("speaker", "") for item in scene.get("dialogue", [])
            if isinstance(item, dict)
        ]
        invalid = list(dict.fromkeys(
            name for name in names
            if isinstance(name, str) and re.search(r"[/／]|同一角色|原文前后姓名", name)
        ))
        if invalid:
            issues.append(
                f"场次 {scene.get('scene_no')} 的人物名混用了别名或说明："
                + "、".join(invalid)
                + "。characters 和 dialogue.speaker 必须统一为原文可证实的单一姓名"
            )
    return issues


def _single_scene_issue_target(
    issues: list[str], scenes: list[dict[str, Any]] | None = None,
) -> int | None:
    """只在每条问题都明确指向同一场且无跨场范围时，允许定向修复。"""
    targets: set[int] = set()
    for issue in issues:
        if re.search(r"拆场|拆成|拆分.*场|新增.*场|缺少承接场次|合并.*场", issue):
            return None
        if re.search(
            r"(?:场次|场景|场|scenes?)\s*\d+\s*"
            r"(?:至|到|与|和|及|、|[,，/＆&+~～—–-]|and|to)\s*"
            r"(?:(?:场次|场景|场|scenes?)\s*)?\d+",
            issue, re.I,
        ):
            return None
        found = re.findall(r"(?:场次|场景|场|scene)\s*(\d+)", issue, re.I)
        if len(found) == 1:
            targets.add(int(found[0]))
            continue
        elif len(found) > 1:
            return None
        if scenes:
            ref_matches = re.findall(r"\b[Pp](\d+)\b", issue)
            if ref_matches:
                p_refs = {f"P{int(m):03d}" for m in ref_matches}
                matching_scene_nos = {
                    int(s["scene_no"])
                    for s in scenes
                    if p_refs.intersection(set(s.get("source_refs") or []))
                }
                if len(matching_scene_nos) == 1:
                    targets.add(next(iter(matching_scene_nos)))
                    continue
        return None
    return next(iter(targets)) if len(targets) == 1 else None


def _screenplay_key_prop_issues(
    content: dict[str, Any],
    required_props: list[str],
    registry: dict[str, list[dict[str, Any]]],
    source_text: str,
) -> list[str]:
    """只核对本章当前原文分析确立的关键道具，不强加其他章节的素材。"""
    declared = [name for scene in content.get("scenes", []) for name in scene.get("props", [])]
    issues: list[str] = []
    for name in dict.fromkeys(required_props):
        labels = [name]
        for item in registry["prop"]:
            candidates = [item["name"], *item["aliases"]]
            if any(names_match(name, candidate, "prop") for candidate in candidates):
                labels = candidates
                break
        # 旧分析可能把解释或阶段状态写进名称；无法在原文定位时交给语义复核，
        # 不用旧名称阻止模型按原文纠正道具名称和状态。
        if not any(label in source_text for label in labels):
            continue
        if not any(names_match(value, label, "prop") for value in declared for label in labels):
            issues.append(
                f"本章关键道具「{name}」未在任何场次的 props 中落实。"
                "请按原文恢复到实际使用该物品的场次，不得因素材尚未建档而删除"
            )
    return issues


def ensure_screenplay_source_coverage(
    content: dict[str, Any],
    source_text: str,
) -> list[str]:
    """确认前补齐唯一原文段落的兼容引用，并返回仍未解决的覆盖问题。"""
    passages = screenplay_source_passages(source_text)
    scenes = content.get("scenes", [])
    has_any_ref = any(
        scene.get("source_refs")
        for scene in scenes
        if isinstance(scene, dict)
    )
    if len(passages) == 1 and not has_any_ref and scenes:
        # 只有一个原文段落时不存在归属歧义，可安全回填；多段原文禁止猜测。
        first_scene = next((scene for scene in scenes if isinstance(scene, dict)), None)
        if first_scene is not None:
            first_scene["source_refs"] = [passages[0]["source_ref"]]
    return validate_screenplay_source_coverage(content, source_text)


def _screenplay_validation_error_detail(exc: ValidationError, *, limit: int = 400) -> str:
    """把 Pydantic 校验错误转成包含字段路径的可读信息，避免向用户暴露裸 500。"""
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error.get("loc", ()))
        message = str(error.get("msg", "")).strip()
        parts.append(f"{location}: {message}" if location else message)
    detail = "剧本内容校验失败：" + "；".join(parts)
    return detail[:limit]


def clean_screenplay_props(content: dict[str, Any]) -> dict[str, Any]:
    """规范化已声明的关键道具（去空、去重），但不清洗具体物品名称。

    props 是否关键由剧情/模型声明决定，不能仅凭「手机」「门锁」等通用名称删除，
    否则会误删承担核心剧情（如承载唯一录音的手机）的合法道具。日常杂物不得建卡
    的约束由素材审计在要求素材时收敛，见 asset_service._screenplay_asset_requirements。
    """
    if not isinstance(content, dict):
        return content
    scenes = content.get("scenes")
    if not isinstance(scenes, list):
        return content
    cleaned_scenes: list[dict[str, Any]] = []
    for scene in scenes:
        if isinstance(scene, dict):
            scene_copy = dict(scene)
            if "props" in scene_copy and isinstance(scene_copy["props"], list):
                scene_copy["props"] = list(dict.fromkeys(
                    str(item).strip() for item in scene_copy["props"] if str(item).strip()
                ))
            cleaned_scenes.append(scene_copy)
        else:
            cleaned_scenes.append(scene)
    content_copy = dict(content)
    content_copy["scenes"] = cleaned_scenes
    return content_copy


def _normalize_review_ref(raw: str) -> str:
    """提取标准化段落号，如 'p1' -> 'P001', 'P001: xxx' -> 'P001'。"""
    match = re.search(r"\b[Pp](\d+)\b", str(raw))
    if match:
        return f"P{int(match.group(1)):03d}"
    return str(raw).strip()


def _extract_covered_review_refs(
    output_refs: list[str],
    expected_refs: set[str],
    issues: list[str] | None = None,
) -> set[str]:
    """从模型输出的 checked_refs 及 issues 中提取已实际覆盖的段落号集合。"""
    covered: set[str] = set()
    for ref in output_refs:
        raw = str(ref).strip()
        if raw in expected_refs:
            covered.add(raw)
            continue
        norm = _normalize_review_ref(raw)
        if norm in expected_refs:
            covered.add(norm)
            continue
        for exp in expected_refs:
            if exp in raw or exp.lower() in raw.lower():
                covered.add(exp)
    if issues:
        for issue in issues:
            for exp in expected_refs:
                if re.search(rf"\b{re.escape(exp)}\b", str(issue), re.IGNORECASE):
                    covered.add(exp)
    return covered


def _review_issue_keys(issues: list[str], cache: dict[str, Any]) -> set[str]:
    """同一原文事实按证据识别，避免换一种问题措辞后漏掉回退。"""
    grounded: dict[str, str] = {}
    for output in cache.values():
        if not isinstance(output, StoryReviewOutput):
            continue
        for finding in output.findings:
            grounded[finding.issue] = screenplay_signature({
                "ref": _normalize_review_ref(finding.ref), "kind": finding.kind,
                "quote": re.sub(r"\s+", "", finding.source_quote),
            })
    return {grounded.get(issue, issue) for issue in issues}


class WritingService:
    def __init__(
        self,
        database: Database | None = None,
        jobs: JobService | None = None,
    ) -> None:
        self.database = database or db
        self.jobs = jobs or JobService(self.database)
        self.providers = ProviderService(self.database)

    def _project(self, project_id: str) -> dict[str, Any]:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(project).where(project.c.id == project_id)).first()
            )
        if record is None:
            raise not_found("项目")
        return record

    def _chapter(self, chapter_id: str) -> dict[str, Any]:
        """章节记录：正文与签名的归属方。"""
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(chapter).where(chapter.c.id == chapter_id)).first()
            )
        if record is None:
            raise not_found("章节")
        return record

    def _scene_asset_names(self, project_id: str) -> list[dict[str, Any]]:
        """项目内已有的场景素材名（含别名），供剧本阶段锚定 scene_name。"""
        return self._project_asset_registry(project_id)["scene"]

    def _project_asset_registry(
        self,
        project_id: str,
        analysis_content: dict[str, Any] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """项目内已有的核心资产基准（角色、场景、道具，含别名），供剧本阶段全面锚定。

        小说正文与素材库是全剧资产的唯一真源。剧本的角色出场、场次命名与道具使用必须
        严格复用此基准，杜绝剧本模型自创别名导致分镜绑定失败。若素材库尚无某类素材，
        优先从小说的结构化分析（main_characters, locations, key_props）中提取基准。
        """
        registry: dict[str, list[dict[str, Any]]] = {
            "character": [],
            "scene": [],
            "prop": [],
        }
        with self.database.engine.connect() as connection:
            for row in connection.execute(
                select(asset.c.asset_type, asset.c.name, asset.c.profile_json).where(
                    asset.c.project_id == project_id
                )
            ):
                if row.asset_type in registry:
                    profile = json_loads(row.profile_json, {})
                    aliases = profile.get("aliases")
                    registry[row.asset_type].append(
                        {
                            "name": row.name,
                            "aliases": aliases if isinstance(aliases, list) else [],
                        }
                    )
        if analysis_content and isinstance(analysis_content, dict):
            def _append(asset_type: str, raw_name: Any) -> None:
                cleaned = str(raw_name or "").strip()
                if not cleaned:
                    return
                if any(
                    names_match(cleaned, item["name"], asset_type)
                    or any(
                        names_match(cleaned, alias, asset_type)
                        for alias in item["aliases"]
                    )
                    for item in registry[asset_type]
                ):
                    return
                registry[asset_type].append({"name": cleaned, "aliases": []})

            # 角色与道具：本章分析新引入的对象逐条补进清单，否则从第二章起
            # 素材库非空，新角色/新信物永远进不了基准清单，剧本只能自创名字。
            for name in analysis_content.get("main_characters") or []:
                _append("character", name)
            for name in analysis_content.get("key_props") or []:
                _append("prop", name)
            # 场景例外：分析里的 locations 是「公司」「主角公寓」这类粗粒度地点，
            # 而场景素材是按单一视觉空间建档的。素材库已有场景时把粗名混进清单，
            # 会诱导剧本写出粗粒度场次名，进而分裂出重复场景素材。
            # 因此只在素材库完全没有场景素材（首章）时才用分析地点兜底。
            if not registry["scene"]:
                for name in analysis_content.get("locations") or []:
                    _append("scene", name)
        return registry

    def _chapter_analysis_content(self, chapter_record: dict[str, Any]) -> dict[str, Any]:
        record = self._content_record(novel_analysis, chapter_record["id"])
        if record and record["source_signature"] == chapter_record["source_signature"]:
            return record["content"]
        return {}

    def _reusable_analysis(self, chapter_record: dict[str, Any]) -> dict[str, Any]:
        record = self._content_record(novel_analysis, chapter_record["id"])
        if (
            not record or record["status"] not in {"ready", "confirmed"}
            or record["source_signature"] != chapter_record["source_signature"]
            or record.get("error")
        ):
            return {}
        try:
            return NovelAnalysisOutput.model_validate(record["content"]).model_dump(mode="json")
        except ValidationError:
            return {}

    def _chapter_asset_registry(
        self, chapter_record: dict[str, Any], analysis_content: dict[str, Any] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        return self._project_asset_registry(
            chapter_record["project_id"],
            analysis_content=(
                analysis_content if analysis_content is not None
                else self._chapter_analysis_content(chapter_record)
            ),
        )

    def _job_active(self, job_id: str | None, connection: Any = None) -> bool:
        # 兼容无持久化任务的直接调用；真实任务必须仍存在且处于非终态。
        if not job_id or getattr(self.jobs, "repository", None) is None:
            return True
        with (
            nullcontext(connection) if connection is not None else self.database.engine.connect()
        ) as connection:
            status = connection.scalar(select(job_table.c.status).where(job_table.c.id == job_id))
        return status in NON_TERMINAL_STATUSES

    def _raise_if_job_stopped(self, job_id: str | None, connection: Any = None) -> None:
        if not self._job_active(job_id, connection):
            raise _WritingJobStopped(_JOB_STOPPED_REASON)

    def _content_record(self, table: Any, chapter_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            record = row_dict(
                connection.execute(select(table).where(table.c.chapter_id == chapter_id)).first()
            )
        if record is None:
            return None
        content = json_loads(record["content_json"], {})
        record["content_json"] = content
        record["content"] = content
        record["error"] = sanitize_error_message(record.get("error", ""))
        return record

    def _empty_record(self, chapter_id: str, *, with_own_signature: bool) -> dict[str, Any]:
        record: dict[str, Any] = {
            "chapter_id": chapter_id,
            "content_json": {},
            "content": {},
            "status": "draft",
            "source_signature": "",
            "revision": 0,
            "generated_by": "",
            "error": "",
            "updated_at": "",
            "is_stale": False,
        }
        if with_own_signature:
            record["own_signature"] = ""
        return record

    def get_analysis(self, chapter_id: str) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        record = self._content_record(novel_analysis, chapter_id)
        if record is None:
            return self._empty_record(chapter_id, with_own_signature=False)
        record["is_stale"] = bool(
            record["source_signature"]
            and record["source_signature"] != current_chapter["source_signature"]
        )
        return record

    def get_screenplay(self, chapter_id: str) -> dict[str, Any]:
        current_chapter = self._chapter(chapter_id)
        record = self._content_record(screenplay, chapter_id)
        if record is None:
            return self._empty_record(chapter_id, with_own_signature=True)
        record["is_stale"] = bool(
            record["source_signature"]
            and record["source_signature"] != current_chapter["source_signature"]
        )
        record["requires_source_review"] = record.get("source_review_signature") != (
            screenplay_review_signature(
                current_chapter["source_signature"], record["own_signature"],
            )
        )
        return record

    def _save_content(
        self,
        *,
        table: Any,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        status: str,
        generated_by: str = "",
        error: str = "",
        expected_revision: int | None = None,
        preserve_generating: bool = False,
        source_review_signature: str = "",
        reject_generating: bool = False,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        chapter_id = chapter_record["id"]
        now = utc_now()
        with self.database.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                # 只锁短落库事务，防止状态/原文在校验和写入之间被另一请求改变。
                begin_immediate(connection)
            self._raise_if_job_stopped(job_id, connection)
            existing = row_dict(
                connection.execute(select(table).where(table.c.chapter_id == chapter_id)).first()
            )
            current_revision = existing["revision"] if existing else 0
            if expected_revision is not None and current_revision != expected_revision:
                return None
            if (
                (status == "confirmed" or reject_generating)
                and existing and existing["status"] == "generating"
            ):
                raise conflict("剧本在剧情复核期间开始重新生成，请等待生成完成后再确认")
            if preserve_generating and existing and existing["status"] == "generating":
                # 生成任务在跑时的用户草稿保存：内容照存，状态保持 generating。
                # 否则「生成中」标记被抹成 ready 而任务实际还在跑（H1 残留 /
                # 报告 3.8:210）。生成结果落库走 expected_revision 条件写入，
                # 不经过这个分支；那条路径跳过时由 _revert_generating_status 收尾。
                status = "generating"
            values: dict[str, Any] = {
                "content_json": json_dumps(content),
                "status": status,
                "source_signature": chapter_record["source_signature"],
                "revision": current_revision + 1,
                "generated_by": generated_by,
                "error": sanitize_error_message(error),
                "updated_at": now,
            }
            if "own_signature" in table.c:
                values["own_signature"] = screenplay_signature(content)
                values["source_review_signature"] = source_review_signature
                if status == "confirmed" or expected_revision is not None:
                    latest_source = connection.scalar(
                        select(chapter.c.source_signature).where(chapter.c.id == chapter_id)
                    )
                    if latest_source != chapter_record["source_signature"]:
                        raise conflict("原文在剧情复核期间发生变化，请基于最新原文重新确认")
            if existing:
                statement = update(table).where(table.c.chapter_id == chapter_id)
                if expected_revision is not None:
                    statement = statement.where(table.c.revision == expected_revision)
                result = connection.execute(statement.values(**values))
                if result.rowcount != 1:
                    # 无期望修订号时目标行在执行前仍存在，命中 0 行说明并发删除
                    # 窗口内内容已消失，必须明确报错而不是静默成功。
                    if expected_revision is not None:
                        return None
                    raise not_found("写作内容")
            else:
                connection.execute(insert(table).values(chapter_id=chapter_id, **values))
        getter = self.get_screenplay if table is screenplay else self.get_analysis
        return getter(chapter_id)

    def _set_status(
        self,
        table: Any,
        chapter_id: str,
        status: str,
        error: str = "",
        *,
        expected_revision: int | None = None,
        job_id: str | None = None,
    ) -> int | None:
        now = utc_now()
        with self.database.engine.begin() as connection:
            if job_id and connection.dialect.name == "sqlite":
                begin_immediate(connection)
            if not self._job_active(job_id, connection):
                return None
            existing = row_dict(
                connection.execute(
                    select(table.c.chapter_id, table.c.revision).where(
                        table.c.chapter_id == chapter_id
                    )
                ).first()
            )
            current_revision = existing["revision"] if existing else 0
            if expected_revision is not None and current_revision != expected_revision:
                return None
            if existing:
                statement = update(table).where(table.c.chapter_id == chapter_id)
                if expected_revision is not None:
                    statement = statement.where(table.c.revision == expected_revision)
                result = connection.execute(
                    statement.values(
                        status=status,
                        error=sanitize_error_message(error),
                        updated_at=now,
                    )
                )
                if expected_revision is not None and result.rowcount != 1:
                    return None
                return current_revision
            values: dict[str, Any] = {
                "chapter_id": chapter_id,
                "content_json": "{}",
                "status": status,
                "source_signature": "",
                "revision": 0,
                "generated_by": "",
                "error": sanitize_error_message(error),
                "updated_at": now,
            }
            if "own_signature" in table.c:
                values["own_signature"] = ""
            connection.execute(insert(table).values(**values))
            return current_revision

    def _revert_generating_status(
        self, table: Any, chapter_id: str, *, job_id: str | None = None,
    ) -> None:
        """建任务失败时把 generating 状态回退为 ready（有内容）或 draft（空行）。

        queue_analysis/queue_screenplay 在 jobs.create 抛异常时调用，
        避免内容行永久停在 generating 导致前端一直显示「生成中」。
        """
        now = utc_now()
        with self.database.engine.begin() as connection:
            if job_id and connection.dialect.name == "sqlite":
                begin_immediate(connection)
            if not self._job_active(job_id, connection):
                return
            existing = row_dict(
                connection.execute(
                    select(table.c.chapter_id, table.c.status, table.c.content_json).where(
                        table.c.chapter_id == chapter_id
                    )
                ).first()
            )
            if existing is None or existing["status"] != "generating":
                return
            fallback = (
                "ready"
                if (existing.get("content_json") or "") not in ("", "{}")
                else "draft"
            )
            connection.execute(
                update(table)
                .where(table.c.chapter_id == chapter_id, table.c.status == "generating")
                .values(status=fallback, updated_at=now)
            )

    @staticmethod
    def _expected_revision(
        input_data: dict[str, Any],
        current: dict[str, Any],
    ) -> int | None:
        if "expected_revision" in input_data:
            value = input_data["expected_revision"]
            if type(value) is int and value >= 0:
                return value
            return None
        if current["status"] == "generating":
            return current["revision"]
        return None

    @staticmethod
    def _skipped_result(
        generated_content: dict[str, Any], *, reason: str = _REVISION_CONFLICT_REASON,
    ) -> dict[str, Any]:
        return {
            "skipped": True,
            "reason": reason,
            "generated_content": generated_content,
        }

    def update_analysis(self, chapter_id: str, values: dict[str, Any]) -> dict[str, Any]:
        chapter_record = self._chapter(chapter_id)
        content = (
            values.get("content")
            if values.get("content") is not None
            else values.get("content_json")
        )
        if content is None:
            raise bad_request("必须提供 content 或 content_json")
        try:
            NovelAnalysisOutput.model_validate(content)
        except ValidationError as exc:
            raise bad_request(_screenplay_validation_error_detail(exc)) from exc
        saved = self._save_content(
            table=novel_analysis,
            chapter_record=chapter_record,
            content=content,
            status=values.get("status", "ready"),
            preserve_generating=True,
        )
        assert saved is not None
        return saved

    def update_screenplay(self, chapter_id: str, values: dict[str, Any]) -> dict[str, Any]:
        chapter_record = self._chapter(chapter_id)
        content = (
            values.get("content")
            if values.get("content") is not None
            else values.get("content_json")
        )
        if content is None:
            raise bad_request("必须提供 content 或 content_json")
        status = values.get("status", "ready")
        skip_review = bool(values.get("skip_review", False))
        repair_rounds = 0
        expected_revision = values.get("expected_revision")
        current = self.get_screenplay(chapter_id)
        if expected_revision is not None and expected_revision != current["revision"]:
            raise conflict("剧本版本已更新，请刷新后再保存或确认，未覆盖较新版本")
        if status == "confirmed" and current["status"] == "generating":
            raise conflict("剧本正在生成中，请等待生成完成后再确认")
        try:
            validated = ScreenplayOutput.model_validate(content)
        except ValidationError as exc:
            detail = _screenplay_validation_error_detail(exc)
            if status != "confirmed":
                raise bad_request(detail) from exc
            repaired = self._run_async_safely(self._repair_story_issues(
                chapter_record=chapter_record, content=content, issues=[detail],
            ))
            if repaired is None:
                raise bad_request(detail) from exc
            try:
                validated = ScreenplayOutput.model_validate(repaired)
            except ValidationError as repair_exc:
                raise bad_request(_screenplay_validation_error_detail(repair_exc)) from repair_exc
            repair_rounds = 1
        content = validated.model_dump(mode="json")
        content = clean_screenplay_props(content)
        review_signature = ""
        expected_signature = screenplay_review_signature(
            chapter_record["source_signature"], screenplay_signature(content),
        )
        review_is_current = (
            current.get("source_review_signature") == expected_signature
            and not current.get("error")
        )
        if review_is_current:
            review_signature = expected_signature
            if status == "confirmed" and current["status"] == "confirmed":
                return {**current, "warnings": [], "repair_rounds": 0}
        if status == "confirmed":
            expected_revision = current["revision"]
            if skip_review or review_is_current:
                review_signature = expected_signature
            else:
                content, issues, story_repair_rounds, review_failed = self._run_async_safely(
                    self._review_and_repair_screenplay(
                        chapter_record, content,
                    )
                )
                repair_rounds += story_repair_rounds
                if issues:
                    detail = "剧本不能确认：剧本剧情复核未通过"
                    if repair_rounds:
                        detail += "（自动修复后仍存在）"
                    detail += "：" + "；".join(issues)
                    if (
                        review_failed
                        and repair_rounds == 0
                        and current["status"] == "confirmed"
                        and not current["requires_source_review"]
                        and current["own_signature"] == screenplay_signature(content)
                    ):
                        # 旧版内容已有有效确认，重试时的供应商故障不应撤销它。
                        raise conflict(detail)
                    progressed = self._save_story_repair_progress(
                        chapter_record=chapter_record,
                        content=content,
                        current_revision=expected_revision,
                        error=detail,
                    )
                    raise ServiceError(409, detail, data={"saved_screenplay": progressed})
                review_signature = screenplay_review_signature(
                    chapter_record["source_signature"], screenplay_signature(content),
                )
        saved = self._save_content(
            table=screenplay,
            chapter_record=chapter_record,
            content=content,
            status=status,
            preserve_generating=True,
            expected_revision=expected_revision,
            source_review_signature=review_signature,
            error="",
        )
        if saved is None:
            raise conflict("剧本在剧情复核期间已被编辑，已保留人工修改，请刷新后重新确认")
        saved["warnings"] = []
        saved["repair_rounds"] = repair_rounds
        return saved

    async def _review_and_repair_screenplay(
        self,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        *,
        provider_id: str | None = None,
        asset_registry: dict[str, list[dict[str, Any]]] | None = None,
        analysis_content: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> tuple[dict[str, Any], list[str], int, bool]:
        """复检修正稿，缓存相同输入；退化或回退时保留较好的待处理版本。"""
        previous_issues: list[str] = []
        best_content = deepcopy(content)
        best_issues: list[str] | None = None
        resolved_issues: set[str] = set()
        last_issues: set[str] = set()
        review_cache: dict[str, Any] = {}
        if analysis_content is None:
            analysis_content = self._chapter_analysis_content(chapter_record)
        if asset_registry is None:
            asset_registry = self._chapter_asset_registry(chapter_record, analysis_content)
        for repair_rounds in range(_STORY_REPAIR_MAX_ROUNDS + 1):
            self._raise_if_job_stopped(job_id)
            coverage_issues = ensure_screenplay_source_coverage(
                content, chapter_record["source_text"],
            )
            spatial_issues = screenplay_spatial_issues(content)
            identity_issues = screenplay_identity_issues(content)
            prop_issues = _screenplay_key_prop_issues(
                content, analysis_content.get("key_props", []), asset_registry,
                chapter_record["source_text"],
            )
            issues = coverage_issues + spatial_issues + identity_issues + prop_issues
            try:
                story_issues = await self._fetch_source_review_issues(
                    chapter_record, content, provider_id=provider_id,
                    asset_registry=asset_registry, job_id=job_id, review_cache=review_cache,
                )
            except ServiceError as exc:
                # 复核服务失败不能当成“没有问题”，也不能让此前的修正稿丢失。
                return content, issues + [exc.detail], repair_rounds, True
            issues.extend(story_issues)
            current_issues = _review_issue_keys(issues, review_cache)
            regressed = bool(current_issues.intersection(resolved_issues))
            if best_issues is not None and (regressed or len(issues) > len(best_issues)):
                reason = "自动修复使已解决的问题回退" if regressed else "自动修复引入更多事实问题"
                if repair_rounds == _STORY_REPAIR_MAX_ROUNDS:
                    return best_content, [
                        *best_issues, reason + "，已保留此前较好的版本",
                    ], repair_rounds, False
                previous_issues.append(
                    reason + "，该候选稿已被拒绝；后续从保留版本修正，不得重复此前改法："
                    + "；".join(issues)
                )
                content, issues = deepcopy(best_content), list(best_issues)
                coverage_issues = ensure_screenplay_source_coverage(
                    content, chapter_record["source_text"],
                )
                spatial_issues = screenplay_spatial_issues(content)
                identity_issues = screenplay_identity_issues(content)
                prop_issues = _screenplay_key_prop_issues(
                    content, analysis_content.get("key_props", []), asset_registry,
                    chapter_record["source_text"],
                )
                hard_issues = set(coverage_issues + spatial_issues + identity_issues + prop_issues)
                story_issues = [issue for issue in issues if issue not in hard_issues]
            else:
                best_content, best_issues = deepcopy(content), list(issues)
                resolved_issues.update(last_issues - current_issues)
                last_issues = current_issues
            if not issues or repair_rounds == _STORY_REPAIR_MAX_ROUNDS:
                return content, issues, repair_rounds, False
            logger.info("剧本 %s 第 %d 轮自动修正：%s",
                        chapter_record["id"], repair_rounds + 1, issues)
            scene_issues: dict[int, list[str]] = {}
            if (
                len(content["scenes"]) > 1 and not coverage_issues
                and not spatial_issues and not identity_issues and not prop_issues
            ):
                valid_scene_numbers = {scene["scene_no"] for scene in content["scenes"]}
                for issue in issues:
                    scene_no = _single_scene_issue_target([issue], scenes=content["scenes"])
                    if scene_no not in valid_scene_numbers:
                        # 跨场因果、未定位问题和需补场的遗漏不能猜测归属。
                        scene_issues.clear()
                        break
                    scene_issues.setdefault(scene_no, []).append(issue)
            if scene_issues:
                for scene_no, targeted_issues in sorted(scene_issues.items()):
                    self._raise_if_job_stopped(job_id)
                    try:
                        repaired = await self._repair_scene_story_issues(
                            chapter_record=chapter_record, content=content,
                            issues=targeted_issues, scene_no=scene_no,
                            provider_id=provider_id, previous_issues=previous_issues,
                            asset_registry=asset_registry, job_id=job_id,
                        )
                    except ServiceError as exc:
                        # 已补好的场次保留为草稿；后续调用失败不能丢失进度。
                        return content, issues + [exc.detail], repair_rounds + 1, True
                    self._raise_if_job_stopped(job_id)
                    if repaired is None:
                        return content, issues, repair_rounds + 1, False
                    content = clean_screenplay_props(repaired)
                previous_issues = list(dict.fromkeys(previous_issues + issues))
                continue
            repair = (
                self._repair_spatial_issues
                if (
                    spatial_issues and not coverage_issues
                    and not identity_issues and not story_issues and not prop_issues
                )
                else self._repair_story_issues
            )
            try:
                repaired = await repair(
                    chapter_record=chapter_record, content=content,
                    issues=issues, provider_id=provider_id,
                    previous_issues=previous_issues,
                    asset_registry=asset_registry, job_id=job_id,
                )
            except ServiceError as exc:
                return content, issues + [exc.detail], repair_rounds + 1, True
            self._raise_if_job_stopped(job_id)
            if repaired is None:
                return content, issues, repair_rounds + 1, False
            content = clean_screenplay_props(repaired)
            previous_issues = list(dict.fromkeys(previous_issues + issues))
        raise AssertionError("剧本复核轮次未正确结束")

    async def _fetch_source_review_issues(
        self, chapter_record: dict[str, Any], content: dict[str, Any],
        *, provider_id: str | None = None,
        asset_registry: dict[str, list[dict[str, Any]]] | None = None,
        job_id: str | None = None,
        review_cache: dict[str, Any] | None = None,
    ) -> list[str]:
        """一次分批调用同时核对剧情与对白，分别验证两份覆盖凭据。"""
        passages = screenplay_source_passages(chapter_record["source_text"])
        if not passages:
            raise conflict("小说原文为空，无法核对剧本，请先补充并保存原文")
        items = [{"ref": item["source_ref"], "text": item["text"]} for item in passages]
        try:
            project_record = self._project(chapter_record["project_id"])
            provider, config = self._provider(
                provider_id or project_record.get("default_text_provider_id")
            )
            dialogue_instructions = re.sub(
                r"(?<!screenplay\.)\bscenes\b",
                "screenplay.scenes",
                load_prompt("screenplay_dialogue_review")
                .replace("target_refs", "dialogue_target_refs")
                .replace("checked_refs", "dialogue_checked_refs"),
            )
            system_prompt = (load_prompt("screenplay_source_review")
                             + "\n\n【同次输出的对白专项核对】\n" + dialogue_instructions
                             + "\n对白专项规则仅约束对白问题，其他事实仍按全部 target_refs 核对。"
                             "合并返回 issues/findings，不得因没有引号对白而跳过剧情核对。"
                             "checked_refs 记录全部原文核对，"
                             "dialogue_checked_refs 单独记录对白核对。")
            issues: list[str] = []
            for start in range(0, len(items), _SOURCE_REVIEW_BATCH_SIZE):
                self._raise_if_job_stopped(job_id)
                batch = items[start:start + _SOURCE_REVIEW_BATCH_SIZE]
                expected_refs = {item["ref"] for item in batch}
                dialogue_refs = {
                    item["ref"] for item in batch
                    if any(mark in item["text"] for mark in '“"‘「『')
                    or bool(re.search(r"[说问道答喊叫笑叹回][：:]", item["text"]))
                }
                payload = {
                    "items": batch, "target_refs": sorted(expected_refs),
                    "dialogue_target_refs": sorted(dialogue_refs),
                    "context_items": items[max(0, start - 1):start] + items[
                        start + len(batch):start + len(batch) + 1
                    ],
                    "all_source_refs": [item["ref"] for item in items],
                    "screenplay": content, "asset_registry": asset_registry,
                }
                output = await self._generate_review_json(
                    provider, system_prompt=system_prompt, user_prompt=json_dumps(payload),
                    schema=StoryReviewOutput, params=config.get("params", {}),
                    job_id=job_id, review_cache=review_cache,
                )
                covered = _extract_covered_review_refs(
                    output.checked_refs, expected_refs, output.issues,
                )
                dialogue_covered = _extract_covered_review_refs(
                    output.dialogue_checked_refs or [], dialogue_refs,
                )
                # Mock 仅模拟形式；真实接口必须同时给出对白专项凭据。
                require_dialogue = bool(config.get("adapter") and config["adapter"] != "mock")
                missing = expected_refs - covered
                dialogue_missing = dialogue_refs - dialogue_covered if require_dialogue else set()
                issues.extend(output.issues)
                if missing or dialogue_missing:
                    retry_payload = {
                        **payload, "reminder": "补齐未覆盖的原文及对白核对凭据",
                        "target_refs": sorted(missing | dialogue_missing),
                        "dialogue_target_refs": sorted(dialogue_missing),
                        "items": [
                            item for item in batch if item["ref"] in missing | dialogue_missing
                        ],
                    }
                    retry = await self._generate_review_json(
                        provider, system_prompt=system_prompt,
                        user_prompt=json_dumps(retry_payload),
                        schema=StoryReviewOutput, params=config.get("params", {}),
                        job_id=job_id, review_cache=review_cache,
                    )
                    covered.update(_extract_covered_review_refs(
                        retry.checked_refs, missing, retry.issues,
                    ))
                    dialogue_covered.update(_extract_covered_review_refs(
                        retry.dialogue_checked_refs or [], dialogue_missing,
                    ))
                    issues.extend(retry.issues)
                if not expected_refs.issubset(covered):
                    raise conflict("剧本剧情复核未覆盖全部原文段落，不能确认")
                if require_dialogue and not dialogue_refs.issubset(dialogue_covered):
                    raise conflict("剧本对白复核未覆盖全部原文段落，不能确认")
            return list(dict.fromkeys(issues))
        except (ServiceError, _WritingJobStopped):
            raise
        except Exception as exc:
            raise conflict(
                "剧本剧情复核未完成，未确认当前版本：" + sanitize_error_message(exc)
            ) from exc

    async def _generate_review_json(
        self,
        provider: Any,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[Any],
        params: dict[str, Any],
        job_id: str | None,
        review_cache: dict[str, Any] | None = None,
    ) -> Any:
        """复核调用允许瞬时失败重试。

        模型偶发坏 JSON、中转线路 TLS 抖动都会让单次调用失败，沿用有界次数。
        任务被取消/终止时立即抛出，不重试。
        """
        cache_key = screenplay_signature({
            "system_prompt": system_prompt, "user_prompt": user_prompt, "params": params,
        })
        if review_cache is not None and cache_key in review_cache:
            self._raise_if_job_stopped(job_id)
            return review_cache[cache_key].model_copy(deep=True)
        last_error: Exception | None = None
        for attempt in range(_REVIEW_CALL_ATTEMPTS):
            self._raise_if_job_stopped(job_id)
            try:
                output = await provider.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    schema=schema,
                    params=text_task_params(schema, params),
                )
                self._raise_if_job_stopped(job_id)
                if isinstance(output, StoryReviewOutput):
                    advisory = {
                        item.issue
                        for item in output.findings
                        if item.severity == "warning" and item.kind in {"style", "uncertain"}
                    }
                    output.issues = [issue for issue in output.issues if issue not in advisory]
                if review_cache is not None:
                    review_cache[cache_key] = output.model_copy(deep=True)
                return output
            except Exception as exc:  # noqa: BLE001 — 最终失败原因保留给最后一次抛出
                if isinstance(exc, _WritingJobStopped):
                    raise
                last_error = exc
                if attempt < _REVIEW_CALL_ATTEMPTS - 1:
                    logger.warning(
                        "剧本复核调用失败，准备重试（第 %d/%d 次）：%s",
                        attempt + 1, _REVIEW_CALL_ATTEMPTS,
                        sanitize_error_message(exc),
                    )
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
        assert last_error is not None
        raise last_error

    def _save_story_repair_progress(
        self,
        *,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        current_revision: int,
        error: str,
    ) -> dict[str, Any]:
        """未通过复核时，把最新草稿和问题以 ready 落库，保留人工可继续改。

        沿用 update_screenplay 同款并发保护：expected_revision 对不上则抛 conflict，
        不静默覆盖用户在修复期间的编辑，绝不把未通过复核的稿子保存为 confirmed。
        """
        progressed = self._save_content(
            table=screenplay,
            chapter_record=chapter_record,
            content=content,
            status="ready",
            preserve_generating=True,
            expected_revision=current_revision,
            error=error,
            reject_generating=True,
        )
        if progressed is None:
            raise conflict("剧本在剧情复核期间已被编辑，已保留人工修改，请刷新后重新确认")
        logger.warning(
            "剧本 %s 未通过复核，待处理版本及问题已保存",
            chapter_record["id"],
        )
        return progressed

    async def _repair_story_issues(
        self,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        issues: list[str],
        provider_id: str | None = None,
        previous_issues: list[str] | None = None,
        asset_registry: dict[str, list[dict[str, Any]]] | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """调用文字模型修复整稿，失败时保留具体原因供调用方保存草稿并报错。"""
        if not issues:
            return content
        try:
            if provider_id is None:
                project_record = self._project(chapter_record["project_id"])
                provider_id = project_record.get("default_text_provider_id")
            provider, config = self._provider(provider_id)
        except Exception as exc:
            logger.warning("获取文字模型 Provider 失败，无法执行剧本剧情自动修复：%s", exc)
            raise conflict("剧本自动补齐无法启动：" + sanitize_error_message(exc)) from exc

        source_passages = screenplay_source_passages(chapter_record.get("source_text", ""))
        if asset_registry is None:
            asset_registry = self._chapter_asset_registry(chapter_record)
        user_prompt = (
            "【剧情复核问题】\n"
            + "\n".join(f"- {issue}" for issue in issues)
            + "\n\n【本章原文段落】\n"
            + json_dumps(source_passages)
            + "\n\n【资产基准清单（同一对象复用规范名，原文明示的遗漏对象须保留）】\n"
            + json_dumps(asset_registry)
            + "\n\n【待修复的当前剧本】\n"
            + json_dumps(content)
            + "\n\n【此前处理过的问题：只核对是否回退，不重复改写已正确的内容】\n"
            + json_dumps(previous_issues or [])
        )
        last_error: Exception | None = None
        for attempt in range(_REPAIR_CALL_ATTEMPTS):
            self._raise_if_job_stopped(job_id)
            try:
                output = await provider.generate_json(
                    system_prompt=load_prompt("screenplay_story_repair"),
                    user_prompt=user_prompt,
                    schema=ScreenplayOutput,
                    params=text_task_params(ScreenplayOutput, config.get("params", {})),
                )
                repaired = output.model_dump(mode="json")
                logger.info("文字模型完成剧本剧情自动修复，原问题：%s", issues)
                self._raise_if_job_stopped(job_id)
                return repaired
            except ProviderError as exc:
                self._raise_if_job_stopped(job_id)
                # 只重试传输层失败（空响应、TLS/代理断连、网关错误）；返回内容本身
                # 过不了 schema 校验属于确定性失败，重发同样失败，不浪费一轮。
                last_error = exc
                if attempt < _REPAIR_CALL_ATTEMPTS - 1:
                    logger.warning(
                        "调用文字模型自动修复剧本剧情问题失败，准备重试（第 %d/%d 次）：%s",
                        attempt + 1, _REPAIR_CALL_ATTEMPTS, sanitize_error_message(exc),
                    )
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
            except _WritingJobStopped:
                raise
            except Exception as exc:
                logger.warning("调用文字模型自动修复剧本剧情问题异常：%s", exc)
                raise conflict("剧本自动补齐未完成：" + sanitize_error_message(exc)) from exc
        logger.warning("调用文字模型自动修复剧本剧情问题异常：%s", last_error)
        raise conflict("剧本自动补齐未完成：" + sanitize_error_message(last_error)) from last_error

    async def _repair_scene_story_issues(
        self,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        issues: list[str],
        *,
        scene_no: int,
        provider_id: str | None = None,
        previous_issues: list[str] | None = None,
        asset_registry: dict[str, list[dict[str, Any]]] | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """按复核证据补齐目标场次，其他场次由代码原样保留。"""
        if not any(scene.get("scene_no") == scene_no for scene in content["scenes"]):
            return None
        try:
            if asset_registry is None:
                asset_registry = self._chapter_asset_registry(chapter_record)
            if provider_id is None:
                project_record = self._project(chapter_record["project_id"])
                provider_id = project_record.get("default_text_provider_id")
            provider, config = self._provider(provider_id)
            output = await self._generate_review_json(
                provider,
                system_prompt=load_prompt("screenplay_story_repair"),
                user_prompt=(
                    f"【输出范围】\n仅返回场次 {scene_no} 的完整场次对象，"
                    "不返回 title、logline 或 scenes 外壳；scene_no 保持不变。"
                    "仅修正下列问题，当前场次其他正确的动作、问答、旁白与道具状态全部保留。\n\n"
                    f"【仅需修正的场次 {scene_no} 复核问题】\n" + json_dumps(issues)
                    + "\n\n【本章原文段落】\n"
                    + json_dumps(screenplay_source_passages(chapter_record["source_text"]))
                    + "\n\n【完整剧本】\n" + json_dumps(content)
                    + "\n\n【资产基准清单】\n"
                    + json_dumps(asset_registry)
                    + "\n\n【此前已修正的问题，不得回退】\n"
                    + json_dumps(previous_issues or [])
                ),
                schema=ScreenplayScene,
                params=text_task_params(ScreenplayScene, config.get("params", {})),
                job_id=job_id,
            )
            self._raise_if_job_stopped(job_id)
            repaired_scene = output.model_dump(mode="json")
            if repaired_scene["scene_no"] != scene_no:
                raise ValueError(f"修复结果场次编号不匹配，要求场次 {scene_no}")
            repaired = dict(content)
            repaired["scenes"] = [
                repaired_scene if scene["scene_no"] == scene_no else scene
                for scene in content["scenes"]
            ]
            return ScreenplayOutput.model_validate(repaired).model_dump(mode="json")
        except _WritingJobStopped:
            raise
        except Exception as exc:
            logger.warning("调用文字模型定向修复剧本场次 %s 异常：%s", scene_no, exc)
            raise conflict(
                f"场次 {scene_no} 自动补齐未完成：" + sanitize_error_message(exc)
            ) from exc

    def _ensure_no_active_writing_job(
        self,
        chapter_id: str,
        job_types: tuple[str, ...],
    ) -> None:
        with self.database.engine.connect() as connection:
            active = connection.execute(
                select(job_table.c.id)
                .where(
                    job_table.c.chapter_id == chapter_id,
                    job_table.c.job_type.in_(job_types),
                    job_table.c.status.in_(
                        ("queued", "running", "waiting_provider", "downloading")
                    ),
                )
                .limit(1)
            ).first()
        if active is not None:
            raise conflict("当前章节已有写作生成任务正在进行中，请等待完成后再试")

    def queue_analysis(self, chapter_id: str, options: dict[str, Any]) -> dict[str, Any]:
        chapter_record = self._chapter(chapter_id)
        if not screenplay_source_passages(chapter_record["source_text"]):
            raise bad_request("当前章节正文为空，请先填写小说正文后再生成小说分析")
        self._ensure_no_active_writing_job(chapter_id, ("analyze_novel", "generate_screenplay"))
        project_record = self._project(chapter_record["project_id"])
        expected_revision = self._set_status(novel_analysis, chapter_id, "generating")
        assert expected_revision is not None
        try:
            return self.jobs.create(
                project_id=chapter_record["project_id"],
                chapter_id=chapter_id,
                job_type="analyze_novel",
                target_type="analysis",
                target_id=chapter_id,
                provider_kind="text",
                provider_id=options.get("provider_id")
                or project_record["default_text_provider_id"],
                input_data={
                    "expected_revision": expected_revision,
                    "params": options.get("params", {}),
                },
            )
        except Exception:
            # 建任务失败时回置状态，避免内容行永久停在 generating。
            self._revert_generating_status(novel_analysis, chapter_id)
            raise

    def queue_screenplay(self, chapter_id: str, options: dict[str, Any]) -> dict[str, Any]:
        chapter_record = self._chapter(chapter_id)
        if not screenplay_source_passages(chapter_record["source_text"]):
            raise bad_request("当前章节正文为空，请先填写小说正文后再生成剧本")
        self._ensure_no_active_writing_job(
            chapter_id,
            ("analyze_novel", "generate_screenplay", "generate_screenplay_scene"),
        )
        project_record = self._project(chapter_record["project_id"])
        expected_analysis_revision = None
        if not self._reusable_analysis(chapter_record):
            expected_analysis_revision = self._set_status(
                novel_analysis, chapter_id, "generating",
            )
            assert expected_analysis_revision is not None
        expected_revision = self._set_status(screenplay, chapter_id, "generating")
        assert expected_revision is not None
        try:
            return self.jobs.create(
                project_id=chapter_record["project_id"],
                chapter_id=chapter_id,
                job_type="generate_screenplay",
                target_type="screenplay",
                target_id=chapter_id,
                provider_kind="text",
                provider_id=options.get("provider_id")
                or project_record["default_text_provider_id"],
                input_data={
                    "expected_analysis_revision": expected_analysis_revision,
                    "expected_revision": expected_revision,
                    "params": options.get("params", {}),
                },
            )
        except Exception:
            # 建任务失败时回置状态，避免内容行永久停在 generating。
            if expected_analysis_revision is not None:
                self._revert_generating_status(novel_analysis, chapter_id)
            self._revert_generating_status(screenplay, chapter_id)
            raise

    def queue_screenplay_scene(self, chapter_id: str, options: dict[str, Any]) -> dict[str, Any]:
        chapter_record = self._chapter(chapter_id)
        self._ensure_no_active_writing_job(
            chapter_id,
            ("generate_screenplay", "generate_screenplay_scene"),
        )
        project_record = self._project(chapter_record["project_id"])
        current = self.get_screenplay(chapter_id)
        scenes = current["content"].get("scenes", [])
        scene_no = options["scene_no"]
        if not any(scene.get("scene_no") == scene_no for scene in scenes):
            raise not_found("剧本场次")
        expected_revision = self._set_status(screenplay, chapter_id, "generating")
        assert expected_revision is not None
        try:
            return self.jobs.create(
                project_id=chapter_record["project_id"],
                chapter_id=chapter_id,
                job_type="generate_screenplay_scene",
                target_type="screenplay_scene",
                target_id=f"{chapter_id}:{scene_no}",
                provider_kind="text",
                provider_id=options.get("provider_id")
                or project_record["default_text_provider_id"],
                input_data={
                    "expected_revision": expected_revision,
                    "scene_no": scene_no,
                    "instructions": options.get("instructions", ""),
                    "params": options.get("params", {}),
                },
            )
        except Exception:
            # 建任务失败时回置状态，避免内容行永久停在 generating。
            self._revert_generating_status(screenplay, chapter_id)
            raise

    def _provider(self, provider_id: str | None) -> tuple[Any, dict[str, Any]]:
        return self.providers.resolve(kind="text", provider_id=provider_id)

    @staticmethod
    def _run_async_safely(coro: Coroutine[Any, Any, Any]) -> Any:
        """安全在同步上下文中执行异步协程，无论当前线程是否已有 running event loop。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(lambda: asyncio.run(coro)).result()
        return asyncio.run(coro)

    async def _repair_spatial_issues(
        self,
        chapter_record: dict[str, Any],
        content: dict[str, Any],
        issues: list[str],
        provider_id: str | None = None,
        previous_issues: list[str] | None = None,
        asset_registry: dict[str, list[dict[str, Any]]] | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """调用文字模型修复剧本中的跨视觉空间问题（如客厅与厨房混在单场），将冲突场次拆分或收拢。"""
        if not issues:
            return content
        try:
            if provider_id is None:
                provider_id = self._project(chapter_record["project_id"]).get(
                    "default_text_provider_id"
                )
            provider, config = self._provider(provider_id)
        except Exception as exc:
            logger.warning("获取文字模型 Provider 失败，无法执行剧本空间自动修复：%s", exc)
            raise conflict("剧本空间修复无法启动：" + sanitize_error_message(exc)) from exc

        source_passages = screenplay_source_passages(chapter_record.get("source_text", ""))
        if asset_registry is None:
            asset_registry = self._chapter_asset_registry(chapter_record)
        user_prompt = (
            "【需要修复的具体视觉空间问题】\n"
            + "\n".join(f"- {issue}" for issue in issues)
            + "\n\n【本章原文段落】\n"
            + json_dumps(source_passages)
            + "\n\n【资产基准清单（scene 拆场命名优先复用，拆场后仍须保留关键道具）】\n"
            + json_dumps(asset_registry)
            + "\n\n【待修复的当前剧本】\n"
            + json_dumps(content)
            + "\n\n【此前处理过的问题：空间修正不得使其回退】\n"
            + json_dumps(previous_issues or [])
        )
        try:
            self._raise_if_job_stopped(job_id)
            output = await provider.generate_json(
                system_prompt=load_prompt("screenplay_spatial_repair"),
                user_prompt=user_prompt,
                schema=ScreenplayOutput,
                params=text_task_params(ScreenplayOutput, config.get("params", {})),
            )
            repaired = output.model_dump(mode="json")
            self._raise_if_job_stopped(job_id)
            remaining_issues = screenplay_spatial_issues(repaired)
            if not remaining_issues:
                logger.info("文字模型成功修复剧本空间问题，原问题：%s", issues)
                return repaired
            logger.warning(
                "文字模型修复剧本空间问题后仍有残留（原 %d 个，现 %d 个）：%s",
                len(issues),
                len(remaining_issues),
                remaining_issues,
            )
            # 问题数量相同不代表没有进展，由共用流程用最新问题继续修正并复检。
            return repaired
        except _WritingJobStopped:
            raise
        except Exception as exc:
            logger.warning("调用文字模型自动修复剧本空间问题异常：%s", exc)
            raise conflict("剧本空间修复未完成：" + sanitize_error_message(exc)) from exc

    async def _generate_analysis(
        self,
        *,
        provider: Any,
        config: dict[str, Any],
        chapter_record: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        project_record = self._project(chapter_record["project_id"])
        style_hint = str(project_record.get("style_prompt") or "").strip()
        ratio_hint = str(project_record.get("aspect_ratio") or "16:9").strip()
        context_lines = [f"漫剧画幅：{ratio_hint}"]
        if style_hint:
            context_lines.append(f"项目画风：{style_hint}")
        output = await provider.generate_json(
            system_prompt=load_prompt("novel_analysis"),
            user_prompt=(
                "\n".join(context_lines)
                + f"\n\n本章正文：\n{chapter_record['source_text']}"
            ),
            schema=NovelAnalysisOutput,
            params=text_task_params(NovelAnalysisOutput, config["params"], params),
        )
        return output.model_dump(mode="json")

    async def handle_analysis(self, job: dict[str, Any]) -> dict[str, Any]:
        chapter_id = job["chapter_id"]
        job_id = job.get("id")
        input_data = json_loads(job.get("input_json"), {})
        expected_revision: int | None = None
        try:
            self._raise_if_job_stopped(job_id)
            current = self.get_analysis(chapter_id)
            expected_revision = self._expected_revision(input_data, current)
            if expected_revision is None or current["revision"] != expected_revision:
                # 用户在生成期间编辑过：本次生成结果不再落库，状态可能仍停在
                # generating，必须收尾，否则前端一直显示「生成中」。
                self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
                return self._skipped_result({})
            chapter_record = self._chapter(chapter_id)
            provider, config = self._provider(job.get("provider_id"))
            result = await self._generate_analysis(
                provider=provider,
                config=config,
                chapter_record=chapter_record,
                params=input_data.get("params", {}),
            )
            saved = (
                self._save_content(
                    table=novel_analysis,
                    chapter_record=chapter_record,
                    content=result,
                    status="ready",
                    generated_by=config["id"],
                    expected_revision=expected_revision,
                    job_id=job_id,
                )
                if expected_revision is not None
                else None
            )
            if saved is None:
                self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
                return self._skipped_result(result)
            return {"content": result}
        except Exception as exc:
            if isinstance(exc, _WritingJobStopped) or not self._job_active(job_id):
                return self._skipped_result({}, reason=_JOB_STOPPED_REASON)
            if expected_revision is not None:
                updated = self._set_status(
                    novel_analysis,
                    chapter_id,
                    "failed",
                    str(exc),
                    expected_revision=expected_revision,
                    job_id=job_id,
                )
                if updated is None:
                    # 生成期间用户已编辑推进 revision，必须退出 generating 防止永久死锁。
                    self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
            raise

    async def handle_screenplay(self, job: dict[str, Any]) -> dict[str, Any]:
        chapter_id = job["chapter_id"]
        job_id = job.get("id")
        input_data = json_loads(job.get("input_json"), {})
        expected_revision: int | None = None
        expected_analysis_revision: int | None = None
        raw_analysis_revision = input_data.get("expected_analysis_revision")
        if type(raw_analysis_revision) is int and raw_analysis_revision >= 0:
            expected_analysis_revision = raw_analysis_revision
        try:
            self._raise_if_job_stopped(job_id)
            current = self.get_screenplay(chapter_id)
            expected_revision = self._expected_revision(input_data, current)
            if expected_revision is None or current["revision"] != expected_revision:
                # 剧本与分析行在入队时都被置为 generating；这里统一收尾，
                # 避免分析行因修订号不匹配而永久停在「生成中」。
                if expected_analysis_revision is not None:
                    self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
                self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
                return self._skipped_result({})
            chapter_record = self._chapter(chapter_id)
            provider, config = self._provider(job.get("provider_id"))
            analysis_result = (
                self._reusable_analysis(chapter_record)
                if expected_analysis_revision is None else {}
            )
            if analysis_result:
                analysis_content = analysis_result
            else:
                if expected_analysis_revision is None:
                    expected_analysis_revision = self._set_status(
                        novel_analysis,
                        chapter_id,
                        "generating",
                        job_id=job_id,
                    )
                self._raise_if_job_stopped(job_id)
                analysis_result = await self._generate_analysis(
                    provider=provider,
                    config=config,
                    chapter_record=chapter_record,
                    params=input_data.get("params", {}),
                )
                saved_analysis = self._save_content(
                    table=novel_analysis,
                    chapter_record=chapter_record,
                    content=analysis_result,
                    status="ready",
                    generated_by=config["id"],
                    expected_revision=expected_analysis_revision,
                    job_id=job_id,
                )
                if saved_analysis is None:
                    # 分析结果被用户编辑顶掉：analysis 可能仍停在 generating，
                    # 而剧本流程后续不会再写它，这里收尾避免状态卡死。
                    self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
                analysis_content = (
                    saved_analysis["content"]
                    if saved_analysis is not None
                    else self._chapter_analysis_content(chapter_record)
                )
            asset_registry = self._chapter_asset_registry(
                chapter_record,
                analysis_content=analysis_content,
            )
            source_passages = screenplay_source_passages(chapter_record["source_text"])
            warnings: list[str] = []
            existing_scene_assets = self._scene_asset_names(chapter_record["project_id"])
            if not existing_scene_assets:
                # 素材提取要求先确认剧本，首章必然是「先剧本后素材」，这不是异常。
                # 此时场景清单来自小说分析的粗粒度地点，提示用户确认场次名即可，
                # 不要建议「先提取场景素材」——那条路在首章根本走不通。
                warnings.append(
                    "项目尚无场景素材：本次场次名以小说分析的地点为基准，"
                    "属于首章正常顺序。请确认场次名已按单一视觉空间拆分"
                    "（如「主角公寓客厅」而非「主角公寓」），确认剧本后"
                    "素材提取会按这些场次名建档。"
                )
                scene_clause = (
                    "- 核心场景清单（来自小说分析的粗粒度地点，素材库尚无场景素材）：\n"
                    f"{json_dumps(asset_registry['scene'])}\n"
                    "  同一视觉空间必须逐字复用清单名；若清单里的地点包含多个房间或"
                    "室内外等不同视觉空间，按规则 5.4 拆分，并在清单名基础上加空间后缀"
                    "（「主角公寓」→「主角公寓客厅」「主角公寓厨房」），不要另起无关新名。\n"
                )
            else:
                scene_clause = (
                    "- 核心场景清单/已有场景素材名称（scene_name 必须逐字复用，"
                    "不得改写；确实不在清单中的新地点才可新建名称）：\n"
                    f"{json_dumps(asset_registry['scene'])}\n"
                )
            user_prompt = (
                f"【本次小说分析】\n{json_dumps(analysis_content)}\n\n"
                "【小说正文确立的核心视觉资产基准（同一对象复用规范名，以原文事实为准）】：\n"
                f"- 核心角色清单（清单内人物必须严格复用这些名称；"
                f"本章确实新登场、清单中没有的人物才可新建正式名称）：\n"
                f"{json_dumps(asset_registry['character'])}\n"
                f"{scene_clause}"
                f"- 核心关键道具清单（同一物品复用规范名；原文明示但清单遗漏的关键物品须补入）：\n"
                f"{json_dumps(asset_registry['prop'])}"
            )
            result: dict[str, Any] = {}
            if not source_passages:
                raise bad_request("当前章节正文为空，无法生成剧本")
            established_scenes: list[str] = []
            established_characters: list[str] = []
            established_props: list[str] = []
            for start in range(0, len(source_passages), _SOURCE_EXTRACTION_BATCH_SIZE):
                self._raise_if_job_stopped(job_id)
                batch = source_passages[start : start + _SOURCE_EXTRACTION_BATCH_SIZE]
                context: dict[str, Any] = {
                    "previous_scenes": result.get("scenes", [])[-2:],
                    "previous_passages": source_passages[max(0, start - 1) : start],
                    "next_passages": source_passages[start + len(batch) : start + len(batch) + 1],
                    "is_last_batch": start + len(batch) == len(source_passages),
                }
                if start > 0 and (
                    established_scenes or established_characters or established_props
                ):
                    context["established_names"] = {
                        "scenes": established_scenes,
                        "characters": established_characters,
                        "props": established_props,
                    }
                screenplay_params = text_task_params(
                    ScreenplayOutput, config["params"], input_data.get("params", {}),
                )
                output = await provider.generate_json(
                    system_prompt=load_prompt("screenplay"),
                    user_prompt=(
                        "【本批待提取原文】\n" + json_dumps(batch)
                        + "\n\n【分批衔接上下文】\n" + json_dumps(context)
                        + "\n\n" + user_prompt
                    ),
                    schema=ScreenplayOutput,
                    params=screenplay_params,
                )
                self._raise_if_job_stopped(job_id)
                partial = output.model_dump(mode="json")
                if not result:
                    result = {
                        "title": partial["title"], "logline": partial["logline"], "scenes": [],
                    }
                for scene in partial["scenes"]:
                    result["scenes"].append({**scene, "scene_no": len(result["scenes"]) + 1})
                    scene_name = str(scene.get("scene_name") or "").strip()
                    if scene_name and scene_name not in established_scenes:
                        established_scenes.append(scene_name)
                    for char_name in scene.get("characters") or []:
                        cleaned = str(char_name or "").strip()
                        if cleaned and cleaned not in established_characters:
                            established_characters.append(cleaned)
                    for prop_name in scene.get("props") or []:
                        cleaned = str(prop_name or "").strip()
                        if cleaned and cleaned not in established_props:
                            established_props.append(cleaned)
            result = ScreenplayOutput.model_validate(result).model_dump(mode="json")
            result = clean_screenplay_props(result)
            result, issues, repair_rounds, _ = await self._review_and_repair_screenplay(
                chapter_record, result, provider_id=job.get("provider_id"),
                asset_registry=asset_registry, analysis_content=analysis_content, job_id=job_id,
            )
            review_error = "剧本提取后复核未通过：" + "；".join(issues) if issues else ""
            saved = (
                self._save_content(
                    table=screenplay,
                    chapter_record=chapter_record,
                    content=result,
                    status="failed" if issues else "ready",
                    generated_by=config["id"],
                    expected_revision=expected_revision,
                    job_id=job_id,
                    error=review_error,
                    source_review_signature="" if issues else screenplay_review_signature(
                        chapter_record["source_signature"], screenplay_signature(result),
                    ),
                )
                if expected_revision is not None
                else None
            )
            if saved is None:
                self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
                return self._skipped_result(result)
            if issues:
                raise conflict(review_error)
            return {
                "analysis": analysis_result,
                "content": result,
                "warnings": warnings,
                "repair_rounds": repair_rounds,
            }
        except Exception as exc:
            if isinstance(exc, _WritingJobStopped) or not self._job_active(job_id):
                return self._skipped_result({}, reason=_JOB_STOPPED_REASON)
            if expected_analysis_revision is not None:
                updated_analysis = self._set_status(
                    novel_analysis,
                    chapter_id,
                    "failed",
                    str(exc),
                    expected_revision=expected_analysis_revision,
                    job_id=job_id,
                )
                if updated_analysis is None:
                    self._revert_generating_status(novel_analysis, chapter_id, job_id=job_id)
            if expected_revision is not None:
                updated_screenplay = self._set_status(
                    screenplay,
                    chapter_id,
                    "failed",
                    str(exc),
                    expected_revision=expected_revision,
                    job_id=job_id,
                )
                if updated_screenplay is None:
                    self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
            raise

    async def handle_screenplay_scene(self, job: dict[str, Any]) -> dict[str, Any]:
        chapter_id = job["chapter_id"]
        job_id = job.get("id")
        input_data = json_loads(job.get("input_json"), {})
        expected_revision: int | None = None
        try:
            self._raise_if_job_stopped(job_id)
            current = self.get_screenplay(chapter_id)
            expected_revision = self._expected_revision(input_data, current)
            if expected_revision is None or current["revision"] != expected_revision:
                self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
                return self._skipped_result({})
            chapter_record = self._chapter(chapter_id)
            provider, config = self._provider(job.get("provider_id"))
            source_passages = screenplay_source_passages(chapter_record["source_text"])
            analysis_content = self._chapter_analysis_content(chapter_record)
            asset_registry = self._chapter_asset_registry(chapter_record, analysis_content)
            has_scene_assets = bool(
                self._chapter_asset_registry(chapter_record, None).get("scene")
            )
            scene_list_hint = (
                "核心场景清单/已有场景素材名称（scene_name 必须严格优先复用，不得改写）："
                if has_scene_assets
                else (
                    "小说分析参考地点（素材库暂无场景素材，"
                    "粗粒度地点请加空间后缀拆分为单一视觉空间）："
                )
            )
            user_prompt = (
                "本章原文按段落编号如下；重生成场次的 source_refs 只能使用这些编号：\n"
                f"{json_dumps(source_passages)}\n\n"
                f"完整剧本：\n{json_dumps(current['content'])}\n\n"
                "【小说正文确立的核心视觉资产基准（同一对象复用规范名，以原文事实为准）】：\n"
                f"- 核心角色清单：\n{json_dumps(asset_registry['character'])}\n"
                f"- {scene_list_hint}\n"
                f"{json_dumps(asset_registry['scene'])}\n"
                f"- 核心关键道具清单（同一物品复用规范名；原文明示但清单遗漏的关键物品须补入）：\n"
                f"{json_dumps(asset_registry['prop'])}\n\n"
                f"目标场次：{input_data['scene_no']}\n"
                f"补充要求：{input_data.get('instructions', '')}"
            )
            output = await provider.generate_json(
                system_prompt=load_prompt("screenplay_scene"),
                user_prompt=user_prompt,
                schema=ScreenplayScene,
                params=text_task_params(
                    ScreenplayScene, config["params"], input_data.get("params", {}),
                ),
            )
            generated_scene = output.model_dump(mode="json")
            generated_scene["scene_no"] = input_data["scene_no"]
            content = dict(current["content"])
            content["scenes"] = [
                generated_scene if scene.get("scene_no") == input_data["scene_no"] else scene
                for scene in content["scenes"]
            ]
            content = ScreenplayOutput.model_validate(content).model_dump(mode="json")
            content = clean_screenplay_props(content)
            content, issues, repair_rounds, _ = await self._review_and_repair_screenplay(
                chapter_record, content, provider_id=job.get("provider_id"),
                asset_registry=asset_registry, analysis_content=analysis_content, job_id=job_id,
            )
            review_error = "单场重写后剧本复核未通过：" + "；".join(issues) if issues else ""
            saved = (
                self._save_content(
                    table=screenplay,
                    chapter_record=chapter_record,
                    content=content,
                    status="failed" if issues else "ready",
                    generated_by=config["id"],
                    expected_revision=expected_revision,
                    job_id=job_id,
                    error=review_error,
                    source_review_signature="" if issues else screenplay_review_signature(
                        chapter_record["source_signature"], screenplay_signature(content),
                    ),
                )
                if expected_revision is not None
                else None
            )
            if saved is None:
                self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
                return self._skipped_result(content)
            if issues:
                raise conflict(review_error)
            return {
                "scene": next((scene for scene in content["scenes"]
                               if scene["scene_no"] == input_data["scene_no"]), None),
                "content": content, "warnings": [], "repair_rounds": repair_rounds,
            }
        except Exception as exc:
            if isinstance(exc, _WritingJobStopped) or not self._job_active(job_id):
                return self._skipped_result({}, reason=_JOB_STOPPED_REASON)
            if expected_revision is not None:
                updated = self._set_status(
                    screenplay,
                    chapter_id,
                    "failed",
                    str(exc),
                    expected_revision=expected_revision,
                    job_id=job_id,
                )
                if updated is None:
                    self._revert_generating_status(screenplay, chapter_id, job_id=job_id)
            raise
