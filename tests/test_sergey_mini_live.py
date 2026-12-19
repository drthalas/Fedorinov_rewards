import hashlib
import hmac
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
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

    def test_silence_then_text_preserves_source_and_recovers(self):
        class Engine:
            private_dir=self.path.parent
            def transcribe(self,path):raise ValueError('audio_unintelligible')
            def analyze(self,d):
                assert d['sources'][1]['text']=='Текст вместо тишины'
                return d,dict(ready=False,questions=['Какой экран?'],screen='',actual='',expected='',surface='локальный интерфейс',scope=[],acceptance=[],frozen=[],tier='T1',tier_reason='локально')
        self.send('new')
        self.send('input',kind='voice',data=flow.base64.b64encode(b'OggS-silence').decode())
        flow.analyze_next(self.s,22,Engine())
        self.assertEqual(flow.snapshot(self.s,22)['phase'],'error')
        self.send('details')
        self.send('input',kind='text',text='Текст вместо тишины')
        flow.analyze_next(self.s,22,Engine())
        self.assertEqual(flow.snapshot(self.s,22)['phase'],'question')
        self.assertIn('ignored_audio',flow.draft(flow.load(self.s,22))['sources'][0])
