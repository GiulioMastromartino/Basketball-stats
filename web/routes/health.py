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


@health_bp.route("/health/sync", methods=["GET"])
def sync_probe():
    """Monitor-friendly sync + WhatsApp probe (no login required).

    ``200 ok`` when every active championship is fresh and error-free,
    ``503 stale`` when any is stale or has recent sync errors, and
    ``503 unknown`` when the sidecar snapshot itself could not be read.
    The ``whatsapp`` field is informational only.
    """
    from core.services import whatsapp_service
    from core.sync_diff import sync_health_snapshot

    try:
        snapshot = sync_health_snapshot()
        if not isinstance(snapshot, dict):
            snapshot = {
                "error": "health check failed: invalid snapshot",
                "championships": [],
            }
    except Exception as exc:  # defensive: snapshot should never raise
        snapshot = {"error": f"health check failed: {exc}", "championships": []}

    raw_championships = snapshot.get("championships")
    if not isinstance(raw_championships, list):
        raw_championships = []
    championships = []
    for entry in raw_championships:
        # Defensive: malformed snapshot entries must never raise a 500.
        if not isinstance(entry, dict):
            continue
        recent_errors = entry.get("recent_errors")
        championships.append({
            "stale": bool(entry.get("stale")),
            "recent_errors": recent_errors if isinstance(recent_errors, list)
            else [],
        })
    error = snapshot.get("error")

    if error:
        status, code = "unknown", 503
    elif any(c["stale"] or c["recent_errors"] for c in championships):
        status, code = "stale", 503
    else:
        status, code = "ok", 200

    try:
        whatsapp = whatsapp_service.get_connection_state()
    except Exception:  # defensive: probe must never fail on WhatsApp
        whatsapp = "unknown"

    # Unauthenticated probe: expose only aggregate status/count plus the
    # informational WhatsApp state. Per-championship detail stays behind
    # login at /analytics/championship/sync-health; never leak raw errors.
    payload = {
        "status": status,
        "whatsapp": whatsapp,
        "count": 0 if error else len(championships),
    }
    return jsonify(payload), code
