import statistics
from collections import defaultdict

from flask import Blueprint, jsonify, render_template, request, redirect, url_for, session
from flask_login import current_user, login_required
from sqlalchemy import desc, func

from core.models import Game, PlayerStat, db
from web.decorators import team_access_required
from core.utils import (
    FT_ATTEMPT_WEIGHT,
    THREE_POINT_WEIGHT,
    calculate_ortg,
    calculate_possessions,
    calculate_ppp,
    parse_minutes,
)

analytics_bp = Blueprint("analytics", __name__)

# Constants
MIN_FGA_PER_GAME = 4.0
MIN_3PA_PER_GAME = 1.0
MIN_FTA_PER_GAME = 1.0
VALID_GAME_TYPES = {"ALL", "Season", "Friendly", "Playoff"}


@analytics_bp.route("/analytics")
@login_required
@team_access_required
def dashboard():
    """Analytics dashboard page"""
    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    players_q = (
        db.session.query(PlayerStat.player_name)
        .join(Game, PlayerStat.game_id == Game.id)
        .filter(Game.team_id == session['current_team_id'])
    )
    if season_id != "ALL":
        players_q = players_q.filter(Game.season_id == int(season_id))
    players = players_q.distinct().order_by(PlayerStat.player_name).all()
    player_names = [p[0] for p in players]
    return render_template("analytics.html", players=player_names)


CHAMPIONSHIP_SOURCES = ("internal", "playbasket", "fip")

SOURCE_PROVIDERS = {"playbasket": "playbasket_html", "fip": "fip_api"}
SOURCE_LABELS = {"internal": "Internal", "playbasket": "Playbasket",
                 "fip": "FIP"}
SOURCE_ORIGINS = {"playbasket_html": "playbasket.it",
                  "fip_api": "backend.fip.it"}


def _load_playbasket_snapshot():
    """Bundled Playbasket scrape: DR4 Lombardia 2025/26, Girone M."""
    import json
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "data" / "playbasket_dr4_2025_26.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"meta": {}, "standings": [], "games": []}


def _load_external_from_store(provider: str = "playbasket_html",
                            ext_id: int | None = None):
    """Sidecar snapshot for one external provider (``playbasket_html``/``fip_api``).

    Returns (snapshot, championships) where championships lists all
    available snapshots of that provider for the selector. Falls back to
    (None, []) when the store is empty.
    """
    from core import external_store as store
    import sqlite3
    try:
        conn = store.connect()
    except (OSError, sqlite3.Error):
        return None, []
    try:
        champs = [c for c in store.list_championships(conn)
                  if c["provider"] == provider]
        if not champs:
            return None, []
        # Default to the most relevant championship: one with games wins
        # over an empty just-tracked season, then most recently synced.
        # A retired empty entry must never shadow live data, but neither
        # should an empty new season hide last season's games.
        # ?ext=<id> still selects explicitly.
        def _has_games(champ_id):
            try:
                row = conn.execute(
                    "SELECT 1 FROM ext_games WHERE championship_id=? LIMIT 1",
                    (champ_id,),
                ).fetchone()
                return 1 if row else 0
            except sqlite3.Error:
                return 0

        def _rank(c):
            return (_has_games(c["id"]), c.get("last_checked") or "", c["id"])

        champs.sort(key=_rank, reverse=True)
        if ext_id is not None:
            # An explicit id is owned by exactly one provider: never fall
            # back to another provider's default snapshot.
            chosen = next((c for c in champs if c["id"] == ext_id), None)
            if chosen is None:
                return None, champs
        else:
            chosen = champs[0]
        games = store.list_games(conn, chosen["id"])
        standings = [{"pos": r["position"], "team": r["team"],
                      "pts": r["points"], "g": r["played"], "w": r["won"],
                      "l": r["lost"], "pf": r["scored"], "ps": r["conceded"]}
                     for r in store.get_standings(conn, chosen["id"])]
        origin = SOURCE_ORIGINS.get(provider, "")
        snapshot = {
            "meta": {
                "competition": chosen["display_name"] or "External championship",
                "girone": chosen["codice_girone"],
                "season": chosen["season_label"],
                "source": origin,
                "source_url": chosen["source_url"],
                "scraped_at": chosen["last_checked"] or "unknown",
                "note": "Live sidecar cache, refreshed by the daily sync.",
            },
            "standings": standings,
            "games": [{"turno": g["round_label"], "data": g["game_date"],
                       "casa": g["home"], "ospite": g["away"],
                       "pc": g["home_score"] if g["home_score"] is not None else "-",
                       "po": g["away_score"] if g["away_score"] is not None else "-",
                       "ext_id": g["id"]}
                      for g in games],
        }
        return snapshot, champs
    finally:
        conn.close()


def _load_playbasket_from_store(ext_id: int | None = None):
    """Playbasket snapshot from the SQLite sidecar, if populated.

    Kept as a thin wrapper (callers/tests import this name).
    """
    return _load_external_from_store("playbasket_html", ext_id)


@analytics_bp.route("/analytics/championship")
@login_required
@team_access_required
def championship():
    """Championship subpage with selectable info source.

    - ``internal``: standings/record computed from this team's DB games.
    - ``playbasket``: Playbasket sidecar (bundled DR4 Lombardia 2025/26
      snapshot as fallback when nothing synced yet).
    - ``fip``: FIP API sidecar (national + regional with digital coverage).
    """
    from core.services.season_service import resolve_request_season_id
    source = (request.args.get("source") or "internal").strip().lower()
    if source not in CHAMPIONSHIP_SOURCES:
        source = "internal"
    team_id = session.get("current_team_id")
    season_id = resolve_request_season_id(team_id)

    internal = None
    if source == "internal":
        q = Game.query.filter(
            Game.team_id == team_id,
            Game.game_type != "Draft",
        ).order_by(Game.sort_date)
        if season_id != "ALL":
            q = q.filter(Game.season_id == int(season_id))
        games = q.all()
        wins = sum(1 for g in games if g.result == "W")
        opp_table = {}
        for g in games:
            row = opp_table.setdefault(g.opponent, {"g": 0, "w": 0, "l": 0,
                                                    "pf": 0, "ps": 0})
            row["g"] += 1
            row["w" if g.result == "W" else "l"] += 1
            row["pf"] += g.team_score or 0
            row["ps"] += g.opponent_score or 0
        internal = {
            "games": games,
            "wins": wins,
            "losses": len(games) - wins,
            "opponents": sorted(opp_table.items()),
            "season_id": season_id,
        }

    snapshot = None
    ext_championships: list = []
    ext_id = request.args.get("ext", type=int)
    if source in ("playbasket", "fip"):
        snapshot, ext_championships = _load_external_from_store(
            SOURCE_PROVIDERS[source], ext_id)
        if snapshot is None and source == "playbasket":
            snapshot = _load_playbasket_snapshot()
    team_filter = (request.args.get("team") or "").strip()
    if snapshot and team_filter:
        tl = team_filter.lower()
        snapshot = dict(snapshot)
        snapshot["games"] = [g for g in snapshot.get("games", [])
                             if tl in (g.get("casa") or "").lower()
                             or tl in (g.get("ospite") or "").lower()]
        snapshot["standings"] = [r for r in snapshot.get("standings", [])
                                 if tl in (r.get("team") or "").lower()]
    try:
        can_promote = bool(
            current_user.is_authenticated
            and (current_user.is_gm or current_user.is_coach)
            and not getattr(current_user, "is_auditor", False)
        )
    except Exception:
        can_promote = False
    if snapshot and snapshot.get("games"):
        try:
            promoted = {
                (g.opponent, g.sort_date)
                for g in Game.query.filter_by(
                    team_id=team_id, source="EXTERNAL").all()
            }
            from web.routes.advanced_analytics_api import (
                _external_draft_dates,
            )
            season_label = (snapshot.get("meta") or {}).get("season", "")
            for row in snapshot["games"]:
                home = (row.get("casa") or "").strip()
                away = (row.get("ospite") or "").strip()
                if home and away:
                    opp = f"{home} vs {away}"[:100]
                else:
                    opp = (home or away or "")[:100]
                try:
                    _, sort_date = _external_draft_dates(
                        row.get("data"), season_label)
                except Exception:
                    sort_date = ""
                row["already_promoted"] = bool(
                    opp and (opp, sort_date) in promoted)
        except Exception:
            for row in snapshot["games"]:
                row.setdefault("already_promoted", False)
    return render_template(
        "analytics_championship.html",
        source=source,
        sources=CHAMPIONSHIP_SOURCES,
        source_labels=SOURCE_LABELS,
        internal=internal,
        snapshot=snapshot,
        ext_championships=ext_championships,
        ext_id=ext_id,
        team_filter=team_filter,
        season_id=season_id,
        can_promote=can_promote,
    )


@analytics_bp.route("/analytics/championship/sync-health")
@login_required
@team_access_required
def championship_sync_health():
    """Per-championship sync health + diffs (P2 deeper sync).

    Combines sidecar health (freshness, error budget), a standings diff
    (bundled snapshot vs live sidecar), an internal-vs-external score
    cross-check, and a roster cross-check (roster vs box-score names).
    Read-only; auditors may view.
    """
    from core import external_store as store
    from core.models import Player
    from core.sync_diff import (
        cross_check_game_scores,
        diff_games,
        diff_standings,
        roster_cross_check,
        sync_health_snapshot,
    )

    team_id = session.get("current_team_id")
    ext_id = request.args.get("ext", type=int)
    health = sync_health_snapshot(ext_id)

    snapshot, _champs = _load_playbasket_from_store(ext_id)
    if snapshot is None:
        # ext_id may point at a FIP championship: try that provider too.
        snapshot, _champs = _load_external_from_store("fip_api", ext_id)
    if snapshot is None:
        snapshot = _load_playbasket_snapshot()
    # The bundled baseline is Playbasket DR4. Comparing it against a FIP
    # snapshot would describe two different competitions, so only use it
    # for a Playbasket snapshot (or when nothing else is available).
    is_playbasket_snapshot = bool(
        snapshot and (snapshot.get("meta") or {}).get("source")
        == "playbasket.it"
    )
    if is_playbasket_snapshot:
        bundled = _load_playbasket_snapshot()
        standings_diff = diff_standings(
            bundled.get("standings", []),
            (snapshot or {}).get("standings", []))
        games_diff = diff_games(
            bundled.get("games", []), (snapshot or {}).get("games", []))
        baseline_note = None
    else:
        standings_diff, games_diff = [], []
        baseline_note = (
            "No comparable baseline: the bundled snapshot is Playbasket "
            "DR4, not a FIP competition."
        )

    internal_games = Game.query.filter(
        Game.team_id == team_id, Game.game_type != "Draft").all()
    team_name = ""
    try:
        from core.models import Team
        team = Team.query.get(team_id)
        team_name = team.name if team else ""
    except Exception:
        team_name = ""
    score_check = cross_check_game_scores(
        team_name,
        [{"date": g.sort_date or g.date, "opponent": g.opponent,
          "team_score": g.team_score,
          "opponent_score": g.opponent_score} for g in internal_games],
        (snapshot or {}).get("games", []))

    roster_names = [p.name for p in Player.query.filter_by(
        team_id=team_id, active=True).all()]
    stat_names = [row[0] for row in db.session.query(
        PlayerStat.player_name).join(
        Game, PlayerStat.game_id == Game.id).filter(
        Game.team_id == team_id).distinct().all()]
    roster_check = roster_cross_check(roster_names, stat_names)

    try:
        conn = store.connect()
        try:
            new_since = store.new_since(
                conn, ext_id, "") if ext_id else []
        finally:
            conn.close()
    except Exception:
        new_since = []
    return jsonify({
        "health": health,
        "standings_diff": standings_diff,
        "games_diff": games_diff,
        "baseline_note": baseline_note,
        "score_mismatches": score_check,
        "roster_check": roster_check,
        "ext_id": ext_id,
    }), 200


@analytics_bp.route("/api/analytics/team_overview")
@login_required
@team_access_required
def get_team_overview():
    """API for Team Overview with Weighted Top Performers"""
    # Validate inputs
    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    try:
        limit_trend = int(request.args.get("limit_trend", 0))
        if limit_trend < 0:
            limit_trend = 0
    except ValueError:
        limit_trend = 0

    top_stat = request.args.get("top_stat", "efficiency")

    try:
        top_limit = int(request.args.get("top_limit", 3))
        if top_limit < 0:
            top_limit = 3
    except ValueError:
        top_limit = 3

    # Build game query
    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    query = Game.query.filter(Game.team_id == session['current_team_id']).order_by(Game.sort_date.asc())
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    if season_id != "ALL":
        query = query.filter(Game.season_id == int(season_id))

    games = query.all()
    trend_games = games[-limit_trend:] if limit_trend > 0 else games
    wins = sum(1 for g in games if g.result == "W")
    total = len(games)
    ppg = round(sum(g.team_score for g in games) / total, 1) if total > 0 else 0

    # Get top performers
    games_for_top = games[-top_limit:] if top_limit > 0 else games
    game_ids = [g.id for g in games_for_top]
    num_games = len(game_ids) if game_ids else 1

    if not game_ids:
        return jsonify(
            {
                "trend": {"labels": [], "team_score": [], "opp_score": []},
                "metrics": {"win_pct": 0, "ppg": 0},
                "top_chart": {"labels": [], "data": [], "label": ""},
            }
        )

    # Handle Percentage Stats
    if top_stat in ["fg_pct", "3p_pct", "ft_pct", "ts_pct", "efg_pct"]:
        if top_stat == "fg_pct":
            numerator = func.sum(PlayerStat.fgm) * 100
            denominator = func.sum(PlayerStat.fga)
            threshold = MIN_FGA_PER_GAME * num_games
        elif top_stat == "3p_pct":
            numerator = func.sum(PlayerStat.tpm) * 100
            denominator = func.sum(PlayerStat.tpa)
            threshold = MIN_3PA_PER_GAME * num_games
        elif top_stat == "ft_pct":
            numerator = func.sum(PlayerStat.ftm) * 100
            denominator = func.sum(PlayerStat.fta)
            threshold = MIN_FTA_PER_GAME * num_games
        elif top_stat == "ts_pct":
            numerator = func.sum(PlayerStat.points) * 100
            denominator = 2 * (
                func.sum(PlayerStat.fga)
                + (FT_ATTEMPT_WEIGHT * func.sum(PlayerStat.fta))
            )
            threshold = MIN_FGA_PER_GAME * num_games
        elif top_stat == "efg_pct":
            numerator = (
                func.sum(PlayerStat.fgm) + THREE_POINT_WEIGHT * func.sum(PlayerStat.tpm)
            ) * 100
            denominator = func.sum(PlayerStat.fga)
            threshold = MIN_FGA_PER_GAME * num_games

        results = (
            db.session.query(
                PlayerStat.player_name,
                (numerator / func.nullif(denominator, 0)).label("agg_pct"),
                denominator.label("attempts"),
            )
            .filter(PlayerStat.game_id.in_(game_ids))
            .group_by(PlayerStat.player_name)
            .having(denominator >= threshold)
            .order_by(desc("agg_pct"))
            .limit(5)
            .all()
        )

        top_labels = [r[0] for r in results]
        top_values = [round(r[1] or 0, 1) for r in results]

    else:
        # Handle Counting Stats
        if top_stat == "efficiency":
            stat_expr = (
                PlayerStat.points
                + PlayerStat.reb
                + PlayerStat.ast
                + PlayerStat.stl
                + PlayerStat.blk
            ) - (
                (PlayerStat.fga - PlayerStat.fgm)
                + (PlayerStat.fta - PlayerStat.ftm)
                + PlayerStat.tov
            )
        elif top_stat == "points":
            stat_expr = PlayerStat.points
        elif top_stat == "rebounds":
            stat_expr = PlayerStat.reb
        elif top_stat == "assists":
            stat_expr = PlayerStat.ast
        elif top_stat == "steals":
            stat_expr = PlayerStat.stl
        elif top_stat == "blocks":
            stat_expr = PlayerStat.blk
        elif top_stat == "turnovers":
            stat_expr = PlayerStat.tov
        else:
            stat_expr = PlayerStat.points

        results = (
            db.session.query(
                PlayerStat.player_name, func.avg(stat_expr).label("avg_val")
            )
            .filter(PlayerStat.game_id.in_(game_ids))
            .filter(PlayerStat.minutes != "00:00")
            .filter(PlayerStat.minutes != "0")
            .group_by(PlayerStat.player_name)
            .order_by(desc(func.avg(stat_expr)))
            .limit(5)
            .all()
        )

        top_labels = [r[0] for r in results]
        top_values = [round(r[1] or 0, 1) for r in results]

    return jsonify(
        {
            "trend": {
                "labels": [g.date for g in trend_games],
                "team_score": [g.team_score for g in trend_games],
                "opp_score": [g.opponent_score for g in trend_games],
            },
            "metrics": {
                "win_pct": round(wins / total * 100, 1) if total > 0 else 0,
                "ppg": ppg,
            },
            "top_chart": {
                "labels": top_labels,
                "data": top_values,
                "label": f"Top {top_stat.replace('_', ' ').upper()}",
            },
        }
    )


@analytics_bp.route("/api/analytics/multi_compare")
@login_required
@team_access_required
def multi_compare():
    """API for Multi-Player Comparison"""
    selected_players = request.args.getlist("players")
    selected_stats = request.args.getlist("stats")
    include_ma = request.args.get("ma") == "true"

    game_type = request.args.get("game_type", "ALL")
    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    if not selected_players:
        return jsonify({"error": "No players", "datasets": []})

    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    query = Game.query.filter(Game.team_id == session['current_team_id']).order_by(Game.sort_date.asc())
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    if season_id != "ALL":
        query = query.filter(Game.season_id == int(season_id))
    filtered_games = query.all()
    all_dates = [g.date for g in filtered_games]

    datasets = []

    for player in selected_players:
        stat_query = (
            db.session.query(PlayerStat, Game)
            .join(Game)
            .filter(PlayerStat.player_name == player)
            .filter(PlayerStat.minutes != "00:00")
            .filter(Game.team_id == session['current_team_id'])
            .order_by(Game.sort_date.asc())
        )

        if game_type == "Season":
            stat_query = stat_query.filter(Game.game_type == "Season")
        elif game_type == "Friendly":
            stat_query = stat_query.filter(Game.game_type == "Friendly")
        elif game_type == "Playoff":
            stat_query = stat_query.filter(Game.game_type == "Playoff")
        if season_id != "ALL":
            stat_query = stat_query.filter(Game.season_id == int(season_id))

        stats = stat_query.all()
        stat_map = {s[1].date: s[0] for s in stats}

        for metric in selected_stats:
            values = []
            valid_values = []

            for date in all_dates:
                p_stat = stat_map.get(date)

                if not p_stat:
                    values.append(None)
                    continue

                val = 0

                # Basic stats
                if metric == "points":
                    val = p_stat.points
                elif metric == "rebounds":
                    val = p_stat.reb
                elif metric == "assists":
                    val = p_stat.ast
                elif metric == "steals":
                    val = p_stat.stl
                elif metric == "blocks":
                    val = p_stat.blk
                elif metric == "turnovers":
                    val = p_stat.tov
                elif metric == "fouls":
                    val = p_stat.pf
                elif metric == "fg_pct":
                    val = p_stat.fg_percent or 0.0
                elif metric == "3p_pct":
                    val = p_stat.tp_percent or 0.0
                elif metric == "ft_pct":
                    val = p_stat.ft_percent or 0.0

                # Advanced stats
                elif metric == "efficiency":
                    val = (
                        p_stat.points
                        + p_stat.reb
                        + p_stat.ast
                        + p_stat.stl
                        + p_stat.blk
                    ) - (
                        (p_stat.fga - p_stat.fgm)
                        + (p_stat.fta - p_stat.ftm)
                        + p_stat.tov
                    )
                elif metric == "ortg":
                    poss = calculate_possessions(
                        p_stat.fga, p_stat.fta, p_stat.oreb, p_stat.tov
                    )
                    val = calculate_ortg(p_stat.points, poss)
                elif metric == "ppp":
                    poss = calculate_possessions(
                        p_stat.fga, p_stat.fta, p_stat.oreb, p_stat.tov
                    )
                    val = calculate_ppp(p_stat.points, poss)
                elif metric == "ts_pct":
                    denom = 2 * (p_stat.fga + (FT_ATTEMPT_WEIGHT * p_stat.fta))
                    val = (p_stat.points * 100) / denom if denom > 0 else 0
                elif metric == "efg_pct":
                    val = (
                        (
                            (p_stat.fgm + THREE_POINT_WEIGHT * p_stat.tpm)
                            / p_stat.fga
                            * 100
                        )
                        if p_stat.fga > 0
                        else 0
                    )
                elif metric == "ast_tov":
                    val = p_stat.ast / p_stat.tov if p_stat.tov > 0 else p_stat.ast
                elif metric == "minutes":
                    val = parse_minutes(p_stat.minutes)
                elif metric == "poss_per_40":
                    poss = calculate_possessions(
                        p_stat.fga, p_stat.fta, p_stat.oreb, p_stat.tov
                    )
                    val = (
                        (poss / (parse_minutes(p_stat.minutes) / 40))
                        if parse_minutes(p_stat.minutes) > 0
                        else 0
                    )

                # Rebounding
                elif metric == "oreb":
                    val = p_stat.oreb
                elif metric == "dreb":
                    val = p_stat.dreb
                elif metric == "oreb_pct":
                    val = (p_stat.oreb / p_stat.reb * 100) if p_stat.reb > 0 else 0

                # Shooting breakdown
                elif metric == "2pt_pct":
                    two_pt_att = p_stat.fga - p_stat.tpa
                    two_pt_made = p_stat.fgm - p_stat.tpm
                    val = (two_pt_made / two_pt_att * 100) if two_pt_att > 0 else 0
                elif metric == "fta_pct":
                    val = (p_stat.fta / p_stat.fga * 100) if p_stat.fga > 0 else 0

                values.append(val)
                valid_values.append(val)

            datasets.append(
                {
                    "label": f"{player} ({metric.upper()})",
                    "data": values,
                    "tension": 0.2,
                    "fill": False,
                    "spanGaps": True,
                }
            )

            # Moving average
            if include_ma and len(valid_values) > 0:
                full_ma_values = []
                valid_mas = []
                window_size = 3

                for i in range(len(valid_values)):
                    if i < window_size - 1:
                        valid_mas.append(None)
                    else:
                        window = valid_values[i - (window_size - 1) : i + 1]
                        valid_mas.append(sum(window) / window_size)

                v_idx = 0
                for v in values:
                    if v is None:
                        full_ma_values.append(None)
                    else:
                        full_ma_values.append(valid_mas[v_idx])
                        v_idx += 1

                datasets.append(
                    {
                        "label": f"{player} (3-Game MA)",
                        "data": full_ma_values,
                        "borderDash": [5, 5],
                        "pointRadius": 0,
                        "spanGaps": True,
                    }
                )

    return jsonify({"labels": all_dates, "datasets": datasets})


@analytics_bp.route("/api/analytics/player_progression")
@login_required
@team_access_required
def player_progression():
    """API for individual player progression charts"""
    player_name = request.args.get("player")
    game_type = request.args.get("game_type", "ALL")

    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    if not player_name:
        return jsonify({"error": "No player specified"})

    # Get games
    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    query = Game.query.filter(Game.team_id == session['current_team_id']).order_by(Game.sort_date.asc())
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    if season_id != "ALL":
        query = query.filter(Game.season_id == int(season_id))

    games = query.all()
    game_ids = [g.id for g in games]

    # Get player stats
    stats = (
        db.session.query(PlayerStat, Game)
        .join(Game)
        .filter(PlayerStat.player_name == player_name)
        .filter(PlayerStat.game_id.in_(game_ids))
        .filter(PlayerStat.minutes != "00:00")
        .filter(Game.team_id == session['current_team_id'])
        .order_by(Game.sort_date.asc())
        .all()
    )

    if not stats:
        return jsonify({"error": "No data"})

    # Calculate progression data
    dates = []
    ppg_data = []
    ortg_data = []
    ts_pct_data = []
    fg_pct_data = []

    ppg_values = []

    for stat, game in stats:
        dates.append(game.date)
        ppg_values.append(stat.points)
        ppg_data.append(stat.points)

        poss = calculate_possessions(stat.fga, stat.fta, stat.oreb, stat.tov)
        ortg_data.append(calculate_ortg(stat.points, poss))

        denom_ts = 2 * (stat.fga + FT_ATTEMPT_WEIGHT * stat.fta)
        ts_pct_data.append((stat.points / denom_ts * 100) if denom_ts > 0 else 0)

        fg_pct_data.append(stat.fg_percent or 0.0)

    # Calculate season averages
    season_avg_ppg = statistics.mean(ppg_values) if ppg_values else 0

    return jsonify(
        {
            "dates": dates,
            "ppg": ppg_data,
            "ortg": ortg_data,
            "ts_pct": ts_pct_data,
            "fg_pct": fg_pct_data,
            "season_avg_ppg": round(season_avg_ppg, 1),
        }
    )


@analytics_bp.route("/api/analytics/consistency_leaderboard")
@login_required
@team_access_required
def consistency_leaderboard():
    """API for consistency rankings"""
    game_type = request.args.get("game_type", "ALL")

    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    # Get games
    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    query = Game.query.filter(Game.team_id == session['current_team_id']).order_by(Game.sort_date.desc())
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    if season_id != "ALL":
        query = query.filter(Game.season_id == int(season_id))

    games = query.all()
    game_ids = [g.id for g in games]

    if not game_ids:
        return jsonify({"consistent": [], "volatile": []})

    # Get all players
    players = (
        db.session.query(PlayerStat.player_name)
        .filter(PlayerStat.game_id.in_(game_ids))
        .distinct()
        .all()
    )

    consistency_data = []

    for (player_name,) in players:
        stats = (
            PlayerStat.query.filter(PlayerStat.player_name == player_name)
            .filter(PlayerStat.game_id.in_(game_ids))
            .filter(PlayerStat.minutes != "00:00")
            .all()
        )

        if len(stats) < 3:  # Need minimum games for consistency
            continue

        ppg_values = [s.points for s in stats]

        if ppg_values:
            std_dev = statistics.stdev(ppg_values) if len(ppg_values) > 1 else 0
            mean_ppg = statistics.mean(ppg_values)
            cv = (std_dev / mean_ppg) if mean_ppg > 0 else 0

            consistency_data.append(
                {
                    "player": player_name,
                    "cv": round(cv, 3),
                    "ppg": round(mean_ppg, 1),
                    "games": len(stats),
                }
            )

    # Sort
    consistency_data.sort(key=lambda x: x["cv"])

    consistent = consistency_data[:5]
    volatile = sorted(consistency_data, key=lambda x: x["cv"], reverse=True)[:5]

    return jsonify({"consistent": consistent, "volatile": volatile})


@analytics_bp.route("/api/analytics/shooting_breakdown")
@login_required
@team_access_required
def shooting_breakdown():
    """API for team shooting breakdown per game"""
    game_id = request.args.get("game_id", type=int)

    if not game_id:
        return jsonify({"error": "No game specified"})

    game = Game.query.filter_by(id=game_id, team_id=session['current_team_id']).first()
    if not game:
        return jsonify({"error": "Game not found"}), 404

    stats = PlayerStat.query.filter_by(game_id=game_id).all()

    if not stats:
        return jsonify({"error": "No data"})

    # Aggregate team shooting
    total_fgm = sum(s.fgm for s in stats)
    total_fga = sum(s.fga for s in stats)
    total_tpm = sum(s.tpm for s in stats)
    total_tpa = sum(s.tpa for s in stats)
    total_ftm = sum(s.ftm for s in stats)
    total_fta = sum(s.fta for s in stats)
    total_pts = sum(s.points for s in stats)

    # Calculate percentages
    fg_pct = (total_fgm / total_fga * 100) if total_fga > 0 else 0
    tp_pct = (total_tpm / total_tpa * 100) if total_tpa > 0 else 0
    ft_pct = (total_ftm / total_fta * 100) if total_fta > 0 else 0

    # 2PT breakdown
    two_pt_att = total_fga - total_tpa
    two_pt_made = total_fgm - total_tpm
    two_pt_pct = (two_pt_made / two_pt_att * 100) if two_pt_att > 0 else 0

    # TS%
    denom_ts = 2 * (total_fga + FT_ATTEMPT_WEIGHT * total_fta)
    ts_pct = (total_pts / denom_ts * 100) if denom_ts > 0 else 0

    # eFG%
    efg_pct = (
        ((total_fgm + THREE_POINT_WEIGHT * total_tpm) / total_fga * 100)
        if total_fga > 0
        else 0
    )

    return jsonify(
        {
            "fg": {"made": total_fgm, "att": total_fga, "pct": round(fg_pct, 1)},
            "two_pt": {
                "made": two_pt_made,
                "att": two_pt_att,
                "pct": round(two_pt_pct, 1),
            },
            "three_pt": {"made": total_tpm, "att": total_tpa, "pct": round(tp_pct, 1)},
            "ft": {"made": total_ftm, "att": total_fta, "pct": round(ft_pct, 1)},
            "ts_pct": round(ts_pct, 1),
            "efg_pct": round(efg_pct, 1),
        }
    )


@analytics_bp.route("/api/analytics/role_analysis")
@login_required
@team_access_required
def role_analysis():
    """API for role-based player classification"""
    game_type = request.args.get("game_type", "ALL")

    if game_type not in VALID_GAME_TYPES:
        game_type = "ALL"

    # Get games
    from core.services.season_service import resolve_request_season_id
    season_id = resolve_request_season_id(session.get('current_team_id'))
    query = Game.query.filter(Game.team_id == session['current_team_id']).order_by(Game.sort_date.desc())
    if game_type == "Season":
        query = query.filter(Game.game_type == "Season")
    elif game_type == "Friendly":
        query = query.filter(Game.game_type == "Friendly")
    elif game_type == "Playoff":
        query = query.filter(Game.game_type == "Playoff")
    if season_id != "ALL":
        query = query.filter(Game.season_id == int(season_id))

    games = query.all()
    game_ids = [g.id for g in games]

    if not game_ids:
        return jsonify({"players": []})

    # Get all players
    players = (
        db.session.query(PlayerStat.player_name)
        .filter(PlayerStat.game_id.in_(game_ids))
        .distinct()
        .all()
    )

    player_roles = []

    for (player_name,) in players:
        stats = (
            PlayerStat.query.filter(PlayerStat.player_name == player_name)
            .filter(PlayerStat.game_id.in_(game_ids))
            .filter(PlayerStat.minutes != "00:00")
            .all()
        )

        if not stats:
            continue

        # Calculate averages
        total_poss = sum(
            calculate_possessions(s.fga, s.fta, s.oreb, s.tov) for s in stats
        )
        total_pts = sum(s.points for s in stats)
        avg_poss = total_poss / len(stats)

        ortg = calculate_ortg(total_pts, total_poss)

        # Classify role
        if avg_poss > 6 and ortg > 150:
            role = "Primary Scorer"
        elif avg_poss <= 6 and ortg > 150:
            role = "Efficient Role"
        elif avg_poss > 6 and ortg <= 150:
            role = "Volume Scorer"
        else:
            role = "Reserve"

        player_roles.append(
            {
                "player": player_name,
                "usg": round(avg_poss, 1),
                "ortg": round(ortg, 0),
                "role": role,
                "ppg": round(total_pts / len(stats), 1),
            }
        )

    return jsonify({"players": player_roles})


# --- Redirects for Legacy PDF Routes ---


@analytics_bp.route("/games/<int:game_id>/summary.pdf")
@login_required
@team_access_required
def game_summary_pdf(game_id):
    """Redirect to new reports blueprint"""
    return redirect(url_for("reports.game_summary_pdf", game_id=game_id), code=301)


@analytics_bp.route("/team/report.pdf")
@login_required
@team_access_required
def team_report_pdf():
    """Redirect to new reports blueprint"""
    return redirect(url_for("reports.team_report_pdf", **request.args), code=301)


@analytics_bp.route("/player/<player_name>/report.pdf")
@login_required
@team_access_required
def player_report_pdf(player_name):
    """Redirect to new reports blueprint"""
    return redirect(
        url_for("reports.player_report_pdf", player_name=player_name, **request.args),
        code=301,
    )


@analytics_bp.route("/analytics/reports/download-all")
@login_required
@team_access_required
def download_all_reports():
    """Legacy redirect to the reports blueprint."""
    return redirect(url_for("reports.download_all_reports", **request.args), code=301)
