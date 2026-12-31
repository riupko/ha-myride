"""Sign in to FCPS My Ride without a browser, through the district's SSO (ForgeRock Identity Cloud).

The journey: user name + password, then a device profile. A device FCPS doesn't know yet must enter
the code from the user's authenticator app and is then remembered; a remembered device (same
identifier and metadata) goes straight to a session. Server info names the session cookie. With that
cookie, My Ride's hosted-UI authorize URL redirects (FCPS authorize -> My Ride idpresponse) to the
login callback, whose code is exchanged with PKCE like a pasted one. The FCPS session is logged out
at the end.

Each AM endpoint needs its own Accept-API-Version and answers 404 to any other: the journey
(authenticate) uses resource=2.1, protocol=1.0; server info uses resource=1.1, protocol=1.0; the
sessions logout uses resource=3.1, protocol=1.0 (ForgeRock's documented version, not yet confirmed
against FCPS; a failed logout doesn't change the sign-in's result).

The logout names the session by its cookie name, which only server info gives. When server info
fails (an error status, no cookie name, an illegal one, or a network error), the journey's session
can't be logged out: FCPS ends it on its own when it times out, and a retry later starts a new one.
That session is never logged or stored, and the client logs at INFO that it ended without a logout.

All AM endpoints share one status rule: 200 goes on; 5xx, 429 and 408 are tried again later
(CANNOT_CONNECT); a 401 on the journey is a rejected password, or code at the code step; any other
status, such as the 404 a wrong API version gets, stops automatic sign-in (UNEXPECTED_STEP), since
trying again can't help. That includes any redirect: no request follows one on its own (aiohttp
would, to any host, and a 307 or 308 would send the journey's password again), so a 3xx from an AM
endpoint is just another unexpected status. The redirect hops are browser endpoints: 5xx, 429 and 408 there are tried
again later too, and any other answer is judged by its redirect alone.

The client answers only the steps it knows and stops on anything else. It never logs the user
name, password, codes, session or tokens, or the device identifier.
"""
import json
import logging
import re
import secrets
from http.cookies import CookieError
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractCookieJar
from yarl import URL

from .api import MyRideAPIError, MyRideAuthError, build_authorize_url, generate_pkce, get_site, parse_callback

_LOGGER = logging.getLogger(__name__)

SITE = "fcps"
AM_URL = "https://aic.fcps.edu/am"
AUTHENTICATE_URL = f"{AM_URL}/json/realms/root/realms/alpha/authenticate"
SERVERINFO_URL = f"{AM_URL}/json/serverinfo/*"
LOGOUT_URL = f"{AM_URL}/json/realms/root/realms/alpha/sessions?_action=logout"
AM_HOST = "aic.fcps.edu"
# Where FCPS sends a browser whose session it didn't accept.
SSO_LOGIN_HOST = "sso.fcps.edu"
# Hosts the sign-in redirects may pass through on the way to My Ride's callback.
REDIRECT_HOSTS = {"login.myridek12.tylerapp.com", AM_HOST}
MAX_STEPS = 10
MAX_REDIRECTS = 6
# Each endpoint answers only the API version it supports (server info says 404 to resource=2.1).
API_HEADERS = {"Accept-API-Version": "resource=2.1, protocol=1.0", "Content-Type": "application/json"}
SERVERINFO_HEADERS = {"Accept-API-Version": "resource=1.1, protocol=1.0"}
# ForgeRock's documented version for sessions logout; not yet seen against FCPS.
LOGOUT_HEADERS = {"Accept-API-Version": "resource=3.1, protocol=1.0", "Content-Type": "application/json"}
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) HomeAssistant-MyRide"
DEVICE_NAME = "Home Assistant"
TIMEOUT = aiohttp.ClientTimeout(total=30)
# The session cookie name from server info is used as both a cookie and a header name: allow only
# letters, digits, "_" and "-", and no header these requests already send (compared without case).
_COOKIE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_SENT_HEADERS = {
    name.lower()
    for name in (*API_HEADERS, "User-Agent", "Cookie", "Host", "Accept", "Accept-Encoding", "Content-Length", "Connection")
}


def _usable_cookie_name(name: str) -> bool:
    return bool(_COOKIE_NAME.fullmatch(name)) and name.lower() not in _SENT_HEADERS


# Statuses that mean "not now" rather than "not like this": worth trying again later.
_RETRY_LATER = {408, 429}


def _retry_later(status: int) -> bool:
    return status in _RETRY_LATER or 500 <= status <= 599


class Outcome(Enum):
    """How a sign-in attempt ended."""

    SIGNED_IN = "signed_in"
    CODE_REQUIRED = "code_required"  # a new device: FCPS wants the authenticator code
    CODE_REJECTED = "code_rejected"
    REJECTED = "rejected"  # user name or password (or the account) rejected
    UNEXPECTED_STEP = "unexpected_step"  # FCPS asked something this client doesn't answer
    NOT_ACCEPTED = "not_accepted"  # the FCPS session didn't lead to a My Ride sign-in
    STATE_MISMATCH = "state_mismatch"
    CANNOT_CONNECT = "cannot_connect"
    WRONG_ACCOUNT = "wrong_account"  # signed in, but the account doesn't have the entry's district


@dataclass
class SignInResult:
    """The outcome, a safe detail (e.g. a step type), and on success the districts and refresh token."""

    outcome: Outcome
    detail: str = ""
    districts: List[str] = field(default_factory=list)
    refresh_token: Optional[str] = field(default=None, repr=False)
    # The journey's place, to continue with a code (CODE_REQUIRED, or CODE_REJECTED when FCPS asks again).
    pending: Optional[Dict[str, Any]] = field(default=None, repr=False)

    def covers(self, district_id: Optional[str]) -> bool:
        """Whether this is a sign-in to an account that has the given district."""
        return self.outcome is Outcome.SIGNED_IN and district_id in self.districts


def new_device_id() -> str:
    """A random identifier for this Home Assistant as an FCPS device, kept in the entry."""
    return secrets.token_hex(20)


def device_profile(device_id: str) -> Dict[str, Any]:
    """The device profile: the same identifier and metadata on every sign-in make a remembered device."""
    return {
        "identifier": device_id,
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
                "userAgent": USER_AGENT,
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
                "deviceName": DEVICE_NAME,
                "language": "en-US",
                "platform": "Linux x86_64",
                "userLanguage": None,
                "systemLanguage": None,
                "fonts": "",
                "timezone": 300,
            },
        },
    }


def _well_formed(callback: Any) -> bool:
    """Whether a callback has the shape FCPS sends: an object with a type, and its output and input
    (if any) lists of objects that each carry a value. The helpers below rely on it."""
    if not isinstance(callback, dict) or not isinstance(callback.get("type"), str):
        return False
    for key in ("output", "input"):
        items = callback.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, dict) and "value" in item for item in items):
            return False
    return True


def _outputs(callback: Dict[str, Any]) -> Dict[str, Any]:
    return {o.get("name"): o.get("value") for o in callback.get("output") or []}


def _prompt(callback: Dict[str, Any]) -> str:
    return str(_outputs(callback).get("prompt") or "").strip().lower()


def _set_input(callback: Dict[str, Any], value: Any) -> bool:
    inputs = callback.get("input")
    if not inputs or not isinstance(inputs, list):
        return False
    inputs[0]["value"] = value
    return True


def _option_index(options: Any, predicate) -> Optional[int]:
    if not isinstance(options, list):
        return None
    return next((i for i, option in enumerate(options) if predicate(str(option).strip().lower())), None)


class _Stop(Exception):
    def __init__(self, result: SignInResult) -> None:
        self.result = result


class FcpsSignIn:
    """Runs the FCPS sign-in journey over the given session, keeping its cookies in the given jar."""

    def __init__(self, session: aiohttp.ClientSession, jar: AbstractCookieJar) -> None:
        self._session = session
        self._jar = jar

    async def async_start(self, username: str, password: str, device_id: str, api) -> SignInResult:
        """Start a sign-in. A new device ends at CODE_REQUIRED, to continue with async_submit_code."""
        try:
            body = await self._post({})
            return await self._run(body, api, username=username, password=password, device_id=device_id)
        except _Stop as stop:
            return self._report(stop.result)

    async def async_submit_code(self, pending: Dict[str, Any], code: str, api) -> SignInResult:
        """Continue a sign-in at its code step: enter the code and ask FCPS to remember this device."""
        try:
            return await self._run(pending, api, code=code.strip())
        except _Stop as stop:
            return self._report(stop.result)

    @staticmethod
    def _report(result: SignInResult) -> SignInResult:
        _LOGGER.info("FCPS sign-in ended: %s %s", result.outcome.value, result.detail)
        return result

    async def _request(self, method: str, url: str, **kwargs) -> aiohttp.ClientResponse:
        headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
        try:
            return getattr(self._session, method)(url, headers=headers, timeout=TIMEOUT, **kwargs)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise _Stop(SignInResult(Outcome.CANNOT_CONNECT, type(err).__name__)) from None

    @staticmethod
    def _check_status(endpoint: str, status: int, on_401: Optional[Outcome] = None) -> None:
        """The one status rule for FCPS's AM endpoints: 200 goes on; 5xx, 429 and 408 are worth
        trying again later (CANNOT_CONNECT); a 401 is `on_401` where the endpoint gives it a
        meaning; anything else means this client is out of step with FCPS (UNEXPECTED_STEP, which
        stops automatic sign-in until it's set up again)."""
        if status == 200:
            return
        if _retry_later(status):
            raise _Stop(SignInResult(Outcome.CANNOT_CONNECT, f"{endpoint} status {status}"))
        if status == 401 and on_401 is not None:
            raise _Stop(SignInResult(on_401, "401"))
        raise _Stop(SignInResult(Outcome.UNEXPECTED_STEP, f"{endpoint} status {status}"))

    async def _post(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """POST the journey body; return the next one. A 401 is raised as REJECTED."""
        try:
            async with await self._request(
                "post", AUTHENTICATE_URL, json=body, headers=API_HEADERS, allow_redirects=False
            ) as resp:
                status = resp.status
                # Only a 200 carries a journey step; an error body is never read.
                answer = await resp.json(content_type=None) if status == 200 else None
        except _Stop:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise _Stop(SignInResult(Outcome.CANNOT_CONNECT, type(err).__name__)) from None
        self._check_status("authenticate", status, on_401=Outcome.REJECTED)
        if not isinstance(answer, dict):
            raise _Stop(SignInResult(Outcome.UNEXPECTED_STEP, "malformed response"))
        return answer

    async def _run(
        self,
        body: Dict[str, Any],
        api,
        username: Optional[str] = None,
        password: Optional[str] = None,
        device_id: Optional[str] = None,
        code: Optional[str] = None,
    ) -> SignInResult:
        code_sent = False
        for _ in range(MAX_STEPS):
            if not isinstance(body, dict):
                return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "malformed response"))
            token_id = body.get("tokenId")
            if isinstance(token_id, str) and token_id:
                return await self._finish(token_id, api)
            callbacks = body.get("callbacks")
            if not isinstance(callbacks, list) or not callbacks:
                return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "no callbacks"))
            if not all(_well_formed(callback) for callback in callbacks):
                return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "malformed callback"))

            types = [cb.get("type") for cb in callbacks]
            _LOGGER.debug("FCPS sign-in step: %s", types)
            if self._is_code_step(callbacks):
                if code_sent:
                    # The same step again: the code was wrong.
                    return self._report(SignInResult(Outcome.CODE_REJECTED, "asked again", pending=body))
                if not code:
                    return self._report(SignInResult(Outcome.CODE_REQUIRED, pending=body))
                self._answer_code_step(callbacks, code)
                code_sent = True
            else:
                for callback in callbacks:
                    unknown = self._answer(callback, username, password, device_id)
                    if unknown:
                        return self._report(SignInResult(Outcome.UNEXPECTED_STEP, unknown))
            try:
                body = await self._post(body)
            except _Stop as stop:
                if code_sent and stop.result.outcome is Outcome.REJECTED:
                    raise _Stop(SignInResult(Outcome.CODE_REJECTED, "401")) from None
                raise
        return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "too many steps"))

    @staticmethod
    def _is_code_step(callbacks: List[Dict[str, Any]]) -> bool:
        return any(cb.get("type") == "NameCallback" and "verification code" in _prompt(cb) for cb in callbacks)

    @staticmethod
    def _answer_code_step(callbacks: List[Dict[str, Any]], code: str) -> None:
        for callback in callbacks:
            kind = callback.get("type")
            if kind == "NameCallback" and "verification code" in _prompt(callback) and _set_input(callback, code):
                continue
            if kind == "ConfirmationCallback":
                index = _option_index(_outputs(callback).get("options"), lambda o: o == "submit")
                if index is not None and _set_input(callback, index):
                    continue
            if kind == "TextOutputCallback":
                continue
            raise _Stop(SignInResult(Outcome.UNEXPECTED_STEP, str(kind)))

    @staticmethod
    def _answer(callback, username, password, device_id) -> Optional[str]:
        """Fill in one callback; return its type if it isn't one this client knows how to answer."""
        kind = str(callback.get("type"))
        prompt = _prompt(callback)
        if kind == "TextOutputCallback":
            return None
        if kind == "NameCallback" and prompt == "user name" and username is not None:
            return None if _set_input(callback, username) else kind
        if kind == "PasswordCallback" and prompt == "password" and password is not None:
            return None if _set_input(callback, password) else kind
        if kind == "DeviceProfileCallback" and device_id is not None:
            return None if _set_input(callback, json.dumps(device_profile(device_id))) else kind
        if kind == "ChoiceCallback" and "remembered on this device" in prompt:
            index = _option_index(_outputs(callback).get("choices"), lambda o: o.startswith("yes"))
            if index is not None and _set_input(callback, index):
                return None
        return kind

    async def _finish(self, token_id: str, api) -> SignInResult:
        """Use the FCPS session to get a My Ride code, exchange it, and log the session out."""
        cookie_name = None
        try:
            async with await self._request(
                "get", SERVERINFO_URL, headers=SERVERINFO_HEADERS, allow_redirects=False
            ) as resp:
                status = resp.status
                info = await resp.json(content_type=None) if status == 200 else None
            self._check_status("server info", status)
            cookie_name = info.get("cookieName") if isinstance(info, dict) else None
            if not isinstance(cookie_name, str) or not cookie_name:
                return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "server info without a cookie name"))
            if not _usable_cookie_name(cookie_name):
                # Not a name to send as a cookie and a header, so nothing is sent with it.
                return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "server info with an illegal cookie name"))
            self._jar.update_cookies({cookie_name: token_id}, response_url=URL(f"https://{AM_HOST}/"))
            return await self._redeem(api)
        except _Stop as stop:
            return self._report(stop.result)
        except CookieError:
            return self._report(SignInResult(Outcome.UNEXPECTED_STEP, "server info with an illegal cookie name"))
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            return self._report(SignInResult(Outcome.CANNOT_CONNECT, type(err).__name__))
        finally:
            if isinstance(cookie_name, str) and _usable_cookie_name(cookie_name):
                await self._logout(cookie_name, token_id)
            else:
                # The logout needs the cookie name from server info (see the module docstring).
                _LOGGER.info("FCPS sign-in ended without a logout; FCPS ends the session when it times out")

    async def _redeem(self, api) -> SignInResult:
        state = secrets.token_hex(16)
        verifier, challenge = generate_pkce()
        callback_url = get_site(SITE)["redirect_uri"]
        url = build_authorize_url(state, challenge, SITE)
        for _ in range(MAX_REDIRECTS):
            async with await self._request("get", url, allow_redirects=False) as resp:
                status = resp.status
                location = resp.headers.get("Location")
            if _retry_later(status):
                # Trouble on the way, as on the AM endpoints: tried again later, and said so.
                return self._report(SignInResult(Outcome.CANNOT_CONNECT, f"{urlparse(url).netloc} status {status}"))
            # Any other answer is judged by its redirect alone: these are browser endpoints, and an
            # answer that leads nowhere means the session didn't lead to My Ride (NOT_ACCEPTED).
            if not location:
                return self._report(SignInResult(Outcome.NOT_ACCEPTED, f"no redirect from {urlparse(url).netloc}"))
            url = urljoin(url, location)
            if url.startswith(f"{callback_url}?"):
                code, returned_state = parse_callback(url)
                if returned_state != state:
                    return self._report(SignInResult(Outcome.STATE_MISMATCH))
                if not code:
                    return self._report(SignInResult(Outcome.NOT_ACCEPTED, "callback without a code"))
                return await self._exchange(api, code, verifier)
            parts = urlparse(url)
            if parts.netloc == SSO_LOGIN_HOST:
                return self._report(SignInResult(Outcome.NOT_ACCEPTED, "sent to the FCPS login page"))
            if parts.scheme != "https" or parts.netloc not in REDIRECT_HOSTS:
                return self._report(SignInResult(Outcome.NOT_ACCEPTED, f"redirect to {parts.netloc}"))
        return self._report(SignInResult(Outcome.NOT_ACCEPTED, "too many redirects"))

    async def _exchange(self, api, code: str, verifier: str) -> SignInResult:
        try:
            districts = await api.async_exchange_code(code, verifier)
        except MyRideAuthError:
            return self._report(SignInResult(Outcome.NOT_ACCEPTED, "My Ride rejected the code"))
        except MyRideAPIError:
            return self._report(SignInResult(Outcome.CANNOT_CONNECT, "My Ride token request failed"))
        result = SignInResult(Outcome.SIGNED_IN, districts=list(districts or []), refresh_token=api.refresh_token)
        return self._report(result)

    async def _logout(self, cookie_name: str, token_id: str) -> None:
        try:
            async with await self._request(
                "post", LOGOUT_URL, headers={**LOGOUT_HEADERS, cookie_name: token_id}, allow_redirects=False
            ) as resp:
                _LOGGER.debug("FCPS session logged out: %s", resp.status)
        except Exception as err:  # pylint: disable=broad-except
            # Best effort: the sign-in's result stands whatever happens here.
            _LOGGER.debug("FCPS session logout failed: %s", type(err).__name__)
