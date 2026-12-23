from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import partial

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMetaData,
    StatisticMeanType,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    WNAPIAuthenticationError,
    WNAPIClient,
    WNAPIError,
    WNAPIRateLimitError,
)
from .const import (
    BACKFILL_DAYS,
    CONF_FIRST_FETCH_TIME,
    CONF_PRICE_ENTITY,
    CONF_UPDATE_INTERVAL,
    COST_CURRENCY,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    RATE_LIMIT_SETUP_RETRY_SECONDS,
)
from .logic import (
    Direction,
    MeterCounter,
    MeterReading,
    bucket_hourly,
    compute_hourly_cost,
    describe_registers,
    latest_daily_reading,
    latest_meter_counter,
    latest_period_end,
    lookback_dates,
    mask_zaehlpunkt,
    next_fetch_time,
    parse_price_data,
    split_registers,
)

_LOGGER = logging.getLogger(__name__)

# Direction -> suffix of the statistic ID and of the display name.
ENERGY_STATISTICS = {
    Direction.CONSUMPTION: ("hourly_energy", "hourly energy"),
    Direction.FEED_IN: ("hourly_feed_in", "hourly feed-in"),
}

# Zaehlpunkt -> direction -> latest daily value
type DailyReadings = dict[str, dict[Direction, MeterReading]]


class WNSmartMeterCoordinator(DataUpdateCoordinator[DailyReadings]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: WNAPIClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
        )
        self.client = client
        self.entry = entry
        self.last_fetch_attempt: datetime | None = None
        # Zaehlpunkt -> end of the newest measurement period received so far.
        self.last_datapoint: dict[str, datetime] = {}
        # Zaehlpunkt -> latest known counter, kept when fetching it fails.
        self.meter_counters: dict[str, dict[Direction, MeterCounter]] = {}
        # Zaehlpunkt -> (value type, direction) of every register seen so far.
        self._registers_seen: dict[str, set[tuple[str, Direction]]] = {}
        # Zaehlpunkt -> anonymous description for the diagnostics download.
        self.meter_info: dict[str, dict] = {}
        self._reported_registers: set[tuple[str, str, str | None]] = set()
        # Zaehlpunkte known on the account, even ones with no reading yet.
        # Sensors are created from this (not self.data) so a listener always
        # registers; otherwise HA never schedules the periodic refresh after
        # a fetch that finds no reading yet (e.g. a brand new meter).
        self.known_zaehlpunkte: set[str] = set()
        self._update_schedule()

    def _update_schedule(self) -> None:
        """Set the delay HA waits before the next refresh."""
        # The number selector stores floats.
        hours = int(
            self.entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_HOURS)
        )
        first = dt_util.parse_time(self.entry.options.get(CONF_FIRST_FETCH_TIME) or "")
        if first is None:
            self.update_interval = timedelta(hours=hours)
            return
        now = dt_util.now()
        self.update_interval = next_fetch_time(now, first, hours) - now

    def _record_datapoint(self, zaehlpunkt: str, end: datetime | None) -> None:
        previous = self.last_datapoint.get(zaehlpunkt)
        if end is not None and (previous is None or end > previous):
            self.last_datapoint[zaehlpunkt] = end

    def directions(self, zaehlpunkt: str, wertetyp: str) -> set[Direction]:
        """Directions for which a meter offers values of the given type.

        Consumption is assumed until a meter turns out to only feed in.
        """
        seen = self._registers_seen.get(zaehlpunkt, set())
        directions = {direction for kind, direction in seen if kind == wertetyp}
        if not seen or any(direction is Direction.CONSUMPTION for _, direction in seen):
            directions.add(Direction.CONSUMPTION)
        return directions

    def _split_registers(
        self, zaehlpunkt: str, wertetyp: str, data: dict | None
    ) -> dict[Direction, list[dict]]:
        description = describe_registers(data, wertetyp)
        self.meter_info.setdefault(zaehlpunkt, {}).setdefault("registers", {})[
            wertetyp
        ] = description
        for register in description:
            key = (zaehlpunkt, wertetyp, register["obis_code"])
            if register["used_as"] is None and key not in self._reported_registers:
                self._reported_registers.add(key)
                _LOGGER.warning(
                    "Ignoring unknown register %s in the %s values of %s",
                    register["obis_code"],
                    wertetyp,
                    mask_zaehlpunkt(zaehlpunkt),
                )

        registers = split_registers(data, wertetyp)
        self._registers_seen.setdefault(zaehlpunkt, set()).update(
            (wertetyp, direction) for direction in registers
        )
        return registers

    def _fetch_quarter_hours(
        self,
        zaehlpunkt: str,
        von: str | None = None,
        bis: str | None = None,
        *,
        paginate: bool = False,
    ) -> dict[Direction, list[dict]]:
        data = self.client.get_quarter_hour_values(
            zaehlpunkt, von, bis, paginate=paginate
        )
        return self._split_registers(zaehlpunkt, "QUARTER_HOUR", data)

    async def _async_update_data(self) -> DailyReadings:
        self.last_fetch_attempt = dt_util.utcnow()
        # HA does not notify listeners about repeated failures, so publish the
        # attempt now rather than relying on the outcome.
        self.async_update_listeners()
        try:
            return await self._async_fetch_and_import()
        except WNAPIAuthenticationError as err:
            # During setup, this stops HA from retrying rejected credentials.
            # Later on, the next scheduled fetch tries again.
            raise ConfigEntryError(str(err)) from err
        except WNAPIError as err:
            failure = UpdateFailed(str(err))
            if isinstance(err, WNAPIRateLimitError) and self.data is None:
                # Set as an attribute since older HA versions do not know it.
                failure.retry_after = RATE_LIMIT_SETUP_RETRY_SECONDS
            raise failure from err
        finally:
            # HA schedules the next refresh right after this returns or raises.
            self._update_schedule()

    async def _async_fetch_and_import(self) -> DailyReadings:
        data = await self.hass.async_add_executor_job(self._fetch)
        for zaehlpunkt, readings in data.items():
            for reading in readings.values():
                self._record_datapoint(zaehlpunkt, reading.period_end)
            await self._import_hourly_statistics(zaehlpunkt, list(readings))
            if Direction.CONSUMPTION in readings:
                await self._import_cost_statistics(zaehlpunkt)
        return data

    def _fetch(self) -> DailyReadings:
        anlagen = self.client.get_anlagendaten()
        if isinstance(anlagen, dict):
            anlagen = [anlagen]

        result: DailyReadings = {}
        for anlage in anlagen or []:
            zaehlpunkt = anlage.get("zaehlpunktnummer")
            if not zaehlpunkt:
                continue
            self.known_zaehlpunkte.add(zaehlpunkt)
            installation = anlage.get("anlage") or {}
            self.meter_info.setdefault(zaehlpunkt, {}).update(
                energy_type=installation.get("sparte"),
                installation_type=installation.get("typ"),
                granularity=(anlage.get("idex") or {}).get("granularity"),
            )
            von, bis = lookback_dates(datetime.now())
            registers = self._split_registers(
                zaehlpunkt, "DAY", self.client.get_daily_values(zaehlpunkt, von, bis)
            )
            if registers:
                result[zaehlpunkt] = {
                    direction: latest_daily_reading(messwerte)
                    for direction, messwerte in registers.items()
                }
            self._fetch_meter_counters(zaehlpunkt, von, bis)
        return result

    def _fetch_meter_counters(self, zaehlpunkt: str, von: str, bis: str) -> None:
        try:
            data = self.client.get_meter_readings(zaehlpunkt, von, bis)
        except WNAPIRateLimitError:
            raise
        except WNAPIError as err:
            # Not essential, so do not hold up the statistics.
            _LOGGER.warning(
                "Could not fetch the meter reading for %s: %s",
                mask_zaehlpunkt(zaehlpunkt),
                err,
            )
            return
        counters = self.meter_counters.setdefault(zaehlpunkt, {})
        registers = self._split_registers(zaehlpunkt, "METER_READ", data)
        for direction, messwerte in registers.items():
            counters[direction] = latest_meter_counter(messwerte)

    # --- statistics metadata helpers ---

    def _energy_metadata(
        self, zaehlpunkt: str, direction: Direction
    ) -> StatisticMetaData:
        id_suffix, name_suffix = ENERGY_STATISTICS[direction]
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Smart meter {zaehlpunkt[-6:]} {name_suffix}",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:{zaehlpunkt.lower()}_{id_suffix}",
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            unit_class=EnergyConverter.UNIT_CLASS,
        )

    def _cost_metadata(self, zaehlpunkt: str) -> StatisticMetaData:
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Smart meter {zaehlpunkt[-6:]} hourly cost",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:{zaehlpunkt.lower()}_hourly_cost",
            unit_of_measurement=COST_CURRENCY,
            unit_class=None,
        )

    async def _last_sum(self, statistic_id: str) -> tuple[float, datetime | None]:
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
        )
        if last.get(statistic_id):
            row = last[statistic_id][0]
            return row["sum"], datetime.fromtimestamp(row["start"], tz=timezone.utc)
        return 0.0, None

    # --- incremental imports (every update) ---

    async def _import_hourly_statistics(
        self, zaehlpunkt: str, directions: list[Direction]
    ) -> None:
        backfill_start = datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)
        last = {
            direction: await self._last_sum(
                self._energy_metadata(zaehlpunkt, direction)["statistic_id"]
            )
            for direction in directions
        }
        # One request for all directions, reaching back as far as any needs.
        von = min(start_after or backfill_start for _, start_after in last.values())
        registers = await self.hass.async_add_executor_job(
            self._fetch_quarter_hours,
            zaehlpunkt,
            von.strftime("%Y-%m-%d"),
            datetime.now().strftime("%Y-%m-%d"),
        )

        for direction, (total, start_after) in last.items():
            messwerte = registers.get(direction, [])
            self._record_datapoint(zaehlpunkt, latest_period_end(messwerte))

            statistics: list[StatisticData] = []
            for start, kwh in bucket_hourly(messwerte):
                if start_after is not None and start <= start_after:
                    continue
                total += kwh
                statistics.append(StatisticData(start=start, state=kwh, sum=total))

            if statistics:
                async_add_external_statistics(
                    self.hass, self._energy_metadata(zaehlpunkt, direction), statistics
                )

    async def _import_cost_statistics(self, zaehlpunkt: str) -> None:
        price_entity = self.entry.options.get(CONF_PRICE_ENTITY)
        if not price_entity:
            return

        try:
            metadata = self._cost_metadata(zaehlpunkt)
            total, start_after = await self._last_sum(metadata["statistic_id"])
            window_start = start_after or (
                datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)
            )
            von = window_start.strftime("%Y-%m-%d")
            bis = datetime.now().strftime("%Y-%m-%d")

            registers = await self.hass.async_add_executor_job(
                self._fetch_quarter_hours, zaehlpunkt, von, bis
            )
            energy_buckets = bucket_hourly(registers.get(Direction.CONSUMPTION, []))
            price_map = await self._build_price_map(
                price_entity, window_start, datetime.now(timezone.utc)
            )

            rows = compute_hourly_cost(
                energy_buckets, price_map, start_after=start_after, starting_total=total
            )
            _LOGGER.debug(
                "cost(update) %s: energy_hours=%d price_hours=%d rows=%d entity=%s",
                mask_zaehlpunkt(zaehlpunkt),
                len(energy_buckets),
                len(price_map),
                len(rows),
                price_entity,
            )
            if rows:
                stats = [StatisticData(start=h, state=c, sum=s) for h, c, s in rows]
                async_add_external_statistics(self.hass, metadata, stats)
        except WNAPIRateLimitError:
            # Do not carry on with the next meter.
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Cost import failed for %s", mask_zaehlpunkt(zaehlpunkt))

    # --- full history (on-demand service) ---

    async def async_import_full_history(self) -> None:
        """Re-import the full available history (API default ~3 years) from
        scratch, overwriting existing statistics with a clean cumulative sum."""
        for zaehlpunkt in list(self.data):
            _LOGGER.info("Importing full history for %s", mask_zaehlpunkt(zaehlpunkt))
            registers = await self.hass.async_add_executor_job(
                partial(self._fetch_quarter_hours, zaehlpunkt, paginate=True)
            )
            for direction, messwerte in registers.items():
                buckets = bucket_hourly(messwerte)
                total = 0.0
                energy_stats: list[StatisticData] = []
                for start, kwh in buckets:
                    total += kwh
                    energy_stats.append(
                        StatisticData(start=start, state=kwh, sum=total)
                    )
                async_add_external_statistics(
                    self.hass,
                    self._energy_metadata(zaehlpunkt, direction),
                    energy_stats,
                )
                if direction is Direction.CONSUMPTION:
                    await self._import_full_cost(zaehlpunkt, buckets)
            _LOGGER.info(
                "Full history import done for %s", mask_zaehlpunkt(zaehlpunkt)
            )

    async def _import_full_cost(
        self, zaehlpunkt: str, buckets: list[tuple[datetime, float]]
    ) -> None:
        price_entity = self.entry.options.get(CONF_PRICE_ENTITY)
        if not price_entity:
            return
        try:
            price_map = await self._build_price_map(
                price_entity, buckets[0][0], datetime.now(timezone.utc)
            )
            rows = compute_hourly_cost(buckets, price_map, starting_total=0.0)
            _LOGGER.debug(
                "cost(full) %s: energy_hours=%d price_hours=%d rows=%d entity=%s",
                mask_zaehlpunkt(zaehlpunkt),
                len(buckets),
                len(price_map),
                len(rows),
                price_entity,
            )
            if rows:
                stats = [StatisticData(start=h, state=c, sum=s) for h, c, s in rows]
                async_add_external_statistics(
                    self.hass, self._cost_metadata(zaehlpunkt), stats
                )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Full-history cost import failed for %s", mask_zaehlpunkt(zaehlpunkt)
            )

    # --- price lookup ---

    async def _build_price_map(
        self, price_entity: str, start_dt: datetime, end_dt: datetime
    ) -> dict[datetime, float]:
        """Hour-start (UTC) -> price/kWh, from the price entity's hourly stats,
        overlaid with its live forecast attribute for the most recent hours."""
        prices: dict[datetime, float] = {}

        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start_dt,
            end_dt,
            {price_entity},
            "hour",
            None,
            {"mean"},
        )
        for row in stats.get(price_entity, []):
            if row.get("mean") is None:
                continue
            raw = row["start"]
            start = (
                raw
                if isinstance(raw, datetime)
                else datetime.fromtimestamp(raw, tz=timezone.utc)
            )
            hour = start.replace(minute=0, second=0, microsecond=0)
            prices[hour] = row["mean"]

        state = self.hass.states.get(price_entity)
        if state:
            prices.update(parse_price_data(state.attributes.get("data") or []))
        return prices
