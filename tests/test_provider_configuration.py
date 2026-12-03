"""Config-driven sources, rendering and scheduler safety. Entirely offline."""
import copy
from datetime import timedelta
from decimal import Decimal
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator, FormatChecker
from scheduler import runner as automation
from scheduler.rules import display_snapshot, decide_refresh
from dashboard.dashboard_data import ROOT, atomic_json, fingerprint, merge_sources, normalize_provider
from core.provider_registry import enabled_ids, load_registry, load_display, displayed_ids
from renderer.balance_rows import row_value
from renderer.render_dashboard import render_dashboard
from collectors import gpteam_collector as gp, sheepapi_collector as sheep
from collectors.readonly_usage import query
from tests.test_dashboard import NOW, FIXTURES, snapshot_document


def usage_raw(**kwargs):
    return {'type':'account_value', 'status':'ok', 'updated_at':NOW.isoformat(), 'collected_at':NOW.isoformat(),
            'available_value':'12.34567', 'unit':'USD', 'source':'readonly_api', 'value_kind':'spendable_quota',
            'unlimited':False, **kwargs}


class UsageContractTests(unittest.TestCase):
    def test_gp_only_spendable_quota_never_cash_balance(self):
        self.assertIsNone(gp.parse_usage({'balance':Decimal('999'),'unit':'USD'}))
        result = gp.parse_usage({'available_quota':Decimal('2.123456789'), 'unit':'USD','balance':Decimal('999')})
        self.assertEqual(result['available_value'],'2.123456789')
        self.assertEqual(result['value_kind'],'spendable_quota')
        self.assertEqual(gp.parse_usage({'remaining':0,'unit':'USD'})['available_value'],'0')

    def test_gp_unlimited_requires_explicit_documented_display_and_unit(self):
        self.assertIsNone(gp.parse_usage({'available_quota':-1,'unit':'USD'}))
        self.assertIsNone(gp.parse_usage({'available_quota':-2,'unit':'USD','available_quota_display':'unlimited'}))
        result=gp.parse_usage({'available_quota':-1,'unit':'USD','available_quota_display':'unlimited'})
        self.assertTrue(result['unlimited']);self.assertIsNone(result['available_value'])
        self.assertIsNone(gp.parse_usage({'available_quota':1}))

    def test_invalid_boolean_nonfinite_and_auth_cannot_publish(self):
        for value in (True,'NaN','Infinity',{},None):
            self.assertIsNone(gp.parse_usage({'available_quota':value,'unit':'USD'}))
            self.assertIsNone(sheep.parse_usage({'balance':value}))
        self.assertIsNone(gp.parse_usage({'isValid':False,'available_quota':10,'unit':'USD'}))
        self.assertIsNone(sheep.parse_usage({'isValid':False,'balance':10}))
        self.assertIsNone(sheep.parse_usage({'status':'expired','balance':10}))

    def test_sheep_wallet_key_limit_and_subscription_are_distinct(self):
        wallet=sheep.parse_usage({'balance':Decimal('5.123456')})
        self.assertEqual((wallet['value_kind'],wallet['unit'],wallet['available_value']),('account_wallet','CNY','5.123456'))
        key=sheep.parse_usage({'mode':'quota_limited','quota':{'remaining':Decimal('2.1')},'balance':999})
        self.assertEqual((key['value_kind'],key['available_value']),('key_quota','2.1'))
        self.assertIsNone(sheep.parse_usage({'mode':'quota_limited','balance':999}))
        subscription=sheep.parse_usage({'balance':999,'subscription':{'daily_limit_usd':Decimal('10'), 'daily_usage_usd':Decimal('2.25'),
            'monthly_limit_usd':Decimal('100'),'monthly_usage_usd':Decimal('8')}})
        self.assertEqual((subscription['value_kind'],subscription['available_value'],subscription['display_period']),('subscription_quota','7.75','daily'))
        self.assertEqual(subscription['windows']['monthly']['remaining'],'92')
        self.assertIsNone(sheep.parse_usage({'subscription':{},'balance':999}))

    def test_http_single_get_no_redirects_no_paid_call_no_secret_output(self):
        secret='PRIVATE_KEY_CANARY_0123456789'
        response=SimpleNamespace(status_code=200,content=b'{"available_quota":12.123456789123456789,"unit":"USD","token":"PRIVATE_RESPONSE"}')
        with patch.dict(os.environ,{'TEST_USAGE_KEY':secret}),patch('collectors.readonly_usage.requests.get',return_value=response) as get:
            result=query('TEST_USAGE_KEY',gp.URL,gp.parse_usage)
        get.assert_called_once()
        self.assertEqual(get.call_args.args,(gp.URL,))
        self.assertIs(get.call_args.kwargs['allow_redirects'],False)
        self.assertEqual(result['available_value'],'12.123456789123456789')
        self.assertNotIn(secret,json.dumps(result));self.assertNotIn('PRIVATE_RESPONSE',json.dumps(result))

    def test_missing_key_and_failed_auth_or_http_do_not_publish_zero(self):
        with patch.dict(os.environ,{'TEST_USAGE_KEY':''}),patch('collectors.readonly_usage.requests.get') as get:
            result=query('TEST_USAGE_KEY',gp.URL,gp.parse_usage)
        self.assertEqual(result['status'],'not_configured');get.assert_not_called()
        for status in (401,403,429,500,302):
            with patch.dict(os.environ,{'TEST_USAGE_KEY':'PRIVATE_KEY_CANARY'}),patch('collectors.readonly_usage.requests.get',return_value=SimpleNamespace(status_code=status)) as get:
                result=query('TEST_USAGE_KEY',gp.URL,gp.parse_usage)
            self.assertEqual(get.call_count,1)
            self.assertEqual(result['status'],'auth_required' if status in (401,403) else 'error')
            self.assertIsNone(result['available_value']);self.assertIsNone(result['updated_at'])


class ConfigurationTests(unittest.TestCase):
    def test_defaults_disable_retired_and_bind_new_rows_once(self):
        self.assertNotIn('joyagent',enabled_ids());self.assertNotIn('volcengine_agent_plan',enabled_ids())
        self.assertNotIn('sheepapi',enabled_ids())
        sections=load_display()
        self.assertEqual([r['label'] for r in sections['api_balance']['rows']],['DeepSeek','API 2','API 3','API 4'])
        self.assertEqual([r['provider'] for r in sections['claude_sources']['rows']],['gpteam','halion','codekey'])
        self.assertEqual(displayed_ids().count('halion'),1)
        config=automation.load_config()
        self.assertEqual((config['query_interval_minutes'],config['minimum_refresh_minutes'],config['debounce_seconds'],config['send_retries']),(30,120,300,0))

    def test_registered_collector_and_auth_reference_are_used(self):
        from core.provider_registry import collect_registered
        registry=load_registry();registry['gpteam']['auth_ref']='env:ANOTHER_LOCAL_KEY'
        with patch('core.provider_registry.load_registry',return_value=registry),patch.object(gp,'collect',return_value={'status':'not_configured'}) as collect:
            self.assertEqual(collect_registered('gpteam')['status'],'not_configured')
        collect.assert_called_once_with(api_key_env='ANOTHER_LOCAL_KEY')

    def test_default_batch_never_queries_retired_or_sends_notices(self):
        from collectors import collect_all
        with TemporaryDirectory() as folder,patch.object(collect_all,'_collect_one',return_value={'status':'error'}) as collect,patch('collectors.common.load_env_file'),patch('collectors.common.setup_logging'),patch('sys.stdout',io.StringIO()):
            collect_all.main(['--output',str(Path(folder)/'usage.json')])
        self.assertEqual([c.args[0] for c in collect.call_args_list],[key for key in enabled_ids() if key!='codex'])
        from collectors.joyagent_session import record_session
        with TemporaryDirectory() as folder:
            notify=Mock()
            record_session({'status':'auth_required'},[],Path(folder)/'profile',root=Path(folder),notify=notify)
            notify.assert_not_called();self.assertFalse((Path(folder)/'JOYAGENT_LOGIN_REQUIRED.txt').exists())

    def test_disabled_profiles_and_source_caches_are_untouched_by_merge(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'usage.json';path.write_bytes((FIXTURES/'handoff_ai_usage.json').read_bytes());before=path.read_bytes()
            merged=merge_sources(FIXTURES/'handoff_codex_quota.json',path,Path(folder)/'none',now=NOW)
            self.assertEqual(path.read_bytes(),before)
        self.assertNotIn('joyagent',merged['providers']);self.assertNotIn('volcengine_agent_plan',merged['providers'])

    def test_standard_value_schema_privacy_zero_failure_partial_and_ttl(self):
        schema=json.loads((ROOT/'schemas/dashboard.schema.json').read_text(encoding='utf-8'))
        for key in ('gpteam','sheepapi','codekey','future_source'):
            raw=usage_raw(available_value='0',token='PRIVATE_CANARY',cookie='PRIVATE_CANARY')
            p=normalize_provider(key,raw,now=NOW)
            doc={**snapshot_document(),'providers':{key:p}}
            Draft202012Validator(schema,format_checker=FormatChecker()).validate(doc)
            self.assertEqual(p['available_value'],'0');self.assertNotIn('PRIVATE_CANARY',json.dumps(p))
            self.assertEqual(normalize_provider(key,raw,now=NOW+timedelta(hours=7))['freshness'],'stale')
            failed=normalize_provider(key,raw,{'status':'auth_required','collected_at':NOW.isoformat(),'source_fingerprint':fingerprint(raw)},now=NOW)
            self.assertIsNone(failed['available_value']);self.assertEqual(failed['last_successful_collection_at'],NOW.isoformat())
            raw['status']='partial'
            self.assertEqual(normalize_provider(key,raw,now=NOW)['status'],'partial')

    def test_registry_ttl_controls_merge_and_preflight(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'usage.json';atomic_json(path,{'providers':{'gpteam':usage_raw()}})
            registry={'gpteam':{**load_registry()['gpteam'],'cache_ttl_minutes':1}}
            data=merge_sources(Path(folder)/'codex',path,Path(folder)/'none',registry=registry,now=NOW+timedelta(minutes=2))
            self.assertEqual(data['providers']['gpteam']['freshness'],'stale')
        from dashboard.check_dashboard import check_dashboard
        p=normalize_provider('gpteam',usage_raw(),now=NOW)
        with patch('dashboard.check_dashboard.load_registry',return_value=registry):
            result=check_dashboard({'providers':{'gpteam':p}},now=NOW+timedelta(minutes=2))
        self.assertFalse(result['allowed'])

    def test_names_order_and_platform_movement_use_config_only(self):
        data=snapshot_document();data['providers']['gpteam']=normalize_provider('gpteam',usage_raw(),now=NOW)
        sections=copy.deepcopy(load_display())
        a=sections['api_balance']['rows'];b=sections['claude_sources']['rows']
        a[1],b[0]=b[0],a[1]
        a[1]['label']='Renamed'
        b.reverse()
        with patch('renderer.templates.dashboard_v1.load_display',return_value=sections):
            _,bounds=render_dashboard(data,now=NOW)
        renamed=next(t for t in bounds if t['text']=='Renamed')
        self.assertLess(renamed['box'][0],240);self.assertLess(renamed['box'][1],178)
        self.assertIn('$12.35',[t['text'] for t in bounds])
        self.assertNotIn('GPTeam',[t['text'] for t in bounds])

    def test_disabled_sources_do_not_affect_refresh_and_unknowns_do_not_flap(self):
        data=snapshot_document();config=automation.load_config()
        old=display_snapshot(data,{'expires_at':'2026-11-18T00:00:00Z'},NOW)
        changed=copy.deepcopy(data)
        changed['providers']['joyagent']['available_points']='0'
        changed['providers']['volcengine_agent_plan']['periods']['5h']['remaining_percent']=0
        current=display_snapshot(changed,{'expires_at':'2026-12-30T00:00:00Z'},NOW+timedelta(hours=3))
        self.assertEqual(old,current)
        self.assertFalse(decide_refresh(current,{'at':NOW.isoformat(),'summary':old},config,NOW+timedelta(hours=3))['refresh'])

    def test_saved_json_checkpoint_does_not_manufacture_a_display_change(self):
        data=snapshot_document();config=automation.load_config()
        old=json.loads(json.dumps(display_snapshot(data,{},NOW)))
        current=display_snapshot(data,{},NOW+timedelta(hours=3))
        result=decide_refresh(current,{'at':NOW.isoformat(),'summary':old},config,NOW+timedelta(hours=3))
        self.assertEqual(result,{'refresh':False,'reasons':['display_unchanged']})

    def test_new_provider_threshold_failure_recovery_and_debounce(self):
        data=snapshot_document();data['providers']['gpteam']=normalize_provider('gpteam',usage_raw(),now=NOW)
        config=automation.load_config();previous={'at':NOW.isoformat(),'summary':display_snapshot(data,{},NOW)}
        changed=copy.deepcopy(data);changed['providers']['gpteam']['available_value']='10'
        when=NOW+timedelta(minutes=30)
        result=decide_refresh(display_snapshot(changed,{},when),previous,config,when)
        self.assertIn('balance_threshold:gpteam',result['reasons'])
        self.assertFalse(decide_refresh(display_snapshot(changed,{},NOW),previous,config,NOW+timedelta(minutes=4))['refresh'])
        changed['providers']['gpteam']['status']='auth_required'
        current=display_snapshot(changed,{},when)
        self.assertFalse(decide_refresh(current,previous,config,when)['refresh'])
        self.assertTrue(decide_refresh(current,previous,config,NOW+timedelta(minutes=120))['refresh'])

    def test_different_quota_kinds_are_not_subtracted_as_wallet_amounts(self):
        data=snapshot_document();data['providers']['codekey']=normalize_provider('codekey',usage_raw(value_kind='account_wallet'),now=NOW)
        previous={'at':NOW.isoformat(),'summary':display_snapshot(data,{},NOW)}
        data['providers']['codekey'].update(value_kind='key_quota',available_value='1')
        now=NOW+timedelta(minutes=30)
        result=decide_refresh(display_snapshot(data,{},now),previous,automation.load_config(),now)
        self.assertIn('quota_mode_changed:codekey',result['reasons'])
        self.assertNotIn('balance_threshold:codekey',result['reasons'])

    def test_config_threshold_override_and_query_period_are_honored(self):
        config=automation.load_config();registry=load_registry()
        registry['deepseek']['important_change']='100'
        data=snapshot_document();previous={'at':NOW.isoformat(),'summary':display_snapshot(data,{},NOW)}
        changed=copy.deepcopy(data);changed['providers']['deepseek']['available_balance']='15'
        with patch('scheduler.rules.load_registry',return_value=registry):
            self.assertFalse(decide_refresh(display_snapshot(changed,{},NOW),previous,config,NOW+timedelta(minutes=30))['refresh'])
        for entry in registry.values():entry['query_interval_minutes']=60
        with TemporaryDirectory() as folder,patch.object(automation,'ROOT',Path(folder)),patch.object(automation,'load_registry',return_value=registry),patch.object(automation,'STATE_DIR',Path(folder)/'data/automation'),patch.object(automation,'_run',side_effect=AssertionError('Recent query must be reused')):
            now=automation.clock().isoformat()
            atomic_json(Path(folder)/'data/collection_attempts.json',{'providers':{k:{'status':'ok','collected_at':now} for k in enabled_ids()}})
            results=automation.collect_once(config,'test')
            self.assertEqual(set(results),set(enabled_ids()))

    def test_default_thirty_minute_provider_queries_do_not_become_hourly(self):
        registry={'deepseek':load_registry()['deepseek']}
        with TemporaryDirectory() as folder,patch.object(automation,'ROOT',Path(folder)),patch.object(automation,'load_registry',return_value=registry),patch.object(automation,'STATE_DIR',Path(folder)/'data/automation'),patch.object(automation,'_run',return_value=SimpleNamespace(returncode=0)) as run:
            last=(automation.clock()-timedelta(minutes=26)).isoformat()
            atomic_json(Path(folder)/'data/collection_attempts.json',{'providers':{'deepseek':{'status':'ok','collected_at':last}}})
            automation.collect_once(automation.load_config(),'test')
            run.assert_called_once()

    def test_large_values_missing_sources_and_subscription_fit_three_colors(self):
        data=snapshot_document()
        data['providers']['gpteam']=normalize_provider('gpteam',usage_raw(available_value='9999999.123'),now=NOW)
        data['providers']['codekey']=normalize_provider('codekey',usage_raw(value_kind='subscription_quota',display_period='monthly',unit='CNY'),now=NOW)
        image,bounds=render_dashboard(data,now=NOW)
        self.assertEqual(image.size,(400,300));self.assertEqual(len(image.getcolors(4)),3)
        for item in bounds:
            x,y,z,w=item['ink'];a,b,c,d=item['box']
            self.assertTrue(a<=x<=z<=c and b<=y<=w<=d,item)
        for i,item in enumerate(bounds):
            a,b,c,d=item['ink']
            for other in bounds[i+1:]:
                x,y,z,w=other['ink']
                self.assertFalse(max(a,x)<min(c,z) and max(b,y)<min(d,w),(item,other))


if __name__=='__main__':unittest.main()
