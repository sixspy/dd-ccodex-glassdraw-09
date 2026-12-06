from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = str(ROOT / "data" / "test_glassdraw.db")

# Must be set before any backend module is imported.
os.environ["GLASSDRAW_DB"] = TEST_DB


@pytest.fixture(autouse=True)
def _fresh_database():
    """Every test starts from the same glassdraw-09 fixture state."""
    from backend.config import DB_PATH as _db_path
    from backend.db.connection import init_database

    db_path = Path(_db_path)
    if db_path.exists():
        db_path.unlink()
    init_database(force_seed=True)
    yield
