"""CodeKey's own /key-usage page: Bearer API key GET /v1/usage.

Evidence: https://codekey.ai/assets/KeyUsageView-CxjHeJdJ.js
The public page and Dashboard format money with '$'. Preserve explicit units;
otherwise use that site's USD contract. Never borrow another provider's key.
"""
from .readonly_usage import amount, unit, query

URL = 'https://codekey.ai/v1/usage'


def parse_usage(payload):
    if not isinstance(payload, dict) or payload.get('isValid') is False or payload.get('error'):
        return None
    if payload.get('status') in {'expired', 'disabled', 'revoked'}:
        return None
    denomination = unit(payload.get('currency')) or unit(payload.get('unit')) or 'USD'
    if payload.get('mode') == 'quota_limited':
        quota = payload.get('quota')
        value = amount(quota.get('remaining')) if isinstance(quota, dict) else None
        kind = 'key_quota'
    elif isinstance(payload.get('subscription'), dict):
        subscription = payload['subscription']
        windows = {}
        for name in ('daily', 'weekly', 'monthly'):
            limit = amount(subscription.get(name + '_limit_usd'))
            used = amount(subscription.get(name + '_usage_usd'))
            if limit is not None and used is not None and limit > 0 and used >= 0:
                windows[name] = {'total': format(limit, 'f'), 'used': format(used, 'f'),
                                 'remaining': format(max(limit - used, 0), 'f')}
        # No wallet fallback for an unavailable/unsupported subscription window.
        if not windows:
            return None
        period = next(iter(windows))
        return {'available_value': windows[period]['remaining'], 'unit': denomination,
                'value_kind': 'subscription_quota', 'display_period': period,
                'windows': windows, 'unlimited': False}
    else:
        value = amount(payload.get('balance'))
        kind = 'account_wallet'
    if value is None:
        return None
    return {'available_value': format(value, 'f'), 'unit': denomination,
            'value_kind': kind, 'display_period': None, 'unlimited': False}


def collect(*, api_key_env='CODEKEY_API_KEY'):
    return query(api_key_env, URL, parse_usage)
