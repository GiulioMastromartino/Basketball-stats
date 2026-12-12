import json

from sqlalchemy import case, func

from core.models import GameEvent, Play, ShotEvent, db


SHOT_TYPES = ("2pt", "3pt")
SUMMARY_EVENT_TYPES = ("SHOT_2PT", "SHOT_3PT", "TURNOVER", "FT", "FT_MADE", "FT_MISS")


def _safe_pct(numerator, denominator):
    return round((numerator / denominator) * 100, 1) if denominator and denominator > 0 else 0.0


def _parse_detail(detail):
    if detail is None:
        return {}
    if isinstance(detail, dict):
        return detail
    if isinstance(detail, str):
        try:
            parsed = json.loads(detail)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
    return {}


def _calc_metrics(shot_attempts, made_shots, points, turnovers, three_made):
    shot_attempts = shot_attempts or 0
    made_shots = made_shots or 0
    points = points or 0
    turnovers = turnovers or 0
    three_made = three_made or 0

    possessions = shot_attempts + turnovers
    return {
        "possessions": possessions,
        "ppp": round((points / possessions), 2) if possessions > 0 else 0.0,
        "tov_pct": _safe_pct(turnovers, possessions),
        "score_pct": _safe_pct(made_shots, possessions),
        "fg_pct": _safe_pct(made_shots, shot_attempts),
        "efg_pct": (
            round(((made_shots + 0.5 * three_made) / shot_attempts) * 100, 1)
            if shot_attempts > 0
            else 0.0
        ),
    }


def _resolve_analytics_team_id(game_id, team_id=None):
    """Resolve the owning team for analytics scoping without breaking callers.

    Explicit team_id wins; otherwise derive it from Game.team_id so legacy
    callers passing only (game_id, play_type) still get tenant-scoped
    results. Returns None when the game is missing/has no team (tests that
    predate multi-tenancy) — callers then resolve to an empty play map.
    """
    if team_id is not None:
        return team_id
    try:
        from core.models import Game

        game = Game.query.filter_by(id=game_id).first()
        team = getattr(game, "team_id", None)
        return team if team is not None else None
    except Exception:
        return None


def _play_map(play_type, team_id=None):
    # Tenant-scoped when team_id is known. When the team cannot be resolved
    # there is no safe scope, so return an empty map rather than leaking
    # cross-team Plays into stats (fail closed).
    if team_id is None:
        return {}
    plays = Play.query.filter_by(play_type=play_type, team_id=team_id).all()
    return {play.id: play for play in plays}


def _legacy_shot_stats(game_id, play_ids):
    return (
        db.session.query(
            ShotEvent.play_id,
            func.count(ShotEvent.id).label("shot_attempts"),
            func.sum(case((ShotEvent.result == "made", 1), else_=0)).label("made_shots"),
            func.sum(ShotEvent.points).label("points_scored"),
            func.sum(case((ShotEvent.shot_type == "3pt", 1), else_=0)).label("three_attempts"),
            func.sum(
                case(
                    ((ShotEvent.shot_type == "3pt") & (ShotEvent.result == "made"), 1),
                    else_=0,
                )
            ).label("three_made"),
        )
        .filter(
            ShotEvent.game_id == game_id,
            ShotEvent.play_id.in_(play_ids),
            ShotEvent.shot_type.in_(SHOT_TYPES),
        )
        .group_by(ShotEvent.play_id)
        .all()
    )


def _legacy_turnover_stats(game_id, play_ids):
    return (
        db.session.query(GameEvent.play_id, func.count(GameEvent.id).label("turnovers"))
        .filter(
            GameEvent.game_id == game_id,
            GameEvent.play_id.in_(play_ids),
            GameEvent.event_type == "TURNOVER",
        )
        .group_by(GameEvent.play_id)
        .all()
    )


def _legacy_player_shot_stats(game_id, play_ids):
    return (
        db.session.query(
            ShotEvent.play_id,
            ShotEvent.player_name,
            func.count(ShotEvent.id).label("shot_attempts"),
            func.sum(case((ShotEvent.result == "made", 1), else_=0)).label("made_shots"),
            func.sum(ShotEvent.points).label("points_scored"),
            func.sum(
                case(
                    ((ShotEvent.shot_type == "3pt") & (ShotEvent.result == "made"), 1),
                    else_=0,
                )
            ).label("three_made"),
        )
        .filter(
            ShotEvent.game_id == game_id,
            ShotEvent.play_id.in_(play_ids),
            ShotEvent.shot_type.in_(SHOT_TYPES),
        )
        .group_by(ShotEvent.play_id, ShotEvent.player_name)
        .all()
    )


def _legacy_player_turnover_stats(game_id, play_ids):
    return (
        db.session.query(
            GameEvent.play_id,
            GameEvent.player_name,
            func.count(GameEvent.id).label("turnovers"),
        )
        .filter(
            GameEvent.game_id == game_id,
            GameEvent.play_id.in_(play_ids),
            GameEvent.event_type == "TURNOVER",
        )
        .group_by(GameEvent.play_id, GameEvent.player_name)
        .all()
    )


def get_play_stats(game_id, play_type="Offense", team_id=None):
    play_map = _play_map(play_type, team_id=_resolve_analytics_team_id(game_id, team_id))
    if not play_map:
        return []

    stats_by_play = {
        play_id: {
            "id": play_id,
            "name": play.name,
            "shot_attempts": 0,
            "made_shots": 0,
            "points": 0,
            "turnovers": 0,
            "three_made": 0,
        }
        for play_id, play in play_map.items()
    }

    for row in _legacy_shot_stats(game_id, list(play_map.keys())):
        stats_by_play[row.play_id]["shot_attempts"] = int(row.shot_attempts or 0)
        stats_by_play[row.play_id]["made_shots"] = int(row.made_shots or 0)
        stats_by_play[row.play_id]["points"] = int(row.points_scored or 0)
        stats_by_play[row.play_id]["three_made"] = int(row.three_made or 0)

    for row in _legacy_turnover_stats(game_id, list(play_map.keys())):
        stats_by_play[row.play_id]["turnovers"] = int(row.turnovers or 0)

    final_stats = []
    for play_id, payload in stats_by_play.items():
        metrics = _calc_metrics(
            payload["shot_attempts"],
            payload["made_shots"],
            payload["points"],
            payload["turnovers"],
            payload["three_made"],
        )
        if metrics["possessions"] == 0:
            continue
        final_stats.append(
            {
                "id": play_id,
                "name": payload["name"],
                "possessions": metrics["possessions"],
                "points": payload["points"],
                "ppp": metrics["ppp"],
                "turnovers": payload["turnovers"],
                "tov_pct": metrics["tov_pct"],
                "score_pct": metrics["score_pct"],
                "made_shots": payload["made_shots"],
                "shot_attempts": payload["shot_attempts"],
                "fg_pct": metrics["fg_pct"],
                "efg_pct": metrics["efg_pct"],
            }
        )

    final_stats.sort(key=lambda row: row["possessions"], reverse=True)
    return final_stats


def get_play_player_stats(game_id: int, play_type: str = "Offense", team_id=None):
    play_map = _play_map(play_type, team_id=_resolve_analytics_team_id(game_id, team_id))
    if not play_map:
        return []

    data = {}

    def ensure(play_id, player_name):
        if play_id not in play_map:
            return None
        if play_id not in data:
            data[play_id] = {"id": play_id, "name": play_map[play_id].name, "players": {}}
        if player_name not in data[play_id]["players"]:
            data[play_id]["players"][player_name] = {
                "player_name": player_name,
                "shot_attempts": 0,
                "made_shots": 0,
                "points": 0,
                "turnovers": 0,
                "three_made": 0,
            }
        return data[play_id]["players"][player_name]

    for row in _legacy_player_shot_stats(game_id, list(play_map.keys())):
        entry = ensure(row.play_id, row.player_name or "Unknown")
        if not entry:
            continue
        entry["shot_attempts"] = int(row.shot_attempts or 0)
        entry["made_shots"] = int(row.made_shots or 0)
        entry["points"] = int(row.points_scored or 0)
        entry["three_made"] = int(row.three_made or 0)

    for row in _legacy_player_turnover_stats(game_id, list(play_map.keys())):
        entry = ensure(row.play_id, row.player_name or "Unknown")
        if not entry:
            continue
        entry["turnovers"] = int(row.turnovers or 0)

    plays_out = []
    for play_id, play_block in data.items():
        players_out = []
        for player_name, payload in play_block["players"].items():
            metrics = _calc_metrics(
                payload["shot_attempts"],
                payload["made_shots"],
                payload["points"],
                payload["turnovers"],
                payload["three_made"],
            )
            if metrics["possessions"] == 0:
                continue
            players_out.append(
                {
                    "player_name": player_name,
                    "possessions": metrics["possessions"],
                    "points": payload["points"],
                    "ppp": metrics["ppp"],
                    "turnovers": payload["turnovers"],
                    "tov_pct": metrics["tov_pct"],
                    "shot_attempts": payload["shot_attempts"],
                    "made_shots": payload["made_shots"],
                    "fg_pct": metrics["fg_pct"],
                    "efg_pct": metrics["efg_pct"],
                }
            )

        if players_out:
            players_out.sort(key=lambda row: row["possessions"], reverse=True)
            plays_out.append({"id": play_block["id"], "name": play_block["name"], "players": players_out})

    plays_out.sort(key=lambda row: sum(player["possessions"] for player in row["players"]), reverse=True)
    return plays_out


def get_player_play_stats(game_id: int, play_type: str = "Offense", team_id=None):
    by_play = get_play_player_stats(game_id, play_type=play_type, team_id=team_id)
    player_map = {}

    for play in by_play:
        for player in play["players"]:
            player_row = player_map.setdefault(player["player_name"], {"player_name": player["player_name"], "plays": []})
            player_row["plays"].append(
                {
                    "id": play["id"],
                    "name": play["name"],
                    "possessions": player["possessions"],
                    "points": player["points"],
                    "ppp": player["ppp"],
                    "turnovers": player["turnovers"],
                    "tov_pct": player["tov_pct"],
                    "fg_pct": player["fg_pct"],
                    "efg_pct": player["efg_pct"],
                }
            )

    result = list(player_map.values())
    for player in result:
        player["plays"].sort(key=lambda row: row["possessions"], reverse=True)
    result.sort(key=lambda row: sum(play["possessions"] for play in row["plays"]), reverse=True)
    return result


def _summary_bucket():
    return {
        "possessions": set(),
        "score_possessions": set(),
        "points": 0,
        "turnovers": 0,
        "shot_attempts": 0,
        "made_shots": 0,
        "three_made": 0,
        "estimated_possessions": False,
    }


def _summary_finalize(name, payload, estimated=False, entity_id=None):
    possessions = len(payload["possessions"])
    if possessions == 0:
        return None

    row = {
        "name": name,
        "possessions": possessions,
        "points": payload["points"],
        "ppp": round((payload["points"] / possessions), 2),
        "turnovers": payload["turnovers"],
        "tov_pct": _safe_pct(payload["turnovers"], possessions),
        "score_pct": _safe_pct(len(payload["score_possessions"]), possessions),
        "made_shots": payload["made_shots"],
        "shot_attempts": payload["shot_attempts"],
        "fg_pct": _safe_pct(payload["made_shots"], payload["shot_attempts"]),
        "efg_pct": (
            round(((payload["made_shots"] + 0.5 * payload["three_made"]) / payload["shot_attempts"]) * 100, 1)
            if payload["shot_attempts"] > 0
            else 0.0
        ),
        "estimated_possessions": estimated or payload["estimated_possessions"],
    }
    if entity_id is not None:
        row["id"] = entity_id
    return row


def _consume_matching_shot(remaining_index, event):
    """Indexed shot matching.

    remaining_index maps (play_id, player, quarter, shot_type) -> deque of
    shots in ShotEvent.id order, plus (..., result) exact keys. The bucket
    lookup is O(1); removal from the sibling deque is bounded by the shots in
    that one bucket and is guarded, so a desync degrades instead of aborting
    the whole report. Semantics match the legacy exact-then-broad list scans.
    """
    player_name = event.player_name or ""
    expected_type = "3pt" if event.event_type == "SHOT_3PT" else "2pt"
    expected_result = event.shot_attempt if event.shot_attempt in ("made", "missed") else None
    base = (event.play_id, player_name, event.quarter, expected_type)

    if expected_result is not None:
        bucket = remaining_index.get(base + (expected_result,))
        if bucket:
            chosen = bucket.popleft()
            if not bucket:
                del remaining_index[base + (expected_result,)]
            broad = remaining_index.get(base)
            if broad:
                try:
                    broad.remove(chosen)
                except ValueError:
                    pass
                if not broad:
                    del remaining_index[base]
            return chosen
        return None

    bucket = remaining_index.get(base)
    if bucket:
        chosen = bucket.popleft()
        if not bucket:
            del remaining_index[base]
        exact = remaining_index.get(base + (chosen.result,))
        if exact:
            try:
                exact.remove(chosen)
            except ValueError:
                pass
            if not exact:
                del remaining_index[base + (chosen.result,)]
        return chosen
    return None


def _index_remaining_shots(remaining_shots):
    """Group shots by (play, player, quarter, type) preserving id order."""
    from collections import deque

    index = {}
    for shot in remaining_shots:
        base = (shot.play_id, shot.player_name or "", shot.quarter, shot.shot_type)
        index.setdefault(base, deque()).append(shot)
        index.setdefault(base + (shot.result,), deque()).append(shot)
    return index


def _summary_ft_has_outcome(event):
    if event.event_type == "FT_MADE":
        return True
    if event.event_type == "FT_MISS":
        return True
    if event.event_type == "FT":
        detail = _parse_detail(event.detail)
        return int(detail.get("fta", 0) or 0) > 0 or int(detail.get("ftm", 0) or 0) > 0
    return False


def _summary_ft_points(event):
    if event.event_type == "FT_MADE":
        return 1
    if event.event_type == "FT":
        detail = _parse_detail(event.detail)
        return int(detail.get("ftm", 0) or 0)
    return 0


def _summary_fallback(game_id, play_map):
    play_rows = {}
    player_rows = {}

    shot_rows = (
        ShotEvent.query.filter(
            ShotEvent.game_id == game_id,
            ShotEvent.play_id.in_(list(play_map.keys())),
            ShotEvent.shot_type.in_(SHOT_TYPES),
        )
        .order_by(ShotEvent.id.asc())
        .all()
    )
    event_rows = (
        GameEvent.query.filter(
            GameEvent.game_id == game_id,
            GameEvent.play_id.in_(list(play_map.keys())),
            GameEvent.event_type.in_(("TURNOVER", "FT", "FT_MADE", "FT_MISS")),
        )
        .order_by(GameEvent.timestamp.asc(), GameEvent.id.asc())
        .all()
    )

    for shot in shot_rows:
        play_bucket = play_rows.setdefault(shot.play_id, _summary_bucket())
        player_bucket = player_rows.setdefault((shot.play_id, shot.player_name or "Unknown"), _summary_bucket())
        for bucket in (play_bucket, player_bucket):
            bucket["estimated_possessions"] = True
            bucket["possessions"].add(("shot", shot.id))
            bucket["shot_attempts"] += 1
            if shot.result == "made":
                bucket["made_shots"] += 1
                bucket["points"] += int(shot.points or 0)
                bucket["score_possessions"].add(("shot", shot.id))
                if shot.shot_type == "3pt":
                    bucket["three_made"] += 1

    for event in event_rows:
        if event.event_type.startswith("FT") and not _summary_ft_has_outcome(event):
            continue
        play_bucket = play_rows.setdefault(event.play_id, _summary_bucket())
        player_bucket = player_rows.setdefault((event.play_id, event.player_name or "Unknown"), _summary_bucket())
        identity = ("event", event.id)
        points = _summary_ft_points(event)
        for bucket in (play_bucket, player_bucket):
            bucket["estimated_possessions"] = True
            bucket["possessions"].add(identity)
            if event.event_type == "TURNOVER":
                bucket["turnovers"] += 1
            else:
                bucket["points"] += points
                if points > 0:
                    bucket["score_possessions"].add(identity)

    return play_rows, player_rows


def _collect_summary_play_analysis(game_id, play_type="Offense", team_id=None):
    play_map = _play_map(play_type, team_id=_resolve_analytics_team_id(game_id, team_id))
    if not play_map:
        return {"plays": [], "play_players": [], "player_plays": [], "estimated_possessions": False}

    play_ids = list(play_map.keys())
    relevant_events = (
        GameEvent.query.filter(
            GameEvent.game_id == game_id,
            GameEvent.play_id.in_(play_ids),
            GameEvent.event_type.in_(SUMMARY_EVENT_TYPES),
        )
        .order_by(GameEvent.possession_number.asc(), GameEvent.timestamp.asc(), GameEvent.id.asc())
        .all()
    )
    use_possession_mode = bool(relevant_events) and all(
        event.possession_number is not None for event in relevant_events
    )

    play_rows = {}
    player_rows = {}

    if use_possession_mode:
        remaining_shots = (
            ShotEvent.query.filter(
                ShotEvent.game_id == game_id,
                ShotEvent.play_id.in_(play_ids),
                ShotEvent.shot_type.in_(SHOT_TYPES),
            )
            .order_by(ShotEvent.id.asc())
            .all()
        )
        remaining_index = _index_remaining_shots(remaining_shots)

        for event in relevant_events:
            possession_number = event.possession_number
            player_name = event.player_name or "Unknown"
            play_bucket = play_rows.setdefault(event.play_id, _summary_bucket())
            player_bucket = player_rows.setdefault((event.play_id, player_name), _summary_bucket())

            if event.event_type in ("SHOT_2PT", "SHOT_3PT"):
                matched_shot = _consume_matching_shot(remaining_index, event)
                if not matched_shot:
                    continue
                for bucket in (play_bucket, player_bucket):
                    bucket["possessions"].add(possession_number)
                    bucket["shot_attempts"] += 1
                    if matched_shot.result == "made":
                        bucket["made_shots"] += 1
                        bucket["points"] += int(matched_shot.points or 0)
                        bucket["score_possessions"].add(possession_number)
                        if matched_shot.shot_type == "3pt":
                            bucket["three_made"] += 1
            elif event.event_type == "TURNOVER":
                for bucket in (play_bucket, player_bucket):
                    bucket["possessions"].add(possession_number)
                    bucket["turnovers"] += 1
            elif _summary_ft_has_outcome(event):
                points = _summary_ft_points(event)
                for bucket in (play_bucket, player_bucket):
                    bucket["possessions"].add(possession_number)
                    bucket["points"] += points
                    if points > 0:
                        bucket["score_possessions"].add(possession_number)
    else:
        play_rows, player_rows = _summary_fallback(game_id, play_map)

    plays = []
    for play_id, payload in play_rows.items():
        row = _summary_finalize(
            play_map[play_id].name,
            payload,
            estimated=not use_possession_mode,
            entity_id=play_id,
        )
        if row:
            plays.append(row)
    plays.sort(key=lambda row: row["possessions"], reverse=True)

    play_players = []
    for play_id, play in play_map.items():
        players = []
        for (player_play_id, player_name), payload in player_rows.items():
            if player_play_id != play_id:
                continue
            row = _summary_finalize(player_name, payload, estimated=not use_possession_mode)
            if row:
                row["player_name"] = row.pop("name")
                players.append(row)
        if players:
            players.sort(key=lambda row: row["possessions"], reverse=True)
            play_players.append(
                {
                    "id": play_id,
                    "name": play.name,
                    "players": players,
                    "estimated_possessions": not use_possession_mode,
                }
            )
    play_players.sort(key=lambda row: sum(player["possessions"] for player in row["players"]), reverse=True)

    player_map = {}
    for play in play_players:
        for player in play["players"]:
            player_row = player_map.setdefault(player["player_name"], {"player_name": player["player_name"], "plays": []})
            player_row["plays"].append(
                {
                    "id": play["id"],
                    "name": play["name"],
                    "possessions": player["possessions"],
                    "points": player["points"],
                    "ppp": player["ppp"],
                    "turnovers": player["turnovers"],
                    "tov_pct": player["tov_pct"],
                    "fg_pct": player["fg_pct"],
                    "efg_pct": player["efg_pct"],
                    "score_pct": player["score_pct"],
                    "shot_attempts": player["shot_attempts"],
                    "made_shots": player["made_shots"],
                    "estimated_possessions": player["estimated_possessions"],
                }
            )

    player_plays = list(player_map.values())
    for player in player_plays:
        player["plays"].sort(key=lambda row: row["possessions"], reverse=True)
    player_plays.sort(key=lambda row: sum(play["possessions"] for play in row["plays"]), reverse=True)

    return {
        "plays": plays,
        "play_players": play_players,
        "player_plays": player_plays,
        "estimated_possessions": not use_possession_mode,
    }


def get_summary_play_analysis(game_id, play_type="Offense", team_id=None):
    """Single-pass summary analysis (plays, play_players, player_plays).

    Prefer this over the individual getters when more than one slice is
    needed — it runs _collect_summary_play_analysis once instead of N times.
    """
    return _collect_summary_play_analysis(
        game_id, play_type=play_type, team_id=team_id
    )


def get_summary_play_stats(game_id, play_type="Offense", team_id=None):
    return _collect_summary_play_analysis(
        game_id, play_type=play_type, team_id=team_id
    )["plays"]


def get_summary_play_player_stats(game_id: int, play_type: str = "Offense", team_id=None):
    return _collect_summary_play_analysis(game_id, play_type=play_type, team_id=team_id)["play_players"]


def get_summary_player_play_stats(game_id: int, play_type: str = "Offense", team_id=None):
    return _collect_summary_play_analysis(game_id, play_type=play_type, team_id=team_id)["player_plays"]


def get_player_top_plays_by_points(game_id: int, limit: int = 3, play_type: str = "Offense", team_id=None):
    player_plays = get_player_play_stats(game_id, play_type=play_type, team_id=team_id)
    result = {}
    for entry in player_plays:
        plays = sorted(entry["plays"], key=lambda play: (play["points"], play["possessions"]), reverse=True)
        result[entry["player_name"]] = plays[:limit]
    return result


def get_summary_player_top_plays_by_points(game_id: int, limit: int = 3, play_type: str = "Offense", team_id=None):
    player_plays = get_summary_player_play_stats(game_id, play_type=play_type, team_id=team_id)
    result = {}
    for entry in player_plays:
        plays = sorted(entry["plays"], key=lambda play: (play["points"], play["possessions"]), reverse=True)
        result[entry["player_name"]] = plays[:limit]
    return result


def get_untracked_percentages(game_id: int):
    shot_events = (
        db.session.query(
            func.count(GameEvent.id).label("total"),
            func.sum(case((GameEvent.play_id.is_(None), 1), else_=0)).label("untracked"),
        )
        .filter(
            GameEvent.game_id == game_id,
            GameEvent.event_type.in_(("SHOT_2PT", "SHOT_3PT")),
        )
        .first()
    )

    total_shots = int(getattr(shot_events, "total", 0) or 0)
    untracked_shots = int(getattr(shot_events, "untracked", 0) or 0)

    turnover_events = (
        db.session.query(
            func.count(GameEvent.id).label("total"),
            func.sum(case((GameEvent.play_id.is_(None), 1), else_=0)).label("untracked"),
        )
        .filter(GameEvent.game_id == game_id, GameEvent.event_type == "TURNOVER")
        .first()
    )

    total_tov = int(getattr(turnover_events, "total", 0) or 0)
    untracked_tov = int(getattr(turnover_events, "untracked", 0) or 0)
    total_poss = total_shots + total_tov
    untracked_poss = untracked_shots + untracked_tov

    return {
        "untracked_shots_pct": _safe_pct(untracked_shots, total_shots),
        "untracked_turnovers_pct": _safe_pct(untracked_tov, total_tov),
        "untracked_possessions_pct": _safe_pct(untracked_poss, total_poss),
    }
