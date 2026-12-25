from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, get_args, get_origin
from uuid import uuid4

from PIL import Image, ImageDraw
from pydantic import BaseModel

from app.config import get_settings
from app.schemas import (
    AssetExtractionOutput,
    AssetPromptOutput,
    KeyframeQaOutput,
    NovelAnalysisOutput,
    ProviderConfig,
    ProviderPollResult,
    ProviderSubmission,
    ScreenplayOutput,
    ShotBeatPlanOutput,
    ShotExtractionOutput,
    ShotImagePromptOutput,
    ShotReviewPatchOutput,
    ShotStagingOutput,
    ShotVideoPromptOptimizeOutput,
    ShotVideoPromptOutput,
    StoryReviewOutput,
)
from app.services.file_service import atomic_copy, atomic_write_bytes

from .base import ProviderError

# ---- Mock 按 kind 分段解耦（M2 最小闭环）----
# 本文件仍保持单一模块（避免大面积改导入），但按 kind 明确分区：
#   [Text] MockTextProvider（含各文字 schema 的确定性 payload）
#   [Image] MockImageProvider（本地渲染 PNG）
#   [Video] MockVideoProvider（FFmpeg 本地合成）
#   [TTS] MockTTSProvider（静音 MP3 占位）
# 跨段共享仅保留 _resolve_workspace_path / _MAX_MOCK_VIDEO_DURATION_SEC。
# 如需按文件拆分，后续可按本分段逐类搬迁并保留本模块 re-export，Mock 行为不变。

__all__ = [
    "MockTextProvider",
    "MockImageProvider",
    "MockVideoProvider",
    "MockTTSProvider",
]

# Mock 视频单镜时长上限：分镜本身最长 15 秒，60 秒已足以覆盖测试与补偿场景，
# 同时避免伪造的 task 记录触发超长 FFmpeg 渲染。
_MAX_MOCK_VIDEO_DURATION_SEC = 60.0


def _resolve_workspace_path(value: str, *, label: str) -> Path:
    """解析 Provider 运行期路径并限制在平台工作区或系统临时目录内。

    `task_store_dir` / `ffmpeg_path` 属于运行期覆盖，正常只能由内部代码或测试
    构造；这里做纵深防御，避免伪造配置把任务文件写到任意目录或执行任意二进制。
    """
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = get_settings().workspace_dir / candidate
    resolved = candidate.resolve()
    allowed_roots = (
        get_settings().workspace_dir.resolve(),
        Path(tempfile.gettempdir()).resolve(),
    )
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ProviderError(f"{label}必须位于平台工作区或系统临时目录内")
    return resolved


class MockTextProvider:
    supports_staged_extraction = True
    supports_review_patch = True

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[BaseModel],
        params: dict[str, Any],
    ) -> BaseModel:
        delay = float(params.get("delay_sec", self.config.params.get("delay_sec", 0)))
        if delay > 0:
            await asyncio.sleep(delay)
        payload = self._payload(schema, user_prompt)
        return schema.model_validate(payload)

    @property
    def supports_vision(self) -> bool:
        """Mock 视觉能力：Provider 参数 supports_vision 为真时启用（测试用）。"""
        return str(self.config.params.get("supports_vision") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    async def generate_vision_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Any],
        schema: type[BaseModel],
        params: dict[str, Any],
    ) -> BaseModel:
        del images
        return await self.generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema=schema,
            params=params,
        )

    def _payload(self, schema: type[BaseModel], user_prompt: str) -> dict[str, Any]:
        if schema is StoryReviewOutput:
            # 离线测试使用明确的复核响应；错误检测场景由测试供应商提供具体 issues。
            payload = json.loads(user_prompt)
            return {
                "checked_refs": [item["ref"] for item in payload["items"]], "issues": [],
                "dialogue_checked_refs": payload.get("dialogue_target_refs", []),
            }
        excerpt = " ".join(user_prompt.split())[:80] or "一段待创作的故事"
        # 这里必须用 `is` 比较类对象：schema 传入的是类本身而不是实例，
        # `match schema: case NovelAnalysisOutput()` 是类模式（isinstance 语义），
        # 对类对象永不匹配，会静默落到兜底分支产出空壳数据。
        if schema is NovelAnalysisOutput:
            return {
                "summary": f"故事围绕“{excerpt}”展开。",
                "genre": "剧情",
                "time_period": "当代",
                "locations": ["主要场景"],
                "worldview": "现实世界",
                "main_characters": ["主角"],
                "character_relations": [{"from": "主角", "to": "目标", "relation": "追寻"}],
                "core_conflict": "主角必须克服阻碍完成目标。",
                "plot_structure": {
                    "beginning": "目标出现",
                    "middle": "冲突升级",
                    "end": "作出选择",
                },
                "emotion_curve": [{"stage": "开端", "emotion": "平静"}],
                "foreshadowing": ["一个被忽略的细节"],
                "visualizable_content": ["主角进入主要场景"],
                "hard_to_visualize": ["内心独白"],
                "production_risks": [],
            }
        if schema is ScreenplayOutput:
            return {
                "title": "Mock 漫剧",
                "logline": "主角在一次选择中改变了自己的处境。",
                "scenes": [
                    {
                        "scene_no": 1,
                        "scene_name": "主要场景",
                        "time_weather": "白天，晴",
                        "characters": ["主角"],
                        "source_refs": ["P001"],
                        "objective": "找到目标",
                        "action": "主角走入场景并观察四周。",
                        "props": ["关键物品信物"],
                        "dialogue": [{"character": "主角", "text": "就是这里。"}],
                        "narration": [],
                        "emotion": "谨慎",
                        "transition_to_next": "主角发现线索。",
                    }
                ],
            }
        if schema is AssetExtractionOutput:
            return {
                "characters": [
                    {
                        "name": "主角",
                        "identity": "故事主角",
                        "concept": "谨慎的线索追寻者",
                        "worldview": "当代现实世界",
                        "appearance": "清晰的面部轮廓",
                        "hair": "黑色短发",
                        "eyes": "深棕色眼睛",
                        "normal_expression": "谨慎而专注",
                        "costume": "深色外套",
                        "main_color": "深灰色",
                        "accent_color": "暗红色",
                        "costume_material": "哑光棉质",
                        "immutable_features": ["黑色短发", "深色外套"],
                        "expression_group": ["谨慎", "惊讶", "坚定"],
                        "prompt": "清晰面部轮廓，黑色短发，深色外套，谨慎而专注",
                        "negative_prompt": "多人，身份漂移，服装变化，文字，水印",
                        "consistency_keywords": ["黑色短发", "深色外套"],
                        "composition": "纯白背景横向角色设定面板",
                        "importance": "core",
                    }
                ],
                "scenes": [
                    {
                        "name": "主要场景",
                        "indoor_outdoor": "室内",
                        "worldview": "当代现实世界",
                        "plot_function": "承载主角发现线索的剧情",
                        "lighting": "柔和侧光",
                        "layout": "前景入口，中景人物，远景窗户",
                        "furnishings": ["旧木桌", "高窗"],
                        "prompt": "入口、旧木桌和高窗位置固定，柔和侧光从高窗进入",
                        "negative_prompt": "人物，空间结构矛盾，家具漂移，文字，水印",
                        "consistency_keywords": ["入口位置", "旧木桌", "高窗"],
                        "composition": "主透视图、双向全景、俯视平面图和细节区",
                        "importance": "core",
                    }
                ],
                "props": [
                    {
                        "name": "关键物品信物",
                        "description": "推动剧情的随身核心信物",
                        "worldview": "当代现实世界",
                        "category": "线索道具",
                        "owner": "主角",
                        "silhouette": "小型圆形轮廓",
                        "dimensions": "掌心大小",
                        "plot_function": "提供线索",
                        "material": "做旧金属",
                        "color": "暗金色",
                        "special_features": ["表面刻纹"],
                        "prompt": "掌心大小的暗金色圆形物品，做旧金属表面带固定刻纹",
                        "negative_prompt": "完整人物，多件物品，结构错误，文字，水印",
                        "consistency_keywords": ["圆形轮廓", "暗金色", "固定刻纹"],
                        "composition": "纯白背景横向道具设定面板",
                        "importance": "core",
                    }
                ],
            }
        if schema is AssetPromptOutput:
            return {
                "prompt": "主体正面设定图，结构清晰，细节稳定",
                "negative_prompt": "模糊，畸形，多余肢体，文字，水印",
                "consistency_keywords": ["固定轮廓", "固定配色", "固定服装"],
                "composition": "居中全身，纯净背景",
            }
        if schema is ShotBeatPlanOutput:
            coverage_refs = self._extract_prompt_coverage_refs(user_prompt)
            source_scene = self._extract_prompt_scene(user_prompt)
            scene_no = int((source_scene or {}).get("scene_no") or 1)
            scene_name = str((source_scene or {}).get("scene_name") or "主要场景")
            source_action = str(
                (source_scene or {}).get("action") or "主角向前走两步并停下观察。"
            )
            source_dialogue = (
                source_scene.get("dialogue", [])
                if isinstance(source_scene, dict)
                and isinstance(source_scene.get("dialogue"), list)
                else []
            )
            source_narration = "\n".join(
                str(item).strip()
                for item in ((source_scene or {}).get("narration") or [])
                if str(item).strip()
            )
            transition = str(
                (source_scene or {}).get("transition_to_next") or "视线转向画外"
            ).strip()
            return {
                "shots": [
                    {
                        "shot_no": 1,
                        "scene_no": scene_no,
                        "scene_name": scene_name,
                        "coverage_refs": coverage_refs,
                        "dialogue_refs": [],
                        "dialogue": source_dialogue,
                        "narration": source_narration,
                        "start_state": "主角站在入口",
                        "action": source_action,
                        "end_state": "主角停在画面中央",
                        "next_hook": transition,
                        "transition_from_prev": "scene_change",
                        "duration_sec": 6,
                    }
                ]
            }
        if schema is ShotStagingOutput:
            catalog = self._extract_prompt_catalog(user_prompt)
            beats = self._extract_prompt_beats(user_prompt)
            char_names = [
                str(item["name"])
                for item in catalog
                if item.get("asset_type") == "character" and item.get("name")
            ]
            prop_names = [
                str(item["name"])
                for item in catalog
                if item.get("asset_type") == "prop" and item.get("name")
            ]
            declared_props = self._extract_prompt_declared_props(user_prompt)
            stagings: list[dict[str, Any]] = []
            for idx, beat in enumerate(beats or [{"shot_no": 1, "action": ""}], start=1):
                shot_no = int(beat.get("shot_no") or idx)
                action_text = str(beat.get("action") or "")
                start_text = str(beat.get("start_state") or "")
                visible_text = f"{start_text} {action_text}"
                matched_chars = [
                    name for name in char_names if name in visible_text
                ] or (char_names[:1] if char_names else ["主角"])
                matched_props = [
                    name for name in prop_names if name in visible_text
                ]
                if idx == 1:
                    for name in declared_props:
                        if name in prop_names and name not in matched_props:
                            matched_props.append(name)
                stagings.append(
                    {
                        "shot_no": shot_no,
                        "character_names": matched_chars,
                        "off_screen_characters": [],
                        "positions": [
                            {"character": name, "position": "画面左侧"}
                            for name in matched_chars
                        ],
                        "expressions": [
                            {"character": name, "expression": "谨慎"}
                            for name in matched_chars
                        ],
                        "prop_names": matched_props,
                        "missing_assets": [],
                        "shot_type": "中景",
                        "camera_angle": "平视",
                        "camera_move": "缓慢推进",
                    }
                )
            return {"stagings": stagings}
        if schema is ShotReviewPatchOutput:
            ref_match = re.search(r"shot:\d+", user_prompt)
            target_ref = ref_match.group(0) if ref_match else "shot:1"
            return {
                "patches": [
                    {
                        "shot_ref": target_ref,
                        "changed_fields": ["next_hook"],
                        "reason": "按复核意见收敛局部衔接描述",
                        "next_hook": "承接下一镜",
                    }
                ]
            }
        if schema is ShotExtractionOutput:
            catalog: list[dict[str, Any]] = []
            source_dialogue: list[dict[str, Any]] = []
            source_action = "主角向前走两步并停下观察。"
            coverage_refs: list[str] = []
            coverage_marker = (
                "本场剧情覆盖节拍（每项都必须由至少一个分镜的 "
                "coverage_refs 引用）：\n"
            )
            if coverage_marker in user_prompt:
                coverage_text = user_prompt.split(coverage_marker, 1)[1].split(
                    "\n当前项目可用素材目录", 1
                )[0]
                try:
                    parsed_coverage, _ = json.JSONDecoder().raw_decode(coverage_text)
                    if isinstance(parsed_coverage, list):
                        coverage_refs = [
                            str(item.get("ref"))
                            for item in parsed_coverage
                            if isinstance(item, dict) and item.get("ref")
                        ]
                except json.JSONDecodeError:
                    coverage_refs = []
            marker = "本场可用素材目录（不含数据库 ID，只按名称选择）：\n"
            if marker in user_prompt:
                catalog_text = (
                    user_prompt.split(marker, 1)[1]
                    .split("\n本场剧本事实原文", 1)[0]
                    .split("\n来源内容：", 1)[0]
                )
                try:
                    parsed_catalog = json.loads(catalog_text)
                    if isinstance(parsed_catalog, list):
                        catalog = [item for item in parsed_catalog if isinstance(item, dict)]
                except json.JSONDecodeError:
                    catalog = []
            elif "当前项目可用素材目录" in user_prompt:
                marker_old = "当前项目可用素材目录"
                catalog_text = (
                    user_prompt.split(marker_old, 1)[1]
                    .split("：\n", 1)[-1]
                    .split("\n本场剧本事实原文", 1)[0]
                    .split("\n来源内容：", 1)[0]
                )
                try:
                    parsed_catalog = json.loads(catalog_text)
                    if isinstance(parsed_catalog, list):
                        catalog = [item for item in parsed_catalog if isinstance(item, dict)]
                except json.JSONDecodeError:
                    catalog = []
            source_marker = "来源内容：\n"
            if source_marker in user_prompt:
                source_text = user_prompt.rsplit(source_marker, 1)[1]
                source_text = source_text.split("\n上一场衔接信息", 1)[0]
                try:
                    source_payload, _ = json.JSONDecoder().raw_decode(source_text)
                    source_scene = (
                        source_payload.get("scene") if isinstance(source_payload, dict) else None
                    )
                    if isinstance(source_scene, dict) and isinstance(
                        source_scene.get("dialogue"), list
                    ):
                        source_dialogue = source_scene["dialogue"]
                    if isinstance(source_scene, dict) and source_scene.get("action"):
                        source_action = source_scene["action"]
                except json.JSONDecodeError:
                    source_dialogue = []

            def catalog_id(asset_type: str, name: str, fallback: str) -> str:
                candidate = next(
                    (
                        item
                        for item in catalog
                        if item.get("asset_type") == asset_type
                        and (
                            item.get("name") == name
                            or name
                            in (
                                item.get("aliases", [])
                                if isinstance(item.get("aliases"), list)
                                else []
                            )
                        )
                    ),
                    None,
                )
                return str(candidate.get("id")) if candidate and candidate.get("id") else fallback

            return {
                "shots": [
                    {
                        "shot_no": 1,
                        "scene_no": 1,
                        "source_ref": "开场",
                        "coverage_refs": coverage_refs,
                        "scene_name": "主要场景",
                        "scene_asset_id": catalog_id("scene", "主要场景", "mock-scene-id"),
                        "character_names": ["主角"],
                        "character_asset_ids": [
                            catalog_id("character", "主角", "mock-character-id")
                        ],
                        "prop_names": (
                            ["关键物品信物"]
                            if any(item.get("name") == "关键物品信物" for item in catalog)
                            else []
                        ),
                        "prop_asset_ids": (
                            [catalog_id("prop", "关键物品信物", "mock-prop-id")]
                            if any(item.get("name") == "关键物品信物" for item in catalog)
                            else []
                        ),
                        "positions": [{"character": "主角", "position": "画面左侧"}],
                        "start_state": "主角站在入口",
                        "action": source_action,
                        "expressions": [{"character": "主角", "expression": "谨慎"}],
                        "dialogue": source_dialogue,
                        "narration": "",
                        "shot_type": "中景",
                        "camera_angle": "平视",
                        "camera_move": "缓慢推进",
                        "duration_sec": 6,
                        "end_state": "主角停在画面中央",
                        "next_hook": "视线转向画外",
                        "frame_description": "主角位于场景中央，侧光勾勒轮廓。",
                        "image_prompt": (
                            "中景平视，主角站在入口，动作发生前的稳定起始状态，"
                            "侧光勾勒轮廓，前方留出移动空间。"
                        ),
                        "video_prompt": (
                            "0-2秒：主角向前走两步，镜头缓慢推进；"
                            "2-5秒：主角停下谨慎观察；"
                            "5-6秒：主角视线转向画外，末0.5秒保持稳定。"
                        ),
                        "negative_prompt": (
                            "身份漂移，服装变化，新增人物，左右位置交换，"
                            "肢体畸形，镜头抖动，文字，水印"
                        ),
                    }
                ]
            }
        if schema is ShotImagePromptOutput:
            return {
                "prompt": "中景，平视，主角位于画面中央，侧光，动作起始状态清晰",
                "negative_prompt": "身份漂移，服装变化，多余人物，文字，水印",
            }
        if schema is ShotVideoPromptOutput:
            return {
                "prompt": "0-2秒主角向前走；2-4秒停下观察；4-6秒视线转向画外，镜头缓慢推进。",
                "negative_prompt": "新增人物，服装漂移，肢体变形，镜头抖动",
            }
        if schema is ShotVideoPromptOptimizeOutput:
            # 保留原始提示词中的 @ImageN 引用，与真实优化协议保持一致
            original_section = user_prompt.split("当前视频提示词：", 1)[-1]
            ref_tokens = list(dict.fromkeys(re.findall(r"@Image\d+", original_section)))
            ref_prefix = (
                f"以{'、'.join(ref_tokens)}为视觉基准，" if ref_tokens else ""
            )
            return {
                "prompt": (
                    f"{ref_prefix}主角先向前走，随后停下观察，接近结尾时视线转向画外。"
                    "机位固定，画面变化由人物动作推动。"
                ),
            }
        if schema is KeyframeQaOutput:
            return {
                "passed": True,
                "score": 95,
                "face_drift": False,
                "style_violation": False,
                "issues": [],
            }
        if schema.__name__ == "ShotQualityFixOutput":
            return {
                "duration_sec": 6,
                "action": "主角稳定站立并完成关键动作。",
                "start_state": "主角站在画面中央。",
                "end_state": "主角停稳并望向画外。",
                "video_prompt": "0-3秒主角完成主要动作；3-6秒停顿稳定。",
            }
        return self._generic_model_payload(schema)

    @staticmethod
    def _extract_prompt_coverage_items(user_prompt: str) -> list[dict[str, Any]]:
        for marker in (
            "本场剧情覆盖节拍（权威原文，每项至少由一个分镜的 coverage_refs 引用）：\n",
            "本场剧情覆盖节拍（每项都必须由至少一个分镜的 coverage_refs 引用）：\n",
        ):
            if marker in user_prompt:
                tail = user_prompt.split(marker, 1)[1]
                try:
                    parsed, _ = json.JSONDecoder().raw_decode(tail.lstrip())
                    if isinstance(parsed, list):
                        return [item for item in parsed if isinstance(item, dict)]
                except json.JSONDecodeError:
                    return []
        return []

    @classmethod
    def _extract_prompt_coverage_refs(cls, user_prompt: str) -> list[str]:
        return [
            str(item.get("ref"))
            for item in cls._extract_prompt_coverage_items(user_prompt)
            if item.get("ref")
        ]

    @staticmethod
    def _extract_prompt_catalog(user_prompt: str) -> list[dict[str, Any]]:
        for marker in (
            "本场可用素材目录（不含数据库 ID，只按名称选择）：\n",
            "本场可用素材目录：\n",
        ):
            if marker in user_prompt:
                tail = user_prompt.split(marker, 1)[1]
                try:
                    parsed, _ = json.JSONDecoder().raw_decode(tail.lstrip())
                    if isinstance(parsed, list):
                        return [item for item in parsed if isinstance(item, dict)]
                except json.JSONDecodeError:
                    return []
        return []

    @classmethod
    def _extract_prompt_scene(cls, user_prompt: str) -> dict[str, Any] | None:
        marker = "来源内容：\n"
        if marker in user_prompt:
            tail = user_prompt.rsplit(marker, 1)[1]
            try:
                parsed, _ = json.JSONDecoder().raw_decode(tail.lstrip())
                if isinstance(parsed, dict):
                    scene = parsed.get("scene")
                    if isinstance(scene, dict):
                        return scene
            except json.JSONDecodeError:
                return None
        meta_marker = "本场元信息：\n"
        if meta_marker not in user_prompt:
            return None
        tail = user_prompt.split(meta_marker, 1)[1]
        try:
            meta, _ = json.JSONDecoder().raw_decode(tail.lstrip())
        except json.JSONDecodeError:
            return None
        if not isinstance(meta, dict):
            return None
        coverage_items = cls._extract_prompt_coverage_items(user_prompt)
        actions = [
            str(item.get("text") or "").strip()
            for item in coverage_items
            if item.get("kind") == "action" and str(item.get("text") or "").strip()
        ]
        dialogues: list[dict[str, str]] = []
        for item in coverage_items:
            if item.get("kind") != "dialogue":
                continue
            text = str(item.get("text") or "").strip()
            if "：" in text:
                sp, line = text.split("：", 1)
                dialogues.append({"speaker": sp.strip(), "text": line.strip()})
        narrations = [
            str(item.get("text") or "").strip()
            for item in coverage_items
            if item.get("kind") == "narration" and str(item.get("text") or "").strip()
        ]
        return {
            **meta,
            "action": "".join(actions),
            "dialogue": dialogues,
            "narration": narrations,
        }

    @staticmethod
    def _extract_prompt_declared_props(user_prompt: str) -> list[str]:
        marker = "剧本本场声明关键道具："
        if marker not in user_prompt:
            return []
        tail = user_prompt.split(marker, 1)[1]
        try:
            parsed, _ = json.JSONDecoder().raw_decode(tail.lstrip())
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            return []
        return []

    @staticmethod
    def _extract_prompt_beats(user_prompt: str) -> list[dict[str, Any]]:
        marker = "【已冻结的本场逐镜剧情骨架（只读，禁止改写剧情）】\n"
        if marker not in user_prompt:
            return []
        tail = user_prompt.split(marker, 1)[1]
        try:
            parsed, _ = json.JSONDecoder().raw_decode(tail.lstrip())
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            return []
        return []

    def _generic_model_payload(self, schema: type[BaseModel]) -> dict[str, Any]:
        return {
            name: self._generic_value(field.annotation, name)
            for name, field in schema.model_fields.items()
            if field.is_required()
        }

    def _generic_value(self, annotation: Any, name: str) -> Any:
        origin = get_origin(annotation)
        args = get_args(annotation)
        if origin is Literal:
            return args[0]
        if origin is list:
            return []
        if origin is dict:
            return {}
        if origin is not None and type(None) in args:
            return None
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return self._generic_model_payload(annotation)
        if annotation is str:
            return name
        if annotation is int:
            return 1
        if annotation is float:
            return 1.0
        if annotation is bool:
            return False
        return {}


class MockImageProvider:
    def __init__(self, config: ProviderConfig) -> None:
        self.config = config
        self._results: dict[str, str] = {}

    async def submit(
        self,
        *,
        prompt: str,
        negative_prompt: str,
        reference_files: list[Path],
        params: dict[str, Any],
    ) -> ProviderSubmission:
        width = max(64, min(int(params.get("width", 768)), 2048))
        height = max(64, min(int(params.get("height", 432)), 2048))
        task_id = f"mock-image-{uuid4().hex}"
        encoded = await asyncio.to_thread(self._render_png, prompt, width, height)
        self._results[task_id] = encoded
        return ProviderSubmission(
            task_id=task_id,
            status="completed",
            result={"content_base64": encoded},
        )

    async def poll(self, task_id: str) -> ProviderPollResult:
        encoded = self._results.get(task_id)
        if encoded is None:
            return ProviderPollResult(task_id=task_id, status="failed", error="Mock 图片任务不存在")
        return ProviderPollResult(
            task_id=task_id,
            status="completed",
            content_base64=encoded,
        )

    async def download(self, result: ProviderPollResult, target: Path) -> Path:
        if not result.content_base64:
            raise ProviderError("Mock 图片结果为空")
        content = base64.b64decode(result.content_base64, validate=True)
        return await asyncio.to_thread(atomic_write_bytes, target, content)

    @staticmethod
    def _render_png(prompt: str, width: int, height: int) -> str:
        digest = sum(prompt.encode("utf-8")) % 255
        image = Image.new("RGB", (width, height), (36 + digest // 4, 48, 58 + digest // 3))
        draw = ImageDraw.Draw(image)
        for index in range(8):
            inset = index * min(width, height) // 24
            color = (
                (232 + digest + index * 7) % 255,
                (97 + index * 13) % 255,
                (58 + digest // 2) % 255,
            )
            draw.rectangle(
                (inset, inset, width - inset - 1, height - inset - 1),
                outline=color,
                width=max(1, min(width, height) // 180),
            )
        output = BytesIO()
        image.save(output, format="PNG")
        return base64.b64encode(output.getvalue()).decode("ascii")


class MockVideoProvider:
    def __init__(self, config: ProviderConfig) -> None:
        self.config = config
        settings = get_settings()
        configured_store = config.params.get("task_store_dir")
        store = (
            _resolve_workspace_path(str(configured_store), label="Mock 视频任务目录")
            if configured_store
            else settings.workspace_dir / "provider_tasks"
        )
        self.task_dir = (store / "mock_video").resolve()
        self.result_dir = self.task_dir / "results"
        self.temp_dir = self.task_dir / "temp"
        self.task_dir.mkdir(parents=True, exist_ok=True)
        self.result_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        configured_ffmpeg = config.params.get("ffmpeg_path")
        if configured_ffmpeg:
            _resolve_workspace_path(str(configured_ffmpeg), label="Mock 视频 FFmpeg 路径")
        self.ffmpeg_path = str(configured_ffmpeg or settings.ffmpeg_path)
        self._lock = threading.Lock()

    async def prepare_input_image(self, local_file: Path) -> dict[str, Any]:
        if not local_file.is_file() or local_file.stat().st_size <= 0:
            raise ProviderError("Mock 视频输入关键帧不存在或为空")
        return {"local_file": str(local_file.resolve())}

    async def submit(
        self,
        *,
        prompt: str,
        input_image: dict[str, Any],
        duration_sec: float,
        params: dict[str, Any],
        audio_files: list[Path] | None = None,
    ) -> ProviderSubmission:
        del audio_files
        if duration_sec <= 0:
            raise ProviderError("视频时长必须大于 0")
        if duration_sec > _MAX_MOCK_VIDEO_DURATION_SEC:
            raise ProviderError(
                f"Mock 视频时长不能超过 {_MAX_MOCK_VIDEO_DURATION_SEC:g} 秒"
            )
        task_id = f"mock-video-{uuid4().hex}"
        delay = max(0.0, float(params.get("delay_sec", self.config.params.get("delay_sec", 0.1))))
        record = {
            "task_id": task_id,
            "status": "waiting_provider",
            "prompt": prompt,
            "input_image": input_image,
            "duration_sec": duration_sec,
            "created_at": time.time(),
            "ready_at": time.time() + delay,
            "result_file": "",
            "error": "",
        }
        await asyncio.to_thread(self._write_task, task_id, record)
        return ProviderSubmission(task_id=task_id, status="waiting_provider")

    async def poll(self, task_id: str) -> ProviderPollResult:
        return await asyncio.to_thread(self._poll_sync, task_id)

    async def download(self, result: ProviderPollResult, target: Path) -> Path:
        local_file = result.data.get("local_file")
        if not local_file:
            raise ProviderError("Mock 视频结果缺少本地文件")
        # 纵深防御：结果文件必须位于本 Provider 自己的任务目录内，
        # 伪造结果指向任意本机文件时拒绝复制。
        resolved_local = Path(str(local_file)).resolve()
        task_root = Path(self.task_dir).resolve()
        if not resolved_local.is_relative_to(task_root):
            raise ProviderError("Provider 返回的本地文件超出任务目录范围")
        return await asyncio.to_thread(atomic_copy, resolved_local, target)

    def _task_path(self, task_id: str) -> Path:
        if not task_id.startswith("mock-video-") or any(char in task_id for char in "\\/"):
            raise ProviderError("Mock 视频 task_id 无效")
        return self.task_dir / f"{task_id}.json"

    def _write_task(self, task_id: str, record: dict[str, Any]) -> None:
        content = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
        atomic_write_bytes(self._task_path(task_id), content, temp_dir=self.temp_dir)

    def _read_task(self, task_id: str) -> dict[str, Any] | None:
        path = self._task_path(task_id)
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ProviderError("Mock 视频任务记录损坏") from exc
        return value if isinstance(value, dict) else None

    def _poll_sync(self, task_id: str) -> ProviderPollResult:
        with self._lock:
            record = self._read_task(task_id)
            if record is None:
                return ProviderPollResult(
                    task_id=task_id,
                    status="failed",
                    error="Mock 视频任务不存在",
                )
            if record["status"] == "failed":
                return ProviderPollResult(
                    task_id=task_id,
                    status="failed",
                    error=record.get("error", "Mock 视频任务失败"),
                )
            result_file = Path(record.get("result_file") or "")
            if record["status"] == "completed" and result_file.is_file():
                return ProviderPollResult(
                    task_id=task_id,
                    status="completed",
                    data={"local_file": str(result_file)},
                )
            if time.time() < float(record["ready_at"]):
                return ProviderPollResult(task_id=task_id, status="waiting_provider")
            try:
                result_file = self._render_video(record)
            except Exception as exc:
                record["status"] = "failed"
                record["error"] = str(exc)
                self._write_task(task_id, record)
                return ProviderPollResult(task_id=task_id, status="failed", error=str(exc))
            record["status"] = "completed"
            record["result_file"] = str(result_file)
            self._write_task(task_id, record)
            return ProviderPollResult(
                task_id=task_id,
                status="completed",
                data={"local_file": str(result_file)},
            )

    def _render_video(self, record: dict[str, Any]) -> Path:
        task_id = record["task_id"]
        target = self.result_dir / f"{task_id}.mp4"
        temporary = self.temp_dir / f"{uuid4().hex}.part.mp4"
        duration = float(record["duration_sec"])
        if duration <= 0 or duration > _MAX_MOCK_VIDEO_DURATION_SEC:
            raise ProviderError(
                f"Mock 视频时长必须在 0 到 {_MAX_MOCK_VIDEO_DURATION_SEC:g} 秒之间"
            )
        duration = max(0.1, duration)
        input_path = Path(record.get("input_image", {}).get("local_file", ""))
        if input_path.is_file():
            input_args = ["-loop", "1", "-i", str(input_path)]
        else:
            input_args = ["-f", "lavfi", "-i", "color=c=0x26313a:s=640x360:r=24"]
        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *input_args,
            "-t",
            f"{duration:.3f}",
            "-vf",
            "scale=640:360:force_original_aspect_ratio=decrease,"
            "pad=640:360:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
            "-r",
            "24",
            "-c:v",
            "libx264",
            "-movflags",
            "+faststart",
            str(temporary),
        ]
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=max(30, int(duration * 5)),
            )
            if completed.returncode != 0:
                error = completed.stderr.strip()[-1000:]
                raise ProviderError(f"FFmpeg 生成 Mock 视频失败：{error}")
            if not temporary.is_file() or temporary.stat().st_size <= 0:
                raise ProviderError("FFmpeg 未生成有效视频")
            temporary.replace(target)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProviderError(f"无法执行 FFmpeg：{exc}") from exc
        finally:
            temporary.unlink(missing_ok=True)
        return target


class MockTTSProvider:
    """Mock TTS Provider for testing"""

    def __init__(self, config: ProviderConfig, api_key: str = "") -> None:
        self.config = config
        self.api_key = api_key

    async def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        params: dict[str, Any],
    ) -> bytes:
        """
        生成模拟的音频数据（实际是静音的 MP3）

        在真实场景中，这里会调用 TTS API 生成语音。
        Mock 实现返回一个极小的静音 MP3 文件。
        """
        if not str(text or "").strip():
            raise ProviderError("文本内容为空")
        await asyncio.sleep(0.05)  # 模拟网络延迟

        # 生成 4 帧合法 MPEG-1 Layer III 128kbps 44.1kHz 静音帧（每帧 417 字节），
        # 确保可被 ffprobe/ffmpeg 正确解析为有效音频流。
        silent_frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(413)
        return silent_frame * 4

    def supports_voice(self, voice_id: str) -> bool:
        """Mock provider 支持任意音色"""
        return True
