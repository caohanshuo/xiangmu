# -*- coding: utf-8 -*-
"""SQLAlchemy 引擎 / 会话 / 事务边界 / 序号分配器。

设计要点
--------
1. **数据库无关**：连接串来自 ``config.DATABASE_URL``。
   - 本地零服务端验证： ``sqlite:///wine_shop.db``
   - 生产真库：        ``mysql+pymysql://user:pass@host:3306/wine_shop?charset=utf8mb4``
   除连接串外没有任何一行代码需要改动。
2. **SQLite 也要能扛并发**：pysqlite 默认是「延迟事务」，读-改-写并发会互相踩。
   这里关掉驱动的隐式事务并改为显式 ``BEGIN IMMEDIATE``，让每个事务一开始就拿写锁，
   语义上等价于 MySQL 的 ``SELECT ... FOR UPDATE`` 串行化，从而不会丢更新。
3. **``SELECT ... FOR UPDATE`` 的方言差异**：SQLAlchemy 的 SQLite 方言会把
   ``with_for_update()`` 静默忽略（不报错）；MySQL/MariaDB 上才真正下发行锁。
   SQLite 侧的并发安全由第 2 条的 ``BEGIN IMMEDIATE`` 保证。
"""
import threading
from contextvars import ContextVar

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import config

_engines = {}                       # type: dict[str, Engine]
_sessionmakers = {}                 # type: dict[str, sessionmaker]
_current_url = None                 # explicit test/migration override
_request_url = ContextVar("wine_request_database_url", default=None)
_lock = threading.RLock()


def _is_sqlite(url):
    """判断连接串是否指向 SQLite。"""
    return str(url).startswith("sqlite")


def _build_engine(url):
    """按方言差异构造 Engine。

    Args:
        url: SQLAlchemy 连接串。

    Returns:
        Engine: 已配置连接池与方言特化参数的引擎。
    """
    if _is_sqlite(url):
        engine = create_engine(
            url,
            echo=config.SQL_ECHO,
            future=True,
            pool_pre_ping=True,
            pool_recycle=config.DB_POOL_RECYCLE,
            pool_size=config.DB_POOL_SIZE,
            max_overflow=config.DB_MAX_OVERFLOW,
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def _sqlite_on_connect(dbapi_conn, _rec):
            """关掉 pysqlite 隐式事务 + 打开 WAL，为显式 BEGIN IMMEDIATE 铺路。"""
            dbapi_conn.isolation_level = None
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(engine, "begin")
        def _sqlite_on_begin(conn):
            """显式写事务：等价于 MySQL 行锁串行化，杜绝读-改-写丢更新。"""
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        return engine

    # MySQL / MariaDB（以及其它方言）
    return create_engine(
        url,
        echo=config.SQL_ECHO,
        future=True,
        pool_pre_ping=True,
        pool_recycle=config.DB_POOL_RECYCLE,
        pool_size=config.DB_POOL_SIZE,
        max_overflow=config.DB_MAX_OVERFLOW,
        isolation_level="READ COMMITTED",
    )


def configure(url):
    """（重新）指定连接串并重建引擎。仅测试脚本需要调用。

    Args:
        url: 新的 SQLAlchemy 连接串。
    """
    global _current_url
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
        _sessionmakers.clear()
        _current_url = url


def set_request_database(url):
    """Bind database URL to the current request/context and return reset token."""
    return _request_url.set(url)


def reset_request_database(token):
    """Restore the previous request database binding."""
    _request_url.reset(token)


def dispose_database(url):
    """Close and evict one cached engine (used by tenant lifecycle/tests)."""
    with _lock:
        engine = _engines.pop(url, None)
        _sessionmakers.pop(url, None)
        if engine is not None:
            engine.dispose()


def active_url():
    """Return the database URL selected for this context."""
    return _request_url.get() or _current_url or config.DATABASE_URL


def get_engine():
    """懒加载引擎单例。

    Returns:
        Engine: 全局唯一的 SQLAlchemy 引擎。
    """
    url = active_url()
    with _lock:
        if url not in _engines:
            engine = _build_engine(url)
            _engines[url] = engine
            _sessionmakers[url] = sessionmaker(
                bind=engine, autoflush=False, autocommit=False,
                expire_on_commit=False, future=True, class_=Session)
        return _engines[url]


def get_session():
    """创建一个新的 Session（调用方负责关闭）。

    Returns:
        Session: 全新的会话对象，不复用 identity map，避免读到陈旧快照。
    """
    url = active_url()
    get_engine()
    return _sessionmakers[url]()


class _SessionScope(object):
    """``with db.session_scope() as s:`` 的上下文管理器：提交 / 回滚 / 关闭。"""

    def __init__(self):
        self.session = None

    def __enter__(self):
        self.session = get_session()
        return self.session

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.session.commit()
            else:
                self.session.rollback()
        finally:
            self.session.close()
            self.session = None
        return False


def session_scope():
    """一次写操作 = 一个事务的标准边界。

    Returns:
        _SessionScope: 上下文管理器，正常退出提交、异常回滚、总是关闭。
    """
    return _SessionScope()


def create_all():
    """按 ORM 模型建表（DDL 的唯一真相来源，自动适配 sqlite / mysql）。"""
    import models
    models.Base.metadata.create_all(get_engine())


def ping():
    """健康检查。

    Returns:
        bool: 能成功执行 ``SELECT 1`` 返回 True，否则 False。
    """
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def dialect_name():
    """当前方言名（``sqlite`` / ``mysql``）。

    Returns:
        str: SQLAlchemy 方言名称。
    """
    return get_engine().dialect.name


# ---------------------------------------------------------------------------
# 业务序号分配器（复刻 max(x)+1 语义，且支持从 0 起、并发不重号）
# ---------------------------------------------------------------------------

#: 各业务序号的初始值。order_id / return_id / wine_sort 从 0 起，其余从 1 起。
SEQ_DEFAULTS = {
    "wine_sort": 0,
    "order_id": 0,
    "return_id": 0,
    "customer_id": 1,
    "staff_id": 1,
    "message_id": 1,
    "sale_draft_id": 1,
    "inventory_log_id": 1,
}


def _seq_row(session, name):
    """取（必要时创建）序号行，并在支持的方言上加行锁。

    Args:
        session: 活动会话。
        name: 序号名，见 ``SEQ_DEFAULTS``。

    Returns:
        models.IdSeq: 已加锁的序号行。
    """
    import models
    row = session.execute(
        select(models.IdSeq).where(models.IdSeq.seq_name == name).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        row = models.IdSeq(seq_name=name, next_val=SEQ_DEFAULTS.get(name, 1))
        session.add(row)
        session.flush()
    return row


def next_seq(session, name):
    """分配下一个业务序号（事务内，行锁）。

    Args:
        session: 活动会话（必须处于事务中）。
        name: 序号名。

    Returns:
        int: 本次分配到的序号。
    """
    row = _seq_row(session, name)
    val = int(row.next_val)
    row.next_val = val + 1
    session.flush()
    return val


def bump_seq(session, name, at_least):
    """把序号水位抬高到至少 ``at_least``（A 组整表写绕过分配器时用于兜底同步）。

    Args:
        session: 活动会话。
        name: 序号名。
        at_least: 期望的下一个可用值下限。
    """
    row = _seq_row(session, name)
    if int(row.next_val) < int(at_least):
        row.next_val = int(at_least)
        session.flush()


def reset_seq(session, name, value):
    """把序号水位强制设为 ``value``（迁移脚本 / 清库时用）。

    Args:
        session: 活动会话。
        name: 序号名。
        value: 目标下一个可用值。
    """
    row = _seq_row(session, name)
    row.next_val = int(value)
    session.flush()
