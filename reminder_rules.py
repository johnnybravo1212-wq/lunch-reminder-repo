"""
When PepeEats reminds people. Pure functions on Prague wall-clock time (the clock
LunchDrive deadlines use), no I/O, so they can be tested without Slack or Firestore.

Rules:
  - A lunch day is open while LunchDrive lets you order its mains (canOrder) and its
    deadline is in the future. Only Mon-Fri lunches unless LUNCHDRIVE_WEEKENDS=true.
  - The bot only sends DMs Mon-Fri (not public holidays), REMINDER_START_HOUR..REMINDER_END_HOUR.
  - A day is "due" when its deadline comes before the end of the next send day, so a
    Friday reminder already covers Monday and Tuesday lunches (deadlines Sat/Sun).
  - Regular reminders follow the user's frequency (daily = once at REMINDER_START_HOUR).
  - Everyone with a due day gets a last nudge NUDGE_HOURS_BEFORE_DEADLINE before the
    deadline, or in the last send slot before that (Friday afternoon for a Saturday deadline).

The reminder job must run every hour on the hour, at least Mon-Fri within the send hours.
"""
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import holidays

PRAGUE = ZoneInfo("Europe/Prague")
CZ_HOLIDAYS = holidays.CZ()
WEEKENDS = os.environ.get("LUNCHDRIVE_WEEKENDS", "false").lower() == "true"
START_HOUR = int(os.environ.get("REMINDER_START_HOUR", 9))
END_HOUR = int(os.environ.get("REMINDER_END_HOUR", 17))
NUDGE_HOURS = int(os.environ.get("NUDGE_HOURS_BEFORE_DEADLINE", 2))

CZ_WEEKDAYS = ["Po", "Út", "St", "Čt", "Pá", "So", "Ne"]


def now_prague():
    """Current Prague wall-clock time as a naive datetime (what LunchDrive deadlines are in)."""
    return datetime.now(PRAGUE).replace(tzinfo=None)


def format_day(d):
    """date -> 'St 2.12.'"""
    return f"{CZ_WEEKDAYS[d.weekday()]} {d.day}.{d.month}."


def format_deadline(dt):
    """datetime -> 'po 30.11. 12:00'"""
    if not dt:
        return "neznámá"
    return f"{CZ_WEEKDAYS[dt.weekday()].lower()} {dt.day}.{dt.month}. {dt.strftime('%H:%M')}"


def is_workday(d):
    return d.weekday() < 5 and d not in CZ_HOLIDAYS


def is_lunch_day(d):
    """Days the bot reminds about."""
    return is_workday(d) or (WEEKENDS and d not in CZ_HOLIDAYS)


def is_send_slot(t):
    """May the bot DM people at this time?"""
    return is_workday(t.date()) and START_HOUR <= t.hour < END_HOUR


def nudge_time(deadline):
    """The hour of the last call for a deadline (on the hour)."""
    t = (deadline - timedelta(hours=NUDGE_HOURS)).replace(minute=0, second=0, microsecond=0)
    for _ in range(24 * 14):
        if is_send_slot(t):
            return t
        t -= timedelta(hours=1)
    return None


def is_due(deadline, now):
    """Remind about a day when its deadline comes before the end of the next send day."""
    next_send_day = now.date() + timedelta(days=1)
    while not is_workday(next_send_day):
        next_send_day += timedelta(days=1)
    return now < deadline <= datetime.combine(next_send_day, datetime.max.time())


def reminder_kind(settings, now, due_deadlines):
    """What to send a user now: 'test', 'nudge', 'regular' or None."""
    if not due_deadlines:
        return None
    if settings.get('is_test_user'):
        return 'test'
    for deadline in due_deadlines:
        nudge = nudge_time(deadline)
        if nudge and nudge.date() == now.date() and nudge.hour == now.hour:
            return 'nudge'
    if not is_send_slot(now):
        return None
    freq = settings.get('notification_frequency', 'daily')
    hours_since_start = now.hour - START_HOUR
    if freq == '2' and hours_since_start % 2 == 0:
        return 'regular'
    if freq == '4' and hours_since_start % 4 == 0:
        return 'regular'
    if freq == 'daily' and hours_since_start == 0:
        return 'regular'
    return None
