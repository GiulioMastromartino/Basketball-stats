from datetime import datetime, timedelta

from flask_bcrypt import Bcrypt
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

db = SQLAlchemy()
bcrypt = Bcrypt()


class Organization(db.Model):
    __tablename__ = "organizations"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    slug = db.Column(db.String(50), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Org defaults inherited by teams (GM plan: idea 2).
    timezone = db.Column(db.String(50), nullable=False, default="UTC", server_default="UTC")
    sport = db.Column(db.String(50), nullable=False, default="basketball", server_default="basketball")
    season_convention = db.Column(db.String(20), nullable=False, default="sept-june", server_default="sept-june")

    teams = db.relationship("Team", backref="organization", lazy=True)
    memberships = db.relationship("OrganizationMembership", backref="organization", lazy=True)


class Team(db.Model):
    __tablename__ = "teams"
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    slug = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("organization_id", "slug"),)

    seasons = db.relationship("Season", backref="team", lazy=True)


class Season(db.Model):
    """A season (e.g. 2025/26) scoping a team's games and stats."""

    __tablename__ = "seasons"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    name = db.Column(db.String(50), nullable=False)
    start_date = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD
    is_active = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("team_id", "name"),)


class OrganizationMembership(db.Model):
    __tablename__ = "organization_memberships"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=False)
    is_gm = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("user_id", "organization_id"),)


class TeamAssignment(db.Model):
    __tablename__ = "team_assignments"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    is_coach = db.Column(db.Boolean, default=False)
    # Per-team GM: head coach managing only their team (GM plan idea 1).
    is_team_gm = db.Column(db.Boolean, default=False, server_default=text("false"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("user_id", "team_id"),)
    team = db.relationship("Team", backref=db.backref("assignments", lazy=True))


class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=True)

    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=True)

    workos_id = db.Column(db.String(255), unique=True, nullable=True)
    email_verified = db.Column(db.Boolean, default=False)
    role = db.Column(db.String(20), nullable=False, default="editor")

    otp_code = db.Column(db.String(6), nullable=True)
    otp_expiry = db.Column(db.DateTime, nullable=True)

    notification_channel = db.Column(
        db.String(20), nullable=False, default="email",
        server_default="email"
    )
    whatsapp_phone = db.Column(db.String(20), nullable=True)
    # Read-only auditor: view everything, change nothing (GM plan idea 5).
    is_auditor = db.Column(db.Boolean, default=False, server_default=text("false"))

    # delete-orphan on both: a deleted user's memberships and assignments
    # must go with them. Without it SQLAlchemy tries to NULL the non-nullable
    # user_id, so the admin "delete user" action raises IntegrityError.
    memberships = db.relationship(
        "OrganizationMembership", backref="user", lazy=True,
        cascade="all, delete-orphan",
    )
    team_assignments = db.relationship(
        "TeamAssignment", backref="user", lazy=True,
        cascade="all, delete-orphan",
    )

    def set_password(self, password):
        self.password_hash = bcrypt.generate_password_hash(password).decode("utf-8")

    def check_password(self, password):
        return bcrypt.check_password_hash(self.password_hash, password)

    @property
    def is_gm(self):
        mem = OrganizationMembership.query.filter_by(
            user_id=self.id, organization_id=self.organization_id, is_gm=True
        ).first()
        return mem is not None

    @property
    def is_coach(self):
        if not self.organization_id:
            return False
        from core.models import TeamAssignment
        ta = TeamAssignment.query.filter(
            TeamAssignment.user_id == self.id,
            TeamAssignment.is_coach == True,
        ).first()
        return ta is not None

    @property
    def is_admin(self):
        return self.is_gm

    @property
    def is_manager(self):
        return self.is_gm

    @property
    def assigned_teams(self):
        if self.is_gm:
            return Team.query.filter_by(organization_id=self.organization_id).all()
        return Team.query.join(TeamAssignment).filter(
            TeamAssignment.user_id == self.id
        ).all()

    @property
    def managed_team_ids(self):
        """Team ids this user can manage: org GM manages all, else team-GM flags."""
        if self.is_gm:
            return [t.id for t in Team.query.filter_by(
                organization_id=self.organization_id).all()]
        rows = TeamAssignment.query.filter_by(
            user_id=self.id, is_team_gm=True).all()
        return [r.team_id for r in rows]

    def can_manage_team(self, team_id: int) -> bool:
        if self.is_gm:
            return True
        return TeamAssignment.query.filter_by(
            user_id=self.id, team_id=team_id, is_team_gm=True).first() is not None


class AccountToken(db.Model):
    """A remembered sign-in, letting one browser hold several live logins.

    The browser keeps only an opaque random token in a long-lived cookie; the
    database stores just its SHA-256. A leaked database therefore yields no
    usable credentials, and revoking a row instantly kills the browser's
    copy because the cookie alone no longer resolves to a live token.
    """

    __tablename__ = "account_tokens"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    # Coarse device hint ("Chrome · macOS") so people can tell their
    # remembered logins apart. Informational only, never used for decisions.
    device_hint = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    revoked_at = db.Column(db.DateTime, nullable=True)

    # delete-orphan is load-bearing: deleting a User must take their tokens
    # with it. Without it SQLAlchemy tries to NULL the non-nullable user_id
    # and the DELETE fails, taking the admin's "delete user" action with it.
    user = db.relationship(
        "User",
        backref=db.backref("account_tokens", lazy=True, cascade="all, delete-orphan"),
    )

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None


class AdminAudit(db.Model):
    """Audit trail for admin mutations (GM plan C-Phase 4).

    Written by admin mutations, read via the Admin → Activity tab.
    """

    __tablename__ = "admin_audit"
    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=True)
    action = db.Column(db.String(50), nullable=False)
    target_type = db.Column(db.String(50), nullable=True)
    target_id = db.Column(db.Integer, nullable=True)
    summary = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    actor = db.relationship("User", backref=db.backref("audit_entries", lazy=True))


class TrackedChampionship(db.Model):
    """External championship tracked by the daily sync cron (GM plan add-on).

    Pure configuration: tells ``jobs.championship_sync`` which external
    championships to poll. Scraped data lands in the SQLite sidecar
    (``core.external_store``), never in internal tables.
    """

    __tablename__ = "tracked_championships"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    provider = db.Column(db.String(30), nullable=False, default="fip_api")
    comitato_codice = db.Column(db.String(20), nullable=False, default="")
    province_codice = db.Column(db.String(20), nullable=False, default="MI")
    codice_campionato = db.Column(db.String(20), nullable=False, default="")
    codice_fase = db.Column(db.String(20), nullable=False, default="1")
    codice_girone = db.Column(db.String(20), nullable=False, default="")
    season_label = db.Column(db.String(20), nullable=False, default="")
    display_name = db.Column(db.String(150), nullable=False, default="")
    # FIP sesso (M/F). Playbasket rows always store "M". Added after the
    # dropdown-only rework; auto-migrated by add_missing_columns().
    sesso = db.Column(db.String(5), nullable=False, default="M",
                      server_default=text("'M'"))
    active = db.Column(db.Boolean, nullable=False, default=True,
                       server_default=text("true"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow,
                           nullable=False)

    __table_args__ = (db.UniqueConstraint(
        "team_id", "provider", "comitato_codice", "province_codice",
        "codice_campionato", "codice_fase", "codice_girone",
        "season_label", "sesso"),)

    team = db.relationship("Team", backref=db.backref(
        "tracked_championships", lazy=True))


def log_admin_action(actor, action: str, summary: str,
                     target_type: str | None = None,
                     target_id: int | None = None,
                     organization_id: int | None = None):
    """Best-effort audit write; never breaks the calling mutation."""
    try:
        entry = AdminAudit(
            actor_id=getattr(actor, "id", None),
            organization_id=organization_id if organization_id is not None
            else getattr(actor, "organization_id", None),
            action=action,
            target_type=target_type,
            target_id=target_id,
            summary=summary,
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        db.session.rollback()


class SystemSetting(db.Model):
    __tablename__ = "system_settings"
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.String(255), nullable=True)
    description = db.Column(db.String(255), nullable=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=True)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    @classmethod
    def get_value(cls, key, default=None):
        setting = cls.query.filter_by(key=key).first()
        return setting.value if setting else default

    @classmethod
    def set_value(cls, key, value, description=None):
        setting = cls.query.filter_by(key=key).first()
        if not setting:
            setting = cls(key=key, value=value, description=description)
            db.session.add(setting)
        else:
            setting.value = value
            if description:
                setting.description = description
        db.session.commit()
        return setting


class Game(db.Model):
    __tablename__ = "games"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    date = db.Column(db.String(10), nullable=False)
    opponent = db.Column(db.String(100), nullable=False)
    team_score = db.Column(db.Integer, nullable=False)
    opponent_score = db.Column(db.Integer, nullable=False)
    result = db.Column(db.String(1), nullable=False)
    game_type = db.Column(db.String(20), nullable=False)
    sort_date = db.Column(db.String(10), nullable=False)
    source = db.Column(db.String(20), default="IMPORT")
    schema_version = db.Column(db.Integer, default=1)
    season_id = db.Column(db.Integer, db.ForeignKey("seasons.id"), nullable=True)

    team = db.relationship("Team", backref=db.backref("games", lazy=True))
    season = db.relationship("Season", backref=db.backref("games", lazy=True))

    @property
    def score_display(self):
        return f"{self.team_score} - {self.opponent_score}"


class PlayerStat(db.Model):
    __tablename__ = "player_stats"
    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("games.id"), nullable=False)
    player_name = db.Column(db.String(100), nullable=False)
    points = db.Column(db.Integer, default=0)
    minutes = db.Column(db.String(10))
    reb = db.Column(db.Integer, default=0)
    ast = db.Column(db.Integer, default=0)
    fgm = db.Column(db.Integer, default=0)
    fga = db.Column(db.Integer, default=0)
    fg_percent = db.Column(db.Float, default=0)
    tpm = db.Column(db.Integer, default=0)
    tpa = db.Column(db.Integer, default=0)
    tp_percent = db.Column(db.Float, default=0)
    ftm = db.Column(db.Integer, default=0)
    fta = db.Column(db.Integer, default=0)
    ft_percent = db.Column(db.Float, default=0)
    oreb = db.Column(db.Integer, default=0)
    dreb = db.Column(db.Integer, default=0)
    stl = db.Column(db.Integer, default=0)
    blk = db.Column(db.Integer, default=0)
    tov = db.Column(db.Integer, default=0)
    pf = db.Column(db.Integer, default=0)
    plus_minus = db.Column(db.Integer, default=0)
    reb_conceded = db.Column(db.Integer, default=0)

    game = db.relationship("Game", backref=db.backref("stats", lazy=True))


class Play(db.Model):
    """A team-scoped playbook play.

    Tenant isolation: every Play belongs to one team (team_id) and all
    lookups MUST filter by (id, team_id) or (team_id, name) — see
    web/routes/api_v1.py and core/services/game_service.py. Never use
    Play.query.get(id) or Play.query.filter_by(name=...) alone; both leak
    cross-team rows (Play hijack).

    Uniqueness: the intended constraint is UNIQUE(team_id, name)
    (uq_plays_team_name). Fresh databases get it via create_all(); existing
    deployments are migrated by scripts/migrate.py::migrate_plays_team_unique
    (dupe check, drop legacy global index on name, create composite).
    Code enforces scoping (team-filtered SELECTs plus IntegrityError
    retry-SELECT in game_service._create_scoped_play) so the model change
    never breaks an old database at runtime.
    """

    __tablename__ = "plays"
    __table_args__ = (
        db.UniqueConstraint("team_id", "name", name="uq_plays_team_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    # NOTE: legacy global unique=True removed in favour of the composite
    # above. Fresh create_all() gets the composite; existing databases are
    # migrated by scripts/migrate.py::migrate_plays_team_unique.
    # Code-level team scoping + IntegrityError handling keeps old DBs working.
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)
    play_type = db.Column(db.String(50), default="Offense")
    source = db.Column(db.String(20), default="imported")
    image_filename = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    canvas_data = db.Column(db.JSON, nullable=True)
    diagram_svg = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    court_type = db.Column(db.String(10), default="half", server_default="half", nullable=False)
    difficulty = db.Column(db.String(20), server_default="Medium", nullable=False)
    personnel_required = db.Column(db.Text, nullable=True)
    tags = db.Column(db.Text, nullable=True)

    team = db.relationship("Team", backref=db.backref("plays", lazy=True))
    sequences = db.relationship("PlaySequence", backref="play", cascade="all, delete-orphan", lazy=True)


class PlaySequence(db.Model):
    __tablename__ = "play_sequences"
    id = db.Column(db.Integer, primary_key=True)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id"), nullable=False)
    sequence_number = db.Column(db.Integer, nullable=False)
    element_data = db.Column(db.JSON, nullable=True)
    caption = db.Column(db.String(255), nullable=True)
    # Static SVG snapshot of this phase, captured at save time so PDF
    # exports can storyboard the animation without a canvas runtime.
    svg_snapshot = db.Column(db.Text, nullable=True)


class PlayType(db.Model):
    __tablename__ = "play_types"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    name = db.Column(db.String(50), unique=True, nullable=False)

    team = db.relationship("Team", backref=db.backref("play_types", lazy=True))


class TrainingSession(db.Model):
    """A scheduled training session (practice) for a team."""

    __tablename__ = "training_sessions"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    session_date = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD
    start_time = db.Column(db.String(5), nullable=True)  # HH:MM
    location = db.Column(db.String(150), nullable=True)
    focus = db.Column(db.String(50), nullable=True)  # e.g. Offense/Defense
    notes = db.Column(db.Text, nullable=True)
    post_notes = db.Column(db.Text, nullable=True)  # debrief written after the session
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    team = db.relationship("Team", backref=db.backref("training_sessions", lazy=True))
    segments = db.relationship(
        "TrainingSegment", backref="session", cascade="all, delete-orphan",
        order_by="TrainingSegment.position", lazy=True)
    attendance = db.relationship(
        "TrainingAttendance", backref="session", cascade="all, delete-orphan",
        lazy=True)


class TrainingSegment(db.Model):
    """One timed agenda block inside a training session, optionally linked
    to a play from the playbook (drill to run)."""

    __tablename__ = "training_segments"
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("training_sessions.id"), nullable=False)
    position = db.Column(db.Integer, nullable=False, default=0)
    title = db.Column(db.String(150), nullable=False)
    duration_min = db.Column(db.Integer, nullable=True)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id", ondelete="SET NULL"), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    play = db.relationship("Play")


class TrainingAttendance(db.Model):
    """Per-player attendance row for a training session."""

    __tablename__ = "training_attendance"
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("training_sessions.id"), nullable=False)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id", ondelete="CASCADE"), nullable=False)
    status = db.Column(db.String(20), default="present", server_default="present", nullable=False)

    player = db.relationship("Player")

    __table_args__ = (
        db.UniqueConstraint("session_id", "player_id", name="uq_attendance_session_player"),
    )


class TrainingSegmentTemplate(db.Model):
    """Reusable agenda block saved from a training session, per team."""

    __tablename__ = "training_segment_templates"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    duration_min = db.Column(db.Integer, nullable=True)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id", ondelete="SET NULL"), nullable=True)
    category = db.Column(db.String(50), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    usage_count = db.Column(db.Integer, default=0, server_default="0", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    team = db.relationship("Team", backref=db.backref("training_segment_templates", lazy=True))
    play = db.relationship("Play")

    __table_args__ = (
        db.UniqueConstraint("team_id", "title", name="uq_segment_template_team_title"),
    )


class ShotEvent(db.Model):
    __tablename__ = "shot_events"
    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("games.id"), nullable=False)
    player_name = db.Column(db.String(100))
    shot_type = db.Column(db.String(10))
    result = db.Column(db.String(10))
    points = db.Column(db.Integer, default=0)
    x_loc = db.Column(db.Float, nullable=True)
    y_loc = db.Column(db.Float, nullable=True)
    zone = db.Column(db.String(50), nullable=True)
    # Side of the shot when the writer knows it (live-v2 sends HOME/AWAY).
    # NULL on legacy rows is treated as our team's shot.
    team = db.Column(db.String(10), nullable=True)
    quarter = db.Column(db.Integer)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id"), nullable=True)

    game = db.relationship("Game", backref=db.backref("shots", lazy=True))
    play = db.relationship("Play", backref=db.backref("shot_events", lazy=True))


class GameEvent(db.Model):
    __tablename__ = "game_events"
    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("games.id"), nullable=False)
    event_type = db.Column(db.String(50))
    player_name = db.Column(db.String(100), nullable=True)
    detail = db.Column(db.String(255), nullable=True)
    timestamp = db.Column(db.BigInteger, default=0)
    shot_attempt = db.Column(db.String(10), nullable=True)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id"), nullable=True)
    quarter = db.Column(db.Integer, nullable=True)
    time_remaining = db.Column(db.String(10), nullable=True)
    score_margin = db.Column(db.Integer, nullable=True)
    possession_number = db.Column(db.Integer, nullable=True)
    game_seconds = db.Column(db.Integer, nullable=True)
    x_loc = db.Column(db.Float, nullable=True)
    y_loc = db.Column(db.Float, nullable=True)
    zone = db.Column(db.String(50), nullable=True)
    lineup_segment_id = db.Column(db.Integer, db.ForeignKey("lineup_segments.id"), nullable=True)

    game = db.relationship("Game", backref=db.backref("events", lazy=True))
    play = db.relationship("Play", backref=db.backref("game_events", lazy=True))
    lineup_segment = db.relationship("LineupSegment", backref=db.backref("events", lazy=True))


class LineupSegment(db.Model):
    """Tracks exactly which 5 players are on the floor at every moment"""

    __tablename__ = "lineup_segments"
    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("games.id"), nullable=False)
    start_timestamp = db.Column(db.BigInteger, nullable=False)
    end_timestamp = db.Column(db.BigInteger, nullable=True)
    quarter = db.Column(db.Integer, nullable=True)
    players = db.Column(db.JSON, nullable=False)
    lineup_hash = db.Column(db.String(64), nullable=False)

    points_scored = db.Column(db.Integer, default=0)
    points_allowed = db.Column(db.Integer, default=0)
    possessions = db.Column(db.Integer, default=0)
    reb_conceded = db.Column(db.Integer, default=0)
    duration_seconds = db.Column(db.Integer, default=0)
    lineup_id = db.Column(db.Integer, db.ForeignKey("lineups.id"), nullable=True)

    game = db.relationship("Game", backref=db.backref("lineup_segments", lazy=True))


class Lineup(db.Model):
    """Multi-game lineup tracking with cached stats"""

    __tablename__ = "lineups"
    __table_args__ = (
        db.UniqueConstraint("team_id", "lineup_hash", name="uq_lineups_team_hash"),
    )
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    lineup_hash = db.Column(db.String(64), nullable=False)
    players = db.Column(db.JSON, nullable=False)
    display_name = db.Column(db.String(100), nullable=True)
    is_starting = db.Column(db.Boolean, default=False)

    total_seconds = db.Column(db.Integer, default=0)
    total_possessions = db.Column(db.Integer, default=0)
    points_scored = db.Column(db.Integer, default=0)
    points_allowed = db.Column(db.Integer, default=0)
    games_played = db.Column(db.Integer, default=0)
    segment_count = db.Column(db.Integer, default=0)

    ortg = db.Column(db.Float, default=0)
    drtg = db.Column(db.Float, default=0)
    net_rating = db.Column(db.Float, default=0)

    fgm = db.Column(db.Integer, default=0)
    fga = db.Column(db.Integer, default=0)
    tpm = db.Column(db.Integer, default=0)
    tpa = db.Column(db.Integer, default=0)
    ftm = db.Column(db.Integer, default=0)
    fta = db.Column(db.Integer, default=0)
    oreb = db.Column(db.Integer, default=0)
    dreb = db.Column(db.Integer, default=0)
    ast = db.Column(db.Integer, default=0)
    stl = db.Column(db.Integer, default=0)
    blk = db.Column(db.Integer, default=0)
    tov = db.Column(db.Integer, default=0)
    reb_conceded = db.Column(db.Integer, default=0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_updated = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    team = db.relationship("Team", backref=db.backref("lineups", lazy=True))
    segments = db.relationship("LineupSegment", backref="lineup_ref", lazy=True)


class Possession(db.Model):
    """Distinct possession tracking for pace-adjusted stats"""

    __tablename__ = "possessions"
    id = db.Column(db.Integer, primary_key=True)
    game_id = db.Column(db.Integer, db.ForeignKey("games.id"), nullable=False)
    start_event_id = db.Column(db.Integer, db.ForeignKey("game_events.id"), nullable=False)
    end_event_id = db.Column(db.Integer, db.ForeignKey("game_events.id"), nullable=True)
    team_possession = db.Column(db.Boolean, default=True)
    quarter = db.Column(db.Integer, nullable=True)
    points = db.Column(db.Integer, default=0)
    play_id = db.Column(db.Integer, db.ForeignKey("plays.id"), nullable=True)

    game = db.relationship("Game", backref=db.backref("possessions", lazy=True))
    start_event = db.relationship("GameEvent", foreign_keys=[start_event_id])
    end_event = db.relationship("GameEvent", foreign_keys=[end_event_id])
    play = db.relationship("Play", backref=db.backref("possessions", lazy=True))


class ShotZone(db.Model):
    """Expected point values for different court zones"""

    __tablename__ = "shot_zones"
    id = db.Column(db.Integer, primary_key=True)
    zone_name = db.Column(db.String(50), unique=True, nullable=False)
    zone_type = db.Column(db.String(20), nullable=False)
    expected_value = db.Column(db.Float, nullable=False)
    description = db.Column(db.String(255), nullable=True)
    x_min = db.Column(db.Float, nullable=True)
    x_max = db.Column(db.Float, nullable=True)
    y_min = db.Column(db.Float, nullable=True)
    y_max = db.Column(db.Float, nullable=True)


class PlayerLineupStats(db.Model):
    """Aggregated stats for a player during a specific lineup segment"""

    __tablename__ = "player_lineup_stats"
    id = db.Column(db.Integer, primary_key=True)
    lineup_segment_id = db.Column(db.Integer, db.ForeignKey("lineup_segments.id"), nullable=False)
    player_name = db.Column(db.String(100), nullable=False)

    points = db.Column(db.Integer, default=0)
    fga = db.Column(db.Integer, default=0)
    fgm = db.Column(db.Integer, default=0)
    tpa = db.Column(db.Integer, default=0)
    tpm = db.Column(db.Integer, default=0)
    fta = db.Column(db.Integer, default=0)
    ftm = db.Column(db.Integer, default=0)
    oreb = db.Column(db.Integer, default=0)
    dreb = db.Column(db.Integer, default=0)
    ast = db.Column(db.Integer, default=0)
    stl = db.Column(db.Integer, default=0)
    blk = db.Column(db.Integer, default=0)
    tov = db.Column(db.Integer, default=0)
    reb_conceded = db.Column(db.Integer, default=0)

    lineup_segment = db.relationship("LineupSegment", backref=db.backref("player_stats", lazy=True))


class WhatsAppGroup(db.Model):
    """WhatsApp groups registered per team for broadcasting notifications."""

    __tablename__ = "whatsapp_groups"
    id          = db.Column(db.Integer, primary_key=True)
    team_id     = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    group_name  = db.Column(db.String(100), nullable=False)
    group_wa_id = db.Column(db.String(50), nullable=False)
    active      = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    team = db.relationship("Team", backref=db.backref("whatsapp_groups", lazy=True))


class Player(db.Model):
    """Player model for managing player information and performance reports"""

    __tablename__ = "players"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    name = db.Column(db.String(100), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=True)
    active = db.Column(db.Boolean, default=True, server_default="1", nullable=False)
    notification_channel = db.Column(
        db.String(20), nullable=False, default="email",
        server_default="email"
    )
    whatsapp_phone = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    team = db.relationship("Team", backref=db.backref("players", lazy=True))

    def __repr__(self):
        return f"<Player {self.name}>"


class ShareLink(db.Model):
    """Expiring, revocable, read-only public link for a game or player."""

    __tablename__ = "share_links"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    target_type = db.Column(db.String(10), nullable=False)
    target_id = db.Column(db.Integer, nullable=False)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    expires_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.utcnow() + timedelta(days=7),
    )
    revoked = db.Column(db.Boolean, nullable=False, default=False,
                        server_default=text("false"))
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    team = db.relationship("Team", backref=db.backref("share_links", lazy=True))

    @property
    def is_expired(self):
        return datetime.utcnow() >= self.expires_at

    def __repr__(self):
        return f"<ShareLink {self.target_type}:{self.target_id} revoked={self.revoked}>"


class DevelopmentGoal(db.Model):
    """Per-player development goal over a rolling window of games.

    Example: Anna / ft_percent >= 75.0 over the next 5 games. Progress is
    computed live from PlayerStat rows; nothing is cached on the row.
    """

    __tablename__ = "development_goals"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)
    player_name = db.Column(db.String(100), nullable=False)
    metric = db.Column(db.String(20), nullable=False)
    target = db.Column(db.Float, nullable=False)
    window = db.Column(db.Integer, nullable=False, default=5,
                       server_default="5")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    team = db.relationship("Team", backref=db.backref("development_goals",
                                                      lazy=True))

    def __repr__(self):
        return (f"<DevelopmentGoal {self.player_name} {self.metric} "
                f">= {self.target} ({self.window}g)>")


class GoogleDriveConnection(db.Model):
    """A user's linked Google account, for exporting PDFs to their own Drive.

    Tokens are stored encrypted (Fernet, keyed on GOOGLE_DRIVE_TOKEN_KEY) —
    a refresh token is a long-lived credential and the app must never persist
    it in the clear. Decryption/refresh lives in core/services/drive_service.py;
    this model only holds the ciphertext.

    Only the drive.file scope is requested, so the app can see and write files
    it created itself and nothing else in the user's Drive.
    """

    __tablename__ = "google_drive_connections"

    STATUS_ACTIVE = "active"
    STATUS_NEEDS_REAUTH = "needs_reauth"
    STATUS_REVOKED = "revoked"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True)
    refresh_token_enc = db.Column(db.Text, nullable=False)
    access_token_enc = db.Column(db.Text, nullable=True)
    token_uri = db.Column(db.String(255), nullable=True)
    scopes = db.Column(db.String(500), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    # Level-1 folder in the user's Drive; team/leaf folders nest beneath it.
    root_folder_id = db.Column(db.String(255), nullable=True)
    # Cached Drive folder ids for the nested path, keyed "<doc_type>:<team_id>".
    # Avoids a files().list() round trip on every single upload.
    folder_cache = db.Column(db.Text, nullable=True)
    google_email = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default=STATUS_ACTIVE,
                       server_default=STATUS_ACTIVE)
    # Master switch. Individual document types are governed by
    # GoogleDriveDocPref; this is the user's "sync anything at all" opt-in.
    auto_upload = db.Column(db.Boolean, nullable=False, default=False,
                            server_default=text("false"))
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow,
                           nullable=False)

    user = db.relationship("User", backref=db.backref("drive_connection", uselist=False,
                                                     lazy=True))

    __table_args__ = (
        db.UniqueConstraint("user_id", name="uq_drive_connection_user"),
    )

    @property
    def is_active(self) -> bool:
        return self.status == self.STATUS_ACTIVE

    def __repr__(self):
        return (f"<GoogleDriveConnection user={self.user_id} "
                f"status={self.status}>")


class GoogleDriveDocPref(db.Model):
    """Per-user opt-in for one document type from the DOC_SYNC_TYPES registry.

    Kept separate from the connection's auto_upload master switch so a user can
    archive training PDFs but not season reports. Adding a synced artefact type
    later is a registry entry plus a call site, not a schema change.
    """

    __tablename__ = "google_drive_doc_prefs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    doc_type = db.Column(db.String(50), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False,
                        server_default=text("false"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow,
                           nullable=False)

    __table_args__ = (
        db.UniqueConstraint("user_id", "doc_type", name="uq_drive_doc_pref"),
    )

    def __repr__(self):
        return (f"<GoogleDriveDocPref user={self.user_id} "
                f"{self.doc_type} enabled={self.enabled}>")


class GoogleDriveSyncState(db.Model):
    """Per-user record of the last successful Drive sync of one artefact.

    Deliberately keyed by user as well as artefact. Two coaches on the same
    team export the same session, but each has their *own* Drive — the file id
    that matters for "update in place" is the one in the exporting user's
    Drive, not a shared one. Storing this on the artefact itself makes the two
    users fight over the same row and ping-pong 404s.

    ``team_name`` snapshots the folder path at sync time so a later team
    rename cannot fork the tree and orphan the file.
    """

    __tablename__ = "google_drive_sync_states"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    doc_type = db.Column(db.String(50), nullable=False)
    # Logical artefact identity, e.g. "training_session".
    target_type = db.Column(db.String(50), nullable=False)
    target_id = db.Column(db.Integer, nullable=False)
    drive_file_id = db.Column(db.String(255), nullable=True)
    synced_at = db.Column(db.DateTime, nullable=True)
    team_name = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow,
                           nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "doc_type", "target_type", "target_id",
            name="uq_drive_sync_state",
        ),
    )

    def __repr__(self):
        return (f"<GoogleDriveSyncState user={self.user_id} "
                f"{self.doc_type} {self.target_type}:{self.target_id}>")

