"""Config-text assertions for the OAuth 2.1 nginx locations (WEBUI-1)."""

import re
from pathlib import Path

import pytest

NGINX_CONF = Path(__file__).parent.parent / "install/etc/nginx/wlanpi_webui.conf"

CORE_OAUTH_LOCATIONS = (
    "= /.well-known/oauth-authorization-server",
    "= /oauth/token",
    "= /oauth/register",
    "= /oauth/revoke",
)
AUTHORIZE_LOCATION = "= /oauth/authorize"


def _strip_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _extract_blocks(text: str, header_re: str) -> list[tuple[str, str]]:
    """Return ``(selector, body)`` pairs for brace-balanced nginx blocks."""
    blocks: list[tuple[str, str]] = []
    pattern = re.compile(header_re)
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if match is None:
            break
        selector = match.group(1).strip() if match.lastindex else ""
        open_idx = match.end() - 1
        depth = 0
        end_idx = open_idx
        for idx in range(open_idx, len(text)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        assert depth == 0, f"Unbalanced braces in block {selector!r}"
        blocks.append((selector, text[open_idx + 1 : end_idx]))
        pos = end_idx + 1
    return blocks


def _server_blocks() -> list[str]:
    clean = _strip_comments(NGINX_CONF.read_text())
    return [body for _sel, body in _extract_blocks(clean, r"\bserver\s*\{")]


def _https_443_server() -> str:
    matches = [
        body for body in _server_blocks() if re.search(r"\blisten\s+443\s+ssl;", body)
    ]
    assert len(matches) == 1
    return matches[0]


def _locations_in(block: str) -> dict[str, list[str]]:
    locations: dict[str, list[str]] = {}
    for selector, body in _extract_blocks(block, r"\blocation\s+([^{]+?)\s*\{"):
        key = " ".join(selector.split())
        assert key not in locations, f"Duplicate location {key!r}"
        locations[key] = [line.strip() for line in body.splitlines() if line.strip()]
    return locations


@pytest.mark.parametrize("location", CORE_OAUTH_LOCATIONS)
def test_core_oauth_exact_locations_proxy_to_core_socket(location: str) -> None:
    locations = _locations_in(_https_443_server())
    assert location in locations
    directives = locations[location]

    assert "proxy_pass http://unix:/run/wlanpi_core.sock;" in directives
    assert "proxy_set_header X-Real-IP $remote_addr;" in directives
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in directives
    assert "proxy_set_header Host $http_host;" in directives
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in directives
    assert not any(d.startswith("auth_request ") for d in directives)


def test_oauth_authorize_proxies_to_webui_with_strict_framing_and_no_nginx_csp() -> (
    None
):
    locations = _locations_in(_https_443_server())
    assert AUTHORIZE_LOCATION in locations
    directives = locations[AUTHORIZE_LOCATION]

    assert "proxy_pass http://webui;" in directives
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in directives
    assert "proxy_set_header Host $http_host;" in directives
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in directives
    assert not any(d.startswith("auth_request ") for d in directives)

    xfo = [d for d in directives if "X-Frame-Options" in d]
    assert xfo == ['add_header X-Frame-Options "DENY" always;']

    csp = [d for d in directives if "Content-Security-Policy" in d]
    assert csp == []


def test_no_oauth_prefix_catch_all_and_only_expected_oauth_locations() -> None:
    expected = set(CORE_OAUTH_LOCATIONS) | {AUTHORIZE_LOCATION}
    all_oauth_locations: set[str] = set()
    for server in _server_blocks():
        for selector in _locations_in(server):
            if "oauth" in selector.lower():
                all_oauth_locations.add(selector)

    assert all_oauth_locations == expected
    # Also ensure the :443 server block has no catch-all prefix like `location /oauth/`.
    for selector in all_oauth_locations:
        assert selector.startswith("= ")


def test_oauth_locations_only_on_443_origin() -> None:
    for server in _server_blocks():
        if re.search(r"\blisten\s+443\s+ssl;", server):
            continue
        oauth_locs = [s for s in _locations_in(server) if "oauth" in s.lower()]
        assert oauth_locs == []


def test_nothing_under_api_is_proxied() -> None:
    for server in _server_blocks():
        for selector, directives in _locations_in(server).items():
            path = selector.removeprefix("= ").strip()
            assert not path.startswith("/api"), (
                f"Unexpected /api location exposed in nginx: {selector!r}"
            )
            if "proxy_pass http://unix:/run/wlanpi_core.sock;" in directives:
                assert selector in CORE_OAUTH_LOCATIONS


def test_proxy_intercept_errors_stays_off_on_443() -> None:
    # error_page 401 = @login_redirect must not rewrite upstream 401 JSON
    # responses (for example invalid_client on /oauth/token) into 302 /login.
    server = _https_443_server()
    assert not re.search(r"\bproxy_intercept_errors\s+on\s*;", server)
