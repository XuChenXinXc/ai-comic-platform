"""阶段二审校修复回归测试（2A 提示词/运镜/签名与编排链路；2B 兼容/性能/并发与契约）。"""

from __future__ import annotations

import asyncio
import io
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from media_test_helpers import _PNG, _shot_create
from PIL import Image
from pydantic import BaseModel, ValidationError
from sqlalchemy import event, update

from app.api import schemas
from app.api import settings as settings_api
from app.config import get_settings
from app.db import Database, utc_now
from app.dynamic_pipeline.visual_anchor import compile_visual_bible
from app.main import app, reset_ffmpeg_health_cache
from app.models.tables import (
    api_provider,
    asset_image,
    shot,
    shot_subtitle,
    video_version,
)
from app.providers.base import ProviderError, compress_reference_image
from app.providers.image.http_image import HttpImageProvider
from app.providers.text import openai_compatible as text_adapter
from app.providers.text.openai_compatible import OpenAICompatibleTextProvider
from app.providers.tts.http_tts import HttpTTSProvider
from app.providers.tts.openai_tts import OpenAITTSProvider
from app.providers.video.http_video import HttpVideoProvider
from app.schemas import (
    ProviderConfig,
    ShotDirectorPlanOutput,
    ShotQualityFixOutput,
    ShotVideoPromptOutput,
)
from app.services.asset_service import AssetService
from app.services.camera_library import (
    POLICY_CONSERVATIVE,
    camera_decision_diagnostics,
    find_preset,
    is_static_camera,
)
from app.services.chapter_service import ChapterService
from app.services.media_service import MediaService
from app.services.natural_video_prompt import render_natural_video_prompt
from app.services.project_service import ProjectService
from app.services.prompt_service import resolve_asset_negative_prompt, shot_template_context
from app.services.shot_service import ShotService
from app.services.subtitle_service import SubtitleService


def test_natural_video_prompt_invalid_dialogue_entries_avoids_contradiction() -> None:
    """对白数组全为缺键无效条目时，不应同时输出闭口句与口型句。"""
    prompt = render_natural_video_prompt(
        style_prompt="2D国风漫剧",
        aspect_ratio="16:9",
        duration_sec=6,
        action_flow="角色站在庭院中。",
        shot_context={"opening_frame": "站在庭院中", "characters": ["角色A", "角色B"]},
        dialogue_entries=[{"speaker": "", "text": "缺少说话人"}],
    )
    assert "本镜没有画内对白，人物全程不开口" in prompt
    assert "说话人嘴部只做轻微启合" not in prompt
    assert "说话人开口时" not in prompt


def test_camera_library_longest_preset_match_and_dynamic_16_not_static() -> None:
    """包含匹配应优先最长预设名；dynamic-16（定点跟镜）不应误判为定镜。"""
    matched = find_preset("高空定点跟镜")
    assert matched is not None
    assert matched.name == "定点跟镜"
    assert matched.id == "dynamic-16"
    assert matched.is_static is False
    assert "固定" not in matched.template_core
    assert "固定" not in matched.template_jimeng
    assert not is_static_camera("定点跟镜")

    issues = camera_decision_diagnostics(
        {"camera_move": "定点跟镜", "action": "角色站在原地看着前方"},
        camera_motivation="",
        policy=POLICY_CONSERVATIVE,
    )
    assert [issue.code for issue in issues] == ["camera_unmotivated"]


def test_shot_template_context_and_pbr_negative_prompt_sync() -> None:
    """shot_template_context 从 scene_info 提取光线；PBR 启用时剔除 3D/PBR 负向词。"""
    ctx = shot_template_context(
        {"action": "推门进入"},
        {},
        scene_info="建筑风格现代；光线时段夜晚、微雨、右侧来光",
    )
    assert ctx["lighting"] == "夜晚、微雨、右侧来光"

    spec = compile_visual_bible("半写实概念原画", {"material": {"pbr": True}})
    neg = resolve_asset_negative_prompt("character", "", spec)
    assert "写实PBR" not in neg
    assert "3D建模渲染" not in neg


def test_shot_service_corrupt_director_plan_and_no_stale_provider_cache(
    media_job_services: dict[str, Any],
) -> None:
    """损坏的 director_plan_json 不应令列表/详情 500；修改视频 Provider 后立即可见。"""
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    project = media_job_services["project"]
    chapter = media_job_services["chapter"]
    scene = media_job_services["scene"]
    shots = ShotService(database, jobs)

    shot_rec = shots.create(
        chapter["id"],
        _shot_create(scene_asset_id=scene["id"], duration_sec=5, action="主角推门。").model_dump(),
    )
    with database.engine.begin() as connection:
        connection.execute(
            update(shot).where(shot.c.id == shot_rec["id"]).values(director_plan_json="[]")
        )
    listed = shots.list(chapter["id"])
    assert len(listed) == 1
    assert listed[0]["director_plan"] == {}
    assert shots.get(shot_rec["id"])["director_plan"] == {}

    with database.engine.begin() as connection:
        connection.execute(
            update(shot)
            .where(shot.c.id == shot_rec["id"])
            .values(director_plan_json='{"timeline": [{"start": 5, "end": 1, "action": "坏"}]}')
        )
    assert len(shots.list(chapter["id"])) == 1
    assert shots.get(shot_rec["id"])["id"] == shot_rec["id"]

    # 修改项目默认视频 Provider 型号后，同一 ShotService 实例不应命中过期永久缓存。
    current_project = ProjectService(database).get(project["id"])
    assert shots._preview_video_duration(current_project, 5) == 5
    with database.engine.begin() as connection:
        connection.execute(
            update(api_provider)
            .where(api_provider.c.id == current_project["default_video_provider_id"])
            .values(model="grok-imagine-1.5-video-apimart")
        )
    assert shots._preview_video_duration(current_project, 5) == 6


def test_shot_director_video_cleanup_quality_fix_and_image_refine(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导演计划注入 scene_info 并清旧 override；source 模式清旧导演计划与质量修复。"""
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    chapter = media_job_services["chapter"]
    scene = media_job_services["scene"]
    shots = ShotService(database, jobs)

    with database.engine.begin() as connection:
        from app.models.tables import asset

        connection.execute(
            update(asset)
            .where(asset.c.id == scene["id"])
            .values(profile_json='{"architecture": "江南木阁", "time_of_day": "清晨"}')
        )
    shot_rec = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=5,
            action="主角停步抬头。",
            start_state="站在廊下",
            end_state="站起身",
            narration="清晨的风吹过檐角。",
            video_prompt_override="旧手工视频提示词",
        ).model_dump(),
    )

    captured_prompts: list[str] = []

    class TextProvider:
        async def generate_json(self, **values: Any) -> Any:
            schema = values["schema"]
            captured_prompts.append(values["user_prompt"])
            if schema is ShotDirectorPlanOutput:
                return ShotDirectorPlanOutput.model_validate(
                    {
                        "shotPurpose": "交代环境",
                        "audienceFocus": {"first": "主角"},
                        "composition": "centered",
                        "timeline": [{"start": 0, "end": 5, "action": "站立抬头"}],
                    }
                )
            if schema is ShotVideoPromptOutput:
                return ShotVideoPromptOutput.model_validate(
                    {"prompt": "0-5秒：主角停在廊下抬头看雨。", "negative_prompt": "文字"}
                )
            if schema is ShotQualityFixOutput:
                return ShotQualityFixOutput.model_validate(
                    {
                        "duration_sec": 6,
                        "video_prompt": "0-4秒：主角站立；4-6秒：缓缓抬头站起身。",
                        "changed_fields": ["duration_sec", "video_prompt"],
                        "reason": "补齐站起调度",
                    }
                )
            raise AssertionError(f"未预期 schema: {schema}")

    monkeypatch.setattr(
        shots.providers,
        "resolve",
        lambda **_kw: (TextProvider(), {"id": "mock-text", "params": {}}),
    )
    dir_job = jobs.repository.require(shots.queue_director_plan(shot_rec["id"], {})["id"])
    asyncio.run(shots.handle_director_plan(dir_job))
    assert any("江南木阁" in text for text in captured_prompts)
    after_dir = shots.get(shot_rec["id"])
    assert after_dir["director_plan"]
    assert after_dir["video_prompt_override"] == ""

    src_job = jobs.repository.require(
        shots.queue_prompt(shot_rec["id"], "video", {"mode": "source"})["id"]
    )
    asyncio.run(shots.handle_video_prompt(src_job))
    after_src = shots.get(shot_rec["id"])
    assert after_src["director_plan"] == {}

    fix_job = jobs.repository.require(
        shots.queue_quality_fix(media_job_services["project"]["id"], {"ids": [shot_rec["id"]]})[
            "id"
        ]
    )
    fix_res = asyncio.run(shots.handle_quality_fix(fix_job))
    assert fix_res["fixed"] == 1
    assert any("清晨的风吹过檐角。" in text for text in captured_prompts)

    # 图片精修丢失【参考】或 negative prompt 行必须被拦截。
    orig = "【参考】\n@Image1：角色A。\n【成图限制】\n单帧。\nnegative prompt: 文字"
    bad_img = "【成图限制】\n单帧。"
    img_issues = ShotService._refine_block_issues(
        [{"shot_no": 1, "final_image_prompt": orig}], [bad_img], "final_image_prompt", "image"
    )
    assert 0 in img_issues
    assert any("【参考】" in msg for msg in img_issues[0])
    assert any("negative prompt" in msg for msg in img_issues[0])


def test_media_pipeline_dependency_same_scene_lighting_and_signatures(
    media_job_services: dict[str, Any],
) -> None:
    """全链编排导演依赖 video_prompt；same_scene_cut 校验前镜光照；单图/自由模式签名一致。"""
    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media: MediaService = media_job_services["media"]
    repository = media_job_services["repository"]
    project = media_job_services["project"]
    chapter = media_job_services["chapter"]
    scene = media_job_services["scene"]
    shots = ShotService(database, jobs)

    shot1 = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=5,
            action="主角推门。",
            image_prompt="站在门前",
            video_prompt="",
        ).model_dump(),
    )
    pipeline_job = jobs.create(
        project_id=project["id"],
        chapter_id=chapter["id"],
        job_type="run_shot_pipeline",
        target_type="chapter",
        target_id=chapter["id"],
        input_data={"chapter_id": chapter["id"], "params": {}},
    )
    step1 = asyncio.run(media.handle_shot_pipeline(repository.require(pipeline_job["id"])))
    vp_job = next(
        repository.require(jid)
        for jid in step1["prompt_jobs"]
        if repository.require(jid)["job_type"] == "generate_shot_video_prompt"
    )
    dp_job = next(
        repository.require(jid)
        for jid in step1["prompt_jobs"]
        if repository.require(jid)["job_type"] == "generate_shot_director_plan"
    )
    assert dp_job["depends_on"] == [vp_job["id"]]

    # same_scene_cut 获取前镜 visualTone 触发时段跳变警告；单图模式 continuous 不误判 stale。
    shots.update(
        shot1["id"],
        {
            "director_plan": {
                "shotPurpose": "交代",
                "audienceFocus": {"first": "主角"},
                "composition": "centered",
                "visualTone": ["清晨暖光"],
                "timeline": [{"start": 0, "end": 5, "action": "推门"}],
            }
        },
    )
    shot2 = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=5,
            transition_from_prev="same_scene_cut",
            action="切换反打近景。",
            image_prompt="近景特写",
        ).model_dump(),
    )
    shots.update(
        shot2["id"],
        {
            "director_plan": {
                "shotPurpose": "反打",
                "audienceFocus": {"first": "主角"},
                "composition": "left-weighted",
                "visualTone": ["夜晚冷光"],
                "timeline": [{"start": 0, "end": 5, "action": "点头"}],
            }
        },
    )
    media.upload_keyframe(shot1["id"], "k1.png", "image/png", _PNG)
    media.upload_keyframe(shot2["id"], "k2.png", "image/png", _PNG)
    queued_cut = media.queue_video(shot2["id"], {})
    assert any(
        issue["code"] == "lighting_shift_between_shots"
        for issue in queued_cut.get("consistency_issues", [])
    )

    shot3 = shots.create(
        chapter["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=5,
            transition_from_prev="continuous",
            action="继续向前走。",
            image_prompt="走路中",
            video_prompt="主角继续向前走。",
        ).model_dump(),
    )
    media.upload_keyframe(shot3["id"], "k3.png", "image/png", _PNG)
    with database.engine.begin() as connection:
        connection.execute(
            update(video_version)
            .where(video_version.c.id == queued_cut["target_id"])
            .values(
                status="completed",
                is_current=True,
                file_path="videos/v2.mp4",
                end_frame_path="videos/end2.png",
            )
        )
    media.queue_video(shot3["id"], {})
    assert media.list_videos(shot3["id"])[0]["is_stale"] is False

    # 自由创作项目修改统一画风后，已有素材图不应因 style_prompt 变化误判 stale。
    free_proj = ProjectService(database).create(
        {"name": "自由制作签名", "is_free_create": True, "style_prompt": "画风甲"}
    )
    ChapterService(database).create(free_proj["id"], {"title": "默认"})
    free_asset = AssetService(database, jobs).create(
        free_proj["id"], {"asset_type": "scene", "name": "场景1", "prompt": "海边木屋"}
    )
    img = media.upload_asset_image(free_asset["id"], "free.png", "image/png", _PNG)
    with database.engine.begin() as connection:
        connection.execute(
            update(asset_image)
            .where(asset_image.c.id == img["id"])
            .values(
                input_signature=MediaService._effective_asset_signature(
                    AssetService(database, jobs).get(free_asset["id"]),
                    ProjectService(database).get(free_proj["id"]),
                )
            )
        )
    ProjectService(database).update(free_proj["id"], {"style_prompt": "画风乙"})
    assert (
        MediaService._effective_asset_signature(
            AssetService(database, jobs).get(free_asset["id"]),
            ProjectService(database).get(free_proj["id"]),
        )
        == MediaService._effective_asset_signature(
            AssetService(database, jobs).get(free_asset["id"]),
            free_proj,
        )
    )


def test_text_provider_reasoning_none_compat_fallbacks_sse_and_raw_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2B: 空思考强度省略、max_retries=0 兼容回退、大小写流式头与 raw_decode 裁剪。"""

    class _FlagOutput(BaseModel):
        ok: bool

    provider = OpenAICompatibleTextProvider(
        ProviderConfig(
            id="text-2b",
            kind="text",
            adapter="openai_compatible",
            base_url="https://example.invalid/v1",
            model="test-model",
            max_retries=0,
        )
    )

    payloads: list[dict[str, Any]] = []

    async def capture_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        payloads.append(kwargs["json"])
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", capture_request)
    asyncio.run(provider._complete([], _FlagOutput, {"reasoning_effort": None}))
    asyncio.run(provider._complete([], _FlagOutput, {"reasoning_effort": ""}))
    assert "reasoning_effort" not in payloads[0]
    assert "reasoning_effort" not in payloads[1]

    compat_attempts: list[dict[str, Any]] = []

    async def compat_fallback_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        body = kwargs["json"]
        compat_attempts.append(dict(body))
        if "max_tokens" in body:
            raise ProviderError("unsupported parameter: use max_completion_tokens instead")
        if "reasoning_effort" in body:
            raise ProviderError("unsupported parameter: reasoning_effort")
        if body.get("response_format", {}).get("type") == "json_object":
            raise ProviderError("json_object is not supported for this model")
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_request_json", compat_fallback_request)
    compat_res = asyncio.run(
        provider._complete(
            [],
            _FlagOutput,
            {"reasoning_effort": "high", "max_tokens": 1024},
        )
    )
    assert compat_res == '{"ok": true}'
    assert len(compat_attempts) == 4
    assert compat_attempts[0]["max_tokens"] == 1024
    assert "max_completion_tokens" in compat_attempts[1]
    assert "reasoning_effort" not in compat_attempts[2]
    assert "response_format" not in compat_attempts[3]

    async def too_many_compat_errors(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        body = kwargs["json"]
        if "max_tokens" in body:
            raise ProviderError("unsupported: use max_completion_tokens")
        if "reasoning_effort" in body:
            raise ProviderError("unsupported: reasoning_effort")
        if "thinking" in body:
            raise ProviderError("thinking parameter is not supported")
        raise ProviderError("json_object is not supported")

    monkeypatch.setattr(provider, "_request_json", too_many_compat_errors)
    with pytest.raises(ProviderError, match="json_object"):
        asyncio.run(
            provider._complete(
                [],
                _FlagOutput,
                {"max_tokens": 1024, "reasoning_effort": "high", "thinking": {"type": "enabled"}},
            )
        )

    class _FakeStreamResponse:
        status_code = 200
        headers = {"Content-Type": "TEXT/EVENT-STREAM; charset=utf-8"}

        def __init__(self, lines: list[bytes]) -> None:
            self._lines = lines

        def iter_lines(self) -> Any:
            return iter(self._lines)

        def close(self) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

    sse_lines = [
        b": heartbeat",
        b'DATA: {"choices": [{"delta": {"content": "{\\"ok\\": true}"}}]}',
        b'DATA: {"choices": [{"delta": {}, "finish_reason": "stop"}]}',
        b"DATA: [DONE]",
    ]
    monkeypatch.setattr(
        provider,
        "_request",
        lambda *_a, **_kw: _FakeStreamResponse(sse_lines),
    )
    streamed = provider._stream_response("/chat/completions", {}, {}, {})
    assert streamed["choices"][0]["message"]["content"] == '{"ok": true}'

    error_sse = [b"EVENT: error", b"DATA: Upstream non-json failure"]
    monkeypatch.setattr(
        provider,
        "_request",
        lambda *_a, **_kw: _FakeStreamResponse(error_sse),
    )
    with pytest.raises(ProviderError):
        provider._stream_response("/chat/completions", {}, {}, {})

    assert text_adapter.OpenAICompatibleTextProvider._parse_json(
        '说明前缀\n{"ok": true}\n说明后缀'
    ) == {"ok": True}
    with pytest.raises(ValueError):
        OpenAICompatibleTextProvider._parse_json('{"ok": {"nested": 1}')


def test_compress_reference_image_and_provider_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2B: 透明 PNG 白底合成、图片 None 转空串、视频轮询/音频 MIME 与 TTS 边界。"""
    from app.providers.tts import http_tts as http_tts_mod

    rgba_path = tmp_path / "transparent.png"
    Image.new("RGBA", (32, 32), (0, 0, 0, 0)).save(rgba_path, format="PNG")
    jpeg_bytes = compress_reference_image(rgba_path)
    decoded = Image.open(io.BytesIO(jpeg_bytes))
    pixel = decoded.getpixel((16, 16))
    assert isinstance(pixel, tuple) and all(channel > 240 for channel in pixel[:3])

    assert HttpImageProvider._result_values({"result": {"url": None}}, {})["result_url"] == ""

    bad_poll_video = HttpVideoProvider(
        ProviderConfig(
            id="vid-bad-poll",
            kind="video",
            adapter="http_video",
            base_url="https://example.invalid/v1",
            model="kling",
            params={"poll_path": "tasks/{task_id}/{unexpected}"},
        )
    )
    with pytest.raises(ProviderError):
        asyncio.run(bad_poll_video.poll("task-1"))

    upload_video = HttpVideoProvider(
        ProviderConfig(
            id="vid-wav",
            kind="video",
            adapter="http_video",
            base_url="https://example.invalid/v1",
            model="generic",
            params={"audio_upload_path": "files"},
        )
    )
    wav_file = tmp_path / "voice.wav"
    wav_file.write_bytes(b"RIFF1234")
    captured_files: list[Any] = []

    def fake_video_request(_method: str, _url: str, **kwargs: Any) -> SimpleNamespace:
        captured_files.append(kwargs.get("files"))
        return SimpleNamespace(json=lambda: {"url": "https://cdn.example.invalid/voice.wav"})

    monkeypatch.setattr(upload_video, "_request", fake_video_request)
    uploaded = asyncio.run(upload_video._upload_audio(wav_file, upload_video._options()))
    assert uploaded["value"] == "https://cdn.example.invalid/voice.wav"
    assert captured_files[0]["file"][2] == "audio/wav"

    captured_tts: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def fake_tts_post(url: str, **kwargs: Any) -> SimpleNamespace:
        _ = url
        captured_tts.append((dict(kwargs), dict(kwargs.get("json") or {})))
        return SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/octet-stream"},
            content=b"ID3DATA",
            text="",
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr(http_tts_mod, "post_with_redirect_guard", fake_tts_post)
    tts_provider = HttpTTSProvider(
        ProviderConfig(
            id="tts-http",
            kind="tts",
            adapter="http_tts",
            base_url="https://example.invalid/tts",
            model="generic-tts",
        ),
        api_key="test-key",
    )
    audio_bytes = asyncio.run(
        tts_provider.synthesize(
            text="你好",
            voice_id="voice-1",
            params={"verify_ssl": False, "headers": {"X-Trace": "1"}, "rate": 1.0},
        )
    )
    assert audio_bytes == b"ID3DATA"
    call_kwargs, sent_json = captured_tts[0]
    assert call_kwargs["verify"] is False
    assert "verify_ssl" not in sent_json
    assert "headers" not in sent_json

    monkeypatch.setattr(
        http_tts_mod,
        "post_with_redirect_guard",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "audio/mpeg"},
            content=b"",
            text="",
            raise_for_status=lambda: None,
        ),
    )
    with pytest.raises(ProviderError):
        asyncio.run(tts_provider.synthesize(text="你好", voice_id="voice-1", params={}))

    openai_tts = OpenAITTSProvider(
        ProviderConfig(
            id="tts-openai",
            kind="tts",
            adapter="openai_tts",
            base_url="https://example.invalid/v1",
            model="tts-1",
        ),
        api_key="test-key",
    )
    with pytest.raises(ProviderError):
        asyncio.run(
            openai_tts.synthesize(text="你好", voice_id="alloy", params={"speed": 5.0})
        )


def test_subtitle_srt_clamp_and_batch_services_no_n_plus_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2B: SRT 时间轴钳制与换行规范；Project/Asset/Shot 列表批量查询消除 N+1。"""
    from sqlalchemy import insert

    from app.services.job_service import JobService

    database = Database(f"sqlite:///{(tmp_path / 'batch-2b.db').as_posix()}")
    database.create_all()
    jobs = JobService(database)
    projects = ProjectService(database)
    chapters = ChapterService(database)
    assets = AssetService(database, jobs)
    shots = ShotService(database, jobs)
    media = MediaService(database, jobs)
    subtitles = SubtitleService(database)

    proj_list = [
        projects.create({"name": f"批量项目{idx}", "style_prompt": "国风"})
        for idx in range(5)
    ]
    main_proj = proj_list[0]
    ch1 = chapters.create(main_proj["id"], {"title": "第一章", "source_text": "正文一"})
    ch2 = chapters.create(main_proj["id"], {"title": "第二章", "source_text": "正文二"})

    scene = assets.create(
        main_proj["id"],
        {
            "asset_type": "scene",
            "name": "庭院",
            "profile": {"architecture": "木质廊檐", "time_of_day": "黄昏"},
        },
    )
    media.upload_asset_image(scene["id"], "scene.png", "image/png", _PNG)
    chars = []
    for idx in range(5):
        char_asset = assets.create(
            main_proj["id"],
            {
                "asset_type": "character",
                "name": f"角色{idx}",
                "profile": {"costume": f"服饰{idx}"},
            },
        )
        media.upload_asset_image(char_asset["id"], f"c{idx}.png", "image/png", _PNG)
        chars.append(char_asset)

    created_shots = []
    prev_kf_id: str | None = None
    for idx in range(6):
        target_chapter = ch1["id"] if idx < 3 else ch2["id"]
        created = shots.create(
            target_chapter,
            _shot_create(
                scene_asset_id=scene["id"],
                character_ids=[chars[idx % len(chars)]["id"]],
                transition_from_prev="continuous" if idx % 3 > 0 else "scene_change",
                action=f"第{idx}镜动作",
                image_prompt=f"画面{idx}",
                video_prompt=f"视频{idx}",
            ).model_dump(),
        )
        kf = media.upload_keyframe(created["id"], f"kf{idx}.png", "image/png", _PNG)
        with database.engine.begin() as connection:
            vid_id = f"vid_{idx}"
            connection.execute(
                insert(video_version).values(
                    id=vid_id,
                    shot_id=created["id"],
                    version_no=1,
                    source="uploaded",
                    model="",
                    prompt_snapshot="",
                    negative_prompt_snapshot="",
                    file_path=f"videos/v{idx}.mp4",
                    end_frame_path=f"videos/v{idx}-end.jpg",
                    requested_duration_sec=5.0,
                    actual_duration_sec=5.0,
                    status="completed",
                    is_current=True,
                    provenance_json="{}",
                    input_signature="sig",
                    created_at=utc_now(),
                )
            )
            if idx == 0:
                connection.execute(
                    insert(shot_subtitle).values(
                        id="sub-clamp-1",
                        shot_id=created["id"],
                        dialogue_line_id=None,
                        text="第一行\r\n第二行",
                        start_time=0.5,
                        end_time=1.5,
                        style_preset="default",
                        provenance_json="{}",
                        created_at=utc_now(),
                    )
                )
        if idx % 3 == 1 and prev_kf_id:
            shots.update(
                created["id"],
                {
                    "reference_bindings": [
                        {"role": "previous_keyframe", "keyframe_id": prev_kf_id}
                    ]
                },
            )
        prev_kf_id = kf["id"]
        created_shots.append(created)

    srt_normal = subtitles.export_chapter_srt(ch1["id"])
    assert "00:00:00,500 --> 00:00:01,500" in srt_normal
    assert "\r" not in srt_normal
    assert "第一行\n第二行" in srt_normal

    with monkeypatch.context() as ctx:
        ctx.setattr(
            "app.services.subtitle_service.shot_start_offsets",
            lambda _durations, _fade: [-5.0, 0.0, 5.0],
        )
        srt_clamped = subtitles.export_chapter_srt(ch1["id"])
    assert "00:00:00,000 --> 00:00:00,000" in srt_clamped

    query_count = 0

    def count_sql(*_args: Any) -> None:
        nonlocal query_count
        query_count += 1

    event.listen(database.engine, "before_cursor_execute", count_sql)
    try:
        query_count = 0
        listed_projects = projects.list()
        assert len(listed_projects) == 5
        assert query_count <= 3

        query_count = 0
        listed_assets = assets.list(main_proj["id"])
        assert len(listed_assets) == 6
        assert all(item["current_image"] is not None for item in listed_assets)
        assert query_count <= 5

        query_count = 0
        ch1_shots = shots.list(ch1["id"])
        ch1_queries = query_count
        assert len(ch1_shots) == 3
        assert ch1_queries <= 18

        query_count = 0
        all_project_shots = shots.list_project(main_proj["id"])
        project_queries = query_count
        assert len(all_project_shots) == 6
        assert project_queries <= 18
        assert abs(project_queries - ch1_queries) <= 2
    finally:
        event.remove(database.engine, "before_cursor_execute", count_sql)

    for item in ch1_shots:
        single = shots.get(item["id"])
        assert item["compiled_image_prompt"] == single["compiled_image_prompt"]
        assert item["compiled_video_prompt"] == single["compiled_video_prompt"]
        assert item["reference_bindings"] == single["reference_bindings"]


def test_media_export_zip_unique_cleanup_and_end_frame_isolation(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2B: 视频末帧按版本隔离且删旧保留共享末帧；zip 导出唯一名并由响应清理。"""
    from app.dependencies import get_media_service
    from app.services.file_service import file_service

    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    media: MediaService = media_job_services["media"]
    proj = media_job_services["project"]
    chap = media_job_services["chapter"]
    scene = media_job_services["scene"]
    shots = ShotService(database, jobs)
    monkeypatch.setattr(media, "_verify_video", lambda _path: 5.0)
    monkeypatch.setattr(media, "_extract_last_frame", lambda _src, _dst: None)

    shot1 = shots.create(
        chap["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=5,
            action="镜头一",
            image_prompt="画面一",
        ).model_dump(),
    )
    media.upload_keyframe(shot1["id"], "k1.png", "image/png", _PNG)
    v1 = media.upload_video(shot1["id"], "clip.mp4", "video/mp4", b"FAKE_MP4_1")
    v2 = media.upload_video(shot1["id"], "clip.mp4", "video/mp4", b"FAKE_MP4_2")

    shared_end = file_service.resolve_project_path(proj["id"], "shared-end.jpg")
    shared_end.parent.mkdir(parents=True, exist_ok=True)
    shared_end.write_bytes(b"ENDFRAME")
    with database.engine.begin() as connection:
        connection.execute(
            update(video_version)
            .where(video_version.c.id.in_([v1["id"], v2["id"]]))
            .values(end_frame_path="shared-end.jpg")
        )
    media.delete_version("video", v1["id"])
    assert shared_end.is_file()

    # 不同 version_id 生成互不冲突的末帧文件名
    tok1 = media._safe_storage_token(v1["id"])
    tok2 = media._safe_storage_token(v2["id"])
    assert tok1 != tok2

    z1 = media.export_current_videos(proj["id"])
    z2 = media.export_current_videos(proj["id"])
    assert z1 != z2
    assert z1.is_file() and z2.is_file()
    with zipfile.ZipFile(z2) as zf:
        assert len(zf.namelist()) == 1

    app.dependency_overrides[get_media_service] = lambda: media
    try:
        client = TestClient(app)
        resp = client.get(f"/api/projects/{proj['id']}/videos/export")
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            assert len(zf.namelist()) == 1
        remaining = list(z1.parent.glob("current-videos-*.zip"))
        assert set(remaining) == {z1, z2}
    finally:
        app.dependency_overrides.clear()


def test_health_ffmpeg_cache_media_async_and_schema_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2B: /api/health FFmpeg TTL 缓存、静态路由根目录防护、schema 边界与 settings 复用。"""
    import app.main as main_mod

    reset_ffmpeg_health_cache()
    probe_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        probe_calls.append(list(cmd))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=b"ffmpeg version 7.0\n",
            stderr=b"",
        )

    assert get_settings() is not None
    monkeypatch.setattr(main_mod.subprocess, "run", fake_run)
    client = TestClient(app)
    first = client.get("/api/health").json()
    second = client.get("/api/health").json()
    assert first["checks"]["ffmpeg"]["status"] == "healthy"
    assert second["checks"]["ffmpeg"]["status"] == "healthy"
    assert len(probe_calls) == 1

    reset_ffmpeg_health_cache()
    client.get("/api/health")
    assert len(probe_calls) == 2

    static_db = Database(f"sqlite:///{(tmp_path / 'static.db').as_posix()}")
    static_db.create_all()
    static = main_mod.ProjectMediaStaticFiles(
        directory=str(tmp_path),
        database=static_db,
    )
    assert static._resolve_request_root("missing-project", Path("frame.png")) is None

    with pytest.raises(ValidationError):
        schemas.ProviderCreate(
            kind="text",
            name="too-slow",
            adapter="openai_compatible",
            timeout_sec=1801,
        )
    with pytest.raises(ValidationError):
        schemas.ProviderCreate(
            kind="text",
            name="too-many-retries",
            adapter="openai_compatible",
            max_retries=11,
        )
    with pytest.raises(ValidationError):
        schemas.ProjectCreate(name="too-long-shot", default_duration_sec=61)
    with pytest.raises(ValidationError):
        schemas.AudioConfigUpdate(bgm_volume=1.5)

    assert (
        settings_api.ProviderAllowPrivateHostsSetting
        is schemas.ProviderAllowPrivateHostsSetting
    )


def test_stage2c_contract_video_mode_compose_allow_partial_and_line_audios(
    media_job_services: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2C: 视频提示词 mode、合成 allow_partial 与行级配音前后端契约联动。"""
    from app.dependencies import get_audio_service
    from app.services.audio_service import AudioService

    database = media_job_services["database"]
    jobs = media_job_services["jobs"]
    proj = media_job_services["project"]
    chap = media_job_services["chapter"]
    scene = media_job_services["scene"]
    shots = ShotService(database, jobs)
    audio_svc = AudioService(database, jobs)

    req_opt = schemas.ShotVideoPromptGenerateRequest(mode="optimize")
    req_src = schemas.ShotVideoPromptGenerateRequest(mode="source")
    assert req_opt.mode == "optimize" and req_src.mode == "source"
    with pytest.raises(ValidationError):
        schemas.ShotVideoPromptGenerateRequest(mode="other")  # type: ignore[arg-type]

    compose_req = schemas.ChapterComposeRequest(allow_partial=True, crossfade=True)
    assert compose_req.model_dump()["allow_partial"] is True

    shot_rec = shots.create(
        chap["id"],
        _shot_create(
            scene_asset_id=scene["id"],
            duration_sec=6,
            dialogue=[
                {"speaker": "甲", "text": "第一句"},
                {"speaker": "乙", "text": "第二句"},
            ],
            action="两人对话",
            image_prompt="双人镜头",
        ).model_dump(),
    )
    batch_res = shots.queue_prompt_batch(
        chap["id"],
        {"ids": [shot_rec["id"]], "prompt_types": ["video"], "mode": "source"},
    )
    job_detail = media_job_services["repository"].require(batch_res["jobs"][0]["id"])
    assert job_detail["input_data"]["mode"] == "source"

    async def fake_edge(_text: str, _voice: str) -> bytes:
        return b"FAKE_MP3"

    async def fake_duration(_p: Any) -> float:
        return 1.8

    monkeypatch.setattr(audio_svc, "_generate_with_edge_tts", fake_edge)
    monkeypatch.setattr(audio_svc, "_get_audio_duration", fake_duration)
    app.dependency_overrides[get_audio_service] = lambda: audio_svc
    try:
        client = TestClient(app)
        r1 = client.post(
            f"/api/audio/shots/{shot_rec['id']}/audio",
            json={
                "dialogue_text": "第一句",
                "voice_id": "edge-tts:zh-CN-XiaoxiaoNeural",
                "dialogue_line_id": f"{shot_rec['id']}:line:0",
                "speaker_name": "甲",
                "line_order": 0,
            },
        )
        r2 = client.post(
            f"/api/audio/shots/{shot_rec['id']}/audio",
            json={
                "dialogue_text": "第二句",
                "voice_id": "edge-tts:zh-CN-YunxiNeural",
                "dialogue_line_id": f"{shot_rec['id']}:line:1",
                "speaker_name": "乙",
                "line_order": 1,
            },
        )
        assert r1.status_code == 200 and r2.status_code == 200
        chapter_audios = client.get(f"/api/audio/chapters/{chap['id']}/audios").json()
        assert len(chapter_audios) == 1
        assert chapter_audios[0]["audio"] is None
        line_ids = [item["dialogue_line_id"] for item in chapter_audios[0]["line_audios"]]
        assert line_ids == [f"{shot_rec['id']}:line:0", f"{shot_rec['id']}:line:1"]
        assert proj["id"] == shot_rec["project_id"]
    finally:
        app.dependency_overrides.clear()
