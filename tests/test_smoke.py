from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = str(ROOT / "data" / "test_glassdraw.db")

os.environ["GLASSDRAW_DB"] = TEST_DB

if TEST_DB and Path(TEST_DB).exists():
    Path(TEST_DB).unlink()

from backend.db.connection import init_database  # noqa: E402
from backend.main import app  # noqa: E402
from backend.stubs.registry import all_cut_names

init_database(force_seed=True)

client = TestClient(app)


def _login() -> str:
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200
    return r.json()["token"]


def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["service"] == "glassdraw"


def test_login_fail():
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "wrong"})
    assert r.status_code == 401


def test_furnace_runs_authed():
    token = _login()
    r = client.get("/api/v1/furnace/runs", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert len(r.json()["items"]) >= 1


def test_wizard_validate_low_temp():
    token = _login()
    r = client.post(
        "/api/v1/furnace/wizard/validate",
        headers={"Authorization": f"Bearer {token}"},
        json={"step": 2, "payload": {"target_celsius": 1100}},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False


def test_anneal_curves():
    token = _login()
    r = client.get("/api/v1/anneal/runs/1/curves", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert len(r.json()["items"]) >= 1


def test_gauges_list():
    token = _login()
    r = client.get("/api/v1/gauges/wall", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert any(row.get("status_label") for row in r.json()["items"])


def test_shipping_slots():
    token = _login()
    r = client.get("/api/v1/shipping/slots", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert len(r.json()["items"]) >= 2


def test_mutex_slot_acquire():
    token = _login()
    r = client.post(
        "/api/v1/mutex/slot/acquire",
        headers={"Authorization": f"Bearer {token}"},
        json={"slot_code": "K-A01", "ttl_seconds": 60},
    )
    assert r.status_code == 200
    assert r.json().get("token")


def test_cut_stubs_count():
    assert len(all_cut_names()) == 15


def test_index_html():
    r = client.get("/")
    assert r.status_code == 200
    assert "玻璃拉管退火台" in r.text

# ---------------------------------------------------------------------------
# glassdraw-09 · 出窑缺应力快测联检（主链路）
# ---------------------------------------------------------------------------
def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_login()}"}


def _create_fixture_lot_stamped_missing_stress() -> int:
    """S-09：80 支出窑，应力未测，章已盖、兆帕为空。"""
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("S-09", 1, 1, 80, 80, 0, 1, 0, "hold", "stamped", "2026-12-06T00:00:00Z"),
        )
        lot_id = int(conn.execute("SELECT MAX(id) FROM ship_lots").fetchone()[0])
        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?,?,?,?,?)",
            (lot_id, None, 1, "2026-12-06T00:00:00Z", 2),
        )
        conn.commit()
        return lot_id
    finally:
        conn.close()


def _create_fixture_lot_clean() -> int:
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        # 隔离本测试批次专用的干净窑位（无待回壁厚样），避免沿用种子里待回样的挂车。
        conn.execute(
            "INSERT INTO kiln_slots (slot_code, zone, capacity_tubes, occupied_count, cooling_lane)"
            " VALUES (?,?,?,?,?)",
            ("K-S09-T", "退火一段", 120, 80, 0),
        )
        slot_id = int(conn.execute("SELECT MAX(id) FROM kiln_slots").fetchone()[0])
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("S-09-CLEAN", 1, slot_id, 80, 80, 0, 0, 0, "hold", "in_kiln", "2026-12-06T00:00:00Z"),
        )
        conn.commit()
        return int(conn.execute("SELECT MAX(id) FROM ship_lots").fetchone()[0])
    finally:
        conn.close()


def _stress_tubes(lot_id: int, n: int) -> None:
    for i in range(1, n + 1):
        r = client.post(
            f"/api/v1/shipping/lots/{lot_id}/stress",
            headers=_auth(),
            json={"stress_mpa": 71.0, "tube_no": f"S-09-{i:03d}"},
        )
        assert r.status_code == 200, r.text


def test_missing_stress_page_and_dashboard_agree():
    lot_id = _create_fixture_lot_stamped_missing_stress()
    detail = client.get(f"/api/v1/shipping/lots/{lot_id}", headers=_auth()).json()
    assert detail["stress_mpa"] is None
    assert detail["stress_fast_checked"] is False
    assert detail["joint_inspection_ok"] is False
    assert detail["pass_state"] == "stamped_missing_stress"
    stats = client.get("/api/v1/shipping/stats", headers=_auth()).json()
    assert stats["qualified_lots"] == 1  # 只有种子里的 lot2
    assert stats["missing_stress_stamped_lots"] == 1


def test_stamp_refused_without_stress_fast_test():
    lot_id = _create_fixture_lot_clean()
    r = client.post(
        f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_auth(), json={"stress_mpa": 71.0}
    )
    assert r.status_code == 400
    assert "出窑缺应力快测联检" in str(r.json()["detail"])


def test_stamp_release_frees_slot_and_bumps_qualified_once():
    from backend.db.connection import get_connection

    lot_id = _create_fixture_lot_clean()
    _stress_tubes(lot_id, 80)
    r = client.post(
        f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_auth(), json={"stress_mpa": 71.0}
    )
    assert r.status_code == 200, r.text
    stats = client.get("/api/v1/shipping/stats", headers=_auth()).json()
    assert stats["qualified_lots"] == 2
    conn = get_connection()
    try:
        lot = dict(conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone())
        slot = dict(conn.execute("SELECT * FROM kiln_slots WHERE id = ?", (lot["slot_id"],)).fetchone())
    finally:
        conn.close()
    assert slot["occupied_count"] == 0  # 放行后该批窑位占用已腾出

    # 第二枪不得再动放行行。
    r2 = client.post(
        f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_auth(), json={"stress_mpa": 70.0}
    )
    assert r2.status_code == 400


def test_concurrent_double_stamp_only_one_release():
    import threading

    lot_id = _create_fixture_lot_clean()
    _stress_tubes(lot_id, 80)
    results: list[int] = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()
        res = client.post(
            f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_auth(), json={"stress_mpa": 71.0}
        )
        results.append(res.status_code)

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1, results
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT COUNT(*) AS c FROM stress_stamps WHERE lot_id = ?", (lot_id,)
        ).fetchone()["c"]
    finally:
        conn.close()
    assert rows == 1


def test_shared_client_concurrent_stamp_only_one_release():
    import threading

    lot_id = _create_fixture_lot_clean()
    _stress_tubes(lot_id, 80)
    outcomes: list[int] = []
    barrier = threading.Barrier(2)

    def fire():
        barrier.wait()
        outcomes.append(
            client.post(
                f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_auth(), json={"stress_mpa": 71.0}
            ).status_code
        )

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count(200) == 1, outcomes
