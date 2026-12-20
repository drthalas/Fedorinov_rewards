"""Run product checks on a disposable snapshot. No Railway or release credentials."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BIO_PAGE='/data-maintenance/enrichment/biographies'
BIO_TEMPLATE='backend/app/templates/biography_enrichment.html'
ACTIONS={'click','fill','check','uncheck','select','upload'}
ROLES={'link','button','textbox','searchbox','checkbox','radio','combobox','option','tab','menuitem','switch','file'}
FIXTURES={'persons.xlsx','portrait.jpg'}
BLOCKED=('/updates/apply','/legacy/about/workspace','/runtime/')
BROWSER=Path(__file__).with_name('sergey_preview_browser.cjs')


def validate_route(plan):
    route=plan['browser_path']
    try:parsed=urllib.parse.urlsplit(route)
    except ValueError:raise RuntimeError('unsafe_browser_route') from None
    path=urllib.parse.unquote(parsed.path)
    if (not route.startswith('/') or route.startswith('//') or parsed.netloc or parsed.scheme or path.startswith('//')
            or '\\' in path or '%' in path or '..' in path.split('/') or any(ord(c)<32 for c in route+path)
            or path.lower().startswith(BLOCKED) or path.lower().rstrip('/').endswith('/open-folder')):
        raise RuntimeError('unsafe_browser_route')
    actions=plan.get('browser_actions',[])
    if not isinstance(actions,list) or len(actions)>16:raise RuntimeError('unsafe_browser_action')
    for step in actions:
        if (not isinstance(step,dict) or not all(isinstance(step.get(k),str) for k in ('action','role','name','value'))
                or step['action'] not in ACTIONS or step['role'] not in ROLES or not step['name'].strip()
                or (step['action']=='upload')!=(step['role']=='file')
                or (step['action']=='upload' and step['value'] not in FIXTURES)):
            raise RuntimeError('unsafe_browser_action')


def temp_env(root,dependency_dir):
    env=dict(PATH=os.environ['PATH'],LANG='en_US.UTF-8',HOME=str(root),TMPDIR=str(root),
             TMP=str(root),TEMP=str(root),PYTHONDONTWRITEBYTECODE='1',PYTHONNOUSERSITE='1',
             REWARDS_DATA_DIR=str(root/'profile'),REWARDS_DB_PATH=str(root/'profile/database/MyDatabase.sqlite'),
             REWARDS_AUDIT_LOG=str(root/'audit.log'),APP_INSTALL_DIR=str(root/'install'),
             APP_RUNTIME_DIR=str(root/'runtime'),UPDATE_CHECK_ENABLED='false',UPDATE_MANIFEST_URL='',
             HTTP_PROXY='http://127.0.0.1:9',HTTPS_PROXY='http://127.0.0.1:9',NO_PROXY='127.0.0.1,localhost',
             WRITE_MODE='true',READ_ONLY='false')
    if dependency_dir:
        deps=Path(dependency_dir).resolve()
        test_deps=deps.parent/'preview-test-deps'
        env['PYTHONPATH']=os.pathsep.join(str(x) for x in (test_deps,deps) if x.is_dir())
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD']='1'
    return env


def snapshot(work,dest,plan):
    # Only versioned product files plus reviewed new files. No ignored .env, live
    # profiles, Git metadata, sibling worktrees or deployment configuration.
    names=set(subprocess.check_output(['git','ls-files','-z'],cwd=work).decode().split('\0'))
    names.update(edit['path'] for edit in plan.get('edits',[]))
    for name in sorted(names):
        if not name or name.startswith('data/') or Path(name).name=='.env':continue
        src=work/name
        if Path(name).is_absolute() or '..' in Path(name).parts or '.git' in Path(name).parts or not src.is_file() or src.is_symlink() or src.resolve()!=src or not src.is_relative_to(work):
            raise RuntimeError('preview_snapshot_invalid')
        target=dest/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(src,target)


def base_snapshot(work,dest,base):
    # Rebuild the entire parent tree, also when replaying several committed tasks.
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['git','archive','--format=tar',base],cwd=work,stdout=archive,check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as product:
            for item in product:
                path=Path(item.name)
                if item.isdir() or item.name.startswith('data/') or path.name=='.env':continue
                if path.is_absolute() or '..' in path.parts or '.git' in path.parts or not item.isfile():
                    raise RuntimeError('preview_snapshot_invalid')
                target=dest/path
                target.parent.mkdir(parents=True,exist_ok=True)
                with product.extractfile(item) as src,target.open('wb') as out:
                    shutil.copyfileobj(src,out)


def sandbox(root,env,port=None,source=None):
    if sys.platform!='darwin' or not Path('/usr/bin/sandbox-exec').exists():
        raise RuntimeError('preview_sandbox_unavailable')
    allowed={root,Path(sys.prefix).resolve()}
    if source:allowed.add(source)
    if env.get('PYTHONPATH'):allowed.update(Path(x) for x in env['PYTHONPATH'].split(os.pathsep))
    exceptions=' '.join('(require-not (subpath '+json.dumps(str(p))+'))' for p in allowed)
    profile=f'''(version 1)
(allow default)
(deny file-read-data (require-all (require-any (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp") (subpath "/private/var/folders")) {exceptions}))
(deny file-write* (require-all (require-not (subpath {json.dumps(str(root))})) (require-not (literal "/dev/null"))))
(deny network*)
'''
    if port:
        profile+=f'(allow network-bind network-inbound (local ip "localhost:{port}"))\n'
    return ['/usr/bin/sandbox-exec','-p',profile,sys.executable,'-B']


def failure_signature(text,root):
    text=text.replace(str(root),'TEMP')
    text=re.sub(r'\btmp[a-z0-9_]{8}\b','TEMP',text)
    # unittest assertIn prints the entire dynamic HTML / JSON response, including
    # timestamps and generated tokens. Retain the expected value and traceback.
    text=re.sub(r"(?m)^(E\s+AssertionError: .{1,300}? not found in )(?:'<!doctype html>|'\{\"confirmed\":).*$",r'\1<response>',text)
    return hashlib.sha256(text.encode()).hexdigest()


def test_report(work,root,dependency_dir,paths,timeout):
    report=root/'results.xml'
    env=temp_env(root,dependency_dir)
    proc=subprocess.run([*sandbox(root,env),'-m','pytest','-q','--tb=short','--disable-warnings',
                         '--junitxml',str(report),*paths],cwd=work,env=env,capture_output=True,timeout=timeout)
    if proc.returncode not in (0,1) or not report.is_file():raise RuntimeError('preview_suite_failed')
    cases={}
    for entry in ET.parse(report).iter('testcase'):
        name=entry.get('classname','')+'.'+entry.get('name','')
        status='passed'
        for node in entry:
            if node.tag=='skipped':status='skipped'
            if node.tag in ('error','failure'):
                status=node.tag+':'+failure_signature(node.text or '',root)
        if name in cases:raise RuntimeError('preview_suite_failed')
        cases[name]=status
    if not cases or not any(x=='passed' for x in cases.values()):raise RuntimeError('preview_suite_failed')
    if proc.returncode and not failures(cases):raise RuntimeError('preview_suite_failed')
    return cases


def failures(cases):
    return {k:v for k,v in cases.items() if v not in ('passed','skipped')}


def compare(current,baseline):
    # A missing test, new skip or changed failure is never a clean baseline.
    if current.keys()!=baseline.keys():raise RuntimeError('preview_suite_changed')
    for test,status in current.items():
        if status!='passed' and status!=baseline[test]:raise RuntimeError('preview_regression')


def tests(work,original,root,dependency_dir,plan,tier,base):
    selected=[]
    for test in plan['tests']:
        if not re.fullmatch(r'tests\.test_\w+',test):raise RuntimeError('focused_test_missing')
        path=test.replace('.','/')+'.py'
        if not (work/path).is_file():raise RuntimeError('focused_test_missing')
        selected.append(path)
    full=tier in ('T3','T4')
    if not selected and not full:return {}
    paths=['tests'] if full else selected
    timeout=900 if full else 180
    current=test_report(work,root,dependency_dir,paths,timeout)
    issues=failures(current)
    for selected_test in plan['tests']:
        if not any(status=='passed' and name.startswith(selected_test+'.') for name,status in current.items()):
            raise RuntimeError('preview_suite_failed')
    if issues or "skipped" in current.values():
        # Compare with the exact base of the staged edits, never a previous unrelated release.
        with tempfile.TemporaryDirectory() as tmp:
            baseline=Path(tmp).resolve()
            source=baseline/'product'
            base_snapshot(original,source,base)
            compare(current,test_report(source,baseline,dependency_dir,paths,timeout))
    return dict(tests=len(current),baseline_failures=len(issues),baseline_cases=sorted(issues),
                passed=list(current.values()).count('passed'),skipped=list(current.values()).count('skipped'))


def browser(work,env,root,plan,module,number):
    validate_route(plan)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    env=dict(env,APP_PORT=str(port))
    startup=root/'server.py'
    startup.write_text('''import sys,sqlite3,urllib.parse
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from tests.test_ale546_workspace import create_fixture
from tests.test_ale475_person_import import xlsx,row
from backend.app.config import get_base_settings
from backend.app.main import app
from backend.app.services import workspace
import uvicorn
cfg=get_base_settings()
r=cfg.rewards_data_dir
db=create_fixture(r,'Альфа','navy',count=2)
for n in ['SourceMark','default','GuideImages']:(r/n).mkdir(exist_ok=True)
(r/'default/nofoto.jpg').write_bytes((r/'Source/portrait-1.jpg').read_bytes())
with sqlite3.connect(db) as con:
 con.execute("ALTER TABLE person ADD COLUMN biography TEXT")
 con.execute("INSERT INTO guide(id,name) VALUES (10,'Красноармеец')")
 con.execute("INSERT INTO guide_lev_3 VALUES (4,1,'Тестовый орден')")
 for ident in (1,2):
  directory=r/'Source'/str(ident)
  (directory/str(ident)).mkdir(parents=True)
  (r/'Source'/f'portrait-{ident}.jpg').rename(directory/'portrait.jpg')
  (r/'Source'/f'medal-{ident}.jpg').rename(directory/str(ident)/'medal.jpg')
  con.execute('UPDATE person SET main_foto=? WHERE id=?',(f'Source/{ident}/portrait.jpg',ident))
  con.execute('UPDATE rewards SET front_foto=? WHERE id=?',(f'Source/{ident}/{ident}/medal.jpg',ident))
(root:=r.parent).joinpath('persons.xlsx').write_bytes(xlsx([row(777,surname='Пробный')]))
assert cfg.rewards_db_path.resolve()==db.resolve() and db.resolve().is_relative_to(root.resolve())
assert not cfg.update_check_enabled and cfg.app_install_dir.resolve().is_relative_to(root.resolve())
workspace.current=workspace.Workspace(cfg)
async def local(scope,receive,send):
 if scope['type']=='http':
  path=scope['path'].lower()
  if path.startswith(('/updates/apply','/runtime/','/legacy/about/workspace')) or path.rstrip('/').endswith('/open-folder'):
   from starlette.responses import Response
   return await Response(status_code=403)(scope,receive,send)
 async def safe_send(message):
  if message['type']=='http.response.start':
   location=dict(message['headers']).get(b'location',b'').decode('latin1')
   url=urllib.parse.urlsplit(location)
   if (url.scheme and url.scheme!='http') or (url.netloc and url.netloc!='127.0.0.1:'+str(cfg.app_port)) or chr(92) in location or location.startswith('//'):
    raise RuntimeError('preview_isolation_failed')
  await send(message)
 await app(scope,receive,safe_send)
uvicorn.run(local,host='127.0.0.1',port=cfg.app_port,log_level='error',access_log=False)
''')
    origin=f'http://127.0.0.1:{port}'
    logpath=root/'server.log'
    with logpath.open('w') as log:
        proc=subprocess.Popen([*sandbox(root,env,port,work),str(startup)],cwd=work,env=env,stdout=log,stderr=log)
        try:
            for _ in range(120):
                if proc.poll() is not None:raise RuntimeError('temp_browser_runtime_failed')
                try:
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(origin+'/health',timeout=1) as response:
                        health=json.load(response)
                    break
                except OSError:time.sleep(.1)
            else:raise RuntimeError('temp_runtime_timeout')
            if (health.get('status')!='ok' or Path(health['data_dir']).resolve()!=root/'profile'
                    or not health['db_readable'] or not health['source_exists'] or not health['source_mark_exists']
                    or not health['write_mode'] or health['read_only'] or proc.poll() is not None):
                raise RuntimeError('preview_isolation_failed')
            payload=dict(plan,blocked=BLOCKED,number=number,origin=origin,
                         fixtures={'persons.xlsx':str(root/'persons.xlsx'),'portrait.jpg':str(root/'profile/Source/1/portrait.jpg')})
            result=subprocess.run(['node',str(BROWSER),module],input=json.dumps(payload),text=True,
                                  cwd=root,env=env,capture_output=True,timeout=150)
            if result.returncode:
                error=result.stderr.strip().splitlines()[-1:] or ['preview_browser_failed']
                raise RuntimeError(error[0] if re.fullmatch('preview_[a-z_]+',error[0]) else 'preview_browser_failed')
            with sqlite3.connect((root/'profile/database/MyDatabase.sqlite').as_uri()+'?mode=ro',uri=True) as db:
                if db.execute('pragma quick_check').fetchall()!=[('ok',)]:raise RuntimeError('preview_database_failed')
                count=db.execute('SELECT count(*) FROM person').fetchone()[0]
            return dict(json.loads(result.stdout),people_after=count)
        finally:
            proc.terminate()
            try:proc.wait(timeout=5)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--tier',choices=['T1','T2','T3','T4'],required=True)
    p.add_argument('--worktree',type=Path,required=True)
    p.add_argument('--plan',type=Path,required=True)
    p.add_argument('--node-module',required=True)
    p.add_argument('--dependency-dir',default='')
    p.add_argument('--base')
    a=p.parse_args()
    plan=json.loads(a.plan.read_text())
    work=a.worktree.resolve()
    with tempfile.TemporaryDirectory(prefix='owner-preview-focus-') as temp:
        root=Path(temp).resolve()
        source=root/'product'
        snapshot(work,source,plan)
        base=a.base or subprocess.check_output(['git','rev-parse','HEAD'],cwd=work,text=True).strip()
        if not re.fullmatch('[a-f0-9]{40}',base):raise RuntimeError('preview_snapshot_invalid')
        summary=tests(source,work,root,a.dependency_dir,plan,a.tier,base)
        if not plan['browser_path']:
            print(json.dumps(summary))
            return
    # No suite can alter the code, browser profile or database of another run.
    with tempfile.TemporaryDirectory(prefix='owner-preview-browser-') as temp:
        root=Path(temp).resolve()
        source=root/'product'
        snapshot(work,source,plan)
        for attempt in range(2):
            with tempfile.TemporaryDirectory(dir=root) as run:
                folder=Path(run)
                try:
                    result=browser(source,temp_env(folder,a.dependency_dir),folder,plan,a.node_module,work.parent.name)
                    print(json.dumps(dict(result,**summary)),flush=True)
                    return
                except RuntimeError as error:
                    if attempt or str(error) not in ('preview_browser_timeout','temp_runtime_timeout'):raise


if __name__=='__main__':
    try:main()
    except subprocess.TimeoutExpired:raise RuntimeError('preview_checks_timeout') from None
