# SPDX-FileCopyrightText: 2026 Jonas Kruse
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from enum import StrEnum
from itertools import pairwise
from statistics import fmean

LOOKBACK_DAYS = 5

# Values closer than this (kWh or currency) are considered equal.
VALUE_TOLERANCE = 1e-6

# Quarter-hour values are whole Wh, so a day's sum can be off by up to 48 Wh.
DAY_TOLERANCE_WH = 100

# Slots closer than this are skipped: Home Assistant's timer can fire up to a
# second early, which would otherwise fetch twice for the same slot.
MIN_FETCH_GAP = timedelta(minutes=1)


class Direction(StrEnum):
    CONSUMPTION = "consumption"
    FEED_IN = "feed_in"


class FetchStatus(StrEnum):
    UP_TO_DATE = "up_to_date"
    PARTIAL_DATA = "partial_data"
    WAITING_FOR_DATA = "waiting_for_data"
    CREDENTIALS_REJECTED = "credentials_rejected"
    RATE_LIMITED = "rate_limited"
    API_ERROR = "api_error"
    NO_CONNECTION = "no_connection"


INTERVAL_REGISTERS = {
    "1-1:1.9.0": Direction.CONSUMPTION,
    "1-1:2.9.0": Direction.FEED_IN,
}
COUNTER_REGISTERS = {
    "1-1:1.8.0": Direction.CONSUMPTION,
    "1-1:2.8.0": Direction.FEED_IN,
}
WATT_HOURS = {"WH": 1, "KWH": 1000}
QUARTERS_PER_HOUR = 4
QUARTER_HOUR = timedelta(minutes=15)
# Value type (wertetyp) -> OBIS codes we understand. Kept separate per type, so
# that a counter is never mistaken for the energy of an interval.
REGISTERS = {
    "QUARTER_HOUR": INTERVAL_REGISTERS,
    "DAY": INTERVAL_REGISTERS,
    "METER_READ": COUNTER_REGISTERS,
}


@dataclass
class MeterReading:
    daily_kwh: float
    reading_date: str
    period_end: datetime


@dataclass
class MeterCounter:
    kwh: float
    as_of: datetime


@dataclass
class PeakPower:
    kw: float
    start: datetime


@dataclass
class HourlyPower:
    """Average power (kW) of the quarter-hours in an hour."""

    start: datetime
    mean: float
    min: float
    max: float


def mask_zaehlpunkt(zaehlpunkt: str) -> str:
    """Shorten a Zaehlpunkt for log messages, which users post publicly.

    It consists of the country (2 characters), the grid operator (6), the postcode
    (5), and the number of the metering point (20).
    """
    return f"{zaehlpunkt[:8]}...{zaehlpunkt[-1:]}"


def parse_api_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc
    )


def latest_period_end(messwerte: list[dict]) -> datetime | None:
    """End (UTC) of the most recent measurement period."""
    return max((parse_api_time(m["zeitBis"]) for m in messwerte), default=None)


def has_all_quarter_hours(messwerte: list[dict], start: datetime, end: datetime) -> bool:
    """Whether there is a value for every quarter-hour from start until end."""
    starts = {parse_api_time(m["zeitVon"]) for m in messwerte}
    # Convert first: subtracting local times ignores DST changes.
    duration = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    return sum(start <= time < end for time in starts) == duration / QUARTER_HOUR


def next_fetch_time(
    now: datetime,
    first: time,
    interval_hours: int,
    not_before: datetime | None = None,
) -> datetime:
    """Next slot (UTC) of a daily schedule starting at local time `first`.

    `now` must be aware, in the local time zone. Slots are first, first +
    interval, ... for 24 hours, then the schedule restarts at `first`, so the
    first fetch stays at the same wall-clock time even across DST changes and
    for intervals that do not divide 24.
    """
    earliest = now.astimezone(timezone.utc) + MIN_FETCH_GAP
    # Wall-clock arithmetic; the zone is only applied to the finished slot.
    slots = (
        (
            datetime.combine(now.date() + timedelta(days=day), first)
            + timedelta(hours=hours)
        )
        .replace(tzinfo=now.tzinfo)
        .astimezone(timezone.utc)
        for day in (-1, 0, 1)
        for hours in range(0, 24, interval_hours)
    )
    return min(
        slot
        for slot in slots
        if slot > earliest and (not_before is None or slot >= not_before)
    )


def _unit_factor(zaehlwerk: dict) -> int | None:
    """Watt-hours per unit, or None if it is not a known unit of energy."""
    return WATT_HOURS.get((zaehlwerk.get("einheit") or "WH").upper())


def _direction(zaehlwerk: dict, wertetyp: str) -> Direction | None:
    if _unit_factor(zaehlwerk) is None:
        return None
    return REGISTERS[wertetyp].get(zaehlwerk.get("obisCode"))


def split_registers(data: dict | None, wertetyp: str) -> dict[Direction, list[dict]]:
    """Values in Wh per direction. Unknown and empty registers are left out."""
    result: dict[Direction, list[dict]] = {}
    for zaehlwerk in (data or {}).get("zaehlwerke") or []:
        direction = _direction(zaehlwerk, wertetyp)
        messwerte = zaehlwerk.get("messwerte")
        if direction and messwerte:
            factor = _unit_factor(zaehlwerk)
            if factor != 1:
                messwerte = [m | {"messwert": m["messwert"] * factor} for m in messwerte]
            result.setdefault(direction, []).extend(messwerte)
    return result


def describe_registers(data: dict | None, wertetyp: str) -> list[dict]:
    """Summary of the registers in a response, without any readings."""
    return [
        {
            "obis_code": zaehlwerk.get("obisCode"),
            "unit": zaehlwerk.get("einheit"),
            "values": len(zaehlwerk.get("messwerte") or []),
            "estimated": sum(
                messwert.get("qualitaet") == "EST"
                for messwert in zaehlwerk.get("messwerte") or []
            ),
            "used_as": _direction(zaehlwerk, wertetyp),
        }
        for zaehlwerk in (data or {}).get("zaehlwerke") or []
    ]


def first_period_start(data: dict | None) -> datetime | None:
    """Start of the oldest value in a response."""
    return min(
        (
            parse_api_time(messwert["zeitVon"])
            for zaehlwerk in (data or {}).get("zaehlwerke") or []
            for messwert in zaehlwerk.get("messwerte") or []
        ),
        default=None,
    )


def lookback_dates(now: datetime, days: int = LOOKBACK_DAYS) -> tuple[str, str]:
    """Date range of the last days, up to and including yesterday."""
    von = now - timedelta(days=days)
    return von.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")


def _latest(messwerte: list[dict]) -> dict:
    return max(messwerte, key=lambda m: parse_api_time(m["zeitBis"]))


def latest_daily_reading(messwerte: list[dict]) -> MeterReading:
    latest = _latest(messwerte)
    return MeterReading(
        daily_kwh=latest["messwert"] / 1000,
        reading_date=latest["zeitBis"][:10],
        period_end=parse_api_time(latest["zeitBis"]),
    )


def latest_meter_counter(messwerte: list[dict]) -> MeterCounter:
    latest = _latest(messwerte)
    return MeterCounter(
        kwh=latest["messwert"] / 1000, as_of=parse_api_time(latest["zeitBis"])
    )


def bucket_hourly(messwerte: list[dict]) -> list[tuple[datetime, float]]:
    """Sum quarter-hour kWh values into (hour_start_utc, kWh) buckets, sorted by time."""
    buckets: dict[datetime, float] = defaultdict(float)
    for m in messwerte:
        start = parse_api_time(m["zeitVon"])
        hour = start.replace(minute=0, second=0, microsecond=0)
        buckets[hour] += m["messwert"] / 1000
    return sorted(buckets.items())


def _average_kw(messwert: dict) -> float:
    """Average power during a quarter-hour value."""
    return messwert["messwert"] * QUARTERS_PER_HOUR / 1000


def hourly_power(messwerte: list[dict]) -> list[HourlyPower]:
    """Power per hour from quarter-hour values, sorted by time."""
    buckets: dict[datetime, list[float]] = defaultdict(list)
    for m in messwerte:
        start = parse_api_time(m["zeitVon"])
        hour = start.replace(minute=0, second=0, microsecond=0)
        buckets[hour].append(_average_kw(m))
    return [
        HourlyPower(hour, fmean(values), min(values), max(values))
        for hour, values in sorted(buckets.items())
    ]


def latest_daily_peak(messwerte: list[dict], time_zone: tzinfo) -> PeakPower | None:
    """The quarter-hour with the highest power on the latest local day."""
    peaks = [PeakPower(_average_kw(m), parse_api_time(m["zeitVon"])) for m in messwerte]
    if not peaks:
        return None

    def _day(peak: PeakPower) -> date:
        return peak.start.astimezone(time_zone).date()

    latest = max(_day(peak) for peak in peaks)
    return max(
        (peak for peak in peaks if _day(peak) == latest), key=lambda peak: peak.kw
    )


def parse_price_data(data: list[dict]) -> dict[datetime, float]:
    """Map hour-start (UTC) -> price_per_kwh from an EPEX Spot 'data' attribute.

    Shorter periods, e.g. quarter-hours, are averaged.
    """
    prices: dict[datetime, list[float]] = defaultdict(list)
    for entry in data or []:
        start = datetime.fromisoformat(entry["start_time"]).astimezone(timezone.utc)
        hour = start.replace(minute=0, second=0, microsecond=0)
        prices[hour].append(float(entry["price_per_kwh"]))
    return {hour: fmean(values) for hour, values in prices.items()}


def history_chunks(start: date, end: date, days: int) -> list[tuple[date, date]]:
    """Split a range into requests, newest first. Ends are exclusive."""
    chunks = []
    while start < end:
        chunk_start = max(end - timedelta(days=days), start)
        chunks.append((chunk_start, end))
        end = chunk_start
    return chunks


def hourly_cost(
    energy: list[tuple[datetime, float]], price_map: dict[datetime, float]
) -> list[tuple[datetime, float]]:
    """(hour_utc, kWh) -> (hour_utc, cost), without hours that have no price."""
    return [
        (hour, kwh * price_map[hour])
        for hour, kwh in energy
        if price_map.get(hour) is not None
    ]


def merge_statistics(
    stored: dict[datetime, tuple[float | None, float]],
    values: list[tuple[datetime, float]],
    previous_sum: float = 0.0,
) -> tuple[list[tuple[datetime, float | None, float]], set[datetime]]:
    """Merge new hourly values into stored statistics.

    stored maps each hour to (value, cumulative sum) and must contain all hours
    from the first new value onwards. previous_sum is the sum before that, only
    needed if nothing is stored.

    Returns the rows (hour, value, sum) to write, and which hours before the end
    of the stored statistics were corrected or filled in. Every row after a
    correction has to be written, since its sum changes too. Stored hours
    without a new value are kept, and so are manual adjustments of the sums.
    """
    new = dict(values)
    total = previous_sum
    if stored:
        first_value, first_sum = stored[min(stored)]
        total = first_sum - (first_value or 0.0)

    rows: list[tuple[datetime, float | None, float]] = []
    revised: set[datetime] = set()
    offset = 0.0
    for hour in sorted(stored.keys() | new.keys()):
        value = new.get(hour)
        if hour in stored:
            old_value, old_sum = stored[hour]
            if (
                value is not None
                and old_value is not None
                and abs(value - old_value) > VALUE_TOLERANCE
            ):
                offset += value - old_value
                revised.add(hour)
            else:
                value = old_value
            total = old_sum + offset
        else:
            offset += value
            total += value
            if stored and hour < max(stored):
                revised.add(hour)
        if rows or revised or hour not in stored:
            rows.append((hour, value, total))
    return rows, revised


def measured_only(messwerte: list[dict]) -> list[dict]:
    """The values that were not estimated."""
    return [m for m in messwerte if m.get("qualitaet") != "EST"]


def rebuild_statistics(
    stored: dict[datetime, tuple[float | None, float]],
    values: list[tuple[datetime, float]],
) -> list[tuple[datetime, float, float]]:
    """Rows (hour, value, sum) that replace all statistics from the first value on.

    The sums continue from the stored hour before that. Stored hours without a
    new value are kept.
    """
    first = values[0][0]
    previous_sum = 0.0
    if earlier := [hour for hour in stored if hour < first]:
        previous_sum = stored[max(earlier)][1]
    kept = {hour: value or 0.0 for hour, (value, _) in stored.items() if hour >= first}
    rows, _ = merge_statistics({}, list((kept | dict(values)).items()), previous_sum)
    return rows


def mismatched_days(counters: list[dict], messwerte: list[dict]) -> list[datetime]:
    """Starts of the days whose values do not add up to the meter readings."""
    readings = sorted((parse_api_time(m["zeitBis"]), m["messwert"]) for m in counters)
    values = [(parse_api_time(m["zeitVon"]), m["messwert"]) for m in messwerte]
    return [
        start
        for (start, before), (end, after) in pairwise(readings)
        # A lower reading means that the meter was replaced.
        if after >= before
        and abs(sum(wh for time, wh in values if start <= time < end) - after + before)
        > DAY_TOLERANCE_WH
    ]
