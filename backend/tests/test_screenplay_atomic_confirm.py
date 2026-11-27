from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from test_extraction_integrity import _scene

from app.db import Database
from app.services.chapter_service import ChapterService
from app.services.errors import ServiceError
from app.services.file_service import FileService
from app.services.project_service import ProjectService
from app.services.signature_service import source_signature
from app.services.writing_service import WritingService


@pytest.mark.parametrize("review_passes", [True, False], ids=["确认成功", "失败稿回写"])
def test_剧本落库期间竞争写入_被阻止且提交后恢复(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, review_passes: bool,
) -> None:
    database_path = tmp_path / "screenplay-atomic.db"
    database = Database(f"sqlite:///{database_path.as_posix()}")
    database.create_all()
    files = FileService(tmp_path, database=database)
    chapters = ChapterService(database, files)
    service = WritingService(database)
    try:
        project = ProjectService(database, files).create({"name": "剧本原子落库回归"})
        chapter = chapters.create(project["id"], {
            "title": "第一章", "source_text": "小明取出密信，随后烧毁密信。",
        })
        before = service.update_screenplay(chapter["id"], {
            "content": {"title": "密信", "logline": "小明处理密信", "scenes": [_scene()]},
        })

        async def review(_chapter: Any, content: dict[str, Any], **_options: Any) -> Any:
            issues = [] if review_passes else ["P001 缺少烧信动作"]
            return content, issues, 0, False

        monkeypatch.setattr(service, "_review_and_repair_screenplay", review)
        changed_source = "小明把密信交给小红，没有烧毁。"
        if review_passes:
            competing_sql = (
                "UPDATE chapter SET source_text = ?, source_signature = ?, "
                "source_revision = source_revision + 1 WHERE id = ?"
            )
            competing_values = (
                changed_source, source_signature(changed_source), chapter["id"],
            )
        else:
            competing_sql = "UPDATE screenplay SET status = 'generating' WHERE chapter_id = ?"
            competing_values = (chapter["id"],)

        with closing(sqlite3.connect(database_path, timeout=0)) as competitor:
            attempted = False

            def compete_before_update(
                _connection: Any, _cursor: Any, statement: str,
                _parameters: Any, _context: Any, _executemany: bool,
            ) -> None:
                nonlocal attempted
                if attempted or not statement.startswith("UPDATE screenplay SET"):
                    return
                attempted = True
                # 此时原文及生成状态已检查，旧实现允许另一连接在实际写入前插队。
                with pytest.raises(sqlite3.OperationalError, match="database is locked") as exc:
                    competitor.execute(competing_sql, competing_values)
                assert exc.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
                competitor.rollback()

            event.listen(database.engine, "before_cursor_execute", compete_before_update)
            try:
                values = {
                    "content": before["content"], "status": "confirmed",
                    "expected_revision": before["revision"],
                }
                if review_passes:
                    service.update_screenplay(chapter["id"], values)
                else:
                    with pytest.raises(ServiceError, match="P001 缺少烧信动作"):
                        service.update_screenplay(chapter["id"], values)
            finally:
                event.remove(database.engine, "before_cursor_execute", compete_before_update)

            assert attempted is True
            saved = service.get_screenplay(chapter["id"])
            assert saved["status"] == ("confirmed" if review_passes else "ready")
            assert saved["revision"] == before["revision"] + 1
            assert saved["content"] == before["content"]
            assert saved["requires_source_review"] is (not review_passes)
            assert chapters.get(chapter["id"])["source_text"] == chapter["source_text"]

            # 短事务提交后，同一竞争连接可立即写入，不能遗留写锁。
            assert competitor.execute(competing_sql, competing_values).rowcount == 1
            competitor.commit()
            if review_passes:
                assert chapters.get(chapter["id"])["source_text"] == changed_source
                assert service.get_screenplay(chapter["id"])["requires_source_review"] is True
            else:
                assert service.get_screenplay(chapter["id"])["status"] == "generating"
    finally:
        database.dispose()


def test_剧本提交期间并发取消_与结果落库串行(writing_job_services):
    s = writing_job_services
    service = s["writing"]
    task = service.queue_screenplay(s["chapter"]["id"], {})
    s["repository"].set_status(task["id"], "running")
    attempted = False
    database = s["database"]
    with closing(sqlite3.connect(database.engine.url.database, timeout=0)) as competitor:
        def cancel_before_update(
            _connection, _cursor, statement, _parameters, _context, _executemany,
        ):
            nonlocal attempted
            if attempted or not statement.startswith("UPDATE screenplay SET"):
                return
            attempted = True
            # 已检查任务状态的落库事务持有写锁，取消不能在检查后、写入前插队。
            with pytest.raises(sqlite3.OperationalError, match="database is locked") as exc:
                competitor.execute("UPDATE job SET status='cancelled' WHERE id=?", (task["id"],))
            assert exc.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            competitor.rollback()

        event.listen(database.engine, "before_cursor_execute", cancel_before_update)
        try:
            result = asyncio.run(service.handle_screenplay(s["repository"].require(task["id"])))
        finally:
            event.remove(database.engine, "before_cursor_execute", cancel_before_update)

        assert attempted is True
        assert "skipped" not in result
        assert service.get_screenplay(s["chapter"]["id"])["status"] == "ready"
        assert competitor.execute(
            "UPDATE job SET status='cancelled' WHERE id=?", (task["id"],),
        ).rowcount == 1
        competitor.commit()
        assert s["repository"].require(task["id"])["status"] == "cancelled"
