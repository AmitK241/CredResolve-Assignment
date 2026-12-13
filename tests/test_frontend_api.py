"""Tests for the minimal frontend API endpoints."""

from fastapi.testclient import TestClient

from app.db.demo import ensure_demo_users


def _client(session, api_client) -> TestClient:
    # api_client serves the per-test database (conftest), never the real app.db.
    ensure_demo_users(session)
    return api_client


def test_read_endpoints_and_safety_guard(session, api_client):
    c = _client(session, api_client)
    h = {"X-User-Id": "1"}

    sm_res = c.get("/api/state-machine", headers=h)
    assert sm_res.status_code == 200
    assert "NEW" in sm_res.json()["states"]

    eval_res = c.get("/api/evals/latest", headers=h)
    assert eval_res.status_code == 200
    assert len(eval_res.json()["cases"]) == 9

    lim_res = c.get("/api/docs/limitations", headers=h)
    assert lim_res.status_code == 200
    assert "PRD generation" in lim_res.json()["markdown"]

    trav = c.get("/api/safety/check-path", params={"path": "../.env"}, headers=h)
    assert trav.status_code == 200 and trav.json()["allowed"] is False

    secret = c.get("/api/safety/check-path", params={"path": ".env"}, headers=h)
    assert secret.status_code == 200 and secret.json()["allowed"] is False


def test_offline_chat_and_timeline(session, api_client):
    c = _client(session, api_client)
    h = {"X-User-Id": "1"}

    req = c.post("/api/requests", json={"raw_text": "We need AI to improve agent productivity."}, headers=h)
    assert req.status_code == 201
    rid = req.json()["id"]

    msg1 = c.post(f"/api/requests/{rid}/messages", json={"text": "We need AI to improve agent productivity."}, headers=h)
    assert msg1.status_code == 200
    data1 = msg1.json()
    assert data1["mode"] == "replay"
    assert data1["request"]["status"] == "GATHERING"
    assert data1["reply"]

    tl = c.get(f"/api/requests/{rid}/timeline", headers={"X-User-Id": "5"})
    assert tl.status_code == 200
    assert tl.json()["append_only"] is True
    assert any(e["action"] == "llm_call" for e in tl.json()["events"])



def test_init_demo_creates_one_user_per_role(tmp_path, monkeypatch, capsys):
    import app.db.session as db_session
    from app.cli import main

    # init-demo reconfigures the global engine; restore it after the test.
    monkeypatch.setattr(db_session, "_engine", db_session._engine)
    monkeypatch.setattr(db_session, "_factory", db_session._factory)

    url = f"sqlite:///{tmp_path / 'ui.db'}"
    assert main(["init-demo", "--db", url]) == 0
    assert main(["init-demo", "--db", url]) == 0  # idempotent: no duplicate users
    out = capsys.readouterr().out
    for role in ("requester", "product_manager", "engineer", "approver", "admin"):
        assert f"({role})" in out
    assert out.count("X-User-Id") == 10
