"""Single-line Codex title with complete-list, timezone-aware card expiry."""
from renderer.calendar_utils import MONTHS
from renderer.drawing import LayoutError
from renderer.formatting import local_time, visible


def credit_display(codex, now):
    count = codex.get("reset_credits") if visible(codex) else None
    if type(count) is not int or count < 0:
        return None, "--"
    if count == 0:
        return 0, None
    details = codex.get("reset_credit_details") or {}
    rows = details.get("expirations")
    if (details.get("status") != "complete" or details.get("details_returned") is not True
            or details.get("list_complete") is not True or details.get("all_expirations_known") is not True
            or details.get("available_details_count") != count or type(details.get("returned_count")) is not int
            or details["returned_count"] < count or not isinstance(rows, list) or len(rows) != count):
        return count, "--"
    expirations = [local_time(row.get("expires_at"), now.tzinfo) if isinstance(row, dict) else None for row in rows]
    if any(value is None for value in expirations):
        return count, "--"
    # A fully known list permits removing cards that expired since collection.
    valid = [value for value in expirations if value > now]
    if not valid:
        return 0, None
    earliest = min(valid)
    return len(valid), f"{MONTHS[earliest.month - 1]} {earliest.day} {earliest:%H:%M}"


def draw_codex_title(painter, codex, box, now):
    cfg = painter.config
    x0, y0, x1, y1 = box
    pad, gap = cfg.unit(cfg.padding), cfg.unit(cfg.codex_title_gap)
    count, expiry = credit_display(codex, now)
    label = f"剩余重置卡：{count if count is not None else '--'}"
    title_width, _ = painter.measure("Codex", size="title", bold=True)
    right_edge = x1 - cfg.unit(1)
    available = right_edge - x0 - pad
    for size in range(cfg.font_sizes["title_detail"], cfg.codex_title_detail_min_size - 1, -1):
        label_width, _ = painter.measure(label, size=size)
        expiry_width, _ = painter.measure(expiry, size=size, bold=True) if expiry is not None else (0, 0)
        total = title_width + gap + label_width + (gap + expiry_width if expiry is not None else 0)
        if total <= available:
            break
    else:
        raise LayoutError("Codex title cannot fit while retaining readable information")
    left = x0 + pad
    painter.text("Codex", (left, y0, left + title_width, y1), size="title", color=cfg.white, latin=True, bold=True)
    left += title_width + gap
    painter.text(label, (left, y0, left + label_width, y1), size=size, color=cfg.white)
    if expiry is not None:
        painter.text(expiry, (right_edge - expiry_width, y0, right_edge, y1), size=size,
                     color=cfg.white, latin=True, bold=True, align="right")
