import os
import json
import re
import zipfile
from datetime import datetime
from werkzeug.utils import secure_filename

from flask import (
    Blueprint,
    abort,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
    g,
    jsonify,
    make_response,
    send_file,
    session,
)
from io import BytesIO
from urllib.parse import unquote
from markupsafe import escape
from flask_login import login_required, current_user
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from weasyprint import HTML

from core.models import (
    Game,
    PlayerStat,
    ShotEvent,
    GameEvent,
    Player,
    db,
    Play,
    PlayType,
    Possession,
    User,
    SystemSetting,
    Lineup,
    LineupSegment,
    PlayerLineupStats,
    OrganizationMembership,
    Organization,
    Team,
    Season,
    TeamAssignment,
    TrackedChampionship,
    WhatsAppGroup,
    TrainingSession,
    TrainingSegmentTemplate,
    DevelopmentGoal,
    ShareLink,
    AdminAudit,
    log_admin_action,
)
from core.services.season_service import (
    create_season as create_team_season,
    delete_season as delete_team_season,
    list_seasons,
    resolve_request_season_id,
    set_active_season as activate_team_season,
)
from core.csv_processor import CSVProcessor
from core.charts import (
    generate_team_shot_chart,
    generate_team_scoring_trend,
    generate_shooting_trend_base64,
)
from core.parser import parse_game_pdf
from core.pdf_render import render_pdf

from core.utils import (
    calculate_efficiency,
    calculate_efg_percent,
    calculate_game_score,
    calculate_ortg,
    calculate_pace,
    calculate_possessions,
    calculate_ppp,
    calculate_ts_percent,
    calculate_two_point_stats,
    parse_minutes,
    safe_percentage,
    normalize_date_to_display,
    normalize_shot_events,
)
from core.services.notification_service import notify_game, notify_player_performance
from core.services import create_game_from_live_data
from core.services.game_service import DuplicateGameError
from core.services.analytics_service import AnalyticsService
from core.services.org_transfer_service import (
    OrgImportError,
    export_organizations,
    import_organizations,
)
from web.decorators import (
    gm_required,
    team_access_required,
    admin_view_required,
    require_own_org,
    auditor_write_guard,
)

main_bp = Blueprint("main", __name__)

VALID_GAME_TYPES = {"ALL", "Season", "Friendly", "Playoff"}
ALLOWED_EXTENSIONS = {"csv", "pdf", "json"}


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def normalize_date_to_sort(date_str: str) -> str:
    """Return YYYY-MM-DD."""
    display = normalize_date_to_display(date_str)
    if not display:
        return ""
    day, month, year = display.split("/")
    return f"{year}-{month}-{day}"


def coerce_json_game_dates(game_data: dict) -> tuple[str, str]:
    """Return (date_display, sort_date) for JSON import.

    Prefers sort_date (YYYY-MM-DD) if present; derives date display as DD/MM/YYYY.
    Supports YYYY-MM-DD in the date field.
    """
    raw_sort = (game_data.get("sort_date") or game_data.get("sortdate") or "").strip()
    raw_date = (game_data.get("date") or "").strip()

    sort_date = raw_sort
    if not sort_date and raw_date:
        # Check if raw_date is already YYYY-MM-DD
        if re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
            sort_date = raw_date
        else:
            # Try to derive sort_date from raw_date (DD/MM/YYYY or DD-MM-YYYY)
            sort_date = normalize_date_to_sort(raw_date)

    date_display = ""
    if sort_date and re.match(r"^\d{4}-\d{2}-\d{2}$", sort_date):
        try:
            date_display = datetime.strptime(sort_date, "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            date_display = raw_date
    else:
        date_display = normalize_date_to_display(raw_date) or raw_date

    return date_display, sort_date


_STAT_PLAYED_FIELDS = (
    "points", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "reb", "oreb", "dreb",
    "ast", "stl", "blk", "tov", "pf", "plus_minus", "reb_conceded",
)


def _stat_counts_as_played(stat) -> bool:
    """Return True when a PlayerStat row represents a played appearance.

    Explicit zero/DNP minutes are missed games. Legacy exports sometimes omit
    minutes entirely; keep those rows when they carry a populated box score,
    but exclude blank all-zero rows.
    """
    minutes = getattr(stat, "minutes", None)
    if minutes is None or not str(minutes).strip():
        return any(
            (getattr(stat, field, None) or 0) != 0 for field in _STAT_PLAYED_FIELDS
        )
    return parse_minutes(minutes) > 0


def _calculate_player_season_averages(player_name: str, current_game_id: int) -> dict:
    """Calculate season averages for a player up to but not including the current game."""
    current_game = Game.query.get(current_game_id)
    if current_game is None:
        prior_game_ids = []
    else:
        # Prior games of the same team (and season, when set), strictly
        # before the current game by (sort_date, id), never global id order.
        query = db.session.query(Game.id).filter(
            Game.team_id == current_game.team_id,
            Game.id != current_game.id,
        )
        if current_game.season_id is not None:
            query = query.filter(Game.season_id == current_game.season_id)
        current_sort = current_game.sort_date or ""
        query = query.filter(
            or_(
                Game.sort_date < current_sort,
                and_(
                    Game.sort_date == current_sort,
                    Game.id < current_game.id,
                ),
            )
        )
        prior_games = query.order_by(Game.sort_date, Game.id).all()
        prior_game_ids = [g.id for g in prior_games]

    if not prior_game_ids:
        # Return zeros if no prior games
        return {
            "points": 0.0,
            "reb": 0.0,
            "oreb": 0.0,
            "dreb": 0.0,
            "ast": 0.0,
            "stl": 0.0,
            "blk": 0.0,
            "tov": 0.0,
            "fgm": 0.0,
            "fga": 0.0,
            "fg_percent": 0.0,
            "tpm": 0.0,
            "tpa": 0.0,
            "tp_percent": 0.0,
            "ftm": 0.0,
            "fta": 0.0,
            "ft_percent": 0.0,
        }

    # Get player stats for prior games actually played (explicit DNP rows are
    # excluded; populated legacy rows with missing minutes are retained).
    prior_stats = [
        stat
        for stat in PlayerStat.query.filter(
            PlayerStat.player_name == player_name,
            PlayerStat.game_id.in_(prior_game_ids),
        ).all()
        if _stat_counts_as_played(stat)
    ]

    if not prior_stats:
        return {
            "points": 0.0,
            "reb": 0.0,
            "oreb": 0.0,
            "dreb": 0.0,
            "ast": 0.0,
            "stl": 0.0,
            "blk": 0.0,
            "tov": 0.0,
            "fgm": 0.0,
            "fga": 0.0,
            "fg_percent": 0.0,
            "tpm": 0.0,
            "tpa": 0.0,
            "tp_percent": 0.0,
            "ftm": 0.0,
            "fta": 0.0,
            "ft_percent": 0.0,
        }

    # Calculate averages
    count = len(prior_stats)
    totals = {
        "points": 0,
        "reb": 0,
        "oreb": 0,
        "dreb": 0,
        "ast": 0,
        "stl": 0,
        "blk": 0,
        "tov": 0,
        "fgm": 0,
        "fga": 0,
        "ftm": 0,
        "fta": 0,
        "tpm": 0,
        "tpa": 0,
    }

    for stat in prior_stats:
        totals["points"] += stat.points
        totals["reb"] += stat.reb
        totals["oreb"] += stat.oreb
        totals["dreb"] += stat.dreb
        totals["ast"] += stat.ast
        totals["stl"] += stat.stl
        totals["blk"] += stat.blk
        totals["tov"] += stat.tov
        totals["fgm"] += stat.fgm
        totals["fga"] += stat.fga
        totals["ftm"] += stat.ftm
        totals["fta"] += stat.fta
        totals["tpm"] += stat.tpm
        totals["tpa"] += stat.tpa

    # Calculate percentages
    fg_percent = (totals["fgm"] / totals["fga"] * 100) if totals["fga"] > 0 else 0.0
    tp_percent = (totals["tpm"] / totals["tpa"] * 100) if totals["tpa"] > 0 else 0.0
    ft_percent = (totals["ftm"] / totals["fta"] * 100) if totals["fta"] > 0 else 0.0

    return {
        "points": totals["points"] / count,
        "reb": totals["reb"] / count,
        "oreb": totals["oreb"] / count,
        "dreb": totals["dreb"] / count,
        "ast": totals["ast"] / count,
        "stl": totals["stl"] / count,
        "blk": totals["blk"] / count,
        "tov": totals["tov"] / count,
        "fgm": totals["fgm"] / count,
        "fga": totals["fga"] / count,
        "fg_percent": fg_percent,
        "tpm": totals["tpm"] / count,
        "tpa": totals["tpa"] / count,
        "tp_percent": tp_percent,
        "ftm": totals["ftm"] / count,
        "fta": totals["fta"] / count,
        "ft_percent": ft_percent,
    }


def _notify_users_game_saved(game: Game):
    """Notify users/players that a game was saved, routing through notification_service."""
    try:
        # ── Game-addition notifications to users ──────────────────────────
        enabled = SystemSetting.get_value("notify_game_added", default="false")
        if enabled == "true":
            game_org_id = getattr(getattr(game, "team", None),
                                  "organization_id", None)
            non_gm_query = User.query.filter(User.id.notin_(
                db.session.query(OrganizationMembership.user_id).filter_by(is_gm=True)
            ))
            if game_org_id is not None:
                non_gm_query = non_gm_query.filter(
                    User.organization_id == game_org_id
                )
            non_gm_users = non_gm_query.all()

            if non_gm_users:
                pdf_attachment = None
                attach_pdf = SystemSetting.get_value("attach_game_pdf", default="false")
                if attach_pdf == "true":
                    try:
                        from core.pdf_exports import PlaysBasedPDFGenerator
                        generator = PlaysBasedPDFGenerator()
                        pdf_buffer = generator.generate_game_report_pdf(game.id)
                        pdf_bytes = pdf_buffer.getvalue()
                        filename = (
                            f"Game_Report_{game.opponent.replace(' ', '_')}_{game.date}.pdf"
                        )
                        if pdf_bytes:
                            pdf_attachment = (filename, pdf_bytes)
                    except Exception as e:
                        current_app.logger.error(
                            f"Failed to generate PDF for game {game.id}: {e}"
                        )

                notify_game(non_gm_users, game, pdf_attachment=pdf_attachment, team=game.team)

        # ── Player performance reports ────────────────────────────────────
        send_player_reports = SystemSetting.get_value(
            "send_player_reports", default="true"
        )
        if send_player_reports == "true":
            players = Player.query.filter_by(
                active=True, team_id=game.team_id
            ).all()
            for player in players:
                game_stat = PlayerStat.query.filter_by(
                    game_id=game.id, player_name=player.name
                ).first()
                if not game_stat:
                    continue

                game_stats = {
                    "points": game_stat.points,
                    "reb":    game_stat.reb,
                    "oreb":   game_stat.oreb,
                    "dreb":   game_stat.dreb,
                    "ast":    game_stat.ast,
                    "stl":    game_stat.stl,
                    "blk":    game_stat.blk,
                    "tov":    game_stat.tov,
                    "fgm":    game_stat.fgm,
                    "fga":    game_stat.fga,
                    "fg_percent": game_stat.fg_percent,
                    "tpm":    game_stat.tpm,
                    "tpa":    game_stat.tpa,
                    "tp_percent": game_stat.tp_percent,
                    "ftm":    game_stat.ftm,
                    "fta":    game_stat.fta,
                    "ft_percent": game_stat.ft_percent,
                }
                season_avg = _calculate_player_season_averages(player.name, game.id)
                notify_player_performance(player, player.name, game, game_stats, season_avg)

    except Exception as e:
        current_app.logger.error(
            f"Failed to send game notification (Game ID {getattr(game, 'id', None)}): {e}"
        )


@main_bp.route("/landing")
def landing():
    """Landing page for unauthenticated users"""
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))
    return render_template("landing_oss.html")


def _stat_player_name_keys(team_id, season_id=None):
    """Case-insensitive names of players with recorded minutes in a team.

    Stat-derived part of the Players listing scope: only stats belonging to
    games owned by ``team_id`` (and the selected season) count, and DNP rows
    with zero minutes are ignored. Active roster players are added by
    ``_count_team_active_players`` so roster-only teams are included too.
    """
    query = (
        db.session.query(PlayerStat.player_name)
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(Game.team_id == team_id)
        .filter(PlayerStat.player_name.isnot(None))
        .filter(PlayerStat.minutes.isnot(None))
        .filter(PlayerStat.minutes != "")
        .filter(PlayerStat.minutes != "00:00")
        .filter(PlayerStat.minutes != "0")
    )
    if season_id not in (None, "ALL"):
        query = query.filter(Game.season_id == int(season_id))
    return {
        str(row[0]).strip().casefold()
        for row in query.distinct().all()
        if row[0] and str(row[0]).strip()
    }


def _count_team_active_players(team_id, season_id=None):
    """Union of active roster players and players with recorded game stats.

    ``season_id`` scopes only the stat-derived names; active roster players
    apply regardless of season, matching the Players listing fallback.
    """
    roster_rows = (
        db.session.query(Player.name)
        .filter(Player.team_id == team_id, Player.active.is_(True))
        .all()
    )
    names = {
        str(row[0]).strip().casefold()
        for row in roster_rows
        if row[0] and str(row[0]).strip()
    }
    names |= _stat_player_name_keys(team_id, season_id=season_id)
    return len(names)


@main_bp.route("/")
@team_access_required
def index():
    """Dashboard home page"""
    if not current_user.is_authenticated:
        return redirect(url_for("main.landing"))
    team_id = session.get("current_team_id")
    season_id = resolve_request_season_id(team_id)
    games_query = Game.query.filter_by(team_id=team_id)
    if season_id != "ALL":
        games_query = games_query.filter(Game.season_id == int(season_id))
    games = games_query.order_by(Game.sort_date.desc()).all()
    total_games = len(games)
    total_players = _count_team_active_players(team_id, season_id=season_id)
    wins = sum(1 for g in games if g.result == "W")
    losses = sum(1 for g in games if g.result == "L")

    return render_template(
        "index.html",
        games=games,
        stats={
            "games": total_games,
            "players": total_players,
            "wins": wins,
            "losses": losses,
        },
    )


@main_bp.route("/privacy")
def privacy():
    """Public privacy policy (unlisted: no nav link, no login required).

    Exists so the Google OAuth consent screen has a privacy policy URL.
    Must stay public — do not add @login_required.
    """
    return render_template("privacy.html")


@main_bp.route("/glossary")
@login_required
def glossary():
    """Stats glossary page"""
    return render_template("glossary.html")


def _get_live_roster_players(team_id):
    """Union of active roster (Player) + historic scorers (PlayerStat).

    The roster page reads from ``Player`` while live-game selection
    historically read only ``PlayerStat`` history, so newly added roster
    players with no saved games never appeared. Return the union, sorted
    case-insensitively, so both sources stay selectable.
    """
    by_key = {}
    if team_id is not None:
        try:
            roster = (
                Player.query.filter_by(team_id=team_id, active=True)
                .order_by(Player.name)
                .all()
            )
            for p in roster:
                if p.name and str(p.name).strip():
                    cleaned = str(p.name).strip()
                    by_key.setdefault(cleaned.casefold(), cleaned)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Failed to load live roster players")
        try:
            historic = (
                db.session.query(PlayerStat.player_name)
                .join(Game)
                .filter(Game.team_id == team_id)
                .distinct()
                .all()
            )
            for r in historic:
                if r[0] and str(r[0]).strip():
                    cleaned = str(r[0]).strip()
                    by_key.setdefault(cleaned.casefold(), cleaned)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Failed to load historic scorers")
    return sorted(by_key.values(), key=lambda s: s.lower())


@main_bp.route("/live-game")
@login_required
@team_access_required
def live_game():
    """Interface for live game stat tracking"""
    team_id = session.get("current_team_id")
    existing_players = _get_live_roster_players(team_id)

    plays_query = Play.query.filter_by(team_id=team_id, is_active=True).order_by(Play.play_type, Play.name).all()
    plays_list = [
        {
            "id": p.id,
            "name": p.name,
            "type": p.play_type,
            "description": p.description,
        }
        for p in plays_query
    ]

    now_date = datetime.now().strftime("%Y-%m-%d")
    return render_template(
        "live_game.html",
        existing_players=existing_players,
        now_date=now_date,
        plays=plays_list,
    )


@main_bp.route("/live-v2")
@login_required
@team_access_required
def live_game_v2():
    """Live Game v2 console shell (slice A1): score strip + stub rails."""
    team_id = session.get("current_team_id")
    existing_players = _get_live_roster_players(team_id)

    plays_query = Play.query.filter_by(team_id=team_id, is_active=True).order_by(Play.play_type, Play.name).all()
    plays_list = [
        {
            "id": p.id,
            "name": p.name,
            "type": p.play_type,
            "description": p.description,
        }
        for p in plays_query
    ]

    # Optional game context: only accept a game owned by the session's current
    # team. Unknown, malformed, or cross-team ids fall back to "no game
    # selected" (events stay local/non-syncing rather than leaking data).
    team_games = (
        Game.query.filter_by(team_id=team_id)
        .order_by(Game.sort_date.desc(), Game.id.desc())
        .all()
    )
    games_list = [
        {"id": g.id, "date": g.date, "opponent": g.opponent}
        for g in team_games
    ]
    selected_game = None
    raw_game_id = (request.args.get("game_id") or "").strip()
    if raw_game_id:
        try:
            requested_game_id = int(raw_game_id)
        except (TypeError, ValueError):
            requested_game_id = None
        if requested_game_id is not None:
            selected_game = next(
                (g for g in games_list if g["id"] == requested_game_id), None
            )
        # Invalid/cross-team ids simply fall back to "no game selected" in the
        # standalone live-v2 page; do not flash (it would surface later on an
        # unrelated base-template page).

    now_date = datetime.now().strftime("%Y-%m-%d")
    team_name = session.get("current_team_name") or "Team A"
    return render_template(
        "live_game_v2.html",
        existing_players=existing_players,
        now_date=now_date,
        plays=plays_list,
        games=games_list,
        selected_game=selected_game,
        game_id=selected_game["id"] if selected_game else None,
        team_name_a=team_name,
        team_name_b=selected_game["opponent"] if selected_game else "Opponent",
        score_a=0,
        score_b=0,
        period=1,
        clock="10:00",
        # v2 console identity: JS keys persisted state on these and discards
        # the cache when user/team/session differ (cross-login protection).
        v2_user_id=current_user.get_id() if current_user.is_authenticated else None,
        v2_team_id=team_id,
        v2_session_id="%s:%s" % (team_id, now_date),
        # TODO(v2): wire fouls/timeouts/possession from backend when available.
        fouls_a=0,
        fouls_b=0,
        timeouts_a="0/0",
        timeouts_b="0/0",
        possession="◀",
    )


@main_bp.route("/api/plays")
@login_required
@team_access_required
def api_plays():
    """API endpoint to get list of plays for live game selector"""
    team_id = session.get("current_team_id")
    plays = Play.query.filter_by(team_id=team_id, is_active=True).order_by(Play.play_type, Play.name).all()
    return jsonify(
        [
            {
                "id": p.id,
                "name": p.name,
                "type": p.play_type,
                "description": p.description,
            }
            for p in plays
        ]
    )


@main_bp.route("/live-game/save", methods=["POST"])
@login_required
@team_access_required
def save_live_game():
    """Receive JSON data from live tracker and save to DB."""
    denied = auditor_write_guard()
    if denied is not None:
        return denied
    data = request.get_json()

    if not data:
        return (
            jsonify(
                {
                    "error": "No data received",
                    "details": "Request body is empty or not valid JSON",
                }
            ),
            400,
        )

    # Team scope comes from the session only: a client-supplied team_id or
    # season_id in the JSON body is never trusted. Scope checks live inside
    # the try block so lookup (DB) failures follow the 500 path instead of
    # being misreported as permission denials.
    team_id = None
    try:
        team_id = session.get("current_team_id")
        if not current_app.config.get("LOGIN_DISABLED", False):
            allowed_team_ids = {
                t.id for t in (current_user.assigned_teams or [])
            }
            if team_id not in allowed_team_ids:
                return jsonify({"error": "Unknown team"}), 403
        raw_season = session.get("current_season_id")
        if raw_season in (None, ""):
            season_id = None
        elif raw_season == "ALL":
            # "ALL" is a read-scope aggregate, not a valid write target.
            return jsonify({"error": "Season selection required"}), 400
        else:
            try:
                season_id = int(raw_season)
            except (TypeError, ValueError):
                return jsonify({"error": "Unknown season"}), 400
            if Season.query.filter_by(id=season_id, team_id=team_id).first() is None:
                return jsonify({"error": "Unknown season"}), 403

        game = create_game_from_live_data(
            data, team_id=team_id, season_id=season_id,
        )
        current_app.logger.info(f"Live game saved successfully: Game ID {game.id}")

        # Notify non-admin users (optional PDF attachment)
        _notify_users_game_saved(game)

        return (
            jsonify(
                {
                    "success": True,
                    "game_id": game.id,
                    "message": f"Game saved: {game.opponent} ({game.result})",
                }
            ),
            201,
        )

    except ValueError as e:
        db.session.rollback()
        error_msg = str(e)
        current_app.logger.warning(f"Live game validation error: {error_msg}")
        return (
            jsonify({"error": "Validation Error", "details": error_msg}),
            400,
        )

    except DuplicateGameError as exc:
        db.session.rollback()
        current_app.logger.warning(f"Live game duplicate: {exc}")
        return (
            jsonify({"error": "Validation Error", "details": str(exc)}),
            409,
        )

    except Exception:
        db.session.rollback()
        request_id = g.get("request_id", "")
        current_app.logger.error(
            "Live game save failed: user_id=%s team_id=%s request_id=%s",
            getattr(current_user, "id", None),
            team_id,
            request_id,
            exc_info=True,
        )

        # Generic body: never disclose the raw exception to the client.
        return (
            jsonify(
                {
                    "error": "Failed to save game",
                    "request_id": request_id,
                }
            ),
            500,
        )


@main_bp.route("/upload-game", methods=["GET", "POST"])
@login_required
@team_access_required
def upload_game():
    """Upload a CSV, PDF, or JSON file to add a game"""
    if request.method == "POST":
        if getattr(current_user, "is_auditor", False):
            flash("Auditors have read-only access.", "danger")
            return redirect(url_for("main.upload_game"))
        team_id = session.get("current_team_id")
        import_type = request.form.get("import_type", "csv").lower().strip()
        if import_type not in {"csv", "pdf", "json"}:
            import_type = "csv"

        upload_folder = current_app.config["UPLOAD_FOLDER"]
        os.makedirs(upload_folder, exist_ok=True)

        try:
            # --- CSV Import (Multiple Files) ---
            if import_type == "csv":
                files = request.files.getlist("csv_file")
                if not files or files[0].filename == "":
                    flash("No CSV file uploaded", "danger")
                    return redirect(request.url)

                success_count = 0
                errors = []

                for file in files:
                    filepath = None
                    try:
                        if not file or file.filename == "":
                            continue

                        if not allowed_file(
                            file.filename
                        ) or not file.filename.lower().endswith(".csv"):
                            errors.append(
                                f"{file.filename}: Invalid file type (must be .csv)"
                            )
                            continue

                        # Parse the original basename (preserves spaces and
                        # accents in opponent names); sanitize only the
                        # on-disk temp path.
                        original_filename = os.path.basename(
                            (file.filename or "").replace("\\", "/")
                        )
                        filename = secure_filename(file.filename)
                        filepath = os.path.join(upload_folder, filename)
                        file.save(filepath)

                        info = CSVProcessor.parse_filename(original_filename)
                        if not info:
                            errors.append(f"{file.filename}: Invalid filename format")
                            continue

                        existing = Game.query.filter_by(
                            sort_date=info["sort_date"], opponent=info["opponent"], team_id=team_id
                        ).first()
                        if existing:
                            errors.append(
                                f"{file.filename}: Game already exists ({existing.opponent} on {existing.date})"
                            )
                            continue

                        game_data = CSVProcessor.process_game(filepath, info)
                        if not game_data:
                            errors.append(f"{file.filename}: Failed to process content")
                            continue

                        from core.services.season_service import resolve_season_id
                        game = Game(
                            date=game_data["date"],
                            opponent=game_data["opponent"],
                            team_score=game_data["team_score"],
                            opponent_score=game_data["opponent_score"],
                            result=game_data["result"],
                            game_type=game_data["game_type"],
                            sort_date=game_data["sort_date"],
                            source="IMPORT",
                            team_id=team_id,
                            season_id=resolve_season_id(
                                team_id, None, game_data["sort_date"]
                            ),
                        )
                        db.session.add(game)
                        db.session.flush()

                        for player in game_data["players"]:
                            if not player.get("name"):
                                continue

                            stat = PlayerStat(
                                game_id=game.id,
                                player_name=player["name"],
                                minutes=player["minutes"],
                                points=player["points"],
                                fgm=player["fgm"],
                                fga=player["fga"],
                                fg_percent=player["fg_percent"],
                                tpm=player["tpm"],
                                tpa=player["tpa"],
                                tp_percent=player["tp_percent"],
                                ftm=player["ftm"],
                                fta=player["fta"],
                                ft_percent=player["ft_percent"],
                                oreb=player["oreb"],
                                dreb=player["dreb"],
                                reb=player["reb"],
                                ast=player["ast"],
                                tov=player["tov"],
                                stl=player["stl"],
                                blk=player["blk"],
                                pf=player["pf"],
                                plus_minus=int(player.get("plus_minus", 0) or 0),
                                reb_conceded=int(player.get("reb_conceded", 0) or 0),
                            )
                            db.session.add(stat)

                        db.session.commit()
                        _notify_users_game_saved(game)
                        success_count += 1

                    except Exception as e:
                        db.session.rollback()
                        errors.append(f"{file.filename}: {str(e)}")
                    finally:
                        if filepath and os.path.exists(filepath):
                            try:
                                os.remove(filepath)
                            except OSError:
                                pass

                if success_count > 0:
                    flash(
                        f"Successfully imported {success_count} CSV game(s).", "success"
                    )

                if errors:
                    flash(
                        f"Errors occurred with {len(errors)} file(s): "
                        + "; ".join(errors[:5])
                        + ("..." if len(errors) > 5 else ""),
                        "danger",
                    )

                return redirect(url_for("main.index"))

            # --- PDF import (Single File) ---
            elif import_type == "pdf":
                if "pdf_file" not in request.files:
                    flash("No PDF file uploaded", "danger")
                    return redirect(request.url)

                file = request.files["pdf_file"]
                if file.filename == "":
                    flash("No file selected", "danger")
                    return redirect(request.url)

                filepath = None
                try:
                    if not allowed_file(
                        file.filename
                    ) or not file.filename.lower().endswith(".pdf"):
                        flash("Only PDF files are allowed for PDF import", "danger")
                        return redirect(request.url)

                    filename = secure_filename(file.filename)
                    filepath = os.path.join(upload_folder, filename)
                    file.save(filepath)

                    parsed = parse_game_pdf(filepath)

                    # Overrides (optional)
                    override_opponent = (request.form.get("pdf_opponent") or "").strip()
                    override_date = (request.form.get("pdf_date") or "").strip()
                    override_team_score = (
                        request.form.get("pdf_team_score") or ""
                    ).strip()
                    override_opponent_score = (
                        request.form.get("pdf_opponent_score") or ""
                    ).strip()
                    override_game_type = (
                        request.form.get("pdf_game_type") or ""
                    ).strip()

                    opponent = override_opponent or parsed.get("opponent") or "Unknown"

                    date_display = (
                        normalize_date_to_display(override_date)
                        if override_date
                        else (parsed.get("date") or "")
                    )
                    if override_date and not date_display:
                        flash(
                            "Invalid date format. Use DD-MM-YYYY or DD/MM/YYYY.",
                            "danger",
                        )
                        return redirect(request.url)

                    sort_date = (
                        normalize_date_to_sort(override_date)
                        if override_date
                        else (parsed.get("sort_date") or "")
                    )

                    # Scores
                    team_score = parsed.get("team_score") or 0
                    opp_score = parsed.get("opponent_score") or 0
                    if override_team_score:
                        team_score = int(override_team_score)
                    if override_opponent_score:
                        opp_score = int(override_opponent_score)

                    if not date_display or not sort_date:
                        flash(
                            "Could not determine game date from PDF. Please fill the Date override.",
                            "danger",
                        )
                        return redirect(request.url)

                    if team_score == opp_score:
                        flash(
                            "Team score and opponent score cannot be equal. Please verify overrides.",
                            "danger",
                        )
                        return redirect(request.url)

                    result = "W" if team_score > opp_score else "L"

                    game_type = (
                        override_game_type
                        if override_game_type in {"Season", "Friendly", "Playoff"}
                        else (parsed.get("game_type") or "Season")
                    )

                    # Duplicate check
                    existing = Game.query.filter_by(
                        sort_date=sort_date, opponent=opponent, team_id=team_id
                    ).first()
                    if existing:
                        flash(
                            f"Game already exists: {existing.opponent} on {existing.date}",
                            "warning",
                        )
                        return redirect(url_for("main.index"))

                    players = parsed.get("players") or []
                    if not players:
                        flash(
                            "No player rows detected in the PDF. Please check PDF format.",
                            "danger",
                        )
                        return redirect(request.url)

                    from core.services.season_service import resolve_season_id
                    game = Game(
                        date=date_display,
                        opponent=opponent,
                        team_score=team_score,
                        opponent_score=opp_score,
                        result=result,
                        game_type=game_type,
                        sort_date=sort_date,
                        source="IMPORT",
                        team_id=team_id,
                        season_id=resolve_season_id(team_id, None, sort_date),
                    )
                    db.session.add(game)
                    db.session.flush()

                    for player in players:
                        if not player.get("name"):
                            continue

                        stat = PlayerStat(
                            game_id=game.id,
                            player_name=player.get("name", "").strip(),
                            minutes=player.get("minutes", "0"),
                            points=int(player.get("points", 0) or 0),
                            fgm=int(player.get("fgm", 0) or 0),
                            fga=int(player.get("fga", 0) or 0),
                            fg_percent=float(player.get("fg_percent", 0) or 0),
                            tpm=int(player.get("tpm", 0) or 0),
                            tpa=int(player.get("tpa", 0) or 0),
                            tp_percent=float(player.get("tp_percent", 0) or 0),
                            ftm=int(player.get("ftm", 0) or 0),
                            fta=int(player.get("fta", 0) or 0),
                            ft_percent=float(player.get("ft_percent", 0) or 0),
                            oreb=int(player.get("oreb", 0) or 0),
                            dreb=int(player.get("dreb", 0) or 0),
                            reb=int(player.get("reb", 0) or 0),
                            ast=int(player.get("ast", 0) or 0),
                            tov=int(player.get("tov", 0) or 0),
                            stl=int(player.get("stl", 0) or 0),
                            blk=int(player.get("blk", 0) or 0),
                            pf=int(player.get("pf", 0) or 0),
                            plus_minus=int(player.get("plus_minus", 0) or 0),
                            reb_conceded=int(player.get("reb_conceded", 0) or 0),
                        )
                        db.session.add(stat)

                    db.session.commit()
                    _notify_users_game_saved(game)

                    flash(
                        f"Successfully imported game (PDF): {game.opponent} ({game.result})",
                        "success",
                    )
                    return redirect(url_for("main.game_detail", game_id=game.id))

                except Exception as e:
                    db.session.rollback()
                    flash(f"Error importing PDF: {str(e)}", "danger")
                    current_app.logger.error(f"Upload error: {e}", exc_info=True)
                    return redirect(request.url)
                finally:
                    if filepath and os.path.exists(filepath):
                        try:
                            os.remove(filepath)
                        except OSError:
                            pass

            # --- JSON Import (Multiple Files) ---
            elif import_type == "json":
                files = request.files.getlist("json_file")
                if not files or files[0].filename == "":
                    flash("No JSON file uploaded", "danger")
                    return redirect(request.url)

                success_count = 0
                errors = []

                for file in files:
                    try:
                        if not file or file.filename == "":
                            continue

                        if not allowed_file(
                            file.filename
                        ) or not file.filename.lower().endswith(".json"):
                            errors.append(f"{file.filename}: Invalid file type")
                            continue

                        try:
                            data = json.load(file)
                        except json.JSONDecodeError:
                            errors.append(f"{file.filename}: Invalid JSON format")
                            continue

                        # Extract basic info for duplicate check
                        game_data = data.get("game", data)
                        date_display, sort_date = coerce_json_game_dates(game_data)
                        opponent = (
                            game_data.get("opponent")
                            or game_data.get("Opponent")
                            or game_data.get("vs")
                            or ""
                        ).strip()

                        if not sort_date or not opponent:
                            errors.append(f"{file.filename}: Missing date or opponent")
                            continue

                        existing = Game.query.filter_by(
                            sort_date=sort_date, opponent=opponent, team_id=team_id
                        ).first()
                        if existing:
                            errors.append(
                                f"{file.filename}: Game already exists ({existing.opponent})"
                            )
                            continue

                        # Use service to handle the heavy lifting (supports Schema 4, lineups, plays, etc.)
                        from core.services.season_service import (
                            resolve_request_season_id,
                        )
                        raw_team = session.get("current_team_id")
                        selected = resolve_request_season_id(
                            raw_team, persist=False
                        )
                        create_game_from_live_data(
                            data,
                            team_id=raw_team,
                            season_id=(
                                selected if selected != "ALL" else None
                            ),
                        )
                        success_count += 1

                    except Exception as e:
                        db.session.rollback()
                        errors.append(f"{file.filename}: {str(e)}")

                if success_count > 0:
                    flash(
                        f"Successfully imported {success_count} JSON game(s).",
                        "success",
                    )

                if errors:
                    flash(
                        f"Errors occurred with {len(errors)} file(s): "
                        + "; ".join(errors[:5])
                        + ("..." if len(errors) > 5 else ""),
                        "danger",
                    )

                return redirect(url_for("main.index"))

        except Exception as e:
            db.session.rollback()
            flash(f"Critical error during import: {str(e)}", "danger")
            current_app.logger.error(f"Upload error: {e}", exc_info=True)
            return redirect(request.url)

    return render_template("upload_game.html")


# =============================================================================
# IMPORT WIZARD (preview-first CSV flow; legacy direct import above unchanged)
# =============================================================================


def _wizard_inputs():
    """Extract (content, filename, mapping, date_override) for the wizard.

    Accepts either a multipart upload (``csv_file`` + optional
    ``column_mapping`` JSON string + ``date_override`` fields) or a JSON
    body (``content``/``filename``/``column_mapping``/``date_override``).
    Returns (content, filename, mapping, date_override, error_response).
    Never raises.
    """
    content, filename, mapping, date_override = "", "", {}, ""
    try:
        if request.is_json:
            body = request.get_json(silent=True) or {}
            content = body.get("content") or ""
            filename = body.get("filename") or ""
            mapping = body.get("column_mapping") or {}
            date_override = body.get("date_override") or ""
        else:
            file = request.files.get("csv_file")
            if file is not None:
                try:
                    content = file.read().decode("utf-8-sig")
                except (UnicodeDecodeError, ValueError):
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "File is not valid UTF-8 CSV text."}),
                        400,
                    )
                filename = file.filename or ""
            else:
                content = request.form.get("content") or ""
                filename = request.form.get("filename") or ""
            raw_mapping = request.form.get("column_mapping") or ""
            if raw_mapping:
                try:
                    mapping = json.loads(raw_mapping)
                except (ValueError, TypeError):
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "column_mapping is not valid JSON."}),
                        400,
                    )
            date_override = request.form.get("date_override") or ""
        if not isinstance(mapping, dict):
            return None, None, None, None, (
                jsonify({"valid": False,
                         "fatal": "column_mapping must be an object."}),
                400,
            )
        mapping = {str(k): str(v) for k, v in mapping.items()}
        if not content or not str(content).strip():
            return None, None, None, None, (
                jsonify({"valid": False, "fatal": "No CSV content received."}),
                400,
            )
        if not (filename or "").strip().lower().endswith(".csv"):
            filename = (filename or "").strip() or "upload.csv"
        return str(content), filename, mapping, (date_override or "").strip(), None
    except Exception as e:
        current_app.logger.warning(f"Import wizard input error: {e}")
        return None, None, None, None, (
            jsonify({"valid": False, "fatal": "Could not read upload."}),
            400,
        )


@main_bp.route("/upload-game/preview", methods=["POST"])
@login_required
@team_access_required
def upload_game_preview():
    """Preview-first validation for a CSV upload (JSON response).

    Never 500s on bad input: malformed files yield 400 with a ``fatal``
    message; column/row problems yield 200 with valid=false plus
    ``columns_missing`` and per-row ``row_errors``.
    """
    try:
        content, filename, mapping, date_override, err = _wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview(
            content, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        return jsonify(preview), 200
    except Exception as e:
        current_app.logger.error(f"Import wizard preview error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Preview failed; file not imported."}), 400


@main_bp.route("/upload-game/revalidate", methods=["POST"])
@login_required
@team_access_required
def upload_game_revalidate():
    """Re-run preview after in-UI fixes (column mapping / date override).

    Takes the already-uploaded CSV text back from the browser, so the user
    fixes issues WITHOUT picking the file again.
    """
    try:
        content, filename, mapping, date_override, err = _wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview(
            content, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        return jsonify(preview), 200
    except Exception as e:
        current_app.logger.error(f"Import wizard revalidate error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Revalidation failed; file not imported."}), 400


@main_bp.route("/upload-game/commit", methods=["POST"])
@login_required
@team_access_required
def upload_game_commit():
    """Import a wizard-validated CSV. Commits ONLY when validation passes."""
    denied = auditor_write_guard()
    if denied is not None:
        return denied
    from core.validators import parse_import_date

    try:
        content, filename, mapping, date_override, err = _wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview(
            content, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        if not preview.get("valid"):
            return jsonify(preview), 400

        team_id = session.get("current_team_id")
        info = dict(preview["game_info"])
        if date_override:
            display, sort_date = parse_import_date(date_override)
            if display:
                info["date"], info["sort_date"] = display, sort_date

        existing = Game.query.filter_by(
            sort_date=info["sort_date"], opponent=info["opponent"],
            team_id=team_id).first()
        if existing:
            return jsonify({
                "valid": False,
                "error": (f"Game already exists: {existing.opponent} "
                          f"on {existing.date}"),
                "game_info": info,
            }), 409

        try:
            df = CSVProcessor.mapped_frame(content, mapping)
        except ValueError as e:
            return jsonify({"valid": False, "fatal": str(e)}), 400
        players = CSVProcessor.frame_to_players(df)

        from core.services.season_service import resolve_season_id
        game = Game(
            date=info["date"],
            opponent=info["opponent"],
            team_score=info["team_score"],
            opponent_score=info["opponent_score"],
            result=info["result"],
            game_type=info["game_type"],
            sort_date=info["sort_date"],
            source="IMPORT",
            team_id=team_id,
            season_id=resolve_season_id(team_id, None, info["sort_date"]),
        )
        db.session.add(game)
        db.session.flush()

        for player in players:
            if not player.get("name"):
                continue
            db.session.add(PlayerStat(
                game_id=game.id,
                player_name=player["name"],
                minutes=player["minutes"],
                points=player["points"],
                fgm=player["fgm"],
                fga=player["fga"],
                fg_percent=player["fg_percent"],
                tpm=player["tpm"],
                tpa=player["tpa"],
                tp_percent=player["tp_percent"],
                ftm=player["ftm"],
                fta=player["fta"],
                ft_percent=player["ft_percent"],
                oreb=player["oreb"],
                dreb=player["dreb"],
                reb=player["reb"],
                ast=player["ast"],
                tov=player["tov"],
                stl=player["stl"],
                blk=player["blk"],
                pf=player["pf"],
                plus_minus=int(player.get("plus_minus", 0) or 0),
                reb_conceded=int(player.get("reb_conceded", 0) or 0),
            ))
        db.session.commit()
        try:
            _notify_users_game_saved(game)
        except Exception:
            pass
        return jsonify({"valid": True, "success": True,
                        "game_id": game.id,
                        "message": (f"Imported {info['opponent']} "
                                    f"({info['result']})")}), 201
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Import wizard commit error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Commit failed; nothing was imported."}), 400


def _pdf_wizard_inputs():
    """Extract (pdf_bytes, filename, mapping, date_override) for PDF wizard.

    Accepts either a JSON body (``filename``/``pdf_base64``/
    ``column_mapping``/``date_override``) or a multipart upload
    (``pdf_file`` + optional ``column_mapping`` JSON string +
    ``date_override`` fields). Returns
    (raw_bytes, filename, mapping, date_override, error_response).
    Never raises.
    """
    import base64
    import binascii

    raw, filename, mapping, date_override = b"", "", {}, ""
    try:
        if request.is_json:
            body = request.get_json(silent=True) or {}
            filename = body.get("filename") or ""
            mapping = body.get("column_mapping") or {}
            date_override = body.get("date_override") or ""
            b64 = body.get("pdf_base64") or ""
            if not b64 or not str(b64).strip():
                return None, None, None, None, (
                    jsonify({"valid": False,
                             "fatal": "No PDF content received."}),
                    400,
                )
            try:
                raw = base64.b64decode(str(b64), validate=True)
            except (binascii.Error, ValueError, TypeError):
                return None, None, None, None, (
                    jsonify({"valid": False,
                             "fatal": "pdf_base64 is not valid base64."}),
                    400,
                )
        else:
            file = request.files.get("pdf_file")
            if file is not None:
                try:
                    raw = file.read()
                except Exception:
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "Could not read upload."}),
                        400,
                    )
                filename = file.filename or ""
            else:
                # Form fallback: base64 passed as a plain field.
                b64 = request.form.get("pdf_base64") or ""
                if not b64.strip():
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "No PDF content received."}),
                        400,
                    )
                try:
                    raw = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError, TypeError):
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "pdf_base64 is not valid base64."}),
                        400,
                    )
                filename = request.form.get("filename") or ""
            raw_mapping = request.form.get("column_mapping") or ""
            if raw_mapping:
                try:
                    mapping = json.loads(raw_mapping)
                except (ValueError, TypeError):
                    return None, None, None, None, (
                        jsonify({"valid": False,
                                 "fatal": "column_mapping is not valid JSON."}),
                        400,
                    )
            date_override = request.form.get("date_override") or ""
        if not isinstance(mapping, dict):
            return None, None, None, None, (
                jsonify({"valid": False,
                         "fatal": "column_mapping must be an object."}),
                400,
            )
        mapping = {str(k): str(v) for k, v in mapping.items()}
        if not raw:
            return None, None, None, None, (
                jsonify({"valid": False,
                         "fatal": "No PDF content received."}),
                400,
            )
        if not (filename or "").strip().lower().endswith(".pdf"):
            filename = (filename or "").strip() or "upload.pdf"
        return (bytes(raw), filename, mapping,
                (date_override or "").strip(), None)
    except Exception as e:
        current_app.logger.warning(f"PDF wizard input error: {e}")
        return None, None, None, None, (
            jsonify({"valid": False, "fatal": "Could not read upload."}),
            400,
        )


@main_bp.route("/upload-game/preview-pdf", methods=["POST"])
@login_required
@team_access_required
def upload_game_preview_pdf():
    """Preview-first validation for a PDF upload (JSON response).

    Never 500s on bad input: malformed files yield 400 with a ``fatal``
    message; column/row problems yield 200 with valid=false plus
    ``columns_missing`` and per-row ``row_errors``.
    """
    try:
        raw, filename, mapping, date_override, err = _pdf_wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview_pdf(
            raw, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        return jsonify(preview), 200
    except Exception as e:
        current_app.logger.error(f"PDF wizard preview error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Preview failed; file not imported."}), 400


@main_bp.route("/upload-game/revalidate-pdf", methods=["POST"])
@login_required
@team_access_required
def upload_game_revalidate_pdf():
    """Re-run PDF preview after in-UI fixes (column mapping / date override).

    Takes the already-uploaded PDF bytes back from the browser (cached
    base64), so the user fixes issues WITHOUT picking the file again.
    """
    try:
        raw, filename, mapping, date_override, err = _pdf_wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview_pdf(
            raw, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        return jsonify(preview), 200
    except Exception as e:
        current_app.logger.error(f"PDF wizard revalidate error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Revalidation failed; file not imported."}), 400


@main_bp.route("/upload-game/commit-pdf", methods=["POST"])
@login_required
@team_access_required
def upload_game_commit_pdf():
    """Import a wizard-validated PDF. Commits ONLY when validation passes."""
    denied = auditor_write_guard()
    if denied is not None:
        return denied
    from core.validators import parse_import_date

    try:
        raw, filename, mapping, date_override, err = _pdf_wizard_inputs()
        if err:
            return err
        preview = CSVProcessor.build_preview_pdf(
            raw, filename,
            column_mapping=mapping, date_override=date_override)
        if preview.get("fatal"):
            return jsonify(preview), 400
        if not preview.get("valid"):
            return jsonify(preview), 400

        team_id = session.get("current_team_id")
        info = dict(preview["game_info"])
        if date_override:
            display, sort_date = parse_import_date(date_override)
            if display:
                info["date"], info["sort_date"] = display, sort_date

        existing = Game.query.filter_by(
            sort_date=info["sort_date"], opponent=info["opponent"],
            team_id=team_id).first()
        if existing:
            return jsonify({
                "valid": False,
                "error": (f"Game already exists: {existing.opponent} "
                          f"on {existing.date}"),
                "game_info": info,
            }), 409

        from core.parser import parse_game_pdf_bytes
        try:
            game_data = parse_game_pdf_bytes(raw)
        except ValueError as e:
            return jsonify({"valid": False, "fatal": str(e)}), 400
        except Exception as e:
            return jsonify({"valid": False,
                            "fatal": (f"Could not parse PDF: {e}. "
                                      "The file may be corrupted or not a "
                                      "box-score PDF.")}), 400
        try:
            df = CSVProcessor._pdf_players_frame(game_data, mapping)
        except ValueError as e:
            return jsonify({"valid": False, "fatal": str(e)}), 400
        players = CSVProcessor.frame_to_players(df)

        from core.services.season_service import resolve_season_id
        game = Game(
            date=info["date"],
            opponent=info["opponent"],
            team_score=info["team_score"],
            opponent_score=info["opponent_score"],
            result=info["result"],
            game_type=info["game_type"],
            sort_date=info["sort_date"],
            source="IMPORT",
            team_id=team_id,
            season_id=resolve_season_id(team_id, None, info["sort_date"]),
        )
        db.session.add(game)
        db.session.flush()

        for player in players:
            if not player.get("name"):
                continue
            db.session.add(PlayerStat(
                game_id=game.id,
                player_name=player["name"],
                minutes=player["minutes"],
                points=player["points"],
                fgm=player["fgm"],
                fga=player["fga"],
                fg_percent=player["fg_percent"],
                tpm=player["tpm"],
                tpa=player["tpa"],
                tp_percent=player["tp_percent"],
                ftm=player["ftm"],
                fta=player["fta"],
                ft_percent=player["ft_percent"],
                oreb=player["oreb"],
                dreb=player["dreb"],
                reb=player["reb"],
                ast=player["ast"],
                tov=player["tov"],
                stl=player["stl"],
                blk=player["blk"],
                pf=player["pf"],
                plus_minus=int(player.get("plus_minus", 0) or 0),
                reb_conceded=int(player.get("reb_conceded", 0) or 0),
            ))
        db.session.commit()
        try:
            _notify_users_game_saved(game)
        except Exception:
            pass
        return jsonify({"valid": True, "success": True,
                        "game_id": game.id,
                        "message": (f"Imported {info['opponent']} "
                                    f"({info['result']})")}), 201
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"PDF wizard commit error: {e}",
                                 exc_info=True)
        return jsonify({"valid": False,
                        "fatal": "Commit failed; nothing was imported."}), 400


def serialize_model_instance(instance):
    """Serialize a single SQLAlchemy model instance to a dict of column values."""
    if not instance:
        return None
    data = {}
    for column in instance.__table__.columns:
        data[column.name] = getattr(instance, column.name)
    return data


@main_bp.route("/game/<int:game_id>/export-raw")
@login_required
@team_access_required
def export_game_raw(game_id):
    """Export raw DB data for a specific game as JSON"""
    team_id = session.get("current_team_id")
    game = Game.query.filter_by(id=game_id, team_id=team_id).first()
    if not game:
        abort(404)

    stats = PlayerStat.query.filter_by(game_id=game.id).all()
    shot_events = ShotEvent.query.filter_by(game_id=game.id).all()

    game_events = []
    try:
        game_events_rows = (
            GameEvent.query.filter_by(game_id=game.id)
            .order_by(GameEvent.timestamp)
            .all()
        )
        game_events = [serialize_model_instance(ev) for ev in game_events_rows]
    except Exception:
        game_events = []

    payload = {
        "schema_version": str(game.schema_version or "1.0"),
        "exported_at": datetime.utcnow().isoformat(),
        "source": {"app": "HoopsStats", "branch": "Dev"},
        "game": serialize_model_instance(game),
        "player_stats": [serialize_model_instance(s) for s in stats],
        "shot_events": [serialize_model_instance(se) for se in shot_events],
        "game_events": game_events,
    }

    safe_opponent = secure_filename(game.opponent)
    filename = f"game_raw_{game.sort_date}_{safe_opponent}.json"

    response = make_response(jsonify(payload))
    response.headers["Content-Disposition"] = f"attachment; filename={filename}"
    response.headers["Content-Type"] = "application/json"

    return response


@main_bp.route("/game/<int:game_id>")
@login_required
@team_access_required
def game_detail(game_id):
    """Detailed stats for a specific game with Advanced Metrics"""
    team_id = session.get("current_team_id")
    game = Game.query.filter_by(id=game_id, team_id=team_id).first()
    if not game:
        abort(404)
    context = AnalyticsService.build_game_detail(game_id)
    return render_template("game_detail.html", **context)


@main_bp.route("/game/<int:game_id>/delete", methods=["POST"])
@login_required
@team_access_required
@gm_required
def delete_game(game_id):
    """Delete a game and all associated stats/events."""
    team_id = session.get("current_team_id")
    game = Game.query.filter_by(id=game_id, team_id=team_id).first()
    if not game:
        abort(404)

    try:
        # Derived possession rows reference game_events and the game, so
        # they must be removed before the events/game they point at.
        Possession.query.filter_by(game_id=game.id).delete()
        PlayerStat.query.filter_by(game_id=game.id).delete()
        ShotEvent.query.filter_by(game_id=game.id).delete()
        GameEvent.query.filter_by(game_id=game.id).delete()

        # Get lineup_ids before deleting segments (to update cached stats)
        segments = LineupSegment.query.filter_by(game_id=game.id).all()
        segment_ids = [s.id for s in segments]
        affected_lineup_ids = list(set(s.lineup_id for s in segments if s.lineup_id))

        # Delete PlayerLineupStats
        if segment_ids:
            PlayerLineupStats.query.filter(
                PlayerLineupStats.lineup_segment_id.in_(segment_ids)
            ).delete()

        # Delete LineupSegments
        LineupSegment.query.filter_by(game_id=game.id).delete()

        # Update or delete affected Lineups
        from core.services.lineup_service import update_lineup_cached_stats

        for lineup_id in affected_lineup_ids:
            lineup = Lineup.query.get(lineup_id)
            if lineup:
                if lineup.team_id != team_id:
                    # Legacy shared row owned by another team: just
                    # recompute our side via repair, never delete theirs.
                    continue
                # Check if lineup still has segments
                remaining_segments = LineupSegment.query.filter_by(
                    lineup_id=lineup_id
                ).count()
                if remaining_segments == 0:
                    db.session.delete(lineup)
                else:
                    update_lineup_cached_stats(lineup_id)

        db.session.delete(game)
        db.session.commit()
        flash(f"Deleted game: {game.opponent} on {game.date}", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting game: {str(e)}", "danger")
        current_app.logger.error(f"Delete error: {e}", exc_info=True)

    return redirect(url_for("main.index"))


@main_bp.route("/player/<player_name>")
@login_required
@team_access_required
def player_detail(player_name):
    """Detailed player profile with comprehensive stats and charts"""
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"
    season_id = resolve_request_season_id(session.get("current_team_id"))
    try:
        context = AnalyticsService.build_player_detail(
            player_name, game_type,
            team_id=session.get("current_team_id"), season_id=season_id
        )
    except ValueError as e:
        flash(str(e) + " for " + player_name, "warning")
        return redirect(url_for("main.players"))
    return render_template(
        "player_detail.html",
        **context,
        report_url=url_for(
            "analytics.player_report_pdf", player_name=player_name, game_type=game_type, season=season_id
        ),
        back_url=url_for("main.players", game_type=game_type, season=season_id),
        back_label="Back to Players",
    )


@main_bp.route("/player/<player_name>/game-detail")
@login_required
@team_access_required
def player_game_detail(player_name):
    """Player game detail with comprehensive stats and charts"""
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"
    season_id = resolve_request_season_id(session.get("current_team_id"))
    try:
        context = AnalyticsService.build_player_game_detail(
            player_name, game_type,
            team_id=session.get("current_team_id"), season_id=season_id
        )
    except ValueError:
        flash("No stats available for this player", "warning")
        return redirect(url_for("main.players", game_type=game_type))
    return render_template(
        "player_game_detail.html",
        **context,
        report_url=url_for(
            "reports.player_report_pdf", player_name=player_name, game_type=game_type, season=season_id
        ),
        back_url=url_for("main.players", game_type=game_type, season=season_id),
        back_label="Back to Players",
    )


@main_bp.route("/team-detail")
@login_required
@team_access_required
def team_detail():
    """Team totals rendered on the same detail page as players."""
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"
    excluded_player = (request.args.get("exclude_player") or "").strip()
    season_id = resolve_request_season_id(session.get("current_team_id"))
    try:
        context = AnalyticsService.build_team_detail_context(
            game_type, excluded_player,
            team_id=session.get("current_team_id"), season_id=season_id
        )
    except ValueError:
        flash("No team games available for this filter", "warning")
        return redirect(url_for(
            "main.players",
            game_type=game_type,
            season=season_id,
            exclude_player=excluded_player or None,
        ))
    report_params = {"game_type": game_type, "season": season_id}
    if excluded_player:
        report_params["exclude_player"] = excluded_player
    return render_template(
        "player_detail.html",
        **context,
        report_url=url_for("reports.team_report_pdf", **report_params),
    )


@main_bp.route("/players")
@login_required
@team_access_required
def players():
    """List of all players with Comprehensive Advanced Stats"""
    view = request.args.get("view", "cards")
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    try:
        limit = int(request.args.get("limit", 0))
        if limit < 0:
            limit = 0
    except ValueError:
        limit = 0

    sort_by = request.args.get("sort", "ppg")
    order = request.args.get("order", "desc")
    excluded_player = (request.args.get("exclude_player") or "").strip()
    season_id = resolve_request_season_id(session.get("current_team_id"))

    context = AnalyticsService.build_players_listing_context(
        game_type, limit, sort_by, order, excluded_player,
        team_id=session.get("current_team_id"), season_id=season_id
    )

    template = "players_table.html" if view == "table" else "players.html"

    return render_template(
        template,
        stats=context["stats"],
        total_row=context["total_row"],
        all_player_names=context["all_player_names"],
        filters=context["filters"],
    )


@main_bp.route("/players/cards.pdf")
@login_required
@team_access_required
def players_cards_pdf():
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    try:
        limit = int(request.args.get("limit", 0))
        if limit < 0:
            limit = 0
    except ValueError:
        limit = 0

    sort_by = request.args.get("sort", "ppg")
    order = request.args.get("order", "desc")
    excluded_player = (request.args.get("exclude_player") or "").strip()

    context = AnalyticsService.build_players_listing_context(
        game_type, limit, sort_by, order, excluded_player,
        team_id=session.get("current_team_id"),
        season_id=resolve_request_season_id(session.get("current_team_id")),
    )

    html = render_template("players_cards_pdf.html", **context)
    pdf_bytes = render_pdf(HTML, html, base_url=request.host_url)
    pdf_io = BytesIO(pdf_bytes)
    pdf_io.seek(0)

    return send_file(
        pdf_io,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"player_cards_{game_type}.pdf",
    )


# ---------------------------------------------------------------------------
# /players/pages.zip - work estimate and time budget
# ---------------------------------------------------------------------------
# The export renders one WeasyPrint PDF per player plus a team page inside a
# single synchronous request. Measured on the seeded DB (10 games, 15
# players): 16 pages took 103.8s and 1.27 MB, i.e. ~6.5s per page. Both
# nginx (proxy_read_timeout 120s) and gunicorn (timeout = 120) give up after
# 120s, so a slightly bigger roster turns the export into an opaque 504
# gateway timeout with no feedback and no way to recover. Estimate the work
# before rendering anything and refuse early with an actionable message.
PAGES_ZIP_SECONDS_PER_PAGE_BASE = 3.0
PAGES_ZIP_SECONDS_PER_GAME = 0.45
PAGES_ZIP_BUDGET_SECONDS = 100.0
PAGES_ZIP_HARD_TIMEOUT_SECONDS = 120.0


def _pages_zip_budget_seconds():
    """Safe budget for one export request (configurable for tests/deploys)."""
    try:
        budget = float(
            current_app.config.get(
                "PLAYERS_PAGES_ZIP_BUDGET_SECONDS", PAGES_ZIP_BUDGET_SECONDS
            )
        )
    except (TypeError, ValueError):
        budget = PAGES_ZIP_BUDGET_SECONDS
    return max(budget, 1.0)


def _pages_zip_seconds_per_page(scope_game_count):
    """Estimated seconds to render a single player page (team page included)."""
    return (
        PAGES_ZIP_SECONDS_PER_PAGE_BASE
        + PAGES_ZIP_SECONDS_PER_GAME * max(scope_game_count, 0)
    )


def _pages_zip_export_plan(game_type, limit, team_id, season_id):
    """Preview the pages.zip work without rendering a single PDF.

    The player set mirrors AnalyticsService.build_players_listing_context:
    the players with stats in the most recent `limit` games plus the active
    roster. Every rendered page always covers the *full* game scope of the
    selected game type, so the page cost is driven by that scope.
    """
    scope_games = AnalyticsService.filter_games(
        Game.query.order_by(Game.sort_date.desc()),
        game_type, team_id, season_id,
    ).all()
    listing_games = scope_games[:limit] if limit > 0 else scope_games
    listing_game_ids = [g.id for g in listing_games]

    player_names = set()
    if listing_game_ids:
        rows = (
            db.session.query(PlayerStat.player_name)
            .filter(PlayerStat.game_id.in_(listing_game_ids))
            .filter(PlayerStat.minutes != "00:00")
            .filter(PlayerStat.minutes != "0")
            .distinct()
            .all()
        )
        player_names = {row[0] for row in rows}

    # Roster players without stats are listed as well (the export skips
    # them, so they only make the estimate more conservative).
    roster_names = set()
    active_roster_names = set()
    if team_id is not None:
        known = {name.lower() for name in player_names}
        try:
            roster = Player.query.filter_by(team_id=team_id, active=True).all()
        except Exception:
            roster = []
        active_roster_names = {p.name for p in roster}
        for roster_player in roster:
            if roster_player.name.lower() not in known:
                roster_names.add(roster_player.name)
                player_names.add(roster_player.name)

    return {
        "player_names": player_names,
        "roster_names": roster_names,
        # The WHOLE active roster, not only the players that are missing from
        # the current listing: at a smaller limit a roster player that played
        # in the current games may have no stats in the last N games, yet the
        # listing still offers that player a page.
        "active_roster_names": active_roster_names,
        "player_count": len(player_names),
        "page_count": len(player_names) + 1,  # + the team total page
        "scope_game_count": len(scope_games),
        "listing_game_count": len(listing_games),
        "scope_games": scope_games,
    }


def _pages_zip_suggested_limit(scope_games, roster_names, per_page, budget):
    """Smallest number of most recent games whose export still fits.

    ``roster_names`` must be the WHOLE active roster: every active roster
    player gets a page whenever the listing still offers them, whatever the
    limit is. Names are compared case-insensitively, exactly like the export
    plan does, so a player is never counted twice under two spellings.

    Returns None when even a single game is too much.
    """
    game_ids = [game.id for game in scope_games]
    if not game_ids:
        return None
    rows = (
        db.session.query(PlayerStat.game_id, PlayerStat.player_name)
        .filter(PlayerStat.game_id.in_(game_ids))
        .filter(PlayerStat.minutes != "00:00")
        .filter(PlayerStat.minutes != "0")
        .all()
    )
    players_by_game = {}
    for game_id, player_name in rows:
        players_by_game.setdefault(game_id, set()).add(player_name.lower())

    cumulative = {name.lower() for name in roster_names}
    for index, game in enumerate(scope_games, start=1):
        cumulative |= players_by_game.get(game.id, set())
        if (len(cumulative) + 1) * per_page <= budget:
            return index
    return None


def _pages_zip_wants_json():
    """True when the caller expects a JSON body instead of the HTML page."""
    if (request.args.get("format") or "").strip().lower() == "json":
        return True
    accept = request.accept_mimetypes
    return accept["application/json"] > accept["text/html"]


def _pages_zip_error_payload(plan, per_page, estimate, budget,
                             suggested_limit, suggested_url):
    """Actionable description of an export that does not fit the budget."""
    players = plan["player_count"]
    pages = plan["page_count"]
    max_pages = int(budget // per_page) if per_page > 0 else 0

    message = (
        f"This export would render {pages} pages for {players} players, about "
        f"{int(round(estimate))} seconds of PDF work. That is over the "
        f"{int(budget)} second budget of a single request: nginx "
        f"(proxy_read_timeout {int(PAGES_ZIP_HARD_TIMEOUT_SECONDS)}s) and "
        "gunicorn (timeout = 120) would cut the request off and the browser "
        "would only show a 504 gateway timeout. Narrow the selection and "
        "export again."
    )

    hints = [
        "&game_type=Season, &game_type=Friendly or &game_type=Playoff export a "
        "single competition, so every page covers fewer games.",
        "&limit=N keeps only the N most recent games, so fewer players qualify "
        "for a page.",
        "&exclude_player=Name leaves a player out of the team total page.",
        f"At most {max_pages} pages ({max(max_pages - 1, 0)} players) fit in one "
        "request right now.",
        "If the selection cannot be narrowed, download the pages one player at "
        "a time from the Players page.",
    ]
    if suggested_limit:
        hints.insert(
            0,
            f"Try &limit={suggested_limit}: the last {suggested_limit} "
            f"game(s) fit in the budget.",
        )

    return {
        "error": "export_too_large",
        "message": message,
        "players": players,
        "pages": pages,
        "estimated_seconds": int(round(estimate)),
        "budget_seconds": int(budget),
        "max_pages": max_pages,
        "suggested_limit": suggested_limit,
        "suggested_url": suggested_url,
        "parameters": ["limit", "game_type", "exclude_player", "sort", "order"],
        "hints": hints,
    }


def _pages_zip_too_large_response(payload):
    """422 with an actionable message instead of a 504 gateway timeout."""
    if _pages_zip_wants_json():
        response = jsonify(payload)
        response.status_code = 422
        return response

    message = payload["message"]
    hints = payload["hints"]
    players = payload["players"]
    pages = payload["pages"]
    estimate = payload["estimated_seconds"]
    budget = payload["budget_seconds"]
    suggested_limit = payload.get("suggested_limit")
    suggested_url = payload.get("suggested_url")

    hint_items = "".join(f"<li>{escape(hint)}</li>" for hint in hints)
    suggested_link = ""
    if suggested_url and suggested_limit:
        suggested_link = (
            f'<p><a class="cta" href="{escape(suggested_url)}">'
            f"Export the last {escape(str(suggested_limit))} game(s) instead"
            "</a></p>"
        )
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Export too large - HoopsStats</title>
<style>
  body {{ background:#0f1420; color:#e6edf7; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:32px 20px; }}
  .card {{ max-width:720px; margin:0 auto; background:#161d2e; border:1px solid #26314a; border-radius:12px; padding:28px; }}
  h1 {{ font-size:22px; margin:0 0 12px; color:#f2c14e; }}
  p {{ line-height:1.55; color:#c8d3e6; }}
  ul {{ line-height:1.55; color:#c8d3e6; padding-left:20px; }}
  code {{ background:#0f1420; border:1px solid #26314a; border-radius:4px; padding:1px 5px; color:#a3bffa; }}
  .cta {{ display:inline-block; margin-top:6px; background:#667eea; color:#fff; text-decoration:none; padding:10px 16px; border-radius:8px; font-weight:600; }}
  .meta {{ font-size:13px; color:#8b98b0; margin-top:18px; }}
  a {{ color:#a3bffa; }}
</style>
</head>
<body>
  <div class="card">
    <h1>This export is too large for a single request</h1>
    <p>{escape(message)}</p>
    <p><strong>Narrow the selection:</strong></p>
    <ul>{hint_items}</ul>
    {suggested_link}
    <p class="meta">Pages: {pages} &middot; Players: {players} &middot;
      Estimated time: {estimate}s &middot; Budget: {budget}s</p>
    <p><a href="/players">Back to the players page</a></p>
  </div>
</body>
</html>
"""
    return make_response(html, 422)


@main_bp.route("/players/pages.zip")
@login_required
@team_access_required
def players_pages_zip():

    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    try:
        limit = int(request.args.get("limit", 0))
        if limit < 0:
            limit = 0
    except ValueError:
        limit = 0

    sort_by = request.args.get("sort", "ppg")
    order = request.args.get("order", "desc")
    excluded_player = (request.args.get("exclude_player") or "").strip()
    season_id = resolve_request_season_id(session.get("current_team_id"))
    team_id = session.get("current_team_id")

    # Fail fast: estimate the PDF work before rendering a single page so a
    # huge roster gets an explicit, actionable error instead of a 504.
    plan = _pages_zip_export_plan(game_type, limit, team_id, season_id)
    per_page = _pages_zip_seconds_per_page(plan["scope_game_count"])
    budget = _pages_zip_budget_seconds()
    estimate = per_page * plan["page_count"]

    if estimate > budget:
        suggested_limit = _pages_zip_suggested_limit(
            plan["scope_games"],
            plan["active_roster_names"] or plan["roster_names"],
            per_page,
            budget,
        )
        suggested_args = {
            "game_type": game_type,
            "sort": sort_by,
            "order": order,
        }
        if suggested_limit:
            suggested_args["limit"] = suggested_limit
        if excluded_player:
            suggested_args["exclude_player"] = excluded_player
        suggested_url = url_for("main.players_pages_zip", **suggested_args)
        current_app.logger.warning(
            f"pages.zip export refused: {plan['page_count']} pages "
            f"(~{int(round(estimate))}s) exceed the {int(budget)}s budget"
        )
        return _pages_zip_too_large_response(
            _pages_zip_error_payload(
                plan, per_page, estimate, budget, suggested_limit, suggested_url
            )
        )

    if (request.args.get("estimate") or "").strip().lower() in ("1", "true", "yes"):
        # Cheap preview used by the Players page to show the user how big
        # the export is before starting it.
        return jsonify({
            "players": plan["player_count"],
            "pages": plan["page_count"],
            "estimated_seconds": int(round(estimate)),
            "seconds_per_page": round(per_page, 2),
            "budget_seconds": int(budget),
            "games": plan["scope_game_count"],
        })

    context = AnalyticsService.build_players_listing_context(
        game_type, limit, sort_by, order, excluded_player,
        team_id=team_id, season_id=season_id
    )
    zip_buffer = BytesIO()
    skipped_players = []

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zipf:
        team_errors = []
        try:
            team_context = AnalyticsService.build_team_detail_context(
                game_type, excluded_player,
                team_id=session.get("current_team_id"), season_id=season_id
            )
            team_html = render_template(
                "player_detail.html",
                **team_context,
                pdf_mode=True,
                report_url="",
                back_url="",
            )
            team_pdf = render_pdf(HTML, team_html, base_url=request.host_url)
            zipf.writestr("Team_Total_Page.pdf", team_pdf)
        except Exception as e:
            current_app.logger.error(f"Failed team page for pages.zip export: {e}")
            team_errors.append(str(e))

        skipped_players = []
        pdf_errors = []

        for player in context["stats"]:
            try:
                detail_context = AnalyticsService.build_player_detail(
                    player["player_name"], game_type,
                    team_id=session.get("current_team_id"), season_id=season_id
                )
            except ValueError as e:
                # Expected: the player has no stats in this scope.
                skipped_players.append(player["player_name"])
                continue
            try:
                html = render_template(
                    "player_detail.html",
                    **detail_context,
                    pdf_mode=True,
                    report_url="",
                    back_url="",
                )
                pdf_data = render_pdf(HTML, html, base_url=request.host_url)
            except Exception as e:
                # PDF rendering failure: the player had stats, but the export
                # failed. Report it as a rendering error, not a missing-stats skip.
                pdf_errors.append((player["player_name"], str(e)))
                current_app.logger.warning(
                    f"PDF generation failed for {player['player_name']} in pages.zip export: {e}"
                )
                continue

            filename = f"{player['player_name'].replace(' ', '_')}_page.pdf"
            zipf.writestr(filename, pdf_data)

        notices = []
        if skipped_players:
            notices.append(
                "Players skipped (no stats in the selected game type/season):\n"
                + "\n".join(f"- {name}" for name in skipped_players)
            )
        if team_errors:
            notices.append(
                "Team total page could not be generated:\n"
                + "\n".join(f"- {e}" for e in team_errors)
            )
        if pdf_errors:
            notices.append(
                "Players with stats could not be rendered as PDF:\n"
                + "\n".join(f"- {name}: {err}" for name, err in pdf_errors)
            )
        if notices:
            zipf.writestr("README.txt", "\n\n".join(notices) + "\n")

    if skipped_players or team_errors or pdf_errors:
        parts = []
        if skipped_players:
            parts.append(
                f"skipped {len(skipped_players)} without stats in this scope"
            )
        if team_errors:
            parts.append(f"team total page failed ({len(team_errors)} error)")
        if pdf_errors:
            parts.append(f"{len(pdf_errors)} player PDF(s) failed to render")
        flash(
            f"Exported {len(context['stats']) - len(skipped_players) - len(pdf_errors)} "
            "player pages; " + "; ".join(parts) + " (see README.txt in the archive).",
            "warning",
        )

    zip_buffer.seek(0)
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"player_pages_{game_type}.zip",
    )


@main_bp.route("/games-list")
@login_required
@team_access_required
def games():
    """Summary of performance against opponents (formerly teams)"""
    team_id = session.get("current_team_id")
    season_id = resolve_request_season_id(team_id)
    opp_query = Game.query.filter(Game.team_id == team_id)
    if season_id != "ALL":
        opp_query = opp_query.filter(Game.season_id == int(season_id))
    results = opp_query.with_entities(Game.opponent).distinct().all()

    team_stats = []
    for r in results:
        opp_name = r[0]
        opp_q = Game.query.filter_by(opponent=opp_name, team_id=team_id)
        if season_id != "ALL":
            opp_q = opp_q.filter(Game.season_id == int(season_id))
        opp_games = opp_q.all()
        wins = sum(1 for g in opp_games if g.result == "W")
        losses = len(opp_games) - wins

        if len(opp_games) > 0:
            avg_team_score = sum(g.team_score for g in opp_games) / len(opp_games)
            avg_opp_score = sum(g.opponent_score for g in opp_games) / len(opp_games)
            avg_score = f"{int(avg_team_score)}-{int(avg_opp_score)}"
        else:
            avg_score = "0-0"

        team_stats.append(
            {
                "name": opp_name,
                "games": len(opp_games),
                "record": f"{wins}-{losses}",
                "avg_score": avg_score,
            }
        )

    return render_template("teams.html", teams=team_stats)


@main_bp.route("/teams/<opponent_name>")
@login_required
@team_access_required
def opponent_games(opponent_name):
    """Detailed performance view against a specific opponent"""
    team_id = session.get("current_team_id")
    season_id = resolve_request_season_id(team_id)
    opp_q = Game.query.filter_by(opponent=opponent_name, team_id=team_id)
    if season_id != "ALL":
        opp_q = opp_q.filter(Game.season_id == int(season_id))
    opp_games = opp_q.order_by(Game.sort_date.desc()).all()
    context = AnalyticsService.build_opponent_detail_context(opponent_name, opp_games)
    return render_template("opponent_detail.html", **context)


@main_bp.route("/advanced-analytics")
@login_required
@team_access_required
def advanced_analytics():
    """Advanced analytics dashboard"""
    team_id = session.get("current_team_id")
    season_id = resolve_request_season_id(team_id)
    # Get players for filters (season-scoped so the dropdown matches data)
    players_q = (
        db.session.query(PlayerStat.player_name)
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(Game.team_id == team_id)
    )
    games_q = Game.query.filter_by(team_id=team_id)
    if season_id != "ALL":
        players_q = players_q.filter(Game.season_id == int(season_id))
        games_q = games_q.filter(Game.season_id == int(season_id))
    players = players_q.distinct().order_by(PlayerStat.player_name).all()
    player_names = [p[0] for p in players]

    # Get plays for filters (team-level playbook has no season dimension)
    plays = Play.query.filter_by(team_id=team_id).order_by(Play.name).all()

    # Get games for filters
    games = games_q.order_by(Game.sort_date.desc()).all()

    return render_template(
        "advanced_analytics.html", players=player_names, plays=plays, games=games
    )


@main_bp.route("/game/<int:game_id>/advanced-report")
@login_required
@team_access_required
def advanced_game_report(game_id):
    """Advanced game report page with comprehensive analytics"""
    team_id = session.get("current_team_id")
    game = Game.query.filter_by(id=game_id, team_id=team_id).first()
    if not game:
        abort(404)
    return render_template(
        "reports/advanced_game_report.html", game=game, game_id=game_id
    )


# =============================================================================
# LINEUPS PAGES
# =============================================================================


@main_bp.route("/lineups")
@login_required
@team_access_required
def lineups_page():
    """Lineups browser page - shows all lineup combinations with stats."""
    return render_template("lineups.html")


@main_bp.route("/lineup/<int:lineup_id>")
@login_required
@team_access_required
def lineup_card(lineup_id):
    """Single lineup card page with detailed stats."""
    from core.models import Lineup

    team_id = session.get("current_team_id")
    lineup = Lineup.query.filter_by(id=lineup_id, team_id=team_id).first()
    if not lineup:
        abort(404)
    return render_template("lineup_card.html", lineup=lineup)


@main_bp.route("/game/<int:game_id>/lineup-combinations")
@login_required
@team_access_required
def game_lineup_combinations(game_id):
    """Game subpage with top 3 lineups, duos, and trios."""
    team_id = session.get("current_team_id")
    game = Game.query.filter_by(id=game_id, team_id=team_id).first()
    if not game:
        abort(404)
    from core.advanced_analytics import LineupAnalytics

    try:
        top_lineups = LineupAnalytics.get_game_lineup_rankings(game_id, top_n=3)
    except Exception:
        top_lineups = []

    try:
        top_duos = LineupAnalytics.get_combination_net_differentials(
            combination_type="duo",
            game_ids=[game_id],
            min_possessions=10,
            top_n=3,
            require_positive=False,
        )
    except Exception:
        top_duos = []

    try:
        top_trios = LineupAnalytics.get_combination_net_differentials(
            combination_type="trio",
            game_ids=[game_id],
            min_possessions=10,
            top_n=3,
            require_positive=False,
        )
    except Exception:
        top_trios = []

    return render_template(
        "game_lineup_combinations.html",
        game=game,
        top_lineups=top_lineups,
        top_duos=top_duos,
        top_trios=top_trios,
    )


@main_bp.route("/lineup-combo/<combo_type>/<path:players_key>")
@login_required
@team_access_required
def lineup_combo_card(combo_type, players_key):
    """Single duo/trio combination card page."""
    combo_type = (combo_type or "").strip().lower()
    if combo_type not in {"duo", "trio"}:
        abort(404)

    raw_players = unquote(players_key or "")
    players = [p.strip() for p in raw_players.split(",") if p.strip()]
    expected_count = 2 if combo_type == "duo" else 3
    if len(players) != expected_count:
        abort(404)

    return render_template(
        "lineup_combo_card.html",
        combo_type=combo_type,
        players=sorted(players),
    )


# =============================================================================
# TEST GAME GENERATOR
# =============================================================================


@main_bp.route("/create-test-game", methods=["POST"])
@login_required
@gm_required
def create_test_game():
    """Create a comprehensive test game with all features for testing."""
    import sys
    import os

    sys.path.insert(
        0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )

    from scripts.generate_test_game import generate_test_game_payload
    import gc

    try:
        # Clear any existing memory before starting heavy operation
        gc.collect()

        payload = generate_test_game_payload()

        # After payload is ready, try to free any generation-time overhead
        gc.collect()

        from core.services.season_service import resolve_request_season_id
        raw_team = session.get("current_team_id")
        selected = resolve_request_season_id(raw_team, persist=False)
        game = create_game_from_live_data(
            payload,
            team_id=raw_team,
            season_id=selected if selected != "ALL" else None,
        )

        # Clear payload from memory after import
        del payload
        gc.collect()

        current_app.logger.info(f"Test game created: Game ID {game.id}")
        flash(
            f"Test game created successfully! {game.opponent} ({game.team_score}-{game.opponent_score})",
            "success",
        )
        return redirect(url_for("main.game_detail", game_id=game.id))

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to create test game: {e}", exc_info=True)
        flash(f"Error creating test game: {str(e)}", "danger")
        return redirect(url_for("main.upload_game"))


# =============================================================================
# GM DASHBOARD
# =============================================================================


@main_bp.route("/gm/dashboard")
@login_required
@admin_view_required
def gm_dashboard():
    """GM dashboard showing org-wide overview with all teams."""
    org = Organization.query.get(getattr(current_user, "organization_id", None) or 0)
    if org is None:
        org = Organization.query.order_by(Organization.id).first()
    if org is None:
        flash("No organization exists yet.", "warning")
        return redirect(url_for("main.index"))
    # Session org switcher (GM plan idea 4): multi-org GMs pick context.
    requested_org = request.args.get("org_id", type=int)
    if requested_org:
        mem = OrganizationMembership.query.filter_by(
            user_id=current_user.id, organization_id=requested_org).first()
        if mem or current_app.config.get("LOGIN_DISABLED"):
            org = Organization.query.get(requested_org) or org
    my_orgs = (Organization.query
               .join(OrganizationMembership,
                     OrganizationMembership.organization_id == Organization.id)
               .filter(OrganizationMembership.user_id == current_user.id)
               .order_by(Organization.name).all())
    teams = list(current_user.assigned_teams)
    if not teams and current_app.config.get("LOGIN_DISABLED"):
        # Dev/no-auth mode acts as GM without assignments: show the org's teams.
        teams = Team.query.filter_by(organization_id=org.id).order_by(Team.name).all()
    team_data = []
    for team in teams:
        games_q = Game.query.filter_by(team_id=team.id)
        total = games_q.count()
        wins = games_q.filter_by(result="W").count()
        losses = games_q.filter_by(result="L").count()
        pts = db.session.query(func.sum(Game.team_score)).filter_by(team_id=team.id).scalar() or 0
        opp_pts = db.session.query(func.sum(Game.opponent_score)).filter_by(team_id=team.id).scalar() or 0
        players = _count_team_active_players(team.id)
        team_data.append({
            "id": team.id,
            "name": team.name,
            "slug": team.slug,
            "games": total,
            "wins": wins,
            "losses": losses,
            "points": pts,
            "opp_points": opp_pts,
            "avg_ppg": round(pts / total, 1) if total else 0,
            "avg_opp_ppg": round(opp_pts / total, 1) if total else 0,
            "players": players,
            "tracked": [
                {"id": t.id, "display_name": t.display_name,
                 "provider": t.provider, "active": t.active,
                 "sesso": getattr(t, "sesso", None) or "M",
                 "season_label": t.season_label,
                 "codice_campionato": t.codice_campionato,
                 "codice_girone": t.codice_girone}
                for t in team.tracked_championships
            ],
        })
    members = OrganizationMembership.query.filter_by(organization_id=org.id).count()
    # Empty-state guidance (GM plan idea 6): checklist for fresh orgs.
    has_seasons = Season.query.join(Team).filter(
        Team.organization_id == org.id).count() > 0
    has_games = Game.query.join(Team).filter(
        Team.organization_id == org.id).count() > 0
    checklist = {
        "has_teams": len(team_data) > 0,
        "has_members": members > 0,
        "has_seasons": has_seasons,
        "has_players": sum(t["players"] for t in team_data) > 0,
        "has_games": has_games,
    }
    from core import championship_catalog as catalog_mod
    from core.services.season_service import normalize_convention
    return render_template(
        "gm/dashboard.html",
        org=org,
        team_data=team_data,
        members=members,
        my_orgs=my_orgs,
        checklist=checklist,
        is_auditor=bool(getattr(current_user, "is_auditor", False)),
        champ_catalog=catalog_mod.catalog(
            convention=normalize_convention(org.season_convention)
        ),
    )


@main_bp.route("/switch-team", methods=["POST"])
@login_required
def switch_team():
    """Switch the current team context in the session."""
    team_id = request.form.get("team_id", type=int)
    if not team_id:
        flash("No team selected.", "warning")
        return redirect(request.referrer or url_for("main.index"))
    team = Team.query.get(team_id)
    if not team or team not in current_user.assigned_teams:
        flash("You do not have access to that team.", "danger")
        return redirect(request.referrer or url_for("main.index"))
    if session.get("current_team_id") != team.id:
        session.pop("current_season_id", None)
    session["current_team_id"] = team.id
    session["current_team_name"] = team.name
    flash(f"Switched to {team.name}.", "success")
    return redirect(request.referrer or url_for("main.index"))


@main_bp.route("/switch-org", methods=["POST"])
@login_required
def switch_org():
    """Switch the session org context (GM plan idea 4, mirrors switch_team)."""
    org_id = request.form.get("org_id", type=int)
    if not org_id:
        flash("No organization selected.", "warning")
        return redirect(request.referrer or url_for("main.index"))
    org = Organization.query.get(org_id)
    if not org:
        flash("Unknown organization.", "danger")
        return redirect(request.referrer or url_for("main.index"))
    mem = OrganizationMembership.query.filter_by(
        user_id=current_user.id, organization_id=org.id).first()
    if not mem and not current_app.config.get("LOGIN_DISABLED"):
        flash("You do not belong to that organization.", "danger")
        return redirect(request.referrer or url_for("main.index"))
    session["current_org_id"] = org.id
    # Point the team context at an accessible team of that org: GMs (and
    # dev mode) see all of it, members only their assigned ones.
    if (getattr(current_user, "is_gm", False)
            or current_app.config.get("LOGIN_DISABLED")):
        teams = Team.query.filter_by(organization_id=org.id).order_by(Team.name).all()
    else:
        teams = [t for t in current_user.assigned_teams
                 if t.organization_id == org.id]
    if teams:
        if session.get("current_team_id") != teams[0].id:
            session.pop("current_season_id", None)
        session["current_team_id"] = teams[0].id
        session["current_team_name"] = teams[0].name
    else:
        session.pop("current_team_id", None)
        session.pop("current_team_name", None)
        session.pop("current_season_id", None)
    flash(f"Switched to {org.name}.", "success")
    return redirect(request.referrer or url_for("main.index"))


# =============================================================================
# ADMIN PANEL
# =============================================================================

VALID_SECTIONS = {
    "users", "players", "settings", "seasons", "orgs", "matrix", "activity",
    "transfer",
}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug or "unnamed"


def _view_org_ids():
    """Org ids the current user may view read-only (memberships + home)."""
    if current_app.config.get("LOGIN_DISABLED"):
        return None
    org_ids = {getattr(current_user, "organization_id", None)}
    try:
        org_ids |= {m.organization_id for m in current_user.memberships}
    except Exception:
        pass
    org_ids.discard(None)
    return org_ids


def _gm_org_ids():
    """Org ids the current GM may administer, or None in dev (all)."""
    if current_app.config.get("LOGIN_DISABLED"):
        return None
    org_ids = set()
    try:
        org_ids = {
            m.organization_id for m in current_user.memberships if m.is_gm
        }
    except Exception:
        pass
    if getattr(current_user, "is_gm", False):
        home = getattr(current_user, "organization_id", None)
        if home:
            org_ids.add(home)
    org_ids.discard(None)
    return org_ids


def _safe_next(default_endpoint="main.admin_panel", **values):
    """Redirect target for org/team forms: honor a relative ``next`` field."""
    nxt = (request.form.get("next") or "").strip()
    if (nxt.startswith("/") and not nxt.startswith("//")
            and "\\" not in nxt):
        return redirect(nxt)
    return redirect(url_for(default_endpoint, **values))


@main_bp.route("/admin")
@main_bp.route("/admin/<section>")
@login_required
@admin_view_required
def admin_panel(section="users"):
    """Admin panel - manage users, players, settings and seasons"""
    if section not in VALID_SECTIONS:
        section = "users"

    # Team filter (?team_id=): switch session context when the user may
    # access that team (admin_panel has no team_access_required, so honor
    # the param here like the decorator does elsewhere).
    requested_team = request.args.get("team_id", type=int)
    if requested_team:
        team = Team.query.get(requested_team)
        if team is not None and (
            _gm_org_ids() is None
            or (current_user.is_authenticated
                and team in current_user.assigned_teams)
        ):
            session["current_team_id"] = team.id
            session["current_team_name"] = team.name

    users = User.query.order_by(User.username).all()
    team_id = session.get("current_team_id")
    players = Player.query.filter_by(team_id=team_id).order_by(Player.name).all()
    seasons = list_seasons(team_id) if team_id else []
    allowed = (_view_org_ids()
               if getattr(current_user, "is_auditor", False)
               else _gm_org_ids())
    if allowed is None:
        # Dev/no-auth mode: show everything.
        orgs = Organization.query.order_by(Organization.name).all()
        all_teams = Team.query.order_by(Team.name).all()
    else:
        orgs = (
            Organization.query.filter(Organization.id.in_(allowed))
            .order_by(Organization.name)
            .all()
            if allowed
            else []
        )
        all_teams = (
            Team.query.filter(Team.organization_id.in_(allowed))
            .order_by(Team.name)
            .all()
            if allowed
            else []
        )
        if getattr(current_user, "organization_id", None):
            # Users list stays home-org only (no cross-org email disclosure).
            own = current_user.organization_id
            users = [u for u in users if u.organization_id == own]
        elif allowed:
            # No home org (e.g. auditor): fall back to member orgs so the
            # users list is never unscoped.
            users = [u for u in users if u.organization_id in allowed]
        else:
            users = []

    # Org workspace filter (GM plan C-Phase 2): ?org_id narrows orgs/matrix.
    active_org_id = request.args.get("org_id", type=int) \
        or session.get("current_org_id") \
        or getattr(current_user, "organization_id", None)
    if active_org_id and not Organization.query.get(active_org_id):
        active_org_id = None
    visible_orgs = ([o for o in orgs if o.id == active_org_id]
                    if active_org_id else orgs)
    visible_teams = ([t for t in all_teams if t.organization_id == active_org_id]
                     if active_org_id else all_teams)

    # Assignment matrix (GM plan C-Phase 1): team ids per user id.
    assignments = {}
    team_gms = {}
    for ta in TeamAssignment.query.all():
        assignments.setdefault(ta.user_id, set()).add(ta.team_id)
        if ta.is_team_gm:
            team_gms.setdefault(ta.user_id, set()).add(ta.team_id)

    # Audit trail viewer (GM plan C-Phase 4): latest 100 entries, scoped to
    # orgs the viewer administers (no cross-org activity leak). Auditors are
    # read-only so their membership orgs are viewable.
    allowed = (_view_org_ids()
               if getattr(current_user, "is_auditor", False)
               else _gm_org_ids())
    audit_q = AdminAudit.query
    if allowed is not None:
        audit_q = (audit_q.filter(AdminAudit.organization_id.in_(allowed))
                   if allowed else audit_q.filter(db.false()))
    audit_entries = (audit_q.order_by(AdminAudit.created_at.desc())
                     .limit(100).all())

    settings_data = db.session.query(SystemSetting).all()
    settings = {s.key: s.value for s in settings_data}

    return render_template(
        "auth/admin.html",
        users=users,
        players=players,
        seasons=seasons,
        orgs=orgs,
        visible_orgs=visible_orgs,
        all_teams=all_teams,
        visible_teams=visible_teams,
        active_org_id=active_org_id,
        assignments=assignments,
        team_gms=team_gms,
        audit_entries=audit_entries,
        is_auditor=bool(getattr(current_user, "is_auditor", False)),
        settings=settings,
        section=section,
    )


# How much organization JSON we are willing to parse in one import. The app's
# MAX_CONTENT_LENGTH caps the request body too; this is the friendly error.
ORG_BUNDLE_MAX_BYTES = 16 * 1024 * 1024


@main_bp.route("/admin/orgs/export")
@login_required
@admin_view_required
def export_orgs():
    """Download one or more organizations as a portable JSON bundle.

    Read-only, so auditors may use it. With no ``org_id`` parameters the
    export covers every organization the viewer may administer.
    """
    if getattr(current_user, "is_auditor", False):
        # Read-only auditors may export organizations they belong to.
        allowed = _view_org_ids()
    else:
        # Exporting a whole organization is an administrative read. A plain
        # (non-GM) membership must not grant it, even though the admin panel
        # lists those organizations for visibility.
        allowed = _gm_org_ids()
        if allowed is not None:
            allowed = allowed & {
                membership.organization_id
                for membership in current_user.memberships
                if membership.is_gm
            }
    requested = []
    for raw_id in request.args.getlist("org_id"):
        try:
            requested.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    if requested:
        orgs = (
            Organization.query.filter(Organization.id.in_(requested))
            .order_by(Organization.name, Organization.id)
            .all()
        )
    else:
        query = Organization.query
        if allowed is not None:
            query = (query.filter(Organization.id.in_(allowed))
                     if allowed else query.filter(db.false()))
        orgs = query.order_by(Organization.name, Organization.id).all()

    targets = [o for o in orgs if allowed is None or o.id in allowed]
    if not targets:
        flash("Select at least one organization to export.", "warning")
        return redirect(url_for("main.admin_panel", section="transfer"))

    payload = export_organizations([org.id for org in targets])
    if len(targets) == 1:
        stem = secure_filename(targets[0].slug) or f"org-{targets[0].id}"
    else:
        stem = "organizations"
    stamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    response = send_file(
        BytesIO(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")),
        mimetype="application/json",
        as_attachment=True,
        download_name=f"{stem}-export-{stamp}.json",
    )
    response.headers["Cache-Control"] = "private, no-store"
    log_admin_action(
        current_user, "org.export",
        f"exported {len(targets)} organization(s): "
        + ", ".join(org.name for org in targets)[:300],
        target_type="org",
        target_id=targets[0].id if len(targets) == 1 else None,
    )
    return response


@main_bp.route("/admin/orgs/import", methods=["POST"])
@login_required
@gm_required
def import_orgs():
    """Import a bundle from :func:`export_orgs`, creating new organizations."""
    upload = request.files.get("org_file")
    if not upload or not (upload.filename or "").strip():
        flash("Select an organization export file to import.", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))
    if not upload.filename.lower().endswith(".json"):
        flash("Organization exports must be .json files.", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))
    try:
        raw = upload.read(ORG_BUNDLE_MAX_BYTES + 1)
    except Exception:
        flash("Could not read the uploaded file.", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))
    if len(raw) > ORG_BUNDLE_MAX_BYTES:
        flash("Organization export is too large (max 16 MB).", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        flash("Organization export is not valid JSON.", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))

    try:
        orgs, warnings = import_organizations(
            payload,
            actor=current_user,
            add_membership=not current_app.config.get("LOGIN_DISABLED"),
        )
    except OrgImportError as exc:
        flash(f"Invalid organization export: {exc}", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))
    except Exception:
        current_app.logger.exception("Organization import failed")
        flash("Import failed; nothing was imported.", "danger")
        return redirect(url_for("main.admin_panel", section="transfer"))

    names = ", ".join(org.name for org in orgs)
    display_names = names[:300] + ("…" if len(names) > 300 else "")
    log_admin_action(
        current_user, "org.import",
        f"imported {len(orgs)} organization(s): {names[:300]}",
        target_type="org",
        target_id=orgs[0].id if len(orgs) == 1 else None,
        organization_id=orgs[0].id,
    )
    flash(f"Imported {len(orgs)} organization(s): {display_names}.", "success")
    if warnings:
        shown = "; ".join(warnings[:5])
        extra = f" (+{len(warnings) - 5} more)" if len(warnings) > 5 else ""
        flash(f"Import adjusted some data: {shown}{extra}", "warning")
    return redirect(url_for("main.admin_panel", section="transfer"))


@main_bp.route("/seasons/create", methods=["POST"])
@login_required
@gm_required
def create_season():
    """Create a new season for the current team."""
    team_id = session.get("current_team_id")
    if not team_id:
        flash("Select a team before creating a season.", "warning")
        return redirect(url_for("main.admin_panel", section="seasons"))
    try:
        season = create_team_season(
            team_id,
            name=request.form.get("name", ""),
            start_date=request.form.get("start_date", ""),
            end_date=request.form.get("end_date", ""),
            set_active=bool(request.form.get("set_active")),
        )
        team = Team.query.get(team_id)
        log_admin_action(
            current_user, "season.create",
            f"created season '{season.name}' ({season.start_date}–{season.end_date})",
            target_type="season", target_id=season.id,
            organization_id=getattr(team, "organization_id", None),
        )
        flash(f"Season '{season.name}' created.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("main.admin_panel", section="seasons"))


@main_bp.route("/seasons/<int:season_id>/activate", methods=["POST"])
@login_required
@gm_required
def activate_season(season_id):
    """Set a season as the active one."""
    team_id = session.get("current_team_id")
    if not team_id:
        flash("Select a team first.", "warning")
        return redirect(url_for("main.admin_panel", section="seasons"))
    try:
        season = activate_team_season(team_id, season_id)
        session["current_season_id"] = season.id
        team = Team.query.get(team_id)
        log_admin_action(
            current_user, "season.activate",
            f"activated season '{season.name}'",
            target_type="season", target_id=season.id,
            organization_id=getattr(team, "organization_id", None),
        )
        flash(f"Season '{season.name}' is now active.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("main.admin_panel", section="seasons"))


@main_bp.route("/seasons/<int:season_id>/delete", methods=["POST"])
@login_required
@gm_required
def delete_season(season_id):
    """Delete an empty season."""
    team_id = session.get("current_team_id")
    if not team_id:
        flash("Select a team first.", "warning")
        return redirect(url_for("main.admin_panel", section="seasons"))
    try:
        season = Season.query.filter_by(id=season_id, team_id=team_id).first()
        season_label = season.name if season else str(season_id)
        delete_team_season(team_id, season_id)
        if session.get("current_season_id") == season_id:
            session.pop("current_season_id", None)
        team = Team.query.get(team_id)
        log_admin_action(
            current_user, "season.delete",
            f"deleted season '{season_label}'",
            target_type="season", target_id=season_id,
            organization_id=getattr(team, "organization_id", None),
        )
        flash("Season deleted.", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(url_for("main.admin_panel", section="seasons"))


@main_bp.route("/orgs/create", methods=["POST"])
@login_required
@gm_required
def create_org():
    """Create a new organization."""
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Organization name is required.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    slug = _slugify(name)
    if Organization.query.filter_by(slug=slug).first():
        flash(f"Organization '{name}' already exists.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    org = Organization(name=name, slug=slug)
    db.session.add(org)
    db.session.flush()
    if not current_app.config.get("LOGIN_DISABLED"):
        db.session.add(OrganizationMembership(
            user_id=current_user.id, organization_id=org.id, is_gm=True
        ))
    db.session.commit()
    log_admin_action(current_user, "org.create", f"created organization '{name}'",
                     target_type="org", target_id=org.id)
    flash(f"Organization '{name}' created.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/orgs/<int:org_id>/delete", methods=["POST"])
@login_required
@gm_required
def delete_org(org_id):
    """Delete an organization with no teams or members."""
    org = Organization.query.get_or_404(org_id)
    allowed = _gm_org_ids()
    if allowed is not None and org.id not in allowed:
        flash("You do not administer this organization.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    if Team.query.filter_by(organization_id=org.id).count():
        flash("Cannot delete an organization that has teams.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    other_members = OrganizationMembership.query.filter(
        OrganizationMembership.organization_id == org.id,
        OrganizationMembership.user_id != current_user.id,
    ).count()
    if other_members:
        flash("Cannot delete an organization that has members.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    OrganizationMembership.query.filter_by(organization_id=org.id).delete()
    db.session.delete(org)
    db.session.commit()
    log_admin_action(current_user, "org.delete", f"deleted organization '{org.name}'",
                     target_type="org", target_id=org_id)
    flash(f"Organization '{org.name}' deleted.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/orgs/<int:org_id>/rename", methods=["POST"])
@login_required
@gm_required
def rename_org(org_id):
    """Rename an organization (GM plan C-Phase 3). Slugs stay internal."""
    org = Organization.query.get_or_404(org_id)
    denied = require_own_org(org.id)
    if denied:
        return denied
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Organization name is required.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    slug = _slugify(name)
    dup = Organization.query.filter(
        Organization.slug == slug, Organization.id != org.id).first()
    if dup:
        flash(f"Another organization already uses '{name}'.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    old = org.name
    org.name = name
    org.slug = slug
    db.session.commit()
    log_admin_action(current_user, "org.rename",
                     f"renamed organization '{old}' → '{name}'",
                     target_type="org", target_id=org.id)
    flash(f"Organization renamed to '{name}'.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/orgs/<int:org_id>/settings", methods=["POST"])
@login_required
@gm_required
def update_org_settings(org_id):
    """Per-org defaults inherited by teams (GM plan idea 2)."""
    org = Organization.query.get_or_404(org_id)
    denied = require_own_org(org.id)
    if denied:
        return denied
    timezone = (request.form.get("timezone") or "UTC").strip() or "UTC"
    sport = (request.form.get("sport") or "basketball").strip() or "basketball"
    convention = (request.form.get("season_convention") or "sept-june").strip()
    if convention not in ("sept-june", "calendar"):
        convention = "sept-june"
    org.timezone = timezone[:50]
    org.sport = sport[:50]
    org.season_convention = convention
    db.session.commit()
    log_admin_action(current_user, "org.settings",
                     f"updated defaults for '{org.name}' "
                     f"(tz={org.timezone}, sport={org.sport}, season={convention})",
                     target_type="org", target_id=org.id)
    flash(f"Defaults for '{org.name}' saved.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/teams/create", methods=["POST"])
@login_required
@gm_required
def create_team():
    """Create a new team inside an organization."""
    org_id = request.form.get("organization_id", type=int)
    name = (request.form.get("name") or "").strip()
    org = Organization.query.get(org_id) if org_id else None
    allowed = _gm_org_ids()
    if org is None or (allowed is not None and org.id not in allowed):
        flash("Valid organization is required.", "danger")
        return _safe_next("main.admin_panel", section="orgs")
    denied = require_own_org(org.id)
    if denied:
        return denied
    if not name:
        flash("Team name is required.", "danger")
        return _safe_next("main.admin_panel", section="orgs")
    slug = _slugify(name)
    if Team.query.filter_by(organization_id=org.id, slug=slug).first():
        flash(f"Team '{name}' already exists in {org.name}.", "danger")
        return _safe_next("main.admin_panel", section="orgs")
    team = Team(name=name, organization_id=org.id, slug=slug)
    db.session.add(team)
    db.session.commit()
    log_admin_action(current_user, "team.create",
                     f"created team '{name}' in {org.name}",
                     target_type="team", target_id=team.id,
                     organization_id=org.id)
    flash(f"Team '{name}' created in {org.name}.", "success")
    return _safe_next("main.admin_panel", section="orgs")


@main_bp.route("/teams/<int:team_id>/rename", methods=["POST"])
@login_required
@gm_required
def rename_team(team_id):
    """Rename a team (GM plan C-Phase 3)."""
    team = Team.query.get_or_404(team_id)
    denied = require_own_org(team.organization_id)
    if denied:
        return denied
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Team name is required.", "danger")
        return _safe_next("main.admin_panel", section="orgs")
    slug = _slugify(name)
    dup = Team.query.filter(
        Team.organization_id == team.organization_id,
        Team.slug == slug, Team.id != team.id).first()
    if dup:
        flash(f"Team '{name}' already exists in this organization.", "danger")
        return _safe_next("main.admin_panel", section="orgs")
    old = team.name
    team.name = name
    team.slug = slug
    db.session.commit()
    log_admin_action(current_user, "team.rename",
                     f"renamed team '{old}' → '{name}'",
                     target_type="team", target_id=team.id,
                     organization_id=team.organization_id)
    flash(f"Team renamed to '{name}'.", "success")
    return _safe_next("main.admin_panel", section="orgs")


@main_bp.route("/teams/<int:team_id>/transfer", methods=["POST"])
@login_required
@gm_required
def transfer_team(team_id):
    """Move a team to another org, keeping games & seasons (C-Phase 3)."""
    team = Team.query.get_or_404(team_id)
    denied = require_own_org(team.organization_id)
    if denied:
        return denied
    org_id = request.form.get("organization_id", type=int)
    org = Organization.query.get(org_id) if org_id else None
    if org is None:
        flash("Valid target organization is required.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    allowed = _gm_org_ids()
    if allowed is not None and org.id not in allowed:
        # Don't let teams be dumped into orgs the GM isn't part of.
        flash("You do not administer the target organization.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    if org.id == team.organization_id:
        flash("Team is already in that organization.", "warning")
        return redirect(url_for("main.admin_panel", section="orgs"))
    if Team.query.filter_by(organization_id=org.id, slug=team.slug).first():
        flash(f"A team named '{team.name}' already exists there.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    old_org_id = team.organization_id
    team.organization_id = org.id
    db.session.commit()
    log_admin_action(current_user, "team.transfer",
                     f"transferred team '{team.name}' to {org.name}, "
                     f"kept games & seasons",
                     target_type="team", target_id=team.id,
                     organization_id=org.id)
    flash(f"Team '{team.name}' moved to {org.name}.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/teams/<int:team_id>/delete", methods=["POST"])
@login_required
@gm_required
def delete_team(team_id):
    """Delete a team with no games, players, seasons or assignments."""
    team = Team.query.get_or_404(team_id)
    denied = require_own_org(team.organization_id)
    if denied:
        return denied
    blockers = {
        "games": Game.query.filter_by(team_id=team.id).count(),
        "players": Player.query.filter_by(team_id=team.id).count(),
        "seasons": Season.query.filter_by(team_id=team.id).count(),
        "assignments": TeamAssignment.query.filter_by(team_id=team.id).count(),
        "tracked championships": TrackedChampionship.query.filter_by(
            team_id=team.id).count(),
        "WhatsApp groups": WhatsAppGroup.query.filter_by(
            team_id=team.id).count(),
        "plays": Play.query.filter_by(team_id=team.id).count(),
        "play types": PlayType.query.filter_by(team_id=team.id).count(),
        "lineups": Lineup.query.filter_by(team_id=team.id).count(),
        "training sessions": TrainingSession.query.filter_by(
            team_id=team.id).count(),
        "training segment templates": TrainingSegmentTemplate.query.filter_by(
            team_id=team.id).count(),
        "development goals": DevelopmentGoal.query.filter_by(
            team_id=team.id).count(),
        "share links": ShareLink.query.filter_by(team_id=team.id).count(),
    }
    used = [k for k, v in blockers.items() if v]
    if used:
        flash(f"Cannot delete team '{team.name}': still has {', '.join(used)}.", "danger")
        return redirect(url_for("main.admin_panel", section="orgs"))
    try:
        db.session.delete(team)
        db.session.commit()
    except IntegrityError:
        # Safety net for any team-owned row not covered by the blockers above
        # (e.g. a concurrent write): never surface a 500 for a blocked delete.
        db.session.rollback()
        flash(
            f"Cannot delete team '{team.name}': it still has related records.",
            "danger",
        )
        return redirect(url_for("main.admin_panel", section="orgs"))
    # Drop the session reference if it pointed at the deleted team.
    if session.get("current_team_id") == team.id:
        session.pop("current_team_id", None)
        session.pop("current_team_name", None)
        session.pop("current_season_id", None)
    log_admin_action(current_user, "team.delete", f"deleted team '{team.name}'",
                     target_type="team", target_id=team_id,
                     organization_id=team.organization_id)
    flash(f"Team '{team.name}' deleted.", "success")
    return redirect(url_for("main.admin_panel", section="orgs"))


@main_bp.route("/teams/championship-options")
@login_required
def championship_options():
    """Dropdown catalog for championship tracking (GM dashboard)."""
    from core import championship_catalog as catalog_mod
    from core.services.season_service import team_season_convention

    convention = team_season_convention(session.get("current_team_id"))
    return jsonify(catalog_mod.catalog(convention=convention))


@main_bp.route("/teams/championship-gironi")
@login_required
def championship_gironi():
    """Live id→label girone lookup for the tracking dropdowns.

    Query: ``?provider=fip_api&comitato_codice=RLO&codice_campionato=1DM
    &codice_fase=1&sesso=M``. Scrapes the official fip.it/risultati
    gironi select so the dashboard offers the exact backend ids
    (e.g. 85405 = Girone H) instead of guessed letters. Returns
    ``{ok, gironi: [{code, label}]}``; on failure ``ok=False`` with a
    message, and the dashboard keeps its static fallback options.
    """
    from core import championship_catalog as catalog_mod
    provider = (request.args.get("provider") or "").strip()
    if provider != "fip_api":
        return jsonify({"ok": False,
                        "message": "Solo FIP ha lookup live dei gironi."})
    comitato = (request.args.get("comitato_codice") or "").strip().upper()
    campionato = (request.args.get("codice_campionato") or "").strip().upper()
    fase = (request.args.get("codice_fase") or "1").strip() or "1"
    sesso = (request.args.get("sesso") or "M").strip().upper() or "M"
    if (comitato not in catalog_mod.FIP_COMITATI_CODES
            or campionato not in catalog_mod.FIP_CAMPIONATI_CODES):
        return jsonify({"ok": False,
                        "message": "Comitato/campionato non validi."})
    if comitato not in catalog_mod.LIVE_FIP_GIRONE_COMITATI:
        # fip.it/risultati groups gironi by region and we only know the
        # Lombardy region code; do not guess another region's id mapping.
        return jsonify({
            "ok": False, "gironi": [],
            "message": ("Lookup live disponibile solo per i comitati "
                        "lombardi (RLO/PBG/PBS/PVA). Usa gli id statici "
                        "per gli altri comitati."),
        })
    try:
        from jobs.adapters import fip_api
        gironi = fip_api.discover_gironi(comitato, campionato, fase, sesso)
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc)}), 502
    if not gironi:
        return jsonify({
            "ok": False, "gironi": [],
            "message": ("Nessun girone pubblicato per questa combinazione "
                        "(stagione non iniziata?)."),
        })
    return jsonify({"ok": True, "gironi": gironi})


@main_bp.route("/teams/<int:team_id>/track/verify", methods=["POST"])
@login_required
def verify_championship(team_id):
    """Dry-run probe of external API before tracking (no DB writes).

    Accepts the same fields as ``track_championship`` (form or JSON) and
    returns ``{ok, games, standings, message}`` so the dashboard can show
    a green check instead of an uncertain free-text guess.
    """
    from core import championship_catalog as catalog_mod
    team = Team.query.get_or_404(team_id)
    if not getattr(current_user, "is_gm", False):
        return jsonify({"ok": False,
                        "message": "Only GMs can verify a championship."}), 403
    if getattr(current_user, "is_auditor", False):
        return jsonify({"ok": False,
                        "message": "Auditors have read-only access."}), 403
    denied = require_own_org(team.organization_id)
    if denied:
        return jsonify({"ok": False,
                        "message": "You do not administer this team."}), 403
    body = request.get_json(silent=True)
    if body is not None and not isinstance(body, dict):
        return jsonify({"ok": False,
                        "message": "Expected a JSON object."}), 400
    payload = body or request.form.to_dict()
    provider = payload.get("provider") or "fip_api"
    if not isinstance(provider, str):
        return jsonify({"ok": False,
                        "message": "Invalid provider."}), 400
    provider = provider.strip()
    from core.services.season_service import team_season_convention
    convention = team_season_convention(team.id)
    ok, error, norm = catalog_mod.validate(provider, payload,
                                           convention=convention)
    if not ok:
        return jsonify({"ok": False, "message": error}), 400
    try:
        if norm["provider"] == "fip_api":
            from jobs.adapters import fip_api
            import time
            import urllib.parse
            # fip_api.fetch_games has no season parameter: the backend
            # publishes the current season only, so never verify/store a
            # calendar under a different season label.
            current_season = catalog_mod.current_season_label(
                convention=convention
            )
            if norm["season_label"] != current_season:
                return jsonify({
                    "ok": False, "games": 0, "standings": 0,
                    "message": (f"FIP pubblica solo la stagione corrente "
                                f"({current_season}). Seleziona quella."),
                }), 400
            # Probe giornate 1-3 andata + ritorno (no full sweep).
            # Zero games means the combo does not exist on FIP backend
            # (or the season has not started): refuse to track instead of
            # creating a silent empty sync. A hard deadline keeps one
            # click from tying up a worker for ~90s.
            total = 0
            timed_out = False
            deadline = time.monotonic() + 20.0
            for code_ar in ("1", "0"):
                if timed_out:
                    break
                for giornata in (1, 2, 3):
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    params = {
                        "comitato_codice": norm["comitato_codice"],
                        "sesso": norm.get("sesso") or "M",
                        "codice_campionato": norm["codice_campionato"],
                        "codice_fase": norm["codice_fase"],
                        "codice_girone": norm["codice_girone"],
                        "codice_ar": code_ar,
                        "giornata": giornata,
                    }
                    url = (fip_api.BASE + "?"
                           + urllib.parse.urlencode(params))
                    import urllib.request
                    req = urllib.request.Request(
                        url, headers=fip_api.USER_AGENT)
                    with urllib.request.urlopen(req, timeout=6) as resp:
                        import json as _json
                        data = _json.load(resp)
                    total += len((data or {}).get("partite", []))
            if total == 0:
                if timed_out:
                    return jsonify({
                        "ok": False, "games": 0, "standings": 0,
                        "message": ("FIP non ha risposto entro 20 secondi. "
                                    "Riprova o usa gli id statici."),
                    }), 504
                return jsonify({
                    "ok": False, "games": 0, "standings": 0,
                    "message": ("FIP: nessuna partita in giornate 1-3 "
                                "(andata+ritorno). Usa i codici ufficiali "
                                "backend (es. DR3=1DM, gironi numerici via "
                                "lookup) — combinazione inesistente oppure "
                                "stagione non ancora iniziata."),
                }), 400
            try:
                remaining = max(1.0, min(8.0, deadline - time.monotonic()))
                standings_count = len(fip_api.fetch_standings(
                    norm["comitato_codice"], norm["codice_campionato"],
                    norm["codice_fase"], norm["codice_girone"],
                    sesso=norm.get("sesso") or "M", timeout=remaining))
            except Exception:
                standings_count = 0
            return jsonify({
                "ok": True, "games": total, "standings": standings_count,
                "message": (f"FIP OK: giornate 1-3 → {total} partite "
                            f"(andata+ritorno), {standings_count} squadre in "
                            f"classifica. Full sync covers all giornate."),
            })
        from jobs.adapters import playbasket_html as pb
        season_year = (catalog_mod.season_year(norm["season_label"])
                       or "2026")
        try:
            games, standings, _fp = pb.fetch_championship(
                province=norm["province_codice"] or "MI",
                championship=norm["codice_campionato"] or "DR4",
                season=season_year,
                girone=norm["codice_girone"] or "M")
        except ValueError as exc:
            # Unknown girone/championship for this exact league.
            return jsonify({"ok": False, "message": str(exc)}), 400
        if not games:
            # Pre-season: no calendar yet. Confirm the league page itself
            # exists (title carries "Girone X") so a real-but-not-started
            # combo can still be tracked; a wrong combo is rejected.
            try:
                girone_id = pb.resolve_girone_id(
                    norm["province_codice"] or "MI",
                    norm["codice_campionato"] or "DR4",
                    season_year, norm["codice_girone"] or "M")
            except ValueError as exc:
                return jsonify({"ok": False, "message": str(exc)}), 400
            # A fetch failure here is a provider error: let the outer
            # handler return 502 instead of claiming the girone is missing.
            page = pb._fetch(pb.league_url(
                "lombardia", norm["province_codice"] or "MI",
                norm["codice_campionato"] or "DR4",
                season_year, "gr", girone_id))
            title = pb.league_title(page)
            wanted = f"Girone {(norm['codice_girone'] or '').strip().upper()}"
            if wanted and wanted in title:
                return jsonify({
                    "ok": True, "games": 0,
                    "standings": len(standings),
                    "message": (f"Playbasket OK: girone confermato "
                                f"({title.split('|')[0].strip()}) ma "
                                f"calendario non ancora pubblicato — il sync "
                                f"popolerà la pagina a stagione iniziata."),
                })
            return jsonify({
                "ok": False, "games": 0, "standings": len(standings),
                "message": ("Playbasket: girone non trovato per questo "
                            "campionato/provincia/stagione, e nessuna gara "
                            "in calendario."),
            }), 400
        return jsonify({
            "ok": True, "games": len(games),
            "standings": len(standings),
            "message": (f"Playbasket OK: {len(games)} gare, "
                        f"{len(standings)} squadre in classifica."),
        })
    except Exception as exc:
        return jsonify({"ok": False,
                        "message": f"Verifica fallita: {exc}"}), 502


@main_bp.route("/teams/<int:team_id>/track", methods=["POST"])
@login_required
@gm_required
def track_championship(team_id):
    """Track an external championship for a team (daily sync cron).

    Every identifier comes from a dashboard ``<select>`` backed by
    ``core.championship_catalog`` — validated here so hand-crafted posts
    with typos are rejected instead of creating silent empty syncs.
    """
    from core import championship_catalog as catalog_mod
    from core.models import TrackedChampionship
    team = Team.query.get_or_404(team_id)
    denied = require_own_org(team.organization_id)
    if denied:
        return denied
    provider = (request.form.get("provider") or "fip_api").strip()
    from core.services.season_service import team_season_convention
    convention = team_season_convention(team.id)
    ok, error, norm = catalog_mod.validate(
        provider, request.form.to_dict(), convention=convention
    )
    if not ok:
        flash(error, "danger")
        return _safe_next("main.gm_dashboard")
    current_season = catalog_mod.current_season_label(convention=convention)
    if (norm["provider"] == "fip_api"
            and norm["season_label"] != current_season):
        flash(f"FIP pubblica solo la stagione corrente "
              f"({current_season}).", "danger")
        return _safe_next("main.gm_dashboard")
    display = (request.form.get("display_name") or "").strip() \
        or catalog_mod.default_display_name(norm["provider"], norm)
    data = {
        "team_id": team.id,
        "provider": norm["provider"],
        "comitato_codice": norm["comitato_codice"],
        "province_codice": norm["province_codice"],
        "codice_campionato": norm["codice_campionato"],
        "codice_fase": norm["codice_fase"],
        "codice_girone": norm["codice_girone"],
        "season_label": norm["season_label"],
        "sesso": norm.get("sesso") or "M",
        "display_name": display[:150],
    }
    identity = {
        "team_id": team.id,
        "provider": data["provider"],
        "comitato_codice": data["comitato_codice"],
        "province_codice": data["province_codice"],
        "codice_campionato": data["codice_campionato"],
        "codice_fase": data["codice_fase"],
        "codice_girone": data["codice_girone"],
        "season_label": data["season_label"],
    }
    existing = TrackedChampionship.query.filter_by(
        **identity, sesso=data["sesso"]).first()
    if existing:
        existing.active = True
        existing.display_name = data["display_name"]
        existing.sesso = data["sesso"]
    else:
        db.session.add(TrackedChampionship(**data))
    from sqlalchemy.exc import IntegrityError
    try:
        db.session.commit()
    except IntegrityError:
        # A database created before sesso joined the unique constraint
        # still rejects a second sex for the same configuration. The
        # production migration (scripts/migrate.py) upgrades the
        # constraint; until then, fail explicitly instead of a 500.
        db.session.rollback()
        flash("This championship is already tracked for this "
              "configuration and the database still uses the legacy "
              "unique key. PostgreSQL: run scripts/migrate.py. SQLite: "
              "recreate the database or keep one sex.", "danger")
        return _safe_next("main.gm_dashboard")
    log_admin_action(current_user, "team.track",
                     f"tracking {data['display_name']} for {team.name}",
                     target_type="team", target_id=team.id,
                     organization_id=team.organization_id)
    flash(f"Tracking {data['display_name']} for {team.name}.", "success")
    return _safe_next("main.gm_dashboard")


@main_bp.route("/tracked/<int:track_id>/toggle", methods=["POST"])
@login_required
@gm_required
def toggle_tracked(track_id):
    """Enable/disable a tracked championship."""
    from core.models import TrackedChampionship
    tracked = TrackedChampionship.query.get_or_404(track_id)
    denied = require_own_org(tracked.team.organization_id)
    if denied:
        return denied
    tracked.active = not tracked.active
    db.session.commit()
    state = "enabled" if tracked.active else "paused"
    flash(f"Tracking {state} for {tracked.display_name}.", "success")
    return _safe_next("main.gm_dashboard")


@main_bp.route("/tracked/<int:track_id>/delete", methods=["POST"])
@login_required
@gm_required
def delete_tracked(track_id):
    """Stop tracking a championship (external cache rows are kept)."""
    from core.models import TrackedChampionship
    tracked = TrackedChampionship.query.get_or_404(track_id)
    denied = require_own_org(tracked.team.organization_id)
    if denied:
        return denied
    name = tracked.display_name
    db.session.delete(tracked)
    db.session.commit()
    flash(f"Stopped tracking {name}.", "success")
    return _safe_next("main.gm_dashboard")


@main_bp.route("/season/switch")
@login_required
def switch_season():
    """Switch the session's season scope (id or ALL)."""
    raw = (request.args.get("season") or "ALL").strip()
    team_id = session.get("current_team_id")
    if raw == "ALL":
        session["current_season_id"] = "ALL"
    else:
        try:
            candidate = int(raw)
        except (TypeError, ValueError):
            candidate = None
        from core.services.season_service import get_season

        if candidate and get_season(candidate, team_id):
            session["current_season_id"] = candidate
        else:
            session["current_season_id"] = "ALL"
            flash("Unknown season.", "warning")
    next_url = request.args.get("next") or request.referrer or url_for("main.index")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("main.index")
    return redirect(next_url)
