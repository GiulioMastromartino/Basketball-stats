from flask import Blueprint, send_file, request, jsonify, session, abort
from flask_login import login_required
from werkzeug.exceptions import HTTPException
from web.decorators import team_access_required
from core.pdf_exports import PlaysBasedPDFGenerator
from core.models import Game, Player
from io import BytesIO

pdf_export_bp = Blueprint("pdf_export", __name__)

# NOTE: this blueprint is mounted with ``url_prefix="/api/pdf"`` (see
# ``register_blueprints`` in ``web/__init__.py``).  Flask *prepends* that
# prefix to every rule below, so the rules must NOT repeat it - otherwise
# the public URLs end up doubled (``/api/pdf/api/pdf/...``) and the
# canonical ``/api/pdf/game/<id>`` style URLs 404.


@pdf_export_bp.route("/game/<int:game_id>")
@login_required
@team_access_required
def export_game_pdf(game_id):
    """Export professional game report PDF."""
    game = Game.query.filter_by(
        id=game_id, team_id=session.get('current_team_id')
    ).first()
    if not game:
        return jsonify({"error": f"Game {game_id} not found"}), 404
    try:
        generator = PlaysBasedPDFGenerator()
        pdf_buffer = generator.generate_game_report_pdf(game_id)

        filename = f"Game_Report_{game.opponent.replace(' ', '_')}_{game.date}.pdf"

        return send_file(
            pdf_buffer,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename
        )
    except HTTPException:
        raise
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@pdf_export_bp.route("/player/<int:player_id>")
@login_required
@team_access_required
def export_player_pdf(player_id):
    """Export the player performance report PDF.

    Legacy player-id URL: kept working, but consolidated onto the single
    player-PDF generator in the reports blueprint so every route renders
    the same layout.
    """
    from web.routes.reports import render_player_report_pdf

    player = Player.query.filter_by(id=player_id, team_id=session.get('current_team_id')).first()
    if not player:
        abort(404)

    return render_player_report_pdf(player.name)

@pdf_export_bp.route("/team")
@login_required
@team_access_required
def export_team_pdf():
    """Export professional team-wide report PDF."""
    team_id = session.get('current_team_id')
    if team_id is None:
        abort(404)
    try:
        from core.services.season_service import resolve_request_season_id

        selected = resolve_request_season_id(team_id, persist=False)
        generator = PlaysBasedPDFGenerator()
        if selected == "ALL":
            pdf_buffer = generator.generate_team_report_pdf(team_id=team_id)
        else:
            pdf_buffer = generator.generate_team_report_pdf(
                team_id=team_id, season_id=int(selected)
            )
        
        filename = "Team_Statistical_Report.pdf"
        
        return send_file(
            pdf_buffer,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500
