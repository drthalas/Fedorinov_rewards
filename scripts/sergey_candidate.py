"""Private, immutable build workspace for a Telegram release. No changes to the manual checkout."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request
import zipfile

try:
    from . import sergey_bundle as b
    from .sergey_delivery import ROOT
    from .sergey_production import sha, REPO
except ImportError:
    import sergey_bundle as b
    from sergey_delivery import ROOT
    from sergey_production import sha, REPO

CHANNEL=Path.home()/'Library/Application Support/FedorinovRewards/owner-candidate-channel'
LAN='http://192.168.1.66:18387'
PILOT_NOTES={
    'ALE-549':'На вкладке «О программе» строка с режимом работы теперь называется «Режим работы».',
    'ALE-551':'С вкладки «О программе» убрана техническая строка с идентификатором сборки.',
    'ALE-553':'В разделе команды проекта уточнена подпись «Разработка проекта».',
}
ABOUT_TEST='tests/test_about_release_2041.py'
TEMPLATE='backend/app/templates/legacy.html'


def about_regression(previous,accepted,test,edits):
    """Refresh only static labels explicitly replaced by the accepted edits."""
    for edit in edits:
        if edit['path']!=TEMPLATE:continue
        old,new=edit['old'],edit['new']
        b.check(old and previous.count(old)==1,'about_contract_changed')
        previous=previous.replace(old,new,1)
        for prefix,suffix in (('<dt>','</dt>'),('<p class="about-team-role">','</p>')):
            if not (old.startswith(prefix) and old.endswith(suffix)):continue
            needle=old.removeprefix('<p ')
            if needle not in test:continue
            b.check(new.startswith(prefix) and new.endswith(suffix)
                    and re.fullmatch(r'[\w .«»–—()-]{1,120}',new[len(prefix):-len(suffix)])
                    and test.count(needle)==1 and accepted.count(new)==1,'about_contract_changed')
            test=test.replace(needle,new.removeprefix('<p '),1)
    b.check(previous==accepted,'about_contract_changed')
    return test


def atomic(path,data,immutable=False):
    if immutable and path.exists():
        b.check(path.read_bytes()==data,'artifact_changed')
        return
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
        temp=Path(out.name)
        os.fchmod(out.fileno(),0o640)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    try:
        if immutable:os.link(temp,path)
        else:os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)


def encode(value):
    return (json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode()


def notes(plan):
    if plan['version']=='2.0.41' and plan['base']['head']=='1d8931231ed39628fbf604ed9eb3c6b978bb13c9':
        return [PILOT_NOTES[i['number']] for i in plan['items']]
    # Derive public descriptions only from maintained product surfaces, never
    # from the intake text, its attachments or the reporter's profile.
    labels={'legacy':'основного экрана','persons':'карточек кавалеров','person':'карточки кавалера',
            'rewards':'наград','guides':'справочников','booklet':'буклетов','about':'раздела «О программе»'}
    changes=[]
    for item in plan['items']:
        names=b.git('diff','--name-only',item['head']+'^',item['head']).decode().splitlines()
        if names==[TEMPLATE]:
            before=b.git('show',item['head']+'^:'+TEMPLATE).decode()
            after=b.git('show',item['head']+':'+TEMPLATE).decode()
            labels_about=[
                ('<dt>Режим работы</dt>','<dt>Рабочий режим</dt>','Подпись режима на вкладке «О программе» изменена на «Рабочий режим».'),
                ('<p class="about-team-role">Разработка проекта</p>','<p class="about-team-role">Разработчики</p>',
                 'На вкладке «О программе» список разработчиков теперь подписан «Разработчики».')]
            note=next((text for old,new,text in labels_about
                       if before.count(old)==1 and before.replace(old,new)==after),None)
            if note:
                changes.append(note)
                continue
        surfaces=[label for token,label in labels.items() if any(token in Path(name).stem for name in names)]
        if all(name.endswith('.md') for name in names):note='Обновлена справка программы'
        elif surfaces:note='Обновлён интерфейс '+', '.join(surfaces)
        else:note='Улучшена работа программы'
        changes.append(note+' ('+item['number']+').')
    return changes


def documents(plan,date):
    version=plan['version']
    changes=notes(plan)
    refs=', '.join(i['number']+' r'+str(i['revision']) for i in plan['items'])
    bullets='\n'.join('- '+n for n in changes)
    summary=f'## {version} · {date}\n\n{bullets}\n\nЗадачи Linear — {refs}.'
    files={f'release_notes/{version}.md':f'# Награды и награждённые v{version}\n\n{bullets}\n',
           'docs/context/CHANGELOG.md':summary,
           'docs/context/RELEASES.md':f'## Кандидат {version}\n\n{refs}. База {plan["base"]["composition"][0]}. Проверенный исходный код `{plan["base"]["head"]}`. Фактический результат выпуска см. в GitHub Releases и Linear.',
           'docs/context/QA_NOTES.md':f'## Проверки {version}\n\n{refs}. Повторить согласованные проверки после перезапуска и сверить сохранность данных.'}
    if changes==list(PILOT_NOTES.values()):
        files['docs/context/QA_NOTES.md']+=' Открыть «О программе». Проверить «Режим работы», отсутствие строки Commit, подпись «Разработка проекта» и неизменность имён.'
        files['docs/context/PROJECT_CONTEXT.md']='## Вкладка «О программе» с версии '+version+'\n\n'+bullets
        files['tests/test_about_release_2041.py']='''from pathlib import Path
import unittest


class AboutReleaseTests(unittest.TestCase):
    def test_customer_labels(self):
        html = (Path(__file__).resolve().parents[1] / "backend/app/templates/legacy.html").read_text(encoding="utf-8")
        self.assertIn("<dt>Режим работы</dt>", html)
        self.assertNotIn("<dt>Commit</dt>", html)
        self.assertIn('class="about-team-role">Разработка проекта</p>', html)
'''
    else:
        paths=b.git('diff','--name-only',plan['base']['production_head'],plan['base']['head']).decode().splitlines()
        b.check(paths and all(re.fullmatch(r'[\w./-]+',n) for n in paths),'knowledge_missing')
        files['docs/context/PROJECT_CONTEXT.md']=summary+'\n\nЗатронутые файлы — '+', '.join(paths)+'.'
        checks=[]
        edits=[]
        for item in plan['items']:
            for rev in range(1 if TEMPLATE in paths else item['revision'],item['revision']+1):
                path=ROOT/'data/sergey-delivery/tasks'/item['number']/f"build-r{rev}"/f"plan-r{rev}.json"
                proof=json.loads(path.read_text())
                if TEMPLATE in paths:edits.extend(proof['edits'])
            if proof.get('engine')=='codex-v1':
                browser=('интерактивная проверка в Chromium' if proof.get('interactive') else
                         'проверка страницы в Chrome' if proof['browser_path'] else 'серверная проверка')
                checks.append(f"{item['number']} · {browser}, модулей целевой проверки — {len(proof['tests'])+len(proof['new_tests'])}.")
            else:
                checks.append(item['number']+' · '+str(len(proof['browser_actions']))+' действий в браузере, '+
                              str(len(proof['tests']))+' модулей проверок.')
        source=plan['base']['head']
        if TEMPLATE in paths and b.git('ls-tree',source,'--',ABOUT_TEST):
            test=b.git('show',source+':'+ABOUT_TEST).decode()
            updated=about_regression(b.git('show',plan['base']['production_head']+':'+TEMPLATE).decode(),
                                     b.git('show',source+':'+TEMPLATE).decode(),test,edits)
            if updated!=test:files[ABOUT_TEST]=updated
        files['docs/context/QA_NOTES.md']+='\n\n'+'\n'.join(checks)
    return files


def prepare_tree(root,plan,when):
    source=plan['base']['head']
    version=plan['version']
    date=datetime.datetime.fromtimestamp(when,datetime.timezone.utc).date().isoformat()
    work=root/'product'
    if not work.exists():b.git('worktree','add','--detach',str(work),source)
    check=b.check
    def git(*args):return b.git(*args,cwd=work).decode().strip()
    check(git('rev-parse','--show-toplevel')==str(work.resolve()) and not git('branch','--show-current'),'package_failed')
    files=documents(plan,date)
    path='backend/app/version.py'
    old=b.git('show',source+':'+path).decode()
    check(f'APP_VERSION = "{plan["base"]["composition"][0]}"' in old,'candidate_conflict')
    files[path]=re.sub(r'(?m)^APP_VERSION_DATE = "[^"]+"$',f'APP_VERSION_DATE = "{date}"',
                      re.sub(r'(?m)^APP_VERSION = "[^"]+"$',f'APP_VERSION = "{version}"',old))
    for name,value in files.items():
        dest=work/name
        check(not dest.is_symlink() and dest.resolve().is_relative_to(work.resolve()))
        if name.startswith('docs/'):
            before=b.git('show',source+':'+name).decode()
            heading,_,rest=before.partition('\n')
            files[name]=heading+'\n\n'+value+'\n\n'+rest.lstrip('\n')
        elif name==ABOUT_TEST and git('ls-tree',source,'--',name):
            check(git('diff','--name-only',plan['base']['production_head'],source,'--',name)=='','candidate_conflict')
        elif name!=path:check(not git('ls-tree',source,'--',name),'candidate_conflict')
    if git('rev-parse','HEAD')==source:
        for name,value in files.items():(work/name).write_text(value,encoding='utf-8')
        git('add','--',*files)
        check(set(git('diff','--cached','--name-only').splitlines())==set(files),'package_failed')
        git('diff','--cached','--check')
        git('commit','-m',f'chore: prepare {version} ('+', '.join(i['number'] for i in plan['items'])+')')
    head=git('rev-parse','HEAD')
    check(git('rev-parse','HEAD^')==source and not git('status','--porcelain')
          and set(git('diff','--name-only',source,head).splitlines())==set(files)
          and all((work/n).read_text()==v for n,v in files.items()),'package_failed')
    return head


def inspect_zip(work,head,version):
    dist=work/'dist'
    manifest=dist/'latest.json'
    obj=json.loads(manifest.read_text())
    filename=f'FedorinovRewards_WebPreview_v{version}.zip'
    artifact=dist/filename
    b.check(obj['version']==version and obj['sha256']==sha(artifact)
            and obj['download_url']==f'https://github.com/{REPO}/releases/download/v{version}/{filename}',
            'artifact_changed')
    with zipfile.ZipFile(artifact) as z:
        files={}
        for name in z.namelist():
            if name.endswith('/'):continue
            prefix='FedorinovRewards_WebPreview/'
            b.check(name.startswith(prefix) and '..' not in Path(name).parts and 'sergey_' not in name
                    and name not in files and '\\' not in name,'artifact_changed')
            files[name]=hashlib.sha256(z.read(name)).hexdigest()
            relative=name[len(prefix):]
            # The maintained packager embeds images and combines scripts. Its
            # staged files are the byte reference for transformed members.
            b.check(sha(dist/name)==files[name],'artifact_changed')
            if relative in ('backend/app/version.py','backend/app/templates/legacy.html'):
                b.check(sha(work/relative)==files[name],'artifact_changed')
        b.check(set(files)=={p.relative_to(dist).as_posix() for p in (dist/'FedorinovRewards_WebPreview').rglob('*') if p.is_file()},'artifact_changed')
        b.check(prefix+'backend/app/version.py' in files and prefix+'backend/app/templates/legacy.html' in files,
                'artifact_changed')
    return dict(head=head,tree=b.git('rev-parse',head+'^{tree}',cwd=work).decode().strip(),public_notes=obj['notes'],
                version=version,filename=filename,sha256=obj['sha256'],size=artifact.stat().st_size,
                manifest_sha=sha(manifest),files=files)


def build(root,plan,when,config):
    work=root/'product'
    receipt=root/'package.json'
    head=prepare_tree(root,plan,when)
    python=config['test_python']
    env={k:os.environ[k] for k in ('PATH','HOME','TMPDIR','LANG') if k in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE='1',PYTHONPATH=config.get('dependency_dir',''))
    def command(*args,reason='package_failed'):
        r=subprocess.run([python,*args],cwd=work,env=env,capture_output=True,timeout=300)
        b.check(r.returncode==0,reason)
    if not receipt.exists():
        if (work/ABOUT_TEST).exists():
            command('-m','unittest','tests.test_about_release_2041',reason='about_contract_changed')
        if not (work/'dist').exists():command('scripts/build_release_package.py','--version',plan['version'])
        # A partial directory after a crash is not a request for another build.
    package=inspect_zip(work,head,plan['version'])
    command('scripts/check_package_safety.py',str(work/'dist'/package['filename']))
    b.check(not b.git('status','--porcelain',cwd=work),'artifact_changed')
    atomic(receipt,encode(package),True)
    return package


def verify_package(root,package):
    work=root/'product'
    b.check(b.git('rev-parse','HEAD',cwd=work).decode().strip()==package['head']
            and not b.git('status','--porcelain',cwd=work)
            and inspect_zip(work,package['head'],package['version'])==package,'artifact_changed')


def channel_state(root=CHANNEL):
    return {name:(root/name).read_bytes() for name in ('latest.json','channel-state.json')}


def snapshot_channel(base,root=CHANNEL):
    values=channel_state(root)
    for data in values.values():
        manifest=json.loads(data)
        b.check(manifest['channel']=='owner-candidate' and manifest['version']==base,'candidate_conflict')
    return {name:hashlib.sha256(raw).hexdigest() for name,raw in values.items()}


def candidate(root,run,channel=CHANNEL):
    plan=run['plan']
    package=run['receipts']['package']
    dist=root/'product/dist'
    name=package['filename']
    candidate=json.loads((dist/'latest.json').read_text())
    candidate.update(channel='owner-candidate',filename=name,size=package['size'],candidate_commit=package['head'],
                     accepted_product_head=plan['base']['head'],issues=[i['number'] for i in plan['items']],
                     download_url=LAN+'/artifacts/'+name)
    state=dict(candidate,manifest_url=LAN+'/latest.json',status='OWNER CANDIDATE PACKAGED — READY FOR WINDOWS HANDOFF',
               published_at=datetime.datetime.fromtimestamp(run['at'],datetime.timezone.utc).isoformat(),
               channels_separate=True,windows_connection=False,windows_updater_visibility='NOT CHECKED',
               updater_apply=False,updater_product_PASS=False)
    desired={'latest.json':encode(candidate),'channel-state.json':encode(state)}
    expected=run['receipts']['preflight']['channel']
    for path,raw in channel_state(channel).items():
        if raw==desired[path]:continue
        digest=hashlib.sha256(raw).hexdigest()
        b.check(digest==expected[path],'candidate_conflict')
        label='latest' if path=='latest.json' else 'state'
        atomic(channel/'history'/f'{label}-v{plan["base"]["composition"][0]}-{digest}.json',raw,True)
    artifact=dist/name
    b.check(sha(artifact)==package['sha256'],'artifact_changed')
    atomic(channel/'artifacts'/name,artifact.read_bytes(),True)
    for path,raw in desired.items():
        if (channel/path).read_bytes()!=raw:
            b.check(sha(channel/path)==expected[path],'candidate_conflict')
            atomic(channel/path,raw)
    b.check(channel_state(channel)==desired,'candidate_conflict')
    for url,data in [(LAN+'/latest.json',desired['latest.json']),(candidate['download_url'],artifact.read_bytes())]:
        with urllib.request.urlopen(url,timeout=30) as resp:
            b.check(resp.geturl()==url and resp.read()==data,'candidate_conflict')
    return dict(sha256=package['sha256'],manifest=sha(channel/'latest.json'),state=sha(channel/'channel-state.json'))
