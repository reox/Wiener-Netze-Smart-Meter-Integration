from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_FIRST_FETCH_TIME,
    CONF_PRICE_ENTITY,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
)
from .coordinator import WNSmartMeterCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Describe the meters without anything that identifies them or their owner.

    Users post this publicly. Only add fields that are known to be harmless: no
    Zaehlpunkt, address, device number, credentials, or readings.
    """
    coordinator: WNSmartMeterCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "last_update_success": coordinator.last_update_success,
        "options": {
            CONF_UPDATE_INTERVAL: entry.options.get(CONF_UPDATE_INTERVAL),
            CONF_FIRST_FETCH_TIME: entry.options.get(CONF_FIRST_FETCH_TIME),
            "cost_tracking": bool(entry.options.get(CONF_PRICE_ENTITY)),
        },
        "meters": list(coordinator.meter_info.values()),
    }
