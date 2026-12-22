"""Regression tests for the documented manual database setup (Option B).

``docs/user-guide/getting-started.md`` documents::

    python scripts/init_db.py
    python scripts/seed_db.py

On a fresh database both scripts used to crash with
``NOT NULL constraint failed: play_types.team_id`` (PlayType rows were inserted
without a team, before any organization/team existed). ``init_db.py`` also
created the default organization without its NOT NULL/UNIQUE ``slug`` and
backfilled ``players`` without ``team_id``. These tests run the real scripts in
subprocesses against a temporary SQLite file and check that the second run is
idempotent.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_script(script, env):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"{script} failed with exit {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    return result


def _snapshot(db_path):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        return {
            "orgs": cur.execute(
                "SELECT id, name, slug FROM organizations ORDER BY id"
            ).fetchall(),
            "teams": cur.execute(
                "SELECT id, organization_id, name, slug FROM teams ORDER BY id"
            ).fetchall(),
            "play_types": cur.execute(
                "SELECT id, team_id, name FROM play_types ORDER BY id"
            ).fetchall(),
            "users": cur.execute(
                "SELECT id, username, email, organization_id FROM users ORDER BY id"
            ).fetchall(),
            "memberships": cur.execute(
                "SELECT id, user_id, organization_id, is_gm "
                "FROM organization_memberships ORDER BY id"
            ).fetchall(),
            "assignments": cur.execute(
                "SELECT id, user_id, team_id, is_coach "
                "FROM team_assignments ORDER BY id"
            ).fetchall(),
        }
    finally:
        conn.close()


def test_init_db_and_seed_db_work_on_fresh_db_and_are_idempotent(tmp_path):
    db_path = tmp_path / "fresh_setup.db"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "ADMIN_EMAIL": "admin@test.local",
            "ADMIN_USERNAME": "admin",
            "ADMIN_PASSWORD": "admin123",
            "DEFAULT_ORG_NAME": "Default Organization",
            "DEFAULT_TEAM_NAME": "Default Team",
        }
    )

    _run_script("init_db.py", env)
    _run_script("seed_db.py", env)
    first = _snapshot(db_path)

    assert len(first["orgs"]) == 1
    assert first["orgs"][0][2], "organization must have a non-null slug"

    assert len(first["teams"]) == 1
    assert first["teams"][0][1] == first["orgs"][0][0]
    team_id = first["teams"][0][0]

    assert sorted(pt[2] for pt in first["play_types"]) == [
        "Defense",
        "Offense",
        "Special",
    ]
    assert all(pt[1] == team_id for pt in first["play_types"])

    assert len(first["users"]) == 1
    assert first["users"][0][1] == "admin"
    assert first["users"][0][2] == "admin@test.local"
    assert first["users"][0][3] == first["orgs"][0][0]
    assert len(first["memberships"]) == 1
    assert len(first["assignments"]) == 1
    assert first["assignments"][0][2] == team_id

    # Re-running both scripts must not duplicate anything or fail on UNIQUE.
    _run_script("init_db.py", env)
    _run_script("seed_db.py", env)
    second = _snapshot(db_path)

    assert second == first, "second setup run must be idempotent"


def test_init_db_backfills_players_with_a_team(tmp_path):
    """Legacy DB with player_stats but no players table rows must not crash."""
    db_path = tmp_path / "legacy_players.db"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "ADMIN_EMAIL": "admin@test.local",
            "ADMIN_USERNAME": "admin",
            "ADMIN_PASSWORD": "admin123",
        }
    )

    _run_script("init_db.py", env)

    conn = sqlite3.connect(db_path)
    try:
        org_id = conn.execute("SELECT id FROM organizations LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO teams (organization_id, name, slug) VALUES (?, 'Second Team', 'second-team')",
            (org_id,),
        )
        team2_id = conn.execute("SELECT MAX(id) FROM teams").fetchone()[0]
        conn.execute(
            "INSERT INTO games (team_id, date, opponent, team_score, opponent_score, "
            "result, game_type, sort_date) VALUES (?, '2025-01-01', 'Legacy', 80, 70, "
            "'W', 'League', '2025-01-01')",
            (team2_id,),
        )
        game_id = conn.execute("SELECT MAX(id) FROM games").fetchone()[0]
        conn.execute(
            "INSERT INTO player_stats (game_id, player_name) VALUES (?, 'Legacy Player')",
            (game_id,),
        )
        conn.commit()
    finally:
        conn.close()

    _run_script("init_db.py", env)

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT name, team_id FROM players").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "Legacy Player"
    assert rows[0][1] == team2_id, "backfilled player must inherit the game's team"

    # Re-run: no duplicate player row.
    _run_script("init_db.py", env)
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM players WHERE name = 'Legacy Player'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_setup_creates_team_for_org_without_reusing_another_orgs_team(tmp_path):
    """A second organization with no team must get its own team, not org 1's."""
    db_path = tmp_path / "multi_org_setup.db"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "ADMIN_EMAIL": "admin@test.local",
            "ADMIN_USERNAME": "admin",
            "ADMIN_PASSWORD": "admin123",
            "DEFAULT_ORG_NAME": "Org One",
            "DEFAULT_TEAM_NAME": "Team One",
        }
    )
    _run_script("init_db.py", env)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO organizations (name, slug) VALUES ('Org Two', 'org-two')"
        )
        conn.commit()
        org_one_id = conn.execute(
            "SELECT id FROM organizations WHERE slug = 'org-one'"
        ).fetchone()[0]
        org_two_id = conn.execute(
            "SELECT id FROM organizations WHERE slug = 'org-two'"
        ).fetchone()[0]
    finally:
        conn.close()

    env_two = env.copy()
    env_two["DEFAULT_ORG_NAME"] = "Org Two"
    env_two["DEFAULT_TEAM_NAME"] = "Team Two"
    _run_script("seed_db.py", env_two)

    conn = sqlite3.connect(db_path)
    try:
        org_two_teams = conn.execute(
            "SELECT id, name, organization_id FROM teams WHERE organization_id = ?",
            (org_two_id,),
        ).fetchall()
        org_one_team = conn.execute(
            "SELECT id, organization_id FROM teams WHERE organization_id = ?",
            (org_one_id,),
        ).fetchone()
    finally:
        conn.close()

    assert len(org_two_teams) == 1, "org two must get its own team"
    assert org_two_teams[0][1] == "Team Two"
    assert org_two_teams[0][0] != org_one_team[0]
    assert org_one_team[1] == org_one_id
