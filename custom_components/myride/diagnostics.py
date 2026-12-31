"""Diagnostics for a My Ride K-12 config entry.

The entry holds the refresh token and, with FCPS automatic sign-in, the FCPS user name, password
and device ID: all are redacted, as is the district (it identifies the school district). Only
harmless state is added; no student names, stops, addresses or locations.
"""
from typing import Any, Dict

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import resolve_site
from .const import (
    CONF_DISTRICT_ID,
    CONF_DISTRICTS,
    CONF_FCPS_BLOCKED,
    CONF_FCPS_DEVICE_ID,
    CONF_FCPS_PASSWORD,
    CONF_FCPS_USERNAME,
    CONF_REFRESH_TOKEN,
    CONF_SIGNIN_SITE,
    DOMAIN,
)
from .fcps_sso import SITE as FCPS_SITE

TO_REDACT = {
    CONF_FCPS_USERNAME,
    CONF_FCPS_PASSWORD,
    CONF_FCPS_DEVICE_ID,
    CONF_REFRESH_TOKEN,
    "access_token",
    "id_token",
    CONF_DISTRICT_ID,
    CONF_DISTRICTS,
    # Entries made before 0.3.0 may still hold these.
    "username",
    "password",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> Dict[str, Any]:
    """Return the entry's data and options, redacted, and its sign-in and connection state."""
    data = entry.data
    site = resolve_site(data.get(CONF_SIGNIN_SITE))
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    expires_at = coordinator.api.signin_expires_at if coordinator is not None else None
    return {
        "entry": {
            "data": async_redact_data(dict(data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "state": {
            "signin_site": site,
            "auto_signin_configured": site == FCPS_SITE
            and all(data.get(key) for key in (CONF_FCPS_USERNAME, CONF_FCPS_PASSWORD, CONF_FCPS_DEVICE_ID)),
            "auto_signin_stopped": bool(data.get(CONF_FCPS_BLOCKED)),
            "signin_expires_at": expires_at.isoformat() if expires_at is not None else None,
            "live_updates_connected": bool(coordinator is not None and coordinator.signalr_connected),
        },
    }
