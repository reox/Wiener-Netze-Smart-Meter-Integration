# SPDX-FileCopyrightText: 2026 Jonas Kruse
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from homeassistant.components import persistent_notification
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
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    WNAPIAuthenticationError,
    WNAPIClient,
    WNAPIConnectionError,
    WNAPIError,
    WNAPIRateLimitError,
    WNAPIRequestError,
)
from .const import (
    BACKFILL_DAYS,
    CONF_DELETE_EXISTING,
    CONF_FIRST_FETCH_TIME,
    CONF_IMPORT_FROM,
    CONF_PRICE_ENTITY,
    CONF_UPDATE_INTERVAL,
    COST_CURRENCY,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    HISTORY_CHUNK_DAYS,
    HISTORY_DAYS,
    MISMATCH_WARNING_DAYS,
    RATE_LIMIT_SETUP_RETRY_SECONDS,
    RECHECK_DAYS,
)
from .logic import (
    Direction,
    FetchStatus,
    HourlyPower,
    MeterCounter,
    MeterReading,
    PeakPower,
    bucket_hourly,
    describe_registers,
    first_period_start,
    has_all_quarter_hours,
    history_chunks,
    hourly_cost,
    hourly_power,
    latest_daily_peak,
    latest_daily_reading,
    latest_meter_counter,
    latest_period_end,
    lookback_dates,
    mask_zaehlpunkt,
    measured_only,
    merge_statistics,
    mismatched_days,
    next_fetch_time,
    parse_price_data,
    rebuild_statistics,
    split_registers,
)

_LOGGER = logging.getLogger(__name__)

# Direction -> suffix of the statistic ID and of the display name.
ENERGY_STATISTICS = {
    Direction.CONSUMPTION: ("hourly_energy", "hourly energy"),
    Direction.FEED_IN: ("hourly_feed_in", "hourly feed-in"),
}
POWER_STATISTICS = {
    Direction.CONSUMPTION: ("hourly_power", "hourly power"),
    Direction.FEED_IN: ("hourly_feed_in_power", "hourly feed-in power"),
}

# Zaehlpunkt -> direction -> latest daily value
type DailyReadings = dict[str, dict[Direction, MeterReading]]


def earliest_import_start() -> date:
    return dt_util.now().date() - timedelta(days=HISTORY_DAYS)


@dataclass
class FetchResult:
    """Outcome of the fetches of one meter."""

    # Why the latest fetch failed, or None if it did not.
    failure: FetchStatus | None = None
    last_success: datetime | None = None
    # Whether the latest successful fetch had everything of the day before.
    complete: bool = False
    # The latest error, kept after recovering.
    last_error: str | None = None
    last_error_code: int | None = None
    last_error_time: datetime | None = None


def _fetch_status(err: WNAPIError) -> FetchStatus:
    if isinstance(err, WNAPIAuthenticationError):
        return FetchStatus.CREDENTIALS_REJECTED
    if isinstance(err, WNAPIRateLimitError):
        return FetchStatus.RATE_LIMITED
    if isinstance(err, WNAPIConnectionError):
        return FetchStatus.NO_CONNECTION
    return FetchStatus.API_ERROR


def _affects_all_meters(err: Exception) -> bool:
    """Whether requests for other meters are pointless, or would do harm."""
    return isinstance(err, (WNAPIRateLimitError, WNAPIConnectionError)) or (
        isinstance(err, WNAPIError) and err.status == 401
    )


def _as_api_error(err: Exception) -> WNAPIError:
    """Log anything unexpected, most likely a response with unknown content."""
    if isinstance(err, WNAPIError):
        return err
    _LOGGER.error("Unexpected error while processing the data", exc_info=err)
    return WNAPIRequestError(f"Unexpected error ({type(err).__name__}), see the log")


def _row_start(row: dict) -> datetime:
    start = row["start"]
    if isinstance(start, datetime):
        return start
    return datetime.fromtimestamp(start, tz=timezone.utc)


class WNSmartMeterCoordinator(DataUpdateCoordinator[DailyReadings]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: WNAPIClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
        )
        self.client = client
        self.entry = entry
        self.last_fetch_attempt: datetime | None = None
        # Zaehlpunkt -> outcome of its fetches.
        self.fetch_results: defaultdict[str, FetchResult] = defaultdict(FetchResult)
        # The API gets one request at a time, also while importing older data.
        self._api_lock = asyncio.Lock()
        # Zaehlpunkt -> end of the newest measurement period received so far.
        self.last_datapoint: dict[str, datetime] = {}
        # Zaehlpunkt -> latest known counter, kept when fetching it fails.
        self.meter_counters: dict[str, dict[Direction, MeterCounter]] = {}
        # Zaehlpunkt -> highest quarter-hour of the latest day.
        self.daily_peaks: dict[str, dict[Direction, PeakPower]] = {}
        # Zaehlpunkt -> (value type, direction) of every register seen so far.
        self._registers_seen: dict[str, set[tuple[str, Direction]]] = {}
        # Zaehlpunkt -> anonymous description for the diagnostics download.
        self.meter_info: dict[str, dict] = {}
        self._log_names: dict[str, str] = {}
        self._reported_registers: set[tuple[str, str, str | None, str | None]] = (
            set()
        )
        # Zaehlpunkt -> daily counters from the current fetch, to check against.
        self._counter_values: dict[str, dict[Direction, list[dict]]] = {}
        self._reported_days: set[tuple[str, Direction, datetime]] = set()
        # Statistics are read, changed and written back: one task at a time.
        self._statistics_lock = asyncio.Lock()
        # IDs of statistics that the recorder may not have written yet.
        self._queued_statistics: set[str] = set()
        # Zaehlpunkte on the account according to the latest answer.
        self.meters: list[str] = []
        # All Zaehlpunkte seen so far, even ones with no reading yet.
        # Sensors are created from this (not self.data) so a listener always
        # registers; otherwise HA never schedules the periodic refresh after
        # a fetch that finds no reading yet (e.g. a brand new meter).
        self.known_zaehlpunkte: set[str] = set()
        # The latest import of older data, and its progress from 0 to 1.
        self.import_task: asyncio.Task[bool] | None = None
        self.import_progress = 0.0
        # Midnight until which there is nothing new to fetch, if the data of
        # yesterday is complete.
        self._complete_until: datetime | None = None
        self._update_schedule()

    def _update_schedule(self) -> None:
        """Set the delay HA waits before the next refresh."""
        # The number selector stores floats.
        hours = int(
            self.entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_HOURS)
        )
        first = dt_util.parse_time(self.entry.options.get(CONF_FIRST_FETCH_TIME) or "")
        complete_until = self._complete_until
        if first is None:
            interval = timedelta(hours=hours)
            self.update_interval = interval
            while complete_until and dt_util.utcnow() + self.update_interval < complete_until:
                self.update_interval += interval
            return
        if complete_until:
            # Continue with the first fetch of the next day.
            hours = 24
        now = dt_util.now()
        self.update_interval = next_fetch_time(now, first, hours, complete_until) - now

    def log_name(self, zaehlpunkt: str) -> str:
        """Name of a meter in log messages, which must not contain its number."""
        if zaehlpunkt not in self._log_names:
            masked = mask_zaehlpunkt(zaehlpunkt)
            same = [z for z in self._log_names if mask_zaehlpunkt(z) == masked]
            self._log_names[zaehlpunkt] = (
                f"{masked} ({len(same) + 1})" if same else masked
            )
        return self._log_names[zaehlpunkt]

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
            key = (zaehlpunkt, wertetyp, register["obis_code"], register["unit"])
            if register["used_as"] is None and key not in self._reported_registers:
                self._reported_registers.add(key)
                _LOGGER.warning(
                    "Ignoring unknown register %s with unit %s in the %s values of %s",
                    register["obis_code"],
                    register["unit"],
                    wertetyp,
                    self.log_name(zaehlpunkt),
                )

        registers = split_registers(data, wertetyp)
        self._registers_seen.setdefault(zaehlpunkt, set()).update(
            (wertetyp, direction) for direction in registers
        )
        return registers

    def _fetch_quarter_hours(
        self, zaehlpunkt: str, von: str, bis: str
    ) -> dict[Direction, list[dict]]:
        data = self.client.get_quarter_hour_values(zaehlpunkt, von, bis)
        return self._split_registers(zaehlpunkt, "QUARTER_HOUR", data)

    async def _async_update_data(self) -> DailyReadings:
        self.last_fetch_attempt = dt_util.utcnow()
        self._complete_until = None
        # HA does not notify listeners about repeated failures, so publish the
        # attempt now rather than relying on the outcome.
        self.async_update_listeners()
        try:
            data = await self._async_fetch_and_import()
        except Exception as err:
            error = _as_api_error(err)
            self._record_failure(error, self.known_zaehlpunkte)
            # As above: HA would not publish that the reason has changed.
            self.async_update_listeners()
            raise self._update_error(error) from err
        finally:
            # HA schedules the next refresh right after this returns or raises.
            self._update_schedule()
        for flow in list(self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
            # The credentials work again.
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        return data

    def _update_error(self, err: WNAPIError) -> Exception:
        if isinstance(err, WNAPIAuthenticationError):
            if self.data is None:
                # HA asks for new credentials and does not retry the setup.
                return ConfigEntryAuthFailed(str(err))
            # Ask here, as HA would stop fetching with the exception above. The next
            # scheduled fetch tries again, in case the problem is only temporary.
            self.entry.async_start_reauth(self.hass)
            return ConfigEntryError(str(err))
        if isinstance(err, WNAPIRateLimitError) and self.data is None:
            return UpdateFailed(str(err), retry_after=RATE_LIMIT_SETUP_RETRY_SECONDS)
        return UpdateFailed(str(err))

    def _record_failure(self, err: WNAPIError, meters: Iterable[str]) -> None:
        for zaehlpunkt in meters:
            result = self.fetch_results[zaehlpunkt]
            result.failure = _fetch_status(err)
            result.last_error = str(err)
            result.last_error_code = err.status
            result.last_error_time = self.last_fetch_attempt

    def fetch_status(self, zaehlpunkt: str) -> FetchStatus | None:
        """Result of the latest fetch, as of that fetch."""
        result = self.fetch_results[zaehlpunkt]
        if result.failure is not None or result.last_success is None:
            return result.failure
        if result.complete:
            return FetchStatus.UP_TO_DATE
        # The API publishes the values of a day one after the other.
        midnight = dt_util.start_of_local_day(dt_util.as_local(result.last_success))
        newest = [
            counter.as_of for counter in self.meter_counters.get(zaehlpunkt, {}).values()
        ]
        if zaehlpunkt in self.last_datapoint:
            newest.append(self.last_datapoint[zaehlpunkt])
        if any(end >= midnight for end in newest):
            return FetchStatus.PARTIAL_DATA
        return FetchStatus.WAITING_FOR_DATA

    async def _call_api[*Ts, T](self, call: Callable[[*Ts], T], *args: *Ts) -> T:
        async with self._api_lock:
            return await self.hass.async_add_executor_job(call, *args)

    async def _async_fetch_and_import(self) -> DailyReadings:
        self.meters = await self._call_api(self._fetch_meters)
        if not self.meters:
            raise WNAPIRequestError("The API returned no meters", 200)
        self._record_failure(
            WNAPIRequestError("The API no longer lists this meter", 200),
            self.known_zaehlpunkte.difference(self.meters),
        )
        self.known_zaehlpunkte.update(self.meters)

        data: DailyReadings = {}
        errors: list[WNAPIError] = []
        complete = True
        for zaehlpunkt in self.meters:
            result = self.fetch_results[zaehlpunkt]
            try:
                readings = await self._call_api(self._fetch_meter, zaehlpunkt)
                for reading in readings.values():
                    self._record_datapoint(zaehlpunkt, reading.period_end)
                registers = {}
                if readings:
                    registers = await self._import_statistics(
                        zaehlpunkt, list(readings)
                    )
                result.complete = self._is_complete(zaehlpunkt, readings, registers)
                complete &= result.complete
            except Exception as err:
                if _affects_all_meters(err):
                    raise
                # Do not let one meter hold up the others.
                error = _as_api_error(err)
                errors.append(error)
                if result.failure is None:
                    _LOGGER.warning(
                        "Could not fetch the data of %s: %s",
                        self.log_name(zaehlpunkt),
                        error,
                    )
                self._record_failure(error, [zaehlpunkt])
                continue
            result.failure = None
            result.last_success = self.last_fetch_attempt
            if readings:
                data[zaehlpunkt] = readings
        if len(errors) == len(self.meters):
            raise errors[0]
        if complete and not errors:
            self._complete_until = dt_util.start_of_local_day(
                dt_util.as_local(self.last_fetch_attempt).date() + timedelta(days=1)
            )
        return data

    def _is_complete(
        self,
        zaehlpunkt: str,
        readings: dict[Direction, MeterReading],
        registers: dict[Direction, list[dict]],
    ) -> bool:
        """Whether everything of yesterday has arrived."""
        day = dt_util.as_local(self.last_fetch_attempt).date()
        today = dt_util.start_of_local_day(day)
        yesterday = dt_util.start_of_local_day(day - timedelta(days=1))
        # Missing if fetching them failed.
        counters = self._counter_values.get(zaehlpunkt)
        return (
            bool(readings)
            and counters is not None
            and all(reading.period_end >= today for reading in readings.values())
            and all(
                latest_meter_counter(messwerte).as_of >= today
                for messwerte in counters.values()
            )
            and all(
                has_all_quarter_hours(registers.get(direction, []), yesterday, today)
                for direction in readings
            )
        )

    def _fetch_meters(self) -> list[str]:
        anlagen = self.client.get_anlagendaten() or []
        if isinstance(anlagen, dict):
            anlagen = [anlagen]

        meters: list[str] = []
        for anlage in anlagen:
            zaehlpunkt = anlage.get("zaehlpunktnummer")
            if not zaehlpunkt or zaehlpunkt in meters:
                continue
            meters.append(zaehlpunkt)
            # Number similar meters in the order of the list.
            self.log_name(zaehlpunkt)
            installation = anlage.get("anlage") or {}
            self.meter_info.setdefault(zaehlpunkt, {}).update(
                energy_type=installation.get("sparte"),
                installation_type=installation.get("typ"),
                granularity=(anlage.get("idex") or {}).get("granularity"),
            )
        return meters

    def _fetch_meter(self, zaehlpunkt: str) -> dict[Direction, MeterReading]:
        von, bis = lookback_dates(dt_util.now())
        registers = self._split_registers(
            zaehlpunkt, "DAY", self.client.get_daily_values(zaehlpunkt, von, bis)
        )
        self._fetch_meter_counters(zaehlpunkt)
        return {
            direction: latest_daily_reading(messwerte)
            for direction, messwerte in registers.items()
        }

    async def _download(
        self,
        zaehlpunkt: str,
        von: date,
        bis: date,
        on_progress: Callable[[float], None] | None = None,
    ) -> dict[Direction, list[dict]]:
        """Quarter-hour values from von up to, not including, bis."""
        registers: dict[Direction, list[dict]] = {}
        chunks = history_chunks(von, bis, HISTORY_CHUNK_DAYS)
        for number, (start, end) in enumerate(chunks):
            if on_progress:
                on_progress(number / len(chunks))
            chunk = await self._call_api(
                self._fetch_quarter_hours,
                zaehlpunkt,
                start.isoformat(),
                end.isoformat(),
            )
            for direction, messwerte in chunk.items():
                registers[direction] = messwerte + registers.get(direction, [])
        return registers

    def _fetch_meter_counters(self, zaehlpunkt: str) -> None:
        self._counter_values.pop(zaehlpunkt, None)
        von, bis = lookback_dates(dt_util.now(), RECHECK_DAYS)
        try:
            data = self.client.get_meter_readings(zaehlpunkt, von, bis)
        except WNAPIError as err:
            if isinstance(err, WNAPIRateLimitError) or err.status == 401:
                raise
            # Not essential, so do not hold up the statistics.
            _LOGGER.warning(
                "Could not fetch the meter reading for %s: %s",
                self.log_name(zaehlpunkt),
                err,
            )
            return
        counters = self.meter_counters.setdefault(zaehlpunkt, {})
        registers = self._split_registers(zaehlpunkt, "METER_READ", data)
        self._counter_values[zaehlpunkt] = registers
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

    def _power_metadata(
        self, zaehlpunkt: str, direction: Direction
    ) -> StatisticMetaData:
        id_suffix, name_suffix = POWER_STATISTICS[direction]
        return StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=f"Smart meter {zaehlpunkt[-6:]} {name_suffix}",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:{zaehlpunkt.lower()}_{id_suffix}",
            unit_of_measurement=UnitOfPower.KILO_WATT,
            unit_class=PowerConverter.UNIT_CLASS,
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
            return row["sum"], _row_start(row)
        return 0.0, None

    async def _merge_statistics(
        self,
        metadata: StatisticMetaData,
        values: list[tuple[datetime, float]],
        recalculated: set[datetime] | None = None,
    ) -> set[datetime]:
        """Add new hours and correct changed ones, returning the latter.

        If recalculated is given, stored hours not in it are left alone.
        """
        if not values:
            return set()
        statistic_id = metadata["statistic_id"]
        async with self._statistics_lock:
            stored = await self._stored_statistics(statistic_id, values[0][0])
            if recalculated is not None:
                values = [
                    (hour, value)
                    for hour, value in values
                    if hour not in stored or hour in recalculated
                ]
            previous_sum = 0.0 if stored else (await self._last_sum(statistic_id))[0]
            rows, revised = merge_statistics(stored, values, previous_sum)
            self._write_statistics(metadata, rows)
        return revised

    async def _stored_statistics(
        self, statistic_id: str, start: datetime
    ) -> dict[datetime, tuple[float | None, float]]:
        """Stored hours from start on. Call this with the lock held."""
        recorder = get_instance(self.hass)
        if statistic_id in self._queued_statistics:
            await recorder.async_block_till_done()
            self._queued_statistics.discard(statistic_id)

        result = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return {
            _row_start(row): (row.get("state"), row["sum"])
            for row in result.get(statistic_id, [])
            if row.get("sum") is not None
        }

    def _write_statistics(
        self,
        metadata: StatisticMetaData,
        rows: list[tuple[datetime, float | None, float]],
    ) -> None:
        if not rows:
            return
        self._queued_statistics.add(metadata["statistic_id"])
        async_add_external_statistics(
            self.hass,
            metadata,
            [StatisticData(start=start, state=v, sum=s) for start, v, s in rows],
        )

    def _write_power(
        self, zaehlpunkt: str, direction: Direction, power: list[HourlyPower]
    ) -> None:
        """Add or replace hours. Without sums, no other hour depends on them."""
        if not power:
            return
        async_add_external_statistics(
            self.hass,
            self._power_metadata(zaehlpunkt, direction),
            [
                StatisticData(start=p.start, mean=p.mean, min=p.min, max=p.max)
                for p in power
            ],
        )

    # --- incremental imports (every update) ---

    async def _import_statistics(
        self, zaehlpunkt: str, directions: list[Direction]
    ) -> dict[Direction, list[dict]]:
        """Update the statistics. Returns the quarter-hour values used for that."""
        with_cost = bool(
            self.entry.options.get(CONF_PRICE_ENTITY)
            and Direction.CONSUMPTION in directions
        )
        metadata = {
            direction: self._energy_metadata(zaehlpunkt, direction)
            for direction in directions
        }
        statistic_ids = [data["statistic_id"] for data in metadata.values()]

        # Fetched together, reaching back as far as any statistic needs.
        today = dt_util.start_of_local_day()
        backfill = today - timedelta(days=BACKFILL_DAYS)
        von = today - timedelta(days=RECHECK_DAYS)
        for statistic_id in statistic_ids:
            _, last_start = await self._last_sum(statistic_id)
            von = min(von, last_start or backfill)
        if with_cost:
            # Not further back than this: without prices, costs never catch up.
            _, last_start = await self._last_sum(
                self._cost_metadata(zaehlpunkt)["statistic_id"]
            )
            von = min(von, max(last_start or backfill, backfill))
        registers = await self._download(
            zaehlpunkt,
            max(dt_util.as_local(von).date(), earliest_import_start()),
            today.date(),
        )

        for direction in directions:
            messwerte = registers.get(direction, [])
            self._record_datapoint(zaehlpunkt, latest_period_end(messwerte))
            energy = bucket_hourly(messwerte)
            revised = await self._merge_statistics(metadata[direction], energy)
            if revised:
                _LOGGER.info(
                    "Corrected %d hours of %s for %s",
                    len(revised),
                    direction,
                    self.log_name(zaehlpunkt),
                )
            self._write_power(zaehlpunkt, direction, hourly_power(messwerte))
            if peak := latest_daily_peak(messwerte, dt_util.get_default_time_zone()):
                self.daily_peaks.setdefault(zaehlpunkt, {})[direction] = peak
            if with_cost and direction is Direction.CONSUMPTION and energy:
                await self._import_cost(zaehlpunkt, energy, revised)
        self._check_days(zaehlpunkt, registers)
        return registers

    async def _import_cost(
        self,
        zaehlpunkt: str,
        energy: list[tuple[datetime, float]],
        revised: set[datetime],
    ) -> None:
        try:
            costs = await self._calculate_cost(zaehlpunkt, energy)
            # Only touch stored costs if the energy changed: the price sensor may
            # report slightly different prices later, or be a different one.
            await self._merge_statistics(
                self._cost_metadata(zaehlpunkt), costs, recalculated=revised
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Cost import failed for %s", self.log_name(zaehlpunkt))

    async def _calculate_cost(
        self, zaehlpunkt: str, energy: list[tuple[datetime, float]]
    ) -> list[tuple[datetime, float]]:
        price_entity = self.entry.options[CONF_PRICE_ENTITY]
        price_map = await self._build_price_map(
            price_entity, energy[0][0], datetime.now(timezone.utc)
        )
        costs = hourly_cost(energy, price_map)
        _LOGGER.debug(
            "cost %s: energy_hours=%d price_hours=%d priced=%d entity=%s",
            self.log_name(zaehlpunkt),
            len(energy),
            len(price_map),
            len(costs),
            price_entity,
        )
        return costs

    def _check_days(
        self, zaehlpunkt: str, registers: dict[Direction, list[dict]]
    ) -> None:
        """Compare the quarter-hour values with the meter readings, per day."""
        result: dict[str, dict[str, int]] = {}
        settled = dt_util.start_of_local_day() - timedelta(days=MISMATCH_WARNING_DAYS)
        for direction, counters in self._counter_values.get(zaehlpunkt, {}).items():
            messwerte = registers.get(direction)
            # An estimated reading only shifts energy between the days next to
            # it, so compare across it instead.
            counters = measured_only(counters)
            if not messwerte or len(counters) < 2:
                continue
            days = mismatched_days(counters, messwerte)
            result[direction] = {
                "compared": len(counters) - 1,
                "mismatched": len(days),
            }
            for day in days:
                key = (zaehlpunkt, direction, day)
                if day >= settled or key in self._reported_days:
                    continue
                self._reported_days.add(key)
                _LOGGER.warning(
                    "The %s of %s on %s does not add up to the meter readings."
                    " Values may be missing or estimated; they are updated if the"
                    " API provides better ones within %d days",
                    direction,
                    self.log_name(zaehlpunkt),
                    dt_util.as_local(day).date(),
                    RECHECK_DAYS,
                )
        self.meter_info[zaehlpunkt]["days"] = result

    # --- import of older data ---

    @property
    def import_running(self) -> bool:
        return self.import_task is not None and not self.import_task.done()

    @callback
    def async_start_import(
        self, von: date, *, delete_existing: bool = False
    ) -> asyncio.Task[bool]:
        """Import all data since von in the background, unless already importing.

        With delete_existing, all statistics are deleted once the new data has been
        downloaded, including those before von.

        The task returns whether it succeeded. It is cancelled when the entry is
        unloaded, and started again when the entry is loaded the next time.
        """
        if not self.import_running:
            self.import_progress = 0.0
            self._remember_import(
                {
                    CONF_IMPORT_FROM: von.isoformat(),
                    CONF_DELETE_EXISTING: delete_existing,
                }
            )
            self.import_task = self.entry.async_create_background_task(
                self.hass,
                self._async_import(von, delete_existing),
                f"{DOMAIN} history import",
            )
        return self.import_task

    def _remember_import(self, request: dict[str, str | bool]) -> None:
        data = {
            key: value
            for key, value in self.entry.data.items()
            if key not in (CONF_IMPORT_FROM, CONF_DELETE_EXISTING)
        }
        self.hass.config_entries.async_update_entry(self.entry, data=data | request)

    async def _async_import(self, von: date, delete_existing: bool) -> bool:
        error: str | None = None
        try:
            await self._import_history(von, delete_existing)
        except WNAPIError as err:
            error = str(err)
            _LOGGER.error("The import of older data failed: %s", error)
        except Exception:  # noqa: BLE001
            error = "unexpected error, see the log"
            _LOGGER.exception("The import of older data failed")
        # Not reached if cancelled. Do not repeat a failed import by itself, as
        # it makes many requests.
        self._remember_import({})
        if error:
            persistent_notification.async_create(
                self.hass,
                f"The import of older data failed: {error}. You can start it again"
                " in the Configure dialog of the integration.",
                title="Wiener Netze Smart Meter",
                notification_id=f"{DOMAIN}_import",
            )
        return error is None

    async def _import_history(self, von: date, delete_existing: bool = False) -> None:
        meters = self.meters
        imported = False
        errors: list[str] = []
        for index, zaehlpunkt in enumerate(meters):
            name = self.log_name(zaehlpunkt)

            def _on_progress(part: float, index: int = index) -> None:
                self.import_progress = (index + part) / len(meters)

            _on_progress(0)
            try:
                if await self._import_meter(
                    zaehlpunkt, von, delete_existing, _on_progress
                ):
                    imported = True
                    _LOGGER.info("Imported older data of %s", name)
                else:
                    _LOGGER.warning("There is no data of %s since %s", name, von)
            except Exception as err:
                if _affects_all_meters(err):
                    raise
                errors.append(f"{name}: {_as_api_error(err)}")
        # Only done, and forgotten, once the recorder has stored everything.
        await get_instance(self.hass).async_block_till_done()
        if errors:
            raise WNAPIRequestError(", ".join(errors))
        if not imported:
            raise WNAPIRequestError(f"There is no data since {von}")
        self.import_progress = 1.0

    async def _import_meter(
        self,
        zaehlpunkt: str,
        von: date,
        delete_existing: bool,
        on_progress: Callable[[float], None],
    ) -> bool:
        """Import one meter. Returns whether there was any data."""
        _LOGGER.info("Importing older data of %s", self.log_name(zaehlpunkt))
        today = dt_util.now().date()
        # A single request tells where the data starts. Do not look for the end by
        # going back until there is no data, as there can be long gaps.
        start = first_period_start(
            await self._call_api(
                self.client.get_daily_values,
                zaehlpunkt,
                von.isoformat(),
                today.isoformat(),
            )
        )
        if start is None:
            return False
        registers = await self._download(
            zaehlpunkt, max(von, dt_util.as_local(start).date()), today, on_progress
        )
        if not registers:
            return False
        await self._replace_statistics(zaehlpunkt, registers, delete_existing)
        return True

    async def _replace_statistics(
        self,
        zaehlpunkt: str,
        registers: dict[Direction, list[dict]],
        delete_existing: bool,
    ) -> None:
        """Write the values with clean cumulative sums."""
        # Years of data take long enough to block the event loop noticeably.
        energy = {
            direction: await self.hass.async_add_executor_job(bucket_hourly, messwerte)
            for direction, messwerte in registers.items()
        }
        power = {
            direction: await self.hass.async_add_executor_job(hourly_power, messwerte)
            for direction, messwerte in registers.items()
        }
        new = [
            (self._energy_metadata(zaehlpunkt, direction), values)
            for direction, values in energy.items()
        ]
        costs = await self._older_costs(
            zaehlpunkt, energy.get(Direction.CONSUMPTION, [])
        )
        if costs:
            new.append((self._cost_metadata(zaehlpunkt), costs))

        async with self._statistics_lock:
            if delete_existing:
                statistic_ids = [
                    metadata(zaehlpunkt, direction)["statistic_id"]
                    for metadata in (self._energy_metadata, self._power_metadata)
                    for direction in Direction
                ]
                if costs or Direction.CONSUMPTION not in energy:
                    # Otherwise, keep costs that cannot be calculated again.
                    statistic_ids.append(self._cost_metadata(zaehlpunkt)["statistic_id"])
                # The recorder works in order. There is no await before the new
                # statistics are queued, so cancelling cannot separate the two.
                get_instance(self.hass).async_clear_statistics(statistic_ids)
                self._queued_statistics.update(statistic_ids)
                for metadata, values in new:
                    self._write_statistics(metadata, rebuild_statistics({}, values))
            for direction, hours in power.items():
                self._write_power(zaehlpunkt, direction, hours)
            if delete_existing:
                return
            for metadata, values in new:
                stored = await self._stored_statistics(
                    metadata["statistic_id"], datetime.fromtimestamp(0, tz=timezone.utc)
                )
                self._write_statistics(metadata, rebuild_statistics(stored, values))

    async def _older_costs(
        self, zaehlpunkt: str, energy: list[tuple[datetime, float]]
    ) -> list[tuple[datetime, float]]:
        if not energy or not self.entry.options.get(CONF_PRICE_ENTITY):
            return []
        try:
            return await self._calculate_cost(zaehlpunkt, energy)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Could not calculate older costs for %s", self.log_name(zaehlpunkt)
            )
            return []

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
            hour = _row_start(row).replace(minute=0, second=0, microsecond=0)
            prices[hour] = row["mean"]

        state = self.hass.states.get(price_entity)
        if state:
            prices.update(parse_price_data(state.attributes.get("data") or []))
        return prices
