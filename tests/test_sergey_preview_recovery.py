"""Preview recovery uses isolated SQLite and mock external services only."""
import json
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import Mock,patch

from scripts import sergey_preview as pv, sergey_bundle as bundle, sergey_mini_flow as flow
from scripts.sergey_delivery import contract_hash, DeliveryBlocked, DeliveryStore
from scripts.sergey_intake import Store,TEAM_ID,PROJECT_ID,PARENT_ID,OWNER_LINEAR_ID,LABEL_IDS


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'temp-intake.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        for k,v in dict(owner_preview_owner='22',identity='[1,11,22]',owner_preview_only='1',owner_preview_mode='demo',
                        mini_railway_only='1',sergey_admission='open').items():self.s.set_meta(k,v)
        w=self.worker=pv.PreviewWorker.__new__(pv.PreviewWorker)
        w.intake=self.s
        w.state=DeliveryStore(self.root/'temp-delivery.db')
        self.addCleanup(w.state.db.close)
        w.owner='worker'
        w.adapters={}
        w.next_poll=0
        w.config=dict(origin='https://example.invalid',owner_id=22,mode_id='demo',
                      linear_states=dict(working='working',review='review',queue='queue'))
        self.base=dict(production_head='prod',head='prod',current_head='second',current_deployment='dep2',composition=['2.0.48'])
        bundle.write(self.s,'owner_preview_base',self.base)
        self.issues={}
        w.linear=Mock()
        w.linear.call.side_effect=self.linear
        self.one=self.create('ALE-101','T3','needs_owner')
        self.two=self.create('ALE-102','T2','review')
        self.adapter=Mock()
        self.adapter.implement.return_value=dict(source_head='next',preview_path='/legacy?tab=about')
        self.adapter.deploy.return_value=dict(deployment_id='dep3')
        self.adapter.verify.return_value=dict(deployed_head='next')
        w.adapter=Mock(return_value=self.adapter)

    def create(self,n,tier,stage):
        key=uuid.uuid4().hex
        d=dict(id=key,user_id=11,role='sergey',state='created',tier=tier,revision=1,mini=True,sources=[dict(text=n)],
               owner_preview_mode='demo',ui_version=2,confirmation_update='confirm',analyst_transfer_update='analysis',
               base_release='2.0.48',kind='task',analysis=dict(title='Задача '+n,screen='Меню',actual='Старая',
               expected='Новая',scope=['Подпись'],frozen=['Остальное'],acceptance=['Открыть'],image_observations=[]))
        p=flow.contract(d)
        result=dict(id=p['id'],identifier=n,url='https://example.invalid/'+n)
        d.update(issue_id=p['id'],issue_url=result['url'])
        self.s.save(d)
        self.s.enqueue('linear:'+key,'linear',p)
        self.s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(result),'linear:'+key))
        pv.enqueue_created(self.s,d,p,result)
        r=pv.row(self.s,key)
        body=json.loads(r['body'])
        body.update(base_head='prod',original_base='prod',validated=dict(hash=r['contract_hash'],issue=n,revision=1))
        if stage=='review':
            body.update(source_head='second',deployed_head='second',verified_revision=1,deployment_id='dep2',
                        composition=['2.0.48',n],review_token='test-token')
        else:body.update(blocked_stage='planning',blocker='actual_diff_requires_owner_decision')
        self.worker.update(r,stage,body,active=int(stage=='review'))
        self.issues[p['id']]=dict(result,title=p['title'],description=p['description'],team=dict(id=TEAM_ID),
            project=dict(id=PROJECT_ID),parent=dict(id=PARENT_ID),creator=dict(id=OWNER_LINEAR_ID),
            state=dict(id='review' if stage=='review' else 'working',name='Open',type='started'),
            labels=dict(nodes=[dict(id=LABEL_IDS['origin'],name='Telegram ALE-528'),dict(id=LABEL_IDS[tier],name=tier)]))
        return key

    def linear(self,query,variables):
        if 'children(' in query:return dict(issue=dict(children=dict(nodes=list(self.issues.values()),pageInfo=dict(hasNextPage=False))))
        issue=self.issues[variables['id']]
        if query.startswith('mutation'):
            issue['state']['id']=variables['s']
            return dict(issueUpdate=dict(success=True))
        return dict(issue=issue)

    def schedule(self):
        pv.defer_after_acceptance(self.worker,'ALE-101','ALE-102')

    def accept(self):
        r=pv.row(self.s,self.two)
        b=json.loads(r['body'])
        b.update(accepted_at=42,railway_only_acceptance=True,acceptance_request=dict(
            head='second',deployment_id='dep2',preview_revision=1,update_id='accept'))
        self.s.set_meta('mini-action:11:accept','accept')
        self.worker.update(r,'accepted',b,active=0)
        bundle.write(self.s,'owner_preview_base',dict(self.base,head='second',composition=b['composition']))

    def test_wait_then_resume_through_review_no_owner_action(self):
        self.schedule()
        before=pv.row(self.s,self.one)
        self.assertEqual(before['stage'],'deferred')
        self.assertEqual(self.worker.claim()['draft_id'],self.two)
        self.assertIn('ALE-102',flow.sergey_card(self.s,22,'ALE-101')['label'])
        self.s.db.close()
        self.worker.intake=self.s=Store(self.path)
        self.accept()
        with patch.object(bundle,'baseline'),patch('scripts.sergey_recheck.live_build',return_value=True):
            for _ in range(4):self.worker.tick()
        result=pv.row(self.s,self.one)
        self.assertEqual(result['stage'],'review')
        self.assertEqual(json.loads(result['body'])['base_head'],'second')
        self.assertEqual(json.loads(result['body'])['composition'],['2.0.48','ALE-102','ALE-101'])
        self.assertEqual(result['contract_hash'],before['contract_hash'])
        self.assertEqual(result['revision'],1)
        self.assertEqual(self.issues[result['issue_id']]['state']['id'],'review')
        self.adapter.implement.assert_called_once()
        self.adapter.deploy.assert_called_once()
        self.adapter.verify.assert_called_once()
        self.assertEqual(pv.row(self.s,self.two)['stage'],'accepted')
        self.assertFalse(self.s.meta('bundle_release_lock'))
        self.assertFalse(self.s.meta('bundle_hold'))

    def test_mismatch_and_incomplete_acceptance_do_not_activate(self):
        self.schedule()
        with self.assertRaises(DeliveryBlocked):self.schedule()
        self.s.db.execute("UPDATE preview_queue SET active=0,stage='cancelled' WHERE draft_id=?",(self.two,))
        self.assertIsNone(self.worker.claim())
        self.accept()
        self.s.db.execute("UPDATE preview_queue SET revision=2 WHERE draft_id=?",(self.one,))
        self.assertIsNone(self.worker.claim())
        self.assertEqual(pv.row(self.s,self.one)['stage'],'deferred')
        self.adapter.implement.assert_not_called()

    def test_waiting_owner_category_edit_preserves_retry(self):
        from scripts import sergey_tiers as tiers
        self.schedule()
        item=tiers.options(self.s,22,'ALE-101')
        self.assertTrue(item['editable'])
        self.s.set_meta('mini-action:22:change','set_tier:T4')
        tiers.request(self.s,22,'ALE-101','T4',item['stamp'],'change')
        def change(query,variables):
            if query!=tiers.MUTATION:return self.linear(query,variables)
            issue=self.issues[variables['id']]
            issue['description']=variables['d']
            issue['labels']['nodes'][-1]=dict(id=LABEL_IDS['T4'],name='T4')
            return dict(issueUpdate=dict(success=True))
        self.worker.linear.call.side_effect=change
        tiers.sync(self.worker,bundle.read(self.s,tiers.OP))
        self.accept()
        r=self.worker.claim()
        self.assertEqual(r['stage'],'queued')
        self.assertTrue(flow.preflight(self.worker,r))
        self.assertEqual(json.loads(r['body'])['tier'],'T4')

    def test_unavailable_stand_rechecks_before_start_without_requesting_approval(self):
        self.schedule()
        self.accept()
        with patch.object(bundle,'baseline'),patch('scripts.sergey_recheck.live_build',
                side_effect=[DeliveryBlocked('bundle_railway_unavailable'),True]):
            self.worker.tick()
            self.assertIn('Повторно',flow.sergey_card(self.s,22,'ALE-101')['label'])
            self.assertEqual(self.s.db.execute("select count(*) from outbox where key like 'preview-blocker:%'").fetchone()[0],0)
            self.worker.retry_after=0
            self.worker.tick()
        self.assertEqual(pv.row(self.s,self.one)['stage'],'planning')
        self.adapter.implement.assert_not_called()

    def test_no_retry_with_published_side_effect(self):
        self.worker.state.operation(pv.job_id(pv.row(self.s,self.one)),'deployment','started',{})
        with self.assertRaises(DeliveryBlocked):self.schedule()
        self.assertEqual(pv.row(self.s,self.one)['stage'],'needs_owner')

    def test_unverified_failure_releases_slot_and_sends_only_final_status(self):
        self.schedule()
        self.accept()
        self.adapter.implement.side_effect=DeliveryBlocked('codex_qa_rejected')
        with patch.object(bundle,'baseline'),patch('scripts.sergey_recheck.live_build',return_value=True):
            self.worker.tick()
            r=pv.row(self.s,self.one)
            facade=pv.Facade(self.worker,r)
            job=dict(id=pv.job_id(r),fence=r['fence'])
            facade.progress(job,'repair',2)
            self.assertIn('дорабатывает',flow.sergey_card(self.s,22,'ALE-101')['label'])
            self.assertEqual(self.s.db.execute("select count(*) from outbox where key like 'preview-blocker:%'").fetchone()[0],0)
            self.worker.tick()
            self.worker.reconcile_notifications()
        result=pv.row(self.s,self.one)
        self.assertEqual(result['stage'],'blocked')
        self.assertFalse(result['active'])
        self.assertEqual(self.s.db.execute("select count(*) from outbox where key like 'preview-blocker:%'").fetchone()[0],1)
        self.adapter.deploy.assert_not_called()
        self.assertEqual(bundle.read(self.s,'owner_preview_base')['head'],'second')
