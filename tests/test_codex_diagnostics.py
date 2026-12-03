"""Scheduler diagnostics redact by allowlist; never execute Codex or use credentials."""
import json
import subprocess
import unittest
from unittest.mock import patch

from scheduler.runner import codex_query_diagnostic


class DiagnosticTests(unittest.TestCase):
    def test_failure_retains_phase_and_trace_line_but_not_remote_secrets(self):
        process = subprocess.CompletedProcess([],1,stdout='PRIVATE_ACCOUNT',stderr=(
            '  File "C:/project/codex_quota_probe.py", line 102, in request\n'
            'RuntimeError: account/rateLimits/read error sending request https://private.test/?token=SECRET_COOKIE\n'
            'Authorization: Bearer PRIVATE_TOKEN refresh_token_reused\n'))
        result = codex_query_diagnostic(process,failed=True)
        self.assertEqual(result['exception_type'],'RuntimeError')
        self.assertEqual(result['probe_line_numbers'],[102])
        self.assertIn('account/rateLimits/read',result['error_signatures'])
        self.assertIn('refresh_token_reused',result['error_signatures'])
        encoded=json.dumps(result)
        for secret in ('PRIVATE_ACCOUNT','private.test','SECRET_COOKIE','PRIVATE_TOKEN','Bearer'):
            self.assertNotIn(secret,encoded)

    def test_timeout_does_not_copy_exception_message_or_captured_output(self):
        exception=subprocess.TimeoutExpired(['SECRET_ARG'],30,output='SECRET_TOKEN')
        result=codex_query_diagnostic(exception=exception,failed=True)
        self.assertEqual(result['exception_type'],'TimeoutExpired')
        self.assertNotIn('SECRET',json.dumps(result))

    def test_environment_proxy_credentials_and_codex_home_path_are_not_exported(self):
        with patch.dict('os.environ',{'HTTPS_PROXY':'http://user:SECRET_PASSWORD@private:88','CODEX_HOME':'SECRET_HOME'}):
            result=codex_query_diagnostic(subprocess.CompletedProcess([],0,'ok',''))
        self.assertIn('HTTPS_PROXY',result['runtime']['proxy_variables_present'])
        self.assertTrue(result['runtime']['codex_home_override'])
        self.assertNotIn('SECRET',json.dumps(result))
        self.assertFalse(result['failed'])


if __name__ == '__main__':unittest.main()
