from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

# 正确性口径：本批次要么走「正放行」、要么走「影子待检匣」原子升正，
# 两条写路径只留一条，不得混用；出窑行已放行时影子匣不得同时躺着同一批。
RELEASED_STATUSES = ("stamped", "released")

# 出窑盖章场景只用这两道切口；合格章未盖前应力栏禁预填 属应力登记场景。
_STAMP_CUTS = ("壁厚样未回禁盖出窑合格章", "出窑缺应力快测联检")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _begin(conn: sqlite3.Connection) -> None:
    """拿写锁再读，保证盖章与应力补录/影子升正串行，不出现双放行。"""
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")


def list_lots(status: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = """
        SELECT l.*, s.slot_code, r.run_code
        FROM ship_lots l
        LEFT JOIN kiln_slots s ON s.id = l.slot_id
        LEFT JOIN furnace_runs r ON r.id = l.run_id
        """
        if status:
            return fetch_all(conn, sql + " WHERE l.ship_status = ? ORDER BY l.id DESC", (status,))
        return fetch_all(conn, sql + " ORDER BY l.id DESC LIMIT 200")
    finally:
        conn.close()


def list_slots() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(conn, "SELECT * FROM kiln_slots ORDER BY slot_code")
    finally:
        conn.close()


def occupy_slot(slot_id: int, delta: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
        if not row:
            return {"ok": False, "reason": "窑位不存在"}
        new_count = int(row["occupied_count"]) + delta
        if new_count < 0 or new_count > int(row["capacity_tubes"]):
            return {"ok": False, "reason": "占用超出容量"}
        conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, slot_id))
        conn.commit()
        return {"ok": True, "occupied_count": new_count}
    finally:
        conn.close()


def create_ship_lot(payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        code = payload.get("lot_code") or _next_lot_code(conn)
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                code,
                payload.get("run_id"),
                payload.get("slot_id"),
                int(payload["in_tube_count"]),
                payload.get("out_tube_count"),
                0,
                0,
                int(payload.get("trial_batch", 0)),
                payload.get("retail_tag", "hold"),
                "in_kiln",
                _utc_now(),
            ),
        )
        conn.commit()
        return {"ok": True, "lot": fetch_one(conn, "SELECT * FROM ship_lots WHERE lot_code = ?", (code,))}
    finally:
        conn.close()


def align_out_count(lot_id: int, out_count: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    ctx = {"count_mismatch": 1 if int(lot["in_tube_count"]) != out_count else 0}
    cuts = run_cut_checks("ship_lot", {**ctx, "wrong_ship_flag": lot.get("wrong_ship_flag", 0)})
    if any(c.get("block") for c in cuts if c.get("cut") == "入窑支数与出窑支数须同笔对齐"):
        return {"ok": False, "reason": "入窑支数与出窑支数须同笔对齐", "cuts": cuts}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET out_tube_count = ?, updated_at = ? WHERE id = ?",
            (out_count, _utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True, "lot": _get_lot(lot_id)}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 甲写法：应力快测与出窑放行绑进同一数据库事务；缺快测整笔撤回，正式出窑行零改。
# ---------------------------------------------------------------------------
def apply_pass_stamp(lot_id: int, stress_mpa: float, stamper_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        _begin(conn)
        lot = _fetch_lot(conn, lot_id)
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}
        if int(lot.get("stamp_applied", 0)):
            conn.rollback()
            return {"ok": False, "reason": "出窑已放行，不得重复盖章，正放行行零改"}
        if _active_shadow(conn, lot_id):
            conn.rollback()
            return {"ok": False, "reason": "已进影子待检匣，不得再走正放行"}
        if stress_mpa is None or float(stress_mpa) <= 0:
            conn.rollback()
            return {"ok": False, "reason": "应力兆帕为空，不得盖章"}

        status = _lot_status(conn, lot)
        # 退火末段的降温须与这批管子的应力对上；风机反馈断则不得放行。
        if status["final_segment"] and not int(status["final_segment"].get("fan_feedback_ok", 1)):
            conn.rollback()
            return {"ok": False, "reason": "退火末段降温风机反馈断，末段与应力未对上"}
        if status["final_segment"] and status["final_segment"].get("segment_status") == "broken":
            conn.rollback()
            return {"ok": False, "reason": "退火末段为断点，末段与应力未对上"}

        ctx = {
            "sample_returned": 0 if status["wall_pending"] else 1,
            "stress_checked_tubes": status["stress_checked_tubes"],
            "stress_required_tubes": status["stress_required_tubes"],
            "stamp_applied": 0,
        }
        cuts = run_cut_checks("ship_stamp", ctx)
        blocking = [
            c for c in cuts
            if c.get("block") and c.get("cut") in _STAMP_CUTS
        ]
        if blocking:
            conn.rollback()
            return {"ok": False, "cuts": blocking,
                    "reason": blocking[0].get("message") or "出窑缺应力快测联检"}

        now = _utc_now()
        _write_release(conn, lot, stress_mpa, stamper_id, now)
        conn.commit()
        return {"ok": True, "stress_checked_tubes": status["stress_checked_tubes"]}
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return {"ok": False, "reason": f"写冲突，请重试：{exc}"}
    finally:
        conn.close()


def _write_release(conn: sqlite3.Connection, lot: dict[str, Any], stress_mpa: float,
                   stamper_id: int, now: str) -> None:
    """正放行一笔事务：章行 + 出窑行 + 窑位腾出一并落库。"""
    required = _required_tubes(lot)
    conn.execute(
        "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
        " VALUES (?,?,?,?,?)",
        (lot["id"], stress_mpa, 0, now, stamper_id),
    )
    conn.execute(
        "UPDATE ship_lots SET stamp_applied = 1, stress_checked = 1, ship_status = 'stamped',"
        " updated_at = ? WHERE id = ?",
        (now, lot["id"]),
    )
    conn.execute(
        "UPDATE shadow_holds SET active = 0 WHERE lot_id = ? AND active = 1", (lot["id"],)
    )
    _free_slot(conn, lot, required)


# ---------------------------------------------------------------------------
# 乙写法：缺快测的放行先入影子待检匣；快测齐套才原子升正放行。
# ---------------------------------------------------------------------------
def hold_in_shadow(lot_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        _begin(conn)
        lot = _fetch_lot(conn, lot_id)
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}
        if int(lot.get("stamp_applied", 0)):
            conn.rollback()
            return {"ok": False, "reason": "出窑行已放行，影子待检匣不得再躺同一批"}
        if _active_shadow(conn, lot_id):
            conn.rollback()
            return {"ok": False, "reason": "该批已在影子待检匣，不得重复入匣"}
        if str(lot.get("ship_status")) == "pending_release":
            conn.rollback()
            return {"ok": False, "reason": "该批已在影子待检匣，不得重复入匣"}
        conn.execute(
            "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, created_at)"
            " VALUES (?,?,?,?,?)",
            (lot_id, "缺应力快测·影子待检", _required_tubes(lot), 1, _utc_now()),
        )
        conn.execute(
            "UPDATE ship_lots SET ship_status = 'pending_release', updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True, "ship_status": "pending_release"}
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return {"ok": False, "reason": f"写冲突，请重试：{exc}"}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 应力快测逐支登记；影子待检匣内齐套时在同一事务里原子升正放行。
# ---------------------------------------------------------------------------
def record_stress_check(lot_id: int, stress_mpa: float, tube_no: str) -> dict[str, Any]:
    if not tube_no or not str(tube_no).strip():
        return {"ok": False, "reason": "须逐支登记样管号，不能抽一支代替整批"}
    if stress_mpa is None or float(stress_mpa) <= 0:
        return {"ok": False, "reason": "应力兆帕为空，不得登记"}
    conn = get_connection()
    try:
        _begin(conn)
        lot = _fetch_lot(conn, lot_id)
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}
        if int(lot.get("stamp_applied", 0)):
            conn.rollback()
            return {"ok": False, "reason": "出窑已放行，应力已封存，不得补录"}
        now = _utc_now()
        conn.execute(
            "INSERT INTO stress_checks (lot_id, tube_no, stress_mpa, checked_at)"
            " VALUES (?,?,?,?) ON CONFLICT(lot_id, tube_no)"
            " DO UPDATE SET stress_mpa = excluded.stress_mpa, checked_at = excluded.checked_at",
            (lot_id, str(tube_no).strip(), float(stress_mpa), now),
        )
        measured = _stress_measure_count(conn, lot_id)
        required = _required_tubes(lot)
        complete = required > 0 and measured >= required
        conn.execute(
            "UPDATE ship_lots SET stress_checked = ?, updated_at = ? WHERE id = ?",
            (1 if complete else 0, now, lot_id),
        )
        promoted = False
        if complete and _active_shadow(conn, lot_id):
            status = _lot_status(conn, lot)
            if status["wall_pending"] == 0 and _final_cooling_ok(status["final_segment"]):
                _write_release(conn, lot, float(stress_mpa), None, now)
                promoted = True
            # 条件未齐（壁厚样未回 / 末段降温未对上）则继续留在影子待检匣。
        result: dict[str, Any] = {
            "ok": True,
            "stress_checked_tubes": measured,
            "stress_required_tubes": required,
            "stress_fast_checked": complete,
            "promoted": promoted,
        }
        if promoted:
            result["ship_status"] = "stamped"
        elif _active_shadow(conn, lot_id):
            result["ship_status"] = "pending_release"
        conn.commit()
        return result
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return {"ok": False, "reason": f"写冲突，请重试：{exc}"}
    finally:
        conn.close()


def wrong_ship_disposition(lot_id: int, mode: str) -> dict[str, Any]:
    if mode not in ("return_truck", "shadow_hold"):
        return {"ok": False, "reason": "须整车退回或影子扣留择一"}
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET wrong_ship_flag = 1, disposition = ?, ship_status = ?, updated_at = ?"
            " WHERE id = ?",
            (mode, "returned" if mode == "return_truck" else "shadow", _utc_now(), lot_id),
        )
        if mode == "shadow_hold":
            conn.execute(
                "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, created_at)"
                " VALUES (?,?,?,?,?)",
                (lot_id, "错发管影子扣留", lot.get("out_tube_count") or lot["in_tube_count"], 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def set_retail_tag(lot_id: int, tag: str) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    trial = int(lot.get("trial_batch", 0))
    if trial and tag == "retail":
        cuts = run_cut_checks("ship_lot", {"trial_retail_mismatch": 1})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "试拉批次被库页标成量产可售"}
    conn = get_connection()
    try:
        conn.execute("UPDATE ship_lots SET retail_tag = ?, updated_at = ? WHERE id = ?", (tag, _utc_now(), lot_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 出窑合格页 / 总览看板：三红分属三处，各自按真实应力栏说话。
# ---------------------------------------------------------------------------
def lot_detail(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT l.*, s.slot_code, r.run_code
            FROM ship_lots l
            LEFT JOIN kiln_slots s ON s.id = l.slot_id
            LEFT JOIN furnace_runs r ON r.id = l.run_id
            WHERE l.id = ?
            """,
            (lot_id,),
        ).fetchone()
        if not row:
            return None
        lot = dict(row)
        status = _lot_status(conn, lot)
        stamp_row = _stamp_row(conn, lot_id)
        stamp_mpa = stamp_row["stress_mpa"] if stamp_row else None
        holds = _active_shadow_rows(conn, lot_id)
        joint = status["wall_checked"] and status["stress_fast_checked"]
        if int(lot.get("stamp_applied", 0)) and (
            not status["stress_fast_checked"] or stamp_mpa is None
        ):
            pass_state = "stamped_missing_stress"
            pass_label = "已盖章·缺应力联检"
        elif holds:
            pass_state = "shadow_pending"
            pass_label = "影子待检匣·应力未齐套"
        elif int(lot.get("stamp_applied", 0)) and status["stress_fast_checked"] and stamp_mpa is not None:
            pass_state = "released"
            pass_label = "已放行·联检齐全"
        elif joint:
            pass_state = "ready_release"
            pass_label = "联检齐全·待盖章"
        else:
            pass_state = "pending_stress"
            pass_label = "应力未齐·不得放行"
        return {
            "id": lot["id"],
            "lot_code": lot.get("lot_code"),
            "run_id": lot.get("run_id"),
            "slot_code": lot.get("slot_code"),
            "out_tube_count": lot.get("out_tube_count"),
            "in_tube_count": lot.get("in_tube_count"),
            "wall_mm": status["wall_mm"],
            "wall_checked": status["wall_checked"],
            "wall_pending": status["wall_pending"],
            "stress_mpa": stamp_mpa,
            "stress_checked_tubes": status["stress_checked_tubes"],
            "stress_required_tubes": status["stress_required_tubes"],
            "stress_fast_checked": status["stress_fast_checked"],
            "joint_inspection_ok": joint,
            "stamp_applied": bool(int(lot.get("stamp_applied", 0))),
            "ship_status": lot.get("ship_status"),
            "pass_state": pass_state,
            "pass_label": pass_label,
            "shadow_hold_active": bool(holds),
        }
    finally:
        conn.close()


def shipping_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        stamped = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE stamp_applied = 1")
        in_kiln = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'in_kiln'")
        slots = fetch_all(conn, "SELECT slot_code, occupied_count, capacity_tubes FROM kiln_slots")
        # 合格数只有在应力齐套且有兆帕时才加一笔；有章无兆帕/空应力不算合格。
        qualified = _count_released_with_stress(conn)
        missing = _count_stamped_missing_stress(conn)
        pending = fetch_one(
            conn,
            "SELECT COUNT(DISTINCT lot_id) AS c FROM shadow_holds WHERE active = 1",
        )
        return {
            "stamped_lots": stamped["c"] if stamped else 0,
            "qualified_lots": qualified,
            "missing_stress_stamped_lots": missing,
            "shadow_pending_lots": pending["c"] if pending else 0,
            "in_kiln_lots": in_kiln["c"] if in_kiln else 0,
            "slots": slots,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _required_tubes(lot: dict[str, Any]) -> int:
    value = lot.get("out_tube_count")
    if value is None:
        value = lot.get("in_tube_count")
    return int(value or 0)


def _stress_measure_count(conn: sqlite3.Connection, lot_id: int) -> int:
    row = fetch_one(conn, "SELECT COUNT(DISTINCT tube_no) AS c FROM stress_checks WHERE lot_id = ?", (lot_id,))
    return int(row["c"]) if row else 0


def _stamp_row(conn: sqlite3.Connection, lot_id: int) -> dict[str, Any] | None:
    return fetch_one(conn, "SELECT * FROM stress_stamps WHERE lot_id = ? ORDER BY id DESC LIMIT 1", (lot_id,))


def _active_shadow(conn: sqlite3.Connection, lot_id: int) -> bool:
    row = fetch_one(conn, "SELECT id FROM shadow_holds WHERE lot_id = ? AND active = 1 LIMIT 1", (lot_id,))
    return row is not None


def _active_shadow_rows(conn: sqlite3.Connection, lot_id: int) -> list[dict[str, Any]]:
    return fetch_all(conn, "SELECT * FROM shadow_holds WHERE lot_id = ? AND active = 1", (lot_id,))


def _final_segment(conn: sqlite3.Connection, run_id: int | None) -> dict[str, Any] | None:
    if not run_id:
        return None
    return fetch_one(
        conn, "SELECT * FROM anneal_curves WHERE run_id = ? ORDER BY segment_no DESC LIMIT 1", (run_id,)
    )


def _final_cooling_ok(final_segment: dict[str, Any] | None) -> bool:
    if not final_segment:
        return True
    return int(final_segment.get("fan_feedback_ok", 1)) == 1 and final_segment.get("segment_status") != "broken"


def _slot_row(conn: sqlite3.Connection, lot: dict[str, Any]) -> dict[str, Any] | None:
    if not lot.get("slot_id"):
        return None
    return fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (lot["slot_id"],))


def _wall_stats(conn: sqlite3.Connection, lot: dict[str, Any]) -> dict[str, Any]:
    slot = _slot_row(conn, lot)
    if not slot:
        return {"wall_mm": None, "wall_checked": False, "wall_pending": 0}
    rows = fetch_all(
        conn, "SELECT * FROM wall_gauges WHERE kiln_slot_code = ? ORDER BY id", (slot["slot_code"],)
    )
    pending = sum(1 for r in rows if not int(r.get("sample_returned", 0)))
    mm = None
    checked = False
    for r in rows:
        measured = r.get("measured_mm")
        ok = int(r.get("gauge_reading_ok", 1)) == 1
        returned = int(r.get("sample_returned", 0)) == 1
        if measured is not None:
            mm = float(measured)
        if ok and returned and measured is not None:
            checked = True
    return {"wall_mm": mm, "wall_checked": checked, "wall_pending": pending}


def _lot_status(conn: sqlite3.Connection, lot: dict[str, Any]) -> dict[str, Any]:
    required = _required_tubes(lot)
    measured = _stress_measure_count(conn, lot["id"])
    wall = _wall_stats(conn, lot)
    return {
        "stress_required_tubes": required,
        "stress_checked_tubes": measured,
        "stress_fast_checked": required > 0 and measured >= required,
        "final_segment": _final_segment(conn, lot.get("run_id")),
        **wall,
    }


def _free_slot(conn: sqlite3.Connection, lot: dict[str, Any], required: int) -> None:
    slot = _slot_row(conn, lot)
    if not slot:
        return
    remaining = max(0, int(slot["occupied_count"]) - int(required))
    conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (remaining, slot["id"]))


def _count_released_with_stress(conn: sqlite3.Connection) -> int:
    rows = fetch_all(conn, "SELECT id FROM ship_lots WHERE stamp_applied = 1")
    count = 0
    for row in rows:
        stamp = _stamp_row(conn, row["id"])
        if stamp and stamp.get("stress_mpa") is not None:
            count += 1
    return count


def _count_stamped_missing_stress(conn: sqlite3.Connection) -> int:
    rows = fetch_all(conn, "SELECT * FROM ship_lots WHERE stamp_applied = 1")
    count = 0
    for lot in rows:
        stamp = _stamp_row(conn, lot["id"])
        if stamp is None or stamp.get("stress_mpa") is None or not int(lot.get("stress_checked", 0)):
            count += 1
    return count


def _get_lot(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return _fetch_lot(conn, lot_id)
    finally:
        conn.close()


def _fetch_lot(conn: sqlite3.Connection, lot_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone()
    return dict(row) if row is not None else None


def _next_lot_code(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) AS c FROM ship_lots")
    n = int(cur.fetchone()["c"]) + 1
    return f"LOT-{datetime.now().strftime('%Y%m%d')}-{n:04d}"
