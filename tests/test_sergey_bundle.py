import json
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
        self.assertTrue(bundle.reserved(self.s))
        self.assertEqual(flow.row(self.s,'ALE-102')['stage'],'accepted')
        self.assertEqual([x['number'] for x in bundle.parts(self.s,base)],['ALE-101'])
        with self.assertRaises(DeliveryBlocked):bundle.finish(self.s,op,base,'')
        self.send('home')
        self.assertEqual(self.send('list')['counts'],dict(task=1,bug=0,archive=1))
        self.assertEqual(self.send('show_archive')['tasks'][0]['stage'],'archived')
        self.assertFalse(self.send('task:ALE-102')['actions'])
        with self.assertRaises(flow.Invalid):self.send('archive:ALE-102')

    def test_first_decision_reserves_whole_preview_without_manual_freeze(self):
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
        self.assertIsNone(PreviewWorker.claim(self.worker))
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
        self.send('unfreeze')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'')
        self.assertFalse(bundle.reserved(self.s))

    def test_decisions_are_per_item_and_cannot_release_a_subset(self):
        state=self.send('bundle')
        self.assertEqual(state['releases'][0]['label'],'Черновик')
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
        self.assertFalse(bundle.inspect(self.s,22)['items'][0]['included'])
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
