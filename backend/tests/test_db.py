"""Tests for backend/db.py's path configuration and the overlap rule against a
real (temporary) SQLite database.

Path tests import db.py in a fresh subprocess: by the time they run, other
tests have already imported db in this process, and DB_PATH is computed once
at import.

Run from backend/:  python -m pytest
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))
import db  # noqa: E402
import risk  # noqa: E402


def _import_db_in_subprocess(env_overrides: dict[str, str | None]) -> str:
    env = os.environ.copy()
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    result = subprocess.run(
        [sys.executable, "-c", "import db; print(db.DB_PATH)"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_db_path_respects_atlas_db_path(tmp_path):
    target = tmp_path / "nested" / "custom.db"
    assert _import_db_in_subprocess({"ATLAS_DB_PATH": str(target)}) == str(target)


@pytest.mark.parametrize("value", [None, ""])
def test_db_path_defaults_to_backend_dir(value):
    assert _import_db_in_subprocess({"ATLAS_DB_PATH": value}) == str(BACKEND / "atlas.db")


def test_importing_db_does_not_create_database_file(tmp_path):
    target = tmp_path / "atlas.db"
    _import_db_in_subprocess({"ATLAS_DB_PATH": str(target)})
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_init_db_creates_parent_dir_and_tables(tmp_path, monkeypatch):
    target = tmp_path / "data" / "atlas.db"
    monkeypatch.setattr(db, "DB_PATH", target)
    db.init_db()
    with db.get_connection() as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert {"itinerary_items", "audit_log"} <= tables


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    return db


def _iso(offset_days: int) -> str:
    return (date.today() + timedelta(days=offset_days)).isoformat()


def test_overlap_lisbon_portugal_vs_lisbon_is_flagged(temp_db):
    temp_db.insert_itinerary_item("Lisbon", _iso(30), _iso(35), user_id=1)
    result = risk.assess_itinerary_risk("Lisbon, Portugal", _iso(32), _iso(36), user_id=1)
    assert result["level"] == "medium"
    assert any("Overlaps an existing Lisbon trip" in r for r in result["reasons"])


def test_lisbon_vs_porto_same_dates_is_not_flagged(temp_db):
    temp_db.insert_itinerary_item("Lisbon", _iso(30), _iso(35), user_id=1)
    result = risk.assess_itinerary_risk("Porto", _iso(30), _iso(35), user_id=1)
    assert result == {"level": "low", "reasons": []}
