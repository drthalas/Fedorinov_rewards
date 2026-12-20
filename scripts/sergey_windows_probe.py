"""Runs under Public Current's Python after approval. stdout contains only non-secret evidence."""
import hashlib
import json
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
    sys.path.insert(0,str(root))
    from backend.app.config import get_base_settings
    from backend.app.version import APP_VERSION
    config=get_base_settings()
    require(config.app_install_dir.resolve()==root and config.app_port==8080 and config.update_check_enabled)
    require(config.update_manifest_url=='http://192.168.1.66:18387/latest.json')
    directory=Path(__file__).resolve().parent
    request=json.loads((directory/'request.json').read_text(encoding='utf-8'))
    stage=sys.argv[1]
    require(stage in ('backup','post'))
    def get(path):
        with urllib.request.urlopen('http://127.0.0.1:8080/'+path,timeout=12) as response:
            return json.load(response)
    identity=get('runtime/identity')
    require(identity['managed'] and Path(identity['install_root']).resolve()==root and identity['version']==APP_VERSION)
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
        before=json.loads((directory/'before.json').read_text(encoding='utf-8'))
        state['logical']=database(db)
        require(all(state[k]==before[k] for k in ('env','bat','db','profile','logical','counts')))
        require(before['version']==request['previous'] and APP_VERSION==request['version'] and state['pid']!=before['pid'])
        require(get('updates/status')['status']=='success')
        last=json.loads((root/'updates/update_log.jsonl').read_text(encoding='utf-8').splitlines()[-1])
        require(last['ok'] and last['new_pid']==identity['pid'] and before['pid'] in last['old_pids']
                and last['sha256']==request['sha256'] and last['current_version']==before['version']
                and last['latest_version']==APP_VERSION)
        for key,digest in request['files'].items():
            require(key.startswith('FedorinovRewards_WebPreview/'))
            path=(root/key.split('/',1)[1]).resolve()
            require(path.is_relative_to(root) and sha(path)==digest)
    print(json.dumps(dict(pid=state['pid'],version=APP_VERSION,db=state['logical'],backup=state.get('backup'),at=time.time())))


if __name__=='__main__':main()
