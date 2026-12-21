"""
Health check endpoints for Kubernetes and container orchestration.
"""

import os
from flask import Blueprint, jsonify, current_app
from sqlalchemy import text
from core.models import db
from config import get_config

health_bp = Blueprint("health", __name__)


def _instance_id():
    """Identify this app node: NODE_NAME:pid.

    Gunicorn preloads the factory in the master process and forks workers,
    so pid is read per-request so each worker reports its own pid. NODE_NAME
    comes from config (set per physical server via env var).
    """
    config = get_config()
    return f"{config.NODE_NAME}:{os.getpid()}"


@health_bp.route("/health/live", methods=["GET"])
def live():
    """Liveness probe – returns 200 to indicate the process is alive."""
    return jsonify(
        {"status": "alive", "service": "basketball-stats", "instance": _instance_id()}
    ), 200


@health_bp.route("/health/ready", methods=["GET"])
def ready():
    """Readiness probe – checks DB connectivity."""
    try:
        # Use raw SQL for a session-ping without ORM complexity
        db.session.execute(text("SELECT 1"))
        return jsonify(
            {
                "status": "ready",
                "database": "connected",
                "instance": _instance_id(),
            }
        ), 200
    except Exception as e:
        current_app.logger.error(f"Readiness check failed: {e}")
        return jsonify(
            {
                "status": "not ready",
                "database": "disconnected",
                "error": str(e),
                "instance": _instance_id(),
            }
        ), 503


_WHATSAPP_STATES = ("open", "connecting", "close", "unknown")


def _whatsapp_state():
    """Best-effort Evolution instance state; never raises."""
    try:
        from core.services.whatsapp_service import get_connection_state

        state = get_connection_state()
        return state if state in _WHATSAPP_STATES else "unknown"
    except Exception:
        return "unknown"


@health_bp.route("/health/sync", methods=["GET"])
def sync():
    """Monitor-friendly probe for championship sync freshness.

    200 + status "ok" when every tracked active championship is fresh,
    503 + status "stale" when any is stale or has recent sync errors,
    503 + status "unknown" when the sidecar/snapshot itself is unreadable.
    Never raises and requires no authentication.
    """
    try:
        from core.sync_diff import sync_health_snapshot

        snapshot = sync_health_snapshot()
        if not isinstance(snapshot, dict):
            snapshot = {
                "error": "health check failed: invalid snapshot",
                "championships": [],
            }
    except Exception as e:
        snapshot = {"error": f"health check failed: {e}", "championships": []}

    raw_champs = snapshot.get("championships")
    if not isinstance(raw_champs, list):
        raw_champs = []
    champs = []
    for c in raw_champs:
        # Defensive: malformed snapshot entries must never raise a 500.
        if not isinstance(c, dict):
            continue
        recent_errors = c.get("recent_errors")
        champs.append({
            "id": c.get("id"),
            "display_name": c.get("display_name"),
            "stale": bool(c.get("stale")),
            "recent_errors": recent_errors if isinstance(recent_errors, list)
            else [],
        })
    error = snapshot.get("error")

    if error:
        status = "unknown"
    elif any(c["stale"] or c["recent_errors"] for c in champs):
        status = "stale"
    else:
        status = "ok"

    payload = {
        "status": status,
        "whatsapp": _whatsapp_state(),
        "count": len(champs),
        "championships": champs,
    }
    if error:
        payload["error"] = error
    try:
        payload["instance"] = _instance_id()
    except Exception:
        pass
    return jsonify(payload), 200 if status == "ok" else 503
