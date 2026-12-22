"""Platform health — aggregate cache, usage metering, sync probe, GDPR."""

import json

import pytest

from core.aggregate_cache import cached_four_factors, invalidate
from core.models import Player, PlayerStat, db
from core.usage_meter import COUNTERS, bump, get_usage


class TestAggregateCache:
    def test_cached_same_object(self, db_session, sample_game,
                                sample_player_stats):
        invalidate()
        first = cached_four_factors([sample_game.id])
        second = cached_four_factors([sample_game.id])
        assert first is second
        assert "efg_pct" in first

    def test_different_key_recomputes(self, db_session, sample_game,
                                      sample_player_stats):
        invalidate()
        one = cached_four_factors([sample_game.id])
        other = cached_four_factors([sample_game.id, sample_game.id + 999])
        assert one is not other

    def test_invalidate_clears(self, db_session, sample_game,
                               sample_player_stats):
        invalidate()
        first = cached_four_factors([sample_game.id])
        invalidate()
        assert cached_four_factors([sample_game.id]) is not first
        assert cached_four_factors([sample_game.id]) == first

    def test_empty_games(self, db_session):
        invalidate()
        assert cached_four_factors([]) == {}


class TestUsageMeter:
    def test_bump_and_read(self, db_session):
        before = get_usage()["halftime_shares"]
        assert bump("halftime_shares") == before + 1
        assert get_usage()["halftime_shares"] == before + 1

    def test_all_counters_present(self, db_session):
        assert set(get_usage()) == set(COUNTERS)

    def test_unknown_counter(self, db_session):
        with pytest.raises(ValueError):
            bump("nope")


class TestSyncProbe:
    def test_shape(self, client):
        resp = client.get("/health/sync")
        assert resp.status_code in (200, 503)
        data = json.loads(resp.data)
        assert data["status"] in ("ok", "stale", "unknown")

    def _patch(self, monkeypatch, snapshot, whatsapp="open"):
        import core.services.whatsapp_service as wa
        import core.sync_diff as sync_diff

        monkeypatch.setattr(sync_diff, "sync_health_snapshot",
                            lambda championship_id=None: snapshot)
        monkeypatch.setattr(wa, "get_connection_state", lambda: whatsapp)

    def test_ok_200(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "championships": [{
                "id": 1, "display_name": "Fresh Champ",
                "stale": False, "recent_errors": [],
            }],
            "count": 1,
        })
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["whatsapp"] == "open"
        assert data["count"] == 1
        assert set(data) == {"status", "whatsapp", "count"}
        assert "error" not in data
        assert "Fresh Champ" not in resp.get_data(as_text=True)

    def test_stale_503(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "championships": [{
                "id": 2, "display_name": "Old Champ",
                "stale": True, "recent_errors": [],
            }],
            "count": 1,
        }, whatsapp="connecting")
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = json.loads(resp.data)
        assert data["status"] == "stale"
        assert data["whatsapp"] == "connecting"
        assert data["count"] == 1
        assert set(data) == {"status", "whatsapp", "count"}

    def test_recent_errors_503(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "championships": [{
                "id": 3, "display_name": "Erroring Champ",
                "stale": False, "recent_errors": ["boom"],
            }],
            "count": 1,
        })
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = json.loads(resp.data)
        assert data["status"] == "stale"
        assert data["count"] == 1
        assert set(data) == {"status", "whatsapp", "count"}
        assert "recent_errors" not in resp.get_data(as_text=True)

    def test_unknown_503(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "error": "sidecar unavailable: no db",
            "championships": [],
        }, whatsapp="unknown")
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = json.loads(resp.data)
        assert data["status"] == "unknown"
        assert "error" not in data
        assert "sidecar unavailable" not in resp.get_data(as_text=True)
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 0
        assert set(data) == {"status", "whatsapp", "count"}

    def test_snapshot_exception_and_whatsapp_defensive(
            self, client, monkeypatch):
        import core.services.whatsapp_service as wa
        import core.sync_diff as sync_diff

        def boom(championship_id=None):
            raise RuntimeError("db exploded")

        def wa_boom():
            raise RuntimeError("wa exploded")

        monkeypatch.setattr(sync_diff, "sync_health_snapshot", boom)
        monkeypatch.setattr(wa, "get_connection_state", wa_boom)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = json.loads(resp.data)
        assert data["status"] == "unknown"
        assert "error" not in data
        assert "db exploded" not in resp.get_data(as_text=True)
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 0
        assert set(data) == {"status", "whatsapp", "count"}

    def test_non_dict_championship_entries_ignored(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "championships": [
                "not-a-dict", None, 42,
                {"id": 7, "display_name": "Fresh", "stale": False,
                 "recent_errors": []},
            ],
            "count": 4,
        })
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["count"] == 1
        assert set(data) == {"status", "whatsapp", "count"}

    def test_non_list_recent_errors_normalized(self, client, monkeypatch):
        self._patch(monkeypatch, {
            "championships": [
                {"id": 8, "display_name": "Weird", "stale": False,
                 "recent_errors": "boom"},
                {"id": 9, "display_name": "Weirder", "stale": False,
                 "recent_errors": {"oops": True}},
            ],
            "count": 2,
        })
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["count"] == 2
        assert set(data) == {"status", "whatsapp", "count"}

    def test_check_script_runs(self, capsys):
        from jobs.check_sync_health import main
        rc = main(["--championship", "999999"])
        assert rc == 2  # unknown id must not report healthy
        assert "championships" in capsys.readouterr().out

    def test_usage_scoped_per_team(self, db_session, default_org,
                                   default_team):
        from core.models import Organization, Team
        from core.usage_meter import bump, get_usage
        org_b = Organization(name="Org B", slug="org-b")
        db_session.add(org_b)
        db_session.flush()
        team_b = Team(name="Team B", organization_id=org_b.id, slug="team-b")
        db_session.add(team_b)
        db_session.commit()
        assert bump("halftime_shares", team_id=default_team.id) == 1
        assert bump("halftime_shares", team_id=default_team.id) == 2
        assert bump("halftime_shares", team_id=team_b.id) == 1
        assert get_usage(team_id=default_team.id)["halftime_shares"] == 2
        assert get_usage(team_id=team_b.id)["halftime_shares"] == 1

    def test_ambiguous_player_name_refused(self, client, mocker):
        import core.models as models
        from web.routes.api_v1 import _ambiguous_player_name
        from types import SimpleNamespace
        mock_query = mocker.MagicMock()
        mock_query.filter.return_value.first.return_value = object()
        mocker.patch.object(models, "Player")
        models.Player.query = mock_query
        resp, status = _ambiguous_player_name(
            SimpleNamespace(id=1, name="Dup"), team_id=1)
        assert status == 409
        assert "shared" in resp.get_json()["error"]

    def test_unambiguous_player_name_passes(self, client, db_session,
                                            default_team):
        from core.models import Player
        from web.routes.api_v1 import _ambiguous_player_name
        player = Player(team_id=default_team.id, name="Solo Solo")
        db_session.add(player)
        db_session.commit()
        assert _ambiguous_player_name(player, default_team.id) is None


class TestGdpr:
    def _player(self, db_session, default_team):
        player = Player(team_id=default_team.id, name="Erased Ernie",
                        email="ernie@t.com")
        db_session.add(player)
        db_session.commit()
        return player

    def test_export_gm(self, admin_client, db_session, default_team,
                       sample_game, sample_player_stats):
        player = self._player(db_session, default_team)
        resp = admin_client.get(f"/api/v1/players/{player.id}/export")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["player"]["email"] == "ernie@t.com"
        assert data["games_played"] == 0

    def test_export_includes_stats(self, admin_client, db_session,
                                   default_team, sample_game):
        from core.models import Game
        game = Game.query.get(sample_game.id)
        db_session.add(PlayerStat(game_id=game.id, player_name="Erased Ernie",
                                  points=7, minutes="10:00"))
        player = self._player(db_session, default_team)
        db_session.commit()
        data = json.loads(admin_client.get(
            f"/api/v1/players/{player.id}/export").data)
        assert data["games_played"] == 1

    def test_export_forbidden_for_coach(self, auth_client, db_session,
                                        default_team):
        player = self._player(db_session, default_team)
        assert auth_client.get(
            f"/api/v1/players/{player.id}/export").status_code == 403

    def test_export_404(self, admin_client):
        assert admin_client.get(
            "/api/v1/players/999999/export").status_code == 404

    def test_delete_removes_player_and_stats(self, admin_client, db_session,
                                             default_team, sample_game):
        from core.models import Game
        game = Game.query.get(sample_game.id)
        db_session.add(PlayerStat(game_id=game.id, player_name="Erased Ernie",
                                  points=7, minutes="10:00"))
        player = self._player(db_session, default_team)
        db_session.commit()
        resp = admin_client.delete(f"/api/v1/players/{player.id}")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data == {"success": True, "player": "Erased Ernie",
                        "stats_removed": 1}
        assert Player.query.get(player.id) is None
        assert PlayerStat.query.filter_by(
            player_name="Erased Ernie").count() == 0

    def test_delete_audited(self, admin_client, db_session, default_team):
        from core.models import AdminAudit
        player = self._player(db_session, default_team)
        admin_client.delete(f"/api/v1/players/{player.id}")
        entry = AdminAudit.query.filter_by(
            action="player.gdpr_delete").first()
        assert entry is not None
        assert "Erased Ernie" in entry.summary
