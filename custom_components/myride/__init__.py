"""The My Ride K-12 integration."""
import logging
import asyncio
import time
import aiohttp
import json
from datetime import timedelta, datetime
from typing import Awaitable, Callable, Dict, Any, List, Optional, Tuple
from urllib.parse import quote

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
import homeassistant.util.dt as dt_util

from .const import (
    DOMAIN,
    CONF_DISTRICT_ID,
    CONF_FCPS_BLOCKED,
    CONF_FCPS_DEVICE_ID,
    CONF_FCPS_PASSWORD,
    CONF_FCPS_USERNAME,
    CONF_REFRESH_TOKEN,
    CONF_SIGNIN_SITE,
    auto_signin_issue_id,
    DEFAULT_POLL_INTERVAL_ACTIVE,
    DEFAULT_POLL_INTERVAL_PASSIVE,
    STOP_ARRIVAL_RADIUS_METERS,
    EVENT_MYRIDE_TELEMETRY,
    haversine_distance,
    meters_to_miles,
    meters_to_feet,
    get_field,
    get_run_display_name,
    get_time_suffix,
)
from .api import MyRideAPI, MyRideAuthError, MyRideAPIError
from .fcps_sso import SITE as FCPS_SITE, FcpsSignIn, Outcome, SignInResult


_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.DEVICE_TRACKER]

# Raise the "sign-in expires soon" repair this long before the sign-in expires.
SIGNIN_WARNING = timedelta(hours=12)
# Automatic sign-in: at most one attempt per this many seconds, so a broken setup doesn't hammer FCPS.
AUTO_SIGNIN_INTERVAL = 3600
# Failures that retrying can't fix: automatic sign-in stops until the user sets it up again.
AUTO_SIGNIN_BLOCKING = (
    Outcome.REJECTED,
    Outcome.CODE_REQUIRED,
    Outcome.CODE_REJECTED,
    Outcome.UNEXPECTED_STEP,
    Outcome.WRONG_ACCOUNT,
)
# The "automatic sign-in needs attention" repair's text for each failure.
AUTO_SIGNIN_ISSUES = {
    Outcome.REJECTED: "auto_signin_rejected",
    Outcome.CODE_REQUIRED: "auto_signin_code_required",
    Outcome.CODE_REJECTED: "auto_signin_code_required",
    Outcome.UNEXPECTED_STEP: "auto_signin_unexpected",
    Outcome.NOT_ACCEPTED: "auto_signin_not_accepted",
    Outcome.STATE_MISMATCH: "auto_signin_not_accepted",
    Outcome.CANNOT_CONNECT: "auto_signin_cannot_connect",
    Outcome.WRONG_ACCOUNT: "auto_signin_wrong_account",
}
# The API's sign-in state, put back when an automatic sign-in turns out to be for another account.
_API_SIGNIN_STATE = ("refresh_token", "access_token", "id_token", "signed_in_at", "_access_expires_at")


def _async_migrate_entity_ids(hass: HomeAssistant, entry: ConfigEntry, students: list) -> None:
    """Migrate entity IDs to clean _am / _pm suffixes, eliminating _2 collisions.

    Entity IDs contain student names, so logs name entities by unique ID (student/run numbers).
    """
    try:
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(registry, entry.entry_id)

        target_map: Dict[str, str] = {}
        for student in students:
            student_id = get_field(student, "studentId")
            first = get_field(student, "firstName", "")
            last = get_field(student, "lastName", "")
            student_name = f"{first} {last}".strip()
            slug = student_name.lower().replace(" ", "_")

            runs = get_field(student, "runInfo", [])
            for run in runs:
                run_id = get_field(run, "runId")
                if student_id is None or run_id is None:
                    continue

                display_name = get_run_display_name(run, runs)
                time_suffix = get_time_suffix(display_name)

                target_map[f"myride_{student_id}_{run_id}_bus_tracker"] = f"device_tracker.{slug}_bus{time_suffix}"
                target_map[f"myride_{student_id}_{run_id}_next_stop"] = f"sensor.{slug}_next_bus_stop{time_suffix}"
                target_map[f"myride_{student_id}_{run_id}_bus_status"] = f"sensor.{slug}_bus_status{time_suffix}"
                target_map[f"myride_{student_id}_{run_id}_distance"] = f"sensor.{slug}_bus_distance_to_next_stop{time_suffix}"

        for reg_entry in entries:
            target_id = target_map.get(reg_entry.unique_id)
            if not target_id:
                continue

            if reg_entry.entity_id != target_id:
                existing = registry.async_get(target_id)
                if existing is not None and existing.entity_id != reg_entry.entity_id:
                    # If the existing entity is also slated for migration to a different ID, move it temporarily
                    if existing.unique_id in target_map and target_map[existing.unique_id] != existing.entity_id:
                        temp_id = f"{existing.entity_id}_migrating"
                        try:
                            registry.async_update_entity(existing.entity_id, new_entity_id=temp_id)
                        except Exception:
                            pass
                    else:
                        _LOGGER.debug(
                            "Target entity ID already in use; skipping migration for %s",
                            reg_entry.unique_id,
                        )
                        continue

                _LOGGER.debug(
                    "Migrating entity ID for %s",
                    reg_entry.unique_id,
                )
                try:
                    registry.async_update_entity(reg_entry.entity_id, new_entity_id=target_id)
                except Exception as err:
                    _LOGGER.warning(
                        "Could not migrate entity ID for %s: %s",
                        reg_entry.unique_id,
                        type(err).__name__,
                    )
    except Exception as err:
        _LOGGER.debug("Entity ID migration skipped: %s", type(err).__name__)

def async_track_run_entities(
    entry: ConfigEntry,
    coordinator: "MyRideDataUpdateCoordinator",
    async_add_entities: Callable[[list], None],
    make_entities: Callable[[Any, str, Any], list],
) -> None:
    """Add a platform's entities for each student run, now and whenever a new run appears.

    Runs can be missing at setup (e.g. during a school break), so each coordinator update adds
    entities for runs not seen before, without a reload.
    """
    known: set = set()

    def add_new_runs() -> None:
        new_entities: list = []
        for student in get_field(coordinator.data, "students", []) or []:
            student_id = get_field(student, "studentId")
            if student_id is None:
                continue
            first_name = get_field(student, "firstName", "")
            last_name = get_field(student, "lastName", "")
            student_name = f"{first_name} {last_name}".strip()
            for run in get_field(student, "runInfo", []) or []:
                run_id = get_field(run, "runId")
                if run_id is None or (student_id, run_id) in known:
                    continue
                known.add((student_id, run_id))
                new_entities.extend(make_entities(student_id, student_name, run_id))
        if new_entities:
            async_add_entities(new_entities)

    add_new_runs()
    entry.async_on_unload(coordinator.async_add_listener(add_new_runs))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up My Ride K-12 from a config entry."""
    district_id = entry.data[CONF_DISTRICT_ID]
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)

    # Entries made before 0.3.0 hold a username/password, which My Ride no longer accepts.
    # Raising ConfigEntryAuthFailed makes Home Assistant offer "Re-authenticate" on the entry.
    if not refresh_token:
        raise ConfigEntryAuthFailed("My Ride K-12 now requires signing in through its website; please re-authenticate.")

    session = async_get_clientsession(hass)
    # Entries made before the sign-in site choice have no site stored: that means generic.
    api = MyRideAPI(
        session=session,
        refresh_token=refresh_token,
        district_id=district_id,
        site=entry.data.get(CONF_SIGNIN_SITE),
    )

    coordinator = MyRideDataUpdateCoordinator(hass, api, entry)
    # A stopped automatic sign-in outlives a restart; its repair doesn't, so raise it again.
    coordinator.async_raise_auto_sign_in_stop_repair()

    # Get an access token on startup; if the sign-in has expired, try automatic sign-in (FCPS).
    try:
        try:
            await api.async_refresh()
        except MyRideAuthError:
            if not await coordinator.async_try_auto_sign_in():
                raise
    except MyRideAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except MyRideAPIError as err:
        raise ConfigEntryNotReady(str(err)) from err

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # Migrate legacy entity IDs (e.g. *_2) to specific _am / _pm suffixes
    students = get_field(coordinator.data, "students", [])
    _async_migrate_entity_ids(hass, entry, students)

    # Start the real-time SignalR WebSocket listener
    coordinator.start_signalr()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.stop_signalr()
    return unload_ok


class MyRideDataUpdateCoordinator(DataUpdateCoordinator[Dict[str, Any]]):
    """Coordinator to manage My Ride K-12 data updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: MyRideAPI,
        entry: Optional[ConfigEntry] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_POLL_INTERVAL_PASSIVE),
        )
        self.api = api
        self._entry = entry
        self.last_bus_fetch: datetime = dt_util.now() - timedelta(days=1)
        self.buses: Dict[str, Dict[str, Any]] = {}
        self.completed_stops: Dict[int, set] = {}
        self.live_etas: Dict[str, Dict[str, Any]] = {}
        self._last_stop_distance: Dict[str, float] = {}
        # Day the per-day state belongs to; starting up is not a new day.
        self._last_date: str = dt_util.now().date().isoformat()
        self.signalr_connected = False
        self._signalr_task: Optional[asyncio.Task] = None
        self._clock = clock
        self._sleep = sleep
        self._auto_signin_lock = asyncio.Lock()
        # When automatic sign-in was last tried (clock seconds) and whether it worked.
        self._auto_signin_at: Optional[float] = None
        self._auto_signin_ok = False

    def get_completed_stops(self, run_id: int) -> set:
        """Get the set of completed stop IDs for a run."""
        return self.completed_stops.get(run_id, set())

    def get_stop_distance_trend(self, run_id: int, stop_id: int, current_distance: float) -> Optional[bool]:
        """Check if bus is approaching stop (True) or departing (False)."""
        key = f"{run_id}_{stop_id}"
        prev = self._last_stop_distance.get(key)
        self._last_stop_distance[key] = current_distance
        if prev is None:
            return None
        return current_distance < prev

    def start_signalr(self) -> None:

        """Start the SignalR background task."""
        self._signalr_task = self.hass.async_create_background_task(
            self._async_run_signalr(),
            "myride_signalr"
        )

    async def stop_signalr(self) -> None:
        """Stop the SignalR background task."""
        if self._signalr_task:
            self._signalr_task.cancel()
            try:
                await self._signalr_task
            except asyncio.CancelledError:
                pass
            self._signalr_task = None

    async def _async_run_signalr(self) -> None:
        """Maintain real-time SignalR connection for bus coordinates and ETAs."""
        _LOGGER.info("Starting My Ride K-12 SignalR background task")
        backoff = 1
        
        while True:
            try:
                # 1. Negotiate connection
                session = await self.api._get_session()
                # The tenant comes from an unverified token claim and the connection token from the
                # server: escape both so neither can add query parameters.
                tenant = quote(str(self.api.district_id), safe="")
                negotiate_url = f"https://myridek12.tylerapi.com/livevehiclehub/negotiate?x-tenant-id={tenant}"
                await self.api._async_ensure_fresh_token()
                headers = self.api._get_headers()
                
                async with session.post(negotiate_url, headers=headers) as resp:
                    # The hub answers an expired token with 403 (sometimes 401). Renew it; if the refresh
                    # token is rejected, MyRideAuthError below stops the loop and starts reauth.
                    if resp.status in (401, 403):
                        _LOGGER.info("Access token rejected (%s) during SignalR negotiation, refreshing", resp.status)
                        await self.api.async_refresh()
                        headers = self.api._get_headers()
                        async with session.post(negotiate_url, headers=headers) as retry_resp:
                            if retry_resp.status != 200:
                                raise MyRideAPIError(f"SignalR negotiation retry failed with status {retry_resp.status}")
                            neg_data = await retry_resp.json(content_type=None)
                    elif resp.status != 200:
                        raise MyRideAPIError(f"SignalR negotiation failed with status {resp.status}")
                    else:
                        neg_data = await resp.json(content_type=None)
                    
                connection_token = neg_data.get("connectionToken") or neg_data.get("connectionId")
                if not connection_token:
                    raise MyRideAPIError("Failed to obtain connection token during negotiation")

                
                # 2. Establish WebSocket connection
                ws_url = (
                    f"wss://myridek12.tylerapi.com/livevehiclehub?x-tenant-id={tenant}"
                    f"&id={quote(str(connection_token), safe='')}"
                )
                _LOGGER.info("Connecting to My Ride K-12 live tracking WebSocket")
                
                async with session.ws_connect(ws_url, headers=headers, heartbeat=15) as ws:
                    _LOGGER.info("WebSocket connected, sending handshake")
                    self.signalr_connected = True
                    
                    # Send handshake
                    handshake = {"protocol": "json", "version": 1}
                    await ws.send_str(json.dumps(handshake) + "\x1e")
                    
                    # Read messages loop
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            parts = msg.data.split("\x1e")
                            for part in parts:
                                if not part:
                                    continue
                                try:
                                    data = json.loads(part)
                                except Exception:
                                    continue
                                
                                # Handle message type
                                msg_type = data.get("type")
                                if msg_type == 6:  # Ping
                                    # Respond with a ping to keep connection alive
                                    await ws.send_str('{"type":6}\x1e')
                                elif msg_type == 1:  # Invocation (Event)
                                    # Reset the reconnect backoff only once the hub delivers an event,
                                    # so a hub that keeps dropping (even after the handshake reply)
                                    # isn't retried every second.
                                    backoff = 1
                                    target = data.get("target")
                                    args = data.get("arguments", [])
                                    if target == "NewLocation" and args:
                                        self._handle_new_location(args[0])
                                    elif target == "NewETA" and args:
                                        self._handle_new_eta(args[0])
                                        
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            _LOGGER.warning("WebSocket connection closed or error occurred")
                            break
                            
            except asyncio.CancelledError:
                _LOGGER.info("SignalR background task cancelled")
                self.signalr_connected = False
                break
            except MyRideAuthError as err:
                # The refresh token was rejected: sign in automatically if set up (FCPS) and go on.
                self.signalr_connected = False
                if not await self.async_try_auto_sign_in():
                    # Otherwise retrying can't help, so ask the user to sign in again.
                    _LOGGER.warning("My Ride K-12 sign-in was rejected; stopping live updates: %s", err)
                    if self._entry is not None:
                        self._entry.async_start_reauth(self.hass)
                    break
                # Still back off before reconnecting: within the hour a past success is reported again
                # without a new sign-in, so a server that keeps rejecting it mustn't be retried at once.
            except Exception as err:
                _LOGGER.error("Error in SignalR connection: %s", err)
                self.signalr_connected = False
                
            # Reconnect delay with exponential backoff capped at 60s
            _LOGGER.info("Attempting reconnection in %s seconds...", backoff)
            try:
                await (self._sleep or asyncio.sleep)(backoff)
            except asyncio.CancelledError:
                break
            backoff = min(60, backoff * 2)

    @property
    def _signin_issue_id(self) -> str:
        return f"signin_expiring_{self._entry.entry_id}"

    def _async_check_signin_expiry(self) -> None:
        """Warn shortly before the sign-in expires, so the user can sign in again before tracking stops.

        My Ride limits how long a sign-in lasts (5 days for FCPS) and refreshing doesn't extend it.
        """
        if self._entry is None:
            return
        expires_at = self.api.signin_expires_at
        if expires_at is None or dt_util.now() < expires_at - SIGNIN_WARNING:
            ir.async_delete_issue(self.hass, DOMAIN, self._signin_issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._signin_issue_id,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="signin_expiring",
            translation_placeholders={"expires": dt_util.as_local(expires_at).strftime("%A %H:%M")},
            data={"entry_id": self._entry.entry_id},
        )

    def _signin_expiring(self) -> bool:
        """Whether the sign-in is inside the warning window before it expires."""
        expires_at = self.api.signin_expires_at
        return expires_at is not None and dt_util.now() >= expires_at - SIGNIN_WARNING

    def _auto_signin_credentials(self) -> Optional[Tuple[str, str, str]]:
        """The FCPS user name, password and device ID, if automatic sign-in is set up and not stopped."""
        if self._entry is None:
            return None
        data = self._entry.data
        if data.get(CONF_SIGNIN_SITE) != FCPS_SITE or data.get(CONF_FCPS_BLOCKED):
            return None
        values = tuple(data.get(key) for key in (CONF_FCPS_USERNAME, CONF_FCPS_PASSWORD, CONF_FCPS_DEVICE_ID))
        if not all(isinstance(value, str) and value for value in values):
            return None
        return values

    async def async_try_auto_sign_in(self) -> bool:
        """Sign in to FCPS again without the user, if set up. Return whether there's a new sign-in.

        At most one attempt an hour (a recent success counts: the caller can use its sign-in). On
        failure, the manual sign-in stays as it is, a repair says why, and failures retrying can't
        fix (e.g. a rejected password) stop automatic sign-in until the user sets it up again.
        """
        credentials = self._auto_signin_credentials()
        if credentials is None:
            return False
        async with self._auto_signin_lock:
            now = self._clock()
            if self._auto_signin_at is not None and now - self._auto_signin_at < AUTO_SIGNIN_INTERVAL:
                return self._auto_signin_ok
            self._auto_signin_at = now
            _LOGGER.info("Signing in to FCPS My Ride automatically")
            previous = {name: getattr(self.api, name, None) for name in _API_SIGNIN_STATE}
            result = await self._async_run_auto_sign_in(*credentials)
            if result.outcome is Outcome.SIGNED_IN:
                if not result.covers(self._entry.data.get(CONF_DISTRICT_ID)):
                    # The account no longer has this entry's district.
                    failed = SignInResult(Outcome.WRONG_ACCOUNT)
                elif not result.refresh_token or result.refresh_token == previous["refresh_token"]:
                    # No refresh token of its own (the API keeps the old one then): worth another try.
                    failed = SignInResult(Outcome.NOT_ACCEPTED, "no refresh token")
                else:
                    failed = None
                if failed is not None:
                    # Keep the sign-in the API had.
                    for name, value in previous.items():
                        setattr(self.api, name, value)
                    result = failed
            self._auto_signin_ok = result.outcome is Outcome.SIGNED_IN
            if self._auto_signin_ok:
                self._async_save_refresh_token()
                ir.async_delete_issue(self.hass, DOMAIN, auto_signin_issue_id(self._entry.entry_id))
                ir.async_delete_issue(self.hass, DOMAIN, self._signin_issue_id)
                _LOGGER.info("Automatic FCPS sign-in worked")
                return True
            self._async_auto_sign_in_failed(result)
            return False

    async def _async_run_auto_sign_in(self, username: str, password: str, device_id: str) -> SignInResult:
        # A session of its own, so the FCPS and sign-in cookies stay out of Home Assistant's shared one.
        session = async_create_clientsession(self.hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar())
        try:
            return await FcpsSignIn(session, session.cookie_jar).async_start(username, password, device_id, self.api)
        except Exception as err:  # pylint: disable=broad-except
            return SignInResult(Outcome.CANNOT_CONNECT, type(err).__name__)
        finally:
            session.detach()

    def _async_auto_sign_in_failed(self, result: SignInResult) -> None:
        _LOGGER.warning("Automatic FCPS sign-in failed: %s", result.outcome.value)
        if result.outcome in AUTO_SIGNIN_BLOCKING:
            self.hass.config_entries.async_update_entry(
                self._entry, data={**self._entry.data, CONF_FCPS_BLOCKED: result.outcome.value}
            )
        self._async_raise_auto_sign_in_repair(AUTO_SIGNIN_ISSUES.get(result.outcome, "auto_signin_cannot_connect"))

    def async_raise_auto_sign_in_stop_repair(self) -> None:
        """Raise the repair for a stopped automatic sign-in, e.g. again after a restart.

        Setting automatic sign-in up again or turning it off clears the stop and the repair.
        """
        if self._entry is None or self._entry.data.get(CONF_SIGNIN_SITE) != FCPS_SITE:
            return
        reason = self._entry.data.get(CONF_FCPS_BLOCKED)
        if not reason:
            return
        outcome = next((o for o in AUTO_SIGNIN_BLOCKING if o.value == reason), Outcome.UNEXPECTED_STEP)
        self._async_raise_auto_sign_in_repair(AUTO_SIGNIN_ISSUES[outcome])

    def _async_raise_auto_sign_in_repair(self, translation_key: str) -> None:
        # Not persistent: Home Assistant drops it at a restart, and setup raises it again while
        # automatic sign-in is stopped.
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            auto_signin_issue_id(self._entry.entry_id),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
        )

    def _async_save_refresh_token(self) -> None:
        """Save the refresh token to the entry if My Ride rotated it.

        With refresh-token rotation on, the old token is revoked shortly after a renewal, so a
        restart must start from the newest one. Without rotation the token never changes.
        """
        token = self.api.refresh_token
        if self._entry is None or not token or self._entry.data.get(CONF_REFRESH_TOKEN) == token:
            return
        _LOGGER.debug("My Ride K-12 issued a new refresh token; saving it")
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_REFRESH_TOKEN: token}
        )

    def _roll_over_day(self) -> None:
        """On the first update of a new day, drop the previous day's state.

        Includes the live ETAs and buses the hub sent, so they can't grow without bound or be shown
        again the next day.
        """
        today_str = dt_util.now().date().isoformat()
        if self._last_date != today_str:
            self.completed_stops.clear()
            self._last_stop_distance.clear()
            self.live_etas.clear()
            self.buses.clear()
            self._last_date = today_str

    def _handle_new_location(self, bus_status: Dict[str, Any]) -> None:
        """Handle real-time bus location update."""
        asset_unique_id = get_field(bus_status, "assetUniqueId")
        if not asset_unique_id:
            return
            
        _LOGGER.debug("Received live bus location for %s", asset_unique_id)

        self._roll_over_day()
        self.buses[asset_unique_id] = bus_status
        if self.data is not None:
            self.data["buses"] = list(self.buses.values())

        # Proximity stop progression:
        # Check active runs for this vehicle and detect stop arrival
        bus_lat = get_field(bus_status, "latitude")
        bus_lon = get_field(bus_status, "longitude")
        if bus_lat is not None and bus_lon is not None and self.data:
            students = self.data.get("students", [])
            for student in students:
                run_info = get_field(student, "runInfo", [])
                for run in run_info:
                    active_veh = get_field(run, "activeVehicle") or get_field(run, "assetUniqueId")
                    if active_veh != asset_unique_id:
                        continue
                    run_id = get_field(run, "runId")
                    if run_id is None:
                        continue
                    if run_id not in self.completed_stops:
                        self.completed_stops[run_id] = set()

                    stops = get_field(run, "stopsInfo", [])
                    for stop in stops:
                        stop_id = get_field(stop, "stopId")
                        if stop_id is None or stop_id in self.completed_stops[run_id]:
                            continue
                        stop_lat = get_field(stop, "stopLat")
                        stop_lon = get_field(stop, "stopLong")
                        if stop_lat is None or stop_lon is None:
                            continue

                        dist = haversine_distance(bus_lat, bus_lon, stop_lat, stop_lon)
                        self._last_stop_distance[f"{run_id}_{stop_id}"] = dist

                        if dist <= STOP_ARRIVAL_RADIUS_METERS:
                            _LOGGER.info(
                                "Bus %s arrived within %.1fm of stop %s (run %s)",
                                asset_unique_id, dist, stop_id, run_id
                            )
                            self.completed_stops[run_id].add(stop_id)
                            break

        # Fire HA telemetry event if event bus is available
        try:
            if hasattr(self.hass, "bus") and hasattr(self.hass.bus, "async_fire"):
                self.hass.bus.async_fire(
                    EVENT_MYRIDE_TELEMETRY,
                    {
                        "vehicle_id": asset_unique_id,
                        "latitude": bus_lat,
                        "longitude": bus_lon,
                        "speed": get_field(bus_status, "speed"),
                        "heading": get_field(bus_status, "heading"),
                        "visible_run_name": get_field(bus_status, "visibleRunName"),
                        "log_time": get_field(bus_status, "logTime"),
                    }
                )
        except Exception as err:
            _LOGGER.debug("Could not fire telemetry event: %s", err)

        # Notify Home Assistant that data has updated
        self.async_update_listeners()

    def _handle_new_eta(self, stop_eta: Dict[str, Any]) -> None:
        """Handle real-time stop ETA update."""
        run_id = get_field(stop_eta, "runId")
        stop_id = get_field(stop_eta, "stopId")
        eta_str = get_field(stop_eta, "eta")
        planned_str = get_field(stop_eta, "plannedTime")
        
        if run_id is None or stop_id is None or not eta_str:
            return
            
        _LOGGER.debug("Received live ETA for run %s stop %s", run_id, stop_id)
        self._roll_over_day()
        
        # Calculate new eta_minutes
        try:
            eta_dt = dt_util.parse_datetime(eta_str)
            if not eta_dt:
                return
            now = dt_util.now()
            # If naive, localize
            if eta_dt.tzinfo is None:
                eta_dt = eta_dt.replace(tzinfo=now.tzinfo)
            # Calculate difference in minutes
            diff = (eta_dt - now).total_seconds() / 60.0
            eta_minutes = max(0, int(diff))
        except Exception as err:
            _LOGGER.error("Failed to parse live ETA time: %s", err)
            return

        # Store in persistent self.live_etas map so REST polls don't erase it
        eta_key = f"{run_id}_{stop_id}"
        self.live_etas[eta_key] = {
            "eta": eta_str,
            "eta_minutes": eta_minutes,
            "planned_time": planned_str,
        }

        # Update matching stop in memory
        updated = False
        students = self.data.get("students", []) if self.data else []
        for student in students:
            run_info = get_field(student, "runInfo", [])
            for run in run_info:
                if get_field(run, "runId") == run_id:
                    stops = get_field(run, "stopsInfo", [])
                    for stop in stops:
                        if get_field(stop, "stopId") == stop_id:
                            # Update stopTime to the new ETA timestamp
                            stop["stopTime"] = eta_str
                            stop["etaMinutes"] = eta_minutes
                            stop["tylerEta"] = eta_str
                            stop["tylerEtaMinutes"] = eta_minutes
                            updated = True
                            
        if updated:
            # Notify Home Assistant that data has updated
            self.async_update_listeners()

    async def _async_get_students(self) -> List[Dict[str, Any]]:
        try:
            return await self.api.async_get_students()
        except MyRideAPIError:
            # Token expired or invalid, attempt self-healing token refresh
            _LOGGER.info("Session expired or invalid, refreshing Cognito tokens")
            await self.api.async_refresh()
            return await self.api.async_get_students()

    async def _async_update_data(self) -> Dict[str, Any]:

        """Fetch latest student and bus data dynamically."""
        self._roll_over_day()
        now = dt_util.now()
        
        try:
            # 1. Fetch students & schedules; if the sign-in was rejected, try automatic sign-in (FCPS).
            try:
                students = await self._async_get_students()
            except MyRideAuthError:
                if not await self.async_try_auto_sign_in():
                    raise
                students = await self._async_get_students()

        except MyRideAuthError as err:
            # The refresh token was rejected: Home Assistant starts the reauth flow, whose repair
            # replaces the "expires soon" one.
            if self._entry is not None:
                ir.async_delete_issue(self.hass, DOMAIN, self._signin_issue_id)
            raise ConfigEntryAuthFailed(str(err)) from err
        except MyRideAPIError as err:
            raise UpdateFailed(f"Failed to communicate with My Ride K-12 API: {err}") from err

        self._async_save_refresh_token()
        if self._auto_signin_credentials() is not None:
            if self._signin_expiring():
                await self.async_try_auto_sign_in()
            else:
                # Signed in (e.g. by hand) since a failure that retrying could fix: nothing to fix now.
                ir.async_delete_issue(self.hass, DOMAIN, auto_signin_issue_id(self._entry.entry_id))
        self._async_check_signin_expiry()

        # Re-apply any live ETAs from SignalR that are currently stored
        for student in students:
            run_info = get_field(student, "runInfo", [])
            for run in run_info:
                r_id = get_field(run, "runId")
                stops = get_field(run, "stopsInfo", [])
                for stop in stops:
                    s_id = get_field(stop, "stopId")
                    eta_key = f"{r_id}_{s_id}"
                    if eta_key in self.live_etas:
                        live_info = self.live_etas[eta_key]
                        stop["stopTime"] = live_info["eta"]
                        stop["etaMinutes"] = live_info["eta_minutes"]
                        stop["tylerEta"] = live_info["eta"]
                        stop["tylerEtaMinutes"] = live_info["eta_minutes"]


        # 2. Check for active routes
        has_active_run = False
        for student in students:
            run_info = get_field(student, "runInfo", [])
            for run in run_info:
                stops = get_field(run, "stopsInfo", [])
                if not stops:
                    continue

                stop_times = []
                for stop in stops:
                    time_str = get_field(stop, "plannedStopTime") or get_field(stop, "stopTime")
                    if time_str:
                        try:
                            parsed_dt = dt_util.parse_datetime(time_str)
                            if parsed_dt:
                                # Construct timezone-aware stop time for today
                                stop_time_today = datetime(
                                    year=now.year,
                                    month=now.month,
                                    day=now.day,
                                    hour=parsed_dt.hour,
                                    minute=parsed_dt.minute,
                                    second=parsed_dt.second,
                                    microsecond=parsed_dt.microsecond,
                                    tzinfo=now.tzinfo
                                )
                                stop_times.append(stop_time_today)
                        except Exception: # pylint: disable=broad-except
                            pass

                if not stop_times:
                    continue

                start_time = min(stop_times)
                end_time = max(stop_times)

                # Check if running today
                running_days = get_field(run, "runningDays", [])
                is_running_today = False
                today_date_str = now.date().isoformat()

                for day in running_days:
                    if today_date_str in day:
                        is_running_today = True
                        break

                if not running_days:
                    # Fallback to weekday matching (MTWRF)
                    days_str = get_field(run, "days") or ""
                    weekday_map = {0: "M", 1: "T", 2: "W", 3: "R", 4: "F", 5: "S", 6: "U"}
                    current_weekday_char = weekday_map[now.weekday()]
                    if current_weekday_char in days_str:
                        is_running_today = True

                if is_running_today:
                    # Match buffer - start polling 30 mins before, stop 30 mins after
                    start_limit = start_time - timedelta(minutes=30)
                    end_limit = end_time + timedelta(minutes=30)
                    if start_limit <= now <= end_limit:
                        has_active_run = True
                        break
            if has_active_run:
                break

        # 3. Adjust polling interval dynamically
        new_interval = (
            timedelta(seconds=DEFAULT_POLL_INTERVAL_ACTIVE)
            if has_active_run
            else timedelta(seconds=DEFAULT_POLL_INTERVAL_PASSIVE)
        )
        if self.update_interval != new_interval:
            _LOGGER.info("Switching My Ride K-12 poll frequency to %s", new_interval)
            self.update_interval = new_interval

        # 4. Try fetching REST API bus coordinates as a fallback/sync method,
        # but don't fail if the REST endpoint returns 500.
        buses = []
        if has_active_run or (now - self.last_bus_fetch > timedelta(seconds=DEFAULT_POLL_INTERVAL_PASSIVE)):
            try:
                buses = await self.api.async_get_buses()
                self.last_bus_fetch = now
                for bus in buses:
                    uid = get_field(bus, "assetUniqueId")
                    if uid:
                        self.buses[uid] = bus
            except MyRideAPIError as err:
                _LOGGER.debug("Could not fetch active bus locations via REST API (this is normal if district uses WebSocket only): %s", err)
                buses = list(self.buses.values())
        else:
            buses = list(self.buses.values())

        return {
            "students": students,
            "buses": list(self.buses.values()),
            "has_active_run": has_active_run,
        }
