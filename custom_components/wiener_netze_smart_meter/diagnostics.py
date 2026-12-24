# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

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
    # Missing if the setup failed, when the reason is what matters.
    coordinator: WNSmartMeterCoordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    return {
        "state": entry.state.value,
        "reason": entry.reason,
        "last_update_success": coordinator.last_update_success if coordinator else None,
        "options": {
            CONF_UPDATE_INTERVAL: entry.options.get(CONF_UPDATE_INTERVAL),
            CONF_FIRST_FETCH_TIME: entry.options.get(CONF_FIRST_FETCH_TIME),
            "cost_tracking": bool(entry.options.get(CONF_PRICE_ENTITY)),
        },
        "meters": [
            info
            | {
                "fetch_status": coordinator.fetch_status(zaehlpunkt),
                "last_error": coordinator.fetch_results[zaehlpunkt].last_error,
            }
            for zaehlpunkt, info in coordinator.meter_info.items()
        ]
        if coordinator
        else [],
    }
