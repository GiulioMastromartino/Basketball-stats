"""Live win probability backend slice (live-v2 console).

Pure logistic model mapping (score margin, time remaining, possession,
period) to the home-team (``Game.team_id``) win probability, plus a
timeline reconstructor used by ``GET /api/live-v2/win-probability``.

Model
-----
``P(win) = sigmoid(z)`` with ``z = (margin + possession_bonus) / sigma`` and
``sigma = LEAD_SCALE * sqrt(effective_minutes + 0.5) + BASE_SIGMA``.

Constants (documented, heuristic, calibrated for amateur pace):

- ``REGULATION_PERIOD_SECONDS = 600`` — 4 x 10-minute quarters (FIBA
  amateur format). Source: FIBA Official Basketball Rules, game duration.
- ``OT_PERIOD_SECONDS = 300`` — 5-minute overtime periods (FIBA Art. 8).
- ``LEAD_SCALE = 3.0`` — points of uncertainty per sqrt(minute). Amateur
  pace (~60-70 possessions/team, higher turnover rate than NCAA/NBA) means
  wider variance than pro models; 3.0 keeps a 10-pt lead at tip ~0.62 and
  a 15-pt lead with 60s left ~0.97. Sanity anchors below encode this.
- ``BASE_SIGMA = 0.5`` — avoids division by zero at the buzzer and keeps
  the curve smooth in the final seconds.
- ``POSSESSION_BONUS = 0.6`` — expected marginal value of possession in
  points at amateur efficiency (~0.8-0.9 PPP; discounted since the
  possession may end scoreless). Added to the margin when the tracked
  team has the ball, subtracted when the opponent does.
- ``OT_TIME_FACTOR = 0.6`` — overtime urgency damping: fewer possessions
  remain per clock second (fouls/timeouts compress effective play), so the
  same margin is more decisive; effective time is scaled down, steepening
  the curve for ``period > 4``.
- ``MIN_PROB / MAX_PROB = 0.01 / 0.99`` — clamp so no live state ever
  reports absolute certainty.

Methodological sources (heuristic adaptation, not a fitted replica):

- Stern, H. S. (1994), "A Brownian Motion Model for the Progress of
  Sports Scores" — margin diffuses with variance growing in time
  remaining; win prob is a normal/logit CDF of margin over
  time-scaled volatility. Our ``sigma ~ sqrt(time)`` follows this.
- Deshpande, S. K. & Jensen, S. T. (2016), "Estimating an NBA player's
  impact on his team's chances of winning" — logistic win-probability
  form in (margin, time); we reuse the sigmoid structure.
- Pomeroy, K. (log5 / Pythagorean expectation literature) — margin-based
  strength mapping; informs the modest early-game slope (large early
  leads stay far from 1.0).

``score_margin`` convention: ``Game.team_score - opponent_score`` (positive
means the tracked team leads), matching ``GameEvent.score_margin``.
"""

import json
import math

# FIBA amateur game structure.
REGULATION_PERIOD_SECONDS = 600
OT_PERIOD_SECONDS = 300
REGULATION_PERIODS = 4

# Logistic-model calibration (see module docstring for rationale).
LEAD_SCALE = 3.0
BASE_SIGMA = 0.5
POSSESSION_BONUS = 0.6
OT_TIME_FACTOR = 0.6

MIN_PROB = 0.01
MAX_PROB = 0.99

# Per-minute sampling keeps live curves small: one point per minute of
# game time once the log is dense, every event while it is sparse.
SPARSE_EVENT_THRESHOLD = 60


def _possession_bonus(possession) -> float:
    """Map the ``possession`` flag to an effective-margin bonus."""
    if possession is None:
        return 0.0
    if isinstance(possession, str):
        token = possession.strip().lower()
        if token in ("home", "team", "ours", "true", "1", "yes"):
            return POSSESSION_BONUS
        if token in ("away", "opponent", "opp", "false", "0", "no"):
            return -POSSESSION_BONUS
        return 0.0
    if possession is True:
        return POSSESSION_BONUS
    if possession is False:
        return -POSSESSION_BONUS
    return 0.0


def win_probability(score_margin, seconds_remaining, possession=None, period=1) -> float:
    """Return the tracked-team win probability in [0.01, 0.99].

    Args:
        score_margin: tracked-team lead in points (negative when trailing).
        seconds_remaining: clock time left in the game (clamped at >= 0).
        possession: None (unknown), truthy/"home" (our ball → bonus),
            falsy/"away" (opponent ball → penalty).
        period: 1-based period; values > 4 are overtime and scale the
            effective time down via ``OT_TIME_FACTOR``.
    """
    try:
        margin = float(score_margin)
    except (TypeError, ValueError):
        margin = 0.0
    try:
        remaining = float(seconds_remaining)
    except (TypeError, ValueError):
        remaining = REGULATION_PERIODS * REGULATION_PERIOD_SECONDS
    if remaining < 0:
        remaining = 0.0
    try:
        period_no = int(period)
    except (TypeError, ValueError):
        period_no = 1
    if period_no < 1:
        period_no = 1

    # Buzzer state: with no time left the scoreboard is the outcome.
    if remaining <= 0:
        if margin > 0:
            return MAX_PROB
        if margin < 0:
            return MIN_PROB
        return 0.5

    if period_no > REGULATION_PERIODS:
        remaining = remaining * OT_TIME_FACTOR

    effective_minutes = remaining / 60.0
    sigma = LEAD_SCALE * math.sqrt(effective_minutes + 0.5) + BASE_SIGMA
    z = (margin + _possession_bonus(possession)) / sigma
    # Guard against overflow for extreme amateur margins (|margin| <= ~150).
    if z > 20:
        prob = 1.0
    elif z < -20:
        prob = 0.0
    else:
        prob = 1.0 / (1.0 + math.exp(-z))
    return max(MIN_PROB, min(MAX_PROB, prob))


def _parse_clock_to_seconds(value) -> int | None:
    """Parse an ``M:SS``/``MM:SS`` time-remaining clock; None when unusable."""
    if value is None or value == "":
        return None
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        return None
    try:
        minutes = int(parts[0])
        seconds = int(parts[1])
    except (TypeError, ValueError):
        return None
    if minutes < 0 or seconds < 0 or seconds > 59:
        return None
    return minutes * 60 + seconds


def _seconds_remaining(period, time_remaining, game_seconds) -> float:
    """Best-effort seconds left in the game for a timeline event.

    ``time_remaining`` is the current quarter/OT clock (explicit clock wins
    when parseable). ``game_seconds`` is cumulative elapsed time from tip-off
    (``(quarter - 1) * 600`` at regulation quarter starts, ``2400 + (OT-1)*300``
    in overtime), so it maps directly to total seconds remaining.
    """
    try:
        period_no = int(period) if period is not None else 1
    except (TypeError, ValueError):
        period_no = 1
    if period_no < 1:
        period_no = 1

    clock_secs = _parse_clock_to_seconds(time_remaining)
    if clock_secs is not None:
        if period_no <= REGULATION_PERIODS:
            return float(
                (REGULATION_PERIODS - period_no) * REGULATION_PERIOD_SECONDS
                + clock_secs
            )
        # Overtime: only the current extra period's clock is knowable locally.
        return float(max(0, clock_secs))

    if game_seconds is not None:
        try:
            elapsed = int(game_seconds)
        except (TypeError, ValueError):
            elapsed = None
        if elapsed is not None and elapsed >= 0:
            if period_no <= REGULATION_PERIODS:
                return float(
                    max(0, REGULATION_PERIODS * REGULATION_PERIOD_SECONDS - elapsed)
                )
            ot_start = (
                REGULATION_PERIODS * REGULATION_PERIOD_SECONDS
                + (period_no - 1 - REGULATION_PERIODS) * OT_PERIOD_SECONDS
            )
            elapsed_in_period = elapsed - ot_start
            remaining_in_period = OT_PERIOD_SECONDS - elapsed_in_period
            return float(max(0, min(OT_PERIOD_SECONDS, remaining_in_period)))

    # No clock info: assume mid-game of the recorded period.
    if period_no <= REGULATION_PERIODS:
        return float(
            (REGULATION_PERIODS - period_no) * REGULATION_PERIOD_SECONDS
            + REGULATION_PERIOD_SECONDS // 2
        )
    return float(OT_PERIOD_SECONDS // 2)


def _clock_label(period, time_remaining) -> str:
    try:
        period_no = int(period) if period is not None else 1
    except (TypeError, ValueError):
        period_no = 1
    clock = str(time_remaining).strip() if time_remaining not in (None, "") else "--:--"
    prefix = f"Q{period_no}" if period_no <= REGULATION_PERIODS else f"OT{period_no - REGULATION_PERIODS}"
    return f"{prefix} {clock}"


def _finite_points(value) -> int:
    """Coerce a finite numeric value or digit string to int, else 0."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        try:
            return int(value)
        except (ValueError, OverflowError):
            return 0
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except (ValueError, OverflowError):
            return 0
    return 0


def _opponent_points_from_detail(detail) -> int:
    """Extract opponent points from legacy dict/numeric OPP_SCORE detail."""
    if detail is None or isinstance(detail, bool):
        return 0
    if isinstance(detail, dict):
        return _finite_points(detail.get("points", 0))
    if isinstance(detail, (int, float)):
        return _finite_points(detail)
    if not isinstance(detail, str):
        return 0
    text = detail.strip()
    if not text:
        return 0
    parsed = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        try:
            import ast

            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError, TypeError):
            return 0
    if isinstance(parsed, dict):
        return _finite_points(parsed.get("points", 0))
    return _finite_points(parsed)


def _ftm_value(value):
    """Non-negative FT makes from an explicit ``ftm`` value, else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            return max(0, int(value))
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return max(0, int(value.strip()))
        except (ValueError, OverflowError):
            return None
    return None


def _ft_makes_from_detail(detail):
    """FT makes from explicit dict ``ftm`` or legacy bare numeric detail.

    Returns None when the detail carries neither (or ``ftm`` is not
    convertible to an integer), so callers can fall back to ``shot_attempt``.
    """
    if detail is None or isinstance(detail, bool):
        return None
    if isinstance(detail, dict):
        if "ftm" not in detail:
            return None
        return _ftm_value(detail.get("ftm"))
    if isinstance(detail, str):
        text = detail.strip()
        if not text:
            return None
        parsed = None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            try:
                import ast

                parsed = ast.literal_eval(text)
            except (ValueError, SyntaxError, TypeError):
                parsed = None
        if isinstance(parsed, dict):
            if "ftm" not in parsed:
                return None
            return _ftm_value(parsed.get("ftm"))
    from core.game_recap import _parse_legacy_detail_number

    legacy = _parse_legacy_detail_number(detail)
    if legacy is None:
        return None
    return max(0, legacy)


def _score_delta(event) -> int:
    """Margin delta introduced by one event (tracked-team perspective)."""
    event_type = getattr(event, "event_type", None)
    if event_type == "SHOT_2PT" and getattr(event, "shot_attempt", None) == "made":
        return 2
    if event_type == "SHOT_3PT" and getattr(event, "shot_attempt", None) == "made":
        return 3
    if event_type == "FT_MADE":
        return 1
    if event_type == "FT":
        makes = _ft_makes_from_detail(getattr(event, "detail", None))
        if makes is not None:
            return makes
        return 1 if getattr(event, "shot_attempt", None) == "made" else 0
    if event_type == "OPP_SCORE":
        return -_opponent_points_from_detail(getattr(event, "detail", None))
    return 0


def build_win_curve(game_id, team_id):
    """Reconstruct the win-probability timeline for a game.

    Margin truth per event: an explicit ``GameEvent.score_margin`` wins;
    otherwise margins accumulate from scoring deltas starting at 0:0
    (live-v2 rows never store ``score_margin``, so this fallback is what
    makes console-captured games produce a curve).

    Returns:
        List of ``{"clock_label": str, "margin": int, "prob": float}``
        sampled per minute once dense (every event while sparse). With no
        usable events the curve falls back to the final score only.
    """
    from core.models import Game, GameEvent

    game = Game.query.get(game_id)
    if game is None or game.team_id != team_id:
        raise LookupError("Game not found")

    events = GameEvent.query.filter_by(game_id=game.id).order_by(GameEvent.id.asc()).all()

    points = []
    running_margin = 0
    for event in events:
        stored = getattr(event, "score_margin", None)
        if stored is not None:
            try:
                running_margin = int(stored)
            except (TypeError, ValueError):
                running_margin += _score_delta(event)
        else:
            running_margin += _score_delta(event)
            # Skip non-scoring rows without stored margins: they carry no
            # new information and would only duplicate the previous point.
            if _score_delta(event) == 0:
                continue
        period_raw = getattr(event, "quarter", None) or 1
        try:
            period_no = int(period_raw)
        except (TypeError, ValueError):
            period_no = 1
        if period_no < 1:
            period_no = 1
        remaining = _seconds_remaining(
            period_no, getattr(event, "time_remaining", None), getattr(event, "game_seconds", None)
        )
        points.append(
            {
                "clock_label": _clock_label(period_no, getattr(event, "time_remaining", None)),
                "margin": running_margin,
                "prob": round(win_probability(running_margin, remaining, period=period_no), 4),
                "period": period_no,
                "_remaining": remaining,
            }
        )

    final_margin = (game.team_score or 0) - (game.opponent_score or 0)
    final_period = REGULATION_PERIODS

    if not points:
        return [
            {
                "clock_label": "Final",
                "margin": final_margin,
                "prob": round(win_probability(final_margin, 0, period=final_period), 4),
            }
        ]

    # Sample per minute when dense; keep every event when sparse.
    # Buckets are keyed by (period, minute) so regulation and overtime
    # points with the same clock remainder never overwrite each other.
    # Dict insertion order is chronological (events processed in id order),
    # so values() preserves the timeline with last-event-per-bucket wins.
    sampled = points
    if len(points) > SPARSE_EVENT_THRESHOLD:
        by_minute = {}
        for point in points:
            by_minute[(point["period"], int(point["_remaining"] // 60))] = point
        sampled = list(by_minute.values())

    curve = [
        {"clock_label": p["clock_label"], "margin": p["margin"], "prob": p["prob"]}
        for p in sampled
    ]
    # Close the timeline with the book score as its own point: the last
    # recorded event stays untouched and the curve always ends at the
    # actual outcome (buzzer truth).
    curve.append(
        {
            "clock_label": "Final",
            "margin": final_margin,
            "prob": round(win_probability(final_margin, 0, period=final_period), 4),
        }
    )
    return curve
