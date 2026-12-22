"""Regression tests for the UI audit round 2 theme/contrast fixes.

These cover the shared CSS rules in web/static/css/style.css and the
corresponding template fixes for dark-canvas headings, inactive tabs,
play-builder sidebar labels and the advanced game report header.
"""

from pathlib import Path

from core.models import Play, TrainingSession


ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = ROOT / "web" / "static" / "css" / "style.css"
TEMPLATES = ROOT / "web" / "templates"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Shared stylesheet rules
# ---------------------------------------------------------------------------


class TestContrastStylesheet:
    def test_anchor_solid_buttons_keep_readable_variant_text(self):
        css = _read(STYLE_CSS)
        for variant in ("primary", "secondary", "success", "danger"):
            assert f"a.btn-{variant}" in css
        assert "color: #ffffff;" in css
        for variant in ("light", "warning", "info"):
            assert f"a.btn-{variant}" in css
        assert "color: #1a1714;" in css

    def test_outline_buttons_are_light_on_dark_canvas_and_dark_on_light_surfaces(self):
        css = _read(STYLE_CSS)
        # Default dark-canvas outline buttons use light tones.
        assert ".app-main .btn-outline-secondary {" in css
        assert "color: #e8e2d6;" in css
        assert ".app-main .btn-outline-danger {" in css
        assert "color: #ff9aa8;" in css

        # Light surfaces scope dark ink / dark red for outline buttons.
        light_surface = (
            ":is(.card, .modal-content, .player-card, .panel-surface, "
            ".panel, .chart-container, .stat-card, .table-container)"
        )
        assert light_surface in css
        for surface in ("card", "modal-content", "player-card", "panel-surface",
                        "panel", "chart-container", "stat-card"):
            assert f".{surface}" in light_surface
        assert "color: var(--hs-ink);" in css
        assert "color: #9f2638;" in css

    def test_light_surface_links_primary_and_text_use_dark_wcag_tones(self):
        css = _read(STYLE_CSS)
        assert "a:not(.btn)" in css
        assert "color: #0f766e;" in css
        assert ".text-primary" in css
        assert "color: #b23c00 !important;" in css
        assert ".btn-outline-primary" in css

    def test_dark_canvas_text_helpers_and_admin_tabs(self):
        css = _read(STYLE_CSS)
        assert ".app-main .text-on-dark" in css
        assert "color: #fff8eb !important;" in css
        assert ".app-main .text-muted-on-dark" in css
        assert "color: #cbd5e1 !important;" in css
        assert ".app-main .nav-tabs.admin-tabs .nav-link" in css
        assert "color: #cbd5e1;" in css
        assert ".app-main .nav-tabs.admin-tabs .nav-link.active" in css

    def test_badge_and_team_total_contrast_rules(self):
        css = _read(STYLE_CSS)
        assert ".app-main .badge.bg-primary" in css
        assert ".app-main .badge.bg-info" in css
        assert ".app-main .badge.bg-light" in css
        assert ".app-main .player-card.team-total-card" in css
        assert "background-color: var(--hs-surface);" in css


# ---------------------------------------------------------------------------
# Template-level fixes
# ---------------------------------------------------------------------------


class TestTemplateThemeFixes:
    def test_game_detail_nav_pills_light_on_dark_and_dark_on_light_subtabs(self):
        html = _read(TEMPLATES / "game_detail.html")
        assert ".nav-pills .nav-link {\n        color: #cbd5e1;" in html
        assert ".nav-pills .nav-link {\n        color: #4a5568;" not in html
        assert "#comboSubTabs .nav-link:not(.active)" in html
        assert "color: #1a1714;" in html
        assert ".pm-na { color: #6b7280;" in html

    def test_admin_heading_and_tabs(self):
        html = _read(TEMPLATES / "auth" / "admin.html")
        assert '<h2 class="text-on-dark">Admin Panel</h2>' in html
        assert 'class="nav nav-tabs admin-tabs' in html

    def test_analytics_championship_heading_and_muted_copy(self):
        html = _read(TEMPLATES / "analytics_championship.html")
        assert '<h2 class="text-on-dark">' in html
        assert 'class="text-muted-on-dark small mb-0" for="source"' in html
        assert 'class="text-muted-on-dark small">Computed from' in html
        assert 'class="text-muted-on-dark small">{{ snapshot.meta.competition }}' in html

    def test_plays_detail_heading_and_sequence_badge(self):
        html = _read(TEMPLATES / "plays" / "detail.html")
        assert '<h2 class="mb-1 text-on-dark">' in html
        assert '<div class="text-muted-on-dark">' in html
        assert "badge-light" not in html
        assert 'class="badge bg-light text-dark border ms-auto"' in html

    def test_plays_create_sidebar_labels_dark_and_readable_teal(self):
        html = _read(TEMPLATES / "plays" / "create.html")
        assert "--primary-teal: #006e6a;" in html
        assert "color: var(--text-dark);" in html
        # Both bottom-right sidebar labels carry explicit dark text.
        assert html.count('class="text-center small cursor-pointer" style="color: var(--text-dark);"') == 2
        assert "Watch Tutorial" in html
        assert "Load Example" in html
        # Sidebar section titles are no longer light grey on white.
        assert "color: #555;" in html
        assert "color: #888;" not in html

    def test_lineup_combinations_heading_and_subtitle(self):
        html = _read(TEMPLATES / "game_lineup_combinations.html")
        assert '<h2 class="mb-1 text-on-dark">Game Lineup Combinations</h2>' in html
        assert '<p class="text-muted-on-dark mb-0">' in html

    def test_advanced_game_report_header_and_top_performers(self):
        html = _read(TEMPLATES / "reports" / "advanced_game_report.html")
        assert "linear-gradient(135deg, var(--primary) 0%, var(--secondary) 100%)" not in html
        assert "background: linear-gradient(135deg, #1a2029 0%, #2a2420 45%, #3d1810 100%);" in html
        assert "color: #e8e2d6;" in html
        assert '<h5 class="text-muted-on-dark text-uppercase mb-3">Top Performers</h5>' in html
        # Light-card values use dark teal instead of low-contrast brand teal.
        assert "color: #0f766e;" in html


# ---------------------------------------------------------------------------
# Rendered pages
# ---------------------------------------------------------------------------


class TestRenderedThemePages:
    def test_admin_page_renders_light_heading_and_admin_tabs(self, admin_client):
        resp = admin_client.get("/admin")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'class="text-on-dark">Admin Panel</h2>' in html
        assert "nav nav-tabs admin-tabs" in html

    def test_championship_page_renders_dark_canvas_copy_classes(self, admin_client):
        resp = admin_client.get("/analytics/championship")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert '<h2 class="text-on-dark">' in html
        assert 'class="text-muted-on-dark small mb-0" for="source"' in html
        assert 'class="text-muted-on-dark small">Computed from' in html

    def test_plays_library_and_detail_pages_render(self, admin_client, db_session,
                                                     default_team):
        play = Play(name="Audit Play", play_type="Offense", team_id=default_team.id)
        db_session.add(play)
        db_session.commit()

        listing = admin_client.get("/plays/")
        assert listing.status_code == 200
        listing_html = listing.get_data(as_text=True)
        assert "btn-outline-secondary" in listing_html

        detail = admin_client.get(f"/plays/{play.id}")
        assert detail.status_code == 200
        detail_html = detail.get_data(as_text=True)
        assert '<h2 class="mb-1 text-on-dark">' in detail_html
        assert 'class="badge bg-light text-dark border ms-auto"' in detail_html

    def test_plays_create_page_renders_dark_sidebar_labels(self, auth_client):
        resp = auth_client.get("/plays/create")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Watch Tutorial" in html
        assert "Load Example" in html
        assert html.count('style="color: var(--text-dark);"') >= 2
        assert "--primary-teal: #006e6a;" in html

    def test_game_detail_and_lineup_combinations_render(self, admin_client, sample_game):
        detail = admin_client.get(f"/game/{sample_game.id}")
        assert detail.status_code == 200
        html = detail.get_data(as_text=True)
        assert "color: #cbd5e1;" in html
        assert "#comboSubTabs .nav-link:not(.active)" in html
        assert "Export Raw Data" in html
        assert "Delete Game" in html

        combos = admin_client.get(f"/game/{sample_game.id}/lineup-combinations")
        assert combos.status_code == 200
        combo_html = combos.get_data(as_text=True)
        assert '<h2 class="mb-1 text-on-dark">Game Lineup Combinations</h2>' in combo_html
        assert '<p class="text-muted-on-dark mb-0">' in combo_html

    def test_training_detail_and_players_pages_render(self, admin_client, db_session,
                                                      default_team):
        session = TrainingSession(
            title="Audit Training",
            session_date="2025-12-20",
            team_id=default_team.id,
        )
        db_session.add(session)
        db_session.commit()

        detail = admin_client.get(f"/trainings/{session.id}")
        assert detail.status_code == 200
        html = detail.get_data(as_text=True)
        assert "All Sessions" in html
        assert "btn-outline-secondary" in html
        assert "btn-outline-danger" in html

        players = admin_client.get("/players")
        assert players.status_code == 200
        players_html = players.get_data(as_text=True)
        assert "btn-outline-secondary" in players_html
        assert "btn-outline-primary" in players_html

    def test_advanced_report_and_glossary_render(self, admin_client, sample_game):
        report = admin_client.get(f"/game/{sample_game.id}/advanced-report")
        assert report.status_code == 200
        html = report.get_data(as_text=True)
        assert "linear-gradient(135deg, #1a2029 0%, #2a2420 45%, #3d1810 100%)" in html
        assert '<h5 class="text-muted-on-dark text-uppercase mb-3">Top Performers</h5>' in html

        glossary = admin_client.get("/glossary")
        assert glossary.status_code == 200
        glossary_html = glossary.get_data(as_text=True)
        assert 'class="text-primary"' in glossary_html
        assert "style.css" in glossary_html
