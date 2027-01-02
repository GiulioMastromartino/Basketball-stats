"""
Advanced Analytics API Routes
Provides endpoints for advanced basketball statistics and visualizations.
"""

import ast
import json
import math

from flask import Blueprint, abort, jsonify, request, session
from flask_login import login_required
from sqlalchemy import func, desc
from sqlalchemy.exc import OperationalError

from web.decorators import auditor_write_guard, team_access_required
from core.models import (
    db,
    Game,
    PlayerStat,
    ShotEvent,
    GameEvent,
    Play,
    Lineup,
    LineupSegment,
    Possession,
    ShotZone,
)
from core.advanced_analytics import (
    AdvancedPlayerStats,
    ClutchPerformance,
    LineupAnalytics,
    PossessionReconstructor,
    AnalyticsEngine,
    ShotChartAnalytics,
    classify_shot_zone,
    get_expected_value,
    parse_time_to_seconds,
)
from core.utils import (
    calculate_ortg,
    parse_minutes,
    safe_percentage,
    calculate_efg_percent,
)

advanced_api_bp = Blueprint("advanced_api", __name__, url_prefix="/api/advanced")


def safe_query(func, fallback_result, error_message="Database table not found"):
    """
    Safely execute a query, returning fallback_result if table doesn't exist.
    """
    try:
        return func()
    except OperationalError as e:
        if "no such table" in str(e):
            print(f"[Advanced Analytics] Warning: {error_message} - {e}")
            return fallback_result
        raise
    except Exception as e:
        print(f"[Advanced Analytics] Error: {e}")
        return fallback_result


def _current_team_id():
    """Team scope for every advanced/lineup query (never global)."""
    return session.get("current_team_id")


def _current_season_id(team_id):
    """Resolve the active request/session season scope for APIs."""
    from core.services.season_service import resolve_request_season_id

    try:
        return resolve_request_season_id(team_id)
    except Exception:
        return "ALL"


def _team_game_ids(team_id, game_type="ALL", season_id=None):
    """Game ids owned by team_id, filtered by game_type and season.

    When ``season_id`` is omitted the request/session season scope is used
    (``?season=<id|ALL>``, then ``session['current_season_id']``), so the
    sidebar season selector applies to every advanced/lineup endpoint.

    Always returns a list (possibly empty). Callers must pass the result
    down so an empty team never falls back to unfiltered global queries.
    """
    if team_id is None:
        return []
    if season_id is None:
        season_id = _current_season_id(team_id)
    q = Game.query.filter(Game.team_id == team_id)
    if game_type == "Season":
        q = q.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        q = q.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        q = q.filter(Game.game_type == "Playoff")
    if season_id not in (None, "ALL"):
        try:
            q = q.filter(Game.season_id == int(season_id))
        except (TypeError, ValueError):
            pass
    return [g.id for g in q.all()]


def _get_owned_game(game_id, team_id):
    """Return the Game only if it belongs to team_id, else None."""
    if game_id is None or team_id is None:
        return None
    return Game.query.filter_by(id=game_id, team_id=team_id).first()


def _get_owned_lineup(lineup_id, team_id):
    """Return the Lineup only if it belongs to team_id, else None."""
    if lineup_id is None or team_id is None:
        return None
    return Lineup.query.filter_by(id=lineup_id, team_id=team_id).first()


def _report_finite_points(value):
    """Coerce a finite numeric value or digit string to int; None otherwise."""
    import math

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _report_detail_payload(detail):
    """Parse a GameEvent detail into (dict_payload, scalar_payload)."""
    if isinstance(detail, dict):
        return detail, None
    if isinstance(detail, bool) or detail is None:
        return None, None
    if isinstance(detail, (int, float)):
        return None, detail
    if isinstance(detail, str):
        text = detail.strip()
        if not text:
            return None, None
        if text.isdigit():
            return None, int(text)
        import ast
        import json

        for parser in (json.loads, ast.literal_eval):
            try:
                parsed = parser(text)
            except (ValueError, TypeError, SyntaxError):
                continue
            if isinstance(parsed, dict):
                return parsed, None
            return None, parsed
    return None, None


def _report_opponent_points(detail):
    """Opponent points from an OPP_SCORE detail (JSON/dict/legacy numeric).

    Malformed, empty or unrecognized detail payloads intentionally fall back
    to 0 points instead of raising, so one bad legacy row cannot break the
    whole game report.
    """
    parsed, scalar = _report_detail_payload(detail)
    if parsed is not None:
        value = _report_finite_points(
            parsed.get("points", parsed.get("ftm"))
        )
        return max(0, value) if value is not None else 0
    value = _report_finite_points(scalar)
    return max(0, value) if value is not None else 0


def _report_team_event_points(event):
    """Tracked-team points scored by a single GameEvent."""
    event_type = event.event_type
    if event_type == "SHOT_2PT":
        return 2 if event.shot_attempt == "made" else 0
    if event_type == "SHOT_3PT":
        return 3 if event.shot_attempt == "made" else 0
    if event_type == "FT_MADE":
        return 1
    if event_type == "FT":
        parsed, scalar = _report_detail_payload(event.detail)
        if parsed is not None and "ftm" in parsed:
            value = _report_finite_points(parsed.get("ftm"))
            return max(0, value) if value is not None else 0
        value = _report_finite_points(scalar)
        if value is not None:
            return max(0, value)
        return 1 if event.shot_attempt == "made" else 0
    return 0


def _report_quarter_number(value):
    try:
        quarter = int(value)
    except (TypeError, ValueError):
        return None
    return quarter if quarter >= 1 else None


def _report_player_key(name):
    return (name or "").strip().lower()


# =============================================================================
# PLAYER ADVANCED STATISTICS
# =============================================================================


@advanced_api_bp.route("/player/<player_name>/advanced")
@login_required
@team_access_required
def get_player_advanced_stats(player_name):
    """Get advanced statistics for a player."""
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()
    season_id = _current_season_id(team_id)

    stats = AnalyticsEngine.get_player_season_stats(
        player_name, game_type, team_id=team_id, season_id=season_id
    )

    if not stats:
        return jsonify({"error": "No data found for player"}), 404

    # Get shot quality metrics (team-scoped: only this team's games)
    team_game_ids = _team_game_ids(team_id, game_type)
    if not team_game_ids:
        shots = []
    else:
        shots = ShotEvent.query.filter(
            ShotEvent.player_name == player_name,
            ShotEvent.game_id.in_(team_game_ids),
        ).all()
    shot_data = [
        {
            "points": s.points or 0,
            "x_loc": s.x_loc,
            "y_loc": s.y_loc,
            "shot_type": s.shot_type,
        }
        for s in shots
    ]

    shot_quality = AdvancedPlayerStats.calculate_shot_quality_score(shot_data)

    return jsonify(
        {
            "player_name": player_name,
            "season_stats": stats,
            "shot_quality": shot_quality,
        }
    )


@advanced_api_bp.route("/player/<player_name>/usage")
@login_required
@team_access_required
def get_player_usage(player_name):
    """Calculate true usage rate for a player."""
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()
    season_id = _current_season_id(team_id)

    from core.nl_queries import is_played_minutes

    def _scope(q):
        if game_type == "Season":
            q = q.filter(Game.game_type == "Season")
        elif game_type == "Friendly":
            q = q.filter(Game.game_type == "Friendly")
        elif game_type == "Playoff":
            q = q.filter(Game.game_type == "Playoff")
        if season_id not in (None, "ALL"):
            try:
                q = q.filter(Game.season_id == int(season_id))
            except (TypeError, ValueError):
                pass
        return q

    # Fetch per-game rows and aggregate in Python: PlayerStat.minutes is a
    # String column ("MM:SS"), and DNP rows (zero/blank minutes per the shared
    # played-minutes predicate) are missed games, not games played.
    player_query = _scope(
        db.session.query(
            PlayerStat.minutes,
            PlayerStat.fga,
            PlayerStat.fta,
            PlayerStat.tov,
        )
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(PlayerStat.player_name == player_name, Game.team_id == team_id)
    )

    def _is_played_usage_row(minutes):
        # Missing minutes (None/blank) are kept so the games*25 fallback
        # still applies to legacy played rows; explicit DNP/zero values are
        # excluded via the shared played-minutes predicate.
        if minutes is None or not str(minutes).strip():
            return True
        return is_played_minutes(minutes)

    player_rows = [
        row for row in player_query.all() if _is_played_usage_row(row.minutes)
    ]
    if not player_rows:
        return jsonify({"error": "No data found"}), 404

    games = len(player_rows)
    player_fga = sum(row.fga or 0 for row in player_rows)
    player_fta = sum(row.fta or 0 for row in player_rows)
    player_tov = sum(row.tov or 0 for row in player_rows)

    # Player minutes rows (played rows only). Fallback estimation when no
    # played row recorded a minutes value.
    minute_rows = [row.minutes for row in player_rows]
    if any(m not in (None, "") for m in minute_rows):
        minutes = sum(parse_minutes(m) for m in minute_rows if m)
    else:
        minutes = games * 25

    # Get team totals (same team + game_type + season scope)
    team_query = _scope(
        db.session.query(
            func.sum(PlayerStat.fga).label("fga"),
            func.sum(PlayerStat.fta).label("fta"),
            func.sum(PlayerStat.tov).label("tov"),
        )
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(Game.team_id == team_id)
    )

    team_result = team_query.first()

    # Team minutes = distinct team games represented in the same PlayerStat
    # sample as the team totals (5 players x 40 min per game). Count only
    # games with box-score rows, never stat-less Draft fixtures.
    team_games_query = _scope(
        db.session.query(func.count(func.distinct(PlayerStat.game_id)))
        .select_from(PlayerStat)
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(Game.team_id == team_id)
    )
    team_games = int(team_games_query.scalar() or 0) or games
    usage = AdvancedPlayerStats.calculate_true_usage_rate(
        fga=player_fga,
        fta=player_fta,
        tov=player_tov,
        team_fga=team_result.fga or 0,
        team_fta=team_result.fta or 0,
        team_tov=team_result.tov or 0,
        minutes=minutes,
        team_minutes=team_games * 200,  # 5 players * 40 min
    )

    return jsonify(
        {
            "player_name": player_name,
            "usage_rate": usage,
            "player_possessions": player_fga
            + 0.44 * player_fta
            + player_tov,
            "games": games,
        }
    )


@advanced_api_bp.route("/player/<player_name>/pps")
@login_required
@team_access_required
def get_player_pps(player_name):
    """Get Points Per Shot for a player."""
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()

    query = db.session.query(
        func.sum(PlayerStat.points).label("points"),
        func.sum(PlayerStat.fga).label("fga"),
    ).filter(PlayerStat.player_name == player_name)

    query = query.join(Game, PlayerStat.game_id == Game.id).filter(
        Game.team_id == team_id
    )
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    season_id = _current_season_id(team_id)
    if season_id not in (None, "ALL"):
        try:
            query = query.filter(Game.season_id == int(season_id))
        except (TypeError, ValueError):
            pass

    result = query.first()

    if not result or not result.fga:
        return jsonify({"error": "No shot attempts found"}), 404

    pps = AdvancedPlayerStats.calculate_points_per_shot(
        points=result.points or 0, fga=result.fga
    )

    return jsonify(
        {
            "player_name": player_name,
            "points_per_shot": pps,
            "total_points": result.points,
            "total_fga": result.fga,
        }
    )


# =============================================================================
# CLUTCH PERFORMANCE
# =============================================================================


@advanced_api_bp.route("/clutch/<int:game_id>")
@login_required
@team_access_required
def get_game_clutch_stats(game_id):
    """Get clutch time statistics for a game."""
    player_name = request.args.get("player")
    team_id = _current_team_id()
    if _get_owned_game(game_id, team_id) is None:
        abort(404)

    clutch_stats = ClutchPerformance.get_clutch_stats(game_id, player_name)

    return jsonify(
        {"game_id": game_id, "player_filter": player_name, "clutch_stats": clutch_stats}
    )


@advanced_api_bp.route("/clutch/season")
@login_required
@team_access_required
def get_season_clutch_stats():
    """Get season-wide clutch performance for all players."""
    game_type = request.args.get("game_type", "Season")

    game_ids = _team_game_ids(_current_team_id(), game_type)

    # Aggregate clutch stats per player
    player_clutch = {}

    for game_id in game_ids:
        # Get all players who played in this game
        events = GameEvent.query.filter(
            GameEvent.game_id == game_id, GameEvent.score_margin.isnot(None)
        ).all()

        for event in events:
            if not event.player_name:
                continue

            if event.player_name not in player_clutch:
                player_clutch[event.player_name] = {
                    "clutch_plays": 0,
                    "clutch_points": 0,
                    "clutch_fga": 0,
                    "clutch_fgm": 0,
                    "clutch_tov": 0,
                }

            # Check if clutch situation
            time_secs = parse_time_to_seconds(event.time_remaining or "5:00")

            if ClutchPerformance.is_clutch_situation(
                event.score_margin or 0, time_secs, event.quarter
            ):
                player_clutch[event.player_name]["clutch_plays"] += 1

                if event.event_type in ["SHOT_2PT", "SHOT_3PT"]:
                    player_clutch[event.player_name]["clutch_fga"] += 1
                    if event.shot_attempt == "made":
                        player_clutch[event.player_name]["clutch_fgm"] += 1
                        pts = 2 if event.event_type == "SHOT_2PT" else 3
                        player_clutch[event.player_name]["clutch_points"] += pts
                elif event.event_type == "FT_MADE":
                    player_clutch[event.player_name]["clutch_points"] += 1
                elif event.event_type == "TURNOVER":
                    player_clutch[event.player_name]["clutch_tov"] += 1

    # Calculate percentages
    results = []
    for player, stats in player_clutch.items():
        if stats["clutch_plays"] > 0:
            results.append(
                {
                    "player": player,
                    **stats,
                    "clutch_fg_pct": safe_percentage(
                        stats["clutch_fgm"], stats["clutch_fga"]
                    ),
                }
            )

    return jsonify(
        {
            "game_type": game_type,
            "players": sorted(results, key=lambda x: x["clutch_points"], reverse=True),
        }
    )


# =============================================================================
# LINEUP ANALYTICS
# =============================================================================


@advanced_api_bp.route("/lineup/on-off/<player_name>")
@login_required
@team_access_required
def get_on_off_splits(player_name):
    """Get on/off court splits for a player."""
    game_type = request.args.get("game_type", "ALL")

    # Get game IDs
    game_ids = _team_game_ids(_current_team_id(), game_type)

    def get_splits():
        return LineupAnalytics.calculate_on_off_splits(player_name, game_ids)

    splits = safe_query(
        get_splits,
        fallback_result={
            "player": player_name,
            "on_court": {
                "points_scored": 0,
                "points_allowed": 0,
                "possessions": 0,
                "rating": {"ortg": 0, "drtg": 0, "net": 0},
            },
            "off_court": {
                "points_scored": 0,
                "points_allowed": 0,
                "possessions": 0,
                "rating": {"ortg": 0, "drtg": 0, "net": 0},
            },
            "net_differential": 0,
            "error": "Lineup data not available. Run migrations to enable lineup analytics.",
        },
        error_message="lineup_segments table missing",
    )

    return jsonify(splits)


@advanced_api_bp.route("/lineup/duos")
@login_required
@team_access_required
def get_duo_compatibility():
    """Get duo compatibility matrix."""
    game_type = request.args.get("game_type", "ALL")

    game_ids = _team_game_ids(_current_team_id(), game_type)

    duos = safe_query(
        lambda: LineupAnalytics.calculate_duo_compatibility(game_ids),
        fallback_result=[],
        error_message="lineup_segments table missing",
    )

    return jsonify(
        {
            "game_type": game_type,
            "duos": duos[:50],  # Top 50 duos
        }
    )


@advanced_api_bp.route("/lineup/trios")
@login_required
@team_access_required
def get_trio_compatibility():
    """Get trio compatibility data."""
    game_type = request.args.get("game_type", "ALL")

    game_ids = _team_game_ids(_current_team_id(), game_type)

    trios = safe_query(
        lambda: LineupAnalytics.calculate_trio_compatibility(game_ids),
        fallback_result=[],
        error_message="lineup_segments table missing",
    )

    return jsonify(
        {
            "game_type": game_type,
            "trios": trios[:30],  # Top 30 trios
        }
    )


@advanced_api_bp.route("/lineup/rankings")
@login_required
@team_access_required
def get_lineup_rankings():
    """Get 5-man lineup efficiency rankings."""
    game_type = request.args.get("game_type", "ALL")
    min_possessions = request.args.get("min_possessions", 5, type=int)
    rank_by = request.args.get("rank_by", "overall")

    game_ids = _team_game_ids(_current_team_id(), game_type)

    rankings = safe_query(
        lambda: LineupAnalytics.get_lineup_efficiency_rankings(
            game_ids, min_possessions, rank_by=rank_by
        ),
        fallback_result=[],
        error_message="lineup_segments table missing",
    )

    return jsonify(
        {
            "game_type": game_type,
            "min_possessions": min_possessions,
            "rankings": rankings[:20],  # Top 20 lineups
        }
    )


@advanced_api_bp.route("/lineups/combinations")
@login_required
@team_access_required
def get_lineup_combinations():
    """Get top lineup combinations (duos/trios) by ON vs OFF net differential."""
    game_type = request.args.get("game_type", "ALL")
    combo_type = request.args.get("type", "duo").strip().lower()
    min_possessions = request.args.get("min_possessions", type=float)
    if min_possessions is None:
        # Backward compatibility with older clients.
        min_possessions = request.args.get("min_minutes", 0, type=float)

    if combo_type not in {"duo", "trio"}:
        return jsonify({"error": "Invalid type. Use 'duo' or 'trio'."}), 400

    game_ids = _team_game_ids(_current_team_id(), game_type)
    rank_by = request.args.get("rank_by", "overall")

    combinations = safe_query(
        lambda: LineupAnalytics.get_combination_net_differentials(
            combination_type=combo_type,
            game_ids=game_ids,
            min_possessions=max(min_possessions, 0),
            top_n=10,
            require_positive=True,
            rank_by=rank_by,
        ),
        fallback_result=[],
        error_message="lineup_segments table missing",
    )

    return jsonify(
        {
            "game_type": game_type,
            "type": combo_type,
            "min_possessions": max(min_possessions, 0),
            "total": len(combinations),
            "combinations": combinations,
        }
    )


@advanced_api_bp.route("/lineups/combinations/detail")
@login_required
@team_access_required
def get_lineup_combination_detail():
    """Get detailed ON/OFF card data for a specific duo/trio combination."""
    game_type = request.args.get("game_type", "ALL")
    combo_type = request.args.get("type", "duo").strip().lower()
    min_possessions = request.args.get("min_possessions", type=float)
    if min_possessions is None:
        min_possessions = request.args.get("min_minutes", 0, type=float)
    players_param = request.args.get("players", "")

    if combo_type not in {"duo", "trio"}:
        return jsonify({"error": "Invalid type. Use 'duo' or 'trio'."}), 400

    players = [p.strip() for p in players_param.split(",") if p.strip()]
    expected_count = 2 if combo_type == "duo" else 3
    if len(players) != expected_count:
        return (
            jsonify(
                {"error": f"Expected {expected_count} players for type '{combo_type}'."}
            ),
            400,
        )

    game_ids = _team_game_ids(_current_team_id(), game_type)

    combo = safe_query(
        lambda: LineupAnalytics.get_combination_detail(
            combination_type=combo_type,
            players=players,
            game_ids=game_ids,
            min_possessions=max(min_possessions, 0),
        ),
        fallback_result=None,
        error_message="lineup_segments table missing",
    )

    if not combo:
        return jsonify(
            {"error": "Combination not found for the selected filters."}
        ), 404

    sorted_players = sorted(players)
    with_segments = _get_segments_for_combination(
        sorted_players, game_ids, with_combo=True
    )
    without_segments = _get_segments_for_combination(
        sorted_players, game_ids, with_combo=False
    )

    with_shots = _get_team_shots_for_segments(with_segments, sorted_players)
    without_shots = _get_team_shots_for_segments(without_segments, sorted_players)

    return jsonify(
        {
            "game_type": game_type,
            "type": combo_type,
            "players": sorted_players,
            "min_possessions": min_possessions,
            "combination": combo,
            "games": _summarize_combination_by_game(with_segments),
            "shots": {
                "with_teammates": with_shots,
                "without_teammates": without_shots,
            },
            "shot_stats": {
                "with_teammates": _summarize_shots(with_shots),
                "without_teammates": _summarize_shots(without_shots),
            },
        }
    )


@advanced_api_bp.route("/rotation/<int:game_id>")
@login_required
@team_access_required
def get_rotation_analysis(game_id):
    """Get rotation analysis for a game."""
    team_id = _current_team_id()
    if _get_owned_game(game_id, team_id) is None:
        abort(404)
    rotation = safe_query(
        lambda: LineupAnalytics.get_rotation_analysis(game_id),
        fallback_result={"game_id": game_id, "player_stints": {}, "rotation_data": []},
        error_message="game_events or lineup data missing",
    )

    return jsonify(rotation)


@advanced_api_bp.route("/lineup/game/<int:game_id>/rankings")
@login_required
@team_access_required
def get_game_lineup_rankings(game_id):
    """Get top N 5-player lineups for a specific game, ranked by minutes played.

    Returns the top 4 lineups (by default) that played the most together in a game,
    with their offensive/defensive ratings and net rating.

    Query params:
        top_n: Number of top lineups to return (default: 4)
    """
    top_n = request.args.get("top_n", 4, type=int)

    # Verify game exists
    game = Game.query.filter_by(id=game_id, team_id=session.get('current_team_id')).first()
    if not game:
        abort(404)

    from core.services.analytics_service import resolve_game_team_possessions

    stats = PlayerStat.query.filter_by(game_id=game_id).all()
    team_stats = {
        "fga": sum((s.fga or 0) for s in stats),
        "fta": sum((s.fta or 0) for s in stats),
        "oreb": sum((s.oreb or 0) for s in stats),
        "tov": sum((s.tov or 0) for s in stats),
    }
    team_poss = resolve_game_team_possessions(game, team_stats)

    rankings = safe_query(
        lambda: LineupAnalytics.get_game_lineup_rankings(
            game_id,
            top_n,
            total_pts_scored_override=game.team_score or 0,
            total_pts_allowed_override=game.opponent_score or 0,
            total_possessions_override=team_poss,
        ),
        fallback_result=[],
        error_message="lineup_segments table missing",
    )

    return jsonify(
        {
            "game_id": game_id,
            "opponent": game.opponent,
            "date": game.date,
            "team_score": game.team_score,
            "opponent_score": game.opponent_score,
            "result": game.result,
            "top_n": top_n,
            "rankings": rankings,
        }
    )


# =============================================================================
# SHOT CHARTS
# =============================================================================


@advanced_api_bp.route("/shots/chart")
@login_required
@team_access_required
def get_shot_chart():
    """Get shot chart data with optional filters."""
    game_id = request.args.get("game_id", type=int)
    player_name = request.args.get("player")
    play_id = request.args.get("play_id", type=int)
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()

    if play_id is not None:
        play = Play.query.filter_by(id=play_id, team_id=team_id).first()
        if play is None:
            return jsonify({"total_shots": 0, "shots": []})

    game_ids = None
    if game_id:
        if _get_owned_game(game_id, team_id) is None:
            abort(404)
        game_ids = [game_id]
        game_id_param = game_id
    else:
        game_ids = _team_game_ids(team_id, game_type)
        if not game_ids:
            return jsonify({"total_shots": 0, "shots": []})
        game_id_param = None
        # When filtering by team game list, don't also pass a stale game_id.
        if play_id is None and game_type == "ALL":
            pass

    shots = ShotChartAnalytics.get_shot_chart_data(
        game_id=game_id_param, player_name=player_name, play_id=play_id, game_ids=game_ids if game_id_param is None else None
    )

    return jsonify({"total_shots": len(shots), "shots": shots})


@advanced_api_bp.route("/shots/heatmap")
@login_required
@team_access_required
def get_shot_heatmap():
    """Get shot heatmap data by zone."""
    player_name = request.args.get("player")
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()

    game_ids = _team_game_ids(team_id, game_type)
    if not game_ids:
        return jsonify({"player": player_name, "game_type": game_type, "heatmap": {}})

    heatmap = ShotChartAnalytics.get_heatmap_data(game_ids, player_name)

    return jsonify({"player": player_name, "game_type": game_type, "heatmap": heatmap})


@advanced_api_bp.route("/shots/hexbin")
@login_required
@team_access_required
def get_hexbin_data():
    """Get hexbin data for shot chart visualization."""
    player_name = request.args.get("player")
    game_type = request.args.get("game_type", "ALL")
    hex_size = request.args.get("hex_size", 50, type=int)
    if hex_size <= 0:
        return jsonify({"error": "hex_size must be positive"}), 400
    team_id = _current_team_id()

    game_ids = _team_game_ids(team_id, game_type)
    if not game_ids:
        return jsonify({"player": player_name, "hex_size": hex_size, "hexbins": []})

    hexbin = ShotChartAnalytics.get_hexbin_data(game_ids, player_name, hex_size)

    return jsonify({"player": player_name, "hex_size": hex_size, "hexbins": hexbin})


@advanced_api_bp.route("/shots/by-play/<int:play_id>")
@login_required
@team_access_required
def get_shots_by_play(play_id):
    """Get all shots for a specific play type."""
    team_id = _current_team_id()
    play = Play.query.filter_by(id=play_id, team_id=team_id).first()
    if play is None:
        abort(404)
    team_game_ids = _team_game_ids(team_id, "ALL")
    if not team_game_ids:
        shots = []
    else:
        shots = ShotChartAnalytics.get_shot_chart_data(play_id=play_id, game_ids=team_game_ids)

    # Aggregate stats
    total = len(shots)
    makes = sum(1 for s in shots if s["result"] == "made")
    points = sum(s["points"] or 0 for s in shots)

    return jsonify(
        {
            "play_id": play_id,
            "total_shots": total,
            "makes": makes,
            "fg_pct": safe_percentage(makes, total),
            "total_points": points,
            "shots": shots,
        }
    )


# =============================================================================
# PLAY RANKINGS
# =============================================================================


@advanced_api_bp.route("/plays/rankings")
@login_required
@team_access_required
def get_play_rankings():
    """Get play effectiveness rankings (optimized single query)."""
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()

    game_ids = _team_game_ids(team_id, game_type)
    if not game_ids:
        return jsonify({"game_type": game_type, "rankings": []})

    rankings = AnalyticsEngine.get_team_plays_rankings(game_ids)

    return jsonify({"game_type": game_type, "rankings": rankings})


# =============================================================================
# FOUR FACTORS
# =============================================================================


@advanced_api_bp.route("/four-factors")
@login_required
@team_access_required
def get_four_factors():
    """Get Dean Oliver's Four Factors."""
    game_id = request.args.get("game_id", type=int)
    game_type = request.args.get("game_type", "ALL")
    team_id = _current_team_id()

    game_ids = None
    if game_id:
        if _get_owned_game(game_id, team_id) is None:
            abort(404)
        game_ids = [game_id]
    else:
        game_ids = _team_game_ids(team_id, game_type)
        if not game_ids:
            return jsonify(
                {"game_id": game_id, "game_type": game_type, "four_factors": {}}
            )
        game_id = None

    factors = AnalyticsEngine.get_four_factors(game_id=game_id, game_ids=game_ids)

    return jsonify(
        {"game_id": game_id, "game_type": game_type, "four_factors": factors}
    )


@advanced_api_bp.route("/trend-alerts")
@login_required
@team_access_required
def get_trend_alerts():
    """Team-scoped performance trend alerts (last-N vs prior-N averages)."""
    from core.services.analytics_service import AnalyticsService

    team_id = session.get("current_team_id")
    if team_id is None:
        return jsonify({"error": "No team in scope"}), 400
    try:
        last_n = int(request.args.get("last_n", 3))
    except (TypeError, ValueError):
        last_n = 3
    if last_n < 1:
        last_n = 3
    last_n = min(last_n, 10)
    season_id = _current_season_id(team_id)
    alerts = AnalyticsService.compute_trend_alerts(
        team_id, last_n, season_id=season_id
    )
    return jsonify({"team_id": team_id, "last_n": last_n, "alerts": alerts})


# =============================================================================
# POSSESSION RECONSTRUCTION
# =============================================================================


@advanced_api_bp.route("/possessions/reconstruct/<int:game_id>", methods=["POST"])
@login_required
@team_access_required
def reconstruct_game_possessions(game_id):
    """Reconstruct and save possessions for a game."""
    denied = auditor_write_guard()
    if denied is not None:
        return denied
    team_id = _current_team_id()
    if _get_owned_game(game_id, team_id) is None:
        abort(404)
    count = PossessionReconstructor.save_possessions(game_id)

    return jsonify(
        {
            "game_id": game_id,
            "possessions_created": count,
            "message": f"Successfully reconstructed {count} possessions",
        }
    )


@advanced_api_bp.route("/possessions/<int:game_id>")
@login_required
@team_access_required
def get_game_possessions(game_id):
    """Get possession data for a game."""
    team_id = _current_team_id()
    if _get_owned_game(game_id, team_id) is None:
        abort(404)
    possessions = (
        Possession.query.filter_by(game_id=game_id).order_by(Possession.id).all()
    )

    return jsonify(
        {
            "game_id": game_id,
            "total_possessions": len(possessions),
            "possessions": [
                {
                    "id": p.id,
                    "team_possession": p.team_possession,
                    "quarter": p.quarter,
                    "points": p.points,
                    "play_id": p.play_id,
                }
                for p in possessions
            ],
        }
    )


# =============================================================================
# SHOT ZONES
# =============================================================================


@advanced_api_bp.route("/zones")
@login_required
@team_access_required
def get_shot_zones():
    """Get all shot zone definitions."""
    zones = ShotZone.query.all()

    return jsonify(
        {
            "zones": [
                {
                    "id": z.id,
                    "name": z.zone_name,
                    "type": z.zone_type,
                    "expected_value": z.expected_value,
                    "description": z.description,
                    "bounds": {
                        "x_min": z.x_min,
                        "x_max": z.x_max,
                        "y_min": z.y_min,
                        "y_max": z.y_max,
                    }
                    if any(
                        value is not None
                        for value in (z.x_min, z.x_max, z.y_min, z.y_max)
                    )
                    else None,
                }
                for z in zones
            ]
        }
    )


@advanced_api_bp.route("/zones/classify", methods=["POST"])
@login_required
@team_access_required
def classify_shot():
    """Classify a shot into a zone based on coordinates."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid or missing JSON body"}), 400

    x_loc = data.get("x_loc")
    y_loc = data.get("y_loc")
    shot_type = data.get("shot_type", "2pt")

    zone = classify_shot_zone(x_loc, y_loc, shot_type)
    expected = get_expected_value(zone)

    return jsonify(
        {
            "zone": zone,
            "expected_value": expected,
            "coordinates": {"x": x_loc, "y": y_loc},
            "shot_type": shot_type,
        }
    )


# =============================================================================
# ADVANCED GAME REPORT
# =============================================================================


@advanced_api_bp.route("/game/<int:game_id>/report")
@login_required
@team_access_required
def get_advanced_game_report(game_id):
    """
    Get comprehensive advanced game report data.

    Returns:
        - Game metadata
        - Team box score and advanced metrics
        - Player box scores with advanced stats
        - Four factors comparison
        - Shot chart data
        - Scoring breakdown by quarter
        - Top performers
        - Clutch performance
        - Play effectiveness
    """
    from core.advanced_game_report import (
        TeamBox,
        PlayerBox,
        team_advanced,
        player_advanced,
    )

    game = Game.query.filter_by(id=game_id, team_id=session.get('current_team_id')).first()
    if not game:
        abort(404)
    stats = PlayerStat.query.filter_by(game_id=game_id).all()
    shots = ShotEvent.query.filter_by(game_id=game_id).all()
    events = (
        GameEvent.query.filter_by(game_id=game_id)
        .order_by(GameEvent.timestamp, GameEvent.id)
        .all()
    )

    if not stats:
        return jsonify({"error": "No stats for this game"}), 404

    # Build team box score
    team_box = TeamBox(
        pts=sum(s.points or 0 for s in stats),
        fgm=sum(s.fgm or 0 for s in stats),
        fga=sum(s.fga or 0 for s in stats),
        tpm=sum(s.tpm or 0 for s in stats),
        tpa=sum(s.tpa or 0 for s in stats),
        ftm=sum(s.ftm or 0 for s in stats),
        fta=sum(s.fta or 0 for s in stats),
        orb=sum(s.oreb or 0 for s in stats),
        drb=sum(s.dreb or 0 for s in stats),
        trb=sum((s.oreb or 0) + (s.dreb or 0) for s in stats),
        ast=sum(s.ast or 0 for s in stats),
        stl=sum(s.stl or 0 for s in stats),
        blk=sum(s.blk or 0 for s in stats),
        tov=sum(s.tov or 0 for s in stats),
    )

    # Estimate opponent box score
    team_poss = team_box.fga + 0.44 * team_box.fta - team_box.orb + team_box.tov
    opp_fga_est = int(team_poss * 0.6) if team_poss > 0 else 0
    opp_fta_est = int(opp_fga_est * 0.25) if opp_fga_est > 0 else 0

    opp_box = TeamBox(
        pts=game.opponent_score,
        fgm=0,
        fga=opp_fga_est,
        tpm=0,
        tpa=0,
        ftm=0,
        fta=opp_fta_est,
        orb=0,
        drb=team_box.orb,
        trb=team_box.orb,
        ast=0,
        stl=0,
        blk=0,
        tov=int(team_poss * 0.15) if team_poss > 0 else 0,
    )

    # Calculate team advanced metrics
    team_adv = team_advanced(team_box, opp_box)
    opp_adv = team_advanced(opp_box, team_box)

    # Build player box scores
    players = []
    for s in stats:
        minutes = 0
        if s.minutes:
            if isinstance(s.minutes, str) and ":" in s.minutes:
                parts = s.minutes.split(":")
                minutes = (
                    float(parts[0]) + float(parts[1]) / 60
                    if len(parts) > 1
                    else float(parts[0])
                )
            else:
                try:
                    minutes = float(s.minutes)
                except (ValueError, TypeError):
                    minutes = 0

        players.append(
            PlayerBox(
                name=s.player_name,
                minutes=minutes,
                pts=s.points or 0,
                fgm=s.fgm or 0,
                fga=s.fga or 0,
                tpm=s.tpm or 0,
                tpa=s.tpa or 0,
                ftm=s.ftm or 0,
                fta=s.fta or 0,
                orb=s.oreb or 0,
                drb=s.dreb or 0,
                trb=(s.oreb or 0) + (s.dreb or 0),
                ast=s.ast or 0,
                stl=s.stl or 0,
                blk=s.blk or 0,
                tov=s.tov or 0,
            )
        )

    # Calculate player advanced metrics
    team_minutes_total = 200.0  # 40-minute game
    player_rows = [player_advanced(p, team_box, team_minutes_total, opp_box) for p in players]
    player_rows.sort(key=lambda r: r["pts"], reverse=True)

    # Add basic stats to player rows
    for i, s in enumerate(sorted(stats, key=lambda x: x.points or 0, reverse=True)):
        if i < len(player_rows):
            player_rows[i]["fgm"] = s.fgm or 0
            player_rows[i]["fga"] = s.fga or 0
            player_rows[i]["tpm"] = s.tpm or 0
            player_rows[i]["tpa"] = s.tpa or 0
            player_rows[i]["ftm"] = s.ftm or 0
            player_rows[i]["fta"] = s.fta or 0
            player_rows[i]["oreb"] = s.oreb or 0
            player_rows[i]["dreb"] = s.dreb or 0
            player_rows[i]["stl"] = s.stl or 0
            player_rows[i]["blk"] = s.blk or 0
            player_rows[i]["fg_pct"] = safe_percentage(s.fgm, s.fga)
            player_rows[i]["tp_pct"] = safe_percentage(s.tpm, s.tpa)
            player_rows[i]["ft_pct"] = safe_percentage(s.ftm, s.fta)

    # Shot chart data
    shot_data = [
        {
            "x": s.x_loc,
            "y": s.y_loc,
            "result": s.result,
            "points": s.points,
            "player": s.player_name,
            "quarter": s.quarter,
            "zone": classify_shot_zone(s.x_loc, s.y_loc, s.shot_type),
        }
        for s in shots
    ]

    # Zone breakdown
    zones = {}
    for shot in shot_data:
        zone = shot["zone"]
        if zone not in zones:
            zones[zone] = {"makes": 0, "attempts": 0, "points": 0}
        zones[zone]["attempts"] += 1
        zones[zone]["points"] += shot["points"] or 0
        if shot["result"] == "made":
            zones[zone]["makes"] += 1

    for zone in zones:
        zones[zone]["fg_pct"] = safe_percentage(
            zones[zone]["makes"], zones[zone]["attempts"]
        )
        zones[zone]["pps"] = (
            round(zones[zone]["points"] / zones[zone]["attempts"], 2)
            if zones[zone]["attempts"] > 0
            else 0
        )

    # Quarterly scoring breakdown and chronological score progression.
    # GameEvents are authoritative; made ShotEvents are added only when they
    # are not already represented by a matching GameEvent (schema4 logs both
    # for the same shot), so nothing is double counted.
    quarters = {
        1: {"team": 0, "opp": 0},
        2: {"team": 0, "opp": 0},
        3: {"team": 0, "opp": 0},
        4: {"team": 0, "opp": 0},
    }
    score_progression = []
    cumulative_team = 0
    cumulative_opp = 0
    fg_event_counts = {}
    ft_event_counts = {}
    saw_opp_score = False

    for e in events:
        quarter = _report_quarter_number(e.quarter)
        team_pts = _report_team_event_points(e)
        opp_pts = (
            _report_opponent_points(e.detail) if e.event_type == "OPP_SCORE" else 0
        )
        if opp_pts > 0:
            saw_opp_score = True
        if e.event_type in ("SHOT_2PT", "SHOT_3PT") and e.shot_attempt == "made":
            family = 3 if e.event_type == "SHOT_3PT" else 2
            key = (_report_player_key(e.player_name), quarter or 1, family)
            fg_event_counts[key] = fg_event_counts.get(key, 0) + 1
        elif e.event_type in ("FT_MADE", "FT") and team_pts > 0:
            # Match made FT ShotEvents against the number of made free throws
            # this event represents (FT_MADE = 1, legacy FT detail ftm = N).
            key = (_report_player_key(e.player_name), quarter or 1)
            ft_event_counts[key] = ft_event_counts.get(key, 0) + team_pts

        if quarter is not None:
            entry = quarters.setdefault(quarter, {"team": 0, "opp": 0})
            entry["team"] += team_pts
            entry["opp"] += opp_pts

        if team_pts or opp_pts:
            cumulative_team += team_pts
            cumulative_opp += opp_pts
            score_progression.append(
                {
                    "timestamp": e.timestamp,
                    "quarter": e.quarter,
                    "team_score": cumulative_team,
                    "opp_score": cumulative_opp,
                    "margin": cumulative_team - cumulative_opp,
                }
            )

    ft_shot_types = (
        "ft",
        "ftm",
        "free_throw",
        "free_throws",
        "free-throw",
        "free-throws",
        "free throw",
        "free throws",
    )
    made_shots = [s for s in shots if (s.result or "").lower() == "made"]
    for s in made_shots:
        quarter = _report_quarter_number(s.quarter) or 1
        shot_type = (s.shot_type or "").strip().lower()
        if shot_type in ft_shot_types:
            key = (_report_player_key(s.player_name), quarter)
            if ft_event_counts.get(key, 0) > 0:
                ft_event_counts[key] -= 1
                continue
            team_pts = s.points if (s.points or 0) > 0 else 1
        else:
            if shot_type in ("3pt", "3", "three", "three_pointer"):
                family = 3
            elif shot_type in ("2pt", "2", "two"):
                family = 2
            else:
                family = 3 if (s.points or 0) >= 3 else 2
            key = (_report_player_key(s.player_name), quarter, family)
            if fg_event_counts.get(key, 0) > 0:
                fg_event_counts[key] -= 1
                continue
            team_pts = s.points if (s.points or 0) > 0 else family
        entry = quarters.setdefault(quarter, {"team": 0, "opp": 0})
        entry["team"] += int(team_pts or 0)

    # No usable GameEvent scoring: fall back to made ShotEvents grouped by
    # quarter (ShotEvents carry no timestamps/opponent score).
    if not score_progression and made_shots:
        for s in sorted(
            made_shots,
            key=lambda shot: (_report_quarter_number(shot.quarter) or 1, shot.id or 0),
        ):
            quarter = _report_quarter_number(s.quarter) or 1
            shot_type = (s.shot_type or "").strip().lower()
            if shot_type in ft_shot_types:
                team_pts = s.points if (s.points or 0) > 0 else 1
            elif shot_type in ("3pt", "3", "three", "three_pointer"):
                team_pts = s.points if (s.points or 0) > 0 else 3
            else:
                team_pts = s.points if (s.points or 0) > 0 else 2
            cumulative_team += int(team_pts or 0)
            score_progression.append(
                {
                    "timestamp": s.id,
                    "quarter": quarter,
                    "team_score": cumulative_team,
                    "opp_score": 0,
                    "margin": cumulative_team,
                }
            )

    # When no usable OPP_SCORE event exists (imported/legacy games), preserve
    # the game's final opponent total on the last progression point instead of
    # reporting an all-zero opponent timeline. Per-quarter opponent splits are
    # left untouched because there is no event data to attribute them.
    if not saw_opp_score and score_progression and (game.opponent_score or 0) > 0:
        final_opp = int(game.opponent_score)
        last = score_progression[-1]
        last["opp_score"] = final_opp
        last["margin"] = last["team_score"] - final_opp

    # Top performers
    top_performers = sorted(player_rows, key=lambda x: x["pts"], reverse=True)[:3]

    # Clutch performance (last 5 minutes, margin <= 5)
    clutch_stats = {"plays": 0, "points": 0, "fgm": 0, "fga": 0}
    for e in events:
        if e.score_margin is None or e.quarter is None:
            continue
        time_secs = parse_time_to_seconds(e.time_remaining or "5:00")
        if ClutchPerformance.is_clutch_situation(
            e.score_margin, time_secs, e.quarter
        ):
            clutch_stats["plays"] += 1
            if e.event_type in ["SHOT_2PT", "SHOT_3PT"]:
                clutch_stats["fga"] += 1
                if e.shot_attempt == "made":
                    clutch_stats["fgm"] += 1
                    pts = 2 if e.event_type == "SHOT_2PT" else 3
                    clutch_stats["points"] += pts
            elif e.event_type == "FT_MADE":
                clutch_stats["points"] += 1

    return jsonify(
        {
            "game": {
                "id": game.id,
                "date": game.date,
                "opponent": game.opponent,
                "team_score": game.team_score,
                "opponent_score": game.opponent_score,
                "result": game.result,
                "type": game.game_type,
            },
            "team": team_adv,
            "opponent": opp_adv,
            "players": player_rows,
            "shots": shot_data,
            "zones": zones,
            "quarters": quarters,
            "score_progression": score_progression,
            "top_performers": top_performers,
            "clutch": clutch_stats,
            "four_factors": {
                "team": {
                    "efg_pct": team_adv.get("efg_pct", 0),
                    "tov_pct": team_adv.get("tov_pct", 0),
                    "orb_pct": team_adv.get("orb_pct", 0),
                    "ft_rate": team_adv.get("ftr", 0),
                },
                "opponent": {
                    "efg_pct": opp_adv.get("efg_pct", 0),
                    "tov_pct": opp_adv.get("tov_pct", 0),
                    "orb_pct": opp_adv.get("orb_pct", 0),
                    "ft_rate": opp_adv.get("ftr", 0),
                },
            },
        }
    )


# =============================================================================
# LINEUPS API
# =============================================================================


@advanced_api_bp.route("/lineups")
@login_required
@team_access_required
def get_all_lineups():
    """Get all lineups with cached stats, sorted by total minutes played.

    Query params:
        game_type: Filter by game type (Season, Friendly, ALL)
        min_minutes: Minimum minutes played to include
        sort_by: Sort field (total_minutes, net_rating, ortg, drtg)
    """
    game_type = request.args.get("game_type", "ALL")
    min_minutes = request.args.get("min_minutes", 0, type=float)
    sort_by = request.args.get("sort_by", "total_seconds")
    team_id = _current_team_id()
    season_id = _current_season_id(team_id)

    query = Lineup.query.filter(Lineup.team_id == team_id)

    # Filter by minimum minutes
    if min_minutes > 0:
        query = query.filter(Lineup.total_seconds >= min_minutes * 60)

    # Map sort_by names to actual columns
    sort_column_map = {
        "total_minutes": Lineup.total_seconds,
        "total_seconds": Lineup.total_seconds,
        "net_rating": Lineup.net_rating,
        "ortg": Lineup.ortg,
        "drtg": Lineup.drtg,
        "games_played": Lineup.games_played,
    }
    sort_column = sort_column_map.get(sort_by, Lineup.total_seconds)
    query = query.order_by(desc(sort_column))

    lineups = query.all()

    if game_type != "ALL" or season_id != "ALL":
        # Only include lineups that actually appeared in this team's games
        # of the requested type/season (cached totals mix scopes).
        allowed_ids = set(_team_game_ids(team_id, game_type,
                                         season_id=season_id))
        if not allowed_ids:
            lineups = []
        else:
            # One batched query for the whole page instead of one per lineup:
            # a team with hundreds of lineups would otherwise cost hundreds
            # of round trips on every /lineups request.
            present = {
                row[0]
                for row in db.session.query(LineupSegment.lineup_id)
                .filter(LineupSegment.game_id.in_(list(allowed_ids)))
                .distinct()
            }
            lineups = [l for l in lineups if l.id in present]

    return jsonify(
        {
            "total": len(lineups),
            "game_type": game_type,
            "lineups": [
                {
                    "id": l.id,
                    "display_name": l.display_name,
                    "players": l.players,
                    "total_minutes": round(l.total_seconds / 60, 1),
                    "games_played": l.games_played,
                    "segment_count": l.segment_count,
                    "possessions": l.total_possessions,
                    "points_scored": l.points_scored,
                    "points_allowed": l.points_allowed,
                    "ortg": l.ortg,
                    "drtg": l.drtg,
                    "net_rating": l.net_rating,
                    "is_starting": l.is_starting,
                }
                for l in lineups
            ],
        }
    )


@advanced_api_bp.route("/lineup/<int:lineup_id>")
@login_required
@team_access_required
def get_lineup_card(lineup_id):
    """Get detailed stats for a single lineup (card view).

    Includes per-game breakdown and segment details.
    """
    team_id = _current_team_id()
    lineup = _get_owned_lineup(lineup_id, team_id)
    if lineup is None:
        abort(404)
    season_id = _current_season_id(team_id)
    scoped_game_ids = (
        None if season_id == "ALL"
        else set(_team_game_ids(team_id, "ALL", season_id=season_id))
    )

    # Get all segments for this lineup (only this team's games; legacy
    # shared lineups may have segments from other teams pointing at the
    # same row — never expose those).
    segments_q = (
        LineupSegment.query.join(Game, LineupSegment.game_id == Game.id)
        .filter(LineupSegment.lineup_id == lineup_id, Game.team_id == team_id)
    )
    if scoped_game_ids is not None:
        segments_q = segments_q.filter(
            LineupSegment.game_id.in_(list(scoped_game_ids))
        )
    segments = segments_q.all()

    # Group by game
    games_data = {}
    for segment in segments:
        game_id = segment.game_id
        if game_id not in games_data:
            game = Game.query.filter_by(id=game_id, team_id=team_id).first()
            games_data[game_id] = {
                "game_id": game_id,
                "date": game.date if game else None,
                "opponent": game.opponent if game else "Unknown",
                "result": game.result if game else None,
                "team_score": game.team_score if game else 0,
                "opponent_score": game.opponent_score if game else 0,
                "total_seconds": 0,
                "points_scored": 0,
                "points_allowed": 0,
                "possessions": 0,
                "segments": [],
            }

        games_data[game_id]["total_seconds"] += segment.duration_seconds or 0
        games_data[game_id]["points_scored"] += segment.points_scored or 0
        games_data[game_id]["points_allowed"] += segment.points_allowed or 0
        games_data[game_id]["possessions"] += segment.possessions or 0
        games_data[game_id]["segments"].append(
            {
                "segment_id": segment.id,
                "quarter": segment.quarter,
                "duration_seconds": segment.duration_seconds,
                "points_scored": segment.points_scored,
                "points_allowed": segment.points_allowed,
            }
        )

    # Convert to list and sort by date
    games_list = sorted(
        games_data.values(), key=lambda x: x["date"] or "", reverse=True
    )

    fg_pct = safe_percentage(lineup.fgm, lineup.fga)
    tp_pct = safe_percentage(lineup.tpm, lineup.tpa)
    ft_pct = safe_percentage(lineup.ftm, lineup.fta)

    return jsonify(
        {
            "lineup": {
                "id": lineup.id,
                "display_name": lineup.display_name,
                "players": lineup.players,
                "lineup_hash": lineup.lineup_hash,
                "is_starting": lineup.is_starting,
                "created_at": lineup.created_at.isoformat()
                if lineup.created_at
                else None,
                "last_updated": lineup.last_updated.isoformat()
                if lineup.last_updated
                else None,
            },
            "stats": {
                "total_minutes": round(lineup.total_seconds / 60, 1),
                "games_played": lineup.games_played,
                "segment_count": lineup.segment_count,
                "possessions": lineup.total_possessions,
                "points_scored": lineup.points_scored,
                "points_allowed": lineup.points_allowed,
                "ortg": lineup.ortg,
                "drtg": lineup.drtg,
                "net_rating": lineup.net_rating,
                "ppg": round(lineup.points_scored / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "opp_ppg": round(lineup.points_allowed / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "fgm": lineup.fgm,
                "fga": lineup.fga,
                "fg_pct": fg_pct,
                "tpm": lineup.tpm,
                "tpa": lineup.tpa,
                "tp_pct": tp_pct,
                "ftm": lineup.ftm,
                "fta": lineup.fta,
                "ft_pct": ft_pct,
                "oreb": lineup.oreb,
                "dreb": lineup.dreb,
                "reb": lineup.oreb + lineup.dreb,
                "ast": lineup.ast,
                "stl": lineup.stl,
                "blk": lineup.blk,
                "tov": lineup.tov,
                "rpg": round((lineup.oreb + lineup.dreb) / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "apg": round(lineup.ast / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "spg": round(lineup.stl / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "bpg": round(lineup.blk / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
                "topg": round(lineup.tov / lineup.games_played, 1)
                if lineup.games_played > 0
                else 0,
            },
            "games": games_list,
            "opponent_shots": get_opponent_shots_for_lineup(
                lineup_id, game_ids=scoped_game_ids
            ),
            "player_shots": get_player_shots_for_lineup(
                lineup_id, game_ids=scoped_game_ids
            ),
        }
    )


def _parse_opponent_shot_detail(detail):
    """Safely normalize legacy OPP_SCORE detail payloads to a dict.

    Accepts JSON/Python-literal dicts, finite numeric values and digit
    strings (meaning points); anything malformed falls back to an empty dict.
    """
    if detail is None or isinstance(detail, bool):
        return {}
    if isinstance(detail, dict):
        return detail
    if isinstance(detail, (int, float)):
        if isinstance(detail, float) and not math.isfinite(detail):
            return {}
        try:
            return {"points": int(detail)}
        except (ValueError, OverflowError):
            return {}
    if not isinstance(detail, str):
        return {}
    text = detail.strip()
    if not text:
        return {}
    if text.isdigit() and text.isascii():
        return {"points": int(text)}
    for parser in (json.loads, ast.literal_eval):
        try:
            parsed = parser(text)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, bool):
            continue
        if isinstance(parsed, (int, float)):
            if isinstance(parsed, float) and not math.isfinite(parsed):
                continue
            try:
                return {"points": int(parsed)}
            except (ValueError, OverflowError):
                continue
        if isinstance(parsed, str):
            parsed_text = parsed.strip()
            if parsed_text.isdigit() and parsed_text.isascii():
                return {"points": int(parsed_text)}
    return {}


def _coerce_shot_points(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and text.isascii():
            return int(text)
    return None


def get_opponent_shots_for_lineup(lineup_id, game_ids=None):
    """Get opponent shot locations for all segments in a lineup."""
    from core.models import GameEvent

    lineup = Lineup.query.get(lineup_id)
    if lineup is None:
        return []
    segments_q = (
        LineupSegment.query.join(Game, LineupSegment.game_id == Game.id)
        .filter(
            LineupSegment.lineup_id == lineup_id,
            Game.team_id == lineup.team_id,
        )
    )
    if game_ids is not None:
        segments_q = segments_q.filter(
            LineupSegment.game_id.in_(list(game_ids))
        )
    segments = segments_q.all()
    if not segments:
        return []

    shots = []
    for segment in segments:
        # Get OPP_SCORE events during this segment with shot locations
        segment_shots = GameEvent.query.filter(
            GameEvent.game_id == segment.game_id,
            GameEvent.event_type == "OPP_SCORE",
            GameEvent.timestamp >= segment.start_timestamp,
            GameEvent.timestamp <= (segment.end_timestamp or 9999999999999),
        ).all()

        for shot in segment_shots:
            x = shot.x_loc if hasattr(shot, "x_loc") else None
            y = shot.y_loc if hasattr(shot, "y_loc") else None
            # Parse legacy detail safely to get result/points
            detail = _parse_opponent_shot_detail(shot.detail)
            result = detail.get("result")
            if not isinstance(result, str) or not result:
                result = "made"
            points = _coerce_shot_points(detail.get("points"))

            if x is not None and y is not None or shot.zone:
                shots.append(
                    {
                        "x": x,
                        "y": y,
                        "result": result,
                        "points": points,
                        "quarter": shot.quarter,
                        "game_id": segment.game_id,
                        "zone": shot.zone,
                    }
                )

    return shots


def get_player_shots_for_lineup(lineup_id, game_ids=None):
    """Get individual shot locations for all players in a lineup during its segments."""
    from core.models import ShotEvent, Lineup

    lineup = Lineup.query.get(lineup_id)
    if not lineup or not lineup.players:
        return {}

    segments_q = (
        LineupSegment.query.join(Game, LineupSegment.game_id == Game.id)
        .filter(
            LineupSegment.lineup_id == lineup_id,
            Game.team_id == lineup.team_id,
        )
    )
    if game_ids is not None:
        segments_q = segments_q.filter(
            LineupSegment.game_id.in_(list(game_ids))
        )
    segments = segments_q.all()
    if not segments:
        return {p: [] for p in lineup.players}

    player_shots = {p: [] for p in lineup.players}

    for segment in segments:
        # Fetch shots for all players in the lineup during this segment's window
        shots = ShotEvent.query.filter(
            ShotEvent.game_id == segment.game_id,
            ShotEvent.player_name.in_(lineup.players),
            ShotEvent.x_loc.isnot(None),
            ShotEvent.y_loc.isnot(None),
        ).all()

        # We need to filter shots that happened during this specific segment
        # Since ShotEvent doesn't have lineup_segment_id, we use timestamp from GameEvent if possible
        # or just use the Game ID if we assume segments cover the whole time they were on.
        # Actually, for a specific 5-man lineup, if they are on court, any shot by them
        # in that game should ideally be attributed to that lineup segment if we had the link.

        # To be precise, we'll look for GameEvents of type SHOT_2PT/SHOT_3PT linked to this segment
        from core.models import GameEvent

        linked_shots = GameEvent.query.filter(
            GameEvent.lineup_segment_id == segment.id,
            GameEvent.event_type.in_(["SHOT_2PT", "SHOT_3PT"]),
        ).all()

        for ls in linked_shots:
            if ls.player_name in player_shots:
                player_shots[ls.player_name].append(
                    {
                        "x": ls.x_loc,
                        "y": ls.y_loc,
                        "result": "made" if ls.shot_attempt == "made" else "missed",
                        "type": "3pt" if ls.event_type == "SHOT_3PT" else "2pt",
                        "quarter": ls.quarter,
                        "game_id": segment.game_id,
                    }
                )

    return player_shots


def _normalize_segment_players(raw_players):
    if isinstance(raw_players, str):
        try:
            import json

            return json.loads(raw_players)
        except Exception:
            return []
    return raw_players or []


def _segment_matches_combination(segment_players, combo_players):
    segment_set = set(segment_players or [])
    return all(player in segment_set for player in combo_players)


def _get_segments_for_combination(combo_players, game_ids=None, with_combo=True):
    # game_ids=None is never allowed from team-scoped callers: an empty
    # team must yield no segments, not the whole table.
    if game_ids is None or len(game_ids) == 0:
        return []
    query = LineupSegment.query.filter(LineupSegment.game_id.in_(game_ids))

    segments = []
    for segment in query.all():
        players = _normalize_segment_players(segment.players)
        is_match = _segment_matches_combination(players, combo_players)
        if (with_combo and is_match) or (not with_combo and not is_match):
            segments.append(segment)
    return segments


def _get_team_shots_for_segments(segments, player_filter=None):
    """Get 2PT/3PT shot events with coordinates for given segments.

    Supports both linked events (`lineup_segment_id`) and legacy events that
    only have timestamp ranges.
    """
    if not segments:
        return []

    normalized_filter = {
        p.strip().lower() for p in (player_filter or []) if p and p.strip()
    }
    segment_ids = [s.id for s in segments]

    game_ranges = {}
    for segment in segments:
        game_ranges.setdefault(segment.game_id, []).append(
            (segment.start_timestamp, segment.end_timestamp or 9999999999999)
        )

    from core.models import GameEvent

    linked_shots = GameEvent.query.filter(
        GameEvent.lineup_segment_id.in_(segment_ids),
        GameEvent.event_type.in_(["SHOT_2PT", "SHOT_3PT"]),
        GameEvent.x_loc.isnot(None),
        GameEvent.y_loc.isnot(None),
    ).all()

    # Legacy fallback: events without lineup_segment_id, matched by timestamp.
    unlinked_shots = GameEvent.query.filter(
        GameEvent.game_id.in_(list(game_ranges.keys())),
        GameEvent.lineup_segment_id.is_(None),
        GameEvent.event_type.in_(["SHOT_2PT", "SHOT_3PT"]),
        GameEvent.x_loc.isnot(None),
        GameEvent.y_loc.isnot(None),
    ).all()

    selected_shots = {shot.id: shot for shot in linked_shots}
    for shot in unlinked_shots:
        ranges = game_ranges.get(shot.game_id, [])
        ts = shot.timestamp or 0
        if any(start <= ts <= end for start, end in ranges):
            selected_shots[shot.id] = shot

    shots = []
    for shot in selected_shots.values():
        shot_player = (shot.player_name or "").strip().lower()
        if normalized_filter and shot_player not in normalized_filter:
            continue
        made = shot.shot_attempt == "made"
        shot_type = "3pt" if shot.event_type == "SHOT_3PT" else "2pt"
        shots.append(
            {
                "x": shot.x_loc,
                "y": shot.y_loc,
                "result": "made" if made else "missed",
                "shot_type": shot_type,
                "points": 3 if (made and shot_type == "3pt") else (2 if made else 0),
                "quarter": shot.quarter,
                "game_id": shot.game_id,
                "player_name": shot.player_name,
            }
        )
    return shots


def _summarize_shots(shots):
    attempts = len(shots)
    makes = sum(1 for s in shots if s.get("result") == "made")
    points = sum(int(s.get("points", 0) or 0) for s in shots)
    two_att = sum(1 for s in shots if s.get("shot_type") == "2pt")
    two_made = sum(
        1 for s in shots if s.get("shot_type") == "2pt" and s.get("result") == "made"
    )
    three_att = sum(1 for s in shots if s.get("shot_type") == "3pt")
    three_made = sum(
        1 for s in shots if s.get("shot_type") == "3pt" and s.get("result") == "made"
    )

    fg_pct = safe_percentage(makes, attempts)
    two_pct = safe_percentage(two_made, two_att)
    three_pct = safe_percentage(three_made, three_att)
    efg_pct = round(calculate_efg_percent(makes, three_made, attempts), 1)

    return {
        "attempts": attempts,
        "makes": makes,
        "points": points,
        "fg_pct": fg_pct,
        "two_pt": {"attempts": two_att, "makes": two_made, "pct": two_pct},
        "three_pt": {"attempts": three_att, "makes": three_made, "pct": three_pct},
        "efg_pct": efg_pct,
        "pps": round(points / attempts, 2) if attempts > 0 else 0.0,
    }


def _summarize_combination_by_game(segments):
    """Aggregate stats by game for a list of segments."""
    from collections import defaultdict
    from core.models import Game

    game_stats = defaultdict(
        lambda: {
            "points_scored": 0,
            "points_allowed": 0,
            "possessions": 0,
            "duration_seconds": 0,
        }
    )

    for s in segments:
        gs = game_stats[s.game_id]
        gs["points_scored"] += s.points_scored or 0
        gs["points_allowed"] += s.points_allowed or 0
        gs["possessions"] += s.possessions or 0
        gs["duration_seconds"] += s.duration_seconds or 0

    result = []
    for game_id, stats in game_stats.items():
        game = Game.query.filter_by(id=game_id, team_id=session.get('current_team_id')).first()
        if not game:
            continue

        # Calculate ratings
        poss = stats["possessions"]
        ortg = round(calculate_ortg(stats["points_scored"], poss), 1) if poss > 0 else 0
        drtg = (
            round(calculate_ortg(stats["points_allowed"], poss), 1) if poss > 0 else 0
        )

        result.append(
            {
                "game_id": game_id,
                "date": game.date,
                "opponent": game.opponent,
                "result": game.result,
                "team_score": game.team_score,
                "opponent_score": game.opponent_score,
                **stats,
                "ortg": ortg,
                "drtg": drtg,
                "net": round(ortg - drtg, 1),
            }
        )

    return sorted(result, key=lambda x: x["date"] or "", reverse=True)


@advanced_api_bp.route("/lineup/<int:lineup_id>", methods=["PUT"])
@login_required
@team_access_required
def update_lineup_name(lineup_id):
    """Update the display name of a lineup.

    Request body:
        display_name: New display name for the lineup
    """
    denied = auditor_write_guard()
    if denied is not None:
        return denied
    data = request.get_json()
    if not data or "display_name" not in data:
        return jsonify({"error": "display_name required"}), 400

    team_id = _current_team_id()
    lineup = _get_owned_lineup(lineup_id, team_id)
    if lineup is None:
        abort(404)
    lineup.display_name = data["display_name"]
    db.session.commit()

    return jsonify(
        {
            "success": True,
            "lineup": {
                "id": lineup.id,
                "display_name": lineup.display_name,
            },
        }
    )


@advanced_api_bp.route("/lineup/by-players", methods=["POST"])
@login_required
@team_access_required
def get_lineup_by_players():
    """Get lineup stats by player combination.

    Request body:
        players: List of 5 player names

    Returns:
        Lineup stats if found, or 404 if lineup doesn't exist.
    """
    import hashlib
    from core.services.lineup_service import generate_lineup_hash

    data = request.get_json()
    if not data or "players" not in data:
        return jsonify({"error": "players list required"}), 400

    players = data["players"]
    if len(players) != 5:
        return jsonify({"error": "Exactly 5 players required"}), 400

    lineup_hash = generate_lineup_hash(players)
    team_id = _current_team_id()
    lineup = Lineup.query.filter_by(team_id=team_id, lineup_hash=lineup_hash).first()

    if not lineup:
        return jsonify(
            {
                "found": False,
                "lineup_hash": lineup_hash,
                "players": sorted(players),
            }
        ), 404

    # Return the same format as get_lineup_card
    return jsonify(
        {
            "found": True,
            "lineup_id": lineup.id,
            "redirect": f"/api/advanced/lineup/{lineup.id}",
        }
    )


@advanced_api_bp.route("/lineup-optimizer")
@login_required
@team_access_required
def get_lineup_optimizer():
    """Rank the best 5-man units for a game context (team-scoped).

    Query params:
        context: one of balanced, vs_zone, vs_fast, protect_lead,
            need_stops, need_score (default: balanced).
    """
    from core.services.lineup_service import (
        OPTIMIZER_CONTEXTS,
        rank_lineups_for_context,
    )

    context = request.args.get("context", "balanced")
    if context not in OPTIMIZER_CONTEXTS:
        return (
            jsonify(
                {
                    "error": (
                        "Invalid context. Use one of: "
                        + ", ".join(OPTIMIZER_CONTEXTS)
                    )
                }
            ),
            400,
        )
    team_id = session.get("current_team_id")
    game_type = request.args.get("game_type", "ALL")
    season_id = _current_season_id(team_id)
    result = rank_lineups_for_context(
        team_id, context, game_type=game_type, season_id=season_id
    )
    return jsonify(result)


# =============================================================================
# EXTERNAL SIDECAR PROMOTION (explicit GM action)
# =============================================================================

EXTERNAL_DRAFT_SOURCE = "EXTERNAL"
EXTERNAL_DRAFT_GAME_TYPE = "Draft"


def _external_draft_dates(game_date, season_label):
    """Normalize sidecar dates to (display, sort_date).

    Sidecar dates are "DD/MM" (playbasket calendars carry no year),
    "DD/MM/YYYY", or ISO. Follows the repo convention (DD-MM-YYYY display,
    YYYY-MM-DD sort). Bare "DD/MM" years come from the season label
    ("2025/2026": Sept-Dec -> first year, else second).
    """
    from datetime import datetime

    raw = (game_date or "").strip().replace("-", "/")
    year = month = day = None
    cells = [c.strip() for c in raw.split("/")]
    try:
        if len(cells) == 3 and len(cells[0]) == 4:
            year, month, day = int(cells[0]), int(cells[1]), int(cells[2])
        elif len(cells) == 3:
            day, month, year = int(cells[0]), int(cells[1]), int(cells[2])
        elif len(cells) == 2 and cells[0] and cells[1]:
            day, month = int(cells[0]), int(cells[1])
    except ValueError:
        year = month = day = None
    if year is None:
        years = [int(p) for p in (season_label or "").replace("-", "/").split("/")
                 if p.strip().isdigit() and len(p.strip()) == 4]
        if len(years) >= 2:
            year = years[0] if (month or 0) >= 9 else years[1]
        elif years:
            year = years[0]
        else:
            year = datetime.utcnow().year
    month = month or 9
    day = day or 1
    try:
        datetime(year, month, day)
    except ValueError:
        month, day = 9, 1
    return f"{day:02d}-{month:02d}-{year:04d}", f"{year:04d}-{month:02d}-{day:02d}"


@advanced_api_bp.route("/external/games/<int:ext_game_id>/promote", methods=["POST"])
@login_required
@team_access_required
def promote_external_game(ext_game_id):
    """Promote one sidecar game to an internal draft (explicit GM action).

    The SQLite sidecar (core.external_store) is reference data only: this
    endpoint is the single sanctioned path to an internal Game. It creates
    a draft (game_type "Draft" so it stays out of Season/Friendly views,
    source "EXTERNAL") scoped to the session team, only when the sidecar
    championship is tracked by that team. Unplayed fixtures (no score yet)
    are rejected with 400 so they never become 0-0 losses; the GM promotes
    only played games, then corrects sides when filling the draft. The championship source_url lives in the sidecar and is
    echoed back in the response (Game has no URL column).
    Re-promoting the same fixture returns the existing draft (idempotent).
    """
    from flask import current_app
    from flask_login import current_user
    from core import external_store as store
    from core.models import Game, TrackedChampionship, log_admin_action
    from core.services.season_service import resolve_season_id

    team_id = session.get("current_team_id")
    if team_id is None:
        return jsonify({"error": "No team in scope"}), 400

    if not current_app.config.get("LOGIN_DISABLED", False):
        if getattr(current_user, "is_auditor", False):
            return jsonify({"error": "Auditors have read-only access"}), 403
        allowed = bool(getattr(current_user, "is_gm", False))
        if not allowed:
            from core.models import TeamAssignment

            assignment = TeamAssignment.query.filter_by(
                user_id=getattr(current_user, "id", None), team_id=team_id
            ).first()
            allowed = bool(
                assignment
                and (assignment.is_coach or assignment.is_team_gm)
            )
        if not allowed:
            return jsonify({"error": "GM or coach access required"}), 403

    try:
        conn = store.connect()
    except Exception:
        return jsonify({"error": "External cache unavailable"}), 503
    try:
        ext = store.get_game(conn, ext_game_id)
        champ = (store.get_championship(conn, ext["championship_id"])
                 if ext is not None else None)
    finally:
        conn.close()
    if ext is None or champ is None:
        return jsonify({"error": "Unknown external game"}), 404

    tracked = TrackedChampionship.query.filter_by(
        team_id=team_id, provider=champ["provider"],
        comitato_codice=champ["comitato_codice"],
        codice_campionato=champ["codice_campionato"],
        codice_fase=champ["codice_fase"],
        codice_girone=champ["codice_girone"],
        season_label=champ["season_label"]).first()
    if tracked is None or tracked.team is None:
        return jsonify(
            {"error": "External championship is not tracked by your team"}
        ), 403
    if not current_app.config.get("LOGIN_DISABLED", False):
        own_org = getattr(current_user, "organization_id", None)
        if own_org is None or own_org != tracked.team.organization_id:
            return jsonify(
                {"error": "You do not administer this organization"}
            ), 403

    home = (ext["home"] or "").strip()
    away = (ext["away"] or "").strip()
    if home and away:
        opponent = f"{home} vs {away}"
    else:
        opponent = home or away or f"External game {ext_game_id}"
    opponent = opponent[:100]
    if ext["home_score"] is None and ext["away_score"] is None:
        return jsonify(
            {"error": "Cannot promote an unplayed game (no score yet)"}
        ), 400
    team_score = ext["home_score"] if ext["home_score"] is not None else 0
    opponent_score = ext["away_score"] if ext["away_score"] is not None else 0
    display_date, sort_date = _external_draft_dates(ext["game_date"],
                                                    champ["season_label"])

    existing = Game.query.filter_by(
        team_id=team_id, source=EXTERNAL_DRAFT_SOURCE,
        opponent=opponent, sort_date=sort_date).first()
    if existing is not None:
        return jsonify({
            "game_id": existing.id,
            "already_promoted": True,
            "opponent": existing.opponent,
            "date": existing.date,
            "sort_date": existing.sort_date,
            "game_type": existing.game_type,
            "source": existing.source,
            "ext_game_id": ext_game_id,
            "stable_hash": ext["stable_hash"],
            "source_url": champ["source_url"],
        }), 200

    game = Game(
        team_id=team_id,
        date=display_date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result="W" if team_score > opponent_score else "L",
        game_type=EXTERNAL_DRAFT_GAME_TYPE,
        sort_date=sort_date,
        source=EXTERNAL_DRAFT_SOURCE,
        schema_version=1,
        season_id=resolve_season_id(team_id, None, sort_date),
    )
    db.session.add(game)
    db.session.commit()
    log_admin_action(
        current_user, "external.promote",
        f"promoted external game {ext_game_id} ({home} vs {away}) "
        f"to draft game {game.id}",
        target_type="game", target_id=game.id,
        organization_id=tracked.team.organization_id,
    )
    return jsonify({
        "game_id": game.id,
        "already_promoted": False,
        "opponent": game.opponent,
        "date": game.date,
        "sort_date": game.sort_date,
        "game_type": game.game_type,
        "source": game.source,
        "ext_game_id": ext_game_id,
        "stable_hash": ext["stable_hash"],
        "source_url": champ["source_url"],
    }), 201
