import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from custom_components.myride.api import (
    MyRideAuthError,
    MyRideAPIError,
    REDIRECT_URI,
)
from custom_components.myride.const import CONF_SIGNIN_SITE
from custom_components.myride.config_flow import MyRideConfigFlow
from tests.fakes import fake_session, token_response

GENERIC_CLIENT = "3c5382gsq7g13djnejo98p2d98"
FCPS_CLIENT = "4kglamo8q0625b9ppl1bi30os6"

def create_flow():
    flow = MyRideConfigFlow()
    flow.hass = MagicMock()
    return flow

def callback_for(flow, code="mock-code"):
    """The URL the browser lands on after signing in with this flow's link."""
    return {"callback_url": f"{REDIRECT_URI}?code={code}&state={flow._state}"}

def mock_api(mock_api_class, districts=None, side_effect=None, refresh_token="mock-refresh-token"):
    api = MagicMock()
    api.async_exchange_code = AsyncMock(return_value=districts, side_effect=side_effect)
    api.refresh_token = refresh_token
    mock_api_class.return_value = api
    return api

@pytest.mark.asyncio
async def test_user_step_asks_for_sign_in_site():
    """The first step asks which My Ride sign-in site the account uses."""
    flow = create_flow()
    result = await flow.async_step_user()

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    assert CONF_SIGNIN_SITE in result["data_schema"].schema

@pytest.mark.asyncio
async def test_user_step_generic_shows_sign_in_form():
    """Choosing the generic site leads to the sign-in form with its sign-in link."""
    flow = create_flow()
    result = await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    assert result["type"] == "form"
    assert result["step_id"] == "sign_in"
    auth_url = result["description_placeholders"]["auth_url"]
    assert auth_url.startswith("https://login.myridek12.tylerapp.com/oauth2/authorize?")
    assert GENERIC_CLIENT in auth_url
    assert f"state={flow._state}" in auth_url
    # The error text names the right callback host.
    assert result["description_placeholders"]["callback_prefix"] == "https://myridek12.tylerapp.com/authentication/login-callback?code="

@pytest.mark.asyncio
async def test_user_step_fcps_shows_fcps_link():
    """Choosing the FCPS site builds the sign-in link from the FCPS app client."""
    flow = create_flow()
    result = await flow.async_step_user({CONF_SIGNIN_SITE: "fcps"})

    assert result["step_id"] == "sign_in"
    auth_url = result["description_placeholders"]["auth_url"]
    assert FCPS_CLIENT in auth_url
    assert GENERIC_CLIENT not in auth_url
    assert result["description_placeholders"]["callback_prefix"] == "https://fcps.myridek12.tylerapp.com/authentication/login-callback?code="

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_success_single_district(mock_api_class):
    """A pasted callback with one district creates the entry with the refresh token and the site."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in(callback_for(flow))

    assert result["type"] == "create_entry"
    assert result["title"] == "My Ride K-12 (district-123)"
    assert result["data"] == {
        "district_id": "district-123",
        "districts": ["district-123"],
        "refresh_token": "mock-refresh-token",
        CONF_SIGNIN_SITE: "generic",
    }
    api.async_exchange_code.assert_awaited_once_with("mock-code", flow._code_verifier)

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_fcps_stored_in_entry(mock_api_class):
    """The chosen FCPS site is stored in the entry so reauth and refresh reuse it."""
    mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "fcps"})

    result = await flow.async_step_sign_in(callback_for(flow))

    assert result["type"] == "create_entry"
    assert result["data"][CONF_SIGNIN_SITE] == "fcps"

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site, client_id, redirect_uri",
    [
        ("generic", GENERIC_CLIENT, "https://myridek12.tylerapp.com/authentication/login-callback"),
        ("fcps", FCPS_CLIENT, "https://fcps.myridek12.tylerapp.com/authentication/login-callback"),
    ],
)
async def test_sign_in_exchanges_code_with_chosen_site(site, client_id, redirect_uri):
    """The pasted code is exchanged at the token endpoint with the chosen site's client."""
    session = fake_session(post_response=token_response())
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: site})

    with patch("custom_components.myride.config_flow.async_get_clientsession", return_value=session):
        result = await flow.async_step_sign_in(callback_for(flow))

    assert result["type"] == "create_entry"
    form = session.post.call_args.kwargs["data"]
    assert form["grant_type"] == "authorization_code"
    assert form["client_id"] == client_id
    assert form["redirect_uri"] == redirect_uri

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
@pytest.mark.parametrize(
    "pasted",
    [
        " mock-code ",  # a bare code
        "https://myridek12.tylerapp.com/authentication/login-callback?code=mock-code",  # no state
    ],
)
async def test_sign_in_step_rejects_code_without_state(mock_api_class, pasted):
    """Only a callback carrying this flow's state is exchanged, so a code from someone else's
    sign-in (login CSRF) can't link Home Assistant to their account."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in({"callback_url": pasted})

    assert result["step_id"] == "sign_in"
    assert result["errors"] == {"base": "invalid_callback"}
    api.async_exchange_code.assert_not_called()

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_step_success_multiple_districts(mock_api_class):
    """A callback linked to multiple districts shows the district select form next."""
    mock_api(mock_api_class, districts=["district-1", "district-2"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in(callback_for(flow))

    assert result["type"] == "form"
    assert result["step_id"] == "select_district"
    assert flow._districts == ["district-1", "district-2"]

    select_result = await flow.async_step_select_district({"district_id": "district-2"})
    assert select_result["type"] == "create_entry"
    assert select_result["title"] == "My Ride K-12 (district-2)"
    assert select_result["data"]["district_id"] == "district-2"
    assert select_result["data"]["districts"] == ["district-1", "district-2"]
    assert select_result["data"]["refresh_token"] == "mock-refresh-token"
    assert select_result["data"][CONF_SIGNIN_SITE] == "generic"

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_step_no_code(mock_api_class):
    """A URL without a code (e.g. the page the website redirects to) is rejected without a request."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in({"callback_url": "https://myridek12.tylerapp.com/get-started"})

    assert result["step_id"] == "sign_in"
    assert result["errors"] == {"base": "invalid_callback"}
    api.async_exchange_code.assert_not_called()

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_step_state_mismatch(mock_api_class):
    """A callback from another sign-in (another state) is rejected without a request."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in({"callback_url": f"{REDIRECT_URI}?code=mock-code&state=other-state"})

    assert result["errors"] == {"base": "state_mismatch"}
    api.async_exchange_code.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, expected",
    [
        (MyRideAuthError("invalid_grant"), "invalid_auth"),
        (MyRideAPIError("Network down"), "cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ],
)
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_step_errors(mock_api_class, error, expected):
    mock_api(mock_api_class, side_effect=error)
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in(callback_for(flow))

    assert result["type"] == "form"
    assert result["step_id"] == "sign_in"
    assert result["errors"] == {"base": expected}

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_sign_in_step_no_districts(mock_api_class):
    mock_api(mock_api_class, districts=[])
    flow = create_flow()
    await flow.async_step_user({CONF_SIGNIN_SITE: "generic"})

    result = await flow.async_step_sign_in(callback_for(flow))

    assert result["errors"] == {"base": "no_districts"}

@pytest.mark.asyncio
async def test_reauth_shows_sign_in_form():
    flow = create_flow()
    result = await flow.async_step_reauth({CONF_SIGNIN_SITE: "generic"})

    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert "auth_url" in result["description_placeholders"]

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_keeps_fcps_site(mock_api_class):
    """Reauth reuses the sign-in site stored on the entry."""
    mock_api(mock_api_class, districts=["district-1"], refresh_token="new-refresh-token")
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    entry_data = {
        "district_id": "district-1",
        "districts": ["district-1"],
        "refresh_token": "expired-refresh-token",
        CONF_SIGNIN_SITE: "fcps",
    }
    flow.reauth_entry.data = entry_data

    await flow.async_step_reauth(entry_data)
    form = await flow.async_step_reauth_confirm()
    # The sign-in link was built from the FCPS client, not the generic one.
    assert FCPS_CLIENT in form["description_placeholders"]["auth_url"]

    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert result["data"][CONF_SIGNIN_SITE] == "fcps"

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_without_site_is_generic(mock_api_class):
    """Entries made before the site choice have no site stored: reauth stores generic."""
    mock_api(mock_api_class, districts=["district-1"], refresh_token="new-refresh-token")
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {
        "district_id": "district-1",
        "districts": ["district-1"],
        "refresh_token": "expired-refresh-token",
    }

    await flow.async_step_reauth(flow.reauth_entry.data)
    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["data"][CONF_SIGNIN_SITE] == "generic"

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_with_unknown_site_stores_generic(mock_api_class):
    """An entry with a site this version doesn't know signs in on the generic site and stores that."""
    mock_api(mock_api_class, districts=["district-1"], refresh_token="new-refresh-token")
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {"district_id": "district-1", CONF_SIGNIN_SITE: "retired-site"}

    form = await flow.async_step_reauth(flow.reauth_entry.data)
    assert GENERIC_CLIENT in form["description_placeholders"]["auth_url"]
    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["data"][CONF_SIGNIN_SITE] == "generic"

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_replaces_password_entry(mock_api_class):
    """Reauth stores the refresh token and drops the old username/password."""
    mock_api(mock_api_class, districts=["district-1", "district-2"], refresh_token="new-refresh-token")
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {
        "username": "old@example.com",
        "password": "old",
        "district_id": "district-2",
        "districts": ["district-1", "district-2"],
    }

    await flow.async_step_reauth(flow.reauth_entry.data)
    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert result["entry"] is flow.reauth_entry
    assert result["data"] == {
        "district_id": "district-2",
        "districts": ["district-1", "district-2"],
        "refresh_token": "new-refresh-token",
        CONF_SIGNIN_SITE: "generic",
    }

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_keeps_automatic_sign_in(mock_api_class):
    """Signing in by hand (the fallback) keeps the automatic sign-in settings, including a stop."""
    mock_api(mock_api_class, districts=["district-1"], refresh_token="new-refresh-token")
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {
        "district_id": "district-1",
        "districts": ["district-1"],
        "refresh_token": "expired-refresh-token",
        CONF_SIGNIN_SITE: "fcps",
        "fcps_username": "parent@example.com",
        "fcps_password": "correct-horse-battery",
        "fcps_device_id": "0123456789abcdef0123456789abcdef01234567",
        "fcps_signin_blocked": "rejected",
    }

    await flow.async_step_reauth(flow.reauth_entry.data)
    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["data"] == {
        "district_id": "district-1",
        "districts": ["district-1"],
        "refresh_token": "new-refresh-token",
        CONF_SIGNIN_SITE: "fcps",
        "fcps_username": "parent@example.com",
        "fcps_password": "correct-horse-battery",
        "fcps_device_id": "0123456789abcdef0123456789abcdef01234567",
        "fcps_signin_blocked": "rejected",
    }

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_error_stays_on_form(mock_api_class):
    mock_api(mock_api_class, side_effect=MyRideAuthError("invalid_grant"))
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {"district_id": "district-1"}

    await flow.async_step_reauth(flow.reauth_entry.data)
    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
