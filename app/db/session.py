"""Process-wide engine and session factory."""

from collections.abc import Iterator

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.base import init_db, make_engine

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None


def configure(url: str | None = None) -> sessionmaker[Session]:
    global _engine, _factory
    _engine = make_engine(url or get_settings().database_url)
    init_db(_engine)
    _factory = sessionmaker(_engine, expire_on_commit=False)
    return _factory


def session_factory() -> sessionmaker[Session]:
    return _factory or configure()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    session = session_factory()()
    try:
        yield session
    finally:
        session.close()
