"""Private rehearsal. No real Telegram account, production tokens or user data."""
import hmac
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock,patch
from urllib.parse import urlencode
import urllib.request
import urllib.error
import uuid

from scripts import sergey_mirror as m, sergey_mirror_runtime as runtime
from scripts.sergey_mirror_stand import Stand,safe
from scripts import sergey_mini_flow as flow,sergey_miniapp as web,sergey_intake as intake
from scripts.sergey_delivery import DeliveryBlocked


def signed(user,token='test-only'):
    values=dict(user=json.dumps(dict(id=user)),auth_date=str(int(time.time())))
    key=hmac.digest(b'WebAppData',token.encode(),'sha256')
    check='\n'.join(k+'='+v for k,v in sorted(values.items()))
    return urlencode(dict(values,hash=hmac.digest(key,check.encode(),'sha256').hex()))


class Mirror(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'mirror.sqlite3'
        self.s=intake.Store(self.path)
        self.addCleanup(self.s.db.close)
        m.initialize(self.s,999,'a'*40,'2.0.48')
        self.mirror=m.Interface(self.path,100,999,'test-only',Mock())

    def test_operator_and_bot_both_pinned_before_mapping(self):
        for op,role in ((100,'unknown'),(11,'owner'),(22,'sergey'),(101,'owner')):
            with self.assertRaises(web.Rejected):self.mirror.actor(op,role,self.s)
        self.assertEqual(self.mirror.actor(100,'sergey',self.s),11)
        with self.assertRaises(DeliveryBlocked):m.initialize(self.s,1000,'a'*40,'2.0.48')
        with self.assertRaises(ValueError):
            web.make_server(('127.0.0.1',0),self.path,'live-token',100,mirror=self.mirror)
        bot=Mock()
        bot.call.return_value=dict(username='dev_rewards_bot',id=999)
        cfg=dict(username=m.BOT,bot_id=999,owner_id=100,working_bot_id=998)
        with self.assertRaises(DeliveryBlocked):runtime.verify(cfg,bot)
        bot.call.assert_called_once_with('getMe',{})

    def test_signed_roles_and_production_ignores_role_header(self):
        for mode in (self.mirror,None):
            http=web.make_server(('127.0.0.1',0),self.path,'test-only',100 if mode else 11,mirror=mode)
            threading.Thread(target=http.serve_forever,daemon=True).start()
            origin='http://127.0.0.1:'+str(http.server_address[1])
            try:
                def get(user,role):
                    req=urllib.request.Request(origin+'/api/state',headers={'X-Mirror-Role':role,'Authorization':'Telegram '+signed(user)})
                    with urllib.request.urlopen(req,timeout=4) as response:return json.load(response)
                with urllib.request.urlopen(origin,timeout=4) as res:self.assertEqual(b'data-mirror' in res.read(),bool(mode))
                if mode:
                    for user,role in [(11,'owner'),(101,'sergey'),(100,'other')]:
                        with self.assertRaises(urllib.error.HTTPError) as e:get(user,role)
                        self.assertEqual(e.exception.code,403)
                    self.assertTrue(get(100,'owner')['owner'])
                    self.assertFalse(get(100,'sergey')['owner'])
                else:self.assertFalse(get(11,'owner')['owner'])
            finally:http.shutdown();http.server_close()

    def test_same_transitions_private_issue_and_separate_drafts(self):
        def send(user,cmd,**extra):
            screen=flow.snapshot(self.s,user)
            payload=dict(id=str(uuid.uuid4()),version=screen['version'],command=cmd,**extra)
            return self.mirror.action(self.s,user,payload,lambda:'2.0.48')
        send(11,'new')
        send(11,'input',kind='text',text='Изменить подпись')
        self.assertEqual(flow.snapshot(self.s,22)['view'],['root'])
        with self.assertRaises(flow.Invalid):send(11,'manage')
        st=flow.load(self.s,11)
        d=flow.draft(st)
        d.update(tier='T2',phase='ready',analysis=dict(title='Заголовок',screen='Меню',actual='Было',
                expected='Стало',scope=['Подпись'],frozen=['Остальное'],acceptance=['Открыть'],image_observations=[]))
        flow.save(self.s,11,st)
        issues=m.TestIssues(self.s)
        with patch.object(intake,'request_json',side_effect=AssertionError):
            send(11,'confirm',release_version='2.0.48')
            self.assertTrue(intake.dispatch_one(self.s,Mock(),issues))
            row=flow.row(self.s,d['id'])
            self.assertEqual((row['user_id'],row['identifier'],row['stage']),(11,'TEST-1','queued'))
            self.assertTrue(m.preview.confirmed_mini(self.s,row))
            bot=Mock()
            bot.call.return_value={'message_id':7}
            self.assertTrue(intake.dispatch_one(self.s,m.Notices(bot,100),issues))
            notice=bot.call.call_args.args[1]
            self.assertEqual(notice['chat_id'],100)
            self.assertIn('ТЕСТ · Александр\nСергей создал задачу\nTEST-1 · T2',notice['text'])
            self.assertNotIn('reply_markup',notice)
            send(22,'list')
            view=send(22,'show_delegated')
            self.assertEqual(view['tasks'][0]['number'],'TEST-1')
            self.assertNotIn('accept',[i['command'] for i in view['actions']])

    def test_no_outgoing_messages_to_simulated_actor(self):
        bot=Mock()
        relay=m.Notices(bot,100)
        for actor in [11,22]:
            relay.call('sendMessage',dict(chat_id=actor,text='Событие',reply_markup={'unsafe':True}))
            body=bot.call.call_args.args[1]
            self.assertEqual(body['chat_id'],100)
            self.assertNotIn('reply_markup',body)
            self.assertTrue(body['text'].startswith('ТЕСТ'))
        for method,user in [('sendMessage',101),('setChatMenuButton',11)]:
            with self.assertRaises(DeliveryBlocked):relay.call(method,dict(chat_id=user,text='test'))
        self.assertEqual(bot.call.call_count,2)

    def test_package_has_real_manifest_and_channel_rejects_changed_archive(self):
        import zipfile
        worker=Mock(home=self.path.parent,repo=self.path.parent)
        worker.intake=self.s
        sim=m.Simulation(worker)
        run=dict(scope=m.MODE,id='synthetic',plan=dict(base=dict(head='b'*40),version='2.0.49'),receipts={})
        def archive(repo,*args):
            with zipfile.ZipFile(args[2].split('=',1)[1],'w') as z:z.writestr('backend/app/main.py','TEMP')
        with patch.object(m,'git',side_effect=archive):
            package=sim.execute('package',run)
        self.assertEqual(len(package['files']),1)
        run['receipts']['package']=package
        self.assertEqual(sim.execute('channel',run)['sha256'],package['sha256'])
        (worker.home/'releases/synthetic/test-only.zip').write_bytes(b'changed')
        with self.assertRaises(DeliveryBlocked):sim.execute('channel',run)

    def test_result_link_for_creator_and_owner_renews_without_version_change(self):
        stand=Stand(self.path.parent,None,{})
        stand.identity={'number':'TEST-1'}
        stand.public='https://stand.example.invalid'
        self.mirror.stand=stand
        def screen(shared):
            task=dict(number='TEST-1',url='private',preview=m.ORIGIN+'/legacy?tab=rewards')
            return self.mirror.screen(dict(version='v1',task=task,tasks=[task] if shared else []))
        view=screen(True)
        link=view['task']['preview']
        self.assertTrue(link.startswith(stand.public+'/visit/'))
        self.assertEqual(view['tasks'][0]['preview'],link)
        self.assertNotIn('url',view['task'])
        self.assertEqual(screen(False)['task']['preview'],link)
        with patch('scripts.sergey_mirror_stand.time.monotonic',return_value=time.monotonic()+601):
            renewed=screen(True)
            self.assertEqual(renewed['version'],view['version'])
            self.assertNotEqual(link,renewed['task']['preview'])
            self.assertTrue(renewed['task']['preview'].startswith(stand.public+'/visit/'))
        self.assertIsNone(self.mirror.screen(dict(preview=link))['preview'])
        self.assertIsNone(self.mirror.screen(dict(preview='https://example.org/'))['preview'])

    def test_no_external_preview_paths(self):
        for path in ('https://example.invalid','//example.org','/updates/apply','/runtime/','/health','/preview/identity','/a\\b'):
            self.assertFalse(safe(path))
        self.assertTrue(safe('/legacy?tab=about'))
