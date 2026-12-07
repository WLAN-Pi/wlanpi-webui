"""Tests for the OAuth login and consent UI."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from wlanpi_webui.app import CONTENT_SECURITY_POLICY, create_app
from wlanpi_webui.auth import auth as auth_mod
from wlanpi_webui.oauth import client as oauth_client
from wlanpi_webui.oauth.oauth import (
    MAX_SAVED_QUERY,
    SAVED_QUERY_LIFETIME,
    build_consent_csp,
    extract_redirect_origin,
)

AUTHORIZE_QUERY = (
    "/oauth/authorize?response_type=code"
    "&client_id=dcr-client-1"
    "&redirect_uri=http%3A%2F%2Flocalhost%3A33418%2Foauth%2Fcallback"
    "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    "&code_challenge_method=S256"
    "&state=xyz123"
    "&resource=https%3A%2F%2Fwlanpi-abc.local%3A8767%2Fmcp"
)

# Fixture shape of wlanpi-core's PendingAuthorization schema
# (wlanpi_core/schemas/oauth/__init__.py).
PENDING_REQUEST = {
    "request_id": "req-tok-abc123",
    "client_id": "dcr-client-1",
    "client_name": "Claude Desktop (mcp-remote)",
    "is_dynamic": True,
    "redirect_uri": "http://localhost:33418/oauth/callback",
    "scope": "wlanpi",
    "resources": ["https://wlanpi-abc.local:8767/mcp"],
}


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


def _http_error(payload: dict, status_code: int) -> requests.HTTPError:
    return requests.HTTPError(response=FakeResponse(payload, status_code=status_code))


def _csrf_from_html(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match is not None, "csrf_token hidden input missing"
    return match.group(1)


def _consent_form(html: str) -> dict[str, str]:
    """The hidden fields of the consent form: csrf_token and request_id."""
    fields = dict(
        re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', html)
    )
    assert set(fields) == {"csrf_token", "request_id"}
    return fields


@pytest.fixture
def app():
    application = create_app()
    application.config["TESTING"] = True
    application.config["SESSION_COOKIE_SECURE"] = False
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _sign_in(client, monkeypatch, username: str = "wlanpi") -> None:
    def fake_auth_api(method, url, **kwargs):
        if url == auth_mod.CORE_PAM_URL:
            return FakeResponse({"status": "success"})
        if url == auth_mod.CORE_PAM_ACCOUNT_URL:
            return FakeResponse({"active": True, "password_fingerprint": "fp-1"})
        raise AssertionError(f"Unexpected auth URL: {url}")

    monkeypatch.setattr(auth_mod, "make_api_request", fake_auth_api)
    csrf = _csrf_from_html(client.get("/login").get_data(as_text=True))
    resp = client.post(
        "/login",
        data={"csrf_token": csrf, "username": username, "password": "secret"},
    )
    assert resp.status_code == 302


class TestConsentCspHelpers:
    @pytest.mark.parametrize(
        "uri, expected",
        [
            ("http://localhost:33418/oauth/callback", "http://localhost:33418"),
            ("http://127.0.0.1:8976/cb", "http://127.0.0.1:8976"),
            ("http://[::1]:9000/callback", "http://[::1]:9000"),
            ("https://app.example/cb", "https://app.example"),
            ("javascript:alert(1)", None),
            ("//evil.example/cb", None),
            ("/relative/path", None),
            ("http://user:pass@localhost:8080/cb", None),
            ("http://localhost:8080/cb;evil", None),
            ("http://localhost:8080/cb\nX-Inject: 1", None),
            ("", None),
            (None, None),
        ],
    )
    def test_extract_redirect_origin(self, uri, expected):
        assert extract_redirect_origin(uri) == expected

    def test_build_consent_csp_adds_origin_and_tightens_framing(self):
        csp = build_consent_csp("http://localhost:33418/oauth/callback")
        assert "form-action 'self' http://localhost:33418" in csp
        assert "frame-ancestors 'none'" in csp
        assert "frame-ancestors 'self'" not in csp
        assert "upgrade-insecure-requests" not in csp
        assert "default-src 'self'" in csp


class TestOAuthAuthorizeFlow:
    def test_unauthenticated_authorize_login_then_consent(self, client, monkeypatch):
        calls: list[tuple[str, str, dict | None]] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            calls.append((method, url, json_body))
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123":
                return FakeResponse(PENDING_REQUEST)
            raise AssertionError(f"Unexpected oauth URL: {url}")

        def fake_auth_api(method, url, **kwargs):
            if url == auth_mod.CORE_PAM_URL:
                return FakeResponse({"status": "success"})
            if url == auth_mod.CORE_PAM_ACCOUNT_URL:
                return FakeResponse({"active": True, "password_fingerprint": "fp-1"})
            raise AssertionError(f"Unexpected auth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)
        monkeypatch.setattr(auth_mod, "make_api_request", fake_auth_api)

        resp = client.get(AUTHORIZE_QUERY)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/login"
        assert resp.headers["Cache-Control"] == "no-store"
        assert calls == []
        with client.session_transaction() as sess:
            assert "oauth_request" not in sess
            saved_query = sess["oauth_query"][0]
        assert parse_qs(saved_query) == parse_qs(urlsplit(AUTHORIZE_QUERY).query)

        login_page = client.get("/login")
        csrf = _csrf_from_html(login_page.get_data(as_text=True))
        login_resp = client.post(
            "/login",
            data={"csrf_token": csrf, "username": "wlanpi", "password": "secret"},
        )
        assert login_resp.status_code == 302
        assert login_resp.headers["Location"] == "/oauth/authorize"
        with client.session_transaction() as sess:
            assert sess["user"] == "wlanpi"
            assert sess["oauth_query"][0] == saved_query
        assert calls == []

        resumed = client.get("/oauth/authorize")
        assert resumed.status_code == 302
        assert resumed.headers["Location"] == f"/oauth/authorize?{saved_query}"
        with client.session_transaction() as sess:
            assert "oauth_query" not in sess

        consent = client.get(resumed.headers["Location"])
        assert consent.status_code == 200
        assert consent.headers["Cache-Control"] == "no-store"
        html = consent.get_data(as_text=True)
        assert "Claude Desktop (mcp-remote)" in html
        assert "Self-registered, unverified" in html
        assert "localhost:33418" in html
        assert "https://wlanpi-abc.local:8767/mcp" in html
        assert "X-Frame-Options" not in consent.headers

        csp = consent.headers["Content-Security-Policy"]
        assert "form-action 'self' http://localhost:33418" in csp
        assert "frame-ancestors 'none'" in csp
        assert "upgrade-insecure-requests" not in csp

        assert _consent_form(html)["request_id"] == "req-tok-abc123"
        assert [(method, url) for method, url, _body in calls] == [
            ("POST", oauth_client.CORE_OAUTH_AUTHORIZE_URL)
        ]
        assert calls[0][2] == {
            key: values[0]
            for key, values in parse_qs(urlsplit(AUTHORIZE_QUERY).query).items()
        }

    def test_expired_password_path_resumes_consent(self, client, monkeypatch):
        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123":
                return FakeResponse(PENDING_REQUEST)
            raise AssertionError(f"Unexpected oauth URL: {url}")

        def fake_auth_api(method, url, **kwargs):
            if url == auth_mod.CORE_PAM_URL:
                return FakeResponse({"status": "password_change_required"})
            if url == auth_mod.CORE_PAM_CHANGE_URL:
                return FakeResponse({"status": "success"})
            if url == auth_mod.CORE_PAM_ACCOUNT_URL:
                return FakeResponse({"active": True, "password_fingerprint": "fp-2"})
            raise AssertionError(f"Unexpected auth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)
        monkeypatch.setattr(auth_mod, "make_api_request", fake_auth_api)

        assert client.get(AUTHORIZE_QUERY).headers["Location"] == "/login"

        csrf = _csrf_from_html(client.get("/login").get_data(as_text=True))
        login_resp = client.post(
            "/login",
            data={"csrf_token": csrf, "username": "wlanpi", "password": "old"},
        )
        assert login_resp.status_code == 302
        assert login_resp.headers["Location"] == "/change_password"

        cp_csrf = _csrf_from_html(client.get("/change_password").get_data(as_text=True))
        cp_resp = client.post(
            "/change_password",
            data={
                "csrf_token": cp_csrf,
                "username": "wlanpi",
                "current_password": "old",
                "new_password": "new-strong-password",
                "new_password_confirm": "new-strong-password",
            },
        )
        assert cp_resp.status_code == 302
        assert cp_resp.headers["Location"] == "/oauth/authorize"

        consent = client.get("/oauth/authorize", follow_redirects=True)
        assert consent.status_code == 200
        assert "Claude Desktop (mcp-remote)" in consent.get_data(as_text=True)

    def test_already_signed_in_shows_consent_directly(self, client, monkeypatch):
        _sign_in(client, monkeypatch)
        preseeded = {
            **PENDING_REQUEST,
            "client_name": "WLAN Pi CLI",
            "is_dynamic": False,
        }

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            assert url == oauth_client.CORE_OAUTH_AUTHORIZE_URL
            return FakeResponse(preseeded)

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        resp = client.get(AUTHORIZE_QUERY)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "WLAN Pi CLI" in html
        assert "Self-registered, unverified" not in html
        assert "X-Frame-Options" not in resp.headers
        assert (
            "form-action 'self' http://localhost:33418"
            in resp.headers["Content-Security-Policy"]
        )

    def test_approve_returns_303_and_clears_oauth_request(self, client, monkeypatch):
        _sign_in(client, monkeypatch)
        callback = (
            "http://localhost:33418/oauth/callback"
            "?code=code-999&state=xyz123&iss=https%3A%2F%2Fwlanpi-abc.local"
        )
        decisions: list[dict] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                if decisions:
                    raise _http_error(
                        {
                            "error": "invalid_request",
                            "error_description": "Unknown or completed request",
                            "redirectable": False,
                        },
                        status_code=400,
                    )
                decisions.append(json_body)
                return FakeResponse({"redirect_url": callback})
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))

        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert resp.status_code == 303
        assert resp.headers["Location"] == callback
        assert "X-Frame-Options" not in resp.headers
        assert decisions == [{"username": "wlanpi", "approve": True}]

        with client.session_transaction() as sess:
            assert "oauth_request" not in sess

        # Core decides a request once; a second post of the form is an error page.
        replay = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert replay.status_code == 400
        assert "Location" not in replay.headers
        assert len(decisions) == 1

    def test_deny_returns_303_access_denied_and_clears_session(
        self, client, monkeypatch
    ):
        _sign_in(client, monkeypatch)
        callback = (
            "http://localhost:33418/oauth/callback?error=access_denied&state=xyz123"
        )
        decisions: list[dict] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                decisions.append(json_body)
                return FakeResponse({"redirect_url": callback})
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "deny"},
        )
        assert resp.status_code == 303
        assert resp.headers["Location"] == callback
        assert decisions == [{"username": "wlanpi", "approve": False}]
        with client.session_transaction() as sess:
            assert "oauth_request" not in sess

    def test_post_without_csrf_returns_400(self, client, monkeypatch):
        _sign_in(client, monkeypatch)
        called = False

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            nonlocal called
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            called = True
            return FakeResponse({"redirect_url": "http://localhost:33418/cb"})

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={"request_id": form["request_id"], "decision": "approve"},
        )
        assert resp.status_code == 400
        assert not called

    def test_account_still_allowed_enforced_before_consent(self, client, monkeypatch):
        _sign_in(client, monkeypatch)

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)
        monkeypatch.setattr(
            "wlanpi_webui.oauth.oauth.account_still_allowed", lambda: False
        )

        resp = client.get(AUTHORIZE_QUERY)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/login"
        with client.session_transaction() as sess:
            assert "user" not in sess
            assert "oauth_query" in sess

    def test_non_redirectable_error_renders_page_and_never_redirects(
        self, client, monkeypatch
    ):
        _sign_in(client, monkeypatch)

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            raise _http_error(
                {
                    "error": "invalid_client",
                    "error_description": "Unknown client_id or redirect_uri.",
                    "redirectable": False,
                },
                status_code=400,
            )

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        resp = client.get(
            "/oauth/authorize?client_id=evil&redirect_uri=https://evil.example/steal"
        )
        assert resp.status_code == 400
        assert "Location" not in resp.headers
        html = resp.get_data(as_text=True)
        assert "Unknown client_id or redirect_uri." in html
        assert "invalid_client" in html
        assert "X-Frame-Options" not in resp.headers

    @pytest.mark.parametrize(
        "bad_url",
        [
            "javascript:alert(1)",
            "//evil.example/steal",
            "/local-open-redirect",
            "data:text/html,<script>alert(1)</script>",
        ],
    )
    def test_open_redirect_attempt_never_redirects(self, client, monkeypatch, bad_url):
        _sign_in(client, monkeypatch)

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                return FakeResponse({"redirect_url": bad_url})
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert resp.status_code == 400
        assert "Location" not in resp.headers

    def test_duplicate_query_params_rejected(self, client, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("core must not be called on duplicate params")

        monkeypatch.setattr(oauth_client, "make_api_request", fail)
        resp = client.get("/oauth/authorize?client_id=a&client_id=b")
        assert resp.status_code == 400
        assert "Duplicate" in resp.get_data(as_text=True)

    def test_core_unavailable_renders_503(self, client, monkeypatch):
        _sign_in(client, monkeypatch)

        def boom(*args, **kwargs):
            raise requests.ConnectionError("core down")

        monkeypatch.setattr(oauth_client, "make_api_request", boom)
        resp = client.get(AUTHORIZE_QUERY)
        assert resp.status_code == 503
        assert "wlanpi-core" in resp.get_data(as_text=True)

    def test_decision_503_restores_oauth_request_and_retry_reaches_consent(
        self, client, monkeypatch
    ):
        _sign_in(client, monkeypatch)

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                raise _http_error({"error": "temporarily_unavailable"}, status_code=503)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123":
                return FakeResponse(PENDING_REQUEST)
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert resp.status_code == 503
        html = resp.get_data(as_text=True)
        assert 'href="/oauth/authorize"' in html
        with client.session_transaction() as sess:
            assert sess["oauth_request"] == "req-tok-abc123"

        retry = client.get("/oauth/authorize")
        assert retry.status_code == 200
        assert "Claude Desktop (mcp-remote)" in retry.get_data(as_text=True)

    def test_decision_non_503_error_does_not_restore_oauth_request(
        self, client, monkeypatch
    ):
        _sign_in(client, monkeypatch)

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                raise _http_error(
                    {
                        "error": "invalid_request",
                        "error_description": "Request expired",
                    },
                    status_code=400,
                )
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert resp.status_code == 400
        assert 'href="/oauth/authorize"' not in resp.get_data(as_text=True)
        with client.session_transaction() as sess:
            assert "oauth_request" not in sess

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(requests.ConnectionError("core down"), id="no-status"),
            pytest.param(
                _http_error({"error": "temporarily_unavailable"}, status_code=502),
                id="502",
            ),
            pytest.param(
                _http_error({"error": "temporarily_unavailable"}, status_code=504),
                id="504",
            ),
        ],
    )
    def test_decision_core_outage_restores_oauth_request_for_retry(
        self, client, monkeypatch, failure
    ):
        _sign_in(client, monkeypatch)
        callback = (
            "http://localhost:33418/oauth/callback"
            "?code=code-999&state=xyz123&iss=https%3A%2F%2Fwlanpi-abc.local"
        )
        core_is_down = {"yes": True}
        decisions: list[dict] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123/decision":
                if core_is_down["yes"]:
                    raise failure
                decisions.append(json_body)
                return FakeResponse({"redirect_url": callback})
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123":
                return FakeResponse(PENDING_REQUEST)
            raise AssertionError(f"Unexpected oauth URL: {url}")

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize",
            data={**form, "decision": "approve"},
        )
        assert resp.status_code == 503
        assert 'href="/oauth/authorize"' in resp.get_data(as_text=True)
        assert decisions == []
        with client.session_transaction() as sess:
            assert sess["oauth_request"] == "req-tok-abc123"

        # Once core answers again, the retry link shows the consent screen and
        # the decision is delivered exactly once.
        core_is_down["yes"] = False
        retry = client.get("/oauth/authorize")
        assert retry.status_code == 200
        assert "Claude Desktop (mcp-remote)" in retry.get_data(as_text=True)

        approved = client.post(
            "/oauth/authorize",
            data={
                **_consent_form(retry.get_data(as_text=True)),
                "decision": "approve",
            },
        )
        assert approved.status_code == 303
        assert approved.headers["Location"] == callback
        assert decisions == [{"username": "wlanpi", "approve": True}]
        with client.session_transaction() as sess:
            assert "oauth_request" not in sess

    def test_each_consent_page_decides_its_own_request(self, client, monkeypatch):
        _sign_in(client, monkeypatch)
        issued = iter(["req-first", "req-second"])
        decided: list[str] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse({**PENDING_REQUEST, "request_id": next(issued)})
            decided.append(url)
            return FakeResponse({"redirect_url": "http://localhost:33418/cb?code=c"})

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)

        first = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        second = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))
        assert (first["request_id"], second["request_id"]) == (
            "req-first",
            "req-second",
        )

        for form in (first, second):
            resp = client.post("/oauth/authorize", data={**form, "decision": "approve"})
            assert resp.status_code == 303
        assert decided == [
            f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-first/decision",
            f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-second/decision",
        ]

    def test_post_without_request_id_never_calls_core(self, client, monkeypatch):
        _sign_in(client, monkeypatch)

        def fail(*args, **kwargs):
            raise AssertionError("core must not be called without a request id")

        monkeypatch.setattr(oauth_client, "make_api_request", fail)
        csrf = _csrf_from_html(client.get("/settings").get_data(as_text=True))
        resp = client.post(
            "/oauth/authorize", data={"csrf_token": csrf, "decision": "approve"}
        )
        assert resp.status_code == 400
        assert "Location" not in resp.headers

    def test_signed_out_query_too_long_for_the_session_is_refused(
        self, client, monkeypatch
    ):
        def fail(*args, **kwargs):
            raise AssertionError("core must not be called before sign-in")

        monkeypatch.setattr(oauth_client, "make_api_request", fail)
        resp = client.get(f"{AUTHORIZE_QUERY}&scope={'s' * MAX_SAVED_QUERY}")
        assert resp.status_code == 400
        assert "too long" in resp.get_data(as_text=True)
        with client.session_transaction() as sess:
            assert "oauth_query" not in sess

    def test_saved_query_expires(self, client, monkeypatch):
        monkeypatch.setattr("wlanpi_webui.oauth.oauth.boot_clock", lambda: 1000.0)
        assert client.get(AUTHORIZE_QUERY).headers["Location"] == "/login"
        _sign_in(client, monkeypatch)

        def fail(*args, **kwargs):
            raise AssertionError("core must not be called for an expired request")

        monkeypatch.setattr(oauth_client, "make_api_request", fail)
        monkeypatch.setattr(
            "wlanpi_webui.oauth.oauth.boot_clock",
            lambda: 1000.0 + SAVED_QUERY_LIFETIME + 1,
        )
        resp = client.get("/oauth/authorize")
        assert resp.status_code == 400
        assert "expired" in resp.get_data(as_text=True)
        with client.session_transaction() as sess:
            assert "oauth_query" not in sess

    def test_decision_from_disallowed_account_resumes_after_sign_in(
        self, client, monkeypatch
    ):
        _sign_in(client, monkeypatch)
        decisions: list[dict] = []

        def fake_oauth_api(method, url, json_body=None, **kwargs):
            if url == oauth_client.CORE_OAUTH_AUTHORIZE_URL:
                return FakeResponse(PENDING_REQUEST)
            if url == f"{oauth_client.CORE_OAUTH_REQUESTS_URL}/req-tok-abc123":
                return FakeResponse(PENDING_REQUEST)
            decisions.append(json_body)
            return FakeResponse({"redirect_url": "http://localhost:33418/cb?code=c"})

        monkeypatch.setattr(oauth_client, "make_api_request", fake_oauth_api)
        form = _consent_form(client.get(AUTHORIZE_QUERY).get_data(as_text=True))

        monkeypatch.setattr(
            "wlanpi_webui.oauth.oauth.account_still_allowed", lambda: False
        )
        resp = client.post("/oauth/authorize", data={**form, "decision": "approve"})
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/login"
        assert decisions == []
        with client.session_transaction() as sess:
            assert "user" not in sess
            assert sess["oauth_request"] == "req-tok-abc123"

        monkeypatch.setattr(
            "wlanpi_webui.oauth.oauth.account_still_allowed", lambda: True
        )
        _sign_in(client, monkeypatch)
        consent = client.get("/oauth/authorize")
        assert consent.status_code == 200
        assert _consent_form(consent.get_data(as_text=True))["request_id"] == (
            "req-tok-abc123"
        )

    def test_consent_page_escapes_core_values(self, client, monkeypatch):
        _sign_in(client, monkeypatch)
        hostile = {
            **PENDING_REQUEST,
            "client_name": "<script>alert(1)</script>",
            "request_id": '"><script>alert(2)</script>',
            "scope": "<b>wlanpi</b>",
        }
        monkeypatch.setattr(
            oauth_client, "make_api_request", lambda *a, **k: FakeResponse(hostile)
        )
        html = client.get(AUTHORIZE_QUERY).get_data(as_text=True)
        assert "<script>alert" not in html
        assert "<b>wlanpi</b>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    def test_other_pages_keep_global_csp(self, client, monkeypatch):
        login_resp = client.get("/login")
        assert login_resp.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
        _sign_in(client, monkeypatch)
        home_resp = client.get("/")
        assert home_resp.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
