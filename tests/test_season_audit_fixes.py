"""Season audit recommendations 2-7 regression tests.

Covers:
- 2: remaining un-scoped read surfaces (advanced analytics/API, PDFs, NL,
     scout, lineup/team PDF) honor the season scope / session selector.
- 3: cross-team scoping still holds when a season filter is added.
- 4: org season_convention (sept-june vs calendar) is actually applied.
- 5: lifecycle hardening: strict dates, active-season auto-promotion,
     uniqueness of active season on import, audit log entries.
- 6: coaching scope defaults + docs/terminology alignment.
- 7: regression coverage for these paths.
"""

import json
from datetime import date
from io import BytesIO

import pytest

from core.models import (
    AdminAudit,
    Game,
    GameEvent,
    Lineup,
    LineupSegment,
    Organization,
    PlayerStat,
    Play,
    Possession,
    Season,
    ShotEvent,
    Team,
    db,
)
from core.services.season_service import (
    create_season,
    delete_season,
    ensure_default_season,
    get_active_season,
    resolve_season_id,
    season_name_for_date,
    set_active_season,
)


def _game(team_id, season_id, *, opponent, sort_date, date=None,
          game_type="Season", team_score=80, opponent_score=70):
    game = Game(
        team_id=team_id,
        season_id=season_id,
        date=date or sort_date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result="W" if team_score >= opponent_score else "L",
        game_type=game_type,
        sort_date=sort_date,
        source="MANUAL",
    )
    db.session.add(game)
    db.session.flush()
    return game


def _stat(game_id, player_name, *, points=10, minutes="30:00",
          fga=8, fta=2, tov=1):
    stat = PlayerStat(
        game_id=game_id,
        player_name=player_name,
        minutes=minutes,
        points=points,
        fgm=4,
        fga=fga,
        fg_percent=50.0,
        tpm=1,
        tpa=2,
        tp_percent=50.0,
        ftm=1,
        fta=fta,
        ft_percent=50.0,
        oreb=1,
        dreb=4,
        reb=5,
        ast=2,
        stl=1,
        blk=0,
        tov=tov,
        pf=2,
        plus_minus=5,
    )
    db.session.add(stat)
    db.session.flush()
    return stat


@pytest.fixture
def two_season_scope(db_session, default_team):
    s1 = create_season(
        default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
    )
    s2 = create_season(
        default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
        set_active=True,
    )
    g1 = _game(default_team.id, s1.id, opponent="Old Opp",
               sort_date="2024-11-01", date="01-11-2024")
    g2 = _game(default_team.id, s2.id, opponent="New Opp",
               sort_date="2025-11-01", date="01-11-2025")
    _stat(g1.id, "OldGuy", points=10)
    _stat(g2.id, "NewGuy", points=30)
    db.session.commit()
    return s1, s2, g1, g2


def _capture_pdf(mocker, module):
    captured = {}
    html_instance = mocker.MagicMock()
    html_instance.write_pdf.return_value = b"%PDF-1.4\nmock"
    mocker.patch.object(module, "HTML", return_value=html_instance)

    def fake_render(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html></html>"

    mocker.patch.object(module, "render_template", side_effect=fake_render)
    return captured


# ---------------------------------------------------------------------------
# Recommendation 4/5 — lifecycle, convention, audit
# ---------------------------------------------------------------------------


class TestSeasonLifecycleHardening:
    def test_strict_date_validation(self, db_session, default_team):
        for bad_start, bad_end in (
            ("2025/01/01", "2025-12-31"),
            ("2025-02-30", "2025-12-31"),
            ("2025-01-01", "2025-13-01"),
            ("garbage", "2025-12-31"),
        ):
            with pytest.raises(ValueError):
                create_season(default_team.id, "Bad", bad_start, bad_end)

    def test_delete_active_auto_promotes_newest_remaining(
        self, db_session, default_team
    ):
        old = create_season(
            default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
        )
        active = create_season(
            default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
            set_active=True,
        )
        newest = create_season(
            default_team.id, "2026/2027", "2026-09-01", "2027-06-30"
        )
        delete_season(default_team.id, active.id)
        assert get_active_season(default_team.id).id == newest.id
        assert Season.query.get(old.id) is not None
        assert newest.id != old.id

    def test_resolve_invalid_explicit_falls_back_not_null(
        self, db_session, default_team
    ):
        s1 = create_season(
            default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
        )
        active = create_season(
            default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
            set_active=True,
        )
        assert resolve_season_id(default_team.id, 999999,
                                 "2024-11-15") == s1.id
        assert resolve_season_id(default_team.id, "not-an-id",
                                 "2031-01-01") == active.id
        assert resolve_season_id(default_team.id, 999999) == active.id

    def test_calendar_convention_drives_default_season(
        self, db_session, default_org, default_team
    ):
        default_org.season_convention = "calendar"
        db_session.commit()
        season = ensure_default_season(default_team.id, "2026-03-15")
        assert season.name == "2026/2027"
        assert season.start_date == "2026-01-01"
        assert season.end_date == "2026-12-31"
        assert season_name_for_date("2026-03-15", "calendar") == (
            "2026/2027", "2026-01-01", "2026-12-31"
        )

    def test_calendar_catalog_label(self):
        from core import championship_catalog as catalog_mod

        assert catalog_mod.current_season_label(
            date(2027, 1, 15), "calendar"
        ) == "2027/2028"
        assert catalog_mod.current_season_label(
            date(2027, 1, 15), "sept-june"
        ) == "2026/2027"

    def test_calendar_season_plan_has_twelve_months(
        self, auth_client, db_session, default_org, default_team
    ):
        default_org.season_convention = "calendar"
        db_session.commit()
        _game(default_team.id, None, opponent="July Opp",
              sort_date="2026-07-15")
        db_session.commit()
        resp = auth_client.get("/coaching/season-plan?season_id=ALL")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["convention"] == "calendar"
        assert len(data["months"]) == 12
        assert data["months"][0]["month"] == "Jan"
        assert data["summary"]["total_games"] == 1

    def test_admin_season_mutations_are_audited(
        self, admin_client, db_session, default_team
    ):
        resp = admin_client.post(
            "/seasons/create",
            data={"name": "2026/2027", "start_date": "2026-09-01",
                  "end_date": "2027-06-30", "set_active": "on"},
        )
        assert resp.status_code == 302
        created = Season.query.filter_by(
            team_id=default_team.id, name="2026/2027"
        ).one()
        assert AdminAudit.query.filter_by(
            action="season.create", target_id=created.id
        ).first() is not None

        resp = admin_client.post(
            "/seasons/create",
            data={"name": "2027/2028", "start_date": "2027-09-01",
                  "end_date": "2028-06-30"},
        )
        assert resp.status_code == 302
        second = Season.query.filter_by(
            team_id=default_team.id, name="2027/2028"
        ).one()
        resp = admin_client.post(f"/seasons/{second.id}/activate")
        assert resp.status_code == 302
        assert AdminAudit.query.filter_by(
            action="season.activate", target_id=second.id
        ).first() is not None

        resp = admin_client.post(f"/seasons/{second.id}/delete")
        assert resp.status_code == 302
        assert AdminAudit.query.filter_by(
            action="season.delete", target_id=second.id
        ).first() is not None

    def test_org_import_keeps_single_active_season(
        self, db_session, default_org, default_team
    ):
        from core.services.org_transfer_service import (
            export_organizations,
            import_organizations,
        )

        Season.query.filter_by(team_id=default_team.id).delete()
        db_session.add_all([
            Season(team_id=default_team.id, name="2024/2025",
                   start_date="2024-09-01", end_date="2025-06-30",
                   is_active=True),
            Season(team_id=default_team.id, name="2025/2026",
                   start_date="2025-09-01", end_date="2026-06-30",
                   is_active=True),
        ])
        db_session.commit()
        bundle = export_organizations([default_org.id])
        imported, _ = import_organizations(bundle)
        new_team = Team.query.filter_by(organization_id=imported[0].id).one()
        new_seasons = Season.query.filter_by(team_id=new_team.id).all()
        assert len(new_seasons) == 2
        assert sum(1 for s in new_seasons if s.is_active) == 1
        assert max(new_seasons, key=lambda s: s.start_date).is_active


# ---------------------------------------------------------------------------
# Recommendation 2/3 — read surfaces honor season + stay team-scoped
# ---------------------------------------------------------------------------


class TestSeasonScopedReadSurfaces:
    def test_advanced_analytics_page_filters_players_and_games(
        self, auth_client, two_season_scope
    ):
        s1, _, _, _ = two_season_scope
        resp = auth_client.get(f"/advanced-analytics?season={s1.id}")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "OldGuy" in body
        assert "NewGuy" not in body
        assert "Old Opp" in body
        assert "New Opp" not in body

    def test_advanced_api_player_stats_and_pps_scope(
        self, auth_client, two_season_scope
    ):
        s1, s2, _, _ = two_season_scope
        pps = auth_client.get(
            f"/api/advanced/player/OldGuy/pps?game_type=ALL&season={s1.id}"
        )
        assert pps.status_code == 200
        assert pps.get_json()["total_points"] == 10

        # NewGuy has no stats in season 1.
        missing = auth_client.get(
            f"/api/advanced/player/NewGuy/advanced?game_type=ALL"
            f"&season={s1.id}"
        )
        assert missing.status_code == 404

        # Session selector applies without an explicit ?season=.
        with auth_client.session_transaction() as sess:
            sess["current_season_id"] = s2.id
        advanced = auth_client.get(
            "/api/advanced/player/NewGuy/advanced?game_type=ALL"
        )
        assert advanced.status_code == 200
        assert advanced.get_json()["season_stats"]["points"] == 30

    def test_advanced_clutch_and_lineups_scope(
        self, auth_client, db_session, two_season_scope, default_team
    ):
        s1, s2, g1, g2 = two_season_scope
        for game, player in ((g1, "OldClutch"), (g2, "NewClutch")):
            db_session.add(GameEvent(
                game_id=game.id, event_type="SHOT_2PT",
                shot_attempt="made", player_name=player,
                quarter=4, time_remaining="1:00", score_margin=-2,
                timestamp=100,
            ))
        lineups = []
        for idx, (game, name) in enumerate(
            ((g1, "Old Lineup"), (g2, "New Lineup"))
        ):
            lineup = Lineup(
                team_id=default_team.id, lineup_hash=f"hash-{idx}",
                players=[f"P{idx}a", f"P{idx}b", f"P{idx}c", f"P{idx}d",
                         f"P{idx}e"],
                display_name=name, total_possessions=20,
                total_seconds=600, net_rating=5.0,
            )
            db_session.add(lineup)
            db_session.flush()
            db_session.add(LineupSegment(
                game_id=game.id, start_timestamp=0, end_timestamp=100,
                quarter=1, players=lineup.players, lineup_hash=lineup.lineup_hash,
                lineup_id=lineup.id, duration_seconds=600, possessions=20,
            ))
            lineups.append(lineup)
        db_session.commit()

        clutch = auth_client.get(
            f"/api/advanced/clutch/season?game_type=Season&season={s1.id}"
        )
        assert clutch.status_code == 200
        players = [r["player"] for r in clutch.get_json()["players"]]
        assert players == ["OldClutch"]

        lineups_resp = auth_client.get(
            f"/api/advanced/lineups?game_type=ALL&season={s1.id}"
        )
        assert lineups_resp.status_code == 200
        names = [l["display_name"] for l in lineups_resp.get_json()["lineups"]]
        assert names == ["Old Lineup"]

        card = auth_client.get(
            f"/api/advanced/lineup/{lineups[0].id}?season={s1.id}"
        )
        assert card.status_code == 200
        assert [g["opponent"] for g in card.get_json()["games"]] == ["Old Opp"]
        card_other = auth_client.get(
            f"/api/advanced/lineup/{lineups[1].id}?season={s1.id}"
        )
        assert card_other.status_code == 200
        assert card_other.get_json()["games"] == []

    def test_pdf_builders_scope_by_season_and_team(
        self, db_session, mocker, default_org, default_team
    ):
        from core import advanced_pdf_reports
        from core.models import ShotEvent

        # Same player name on another team must never leak into the PDF.
        other_team = Team(name="Other", organization_id=default_org.id,
                          slug="other-season-team")
        db_session.add(other_team)
        db_session.flush()
        other_game = _game(other_team.id, None, opponent="Other Opp",
                           sort_date="2024-11-01")
        _stat(other_game.id, "OldGuy", points=99)
        _stat(other_game.id, "OtherGuy", points=77)

        s1 = create_season(
            default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
        )
        s2 = create_season(
            default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
            set_active=True,
        )
        g1 = _game(default_team.id, s1.id, opponent="Old Opp",
                   sort_date="2024-11-01")
        g2 = _game(default_team.id, s2.id, opponent="New Opp",
                   sort_date="2025-11-01")
        _stat(g1.id, "OldGuy", points=10)
        _stat(g2.id, "NewGuy", points=30)
        # Clutch events for each season.
        for game, player in ((g1, "OldClutch"), (g2, "NewClutch")):
            db_session.add(GameEvent(
                game_id=game.id, event_type="SHOT_2PT",
                shot_attempt="made", player_name=player,
                quarter=4, time_remaining="1:00", score_margin=-2,
                timestamp=100,
            ))
        db_session.add(ShotEvent(
            game_id=g1.id, player_name="OldGuy", shot_type="3pt",
            result="made", points=3, x_loc=430, y_loc=280, quarter=1,
        ))
        db_session.commit()

        captured = _capture_pdf(mocker, advanced_pdf_reports)
        advanced_pdf_reports.AdvancedPDFReports.generate_season_trend_report(
            game_type="Season", team_id=default_team.id, season_id=s1.id
        )
        ctx = captured["context"]
        assert ctx["total_games"] == 1
        assert set(ctx["player_trends"]) == {"OldGuy"}

        captured = _capture_pdf(mocker, advanced_pdf_reports)
        advanced_pdf_reports.AdvancedPDFReports.generate_clutch_report(
            game_type="Season", team_id=default_team.id, season_id=s1.id
        )
        rows = captured["context"]["clutch_stats"]
        assert [r["player"] for r in rows] == ["OldClutch"]

        captured = _capture_pdf(mocker, advanced_pdf_reports)
        advanced_pdf_reports.AdvancedPDFReports.generate_player_scouting_card(
            "OldGuy", game_type="Season", team_id=default_team.id,
            season_id=s1.id,
        )
        assert captured["context"]["games_played"] == 1
        assert captured["context"]["stats"]["points"] == 10

    def test_pdf_routes_pass_selected_season(
        self, auth_client, mocker, two_season_scope
    ):
        from web.routes import reports as reports_mod

        s1, _, _, _ = two_season_scope
        captured = []

        def fake(*args, **kwargs):
            captured.append(kwargs)
            return ("report.pdf", b"%PDF-1.4")

        mocker.patch.object(
            reports_mod, "generate_season_trend_report_bytes", side_effect=fake
        )
        resp = auth_client.get(
            f"/reports/season/trends.pdf?game_type=Season&season={s1.id}"
        )
        assert resp.status_code == 200
        assert captured[-1]["season_id"] == s1.id

    def test_scout_report_season_scope(
        self, auth_client, db_session, default_team
    ):
        from core.scout_report import build_scout

        s1 = create_season(
            default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
        )
        s2 = create_season(
            default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
            set_active=True,
        )
        _game(default_team.id, s1.id, opponent="Same Opp",
              sort_date="2024-11-01", team_score=70, opponent_score=60)
        _game(default_team.id, s2.id, opponent="Same Opp",
              sort_date="2025-11-01", team_score=90, opponent_score=80)
        db_session.commit()

        ctx = build_scout("Same Opp", default_team.id, 5, season_id=s2.id)
        assert ctx["record"]["wins"] == 1
        assert ctx["record"]["games"][0]["team_score"] == 90

        resp = auth_client.get(
            f"/reports/scout/Same%20Opp?season={s1.id}"
        )
        assert resp.status_code == 200
        assert resp.data.startswith(b"%PDF")

    def test_nl_query_season_scope_and_validation(
        self, auth_client, two_season_scope
    ):
        s1, s2, _, _ = two_season_scope
        resp = auth_client.post("/coaching/nl-query", json={
            "query": "who scores most?", "game_type": "ALL",
            "season_id": s1.id,
        })
        assert resp.status_code == 200
        assert resp.get_json()["data"]["player"] == "OldGuy"

        # Session selector applies when season_id is omitted.
        with auth_client.session_transaction() as sess:
            sess["current_season_id"] = s2.id
        resp = auth_client.post("/coaching/nl-query", json={
            "query": "who scores most?", "game_type": "ALL",
        })
        assert resp.status_code == 200
        assert resp.get_json()["data"]["player"] == "NewGuy"

        bad = auth_client.post("/coaching/nl-query", json={
            "query": "who scores most?", "season_id": 999999,
        })
        assert bad.status_code == 404

    def test_coaching_defaults_to_active_then_session(
        self, auth_client, db_session, two_season_scope, default_team
    ):
        s1, s2, g1, g2 = two_season_scope
        play = Play(team_id=default_team.id, name="Horns",
                    play_type="Offense")
        db_session.add(play)
        db_session.flush()
        for idx, game in enumerate((g1, g2), 1):
            event = GameEvent(
                game_id=game.id, event_type="shot", timestamp=idx,
                player_name="X",
            )
            db_session.add(event)
            db_session.flush()
            db_session.add(Possession(
                game_id=game.id, start_event_id=event.id,
                team_possession=True, quarter=1, points=2,
                play_id=play.id,
            ))
        db_session.commit()
        # s2 is active -> play-effectiveness defaults to s2.
        resp = auth_client.get("/coaching/play-effectiveness?game_type=ALL")
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 1
        # Selecting s1 in session switches the default scope.
        with auth_client.session_transaction() as sess:
            sess["current_season_id"] = s1.id
        resp = auth_client.get("/coaching/play-effectiveness?game_type=ALL")
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 1
        assert resp.get_json()["plays"][0]["possessions"] == 1
        # Explicit season_id still overrides the session.
        resp = auth_client.get(
            f"/coaching/play-effectiveness?game_type=ALL&season_id={s2.id}"
        )
        assert resp.status_code == 200
        assert resp.get_json()["plays"][0]["possessions"] == 1

    def test_team_pdf_route_passes_season_when_selected(
        self, auth_client, mocker, two_season_scope, default_team
    ):
        s1, _, _, _ = two_season_scope
        instance = mocker.MagicMock()
        instance.generate_team_report_pdf.return_value = BytesIO(
            b"%PDF-1.4\nmock"
        )
        mocker.patch(
            "web.routes.pdf_export.PlaysBasedPDFGenerator",
            return_value=instance,
        )
        with auth_client.session_transaction() as sess:
            sess["current_season_id"] = s1.id
        resp = auth_client.get("/api/pdf/team")
        assert resp.status_code == 200
        instance.generate_team_report_pdf.assert_called_once_with(
            team_id=default_team.id, season_id=s1.id
        )

    def test_team_pdf_builder_scopes_by_season(
        self, db_session, default_team
    ):
        from core.pdf_exports import PlaysBasedPDFGenerator

        s1 = create_season(
            default_team.id, "2024/2025", "2024-09-01", "2025-06-30"
        )
        s2 = create_season(
            default_team.id, "2025/2026", "2025-09-01", "2026-06-30",
            set_active=True,
        )
        _game(default_team.id, s1.id, opponent="A", sort_date="2024-11-01",
              team_score=60, opponent_score=50)
        _game(default_team.id, s2.id, opponent="B", sort_date="2025-11-01",
              team_score=90, opponent_score=80)
        db_session.commit()
        generator = PlaysBasedPDFGenerator()
        stats = generator._calculate_team_stats(
            team_id=default_team.id, season_id=s1.id
        )
        assert stats["total_games"] == 1
        assert stats["ppg"] == 60
