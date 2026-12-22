"""UI/UX audit round 2 regressions for the lineup card and rankings API."""

import re
from pathlib import Path

import pytest

from core.advanced_analytics import LineupAnalytics
from core.models import Lineup, LineupSegment

TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1] / "web" / "templates" / "lineup_card.html"
)


def _add_segment(
    db_session,
    game,
    players,
    *,
    possessions,
    points_scored=10,
    points_allowed=6,
    duration_seconds=120,
    lineup_id=None,
):
    segment = LineupSegment(
        game_id=game.id,
        start_timestamp=1,
        end_timestamp=2,
        players=list(players),
        lineup_hash=LineupAnalytics.generate_lineup_hash(list(players)),
        points_scored=points_scored,
        points_allowed=points_allowed,
        possessions=possessions,
        duration_seconds=duration_seconds,
        lineup_id=lineup_id,
    )
    db_session.add(segment)
    return segment


# ---------------------------------------------------------------------------
# Rankings: zero-possession lineups must never divide by zero
# ---------------------------------------------------------------------------


def test_rankings_min_zero_skips_zero_possession_lineups(db_session, sample_game):
    zero_players = ["Z1", "Z2", "Z3", "Z4", "Z5"]
    pos_players_a = ["A1", "A2", "A3", "A4", "A5"]
    pos_players_b = ["B1", "B2", "B3", "B4", "B5"]

    _add_segment(
        db_session,
        sample_game,
        zero_players,
        possessions=0,
        points_scored=0,
        points_allowed=0,
    )
    _add_segment(
        db_session,
        sample_game,
        pos_players_a,
        possessions=10,
        points_scored=10,
        points_allowed=6,
    )
    _add_segment(
        db_session,
        sample_game,
        pos_players_b,
        possessions=8,
        points_scored=12,
        points_allowed=8,
    )
    db_session.commit()

    # min=0 used to pass the zero-possession lineup into a division by zero.
    rankings = LineupAnalytics.get_lineup_efficiency_rankings(
        [sample_game.id], 0
    )
    assert len(rankings) == 2
    assert {r["possessions"] for r in rankings} == {10, 8}
    assert all(r["possessions"] > 0 for r in rankings)
    assert all(r["ortg"] is not None for r in rankings)

    by_possessions = {r["possessions"]: r for r in rankings}
    assert by_possessions[10]["ortg"] == pytest.approx(100.0)
    assert by_possessions[10]["drtg"] == pytest.approx(60.0)
    assert by_possessions[8]["ortg"] == pytest.approx(150.0)
    assert by_possessions[8]["drtg"] == pytest.approx(100.0)

    # Negative thresholds are normalised to 0 instead of crashing/empty.
    negative_min = LineupAnalytics.get_lineup_efficiency_rankings(
        [sample_game.id], -5
    )
    assert {r["possessions"] for r in negative_min} == {10, 8}

    # A stricter threshold still filters normally.
    strict = LineupAnalytics.get_lineup_efficiency_rankings(
        [sample_game.id], 9
    )
    assert [r["possessions"] for r in strict] == [10]


def test_rankings_api_min_possessions_zero_returns_positive_lineups(
    db_session, auth_client, sample_game
):
    _add_segment(
        db_session,
        sample_game,
        ["Z1", "Z2", "Z3", "Z4", "Z5"],
        possessions=0,
        points_scored=0,
        points_allowed=0,
    )
    _add_segment(
        db_session,
        sample_game,
        ["A1", "A2", "A3", "A4", "A5"],
        possessions=10,
        points_scored=10,
        points_allowed=6,
    )
    db_session.commit()

    response = auth_client.get(
        "/api/advanced/lineup/rankings?min_possessions=0"
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["min_possessions"] == 0
    assert len(payload["rankings"]) == 1
    assert payload["rankings"][0]["possessions"] == 10
    assert payload["rankings"][0]["ortg"] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# Lineup rename: CSRF header + visible error handling
# ---------------------------------------------------------------------------


def test_lineup_rename_accepts_csrf_token_when_enabled(
    app, db_session, auth_client, default_team
):
    lineup = Lineup(
        team_id=default_team.id,
        lineup_hash="b" * 64,
        players=["A", "B", "C", "D", "E"],
        display_name="Before",
    )
    db_session.add(lineup)
    db_session.commit()

    app.config["WTF_CSRF_ENABLED"] = True
    try:
        page = auth_client.get(f"/lineup/{lineup.id}")
        assert page.status_code == 200
        match = re.search(
            r'<meta name="csrf-token" content="([^"]+)"', page.get_data(as_text=True)
        )
        assert match, "base.html must expose the CSRF token meta tag"
        token = match.group(1)

        # Without the header (the old template behaviour), Flask-WTF rejects.
        missing = auth_client.put(
            f"/api/advanced/lineup/{lineup.id}",
            json={"display_name": "No Token"},
        )
        assert missing.status_code == 400

        # With X-CSRFToken populated from the meta tag, the rename succeeds.
        ok = auth_client.put(
            f"/api/advanced/lineup/{lineup.id}",
            json={"display_name": "Bench Mob"},
            headers={"X-CSRFToken": token},
        )
        assert ok.status_code == 200
        assert ok.get_json()["success"] is True
        db_session.expire_all()
        assert db_session.get(Lineup, lineup.id).display_name == "Bench Mob"
    finally:
        app.config["WTF_CSRF_ENABLED"] = False


def test_lineup_template_wires_csrf_and_handles_errors():
    html = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert 'meta[name="csrf-token"]' in html
    assert "function csrfToken()" in html
    assert "'X-CSRFToken': csrfToken()" in html
    assert "response.ok" in html
    assert "setSaveStatus" in html
    assert "Could not save name" in html


# ---------------------------------------------------------------------------
# Template-local contrast invariants
# ---------------------------------------------------------------------------


def _rule_body(css: str, selector: str) -> str:
    match = re.search(
        r"(?m)^\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css
    )
    assert match, f"missing CSS rule for {selector}"
    return match.group(1)


def _relative_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip("#")
    rgb = [int(hex_color[i : i + 2], 16) / 255 for i in (0, 2, 4)]

    def channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(foreground: str, background: str) -> float:
    l1 = _relative_luminance(foreground)
    l2 = _relative_luminance(background)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def test_lineup_template_contrast_invariants():
    html = TEMPLATE_PATH.read_text(encoding="utf-8")

    section_title = _rule_body(html, ".section-title")
    assert re.search(r"color:\s*var\(--hs-surface", section_title)
    assert _contrast("#f3efe6", "#12161d") >= 4.5

    subvalue = _rule_body(html, ".stat-card-subvalue")
    subvalue_color = re.search(r"color:\s*(#[0-9a-fA-F]{6})", subvalue)
    assert subvalue_color, "subvalue needs an explicit dark muted colour"
    assert _contrast(subvalue_color.group(1), "#ffffff") >= 4.5

    btn_light = _rule_body(html, ".lineup-header a.btn-light")
    assert re.search(r"color:\s*var\(--hs-ink", btn_light)
    assert _contrast("#1a1714", "#ffffff") >= 4.5

    placeholder = _rule_body(html, ".lineup-name-edit::placeholder")
    opacity_match = re.search(r"color:\s*rgba\(255,\s*255,\s*255,\s*([0-9.]+)\)", placeholder)
    assert opacity_match and float(opacity_match.group(1)) >= 0.85
