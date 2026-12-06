"""失败测甲：出窑合格服务在没有应力快测时是否写入了放行。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from tests.gd_f09_support import (
    lot_row,
    seed_clean_s09_lot,
    seed_s09_missing_stress,
    stamp_rows,
    stress_measure_rows,
    shadow_rows,
)

client = TestClient(app)


def _token() -> str:
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200
    return r.json()["token"]


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_token()}"}


def _stamp(lot_id: int, stress_mpa: float = 71.0):
    return client.post(
        f"/api/v1/shipping/lots/{lot_id}/stamp",
        headers=_headers(),
        json={"stress_mpa": stress_mpa},
    )


def _stress(lot_id: int, tube_no: str, stress_mpa: float = 71.0):
    return client.post(
        f"/api/v1/shipping/lots/{lot_id}/stress",
        headers=_headers(),
        json={"stress_mpa": stress_mpa, "tube_no": tube_no},
    )


def test_reproduce_missing_stress_fixture():
    """先复现夹具：S-09 应力未测、合格章已盖、无兆帕记录。"""
    fix = seed_s09_missing_stress()
    lot = lot_row(fix["lot_id"])
    assert lot["out_tube_count"] == 80
    assert lot["stress_checked"] == 0
    assert lot["stamp_applied"] == 1
    assert stress_measure_rows(fix["lot_id"]) == []
    rows = stamp_rows(fix["lot_id"])
    assert len(rows) == 1 and rows[0]["stress_mpa"] is None  # 有章无兆帕
    assert rows[0]["stamped_at"]


def test_stamp_refused_when_fast_test_missing():
    fix = seed_clean_s09_lot()
    before = lot_row(fix["lot_id"])
    r = _stamp(fix["lot_id"])
    assert r.status_code == 400
    assert "出窑缺应力快测联检" in str(r.json()["detail"])
    after = lot_row(fix["lot_id"])
    assert after["stamp_applied"] == 0
    assert after["ship_status"] == before["ship_status"]
    assert stamp_rows(fix["lot_id"]) == []
    assert shadow_rows(fix["lot_id"]) == []
    assert stress_measure_rows(fix["lot_id"]) == []


def test_one_tube_cannot_stand_for_whole_batch():
    fix = seed_clean_s09_lot()
    r = _stress(fix["lot_id"], "S-09-001")
    assert r.status_code == 200, r.text
    assert len(stress_measure_rows(fix["lot_id"])) == 1
    assert _stamp(fix["lot_id"]).status_code == 400
    assert lot_row(fix["lot_id"])["stamp_applied"] == 0


def test_wall_thickness_cannot_substitute_stress():
    fix = seed_s09_missing_stress()
    detail = client.get(
        f"/api/v1/shipping/lots/{fix['lot_id']}", headers=_headers()
    ).json()
    assert detail["wall_mm"] == pytest.approx(1.41)
    assert detail["stress_mpa"] is None
    assert detail["joint_inspection_ok"] is False
    # 有壁厚、有章，但应力栏空着 —— 仍不得放行或补章。
    r = _stamp(fix["lot_id"])
    assert r.status_code == 400
    rows = stamp_rows(fix["lot_id"])
    assert len(rows) == 1 and rows[0]["stress_mpa"] is None  # 事故原样保留，未叠加第二笔


def test_empty_stress_mpa_cannot_stamp():
    fix = seed_clean_s09_lot()
    r = client.post(
        f"/api/v1/shipping/lots/{fix['lot_id']}/stamp",
        headers=_headers(),
        json={"stress_mpa": 0},
    )
    assert r.status_code == 422
    assert stamp_rows(fix["lot_id"]) == []


def test_stamp_writes_one_bound_transaction_when_all_80_checked():
    fix = seed_clean_s09_lot()
    for i in range(1, 81):
        r = _stress(fix["lot_id"], f"S-09-{i:03d}")
        assert r.status_code == 200, (i, r.text)
    r = _stamp(fix["lot_id"])
    assert r.status_code == 200
    lot = lot_row(fix["lot_id"])
    assert lot["stamp_applied"] == 1
    assert lot["stress_checked"] == 1
    assert lot["ship_status"] == "stamped"
    rows = stamp_rows(fix["lot_id"])
    assert len(rows) == 1
    assert rows[0]["stress_mpa"] == pytest.approx(71.0)
    assert rows[0]["stamped_at"]
    assert len(stress_measure_rows(fix["lot_id"])) == 80
    assert shadow_rows(fix["lot_id"]) == []


def test_second_stamp_is_refused_without_second_release_row():
    fix = seed_clean_s09_lot()
    for i in range(1, 81):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
    assert _stamp(fix["lot_id"]).status_code == 200
    r2 = _stamp(fix["lot_id"], stress_mpa=70.0)
    assert r2.status_code == 400
    assert len(stamp_rows(fix["lot_id"])) == 1
    assert lot_row(fix["lot_id"])["stress_checked"] == 1
