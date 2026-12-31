"""Fakes for the HTTP boundary: an aiohttp session whose responses the test chooses."""
import copy
from http.cookies import SimpleCookie
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
import jwt
from yarl import URL


def make_id_token(groups):
    """A test ID token (HS256, not signed by Cognito) carrying the given cognito:groups (districts)."""
    payload = {"cognito:groups": groups, "exp": 1999999999, "username": "test_user"}
    return jwt.encode(payload, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256")


class FakeResponse:
    """An aiohttp response usable as `async with session.post(...) as resp`.

    `set_cookies` (a name -> value mapping, or a SimpleCookie for attributes such as Path and
    Domain) is what the response's Set-Cookie headers would carry; ScriptedSession puts it in its jar.
    """

    def __init__(self, status, json_data=None, text_data="", headers=None, set_cookies=None):
        self.status = status
        self._json_data = json_data or {}
        self._text_data = text_data
        self.headers = headers or {}
        self.set_cookies = set_cookies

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

    Like aiohttp, it keeps cookies in `cookie_jar`: each request carries the jar's cookies for its
    URL as a `Cookie` header (recorded, and seen by callable responses), and a response's
    `set_cookies` go into the jar for the request's URL.

    Like aiohttp, it follows a redirect (301, 302, 303, 307, 308 with a Location) unless the
    request passes `allow_redirects=False`, to any host and with no allow-list: 307 and 308 send
    the same method and body again, 303 (and 301 or 302 after a POST) a GET without the body. Each
    hop is recorded as its own request.
    """

    REDIRECT_STATUSES = {301, 302, 303, 307, 308}
    MAX_REDIRECTS = 10  # aiohttp's default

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
        sent = copy.deepcopy(kwargs)
        cookies = self.cookie_jar.filter_cookies(URL(url))
        if cookies:
            sent["headers"] = {**(sent.get("headers") or {}), "Cookie": "; ".join(f"{k}={m.value}" for k, m in cookies.items())}
        self.requests.append((method, url, sent))
        key = (method, url.split("?")[0])
        queue = self.routes.get(key)
        if not queue:
            raise AssertionError(f"unexpected request {method} {key[1]}")
        response = queue.pop(0)
        response = response(url, sent) if callable(response) else response
        if getattr(response, "set_cookies", None):
            self.cookie_jar.update_cookies(response.set_cookies, response_url=URL(url))
        return response

    def _send(self, method, url, kwargs):
        response = self._answer(method, url, kwargs)
        if kwargs.get("allow_redirects", True) is False:
            return response
        for _ in range(self.MAX_REDIRECTS):
            location = (getattr(response, "headers", None) or {}).get("Location")
            if response.status not in self.REDIRECT_STATUSES or not location:
                return response
            if response.status == 303 or (response.status in (301, 302) and method == "POST"):
                method = "GET"
                kwargs = {k: v for k, v in kwargs.items() if k not in ("json", "data")}
            url = urljoin(url, location)
            response = self._answer(method, url, kwargs)
        raise AssertionError(f"too many redirects, last to {url}")

    def post(self, url, **kwargs):
        return self._send("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._send("GET", url, kwargs)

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


def fcps_session_cookie(token_id, cookie_name=FCPS_COOKIE_NAME, domain=None):
    """The session cookie FCPS sets with the journey's tokenId: Path=/, Secure, HttpOnly, and
    host-only unless `domain` is given."""
    cookie = SimpleCookie()
    cookie[cookie_name] = token_id
    cookie[cookie_name]["path"] = "/"
    cookie[cookie_name]["secure"] = True
    cookie[cookie_name]["httponly"] = True
    if domain:
        cookie[cookie_name]["domain"] = domain
    return cookie


def journey(*bodies, status=200, cookie_name=FCPS_COOKIE_NAME, sets_cookie=True, cookie_domain=None):
    """Journey answers. Like FCPS, the one that carries the tokenId also sets the session cookie
    (named like server info's cookieName) unless `sets_cookie` is False."""

    def answer(body):
        token_id = body.get("tokenId") if isinstance(body, dict) else None
        cookies = fcps_session_cookie(token_id, cookie_name, cookie_domain) if token_id and sets_cookie else None
        return versioned(FakeResponse(status=status, json_data=body, set_cookies=cookies), FCPS_AUTHENTICATE_VERSION)

    return [answer(body) for body in bodies]


def redirect(location):
    return FakeResponse(status=302, headers={"Location": location})


def sent_cookies(kwargs):
    """The cookies a ScriptedSession request carried, by name."""
    cookie = SimpleCookie()
    cookie.load((kwargs.get("headers") or {}).get("Cookie", ""))
    return {name: morsel.value for name, morsel in cookie.items()}


def fcps_routes(
    *journey_bodies,
    final_hop=None,
    callback_state=None,
    logout_status=200,
    cookie_name=FCPS_COOKIE_NAME,
    am_sets_cookie=True,
    am_cookie_domain=None,
):
    """Routes for a whole FCPS sign-in: the journey, server info, the redirects, and the logout.

    Server info names the session cookie `cookie_name`, which FCPS sets with the tokenId unless
    `am_sets_cookie` is False (for the parent domain if `am_cookie_domain` is given). The FCPS
    authorize hop goes to My Ride's idpresponse if that cookie arrives with the tokenId, else to the
    FCPS login page like FCPS; `final_hop` replaces it. The idpresponse hop lands on the callback
    with the authorize URL's state unless `callback_state` replaces it.
    """
    states = {}
    token_ids = [b["tokenId"] for b in journey_bodies if isinstance(b, dict) and b.get("tokenId")]

    def authorize(url, kwargs):
        states["state"] = parse_qs(urlparse(url).query)["state"][0]
        return redirect(f"{FCPS_AM_AUTHORIZE}?client_id=x&response_type=code")

    def am_authorize(url, kwargs):
        if token_ids and sent_cookies(kwargs).get(cookie_name) == token_ids[-1]:
            return redirect(f"{MYRIDE_IDPRESPONSE}?code=idp-code&state=idp-state")
        return redirect("https://sso.fcps.edu/login/?goto=https%3A%2F%2Faic.fcps.edu%2Fam%2Foauth2%2Fauthorize")

    def idpresponse(url, kwargs):
        return redirect(f"{FCPS_CALLBACK}?code=code-123&state={callback_state or states['state']}")

    return {
        ("POST", FCPS_AUTHENTICATE): journey(
            *journey_bodies, cookie_name=cookie_name, sets_cookie=am_sets_cookie, cookie_domain=am_cookie_domain
        ),
        ("GET", FCPS_SERVERINFO): [fcps_serverinfo({"cookieName": cookie_name, "domains": []})],
        ("GET", MYRIDE_AUTHORIZE): [authorize],
        ("GET", FCPS_AM_AUTHORIZE): [final_hop or am_authorize],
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
