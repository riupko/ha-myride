import base64
import hashlib
import logging
import secrets
import time
import jwt
import aiohttp
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Dict, Any, Optional, Tuple
from urllib.parse import urlencode, urlparse, parse_qs, quote

_LOGGER = logging.getLogger(__name__)

API_BASE_URL = "https://myridek12.tylerapi.com"
CLIENT_ID = "3c5382gsq7g13djnejo98p2d98"

# My Ride K-12 signs in through the Cognito hosted UI (OAuth 2.0 authorization code with PKCE).
# The app client no longer allows USER_PASSWORD_AUTH, USER_SRP_AUTH or USER_AUTH.
AUTH_BASE_URL = "https://login.myridek12.tylerapp.com"
AUTHORIZE_URL = f"{AUTH_BASE_URL}/oauth2/authorize"
TOKEN_URL = f"{AUTH_BASE_URL}/oauth2/token"
# The only redirect URI registered for the client is the website's own callback page.
REDIRECT_URI = "https://myridek12.tylerapp.com/authentication/login-callback"
SCOPES = "openid email phone profile aws.cognito.signin.user.admin"
# Renew the access token this many seconds before it expires (Cognito issues it for an hour).
TOKEN_RENEW_MARGIN = 300

# Some districts sign in at their own My Ride address with their own Cognito app client on the
# same hosted-UI login domain, pool, token endpoint and scopes; the FCPS client federates to the
# district's SSO. Both values are public in each site's appsettings config.
# signin_lifetime_days: how long a sign-in (refresh token) lasts; Tyler sets it per app client and
# refreshing doesn't extend it. Generic: Cognito's default 30 days. FCPS: 5 days, observed.
SIGNIN_SITES = {
    "generic": {
        "label": "My Ride K-12 (generic site)",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "signin_lifetime_days": 30,
    },
    "fcps": {
        "label": "FCPS My Ride",
        "client_id": "4kglamo8q0625b9ppl1bi30os6",
        "redirect_uri": "https://fcps.myridek12.tylerapp.com/authentication/login-callback",
        "signin_lifetime_days": 5,
    },
}
DEFAULT_SITE = "generic"


def resolve_site(site: Optional[str] = None) -> str:
    """Return the sign-in site key to use: the given one if known, else generic."""
    if site is None:
        return DEFAULT_SITE
    if site not in SIGNIN_SITES:
        _LOGGER.warning("Unknown My Ride sign-in site %r; using the generic site", site)
        return DEFAULT_SITE
    return site


def get_site(site: Optional[str] = None) -> Dict[str, Any]:
    """Return the label, client ID and redirect URI for a sign-in site (generic when unset or unknown)."""
    return SIGNIN_SITES[resolve_site(site)]


def generate_pkce() -> Tuple[str, str]:
    """Return a PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(state: str, code_challenge: str, site: Optional[str] = None) -> str:
    """Build the hosted UI sign-in URL."""
    site_config = get_site(site)
    query = urlencode(
        {
            "client_id": site_config["client_id"],
            "redirect_uri": site_config["redirect_uri"],
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        quote_via=quote,
    )
    return f"{AUTHORIZE_URL}?{query}"


def parse_callback(value: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract (code, state) from the pasted callback URL; a bare code comes back with state None."""
    value = (value or "").strip()
    if not value:
        return None, None
    if "?" in value or value.startswith("http"):
        query = parse_qs(urlparse(value).query)
        code = query.get("code", [None])[0]
        state = query.get("state", [None])[0]
        return code, state
    return value, None

class MyRideAuthError(Exception):
    """Exception raised when authentication fails."""
    pass

class MyRideAPIError(Exception):
    """Exception raised when API calls fail."""
    pass

class MyRideAPI:
    """API client wrapper for My Ride K-12."""

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        access_token: Optional[str] = None,
        id_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        district_id: Optional[str] = None,
        site: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self.access_token = access_token
        self.id_token = id_token
        self.refresh_token = refresh_token
        self.district_id = district_id
        self._site_config = get_site(site)
        self._clock = clock
        # When the access token expires (clock seconds); None if its lifetime is unknown.
        self._access_expires_at: Optional[float] = None
        # When the user last signed in (the ID token's auth_time; a refresh keeps it).
        self.signed_in_at: Optional[datetime] = None

    @property
    def signin_expires_at(self) -> Optional[datetime]:
        """When the sign-in (refresh token) expires and the user must sign in again; None if unknown."""
        if self.signed_in_at is None:
            return None
        return self.signed_in_at + timedelta(days=self._site_config["signin_lifetime_days"])

    async def _async_ensure_fresh_token(self) -> None:
        """Renew the access token shortly before it expires, so requests don't hit a 401."""
        if self._access_expires_at is None or not self.refresh_token:
            return
        if self._clock() >= self._access_expires_at - TOKEN_RENEW_MARGIN:
            _LOGGER.debug("Access token about to expire; renewing it")
            await self.async_refresh()

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create ClientSession."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def async_exchange_code(self, code: str, code_verifier: str) -> List[str]:
        """Exchange a hosted UI authorization code for tokens and return the linked district IDs."""
        return await self._async_token_request(
            {
                "grant_type": "authorization_code",
                "client_id": self._site_config["client_id"],
                "code": code,
                "redirect_uri": self._site_config["redirect_uri"],
                "code_verifier": code_verifier,
            }
        )

    async def async_refresh(self) -> List[str]:
        """Get a new access token with the stored refresh token and return the linked district IDs."""
        if not self.refresh_token:
            raise MyRideAuthError("No refresh token; sign in again.")
        return await self._async_token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self._site_config["client_id"],
                "refresh_token": self.refresh_token,
            }
        )

    async def _async_token_request(self, data: Dict[str, str]) -> List[str]:
        """POST to the Cognito OAuth token endpoint and store the tokens it returns."""
        session = await self._get_session()
        headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "myridek12"}

        _LOGGER.info("Requesting My Ride K-12 tokens (%s)", data["grant_type"])

        try:
            async with session.post(TOKEN_URL, data=data, headers=headers) as resp:
                resp_json = await resp.json(content_type=None)

                if resp.status != 200:
                    error = (resp_json or {}).get("error", "unknown_error")
                    _LOGGER.warning("Token request failed with status %s: %s", resp.status, error)
                    # invalid_grant: the code or refresh token is expired, used or revoked.
                    if error in ("invalid_grant", "unauthorized_client"):
                        raise MyRideAuthError(f"Sign-in was rejected ({error}); sign in again.")
                    raise MyRideAPIError(f"Token request failed: {error}")

                self.access_token = resp_json.get("access_token")
                expires_in = resp_json.get("expires_in")
                self._access_expires_at = (
                    self._clock() + float(expires_in) if isinstance(expires_in, (int, float)) else None
                )
                self.id_token = resp_json.get("id_token")
                # A refresh grant doesn't return a new refresh token unless rotation is on.
                self.refresh_token = resp_json.get("refresh_token") or self.refresh_token

                # Parse groups/districts from the ID Token claims (no signature check)
                try:
                    claims = jwt.decode(self.id_token, options={"verify_signature": False})
                    districts = claims.get("cognito:groups", [])
                    auth_time = claims.get("auth_time")
                    self.signed_in_at = (
                        datetime.fromtimestamp(auth_time, tz=timezone.utc)
                        if isinstance(auth_time, (int, float))
                        else None
                    )
                    _LOGGER.info("Authentication successful. Linked districts count: %s", len(districts))
                    return districts
                except Exception as token_err:
                    _LOGGER.error("Failed to decode Cognito ID token: %s", token_err)
                    raise MyRideAPIError("Failed to parse linked districts from token claims.")

        except aiohttp.ClientError as err:
            _LOGGER.error("Network error during token request: %s", err)
            raise MyRideAPIError(f"Network error during authentication: {err}")

    def _get_headers(self) -> Dict[str, str]:
        """Build headers required by My Ride K-12 APIs."""
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "x-device-type": "browser",
            "x-client-version": "2026.3.35.0",
            "User-Agent": "myridek12"
        }
        if self.district_id:
            headers["x-tenant-id"] = self.district_id
        return headers

    async def async_get_students(self) -> List[Dict[str, Any]]:
        """Fetch linked students and their schedules."""
        if not self.access_token or not self.district_id:
            raise MyRideAPIError("Missing active session or selected district ID")

        await self._async_ensure_fresh_token()
        session = await self._get_session()
        headers = self._get_headers()
        url = f"{API_BASE_URL}/api/student"
        
        _LOGGER.info("Fetching student details from My Ride K-12 API")
        
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    msg = await resp.text()
                    # A 401 means the access token expired early (e.g. revoked): the coordinator renews
                    # it and retries, so it's not an error. Anything else is.
                    level = logging.DEBUG if resp.status == 401 else logging.ERROR
                    _LOGGER.log(level, "Failed to fetch students. Status: %s", resp.status)
                    raise MyRideAPIError(f"API Error fetching students: {msg}")
                
                data = await resp.json(content_type=None)
                
                # Post-process models to add convenience properties matching standard schema
                # e.g., mapping RolloutBusNumber ?? AssetUniqueId to ActiveVehicle
                from .const import get_field
                for student in data:
                    run_info = get_field(student, "runInfo", [])
                    for run in run_info:
                        rollout = get_field(run, "rolloutBusNumber")
                        asset = get_field(run, "assetUniqueId")
                        run["ActiveVehicle"] = rollout if rollout else asset
                        run["activeVehicle"] = rollout if rollout else asset
                
                return data
                
        except aiohttp.ClientError as err:
            _LOGGER.error("Network error fetching students: %s", err)
            raise MyRideAPIError(f"Network error: {err}")

    async def async_get_buses(self) -> List[Dict[str, Any]]:
        """Fetch bus coordinates and statuses for the selected district."""
        if not self.access_token or not self.district_id:
            raise MyRideAPIError("Missing active session or selected district ID")

        await self._async_ensure_fresh_token()
        session = await self._get_session()
        headers = self._get_headers()
        url = f"{API_BASE_URL}/api/bus"
        
        _LOGGER.info("Fetching bus coordinates from My Ride K-12 API")
        
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    msg = await resp.text()
                    # Debug, not error: /api/bus often answers 500 when no run is active, and the
                    # coordinator handles the failure (live positions come over the WebSocket).
                    _LOGGER.debug("Failed to fetch buses. Status: %s", resp.status)
                    raise MyRideAPIError(f"API Error fetching buses: {msg}")
                
                return await resp.json(content_type=None)
                
        except aiohttp.ClientError as err:
            _LOGGER.error("Network error fetching buses: %s", err)
            raise MyRideAPIError(f"Network error: {err}")

    async def async_close(self) -> None:
        """Close the active ClientSession."""
        if self._session and not self._session.closed:
            await self._session.close()
