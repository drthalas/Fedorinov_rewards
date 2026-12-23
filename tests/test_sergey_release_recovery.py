"""Crash/retry coverage, TEMP SQLite and fake remote boundaries only."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from scripts import sergey_release as cycle, sergey_bundle as b, sergey_steward as guide
from scripts import sergey_production as prod
from scripts.sergey_release_live import Adapter
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from tests import test_sergey_release as fixture


class WriteRecovery(unittest.TestCase):
    setUp=fixture.ReleaseTest.setUp
    send=fixture.ReleaseTest.send
    start=fixture.ReleaseTest.start
    record=fixture.ReleaseTest.record

    def prepare(self,stage='record',cause='cli_failed',decision=None):
        self.start()
        self.stage=stage
        for _ in range(20):
            if self.record()['stage']==stage:break
            cycle.tick(self.worker,self.api)
        self.assertEqual(self.record()['stage'],stage)
        self.clock=Mock(return_value=1000.)
        clock=patch.object(cycle.time,'time',self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.worker.steward=guide.Steward(self.s,Mock())
        def model(runner,case,files):
            action=(decision or case['options'][0]) if case.get('failure') else case['options'][0]
            return dict(action=action,reason='transport' if case.get('failure') else 'ready',notes=[],checks=[]),1
        mocked=patch.object(guide,'turn',side_effect=model)
        self.model=mocked.start()
        self.addCleanup(mocked.stop)
        self.api.recovery_probe=Mock(return_value='a'*64)
        self.failures=1
        execute=self.api.execute
        def fail(step,run):
            if step==stage and self.failures:
                self.failures-=1
                self.api.calls.append(step)
                exc=prod.ReadRetry('remote_command_failed')
                exc.cause=cause
                exc.write=guide.RECOVERABLE_WRITES.get(stage,'create')
                raise exc
            return execute(step,run)
        self.api.execute=fail
        cycle.tick(self.worker,self.api)
        return self.record()

    def at(self,seconds):
        self.clock.return_value=1000.+seconds
        cycle.tick(self.worker,self.api)
        return self.record()

    def restart(self):
        self.s.db.close()
        self.worker.intake=self.s=Store(self.path)
        self.worker.steward=guide.Steward(self.s,Mock())

    def test_release_2051_failure_two_reads_one_create_then_complete(self):
        initial=self.prepare()
        self.assertEqual(initial['recovery']['action'],'recover_write')
        first=self.at(40)
        self.assertIn('first',first['recovery'])
        self.assertEqual(first['assistant'],'recheck')
        self.assertEqual(first['status'],'waiting')
        self.assertNotIn('ошибк',str(cycle.card(self.s,22,first)).lower())
        self.restart()
        self.assertEqual(self.at(95)['status'],'waiting')
        self.assertEqual(self.api.calls.count('record'),1)
        self.assertEqual(self.api.recovery_probe.call_count,1)
        recovered=self.at(121)
        self.assertEqual(recovered['stage'],'archive')
        self.assertEqual(self.api.recovery_probe.call_count,2)
        self.assertEqual(recovered['intent']['record'],initial['intent']['record'])
        self.assertTrue(self.s.meta('release_write_retry:'+initial['id']+':record'))
        for _ in range(15):
            if not cycle.tick(self.worker,self.api):break
        self.assertEqual(self.record()['status'],'complete')
        self.assertEqual(self.api.calls.count('record'),2)
        for k in ('merge','tag','windows','publish','notify_primary','notify_copy'):
            self.assertEqual(self.api.calls.count(k),1)
        self.assertFalse(self.s.db.execute("SELECT 1 FROM outbox WHERE key LIKE 'release:blocked:%'").fetchone())

    def test_late_receipt_adopted_without_retry(self):
        self.prepare()
        self.at(20)
        self.api.applied['record']={'release_id':90,'draft':True}
        self.assertEqual(self.at(44)['stage'],'archive')
        self.assertEqual(self.api.calls.count('record'),1)

    def test_race_at_last_read(self):
        self.prepare()
        self.at(20)
        def late(*_):
            self.api.applied['record']={'release_id':91,'draft':True}
            return 'a'*64
        self.api.recovery_probe.side_effect=late
        self.assertEqual(self.at(125)['status'],'waiting')
        self.assertEqual(self.at(150)['stage'],'archive')
        self.assertEqual(self.api.calls.count('record'),1)

    def test_unstable_or_incomplete_reads_cannot_trigger_mutation(self):
        self.prepare()
        self.api.recovery_probe.side_effect=[TimeoutError(),'a'*64,'b'*64]
        self.assertEqual(self.at(20)['status'],'waiting')
        self.assertNotIn('first',self.record()['recovery'])
        self.assertEqual(self.at(130)['status'],'waiting')
        self.assertEqual(self.at(155)['status'],'waiting')
        self.assertEqual(self.at(180)['error'],'recovery_state_changed')
        self.assertEqual(self.api.calls.count('record'),1)

    def test_restart_after_reservation_without_ack_never_creates_a_third_time(self):
        self.prepare()
        self.at(25)
        self.api.crash='record'
        with self.assertRaises(KeyboardInterrupt):self.at(125)
        self.api.applied.pop('record')
        self.restart()
        self.assertEqual(self.at(170)['status'],'waiting')
        self.assertEqual(self.at(260)['error'],'write_exhausted')
        self.assertEqual(self.api.calls.count('record'),2)
        self.send('retry_release')
        self.at(400)
        self.assertEqual(self.api.calls.count('record'),2)

    def test_repeat_linear_timeout_is_bounded_even_after_manual_retry(self):
        self.prepare('linear','disconnect')
        self.at(20)
        self.failures=2
        self.at(145)
        self.assertEqual(self.at(275)['error'],'write_exhausted')
        self.send('retry_release')
        self.at(300)
        self.assertEqual(self.api.calls.count('linear'),2)

    def test_linear_read_only_decision_stays_read_only_after_button(self):
        self.prepare('linear','disconnect',decision='reconcile')
        self.assertEqual(self.at(20)['error'],'uncertain')
        self.send('retry_release')
        self.at(180)
        self.assertEqual(self.api.calls.count('linear'),1)

    def test_repeated_discovery_failure_never_counts_as_absence(self):
        self.prepare()
        self.api.recovery_probe.side_effect=prod.ReadRetry('private')
        for t in (15,50,180,300):
            state=self.at(t)
            self.assertEqual(state['status'],'waiting')
            self.assertNotIn('first',state['recovery'])
        self.assertEqual(self.api.calls.count('record'),1)

    def test_revoked_authority_blocks_before_retry(self):
        state=self.prepare()
        self.at(35)
        self.s.set_meta('mini-action:22:'+state['request'],'')
        self.assertEqual(self.at(130)['status'],'blocked')
        self.assertEqual(self.api.calls.count('record'),1)

    def test_read_only_model_decision_never_grants_write(self):
        self.prepare(decision='reconcile')
        self.assertEqual(self.at(45)['error'],'github_pending')
        self.assertEqual(self.at(145)['error'],'uncertain')
        self.assertEqual(self.api.calls.count('record'),1)
        self.api.recovery_probe.assert_not_called()

    def test_refused_command_and_mismatched_cause(self):
        self.assertEqual(self.prepare(cause='access')['status'],'blocked')
        self.at(180)
        self.assertEqual(self.api.calls.count('record'),1)
        for stage in ('windows','notify_primary','notify_copy','channel','parity','package','preview','bundle'):
            self.assertNotIn('recover_write',guide.recovery_options(stage,'remote_unavailable',True,
                             dict(write='create',cause='dns')))
        for stage,op in guide.RECOVERABLE_WRITES.items():
            for write,cause in ((op,'unknown'),('unexpected','timeout'),(op,'rejected')):
                self.assertNotIn('recover_write',guide.recovery_options(stage,'remote_unavailable',True,
                                 dict(write=write,cause=cause)))

    def test_git_upload_publish_and_linear_recovery(self):
        for stage in ('merge','tag','archive','manifest','publish','linear'):
            with self.subTest(stage=stage):
                other=WriteRecovery('test_late_receipt_adopted_without_retry')
                other.setUp()
                try:
                    other.prepare(stage,'disconnect')
                    other.at(30)
                    state=other.at(135)
                    self.assertIn(stage,state['receipts'])
                    self.assertEqual(other.api.calls.count(stage),2)
                    self.assertEqual(other.api.calls.count('windows'),1)
                finally:other.doCleanups()


class Evidence(unittest.TestCase):
    def setUp(self):
        self.a=Adapter.__new__(Adapter)
        self.a.release_version='2.0.51'
        self.a.binding=Mock(return_value=dict(expected_main='old',package_head='new',filename='app.zip',
                                             size=42,zip_sha256='sha',manifest_sha256='meta'))
        self.a.command=Mock(return_value=json.dumps(dict(id=23,full_name=prod.REPO,permissions=dict(push=True))))
        self.a.refs=Mock(return_value={'refs/heads/main':'new','refs/tags/v2.0.51':'new'})
        self.prior=dict(id=5,tag_name='v2.0.50',draft=False,name='Previous',body='')
        self.a.release_inventory=Mock(return_value=[self.prior])
        self.run=dict(stage='record',id='one',intent={'record':123},plan={'version':'2.0.51'},
                      receipts={'preflight':dict(latest=5)})
        self.draft=dict(id=7,tag_name='v2.0.51',draft=True,name='Release v2.0.51',prerelease=False,assets=[],
                        body='ALE-528 artifact '+prod.fingerprint(self.a.binding(self.run)))

    def test_requires_full_inventory_access_and_exact_target(self):
        self.assertEqual(len(self.a.recovery_probe('record',self.run)),64)
        for rows in ([],[self.prior,dict(self.draft,body='other')],[self.prior,self.draft,self.draft],
                     [self.prior,dict(self.draft,tag_name='v3')]):
            self.a.release_inventory.return_value=rows
            with self.assertRaises(DeliveryBlocked):self.a.recovery_probe('record',self.run)
        self.a.release_inventory.return_value=[self.prior,self.draft]
        with self.assertRaises(cycle.Wait):self.a.recovery_probe('record',self.run)
        self.a.release_inventory.return_value=[self.prior]
        self.a.refs.return_value={'refs/heads/main':'changed'}
        with self.assertRaises(DeliveryBlocked):self.a.recovery_probe('record',self.run)
        self.a.command.return_value=json.dumps(dict(id=23,full_name=prod.REPO,permissions=dict(push=False)))
        with self.assertRaisesRegex(DeliveryBlocked,'recovery_access'):self.a.recovery_probe('record',self.run)

    def test_asset_guard_prevents_overwrite_or_foreign_draft(self):
        self.run['stage']='archive'
        self.run['intent']['archive']=124
        self.run['receipts']['record']=dict(release_id=7)
        self.a.release_inventory.return_value=[self.prior,self.draft]
        self.a.config={'manifest':__file__}
        self.a.api=Mock(return_value=self.draft)
        self.assertEqual(len(self.a.recovery_probe('archive',self.run)),64)
        self.a.api.return_value=dict(self.draft,assets=[dict(name='app.zip')])
        with self.assertRaises(cycle.Wait):self.a.recovery_probe('archive',self.run)
        for other in (dict(self.draft,id=6),dict(self.draft,draft=False),dict(self.draft,body='changed')):
            self.a.api.return_value=other
            with self.assertRaises(DeliveryBlocked):self.a.recovery_probe('archive',self.run)

    def test_recheck_publication_requires_exact_pinned_assets(self):
        self.run['stage']='publish'
        self.run['intent']['publish']=125
        self.run['receipts'].update(record=dict(release_id=7),archive={'asset_id':40},manifest={'asset_id':41})
        draft=dict(self.draft,assets=[dict(id=40,name='app.zip',state='uploaded'),
                                      dict(id=41,name='latest.json',state='uploaded')])
        self.a.release_inventory.return_value=[self.prior,draft]
        self.a.config={'manifest':__file__}
        self.a.api=Mock(return_value=draft)
        self.a.asset=Mock(side_effect=[{'asset_id':40},{'asset_id':41}])
        self.assertEqual(len(self.a.recovery_probe('publish',self.run)),64)
        self.assertEqual(self.a.asset.call_count,2)
        self.a.asset=Mock(return_value={'asset_id':999})
        with self.assertRaises(DeliveryBlocked):self.a.recovery_probe('publish',self.run)
        self.a.api.return_value=dict(draft,draft=False)
        with self.assertRaises(cycle.Wait):self.a.recovery_probe('publish',self.run)

    def test_diagnostic_ui_retains_only_safe_cause(self):
        run=dict(stage='record',events=[dict(stage='record',incident={'cause':'server','http':502}),
                                        dict(stage='record',incident={'code':'uncertain'})])
        self.assertIn('HTTP 502',cycle.last_cause(run))
        run['events'][0]['incident']={'cause':'raw PRIVATE','http':401}
        self.assertEqual(cycle.last_cause(run),'')

    def test_diagnostics_are_structured_and_do_not_leak_text(self):
        adapter=prod.LiveAdapter.__new__(prod.LiveAdapter)
        adapter.work=Path('.')
        adapter.diagnostic=Mock()
        for stderr,cause in [(b'dial tcp: lookup api.github.com: no such host','dns'),
                (b'Error connecting to api.github.com','disconnect'),(b'HTTP 403','access'),
                (b'HTTP 422','rejected'),(b'HTTP 502','server'),(b'','cli_failed')]:
            with patch('scripts.sergey_production.subprocess.run',
                       return_value=SimpleNamespace(returncode=1,stderr=stderr+b' PRIVATE',stdout=b'')):
                with self.assertRaises(prod.ReadRetry) as exc:adapter.command(['gh','release','create','v2'])
            self.assertEqual(exc.exception.cause,cause)
            self.assertEqual(exc.exception.write,'create')
            self.assertNotIn('PRIVATE',str(adapter.diagnostic.call_args))
        with patch('scripts.sergey_production.subprocess.run',side_effect=subprocess.TimeoutExpired('hidden',60)):
            with self.assertRaises(prod.ReadRetry) as exc:adapter.command(['gh','api','repos/example'])
            self.assertFalse(hasattr(exc.exception,'write'))
