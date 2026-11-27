from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from media_test_helpers import _PNG

from app.db import Database
from app.jobs.repository import JobRepository
from app.jobs.runner import JobRunner
from app.services.asset_service import AssetService
from app.services.chapter_service import ChapterService
from app.services.file_service import file_service
from app.services.job_service import JobService
from app.services.media_service import MediaService
from app.services.project_service import ProjectService
from app.services.shot_service import ShotService
from app.services.writing_service import WritingService


@pytest.fixture
def extraction_chain_services(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """提取链路回归使用独立数据库和文件目录，不启动任务或调用真实供应商。"""
    from app.services.file_service import FileService

    database = Database("sqlite:///:memory:")
    database.create_all()
    database.seed_mock_providers()
    files = FileService(tmp_path, database=database)
    jobs = SimpleNamespace(create=lambda **values: {"id": "test-extraction-job", **values})
    current_project = ProjectService(database, files).create({"name": "提取完整性回归"})
    chapters = ChapterService(database, files)
    current_chapter = chapters.create(
        current_project["id"],
        {"title": "第一章", "source_text": "小明取出密信，随后烧毁密信。"},
    )
    assets = AssetService(database, jobs)
    assets.create(current_project["id"], {"asset_type": "scene", "name": "旧屋"})
    assets.create(current_project["id"], {"asset_type": "character", "name": "小明"})
    try:
        yield {
            "database": database,
            "project": current_project,
            "chapter": current_chapter,
            "chapters": chapters,
            "assets": assets,
            "shots": ShotService(database, jobs),
            "writing": WritingService(database, jobs),
        }
    finally:
        database.dispose()


@pytest.fixture
def writing_job_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """写作取消回归使用真实任务表，由测试控制处理器执行时机。"""
    from app.services.file_service import FileService

    database = Database(f"sqlite:///{(tmp_path / 'writing-jobs.db').as_posix()}")
    database.create_all()
    database.seed_mock_providers()
    files = FileService(tmp_path, database=database)
    repository = JobRepository(database)
    runner = JobRunner(repository)
    monkeypatch.setattr(runner, "enqueue", lambda _job_id: None)
    jobs = JobService(database, repository=repository, runner=runner)
    current_project = ProjectService(database, files).create({"name": "写作取消回归"})
    chapters = ChapterService(database, files)
    current_chapter = chapters.create(current_project["id"], {
        "title": "第一章", "source_text": "小明取出密信，随后烧毁密信。",
    })
    try:
        yield {
            "database": database, "project": current_project, "chapter": current_chapter,
            "chapters": chapters, "repository": repository, "jobs": jobs,
            "writing": WritingService(database, jobs),
        }
    finally:
        runner.shutdown()
        database.dispose()


@pytest.fixture
def media_job_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, Any]]:
    database = Database(f"sqlite:///{(tmp_path / 'media-jobs.db').as_posix()}")
    database.initialize(seed_mock_providers=True)
    monkeypatch.setattr(file_service, "workspace_dir", tmp_path.resolve())
    monkeypatch.setattr(file_service, "projects_dir", (tmp_path / "projects").resolve())
    # 显式把全局 file_service 绑定到测试数据库：服务层不再隐式改写全局单例，
    # MediaService 等依赖全局 file_service 的模块才能读到测试项目记录。
    monkeypatch.setattr(file_service, "database", database)
    file_service.projects_dir.mkdir(parents=True, exist_ok=True)
    repository = JobRepository(database)
    runner = JobRunner(repository, {"text": 1, "image": 1, "video": 1})
    jobs = JobService(database, repository=repository, runner=runner)
    project = ProjectService(database).create({"name": "媒体任务测试"})
    chapter = ChapterService(database).create(project["id"], {"title": "第一章"})
    media = MediaService(database, jobs)
    scene = AssetService(database, jobs).create(
        project["id"],
        {"asset_type": "scene", "name": "默认场景", "prompt": "默认场景设定"},
    )
    scene_image = media.upload_asset_image(scene["id"], "scene.png", "image/png", _PNG)
    try:
        yield {
            "database": database,
            "repository": repository,
            "runner": runner,
            "jobs": jobs,
            "media": media,
            "project": project,
            "chapter": chapter,
            "scene": scene,
            "scene_image": scene_image,
        }
    finally:
        runner.shutdown()
        database.dispose()

