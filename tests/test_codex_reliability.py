"""Real protocol envelopes and bounded retries, entirely offline."""
import json
from pathlib import Path
import queue
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock,patch

from collectors.codex_errors import CodexQueryError,MARKER,classify_error,process_failure
from collectors.codex_collection import query_codex
from collectors import codex_quota_probe as probe
from dashboard.dashboard_data import atomic_json,normalize_provider,fingerprint
from tests.test_dashboard import FIXTURES,NOW
from datetime import timedelta


class ClassificationTests(unittest.TestCase):
    def test_auth_status_and_rpc_codes_are_preserved_without_error_message(self):
        detail=classify_error({'code':-32000,'message':'HTTP status 401 token=SECRET','data':{'httpStatus':401}},method='account/rateLimits/read')
        self.assertEqual((detail['category'],detail['http_status'],detail['rpc_code']),('authentication',401,-32000))
        self.assertFalse(detail['retryable']);self.assertNotIn('SECRET',json.dumps(detail))

    def test_server_network_timeout_and_fatal_errors_are_distinct(self):
        for error,category,retry in (({'message':'HTTP 503'},'network',True),({'message':'error sending request'},'network',True),
                (TimeoutError(),'timeout',True),({'message':'certificate verify failed'},'network',False),
                ({'code':-32601,'message':'Method not found'},'api',False),(ValueError('SECRET'),'parse',False),(BrokenPipeError(),'process',False)):
            d=classify_error(error,method='account/rateLimits/read')
            self.assertEqual((d['category'],d['retryable']),(category,retry))

    def test_request_uses_unchanged_method_and_exposes_only_safe_error(self):
        outputs=queue.Queue();outputs.put({'id':9,'error':{'code':-32000,'message':'HTTP 503 SECRET_COOKIE'}})
        proc=Mock()
        with self.assertRaises(CodexQueryError) as caught:probe.request(proc,outputs,9,'account/rateLimits/read')
        self.assertEqual(json.loads(proc.stdin.write.call_args.args[0])['method'],'account/rateLimits/read')
        self.assertEqual(caught.exception.detail['http_status'],503)
        self.assertNotIn('SECRET',str(caught.exception))

    def test_process_exit_parse_error_and_no_response_are_distinct(self):
        for entries,category in (([None],'process'),([{'_local_parse_error':True},None],'parse'),([{'id':1,'result':[]}],'parse')):
            outputs=queue.Queue()
            for value in entries:outputs.put(value)
            with self.assertRaises(CodexQueryError) as caught:probe.request(Mock(),outputs,1,'account/rateLimits/read')
            self.assertEqual(caught.exception.detail['category'],category)
        with patch.object(probe,'TIMEOUT_SECONDS',0):
            with self.assertRaises(CodexQueryError) as caught:probe.request(Mock(),queue.Queue(),1,'account/rateLimits/read')
        self.assertEqual(caught.exception.detail['category'],'timeout')

    def test_hard_child_timeout_does_not_retry_an_unconfirmed_process_tree(self):
        detail=process_failure(exception=subprocess.TimeoutExpired(['private argument'],90))
        self.assertEqual(detail['category'],'timeout');self.assertFalse(detail['retryable'])


class RetryTests(unittest.TestCase):
    def execute(self,outcomes):
        self.sleep=Mock();self.calls=[]
        def run(args,timeout):
            self.calls.append((args,timeout))
            outcome=outcomes.pop(0)
            if outcome=='ok':
                atomic_json(args[-1],{'limits':[{'test':'valid transport'}]})
                return subprocess.CompletedProcess([],0,'','')
            if outcome=='invalid_output':return subprocess.CompletedProcess([],0,'','')
            detail=classify_error(outcome,method='account/rateLimits/read')
            return subprocess.CompletedProcess([],1,'',MARKER+json.dumps(detail))
        with TemporaryDirectory() as temp:
            return query_codex(run,Path(temp)/'query.json',240,sleep=self.sleep)

    def test_two_transient_errors_then_success_three_attempts_and_short_backoff(self):
        raw,report,_=self.execute([{'message':'HTTP 503'},{'message':'connection reset'},'ok'])
        self.assertIsNotNone(raw);self.assertEqual(report['retry_count'],2);self.assertEqual(len(self.calls),3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list],[1,2])

    def test_permanent_network_failure_stops_after_two_retries(self):
        raw,report,_=self.execute([{'message':'error sending request'}]*3)
        self.assertIsNone(raw);self.assertEqual(len(self.calls),3);self.assertEqual(report['retry_count'],2)

    def test_auth_parse_process_and_api_failures_never_retry(self):
        for error in ({'message':'HTTP 401'},{'message':'refresh_token_reused'},{'message':'Method not found'},'invalid_output'):
            raw,report,_=self.execute([error]);self.assertIsNone(raw);self.assertEqual(len(self.calls),1);self.sleep.assert_not_called()

    def test_failed_query_freshness_uses_success_time_not_attempt_time(self):
        raw=json.loads((FIXTURES/'handoff_codex_quota.json').read_text(encoding='utf-8'))
        old=(NOW-timedelta(hours=7)).isoformat();raw['collected_at_local']=old
        p=normalize_provider('codex',raw,{'status':'error','collected_at':NOW.isoformat(),'source_fingerprint':fingerprint(raw),'error_code':'query_failed'},now=NOW)
        self.assertEqual(p['last_successful_collection_at'],old);self.assertEqual(p['freshness'],'stale')
        self.assertEqual(p['status'],'error');self.assertIsNone(p['periods']['5h']['remaining_percent'])


if __name__=='__main__':unittest.main()
