import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from custom_components.myride.api import MyRideAuthError, MyRideAPIError, REDIRECT_URI
from custom_components.myride.config_flow import MyRideConfigFlow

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
async def test_user_step_init():
    """Test user step shows the sign-in link and callback field."""
    flow = create_flow()
    result = await flow.async_step_user()

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    auth_url = result["description_placeholders"]["auth_url"]
    assert auth_url.startswith("https://login.myridek12.tylerapp.com/oauth2/authorize?")
    assert f"state={flow._state}" in auth_url

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_success_single_district(mock_api_class):
    """Test a pasted callback with one district creates the entry with the refresh token."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()

    result = await flow.async_step_user(callback_for(flow))

    assert result["type"] == "create_entry"
    assert result["title"] == "My Ride K-12 (district-123)"
    assert result["data"] == {
        "district_id": "district-123",
        "districts": ["district-123"],
        "refresh_token": "mock-refresh-token",
    }
    api.async_exchange_code.assert_awaited_once_with("mock-code", flow._code_verifier)

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_accepts_bare_code(mock_api_class):
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()

    result = await flow.async_step_user({"callback_url": " mock-code "})

    assert result["type"] == "create_entry"
    api.async_exchange_code.assert_awaited_once_with("mock-code", flow._code_verifier)

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_success_multiple_districts(mock_api_class):
    """Test user step with multiple districts shows district select form next."""
    mock_api(mock_api_class, districts=["district-1", "district-2"])
    flow = create_flow()

    result = await flow.async_step_user(callback_for(flow))

    assert result["type"] == "form"
    assert result["step_id"] == "select_district"
    assert flow._districts == ["district-1", "district-2"]

    select_result = await flow.async_step_select_district({"district_id": "district-2"})
    assert select_result["type"] == "create_entry"
    assert select_result["title"] == "My Ride K-12 (district-2)"
    assert select_result["data"]["district_id"] == "district-2"
    assert select_result["data"]["districts"] == ["district-1", "district-2"]
    assert select_result["data"]["refresh_token"] == "mock-refresh-token"

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_no_code(mock_api_class):
    """A URL without a code (e.g. the page the website redirects to) is rejected without a request."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()

    result = await flow.async_step_user({"callback_url": "https://myridek12.tylerapp.com/get-started"})

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_callback"}
    api.async_exchange_code.assert_not_called()

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_state_mismatch(mock_api_class):
    """A callback from another sign-in (another state) is rejected without a request."""
    api = mock_api(mock_api_class, districts=["district-123"])
    flow = create_flow()

    result = await flow.async_step_user({"callback_url": f"{REDIRECT_URI}?code=mock-code&state=other-state"})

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
async def test_user_step_errors(mock_api_class, error, expected):
    mock_api(mock_api_class, side_effect=error)
    flow = create_flow()

    result = await flow.async_step_user(callback_for(flow))

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": expected}

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_user_step_no_districts(mock_api_class):
    mock_api(mock_api_class, districts=[])
    flow = create_flow()

    result = await flow.async_step_user(callback_for(flow))

    assert result["errors"] == {"base": "no_districts"}

@pytest.mark.asyncio
async def test_reauth_shows_sign_in_form():
    flow = create_flow()
    result = await flow.async_step_reauth({"username": "old@example.com", "password": "old"})

    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert "auth_url" in result["description_placeholders"]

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

    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert result["entry"] is flow.reauth_entry
    assert result["data"] == {
        "district_id": "district-2",
        "districts": ["district-1", "district-2"],
        "refresh_token": "new-refresh-token",
    }

@pytest.mark.asyncio
@patch("custom_components.myride.config_flow.MyRideAPI")
async def test_reauth_error_stays_on_form(mock_api_class):
    mock_api(mock_api_class, side_effect=MyRideAuthError("invalid_grant"))
    flow = create_flow()
    flow.reauth_entry = MagicMock()
    flow.reauth_entry.data = {"district_id": "district-1"}

    result = await flow.async_step_reauth_confirm(callback_for(flow))

    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
