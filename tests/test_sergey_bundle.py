import json
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
import uuid

from scripts import sergey_bundle as bundle, sergey_mini_flow as flow
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from scripts.sergey_preview import PreviewWorker


def fixture(s):
    for k,v in dict(owner_preview_owner='22',identity='[1,11,22]',owner_preview_only='1',
                    owner_preview_mode='demo',mini_railway_only='1').items():
        s.set_meta(k,v)
    for n,kind,title in [('ALE-101','task','Изменить подпись'),('ALE-102','bug','Исправить заголовок')]:
        text='## Описание\n\n'+title
        digest=bundle.contract_hash(text)
        s.save(dict(id=n,issue_id=n,user_id=22,kind=kind,state='created',tier='T1',revision=1,
                    analysis=dict(title=title),issue_url='https://example.invalid/'+n,mini=True))
        b=dict(tier='T1',mode='demo',contract=text,source_head=n,deployed_head=n,deployment_id='dep'+n,
               accepted_at=12,railway_only_acceptance=True,verified_revision=1,
               validated=dict(hash=digest,revision=1),history=[],
               acceptance_request=dict(update_id=n,preview_revision=1,head=n,deployment_id='dep'+n))
        s.set_meta('mini-action:22:'+n,'accept')
        s.db.execute("INSERT INTO preview_queue VALUES(?,22,?,?,1,1,?,'accepted',0,NULL,0,0,?,0)",
                     (n,n,n,digest,json.dumps(b)))
    base=dict(head=n,current_head=n,current_deployment='dep'+n,production_head='prod',
              composition=['2.0.40','ALE-101','ALE-102'])
    bundle.write(s,'owner_preview_base',base)
    return base


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-archive.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        self.base=fixture(self.s)
        self.worker=SimpleNamespace(intake=self.s,state=Mock(),config={'origin':'https://example.invalid'})
        self.worker.state.operation.return_value=None

    def send(self,cmd,user=22):
        state=flow.snapshot(self.s,user)
        self.payload=dict(id=str(uuid.uuid4()),version=state['version'],command=cmd)
        return flow.mutate(self.s,user,self.payload,release_reader=None)

    def test_confirm_cancel_stale_duplicate_restart_and_history(self):
        self.send('list')
        self.send('show_bugs')
        self.send('task:ALE-102')
        self.send('archive:ALE-102')
        self.assertEqual(self.send('archive_cancel')['view'],['card','ALE-102'])
        self.assertFalse(bundle.reserved(self.s))
        self.send('archive:ALE-102')
        self.send('archive_confirm')
        self.assertFalse(self.s.meta('archive:ALE-102'))
        self.assertIsNone(PreviewWorker.claim(self.worker))
        op=bundle.read(self.s,'bundle_op')
        self.s.db.close()
        self.s=Store(self.path)
        flow.mutate(self.s,22,self.payload,release_reader=None)
        self.assertEqual(op,bundle.read(self.s,'bundle_op'))
        base=dict(self.base,head='clean',current_head='clean',current_deployment='clean-dep',
                  composition=['2.0.40','ALE-101'],bundle_revision=1,bundle_head='clean')
        bundle.finish(self.s,op,base,'https://example.invalid')
        self.assertFalse(bundle.reserved(self.s))
        self.assertEqual(flow.row(self.s,'ALE-102')['stage'],'accepted')
        self.assertEqual([x['number'] for x in bundle.parts(self.s,base)],['ALE-101'])
        with self.assertRaises(DeliveryBlocked):bundle.finish(self.s,op,base,'')
        self.send('home')
        self.assertEqual(self.send('list')['counts'],dict(task=1,bug=0,archive=1))
        self.assertEqual(self.send('show_archive')['tasks'][0]['stage'],'archived')
        self.assertFalse(self.send('task:ALE-102')['actions'])
        with self.assertRaises(flow.Invalid):self.send('archive:ALE-102')

    def test_only_inflight_operation_reserves_preview(self):
        state=self.send('bundle')
        self.assertEqual(state['tasks'],[])
        self.assertNotIn('ALE-101',json.dumps(state))
        self.assertEqual(state['releases'][0]['count'],0)
        self.assertEqual(state['releases'][0]['title'],'Релиз 2.0.41')
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101')
        self.send('release:current')
        self.send('list')
        self.assertFalse(bundle.reserved(self.s))
        with self.assertRaises(flow.Invalid):self.send('freeze')
        with self.assertRaises(DeliveryBlocked):bundle.request(self.s,22,'freeze')
        self.send('include:ALE-101')
        op=bundle.read(self.s,'bundle_op')
        self.assertEqual(len(op['items']),2)
        self.assertIsNone(PreviewWorker.claim(self.worker))
        bundle.finish(self.s,op,self.base,'https://example.invalid')
        self.assertFalse(bundle.reserved(self.s))
        with self.assertRaises(flow.Invalid):self.send('publish')
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        self.send('show_bugs')
        self.send('include:ALE-102')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'https://example.invalid')
        self.assertEqual(self.send('back')['view'],['release','current'])
        checking=self.send('review_bundle')
        self.assertEqual(checking['view'],['release','current'])
        self.assertEqual(len(checking['release_card']['items']),2)
        self.assertFalse(checking['text'])
        self.assertEqual(checking['release_card']['pending'],'review_bundle')
        self.assertFalse(checking['release_card']['reviewed'])
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'https://example.invalid')
        self.assertEqual(bundle.read(self.s,'bundle_hold')['reviewed']['user'],22)
        detail=flow.snapshot(self.s,22)
        self.assertEqual(detail['release_card']['label'],'Состав подтверждён и готов к публикации')
        self.assertEqual(detail['release_card']['title'],'Релиз 2.0.41')
        self.assertEqual(detail['preview'],'https://example.invalid')
        self.assertIn(dict(label='Открыть стенд релиза',command='bundle_stand'),detail['actions'])
        with self.assertRaises(flow.Invalid):self.send('publish')
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        with self.assertRaises(flow.Invalid):self.send('unfreeze')
        self.assertFalse(bundle.reserved(self.s))

    def start_extension(self):
        for kind,n in [('include','ALE-101'),('include','ALE-102'),('review_bundle',None)]:
            op=bundle.request(self.s,22,kind,n)
            bundle.finish(self.s,op,self.base,'https://example.invalid')
        n='ALE-103'
        text='## Описание\n\nЕщё одна задача'
        digest=bundle.contract_hash(text)
        self.s.save(dict(id=n,issue_id=n,user_id=22,kind='task',state='created',tier='T1',revision=1,
                        analysis=dict(title='Ещё одна задача'),issue_url='https://example.invalid/'+n,mini=True))
        b=dict(tier='T1',mode='demo',contract=text,history=[],confirmation_update='create')
        self.s.db.execute("INSERT INTO preview_queue VALUES(?,22,?,?,1,1,?,'queued',0,NULL,0,0,?,0)",
                          (n,n,n,digest,json.dumps(b)))
        self.s.enqueue('linear:'+n,'linear',dict(mini=True,draft_id=n,id=n))
        self.s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(dict(id=n,identifier=n)),'linear:'+n))
        w=PreviewWorker.__new__(PreviewWorker)
        w.intake=self.s
        w.config=dict(mode_id='demo',owner_id=22,linear_states=dict(review='review'))
        w.owner='test-worker'
        w.state=self.worker.state
        return w

    def test_reviewed_bundle_allows_next_task_and_preserves_choices_across_restart(self):
        w=self.start_extension()
        self.assertFalse(bundle.tick(w))
        self.s.set_meta('bundle_release_lock','test-execution')
        self.assertIsNone(w.claim())
        self.s.set_meta('bundle_release_lock','')
        r=w.claim()
        self.assertEqual(r['identifier'],'ALE-103')
        self.assertFalse(bundle.read(self.s,'bundle_hold').get('reviewed'))
        self.assertEqual(self.send('bundle')['releases'][0]['label'],'Формируется')
        self.assertEqual(self.send('release:current')['release_card']['progress'],'ALE-103 · В очереди')
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        self.s.db.close()
        self.s=w.intake=Store(self.path)
        self.assertEqual(w.claim()['fence'],r['fence'])
        b=json.loads(r['body'])
        b.update(source_head='new',deployed_head='new',deployment_id='dep3',verified_revision=1,
                 review_token='r3',validated=dict(hash=r['contract_hash'],revision=1),preview_url='https://example.invalid/new',
                 composition=self.base['composition']+['ALE-103'])
        bundle.write(self.s,'owner_preview_base',dict(self.base,current_head='new',current_deployment='dep3'))
        w.update(r,'review',b)
        detail=flow.snapshot(self.s,22)
        self.assertEqual([x['number'] for x in detail['release_card']['items']],['ALE-101','ALE-102'])
        self.assertEqual(detail['preview'],b['preview_url'])
        self.assertFalse(detail['release_card']['reviewed'])
        self.send('list')
        self.assertEqual(self.send('task:ALE-103')['task']['token'],'r3')
        with patch.object(flow,'live_build',return_value=True):self.send('accept')
        r=w.claim()
        adapter=Mock()
        adapter.status.return_value=dict(latestDeployment=dict(id='dep3',status='SUCCESS'))
        adapter.http.return_value=(200,json.dumps(dict(source_head='new',delivery_issue='ALE-103',contract_revision=1)))
        w.finish_mini_acceptance(r,json.loads(r['body']),dict(state=dict(id='review')),adapter)
        result=bundle.inspect(self.s,22)
        self.assertEqual([i['included'] for i in result['items']],[True,True,False])
        self.assertFalse(result['reviewed'])
        self.assertNotIn('review_bundle',dict(result['commands']).values())
        self.send('back')
        self.send('include:ALE-103')
        next_base=bundle.read(self.s,'owner_preview_base')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),next_base,b['preview_url'])
        self.assertEqual(self.send('back')['release_card']['label'],'Ожидает подтверждения')
        self.send('review_bundle')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),next_base,b['preview_url'])
        self.assertTrue(bundle.inspect(self.s,22)['reviewed'])
        self.assertFalse(bundle.reserved(self.s))

    def test_canceled_extension_leaves_inclusions_without_publishing(self):
        w=self.start_extension()
        r=w.claim()
        w.update(r,'cancelled',active=0)
        result=bundle.inspect(self.s,22)
        self.assertEqual([i['included'] for i in result['items']],[True,True])
        self.assertFalse(result['reviewed'])
        self.assertNotIn('editing',bundle.read(self.s,'bundle_hold'))

    def test_decisions_are_per_item_and_cannot_release_a_subset(self):
        state=self.send('bundle')
        self.assertEqual(state['releases'][0]['label'],'Формируется')
        self.send('home')
        self.send('list')
        with self.assertRaises(flow.Invalid):self.send('include:ALE-102')
        self.send('show_bugs')
        self.assertFalse(state['text'])
        with self.assertRaises(flow.Invalid):self.send('include:ALE-777')
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101',11)
        waiting=self.send('include:ALE-102')
        self.assertEqual(waiting['view'],['list',0])
        self.assertEqual(waiting['list_kind'],'bug')
        self.assertTrue(waiting['tasks'][0]['waiting'])
        self.assertFalse(waiting['tasks'][0]['included'])
        self.assertFalse(waiting['text'])
        payload=self.payload
        op=bundle.read(self.s,'bundle_op')
        self.assertEqual(op['number'],'ALE-102')
        self.assertEqual(op['items'],op['original'])
        bundle.finish(self.s,op,self.base,'https://example.invalid')
        self.s.db.close()
        self.s=Store(self.path)
        state=flow.mutate(self.s,22,payload,release_reader=None)
        self.assertTrue(state['tasks'][0]['included'])
        self.assertNotIn('waiting',state['tasks'][0])
        self.assertFalse(self.s.meta('bundle_op'))
        with self.assertRaises(flow.Invalid):self.send('include:ALE-102')
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        with self.assertRaises(DeliveryBlocked):bundle.request(self.s,22,'review_bundle')
        self.send('home')
        self.assertEqual(self.send('bundle')['releases'][0]['count'],1)
        card=self.send('release:current')
        self.assertEqual([i['number'] for i in card['release_card']['items']],['ALE-102'])
        self.assertEqual(card['release_card']['remaining'],1)
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        self.send('list')
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        base=dict(self.base,head='clean',current_head='clean',current_deployment='clean-dep',
                  composition=['2.0.40','ALE-102'],bundle_revision=2,bundle_head='clean')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),base,'https://example.invalid')
        self.assertTrue(bundle.inspect(self.s,22)['items'][0]['included'])
        self.assertFalse(bundle.read(self.s,'bundle_hold').get('reviewed'))

    def test_include_checks_actual_build_without_deployment(self):
        self.send('list')
        self.send('include:ALE-101')
        with patch.object(bundle,'validate',side_effect=DeliveryBlocked('bundle_preview_changed')):
            bundle.tick(self.worker)
        self.assertFalse(bundle.reserved(self.s))
        self.assertFalse(bundle.inspect(self.s,22)['items'][0]['included'])
        self.send('include:ALE-101')
        with patch.object(bundle,'validate') as validate, patch.object(bundle,'adapter') as adapter, \
                patch.object(bundle,'replay',return_value=('tree',[])), patch.object(bundle,'git',return_value=b'tree'):
            bundle.tick(self.worker)
            validate.assert_called_once()
            adapter.assert_not_called()
        self.assertTrue(bundle.inspect(self.s,22)['items'][0]['included'])
        self.assertFalse(bundle.read(self.s,'bundle_hold').get('reviewed'))
        self.assertEqual(bundle.read(self.s,'owner_preview_base'),self.base)

    def fail_inclusion(self):
        self.send('list')
        self.send('include:ALE-101')
        # A saved failure from before the Railway retry was introduced.
        with patch.object(bundle,'run',side_effect=subprocess.TimeoutExpired(['railway','status'],12)):
            bundle.tick(self.worker)
        self.send('home')
        self.send('bundle')
        return self.send('release:current')

    def test_release_can_retry_only_the_failed_include_after_restart(self):
        before=self.fail_inclusion()
        self.s.db.close()
        self.s=Store(self.path)
        screen=flow.snapshot(self.s,22)
        self.assertEqual(before['version'],screen['version'])
        self.assertEqual(screen['release_card']['label'],'Задача не добавлена')
        self.assertIn('ALE-101',screen['release_card']['progress'])
        self.assertIn('Время проверки истекло',screen['text'])
        self.assertEqual([a['command'] for a in screen['actions']],['include:ALE-101','list'])
        self.assertFalse(bundle.reserved(self.s))
        with self.assertRaises(flow.Invalid):self.send('include:ALE-102')
        waiting=self.send('include:ALE-101')
        op=bundle.read(self.s,'bundle_op')
        self.assertEqual(waiting['release_card']['pending'],'include')
        self.assertFalse(waiting['text'])
        self.assertEqual(waiting['view'],['release','current'])
        flow.mutate(self.s,22,self.payload,release_reader=None)
        self.assertEqual(bundle.read(self.s,'bundle_op'),op)
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101')
        bundle.finish(self.s,op,self.base,'https://example.invalid')
        result=flow.snapshot(self.s,22)
        self.assertEqual([i['number'] for i in result['release_card']['items']],['ALE-101'])
        self.assertNotIn('include:ALE-101',[a['command'] for a in result['actions']])
        self.assertFalse(result['release_card']['reviewed'])
        self.assertFalse(self.s.meta('bundle_release_lock'))

    def test_task_detail_retry_opens_same_release_without_launch(self):
        self.fail_inclusion()
        self.send('list')
        card=self.send('task:ALE-101')
        self.assertIn('include:ALE-101',[a['command'] for a in card['actions']])
        result=self.send('include:ALE-101')
        self.assertEqual(result['view'],['release','current'])
        self.assertEqual(bundle.read(self.s,'bundle_op')['number'],'ALE-101')
        self.assertFalse(self.s.meta('bundle_release_lock'))

    def test_no_retry_for_failed_archive_or_changed_access(self):
        screen=self.fail_inclusion()
        self.s.set_meta('mini-action:22:ALE-101','')
        with self.assertRaises(flow.Invalid):
            flow.mutate(self.s,22,dict(id=str(uuid.uuid4()),version=screen['version'],command='include:ALE-101'),
                        release_reader=None)
        self.s.set_meta('mini-action:22:ALE-101','accept')
        self.send('list')
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        with patch.object(bundle,'run',side_effect=DeliveryBlocked('bundle_dependency')):
            bundle.tick(self.worker)
        self.send('home')
        self.send('bundle')
        card=self.send('release:current')
        self.assertNotIn('include:ALE-101',[a['command'] for a in card['actions']])
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101')

    def test_failed_include_cannot_bypass_owner_consent(self):
        self.fail_inclusion()
        self.s.db.execute("UPDATE preview_queue SET user_id=11,body=json_set(body,'$.actual_tier','T4') WHERE identifier='ALE-101'")
        self.s.set_meta('mini-action:11:ALE-101','accept')
        card=flow.snapshot(self.s,22)
        self.assertNotIn('include:ALE-101',[a['command'] for a in card['actions']])
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101')
        self.assertFalse(bundle.reserved(self.s))

    def probe_fixture(self):
        self.worker.config['linear_states']={'review':'review'}
        self.worker.issue=Mock(return_value={'state':{'id':'review'}})
        self.send('list')
        self.send('include:ALE-101')
        self.clock=Mock(return_value=1000)
        def mocked(target,**kw):
            p=patch(target,**kw)
            self.addCleanup(p.stop)
            return p.start()
        mocked('scripts.sergey_bundle.time.time',new=self.clock)
        self.baseline=mocked('scripts.sergey_bundle.baseline')
        self.replay=mocked('scripts.sergey_bundle.replay',return_value=('tree',[]))
        mocked('scripts.sergey_bundle.git',return_value=b'tree')
        self.adapter=mocked('scripts.sergey_bundle.adapter',side_effect=AssertionError('unexpected deploy'))
        mocked('scripts.sergey_recheck.private_json',return_value={})
        self.status=mocked('scripts.sergey_recheck.PreviewAdapter.status',return_value={
            'latestDeployment':dict(id='depALE-102',status='SUCCESS')})
        self.identity=mocked('scripts.sergey_recheck.PreviewAdapter.http',return_value=(200,json.dumps({
            'source_head':'ALE-102','delivery_issue':'ALE-102','contract_revision':1}).encode()))

    def test_include_recovers_railway_timeout_after_restart(self):
        self.probe_fixture()
        original=bundle.read(self.s,'bundle_op')
        self.status.side_effect=[subprocess.TimeoutExpired(['railway','status','--json'],12),self.status.return_value]
        bundle.tick(self.worker)
        self.assertEqual(bundle.read(self.s,'bundle_op'),original)
        self.assertFalse(self.s.meta('bundle_hold'))
        self.assertFalse(self.s.meta('bundle_error'))
        self.s.db.close()
        self.s=self.worker.intake=Store(self.path)
        bundle.tick(self.worker)
        self.assertEqual(self.status.call_count,1)
        self.clock.return_value+=2
        bundle.tick(self.worker)
        self.assertEqual(self.baseline.call_count,2)
        self.assertEqual(self.status.call_count,2)
        self.assertEqual(self.identity.call_count,1)
        self.assertEqual(self.replay.call_count,1)
        self.assertFalse(self.s.meta('bundle_probe_retry'))
        self.assertFalse(self.s.meta('bundle_op'))
        self.assertFalse(self.s.meta('bundle_release_lock'))
        hold=bundle.read(self.s,'bundle_hold')
        self.assertEqual(hold['decisions']['ALE-101']['operation'],original['id'])
        self.assertNotIn('reviewed',hold)
        self.adapter.assert_not_called()

    def test_changed_deployment_after_timeout_is_not_retried(self):
        self.probe_fixture()
        self.status.side_effect=[subprocess.TimeoutExpired(['railway','status'],12),
                                 {'latestDeployment':dict(id='foreign',status='SUCCESS')}]
        bundle.tick(self.worker)
        self.clock.return_value+=2
        bundle.tick(self.worker)
        self.assertIn('Стенд изменился',self.s.meta('bundle_error'))
        self.identity.assert_not_called()
        self.replay.assert_not_called()
        self.assertFalse(self.s.meta('bundle_hold'))
        self.assertFalse(self.s.meta('bundle_op'))
        self.assertFalse(self.s.meta('bundle_probe_retry'))

    def test_outage_retains_prior_inclusion_and_explains_retry(self):
        self.probe_fixture()
        bundle.tick(self.worker)
        hold=bundle.read(self.s,'bundle_hold')
        bundle.request(self.s,22,'include','ALE-102')
        self.identity.return_value=(503,b'not json')
        for delay in (0,2,6):
            self.clock.return_value+=delay
            bundle.tick(self.worker)
        self.assertEqual(self.identity.call_count,4)
        self.assertEqual(bundle.read(self.s,'bundle_hold'),hold)
        self.assertFalse(bundle.reserved(self.s))
        self.assertFalse(self.s.meta('bundle_probe_retry'))
        self.assertEqual(self.s.meta('bundle_error_number'),'ALE-102')
        self.assertIn('Railway',self.s.meta('bundle_error'))
        self.assertIn('Принять в релиз',self.s.meta('bundle_error'))
        self.assertIn('три попытки',bundle.inspect(self.s,22)['text'])
        self.assertNotIn('not json',self.s.meta('bundle_error'))

    def test_review_retries_only_read_checks_and_reuses_codex_decision(self):
        from scripts.sergey_steward import Steward
        self.probe_fixture()
        bundle.tick(self.worker)
        bundle.request(self.s,22,'include','ALE-102')
        bundle.tick(self.worker)
        op=bundle.request(self.s,22,'review_bundle')
        self.worker.steward=Steward(self.s,Mock())
        ok=self.identity.return_value
        self.identity.side_effect=[ok,TimeoutError(),ok,ok]
        decision=dict(action='check_composition',reason='ready',notes=[],checks=[])
        with patch('scripts.sergey_steward.turn',return_value=(decision,1)) as model:
            bundle.tick(self.worker)
            self.assertNotIn('reviewed',bundle.read(self.s,'bundle_hold'))
            self.clock.return_value+=2
            bundle.tick(self.worker)
            self.assertEqual(model.call_count,1)
        hold=bundle.read(self.s,'bundle_hold')
        self.assertEqual(hold['operation'],op['id'])
        self.assertEqual(hold['reviewed']['stamp'],hold['stamp'])
        self.assertFalse(self.s.meta('bundle_release_lock'))
        self.adapter.assert_not_called()

    def test_railway_auth_and_unrelated_timeouts_stop_immediately(self):
        self.probe_fixture()
        self.identity.return_value=(401,b'')
        bundle.tick(self.worker)
        self.assertIn('авторизацию',self.s.meta('bundle_error'))
        self.assertFalse(self.s.meta('bundle_op'))
        bundle.request(self.s,22,'include','ALE-101')
        self.baseline.side_effect=subprocess.TimeoutExpired(['git','ls-remote'],90)
        bundle.tick(self.worker)
        self.assertFalse(self.s.meta('bundle_probe_retry'))
        self.assertFalse(self.s.meta('bundle_op'))
        self.assertEqual(self.status.call_count,1)
        self.assertFalse(self.s.meta('bundle_hold'))

    def test_other_role_queue_and_outdated_confirmation(self):
        self.assertFalse(self.send('bundle',11)['releases'])
        self.send('home',11)
        self.send('list',11)
        with self.assertRaises(flow.Invalid):self.send('archive:ALE-102',11)
        self.send('list')
        self.send('show_bugs')
        self.send('archive:ALE-102')
        self.s.db.execute("UPDATE preview_queue SET active=1 WHERE draft_id='ALE-101'")
        with self.assertRaises(flow.Invalid):self.send('archive_confirm')
        self.s.db.execute("UPDATE preview_queue SET active=0")
        self.s.set_meta('mini-action:22:ALE-102','')
        with self.assertRaises(flow.Invalid):self.send('archive_confirm')
        self.assertFalse(bundle.reserved(self.s))

    def test_failed_checks_preserve_pool_and_uncertain_deploy_reconciles(self):
        self.send('list')
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        with patch.object(bundle,'run',side_effect=DeliveryBlocked('bundle_dependency')):
            bundle.tick(self.worker)
        self.assertIn('зависят',self.s.meta('bundle_error'))
        self.assertIn('зависят',flow.snapshot(self.s,22)['tasks'][0]['decision_error'])
        self.assertEqual(bundle.read(self.s,'owner_preview_base'),self.base)
        self.assertFalse(self.s.meta('archive:ALE-101'))
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        self.worker.state.operation.return_value={'status':'started'}
        with patch.object(bundle,'run',side_effect=TimeoutError):
            bundle.tick(self.worker)
        op=bundle.read(self.s,'bundle_op')
        self.assertTrue(op.get('blocked'))
        self.send('reconcile')
        self.assertEqual(bundle.read(self.s,'bundle_op')['id'],op['id'])
        self.assertFalse(self.s.meta('archive:ALE-101'))

    def test_history_is_read_only_and_grouped_by_version(self):
        older=[dict(id='a',published='2.0.9',number='ALE-99',title='A'),dict(id='b',published='2.0.10',number='ALE-100',title='B')]
        with patch.object(flow,'task_info',return_value=older):
            state=self.send('bundle')
            self.assertEqual([i['key'] for i in state['releases']],['current','2.0.10','2.0.9'])
            history=self.send('release:2.0.9')
            self.assertEqual(history['release_card']['title'],'Релиз 2.0.9')
            self.assertNotIn('preview',history)
            self.assertEqual(history['release_card']['items'],[dict(number='ALE-99',title='A')])
            self.assertFalse(history['actions'])
            with self.assertRaises(flow.Invalid):self.send('review_bundle')
            self.assertEqual(self.send('back')['view'],['bundle'])

    def test_planned_number_follows_pinned_base_without_modifying_it(self):
        base=dict(self.base,composition=['3.12.99','ALE-101','ALE-102'])
        bundle.write(self.s,'owner_preview_base',base)
        self.assertEqual(self.send('bundle')['releases'][0]['title'],'Релиз 3.12.100')
        card=self.send('release:current')
        self.assertEqual(card['release_card']['title'],'Релиз 3.12.100')
        self.assertEqual(card['release_card']['base'],'3.12.99')
        self.assertFalse(card['preview'])
        self.assertEqual(bundle.read(self.s,'owner_preview_base'),base)

    def test_mixed_stand_decisions_require_owner_without_exposing_drafts(self):
        self.s.db.execute("UPDATE preview_queue SET user_id=11 WHERE identifier='ALE-102'")
        self.s.db.execute("UPDATE drafts SET user_id=11 WHERE id='ALE-102'")
        self.s.set_meta('mini-action:11:ALE-102','accept')
        view=self.send('list',11)
        self.assertNotIn('ALE-101',json.dumps(view))
        with self.assertRaises(flow.Invalid):self.send('include:ALE-102',11)
        self.send('list')
        state=self.send('show_delegated')
        self.assertEqual(state['tasks'][0]['number'],'ALE-102')
        self.assertNotIn('id',state['tasks'][0])
        with self.assertRaises(flow.Invalid):self.send('task:ALE-102')
        self.assertTrue(self.send('include:ALE-102')['tasks'][0]['waiting'])

    def test_codex_main_change(self):
        with patch('scripts.sergey_miniapp.published_version',return_value='2.0.40'),patch.object(
                bundle,'git',return_value=b'prod refs/tags/v2.0.40\nnew refs/heads/main\n'):
            with self.assertRaisesRegex(DeliveryBlocked,'production_changed'):bundle.baseline(self.base)
