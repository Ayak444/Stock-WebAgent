"""US equity early closes from the NYSE holiday calendar."""
import asyncio
from datetime import date, datetime, timezone
import logging
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests

URL = "https://www.nyse.com/trade/hours-calendars"
_NEW_YORK = ZoneInfo("America/New_York")
_BUNDLED = frozenset(map(date.fromisoformat, (
    "2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24",
)))
# A single assignment publishes the immutable snapshot and its refresh time.
_snapshot = (_BUNDLED, None)


def is_early_close(day):
    return day in _snapshot[0]


def status():
    days, updated = _snapshot
    return {"source": URL if updated else "bundled", "updated_at": updated,
            "years": sorted({d.year for d in days}), "early_closes": sorted(d.isoformat() for d in days)}


def parse_calendar(html, year):
    """Only the 1pm equity footnotes, excluding options and extended hours."""
    text = " ".join(BeautifulSoup(html, "html.parser").stripped_strings)
    text = " ".join(text.split())
    heading = re.search(r"All NYSE markets observe U.S. holidays as listed below for ([\d, and]+)\.", text)
    if not heading:
        raise ValueError("Unknown NYSE calendar")
    years = {int(y) for y in re.findall(r"20\d{2}", heading[1])}
    if year not in years or len(years) < 2 or max(years) - min(years) != len(years) - 1:
        raise ValueError("Unexpected coverage")
    months = {"July": 7, "November": 11, "December": 12}
    dates = set()
    for note in re.findall(r"Each market will close early at 1:00 p\.m\. (?:\([^)]*\) )?on ([^.]+)\.", text):
        for month, day, yyyy in re.findall(r"([A-Za-z]+) (\d{1,2}), (20\d\d)", note):
            value = date(int(yyyy), months[month], int(day))
            if value.year not in years or value.weekday() >= 5:
                raise ValueError("Invalid NYSE date")
            dates.add(value)
    # Reject partial or unexpected schedules. Never infer a close not published by NYSE.
    for y in years:
        november = [d for d in dates if d.year == y and d.month == 11]
        if len(november) != 1 or november[0].weekday() != 4 or not 23 <= november[0].day <= 29:
            raise ValueError("Invalid Thanksgiving week")
        for month, day in ((7, 3), (12, 24)):
            eve = date(y, month, day)
            # Friday preceding a Saturday holiday is a full holiday.
            expected = {eve} if eve.weekday() < 4 else set()
            if {d for d in dates if d.year == y and d.month == month} != expected:
                raise ValueError("Unexpected holiday eve schedule")
    return frozenset(dates)


def _download():
    with requests.Session() as client:
        client.trust_env = False
        response = client.get(URL, timeout=(3, 6), allow_redirects=False)
        if response.status_code != 200 or len(response.content) > 2_000_000:
            raise ValueError("Invalid calendar response")
        return parse_calendar(response.content, datetime.now(_NEW_YORK).year)


async def maintain():
    """Run independently of requests and startup readiness. Retain valid data on errors."""
    global _snapshot
    while True:
        try:
            days = await asyncio.wait_for(asyncio.to_thread(_download), timeout=12)
            if not days:
                raise ValueError("Empty NYSE calendar")
            # Every published year passed full schedule validation. Replace it
            # atomically, including removals, but retain years outside the window.
            years = {day.year for day in days}
            retained = frozenset(day for day in _snapshot[0] if day.year not in years)
            _snapshot = (retained | days, datetime.now(timezone.utc).isoformat())
            delay = 86400
        except Exception as exc:
            logging.getLogger(__name__).warning("NYSE calendar refresh failed: %s", type(exc).__name__)
            delay = 3600
        await asyncio.sleep(delay)
