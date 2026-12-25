"""全项目代码审查 P0/P1 修复回归测试。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from app.db import Database
from app.models.tables import (
    job,
    keyframe_version,
    novel_analysis,
    project,
    project_bgm,
)
from app.services.chapter_service import ChapterService
from app.services.composition_service import CompositionService, _ffmpeg_filter_path
from app.services.file_service import file_service
from app.services.job_service import JobService
from app.services.media_service import MediaService
from app.services.net_guard import NO_HOST, PRIVATE_IP, inspect_target_host
from app.services.project_service import ProjectService
from app.services.setting_service import (
    get_provider_private_allowlist,
    set_provider_private_allowlist,
)
from app.services.shot_service import ShotService
from app.services.utils import new_id, sanitize_error_message, utc_now
from app.services.writing_service import WritingService

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_net_guard_blocks_rfc2765_and_backslash_urls() -> None:
    res_v6 = inspect_target_host("http://[::ffff:0:127.0.0.1]/")
    assert res_v6 is not None and res_v6[0] == PRIVATE_IP
    res_v6_priv = inspect_target_host("http://[::ffff:0:10.0.0.1]/")
    assert res_v6_priv is not None and res_v6_priv[0] == PRIVATE_IP
    res_bs = inspect_target_host("https://example.com\\@127.0.0.1/test")
    assert res_bs is not None and res_bs[0] == NO_HOST
    res_ctrl = inspect_target_host("https://example.com/a\nb")
    assert res_ctrl is not None and res_ctrl[0] == NO_HOST


def test_multiline_private_allowlist_hosts_roundtrip(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'settings.db').as_posix()}")
    database.create_all()
    try:
        saved = set_provider_private_allowlist(
            database, "127.0.0.1\nlocalhost; 192.168.1.0/24"
        )
        assert sorted(saved) == ["127.0.0.1", "192.168.1.0/24", "localhost"]
        loaded = get_provider_private_allowlist(database)
        assert sorted(loaded) == ["127.0.0.1", "192.168.1.0/24", "localhost"]
    finally:
        database.dispose()


def test_sanitize_error_message_redacts_json_secrets_and_query_key() -> None:
    raw = (
        '{"api_key": "sk-secret-value-123", "Authorization": "Bearer topsecret"} '
        "https://api.imgbb.com/1/upload?key=imgbb-secret-999&expiration=600"
    )
    cleaned = sanitize_error_message(raw)
    assert "sk-secret-value-123" not in cleaned
    assert "topsecret" not in cleaned
    assert "imgbb-secret-999" not in cleaned


def test_clear_provider_task_reference_updates_without_updated_at_column(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'media-clear.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    try:
        proj = ProjectService(database).create({"name": "清理测试"})
        ch = ChapterService(database).create(proj["id"], {"title": "第一章"})
        shots = ShotService(database)
        created_shot = shots.create(
            ch["id"],
            {"duration_sec": 6, "action": "走动", "image_prompt": "首帧"},
        )
        now = utc_now()
        kf_id = new_id("kf")
        job_id = new_id("job")
        with database.engine.begin() as conn:
            conn.execute(
                insert(keyframe_version).values(
                    id=kf_id,
                    shot_id=created_shot["id"],
                    version_no=1,
                    status="waiting_provider",
                    provider_task_id="upstream-task-404",
                    is_current=False,
                    created_at=now,
                )
            )
            conn.execute(
                insert(job).values(
                    id=job_id,
                    project_id=proj["id"],
                    chapter_id=ch["id"],
                    job_type="generate_keyframe",
                    target_type="keyframe",
                    target_id=kf_id,
                    provider_kind="image",
                    status="waiting_provider",
                    provider_task_id="upstream-task-404",
                    created_at=now,
                    updated_at=now,
                )
            )
        media = MediaService(database)
        media._clear_provider_task_reference(keyframe_version, kf_id, job_id)
        with database.engine.connect() as conn:
            assert (
                conn.scalar(
                    select(keyframe_version.c.provider_task_id).where(
                        keyframe_version.c.id == kf_id
                    )
                )
                == ""
            )
            assert (
                conn.scalar(select(job.c.provider_task_id).where(job.c.id == job_id))
                == ""
            )
    finally:
        database.dispose()


def test_shot_update_noop_preserves_completed_keyframe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'shot-noop.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    monkeypatch.setattr(file_service, "workspace_dir", tmp_path.resolve())
    monkeypatch.setattr(file_service, "projects_dir", (tmp_path / "projects").resolve())
    monkeypatch.setattr(file_service, "database", database)
    try:
        proj = ProjectService(database).create({"name": "自由制作", "is_free_create": True})
        ch = ChapterService(database).create(proj["id"], {"title": "第1章"})
        shots = ShotService(database)
        media = MediaService(database)
        created = shots.create(
            ch["id"],
            {
                "source_type": "screenplay",
                "source_ref": "manual",
                "duration_sec": 6,
                "image_prompt_override": "山巅日出",
                "video_prompt_override": "云海翻涌",
            },
        )
        uploaded = media.upload_keyframe(created["id"], "kf.png", "image/png", _PNG)
        assert uploaded["is_current"] is True

        # 重复提交完全相同的语义字段：不得令已完成关键帧失效
        shots.update(
            created["id"],
            {
                "duration_sec": 6,
                "image_prompt_override": "山巅日出",
                "video_prompt_override": "云海翻涌",
            },
        )
        keyframes = media.list_keyframes(created["id"])
        assert len(keyframes) == 1
        assert keyframes[0]["id"] == uploaded["id"]
        assert keyframes[0]["is_current"] is True
        assert keyframes[0]["status"] == "completed"
    finally:
        database.dispose()


def test_writing_analysis_exception_reverts_generating_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{(tmp_path / 'writing-revert.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    try:
        proj = ProjectService(database).create({"name": "防死锁测试"})
        ch = ChapterService(database).create(
            proj["id"], {"title": "第1章", "source_text": "林昭推开木门走进庭院。"}
        )
        jobs = JobService(database)
        writing = WritingService(database, jobs)
        now = utc_now()
        with database.engine.begin() as conn:
            conn.execute(
                insert(novel_analysis).values(
                    chapter_id=ch["id"],
                    content_json="{}",
                    status="generating",
                    source_signature=ch["source_signature"],
                    revision=1,
                    updated_at=now,
                )
            )

        class BrokenProvider:
            async def generate_json(self, **_kwargs: Any) -> Any:
                # 模拟生成期间其他请求推进了 revision，随后模型调用异常
                with database.engine.begin() as conn:
                    conn.execute(
                        update(novel_analysis)
                        .where(novel_analysis.c.chapter_id == ch["id"])
                        .values(revision=2)
                    )
                raise RuntimeError("模拟模型超时")

        monkeypatch.setattr(
            writing,
            "_provider",
            lambda _pid: (BrokenProvider(), {"id": "mock-text", "adapter": "mock", "params": {}}),
        )
        with pytest.raises(RuntimeError, match="模拟模型超时"):
            asyncio.run(
                writing.handle_analysis(
                    {
                        "id": None,
                        "chapter_id": ch["id"],
                        "target_id": ch["id"],
                        "provider_id": "mock-text",
                        "input_json": '{"expected_revision": 1}',
                    }
                )
            )
        with database.engine.connect() as conn:
            status_after = conn.scalar(
                select(novel_analysis.c.status).where(novel_analysis.c.chapter_id == ch["id"])
            )
        assert status_after != "generating"
    finally:
        database.dispose()


def test_composition_filter_path_escaping_and_bgm_longest_amix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    escaped = _ffmpeg_filter_path("C:\\a\\b's:sub.srt")
    assert "\\:" in escaped
    assert "\\\\" in escaped

    database = Database(f"sqlite:///{(tmp_path / 'bgm-amix.db').as_posix()}")
    database.create_all()
    try:
        proj_id = new_id("project")
        bgm_id = new_id("bgm")
        now = utc_now()
        with database.engine.begin() as conn:
            conn.execute(
                insert(project).values(
                    id=proj_id,
                    name="BGM混音",
                    storage_name=proj_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                insert(project_bgm).values(
                    id=bgm_id,
                    project_id=proj_id,
                    name="配乐",
                    file_path="BGM/theme.mp3",
                    created_at=now,
                )
            )
        monkeypatch.setattr(file_service, "project_path", lambda _pid: tmp_path)
        service = CompositionService(database)
        monkeypatch.setattr(service, "_get_video_duration", lambda _p: 12.0)
        monkeypatch.setattr(
            service,
            "_get_video_stream_info",
            lambda _p: {"width": 1280, "height": 720, "fps": 25, "has_audio": True},
        )
        captured: list[list[str]] = []
        monkeypatch.setattr(
            service,
            "_run_ffmpeg_cmd",
            lambda cmd, **_kw: captured.append([str(c) for c in cmd]),
        )
        service._add_bgm(tmp_path / "in.mp4", bgm_id, proj_id, tmp_path, volume=0.3)
        assert len(captured) == 1
        fc = captured[0][captured[0].index("-filter_complex") + 1]
        assert "atrim=0:12.000" in fc
        assert "duration=longest:normalize=0" in fc
    finally:
        database.dispose()
