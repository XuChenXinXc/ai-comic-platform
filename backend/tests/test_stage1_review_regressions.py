"""Stage 1 审校问题回归测试集（1B 音频/字幕/合成 + 1C 视觉/管线/剪辑）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.api import composition as composition_api
from app.db import Database
from app.dependencies import get_subtitle_service
from app.models.tables import screenplay
from app.services.audio_service import AudioService
from app.services.chapter_service import ChapterService
from app.services.composition_service import CompositionService
from app.services.file_service import FileService
from app.services.project_service import ProjectService
from app.services.shot_service import ShotService
from app.services.subtitle_service import SubtitleService
from app.services.utils import json_dumps, utc_now


def _setup_project_chapter_shot(
    tmp_path: Path,
) -> tuple[Database, dict[str, Any], dict[str, Any], dict[str, Any]]:
    database = Database(f"sqlite:///{(tmp_path / 'stage1.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    files = FileService(tmp_path / "files")
    project = ProjectService(database, files).create({"name": "Stage1回归测试"})
    chapter = ChapterService(database, files).create(
        project["id"], {"title": "第一章", "source_text": "角色对话与动作。"}
    )
    shot = ShotService(database).create(
        chapter["id"],
        {
            "shot_no": 1,
            "shot_order": 1,
            "duration_sec": 10.0,
            "action": "主角抬头说话。",
            "start_state": "主角站在门前。",
            "end_state": "主角说完抬头。",
            "dialogue": [
                {"speaker": "甲", "text": "第一句台词。"},
                {"speaker": "乙", "text": "第二句回应。"},
            ],
            "image_prompt": "主角站在门前中景。",
            "video_prompt": "主角开口说第一句台词。",
        },
    )
    return database, project, chapter, shot


def test_save_subtitles_route_accepts_subtitle_item_models(tmp_path: Path) -> None:
    """POST /api/composition/shots/{shot_id}/subtitles 接收 SubtitleItem 并正常落库。"""
    database, _project, _chapter, shot = _setup_project_chapter_shot(tmp_path)
    app = FastAPI()
    app.include_router(composition_api.router, prefix="/api")
    app.dependency_overrides[get_subtitle_service] = lambda: SubtitleService(database)

    with TestClient(app) as client:
        response = client.post(
            f"/api/composition/shots/{shot['id']}/subtitles",
            json={
                "subtitles": [
                    {"start_time": 0.0, "end_time": 2.4, "text": "第一句台词。"},
                    {"start_time": 2.5, "end_time": 4.8, "text": "第二句回应。"},
                ]
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 2
    assert body[0]["text"] == "第一句台词。"
    assert body[1]["text"] == "第二句回应。"
    database.dispose()


def test_extract_dialogues_from_screenplay_supports_real_scenes_and_shots(tmp_path: Path) -> None:
    """extract_dialogues_from_screenplay 兼容真实 ScreenplayScene.dialogue 与已提取分镜对白。"""
    database = Database(f"sqlite:///{(tmp_path / 'dialogue.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    files = FileService(tmp_path / "files")
    project = ProjectService(database, files).create({"name": "剧本对白提取"})
    chapter = ChapterService(database, files).create(
        project["id"], {"title": "第一章", "source_text": "两人对话。"}
    )
    with database.engine.begin() as connection:
        connection.execute(
            insert(screenplay).values(
                chapter_id=chapter["id"],
                content_json=json_dumps(
                    {
                        "chapter_no": 1,
                        "title": "第一章",
                        "scenes": [
                            {
                                "scene_no": 1,
                                "scene_name": "客厅",
                                "dialogue": [
                                    {"speaker": "苏棠", "text": "今天几点开会？"},
                                    {"speaker": "林深", "text": "下午三点。"},
                                ],
                            }
                        ],
                    }
                ),
                status="confirmed",
                source_signature="sig-src",
                own_signature="sig-own",
                updated_at=utc_now(),
            )
        )

    audio = AudioService(database)
    from_screenplay = audio.extract_dialogues_from_screenplay(chapter["id"])
    assert len(from_screenplay) == 2
    assert from_screenplay[0]["speaker"] == "苏棠"
    assert from_screenplay[0]["text"] == "今天几点开会？"
    assert from_screenplay[1]["dialogue_line_id"] == "scene-1:line:1"

    # 有已提取分镜对白时优先返回带 shot_id 的分镜行级记录
    created_shot = ShotService(database).create(
        chapter["id"],
        {
            "shot_no": 1,
            "shot_order": 1,
            "duration_sec": 5.0,
            "action": "苏棠转头看林深。",
            "dialogue": [{"speaker": "苏棠", "text": "改自镜头对白。"}],
        },
    )
    from_shots = audio.extract_dialogues_from_screenplay(chapter["id"])
    assert len(from_shots) == 1
    assert from_shots[0]["shot_id"] == created_shot["id"]
    assert from_shots[0]["text"] == "改自镜头对白。"
    database.dispose()


def test_generate_shot_audio_multiline_increments_version_and_accepts_key_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同镜多条对白生成配音版本号递增，且 api_key_configured=True 即可放行外部 TTS。"""
    import app.services.audio_service as audio_mod
    from app.models.tables import api_provider

    database, _project, _chapter, shot = _setup_project_chapter_shot(tmp_path)
    with database.engine.begin() as conn:
        now = utc_now()
        conn.execute(
            insert(api_provider).values(
                id="tts-openai",
                kind="tts",
                name="OpenAI TTS",
                adapter="openai_tts",
                base_url="https://api.example.com/v1",
                api_key_env="TTS_API_KEY",
                api_key_ciphertext="cipher-test",
                model="gpt-4o-mini-tts",
                params_json="{}",
                timeout_sec=30,
                max_retries=1,
                enabled=True,
                is_default=False,
                last_test_ok=None,
                last_test_message="",
                created_at=now,
                updated_at=now,
            )
        )
    test_files = FileService(tmp_path / "files")
    monkeypatch.setattr(audio_mod, "file_service", test_files)

    service = AudioService(database)

    class DummyTTS:
        async def synthesize(self, *, text: str, voice_id: str, params: dict[str, Any]) -> bytes:
            return b"FAKE-MP3-" + text.encode("utf-8")

    monkeypatch.setattr(
        service.providers,
        "resolve_tts_provider",
        lambda _pid: (
            DummyTTS(),
            {
                "id": "tts-openai",
                "adapter": "openai_tts",
                "model": "gpt-4o-mini-tts",
                "params": {},
                "api_key_configured": True,
            },
        ),
    )

    async def fake_duration(_path: Path) -> float:
        return 1.8

    monkeypatch.setattr(service, "_get_audio_duration", fake_duration)

    first = asyncio.run(
        service.generate_shot_audio(
            shot["id"],
            "第一句台词。",
            "alloy",
            tts_provider_id="tts-openai",
            dialogue_line_id=f"{shot['id']}:line:0",
            speaker_name="甲",
            line_order=0,
        )
    )
    second = asyncio.run(
        service.generate_shot_audio(
            shot["id"],
            "第二句回应。",
            "nova",
            tts_provider_id="tts-openai",
            dialogue_line_id=f"{shot['id']}:line:1",
            speaker_name="乙",
            line_order=1,
        )
    )
    assert first["version_no"] == 1
    assert second["version_no"] == 2
    assert second["dialogue_line_id"] == f"{shot['id']}:line:1"
    database.dispose()


def test_finalize_output_1080p_scales_non_1080p_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1080p 输出遇到非 1920x1080 输入时必须触发缩放，而非直接 stream copy。"""
    database = Database(f"sqlite:///{(tmp_path / 'comp.db').as_posix()}")
    database.create_all()
    comp = CompositionService(database)

    input_path = tmp_path / "in.mp4"
    input_path.write_bytes(b"raw")
    output_path = tmp_path / "out.mp4"
    captured: list[list[str]] = []

    monkeypatch.setattr(
        comp,
        "_get_video_stream_info",
        lambda _p: {"width": 1280, "height": 720, "fps": 24.0, "duration": 2.0},
    )

    def fake_run(cmd: list[str], *, timeout: int, label: str) -> None:
        del timeout, label
        captured.append(cmd)
        Path(cmd[-1]).write_bytes(b"scaled-mp4")

    monkeypatch.setattr(comp, "_run_ffmpeg_cmd", fake_run)
    comp._finalize_output(input_path, output_path, "1080p")

    assert len(captured) == 1
    cmd_text = " ".join(captured[0])
    assert "scale=1920:1080" in cmd_text
    assert output_path.read_bytes() == b"scaled-mp4"
    database.dispose()


def test_derive_style_cinematic_two_d_and_negation_not_hijacked_to_3d() -> None:
    """电影级二维/水墨与显式「非3D」不被误判为三维写实，显式 texture 不被覆盖。"""
    from app.dynamic_pipeline.visual_anchor import build_visual_style_spec

    two_d = build_visual_style_spec(style_prompt="电影级二维国漫")
    assert "PBR" in two_d.forbidden_styles
    assert "三维模型轮廓" not in two_d.line.type

    negated = build_visual_style_spec(style_prompt="非3D、非真人、电影级水墨")
    assert "水墨" in negated.line.type or "笔" in negated.line.type
    assert "PBR" in negated.forbidden_styles

    custom_tex = build_visual_style_spec(
        style_prompt="水墨国漫",
        overrides={"texture": "粗宣纸颗粒"},
    )
    assert custom_tex.texture == "粗宣纸颗粒"


def test_visual_bible_payload_persists_only_explicit_keys_and_fingerprint() -> None:
    """_visual_bible_payload 仅落盘显式字段并保留 render_fingerprint。"""
    import json

    from app.api.projects import _visual_bible_payload

    res = _visual_bible_payload(
        {
            "visual_bible": {
                "line": {"type": "粗笔焦墨"},
                "render_fingerprint": "定制二维手感",
            }
        }
    )
    stored = json.loads(res["visual_bible_json"])
    assert set(stored.keys()) == {"line", "render_fingerprint"}
    assert stored["line"]["type"] == "粗笔焦墨"
    assert stored["render_fingerprint"] == "定制二维手感"


def test_visual_validator_boundaries_negation_and_glow() -> None:
    """校验拉丁紧邻中文边界、bloom、forbidden_styles 不豁免、否定词精确边界与辉光联动。"""
    from app.dynamic_pipeline.visual_anchor import build_visual_style_spec
    from app.dynamic_pipeline.visual_validator import validate_visual_prompt

    two_d_style = build_visual_style_spec(style_prompt="二维国漫")
    # ASCII 紧邻中文必须检出；bloom 走 glow 警告
    diags = validate_visual_prompt("3D模型与PBR材质呈现明亮bloom效果", style=two_d_style)
    codes = {d["code"] for d in diags}
    assert "visual_conflict_forbidden_term" in codes
    assert "visual_conflict_glow" in codes

    # forbidden_styles 中的 3D/PBR 不能反向豁免下游正文
    custom_style = build_visual_style_spec(
        style_prompt="二维平涂",
        overrides={"forbidden_styles": ["3D", "PBR"], "lighting": {"cinematic_glow": False}},
    )
    forbidden_diags = validate_visual_prompt("PBR材质，轻微光晕", style=custom_style)
    forbidden_codes = {d["code"] for d in forbidden_diags}
    assert "visual_conflict_forbidden_term" in forbidden_codes
    assert "visual_conflict_glow" in forbidden_codes

    # 「紫禁城」「不同」「无缝」「非常」不误判为否定词；「禁止出现。」不误截断正文
    false_neg_diags = validate_visual_prompt(
        "紫禁城PBR材质，不同镜头展现浅景深，无缝3D建模渲染，非常photorealistic质感。"
        "\n禁止出现杂乱人群。",
        style=two_d_style,
    )
    assert any(d["code"] == "visual_conflict_forbidden_term" for d in false_neg_diags)
    terms = false_neg_diags[0]["details"]["terms"]
    assert "PBR" in terms
    assert "浅景深" in terms
    assert "3D建模渲染" in terms
    assert "photorealistic" in terms

    # 3D 画风 render_fingerprint 中的「不是二维手绘动漫」不触发「二维+浅景深」语义伪冲突
    three_d_style = build_visual_style_spec(style_prompt="国漫3D写实")
    three_d_diags = validate_visual_prompt("人物中景带真实空间体积感与浅景深", style=three_d_style)
    assert not any(d["code"] == "visual_conflict_semantic" for d in three_d_diags)


def test_shot_visibility_fixes_and_alias_reconcile() -> None:
    """盯屏幕者、非远程动作动词与照片+短信顺序准确识别，且别名去重不重复入列。"""
    from app.services.shot_visibility import is_visible_mention, reconcile_visible_characters

    visible_cases = [
        ("盯着手机屏幕的林深皱起眉头", "林深"),
        ("林深发出一声冷笑", "林深"),
        ("林深要求众人退下", "林深"),
        ("林深指示手下行动", "林深"),
        ("苏棠回复了一句没关系", "苏棠"),
    ]
    for text, label in visible_cases:
        idx = text.index(label)
        assert is_visible_mention(text, idx, idx + len(label), character=True) is True, text

    hidden_text = "桌上照片旁张三发来一条群聊消息"
    z_idx = hidden_text.index("张三")
    assert is_visible_mention(hidden_text, z_idx, z_idx + 2, character=True) is False

    shot_dedup: dict[str, Any] = {
        "character_names": ["小林", "林深"],
        "action": "林深站在门口说话。",
        "dialogue": [],
        "positions": [],
        "expressions": [],
        "missing_assets": [],
    }
    reconcile_visible_characters(shot_dedup, aliases={"林深": {"林深", "小林"}})
    assert shot_dedup["character_names"] == ["林深"]

    shot_offscreen: dict[str, Any] = {
        "character_names": ["小林", "林深"],
        "action": "主角看着手机，听见画外音。",
        "dialogue": [{"speaker": "小林", "text": "喂"}],
        "positions": [],
        "expressions": [],
        "missing_assets": [],
    }
    removed = reconcile_visible_characters(shot_offscreen, aliases={"林深": {"林深", "小林"}})
    assert "林深" in removed and "小林" in removed
    assert shot_offscreen["character_names"] == []


def test_media_qa_isolation_prompt_scope_and_pipeline_wait(tmp_path: Path) -> None:
    """QA 任务隔离生图参数、按提示词隔离重试计数，且视频步骤等待活跃 QA。"""
    from app.jobs.repository import JobRepository
    from app.models.tables import api_provider, keyframe_version
    from app.services.job_service import JobService
    from app.services.media_service import MediaService

    database, project, chapter, shot = _setup_project_chapter_shot(tmp_path)
    with database.engine.begin() as conn:
        from sqlalchemy import update

        conn.execute(
            update(api_provider)
            .where(api_provider.c.id == project["default_text_provider_id"])
            .values(params_json=json_dumps({"supports_vision": True}))
        )
        conn.execute(
            insert(keyframe_version).values(
                id="kf-v1",
                shot_id=shot["id"],
                file_path="kf1.png",
                version_no=1,
                provider_id=project["default_image_provider_id"],
                prompt_snapshot="prompt-v1",
                input_signature="sig-1",
                reference_bindings_json="[]",
                provenance_json=json_dumps({"keyframe_qa": {"passed": False}}),
                status="completed",
                is_current=True,
                created_at=utc_now(),
            )
        )
    jobs = JobService(database)
    # 冻结后台执行器，确保新建 QA 任务停留在 queued 状态以验证视频步骤等待门禁
    old_enqueue = jobs.runner.enqueue
    jobs.runner.enqueue = lambda _jid: None  # type: ignore[method-assign]
    media = MediaService(database, jobs)
    try:
        media._maybe_queue_keyframe_qa(
            project_id=project["id"],
            shot_id=shot["id"],
            version_id="kf-v1",
            input_data={"params": {"size": "1920x1080", "seed": 42}},
        )
        qa_jobs = [
            j
            for j in JobRepository(database).list()
            if j["job_type"] == "check_keyframe_quality"
        ]
        assert len(qa_jobs) == 1
        assert qa_jobs[0]["input_data"]["params"] == {}
        assert qa_jobs[0]["input_data"]["image_params"] == {"size": "1920x1080", "seed": 42}
        assert media._keyframe_qa_attempt_count(shot["id"], prompt_snapshot="prompt-v1") == 1
        assert media._keyframe_qa_attempt_count(shot["id"], prompt_snapshot="prompt-v2") == 0

        pipe_res = asyncio.run(
            media.handle_shot_pipeline_videos(
                {
                    "id": "pipe-vid-1",
                    "input_data": {"chapter_id": chapter["id"], "params": {}},
                }
            )
        )
        assert pipe_res["status"] == "waiting_for_keyframe_qa"
        assert qa_jobs[0]["id"] in pipe_res["waiting_jobs"]
    finally:
        jobs.runner.enqueue = old_enqueue  # type: ignore[method-assign]
    database.dispose()


def test_shot_split_merge_reorder_delete_and_lightweight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拆分合并清理旧提示与导演计划、删除/重排重置首镜连续性、轻量查询含覆盖与导演计划。"""
    import app.services.shot_service as shot_mod
    from app.models.tables import asset, keyframe_version, video_version

    database = Database(f"sqlite:///{(tmp_path / 'shot_edit.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    files = FileService(tmp_path / "files")
    monkeypatch.setattr(shot_mod, "file_service", files)
    project = ProjectService(database, files).create({"name": "剪辑测试"})
    chapter = ChapterService(database, files).create(
        project["id"], {"title": "第一章", "source_text": "动作场景。"}
    )
    now = utc_now()
    with database.engine.begin() as conn:
        for asset_id, asset_type, name in (
            ("c1", "character", "甲"),
            ("c2", "character", "乙"),
            ("p1", "prop", "剑"),
            ("p2", "prop", "杯"),
        ):
            conn.execute(
                insert(asset).values(
                    id=asset_id,
                    project_id=project["id"],
                    asset_type=asset_type,
                    name=name,
                    created_at=now,
                    updated_at=now,
                )
            )
    service = ShotService(database)
    s1 = service.create(
        chapter["id"],
        {
            "shot_no": 1,
            "shot_order": 1,
            "duration_sec": 10.0,
            "character_ids": ["c1"],
            "prop_ids": ["p1"],
            "positions": [{"character": "甲", "position": "左侧"}],
            "expressions": [{"character": "甲", "expression": "平静"}],
            "action": "动作一；动作二。",
            "image_prompt": "原图提示词",
            "video_prompt": "原视频提示词",
            "image_prompt_override": "手改图",
        },
    )
    s2 = service.create(
        chapter["id"],
        {
            "shot_no": 2,
            "shot_order": 2,
            "duration_sec": 5.0,
            "character_ids": ["c2"],
            "prop_ids": ["p2"],
            "positions": [{"character": "乙", "position": "右侧"}],
            "expressions": [{"character": "乙", "expression": "惊讶"}],
            "transition_from_prev": "continuous",
            "action": "动作三。",
            "image_prompt": "镜二图",
            "video_prompt": "镜二视频",
        },
    )
    light = service._shots_lightweight(project["id"])
    assert light[0]["image_prompt_override"] == "手改图"
    assert "director_plan" in light[0]

    # merge 合并角色/道具/站位/表情并清空提示词
    merged = service.merge(s1["id"], [s2["id"]])
    assert merged["character_ids"] == ["c1", "c2"]
    assert merged["prop_ids"] == ["p1", "p2"]
    assert len(merged["positions"]) == 2
    assert merged["image_prompt"] == ""
    assert merged["video_prompt"] == ""
    assert merged["director_plan"] == {}

    # 写入非空 image/video prompt 后拆分，原镜与新镜都不继承旧提示
    service.update(
        merged["id"],
        {"image_prompt": "合并后旧图", "video_prompt": "合并后旧视频", "duration_sec": 10.0},
    )
    split_res = service.split(merged["id"], [])
    assert len(split_res) == 2
    assert [item["image_prompt"] for item in split_res] == ["", ""]
    assert [item["video_prompt"] for item in split_res] == ["", ""]
    assert [item["director_plan"] for item in split_res] == [{}, {}]

    # 第 2 镜挂 previous_keyframe 和视频后，重排为第 1 镜应重置 continuous 并失效视频
    second_id = split_res[1]["id"]
    first_id = split_res[0]["id"]
    with database.engine.begin() as conn:
        from sqlalchemy import update as sa_update

        conn.execute(
            insert(keyframe_version).values(
                id="kf-p1",
                shot_id=first_id,
                file_path="p1.png",
                version_no=1,
                status="completed",
                is_current=True,
                created_at=utc_now(),
            )
        )
        conn.execute(
            sa_update(shot_mod.shot)
            .where(shot_mod.shot.c.id == second_id)
            .values(
                reference_bindings_json=json_dumps(
                    [{"role": "previous_keyframe", "keyframe_id": "kf-p1"}]
                )
            )
        )
        conn.execute(
            insert(video_version).values(
                id="vid-p2",
                shot_id=second_id,
                file_path="p2.mp4",
                version_no=1,
                status="completed",
                is_current=True,
                created_at=utc_now(),
            )
        )
    reordered = service.reorder(chapter["id"], [second_id, first_id])
    assert reordered[0]["id"] == second_id
    assert reordered[0]["transition_from_prev"] == "scene_change"
    assert reordered[0]["reference_bindings"] == []

    # 删除新第一镜后，顺移上来的镜若原本 continuous 也应重置
    service.update(first_id, {"transition_from_prev": "continuous"})
    service.delete(second_id)
    after_del = service.list(chapter["id"])
    assert after_del[0]["transition_from_prev"] == "scene_change"
    database.dispose()


def test_http_video_tianyue_priority_control_fields_and_null_result() -> None:
    """protocol=tianyue 优先于 seedance 模型名，控制键全隔离，null 结果不转 'None'。"""
    from app.providers.video.http_video import _VIDEO_PROTOCOL_CONTROL_FIELDS, HttpVideoProvider
    from app.schemas import ProviderConfig

    provider = HttpVideoProvider(
        ProviderConfig(
            id="v-ty",
            kind="video",
            adapter="http_video",
            base_url="https://example.com/v1",
            model="doubao-seedance-2.0",
            params={"protocol": "tianyue"},
        )
    )
    opts = provider._options()
    assert opts["force_duration_sec"] == 15
    for key in ("download_path", "mode", "audio_input_field", "max_audio_files"):
        assert key in _VIDEO_PROTOCOL_CONTROL_FIELDS

    res = provider._result_values({"result": {"url": None, "base64": None}}, {})
    assert res == {"result_url": "", "content_base64": ""}


def test_provider_base_202_4xx_redirect_downgrade_and_b64_whitespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 202 带 task_id 不重试，不可重试 4xx 不重试，HTTPS 降级 HTTP 剥离敏感头。"""
    import requests

    from app.providers.base import HttpProviderBase, ProviderError, request_with_redirect_guard
    from app.schemas import ProviderConfig, ProviderPollResult

    provider = HttpProviderBase(
        ProviderConfig(
            id="p-base",
            kind="image",
            adapter="http_image",
            base_url="https://example.com/v1",
            max_retries=2,
        )
    )
    calls = {"post_202": 0, "get_400": 0}

    class FakeResp:
        def __init__(
            self,
            status_code: int,
            payload: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            self.status_code = status_code
            self._payload = payload
            self.headers = headers or {}
            self.is_redirect = status_code in {301, 302, 303, 307, 308}
            self.is_permanent_redirect = False

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

        def json(self) -> dict[str, Any]:
            if self._payload is None:
                raise requests.JSONDecodeError("no json", "", 0)
            return self._payload

        def close(self) -> None:
            return None

    def fake_guard(method: str, url: str, **_kw: Any) -> FakeResp:
        if method == "POST":
            calls["post_202"] += 1
            return FakeResp(202, {"task_id": "t-1", "message": "queued"})
        calls["get_400"] += 1
        return FakeResp(400, {"error": {"message": "bad request"}})

    monkeypatch.setattr("app.providers.base.request_with_redirect_guard", fake_guard)
    resp = provider._request("POST", "https://example.com/v1/tasks", options={})
    assert resp.status_code == 202
    assert calls["post_202"] == 1

    with pytest.raises(ProviderError):
        provider._request("GET", "https://example.com/v1/tasks/1", options={})
    assert calls["get_400"] == 1

    # HTTPS -> HTTP 同主机降级必须剥离 Authorization/Cookie
    sent_headers: list[dict[str, str]] = []

    def fake_sender(method: str, url: str, **kwargs: Any) -> FakeResp:
        del method
        sent_headers.append(dict(kwargs.get("headers") or {}))
        if url.startswith("https://"):
            return FakeResp(302, headers={"Location": "http://example.com/v1/asset"})
        return FakeResp(200, {"ok": True})

    monkeypatch.setattr("app.providers.base.ensure_public_network_target", lambda _u: None)
    monkeypatch.setattr("app.providers.base._default_sender", fake_sender)
    redirected = request_with_redirect_guard(
        "GET",
        "https://example.com/v1/asset",
        timeout=5,
        headers={"Authorization": "Bearer secret", "Cookie": "a=b", "X-Other": "1"},
    )
    assert redirected.status_code == 200
    assert "Authorization" not in sent_headers[1]
    assert "Cookie" not in sent_headers[1]
    assert sent_headers[1]["X-Other"] == "1"

    out = tmp_path / "img.bin"
    asyncio.run(
        provider._download_poll_result(
            ProviderPollResult(task_id="1", status="completed", content_base64="SGVs\n bG8="),
            out,
        )
    )
    assert out.read_bytes() == b"Hello"


def test_net_guard_ipv6_transitions_and_dns_none_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拦截 IPv6 过渡/映射私网地址、畸形 URL，以及 DNS 解析失败不写入正缓存。"""
    import socket

    from app.services import net_guard

    net_guard.reset_dns_cache()
    for bad_url in (
        "http://[::ffff:127.0.0.1]/x",
        "http://[2002:7f00:0001::]/x",
        "http://[64:ff9b::127.0.0.1]/x",
    ):
        verdict = net_guard.inspect_target_host(bad_url)
        assert verdict is not None and verdict[0] == net_guard.PRIVATE_IP

    invalid = net_guard.inspect_target_host("http://[invalid-ipv6")
    assert invalid == (net_guard.NO_HOST, "")

    state = {"attempt": 0}

    def fake_getaddrinfo(host: str, port: Any) -> list[Any]:
        del host, port
        state["attempt"] += 1
        if state["attempt"] == 1:
            raise socket.gaierror("temporary failure")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(net_guard.socket, "getaddrinfo", fake_getaddrinfo)
    assert net_guard.inspect_target_host("https://flaky-ssrf.example/a") is None
    verdict2 = net_guard.inspect_target_host("https://flaky-ssrf.example/a")
    assert verdict2 is not None and verdict2[0] == net_guard.PRIVATE_DNS


def test_project_media_static_blocks_internal_dirs_with_empty_storage_root(tmp_path: Path) -> None:
    """storage_root 为空串且包含 temp/uploads/export/.tmp 目录时静态端点必须拒绝 404。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.main import ProjectMediaStaticFiles

    database = Database(f"sqlite:///{(tmp_path / 'static.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    files = FileService(tmp_path / "workspace")
    proj = ProjectService(database, files).create({"name": "静态安全"})
    proj_dir = files.project_path(proj["id"])
    (proj_dir / "ok.txt").write_text("ok", encoding="utf-8")
    for sub in ("temp", "export", "uploads", ".secret"):
        (proj_dir / sub).mkdir(parents=True, exist_ok=True)
        (proj_dir / sub / "secret.txt").write_text("no", encoding="utf-8")

    app = FastAPI()
    app.mount(
        "/media",
        ProjectMediaStaticFiles(
            directory=str(files.projects_dir),
            check_dir=False,
            database=database,
        ),
        name="media",
    )
    with TestClient(app) as client:
        assert client.get(f"/media/{proj['id']}/ok.txt").status_code == 200
        for sub in ("temp", "export", "uploads", ".secret"):
            assert client.get(f"/media/{proj['id']}/{sub}/secret.txt").status_code == 404
    database.dispose()


def test_job_service_create_validates_provider_before_insert(tmp_path: Path) -> None:
    """JobService.create 在入队前校验 provider_id 存在性、类型和启用状态。"""
    from sqlalchemy import update

    from app.models.tables import api_provider
    from app.services.errors import ServiceError
    from app.services.job_service import JobService

    database, project, _chapter, _shot = _setup_project_chapter_shot(tmp_path)
    jobs = JobService(database)

    with pytest.raises(ServiceError) as exc_missing:
        jobs.create(
            project_id=project["id"],
            job_type="analyze_novel",
            provider_kind="text",
            provider_id="no-such-provider",
        )
    assert exc_missing.value.status_code == 400

    with pytest.raises(ServiceError) as exc_kind:
        jobs.create(
            project_id=project["id"],
            job_type="analyze_novel",
            provider_kind="text",
            provider_id="mock-image",
        )
    assert exc_kind.value.status_code == 400

    with database.engine.begin() as conn:
        conn.execute(
            update(api_provider)
            .where(api_provider.c.id == "mock-text")
            .values(enabled=False)
        )
    with pytest.raises(ServiceError) as exc_disabled:
        jobs.create(
            project_id=project["id"],
            job_type="analyze_novel",
            provider_kind="text",
            provider_id="mock-text",
        )
    assert exc_disabled.value.status_code == 400
    database.dispose()
