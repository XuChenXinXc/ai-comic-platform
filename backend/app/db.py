from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event, func, insert, select
from sqlalchemy.pool import StaticPool

from app.config import BACKEND_DIR, get_settings
from app.models.tables import api_provider, metadata


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def check_foreign_keys(engine: Engine) -> list[dict[str, Any]]:
    """迁移前后调用的外键完整性检查：返回 PRAGMA foreign_key_check 的违规行。

    空列表表示无违规；调用方在迁移前后各跑一次并对比，保证迁移没有引入
    新的外键断裂。只读查询，不持有写事务。
    """
    from sqlalchemy import text

    with engine.connect() as connection:
        rows = connection.execute(text("PRAGMA foreign_key_check")).mappings().all()
        return [dict(row) for row in rows]


def begin_immediate(connection: Any) -> None:
    """在 dbapi 层发 BEGIN IMMEDIATE（复用 runner.py:110 入队模式）。

    适用：短写事务开头需要立即拿写锁、避免 SHARED→RESERVED 升级撞 BUSY 的场景。
    调用方需自行 COMMIT/ROLLBACK；BUSY 重试由 short_write_tx 统一处理。
    """
    try:
        dbapi_connection = connection.connection.dbapi_connection
    except AttributeError:
        dbapi_connection = connection.connection.driver_connection
    dbapi_connection.execute("BEGIN IMMEDIATE")


def short_write_tx(engine: Engine, work: Any, *, retries: int = 5) -> Any:
    """短写事务 + BUSY 重试：work(connection) 内只做短事务写，不做网络/文件 IO。

    SQLITE_BUSY（database is locked）时指数退避重试，耗尽后原样抛出。
    """
    import sqlite3 as _sqlite3
    import time as _time

    from sqlalchemy.exc import OperationalError

    last_error: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            with engine.begin() as connection:
                return work(connection)
        except OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            last_error = exc
            _time.sleep(min(0.05 * (2**attempt), 0.8))
        except _sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            last_error = exc
            _time.sleep(min(0.05 * (2**attempt), 0.8))
    assert last_error is not None
    raise last_error


def _configure_sqlite(dbapi_connection: Any, _connection_record: Any) -> None:
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


def _on_sqlite_begin(conn: Any) -> None:
    """当连接开启事务时，仅在非嵌套且非只读事务上下文下尝试优化锁模式。

    SQLite 不支持两个并发连接同时执行 BEGIN IMMEDIATE，且全量全局拦截会导致纯读连接发生嵌套锁死。
    因此保持 SQLAlchemy 默认的 autocommit/autobegin 机制，对于需要防死锁的高并发入队/状态抢占，
    由各业务层显式使用 BEGIN IMMEDIATE（如 runner.py）。
    """
    pass


def _ensure_sqlite_parent(database_url: str) -> None:
    prefix = "sqlite:///"
    if not database_url.startswith(prefix) or database_url.endswith(":memory:"):
        return
    database_path = Path(database_url.removeprefix(prefix))
    database_path.parent.mkdir(parents=True, exist_ok=True)


def create_database_engine(database_url: str) -> Engine:
    _ensure_sqlite_parent(database_url)
    options: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        options["connect_args"] = {"check_same_thread": False, "timeout": 5}
        if database_url.endswith(":memory:"):
            options["poolclass"] = StaticPool
    engine = create_engine(database_url, **options)
    if database_url.startswith("sqlite"):
        event.listen(engine, "connect", _configure_sqlite)
        event.listen(engine, "begin", _on_sqlite_begin)
    return engine


class Database:
    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = database_url or get_settings().database_url
        self.engine = create_database_engine(self.database_url)

    def create_all(self) -> None:
        metadata.create_all(self.engine)

    def seed_mock_providers(self) -> None:
        now = utc_now()
        provider_specs = (
            ("mock-text", "text", "Mock 文字", "mock"),
            ("mock-image", "image", "Mock 图片", "mock"),
            ("mock-video", "video", "Mock 视频", "mock"),
        )
        with self.engine.begin() as connection:
            for provider_id, kind, name, adapter in provider_specs:
                exists = connection.scalar(
                    select(func.count())
                    .select_from(api_provider)
                    .where(api_provider.c.id == provider_id)
                )
                if exists:
                    continue
                has_default = connection.scalar(
                    select(func.count())
                    .select_from(api_provider)
                    .where(
                        api_provider.c.kind == kind,
                        api_provider.c.is_default == 1,
                    )
                )
                connection.execute(
                    insert(api_provider).values(
                        id=provider_id,
                        kind=kind,
                        name=name,
                        adapter=adapter,
                        base_url="",
                        api_key_env="",
                        model=f"mock-{kind}",
                        params_json=json.dumps({}, ensure_ascii=False),
                        timeout_sec=120,
                        max_retries=0,
                        enabled=1,
                        is_default=0 if has_default else 1,
                        created_at=now,
                        updated_at=now,
                    )
                )

    def initialize(self, *, seed_mock_providers: bool = True) -> None:
        self.create_all()
        if seed_mock_providers:
            self.seed_mock_providers()

    def dispose(self) -> None:
        self.engine.dispose()


db = Database()


def get_database() -> Database:
    return db


def get_engine() -> Engine:
    return db.engine


def get_db() -> Database:
    return db


def migrate_schema(database: Database | None = None) -> Database:
    current = database or db
    alembic_config = Config()
    alembic_config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    alembic_config.set_main_option("prepend_sys_path", str(BACKEND_DIR))
    alembic_config.set_main_option("path_separator", "os")
    # 迁移前后各跑一次外键检查：before 快照存量违规，after 对比不得新增。
    before_violations: list[dict[str, Any]] = []
    try:
        before_violations = check_foreign_keys(current.engine)
    except Exception:
        before_violations = []
    with current.engine.connect() as connection:
        is_sqlite = connection.dialect.name == "sqlite"
        if is_sqlite:
            # SQLite 的 batch migration 需要重建被外键引用的表；
            # 约束在迁移事务外暂时关闭，完成后立即恢复。
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
        try:
            alembic_config.attributes["connection"] = connection
            alembic_config.attributes["sqlite_foreign_keys_disabled"] = is_sqlite
            command.upgrade(alembic_config, "head")
        finally:
            if is_sqlite:
                # PRAGMA foreign_keys 在 SQLite 真实事务内是 no-op。迁移执行过 DML/DDL
                # 后失败时连接会停在未提交事务上，此时直接发 PRAGMA 会被静默忽略，
                # 外键保持关闭并随连接回到连接池被后续请求复用，因此先结束事务，
                # 然后把连接标为 invalid，避免被回收到连接池。
                if connection.in_transaction():
                    connection.rollback()
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                connection.commit()
            # 标记非内存连接失效，下一次 engine.connect() 从池取新连接；
            # SQLite 内存库（StaticPool）失效连接会销毁内存表，跳过 invalidate。
            db_target = str(current.engine.url.database or "")
            if db_target not in {"", ":memory:"} and not db_target.startswith("file::memory"):
                connection.invalidate()
    try:
        after_violations = check_foreign_keys(current.engine)
    except Exception:
        after_violations = []
    before_keys = {(item.get("table"), item.get("rowid")) for item in before_violations}
    new_violations = [
        item
        for item in after_violations
        if (item.get("table"), item.get("rowid")) not in before_keys
    ]
    if new_violations:
        raise RuntimeError(f"迁移后新增外键违规：{new_violations[:5]}")
    return current


def init_db(
    *,
    seed_mock_providers: bool = True,
    database: Database | None = None,
) -> Database:
    current = migrate_schema(database)
    if seed_mock_providers:
        current.seed_mock_providers()
    return current
