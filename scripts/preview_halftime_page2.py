"""Render three candidate page-2 designs for the halftime PDF.

Usage: venv/bin/python scripts/preview_halftime_page2.py [rescue_json]

Builds a first-half payload from a live rescue export (default: the
Street Ballers game), renders the existing page 1 plus each candidate
page 2, and writes one combined PDF per variant for comparison.
"""

import base64
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from jinja2 import Environment, FileSystemLoader, select_autoescape
from weasyprint import HTML

from core.halftime_summary import build_halftime_summary

OUT_DIR = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
    "/private/var/folders/2r/mdtt8xvd351gdc398t28_m2m0000gn/T/opencode",
    "halftime_demo",
)
VARIANTS = ("a", "b", "c")

FONT_FILES = {
    "bebas": "bebas-neue-400-normal-latin.woff2",
    "barlow600": "barlow-condensed-600-normal-latin.woff2",
    "barlow700": "barlow-condensed-700-normal-latin.woff2",
    "barlow800": "barlow-condensed-800-normal-latin.woff2",
}


def font_faces():
    """Vendored fonts as data URIs so the PDF needs no network or base_url."""
    faces = {}
    for key, name in FONT_FILES.items():
        path = os.path.join(ROOT, "web", "static", "vendor", "fonts", name)
        with open(path, "rb") as f:
            faces[key] = "data:font/woff2;base64," + base64.b64encode(f.read()).decode()
    return faces


def _detail(event):
    raw = event.get("detail")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def first_half_payload(rescue):
    """Reconstruct the halftime payload the live tracker would send."""
    events = [
        e for e in rescue.get("game_events", [])
        if e.get("quarter") in (1, 2)
    ]
    shots = [
        s for s in rescue.get("shot_events", [])
        if s.get("quarter") in (1, 2)
    ]

    players = {}

    def row(name):
        return players.setdefault(name, {
            "points": 0, "fgm": 0, "fga": 0, "tpm": 0, "tpa": 0,
            "ftm": 0, "fta": 0, "oreb": 0, "dreb": 0, "ast": 0,
            "stl": 0, "blk": 0, "tov": 0, "pf": 0, "plus_minus": 0,
        })

    for s in shots:
        r = row(s.get("player_name") or "Unknown")
        r["fga"] += 1
        if s.get("shot_type") == "3pt":
            r["tpa"] += 1
        if s.get("result") == "made":
            r["fgm"] += 1
            if s.get("shot_type") == "3pt":
                r["tpm"] += 1
            r["points"] += s.get("points") or (
                3 if s.get("shot_type") == "3pt" else 2
            )

    for e in events:
        kind = e.get("event_type") or e.get("type") or ""
        name = e.get("player_name") or e.get("player")
        detail = _detail(e)
        if kind == "FT" and name:
            r = row(name)
            r["ftm"] += detail.get("ftm", 0)
            r["fta"] += detail.get("fta", 0)
            r["points"] += detail.get("ftm", 0)
        elif kind == "REBOUND_OFFENSIVE" and name:
            row(name)["oreb"] += 1
        elif kind == "REBOUND_DEFENSIVE" and name:
            row(name)["dreb"] += 1
        elif kind == "STEAL" and name:
            row(name)["stl"] += 1
        elif kind == "BLOCK" and name:
            row(name)["blk"] += 1
        elif kind == "TURNOVER" and name:
            row(name)["tov"] += 1
        elif kind == "FOUL_PERSONAL" and name:
            row(name)["pf"] += 1

    team_score = sum(r["points"] for r in players.values())
    opp_score = sum(
        _detail(e).get("points", 0)
        for e in events
        if (e.get("event_type") or e.get("type")) == "OPP_SCORE"
    )

    game = rescue.get("game", {})
    return {
        "opponent": game.get("opponent") or "Opponent",
        "date": game.get("sort_date") or game.get("date") or "",
        "team_score": team_score,
        "opp_score": opp_score,
        "player_stats": players,
        "shot_locations": [
            {
                "x": s.get("x_loc"), "y": s.get("y_loc"),
                "result": s.get("result"), "type": s.get("shot_type"),
                "quarter": s.get("quarter"),
                "shooter": s.get("player_name"),
            }
            for s in shots
        ],
        "game_events": events,
        "schema_version": rescue.get("schema_version", 5),
    }


def main():
    source = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        ROOT, "game_raw_2026-10-11_Street_Ballers.json"
    )
    with open(source) as f:
        rescue = json.load(f)

    payload = first_half_payload(rescue)
    summary = build_halftime_summary(payload)
    print(
        "First half: %d-%d | our shots %d (%d located) | opp shots %d (%d located)"
        % (
            payload["team_score"], payload["opp_score"],
            len(summary["shot_maps"]["team"]),
            summary["team_shooting"]["located"],
            len(summary["shot_maps"]["opponent"]),
            summary["opp_shooting"]["located"],
        )
    )

    env = Environment(
        loader=FileSystemLoader(os.path.join(ROOT, "web", "templates")),
        autoescape=select_autoescape(["html"]),
    )
    generated = datetime.now().strftime("%B %d, %Y at %H:%M")
    faces = font_faces()
    page2_context = dict(
        opponent=payload["opponent"],
        date=payload["date"],
        generated_date=generated,
        font_faces=faces,
        **summary
    )
    # Page 1 can include the page-2 fragment; the demo composes it manually
    # so each candidate variant gets its own combined PDF.
    page1 = env.get_template("halftime_summary_pdf.html").render(
        schema_version=payload["schema_version"],
        is_live=True,
        include_page2=False,
        **page2_context
    )
    page1_doc = HTML(string=page1).render()

    os.makedirs(OUT_DIR, exist_ok=True)
    for variant in VARIANTS:
        page2 = env.get_template(
            "reports/halftime_page2_%s.html" % variant
        ).render(**page2_context)
        if variant == "b":
            # B is a scoped fragment (the production page 2); wrap it in a
            # bare document carrying the same base styles as page 1.
            page2 = (
                '<!doctype html><html><head><meta charset="utf-8">'
                "<style>@page { size: A4; margin: 0.8cm; } "
                'body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; '
                "color: #1a202c; line-height: 1.4; font-size: 10px; }</style>"
                "</head><body>" + page2 + "</body></html>"
            )
        page2_doc = HTML(string=page2).render()
        combined = page1_doc.copy(
            list(page1_doc.pages) + list(page2_doc.pages)
        )
        out = os.path.join(OUT_DIR, "halftime_variant_%s.pdf" % variant.upper())
        combined.write_pdf(out)
        print("wrote %s (%d pages)" % (out, len(combined.pages)))


if __name__ == "__main__":
    main()