from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update

from app.db import Database, db
from app.jobs.repository import (
    NON_TERMINAL_STATUSES,
    JobNotFoundError,
    JobRepository,
    JobStateError,
    job_repository,
)
from app.jobs.runner import JobRunner, job_runner
from app.models.tables import (
    api_provider,
    asset_image,
    chapter_composition,
    job,
    keyframe_version,
    novel_analysis,
    screenplay,
    video_version,
)
from app.schemas import JobCreate
from app.services.errors import bad_request, conflict, not_found
from app.services.utils import new_id, sanitize_error_message, utc_now

_HIDDEN_RESULT_KEYS = {
    "authorization",
    "content_base64",
    "cookie",
    "download_url",
    "local_file",
    "raw",
    "result_url",
    "token",
}
_CANCELLED_TARGET_ERROR = "关联任务已取消"
_MEDIA_TARGET_TABLES = {
    "asset_image": asset_image,
    "keyframe": keyframe_version,
    "video": video_version,
}

logger = logging.getLogger(__name__)


def build_idempotency_key(
    *,
    job_type: str,
    target_type: str = "",
    target_id: str | None = None,
    input_signature: str | None = None,
) -> str | None:
    """按 job_type + target_type + target_id + input_signature 构造幂等键。

    只有 target_id 与 input_signature 同时存在时才产出键：媒体入队每次新建
    版本行（target_id 全新），天然唯一；重试同一版本时凭此键复用已有 Job，
    避免重复提交 Provider。无签名的旧批量调用不产出键，保持原有行为不变。
    """
    if not target_id or not input_signature:
        return None
    return f"{job_type}:{target_type or ''}:{target_id}:{input_signature}"


def _hide_sensitive_result(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[已隐藏]" if key.lower() in _HIDDEN_RESULT_KEYS else _hide_sensitive_result(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_hide_sensitive_result(item) for item in value]
    return value


class JobService:
    def __init__(
        self,
        database: Database | None = None,
        *,
        repository: JobRepository | None = None,
        runner: JobRunner | None = None,
    ) -> None:
        if repository is not None:
            self.repository = repository
        elif database is not None and database is not db:
            self.repository = JobRepository(database)
        else:
            self.repository = job_repository
        if runner is not None:
            self.runner = runner
        elif self.repository is job_repository:
            self.runner = job_runner
        else:
            self.runner = JobRunner(self.repository)

    @staticmethod
    def _public_record(record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        result_data = result.pop("result_data", {})
        if isinstance(result_data, dict):
            result_data = {key: value for key, value in result_data.items()
                           if key != "_scene_checkpoints"}
        result.pop("input_data", None)
        result.pop("input_json", None)
        result["result_json"] = _hide_sensitive_result(result_data)
        result["error"] = sanitize_error_message(result.get("error", ""))
        return result

    def create(
        self,
        *,
        project_id: str,
        job_type: str,
        chapter_id: str | None = None,
        target_type: str = "",
        target_id: str | None = None,
        provider_kind: str = "",
        provider_id: str | None = None,
        input_data: dict[str, Any] | None = None,
        batch_id: str | None = None,
        progress_total: int = 1,
        workflow_run_id: str | None = None,
        workflow_stage_id: str | None = None,
        idempotency_key: str | None = None,
        input_signature: str | None = None,
        depends_on: list[str] | None = None,
    ) -> dict[str, Any]:
        if provider_id:
            with self.repository.engine.connect() as connection:
                provider_row = connection.execute(
                    select(
                        api_provider.c.id,
                        api_provider.c.kind,
                        api_provider.c.enabled,
                    ).where(api_provider.c.id == provider_id)
                ).first()
            if provider_row is None:
                raise bad_request(f"Provider 不存在：{provider_id}")
            if provider_kind and provider_row.kind != provider_kind:
                raise bad_request(
                    f"Provider {provider_id} 类型为 {provider_row.kind}，"
                    f"与任务类型 {provider_kind} 不符"
                )
            if not provider_row.enabled:
                raise bad_request(f"Provider {provider_id} 已停用")
        if idempotency_key is None:
            idempotency_key = build_idempotency_key(
                job_type=job_type,
                target_type=target_type,
                target_id=target_id,
                input_signature=input_signature,
            )
        record = self.repository.create_job(
            JobCreate(
                project_id=project_id,
                chapter_id=chapter_id,
                workflow_run_id=workflow_run_id,
                workflow_stage_id=workflow_stage_id,
                idempotency_key=idempotency_key,
                job_type=job_type,
                target_type=target_type,
                target_id=target_id,
                provider_kind=provider_kind,
                provider_id=provider_id,
                input_data=input_data or {},
                batch_id=batch_id,
                input_signature=input_signature,
                depends_on=depends_on or [],
                progress_total=progress_total,
            )
        )
        if record["status"] in NON_TERMINAL_STATUSES:
            self.runner.enqueue(record["id"])
        return self._public_record(record)

    def create_batch(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        batch_id = new_id("batch")
        records = [self.create(**item, batch_id=batch_id) for item in items]
        return {"batch_id": batch_id, "jobs": records}

    def get(self, job_id: str) -> dict[str, Any]:
        record = self.repository.get(job_id)
        if record is None:
            raise not_found("任务")
        return self._public_record(record)

    def list(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        job_type: str | None = None,
        batch_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return [
            self._public_record(record)
            for record in self.repository.list(
                project_id=project_id,
                status=status,
                job_type=job_type,
                batch_id=batch_id,
                limit=limit,
                offset=offset,
            )
        ]

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        records = self.repository.list_batch(batch_id)
        return {
            "batch_id": batch_id,
            "jobs": [self._public_record(record) for record in records],
        }

    def retry(self, job_id: str) -> dict[str, Any]:
        try:
            with self.repository.engine.begin() as connection:
                record = self.repository.retry(job_id, connection=connection)
                self._sync_retried_target(record, connection=connection)
        except JobNotFoundError as exc:
            raise not_found("任务") from exc
        except JobStateError as exc:
            raise conflict(str(exc)) from exc
        self.runner.enqueue(record["id"])
        return self._public_record(record)

    def cancel(self, job_id: str) -> dict[str, Any]:
        try:
            with self.repository.engine.begin() as connection:
                record = self.repository.cancel(job_id, connection=connection)
                self._sync_cancelled_target(record, connection=connection)
        except JobNotFoundError as exc:
            raise not_found("任务") from exc
        except JobStateError as exc:
            raise conflict(str(exc)) from exc
        propagate = getattr(self.runner, "propagate_dependency_failure", None)
        if callable(propagate):
            propagate(record["id"], "上游依赖任务已取消")
        return self._public_record(record)

    def update_progress(
        self,
        job_id: str,
        current: int,
        total: int | None = None,
        message: str = "",
    ) -> None:
        self.repository.update_progress(job_id, current, total=total, message=message)

    def _sync_retried_target(
        self,
        record: dict[str, Any],
        *,
        connection: Any,
    ) -> None:
        target_type = record["target_type"]
        target_id = record["target_id"]
        if record["job_type"] == "compose_chapter" and record.get("chapter_id"):
            chapter_id = record["chapter_id"]
            other_active = connection.execute(
                select(chapter_composition.c.id)
                .where(
                    chapter_composition.c.chapter_id == chapter_id,
                    chapter_composition.c.job_id != record["id"],
                    chapter_composition.c.status.in_(("pending", "processing")),
                )
                .limit(1)
            ).first()
            if other_active is not None:
                raise conflict("章节已有新的合成任务在进行中，无法重试旧合成任务")
            connection.execute(
                update(chapter_composition)
                .where(
                    chapter_composition.c.job_id == record["id"],
                    chapter_composition.c.status == "failed",
                )
                .values(status="pending", error="", updated_at=utc_now())
            )
            return
        media_table = _MEDIA_TARGET_TABLES.get(target_type)
        if media_table is not None and target_id:
            result = connection.execute(
                update(media_table)
                .where(
                    media_table.c.id == target_id,
                    media_table.c.status.in_(("failed", "interrupted", *NON_TERMINAL_STATUSES)),
                )
                .values(status="queued", error="")
            )
            if result.rowcount < 1:
                # 目标可能已被并发重试/状态已变化：记录告警而不是静默失配。
                logger.warning(
                    "任务 %s 重试时未能同步目标 %s(%s) 状态为 queued",
                    record["id"],
                    target_type,
                    target_id,
                )

    def _sync_cancelled_target(
        self,
        record: dict[str, Any],
        *,
        connection: Any,
    ) -> None:
        if record["job_type"] == "compose_chapter":
            connection.execute(
                update(chapter_composition)
                .where(
                    chapter_composition.c.job_id == record["id"],
                    chapter_composition.c.status.in_(("pending", "processing")),
                )
                .values(
                    status="failed",
                    error=_CANCELLED_TARGET_ERROR,
                    updated_at=utc_now(),
                )
            )
            return

        target_type = record["target_type"]
        target_id = record["target_id"]
        media_table = _MEDIA_TARGET_TABLES.get(target_type)
        if media_table is not None and target_id:
            result = connection.execute(
                update(media_table)
                .where(
                    media_table.c.id == target_id,
                    media_table.c.status.in_(NON_TERMINAL_STATUSES),
                )
                .values(status="failed", error=_CANCELLED_TARGET_ERROR)
            )
            if result.rowcount < 1:
                logger.warning(
                    "任务 %s 取消时未能同步目标 %s(%s) 状态为 failed",
                    record["id"],
                    target_type,
                    target_id,
                )
            return

        if record["job_type"] == "analyze_novel":
            targets = [(novel_analysis, ("analyze_novel", "generate_screenplay"))]
        elif record["job_type"] == "generate_screenplay":
            targets = [
                (
                    screenplay,
                    ("generate_screenplay", "generate_screenplay_scene"),
                ),
                (
                    novel_analysis,
                    ("analyze_novel", "generate_screenplay"),
                ),
            ]
        elif record["job_type"] == "generate_screenplay_scene":
            targets = [
                (
                    screenplay,
                    ("generate_screenplay", "generate_screenplay_scene"),
                )
            ]
        else:
            return

        # 写作类目标（分析/剧本）自多章节改造起归属章节，
        # 并发检查与状态回写都必须限定在同一章节内，否则会误伤其他章节。
        chapter_id = record.get("chapter_id")
        if not chapter_id:
            return
        for table, related_job_types in targets:
            other_active = connection.execute(
                select(job.c.id)
                .where(
                    job.c.id != record["id"],
                    job.c.chapter_id == chapter_id,
                    job.c.job_type.in_(related_job_types),
                    job.c.status.in_(NON_TERMINAL_STATUSES),
                )
                .limit(1)
            ).first()
            if other_active:
                continue
            result = connection.execute(
                update(table)
                .where(
                    table.c.chapter_id == chapter_id,
                    table.c.status == "generating",
                )
                .values(
                    status="failed",
                    error=_CANCELLED_TARGET_ERROR,
                    updated_at=utc_now(),
                )
            )
            if result.rowcount < 1:
                # 目标可能已不是 generating（例如已并发完成）：记录告警便于排查。
                logger.warning(
                    "任务 %s 取消时未能同步章节 %s 的写作目标状态为 failed",
                    record["id"],
                    chapter_id,
                )

    def cleanup_old_jobs(
        self,
        project_id: str,
        days: int = 7,
        keep_failed: bool = True,
    ) -> int:
        """
        清理旧的已完成任务记录，防止内存泄漏。

        Args:
            project_id: 项目 ID
            days: 保留最近 N 天的记录（默认 7 天）
            keep_failed: 是否保留失败的任务（默认 True）

        Returns:
            删除的任务数量
        """
        cutoff_date = (datetime.now(UTC) - timedelta(days=days)).isoformat()

        # count 与 delete 在同一事务中执行，保持 engine.begin() 统一事务风格
        with self.repository.engine.begin() as connection:
            # 构建删除条件
            conditions = [
                job.c.project_id == project_id,
                job.c.finished_at.isnot(None),
                job.c.finished_at < cutoff_date,
            ]

            if keep_failed:
                # 只删除成功的任务，保留失败的供调试
                conditions.append(job.c.status == "completed")
            else:
                # 删除所有已完成的任务（成功 + 失败）
                conditions.append(job.c.status.in_(["completed", "failed", "cancelled"]))

            # 先查询要删除的任务数量
            delete_count = len(
                connection.scalars(select(job.c.id).where(*conditions)).all()
            )

            if delete_count > 0:
                # 执行删除（同事务提交）
                connection.execute(delete(job).where(*conditions))

        return delete_count

    def cleanup_all_projects(self, days: int = 7, keep_failed: bool = True) -> dict[str, int]:
        """
        清理所有项目的旧任务记录。

        Args:
            days: 保留最近 N 天的记录（默认 7 天）
            keep_failed: 是否保留失败的任务（默认 True）

        Returns:
            每个项目删除的任务数量
        """
        from app.models.tables import project as project_table

        results = {}
        with self.repository.engine.connect() as connection:
            project_ids = [
                row.id for row in connection.execute(select(project_table.c.id))
            ]

        for project_id in project_ids:
            deleted = self.cleanup_old_jobs(project_id, days, keep_failed)
            if deleted > 0:
                results[project_id] = deleted

        return results
