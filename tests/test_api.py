import io
import os

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app.db as db
import app.ollama_client as ollama_client
import app.service as service


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Isolate on a temp database (env + DB_PATH), mock Ollama, redirect
    evidence writes, then build the FastAPI test client."""
    db_file = tmp_path / "t.db"
    monkeypatch.setenv("GRASS_DB", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setenv("GRASS_MOCK", "1")  # no network in tests
    monkeypatch.setattr(service, "EVIDENCE_DIR", tmp_path / "evidence")
    db.init_db()
    from app.main import app

    return TestClient(app)


def tiny_jpeg(size=(120, 120)) -> bytes:
    """High-entropy RGB image so the compressed JPEG clears the 3000-byte floor."""
    img = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def submit(client, quest_id, captured_at, blob=None):
    if blob is None:
        blob = tiny_jpeg()
    return client.post(
        "/api/evidence",
        data={"quest_id": str(quest_id), "captured_at": captured_at},
        files=[("files", ("photo.jpg", blob, "image/jpeg"))],
    )


def test_state_issues_quest_and_returns_player(client):
    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert body["player"]["xp"] == 0
    assert body["player"]["rank"] == "F"
    assert body["player"]["streak"] == 0
    quest = body["quest"]
    assert quest is not None
    assert quest["title"]
    assert quest["objective"]
    assert quest["target_count"] >= 1
    assert body["verdict"] is None
    assert body["server_time"]


def test_state_idempotent_same_day(client):
    first = client.get("/api/state").json()["quest"]["id"]
    second = client.get("/api/state").json()["quest"]["id"]
    assert first == second


def test_evidence_submit_happy_path(client):
    body = client.get("/api/state").json()
    quest = body["quest"]
    r = submit(client, quest["id"], quest["issued_at"])
    assert r.status_code == 200
    payload = r.json()
    assert isinstance(payload["passed"], bool)
    assert payload["line"]
    assert isinstance(payload["xp_delta"], int)
    assert payload["rank_before"] == "F"
    assert payload["rank_after"] == "F"
    assert isinstance(payload["streak"], int)
    assert isinstance(payload["events"], list)
    assert "flavor" in payload


def test_evidence_double_submit_409(client):
    body = client.get("/api/state").json()
    quest = body["quest"]
    assert submit(client, quest["id"], quest["issued_at"]).status_code == 200
    r2 = submit(client, quest["id"], quest["issued_at"])
    assert r2.status_code == 409
    assert "already adjudicated" in r2.json()["detail"]


def test_evidence_undecodable_422(client):
    body = client.get("/api/state").json()
    quest = body["quest"]
    r = submit(client, quest["id"], quest["issued_at"], blob=b"garbage")
    assert r.status_code == 422


def test_log_endpoint(client):
    body = client.get("/api/state").json()
    quest = body["quest"]
    assert submit(client, quest["id"], quest["issued_at"]).status_code == 200
    r = client.get("/api/log")
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert len(entries) >= 1
    assert set(entries[0]) == {
        "quest_day", "title", "passed", "xp_delta", "line", "model_used", "created_at",
    }
    assert entries[0]["quest_day"] == quest["day"]


def test_health_mock(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {
        "ollama": False, "mock": True, "model": ollama_client.DEFAULT_MODEL,
    }


def test_log_pagination_and_filter(client):
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        conn = db.connect()
        try:
            service.get_or_issue_today(conn, day)
        finally:
            conn.close()
    # Days 1 and 2 were never judged, so issuing day 3 recorded one ignore verdict
    # for day 2 and day 2's issuance recorded one for day 1.
    body = client.get("/api/log", params={"limit": 1}).json()
    assert body["total"] == 2
    assert body["limit"] == 1 and body["offset"] == 0
    assert len(body["entries"]) == 1
    assert body["entries"][0]["quest_day"] == "2026-01-02"
    page2 = client.get("/api/log", params={"limit": 1, "offset": 1}).json()
    assert page2["entries"][0]["quest_day"] == "2026-01-01"
    assert client.get("/api/log", params={"passed": "true"}).json()["total"] == 0
    assert client.get("/api/log", params={"passed": "false"}).json()["total"] == 2


def test_log_rejects_bad_paging(client):
    assert client.get("/api/log", params={"limit": 0}).status_code == 422
    assert client.get("/api/log", params={"limit": 500}).status_code == 422
    assert client.get("/api/log", params={"offset": -1}).status_code == 422


def test_stats_fresh_player(client):
    body = client.get("/api/stats").json()
    assert body["judged"] == 0
    assert body["pass_rate"] is None
    assert body["rank"] == "F"
    assert body["next_rank"] == "E"
    assert body["xp_to_next_rank"] == 100


def test_stats_counts_verdicts(client):
    quest = client.get("/api/state").json()["quest"]
    payload = submit(client, quest["id"], quest["issued_at"]).json()
    body = client.get("/api/stats").json()
    assert body["quests_issued"] == 1
    assert body["judged"] == 1
    assert body["passed"] + body["failed"] == 1
    assert body["passed"] == int(payload["passed"])
    assert body["ignored"] == 0


def test_quest_detail(client):
    quest = client.get("/api/state").json()["quest"]
    body = client.get(f"/api/quests/{quest['id']}").json()
    assert body["quest"]["id"] == quest["id"]
    assert body["verdict"] is None
    assert body["evidence_count"] == 0
    submit(client, quest["id"], quest["issued_at"])
    body = client.get(f"/api/quests/{quest['id']}").json()
    assert body["verdict"] is not None
    assert body["evidence_count"] == 1


def test_quest_detail_404(client):
    r = client.get("/api/quests/9999")
    assert r.status_code == 404
    assert r.json()["detail"] == "quest not found"


def test_evidence_rejects_bad_captured_at(client):
    quest = client.get("/api/state").json()["quest"]
    r = submit(client, quest["id"], "yesterday-ish")
    assert r.status_code == 422


def test_evidence_rejects_empty_file(client):
    quest = client.get("/api/state").json()["quest"]
    r = submit(client, quest["id"], quest["issued_at"], blob=b"")
    assert r.status_code == 422


def test_evidence_rejects_too_many_files(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "MAX_FILES", 1)
    quest = client.get("/api/state").json()["quest"]
    blob = tiny_jpeg()
    r = client.post(
        "/api/evidence",
        data={"quest_id": str(quest["id"]), "captured_at": quest["issued_at"]},
        files=[("files", ("a.jpg", blob, "image/jpeg")), ("files", ("b.jpg", blob, "image/jpeg"))],
    )
    assert r.status_code == 413


def test_evidence_rejects_oversized_file(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 100)
    quest = client.get("/api/state").json()["quest"]
    r = submit(client, quest["id"], quest["issued_at"])
    assert r.status_code == 413


def _concurrently(*requests):
    """Fire ASGI requests at the app together; return responses in order."""
    import asyncio

    import httpx

    from app.main import app

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
            return await asyncio.gather(*(r(ac) for r in requests))

    return asyncio.run(go())


def test_slow_narration_does_not_block_other_requests(client, monkeypatch):
    # narrate() can wait minutes on a hung Ollama; it used to run on the
    # event loop, freezing /api/health and every page load meanwhile.
    import time

    import app.judge as judge

    quest = client.get("/api/state").json()["quest"]
    done = []

    def slow_narrate(*_a, **_k):
        time.sleep(1.0)
        return ("slow line", "canned")

    monkeypatch.setattr(judge, "narrate", slow_narrate)

    async def post(ac):
        r = await ac.post(
            "/api/evidence",
            data={"quest_id": str(quest["id"]), "captured_at": quest["issued_at"]},
            files=[("files", ("p.jpg", tiny_jpeg(), "image/jpeg"))],
        )
        done.append("evidence")
        return r

    async def health(ac):
        import asyncio

        await asyncio.sleep(0.2)  # let the submit start first
        r = await ac.get("/api/health")
        done.append("health")
        return r

    ev, h = _concurrently(post, health)
    assert ev.status_code == 200 and h.status_code == 200
    assert done == ["health", "evidence"]


def test_concurrent_double_submit_judges_once(client):
    quest = client.get("/api/state").json()["quest"]

    def post(ac):
        return ac.post(
            "/api/evidence",
            data={"quest_id": str(quest["id"]), "captured_at": quest["issued_at"]},
            files=[("files", ("p.jpg", tiny_jpeg(), "image/jpeg"))],
        )

    codes = sorted(r.status_code for r in _concurrently(post, post))
    assert codes == [200, 409]
    stats = client.get("/api/stats").json()
    assert stats["judged"] == 1
