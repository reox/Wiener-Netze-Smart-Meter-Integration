from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import WNSmartMeterCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    coordinator: WNSmartMeterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        sensor(coordinator, zaehlpunkt)
        for zaehlpunkt in coordinator.known_zaehlpunkte
        for sensor in (
            DailyEnergySensor,
            MeterReadingSensor,
            LastFetchAttemptSensor,
            LastDatapointSensor,
        )
    )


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


class DailyEnergySensor(SmartMeterSensor):
    # Informational only: no state_class, so HA does not generate long-term
    # statistics from it and it is not offered on the Energy dashboard. The
    # time-accurate source is the hourly external statistics in the coordinator.
    # The value is the latest available daily total; see the reading_date
    # attribute for the day it actually belongs to.
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_name = "Latest daily energy"
    _unique_id_suffix = "daily_energy"

    @property
    def native_value(self) -> float | None:
        reading = self.coordinator.data.get(self._zaehlpunkt)
        return reading.daily_kwh if reading else None

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        reading = self.coordinator.data.get(self._zaehlpunkt)
        return {"reading_date": reading.reading_date} if reading else {}


class MeterReadingSensor(SmartMeterSensor):
    # No state_class for the same reason as above: HA would book a whole day's
    # consumption at the time of the fetch.
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _attr_name = "Meter reading"
    _unique_id_suffix = "meter_reading"

    @property
    def native_value(self) -> float | None:
        counter = self.coordinator.meter_counters.get(self._zaehlpunkt)
        return counter.kwh if counter else None

    @property
    def extra_state_attributes(self) -> dict[str, datetime]:
        counter = self.coordinator.meter_counters.get(self._zaehlpunkt)
        return {"reading_time": dt_util.as_local(counter.as_of)} if counter else {}


class FetchStatusSensor(SmartMeterSensor):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        # Most useful while fetching fails, so do not follow the coordinator.
        return True


class LastFetchAttemptSensor(FetchStatusSensor):
    _attr_name = "Last fetch attempt"
    _unique_id_suffix = "last_fetch_attempt"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_fetch_attempt


class LastDatapointSensor(FetchStatusSensor):
    _attr_name = "Last datapoint"
    _unique_id_suffix = "last_datapoint"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_datapoint.get(self._zaehlpunkt)
