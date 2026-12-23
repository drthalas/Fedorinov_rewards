"""Adapter used exclusively by the Telegram preview worker. No manual release entry points."""
import argparse
import json
from pathlib import Path
import re
import sqlite3
import time
import urllib.request

try:
    from . import sergey_bundle as b, sergey_candidate as rc, sergey_release as cycle, sergey_windows as windows
    from .sergey_delivery import DeliveryBlocked, DeliveryStore, ROOT, private_json, contract_hash
    from .sergey_intake import Store, TEAM_ID, Linear, ApiError
    from .sergey_production import LiveAdapter, REPO, sha, fingerprint
    from .sergey_recheck import live_build
except ImportError:
    import sergey_bundle as b, sergey_candidate as rc, sergey_release as cycle, sergey_windows as windows
    from sergey_delivery import DeliveryBlocked, DeliveryStore, ROOT, private_json, contract_hash
    from sergey_intake import Store, TEAM_ID, Linear, ApiError
    from sergey_production import LiveAdapter, REPO, sha, fingerprint
    from sergey_recheck import live_build

DIRECTORY=ROOT/'data/sergey-delivery'
ACTIVE='## ACTIVE — полный выпуск через Telegram и личный запуск 2.0.41'


class Adapter(LiveAdapter):
    def __init__(self,worker,version):
        b.check(re.fullmatch(r'\d+\.\d+\.\d+',version))
        self.worker=worker
        self.release_version=version
        c=private_json(DIRECTORY/'production.json')
        c.update(worktree=str(ROOT),directory=str(DIRECTORY/'releases'/version),version=version)
        super().__init__(c)
        b.check(self.owner==worker.config['owner_id'] and self.sergey==json.loads(worker.intake.meta('identity'))[1])
        self.linear=worker.linear

    def scopes(self):
        cycle.phase('linear_read')
        result={}
        for name in ('ALE-528','ALE-534'):
            data=self.linear.call('query($id:String!){issue(id:$id){description state{type}}}',{'id':name})['issue']
            text=data['description'].split('\n---\n')[0]
            b.check(text.startswith(ACTIVE) and cycle.PILOT in text and data['state']['type'] not in ('canceled','completed'),
                    'release_scope_changed')
            result[name]=contract_hash(text)
        return b.fingerprint(result)

    def verify_items(self,p):
        cycle.phase('linear_read')
        for item in p['items']:
            row=dict(self.worker.intake.db.execute('SELECT * FROM preview_queue WHERE draft_id=?',(item['key'],)).fetchone())
            for revision in range(1,item['revision']+1):
                proof=self.worker.state.operation(f"owner-preview:{item['key']}:r{revision}",'focused')
                b.check(proof and proof['status']=='done' and proof['body'].get('code_risk',proof['body'].get('tier',item['tier']))<=item['tier'],
                        'release_risk_changed')
            issue=self.worker.issue(row)
            b.check(issue['state']['id']==self.worker.config['linear_states']['review'],'linear_changed')
            if 'Выпуск запрещён.' in issue['description']:
                b.check(p['version']==cycle.VERSION and p['base']['head']==cycle.PILOT,'release_scope_changed')

    def preflight(self,p,scope):
        base=p['base']
        v=p['version']
        b.check(v==cycle.target(base) and v==self.release_version)
        b.check(self.scopes()==scope,'release_scope_changed')
        cycle.phase('git_read')
        b.baseline(base)
        cycle.phase('railway_read')
        b.check(live_build(b.identity(base,p['items'])),'bundle_preview_changed')
        self.verify_items(p)
        tree,_=b.replay(self.worker,p['items'],base['production_head'])
        b.check(tree==self.git('rev-parse',base['head']+'^{tree}'),'bundle_changed')
        self.git('merge-base','--is-ancestor',base['production_head'],base['head'])
        b.check(self.git('remote','get-url','origin') in ('git@github.com:'+REPO+'.git','https://github.com/'+REPO+'.git'))
        b.check(not any('sergey_' in f for f in self.git('ls-tree','-r','--name-only',base['head']).splitlines()))
        cycle.phase('github_read')
        latest=self.api('releases/latest')
        b.check(latest['tag_name']=='v'+base['composition'][0] and not self.release()
                and 'refs/tags/v'+v not in self.refs(),'release_conflict')
        b.check(json.loads(self.command(['gh','api','repos/'+REPO]))['permissions']['push'],'release_conflict')
        cycle.phase('linear_read')
        states=self.linear.call('query($id:String!){team(id:$id){states{nodes{id type}}}}',{'id':TEAM_ID})['team']['states']['nodes']
        done=[x['id'] for x in states if x['type']=='completed']
        b.check(len(done)==1,'linear_changed')
        b.check(self.journal.is_file() and all(not line or json.loads(line).get('version')!=v
                for line in self.journal.read_text().splitlines()),'notification_uncertain')
        channel=rc.snapshot_channel(base['composition'][0])
        b.check(not (rc.CHANNEL/'artifacts'/f'FedorinovRewards_WebPreview_v{v}.zip').exists(),'candidate_conflict')
        with urllib.request.urlopen(rc.LAN+'/latest.json',timeout=6) as response:
            b.check(response.read()==(rc.CHANNEL/'latest.json').read_bytes(),'candidate_conflict')
        cycle.phase('windows_probe')
        host=windows.probe()
        b.check(host['version']=='APP_VERSION = "'+base['composition'][0]+'"','windows_failed')
        return dict(channel=channel,bat=host['bat'],busy=host['busy'],reason=windows.busy_reason(host),latest=latest['id'],done=done[0],
                    sender=self.sender_identity(),journal=fingerprint(str(self.journal.resolve())),
                    notification_config=sha(self.config['notification_config']))

    def binding(self,run):
        p=run['plan']
        package=run['receipts']['package']
        return dict(version=p['version'],source_head=p['base']['head'],expected_main=p['base']['production_head'],
                    package_head=package['head'],package_tree=package['tree'],zip_sha256=package['sha256'],
                    filename=package['filename'],size=package['size'],manifest_sha256=package['manifest_sha'],
                    execution=run['id'],stamp=p['stamp'],gate=fingerprint(run['receipts']['windows']))

    def check(self,run):
        p=run['plan']
        stage=run['stage']
        if stage=='preflight':return
        pre=run['receipts']['preflight']
        b.check(pre['sender']==self.sender_identity() and pre['journal']==fingerprint(str(self.journal.resolve()))
                and pre['notification_config']==sha(self.config['notification_config']),'notification_uncertain')
        b.check(self.scopes()==run['scope'],'release_scope_changed')
        package=run['receipts'].get('package')
        if package:
            self.work=self.root/'product'
            rc.verify_package(self.root,package)
            self.config.update(manifest=str(self.work/'dist/latest.json'),artifact=str(self.work/'dist'/package['filename']))
            b.check(self.git('rev-parse','HEAD^')==p['base']['head'] and self.git('rev-parse','HEAD^{tree}')==package['tree'])
            self.git('merge-base','--is-ancestor',p['base']['production_head'],package['head'])
        cycle.phase('git_read')
        refs=self.refs()
        main=refs.get('refs/heads/main')
        tag=refs.get('refs/tags/v'+p['version'])
        old=p['base']['production_head']
        expected=package['head'] if package else None
        b.check(main and (main==old or ('merge' in run['intent'] and main==expected)),'release_conflict')
        b.check('merge' not in run['receipts'] or main==expected,'release_conflict')
        b.check(not tag or ('tag' in run['intent'] and tag==expected),'release_conflict')
        b.check('tag' not in run['receipts'] or tag==expected,'release_conflict')
        cycle.phase('github_read')
        latest=self.api('releases/latest')
        b.check(latest['id']==pre['latest'] or ('publish' in run['intent'] and
                latest['id']==run['receipts']['record']['release_id']),'release_conflict')
        recovering=run.get('recovery',{}).get('action')=='recover_write'
        if stage in ('package','channel','windows','merge','publish') or (
                recovering and stage in ('tag','record','archive','manifest')):
            self.verify_items(p)
            cycle.phase('railway_read')
            b.check(live_build(b.identity(p['base'],p['items'])),'bundle_preview_changed')
        if stage in ('windows','merge','publish'):
            b.check(sha(rc.CHANNEL/'latest.json')==run['receipts']['channel']['manifest']
                    and sha(rc.CHANNEL/'artifacts'/package['filename'])==package['sha256'],'candidate_conflict')
        if stage=='merge' or (recovering and stage=='tag'):
            b.check(self.git('remote','get-url','origin') in ('git@github.com:'+REPO+'.git','https://github.com/'+REPO+'.git'))
            if stage=='merge' and main==old:b.baseline(p['base'])
        if 'windows' in run['receipts']:
            notes=(self.work/'release_notes'/(p['version']+'.md')).read_text()
            rc.atomic(self.root/'release-notes.md',(notes+'\nALE-528 artifact '+fingerprint(self.binding(run))+'\n').encode(),True)
        cycle.phase('github_read')
        if 'record' in run['receipts']:
            current=self.release()
            b.check(current and current['id']==run['receipts']['record']['release_id']
                    and 'ALE-528 artifact '+fingerprint(self.binding(run)) in current['body'],'release_conflict')
            b.check(current['draft'] or 'publish' in run['intent'],'release_conflict')
            if 'publish' in run['receipts']:
                b.check(not current['draft'] and latest['id']==current['id'],'release_conflict')
        elif 'record' not in run['intent']:
            b.check(not self.release(),'release_conflict')

    def recovery_probe(self,stage,run):
        """Read-only proof for a single recovery attempt. Never infer absence from a failed read."""
        b.check(stage==run['stage'] and stage in run['intent'] and stage not in run['receipts'],
                'release_conflict')
        p=run['plan']
        if stage=='linear':
            pending=self.linear_results(run,audit=True)
            if not pending:raise cycle.Wait('write_pending')
            return b.fingerprint([run['id'],stage,pending])
        b.check(stage in ('merge','tag','record','archive','manifest','publish'),'release_conflict')
        repo=json.loads(self.command(['gh','api','repos/'+REPO]))
        b.check(repo['full_name'].lower()==REPO.lower() and repo['permissions']['push'] is True,
                'recovery_access')
        binding=self.binding(run)
        marker='ALE-528 artifact '+fingerprint(binding)
        tag='v'+p['version']
        inventory=self.release_inventory()
        latest=run['receipts']['preflight']['latest']
        b.check(any(q['id']==latest and q['draft'] is False for q in inventory),'release_inventory_incomplete')
        matches=[]
        for item in inventory:
            b.check(type(item['id']) is int and type(item['draft']) is bool
                    and isinstance(item['tag_name'],str) and 'body' in item and 'name' in item,
                    'release_inventory_incomplete')
            same_tag=item['tag_name']==tag
            same_marker=marker in (item['body'] or '')
            if same_tag or same_marker or (item['name'] or '').endswith(' '+tag):
                b.check(same_tag and same_marker,'release_conflict')
                matches.append(item)
        b.check(len(matches)<=1,'release_conflict')
        asset_ids=[]
        if stage in ('merge','tag','record'):
            if matches:
                if stage=='record':raise cycle.Wait('github_pending')
                raise DeliveryBlocked('release_conflict')
        else:
            record=run['receipts']['record']['release_id']
            b.check(matches and matches[0]['id']==record,'release_conflict')
            release=self.api('releases/'+str(record))
            b.check(release['id']==record and release['tag_name']==tag and marker in release['body']
                    and not release['prerelease'],'release_conflict')
            if not release['draft'] and stage=='publish':raise cycle.Wait('github_pending')
            b.check(release['draft'] is True,'release_conflict')
            expected=[(binding['filename'],binding['zip_sha256'],binding['size'],'archive'),
                      ('latest.json',binding['manifest_sha256'],Path(self.config['manifest']).stat().st_size,'manifest')]
            required={'archive':0,'manifest':1,'publish':2}[stage]
            assets=release['assets']
            if required<2 and any(a['name']==expected[required][0] for a in assets):
                raise cycle.Wait('github_pending')
            b.check(len(assets)==required and all(a['state']=='uploaded' for a in assets),'release_conflict')
            for name,digest,size,step in expected[:required]:
                found=self.asset(release,name,digest,size)
                b.check(found and found==run['receipts'][step],'release_conflict')
                asset_ids.append(found['asset_id'])
        refs=self.refs()
        main=refs.get('refs/heads/main')
        tag_head=refs.get('refs/tags/'+tag)
        if (stage=='merge' and main==binding['package_head']) or (stage=='tag' and tag_head==binding['package_head']):
            raise cycle.Wait('github_pending')
        b.check(main==(binding['expected_main'] if stage=='merge' else binding['package_head'])
                and tag_head==(None if stage in ('merge','tag') else binding['package_head']),
                'release_conflict')
        return b.fingerprint([repo['id'],binding,stage,main,tag_head,latest,asset_ids,
                              sorted(q['id'] for q in inventory)])

    def linear_results(self,run,apply=False,*,audit=False):
        version=run['plan']['version']
        complete=[]
        pending=[]
        for item in run['plan']['items']:
            issue=self.linear.call('query($id:String!){issue(id:$id){id identifier description state{id type}}}',{'id':item['issue']})['issue']
            b.check(issue and issue['identifier']==item['number'],'linear_changed')
            url='https://github.com/'+REPO+'/releases/tag/v'+version
            prefix=('\n\n## Результат выпуска '+version+'\n\nОпубликована редакция '+str(item['revision'])+
                    '. Проверка Windows пройдена. Доставка уведомлений подтверждена обоим получателям.\n\n'+
                    '[Релиз '+version+']')
            suffix=prefix+'('+url+')'
            text=issue['description']
            # Linear serializes some destinations as Markdown angle links.
            # Never normalize or replace the accepted contract itself.
            found=next((x for x in (suffix,prefix+'(<'+url+'>)') if text.endswith(x)),None)
            if found and issue['state']['type']=='completed':
                b.check(contract_hash(text[:-len(found)])==item['current'],'linear_changed')
                complete.append(item['number'])
                continue
            b.check(contract_hash(text)==item['current'] and issue['state']['id']==self.worker.config['linear_states']['review'],'linear_changed')
            if audit:
                pending.append(item['issue'])
                continue
            if not apply:return None
            try:
                result=self.linear.call('mutation($id:String!,$state:String!,$text:String!){issueUpdate(id:$id,input:{stateId:$state,description:$text}){success}}',
                                        {'id':item['issue'],'state':run['receipts']['preflight']['done'],'text':text+suffix})
            except (ApiError,TimeoutError,ConnectionError) as exc:
                reason=getattr(exc,'linear_reason',None)
                if reason in ('permission','rejected','issue_limit'):
                    raise DeliveryBlocked('recovery_access' if reason=='permission' else 'write_rejected') from None
                exc.write='issue_update'
                exc.cause='rate_limit' if reason=='rate_limit' else 'disconnect'
                raise
            b.check(result.get('issueUpdate',{}).get('success') is True,'linear_changed')
        if audit:return pending
        return self.linear_results(run) if apply else dict(completed=complete)

    def reconcile(self,stage,run):
        if stage in ('preflight','package','channel','windows'):return None
        if stage=='linear':return self.linear_results(run)
        try:
            receipt=super().reconcile(stage,self.binding(run))
            if receipt and stage=='record':
                b.check(receipt['draft'] and stage in run['intent'],'release_conflict')
            return receipt
        except RuntimeError as error:
            if stage.startswith('notify_'):raise DeliveryBlocked('notification_uncertain') from None
            raise

    def documentation(self,run):
        return rc.editorial_options(rc.editorial.accepted_plan(run['plan'],self.worker.intake))

    def execute(self,stage,run):
        p=run['plan']
        if stage=='preflight':return self.preflight(p,run['scope'])
        if stage=='package':
            if run.get('editorial',{}).get('source')=='accepted-v1':
                p=rc.editorial.accepted_plan(p,self.worker.intake)
            return rc.build(self.root,p,run['at'],self.worker.config,run.get('editorial'),
                            inspect_only=run.get('recovery',{}).get('action')=='inspect_package')
        if stage=='channel':
            if run.get('recovery',{}).get('action')=='inspect_channel':
                return rc.candidate(self.root,run,inspect_only=True)
            active_channel=rc.snapshot_channel(p['base']['composition'][0]) if not (self.root/'channel-intent').exists() else None
            if active_channel:
                b.check(active_channel==run['receipts']['preflight']['channel'],'candidate_conflict')
            cycle.phase('windows_probe')
            host=windows.prepare_stand(self.root,self.worker.config,lambda:cycle.active(self.worker.intake,run))
            windows.ensure_idle(host)
            b.check(host['bat']==run['receipts']['preflight']['bat'] and
                    host['version']=='APP_VERSION = "'+p['base']['composition'][0]+'"','windows_failed')
            cycle.phase('channel')
            rc.atomic(self.root/'channel-intent',run['id'].encode(),True)
            return rc.candidate(self.root,run)
        if stage=='windows':
            def guard():
                cycle.active(self.worker.intake,run)
                self.check(run)
            cycle.phase('windows_prepare')
            if cycle.windows_mode(self.worker.intake,run)=='manual':
                return windows.manual(self.root,run,guard)
            return windows.perform(self.root,run,self.worker.config,guard)
        if stage=='linear':return self.linear_results(run,True)
        if stage=='parity':raise cycle.Wait('public_parity_pending')
        return super().execute(stage,self.binding(run))


def ready(worker):
    s=worker.intake
    hold=b.read(s,'bundle_hold')
    user=b.release_actor(s,hold)
    if not user:return
    plan=cycle.proposal(s,user)
    adapter=Adapter(worker,plan['version'])
    scope=adapter.scopes()
    if plan.get('policy')==b.SINGLE_APPROVAL:
        # Windows availability must not block sending a request. Run the full
        # physical preflight after the owner has authorized this exact plan.
        b.baseline(plan['base'])
        b.check(live_build(b.identity(plan['base'],plan['items'])),'bundle_preview_changed')
        adapter.verify_items(plan)
        report=dict(busy=False,reason='')
    else:report=adapter.preflight(plan,scope)
    return dict(plan=b.fingerprint(plan),scope=scope,version=plan['version'],busy=report['busy'],reason=report['reason'])


def service(worker):
    s=worker.intake
    scope=s.meta('telegram_release_enabled')
    if not scope:return False
    s.set_meta('telegram_release_heartbeat',str(time.time()))
    version=s.meta('bundle_release_lock')
    if version:
        record=b.read(s,cycle.KEY+version)
        if record.get('status') in cycle.PARKED or record.get('retry_at',0)>time.time():return True
        try:adapter=Adapter(worker,version)
        except Exception:
            record.update(status='blocked',error='integration_unavailable')
            b.write(s,cycle.KEY+version,record)
            return True
        return cycle.tick(worker,adapter)
    if b.reserved(s) or b.busy(s):return False
    hold=b.read(s,'bundle_hold')
    if not hold.get('reviewed'):return False
    if s.db.execute("SELECT 1 FROM preview_queue WHERE stage='queued'").fetchone():return False
    review=b.fingerprint(hold)
    if time.time()<getattr(worker,'next_release_check',0) and review==getattr(worker,'last_release_stamp',None):return False
    worker.last_release_stamp=review
    worker.next_release_check=time.time()+180
    try:
        report=ready(worker)
        b.check(report['scope']==scope,'release_scope_changed')
        b.check(review==b.fingerprint(b.read(s,'bundle_hold')) and not b.reserved(s) and not b.busy(s))
        s.set_meta('telegram_release_ready',report['plan'])
        s.set_meta('telegram_windows_busy','1' if report['busy'] else '0')
        s.set_meta('telegram_windows_reason',report['reason'])
        s.set_meta('telegram_release_hint','')
    except Exception as error:
        s.set_meta('telegram_release_ready','')
        s.set_meta('telegram_release_hint',cycle.ERRORS.get(str(error),'Проверка условий выпуска не пройдена.'))
        s.event('release_preflight_failed',str(error) if re.fullmatch('[a-z_]+',str(error)) else type(error).__name__)
    return False


def enable_single_approval(s,current_scope,approved_scope):
    """Apply an explicitly pinned change of release policy without authorizing any release."""
    b.check(re.fullmatch(r'[a-f0-9]{64}',approved_scope or '') and current_scope==approved_scope,
            'release_scope_changed')
    with s.transaction():
        b.check(s.meta('owner_preview_only')==s.meta('mini_railway_only')=='1'
                and s.meta('telegram_pilot_complete') and s.meta('telegram_release_enabled')
                and not b.reserved(s) and not b.read(s,'bundle_hold').get('reviewed')
                and not any(run['status']!='complete' for run in cycle.runs(s)),'bundle_changed')
        s.set_meta('telegram_release_ready','')
        s.set_meta('telegram_release_hint','')
        s.set_meta('telegram_release_enabled',approved_scope)
        s.set_meta('release_approval_policy',b.SINGLE_APPROVAL+':'+approved_scope)
        s.event('release_policy_enabled',approved_scope)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['check','enable-pilot','enable-single-approval'])
    parser.add_argument('--approved-scope')
    args=parser.parse_args()
    try:from .sergey_preview import PreviewWorker
    except ImportError:from sergey_preview import PreviewWorker
    w=PreviewWorker.__new__(PreviewWorker)
    w.config=private_json(DIRECTORY/'owner-preview.json')
    w.intake=Store(Path(w.config['intake_state']),read_only=args.action=='check')
    w.linear=Linear(private_json(Path(w.config['credentials']))['linear_api_key'],{})
    w.state=DeliveryStore.__new__(DeliveryStore)
    w.state.db=sqlite3.connect(Path(w.config['delivery_state']).as_uri()+'?mode=ro',uri=True)
    w.state.db.row_factory=sqlite3.Row
    if args.action=='enable-single-approval':
        reader=Adapter.__new__(Adapter)
        reader.linear=w.linear
        enable_single_approval(w.intake,reader.scopes(),args.approved_scope)
        print('Release policy updated. No release started.')
        return
    report=ready(w)
    b.check(report and report['version']==cycle.VERSION)
    if args.action=='enable-pilot':
        with w.intake.transaction():
            b.check(report['plan']==b.fingerprint(cycle.proposal(w.intake,w.config['owner_id'])))
            w.intake.set_meta('telegram_release_enabled',report['scope'])
            w.intake.set_meta('telegram_release_ready',report['plan'])
            w.intake.set_meta('telegram_windows_busy','1' if report['busy'] else '0')
            w.intake.set_meta('telegram_windows_reason',report['reason'])
            w.intake.set_meta('telegram_release_hint','')
    print(args.action,report['version'],'Windows busy' if report['busy'] else 'Windows idle','no launch')


if __name__=='__main__':main()
