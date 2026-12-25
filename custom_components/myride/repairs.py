"""Repairs for My Ride K-12: sign in again before the sign-in expires."""
from typing import Any, Dict, Optional

from homeassistant.components.repairs import FlowType, RepairsFlow
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant

from .const import DOMAIN


class SignInExpiringRepairFlow(RepairsFlow):
    """Confirm, then open the entry's sign-in (reauth) flow.

    The issue stays until the new sign-in reloads the entry; the coordinator then removes it.
    """

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: Optional[Dict[str, Any]] = None):
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: Optional[Dict[str, Any]] = None):
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        if user_input is None:
            return self.async_show_form(step_id="confirm")

        # Same context Home Assistant uses when it starts a reauth flow itself.
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": SOURCE_REAUTH,
                "entry_id": entry.entry_id,
                "title_placeholders": {"name": entry.title},
                "unique_id": entry.unique_id,
            },
            data=dict(entry.data),
        )
        return self.async_abort(reason="sign_in_again", next_flow=(FlowType.CONFIG_FLOW, result["flow_id"]))


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: Optional[Dict[str, Any]],
) -> RepairsFlow:
    """Create the fix flow for a My Ride K-12 repair issue."""
    return SignInExpiringRepairFlow((data or {})["entry_id"])
