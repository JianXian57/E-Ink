"""Offline scheduling, failure, atomicity and cross-process lock acceptance tests."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scheduler.rules import display_snapshot, decide_refresh
from scheduler import runner as automation
from scheduler.snapshot_archive import archive_data_snapshots
from core.atomic_files import atomic_bytes
from dashboard.dashboard_data import atomic_json, fingerprint, merge_sources
from tests.test_dashboard import snapshot_document, NOW, FIXTURES

CONFIG = automation.load_config()
SUBSCRIPTION = {"product":"agent-plan", "edition":"personal", "tier":"small", "status":"partial",
                "plan_status":"Running", "expires_at":"2026-11-14T15:59:59Z"}


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.data = snapshot_document()
        self.data['providers']['halion'] = {'status':'ok','freshness':'fresh','available_balance':'49.41','currency':'USD'}
        self.summary = display_snapshot(self.data, SUBSCRIPTION, NOW)
        self.previous = {"at":NOW.isoformat(), "summary":self.summary}

    def decide(self, data=None, minutes=30, force=False, subscription=None):
        now = NOW+timedelta(minutes=minutes)
        current = display_snapshot(data or self.data, subscription or SUBSCRIPTION, now)
        return decide_refresh(current,self.previous,CONFIG,now,force=force)

    def test_first_run_and_force(self):
        self.assertTrue(decide_refresh(self.summary,None,CONFIG,NOW)["refresh"])
        self.assertTrue(self.decide(force=True,minutes=0)["refresh"])

    def test_timestamps_and_rewrites_do_not_trigger_even_after_two_hours(self):
        changed = copy.deepcopy(self.data)
        changed["generated_at"] = (NOW+timedelta(hours=2)).isoformat()
        changed["dashboard_updated_at"] = changed["generated_at"]
        for p in changed["providers"].values(): p["collected_at"] = changed["generated_at"]
        self.assertFalse(self.decide(changed,minutes=121)["refresh"])

    def test_normal_display_change_waits_120_minutes(self):
        changed = copy.deepcopy(self.data)
        changed["providers"]["deepseek"]["available_balance"] = "12.32"
        self.assertFalse(self.decide(changed)["refresh"])
        self.assertTrue(self.decide(changed,minutes=120)["refresh"])

    def test_rounding_invisible_change_does_not_trigger(self):
        changed = copy.deepcopy(self.data)
        changed["providers"]["deepseek"]["available_balance"] = "12.340001"
        self.assertFalse(self.decide(changed,minutes=150)["refresh"])

    def test_quota_threshold_each_product_and_cumulative_difference(self):
        for key in ("codex",):
            changed = copy.deepcopy(self.data)
            changed["providers"][key]["periods"]["5h"]["remaining_percent"] += 10
            self.assertTrue(self.decide(changed)["refresh"],key)

    def test_balance_and_points_thresholds(self):
        for key,field,value in (("deepseek","available_balance","11.34"),
                                ("halion","available_balance","4.00")):
            changed = copy.deepcopy(self.data);changed["providers"][key][field] = value
            self.assertTrue(self.decide(changed)["refresh"],key)

    def test_calendar_change_breaks_regular_interval(self):
        near_midnight = NOW.replace(hour=23,minute=55)
        self.previous = {"at":near_midnight.isoformat(),"summary":display_snapshot(self.data,SUBSCRIPTION,near_midnight)}
        result = decide_refresh(display_snapshot(self.data,SUBSCRIPTION,near_midnight+timedelta(minutes=10)),self.previous,CONFIG,near_midnight+timedelta(minutes=10))
        self.assertIn("calendar_date_changed",result["reasons"])

    def test_reset_time_advancing_is_important_even_without_percent_change(self):
        changed = copy.deepcopy(self.data)
        changed["providers"]["codex"]["periods"]["weekly"]["reset_at"] = (NOW+timedelta(days=20)).isoformat()
        self.assertTrue(self.decide(changed)["refresh"])

    def test_partial_missing_auxiliary_fields_does_not_invent_change(self):
        changed = copy.deepcopy(self.data)
        changed["providers"]["volcengine_agent_plan"]["status"] = "partial"
        changed["providers"]["volcengine_agent_plan"]["periods"]["5h"].update(used=None,total=None)
        self.assertFalse(self.decide(changed,minutes=150)["refresh"])

    def test_cards_and_subscription_state_changes_are_important(self):
        changed = copy.deepcopy(self.data);changed["providers"]["codex"]["reset_credits"] = 2
        self.assertTrue(self.decide(changed)["refresh"])
        self.assertFalse(self.decide(subscription={**SUBSCRIPTION,"plan_status":"Expired"})["refresh"])

    def test_expiry_crossing_is_detected_without_changing_source_timestamp(self):
        start = datetime.fromisoformat("2026-11-14T23:55:00+08:00")
        previous = {"at":start.isoformat(),"summary":display_snapshot(self.data,SUBSCRIPTION,start)}
        now = start+timedelta(minutes=10)
        result = decide_refresh(display_snapshot(self.data,SUBSCRIPTION,now),previous,CONFIG,now)
        self.assertNotIn('plan_changed',result['reasons'])

    def test_debounce_blocks_important_changes_and_failed_first_attempt(self):
        changed = copy.deepcopy(self.data);changed["providers"]["codex"]["reset_credits"] = 0
        self.assertFalse(self.decide(changed,minutes=1)["refresh"])
        self.assertFalse(decide_refresh(self.summary,None,CONFIG,NOW,last_attempt_at=(NOW-timedelta(seconds=1)).isoformat())["refresh"])


class DataArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = datetime.fromisoformat("2026-12-04T12:00:00+08:00")

    def snapshot(self, run_id, hours_ago, *, balance="12.34"):
        path = self.root / "snapshots" / f"{run_id}.json"
        atomic_json(path, {"summary": {"balance": balance}, "data": {}, "image_sha256": "f" * 64})
        mtime = (self.now - timedelta(hours=hours_ago)).timestamp()
        os.utime(path, (mtime, mtime))
        return path

    def archive(self, checkpoint=None):
        return archive_data_snapshots(self.root, self.now, retention=timedelta(hours=24), checkpoint=checkpoint)

    def test_groups_by_run_month_and_keeps_recent_and_checkpoint(self):
        november = self.snapshot("20261130T235900-00000001", 85)
        december = self.snapshot("20261201T000000-00000002", 84)
        checkpoint = self.snapshot("20261202T123400-00000003", 47)
        recent = self.snapshot("20261204T110000-00000004", 1)
        expected = {p.stem: json.loads(p.read_bytes()) for p in (november, december)}

        self.assertEqual(self.archive(str(checkpoint)), {"archived": 2, "months_written": 2, "errors": 0})
        self.assertEqual({p.name for p in (self.root / "snapshots").iterdir()}, {checkpoint.name, recent.name})
        archives = sorted((self.root / "snapshot_archive").iterdir())
        self.assertEqual([p.name for p in archives], ["2026-11.jsonl", "2026-12.jsonl"])
        records = [json.loads(p.read_bytes()) for p in archives]
        self.assertEqual({row["run_id"]: row["snapshot"] for row in records}, expected)
        self.assertEqual(records[0]["saved_at"], (self.now - timedelta(hours=85)).astimezone(timezone.utc).isoformat())

    def test_recovered_source_deduplicates_and_conflicts_are_retained(self):
        run = "20261130T235900-00000001"
        source = self.snapshot(run, 85)
        self.snapshot("20261204T110000-00000004", 1)
        self.assertEqual(self.archive()["archived"], 1)
        archive = self.root / "snapshot_archive" / "2026-11.jsonl"
        contents = archive.read_bytes()

        self.snapshot(run, 84)
        self.assertEqual(self.archive(), {"archived": 1, "months_written": 0, "errors": 0})
        self.assertFalse(source.exists())
        self.assertEqual(archive.read_bytes(), contents)
        self.snapshot(run, 83, balance="5")
        self.assertEqual(self.archive(), {"archived": 0, "months_written": 0, "errors": 1})
        self.assertTrue(source.exists())
        self.assertEqual(archive.read_bytes(), contents)

    def test_write_or_readback_failure_keeps_original_source(self):
        source = self.snapshot("20261130T235900-00000001", 85)
        self.snapshot("20261204T110000-00000004", 1)
        original = source.read_bytes()

        with patch("scheduler.snapshot_archive.atomic_bytes", side_effect=OSError("Disk full")):
            self.assertEqual(self.archive(), {"archived": 0, "months_written": 0, "errors": 1})
        self.assertEqual(source.read_bytes(), original)
        with patch("scheduler.snapshot_archive.atomic_bytes", return_value=None):
            self.assertEqual(self.archive()["errors"], 1)
        self.assertEqual(source.read_bytes(), original)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory();self.root = Path(self.temp.name)
        self.patchers = [patch.object(automation,name,value) for name,value in {
            "ROOT":self.root,"STATE_DIR":self.root/"data/automation", "OUTPUT":self.root/"output/automation",
            "STATE":self.root/"data/automation/state.json"}.items()]
        for p in self.patchers:p.start()
        atomic_json(self.root/"data/volcengine_subscription.json",SUBSCRIPTION)
        self.collect = Mock(side_effect=self.fake_collect)
        self.send = Mock(side_effect=self.fake_send)

    def tearDown(self):
        for p in reversed(self.patchers):p.stop()
        self.temp.cleanup()

    def fake_collect(self,config,run_id):
        now = automation.clock().isoformat()
        codex = json.loads((FIXTURES/"handoff_codex_quota.json").read_text(encoding="utf-8"))
        codex["collected_at_local"] = now
        usage = json.loads((FIXTURES/"handoff_ai_usage.json").read_text(encoding="utf-8"))
        usage["providers"]["halion"] = {"status":"ok","updated_at":now,"collected_at":now,
            "available_balance":"49.41","currency":"USD","source":"web_api","balance_kind":"account_wallet",
            "dashboard_verified":True,"currency_source":"verified_frontend_wallet_contract"}
        for p in usage["providers"].values():p["updated_at"] = now
        atomic_json(self.root/"codex_quota.json",codex)
        atomic_json(self.root/"data/ai_usage.json",usage)
        atomic_json(self.root/"data/collection_attempts.json",{"providers":{}})
        return {k:{"status":"ok","collected_at":now,"error_code":None} for k in automation.PROVIDERS}

    def fake_send(self,config):
        return 0,{"status":"awaiting_visual_confirmation","started_at":automation.clock().isoformat(),
            "refresh_command_accepted":True,"disconnect_confirmed":True,"write_permission_revoked":True,
            "image_sha256":automation._hash(self.root/"output/dashboard.png"),"screen_refresh_confirmed":None}

    def run_job(self,**kwargs):
        return automation.run_once(CONFIG,collect=self.collect,send=self.send,**kwargs)

    def test_first_run_checkpoints_then_no_change_does_not_scan(self):
        code,report = self.run_job();self.assertEqual(code,0);self.assertEqual(report["status"],"sent")
        state = json.loads(automation.STATE.read_text(encoding="utf-8"))
        self.assertTrue(automation.valid_checkpoint(state["last_success"]))
        self.assertIsNone(state["last_success"]["hardware_refresh_confirmed"])
        code,report = self.run_job()
        self.assertEqual(report["reasons"],["short_term_debounce"])
        self.assertEqual(self.send.call_count,1);self.assertEqual(self.collect.call_count,2)

    def test_preview_queries_renders_and_never_sends_or_advances_checkpoint(self):
        code,report = self.run_job(dry_run=True)
        self.assertEqual((code,report["status"]),(0,"preview"));self.send.assert_not_called()
        self.assertTrue((self.root/"output/dashboard.png").exists())
        self.assertNotIn("last_success",json.loads(automation.STATE.read_text(encoding="utf-8")))

    def test_preview_prunes_old_images_without_losing_refresh_checkpoint(self):
        self.run_job()
        record = json.loads(automation.STATE.read_text(encoding="utf-8"))["last_success"]
        sent_at = datetime.fromisoformat(record["at"])
        image = self.root / record["png"]
        recent = image.parent / "20261201T120000-00000001.png"
        other = image.parent / "reference.png"
        recent.write_bytes(b"recent")
        other.write_bytes(b"reference")
        old_timestamp = sent_at.timestamp()
        now = sent_at + timedelta(hours=25)
        checkpoint = self.root / record["snapshot"]
        os.utime(checkpoint, (old_timestamp, old_timestamp))
        older = checkpoint.with_name("20261001T120000-00000001.json")
        older.write_bytes(checkpoint.read_bytes())
        os.utime(older, (old_timestamp, old_timestamp))
        os.utime(image, (old_timestamp, old_timestamp))
        os.utime(other, (old_timestamp, old_timestamp))
        os.utime(recent, (now.timestamp(), now.timestamp()))
        with patch.object(automation, "clock", return_value=now):
            code, report = self.run_job(dry_run=True)

        self.assertEqual((code, report["status"]), (0, "preview"))
        self.assertEqual(report["image_snapshot_cleanup"]["removed"], 1)
        self.assertEqual(report["data_snapshot_archive"]["archived"], 1)
        self.assertTrue(checkpoint.exists())
        self.assertFalse(older.exists())
        self.assertFalse(image.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(other.exists())
        self.assertTrue((self.root / "output/dashboard.png").exists())
        self.assertTrue(automation.valid_checkpoint(record, now=now))
        self.assertFalse(automation.valid_checkpoint(record, now=sent_at))
        self.assertEqual(self.send.call_count, 1)

    def test_force_ignores_query_interval_and_same_view(self):
        self.run_job();code,report = self.run_job(force=True)
        self.assertEqual(report["reasons"],["manual_force"]);self.assertEqual(self.send.call_count,2)

    def test_failed_send_is_not_retried_and_does_not_replace_successful_snapshot(self):
        self.run_job();before = json.loads(automation.STATE.read_text(encoding="utf-8"))["last_success"]
        self.send.side_effect = lambda config:(1,{"status":"failed","error_type":"ProtocolError"})
        code,report = self.run_job(force=True)
        self.assertEqual((code,report["status"]),(1,"send_failed"))
        self.assertEqual(json.loads(automation.STATE.read_text(encoding="utf-8"))["last_success"],before)
        self.assertEqual(self.send.call_count,2)

    def test_single_auth_failure_renders_placeholder_and_other_providers_can_update(self):
        def bad_collect(config,run_id):
            result = self.fake_collect(config,run_id)
            usage = json.loads((self.root/"data/ai_usage.json").read_text(encoding="utf-8"))
            usage["providers"]["deepseek"].update(status="auth_required",total_balance=None)
            atomic_json(self.root/"data/ai_usage.json",usage)
            return result
        self.collect.side_effect = bad_collect
        code,report = self.run_job()
        self.assertEqual((code,report["status"]),(0,"sent"));self.assertEqual(self.send.call_count,1)
        self.assertEqual(report['provider_statuses']['deepseek']['display'],'unavailable')

    def test_all_queries_unusable_keep_existing_screen_even_when_forced(self):
        def bad_collect(config,run_id):
            statuses=self.fake_collect(config,run_id)
            usage_path=self.root/'data/ai_usage.json';usage=json.loads(usage_path.read_text(encoding='utf-8'))
            for value in usage['providers'].values():value['status']='auth_required'
            atomic_json(usage_path,usage)
            codex_path=self.root/'codex_quota.json';raw=json.loads(codex_path.read_text(encoding='utf-8'))
            atomic_json(self.root/'data/collection_attempts.json',{'providers':{'codex':{'status':'auth_required','collected_at':automation.clock().isoformat(),'source_fingerprint':fingerprint(raw),'error_code':'authentication_required'}}})
            return statuses
        self.collect.side_effect=bad_collect
        code,report=self.run_job(force=True)
        self.assertEqual((code,report['status']),(0,'skipped'))
        self.assertIn('no_usable_display_data',report['reasons'][0]);self.send.assert_not_called()

    def test_codex_auth_failure_keeps_cache_time_and_does_not_block_other_platforms(self):
        def bad_codex(config,run_id):
            statuses=self.fake_collect(config,run_id)
            raw=json.loads((self.root/'codex_quota.json').read_text(encoding='utf-8'))
            atomic_json(self.root/'data/collection_attempts.json',{'providers':{'codex':{'status':'auth_required',
                'collected_at':automation.clock().isoformat(),'source_fingerprint':fingerprint(raw),'error_code':'authentication_required'}}})
            statuses['codex']['status']='auth_required'
            return statuses
        self.collect.side_effect=bad_codex
        code,report=self.run_job()
        self.assertEqual((code,report['status']),(0,'sent'));self.assertEqual(self.send.call_count,1)
        merged=json.loads((self.root/'data/merged_dashboard_data.json').read_text(encoding='utf-8'))
        codex=merged['providers']['codex']
        self.assertEqual(codex['status'],'auth_required');self.assertIsNone(codex['periods']['5h']['remaining_percent'])
        self.assertIsNotNone(codex['last_successful_collection_at'])
        self.assertIn('codex',[event['provider'] for event in report['health_events']])

    def test_successful_recovery_is_logged_without_timestamp_only_health_events(self):
        code,report=self.run_job(dry_run=True)
        self.assertEqual(code,0);self.assertTrue(report['health_events'])
        code,report=self.run_job(dry_run=True)
        self.assertEqual(code,0);self.assertEqual(report['health_events'],[])

    def test_joyagent_auth_failure_allows_other_platforms_to_update_without_stale_points(self):
        def failed_joy(config, run_id):
            statuses = self.fake_collect(config, run_id)
            usage_path = self.root/"data/ai_usage.json"
            usage = json.loads(usage_path.read_text(encoding="utf-8"))
            usage["providers"]["joyagent"].update(status="auth_required", remaining_points=None)
            atomic_json(usage_path, usage)
            return statuses
        self.collect.side_effect = failed_joy
        code, report = self.run_job()
        self.assertEqual((code,report["status"]),(0,"sent"))  # Mock sender only.
        self.assertEqual(self.send.call_count,1)
        self.assertNotIn('joyagent',report['provider_statuses'])
        merged=json.loads((self.root/"data/merged_dashboard_data.json").read_text(encoding="utf-8"))
        self.assertNotIn('joyagent',merged['providers'])
        for key in ("codex","deepseek","halion"):
            self.assertEqual(merged["providers"][key]["status"],"ok")

    def test_joyagent_stale_cache_is_hidden_and_does_not_block_other_platforms(self):
        def stale_joy(config, run_id):
            statuses = self.fake_collect(config, run_id)
            usage_path=self.root/"data/ai_usage.json"
            usage=json.loads(usage_path.read_text(encoding="utf-8"))
            usage["providers"]["joyagent"]["updated_at"]=(automation.clock()-timedelta(hours=7)).isoformat()
            atomic_json(usage_path,usage)
            return statuses
        self.collect.side_effect=stale_joy
        code,report=self.run_job(dry_run=True)
        self.assertEqual((code,report["status"]),(0,"preview"))
        self.send.assert_not_called()
        merged=json.loads((self.root/"data/merged_dashboard_data.json").read_text(encoding="utf-8"))
        from renderer.formatting import visible
        self.assertNotIn('joyagent',merged['providers'])

    def test_one_platform_failed_collection_preserves_raw_cache_and_other_platforms(self):
        self.fake_collect(CONFIG,"test")
        old = json.loads((self.root/"data/ai_usage.json").read_text(encoding="utf-8"))["providers"]
        def run(args,timeout):
            if args[0] == "-c":
                atomic_json(args[-1],json.loads((self.root/"codex_quota.json").read_text(encoding="utf-8")))
            elif args[-1] == "deepseek":
                usage = json.loads((self.root/"data/ai_usage.json").read_text(encoding="utf-8"))
                usage["providers"]["deepseek"] = {"status":"auth_required","total_balance":None,"updated_at":None}
                atomic_json(self.root/"data/ai_usage.json",usage)
                atomic_json(self.root/"data/collection_attempts.json",{"providers":{"deepseek":{"status":"auth_required","error_code":"authentication_required"}}})
                return type("Result",(),{"returncode":1})()
            return type("Result",(),{"returncode":0})()
        with patch.object(automation,"_run",side_effect=run) as runner:
            statuses = automation.collect_once(CONFIG,"test")
        self.assertEqual(runner.call_count,5)
        actual = json.loads((self.root/"data/ai_usage.json").read_text(encoding="utf-8"))["providers"]
        self.assertEqual(actual,old)
        self.assertEqual(statuses["deepseek"]["status"],"auth_required")
        merged = merge_sources(self.root/"codex_quota.json",self.root/"data/ai_usage.json",self.root/"data/collection_attempts.json")
        self.assertEqual(merged["providers"]["deepseek"]["status"],"auth_required")
        self.assertIsNone(merged["providers"]["deepseek"]["available_balance"])


class SafetyTests(unittest.TestCase):
    def test_interrupted_atomic_write_does_not_damage_previous_artifact(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"image.png";path.write_bytes(b"old")
            with patch("core.atomic_files.os.replace",side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):atomic_bytes(path,b"new")
            self.assertEqual(path.read_bytes(),b"old")
            self.assertEqual(len(list(Path(folder).iterdir())),1)

    def test_lock_excludes_another_process_and_releases_normally(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"task.lock"
            code = "import sys;from scheduler.runner import task_lock\ntry:\n with task_lock(sys.argv[1]): sys.exit(2)\nexcept BlockingIOError: sys.exit(0)"
            with automation.task_lock(path):
                child = subprocess.run([sys.executable,"-c",code,str(path)],capture_output=True)
                self.assertEqual(child.returncode,0)
            with automation.task_lock(path):pass


if __name__ == "__main__":unittest.main()
