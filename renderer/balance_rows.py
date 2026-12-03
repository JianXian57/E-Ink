"""Shared config-driven rows. No collector, browser, network or BLE dependency."""
from decimal import Decimal, ROUND_HALF_UP
from core.provider_registry import load_display, load_registry
from renderer.formatting import number, points, visible


def row_value(row, provider, *, enabled=True):
    missing = row.get('placeholder', '--')
    if not enabled or not visible(provider):
        return missing
    if provider.get('type') == 'account_value' and provider.get('unlimited') is True:
        return '不限'
    kind = row.get('format', 'auto')
    if kind == 'points':
        return points(provider.get('available_points'))
    raw = provider.get('available_value') if provider.get('type') == 'account_value' else provider.get('available_balance')
    value = number(raw)
    unit = provider.get('unit') if provider.get('type') == 'account_value' else provider.get('currency')
    if row.get('unit', 'source') != 'source':
        unit = row['unit']
    if value is None or not unit:
        return missing
    digits = row.get('decimals', 2)
    label = format(value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP), f'.{digits}f')
    symbol = {'CNY':'¥', 'USD':'$', 'EUR':'€', 'GBP':'£', 'JPY':'¥'}.get(unit)
    if kind == 'money' or symbol:
        label = symbol + label if symbol else label + ' ' + unit
        suffix = {'daily':'/日', 'weekly':'/周', 'monthly':'/月'}.get(provider.get('display_period'), '')
        return label + suffix
    return label + ' ' + unit


def display_rows(data, section, registry=None):
    registry = registry if registry is not None else load_registry()
    providers = data.get('providers') or {}
    return [[row.get('label', row.get('provider', '')), row_value(row, providers.get(row.get('provider')) or {},
             enabled=registry.get(row.get('provider'), {}).get('enabled', False))] for row in section['rows']]


def draw_balance_panel(p, data, box, section):
    cfg = p.config
    x0, y0, x1, y1 = box
    pad, title = cfg.unit(cfg.padding), cfg.unit(cfg.title_height)
    p.rectangle(box, outline=cfg.black)
    p.rectangle((x0, y0, x1, y0+title), fill=cfg.black)
    p.text(section['title'], (x0+pad, y0, x1-pad, y0+title), size='title', color=cfg.white, bold=True)
    rows = display_rows(data, section)
    split = x0 + cfg.unit(section['label_width'])
    for index, (label, value) in enumerate(rows):
        top = y0+title+round(index*(y1-y0-title)/len(rows))
        bottom = y0+title+round((index+1)*(y1-y0-title)/len(rows))
        if index:
            p.line((x0, top), (x1-1, top))
        p.text(label, (x0+pad, top+1, split, bottom-1), size=section['label_size'], raster_safe=True)
        p.text(value, (split+cfg.unit(2), top+1, x1-pad, bottom-1), size=section['value_size'],
               color=cfg.red, align='right', bold=True, raster_safe=True)
