"""Game service: orchestrates daily quests, evidence, judging, and player state.

The only layer that writes player state. Buffered (late) submits share the
exact same code path as in-session ones — the server cannot tell them apart.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from app import state, quests, judge, images

log = logging.getLogger(__name__)

EVIDENCE_DIR = Path(__file__).resolve().parent.parent / "evidence"


class ServiceError(Exception):
    """Domain rejection the API maps to HTTP (currently 409)."""


def load_state(conn) -> state.PlayerState:
    row = conn.execute("SELECT * FROM player WHERE id = 1").fetchone()
    return state.PlayerState(
        xp=row["xp"],
        rank_index=row["rank_index"],
        streak=row["streak"],
        last_pass_day=(
            date.fromisoformat(row["last_pass_day"]) if row["last_pass_day"] else None
        ),
    )


def save_state(conn, st: state.PlayerState) -> None:
    conn.execute(
        "UPDATE player SET xp = ?, rank_index = ?, streak = ?, last_pass_day = ?"
        " WHERE id = 1",
        (
            st.xp,
            st.rank_index,
            st.streak,
            st.last_pass_day.isoformat() if st.last_pass_day else None,
        ),
    )


def _events_list(events: list[state.Event]) -> list[dict]:
    return [{"kind": e.kind, "detail": e.detail} for e in events]


def _insert_verdict(
    conn,
    quest_id: int,
    passed: bool,
    xp_delta: int,
    before: state.PlayerState,
    after: state.PlayerState,
    line: str,
    flavor: str,
    model_used: str,
    events: list[state.Event],
) -> None:
    conn.execute(
        "INSERT INTO verdicts (quest_id, passed, xp_delta, rank_before,"
        " rank_after, streak_after, line, flavor, model_used, events_json,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            quest_id,
            int(passed),
            xp_delta,
            state.RANKS[before.rank_index],
            state.RANKS[after.rank_index],
            after.streak,
            line,
            flavor,
            model_used,
            json.dumps(_events_list(events)),
            datetime.now().isoformat(timespec="seconds"),
        ),
    )


def get_or_issue_today(conn, day: str) -> dict:
    """Issue the quest for ``day`` (idempotent), demoting for an unjudged
    yesterday first — but only when today's quest does not yet exist."""
    today_exists = conn.execute(
        "SELECT id FROM quests WHERE day = ?", (day,)
    ).fetchone()
    if today_exists is None:
        yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        yrow = conn.execute(
            "SELECT id FROM quests WHERE day = ?", (yesterday,)
        ).fetchone()
        if yrow is not None:
            judged = conn.execute(
                "SELECT id FROM verdicts WHERE quest_id = ?", (yrow["id"],)
            ).fetchone()
            if judged is None:
                old = load_state(conn)
                st2, events = state.apply_ignore(old)
                save_state(conn, st2)
                _insert_verdict(
                    conn, yrow["id"], False, 0, old, st2,
                    "No evidence. The System noted this.", "", "rules", events,
                )
                conn.commit()
    return quests.issue_quest_for_day(conn, day)


def submit_evidence(
    conn,
    quest_id: int,
    files: list[bytes],
    captured_ats: list[str],
    now: datetime | None = None,
) -> dict:
    """Adjudicate a submission atomically: one commit at the end, rollback on
    any error. ``ValueError`` from ``images.compress_jpeg`` propagates (the
    API maps it to 422); an already-judged quest raises ``ServiceError`` (409)."""
    try:
        row = conn.execute("SELECT * FROM quests WHERE id = ?", (quest_id,)).fetchone()
        if row is None:
            raise ServiceError("quest not found")
        quest = dict(row)
        already = conn.execute(
            "SELECT id FROM verdicts WHERE quest_id = ?", (quest_id,)
        ).fetchone()
        if already is not None:
            raise ServiceError("already adjudicated")
        EVIDENCE_DIR.mkdir(exist_ok=True)
        meta: list[dict] = []
        jpgs: list[bytes] = []
        for i, (blob, cap) in enumerate(zip(files, captured_ats, strict=True)):
            jpg = images.compress_jpeg(blob)
            path = EVIDENCE_DIR / f"{quest_id:04d}_{i:02d}.jpg"
            path.write_bytes(jpg)
            conn.execute(
                "INSERT INTO evidence (quest_id, path, captured_at, uploaded_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    quest_id,
                    str(path),
                    cap,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            meta.append({"captured_at": cap, "size": len(jpg)})
            jpgs.append(jpg)
        verdict = judge.rules_verdict(
            meta, quest["target_count"], quest["issued_at"], quest["deadline_hour"],
            now=now,
        )
        passed = bool(verdict["passed"])
        if passed and judge.vision_enabled():
            from app import vision
            scorer = vision.get_scorer()
            if scorer is not None:
                v_passed, v_reason = judge.vision_gate(quest, jpgs, scorer)
                if not v_passed:
                    passed = False
                    log.warning(
                        "vision gate downgraded quest %s to FAIL: %s",
                        quest_id,
                        v_reason,
                    )
        line, model_used = judge.narrate(quest, meta, passed)
        st = load_state(conn)
        if passed:
            st2, events = state.apply_pass(
                st, quest["xp_reward"], date.fromisoformat(quest["day"])
            )
        else:
            st2, events = state.apply_fail(st)
        xp_delta = st2.xp - st.xp
        save_state(conn, st2)
        _insert_verdict(
            conn, quest_id, passed, xp_delta, st, st2,
            line, quest.get("flavor", ""), model_used, events,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "passed": passed,
        "line": line,
        "model_used": model_used,
        "xp_delta": xp_delta,
        "rank_before": state.RANKS[st.rank_index],
        "rank_after": state.RANKS[st2.rank_index],
        "streak": st2.streak,
        "events": _events_list(events),
        "flavor": quest.get("flavor", ""),
    }


def _log_filter(passed: bool | None) -> tuple[str, tuple]:
    if passed is None:
        return "", ()
    return " WHERE v.passed = ?", (int(passed),)


def get_log(
    conn, limit: int = 50, offset: int = 0, passed: bool | None = None
) -> list[dict]:
    """Newest-first verdict history; ``passed`` filters to PASS or FAIL rows."""
    where, args = _log_filter(passed)
    rows = conn.execute(
        "SELECT q.day AS quest_day, q.title, v.passed, v.xp_delta, v.line,"
        " v.model_used, v.created_at"
        " FROM verdicts v JOIN quests q ON q.id = v.quest_id"
        f"{where} ORDER BY v.id DESC LIMIT ? OFFSET ?",
        (*args, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def count_log(conn, passed: bool | None = None) -> int:
    where, args = _log_filter(passed)
    return conn.execute(
        f"SELECT COUNT(*) FROM verdicts v{where}", args
    ).fetchone()[0]


def get_stats(conn) -> dict:
    """Lifetime totals plus progress toward the next rank."""
    row = conn.execute(
        "SELECT COUNT(*) AS judged,"
        " COALESCE(SUM(passed = 1), 0) AS passed,"
        " COALESCE(SUM(passed = 0 AND model_used = 'rules'), 0) AS ignored,"
        " COALESCE(MAX(streak_after), 0) AS best_streak"
        " FROM verdicts"
    ).fetchone()
    st = load_state(conn)
    judged, passed = row["judged"], row["passed"]
    next_idx = st.rank_index + 1
    has_next = next_idx < len(state.RANKS)
    return {
        "quests_issued": conn.execute("SELECT COUNT(*) FROM quests").fetchone()[0],
        "judged": judged,
        "passed": passed,
        "failed": judged - passed - row["ignored"],
        "ignored": row["ignored"],
        "pass_rate": round(passed / judged, 3) if judged else None,
        "best_streak": row["best_streak"],
        "current_streak": st.streak,
        "xp": st.xp,
        "rank": st.rank,
        "next_rank": state.RANKS[next_idx] if has_next else None,
        "xp_to_next_rank": (
            max(0, state.THRESHOLDS[next_idx] - st.xp) if has_next else None
        ),
    }


def get_quest(conn, quest_id: int) -> dict:
    """One quest with its verdict (or None) and evidence count."""
    row = conn.execute("SELECT * FROM quests WHERE id = ?", (quest_id,)).fetchone()
    if row is None:
        raise LookupError("quest not found")
    verdict = conn.execute(
        "SELECT * FROM verdicts WHERE quest_id = ? ORDER BY id DESC LIMIT 1",
        (quest_id,),
    ).fetchone()
    evidence_count = conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE quest_id = ?", (quest_id,)
    ).fetchone()[0]
    return {
        "quest": dict(row),
        "verdict": dict(verdict) if verdict is not None else None,
        "evidence_count": evidence_count,
    }
