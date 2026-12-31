"""The "Automatic sign-in" options of an FCPS entry: set it up with the FCPS user name, password and
one authenticator code, change it, or turn it off."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.myride.config_flow import MyRideConfigFlow, MyRideOptionsFlow
from tests.fakes import (
    FCPS_AUTHENTICATE,
    FCPS_SERVERINFO,
    FCPS_SUCCESS,
    FakeResponse,
    ScriptedSession,
    fcps_code_step,
    fcps_credentials_step,
    fcps_device_step,
    fcps_remember_step,
    fcps_routes,
    fcps_serverinfo,
    journey,
)

USER = "parent@example.com"
PASSWORD = "correct-horse-battery"
DEVICE_ID = "0123456789abcdef0123456789abcdef01234567"
BASE_DATA = {"district_id": "district-1", "districts": ["district-1"], "refresh_token": "refresh-old", "signin_site": "fcps"}
AUTO_DATA = {**BASE_DATA, "fcps_username": USER, "fcps_password": PASSWORD, "fcps_device_id": DEVICE_ID}


def _flow(data):
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = dict(data)
    entry.options = {}
    flow = MyRideOptionsFlow()
    flow.hass = MagicMock()
    flow.config_entry = entry
    return flow, entry


def _exchange_api(mock_api_class, districts=("district-1",)):
    api = MagicMock()
    api.refresh_token = None

    async def exchange(code, verifier):
        api.refresh_token = "refresh-new"
        return list(districts)

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    mock_api_class.return_value = api
    return api


def _patched(session):
    """Patch the flow's HTTP session, device ID and issue registry."""
    return (
        patch("custom_components.myride.config_flow.async_create_clientsession", return_value=session),
        patch("custom_components.myride.config_flow.new_device_id", return_value=DEVICE_ID),
        patch("custom_components.myride.config_flow.ir"),
    )


def test_config_flow_offers_the_options():
    assert isinstance(MyRideConfigFlow.async_get_options_flow(MagicMock()), MyRideOptionsFlow)


@pytest.mark.parametrize(
    "data, supported",
    [
        (BASE_DATA, True),
        ({**BASE_DATA, "signin_site": "generic"}, False),
        ({"district_id": "district-1", "refresh_token": "refresh-old"}, False),  # before the site choice
    ],
)
def test_only_fcps_entries_show_configure(data, supported):
    entry = MagicMock()
    entry.data = data

    assert MyRideConfigFlow.async_supports_options_flow(entry) is supported


@pytest.mark.asyncio
async def test_only_fcps_entries_have_automatic_sign_in():
    flow, _ = _flow({**BASE_DATA, "signin_site": "generic"})

    assert await flow.async_step_init() == {"type": "abort", "reason": "fcps_only"}


@pytest.mark.asyncio
async def test_not_set_up_asks_for_the_fcps_sign_in():
    flow, _ = _flow(BASE_DATA)

    result = await flow.async_step_init()

    assert result["type"] == "form"
    assert result["step_id"] == "credentials"
    assert list(result["data_schema"].schema) == ["username", "password"]


@pytest.mark.asyncio
async def test_set_up_offers_change_or_turn_off():
    flow, _ = _flow(AUTO_DATA)

    assert await flow.async_step_init() == {"type": "menu", "step_id": "init", "menu_options": ["credentials", "disable"]}


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_illegal_cookie_name_from_fcps_shows_a_form_error(mock_api_class):
    _exchange_api(mock_api_class)
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    routes[("GET", FCPS_SERVERINFO)] = [fcps_serverinfo({"cookieName": "bad name"})]
    session = ScriptedSession(routes)
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        result = await flow.async_step_credentials({"username": USER, "password": PASSWORD})

    assert result["type"] == "form"
    assert result["step_id"] == "credentials"
    assert result["errors"] == {"base": "unexpected_step"}
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert session.detached


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_setup_with_a_code_saves_the_sign_in(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_remember_step(), FCPS_SUCCESS)
    )
    flow, entry = _flow({**BASE_DATA, "fcps_signin_blocked": "rejected"})
    create, device, ir = _patched(session)

    with create, device, ir as mock_ir:
        asked = await flow.async_step_credentials({"username": f" {USER} ", "password": PASSWORD})
        assert asked["type"] == "form"
        assert asked["step_id"] == "code"
        assert list(asked["data_schema"].schema) == ["code"]
        flow.hass.config_entries.async_update_entry.assert_not_called()

        result = await flow.async_step_code({"code": " 246810 "})

    assert result == {"type": "create_entry", "title": "", "data": {}}
    flow.hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        data={
            "district_id": "district-1",
            "districts": ["district-1"],
            "refresh_token": "refresh-new",
            "signin_site": "fcps",
            "fcps_username": USER,
            "fcps_password": PASSWORD,
            "fcps_device_id": DEVICE_ID,
        },
    )
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry-1")
    mock_ir.async_delete_issue.assert_called_once_with(flow.hass, "myride", "auto_signin_entry-1")
    code_body = session.posted_json(FCPS_AUTHENTICATE)[3]
    assert code_body["callbacks"][0]["input"][0]["value"] == "246810"
    assert session.detached


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_setup_without_a_code_saves_at_once(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    flow, entry = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        result = await flow.async_step_credentials({"username": USER, "password": PASSWORD})

    assert result["type"] == "create_entry"
    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["refresh_token"] == "refresh-new"
    assert saved["fcps_device_id"] == DEVICE_ID


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_rejected_password_shows_the_form_again(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(
        {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [FakeResponse(status=401, json_data={"code": 401})]}
    )
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        result = await flow.async_step_credentials({"username": USER, "password": "wrong"})

    assert result["step_id"] == "credentials"
    assert result["errors"] == {"base": "invalid_auth"}
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert session.detached


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_wrong_code_asks_again(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_code_step("auth-5"))
    )
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        await flow.async_step_credentials({"username": USER, "password": PASSWORD})
        result = await flow.async_step_code({"code": "000000"})

    assert result["step_id"] == "code"
    assert result["errors"] == {"base": "invalid_code"}


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_code_that_ends_the_sign_in_starts_over(mock_api_class):
    _exchange_api(mock_api_class)
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step())
    routes[("POST", FCPS_AUTHENTICATE)].append(FakeResponse(status=401, json_data={"code": 401}))
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(ScriptedSession(routes))

    with create, device, ir:
        await flow.async_step_credentials({"username": USER, "password": PASSWORD})
        result = await flow.async_step_code({"code": "000000"})

    assert result["step_id"] == "credentials"
    assert result["errors"] == {"base": "code_expired"}


@pytest.mark.asyncio
async def test_code_without_a_sign_in_in_progress_starts_over():
    # E.g. the flow lost its sign-in (a restart): the code can't go anywhere, so ask to sign in again.
    flow, _ = _flow(BASE_DATA)

    result = await flow.async_step_code({"code": "246810"})

    assert result["type"] == "form"
    assert result["step_id"] == "credentials"
    assert result["errors"] == {"base": "code_expired"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_code_form_shown_again_while_a_sign_in_is_in_progress(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step()))
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        await flow.async_step_credentials({"username": USER, "password": PASSWORD})
        result = await flow.async_step_code()

    assert (result["type"], result["step_id"], result["errors"]) == ("form", "code", {})
    assert not session.detached


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "routes, error",
    [
        (
            {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step(), {"authId": "a", "callbacks": [{"type": "KbaCreateCallback"}]})},
            "unexpected_step",
        ),
        (
            fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, callback_state="other"),
            "not_accepted",
        ),
    ],
)
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_other_failures_show_an_error(mock_api_class, routes, error):
    _exchange_api(mock_api_class)
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(ScriptedSession(routes))

    with create, device, ir:
        result = await flow.async_step_credentials({"username": USER, "password": PASSWORD})

    assert result["errors"] == {"base": error}


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_account_for_another_district_is_not_saved(mock_api_class):
    _exchange_api(mock_api_class, districts=("district-2",))
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)))

    with create, device, ir:
        result = await flow.async_step_credentials({"username": USER, "password": PASSWORD})

    assert result["errors"] == {"base": "wrong_account"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, ""])
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_without_a_refresh_token_is_not_saved(mock_api_class, token):
    api = _exchange_api(mock_api_class)

    async def exchange(code, verifier):
        api.refresh_token = token
        return ["district-1"]

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    flow, entry = _flow(AUTO_DATA)
    create, device, ir = _patched(session)

    with create, device, ir as mock_ir:
        result = await flow.async_step_credentials({"username": USER, "password": "new-password"})

    assert (result["type"], result["step_id"], result["errors"]) == ("form", "credentials", {"base": "not_accepted"})
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.hass.config_entries.async_schedule_reload.assert_not_called()
    mock_ir.async_delete_issue.assert_not_called()
    assert entry.data == AUTO_DATA
    assert session.detached


OTHER_DEVICE_ID = "fedcba9876543210fedcba9876543210fedcba98"


def _profile_ids(session):
    """The device identifiers a session sent in its device-profile steps."""
    ids = []
    for body in session.posted_json(FCPS_AUTHENTICATE):
        for callback in (body or {}).get("callbacks", []):
            if callback["type"] == "DeviceProfileCallback":
                ids.append(json.loads(callback["input"][0]["value"])["identifier"])
    return ids


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_retry_after_a_wrong_password_keeps_the_device_id(mock_api_class):
    _exchange_api(mock_api_class)
    rejected = ScriptedSession(
        {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step(), fcps_device_step()) + [FakeResponse(status=401, json_data={"code": 401})]}
    )
    accepted = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    flow, _ = _flow(BASE_DATA)

    with patch("custom_components.myride.config_flow.async_create_clientsession", side_effect=[rejected, accepted]), patch(
        "custom_components.myride.config_flow.new_device_id", side_effect=[DEVICE_ID, OTHER_DEVICE_ID]
    ), patch("custom_components.myride.config_flow.ir"):
        first = await flow.async_step_credentials({"username": USER, "password": "wrong"})
        assert first["errors"] == {"base": "invalid_auth"}
        result = await flow.async_step_credentials({"username": USER, "password": PASSWORD})

    assert result["type"] == "create_entry"
    assert _profile_ids(rejected) == [DEVICE_ID]
    assert _profile_ids(accepted) == [DEVICE_ID]
    assert flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["fcps_device_id"] == DEVICE_ID


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_changing_the_sign_in_keeps_the_stored_device_id(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    flow, _ = _flow(AUTO_DATA)

    with patch("custom_components.myride.config_flow.async_create_clientsession", return_value=session), patch(
        "custom_components.myride.config_flow.new_device_id", return_value=OTHER_DEVICE_ID
    ), patch("custom_components.myride.config_flow.ir"):
        result = await flow.async_step_credentials({"username": USER, "password": "new-password"})

    assert result["type"] == "create_entry"
    assert _profile_ids(session) == [DEVICE_ID]
    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert (saved["fcps_password"], saved["fcps_device_id"]) == ("new-password", DEVICE_ID)


@pytest.mark.asyncio
async def test_turning_off_removes_the_stored_credentials():
    flow, entry = _flow({**AUTO_DATA, "fcps_signin_blocked": "code_required"})

    with patch("custom_components.myride.config_flow.ir") as mock_ir:
        result = await flow.async_step_disable()

    assert result == {"type": "create_entry", "title": "", "data": {}}
    flow.hass.config_entries.async_update_entry.assert_called_once_with(entry, data=BASE_DATA)
    mock_ir.async_delete_issue.assert_called_once_with(flow.hass, "myride", "auto_signin_entry-1")


@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_leaving_at_the_code_step_releases_the_session(mock_api_class):
    _exchange_api(mock_api_class)
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step()))
    flow, _ = _flow(BASE_DATA)
    create, device, ir = _patched(session)

    with create, device, ir:
        await flow.async_step_credentials({"username": USER, "password": PASSWORD})
    assert not session.detached
    flow.async_remove()

    assert session.detached
