"""失败测乙：出窑合格页把缺应力画成联检通过，以及影子待检匣与正放行互斥。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from backend.main import app
from backend.db.connection import get_connection
from tests.gd_f09_support import (
    lot_row,
    seed_clean_s09_lot,
    seed_s09_missing_stress,
    shadow_rows,
    stamp_rows,
    stress_measure_rows,
)

client = TestClient(app)


def _headers() -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _lot_detail(lot_id: int) -> dict:
    r = client.get(f"/api/v1/shipping/lots/{lot_id}", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()


def _stamp(lot_id: int):
    return client.post(
        f"/api/v1/shipping/lots/{lot_id}/stamp", headers=_headers(), json={"stress_mpa": 71.0}
    )


def _pending(lot_id: int):
    return client.post(f"/api/v1/shipping/lots/{lot_id}/pending-release", headers=_headers())


def _stress(lot_id: int, tube_no: str, stress_mpa: float = 71.0):
    return client.post(
        f"/api/v1/shipping/lots/{lot_id}/stress",
        headers=_headers(),
        json={"stress_mpa": stress_mpa, "tube_no": tube_no},
    )


def test_page_does_not_paint_missing_stress_as_pass():
    fix = seed_s09_missing_stress()
    d = _lot_detail(fix["lot_id"])
    assert d["stress_mpa"] is None
    assert d["stress_checked_tubes"] == 0
    assert d["stress_required_tubes"] == 80
    assert d["stress_fast_checked"] is False
    assert d["joint_inspection_ok"] is False
    assert d["stamp_applied"] is True  # 盖子确实已经盖上，页面必须把它标成缺联检
    assert d["pass_state"] == "stamped_missing_stress"
    assert "缺应力" in d["pass_label"]


def test_page_lists_per_lot_stress_counts_and_never_claims_complete():
    fix = seed_clean_s09_lot(measured_tubes=40)
    d = _lot_detail(fix["lot_id"])
    assert d["stress_checked_tubes"] == 40
    assert d["stress_required_tubes"] == 80
    assert d["stress_fast_checked"] is False
    assert d["joint_inspection_ok"] is False
    assert d["pass_state"] == "pending_stress"
    assert d["stamp_applied"] == 0


def test_joint_inspection_requires_both_wall_and_stress():
    fix = seed_s09_missing_stress()
    d = _lot_detail(fix["lot_id"])
    assert d["wall_mm"] == 1.41
    assert d["wall_checked"] is True
    assert d["stress_fast_checked"] is False
    assert d["joint_inspection_ok"] is False
    # 章已盖，但壁厚+应力必须同栏才算联检，缺应力仍不算完成。
    assert d["pass_state"] == "stamped_missing_stress"
    r = client.post(
        f"/api/v1/shipping/lots/{fix['lot_id']}/joint-inspection", headers=_headers()
    )
    assert r.status_code == 400


def test_pending_release_holds_lot_in_shadow_not_released():
    fix = seed_clean_s09_lot()
    r = _pending(fix["lot_id"])
    assert r.status_code == 200, r.text
    lot = lot_row(fix["lot_id"])
    assert lot["stamp_applied"] == 0
    assert lot["ship_status"] == "pending_release"
    holds = shadow_rows(fix["lot_id"])
    assert len(holds) == 1 and holds[0]["active"] == 1
    assert stamp_rows(fix["lot_id"]) == []
    d = _lot_detail(fix["lot_id"])
    assert d["pass_state"] == "shadow_pending"
    assert d["shadow_hold_active"] is True
    assert d["joint_inspection_ok"] is False


def test_pending_lot_promotes_atomically_only_when_all_80_checked():
    fix = seed_clean_s09_lot()
    assert _pending(fix["lot_id"]).status_code == 200
    for i in range(1, 80):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
    # 79/80：仍在影子匣，未放行。
    assert lot_row(fix["lot_id"])["stamp_applied"] == 0
    assert shadow_rows(fix["lot_id"])[0]["active"] == 1
    # 第 80 支补齐 —— 原原子升正放行。
    r = _stress(fix["lot_id"], "S-09-080")
    assert r.status_code == 200, r.text
    lot = lot_row(fix["lot_id"])
    assert lot["stamp_applied"] == 1
    assert lot["ship_status"] == "stamped"
    assert lot["stress_checked"] == 1
    holds = shadow_rows(fix["lot_id"])
    assert all(h["active"] == 0 for h in holds)
    rows = stamp_rows(fix["lot_id"])
    assert len(rows) == 1 and rows[0]["stress_mpa"] is not None


def test_cannot_use_both_write_paths():
    fix = seed_clean_s09_lot()
    assert _pending(fix["lot_id"]).status_code == 200
    # 已进影子待检匣 → 正放行必须被拒。
    assert _stamp(fix["lot_id"]).status_code == 400
    assert lot_row(fix["lot_id"])["stamp_applied"] == 0
    assert len(stamp_rows(fix["lot_id"])) == 0
    assert shadow_rows(fix["lot_id"])[0]["active"] == 1


def test_released_lot_cannot_drop_into_shadow():
    fix = seed_clean_s09_lot()
    for i in range(1, 81):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
    assert _stamp(fix["lot_id"]).status_code == 200
    r = _pending(fix["lot_id"])
    assert r.status_code == 400
    assert lot_row(fix["lot_id"])["stamp_applied"] == 1
    assert shadow_rows(fix["lot_id"]) == []


def test_shadow_pending_never_coexists_with_active_shadow_and_stamp():
    fix = seed_s09_missing_stress()
    # 夹具已盖章（事故态）。任何一边再写都不得制造两处并行放行。
    assert _pending(fix["lot_id"]).status_code == 400
    holds = shadow_rows(fix["lot_id"])
    assert all(h["active"] == 0 for h in holds)
    d = _lot_detail(fix["lot_id"])
    assert d["shadow_hold_active"] is False


def test_stamp_refused_when_anneal_final_segment_cooling_breaks():
    from tests.gd_f09_support import record_tubes

    fix = seed_clean_s09_lot()
    record_tubes(fix["lot_id"], 80)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE anneal_curves SET fan_feedback_ok = 0 WHERE run_id = ? ORDER BY segment_no DESC LIMIT 1",
            (fix["run_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    r = _stamp(fix["lot_id"])
    assert r.status_code == 400
    assert "退火" in str(r.json()["detail"])
    assert stamp_rows(fix["lot_id"]) == []
    assert lot_row(fix["lot_id"])["stamp_applied"] == 0


# ---------------------------------------------------------------------------
# 五页之三：总览看板的合格数
# ---------------------------------------------------------------------------
def _stats() -> dict:
    r = client.get("/api/v1/shipping/stats", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()


def test_dashboard_does_not_add_qualified_count_before_stress():
    fix = seed_s09_missing_stress()
    s = _stats()
    assert s["stamped_lots"] == 2          # lot2 + 事故态 S-09
    assert s["qualified_lots"] == 1        # 只有 lot2 真正齐套
    assert s["missing_stress_stamped_lots"] == 1


def test_dashboard_counts_only_fully_checked_release():
    fix = seed_clean_s09_lot()
    base = _stats()
    assert base["qualified_lots"] == 1
    for i in range(1, 81):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
    assert _stamp(fix["lot_id"]).status_code == 200
    s = _stats()
    assert s["stamped_lots"] == 2
    assert s["qualified_lots"] == 2
    assert s["missing_stress_stamped_lots"] == 0


def test_dashboard_does_not_count_shadow_pending_as_qualified():
    fix = seed_clean_s09_lot()
    assert _pending(fix["lot_id"]).status_code == 200
    s = _stats()
    assert s["qualified_lots"] == 1
    assert s.get("shadow_pending_lots", 0) == 1


# ---------------------------------------------------------------------------
# 五页之四：测厚联检的快测栏
# ---------------------------------------------------------------------------
def _gauge_rows() -> list[dict]:
    r = client.get("/api/v1/gauges/wall", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _gauge_summary() -> dict:
    r = client.get("/api/v1/gauges/summary", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()


def test_gauge_page_does_not_paint_wall_only_as_joint_pass():
    fix = seed_s09_missing_stress()
    row = next(r for r in _gauge_rows() if r["sample_tube_no"] == "ST-S09-01")
    assert row["measured_mm"] is not None
    assert row["stress_checked_tubes"] == 0
    assert row["stress_required_tubes"] == 80
    assert row["stress_fast_checked"] is False
    assert row["joint_inspection_ok"] is False
    assert row["status_label"] == "缺应力联检"
    summary = _gauge_summary()
    assert summary["joint_complete_lots"] == 0
    assert summary["lots_missing_stress"] >= 1


def test_gauge_page_marks_joint_pass_only_with_both_columns():
    fix = seed_clean_s09_lot(measured_tubes=80)
    row = next(r for r in _gauge_rows() if r["sample_tube_no"] == "ST-S09-01")
    assert row["stress_checked_tubes"] == 80
    assert row["stress_fast_checked"] is True
    assert row["joint_inspection_ok"] is True
    assert row["status_label"] == "联检合格"
    summary = _gauge_summary()
    assert summary["joint_complete_lots"] == 1


# ---------------------------------------------------------------------------
# 五页之五：退火曲线的末段
# ---------------------------------------------------------------------------
def _run_curves(run_id: int) -> list[dict]:
    r = client.get(f"/api/v1/anneal/runs/{run_id}/curves", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_anneal_final_segment_cooling_not_linked_without_stress():
    fix = seed_s09_missing_stress()
    rows = _run_curves(fix["run_id"])
    last = rows[-1]
    assert last["final_segment"] is True
    assert last["cool_rate_c_per_min"] > 0
    assert last["stress_fast_checked"] is False
    assert last["stress_checked_tubes"] == 0
    assert last["final_cooling_linked"] is False


def test_anneal_final_segment_cooling_linked_when_stress_complete():
    from tests.gd_f09_support import record_tubes

    fix = seed_clean_s09_lot()
    record_tubes(fix["lot_id"], 80)
    rows = _run_curves(fix["run_id"])
    last = rows[-1]
    assert last["stress_fast_checked"] is True
    assert last["final_cooling_linked"] is True


# ---------------------------------------------------------------------------
# 五页之六：窑位占用是否已腾出
# ---------------------------------------------------------------------------
def test_slot_freed_only_when_promoted_from_shadow():
    from tests.gd_f09_support import slot_row

    fix = seed_clean_s09_lot()
    assert slot_row(fix["slot_id"])["occupied_count"] == 80
    assert _pending(fix["lot_id"]).status_code == 200
    assert slot_row(fix["slot_id"])["occupied_count"] == 80  # 影子待检不腾位
    for i in range(1, 80):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
        assert slot_row(fix["slot_id"])["occupied_count"] == 80
    assert _stress(fix["lot_id"], "S-09-080").status_code == 200
    lot = lot_row(fix["lot_id"])
    assert lot["stamp_applied"] == 1
    assert slot_row(fix["slot_id"])["occupied_count"] == 0


def test_slot_freed_once_on_direct_stamp():
    from tests.gd_f09_support import slot_row

    fix = seed_clean_s09_lot()
    for i in range(1, 81):
        assert _stress(fix["lot_id"], f"S-09-{i:03d}").status_code == 200
    assert _stamp(fix["lot_id"]).status_code == 200
    assert slot_row(fix["slot_id"])["occupied_count"] == 0
    assert _stamp(fix["lot_id"]).status_code == 400
    assert slot_row(fix["slot_id"])["occupied_count"] == 0


def test_accident_stamped_lot_keeps_slot_occupied():
    from tests.gd_f09_support import slot_row

    fix = seed_s09_missing_stress()
    assert _pending(fix["lot_id"]).status_code == 400
    assert _stamp(fix["lot_id"]).status_code == 400
    assert slot_row(fix["slot_id"])["occupied_count"] == 80
