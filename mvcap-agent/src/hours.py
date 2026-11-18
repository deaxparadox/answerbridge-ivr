"""Is the office open right now?

Hours, time zone and holidays come from the settings table, so MVCAP can change them without a
deploy. Time is read in the configured zone (America/New_York), so daylight saving is automatic.
A missing or malformed setting never blocks callers: the office is treated as open and the
problem is logged.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from dataset import Dataset

logger = logging.getLogger("mvcap-agent")

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class OfficeStatus:
    open: bool
    reason: str


def _weekdays(spec: str) -> set[int]:
    """'Mon-Fri' or 'Mon,Wed,Fri' (or a mix) as weekday numbers, Monday = 0."""
    days: set[int] = set()
    for part in spec.lower().replace(" ", "").split(","):
        first, _, last = part.partition("-")
        start = _DAYS.index(first[:3])
        end = _DAYS.index(last[:3]) if last else start
        days.update(range(start, end + 1))
    return days


def _holidays(ds: Dataset) -> dict[date, str]:
    """Closure dates: a list of 'YYYY-MM-DD' strings or {'date': ..., 'name': ...} objects."""
    found: dict[date, str] = {}
    for entry in ds.setting("holidays", []):
        day, name = (
            (entry["date"], entry.get("name"))
            if isinstance(entry, dict)
            else (entry, None)
        )
        found[date.fromisoformat(day)] = name or day
    return found


def office_status(ds: Dataset, now: datetime | None = None) -> OfficeStatus:
    try:
        zone = ZoneInfo(ds.setting("timezone", "America/New_York"))
        local = now.astimezone(zone) if now else datetime.now(zone)
        holiday = _holidays(ds).get(local.date())
        if holiday:
            return OfficeStatus(False, f"holiday: {holiday}")
        hours = ds.setting("office_hours")
        if not hours:
            logger.error("office_hours is not configured; treating the office as open")
            return OfficeStatus(True, "hours not configured")
        if local.weekday() not in _weekdays(hours["days"]):
            return OfficeStatus(False, "not a business day")
        opens = time.fromisoformat(hours["open"])
        closes = time.fromisoformat(hours["close"])
        if opens <= local.time() < closes:
            return OfficeStatus(True, "within office hours")
        return OfficeStatus(False, "outside office hours")
    except Exception:
        logger.exception("could not check office hours; treating the office as open")
        return OfficeStatus(True, "hours check failed")
