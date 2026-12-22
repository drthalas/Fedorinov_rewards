"""Private rehearsal of the shared Telegram workflow. Never load live service credentials."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import re
import time
import uuid
import zipfile

from . import sergey_bundle as bundle, sergey_intake as intake, sergey_mini_flow as flow
from . import sergey_miniapp as web, sergey_preview as preview, sergey_release as release
from .sergey_delivery import ROOT, DeliveryStore, DeliveryBlocked
from .sergey_preview_executor import DynamicPreviewAdapter
from .sergey_runtime import patch

BOT='dev_kavaler_bot'
MODE='ale537-mirror-v1'
ACTORS={'owner':22,'sergey':11}
ORIGIN='https://preview.invalid'
STATES=dict(queue='queue',working='working',review='review')
check=bundle.check


def initialize(s,bot_id,head,version):
    check(re.fullmatch('[a-f0-9]{40}',head) and re.fullmatch(r'\d+\.\d+\.\d+',version))
    identity=json.dumps([bot_id,ACTORS['sergey'],ACTORS['owner']])
    with s.transaction():
        if s.meta('identity'):
            check(s.meta('identity')==identity and s.meta('owner_preview_mode')==MODE)
            if not s.meta('bundle_release_lock'):s.set_meta('release_approval_policy',bundle.SINGLE_APPROVAL+':'+MODE)
            return
        s.set_meta('release_approval_policy',bundle.SINGLE_APPROVAL+':'+MODE)
        check(not s.db.execute('SELECT 1 FROM drafts').fetchone() and not s.meta('owner_preview_base'))
        for key,value in dict(identity=identity,owner_preview_only='1',mini_railway_only='1',
                owner_preview_owner=str(ACTORS['owner']),owner_preview_mode=MODE,sergey_admission='open',
                telegram_pilot_complete='local-only',telegram_release_enabled=MODE).items():
            s.set_meta(key,value)
        bundle.write(s,'owner_preview_base',dict(production_head=head,head=head,current_head=head,
            current_deployment='initial',composition=[version],
            released_preview=dict(head=head,number='initial',revision=0,deployment='initial')))


class Interface:
    def __init__(self,path,owner,bot_id,token,stand):
        self.path,self.owner,self.bot_id,self.stand=path,owner,bot_id,stand
        self.signature=hashlib.sha256(token.encode()).digest()

    def bound(self,path,owner,token):
        return (path==self.path and path.name=='mirror.sqlite3' and owner==self.owner
                and hmac.compare_digest(self.signature,hashlib.sha256(token.encode()).digest()))

    def actor(self,operator,role,s):
        if (operator!=self.owner or role not in ACTORS or s.meta('owner_preview_mode')!=MODE or
                json.loads(s.meta('identity','[]'))!=[self.bot_id,ACTORS['sergey'],ACTORS['owner']]):
            raise web.Rejected(403,'Доступ только для владельца тестового бота.')
        return ACTORS[role]

    def decorate(self,assets):
        html,mime=assets['index.html']
        label='Изолированный стенд · Linear и выпуск учебные'
        assets['index.html']=(html.replace(b'<html lang="ru">',f'<html lang="ru" data-mirror="{label}">'.encode()),mime)

    def action(self,s,user,p,reader):
        return self.screen(flow.mutate(s,user,p,release_reader=reader,build_check=self.stand.matches))

    def screen(self,result):
        # The isolated preview has its own origin. Never forward a production link.
        # snapshot() can return the very same object in task and tasks.
        # Convert each object once. Stand.link rejects already-issued external URLs.
        seen=set()
        for item in [result,result.get('task'),*result.get('tasks',[])]:
            if not item or id(item) in seen:continue
            seen.add(id(item))
            item.pop('url',None)
            if item.get('preview'):
                item['preview']=self.stand.link(item['preview'])
        if result.get('release_card',{}).get('execution'):
            result['text']='Учебный цикл. Проверка Windows и внешняя публикация моделируются. '+result.get('text','')
        if result.get('view',[None])[0]=='launch':
            result['text']='Учебный выпуск. Windows и публикация моделируются. Рабочий продукт не изменится.\n\n'+result['text']
        return result


class TestIssues:
    """SQLite-only Linear boundary. The existing worker still verifies the complete contract."""
    def __init__(self,s):
        check(s.meta('owner_preview_mode')==MODE)
        self.s=s

    def create(self,p):
        check(p.get('mini') and uuid.UUID(p['id']).version==4)
        with self.s.transaction():
            key='mirror_issue:'+p['id']
            old=bundle.read(self.s,key)
            if old:
                check(old['description']==p['description'])
                return old
            serial=int(self.s.meta('mirror_serial','0'))+1
            n='TEST-'+str(serial)
            labels=[dict(name='Telegram ALE-528',id=intake.LABEL_IDS['origin']),
                    dict(name=p['tier'],id=intake.LABEL_IDS[p['tier']])]
            if p.get('kind')=='bug':labels.append(dict(name='Bug',id=intake.BUG_LABEL_ID))
            item=dict(id=p['id'],identifier=n,title=p['title'],description=p['description'],
                      url='https://linear.app/drthalas/issue/'+n+'/mirror',team=dict(id=intake.TEAM_ID),
                      project=dict(id=intake.PROJECT_ID),parent=dict(id=intake.PARENT_ID),
                      creator=dict(id=intake.OWNER_LINEAR_ID),labels=dict(nodes=labels),
                      state=dict(id='queue',type='unstarted',name='Очередь'))
            bundle.write(self.s,key,item)
            self.s.set_meta('mirror_serial',str(serial))
            return item

    def call(self,query,variables):
        if 'children(' in query:
            nodes=[json.loads(r[0]) for r in self.s.db.execute("SELECT value FROM meta WHERE key GLOB 'mirror_issue:*'")]
            return dict(issue=dict(children=dict(nodes=nodes,pageInfo=dict(hasNextPage=False))))
        key='mirror_issue:'+variables['id']
        item=bundle.read(self.s,key)
        check(item and item['id']==variables['id'])
        if 'issueUpdate(' not in query:return dict(issue=item)
        if 's' in variables:
            code=variables['s']
            item['state']=dict(id=code,type='started',name={'review':'На проверке','working':'Разработка'}[code])
        if 't' in variables:item['title']=variables['t']
        if 'd' in variables:item['description']=variables['d']
        if 'add' in variables:
            tier=next(t for t in ('T1','T2','T3','T4') if intake.LABEL_IDS[t]==variables['add'])
            item['labels']['nodes']=[i for i in item['labels']['nodes'] if i['id']!=variables['remove']]+[dict(id=variables['add'],name=tier)]
        bundle.write(self.s,key,item)
        return dict(issueUpdate=dict(success=True))


class Notices:
    """Both virtual users deliver to the one real operator, with explicit test labels."""
    def __init__(self,bot,owner):
        self.bot,self.owner=bot,owner

    def call(self,method,payload):
        check(method=='sendMessage' and payload['chat_id'] in ACTORS.values())
        if not payload.get('text'):raise DeliveryBlocked('mirror_empty_message')
        role='Сергей' if payload['chat_id']==ACTORS['sergey'] else 'Александр'
        text=intake.safe_text(payload['text']).replace('на Railway','на тестовом стенде')
        return self.bot.call('sendMessage',dict(chat_id=self.owner,text=f'ТЕСТ · {role}\n{text[:3900]}',
                                                disable_web_page_preview=True))


def git(repo,*args,**kw):
    return bundle.git(*args,cwd=repo,**kw).decode().strip()


def repository(home,head):
    repo=home/'product.git'
    check(not repo.is_symlink() and re.fullmatch('[0-9a-f]{40}',head))
    if not repo.exists():
        git(home,'init','--bare','-q',str(repo))
    check(git(repo,'rev-parse','--is-bare-repository')=='true' and not git(repo,'remote'))
    if not git(repo,'branch','--list','baseline'):
        git(repo,'fetch','--no-tags','--depth=1',str(ROOT),head+':refs/heads/baseline')
        git(repo,'symbolic-ref','HEAD','refs/heads/baseline')
    check(git(repo,'rev-parse','baseline')==head)
    return repo


class LocalPreview(DynamicPreviewAdapter):
    def implement(self,job):
        work=self.source_folder
        repo=self.state.worker.repo
        p=self.pilot
        check(p['branch']=='preview/'+p['draft_id'] and re.fullmatch('[a-f0-9]{32}',p['draft_id']))
        if not work.exists():
            self.guard(job)
            git(repo,'clone','-q','--no-checkout','--no-local',str(repo),str(work))
            git(work,'config','core.hooksPath','/dev/null')
            git(work,'config','user.name','Telegram rehearsal')
            git(work,'config','user.email','mirror@local.invalid')
            git(work,'checkout','-q','-b',p['branch'],p['base_head'])
        check(git(work,'remote','get-url','origin')==str(repo)==git(work,'remote','get-url','--push','origin'))
        check(git(work,'rev-parse','--show-toplevel')==str(work.resolve()))
        return super().implement(job)

    def deploy(self,job):
        self.guard(job)
        body=json.loads(job['body'])
        head=body['source_head']
        w=self.state.worker
        check(git(w.repo,'rev-parse','refs/heads/'+self.pilot['branch'])==head)
        deployed=w.stand.deploy(head,self.pilot['issue_id'],self.pilot['revision'])
        self.state.operation(job['id'],'deployment','sent',dict(id=deployed['deployment']))
        return dict(deployment_id=deployed['deployment'])

    def verify(self,job):
        self.guard(job)
        body=json.loads(job['body'])
        self.state.worker.stand.verify(body['source_head'],body['deployment_id'],body['preview_path'])
        self.state.operation(job['id'],'verification','sent',dict(after=dict(
            source_head=body['source_head'],code_matches_manifest=True)))
        return dict(deployed_head=body['source_head'])

    def status(self):
        return dict(latestDeployment=dict(id=self.state.worker.stand.current()['deployment'],status='SUCCESS'))

    def http(self,path,authenticated=True):
        check(path=='/preview/identity')
        identity=self.state.worker.stand.current()
        return 200,json.dumps(dict(source_head=identity['head'],delivery_issue=identity['number'],
                                   contract_revision=identity['revision'])).encode()


class Worker(preview.PreviewWorker):
    def __init__(self,home,repo,cfg,stand,stop):
        from .sergey_steward import Steward
        self.home,self.repo,self.stand,self.stop=home,repo,stand,stop
        check(repo==home/'product.git' and not git(repo,'remote'))
        self.config=dict(mode_id=MODE,owner_id=ACTORS['owner'],intake_state=str(home/'mirror.sqlite3'),
            work_root=str(home/'tasks'),origin=ORIGIN,linear_states=STATES,
            **{k:cfg[k] for k in ('dependency_dir','playwright_module','test_python')})
        self.intake=intake.Store(Path(self.config['intake_state']))
        self.linear=TestIssues(self.intake)
        self.state=DeliveryStore(home/'operations.sqlite3')
        self.owner=uuid.uuid4().hex
        self.adapters={}
        self.next_poll=0
        self.steward=Steward(self.intake)
        self.simulation=Simulation(self)

    def verify_base(self,base,check_stand):
        check(git(self.repo,'rev-parse',base['production_head'])==base['production_head'])
        if check_stand:
            expected=bundle.identity(base,bundle.parts(self.intake,base))
            if expected['deployment']!='initial':
                check(self.stand.matches(expected),'bundle_preview_changed')

    def adapter(self,r):
        key=preview.job_id(r)
        if key not in self.adapters:
            check(re.fullmatch(r'TEST-[1-9][0-9]*',r['identifier']))
            body=json.loads(r['body'])
            pilot=dict(issue_id=r['identifier'],issue_uuid=r['issue_id'],draft_id=r['draft_id'],
                revision=r['revision'],contract_hash=r['contract_hash'],base_head=body['base_head'],
                tier=body['tier'],description=body['contract'],branch=body['branch'])
            cfg=dict(self.config,pilot=pilot,accepted_base_head=body.get('original_base') or body['base_head'])
            self.adapters[key]=LocalPreview(preview.Facade(self,r),cfg,{})
        return self.adapters[key]

    def composition(self,op):
        s=self.intake
        bundle.guard(s,op)
        base=op['base'].copy()
        self.verify_base(base,True)
        for item in op['original']:
            check(self.issue(preview.row(s,item['key']))['state']['id']=='review')
        tree,_=bundle.replay(self,op['items'],base['production_head'],repository=self.repo)
        if op['kind']=='archive':
            head=git(self.repo,'commit-tree',tree,'-p',base['production_head'],'-m','Rehearsal archive')
            git(self.repo,'update-ref','refs/heads/bundle/'+op['id'],head)
            bundle.guard(s,op)
            deployed=self.stand.deploy(head,bundle.BUNDLE,op['serial'])
            base.update(head=head,current_head=head,bundle_head=head,bundle_revision=op['serial'],
                        current_deployment=deployed['deployment'],pins=op['pins'],
                        composition=[base['composition'][0]]+[i['number'] for i in op['items']])
        else:
            check(op['kind'] in ('include','review_bundle'))
            check(git(self.repo,'rev-parse',base['head']+'^{tree}')==tree)
            if op['kind']=='review_bundle':
                facts=dict(tiers=[i['tier'] for i in op['items']],tree_matches=True,
                           revisions=[i['revision'] for i in op['items']])
                diff=git(self.repo,'diff','--no-ext-diff','-U1',base['production_head'],base['head'],'--','backend/app')
                self.steward.request(bundle.fingerprint([op,tree]),'bundle',facts,
                    {'composition.diff':intake.safe_text(diff[:80000]).encode()})
        check(self.stand.matches(bundle.identity(base,op['items'])))
        bundle.finish(s,op,base,ORIGIN+'/legacy?tab=about')

    def background(self):
        s=self.intake
        check(s.meta('owner_preview_mode')==s.meta('telegram_release_enabled')==MODE)
        s.set_meta('telegram_release_heartbeat',str(time.time()))
        if release.tick(self,self.simulation):return True
        op=bundle.read(s,'bundle_op')
        if op:
            if op.get('blocked'):return True
            try:self.composition(op)
            except Exception as exc:
                with s.transaction():
                    if bundle.read(s,'bundle_op')==op:
                        bundle.write(s,'bundle_op',dict(op,blocked=True) if op['kind']=='archive' else {})
                        s.set_meta('bundle_error','Не удалось сверить тестовую сборку. Состав сохранён.')
                        s.set_meta('bundle_error_number',op.get('number') or '')
                        s.event('mirror_bundle_error',type(exc).__name__)
            return True
        ready=''
        actor=bundle.release_actor(s,bundle.read(s,'bundle_hold'))
        if actor and not bundle.busy(s):
            try:ready=bundle.fingerprint(release.proposal(s,actor))
            except DeliveryBlocked:pass
        if ready!=s.meta('telegram_release_ready'):s.set_meta('telegram_release_ready',ready)
        return False


class Simulation:
    """Rehearsal receipts never leave this store. No Windows, GitHub or production adapters."""
    def __init__(self,worker):
        self.w=worker

    def documentation(self,run):
        from .sergey_candidate import editorial_options,editorial
        return editorial_options(editorial.accepted_plan(run['plan'],self.w.intake),
                                 read_git=lambda *args:bundle.git(*args,cwd=self.w.repo))

    def check(self,run):
        check(run['scope']==MODE and self.w.intake.meta('owner_preview_mode')==MODE)
        self.w.verify_base(run['plan']['base'],True)

    def reconcile(self,stage,run):
        record=self.w.state.operation('simulation:'+run['id'],stage)
        if record:
            check(record['body'].get('simulation')==MODE)
            return record['body']

    def execute(self,stage,run):
        self.check(run)
        w=self.w
        p=run['plan']
        head=p['base']['head']
        folder=w.home/'releases'/run['id']
        folder.mkdir(parents=True,exist_ok=True)
        archive=folder/'test-only.zip'
        result=dict(simulation=MODE)
        if stage=='package':
            # Real ZIP and content checks, confined to the rehearsal's local Git object store.
            git(w.repo,'archive','--format=zip','--output='+str(archive),head)
            with zipfile.ZipFile(archive) as z:
                check(z.testzip() is None)
                files={i.filename:hashlib.sha256(z.read(i)).hexdigest() for i in z.infolist() if not i.is_dir()}
            check(files and 'backend/app/main.py' in files)
            if run.get('editorial',{}).get('source')=='accepted-v1':
                from .sergey_candidate import edited_notes,editorial
                notes,_=edited_notes(editorial.accepted_plan(p,w.intake),run['editorial'],
                                     read_git=lambda *args:bundle.git(*args,cwd=w.repo))
                result['public_notes']=[n.rstrip('.') for n in notes]
            result.update(head=head,version=p['version'],files=files,
                          sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),size=archive.stat().st_size)
        elif stage in ('channel','windows','archive','manifest','publish','parity'):
            package=run['receipts']['package']
            digest=hashlib.sha256(archive.read_bytes()).hexdigest()
            check(digest==package['sha256'] and package['version']==p['version'] and package['head']==head)
            if stage=='channel':
                with zipfile.ZipFile(archive) as z:
                    check({i.filename:hashlib.sha256(z.read(i)).hexdigest() for i in z.infolist()
                           if not i.is_dir()}==package['files'])
            result.update(sha256=digest)
            if stage=='windows':
                manual=release.windows_mode(w.intake,run)=='manual'
                # Explicit simulation only, never evidence for a physical updater.
                result.update(package_head=head,previous=p['base']['composition'][0],version=p['version'],
                    binding=release.windows_binding(run),runtime='simulation',writers=True,backup=True,restart=True,
                    data=True,parity=True,ui=not manual,success=not manual,
                    cleanup=not manual or bool(run.get('manual_review')))
            if stage=='manifest':patch.atomic(folder/'test-only.json',dict(result,version=p['version']))
            if stage=='parity':check(json.loads((folder/'test-only.json').read_text())['sha256']==digest)
        elif stage.startswith('notify_'):
            role='sergey' if stage=='notify_primary' else 'owner'
            key='mirror-release:'+run['id']+':'+role
            notes=run['receipts']['package'].get('public_notes',[])
            detail=''.join(f'\n{n}. {line}.' for n,line in enumerate(notes[:8],1))
            w.intake.enqueue(key,'telegram',dict(chat_id=ACTORS[role],text='Учебный выпуск '+p['version']+' завершён. Публикации нет.'+detail))
            result['message_id']=key
        elif stage=='linear':
            with w.intake.transaction():
                for item in p['items']:
                    key='mirror_issue:'+item['issue']
                    issue=bundle.read(w.intake,key)
                    issue.update(state=dict(id='complete',type='completed',name='Тест завершён'))
                    bundle.write(w.intake,key,issue)
        else:check(stage in ('preflight','merge','tag','record'))
        w.state.operation('simulation:'+run['id'],stage,'done',result)
        return result
