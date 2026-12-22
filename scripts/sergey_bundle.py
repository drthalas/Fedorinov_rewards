"""One cumulative preview. Archives change the product tree, never the acceptance ledger."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid
from urllib.error import URLError

try:
    from . import sergey_policy as policy
    from .sergey_delivery import ROOT, DeliveryBlocked, contract_hash, private_json
except ImportError:
    import sergey_policy as policy
    from sergey_delivery import ROOT, DeliveryBlocked, contract_hash, private_json

PRODUCT = 'af5783809e67b73232c1fef277a98ccf7cf83594'
FIRST = '1b7f7d68f0b3a90f206d0dc3cda8faaa0557956e'
OLD = 'bf0a389f222cc1710e241f34fe546b395a933b9a'
BUNDLE = 'ALE-528-bundle'


def check(ok, reason='bundle_changed'):
    if not ok:
        raise DeliveryBlocked(reason)


def read(s, key):
    return json.loads(s.meta(key) or '{}')


def write(s, key, value):
    s.set_meta(key, json.dumps(value, sort_keys=True) if value else '')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def reserved(s):
    # bundle_hold is a saved selection, not an exclusive lease. Only an
    # operation in progress or an actual release execution owns the stand.
    return bool(s.meta('bundle_op') or s.meta('bundle_release_lock') or s.meta('tier_operation'))


def busy(s):
    return bool(s.db.execute('SELECT 1 FROM preview_queue WHERE active=1').fetchone())


def parts(s, base):
    numbers = base['composition'][1:]
    rows = {r['identifier']: dict(r) for r in s.db.execute("SELECT * FROM preview_queue WHERE stage='accepted'")
            if not s.meta('archive:'+r['draft_id']) and not s.meta('released:'+r['draft_id'])}
    check(len(set(numbers)) == len(numbers) and set(numbers) == set(rows))
    result = []
    for n in numbers:
        r = rows[n]
        b = json.loads(r['body'])
        rev = base.get('pins', {}).get(n, r['revision'])
        if rev == r['revision']:
            h = dict(b, head=b['source_head'], contract_hash=r['contract_hash'],
                     contract_revision=r['contract_revision'], revision=rev)
            check(h['head'] == b['deployed_head'] and b['verified_revision'] == rev)
        else:
            h = next((h for h in b['history'] if h['revision'] == rev), None)
            check(h and n == 'ALE-549' and rev == 1 and h['head'] == 'a75551a9bd6009f3b68a61ab6a693a4735b76290')
        req = h['acceptance_request']
        check(h['accepted_at'] and h['railway_only_acceptance'] and req['preview_revision'] == rev
              and req['deployment_id'] == h['deployment_id'] and req['head'] == h['head']
              and policy.valid_acceptance(s,r['user_id'],req,r['draft_id'],h['contract_hash'])
              and h['validated']['hash'] == h['contract_hash'] == contract_hash(h['contract'])
              and h['validated']['revision'] == h['contract_revision']
              and policy.role(s,r['user_id']) and b['mode'] == s.meta('owner_preview_mode')
              and not any(b.get(k) for k in ('published','candidate','production','release_requested')))
        result.append(dict(number=n, key=r['draft_id'], user=r['user_id'], revision=rev,
                           issue=r['issue_id'], head=h['head'], deployment=h['deployment_id'],
                           tier=max(b['tier'], b.get('actual_tier','')), title=h['contract'].splitlines()[2],
                           hash=h['contract_hash'], receipt=fingerprint(req), current=r['contract_hash'],
                           **({'category_event':b['category_event']} if b.get('category_event') else {})))
    return result


SINGLE_APPROVAL='owner-release-v1'


def single_approval(s):
    # Enable only for a separately verified scope, never by reinterpreting a legacy review.
    scope=s.meta('telegram_release_enabled')
    return bool(scope and s.meta('release_approval_policy')==SINGLE_APPROVAL+':'+scope)


def owner_release(s,items):
    return single_approval(s) and any(i['tier'] in ('T3','T4') for i in items)


def release_actor(s,hold):
    review=hold.get('reviewed') or {}
    if review.get('policy')==SINGLE_APPROVAL:return int(s.meta('owner_preview_owner'))
    return review.get('user')


def approval(s,item):
    if single_approval(s):return 'not_required'
    if item['tier'] not in ('T3','T4') or policy.role(s,item['user'])!='sergey':
        return 'not_required'
    receipt=read(s,'inclusion:'+fingerprint(item))
    if receipt.get('status')=='approved' and policy.role(s,receipt.get('actor'))!='owner':
        return 'missing'
    return receipt.get('status','missing')


def permitted(s, user, items):
    role = policy.role(s, user)
    return role == 'owner' or (role == 'sergey' and bool(items) and all(
        policy.can_act(s,user,i['user']) and i['tier'] in policy.TIERS for i in items))


def can_include(s,item):
    return approval(s,item) in ('not_required','approved')


def can_review(s,user,items):
    return (permitted(s,user,items) and all(can_include(s,i) for i in items)
            and (single_approval(s) or policy.role(s,user)=='owner' or max(i['tier'] for i in items)<='T2'))


def identity(base, items):
    if not items and base.get('released_preview'):
        return base['released_preview']
    if base.get('bundle_head') == base['head']:
        number, revision = BUNDLE, base['bundle_revision']
    else:
        check(items and items[-1]['head'] == base['head'] and items[-1]['deployment'] == base['current_deployment'])
        number, revision = items[-1]['number'], items[-1]['revision']
    return dict(number=number, revision=revision, head=base['head'], deployment=base['current_deployment'])


def carry_decisions(hold, previous, current):
    """Keep inclusion intent only for unchanged, individually accepted revisions."""
    unchanged={i['number'] for i in current if i in previous}
    return {n:receipt for n,receipt in hold.get('decisions',{}).items() if n in unchanged}


def extend(s, row):
    """Start a new preview inside the queue transaction, retaining the old review as history only."""
    hold=read(s,'bundle_hold')
    if not hold:return
    check(not reserved(s))
    if hold.get('editing'):
        check(hold['editing']==row['draft_id'])
        return
    base=read(s,'owner_preview_base')
    original=parts(s,base)
    check(base['head']==base['current_head'] and hold['stamp']==fingerprint([base,original]))
    write(s,'bundle_previous:'+hold['operation'],hold)
    hold.pop('reviewed',None)
    hold.update(editing=row['draft_id'],previous_base=base,previous_items=original)
    hold.get('decisions',{}).pop(row['identifier'],None)
    write(s,'bundle_hold',hold)
    s.event('bundle_reopened',row['identifier'])


def accept_extension(s,row,base,preview):
    """Called atomically with preview acceptance. Never carry the overall review."""
    hold=read(s,'bundle_hold')
    if not hold:return
    check(not reserved(s) and hold.get('editing')==row['draft_id'] and preview)
    old,previous=hold['previous_base'],hold['previous_items']
    check(hold['stamp']==fingerprint([old,previous]) and base['production_head']==old['production_head'])
    items=parts(s,base)
    check(base['composition']==list(dict.fromkeys(old['composition']+[row['identifier']])))
    check([i for i in previous if i['number']!=row['identifier']]==
          [i for i in items if i['number']!=row['identifier']])
    decisions=carry_decisions(hold,previous,items)
    write(s,'bundle_hold',dict(stamp=fingerprint([base,items]),preview=preview,at=time.time(),
                               operation=uuid.uuid4().hex,decisions=decisions))
    s.set_meta('bundle_error','')
    s.set_meta('bundle_error_number','')


def cancel_extension(s,row):
    hold=read(s,'bundle_hold')
    if hold.get('editing')!=row['draft_id']:return
    if read(s,'owner_preview_base')!=hold['previous_base']:
        return  # the deployed tree needs reconciliation before any further changes
    hold.pop('editing')
    hold.pop('previous_items')
    hold.pop('previous_base')
    write(s,'bundle_hold',hold)


def accepted_items(s,base):
    """Only accepted revisions. An item back in development loses its old eligibility."""
    active=s.db.execute('SELECT identifier FROM preview_queue WHERE active=1').fetchone()
    if not active:
        check(base['head']==base['current_head'])
        return parts(s,base)
    version,*numbers=base['composition']
    return parts(s,dict(base,composition=[version]+[n for n in numbers if n!=active[0]]))


def selection(s,base,items,hold):
    """An early selection binds one acceptance, not the changing Railway deployment."""
    decisions=dict(hold.get('decisions',{}))
    picks=read(s,'bundle_choices')
    for item in items:
        n=item['number']
        pick=picks.get(n)
        if not pick or not can_include(s,item):continue
        role=policy.role(s,pick.get('user'))
        if (role=='owner' or (role=='sergey' and policy.can_act(s,pick['user'],item['user']))) and (
                pick.get('stamp')==fingerprint([base['production_head'],item])):
            decisions.setdefault(n,pick)
    return decisions


def select_accepted(s,user,number):
    """Save intent in the Mini App transaction. Do not start a worker operation."""
    view=inspect(s,user)
    check(view.get('planning') and not reserved(s) and not view.get('reviewed'))
    check(s.meta('owner_preview_only')==s.meta('mini_railway_only')=='1')
    check(any(i['number']==number and not i['included'] for i in view['items']))
    base=read(s,'owner_preview_base')
    item=next((i for i in accepted_items(s,base) if i['number']==number),None)
    role=policy.role(s,user)
    check(item and can_include(s,item) and
          (role=='owner' or (role=='sergey' and policy.can_act(s,user,item['user']))))
    picks=read(s,'bundle_choices')
    picks[number]=dict(user=user,at=time.time(),operation=uuid.uuid4().hex,
                       stamp=fingerprint([base['production_head'],item]))
    write(s,'bundle_choices',picks)
    s.set_meta('telegram_release_ready','')
    s.event('bundle_selected',number+' '+picks[number]['operation'])
    return picks[number]


def inspect(s, user):
    base = read(s,'owner_preview_base')
    op, hold = read(s,'bundle_op'), read(s,'bundle_hold')
    result = dict(items=[], commands=[], version=fingerprint([base,op,hold]), text='')
    if s.meta('tier_operation'):
        result['text']='Сверяем категорию задачи с Linear.'
        return result
    if op.get('blocked'):
        result['text']='Не удалось подтвердить обновление стенда. Архив и состав сохранены без изменений. Требуется сверка.'
        if policy.role(s,user)=='owner':
            result['commands']=[('Повторить сверку','reconcile')]
        return result
    if s.meta('bundle_release_lock'):
        result['text']='Идёт выпуск релиза. Новые задачи ждут в очереди.'
        return result
    active=s.db.execute('SELECT * FROM preview_queue WHERE active=1').fetchone()
    if not base.get('production_head'):
        result['text']='Подготовка общего стенда ещё не завершена.'
        return result
    try:
        if hold.get('editing'):
            check(active and active['draft_id']==hold['editing'])
            previous=hold['previous_base']
            check(base['head']==previous['head'] and base['composition']==previous['composition'])
            stamp=fingerprint([previous,hold['previous_items']])
            items=accepted_items(s,base)
            check(items==[i for i in hold['previous_items'] if i['key']!=active['draft_id']])
        elif active:
            check(not hold)
            items=accepted_items(s,base)
            stamp=fingerprint([base,items])
        else:
            items = parts(s,base)
            check(base['head']==base['current_head'] or
                  (not items and base.get('released_preview',{}).get('head')==base['current_head']))
            identity(base,items)
            stamp=fingerprint([base,items])
        check(not hold or hold['stamp']==stamp)
    except (KeyError,DeliveryBlocked,IndexError,TypeError):
        result['text']='Данные стенда изменились. Сначала нужна сверка.'
        return result
    decisions=selection(s,base,items,hold)
    result.update(version=fingerprint([stamp,hold,op,decisions,[approval(s,i) for i in items],s.meta('bundle_error'),s.meta('bundle_error_number')]),
                  release=base['composition'][0])
    if not items:
        result['text']='Принятых изменений пока нет.'
        return result
    partial=not permitted(s,user,items)
    if partial:
        items=[i for i in items if policy.role(s,user)=='sergey' and policy.can_act(s,user,i['user'])]
        if not items:return result
        result.update(partial=True,text='Здесь видны только ваши задачи. Общий состав подтверждает Александр.')
    result['reviewed']=bool(hold.get('reviewed')) and not partial
    if not partial and owner_release(s,items):
        result['owner_release']=True
        result['risk']=max(i['tier'] for i in items)
        result['approval_pending']=bool(hold.get('reviewed',{}).get('policy')==SINGLE_APPROVAL)
        result['version']=fingerprint([result['version'],s.meta('telegram_release_enabled'),SINGLE_APPROVAL])
    result['planning']=bool((active or partial) and not op and not hold.get('reviewed'))
    result['items']=[dict(number=i['number'],title=i['title'],approval=approval(s,i),tier=i['tier'],
                          delegated=not policy.can_act(s,user,i['user']),
                          included=bool(hold.get('reviewed') or i['number'] in decisions)) for i in items]
    if active:
        result.update(pending='developing',reviewed=False,
                      version=fingerprint([result['version'],active['draft_id'],active['stage'],active['revision']]))
        if policy.can_act(s,user,active['user_id']) or policy.role(s,user)=='owner':
            result['active_number']=active['identifier']
            result['active_stage']=active['stage']
            b=json.loads(active['body'])
            if (not partial and active['stage']=='review' and b.get('verified_revision')==active['revision']
                    and b.get('deployment_id')==base['current_deployment']
                    and b.get('deployed_head')==base['current_head']==b.get('source_head') and b.get('preview_url')):
                result.update(preview=b['preview_url'],commands=[('Открыть стенд релиза','bundle_stand')])
        return result
    if partial:
        if op:result['pending']='developing'
        return result
    if op:
        # Keep the last verified rows visible. A pending operation never counts as a decision.
        result['pending']=op['kind']
        result['pending_number']=op.get('number') or next(iter(op['removed']),None)
        return result
    if hold:
        result['commands']=[('Открыть стенд' if result.get('owner_release') else 'Открыть стенд релиза','bundle_stand')]
        result['preview']=hold['preview']
    if not hold.get('reviewed') and all(i['included'] for i in result['items']) and can_review(s,user,items):
        label='Подтвердить состав'
        if result.get('owner_release'):
            label='Отправить на согласование' if policy.role(s,user)=='sergey' else 'Проверить состав'
        result['commands'].append((label,'review_bundle'))
    result['text']=s.meta('bundle_error')
    if result['text']:
        result['error_number']=s.meta('bundle_error_number')
    return result


def request(s, user, kind, number=None, *, action_id=None):
    """Called under BEGIN IMMEDIATE. No client-supplied list or revision."""
    base=read(s,'owner_preview_base')
    if kind=='include' and busy(s):return select_accepted(s,user,number)
    check(not busy(s) and not reserved(s) and base['head']==base['current_head'])
    original=parts(s,base)
    if kind=='include' and not permitted(s,user,original):return select_accepted(s,user,number)
    check(original and permitted(s,user,original) and s.meta('mini_railway_only')=='1')
    pins=base.get('pins',{}).copy()
    if kind=='seed':
        check(policy.role(s,user)=='owner' and base['head']==OLD and not reserved(s)
              and base['composition']==['2.0.40','ALE-549','ALE-550','ALE-551','ALE-552'])
        pins={'ALE-549':1}
        removed=['ALE-550','ALE-552']
    else:
        check(base.get('production_head') and kind in ('archive','include','review_bundle'))
        hold=read(s,'bundle_hold')
        check(not hold or hold['stamp']==fingerprint([base,original]))
        if kind in ('include','review_bundle'):
            check(not hold.get('reviewed'))
            decisions=selection(s,base,original,hold)
            if kind=='include':
                check(number in base['composition'][1:] and number not in decisions)
                check(can_include(s,next(i for i in original if i['number']==number)))
            else:
                check(can_review(s,user,original))
                check(set(decisions)==set(base['composition'][1:]))
        removed=[number] if kind=='archive' else []
        check(not removed or number in base['composition'][1:])
    chosen=parts(s,dict(base,pins=pins))
    serial=int(s.meta('bundle_serial','0'))+1
    op=dict(id=uuid.uuid4().hex,serial=serial,kind=kind,user=user,base=base,original=original,
            pins={k:v for k,v in pins.items() if k not in removed},removed=removed,
            items=[i for i in chosen if i['number'] not in removed],at=time.time())
    if kind in ('include','review_bundle','archive'):
        op.update(number=number,prior_hold=hold)
        if kind=='review_bundle':
            op['selection']=decisions
            if owner_release(s,original):
                check(action_id and not s.meta('mini-action:'+str(user)+':'+action_id))
                op.update(policy=SINGLE_APPROVAL,action=action_id,scope=s.meta('telegram_release_enabled'))
    s.set_meta('bundle_serial',str(serial))
    s.set_meta('bundle_error','')
    s.set_meta('bundle_error_number','')
    write(s,'bundle_op',op)
    s.event('bundle_requested',op['id']+':'+kind)
    return op


def guard(s,op):
    if op['kind']=='review_bundle':
        check(can_review(s,op['user'],op['original']))
        if owner_release(s,op['original']) or op.get('policy'):
            check(owner_release(s,op['original']) and op.get('policy')==SINGLE_APPROVAL
                  and op.get('scope')==s.meta('telegram_release_enabled')
                  and s.meta(f"mini-action:{op['user']}:"+op['action'])=='review_bundle')
        if 'selection' in op:
            check(selection(s,op['base'],op['original'],op['prior_hold'])==op['selection'])
    if op['kind']=='include':check(can_include(s,next(i for i in op['items'] if i['number']==op['number'])))
    if 'prior_hold' in op:
        check(read(s,'bundle_hold')==op['prior_hold'])
    check(not s.meta('bundle_release_lock') and read(s,'bundle_op')==op and not busy(s) and read(s,'owner_preview_base')==op['base']
          and s.meta('owner_preview_only')=='1' and s.meta('mini_railway_only')=='1'
          and s.meta('paused')!='1' and s.meta('delivery_paused')!='1'
          and parts(s,op['base'])==op['original'] and permitted(s,op['user'],op['original']))


def git(*args, data=None, env=None, cwd=ROOT):
    p=subprocess.run(['git',*args],cwd=cwd,env=env,input=data,capture_output=True,timeout=90)
    check(p.returncode==0,'bundle_dependency' if args[0]=='apply' else 'bundle_git_'+args[0])
    return p.stdout


def baseline(base):
    try:from .sergey_miniapp import published_version
    except ImportError:from sergey_miniapp import published_version
    version=base['composition'][0]
    check(published_version()==version,'bundle_production_changed')
    tag='refs/tags/v'+version
    refs={ref:sha for sha,ref in (line.split() for line in git('ls-remote','origin','refs/heads/main',tag).decode().splitlines())}
    check(refs.get('refs/heads/main')==refs.get(tag)==base.get('production_head',PRODUCT),'bundle_production_changed')


def validate(worker, op, check_live=True):
    try:from .sergey_recheck import live_build
    except ImportError:from sergey_recheck import live_build
    guard(worker.intake,op)
    baseline(op['base'])
    if check_live:
        expected=identity(op['base'],op['original'])
        try:
            matches=live_build(expected,report_unavailable=True)
        except (subprocess.TimeoutExpired,TimeoutError):
            raise DeliveryBlocked('bundle_railway_timeout') from None
        except (ConnectionError,URLError,subprocess.CalledProcessError):
            raise DeliveryBlocked('bundle_railway_unavailable') from None
        check(matches,'bundle_preview_changed')
    for item in op['original']:
        r=dict(worker.intake.db.execute('SELECT * FROM preview_queue WHERE draft_id=?',(item['key'],)).fetchone())
        check(worker.issue(r)['state']['id']==worker.config['linear_states']['review'],'bundle_linear_changed')


def replay(worker,items,product,*,repository=None):
    """Reapply only each accepted task's own commits to a throwaway Git index."""
    def command(*args,**kwargs):
        if repository is not None:kwargs['cwd']=repository
        return git(*args,**kwargs)
    plans=[]
    with tempfile.TemporaryDirectory() as tmp:
        env=dict(os.environ,GIT_INDEX_FILE=str(Path(tmp)/'index'))
        command('read-tree',product,env=env)
        for i in items:
            r=worker.intake.db.execute('SELECT body FROM preview_queue WHERE draft_id=?',(i['key'],)).fetchone()
            b=json.loads(r[0])
            first=b['history'][0]['head'] if b['history'] else i['head']
            parent=command('rev-parse',first+'^').decode().strip()
            for rev in range(1,i['revision']+1):
                key=f"owner-preview:{i['key']}:r{rev}"
                def receipt(name,status='sent'):
                    op=worker.state.operation(key,name)
                    check(op and op['status']==status,'bundle_receipt_missing')
                    return op['body']
                head=receipt('implementation')['source_head']
                focused=receipt('focused','done')['files']
                check(command('rev-list','--parents','-1',head).decode().split()==[head,parent])
                check(set(command('diff','--name-only',parent,head).decode().splitlines())==set(focused))
                for path,sha in focused.items():
                    check(hashlib.sha256(command('show',head+':'+path)).hexdigest()==sha)
                if rev==i['revision']:
                    after=receipt('verification')['after']
                    check(head==i['head']==after['source_head'] and after['code_matches_manifest']
                          and receipt('deployment')['id']==i['deployment'])
                    plans.append((i, list(focused)))
                parent=head
            patch=command('diff','--binary',first+'^',i['head'])
            check(patch,'bundle_dependency')
            command('apply','--cached','--whitespace=nowarn','-',data=patch,env=env)
        return command('write-tree',env=env).decode().strip(),plans


class Fence:
    def __init__(self,worker,op):
        self.worker,self.op=worker,op
        self.operation=worker.state.operation
        self.event=worker.state.event

    def guard(self,job):
        guard(self.worker.intake,self.op)
        check(job['id']=='bundle:'+self.op['id'] and not self.worker.stop.is_set())


def adapter(worker,op):
    try:from .sergey_preview_executor import DynamicPreviewAdapter
    except ImportError:from sergey_preview_executor import DynamicPreviewAdapter
    key='bundle:'+op['id']
    if key not in worker.adapters:
        c=private_json(Path(worker.config['template_config']))
        c.update({k:worker.config[k] for k in ('origin','test_python','playwright_module','dependency_dir')})
        c.update(expected_deployment=op['base']['current_deployment'],pilot=dict(issue_id=BUNDLE,
                 revision=op['serial'],draft_id=op['id'],base_head=op['base'].get('production_head',PRODUCT),
                 contract_hash=fingerprint(op['items']),tier=max([i['tier'] for i in op['items']] or ['T1'])))
        class BundleAdapter(DynamicPreviewAdapter):
            def package(self,job,body):
                check(self.config['before_fingerprint'].get('source_head')==op['base']['head']
                      and self.config['before_fingerprint'].get('code_matches_manifest'),'bundle_preview_changed')
                staging=super().package(job,body)
                check((staging/'delivery_identity.json').is_file() and
                      json.loads((staging/'delivery_identity.json').read_text())['source_head']==body['source_head'])
                baseline(op['base'])
                latest=self.status()['latestDeployment']
                check(latest['id']==c['expected_deployment'] and latest['status']=='SUCCESS','bundle_preview_changed')
                return staging
        worker.adapters[key]=BundleAdapter(Fence(worker,op),c,worker.credentials)
    return worker.adapters[key]


def build(worker,op,a):
    product=a.pilot['base_head']
    tree,plans=replay(worker,op['items'],product)
    if op['kind']=='seed':
        head=FIRST
        work=a.source_folder
        branch='preview/release-ale549-r1-ale551'
        check(git('rev-parse',head+'~2').decode().strip()==product)
    else:
        work=a.folder/'source'
        branch='preview/bundle-'+op['id']
        env=dict(os.environ,GIT_AUTHOR_DATE=str(int(op['at']))+' +0000',GIT_COMMITTER_DATE=str(int(op['at']))+' +0000')
        head=git('commit-tree',tree,'-p',product,'-m','preview(ALE-528): '+', '.join(i['number'] for i in op['items'])+' '+op['id'],env=env).decode().strip() if plans else product
        if not work.exists():
            git('worktree','add','--detach',str(work),head)
    check(git('rev-parse',head+'^{tree}').decode().strip()==tree and a.git(work,'rev-parse','HEAD')==head
          and not a.git(work,'status','--porcelain'),'bundle_dependency')
    if not plans:
        (a.folder/f"plan-r{op['serial']}.json").write_text(json.dumps(dict(
            tests=['tests.test_about_settings'],browser_path='/legacy?tab=about',
            browser_actions=[],expect_text='Команда проекта')))
        a.focused(work,dict(tests=['tests.test_about_settings'],browser_path='/legacy?tab=about'),{},'T1')
    for i,paths in plans:
        rev=i['revision']
        plan=json.loads((Path(a.config['work_root'])/i['number']/f'build-r{rev}'/f'plan-r{rev}.json').read_text())
        key=f"owner-preview:{i['key']}:r{rev}"
        verified=worker.state.operation(key,'codex_verified')
        if verified or plan.get('engine')=='codex-v1':
            try:from .sergey_runtime.patch import digest
            except ImportError:from sergey_runtime.patch import digest
            check(verified and verified['status']=='done' and verified['body']['digest']==digest(plan),'bundle_receipt_missing')
        if op['kind']=='seed' and i['number']=='ALE-549':
            plan['tests']=['tests.test_about_settings']
        (a.folder/f"plan-r{op['serial']}.json").write_text(json.dumps(plan))
        a.focused(work,plan,{p:(work/p).read_text() for p in paths},i['tier'])
    check(not a.git(work,'status','--porcelain'))
    guard(worker.intake,op)
    remote=a.git(work,'ls-remote','origin','refs/heads/'+branch)
    if not remote:
        a.git(work,'push','origin',head+':refs/heads/'+branch)
    else:
        check(remote.split()[0]==head)
    return dict(source_head=head,worktree=str(work),preview_path='/legacy?tab=about',branch=branch)


def finish(s,op,base,preview):
    with s.transaction():
        guard(s,op)
        for item in op['original']:
            if item['number'] in op['removed']:
                write(s,'archive:'+item['key'],dict(item=item,actor=op['user'],at=time.time(),operation=op['id']))
        check(parts(s,base)==op['items'])
        write(s,'owner_preview_base',base)
        hold={} if op['kind']=='unfreeze' or not op['items'] else dict(
            stamp=fingerprint([base,op['items']]),preview=preview,operation=op['id'],at=time.time())
        if op['kind'] in ('include','review_bundle'):
            hold['decisions']=dict(op['prior_hold'].get('decisions',{}))
        if op['kind']=='archive' and hold:
            hold['decisions']=carry_decisions(op.get('prior_hold',{}),op['original'],op['items'])
        if op['kind']=='include':
            hold['decisions'][op['number']]=dict(user=op['user'],at=time.time(),operation=op['id'],stamp=hold['stamp'])
        if op['kind']=='review_bundle':
            if 'selection' in op:hold['decisions']=op['selection']
            hold['reviewed']=dict(user=op['user'],at=time.time(),stamp=hold['stamp'])
            if op.get('policy')==SINGLE_APPROVAL:
                check(hold['preview'] and set(hold['decisions'])=={i['number'] for i in op['items']})
                hold['reviewed'].update(policy=SINGLE_APPROVAL,action=op['action'],scope=op['scope'])
                s.set_meta('telegram_release_ready','')
                s.set_meta('telegram_release_hint','')
                if policy.role(s,op['user'])=='sergey':
                    try:from . import sergey_release as cycle
                    except ImportError:import sergey_release as cycle
                    risk=max(i['tier'] for i in op['items'])
                    author='Александр в роли Сергея' if op['user']==policy.OWNER_AS_REQUESTER else 'Сергей'
                    cycle.notify(s,'request:'+op['id'],cycle.owner(s),
                        f"{author} отправил на согласование релиз {cycle.target(base)} · {risk}. "
                        f"Задач в составе — {len(op['items'])}. Откройте «Управление релизами», "
                        "в роли Александра выберите этот релиз и нажмите «Открыть стенд». "
                        "«Согласовать» запустит сборку и автоматический выпуск после успешной проверки Windows.")
                s.event('release_review_requested',op['id'])
        write(s,'bundle_hold',hold)
        write(s,'bundle_history:'+op['id'],dict(op,result=base))
        write(s,'bundle_op',{})
        s.set_meta('bundle_error','')
        if read(s,'bundle_probe_retry').get('id')==op['id']:
            write(s,'bundle_probe_retry',{})
            s.event('bundle_probe_recovered',op['id'])
        s.event('bundle_complete',op['id'])


def run(worker,op):
    s=worker.intake
    key='bundle:'+op['id']
    base=op['base'].copy()
    preview=worker.config['origin']+'/legacy?tab=about'
    if op['kind'] in ('freeze','unfreeze','include','review_bundle'):
        validate(worker,op)
        tree,_=replay(worker,op['items'],base['production_head'])
        check(git('rev-parse',base['head']+'^{tree}').decode().strip()==tree)
        if op['kind']=='review_bundle' and getattr(worker,'steward',None):
            facts=dict(tiers=[i['tier'] for i in op['items']],tree_matches=True,
                       revisions=[i['revision'] for i in op['items']])
            try:from .sergey_intake import safe_text
            except ImportError:from sergey_intake import safe_text
            diff=git('diff','--no-ext-diff','--no-textconv','-U1',base['production_head'],base['head'],
                     '--','backend/app','HELP_RU.md','README.md').decode(errors='replace')
            worker.steward.request(fingerprint([op,tree]),'bundle',facts,
                                   {'composition.diff':safe_text(diff[:80000]).encode()})
            validate(worker,op)
    else:
        a=adapter(worker,op)
        built=worker.state.operation(key,'implementation')
        if not built:
            validate(worker,op)
            body=build(worker,op,a)
            worker.state.operation(key,'implementation','sent',body)
        else:
            body=built['body']
        if not worker.state.operation(key,'deployment'):
            validate(worker,op)
            expected,_=replay(worker,op['items'],a.pilot['base_head'])
            check(git('rev-parse',body['source_head']+'^{tree}').decode().strip()==expected,'bundle_dependency')
        job=dict(id=key,body=json.dumps(body))
        deployment=a.deploy(job)
        if not deployment:return
        body.update(deployment)
        job['body']=json.dumps(body)
        a.verify(job)
        validate(worker,op,False)
        try:from .sergey_recheck import live_build
        except ImportError:from sergey_recheck import live_build
        base.update(head=body['source_head'],current_head=body['source_head'],bundle_head=body['source_head'],
                    bundle_revision=op['serial'],current_deployment=body['deployment_id'],pins=op['pins'],
                    production_head=a.pilot['base_head'],composition=[base['composition'][0]]+[i['number'] for i in op['items']])
        check(live_build(identity(base,op['items'])),'bundle_preview_changed')
    finish(s,op,base,preview)


def recheck_deployment(worker,op,code):
    if not getattr(worker,'steward',None):return False
    try:from .sergey_steward import recovery_options
    except ImportError:from sergey_steward import recovery_options
    key='bundle:'+op['id']
    deployment=worker.state.operation(key,'deployment')
    if not deployment or not worker.state.operation(key,'implementation'):return False
    stage='verifying' if deployment['status']=='sent' else 'deploying'
    options=recovery_options(stage,code,True,{})
    if not options:return False
    try:
        guard(worker.intake,op)
        result=worker.steward.recover(fingerprint([op,stage]),dict(stage=stage,intent=True),code,
                                      dict(composition=True,verified_upload=stage=='verifying'))
        if not result or result['action'] not in options:return False
        guard(worker.intake,op)
        if worker.state.operation(key,'deployment')!=deployment:return False
        worker.intake.event('bundle_recheck',op['id'])
        worker.retry_after=time.time()+10
        return True
    except Exception:
        return False


# Only the two read-only composition decisions may start over. Keep the original
# operation stable for guard(), the Mini App receipt and the Codex review digest.
PROBE_DELAYS=(2,6)
PROBE_ERRORS=('bundle_railway_timeout','bundle_railway_unavailable')


def tick(worker):
    s=worker.intake
    op=read(s,'bundle_op')
    if not op or op.get('blocked'):return reserved(s)
    retry=read(s,'bundle_probe_retry')
    if retry.get('id')!=op['id']:retry={}
    if retry.get('after',0)>time.time():return True
    try:
        run(worker,op)
    except Exception as error:
        code=str(error) if isinstance(error,DeliveryBlocked) and re.fullmatch('[a-z0-9_-]+',str(error)) else type(error).__name__
        if recheck_deployment(worker,op,code):return True
        with s.transaction():
            if read(s,'bundle_op')!=op:return True
            attempts=retry.get('count',0)
            if (op['kind'] in ('include','review_bundle') and code in PROBE_ERRORS
                    and attempts<len(PROBE_DELAYS)):
                write(s,'bundle_probe_retry',dict(id=op['id'],count=attempts+1,
                                                  after=time.time()+PROBE_DELAYS[attempts]))
                s.event('bundle_probe_retry',f"{op['id']}:{code}:{attempts+1}")
                return True
            if retry:write(s,'bundle_probe_retry',{})
            s.event('bundle_failed',op['id']+':'+code)
            if worker.state.operation('bundle:'+op['id'],'deployment') or op['kind']=='seed':
                write(s,'bundle_op',dict(op,blocked=code))
            else:
                write(s,'bundle_op',{})
                s.set_meta('bundle_error_number',op.get('number') or next(iter(op['removed']),''))
                if code in PROBE_ERRORS and op['kind'] in ('include','review_bundle'):
                    action=('В «Моих задачах» снова выберите «Принять в релиз».' if op['kind']=='include'
                            else 'Снова нажмите «Подтвердить состав».')
                    s.set_meta('bundle_error','Не удалось получить ответ от Railway за три попытки. '
                               'Приёмки и состав сохранены. '+action)
                    return True
                s.set_meta('bundle_error',{
                    'bundle_railway_timeout':'Railway не ответил вовремя. Изменения не внесены.',
                    'bundle_railway_unavailable':'Не удалось проверить доступность Railway. Изменения не внесены.',
                    'bundle_railway_access':'Стенд отклонил доступ. Александру нужно проверить авторизацию.',
                    'bundle_linear_changed':'Статус задачи в Linear изменился. Нужна повторная сверка.',
                    'bundle_dependency':'Изменения зависят друг от друга. Чтобы снять задачу, нужна доработка.',
                    'bundle_production_changed':'Выпущенная версия изменилась. Нужна сверка с новой версией.',
                    'bundle_preview_changed':'Стенд изменился. Нужна повторная проверка.'
                }.get(code,'Проверка не прошла. Состав остался прежним.'))
    return True
