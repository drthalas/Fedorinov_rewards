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
                         backup=True,writers=True,restart=True,parity=True,ui=True,data=not self.partial,success=True,cleanup=True)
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
    def test_candidate_tracks_only_accepted_label_edits(self):
        old='<dt>Режим работы</dt>'
        role='<p class="about-team-role">Разработка проекта</p>'
        before=old+'<dd>Рабочий режим</dd>'+role+'<p>Имена</p>'
        after=before.replace('Режим работы','Рабочий режим').replace('Разработка проекта','Разработчики')
        test=old+' '+role[3:]+' <dt>Commit</dt>'
        edits=[dict(path=rc.TEMPLATE,old=role,new=role.replace('Разработка проекта','Разработчики')),
               dict(path=rc.TEMPLATE,old=old,new='<dt>Рабочий режим</dt>')]
        self.assertEqual(rc.about_regression(before,after,test,edits),
                         '<dt>Рабочий режим</dt> class="about-team-role">Разработчики</p> <dt>Commit</dt>')
        self.assertEqual(rc.about_regression(before,before,test,[]),test)
        for changed in (before,after.replace('Имена',''),after+'<dt>Рабочий режим</dt>'):
            with self.assertRaisesRegex(DeliveryBlocked,'about_contract_changed'):
                rc.about_regression(before,changed,test,edits)
        with self.assertRaisesRegex(DeliveryBlocked,'about_contract_changed'):
            rc.about_regression(before,after,test,edits[:1])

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
        self.assertEqual(self.advance()['status'],'choose_windows')
        self.assertNotIn('channel',self.api.calls)
        with self.assertRaises(flow.Invalid):self.send('windows_auto',11)
        self.send('windows_auto')
        self.assertEqual(self.advance()['status'],'approval')
        self.assertNotIn('merge',self.api.calls)
        with self.assertRaises(flow.Invalid):self.send('authorize_public',11)
        self.send('authorize_public')
        self.assertEqual(self.advance()['status'],'complete')

    def test_owner_manual_review_is_not_publication_and_survives_restart(self):
        self.assign(22,'T4')
        self.start()
        self.assertEqual(self.advance()['status'],'choose_windows')
        options=self.send('windows_manual')
        stale=self.payload.copy()
        with self.assertRaises(flow.Invalid):self.send('windows_auto')
        self.s.db.close()
        self.s=Store(self.path)
        self.worker.intake=self.s
        self.assertEqual(flow.mutate(self.s,22,stale,release_reader=None)['version'],options['version'])
        self.advance(1)
        run=self.record()
        self.assertEqual(run['stage'],'windows')
        receipt=dict(binding=cycle.windows_binding(run),runtime='d'*64,sha256='sha',package_head='product',
                     previous='2.0.40',version='2.0.41',backup=True,writers=True,restart=True,parity=True,
                     ui=False,data=True,success=False,cleanup=False)
        self.api.applied['windows']=receipt
        self.assertEqual(self.advance()['status'],'manual_review')
        with self.assertRaises(flow.Invalid):self.send('authorize_public')
        with self.assertRaises(flow.Invalid):self.send('manual_pass',11)
        self.send('manual_pass')
        self.api.applied['windows']=dict(receipt,cleanup=True)
        self.assertEqual(self.advance()['status'],'approval')
        self.assertNotIn('merge',self.api.calls)
        self.send('authorize_public')
        self.assertEqual(self.advance()['status'],'complete')
        self.assertEqual(self.api.calls.count('merge'),1)

    def test_windows_choice_cannot_cross_artifacts(self):
        self.assign(22,'T3')
        self.start()
        self.advance()
        self.send('windows_auto')
        run=self.record()
        run['receipts']['package']['sha256']='changed'
        b.write(self.s,cycle.KEY+'2.0.41',run)
        self.assertEqual(self.advance()['error'],'manual_invalid')
        self.assertNotIn('channel',self.api.calls)

    def test_manual_bat_waits_for_backup_and_never_uses_automatic_apply(self):
        self.assign(22,'T4')
        self.start()
        self.advance()
        self.send('windows_manual')
        self.advance(1)
        run=self.record()
        run['receipts']['package'].update(version='2.0.41',files={},filename='test.zip')
        run['receipts']['preflight']['bat']='expected'
        before=dict(pid=21,db='same',backup='verified',version='2.0.40',at=time.time())
        after=dict(pid=23,db='same',version='2.0.41',runtime='e'*64)
        replies=['','WAIT',json.dumps(before),'INSTALLING',json.dumps(after),'CLIENT','CLEAN']
        with patch.object(windows,'ps',side_effect=replies) as ps,patch.object(windows,'edge') as edge, \
                patch.object(windows.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
            for waiting in ('manual_launch','manual_update','windows_installing'):
                with self.assertRaisesRegex(cycle.Wait,waiting):
                    windows.manual(self.root,run,lambda:None)
            proof=windows.manual(self.root,run,lambda:None)
            self.assertFalse(proof['success'])
            self.assertFalse(proof['cleanup'])
            self.assertEqual(windows.manual(self.root,run,lambda:None),proof)
            run.update(manual_proof=proof,manual_review={'passed':True})
            with self.assertRaisesRegex(cycle.Wait,'windows_cleanup_wait'):
                windows.manual(self.root,run,lambda:None)
            self.assertTrue(windows.manual(self.root,run,lambda:None)['cleanup'])
            self.assertFalse(any('Start-ScheduledTask' in x.args[0] for x in ps.call_args_list))
            edge.assert_not_called()
            self.assertFalse((self.root/'apply-intent.json').exists())

    def test_manual_failure_cannot_authorize_or_publish(self):
        self.assign(22,'T3')
        self.start()
        self.advance()
        self.send('windows_manual')
        self.advance(1)
        run=self.record()
        receipt=dict(binding=cycle.windows_binding(run),runtime='d'*64,sha256='sha',package_head='product',
                     previous='2.0.40',version='2.0.41',backup=True,writers=True,restart=True,parity=True,
                     ui=False,data=True,success=False,cleanup=False)
        self.api.applied['windows']=receipt
        self.assertEqual(self.advance()['status'],'manual_review')
        self.send('manual_fail')
        self.api.applied['windows']=dict(receipt,cleanup=True)
        self.assertEqual(self.advance()['error'],'manual_rejected')
        for cmd in ('manual_pass','authorize_public','retry_release'):
            with self.assertRaises(flow.Invalid):self.send(cmd)
        self.assertNotIn('merge',self.api.calls)

    def test_expired_manual_copy_waits_for_owner_and_binds_refresh(self):
        self.assign(22,'T4')
        self.start()
        self.advance()
        self.send('windows_manual')
        self.advance(1)
        with patch.object(self.api,'execute',side_effect=cycle.Wait('manual_refresh')):
            self.assertEqual(self.advance()['status'],'manual_refresh')
        with self.assertRaises(flow.Invalid):self.send('refresh_backup',11)
        self.send('refresh_backup')
        run=self.record()
        cycle.active(self.s,run)
        run['refresh_backup']['artifact']='other'
        with self.assertRaises(DeliveryBlocked):cycle.active(self.s,run)

    def test_high_risk_approval_is_rechecked_before_merge(self):
        self.assign(22,'T4')
        self.start()
        self.advance()
        self.send('windows_auto')
        self.assertEqual(self.advance()['status'],'approval')
        self.send('authorize_public')
        run=self.advance(1)
        self.assertEqual(run['stage'],'merge')
        run['receipts']['windows']['backup_sha']='changed'
        b.write(self.s,cycle.KEY+'2.0.41',run)
        self.assertEqual(self.advance()['status'],'blocked')
        self.assertNotIn('merge',self.api.calls)

    def test_previous_bot_cleanup_requires_proven_owner_and_success(self):
        previous=self.root/'2.0.41'
        previous.mkdir()
        current=self.root/'2.0.42'
        key='c'*32
        req=dict(sha256='sha')
        (previous/'bat-intent.json').write_text(json.dumps(dict(task='ALE528-'+key+'-BAT')))
        (previous/'request.json').write_text(json.dumps(req))
        (previous/'updated-runtime').write_text('b'*64)
        busy=dict(busy=True)
        with patch.object(windows,'probe',return_value=busy),patch.object(windows,'cleanup') as close, \
                patch.object(windows,'ps',return_value='not-owned') as ps:
            self.assertEqual(windows.prepare_stand(current,{},lambda:None),busy)
            ps.assert_not_called()
            (previous/('windows-verified-'+key+'.json')).write_text(json.dumps(dict(
                execution=key,request=b.fingerprint(req),runtime='b'*64,receipt=dict(sha256='sha',success=True))))
            with self.assertRaises(DeliveryBlocked):windows.prepare_stand(current,{},lambda:None)
            close.assert_not_called()
            ps.return_value='OWNED'
            windows.prepare_stand(current,{},lambda:None)
            windows.prepare_stand(current,{},lambda:None)
            close.assert_called_once()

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

    def test_slow_github_draft_discovery_never_creates_a_second_release(self):
        self.start()
        read=self.api.reconcile
        execute=self.api.execute
        def delayed(stage,run):
            receipt=execute(stage,run)
            return None if stage=='record' else receipt
        with patch.object(self.api,'execute',side_effect=delayed),patch.object(
                self.api,'reconcile',side_effect=lambda stage,run:None if stage=='record' else read(stage,run)):
            result=self.advance()
            self.assertEqual(result['error'],'github_pending')
        result['retry_at']=0
        b.write(self.s,cycle.KEY+'2.0.41',result)
        self.assertEqual(self.advance()['status'],'complete')
        self.assertEqual(self.api.calls.count('record'),1)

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
        with patch.object(windows,'ps',side_effect=['PENDING','RESTARTED','e'*64,
                json.dumps(dict(pid=43,db='data',version='2.0.41',runtime='e'*64)),'','CLOSE','CLEAN']),patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_uncertain'):
                windows.perform(self.root,run,{},lambda:None)
            result=windows.perform(self.root,run,{},lambda:None)
            self.assertTrue(result['success'])
            self.assertTrue(result['cleanup'])
            self.assertEqual([x.args[0] for x in edge.call_args_list],['verify','close'])

    def test_edge_pre_submit_failure_rechecks_backup_but_intent_prevents_replay(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        (self.root/'bat-intent.json').write_text(json.dumps(dict(at=time.time())))
        (self.root/'request.json').write_text('{}')
        before=dict(pid=42,db='data',backup='ok',version='2.0.40',runtime='d'*64,at=time.time())
        setup=['READY','READY',before['runtime'],json.dumps(before),'']
        intent=self.root/'apply-intent.json'
        def disconnected(mode,req,config,prepared,record):
            self.assertEqual(record,intent)
            self.assertEqual(mode,'apply')
            self.assertFalse(intent.exists())
            intent.hardlink_to(prepared)
            raise TimeoutError
        with patch.object(windows,'ps',side_effect=setup*2+['PENDING']),patch.object(windows,'edge') as edge:
            edge.side_effect=DeliveryBlocked('windows_edge_form')
            with self.assertRaisesRegex(cycle.Wait,'windows_edge_form'):
                windows.perform(self.root,run,{},lambda:None)
            self.assertFalse(intent.exists())
            edge.side_effect=disconnected
            for _ in range(2):
                with self.assertRaisesRegex(cycle.Wait,'windows_uncertain'):
                    windows.perform(self.root,run,{},lambda:None)
            self.assertEqual(edge.call_count,2)
            self.assertEqual(json.loads(intent.read_text()),before)

    def test_verify_timeout_after_install_retries_only_read_checks(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        (self.root/'apply-intent.json').write_text(json.dumps(dict(pid=42,db='data',backup='ok',version='2.0.40')))
        (self.root/'request.json').write_text('{}')
        after=dict(pid=43,db='data',version='2.0.41',runtime='d'*64)
        checks=['RESTARTED','d'*64,json.dumps(after),'']
        with patch.object(windows,'ps',side_effect=checks*2+['CLOSE','CLEAN']),patch.object(
                windows,'edge',side_effect=[cycle.Wait('windows_verify_timeout'),None,None]) as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_verify_timeout'):
                windows.perform(self.root,run,{},lambda:None)
            self.assertFalse(list(self.root.glob('windows-failed-*')))
            self.assertTrue(windows.perform(self.root,run,{},lambda:None)['cleanup'])
            self.assertEqual([x.args[0] for x in edge.call_args_list],['verify','verify','close'])

    def test_no_relaunch_on_failed_proof_or_missing_receipt(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        fail=self.root/('windows-failed-'+run['id']+'.json')
        fail.write_text(json.dumps(dict(execution=run['id'],request='wrong',error='windows_failed')))
        with patch.object(windows,'edge') as edge,patch.object(windows,'ps') as ps:
            with self.assertRaisesRegex(DeliveryBlocked,'windows_cleanup'):
                windows.perform(self.root,run,{},lambda:None)
            edge.assert_not_called()
            ps.assert_not_called()

    def test_dynamic_tag_and_github_race(self):
        adapter=Adapter.__new__(Adapter)
        adapter.release_version='2.0.41'
        with patch.object(adapter,'git') as git:
            super(Adapter,adapter).execute('tag',dict(package_head='abc'))
            git.assert_called_once_with('push','origin','abc:refs/tags/v2.0.41')
        with patch.object(adapter,'refs',return_value={'refs/tags/v2.0.41':'other'}):
            with self.assertRaisesRegex(DeliveryBlocked,'tag_conflict'):
                super(Adapter,adapter).reconcile('tag',dict(package_head='abc'))

    def test_cleanup_retries_after_edge_exit_without_another_apply(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        (self.root/'apply-intent.json').write_text(json.dumps(dict(pid=42,db='data',backup='ok',version='2.0.40')))
        (self.root/'request.json').write_text('{}')
        after=dict(pid=43,db='data',version='2.0.41',runtime='d'*64)
        with patch.object(windows,'ps',side_effect=['RESTARTED','d'*64,json.dumps(after),'','CLOSE',
                 cycle.Wait('windows_busy'),'CLOSED','CLEAN']),patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_cleanup_wait'):
                windows.perform(self.root,run,{},lambda:None)
            self.assertTrue(windows.perform(self.root,run,{},lambda:None)['cleanup'])
            self.assertEqual([x.args[0] for x in edge.call_args_list],['verify','close'])
            run['receipts']['package']['sha256']='changed'
            with self.assertRaisesRegex(DeliveryBlocked,'windows_cleanup'):
                windows.perform(self.root,run,{},lambda:None)

    def test_cleanup_waits_for_browser_without_stopping_it(self):
        (self.root/'request.json').write_text('{}')
        with patch.object(windows,'ps',side_effect=['CLOSED','CLIENT_BROWSER']),patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(cycle.Wait,'windows_cleanup_wait') as status:
                windows.cleanup(self.root,'',{}, {},dict(runtime='c'*64,receipt={}))
            self.assertIn('вкладку',status.exception.detail)
            edge.assert_not_called()

    def test_edge_start_is_verified_before_backup_or_apply(self):
        run=dict(id='a'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        (self.root/'bat-intent.json').write_text(json.dumps(dict(at=time.time())))
        (self.root/'request.json').write_text('{}')
        with patch.object(windows,'ps',side_effect=['READY','21']) as ps,patch.object(windows,'edge') as edge:
            with self.assertRaisesRegex(DeliveryBlocked,'windows_edge_profile'):
                windows.perform(self.root,run,{},lambda:None)
            self.assertIn('LOCALAPPDATA',ps.call_args_list[0].args[0])
            self.assertIn('Require-Edge',ps.call_args_list[1].args[0])
            edge.assert_not_called()
        self.assertFalse((self.root/'apply-intent.json').exists())

    def test_cleanup_refuses_reused_pid_or_running_updater(self):
        identity=dict(managed=True,application_id='fedorinov-rewards-backend',port=8080,host='127.0.0.1',
                      install_root=str(self.root.resolve()),version='2.0.41',pid=45,build_id='a'*64,
                      process_start_marker='start',instance_token='a'*32)
        digest=probe.runtime_fingerprint(identity,self.root.resolve())
        for field in ('pid','process_start_marker','instance_token','version','build_id','port','host','install_root'):
            with self.subTest(field=field),self.assertRaises(RuntimeError):
                probe.stop_verified(self.root.resolve(),{},dict(identity,**{field:'other'}),digest,
                                    lambda _:self.fail('identity was not rejected'))
        with self.assertRaises(RuntimeError):
            probe.stop_verified(self.root.resolve(),{},identity,digest,lambda _:dict(status='running'))

    def test_failure_cleanup_never_converts_to_success(self):
        run=dict(id='b'*32,plan={'base':self.base},receipts={
            'package':dict(version='2.0.41',filename='test.zip',sha256='sha',files={},head='head')})
        (self.root/'original-runtime').write_text('b'*64)
        with patch.object(windows,'verify',side_effect=DeliveryBlocked('backup_failed')) as verify,\
                patch.object(windows,'cleanup') as close:
            for _ in range(2):
                with self.assertRaisesRegex(DeliveryBlocked,'backup_failed'):
                    windows.perform(self.root,run,{},lambda:None)
            self.assertEqual(close.call_count,2)
            verify.assert_called_once()

    def test_no_cleanup_no_publication(self):
        self.start()
        self.advance(3)
        self.api.applied['windows']=dict(sha256='sha',package_head='product',previous='2.0.40',version='2.0.41',
                                         backup=True,writers=True,restart=True,parity=True,ui=True,data=True,success=True)
        self.assertEqual(self.advance()['error'],'windows_cleanup')
        self.assertNotIn('merge',self.api.calls)

    def test_windows_reason_shows_port_but_not_raw_commands(self):
        for reason in ('python.exe PID 10244 port 8495','port 8080','BAT','session'):
            host=dict(busy=True,reason=reason)
            with self.assertRaises(cycle.Wait) as caught:windows.ensure_idle(host)
            self.assertTrue(caught.exception.detail)
            if '8495' in reason:self.assertIn('8495',caught.exception.detail)
        self.assertNotIn('secret',windows.busy_reason(dict(reason='secret command',busy=True)))
        self.assertEqual(windows.busy_reason(dict(busy=False)),'')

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
                return dict(issueUpdate=dict(success=True))
            return dict(issue=item)
        adapter.linear=SimpleNamespace(call=call)
        with self.assertRaises(TimeoutError):adapter.linear_results(run,True)
        first=issues['ALE-101']
        first['description']=first['description'].replace('](https://github.com/','](<https://github.com/')[:-1]+'>)'
        self.assertIsNone(adapter.linear_results(run))
        self.assertEqual(adapter.linear_results(run,True)['completed'],['ALE-101','ALE-102'])
        self.assertEqual(mutations,['ALE-101','ALE-102'])
        first['description']=first['description'].replace('v2.0.41>)','v2.0.42>)')
        with self.assertRaisesRegex(DeliveryBlocked,'linear_changed'):adapter.linear_results(run,True)
        self.assertEqual(mutations,['ALE-101','ALE-102'])
