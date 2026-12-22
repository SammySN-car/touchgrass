"""HTTP layer: FastAPI routes over the game service.

Read-only routes get a connection-per-request via the ``get_conn``
dependency; deps and those handlers are ``async def`` so the sqlite3
connection is created and used on the event-loop thread (sqlite3 objects
are thread-bound).

The two routes that write and may call slow things (Ollama for flavor and
narration, CLIP for the vision gate) run their service call in the thread
pool with a connection opened inside that worker, so a slow or hung model
does not freeze every other request. ``_write_lock`` serialises them, which
keeps "check already judged -> insert verdict" and "issue today's quest"
atomic now that they no longer run one-at-a-time on the event loop.

The server never decides `passed` - that is the service/judge contract;
errors map ServiceError -> 409, ValueError -> 422.
"""
from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import db, ollama_client, service, state

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MAX_FILES = int(os.environ.get("GRASS_MAX_FILES", "20"))
MAX_UPLOAD_BYTES = int(float(os.environ.get("GRASS_MAX_UPLOAD_MB", "25")) * 1024 * 1024)

_write_lock = threading.Lock()


def _with_write_conn(fn, *args):
    """Run ``fn(conn, *args)`` under the write lock on a fresh connection.

    Called in a worker thread, so the connection never crosses threads.
    """
    with _write_lock:
        conn = db.connect()
        try:
            return fn(conn, *args)
        finally:
            conn.close()


async def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def _warm_vision_scorer() -> None:
    """Pre-load the CLIP scorer (~600MB) off the request path.

    Spawns a daemon thread and never joins, so startup (and the first
    rules-PASS HTTP request) does not block on the load; get_scorer() itself
    swallows load failures and memoizes them. Skipped when the vision tier is
    off. vision is imported lazily to keep app import cheap.
    """
    try:
        from app import judge, vision

        if judge.vision_enabled():
            threading.Thread(target=vision.get_scorer, daemon=True).start()
    except Exception:  # noqa: BLE001 - warm-up must never fail startup
        pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # idempotent, so a deleted/first-run DB self-heals
    _warm_vision_scorer()
    yield


app = FastAPI(title="SYSTEM://GRASS", lifespan=lifespan)


def _state_snapshot(conn, day_str: str) -> dict:
    quest = service.get_or_issue_today(conn, day_str)  # side effect: issue + demotion
    st = service.load_state(conn)  # after demotion so player reflects it
    verdict = None
    if quest is not None:
        row = conn.execute(
            "SELECT * FROM verdicts WHERE quest_id = ? ORDER BY id DESC LIMIT 1",
            (quest["id"],),
        ).fetchone()
        verdict = dict(row) if row is not None else None
    return {
        "player": {
            "xp": st.xp,
            "rank": state.RANKS[st.rank_index],
            "streak": st.streak,
        },
        "quest": quest,
        "verdict": verdict,
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


@app.get("/api/state")
async def read_state():
    day_str = datetime.now().date().isoformat()
    return await run_in_threadpool(_with_write_conn, _state_snapshot, day_str)


@app.post("/api/evidence")
async def post_evidence(
    quest_id: int = Form(...),
    captured_at: str = Form(...),
    files: list[UploadFile] = File(...),
):
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=413, detail=f"at most {MAX_FILES} files per submission")
    try:
        datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="captured_at must be ISO-8601") from None
    blobs = []
    for f in files:
        blob = await f.read(MAX_UPLOAD_BYTES + 1)
        if len(blob) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="file too large")
        if not blob:
            raise HTTPException(status_code=422, detail="empty file")
        blobs.append(blob)
    captured_ats = [captured_at] * len(blobs)  # v1: one client stamp per batch
    try:
        return await run_in_threadpool(
            _with_write_conn, service.submit_evidence, quest_id, blobs, captured_ats
        )
    except service.ServiceError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@app.get("/api/log")
async def read_log(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    passed: bool | None = None,
    conn=Depends(get_conn),
):
    return {
        "entries": service.get_log(conn, limit=limit, offset=offset, passed=passed),
        "total": service.count_log(conn, passed=passed),
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/stats")
async def read_stats(conn=Depends(get_conn)):
    return service.get_stats(conn)


@app.get("/api/quests/{quest_id}")
async def read_quest(quest_id: int, conn=Depends(get_conn)):
    try:
        return service.get_quest(conn, quest_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/api/health")
async def read_health():
    mock = ollama_client.mock_mode()
    ollama = ollama_client.reachable() if not mock else False
    return {"ollama": ollama, "mock": mock, "model": ollama_client.DEFAULT_MODEL}


@app.get("/")
async def root():
    """Serve the single-page frontend from the API origin (same-origin, no CORS)."""
    return RedirectResponse("/index.html")


# Mount static LAST so /api/* routes above take precedence.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
# Also expose index.html + assets at root-relative paths the page expects.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="frontend")
