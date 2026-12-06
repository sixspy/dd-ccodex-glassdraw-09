"""争用失败测：盖章与应力补录同时提交，不得两笔都变成已放行。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from tests.gd_f09_support import (
    lot_row,
    seed_clean_s09_lot,
    seed_s09_missing_stress,
    shadow_rows,
    stamp_rows,
    stress_measure_rows,
)


def _login_client() -> tuple[TestClient, dict[str, str]]:
    c = TestClient(app)
    r = c.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200
    return c, {"Authorization": f"Bearer {r.json()['token']}"}


def _concurrent(fns):
    with ThreadPoolExecutor(max_workers=len(fns)) as pool:
        futures = [pool.submit(fn) for fn in fns]
        return [f.result() for f in futures]


def test_double_stamp_race_leaves_one_release_row():
    fix = seed_clean_s09_lot()
    for i in range(1, 81):
        c, h = _login_client()
        assert c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stress",
            headers=h,
            json={"stress_mpa": 71.0, "tube_no": f"S-09-{i:03d}"},
        ).status_code == 200

    def stamp_once():
        c, h = _login_client()
        r = c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stamp",
            headers=h,
            json={"stress_mpa": 71.0},
        )
        return r.status_code

    codes = _concurrent([stamp_once, stamp_once])
    assert codes.count(200) == 1, codes
    assert codes.count(400) == 1, codes
    assert len(stamp_rows(fix["lot_id"])) == 1
    assert lot_row(fix["lot_id"])["stamp_applied"] == 1


def test_stamp_vs_stress_race_never_yields_two_released_paths():
    fix = seed_clean_s09_lot()

    def do_stamp():
        c, h = _login_client()
        r = c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stamp",
            headers=h,
            json={"stress_mpa": 71.0},
        )
        return ("stamp", r.status_code)

    def do_last_stress():
        c, h = _login_client()
        r = c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stress",
            headers=h,
            json={"stress_mpa": 71.0, "tube_no": "S-09-001"},
        )
        return ("stress", r.status_code)

    _concurrent([do_stamp, do_last_stress])
    lot = lot_row(fix["lot_id"])
    holds = [h for h in shadow_rows(fix["lot_id"]) if h["active"]]
    rows = stamp_rows(fix["lot_id"])
    # 最多一笔正放行（章），且不得同时存在活跃影子待检匣。
    assert len(rows) <= 1
    assert holds == []
    # 未齐套 80 支就绝不能放行：只有 1 支被补测。
    assert lot["stamp_applied"] == 0
    assert lot["ship_status"] != "stamped"
    assert len(stress_measure_rows(fix["lot_id"])) == 1


def test_stamp_and_pending_release_race_only_one_path_wins():
    fix = seed_clean_s09_lot()

    def do_stamp():
        c, h = _login_client()
        return c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stamp", headers=h, json={"stress_mpa": 71.0}
        ).status_code

    def do_pending():
        c, h = _login_client()
        return c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/pending-release", headers=h
        ).status_code

    _concurrent([do_stamp, do_pending])
    lot = lot_row(fix["lot_id"])
    holds = [h for h in shadow_rows(fix["lot_id"]) if h["active"]]
    rows = stamp_rows(fix["lot_id"])
    assert rows == []  # 应力未齐套，不许盖章
    assert lot["stamp_applied"] == 0
    # 影子待检匣最多一份，且与正放行不共存。
    assert len(holds) <= 1
    assert not (holds and rows)


def test_accident_fixture_stamp_race_does_not_duplicate():
    fix = seed_s09_missing_stress()

    def do_stamp():
        c, h = _login_client()
        return c.post(
            f"/api/v1/shipping/lots/{fix['lot_id']}/stamp", headers=h, json={"stress_mpa": 71.0}
        ).status_code

    codes = _concurrent([do_stamp, do_stamp])
    assert codes.count(200) == 0
    # 事故态那笔「有章无兆帕」原样保留，争用不得再叠加第二笔、也不得把它抹成已放行。
    rows = stamp_rows(fix["lot_id"])
    assert len(rows) == 1 and rows[0]["stress_mpa"] is None
    assert lot_row(fix["lot_id"])["stamp_applied"] == 1  # 章仍在，但看板/页面判缺联检
