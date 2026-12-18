"""SQLite storage. Phase 1 is single-user, but every table carries user_id
so accounts can be added later without a migration of the data."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id        INTEGER PRIMARY KEY,
    sex            TEXT NOT NULL,
    age            INTEGER NOT NULL,
    height_cm      REAL NOT NULL,
    weight_kg      REAL NOT NULL,
    goal_weight_kg REAL,
    body_fat_pct   REAL,
    activity_level TEXT NOT NULL,
    goal           TEXT NOT NULL,
    pace_kg_per_week REAL,
    experience     TEXT NOT NULL DEFAULT 'beginner',
    timezone       TEXT NOT NULL DEFAULT 'UTC',
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS preferences (
    user_id          INTEGER PRIMARY KEY,
    margin_pct       REAL NOT NULL DEFAULT 0,
    review_frequency TEXT NOT NULL DEFAULT 'weekly',
    unprompted_tips  INTEGER NOT NULL DEFAULT 1,
    reminders        TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS targets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    effective_from TEXT NOT NULL,
    kcal           INTEGER NOT NULL,
    protein_g      INTEGER NOT NULL,
    carb_g         INTEGER NOT NULL,
    fat_g          INTEGER NOT NULL,
    source         TEXT NOT NULL,
    note           TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS foods (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    name         TEXT NOT NULL,
    aliases      TEXT NOT NULL DEFAULT '[]',
    serving_desc TEXT NOT NULL,
    kcal         REAL NOT NULL,
    protein_g    REAL NOT NULL,
    carb_g       REAL NOT NULL,
    fat_g        REAL NOT NULL,
    source       TEXT NOT NULL,
    note         TEXT,
    UNIQUE (user_id, name COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS meal_entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    eaten_at   TEXT NOT NULL,
    local_date TEXT NOT NULL,
    meal_type  TEXT NOT NULL,
    raw_text   TEXT,
    items      TEXT NOT NULL,
    kcal       REAL NOT NULL,
    protein_g  REAL NOT NULL,
    carb_g     REAL NOT NULL,
    fat_g      REAL NOT NULL,
    agent_name TEXT,
    created_at TEXT NOT NULL,
    deleted    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_meals_user_date ON meal_entries (user_id, local_date);

CREATE TABLE IF NOT EXISTS activity_daily (
    user_id          INTEGER NOT NULL,
    local_date       TEXT NOT NULL,
    active_kcal      REAL,
    steps            INTEGER,
    exercise_minutes REAL,
    workouts         TEXT NOT NULL DEFAULT '[]',
    source           TEXT NOT NULL,
    note             TEXT,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);

CREATE TABLE IF NOT EXISTS body_checkins (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    measured_at TEXT NOT NULL,
    local_date  TEXT NOT NULL,
    weight_kg   REAL,
    note        TEXT,
    created_at  TEXT NOT NULL,
    deleted     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_body_user_date ON body_checkins (user_id, local_date);
"""

# Columns added after the first release: (table, column, definition).
MIGRATIONS = [
    ("profiles", "activity_step_down", "INTEGER NOT NULL DEFAULT 1"),
]


def default_db_path() -> Path:
    env = os.environ.get("CALORIE_AGENT_DB")
    if env:
        return Path(env)
    # Outside the code folder, so re-cloning or updating the code never
    # touches the user's log.
    return Path.home() / ".calorie-agent" / "calorie.db"


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(path) if path else default_db_path()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL") if str(path) != ":memory:" else None
    conn.executescript(SCHEMA)
    for table, column, definition in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.commit()
    return conn


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for key in ("items", "aliases", "reminders", "workouts"):
        if key in d and isinstance(d[key], str):
            d[key] = json.loads(d[key])
    return d
