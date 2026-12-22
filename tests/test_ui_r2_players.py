"""Regression tests for the round-2 Players UI contrast audit fixes.

Covers the template-local CSS overrides owned by the Players UI subagent:

1. ``players.html`` Team Total card is opaque light (tinted over the card
   surface) so its dark ink is readable, and dark page-hero header buttons
   use light ink.
2. ``players_table.html`` header sort links/text/icons and the hero
   "Download All" action are readable on their backgrounds.
3. ``player_detail.html`` web section headings are light on the dark app
   body while PDF mode keeps the original dark headings; header buttons
   and stat subvalues stay readable; works for player and team detail.
4. ``player_game_detail.html`` game-log cells and the BACK button are light
   on the dark page.
"""

import io
import re
from pathlib import Path

from flask import render_template

from core.models import Game, PlayerStat, db
from core.services.analytics_service import AnalyticsService


TEMPLATES = Path(__file__).resolve().parents[1] / "web" / "templates"


def _template(name):
    return (TEMPLATES / name).read_text(encoding="utf-8")


def _rules(css, selector):
    """Return every declaration block whose selector list includes selector."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    blocks = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        selectors = [
            re.sub(r"\s+", " ", part.strip())
            for part in match.group(1).split(",")
        ]
        if selector in selectors:
            blocks.append(match.group(2))
    assert blocks, f"missing CSS rule for {selector!r}"
    return "\n".join(blocks)


def _rule(css, selector):
    return _rules(css, selector)


def _seed_game(db_session, default_team):
    game = Game(
        team_id=default_team.id,
        date="01-03-2026",
        opponent="Audit Opponent",
        team_score=82,
        opponent_score=71,
        result="W",
        game_type="Season",
        sort_date="2026-03-01",
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Fernandez",
            minutes="28:00",
            points=18,
            fgm=7,
            fga=14,
            tpm=2,
            tpa=5,
            ftm=2,
            fta=3,
            reb=6,
            oreb=2,
            dreb=4,
            ast=4,
            stl=2,
            blk=1,
            tov=2,
            pf=1,
            plus_minus=8,
        )
    )
    db_session.commit()
    return game


def test_players_cards_team_total_and_hero_button_contrast(
    auth_client, db_session, default_team
):
    template = _template("players.html")

    total_rule = _rule(template, ".team-total-card")
    assert "background-color: var(--hs-surface)" in total_rule
    assert "background-image: linear-gradient(" in total_rule
    # The old bare translucent gradient painted over the dark body.
    assert (
        "background: linear-gradient(135deg, rgba(23,162,162,0.12),"
        not in template
    )

    hero_btn = _rule(
        template, ".app-main .page-hero .btn-outline-secondary"
    )
    assert "color: #fff8eb" in hero_btn
    assert "rgba(255, 248, 235, 0.38)" in hero_btn

    _seed_game(db_session, default_team)
    response = auth_client.get("/players")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'class="player-card team-total-card"' in html
    assert "Team Total" in html
    assert "Download All" in html
    assert "background-color: var(--hs-surface)" in html


def test_players_table_header_sort_links_and_hero_button_contrast(
    auth_client, db_session, default_team
):
    template = _template("players_table.html")

    sort_rule = _rule(
        template, ".app-main #playersTable thead .sort-link"
    )
    assert "color: var(--hs-ink)" in sort_rule

    header_rule = _rule(
        template, ".app-main #playersTable thead .header-content"
    )
    assert "color: var(--hs-ink)" in header_rule

    active_icon = _rule(
        template, ".app-main #playersTable thead .sort-icon.active-sort"
    )
    assert "color: var(--hs-ink)" in active_icon
    assert "var(--primary)" not in active_icon

    hero_btn = _rule(
        template, ".app-main .page-hero .btn-outline-secondary"
    )
    assert "color: #fff8eb" in hero_btn

    _seed_game(db_session, default_team)
    response = auth_client.get("/players?view=table")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="playersTable"' in html
    assert "TEAM TOTAL" in html
    assert "Download All" in html
    assert "color: var(--hs-ink)" in html


def test_player_detail_web_and_pdf_contrast(
    app, auth_client, db_session, default_team
):
    template = _template("player_detail.html")
    assert "color: #5f5a52" in _rule(template, ".stat-card-subvalue")
    assert "color: #999;" not in template

    web_block = template.split("{% if not pdf_mode %}", 1)[1].split(
        "{% endif %}", 1
    )[0]
    assert "color: var(--hs-surface)" in _rule(web_block, ".section-title")
    assert "border-bottom-color: rgba(255, 248, 235, 0.18)" in _rule(
        web_block, ".section-title"
    )
    assert "color: var(--hs-ink)" in _rule(
        web_block, ".app-main .player-header .btn-light"
    )
    outline_light = _rule(
        web_block, ".app-main .player-header .btn-outline-light"
    )
    assert "color: #fff8eb" in outline_light

    _seed_game(db_session, default_team)

    player_response = auth_client.get("/player/Fernandez")
    assert player_response.status_code == 200
    player_html = player_response.get_data(as_text=True)
    assert "Advanced Metrics Breakdown" in player_html
    assert "Game Log" in player_html
    assert "color: var(--hs-surface)" in player_html
    assert "color: #5f5a52" in player_html

    team_response = auth_client.get("/team-detail")
    assert team_response.status_code == 200
    team_html = team_response.get_data(as_text=True)
    assert "color: var(--hs-surface)" in team_html
    assert "color: #5f5a52" in team_html

    # PDF mode (used by the player pages archive) must keep dark headings on
    # the white PDF page and must not emit the web-only light override.
    with app.test_request_context("/player/Fernandez"):
        context = AnalyticsService.build_player_detail(
            "Fernandez", "ALL", team_id=default_team.id
        )
        pdf_html = render_template(
            "player_detail.html",
            pdf_mode=True,
            report_url="",
            back_url="",
            **context,
        )
    assert "Web only: section headings" not in pdf_html
    assert "var(--hs-surface)" not in pdf_html
    assert "color: #2d3748;" in pdf_html
    assert "border-bottom: 2px solid #e2e8f0;" in pdf_html

    pdf_response = auth_client.get("/reports/player/Fernandez/report.pdf")
    assert pdf_response.status_code == 200
    assert pdf_response.content_type == "application/pdf"
    assert pdf_response.data.startswith(b"%PDF")

    from pdfminer.high_level import extract_text

    text = extract_text(io.BytesIO(pdf_response.data)).upper()
    assert "FERNANDEZ" in text


def test_player_game_detail_dark_table_and_back_button_contrast(
    auth_client, db_session, default_team
):
    template = _template("player_game_detail.html")

    td_rule = _rule(template, ".game-log-table td")
    assert "color: var(--text-main)" in td_rule

    back_btn = _rule(
        template, ".app-main .player-header .btn-outline-secondary"
    )
    assert "color: var(--text-main)" in back_btn
    assert "rgba(255, 255, 255, 0.35)" in back_btn

    _seed_game(db_session, default_team)
    response = auth_client.get("/player/Fernandez/game-detail")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Fernandez" in html
    assert "COMPLETE_GAME_HISTORY" in html
    assert "game-log-table" in html
    assert "color: var(--text-main)" in html
