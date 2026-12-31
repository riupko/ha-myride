import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, AsyncMock

# Stub out the homeassistant hierarchy to allow tests to run without the full HA package.
class MockConfigFlow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def __init__(self):
        self.hass = MagicMock()
        self.context = {}

    def async_show_form(self, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
            "description_placeholders": description_placeholders or {},
        }

    def async_create_entry(self, title, data):
        return {
            "type": "create_entry",
            "title": title,
            "data": data,
        }

    def _get_reauth_entry(self):
        return self.reauth_entry

    def async_update_reload_and_abort(self, entry, data=None):
        return {
            "type": "abort",
            "reason": "reauth_successful",
            "entry": entry,
            "data": data,
        }


class MockOptionsFlow:
    """Options flow: Home Assistant sets hass and config_entry before the first step."""

    hass = None
    config_entry = None

    def async_show_form(self, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
            "description_placeholders": description_placeholders or {},
        }

    def async_show_menu(self, step_id, menu_options, description_placeholders=None):
        return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

    def async_create_entry(self, title="", data=None):
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, reason, description_placeholders=None):
        return {"type": "abort", "reason": reason}

    def async_remove(self):
        pass


class ConfigEntryAuthFailed(Exception):
    pass


class ConfigEntryNotReady(Exception):
    pass

# Define homeassistant.util.dt mock
class MockDtUtil:
    UTC = timezone.utc
    _default_tz = None

    def set_default_time_zone(self, tz):
        self._default_tz = tz

    def now(self) -> datetime:
        return datetime.now(self._default_tz or self.UTC)

    def parse_datetime(self, time_str: str) -> datetime:
        if time_str.endswith("Z"):
            time_str = time_str[:-1] + "+00:00"
        return datetime.fromisoformat(time_str)

    def as_local(self, dt: datetime) -> datetime:
        if self._default_tz is not None:
            return dt.astimezone(self._default_tz)
        if dt.tzinfo is not None:
            return dt.astimezone()
        return dt

# Define a real class for DataUpdateCoordinator to avoid subclassing MagicMock
class MockDataUpdateCoordinator:
    def __init__(self, hass, logger, name, update_interval=None):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.data = None

    @classmethod
    def __class_getitem__(cls, item):
        return cls

    async def async_config_entry_first_refresh(self):
        self.data = await self._async_update_data()

    def async_update_listeners(self):
        pass


# Define mock entities for subclassing (keeping them separate to avoid MRO conflicts)
class MockCoordinatorEntity:
    def __init__(self, coordinator, context=None):
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self._attr_unique_id = None
        self._attr_name = None

    @classmethod
    def __class_getitem__(cls, item):
        return cls

class MockSensorEntity:
    pass

class MockTrackerEntity:
    pass

# Define and register mocks
ha_config_entries = MagicMock()
ha_config_entries.ConfigFlow = MockConfigFlow
ha_config_entries.OptionsFlow = MockOptionsFlow

ha_helpers = MagicMock()
ha_helpers.aiohttp_client = MagicMock()
ha_helpers.update_coordinator = MagicMock()
ha_helpers.update_coordinator.DataUpdateCoordinator = MockDataUpdateCoordinator
ha_helpers.update_coordinator.CoordinatorEntity = MockCoordinatorEntity
ha_helpers.entity_platform = MagicMock()

ha_const = MagicMock()
ha_const.CONF_USERNAME = "username"
ha_const.CONF_PASSWORD = "password"

# Set up main homeassistant mock tree to resolve attribute lookup paths correctly
ha_dt_util = MockDtUtil()
ha_util = MagicMock()
ha_util.dt = ha_dt_util

ha_mock = MagicMock()
ha_mock.config_entries = ha_config_entries
ha_mock.helpers = ha_helpers
ha_mock.const = ha_const
ha_mock.util = ha_util

# Set up sensor and tracker submodules
ha_sensor = MagicMock()
ha_sensor.SensorEntity = MockSensorEntity

ha_tracker = MagicMock()
ha_tracker.TrackerEntity = MockTrackerEntity

ha_entity_registry = MagicMock()
ha_helpers.entity_registry = ha_entity_registry

# Register all modules
sys.modules["homeassistant"] = ha_mock
sys.modules["homeassistant.config_entries"] = ha_config_entries
ha_core = MagicMock()
ha_core.callback = lambda func: func
sys.modules["homeassistant.core"] = ha_core
sys.modules["homeassistant.helpers"] = ha_helpers
sys.modules["homeassistant.helpers.aiohttp_client"] = ha_helpers.aiohttp_client
sys.modules["homeassistant.helpers.update_coordinator"] = ha_helpers.update_coordinator
sys.modules["homeassistant.helpers.entity_platform"] = ha_helpers.entity_platform
sys.modules["homeassistant.helpers.entity_registry"] = ha_entity_registry
sys.modules["homeassistant.const"] = ha_const
ha_exceptions = MagicMock()
ha_exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
ha_exceptions.ConfigEntryNotReady = ConfigEntryNotReady
sys.modules["homeassistant.exceptions"] = ha_exceptions

# Register util and util.dt
sys.modules["homeassistant.util"] = ha_util
sys.modules["homeassistant.util.dt"] = ha_dt_util

# Repair issues and the repairs platform
class IssueSeverity:
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"


ha_issue_registry = MagicMock()
ha_issue_registry.IssueSeverity = IssueSeverity
ha_helpers.issue_registry = ha_issue_registry
sys.modules["homeassistant.helpers.issue_registry"] = ha_issue_registry


class FlowType:
    CONFIG_FLOW = "config_flow"
    OPTIONS_FLOW = "options_flow"
    CONFIG_SUBENTRIES_FLOW = "config_subentries_flow"


class MockRepairsFlow:
    hass = None

    def async_show_form(self, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {"type": "form", "step_id": step_id}

    def async_create_entry(self, data, title=""):
        return {"type": "create_entry", "data": data}

    def async_abort(self, reason, next_flow=None, description_placeholders=None):
        return {"type": "abort", "reason": reason, "next_flow": next_flow}


class _Diagnostics:
    """homeassistant.components.diagnostics: async_redact_data, as Home Assistant implements it."""

    REDACTED = "**REDACTED**"

    @classmethod
    def async_redact_data(cls, data, to_redact):
        if isinstance(data, list):
            return [cls.async_redact_data(item, to_redact) for item in data]
        if not isinstance(data, dict):
            return data
        redacted = dict(data)
        for key, value in redacted.items():
            if value is None or (isinstance(value, str) and not value):
                continue
            if key in to_redact:
                redacted[key] = cls.REDACTED
            elif isinstance(value, (dict, list)):
                redacted[key] = cls.async_redact_data(value, to_redact)
        return redacted


ha_repairs = MagicMock()
ha_repairs.RepairsFlow = MockRepairsFlow
ha_repairs.FlowType = FlowType
ha_config_entries.SOURCE_REAUTH = "reauth"

# Register platforms
sys.modules["homeassistant.components"] = MagicMock()
sys.modules["homeassistant.components.repairs"] = ha_repairs
sys.modules["homeassistant.components.diagnostics"] = _Diagnostics
sys.modules["homeassistant.components.sensor"] = ha_sensor
sys.modules["homeassistant.components.device_tracker"] = ha_tracker
sys.modules["homeassistant.components.device_tracker.config_entry"] = ha_tracker
