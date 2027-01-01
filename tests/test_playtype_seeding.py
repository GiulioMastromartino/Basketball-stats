"""Regression tests for default PlayType seeding across setup entrypoints.

``PlayType.team_id`` is NOT NULL and ``PlayType.name`` is globally unique.
The root ``quick_start.py`` used to leave a fresh database with zero
PlayTypes, while ``flask seed``, ``scripts/quick_start.py`` and
``scripts/reset_empty.py`` inserted ``PlayType(name=...)`` without a team
before any organization/team existed, crashing with
``IntegrityError: NOT NULL constraint failed: play_types.team_id``.

These tests run each entrypoint against a throw-away SQLite database (the
developer's workspace database is never touched).
"""

import importlib.util
from pathlib import Path

import pytest

import config as config_module
from config import TestingConfig
from core.models import (
    Organization,
    OrganizationMembership,
    PlayType,
    Team,
    TeamAssignment,
    User,
    db,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOT_QUICK_START = REPO_ROOT / "quick_start.py"
SCRIPTS_QUICK_START = REPO_ROOT / "scripts" / "quick_start.py"
SCRIPTS_RESET_EMPTY = REPO_ROOT / "scripts" / "reset_empty.py"

PLAY_TYPE_NAMES = {"Offense", "Defense", "Special"}


@pytest.fixture
def temp_app(monkeypatch, tmp_path):
    """Fresh file-backed app for setup-script tests."""

    class _TempTestingConfig(TestingConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path}/seeding_test.db"
        GAMES_DIR = str(tmp_path / "Games")
        OUTPUT_DIR = str(tmp_path / "Output")
        AUTO_MIGRATE = False

    monkeypatch.setitem(config_module.config_map, "seeding_testing", _TempTestingConfig)

    from web import create_app

    app = create_app("seeding_testing")
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_default_play_types_on(app, team):
    with app.app_context():
        play_types = PlayType.query.all()
        assert {pt.name for pt in play_types} == PLAY_TYPE_NAMES
        assert len(play_types) == 3
        assert all(pt.team_id == team.id for pt in play_types)


# ---------------------------------------------------------------------------
# flask seed (core.commands.seed_command)
# ---------------------------------------------------------------------------


def test_flask_seed_creates_org_team_admin_and_team_scoped_playtypes(
    temp_app, monkeypatch
):
    for var in ("ADMIN_EMAIL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    runner = temp_app.test_cli_runner()
    with temp_app.app_context():
        result = runner.invoke(args=["seed"])
    assert result.exit_code == 0, result.output

    with temp_app.app_context():
        org = Organization.query.one()
        team = Team.query.one()
        assert org.slug
        assert team.organization_id == org.id
        assert team.slug == "default-team"

        play_types = PlayType.query.all()
        assert {pt.name for pt in play_types} == PLAY_TYPE_NAMES
        assert all(pt.team_id == team.id for pt in play_types)

        admin = User.query.filter_by(username="admin").one()
        assert admin.organization_id == org.id
        assert admin.check_password("admin123")
        assert OrganizationMembership.query.filter_by(
            user_id=admin.id, organization_id=org.id
        ).one().is_gm is True
        assert TeamAssignment.query.filter_by(
            user_id=admin.id, team_id=team.id
        ).one().is_coach is True

    # Idempotent re-run: no duplicates, no errors.
    with temp_app.app_context():
        result = runner.invoke(args=["seed"])
    assert result.exit_code == 0, result.output
    with temp_app.app_context():
        assert Organization.query.count() == 1
        assert Team.query.count() == 1
        assert PlayType.query.count() == 3
        assert User.query.filter_by(username="admin").count() == 1
        assert OrganizationMembership.query.count() == 1
        assert TeamAssignment.query.count() == 1


def test_flask_seed_preserves_foreign_playtype_ownership(
    temp_app, monkeypatch
):
    for var in ("ADMIN_EMAIL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    runner = temp_app.test_cli_runner()
    with temp_app.app_context():
        assert runner.invoke(args=["seed"]).exit_code == 0

    with temp_app.app_context():
        default_team = Team.query.one()
        other_org = Organization(name="Other Org", slug="other-org")
        db.session.add(other_org)
        db.session.flush()
        other_team = Team(
            name="Other Team", organization_id=other_org.id, slug="other-team"
        )
        db.session.add(other_team)
        db.session.flush()
        # A PlayType owned by another team must never be transferred away.
        offense = PlayType.query.filter_by(name="Offense").one()
        offense.team_id = other_team.id
        db.session.commit()
        default_team_id = default_team.id
        other_team_id = other_team.id

    with temp_app.app_context():
        result = runner.invoke(args=["seed"])
    assert result.exit_code == 0, result.output
    assert "owned by another team" in result.output
    assert "Offense" in result.output

    with temp_app.app_context():
        play_types = PlayType.query.all()
        assert len(play_types) == 3, "must not duplicate globally unique names"
        by_name = {pt.name: pt for pt in play_types}
        assert by_name["Offense"].team_id == other_team_id
        assert by_name["Defense"].team_id == default_team_id
        assert by_name["Special"].team_id == default_team_id


# ---------------------------------------------------------------------------
# root quick_start.py
# ---------------------------------------------------------------------------


def test_root_quick_start_seeds_playtypes_for_the_team(temp_app, monkeypatch):
    module = _load_module("root_quick_start_playtypes", ROOT_QUICK_START)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    module.setup_local_environment(app=temp_app)
    with temp_app.app_context():
        team = Team.query.one()
        _assert_default_play_types_on(temp_app, team)

    # Running again must stay idempotent (keyed by name, not re-inserting).
    module.setup_local_environment(app=temp_app)
    with temp_app.app_context():
        team = Team.query.one()
        assert PlayType.query.count() == 3
        assert all(pt.team_id == team.id for pt in PlayType.query.all())
        assert Organization.query.count() == 1
        assert Team.query.count() == 1


def test_root_quick_start_preserves_foreign_playtype(
    temp_app, monkeypatch, capsys
):
    module = _load_module("root_quick_start_playtypes_relink", ROOT_QUICK_START)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    module.setup_local_environment(app=temp_app)
    with temp_app.app_context():
        default_team = Team.query.one()
        org = Organization.query.one()
        other_team = Team(
            name="Other Team", organization_id=org.id, slug="other-team"
        )
        db.session.add(other_team)
        db.session.flush()
        PlayType.query.filter_by(name="Defense").one().team_id = other_team.id
        db.session.commit()
        default_team_id = default_team.id
        other_team_id = other_team.id
    capsys.readouterr()

    module.setup_local_environment(app=temp_app)
    output = capsys.readouterr().out
    assert "owned by another team" in output
    assert "Defense" in output
    with temp_app.app_context():
        play_types = PlayType.query.all()
        assert len(play_types) == 3
        by_name = {pt.name: pt for pt in play_types}
        assert by_name["Defense"].team_id == other_team_id
        assert by_name["Offense"].team_id == default_team_id
        assert by_name["Special"].team_id == default_team_id


# ---------------------------------------------------------------------------
# scripts/quick_start.py
# ---------------------------------------------------------------------------


def test_scripts_quick_start_creates_team_scoped_playtypes(temp_app, monkeypatch):
    module = _load_module("scripts_quick_start_playtypes", SCRIPTS_QUICK_START)
    monkeypatch.setattr(module, "create_app", lambda *a, **k: temp_app)
    for var in ("ADMIN_EMAIL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    module.quick_start()
    with temp_app.app_context():
        org = Organization.query.one()
        team = Team.query.one()
        assert org.slug
        assert team.slug == "default-team"
        _assert_default_play_types_on(temp_app, team)
        assert User.query.filter_by(username="admin").one()

    # Idempotent re-run.
    module.quick_start()
    with temp_app.app_context():
        assert Organization.query.count() == 1
        assert Team.query.count() == 1
        assert PlayType.query.count() == 3
        assert User.query.filter_by(username="admin").count() == 1


def test_scripts_quick_start_preserves_foreign_playtype(
    temp_app, monkeypatch, capsys
):
    module = _load_module("scripts_quick_start_playtypes_foreign", SCRIPTS_QUICK_START)
    monkeypatch.setattr(module, "create_app", lambda *a, **k: temp_app)
    for var in ("ADMIN_EMAIL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    module.quick_start()
    with temp_app.app_context():
        org = Organization.query.one()
        default_team = Team.query.one()
        other_team = Team(
            name="Other Team", organization_id=org.id, slug="other-team"
        )
        db.session.add(other_team)
        db.session.flush()
        PlayType.query.filter_by(name="Special").one().team_id = other_team.id
        db.session.commit()
        default_team_id = default_team.id
        other_team_id = other_team.id
    capsys.readouterr()

    module.quick_start()
    output = capsys.readouterr().out
    assert "owned by another team" in output
    assert "Special" in output
    with temp_app.app_context():
        play_types = PlayType.query.all()
        assert len(play_types) == 3
        by_name = {pt.name: pt for pt in play_types}
        assert by_name["Special"].team_id == other_team_id
        assert by_name["Offense"].team_id == default_team_id
        assert by_name["Defense"].team_id == default_team_id


# ---------------------------------------------------------------------------
# scripts/reset_empty.py
# ---------------------------------------------------------------------------


def test_scripts_reset_empty_creates_team_scoped_playtypes(temp_app, monkeypatch):
    module = _load_module("scripts_reset_empty_playtypes", SCRIPTS_RESET_EMPTY)
    monkeypatch.setattr(module, "create_app", lambda *a, **k: temp_app)
    for var in ("ADMIN_EMAIL", "ADMIN_USERNAME", "ADMIN_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    module.reset_db()
    with temp_app.app_context():
        org = Organization.query.one()
        team = Team.query.one()
        assert org.slug
        assert team.organization_id == org.id
        _assert_default_play_types_on(temp_app, team)
        admin = User.query.filter_by(username="admin").one()
        assert admin.organization_id == org.id
        assert OrganizationMembership.query.count() == 1
        assert TeamAssignment.query.count() == 1

    # Resetting again from a populated database must still succeed.
    module.reset_db()
    with temp_app.app_context():
        team = Team.query.one()
        assert PlayType.query.count() == 3
        assert all(pt.team_id == team.id for pt in PlayType.query.all())
