import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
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

from tests.fakes import FakeResponse as MockResponse, fake_session, make_id_token as make_mock_token


def make_session(response):
    return fake_session(post_response=response)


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

GENERIC_CLIENT = "3c5382gsq7g13djnejo98p2d98"
GENERIC_REDIRECT = "https://myridek12.tylerapp.com/authentication/login-callback"
FCPS_CLIENT = "4kglamo8q0625b9ppl1bi30os6"
FCPS_REDIRECT = "https://fcps.myridek12.tylerapp.com/authentication/login-callback"

# (stored site, expected client ID, expected redirect URI). Unset and unknown sites mean generic.
SITE_CASES = [
    (None, GENERIC_CLIENT, GENERIC_REDIRECT),
    ("generic", GENERIC_CLIENT, GENERIC_REDIRECT),
    ("fcps", FCPS_CLIENT, FCPS_REDIRECT),
    ("nonsense", GENERIC_CLIENT, GENERIC_REDIRECT),
]

@pytest.mark.parametrize("site, client_id, redirect_uri", SITE_CASES)
def test_build_authorize_url_and_pkce(site, client_id, redirect_uri):
    verifier, challenge = generate_pkce()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected

    url = build_authorize_url("mock-state", challenge, site)
    # Every site signs in on the same hosted-UI login domain.
    assert url.startswith("https://login.myridek12.tylerapp.com/oauth2/authorize?")
    query = parse_qs(urlparse(url).query)
    assert query["client_id"] == [client_id]
    assert query["redirect_uri"] == [redirect_uri]
    assert query["scope"] == ["openid email phone profile aws.cognito.signin.user.admin"]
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
@pytest.mark.parametrize("site, client_id, redirect_uri", SITE_CASES)
async def test_exchange_code_per_site(site, client_id, redirect_uri):
    """The code is exchanged at the shared token endpoint with the site's client and redirect URI."""
    mock_token = make_mock_token(["district-12345"])
    mock_session = make_session(MockResponse(
        status=200,
        json_data={"access_token": "mock-access-token", "id_token": mock_token, "refresh_token": "mock-refresh-token"}
    ))

    api = MyRideAPI(session=mock_session, site=site)
    await api.async_exchange_code("mock-code", "mock-verifier")

    assert mock_session.post.call_args.args[0] == "https://login.myridek12.tylerapp.com/oauth2/token"
    form = mock_session.post.call_args.kwargs["data"]
    assert form["client_id"] == client_id
    assert form["redirect_uri"] == redirect_uri

@pytest.mark.asyncio
@pytest.mark.parametrize("site, client_id, redirect_uri", SITE_CASES)
async def test_refresh_per_site(site, client_id, redirect_uri):
    """A refresh goes to the shared token endpoint with the client of the site that issued the token."""
    mock_token = make_mock_token(["district-12345"])
    mock_session = make_session(MockResponse(
        status=200,
        json_data={"access_token": "new-access-token", "id_token": mock_token, "expires_in": 3600}
    ))

    api = MyRideAPI(session=mock_session, refresh_token="stored-refresh-token", site=site)
    await api.async_refresh()

    assert mock_session.post.call_args.args[0] == "https://login.myridek12.tylerapp.com/oauth2/token"
    form = mock_session.post.call_args.kwargs["data"]
    assert form["client_id"] == client_id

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

    # Pin the REST host: the API lives on myridek12.tylerapi.com, not the website's tylerapp.com.
    assert mock_session.get.call_args.args[0] == "https://myridek12.tylerapi.com/api/student"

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


@pytest.mark.asyncio
async def test_get_buses_server_error_raises_without_logging_an_error(caplog):
    """/api/bus often answers 500 off-run; the caller handles it, so it mustn't count as an HA error."""
    session = fake_session(get_response=MockResponse(status=500, text_data="Internal Server Error"))
    api = MyRideAPI(session=session, access_token="mock-token", district_id="district-12345")

    with caplog.at_level("DEBUG", logger="custom_components.myride.api"):
        with pytest.raises(MyRideAPIError, match="Internal Server Error"):
            await api.async_get_buses()

    assert [r.levelname for r in caplog.records if r.levelname in ("ERROR", "WARNING")] == []
    assert "Failed to fetch buses. Status: 500" in [r.getMessage() for r in caplog.records]

class _Clock:
    """A settable monotonic clock (seconds)."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _token_response(access_token, expires_in=3600):
    return MockResponse(
        status=200,
        json_data={
            "access_token": access_token,
            "id_token": make_mock_token(["district-12345"]),
            "expires_in": expires_in,
        },
    )


@pytest.mark.asyncio
async def test_access_token_renewed_before_it_expires():
    """Requests renew the access token 5 minutes before its lifetime ends, instead of hitting a 401."""
    clock = _Clock()
    session = fake_session(get_response=MockResponse(status=200, json_data=[]))
    session.post.side_effect = [_token_response("token-1"), _token_response("token-2")]
    api = MyRideAPI(session=session, refresh_token="refresh", district_id="district-12345", clock=clock)
    await api.async_refresh()

    clock.now += 3600 - 301  # 5 min 1 s left: still used as is
    await api.async_get_students()
    assert session.post.call_count == 1
    assert session.get.call_args.kwargs["headers"]["Authorization"] == "Bearer token-1"

    clock.now += 2  # 4 min 59 s left: renewed first
    await api.async_get_buses()
    assert session.post.call_count == 2
    assert session.post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    assert session.get.call_args.kwargs["headers"]["Authorization"] == "Bearer token-2"


@pytest.mark.asyncio
async def test_access_token_without_known_lifetime_is_not_renewed_early():
    """A token whose lifetime wasn't given is used until the API rejects it."""
    session = fake_session(get_response=MockResponse(status=200, json_data=[]))
    api = MyRideAPI(session=session, access_token="mock-token", refresh_token="refresh", district_id="district-12345")

    await api.async_get_students()

    session.post.assert_not_called()


@pytest.mark.asyncio
async def test_get_students_unauthorized_raises_without_logging_an_error(caplog):
    """A 401 means the access token expired; the coordinator renews it and retries, so it isn't an HA error."""
    session = fake_session(get_response=MockResponse(status=401, text_data="Unauthorized"))
    api = MyRideAPI(session=session, access_token="mock-token", district_id="district-12345")

    with caplog.at_level("DEBUG", logger="custom_components.myride.api"):
        with pytest.raises(MyRideAPIError, match="Unauthorized"):
            await api.async_get_students()

    assert [r.levelname for r in caplog.records if r.levelname in ("ERROR", "WARNING")] == []
    assert "Failed to fetch students. Status: 401" in [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_get_students_server_error_still_logged_as_error(caplog):
    """Other failures still show in HA's log."""
    session = fake_session(get_response=MockResponse(status=500, text_data="Internal Server Error"))
    api = MyRideAPI(session=session, access_token="mock-token", district_id="district-12345")

    with pytest.raises(MyRideAPIError):
        await api.async_get_students()

    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.levelname == "ERROR"] == [
        ("ERROR", "Failed to fetch students. Status: 500")
    ]