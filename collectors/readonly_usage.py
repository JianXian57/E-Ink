"""Shared HTTP transport for documented key-based read-only usage, never inference."""
import json
import os
from decimal import Decimal, InvalidOperation
import re
import requests
from .common import iso_now, make_provider_result, register_secret


def amount(value):
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except InvalidOperation:
        return None


def unit(value):
    # Only short units, never arbitrary response text or credential-looking values.
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z]{3}|credits?|points?|tokens?|额度', value) else None


def query(key_env, url, parse):
    at = iso_now()
    result = make_provider_result('account_value', 'not_configured')
    result.update(collected_at=at, available_value=None, unit=None, value_kind=None,
                  source='readonly_api', source_url=url, auth_method='api_key',
                  unlimited=False, dashboard_verified=False)
    key = os.environ.get(key_env, '').strip()
    if not key:
        result['error_detail'] = 'Configure '+key_env+' in the local project .env; never send it in chat'
        return result
    register_secret(key)
    try:
        response = requests.get(url, headers={'Authorization':'Bearer '+key, 'Accept':'application/json'},
                                timeout=(10, 25), allow_redirects=False)
        result['http_status'] = response.status_code
        result['collected_at'] = iso_now()
        if response.status_code in (401, 403):
            result.update(status='auth_required', error_detail='Read-only usage authorization rejected')
            return result
        if response.status_code != 200:
            result.update(status='error', error_detail='Read-only usage HTTP '+str(response.status_code))
            return result
        payload = json.loads(response.content, parse_float=Decimal)
        parsed = parse(payload)
        if not parsed:
            result.update(status='error', error_detail='Unrecognized or unavailable usage fields; no value published')
            return result
        result.update(parsed, status='ok', updated_at=result['collected_at'], error_detail=None)
        return result
    except requests.Timeout:
        result.update(status='error', error_detail='Read-only usage timed out; no automatic retry')
    except requests.RequestException:
        result.update(status='error', error_detail='Read-only usage network error; no automatic retry')
    except (ValueError, TypeError, InvalidOperation):
        result.update(status='error', error_detail='Invalid read-only usage response')
    return result
