from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers.selector import (
    DateSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TimeSelector,
)

from homeassistant.util import dt as dt_util

from .api import WNAPIAuthenticationError, WNAPIClient, WNAPIError
from .const import (
    CONF_API_KEY,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_DELETE_EXISTING,
    CONF_FIRST_FETCH_TIME,
    CONF_IMPORT_FROM,
    CONF_IMPORT_HISTORY,
    CONF_PRICE_ENTITY,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    HISTORY_DAYS,
    MAX_UPDATE_INTERVAL_HOURS,
    MIN_UPDATE_INTERVAL_HOURS,
)
from .coordinator import WNSmartMeterCoordinator, earliest_import_start
from .logic import first_period_start, lookback_dates

_LOGGER = logging.getLogger(__name__)

# Where to find the credentials. Home Assistant does not allow URLs in translations.
CREDENTIAL_URLS = {
    "credentials_url": "https://smartmeter-business.wienernetze.at/einstellungen",
    "api_key_url": "https://api-portal.wienerstadtwerke.at/portal/applications",
}


def _import_from_field(earliest: date) -> dict[vol.Marker, Any]:
    return {
        vol.Required(CONF_IMPORT_FROM, default=earliest.isoformat()): DateSelector()
    }


def _check_import_from(day: str, earliest: date) -> dict[str, str]:
    """Errors of the start date, if any."""
    if date.fromisoformat(day) >= dt_util.now().date():
        return {CONF_IMPORT_FROM: "not_in_past"}
    if date.fromisoformat(day) < earliest:
        return {CONF_IMPORT_FROM: "too_early"}
    return {}


def _test_connection(credentials: dict[str, str]) -> tuple[int, date | None]:
    """Number of meters, and the first day with data if it can be determined."""
    client = WNAPIClient(
        client_id=credentials[CONF_CLIENT_ID],
        client_secret=credentials[CONF_CLIENT_SECRET],
        api_key=credentials[CONF_API_KEY],
    )
    anlagen = client.get_anlagendaten() or []
    if isinstance(anlagen, dict):
        anlagen = [anlagen]
    zaehlpunkte = [a["zaehlpunktnummer"] for a in anlagen if a.get("zaehlpunktnummer")]

    von, bis = lookback_dates(dt_util.now(), HISTORY_DAYS)
    starts = []
    try:
        for zaehlpunkt in zaehlpunkte:
            start = first_period_start(client.get_daily_values(zaehlpunkt, von, bis))
            if start is not None:
                starts.append(start)
    except WNAPIError as err:
        # Only used to suggest a date.
        _LOGGER.warning("Could not determine the first day with data: %s", err)
        return len(zaehlpunkte), None
    return len(zaehlpunkte), dt_util.as_local(min(starts)).date() if starts else None


class WNSmartMeterConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    _credentials: dict[str, str]
    _meters: int
    _first_day: date | None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return WNSmartMeterOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the credentials and test them."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._async_abort_entries_match({CONF_CLIENT_ID: user_input[CONF_CLIENT_ID]})
            try:
                self._meters, self._first_day = await self.hass.async_add_executor_job(
                    _test_connection, user_input
                )
            except WNAPIAuthenticationError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                errors["base"] = "cannot_connect"
            else:
                if self._meters:
                    self._credentials = user_input
                    return await self.async_step_history()
                errors["base"] = "no_meters"

        schema = vol.Schema(
            {
                vol.Required(CONF_CLIENT_ID): str,
                vol.Required(CONF_CLIENT_SECRET): str,
                vol.Required(CONF_API_KEY): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders=CREDENTIAL_URLS,
        )

    async def async_step_history(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the result of the test and ask what to import."""
        earliest = self._first_day or earliest_import_start()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = dict(self._credentials)
            if user_input[CONF_IMPORT_HISTORY]:
                data[CONF_IMPORT_FROM] = user_input[CONF_IMPORT_FROM]
                errors = _check_import_from(data[CONF_IMPORT_FROM], earliest)
            if not errors:
                return self.async_create_entry(
                    title="Wiener Netze Smart Meter", data=data
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_IMPORT_HISTORY, default=True): bool,
                **_import_from_field(earliest),
            }
        )
        return self.async_show_form(
            step_id="history",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={
                "meters": str(self._meters),
                "first_day": str(self._first_day or "unknown"),
                "earliest": str(earliest),
            },
        )

    async def async_on_create_entry(self, result: FlowResult) -> FlowResult:
        """Continue with the progress of the import. Older HA versions do not call
        this; the import runs nevertheless."""
        from homeassistant.config_entries import FlowType  # noqa: PLC0415

        entry: ConfigEntry = result["result"]
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if coordinator is not None and coordinator.import_running:
            progress = await self.hass.config_entries.options.async_init(entry.entry_id)
            if progress["type"] is FlowResultType.SHOW_PROGRESS:
                result["next_flow"] = (FlowType.OPTIONS_FLOW, progress["flow_id"])
        return result


class WNSmartMeterOptionsFlow(OptionsFlow):
    _import_task: asyncio.Task[bool]
    _watch_task: asyncio.Task[None]

    @property
    def _coordinator(self) -> WNSmartMeterCoordinator | None:
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        coordinator = self._coordinator
        if coordinator is not None and coordinator.import_running:
            # Saving the settings would interrupt it. This is also how the progress
            # is shown right after setup: the frontend opens a new options flow
            # instead of the one it is told to continue with.
            return await self.async_step_import_history()
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "import_history"]
        )

    async def async_step_import_history(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        coordinator = self._coordinator
        if coordinator is None:
            return self.async_abort(reason="not_loaded")

        earliest = earliest_import_start()
        errors: dict[str, str] = {}
        if user_input is not None and not coordinator.import_running:
            errors = _check_import_from(user_input[CONF_IMPORT_FROM], earliest)
            if not errors:
                coordinator.async_start_import(
                    date.fromisoformat(user_input[CONF_IMPORT_FROM]),
                    delete_existing=user_input[CONF_DELETE_EXISTING],
                )
        if coordinator.import_running:
            self._import_task = coordinator.import_task
            # HA cancels this task if the dialog is closed, but not the import.
            self._watch_task = self.hass.async_create_task(
                self._watch_import(coordinator)
            )
            return await self.async_step_import_progress()
        return self.async_show_form(
            step_id="import_history",
            data_schema=vol.Schema(
                {
                    **_import_from_field(earliest),
                    vol.Required(CONF_DELETE_EXISTING, default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders={"earliest": str(earliest)},
        )

    async def _watch_import(self, coordinator: WNSmartMeterCoordinator) -> None:
        while not self._import_task.done():
            # Repeated, since the dialog may have been opened only now. Older HA
            # versions show a spinner instead.
            if hasattr(self, "async_update_progress"):
                self.async_update_progress(coordinator.import_progress)
            await asyncio.wait({self._import_task}, timeout=1)

    async def async_step_import_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if not self._watch_task.done():
            return self.async_show_progress(
                step_id="import_progress",
                progress_action="import_history",
                progress_task=self._watch_task,
            )
        succeeded = not self._import_task.cancelled() and self._import_task.result()
        return self.async_show_progress_done(
            next_step_id="import_finished" if succeeded else "import_failed"
        )

    async def async_step_import_finished(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(reason="import_finished")

    async def async_step_import_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(reason="import_failed")

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            # Emptied optional fields fall back to their "not set" behaviour.
            cleaned = {k: v for k, v in user_input.items() if v}
            return self.async_create_entry(title="", data=cleaned)

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_INTERVAL,
                    default=options.get(
                        CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_HOURS
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_UPDATE_INTERVAL_HOURS,
                        max=MAX_UPDATE_INTERVAL_HOURS,
                        step=1,
                        unit_of_measurement="h",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_FIRST_FETCH_TIME,
                    description={"suggested_value": options.get(CONF_FIRST_FETCH_TIME)},
                ): TimeSelector(),
                vol.Optional(
                    CONF_PRICE_ENTITY,
                    description={"suggested_value": options.get(CONF_PRICE_ENTITY)},
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema)
