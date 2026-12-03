"""SheepAPI's public Key Usage UI uses Bearer API key GET /v1/usage.

Mode quota_limited describes KEY limits. subscription describes subscription
windows. Only the no-subscription balance field is an account wallet.
Currency follows the site's KeyUsageView money formatter (CNY/￥); no FX.
"""
from .readonly_usage import amount, unit, query

URL = 'https://sheepapi.top/v1/usage'


def parse_usage(payload):
    if not isinstance(payload, dict) or payload.get('isValid') is False or payload.get('error'):
        return None
    if payload.get('status') in {'expired', 'disabled', 'revoked'}:
        return None
    denomination = unit(payload.get('currency')) or unit(payload.get('unit')) or 'CNY'
    if payload.get('mode') == 'quota_limited':
        quota = payload.get('quota')
        value = amount(quota.get('remaining')) if isinstance(quota, dict) else None
        kind = 'key_quota'
        period = None
    elif isinstance(payload.get('subscription'), dict):
        subscription = payload['subscription']
        # Preserve all reported windows. Display the shortest explicitly limited one.
        windows = {}
        for name in ('daily', 'weekly', 'monthly'):
            limit = amount(subscription.get(name+'_limit_usd'))
            used = amount(subscription.get(name+'_usage_usd'))
            if limit is not None and used is not None and limit > 0 and used >= 0:
                remaining = max(limit-used, 0)
                windows[name] = {'total':format(limit,'f'), 'used':format(used,'f'),
                                 'remaining':format(remaining,'f')}
        if not windows:
            return None
        period = next(iter(windows))
        value = amount(windows[period]['remaining'])
        return {'available_value':format(value,'f'), 'unit':denomination, 'value_kind':'subscription_quota',
                'display_period':period, 'windows':windows, 'unlimited':False}
    else:
        value = amount(payload.get('balance'))
        kind, period = 'account_wallet', None
    if value is None:
        return None
    return {'available_value':format(value,'f'), 'unit':denomination, 'value_kind':kind,
            'display_period':period, 'unlimited':False}


def collect(*, api_key_env='SHEEPAPI_API_KEY'):
    return query(api_key_env, URL, parse_usage)
