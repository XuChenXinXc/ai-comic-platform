from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from sqlalchemy import select, update

from app.config import get_settings
from app.jobs.recovery import (
    recover_jobs,  # noqa: F401  # 保留 export 兼容，recover() 已统一走 recover_all_once
)
from app.jobs.recovery_all import recover_all_once
from app.jobs.repository import (
    NON_TERMINAL_STATUSES,
    JobRepository,
    job_repository,
)
from app.models.tables import (
    asset_image,
    chapter_composition,
    keyframe_version,
    video_version,
)
from app.models.tables import job as job_table
from app.services.utils import sanitize_error_message, utc_now

_MEDIA_TARGET_TABLES = {
    "asset_image": asset_image,
    "keyframe": keyframe_version,
    "video": video_version,
}

JobHandler = Callable[
    [dict[str, Any]],
    dict[str, Any] | None | Awaitable[dict[str, Any] | None],
]


class JobRunner:
    def __init__(
        self,
        repository: JobRepository | None = None,
        worker_limits: Mapping[str, int] | None = None,
    ) -> None:
        self.repository = repository or job_repository
        limits = dict(worker_limits or get_settings().worker_limits)
        # B-H2：合成 Job 使用独立 compose 池（并发 1），避免 FFmpeg 合成
        # 与 Provider 任务互相争抢线程池；设置里未声明时默认 1。
        limits.setdefault("compose", 1)
        for kind in ("text", "image", "video", "compose"):
            if int(limits.get(kind, 0)) < 1:
                raise ValueError(f"{kind} 线程数不能小于 1")
        self.worker_limits = {
            kind: int(limits[kind])
            for kind in ("text", "image", "video", "compose")
        }
        self._executors = {
            kind: ThreadPoolExecutor(
                max_workers=limit,
                thread_name_prefix=f"comic-{kind}",
            )
            for kind, limit in self.worker_limits.items()
        }
        self._handlers: dict[str, JobHandler] = {}
        self._futures: dict[str, Future[None]] = {}
        self._pending_requeue: set[str] = set()
        self._lock = threading.RLock()
        self._started = False
        self._shutdown = False

    def register_handler(
        self,
        job_type: str,
        handler: JobHandler,
        *,
        replace: bool = False,
    ) -> None:
        if job_type in self._handlers and not replace:
            raise ValueError(f"任务处理器已注册：{job_type}")
        self._handlers[job_type] = handler

    def register_handlers(
        self,
        handlers: Mapping[str, JobHandler],
        *,
        replace: bool = False,
    ) -> None:
        for job_type, handler in handlers.items():
            self.register_handler(job_type, handler, replace=replace)

    def start(self, *, recover: bool = True) -> list[str]:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("JobRunner 已关闭")
            if self._started:
                return []
            self._started = True
        return self.recover() if recover else []

    def recover(self) -> list[str]:
        recovered = recover_all_once(self.repository)
        for job_id in recovered:
            self.enqueue(job_id)
        return recovered

    def enqueue(self, job_id: str) -> bool:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("JobRunner 已关闭")
        with self.repository.engine.connect() as conn:
            record = self.repository.get(job_id, connection=conn)
            if record is None or record["status"] not in NON_TERMINAL_STATUSES:
                return False
            dependency_state, dependency_error = self._dependency_state(
                record, connection=conn
            )
        if dependency_error is not None:
            if self._fail_dependency_blocked_job(record, dependency_error):
                self._propagate_dependency_failure(job_id, dependency_error)
            return False
        if dependency_state == "pending":
            if record["status"] != "queued":
                self.repository.requeue_for_recovery(
                    job_id,
                    expected_status=record["status"],
                    message="任务依赖尚未完成，保持 queued",
                )
            return False
        with self._lock:
            if self._shutdown:
                raise RuntimeError("JobRunner 已关闭")
            active = self._futures.get(job_id)
            if active is not None and not active.done():
                # 防止快速 retry 撞上旧线程收尾窗口时丢失唤醒：记入待重排队集合，
                # 等旧 future 退出 _forget 时自动补调度一次。
                self._pending_requeue.add(job_id)
                return False
            self._pending_requeue.discard(job_id)
            kind = self._provider_kind(record)
            future = self._executors[kind].submit(self._execute, job_id)
            self._futures[job_id] = future
        future.add_done_callback(lambda completed, item=job_id: self._forget(item, completed))
        return True

    def _forget(self, job_id: str, completed: Future[None]) -> None:
        should_requeue = False
        with self._lock:
            if self._futures.get(job_id) is completed:
                self._futures.pop(job_id, None)
            if job_id in self._pending_requeue and not self._shutdown:
                self._pending_requeue.discard(job_id)
                should_requeue = True
        if should_requeue:
            try:
                self.enqueue(job_id)
            except RuntimeError:
                pass

    def _execute(self, job_id: str) -> None:
        record = self.repository.get(job_id)
        if record is None:
            return
        dependency_state, dependency_error = self._dependency_state(record)
        if dependency_error is not None:
            if self._fail_dependency_blocked_job(record, dependency_error):
                self._propagate_dependency_failure(job_id, dependency_error)
            return
        if dependency_state == "pending":
            if record["status"] != "queued":
                self.repository.requeue_for_recovery(
                    job_id,
                    expected_status=record["status"],
                    message="任务依赖尚未完成，保持 queued",
                )
            return
        if record["status"] in {"queued", "waiting_provider", "downloading"}:
            record = self.repository.claim(job_id, expected_status=record["status"])
            if record is None:
                return
        else:
            return
        handler = self._handlers.get(record["job_type"])
        if handler is None:
            error = f"未注册任务处理器：{record['job_type']}"
            self.repository.fail(job_id, error)
            self._propagate_dependency_failure(job_id, error)
            return
        try:
            result = handler(record)
            if inspect.isawaitable(result):
                # 在工作线程里运行 async handler：使用独立事件循环而不是
                # asyncio.run()，避免与线程池/连接池/全局 session 生命周期冲突。
                # Provider adapter 内部可能维护 httpx / aiohttp 连接，
                # asyncio.run() 每次创建销毁循环会让 keep-alive 失效并触发
                # "Event loop is closed"。这里用 new_event_loop 显式管理。
                result = self._run_async(result)  # type: ignore[arg-type]
            current = self.repository.get(job_id)
            if result is None:
                # C3 根因修复：handler 未返回结果（如动态 handler 并发冲突回滚后
                # 返回 None）时不能隐式 complete——那会制造「Job completed 但
                # stage 仍 queued」的不变量违反，让启动恢复反复失败进入死循环。
                # 这里统一按 failed 收口并写明原因；handler 已自行写入终态或
                # 中间态（queued/waiting_provider/downloading）时保持其状态不覆盖。
                if current is not None and current["status"] == "running":
                    error = "处理器未返回结果，任务按失败处理"
                    self.repository.fail(job_id, error)
                    self._propagate_dependency_failure(job_id, error)
                return
            result_mapping = result if isinstance(result, Mapping) else {}
            result_status = result_mapping.get("status")
            if result_status in {"failed", "partial_failed", "blocked"}:
                error = str(result_mapping.get("error") or result_status)
                if current is not None and current["status"] in NON_TERMINAL_STATUSES:
                    self.repository.fail(job_id, error)
                self._propagate_dependency_failure(job_id, error)
                return
            if result_status == "interrupted":
                err_msg = str(result_mapping.get("error") or result_status)
                if current is not None and current["status"] in NON_TERMINAL_STATUSES:
                    self.repository.interrupt(
                        job_id,
                        err_msg,
                    )
                # 刻意不传播依赖失败：interrupted 是可恢复状态（Provider 仍在生成、
                # 服务重启未确认提交等），不等同于 failed。若在这里把下游标记为
                # 失败，用户重试上游并成功后就无法把下游带回正轨（
                # _enqueue_ready_dependents 只扫描非终态 job，failed 下游永不复活）。
                # 下游保持 queued，由上游重试成功后的 _enqueue_ready_dependents 唤醒。
                return
            if result_status in {"queued", "waiting_provider", "downloading"}:
                current = self.repository.get(job_id)
                if current is not None and current["status"] == "running":
                    if result_status == "queued":
                        self.repository.requeue_for_recovery(
                            job_id,
                            expected_status="running",
                            message="任务依赖或 Provider 尚未完成，保持 queued",
                        )
                    else:
                        self.repository.set_status(job_id, result_status)
                return
            can_complete = current is not None and current["status"] not in {
                "completed",
                "failed",
                "cancelled",
                "interrupted",
            }
            if can_complete:
                completed = self.repository.complete(job_id, result or {})
                if completed.get("status") == "completed":
                    self._enqueue_ready_dependents(job_id)
        except Exception as exc:
            error = sanitize_error_message(exc) or str(exc)
            current = self.repository.get(job_id)
            did_fail = False
            if current is not None and current["status"] not in {
                "completed",
                "cancelled",
                "interrupted",
                "failed",
            }:
                self.repository.fail(job_id, error)
                did_fail = True
            elif current is not None and current["status"] == "failed":
                did_fail = True
            if did_fail:
                self._propagate_dependency_failure(job_id, error)

    @staticmethod
    def _dependency_ids(record: Mapping[str, Any]) -> list[str]:
        dependencies = record.get("depends_on")
        if not isinstance(dependencies, list | tuple):
            input_data = record.get("input_data")
            dependencies = (
                input_data.get("depends_on", [])
                if isinstance(input_data, Mapping)
                else []
            )
        return [str(value).strip() for value in dependencies if str(value).strip()]

    def _dependency_state(
        self,
        record: Mapping[str, Any],
        *,
        connection: Any | None = None,
    ) -> tuple[str, str | None]:
        """在 claim/execute 边界统一判断依赖是否可执行。"""
        pending = False
        for dependency_id in self._dependency_ids(record):
            dependency = self.repository.get(dependency_id, connection=connection)
            if dependency is None:
                return "failed", f"任务依赖不存在：{dependency_id}"
            status = str(dependency.get("status") or "")
            # interrupted 视为可恢复状态：保留下游 queued，等待上游重试成功后唤醒。
            if status in {"failed", "cancelled", "stale"}:
                return "failed", f"任务依赖未成功完成：{dependency_id}（{status}）"
            if status != "completed":
                pending = True
        return ("pending", None) if pending else ("ready", None)

    def _fail_dependency_blocked_job(
        self,
        record: Mapping[str, Any],
        message: str,
    ) -> bool:
        job_id = str(record.get("id") or "")
        if not job_id:
            return False
        sanitized = sanitize_error_message(message)
        try:
            now = utc_now()
            with self.repository.engine.begin() as connection:
                result = connection.execute(
                    update(job_table)
                    .where(
                        job_table.c.id == job_id,
                        job_table.c.status.in_(NON_TERMINAL_STATUSES),
                    )
                    .values(
                        status="failed",
                        error=sanitized,
                        message="任务因依赖失败而失败",
                        finished_at=now,
                        updated_at=now,
                    )
                )
                if result.rowcount != 1:
                    return False
                if record.get("job_type") == "compose_chapter":
                    connection.execute(
                        update(chapter_composition)
                        .where(
                            chapter_composition.c.job_id == job_id,
                            chapter_composition.c.status.in_(("pending", "processing")),
                        )
                        .values(
                            status="failed",
                            error=sanitized,
                            updated_at=now,
                        )
                    )
                else:
                    media_table = _MEDIA_TARGET_TABLES.get(
                        str(record.get("target_type") or "")
                    )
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
        except Exception:
            return False
        return True

    def propagate_dependency_failure(self, dependency_job_id: str, message: str) -> None:
        """公开的依赖失败传播入口（供 JobService.cancel 等外部状态转换调用）。"""
        self._propagate_dependency_failure(dependency_job_id, message)

    def _propagate_dependency_failure(self, dependency_job_id: str, message: str) -> None:
        """失败后立即安全失败直接及间接下游，避免等到下一次重启才汇总。"""
        # 在锁外做只读扫描与内存 BFS，避免全表扫描长时间阻塞 enqueue。
        snapshot = self.repository.list_non_terminal(include_dynamic=True)
        pending: list[tuple[str, str]] = [(dependency_job_id, message)]
        visited = {dependency_job_id}
        candidates: list[tuple[dict[str, Any], str]] = []
        while pending:
            failed_id, failed_message = pending.pop(0)
            for record in snapshot:
                child_id = str(record.get("id") or "")
                if not child_id or child_id in visited:
                    continue
                if failed_id not in self._dependency_ids(record):
                    continue
                child_message = f"任务依赖 {failed_id} 失败：{failed_message}"
                visited.add(child_id)
                candidates.append((record, child_message))
                pending.append((child_id, child_message))

        for record, child_message in candidates:
            self._fail_dependency_blocked_job(record, child_message)

    def _enqueue_ready_dependents(self, completed_job_id: str) -> None:
        """上游完成后唤醒依赖该任务的下游 Job。

        若下游此前因上游依赖失败被级联打上 failed 标记，上游重试成功后将其重新复活为 queued。
        """
        ready_ids: list[str] = []
        revived_records: list[dict[str, Any]] = []
        error_records: list[tuple[dict[str, Any], str]] = []
        # 扫描所有相关任务，包括 queued 以及曾因依赖失败被标记为 failed 的任务，
        # 必须通过 repository._decode 解码 depends_on_json / input_json。
        with self.repository.engine.connect() as conn:
            all_candidate_rows = conn.execute(
                select(job_table).where(job_table.c.status.in_(("queued", "failed")))
            ).all()
            all_candidates = [
                decoded
                for row in all_candidate_rows
                if (decoded := self.repository._decode(row)) is not None
            ]

        for record in all_candidates:
            if completed_job_id not in self._dependency_ids(record):
                continue
            dependency_state, dependency_error = self._dependency_state(record)
            if dependency_error is not None:
                if record.get("status") == "queued":
                    error_records.append((record, dependency_error))
            elif dependency_state == "ready":
                err_msg = str(record.get("error") or "")
                if record.get("status") == "failed" and err_msg.startswith("任务依赖"):
                    revived_records.append(record)
                elif record.get("status") == "queued":
                    ready_ids.append(str(record["id"]))
        for record in revived_records:
            try:
                child_id = str(record["id"])
                if record.get("job_type") == "compose_chapter":
                    chapter_id = record.get("chapter_id")
                    if not chapter_id:
                        continue
                    with self.repository.engine.begin() as connection:
                        other_active = connection.execute(
                            select(chapter_composition.c.id)
                            .where(
                                chapter_composition.c.chapter_id == chapter_id,
                                chapter_composition.c.job_id != child_id,
                                chapter_composition.c.status.in_(("pending", "processing")),
                            )
                            .limit(1)
                        ).first()
                        if other_active is not None:
                            continue
                        connection.execute(
                            update(chapter_composition)
                            .where(
                                chapter_composition.c.job_id == child_id,
                                chapter_composition.c.status == "failed",
                            )
                            .values(status="pending", error="", updated_at=utc_now())
                        )
                else:
                    media_table = _MEDIA_TARGET_TABLES.get(
                        str(record.get("target_type") or "")
                    )
                    target_id = record.get("target_id")
                    if media_table is not None and target_id:
                        with self.repository.engine.begin() as connection:
                            connection.execute(
                                update(media_table)
                                .where(
                                    media_table.c.id == target_id,
                                    media_table.c.status == "failed",
                                )
                                .values(status="queued", error="")
                            )
                # 将因依赖失败的下游重置为 queued 并入队调度
                self.repository.requeue_for_recovery(
                    child_id,
                    expected_status="failed",
                    message="上游依赖已重新执行成功，恢复排队",
                )
                self.enqueue(child_id)
            except Exception:
                continue

        for child_id in ready_ids:
            try:
                self.enqueue(child_id)
            except RuntimeError:
                # 关闭阶段不应把已经完成的上游 Job 改回失败。
                continue
        for record, dependency_error in error_records:
            try:
                if self._fail_dependency_blocked_job(record, dependency_error):
                    self._propagate_dependency_failure(
                        str(record["id"]), dependency_error
                    )
            except Exception:
                # shutdown 阶段数据库连接可能已 dispose，吞掉所有写库异常，
                # 避免把失败传播给其他仍在运行的任务。
                continue

    @staticmethod
    def _provider_kind(record: Mapping[str, Any]) -> str:
        kind = str(record.get("provider_kind") or "")
        if kind in {"text", "image", "video", "compose"}:
            return kind
        job_type = str(record.get("job_type") or "")
        # B-H2：合成 Job（provider_kind="compose"）使用独立线程池；
        # 未显式声明 provider_kind 的历史合成 Job 按 job_type 兜底路由。
        if "compose" in job_type:
            return "compose"
        if "video" in job_type:
            return "video"
        if any(token in job_type for token in ("image", "keyframe")):
            return "image"
        return "text"

    def active_job_ids(self) -> list[str]:
        with self._lock:
            return [job_id for job_id, future in self._futures.items() if not future.done()]

    @staticmethod
    def _run_async(coro: Awaitable[dict[str, Any] | None]) -> dict[str, Any] | None:
        """在线程中运行 async handler：使用独立事件循环。

        为什么不直接 ``asyncio.run``：
        - 每次 ``asyncio.run`` 都创建/销毁循环，httpx/aiohttp 内部持有的
          ``asyncio.AbstractEventLoop`` 引用会立刻失效，触发
          "Event loop is closed"。
        - ``asyncio.run`` 在已有循环的线程里会抛 ``RuntimeError``，未来如果
          runner 被 FastAPI lifespan 之类的现有循环调用就会炸。

        正确做法：每个 async handler 单独建一个 loop、用 ``run_until_complete``
        执行后 close。loop 句柄仅在执行期间有效，对外不暴露。
        """
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)  # type: ignore[return-value]
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    def wait(self, job_id: str, timeout: float | None = None) -> None:
        """等待一个已提交 Job 的执行 future，供同步测试/关闭流程使用。"""
        with self._lock:
            future = self._futures.get(job_id)
        if future is not None:
            future.result(timeout=timeout)

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        for executor in self._executors.values():
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)


job_runner = JobRunner()
