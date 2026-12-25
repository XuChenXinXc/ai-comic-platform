"""全链路提示词与提取/生成管线审计修复回归测试。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest
from media_test_helpers import _PNG, _shot_create
from sqlalchemy import insert

from app.models.tables import video_version
from app.providers.image.http_image import HttpImageProvider
from app.schemas import (
    AssetExtractionOutput,
    BatchRefinedPromptsOutput,
    NovelAnalysisOutput,
    ProviderConfig,
    ScreenplayOutput,
    ShotDirectorPlanOutput,
    ShotQualityFixOutput,
    ShotVideoPromptOutput,
    StoryReviewOutput,
)
from app.services.asset_service import AssetService
from app.services.director_plan import (
    DirectorPlan,
    DirectorTimelineSegment,
    render_director_video_prompt,
)
from app.services.errors import ServiceError
from app.services.file_service import file_service
from app.services.media_service import MediaService
from app.services.natural_video_prompt import (
    _negative_line,
    parse_reference_anchors,
    render_natural_video_prompt,
)
from app.services.prompt_service import (
    compile_asset_prompt,
    compile_keyframe_prompt,
    shot_template_context,
)
from app.services.prop_utils import _CRITICAL_PROP_HINTS, is_critical_prop
from app.services.shot_service import ShotService
from app.services.writing_service import WritingService, screenplay_spatial_issues


def _sample_analysis(
    *,
    summary: str = "测试摘要",
    locations: list[str] | None = None,
    main_characters: list[str] | None = None,
    key_props: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "summary": summary,
        "genre": "都市悬疑",
        "time_period": "现代",
        "locations": locations or ["七楼办公室"],
        "worldview": "现代都市",
        "main_characters": main_characters or ["林舟"],
        "character_relations": [],
        "key_props": key_props or ["设计图"],
        "core_conflict": "寻找关键证据",
        "plot_structure": {"opening": "开端", "climax": "高潮", "ending": "结局"},
        "emotion_curve": [],
        "foreshadowing": [],
        "visualizable_content": [],
        "hard_to_visualize": [],
        "production_risks": [],
    }


def test_screenplay_evidence_normalizes_speaker_colon_quotes() -> None:
    """说话人对白证据应兼容半角与全角冒号分隔，且可读化不丢失 speaker。"""
    context = {
        "screenplay_review": {
            "target_refs": ["P001"],
            "dialogue_target_refs": ["P001"],
            "items": [{"ref": "P001", "text": "林舟说：“别回头。”"}],
            "scenes": [
                {
                    "scene_no": 1,
                    "scene_name": "走廊",
                    "action": "林舟站在门前。",
                    "dialogue": [{"speaker": "林舟", "text": "别回头。"}],
                    "narration": [],
                    "time_weather": "夜",
                    "props": [],
                    "characters": ["林舟"],
                    "transition_to_next": "推门进屋",
                }
            ],
        }
    }
    output = StoryReviewOutput.model_validate(
        {
            "checked_refs": ["P001"],
            "dialogue_checked_refs": ["P001"],
            "issues": ["说话人语气有误"],
            "findings": [
                {
                    "ref": "P001",
                    "scene_no": 1,
                    "kind": "speaker",
                    "issue": "说话人语气有误",
                    "severity": "error",
                    "source_quote": "林舟说：“别回头。”",
                    "screenplay_quote": "林舟:别回头。",
                }
            ],
        },
        context=context,
    )
    assert len(output.findings) == 1


def test_writing_spatial_pairs_and_batched_established_names(
    writing_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扩展空间对能检出跨空间切换，且分批剧本提取向后批透传 established_names。"""
    issues = screenplay_spatial_issues(
        {
            "scenes": [
                {
                    "scene_no": 1,
                    "scene_name": "公司公共区",
                    "action": "林舟穿过走廊走进办公室，坐到工位前。",
                }
            ]
        }
    )
    assert any("走廊" in item and "办公室" in item for item in issues)

    writing: WritingService = writing_job_services["writing"]
    chapter = writing_job_services["chapter"]
    long_text = "\n\n".join(
        f"第{idx}段：林舟在七楼办公室反复核对设计图上的尺寸细节、"
        + ("窗外天色渐暗，" * 30)
        + "准备确认最终方案。"
        for idx in range(1, 7)
    )
    writing_job_services["chapters"].update(chapter["id"], {"source_text": long_text})
    writing.update_analysis(
        chapter["id"],
        {"content": _sample_analysis(), "status": "confirmed"},
    )

    calls: list[str] = []

    class BatchedProvider:
        async def generate_json(self, **values: Any) -> Any:
            if values["schema"] is NovelAnalysisOutput:
                return NovelAnalysisOutput.model_validate(_sample_analysis())
            if values["schema"] is StoryReviewOutput:
                payload = json.loads(values["user_prompt"])
                return StoryReviewOutput(
                    checked_refs=[item["ref"] for item in payload["items"]],
                    dialogue_checked_refs=payload.get("dialogue_target_refs") or [],
                    issues=[],
                    findings=[],
                )
            calls.append(values["user_prompt"])
            batch_payload = values["user_prompt"].split("【本批待提取原文】\n", 1)[1]
            raw_list = json.loads(batch_payload.split("\n\n【分批衔接上下文】", 1)[0])
            refs = [item["source_ref"] for item in raw_list]
            return ScreenplayOutput.model_validate(
                {
                    "title": "测试剧本",
                    "logline": "连贯提取测试",
                    "scenes": [
                        {
                            "scene_no": 1,
                            "scene_name": "七楼办公室",
                            "time_weather": "白天，室内",
                            "characters": ["林舟"],
                            "action": "林舟检查设计图。",
                            "dialogue": [],
                            "narration": [],
                            "emotion": "平静",
                            "objective": "确认方案",
                            "transition_to_next": "离开办公室",
                            "props": ["设计图"],
                            "source_refs": refs,
                            "target_duration_sec": 30,
                        }
                    ],
                }
            )

    monkeypatch.setattr(
        writing,
        "_provider",
        lambda _provider_id: (BatchedProvider(), {"id": "mock-text", "params": {}}),
    )
    monkeypatch.setattr(
        "app.services.writing_service._SOURCE_EXTRACTION_BATCH_SIZE",
        2,
    )
    job = writing.queue_screenplay(chapter["id"], {})
    asyncio.run(writing.handle_screenplay(job))
    assert len(calls) >= 2
    assert "established_names" not in calls[0]
    assert "established_names" in calls[1]
    assert "七楼办公室" in calls[1]
    assert "设计图" in calls[1]


def test_prop_utils_generalized_and_asset_analysis_downgraded(
    extraction_chain_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prop_utils 不含测试小说人名硬编码；剧本存在时分析结果降级为辅助参考。"""
    assert not any("顾珩" in hint for hint in _CRITICAL_PROP_HINTS)
    assert is_critical_prop("存有关键录音的手机") is True
    assert is_critical_prop("家族契约") is True
    assert is_critical_prop("水杯") is False

    services = extraction_chain_services
    writing: WritingService = services["writing"]
    assets: AssetService = services["assets"]
    chapter = services["chapter"]
    writing.update_analysis(
        chapter["id"],
        {
            "content": _sample_analysis(
                summary="密信事件",
                main_characters=["小明"],
                locations=["老宅大院"],
                key_props=["密信"],
            )
        },
    )
    writing.update_screenplay(
        chapter["id"],
        {
            "content": {
                "title": "密信",
                "logline": "烧毁密信",
                "scenes": [
                    {
                        "scene_no": 1,
                        "scene_name": "旧屋",
                        "characters": ["小明"],
                        "action": "小明拿出密信烧毁。",
                        "dialogue": [],
                        "narration": [],
                        "emotion": "紧张",
                        "objective": "销毁线索",
                        "transition_to_next": "离开",
                        "props": ["密信"],
                        "source_refs": ["P001"],
                        "target_duration_sec": 30,
                    }
                ],
            },
            "status": "confirmed",
            "skip_review": True,
        },
    )
    captured_prompts: list[str] = []

    class CaptureAssetProvider:
        async def generate_json(self, **values: Any) -> AssetExtractionOutput:
            captured_prompts.append(values["user_prompt"])
            return AssetExtractionOutput.model_validate(
                {
                    "characters": [],
                    "scenes": [],
                    "props": [
                        {
                            "name": "密信",
                            "description": "折叠的泛黄密信，火漆封口碎裂",
                            "material": "旧宣纸，红色蜡封",
                            "prompt": "泛黄折叠信纸，火漆印破碎",
                            "negative_prompt": "人物、文字",
                            "consistency_keywords": ["泛黄信纸", "破碎火漆"],
                            "composition": "中心特写",
                            "importance": "core",
                        }
                    ],
                }
            )

    monkeypatch.setattr(
        assets.providers,
        "resolve",
        lambda **_kw: (CaptureAssetProvider(), {"id": "mock-text", "params": {}}),
    )
    asyncio.run(
        assets.handle_extract(
            {
                "project_id": services["project"]["id"],
                "chapter_id": chapter["id"],
                "provider_id": "mock-text",
                "input_json": json.dumps({"asset_types": ["prop"], "params": {}}),
            }
        )
    )
    assert captured_prompts
    assert "小说正文分析参考（辅助背景" in captured_prompts[0]
    assert "小说正文分析确立的核心资产基准（权威依据" not in captured_prompts[0]
    assert "【本集剧本事实（权威依据" in captured_prompts[0]


@pytest.mark.parametrize("style_prompt", ["东方二维国漫", "半写实 3D 国漫风", "写实真人风格"])
def test_setting_sheets_omit_placeholder_filler_and_match_builtin(style_prompt: str) -> None:
    """三类设定图在稀疏字段下不输出占位废话、适配媒介且模板与内置完全一致。"""
    for asset_type, profile in (
        ("character", {"gender": "女", "costume": "深青风衣"}),
        ("prop", {"description": "磨损黄铜怀表"}),
        ("scene", {"architecture": "老式木屋内部"}),
    ):
        templated = compile_asset_prompt(
            style_prompt=style_prompt,
            aspect_ratio="16:9",
            asset_type=asset_type,
            asset_name="测试对象",
            profile=profile,
            prompt="",
            negative_prompt="",
            consistency_keywords=[],
            composition="",
            use_template=True,
        )
        builtin = compile_asset_prompt(
            style_prompt=style_prompt,
            aspect_ratio="16:9",
            asset_type=asset_type,
            asset_name="测试对象",
            profile=profile,
            prompt="",
            negative_prompt="",
            consistency_keywords=[],
            composition="",
            use_template=False,
        )
        assert templated == builtin
        assert "以素材资料为准" not in templated
        assert "以场景资料为准" not in templated
        assert "角色常用站位" not in templated
        if style_prompt != "东方二维国漫":
            assert "以二维笔触与色块概括" not in templated
            assert "不使用真实PBR反射" not in templated


def test_scene_family_batch_and_auto_prepare_queue_anchor_first(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景族批量与自动备图均先排锚点并挂载依赖，完成后自动回填参考图。"""
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media: MediaService = media_job_services["media"]
    project = media_job_services["project"]
    assets = AssetService(database, jobs)

    anchor = assets.create(
        project["id"],
        {
            "asset_type": "scene",
            "name": "古刹山门",
            "prompt": "青石山门，朱红柱廊",
            "profile": {"scene_family": "古刹", "family_anchor": True},
        },
    )
    member = assets.create(
        project["id"],
        {
            "asset_type": "scene",
            "name": "古刹偏殿",
            "prompt": "偏殿石阶，木窗透光",
            "profile": {"scene_family": "古刹", "family_anchor": False},
        },
    )

    class FakeImageProvider:
        async def submit(self, **_kw: Any) -> Any:
            from app.schemas import ProviderSubmission

            return ProviderSubmission(task_id="img-task", status="completed")

        async def poll(self, _task_id: str) -> Any:
            from app.schemas import ProviderPollResult

            return ProviderPollResult(status="completed", content=_PNG)

        async def download(self, _result: Any, target: Path) -> None:
            Path(target).write_bytes(_PNG)

    monkeypatch.setattr(
        media.providers,
        "resolve",
        lambda **_kw: (
            FakeImageProvider(),
            {"id": "mock-image", "model": "gpt-image-2", "timeout_sec": 30, "params": {}},
        ),
    )

    # 1. 直接单生成族成员仍然严格报错
    with pytest.raises(ServiceError, match="先生成锚点场景"):
        media.queue_asset_image(member["id"], {})

    # 2. 乱序传入 [member, anchor] 批量入队，应先排 anchor 并让 member 依赖 anchor
    monkeypatch.setattr(jobs.runner, "enqueue", lambda *_a, **_kw: None)
    batch = media.queue_asset_image_batch(
        project["id"],
        {"ids": [member["id"], anchor["id"]]},
    )
    assert len(batch["jobs"]) == 2
    assert batch["preflight_failures"] == []
    anchor_job = jobs.repository.get(batch["jobs"][0]["id"])
    member_job = jobs.repository.get(batch["jobs"][1]["id"])
    assert anchor_job is not None and member_job is not None
    anchor_input = anchor_job["input_data"]
    member_input = member_job["input_data"]
    member_deps = member_job["depends_on"]
    assert anchor_input["asset_id"] == anchor["id"]
    assert member_input["asset_id"] == member["id"]
    assert member_input["pending_family_anchor_asset_id"] == anchor["id"]
    assert anchor_job["id"] in member_deps

    # 3. 执行锚点任务再执行成员任务，成员应自动补回锚点图参考路径
    anchor_result = asyncio.run(media.handle_asset_image(anchor_job))
    jobs.repository.complete(anchor_job["id"], anchor_result)
    asyncio.run(media.handle_asset_image(member_job))
    member_images = media.list_asset_images(member["id"])
    anchor_images = media.list_asset_images(anchor["id"])
    assert len(member_images) == 1
    assert anchor_images[0]["file_path"] in member_images[0]["reference_files_json"]


def test_storyboard_dynamic_subject_dialogue_split_narration_budget_and_assets() -> None:
    """分镜动态主语剥离、跨说话人分片、旁白落位保留、动态预算表与相关资产召回。"""
    # 1. 任意新角色名动作前缀补全
    scene = {
        "scene_no": 1,
        "characters": ["陈默"],
        "action": "陈默推开铁门，转身反锁插销。",
    }
    shots = [
        {"action": "陈默推开铁门。", "coverage_refs": ["S1:A01"], "character_names": ["陈默"]}
    ]
    repairs = ShotService._repair_scene_action_coverage(scene, shots)
    assert repairs
    assert shots[0]["action"] == "陈默推开铁门，转身反锁插销。"

    # 2. 跨说话人短句不在组尾被截断（两条各 15 字，总计 30 > 24）
    bundles = ShotService._scene_dialogue_fragments(
        {
            "scene_no": 1,
            "dialogue": [
                {"speaker": "甲", "text": "你确定今天晚上还要一个人过去吗。"},
                {"speaker": "乙", "text": "事不宜迟我们必须现在就出发才行。"},
            ],
        }
    )
    assert len(bundles) == 2
    assert bundles[0]["lines"][0]["text"] == "你确定今天晚上还要一个人过去吗。"
    assert bundles[1]["lines"][0]["text"] == "事不宜迟我们必须现在就出发才行。"

    # 3. 旁白等价归一化时保留原落位，不堆到 shots[0]
    narration_shots = [
        {"narration": "", "next_hook": "收尾"},
        {"narration": "旁白：三天后的清晨", "next_hook": "收尾"},
    ]
    ShotService._synchronize_scene_story_fields(
        {"narration": ["三天后的清晨。"], "transition_to_next": "收尾"},
        narration_shots,
    )
    assert narration_shots[0]["narration"] == ""
    assert narration_shots[1]["narration"] == "三天后的清晨。"

    # 4. 含动作长对白场次预算表按 24 字口径动态计算，而非固定 15 秒/37 字
    table = ShotService._build_shot_budget_table(
        [
            {
                "scene_no": 1,
                "action": "林舟翻找档案并大步走向门口。",
                "target_duration_sec": 15,
                "dialogue": [{"speaker": "林舟", "text": "字" * 80}],
            }
        ]
    )
    assert "15 秒/24 字" in table
    assert "15 秒/37 字" not in table

    # 5. 相关资产召回包含双向人名匹配、对白中核心道具与同族邻近场景
    relevant = ShotService._scene_relevant_assets(
        {
            "scene_name": "古宅正门",
            "characters": ["阿默"],
            "props": [],
            "action": "阿默快步走向偏厢。",
            "dialogue": [{"speaker": "阿默", "text": "带着青铜罗盘离开。"}],
            "transition_to_next": "进入偏厢",
        },
        [
            {
                "id": "sc1",
                "asset_type": "scene",
                "name": "古宅正门",
                "profile": {"scene_family": "古宅"},
            },
            {
                "id": "sc2",
                "asset_type": "scene",
                "name": "偏厢",
                "profile": {"scene_family": "古宅"},
            },
            {"id": "ch1", "asset_type": "character", "name": "陈阿默"},
            {"id": "pr1", "asset_type": "prop", "name": "青铜罗盘", "importance": "core"},
        ],
    )
    relevant_ids = {item["id"] for item in relevant}
    assert {"sc1", "sc2", "ch1", "pr1"}.issubset(relevant_ids)


def test_continuity_and_quality_fix_clear_stale_overrides(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_continuity_shot_brief 含视线与动势；连贯/质量修复后清理过期覆盖与导演计划。"""
    brief = ShotService._continuity_shot_brief(
        {
            "shot_no": 1,
            "duration_sec": 6,
            "positions": [
                {
                    "character": "林雪",
                    "position": "画面左侧",
                    "facing": "向右",
                    "gaze": "看向门缝",
                    "action_direction": "向前推门",
                }
            ],
        },
        is_previous=False,
    )
    assert "视线看向门缝" in brief
    assert "动势向前推门" in brief

    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    shots = ShotService(database, jobs)
    created = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="林雪看着木门。",
            end_state="林雪起身推开门",
            image_prompt="林雪站在门前",
            image_prompt_override="旧手工关键帧覆盖",
            video_prompt="0-6秒：林雪站立。站起推门。",
            video_prompt_override="旧手工视频覆盖",
        ).model_dump(),
    )
    shots.update(
        created["id"],
        {
            "director_plan": {
                "shotPurpose": "旧计划",
                "audienceFocus": {"first": "林雪", "second": "木门"},
                "composition": "centered",
                "timeline": [{"start": 0, "end": 6, "action": "看着木门"}],
            }
        },
    )

    class FixProvider:
        async def generate_json(self, **values: Any) -> ShotQualityFixOutput:
            assert values["schema"] is ShotQualityFixOutput
            return ShotQualityFixOutput.model_validate(
                {
                    "changed_fields": ["end_state"],
                    "end_state": "林雪站起身推开木门。",
                    "reason": "补齐站起动作结果",
                }
            )

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (FixProvider(), {"id": "mock-text", "params": {}}),
    )
    monkeypatch.setattr(shots, "_shot_quality_warnings", lambda _s: ["缺少站起动作"])
    job = jobs.create(
        project_id=media_job_services["project"]["id"],
        job_type="fix_shot_quality",
        target_type="project",
        target_id=media_job_services["project"]["id"],
        provider_kind="text",
        provider_id="mock-text",
        input_data={"ids": [created["id"]], "params": {}},
    )
    raw_job = jobs.repository.get(job["id"])
    assert raw_job is not None
    res = asyncio.run(shots.handle_quality_fix(raw_job))
    assert res["fixed"] == 1
    assert shots.get(created["id"])["end_state"] == "林雪站起身推开木门。"
    refreshed = shots.get(created["id"])
    assert refreshed["image_prompt_override"] == "旧手工关键帧覆盖"
    assert refreshed["video_prompt_override"] == ""
    assert refreshed["director_plan"] == {}
    cleared_by_action = ShotService._clear_stale_prompt_overrides(
        {"action": "林雪站起身推开门"},
        snapshot={
            **refreshed,
            "video_prompt_override": "旧视频",
            "director_plan": {"shotPurpose": "test"},
        },
    )
    assert cleared_by_action["image_prompt_override"] == ""
    assert cleared_by_action["video_prompt_override"] == ""
    assert cleared_by_action["director_plan"] == {}


def test_keyframe_strips_verbatim_text_empty_vo_and_http_json_chinese_anchors(
    tmp_path: Path,
) -> None:
    """静态关键帧剥离逐字对白/旁白、空镜带旁白不造人，非 multipart 支持中文锚点替换。"""
    context = shot_template_context(
        {
            "narration": "旁白：这一晚风雪交加。",
            "shot_type": "大远景",
            "frame_description": "清晨无人古道尽头的老旧山门。",
            "character_ids": [],
        },
        {},
        scene_info="建筑风格青砖黛瓦；光线时段黎明冷光",
    )
    prompt = compile_keyframe_prompt(
        style_prompt="东方二维国漫",
        aspect_ratio="16:9",
        image_prompt="无人雪夜古刹山门空镜。",
        anchors=[],
        shot_context=context,
    )
    assert "本镜为无人空镜" in prompt
    assert "这一晚风雪交加" not in prompt
    assert "空间档案：建筑风格青砖黛瓦；光线时段黎明冷光。" in prompt

    provider = HttpImageProvider(
        ProviderConfig(
            id="img-json",
            name="img-json",
            kind="image",
            adapter="http_image",
            base_url="https://example.com",
            api_key="test",
            model="gpt-image-2",
            params={"reference_anchor_style": "chinese", "reference_mode": "base64"},
        )
    )
    ref_file = tmp_path / "ref.png"
    ref_file.write_bytes(_PNG)
    captured: list[dict[str, Any]] = []

    async def fake_request_json(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs["json"])
        return {"task_id": "t-1", "status": "submitted"}

    provider._request_json = fake_request_json  # type: ignore[method-assign]
    asyncio.run(
        provider.submit(
            prompt="以 @Image1 为起始画面，参考 @Image2 场景。",
            negative_prompt="",
            reference_files=[ref_file],
            params={},
        )
    )
    assert captured[0]["prompt"] == "以 图片1 为起始画面，参考 图片2 场景。"


def test_video_prompt_flicker_negative_rules_and_director_plan_completeness(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空负向保留 dynamic_rules、「心脏跳动」不误松懈频闪保护、导演计划补全元数据。"""
    neg_line = _negative_line("", ("写实化动态", "PBR 材质"), intentional_flicker=False)
    assert "写实化动态" in neg_line
    assert "PBR 材质" in neg_line

    video_text = render_natural_video_prompt(
        style_prompt="二维国漫",
        aspect_ratio="16:9",
        duration_sec=6,
        action_flow="林雪捂着胸口感受心脏跳动。",
        shot_context={"characters": ["林雪"], "opening_frame": "林雪站立"},
        dialogue_entries=[],
        tokens=parse_reference_anchors(["@Image1：关键帧。"]),
    )
    assert "光源无频闪" in video_text
    assert "灯光频闪" in video_text

    plan = DirectorPlan.model_validate(
        {
            "shot_purpose": "聚焦情绪递进",
            "audience_focus": {"first": "林雪", "second": "背影"},
            "composition": "layered-depth",
            "camera_motivation": "随呼吸轻微推近",
            "performance": "林雪缓缓转头，感受心跳跳动。",
        }
    )
    dir_prompt = render_director_video_prompt(
        style_prompt="三维国漫",
        aspect_ratio="16:9",
        director_plan=plan,
        timeline=[DirectorTimelineSegment(start=0, end=6, action="转头凝视")],
        dialogue_bindings=[],
        initial_state="站在走廊",
        end_state="看向窗外",
        shot_type="近景",
        duration_sec=6,
        camera_angle="俯拍",
        camera_move="慢推",
        positions="林雪：画面左侧，向右；苏晴：画面右侧（随后入画）",
        expressions="林雪：警惕",
        voice_over="夜色深沉。",
        characters=["林雪", "苏晴"],
    )
    assert "时长约 6 秒" in dir_prompt
    assert "机位俯拍" in dir_prompt
    assert "运镜采用慢推" in dir_prompt
    assert "苏晴在起始画面中不出现" in dir_prompt
    assert "随后入画" in dir_prompt
    assert "警惕" in dir_prompt
    assert "旁白与画外音由后期合成" in dir_prompt
    assert "光源无频闪" in dir_prompt

    # queue_video 允许有效 director_plan 在无 video_prompt 下入队，并拦截 @Image2 语义偏移
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media: MediaService = media_job_services["media"]
    shots = ShotService(database, jobs)
    prev_shot = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="走出房间",
            video_prompt="0-6秒：走出房间。",
        ).model_dump(),
    )
    media.upload_keyframe(prev_shot["id"], "k1.png", "image/png", _PNG)
    end_frame = file_service.resolve_project_path(
        media_job_services["project"]["id"], "ef.png"
    )
    end_frame.parent.mkdir(parents=True, exist_ok=True)
    end_frame.write_bytes(_PNG)

    with database.engine.begin() as conn:
        conn.execute(
            insert(video_version).values(
                id="vid-prev",
                shot_id=prev_shot["id"],
                version_no=1,
                file_path="v1.mp4",
                end_frame_path="ef.png",
                status="completed",
                is_current=1,
                created_at="2026-01-01T00:00:00Z",
            )
        )

    plan_only_shot = shots.create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="站在走廊",
            transition_from_prev="continuous",
            video_prompt="",
            end_state="走到镜头前",
        ).model_dump(),
    )
    shots.update(
        plan_only_shot["id"],
        {
            "director_plan": {
                "shotPurpose": "建立连贯动作",
                "audienceFocus": {"first": "主角", "second": "走廊"},
                "composition": "centered",
                "timeline": [{"start": 0, "end": 6, "action": "走向镜头"}],
            }
        },
    )
    media.upload_keyframe(plan_only_shot["id"], "k2.png", "image/png", _PNG)
    original_resolve = media.providers.resolve

    def _resolve_with_multi_video(**kwargs: Any) -> tuple[Any, dict[str, Any]]:
        provider, cfg = original_resolve(**kwargs)
        if kwargs.get("kind") == "video":
            class _MultiVideoProxy:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner
                    self.supports_multiple_input_images = True

                def prepare_input_images(self, items: list[Any]) -> list[Any]:
                    return items

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._inner, name)

            return _MultiVideoProxy(provider), cfg
        return provider, cfg

    monkeypatch.setattr(media.providers, "resolve", _resolve_with_multi_video)
    queued = media.queue_video(plan_only_shot["id"], {})
    assert queued["job_type"] == "generate_video"

    shots.update(
        plan_only_shot["id"],
        {"video_prompt_override": "场景结构、陈设与光线沿用 @Image2 的参考素材。"},
    )
    with pytest.raises(ServiceError, match="仍指向场景/角色/物品素材而非「上一镜结束帧」"):
        media.queue_video(plan_only_shot["id"], {})


def test_shot_pipeline_mode_source_refine_retry_and_quality_warnings(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全链编排传 mode=source；精修重试更新结果且保留协议尾；质量检查兜底 action 与旁白。"""
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media: MediaService = media_job_services["media"]
    project = media_job_services["project"]
    chapter = media_job_services["chapter"]
    shots = ShotService(database, jobs)

    shot_rec = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="林舟站在门口，抬头望去。",
            start_state="林舟站立",
            end_state="林舟站着",
            video_prompt="",
        ).model_dump(),
    )
    shot_two = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="林舟走进屋内。",
            start_state="林舟站在门口",
            end_state="林舟走到桌前",
            video_prompt="林舟走进屋内停在桌前。",
        ).model_dump(),
    )

    # 1. handle_shot_pipeline 对缺 video_prompt/override/director_plan 的分镜传 mode=source
    pipeline_input = {"chapter_id": chapter["id"], "params": {}}
    pipeline_job = jobs.create(
        project_id=project["id"],
        chapter_id=chapter["id"],
        job_type="run_shot_pipeline",
        target_type="chapter",
        target_id=chapter["id"],
        input_data=pipeline_input,
    )
    asyncio.run(media.handle_shot_pipeline({**pipeline_job, "input_data": pipeline_input}))
    video_jobs = [
        job
        for job in jobs.list(project_id=project["id"])
        if job["job_type"] == "generate_shot_video_prompt" and job["target_id"] == shot_rec["id"]
    ]
    assert video_jobs
    raw_video_job = jobs.repository.get(video_jobs[0]["id"])
    assert raw_video_job is not None
    assert raw_video_job["input_data"].get("mode") == "source"

    # 2. mode=source 即使已有 final_video_prompt 仍走 source 生成并写入 video_prompt
    class SourceGenProvider:
        async def generate_json(self, **values: Any) -> ShotVideoPromptOutput:
            assert values["schema"] is ShotVideoPromptOutput
            return ShotVideoPromptOutput.model_validate(
                {
                    "prompt": "0-6秒：林舟站在门口缓缓抬头。",
                    "negative_prompt": "文字、水印",
                }
            )

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (SourceGenProvider(), {"id": "mock-text", "params": {}}),
    )
    shots.update(shot_rec["id"], {"video_prompt_override": "已有手工覆盖"})
    source_job = shots.queue_prompt(shot_rec["id"], "video", {"mode": "source"})
    raw_source_job = jobs.repository.get(source_job["id"])
    assert raw_source_job is not None
    asyncio.run(shots.handle_video_prompt(raw_source_job))
    assert shots.get(shot_rec["id"])["video_prompt"] == "0-6秒：林舟站在门口缓缓抬头。"

    # 3. _refine_block_issues 拒绝改写对话原句；_refine_one_type 重试回填 result 并回补协议尾
    block_issues = ShotService._refine_block_issues(
        [
            {
                "shot_no": 1,
                "final_video_prompt": "以 @Image1 为首帧。第1句，林舟说：“别动。”",
            }
        ],
        ["以 @Image1 为首帧。第1句，林舟说：“快走。”"],
        "final_video_prompt",
        "video",
    )
    assert 0 in block_issues and any("第1句对白" in msg for msg in block_issues[0])

    shots.update(shot_rec["id"], {"video_prompt": "林舟缓缓抬头。", "video_prompt_override": ""})
    shots.update(shot_two["id"], {"video_prompt_override": ""})
    listed = shots.list_project(project["id"])

    class RefineRetryProvider:
        async def generate_json(self, **values: Any) -> BatchRefinedPromptsOutput:
            assert values["schema"] is BatchRefinedPromptsOutput
            if "上一次输出未通过校验" not in values["user_prompt"]:
                return BatchRefinedPromptsOutput.model_validate(
                    {"prompts": ["【旧模板】坏结果", "【旧模板】坏结果"], "changes": []}
                )
            per_shot_tokens = [
                list(dict.fromkeys(re.findall(r"@Image\d+", item["final_video_prompt"])))
                for item in listed
            ]
            verbs = ["林舟缓缓抬头望向前方。", "林舟稳步走进屋里。"]
            prompts = [
                (f"参考 {'、'.join(toks)}。" if toks else "") + verb
                for toks, verb in zip(per_shot_tokens, verbs, strict=True)
            ]
            return BatchRefinedPromptsOutput.model_validate(
                {
                    "prompts": prompts,
                    "changes": [{"shot_no": 1, "reason": "精修动作衔接"}],
                }
            )

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (RefineRetryProvider(), {"id": "mock-text", "params": {}}),
    )
    refine_job = shots.queue_refine_prompts(project["id"], {"prompt_types": ["video"]})
    refine_res = asyncio.run(
        shots._refine_one_type(
            refine_job,
            project,
            "video",
            chunk_size=6,
            params={},
            progress_offset=0,
            progress_total=1,
        )
    )
    assert refine_res["failures"] == []
    assert refine_res["applied"] == 2
    assert refine_res["changes"][0]["reason"] == "精修动作衔接"
    refreshed = {item["id"]: item for item in shots.list_project(project["id"])}
    orig_by_id = {item["id"]: item for item in listed}
    if "Negative:" in orig_by_id[shot_rec["id"]]["final_video_prompt"]:
        assert "Negative:" in refreshed[shot_rec["id"]]["video_prompt_override"]

    # 4. _shot_quality_warnings 在 video_prompt 为空时从 action 检查姿态，且检测旁白超载
    no_vp_warnings = ShotService._shot_quality_warnings(
        {
            "duration_sec": 5,
            "action": "林舟缓缓坐下。",
            "end_state": "林舟坐着。",
            "video_prompt": "",
            "dialogue": [],
            "narration": "",
        }
    )
    assert no_vp_warnings == []
    vo_warnings = ShotService._shot_quality_warnings(
        {
            "duration_sec": 5,
            "action": "林舟站着。",
            "end_state": "林舟站着。",
            "video_prompt": "",
            "dialogue": [],
            "narration": "这一段超级长的旁白足足有三十多个汉字用来测试五秒镜头根本念不完。",
        }
    )
    assert any("旁白" in msg for msg in vo_warnings)

    # 5. queue_director_plan / handle_director_plan 校验预期签名
    dir_shot = shots.get(shot_rec["id"])
    dir_job = shots.queue_director_plan(dir_shot["id"], {})
    raw_dir_job = jobs.repository.get(dir_job["id"])
    assert raw_dir_job is not None
    assert raw_dir_job["input_data"]["expected_prompt_signature"]

    class DirProvider:
        async def generate_json(self, **_kw: Any) -> ShotDirectorPlanOutput:
            raise AssertionError("签名失效后应直接跳过，不应调用模型")

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (DirProvider(), {"id": "mock-text", "params": {}}),
    )
    shots.update(dir_shot["id"], {"action": "林舟转身离开门口。"})
    skipped = asyncio.run(shots.handle_director_plan(raw_dir_job))
    assert skipped.get("skipped") is True
