"""Four-panel monochrome/red dashboard, rendered directly at device resolution."""
from renderer.calendar_utils import MONTHS, month_rows
from renderer.formatting import local_time, money, percentage, points, visible
from renderer.battery import draw_battery
from renderer.codex_title import draw_codex_title
from core.provider_registry import load_display
from renderer.balance_rows import draw_balance_panel


def render(painter, data, now, device_state=None, subscription_state=None):
    p, cfg = painter, painter.config
    black, white, red = cfg.black, cfg.white, cfg.red
    pad, title = cfg.unit(cfg.padding), cfg.unit(cfg.title_height)
    boxes = {name: cfg.box(box) for name, box in cfg.panels.items()}
    header_boxes = {name: cfg.box(box) for name, box in cfg.header_slots.items()}
    providers = data.get("providers") or {}
    codex = providers.get("codex") or {}

    # Header and independent device telemetry; four content boxes stay unchanged.
    p.rectangle(boxes["top"], fill=black)
    tx0, ty0, tx1, ty1 = boxes["top"]
    p.rectangle((tx0, ty1 - cfg.unit(cfg.top_red_strip_height), tx1, ty1), fill=red)
    p.text(now.strftime("%Y-%m-%d"), header_boxes["date"], size="top", color=white, latin=True, bold=True)
    p.text("星期" + "一二三四五六日"[now.weekday()], header_boxes["weekday"], size="top", color=white)
    p.text("更新时间", header_boxes["updated_label"], size="top", color=white)
    updated = local_time(data.get("dashboard_updated_at"), now.tzinfo)
    p.text(updated.strftime("%H:%M") if updated else "--:--", header_boxes["updated_time"],
           size="top", color=white, latin=True)
    draw_battery(p, header_boxes, device_state, now)

    # Codex panel and equal-width percentage columns.
    x0, y0, x1, y1 = boxes["codex"]
    p.rectangle((x0, y0, x1, y1), outline=black)
    p.rectangle((x0, y0, x1, y0 + title), fill=black)
    split = x0 + (x1 - x0) // 2
    draw_codex_title(p, codex, (x0, y0, x1, y0 + title), now)
    p.line((split, y0 + title), (split, y1 - 1))
    footer = cfg.unit(cfg.codex_footer_height)
    periods = codex.get("periods") or {}
    for index, name in enumerate(("5h", "weekly")):
        left, right = (x0, split) if index == 0 else (split, x1)
        value = periods.get(name) or {}
        ok = visible(codex)
        reset = local_time(value.get("reset_at"), now.tzinfo) if ok else None
        p.text(percentage(value.get("remaining_percent")) if ok else "--",
               (left + pad, y0 + title + pad, right - pad, y1 - footer),
               size="quota", color=red, align="center", latin=True, bold=True)
        fy = y1 - footer
        if index == 0:
            p.text("5h额度", (left + pad, fy, left + (right-left)//2, y1 - 1), size="footer")
            p.text(reset.strftime("%H:%M") if reset else "--:--",
                   (left + (right-left)//2, fy, right - pad, y1 - 1), size="footer", latin=True, align="right")
        else:
            a, b = left + cfg.unit(cfg.weekly_label_width), right - cfg.unit(cfg.weekly_time_width)
            p.text("周额度", (left + cfg.unit(cfg.weekly_padding + 1), fy, a, y1 - 1), size="footer")
            label = f"{MONTHS[reset.month - 1]} {reset.day}" if reset else "--"
            p.text(label, (a, fy, b, y1 - 1), size="footer", latin=True, align="center")
            p.text(reset.strftime("%H:%M") if reset else "--:--",
                   (b, fy, right - cfg.unit(cfg.weekly_padding), y1 - 1), size="footer", latin=True, align="right")

    # Sunday-first month calendar, with red weekends and white-on-red today.
    x0, y0, x1, y1 = boxes["calendar"]
    rows = month_rows(now.year, now.month)
    header = cfg.unit(cfg.calendar_header_height)
    inset = cfg.unit(cfg.calendar_padding)
    inner_left, inner_right = x0 + inset, x1 - inset
    for column, label in enumerate("日一二三四五六"):
        left = inner_left + round(column * (inner_right - inner_left) / 7)
        right = inner_left + round((column + 1) * (inner_right - inner_left) / 7)
        p.text(label, (left, y0, right, y0 + header), size="calendar_header", align="center",
               color=red if column in (0, 6) else black)
    p.line((inner_left, y0 + header), (inner_right - 1, y0 + header))
    for row, week in enumerate(rows):
        top = y0 + header + round(row * (y1 - y0 - header) / len(rows))
        bottom = y0 + header + round((row + 1) * (y1 - y0 - header) / len(rows))
        for column, day in enumerate(week):
            if not day:
                continue
            left = inner_left + round(column * (inner_right - inner_left) / 7)
            right = inner_left + round((column + 1) * (inner_right - inner_left) / 7)
            today = day == now.day
            box = (left + cfg.unit(1), top + inset, right - cfg.unit(1), bottom - inset)
            if today:
                p.rectangle(box, fill=red)
            p.text(str(day), box, size="calendar_day", latin=True, align="center",
                   color=white if today else (red if column in (0, 6) else black), bold=today)

    # Balance sections share drawing code; bindings and labels live in JSON.
    for section in load_display().values():
        draw_balance_panel(p, data, boxes[section['panel']], section)
    return p.image
