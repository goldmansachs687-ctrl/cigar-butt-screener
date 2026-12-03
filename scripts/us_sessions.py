"""Scheduled US cash-equity sessions and known full-market closures, 2000–2028.

A scheduled trading day can be shortened. A stock-specific regular-session quote
still supplies the price; the calendar cannot attest to an individual execution.
"""
from datetime import date, timedelta
from functools import lru_cache

FIRST_YEAR, LAST_YEAR = 2000, 2028
NYSE_RULE = "https://www.nyse.com/publicdocs/nyse/regulation/nyse/NYSE_Rules.pdf#page=44"
NYSE_CALENDAR = "https://www.nyse.com/markets/hours-calendars"
JUNETEENTH_RULE = "https://www.govinfo.gov/content/pkg/FR-2021-10-05/html/2021-21742.htm"
NEW_YEAR_NOTE = ("https://ir.theice.com/press/news-details/2021/"
                 "NYSE-Group-Announces-2022-2023-and-2024-Holiday-and-Early-Closings-Calendar/default.aspx")
EASTER_SOURCE = "https://www.census.gov/data/software/x13as/genhol/easter-dates.html"

# Gregorian Easter Sunday, MM-DD, indexed from 2000. Good Friday is two days earlier.
EASTER = (
    "04-23", "04-15", "03-31", "04-20", "04-11",  # 2000–04
    "03-27", "04-16", "04-08", "03-23", "04-12",  # 2005–09
    "04-04", "04-24", "04-08", "03-31", "04-20",  # 2010–14
    "04-05", "03-27", "04-16", "04-01", "04-21",  # 2015–19
    "04-12", "04-04", "04-17", "04-09", "03-31",  # 2020–24
    "04-20", "04-05", "03-28", "04-16",           # 2025–28
)


def exceptional_closures():
    entries = [
        (("2001-09-11", "2001-09-12", "2001-09-13", "2001-09-14"), "September 11 attacks",
         "https://www.nyse.com/history-of-nyse"),
        (("2004-06-11",), "Reagan national day of mourning",
         "https://www.sec.gov/newsroom/press-releases/2004-77-sec-confirms-closure-securities-markets-june-11-2004-observe-national-day-mourning-former-president"),
        (("2007-01-02",), "Ford national day of mourning",
         "https://www.nasdaqtrader.com/TraderNews.aspx?id=gn2007-022"),
        (("2012-10-29",), "Hurricane Sandy",
         "https://www.nasdaqtrader.com/Content/NewsAlerts/ISEMics/MIC-2012-37%24ISE_Market_Status_-_Hurricane_Sandy%2420121029.pdf"),
        (("2012-10-30",), "Hurricane Sandy", "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2012-45"),
        (("2018-12-05",), "Bush national day of mourning",
         "https://ir.theice.com/press/news-details/2018/New-York-Stock-Exchange-to-Honor-President-George-H-W-Bush/default.aspx"),
        (("2025-01-09",), "Carter national day of mourning",
         "https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/default.aspx"),
    ]
    return {date.fromisoformat(day): (name, url) for days, name, url in entries for day in days}


EXCEPTIONAL = exceptional_closures()


def weekday_on_or_after(start, weekday):
    return start + timedelta(days=(weekday - start.weekday()) % 7)


def observed(day):
    offset = {5: -1, 6: 1}.get(day.weekday(), 0)
    return day + timedelta(days=offset)


@lru_cache(maxsize=LAST_YEAR - FIRST_YEAR + 1)
def holidays(year):
    january_first = date(year, 1, 1)
    # A Saturday January 1 does not close Friday December 31 at the year-end.
    new_year = weekday_on_or_after(january_first, 0) if january_first.weekday() == 6 else january_first
    easter = date.fromisoformat(f"{year}-{EASTER[year - FIRST_YEAR]}")
    days = {
        new_year: ("New Year's Day", NEW_YEAR_NOTE),
        weekday_on_or_after(date(year, 1, 15), 0): ("Martin Luther King Jr. Day", NYSE_RULE),
        weekday_on_or_after(date(year, 2, 15), 0): ("Presidents' Day", NYSE_RULE),
        easter - timedelta(days=2): ("Good Friday", EASTER_SOURCE),
        weekday_on_or_after(date(year, 5, 25), 0): ("Memorial Day", NYSE_RULE),
        observed(date(year, 7, 4)): ("Independence Day", NYSE_RULE),
        weekday_on_or_after(date(year, 9, 1), 0): ("Labor Day", NYSE_RULE),
        weekday_on_or_after(date(year, 11, 22), 3): ("Thanksgiving", NYSE_RULE),
        observed(date(year, 12, 25)): ("Christmas", NYSE_RULE),
    }
    if year >= 2022:
        days[observed(date(year, 6, 19))] = ("Juneteenth", JUNETEENTH_RULE)
    return days


def assess(cutoff):
    day = date.fromisoformat(cutoff)
    if not FIRST_YEAR <= day.year <= LAST_YEAR:
        return {"status": "outside_calendar_range", "reason": "Use dated regular-session market evidence.",
                "rule_years": f"{FIRST_YEAR}–{LAST_YEAR}"}
    closure = EXCEPTIONAL.get(day) or holidays(day.year).get(day)
    if closure:
        return {"status": "closed", "reason": closure[0], "source": closure[1]}
    if day.weekday() >= 5:
        return {"status": "closed", "reason": "Weekend", "source": NYSE_CALENDAR}
    return {"status": "scheduled_session", "source": NYSE_CALENDAR, "rule_years": f"{FIRST_YEAR}–{LAST_YEAR}"}
