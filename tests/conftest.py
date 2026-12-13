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


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Tests must never reach a real LLM: drop the key and refuse non-loopback connections."""
    import socket

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(scope="session")
def sandbox_clone(tmp_path_factory):
    """A seeded clone of the sandbox at the scenario baseline (bugs present). Never the working sandbox."""
    import subprocess
    import sys

    from app.config import get_settings

    target = tmp_path_factory.mktemp("sandbox") / "sandbox_app"
    src = get_settings().sandbox_path
    subprocess.run(["git", "-c", "core.longpaths=true", "clone", "-q", str(src), str(target)], check=True)
    subprocess.run(["git", "-C", str(target), "checkout", "-q", "scenario-baseline"], check=True)
    subprocess.run([sys.executable, "-m", "collections_api.seed"], cwd=target, check=True, capture_output=True)
    return target
