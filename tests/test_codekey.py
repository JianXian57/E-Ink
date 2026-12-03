"""CodeKey's public page contract; no real credentials or network calls."""
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from collectors import codekey_collector as codekey


class CodeKeyTests(unittest.TestCase):
    def test_wallet_exact_precision_and_site_usd_default(self):
        result = codekey.parse_usage({'balance': Decimal('12.345678901')})
        self.assertEqual(result['available_value'], '12.345678901')
        self.assertEqual(result['unit'], 'USD')
        self.assertEqual(result['value_kind'], 'account_wallet')
        self.assertEqual(codekey.parse_usage({'balance': 0})['available_value'], '0')
        self.assertEqual(codekey.parse_usage({'balance': 2, 'unit': 'CNY'})['unit'], 'CNY')

    def test_key_quota_does_not_use_wallet_fallback(self):
        result = codekey.parse_usage({'mode': 'quota_limited', 'quota': {'remaining': Decimal('3.4')}, 'balance': 999})
        self.assertEqual((result['value_kind'], result['available_value']), ('key_quota', '3.4'))
        self.assertIsNone(codekey.parse_usage({'mode': 'quota_limited', 'balance': 999}))

    def test_subscription_is_separate_and_keeps_supported_windows(self):
        result = codekey.parse_usage({'balance': 999, 'subscription': {
            'daily_limit_usd': Decimal('10'), 'daily_usage_usd': Decimal('1.125'),
            'weekly_limit_usd': 50, 'weekly_usage_usd': 7}})
        self.assertEqual((result['available_value'], result['display_period']), ('8.875', 'daily'))
        self.assertEqual(result['windows']['weekly']['remaining'], '43')
        self.assertIsNone(codekey.parse_usage({'subscription': {}, 'balance': 999}))

    def test_invalid_and_auth_responses_do_not_publish_amounts(self):
        for value in (None, True, 'NaN', 'Infinity', {}, []):
            self.assertIsNone(codekey.parse_usage({'balance': value}))
        for fields in ({'isValid': False}, {'error': 'denied'}, {'status': 'expired'}):
            self.assertIsNone(codekey.parse_usage({'balance': 10, **fields}))

    def test_missing_key_does_not_make_request(self):
        with patch.dict(os.environ, {'CODEKEY_API_KEY': ''}), patch('collectors.readonly_usage.requests.get') as get:
            result = codekey.collect()
        get.assert_not_called()
        self.assertEqual(result['status'], 'not_configured')
        self.assertIsNone(result['available_value'])

    def test_single_read_only_get_and_no_credentials_in_result(self):
        secret = 'CODEKEY_PRIVATE_TEST_CANARY'
        response = SimpleNamespace(status_code=200, content=b'{"balance":1.123456789,"token":"PRIVATE_RESPONSE"}')
        with patch.dict(os.environ, {'CODEKEY_API_KEY': secret}), patch('collectors.readonly_usage.requests.get', return_value=response) as get:
            result = codekey.collect()
        get.assert_called_once()
        self.assertEqual(get.call_args.args, ('https://codekey.ai/v1/usage',))
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer ' + secret)
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        self.assertEqual(result['available_value'], '1.123456789')
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn('PRIVATE_RESPONSE', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
