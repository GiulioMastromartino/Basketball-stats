import re
import sys
import os
from pathlib import Path

# Add project root to path
sys.path.append(str(Path(__file__).parent.parent))

from web import create_app
from core.models import db, bcrypt, User, Organization, Team, OrganizationMembership, TeamAssignment, PlayType


def _slugify(value, fallback="default"):
    """Turn a display name into a url-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return slug or fallback


def _unique_org_slug(base_slug, exclude_id=None):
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


def ensure_default_organization_and_team():
    """Return (org, team), creating/reusing them safely.

    ``organizations.slug`` is NOT NULL/UNIQUE and ``teams.slug`` is unique per
    organization; legacy rows may predate those constraints and have no slug.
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
        print(f"  ✓ Created organization: {org_name}")
    else:
        if not org.slug:
            org.slug = _unique_org_slug(
                _slugify(org.name, "default-organization"), exclude_id=org.id
            )
            db.session.flush()
        print(f"  ✓ Organization ready: {org.name}")

    team = Team.query.filter_by(name=team_name, organization_id=org.id).first()
    if team is None:
        team = Team.query.filter_by(organization_id=org.id, slug="default-team").first()
    if team is None:
        # Never reuse a team that belongs to another organization: scope the
        # fallback to this org, otherwise PlayTypes/admin assignments would
        # leak across tenants.
        team = (
            Team.query.filter_by(organization_id=org.id)
            .order_by(Team.id)
            .first()
        )
    if team is None:
        team = Team(
            name=team_name,
            organization_id=org.id,
            slug=_unique_team_slug(org.id, "default-team"),
        )
        db.session.add(team)
        db.session.flush()
        print(f"  ✓ Created team: {team_name}")
    else:
        print(f"  ✓ Team ready: {team.name}")

    db.session.commit()
    return org, team


def seed_db():
    app = create_app()
    with app.app_context():
        print("Seeding database...")

        # 1. Ensure the default organization and team exist first: PlayType has
        # a NOT NULL team_id FK and organizations.slug is NOT NULL/UNIQUE.
        print("\n[Multi-Tenant] Setting up default organization and team...")
        org, team = ensure_default_organization_and_team()

        # 2. Seed PlayTypes scoped to the default team. PlayType.name is
        # globally unique, so look up by name and repair legacy rows missing
        # team_id instead of inserting a duplicate.
        play_type_names = ["Offense", "Defense", "Special"]
        created_pts = []
        repaired_pts = []
        for t_name in play_type_names:
            pt = PlayType.query.filter_by(name=t_name).first()
            if pt is None:
                db.session.add(PlayType(name=t_name, team_id=team.id))
                created_pts.append(t_name)
            elif pt.team_id is None:
                pt.team_id = team.id
                repaired_pts.append(t_name)
        if created_pts or repaired_pts:
            db.session.commit()
            if created_pts:
                print(f"Seeded default PlayTypes: {', '.join(created_pts)}")
            if repaired_pts:
                print(f"Linked existing PlayTypes to team: {', '.join(repaired_pts)}")
        else:
            print("PlayTypes already exist")

        # 3. Seed/Fix Admin
        env_email = os.getenv("ADMIN_EMAIL")
        env_user = os.getenv("ADMIN_USERNAME", "admin")
        env_pass = os.getenv("ADMIN_PASSWORD")

        # Fallbacks
        final_email = env_email or "admin@local.com"
        final_pass = env_pass or "admin123"

        user = User.query.filter_by(username=env_user).first()

        if not user:
            print(f"Seeding NEW admin...")
            hashed_pw = bcrypt.generate_password_hash(final_pass).decode("utf-8")

            new_admin = User(
                username=env_user,
                email=final_email,
                password_hash=hashed_pw,
                organization_id=org.id,
            )
            db.session.add(new_admin)
            db.session.flush()

            membership = OrganizationMembership.query.filter_by(
                user_id=new_admin.id, organization_id=org.id
            ).first()
            if not membership:
                membership = OrganizationMembership(
                    user_id=new_admin.id, organization_id=org.id, is_gm=True
                )
                db.session.add(membership)

            ta = TeamAssignment.query.filter_by(
                user_id=new_admin.id, team_id=team.id
            ).first()
            if not ta:
                ta = TeamAssignment(
                    user_id=new_admin.id, team_id=team.id, is_coach=True
                )
                db.session.add(ta)

            db.session.commit()
            print("=" * 40)
            print(f"ADMIN CREATED -> User: {env_user}")
            print("=" * 40)
        else:
            updates = False
            # Sync Email
            if env_email and user.email != env_email:
                user.email = env_email
                updates = True
                print(f"-> Syncing Admin Email to: {env_email}")

            # Sync Password
            if env_pass:
                if not user.check_password(env_pass):
                    user.password_hash = bcrypt.generate_password_hash(env_pass).decode(
                        "utf-8"
                    )
                    updates = True
                    print(f"-> Syncing Admin Password to env variable")

            if not user.organization_id:
                user.organization_id = org.id
                updates = True

            membership = OrganizationMembership.query.filter_by(
                user_id=user.id, organization_id=org.id
            ).first()
            if not membership:
                membership = OrganizationMembership(
                    user_id=user.id, organization_id=org.id, is_gm=True
                )
                db.session.add(membership)
                updates = True

            ta = TeamAssignment.query.filter_by(
                user_id=user.id, team_id=team.id
            ).first()
            if not ta:
                ta = TeamAssignment(
                    user_id=user.id, team_id=team.id, is_coach=True
                )
                db.session.add(ta)
                updates = True

            if updates:
                db.session.commit()
                print("Admin credentials synchronized.")
            else:
                print("Admin credentials already up to date.")


if __name__ == "__main__":
    seed_db()
