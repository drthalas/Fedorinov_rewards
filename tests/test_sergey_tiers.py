"""Owner category decisions on temporary state and a synthetic Linear server."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid

from scripts import sergey_mini_flow as flow, sergey_bundle as bundle, sergey_tiers as tiers
from scripts.sergey_delivery import contract_hash, DeliveryBlocked
from scripts.sergey_intake import Store, complete_linear, LABEL_IDS, ApiError
from scripts.sergey_preview_executor import proposed_files, check_plan
from scripts.sergey_policy import risk


class CategoryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-tier.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        for k,v in dict(owner_preview_owner='22',identity='[1,11,22]',owner_preview_only='1',sergey_admission='open',
                        owner_preview_mode='demo',mini_railway_only='1').items():
            self.s.set_meta(k,v)
        self.worker=SimpleNamespace(intake=self.s,linear=self,adapters={})
        self.writes=0
        self.lost=False

    def send(self,cmd,user=22,**extra):
        state=flow.snapshot(self.s,user)
        self.action=dict(command=cmd,id=str(uuid.uuid4()),version=state['version'],release_version='2.0.43',**extra)
        return flow.mutate(self.s,user,self.action,release_reader=lambda:'2.0.43')

    def make_issue(self,user=11,accepted=False):
        self.send('new',user)
        self.send('input',user,kind='text',text='Материал из закрытого черновика')
        st=flow.load(self.s,user)
        d=flow.draft(st)
        d.update(tier='T1',phase='ready',analysis=dict(title='Изменить подпись',screen='О программе',
                 actual='Режим',expected='Режим работы',scope=['Изменить подпись'],frozen=['Остальное'],
                 acceptance=['Перезагрузить'],image_observations=[]))
        flow.save(self.s,user,st)
        self.send('confirm',user)
        self.key=d['id']
        item=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear'").fetchone()
        payload=json.loads(item['payload'])
        result=dict(id=payload['id'],identifier='ALE-900',url='https://linear.app/drthalas/issue/ALE-900/example')
        complete_linear(self.s,item,result)
        self.s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(result),item['key']))
        self.remote=dict(result,title=payload['title'],description=payload['description'],team=dict(id=flow.TEAM_ID),
            parent=dict(id=flow.PARENT_ID),creator=dict(id=flow.OWNER_LINEAR_ID),project=dict(id=flow.PROJECT_ID),
            state=dict(id='review' if accepted else 'queue',type='started' if accepted else 'unstarted',name='Open'),
            labels=dict(nodes=[dict(id=LABEL_IDS['origin'],name='Telegram ALE-528'),dict(id=LABEL_IDS['T1'],name='T1')]))
        if accepted:
            r=flow.row(self.s,self.key)
            body=json.loads(r['body'])
            body.update(accepted_at=42,railway_only_acceptance=True,verified_revision=1,source_head='code',
                        deployed_head='code',deployment_id='dep',review_token='tok',actual_tier='T1',
                        validated=dict(hash=r['contract_hash'],revision=r['contract_revision'],issue='ALE-900'),
                        acceptance_request=dict(head='code',deployment_id='dep',preview_revision=1,update_id='acceptance'))
            self.s.set_meta('mini-action:'+str(user)+':acceptance','accept')
            self.s.db.execute("UPDATE preview_queue SET stage='accepted',body=?",(json.dumps(body),))
            self.base=dict(production_head='prod',head='code',current_head='code',current_deployment='dep',
                           composition=['2.0.43','ALE-900'])
            bundle.write(self.s,'owner_preview_base',self.base)
        self.send('home',user)

    def call(self,q,v):
        self.assertEqual(v['id'],self.remote['id'])
        if q==tiers.QUERY:return {'issue':self.remote}
        self.assertEqual(q,tiers.MUTATION)
        self.writes+=1
        self.remote['description']=v['d']
        labels=self.remote['labels']['nodes']
        labels[:]=[i for i in labels if i['id']!=v['remove']]
        labels.append(dict(id=v['add'],name=next(t for t in tiers.policy.TIERS if LABEL_IDS[t]==v['add'])))
        if self.lost:raise ApiError('unknown result')
        return dict(issueUpdate=dict(success=True))

    def test_owner_reads_submitted_task_without_private_data_or_acceptance(self):
        self.make_issue()
        r=flow.row(self.s,self.key)
        body=json.loads(r['body'])
        body.update(review_token='PRIVATE-ACCEPT',deployed_head='abc',source_head='abc',
                    verified_revision=1,deployment_id='dep',preview_path='/legacy?tab=about',
                    preview_url='https://kavaleris-rewards.up.railway.app/legacy?tab=about')
        self.s.db.execute("UPDATE preview_queue SET stage='review',active=1,body=?",(json.dumps(body),))
        bundle.write(self.s,'owner_preview_base',dict(current_head='abc',current_deployment='dep'))
        self.send('list')
        view=self.send('show_delegated')
        self.assertIn('inspect:ALE-900',[a['command'] for a in view['actions']])
        card=self.send('inspect:ALE-900')
        self.assertEqual(card['view'],['sergey_task','ALE-900'])
        task=card['task']
        self.assertEqual(task['label'],'Готово к проверке')
        self.assertEqual(dict(task['fields'])['Ожидается'],'Режим работы')
        self.assertEqual(task['preview'],body['preview_url'])
        self.assertEqual([x['command'] for x in card['actions']],['stand'])
        for val in (self.key,'PRIVATE-ACCEPT','Происхождение','закрытого черновика','Диалог'):
            self.assertNotIn(val,json.dumps(card,ensure_ascii=False))
        for cmd in ('changes','accept','archive:ALE-900','include:ALE-900','tier:ALE-900','task:ALE-900'):
            with self.assertRaises(flow.Invalid):self.send(cmd)
        self.assertEqual(flow.row(self.s,self.key)['stage'],'review')
        bundle.write(self.s,'owner_preview_base',dict(current_head='other',current_deployment='new'))
        self.assertIsNone(flow.snapshot(self.s,22)['task']['preview'])
        self.s.db.close()
        self.s=self.worker.intake=Store(self.path)
        self.assertEqual(flow.snapshot(self.s,22)['view'],card['view'])
        self.assertEqual(self.send('back')['list_kind'],'delegated')
        with self.assertRaises(flow.Invalid):self.send('inspect:ALE-900',11)

    def test_owner_reads_stopped_task_and_loses_access_if_removed(self):
        self.make_issue()
        self.s.db.execute("""UPDATE preview_queue SET stage='needs_owner',
            body=json_set(body,'$.blocker','actual_diff_requires_owner_decision')""")
        self.send('list')
        self.send('show_delegated')
        result=self.send('inspect:ALE-900')
        self.assertEqual(result['task']['stage'],'needs_owner')
        self.assertIn('Проверка изменений',result['task']['reason'])
        self.assertFalse(result['actions'])
        self.s.set_meta('archive:'+self.key,'hidden')
        changed=flow.snapshot(self.s,22)
        self.assertIsNone(changed['task'])
        self.assertIn('списке',changed['text'])
        self.assertFalse(changed['actions'])

    def test_inspection_does_not_replace_personal_cards_or_category_actions(self):
        self.make_issue(accepted=True)
        self.send('list')
        with self.assertRaises(flow.Invalid):self.send('inspect:ALE-900')
        self.send('show_delegated')
        task=self.send('inspect:ALE-900')['task']
        self.assertEqual(task['stage'],'accepted')
        self.assertNotIn('token',task)
        self.send('back')
        self.assertEqual(self.send('tier:ALE-900')['tier_item']['tier'],'T1')
        self.send('list',11)
        personal=self.send('task:ALE-900',11)
        self.assertEqual(personal['view'],['card',self.key])
        self.assertIn('changes',[x['command'] for x in personal['actions']])

    def test_owner_can_edit_sergey_without_private_materials_and_reconcile(self):
        self.make_issue()
        view=self.send('list',11)
        self.assertNotIn('tier:ALE-900',[i['command'] for i in view['actions']])
        for cmd in ('tier:ALE-900','set_tier:T4','show_delegated'):
            with self.assertRaises(flow.Invalid):self.send(cmd,11)
        self.send('list')
        view=self.send('show_delegated')
        self.assertNotIn('закрытого черновика',json.dumps(view,ensure_ascii=False))
        self.assertNotIn('id',view['tasks'][0])
        self.assertEqual(self.send('tier:ALE-900')['tier_item']['tier'],'T1')
        self.send('set_tier:T4')
        first=self.action
        self.lost=True
        self.assertTrue(tiers.tick(self.worker))
        self.assertTrue(bundle.reserved(self.s))
        self.s.db.close()
        self.s=self.worker.intake=Store(self.path)
        op=bundle.read(self.s,tiers.OP)
        op['retry_at']=0
        bundle.write(self.s,tiers.OP,op)
        tiers.tick(self.worker)
        self.assertFalse(bundle.reserved(self.s))
        self.assertEqual(self.writes,1)
        flow.mutate(self.s,22,first,release_reader=None)
        self.assertFalse(tiers.tick(self.worker))
        self.assertEqual(flow.snapshot(self.s,11)['tasks'][0]['tier'],'T4')
        self.assertIn('Сергей',self.remote['description'])
        self.lost=False
        for tier in ('T3','T2','T1'):
            self.send('tier:ALE-900')
            self.send('set_tier:'+tier)
            tiers.tick(self.worker)
            self.assertEqual(self.remote['labels']['nodes'][-1]['name'],tier)
            self.assertEqual(flow.snapshot(self.s,22)['tasks'][0]['category'],tier)
        self.assertEqual(self.writes,4)
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='linear'").fetchone()[0],1)

    def test_accepted_task_invalidates_inclusion_and_preserves_acceptance(self):
        self.make_issue(22,True)
        item=bundle.parts(self.s,self.base)[0]
        bundle.write(self.s,'bundle_hold',dict(operation='one',stamp=bundle.fingerprint([self.base,[item]]),
                     decisions={'ALE-900':True},reviewed={'user':22},preview='example'))
        self.send('list')
        self.send('tier:ALE-900')
        self.send('set_tier:T3')
        tiers.tick(self.worker)
        hold=bundle.read(self.s,'bundle_hold')
        self.assertNotIn('reviewed',hold)
        self.assertFalse(hold['decisions'])
        updated=bundle.parts(self.s,self.base)[0]
        self.assertEqual(updated['tier'],'T3')
        self.assertEqual(updated['receipt'],item['receipt'])
        self.assertEqual(hold['stamp'],bundle.fingerprint([self.base,[updated]]))
        self.assertEqual(updated['current'],contract_hash(self.remote['description']))
        self.assertEqual(self.writes,1)
        self.s.set_meta('bundle_release_lock','2.0.44')
        with self.assertRaises(flow.Invalid):self.send('tier:ALE-900')

    def test_lowering_estimate_preserves_real_release_floor_and_consent(self):
        self.make_issue(11,True)
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T3')")
        original=bundle.parts(self.s,self.base)[0]
        bundle.write(self.s,'inclusion:'+bundle.fingerprint(original),dict(status='approved',actor=22))
        self.send('list')
        self.send('show_delegated')
        for tier in ('T4','T1'):
            self.send('tier:ALE-900')
            self.send('set_tier:'+tier)
            tiers.tick(self.worker)
        updated=bundle.parts(self.s,self.base)[0]
        self.assertEqual(updated['tier'],'T3')
        self.assertEqual(bundle.approval(self.s,updated),'missing')
        self.assertFalse(bundle.can_include(self.s,updated))
        self.assertEqual(self.remote['labels']['nodes'][-1]['name'],'T1')
        self.assertEqual(self.writes,2)

    def test_stale_button_cancelled_and_protected_diff(self):
        self.make_issue(22,True)
        self.send('list')
        self.send('tier:ALE-900')
        self.s.db.execute("UPDATE preview_queue SET revision=2")
        with self.assertRaises(flow.Invalid):self.send('set_tier:T4')
        self.send('back')
        self.s.db.execute("UPDATE preview_queue SET revision=1")
        self.send('tier:ALE-900')
        self.send('set_tier:T2')
        self.remote['state']['type']='canceled'
        tiers.tick(self.worker)
        self.assertEqual(self.writes,0)
        self.assertFalse(bundle.reserved(self.s))
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.actual_tier','T4')")
        self.assertEqual(bundle.parts(self.s,self.base)[0]['tier'],'T4')
        self.s.set_meta('released:'+self.key,'2.0.44')
        with self.assertRaises(flow.Invalid):self.send('tier:ALE-900')


class RiskTests(unittest.TestCase):
    def test_presentation_vs_behavior(self):
        for text,tier in [
            ('Изменить текст кнопки «Удалить запись»','T1'),
            ('Удалить указанную фразу из раздела «Исправление данных».','T1'),
            ('Переместить кнопку без внесения изменений в логику работы базы данных','T2'),
            ('Заменить картинку на кнопке','T2'),('Удалить иконку с кнопки','T2'),
            ('Добавить кнопку для открытия существующей справки','T2'),
            ('Изменить поведение кнопки','T3'),('Изменить логику кнопки без изменения базы данных','T3'),
            ('Переделать весь раздел','T3'),('При нажатии на кнопку теперь пересчитывать итог','T3'),
            ('Изменить алгоритм поиска','T3'),('Поменять механику перехода','T3'),
            ('Удалить старые фотографии','T4'),('Изменить схему БД','T4'),
            ('Кнопка теперь записывает данные в БД','T4'),('Изменить правила авторизации','T4'),
            ('Убрать иконку. Удалить записи','T4')]:
            with self.subTest(text=text):self.assertEqual(risk(text,'локальный интерфейс')[0],tier)

    def test_actual_changes(self):
        path='backend/app/templates/view.html'
        for old,new,tier in [('<dt>Режим</dt>','<dt>Новый</dt>','T1'),
                             ('<p>Пояснение.</p>','','T1'),
                             ('<p id="status">Текст</p>','','T2'),
                             ('<button>Пуск</button>','','T2'),
                             ('<button onclick="open()">','<button onclick="calculate()">','T3')]:
            with self.subTest(old=old):
                src='<section>'+old+'</section>'
                result,_,actual=proposed_files(Path('.'),[dict(path=path,old=old,new=new)],{path:src})
                self.assertEqual(actual,tier)
                if tier=='T1':check_plan(dict(browser_path='/page',expect_text='test'),result,{path:src},'T1')
                else:
                    with self.assertRaises(DeliveryBlocked):check_plan({},result,{path:src},'T1')
