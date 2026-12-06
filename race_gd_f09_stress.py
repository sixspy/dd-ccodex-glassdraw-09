"""race_gd_f09_stress.py —— 并发双请求同时盖章（glassdraw-09 争用复现）.

用法（先起 uvicorn 或使用 TestClient 内嵌）：

    python race_gd_f09_stress.py            # 内嵌 TestClient，连打两枪
    python race_gd_f09_stress.py --url http://localhost:13411  --user op01 --password op01

判据：
  * 两枪里最多一枪 200；
  * 库内该批 ship_lots 的 stress_stamps 行不得出现两条；
  * 不得出现“已放行 + 活跃影子待检匣”并存。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def _embedded_run() -> int:
    os.environ.setdefault("GLASSDRAW_DB", str(ROOT / "data" / "race_glassdraw.db"))
    db = Path(os.environ["GLASSDRAW_DB"])
    if db.exists():
        db.unlink()

    from fastapi.testclient import TestClient

    from backend.db.connection import get_connection, init_database
    from backend.main import app

    init_database(force_seed=True)

    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("S-09", 1, 1, 80, 80, 0, 0, 0, "hold", "in_kiln", "2026-12-06T00:00:00Z"),
        )
        lot_id = int(conn.execute("SELECT MAX(id) FROM ship_lots").fetchone()[0])
        for i in range(1, 81):
            conn.execute(
                "INSERT OR REPLACE INTO stress_checks (lot_id, tube_no, stress_mpa, checked_at)"
                " VALUES (?,?,?,?)",
                (lot_id, f"S-09-{i:03d}", 71.0, "2026-12-06T00:00:00Z"),
            )
        conn.execute("UPDATE ship_lots SET stress_checked = 1 WHERE id = ?", (lot_id,))
        # 壁厚样已回：否则盖章会被 壁厚样未回 拦下，争用复现不了。
        conn.execute(
            "UPDATE wall_gauges SET sample_returned = 1 WHERE sample_returned = 0"
        )
        conn.commit()
    finally:
        conn.close()

    results: list[tuple[str, int, str]] = []
    lock = threading.Lock()
    start = threading.Barrier(2)

    def fire(name: str) -> None:
        c = TestClient(app)
        r = c.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
        h = {"Authorization": f"Bearer {r.json()['token']}"}
        start.wait()
        resp = c.post(
            f"/api/v1/shipping/lots/{lot_id}/stamp", headers=h, json={"stress_mpa": 71.0}
        )
        with lock:
            results.append((name, resp.status_code, json.dumps(resp.json(), ensure_ascii=False)))

    threads = [threading.Thread(target=fire, args=(n,)) for n in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for row in results:
        print(row)
    stamp_rows = []
    conn = get_connection()
    try:
        stamp_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM stress_stamps WHERE lot_id = ?", (lot_id,)
        ).fetchall()]
        lot = dict(conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone())
        holds = [dict(r) for r in conn.execute(
            "SELECT * FROM shadow_holds WHERE lot_id = ? AND active = 1", (lot_id,)
        ).fetchall()]
    finally:
        conn.close()

    ok = True
    if sum(1 for _n, code, _b in results if code == 200) > 1:
        ok = False
        print("RED: 两枪都成功放行")
    if len(stamp_rows) != 1:
        ok = False
        print(f"RED: stress_stamps 行数 = {len(stamp_rows)}（应为 1）")
    if lot["stamp_applied"] and holds:
        ok = False
        print("RED: 已放行且影子待检匣仍活跃")
    print("GREEN" if ok else "RED")
    return 0 if ok else 1


def _http_run(url: str, user: str, password: str) -> int:
    import httpx

    with httpx.Client(base_url=url, timeout=10) as c:
        r = c.post("/api/v1/auth/login", json={"username": user, "password": password})
        r.raise_for_status()
        token = r.json()["token"]
    results: list[int] = []
    start = threading.Barrier(2)

    def fire() -> None:
        with httpx.Client(base_url=url, timeout=10) as c:
            h = {"Authorization": f"Bearer {token}"}
            start.wait()
            r = c.post("/api/v1/shipping/lots/1/stamp", headers=h, json={"stress_mpa": 71.0})
            results.append(r.status_code)

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print(results)
    return 0 if results.count(200) <= 1 else 1


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url")
    p.add_argument("--user", default="op01")
    p.add_argument("--password", default="op01")
    a = p.parse_args()
    if a.url:
        return _http_run(a.url, a.user, a.password)
    return _embedded_run()


if __name__ == "__main__":
    raise SystemExit(main())
