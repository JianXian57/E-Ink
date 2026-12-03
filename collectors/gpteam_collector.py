"""GPTeam documented GET /usage: spendable API quota, NOT cash wallet balance.

Contract: https://portal.gpteamservices.com/docs/api/usage
Public document API: /api/public/portal-docs/page/api/usage?lang=zh-CN
available_quota = current subscription window + quota packs, unit from response.
"""
from .readonly_usage import amount, unit, query

URL = 'https://api.gpteamservices.com/usage'


def parse_usage(payload):
    if not isinstance(payload, dict) or payload.get('isValid') is False or payload.get('error'):
        return None
    # No substitution with the unrelated account balance field.
    value = amount(payload.get('available_quota'))
    if value is None:
        value = amount(payload.get('remaining'))
    denomination = unit(payload.get('unit'))
    if value is None or denomination is None:
        return None
    if value < 0:
        # -1 is documented as no fixed ceiling; only accept with explicit text.
        if value != -1 or not (payload.get('available_quota_display') or payload.get('remaining_display')):
            return None
        return {'available_value':None, 'unit':denomination, 'value_kind':'spendable_quota', 'unlimited':True}
    return {'available_value':format(value, 'f'), 'unit':denomination,
            'value_kind':'spendable_quota', 'unlimited':False}


def collect(*, api_key_env='GPTEAM_API_KEY'):
    return query(api_key_env, URL, parse_usage)
