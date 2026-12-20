"""Config flow for My Ride K-12 integration.

My Ride K-12 only allows sign-in through its Cognito hosted UI, and the only redirect URI registered
for the app client is the website's own callback page. So the user opens the sign-in link, signs in,
and pastes the callback URL (which carries the authorization code) back into this form. The code is
exchanged with PKCE for tokens, and the refresh token is stored in the config entry.
"""
import secrets
from typing import Any, Dict, List, Optional, Tuple
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN, CONF_DISTRICT_ID, CONF_DISTRICTS, CONF_REFRESH_TOKEN
from .api import (
    MyRideAPI,
    MyRideAuthError,
    MyRideAPIError,
    build_authorize_url,
    generate_pkce,
    parse_callback,
)

CONF_CALLBACK_URL = "callback_url"


class MyRideConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for My Ride K-12."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize config flow."""
        self._refresh_token: Optional[str] = None
        self._districts: Optional[list] = None
        # One PKCE pair and state per flow: the sign-in link can be used again if a paste fails.
        self._code_verifier, code_challenge = generate_pkce()
        self._state = secrets.token_hex(16)
        self._authorize_url = build_authorize_url(self._state, code_challenge)

    async def _async_sign_in(self, user_input: Dict[str, Any]) -> Tuple[Optional[List[str]], Dict[str, str]]:
        """Exchange the pasted callback for tokens. Return (districts, errors)."""
        code, state = parse_callback(user_input.get(CONF_CALLBACK_URL, ""))
        if not code:
            return None, {"base": "invalid_callback"}
        if state is not None and state != self._state:
            # A callback from another sign-in (e.g. the website's own) can't be exchanged here.
            return None, {"base": "state_mismatch"}

        api = MyRideAPI(session=async_get_clientsession(self.hass))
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
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(CONF_CALLBACK_URL): str}),
            errors=errors,
            description_placeholders={"auth_url": self._authorize_url},
        )

    def _entry_data(self, district_id: str) -> Dict[str, Any]:
        return {
            CONF_DISTRICT_ID: district_id,
            CONF_DISTRICTS: self._districts,
            CONF_REFRESH_TOKEN: self._refresh_token,
        }

    async def async_step_user(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Show the sign-in link and take the pasted callback URL."""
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

        return self._show_sign_in_form("user", errors)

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
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Sign in again and store the new refresh token on the existing entry."""
        errors: Dict[str, str] = {}

        if user_input is not None:
            districts, errors = await self._async_sign_in(user_input)
            if districts:
                entry = self._get_reauth_entry()
                district_id = entry.data.get(CONF_DISTRICT_ID)
                if district_id not in districts:
                    district_id = districts[0]
                # Replaces the data, which also drops the username/password of entries made before 0.3.0.
                return self.async_update_reload_and_abort(entry, data=self._entry_data(district_id))

        return self._show_sign_in_form("reauth_confirm", errors)
