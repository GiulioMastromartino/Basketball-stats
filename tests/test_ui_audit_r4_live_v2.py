"""R4 UI audit: /live-v2 game context wiring (sync target selection)."""

import re

import pytest

from core.models import Game, Organization, Team, db


def _bootstrap_game_id(html):
    match = re.search(r"gameId:\s*([^,\n]+)", html)
    assert match, "window.V2_BOOTSTRAP gameId missing"
    return match.group(1).strip()


class TestLiveV2GameContext:
    @pytest.mark.integration
    def test_no_game_selected_shows_selector_and_local_only_text(self, auth_client):
        response = auth_client.get("/live-v2")
        assert response.status_code == 200
        html = response.data.decode("utf-8")
        assert 'id="v2-game-select"' in html
        assert "No game selected — events stay on this device" in html
        assert _bootstrap_game_id(html) == "null"

    @pytest.mark.integration
    def test_team_game_id_embeds_game_and_selected_target(self, auth_client, sample_game):
        response = auth_client.get(f"/live-v2?game_id={sample_game.id}")
        assert response.status_code == 200
        html = response.data.decode("utf-8")
        assert _bootstrap_game_id(html) == str(sample_game.id)
        assert f'value="{sample_game.id}"' in html
        assert sample_game.opponent in html
        assert f"Syncing to vs {sample_game.opponent} — {sample_game.date}" in html
        assert "No game selected — events stay on this device" in html  # still selectable

    @pytest.mark.integration
    def test_cross_team_game_id_is_not_accepted_or_leaked(self, auth_client, db_session):
        other_org = Organization(name="Other Org Live", slug="other-org-live")
        db.session.add(other_org)
        db.session.flush()
        other_team = Team(
            name="Other Team Live", organization_id=other_org.id, slug="other-team-live"
        )
        db.session.add(other_team)
        db.session.flush()
        other_game = Game(
            date="21-02-2024",
            opponent="Secret Cross Team Rivals",
            team_score=80,
            opponent_score=79,
            result="W",
            game_type="Season",
            sort_date="2024-02-21",
            source="MANUAL",
            team_id=other_team.id,
        )
        db.session.add(other_game)
        db.session.commit()

        response = auth_client.get(f"/live-v2?game_id={other_game.id}")
        assert response.status_code == 200
        html = response.data.decode("utf-8")
        assert _bootstrap_game_id(html) == "null"
        assert "Secret Cross Team Rivals" not in html
        assert f'value="{other_game.id}"' not in html
        assert "No game selected — events stay on this device" in html

    @pytest.mark.integration
    @pytest.mark.parametrize("raw", ["abc", "0", "999999", "-5", "1.5"])
    def test_invalid_game_id_handled_safely(self, auth_client, raw):
        response = auth_client.get(f"/live-v2?game_id={raw}")
        assert response.status_code == 200
        html = response.data.decode("utf-8")
        assert _bootstrap_game_id(html) == "null"
        assert "No game selected — events stay on this device" in html
        # Standalone live-v2 page does not render flashes; ensure no stale
        # warning is queued for the next base-template page.
        with auth_client.session_transaction() as sess:
            assert not sess.get("_flashes")

    @pytest.mark.integration
    def test_games_list_contains_team_games_recent_first(self, auth_client, db_session, default_team):
        older = Game(
            date="01-01-2024",
            opponent="Older Opponent",
            team_score=60,
            opponent_score=58,
            result="W",
            game_type="Season",
            sort_date="2024-01-01",
            source="MANUAL",
            team_id=default_team.id,
        )
        newer = Game(
            date="01-03-2024",
            opponent="Newer Opponent",
            team_score=70,
            opponent_score=68,
            result="W",
            game_type="Season",
            sort_date="2024-03-01",
            source="MANUAL",
            team_id=default_team.id,
        )
        db.session.add_all([older, newer])
        db.session.commit()

        response = auth_client.get("/live-v2")
        assert response.status_code == 200
        html = response.data.decode("utf-8")
        assert "Newer Opponent" in html and "Older Opponent" in html
        assert html.index("Newer Opponent") < html.index("Older Opponent")


class TestLiveV2JsAuditFixes:
    @pytest.mark.integration
    def test_init_flushes_pending_and_empty_roster_is_user_friendly(self, auth_client):
        response = auth_client.get("/static/js/live_game_v2.js")
        assert response.status_code == 200
        js = response.data.decode("utf-8")
        init_match = re.search(r"function initLiveGameV2\(\) \{(.*?)\n  \}", js, re.S)
        assert init_match, "initLiveGameV2 not found"
        assert "flushPending();" in init_match.group(1)
        assert "No players — TODO(v2)" not in js
        assert "No players on the roster yet." in js

    @pytest.mark.integration
    def test_persisted_state_is_scoped_per_game_bucket(self, auth_client):
        response = auth_client.get("/static/js/live_game_v2.js")
        assert response.status_code == 200
        js = response.data.decode("utf-8")

        boot_match = re.search(r"function bootIds\(\) \{(.*?)\n  \}", js, re.S)
        assert boot_match, "bootIds not found"
        assert "getGameId()" in boot_match.group(1)

        key_match = re.search(r"function storageKey\(\) \{(.*?)\n  \}", js, re.S)
        assert key_match, "storageKey not found"
        key_body = key_match.group(1)
        assert "ids.gameId" in key_body
        assert '"none"' in key_body

        persist_match = re.search(r"function persist\(\) \{(.*?)\n  \}", js, re.S)
        assert persist_match, "persist not found"
        assert "gameId: ids.gameId" in persist_match.group(1)

        restore_match = re.search(r"function restore\(\) \{(.*?)\n  \}\n", js, re.S)
        assert restore_match, "restore not found"
        restore_body = restore_match.group(1)
        assert "s.gameId === undefined" in restore_body
        assert "s.gameId !== ids.gameId" in restore_body

        # Same-game restored entries are still flushed on init.
        init_match = re.search(r"function initLiveGameV2\(\) \{(.*?)\n  \}", js, re.S)
        assert init_match and "flushPending();" in init_match.group(1)
