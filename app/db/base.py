"""Engine, declarative base, schema creation and append-only enforcement.

Append-only tables are protected twice:
1. In SQLite, BEFORE UPDATE / BEFORE DELETE triggers abort any change (covers raw SQL).
2. In the ORM, a before_flush hook rejects modified or deleted instances of models
   marked ``__append_only__ = True`` (fails early, with a clear error).
"""

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session


class Base(DeclarativeBase):
    pass


class AppendOnlyViolation(RuntimeError):
    pass


APPEND_ONLY_TABLES = ("audit_events", "classification_history", "prd_versions", "approvals")


def make_engine(url: str) -> Engine:
    kwargs: dict = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 5}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            # Let SQLAlchemy own transactions so SAVEPOINTs work (documented pysqlite workaround).
            dbapi_conn.isolation_level = None
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            if ":memory:" not in url:
                # WAL: readers never block the single writer (API, agent and scheduler share one file).
                cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn):
            conn.exec_driver_sql("BEGIN")

    return engine


def init_db(engine: Engine) -> None:
    from app.db import models  # noqa: F401  (registers tables)

    Base.metadata.create_all(engine)
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for table in APPEND_ONLY_TABLES:
                for op in ("UPDATE", "DELETE"):
                    conn.exec_driver_sql(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{op.lower()} "
                        f"BEFORE {op} ON {table} "
                        f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END;"
                    )


@event.listens_for(Session, "before_flush")
def _reject_append_only_changes(session: Session, _ctx, _instances) -> None:
    for obj in session.deleted:
        if getattr(obj, "__append_only__", False):
            raise AppendOnlyViolation(f"{type(obj).__tablename__} is append-only: delete refused")
    for obj in session.dirty:
        if getattr(obj, "__append_only__", False) and session.is_modified(obj, include_collections=False):
            raise AppendOnlyViolation(f"{type(obj).__tablename__} is append-only: update refused")
