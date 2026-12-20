import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
import jwt
import aiohttp
from unittest.mock import AsyncMock, MagicMock
from custom_components.myride.api import (
    MyRideAPI,
    MyRideAuthError,
    MyRideAPIError,
    REDIRECT_URI,
    TOKEN_URL,
    build_authorize_url,
    generate_pkce,
    parse_callback,
)

# Helper to generate mock token
def make_mock_token(groups):
    payload = {
        "cognito:groups": groups,
        "exp": 1999999999, # Far future
        "username": "test_user"
    }
    return jwt.encode(payload, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256")

class MockResponse:
    def __init__(self, status, json_data=None, text_data=""):
        self.status = status
        self._json_data = json_data or {}
        self._text_data = text_data

    async def json(self, *args, **kwargs):
        return self._json_data

    async def text(self):
        return self._text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

def make_session(response):
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    mock_session.post.return_value = response
    return mock_session

@pytest.mark.asyncio
async def test_exchange_code_success():
    mock_token = make_mock_token(["district-12345"])
    mock_session = make_session(MockResponse(
        status=200,
        json_data={
            "access_token": "mock-access-token",
            "id_token": mock_token,
            "refresh_token": "mock-refresh-token",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
    ))

    api = MyRideAPI(session=mock_session)
    districts = await api.async_exchange_code("mock-code", "mock-verifier")

    assert districts == ["district-12345"]
    assert api.access_token == "mock-access-token"
    assert api.id_token == mock_token
    assert api.refresh_token == "mock-refresh-token"
    url = mock_session.post.call_args.args[0]
    form = mock_session.post.call_args.kwargs["data"]
    assert url == TOKEN_URL
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "mock-code"
    assert form["code_verifier"] == "mock-verifier"
    assert form["redirect_uri"] == REDIRECT_URI

@pytest.mark.asyncio
async def test_exchange_code_rejected():
    mock_session = make_session(MockResponse(status=400, json_data={"error": "invalid_grant"}))

    api = MyRideAPI(session=mock_session)
    with pytest.raises(MyRideAuthError):
        await api.async_exchange_code("used-code", "mock-verifier")

@pytest.mark.asyncio
async def test_refresh_keeps_refresh_token():
    """A refresh grant returns no new refresh token; the stored one is kept."""
    mock_token = make_mock_token(["district-12345"])
    mock_session = make_session(MockResponse(
        status=200,
        json_data={"access_token": "new-access-token", "id_token": mock_token, "expires_in": 3600}
    ))

    api = MyRideAPI(session=mock_session, refresh_token="stored-refresh-token")
    districts = await api.async_refresh()

    assert districts == ["district-12345"]
    assert api.access_token == "new-access-token"
    assert api.refresh_token == "stored-refresh-token"
    form = mock_session.post.call_args.kwargs["data"]
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == "stored-refresh-token"

@pytest.mark.asyncio
async def test_refresh_rejected():
    mock_session = make_session(MockResponse(status=400, json_data={"error": "invalid_grant"}))

    api = MyRideAPI(session=mock_session, refresh_token="revoked-refresh-token")
    with pytest.raises(MyRideAuthError):
        await api.async_refresh()

@pytest.mark.asyncio
async def test_refresh_without_token():
    mock_session = make_session(None)
    api = MyRideAPI(session=mock_session)
    with pytest.raises(MyRideAuthError):
        await api.async_refresh()
    mock_session.post.assert_not_called()

@pytest.mark.asyncio
async def test_token_server_error():
    mock_session = make_session(MockResponse(status=500, json_data={"error": "server_error"}))

    api = MyRideAPI(session=mock_session, refresh_token="stored-refresh-token")
    with pytest.raises(MyRideAPIError):
        await api.async_refresh()

def test_build_authorize_url_and_pkce():
    verifier, challenge = generate_pkce()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected

    query = parse_qs(urlparse(build_authorize_url("mock-state", challenge)).query)
    assert query["client_id"] == ["3c5382gsq7g13djnejo98p2d98"]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["response_type"] == ["code"]
    assert query["state"] == ["mock-state"]
    assert query["code_challenge"] == [challenge]
    assert query["code_challenge_method"] == ["S256"]

def test_parse_callback():
    url = f"{REDIRECT_URI}?code=mock-code&state=mock-state"
    assert parse_callback(url) == ("mock-code", "mock-state")
    assert parse_callback(f"  {url}\n") == ("mock-code", "mock-state")
    assert parse_callback("mock-code") == ("mock-code", None)
    assert parse_callback("https://myridek12.tylerapp.com/get-started") == (None, None)
    assert parse_callback("") == (None, None)

@pytest.mark.asyncio
async def test_get_students():
    mock_token = make_mock_token(["district-12345"])
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    
    mock_session.get.return_value = MockResponse(
        status=200,
        json_data=[
            {
                "StudentId": 111,
                "FirstName": "Jane",
                "LastName": "Doe",
                "UniqueId": "STU111",
                "RunInfo": [
                    {
                        "RunId": 999,
                        "RunName": "Route 10 AM",
                        "BusNumber": "Bus 42",
                        "AssetUniqueId": "VEHICLE42",
                        "StopsInfo": [
                            {
                                "StopId": 888,
                                "StopDescription": "Corner of 5th and Main",
                                "StopLat": 34.0522,
                                "StopLong": -118.2437,
                                "StopTime": "2026-08-24T07:30:00Z",
                                "StopLat": 34.0522,
                                "StopLong": -118.2437,
                                "StopTime": "2026-08-24T07:30:00Z",
                                "EtaMinutes": 5
                            }
                        ]
                    }
                ]
            }
        ]
    )
    
    api = MyRideAPI(session=mock_session, access_token="mock-token", id_token=mock_token, district_id="district-12345")
    students = await api.async_get_students()
    
    assert len(students) == 1
    student = students[0]
    assert student["StudentId"] == 111
    assert student["FirstName"] == "Jane"
    assert len(student["RunInfo"]) == 1
    
    run = student["RunInfo"][0]
    assert run["RunName"] == "Route 10 AM"
    assert run["ActiveVehicle"] == "VEHICLE42"
    assert len(run["StopsInfo"]) == 1
    mock_session.get.assert_called_once()

@pytest.mark.asyncio
async def test_get_buses():
    mock_token = make_mock_token(["district-12345"])
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    
    mock_session.get.return_value = MockResponse(
        status=200,
        json_data=[
            {
                "AssetId": 777,
                "AssetUniqueId": "VEHICLE42",
                "Latitude": 34.0530,
                "Longitude": -118.2440,
                "Heading": 180,
                "Speed": 25,
                "VisibleRunName": "Route 10 AM",
                "LogTime": "2026-08-24T07:32:00Z"
            }
        ]
    )
    
    api = MyRideAPI(session=mock_session, access_token="mock-token", id_token=mock_token, district_id="district-12345")
    buses = await api.async_get_buses()
    
    assert len(buses) == 1
    bus = buses[0]
    assert bus["AssetUniqueId"] == "VEHICLE42"
    assert bus["Latitude"] == 34.0530
    assert bus["Longitude"] == -118.2440
    assert bus["Heading"] == 180
    assert bus["Speed"] == 25
    mock_session.get.assert_called_once()
