"""Locale-independent calendar, always Sunday first, including six-week months."""
import calendar

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def month_rows(year, month):
    return calendar.Calendar(firstweekday=calendar.SUNDAY).monthdayscalendar(year, month)
