"""The FCPS sign-in journey (ForgeRock): user name + password, device profile, an authenticator
code on a new device, then My Ride's hosted-UI redirects to a code exchanged with PKCE."""
import base64
import hashlib
import json
import logging
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from yarl import URL

from custom_components.myride.api import MyRideAuthError
from custom_components.myride.fcps_sso import FcpsSignIn, Outcome, device_profile, new_device_id
from tests.fakes import (
    FCPS_AM_AUTHORIZE,
    FCPS_AUTHENTICATE,
    FCPS_COOKIE_NAME,
    FCPS_LOGOUT,
    FCPS_SERVERINFO,
    FCPS_SUCCESS,
    MYRIDE_AUTHORIZE,
    FakeResponse,
    ScriptedSession,
    fcps_code_step,
    fcps_credentials_step,
    fcps_device_step,
    fcps_remember_step,
    fcps_routes,
    fcps_serverinfo,
    journey,
    redirect,
)

USER = "parent@example.com"
PASSWORD = "correct-horse-battery"
CODE = "246810"
DEVICE_ID = "0123456789abcdef0123456789abcdef01234567"

EXPECTED_PROFILE = {
    "identifier": DEVICE_ID,
    "metadata": {
        "hardware": {
            "cpuClass": None,
            "deviceMemory": None,
            "hardwareConcurrency": 4,
            "maxTouchPoints": 0,
            "oscpu": None,
            "display": {"width": 1920, "height": 1080, "pixelDepth": 24, "angle": 0},
        },
        "browser": {
            "userAgent": "Mozilla/5.0 (X11; Linux x86_64) HomeAssistant-MyRide",
            "appName": "Netscape",
            "appCodeName": "Mozilla",
            "appVersion": "5.0",
            "appMinorVersion": None,
            "buildID": None,
            "product": "Gecko",
            "productSub": "20030107",
            "vendor": "",
            "vendorSub": "",
            "browserLanguage": None,
            "plugins": "",
        },
        "platform": {
            "deviceName": "Home Assistant",
            "language": "en-US",
            "platform": "Linux x86_64",
            "userLanguage": None,
            "systemLanguage": None,
            "fonts": "",
            "timezone": 300,
        },
    },
}


def _api():
    api = MagicMock()
    api.refresh_token = None

    async def exchange(code, verifier):
        api.refresh_token = "refresh-new"
        return ["district-1"]

    api.async_exchange_code = AsyncMock(side_effect=exchange)
    return api


def _client(session):
    # Like Home Assistant's setup: the client keeps its cookies in the session's own jar.
    return FcpsSignIn(session, session.cookie_jar)


def _inputs(body):
    """Each callback's type and input values, as POSTed."""
    return [(cb["type"], [i["value"] for i in cb.get("input", [])]) for cb in body["callbacks"]]


def test_device_profile_is_stable_and_names_home_assistant():
    assert device_profile(DEVICE_ID) == EXPECTED_PROFILE


def test_new_device_ids_are_random_hex():
    first, second = new_device_id(), new_device_id()
    assert len(first) == 40 and int(first, 16) >= 0
    assert first != second


@pytest.mark.asyncio
async def test_new_device_asks_for_a_code_then_signs_in_and_remembers_the_device():
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_remember_step(), FCPS_SUCCESS)
    )
    jar = session.cookie_jar
    client = FcpsSignIn(session, jar)
    api = _api()

    started = await client.async_start(USER, PASSWORD, DEVICE_ID, api)

    assert started.outcome is Outcome.CODE_REQUIRED
    assert started.pending is not None
    posted = session.posted_json(FCPS_AUTHENTICATE)
    assert posted[0] == {}
    assert _inputs(posted[1]) == [("TextOutputCallback", []), ("NameCallback", [USER]), ("PasswordCallback", [PASSWORD])]
    assert _inputs(posted[2])[0][0] == "DeviceProfileCallback"
    assert json.loads(_inputs(posted[2])[0][1][0]) == EXPECTED_PROFILE
    assert len(posted) == 3  # stopped at the code step

    finished = await client.async_submit_code(started.pending, CODE, api)

    assert finished.outcome is Outcome.SIGNED_IN
    assert finished.districts == ["district-1"]
    assert finished.refresh_token == "refresh-new"
    posted = session.posted_json(FCPS_AUTHENTICATE)
    assert _inputs(posted[3]) == [("NameCallback", [CODE]), ("ConfirmationCallback", [0])]
    assert _inputs(posted[4]) == [("ChoiceCallback", [1])]  # "Yes, I trust this device"

    # The FCPS session cookie went with the redirects; the code from the callback was exchanged with PKCE.
    assert jar.filter_cookies(URL("https://aic.fcps.edu/am/oauth2/authorize"))[FCPS_COOKIE_NAME].value == "sso-token-1"
    authorize_url = next(u for m, u, kw in session.requests if u.startswith(MYRIDE_AUTHORIZE))
    query = parse_qs(urlparse(authorize_url).query)
    assert query["client_id"] == ["4kglamo8q0625b9ppl1bi30os6"]
    assert query["redirect_uri"] == ["https://fcps.myridek12.tylerapp.com/authentication/login-callback"]
    code, verifier = api.async_exchange_code.await_args.args
    assert code == "code-123"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert query["code_challenge"] == [challenge]
    # No request follows a redirect on its own (aiohttp's default would): not the journey, server
    # info or the logout, which carry credentials or the session, nor the redirect hops.
    for method, url, kwargs in session.requests:
        assert kwargs.get("allow_redirects") is False, (method, url)

    # The FCPS session is logged out afterwards.
    method, url, kwargs = session.requests[-1]
    assert (method, url) == ("POST", f"{FCPS_LOGOUT}?_action=logout")
    assert kwargs["headers"][FCPS_COOKIE_NAME] == "sso-token-1"


@pytest.mark.asyncio
async def test_first_setup_signs_in_against_fcps_api_versions():
    """Regression: server info answers 404 to the journey's API version (resource=2.1), so the
    first real setup stopped after the "trust this device" answer. The fake answers like FCPS."""
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_remember_step(), FCPS_SUCCESS)
    )
    jar = session.cookie_jar
    client = FcpsSignIn(session, jar)
    api = _api()

    started = await client.async_start(USER, PASSWORD, DEVICE_ID, api)
    finished = await client.async_submit_code(started.pending, CODE, api)

    assert started.outcome is Outcome.CODE_REQUIRED
    assert (finished.outcome, finished.detail, finished.districts) == (Outcome.SIGNED_IN, "", ["district-1"])
    assert [(m, u.split("?")[0]) for m, u, kw in session.requests][:7] == [
        ("POST", FCPS_AUTHENTICATE),  # start
        ("POST", FCPS_AUTHENTICATE),  # user name + password
        ("POST", FCPS_AUTHENTICATE),  # device profile
        ("POST", FCPS_AUTHENTICATE),  # code
        ("POST", FCPS_AUTHENTICATE),  # trust this device
        ("GET", FCPS_SERVERINFO),
        ("GET", MYRIDE_AUTHORIZE),
    ]
    versions = [(u.split("?")[0], kw["headers"].get("Accept-API-Version")) for m, u, kw in session.requests]
    assert versions[4:6] == [
        (FCPS_AUTHENTICATE, "resource=2.1, protocol=1.0"),
        (FCPS_SERVERINFO, "resource=1.1, protocol=1.0"),
    ]
    assert jar.filter_cookies(URL("https://aic.fcps.edu/am/oauth2/authorize"))["0a1b2c3d4e5f607"].value == "sso-token-1"
    assert api.async_exchange_code.await_args.args[0] == "code-123"


@pytest.mark.parametrize(
    "version, status",
    [("resource=1.1, protocol=1.0", 200), ("resource=2.1, protocol=1.0", 404), (None, 404)],
)
def test_fake_server_info_answers_only_its_api_version(version, status):
    headers = {"Accept-API-Version": version} if version else {}

    response = fcps_serverinfo()(FCPS_SERVERINFO, {"headers": headers})

    assert response.status == status
    assert ("cookieName" in response._json_data) is (status == 200)


@pytest.mark.asyncio
async def test_remembered_device_signs_in_without_a_code():
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert result.outcome is Outcome.SIGNED_IN
    assert result.refresh_token == "refresh-new"
    assert len(session.posted_json(FCPS_AUTHENTICATE)) == 3
    api.async_exchange_code.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejected_password_stops_at_once():
    session = ScriptedSession(
        {
            ("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step())
            + [FakeResponse(status=401, json_data={"code": 401, "reason": "Unauthorized", "message": "Login failure"})],
        }
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert result.outcome is Outcome.REJECTED
    assert len(session.requests) == 2
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step, expected_detail",
    [
        ({"authId": "a", "callbacks": [{"type": "KbaCreateCallback", "output": [], "input": []}]}, "KbaCreateCallback"),
        (
            {"authId": "a", "callbacks": [{"type": "NameCallback", "output": [{"name": "prompt", "value": "Favorite color"}], "input": [{"name": "IDToken1", "value": ""}]}]},
            "NameCallback",
        ),
        (
            {"authId": "a", "callbacks": [{"type": "ChoiceCallback", "output": [{"name": "prompt", "value": "Do you want to be remembered on this device?"}, {"name": "choices", "value": ["Maybe", "Never"]}], "input": [{"name": "IDToken1", "value": 0}]}]},
            "ChoiceCallback",
        ),
        ({"authId": "a"}, "no callbacks"),
    ],
)
async def test_unknown_step_stops_without_guessing(step, expected_detail):
    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step(), step)})

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.UNEXPECTED_STEP
    assert result.detail == expected_detail
    assert len(session.requests) == 2


def _name_step(**callback):
    """A user-name step whose callback has the given fields replaced."""
    base = {"type": "NameCallback", "output": [{"name": "prompt", "value": "User Name"}], "input": [{"name": "IDToken1", "value": ""}]}
    return {"authId": "a", "callbacks": [{**base, **callback}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, expected_detail",
    [
        (["not", "a", "dict"], "malformed response"),
        ("text", "malformed response"),
        ({"authId": "a", "callbacks": ["NameCallback"]}, "malformed callback"),
        ({"authId": "a", "callbacks": [{"output": [], "input": []}]}, "malformed callback"),  # no type
        (_name_step(input={"name": "IDToken1", "value": ""}), "malformed callback"),
        (_name_step(input=["x"]), "malformed callback"),
        (_name_step(output="User Name"), "malformed callback"),
        (_name_step(output={"prompt": "User Name"}), "malformed callback"),
        (_name_step(output=["prompt"]), "malformed callback"),
        (_name_step(input=[{"name": "IDToken1"}]), "malformed callback"),  # input without a value
        (_name_step(output=[{"name": "prompt"}]), "malformed callback"),  # output without a value
    ],
)
async def test_malformed_step_stops_cleanly(body, expected_detail):
    session = ScriptedSession(
        {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [FakeResponse(status=200, json_data=body)]}
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, expected_detail)
    assert len(session.requests) == 2
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_code_step_stops_cleanly():
    code_step = fcps_code_step()
    code_step["callbacks"][1]["input"] = [0]  # the Submit choice's input isn't an object
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), code_step))

    started = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    # Stopped before asking for a code, so the user isn't asked for one that can't be sent.
    assert (started.outcome, started.detail, started.pending) == (Outcome.UNEXPECTED_STEP, "malformed callback", None)
    assert len(session.posted_json(FCPS_AUTHENTICATE)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cookie_name",
    [
        "bad name",
        "a=b",
        "x\ny",
        "a:b",
        "[x]",
        "café",
        # Legal tokens, but outside letters, digits, "_" and "-".
        "a.b",
        "a!b",
        "a|b",
        # Headers the requests already send.
        "Content-Type",
        "content-type",
        "Accept-API-Version",
        "User-Agent",
        "USER-AGENT",
        "Cookie",
        "Host",
    ],
)
async def test_illegal_cookie_name_stops_cleanly(cookie_name):
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    routes[("GET", FCPS_SERVERINFO)] = [fcps_serverinfo({"cookieName": cookie_name})]
    session = ScriptedSession(routes)
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, "server info with an illegal cookie name")
    api.async_exchange_code.assert_not_awaited()
    # Nothing goes out with the illegal name: no redirects and no logout header built from it.
    assert [(m, u.split("?")[0]) for m, u, kw in session.requests][-1] == ("GET", FCPS_SERVERINFO)


@pytest.mark.asyncio
# FCPS's real name is 15 lowercase hex characters, like the last one.
@pytest.mark.parametrize("cookie_name", ["iPlanetDirectoryPro", "abc123-xyz_1", "fedcba987654321"])
async def test_ordinary_cookie_name_signs_in_and_logs_out(cookie_name):
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, cookie_name=cookie_name)
    )
    jar = session.cookie_jar

    result = await FcpsSignIn(session, jar).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN
    assert jar.filter_cookies(URL("https://aic.fcps.edu/am/oauth2/authorize"))[cookie_name].value == "sso-token-1"
    method, url, kwargs = session.requests[-1]
    assert (method, url) == ("POST", f"{FCPS_LOGOUT}?_action=logout")
    # The client's headers, plus the session cookie the jar sends with every FCPS request.
    assert kwargs["headers"] == {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) HomeAssistant-MyRide",
        "Accept-API-Version": "resource=3.1, protocol=1.0",
        "Content-Type": "application/json",
        cookie_name: "sso-token-1",
        "Cookie": f"{cookie_name}=sso-token-1",
    }


def _am_error(status):
    """FCPS's error body, which has no journey step and no cookie name."""
    return FakeResponse(status=status, json_data={"code": status, "reason": "Error", "message": "Error"})


# One rule for every AM endpoint: 5xx, 429 and 408 are worth trying again later; any other status
# but 200 (and 401 on the journey) means this client is out of step with FCPS and stops.
AM_ERROR_STATUSES = [
    (401, Outcome.UNEXPECTED_STEP),
    (400, Outcome.UNEXPECTED_STEP),
    (403, Outcome.UNEXPECTED_STEP),
    (404, Outcome.UNEXPECTED_STEP),
    (408, Outcome.CANNOT_CONNECT),
    (429, Outcome.CANNOT_CONNECT),
    (500, Outcome.CANNOT_CONNECT),
    (503, Outcome.CANNOT_CONNECT),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, outcome, detail",
    [
        (401, Outcome.REJECTED, "401"),
        (400, Outcome.UNEXPECTED_STEP, "authenticate status 400"),
        (404, Outcome.UNEXPECTED_STEP, "authenticate status 404"),
        (408, Outcome.CANNOT_CONNECT, "authenticate status 408"),
        (429, Outcome.CANNOT_CONNECT, "authenticate status 429"),
        (500, Outcome.CANNOT_CONNECT, "authenticate status 500"),
        (503, Outcome.CANNOT_CONNECT, "authenticate status 503"),
    ],
)
async def test_journey_error_status_follows_the_am_status_rule(status, outcome, detail):
    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [_am_error(status)]})
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert (result.outcome, result.detail) == (outcome, detail)
    assert len(session.requests) == 2
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_journey_error_body_that_is_not_json_still_follows_the_status_rule():
    class HtmlError(FakeResponse):
        async def json(self, *args, **kwargs):
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): [HtmlError(status=404)]})

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, "authenticate status 404")


@pytest.mark.asyncio
async def test_journey_answers_200_and_goes_on():
    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step(), fcps_device_step(), fcps_code_step())})

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.CODE_REQUIRED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, outcome, detail",
    [
        (401, Outcome.CODE_REJECTED, "401"),
        (404, Outcome.UNEXPECTED_STEP, "authenticate status 404"),
        (408, Outcome.CANNOT_CONNECT, "authenticate status 408"),
        (429, Outcome.CANNOT_CONNECT, "authenticate status 429"),
        (500, Outcome.CANNOT_CONNECT, "authenticate status 500"),
        (503, Outcome.CANNOT_CONNECT, "authenticate status 503"),
    ],
)
async def test_code_step_error_status_follows_the_am_status_rule(status, outcome, detail):
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step())
    routes[("POST", FCPS_AUTHENTICATE)].append(_am_error(status))
    session = ScriptedSession(routes)
    client = _client(session)
    started = await client.async_start(USER, PASSWORD, DEVICE_ID, _api())

    result = await client.async_submit_code(started.pending, CODE, _api())

    assert (result.outcome, result.detail) == (outcome, detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, outcome", AM_ERROR_STATUSES)
async def test_server_info_error_status_stops_cleanly(status, outcome):
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    # FCPS's error body, which has no cookie name.
    routes[("GET", FCPS_SERVERINFO)] = [
        FakeResponse(status=status, json_data={"code": status, "reason": "Error", "message": "Error"})
    ]
    session = ScriptedSession(routes)
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert (result.outcome, result.detail) == (outcome, f"server info status {status}")
    api.async_exchange_code.assert_not_awaited()
    # No redirects follow, and with no cookie name there's no logout to send.
    assert [(m, u.split("?")[0]) for m, u, kw in session.requests][-1] == ("GET", FCPS_SERVERINFO)


EVIL = "https://evil.example/collect"


def _am_redirect(status):
    """A redirect off the allow-list, as an AM endpoint (or something in front of it) might send."""
    return FakeResponse(status=status, headers={"Location": EVIL})


def _evil_routes():
    """Answers at the redirect target, so a client that follows it gets somewhere."""
    page = FakeResponse(status=200, json_data={}, text_data="<html></html>")
    return {("POST", EVIL): [page], ("GET", EVIL): [page]}


def _went_to_evil(session):
    return [(m, u) for m, u, kw in session.requests if urlparse(u).netloc == "evil.example"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_journey_redirect_is_not_followed(status):
    """The journey POST carries the user name and password: a 307 or 308 would send them again to
    the Location host. A redirect stops automatic sign-in like any other unexpected status."""
    session = ScriptedSession(
        {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [_am_redirect(status)], **_evil_routes()}
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert _went_to_evil(session) == []
    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, f"authenticate status {status}")
    assert all(kw.get("allow_redirects") is False for m, u, kw in session.requests)
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_code_step_redirect_is_not_followed(status):
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step())
    routes[("POST", FCPS_AUTHENTICATE)].append(_am_redirect(status))
    session = ScriptedSession({**routes, **_evil_routes()})
    client = _client(session)
    started = await client.async_start(USER, PASSWORD, DEVICE_ID, _api())

    result = await client.async_submit_code(started.pending, CODE, _api())

    assert _went_to_evil(session) == []
    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, f"authenticate status {status}")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_server_info_redirect_is_not_followed(status):
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    routes[("GET", FCPS_SERVERINFO)] = [_am_redirect(status)]
    session = ScriptedSession({**routes, **_evil_routes()})
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert _went_to_evil(session) == []
    assert (result.outcome, result.detail) == (Outcome.UNEXPECTED_STEP, f"server info status {status}")
    assert all(kw.get("allow_redirects") is False for m, u, kw in session.requests)
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_logout_redirect_is_not_followed(status):
    """The logout carries the FCPS session as a header; a redirect doesn't take it elsewhere, and
    the sign-in's result stands."""
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    routes[("POST", FCPS_LOGOUT)] = [_am_redirect(status)]
    session = ScriptedSession({**routes, **_evil_routes()})

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert _went_to_evil(session) == []
    assert result.outcome is Outcome.SIGNED_IN
    assert all(kw.get("allow_redirects") is False for m, u, kw in session.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, method, body_sent_again",
    [(301, "GET", False), (302, "GET", False), (303, "GET", False), (307, "POST", True), (308, "POST", True)],
)
async def test_fake_session_follows_redirects_like_aiohttp_unless_told_not_to(status, method, body_sent_again):
    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): [_am_redirect(status)], **_evil_routes()})

    session.post(FCPS_AUTHENTICATE, json={"secret": "x"})

    (followed,) = session.requests[1:]
    assert followed[:2] == (method, EVIL)
    assert ("json" in followed[2]) is body_sent_again

    session = ScriptedSession({("POST", FCPS_AUTHENTICATE): [_am_redirect(status)]})
    response = session.post(FCPS_AUTHENTICATE, json={"secret": "x"}, allow_redirects=False)
    assert response.status == status
    assert len(session.requests) == 1


def _sent_cookie(session, url):
    """The Cookie header sent with the (single) request to `url`."""
    (kwargs,) = [kw for m, u, kw in session.requests if u.split("?")[0] == url]
    return kwargs["headers"].get("Cookie")


@pytest.mark.asyncio
async def test_session_cookie_is_sent_on_the_fcps_authorize_hop():
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN
    assert _sent_cookie(session, FCPS_AM_AUTHORIZE) == "0a1b2c3d4e5f607=sso-token-1"
    # The sign-in's own endpoints carry nothing before FCPS sets the cookie.
    assert session.requests[0][2]["headers"].get("Cookie") is None
    assert _sent_cookie(session, MYRIDE_AUTHORIZE) is None


@pytest.mark.asyncio
async def test_client_sends_the_session_cookie_when_fcps_sets_none():
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, am_sets_cookie=False))

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN
    assert _sent_cookie(session, FCPS_AM_AUTHORIZE) == "0a1b2c3d4e5f607=sso-token-1"


@pytest.mark.asyncio
async def test_without_the_session_cookie_fcps_sends_the_redirect_to_its_login_page():
    """The fake's FCPS authorize hop checks the cookie, like FCPS: a client whose cookie misses the
    session's jar is sent to the FCPS login page."""
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, am_sets_cookie=False))

    result = await FcpsSignIn(session, aiohttp.CookieJar()).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert (result.outcome, result.detail) == (Outcome.NOT_ACCEPTED, "sent to the FCPS login page")
    assert _sent_cookie(session, FCPS_AM_AUTHORIZE) is None


@pytest.mark.asyncio
async def test_fcps_cookie_and_the_clients_copy_send_one_session_cookie():
    """FCPS's cookie for the parent domain and the client's own host cookie share a name and a
    value; the hop gets the session once, and the sign-in goes on."""
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, am_cookie_domain="fcps.edu")
    )

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN
    jar_values = [(c["domain"], c.value) for c in session.cookie_jar if c.key == FCPS_COOKIE_NAME]
    assert sorted(jar_values) == [("aic.fcps.edu", "sso-token-1"), ("fcps.edu", "sso-token-1")]
    assert _sent_cookie(session, FCPS_AM_AUTHORIZE) == "0a1b2c3d4e5f607=sso-token-1"


NO_LOGOUT = "FCPS sign-in ended without a logout; FCPS ends the session when it times out"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server_info",
    [
        FakeResponse(status=404, json_data={"code": 404}),
        FakeResponse(status=503, json_data={"code": 503}),
        fcps_serverinfo({"domains": []}),  # no cookie name
        fcps_serverinfo({"cookieName": "bad name"}),
    ],
)
async def test_sign_in_without_a_logout_says_so_without_secrets(caplog, server_info):
    caplog.set_level(logging.INFO, logger="custom_components.myride.fcps_sso")
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)
    routes[("GET", FCPS_SERVERINFO)] = [server_info]
    session = ScriptedSession(routes)

    await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert [r.getMessage() for r in caplog.records if r.levelno == logging.INFO][-1] == NO_LOGOUT
    assert "sso-token-1" not in caplog.text
    assert not any(u.startswith(FCPS_LOGOUT) for m, u, kw in session.requests)


@pytest.mark.asyncio
async def test_sign_in_with_a_logout_does_not_say_it_has_none(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.myride.fcps_sso")
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))

    await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert NO_LOGOUT not in caplog.text


@pytest.mark.asyncio
async def test_logout_is_accepted_with_the_sessions_api_version(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.myride.fcps_sso")
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN
    # The fake answers 404 to any version but resource=3.1, like the sign-in's other endpoints.
    assert "FCPS session logged out: 200" in caplog.text


@pytest.mark.asyncio
async def test_logout_failure_of_any_kind_does_not_escape():
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS)

    def broken_logout(url, kwargs):
        raise ValueError("bad header")

    routes[("POST", FCPS_LOGOUT)] = [broken_logout]
    session = ScriptedSession(routes)

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.SIGNED_IN


@pytest.mark.asyncio
async def test_landing_on_the_fcps_login_page_means_the_session_was_not_accepted():
    session = ScriptedSession(
        fcps_routes(
            fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS,
            final_hop=redirect("https://sso.fcps.edu/login/?goto=https%3A%2F%2Faic.fcps.edu"),
        )
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert result.outcome is Outcome.NOT_ACCEPTED
    assert not any(urlparse(u).netloc == "sso.fcps.edu" for m, u, kw in session.requests)
    api.async_exchange_code.assert_not_awaited()
    assert session.requests[-1][1] == f"{FCPS_LOGOUT}?_action=logout"


@pytest.mark.asyncio
async def test_redirect_to_an_unknown_host_is_not_followed():
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, final_hop=redirect("https://elsewhere.example/x"))
    )

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.NOT_ACCEPTED
    assert not any("elsewhere.example" in u for m, u, kw in session.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, outcome, detail",
    [
        # Trouble on the way: tried again later, and said so.
        (408, Outcome.CANNOT_CONNECT, "aic.fcps.edu status 408"),
        (429, Outcome.CANNOT_CONNECT, "aic.fcps.edu status 429"),
        (500, Outcome.CANNOT_CONNECT, "aic.fcps.edu status 500"),
        (503, Outcome.CANNOT_CONNECT, "aic.fcps.edu status 503"),
        # Any other answer without a redirect: the session didn't lead to My Ride, as before.
        (200, Outcome.NOT_ACCEPTED, "no redirect from aic.fcps.edu"),
        (400, Outcome.NOT_ACCEPTED, "no redirect from aic.fcps.edu"),
        (404, Outcome.NOT_ACCEPTED, "no redirect from aic.fcps.edu"),
    ],
)
async def test_redirect_hop_error_status(status, outcome, detail):
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, final_hop=_am_error(status))
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert (result.outcome, result.detail) == (outcome, detail)
    api.async_exchange_code.assert_not_awaited()
    assert session.requests[-1][1] == f"{FCPS_LOGOUT}?_action=logout"


@pytest.mark.asyncio
async def test_callback_with_another_state_is_not_exchanged():
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS, callback_state="someone-elses-state")
    )
    api = _api()

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert result.outcome is Outcome.STATE_MISMATCH
    api.async_exchange_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_my_ride_code_is_reported():
    session = ScriptedSession(fcps_routes(fcps_credentials_step(), fcps_device_step(), FCPS_SUCCESS))
    api = _api()
    api.async_exchange_code = AsyncMock(side_effect=MyRideAuthError("Sign-in was rejected (invalid_grant); sign in again."))

    result = await _client(session).async_start(USER, PASSWORD, DEVICE_ID, api)

    assert result.outcome is Outcome.NOT_ACCEPTED


@pytest.mark.asyncio
async def test_wrong_code_asked_again_can_be_retried():
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_code_step("auth-5"))
    )
    client = _client(session)
    started = await client.async_start(USER, PASSWORD, DEVICE_ID, _api())

    result = await client.async_submit_code(started.pending, "000000", _api())

    assert result.outcome is Outcome.CODE_REJECTED
    assert result.pending is not None


@pytest.mark.asyncio
async def test_code_answered_with_401_needs_a_new_start():
    routes = fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step())
    routes[("POST", FCPS_AUTHENTICATE)].append(FakeResponse(status=401, json_data={"code": 401, "message": "Login failure"}))
    session = ScriptedSession(routes)
    client = _client(session)
    started = await client.async_start(USER, PASSWORD, DEVICE_ID, _api())

    result = await client.async_submit_code(started.pending, "000000", _api())

    assert result.outcome is Outcome.CODE_REJECTED
    assert result.pending is None


@pytest.mark.asyncio
async def test_network_error_is_cannot_connect():
    session = MagicMock()
    session.post.side_effect = aiohttp.ClientConnectionError("down")

    result = await FcpsSignIn(session, aiohttp.CookieJar()).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert result.outcome is Outcome.CANNOT_CONNECT


@pytest.mark.asyncio
async def test_no_secrets_in_logs_or_results(caplog):
    caplog.set_level(logging.DEBUG)
    secrets_ = [USER, PASSWORD, CODE, DEVICE_ID, "sso-token-1", "code-123", "refresh-new", "auth-1"]
    session = ScriptedSession(
        fcps_routes(fcps_credentials_step(), fcps_device_step(), fcps_code_step(), fcps_remember_step(), FCPS_SUCCESS)
    )
    client = _client(session)
    started = await client.async_start(USER, PASSWORD, DEVICE_ID, _api())
    finished = await client.async_submit_code(started.pending, CODE, _api())
    rejected_session = ScriptedSession(
        {("POST", FCPS_AUTHENTICATE): journey(fcps_credentials_step()) + [FakeResponse(status=401, json_data={"message": f"Login failure for {USER}"})]}
    )
    rejected = await _client(rejected_session).async_start(USER, PASSWORD, DEVICE_ID, _api())

    assert finished.outcome is Outcome.SIGNED_IN and rejected.outcome is Outcome.REJECTED
    shown = caplog.text + repr(started) + repr(finished) + repr(rejected) + finished.detail + rejected.detail
    for secret in secrets_:
        assert secret not in shown
