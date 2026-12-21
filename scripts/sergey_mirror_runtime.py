"""Launch as python -m scripts.sergey_mirror_runtime. Only the test bot may be bound."""
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
import urllib.request

from . import sergey_mirror as mirror
from .sergey_mirror_stand import Stand,proxy
from .sergey_analyst import CodexAnalyst
from .sergey_delivery import ROOT,private_json
from .sergey_intake import Store,Telegram,service_lock,safe_text,dispatch_one
from .sergey_mini_flow import process_jobs
from .sergey_miniapp import make_server,build_id
from .sergey_bundle import check,read
from .sergey_runtime import patch

HOME=ROOT/'data/sergey-mirror'
DB=HOME/'mirror.sqlite3'
UI_PORT=18757
STAND_PORT=18758


def verify(cfg,bot):
    check(cfg['username'].lstrip('@')==mirror.BOT and cfg['owner_id']>0)
    me=bot.call('getMe',{})
    check(me['username']==mirror.BOT and me['id']==cfg['bot_id'] and me['id']!=cfg['working_bot_id'])
    check(not bot.call('getWebhookInfo',{}).get('url'))


def public_content(url,path):
    # The Mac Telegram client needs working system DNS. A fallback resolver
    # can see a valid tunnel while this machine still cannot open its menu.
    check(re.fullmatch(r'https://[a-z0-9-]+\.trycloudflare\.com',url))
    with urllib.request.urlopen(url+path,timeout=8) as response:
        check(response.geturl()==url+path)
        return response.read(2*1024*1024)


def serve_tunnel(name,port,ready,stopped):
    while not stopped.is_set():
        child=subprocess.Popen(['/opt/homebrew/bin/cloudflared','tunnel','--no-autoupdate','--url',
            'http://127.0.0.1:'+str(port),'--protocol','http2','--metrics','127.0.0.1:'+str(port+10)],
            stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        try:
            # Do not publish a tunnel before checking its public response and build.
            until=time.monotonic()+35
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout,selectors.EVENT_READ)
                chunk=match=None
                buffered=b''
                while time.monotonic()<until and not stopped.is_set():
                    if not selector.select(1):continue
                    chunk=os.read(child.stdout.fileno(),8192)
                    if not chunk:break
                    buffered=(buffered+chunk)[-32768:]
                    match=re.search(rb'https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com\b',buffered)
                    if match:break
                else:raise RuntimeError('no tunnel address')
                if not chunk or not match:raise RuntimeError('no tunnel address')
                url=match[0].decode()
                # An immediate lookup may cache NXDOMAIN before the new name
                # is published. Keep this tunnel alive through DNS propagation.
                if stopped.wait(8):return
                for attempt in range(60):
                    if stopped.is_set() or child.poll() is not None:break
                    try:
                        ready(url)
                        print(name,'published',build_id(),flush=True)
                        while not stopped.is_set() and child.poll() is None:
                            if selector.select(1) and not os.read(child.stdout.fileno(),8192):break
                        break
                    except Exception as exc:
                        if attempt in (0,12,30,59):print(name,'readiness',type(exc).__name__,flush=True)
                        stopped.wait(3)
        except Exception as exc:print(name,'tunnel',type(exc).__name__,flush=True)
        finally:
            if child.poll() is None:child.terminate()
            try:child.wait(6)
            except subprocess.TimeoutExpired:child.kill();child.wait()
            child.stdout.close()
        stopped.wait(3)


def poll(bot,owner,stopped):
    s=Store(DB)
    notices=mirror.Notices(bot,owner)
    issues=mirror.TestIssues(s)
    try:
        s.recover()
        # Local creates are idempotent by UUID. Never retry an unknown Telegram send.
        s.db.execute("UPDATE outbox SET status='pending' WHERE kind IN ('linear','linear_revision') AND status='uncertain'")
        while not stopped.is_set():
            try:
                for _ in range(20):
                    if not dispatch_one(s,notices,issues):break
                updates=bot.call('getUpdates',dict(timeout=1,offset=int(s.meta('offset','0')),
                                                  allowed_updates=['message','callback_query']))
                for update in updates:
                    msg=update.get('message') or {}
                    with s.transaction():
                        s.set_meta('offset',str(update['update_id']+1))
                        if (msg.get('from',{}).get('id')==owner and msg.get('chat',{}).get('type')=='private'
                                and msg['chat'].get('id')==owner and msg.get('text','').split(' ')[0] in ('/start','Меню')):
                            s.enqueue('start:'+str(update['update_id']),'telegram',dict(chat_id=22,
                                text='Откройте «Меню» и выберите роль. Все заявки учебные.'))
                s.set_meta('heartbeat',str(time.time()))
            except Exception as exc:
                print('mirror poll',type(exc).__name__,flush=True)
                stopped.wait(3)
    finally:s.db.close()


def main():
    os.umask(0o077)
    check(HOME.resolve()==HOME and HOME.stat().st_mode & 0o077==0)
    cfg=private_json(HOME/'credentials.json')
    bot=Telegram(cfg['token'])
    verify(cfg,bot)
    owner=cfg['owner_id']
    with service_lock(HOME/'runtime.lock'):
        repo=mirror.repository(HOME,cfg['base'])
        s=Store(DB)
        mirror.initialize(s,cfg['bot_id'],cfg['base'],cfg['version'])
        if not s.meta('offset'):s.set_meta('offset',str(cfg['offset']))
        s.db.close()
        stand=Stand(HOME,repo,cfg)
        stand.restore()
        ui=mirror.Interface(DB,owner,cfg['bot_id'],cfg['token'],stand)
        def version():
            reader=Store(DB,read_only=True)
            try:return read(reader,'owner_preview_base')['composition'][0]
            finally:reader.db.close()
        app=make_server(('127.0.0.1',UI_PORT),DB,cfg['token'],owner,mirror=ui,release_reader=version)
        gateway=proxy(stand,STAND_PORT)
        engine=CodexAnalyst(ROOT,HOME/'mini-media',None,redactor=safe_text)
        engine.root=repo
        stopped=threading.Event()
        signal.signal(signal.SIGTERM,lambda *_:stopped.set())
        signal.signal(signal.SIGINT,lambda *_:stopped.set())
        assets={name:((ROOT/'scripts/sergey_miniapp'/name).read_bytes(),None)
                for name in ('index.html','app.js','style.css')}
        ui.decorate(assets)

        def publish(url):
            check(json.loads(public_content(url,'/health'))['build']==build_id())
            for name,(expected,_) in assets.items():
                check(public_content(url,'/'+name)==expected)
            patch.atomic(HOME/'ui-ready.json',dict(url=url,build=build_id(),pid=os.getpid()))
            while not stopped.is_set() and not (HOME/'enabled').is_file():stopped.wait(1)
            if stopped.is_set():return
            verify(cfg,bot)
            button=dict(type='web_app',text='Меню',web_app=dict(url=url))
            def matches():
                actual=bot.call('getChatMenuButton',dict(chat_id=owner))
                return actual.get('web_app',{}).get('url','').rstrip('/')==url
            if not matches():bot.call('setChatMenuButton',dict(chat_id=owner,menu_button=button))
            check(matches())
            s=Store(DB)
            s.set_meta('miniapp_url',url)
            s.db.close()

        def preview_ready(url):
            check(public_content(url,'/__ready')==b'')
            stand.public=url
            patch.atomic(HOME/'preview-ready.json',dict(url=url,build=build_id(),pid=os.getpid()))

        def start(fn,*args):
            t=threading.Thread(target=fn,args=args,daemon=True)
            t.start()
            return t

        def execute():
            w=mirror.Worker(HOME,repo,cfg,stand,stopped)
            try:w.run()
            finally:w.intake.db.close();w.state.db.close()

        try:
            start(app.serve_forever)
            start(gateway.serve_forever)
            threads=[start(serve_tunnel,'mirror',UI_PORT,publish,stopped),
                     start(serve_tunnel,'preview',STAND_PORT,preview_ready,stopped)]
            while not stopped.is_set() and not (HOME/'enabled').is_file():stopped.wait(1)
            if stopped.is_set():return
            threads.extend([start(poll,bot,owner,stopped),
                            start(process_jobs,DB,tuple(mirror.ACTORS.values()),engine,None,stopped),
                            start(execute)])
            while not stopped.wait(2):
                check(all(t.is_alive() for t in threads))
        finally:
            stopped.set()
            engine.cancel()
            for srv in (app,gateway):srv.shutdown();srv.server_close()
            stand.close()


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print('Mirror stopped',type(exc).__name__,flush=True)
        sys.exit(2)
