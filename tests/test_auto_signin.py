"""Automatic FCPS sign-in in the coordinator: renew the sign-in before it expires or once it's
rejected, fall back to the manual sign-in with a repair when that fails, and don't hammer FCPS."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import homeassistant.util.dt as dt_util

from custom_components.myride import MyRideDataUpdateCoordinator, async_setup_entry
from custom_components.myride.api import MyRideAPIError, MyRideAuthError
from homeassistant.exceptions import ConfigEntryAuthFailed
from tests.fakes import (
    FCPS_AUTHENTICATE,
    FCPS_SERVERINFO,
    FCPS_SUCCESS,
    FakeResponse,
    ScriptedSession,
    fcps_code_step,
    fcps_credentials_step,
    fcps_device_step,
    fcps_routes,
    journey,
)

UTC = timezone.utc
USER = "parent@example.com"
PASSWORD = "correct-horse-battery"
DEVICE_ID = "0123456789abcdef0123456789abcdef01234567"
BASE_DATA = {"district_id": "district-1", "refresh_token": "refresh-old", "signin_site": "fcps"}
AUTO_DATA = {**BASE_DATA, "fcps_username": USER, "fcps_password": PASSWORD, "fcps_device_id": DEVICE_ID}
EXPIRES = datetime(2026, 12, 25, 2, 32, tzinfo=UTC)
IN_WINDOW = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
BEFORE_WINDOW = datetime(2026, 12, 24, 14, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _entry(data=AUTO_DATA):
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = dict(data)
    return entry


def _hass():
    hass = MagicMock()
    # Like Home Assistant, updating the entry replaces its data.
    hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    return hass


def _api():
    api = MagicMock()
    api.async_get_students = AsyncMock(return_value=[])
    api.async_get_buses = AsyncMock(return_value=[])
    api.async_refresh = AsyncMock()
    api.signin_expires_at = EXPIRES
    api.refresh_token = "refresh-old"

    async def exchange(code, verifier):
        api.refresh_token = "refresh-new"
        api.signin_expires_at = EXPIRES + timedelta(days=5)
        return ["district-1"]

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    return api


def _remembered():
    return fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)


def _rejected():
    return {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [FakeResponse(status=401, json_data={"code": 401})]}


def _unreachable():
    return {("POST", FCPS_AUTHENTICATE): [FakeResponse(status=503, json_data={})]}


class Harness:
    """A coordinator for an FCPS entry whose sign-in sessions answer with the given routes."""

    def __init__(self, *route_sets, data=AUTO_DATA, api=None):
        self.hass = _hass()
        self.entry = _entry(data)
        self.api = api or _api()
        self.clock = Clock()
        self.sessions = [ScriptedSession(routes) for routes in route_sets]
        self.used = []
        self.coordinator = MyRideDataUpdateCoordinator(self.hass, self.api, self.entry, clock=self.clock)

    def _session(self, *args, **kwargs):
        session = self.sessions.pop(0)
        self.used.append(session)
        return session

    async def update(self, now=IN_WINDOW):
        dt_util.set_default_time_zone(UTC)
        try:
            with patch("homeassistant.util.dt.now", return_value=now), patch(
                "custom_components.myride.ir"
            ) as ir, patch("custom_components.myride.async_create_clientsession", side_effect=self._session):
                ir.IssueSeverity.WARNING = "warning"
                self.ir = ir
                return await self.coordinator._async_update_data()
        finally:
            dt_util.set_default_time_zone(None)

    def issues(self):
        return {c.args[2]: c.kwargs for c in self.ir.async_create_issue.call_args_list}

    def deleted(self):
        return [c.args[2] for c in self.ir.async_delete_issue.call_args_list]


@pytest.mark.asyncio
async def test_renews_the_sign_in_inside_the_warning_window():
    h = Harness(_remembered())

    await h.update(IN_WINDOW)

    assert h.entry.data == {**AUTO_DATA, "refresh_token": "refresh-new"}
    assert h.issues() == {}
    assert "auto_signin_entry-1" in h.deleted()
    assert "signin_expiring_entry-1" in h.deleted()
    assert h.used[0].detached


@pytest.mark.asyncio
async def test_does_nothing_before_the_window():
    h = Harness(_remembered())

    await h.update(BEFORE_WINDOW)

    assert h.used == []
    assert h.entry.data == AUTO_DATA
    # A repair left from a failure that retrying could fix goes once there's a good sign-in.
    assert "auto_signin_entry-1" in h.deleted()


@pytest.mark.asyncio
async def test_stopped_automatic_sign_in_keeps_its_repair():
    h = Harness(data={**AUTO_DATA, "fcps_signin_blocked": "rejected"})

    await h.update(BEFORE_WINDOW)

    assert "auto_signin_entry-1" not in h.deleted()


@pytest.mark.asyncio
async def test_renews_when_the_refresh_token_is_rejected():
    api = _api()
    api.async_get_students = AsyncMock(side_effect=[MyRideAPIError("401"), [{"StudentId": 1, "RunInfo": []}]])
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("Sign-in was rejected (invalid_grant); sign in again."))
    h = Harness(_remembered(), api=api)

    data = await h.update(BEFORE_WINDOW)

    assert data["students"] == [{"StudentId": 1, "RunInfo": []}]
    assert h.entry.data["refresh_token"] == "refresh-new"


@pytest.mark.asyncio
async def test_without_automatic_sign_in_a_rejected_refresh_still_asks_to_sign_in():
    api = _api()
    api.async_get_students = AsyncMock(side_effect=MyRideAPIError("401"))
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))
    h = Harness(data=BASE_DATA, api=api)

    with pytest.raises(ConfigEntryAuthFailed):
        await h.update(BEFORE_WINDOW)

    assert h.used == []


@pytest.mark.asyncio
async def test_failure_in_the_window_keeps_the_warning_and_raises_a_repair():
    h = Harness(fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step()))

    await h.update(IN_WINDOW)

    issues = h.issues()
    assert issues["signin_expiring_entry-1"]["translation_key"] == "signin_expiring"
    assert issues["auto_signin_entry-1"] == {
        "is_fixable": False,
        "is_persistent": False,
        "severity": "warning",
        "translation_key": "auto_signin_code_required",
    }
    assert h.entry.data == {**AUTO_DATA, "fcps_signin_blocked": "code_required"}


@pytest.mark.asyncio
async def test_failure_after_a_rejected_refresh_falls_back_to_reauth():
    api = _api()
    api.async_get_students = AsyncMock(side_effect=MyRideAPIError("401"))
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))
    h = Harness(_unreachable(), api=api)

    with pytest.raises(ConfigEntryAuthFailed):
        await h.update(BEFORE_WINDOW)

    assert h.issues()["auto_signin_entry-1"]["translation_key"] == "auto_signin_cannot_connect"
    assert h.entry.data == AUTO_DATA  # a network failure is tried again later


@pytest.mark.asyncio
async def test_attempts_at_most_once_an_hour():
    h = Harness(_unreachable(), _unreachable())

    await h.update(IN_WINDOW)
    h.clock.now += 3599
    await h.update(IN_WINDOW)
    assert len(h.used) == 1

    h.clock.now += 1
    await h.update(IN_WINDOW)
    assert len(h.used) == 2


@pytest.mark.asyncio
async def test_rejected_password_is_not_tried_again_until_fixed():
    h = Harness(_rejected())

    await h.update(IN_WINDOW)
    assert h.issues()["auto_signin_entry-1"]["translation_key"] == "auto_signin_rejected"
    assert h.entry.data["fcps_signin_blocked"] == "rejected"

    h.clock.now += 7200
    await h.update(IN_WINDOW)
    assert len(h.used) == 1
    # The manual-sign-in warning still shows.
    assert h.issues()["signin_expiring_entry-1"]["translation_key"] == "signin_expiring"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, repair, blocked",
    [
        (503, "auto_signin_cannot_connect", None),
        (429, "auto_signin_cannot_connect", None),
        (408, "auto_signin_cannot_connect", None),
        (404, "auto_signin_unexpected", "unexpected_step"),
        (403, "auto_signin_unexpected", "unexpected_step"),
    ],
)
async def test_server_info_error_status_is_retried_only_when_transient(status, repair, blocked):
    routes = _remembered()
    routes[("GET", FCPS_SERVERINFO)] = [FakeResponse(status=status, json_data={"code": status})]
    h = Harness(routes)

    await h.update(IN_WINDOW)

    assert h.issues()["auto_signin_entry-1"]["translation_key"] == repair
    assert h.entry.data.get("fcps_signin_blocked") == blocked
    h.api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, repair, blocked",
    [
        (429, "auto_signin_cannot_connect", None),
        (503, "auto_signin_cannot_connect", None),
        (404, "auto_signin_unexpected", "unexpected_step"),
    ],
)
async def test_journey_error_status_is_retried_only_when_transient(status, repair, blocked):
    h = Harness({("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [FakeResponse(status=status, json_data={"code": status})]})

    await h.update(IN_WINDOW)

    assert h.issues()["auto_signin_entry-1"]["translation_key"] == repair
    assert h.entry.data.get("fcps_signin_blocked") == blocked
    h.api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_my_ride_code_raises_the_not_accepted_repair():
    h = Harness(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, callback_state="other"))

    await h.update(IN_WINDOW)

    assert h.issues()["auto_signin_entry-1"]["translation_key"] == "auto_signin_not_accepted"


def _other_district_api():
    """An API whose new sign-in is for an account without the entry's district."""
    api = _api()
    api.access_token = "access-old"
    api.id_token = "id-old"
    api.signed_in_at = EXPIRES - timedelta(days=5)
    api._access_expires_at = 4600.0

    async def exchange(code, verifier):
        api.refresh_token = "refresh-other"
        api.access_token = "access-other"
        api.id_token = "id-other"
        api.signed_in_at = EXPIRES
        api._access_expires_at = 9999.0
        return ["district-9"]

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    return api


@pytest.mark.asyncio
async def test_sign_in_without_the_entrys_district_is_not_saved_and_stops():
    api = _other_district_api()
    h = Harness(_remembered(), api=api)

    await h.update(IN_WINDOW)

    assert h.entry.data == {**AUTO_DATA, "fcps_signin_blocked": "wrong_account"}
    assert h.issues()["auto_signin_entry-1"] == {
        "is_fixable": False,
        "is_persistent": False,
        "severity": "warning",
        "translation_key": "auto_signin_wrong_account",
    }
    assert "auto_signin_entry-1" not in h.deleted()
    # The API goes on with the sign-in it had.
    assert (api.refresh_token, api.access_token, api.id_token) == ("refresh-old", "access-old", "id-old")
    assert (api.signed_in_at, api._access_expires_at) == (EXPIRES - timedelta(days=5), 4600.0)

    # Stopped: not tried again.
    h.clock.now += 7200
    await h.update(IN_WINDOW)
    assert len(h.used) == 1


@pytest.mark.asyncio
async def test_sign_in_without_the_entrys_district_falls_back_to_reauth():
    api = _other_district_api()
    api.async_get_students = AsyncMock(side_effect=MyRideAPIError("401"))
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))
    h = Harness(_remembered(), api=api)

    with pytest.raises(ConfigEntryAuthFailed):
        await h.update(BEFORE_WINDOW)

    assert h.entry.data["refresh_token"] == "refresh-old"
    assert h.entry.data["fcps_signin_blocked"] == "wrong_account"
    assert await h.coordinator.async_try_auto_sign_in() is False


def _no_new_refresh_token_api(token):
    """An API whose new sign-in comes back without a refresh token of its own.

    Like MyRideAPI, a token response without one leaves the refresh token it had (or the given one).
    """
    api = _other_district_api()

    async def exchange(code, verifier):
        api.refresh_token = api.refresh_token if token == "kept" else token
        api.access_token = "access-new"
        api.id_token = "id-new"
        api.signed_in_at = EXPIRES
        api._access_expires_at = 9999.0
        return ["district-1"]

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    return api


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "", "kept"])
async def test_sign_in_without_a_new_refresh_token_keeps_the_old_one_and_retries(token):
    api = _no_new_refresh_token_api(token)
    h = Harness(_remembered(), _remembered(), api=api)

    await h.update(IN_WINDOW)

    assert h.entry.data == AUTO_DATA  # nothing saved, not stopped
    assert h.issues()["auto_signin_entry-1"]["translation_key"] == "auto_signin_not_accepted"
    assert "auto_signin_entry-1" not in h.deleted()
    # The API goes on with the sign-in it had.
    assert (api.refresh_token, api.access_token, api.id_token) == ("refresh-old", "access-old", "id-old")
    assert (api.signed_in_at, api._access_expires_at) == (EXPIRES - timedelta(days=5), 4600.0)

    # Tried again an hour later.
    h.clock.now += 3600
    await h.update(IN_WINDOW)
    assert len(h.used) == 2


def test_wrong_account_repair_text():
    import json
    from pathlib import Path

    strings = json.loads(
        (Path(__file__).parent.parent / "custom_components/myride/translations/en.json").read_text(encoding="utf-8")
    )
    assert strings["issues"]["auto_signin_wrong_account"] == {
        "title": "Automatic sign-in needs attention",
        "description": "The FCPS account no longer has access to this district, so Home Assistant stopped signing in for you. Set up automatic sign-in again in **Settings › Devices & services › My Ride K-12 › Configure**.\n\nUntil then, sign in by hand when Home Assistant asks.",
    }


@pytest.mark.asyncio
async def test_no_secrets_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    ok = Harness(_remembered())
    await ok.update(IN_WINDOW)
    rejected = Harness(_rejected())
    await rejected.update(IN_WINDOW)

    for secret in (USER, PASSWORD, DEVICE_ID, "sso-token-1", "code-123", "refresh-new", "refresh-old"):
        assert secret not in caplog.text
    for call in rejected.ir.async_create_issue.call_args_list:
        assert PASSWORD not in repr(call) and USER not in repr(call)


@pytest.mark.asyncio
async def test_live_updates_go_on_after_an_automatic_sign_in():
    api = MagicMock()
    api.district_id = "district-1"
    api._get_session = AsyncMock(return_value=MagicMock())
    api._async_ensure_fresh_token = AsyncMock(side_effect=[MyRideAuthError("invalid_grant"), asyncio.CancelledError])
    entry = _entry()
    coordinator = MyRideDataUpdateCoordinator(_hass(), api, entry, sleep=AsyncMock())
    coordinator.async_try_auto_sign_in = AsyncMock(return_value=True)

    await coordinator._async_run_signalr()

    entry.async_start_reauth.assert_not_called()
    assert api._async_ensure_fresh_token.await_count == 2


@pytest.mark.asyncio
async def test_live_updates_back_off_while_a_recent_sign_in_keeps_being_rejected():
    """Within the hour a past success is reported again without a new sign-in: reconnecting must
    still wait, with a growing delay, rather than loop at once."""
    api = MagicMock()
    api.district_id = "district-1"
    api._get_session = AsyncMock(return_value=MagicMock())
    attempts = []

    async def rejected():
        attempts.append(1)
        if len(attempts) > 20:  # bound a loop that never waits
            raise asyncio.CancelledError
        raise MyRideAuthError("invalid_grant")

    api._async_ensure_fresh_token = AsyncMock(side_effect=rejected)
    entry = _entry()
    clock = Clock()
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds
        if len(sleeps) == 5:
            raise asyncio.CancelledError

    coordinator = MyRideDataUpdateCoordinator(_hass(), api, entry, clock=clock, sleep=sleep)
    # Automatic sign-in worked a minute ago.
    coordinator._auto_signin_at = clock.now - 60
    coordinator._auto_signin_ok = True

    with patch("custom_components.myride.async_create_clientsession", side_effect=AssertionError("no new sign-in")):
        await coordinator._async_run_signalr()

    assert sleeps == [1, 2, 4, 8, 16]
    assert len(attempts) == 5
    entry.async_start_reauth.assert_not_called()


async def _set_up(data, api=None):
    """Set up an entry (as after a restart); return the entry and the issue registry mock."""
    entry = _entry(data)
    hass = _hass()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    hass.async_create_background_task.side_effect = lambda coro, name: coro.close()
    if api is None:
        api = _api()
        api.signin_expires_at = None  # not about to expire: no renewal at setup
    with patch("custom_components.myride.MyRideAPI", return_value=api), patch(
        "custom_components.myride.async_create_clientsession", side_effect=AssertionError("no sign-in")
    ), patch("custom_components.myride.ir") as ir:
        ir.IssueSeverity.WARNING = "warning"
        try:
            await async_setup_entry(hass, entry)
        except ConfigEntryAuthFailed:
            pass
    return hass, ir


def _auto_signin_issues(hass, ir):
    return [c for c in ir.async_create_issue.call_args_list if c.args[2] == "auto_signin_entry-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason, translation_key",
    [
        ("rejected", "auto_signin_rejected"),
        ("code_required", "auto_signin_code_required"),
        ("code_rejected", "auto_signin_code_required"),
        ("unexpected_step", "auto_signin_unexpected"),
        ("wrong_account", "auto_signin_wrong_account"),
        ("something_new", "auto_signin_unexpected"),
    ],
)
async def test_setup_raises_the_repair_again_for_a_stopped_automatic_sign_in(reason, translation_key):
    hass, ir = await _set_up({**AUTO_DATA, "fcps_signin_blocked": reason})

    issues = _auto_signin_issues(hass, ir)
    assert len(issues) == 1
    assert issues[0].args == (hass, "myride", "auto_signin_entry-1")
    assert issues[0].kwargs == {
        "is_fixable": False,
        "is_persistent": False,
        "severity": "warning",
        "translation_key": translation_key,
    }


@pytest.mark.asyncio
async def test_setup_raises_the_repair_again_even_when_it_asks_to_sign_in_by_hand():
    api = _api()
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))

    hass, ir = await _set_up({**AUTO_DATA, "fcps_signin_blocked": "rejected"}, api=api)

    assert [c.kwargs["translation_key"] for c in _auto_signin_issues(hass, ir)] == ["auto_signin_rejected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [AUTO_DATA, BASE_DATA, {**BASE_DATA, "signin_site": "generic", "fcps_signin_blocked": "rejected"}])
async def test_setup_without_a_stop_raises_no_automatic_sign_in_repair(data):
    hass, ir = await _set_up(data)

    assert _auto_signin_issues(hass, ir) == []


@pytest.mark.asyncio
async def test_setup_signs_in_automatically_when_the_stored_sign_in_has_expired():
    entry = _entry()
    hass = _hass()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    hass.async_create_background_task.side_effect = lambda coro, name: coro.close()
    api = _api()
    api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))
    session = ScriptedSession(_remembered())

    with patch("custom_components.myride.MyRideAPI", return_value=api), patch(
        "custom_components.myride.async_create_clientsession", return_value=session
    ), patch("custom_components.myride.ir"):
        assert await async_setup_entry(hass, entry) is True

    assert entry.data["refresh_token"] == "refresh-new"
