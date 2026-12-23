import hashlib
import hmac
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from scripts import sergey_mini_flow as flow
from scripts.sergey_miniapp import authorize, Rejected
from scripts.sergey_intake import Store, classify, complete_linear, Intake
from scripts.sergey_delivery import DeliveryBlocked


class MiniTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-mini.sqlite3'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        for k,v in dict(owner_preview_owner='22',owner_preview_only='1',owner_preview_mode='demo',mini_railway_only='1').items():
            self.s.set_meta(k,v)

    def send(self,cmd,**extra):
        state=flow.snapshot(self.s,22)
        p=dict(command=cmd,id=str(uuid.uuid4()),version=state['version'],draft_key=state['draft_key'],release_version='2.0.40')
        p.update(extra)
        self.last=p
        return flow.mutate(self.s,22,p,release_reader=lambda:'2.0.40')

    def ready(self):
        self.send('new')
        self.send('input',kind='text',text='Изменить подпись')
        st=flow.load(self.s,22)
        d=flow.draft(st)
        d.update(tier='T1',phase='ready',analysis=dict(title='Изменить подпись',screen='О программе /legacy?tab=about',
                  actual='Режим',expected='Режим работы',scope=['Режим → Режим работы'],frozen=['Остальное'],
                  acceptance=['Перезагрузить'],image_observations=[]))
        flow.save(self.s,22,st)

    def test_auth(self):
        def signed(user,age):
            values=dict(user=json.dumps(dict(id=user)),auth_date=str(int(time.time())-age))
            key=hmac.digest(b'WebAppData',b'bot','sha256')
            check='\n'.join(k+'='+v for k,v in sorted(values.items()))
            return urlencode(dict(values,hash=hmac.digest(key,check.encode(),'sha256').hex()))
        authorize(signed(22,0),'bot',22)
        for data in [signed(23,0),signed(22,90000),signed(22,0)+'a']:
            with self.assertRaises(Rejected):authorize(data,'bot',22)
        with self.assertRaises(flow.Invalid):flow.snapshot(self.s,11)

    def test_save_back_discard_restart(self):
        n=self.send('new')
        self.send('scratch',input_key=n['input_key'],text='Материал')
        self.send('home')
        self.send('keep_draft')
        self.s.db.close()
        self.s=Store(self.path)
        l=self.send('list')
        self.assertEqual(self.send(l['actions'][0]['command'])['input'],'Материал')
        self.send('back')
        self.send('discard_draft')
        self.assertFalse(flow.load(self.s,22)['drafts'])

    def test_repeated_stale_confirm_and_release(self):
        self.ready()
        old=flow.snapshot(self.s,22)
        self.send('details')
        with self.assertRaises(flow.Invalid):self.send('confirm',version=old['version'])
        self.send('back')
        with self.assertRaises(flow.Invalid):self.send('confirm',release_version='2.0.39')
        self.send('confirm')
        flow.mutate(self.s,22,self.last,release_reader=lambda:'2.0.40')
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='linear'").fetchone()[0],1)
        for cmd in ['release','publish','candidate','windows','accept','confirm']:
            with self.assertRaises(flow.Invalid):self.send(cmd)
        Intake(self.s,11,22).process({'update_id':123,'callback_query':{'id':'q','from':{'id':22},'data':'prod:yes:old','message':{'chat':{'id':22,'type':'private'},'message_id':22}}})
        self.assertFalse(self.s.meta('production_approval'))

    def test_limit_is_visible_after_navigation_and_recovery_persists_receipt(self):
        from unittest.mock import patch
        from scripts.sergey_intake import Linear,dispatch_one,reconcile_linear,LABEL_IDS
        from scripts.sergey_preview import confirmed_mini
        self.ready()
        self.send('confirm')
        api=Linear('fake',LABEL_IDS)
        error={'errors':[{'message':'Validation','extensions':{'userPresentableMessage':
            'You have reached the issue limit for the Free plan. private text'}}]}
        with patch('scripts.sergey_intake.request_json',return_value=error) as request:
            self.assertTrue(dispatch_one(self.s,None,api))
            self.assertEqual(request.call_count,1)
        state=flow.snapshot(self.s,22)
        self.assertIn('лимит задач',state['creation_issue'])
        self.assertNotIn('private text',json.dumps(state,ensure_ascii=False))
        self.assertIsNone(state['input_key'])
        self.assertFalse(state['draft_options'])
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM outbox WHERE key LIKE 'linear-limit:%'").fetchone()[0],1)
        self.send('home')
        self.restart()
        listing=self.send('list')
        self.assertIn('лимит задач',listing['drafts'][0]['pending'])
        self.send(listing['actions'][0]['command'])
        with self.assertRaises(flow.Invalid):self.send('confirm')
        payload=json.loads(self.s.db.execute("SELECT payload FROM outbox WHERE kind='linear'").fetchone()[0])
        result=dict(id=payload['id'],identifier='ALE-900',url='https://linear.app/x/issue/ALE-900',
                    description=payload['description'])
        with patch.object(api,'find',side_effect=[None,result]),patch.object(api,'create') as create:
            self.assertEqual(reconcile_linear(self.s,api),0)
            self.assertEqual(reconcile_linear(self.s,api),1)
            self.assertEqual(reconcile_linear(self.s,api),0)
            create.assert_not_called()
        self.assertEqual(flow.snapshot(self.s,22)['view'][0],'created')
        self.assertTrue(confirmed_mini(self.s,flow.row(self.s,payload['draft_id'])))
        self.assertFalse(self.send('list')['drafts'])

    def test_unknown_create_stops_spinning_and_never_resends(self):
        self.ready()
        self.send('confirm')
        self.s.db.execute("UPDATE outbox SET status='uncertain',updated=?",(time.time()-50,))
        screen=flow.snapshot(self.s,22)
        self.assertIn('не подтверждено',screen['creation_issue'])
        self.assertEqual([x['command'] for x in screen['actions']],['list'])
        self.assertIn('pending',self.send('list')['drafts'][0])

    def test_limit_inference_is_advisory_throttled_and_reversible(self):
        from unittest.mock import patch
        from scripts.sergey_intake import Linear,LABEL_IDS,reconcile_linear
        self.ready()
        key=self.send('confirm')['draft_key']
        self.s.db.execute("UPDATE outbox SET status='uncertain',updated=?",(time.time()-50,))
        api=Linear('dummy',LABEL_IDS)
        data={'organization':{'subscription':None,'trialEndsAt':None},'issues':{'nodes':[{}]*250}}
        with patch.object(api,'find',return_value=None),patch.object(api,'call',return_value=data) as call:
            for _ in range(2):self.assertEqual(reconcile_linear(self.s,api),0)
            self.assertIn('Возможно',flow.snapshot(self.s,22)['creation_issue'])
            self.assertEqual(call.call_count,1)
            self.s.set_meta('linear_quota_checked:'+key,'0')
            data['organization']['subscription']={'__typename':'Subscription'}
            self.assertEqual(reconcile_linear(self.s,api),0)
            self.assertIn('не подтверждено',flow.snapshot(self.s,22)['creation_issue'])
            self.assertEqual(call.call_count,2)
            self.assertTrue(all('mutation' not in args[0] for args,_ in call.call_args_list))
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)

    def test_labels_and_readback(self):
        self.ready()
        self.send('confirm')
        item=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear'").fetchone()
        payload=json.loads(item['payload'])
        result=dict(id=payload['id'],identifier='ALE-900',url='https://linear.app/x/issue/ALE-900')
        complete_linear(self.s,item,result)
        d=json.loads(self.s.db.execute('SELECT body FROM drafts').fetchone()[0])
        r=flow.row(self.s,d['id'])
        issue=dict(result,parent=dict(id=flow.PARENT_ID),team=dict(id=flow.TEAM_ID),project=dict(id=flow.PROJECT_ID),
                   creator=dict(id=flow.OWNER_LINEAR_ID),title=payload['title'],description=payload['description'],state=dict(id='queue'))
        origin=dict(name='Telegram ALE-528',id=flow.LABEL_IDS['origin'])
        tier=dict(name='T1',id=flow.LABEL_IDS['T1'])
        for labels in [[],[origin],[tier],[origin,dict(tier,name='T2')],[origin,tier,dict(tier,name='T4')]]:
            with self.assertRaises(DeliveryBlocked):flow.verify_binding(dict(issue,labels=dict(nodes=labels)),r,d,'queue')
        issue['labels']=dict(nodes=[origin,tier])
        flow.verify_binding(issue,r,d,'queue')
        for k in ['description','title','url','id']:
            with self.assertRaises(DeliveryBlocked):flow.verify_binding(dict(issue,**{k:'changed'}),r,d,'queue')
        self.assertEqual(self.send('open')['task']['number'],'ALE-900')
        self.send('home')
        self.send('list')
        self.assertEqual(self.send('task:ALE-900')['task']['number'],'ALE-900')

    def test_tier(self):
        for text,tier in [('Заменить подпись «Режим»','T1'),('Менять цифровую подпись','T4'),('Удалить базу','T4')]:
            self.assertEqual(classify(dict(request=text,mini=True,answers=dict(expected=text,surface='локальный интерфейс')))[0],tier)

    def test_phrase_removal_and_data_removal_are_distinct(self):
        for request,expected,tier in [
                ('Удалить указанную фразу из раздела «Исправление данных».','Фраза полностью удалена.','T1'),
                ('Убрать эту фразу','Фраза не отображается','T1'),
                ('Удалить предложение «Удалить запись» на вкладке «Данные»','Текст исчез','T1'),
                ('Эту фразу полностью убрать.','Фраза скрыта','T1'),
                ('Удалить фразу. Убрать кнопку.','Остальное без изменений','T2'),
                ('Удалить фразу.','Синхронизировать несколько экранов','T3'),
                ('Удалить фразу и записи','Текст исчез','T4'),
                ('Удалить фразу из всех записей','Фраза отсутствует','T4'),
                ('Удалить фразу.','Удалить фотографии','T4'),
                ('Удалить фразу из комментария пользователя','Комментарий сохранён','T4')]:
            with self.subTest(request=request,expected=expected):
                answers=dict(expected=expected,surface='локальный интерфейс')
                self.assertEqual(classify(dict(request=request,mini=True,answers=answers))[0],tier)

    def test_pending_summary_rechecks_guard_without_resubmitting(self):
        self.ready()
        st=flow.load(self.s,22)
        d=flow.draft(st)
        d['analysis'].update(tier='T1',tier_reason='Только текст',scope=['Удалить указанную фразу из раздела «Исправление данных».'],
                             expected='Фраза полностью удалена.')
        d.update(tier='T4',answers=dict(surface='локальный интерфейс',expected=d['analysis']['expected']))
        flow.save(self.s,22,st)
        with patch('scripts.sergey_mini_flow.classify',return_value=('T4','Данные')):
            stale=flow.snapshot(self.s,22)
        self.assertEqual(stale['draft_summary']['tier'],'T4')
        current=flow.snapshot(self.s,22)
        self.assertEqual(current['draft_summary']['tier'],'T1')
        self.assertEqual(stale['draft_key'],current['draft_key'])
        with self.assertRaises(flow.Invalid):self.send('confirm',version=stale['version'])
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM outbox').fetchone()[0],0)
        self.send('confirm')
        payload=json.loads(self.s.db.execute("SELECT payload FROM outbox WHERE kind='linear'").fetchone()[0])
        self.assertEqual(payload['tier'],'T1')
        d['analysis']['tier']='T4'
        flow.classify_analysis(d)
        self.assertEqual(d['tier'],'T4')

    def voice(self,text='',command='dictate'):
        return self.send(command,kind='voice',text=text,data=flow.base64.b64encode(b'OggS-synthetic').decode())

    def transcribe(self,words):
        class Engine:
            private_dir=self.path.parent
            def transcribe(self,path):
                if isinstance(words,Exception):raise words
                return dict(text=words)
            def analyze(self,d):raise AssertionError('Dictation was submitted')
        self.assertTrue(flow.analyze_next(self.s,22,Engine()))
        self.assertFalse(flow.analyze_next(self.s,22,Engine()))
        return flow.snapshot(self.s,22)

    def test_voice_preview_survives_reload_and_requires_explicit_send(self):
        start=self.send('new')
        pending=self.voice('Вводная')
        duplicate=self.last
        self.assertTrue(pending['dictating'])
        self.assertEqual(pending['input_key'],start['input_key'])
        for cmd in ('home','back','restart','input','dictate','attach','scratch'):
            with self.assertRaises(flow.Invalid):
                self.send(cmd,kind='text',input_key=start['input_key'],text='устаревший ввод')
        self.restart()
        result=self.transcribe('Первая часть')
        self.assertEqual(result['input'],'Вводная\nПервая часть')
        self.assertFalse(result['dictating'])
        self.assertEqual(result['phase'],'empty')
        self.assertEqual(flow.mutate(self.s,22,duplicate,release_reader=None)['input'],result['input'])
        self.assertEqual(flow.draft(flow.load(self.s,22))['sources'],[])
        self.assertEqual(self.s.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        self.assertEqual(self.s.db.execute('SELECT COUNT(*) FROM preview_queue').fetchone()[0],0)
        pic=flow.base64.b64encode(b'\x89PNG\r\n\x1a\nTEMP').decode()
        self.send('attach',kind='photo',data=pic)
        self.voice('Исправленная часть')
        again=self.transcribe('Вторая часть')
        self.assertNotEqual(result['speech_id'],again['speech_id'])
        self.assertEqual(again['input'],'Исправленная часть\nВторая часть')
        self.assertEqual(len(again['files']),1)
        self.assertEqual(self.send('input',kind='text',text='Итог')['phase'],'analyzing')
        source=flow.draft(flow.load(self.s,22))['sources']
        self.assertEqual(len(source),1)
        self.assertEqual(source[0]['text'],'Итог')
        self.assertEqual(source[0]['files'],again['files'])
        self.assertNotIn('audio',source[0])

    def test_old_voice_action_no_longer_submits_unreviewed_audio(self):
        self.send('new')
        self.assertTrue(self.voice('Начало',command='input')['dictating'])
        state=self.transcribe(ValueError('audio_unintelligible'))
        self.assertIn('не удалось',state['speech_status'].lower())
        self.assertEqual(state['input'],'Начало')
        self.assertEqual(state['phase'],'empty')
        self.assertFalse(flow.draft(flow.load(self.s,22))['sources'])
        self.voice('Начало')
        self.assertEqual(self.transcribe('Конец')['input'],'Начало\nКонец')

    def test_voice_is_bound_to_question_details_and_current_input(self):
        self.ready()
        more=self.send('details')
        with self.assertRaises(flow.Invalid):
            self.send('dictate',kind='voice',input_key='another',data='bad')
        self.voice()
        result=self.transcribe('Уточнение')
        self.assertEqual(result['input_key'],more['input_key'])
        self.assertEqual(result['input'],'Уточнение')
        self.assertEqual(self.send('back')['phase'],'ready')
        st=flow.load(self.s,22)
        d=flow.draft(st)
        d['phase']='question'
        d['analysis']['questions']=['Где?']
        flow.save(self.s,22,st)
        self.voice()
        question=self.transcribe('На главном экране')
        self.assertEqual(question['phase'],'question')
        self.assertEqual(question['input'],'На главном экране')
        self.assertEqual(len(flow.draft(flow.load(self.s,22))['sources']),1)

    def test_feedback_voice_does_not_change_acceptance_or_queue(self):
        self.accepted()
        initial=flow.row(self.s,self.key)
        self.send('changes')
        self.voice('Исправить')
        result=self.transcribe('подпись')
        self.assertEqual(result['input'],'Исправить\nподпись')
        self.assertEqual(flow.row(self.s,self.key),initial)
        self.assertIsNone(self.send('cancel')['speech_status'])

    def test_long_transcript_remains_editable_but_cannot_be_submitted_untrimmed(self):
        self.send('bug')
        self.voice('Описание')
        state=self.transcribe('а'*4000)
        self.assertGreater(len(state['input']),4000)
        with self.assertRaises(flow.Invalid):self.send('input',kind='text',text=state['input'])
        self.assertEqual(self.send('input',kind='text',text='Короче')['phase'],'analyzing')

    def test_preexisting_transcribing_job_recovers_from_silence(self):
        class Engine:
            private_dir=self.path.parent
            def transcribe(self,path):raise ValueError('audio_unintelligible')
            def analyze(self,d):
                assert d['sources'][1]['text']=='Текст вместо тишины'
                return d,dict(ready=False,questions=['Какой экран?'],screen='',actual='',expected='',surface='локальный интерфейс',scope=[],acceptance=[],frozen=[],tier='T1',tier_reason='локально')
        self.send('new')
        # A job persisted before voice input became review-only still needs recovery.
        st=flow.load(self.s,22)
        d=flow.draft(st)
        flow.add_source(d,dict(id='old',kind='voice'),'',[])
        d['sources'][-1]['audio']='old.ogg'
        flow.save(self.s,22,st)
        flow.analyze_next(self.s,22,Engine())
        self.assertEqual(flow.snapshot(self.s,22)['phase'],'error')
        self.send('details')
        self.send('input',kind='text',text='Текст вместо тишины')
        flow.analyze_next(self.s,22,Engine())
        self.assertEqual(flow.snapshot(self.s,22)['phase'],'question')
        self.assertIn('ignored_audio',flow.draft(flow.load(self.s,22))['sources'][0])

    def accepted(self):
        from unittest.mock import patch
        self.ready()
        self.send('confirm')
        item=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear'").fetchone()
        p=json.loads(item['payload'])
        result=dict(id=p['id'],identifier='ALE-549',url='https://linear.app/drthalas/issue/ALE-549/old')
        complete_linear(self.s,item,result)
        self.s.db.execute("UPDATE outbox SET status='sent',result=? WHERE key=?",(json.dumps(result),item["key"]))
        self.key=p['draft_id']
        r=flow.row(self.s,self.key)
        b=json.loads(r['body'])
        b.update(composition=['ALE-549'],accepted_at=42,railway_only_acceptance=True,source_head='one',deployed_head='one',deployment_id='dep1',
                 review_token='initial',verified_revision=1,acceptance_request=dict(head='one',deployment_id='dep1',preview_revision=1,update_id='owner'))
        self.s.db.execute("UPDATE preview_queue SET stage='accepted',body=?",(json.dumps(b),))
        self.s.set_meta('owner_preview_base',json.dumps(dict(current_head='one',head='one',current_deployment='dep1',composition=['ALE-549'])))
        self.remote=dict(result,title=p['title'],description=p['description'],team=dict(id=flow.TEAM_ID),parent=dict(id=flow.PARENT_ID),
                         project=dict(id=flow.PROJECT_ID),creator=dict(id=flow.OWNER_LINEAR_ID),state=dict(id='review',name='Needs Test',type='started'),
                         labels=dict(nodes=[dict(id=flow.LABEL_IDS['origin'],name='Telegram ALE-528'),dict(id=flow.LABEL_IDS['T1'],name='T1')]))
        self.s.db.execute('INSERT INTO task_cache VALUES(?,?,?,?)',(self.key,22,json.dumps(self.remote),time.time()))
        self.send('open')
        check=patch.object(flow,'live_build',return_value=True)
        self.live=check.start()
        self.addCleanup(check.stop)
        self.writes=0

    def restart(self):
        self.s.db.close()
        self.s=Store(self.path)
        self.s.recover()

    def call(self,q,v):
        if 'issueUpdate' in q:
            self.writes+=1
            self.remote.update(title=v['t'],description=v['d'],url='https://linear.app/drthalas/issue/ALE-549/new')
            raise flow.DeliveryBlocked('lost_response')
        self.assertIn('query',q)
        self.assertNotIn('commentCreate',q)
        return {'issue':self.remote}

    def revision(self):
        class Engine:
            private_dir=self.path.parent
            def analyze(self,d):
                ready=d['revision']>2
                return d,dict(ready=ready,questions=[] if ready else ['Как назвать?'],screen='О программе /legacy?tab=about',
                  actual='Режим работы',expected='Режим приложения',surface='локальный интерфейс',scope=['Заменить подпись на «Режим приложения»'],
                  acceptance=['Открыть и перезагрузить'],frozen=['Значения, настройки, соседние строки, вёрстка, данные, обновления, запись'],
                  tier='T1',tier_reason='локально',title='Новая подпись',image_observations=[])
        self.accepted()
        self.send('changes')
        self.send('input',kind='text',text='Изменить подпись')
        self.submission=self.last
        self.restart()
        flow.mutate(self.s,22,self.submission,release_reader=None)
        flow.analyze_next(self.s,22,Engine())
        self.assertEqual(flow.snapshot(self.s,22)['phase'],'question')
        self.assertEqual(flow.snapshot(self.s,22)['correction'],'ALE-549')
        self.send('input',kind='text',text='Режим приложения')
        flow.analyze_next(self.s,22,Engine())
        self.restart()
        self.assertEqual(flow.row(self.s,self.key)['stage'],'revision_sync')

    def test_accepted_task_keeps_stand_link_after_next_deployment(self):
        self.accepted()
        url='https://preview.invalid/legacy?tab=about'
        self.s.db.execute("UPDATE preview_queue SET body=json_set(body,'$.preview_url',?)",(url,))
        def commands():
            return [a['command'] for a in flow.snapshot(self.s,22)['actions']]
        self.assertEqual(commands(),['stand','changes'])
        self.s.set_meta('owner_preview_base',json.dumps(dict(current_head='two',head='two',
                        current_deployment='dep2',composition=['2.0.41','ALE-549','ALE-550'])))
        self.restart()
        self.assertEqual(commands(),['stand'])
        self.assertEqual(flow.snapshot(self.s,22)['task']['preview'],url)
        with self.assertRaises(flow.Invalid):self.send('accept')
        with self.assertRaises(flow.Invalid):self.send('changes')
        self.s.set_meta('released:'+self.key,'2.0.42')
        self.assertNotIn('stand',commands())

    def test_return_cancel_and_wrong_binding(self):
        self.accepted()
        before=flow.row(self.s,self.key)
        for action in ('cancel','back'):
            form=self.send('changes')
            self.send('scratch',input_key=form['input_key'],text='Замечание')
            self.send(action)
            self.assertEqual(flow.row(self.s,self.key),before)
        self.live.return_value=False
        with self.assertRaises(flow.Invalid):self.send('changes')
        self.assertIsNone(flow.binding(self.s,11,self.key))
        self.assertIsNone(flow.binding(self.s,22,'another'))
        self.s.db.execute("UPDATE preview_queue SET stage='accepted',body=json_set(body,'$.candidate',1)")
        with self.assertRaises(flow.Invalid):self.send('changes')

    def test_linear_lost_response_restart_no_replay_and_r2_approval(self):
        from scripts.sergey_intake import dispatch_one,reconcile_linear
        from scripts.sergey_preview import PreviewWorker
        from scripts.sergey_delivery import DeliveryStore
        self.revision()
        dispatch_one(self.s,None,self)
        self.restart()
        self.assertEqual(reconcile_linear(self.s,self),1)
        self.assertEqual(reconcile_linear(self.s,self),0)
        self.assertEqual(self.writes,1)
        r=flow.row(self.s,self.key)
        self.assertEqual((r['revision'],r['contract_revision'],r['stage']),(2,3,'queued'))
        b=json.loads(r['body'])
        self.assertEqual(b['history'][0]['acceptance_request']['update_id'],'owner')
        self.assertNotIn('accepted_at',b)
        self.assertNotIn('review_token',b)
        b.update(deployed_head='two',source_head='two',deployment_id='dep2',verified_revision=2,review_token='second')
        self.s.db.execute("UPDATE preview_queue SET stage='review',active=1,body=?",(json.dumps(b),))
        self.s.set_meta('owner_preview_base',json.dumps(dict(current_head='two',current_deployment='dep2',head='one',composition=['ALE-549'])))
        with self.assertRaises(flow.Invalid):self.send('accept',version=self.submission['version'])
        self.send('accept')
        self.restart()
        worker=PreviewWorker.__new__(PreviewWorker)
        worker.intake=self.s
        worker.owner='worker'
        worker.config=dict(owner_id=22,mode_id='demo',linear_states=dict(review='review'))
        worker.state=DeliveryStore(self.path.parent/'delivery.sqlite3')
        self.addCleanup(worker.state.db.close)
        worker.issue=lambda r:self.remote
        worker.linear=self
        class Adapter:
            def status(self):return dict(latestDeployment=dict(id='dep2',status='SUCCESS'))
            def http(self,path):return 200,json.dumps(dict(source_head='two',delivery_issue='ALE-549',contract_revision=2))
        worker.adapter=lambda r:Adapter()
        worker.tick()
        worker.tick()
        self.assertEqual(flow.row(self.s,self.key)['stage'],'accepted')
        self.assertEqual(self.writes,1)
        for command in ('release','publish','candidate','windows'):
            with self.assertRaises(flow.Invalid):self.send(command)

    def test_linear_conflict_or_offline_no_overwrite(self):
        from scripts.sergey_intake import dispatch_one,reconcile_linear
        self.revision()
        self.remote['description']+=' Посторонняя правка'
        dispatch_one(self.s,None,self)
        self.restart()
        self.assertEqual(reconcile_linear(self.s,self),0)
        self.assertEqual(self.writes,0)
        self.assertEqual(flow.row(self.s,self.key)['stage'],'revision_sync')

    def test_linear_read_failure_then_restart_before_first_write(self):
        from scripts.sergey_intake import dispatch_one,reconcile_linear,ApiError
        from unittest.mock import Mock
        self.revision()
        offline=Mock()
        offline.call.side_effect=ApiError('offline')
        dispatch_one(self.s,None,offline)
        self.restart()
        self.assertEqual(self.writes,0)
        self.assertIn('сохранено',flow.snapshot(self.s,22)['task']['next'])
        reconcile_linear(self.s,self)
        self.assertEqual(reconcile_linear(self.s,self),1)
        self.assertEqual(self.writes,1)
        self.assertEqual(flow.row(self.s,self.key)['revision'],2)

    def test_owner_queue_after_old_pilot_without_reopening_cards(self):
        from unittest.mock import patch
        from scripts.sergey_delivery import DeliveryStore
        from scripts.sergey_intake import dispatch_one
        from scripts.sergey_preview import PreviewWorker,job_id
        from tests.test_sergey_owner_preview import Adapter, Bot
        self.s.set_meta('mini_pilot_id',uuid.uuid4().hex)
        self.s.set_meta('owner_preview_base',json.dumps(dict(current_head='accepted',head='accepted',
                        current_deployment='prior',composition=['ALE-549'])))
        issues={}
        def create(payload):
            number='ALE-'+str(900+len(issues))
            result=dict(id=payload['id'],identifier=number,url='https://linear.app/drthalas/issue/'+number+'/test')
            issues[result['id']]=dict(result,description=payload['description'],title=payload['title'],
                parent=dict(id=flow.PARENT_ID),team=dict(id=flow.TEAM_ID),project=dict(id=flow.PROJECT_ID),
                creator=dict(id=flow.OWNER_LINEAR_ID),state=dict(id='queue',name='Backlog',type='backlog'),
                labels=dict(nodes=[dict(id=flow.LABEL_IDS['origin'],name='Telegram ALE-528'),
                    dict(id=flow.LABEL_IDS[payload['tier']],name=payload['tier'])]))
            return result
        def call(q,v):
            if 'children(' in q:
                return dict(issue=dict(children=dict(nodes=list(issues.values()),pageInfo=dict(hasNextPage=False))))
            issue=issues[v['id']]
            if 'issueUpdate' in q:
                issue['state']=dict(id=v['s'],name=v['s'],type='started')
                return dict(issueUpdate=dict(success=True))
            return dict(issue=issue)
        self.create=create
        self.call=call
        keys=[]
        for tier in ['T1','T2','T3','T4']:
            self.ready()
            st=flow.load(self.s,22)
            d=flow.draft(st)
            keys.append(d['id'])
            d['tier']=tier
            d['analysis'].update(title='Текст на экране',screen='Поиск',actual='Старое',expected='Новое',scope=['Изменить строку'])
            flow.save(self.s,22,st)
            self.send('confirm')
            flow.mutate(self.s,22,self.last,release_reader=None)
            self.send('home')
        self.restart()
        while dispatch_one(self.s,Bot(),self):pass
        self.assertEqual(len(issues),4)
        self.assertEqual([flow.row(self.s,k)['stage'] for k in keys],['queued']*4)
        w=PreviewWorker.__new__(PreviewWorker)
        w.owner='worker'
        w.next_poll=0
        w.intake=self.s
        w.state=DeliveryStore(self.path.parent/'delivery.sqlite3')
        self.addCleanup(w.state.db.close)
        w.config=dict(owner_id=22,mode_id='demo',origin='https://preview.invalid',
                      linear_states=dict(queue='queue',working='working',review='review'))
        w.linear=self
        adapters={}
        def adapter(r):
            key=job_id(r)
            if key not in adapters:
                a=Adapter(w,r)
                a.status=lambda:dict(latestDeployment=dict(id=json.loads(flow.row(w.intake,r['draft_id'])['body'])['deployment_id'],status='SUCCESS'))
                a.http=lambda path:(200,json.dumps(dict(source_head=json.loads(flow.row(w.intake,r['draft_id'])['body'])['deployed_head'],
                                                          delivery_issue=r['identifier'],contract_revision=1)))
                adapters[key]=a
            return adapters[key]
        w.adapter=adapter
        for _ in range(6):w.tick()
        first=flow.row(self.s,keys[0])
        self.assertEqual(first['stage'],'review')
        self.assertEqual(json.loads(first['body'])['base_head'],'accepted')
        self.assertEqual(flow.row(self.s,keys[1])['stage'],'queued')
        self.restart()
        w.intake=self.s
        w.tick()
        self.assertEqual(len(adapters),1)
        self.send('list')
        self.send('task:ALE-900')
        with patch.object(flow,'live_build',return_value=True):self.send('accept')
        w.tick()
        self.assertEqual(flow.row(self.s,keys[0])['stage'],'accepted')
        for _ in range(5):w.tick()
        second=flow.row(self.s,keys[1])
        self.assertEqual(second['stage'],'review')
        self.assertEqual(json.loads(second['body'])['base_head'],json.loads(first['body'])['deployed_head'])
        self.assertEqual(len(adapters),2)
        for index in (1,2):
            self.send('home')
            self.send('list')
            self.send('task:ALE-'+str(900+index))
            with patch.object(flow,'live_build',return_value=True):self.send('accept')
            for _ in range(6):w.tick()
            self.assertEqual(flow.row(self.s,keys[index+1])['stage'],'review')
        self.assertEqual(len(adapters),4)
        for a in adapters.values():self.assertEqual(a.calls,['implement','deploy','verify'])
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM preview_queue WHERE active=1").fetchone()[0],1)
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='linear'").fetchone()[0],4)

    def test_text_changes_keep_template_logic_and_route_guards(self):
        from scripts.sergey_preview_executor import check_plan
        path='backend/app/templates/view.html'
        before='<dd>{% if active %}Прежний текст{% else %}Другой{% endif %}</dd>'
        plan=dict(browser_path='/legacy?tab=about',expect_text='Новый текст')
        after=before.replace('Прежний текст','Новый текст')
        check_plan(plan,{path:after},{path:before},'T1')
        with self.assertRaises(DeliveryBlocked):
            check_plan(plan,{path:after.replace('if active','if other')},{path:before},'T1')
        with self.assertRaises(DeliveryBlocked):
            check_plan(dict(plan,browser_path='//example.org'),{path:after},{path:before},'T2')

    def test_sergey_pause_is_durable_scoped_and_invalidates_old_confirmation(self):
        from scripts import sergey_policy as policy
        self.s.set_meta('identity',json.dumps([900,11,22]))
        def sergey(cmd,**extra):
            data=dict(id=str(uuid.uuid4()),version=flow.snapshot(self.s,11)['version'],command=cmd,**extra)
            return flow.mutate(self.s,11,data,release_reader=lambda:'2.0.40')
        self.assertFalse(policy.accepting(self.s))
        with self.assertRaises(flow.Invalid):sergey('new')
        with self.assertRaises(flow.Invalid):sergey('manage')
        self.send('manage')
        self.send('resume_intake')
        sergey('new')
        st=flow.load(self.s,11)
        d=flow.draft(st)
        d.update(tier='T3',phase='ready',sources=[dict(text='Перенести между экранами',action='a')],
                 analysis=dict(title='Новая задача',screen='Поиск',actual='Нет',expected='Есть',scope=['Изменение'],frozen=['Данные'],acceptance=['Проверить'],image_observations=[]))
        flow.save(self.s,11,st)
        version=flow.snapshot(self.s,11)['version']
        self.send('pause_intake')
        self.restart()
        self.assertFalse(policy.accepting(self.s))
        with self.assertRaises(flow.Invalid):sergey('confirm',release_version='2.0.40')
        self.assertFalse(self.s.db.execute("SELECT 1 FROM outbox WHERE kind='linear'").fetchone())
        self.assertEqual(flow.snapshot(self.s,11)['phase'],'ready')
        self.assertEqual(flow.snapshot(self.s,22)['view'],['manage'])
        self.send('resume_intake')
        with self.assertRaises(flow.Invalid):flow.mutate(self.s,11,dict(command='confirm',version=version,id=str(uuid.uuid4())),release_reader=lambda:'2.0.40')
        sergey('confirm',release_version='2.0.40')
        item=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear'").fetchone()
        payload=json.loads(item['payload'])
        self.assertIn('Сергей',payload['description'])
        self.assertNotIn('Александр (Owner)',payload['description'])
        self.send('pause_intake')
        result=dict(id=payload['id'],identifier='ALE-900',url='https://linear.app/drthalas/issue/ALE-900/test')
        complete_linear(self.s,item,result)
        self.s.db.execute("UPDATE outbox SET status='sent',result=?",(json.dumps(result),))
        self.assertEqual(flow.row(self.s,d['id'])['stage'],'queued')
        self.assertFalse(flow.task_info(self.s,22))
        self.assertEqual(len(flow.task_info(self.s,11)),1)
        self.send('home')
        self.ready()
        self.send('confirm')
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM outbox WHERE kind='linear'").fetchone()[0],2)

    def confirmed_request(self,operator=11,kind='new'):
        from scripts import sergey_policy as policy
        self.s.set_meta('identity',json.dumps([900,11,22]))
        self.s.set_meta('sergey_admission','open')
        policy.enable_owner_view(self.s,900,22,11)
        actor=policy.interface_user(self.s,operator)
        def submit(cmd,**extra):
            view=flow.snapshot(self.s,actor)
            args=dict(command=cmd,id=str(uuid.uuid4()),version=view['version'],**extra)
            flow.mutate(self.s,operator,args,release_reader=lambda:'2.0.40')
        submit(kind)
        submit('input',kind='text',text='Личное описание')
        state=flow.load(self.s,actor)
        draft=flow.draft(state)
        draft.update(tier='T3',phase='ready',analysis=dict(title='Изменить поиск',screen='Поиск',
            steps=['Открыть поиск'],actual='Нет',expected='Есть',scope=['Изменение'],frozen=['Данные'],
            acceptance=['Проверить'],image_observations=[]))
        flow.save(self.s,actor,state)
        self.assertFalse(self.s.db.execute("SELECT 1 FROM outbox WHERE kind='telegram'").fetchone())
        submit('confirm',release_version='2.0.40')
        item=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear' ORDER BY rowid DESC").fetchone()
        payload=json.loads(item['payload'])
        return item,dict(id=payload['id'],identifier='ALE-900',description=payload['description'],
                         url='https://linear.app/drthalas/issue/ALE-900/test')

    def test_owner_gets_one_notice_for_sergey_after_linear_ack(self):
        from scripts.sergey_intake import dispatch_one
        from unittest.mock import Mock
        self.s.set_meta('owner_view','sergey')
        item,result=self.confirmed_request()
        bot,api=Mock(),Mock()
        api.create.return_value=result
        bot.call.return_value={'message_id':17}
        self.assertTrue(dispatch_one(self.s,bot,api))
        bot.call.assert_not_called()
        self.restart()
        self.assertTrue(dispatch_one(self.s,bot,api))
        method,notice=bot.call.call_args.args
        self.assertEqual((method,notice['chat_id']),('sendMessage',22))
        self.assertEqual(notice['text'],'Сергей создал задачу\nALE-900 · T3\n\nИзменить поиск')
        self.assertEqual(notice['reply_markup']['inline_keyboard'][0][0]['url'],
                         'https://linear.app/drthalas/issue/ALE-900')
        self.assertNotIn('Личное описание',str(notice))
        complete_linear(self.s,item,result)
        self.assertFalse(dispatch_one(self.s,bot,api))
        self.assertEqual(bot.call.call_count,1)
        api.create.assert_called_once()

    def test_recovered_bug_notification_and_ambiguous_send(self):
        from scripts.sergey_intake import dispatch_one,reconcile_linear,ApiError
        from unittest.mock import Mock
        item,result=self.confirmed_request(kind='bug')
        bot,api=Mock(),Mock()
        api.create.side_effect=ApiError('timeout')
        api.find.side_effect=[None,result]
        dispatch_one(self.s,bot,api)
        self.restart()
        self.assertEqual(reconcile_linear(self.s,api),0)
        self.assertFalse(dispatch_one(self.s,bot,api))
        self.assertEqual(reconcile_linear(self.s,api),1)
        self.assertEqual(reconcile_linear(self.s,api),0)
        bot.call.side_effect=ApiError('timeout')
        self.assertTrue(dispatch_one(self.s,bot,api))
        notice=bot.call.call_args.args[1]
        self.assertEqual(notice['chat_id'],22)
        self.assertIn('Сергей зарегистрировал баг',notice['text'])
        self.restart()
        self.assertFalse(dispatch_one(self.s,bot,api))
        self.assertEqual(bot.call.call_count,1)
        self.assertEqual(flow.row(self.s,json.loads(item['payload'])['draft_id'])['stage'],'queued')

    def test_no_owner_notice_for_either_owner_profile(self):
        from scripts.sergey_intake import dispatch_one
        from unittest.mock import Mock
        bot,api=Mock(),Mock()
        for role in ('owner','sergey'):
            self.s.set_meta('owner_view',role)
            _,api.create.return_value=self.confirmed_request(operator=22)
            self.assertTrue(dispatch_one(self.s,bot,api))
            self.assertFalse(dispatch_one(self.s,bot,api))
        bot.call.assert_not_called()

    def test_sergey_notification_and_no_replay(self):
        self.s.set_meta('identity',json.dumps([900,11,22]))
        intake=Intake(self.s,11,22)
        for actor in (11,11,33):
            intake.process(dict(update_id=actor,message=dict(message_id=5,chat=dict(type='private',id=actor),text='/new',**{'from':dict(id=actor)})))
        notices=self.s.db.execute("SELECT payload FROM outbox WHERE kind='telegram'").fetchall()
        self.assertEqual(len(notices),1)
        self.assertIn('временно приостановлена',json.loads(notices[0][0])['text'])

    def test_roles_and_gates(self):
        from scripts.sergey_policy import release_decision
        for customer in ['sergey','owner']:
            for tier in ['T1','T2','T3','T4']:
                minor=tier in ['T1','T2']
                self.assertTrue(release_decision(tier,customer,customer if minor else 'owner','candidate',accepted=True))
                for actor in ['owner','sergey','codex']:
                    self.assertFalse(release_decision(tier,customer,actor,'production',accepted=True,authorized=True))
                    self.assertEqual(release_decision(tier,customer,actor,'production',accepted=True,authorized=True,physical_pass=True),
                                     actor==('codex' if minor else 'owner'))

    def test_classification_by_changed_object(self):
        for text,tier in [('Удалить целиком область «commit unknown»','T2'),('Заменить подпись «Удалить» на «Убрать»','T1'),
                          ('Удалить запись о награде','T4'),('Удалить блок и удалить фотографии','T4'),
                          ('Сохранить выбор между вкладками','T3'),('Переименовать заголовок','T1'),
                          ('Убрать кнопку удаления','T2'),('Изменить схему данных','T4')]:
            with self.subTest(text=text):
                self.assertEqual(classify(dict(request=text,mini=True,answers=dict(expected=text,surface='локальный интерфейс')))[0],tier)

    def test_bug_draft_questions_resume_and_separate_lists(self):
        from tests.test_sergey_analyst import FakeEngine,ready
        self.send('bug')
        self.send('input',kind='text',text='Опечатка в справке')
        engine=FakeEngine(ready())
        engine.private_dir=self.path.parent
        flow.analyze_next(self.s,22,engine)
        current=flow.snapshot(self.s,22)
        self.assertEqual(current['phase'],'question')
        self.assertFalse(self.s.db.execute("SELECT 1 FROM outbox").fetchone())
        self.send('input',kind='text',text='Открыть справку')
        engine.result.update(steps=['Открыть справку'])
        flow.analyze_next(self.s,22,engine)
        self.send('home')
        self.send('keep_draft')
        self.restart()
        self.ready()
        self.send('home')
        self.send('keep_draft')
        tasks=self.send('list')
        self.assertEqual(tasks['counts'],{'task':1,'bug':1})
        self.assertEqual([x['kind'] for x in tasks['drafts']],['task'])
        bugs=self.send('show_bugs')
        self.assertEqual([x['kind'] for x in bugs['drafts']],['bug'])
        key=bugs['drafts'][0]['id']
        resumed=self.send('resume_saved:'+key)
        self.assertEqual(resumed['draft_summary']['steps'],['Открыть справку'])
        self.send('confirm')
        flow.mutate(self.s,22,self.last,release_reader=None)
        items=self.s.db.execute("SELECT * FROM outbox WHERE kind='linear'").fetchall()
        self.assertEqual(len(items),1)
        payload=json.loads(items[0]['payload'])
        self.assertIn('## Шаги воспроизведения',payload['description'])
        self.assertEqual(payload['kind'],'bug')
        from scripts.sergey_intake import Linear,LABEL_IDS,BUG_LABEL_ID
        from unittest.mock import Mock
        client=Linear('temp',LABEL_IDS)
        result=dict(id=payload['id'],identifier='ALE-991',url='https://linear.app/drthalas/issue/ALE-991/bug')
        client.call=Mock(return_value={'issueCreate':dict(success=True,issue=result)})
        client.create(payload)
        self.assertEqual(client.call.call_args.args[1]['input']['labelIds'],[LABEL_IDS['origin'],LABEL_IDS['T1'],BUG_LABEL_ID])
        complete_linear(self.s,items[0],result)
        self.assertEqual(flow.row(self.s,key)['stage'],'queued')
        self.assertEqual(self.send('open')['task']['kind'],'bug')
        self.assertEqual(self.send('back')['list_kind'],'bug')
        self.assertEqual(self.send('show_tasks')['tasks'],[])
        with self.assertRaises(flow.Invalid):self.send('task:ALE-991')
        self.assertEqual(self.send('show_bugs')['tasks'][0]['number'],'ALE-991')
        self.restart()
        self.assertEqual(flow.snapshot(self.s,22)['list_kind'],'bug')
        d=json.loads(self.s.db.execute('SELECT body FROM drafts WHERE id=?',(key,)).fetchone()[0])
        remote=dict(result,title=payload['title'],description=payload['description'],team=dict(id=flow.TEAM_ID),
            project=dict(id=flow.PROJECT_ID),parent=dict(id=flow.PARENT_ID),creator=dict(id=flow.OWNER_LINEAR_ID),
            state=dict(id='queue'),labels=dict(nodes=[dict(id=LABEL_IDS['T1'],name='T1'),dict(id=LABEL_IDS['origin'],name='Telegram ALE-528')]))
        with self.assertRaisesRegex(DeliveryBlocked,'mini_bug_label_missing'):
            flow.verify_binding(remote,flow.row(self.s,key),d,'queue')
        remote['labels']['nodes'].append(dict(id=BUG_LABEL_ID,name='Bug'))
        flow.verify_binding(remote,flow.row(self.s,key),d,'queue')

    def test_bug_admission_and_reset_preserve_kind(self):
        self.s.set_meta('identity',json.dumps([900,11,22]))
        def sergey(cmd):
            screen=flow.snapshot(self.s,11)
            return flow.mutate(self.s,11,dict(command=cmd,id=str(uuid.uuid4()),version=screen['version'],draft_key=screen['draft_key']),release_reader=None)
        with self.assertRaisesRegex(flow.Invalid,'приостановлена'):sergey('bug')
        self.send('manage')
        self.send('resume_intake')
        self.assertTrue(sergey('bug')['bug'])
        sergey('restart')
        self.assertTrue(sergey('reset_draft')['bug'])
        self.assertFalse(flow.snapshot(self.s,22)['drafts'])
        self.send('pause_intake')
        with self.assertRaisesRegex(flow.Invalid,'приостановлена'):sergey('confirm')
