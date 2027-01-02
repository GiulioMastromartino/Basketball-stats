"""Post-game shot-profile analytics for team and opponent shot events.

Shared by the game detail page and post-game PDFs so opponent shot maps,
three-zone splits, shot diet, and efficiency metrics (eFG%, TS%, PPS) all use
the same definitions as the halftime report:

- Zones use the tracker's half-court geometry: Paint (key), Mid-range, 3PT.
- ``OPP_SCORE`` / ``OPP_MISS`` / ``OPP_SHOT`` events and v2 ``AWAY``
  ``SHOT_*`` / ``FT_*`` events are recognized as opponent attempts.
- Free throws count toward TS% but have no court location and are omitted
  from shot maps.
- Unlocated field-goal attempts count in FG/TS/eFG totals but not in the
  located-only zone rows (mirrors the halftime zone footnote).
"""

from __future__ import annotations

import ast
import json
import math

ZONE_KEYS = ("paint", "mid", "3pt")
ZONE_LABELS = {
    "paint": "Paint",
    "mid": "Mid-range",
    "3pt": "3PT",
}

_OPPONENT_TEAM_VALUES = {
    "AWAY", "OPP", "OPPONENT", "THEM", "OPPONENTS", "B", "2", "GUEST",
}
_OPP_EVENT_TYPES = {"OPP_SCORE", "OPP_MISS", "OPP_SHOT"}

# Canonical / rescue event aliases for field goals and free throws.
_SHOT_EVENT_TYPES = {
    "SHOT_2PT": "2pt",
    "SHOT_3PT": "3pt",
    "2PT": "2pt",
    "3PT": "3pt",
    "2PT_MADE": "2pt",
    "2PT_MISS": "2pt",
    "2PT_MISSED": "2pt",
    "3PT_MADE": "3pt",
    "3PT_MISS": "3pt",
    "3PT_MISSED": "3pt",
    "TWO_PT_MADE": "2pt",
    "TWO_PT_MISS": "2pt",
    "THREE_PT_MADE": "3pt",
    "THREE_PT_MISS": "3pt",
}
_FT_EVENT_TYPES = {
    "FT", "FT_MADE", "FT_MISS", "FTM", "FREE_THROW", "FREE_THROWS",
    "FREE_THROW_MADE", "FREE_THROW_MISS",
}


def _get(entry, *keys, default=None):
    for key in keys:
        value = entry.get(key) if isinstance(entry, dict) else getattr(entry, key, None)
        if value is not None:
            return value
    return default


def _num(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return default
        return int(value)
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return int(number)


def _make_num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _parse_detail(raw):
    if isinstance(raw, dict):
        return raw
    if raw is None or isinstance(raw, bool):
        return {}
    if isinstance(raw, (int, float)):
        number = _make_num(raw)
        return {"points": int(number)} if number is not None else {}
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text or len(text) > 4000:
        return {}
    if text.isdigit():
        return {"points": int(text)}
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
        number = _make_num(parsed)
        return {"points": int(number)} if number is not None else {}
    return {}


def _event_type(entry):
    raw = _get(entry, "event_type", "type", default="")
    if not isinstance(raw, str):
        return ""
    return "_".join(raw.replace("-", " ").strip().upper().split())


def _quarter_number(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        quarter = int(value)
    else:
        text = str(value).strip().upper()
        if text.startswith("Q"):
            text = text[1:]
        try:
            quarter = int(float(text))
        except (TypeError, ValueError):
            return None
    return quarter if 1 <= quarter <= 10 else None


def _entry_quarter(entry):
    return _quarter_number(_get(entry, "quarter", "period"))


def _made_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"made", "make", "m", "true", "yes", "y", "1"}:
            return True
        if text in {"missed", "miss", "false", "no", "n", "0"}:
            return False
    return None


def _event_made(entry, event_type):
    made = _made_value(_get(entry, "shot_attempt", "result", "shot_result"))
    if made is not None:
        return made
    if event_type.endswith("_MADE") or event_type in {"FT_MADE", "FTM"}:
        return True
    if event_type.endswith("_MISS") or event_type.endswith("_MISSED"):
        return False
    return None


def _shot_coords(entry, detail):
    x = _get(entry, "x_loc", "x")
    if x is None:
        x = detail.get("x_loc", detail.get("x"))
    y = _get(entry, "y_loc", "y")
    if y is None:
        y = detail.get("y_loc", detail.get("y"))
    x_num = _make_num(x)
    y_num = _make_num(y)
    if x_num is None or y_num is None:
        return None, None
    if not (0 <= x_num <= 500 and 0 <= y_num <= 470):
        return None, None
    return x_num, y_num


def zone_of(x, y):
    """Classify a court point against the tracker's half-court drawing."""
    if 170 <= x <= 330 and y <= 190:
        return "paint"
    if y <= 140:
        return "3pt" if (x < 30 or x > 470) else "mid"
    return "3pt" if math.hypot(x - 250, y - 140) > 220 else "mid"


def _normalize_shot_type(raw):
    text = str(raw or "").strip().lower()
    if "ft" in text or "free" in text:
        return "ft"
    if "3" in text:
        return "3pt"
    return "2pt"


def _is_opponent_entry(entry, event_type, detail):
    if event_type in _OPP_EVENT_TYPES:
        return True
    team = _get(entry, "team", "side")
    if team is None:
        team = detail.get("team", detail.get("side"))
    if team is None or isinstance(team, bool):
        return False
    return str(team).strip().upper() in _OPPONENT_TEAM_VALUES


def _opponent_player_keys(events):
    """Player names attributed to opponent events (for ShotEvent filtering)."""
    keys = set()
    for entry in events or []:
        event_type = _event_type(entry)
        detail = _parse_detail(_get(entry, "detail", "Detail"))
        if not _is_opponent_entry(entry, event_type, detail):
            continue
        player = _get(entry, "player_name", "player")
        if player is None:
            player = detail.get("player_name") or detail.get("player")
        if player is not None:
            key = str(player).strip().casefold()
            if key:
                keys.add(key)
    return keys


def filter_team_shot_events(shot_events, game_events=None):
    """Drop ShotEvent rows that belong to attributed AWAY players.

    The v2 live API historically wrote a ShotEvent for every shot, including
    opponent AWAY events that share the player_name of their GameEvent.
    """
    shots = list(shot_events or [])
    away_keys = _opponent_player_keys(game_events)
    if not away_keys:
        return shots
    filtered = []
    for shot in shots:
        name = _get(shot, "player_name", "player", default="")
        if str(name or "").strip().casefold() in away_keys:
            continue
        filtered.append(shot)
    return filtered


def opponent_records_from_events(events):
    """Normalize opponent shot/FT rows from DB events or payload dicts."""
    records = []
    for entry in events or []:
        event_type = _event_type(entry)
        raw_detail = _get(entry, "detail", "Detail")
        detail = _parse_detail(raw_detail)
        if not _is_opponent_entry(entry, event_type, detail):
            continue

        is_legacy_opp = event_type in _OPP_EVENT_TYPES
        is_canonical_shot = event_type in _SHOT_EVENT_TYPES
        is_ft_event = event_type in _FT_EVENT_TYPES
        if not (is_legacy_opp or is_canonical_shot or is_ft_event):
            continue

        player = _get(entry, "player_name", "player")
        if player is None:
            player = detail.get("player_name") or detail.get("player")
        player = str(player).strip() if player is not None else ""

        quarter = _entry_quarter(entry)
        if quarter is None:
            quarter = _quarter_number(detail.get("quarter", detail.get("period")))

        if is_legacy_opp:
            shot_type = _normalize_shot_type(
                detail.get("shot_type", detail.get("type", _get(entry, "shot_type")))
            )
            made = _made_value(detail.get("result"))
            if made is None:
                made = _event_made(entry, event_type)
            if made is None:
                if event_type == "OPP_MISS":
                    made = False
                else:
                    made = _num(detail.get("points"), _num(_get(entry, "points"), 0)) > 0
            raw_points = _num(
                detail.get("points"), _num(_get(entry, "points"), 0)
            )
            x_loc, y_loc = _shot_coords(entry, detail)
        elif is_ft_event:
            shot_type = "ft"
            made = _event_made(entry, event_type)
            if made is None:
                made = _made_value(detail.get("result"))
            if made is None:
                made = _num(detail.get("ftm", _get(entry, "points"))) > 0
            raw_points = _num(
                detail.get("points"), _num(_get(entry, "points"), 0)
            )
            if not raw_points and made:
                raw_points = 1
            x_loc, y_loc = None, None
        else:
            shot_type = _normalize_shot_type(
                detail.get("shot_type", _SHOT_EVENT_TYPES[event_type])
            )
            made = _event_made(entry, event_type)
            if made is None:
                made = _made_value(detail.get("result"))
            if made is None:
                made = _num(detail.get("points")) > 0
            raw_points = _num(
                detail.get("points"), _num(_get(entry, "points"), 0)
            )
            x_loc, y_loc = _shot_coords(entry, detail)

        if shot_type == "ft":
            try:
                from core.services.lineup_service import parse_ft_event
                ftm, fta = parse_ft_event(
                    raw_detail if raw_detail is not None else detail,
                    "made" if made else "missed",
                )
            except Exception:
                ftm, fta = (1 if made else 0), 1
            fta = max(0, _num(fta))
            ftm = max(0, min(_num(ftm), fta))
            if fta == 0 and made:
                fta, ftm = 1, 1
            for index in range(fta):
                made_ft = index < ftm
                records.append(
                    {
                        "kind": "ft",
                        "made": made_ft,
                        "shot_type": "ft",
                        "points": 1 if made_ft else 0,
                        "quarter": quarter,
                        "x": None,
                        "y": None,
                        "zone": None,
                        "player_name": player,
                        "result": "made" if made_ft else "missed",
                    }
                )
            continue

        if made:
            fallback = 3 if shot_type == "3pt" else 2
            points = raw_points if raw_points > 0 else fallback
        else:
            points = 0
        zone = zone_of(x_loc, y_loc) if (x_loc is not None and y_loc is not None) else None
        records.append(
            {
                "kind": "fg",
                "made": bool(made),
                "shot_type": shot_type,
                "points": points,
                "quarter": quarter,
                "x": x_loc,
                "y": y_loc,
                "zone": zone,
                "player_name": player,
                "result": "made" if made else "missed",
            }
        )
    return records


def _empty_quarter():
    return {
        "points": 0, "fgm": 0, "fga": 0, "tpm": 0, "tpa": 0,
        "ftm": 0, "fta": 0,
    }


def _pct(made, att):
    return round(made / att * 100, 1) if att else 0.0


def _finalize_profile(profile, totals=None):
    """Compute percentage fields, zone shares and quarter rows."""
    if totals:
        for key in ("points", "fgm", "fga", "tpm", "tpa", "ftm", "fta"):
            if totals.get(key) is not None:
                profile[key] = _num(totals.get(key))
    profile["two_made"] = max(profile["fgm"] - profile["tpm"], 0)
    profile["two_att"] = max(profile["fga"] - profile["tpa"], 0)
    profile["fg_pct"] = _pct(profile["fgm"], profile["fga"])
    profile["two_pct"] = _pct(profile["two_made"], profile["two_att"])
    profile["tp_pct"] = _pct(profile["tpm"], profile["tpa"])
    profile["ft_pct"] = _pct(profile["ftm"], profile["fta"])
    profile["efg_pct"] = (
        round((profile["fgm"] + 0.5 * profile["tpm"]) / profile["fga"] * 100, 1)
        if profile["fga"] else 0.0
    )
    profile["ts_pct"] = (
        round(profile["points"] / (2 * (profile["fga"] + 0.44 * profile["fta"])) * 100, 1)
        if (profile["fga"] + 0.44 * profile["fta"]) > 0 else 0.0
    )
    profile["pps"] = (
        round(profile["points"] / profile["fga"], 2) if profile["fga"] else 0.0
    )
    profile["three_pt_rate_pct"] = _pct(profile["tpa"], profile["fga"])
    profile["ft_rate_pct"] = _pct(profile["fta"], profile["fga"])
    profile["has_data"] = bool(
        profile["fga"] or profile["fta"] or profile["points"]
    )
    profile["has_located"] = bool(profile["located_shots"])

    for zone in ZONE_KEYS:
        bucket = profile["zones"][zone]
        bucket["fg_pct"] = _pct(bucket["made"], bucket["att"])
        bucket["share"] = (
            round(bucket["att"] / profile["fga"] * 100, 1) if profile["fga"] else 0.0
        )
        bucket["share_located"] = (
            round(bucket["att"] / profile["located"] * 100, 1)
            if profile["located"] else 0.0
        )
        bucket["pps"] = (
            round(bucket["points"] / bucket["att"], 2) if bucket["att"] else 0.0
        )
    profile["zone_rows"] = [profile["zones"][zone] for zone in ZONE_KEYS]

    for quarter, bucket in profile["quarters"].items():
        bucket["fg_pct"] = _pct(bucket["fgm"], bucket["fga"])
        bucket["tp_pct"] = _pct(bucket["tpm"], bucket["tpa"])
        bucket["ft_pct"] = _pct(bucket["ftm"], bucket["fta"])
    profile["quarter_rows"] = [
        {
            "quarter": quarter,
            "label": f"Q{quarter}" if quarter <= 4 else f"OT{quarter - 4}",
            **profile["quarters"][quarter],
        }
        for quarter in sorted(profile["quarters"])
    ]
    return profile


def build_shooting_profile(records, totals=None):
    """Build totals, zone splits, shot diet, quarters and located shots."""
    profile = {
        "points": 0, "fgm": 0, "fga": 0, "tpm": 0, "tpa": 0,
        "ftm": 0, "fta": 0,
        "located": 0,
        "zones": {
            zone: {
                "zone": zone,
                "label": ZONE_LABELS[zone],
                "made": 0,
                "att": 0,
                "points": 0,
            }
            for zone in ZONE_KEYS
        },
        "quarters": {quarter: _empty_quarter() for quarter in (1, 2, 3, 4)},
        "located_shots": [],
    }
    for record in records or []:
        quarter = record.get("quarter")
        if quarter is not None:
            bucket = profile["quarters"].setdefault(quarter, _empty_quarter())
        else:
            bucket = None
        kind = record.get("kind", "fg")
        made = bool(record.get("made"))
        points = _num(record.get("points"))
        bucket_points = points
        if kind == "ft":
            profile["fta"] += 1
            if made:
                profile["ftm"] += 1
                if not bucket_points:
                    bucket_points = 1
            else:
                bucket_points = 0
            profile["points"] += bucket_points
            if bucket is not None:
                bucket["fta"] += 1
                if made:
                    bucket["ftm"] += 1
                bucket["points"] += bucket_points
            continue

        shot_type = record.get("shot_type", "2pt")
        is_three = shot_type == "3pt"
        profile["fga"] += 1
        if is_three:
            profile["tpa"] += 1
        if made:
            profile["fgm"] += 1
            if is_three:
                profile["tpm"] += 1
            if points <= 0:
                points = 3 if is_three else 2
            profile["points"] += points
        else:
            points = 0
        if bucket is not None:
            bucket["fga"] += 1
            if is_three:
                bucket["tpa"] += 1
            if made:
                bucket["fgm"] += 1
                if is_three:
                    bucket["tpm"] += 1
            bucket["points"] += points

        x_loc = record.get("x")
        y_loc = record.get("y")
        if x_loc is not None and y_loc is not None:
            zone = record.get("zone") or zone_of(x_loc, y_loc)
            bucket_zone = profile["zones"].setdefault(
                zone,
                {
                    "zone": zone,
                    "label": ZONE_LABELS.get(zone, zone),
                    "made": 0,
                    "att": 0,
                    "points": 0,
                },
            )
            profile["located"] += 1
            bucket_zone["att"] += 1
            if made:
                bucket_zone["made"] += 1
            bucket_zone["points"] += points
            profile["located_shots"].append(
                {
                    "x": x_loc,
                    "y": y_loc,
                    "made": made,
                    "result": "made" if made else "missed",
                    "shot_type": shot_type,
                    "quarter": quarter,
                    "zone": zone,
                    "points": points,
                    "player_name": record.get("player_name") or "",
                }
            )
    return _finalize_profile(profile, totals=totals)


def build_opponent_shot_profile(events):
    """Full opponent shooting profile from GameEvent rows or dict payloads."""
    return build_shooting_profile(opponent_records_from_events(events))


def _team_records_from_shot_events(shot_events):
    records = []
    for shot in shot_events or []:
        raw_type = _get(shot, "shot_type", "type", default="2pt")
        result = _get(shot, "result", default="")
        made = _made_value(result)
        if made is None:
            made = str(_get(shot, "made", default="")).strip().lower() in {
                "true", "1", "yes",
            }
        x_loc = _make_num(_get(shot, "x_loc", "x"))
        y_loc = _make_num(_get(shot, "y_loc", "y"))
        if (
            x_loc is not None and y_loc is not None
            and not (0 <= x_loc <= 500 and 0 <= y_loc <= 470)
        ):
            x_loc, y_loc = None, None
        shot_type = _normalize_shot_type(raw_type)
        records.append(
            {
                "kind": "ft" if shot_type == "ft" else "fg",
                "made": made,
                "shot_type": shot_type,
                "points": _num(_get(shot, "points")),
                "quarter": _quarter_number(_get(shot, "quarter")),
                "x": x_loc,
                "y": y_loc,
                "zone": zone_of(x_loc, y_loc)
                if (x_loc is not None and y_loc is not None) else None,
                "player_name": _get(shot, "player_name", default="") or "",
            }
        )
    return records


def build_team_shot_profile(shot_events, totals=None, game_events=None):
    """Team shot profile from ShotEvent rows; authoritative totals optional.

    When ``game_events`` is supplied, ShotEvent rows attributed to named
    AWAY players from v2 events are excluded so opponent attempts cannot
    pollute the team zone profile.
    """
    team_shots = (
        filter_team_shot_events(shot_events, game_events)
        if game_events is not None else list(shot_events or [])
    )
    return build_shooting_profile(
        _team_records_from_shot_events(team_shots), totals=totals
    )
