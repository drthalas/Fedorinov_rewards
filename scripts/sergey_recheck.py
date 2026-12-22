"""Owner corrections to the active Railway pilot, reconciled by issue and revision."""
try:
    from . import sergey_policy as policy
except ImportError:
    import sergey_policy as policy
import json
from pathlib import Path
import subprocess
import time

try:
    from .sergey_delivery import contract_hash, private_json, DeliveryBlocked
    from .sergey_delivery_railway import PreviewAdapter
    from .sergey_preview import row, complete_revision, confirmed_mini
    from .sergey_intake import ApiError
except ImportError:
    from sergey_delivery import contract_hash, private_json, DeliveryBlocked
    from sergey_delivery_railway import PreviewAdapter
    from sergey_preview import row, complete_revision, confirmed_mini
    from sergey_intake import ApiError


def binding(s,user,key):
    if s.meta('tier_operation'):return None
    if s.meta("bundle_release_lock") or s.meta("bundle_op") or s.meta("archive:"+key) or s.meta("released:"+key):return None
    r=row(s,key)
    if (not r or not policy.can_act(s,user,r['user_id']) or not confirmed_mini(s,r)
            or s.meta('mini_railway_only')!='1' or s.meta('owner_preview_only')!='1'
            or not policy.role(s,user) or r['stage'] not in ('accepted','review')):
        return None
    b=json.loads(r['body'])
    base=json.loads(s.meta('owner_preview_base','{}'))
    if (b['mode']!=s.meta('owner_preview_mode') or b.get('tier') not in policy.TIERS
            or not b.get('review_token') or b.get('verified_revision')!=r['revision']
            or not b.get('deployed_head') or b['deployed_head']!=b.get('source_head')
            or b['deployed_head']!=base.get('current_head') or not b.get('deployment_id')
            or b['deployment_id']!=base.get('current_deployment')
            or any(b.get(k) for k in ('candidate','production','published','release_requested'))):
        return None
    if r['stage']=='accepted':
        if s.db.execute('SELECT 1 FROM preview_queue WHERE active=1 AND draft_id!=?',(key,)).fetchone():return None
        req=b.get('acceptance_request',{})
        if (not b.get('railway_only_acceptance') or not b.get('accepted_at')
                or req.get('head')!=b['deployed_head'] or req.get('deployment_id')!=b['deployment_id']
                or req.get('preview_revision')!=r['revision'] or base.get('head')!=b['deployed_head']):
            return None
    return dict(id=key,number=r['identifier'],revision=r['revision'],stage=r['stage'],
                head=b['deployed_head'],deployment=b['deployment_id'],token=b['review_token'])


def live_build(expected, *, report_unavailable=False):
    root=Path(__file__).resolve().parents[1]/'data/sergey-delivery'
    adapter=PreviewAdapter.__new__(PreviewAdapter)
    adapter.config=private_json(root/'pilot.json')
    adapter.credentials=private_json(root/'credentials/executor.json')
    def railway(args):
        return subprocess.check_output(['railway',*args],cwd=adapter.config['linked_directory'],
                                       stderr=subprocess.DEVNULL,timeout=12,text=True)
    adapter.railway=railway
    latest=adapter.status()['latestDeployment']
    if latest['id']!=expected['deployment'] or latest['status']!='SUCCESS':
        return False
    status,raw=adapter.http('/preview/identity')
    if report_unavailable and status in (408,429,500,502,503,504):
        raise DeliveryBlocked('bundle_railway_unavailable')
    if report_unavailable and status in (401,403):
        raise DeliveryBlocked('bundle_railway_access')
    identity=json.loads(raw) if status==200 else {}
    return (identity.get('source_head')==expected['head']
            and identity.get('contract_revision')==expected['revision']
            and identity.get('delivery_issue')==expected['number'])


QUERY='''query($id:String!){issue(id:$id){id identifier url title description updatedAt
          team{id} project{id} parent{id} creator{id} state{id name type} labels{nodes{id name}}}}'''


def sync(s,linear,item,p,allow_write):
    """No create, comment, or blind mutation retry. Compare both old and desired documents."""
    try:from .sergey_mini_flow import verify_binding, contract
    except ImportError:from sergey_mini_flow import verify_binding, contract
    key=p['draft_id']
    r=row(s,key)
    if (not r or r['stage']!='revision_sync' or not confirmed_mini(s,r)
            or s.meta('mini_railway_only')!='1' or s.meta('owner_preview_only')!='1'
            or not policy.role(s,r['user_id']) or r['issue_id']!=p['id']
            or r['revision']+1!=p['preview_revision'] or p['previous_hash']!=r['contract_hash']):
        raise DeliveryBlocked('feedback_binding_changed')
    old=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(key,r['user_id'])).fetchone()[0])
    new=p['updated_draft']
    actor=new.get('feedback_actor',r['user_id'])
    if new.get('user_id')!=r['user_id'] or not policy.can_act(s,actor,r['user_id']):
        raise DeliveryBlocked('feedback_origin_mismatch')
    if actor!=r['user_id'] and (actor!=policy.OWNER_AS_REQUESTER
            or s.meta(f"mini-action:{actor}:"+str(new.get('confirmation_update')))!='input'):
        raise DeliveryBlocked('feedback_origin_mismatch')
    target=dict(r,revision=p['preview_revision'],contract_revision=p['contract_revision'],contract_hash=contract_hash(p['description']))
    if contract(new)['description']!=p['description'] or new['tier'] not in policy.TIERS or new.get('test_only'):
        raise DeliveryBlocked('feedback_content_changed')
    review=p['review_state']
    if (new['feedback_binding']['head']!=json.loads(r['body'])['deployed_head']
            or new['feedback_binding']['revision']!=r['revision'] or new['previous_revision']!=r['contract_revision']):
        raise DeliveryBlocked('feedback_origin_mismatch')
    issue=linear.call(QUERY,{'id':p['id']})['issue']
    if contract_hash(issue['description'])!=target['contract_hash'] or issue['title']!=p['title']:
        verify_binding(issue,r,old,review)
        previous_tier=old['tier']
        desired=dict(issue,title=p['title'],description=p['description'])
        variables={'id':p['id'],'t':p['title'],'d':p['description']}
        mutation='mutation($id:String!,$t:String!,$d:String!){issueUpdate(id:$id,input:{title:$t,description:$d}){success}}'
        if new['tier']!=previous_tier:
            try:from .sergey_intake import LABEL_IDS
            except ImportError:from sergey_intake import LABEL_IDS
            variables.update(add=LABEL_IDS[new['tier']],remove=LABEL_IDS[previous_tier])
            desired['labels']={'nodes':[x for x in issue['labels']['nodes'] if x['id']!=variables['remove']]
                               +[dict(id=variables['add'],name=new['tier'])]}
            mutation='mutation($id:String!,$t:String!,$d:String!,$add:String!,$remove:String!){issueUpdate(id:$id,input:{title:$t,description:$d,addedLabelIds:[$add],removedLabelIds:[$remove]}){success}}'
        verify_binding(desired,target,new,review)
        if not allow_write or s.meta('write-intent:'+item['key']):
            raise DeliveryBlocked('feedback_write_uncertain')
        # Persist intent before the only mutation. Unknown responses are read back by exact UUID.
        s.set_meta('write-intent:'+item['key'],str(time.time()))
        data=linear.call(mutation,variables)
        if not data['issueUpdate']['success']:raise ApiError('revision_not_confirmed')
        issue=linear.call(QUERY,{'id':p['id']})['issue']
    # Linear may regenerate only the title slug, never the workspace or issue identifier.
    prefix='https://linear.app/drthalas/issue/'+r['identifier']+'/'
    if not issue['url'].startswith(prefix) or not old['issue_url'].startswith(prefix):
        raise DeliveryBlocked('feedback_url_mismatch')
    new['issue_url']=issue['url']
    verify_binding(issue,target,new,review)
    with s.transaction():
        if row(s,key)['stage']!='revision_sync':return
        s.save(new)
        complete_revision(s,p)
        s.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',(key,r['user_id'],json.dumps(issue),time.time()))
        s.db.execute("UPDATE outbox SET status='sent',result=?,updated=? WHERE key=?",
                     (json.dumps({'verified':True,'revision':p['preview_revision']}),time.time(),item['key']))
        s.event('mini_revision_verified',item['key'])


def dispatch(s,linear,item,p):
    try:
        sync(s,linear,item,p,not s.meta('write-intent:'+item['key']))
        return True
    except Exception as error:
        code=str(error) if isinstance(error,DeliveryBlocked) else 'linear_unavailable'
        with s.transaction():
            s.db.execute("UPDATE outbox SET status='uncertain',result=?,updated=? WHERE key=? AND status!='sent'",
                         (json.dumps({'reason':code}),time.time(),item['key']))
        return False
