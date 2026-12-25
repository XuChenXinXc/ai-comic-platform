from __future__ import annotations

from sqlalchemy import select, update

from app.jobs.repository import NON_TERMINAL_STATUSES, JobRepository, has_download_source
from app.models.tables import (
    asset_image,
    chapter_composition,
    keyframe_version,
    novel_analysis,
    screenplay,
    video_version,
)
from app.models.tables import (
    job as job_table,
)
from app.services.utils import sanitize_error_message, utc_now

_MEDIA_TARGET_TABLES = {
    "asset_image": asset_image,
    "keyframe": keyframe_version,
    "video": video_version,
}


def _dependency_ids(record: dict) -> list[str]:
    dependencies = record.get("depends_on")
    if not isinstance(dependencies, list):
        input_data = record.get("input_data")
        dependencies = input_data.get("depends_on", []) if isinstance(input_data, dict) else []
    return [str(value).strip() for value in dependencies if str(value).strip()]


def _dependency_error(repository: JobRepository, record: dict) -> str | None:
    for dependency_id in _dependency_ids(record):
        dependency = repository.get(dependency_id)
        if dependency is None:
            return f"任务依赖不存在：{dependency_id}"
        status = str(dependency.get("status") or "")
        # interrupted 属于可恢复状态（保留下游 queued，等待上游重试成功后再唤醒）。
        if status in {"failed", "cancelled", "stale"}:
            return f"任务依赖未成功完成：{dependency_id}（{status}）"
    return None


def _dependencies_ready(repository: JobRepository, record: dict) -> bool:
    return all(
        (dependency := repository.get(dependency_id)) is not None
        and dependency.get("status") == "completed"
        for dependency_id in _dependency_ids(record)
    )


def _sync_failed_target(
    repository: JobRepository,
    record: dict,
    error_message: str,
) -> None:
    """将崩溃中断/失败的任务目标表状态同步收尾，避免剧本卡死 generating 或媒体版本卡死非终态。"""
    sanitized = sanitize_error_message(error_message)
    now = utc_now()
    with repository.engine.begin() as connection:
        if record.get("job_type") == "compose_chapter":
            connection.execute(
                update(chapter_composition)
                .where(
                    chapter_composition.c.job_id == record["id"],
                    chapter_composition.c.status.in_(("pending", "processing")),
                )
                .values(status="failed", error=sanitized, updated_at=now)
            )
            return

        media_table = _MEDIA_TARGET_TABLES.get(str(record.get("target_type") or ""))
        target_id = record.get("target_id")
        if media_table is not None and target_id:
            connection.execute(
                update(media_table)
                .where(
                    media_table.c.id == target_id,
                    media_table.c.status.in_(NON_TERMINAL_STATUSES),
                )
                .values(status="failed", error=sanitized)
            )
            return

        job_type = record.get("job_type")
        if job_type == "analyze_novel":
            targets = [(novel_analysis, ("analyze_novel", "generate_screenplay"))]
        elif job_type == "generate_screenplay":
            targets = [
                (screenplay, ("generate_screenplay", "generate_screenplay_scene")),
                (novel_analysis, ("analyze_novel", "generate_screenplay")),
            ]
        elif job_type == "generate_screenplay_scene":
            targets = [(screenplay, ("generate_screenplay", "generate_screenplay_scene"))]
        else:
            return
        chapter_id = record.get("chapter_id")
        if not chapter_id:
            return
        for table, related_job_types in targets:
            other_active = connection.execute(
                select(job_table.c.id)
                .where(
                    job_table.c.id != record["id"],
                    job_table.c.chapter_id == chapter_id,
                    job_table.c.job_type.in_(related_job_types),
                    job_table.c.status.in_(NON_TERMINAL_STATUSES),
                )
                .limit(1)
            ).first()
            if other_active is not None:
                continue
            connection.execute(
                update(table)
                .where(
                    table.c.chapter_id == chapter_id,
                    table.c.status == "generating",
                )
                .values(status="failed", error=sanitized, updated_at=now)
            )


def _reset_media_target_to_queued(repository: JobRepository, record: dict) -> None:
    """崩溃恢复重新入队 running 媒体任务时，将媒体版本从 running 复位回 queued。"""
    media_table = _MEDIA_TARGET_TABLES.get(str(record.get("target_type") or ""))
    target_id = record.get("target_id")
    if media_table is None or not target_id:
        return
    with repository.engine.begin() as connection:
        connection.execute(
            update(media_table)
            .where(
                media_table.c.id == target_id,
                media_table.c.status == "running",
            )
            .values(status="queued", error="")
        )


def _mark_composition_failed_and_fail(
    repository: JobRepository,
    record: dict,
    error_message: str,
) -> None:
    repository.fail(record["id"], error_message)
    _sync_failed_target(repository, record, error_message)


def _topological_recovery_order(records: list[dict]) -> list[dict]:
    """按创建时间正序并尽量把无依赖/上游任务排在前面，避免倒序产生孤儿。"""
    ordered = list(reversed(records))
    by_id = {record["id"]: record for record in ordered}
    visited: set[str] = set()
    sorted_records: list[dict] = []

    def visit(item: dict) -> None:
        item_id = item["id"]
        if item_id in visited:
            return
        visited.add(item_id)
        for dep_id in _dependency_ids(item):
            dep = by_id.get(dep_id)
            if dep is not None:
                visit(dep)
        sorted_records.append(item)

    for item in ordered:
        visit(item)
    return sorted_records


def recover_jobs(repository: JobRepository) -> list[str]:
    enqueue_ids: list[str] = []
    ordered_records = _topological_recovery_order(repository.list_non_terminal())
    for record in ordered_records:
        job_id = record["id"]
        status = record["status"]
        dependency_error = _dependency_error(repository, record)
        if dependency_error is not None:
            _mark_composition_failed_and_fail(repository, record, dependency_error)
            continue
        if not _dependencies_ready(repository, record):
            if _dependency_ids(record) and status != "queued":
                repository.requeue_for_recovery(
                    job_id,
                    expected_status=status,
                    message="任务依赖尚未完成，保持 queued",
                )
            continue
        if status == "queued":
            enqueue_ids.append(job_id)
            continue
        if status == "running":
            if has_download_source(record):
                if repository.requeue_for_recovery(
                    job_id,
                    expected_status="running",
                    message="服务重启后继续下载已保存的 Provider 结果",
                ):
                    _reset_media_target_to_queued(repository, record)
                    enqueue_ids.append(job_id)
            elif record["provider_task_id"]:
                if repository.requeue_for_recovery(
                    job_id,
                    expected_status="running",
                    message="服务重启后继续轮询原 Provider 任务",
                ):
                    _reset_media_target_to_queued(repository, record)
                    enqueue_ids.append(job_id)
            else:
                msg = "服务重启时任务处于 running，且没有 Provider task_id，未自动重新提交"
                repository.interrupt(job_id, msg)
                _sync_failed_target(repository, record, msg)
            continue
        if status == "waiting_provider":
            if record["provider_task_id"]:
                if repository.requeue_for_recovery(
                    job_id,
                    expected_status="waiting_provider",
                    message="服务重启后继续轮询原 Provider 任务",
                ):
                    enqueue_ids.append(job_id)
            else:
                msg = "等待 Provider 的任务缺少 task_id，无法安全恢复"
                repository.interrupt(job_id, msg)
                _sync_failed_target(repository, record, msg)
            continue
        if status == "downloading":
            if has_download_source(record):
                if repository.requeue_for_recovery(
                    job_id,
                    expected_status="downloading",
                    message="服务重启后继续下载已保存的 Provider 结果",
                ):
                    enqueue_ids.append(job_id)
            else:
                _mark_composition_failed_and_fail(
                    repository, record, "下载中的任务缺少已保存结果地址，无法恢复"
                )
    return enqueue_ids
