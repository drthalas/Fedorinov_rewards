"""Convert isolated filesystem changes to a reviewable, replayable preview receipt."""
import ast
import difflib
import hashlib
import json
import os
import re
import tempfile


def atomic(path,obj):
    data=json.dumps(obj,ensure_ascii=False,sort_keys=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name,path)


def key(p):
    return {k:p[k] for k in ('base_head','branch','issue_id','revision','contract_hash')}


def edits(path,old,new):
    # The release history tracks exact static labels where possible.
    if path=='backend/app/templates/legacy.html':
        for tag in ('dt','p class="about-team-role"'):
            pattern='<'+tag+r'>[^<\n]{1,120}</'+tag.split()[0]+'>'
            a=re.findall(pattern,old)
            b=re.findall(pattern,new)
            if len(a)==len(b):
                pairs=[(x,y) for x,y in zip(a,b) if x!=y]
                trial=old
                for x,y in pairs:
                    if trial.count(x)!=1:break
                    trial=trial.replace(x,y,1)
                if trial==new:return [dict(path=path,old=x,new=y) for x,y in pairs]
    return [dict(path=path,old=old,new=new)]


def label_test(old,new,edits):
    """Only allow changed string literals matching a visible before/after label."""
    pairs=set()
    for edit in edits:
        if not edit['path'].endswith('.html'):continue
        labels=lambda html:re.findall(r'>([^<>\n{}]{1,160})<',html)
        a,b=labels(edit['old']),labels(edit['new'])
        if len(a)==len(b):pairs.update((x,y) for x,y in zip(a,b) if x!=y and x.strip() and y.strip())
    a,b=ast.parse(old),ast.parse(new)
    for x,y in zip(ast.walk(a),ast.walk(b)):
        if not (isinstance(x,ast.Constant) and isinstance(y,ast.Constant) and
                isinstance(x.value,str) and isinstance(y.value,str) and x.value!=y.value):continue
        if not any(was in x.value and x.value.replace(was,now)==y.value for was,now in pairs):return False
        x.value=y.value
    return bool(pairs) and ast.dump(a)==ast.dump(b)


def rejected_file(path,files):
    # Report only a tracked, known filename. Never echo an arbitrary generated path.
    error=RuntimeError('protected_or_invalid_product_path')
    if path in files and re.fullmatch(r'(?:tests/test_|backend/app/)[a-zA-Z0-9_/-]+\.(?:py|js|css|html)',path):
        error.hint='Do not edit '+path+'. Use a permitted product file or add a new independent test.'
    return error


def proposal(p,files,after,result,allowed,maintenance_copy,copy_only,danger,safe_text):
    if set(files)-set(after):raise RuntimeError('protected_or_invalid_product_path')
    plan=dict(engine='codex-v1',binding=key(p),branch=p['branch'],edits=[],new_tests=[],browser_actions=[],
              **{k:result[k] for k in ('tests','browser_path','absent_text','expect_text','interactive','tier','terminal_calls')})
    if plan['tier'] not in ('T1','T2','T3','T4') or not isinstance(plan['terminal_calls'],int) or plan['terminal_calls']<1:
        raise RuntimeError('codex_invalid_tree')
    if result['interactive']:
        if not result['browser_path'] or not result.get('browser_test'):raise RuntimeError('browser_check_required')
        if safe_text(result['browser_test'])!=result['browser_test']:raise RuntimeError('protected_or_invalid_product_path')
        plan['browser_test']=result['browser_test']
    for path in sorted(after):
        if after[path]==files.get(path):continue
        if not re.fullmatch(r'[\w/-]+(?:\.[\w-]+)+',path) or path.startswith('/') or '..' in path:
            raise RuntimeError('protected_or_invalid_product_path')
        test=re.fullmatch(r'tests/test_[a-zA-Z0-9_]+\.py',path)
        if test:
            if path in ('tests/test_about_release_2041.py','tests/test_ale546_workspace.py','tests/test_ale475_person_import.py') or 'sergey_' in path:
                raise rejected_file(path,files)
            if path in files and not label_test(files[path].decode(),after[path].decode(),plan['edits']):
                raise rejected_file(path,files)
            plan['new_tests'].append(path)
        elif not allowed(path):raise rejected_file(path,files)
        old=files.get(path,b'').decode()
        new=after[path].decode()
        if '\0' in new:raise RuntimeError('codex_invalid_tree')
        changed='\n'.join(line[2:] for line in difflib.ndiff(old.splitlines(),new.splitlines()) if line[:2] in ('+ ','- '))
        if safe_text(changed)!=changed:raise RuntimeError('protected_or_invalid_product_path')
        # Match dangerous code in changed lines. A visible text edit may share a line
        # with unchanged markup such as hrefs and form fields.
        if not test and path.endswith('.html') and copy_only(old,new):
            def markers(text):
                return [m.group().lower() for m in danger.finditer(text)]
            protected=markers(old)!=markers(new)
        else:
            protected=danger.search(changed) or maintenance_copy(path)
        if not test and protected:
            raise RuntimeError('protected_or_network_change_requires_owner')
        plan['edits'].extend(edits(path,old,new))
    if not any(e['path'] not in plan['new_tests'] for e in plan['edits']):raise RuntimeError('codex_empty_change')
    # Explicit replay uses a clean container. T3/T4 also run discovery on the isolated Mac snapshot.
    plan['tests']=[t for t in plan['tests'] if t.replace('.','/')+'.py' not in plan['new_tests']]
    return plan


def materialize(p,plan,files):
    if plan['binding']!=key(p):raise RuntimeError('mini_job_binding_mismatch')
    result={}
    for edit in plan['edits']:
        name=edit['path']
        text=result.get(name,files.get(name,b'').decode())
        if not edit['old']:
            if name in files or name in result:raise RuntimeError('codex_invalid_tree')
            result[name]=edit['new']
        else:
            if text.count(edit['old'])!=1:raise RuntimeError('codex_invalid_tree')
            result[name]=text.replace(edit['old'],edit['new'],1)
    return result


def digest(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True).encode()).hexdigest()
