from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_curves_for_run(run_id: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = fetch_all(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? ORDER BY segment_no",
            (run_id,),
        )
        if not rows:
            return rows
        final_no = max(int(r["segment_no"]) for r in rows)
        stress = _run_stress_status(conn, run_id)
        for row in rows:
            row["final_segment"] = int(row["segment_no"]) == final_no
            row["stress_checked_tubes"] = stress["stress_checked_tubes"]
            row["stress_required_tubes"] = stress["stress_required_tubes"]
            row["stress_fast_checked"] = stress["stress_fast_checked"]
            # 退火末段的降温须与这批管子的应力对上；应力未齐套则末段降温未联动。
            row["final_cooling_linked"] = bool(
                row["final_segment"]
                and stress["stress_fast_checked"]
                and int(row.get("fan_feedback_ok", 1)) == 1
                and row.get("segment_status") != "broken"
            )
        return rows
    finally:
        conn.close()


def _run_stress_status(conn, run_id: int) -> dict[str, Any]:
    lot = fetch_one(
        conn, "SELECT * FROM ship_lots WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,)
    )
    if not lot:
        return {"stress_required_tubes": 0, "stress_checked_tubes": 0, "stress_fast_checked": False}
    required = lot.get("out_tube_count")
    if required is None:
        required = lot.get("in_tube_count")
    required = int(required or 0)
    measured_row = fetch_one(
        conn, "SELECT COUNT(DISTINCT tube_no) AS c FROM stress_checks WHERE lot_id = ?", (lot["id"],)
    )
    measured = int(measured_row["c"]) if measured_row else 0
    return {
        "stress_required_tubes": required,
        "stress_checked_tubes": measured,
        "stress_fast_checked": required > 0 and measured >= required,
    }


def list_all_curves(limit: int = 100) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            """
            SELECT c.*, r.run_code, r.furnace_lane
            FROM anneal_curves c
            JOIN furnace_runs r ON r.id = c.run_id
            ORDER BY c.id DESC LIMIT ?
            """,
            (limit,),
        )
    finally:
        conn.close()


def upsert_segment(run_id: int, segment_no: int, payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        existing = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, segment_no),
        )
        if existing:
            conn.execute(
                "UPDATE anneal_curves SET hold_minutes=?, setpoint_celsius=?, cool_rate_c_per_min=?,"
                " segment_status=?, fan_feedback_ok=? WHERE id=?",
                (
                    int(payload["hold_minutes"]),
                    float(payload["setpoint_celsius"]),
                    float(payload["cool_rate_c_per_min"]),
                    payload.get("segment_status", existing["segment_status"]),
                    int(payload.get("fan_feedback_ok", existing["fan_feedback_ok"])),
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                "INSERT INTO anneal_curves (run_id, segment_no, hold_minutes, setpoint_celsius,"
                " cool_rate_c_per_min, segment_status, fan_feedback_ok) VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    segment_no,
                    int(payload["hold_minutes"]),
                    float(payload["setpoint_celsius"]),
                    float(payload["cool_rate_c_per_min"]),
                    payload.get("segment_status", "pending"),
                    int(payload.get("fan_feedback_ok", 1)),
                ),
            )
        conn.commit()
        row = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, segment_no),
        )
        return {"ok": True, "segment": row}
    finally:
        conn.close()


def activate_next_segment(run_id: int, current_segment: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        cur = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, current_segment),
        )
        if not cur:
            return {"ok": False, "reason": "当前段不存在"}
        cuts = run_cut_checks(
            "anneal_log",
            {"segment_status": cur["segment_status"], "fan_feedback_ok": cur["fan_feedback_ok"]},
        )
        if any(c.get("block") for c in cuts):
            return {"ok": False, "cuts": cuts}
        if not cur["fan_feedback_ok"]:
            return {"ok": False, "reason": "冷却风机反馈断禁开下一段程控"}
        if cur["segment_status"] == "broken":
            return {"ok": False, "reason": "退火曲线断点禁记入正式窑志"}
        conn.execute(
            "UPDATE anneal_curves SET segment_status = 'running' WHERE id = ?",
            (cur["id"],),
        )
        nxt = current_segment + 1
        nxt_row = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, nxt),
        )
        if nxt_row:
            conn.execute(
                "UPDATE anneal_curves SET segment_status = 'armed' WHERE id = ?",
                (nxt_row["id"],),
            )
        conn.commit()
        return {"ok": True, "next_segment": nxt if nxt_row else None}
    finally:
        conn.close()


def commit_segment_to_kiln_log(segment_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        seg = fetch_one(conn, "SELECT * FROM anneal_curves WHERE id = ?", (segment_id,))
        if not seg:
            return {"ok": False, "reason": "段不存在"}
        cuts = run_cut_checks("anneal_log", dict(seg))
        if any(c.get("block") for c in cuts):
            return {"ok": False, "cuts": cuts}
        if seg["segment_status"] == "broken":
            return {"ok": False, "reason": "断点段不得记入正式窑志"}
        conn.execute(
            "UPDATE anneal_curves SET logged_to_kiln = 1, segment_status = 'logged' WHERE id = ?",
            (segment_id,),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def curve_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        broken = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE segment_status = 'broken'")
        running = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE segment_status = 'running'")
        logged = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE logged_to_kiln = 1")
        return {
            "broken_segments": broken["c"] if broken else 0,
            "running_segments": running["c"] if running else 0,
            "logged_segments": logged["c"] if logged else 0,
        }
    finally:
        conn.close()