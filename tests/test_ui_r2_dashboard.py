"""Regression tests for UI/UX audit round 2 dashboard/GM fixes.

Covers:
1. Dashboard home ("/") season + team scoping of games, record and players.
2. GM dashboard team player counts unioning the active roster with
   stat-derived players, and the checklist has_players flag derived from it.
3. Template-local contrast CSS for links and outline-primary buttons inside
   cards on /gm/dashboard.
"""

import re
from pathlib import Path

from core.models import (
    Game,
    OrganizationMembership,
    Player,
    PlayerStat,
    Season,
    Team,
    TeamAssignment,
    db,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _metric_value(html, label):
    match = re.search(
        r'<div class="label">\s*'
        + re.escape(label)
        + r'\s*</div>\s*<div class="value">\s*(.*?)\s*</div>',
        html,
        re.S,
    )
    assert match, f"metric {label!r} not found"
    text = re.sub(r"<[^>]+>", " ", match.group(1))
    return re.sub(r"\s+", " ", text).strip()


def _team_card_players(html, team_name):
    match = re.search(
        r'<h5 class="card-title mb-1">\s*'
        + re.escape(team_name)
        + r'\s*</h5>.*?<div class="label"[^>]*>Players</div>\s*'
        r'<div class="value"[^>]*>(\d+)</div>',
        html,
        re.S,
    )
    assert match, f"team card for {team_name!r} not found"
    return int(match.group(1))


def _checklist_item(html, text):
    for match in re.finditer(r"<li>(.*?)</li>", html, re.S):
        if text in match.group(1):
            return match.group(1)
    raise AssertionError(f"checklist item {text!r} not found")


def _make_season(db_session, team, name, start_date, end_date, active=False):
    season = Season(
        team_id=team.id,
        name=name,
        start_date=start_date,
        end_date=end_date,
        is_active=active,
    )
    db_session.add(season)
    db_session.commit()
    return season


def _add_game(db_session, team, season, opponent, result, team_score,
              opponent_score, sort_date, stats):
    game = Game(
        team_id=team.id,
        date=sort_date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result=result,
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
        season_id=season.id if season is not None else None,
    )
    db_session.add(game)
    db_session.flush()
    for player_name, minutes in stats:
        db_session.add(
            PlayerStat(
                game_id=game.id,
                player_name=player_name,
                minutes=minutes,
            )
        )
    db_session.commit()
    return game


def _relative_luminance(hex_color):
    value = hex_color.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    channels = []
    for index in (0, 2, 4):
        channel = int(value[index:index + 2], 16) / 255.0
        if channel <= 0.03928:
            channels.append(channel / 12.92)
        else:
            channels.append(((channel + 0.055) / 1.055) ** 2.4)
    return (
        0.2126 * channels[0]
        + 0.7152 * channels[1]
        + 0.0722 * channels[2]
    )


def _contrast_ratio(first, second):
    light, dark = sorted(
        (_relative_luminance(first), _relative_luminance(second)),
        reverse=True,
    )
    return (light + 0.05) / (dark + 0.05)


# ---------------------------------------------------------------------------
# 1. Dashboard season + team scoping
# ---------------------------------------------------------------------------


def test_index_scopes_games_and_players_to_team_and_season(
    admin_client, db_session, default_org, default_team
):
    season_one = _make_season(
        db_session, default_team, "2024/2025", "2024-09-01", "2025-06-30",
        active=True,
    )
    season_two = _make_season(
        db_session, default_team, "2025/2026", "2025-09-01", "2026-06-30",
    )
    other_team = Team(
        name="Other Team", organization_id=default_org.id, slug="other-team"
    )
    db_session.add(other_team)
    db_session.commit()

    _add_game(
        db_session, default_team, season_one, "Opp A", "W", 80, 70,
        "2024-12-01",
        [("Alice", "25:00"), ("Bob", "30:00"), ("Bench Zero", "00:00")],
    )
    _add_game(
        db_session, default_team, season_one, "Opp B", "L", 60, 75,
        "2025-01-10",
        [("Alice", "20:00"), ("Bob", "10:00")],
    )
    _add_game(
        db_session, default_team, season_two, "Opp C", "W", 90, 80,
        "2026-01-15",
        [("Alice", "20:00"), ("Carol", "15:00")],
    )
    # Another team's game/player must never leak into this team's dashboard.
    _add_game(
        db_session, other_team, season_one, "Opp X", "W", 100, 50,
        "2024-12-02",
        [("Zombie", "30:00")],
    )

    # Default (all seasons): only this team's games/players.
    resp = admin_client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "3"
    assert _metric_value(html, "Active Players") == "3"
    assert _metric_value(html, "Record") == "2W - 1L"
    assert _metric_value(html, "Win Rate") == "66.7%"

    # Season one via query override.
    resp = admin_client.get(f"/?season={season_one.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "2"
    assert _metric_value(html, "Active Players") == "2"
    assert _metric_value(html, "Record") == "1W - 1L"
    assert _metric_value(html, "Win Rate") == "50.0%"

    # The selection persists in session for subsequent dashboard visits.
    resp = admin_client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "2"
    assert _metric_value(html, "Active Players") == "2"

    # Season two via query override.
    resp = admin_client.get(f"/?season={season_two.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "1"
    assert _metric_value(html, "Active Players") == "2"
    assert _metric_value(html, "Record") == "1W - 0L"
    assert _metric_value(html, "Win Rate") == "100.0%"

    # Explicit ALL restores the full team scope.
    resp = admin_client.get("/?season=ALL")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "3"
    assert _metric_value(html, "Active Players") == "3"


def test_index_includes_active_roster_players_without_games(
    admin_client, db_session, default_team
):
    """Roster-only team with no games reports its active players on "/"."""
    db_session.add(Player(team_id=default_team.id, name="Roster One", active=True))
    db_session.add(Player(team_id=default_team.id, name="Roster Two", active=True))
    db_session.add(Player(team_id=default_team.id, name="Inactive Guy", active=False))
    db_session.commit()

    resp = admin_client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "0"
    assert _metric_value(html, "Active Players") == "2"
    assert _metric_value(html, "Record") == "0W - 0L"


def test_index_season_scope_unions_roster_with_season_stats(
    admin_client, db_session, default_team
):
    season_one = _make_season(
        db_session, default_team, "2024/2025", "2024-09-01", "2025-06-30",
        active=True,
    )
    season_two = _make_season(
        db_session, default_team, "2025/2026", "2025-09-01", "2026-06-30",
    )
    db_session.add(Player(team_id=default_team.id, name="Roster One", active=True))
    db_session.commit()
    _add_game(
        db_session, default_team, season_one, "Opp A", "W", 80, 70,
        "2024-12-01",
        [("Stat One", "25:00"), ("roster one", "20:00")],
    )
    _add_game(
        db_session, default_team, season_two, "Opp B", "W", 85, 75,
        "2026-01-15",
        [("Stat Two", "18:00")],
    )

    # All seasons: roster player + Stat One + Stat Two (case-insensitive dedupe).
    resp = admin_client.get("/?season=ALL")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "2"
    assert _metric_value(html, "Active Players") == "3"

    # Each season still includes the active roster player.
    resp = admin_client.get(f"/?season={season_one.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "1"
    assert _metric_value(html, "Active Players") == "2"

    resp = admin_client.get(f"/?season={season_two.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _metric_value(html, "Total Games") == "1"
    assert _metric_value(html, "Active Players") == "2"


# ---------------------------------------------------------------------------
# 2. GM dashboard player counts + checklist
# ---------------------------------------------------------------------------


def test_gm_dashboard_counts_union_of_stats_and_active_roster(
    admin_client, admin_user, db_session, default_org, default_team
):
    # default_team is stat-only: no Player roster rows, 3 players with
    # recorded minutes (plus zero-minute/empty rows that must be ignored).
    _add_game(
        db_session, default_team, None, "Opp 1", "W", 80, 70, "2024-12-01",
        [
            ("Stat One", "25:00"),
            ("Stat Two", "18:00"),
            ("Bench Zero", "00:00"),
            ("Empty Minutes", ""),
            ("Null Minutes", None),
        ],
    )
    _add_game(
        db_session, default_team, None, "Opp 2", "L", 70, 75, "2024-12-08",
        [
            ("Stat Two", "22:00"),
            ("Stat Three", "10:00"),
            ("Zero String", "0"),
        ],
    )

    roster_team = Team(
        name="Roster Team", organization_id=default_org.id, slug="roster-team"
    )
    db_session.add(roster_team)
    db_session.flush()
    db_session.add(
        TeamAssignment(user_id=admin_user.id, team_id=roster_team.id, is_coach=True)
    )
    db_session.add(Player(team_id=roster_team.id, name="Roster One", active=True))
    db_session.add(Player(team_id=roster_team.id, name="Roster Two", active=True))
    db_session.add(Player(team_id=roster_team.id, name="Inactive Guy", active=False))

    # Mixed team: roster player also appears in stats with different casing
    # plus another stat-only player; deduplicate case-insensitively.
    mixed_team = Team(
        name="Mixed Team", organization_id=default_org.id, slug="mixed-team"
    )
    db_session.add(mixed_team)
    db_session.flush()
    db_session.add(
        TeamAssignment(user_id=admin_user.id, team_id=mixed_team.id, is_coach=True)
    )
    db_session.add(Player(team_id=mixed_team.id, name="Mix Roster", active=True))
    db_session.commit()
    _add_game(
        db_session, mixed_team, None, "Opp M", "W", 88, 80, "2024-12-11",
        [("mix roster", "20:00"), ("Mix Stat", "12:00")],
    )

    resp = admin_client.get("/gm/dashboard")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert _team_card_players(html, default_team.name) == 3
    assert _team_card_players(html, roster_team.name) == 2
    assert _team_card_players(html, mixed_team.name) == 2
    assert _metric_value(html, "Active Players") == "7"


def test_gm_checklist_has_players_true_for_stat_only_team(
    admin_client, db_session, default_team
):
    _add_game(
        db_session, default_team, None, "Opp 1", "W", 80, 70, "2024-12-01",
        [("Stat One", "25:00"), ("Stat Two", "18:00")],
    )
    resp = admin_client.get("/gm/dashboard")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert _team_card_players(html, default_team.name) == 2
    assert _metric_value(html, "Active Players") == "2"
    item = _checklist_item(html, "Add players")
    assert "✅" in item
    assert "⬜" not in item


def test_gm_checklist_has_players_false_without_active_or_recorded_players(
    admin_client, db_session, default_team
):
    db_session.add(
        Player(team_id=default_team.id, name="Inactive Guy", active=False)
    )
    db_session.commit()
    _add_game(
        db_session, default_team, None, "Opp 1", "W", 80, 70, "2024-12-01",
        [("Bench Zero", "00:00"), ("Zero String", "0")],
    )
    resp = admin_client.get("/gm/dashboard")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert _team_card_players(html, default_team.name) == 0
    assert _metric_value(html, "Active Players") == "0"
    item = _checklist_item(html, "Add players")
    assert "⬜" in item
    assert "✅" not in item


# ---------------------------------------------------------------------------
# 3. Template-local contrast CSS
# ---------------------------------------------------------------------------


def test_gm_dashboard_card_links_have_readable_contrast():
    template = (
        Path(__file__).resolve().parent.parent
        / "web"
        / "templates"
        / "gm"
        / "dashboard.html"
    )
    source = template.read_text(encoding="utf-8")
    style_match = re.search(r"<style>(.*?)</style>", source, re.S)
    assert style_match, "gm/dashboard.html must define template-local CSS"
    css = re.sub(r"/\*.*?\*/", "", style_match.group(1), flags=re.S)
    assert ".page-hero" not in css, "local CSS must not restyle hero buttons"
    assert "#2ec4b6" not in css.lower()

    card_bg = "#f3efe6"
    link_match = re.search(
        r"\.app-main\s+\.card\s+a(?::not\(\.btn\))?\s*\{([^}]*)\}", css
    )
    assert link_match, "missing card link color rule"
    link_color = re.search(
        r"(?<!-)color:\s*(#[0-9a-fA-F]{6})", link_match.group(1)
    )
    assert link_color, "card link rule must declare an explicit color"
    assert _contrast_ratio(link_color.group(1), card_bg) >= 4.5

    button_match = re.search(
        r"\.app-main\s+\.card\s+\.btn-outline-primary\s*\{([^}]*)\}", css
    )
    assert button_match, "missing card outline-primary rule"
    button_body = button_match.group(1)
    button_color = re.search(
        r"(?<!-)color:\s*(#[0-9a-fA-F]{6})", button_body
    )
    assert button_color, "outline-primary rule must declare an explicit color"
    assert _contrast_ratio(button_color.group(1), card_bg) >= 4.5
    border_color = re.search(
        r"border-color:\s*(#[0-9a-fA-F]{6})", button_body
    )
    assert border_color, "outline-primary rule must declare border-color"
    assert _contrast_ratio(border_color.group(1), card_bg) >= 4.5

    # Hover state flips to a dark background with light text -> readable too.
    hover_match = re.search(
        r"\.app-main\s+\.card\s+\.btn-outline-primary:hover[^{]*\{([^}]*)\}",
        css,
    )
    assert hover_match, "missing card outline-primary hover rule"
    hover_bg = re.search(
        r"background-color:\s*(#[0-9a-fA-F]{6})", hover_match.group(1)
    )
    hover_color = re.search(
        r"(?<!-)color:\s*(#[0-9a-fA-F]{6})", hover_match.group(1)
    )
    assert hover_bg and hover_color
    assert _contrast_ratio(hover_bg.group(1), hover_color.group(1)) >= 4.5

    # Active (pressed) state must also pair the dark background with light text.
    active_match = re.search(
        r"\.app-main\s+\.card\s+\.btn-outline-primary:active[^{]*\{([^}]*)\}",
        css,
    )
    assert active_match, "missing card outline-primary :active rule"
    active_bg = re.search(
        r"background-color:\s*(#[0-9a-fA-F]{6})", active_match.group(1)
    )
    active_color = re.search(
        r"(?<!-)color:\s*(#[0-9a-fA-F]{6})", active_match.group(1)
    )
    assert active_bg and active_color
    assert _contrast_ratio(active_bg.group(1), active_color.group(1)) >= 4.5
