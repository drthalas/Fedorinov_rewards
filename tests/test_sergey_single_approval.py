"""Owner approves one exact high-risk release. All data and side effects are TEMP."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch
import uuid

from scripts import sergey_bundle as b, sergey_release as cycle, sergey_mini_flow as flow
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from tests.test_sergey_bundle import fixture
from tests.test_sergey_release import External


def setup(s,risk='T3'):
    base=fixture(s)
    for k,v in dict(telegram_pilot_complete='test',telegram_release_enabled='fixture',
                    telegram_release_heartbeat=str(time.time()),
                    release_approval_policy=b.SINGLE_APPROVAL+':fixture').items():s.set_meta(k,v)
    for n,tier in [('ALE-101',risk),('ALE-102','T2')]:
        s.db.execute("UPDATE preview_queue SET user_id=11,body=json_set(body,'$.actual_tier',?) WHERE identifier=?",(tier,n))
        s.db.execute('UPDATE drafts SET user_id=11 WHERE id=?',(n,))
        s.set_meta('mini-action:11:'+n,'accept')
    return base


class SingleApproval(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-approval.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        self.base=setup(self.s)
        self.api=External()
        self.worker=SimpleNamespace(intake=self.s)

    def send(self,user,cmd):
        state=flow.snapshot(self.s,user)
        self.payload=dict(id=str(uuid.uuid4()),version=state['version'],command=cmd)
        return flow.mutate(self.s,user,self.payload,release_reader=None)

    def commands(self,view):
        return {a['command']:a['label'] for a in view['actions']}

    def finish(self):
        op=b.read(self.s,'bundle_op')
        b.finish(self.s,op,self.base,'https://stand.invalid')
        return op

    def submit(self,actor=11):
        self.send(actor,'bundle')
        view=self.send(actor,'release:current')
        for n in self.base['composition'][1:]:
            self.assertIn('include:'+n,self.commands(flow.snapshot(self.s,actor)))
            self.send(actor,'include:'+n)
            self.finish()
        expected='Отправить на согласование' if actor==11 else 'Проверить состав'
        self.assertEqual(self.commands(flow.snapshot(self.s,actor))['review_bundle'],expected)
        self.send(actor,'review_bundle')
        self.assertFalse(self.notices())
        op=self.finish()
        self.assertFalse(self.s.meta('bundle_release_lock'))
        self.assertFalse(cycle.runs(self.s))
        self.assertTrue(b.read(self.s,'bundle_hold')['reviewed'])
        self.assertEqual(len(self.notices()),int(actor==11))
        with self.assertRaises(DeliveryBlocked):b.finish(self.s,op,self.base,'https://stand.invalid')
        self.assertEqual(len(self.notices()),int(actor==11))
        if actor==11:
            self.assertEqual(self.notices()[0]['chat_id'],22)
            self.assertIsNone(cycle.launchable(self.s,11))
            self.assertNotIn('approve_release',self.commands(flow.snapshot(self.s,11)))
            with self.assertRaises(flow.Invalid):self.send(11,'approve_release')
            self.assertIn('release:current',self.commands(flow.snapshot(self.s,22)))
            self.send(22,'release:current')
        plan=cycle.proposal(self.s,22)
        self.assertEqual(plan['submitted_by'],actor)
        self.s.set_meta('telegram_release_ready',b.fingerprint(plan))
        screen=flow.snapshot(self.s,22)
        self.assertEqual(self.commands(screen),{'bundle_stand':'Открыть стенд','approve_release':'Согласовать'})
        self.assertEqual(screen['preview'],'https://stand.invalid')
        self.assertEqual(screen['release_card']['risk'],plan['risk'])
        return screen

    def notices(self):
        return [json.loads(row[0]) for row in self.s.db.execute("select payload from outbox where key like 'release:request:%'")]

    def approve(self):
        self.send(22,'approve_release')
        flow.mutate(self.s,22,self.payload,release_reader=None)
        self.assertEqual(len(cycle.runs(self.s)),1)
        self.assertTrue(self.s.meta('bundle_release_lock'))
        self.assertEqual(cycle.runs(self.s)[0]['actor'],22)

    def advance(self,n=24):
        for _ in range(n):
            if not cycle.tick(self.worker,self.api):break
        return cycle.runs(self.s)[0]

    def test_sergey_submits_owner_click_once_and_restart(self):
        self.submit()
        with self.assertRaises(flow.Invalid):self.send(22,'launch')
        with self.assertRaises(flow.Invalid):self.send(22,'confirm_launch')
        with self.assertRaises(DeliveryBlocked):cycle.decide(self.s,11,'ask:ALE-101','old')
        self.approve()
        run=self.advance(2)
        self.assertEqual(run['stage'],'channel')
        self.assertEqual(flow.snapshot(self.s,11)['view'],['release','2.0.41'])
        self.assertEqual(cycle.windows_mode(self.s,run),'auto')
        self.s.db.close()
        self.worker.intake=self.s=Store(self.path)
        run=self.advance()
        self.assertEqual(run['status'],'complete')
        self.assertEqual(run['receipts']['authorize']['mode'],b.SINGLE_APPROVAL)
        self.assertEqual(self.api.calls,[x for x in cycle.STEPS if x not in ('complete','authorize')])
        self.assertEqual(self.s.db.execute("select count(*) from events where kind='release_approved'").fetchone()[0],1)
        self.assertEqual(len(self.notices()),1)
        self.assertFalse(self.s.meta('bundle_release_lock'))

    def test_mixed_owner_t4_and_unchanged_tier_floor(self):
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T4') WHERE identifier='ALE-101'")
        self.s.db.execute("UPDATE preview_queue SET user_id=22 WHERE identifier='ALE-102'")
        self.s.db.execute("UPDATE drafts SET user_id=22 WHERE id='ALE-102'")
        self.assertFalse(b.can_review(self.s,11,b.parts(self.s,self.base)))
        view=self.submit(22)
        self.assertEqual(view['release_card']['risk'],'T4')
        self.approve()
        self.assertEqual(self.advance()['status'],'complete')

    def test_stale_review_and_scope_do_not_authorize(self):
        view=self.submit()
        payload=dict(id=str(uuid.uuid4()),version=view['version'],command='approve_release')
        for k in ['telegram_release_enabled','release_approval_policy','mini-action:11:ALE-101','telegram_release_ready']:
            original=self.s.meta(k)
            self.s.set_meta(k,'changed')
            with self.assertRaises(flow.Invalid):flow.mutate(self.s,22,payload,release_reader=None)
            self.s.set_meta(k,original)
        b.write(self.s,'owner_preview_base',dict(self.base,current_deployment='other'))
        with self.assertRaises(flow.Invalid):flow.mutate(self.s,22,payload,release_reader=None)
        self.assertFalse(cycle.runs(self.s))

    def test_no_pass_no_merge_and_no_legacy_owner_buttons(self):
        self.submit()
        self.approve()
        self.api.partial=True
        run=self.advance()
        self.assertEqual(run['error'],'windows_failed')
        self.assertNotIn('merge',self.api.calls)
        for cmd in ('windows_manual','windows_auto','authorize_public','approve_release'):
            with self.assertRaises(flow.Invalid):self.send(22,cmd)

    def test_modified_gate_or_approval_cannot_publish(self):
        self.submit()
        self.approve()
        run=self.advance(5)
        self.assertEqual(run['stage'],'merge')
        for key in ('windows','package'):
            event=run['receipts'][key]
            event['mutation']=True
            with self.assertRaises(DeliveryBlocked):cycle.active(self.s,run)
            del event['mutation']
        self.s.set_meta('mini-action:22:'+run['request'],'confirm_launch')
        self.assertEqual(self.advance()['status'],'blocked')
        self.assertNotIn('merge',self.api.calls)

    def test_live_readiness_uses_owner_without_starting_windows(self):
        from scripts import sergey_release_live as live
        self.submit()
        self.s.set_meta('telegram_release_ready','')
        with patch.object(live,'Adapter') as adapter,patch.object(b,'baseline'),patch.object(live,'live_build',return_value=True):
            adapter.return_value.scopes.return_value='fixture'
            self.assertFalse(live.service(self.worker))
            adapter.return_value.verify_items.assert_called_once()
            adapter.return_value.preflight.assert_not_called()
            self.assertIsNotNone(cycle.launchable(self.s,22))
            self.assertIsNone(cycle.launchable(self.s,11))
            self.assertFalse(cycle.runs(self.s))

    def test_wrong_package_hash_cannot_reach_publication(self):
        self.submit()
        self.approve()
        self.advance(3)
        self.api.applied['windows']=dict(sha256='other',package_head='product',previous='2.0.40',
            version='2.0.41',backup=True,writers=True,restart=True,parity=True,data=True,ui=True,
            success=True,cleanup=True)
        run=self.advance()
        self.assertEqual(run['status'],'blocked')
        self.assertNotIn('authorize',run['receipts'])
        self.assertNotIn('merge',self.api.calls)
        self.assertNotIn('publish',self.api.calls)

    def test_scope_migration_does_not_turn_old_review_into_approval(self):
        from scripts.sergey_release_live import enable_single_approval
        self.s.set_meta('release_approval_policy','')
        with self.assertRaises(DeliveryBlocked):enable_single_approval(self.s,'a'*64,'b'*64)
        self.assertFalse(b.single_approval(self.s))
        b.write(self.s,'bundle_hold',dict(reviewed={'user':22}))
        with self.assertRaises(DeliveryBlocked):enable_single_approval(self.s,'a'*64,'a'*64)
        b.write(self.s,'bundle_hold',{})
        enable_single_approval(self.s,'a'*64,'a'*64)
        self.assertTrue(b.single_approval(self.s))
        self.assertFalse(cycle.runs(self.s))
        self.assertFalse(cycle.launchable(self.s,22))

    def test_t2_path_stays_with_author(self):
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T2')")
        self.send(11,'bundle')
        self.send(11,'release:current')
        for n in self.base['composition'][1:]:
            self.send(11,'include:'+n)
            self.finish()
        self.assertEqual(self.commands(flow.snapshot(self.s,11))['review_bundle'],'Подтвердить состав')
        self.send(11,'review_bundle')
        self.finish()
        self.s.set_meta('telegram_release_ready',b.fingerprint(cycle.proposal(self.s,11)))
        self.send(11,'launch')
        self.send(11,'confirm_launch')
        self.assertEqual(self.advance()['status'],'complete')
        self.assertFalse(self.notices())
