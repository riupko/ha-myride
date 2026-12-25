import asyncio
from types import SimpleNamespace

import aiohttp
import pytest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, AsyncMock, patch
from custom_components.myride import MyRideDataUpdateCoordinator, async_setup_entry
from custom_components.myride.api import MyRideAPI, MyRideAPIError, MyRideAuthError
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
import homeassistant.util.dt as dt_util
from tests.fakes import FakeResponse, fake_session

@pytest.mark.asyncio
async def test_coordinator_passive_polling():
    """Test coordinator updates data and switches to passive interval when no active run is present."""
    mock_api = MagicMock()
    mock_api.async_get_students = AsyncMock(return_value=[
        {
            "StudentId": 111,
            "RunInfo": [
                {
                    "RunId": 999,
                    "Days": "MTWRF",
                    "RunningDays": [],
                    "StopsInfo": [
                        {
                            # Route is at 10 AM, but we'll mock current time to be 2 PM (inactive)
                            "StopTime": "2026-08-24T10:00:00Z", 
                        }
                    ]
                }
            ]
        }
    ])
    mock_api.async_get_buses = AsyncMock(return_value=[])
    
    mock_now = datetime(2026, 8, 24, 14, 0, 0, tzinfo=dt_util.UTC) # 2:00 PM
    with patch("homeassistant.util.dt.now", return_value=mock_now):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), mock_api)
        data = await coordinator._async_update_data()
        
        assert data["has_active_run"] is False
        assert coordinator.update_interval == timedelta(seconds=900)
        mock_api.async_get_buses.assert_called_once() # Fetched on startup/passive update

@pytest.mark.asyncio
async def test_coordinator_active_polling():
    """Test coordinator switches to active interval when an active run is detected right now."""
    mock_api = MagicMock()
    mock_api.async_get_students = AsyncMock(return_value=[
        {
            "StudentId": 111,
            "RunInfo": [
                {
                    "RunId": 999,
                    "Days": "MTWRF",
                    "RunningDays": ["2026-08-24T00:00:00Z"],
                    "StopsInfo": [
                        {
                            # Route is at 10:00 AM, current time is 9:45 AM (active)
                            "PlannedStopTime": "2026-08-24T10:00:00Z", 
                        }
                    ]
                }
            ]
        }
    ])
    mock_api.async_get_buses = AsyncMock(return_value=[{"AssetUniqueId": "BUS42"}])
    
    mock_now = datetime(2026, 8, 24, 9, 45, 0, tzinfo=dt_util.UTC) # 9:45 AM
    with patch("homeassistant.util.dt.now", return_value=mock_now):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), mock_api)
        data = await coordinator._async_update_data()
        
        assert data["has_active_run"] is True
        assert coordinator.update_interval == timedelta(seconds=30)
        mock_api.async_get_buses.assert_called_once()

@pytest.mark.asyncio
async def test_coordinator_self_healing():
    """Test coordinator refreshes the Cognito tokens if student API call fails with API error."""
    mock_api = MagicMock()
    # First call fails, second call succeeds after the refresh
    mock_api.async_get_students = AsyncMock(side_effect=[
        MyRideAPIError("Unauthorized token"),
        [{"StudentId": 111, "RunInfo": []}]
    ])
    mock_api.async_refresh = AsyncMock()
    mock_api.async_get_buses = AsyncMock(return_value=[])

    coordinator = MyRideDataUpdateCoordinator(MagicMock(), mock_api)
    data = await coordinator._async_update_data()

    assert len(data["students"]) == 1
    mock_api.async_refresh.assert_called_once_with()
    assert mock_api.async_get_students.call_count == 2

@pytest.mark.asyncio
async def test_coordinator_rejected_refresh_starts_reauth():
    """A rejected refresh token raises ConfigEntryAuthFailed, so Home Assistant asks to sign in again."""
    mock_api = MagicMock()
    mock_api.async_get_students = AsyncMock(side_effect=MyRideAPIError("Unauthorized token"))
    mock_api.async_refresh = AsyncMock(side_effect=MyRideAuthError("invalid_grant"))

    coordinator = MyRideDataUpdateCoordinator(MagicMock(), mock_api)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

@pytest.mark.asyncio
async def test_setup_entry_without_refresh_token_starts_reauth():
    """Entries made with a username/password before 0.3.0 go straight to reauth."""
    entry = MagicMock()
    entry.data = {"username": "old@example.com", "password": "old", "district_id": "district-1"}

    with patch("custom_components.myride.MyRideAPI") as mock_api_class:
        with pytest.raises(ConfigEntryAuthFailed):
            await async_setup_entry(MagicMock(), entry)
        mock_api_class.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, expected",
    [
        (MyRideAuthError("invalid_grant"), ConfigEntryAuthFailed),
        (MyRideAPIError("Network down"), ConfigEntryNotReady),
    ],
)
async def test_setup_entry_refresh_errors(error, expected):
    entry = MagicMock()
    entry.data = {"district_id": "district-1", "refresh_token": "stored-refresh-token"}

    with patch("custom_components.myride.MyRideAPI") as mock_api_class:
        mock_api_class.return_value.async_refresh = AsyncMock(side_effect=error)
        with pytest.raises(expected):
            await async_setup_entry(MagicMock(), entry)
        assert mock_api_class.call_args.kwargs["refresh_token"] == "stored-refresh-token"
        assert mock_api_class.call_args.kwargs["district_id"] == "district-1"

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_site, expected_client_id",
    [
        ({"signin_site": "fcps"}, "4kglamo8q0625b9ppl1bi30os6"),
        ({"signin_site": "generic"}, "3c5382gsq7g13djnejo98p2d98"),
        ({}, "3c5382gsq7g13djnejo98p2d98"),  # entries made before the site choice
    ],
)
async def test_setup_entry_refreshes_with_stored_site(stored_site, expected_client_id):
    """Setup refreshes the token against the app client of the entry's sign-in site."""
    entry = MagicMock()
    entry.data = {"district_id": "district-1", "refresh_token": "stored-refresh-token", **stored_site}
    session = MagicMock()
    session.closed = False
    session.post.return_value = FakeResponse(status=400, json_data={"error": "invalid_grant"})

    with patch("custom_components.myride.async_get_clientsession", return_value=session):
        with pytest.raises(ConfigEntryAuthFailed):
            await async_setup_entry(MagicMock(), entry)

    form = session.post.call_args.kwargs["data"]
    assert form["grant_type"] == "refresh_token"
    assert form["client_id"] == expected_client_id

def _live_api(session, district_id="district-1"):
    """A real MyRideAPI talking to a faked aiohttp session."""
    return MyRideAPI(session=session, access_token="access", refresh_token="refresh", district_id=district_id)

def _text(data):
    return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data)

class _FakeHubSocket:
    """A hub socket that sends the given frames, then closes."""

    def __init__(self, frames=()):
        self.send_str = AsyncMock()
        self._frames = list(frames)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

def _negotiate_ok(token="tok"):
    return FakeResponse(status=200, json_data={"connectionToken": token})

@pytest.mark.asyncio
async def test_live_updates_start_reauth_when_refresh_token_is_rejected():
    """A revoked refresh token stops the live-update loop and asks the user to sign in again,
    instead of retrying it forever."""
    hass = MagicMock()
    entry = MagicMock()
    session = fake_session()
    session.post.side_effect = [
        FakeResponse(status=401),  # negotiate: access token expired
        FakeResponse(status=400, json_data={"error": "invalid_grant"}),  # refresh token rejected
    ]
    coordinator = MyRideDataUpdateCoordinator(hass, _live_api(session), entry)

    with patch("custom_components.myride.asyncio.sleep", AsyncMock(side_effect=AssertionError("retried"))):
        await coordinator._async_run_signalr()

    assert session.post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    entry.async_start_reauth.assert_called_once_with(hass)

@pytest.mark.asyncio
async def test_live_updates_stop_on_403_when_refresh_token_is_rejected():
    """The hub answers an expired token with 403: renew it first, and stop (asking the user to sign
    in again) if the refresh token is rejected, instead of retrying every minute."""
    hass = MagicMock()
    entry = MagicMock()
    session = fake_session()
    session.post.side_effect = [
        FakeResponse(status=403),  # negotiate: access token expired
        FakeResponse(status=400, json_data={"error": "invalid_grant"}),  # refresh token rejected
    ]
    coordinator = MyRideDataUpdateCoordinator(hass, _live_api(session), entry)

    with patch("custom_components.myride.asyncio.sleep", AsyncMock(side_effect=AssertionError("retried"))):
        await coordinator._async_run_signalr()

    assert session.post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    entry.async_start_reauth.assert_called_once_with(hass)

@pytest.mark.asyncio
async def test_live_update_urls_escape_tenant_and_connection_token():
    """Values from the (unverified) ID token and the server can't add query parameters to the URLs."""
    session = fake_session(post_response=_negotiate_ok("tok&evil=1"))
    session.ws_connect.side_effect = asyncio.CancelledError
    coordinator = MyRideDataUpdateCoordinator(MagicMock(), _live_api(session, "district 1&x=y"), MagicMock())

    await coordinator._async_run_signalr()

    assert session.post.call_args.args[0] == (
        "https://myridek12.tylerapi.com/livevehiclehub/negotiate?x-tenant-id=district%201%26x%3Dy"
    )
    assert session.ws_connect.call_args.args[0] == (
        "wss://myridek12.tylerapi.com/livevehiclehub?x-tenant-id=district%201%26x%3Dy&id=tok%26evil%3D1"
    )

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frames",
    [
        [],  # accepts and drops at once
        [_text("{}\x1e"), _text('{"type":6}\x1e')],  # acknowledges the handshake, pings, then drops
    ],
)
async def test_live_updates_back_off_when_hub_drops_without_events(frames):
    """A hub that keeps dropping before sending any bus event is retried with growing delays."""
    session = fake_session(post_response=_negotiate_ok())
    session.ws_connect.side_effect = lambda *args, **kwargs: _FakeHubSocket(frames)
    coordinator = MyRideDataUpdateCoordinator(MagicMock(), _live_api(session), MagicMock())
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])

    with patch("custom_components.myride.asyncio.sleep", sleep):
        await coordinator._async_run_signalr()

    assert [c.args[0] for c in sleep.call_args_list] == [1, 2, 4]

@pytest.mark.asyncio
async def test_live_updates_backoff_resets_after_a_bus_event():
    """Once the hub delivers a bus event, the next drop is retried after the shortest delay again."""
    event = _text('{"type":1,"target":"NewLocation","arguments":[{"assetUniqueId":"BUS-1"}]}\x1e')
    sockets = [_FakeHubSocket(), _FakeHubSocket(), _FakeHubSocket([event])]
    session = fake_session(post_response=_negotiate_ok())
    session.ws_connect.side_effect = lambda *args, **kwargs: sockets.pop(0)
    coordinator = MyRideDataUpdateCoordinator(MagicMock(), _live_api(session), MagicMock())
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])

    with patch("custom_components.myride.asyncio.sleep", sleep):
        await coordinator._async_run_signalr()

    assert [c.args[0] for c in sleep.call_args_list] == [1, 2, 1]

DAY_1 = datetime(2026, 8, 24, 15, 0, 0, tzinfo=dt_util.UTC)
DAY_2 = datetime(2026, 8, 25, 6, 30, 0, tzinfo=dt_util.UTC)

def _eta(run_id=999, stop_id=888, eta="2026-08-24T15:20:00+00:00"):
    return {"runId": run_id, "stopId": stop_id, "eta": eta, "plannedTime": eta}

def test_first_bus_event_after_start_keeps_polled_buses_and_etas():
    """Starting up isn't a new day: buses from the first poll and ETAs that came first are kept."""
    with patch.object(dt_util, "now", return_value=DAY_1):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), MagicMock(), MagicMock())
        coordinator.buses["POLLED-BUS"] = {"assetUniqueId": "POLLED-BUS"}  # as the first REST poll stores it
        coordinator._handle_new_eta(_eta())
        coordinator._handle_new_location({"assetUniqueId": "LIVE-BUS", "latitude": 1.0, "longitude": 2.0})

    assert sorted(coordinator.buses) == ["LIVE-BUS", "POLLED-BUS"]
    assert list(coordinator.live_etas) == ["999_888"]

def test_new_day_drops_yesterdays_buses_and_etas_at_first_location():
    """The first bus position of a new day drops the previous day's buses and ETAs."""
    with patch.object(dt_util, "now", return_value=DAY_1):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), MagicMock(), MagicMock())
        coordinator._handle_new_location({"assetUniqueId": "YESTERDAYS-BUS", "latitude": 1.0, "longitude": 2.0})
        coordinator._handle_new_eta(_eta())

    with patch.object(dt_util, "now", return_value=DAY_2):
        coordinator._handle_new_location({"assetUniqueId": "TODAYS-BUS", "latitude": 1.0, "longitude": 2.0})

    assert list(coordinator.buses) == ["TODAYS-BUS"]
    assert coordinator.live_etas == {}

def test_new_day_drops_yesterdays_etas_at_first_eta():
    """An ETA arriving first on a new day also drops the previous day's ETAs."""
    with patch.object(dt_util, "now", return_value=DAY_1):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), MagicMock(), MagicMock())
        coordinator._handle_new_eta(_eta(stop_id=111))

    with patch.object(dt_util, "now", return_value=DAY_2):
        coordinator._handle_new_eta(_eta(stop_id=222, eta="2026-08-25T06:50:00+00:00"))

    assert list(coordinator.live_etas) == ["999_222"]

@pytest.mark.asyncio
async def test_new_day_poll_does_not_reapply_yesterdays_etas():
    """The first poll of a new day shows the planned schedule, not the previous day's live ETAs."""
    def students():
        return [{"StudentId": 1, "RunInfo": [{"RunId": 999, "Days": "MTWRF", "RunningDays": [],
                 "StopsInfo": [{"StopId": 888, "StopTime": "2026-08-24T15:20:00Z"}]}]}]
    api = MagicMock()
    api.async_get_students = AsyncMock(side_effect=lambda: students())
    api.async_get_buses = AsyncMock(return_value=[])
    api.signin_expires_at = None

    with patch.object(dt_util, "now", return_value=DAY_1):
        coordinator = MyRideDataUpdateCoordinator(MagicMock(), api, MagicMock())
        coordinator._handle_new_eta(_eta())

    with patch.object(dt_util, "now", return_value=DAY_2):
        data = await coordinator._async_update_data()

    stop = data["students"][0]["RunInfo"][0]["StopsInfo"][0]
    assert "etaMinutes" not in stop
    assert "stopTime" not in stop  # the live-ETA overlay key


@pytest.mark.asyncio
async def test_coordinator_handle_new_location_proximity_and_event():
    """Test _handle_new_location marks stop completed on arrival within 150m and fires telemetry event."""
    mock_api = MagicMock()
    mock_hass = MagicMock()
    mock_hass.bus = MagicMock()

    coordinator = MyRideDataUpdateCoordinator(mock_hass, mock_api)
    coordinator.data = {
        "students": [
            {
                "StudentId": 111,
                "RunInfo": [
                    {
                        "RunId": 999,
                        "ActiveVehicle": "BUS42",
                        "StopsInfo": [
                            {
                                "StopId": 501,
                                "StopLat": 34.0522,
                                "StopLong": -118.2437,
                            }
                        ]
                    }
                ]
            }
        ],
        "buses": [],
        "has_active_run": True
    }

    # Location ~93 meters from stop 501 (within 150m threshold)
    bus_payload = {
        "AssetUniqueId": "BUS42",
        "Latitude": 34.0530,
        "Longitude": -118.2440,
        "Speed": 20,
        "Heading": 180,
        "VisibleRunName": "Route 10 AM",
        "LogTime": "2026-08-24T10:00:00Z"
    }

    coordinator._handle_new_location(bus_payload)

    # 1. Verify stop was added to completed_stops
    assert 501 in coordinator.get_completed_stops(999)

    # 2. Verify telemetry event was fired
    mock_hass.bus.async_fire.assert_called_once()
    event_name, event_data = mock_hass.bus.async_fire.call_args[0]
    assert event_name == "myride_telemetry_updated"
    assert event_data["vehicle_id"] == "BUS42"
    assert event_data["latitude"] == 34.0530
    assert event_data["longitude"] == -118.2440
    assert event_data["speed"] == 20

@pytest.mark.asyncio
async def test_coordinator_live_eta_preservation():
    """Test coordinator preserves live SignalR ETA across subsequent REST polls."""
    mock_api = MagicMock()
    # REST API returns static stop without live ETA
    mock_api.async_get_students = AsyncMock(return_value=[
        {
            "StudentId": 111,
            "RunInfo": [
                {
                    "RunId": 999,
                    "ActiveVehicle": "BUS42",
                    "Days": "MTWRF",
                    "RunningDays": [],
                    "StopsInfo": [
                        {
                            "StopId": 501,
                            "StopTime": "2026-08-24T08:00:00Z",
                            "PlannedStopTime": "2026-08-24T08:00:00Z",
                        }
                    ]
                }
            ]
        }
    ])
    mock_api.async_get_buses = AsyncMock(return_value=[])

    coordinator = MyRideDataUpdateCoordinator(MagicMock(), mock_api)
    coordinator.data = {"students": [], "buses": [], "has_active_run": False}

    # Simulate live ETA arrival over SignalR
    mock_now = datetime(2026, 8, 24, 7, 50, 0, tzinfo=dt_util.UTC)
    with patch("homeassistant.util.dt.now", return_value=mock_now):
        coordinator._handle_new_eta({
            "RunId": 999,
            "StopId": 501,
            "Eta": "2026-08-24T08:05:00Z",
            "PlannedTime": "2026-08-24T08:00:00Z",
        })

        # REST poll runs
        data = await coordinator._async_update_data()

        # Stop should retain live ETA rather than being overwritten by static REST data
        stop = data["students"][0]["RunInfo"][0]["StopsInfo"][0]
        assert stop["stopTime"] == "2026-08-24T08:05:00Z"
        assert stop["tylerEta"] == "2026-08-24T08:05:00Z"
        assert stop["etaMinutes"] == 15

@pytest.mark.asyncio
async def test_async_migrate_entity_ids():
    """Test _async_migrate_entity_ids renames collision _2 and unadorned entity IDs to _am and _pm."""
    from custom_components.myride.__init__ import _async_migrate_entity_ids
    from homeassistant.helpers import entity_registry as er

    mock_hass = MagicMock()
    mock_entry = MagicMock()
    mock_entry.entry_id = "test_entry"

    students = [
        {
            "StudentId": 111,
            "FirstName": "Jane",
            "LastName": "Doe",
            "RunInfo": [
                {
                    "RunId": 101,
                    "RunName": "",
                    "StopsInfo": [{"plannedStopTime": "2026-10-28T07:30:00Z"}],
                },
                {
                    "RunId": 102,
                    "RunName": "",
                    "StopsInfo": [{"plannedStopTime": "2026-10-28T15:00:00Z"}],
                }
            ]
        }
    ]

    mock_reg = MagicMock()
    er.async_get.return_value = mock_reg

    # Existing entries with legacy names and _2 collision
    am_tracker = MagicMock()
    am_tracker.unique_id = "myride_111_101_bus_tracker"
    am_tracker.entity_id = "device_tracker.jane_doe_bus"

    pm_tracker = MagicMock()
    pm_tracker.unique_id = "myride_111_102_bus_tracker"
    pm_tracker.entity_id = "device_tracker.jane_doe_bus_2"

    er.async_entries_for_config_entry.return_value = [am_tracker, pm_tracker]
    mock_reg.async_get.return_value = None  # target IDs not in use

    _async_migrate_entity_ids(mock_hass, mock_entry, students)

    mock_reg.async_update_entity.assert_any_call("device_tracker.jane_doe_bus", new_entity_id="device_tracker.jane_doe_bus_am")
    mock_reg.async_update_entity.assert_any_call("device_tracker.jane_doe_bus_2", new_entity_id="device_tracker.jane_doe_bus_pm")


@pytest.mark.asyncio
async def test_async_migrate_entity_ids_route_name_with_am_word():
    """Test _async_migrate_entity_ids does not name a PM route _am just because name contains 'am'."""
    from custom_components.myride.__init__ import _async_migrate_entity_ids
    from homeassistant.helpers import entity_registry as er

    mock_hass = MagicMock()
    mock_entry = MagicMock()
    mock_entry.entry_id = "test_entry"

    students = [
        {
            "StudentId": 222,
            "FirstName": "Alex",
            "LastName": "Smith",
            "RunInfo": [
                {
                    "RunId": 201,
                    "RunName": "Campus",
                    "StopsInfo": [{"plannedStopTime": "2026-10-28T07:45:00Z"}],
                },
                {
                    "RunId": 202,
                    "RunName": "Campus",
                    "StopsInfo": [{"plannedStopTime": "2026-10-28T15:15:00Z"}],
                }
            ]
        }
    ]

    mock_reg = MagicMock()
    er.async_get.return_value = mock_reg

    # Existing entries with legacy names
    am_tracker = MagicMock()
    am_tracker.unique_id = "myride_222_201_bus_tracker"
    am_tracker.entity_id = "device_tracker.alex_smith_bus"

    pm_tracker = MagicMock()
    pm_tracker.unique_id = "myride_222_202_bus_tracker"
    pm_tracker.entity_id = "device_tracker.alex_smith_bus_2"

    er.async_entries_for_config_entry.return_value = [am_tracker, pm_tracker]
    mock_reg.async_get.return_value = None

    _async_migrate_entity_ids(mock_hass, mock_entry, students)

    mock_reg.async_update_entity.assert_any_call("device_tracker.alex_smith_bus", new_entity_id="device_tracker.alex_smith_bus_am")
    mock_reg.async_update_entity.assert_any_call("device_tracker.alex_smith_bus_2", new_entity_id="device_tracker.alex_smith_bus_pm")




def _token_entry():
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"district_id": "district-1", "refresh_token": "refresh-1", "signin_site": "fcps"}
    return entry

def _token_api(refresh_token):
    api = MagicMock()
    api.async_get_students = AsyncMock(return_value=[])
    api.async_get_buses = AsyncMock(return_value=[])
    api.signin_expires_at = None
    api.refresh_token = refresh_token
    return api

@pytest.mark.asyncio
async def test_rotated_refresh_token_saved_to_the_entry():
    """If My Ride returns a new refresh token, it's saved, so a restart doesn't reuse a revoked one."""
    hass = MagicMock()
    entry = _token_entry()

    await MyRideDataUpdateCoordinator(hass, _token_api("refresh-2"), entry)._async_update_data()

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, data={"district_id": "district-1", "refresh_token": "refresh-2", "signin_site": "fcps"}
    )

@pytest.mark.asyncio
async def test_unchanged_refresh_token_not_written():
    hass = MagicMock()

    await MyRideDataUpdateCoordinator(hass, _token_api("refresh-1"), _token_entry())._async_update_data()

    hass.config_entries.async_update_entry.assert_not_called()