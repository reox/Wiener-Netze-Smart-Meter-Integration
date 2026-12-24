# SPDX-FileCopyrightText: 2026 Jonas Kruse
# SPDX-FileCopyrightText: 2026 Sebastian Bachmann
#
# SPDX-License-Identifier: MIT

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from logic import (
    Direction,
    HourlyPower,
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


def test_split_registers_converts_units():
    for unit, expected in (("WH", 7), ("Wh", 7), (None, 7), ("KWH", 7000), ("kWh", 7000)):
        data = {"zaehlwerke": [_register("1-1:1.9.0", 7, unit=unit)]}
        (messwert,) = split_registers(data, "DAY")[Direction.CONSUMPTION]
        assert messwert["messwert"] == expected
        assert data["zaehlwerke"][0]["messwerte"][0]["messwert"] == 7

    data = {"zaehlwerke": [_register("1-1:1.9.0", 7, unit="VARH")]}
    assert split_registers(data, "DAY") == {}
    assert describe_registers(data, "DAY")[0]["used_as"] is None


def test_describe_registers_contains_no_readings():
    data = {"zaehlwerke": [_register("1-1:2.9.0", 111, 222), _register("9-9:9.9.9")]}
    data["zaehlwerke"][0]["messwerte"][0]["qualitaet"] = "EST"
    data["zaehlwerke"][0]["messwerte"][1]["qualitaet"] = "VAL"
    assert describe_registers(data, "DAY") == [
        {"obis_code": "1-1:2.9.0", "unit": "WH", "values": 2, "estimated": 1, "used_as": "feed_in"},
        {"obis_code": "9-9:9.9.9", "unit": "WH", "values": 0, "estimated": 0, "used_as": None},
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


def test_hourly_power():
    messwerte = [
        {"messwert": 250, "zeitVon": "2026-06-18T09:00:00.000Z"},
        {"messwert": 100, "zeitVon": "2026-06-18T08:00:00.000Z"},
        {"messwert": 900, "zeitVon": "2026-06-18T08:15:00.000Z"},
        {"messwert": 0, "zeitVon": "2026-06-18T08:30:00.000Z"},
        {"messwert": 200, "zeitVon": "2026-06-18T08:45:00.000Z"},
    ]
    # 900 Wh in a quarter-hour are 3.6 kW. An incomplete hour uses what is there.
    assert hourly_power(messwerte) == [
        HourlyPower(_utc(2026, 6, 18, 8), mean=1.2, min=0.0, max=3.6),
        HourlyPower(_utc(2026, 6, 18, 9), mean=1.0, min=1.0, max=1.0),
    ]
    assert hourly_power([]) == []


def test_latest_daily_peak_uses_local_days():
    messwerte = [
        # 23:45 on 2026-06-17 in Vienna, which is not part of the latest day.
        {"messwert": 900, "zeitVon": "2026-06-17T21:45:00.000Z"},
        {"messwert": 500, "zeitVon": "2026-06-17T22:00:00.000Z"},
        {"messwert": 100, "zeitVon": "2026-06-18T21:45:00.000Z"},
    ]
    peak = PeakPower(kw=2.0, start=_utc(2026, 6, 17, 22))
    assert latest_daily_peak(messwerte, VIENNA) == peak
    assert latest_daily_peak(messwerte[::-1], VIENNA) == peak
    assert latest_daily_peak([], VIENNA) is None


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


def test_parse_price_data_averages_quarter_hours():
    data = [
        {"start_time": f"2026-06-19T00:{15 * n:02}:00+02:00", "price_per_kwh": price}
        for n, price in enumerate((0.1, 0.2, 0.3, 0.4))
    ]
    assert parse_price_data(data) == {_utc(2026, 6, 18, 22): 0.25}


def test_hourly_cost_skips_hours_without_price():
    energy = [(_utc(2026, 6, 18, 8), 1.0), (_utc(2026, 6, 18, 9), 0.5)]
    assert hourly_cost(energy, {_utc(2026, 6, 18, 9): 0.40}) == [
        (_utc(2026, 6, 18, 9), 0.2)
    ]


def _hours(*values, first=0):
    """[(hour, value)], leaving out hours with None."""
    return [
        (_utc(2026, 6, 18, first + n), float(value))
        for n, value in enumerate(values)
        if value is not None
    ]


def _stored(values, previous_sum=0.0):
    rows, _ = merge_statistics({}, values, previous_sum)
    return {hour: (value, total) for hour, value, total in rows}


def _apply(stored, rows):
    return stored | {hour: (value, total) for hour, value, total in rows}


def test_merge_into_nothing_accumulates():
    rows, revised = merge_statistics({}, _hours(1, 2, 3), 10.0)
    assert [total for _, _, total in rows] == [11, 13, 16]
    assert revised == set()


def test_merge_unchanged_writes_nothing():
    stored = _stored(_hours(1, 2, 3), 10.0)
    assert merge_statistics(stored, _hours(1, 2, 3)) == ([], set())
    # Missing in the new data is not a reason to remove anything.
    assert merge_statistics(stored, _hours(1)) == ([], set())


def test_merge_appends_only_new_hours():
    stored = _stored(_hours(1, 2), 10.0)
    rows, revised = merge_statistics(stored, _hours(1, 2, 3))
    assert rows == [(_utc(2026, 6, 18, 2), 3, 16)]
    assert revised == set()


def test_merge_equals_import_of_final_values():
    """Corrections, gaps and new hours give the same result as a clean import."""
    final = _hours(4, 2, 5, 1, 7)
    for before in (
        _hours(4, 9, 5, 1),  # changed
        _hours(4, None, 5, 1),  # gap
        _hours(None, 2, 5, 1),  # missing at the start
        _hours(1, None, 5, 9),  # several
    ):
        stored = _stored(before, 10.0)
        rows, revised = merge_statistics(stored, final)
        assert _apply(stored, rows) == _stored(final, 10.0)
        assert revised == {
            hour for hour, value in final[:4] if dict(before).get(hour) != value
        }


def test_merge_writes_from_first_correction_only():
    stored = _stored(_hours(1, 2, 3, 4), 10.0)
    rows, revised = merge_statistics(stored, _hours(1, 2, 5, 4))
    assert rows == [(_utc(2026, 6, 18, 2), 5, 18), (_utc(2026, 6, 18, 3), 4, 22)]
    assert revised == {_utc(2026, 6, 18, 2)}


def test_merge_keeps_manual_sum_adjustment():
    stored = _stored(_hours(1, 2, 3), 10.0)
    last = _utc(2026, 6, 18, 2)
    stored[last] = (3.0, 116.0)  # the user added 100
    rows, _ = merge_statistics(stored, _hours(1, 3, 3, 1))
    assert [total for _, _, total in rows] == [14, 117, 118]


def test_rebuild_continues_from_older_statistics():
    stored = _stored(_hours(1, 2, 3, 4), 10.0)
    stored[_utc(2026, 6, 18, 3)] = (4.0, 999.0)  # a wrong sum
    # Hour 2 is not in the new data and is kept.
    rows = rebuild_statistics(stored, [(_utc(2026, 6, 18, 1), 5.0)])
    assert [(hour.hour, value, total) for hour, value, total in rows] == [
        (1, 5, 16),
        (2, 3, 19),
        (3, 4, 23),
    ]
    assert rebuild_statistics({}, _hours(1, 2)) == [
        (_utc(2026, 6, 18, 0), 1, 1),
        (_utc(2026, 6, 18, 1), 2, 3),
    ]


def test_first_period_start():
    data = {
        "zaehlwerke": [
            {"messwerte": [{"zeitVon": "2026-01-02T23:00:00.000Z"}]},
            {"messwerte": [{"zeitVon": "2025-12-31T23:00:00.000Z"}]},
            {"messwerte": None},
        ]
    }
    assert first_period_start(data) == _utc(2025, 12, 31, 23)
    assert first_period_start({"zaehlwerke": []}) is None
    assert first_period_start(None) is None


def test_history_chunks():
    end = date(2026, 1, 31)
    assert history_chunks(date(2026, 1, 19), end, 5) == [
        (date(2026, 1, 26), date(2026, 1, 31)),
        (date(2026, 1, 21), date(2026, 1, 26)),
        (date(2026, 1, 19), date(2026, 1, 21)),
    ]
    assert history_chunks(end, end, 5) == []
    assert history_chunks(date(2026, 2, 1), end, 5) == []


def _day_of_quarters(day, wh):
    start = _utc(2026, 6, day, 0)
    return [
        {
            "messwert": wh,
            "zeitVon": (start + timedelta(minutes=15 * n)).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            ),
        }
        for n in range(96)
    ]


def _counters(*values):
    return [
        {"messwert": value, "zeitBis": f"2026-06-{10 + n}T00:00:00.000Z"}
        for n, value in enumerate(values)
    ]


def test_mismatched_days():
    values = _day_of_quarters(10, 10) + _day_of_quarters(11, 20)
    good = _counters(5000, 5960, 7880)
    assert mismatched_days(good[::-1], values) == []
    # Rounding of the quarter-hours is tolerated.
    assert mismatched_days(_counters(5000, 6008, 7928), values) == []
    # Four quarter-hours are missing on the second day.
    assert mismatched_days(good, values[:-4]) == []
    assert mismatched_days(good, values[:-8]) == [_utc(2026, 6, 11, 0)]
    # A replaced meter starts at a lower reading.
    assert mismatched_days(_counters(5000, 5960, 3), values) == []


def test_mismatched_days_across_estimated_reading():
    values = _day_of_quarters(10, 10) + _day_of_quarters(11, 20)
    counters = _counters(5000, 6440, 7880)  # evenly spread instead of 5960
    counters[1]["qualitaet"] = "EST"
    assert len(mismatched_days(counters, values)) == 2
    assert mismatched_days(measured_only(counters), values) == []
    # Missing values are still found, for the period between the measurements.
    assert mismatched_days(measured_only(counters), values[:-8]) == [
        _utc(2026, 6, 10, 0)
    ]


def test_latest_meter_counter():
    messwerte = _register("1-1:1.8.0", 12340000, 12345678)["messwerte"]
    counter = latest_meter_counter(messwerte[::-1])
    assert counter.kwh == 12345.678
    assert counter.as_of == _utc(2026, 6, 18, 22)


def test_mask_zaehlpunkt():
    # Country, operator, postcode, metering point
    masked = mask_zaehlpunkt("AT" + "001000" + "99999" + "00000000000000001234")
    assert masked == "AT001000...4"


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


def test_next_fetch_time_not_before():
    # Nothing new until midnight: continue with the first slot of the next day.
    for hour in (0, 3, 8, 23):
        now = datetime(2026, 1, 15, hour, 30, tzinfo=VIENNA)
        for first in (time(0), time(2, 40), time(20)):
            slot = next_fetch_time(now, first, 24, datetime(2026, 1, 16, tzinfo=VIENNA))
            assert slot == datetime.combine(date(2026, 1, 16), first, VIENNA)


def test_has_all_quarter_hours():
    # A normal day, and the days on which the clocks go forward and back.
    for day, count in ((date(2026, 6, 17), 96), (date(2026, 3, 29), 92), (date(2026, 10, 25), 100)):
        start = datetime.combine(day, time(), VIENNA)
        end = datetime.combine(day + timedelta(days=1), time(), VIENNA)
        first = start.astimezone(timezone.utc)
        # Includes values of the days before and after.
        messwerte = [
            {"zeitVon": f"{first + timedelta(minutes=15 * n):%Y-%m-%dT%H:%M:%S.000Z}"}
            for n in range(-4, count + 4)
        ]
        assert has_all_quarter_hours(messwerte, start, end)
        assert has_all_quarter_hours(messwerte + messwerte, start, end)
        for missing in (4, 50, count + 3):
            incomplete = messwerte[:missing] + messwerte[missing + 1 :]
            assert not has_all_quarter_hours(incomplete, start, end)
    assert not has_all_quarter_hours([], start, end)


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("ok")
