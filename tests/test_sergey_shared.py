"""Published Sergey tasks shared with the verified operator, never private editors."""
import json
import time
import unittest
from unittest.mock import Mock
import uuid

from scripts import sergey_bundle as b, sergey_mini_flow as f, sergey_preview as pv
from scripts import sergey_recheck as rc, sergey_policy as policy, sergey_release as cycle
from scripts.sergey_delivery import DeliveryBlocked
from tests import test_sergey_preview_recovery as recovery
from tests.test_sergey_owner_view import enable,PROFILE,OWNER,SERGEY


class Shared(unittest.TestCase):
    def setUp(self):
        self.fixture=recovery.Recovery()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.s=self.fixture.s
        enable(self.s)
        self.w=self.fixture.worker
        self.key=self.fixture.two
        self.s.set_meta('owner_view','sergey')
        self.s.set_meta('mini:'+str(SERGEY),json.dumps(dict(f.load(self.s,SERGEY),
            drafts={'private':dict(id='private',phase='empty',revision=0,saved=True,request='secret-draft')})))
        r=pv.row(self.s,self.key)
        url='https://linear.app/drthalas/issue/ALE-102/fixture'
        self.fixture.issues[r['issue_id']]['url']=url
        self.s.db.execute("UPDATE drafts SET body=json_set(body,'$.issue_url',?) WHERE id=?",(url,self.key))
        body=json.loads(r['body'])
        body.update(preview_url='https://stand.invalid/legacy',preview_path='/legacy',actual_tier='T3')
        self.w.update(r,'review',body)
        self.s.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',
            (self.key,SERGEY,json.dumps(self.fixture.issues[r['issue_id']]),time.time()))

    def send(self,cmd,operator=OWNER,**extra):
        actor=policy.interface_user(self.s,operator)
        view=f.snapshot(self.s,actor)
        self.payload=dict(id=str(uuid.uuid4()),version=view['version'],command=cmd,**extra)
        return f.mutate(self.s,operator,self.payload,release_reader=None,build_check=lambda _:True)

    def open(self):
        view=self.send('list')
        self.assertNotIn('secret-draft',json.dumps(view))
        self.assertEqual(view['counts']['task'],2)
        card=self.send('task:ALE-102')
        self.assertTrue(card['task']['shared_task'])
        self.assertEqual([a['command'] for a in card['actions']],['stand','accept','changes'])

    def finish(self):
        r=self.w.claim()
        issue=self.fixture.issues[r['issue_id']]
        a=Mock()
        a.status.return_value=dict(latestDeployment=dict(id='dep2',status='SUCCESS'))
        a.http.return_value=(200,json.dumps(dict(source_head='second',delivery_issue='ALE-102',contract_revision=1)))
        self.w.finish_mini_acceptance(r,json.loads(r['body']),issue,a)

    def test_operator_acceptance_is_scoped_and_not_attributed_to_sergey(self):
        self.open()
        self.send('list',SERGEY)
        stale=self.send('task:ALE-102',SERGEY)
        self.send('accept')
        with self.assertRaises(f.Invalid):
            f.mutate(self.s,SERGEY,dict(id=str(uuid.uuid4()),version=stale['version'],command='accept'),
                     release_reader=None,build_check=lambda _:True)
        self.finish()
        r=pv.row(self.s,self.key)
        self.assertEqual((r['stage'],r['user_id']),('accepted',SERGEY))
        req=json.loads(r['body'])['acceptance_request']
        self.assertEqual((req['operator'],req['actor']),(OWNER,PROFILE))
        self.assertFalse(self.s.meta('mini-action:11:'+req['update_id']))
        parts=b.parts(self.s,b.read(self.s,'owner_preview_base'))
        self.assertEqual(parts[0]['user'],SERGEY)
        self.assertTrue(f.snapshot(self.s,SERGEY)['task']['accepted_by_owner'])
        self.s.set_meta('owner-acceptance:'+req['update_id'],'')
        with self.assertRaises(DeliveryBlocked):b.parts(self.s,b.read(self.s,'owner_preview_base'))

    def test_disabled_or_mismatched_delegation_fails_before_accept(self):
        self.open()
        self.send('accept')
        r=pv.row(self.s,self.key)
        body=json.loads(r['body'])
        body['acceptance_request']['operator']=SERGEY
        self.w.update(r,r['stage'],body)
        with self.assertRaises(DeliveryBlocked):self.finish()
        self.assertEqual(pv.row(self.s,self.key)['stage'],'accept_requested')

    def test_shared_t3_handoff_and_progress_visible_to_both(self):
        self.open()
        self.send('accept')
        self.finish()
        self.send('home')
        self.send('bundle')
        self.send('release:current')
        base=b.read(self.s,'owner_preview_base')
        for cmd in ('include:ALE-102','review_bundle'):
            self.send(cmd)
            b.finish(self.s,b.read(self.s,'bundle_op'),base,'https://stand.invalid/')
        self.assertFalse(cycle.launchable(self.s,PROFILE))
        self.send('home')
        self.send('manage')
        self.send('view_owner')
        self.s.set_meta('telegram_release_ready',b.fingerprint(cycle.proposal(self.s,OWNER)))
        self.send('release:current')
        self.send('approve_release')
        run=cycle.runs(self.s)[0]
        self.assertEqual(run['plan']['submitted_by'],PROFILE)
        for actor in (PROFILE,SERGEY,OWNER):
            self.assertEqual(cycle.card(self.s,actor,run)['items'][0]['number'],'ALE-102')

    def test_shared_feedback_edits_same_issue_and_keeps_real_author(self):
        self.open()
        self.send('changes')
        self.send('input',kind='text',text='Уточнить подпись')
        engine=Mock(spec=['private_dir','analyze'],private_dir=self.fixture.root)
        def analyze(d):
            self.assertEqual(d['user_id'],PROFILE)
            return d,dict(ready=True,questions=[],screen='Меню',actual='Было',expected='Стало',
                surface='локальный интерфейс',scope=['Правка'],acceptance=['Открыть'],frozen=['Остальное'],
                tier='T2',tier_reason='локально',title='Новая подпись',image_observations=[])
        engine.analyze.side_effect=analyze
        self.assertTrue(f.analyze_next(self.s,PROFILE,engine))
        item=self.s.db.execute("select * from outbox where kind='linear_revision'").fetchone()
        payload=json.loads(item['payload'])
        self.assertEqual(payload['updated_draft']['user_id'],SERGEY)
        self.assertIn('Замечание отправил Александр',payload['description'])
        source=self.fixture.issues[payload['id']]
        def call(q,v):
            if 'issueUpdate' in q:
                source.update(description=v['d'],title=v['t'])
                if 'add' in v:
                    source['labels']['nodes'][-1]=dict(id=v['add'],name=payload['tier'])
                return dict(issueUpdate=dict(success=True))
            return self.fixture.linear(q,v)
        self.w.linear.call.side_effect=call
        rc.sync(self.s,self.w.linear,item,payload,True)
        r=pv.row(self.s,self.key)
        self.assertEqual((r['revision'],r['user_id'],r['stage']),(2,SERGEY,'queued'))
        self.assertTrue(f.preflight(self.w,r))

    def test_original_acceptance_and_archive_visible_without_switch_privileges(self):
        self.fixture.accept()
        view=self.send('list')
        self.assertIn('include:ALE-102',[a['command'] for a in view['actions']])
        self.assertFalse(any(a['command'].startswith('tier:') for a in view['actions']))
        self.send('archive:ALE-102')
        self.send('archive_confirm')
        op=b.read(self.s,'bundle_op')
        self.assertEqual(op['user'],PROFILE)
        b.finish(self.s,op,dict(self.fixture.base,head='prod',current_head='prod',current_deployment='clean',
                 bundle_revision=1,bundle_head='prod'),'https://stand.invalid/')
        self.send('home')
        self.assertEqual(self.send('list')['counts']['archive'],1)
        self.assertEqual(self.send('show_archive')['tasks'][0]['number'],'ALE-102')

    def test_prepared_sergey_t2_can_be_launched_only_by_explicit_confirmation(self):
        self.fixture.accept()
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T2') WHERE draft_id=?",(self.key,))
        base=b.read(self.s,'owner_preview_base')
        for action in ('include','review_bundle'):
            op=b.request(self.s,SERGEY,action,'ALE-102' if action=='include' else None)
            b.finish(self.s,op,base,'https://stand.invalid/')
        self.s.set_meta('telegram_release_ready',b.fingerprint(cycle.proposal(self.s,SERGEY)))
        self.send('bundle')
        self.assertTrue(self.send('release:current')['can_launch'])
        self.send('launch')
        self.assertFalse(cycle.runs(self.s))
        self.send('confirm_launch')
        run=cycle.runs(self.s)[0]
        self.assertEqual((run['actor'],run['plan']['reviewer']),(PROFILE,SERGEY))
        cycle.active(self.s,run)
        run['plan']['reviewer']=OWNER
        with self.assertRaises(DeliveryBlocked):cycle.active(self.s,run)

    def test_shared_bugs_and_hidden_pending_drafts(self):
        self.s.db.execute("UPDATE drafts SET body=json_set(body,'$.kind','bug') WHERE id=?",(self.key,))
        self.send('list')
        view=self.send('show_bugs')
        self.assertEqual(view['counts']['bug'],1)
        self.assertEqual(view['tasks'][0]['number'],'ALE-102')
        self.s.db.execute("UPDATE outbox SET status='uncertain' WHERE key=?",('linear:'+self.key,))
        self.assertFalse(f.snapshot(self.s,PROFILE)['tasks'])
        with self.assertRaises(f.Invalid):self.send('task:ALE-102')

    def test_real_requester_cannot_act_as_profile_or_owner(self):
        self.assertFalse(policy.can_act(self.s,SERGEY,PROFILE))
        self.assertFalse(policy.can_act(self.s,PROFILE,OWNER))
        self.assertIsNone(rc.binding(self.s,OWNER,self.key))
        self.s.set_meta('owner_view_binding','')
        self.assertIsNone(rc.binding(self.s,PROFILE,self.key))
        self.assertTrue(rc.binding(self.s,SERGEY,self.key))
