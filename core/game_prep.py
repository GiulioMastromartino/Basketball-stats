"""Game preparation PDF builder.

Combines three read-only sources into a pre-game scouting brief:

- **FIP / PlayBasket** (external SQLite sidecar): opponent record, position,
  scoring averages, recent form and next fixture.
- **Local DB tracked games**: opponent shot profile (``OPP_SCORE`` /
  ``OPP_MISS`` and v2 ``AWAY`` events) and player-level classification
  (complete / shooter / hot-cold shooting zones) when tracked.
- **Local DB team box scores + shot locations**: our roster's complete
  players, shooters and per-zone shooting (where each player shoots well and
  where they do not) plus the existing head-to-head scout summary.

Every section degrades to an explicit "insufficient data" state when its
source rows are missing; external lookups are best effort and never raise.
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from sqlalchemy import func

from core.advanced_analytics import DEFAULT_ZONE_VALUES, classify_shot_zone
from core.models import Game, GameEvent, PlayerStat, ShotEvent
from core.nl_queries import is_played_minutes
from core.scout_report import build_scout
from core.utils import calculate_game_score, safe_percentage

DEFAULT_RECENT_GAMES = 10
MAX_RECENT_GAMES = 40
DEFAULT_SCOUT_LIMIT = 5

# Shooting zone thresholds: a zone is hot/cold when points per shot differs
# from the expected zone value by at least this much, with enough attempts.
MIN_ZONE_ATTEMPTS = 3
HOT_ZONE_DELTA = 0.10

ZONE_LABELS = {
    "Rim": "Rim",
    "Paint": "Paint",
    "Midrange": "Midrange",
    "Corner_3": "Corner 3",
    "Above_Break_3": "Above-break 3",
    "FT": "Free throws",
}

# Role classification thresholds (per game, transparent in the PDF footer).
COMPLETE_DIMENSIONS = (
    ("Scoring", "pts_pg", 8.0),
    ("Rebounding", "reb_pg", 4.0),
    ("Playmaking", "ast_pg", 2.0),
    ("Steals", "stl_pg", 1.0),
    ("Blocks", "blk_pg", 0.5),
    ("3-point", "tpm_pg", 1.0),
)
COMPLETE_MIN_DIMENSIONS = 4
SHOOTER_MIN_3PA_PG = 1.5
SHOOTER_MIN_3PA_RATE = 0.30
SHOOTER_MIN_3PM_PG = 1.5

PROVIDER_LABELS = {
    "fip_api": "FIP",
    "playbasket_html": "PlayBasket",
}
SOURCE_LABELS = {
    "fip": "FIP",
    "playbasket": "PlayBasket",
    "local": "Local DB",
}

_OPP_SHOT_EVENT_TYPES = {"OPP_SCORE", "OPP_MISS", "OPP_SHOT"}
_TEAM_SHOT_EVENT_TYPES = {"SHOT_2PT", "SHOT_3PT"}
_FT_EVENT_TYPES = {"FT", "FT_MADE", "FT_MISS"}
_OPP_TEAM_TAGS = {"AWAY", "OPP", "OPPONENT", "GUEST", "B", "2"}
_OTHER_STAT_EVENT_TYPES = {
    "REBOUND": "reb",
    "OPP_OREB": "reb",
    "ASSIST": "ast",
    "BLOCK": "blk",
    "STEAL": "stl",
    "TURNOVER": "tov",
}


def _clamp_limit(limit_n_games, default=DEFAULT_RECENT_GAMES, maximum=MAX_RECENT_GAMES):
    try:
        limit = int(limit_n_games)
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, maximum))


def _team_key(name):
    text = (name or "").strip().lower()
    text = re.sub(r"[.,'’`]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _safe_avg(total, count):
    return round(float(total or 0) / count, 1) if count else 0.0


def _ts_pct(points, fga, fta):
    denom = 2 * ((fga or 0) + 0.44 * (fta or 0))
    return round(100.0 * (points or 0) / denom, 1) if denom > 0 else None


def _pct_or_none(makes, attempts):
    """Shooting percentage, or None when there were no attempts."""
    if not attempts:
        return None
    return round(safe_percentage(makes, attempts), 1)


def _zone_shot_breakdown(shots):
    """Aggregate located shots into zone efficiency + hot/cold verdicts.

    ``shots`` items need ``x``, ``y``, ``shot_type``, ``made`` (bool) and
    optionally ``zone``. Free throws and unlocated attempts are ignored.
    """
    buckets = defaultdict(lambda: {"makes": 0, "attempts": 0, "points": 0})
    for shot in shots or []:
        shot_type = str(shot.get("shot_type") or "").strip().lower()
        if shot_type == "ft":
            continue
        x_loc = shot.get("x")
        y_loc = shot.get("y")
        if x_loc is None or y_loc is None:
            continue
        zone = shot.get("zone")
        if not zone or zone in ("PAINT", "MIDRANGE", "3PT"):
            zone = classify_shot_zone(x_loc, y_loc, shot_type or "2pt")
        if zone == "FT":
            continue
        made = shot.get("made")
        if made is None:
            made = str(shot.get("result") or "").lower() == "made"
        points = 3 if (made and "3" in shot_type) else (2 if made else 0)
        bucket = buckets[zone]
        bucket["attempts"] += 1
        bucket["points"] += points
        if made:
            bucket["makes"] += 1

    rows = []
    for zone, data in buckets.items():
        attempts = data["attempts"]
        tries = attempts or 1
        pps = round(data["points"] / tries, 2)
        expected = DEFAULT_ZONE_VALUES.get(zone, 0.80)
        delta = round(pps - expected, 2)
        if attempts >= MIN_ZONE_ATTEMPTS and delta >= HOT_ZONE_DELTA:
            status = "hot"
        elif attempts >= MIN_ZONE_ATTEMPTS and delta <= -HOT_ZONE_DELTA:
            status = "cold"
        else:
            status = "neutral"
        rows.append(
            {
                "zone": zone,
                "zone_label": ZONE_LABELS.get(zone, zone),
                "makes": data["makes"],
                "attempts": attempts,
                "fg_pct": round(safe_percentage(data["makes"], attempts), 1),
                "points": data["points"],
                "pps": pps,
                "expected": expected,
                "delta": delta,
                "status": status,
                "has_sample": attempts >= MIN_ZONE_ATTEMPTS,
            }
        )
    rows.sort(key=lambda row: (-row["attempts"], row["zone"]))
    hot = sorted(
        (row for row in rows if row["status"] == "hot"),
        key=lambda row: (-row["delta"], -row["attempts"]),
    )[:3]
    cold = sorted(
        (row for row in rows if row["status"] == "cold"),
        key=lambda row: (row["delta"], -row["attempts"]),
    )[:3]
    total_attempts = sum(row["attempts"] for row in rows)
    total_makes = sum(row["makes"] for row in rows)
    total_points = sum(row["points"] for row in rows)
    return {
        "has_data": bool(rows),
        "rows": rows,
        "hot": hot,
        "cold": cold,
        "attempts": total_attempts,
        "makes": total_makes,
        "points": total_points,
        "fg_pct": round(safe_percentage(total_makes, total_attempts), 1),
        "pps": round(total_points / total_attempts, 2) if total_attempts else 0.0,
    }


def _zone_matrix(zone_profile):
    """Zone-keyed lookup for the compact per-player shooting matrix."""
    by_zone = {row["zone"]: row for row in zone_profile.get("rows", [])}
    return [
        {
            "zone": zone,
            "zone_label": ZONE_LABELS.get(zone, zone),
            "row": by_zone.get(zone),
        }
        for zone in ("Rim", "Paint", "Midrange", "Corner_3", "Above_Break_3")
    ]


def _format_zone_line(rows):
    if not rows:
        return ""
    return "; ".join(
        f"{row['zone_label']} {row['fg_pct']}% ({row['makes']}/{row['attempts']})"
        for row in rows
    )


def classify_player_profile(avg):
    """Classify a player from per-game averages.

    Returns a dict with ``is_complete``, ``is_shooter``, the dimensions hit
    and lightweight role tags. Shared by our roster and tracked opponent
    players so both use identical thresholds.
    """
    dimensions_hit = [
        label
        for label, key, threshold in COMPLETE_DIMENSIONS
        if float(avg.get(key, 0) or 0) >= threshold
    ]
    tpa_pg = float(avg.get("tpa_pg", 0) or 0)
    tpm_pg = float(avg.get("tpm_pg", 0) or 0)
    tpa_rate = float(avg.get("three_pt_rate", 0) or 0)
    is_complete = len(dimensions_hit) >= COMPLETE_MIN_DIMENSIONS
    is_shooter = (
        (tpa_pg >= SHOOTER_MIN_3PA_PG and tpa_rate >= SHOOTER_MIN_3PA_RATE)
        or tpm_pg >= SHOOTER_MIN_3PM_PG
    )
    tags = []
    if is_complete:
        tags.append("Complete")
    if is_shooter:
        tags.append("Shooter")
    role_tags = []
    if float(avg.get("pts_pg", 0) or 0) >= 12.0:
        role_tags.append("Scorer")
    if float(avg.get("reb_pg", 0) or 0) >= 6.0:
        role_tags.append("Rebounder")
    if float(avg.get("ast_pg", 0) or 0) >= 3.0:
        role_tags.append("Playmaker")
    if (
        float(avg.get("stl_pg", 0) or 0) + float(avg.get("blk_pg", 0) or 0)
    ) >= 1.5:
        role_tags.append("Defender")
    return {
        "is_complete": is_complete,
        "is_shooter": is_shooter,
        "completeness": len(dimensions_hit),
        "dimensions_hit": dimensions_hit,
        "tags": tags,
        "role_tags": role_tags,
    }


def _collect_our_profiles(team_id, limit):
    """Build local roster profiles + shooting zones for recent team games."""
    games = []
    if team_id is not None:
        games = (
            Game.query.filter(Game.team_id == team_id)
            .order_by(Game.sort_date.desc(), Game.id.desc())
            .limit(limit)
            .all()
        )
    game_ids = [game.id for game in games]
    window = {
        "games": len(games),
        "from_date": games[-1].date if games else None,
        "to_date": games[0].date if games else None,
    }
    if not game_ids:
        empty_zones = _zone_shot_breakdown([])
        return {
            "games_count": 0,
            "window": window,
            "players": [],
            "zone_players": [],
            "team_zones": empty_zones,
            "all_shots": [],
            "has_profiles": False,
            "complete_players": [],
            "shooters": [],
        }

    stats = PlayerStat.query.filter(PlayerStat.game_id.in_(game_ids)).all()
    totals = defaultdict(
        lambda: {
            "games": 0,
            "minutes": 0.0,
            "pts": 0,
            "reb": 0,
            "ast": 0,
            "stl": 0,
            "blk": 0,
            "tov": 0,
            "pf": 0,
            "fgm": 0,
            "fga": 0,
            "tpm": 0,
            "tpa": 0,
            "ftm": 0,
            "fta": 0,
            "gmsc": 0.0,
        }
    )
    for stat in stats:
        if not is_played_minutes(stat.minutes):
            continue
        name = (stat.player_name or "").strip()
        if not name:
            continue
        row = totals[name]
        row["games"] += 1
        row["minutes"] += _minutes_value(stat.minutes)
        row["pts"] += stat.points or 0
        row["reb"] += stat.reb or 0
        row["ast"] += stat.ast or 0
        row["stl"] += stat.stl or 0
        row["blk"] += stat.blk or 0
        row["tov"] += stat.tov or 0
        row["pf"] += stat.pf or 0
        row["fgm"] += stat.fgm or 0
        row["fga"] += stat.fga or 0
        row["tpm"] += stat.tpm or 0
        row["tpa"] += stat.tpa or 0
        row["ftm"] += stat.ftm or 0
        row["fta"] += stat.fta or 0
        row["gmsc"] += calculate_game_score(
            stat.points or 0,
            stat.fgm or 0,
            stat.fga or 0,
            stat.ftm or 0,
            stat.fta or 0,
            stat.oreb or 0,
            stat.dreb or 0,
            stat.stl or 0,
            stat.ast or 0,
            stat.blk or 0,
            stat.pf or 0,
            stat.tov or 0,
        )

    our_names = set(totals.keys())
    shots_by_player = defaultdict(list)
    team_shot_rows = []
    shots = (
        ShotEvent.query.filter(
            ShotEvent.game_id.in_(game_ids),
            ShotEvent.x_loc.isnot(None),
            ShotEvent.y_loc.isnot(None),
        ).all()
    )
    for shot in shots:
        player_name = (shot.player_name or "").strip()
        # live-v2 stores both sides as ShotEvent rows with an explicit team;
        # exclude opponent-side shots even if an opponent shares a name with
        # one of our players. NULL team = legacy our-team shot.
        shot_team = (getattr(shot, "team", "") or "").strip().upper()
        if shot_team in _OPP_TEAM_TAGS:
            continue
        if player_name not in our_names:
            continue
        if (shot.shot_type or "").strip().lower() == "ft":
            continue
        item = {
            "x": shot.x_loc,
            "y": shot.y_loc,
            "shot_type": shot.shot_type or "",
            "result": shot.result,
            "zone": shot.zone,
        }
        shots_by_player[player_name].append(item)
        team_shot_rows.append(item)

    players = []
    for name, row in totals.items():
        games_n = row["games"]
        avg = {
            "pts_pg": _safe_avg(row["pts"], games_n),
            "reb_pg": _safe_avg(row["reb"], games_n),
            "ast_pg": _safe_avg(row["ast"], games_n),
            "stl_pg": _safe_avg(row["stl"], games_n),
            "blk_pg": _safe_avg(row["blk"], games_n),
            "tov_pg": _safe_avg(row["tov"], games_n),
            "tpm_pg": _safe_avg(row["tpm"], games_n),
            "tpa_pg": _safe_avg(row["tpa"], games_n),
            "three_pt_rate": round(row["tpa"] / row["fga"], 2)
            if row["fga"] else 0.0,
        }
        zone_profile = _zone_shot_breakdown(shots_by_player.get(name, []))
        classification = classify_player_profile(avg)
        profile = {
            "player_name": name,
            "games": games_n,
            "minutes_pg": _safe_avg(row["minutes"], games_n),
            "pts_pg": avg["pts_pg"],
            "reb_pg": avg["reb_pg"],
            "ast_pg": avg["ast_pg"],
            "stl_pg": avg["stl_pg"],
            "blk_pg": avg["blk_pg"],
            "tov_pg": avg["tov_pg"],
            "tpm_pg": avg["tpm_pg"],
            "tpa_pg": avg["tpa_pg"],
            "three_pt_rate": avg["three_pt_rate"],
            "fg_pct": _pct_or_none(row["fgm"], row["fga"]),
            "tp_pct": _pct_or_none(row["tpm"], row["tpa"]),
            "ft_pct": _pct_or_none(row["ftm"], row["fta"]),
            "ts_pct": _ts_pct(row["pts"], row["fga"], row["fta"]),
            "gmsc_pg": _safe_avg(row["gmsc"], games_n),
            "zones": zone_profile,
            "zone_matrix": _zone_matrix(zone_profile),
            "shots": shots_by_player.get(name, []),
            "hot_line": _format_zone_line(zone_profile["hot"]),
            "cold_line": _format_zone_line(zone_profile["cold"]),
            **classification,
        }
        players.append(profile)

    players.sort(
        key=lambda p: (p["gmsc_pg"], p["pts_pg"], p["player_name"]),
        reverse=True,
    )
    team_zones = _zone_shot_breakdown(team_shot_rows)
    return {
        "games_count": len(games),
        "window": window,
        "players": players,
        "zone_players": [p for p in players if p["zones"].get("has_data")],
        "team_zones": team_zones,
        "all_shots": team_shot_rows,
        "has_profiles": bool(players),
        "complete_players": [p["player_name"] for p in players if p["is_complete"]],
        "shooters": [p["player_name"] for p in players if p["is_shooter"]],
    }


def _minutes_value(minutes):
    text = (minutes or "").strip()
    if not text:
        return 0.0
    parts = text.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) + int(parts[1]) / 60.0
        return float(parts[0])
    except (TypeError, ValueError):
        return 0.0


def _parse_detail(raw):
    """Parse legacy/export detail shapes (dict, JSON, Python repr, number)."""
    if isinstance(raw, dict):
        return raw
    if raw is None or isinstance(raw, bool):
        return {}
    if isinstance(raw, (int, float)):
        return {"points": int(raw)}
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text or len(text) > 4000:
        return {}
    if text.isdigit():
        return {"points": int(text)}
    parsed = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return {}
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        return {"points": int(parsed)}
    return {}


def _num_or_zero(value):
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _is_opponent_event(event, detail):
    if event.event_type in _OPP_SHOT_EVENT_TYPES or event.event_type == "OPP_OREB":
        return True
    team = str(detail.get("team") or "").strip().upper()
    return team in _OPP_TEAM_TAGS


def _event_source_player(event, detail):
    player = event.player_name
    if not player:
        player = detail.get("player_name") or detail.get("player")
    if isinstance(player, str):
        player = player.strip() or None
    elif player is not None:
        player = str(player).strip() or None
    return player


def _event_is_made(event, detail):
    if event.event_type == "OPP_MISS":
        return False
    if event.event_type == "FT_MADE":
        return True
    if event.event_type == "FT_MISS":
        return False
    result = str(detail.get("result") or "").strip().lower()
    if result in ("made", "missed"):
        return result == "made"
    attempt = str(event.shot_attempt or "").strip().lower()
    if attempt in ("made", "missed"):
        return attempt == "made"
    return _num_or_zero(detail.get("points")) > 0


def _event_shot_type(event, detail):
    raw = str(detail.get("shot_type") or "").strip().lower()
    if raw in ("2pt", "3pt", "ft"):
        return raw
    if event.event_type == "SHOT_3PT":
        return "3pt"
    if event.event_type == "SHOT_2PT":
        return "2pt"
    if event.event_type in _FT_EVENT_TYPES:
        return "ft"
    if event.event_type in ("OPP_SCORE", "OPP_MISS", "OPP_SHOT"):
        if _num_or_zero(detail.get("points")) >= 3:
            return "3pt"
        return "2pt"
    return "2pt"


def _event_xy(event, detail):
    x_loc = event.x_loc
    y_loc = event.y_loc
    if x_loc is None:
        x_loc = detail.get("x_loc", detail.get("x"))
    if y_loc is None:
        y_loc = detail.get("y_loc", detail.get("y"))
    try:
        x_loc = float(x_loc) if x_loc not in (None, "") else None
    except (TypeError, ValueError):
        x_loc = None
    try:
        y_loc = float(y_loc) if y_loc not in (None, "") else None
    except (TypeError, ValueError):
        y_loc = None
    return x_loc, y_loc


def _collect_opponent_tracked(opponent, team_id, limit):
    """Extract opponent shot/player profiles from local GameEvent rows.

    Supports both legacy ``OPP_SCORE`` / ``OPP_MISS`` rows (team-level or
    with ``player_name``) and v2 per-player ``AWAY`` events.
    """
    games = []
    if opponent and team_id is not None:
        games = (
            Game.query.filter(
                Game.team_id == team_id,
                func.lower(Game.opponent) == opponent.strip().lower(),
            )
            .order_by(Game.sort_date.desc(), Game.id.desc())
            .limit(limit)
            .all()
        )
    game_ids = [game.id for game in games]
    if not game_ids:
        return {
            "has_data": False,
            "games": 0,
            "tracked_games": 0,
            "shots_located": 0,
            "zone_profile": _zone_shot_breakdown([]),
            "all_shots": [],
            "players": [],
            "has_player_data": False,
        }

    events = (
        GameEvent.query.filter(GameEvent.game_id.in_(game_ids))
        .order_by(GameEvent.game_id.asc(), GameEvent.id.asc())
        .all()
    )
    team_shot_rows = []
    shots_by_player = defaultdict(list)
    player_totals = defaultdict(
        lambda: {
            "games": set(),
            "pts": 0,
            "reb": 0,
            "ast": 0,
            "stl": 0,
            "blk": 0,
            "tov": 0,
            "fgm": 0,
            "fga": 0,
            "tpm": 0,
            "tpa": 0,
            "ftm": 0,
            "fta": 0,
        }
    )
    tracked_games = set()
    located_shots = 0

    for event in events:
        detail = _parse_detail(event.detail)
        if not _is_opponent_event(event, detail):
            continue
        tracked_games.add(event.game_id)
        player = _event_source_player(event, detail)
        event_type = event.event_type or ""
        is_shot = event_type in (
            _OPP_SHOT_EVENT_TYPES | _TEAM_SHOT_EVENT_TYPES | _FT_EVENT_TYPES
        )
        if not is_shot:
            stat_key = _OTHER_STAT_EVENT_TYPES.get(event_type)
            if stat_key and player:
                player_totals[player]["games"].add(event.game_id)
                player_totals[player][stat_key] += 1
            continue

        shot_type = _event_shot_type(event, detail)
        made = _event_is_made(event, detail)
        x_loc, y_loc = _event_xy(event, detail)
        if player:
            row = player_totals[player]
            row["games"].add(event.game_id)
            if shot_type == "ft":
                row["fta"] += 1
                if made:
                    row["ftm"] += 1
                    row["pts"] += 1
            else:
                row["fga"] += 1
                if shot_type == "3pt":
                    row["tpa"] += 1
                if made:
                    row["fgm"] += 1
                    if shot_type == "3pt":
                        row["tpm"] += 1
                        row["pts"] += 3
                    else:
                        row["pts"] += 2
        if shot_type == "ft" or x_loc is None or y_loc is None:
            continue
        located_shots += 1
        shot_item = {
            "x": x_loc,
            "y": y_loc,
            "shot_type": shot_type,
            "made": made,
            "zone": event.zone,
        }
        team_shot_rows.append(shot_item)
        if player:
            shots_by_player[player].append(shot_item)

    zone_profile = _zone_shot_breakdown(team_shot_rows)
    players = []
    for name, row in player_totals.items():
        games_n = max(len(row["games"]), 1)
        avg = {
            "pts_pg": _safe_avg(row["pts"], games_n),
            "reb_pg": _safe_avg(row["reb"], games_n),
            "ast_pg": _safe_avg(row["ast"], games_n),
            "stl_pg": _safe_avg(row["stl"], games_n),
            "blk_pg": _safe_avg(row["blk"], games_n),
            "tpm_pg": _safe_avg(row["tpm"], games_n),
            "tpa_pg": _safe_avg(row["tpa"], games_n),
            "three_pt_rate": round(row["tpa"] / row["fga"], 2)
            if row["fga"] else 0.0,
        }
        player_zones = _zone_shot_breakdown(shots_by_player.get(name, []))
        classification = classify_player_profile(avg)
        players.append(
            {
                "player_name": name,
                "games": len(row["games"]),
                "pts_pg": avg["pts_pg"],
                "reb_pg": avg["reb_pg"],
                "ast_pg": avg["ast_pg"],
                "stl_pg": avg["stl_pg"],
                "blk_pg": avg["blk_pg"],
                "tov_pg": _safe_avg(row["tov"], games_n),
                "tpm_pg": avg["tpm_pg"],
                "tpa_pg": avg["tpa_pg"],
                "fg_pct": _pct_or_none(row["fgm"], row["fga"]),
                "tp_pct": _pct_or_none(row["tpm"], row["tpa"]),
                "ft_pct": _pct_or_none(row["ftm"], row["fta"]),
                "zones": player_zones,
                "shots": shots_by_player.get(name, []),
                "hot_line": _format_zone_line(player_zones["hot"]),
                "cold_line": _format_zone_line(player_zones["cold"]),
                **classification,
            }
        )
    players.sort(
        key=lambda p: (p["pts_pg"], p["is_complete"], p["player_name"]),
        reverse=True,
    )
    return {
        "has_data": bool(tracked_games),
        "games": len(game_ids),
        "tracked_games": len(tracked_games),
        "shots_located": located_shots,
        "zone_profile": zone_profile,
        "all_shots": team_shot_rows,
        "players": players,
        "has_player_data": bool(players),
    }


def _external_cache_path():
    override = os.getenv("EXT_CACHE_PATH")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "data" / "external_cache.db"


def _season_start(season_label):
    match = re.search(r"(20\d{2})", str(season_label or ""))
    return int(match.group(1)) if match else 0


def _external_team_summary(conn, external_store, champ, games, team_key, team_name):
    """Summarize one championship's sidecar data for the target opponent."""
    finished = [
        game for game in games
        if game.get("home_score") is not None and game.get("away_score") is not None
    ]
    matching_finished = []
    matching_scheduled = []
    for game in games:
        home_key = _team_key(game.get("home"))
        away_key = _team_key(game.get("away"))
        if team_key not in (home_key, away_key):
            continue
        if game.get("home_score") is not None and game.get("away_score") is not None:
            matching_finished.append(game)
        else:
            matching_scheduled.append(game)

    standings_row = None
    for row in external_store.get_standings(conn, champ["id"]):
        if _team_key(row.get("team")) == team_key:
            standings_row = row
            break

    computed_records = {}
    for game in finished:
        home = game.get("home") or ""
        away = game.get("away") or ""
        home_score = int(game.get("home_score") or 0)
        away_score = int(game.get("away_score") or 0)
        for side, other, scored, conceded in (
            (home, away, home_score, away_score),
            (away, home, away_score, home_score),
        ):
            key = _team_key(side)
            record = computed_records.setdefault(
                key, {"team": side, "w": 0, "l": 0, "pf": 0, "ps": 0}
            )
            record["pf"] += scored
            record["ps"] += conceded
            if scored > conceded:
                record["w"] += 1
            elif scored < conceded:
                record["l"] += 1

    position = None
    position_estimated = False
    wins = losses = played = points_for = points_against = 0
    points = None
    if standings_row is not None:
        position = int(standings_row.get("position") or 0) or None
        wins = int(standings_row.get("won") or 0)
        losses = int(standings_row.get("lost") or 0)
        played = int(standings_row.get("played") or (wins + losses))
        points_for = int(standings_row.get("scored") or 0)
        points_against = int(standings_row.get("conceded") or 0)
        points = int(standings_row.get("points") or 0)
    else:
        record = computed_records.get(team_key)
        if record:
            wins = record["w"]
            losses = record["l"]
            played = wins + losses
            points_for = record["pf"]
            points_against = record["ps"]
            ranked = []
            for key, item in computed_records.items():
                played_i = item["w"] + item["l"]
                win_pct = item["w"] / played_i if played_i else 0.0
                diff = item["pf"] - item["ps"]
                ranked.append((win_pct, diff, item["pf"], key))
            ranked.sort(reverse=True)
            for idx, entry in enumerate(ranked, start=1):
                if entry[3] == team_key:
                    position = idx
                    position_estimated = True
                    break

    recent_games = []
    for game in matching_finished[-5:][::-1]:
        home = game.get("home") or ""
        away = game.get("away") or ""
        if _team_key(home) == team_key:
            side = "H"
            opponent_team = away
            team_score = int(game.get("home_score") or 0)
            opp_score = int(game.get("away_score") or 0)
        else:
            side = "A"
            opponent_team = home
            team_score = int(game.get("away_score") or 0)
            opp_score = int(game.get("home_score") or 0)
        if team_score > opp_score:
            result = "W"
        elif team_score < opp_score:
            result = "L"
        else:
            result = "T"
        recent_games.append(
            {
                "date": game.get("game_date") or "",
                "opponent": opponent_team,
                "side": side,
                "team_score": team_score,
                "opponent_score": opp_score,
                "score": f"{team_score}-{opp_score}",
                "result": result,
                "margin": team_score - opp_score,
            }
        )

    next_game = None
    if matching_scheduled:
        game = matching_scheduled[0]
        is_home = _team_key(game.get("home")) == team_key
        next_game = {
            "date": game.get("game_date") or "",
            "time": game.get("game_time") or "",
            "side": "H" if is_home else "A",
            "opponent": game.get("away") if is_home else game.get("home"),
            "venue": game.get("venue") or "",
            "city": game.get("city") or "",
            "round": game.get("round_label") or "",
        }

    ppg = round(points_for / played, 1) if played else None
    oppg = round(points_against / played, 1) if played else None
    diff = points_for - points_against if played else None
    return {
        "provider": champ.get("provider"),
        "source_label": PROVIDER_LABELS.get(champ.get("provider"), champ.get("provider") or ""),
        "competition": champ.get("display_name") or "",
        "season": champ.get("season_label") or "",
        "team_name": (
            (standings_row or {}).get("team")
            or (computed_records.get(team_key) or {}).get("team")
            or team_name
        ),
        "position": position,
        "position_estimated": position_estimated,
        "points": points,
        "played": played,
        "wins": wins,
        "losses": losses,
        "points_for": points_for,
        "points_against": points_against,
        "ppg": ppg,
        "oppg": oppg,
        "diff": diff,
        "form": recent_games,
        "recent_games": recent_games,
        "next_game": next_game,
        "finished_matches": len(matching_finished),
        "scheduled_matches": len(matching_scheduled),
        "last_checked": champ.get("last_checked") or "",
        "_champ_id": champ.get("id"),
    }


def _collect_external_context(opponent):
    """Best-effort read of FIP/PlayBasket sidecar data for one opponent."""
    empty = {
        "available": False,
        "primary": None,
        "matches": [],
        "providers_seen": [],
        "team_name": None,
    }
    key = _team_key(opponent)
    if not key:
        return empty
    cache_path = _external_cache_path()
    if not cache_path.exists():
        return empty
    try:
        from core import external_store

        conn = external_store.connect(str(cache_path))
        try:
            championships = external_store.list_championships(conn)
            providers_seen = sorted(
                {champ.get("provider") for champ in championships if champ.get("provider")}
            )
            matches = []
            for champ in championships:
                games = external_store.list_games(conn, champ["id"])
                if not any(
                    key in (_team_key(game.get("home")), _team_key(game.get("away")))
                    for game in games
                ):
                    continue
                matches.append(
                    _external_team_summary(
                        conn, external_store, champ, games, key, opponent
                    )
                )
        finally:
            conn.close()
    except Exception:
        return empty

    if not matches:
        return {
            "available": False,
            "primary": None,
            "matches": [],
            "providers_seen": providers_seen,
            "team_name": None,
        }

    matches.sort(
        key=lambda item: (
            _season_start(item.get("season")),
            item.get("finished_matches", 0),
            item.get("last_checked") or "",
            item.get("_champ_id") or 0,
        ),
        reverse=True,
    )
    primary = matches[0]
    # Strip internal id before handing context to templates.
    cleaned_matches = []
    for item in matches:
        cleaned = {k: v for k, v in item.items() if not k.startswith("_")}
        cleaned_matches.append(cleaned)
    primary = cleaned_matches[0]
    return {
        "available": True,
        "primary": primary,
        "matches": cleaned_matches,
        "providers_seen": providers_seen,
        "team_name": primary.get("team_name"),
    }


def _build_sources(external, our, opponent_tracked):
    provider_matches = {}
    for match in external.get("matches", []):
        provider_matches.setdefault(match.get("provider"), []).append(match)
    sources = {}
    for source_key, provider in (("fip", "fip_api"), ("playbasket", "playbasket_html")):
        label = SOURCE_LABELS[source_key]
        matches = provider_matches.get(provider) or []
        if matches:
            best = matches[0]
            competition = best.get("competition") or label
            season = best.get("season") or ""
            if season and season not in competition:
                detail = f"{competition} ({season})"
            else:
                detail = competition
            available = True
        elif provider in external.get("providers_seen", []):
            detail = "synced, no fixture for this opponent"
            available = False
        else:
            detail = "no synced snapshot"
            available = False
        sources[source_key] = {
            "label": label,
            "available": available,
            "detail": detail,
        }

    local_parts = [f"{our.get('games_count', 0)} recent team games"]
    local_parts.append(f"{len(our.get('players', []))} player profiles")
    if opponent_tracked.get("has_data"):
        local_parts.append(
            f"{opponent_tracked.get('tracked_games', 0)} tracked opponent games"
        )
    else:
        local_parts.append("no tracked opponent events")
    sources["local"] = {
        "label": SOURCE_LABELS["local"],
        "available": bool(our.get("games_count") or opponent_tracked.get("has_data")),
        "detail": " · ".join(local_parts),
    }
    return sources


def _build_notes(external, our, opponent_tracked, scout, opponent):
    notes = []
    primary = external.get("primary") if external else None
    if primary:
        position = ""
        if primary.get("position"):
            estimated = " (estimated)" if primary.get("position_estimated") else ""
            position = f", {primary['position']}{estimated} in standings"
        record = f"{primary.get('wins', 0)}-{primary.get('losses', 0)}"
        averages = ""
        if primary.get("ppg") is not None:
            averages = (
                f", {primary['ppg']} PPG / {primary['oppg']} OPPG "
                f"(diff {primary['diff']:+d})"
            )
        notes.append(
            f"{primary.get('source_label')} · {primary.get('competition')}: "
            f"{record}{position}{averages}."
        )
        if primary.get("form"):
            form_line = ", ".join(
                f"{game['result']} {game['score']} vs {game['opponent']}"
                for game in primary["form"][:5]
            )
            notes.append(f"Recent form (latest first): {form_line}.")
        next_game = primary.get("next_game")
        if next_game:
            fixture = (
                f"Next fixture: {'vs' if next_game['side'] == 'H' else '@'} "
                f"{next_game['opponent']} on {next_game['date']}"
            )
            if next_game.get("time"):
                fixture += f" {next_game['time']}"
            if next_game.get("venue"):
                fixture += f" · {next_game['venue']}"
            notes.append(fixture + ".")
    else:
        notes.append("FIP / PlayBasket: no synced reference data for this opponent.")

    zones = opponent_tracked.get("zone_profile") or {}
    if zones.get("has_data"):
        hot = _format_zone_line(zones.get("hot") or [])
        cold = _format_zone_line(zones.get("cold") or [])
        parts = []
        if hot:
            parts.append(f"shoots well from {hot}")
        if cold:
            parts.append(f"struggles from {cold}")
        if parts:
            notes.append("Tracked opponent shot profile: " + "; ".join(parts) + ".")
        else:
            notes.append(
                "Tracked opponent shot profile: no zone clears the hot/cold "
                f"threshold (min {MIN_ZONE_ATTEMPTS} attempts)."
            )
        if opponent_tracked.get("has_player_data"):
            complete = [
                player["player_name"]
                for player in opponent_tracked.get("players", [])
                if player.get("is_complete")
            ]
            shooters = [
                player["player_name"]
                for player in opponent_tracked.get("players", [])
                if player.get("is_shooter")
            ]
            notes.append(
                "Tracked opponent players — complete: "
                f"{', '.join(complete) or 'none'}; shooters: "
                f"{', '.join(shooters) or 'none'}."
            )
        else:
            notes.append(
                "Opponent shot attempts were tracked as a team; no opponent "
                "player names were recorded."
            )
    else:
        notes.append(
            "Local DB: no located opponent shot events vs "
            f"{opponent or 'this opponent'} yet."
        )

    if our.get("has_profiles"):
        notes.append(
            "Our complete players: "
            f"{', '.join(our.get('complete_players') or []) or 'none'}; "
            f"shooters: {', '.join(our.get('shooters') or []) or 'none'}."
        )
    else:
        notes.append("Local DB: no team box-score rows for our player profiles.")
    if scout.get("has_data"):
        record = scout.get("record") or {}
        notes.append(
            f"Head-to-head vs {opponent}: {record.get('wins', 0)}W-"
            f"{record.get('losses', 0)}L in last "
            f"{len(record.get('games') or [])} meeting(s)."
        )
    return notes


def _shot_totals(shots):
    field_goals = 0
    field_goal_makes = 0
    threes = 0
    three_makes = 0
    points = 0
    for shot in shots or []:
        shot_type = str(shot.get("shot_type") or "").lower()
        if shot_type == "ft":
            continue
        if "made" in shot:
            made = bool(shot.get("made"))
        else:
            made = str(shot.get("result") or "").lower() == "made"
        field_goals += 1
        if made:
            field_goal_makes += 1
            is_three = "3" in shot_type
            points += 3 if is_three else 2
        else:
            is_three = "3" in shot_type
        if is_three:
            threes += 1
            if made:
                three_makes += 1
    return {
        "attempts": field_goals,
        "makes": field_goal_makes,
        "fg_pct": round(safe_percentage(field_goal_makes, field_goals), 1),
        "three_attempts": threes,
        "three_makes": three_makes,
        "three_pct": round(safe_percentage(three_makes, threes), 1),
        "points": points,
        "pps": round(points / field_goals, 2) if field_goals else 0.0,
    }


def _map_player_cards(players, generate_map):
    cards = []
    for player in players:
        shots = player.get("shots") or []
        if not shots:
            continue
        image = generate_map(shots)
        if not image:
            continue
        cards.append(
            {
                "player_name": player.get("player_name") or "",
                "image": image,
                "totals": _shot_totals(shots),
                "games": player.get("games"),
                "tags": player.get("tags") or [],
                "role_tags": player.get("role_tags") or [],
                "hot_line": player.get("hot_line") or "",
                "cold_line": player.get("cold_line") or "",
            }
        )
    return cards


def _team_map_card(shots, zone_profile, generate_map):
    if not shots:
        return None
    image = generate_map(shots)
    if not image:
        return None
    return {
        "image": image,
        "totals": _shot_totals(shots),
        "zone_rows": (zone_profile or {}).get("rows") or [],
        "zone_attempts": (zone_profile or {}).get("attempts", 0),
        "zone_makes": (zone_profile or {}).get("makes", 0),
        "zone_fg_pct": (zone_profile or {}).get("fg_pct", 0.0),
        "hot_line": _format_zone_line((zone_profile or {}).get("hot") or []),
        "cold_line": _format_zone_line((zone_profile or {}).get("cold") or []),
    }


def _build_shot_maps(our, opponent_tracked):
    try:
        from core.charts import generate_shot_map
    except Exception:
        return {
            "has_data": False,
            "our_team": None,
            "opponent_team": None,
            "our_players": [],
            "opponent_players": [],
        }

    def generate_map(shots):
        return generate_shot_map(shots, theme="light")

    our_team = _team_map_card(
        our.get("all_shots") or [], our.get("team_zones") or {}, generate_map
    )
    opponent_team = _team_map_card(
        opponent_tracked.get("all_shots") or [],
        opponent_tracked.get("zone_profile") or {},
        generate_map,
    )
    our_players = _map_player_cards(
        our.get("players") or [], generate_map
    )
    opponent_players = _map_player_cards(
        opponent_tracked.get("players") or [], generate_map
    )
    return {
        "has_data": bool(our_team or opponent_team or our_players
                         or opponent_players),
        "our_team": our_team,
        "opponent_team": opponent_team,
        "our_players": our_players,
        "opponent_players": opponent_players,
    }


def build_game_prep(opponent, team_id, limit=DEFAULT_RECENT_GAMES,
                    scout_limit=DEFAULT_SCOUT_LIMIT):
    """Build the template context for the game preparation PDF.

    Args:
        opponent: Opponent name (case-insensitive exact match locally; exact
            normalized match against FIP/PlayBasket sidecar team names).
        team_id: Owning team id; every local query is scoped to it.
        limit: Number of recent team games used for player profiles (1..40).
        scout_limit: Number of recent head-to-head meetings for scout summary.

    Returns:
        Dict ready to unpack into ``game_prep_pdf.html``.
    """
    recent_limit = _clamp_limit(limit)
    scout_limit = _clamp_limit(
        scout_limit, default=DEFAULT_SCOUT_LIMIT, maximum=20
    )
    name = (opponent or "").strip()
    scout = build_scout(name, team_id, scout_limit)
    external = _collect_external_context(name)
    our = _collect_our_profiles(team_id, recent_limit)
    opponent_tracked = _collect_opponent_tracked(name, team_id, recent_limit)
    display_name = (
        scout.get("opponent")
        or (external.get("team_name") if external else None)
        or name
    )
    sources = _build_sources(external, our, opponent_tracked)
    notes = _build_notes(external, our, opponent_tracked, scout, display_name)
    shot_maps = _build_shot_maps(our, opponent_tracked)
    return {
        "opponent": display_name,
        "team_id": team_id,
        "limit": recent_limit,
        "scout": scout,
        "external": external,
        "our": our,
        "opponent_tracked": opponent_tracked,
        "shot_maps": shot_maps,
        "sources": sources,
        "notes": notes,
        "methodology": {
            "complete_min_dimensions": COMPLETE_MIN_DIMENSIONS,
            "dimensions": [
                {"label": label, "key": key, "threshold": threshold}
                for label, key, threshold in COMPLETE_DIMENSIONS
            ],
            "shooter_min_3pa_pg": SHOOTER_MIN_3PA_PG,
            "shooter_min_3pa_rate": SHOOTER_MIN_3PA_RATE,
            "shooter_min_3pm_pg": SHOOTER_MIN_3PM_PG,
            "min_zone_attempts": MIN_ZONE_ATTEMPTS,
            "hot_zone_delta": HOT_ZONE_DELTA,
            "zone_values": DEFAULT_ZONE_VALUES,
        },
        "generated_at": datetime.now().strftime("%B %d, %Y"),
    }
