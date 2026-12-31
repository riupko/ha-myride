"""Download diagnostics: the entry's secrets and personal data are redacted, and only harmless
coordinator state is added."""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from custom_components.myride.diagnostics import async_get_config_entry_diagnostics

ENTRY_DATA = {
    "district_id": "district-1",
    "districts": ["district-1", "district-2"],
    "refresh_token": "refresh-secret",
    "signin_site": "fcps",
    "fcps_username": "parent@example.com",
    "fcps_password": "correct-horse-battery",
    "fcps_device_id": "0123456789abcdef0123456789abcdef01234567",
    "fcps_signin_blocked": "rejected",
    # Not stored today; redacted should they ever be.
    "access_token": "access-secret",
    "id_token": "id-secret",
}


def _entry(data, options=None):
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = dict(data)
    entry.options = dict(options or {})
    return entry


@pytest.mark.asyncio
async def test_secrets_and_personal_data_are_redacted():
    coordinator = MagicMock()
    coordinator.api.signin_expires_at = datetime(2026, 12, 25, 2, 32, tzinfo=timezone.utc)
    coordinator.signalr_connected = True
    coordinator.data = {"students": [{"firstName": "Student", "stopsInfo": [{"stopLat": 38.9}]}]}
    hass = MagicMock()
    hass.data = {"myride": {"entry-1": coordinator}}

    result = await async_get_config_entry_diagnostics(hass, _entry(ENTRY_DATA, {"refresh_token": "x", "other": 1}))

    assert result == {
        "entry": {
            "data": {
                "district_id": "**REDACTED**",
                "districts": "**REDACTED**",
                "refresh_token": "**REDACTED**",
                "signin_site": "fcps",
                "fcps_username": "**REDACTED**",
                "fcps_password": "**REDACTED**",
                "fcps_device_id": "**REDACTED**",
                "fcps_signin_blocked": "rejected",
                "access_token": "**REDACTED**",
                "id_token": "**REDACTED**",
            },
            "options": {"refresh_token": "**REDACTED**", "other": 1},
        },
        "state": {
            "signin_site": "fcps",
            "auto_signin_configured": True,
            "auto_signin_stopped": True,
            "signin_expires_at": "2026-12-25T02:32:00+00:00",
            "live_updates_connected": True,
        },
    }


@pytest.mark.asyncio
async def test_entry_that_is_not_loaded_and_has_no_automatic_sign_in():
    hass = MagicMock()
    hass.data = {}
    data = {"district_id": "district-1", "districts": ["district-1"], "refresh_token": "refresh-secret"}

    result = await async_get_config_entry_diagnostics(hass, _entry(data))

    assert result == {
        "entry": {
            "data": {"district_id": "**REDACTED**", "districts": "**REDACTED**", "refresh_token": "**REDACTED**"},
            "options": {},
        },
        "state": {
            "signin_site": "generic",
            "auto_signin_configured": False,
            "auto_signin_stopped": False,
            "signin_expires_at": None,
            "live_updates_connected": False,
        },
    }
