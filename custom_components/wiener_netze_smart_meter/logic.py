from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from enum import StrEnum

LOOKBACK_DAYS = 5

# Slots closer than this are skipped: Home Assistant's timer can fire up to a
# second early, which would otherwise fetch twice for the same slot.
MIN_FETCH_GAP = timedelta(minutes=1)


class Direction(StrEnum):
    CONSUMPTION = "consumption"
    FEED_IN = "feed_in"


INTERVAL_REGISTERS = {
    "1-1:1.9.0": Direction.CONSUMPTION,
    "1-1:2.9.0": Direction.FEED_IN,
}
COUNTER_REGISTERS = {
    "1-1:1.8.0": Direction.CONSUMPTION,
    "1-1:2.8.0": Direction.FEED_IN,
}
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


def mask_zaehlpunkt(zaehlpunkt: str) -> str:
    """Shorten a Zaehlpunkt for log messages, which users post publicly."""
    return f"***{zaehlpunkt[-4:]}"


def parse_api_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc
    )


def latest_period_end(messwerte: list[dict]) -> datetime | None:
    """End (UTC) of the most recent measurement period."""
    return max((parse_api_time(m["zeitBis"]) for m in messwerte), default=None)


def next_fetch_time(now: datetime, first: time, interval_hours: int) -> datetime:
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
    return min(slot for slot in slots if slot > earliest)


def split_registers(data: dict | None, wertetyp: str) -> dict[Direction, list[dict]]:
    """Values per direction. Unknown and empty registers are left out."""
    result: dict[Direction, list[dict]] = {}
    for zaehlwerk in (data or {}).get("zaehlwerke") or []:
        direction = REGISTERS[wertetyp].get(zaehlwerk.get("obisCode"))
        messwerte = zaehlwerk.get("messwerte")
        if direction and messwerte:
            result.setdefault(direction, []).extend(messwerte)
    return result


def describe_registers(data: dict | None, wertetyp: str) -> list[dict]:
    """Summary of the registers in a response, without any readings."""
    return [
        {
            "obis_code": zaehlwerk.get("obisCode"),
            "unit": zaehlwerk.get("einheit"),
            "values": len(zaehlwerk.get("messwerte") or []),
            "used_as": REGISTERS[wertetyp].get(zaehlwerk.get("obisCode")),
        }
        for zaehlwerk in (data or {}).get("zaehlwerke") or []
    ]


def lookback_dates(now: datetime) -> tuple[str, str]:
    """Date range in which to look for the latest daily values."""
    von = now - timedelta(days=LOOKBACK_DAYS)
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


def parse_price_data(data: list[dict]) -> dict[datetime, float]:
    """Map hour-start (UTC) -> price_per_kwh from an EPEX Spot 'data' attribute."""
    prices: dict[datetime, float] = {}
    for entry in data or []:
        start = datetime.fromisoformat(entry["start_time"]).astimezone(timezone.utc)
        hour = start.replace(minute=0, second=0, microsecond=0)
        prices[hour] = float(entry["price_per_kwh"])
    return prices


def compute_hourly_cost(
    energy_buckets: list[tuple[datetime, float]],
    price_map: dict[datetime, float],
    *,
    start_after: datetime | None = None,
    starting_total: float = 0.0,
) -> list[tuple[datetime, float, float]]:
    """Return (hour_utc, hour_cost, cumulative_cost) for each priced energy hour.

    energy_buckets are (hour_utc, kWh); price_map is {hour_utc: currency_per_kwh}.
    Hours at or before start_after, or with no known price, are skipped.
    """
    total = starting_total
    out: list[tuple[datetime, float, float]] = []
    for hour, kwh in energy_buckets:
        if start_after is not None and hour <= start_after:
            continue
        price = price_map.get(hour)
        if price is None:
            # ponytail: no retro-fill of skipped hours; EPEX prices are known
            # day-ahead so a priced hour is essentially always available by the
            # time the (1-2 day lagged) energy arrives.
            continue
        cost = kwh * price
        total += cost
        out.append((hour, cost, total))
    return out
