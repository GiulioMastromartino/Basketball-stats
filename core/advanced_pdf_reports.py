"""
Advanced PDF Report Generator
Generates comprehensive PDF reports with visualizations including:
- Visual Game Report (Score Worm, Quarterly Flow, Four Factors)
- Lineup Analysis Report
- Player Scouting Card
- Season Trend Report
- Clutch Time Report
"""

import ast
import io
import json
import math
import base64
from datetime import datetime
from collections import defaultdict
from statistics import mean, stdev
from typing import Dict, List, Any, Optional

from flask import render_template
from weasyprint import HTML
from sqlalchemy import func

from core.models import (
    db,
    Game,
    PlayerStat,
    ShotEvent,
    GameEvent,
    Play,
    LineupSegment,
    Possession,
)
from core.advanced_analytics import (
    AdvancedPlayerStats,
    ClutchPerformance,
    LineupAnalytics,
    AnalyticsEngine,
    ShotChartAnalytics,
    classify_shot_zone,
    get_expected_value,
)
from core.utils import safe_percentage, parse_minutes, calculate_possessions
from core.nl_queries import is_played_minutes
from core.charts import generate_shot_chart, generate_team_shot_chart
from core.pdf_render import render_pdf


def _finite_points(value):
    """Return int(value) for finite numbers / digit strings, else None."""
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
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except (ValueError, OverflowError):
            return None
    return None


def _parse_event_detail(detail) -> Dict:
    """Parse GameEvent.detail into a dict.

    Accepts already-parsed dicts, JSON strings (object or numeric), Python
    literal dict/numeric strings (saved imports), and plain finite integers.
    Anything else (including NaN/Infinity) yields an empty dict so report
    builders never crash on odd details.
    """
    if isinstance(detail, dict):
        return detail
    if isinstance(detail, bool):
        return {}
    if isinstance(detail, (int, float)):
        points = _finite_points(detail)
        return {"points": points} if points is not None else {}
    if not isinstance(detail, str):
        return {}
    text = detail.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError, TypeError):
            return {}
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, bool):
        return {}
    if isinstance(parsed, (int, float, str)):
        points = _finite_points(parsed)
        return {"points": points} if points is not None else {}
    return {}


def _parse_ft_makes(detail):
    """FT makes from explicit dict ``ftm`` or legacy bare numeric detail.

    Returns None when the detail carries neither, so callers can fall back
    to ``shot_attempt``.
    """
    parsed = _parse_event_detail(detail)
    if "ftm" in parsed:
        makes = _finite_points(parsed.get("ftm"))
        return None if makes is None else max(0, makes)
    from core.game_recap import _parse_legacy_detail_number

    legacy = _parse_legacy_detail_number(detail)
    if legacy is None:
        return None
    return max(0, legacy)


def _event_team_points(event) -> int:
    """Points scored by our team on a single GameEvent."""
    if event.event_type in ("SHOT_2PT", "SHOT_3PT") and event.shot_attempt == "made":
        return 3 if event.event_type == "SHOT_3PT" else 2
    if event.event_type == "FT_MADE":
        return 1
    if event.event_type == "FT":
        makes = _parse_ft_makes(event.detail)
        if makes is not None:
            return makes
        return 1 if event.shot_attempt == "made" else 0
    return 0


def _opponent_event_points(event) -> int:
    """Points scored by the opponent on a single OPP_SCORE event."""
    if event.event_type != "OPP_SCORE":
        return 0
    detail = _parse_event_detail(event.detail)
    if not detail:
        return 0

    result = detail.get("result")
    if isinstance(result, str) and result.lower() in ("miss", "missed"):
        return 0

    def _as_int(value) -> int:
        points = _finite_points(value)
        return points if points is not None else 0

    shot_type = str(detail.get("shot_type") or "").lower()
    if "points" in detail:
        points = _as_int(detail.get("points"))
        if points > 0:
            return points
    elif "ftm" in detail:
        return max(0, _as_int(detail.get("ftm")))

    # Missing/zero points on a non-missed shot: derive from the shot type.
    if shot_type == "3pt":
        return 3
    if shot_type == "ft":
        return max(0, _as_int(detail.get("ftm"))) if "ftm" in detail else 1
    if shot_type == "2pt":
        return 2
    return _as_int(detail.get("points")) if "points" in detail else 0


def _apply_event_scoring(event, team_score: int, opp_score: int) -> tuple:
    """Apply one event's scoring to running scores.

    Returns ``(team_score, opp_score, team_points, opp_points)``. Team points
    come from SHOT/FT events, plus any team points encoded only as a
    ``score_margin`` jump on an OPP_SCORE event (split-format logs where team
    field goals are not logged as separate events), mirroring
    ``report_service._build_time_progression``.
    """
    starting_team_score = team_score
    team_points = _event_team_points(event)
    if team_points:
        team_score += team_points

    opp_points = 0
    if event.event_type == "OPP_SCORE":
        opp_points = _opponent_event_points(event)
        score_margin = getattr(event, "score_margin", None)
        if score_margin is not None:
            target_team_score = opp_score + opp_points + score_margin
            inferred_team_points = target_team_score - team_score
            if inferred_team_points > 0:
                team_score += inferred_team_points
            elif target_team_score != team_score:
                # Downward margin correction with no inferred score.
                team_score = max(0, target_team_score)
        opp_score += opp_points

    # Actual team change for the event, including negative downward
    # corrections (quarterly flow accumulates this delta per quarter).
    team_points = team_score - starting_team_score
    return team_score, opp_score, team_points, opp_points


class AdvancedPDFReports:
    """Advanced PDF report generation with visualizations."""

    @staticmethod
    def _filter_games_by_type(query, game_type: str):
        if game_type == "Season":
            return query.filter(Game.game_type == "Season")
        if game_type == "Friendly":
            return query.filter(Game.game_type == "Friendly")
        if game_type == "Playoff":
            return query.filter(Game.game_type == "Playoff")
        return query

    @staticmethod
    def generate_visual_game_report(game_id: int, team_id: Optional[int] = None) -> tuple:
        """
        Generate a visual game report with:
        - Score Worm (lead changes over game)
        - Quarterly Flow (scoring by quarter)
        - Four Factors Dashboard

        When ``team_id`` is provided the game must belong to that team.

        Returns:
            Tuple of (filename, pdf_bytes)
        """
        if team_id is None:
            game = Game.query.get_or_404(game_id)
        else:
            game = Game.query.filter_by(id=game_id, team_id=team_id).first()
            if not game:
                return None, None
        stats = PlayerStat.query.filter_by(game_id=game_id).all()

        if not stats:
            return None, None
        
        # Get game events for score worm
        events = (
            GameEvent.query.filter_by(game_id=game_id)
            .order_by(GameEvent.timestamp)
            .all()
        )

        # Build score worm data
        score_worm = AdvancedPDFReports._build_score_worm(events, game)

        # Build quarterly flow
        quarterly_flow = AdvancedPDFReports._build_quarterly_flow(events, stats, game)

        # Get four factors
        four_factors = AnalyticsEngine.get_four_factors(game_id=game_id)
        
        # Get team totals
        team_totals = {
            "points": sum(s.points for s in stats),
            "fgm": sum(s.fgm for s in stats),
            "fga": sum(s.fga for s in stats),
            "tpm": sum(s.tpm for s in stats),
            "tpa": sum(s.tpa for s in stats),
            "ftm": sum(s.ftm for s in stats),
            "fta": sum(s.fta for s in stats),
            "reb": sum(s.reb for s in stats),
            "ast": sum(s.ast for s in stats),
            "tov": sum(s.tov for s in stats),
            "stl": sum(s.stl for s in stats),
            "blk": sum(s.blk for s in stats),
        }

        # Top performers
        top_performers = sorted(stats, key=lambda s: s.points, reverse=True)[:3]

        # Shot charts + opponent shot profile
        from types import SimpleNamespace

        from core.shot_stats import (
            build_opponent_shot_profile,
            build_team_shot_profile,
        )
        opponent_shooting = build_opponent_shot_profile(events)
        team_shot_events = ShotEvent.query.filter_by(game_id=game_id).all()
        team_shooting = build_team_shot_profile(
            team_shot_events, totals=team_totals, game_events=events
        )
        shot_chart = generate_team_shot_chart([game_id], db.session)
        opponent_shot_chart = ""
        if opponent_shooting["has_located"]:
            opponent_shot_chart = generate_shot_chart(
                "Opponent",
                None,
                shots=[
                    SimpleNamespace(
                        x_loc=shot["x"],
                        y_loc=shot["y"],
                        result=shot["result"],
                        shot_type=shot["shot_type"],
                    )
                    for shot in opponent_shooting["located_shots"]
                ],
                theme="light",
            )

        html = render_template(
            "reports/visual_game_report.html",
            game=game,
            stats=stats,
            team_totals=team_totals,
            score_worm=score_worm,
            quarterly_flow=quarterly_flow,
            four_factors=four_factors,
            top_performers=top_performers,
            shot_chart=shot_chart,
            opponent_shooting=opponent_shooting,
            opponent_shot_chart=opponent_shot_chart,
            team_shooting=team_shooting,
            generated_date=datetime.now().strftime("%B %d, %Y"),
        )

        pdf_bytes = render_pdf(HTML, html)
        filename = f"visual_game_report_{game.opponent}_{game.date}.pdf"

        return filename, pdf_bytes

    @staticmethod
    def _build_score_worm(events: List, game: Game) -> Dict:
        """Build score worm data showing lead changes."""
        team_score = 0
        opp_score = 0
        score_progression = []

        for event in events:
            team_score, opp_score, _, _ = _apply_event_scoring(
                event, team_score, opp_score
            )

            score_progression.append(
                {
                    "timestamp": event.timestamp,
                    "team_score": team_score,
                    "opp_score": opp_score,
                    "margin": team_score - opp_score,
                }
            )

        # Add final score
        score_progression.append(
            {
                "timestamp": float("inf"),
                "team_score": game.team_score,
                "opp_score": game.opponent_score,
                "margin": game.team_score - game.opponent_score,
            }
        )

        return {
            "progression": score_progression,
            "final_margin": game.team_score - game.opponent_score,
        }

    @staticmethod
    def _build_quarterly_flow(events: List, stats: List, game: Game) -> Dict:
        """Build quarterly scoring breakdown."""
        quarters = {
            1: {"team": 0, "opp": 0},
            2: {"team": 0, "opp": 0},
            3: {"team": 0, "opp": 0},
            4: {"team": 0, "opp": 0},
        }

        team_score = 0
        opp_score = 0
        for event in events:
            try:
                quarter = int(event.quarter or 1)
            except (TypeError, ValueError):
                quarter = 1
            if quarter < 1:
                quarter = 1
            if quarter not in quarters:
                quarters[quarter] = {"team": 0, "opp": 0}

            team_score, opp_score, team_points, opp_points = _apply_event_scoring(
                event, team_score, opp_score
            )
            if team_points:
                quarters[quarter]["team"] += team_points
            if opp_points:
                quarters[quarter]["opp"] += opp_points

        max_quarter = max(4, max(quarters.keys()))
        for q in range(1, max_quarter + 1):
            quarters.setdefault(q, {"team": 0, "opp": 0})

        labels = [f"Q{i}" for i in range(1, 5)]
        overtime_quarters = list(range(5, max_quarter + 1))
        if len(overtime_quarters) == 1:
            labels.append("OT")
        else:
            labels.extend(f"OT{i}" for i in range(1, len(overtime_quarters) + 1))

        return {
            "quarters": quarters,
            "labels": labels,
            "team_scores": [quarters[i]["team"] for i in range(1, max_quarter + 1)],
            "opp_scores": [quarters[i]["opp"] for i in range(1, max_quarter + 1)],
        }

    @staticmethod
    def generate_lineup_report(
        game_ids: List[int] = None,
        min_possessions: int = 5,
        rank_by: str = "overall",
    ) -> tuple:
        """
        Generate lineup analysis report with:
        - Top 5 Lineups ranked by Net Rating
        - Substitution Timeline (Gantt chart)
        - Duo Compatibility Matrix

        Args:
            game_ids: Explicit game filter. Always pass the team-scoped game id
                list; ``None`` means "every game in the database" and would leak
                other teams' lineups into the report.
            min_possessions: Minimum possessions to qualify.
            rank_by: 'overall', 'offensive', or 'defensive'

        Returns:
            Tuple of (filename, pdf_bytes)
        """
        # Get lineup rankings
        rankings = LineupAnalytics.get_lineup_efficiency_rankings(
            game_ids, min_possessions, rank_by=rank_by
        )

        # Surface the metric the report is actually ranked by, so the template
        # never labels an offensive/defensive ranking as "Net Rating".
        # Defensive rankings are graded on resistance per minute (points allowed
        # per minute on court, lowest first), not on the ON/OFF differential.
        # NOTE: this mapping must be resolved BEFORE the duo/trio loops below,
        # because both loops stamp the label onto every entry they produce.
        rank_metric_key, rank_metric_label = {
            "offensive": ("offense_delta", "OFF IMP"),
            "defensive": ("on.resistance_per_minute", "RES / MIN"),
        }.get(rank_by, ("net_differential", "NET IMP"))
        # Lineup rankings sort by raw ORtg, or by resistance per minute on the
        # defensive side (see get_lineup_efficiency_rankings), so they need their
        # own label rather than the ON/OFF differential label used by the combos.
        lineup_rank_label = {
            "offensive": "Offensive Rating (ORtg)",
            "defensive": "Resistance per Minute (lower is better)",
        }.get(rank_by, "Net Rating")

        # Use ON/OFF differential so compatibility is centered around neutral (0.0).
        # require_positive stays False here because the duo matrix needs the
        # negative half of the distribution to color its cells.
        duo_impacts = LineupAnalytics.get_combination_net_differentials(
            combination_type="duo",
            game_ids=game_ids,
            min_possessions=min_possessions,
            top_n=200,
            require_positive=False,
            rank_by=rank_by,
        )
        duos = [
            {
                "player1": duo["players"][0],
                "player2": duo["players"][1],
                "segments": duo["segments"],
                "possessions": duo["on"]["possessions"],
                "minutes": duo["on"]["minutes"],
                "ortg": duo["on"]["ortg"],
                "drtg": duo["on"]["drtg"],
                "net_rating": duo["on"]["net"],
                "resistance_per_minute": duo["on"].get("resistance_per_minute"),
                "points_allowed": duo["on"].get("points_allowed", 0),
                "compatibility": duo["impact"]["net_differential"],
                "offense_delta": duo["impact"].get("offense_delta"),
            }
            for duo in duo_impacts
        ]

        for duo in duos:
            duo.update(
                AdvancedPDFReports._combination_rank_metric(
                    duo, rank_by, rank_metric_label
                )
            )

        # Get trio compatibility. Must use the same ON/OFF differential source as
        # the duos above and as /api/advanced/lineups/combinations, otherwise the
        # PDF trios disagree with the Lineups page.
        trio_impacts = LineupAnalytics.get_combination_net_differentials(
            combination_type="trio",
            game_ids=game_ids,
            min_possessions=min_possessions,
            top_n=200,
            require_positive=True,
            rank_by=rank_by,
        )
        trios = [
            {
                "players": trio["players"],
                "segments": trio["segments"],
                "possessions": trio["on"]["possessions"],
                "minutes": trio["on"]["minutes"],
                "ortg": trio["on"]["ortg"],
                "drtg": trio["on"]["drtg"],
                "net_rating": trio["on"]["net"],
                "resistance_per_minute": trio["on"].get("resistance_per_minute"),
                "points_allowed": trio["on"].get("points_allowed", 0),
                "compatibility": trio["impact"]["net_differential"],
                "offense_delta": trio["impact"].get("offense_delta"),
            }
            for trio in trio_impacts
        ]

        for trio in trios:
            trio.update(
                AdvancedPDFReports._combination_rank_metric(
                    trio, rank_by, rank_metric_label
                )
            )

        # Build duo matrix for visualization
        duo_matrix = AdvancedPDFReports._build_duo_matrix(duos)

        html = render_template(
            "reports/lineup_report.html",
            rankings=rankings[:10],
            duos=duos[:20],
            trios=trios[:10],
            duo_matrix=duo_matrix,
            rank_by=rank_by,
            rank_metric_key=rank_metric_key,
            rank_metric_label=rank_metric_label,
            lineup_rank_label=lineup_rank_label,
            generated_date=datetime.now().strftime("%B %d, %Y"),
        )

        pdf_bytes = render_pdf(HTML, html)
        filename = f"lineup_analysis_{datetime.now().strftime('%Y%m%d')}.pdf"

        return filename, pdf_bytes

    @staticmethod
    def _combination_rank_metric(
        entry: Dict, rank_by: str, rank_metric_label: str
    ) -> Dict:
        """Grade a duo/trio row on the metric the report is actually ranked by.

        The value must always match the label the report advertises, otherwise
        the PDF prints a number under the wrong metric name:

        - offensive -> the OFF/DEF impact delta ("OFF IMP")
        - defensive -> resistance per minute on court ("RES / MIN", lower is
          better, so it carries no leading sign)
        - otherwise -> the ON/OFF net differential ("NET IMP")

        Duos and trios share this helper so the two sections can never drift
        apart again.
        """
        if rank_by == "defensive":
            value = entry.get("resistance_per_minute") or 0.0
        elif rank_by == "offensive":
            value = entry.get("offense_delta") or 0.0
        else:
            value = entry.get("compatibility") or 0.0
        return {
            "rank_metric": value,
            "rank_metric_label": rank_metric_label,
            # Only the delta-style metrics carry a leading sign.
            "rank_metric_signed": rank_by != "defensive",
        }

    @staticmethod
    def _build_duo_matrix(duos: List[Dict]) -> Dict:
        """Build a matrix representation of duo compatibility (dict-indexed)."""
        # Get unique players
        players = set()
        for duo in duos:
            players.add(duo["player1"])
            players.add(duo["player2"])
        players = sorted(list(players))

        # Index duos by frozenset pair: O(D) build instead of O(P^2*D) scans.
        by_pair = {}
        for duo in duos:
            key = frozenset((duo["player1"], duo["player2"]))
            # First row wins, matching the legacy scan's ``break``.
            if key not in by_pair:
                by_pair[key] = duo.get("compatibility", duo.get("net_rating"))

        # Build matrix
        matrix = {}
        for p1 in players:
            row = {}
            for p2 in players:
                if p1 == p2:
                    row[p2] = None
                else:
                    row[p2] = by_pair.get(frozenset((p1, p2)))
            matrix[p1] = row

        return {"players": players, "matrix": matrix}

    @staticmethod
    def generate_player_scouting_card(
        player_name: str, game_type: str = "ALL", team_id: Optional[int] = None,
        season_id=None,
    ) -> tuple:
        """
        Generate a player scouting card with:
        - Shot Chart visualization
        - Hot Zones color-coded
        - Advanced metrics

        When ``team_id`` / ``season_id`` are provided only that scope's
        games are included.

        Returns:
            Tuple of (filename, pdf_bytes)
        """
        season_scoped = season_id not in (None, "ALL")
        if season_scoped:
            try:
                season_id = int(season_id)
            except (TypeError, ValueError):
                season_scoped = False
        # Get player stats
        stats = AnalyticsEngine.get_player_season_stats(
            player_name, game_type, team_id=team_id, season_id=season_id
        )

        if not stats:
            return None, None

        game_query = Game.query.order_by(Game.sort_date.asc())
        if team_id is not None:
            game_query = game_query.filter(Game.team_id == team_id)
        if season_scoped:
            game_query = game_query.filter(Game.season_id == season_id)
        game_query = AdvancedPDFReports._filter_games_by_type(game_query, game_type)
        games = game_query.all()
        game_ids = [g.id for g in games]

        # Get shot data
        shots_query = ShotEvent.query.filter(ShotEvent.player_name == player_name)
        if team_id is not None or season_scoped:
            shots_query = shots_query.filter(ShotEvent.game_id.in_(game_ids))
        elif game_ids:
            shots_query = shots_query.filter(ShotEvent.game_id.in_(game_ids))
        shots = shots_query.all()
        shot_data = [
            {
                "points": s.points or 0,
                "x_loc": s.x_loc,
                "y_loc": s.y_loc,
                "shot_type": s.shot_type,
                "result": s.result,
            }
            for s in shots
        ]

        # Calculate shot quality
        shot_quality = AdvancedPlayerStats.calculate_shot_quality_score(shot_data)

        scoped_game_ids = (
            game_ids
            if (game_ids or team_id is not None or season_scoped)
            else None
        )

        # Get zone heatmap
        heatmap = ShotChartAnalytics.get_heatmap_data(
            game_ids=scoped_game_ids, player_name=player_name
        )

        # Generate shot chart image
        shot_chart = generate_shot_chart(
            player_name, scoped_game_ids, db.session
        )

        # Get games played
        query = PlayerStat.query.filter(PlayerStat.player_name == player_name)
        query = query.join(Game)
        if team_id is not None:
            query = query.filter(Game.team_id == team_id)
        if season_scoped:
            query = query.filter(Game.season_id == season_id)
        query = AdvancedPDFReports._filter_games_by_type(query, game_type)

        player_stats = [
            s for s in query.all() if is_played_minutes(s.minutes)
        ]
        games_played = len({s.game_id for s in player_stats})

        # Calculate consistency (single-pass stats)
        points_values = [s.points for s in player_stats]
        _m = mean(points_values) if points_values else 0
        _s = stdev(points_values) if len(points_values) > 1 else 0
        consistency = {
            "std_dev": round(_s, 1),
            "mean": round(_m, 1),
            "cv": round(_s / _m * 100, 1)
            if len(points_values) > 1 and _m > 0
            else 0,
        }

        html = render_template(
            "reports/player_scouting_card.html",
            player_name=player_name,
            stats=stats,
            shot_quality=shot_quality,
            heatmap=heatmap,
            shot_chart=shot_chart,
            has_shot_data=bool(shots),
            games_played=games_played,
            consistency=consistency,
            game_type=game_type,
            generated_date=datetime.now().strftime("%B %d, %Y"),
        )

        pdf_bytes = render_pdf(HTML, html)
        filename = f"scouting_{player_name.replace(' ', '_')}_{datetime.now().strftime('%Y%m%d')}.pdf"

        return filename, pdf_bytes

    @staticmethod
    def generate_season_trend_report(
        player_name: str = None,
        game_type: str = "Season",
        team_id: Optional[int] = None,
        season_id=None,
    ) -> tuple:
        """
        Generate season trend report with:
        - Rolling averages (5/10 games)
        - Consistency index
        - Performance variance visualization

        When ``team_id`` / ``season_id`` are provided only that scope's
        games are included.

        Returns:
            Tuple of (filename, pdf_bytes)
        """
        # Get games
        query = Game.query.order_by(Game.sort_date.asc())
        if team_id is not None:
            query = query.filter(Game.team_id == team_id)
        if season_id not in (None, "ALL"):
            try:
                query = query.filter(Game.season_id == int(season_id))
            except (TypeError, ValueError):
                pass
        query = AdvancedPDFReports._filter_games_by_type(query, game_type)

        games = query.all()
        game_ids = [g.id for g in games]

        # Always include all players in the filtered report.
        players = [
            p[0]
            for p in db.session.query(PlayerStat.player_name)
            .filter(PlayerStat.game_id.in_(game_ids))
            .distinct()
            .all()
        ]

        # One query for all stats (was: one query per player), grouped in Python.
        all_stats = [
            s
            for s in PlayerStat.query.filter(PlayerStat.game_id.in_(game_ids))
            .join(Game)
            .order_by(Game.sort_date)
            .all()
            if is_played_minutes(s.minutes)
        ]
        stats_by_player = defaultdict(list)
        for s in all_stats:
            stats_by_player[s.player_name].append(s)

        player_trends = {}
        for player in players:
            stats = stats_by_player.get(player, [])

            if not stats:
                continue

            # Calculate rolling averages
            points_values = [s.points for s in stats]
            ts_values = []
            for s in stats:
                denom = 2 * (s.fga + 0.44 * s.fta)
                ts = (s.points / denom * 100) if denom > 0 else 0
                ts_values.append(ts)

            # 5/10-game rolling averages via cumulative sums (O(n), was O(n^2)).
            cumsum = [0.0]
            for v in points_values:
                cumsum.append(cumsum[-1] + v)

            def rolling(window):
                out = []
                for i in range(len(points_values)):
                    if i < window - 1:
                        out.append(None)
                    else:
                        out.append(round((cumsum[i + 1] - cumsum[i + 1 - window]) / window, 1))
                return out

            rolling_5 = rolling(5)
            rolling_10 = rolling(10)

            # Single-pass mean/stdev (was: mean() recomputed 3x + stdev() 2x).
            m = mean(points_values) if points_values else 0
            s = stdev(points_values) if len(points_values) > 1 else 0
            avg = round(m, 1)
            sd = round(s, 1)
            cv = round(s / m * 100, 1) if len(points_values) > 1 and m > 0 else 0

            player_trends[player] = {
                "dates": [s.game.date for s in stats],
                "points": points_values,
                "ts_pct": ts_values,
                "rolling_5": rolling_5,
                "rolling_10": rolling_10,
                "mean": avg,
                "std_dev": sd,
                "cv": cv,
                "games": len(stats),
            }

        player_trends = dict(
            sorted(
                player_trends.items(),
                key=lambda item: (item[1]["games"], item[1]["mean"]),
                reverse=True,
            )
        )

        consistency_leaders = sorted(
            player_trends.items(),
            key=lambda item: item[1]["cv"],
        )[:8]

        html = render_template(
            "reports/season_trend_report.html",
            player_trends=player_trends,
            consistency_leaders=consistency_leaders,
            total_games=len(games),
            game_type=game_type,
            generated_date=datetime.now().strftime("%B %d, %Y"),
        )

        pdf_bytes = render_pdf(HTML, html)
        filename = f"season_trends_{datetime.now().strftime('%Y%m%d')}.pdf"

        return filename, pdf_bytes

    @staticmethod
    def generate_clutch_report(
        game_type: str = "Season", team_id: Optional[int] = None,
        season_id=None,
    ) -> tuple:
        """
        Generate clutch time performance report.

        When ``team_id`` / ``season_id`` are provided only that scope's
        games are included.

        Returns:
            Tuple of (filename, pdf_bytes)
        """
        # Get games
        query = Game.query
        if team_id is not None:
            query = query.filter(Game.team_id == team_id)
        if season_id not in (None, "ALL"):
            try:
                query = query.filter(Game.season_id == int(season_id))
            except (TypeError, ValueError):
                pass
        query = AdvancedPDFReports._filter_games_by_type(query, game_type)

        games = query.all()
        game_ids = [g.id for g in games]

        # Aggregate clutch stats per player
        player_clutch = defaultdict(
            lambda: {
                "clutch_plays": 0,
                "clutch_points": 0,
                "clutch_fga": 0,
                "clutch_fgm": 0,
                "clutch_tov": 0,
                "games_with_clutch": set(),
            }
        )

        # One query for all games (was: one query per game). Per-event
        # checks stay scalar: measured faster than the typed batch wrapper
        # for this trivial predicate (0.27ms vs 1.01ms per 2000 events).
        from core.advanced_analytics import parse_time_to_seconds

        events = GameEvent.query.filter(
            GameEvent.game_id.in_(game_ids),
            GameEvent.score_margin.isnot(None),
            GameEvent.player_name.isnot(None),
            GameEvent.player_name != "",
        ).all()

        for event in events:
            time_secs = parse_time_to_seconds(event.time_remaining or "5:00")
            if not ClutchPerformance.is_clutch_situation(
                event.score_margin or 0, time_secs, event.quarter
            ):
                continue
            bucket = player_clutch[event.player_name]
            bucket["clutch_plays"] += 1
            bucket["games_with_clutch"].add(event.game_id)

            if event.event_type in ["SHOT_2PT", "SHOT_3PT"]:
                bucket["clutch_fga"] += 1
                if event.shot_attempt == "made":
                    bucket["clutch_fgm"] += 1
                    pts = 2 if event.event_type == "SHOT_2PT" else 3
                    bucket["clutch_points"] += pts
            elif event.event_type == "FT_MADE":
                bucket["clutch_points"] += 1
            elif event.event_type == "TURNOVER":
                bucket["clutch_tov"] += 1

        # Calculate percentages and format results
        results = []
        for player, stats in player_clutch.items():
            if stats["clutch_plays"] > 0:
                results.append(
                    {
                        "player": player,
                        "clutch_plays": stats["clutch_plays"],
                        "clutch_points": stats["clutch_points"],
                        "clutch_fga": stats["clutch_fga"],
                        "clutch_fgm": stats["clutch_fgm"],
                        "clutch_fg_pct": round(
                            stats["clutch_fgm"] / stats["clutch_fga"] * 100, 1
                        )
                        if stats["clutch_fga"] > 0
                        else 0,
                        "clutch_tov": stats["clutch_tov"],
                        "games_with_clutch": len(stats["games_with_clutch"]),
                    }
                )

        # Sort by clutch points
        results.sort(key=lambda x: x["clutch_points"], reverse=True)

        # Pagination setup
        players_per_page = 15
        total_pages = (len(results) + players_per_page - 1) // players_per_page

        html = render_template(
            "reports/clutch_report.html",
            clutch_stats=results,
            game_type=game_type,
            generated_date=datetime.now().strftime("%B %d, %Y"),
            players_per_page=players_per_page,
            total_pages=total_pages,
        )

        pdf_bytes = render_pdf(HTML, html)
        filename = f"clutch_report_{datetime.now().strftime('%Y%m%d')}.pdf"

        return filename, pdf_bytes


# Report generation functions for routes
def generate_visual_game_report_bytes(game_id: int, team_id: Optional[int] = None):
    """Wrapper for visual game report generation."""
    return AdvancedPDFReports.generate_visual_game_report(game_id, team_id=team_id)


def generate_lineup_report_bytes(
    game_ids: List[int] = None, min_possessions: int = 5, rank_by: str = "overall"
):
    """Wrapper for lineup report generation."""
    return AdvancedPDFReports.generate_lineup_report(
        game_ids, min_possessions, rank_by=rank_by
    )


def generate_player_scouting_card_bytes(
    player_name: str, game_type: str = "ALL", team_id: Optional[int] = None,
    season_id=None,
):
    """Wrapper for player scouting card generation."""
    return AdvancedPDFReports.generate_player_scouting_card(
        player_name, game_type, team_id=team_id, season_id=season_id
    )


def generate_season_trend_report_bytes(
    player_name: str = None,
    game_type: str = "Season",
    team_id: Optional[int] = None,
    season_id=None,
):
    """Wrapper for season trend report generation."""
    return AdvancedPDFReports.generate_season_trend_report(
        player_name, game_type, team_id=team_id, season_id=season_id
    )


def generate_clutch_report_bytes(
    game_type: str = "Season", team_id: Optional[int] = None,
    season_id=None,
):
    """Wrapper for clutch report generation."""
    return AdvancedPDFReports.generate_clutch_report(
        game_type, team_id=team_id, season_id=season_id
    )
