"""Tests for the Settings page."""

import re

import pytest

from wlanpi_webui.app import create_app


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        if self._payload is None:
            raise ValueError("No JSON body")
        return self._payload


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "wlanpi_webui.config.Config.SESSION_KEY_PATH", str(tmp_path / "session_key")
    )
    return create_app()


@pytest.fixture()
def client(app):
    return app.test_client()


def _login(client, monkeypatch):
    from wlanpi_webui.auth import auth

    monkeypatch.setattr(
        auth, "make_api_request", lambda *a, **k: FakeResponse({"status": "success"})
    )
    page = client.get("/login")
    csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    resp = client.post(
        "/login",
        data={"username": "wlanpi", "password": "x", "csrf_token": csrf},
    )
    assert resp.status_code == 302


class TestSettings:
    def test_requires_login(self, client):
        assert client.get("/settings").status_code == 302

    def test_renders(self, client, monkeypatch):
        _login(client, monkeypatch)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"Signed in as" in resp.data
        assert b'data-action="toggle-theme">Switch to dark mode</button>' in resp.data
        assert b"Diagnostics" in resp.data
        assert b"/alerts" in resp.data
        assert b"Log out" in resp.data
        assert b"/debug" not in resp.data
        assert b"/notifications" not in resp.data

    def test_theme_button_names_the_other_theme(self, client, monkeypatch):
        _login(client, monkeypatch)
        client.set_cookie("wlanpi_theme", "dark")
        resp = client.get("/settings")
        assert b'data-action="toggle-theme">Switch to light mode</button>' in resp.data

    def test_power_actions_confirm(self, client, monkeypatch):
        _login(client, monkeypatch)
        resp = client.get("/settings")
        for action, ok in ((b"reboot", b"Reboot"), (b"shutdown", b"Shut down")):
            form = re.search(
                rb'<form[^>]*hx-post="/settings/' + action + rb'"[^>]*>', resp.data
            )
            assert form, action
            assert b"hx-confirm=" in form.group(0)
            assert b'data-confirm-ok="' + ok + b'"' in form.group(0)


class TestAlertsHistory:
    """Alerts and the toast history share one page."""

    def test_notifications_route_is_gone(self, client, monkeypatch):
        _login(client, monkeypatch)
        assert client.get("/notifications").status_code == 404

    def test_alerts_page_carries_the_message_history(self, client, monkeypatch):
        _login(client, monkeypatch)
        resp = client.get("/alerts")
        assert resp.status_code == 200
        assert b"notifications-list" in resp.data

    def test_alerts_partial_has_the_history(self, client, monkeypatch):
        _login(client, monkeypatch)
        resp = client.get("/alerts", headers={"hx-request": "true"})
        assert resp.status_code == 200
        assert b"<html" not in resp.data
        assert b"notifications-list" in resp.data


def _csrf(client):
    with client.session_transaction() as sess:
        return sess["csrf_token"]


class TestSettingsCore:
    def test_renders_clock_and_domain(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        def fake(path, params=None):
            if "timezone/list" in path:
                return {"timezones": ["UTC", "Europe/London"]}
            if "reg-domain/list" in path:
                return {"countries": [{"code": "GB", "name": "United Kingdom"}]}
            if "reg-domain" in path:
                return {"country": "GB"}
            return {"display": "Sun 2026-09-21 20:00 UTC", "timezone": "UTC"}

        monkeypatch.setattr(s, "get_core_json", fake)
        _login(client, monkeypatch)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"Europe/London" in resp.data
        assert b"United Kingdom (GB)" in resp.data
        assert b"Sun 2026-09-21 20:00 UTC" in resp.data

    def test_set_timezone_queues_toast(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        monkeypatch.setattr(s, "post_core_json", lambda *a, **k: {"timezone": "UTC"})
        _login(client, monkeypatch)
        resp = client.post(
            "/settings/timezone",
            data={"timezone": "UTC", "csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/settings")
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"]["message"] == "Timezone set to UTC."

    def test_set_reg_domain_queues_toast(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        monkeypatch.setattr(s, "post_core_json", lambda *a, **k: {"country": "GB"})
        _login(client, monkeypatch)
        resp = client.post(
            "/settings/reg-domain",
            data={"country": "gb", "csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"]["message"] == "Regulatory domain set to GB."

    def test_reboot_failure_queues_warning(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        monkeypatch.setattr(s, "post_core_json", lambda *a, **k: None)
        _login(client, monkeypatch)
        resp = client.post(
            "/settings/reboot",
            data={"csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"]["message"] == "Could not reboot the device."

    def test_writes_require_csrf(self, client, monkeypatch):
        _login(client, monkeypatch)
        assert client.post("/settings/ntp").status_code == 400
        assert client.post("/settings/shutdown").status_code == 400

    def test_disable_ntp_posts_enabled_false(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        calls = {}

        def fake_post(path, json_body=None, params=None):
            calls["path"] = path
            calls["json_body"] = json_body
            return {"ntp_service": False}

        monkeypatch.setattr(s, "post_core_json", fake_post)
        _login(client, monkeypatch)
        resp = client.post(
            "/settings/ntp",
            data={"enabled": "false", "csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert resp.status_code == 302
        assert calls == {
            "path": "/api/v1/system/ntp",
            "json_body": {"enabled": False},
        }
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"]["message"] == "Automatic time sync disabled."

    def test_enable_ntp_defaults_true(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        calls = {}

        def fake_post(path, json_body=None, params=None):
            calls["json_body"] = json_body
            return {"ntp_service": True}

        monkeypatch.setattr(s, "post_core_json", fake_post)
        _login(client, monkeypatch)
        client.post(
            "/settings/ntp",
            data={"csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert calls["json_body"] == {"enabled": True}

    def test_clock_toggle_reflects_ntp_state(self, client, monkeypatch):
        from wlanpi_webui.settings import settings as s

        def fake(path, params=None):
            if "system/ntp" in path:
                return {"ntp_service": True}
            return {}

        monkeypatch.setattr(s, "get_core_json", fake)
        _login(client, monkeypatch)
        resp = client.get("/settings")
        assert b"Clock" in resp.data
        assert b"Disable NTP" in resp.data
        assert b"Enable NTP" not in resp.data


class TestCurrentValueNotInList:
    """A value the lists don't contain must not preselect another entry."""

    def _render(self, client, monkeypatch, country, timezone):
        from wlanpi_webui.settings import settings as s

        def fake(path, params=None):
            if "timezone/list" in path:
                return {"timezones": ["Africa/Abidjan", "UTC"]}
            if path.endswith("/timezone"):
                return {"timezone": timezone}
            if "reg-domain/list" in path:
                return {
                    "countries": [
                        {"code": "AD", "name": "Andorra"},
                        {"code": "GB", "name": "United Kingdom"},
                    ]
                }
            if "reg-domain" in path:
                return {"country": country}
            return {}

        monkeypatch.setattr(s, "get_core_json", fake)
        _login(client, monkeypatch)
        return client.get("/settings").data

    @staticmethod
    def _selected(html, select_id):
        select = re.search(
            rb'<select id="' + select_id + rb'".*?</select>', html, re.DOTALL
        ).group(0)
        return re.findall(rb"<option ([^>]*)selected[^>]*>([^<]*)<", select)

    def test_world_domain_selects_placeholder(self, client, monkeypatch):
        html = self._render(client, monkeypatch, "00", "Europe/Nowhere")
        assert self._selected(html, b"reg-domain-select") == [
            (b'value="" ', b"Choose a country")
        ]
        assert b"World (00), no country set" in html
        assert self._selected(html, b"timezone-select") == [
            (b'value="" ', b"Choose a timezone")
        ]

    def test_known_values_stay_selected(self, client, monkeypatch):
        html = self._render(client, monkeypatch, "GB", "UTC")
        assert b"Choose a country" not in html
        assert b"Choose a timezone" not in html
        assert self._selected(html, b"reg-domain-select") == [
            (b'value="GB" ', b"United Kingdom (GB)")
        ]
        assert self._selected(html, b"timezone-select") == [(b'value="UTC" ', b"UTC")]

    def test_reg_domain_change_confirms(self, client, monkeypatch):
        html = self._render(client, monkeypatch, "GB", "UTC")
        form = re.search(rb'<form[^>]*hx-post="/settings/reg-domain"[^>]*>', html)
        assert b"hx-confirm=" in form.group(0)

    def test_selects_save_only_when_changed(self, client, monkeypatch):
        html = self._render(client, monkeypatch, "GB", "UTC")
        for path in (b"timezone", b"reg-domain"):
            form = re.search(
                rb'<form[^>]*hx-post="/settings/' + path + rb'"[^>]*>', html
            )
            assert b"data-dirty-submit" in form.group(0)


class TestJournalStorage:
    DROPIN = "/etc/systemd/journald.conf.d/90-wlanpi-journal.conf"

    def _page(self, client, monkeypatch, journal):
        from wlanpi_webui.settings import settings as s

        monkeypatch.setattr(
            s,
            "get_core_json",
            lambda path, params=None: journal if path.endswith("/journal") else {},
        )
        _login(client, monkeypatch)
        return client.get("/settings").data.decode()

    def test_on_by_wlanpi_core(self, client, monkeypatch):
        page = self._page(
            client,
            monkeypatch,
            {
                "storage": "persistent",
                "source": self.DROPIN,
                "disk_usage_bytes": 25165824,
            },
        )
        assert "Keep system logs across reboots:</span>\n        On" in page
        assert "25.2 MB" in page
        assert "Set by:" not in page
        assert 'name="storage" value="volatile"' in page

    def test_off_and_overridden(self, client, monkeypatch):
        page = self._page(
            client,
            monkeypatch,
            {
                "storage": "volatile",
                "source": "/etc/systemd/journald.conf.d/99-local.conf",
                "disk_usage_bytes": None,
            },
        )
        assert "Off" in page
        assert "Set by:</span> /etc/systemd/journald.conf.d/99-local.conf" in page
        assert "Journal size" not in page
        assert 'name="storage" value="persistent"' in page

    def test_systemd_default(self, client, monkeypatch):
        page = self._page(
            client,
            monkeypatch,
            {"storage": "auto", "source": None, "disk_usage_bytes": 0},
        )
        assert "Auto (systemd decides)" in page
        assert "Set by:</span> systemd defaults" in page

    def test_storage_none_is_off(self, client, monkeypatch):
        page = self._page(
            client,
            monkeypatch,
            {"storage": "none", "source": None, "disk_usage_bytes": 0},
        )
        assert "Off (the journal keeps no logs)" in page
        assert "systemd decides" not in page
        assert 'name="storage" value="persistent"' in page

    def test_core_unavailable_hides_the_toggle(self, client, monkeypatch):
        page = self._page(client, monkeypatch, None)
        assert "Log storage is unavailable" in page
        assert "/settings/journal" not in page

    def _post(self, client, monkeypatch, storage, outcome):
        from wlanpi_webui.settings import settings as s

        calls = []

        def fake(method, url, json_body=None, **kwargs):
            calls.append((method, url, json_body))
            if isinstance(outcome, Exception):
                raise outcome
            return FakeResponse(outcome)

        monkeypatch.setattr(s, "make_api_request", fake)
        _login(client, monkeypatch)
        resp = client.post(
            "/settings/journal",
            data={"storage": storage, "csrf_token": _csrf(client)},
            headers={"Referer": "https://wlanpi.local/settings"},
        )
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            toast = sess["wlanpi_toast"]
        return calls, toast

    def test_turn_on_posts_persistent(self, client, monkeypatch):
        calls, toast = self._post(client, monkeypatch, "persistent", {})
        assert calls == [
            (
                "POST",
                "https://127.0.0.1:31415/api/v1/system/journal",
                {"storage": "persistent"},
            )
        ]
        assert toast == {
            "message": "System logs are now kept across reboots.",
            "status": "success",
        }

    def test_override_shows_cores_message(self, client, monkeypatch):
        import requests

        response = requests.Response()
        response.status_code = 409
        response._content = b"Storage=volatile set in /etc/x.conf overrides y"
        error = requests.HTTPError(response=response)
        _, toast = self._post(client, monkeypatch, "persistent", error)
        assert toast["status"] == "warning"
        assert toast["message"] == (
            "Not changed: Storage=volatile set in /etc/x.conf overrides y"
        )

    @pytest.mark.parametrize("status", [422, 503])
    def test_core_error_is_a_warning(self, client, monkeypatch, status):
        import requests

        response = requests.Response()
        response.status_code = status
        error = requests.HTTPError(response=response)
        _, toast = self._post(client, monkeypatch, "volatile", error)
        assert toast == {
            "message": "Could not change where system logs are kept.",
            "status": "warning",
        }

    def test_unknown_value_is_not_sent(self, client, monkeypatch):
        calls, toast = self._post(client, monkeypatch, "auto", {})
        assert calls == []
        assert toast["status"] == "warning"

    def test_requires_csrf(self, client, monkeypatch):
        _login(client, monkeypatch)
        assert (
            client.post("/settings/journal", data={"storage": "volatile"}).status_code
            == 400
        )


# Fixture shapes matching the built CORE-9 GrantList / GrantView contract
# (wlanpi_core/schemas/oauth/__init__.py): int grant_id, ISO timestamps, 204 DELETE.
SAMPLE_GRANTS = [
    {
        "grant_id": 42,
        "client_id": "dcr-abc123",
        "client_name": "Claude Desktop (mcp-remote)",
        "is_dynamic": True,
        "scope": "wlanpi",
        "resources": [
            "https://wlanpi-abc.local:31415",
            "https://wlanpi-abc.local:8767/mcp",
        ],
        "created_at": "2026-12-02T05:00:00Z",
        "last_used": "2026-12-02T06:15:00+00:00",
        "revoked": False,
    },
    {
        "grant_id": 43,
        "client_id": "wlanpi-mcp-cli",
        "client_name": "WLAN Pi MCP CLI",
        "is_dynamic": False,
        "scope": "wlanpi",
        "resources": ["https://wlanpi-abc.local:31415"],
        "created_at": "2026-12-01T12:00:00",
        "last_used": None,
        "revoked": True,
    },
]


class TestConnectedApps:
    """Tests for the Connected apps OAuth grant management page (WEBUI-3)."""

    def test_requires_login(self, client):
        assert client.get("/settings/connected-apps").status_code == 302
        assert client.post("/settings/connected-apps/revoke").status_code == 302

    def test_reachable_from_settings(self, client, monkeypatch):
        _login(client, monkeypatch)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"/settings/connected-apps" in resp.data
        assert b"Connected apps" in resp.data

    def test_lists_session_users_grants_with_badges_and_ignores_query_username(
        self, client, monkeypatch
    ):
        from wlanpi_webui.oauth import client as oauth_client

        calls = []

        def fake_api(method, url, params=None, **kwargs):
            calls.append((method, url, params))
            return FakeResponse({"grants": SAMPLE_GRANTS})

        monkeypatch.setattr(oauth_client, "make_api_request", fake_api)
        _login(client, monkeypatch)

        resp = client.get("/settings/connected-apps?username=other-admin")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert calls == [
            (
                "GET",
                oauth_client.CORE_OAUTH_GRANTS_URL,
                {"username": "wlanpi"},
            )
        ]
        assert "Claude Desktop (mcp-remote)" in html
        assert "Self-registered, unverified" in html
        assert "WLAN Pi MCP CLI" in html
        assert "Revoked" in html
        assert "https://wlanpi-abc.local:8767/mcp" in html
        # Human-readable timestamps instead of raw ISO strings.
        assert "2026-12-02 05:00 UTC" in html
        assert "2026-12-02 06:15 UTC" in html
        assert "2026-12-01 12:00 UTC" in html
        assert "2026-12-02T05:00:00Z" not in html
        assert "Never" in html
        # Only the active grant (42) renders a Revoke form; revoked grant (43) does not.
        assert 'name="grant_id" value="42"' in html
        assert 'name="grant_id" value="43"' not in html
        # Revoke form uses the CSP-safe htmx confirm dialog.
        revoke_form = re.search(
            r'<form[^>]*action="/settings/connected-apps/revoke"[^>]*>', html
        )
        assert revoke_form is not None
        assert "hx-confirm=" in revoke_form.group(0)
        assert 'data-confirm-ok="Revoke"' in revoke_form.group(0)
        assert "onclick=" not in html
        # Preseeded client (is_dynamic=False) has no second unverified badge.
        assert html.count("Self-registered, unverified") == 1

    def test_htmx_returns_partial(self, client, monkeypatch):
        from wlanpi_webui.oauth import client as oauth_client

        monkeypatch.setattr(
            oauth_client,
            "make_api_request",
            lambda *a, **k: FakeResponse({"grants": []}),
        )
        _login(client, monkeypatch)
        resp = client.get("/settings/connected-apps", headers={"hx-request": "true"})
        assert resp.status_code == 200
        assert b"<html" not in resp.data
        assert b"No connected apps" in resp.data

    def test_revoke_requires_csrf(self, client, monkeypatch):
        from wlanpi_webui.oauth import client as oauth_client

        called = False

        def fake_api(*a, **k):
            nonlocal called
            called = True
            return FakeResponse(status_code=204)

        monkeypatch.setattr(oauth_client, "make_api_request", fake_api)
        _login(client, monkeypatch)

        resp = client.post("/settings/connected-apps/revoke", data={"grant_id": "42"})
        assert resp.status_code == 400
        assert not called

    def test_revoke_uses_session_user_and_ignores_form_username(
        self, client, monkeypatch
    ):
        from wlanpi_webui.oauth import client as oauth_client

        calls = []

        def fake_api(method, url, params=None, **kwargs):
            calls.append((method, url, params))
            return FakeResponse(status_code=204)

        monkeypatch.setattr(oauth_client, "make_api_request", fake_api)
        _login(client, monkeypatch)

        resp = client.post(
            "/settings/connected-apps/revoke",
            data={
                "csrf_token": _csrf(client),
                "grant_id": "42",
                "username": "someone-else",
            },
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/settings/connected-apps")
        assert calls == [
            (
                "DELETE",
                f"{oauth_client.CORE_OAUTH_GRANTS_URL}/42",
                {"username": "wlanpi"},
            )
        ]
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"] == {
                "message": "Application access revoked.",
                "status": "success",
            }

    def test_revoke_404_warns_not_your_app(self, client, monkeypatch):
        import requests

        from wlanpi_webui.oauth import client as oauth_client

        def fake_api(method, url, params=None, **kwargs):
            raise requests.HTTPError(
                response=FakeResponse({"detail": "Grant not found"}, status_code=404)
            )

        monkeypatch.setattr(oauth_client, "make_api_request", fake_api)
        _login(client, monkeypatch)

        resp = client.post(
            "/settings/connected-apps/revoke",
            data={"csrf_token": _csrf(client), "grant_id": "999"},
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/settings/connected-apps")
        with client.session_transaction() as sess:
            assert sess["wlanpi_toast"] == {
                "message": "No such app for your account.",
                "status": "warning",
            }

    @pytest.mark.parametrize(
        ("status_code", "expected_text"),
        [
            (429, "Too many requests to wlanpi-core"),
            (422, "Could not load connected apps from wlanpi-core."),
        ],
    )
    def test_list_4xx_renders_warning_not_outage(
        self, client, monkeypatch, status_code, expected_text
    ):
        import requests

        from wlanpi_webui.oauth import client as oauth_client

        def fake_api(*a, **k):
            raise requests.HTTPError(
                response=FakeResponse({"detail": "rejected"}, status_code=status_code)
            )

        monkeypatch.setattr(oauth_client, "make_api_request", fake_api)
        _login(client, monkeypatch)

        resp = client.get("/settings/connected-apps")
        assert resp.status_code == status_code
        html = resp.get_data(as_text=True)
        assert expected_text in html
        assert "Unable to reach wlanpi-core" not in html
        assert "Authorization error" not in html
        assert "Go to login" not in html
        assert 'href="/settings"' in html
        assert 'href="/settings/connected-apps"' in html

    def test_core_down_renders_graceful_error_page_on_list_and_revoke(
        self, client, monkeypatch
    ):
        import requests

        from wlanpi_webui.oauth import client as oauth_client

        def boom(*a, **k):
            raise requests.ConnectionError("core unreachable")

        monkeypatch.setattr(oauth_client, "make_api_request", boom)
        _login(client, monkeypatch)

        get_resp = client.get("/settings/connected-apps")
        assert get_resp.status_code == 503
        get_html = get_resp.get_data(as_text=True)
        assert "Unable to reach wlanpi-core" in get_html
        assert "Authorization error" not in get_html
        assert "Go to login" not in get_html
        assert 'href="/settings"' in get_html
        assert 'href="/settings/connected-apps"' in get_html

        post_resp = client.post(
            "/settings/connected-apps/revoke",
            data={"csrf_token": _csrf(client), "grant_id": "42"},
        )
        assert post_resp.status_code == 503
        post_html = post_resp.get_data(as_text=True)
        assert "Unable to reach wlanpi-core" in post_html
        assert "Authorization error" not in post_html
        assert "Go to login" not in post_html
        assert 'href="/settings"' in post_html
        assert 'href="/settings/connected-apps"' in post_html
