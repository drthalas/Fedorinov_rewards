"""Owner opt-in. Observe published versions without altering either release pipeline."""
from datetime import datetime
import json
import os
import re
import stat
import tempfile
import time

try:
    from .sergey_intake import Linear, Store, TEAM_ID, PROJECT_ID, PARENT_ID, OWNER_LINEAR_ID
    from . import sergey_policy as policy
except ImportError:
    from sergey_intake import Linear, Store, TEAM_ID, PROJECT_ID, PARENT_ID, OWNER_LINEAR_ID
    import sergey_policy as policy

SETTING = 'linear_auto_archive'
PREFIX = SETTING + ':'
THRESHOLD, BATCH, DAYS = 240, 20, 90
FIELDS = """id identifier title updatedAt archivedAt trashed team{id} project{id} state{type}
 parent{id state{type}} cycle{id} children(first:1,includeArchived:true){nodes{id}}
 relations(first:5){nodes{type relatedIssue{state{type}}} pageInfo{hasNextPage}}
 inverseRelations(first:5){nodes{type issue{state{type}}} pageInfo{hasNextPage}}
 releases(first:1){nodes{id}}"""
LIST = """query($after:String){viewer{id} issues(first:25,includeArchived:false,after:$after){
 nodes{""" + FIELDS + """} pageInfo{hasNextPage endCursor}}}"""
ONE = 'query($id:String!){issue(id:$id){' + FIELDS + '}}'
ARCHIVE = 'mutation($id:String!){issueArchive(id:$id,trash:false){success entity{id archivedAt trashed}}}'


def install_archive_key(path,key):
    """Create a dedicated file only after validation. Never replace another key."""
    if path.name!='linear-archive.json' or path.is_symlink() or path.exists():
        raise PermissionError
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,prefix='.archive-') as f:
        json.dump({'archive_key':key},f)
        f.flush()
        os.fsync(f.fileno())
        ArchiveClient(f.name).preflight()
        os.link(f.name,path)


class ArchiveClient:
    """Keep the wider Write permission out of intake, delivery and release clients."""
    def __init__(self,path):
        self.path=path

    def _client(self):
        try:
            with os.fdopen(os.open(self.path,os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
                    raise PermissionError
                key=json.load(f)['archive_key']
                if not isinstance(key,str) or not re.fullmatch(r'lin_api_[A-Za-z0-9_-]{20,}',key):
                    raise PermissionError
        except (OSError,ValueError,TypeError,KeyError):
            raise PermissionError('Archive credential unavailable') from None
        return Linear(key,{})

    def preflight(self):
        self._client().preflight()

    def call(self,query,variables):
        if query not in (LIST,ONE,ARCHIVE):
            raise PermissionError('Not an archive operation')
        return self._client().call(query,variables)


def version(value):
    if not re.fullmatch(r'\d+\.\d+\.\d+', value):
        raise ValueError('invalid release')
    return tuple(map(int,value.split('.')))


def setting(s):
    return json.loads(s.meta(SETTING,'{}'))


def configure(s,user,enabled,request,current=None):
    if policy.role(s,user)!='owner':
        raise PermissionError
    if enabled:
        version(current)
    cfg=dict(enabled=enabled,epoch=request,owner=user,seen=current)
    s.set_meta(SETTING,json.dumps(cfg))
    s.event('linear_archive_enabled' if enabled else 'linear_archive_disabled',request)


def view(s):
    cfg=setting(s)
    result=dict(enabled=bool(cfg.get('enabled')),threshold=THRESHOLD,batch=BATCH,days=DAYS)
    info=cfg.get('info')
    if info:
        result['info']=info
    return result


def next_release(s,cfg,read_version):
    if cfg.get('pending'):
        return cfg['pending']
    # Catch up in order after downtime, even if the public manifest moved on.
    # Manual Codex releases have no local journal and use the public version.
    floor=version(cfg['seen'])
    completed=[]
    for row in s.db.execute("SELECT value FROM meta WHERE key GLOB 'telegram_release:[0-9]*'"):
        run=json.loads(row[0])
        v=run['plan']['version']
        if (version(v)>floor and run['status']=='complete'
                and run['receipts'].get('publish') and run['receipts'].get('parity')):
            completed.append(v)
    if completed:
        return min(completed,key=version)
    return read_version()


CLOSED = ('completed','canceled','duplicate')
PROTECTED = re.compile(
    r'\b(merge|release|publish|hotfix|updater|workflow|production|windows|rc)\b'
    r'|релиз|выпуск|публикац|опубликовать|регламент|интегрировать|обновлени',re.I)


def safe_links(i):
    for field,target in (('relations','relatedIssue'),('inverseRelations','issue')):
        links=i[field]
        if links['pageInfo']['hasNextPage']:
            return False
        for link in links['nodes']:
            if (link['type'] not in ('related','similar') or not link[target]
                    or link[target]['state']['type'] not in CLOSED):
                return False
    return True


def eligible(i,cutoff):
    # Archive cascades. Never target a hierarchy, dependencies, cycles or release records.
    return (not i['archivedAt'] and not i['trashed'] and i['id']!=PARENT_ID
            and i['identifier'] not in ('ALE-528','ALE-534','ALE-537')
            and i['team']['id']==TEAM_ID and (i['project'] or {}).get('id')==PROJECT_ID
            and i['state']['type'] in CLOSED
            and not PROTECTED.search(i['title']) and not i['cycle']
            and (not i['parent'] or (i['parent']['id']!=PARENT_ID and i['parent']['state']['type'] in CLOSED))
            and not i['children']['nodes'] and not i['releases']['nodes'] and safe_links(i)
            and datetime.fromisoformat(i['updatedAt'].replace('Z','+00:00')).timestamp()<=cutoff)


def inventory(s,linear,cutoff):
    ids=set()
    candidates=[]
    cursor=None
    excluded={r[0] for r in s.db.execute('SELECT issue_id FROM preview_queue')}
    while True:
        response=linear.call(LIST,{'after':cursor})
        if response['viewer']['id']!=OWNER_LINEAR_ID:
            raise PermissionError
        page=response['issues']
        for i in page['nodes']:
            if i['id'] in ids or i['archivedAt'] or i['trashed']:
                raise ValueError('inconsistent page')
            ids.add(i['id'])
            if i['id'] not in excluded and eligible(i,cutoff):
                candidates.append([i['updatedAt'],i['id'],i['identifier']])
        if not page['pageInfo']['hasNextPage']:
            break
        cursor=page['pageInfo']['endCursor']
        if not cursor or not page['nodes']:
            raise ValueError('incomplete page')
    return len(ids),sorted(candidates)[:BATCH] if len(ids)>THRESHOLD else []


def allowed(s,cfg):
    return (cfg.get('enabled') and setting(s).get('epoch')==cfg['epoch']
            and policy.role(s,cfg['owner'])=='owner' and s.meta('paused')!='1'
            and not s.meta('bundle_release_lock'))


def save(s,cfg,job,info,finished=False):
    with s.transaction():
        if not allowed(s,cfg):
            return False
        key=PREFIX+job['version']
        job['finished']=finished
        s.set_meta(key,json.dumps(job))
        cfg.update(info='Релиз '+job['version']+' · '+info)
        if finished:
            cfg['seen']=job['version']
            cfg.pop('pending',None)
            s.event('linear_archive_finished',job['version'])
        else:
            cfg['pending']=job['version']
        s.set_meta(SETTING,json.dumps(cfg,ensure_ascii=False))
        return True


def tick(s,linear,read_version):
    cfg=setting(s)
    if not allowed(s,cfg):
        return
    v=next_release(s,cfg,read_version)
    if version(v)<=version(cfg['seen']):
        return
    job=json.loads(s.meta(PREFIX+v,'{}'))
    if job.get('finished') or (job and job['epoch']!=cfg['epoch']):
        return
    if not job:
        job=dict(version=v,epoch=cfg['epoch'],cutoff=time.time()-DAYS*86400,done=[],skipped=[],intent=None)
        if not save(s,cfg,job,'Проверяем количество задач…'):
            return
    try:
        if 'items' not in job:
            linear.preflight()
            job['count'],job['items']=inventory(s,linear,job['cutoff'])
            if not save(s,cfg,job,'Вне архива до проверки — '+str(job['count'])):
                return
        for stamp,uid,number in job['items']:
            if number in job['done'] or number in job['skipped']:
                continue
            if not allowed(s,cfg):
                return
            item=linear.call(ONE,{'id':uid})['issue']
            if item['id']!=uid or item['identifier']!=number:
                raise ValueError('identity changed')
            if job['intent']==uid:
                # A crash/timeout may have happened after the server committed.
                # Never submit the same mutation twice.
                if not item['archivedAt'] or item['trashed']:
                    save(s,cfg,job,'Архивация '+number+' не подтверждена. Повтора не будет.',True)
                    return
            elif (item['updatedAt']!=stamp or not eligible(item,job['cutoff'])
                  or s.db.execute('SELECT 1 FROM preview_queue WHERE issue_id=?',(uid,)).fetchone()):
                job['skipped'].append(number)
                continue
            else:
                job['intent']=uid
                if not save(s,cfg,job,'Архивируем '+number+'…'):
                    return
                result=linear.call(ARCHIVE,{'id':uid})['issueArchive']
                actual=result.get('entity') or {}
                if not (result['success'] and actual.get('id')==uid and actual.get('archivedAt')
                        and 'trashed' in actual and not actual['trashed']):
                    return
            job['done'].append(number)
            job['intent']=None
            if not save(s,cfg,job,'В архиве — '+str(len(job['done']))):
                return
        info='До проверки — '+str(job['count'])+'. Перенесено в архив — '+str(len(job['done']))+'.'
        if job['count']>THRESHOLD and len(job['done'])<BATCH:
            info+=' Других подходящих задач в выборке нет.'
        save(s,cfg,job,info,True)
    except Exception as error:
        reason=getattr(error,'linear_reason','')
        denied=isinstance(error,PermissionError) or reason=='permission'
        if denied:
            message='Проверьте доступ бота к архивации в Linear.'
        elif reason=='rejected':
            message='Linear отклонил запрос. Архивация приостановлена.'
        else:
            message='Не удалось проверить результат в Linear. Повторим сверку.'
        save(s,cfg,job,message,denied or reason=='rejected')


def monitor(path,linear,read_version,stop):
    # One thread under the Mini App service lock. No network calls on the release worker.
    s=Store(path)
    try:
        while not stop.is_set():
            try:
                tick(s,linear,read_version)
            except Exception as error:
                s.event('archive_check_failed',type(error).__name__)
            stop.wait(60)
    finally:
        s.db.close()
