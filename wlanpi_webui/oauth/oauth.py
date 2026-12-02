#!/usr/bin/python3

"""wlanpi_webui.oauth.oauth

OAuth 2.1 authorization and consent UI served on ``/oauth/authorize``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from flask import (
    Response,
    abort,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from wlanpi_webui.app import CONTENT_SECURITY_POLICY
from wlanpi_webui.auth.auth import account_still_allowed, end_session, validate_csrf
from wlanpi_webui.config import get_hostname
from wlanpi_webui.oauth import bp
from wlanpi_webui.oauth.client import (
    CoreOAuthResult,
    authorize_request,
    get_pending_request,
    submit_decision,
)


def extract_redirect_origin(redirect_uri: str | None) -> str | None:
    """Return ``scheme://host[:port]`` for a valid http/https URL, else None.

    Rejects non-HTTP(S) schemes, relative/protocol-relative URLs, embedded
    credentials, and whitespace or CSP delimiter characters.
    """
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return None
    if any(ord(ch) <= 0x20 or ch in ";," for ch in redirect_uri):
        return None
    parsed = urlsplit(redirect_uri)
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host_part = f"[{host}]" if ":" in host else host
    if port is not None:
        return f"{parsed.scheme}://{host_part}:{port}"
    return f"{parsed.scheme}://{host_part}"


def extract_redirect_host(redirect_uri: str | None) -> str:
    """Return the display host[:port] from a validated redirect URI."""
    origin = extract_redirect_origin(redirect_uri)
    if not origin:
        return ""
    return urlsplit(origin).netloc


def build_consent_csp(redirect_uri: str | None = None) -> str:
    """Build the per-response CSP for ``/oauth/authorize``.

    Starts from the global WebUI policy, tightens ``frame-ancestors`` to
    ``'none'``, extends ``form-action`` with the validated redirect origin
    when present so browsers allow the post-consent 303 redirect, and never
    includes ``upgrade-insecure-requests``.
    """
    policy = CONTENT_SECURITY_POLICY.replace(
        "frame-ancestors 'self'", "frame-ancestors 'none'"
    )
    origin = extract_redirect_origin(redirect_uri)
    if origin:
        policy = policy.replace("form-action 'self'", f"form-action 'self' {origin}")
    return policy


def _render_oauth_error(
    message: str,
    status_code: int = 400,
    error_code: str | None = None,
    retry_url: str | None = None,
) -> Response:
    response = make_response(
        render_template(
            "oauth_error.html",
            error=message,
            error_code=error_code,
            retry_url=retry_url,
            hostname=get_hostname(),
        ),
        status_code,
    )
    response.headers["Content-Security-Policy"] = build_consent_csp()
    return response


def _normalized_resources(data: dict[str, Any]) -> list[str]:
    raw = data.get("resources")
    if isinstance(raw, list):
        return [str(item) for item in raw if isinstance(item, str) and item]
    single = data.get("resource")
    if isinstance(single, str) and single:
        return [single]
    return []


def _render_consent(data: dict[str, Any]) -> Response:
    redirect_uri = data.get("redirect_uri")
    if not isinstance(redirect_uri, str) or not extract_redirect_origin(redirect_uri):
        session.pop("oauth_request", None)
        return _render_oauth_error(
            "The authorization request has an invalid redirect URI.",
            status_code=400,
            error_code="invalid_request",
        )
    client_name = data.get("client_name") or data.get("client_id") or "Unknown client"
    is_dynamic = bool(data.get("is_dynamic", False))
    scope = data.get("scope") if isinstance(data.get("scope"), str) else ""
    resources = _normalized_resources(data)
    response = make_response(
        render_template(
            "oauth_consent.html",
            client_name=client_name,
            is_dynamic=is_dynamic,
            redirect_host=extract_redirect_host(redirect_uri),
            hostname=get_hostname(),
            resources=resources,
            scope=scope,
        ),
        200,
    )
    response.headers["Content-Security-Policy"] = build_consent_csp(redirect_uri)
    return response


def _redirect_to_login_preserving_oauth() -> Response:
    response = make_response(redirect(url_for("auth.login")))
    response.headers["Content-Security-Policy"] = build_consent_csp()
    return response


def _ensure_signed_in_and_allowed() -> Response | None:
    """Return a redirect to /login if unauthenticated or account is disallowed."""
    if not session.get("user"):
        return _redirect_to_login_preserving_oauth()
    if not account_still_allowed():
        oauth_request = session.get("oauth_request")
        end_session()
        if isinstance(oauth_request, str) and oauth_request:
            session["oauth_request"] = oauth_request
        return _redirect_to_login_preserving_oauth()
    return None


def _handle_authorize_error(result: CoreOAuthResult) -> Response:
    if result.unavailable:
        return _render_oauth_error(
            "Unable to reach wlanpi-core to process this authorization request.",
            status_code=503,
            error_code="temporarily_unavailable",
        )
    data = result.data
    raw_error = data.get("error")
    error_code = raw_error if isinstance(raw_error, str) else None
    raw_desc = data.get("error_description")
    description = (
        raw_desc
        if isinstance(raw_desc, str)
        else "The authorization request could not be processed."
    )
    redirectable = data.get("redirectable")
    redirect_url = data.get("redirect_url")
    if (
        redirectable is not False
        and isinstance(redirect_url, str)
        and extract_redirect_origin(redirect_url) is not None
    ):
        response = make_response(redirect(redirect_url, code=302))
        response.headers["Content-Security-Policy"] = build_consent_csp(redirect_url)
        return response
    session.pop("oauth_request", None)
    return _render_oauth_error(description, status_code=400, error_code=error_code)


@bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    if request.method == "POST":
        return _handle_authorize_post()
    return _handle_authorize_get()


def _handle_authorize_get() -> Response:
    if request.args:
        if any(len(values) > 1 for _key, values in request.args.lists()):
            session.pop("oauth_request", None)
            return _render_oauth_error(
                "Duplicate authorization parameters are not allowed.",
                status_code=400,
                error_code="invalid_request",
            )
        result = authorize_request(request.args.to_dict(flat=True))
        if not result.ok or "error" in result.data:
            return _handle_authorize_error(result)
        request_id = result.data.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            session.pop("oauth_request", None)
            return _render_oauth_error(
                "wlanpi-core returned an invalid authorization response.",
                status_code=503,
                error_code="server_error",
            )
        session["oauth_request"] = request_id
        login_redirect = _ensure_signed_in_and_allowed()
        if login_redirect is not None:
            return login_redirect
        return _render_consent(result.data)

    request_id = session.get("oauth_request")
    if not isinstance(request_id, str) or not request_id:
        return _render_oauth_error(
            "No pending authorization request was found.",
            status_code=400,
            error_code="invalid_request",
        )
    login_redirect = _ensure_signed_in_and_allowed()
    if login_redirect is not None:
        return login_redirect

    result = get_pending_request(request_id)
    if not result.ok or "error" in result.data:
        if not result.unavailable:
            session.pop("oauth_request", None)
        return _handle_authorize_error(result)
    return _render_consent(result.data)


def _handle_authorize_post() -> Response:
    if not validate_csrf():
        abort(400, description="Missing or invalid CSRF token")

    login_redirect = _ensure_signed_in_and_allowed()
    if login_redirect is not None:
        return login_redirect

    decision = request.form.get("decision", "").strip().lower()
    if decision not in ("approve", "deny"):
        return _render_oauth_error(
            "Invalid consent decision.",
            status_code=400,
            error_code="invalid_request",
        )

    request_id = session.pop("oauth_request", None)
    if not isinstance(request_id, str) or not request_id:
        return _render_oauth_error(
            "The authorization request has expired or was already completed.",
            status_code=400,
            error_code="invalid_request",
        )

    username = session["user"]
    result = submit_decision(
        request_id, username=username, approve=decision == "approve"
    )
    if not result.ok or "error" in result.data:
        # A core outage surfaces either as HTTP 503 or as ``unavailable`` with no
        # status code at all (connection refused, timeout, empty body). Keep the
        # pending request in the session for either so the user can retry.
        if result.unavailable or result.status_code == 503:
            session["oauth_request"] = request_id
            return _render_oauth_error(
                "wlanpi-core is temporarily unavailable. Retry to return to the consent screen.",
                status_code=503,
                error_code="temporarily_unavailable",
                retry_url=url_for("oauth.authorize"),
            )
        return _handle_authorize_error(result)

    redirect_url = result.data.get("redirect_url")
    if (
        not isinstance(redirect_url, str)
        or extract_redirect_origin(redirect_url) is None
    ):
        return _render_oauth_error(
            "wlanpi-core returned an invalid redirect URL.",
            status_code=400,
            error_code="invalid_request",
        )

    response = make_response(redirect(redirect_url, code=303))
    response.headers["Content-Security-Policy"] = build_consent_csp(redirect_url)
    return response
