"""Regression tests for authenticated startup under Flask's reloader.

prometheus_flask_exporter skips registering ``prometheus_metrics`` while
running under Werkzeug's reloader unless ``DEBUG_METRICS`` is set, so
``create_app`` must not assume the endpoint exists when exempting it from
rate limiting.
"""

import config as config_module


def _dispose_app(app):
    from web import db

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_development_startup_succeeds_under_reloader(monkeypatch, tmp_path):
    """Reloader child (WERKZEUG_RUN_MAIN=true) must boot without metrics."""
    monkeypatch.setenv("WERKZEUG_RUN_MAIN", "true")
    monkeypatch.delenv("DEBUG_METRICS", raising=False)
    monkeypatch.delenv("DISABLE_AUTH", raising=False)
    monkeypatch.setattr(
        config_module.DevelopmentConfig,
        "SQLALCHEMY_DATABASE_URI",
        f"sqlite:///{tmp_path / 'dev.db'}",
    )
    monkeypatch.setattr(
        config_module.DevelopmentConfig,
        "LOG_FILE",
        str(tmp_path / "dev.log"),
    )

    from web import create_app

    app = create_app("development")
    try:
        assert "prometheus_metrics" not in app.view_functions
        response = app.test_client().get("/health/live")
        assert response.status_code == 200
        assert response.get_json()["status"] == "alive"
    finally:
        _dispose_app(app)
        monkeypatch.delenv("WERKZEUG_RUN_MAIN", raising=False)


def test_normal_startup_registers_metrics_endpoint(monkeypatch, tmp_path):
    """Outside the reloader, /metrics stays registered and served."""
    monkeypatch.delenv("WERKZEUG_RUN_MAIN", raising=False)
    monkeypatch.delenv("DEBUG_METRICS", raising=False)
    monkeypatch.delenv("DISABLE_AUTH", raising=False)
    monkeypatch.setattr(
        config_module.TestingConfig,
        "LOG_FILE",
        str(tmp_path / "testing.log"),
    )

    from web import create_app

    app = create_app("testing")
    try:
        assert "prometheus_metrics" in app.view_functions
        response = app.test_client().get("/metrics")
        assert response.status_code == 200
    finally:
        _dispose_app(app)
