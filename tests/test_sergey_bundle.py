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
        self.assertEqual(state['bundle']['commands'],[])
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
        self.send('include:ALE-102')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'https://example.invalid')
        self.send('review_bundle')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'https://example.invalid')
        self.assertEqual(bundle.read(self.s,'bundle_hold')['reviewed']['user'],22)
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        self.send('unfreeze')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),self.base,'')
        self.assertFalse(bundle.reserved(self.s))

    def test_decisions_are_per_item_and_cannot_release_a_subset(self):
        state=self.send('bundle')
        self.assertEqual([i['included'] for i in state['bundle']['items']],[False,False])
        self.assertFalse(state['text'])
        with self.assertRaises(flow.Invalid):self.send('include:ALE-777')
        with self.assertRaises(flow.Invalid):self.send('include:ALE-101',11)
        self.send('include:ALE-102')
        payload=self.payload
        op=bundle.read(self.s,'bundle_op')
        self.assertEqual(op['number'],'ALE-102')
        self.assertEqual(op['items'],op['original'])
        bundle.finish(self.s,op,self.base,'https://example.invalid')
        self.s.db.close()
        self.s=Store(self.path)
        state=flow.mutate(self.s,22,payload,release_reader=None)
        self.assertEqual([i['included'] for i in state['bundle']['items']],[False,True])
        self.assertFalse(self.s.meta('bundle_op'))
        with self.assertRaises(flow.Invalid):self.send('include:ALE-102')
        with self.assertRaises(flow.Invalid):self.send('review_bundle')
        with self.assertRaises(DeliveryBlocked):bundle.request(self.s,22,'review_bundle')
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        base=dict(self.base,head='clean',current_head='clean',current_deployment='clean-dep',
                  composition=['2.0.40','ALE-102'],bundle_revision=2,bundle_head='clean')
        bundle.finish(self.s,bundle.read(self.s,'bundle_op'),base,'https://example.invalid')
        self.assertFalse(bundle.inspect(self.s,22)['items'][0]['included'])
        self.assertFalse(bundle.read(self.s,'bundle_hold').get('reviewed'))

    def test_include_checks_actual_build_without_deployment(self):
        self.send('bundle')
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
        self.assertFalse(self.send('bundle',11)['bundle']['items'])
        with self.assertRaises(flow.Invalid):self.send('archive:ALE-102',11)
        self.send('bundle')
        self.send('archive:ALE-102')
        self.s.db.execute("UPDATE preview_queue SET active=1 WHERE draft_id='ALE-101'")
        with self.assertRaises(flow.Invalid):self.send('archive_confirm')
        self.s.db.execute("UPDATE preview_queue SET active=0")
        self.s.set_meta('mini-action:22:ALE-102','')
        with self.assertRaises(flow.Invalid):self.send('archive_confirm')
        self.assertFalse(bundle.reserved(self.s))

    def test_failed_checks_preserve_pool_and_uncertain_deploy_reconciles(self):
        self.send('bundle')
        self.send('archive:ALE-101')
        self.send('archive_confirm')
        with patch.object(bundle,'run',side_effect=DeliveryBlocked('bundle_dependency')):
            bundle.tick(self.worker)
        self.assertIn('зависят',self.s.meta('bundle_error'))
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

    def test_codex_main_change(self):
        with patch('scripts.sergey_miniapp.published_version',return_value='2.0.40'),patch.object(
                bundle,'git',return_value=b'prod refs/tags/v2.0.40\nnew refs/heads/main\n'):
            with self.assertRaisesRegex(DeliveryBlocked,'production_changed'):bundle.baseline(self.base)
