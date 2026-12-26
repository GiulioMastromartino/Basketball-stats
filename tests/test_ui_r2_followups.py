"""Regression tests for round-2 UI audit follow-up fixes on the father branch."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def test_players_table_stat_colors_are_accessible_on_light_cards():
    html = _read("web/templates/players_table.html")
    # Teal/orange design tokens on white cards failed contrast; inline stat
    # colours now use WCAG-readable dark teal/green/cyan shades.
    assert 'style="color: var(--primary);"' not in html
    assert 'style="color: var(--success);"' not in html
    assert 'style="color: var(--info);"' not in html
    assert "color: #0f766e;" in html
    assert "color: #166534;" in html
    assert "color: #0e7490;" in html
    assert ".flag-good { color: #0e7490;" in html
    assert ".flag-poor { color: #b02a37;" in html


def test_theme_css_followup_contrast_rules():
    css = _read("web/static/css/style.css")
    # Analytics header link sits on the light header surface.
    header_rule = css[css.index(".app-main .header a") :]
    assert "color: #0f766e;" in header_rule[:200]
    # Checked radio/checkbox labels stay readable on dark teal / red fills.
    assert ".app-main .btn-check:checked + .btn-outline-primary" in css
    assert ".app-main .btn-check:checked + .btn-outline-danger" in css
    assert "color: #fff8eb !important;" in css
    # Outline-info buttons inside light cards use a dark cyan ink.
    assert ".btn-outline-info" in css
    assert "color: #0e7490;" in css


def test_lineups_checked_filter_contrast_rule_present():
    from web.routes import main as _main  # noqa: F401 (ensures app imports)

    css = _read("web/static/css/style.css")
    block = css[css.index(".btn-check:checked + .btn-outline-primary") :]
    assert "background-color: #0f766e;" in block[:400]
    assert "color: #fff8eb !important;" in block[:400]


def test_upload_game_outline_buttons_use_defined_variants():
    html = _read("web/templates/upload_game.html")
    assert 'class="btn btn-outline"' not in html
    assert 'class="btn btn-outline-secondary"' in html
    assert 'id="wiz-revalidate" class="btn btn-outline-primary"' in html
    assert 'id="pdf-wiz-revalidate" class="btn btn-outline-primary"' in html


def test_opponent_detail_accent_values_readable_on_cream():
    html = _read("web/templates/opponent_detail.html")
    assert ".od-kpi__value--cool" in html
    block = html[html.index(".od-kpi__value--cool") :]
    assert "color: #0f766e;" in block[:120]
    cell = html[html.index(".c-cool") :]
    assert "color: #0f766e;" in cell[:120]
    assert ".c-gold" in html
    assert "color: #92400e;" in cell[:400]
    scorers = html[html.index(".od-scorers .pts-val") :]
    assert "color: #b23c00;" in scorers[:120]
    assert "color: #92400e;" in scorers[:260]
    assert "color: #0f766e;" in scorers[:400]
