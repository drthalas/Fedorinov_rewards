"""Two real Telegram principals, three application profiles. All tests are TEMP only."""
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock

from scripts import sergey_intake as intake, sergey_mini_flow as flow, sergey_policy as policy
from scripts import sergey_preview as preview, sergey_bundle as bundle, sergey_release as cycle
from tests.test_sergey_bundle import fixture
from tests.test_sergey_release import External

OWNER=22
SERGEY=11
PROFILE=policy.OWNER_AS_REQUESTER


def enable(s):
    for k,v in dict(owner_preview_owner='22',identity='["999", 11, 22]',owner_preview_only='1',
                    owner_preview_mode='demo',mini_railway_only='1',sergey_admission='open',
                    telegram_pilot_complete='temp',telegram_release_enabled='fixture',
                    telegram_release_heartbeat=str(time.time()),
                    release_approval_policy=bundle.SINGLE_APPROVAL+':fixture').items():
        s.set_meta(k,v)
    policy.enable_owner_view(s,999,OWNER,SERGEY)


class OwnerView(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-roles.db'
        self.s=intake.Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        enable(self.s)

    def state(self,operator=OWNER):
        return flow.snapshot(self.s,policy.interface_user(self.s,operator))

    def send(self,cmd,operator=OWNER,**extra):
        state=self.state(operator)
        p=dict(id=str(uuid.uuid4()),version=state['version'],command=cmd,
               draft_key=state['draft_key'],release_version='2.0.48')
        self.payload=dict(p,**extra)
        return flow.mutate(self.s,operator,self.payload,release_reader=lambda:'2.0.48')

    def switch(self,mode):
        self.send('manage')
        return self.send('view_'+mode)

    def test_owner_only_no_promotion_no_stale_actions(self):
        self.assertNotIn('operator_view',self.state(SERGEY))
        for cmd in ('manage','view_owner','view_sergey','archive_on','resume_intake'):
            with self.assertRaises(flow.Invalid):self.send(cmd,SERGEY)
        previous=self.send('manage')['version']
        self.assertFalse(self.send('view_sergey')['owner'])
        repeat=self.payload.copy()
        self.assertFalse(flow.mutate(self.s,OWNER,repeat,release_reader=None)['owner'])
        self.s.db.close()
        self.s=intake.Store(self.path)
        self.assertEqual(self.state()['operator_view'],'sergey')
        self.assertNotIn('operator_view',self.state(SERGEY))
        with self.assertRaises(flow.Invalid):self.send('view_owner')
        menu=self.send('manage')
        self.assertEqual([x['command'] for x in menu['actions']],['view_owner'])
        for cmd in ('pause_intake','archive_off','archive_on','approve_release','tier:ALE-101'):
            with self.assertRaises(flow.Invalid):self.send(cmd)
        self.assertTrue(self.send('view_owner')['owner'])
        self.assertTrue(flow.mutate(self.s,OWNER,repeat,release_reader=None)['owner'])
        self.send('manage')
        with self.assertRaises(flow.Invalid):self.send('pause_intake',version=previous)
        self.assertTrue(policy.accepting(self.s))

    def test_pause_applies_to_both_requesters_not_owner(self):
        self.send('manage')
        self.send('pause_intake')
        self.send('view_sergey')
        for user in (OWNER,SERGEY):
            with self.assertRaises(flow.Invalid):self.send('new',user)
        self.switch('owner')
        self.assertEqual(self.send('new')['view'],['draft'])

    def test_distinct_workspaces_and_actual_origin(self):
        for operator,text in [(SERGEY,'private'),(OWNER,'original')]:
            self.send('new',operator)
            self.send('input',operator,kind='text',text=text)
            self.send('home',operator)
            self.send('keep_draft',operator)
        self.switch('sergey')
        self.assertFalse(self.send('list')['drafts'])
        self.send('home')
        self.send('new')
        self.send('input',kind='text',text='Изменить подпись')
        st=flow.load(self.s,PROFILE)
        d=flow.draft(st)
        d.update(tier='T3',phase='ready',analysis=dict(title='Изменить подпись',screen='Меню',
                 actual='Было',expected='Стало',scope=['Подпись'],frozen=['Остальное'],
                 acceptance=['Открыть'],image_observations=[]))
        flow.save(self.s,PROFILE,st)
        self.send('confirm')
        issue=self.s.claim()
        payload=json.loads(issue['payload'])
        self.assertIn('Александр (права Сергея)',payload['description'])
        self.assertFalse(payload['test_only'])
        result=dict(id=payload['id'],identifier='ALE-900',url='https://linear.app/drthalas/issue/ALE-900/test')
        with self.s.transaction():
            intake.complete_linear(self.s,issue,result)
            self.s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(result),issue['key']))
        r=preview.row(self.s,d['id'])
        self.assertEqual((r['user_id'],r['stage']),(PROFILE,'queued'))
        self.assertTrue(preview.confirmed_mini(self.s,r))
        self.assertNotIn('ALE-900',json.dumps(self.send('list',SERGEY)))
        self.send('home')
        self.switch('owner')
        self.assertTrue(preview.confirmed_mini(self.s,r))
        self.send('list')
        view=self.send('show_delegated')
        self.assertTrue(view['tasks'][0]['operator_created'])
        self.assertNotIn('private',json.dumps(view))
        self.s.enqueue('ready','telegram',dict(chat_id=PROFILE,text='Готово'))
        self.s.enqueue('personal','telegram',dict(chat_id=SERGEY,text='Готово'))
        sent=[json.loads(x[0]) for x in self.s.db.execute("select payload from outbox where kind='telegram' order by rowid")]
        self.assertEqual([x['chat_id'] for x in sent],[OWNER,SERGEY])
        self.assertIn('Режим Сергея',sent[0]['text'])

    def test_binding_guard_and_mirror_separation(self):
        with self.assertRaises(ValueError):policy.enable_owner_view(self.s,1000,OWNER,SERGEY)
        with self.assertRaises(ValueError):policy.interface_user(self.s,PROFILE)
        self.s.set_meta('identity','["1000", 11, 22]')
        self.assertIsNone(policy.role(self.s,PROFILE))
        with self.assertRaises(ValueError):self.s.enqueue('bad','telegram',dict(chat_id=PROFILE,text='no'))
        self.s.set_meta('owner_preview_mode','ale537-mirror-v1')
        with self.assertRaises(ValueError):policy.enable_owner_view(self.s,1000,OWNER,SERGEY)

    def test_switch_during_external_check_invalidates_pending_owner_change(self):
        menu=self.send('manage')
        def read_release():
            self.send('view_sergey')
            return '2.0.48'
        with self.assertRaises(flow.Invalid):
            flow.mutate(self.s,OWNER,dict(id=str(uuid.uuid4()),version=menu['version'],command='archive_on'),
                        release_reader=read_release)
        self.assertFalse(flow.archive.view(self.s)['enabled'])
        self.assertEqual(self.state()['operator_view'],'sergey')

    def test_requester_t2_uses_existing_customer_release_path(self):
        base=fixture(self.s)
        enable(self.s)
        for n in base['composition'][1:]:
            self.s.db.execute("UPDATE preview_queue SET user_id=?,body=json_set(body,'$.actual_tier','T2') WHERE identifier=?",(PROFILE,n))
            self.s.db.execute('UPDATE drafts SET user_id=? WHERE id=?',(PROFILE,n))
            self.s.set_meta(f'mini-action:{PROFILE}:'+n,'accept')
        self.switch('sergey')
        self.send('bundle')
        self.send('release:current')
        for cmd in ('include:ALE-101','include:ALE-102','review_bundle'):
            self.send(cmd)
            bundle.finish(self.s,bundle.read(self.s,'bundle_op'),base,'https://stand.invalid')
        self.s.set_meta('telegram_release_ready',bundle.fingerprint(cycle.proposal(self.s,PROFILE)))
        self.send('launch')
        self.send('confirm_launch')
        self.send('home')
        self.switch('owner')
        worker=Mock(intake=self.s,steward=None)
        adapter=External()
        for _ in range(20):
            if not cycle.tick(worker,adapter):break
        run=cycle.runs(self.s)[0]
        self.assertEqual(run['actor'],PROFILE)
        self.assertEqual(run['status'],'complete')
        self.assertEqual(adapter.calls.count('windows'),1)

    def test_submit_as_requester_switch_back_for_t3_and_separate_feedback(self):
        base=fixture(self.s)
        enable(self.s)
        for n in base['composition'][1:]:
            self.s.db.execute("UPDATE preview_queue SET user_id=?,body=json_set(body,'$.actual_tier','T3') WHERE identifier=?",(PROFILE,n))
            self.s.db.execute("UPDATE drafts SET user_id=? WHERE id=?",(PROFILE,n))
            self.s.set_meta(f'mini-action:{PROFILE}:'+n,'accept')
        self.switch('sergey')
        self.send('bundle')
        self.send('release:current')
        for cmd in ('include:ALE-101','include:ALE-102','review_bundle'):
            self.send(cmd)
            bundle.finish(self.s,bundle.read(self.s,'bundle_op'),base,'https://stand.invalid')
        self.assertFalse(self.state()['can_launch'])
        self.assertIsNone(cycle.launchable(self.s,SERGEY))
        with self.assertRaises(flow.Invalid):self.send('approve_release')
        self.send('home')
        self.switch('owner')
        self.s.set_meta('telegram_release_ready',bundle.fingerprint(cycle.proposal(self.s,OWNER)))
        self.send('release:current')
        self.send('approve_release')
        worker=Mock(intake=self.s,steward=None)
        adapter=External()
        for _ in range(20):
            if not cycle.tick(worker,adapter):break
        run=cycle.runs(self.s)[0]
        self.assertEqual(run['status'],'complete')
        self.assertEqual(run['actor'],OWNER)
        self.assertEqual(run['plan']['submitted_by'],PROFILE)
        self.send('home')
        self.switch('sergey')
        self.send('bundle')
        self.send('release:2.0.41')
        self.send('verified_release')
        self.assertFalse(self.s.meta('release_feedback:2.0.41'))
        self.assertTrue(self.s.meta('owner_view_feedback:2.0.41'))
        self.send('bundle',SERGEY)
        self.assertIn('verified_release',[a['command'] for a in self.send('release:2.0.41',SERGEY)['actions']])
