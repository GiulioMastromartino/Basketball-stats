import io
import json
import unittest

from web import create_app, db
from core.models import (
    User, Organization, Team, OrganizationMembership, TeamAssignment,
    Game, Player, PlayerStat, TrainingSession, TrainingAttendance,
)


def make_ctx(testcase, username="training_r4_user"):
    app = create_app('testing')
    app.config['WTF_CSRF_ENABLED'] = False
    client = app.test_client()
    ctx = app.app_context()
    ctx.push()
    db.create_all()

    org = Organization(name="Test Org", slug="test-org")
    db.session.add(org)
    db.session.flush()
    team = Team(name="Test Team", organization_id=org.id, slug="test-team")
    db.session.add(team)
    db.session.flush()

    user = User(username=username, email=f'{username}@example.com', organization_id=org.id)
    user.set_password('password')
    db.session.add(user)
    db.session.flush()
    db.session.add(OrganizationMembership(
        user_id=user.id, organization_id=org.id, is_gm=False))
    db.session.add(TeamAssignment(user_id=user.id, team_id=team.id))
    db.session.commit()

    with client.session_transaction() as sess:
        sess['current_team_id'] = team.id

    login_resp = client.post('/auth/login', data={
        'username': username, 'password': 'password'}, follow_redirects=True)
    if b'Welcome back' not in login_resp.data and b'Dashboard' not in login_resp.data:
        raise RuntimeError(f"Login failed. Status: {login_resp.status_code}")
    testcase.team_id = team.id
    return app, client, ctx


class TestTrainingRosterAuditR4(unittest.TestCase):
    def setUp(self):
        self.app, self.client, self.app_context = make_ctx(self)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def _create_session(self, title="R4 Practice", date="2026-10-01"):
        resp = self.client.post('/trainings/new', data={
            'title': title, 'session_date': date, 'start_time': '18:00',
            'location': 'Main gym', 'focus': 'Offense', 'notes': '',
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        ts = TrainingSession.query.filter_by(title=title).first()
        self.assertIsNotNone(ts)
        return ts

    def _add_game_with_stats(self, team_id, player_names, opponent="Rivals"):
        game = Game(
            team_id=team_id, date="2026-09-20", opponent=opponent,
            team_score=80, opponent_score=70, result="W",
            game_type="regular", sort_date="2026-09-20",
        )
        db.session.add(game)
        db.session.flush()
        for name in player_names:
            db.session.add(PlayerStat(
                game_id=game.id, player_name=name, points=10))
        db.session.commit()
        return game

    def test_seed_attendance_creates_players_from_player_stats(self):
        ts = self._create_session()
        self._add_game_with_stats(
            self.team_id, ["Stat Alice", "stat alice", "Stat Bob"])
        self.assertEqual(Player.query.filter_by(team_id=self.team_id).count(), 0)

        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Roster loaded (2 added).', resp.data)

        players = Player.query.filter_by(team_id=self.team_id, active=True).all()
        self.assertEqual(sorted(p.name for p in players), ["Stat Alice", "Stat Bob"])
        for p in players:
            self.assertIsNone(p.email)

        atts = TrainingAttendance.query.filter_by(session_id=ts.id).all()
        self.assertEqual(len(atts), 2)
        self.assertTrue(all(a.status == 'present' for a in atts))
        att_names = sorted(a.player.name for a in atts)
        self.assertEqual(att_names, ["Stat Alice", "Stat Bob"])

        # rerun is idempotent: still 2 players and 2 attendance rows
        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertIn(b'Roster loaded (0 added).', resp.data)
        self.assertEqual(Player.query.filter_by(team_id=self.team_id).count(), 2)
        self.assertEqual(TrainingAttendance.query.filter_by(session_id=ts.id).count(), 2)

    def test_seed_attendance_prefers_existing_player_spelling(self):
        ts = self._create_session()
        db.session.add(Player(name="Jamie Doe", team_id=self.team_id, active=True))
        db.session.commit()
        self._add_game_with_stats(self.team_id, ["jamie doe"])

        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertIn(b'Roster loaded (1 added).', resp.data)
        self.assertEqual(Player.query.filter_by(team_id=self.team_id).count(), 1)
        att = TrainingAttendance.query.filter_by(session_id=ts.id).one()
        self.assertEqual(att.player.name, "Jamie Doe")

    def test_seed_attendance_without_roster_warns_and_detail_hints(self):
        ts = self._create_session()
        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'No active roster players were found', resp.data)
        self.assertNotIn(b'Roster loaded (0 added).', resp.data)
        self.assertEqual(TrainingAttendance.query.filter_by(session_id=ts.id).count(), 0)

        resp = self.client.get(f'/trainings/{ts.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Admin', resp.data)
        self.assertIn(b'Players', resp.data)
        # Non-GM users cannot add players, so no Admin link; they are told to ask a GM.
        self.assertNotIn(b'/admin/players', resp.data)
        self.assertIn(b'Ask a GM', resp.data)

    def test_seed_attendance_detail_shows_load_roster_guidance_when_stats_exist(self):
        ts = self._create_session()
        self._add_game_with_stats(self.team_id, ["Stat Player"])
        resp = self.client.get(f'/trainings/{ts.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'No attendance tracked', resp.data)
        self.assertIn(b'load the roster', resp.data)
        self.assertNotIn(b'Add players in Admin', resp.data)

    def test_seed_attendance_skips_cross_team_name_collision(self):
        ts = self._create_session()
        other_org = Organization(name="Other Org", slug="other-org")
        db.session.add(other_org)
        db.session.flush()
        other_team = Team(name="Other Team", organization_id=other_org.id, slug="other-team")
        db.session.add(other_team)
        db.session.flush()
        other_player = Player(name="Shared Name", team_id=other_team.id, active=True)
        db.session.add(other_player)
        db.session.commit()

        self._add_game_with_stats(self.team_id, ["Shared Name", "Local Player"])

        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Shared Name', resp.data)
        self.assertIn(b'another team', resp.data)

        # other team's Player is untouched and has no attendance rows
        db.session.refresh(other_player)
        self.assertEqual(other_player.team_id, other_team.id)
        self.assertEqual(
            TrainingAttendance.query.filter_by(player_id=other_player.id).count(), 0)
        self.assertEqual(Player.query.filter_by(name="Shared Name").count(), 1)
        # Local stat player was created and linked on this team
        local = Player.query.filter_by(team_id=self.team_id, name="Local Player").first()
        self.assertIsNotNone(local)
        atts = TrainingAttendance.query.filter_by(session_id=ts.id).all()
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0].player_id, local.id)

    def test_seed_attendance_all_collisions_warns_not_success(self):
        ts = self._create_session()
        other_org = Organization(name="Other Org", slug="other-org-2")
        db.session.add(other_org)
        db.session.flush()
        other_team = Team(name="Other Team", organization_id=other_org.id, slug="other-team-2")
        db.session.add(other_team)
        db.session.flush()
        other_player = Player(name="Blocked Player", team_id=other_team.id, active=True)
        db.session.add(other_player)
        db.session.commit()

        self._add_game_with_stats(self.team_id, ["blocked player"])

        resp = self.client.post(
            f'/trainings/{ts.id}/attendance/seed', follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'No active roster players were found', resp.data)
        self.assertIn(b'another team', resp.data)
        self.assertNotIn(b'Roster loaded', resp.data)
        self.assertEqual(Player.query.filter_by(team_id=self.team_id).count(), 0)
        self.assertEqual(TrainingAttendance.query.filter_by(session_id=ts.id).count(), 0)

    def test_import_session_links_stat_imported_player(self):
        self._add_game_with_stats(self.team_id, ["Stat Import"])
        self.assertEqual(Player.query.filter_by(team_id=self.team_id).count(), 0)
        payload = {
            "kind": "training_session",
            "session": {
                "title": "Imported Session",
                "session_date": "2026-10-02",
                "start_time": None,
                "location": None,
                "focus": None,
                "notes": None,
                "post_notes": None,
                "segments": [],
                "attendance": [
                    {"player": "Stat Import", "status": "present"},
                ],
            },
        }
        resp = self.client.post('/trainings/import', data={
            'session_file': (
                io.BytesIO(json.dumps(payload).encode('utf-8')),
                'training.json'),
        }, content_type='multipart/form-data', follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'imported (0 segments, 1 attendance)', resp.data)
        self.assertNotIn(b'Players not found', resp.data)

        imported = TrainingSession.query.filter_by(title="Imported Session").one()
        atts = TrainingAttendance.query.filter_by(session_id=imported.id).all()
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0].player.name, "Stat Import")
        self.assertEqual(atts[0].player.team_id, self.team_id)
        self.assertEqual(atts[0].status, "present")


if __name__ == '__main__':
    unittest.main()
