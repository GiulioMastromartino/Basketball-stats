#!/usr/bin/env python3
"""
Enhanced Flask Application Factory
Includes authentication, CSRF, rate limiting, caching, structured logging,
Prometheus metrics, and request diagnostics.
"""

import logging
import os
import time
import uuid
from logging.handlers import RotatingFileHandler

from flask import Flask, g, request, session, url_for
from flask_caching import Cache
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, AnonymousUserMixin, current_user
from flask_wtf.csrf import CSRFProtect
from flask_migrate import Migrate
from prometheus_flask_exporter import PrometheusMetrics
from sqlalchemy import inspect, text
from config import get_config, ProductionConfig
from core.models import User, Team, bcrypt, db, PlayType
from core.db_migrations import add_missing_columns as auto_add_missing_columns
from core import mail
from core.logger import configure_root_logger, get_logger
from core.pdf_assets import pdf_font_faces_css


# Initialize extensions
login_manager = LoginManager()
csrf = CSRFProtect()
limiter = Limiter(
    key_func=get_remote_address,
    # storage_uri is intentionally NOT hardcoded here: Flask-Limiter reads
    # app.config["RATELIMIT_STORAGE_URI"] in init_app, so each node can use
    # Redis (cluster-wide) or memory:// (single-node). Set via config.py.
    storage_uri=None,
)
cache = Cache()
migrate = Migrate()
metrics = PrometheusMetrics.for_app_factory(
    group_by="endpoint",
    path="/metrics",
    default_labels={"app": "basketball-stats"},
)


class NoAuthUser(AnonymousUserMixin):
    id = 0
    username = "local"
    email = "local@localhost"

    @property
    def is_authenticated(self):
        return True

    @property
    def is_gm(self):
        return True

    @property
    def is_manager(self):
        return True

    @property
    def is_admin(self):
        return True

    @property
    def is_coach(self):
        return True

    @property
    def organization_id(self):
        return None

    @property
    def assigned_teams(self):
        return []


def create_app(config_name: str = None) -> Flask:
    """
    Application factory with full security stack.
    """
    app = Flask(__name__)
    app.jinja_env.globals["pdf_font_faces_css"] = pdf_font_faces_css

    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    # Load configuration
    config = get_config(config_name)
    app.config.from_object(config)

    # Production fail-fast: SECRET_KEY must be set and >= 32 chars so that
    # signed session cookies validate identically on every app node.
    if isinstance(config, ProductionConfig):
        config.validate_secret_key()
    disable_auth = os.getenv("DISABLE_AUTH", "").lower() in ("1", "true", "yes", "on")
    if disable_auth:
        # Allow all requests through login_required for isolated/personal deployments
        app.config["LOGIN_DISABLED"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        app.config["RATELIMIT_ENABLED"] = False

        @app.context_processor
        def _noop_csrf_token():
            return {"csrf_token": lambda: ""}

    # Setup logging
    setup_logging(app, config)

    # Initialize extensions
    db.init_app(app)
    migrate.init_app(app, db)

    # Auto-migrate missing columns (SQLite-safe) so stale dev DBs boot cleanly.
    # Gated by AUTO_MIGRATE: gunicorn preloads this factory into the master
    # process, and any database work here leaves a pooled connection that every
    # forked worker then inherits (see the disposal comment below). Production
    # sets AUTO_MIGRATE=False and runs migrations in the compose `migrator`.
    if config.AUTO_MIGRATE:
        with app.app_context():
            auto_add_missing_columns(db)
            try:
                from core.services.lineup_service import (
                    ensure_lineup_team_unique_index,
                    repair_shared_lineups,
                )

                ensure_lineup_team_unique_index()
                repair_shared_lineups()
            except Exception:
                # A half-applied rebuild would be invisible and expensive to
                # debug later: log it loudly and drop the poisoned session.
                db.session.rollback()
                app.logger.exception("Lineup team-scope repair failed at startup")

            # Do not carry a pooled connection across fork().
            #
            # Gunicorn runs with preload_app=True, so this factory executes in
            # the master process, which then forks the workers. The schema work
            # above leaves one idle connection in the pool; every worker would
            # inherit that same connection record and hand it out for its first
            # request -- so the first request served by each worker would drive
            # a Postgres backend that the master and sibling workers also hold.
            # Concurrent use of one backend crosses the libpq protocol: the
            # request hangs or dies with psycopg2.DatabaseError "error with
            # status PGRES_TUPLES_OK and no message from the libpq".
            #
            # Disposing here is safe: this process is the sole owner of the
            # connection (no fork has happened yet), and closing it simply
            # makes every worker open its own on first use. Doing it in the
            # worker instead (post_worker_init) is NOT equivalent: creating a
            # fresh driver connection in a process that still holds the
            # inherited one crashes libpq after fork on some platforms.
            db.session.remove()
            db.engine.dispose()
    bcrypt.init_app(app)
    mail.init_app(app)
    if not disable_auth:
        csrf.init_app(app)
    cache.init_app(app)
    if not disable_auth:
        limiter.init_app(app)

    # Initialize Prometheus metrics
    if config.METRICS_ENABLED:
        metrics.init_app(app)
        # Health/readiness probes and the metrics scrape endpoint are polled
        # far more often than the per-IP default (50/hour). Exempt them so
        # container healthchecks and Prometheus scrapes never get a 429.
        if not disable_auth:
            # prometheus_flask_exporter intentionally skips registering this
            # endpoint under Flask's reloader (DEBUG) unless DEBUG_METRICS is
            # set, so the view function may not exist. Only exempt it when
            # the endpoint was actually registered.
            metrics_view = app.view_functions.get("prometheus_metrics")
            if metrics_view is not None:
                limiter.exempt(metrics_view)

    # Request diagnostics middleware
    @app.before_request
    def _assign_request_id():
        g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        g.start_time = time.time()

        request_logger = get_logger("access")
        request_logger.info(
            "Request started",
            extra={"extra_fields": {"method": request.method, "path": request.path}},
        )

    @app.before_request
    def _set_team_context():
        """Ensure current_team_id is set in session for authenticated users."""
        if current_user.is_authenticated and current_user.organization_id:
            if not session.get("current_team_id"):
                teams = current_user.assigned_teams
                if teams:
                    session["current_team_id"] = teams[0].id
                    session["current_team_name"] = teams[0].name
        elif disable_auth and not session.get("current_team_id"):
            team = Team.query.order_by(Team.id).first()
            if team:
                session["current_team_id"] = team.id
                session["current_team_name"] = team.name

    @app.context_processor
    def _inject_team_context():
        from core.services.season_service import (
            current_season_id_from_session,
            list_seasons,
        )

        ctx = {
            "current_team_id": session.get("current_team_id"),
            "current_team_name": session.get("current_team_name"),
            "v2_console_alpha": bool(app.config.get("V2_CONSOLE_ALPHA", False)),
            # Boolean only. Templates must never read Drive secrets straight
            # off `config`, which exposes every key in the app config.
            "drive_sync_enabled": bool(
                app.config.get("GOOGLE_DRIVE_CLIENT_ID")
                and app.config.get("GOOGLE_DRIVE_CLIENT_SECRET")
                and app.config.get("GOOGLE_DRIVE_TOKEN_KEY")
                and app.config.get("GOOGLE_DRIVE_REDIRECT_URI")
            ),
        }
        try:
            if current_user.is_authenticated:
                ctx["assigned_teams"] = current_user.assigned_teams
        except Exception:
            ctx["assigned_teams"] = []
        try:
            team_id = session.get("current_team_id")
            if team_id:
                ctx["seasons"] = list_seasons(team_id)
                ctx["current_season_id"] = current_season_id_from_session(
                    session, team_id
                )
            else:
                ctx["seasons"] = []
                ctx["current_season_id"] = "ALL"
        except Exception:
            ctx["seasons"] = []
            ctx["current_season_id"] = "ALL"
        return ctx

    @app.before_request
    def _touch_active_remembered_account():
        # Keep the active login's activity timestamp fresh (throttled to one
        # write per hour per account) without coupling template rendering to
        # write transactions. The cookie-presence check keeps this at zero
        # queries for browsers with no remembered accounts.
        from web.accounts import ACCOUNTS_COOKIE, touch_active_account_for

        if disable_auth or not app.config.get("ACCOUNT_SWITCHING_ENABLED", True):
            return
        if not current_user.is_authenticated:
            return
        if ACCOUNTS_COOKIE not in request.cookies:
            return
        try:
            touch_active_account_for(current_user.id)
        except Exception:
            pass

    @app.context_processor
    def _inject_account_switcher():
        """Expose the remembered logins to the sidebar account menu.

        Costs zero queries when this browser has no accounts cookie, so the
        common single-account case is unaffected.
        """
        from web.accounts import switchable_accounts

        enabled = bool(app.config.get("ACCOUNT_SWITCHING_ENABLED", True)) and not disable_auth
        ctx = {"account_switching_enabled": enabled, "switchable_accounts": []}
        if enabled and current_user.is_authenticated:
            try:
                ctx["switchable_accounts"] = switchable_accounts()
            except Exception:
                # A malformed cookie or a transient DB blip must never stop a
                # page rendering; the menu simply falls back to "just me".
                ctx["switchable_accounts"] = []
        return ctx

    # Versioned static URLs (?v=<mtime>) so browsers fetch fresh CSS/JS
    # after each deploy instead of serving stale cache until hard refresh.
    _static_versions: dict = {}

    def _static_url(filename: str) -> str:
        version = _static_versions.get(filename)
        if version is None:
            try:
                mtime = os.path.getmtime(os.path.join(app.static_folder, filename))
                version = str(int(mtime))
            except OSError:
                version = ""
            _static_versions[filename] = version
        if version:
            return url_for("static", filename=filename, v=version)
        return url_for("static", filename=filename)

    app.jinja_env.globals["static_url"] = _static_url

    @app.after_request
    def _flush_accounts_cookie(response):
        # Must run before the no-store header block below so the Set-Cookie
        # it may add rides along on the same response.
        from web.accounts import flush_account_cookie
        return flush_account_cookie(response)

    @app.after_request
    def _log_response(response):
        duration_ms = round((time.time() - g.get("start_time", time.time())) * 1000, 2)
        response.headers["X-Request-ID"] = g.get("request_id", "")
        response.headers["X-Request-Duration-Ms"] = str(duration_ms)
        # Never let browsers heuristic-cache HTML pages or API JSON:
        # stale pages/CSS references and stale dashboard "state" otherwise
        # linger until the user hard-refreshes.
        content_type = response.content_type or ""
        if content_type.startswith("text/html") or (
            content_type.startswith("application/json")
            and request.path.startswith("/api/")
        ):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"

        request_logger = get_logger("access")
        request_logger.info(
            "Request completed",
            extra={
                "extra_fields": {
                    "method": request.method,
                    "path": request.path,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                }
            },
        )
        return response

    # Configure login manager. The module-global LoginManager is
    # process-global, so DISABLE_AUTH apps get a DEDICATED manager:
    # mutating the shared one here leaked NoAuthUser/login_view=None into
    # every other app in the process (broke anonymous-redirect tests).
    # Flask-Login resolves login_required/current_user via
    # current_app.login_manager, so per-app managers just work.
    if disable_auth:
        from flask_login import LoginManager as _LoginManager

        app_login_manager = _LoginManager()
        app_login_manager.init_app(app)
        app_login_manager.login_view = None
        app_login_manager.login_message = None
        app_login_manager.login_message_category = None
        app_login_manager.anonymous_user = NoAuthUser

        @app_login_manager.user_loader
        def load_user(user_id):
            return User.query.get(int(user_id))
    else:
        login_manager.init_app(app)
        login_manager.login_view = "auth.login"
        login_manager.login_message = "Please log in to access this page."
        login_manager.login_message_category = "info"
        login_manager.anonymous_user = AnonymousUserMixin

        @login_manager.user_loader
        def load_user(user_id):
            return User.query.get(int(user_id))

    # Register blueprints
    register_blueprints(app)
    if not disable_auth:
        # Liveness/readiness probes are polled every few seconds by Docker,
        # well above the 50/hour per-IP default, so exempt the whole blueprint.
        limiter.exempt(app.blueprints["health"])

    # Register CLI commands
    register_commands(app)

    return app


def setup_logging(app: Flask, config):
    """Configure structured logging with rotation and optional JSON output"""
    log_level = getattr(logging, config.LOG_LEVEL)
    log_file = config.LOG_FILE
    if log_file == "/dev/stdout":
        log_file = None

    configure_root_logger(
        level=log_level,
        fmt=config.LOG_FORMAT,
        log_file=log_file,
        max_bytes=config.LOG_MAX_BYTES,
        backup_count=config.LOG_BACKUP_COUNT,
        app=app,
    )


def register_blueprints(app: Flask):
    """Register all blueprints"""
    from web.routes.auth import auth_bp
    from web.routes.analytics import analytics_bp
    from web.routes.api_v1 import api_v1_bp
    from web.routes.main import main_bp
    from web.routes.plays import plays_bp
    from web.routes.training import training_bp
    from web.routes.reports import reports_bp
    from web.routes.advanced_analytics_api import advanced_api_bp
    from web.routes.coaching import coaching_bp
    from web.routes.health import health_bp
    from web.routes.live_v2_api import live_v2_bp
    from web.routes.pdf_export import pdf_export_bp
    from web.routes.share import share_bp
    from web.routes.integrations import integrations_bp

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(main_bp)
    app.register_blueprint(api_v1_bp, url_prefix="/api/v1")
    app.register_blueprint(analytics_bp)
    app.register_blueprint(plays_bp)
    app.register_blueprint(training_bp)
    app.register_blueprint(reports_bp, url_prefix="/reports")
    app.register_blueprint(advanced_api_bp)
    app.register_blueprint(coaching_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(live_v2_bp)
    app.register_blueprint(pdf_export_bp, url_prefix="/api/pdf")
    app.register_blueprint(share_bp)
    app.register_blueprint(integrations_bp, url_prefix="/integrations")


def register_commands(app: Flask):
    """Register CLI commands"""
    import click
    from flask.cli import with_appcontext

    from core.commands import seed_command

    app.cli.add_command(seed_command)

    @app.cli.command("purge-account-tokens")
    @with_appcontext
    def purge_account_tokens_command():
        """Delete revoked and long-unused remembered-login tokens.

        Revoking a token already kills access, so these rows are pure
        accumulation. Worth running occasionally on long-lived deployments.
        """
        from web.accounts import purge_expired_tokens

        click.echo(f"Removed {purge_expired_tokens()} expired account token(s).")
