"""Fixed focused-check harness; product writes/browser actions are isolated to synthetic TEMP."""
import argparse
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


BIO_PAGE='/data-maintenance/enrichment/biographies'
BIO_TEMPLATE='backend/app/templates/biography_enrichment.html'


def read_only_page(plan):
    """Only allow this maintenance screen as a passive text check on TEMP."""
    return (plan.get('browser_path')==BIO_PAGE and plan.get('tier')=='T1'
            and plan.get('browser_actions')==[] and bool(plan.get('expect_text','').strip())
            and {e['path'] for e in plan.get('edits',[])}=={BIO_TEMPLATE})


def validate_route(plan):
    route=plan['browser_path']
    if read_only_page(plan):return
    if (not route.startswith('/') or route.startswith('//') or '\\' in route
            or any(x in route.lower() for x in ('updat','enrichment','import','delete','recovery'))):
        raise RuntimeError('unsafe_browser_route')


def main():
    p=argparse.ArgumentParser();p.add_argument('--tier',default='T2');p.add_argument('--worktree',type=Path,required=True);p.add_argument('--plan',type=Path,required=True);p.add_argument('--node-module',required=True);p.add_argument('--dependency-dir',default='');a=p.parse_args();plan=json.loads(a.plan.read_text());work=a.worktree.resolve()
    if a.dependency_dir:sys.path.insert(0,a.dependency_dir)
    with tempfile.TemporaryDirectory(prefix='owner-preview-focus-') as temp:
        root=Path(temp);env={k:v for k,v in os.environ.items() if not any(x in k.upper() for x in ['TOKEN','API_KEY','TELEGRAM','LINEAR','SERGEY_','REWARDS_','UPDATE_'])}
        env.update(REWARDS_DATA_DIR=str(root),REWARDS_DB_PATH=str(root/'database.sqlite'),APP_INSTALL_DIR=str(root),APP_RUNTIME_DIR=str(root/'runtime'),UPDATE_CHECK_ENABLED='false',WRITE_MODE='true',READ_ONLY='false',HTTP_PROXY='http://127.0.0.1:9',HTTPS_PROXY='http://127.0.0.1:9',NO_PROXY='127.0.0.1,localhost')
        if a.dependency_dir:env['PYTHONPATH']=a.dependency_dir
        for test in plan['tests']:subprocess.run([sys.executable,'-m','unittest',test,'-q'],cwd=work,env=env,check=True,timeout=60)
        if a.tier in ('T3','T4'):
            subprocess.run([sys.executable,'-m','unittest','discover','-s','tests','-q'],cwd=work,env=env,check=True,timeout=900)
        if not plan['browser_path']:return
        validate_route(plan)
        passive=read_only_page(plan)
        if passive:env.update(WRITE_MODE='false',READ_ONLY='true')
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        startup=root/'server.py'
        startup.write_text('''import os,sys,sqlite3,base64
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from tests.test_person_detail_return import PersonDetailReturnTests
fixture=PersonDetailReturnTests();fixture.setUp()
r=fixture.root
for n in ['Source','SourceMark','default','GuideImages']:(r/n).mkdir(exist_ok=True)
(r/'default/nofoto.jpg').write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6VwAAAABJRU5ErkJggg=='))
with sqlite3.connect(fixture.db_path) as db:
 db.execute('CREATE TABLE IF NOT EXISTS guide_lev_4(id integer primary key, idl integer, name text)')
 db.execute('CREATE TABLE IF NOT EXISTS mark(id integer primary key,name text)')
os.environ['UPDATE_CHECK_ENABLED']='false'
import uvicorn
uvicorn.run('backend.app.main:app',host='127.0.0.1',port=int(sys.argv[2]),log_level='error')
''')
        log=(root/'server.log').open('w');server=subprocess.Popen([sys.executable,str(startup),str(work),str(port)],cwd=work,env=env,stdout=log,stderr=log)
        try:
            for _ in range(100):
                if server.poll() is not None:raise RuntimeError('temp_browser_runtime_failed')
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=1) as response:
                        if response.status==200:break
                except Exception:time.sleep(.1)
            else:raise RuntimeError('temp_runtime_timeout')
            node=root/'browser.cjs';node.write_text('''const fs=require('fs'); const {chromium}=require(process.argv[2]);
(async()=>{const plan=JSON.parse(fs.readFileSync(process.argv[3]));const origin=process.argv[4];const browser=await chromium.launch({channel:'chrome',headless:true});
try {
const passive=process.argv[6]==='read-only';
const context=await browser.newContext({serviceWorkers:'block'});
await context.route('**/*',r=>{
 const request=r.request(),url=new URL(request.url());
 if(url.origin!==origin)return r.abort();
 if(passive && (request.method()!=='GET'||(!['/data-maintenance',plan.browser_path].includes(url.pathname)&&!url.pathname.startsWith('/static/'))))return r.abort();
 return r.continue();
});
const page=await context.newPage();
function checkResponse(response){
 if(!response||!response.ok())throw Error(response?.status()===404?'preview_page_missing':'preview_page_failed');
}
if(passive){
 checkResponse(await page.goto(origin+'/data-maintenance?menu=1'));
 const link=page.getByRole('link',{name:'Наполнение данных',exact:true});
 if(await link.getAttribute('href')!==plan.browser_path)throw Error('preview_menu_mismatch');
 const [response]=await Promise.all([page.waitForNavigation(),link.click()]);
 checkResponse(response);
 if(new URL(page.url()).pathname!==plan.browser_path)throw Error('preview_menu_mismatch');
}else checkResponse(await page.goto(origin+plan.browser_path));
for(const step of plan.browser_actions){if(!['link','button','textbox','searchbox'].includes(step.role))throw Error('Invalid role');const target=page.getByRole(step.role,{name:step.name,exact:true});
if(step.action==='fill'){await target.fill(step.value);}else if(step.action==='click'){const href=await target.getAttribute('href');if(href&&new URL(href,origin).origin!==origin)throw Error('External navigation forbidden');await target.click();}else throw Error('Invalid action');}
async function verify(){
 if(plan.expect_text){
  // A mode label can also occur in the hidden header and in the adjacent value.
  const term=(plan.edits||[]).some(edit=>edit.new.trim()==='<dt>'+plan.expect_text+'</dt>');
  const target=term ? page.locator('dt').and(page.getByText(plan.expect_text,{exact:true}))
                    : page.getByText(plan.expect_text,{exact:false});
  await target.filter({visible:true}).first().waitFor({state:'visible',timeout:10000});
 }
 if(plan.absent_text && await page.getByText(plan.absent_text,{exact:!passive}).count())throw Error('Removed element still present');
 if(process.argv[5]==='ALE-551' && await page.locator('dt').filter({hasText:/^commit$/i}).count())throw Error('Commit still present');
}
await verify();
if(!plan.browser_actions.length){checkResponse(await page.reload());await verify();}
console.log('Focused TEMP browser PASS');}
finally {await browser.close();}})().catch(e=>{
 console.error(['preview_page_missing','preview_page_failed','preview_menu_mismatch'].includes(e.message)?e.message:'preview_browser_failed');
 process.exitCode=1;
});''')
            subprocess.run(['node',str(node),a.node_module,str(a.plan),f'http://127.0.0.1:{port}',work.parent.name,
                            'read-only' if passive else 'normal'],cwd=work,env=env,check=True,timeout=70)
        finally:
            server.terminate()
            try:server.wait(timeout=5)
            except subprocess.TimeoutExpired:server.kill();server.wait()
            log.close()

if __name__=='__main__':main()
