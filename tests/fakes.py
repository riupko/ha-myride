"""Fakes for the HTTP boundary: an aiohttp session whose responses the test chooses."""
import copy
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import aiohttp
import jwt


def make_id_token(groups):
    """A test ID token (HS256, not signed by Cognito) carrying the given cognito:groups (districts)."""
    payload = {"cognito:groups": groups, "exp": 1999999999, "username": "test_user"}
    return jwt.encode(payload, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256")


class FakeResponse:
    """An aiohttp response usable as `async with session.post(...) as resp`."""

    def __init__(self, status, json_data=None, text_data="", headers=None):
        self.status = status
        self._json_data = json_data or {}
        self._text_data = text_data
        self.headers = headers or {}

    async def json(self, *args, **kwargs):
        return self._json_data

    async def text(self):
        return self._text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


def fake_session(post_response=None, get_response=None):
    """A ClientSession whose post/get return the given responses."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.post.return_value = post_response
    session.get.return_value = get_response
    return session


class ScriptedSession:
    """An aiohttp session that answers each request with the next scripted response for its URL.

    `routes` maps (method, URL without query) to a list of responses, each a FakeResponse or a
    callable taking (url, kwargs) and returning one. Every request is recorded in `requests`
    (with a deep copy of its JSON body, since the client edits the journey body in place).
    """

    def __init__(self, routes):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.requests = []
        self.closed = False
        self.detached = False
        self._cookie_jar = None

    @property
    def cookie_jar(self):
        # Made on first use: a cookie jar needs the running event loop.
        if self._cookie_jar is None:
            self._cookie_jar = aiohttp.CookieJar()
        return self._cookie_jar

    def _answer(self, method, url, kwargs):
        self.requests.append((method, url, copy.deepcopy(kwargs)))
        key = (method, url.split("?")[0])
        queue = self.routes.get(key)
        if not queue:
            raise AssertionError(f"unexpected request {method} {key[1]}")
        response = queue.pop(0)
        return response(url, kwargs) if callable(response) else response

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def detach(self):
        self.detached = True

    def posted_json(self, url):
        """The JSON bodies POSTed to a URL, in order."""
        return [kw.get("json") for method, u, kw in self.requests if method == "POST" and u == url]


# FCPS sign-in (ForgeRock journey) fixtures, shaped like the server's real answers.
FCPS_AUTHENTICATE = "https://aic.fcps.edu/am/json/realms/root/realms/alpha/authenticate"
FCPS_SERVERINFO = "https://aic.fcps.edu/am/json/serverinfo/*"
FCPS_LOGOUT = "https://aic.fcps.edu/am/json/realms/root/realms/alpha/sessions"
MYRIDE_AUTHORIZE = "https://login.myridek12.tylerapp.com/oauth2/authorize"
FCPS_AM_AUTHORIZE = "https://aic.fcps.edu/am/oauth2/authorize"
MYRIDE_IDPRESPONSE = "https://login.myridek12.tylerapp.com/oauth2/idpresponse"
FCPS_CALLBACK = "https://fcps.myridek12.tylerapp.com/authentication/login-callback"


def _out(**values):
    return [{"name": name, "value": value} for name, value in values.items()]


def fcps_credentials_step(auth_id="auth-1"):
    return {
        "authId": auth_id,
        "callbacks": [
            {"type": "TextOutputCallback", "output": _out(message="<script>/* banner */</script>", messageType="4")},
            {"type": "NameCallback", "output": _out(prompt="User Name"), "input": [{"name": "IDToken2", "value": ""}]},
            {"type": "PasswordCallback", "output": _out(prompt="Password"), "input": [{"name": "IDToken3", "value": ""}]},
        ],
    }


def fcps_device_step(auth_id="auth-2"):
    return {
        "authId": auth_id,
        "callbacks": [
            {
                "type": "DeviceProfileCallback",
                "output": _out(metadata=True, location=False, message=""),
                "input": [{"name": "IDToken1", "value": ""}],
            }
        ],
    }


def fcps_code_step(auth_id="auth-3"):
    return {
        "authId": auth_id,
        "callbacks": [
            {"type": "NameCallback", "output": _out(prompt="Enter verification code"), "input": [{"name": "IDToken1", "value": ""}]},
            {
                "type": "ConfirmationCallback",
                "output": _out(prompt="", messageType=0, options=["Submit", "Use recovery code"], optionType=-1, defaultOption=0),
                "input": [{"name": "IDToken2", "value": 0}],
            },
        ],
    }


def fcps_remember_step(auth_id="auth-4"):
    return {
        "authId": auth_id,
        "callbacks": [
            {
                "type": "ChoiceCallback",
                "output": _out(
                    prompt="Do you want to be remembered on this device? (Reduces the number of MFA prompts)",
                    choices=["No, I am on a public/shared device", "Yes, I trust this device"],
                    defaultChoice=0,
                ),
                "input": [{"name": "IDToken1", "value": 0}],
            }
        ],
    }


FCPS_SUCCESS = {"tokenId": "sso-token-1", "successUrl": "/enduser/?realm=/alpha", "realm": "/alpha"}
# Like the real one: 15 lowercase hex characters (a placeholder, not FCPS's name).
FCPS_COOKIE_NAME = "0a1b2c3d4e5f607"
FCPS_SERVERINFO_BODY = {"cookieName": FCPS_COOKIE_NAME, "domains": []}

# Each FCPS endpoint answers only the API version it supports; any other gets FCPS's 404.
FCPS_AUTHENTICATE_VERSION = "resource=2.1, protocol=1.0"
FCPS_SERVERINFO_VERSION = "resource=1.1, protocol=1.0"
FCPS_LOGOUT_VERSION = "resource=3.1, protocol=1.0"  # ForgeRock's documented version; unverified on FCPS


def fcps_not_found():
    return FakeResponse(status=404, json_data={"code": 404, "reason": "Not Found", "message": "Resource not found"})


def versioned(response, version):
    """A scripted answer that is `response` only if the request asks for API `version`."""

    def answer(url, kwargs):
        if (kwargs.get("headers") or {}).get("Accept-API-Version") != version:
            return fcps_not_found()
        return response(url, kwargs) if callable(response) else response

    return answer


def fcps_serverinfo(body=None):
    """FCPS's server info: 200 with `body` (the cookie name) when asked with version 1.1, else 404."""
    return versioned(FakeResponse(status=200, json_data=FCPS_SERVERINFO_BODY if body is None else body), FCPS_SERVERINFO_VERSION)


def journey(*bodies, status=200):
    return [versioned(FakeResponse(status=status, json_data=body), FCPS_AUTHENTICATE_VERSION) for body in bodies]


def redirect(location):
    return FakeResponse(status=302, headers={"Location": location})


def fcps_routes(*journey_bodies, final_hop=None, callback_state=None, logout_status=200):
    """Routes for a whole FCPS sign-in: the journey, server info, the redirects, and the logout.

    The FCPS authorize hop goes to My Ride's idpresponse unless `final_hop` replaces it; the
    idpresponse hop lands on the callback with the authorize URL's state unless `callback_state`
    replaces it.
    """
    states = {}

    def authorize(url, kwargs):
        states["state"] = parse_qs(urlparse(url).query)["state"][0]
        return redirect(f"{FCPS_AM_AUTHORIZE}?client_id=x&response_type=code")

    def idpresponse(url, kwargs):
        return redirect(f"{FCPS_CALLBACK}?code=code-123&state={callback_state or states['state']}")

    return {
        ("POST", FCPS_AUTHENTICATE): journey(*journey_bodies),
        ("GET", FCPS_SERVERINFO): [fcps_serverinfo()],
        ("GET", MYRIDE_AUTHORIZE): [authorize],
        ("GET", FCPS_AM_AUTHORIZE): [final_hop or redirect(f"{MYRIDE_IDPRESPONSE}?code=idp-code&state=idp-state")],
        ("GET", MYRIDE_IDPRESPONSE): [idpresponse],
        ("POST", FCPS_LOGOUT): [
            versioned(FakeResponse(status=logout_status, json_data={"result": "Successfully logged out"}), FCPS_LOGOUT_VERSION)
        ],
    }


def token_response(districts=("district-123",)):
    """A successful token endpoint response for an account linked to the given districts."""
    return FakeResponse(
        status=200,
        json_data={
            "access_token": "mock-access-token",
            "id_token": make_id_token(list(districts)),
            "refresh_token": "mock-refresh-token",
        },
    )
