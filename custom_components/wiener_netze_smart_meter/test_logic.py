from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from logic import (
    Direction,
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


VIENNA = ZoneInfo("Europe/Vienna")


def _utc(y, m, d, h):
    return datetime(y, m, d, h, tzinfo=timezone.utc)


def _register(code, *values, unit="WH"):
    """A synthetic register with one value per day, ending 2026-06-17 onwards."""
    return {
        "obisCode": code,
        "einheit": unit,
        "messwerte": [
            {"messwert": value, "zeitBis": f"2026-06-{17 + n}T22:00:00.000Z"}
            for n, value in enumerate(values)
        ],
    }


def test_split_registers_by_obis_code_not_position():
    feed_in, consumption = _register("1-1:2.9.0", 5), _register("1-1:1.9.0", 7)
    for zaehlwerke in ([feed_in, consumption], [consumption, feed_in]):
        assert split_registers({"zaehlwerke": zaehlwerke}, "DAY") == {
            Direction.CONSUMPTION: consumption["messwerte"],
            Direction.FEED_IN: feed_in["messwerte"],
        }


def test_split_registers_keeps_counters_and_intervals_apart():
    interval = {"zaehlwerke": [_register("1-1:1.9.0", 1), _register("1-1:2.9.0", 1)]}
    counter = {"zaehlwerke": [_register("1-1:1.8.0", 1), _register("1-1:2.8.0", 1)]}
    for wertetyp in ("DAY", "QUARTER_HOUR"):
        assert len(split_registers(interval, wertetyp)) == 2
        assert split_registers(counter, wertetyp) == {}
    assert len(split_registers(counter, "METER_READ")) == 2
    assert split_registers(interval, "METER_READ") == {}


def test_split_registers_ignores_unknown_and_empty():
    data = {
        "zaehlwerke": [
            _register("9-9:9.9.9", 1),
            _register("1-1:2.9.0"),
            {"messwerte": [{"messwert": 1}]},
        ]
    }
    assert split_registers(data, "DAY") == {}
    assert split_registers({"zaehlwerke": []}, "DAY") == {}
    assert split_registers(None, "DAY") == {}


def test_describe_registers_contains_no_readings():
    data = {"zaehlwerke": [_register("1-1:2.9.0", 111, 222), _register("9-9:9.9.9")]}
    assert describe_registers(data, "DAY") == [
        {"obis_code": "1-1:2.9.0", "unit": "WH", "values": 2, "used_as": "feed_in"},
        {"obis_code": "9-9:9.9.9", "unit": "WH", "values": 0, "used_as": None},
    ]
    assert describe_registers(None, "DAY") == []


def test_latest_daily_reading():
    messwerte = _register("1-1:1.9.0", 100, 200)["messwerte"]
    for values in (messwerte, messwerte[::-1]):
        reading = latest_daily_reading(values)
        assert reading.daily_kwh == 0.2
        assert reading.reading_date == "2026-06-18"
        assert reading.period_end == _utc(2026, 6, 18, 22)


def test_lookback_dates():
    assert lookback_dates(datetime(2026, 6, 19)) == ("2026-06-14", "2026-06-19")


def test_bucket_hourly_sums_quarters_into_hours():
    messwerte = [
        {"messwert": 10, "zeitVon": "2026-06-18T08:00:00.000Z"},
        {"messwert": 20, "zeitVon": "2026-06-18T08:15:00.000Z"},
        {"messwert": 30, "zeitVon": "2026-06-18T08:30:00.000Z"},
        {"messwert": 40, "zeitVon": "2026-06-18T08:45:00.000Z"},
        {"messwert": 5, "zeitVon": "2026-06-18T09:00:00.000Z"},
    ]
    buckets = bucket_hourly(messwerte)
    # Wh quarter-hours in, kWh hours out.
    assert [(hour, round(kwh, 6)) for hour, kwh in buckets] == [
        (_utc(2026, 6, 18, 8), 0.1),
        (_utc(2026, 6, 18, 9), 0.005),
    ]


def test_bucket_hourly_empty():
    assert bucket_hourly([]) == []


def test_parse_price_data_to_utc_hours():
    data = [
        {"start_time": "2026-06-19T00:00:00+02:00", "end_time": "x", "price_per_kwh": 0.315624},
        {"start_time": "2026-06-19T01:00:00+02:00", "end_time": "x", "price_per_kwh": 0.30083},
    ]
    prices = parse_price_data(data)
    # 00:00 +02:00 == 22:00 UTC previous day
    assert prices[_utc(2026, 6, 18, 22)] == 0.315624
    assert prices[_utc(2026, 6, 18, 23)] == 0.30083


def test_compute_hourly_cost_multiplies_and_accumulates():
    energy = [(_utc(2026, 6, 18, 8), 1.0), (_utc(2026, 6, 18, 9), 0.5)]
    prices = {_utc(2026, 6, 18, 8): 0.30, _utc(2026, 6, 18, 9): 0.40}
    result = compute_hourly_cost(energy, prices)
    # 1 kWh * 0.30 = 0.30 ; 0.5 kWh * 0.40 = 0.20
    assert result[0] == (_utc(2026, 6, 18, 8), 0.30, 0.30)
    assert round(result[1][1], 4) == 0.20
    assert round(result[1][2], 4) == 0.50


def test_compute_hourly_cost_skips_unpriced_and_respects_start_after():
    energy = [(_utc(2026, 6, 18, 8), 1.0), (_utc(2026, 6, 18, 9), 1.0)]
    prices = {_utc(2026, 6, 18, 9): 0.40}  # hour 8 has no price
    result = compute_hourly_cost(
        energy, prices, start_after=_utc(2026, 6, 18, 7), starting_total=5.0
    )
    assert len(result) == 1
    assert result[0] == (_utc(2026, 6, 18, 9), 0.40, 5.40)

    # start_after excludes hour 9
    assert compute_hourly_cost(energy, prices, start_after=_utc(2026, 6, 18, 9)) == []


def test_latest_meter_counter():
    messwerte = _register("1-1:1.8.0", 12340000, 12345678)["messwerte"]
    counter = latest_meter_counter(messwerte[::-1])
    assert counter.kwh == 12345.678
    assert counter.as_of == _utc(2026, 6, 18, 22)


def test_mask_zaehlpunkt():
    assert mask_zaehlpunkt("AT0000000000000000000000000001234") == "***1234"


def test_latest_period_end():
    messwerte = [
        {"messwert": 1, "zeitBis": "2026-06-18T22:00:00.000Z"},
        {"messwert": 1, "zeitBis": "2026-06-18T21:45:00.000Z"},
    ]
    assert latest_period_end(messwerte) == _utc(2026, 6, 18, 22)
    assert latest_period_end([]) is None


def _next_local(now, first, interval):
    slot = next_fetch_time(now.replace(tzinfo=VIENNA), first, interval)
    return slot.astimezone(VIENNA).replace(tzinfo=None)


def test_next_fetch_time_follows_daily_slots():
    first = time(2, 30)
    day = datetime(2026, 1, 15)
    # Before the first slot of the day, yesterday's schedule still applies.
    assert _next_local(day.replace(hour=1), first, 6) == day.replace(hour=2, minute=30)
    assert _next_local(day.replace(hour=3), first, 6) == day.replace(hour=8, minute=30)
    # After the last slot, continue with the first one of the next day.
    assert _next_local(day.replace(hour=21), first, 6) == datetime(2026, 1, 16, 2, 30)
    assert _next_local(day.replace(hour=3), first, 24) == datetime(2026, 1, 16, 2, 30)


def test_next_fetch_time_carries_slots_past_midnight():
    assert _next_local(datetime(2026, 1, 15, 1), time(20), 6) == datetime(2026, 1, 15, 2)


def test_next_fetch_time_restarts_daily_for_uneven_intervals():
    # 02:30, 12:30, 22:30, then 02:30 again rather than 08:30.
    now = datetime(2026, 1, 15, 23)
    assert _next_local(now, time(2, 30), 10) == datetime(2026, 1, 16, 2, 30)


def test_next_fetch_time_skips_slot_when_timer_fires_early():
    now = datetime(2026, 1, 15, 2, 29, 59)
    assert _next_local(now, time(2, 30), 24) == datetime(2026, 1, 16, 2, 30)


def test_next_fetch_time_across_dst():
    first = time(3, 30)
    # Clocks go forward on 2026-03-29 and back on 2026-10-25.
    for now in (datetime(2026, 3, 28, 4), datetime(2026, 10, 24, 4)):
        expected = now.replace(day=now.day + 1, hour=3, minute=30)
        assert _next_local(now, first, 24) == expected
    # 02:30 does not exist on 2026-03-29: fetch once, at 03:30.
    now = datetime(2026, 3, 28, 4)
    assert _next_local(now, time(2, 30), 24) == datetime(2026, 3, 29, 3, 30)
    # 02:30 happens twice on 2026-10-25: fetch at the first one only.
    after_first = datetime(2026, 10, 25, 2, 31)
    assert _next_local(after_first, time(2, 30), 24) == datetime(2026, 10, 26, 2, 30)


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("ok")
