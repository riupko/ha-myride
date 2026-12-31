"""Config flow for My Ride K-12 integration.

My Ride K-12 only allows sign-in through its Cognito hosted UI, and the only redirect URI registered
for the app client is the website's own callback page. So the user opens the sign-in link, signs in,
and pastes the callback URL (which carries the authorization code) back into this form. The code is
exchanged with PKCE for tokens, and the refresh token is stored in the config entry.

Some districts sign in at their own My Ride address with their own app client, so the flow first asks
which sign-in site the account uses, and stores it in the entry for reauth and token refreshes.
"""
import secrets
from typing import Any, Dict, List, Optional, Tuple
import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession

from .const import (
    DOMAIN,
    AUTO_SIGNIN_KEYS,
    CONF_DISTRICT_ID,
    CONF_DISTRICTS,
    CONF_FCPS_BLOCKED,
    CONF_FCPS_DEVICE_ID,
    CONF_FCPS_PASSWORD,
    CONF_FCPS_USERNAME,
    CONF_REFRESH_TOKEN,
    CONF_SIGNIN_SITE,
    auto_signin_issue_id,
)
from .fcps_sso import SITE as FCPS_SITE, FcpsSignIn, Outcome, SignInResult, new_device_id
from .api import (
    MyRideAPI,
    MyRideAuthError,
    MyRideAPIError,
    SIGNIN_SITES,
    DEFAULT_SITE,
    build_authorize_url,
    generate_pkce,
    parse_callback,
    resolve_site,
)

CONF_CALLBACK_URL = "callback_url"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_CODE = "code"

# Form errors for sign-in outcomes other than success and a code request.
_OUTCOME_ERRORS = {
    Outcome.REJECTED: "invalid_auth",
    Outcome.UNEXPECTED_STEP: "unexpected_step",
    Outcome.NOT_ACCEPTED: "not_accepted",
    Outcome.STATE_MISMATCH: "not_accepted",
    Outcome.CANNOT_CONNECT: "cannot_connect",
}


class MyRideConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for My Ride K-12."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "MyRideOptionsFlow":
        """Options: automatic sign-in for FCPS entries."""
        return MyRideOptionsFlow()

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: config_entries.ConfigEntry) -> bool:
        """Show Configure only on FCPS entries: automatic sign-in is their only option."""
        return config_entry.data.get(CONF_SIGNIN_SITE) == FCPS_SITE

    def __init__(self) -> None:
        """Initialize config flow."""
        self._refresh_token: Optional[str] = None
        self._districts: Optional[list] = None
        # The sign-in site (a SIGNIN_SITES key), resolved when the sign-in link is built.
        self._site: Optional[str] = None
        # One PKCE pair and state per flow: the sign-in link can be used again if a paste fails.
        # Built once the sign-in site is known, since the link carries its client ID.
        self._code_verifier: Optional[str] = None
        self._state: Optional[str] = None
        self._authorize_url: Optional[str] = None

    def _start_sign_in(self, site: Optional[str] = None) -> None:
        """Resolve the sign-in site and build its PKCE pair, state and sign-in link.

        Does nothing once started, so the link stays valid across failed pastes. A step reached
        without a site chosen starts on the generic site.
        """
        if self._authorize_url is not None:
            return
        self._site = resolve_site(site)
        self._code_verifier, code_challenge = generate_pkce()
        self._state = secrets.token_hex(16)
        self._authorize_url = build_authorize_url(self._state, code_challenge, self._site)

    async def _async_sign_in(self, user_input: Dict[str, Any]) -> Tuple[Optional[List[str]], Dict[str, str]]:
        """Exchange the pasted callback for tokens. Return (districts, errors)."""
        code, state = parse_callback(user_input.get(CONF_CALLBACK_URL, ""))
        if not code or state is None:
            # Only the full callback URL carries the state that ties the code to this flow's link;
            # a bare code could come from someone else's sign-in (login CSRF).
            return None, {"base": "invalid_callback"}
        if state != self._state:
            # A callback from another sign-in (e.g. the website's own) can't be exchanged here.
            return None, {"base": "state_mismatch"}

        api = MyRideAPI(session=async_get_clientsession(self.hass), site=self._site)
        try:
            districts = await api.async_exchange_code(code, self._code_verifier)
        except MyRideAuthError:
            return None, {"base": "invalid_auth"}
        except MyRideAPIError:
            return None, {"base": "cannot_connect"}
        except Exception:  # pylint: disable=broad-except
            return None, {"base": "unknown"}

        if not districts:
            return None, {"base": "no_districts"}
        self._refresh_token = api.refresh_token
        self._districts = districts
        return districts, {}

    def _show_sign_in_form(self, step_id: str, errors: Dict[str, str]) -> Dict[str, Any]:
        redirect_uri = SIGNIN_SITES[self._site]["redirect_uri"]
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(CONF_CALLBACK_URL): str}),
            errors=errors,
            description_placeholders={
                "auth_url": self._authorize_url,
                "callback_prefix": f"{redirect_uri}?code=",
            },
        )

    def _entry_data(self, district_id: str) -> Dict[str, Any]:
        return {
            CONF_DISTRICT_ID: district_id,
            CONF_DISTRICTS: self._districts,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_SIGNIN_SITE: self._site,
        }

    async def async_step_user(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Ask which My Ride sign-in site the account uses."""
        if user_input is not None:
            self._start_sign_in(user_input.get(CONF_SIGNIN_SITE))
            return await self.async_step_sign_in()

        data_schema = vol.Schema({
            vol.Required(CONF_SIGNIN_SITE, default=DEFAULT_SITE): vol.In(
                {key: config["label"] for key, config in SIGNIN_SITES.items()}
            )
        })
        return self.async_show_form(step_id="user", data_schema=data_schema)

    async def async_step_sign_in(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Show the sign-in link and take the pasted callback URL."""
        self._start_sign_in()
        errors: Dict[str, str] = {}

        if user_input is not None:
            districts, errors = await self._async_sign_in(user_input)
            if districts:
                if len(districts) == 1:
                    district_id = districts[0]
                    return self.async_create_entry(
                        title=f"My Ride K-12 ({district_id})",
                        data=self._entry_data(district_id),
                    )
                return await self.async_step_select_district()

        return self._show_sign_in_form("sign_in", errors)

    async def async_step_select_district(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Handle selecting district when user is linked to multiple."""
        errors = {}

        if user_input is not None:
            district_id = user_input[CONF_DISTRICT_ID]
            return self.async_create_entry(
                title=f"My Ride K-12 ({district_id})",
                data=self._entry_data(district_id),
            )

        data_schema = vol.Schema({
            vol.Required(CONF_DISTRICT_ID): vol.In(self._districts)
        })

        return self.async_show_form(
            step_id="select_district",
            data_schema=data_schema,
            errors=errors
        )

    async def async_step_reauth(self, entry_data: Dict[str, Any]) -> Dict[str, Any]:
        """Start re-authentication when the refresh token is rejected or missing."""
        # Reuse the sign-in site the entry was made with (entries before the choice are generic).
        self._start_sign_in(entry_data.get(CONF_SIGNIN_SITE))
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Sign in again and store the new refresh token on the existing entry."""
        self._start_sign_in()
        errors: Dict[str, str] = {}

        if user_input is not None:
            districts, errors = await self._async_sign_in(user_input)
            if districts:
                entry = self._get_reauth_entry()
                district_id = entry.data.get(CONF_DISTRICT_ID)
                if district_id not in districts:
                    district_id = districts[0]
                # Replaces the data, which also drops the username/password of entries made before 0.3.0,
                # but keeps the automatic sign-in settings (FCPS).
                kept = {key: entry.data[key] for key in AUTO_SIGNIN_KEYS if key in entry.data}
                return self.async_update_reload_and_abort(entry, data={**self._entry_data(district_id), **kept})

        return self._show_sign_in_form("reauth_confirm", errors)


class MyRideOptionsFlow(config_entries.OptionsFlow):
    """Set up, change or turn off automatic sign-in on an FCPS entry.

    Setting it up signs in to FCPS as a new device "Home Assistant": FCPS asks for the code from
    the user's authenticator app once and remembers the device, so later sign-ins need only the
    stored user name and password. The new sign-in's refresh token is saved too.
    """

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None
        self._client: Optional[FcpsSignIn] = None
        self._api: Optional[MyRideAPI] = None
        self._pending: Optional[Dict[str, Any]] = None
        self._username: Optional[str] = None
        self._password: Optional[str] = None
        self._device_id: Optional[str] = None

    async def async_step_init(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.config_entry.data.get(CONF_SIGNIN_SITE) != FCPS_SITE:
            return self.async_abort(reason="fcps_only")
        if self.config_entry.data.get(CONF_FCPS_USERNAME):
            return self.async_show_menu(step_id="init", menu_options=["credentials", "disable"])
        return await self.async_step_credentials()

    async def async_step_credentials(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Ask for the FCPS user name and password, then sign in as a new device."""
        errors: Dict[str, str] = {}
        if user_input is not None:
            self._release()
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]
            # One device ID per Home Assistant: the stored one, else one kept for this flow's retries,
            # so retries and changes don't leave more "Home Assistant" devices in the FCPS account.
            self._device_id = self.config_entry.data.get(CONF_FCPS_DEVICE_ID) or self._device_id or new_device_id()
            self._session = async_create_clientsession(self.hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar())
            self._client = FcpsSignIn(self._session, self._session.cookie_jar)
            self._api = MyRideAPI(session=async_get_clientsession(self.hass), site=FCPS_SITE)
            result = await self._client.async_start(self._username, self._password, self._device_id, self._api)
            if result.outcome is Outcome.CODE_REQUIRED:
                self._pending = result.pending
                return self._show_code_form({})
            done = self._finish(result)
            if isinstance(done, dict):
                return done
            errors = {"base": done}
        return self._show_credentials_form(errors)

    async def async_step_code(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Take the code from the authenticator app; FCPS then remembers this Home Assistant."""
        if self._client is None or self._pending is None:
            # The sign-in in progress is gone (e.g. after a restart): the code can't be sent, so start over.
            self._release()
            return self._show_credentials_form({"base": "code_expired"})
        if user_input is None:
            return self._show_code_form({})
        result = await self._client.async_submit_code(self._pending, user_input[CONF_CODE], self._api)
        if result.outcome is Outcome.CODE_REJECTED:
            if result.pending is not None:
                self._pending = result.pending
                return self._show_code_form({"base": "invalid_code"})
            self._release()
            return self._show_credentials_form({"base": "code_expired"})
        done = self._finish(result)
        if isinstance(done, dict):
            return done
        return self._show_credentials_form({"base": done})

    async def async_step_disable(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Turn automatic sign-in off and remove the stored FCPS credentials."""
        entry = self.config_entry
        data = {key: value for key, value in entry.data.items() if key not in AUTO_SIGNIN_KEYS}
        self.hass.config_entries.async_update_entry(entry, data=data)
        ir.async_delete_issue(self.hass, DOMAIN, auto_signin_issue_id(entry.entry_id))
        return self.async_create_entry(title="", data=dict(entry.options))

    def _finish(self, result: SignInResult) -> Any:
        """On success, save the sign-in and end the flow. Otherwise return the form error.

        Either way the sign-in's HTTP session is released.
        """
        self._release()
        if result.outcome is not Outcome.SIGNED_IN:
            return _OUTCOME_ERRORS.get(result.outcome, "unknown")
        entry = self.config_entry
        if not result.covers(entry.data.get(CONF_DISTRICT_ID)):
            return "wrong_account"
        if not result.refresh_token:
            # My Ride signed in but gave no refresh token: keep the sign-in the entry has.
            return "not_accepted"
        data = {key: value for key, value in entry.data.items() if key != CONF_FCPS_BLOCKED}
        data.update(
            {
                CONF_REFRESH_TOKEN: result.refresh_token,
                CONF_FCPS_USERNAME: self._username,
                CONF_FCPS_PASSWORD: self._password,
                CONF_FCPS_DEVICE_ID: self._device_id,
            }
        )
        self.hass.config_entries.async_update_entry(entry, data=data)
        ir.async_delete_issue(self.hass, DOMAIN, auto_signin_issue_id(entry.entry_id))
        # Reload so the entry starts from the new sign-in.
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(title="", data=dict(entry.options))

    def _show_credentials_form(self, errors: Dict[str, str]) -> Dict[str, Any]:
        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema({vol.Required(CONF_USERNAME): str, vol.Required(CONF_PASSWORD): str}),
            errors=errors,
        )

    def _show_code_form(self, errors: Dict[str, str]) -> Dict[str, Any]:
        return self.async_show_form(
            step_id="code", data_schema=vol.Schema({vol.Required(CONF_CODE): str}), errors=errors
        )

    def _release(self) -> None:
        """Let go of the sign-in's HTTP session (Home Assistant's connector stays open)."""
        if self._session is not None:
            self._session.detach()
        self._session = None
        self._client = None
        self._pending = None

    @callback
    def async_remove(self) -> None:
        """The flow ended or was abandoned (e.g. closed at the code step)."""
        self._release()
