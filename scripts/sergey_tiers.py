"""Owner-only category changes for confirmed Telegram issues. One serialized Linear writer."""
import json
import time
try:
    from . import sergey_bundle as bundle, sergey_policy as policy
    from .sergey_delivery import contract_hash, DeliveryBlocked
    from .sergey_intake import LABEL_IDS, ApiError
    from .sergey_preview import confirmed_mini, stage_label, resume_valid, job_id
    from .sergey_recheck import QUERY
except ImportError:
    import sergey_bundle as bundle, sergey_policy as policy
    from sergey_delivery import contract_hash, DeliveryBlocked
    from sergey_intake import LABEL_IDS, ApiError
    from sergey_preview import confirmed_mini, stage_label, resume_valid, job_id
    from sergey_recheck import QUERY

OP='tier_operation'
TITLES={'T1':'Текст и подписи','T2':'Оформление и простые элементы','T3':'Логика и сценарии','T4':'Данные и системные изменения'}
MUTATION="""mutation($id:String!,$d:String!,$add:String!,$remove:String!){
 issueUpdate(id:$id,input:{description:$d,addedLabelIds:[$add],removedLabelIds:[$remove]}){success}}"""


def lookup(s,number):
    rows=s.db.execute('SELECT * FROM preview_queue WHERE identifier=?',(number,)).fetchall()
    if len(rows)!=1:return None
    r=dict(rows[0])
    key=r['draft_id']
    if (r['stage'] in ('cancelled','revision_sync','feedback','accept_requested')
            or s.meta('archive:'+key) or s.meta('released:'+key) or not confirmed_mini(s,r)
            or number in bundle.read(s,'owner_preview_base').get('pins',{})):return None
    body=json.loads(r['body'])
    if body.get('tier') not in policy.TIERS or body.get('published'):return None
    cache=s.db.execute('SELECT body FROM task_cache WHERE draft_id=?',(key,)).fetchone()
    if cache and json.loads(cache[0]).get('state',{}).get('type') in ('completed','canceled'):return None
    return r


def stamp(r):
    body=json.loads(r['body'])
    return bundle.fingerprint([r['draft_id'],r['issue_id'],r['revision'],r['contract_revision'],
                               r['contract_hash'],body.get('category_event')])


def options(s,user,number):
    if policy.role(s,user)!='owner':return None
    r=lookup(s,number)
    if not r:return None
    body=json.loads(r['body'])
    op=bundle.read(s,OP)
    return dict(number=number,title=body['contract'].splitlines()[2],tier=body['tier'],
                floor=body.get('actual_tier'),stamp=stamp(r),pending=op.get('number')==number,
                editable=not bundle.reserved(s) and not (body.get('resume') and r['active']),error=op.get('error') if op.get('number')==number else None)


def delegated(s,user):
    if policy.role(s,user)!='owner':return []
    result=[]
    for rec in s.db.execute('SELECT identifier FROM preview_queue WHERE user_id!=? ORDER BY rowid DESC',(user,)):
        r=lookup(s,rec[0])
        if r and policy.role(s,r['user_id'])=='sergey':
            body=json.loads(r['body'])
            result.append(dict(number=r['identifier'],kind='delegated',stage=r['stage'],label=stage_label(r['stage'],body),
                               title=body['contract'].splitlines()[2],tier=body['tier']))
    return result


def request(s,user,number,tier,expected,action):
    item=options(s,user,number)
    bundle.check(item and item['editable'] and item['stamp']==expected and tier in policy.TIERS and tier!=item['tier'])
    op=dict(number=number,tier=tier,previous=item['tier'],stamp=expected,actor=user,action=action,at=time.time())
    s.set_meta('category_error:'+number,'')
    bundle.write(s,OP,op)
    s.set_meta('telegram_release_ready','')
    s.event('category_requested',number+' '+tier)


def validate(s,op):
    r=lookup(s,op['number'])
    bundle.check(r and stamp(r)==op['stamp'] and policy.role(s,op['actor'])=='owner'
                 and s.meta(f"mini-action:{op['actor']}:"+op['action'])=='set_tier:'+op['tier']
                 and op['tier'] in policy.TIERS and op['previous']==json.loads(r['body'])['tier']
                 and not s.meta('bundle_release_lock') and not s.meta('bundle_op'))
    return r


def sync(worker,op):
    try:from .sergey_mini_flow import contract,verify_binding,load,save
    except ImportError:from sergey_mini_flow import contract,verify_binding,load,save
    s=worker.intake
    r=validate(s,op)
    key=r['draft_id']
    d=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(key,r['user_id'])).fetchone()[0])
    body=json.loads(r['body'])
    bundle.check(d['tier']==op['previous'] and d['role']==policy.role(s,r['user_id'])
                 and body['contract']==contract(d)['description'] and contract_hash(body['contract'])==r['contract_hash'])
    new=dict(d,tier=op['tier'],tier_reason='Категорию выбрал Александр.')
    desc=contract(new)['description']
    target=dict(r,contract_hash=contract_hash(desc))
    def read():
        issue=worker.linear.call(QUERY,{'id':r['issue_id']})['issue']
        bundle.check(issue and issue['identifier']==op['number'] and issue['state']['type'] not in ('canceled','completed'))
        return issue
    issue=read()
    state=issue['state']['id']
    if r['stage']=='accepted':
        base=bundle.read(s,'owner_preview_base')
        bundle.check(any(i['key']==key for i in bundle.parts(s,base)))
    if contract_hash(issue['description'])!=target['contract_hash']:
        verify_binding(issue,r,d,state)
        if op.get('intent'):raise ApiError('category_pending')
        with s.transaction():
            bundle.check(bundle.read(s,OP)==op and validate(s,op)['stage']==r['stage'])
            op.update(intent=time.time(),state=state)
            bundle.write(s,OP,op)
        try:
            result=worker.linear.call(MUTATION,dict(id=r['issue_id'],d=desc,
                                      add=LABEL_IDS[op['tier']],remove=LABEL_IDS[op['previous']]))
        except ApiError as exc:
            if getattr(exc,'linear_reason','')=='permission':
                raise DeliveryBlocked('category_denied') from None
            raise
        if not result['issueUpdate']['success']:raise ApiError('category_pending')
        issue=read()
    verify_binding(issue,target,new,op.get('state',state))
    with s.transaction():
        bundle.check(bundle.read(s,OP)==op and validate(s,op)['stage']==r['stage'])
        base=bundle.read(s,'owner_preview_base')
        hold=bundle.read(s,'bundle_hold')
        if r['stage']=='accepted':
            old_items=bundle.parts(s,base)
            old_item=next(i for i in old_items if i['number']==r['identifier'])
            s.set_meta('inclusion:'+bundle.fingerprint(old_item),'')
        if body.get('resume') and r['stage'] in ('deferred','queued'):
            # Only a verified Owner category change can rebind a waiting retry.
            bundle.check(not r['active'] and resume_valid(s,r,body))
            body['resume'].update(contract=target['contract_hash'])
            bundle.write(s,'preview_resume:'+job_id(r),body['resume'])
        body.update(tier=op['tier'],contract=desc,category_event=op['action'])
        if body.get('validated'):
            body['validated'].update(hash=target['contract_hash'],labels=[x['name'] for x in issue['labels']['nodes']])
        body.setdefault('classification_history',[]).append(dict(op,contract_hash=r['contract_hash'],revision=r['revision']))
        stage=r['stage']
        # A lower corrected estimate can unblock a planner that requested
        # cross-flow tests solely because of the old estimate. Reuse its
        # saved plan and code review, never restart an implementation/deploy.
        if (stage=='blocked' and body.get('blocker')=='cross_flow_checks_missing'
                and body.get('blocked_stage')=='planning' and op['tier']<op['previous']
                and not body.get('source_head') and not body.get('deployed_head')):
            stage='planning'
            body.pop('blocker',None)
            body.pop('blocked_stage',None)
        s.db.execute('UPDATE preview_queue SET contract_hash=?,body=?,stage=?,updated=? WHERE draft_id=?',
                     (target['contract_hash'],json.dumps(body),stage,time.time(),key))
        s.save(new)
        st=load(s,r['user_id'])
        if key in st['drafts']:
            st['drafts'][key].update(tier=new['tier'],tier_reason=new['tier_reason'])
            save(s,r['user_id'],st)
        s.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',(key,r['user_id'],json.dumps(issue),time.time()))
        if r['stage']=='accepted' and hold:
            bundle.write(s,'bundle_previous:'+op['action'],hold)
            items=bundle.parts(s,base)
            hold.pop('reviewed',None)
            hold.get('decisions',{}).pop(r['identifier'],None)
            if hold.get('editing'):hold['previous_items']=items
            hold['stamp']=bundle.fingerprint([hold.get('previous_base',base),items])
            bundle.write(s,'bundle_hold',hold)
        bundle.write(s,'category_event:'+op['action'],dict(op,hash=target['contract_hash']))
        s.set_meta(OP,'')
        s.event('category_updated',r['identifier']+' '+op['previous']+' -> '+op['tier'])
    worker.adapters.pop("owner-preview:"+key+":r"+str(r['revision']),None)
    worker.next_release_check=0


def tick(worker):
    s=worker.intake
    op=bundle.read(s,OP)
    if not op:return False
    if op.get('retry_at',0)>time.time():return True
    try:
        sync(worker,op)
    except Exception as exc:
        with s.transaction():
            current=bundle.read(s,OP)
            if current.get('action')!=op['action']:return True
            if isinstance(exc,DeliveryBlocked) and (not current.get('intent') or str(exc)=='category_denied'):
                s.set_meta(OP,'')
                s.set_meta('category_error:'+op['number'],'Не удалось изменить категорию. Проверьте задачу в Linear.')
            else:
                current.update(retry_at=time.time()+20,error='Не удалось подтвердить категорию в Linear. Повторяем сверку.')
                bundle.write(s,OP,current)
            s.event('category_sync_wait',op['number']+' '+type(exc).__name__)
    return True
