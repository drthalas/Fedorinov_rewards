"""Planning on a busy Railway stand. Only synthetic task data and TEMP SQLite."""
import json
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from scripts import sergey_bundle as b, sergey_mini_flow as flow, sergey_release as releases
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from tests.test_sergey_bundle import fixture


def scenario(s):
    base=fixture(s)
    for n in ('ALE-101','ALE-102'):
        s.db.execute("UPDATE preview_queue SET user_id=11,body=json_set(body,'$.confirmation_update','okay','$.actual_tier','T2') WHERE identifier=?",(n,))
        d=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=?',(n,)).fetchone()[0])
        d.update(user_id=11,kind='task')
        s.save(d)
        s.set_meta('mini-action:11:'+n,'accept')
        s.enqueue('linear:'+n,'linear',dict(mini=True,draft_id=n,id=n))
        s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(dict(id=n,identifier=n)),'linear:'+n))
    base.update(head='ALE-101',composition=['2.0.40','ALE-101'])
    b.write(s,'owner_preview_base',base)
    s.db.execute("""UPDATE preview_queue SET stage='review',active=1,
        body=json_remove(body,'$.acceptance_request','$.accepted_at','$.railway_only_acceptance')
        WHERE identifier='ALE-102'""")
    return base


class SelectionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-choices.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        self.base=scenario(self.s)

    def send(self,user,cmd):
        state=flow.snapshot(self.s,user)
        self.payload=dict(id=str(uuid.uuid4()),version=state['version'],command=cmd)
        return flow.mutate(self.s,user,self.payload,release_reader=None)

    def actions(self,state):
        return {x['command'] for x in state['actions']}

    def test_owner_selects_while_sergey_reviews_restart_and_stale_click(self):
        self.send(22,'list')
        view=self.send(22,'show_delegated')
        self.assertIn('include:ALE-101',self.actions(view))
        self.assertNotIn('include:ALE-102',self.actions(view))
        self.assertNotIn('archive:ALE-101',self.actions(view))
        old=self.send(11,'list')
        self.assertIn('include:ALE-101',self.actions(old))
        before=[tuple(r) for r in self.s.db.execute('select * from preview_queue')]
        self.send(22,'include:ALE-101')
        saved=b.read(self.s,'bundle_choices')
        self.assertEqual(saved['ALE-101']['user'],22)
        self.s.db.close()
        self.s=Store(self.path)
        flow.mutate(self.s,22,self.payload,release_reader=None)
        with self.assertRaises(flow.Invalid):
            flow.mutate(self.s,11,dict(id=str(uuid.uuid4()),version=old['version'],command='include:ALE-101'),release_reader=None)
        self.assertEqual(b.read(self.s,'bundle_choices'),saved)
        self.assertEqual([tuple(r) for r in self.s.db.execute('select * from preview_queue')],before)
        self.assertEqual(b.read(self.s,'owner_preview_base'),self.base)
        self.assertFalse(b.reserved(self.s))
        for user in (11,22):
            self.send(user,'home')
            self.send(user,'bundle')
            view=self.send(user,'release:current')
            self.assertEqual([i['number'] for i in view['release_card']['items']],['ALE-101'])
            self.assertFalse(view['can_launch'])
            self.assertFalse({'review_bundle','launch','include:ALE-101'} & self.actions(view))
            with self.assertRaises(DeliveryBlocked):releases.proposal(self.s,user)
            for verb,n in [('review_bundle',None),('archive','ALE-101'),('include','ALE-102')]:
                with self.assertRaises(DeliveryBlocked):b.request(self.s,user,verb,n)

    def test_sergey_selects_in_release_and_later_full_review_revalidates(self):
        self.send(11,'bundle')
        card=self.send(11,'release:current')
        self.assertEqual(card['release_card']['available'][0]['number'],'ALE-101')
        self.send(11,'include:ALE-101')
        self.assertEqual(b.read(self.s,'bundle_choices')['ALE-101']['user'],11)
        # Second task is accepted independently. It cannot inherit the first decision.
        s=self.s
        s.db.execute("""UPDATE preview_queue SET stage='accepted',active=0,
            body=json_set(body,'$.accepted_at',20,'$.railway_only_acceptance',1,
            '$.acceptance_request',json_object('head','ALE-102','deployment_id','depALE-102',
            'preview_revision',1,'update_id','ALE-102')) WHERE identifier='ALE-102'""")
        base=dict(self.base,head='ALE-102',composition=['2.0.40','ALE-101','ALE-102'])
        b.write(s,'owner_preview_base',base)
        self.assertEqual([i['included'] for i in b.inspect(s,22)['items']],[True,False])
        with self.assertRaises(DeliveryBlocked):b.request(s,22,'review_bundle')
        op=b.request(s,22,'include','ALE-102')
        b.finish(s,op,base,'https://example.invalid')
        op=b.request(s,22,'review_bundle')
        self.assertEqual(set(op['selection']),{'ALE-101','ALE-102'})
        self.assertFalse(b.read(s,'bundle_hold').get('reviewed'))
        with patch.object(b,'validate',side_effect=DeliveryBlocked('bundle_preview_changed')) as verify:
            with self.assertRaises(DeliveryBlocked):b.run(type('Worker',(),dict(intake=s,config={'origin':'https://example.invalid'})),op)
            verify.assert_called_once()
        self.assertFalse(b.read(s,'bundle_hold').get('reviewed'))
        b.finish(s,op,base,'https://example.invalid')
        self.assertEqual(b.read(s,'bundle_hold')['decisions']['ALE-101']['user'],11)

    def test_only_exact_acceptance_counts_and_new_tier_needs_authorization(self):
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T3') WHERE identifier='ALE-101'")
        state=self.send(11,'list')
        self.assertIn('ask:ALE-101',self.actions(state))
        for user in (11,22):
            with self.assertRaises(DeliveryBlocked):b.request(self.s,user,'include','ALE-101')
        self.send(11,'ask:ALE-101')
        self.send(22,'manage')
        self.send(22,'consent:ALE-101')
        self.send(22,'allow:ALE-101')
        self.send(11,'include:ALE-101')
        self.assertTrue(b.inspect(self.s,22)['items'][0]['included'])
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.category_event','changed') WHERE identifier='ALE-101'")
        self.assertFalse(b.inspect(self.s,22)['items'][0]['included'])
        with self.assertRaises(DeliveryBlocked):b.request(self.s,11,'include','ALE-101')
        self.s.set_meta('mini-action:11:ALE-101','')
        self.assertFalse(b.inspect(self.s,22)['items'])

    def test_existing_hold_survives_another_task_and_selection(self):
        base=dict(self.base,current_head='ALE-101',current_deployment='depALE-101')
        items=b.parts(self.s,base)
        hold=dict(operation='first',stamp=b.fingerprint([base,items]),decisions={},editing='ALE-102',
                  previous_items=items,previous_base=base,preview='https://example.invalid')
        b.write(self.s,'bundle_hold',hold)
        b.request(self.s,11,'include','ALE-101')
        self.assertEqual(b.read(self.s,'bundle_hold'),hold)
        self.assertTrue(b.inspect(self.s,22)['items'][0]['included'])
        b.write(self.s,'owner_preview_base',base)
        self.s.db.execute("UPDATE preview_queue SET stage='cancelled',active=0 WHERE active=1")
        b.cancel_extension(self.s,flow.row(self.s,'ALE-102'))
        self.assertIn('review_bundle',dict(b.inspect(self.s,22)['commands']).values())
        self.assertFalse(b.reserved(self.s))

    def test_partial_mixed_view_does_not_expose_or_control_foreign_items(self):
        s=self.s
        s.db.execute("UPDATE preview_queue SET user_id=22,stage='accepted',active=0 WHERE identifier='ALE-102'")
        s.db.execute("UPDATE drafts SET user_id=22 WHERE id='ALE-102'")
        s.db.execute("""UPDATE preview_queue SET body=json_set(body,'$.accepted_at',20,'$.railway_only_acceptance',1,
            '$.acceptance_request',json_object('head','ALE-102','deployment_id','depALE-102',
            'preview_revision',1,'update_id','ALE-102')) WHERE identifier='ALE-102'""")
        b.write(s,'owner_preview_base',dict(self.base,head='ALE-102',composition=['2.0.40','ALE-101','ALE-102']))
        self.send(11,'bundle')
        view=self.send(11,'release:current')
        self.assertNotIn('ALE-102',json.dumps(view))
        for kind,n in [('include','ALE-102'),('archive','ALE-101'),('review_bundle',None)]:
            with self.assertRaises(DeliveryBlocked):b.request(s,11,kind,n)
        self.send(11,'include:ALE-101')
        self.assertEqual([i['included'] for i in b.inspect(s,22)['items']],[True,False])
        self.assertFalse(b.reserved(s))

    def test_cancel_before_deploy_preserves_selection_and_allows_only_checked_review(self):
        self.s.db.execute("UPDATE preview_queue SET stage='planning' WHERE active=1")
        base=dict(self.base,current_head='ALE-101',current_deployment='depALE-101')
        b.write(self.s,'owner_preview_base',base)
        b.request(self.s,11,'include','ALE-101')
        self.s.db.execute("UPDATE preview_queue SET stage='cancelled',active=0 WHERE active=1")
        self.assertIn('review_bundle',dict(b.inspect(self.s,22)['commands']).values())
        op=b.request(self.s,22,'review_bundle')
        self.assertFalse(b.read(self.s,'bundle_hold'))
        b.write(self.s,'bundle_choices',{})
        with self.assertRaises(DeliveryBlocked):b.guard(self.s,op)
