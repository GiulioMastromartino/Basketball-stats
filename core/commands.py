import click
import os
import re
from flask.cli import with_appcontext
from core.models import User, Organization, Team, OrganizationMembership, TeamAssignment, PlayType, db, bcrypt

DEFAULT_PLAY_TYPES = ["Offense", "Defense", "Special"]


def _slugify(value, fallback="default"):
    """Turn a display name into a url-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return slug or fallback


def _unique_org_slug(base_slug, exclude_id=None):
    """Return a slug not used by another organization."""
    candidate = base_slug
    suffix = 2
    while True:
        query = Organization.query.filter_by(slug=candidate)
        if exclude_id is not None:
            query = query.filter(Organization.id != exclude_id)
        if query.first() is None:
            return candidate
        candidate = f"{base_slug}-{suffix}"
        suffix += 1


def _unique_team_slug(org_id, base_slug, exclude_id=None):
    """Return a slug not used by another team in the organization."""
    candidate = base_slug
    suffix = 2
    while True:
        query = Team.query.filter_by(organization_id=org_id, slug=candidate)
        if exclude_id is not None:
            query = query.filter(Team.id != exclude_id)
        if query.first() is None:
            return candidate
        candidate = f"{base_slug}-{suffix}"
        suffix += 1


def _ensure_default_organization_and_team():
    """Resolve or create the default organization and team.

    ``organizations.slug`` is NOT NULL/UNIQUE and legacy rows may predate the
    constraint, so repair a missing slug instead of failing the seed. The team
    is always scoped to the resolved organization: PlayTypes and the admin
    assignment are team-scoped and must never leak across tenants.
    """
    org_name = os.getenv("DEFAULT_ORG_NAME", "Default Organization")
    team_name = os.getenv("DEFAULT_TEAM_NAME", "Default Team")

    org = Organization.query.filter_by(name=org_name).order_by(Organization.id).first()
    if org is None:
        org = Organization.query.order_by(Organization.id).first()
    if org is None:
        org = Organization(
            name=org_name,
            slug=_unique_org_slug(_slugify(org_name, "default-organization")),
        )
        db.session.add(org)
        db.session.flush()
    elif not org.slug:
        org.slug = _unique_org_slug(
            _slugify(org.name, "default-organization"), exclude_id=org.id
        )
        db.session.flush()

    team = Team.query.filter_by(name=team_name, organization_id=org.id).first()
    if team is None:
        team = Team.query.filter_by(
            organization_id=org.id, slug="default-team"
        ).first()
    if team is None:
        team = Team.query.filter_by(organization_id=org.id).order_by(Team.id).first()
    if team is None:
        team = Team(
            name=team_name,
            organization_id=org.id,
            slug=_unique_team_slug(org.id, "default-team"),
        )
        db.session.add(team)
        db.session.flush()

    # Commit org/team so the PlayType rows can reference a persisted team.
    db.session.commit()
    return org, team


def _ensure_play_types(team):
    """Ensure the default PlayTypes exist and belong to ``team``.

    ``play_types.name`` is globally unique. A row with no owner (legacy
    nullable schema) can be safely linked to ``team``; a row owned by another
    team must be left untouched and reported as a conflict instead of being
    transferred (which would silently strip that team of its PlayType).
    Returns ``(created, linked, conflicts)`` name lists.
    """
    created = []
    linked = []
    conflicts = []
    for name in DEFAULT_PLAY_TYPES:
        play_type = PlayType.query.filter_by(name=name).first()
        if play_type is None:
            db.session.add(PlayType(name=name, team_id=team.id))
            created.append(name)
        elif play_type.team_id == team.id:
            continue
        elif play_type.team_id is None:
            play_type.team_id = team.id
            linked.append(name)
        else:
            conflicts.append(name)
    if created or linked:
        db.session.commit()
    return created, linked, conflicts


@click.command("seed")
@with_appcontext
def seed_command():
    """Seed the database with default data, admin user, and plays."""
    click.echo("Seeding database...")

    # 1. Ensure the default Organization + Team exist FIRST: PlayType.team_id
    # is NOT NULL, so PlayTypes cannot be inserted before a team exists.
    org, team = _ensure_default_organization_and_team()

    # 2. Seed PlayTypes scoped to the default team (idempotent, repairs legacy
    # rows that are missing/pointing at a different team).
    created_types, linked_types, conflict_types = _ensure_play_types(team)
    if created_types:
        click.echo(
            f"Seeded PlayTypes for team '{team.name}': {', '.join(created_types)}"
        )
    if linked_types:
        click.echo(
            f"Linked existing PlayTypes to team '{team.name}': {', '.join(linked_types)}"
        )
    if conflict_types:
        click.echo(
            "Warning: left PlayTypes owned by another team unchanged: "
            + ", ".join(conflict_types)
        )
    if not created_types and not linked_types and not conflict_types:
        click.echo(f"PlayTypes already exist for team '{team.name}'")

    # 3. Seed Admin
    env_email = os.getenv("ADMIN_EMAIL")
    env_user = os.getenv("ADMIN_USERNAME", "admin")
    env_pass = os.getenv("ADMIN_PASSWORD")

    final_email = env_email or "admin@local.com"
    final_pass = env_pass or "admin123"

    user = User.query.filter_by(username=env_user).first()

    if not user:
        click.echo(f"Creating new admin: {env_user}")
        hashed_pw = bcrypt.generate_password_hash(final_pass).decode("utf-8")

        new_admin = User(
            username=env_user,
            email=final_email,
            password_hash=hashed_pw,
            organization_id=org.id,
        )
        db.session.add(new_admin)
        db.session.flush()

        membership = OrganizationMembership(
            user_id=new_admin.id, organization_id=org.id, is_gm=True
        )
        db.session.add(membership)

        ta = TeamAssignment(user_id=new_admin.id, team_id=team.id, is_coach=True)
        db.session.add(ta)

        db.session.commit()
        click.echo("Admin created successfully.")
    else:
        updates = False
        if env_email and user.email != env_email:
            user.email = env_email
            updates = True
            click.echo(f"Updated admin email to {env_email}")

        if env_pass:
            # Force update hash to ensure match
            user.password_hash = bcrypt.generate_password_hash(env_pass).decode("utf-8")
            updates = True
            click.echo("Updated admin password from environment.")

        if updates:
            db.session.commit()
            click.echo("Admin updated.")
        else:
            click.echo("Admin already up to date.")

    click.echo("Seeding complete.")
