"""glassdraw-09 · 批次 S-09 缺应力夹具与共用断言辅助。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.db.connection import fetch_one, get_connection

NOW = "2026-12-06T00:00:00Z"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_s09_missing_stress() -> dict[str, Any]:
    """复现缺陷：S-09 出窑 80 支，应力未测，合格章已盖，看板已加合格数。"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO furnace_runs (run_code, furnace_lane, target_celsius, actual_peak_celsius,"
            " draw_speed_mm_min, batch_status, opened_at, operator_id, notes)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("FR-S09", "一号线", 1210.0, 1215.0, 14.0, "active", NOW, 1, "批次 S-09"),
        )
        run_id = _last_id(conn, "furnace_runs")
        conn.execute(
            "INSERT INTO kiln_slots (slot_code, zone, capacity_tubes, occupied_count, cooling_lane)"
            " VALUES (?,?,?,?,?)",
            ("K-S09", "退火一段", 120, 80, 0),
        )
        slot_id = _last_id(conn, "kiln_slots")
        conn.execute(
            "INSERT INTO anneal_curves (run_id, segment_no, hold_minutes, setpoint_celsius,"
            " cool_rate_c_per_min, segment_status, fan_feedback_ok, logged_to_kiln)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (run_id, 1, 30, 520.0, 0.6, "logged", 1, 1),
        )
        conn.execute(
            "INSERT INTO anneal_curves (run_id, segment_no, hold_minutes, setpoint_celsius,"
            " cool_rate_c_per_min, segment_status, fan_feedback_ok, logged_to_kiln)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (run_id, 2, 20, 420.0, 0.3, "running", 1, 0),
        )
        conn.execute(
            "INSERT INTO wall_gauges (sample_tube_no, kiln_slot_code, measured_mm, gauge_reading_ok,"
            " sample_returned, inspected_at, inspector_id, remark)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("ST-S09-01", "K-S09", 1.41, 1, 1, NOW, 2, "壁厚联检已回"),
        )
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("S-09", run_id, slot_id, 80, 80, 0, 1, 0, "hold", "stamped", NOW),
        )
        lot_id = _last_id(conn, "ship_lots")
        # 章已盖、应力兆帕为空、无快测记录 —— 正是缺陷现场：
        # stress_stamps 有盖章时间，但 stress_mpa 为 NULL（有章无兆帕）。
        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?,?,?,?,?)",
            (lot_id, None, 1, NOW, 2),
        )
        conn.commit()
        return {"run_id": run_id, "slot_id": slot_id, "lot_id": lot_id, "tubes": 80}
    finally:
        conn.close()


def seed_clean_s09_lot(measured_tubes: int = 0) -> dict[str, Any]:
    """未盖章、可按支补快测的干净 S-09 批次。"""
    fixture = seed_s09_missing_stress()
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE kiln_slots SET occupied_count = 80 WHERE id = ?", (fixture["slot_id"],)
        )
        conn.execute(
            "UPDATE ship_lots SET stamp_applied = 0, ship_status = 'in_kiln', stress_checked = 0"
            " WHERE id = ?",
            (fixture["lot_id"],),
        )
        conn.execute("DELETE FROM stress_stamps WHERE lot_id = ?", (fixture["lot_id"],))
        conn.commit()
        if measured_tubes:
            record_tubes(fixture["lot_id"], measured_tubes, stress_mpa=71.5)
        return fixture
    finally:
        conn.close()


def record_tubes(lot_id: int, count: int, stress_mpa: float = 71.5, prefix: str = "S-09") -> list[str]:
    """直接写库：为前 count 支登记快测（用于构造已测 / 部分已测夹具）。"""
    conn = get_connection()
    try:
        tube_nos = [f"{prefix}-{i:03d}" for i in range(1, count + 1)]
        for tube in tube_nos:
            conn.execute(
                "INSERT OR REPLACE INTO stress_checks (lot_id, tube_no, stress_mpa, checked_at)"
                " VALUES (?,?,?,?)",
                (lot_id, tube, stress_mpa, NOW),
            )
        conn.execute(
            "UPDATE ship_lots SET stress_checked = ? WHERE id = ?",
            (1 if count >= 80 else 0, lot_id),
        )
        conn.commit()
        return tube_nos
    finally:
        conn.close()


def lot_row(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
    finally:
        conn.close()


def stamp_rows(lot_id: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM stress_stamps WHERE lot_id = ?", (lot_id,)
        ).fetchall()]
    finally:
        conn.close()


def stress_measure_rows(lot_id: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM stress_checks WHERE lot_id = ?", (lot_id,)
        ).fetchall()]
    finally:
        conn.close()


def shadow_rows(lot_id: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM shadow_holds WHERE lot_id = ?", (lot_id,)
        ).fetchall()]
    finally:
        conn.close()


def slot_row(slot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
    finally:
        conn.close()


def _last_id(conn, table: str) -> int:
    return int(conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0])
