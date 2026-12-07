from datetime import UTC, datetime
from typing import Any

import requests
from flask import redirect, render_template, request, session, url_for

from wlanpi_webui.auth.auth import csrf_required
from wlanpi_webui.config import Config
from wlanpi_webui.oauth.client import list_grants, revoke_grant
from wlanpi_webui.settings import bp
from wlanpi_webui.utils import (
    CORE_API_BASE,
    get_core_json,
    get_safe_referrer_target,
    is_htmx,
    make_api_request,
    post_core_json,
    queue_toast,
)

CORE_JOURNAL_PATH = "/api/v1/system/journal"
# The drop-in wlanpi-core writes; any other source overrides the toggle.
CORE_JOURNAL_DROPIN = "/etc/systemd/journald.conf.d/90-wlanpi-journal.conf"


def _reg_label(country: str) -> str:
    # 00 is the kernel's world domain: no country set, most restrictive rules.
    if country == "00":
        return "World (00), no country set"
    return country or "unknown"


@bp.route("/settings")
def settings():
    datetime_info = get_core_json("/api/v1/system/datetime") or {}
    tz_list = get_core_json("/api/v1/system/timezone/list") or {}
    tz_info = get_core_json("/api/v1/system/timezone") or {}
    reg = get_core_json("/api/v1/system/reg-domain") or {}
    reg_list = get_core_json("/api/v1/system/reg-domain/list") or {}
    ntp = get_core_json("/api/v1/system/ntp") or {}
    journal = get_core_json(CORE_JOURNAL_PATH) or {}

    reg_country = (reg.get("country") or "").upper()
    resp_data = {
        "idle_timeout": Config.IDLE_TIMEOUT,
        "boot_id": session.get("boot_id"),
        "current_datetime": (
            datetime_info.get("display")
            or datetime_info.get("datetime")
            or "unavailable"
        ),
        # /system/timezone reads systemd's authoritative value; /system/datetime's
        # timezone can lag because it prefers a stale /etc/timezone.
        "current_timezone": tz_info.get("timezone")
        or datetime_info.get("timezone")
        or "",
        "timezones": tz_list.get("timezones") or [],
        "reg_country": reg_country,
        "reg_label": _reg_label(reg_country),
        "reg_countries": reg_list.get("countries") or [],
        "ntp_enabled": bool(ntp.get("ntp_service")),
        "journal_storage": journal.get("storage"),
        "journal_usage": journal.get("disk_usage_bytes"),
        "journal_override": (
            (journal.get("source") or "systemd defaults")
            if journal and journal.get("source") != CORE_JOURNAL_DROPIN
            else None
        ),
    }
    if is_htmx(request):
        return render_template("/partials/settings.html", **resp_data)
    return render_template("/extends/settings.html", **resp_data)


@bp.route("/alerts")
def alerts():
    """Active wlanpi-core health conditions (see the context processor)."""
    if is_htmx(request):
        return render_template("/partials/alerts.html")
    return render_template("/extends/alerts.html")


@bp.route("/settings/timezone", methods=["POST"])
@csrf_required
def set_timezone():
    timezone = (request.form.get("timezone") or "").strip()
    if not timezone:
        queue_toast("Choose a timezone first.", "warning")
    elif post_core_json(
        "/api/v1/system/timezone/set", json_body={"timezone": timezone}
    ):
        queue_toast(f"Timezone set to {timezone}.", "success")
    else:
        queue_toast("Could not set the timezone.", "warning")
    return redirect(get_safe_referrer_target())


@bp.route("/settings/ntp", methods=["POST"])
@csrf_required
def set_ntp():
    enabled = (request.form.get("enabled") or "true").lower() != "false"
    if post_core_json("/api/v1/system/ntp", json_body={"enabled": enabled}):
        queue_toast(
            "Automatic time sync enabled."
            if enabled
            else "Automatic time sync disabled.",
            "success",
        )
    else:
        queue_toast("Could not change automatic time sync.", "warning")
    return redirect(get_safe_referrer_target())


@bp.route("/settings/journal", methods=["POST"])
@csrf_required
def set_journal():
    storage = request.form.get("storage")
    if storage not in ("persistent", "volatile"):
        queue_toast("Choose whether to keep system logs.", "warning")
        return redirect(get_safe_referrer_target())
    try:
        make_api_request(
            "POST",
            f"{CORE_API_BASE}{CORE_JOURNAL_PATH}",
            json_body={"storage": storage},
        )
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 409:
            # Core names the drop-in that still overrides the setting.
            queue_toast(f"Not changed: {exc.response.text[:300]}", "warning")
        else:
            queue_toast("Could not change where system logs are kept.", "warning")
    except requests.RequestException:
        queue_toast("Could not change where system logs are kept.", "warning")
    else:
        queue_toast(
            "System logs are now kept across reboots."
            if storage == "persistent"
            else "System logs are now kept in memory and cleared at reboot.",
            "success",
        )
    return redirect(get_safe_referrer_target())


@bp.route("/settings/reg-domain", methods=["POST"])
@csrf_required
def set_reg_domain():
    country = (request.form.get("country") or "").strip().upper()
    if len(country) != 2:
        queue_toast("Choose a country first.", "warning")
    elif post_core_json(
        "/api/v1/system/reg-domain/set", json_body={"country": country}
    ):
        queue_toast(f"Regulatory domain set to {country}.", "success")
    else:
        queue_toast("Could not set the regulatory domain.", "warning")
    return redirect(get_safe_referrer_target())


@bp.route("/settings/reboot", methods=["POST"])
@csrf_required
def reboot_device():
    if post_core_json("/api/v1/system/reboot"):
        queue_toast("Rebooting the WLAN Pi…", "success")
    else:
        queue_toast("Could not reboot the device.", "warning")
    return redirect(get_safe_referrer_target())


@bp.route("/settings/shutdown", methods=["POST"])
@csrf_required
def shutdown_device():
    if post_core_json("/api/v1/system/shutdown"):
        queue_toast("Shutting down the WLAN Pi…", "success")
    else:
        queue_toast("Could not shut down the device.", "warning")
    return redirect(get_safe_referrer_target())


def _format_timestamp(raw: Any) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _normalize_grant(raw: dict[str, Any]) -> dict[str, Any]:
    grant_id = raw.get("grant_id")
    client_id = str(raw.get("client_id") or "")
    client_name = str(raw.get("client_name") or client_id or "Unknown application")
    raw_resources = raw.get("resources")
    resources = (
        [str(item) for item in raw_resources if isinstance(item, str) and item]
        if isinstance(raw_resources, list)
        else []
    )
    return {
        "grant_id": "" if grant_id is None else str(grant_id),
        "client_id": client_id,
        "client_name": client_name,
        "is_dynamic": bool(raw.get("is_dynamic", False)),
        "scope": str(raw.get("scope") or ""),
        "resources": resources,
        "created_at": _format_timestamp(raw.get("created_at")),
        "last_used": _format_timestamp(raw.get("last_used")),
        "revoked": bool(raw.get("revoked", False)),
    }


def _render_connected_apps(
    *,
    grants: list[dict[str, Any]] | None = None,
    error_message: str | None = None,
    error_kind: str = "danger",
    status_code: int = 200,
):
    template = (
        "/partials/connected_apps.html"
        if is_htmx(request)
        else "/extends/connected_apps.html"
    )
    return (
        render_template(
            template,
            grants=grants or [],
            error_message=error_message,
            error_kind=error_kind,
        ),
        status_code,
    )


@bp.route("/settings/connected-apps")
def connected_apps():
    """List OAuth grants for the currently signed-in user."""
    username = session["user"]
    result = list_grants(username)
    if result.unavailable:
        return _render_connected_apps(
            error_message="Unable to reach wlanpi-core to load connected apps.",
            error_kind="danger",
            status_code=503,
        )
    if not result.ok:
        if result.status_code == 429:
            return _render_connected_apps(
                error_message="Too many requests to wlanpi-core. Wait a moment and try again.",
                error_kind="warning",
                status_code=429,
            )
        status = (
            result.status_code
            if result.status_code is not None and 400 <= result.status_code < 500
            else 502
        )
        return _render_connected_apps(
            error_message="Could not load connected apps from wlanpi-core.",
            error_kind="warning",
            status_code=status,
        )
    raw_grants = result.data.get("grants", [])
    grants = [_normalize_grant(item) for item in raw_grants if isinstance(item, dict)]
    return _render_connected_apps(grants=grants)


@bp.route("/settings/connected-apps/revoke", methods=["POST"])
@csrf_required
def revoke_connected_app():
    """Revoke one OAuth grant belonging to the currently signed-in user."""
    username = session["user"]
    grant_id = (request.form.get("grant_id") or "").strip()
    if not grant_id:
        queue_toast("Choose an application grant to revoke.", "warning")
        return redirect(url_for("settings.connected_apps"))

    result = revoke_grant(grant_id, username=username)
    if result.unavailable:
        return _render_connected_apps(
            error_message="Unable to reach wlanpi-core to revoke application access.",
            error_kind="danger",
            status_code=503,
        )
    if result.ok:
        queue_toast("Application access revoked.", "success")
    elif result.status_code == 404:
        queue_toast("No such app for your account.", "warning")
    else:
        queue_toast("Could not revoke application access.", "warning")
    return redirect(url_for("settings.connected_apps"))
