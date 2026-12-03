"""Display conversions only. Raw quantities are never overwritten."""
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (ValueError, InvalidOperation):
        return None


def rounded(value, places=0):
    value = number(value)
    if value is None:
        return None
    try:
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def percentage(value):
    value = rounded(value)
    return f"{value:.0f}%" if value is not None else "--"


def money(value, currency):
    value = rounded(value, 2)
    if value is None:
        return "--"
    # No foreign exchange conversion and never label a USD amount as CNY.
    symbol = {"CNY": "¥", "USD": "$"}.get(currency)
    return f"{symbol}{value:.2f}" if symbol else "--"


def points(value):
    """<1000: max 1 decimal; K/M/B: one decimal, HALF_UP, promote at 1000."""
    value = number(value)
    if value is None or value < 0:
        return "--"
    suffixes = ("", "K", "M", "B", "T")
    index = 0
    while value >= 1000 and index < len(suffixes) - 1:
        value /= 1000
        index += 1
    value = rounded(value, 1)
    if value is None:
        return "--"
    if value >= 1000 and index < len(suffixes) - 1:
        value = rounded(value / 1000, 1)
        index += 1
    return f"{value:.1f}".rstrip("0").rstrip(".") + suffixes[index]


def local_time(value, tz):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(tz) if result.tzinfo is not None else None
    except ValueError:
        return None


def visible(provider):
    return provider.get("status") in {"ok", "partial"} and provider.get("freshness") == "fresh"


def reset_credit_expiry(details, tz):
    """Display only a reliable whole-list expiry, in the dashboard timezone."""
    if (details.get("status") != "complete" or details.get("list_complete") is not True
            or details.get("all_expirations_known") is not True):
        return None
    value = local_time(details.get("earliest_expires_at"), tz)
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None
