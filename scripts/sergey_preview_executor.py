"""Controlled T1–T4 product edits and preview-only deployment. Model has no tools."""
import ast
import base64
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.error

try:
    from .sergey_delivery_railway import PreviewAdapter,FINGERPRINT,media_check_mode
    from .sergey_delivery import DeliveryBlocked,ROOT
    from .sergey_intake import safe_text
    from .sergey_policy import TIER_GUIDE
    from .sergey_preview_checks import BIO_PAGE,BIO_TEMPLATE,ACTIONS,ROLES,validate_route
except ImportError:
    from sergey_delivery_railway import PreviewAdapter,FINGERPRINT,media_check_mode
    from sergey_delivery import DeliveryBlocked,ROOT
    from sergey_intake import safe_text
    from sergey_policy import TIER_GUIDE
    from sergey_preview_checks import BIO_PAGE,BIO_TEMPLATE,ACTIONS,ROLES,validate_route

DENY_PATH=re.compile(r'(^|/)(?:config|db|version|auth|security|updater|recovery|runtime|migration|signing|enrichment|delete|backup)|AGENTS|CODEX_START|LINEAR_PROCESS|RELEASES|CHANGELOG|WINDOWS|RECOVERY|UPDATE_SYSTEM|\.github|sergey_',re.I)
DANGER=re.compile(r'UPDATE\s+\w+\s+SET|DELETE\s+FROM|INSERT\s+INTO|DROP\s+TABLE|ALTER\s+TABLE|sqlite3|\.unlink\s*\(|rmtree\s*\(|os\.remove|\b(password|secret|signing|csrf|auth|token|subprocess)\b|\b(eval|exec)\s*\(|https?://|WebSocket|XMLHttpRequest|sendBeacon|\bfetch\s*\(',re.I)


def maintenance_copy(path):
    return bool(re.fullmatch(r'backend/app/templates/enrichment_\w+\.html',path))


def allowed(path):
    p=Path(path)
    if maintenance_copy(path):return True
    if p.is_absolute() or '..' in p.parts or DENY_PATH.search(path):return False
    return (path in {'HELP_RU.md','README.md'} or (path.startswith('docs/') and not path.startswith('docs/context/') and p.suffix=='.md')
            or path.startswith('backend/app/templates/') and p.suffix=='.html'
            or path.startswith('backend/app/static/') and p.suffix in {'.css','.js'}
            or path.startswith('backend/app/routers/') and p.suffix=='.py')


def copy_only(before,after):
    """Compare the template itself, independent of how much context an edit quotes."""
    if not before or not after:return False
    tokens=r'<[^>]*>|{[%{#].*?[}%#]}|[<>{}]'
    protected=r'<(script|style|textarea|option)\b.*?</\1\s*>'
    def structure(text):
        return (re.findall(tokens,text,re.S),
                [m.group() for m in re.finditer(protected,text,re.I|re.S)])
    if structure(before)==structure(after):return True
    # One standalone, attribute-free sentence may share a line with other markup.
    # No attributes, template expressions, nested tags or handlers are discarded.
    if not 7<len(before)-len(after)<=650:return False
    return any(before[:m.start()]+before[m.end():]==after and
               not any(x.start()<=m.start()<x.end() for x in re.finditer(protected,before,re.I|re.S))
               for m in re.finditer(r'<p>[^<>{}\n]{1,600}</p>',before))


def diff_tier(before,after):
    tier='T1'
    for path,text in after.items():
        old=before[path] or ''
        suffix=Path(path).suffix
        if suffix=='.md':continue
        if suffix=='.html' and copy_only(old,text):continue
        tier='T2'
        if suffix=='.py':return 'T3'
        if suffix=='.html':
            actions=r'\b(?:on\w+|(?:form)?action|(?:form)?method|data-action|data-handler)\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)|<script\b.*?</script>'
            if re.findall(actions,old,re.I|re.S)!=re.findall(actions,text,re.I|re.S):return 'T3'
        if suffix=='.js':
            changed='\n'.join(x[2:] for x in difflib.ndiff(old.splitlines(),text.splitlines()) if x[:2] in ('+ ','- '))
            if re.search(r'\b(?:addEventListener|removeEventListener|onclick|onsubmit|dispatchEvent|preventDefault|requestSubmit)\b',changed):return 'T3'
    return tier


def proposed_files(work,edits,base_texts=None):
    if not 1<=len(edits)<=12:raise DeliveryBlocked('edit_count_outside_scope')
    result={};before={}
    for edit in edits:
        path=edit['path'];old=edit['old'];new=edit['new'];target=work/path
        if not allowed(path) or target.is_symlink() or not target.resolve().is_relative_to(work.resolve()):raise DeliveryBlocked('protected_or_invalid_product_path')
        if len(old)+len(new)>50000 or safe_text(new)!=new:raise DeliveryBlocked('unsafe_or_oversized_edit')
        if path not in before:before[path]=base_texts[path] if base_texts is not None else (target.read_text() if target.exists() else None)
        text=result.get(path,before[path])
        if text is None:
            if old:raise DeliveryBlocked('new_file_old_text_not_empty')
            result[path]=new
        else:
            if not old or text.count(old)!=1:raise DeliveryBlocked('replacement_not_unique')
            result[path]=text.replace(old,new,1)
    diff='\n'.join(''.join(difflib.unified_diff((before[p] or '').splitlines(True),text.splitlines(True),fromfile=p,tofile=p)) for p,text in result.items())
    if any(maintenance_copy(p) and not copy_only(before[p],text) for p,text in result.items()):
        raise DeliveryBlocked('protected_or_invalid_product_path')
    changed='\n'.join(line[1:] for line in diff.splitlines() if line[:1] in {'+','-'} and not line.startswith(('+++','---')))
    if DANGER.search(changed):raise DeliveryBlocked('protected_or_network_change_requires_owner')
    return result,diff,diff_tier(before,result)


def page_catalog(work):
    return sorted({route for _,route in registered_views(work)})


def registered_views(work):
    # Parse product declarations without importing application code into the daemon.
    main=work/'backend/app/main.py'
    if not main.is_file() or main.is_symlink():return
    mounts=set()
    for node in ast.walk(ast.parse(main.read_text())):
        if (isinstance(node,ast.Call) and ast.unparse(node.func)=='app.include_router'
                and len(node.args)==1 and not node.keywords):
            mounts.add(ast.unparse(node.args[0]))
    for src in (main.parent/'routers').glob('*.py'):
        if src.stem+'.router' not in mounts or src.is_symlink() or not src.resolve().is_relative_to(work.resolve()):continue
        code=src.read_text()
        tree=ast.parse(code)
        constants={n.targets[0].id:n.value.value for n in tree.body if isinstance(n,ast.Assign)
                   and len(n.targets)==1 and isinstance(n.targets[0],ast.Name)
                   and isinstance(n.value,ast.Constant) and isinstance(n.value.value,str)}
        if not any(isinstance(n,ast.Assign) and ast.unparse(n.targets[0])=='router'
                   and isinstance(n.value,ast.Call) and ast.unparse(n.value)=='APIRouter()' for n in tree.body):continue
        for fn in tree.body:
            if not isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            templates={a.value for n in ast.walk(fn) if isinstance(n,ast.Call)
                       and ast.unparse(n.func)=='templates.TemplateResponse'
                       for a in n.args[:2] if isinstance(a,ast.Constant) and isinstance(a.value,str)}
            for dec in fn.decorator_list:
                if not isinstance(dec,ast.Call) or ast.unparse(dec.func)!='router.get' or not dec.args:continue
                arg=dec.args[0]
                value=arg.value if isinstance(arg,ast.Constant) else constants.get(ast.unparse(arg))
                if (isinstance(arg,ast.BinOp) and isinstance(arg.op,ast.Add) and isinstance(arg.left,ast.Name)
                        and arg.left.id in constants and isinstance(arg.right,ast.Constant) and isinstance(arg.right.value,str)):
                    value=constants[arg.left.id]+arg.right.value
                if not isinstance(value,str) or not re.fullmatch(r'/(?!/)[\w/{}-]*',value):continue
                try:validate_route(dict(browser_path=value))
                except RuntimeError:continue
                for name in templates or {None}:yield name,value


def template_route(work,plan,originals=None):
    """Resolve unambiguous static GET pages from the checked-out product, without importing it."""
    paths={e['path'] for e in plan.get('edits',[])}
    if len(paths)!=1 or plan.get('browser_actions'):return None
    path=Path(next(iter(paths)))
    if path.parent!=Path('backend/app/templates') or path.suffix!='.html':return None
    route=plan.get('browser_path','')
    if (str(path)==BIO_TEMPLATE and route in ('/data-maintenance/enrichment','/biography-enrichment',
            '/biography_enrichment','/data-maintenance',BIO_PAGE)):
        # A shared template renders three screens. Only the biographies view
        # has the upload hint. Confirm its location again by clicking the menu.
        template=work/path
        if template.is_file() and not template.is_symlink() and template.resolve().is_relative_to(work.resolve()):
            source=(originals or {}).get(str(path)) or template.read_text()
            section=source.partition('data-import-preview>')[2].partition('id="bio-manual-dialog"')[0]
            if section and all(e['old'] and e['old'] in section for e in plan['edits']):return BIO_PAGE
    views=list(registered_views(work))
    if route not in ('/'+path.stem,'/'+path.stem.replace('_','-')):
        # A guessed path can be repaired only for a static, single-view template.
        # Never change registered routes, tabs, actions or the expected result.
        if not re.fullmatch(r'/(?!/)[\w/-]+',route) or route in {u for _,u in views}:return None
        try:validate_route(plan)
        except RuntimeError:return None
        source=(originals or {}).get(str(path))
        if not source or not all(e.get('old') and e['old'] in source for e in plan['edits']):return None
    routes={url for name,url in views if name==path.name}
    if len(routes)!=1:return None
    result=routes.pop()
    return None if '{' in result else result


def resolve_plan(work,plan_file,plan,originals=None):
    route=template_route(work,plan,originals)
    if not route or route==plan['browser_path']:return plan
    # Keep the original planner output and reuse the verified path in the
    # browser harness, task card and subsequent bundle replay.
    original=plan_file.with_suffix('.original.json')
    if not original.exists():os.link(plan_file,original)
    corrected=dict(plan,browser_path=route)
    with tempfile.NamedTemporaryFile(mode='w',dir=plan_file.parent,delete=False) as out:
        json.dump(corrected,out,ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name,plan_file)
    return corrected


def check_plan(plan,files,originals,tier):
    # Compare markup, template expressions and attributes independently of planner claims.
    if tier=='T1' and diff_tier(originals,files)!='T1':
        raise DeliveryBlocked('actual_diff_requires_owner_decision')
    route=plan['browser_path']
    web=any(path.endswith(('.html','.js','.css')) for path in files)
    if (web and not route) or (route and not plan['expect_text'].strip()):
        raise DeliveryBlocked('browser_check_required')
    if route:
        parsed=urllib.parse.urlsplit(route)
        if (not route.startswith('/') or parsed.netloc or parsed.scheme or route.startswith('//')
                or chr(92) in route or any(ord(c)<32 for c in route)):
            raise DeliveryBlocked('unsafe_browser_route')


class DynamicPreviewAdapter(PreviewAdapter):
    def http(self,path,authenticated=True):
        # Only the read-only preview probes can retry. A negative guard
        # response (401/404) is evidence and must reach the caller unchanged.
        if path not in ('/preview/identity','/health','/updates/check'):
            return super().http(path,authenticated)
        for delay in (1,3,6,None):
            try:
                status,data=super().http(path,authenticated)
                if status not in (502,503,504):return status,data
            except (urllib.error.URLError,ConnectionError,TimeoutError):
                pass
            if delay is None:raise DeliveryBlocked('preview_probe_unavailable')
            time.sleep(delay)

    def __init__(self,state,config,credentials):
        super().__init__(state,config,credentials)
        self.source_folder=self.folder/'source'
        self.folder=self.folder/f"build-r{self.pilot['revision']}";self.folder.mkdir(exist_ok=True,mode=0o700)

    def command(self,args,cwd=None,timeout=60):
        try:return super().command(args,cwd=cwd,timeout=timeout)
        except Exception as error:
            if args[0] in {'railway','ssh','git','node'}:
                operation='_'.join(str(a) for a in args[:4] if re.fullmatch('[a-z_-]+',str(a)))
                raise DeliveryBlocked('preview_'+operation.replace('-','_')+'_failed') from None
            raise

    def guard(self,job):self.state.guard(job)

    def model(self,prompt,schema,destination):
        if destination.exists():
            try:return json.loads(destination.read_text())
            except json.JSONDecodeError:destination.rename(destination.with_suffix('.interrupted-'+str(int(time.time()))+'.json'))
        schema_path=destination.with_suffix('.schema.json');schema_path.write_text(json.dumps(schema))
        args=['codex','exec','--sandbox','read-only','--ephemeral','--skip-git-repo-check','--disable','shell_tool','--disable','apps','--disable','multi_agent','-c','web_search="disabled"','--output-schema',str(schema_path),'-o',str(destination),'--json']
        for name in self.runner.config.get('mcp_servers',{}):args+=['-c',f'mcp_servers.{name}.enabled=false']
        env={k:v for k,v in os.environ.items() if not any(x in k.upper() for x in ['TOKEN','API_KEY','SERGEY_','TELEGRAM','LINEAR','REWARDS_'])}
        with tempfile.TemporaryDirectory(prefix='owner-preview-planner-') as tmp:
            args+=['-C',tmp,'-'];self.runner.run(args,input=prompt,env=env,timeout=210)
        destination.chmod(0o600);return json.loads(destination.read_text())

    def implement(self,job):
        self.guard(job);p=self.pilot;work=self.source_folder;revision=p['revision'];base=p['base_head']
        if self.intake.meta('mini_railway_only')=='1':
            try:from .sergey_preview import confirmed_mini,row,job_id
            except ImportError:from sergey_preview import confirmed_mini,row,job_id
            current_job=row(self.intake,p['draft_id'])
            if (not confirmed_mini(self.intake,current_job) or job_id(current_job)!=job['id']
                    or p['tier'] not in ('T1','T2','T3','T4') or current_job['contract_hash']!=p['contract_hash']
                    or current_job['issue_id']!=p['issue_uuid'] or not current_job['active']):
                raise DeliveryBlocked('mini_job_binding_mismatch')
        if p['branch']!='preview/'+p['draft_id'] or not re.fullmatch('[a-f0-9]{32}',p['draft_id']):raise DeliveryBlocked('preview_branch_scope_violation')
        if not work.exists():self.command(['git','worktree','add','-b',p['branch'],str(work),base],cwd=ROOT)
        if self.git(work,'branch','--show-current')!=p['branch']:raise DeliveryBlocked('preview_branch_changed')
        current=self.git(work,'rev-parse','HEAD')
        if current!=base and not self.git(work,'status','--porcelain') and not self.state.operation(job['id'],'focused'):
            if subprocess.run(['git','merge-base','--is-ancestor',current,base],cwd=work,capture_output=True).returncode==0:self.git(work,'merge','--ff-only',base)
        receipt=self.state.operation(job['id'],'implementation')
        if receipt:return receipt['body']
        plan_file=self.folder/f'plan-r{revision}.json'
        if not plan_file.exists():
            catalog=[]
            quotes=re.findall('«([^»]{2,100})»',p['description'])
            quotes+=[word for q in quotes for word in q.split() if len(word)>=5]
            for path in self.git(work,'ls-files').splitlines():
                target=work/path
                if not allowed(path) or target.is_symlink() or not target.resolve().is_relative_to(work.resolve()):continue
                lines=target.read_text().splitlines()
                hits=[f'{i}: {line[:160]}' for i,line in enumerate(lines,1) if any(q.casefold() in line.casefold() for q in quotes)][:12]
                symbols=[f'{i}: {line[:100]}' for i,line in enumerate(lines,1) if re.match(r'^(def |class |async def |@router)|<h[1-3]|id="',line.strip())][:12]
                catalog.append({'path':path,'lines':len(lines),'hits':hits,'symbols':symbols})
            catalog.sort(key=lambda x:-len(x['hits']))
            obj=lambda props,req=None:{'type':'object','additionalProperties':False,'properties':props,'required':req or list(props)}
            selection_schema=obj({'ranges':{'type':'array','minItems':1,'maxItems':10,'items':obj({'path':{'type':'string'},'start':{'type':'integer'},'end':{'type':'integer'}})}})
            selected=self.model('Read-only product planner, no tools. Select up to ten relevant code ranges (max 250 lines each), based only on the confirmed task. No secrets/process/updater/data/schema/auth files.\n'+json.dumps({'task':p['description'],'catalog':catalog},ensure_ascii=False),selection_schema,self.folder/f'select-r{revision}.json')
            snippets=[]
            for part in selected['ranges']:
                if part['path'] not in {entry['path'] for entry in catalog}:raise DeliveryBlocked('selection_outside_scope')
                lines=(work/part['path']).read_text().splitlines();start=max(1,part['start']);end=min(len(lines),part['end'])
                if not start<=end or end-start>250:raise DeliveryBlocked('selection_range_invalid')
                snippets.append({'path':part['path'],'start':start,'text':'\n'.join(lines[start-1:end])})
            edit=obj({'path':{'type':'string'},'old':{'type':'string'},'new':{'type':'string'}})
            action=obj({'role':{'type':'string','enum':sorted(ROLES)},'name':{'type':'string'},'action':{'type':'string','enum':sorted(ACTIONS)},'value':{'type':'string'}})
            schema=obj({'edits':{'type':'array','minItems':1,'maxItems':12,'items':edit},'tier':{'type':'string','enum':['T1','T2','T3','T4']},'reason':{'type':'string'},'tests':{'type':'array','maxItems':3,'items':{'type':'string'}},'browser_path':{'type':'string'},'browser_actions':{'type':'array','maxItems':16,'items':action},'expect_text':{'type':'string'},'absent_text':{'type':'string'}})
            bug_checks=('Use the reported reproduction steps to check the fix. For interactive bugs include relevant browser actions. Verify the expected result and absence of the reported symptom. ' if p['description'].startswith('## Баг') else '')
            plan=self.model(bug_checks+'Read-only delivery planner. For removal select only the exact target. Never remove unrelated markup or logic from the same line. For standalone static help text remove just its plain <p>...</p> if applicable. Use empty replacement and an existing adjacent visible text for expect_text, plus the removed visible label in absent_text. Otherwise absent_text is empty. Return minimal exact old/new replacements, based on the full confirmed task and these code snippets. No tools/commands. No protected files, no persistence/auth/SQL/filesystem/network changes. Do not fabricate missing code: Use this risk policy: '+TIER_GUIDE+' For higher risk changes, select relevant tests and cover the affected flow, including any needed browser actions. Protected side effects are forbidden. Choose existing focused test modules only. For web changes supply the exact final browser route (О программе is /legacy?tab=about), concrete normal role actions and observable expected text. Do not select test modules unless they are listed. For text-only changes on the target page use browser_actions=[] and expect_text equal to the exact new label. Browser runs on isolated TEMP with synthetic persons 1 and 2, award 4, writable disposable SQLite/media. Actions can click, fill, check, uncheck, select by label, upload only synthetic persons.xlsx or portrait.jpg by file label. Never use real data, external services, system folders or update installation. Use a known product page from the route catalogue. Never invent a route from a filename. For removals, absent_text is the removed sentence and expect_text must be a surviving visible anchor.\n'+json.dumps({'task':p['description'],'routes':page_catalog(work),'snippets':snippets,'available_tests':['tests.'+x.stem for x in (work/'tests').glob('test_*.py') if re.fullmatch(r'test_\w+\.py',x.name)]},ensure_ascii=False),schema,plan_file)
        else:plan=json.loads(plan_file.read_text())
        head=self.git(work,'rev-parse','HEAD')
        if head!=base and not self.git(work,'status','--porcelain') and not self.state.operation(job['id'],'focused'):
            ancestor=subprocess.run(['git','merge-base','--is-ancestor',head,base],cwd=work,capture_output=True)
            if ancestor.returncode==0:self.git(work,'merge','--ff-only',base);head=base
        base_texts={}
        for edit in plan['edits']:
            if not allowed(edit['path']):raise DeliveryBlocked('protected_or_invalid_product_path')
            probe=subprocess.run(['git','show',base+':'+edit['path']],cwd=work,capture_output=True,text=True)
            base_texts[edit['path']]=probe.stdout if probe.returncode==0 else None
        expected,diff,actual_tier=proposed_files(work,plan['edits'],base_texts)
        if p['issue_id']=='ALE-551' and revision==1:
            path='backend/app/templates/legacy.html'
            line='        <dt>Commit</dt><dd>{{ commit }}</dd>\n'
            if set(expected)=={path} and base_texts[path].count(line)==1 and expected[path] in (
                    base_texts[path].replace(line.strip(),''),base_texts[path].replace(line,'\n')):
                expected[path]=base_texts[path].replace(line,'')
                diff=''.join(difflib.unified_diff(base_texts[path].splitlines(True),expected[path].splitlines(True),fromfile=path,tofile=path))
            if (plan['browser_path']!='/legacy?tab=about' or set(expected)!={path} or base_texts[path].count(line)!=1 or
                    expected[path] not in (base_texts[path].replace(line,''),base_texts[path].replace(line,'\n'))):
                raise DeliveryBlocked('actual_diff_requires_owner_decision')
        if self.intake.meta('mini_railway_only')=='1':
            check_plan(plan,expected,base_texts,p['tier'])
            plan=resolve_plan(work,plan_file,plan,base_texts)
            try:
                if plan['browser_path']:validate_route(plan)
            except RuntimeError as error:raise DeliveryBlocked(str(error)) from None
        if head==base:
            prior=self.git(work,'diff',self.config['accepted_base_head'],base)
            schema={'type':'object','additionalProperties':False,'properties':{'tier':{'type':'string','enum':['T1','T2','T3','T4']},'within_task':{'type':'boolean'},'protected':{'type':'boolean'},'reason':{'type':'string'}},'required':['tier','within_task','protected','reason']}
            review=self.model('Independent read-only risk review. Check actual entire cumulative task diff and dependencies, contract boundaries and frozen. Protected data/auth/SQL/updater/filesystem/network/security => T4. Cross-flow/uncertain => T3. '+TIER_GUIDE+'\n'+json.dumps({'task':p['description'],'prior_unaccepted_diff':prior,'diff':diff,'prior_tier':p['tier']},ensure_ascii=False),schema,self.folder/f'risk-r{revision}.json')
            if review['protected'] or not review['within_task']:raise DeliveryBlocked('actual_diff_requires_owner_decision')
            code_risk=max(review['tier'],plan['tier'],actual_tier)
            level=max(p['tier'],code_risk)
            # Full regression discovery is mandatory for T3/T4, including pure backend changes.
            # A static page can be verified by navigation and reload without invented actions.
            for path,content in expected.items():
                target=work/path;current=target.read_text() if target.exists() else None
                if current not in {base_texts[path],content}:raise DeliveryBlocked('preview_partial_edit_conflict')
                target.parent.mkdir(parents=True,exist_ok=True);target.write_text(content)
            changed=self.git(work,'diff','--name-only',base).splitlines();untracked=self.git(work,'ls-files','--others','--exclude-standard').splitlines()
            if set(changed+untracked)!=set(expected):raise DeliveryBlocked('actual_diff_files_changed')
            self.git(work,'diff','--check')
            evidence=self.focused(work,plan,expected,level)
            self.state.operation(job['id'],'focused','done',{'checks':evidence,'tier':level,'code_risk':code_risk,'files':{p:hashlib.sha256(t.encode()).hexdigest() for p,t in expected.items()}})
            self.guard(job);self.git(work,'add','--',*expected);self.git(work,'commit','-m',f"{'fix' if p['description'].startswith('## Баг') else 'feat'}({p['issue_id']}): Railway preview r{revision}")
            head=self.git(work,'rev-parse','HEAD')
        elif self.git(work,'rev-parse','HEAD^')!=base:raise DeliveryBlocked('preview_commit_ancestry_changed')
        if not self.state.operation(job['id'],'focused'):raise DeliveryBlocked('focused_receipt_missing')
        for path,text in expected.items():
            if (work/path).read_text()!=text:raise DeliveryBlocked('recovered_product_diff_conflict')
        if self.git(work,'status','--porcelain'):raise DeliveryBlocked('preview_tree_not_clean')
        if set(self.git(work,'diff','--name-only',base,head).splitlines())!=set(expected):
            raise DeliveryBlocked('recovered_product_paths_changed')
        self.guard(job)
        remote=self.git(work,'ls-remote','origin','refs/heads/'+p['branch'])
        if not remote or remote.split()[0]!=head:self.git(work,'push','origin','HEAD:refs/heads/'+p['branch'])
        docs=[e['path'] for e in plan['edits'] if e['path'].endswith('.md')]
        preview_path=plan['browser_path'] or ('/static/owner-preview-docs/'+urllib.parse.quote(docs[0],safe='/')+'.txt' if docs else '/legacy?tab=about')
        checked=self.state.operation(job['id'],'focused')['body']
        result={'source_head':head,'worktree':str(work),'url':self.config['origin'],'preview_path':preview_path,'actual_tier':checked.get('code_risk',checked.get('tier',plan['tier'])),'focused':'static + selected TEMP checks + browser where applicable'}
        result['preview_baseline_failures']=checked.get('checks',{}).get('baseline_failures',0)
        self.state.operation(job['id'],'implementation','sent',result);return result

    def focused(self,work,plan,files,level):
        python=self.config['test_python']
        for path,text in files.items():
            if path.endswith('.py'):ast.parse(text)
            elif path.endswith('.html'):self.command([python,'-c','from jinja2 import Environment;from pathlib import Path;import sys;Environment().parse(Path(sys.argv[1]).read_text())',str(work/path)])
            elif path.endswith('.js'):self.command(['node','--check',str(work/path)])
            elif path.endswith('.css') and text.count('{')!=text.count('}'):raise DeliveryBlocked('css_braces_invalid')
        for test in plan['tests']:
            if not re.fullmatch(r'tests\.test_[a-zA-Z0-9_]+',test):raise DeliveryBlocked('focused_test_outside_scope')
            if not (work/(test.replace('.','/')+'.py')).is_file():raise DeliveryBlocked('focused_test_missing')
        if any(p.endswith(('.html','.js','.css')) for p in files) and not plan['browser_path']:raise DeliveryBlocked('browser_check_required')
        if not plan['browser_path'] and not plan['tests'] and any(p.endswith('.py') for p in files):
            raise DeliveryBlocked('focused_test_missing')
        output=self.command([python,str(ROOT/'scripts/sergey_preview_checks.py'),'--worktree',str(work),'--tier',level,'--base',self.pilot['base_head'],'--plan',str(self.folder/f"plan-r{self.pilot['revision']}.json"),'--node-module',self.config['playwright_module'],'--dependency-dir',self.config.get('dependency_dir','')],timeout=2300 if level in ('T3','T4') else 750)
        return json.loads(output)

    def package(self,job,body):
        staging=super().package(job,body)
        work=Path(body['worktree'])
        if self.intake.meta('mini_railway_only')=='1':
            # Use the product's maintained font/package configuration, not old preview defaults.
            docker=self.command(['git','show',body['source_head']+':docker/railway-preview.Dockerfile'],cwd=work)
            if 'COPY delivery_identity.json' not in docker:raise DeliveryBlocked('preview_docker_identity_required')
            (staging/'Dockerfile').write_text(docker)
            if not body['preview_path'].startswith('/static/owner-preview-docs/'):return staging
        for name in self.git(work,'diff','--name-only',self.pilot['base_head'],body['source_head']).splitlines():
            if name.endswith('.md') and allowed(name):
                target=staging/'backend/app/static/owner-preview-docs'/(name+'.txt');target.parent.mkdir(parents=True,exist_ok=True)
                target.write_text(self.command(['git','show',body['source_head']+':'+name],cwd=work))
        identity=staging/'delivery_identity.json';metadata=json.loads(identity.read_text())
        metadata['files']={p.relative_to(staging).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((staging/'backend').rglob('*')) if p.is_file()}
        identity.write_text(json.dumps(metadata,sort_keys=True));return staging

    def fingerprint(self):
        """Temporary per-probe SSH key; fixed preview target, accepted host trust, no long-lived key."""
        service=self.status();self.config['ssh_user']=service['id']
        folder=self.folder/'access';folder.mkdir(exist_ok=True,mode=0o700);key=folder/'temporary-key'
        if not key.exists():self.command(['ssh-keygen','-q','-t','ed25519','-N','','-C','ALE528-preview-'+self.pilot['draft_id'],'-f',str(key)])
        key.chmod(0o600)
        fingerprint=self.command(['ssh-keygen','-lf',str(key)+'.pub']).split()[1]
        discovered=Path.home()/'.ssh'/('ale528-owner-preview-'+self.pilot['draft_id'])
        for original,destination in [(key,discovered),(key.with_suffix('.pub'),discovered.with_suffix('.pub'))]:
            if destination.exists() and destination.read_bytes()!=original.read_bytes():raise DeliveryBlocked('temporary_ssh_key_name_collision')
            shutil.copyfile(original,destination);destination.chmod(0o600)
        proof=folder/'access.json';proof.write_text(json.dumps({'fingerprint':fingerprint,'local_key':str(discovered),'closed':False}));proof.chmod(0o600)
        # Reconcile our own registration only; no changes to any unrelated keys.
        try:
            listed=self.railway(['ssh','keys','list'])
            if fingerprint not in listed:self.railway(['ssh','keys','add','--key',fingerprint,'--name','ALE-528 Owner preview '+self.pilot['draft_id'][:8]])
            output=self.command(['ssh','-T','-i',str(key),'-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+self.config['ssh_known_hosts'],'-o','ConnectTimeout=10',service['id']+'@ssh.railway.com',shlex.join(['python','-c',FINGERPRINT.replace('MEDIA_MODE',repr(media_check_mode(self.config,self.pilot)))])],timeout=60)
            for line in reversed(output.splitlines()):
                if line.startswith('{'):return json.loads(line)
            raise DeliveryBlocked('preview_fingerprint_missing')
        finally:
            cleanup=subprocess.run([shutil.which('railway') or '/opt/homebrew/bin/railway','ssh','keys','remove',fingerprint],cwd=self.config['linked_directory'],capture_output=True,timeout=40)
            if cleanup.returncode:raise DeliveryBlocked('railway_temporary_access_cleanup_required')
            for path in [key,key.with_suffix('.pub'),discovered,discovered.with_suffix('.pub')]:path.unlink(missing_ok=True)
            proof.write_text(json.dumps({'fingerprint':fingerprint,'closed':True}))

    def verify(self,job):
        self.guard(job);body=json.loads(job['body']);before=self.state.operation(job['id'],'before')['body'];after=self.fingerprint()
        for key in ['sqlite_snapshot','counts','media_check_scope','media_count','media_sha256','signing_state','auth_state']:
            if before[key]!=after[key]:raise DeliveryBlocked('preview_data_or_auth_changed')
        status,raw=self.http('/preview/identity');identity=json.loads(raw)
        if (status!=200 or identity.get('source_head')!=body['source_head'] or not after.get('code_matches_manifest') or identity.get('delivery_issue')!=self.pilot['issue_id'] or identity.get('contract_revision')!=self.pilot['revision']):raise DeliveryBlocked('preview_identity_mismatch')
        if self.http('/health',False)[0]!=401 or self.http('/updates/check')[0]!=404:raise DeliveryBlocked('preview_auth_or_updater_guard_changed')
        self.state.operation(job['id'],'verification','sent',{'before':before,'after':after})
        return {'deployed_head':body['source_head'],'data_preserved':True,'url':self.config['origin']}
