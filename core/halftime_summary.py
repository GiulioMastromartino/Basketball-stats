"""Normalize the live halftime payload for the halftime PDF summary.

The payload is built in the browser and is not persisted, so this module is
the single place that decides how tracker data maps to the printable report.
It accepts both tracker generations:

* legacy live tracker (``/live-game``): ``shot_locations`` is the only shot
  source and ``game_events`` carries FT / rebound / foul rows (the legacy
  tracker never emits ``SHOT_2PT`` / ``SHOT_3PT`` rows);
* v2 / saved-game style: canonical event rows (``SHOT_2PT``, ``FT_MADE``,
  ``ASSIST``, ``REBOUND`` ...) are present and ``shot_locations`` may be
  missing.

Every value is coerced before use: a malformed payload must never take the
PDF endpoint down with a 500.
"""

import ast
import json
import math

from core.utils import calculate_efg_percent, parse_minutes

_QUARTERS = (1, 2)

_OPPONENT_TEAM_VALUES = {"AWAY", "OPP", "OPPONENT", "THEM", "OPPONENTS"}

_QUARTER_KEYS = (
    "pts",
    "fgm",
    "fga",
    "tpm",
    "tpa",
    "ftm",
    "fta",
    "tov",
    "pf",
    "reb",
    "ast",
    "stl",
    "blk",
)

# Event aliases that represent a field-goal attempt. Canonical rows use
# SHOT_2PT / SHOT_3PT; a few import/rescue shapes carry the made/missed
# suffix instead.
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
    "FT",
    "FT_MADE",
    "FT_MISS",
    "FTM",
    "FREE_THROW",
    "FREE_THROWS",
    "FREE_THROW_MADE",
    "FREE_THROW_MISS",
}

_ASSIST_EVENT_TYPES = {"ASSIST", "AST"}

_REBOUND_EVENT_TYPES = {
    "REBOUND",
    "REBOUND_OFFENSIVE",
    "REBOUND_DEFENSIVE",
    "REBOUND_TEAM",
    "OREB",
    "DREB",
    "OFFENSIVE_REBOUND",
    "DEFENSIVE_REBOUND",
}

_STEAL_EVENT_TYPES = {"STEAL", "STL"}

_BLOCK_EVENT_TYPES = {"BLOCK", "BLK"}

_TURNOVER_EVENT_TYPES = {"TURNOVER", "TOV"}

_FOUL_EVENT_TYPES = {
    "FOUL",
    "FOUL_PERSONAL",
    "PERSONAL_FOUL",
    "TECH_FOUL",
    "TECHNICAL_FOUL",
    "FOUL_TECHNICAL",
    "FLAGRANT_FOUL",
    "FOUL_FLAGRANT",
}


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _is_opponent_entry(entry):
    """True only when an entry is explicitly tagged as the opponent's."""
    team = entry.get("team", entry.get("side"))
    return (
        isinstance(team, str)
        and team.strip().upper() in _OPPONENT_TEAM_VALUES
    )


def _num(value, default=0):
    """Best-effort integer coercion that never raises."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(text)
    except (TypeError, ValueError):
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return default


def _parse_detail(detail):
    """Parse an event detail that may be a dict, JSON text or Python repr."""
    if isinstance(detail, dict):
        return detail
    if detail is None or isinstance(detail, bool):
        return {}
    if isinstance(detail, (int, float)):
        return {"points": _num(detail)}
    if not isinstance(detail, str):
        return {}

    text = detail.strip()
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


def _quarter_number(value):
    """Return 1/2 for a quarter-like value, None otherwise."""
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
    return quarter if quarter in _QUARTERS else None


def _event_type(event):
    raw = event.get("event_type") or event.get("type") or ""
    if not isinstance(raw, str):
        return ""
    return "_".join(raw.replace("-", " ").strip().upper().split())


def _entry_quarter(entry):
    quarter = entry.get("quarter")
    if quarter is None:
        quarter = entry.get("period")
    return _quarter_number(quarter)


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


def _event_made(event, event_type):
    raw = event.get("shot_attempt")
    if raw is None:
        raw = event.get("result")
    if raw is None:
        raw = event.get("shot_result")
    made = _made_value(raw)
    if made is not None:
        return made
    if event_type.endswith("_MADE") or event_type.endswith("_MADE_"):
        return True
    if event_type.endswith("_MISS") or event_type.endswith("_MISSED"):
        return False
    detail = _parse_detail(event.get("detail", event.get("Detail")))
    return _made_value(detail.get("result")) is True


def _is_free_throw_entry(entry):
    """True for a free-throw shot row (not a field-goal attempt)."""
    if not isinstance(entry, dict):
        return False
    raw = entry.get("shot_type")
    if raw is None:
        raw = entry.get("type")
    if raw is None:
        detail = _parse_detail(entry.get("detail", entry.get("Detail")))
        raw = detail.get("shot_type", detail.get("type"))
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return (
        text in {"ft", "free_throw", "free_throws", "freethrow", "freethrows"}
        or text.startswith("ft_")
        or text.startswith("free")
    )


def _canonical_shot_is_complete(event, event_type, merged=None):
    """Whether a canonical SHOT_* event carries real shot data.

    The legacy tracker also emits ``SHOT_*`` rows when a play is selected,
    but those are play annotations: no made/missed outcome and no court
    coordinates. They must not replace ``shot_locations`` or ``shot_events``.
    """
    if event_type.endswith(("_MADE", "_MISS", "_MISSED")):
        return True
    for key in ("shot_attempt", "result", "shot_result", "made"):
        raw = event.get(key)
        if raw is not None and _made_value(raw) is not None:
            return True
    detail = _parse_detail(event.get("detail", event.get("Detail")))
    if _made_value(detail.get("result")) is not None:
        return True
    for source in (event, detail, merged or {}):
        if not isinstance(source, dict):
            continue
        for key in ("x_loc", "y_loc", "x", "y", "nx", "ny"):
            if source.get(key) is not None:
                return True
    return False


def _shot_type(shot):
    raw = shot.get("type", shot.get("shot_type", ""))
    if isinstance(raw, str):
        text = raw.strip().lower()
        if "3" in text:
            return "3pt"
        if "2" in text:
            return "2pt"
    return "3pt" if _num(shot.get("points")) == 3 else "2pt"


def _shot_made(shot):
    raw = shot.get("result")
    if raw is None:
        raw = shot.get("made")
    made = _made_value(raw)
    if made is not None:
        return made
    return _num(shot.get("points")) > 0


def _ft_counts(event_type, detail, event):
    ftm = detail.get("ftm")
    fta = detail.get("fta")

    if ftm is None and "points" in detail:
        ftm = detail.get("points")

    if ftm is None:
        made = _event_made(event, event_type)
        if event_type in {"FT_MADE", "FTM", "FREE_THROW_MADE"}:
            made = True
        elif event_type in {"FT_MISS", "FREE_THROW_MISS"}:
            made = False
        if made is not None:
            ftm = 1 if made else 0

    ftm = max(0, _num(ftm))
    if fta is None:
        # A single FT event implies one attempt; a legacy FT trip always
        # carries both ftm and fta, so only fall back for one-shot rows.
        fta = max(ftm, 1) if event_type in {
            "FT_MADE", "FTM", "FT_MISS", "FREE_THROW_MADE", "FREE_THROW_MISS"
        } else ftm
    return ftm, max(ftm, _num(fta))


def _blank_quarter():
    return {key: 0 for key in _QUARTER_KEYS}


def _build_quarterly_stats(game_events, shot_locations, shot_events=None):
    """Build Q1/Q2 team totals from whichever shot source the payload has."""
    quarterly = {str(quarter): _blank_quarter() for quarter in _QUARTERS}

    events = game_events if isinstance(game_events, list) else []
    events = [
        event for event in events
        if isinstance(event, dict) and not _is_opponent_entry(event)
    ]
    raw_shots = shot_locations
    if not isinstance(raw_shots, list) or not raw_shots:
        raw_shots = shot_events
    shots = raw_shots if isinstance(raw_shots, list) else []
    shots = [
        shot for shot in shots
        if isinstance(shot, dict)
        and not _is_opponent_entry(shot)
        and not _is_free_throw_entry(shot)
    ]

    shot_events = []
    for event in events:
        quarter = _entry_quarter(event)
        if quarter is None:
            continue
        event_type = _event_type(event)
        shot_type = _SHOT_EVENT_TYPES.get(event_type)
        if shot_type and _canonical_shot_is_complete(event, event_type):
            shot_events.append((quarter, event, shot_type, event_type))

    # Prefer shot events when present: the v2/saved-game payload carries the
    # complete shot log there. The legacy tracker has no SHOT_* rows at all,
    # so its shot_locations array is the only field-goal source.
    if shot_events:
        for quarter, event, shot_type, event_type in shot_events:
            bucket = quarterly[str(quarter)]
            bucket["fga"] += 1
            if shot_type == "3pt":
                bucket["tpa"] += 1
            if _event_made(event, event_type):
                bucket["fgm"] += 1
                if shot_type == "3pt":
                    bucket["tpm"] += 1
                bucket["pts"] += 3 if shot_type == "3pt" else 2
    else:
        for shot in shots:
            quarter = _entry_quarter(shot)
            if quarter is None:
                continue
            bucket = quarterly[str(quarter)]
            shot_type = _shot_type(shot)
            bucket["fga"] += 1
            if shot_type == "3pt":
                bucket["tpa"] += 1
            if _shot_made(shot):
                bucket["fgm"] += 1
                if shot_type == "3pt":
                    bucket["tpm"] += 1
                points = _num(shot.get("points"))
                bucket["pts"] += (
                    points if points > 0 else (3 if shot_type == "3pt" else 2)
                )

    # Assists live on shot_locations in the legacy payload and as dedicated
    # ASSIST rows in newer payloads. Use one source, never both.
    has_assist_events = any(
        _entry_quarter(event) is not None
        and _event_type(event) in _ASSIST_EVENT_TYPES
        for event in events
    )
    if not has_assist_events:
        for shot in shots:
            quarter = _entry_quarter(shot)
            if quarter is None or not _shot_made(shot):
                continue
            if shot.get("assister") or shot.get("assist"):
                quarterly[str(quarter)]["ast"] += 1

    for event in events:
        quarter = _entry_quarter(event)
        if quarter is None:
            continue
        event_type = _event_type(event)
        if event_type in _SHOT_EVENT_TYPES:
            continue

        detail = _parse_detail(event.get("detail", event.get("Detail")))
        bucket = quarterly[str(quarter)]

        if event_type in _FT_EVENT_TYPES:
            ftm, fta = _ft_counts(event_type, detail, event)
            bucket["ftm"] += ftm
            bucket["fta"] += fta
            bucket["pts"] += ftm
        elif event_type in _ASSIST_EVENT_TYPES:
            bucket["ast"] += 1
        elif event_type in _REBOUND_EVENT_TYPES:
            bucket["reb"] += 1
        elif event_type in _STEAL_EVENT_TYPES:
            bucket["stl"] += 1
        elif event_type in _BLOCK_EVENT_TYPES:
            bucket["blk"] += 1
        elif event_type in _TURNOVER_EVENT_TYPES:
            bucket["tov"] += 1

        # Some payloads annotate any event with the foul it caused.
        pf_increment = _num(detail.get("pf"))
        if pf_increment:
            bucket["pf"] += pf_increment
        elif event_type in _FOUL_EVENT_TYPES:
            bucket["pf"] += 1

    return quarterly


def _minutes_to_seconds(row):
    for key in ("minutes_seconds", "total_seconds", "seconds"):
        if row.get(key) is not None:
            return max(0, _num(row.get(key)))

    raw = row.get("minutes")
    if raw is None:
        raw = row.get("display_minutes")
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw) * 60)

    text = str(raw).strip()
    if not text:
        return 0
    if ":" in text:
        return max(0, int(round(parse_minutes(text) * 60)))
    return max(0, _num(text) * 60)


def _quarter_seconds(quarter_minutes, quarter):
    for key, value in _as_dict(quarter_minutes).items():
        if _quarter_number(key) == quarter:
            if isinstance(value, str) and ":" in value:
                return max(0, int(round(parse_minutes(value) * 60)))
            return max(0, _num(value))
    return 0


def _build_player_stats(player_stats_raw):
    stats = []
    for player_name, player_row in _as_dict(player_stats_raw).items():
        row = _as_dict(player_row)

        fgm = _num(row.get("fgm"))
        fga = _num(row.get("fga"))
        tpm = _num(row.get("tpm"))
        tpa = _num(row.get("tpa"))
        ftm = _num(row.get("ftm"))
        fta = _num(row.get("fta"))
        oreb = _num(row.get("oreb"))
        dreb = _num(row.get("dreb"))
        ast = _num(row.get("ast"))
        stl = _num(row.get("stl"))
        blk = _num(row.get("blk"))
        tov = _num(row.get("tov"))
        pf = _num(row.get("pf"))
        plus_minus = _num(row.get("plus_minus"))

        points = row.get("points")
        if points in (None, ""):
            points = (max(0, fgm - tpm) * 2) + (tpm * 3) + ftm
        points = _num(points)

        reb_raw = row.get("reb")
        reb = oreb + dreb if reb_raw in (None, "") else _num(reb_raw)

        two_pt_made = max(0, fgm - tpm)
        two_pt_att = max(0, fga - tpa)

        stats.append(
            {
                "player_name": str(player_name),
                "minutes": _format_seconds(_minutes_to_seconds(row)),
                "q1_minutes": _format_seconds(
                    _quarter_seconds(row.get("quarter_minutes"), 1)
                ),
                "q2_minutes": _format_seconds(
                    _quarter_seconds(row.get("quarter_minutes"), 2)
                ),
                "points": points,
                "reb": reb,
                "oreb": oreb,
                "dreb": dreb,
                "ast": ast,
                "stl": stl,
                "blk": blk,
                "tov": tov,
                "pf": pf,
                "fgm": fgm,
                "fga": fga,
                "fg_percent": (fgm / fga * 100) if fga > 0 else 0,
                "tpm": tpm,
                "tpa": tpa,
                "tp_percent": (tpm / tpa * 100) if tpa > 0 else 0,
                "ftm": ftm,
                "fta": fta,
                "ft_percent": (ftm / fta * 100) if fta > 0 else 0,
                "two_pt_made": two_pt_made,
                "two_pt_att": two_pt_att,
                "two_pt_pct": (
                    two_pt_made / two_pt_att * 100 if two_pt_att > 0 else 0
                ),
                "efg_pct": calculate_efg_percent(fgm, tpm, fga),
                "plus_minus": plus_minus,
                "eff": (
                    points
                    + reb
                    + ast
                    + stl
                    + blk
                    - ((fga - fgm) + (fta - ftm) + tov)
                ),
            }
        )

    stats.sort(key=lambda row: (-row["points"], row["player_name"].lower()))
    return stats


def _format_seconds(total_seconds):
    total_seconds = max(0, _num(total_seconds))
    return f"{total_seconds // 60}:{total_seconds % 60:02d}"


def _build_team_aggregates(stats):
    total_fgm = sum(row["fgm"] for row in stats)
    total_fga = sum(row["fga"] for row in stats)
    total_tpm = sum(row["tpm"] for row in stats)
    total_tpa = sum(row["tpa"] for row in stats)
    total_ftm = sum(row["ftm"] for row in stats)
    total_fta = sum(row["fta"] for row in stats)
    total_two_pt_made = sum(row["two_pt_made"] for row in stats)
    total_two_pt_att = sum(row["two_pt_att"] for row in stats)

    return {
        "fg_pct": (total_fgm / total_fga * 100) if total_fga > 0 else 0,
        "tp_pct": (total_tpm / total_tpa * 100) if total_tpa > 0 else 0,
        "ft_pct": (total_ftm / total_fta * 100) if total_fta > 0 else 0,
        "two_pt_pct": (
            total_two_pt_made / total_two_pt_att * 100
            if total_two_pt_att > 0
            else 0
        ),
    }


def _build_top_performers(stats):
    if not stats:
        return {}
    return {
        "points": max(stats, key=lambda row: row["points"]),
        "efficiency": max(stats, key=lambda row: row["eff"]),
        "rebounds": max(stats, key=lambda row: row["reb"]),
    }


def _shot_coords(entry):
    """Return (x, y) in the 500x470 half-court SVG space, or None."""
    x = entry.get("x_loc", entry.get("x"))
    y = entry.get("y_loc", entry.get("y"))
    if x is None or y is None:
        return None
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if not (0 <= x <= 500 and 0 <= y <= 470):
        return None
    return x, y


def _zone_of(x, y):
    """Classify a court point against the tracker's half-court drawing.

    Paint = the key rectangle; 3pt = outside the drawn arc (corner strips
    above y=140, beyond radius 220 from (250,140) below it); everything
    else inside the arc is mid-range.
    """
    if 170 <= x <= 330 and y <= 190:
        return "paint"
    if y <= 140:
        return "3pt" if (x < 30 or x > 470) else "mid"
    return "3pt" if math.hypot(x - 250, y - 140) > 220 else "mid"


def _map_shot(entry, made, shot_type, quarter, player=None):
    coords = _shot_coords(entry)
    shot = {
        "made": bool(made),
        "type": shot_type,
        "quarter": quarter,
        "player": player or "",
        "x": None,
        "y": None,
        "zone": None,
    }
    if coords:
        shot["x"], shot["y"] = coords
        shot["zone"] = _zone_of(*coords)
    return shot


def _build_shot_maps(data):
    """Collect located + unlocated field-goal attempts for both teams.

    Our shots come from ``shot_locations`` (legacy tracker), ``shot_events``
    (rescue/DB export) or canonical ``SHOT_*`` rows; opponent shots from
    ``OPP_SCORE`` / ``OPP_MISS`` rows. Only Q1/Q2 belong in a halftime report.
    """
    team_shots = []
    opp_shots = []
    canonical_shots = []

    events = data.get("game_events")
    events = events if isinstance(events, list) else []
    for event in events:
        if not isinstance(event, dict):
            continue
        quarter = _entry_quarter(event)
        if quarter is None:
            continue
        event_type = _event_type(event)
        detail = _parse_detail(event.get("detail", event.get("Detail")))
        merged = dict(detail)
        for key in ("x_loc", "y_loc", "x", "y", "result", "shot_type", "points"):
            if event.get(key) is not None:
                merged.setdefault(key, event.get(key))

        if (
            event_type in _SHOT_EVENT_TYPES
            and not _is_opponent_entry(event)
            and _canonical_shot_is_complete(event, event_type, merged)
        ):
            canonical_shots.append(
                _map_shot(
                    merged,
                    _event_made(event, event_type),
                    _SHOT_EVENT_TYPES[event_type],
                    quarter,
                    event.get("player") or event.get("player_name"),
                )
            )
        elif event_type in {"OPP_SCORE", "OPP_MISS", "OPP_SHOT"}:
            shot_type = merged.get("shot_type") or merged.get("type") or ""
            shot_type = str(shot_type).lower()
            if "ft" in shot_type or "free" in shot_type:
                continue  # free throws have no court spot
            made = _made_value(merged.get("result"))
            if made is None:
                made = _num(merged.get("points")) > 0
            kind = "3pt" if "3" in shot_type else "2pt"
            opp_shots.append(_map_shot(merged, made, kind, quarter))

    if canonical_shots:
        # Canonical SHOT_* rows are authoritative; legacy trackers have no
        # such rows, so any extra shot_locations/shot_events are duplicates.
        team_shots = canonical_shots
    else:
        shots = data.get("shot_locations")
        if not isinstance(shots, list) or not shots:
            shots = data.get("shot_events")
        if isinstance(shots, list):
            for shot in shots:
                if (
                    not isinstance(shot, dict)
                    or _is_opponent_entry(shot)
                    or _is_free_throw_entry(shot)
                ):
                    continue
                quarter = _entry_quarter(shot)
                if quarter is None:
                    continue
                team_shots.append(
                    _map_shot(
                        shot,
                        _shot_made(shot),
                        _shot_type(shot),
                        quarter,
                        shot.get("shooter") or shot.get("player_name"),
                    )
                )

    return {"team": team_shots, "opponent": opp_shots}


def _shooting_line(shots):
    """FG/2P/3P made-attempt lines plus zone counts for a shot list."""
    line = {
        "fgm": 0, "fga": 0, "tpm": 0, "tpa": 0,
        "zones": {
            zone: {"made": 0, "att": 0} for zone in ("paint", "mid", "3pt")
        },
        "located": 0,
    }
    for shot in shots:
        line["fga"] += 1
        if shot["type"] == "3pt":
            line["tpa"] += 1
        if shot["made"]:
            line["fgm"] += 1
            if shot["type"] == "3pt":
                line["tpm"] += 1
        if shot["zone"]:
            line["located"] += 1
            bucket = line["zones"][shot["zone"]]
            bucket["att"] += 1
            if shot["made"]:
                bucket["made"] += 1
    line["fg_pct"] = (line["fgm"] / line["fga"] * 100) if line["fga"] else 0
    line["tp_pct"] = (line["tpm"] / line["tpa"] * 100) if line["tpa"] else 0
    two_m = line["fgm"] - line["tpm"]
    two_a = line["fga"] - line["tpa"]
    line["two_pct"] = (two_m / two_a * 100) if two_a else 0
    for bucket in line["zones"].values():
        bucket["pct"] = (
            bucket["made"] / bucket["att"] * 100 if bucket["att"] else 0
        )
    return line


def _build_opponent_stats(data):
    """Opponent team totals from OPP_SCORE / OPP_OREB rows (Q1/Q2 only)."""
    totals = {
        "points": 0, "fgm": 0, "fga": 0, "tpm": 0, "tpa": 0,
        "ftm": 0, "fta": 0, "oreb": 0,
        "q1_points": 0, "q2_points": 0,
    }
    events = data.get("game_events")
    events = events if isinstance(events, list) else []
    for event in events:
        if not isinstance(event, dict):
            continue
        quarter = _entry_quarter(event)
        if quarter is None:
            continue
        event_type = _event_type(event)
        detail = _parse_detail(event.get("detail", event.get("Detail")))
        if event_type == "OPP_OREB":
            totals["oreb"] += 1
            continue
        if event_type not in {"OPP_SCORE", "OPP_MISS", "OPP_SHOT"}:
            continue
        shot_type = str(detail.get("shot_type") or "").lower()
        points = _num(detail.get("points"))
        made = _made_value(detail.get("result"))
        if made is None:
            made = points > 0
        if "ft" in shot_type or "free" in shot_type:
            totals["fta"] += 1
            if made:
                totals["ftm"] += 1
                totals["points"] += 1
                totals[f"q{quarter}_points"] += 1
            continue
        totals["fga"] += 1
        is_three = "3" in shot_type
        if is_three:
            totals["tpa"] += 1
        if made:
            totals["fgm"] += 1
            if is_three:
                totals["tpm"] += 1
            totals["points"] += points or (3 if is_three else 2)
            totals[f"q{quarter}_points"] += points or (3 if is_three else 2)
    totals["fg_pct"] = (
        totals["fgm"] / totals["fga"] * 100 if totals["fga"] else 0
    )
    totals["tp_pct"] = (
        totals["tpm"] / totals["tpa"] * 100 if totals["tpa"] else 0
    )
    totals["ft_pct"] = (
        totals["ftm"] / totals["fta"] * 100 if totals["fta"] else 0
    )
    return totals


def _pct(made, att):
    return (made / att * 100) if att else 0


def _build_halftime_insights(team_line, opp_line, opp_stats, stats, quarterly):
    """Short data-driven coaching notes for the page-2 brief."""
    notes = []
    ours = team_line["zones"]
    theirs = opp_line["zones"]

    if ours["paint"]["att"]:
        notes.append(
            "Paint attack: %d/%d (%.0f%%) at the rim%s."
            % (
                ours["paint"]["made"], ours["paint"]["att"],
                ours["paint"]["pct"],
                " — keep feeding it" if ours["paint"]["pct"] >= 55
                else " — finish stronger",
            )
        )
    if theirs["paint"]["att"] and opp_line["fga"]:
        share = theirs["paint"]["att"] / opp_line["fga"] * 100
        located_only = (
            " of located attempts" if opp_line["located"] < opp_line["fga"]
            else " of their attempts"
        )
        notes.append(
            "Opponent shot diet: %.0f%%%s in the paint (%d/%d, %.0f%%)."
            % (
                share, located_only,
                theirs["paint"]["made"], theirs["paint"]["att"],
                theirs["paint"]["pct"],
            )
        )
    if team_line["tpa"] or opp_line["tpa"]:
        notes.append(
            "Three-point battle: us %d/%d (%.0f%%) vs them %d/%d (%.0f%%)."
            % (
                team_line["tpm"], team_line["tpa"], team_line["tp_pct"],
                opp_line["tpm"], opp_line["tpa"], opp_line["tp_pct"],
            )
        )
    our_oreb = sum(row["oreb"] for row in stats)
    if our_oreb or opp_stats["oreb"]:
        edge = our_oreb - opp_stats["oreb"]
        notes.append(
            "Offensive boards: %d-%d %s."
            % (
                our_oreb, opp_stats["oreb"],
                "our edge" if edge > 0 else ("their edge" if edge < 0 else "even"),
            )
        )
    our_tov = sum(row["tov"] for row in stats)
    our_stl = sum(row["stl"] for row in stats)
    notes.append(
        "Ball security: %d turnovers, %d steals forced." % (our_tov, our_stl)
    )
    q1 = quarterly.get("1", {})
    q2 = quarterly.get("2", {})
    if q1 and q2:
        notes.append(
            "Momentum: Q1 %d-%d, Q2 %d-%d."
            % (
                q1.get("pts", 0), opp_stats["q1_points"],
                q2.get("pts", 0), opp_stats["q2_points"],
            )
        )
    return notes


def build_halftime_summary(data):
    """Return the template context for the halftime PDF summary."""
    data = _as_dict(data)
    stats = _build_player_stats(data.get("player_stats"))
    shot_maps = _build_shot_maps(data)
    team_line = _shooting_line(shot_maps["team"])
    opp_line = _shooting_line(shot_maps["opponent"])
    opp_stats = _build_opponent_stats(data)
    quarterly = _build_quarterly_stats(
        data.get("game_events"), data.get("shot_locations"),
        data.get("shot_events"),
    )

    return {
        "stats": stats,
        "top_performers": _build_top_performers(stats),
        "team_aggregates": _build_team_aggregates(stats),
        "quarterly_stats": quarterly,
        "team_score": _num(data.get("team_score")),
        "opp_score": _num(data.get("opp_score")),
        "shot_maps": shot_maps,
        "team_shooting": team_line,
        "opp_shooting": opp_line,
        "opp_stats": opp_stats,
        "insights": _build_halftime_insights(
            team_line, opp_line, opp_stats, stats, quarterly
        ),
    }
