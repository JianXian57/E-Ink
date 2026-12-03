"""Auth/session regressions; no real credentials, browser/network or BLE operations."""
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from collectors import joyagent_collector as joy
from collectors.joyagent_session import record_session

GOOD = {"code": 0, "data": {"pointsIssueRecordMap": {"test": 17.25}}}


class ResponseTests(unittest.TestCase):
    def test_code_zero_guest_userinfo_does_not_mean_logged_in_or_require_parsing_new_ids(self):
        for data in (None,{}, {'userId':None}):
            self.assertFalse(joy._userinfo_authenticated({'code':0,'data':data}))
        self.assertTrue(joy._userinfo_authenticated({'code':0,'data':{'userId':'PRIVATE'}}))
    def test_http_200_business_401_is_auth_required(self):
        self.assertEqual(joy._classify_response(200, joy.API_BASE, '{"code":401}')[1], "auth_required")

    def test_http_errors_and_verification_are_distinct(self):
        for status, body, kind in ((401, '{}', 'auth_required'), (403, '{}', 'forbidden'),
                (403, '<html>captcha</html>', 'verification_required'), (429, '{}', 'rate_limited'),
                (403, '{"msg":"captcha"}', 'verification_required'),
                (200, '{"code":1004,"msg":"需要安全验证"}', 'verification_required'),
                (503, '<html>maintenance</html>', 'server_error'), (200, '<html>maintenance</html>', 'unexpected_response'),
                (200, '<html>立即登录</html>', 'auth_required')):
            self.assertEqual(joy._classify_response(status, joy.API_BASE, body)[1], kind)

    def test_network_and_timeout_never_become_auth_required_or_expose_error(self):
        for error, kind in ((RuntimeError('secret-cookie network refused'), 'network_error'), (TimeoutError('secret-token'), 'timeout')):
            page = Mock(); page.request.get.side_effect = error
            diagnostics = []
            self.assertEqual(joy._request_json(page, 'GET', joy.API_BASE+joy.POINTS_LIST_PATH, diagnostics=diagnostics), (None, kind))
            self.assertNotIn('secret-', json.dumps(diagnostics))

    def test_request_diagnostics_exclude_response_secrets(self):
        page = Mock()
        page.request.get.return_value = Mock(status=200, url=joy.API_BASE, text=lambda: '{"code":401,"token":"SECRET","data":{"userId":"PRIVATE"}}')
        diagnostics = []
        joy._request_json(page, 'GET', joy.API_BASE+joy.POINTS_LIST_PATH, diagnostics=diagnostics)
        self.assertEqual(diagnostics[0]['business_code'], 401)
        self.assertNotIn('SECRET', json.dumps(diagnostics)); self.assertNotIn('PRIVATE', json.dumps(diagnostics))

    def test_only_exact_official_server_directed_renewal_is_allowed(self):
        url = 'https://ssojdc.jd.com/sso/replaceCredential'
        self.assertEqual(joy._renewal_url({'code':401,'data':{'redirectUrl':url+'?private=value'}}), url)
        for value in ('https://ssojdc.jd.com.evil.test/sso/replaceCredential', 'http://ssojdc.jd.com/sso/replaceCredential',
                      'https://evil.test/?next='+url, url+'/unexpected'):
            self.assertIsNone(joy._renewal_url({'code':401,'data':{'redirectUrl':value}}))
        self.assertIsNone(joy._renewal_url({'code':0,'data':{'redirectUrl':url}}))


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url='about:blank'); self.page.is_closed.return_value = False
        self.context = Mock(pages=[self.page])
        self.manager = Mock(); self.manager.chromium.launch_persistent_context.return_value = self.context
        self.launcher = patch('playwright.sync_api.sync_playwright')
        self.launcher.start().return_value.start.return_value = self.manager

    def tearDown(self): self.launcher.stop()

    def run_query(self, responses, *, interactive=False):
        self.diagnostics = []
        with patch.object(joy, '_request_json', side_effect=responses) as request:
            result = joy._collect_guarded(interactive_login=interactive, diagnostics=self.diagnostics)
        return result, request

    def test_valid_session_reuses_profile_and_avoids_spa_or_login(self):
        result, request = self.run_query([(GOOD, 'json'), ({'code':0,'data':{'list':[]}}, 'json')])
        self.assertEqual(result['remaining_points'], 17.25)
        self.assertEqual(result['status'], 'ok'); self.page.goto.assert_not_called()
        self.assertEqual(request.call_count, 2)
        self.manager.chromium.launch_persistent_context.assert_called_once()
        self.assertEqual(self.manager.chromium.launch_persistent_context.call_args.args[0], joy.get_profile_dir())
        self.context.close.assert_called_once()

    def test_expired_session_does_not_load_logout_spa_or_open_login_window(self):
        result, request = self.run_query([({'code':401}, 'auth_required'), ({'code':401}, 'auth_required')])
        self.assertEqual(result['status'], 'auth_required'); self.assertIsNone(result['remaining_points'])
        self.assertIsNone(result['updated_at']); self.page.goto.assert_not_called()
        self.assertTrue(self.manager.chromium.launch_persistent_context.call_args.kwargs['headless'])
        self.assertEqual(request.call_count, 2)

    def test_official_renewal_is_attempted_once_only_when_server_requests_it(self):
        url = 'https://ssojdc.jd.com/sso/replaceCredential'
        result, request = self.run_query([({'code':401}, 'auth_required'),
            ({'code':401, 'data':{'loginUrl':url}}, 'auth_required'), (GOOD,'json'), ({'code':0},'json')])
        self.assertEqual(result['status'], 'ok')
        self.page.goto.assert_called_once_with(url, wait_until='domcontentloaded', timeout=joy.PAGE_TIMEOUT_MS)
        self.assertEqual(request.call_count, 4)

    def test_network_or_forbidden_cannot_use_dom_or_trigger_sms(self):
        for kind in ('network_error','timeout','forbidden','rate_limited','server_error'):
            self.page.reset_mock()
            with patch.object(joy, '_read_points_from_dom', side_effect=AssertionError('No stale DOM fallback')):
                result, request = self.run_query([(None,kind)])
            self.assertEqual(result['status'], 'error'); self.assertIsNone(result['remaining_points'])
            self.page.goto.assert_not_called(); self.assertEqual(request.call_count,1)

    def test_failed_official_renewal_keeps_auth_required_for_one_local_notice(self):
        from playwright.sync_api import TimeoutError as BrowserTimeout
        self.page.goto.side_effect = BrowserTimeout('private redirect query must not be logged')
        url='https://ssojdc.jd.com/sso/replaceCredential'
        result, request = self.run_query([({'code':401},'auth_required'),({'code':401,'data':{'loginUrl':url}},'auth_required')])
        self.assertEqual(result['status'],'auth_required')
        self.assertEqual(self.diagnostics[-1]['kind'],'official_renewal_failed')
        self.assertNotIn('private',json.dumps(self.diagnostics))
        self.page.goto.assert_called_once();self.assertEqual(request.call_count,2)

    def test_manual_closed_window_does_not_reopen_or_claim_success(self):
        self.context.pages = []
        self.assertIsNone(joy._wait_for_manual_login(self.page,self.context,[]))
        self.context.new_page.assert_not_called()

    def test_manual_new_tab_is_selected_and_success_requires_points_api(self):
        closed = Mock(); closed.is_closed.return_value = True
        self.page.url = 'https://joyagent.jd.com/pl/points-mall'
        self.page.inner_text.return_value = '17.25 购买积分'
        with patch.object(joy, '_request_json', return_value=(GOOD,'json')):
            self.assertEqual(joy._wait_for_manual_login(closed,self.context,[]),(self.page,GOOD))
        self.page.bring_to_front.assert_not_called()

    def test_new_joyagent_tab_is_selected_even_when_original_tab_stays_open(self):
        guest = Mock(url='https://joyagent.jd.com/pl/points-mall'); guest.is_closed.return_value = False
        self.page.url = 'https://joyagent.jd.com/pl/points-mall'
        self.context.pages=[guest,self.page]
        self.assertIs(joy._live_page(self.context,guest),self.page)

    def test_manual_auth_failure_launches_only_one_window(self):
        with patch.object(joy,'_wait_for_manual_login',return_value=None):
            result,_=self.run_query([({'code':401},'auth_required'),({'code':401},'auth_required')],interactive=True)
        self.assertEqual(result['status'],'auth_required')
        self.manager.chromium.launch_persistent_context.assert_called_once()
        self.assertFalse(self.manager.chromium.launch_persistent_context.call_args.kwargs['headless'])
        self.page.goto.assert_called_once()


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        enabled = patch('core.provider_registry.is_enabled', return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)

    def test_metadata_does_not_read_cookie_values_or_localstorage_contents(self):
        import sqlite3
        from contextlib import closing
        from collectors.joyagent_session import profile_metadata
        with TemporaryDirectory() as temp:
            root=Path(temp);folder=root/'Default/Network';folder.mkdir(parents=True)
            with closing(sqlite3.connect(folder/'Cookies')) as db:
                db.execute('CREATE TABLE cookies(host_key TEXT,is_persistent INTEGER,value TEXT,encrypted_value BLOB)')
                db.execute('INSERT INTO cookies VALUES (?,?,?,?)',('.jd.com',1,'SECRET',b'PRIVATE'))
                db.commit()
            result=profile_metadata(root)
            self.assertEqual(result['cookies'][0]['count'],1)
            self.assertNotIn('SECRET',json.dumps(result));self.assertNotIn('PRIVATE',json.dumps(result))
    def test_relative_override_is_project_relative_not_working_directory(self):
        with patch.dict(os.environ, {'JOYAGENT_PROFILE_DIR':'data/joyagent_profile'}):
            self.assertEqual(Path(joy.get_profile_dir()), (joy.PROJECT_ROOT/'data/joyagent_profile').resolve())

    def test_one_shared_lock_covers_manual_login_and_background_query(self):
        from core.runtime_checks import profile_query_lock
        with TemporaryDirectory() as temp:
            profile = Path(temp)/'profile'; profile.mkdir()
            sentinel = profile/'cookie_sentinel'; sentinel.write_text('original')
            with patch.object(joy,'get_profile_dir',return_value=str(profile)), \
                 patch('core.runtime_checks.require_user_context'), patch('core.runtime_checks.require_decryptable_profile'), \
                 patch('collectors.joyagent_session.record_guard_failure'), \
                 patch('core.runtime_checks.require_profile_idle'), patch.object(joy,'_collect_guarded') as inner:
                with profile_query_lock(profile):
                    self.assertEqual(joy.collect(interactive_login=True)['status'],'error')
                    self.assertEqual(joy.collect()['status'],'error')
                inner.assert_not_called()
            self.assertEqual(sentinel.read_text(),'original')

    def test_notice_only_once_per_outage_and_rearmed_after_real_success(self):
        with TemporaryDirectory() as temp:
            root=Path(temp); notify=Mock(return_value=True)
            auth={'status':'auth_required'}; profile=root/'profile'
            for _ in range(4):record_session(auth,[],profile,root=root,notify=notify)
            self.assertEqual(notify.call_count,1)
            reminder=root/'JOYAGENT_LOGIN_REQUIRED.txt';self.assertTrue(reminder.exists())
            record_session({'status':'error'},[],profile,root=root,notify=notify)
            record_session(auth,[],profile,root=root,notify=notify)
            self.assertEqual(notify.call_count,1)
            record_session({'status':'ok'},[],profile,root=root,notify=notify)
            self.assertFalse(reminder.exists())
            record_session(auth,[],profile,root=root,notify=notify)
            self.assertEqual(notify.call_count,2)

    def test_manual_window_and_notification_failure_do_not_repeat_notifications(self):
        with TemporaryDirectory() as temp:
            root=Path(temp); notify=Mock(return_value=False)
            record_session({'status':'auth_required'},[],root/'profile',interactive=True,root=root,notify=notify)
            notify.assert_not_called()
            for _ in range(2):record_session({'status':'auth_required'},[],root/'profile',root=root,notify=notify)
            self.assertEqual(notify.call_count,1)
            self.assertTrue((root/'JOYAGENT_LOGIN_REQUIRED.txt').exists())


if __name__ == '__main__': unittest.main()
