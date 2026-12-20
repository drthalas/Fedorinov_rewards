"""Release rehearsal. Only temporary SQLite, mock infrastructure and local fixtures."""
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from scripts import sergey_bundle as b, sergey_release as cycle, sergey_mini_flow as flow
from scripts import sergey_windows_probe as probe, sergey_candidate as rc
from scripts import sergey_windows as windows
from scripts.sergey_release_live import Adapter
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from tests.test_sergey_bundle import fixture


class External:
    def __init__(self):
        self.applied={}
        self.calls=[]
        self.fail=''
        self.crash=''
        self.partial=False

    def check(self,run):
        if self.fail==run['stage']:raise DeliveryBlocked('release_conflict')

    def reconcile(self,stage,run):
        return self.applied.get(stage)

    def execute(self,stage,run):
        self.calls.append(stage)
        receipt={'ok':True}
        if stage=='package':receipt=dict(head='product',sha256='sha')
        if stage=='windows':
            receipt=dict(sha256='sha',package_head='product',previous='2.0.40',version='2.0.41',
                         backup=True,writers=True,restart=True,parity=True,ui=True,data=not self.partial,success=True)
        if stage.startswith('notify'):receipt={'message_id':len(self.calls)}
        self.applied[stage]=receipt
        if stage==self.crash:raise KeyboardInterrupt
        return receipt


def prepare(s,actor=22):
    base=b.read(s,'owner_preview_base')
    for kind,n in [('include','ALE-101'),('include','ALE-102'),('review_bundle',None)]:
        op=b.request(s,actor,kind,n)
        b.finish(s,op,base,'https://example.invalid')
    s.set_meta('telegram_pilot_complete','synthetic')
    s.set_meta('telegram_release_enabled','fixture')
    s.set_meta('telegram_release_heartbeat',str(time.time()))
    s.set_meta('telegram_release_ready',b.fingerprint(cycle.proposal(s,actor)))


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'temp-release.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        self.base=fixture(self.s)
        self.worker=SimpleNamespace(intake=self.s)
        self.api=External()

    def send(self,cmd,user=22,**kw):
        self.payload=dict(id=str(uuid.uuid4()),version=flow.snapshot(self.s,user)['version'],command=cmd)
        self.payload.update(kw)
        return flow.mutate(self.s,user,self.payload,release_reader=None)

    def record(self):
        return b.read(self.s,cycle.KEY+'2.0.41')

    def advance(self,n=22):
        for _ in range(n):
            if not cycle.tick(self.worker,self.api):break
        return self.record()

    def start(self,user=22):
        prepare(self.s,user)
        self.send('bundle',user)
        self.send('release:current',user)
        self.send('launch',user)
        self.send('confirm_launch',user)
        self.assertTrue(b.reserved(self.s))

    def assign(self,user,tier):
        for n in self.base['composition'][1:]:
            self.s.db.execute("UPDATE preview_queue SET user_id=?,body=json_set(body,'$.actual_tier',?) WHERE identifier=?",(user,tier,n))
            self.s.db.execute('UPDATE drafts SET user_id=? WHERE id=?',(user,n))
            self.s.set_meta(f'mini-action:{user}:'+n,'accept')

    def test_pilot_cannot_start_by_review_or_old_button(self):
        prepare(self.s)
        self.s.set_meta('telegram_pilot_complete','')
        self.assertIsNone(cycle.launchable(self.s,22))
        self.assertFalse(cycle.tick(self.worker,self.api))
        self.assertFalse(self.record())
        self.s.set_meta('telegram_pilot_complete','fixture')
        self.send('bundle')
        self.send('release:current')
        with self.assertRaises(flow.Invalid):self.send('confirm_launch')
        old=self.send('launch')
        self.send('cancel_launch')
        with self.assertRaises(flow.Invalid):self.send('confirm_launch',version=old['version'])
        self.send('launch')
        self.s.set_meta('telegram_release_ready','changed')
        with self.assertRaises(flow.Invalid):self.send('confirm_launch')
        self.assertFalse(b.reserved(self.s))

    def test_auto_publish_and_acknowledgment_are_separate(self):
        self.start()
        flow.mutate(self.s,22,self.payload,release_reader=None)
        result=self.advance()
        self.assertEqual(result['status'],'complete')
        self.assertFalse(b.reserved(self.s))
        self.assertEqual(b.read(self.s,'owner_preview_base')['composition'],['2.0.41'])
        self.assertEqual(self.api.calls,[x for x in cycle.STEPS if x not in ('complete','authorize')])
        self.assertEqual(len([x for x in self.api.calls if x.startswith('notify')]),2)
        with self.assertRaises(flow.Invalid):self.send('verified_release')
        self.send('bundle',11)
        card=self.send('release:2.0.41',11)
        self.assertIn('Ожидается подтверждение',card['release_card']['progress'])
        self.send('verified_release',11)
        flow.mutate(self.s,11,self.payload,release_reader=None)
        self.assertIn('подтвердил',flow.snapshot(self.s,22)['release_card']['progress'])
        with self.assertRaises(flow.Invalid):self.send('verified_release',11)

    def test_bug_keeps_link_and_does_not_create_issue_without_confirmation(self):
        self.s.set_meta('sergey_admission','open')
        self.start()
        self.advance()
        self.send('bundle',11)
        self.send('release:2.0.41',11)
        screen=self.send('report_release',11)
        self.assertTrue(screen['bug'])
        self.assertEqual(flow.draft(flow.load(self.s,11))['release_problem'],'2.0.41')
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='linear'").fetchone()[0],0)

    def test_sergey_only_t2_can_launch(self):
        self.assign(11,'T2')
        self.start(11)
        self.assertEqual(self.advance()['status'],'complete')

    def test_high_risk_requires_bound_inclusion_and_two_distinct_owner_actions(self):
        self.assign(11,'T3')
        self.send('list',11)
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101',11)
        with self.assertRaises(DeliveryBlocked):b.request(self.s,11,'include','ALE-101')
        for n in ('ALE-101','ALE-102'):
            if n=='ALE-102':self.send('show_bugs',11)
            self.send('ask:'+n,11)
            with self.assertRaises(flow.Invalid):self.send('allow:'+n,11)
            if n=='ALE-101':self.send('manage')
            self.send('consent:'+n)
            self.send('allow:'+n)
        with self.assertRaises(DeliveryBlocked):cycle.proposal(self.s,11)
        self.send('home')
        self.start()
        self.assertEqual(self.advance()['status'],'approval')
        self.assertNotIn('merge',self.api.calls)
        with self.assertRaises(flow.Invalid):self.send('authorize_public',11)
        self.send('authorize_public')
        self.assertEqual(self.advance()['status'],'complete')

    def test_changed_contract_invalidates_consent(self):
        self.assign(11,'T4')
        cycle.decide(self.s,11,'ask:ALE-101','ask')
        cycle.decide(self.s,22,'allow:ALE-101','allow')
        item=b.parts(self.s,self.base)[0]
        self.assertTrue(b.can_include(self.s,item))
        for key in ('head','revision','hash','current','tier','receipt','deployment'):
            self.assertFalse(b.can_include(self.s,dict(item,**{key:'T3' if key=='tier' else 'changed'})))

    def test_no_pass_no_merge(self):
        self.start()
        self.api.partial=True
        run=self.advance()
        self.assertEqual(run['error'],'windows_failed')
        self.assertNotIn('merge',self.api.calls)
        self.assertTrue(b.reserved(self.s))

    def test_competing_main_blocks_and_reconciles(self):
        self.start()
        self.api.fail='merge'
        self.assertEqual(self.advance()['status'],'blocked')
        self.assertNotIn('merge',self.api.calls)
        self.api.fail=''
        self.send('retry_release')
        self.assertEqual(self.advance()['status'],'complete')
        self.assertEqual(self.api.calls.count('windows'),1)

    def test_restart_after_mutations_reconciles_without_replays(self):
        self.start()
        for stage in ['windows','merge','tag','record','archive','manifest','publish','notify_primary','notify_copy','linear']:
            self.api.crash=stage
            with self.assertRaises(KeyboardInterrupt):self.advance()
            self.s.db.close()
            self.s=self.worker.intake=Store(self.path)
        self.assertEqual(self.advance()['status'],'complete')
        self.assertEqual(len(set(self.api.calls)),len(self.api.calls))

    def test_unknown_notification_does_not_republish(self):
        self.start()
        self.api.crash='notify_primary'
        with self.assertRaises(KeyboardInterrupt):self.advance()
        self.api.applied.pop('notify_primary')
        result=self.advance()
        self.assertEqual(result['error'],'uncertain')
        self.assertIn('Опубликован с ошибкой',cycle.card(self.s,22,result)['label'])
        self.assertEqual(self.api.calls.count('notify_primary'),1)
        self.assertEqual(self.api.calls.count('publish'),1)

    def test_backup_is_verified_and_read_only(self):
        db=self.root/'synthetic.sqlite3'
        with sqlite3.connect(db) as c:
            c.execute('create table data(id text)')
            c.execute("insert into data values ('test')")
        old=probe.sha(db)
        dest=self.root/'safe.sqlite3'
        self.assertEqual(probe.database(db,dest),probe.database(dest))
        self.assertEqual(probe.sha(db),old)
        with self.assertRaises(FileExistsError):probe.database(db,dest)

    def test_channel_never_overwrites_an_unrelated_artifact(self):
        path=self.root/'test.zip'
        rc.atomic(path,b'original',True)
        with self.assertRaises(DeliveryBlocked):rc.atomic(path,b'different',True)
        self.assertEqual(path.read_bytes(),b'original')

    def test_windows_busy_and_restart_after_uncertain_apply_never_click_twice(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head'),
            'preflight':dict(bat='bat')})
        with patch.object(windows,'probe',return_value={'busy':True}),patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_busy'):
                windows.perform(self.root,run,{},lambda:None)
            self.assertFalse((self.root/'bat-intent.json').exists())
            edge.assert_not_called()
        (self.root/'apply-intent.json').write_text(json.dumps(dict(pid=42,db='data',backup='ok',version='2.0.40')))
        (self.root/'request.json').write_text('{}')
        with patch.object(windows,'ps',side_effect=['PENDING','RESTARTED',
                json.dumps(dict(pid=43,db='data',version='2.0.41')),'','']),patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_uncertain'):
                windows.perform(self.root,run,{},lambda:None)
            result=windows.perform(self.root,run,{},lambda:None)
            self.assertTrue(result['success'])
            self.assertEqual([x.args[0] for x in edge.call_args_list],['verify'])

    def test_dynamic_tag_and_github_race(self):
        adapter=Adapter.__new__(Adapter)
        adapter.release_version='2.0.41'
        with patch.object(adapter,'git') as git:
            super(Adapter,adapter).execute('tag',dict(package_head='abc'))
            git.assert_called_once_with('push','origin','abc:refs/tags/v2.0.41')
        with patch.object(adapter,'refs',return_value={'refs/tags/v2.0.41':'other'}):
            with self.assertRaisesRegex(DeliveryBlocked,'tag_conflict'):
                super(Adapter,adapter).reconcile('tag',dict(package_head='abc'))

    def test_mixed_stand_can_request_but_not_include_foreign_tasks(self):
        self.s.db.execute("UPDATE preview_queue SET user_id=11,body=json_set(body,'$.actual_tier','T4') WHERE identifier='ALE-101'")
        self.s.db.execute("UPDATE drafts SET user_id=11 WHERE id='ALE-101'")
        self.s.set_meta('mini-action:11:ALE-101','accept')
        view=self.send('list',11)
        self.assertNotIn('ALE-102',json.dumps(view))
        self.send('ask:ALE-101',11)
        self.send('manage')
        self.send('consent:ALE-101')
        self.send('return:ALE-101')
        with self.assertRaises(DeliveryBlocked):b.request(self.s,22,'include','ALE-101')
        with self.assertRaises(flow.Invalid):self.send('ask:ALE-101',11)

    def test_linear_partial_close_reconciles(self):
        self.start()
        self.advance()
        run=self.record()
        run['receipts']['preflight']['done']='done'
        adapter=Adapter.__new__(Adapter)
        adapter.worker=SimpleNamespace(config=dict(linear_states=dict(review='review')))
        issues={i['issue']:dict(id=i['issue'],identifier=i['number'],state=dict(id='review',type='started'),
                description='## Описание\n\n'+i['title']) for i in run['plan']['items']}
        mutations=[]
        def call(q,v):
            item=issues[v['id']]
            if q.startswith('mutation'):
                mutations.append(v['id'])
                item.update(description=v['text'],state=dict(id='done',type='completed'))
                if len(mutations)==1:raise TimeoutError
            return dict(issue=item)
        adapter.linear=SimpleNamespace(call=call)
        with self.assertRaises(TimeoutError):adapter.linear_results(run,True)
        self.assertIsNone(adapter.linear_results(run))
        self.assertEqual(adapter.linear_results(run,True)['completed'],['ALE-101','ALE-102'])
        self.assertEqual(mutations,['ALE-101','ALE-102'])
