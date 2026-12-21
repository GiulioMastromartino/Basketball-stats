"""Regression tests for FB-14 (sync probe), FB-15 (parent digest), FB-16
(share-link role check)."""

from datetime import datetime, timedelta

from core.models import (
    Game,
    OrganizationMembership,
    PlayerStat,
    ShareLink,
    Team,
    TeamAssignment,
    User,
)


# ---------------------------------------------------------------------------
# FB-14: GET /health/sync monitor probe
# ---------------------------------------------------------------------------


def _pin_sidecar(tmp_path, monkeypatch):
    from core import external_store as store

    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "sidecar.db"))
    return store


def _unconfigure_whatsapp(client):
    client.application.config.update(
        EVOLUTION_API_URL="", EVOLUTION_API_KEY="")


class TestHealthSyncProbe:
    def test_empty_sidecar_is_ok_and_includes_whatsapp(
            self, client, tmp_path, monkeypatch):
        _pin_sidecar(tmp_path, monkeypatch)
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")  # no login required
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 0
        assert data["championships"] == []

    def test_fresh_championship_is_ok(self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            champ_id = store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Fresh Champ")
            store.touch_checked(conn, champ_id)
            store.log_sync(conn, champ_id, fetched=2, added=1)
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["count"] == 1
        assert data["championships"][0]["display_name"] == "Fresh Champ"

    def test_stale_championship_is_503_stale(
            self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Stale Champ")
            conn.execute(
                "UPDATE ext_championships SET last_checked="
                "'2000-01-01T00:00:00' WHERE display_name='Stale Champ'")
            conn.commit()
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "stale"
        assert "whatsapp" in data

    def test_recent_sync_error_is_503_stale(
            self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            champ_id = store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Erroring Champ")
            store.touch_checked(conn, champ_id)
            store.log_sync(conn, champ_id, error="upstream timeout")
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "stale"
        assert "upstream timeout" in data["championships"][0]["recent_errors"]

    def test_snapshot_error_is_503_unknown(self, client, monkeypatch):
        def _boom():
            return {"error": "sidecar unavailable: nope", "championships": []}

        monkeypatch.setattr("core.sync_diff.sync_health_snapshot", _boom)
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "unknown"
        assert "sidecar unavailable" in data["error"]

    def test_reports_whatsapp_connection_state(
            self, client, tmp_path, monkeypatch, mocker):
        from core.services import whatsapp_service

        _pin_sidecar(tmp_path, monkeypatch)
        mocker.patch.object(whatsapp_service, "get_connection_state",
                            return_value="open")
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        assert resp.get_json()["whatsapp"] == "open"


