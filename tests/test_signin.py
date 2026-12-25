"""The sign-in's lifetime: a warning before it expires, a repair that signs in again, and
saving a refresh token that My Ride rotates."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
import homeassistant.util.dt as dt_util

from custom_components.myride import MyRideDataUpdateCoordinator
from custom_components.myride.api import MyRideAPI, MyRideAuthError, MyRideAPIError
from custom_components.myride.repairs import async_create_fix_flow
from homeassistant.exceptions import ConfigEntryAuthFailed
from tests.fakes import FakeResponse, fake_session

UTC = timezone.utc
# 2026-12-20 02:32 UTC
SIGNED_IN = 1797733920


def _token_response(auth_time=SIGNED_IN, refresh_token=None):
    claims = {"cognito:groups": ["district-1"], "exp": 1999999999}
    if auth_time is not None:
        claims["auth_time"] = auth_time
    body = {
        "access_token": "access",
        "id_token": jwt.encode(claims, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256"),
        "expires_in": 3600,
    }
    if refresh_token:
        body["refresh_token"] = refresh_token
    return FakeResponse(status=200, json_data=body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site, expires",
    [
        ("fcps", datetime(2026, 12, 25, 2, 32, tzinfo=UTC)),  # FCPS: 5 days (observed)
        (None, datetime(2027, 1, 19, 2, 32, tzinfo=UTC)),  # generic: Cognito's default 30 days
    ],
)
async def test_sign_in_expiry_comes_from_auth_time_and_site_lifetime(site, expires):
    """A refresh keeps the original sign-in time (auth_time), so the expiry is sign-in + the site's lifetime."""
    api = MyRideAPI(session=fake_session(post_response=_token_response()), refresh_token="r", site=site)

    await api.async_refresh()

    assert api.signin_expires_at == expires


@pytest.mark.asyncio
async def test_sign_in_expiry_unknown_without_auth_time():
    api = MyRideAPI(session=fake_session(post_response=_token_response(auth_time=None)), refresh_token="r")

    await api.async_refresh()

    assert api.signin_expires_at is None


def _entry():
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"district_id": "district-1", "refresh_token": "refresh-1", "signin_site": "fcps"}
    return entry


def _api(expires_at=None, refresh_token="refresh-1"):
    api = MagicMock()
    api.async_get_students = AsyncMock(return_value=[])
    api.async_get_buses = AsyncMock(return_value=[])
    api.signin_expires_at = expires_at
    api.refresh_token = refresh_token
    return api


EXPIRES = datetime(2026, 12, 25, 2, 32, tzinfo=UTC)


async def _update(api, now, entry=None, hass=None):
    hass = hass or MagicMock()
    entry = entry or _entry()
    dt_util.set_default_time_zone(UTC)
    try:
        with patch("homeassistant.util.dt.now", return_value=now), patch("custom_components.myride.ir") as ir:
            ir.IssueSeverity.WARNING = "warning"
            coordinator = MyRideDataUpdateCoordinator(hass, api, entry)
            await coordinator._async_update_data()
    finally:
        dt_util.set_default_time_zone(None)
    return ir


@pytest.mark.asyncio
async def test_warning_raised_12_hours_before_the_sign_in_expires():
    hass = MagicMock()

    ir = await _update(_api(EXPIRES), datetime(2026, 12, 24, 14, 32, tzinfo=UTC), hass=hass)

    ir.async_create_issue.assert_called_once_with(
        hass,
        "myride",
        "signin_expiring_entry-1",
        is_fixable=True,
        is_persistent=False,
        severity="warning",
        translation_key="signin_expiring",
        translation_placeholders={"expires": "Friday 02:32"},
        data={"entry_id": "entry-1"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expires_at, now",
    [
        (EXPIRES, datetime(2026, 12, 24, 14, 31, tzinfo=UTC)),  # 12 h 1 min left
        (None, datetime(2026, 12, 24, 23, 0, tzinfo=UTC)),  # lifetime unknown
    ],
)
async def test_no_warning_before_the_window_or_when_expiry_is_unknown(expires_at, now):
    """Outside the window the warning is removed, e.g. after signing in again."""
    hass = MagicMock()

    ir = await _update(_api(expires_at), now, hass=hass)

    ir.async_create_issue.assert_not_called()
    ir.async_delete_issue.assert_called_once_with(hass, "myride", "signin_expiring_entry-1")


@pytest.mark.asyncio
async def test_rejected_sign_in_deletes_the_warning():
    """Once the sign-in is rejected, HA's re-authenticate repair takes over from the warning."""
    hass = MagicMock()
    api = _api(EXPIRES)
    api.async_get_students = AsyncMock(side_effect=MyRideAPIError("401"))
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))

    with patch("custom_components.myride.ir") as ir:
        coordinator = MyRideDataUpdateCoordinator(hass, api, _entry())
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    ir.async_delete_issue.assert_called_once_with(hass, "myride", "signin_expiring_entry-1")


def _repair_hass(entry):
    hass = MagicMock()
    hass.config_entries.async_get_entry.side_effect = lambda entry_id: entry if entry_id == "entry-1" else None
    hass.config_entries.flow.async_init = AsyncMock(return_value={"type": "form", "flow_id": "flow-9"})
    return hass


@pytest.mark.asyncio
async def test_repair_confirms_then_opens_the_sign_in():
    entry = _entry()
    entry.title = "My Ride K-12"
    entry.unique_id = None
    hass = _repair_hass(entry)
    flow = await async_create_fix_flow(hass, "signin_expiring_entry-1", {"entry_id": "entry-1"})
    flow.hass = hass

    assert await flow.async_step_init() == {"type": "form", "step_id": "confirm"}
    result = await flow.async_step_confirm({})

    hass.config_entries.flow.async_init.assert_awaited_once_with(
        "myride",
        context={
            "source": "reauth",
            "entry_id": "entry-1",
            "title_placeholders": {"name": "My Ride K-12"},
            "unique_id": None,
        },
        data={"district_id": "district-1", "refresh_token": "refresh-1", "signin_site": "fcps"},
    )
    assert result == {"type": "abort", "reason": "sign_in_again", "next_flow": ("config_flow", "flow-9")}


@pytest.mark.asyncio
async def test_repair_for_a_removed_entry_aborts():
    hass = _repair_hass(None)
    flow = await async_create_fix_flow(hass, "signin_expiring_entry-1", {"entry_id": "entry-1"})
    flow.hass = hass

    assert await flow.async_step_init() == {"type": "abort", "reason": "entry_removed", "next_flow": None}
