#!/usr/bin/python3

"""wlanpi_webui.oauth.client

Localhost broker to wlanpi-core's internal OAuth 2.1 endpoints.

Coded against the OAuth implementation plan (revision 4), section 1.1
internal endpoint contracts (delivered by wlanpi-core CORE-6 and CORE-9):
- POST   /api/v1/oauth/internal/authorize
- GET    /api/v1/oauth/internal/requests/{id}
- POST   /api/v1/oauth/internal/requests/{id}/decision
- GET    /api/v1/oauth/internal/grants
- DELETE /api/v1/oauth/internal/grants/{id}

All calls go to localhost over HTTPS using the WebUI's reserved
``wlanpi-webui`` bearer token via ``make_api_request``.
"""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from typing import Any

import requests

from wlanpi_webui.utils import make_api_request

CORE_OAUTH_INTERNAL_URL = "https://127.0.0.1:31415/api/v1/oauth/internal"
CORE_OAUTH_AUTHORIZE_URL = f"{CORE_OAUTH_INTERNAL_URL}/authorize"
CORE_OAUTH_REQUESTS_URL = f"{CORE_OAUTH_INTERNAL_URL}/requests"
CORE_OAUTH_GRANTS_URL = f"{CORE_OAUTH_INTERNAL_URL}/grants"
OAUTH_REQUEST_TIMEOUT = 10


@dataclass(frozen=True)
class CoreOAuthResult:
    """Normalized response from a core internal OAuth endpoint."""

    ok: bool
    data: dict[str, Any]
    status_code: int | None = None
    unavailable: bool = False


def _json_or_empty(response: requests.Response | None) -> dict[str, Any]:
    if response is None:
        return {}
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return {}
    if isinstance(payload, list):
        return {"grants": payload}
    return payload if isinstance(payload, dict) else {}


def _call_core(
    method: str,
    url: str,
    json_body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    *,
    allow_empty: bool = False,
) -> CoreOAuthResult:
    try:
        response = make_api_request(
            method,
            url,
            params=params,
            json_body=json_body,
            timeout=OAUTH_REQUEST_TIMEOUT,
        )
    except requests.HTTPError as exc:
        resp = exc.response
        status_code = resp.status_code if resp is not None else None
        return CoreOAuthResult(
            ok=False,
            data=_json_or_empty(resp),
            status_code=status_code,
            unavailable=status_code in (None, 502, 503, 504),
        )
    except requests.RequestException:
        return CoreOAuthResult(ok=False, data={}, status_code=None, unavailable=True)

    data = _json_or_empty(response)
    if not data and not allow_empty:
        return CoreOAuthResult(
            ok=False,
            data={},
            status_code=response.status_code,
            unavailable=True,
        )
    return CoreOAuthResult(ok=True, data=data, status_code=response.status_code)


def authorize_request(params: dict[str, str]) -> CoreOAuthResult:
    """Validate OAuth authorize query params and create a pending request."""
    return _call_core("POST", CORE_OAUTH_AUTHORIZE_URL, json_body=params)


def get_pending_request(request_id: str) -> CoreOAuthResult:
    """Fetch a pending authorize request's display metadata for consent."""
    encoded = urllib.parse.quote(request_id, safe="")
    return _call_core("GET", f"{CORE_OAUTH_REQUESTS_URL}/{encoded}")


def submit_decision(request_id: str, username: str, approve: bool) -> CoreOAuthResult:
    """Record the user's approve/deny decision and obtain the redirect URL."""
    encoded = urllib.parse.quote(request_id, safe="")
    return _call_core(
        "POST",
        f"{CORE_OAUTH_REQUESTS_URL}/{encoded}/decision",
        json_body={"username": username, "approve": approve},
    )


def list_grants(username: str) -> CoreOAuthResult:
    """List OAuth grants belonging to ``username`` (plan section 1.1 / CORE-9)."""
    return _call_core(
        "GET",
        CORE_OAUTH_GRANTS_URL,
        params={"username": username},
        allow_empty=True,
    )


def revoke_grant(grant_id: str, username: str) -> CoreOAuthResult:
    """Revoke one OAuth grant belonging to ``username`` (plan section 1.1 / CORE-9)."""
    encoded = urllib.parse.quote(grant_id, safe="")
    return _call_core(
        "DELETE",
        f"{CORE_OAUTH_GRANTS_URL}/{encoded}",
        params={"username": username},
        allow_empty=True,
    )
