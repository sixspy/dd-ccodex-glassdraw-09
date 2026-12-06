from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_gauges(kiln_slot: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        if kiln_slot:
            return fetch_all(
                conn,
                "SELECT * FROM wall_gauges WHERE kiln_slot_code = ? ORDER BY id DESC",
                (kiln_slot,),
            )
        return fetch_all(conn, "SELECT * FROM wall_gauges ORDER BY id DESC LIMIT 200")
    finally:
        conn.close()


def record_gauge_reading(
    sample_tube_no: str,
    kiln_slot_code: str,
    measured_mm: float | None,
    gauge_ok: bool,
    inspector_id: int,
) -> dict[str, Any]:
    ctx = {
        "gauge_reading_ok": 1 if gauge_ok else 0,
        "kiln_mismatch": 0,
    }
    if not gauge_ok and measured_mm is not None:
        return {"ok": False, "reason": "测厚仪空读禁用估算壁厚顶替"}
    cuts = run_cut_checks("gauge_read", ctx)
    if any(c.get("block") for c in cuts):
        return {"ok": False, "cuts": cuts}
    conn = get_connection()
    try:
        slot = fetch_one(conn, "SELECT slot_code FROM kiln_slots WHERE slot_code = ?", (kiln_slot_code,))
        if not slot:
            ctx["kiln_mismatch"] = 1
            cuts2 = run_cut_checks("gauge_read", ctx)
            if any(c.get("block") for c in cuts2):
                return {"ok": False, "reason": "样管号跨窑错挂致错源检定"}
    finally:
        conn.close()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO wall_gauges (sample_tube_no, kiln_slot_code, measured_mm, gauge_reading_ok,"
            " sample_returned, inspected_at, inspector_id, remark) VALUES (?,?,?,?,?,?,?,?)",
            (
                sample_tube_no,
                kiln_slot_code,
                measured_mm,
                1 if gauge_ok else 0,
                0,
                _utc_now(),
                inspector_id,
                "",
            ),
        )
        conn.commit()
        row = fetch_one(conn, "SELECT * FROM wall_gauges WHERE id = last_insert_rowid()")
        return {"ok": True, "gauge": row}
    finally:
        conn.close()


def mark_sample_returned(gauge_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        conn.execute("UPDATE wall_gauges SET sample_returned = 1 WHERE id = ?", (gauge_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def joint_inspection_summary() -> dict[str, Any]:
    conn = get_connection()
    try:
        pending = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0")
        bad = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE gauge_reading_ok = 0")
        avg = fetch_one(
            conn,
            "SELECT AVG(measured_mm) AS a FROM wall_gauges WHERE measured_mm IS NOT NULL",
        )
        complete = 0
        missing_stress = 0
        for lot in fetch_all(conn, "SELECT * FROM ship_lots"):
            status = _lot_stress_status(conn, lot)
            if status["wall_checked"] and status["stress_fast_checked"]:
                complete += 1
            elif status["wall_checked"]:
                missing_stress += 1
        return {
            "pending_samples": pending["c"] if pending else 0,
            "bad_reads": bad["c"] if bad else 0,
            "avg_wall_mm": round(avg["a"], 3) if avg and avg["a"] else None,
            # 壁厚有数不能代替应力兆帕，两栏要同时在，缺应力仍不算联检完成。
            "joint_complete_lots": complete,
            "lots_missing_stress": missing_stress,
        }
    finally:
        conn.close()


def gauge_table_enriched() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = list_gauges()
        enrich: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row["kiln_slot_code"] not in enrich:
                enrich[row["kiln_slot_code"]] = _slot_stress_status(conn, row["kiln_slot_code"])
        for row in rows:
            stress = enrich.get(row["kiln_slot_code"], _EMPTY_STATUS)
            wall_ok = (
                bool(int(row.get("gauge_reading_ok", 0)))
                and bool(int(row.get("sample_returned", 0)))
                and row.get("measured_mm") is not None
            )
            row["stress_checked_tubes"] = stress["stress_checked_tubes"]
            row["stress_required_tubes"] = stress["stress_required_tubes"]
            row["stress_fast_checked"] = stress["stress_fast_checked"]
            row["joint_inspection_ok"] = bool(wall_ok and stress["stress_fast_checked"])
            row["status_label"] = _status_label(row)
        return rows
    finally:
        conn.close()


_EMPTY_STATUS = {
    "wall_checked": False,
    "stress_required_tubes": 0,
    "stress_checked_tubes": 0,
    "stress_fast_checked": False,
}


def _slot_lot(conn, slot_code: str) -> dict[str, Any] | None:
    slot = fetch_one(conn, "SELECT id FROM kiln_slots WHERE slot_code = ?", (slot_code,))
    if not slot:
        return None
    lot = fetch_one(
        conn, "SELECT * FROM ship_lots WHERE slot_id = ? ORDER BY id DESC LIMIT 1", (slot["id"],)
    )
    return lot


def _stress_measure_count(conn, lot_id: int) -> int:
    row = fetch_one(conn, "SELECT COUNT(DISTINCT tube_no) AS c FROM stress_checks WHERE lot_id = ?", (lot_id,))
    return int(row["c"]) if row else 0


def _required_tubes(lot: dict[str, Any]) -> int:
    value = lot.get("out_tube_count")
    if value is None:
        value = lot.get("in_tube_count")
    return int(value or 0)


def _slot_stress_status(conn, slot_code: str) -> dict[str, Any]:
    lot = _slot_lot(conn, slot_code)
    if not lot:
        return dict(_EMPTY_STATUS)
    measured = _stress_measure_count(conn, lot["id"])
    required = _required_tubes(lot)
    return {
        "wall_checked": False,
        "stress_required_tubes": required,
        "stress_checked_tubes": measured,
        "stress_fast_checked": required > 0 and measured >= required,
    }


def _lot_stress_status(conn, lot: dict[str, Any]) -> dict[str, Any]:
    slot = fetch_one(conn, "SELECT slot_code FROM kiln_slots WHERE id = ?", (lot.get("slot_id"),))
    wall_checked = False
    if slot:
        gauges = fetch_all(conn, "SELECT * FROM wall_gauges WHERE kiln_slot_code = ?", (slot["slot_code"],))
        wall_checked = any(
            int(g.get("sample_returned", 0)) == 1
            and int(g.get("gauge_reading_ok", 1)) == 1
            and g.get("measured_mm") is not None
            for g in gauges
        )
    measured = _stress_measure_count(conn, lot["id"])
    required = _required_tubes(lot)
    return {
        "wall_checked": wall_checked,
        "stress_required_tubes": required,
        "stress_checked_tubes": measured,
        "stress_fast_checked": required > 0 and measured >= required,
    }


def _status_label(row: dict[str, Any]) -> str:
    if not row.get("gauge_reading_ok"):
        return "空读待复测"
    if not row.get("sample_returned"):
        return "样未回"
    if row.get("measured_mm") is None:
        return "缺壁厚"
    mm = float(row["measured_mm"])
    if mm < 0.8 or mm > 2.2:
        return "超差"
    # 壁厚齐了但应力兆帕没齐 —— 联检未完成。
    if not row.get("stress_fast_checked"):
        return "缺应力联检"
    return "联检合格"