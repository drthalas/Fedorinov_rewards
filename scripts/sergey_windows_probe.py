"""Runs under Public Current's Python after approval. stdout contains only non-secret evidence."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import urllib.request


def require(ok):
    if not ok:raise RuntimeError('gate_failed')


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def runtime_fingerprint(identity,root):
    require(identity['managed'] and identity['application_id']=='fedorinov-rewards-backend'
            and identity['host']=='127.0.0.1' and identity['port']==8080
            and Path(identity['install_root']).resolve()==root)
    fields=('pid','process_start_marker','instance_token','build_id','version')
    require(all(identity.get(key) for key in fields))
    return hashlib.sha256(json.dumps([identity[key] for key in fields]).encode()).hexdigest()


def stop_verified(root,request,identity,expected,get):
    """Only stop the exact managed process recorded by this execution."""
    require(runtime_fingerprint(identity,root)==expected)
    require(get('updates/status')['status'] in ('idle','success','error'))
    from backend.app.services.runtime_identity import runtime_registry_dir, read_runtime_records, inspect_runtime_record
    from backend.app.services.runtime_supervisor import RuntimeSupervisor
    registry=runtime_registry_dir()
    records,invalid=read_runtime_records(registry)
    require(not invalid and len(records)==1)
    record=records[0]
    require(record.pid==identity['pid'] and record.instance_token==identity['instance_token']
            and record.process_start_marker==identity['process_start_marker']
            and record.version in (request['previous'],request['version']))
    inspection=inspect_runtime_record(record)
    require(inspection.confirmed and inspection.healthy)
    require(get('updates/status')['status']!='running')
    stopped=RuntimeSupervisor(registry_dir=registry).stop_token(record.instance_token)
    require(stopped and stopped.pid==record.pid)
    print('STOPPED')


def summary(db):
    require(db.execute('PRAGMA quick_check').fetchall()==[('ok',)])
    h=hashlib.sha256()
    for line in db.iterdump():
        h.update(line.encode('utf-8'));h.update(b'\n')
    return h.hexdigest()


def database(path,backup=None):
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=4) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        logical=summary(db)
        if backup is not None:
            require(shutil.disk_usage(backup.parent).free>path.stat().st_size*2+1024**3)
            with backup.open('xb'):pass
            with sqlite3.connect(backup) as out:db.backup(out)
            require(database(backup)==logical)
        return logical


def main():
    root=Path(r'C:\Users\codex\Desktop\Fedorinov Rewards - Public Current')
    if sys.argv[1:2]==['browser']:
        # Acknowledge the normal BAT open-browser request. The worker starts
        # the isolated Edge profile once the server identity is verified.
        # A non-zero exit makes webbrowser.open fall back to the user's browser.
        # On error leave the handshake absent instead, so the worker fails closed.
        try:
            require(Path.cwd().resolve()==root and sys.argv[2:] in (['http://127.0.0.1:8080'],['http://127.0.0.1:8080/']))
            folder=Path(os.environ['LOCALAPPDATA'])/'FedorinovRewards'/Path(__file__).parent.name
            with (folder/'browser.json').open('x') as out:
                json.dump(dict(at=time.time()),out)
        except (OSError,KeyError,RuntimeError):
            pass
        return
    sys.path.insert(0,str(root))
    from backend.app.config import get_base_settings
    from backend.app.version import APP_VERSION
    config=get_base_settings()
    require(config.app_install_dir.resolve()==root and config.app_port==8080 and config.update_check_enabled)
    require(config.update_manifest_url=='http://192.168.1.66:18387/latest.json')
    directory=Path(__file__).resolve().parent
    request=json.loads((directory/'request.json').read_text(encoding='utf-8'))
    stage=sys.argv[1]
    require(stage in ('backup','post','capture','stop','replacement','verify_launch','recheck','manual_post'))
    def get(path):
        with urllib.request.urlopen('http://127.0.0.1:8080/'+path,timeout=12) as response:
            return json.load(response)
    identity=get('runtime/identity')
    require(identity['managed'] and Path(identity['install_root']).resolve()==root and identity['version']==APP_VERSION)
    token=runtime_fingerprint(identity,root)
    if stage in ('capture','verify_launch'):
        require(APP_VERSION==request['previous' if stage=='capture' else 'version'] and get('updates/status')['status']!='running')
        print(token)
        return
    if stage=='stop':
        stop_verified(root,request,identity,sys.argv[2],get)
        return
    if stage in ('replacement','post','recheck','manual_post'):
        source=directory
        if stage=='recheck':
            source=directory.parent/('ALE528-'+request['prior_execution'])
            require(source.parent==directory.parent and source.is_dir() and not source.is_symlink())
            require(sha(source/'request.json')==request['prior_request'])
        before=json.loads((source/'before.json').read_text(encoding='utf-8'))
        require(before['version']==request['previous'] and APP_VERSION==request['version'] and identity['pid']!=before['pid'])
        require(get('updates/status')['status']=='success')
        last=json.loads((root/'updates/update_log.jsonl').read_text(encoding='utf-8').splitlines()[-1])
        require(last['ok'] and before['pid'] in last['old_pids'] and Path(last['install_root']).resolve()==root
                and last['sha256']==request['sha256'] and last['current_version']==before['version']
                and last['latest_version']==APP_VERSION)
        if stage=='recheck':
            require(sha(root/'updates/update_log.jsonl')==request['verified_update_log']
                    and before['backup']==request['verified_backup']
                    and before['logical']==request['verified_db']
                    and last['new_pid']!=before['pid'] and last['new_pid']==request['replacement_pid'])
        else:
            require(last['new_pid']==identity['pid'] and last['instance_token']==identity['instance_token'])
        if stage=='manual_post':
            from backend.app.services.runtime_identity import runtime_registry_dir
            # The supervisor creates this log when the update is scheduled,
            # before installation and restart. Use Windows time on both sides.
            logs=(runtime_registry_dir()/'logs').glob('update-bootstrap-*.log')
            started=[int(f.stem.split('-')[-1])/1000 for f in logs if f.stem.split('-')[-1].isdigit()]
            require(len([t for t in started if t>=before['at']])==1 and max(started)-before['at']<180)
        if stage=='replacement':
            print(token)
            return
    health=get('health')
    require(health['status']=='ok' and health['db_readable'] and health['counts'] and health['source_exists'])
    folder=Path(health['data_dir']).resolve()
    workspace=root/'updates/workspace.json'
    active=Path(json.loads(workspace.read_text(encoding='utf-8'))['folder']).resolve() if workspace.exists() else config.rewards_data_dir.resolve()
    require(active==folder)
    db=config.rewards_db_path if active==config.rewards_data_dir.resolve() else active/'database/MyDatabase.sqlite'
    require(db.is_file())
    state=dict(pid=identity['pid'],version=APP_VERSION,env=sha(root/'.env'),bat=sha(root/'start_windows.bat'),
               profile=sha(workspace) if workspace.exists() else None,
               db=hashlib.sha256(str(db.resolve()).encode()).hexdigest(),counts=health['counts'])
    if stage=='backup':
        require(APP_VERSION==request['previous'] and get('updates/status')['status']!='running')
        update=get('updates/check')
        require(update['latest_version']==request['version'] and update['sha256']==request['sha256']
                and update['download_url']==request['url'] and update['update_available'])
        target=config.update_backup_dir/'telegram-releases'/directory.name
        target.mkdir(parents=True,exist_ok=True)
        backup=target/('verified-'+str(time.time_ns())+'.sqlite3')
        state.update(logical=database(db,backup),backup=sha(backup),at=time.time())
        (directory/'before.json').write_text(json.dumps(state),encoding='utf-8')
    else:
        state['logical']=database(db)
        require(all(state[k]==before[k] for k in ('env','bat','db','profile','logical','counts')))
        for key,digest in request['files'].items():
            require(key.startswith('FedorinovRewards_WebPreview/'))
            path=(root/key.split('/',1)[1]).resolve()
            require(path.is_relative_to(root) and sha(path)==digest)
    print(json.dumps(dict(pid=state['pid'],version=APP_VERSION,db=state['logical'],backup=state.get('backup'),at=time.time(),runtime=token)))


if __name__=='__main__':main()
