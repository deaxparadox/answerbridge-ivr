from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from dataset import Dataset
from hours import office_status
from store import load_snapshot

ET = ZoneInfo("America/New_York")


@pytest.fixture(scope="module")
def ds() -> Dataset:
    return load_snapshot()


def at(y, m, d, hh, mm=0, zone=ET):
    return datetime(y, m, d, hh, mm, tzinfo=zone)


def is_open(ds, when) -> bool:
    return office_status(ds, when).open


# Wednesday 2026-11-18 is an ordinary business day.
@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [(7, 59, False), (8, 0, True), (12, 30, True), (16, 59, True), (17, 0, False)],
)
def test_business_day_boundaries(ds, hour, minute, expected):
    assert is_open(ds, at(2026, 11, 18, hour, minute)) is expected


def test_no_lunch_closure(ds):
    assert is_open(ds, at(2026, 11, 18, 12, 0))
    assert is_open(ds, at(2026, 11, 18, 12, 45))


def test_weekends_are_closed(ds):
    assert not is_open(ds, at(2026, 11, 21, 10))  # Saturday
    assert not is_open(ds, at(2026, 11, 22, 10))  # Sunday


def test_us_holiday_is_closed_during_business_hours(ds):
    status = office_status(ds, at(2026, 11, 26, 10))  # Thanksgiving
    assert not status.open and "Thanksgiving" in status.reason


def test_observed_holiday_is_closed(ds):
    assert not is_open(ds, at(2026, 7, 3, 10))  # July 4 falls on a Saturday


def test_day_after_a_holiday_is_open(ds):
    assert is_open(ds, at(2026, 11, 27, 10))


def test_eleven_federal_holidays_are_listed_for_each_of_three_years(ds):
    # 2028's New Year's Day is observed on 2027-12-31, so it is listed under 2027.
    assert len(ds.setting("holidays")) == 33


def test_time_is_read_in_eastern_not_utc(ds):
    # 14:00 UTC is 09:00 EST: open. 22:30 UTC is 17:30 EST: closed.
    utc = ZoneInfo("UTC")
    assert is_open(ds, at(2026, 11, 18, 14, 0, utc))
    assert not is_open(ds, at(2026, 11, 18, 22, 30, utc))


def test_daylight_saving_changes_the_utc_opening_time(ds):
    utc = ZoneInfo("UTC")
    # Summer (EDT, UTC-4): 8:00 ET is 12:00 UTC. Winter (EST, UTC-5): 8:00 ET is 13:00 UTC.
    assert is_open(ds, at(2026, 7, 15, 12, 0, utc))
    assert not is_open(ds, at(2026, 7, 15, 11, 59, utc))
    assert is_open(ds, at(2026, 12, 15, 13, 0, utc))
    assert not is_open(ds, at(2026, 12, 15, 12, 59, utc))


def test_days_around_the_daylight_saving_changes(ds):
    assert is_open(ds, at(2026, 3, 9, 8, 0))  # Monday after spring forward
    assert not is_open(ds, at(2026, 3, 9, 17, 0))
    assert is_open(ds, at(2026, 11, 2, 8, 0))  # Monday after fall back
    assert not is_open(ds, at(2026, 11, 2, 17, 0))


def test_added_closure_date_is_honored(ds):
    custom = Dataset.from_tables({"settings": []})
    custom.settings = dict(ds.settings)
    custom.settings["holidays"] = [*ds.setting("holidays"), "2026-11-18"]
    status = office_status(custom, at(2026, 11, 18, 10))
    assert not status.open


def test_missing_hours_never_block_callers():
    empty = Dataset.from_tables({"settings": []})
    assert office_status(empty, at(2026, 11, 21, 3)).open


def test_malformed_hours_never_block_callers(ds):
    broken = Dataset.from_tables({"settings": []})
    broken.settings = {
        **ds.settings,
        "office_hours": {"days": "Mon-Fri", "open": "oops"},
    }
    assert office_status(broken, at(2026, 11, 18, 10)).open


def test_settings_carry_the_client_wording(ds):
    assert ds.setting("greeting") == (
        "Hello. Thank you for calling Miami Valley Community Action Partnership. "
        "This is Brittney. How may I help you?"
    )
    assert ds.setting("closed_message") == (
        "Hello. Thank you for calling Miami Valley Community Action Partnership. "
        "Currently our office is closed and please call back during working hours."
    )
    assert ds.setting("office_hours") == {
        "days": "Mon-Fri",
        "open": "08:00",
        "close": "17:00",
    }
