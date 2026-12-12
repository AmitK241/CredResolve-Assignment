import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import init_db, make_engine
from app.db.models import Request, User
from app.db.session import get_session


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory) -> Session:
    s = session_factory()
    yield s
    s.close()


@pytest.fixture
def users(session) -> dict[str, User]:
    out = {}
    for role in ("requester", "product_manager", "engineer", "approver", "admin"):
        u = User(name=f"{role} user", role=role)
        session.add(u)
        out[role] = u
    session.commit()
    return out


@pytest.fixture
def make_request(session, users):
    def _make(text="The collection dashboard is showing incorrect numbers.", status="NEW") -> Request:
        req = Request(requester_id=users["requester"].id, raw_text=text, status=status)
        session.add(req)
        session.commit()
        return req

    return _make


@pytest.fixture
def api_client(session_factory):
    from app.api.main import create_app

    app = create_app()

    def _override():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_session] = _override
    return TestClient(app)
