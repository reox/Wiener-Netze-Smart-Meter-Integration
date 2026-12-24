# SPDX-FileCopyrightText: 2026 Jonas Kruse
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import WNSmartMeterCoordinator
from .logic import Direction, FetchStatus, MeterCounter, MeterReading, PeakPower


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    coordinator: WNSmartMeterCoordinator = hass.data[DOMAIN][entry.entry_id]
    added: set[str] = set()

    @callback
    def _add_new_sensors() -> None:
        new = [
            sensor
            for zaehlpunkt in list(coordinator.known_zaehlpunkte)
            for sensor in _sensors(coordinator, zaehlpunkt)
            if sensor.unique_id not in added
        ]
        if new:
            added.update(sensor.unique_id for sensor in new)
            async_add_entities(new)

    _add_new_sensors()
    # A meter can start to feed in, or be added to the account, at any time.
    entry.async_on_unload(coordinator.async_add_listener(_add_new_sensors))


def _sensors(
    coordinator: WNSmartMeterCoordinator, zaehlpunkt: str
) -> list[SmartMeterSensor]:
    return [
        LastFetchAttemptSensor(coordinator, zaehlpunkt),
        LastDatapointSensor(coordinator, zaehlpunkt),
        FetchStatusSensor(coordinator, zaehlpunkt),
        *(
            DailyEnergySensor(coordinator, zaehlpunkt, direction)
            for direction in coordinator.directions(zaehlpunkt, "DAY")
        ),
        *(
            MeterReadingSensor(coordinator, zaehlpunkt, direction)
            for direction in coordinator.directions(zaehlpunkt, "METER_READ")
        ),
        *(
            DailyPeakSensor(coordinator, zaehlpunkt, direction)
            for direction in coordinator.directions(zaehlpunkt, "QUARTER_HOUR")
        ),
    ]


def _local(time: datetime | None) -> datetime | None:
    return dt_util.as_local(time) if time else None


class SmartMeterSensor(CoordinatorEntity[WNSmartMeterCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _unique_id_suffix: str

    def __init__(self, coordinator: WNSmartMeterCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator)
        self._zaehlpunkt = zaehlpunkt
        self._attr_unique_id = f"{zaehlpunkt}_{self._unique_id_suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, zaehlpunkt)},
            name=f"Smart meter {zaehlpunkt[-6:]}",
            manufacturer="Wiener Netze",
        )


class DirectionSensor(SmartMeterSensor):
    """A sensor that exists for consumption and for feed-in."""

    # Direction -> (name, unique ID suffix)
    _variants: dict[Direction, tuple[str, str]]

    def __init__(
        self,
        coordinator: WNSmartMeterCoordinator,
        zaehlpunkt: str,
        direction: Direction,
    ) -> None:
        self._direction = direction
        self._attr_name, self._unique_id_suffix = self._variants[direction]
        super().__init__(coordinator, zaehlpunkt)

    @property
    def available(self) -> bool:
        result = self.coordinator.fetch_results[self._zaehlpunkt]
        return super().available and result.failure is None


class DailyEnergySensor(DirectionSensor):
    # Informational only: no state_class, so HA does not generate long-term
    # statistics from it and it is not offered on the Energy dashboard. The
    # time-accurate source is the hourly external statistics in the coordinator.
    # The value is the latest available daily total; see the reading_date
    # attribute for the day it actually belongs to.
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _variants = {
        Direction.CONSUMPTION: ("Latest daily energy", "daily_energy"),
        Direction.FEED_IN: ("Latest daily feed-in", "daily_feed_in"),
    }

    @property
    def _reading(self) -> MeterReading | None:
        return self.coordinator.data.get(self._zaehlpunkt, {}).get(self._direction)

    @property
    def native_value(self) -> float | None:
        reading = self._reading
        return reading.daily_kwh if reading else None

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        reading = self._reading
        return {"reading_date": reading.reading_date} if reading else {}


class MeterReadingSensor(DirectionSensor):
    # No state_class for the same reason as above: HA would book a whole day's
    # energy at the time of the fetch.
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _variants = {
        Direction.CONSUMPTION: ("Meter reading", "meter_reading"),
        Direction.FEED_IN: ("Meter reading feed-in", "meter_reading_feed_in"),
    }

    @property
    def _counter(self) -> MeterCounter | None:
        counters = self.coordinator.meter_counters.get(self._zaehlpunkt, {})
        return counters.get(self._direction)

    @property
    def native_value(self) -> float | None:
        counter = self._counter
        return counter.kwh if counter else None

    @property
    def extra_state_attributes(self) -> dict[str, datetime]:
        counter = self._counter
        return {"reading_time": dt_util.as_local(counter.as_of)} if counter else {}


class DailyPeakSensor(DirectionSensor):
    # No state_class for the same reason as above: the peak was not at the time of
    # the fetch. The hourly power statistics are the time-accurate source.
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_suggested_display_precision = 2
    _variants = {
        Direction.CONSUMPTION: ("Latest daily peak power", "daily_peak_power"),
        Direction.FEED_IN: ("Latest daily peak feed-in", "daily_peak_feed_in"),
    }

    @property
    def _peak(self) -> PeakPower | None:
        peaks = self.coordinator.daily_peaks.get(self._zaehlpunkt, {})
        return peaks.get(self._direction)

    @property
    def native_value(self) -> float | None:
        peak = self._peak
        return peak.kw if peak else None

    @property
    def extra_state_attributes(self) -> dict[str, datetime]:
        peak = self._peak
        return {"peak_time": dt_util.as_local(peak.start)} if peak else {}


class DiagnosticSensor(SmartMeterSensor):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        # Most useful while fetching fails, so do not follow the coordinator.
        return True


class FetchStatusSensor(DiagnosticSensor):
    # The name and the names of the states are in the translations.
    _attr_translation_key = "fetch_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [status.value for status in FetchStatus]
    _attr_icon = "mdi:cloud-sync-outline"
    _unique_id_suffix = "fetch_status"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.fetch_status(self._zaehlpunkt)

    @property
    def extra_state_attributes(self) -> dict[str, datetime | int | str | None]:
        result = self.coordinator.fetch_results[self._zaehlpunkt]
        return {
            "last_successful_fetch": _local(result.last_success),
            "last_error": result.last_error,
            "last_error_code": result.last_error_code,
            "last_error_time": _local(result.last_error_time),
            # To find out which meter a log message is about.
            "name_in_log": self.coordinator.log_name(self._zaehlpunkt),
        }


class LastFetchAttemptSensor(DiagnosticSensor):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_name = "Last fetch attempt"
    _unique_id_suffix = "last_fetch_attempt"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_fetch_attempt


class LastDatapointSensor(DiagnosticSensor):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_name = "Last datapoint"
    _unique_id_suffix = "last_datapoint"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_datapoint.get(self._zaehlpunkt)
