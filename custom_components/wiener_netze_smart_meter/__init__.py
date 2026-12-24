from __future__ import annotations

import asyncio
from datetime import date

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import WNAPIClient
from .const import (
    CONF_API_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_DELETE_EXISTING,
    CONF_IMPORT_FROM,
    DOMAIN,
)
from .coordinator import WNSmartMeterCoordinator, earliest_import_start

PLATFORMS = ["sensor"]
SERVICE_IMPORT_ALL_HISTORY = "import_all_history"
ATTR_START_DATE = "start_date"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = WNAPIClient(
        client_id=entry.data[CONF_CLIENT_ID],
        client_secret=entry.data[CONF_CLIENT_SECRET],
        api_key=entry.data[CONF_API_KEY],
    )
    coordinator = WNSmartMeterCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if CONF_IMPORT_FROM in entry.data:
        # Requested during setup, or interrupted.
        coordinator.async_start_import(
            date.fromisoformat(entry.data[CONF_IMPORT_FROM]),
            delete_existing=entry.data.get(CONF_DELETE_EXISTING, False),
        )

    options = entry.options

    async def _reload_if_options_changed(
        hass: HomeAssistant, entry: ConfigEntry
    ) -> None:
        if entry.options != options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_reload_if_options_changed))

    if not hass.services.has_service(DOMAIN, SERVICE_IMPORT_ALL_HISTORY):

        async def _handle_import(call: ServiceCall) -> None:
            earliest = earliest_import_start()
            von = call.data.get(ATTR_START_DATE, earliest)
            if not earliest <= von < dt_util.now().date():
                raise ServiceValidationError(
                    f"The start date must be in the past, but not before {earliest}"
                )
            coordinators = list(hass.data[DOMAIN].values())
            if any(coord.import_running for coord in coordinators):
                raise ServiceValidationError("Older data is already being imported")
            for coord in coordinators:
                task = coord.async_start_import(von)
                await asyncio.wait({task})
                if task.cancelled() or not task.result():
                    raise HomeAssistantError(
                        "The import did not finish, see the log for details"
                    )

        hass.services.async_register(
            DOMAIN,
            SERVICE_IMPORT_ALL_HISTORY,
            _handle_import,
            schema=vol.Schema({vol.Optional(ATTR_START_DATE): cv.date}),
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_IMPORT_ALL_HISTORY)
    return unloaded
