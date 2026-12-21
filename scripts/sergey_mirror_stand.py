"""An ephemeral test profile on a separate HTTPS origin from the Telegram Mini App."""
import hmac
import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

from . import sergey_preview_checks as checks
from .sergey_bundle import check
from .sergey_delivery import ROOT
from .sergey_runtime import patch

START="""import sys,os
from pathlib import Path
from scripts.sergey_preview_checks import sandbox,temp_env
root=Path(sys.argv[1])
port=int(sys.argv[2])
env=dict(temp_env(root,sys.argv[3]),APP_PORT=str(port))
args=sandbox(root,env,port)+[str(root/'server.py')]
os.chdir(root/'product')
os.execve(args[0],args,env)
"""


class Stand:
    def __init__(self,home,repo,cfg):
        self.home,self.repo,self.cfg=home,repo,cfg
        self.lock=threading.RLock()
        self.process=self.temp=self.port=None
        self.public=''
        self.state=home/'stand.json'
        self.identity=None
        self.tickets={}
        self.cookie=secrets.token_urlsafe(32)

    def close(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:self.process.wait(5)
                except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
            self.process=None
            if self.temp:self.temp.cleanup()
            self.temp=self.identity=None
            self.tickets.clear()
            self.cookie=secrets.token_urlsafe(32)

    def restore(self):
        if self.state.is_file():
            self.start(json.loads(self.state.read_text()))

    def deploy(self,head,number,revision):
        with self.lock:
            if self.identity and (head,number,revision)==tuple(self.identity[k] for k in ('head','number','revision')):
                self.health()
                return self.identity
            meta=dict(head=head,number=number,revision=revision,deployment=secrets.token_hex(16))
            self.start(meta)
            patch.atomic(self.state,meta)
            return meta

    def start(self,meta):
        with self.lock:
            self.close()
            check(re.fullmatch('[a-f0-9]{40}',meta['head']))
            self.temp=tempfile.TemporaryDirectory(prefix='mirror-profile-')
            root=Path(self.temp.name).resolve()
            checks.base_snapshot(self.repo,root/'product',meta['head'])
            shutil.copyfile(ROOT/'scripts/sergey_runtime/preview_server.py',root/'server.py')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0))
                self.port=sock.getsockname()[1]
            self.process=subprocess.Popen([self.cfg['test_python'],'-B','-c',START,str(root),str(self.port),self.cfg['dependency_dir']],
                cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            for _ in range(150):
                check(self.process.poll() is None,'temp_browser_runtime_failed')
                try:self.health()
                except OSError:time.sleep(.1);continue
                self.identity=meta
                return
            raise RuntimeError('temp_runtime_timeout')

    def request(self,method,path,raw=None,headers=None):
        with self.lock:
            check(self.process and self.process.poll() is None)
            conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=12)
            try:
                conn.request(method,path,raw,headers or {})
                response=conn.getresponse()
                data=response.read(24*1024*1024+1)
                check(len(data)<=24*1024*1024)
                return response.status,response.headers,data
            finally:conn.close()

    def health(self):
        code,_,data=self.request('GET','/health')
        check(code==200)
        h=json.loads(data)
        check(h.get('status')=='ok' and h['db_readable'] and h['source_exists'] and h['source_mark_exists']
              and Path(h['data_dir']).resolve()==Path(self.temp.name).resolve()/'profile','preview_isolation_failed')

    def current(self):
        with self.lock:
            self.health()
            return dict(self.identity)

    def matches(self,expected):
        actual=self.current()
        return all(expected[k]==actual[k] for k in ('head','number','revision','deployment'))

    def verify(self,head,deployment,path):
        current=self.current()
        check(current['head']==head and current['deployment']==deployment)
        check(self.request('GET',path)[0]==200,'preview_stand_unavailable')

    def link(self,url):
        if not url.startswith('https://preview.invalid/') or not self.public:return None
        path=url[len('https://preview.invalid'):]
        if not safe(path):return None
        with self.lock:
            if not self.identity:return None
            now=time.monotonic()
            self.tickets={k:v for k,v in self.tickets.items() if v[1]>now}
            for k,(target,expiry) in self.tickets.items():
                if target==path and expiry>now+90:return self.public+'/visit/'+k
            ticket=secrets.token_urlsafe(32)
            self.tickets[ticket]=(path,now+600)
            return self.public+'/visit/'+ticket


def safe(path):
    return (path.startswith('/') and not path.startswith('//') and not urlsplit(path).netloc and
            not any(c in path for c in ('\\','\r','\n')) and not path.lower().startswith(('/runtime','/updates','/health','/preview/')))


def proxy(stand,port):
    class Gateway(BaseHTTPRequestHandler):
        def log_message(self,*args):pass

        def do_GET(self):
            if self.path=='/__ready':
                self.send_response(204)
                self.end_headers()
                return
            if self.path.startswith('/visit/'):
                with stand.lock:
                    entry=stand.tickets.get(self.path[7:])
                    if not entry or entry[1]<=time.monotonic():return self.send_error(404)
                    self.send_response(303)
                    self.send_header('Referrer-Policy','no-referrer')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Set-Cookie','__Host-rehearsal='+stand.cookie+'; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=1800')
                    self.send_header('Location',entry[0])
                    self.end_headers()
                    return
            self.forward()

        def do_POST(self):self.forward()

        def forward(self):
            try:
                cookie=SimpleCookie(self.headers.get('Cookie',''))
                key=cookie.get('__Host-rehearsal')
                if not key or not safe(self.path):return self.send_error(403)
                if self.command=='POST' and self.headers.get('Origin')!=stand.public:return self.send_error(403)
                size=int(self.headers.get('Content-Length',0))
                if not 0<=size<=12*1024*1024:return self.send_error(413)
                raw=self.rfile.read(size) if size else None
                headers={k:self.headers[k] for k in ('Accept','Content-Type','X-Requested-With','X-CSRF-Token') if k in self.headers}
                with stand.lock:
                    if not hmac.compare_digest(key.value,stand.cookie):return self.send_error(403)
                    code,fields,data=stand.request(self.command,self.path,raw,headers)
                self.send_response(code)
                self.send_header('Cache-Control','no-store')
                self.send_header('Referrer-Policy','no-referrer')
                self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; form-action 'self'; base-uri 'none'")
                self.send_header('Content-Type',fields.get('Content-Type','application/octet-stream'))
                if 'Location' in fields:
                    path=urlsplit(fields['Location'])
                    target=path.path+('?'+path.query if path.query else '')
                    if safe(target):self.send_header('Location',target)
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:self.send_error(502)
    return ThreadingHTTPServer(('127.0.0.1',port),Gateway)
