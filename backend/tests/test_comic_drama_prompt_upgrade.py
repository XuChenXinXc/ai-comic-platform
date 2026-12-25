"""全套 AI 漫剧提示词升级（P0 + P1 + P2）回归测试。

验证：
1. 画风引擎：普通 2D/日漫/韩漫不误禁 cel-shading；2.5D/厚涂独立推导；半写实无勾线矛盾；
2. 画幅透传：默认 16:9 横屏为主，同时允许 9:16 竖屏在提示词、生图尺寸与视频参数全链生效；
3. Schema 净化：PropAssetOutput.importance 缺省不崩溃；废弃光照/氛围字段不暴露进 LLM Schema；
4. 资产与关键帧净化：设定图去除中文资料卡、俯视平面图、元规则与内联 negative prompt，正负通道分离；
5. 音画协同：无音频文件时 Seedance 默认静音（generate_audio=False）且 audio_driven=False；
   音频工作台补齐分镜旁白（shot.narration）；视频/图片锚点支持 chinese/english 映射；
6. 关键帧 QA 闭环：确定性 85 分门槛与防低分重试覆盖高分当前版本；
7. 运镜库全部预设通过自然语言校验（无角度数与匀速禁用词）；
8. TTS 语速/音高/表演指令透传。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import requests

from app.dynamic_pipeline.visual_anchor import build_visual_style_spec
from app.providers.image.http_image import HttpImageProvider
from app.providers.mock import MockTextProvider
from app.providers.text.parameters import schema_instructions
from app.providers.tts import edge_tts as edge_tts_mod
from app.providers.tts.edge_tts import EdgeTTSProvider
from app.providers.tts.openai_tts import OpenAITTSProvider
from app.providers.video.http_video import HttpVideoProvider
from app.schemas import (
    AssetExtractionOutput,
    KeyframeQaOutput,
    PropAssetOutput,
    ProviderConfig,
    ShotOutput,
    ShotReviewPatchItem,
)
from app.services.audio_service import AudioService
from app.services.camera_library import ALL_CAMERA_PRESETS
from app.services.media_service import MediaService
from app.services.natural_video_prompt import validate_natural_style
from app.services.prompt_service import (
    compile_asset_prompt,
    compile_keyframe_prompt,
    effective_video_duration,
    resolve_asset_negative_prompt,
    resolve_visual_aspect_ratio,
)
from app.services.shot_service import ShotService


def test_漫剧画风引擎_普通二维不误禁cel_shading且覆盖厚涂与日韩漫() -> None:
    guoman = build_visual_style_spec(style_prompt="现代都市二维国漫风")
    assert guoman.line.type == "清晰描线"
    assert "cel-shading" not in [item.casefold() for item in guoman.forbidden_styles]

    painterly = build_visual_style_spec(style_prompt="2.5D国风厚涂动画")
    assert painterly.material.method == "厚涂绘画质感"
    assert "2.5D厚涂漫剧动画质感" in painterly.render_fingerprint
    assert "cel-shading" in painterly.forbidden_styles

    webtoon = build_visual_style_spec(style_prompt="韩系条漫精品插画风")
    assert webtoon.line.type == "清晰描线"

    semi = build_visual_style_spec(style_prompt="半写实高清4K电影质感国漫风")
    assert "轮廓线极弱" not in semi.render_fingerprint
    assert "线条细腻克制" in semi.render_fingerprint


def test_画幅全链路支持16比9默认与9比16竖屏透传(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_visual_aspect_ratio("keyframe", "") == "16:9"
    assert resolve_visual_aspect_ratio("keyframe", "16:9") == "16:9"
    assert resolve_visual_aspect_ratio("keyframe", "9:16") == "9:16"
    assert resolve_visual_aspect_ratio("scene", "9:16") == "9:16"
    assert resolve_visual_aspect_ratio("character", "9:16") == "3:2"

    # GPT-Image-2 动态按画幅映射 2K 尺寸
    size_16_9 = MediaService._image_generation_params(
        "gpt-image-2", "keyframe", {}, aspect_ratio="16:9"
    )["size"]
    size_9_16 = MediaService._image_generation_params(
        "gpt-image-2", "keyframe", {}, aspect_ratio="9:16"
    )["size"]
    assert size_16_9 == "2048x1152"
    assert size_9_16 == "1152x2048"

    # 视频适配器将 aspect_ratio 映射到 Seedance/Grok 的 size 字段并支持参考图锚点样式转换
    provider = HttpVideoProvider(
        ProviderConfig(
            id="vid-seedance",
            kind="video",
            adapter="http_video",
            base_url="https://api.apib.ai/v1",
            model="doubao-seedance-2.0",
            params={"reference_anchor_style": "chinese"},
        )
    )
    captured: list[dict[str, Any]] = []

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs["json"])
        return {"data": [{"task_id": "task-1", "status": "queued"}]}

    monkeypatch.setattr(provider, "_request_json", fake_request)
    asyncio.run(
        provider.submit(
            prompt="以 @Image1 为首帧，角色沿用 @Image2。",
            input_image={"values": ["https://cdn.example/1.png"]},
            duration_sec=6.0,
            params={"aspect_ratio": "9:16", "generate_audio": False},
        )
    )
    assert captured[0]["size"] == "9:16"
    assert "aspect_ratio" not in captured[0]
    assert captured[0]["generate_audio"] is False
    assert "图片1" in captured[0]["prompt"]
    assert "@Image1" not in captured[0]["prompt"]


def test_PropAssetOutput缺省importance不崩溃且废弃光照字段隐藏于Schema() -> None:
    prop = PropAssetOutput.model_validate(
        {
            "name": "破天剑",
            "description": "三尺青锋长剑",
            "prompt": "古朴青锋长剑，剑柄缠青色丝绳",
            "negative_prompt": "人物，手部，文字，水印",
            "consistency_keywords": ["青锋剑身", "青色剑穗"],
            "composition": "四十五度主视图居中",
        }
    )
    assert prop.importance == "core"

    schema_json = json.loads(schema_instructions(AssetExtractionOutput))
    defs = schema_json.get("$defs") or {}
    char_props = defs["CharacterAssetOutput"]["properties"]
    scene_props = defs["SceneAssetOutput"]["properties"]
    assert "lighting" not in char_props
    assert "atmosphere" not in char_props
    for deprecated_field in (
        "color_quality",
        "main_light",
        "fill_light",
        "atmosphere",
        "lighting",
        "color_mood",
    ):
        assert deprecated_field not in scene_props


def test_设定图与关键帧提示词净化_去资料卡去平面图去元规则且正负分离() -> None:
    char_prompt = compile_asset_prompt(
        style_prompt="半写实高清4K电影质感国漫风",
        aspect_ratio="16:9",
        asset_type="character",
        asset_name="林风",
        profile={"gender": "男", "hair": "黑色长发束起", "costume": "青色交领长袍"},
        prompt="青云门青年弟子，自然垂手站立",
        negative_prompt="现代服装，武器",
        consistency_keywords=["黑色长发", "青色交领长袍"],
        composition="居中全身",
    )
    assert "人物资料卡" not in char_prompt
    assert "只陈述光源方向与时间等事实" not in char_prompt
    assert "不颜艺化" not in char_prompt
    assert "negative prompt:" not in char_prompt

    scene_prompt = compile_asset_prompt(
        style_prompt="半写实高清4K电影质感国漫风",
        aspect_ratio="16:9",
        asset_type="scene",
        asset_name="青云山巅",
        profile={"architecture": "青灰石台与古松", "time_of_day": "黄昏"},
        prompt="山巅空旷石台，无人空镜",
        negative_prompt="",
        consistency_keywords=["青灰石台", "古松"],
        composition="宽幅全景",
    )
    assert "场景资料卡" not in scene_prompt
    assert "俯视平面布局图" not in scene_prompt
    assert "不得成为画面内容" not in scene_prompt
    assert "negative prompt:" not in scene_prompt

    prop_prompt = compile_asset_prompt(
        style_prompt="半写实高清4K电影质感国漫风",
        aspect_ratio="16:9",
        asset_type="prop",
        asset_name="月白玉佩",
        profile={"material": "羊脂白玉", "color": "月白"},
        prompt="圆形镂空玉佩，系青色流苏",
        negative_prompt="",
        consistency_keywords=["月白玉佩"],
        composition="居中主图",
    )
    assert "物品资料卡" not in prop_prompt
    assert "材质降维" not in prop_prompt
    assert "手部或参照物" not in prop_prompt
    assert "negative prompt:" not in prop_prompt

    # 负向提示词通道独立包含完整防污词
    char_neg = resolve_asset_negative_prompt("character", "武器")
    assert "环境背景" in char_neg
    assert "除指定人物资料卡外的其他文字" not in char_neg
    assert "文字" in char_neg

    # 关键帧去除写死禁颜艺、去除内联 negative prompt、支持 16:9/9:16 构图指引
    kf_16_9 = compile_keyframe_prompt(
        style_prompt="半写实高清4K电影质感国漫风",
        aspect_ratio="16:9",
        image_prompt="林风望向远方云海。",
        anchors=[],
        shot_context={"characters": ["林风"], "scene_name": "青云山巅"},
        negative_prompt="身份漂移",
    )
    assert "negative prompt:" not in kf_16_9
    assert "不瞪大双眼" not in kf_16_9
    assert "16:9三分法" in kf_16_9

    kf_9_16 = compile_keyframe_prompt(
        style_prompt="半写实高清4K电影质感国漫风",
        aspect_ratio="9:16",
        image_prompt="林风望向远方云海。",
        anchors=[],
        shot_context={"characters": ["林风"], "scene_name": "青云山巅"},
        negative_prompt="身份漂移",
    )
    assert "画面比例：9:16。" in kf_9_16
    assert "底部预留字幕安全区" in kf_9_16


def test_有效视频时长适配Seedance与天悦且运镜库零违规词() -> None:
    assert effective_video_duration("doubao-seedance-2.0", 3.2) == 4
    assert effective_video_duration("doubao-seedance-2.0", 5.6) == 6
    assert effective_video_duration("doubao-seedance-2.0", 18.0) == 15
    assert effective_video_duration("custom", 6.0, provider_params={"protocol": "tianyue"}) == 15

    # 运镜词库所有预设都必须通过自然语言风格校验（不含度数与「匀速」）
    for entry in ALL_CAMERA_PRESETS:
        assert not validate_natural_style(entry.template_core), entry.name
        assert not validate_natural_style(entry.template_jimeng), entry.name


def test_音频工作台补全分镜旁白与TTS语速情绪参数透传(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from media_test_helpers import _shot_create

    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    chapter = media_job_services["chapter"]
    ShotService(database, jobs).create(
        chapter["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="苏月独自站在松下。",
            dialogue=[{"speaker": "苏月", "text": "师兄保重。"}],
            narration="夜色渐深，云海已吞没最后一道青影。",
        ).model_dump(),
    )

    lines = AudioService(database, jobs).extract_dialogues_from_screenplay(chapter["id"])
    assert len(lines) == 2
    assert lines[0]["speaker"] == "苏月"
    assert lines[1]["speaker"] == "旁白"
    assert "云海已吞没" in lines[1]["text"]

    # EdgeTTS 透传 rate/pitch
    edge_calls: list[dict[str, Any]] = []

    async def fake_edge_tts(
        text: str, voice: str, output_path: Path, **kwargs: Any
    ) -> None:
        edge_calls.append({"text": text, "voice": voice, **kwargs})
        output_path.write_bytes(b"ID3-fake-mp3")

    monkeypatch.setattr(edge_tts_mod, "_generate_tts", fake_edge_tts)
    edge_provider = EdgeTTSProvider(
        ProviderConfig(id="tts-edge", kind="tts", adapter="edge_tts", base_url="")
    )
    audio_bytes = asyncio.run(
        edge_provider.synthesize(
            text="你好",
            voice_id="zh-CN-XiaoxiaoNeural",
            params={"rate": "+12%", "pitch": "+2Hz"},
        )
    )
    assert audio_bytes == b"ID3-fake-mp3"
    assert edge_calls[0]["rate"] == "+12%"
    assert edge_calls[0]["pitch"] == "+2Hz"

    # OpenAITTS 透传 instructions
    sent_payloads: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> requests.Response:
        sent_payloads.append(kwargs["json"])
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"ID3-openai"
        resp.headers["Content-Type"] = "audio/mpeg"
        return resp

    monkeypatch.setattr("app.providers.tts.openai_tts.post_with_redirect_guard", fake_post)
    openai_tts = OpenAITTSProvider(
        ProviderConfig(
            id="tts-openai",
            kind="tts",
            adapter="openai_tts",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini-tts",
        ),
        api_key="sk-test",
    )
    out = asyncio.run(
        openai_tts.synthesize(
            text="师兄保重",
            voice_id="alloy",
            params={"speed": 1.1, "instructions": "轻声克制、略带不舍"},
        )
    )
    assert out == b"ID3-openai"
    assert sent_payloads[0]["instructions"] == "轻声克制、略带不舍"


def test_keyframe_qa_强制85分门槛且低分重试不覆盖高分当前版本(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from media_test_helpers import _PNG, _shot_create

    monkeypatch.setattr(
        MediaService,
        "_text_provider_supports_vision",
        staticmethod(lambda _config: True),
    )
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media = media_job_services["media"]
    repository = media_job_services["repository"]
    shot_record = ShotService(database, jobs).create(
        media_job_services["chapter"]["id"],
        _shot_create(
            scene_asset_id=media_job_services["scene"]["id"],
            action="林风站在石阶上",
            image_prompt="林风站在石阶中央。",
        ).model_dump(),
    )
    # 模拟第 1 版 82 分，第 2 版 50 分：即使第 2 版后生成，也不应把当前版本从 82 分降级到 50 分
    v1_job = media.queue_keyframe(shot_record["id"], {})
    asyncio.run(media.handle_keyframe(repository.require(v1_job["id"])))
    v1_id = media.list_keyframes(shot_record["id"])[0]["id"]

    seen_prompts: list[str] = []
    scores = iter([82, 50])

    async def fake_vision(
        self: Any,
        *,
        system_prompt: str,
        user_prompt: str,
        images: list[Any],
        schema: type[Any],
        params: dict[str, Any],
    ) -> KeyframeQaOutput:
        seen_prompts.append(user_prompt)
        score = next(scores)
        # 故意测试模型自报 passed=True 但 score=82 < 85 时，后端必须硬拦截为 False
        return KeyframeQaOutput(
            passed=True,
            score=score,
            face_drift=False,
            style_violation=False,
            issues=["细节略糊"],
        )

    monkeypatch.setattr(MockTextProvider, "generate_vision_json", fake_vision)
    qa1_res = asyncio.run(
        media.handle_keyframe_qa(
            {
                "id": "qa-1",
                "target_id": v1_id,
                "input_data": {"shot_id": shot_record["id"]},
            }
        )
    )
    assert qa1_res["qa"]["passed"] is False
    assert "图1：待检关键帧" in seen_prompts[0]

    # 执行第 2 版（score=50）并质检
    v2_job_id = qa1_res["auto_retry"]["job_id"]
    asyncio.run(media.handle_keyframe(repository.require(v2_job_id)))
    v2_id = next(
        item["id"]
        for item in media.list_keyframes(shot_record["id"])
        if item["id"] != v1_id
    )
    asyncio.run(
        media.handle_keyframe_qa(
            {
                "id": "qa-2",
                "target_id": v2_id,
                "input_data": {"shot_id": shot_record["id"]},
            }
        )
    )
    versions = {item["id"]: item for item in media.list_keyframes(shot_record["id"])}
    assert versions[v1_id]["is_current"] is True
    assert versions[v2_id]["is_current"] is False
    assert _PNG  # 保持辅助引用使用


def test_patch校验器拒绝null字段允许清空数组且图片锚点支持english映射(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    empty_patch = ShotReviewPatchItem.model_validate(
        {
            "shot_ref": "shot:3",
            "changed_fields": ["character_names", "off_screen_characters"],
            "character_names": [],
            "off_screen_characters": ["林风"],
        }
    )
    assert empty_patch.character_names == []

    with pytest.raises(Exception, match="非 null"):
        ShotReviewPatchItem.model_validate(
            {
                "shot_ref": "shot:3",
                "changed_fields": ["character_names"],
                "character_names": None,
            }
        )

    # HttpImageProvider english 锚点转换
    from media_test_helpers import _PNG

    ref_file = tmp_path / "ref.png"
    ref_file.write_bytes(_PNG)
    img_provider = HttpImageProvider(
        ProviderConfig(
            id="img-en",
            kind="image",
            adapter="http_image",
            base_url="https://api.example.com/v1",
            model="gpt-image-2",
            params={"reference_anchor_style": "english"},
        )
    )
    sent: list[dict[str, Any]] = []

    async def fake_req(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        sent.append(kwargs["json"])
        return {"data": [{"url": "https://cdn.example/out.png"}]}

    monkeypatch.setattr(img_provider, "_request_json", fake_req)
    asyncio.run(
        img_provider.submit(
            prompt="参考 @Image1 的服饰绘制林风。",
            negative_prompt="",
            reference_files=[ref_file],
            params={},
        )
    )
    assert "image 1" in sent[0]["prompt"]
    assert "@Image1" not in sent[0]["prompt"]


def test_基线video_prompt不再绕过end_state姿态质检() -> None:
    shot_obj = ShotOutput.model_validate(
        {
            "shot_no": 1,
            "scene_no": 1,
            "scene_name": "青云山巅",
            "shot_type": "中景",
            "camera_angle": "平视",
            "start_state": "林风蹲在石台边查看玉佩。",
            "action": "林风低头端详手中玉佩。",
            "end_state": "林风起身望向远方。",
            "duration_sec": 6,
            "video_prompt": "0-6秒：林风低头端详手中玉佩。",
        }
    )
    assert shot_obj.end_state_warning()


def test_asset_handle_prompt_校验画风越权并正常完成(
    media_job_services: dict[str, Any],
) -> None:
    from app.services.asset_service import AssetService

    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    project = media_job_services["project"]
    assets = AssetService(database, jobs)
    created = assets.create(
        project["id"],
        {"asset_type": "character", "name": "林风", "prompt": "黑发青袍少年"},
    )
    result = asyncio.run(
        assets.handle_prompt(
            {
                "id": "job-asset-prompt",
                "target_id": created["id"],
                "provider_id": None,
                "input_json": "{}",
            }
        )
    )
    assert result["asset_id"] == created["id"]
    assert result["prompt"]["prompt"]
