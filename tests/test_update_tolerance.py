"""Unavailable data must not block healthy providers or cause refresh flapping."""
import copy
from datetime import timedelta
import unittest

from scheduler.rules import display_snapshot,decide_refresh
from scheduler.runner import load_config
from tests.test_dashboard_preflight import valid_data
from tests.test_dashboard import NOW
from tests.test_automation import SUBSCRIPTION


class ToleranceRulesTests(unittest.TestCase):
    def setUp(self):
        self.data=valid_data();self.config=load_config()
        self.good=display_snapshot(self.data,SUBSCRIPTION,NOW)
        self.previous={'at':NOW.isoformat(),'summary':self.good}

    def missing(self,*keys):
        data=copy.deepcopy(self.data)
        for key in keys:data['providers'][key]['status']='auth_required'
        return data

    def test_single_failure_missing_cards_and_resets_do_not_bypass_120_minutes(self):
        failed=self.missing('codex','joyagent')
        current=display_snapshot(failed,SUBSCRIPTION,NOW+timedelta(minutes=30))
        result=decide_refresh(current,self.previous,self.config,NOW+timedelta(minutes=30))
        self.assertFalse(result['refresh']);self.assertNotIn('health_changed',result['reasons'])
        self.assertEqual(current['view']['codex']['5h'],'--')
        self.assertNotIn('joyagent',current['events']['health'])

    def test_sustained_failure_is_allowed_to_show_missing_values_after_normal_interval(self):
        now=NOW+timedelta(minutes=120)
        current=display_snapshot(self.missing('codex','joyagent'),SUBSCRIPTION,now)
        self.assertTrue(decide_refresh(current,self.previous,self.config,now)['refresh'])

    def test_recovery_does_not_flip_screen_back_immediately(self):
        bad=display_snapshot(self.missing('codex'),SUBSCRIPTION,NOW)
        previous={'at':NOW.isoformat(),'summary':bad}
        now=NOW+timedelta(minutes=30)
        recovered=display_snapshot(self.data,SUBSCRIPTION,now)
        self.assertFalse(decide_refresh(recovered,previous,self.config,now)['refresh'])
        self.assertTrue(decide_refresh(recovered,previous,self.config,NOW+timedelta(minutes=120))['refresh'])

    def test_important_healthy_platform_change_still_bypasses_normal_interval(self):
        failed=self.missing('codex','joyagent')
        failed['providers']['deepseek']['available_balance']='17.00'
        now=NOW+timedelta(minutes=30)
        result=decide_refresh(display_snapshot(failed,SUBSCRIPTION,now),self.previous,self.config,now)
        self.assertTrue(result['refresh'])
        self.assertIn('balance_threshold:deepseek',result['reasons'])

    def test_existing_300_second_debounce_still_applies_to_important_changes(self):
        changed=copy.deepcopy(self.data);changed['providers']['codex']['reset_credits']=0
        now=NOW+timedelta(minutes=4)
        self.assertFalse(decide_refresh(display_snapshot(changed,SUBSCRIPTION,now),self.previous,self.config,now)['refresh'])


if __name__=='__main__':unittest.main()
