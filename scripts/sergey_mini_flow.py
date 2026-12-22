"""Authenticated Mini App workflow. Only the intake outbox writes issues."""
import base64
import hashlib
try:
    from . import sergey_policy as policy, sergey_bundle as bundle, sergey_release as releases, sergey_linear_archive as archive
except ImportError:
    import sergey_policy as policy, sergey_bundle as bundle, sergey_release as releases, sergey_linear_archive as archive
import json
import re
import time
import uuid
from pathlib import Path

try:
    from .sergey_intake import Store, safe_text, classify, PARENT_ID, PROJECT_ID, TEAM_ID, OWNER_LINEAR_ID, LABEL_IDS, BUG_LABEL_ID
    from .sergey_delivery import contract_hash, DeliveryBlocked
    from .sergey_preview import row, STAGES, stop_reason, stage_label, resume_valid
    from .sergey_recheck import binding, live_build
    from .sergey_ui import local_stage
    from . import sergey_tiers as tiers
except ImportError:
    from sergey_intake import Store, safe_text, classify, PARENT_ID, PROJECT_ID, TEAM_ID, OWNER_LINEAR_ID, LABEL_IDS, BUG_LABEL_ID
    from sergey_delivery import contract_hash, DeliveryBlocked
    from sergey_preview import row, STAGES, stop_reason, stage_label, resume_valid
    from sergey_recheck import binding, live_build
    from sergey_ui import local_stage
    import sergey_tiers as tiers


class Invalid(Exception):
    def __init__(self, status, message, **details):
        self.status = status
        self.body = {'error': message, **details}


def require(ok, message='Экран изменился. Проверьте актуальные данные.'):
    if not ok:
        raise Invalid(409, message)


def load(s, user):
    require(s.meta('owner_preview_only')=='1' and policy.role(s,user) is not None
            and s.meta('mini_railway_only')=='1' and s.meta('owner_preview_mode'))
    state=json.loads(s.meta('mini:'+str(user),'null')) or {
        'view':['root'], 'drafts':{}, 'current':None, 'seq':0, 'scratch':{}, 'stack':[]}
    current=draft(state)
    if (current and current.get('phase')=='ready' and current.get('tier')=='T4'
            and current.get('analysis',{}).get('tier')=='T1' and current.get('answers')
            and not current.get('confirmation_update') and not current.get('feedback_for')
            and not s.db.execute('SELECT 1 FROM outbox WHERE key=?',('linear:'+current['id'],)).fetchone()):
        # Refresh the guard on unsubmitted summaries only. No write on GET.
        classify_analysis(current)
    return state


def classify_analysis(d):
    a=d['analysis']
    minimum,reason=classify({'request':' '.join(a['scope']),'answers':d['answers'],'mini':True})
    d['tier']=max(a['tier'],minimum)
    d['tier_reason']=reason if minimum>a['tier'] else a['tier_reason']


def save(s, user, state):
    state['seq'] += 1
    s.set_meta('mini:'+str(user),json.dumps(state,ensure_ascii=False))


def draft(state):
    return state['drafts'].get(state['current'])


def fresh(state,kind="task"):
    key=uuid.uuid4().hex
    state['current']=key
    state['drafts'][key]={'id':key,'kind':kind,'phase':'empty','revision':0,'sources':[],'files':[]}
    state['view']=['draft']


def summary(d):
    a=d['analysis']
    return dict(title=a['title'], tier=d['tier'],steps=a.get('steps',[]), path=a['screen'], change='\n'.join(a['scope']),
                actual=a['actual'], expected=a['expected'], check='\n'.join(a['acceptance']),
                frozen='\n'.join(a['frozen']), details=a['image_observations'])


def contract(d):
    a=summary(d)
    bug=d.get('kind')=='bug'
    author='Александр (права Сергея)' if d.get('user_id')==policy.OWNER_AS_REQUESTER else (
        'Сергей' if d.get('role')=='sergey' else 'Александр (Owner)')
    intro=['## Подтверждённая постановка', a['title'], 'Где меняется — '+a['path'], 'Сейчас — '+a['actual']]
    if bug:
        require(a['steps'],'Уточните шаги воспроизведения.')
        steps='\n'.join(f'{i}. {step}' for i,step in enumerate(a['steps'],1))
        intro=['## Баг',a['title'],'Где возникает — '+a['path'],'## Шаги воспроизведения',steps,'Фактически — '+a['actual']]
    desc='\n\n'.join([*intro,
        'Ожидается — '+a['expected'], 'Объём — '+a['change'],
        'Сохранить — '+a['frozen'], 'Как проверить — '+a['check'],
        '## Происхождение', 'Telegram ALE-528 · @dev_rewards_bot · Mini App · '+author,
        f"Диалог `{d['id']}` · ревизия {d['revision']} · {d['tier']} · релиз {d['base_release']}",
        'Подтверждение в Telegram Mini App `'+d['confirmation_update']+'`',
        'Разрешена только проверка на закрытом Railway. Выпуск запрещён.'])
    if d.get('owner_preview_mode')=='ale537-mirror-v1':
        desc=desc.replace('Telegram ALE-528 · @dev_rewards_bot · Mini App','Учебный контур · @dev_kavaler_bot · Mini App')
    if d.get('feedback_binding'):
        prior=d['feedback_binding']
        desc+='\n\n## Замечание к сборке r'+str(prior['revision'])+'\n\n'+d['feedback'][-1]
        if d.get('feedback_actor')==policy.OWNER_AS_REQUESTER and d.get('user_id')!=policy.OWNER_AS_REQUESTER:
            desc+='\n\nЗамечание отправил Александр в роли Сергея.'
        desc+=f"\n\nПредыдущая редакция {d['previous_revision']}, HEAD `{prior['head']}`. Новая сборка r{prior['revision']+1} требует отдельной приёмки."
    if d.get('release_problem'):
        desc+='\n\n## Проблема после релиза '+d['release_problem']
    if d.get('release_flow'):
        desc=desc.replace('Разрешена только проверка на закрытом Railway. Выпуск запрещён.',
                          'Сначала проверка на закрытом стенде. Выпуск только по отдельному решению в карточке релиза.')
    return dict(id=str(uuid.UUID(d['id'])),draft_id=d['id'],tier=d['tier'],title=a['title'],
                description=desc,test_only=d.get('test_only',False),mini=True,kind=d.get('kind','task'))


# Late actions are display-only in the Railway pilot. Never add them to the action allowlist.
LATE_ACTIONS={
    'accepted':['Разрешить выпуск'],
    'candidate':['Готовим выпуск · Сборка кандидата'],
    'updater':['Проверка через штатное обновление'],
    'publishing':['Публикация'],
    'published':['Всё работает','Сообщить о проблеме'],
    'problem':['Повторить проверку'],
    'verified':['Проверено после релиза'],
}


def accepted_analysis(contract_text):
    fields=dict(line.split(' — ',1) for line in contract_text.splitlines() if ' — ' in line)
    return dict(title=contract_text.splitlines()[2],screen=fields.get('Где меняется',''),
                scope=[fields.get('Объём','')],acceptance=[fields.get('Как проверить','')],
                frozen=[fields.get('Сохранить','')])


def sergey_card(s,user,number):
    """Owner projection of the submitted contract only. Never read the other user's editor."""
    if policy.role(s,user)!='owner':return None
    r=tiers.lookup(s,number)
    if not r or policy.role(s,r['user_id'])!='sergey':return None
    body=json.loads(r['body'])
    contract_text=body['contract']
    if contract_hash(contract_text)!=r['contract_hash']:return None
    stage=r['stage']
    # Stop before provenance, dialogue IDs and any later feedback.
    sections=contract_text.partition('\n\n## Происхождение')[0].split('\n\n')
    if len(sections)<2:return None
    fields=[]
    for section in sections[2:]:
        label,sep,value=section.partition(' — ')
        if sep and label in ('Где меняется','Где возникает','Сейчас','Фактически','Ожидается','Объём','Сохранить','Как проверить'):
            fields.append([label,value])
        elif section=='## Шаги воспроизведения':
            fields.append(['Шаги воспроизведения',''])
        elif fields and fields[-1][0]=='Шаги воспроизведения' and not fields[-1][1]:
            fields[-1][1]=section
    reason=''
    if stage in ('needs_owner','blocked'):
        reason={
            'actual_diff_requires_owner_decision':'Проверка изменений не пройдена. Нужно сверить результат с постановкой и требованиями к тестам.',
            'protected_or_invalid_product_path':'Проверка допустимых файлов не пройдена. Выкладка остановлена.',
            'protected_or_network_change_requires_owner':'Обнаружено защищённое изменение. Выкладка остановлена.',
        }.get(body.get('blocker'),stop_reason(body.get('blocker')))
    preview=None
    if stage in ('review','accepted'):
        base=bundle.read(s,'owner_preview_base')
        if (body.get('verified_revision')==r['revision'] and body.get('deployment_id')
                and body['deployment_id']==base.get('current_deployment') and body.get('source_head')
                and body['source_head']==body.get('deployed_head')==base.get('current_head')):
            try:
                from .sergey_delivery_railway import ORIGIN
                from .sergey_preview_checks import validate_route
            except ImportError:
                from sergey_delivery_railway import ORIGIN
                from sergey_preview_checks import validate_route
            if s.meta('owner_preview_mode')=='ale537-mirror-v1':ORIGIN='https://preview.invalid'
            path=body.get('preview_path')
            if isinstance(path,str) and body.get('preview_url')==ORIGIN+path:
                try:validate_route(dict(browser_path=path))
                except RuntimeError:pass
                else:preview=ORIGIN+path
    return dict(number=number,kind='delegated',title=sections[1],stage=stage,label=stage_label(stage,body),
                tier=body['tier'],revision=r['revision'],fields=fields,reason=reason,preview=preview)


def task_info(s,user):
    tasks=[]
    pins=bundle.read(s,'owner_preview_base').get('pins',{})
    authors=policy.requester_ids(s,user)
    marks=','.join('?' for _ in authors)
    for rec in s.db.execute(f"""SELECT body,user_id FROM drafts WHERE user_id IN ({marks})
            AND json_extract(body,'$.issue_id') IS NOT NULL ORDER BY rowid DESC""",authors):
        d=json.loads(rec[0])
        author=rec[1]
        r=row(s,d['id'])
        if author!=user:
            try:from .sergey_preview import confirmed_mini
            except ImportError:from sergey_preview import confirmed_mini
            if (not r or r['user_id']!=author or d.get('user_id')!=author
                    or d.get('issue_id')!=r['issue_id'] or not confirmed_mini(s,r)):continue
        b=json.loads(r['body']) if r else {}
        cache=s.db.execute('SELECT body FROM task_cache WHERE draft_id=? AND user_id=?',(d['id'],author)).fetchone()
        remote=json.loads(cache[0]) if cache else None
        number=r['identifier'] if r else (remote or {}).get('identifier') or re.search(r'ALE-\d+',d['issue_url'])[0]
        label,action,_,links=local_stage(s,d,remote)
        stage=r['stage'] if r else 'history'
        archived=bundle.read(s,'archive:'+d['id'])
        if archived:
            if archived['item']['revision']!=r['revision']:pins[number]=archived['item']['revision']
            stage,label,action='archived','В архиве','Снято со стенда. В следующие выпуски не войдёт.'
        published=s.meta('released:'+d['id']) or None
        if published:
            stage,label,action='published','Выпущено '+published,'Откройте «Управление релизами» для проверки версии.'
            published_revision=s.meta('released_revision:'+d['id'])
            if published_revision and r and int(published_revision)!=r['revision']:
                pins[number]=int(published_revision)
        if stage=='history' and label.startswith('Выпущено '):
            stage='published'
            tag=re.fullmatch(r'Выпущено (\d+\.\d+\.\d+)',label)
            if tag and links.get('release'):published=tag[1]
        if stage=='review':label='Готово к проверке'
        if stage in ('deploying','verifying','review') and b.get('assistant'):
            try:from .sergey_steward import STATUS
            except ImportError:from sergey_steward import STATUS
            if b['assistant'] in STATUS:action=STATUS[b['assistant']]+' '+action
        if stage=='queued' and d.get('mini'):
            active=s.db.execute('SELECT identifier FROM preview_queue WHERE active=1 AND draft_id!=?',(d['id'],)).fetchone()
            action='Проверка заявки приостановлена. Повторно отправлять её не нужно.' if b.get('validation_error') else ('Стенд занят. Задача ожидает своей очереди.' if active else 'Проверяем постановку перед началом работы.')
        if stage=='queued' and bundle.reserved(s):
            action='Идёт выпуск релиза.' if s.meta('bundle_release_lock') else 'Завершается проверка состава. Очередь продолжит работу автоматически.'
        bound=binding(s,user,d['id']) if d.get('mini') else None
        if stage in ('feedback','revision_sync') and d.get('mini'):
            pending=load(s,user)['drafts'].get(d['id'])
            if pending:
                d={**d,'feedback':pending.get('feedback',[])}
                if stage=='feedback':
                    label='Замечание на уточнении' if pending['phase']=='question' else 'Обработка замечания'
                    action=pending.get('error') or ('Ответьте аналитику.' if pending['phase']=='question' else 'Аналитик проверяет замечание.')
                else:
                    err=s.db.execute("SELECT result FROM outbox WHERE kind='linear_revision' AND status='uncertain' AND json_extract(payload,'$.draft_id')=?",(d['id'],)).fetchone()
                    action='Замечание сохранено. Проверяем, что изменения записаны. Повторно отправлять не нужно.' if err else 'Проверяем изменения.'
                    if err and 'mismatch' in (err[0] or ''):action='Описание изменилось. Работа приостановлена до сверки.'
        a=d.get('analysis') or {}
        if number in pins:
            prior=next(h for h in b['history'] if h['revision']==pins[number])
            a=accepted_analysis(prior['contract'])
            d=dict(d,feedback=[])
        tasks.append(dict(id=d['id'],number=number,kind=d.get('kind','task'),steps=a.get('steps',[]),
            actual=a.get('actual',''),expected=a.get('expected',''),stage=stage,label=label,next=action,published=published,
            title=a.get('title') or (remote or {}).get('title') or d['request'][:110],
            tier=d.get('tier','—') if b.get('category_event') else max(d.get('tier','—'),b.get('actual_tier') or ''),
            tier_reason=(d.get('tier_reason','')+(' Для выпуска по риску кода применяется '+b['actual_tier']+'.'
                         if b.get('actual_tier','')>d.get('tier','') else '')),path=a.get('screen',''),change='\n'.join(a.get('scope',[])),
            check='\n'.join(a.get('acceptance',[])),frozen='\n'.join(a.get('frozen',[])),
            base_release=d.get('base_release'),revision=r['revision'] if r else d['revision'],
            feedback=d.get('feedback',[]),details=a.get('image_observations',[]) if user==author else [],
            shared_task=author!=user,accepted_by_owner=(b.get('acceptance_request') or {}).get('actor')==policy.OWNER_AS_REQUESTER,
            contract_revision=r['contract_revision'] if r else None, history=[h['revision'] for h in b.get('history',[]) if h.get('accepted_at')],
            head=b.get('deployed_head') if stage in ('accepted','review') else None,url=d['issue_url'],linear=(remote or {}).get('state',{}).get('name'),
            preview=b.get('preview_url') if stage in ('review','accepted') else None,token=bound['token'] if bound else None))
    return tasks


def failed_inclusion(s, group):
    """Distinguish a failed include from archive errors, also for older saved failures."""
    number=group.get('error_number')
    if not number or group.get('pending') or group.get('reviewed') or not group.get('text'):
        return None
    item=next((i for i in group['items'] if i['number']==number),None)
    if not item or item['included'] or item['approval'] not in ('not_required','approved'):
        return None
    # The event describes the failed action only. Current permissions, revision
    # and stand are checked again by snapshot(), bundle.request() and guard().
    events=s.db.execute("""SELECT kind,detail FROM events
        WHERE kind IN ('bundle_requested','bundle_failed','bundle_complete')
        ORDER BY id DESC LIMIT 2""").fetchall()
    if len(events)!=2 or events[0][0]!='bundle_failed' or events[1][0]!='bundle_requested':
        return None
    op,_,code=events[0][1].partition(':')
    if not op or events[1][1]!=op+':include':
        return None
    if code=='TimeoutExpired':
        group['text']='Время проверки истекло. Приёмка на стенде сохранена.'
    elif code in bundle.PROBE_ERRORS:
        group['text']='Railway не ответил за три попытки. Приёмка на стенде сохранена.'
    return item


def release_cards(group,tasks):
    """Only show decisions on this build and publications backed by this user's delivery receipts."""
    cards={}
    items=group['items']
    if items:
        # A display-only plan for this exact base. Never renumber a reviewed
        # composition when the public manifest changes independently.
        base=group['release']
        version=re.fullmatch(r'(\d+\.\d+)\.(\d+)',base)
        title=f'Релиз {version[1]}.{int(version[2])+1}' if version else 'Планируемый релиз'
        selected=[dict(number=i['number'],title=i['title']) for i in items if i['included']]
        pending=group.get('pending')
        reviewed=group['reviewed']
        label={'include':'Добавляем задачу…','archive':'Обновляем состав…',
               'review_bundle':'Подтверждаем состав…','developing':'Формируется'}.get(pending)
        if not pending and group.get('retry_item'):
            label='Задача не добавлена'
        elif not pending and 'error_number' in group:
            label='Не удалось изменить состав'
        if not label:
            label='Состав подтверждён и готов к публикации' if reviewed else 'Ожидает подтверждения' if len(selected)==len(items) else 'Формируется'
        if group.get('owner_release') and not pending:
            if group.get('approval_pending'):label='Ожидает согласования Александра'
            elif len(selected)==len(items):label='Состав готов к согласованию'
        if group.get('partial'):label='Ваши задачи в составе'
        cards['current']=dict(title=title,base=base,label=label,items=selected,
                              remaining=len(items)-len(selected),reviewed=reviewed,pending=pending)
        if group.get('owner_release'):
            cards['current'].update(owner_release=True,risk=group['risk'],approval_pending=group.get('approval_pending',False))
            for item in selected:item['tier']=next(i['tier'] for i in items if i['number']==item['number'])
        if group.get('retry_item'):
            item=group['retry_item']
            cards['current']['progress']=item['number']+' · '+item['title']
        if group.get('active_number'):
            cards['current']['progress']=group['active_number']+' · '+STAGES[group['active_stage']]
    history={}
    for task in tasks:
        if task.get('published'):
            history.setdefault(task['published'],[]).append(dict(number=task['number'],title=task['title']))
    for version in sorted(history,key=lambda v:tuple(map(int,v.split('.'))),reverse=True):
        cards[version]=dict(title='Релиз '+version,label='Опубликован',items=history[version],published=True)
    return cards


def pending_create(s,d):
    if not d or d['phase']!='creating' or d.get('feedback_for'):return None
    entry=s.db.execute("SELECT status,updated FROM outbox WHERE key=? AND kind='linear'",('linear:'+d['id'],)).fetchone()
    if not entry or entry['status']=='sent':return None
    reason=s.meta('linear_error:'+d['id']) if entry['status']=='uncertain' else ''
    if reason in ('issue_limit','permission','rate_limit','rejected') or time.time()-entry['updated']>45:
        return {
            'issue_limit':'В Linear достигнут лимит задач. Чтобы продолжить, нужно освободить место или изменить тариф.',
            'possible_issue_limit':'Заявка не найдена в Linear. Возможно, исчерпан лимит бесплатного тарифа. Проверьте лимит задач в настройках Linear.',
            'permission':'Linear не разрешил создать задачу. Нужно проверить права доступа.',
            'rate_limit':'Linear временно ограничил частоту запросов. Создание задачи не подтверждено.',
            'rejected':'Linear отклонил запрос. Нужно проверить данные заявки.'
        }.get(reason,'Создание в Linear не подтверждено. Бот продолжает проверять статус.')
    return 'Проверяем создание заявки…'


def snapshot(s,user):
    st=load(s,user)
    v=st['view']
    if v==['release','current'] and st.get('submitted_release'):
        # Keep the submitter on this execution when the owner approves in another session.
        saved=st['submitted_release']
        run=bundle.read(s,releases.KEY+saved['version'])
        if run.get('plan',{}).get('submission')==saved['action'] and run['plan']['submitted_by']==user:
            v=['release',saved['version']]
    name=v[0]
    d=draft(st)
    phase=d['phase'] if d else None
    tasks=task_info(s,user) if name in ('card','created','list','feedback','bundle','release') or phase=='creating' else []
    t=next((x for x in tasks if x['id']==(v[1] if len(v)>1 else st['current'])),None)
    if name=='draft' and phase=='creating' and t and d.get('feedback_for'):
        name='card'
        v=[name,t['id']]
    elif name=='draft' and phase=='creating' and t:
        name='created'
        v=[name,t['id']]
    key=None
    actions=[]
    text=''
    owner=policy.role(s,user)=='owner'
    opened=policy.accepting(s)
    bug=bool(d and d.get('kind')=='bug' and name in ('draft','details','reset_draft','leave_draft'))
    out={'owner':owner,'admission':opened,'bug':bug}
    switchable=policy.switchable(s,user)
    if switchable:out['operator_view']='owner' if owner else 'sergey'
    if name in ('draft','details') and d and d.get('feedback_submit'):
        out['correction']=d['feedback_binding']['number']
    saved=[dict(id=k,kind=x.get('kind','task'),title=((x.get('analysis') or {}).get('title') or st['scratch'].get(k+':'+str(x['revision'])+':draft') or x.get('request') or 'Новое описание')[:100])
           for k,x in reversed(st['drafts'].items()) if x.get('saved') and x['phase']!='creating']
    group_state=bundle.inspect(s,user) if name in ('card','list','bundle','release','archive','launch','manage','consent') else {}
    retry=None
    if name in ('release','bundle','card'):
        failed=failed_inclusion(s,group_state)
        if failed:
            group_state['retry_item']=failed
            retry=('Повторить добавление '+failed['number'],'include:'+failed['number'])
    if name in ('release','launch') and v[1]=='current':
        plan=releases.launchable(s,user)
        out['can_launch']=bool(plan)
        if plan:out['plan_id']=bundle.fingerprint(plan)
    members={i['number']:i for i in group_state.get('items',[])}
    # On a mixed stand Sergey may request approval for his own high-risk task.
    # The owner still controls the entire composition; never expose other drafts.
    own_requests={}
    if name=='list' and not owner and not members and not bundle.reserved(s) and not bundle.busy(s):
        base=bundle.read(s,'owner_preview_base')
        if base.get('production_head') and base['head']==base.get('current_head'):
            try:own_requests={i['number']:bundle.approval(s,i) for i in bundle.parts(s,base)
                              if policy.can_act(s,user,i['user']) and i['tier'] in ('T3','T4')}
            except (KeyError,DeliveryBlocked):pass
    for task in tasks:
        item=members.get(task['number'])
        if task['number'] in own_requests:task['consent']=own_requests[task['number']]
        if item and task['stage']=='accepted':
            if bundle.single_approval(s):task['release_tier']=item['tier']
            task['included']=item['included']
            task['consent']=item['approval']
            if group_state.get('pending_number')==task['number']:
                task['waiting']=True
            if group_state.get('error_number')==task['number']:
                task['decision_error']=group_state['text']
    if name=='root':
        actions=[('Управление релизами','bundle'),('Создать задачу','new'),('Завести баг','bug'),('Мои задачи','list')]
        if owner:
            actions.append(('Управление разработкой','manage'))
            if bundle.single_approval(s):
                pending=bundle.inspect(s,user)
                if pending.get('approval_pending'):
                    title='Релиз '+releases.target(bundle.read(s,'owner_preview_base'))+' · '+pending['risk']
                    out['approval_title']=title
                    actions.append((title,'release:current'))
        else:
            if switchable:actions.append(('Управление разработкой','manage'))
            if not opened:text=policy.PAUSED
    elif name in ('bundle','release'):
        cards=release_cards(group_state,tasks)
        for run in releases.runs(s):
            entry=releases.card(s,user,run)
            if entry:
                cards[run['plan']['version']]=entry
        cards=dict(sorted(cards.items(),key=lambda x:(x[0]=='current',tuple(int(i) for i in x[0].split('.')) if x[0]!='current' else ()),reverse=True))
        tasks=[]
        t=None
        if name=='bundle':
            out['releases']=[dict(key=k,title=c['title'],base=c.get('base'),label=c['label'],count=len(c['items']),execution=c.get('execution'),
                                  published=bool(c.get('published')),reviewed=bool(c.get('reviewed')),approval_pending=bool(c.get('approval_pending')))
                             for k,c in cards.items()]
            actions=[(c['title'],'release:'+k) for k,c in cards.items()]
            if 'current' not in cards and not s.meta('bundle_release_lock'):
                text=group_state['text']
                actions.extend(group_state['commands'])
        elif v[1] in cards:
            out['release_card']=cards[v[1]]
            if cards[v[1]].get('execution'):
                actions=cards[v[1]].pop('actions')
            if v[1]=='current':
                actions=list(group_state['commands'])
                if retry:actions.insert(0,retry)
                elif (not group_state.get('text') or group_state.get('partial')) and (
                        not group_state.get('pending') or group_state.get('planning')):
                    for item in members.values():
                        if not item['included'] and item['approval'] in ('not_required','approved'):
                            actions.append(('Принять в релиз '+item['number'],'include:'+item['number']))
                            cards['current'].setdefault('available',[]).append(dict(number=item['number'],title=item['title']))
                if plan and plan.get('policy')==bundle.SINGLE_APPROVAL:
                    if owner and group_state.get('preview'):actions.append(('Согласовать','approve_release'))
                elif plan:actions.append(('Выпустить релиз' if plan['risk']<='T2' else 'Подготовить кандидата','launch'))
                text=group_state['text']
                if group_state.get('reviewed') and not plan and owner:
                    text=s.meta('telegram_release_hint')
                if plan and s.meta('telegram_windows_busy')=='1':
                    reason=s.meta('telegram_windows_reason') if owner else ''
                    text=(reason or 'Windows пока недоступен для проверки.')+' Бот дождётся освобождения компьютера.'
                out['preview']=group_state.get('preview')
                if group_state.get('approval_pending'):
                    if not owner:text='Состав отправлен Александру. После согласования бот сам выполнит проверку и выпуск.'
                    elif not plan:text=text or 'Проверяем готовность выпуска. Кнопка согласования появится автоматически.'
                    elif s.meta('owner_preview_mode')=='ale537-mirror-v1':
                        text='«Согласовать» запустит учебный выпуск. Проверка Windows и публикация моделируются.'
                    else:
                        text='«Согласовать» запустит сборку и автоматическую проверку на Windows. После успешной проверки бот опубликует этот же пакет и уведомит вас и Сергея.'
                elif group_state.get('owner_release') and not group_state.get('pending') and not text:
                    text='Уровень выпуска определяется по максимальному риску изменений. Александр согласует весь состав один раз.'
                if group_state.get('pending')=='developing':
                    text=(text+' ' if text else '')+'Подтвердить состав можно после завершения работы на стенде.'
                if ((cards['current']['remaining'] and (not group_state.get('pending') or group_state.get('planning'))) or
                        group_state.get('active_stage')=='review'):
                    actions.append(('Мои задачи','list'))
        else:
            text=group_state['text'] or 'Состав изменился. Вернитесь к списку релизов.'
            actions=[a for a in group_state['commands'] if a[1]=='reconcile']
    elif name=='launch':
        ticket=st.get('launch_ticket',{})
        if plan and not plan.get('policy') and ticket.get('plan')==out['plan_id'] and ticket.get('scope')==s.meta('telegram_release_enabled') and ticket.get('expires',0)>time.time():
            lines=['Релиз '+plan['version']+' · '+plan['risk']]+[i['number']+' · '+i['title'] for i in plan['items']]
            auto=plan['risk']<='T2'
            lines.append('Бот соберёт кандидат, проверит резервную копию и автоматически обновит программу на свободном стенде Windows.' if auto
                         else 'После сборки кандидата выберите автоматическую или личную проверку на Windows.')
            lines.append('При успешной проверке бот автоматически обновит main, опубликует эту версию в GitHub и уведомит Сергея и Александра.' if auto
                         else 'После проверки Windows для публикации потребуется отдельное решение Александра.')
            text='\n\n'.join(lines)
            actions=[('Подтвердить выпуск '+plan['version'] if auto else 'Подтвердить подготовку RC','confirm_launch'),('Отмена','cancel_launch')]
        else:text='Состав изменился или время подтверждения истекло. Вернитесь в карточку.'
    elif name=='consent' and owner:
        item=releases.requests(s).get(v[1])
        if item and bundle.fingerprint(item)==v[2]:
            body=json.loads(row(s,item['key'])['body'])
            text=item['number']+' · '+item['tier']+'\n\n'+body['contract'].split('## Происхождение')[0].strip()
            text+='\n\nРазрешение действует только для этой редакции. Запуск кандидата и публикацию вы подтвердите отдельно.'
            actions=[('Разрешить включение','allow:'+v[1]),('Вернуть на доработку','return:'+v[1]),('Отклонить','reject:'+v[1])]
        else:text='Запрос больше не актуален.'
    elif name=='archive':
        item=members.get(v[1])
        if item and not group_state.get('pending') and not group_state.get('partial') and group_state['version']==v[2]:
            text=item['number']+' · '+item['title']+'\n\nИзменение уйдёт с тестового стенда и не попадёт в будущие выпуски. История сохранится. Остальные выбранные задачи останутся в составе. Итоговый состав нужно будет подтвердить заново.'
            actions=[('Подтвердить перенос в архив','archive_confirm'),('Отмена','archive_cancel')]
        else:
            text='Состав изменился. Откройте его заново.'
            actions=[('Управление релизами','bundle')]
    elif name=='manage' and (owner or switchable):
        out['auto_archive']=archive.view(s)
        if owner:
            actions=[('Приостановить приём задач Сергея','pause_intake')] if opened else [('Возобновить приём задач Сергея','resume_intake')]
            actions.append(('Выключить','archive_off') if out['auto_archive']['enabled'] else ('Включить','archive_on'))
            for n,i in releases.requests(s).items():
                actions.insert(0,('На согласовании · '+n+' · '+i['title'],'consent:'+n))
        if switchable:
            actions.append(('Сергей','view_sergey') if owner else ('Александр','view_owner'))
    elif name=='tier' and owner:
        item=tiers.options(s,user,v[1])
        if item and item['stamp']==v[2] and item['editable']:
            out['tier_item']=item
            text=item['number']+' · '+item['title']
            actions=[(level+' · '+label,'set_tier:'+level) for level,label in tiers.TITLES.items() if level!=item['tier']]
        else:text='Задача изменилась. Вернитесь к списку и откройте её заново.'
    elif name=='list':
        group=st.get('list_kind','task')
        saved[:0]=[dict(id=k,kind=x.get('kind','task'),title=x['analysis']['title'],pending=status)
                   for k,x in reversed(st['drafts'].items()) if (status:=pending_create(s,x))]
        # List only confirmed task summaries. Details use a separate read-only view.
        delegated=[dict(number=i['number'],title=i['title'],kind='delegated',stage='accepted',
                        label='Принято на тестовом стенде',included=i['included'],consent=i['approval'],
                        waiting=group_state.get('pending_number')==i['number'],
                        decision_error=group_state['text'] if group_state.get('error_number')==i['number'] else '')
                   for i in members.values() if owner and i['delegated']]
        if owner:
            known={x['number']:x for x in delegated}
            for other in tiers.delegated(s,user):
                if other['number'] not in known:delegated.append(other)
            for task in tasks+delegated:
                if task['kind']=='delegated':
                    author=tiers.lookup(s,task['number'])
                    if author and author['user_id']==policy.OWNER_AS_REQUESTER:task['operator_created']=True
                item=tiers.options(s,user,task['number'])
                if not item:continue
                task.update(category=item['tier'],category_stamp=item['stamp'],category_floor=item['floor'],
                            category_editable=item['editable'],category_pending=item['pending'])
                error=item['error'] or s.meta('category_error:'+item['number'])
                if error:task['decision_error']=error
        tasks+=delegated
        def category(x):return 'archive' if x.get('stage')=='archived' else x['kind']
        counts={kind:sum(category(x)==kind for x in saved+tasks) for kind in ('task','bug')}
        archived=sum(category(x)=='archive' for x in tasks)
        if archived:counts['archive']=archived
        if delegated:counts['delegated']=len(delegated)
        out.update(list_kind=group,counts=counts)
        saved=[x for x in saved if x['kind']==group]
        tasks=[x for x in tasks if category(x)==group]
        items=[(x['title'],'resume_saved:'+x['id']) for x in saved]+[(x['title'],('inspect:' if x['kind']=='delegated' else 'task:')+x['number']) for x in tasks]
        page=min(v[1],max(0,(len(items)-1)//5))
        v=['list',page]
        actions=items[page*5:page*5+5]+[('Доработки','show_tasks'),('Баги','show_bugs')]
        if archived:actions.append(('Архив','show_archive'))
        if delegated:actions.append(('Задачи Сергея','show_delegated'))
        for _,cmd in items[page*5:page*5+5]:
            if not cmd.startswith(('task:','inspect:')):continue
            number=cmd.split(':',1)[1]
            if owner and next(x for x in tasks if x['number']==number).get('category_editable'):
                actions.append(('Сменить категорию','tier:'+number))
            if own_requests.get(number)=='missing':
                actions.append(('Запросить согласование','ask:'+number))
            if number in members and (not group_state.get('pending') or group_state.get('planning')):
                item=members[number]
                if not item['included']:
                    if item['approval'] in ('not_required','approved'):actions.append(('Принять в релиз','include:'+number))
                    elif item['approval']=='missing' and not owner:actions.append(('Запросить согласование','ask:'+number))
                    elif item['approval']=='pending' and owner:actions.append(('Рассмотреть запрос','consent:'+number))
                if not group_state.get('pending') and not group_state.get('partial'):
                    actions.append(('Добавить в архив','archive:'+number))
        if any(c=='reconcile' for _,c in group_state.get('commands',[])):
            text=group_state['text']
            actions.extend(group_state['commands'])
        if page:actions.append(('Предыдущая страница','prev'))
        if (page+1)*5<len(items):actions.append(('Следующая страница','next'))
    elif name=='draft_choice':
        text='Есть незавершённый черновик. Продолжите его или сохраните и начните новое описание.'
        actions=[('Сохранить и начать новый баг' if st.get('next_kind')=='bug' else 'Сохранить и начать новую задачу','save_and_start'),('Продолжить черновик','resume_draft')]
    elif name=='leave_draft':
        text='Сохранить описание как черновик перед выходом?'
        actions=[('Сохранить черновик и выйти','keep_draft'),('Выйти без сохранения','discard_draft')]
    elif name=='reset_draft':
        text='Начать заново? Текущее описание и подготовленная постановка будут удалены.'
        actions=[('Удалить черновик и начать заново','reset_draft'),('Продолжить черновик','cancel_reset')]
    elif name in ('draft','details'):
        key=d['id']+':'+str(d['revision'])+':'+name
        if name=='details':text='Что нужно изменить или добавить?'
        elif phase=='ready':
            out['draft_summary']=summary(d)
            actions=[('Подтвердить и завести баг' if bug else 'Принять и создать задачу','confirm'),('Внести изменения','details')]
        elif phase=='question':
            out['clarification']=dict(question='\n'.join(d['analysis']['questions']),choices=d.get('choices',[]))
        elif phase=='error':
            text=d['error']
            actions=[('Повторить','retry'),('Добавить детали','details')]
        elif phase in ('transcribing','analyzing','creating'):
            text={'transcribing':'Расшифровываю голос…','analyzing':'Анализирую описание…','creating':'Создаю задачу…'}[phase]
            if bug and phase=='creating':text='Регистрирую баг…'
            if bug and phase=='analyzing':text='Проверяю описание ошибки…'
            if d.get('feedback_submit') and phase=='analyzing':text='Анализирую замечание…'
            status=pending_create(s,d)
            if status and status!='Проверяем создание заявки…':
                out['creation_issue']=status
                text='Заявка сохранена в «Моих задачах». Повторно создавать её не нужно.'
                actions=[('Мои задачи','list')]
        if phase not in ('empty','question') and name=='draft':key=None

    elif name=='sergey_task':
        t=sergey_card(s,user,v[1])
        if not t:text='Задача больше недоступна в этом списке. Вернитесь назад.'
        elif t['preview']:actions=[('Посмотреть на стенде','stand')]
    elif name=='created' and t:
        actions=[('Открыть задачу','open'),('Мои задачи','list')]
    elif name=='card' and t:
        if t['stage']=='review' and t['token']:
            actions=[('Посмотреть результат','stand'),('Принять результат','accept'),('Есть замечания','changes')]
        elif t['stage']=='feedback' and st['drafts'].get(t['id'],{}).get('feedback_submit'):
            actions=[('Продолжить замечание','resume_feedback')]
        elif t['stage'] in LATE_ACTIONS:
            if t['stage']=='accepted':
                # The shared stand remains viewable after later deployments.
                # Only feedback requires a token for the exact current build.
                if retry and retry[1]=='include:'+t['number']:
                    actions.append(retry)
                if t['preview']:actions.append(('Посмотреть на стенде','stand'))
                if t['token']:actions.append(('Есть замечания','changes'))
            if t['stage']=='accepted' and t['number'] in members and not group_state.get('pending') and not group_state.get('partial'):
                actions.append(('В архив','archive:'+t['number']))
            elif t['stage'] not in ('accepted','published'):out['locked']=LATE_ACTIONS[t['stage']]
    elif name=='feedback' and t:
        key='feedback:'+t['id']+':'+str(t['revision'])+':'+st.get('feedback_form','')
        text='Опишите замечания. Проверьте текст перед отправкой.'
        actions=[('Отменить','cancel')]
    mode=[user,s.meta('owner_view_epoch')] if switchable else None
    version=hashlib.sha256(json.dumps([mode,st['seq'],v,t,group_state.get('version'),tasks if name=='list' else None,
                                      out.get('tier_item'),out.get('draft_summary'),out.get('auto_archive'),out.get('releases'),out.get('release_card'),out.get('plan_id'),out.get('creation_issue'),
                                      saved if name=='list' else None,actions,text,opened,s.meta('admission_epoch')],sort_keys=True).encode()).hexdigest()[:24]
    pending=bool(key and st.get('dictation',{}).get('key')==key)
    speech=st.get('speech_result',{})
    if not key or speech.get('key')!=key or pending:speech={}
    return dict(dictating=pending,speech_status=speech.get('message'),speech_id=speech.get('id'),
                view=v,version=version,phase=phase,back=name!='root',text=text,task=t,tasks=tasks,
                drafts=saved,input_key=key,input=st['scratch'].get(key,''),draft_key=st['current'],
                actions=[dict(label=l,command=c) for l,c in actions],
                files=(st.get('feedback_files',[]) if name=='feedback' else d['files'] if d and name in ('draft','details') else []),
                transcript=d.get('transcript') if d and name in ('draft','details') else None,
                draft_options=[dict(label='Начать заново',command='restart')] if name in ('draft','details') and phase!='creating' and not d.get('feedback_submit') else [],**out)


def material(s,user,p):
    kind=p['kind']
    try:raw=base64.b64decode(p['data'],validate=True)
    except Exception:raise Invalid(400,'Не удалось прочитать файл.')
    require(0<len(raw)<=15*1024*1024,'Проверьте размер файла.')
    if kind=='photo':
        ext='png' if raw.startswith(b'\x89PNG\r\n\x1a\n') else 'jpg' if raw.startswith(b'\xff\xd8') else 'webp' if raw[:4]==b'RIFF' and raw[8:12]==b'WEBP' else None
    else:
        ext='ogg' if raw.startswith(b'OggS') else 'webm' if raw.startswith(b'\x1aE\xdf\xa3') else 'mp4' if raw[4:8]==b'ftyp' else 'wav' if raw[:4]==b'RIFF' and raw[8:12]==b'WAVE' else 'mp3' if raw.startswith(b'ID3') or raw[:1]==b'\xff' else None
    require(ext,'Формат файла не поддерживается.')
    sha=hashlib.sha256(raw).hexdigest()
    folder=Path(s.db.execute('PRAGMA database_list').fetchone()[2]).parent/'mini-media'/'uploads'/str(user)
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=folder/(sha+'.'+ext)
    if not path.exists():
        path.write_bytes(raw)
        path.chmod(0o600)
    return path.name


def add_source(d,p,text,files):
    d['revision']+=1
    d['sources'].append(dict(text=text,action=p['id'],files=files.copy(),kind=p.get('kind','text')))
    d['phase']='transcribing' if p.get('kind')=='voice' else 'analyzing'
    d.setdefault('request',text)
    d.pop('error',None)
    if 'TEST/ALE-528' in text:d['test_only']=True


def mutate(s,user,p,*,release_reader,build_check=None):
    # The caller supplies only the verified operator, never an identity from the payload.
    operator=user
    user=policy.interface_user(s,operator)
    cmd=p.get('command')
    require(isinstance(cmd,str))
    request_id=p.get('id','')
    # Old WebViews used input for microphone recordings. Never let that submit a draft.
    if cmd=='input' and p.get('kind')=='voice':cmd='dictate'
    if cmd!='scratch':
        require(isinstance(request_id,str) and re.fullmatch('[a-f0-9-]{36}',request_id))
    switching=cmd in ('view_sergey','view_owner')
    receipt=f'mini-action:{user}:{request_id}'
    if switching:
        require(operator==policy.view_owner(s) and policy.switchable(s,user))
        receipt=f'owner-view-action:{request_id}'
    if request_id and s.meta(receipt):return snapshot(s,user)
    if cmd in ('changes','input','accept'):
        initial=snapshot(s,user)
        if cmd in ('changes','accept') or initial['view'][0]=='feedback':
            require(initial['version']==p.get('version') and initial['task'] and initial['task'].get('id'))
            checked=binding(s,user,initial['task']['id'])
            require(checked and (cmd!='accept' or checked['stage']=='review'))
            try:valid=(build_check or live_build)(checked)
            except Exception:raise Invalid(503,'Стенд не отвечает. Ввод сохранён, повторите проверку.') from None
            require(valid,'Сборка стенда изменилась. Откройте актуальную карточку.')
    if cmd in ('new','bug','confirm','reset_draft','save_and_start') and policy.role(s,user)=='sergey' and not policy.accepting(s):
        raise Invalid(403,policy.PAUSED)
    if cmd=='confirm':
        require(snapshot(s,user)['version']==p.get('version'))
        latest=release_reader()
        if latest!=p.get('release_version'):
            raise Invalid(409,'Релиз изменился. Проверьте версию и подтвердите ещё раз.',release_version=latest)
    if cmd=='archive_on':
        initial=snapshot(s,user)
        require(initial['owner'] and initial['view']==['manage'] and initial['version']==p.get('version'))
        latest=release_reader()
    with s.transaction():
        require(user==policy.interface_user(s,operator),'Роль изменилась. Откройте актуальный экран.')
        if request_id and s.meta(receipt):return snapshot(s,user)
        st=load(s,user)
        screen=snapshot(s,user)
        if cmd in ('new','bug','confirm','reset_draft','save_and_start') and policy.role(s,user)=='sergey' and not policy.accepting(s):
            raise Invalid(403,policy.PAUSED)
        require(p.get('version')==screen['version'])
        require(not screen['dictating'],'Дождитесь расшифровки записи.')
        name=screen['view'][0]
        d=draft(st)
        key=screen['input_key']
        text=safe_text(str(p.get('text','')).strip())
        require(len(text)<=4000)
        if cmd=='scratch':
            require(key and key==p.get('input_key'))
            st['scratch'][key]=text
            if st.get('speech_result',{}).get('key')==key:
                st.pop('speech_result',None)
            s.set_meta('mini:'+str(user),json.dumps(st,ensure_ascii=False))
            return {'ok':True}
        choices={a['command'] for a in screen['actions']+screen['draft_options']}
        if cmd in ('home','back'):
            require(name!='root')
            if name=='feedback':
                st.pop('feedback_files',None)
                st.pop('dictation',None)
                st.pop('speech_status',None)
                st['scratch'].pop(key,None)
                if cmd=='home':st.update(view=['root'],stack=[])
                else:st['view']=['card',screen['task']['id']]
            elif name in ('draft','details') and d.get('feedback_submit'):
                st['view']=['root'] if cmd=='home' else ['card',d['id']]
            elif name in ('draft','details') and d['phase']!='creating' and (cmd=='home' or name=='draft') and (d['sources'] or d['files'] or st['scratch'].get(key)):
                st['leave_from']=st['view']
                d['saved_view']=name
                st['leave_to']=['root'] if cmd=='home' else (st['stack'] or [['root']])[-1]
                st['view']=['leave_draft']
            elif name=='leave_draft':st['view']=st['leave_from']
            elif cmd=='home':st.update(view=['root'],stack=[])
            elif name=='details':st['view']=['draft']
            elif name=='reset_draft':st['view']=st['reset_from']
            else:st['view']=st['stack'].pop() if st['stack'] else ['root']
        elif cmd in ('input','attach','remove','dictate'):
            require(key and name in ('draft','details','feedback'))
            kind=p.get('kind')
            files=st.setdefault('feedback_files',[]) if name=='feedback' else d['files']
            if cmd=='attach':
                require(kind=='photo' and len(files)<4)
                filename=material(s,user,p)
                if filename not in files:files.append(filename)
            elif cmd=='remove':
                require(p.get('file') in files)
                files.remove(p['file'])
            elif cmd=='dictate':
                require(kind=='voice' and p.get('input_key',key)==key and not st.get('dictation'))
                require(s.meta('paused')!='1','Обработка временно приостановлена. Текст сохранён.')
                # One atomic snapshot of the editor and its recording, no analyst job.
                if 'text' in p:st['scratch'][key]=text
                st.pop('speech_result',None)
                st['dictation']=dict(file=material(s,user,p),key=key,id=request_id)
            elif name=='feedback':
                t=screen['task']
                require(not st.get('dictation') and text and kind=='text' and checked==st.get('feedback_binding')==binding(s,user,t['id']))
                source=row(s,t['id'])
                require(source and policy.can_act(s,user,source['user_id']))
                old=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(t['id'],source['user_id'])).fetchone()[0])
                old['feedback_actor']=user
                require(old.get('mini') and not old.get('test_only'))
                require(not s.db.execute('SELECT 1 FROM preview_queue WHERE active=1 AND draft_id!=?',(t['id'],)).fetchone())
                old.update(feedback_for=t['id'],files=files.copy(),feedback_context=summary(old),
                           feedback_binding=checked,previous_revision=old['revision'])
                old.pop('transcript',None)
                old['feedback_context']['instruction']='Новая правка от текущей сборки. Сейчас отображается прежнее ожидаемое значение. В итог включи только последнее замечание и его уточнения.'
                if source['user_id']!=user:
                    # Only the confirmed contract is needed to clarify a shared task.
                    old['sources']=[]
                    old['analysis']['image_observations']=[]
                    old['feedback_context']['details']=[]
                    old.pop('request',None)
                old['feedback_start']=len(old['sources'])
                old.setdefault('feedback',[]).append(text)
                add_source(old,p,text,files)
                old['feedback_submit']=request_id
                st['drafts'][t['id']]=old
                st['current']=t['id']
                st['view']=['draft']
                st.pop('feedback_files',None)
                st['scratch'].pop(key,None)
                bundle.extend(s,row(s,t['id']))
                require(s.db.execute("UPDATE preview_queue SET stage='feedback',active=1,owner=NULL,lease_until=0,updated=? WHERE draft_id=? AND stage=? AND revision=?",
                        (time.time(),t['id'],checked['stage'],checked['revision'])).rowcount==1)
            else:
                require(kind in ('text','photo') and (text or files))
                require(len(d['sources'])<30)
                add_source(d,p,text,files)
                st['view']=['draft']
                st['scratch'].pop(key,None)
        else:
            require(cmd in choices,'Это действие недоступно для текущего экрана или сборки.')
            if cmd in ('keep_draft','discard_draft','reset_draft'):require(p.get('draft_key')==st['current'])
            if cmd=='bundle':
                st.update(view=['bundle'],stack=[['root']])
            elif cmd.startswith('tier:'):
                require(name=='list' and policy.role(s,user)=='owner')
                number=cmd.split(':')[1]
                item=tiers.options(s,user,number)
                require(item and item['editable'])
                st['stack'].append(screen['view'])
                st['view']=['tier',number,item['stamp']]
            elif cmd.startswith('set_tier:'):
                require(name=='tier' and policy.role(s,user)=='owner')
                try:tiers.request(s,user,st['view'][1],cmd.split(':')[1],st['view'][2],request_id)
                except DeliveryBlocked:raise Invalid(409,'Категория или постановка изменилась.') from None
                st['view']=st['stack'].pop()
            elif cmd in ('archive_on','archive_off'):
                require(name=='manage' and policy.role(s,user)=='owner')
                archive.configure(s,user,cmd=='archive_on',request_id,latest if cmd=='archive_on' else None)
            elif cmd.startswith('consent:'):
                n=cmd.split(':')[1]
                item=releases.requests(s).get(n)
                require(item and policy.role(s,user)=='owner')
                st['stack'].append(st['view'])
                st['view']=['consent',n,bundle.fingerprint(item)]
            elif cmd.startswith(('ask:','allow:','return:','reject:')):
                try:releases.decide(s,user,cmd,request_id)
                except DeliveryBlocked:raise Invalid(409,'Запрос изменился.') from None
                if name=='consent':st['view']=st['stack'].pop()
            elif cmd=='approve_release':
                require(name=='release' and st['view']==['release','current'] and policy.role(s,user)=='owner')
                ticket=dict(plan=screen['plan_id'],scope=s.meta('telegram_release_enabled'),expires=time.time()+30)
                try:releases.start(s,user,ticket,request_id,command=cmd)
                except DeliveryBlocked:raise Invalid(409,'Состав изменился. Откройте релиз заново.') from None
                st.update(view=['release',s.meta('bundle_release_lock')],stack=[['root'],['bundle']])
            elif cmd=='launch':
                st['launch_ticket']=dict(plan=screen['plan_id'],scope=s.meta('telegram_release_enabled'),expires=time.time()+300)
                st['stack'].append(st['view'])
                st['view']=['launch','current']
            elif cmd=='cancel_launch':
                st.pop('launch_ticket',None)
                st['view']=st['stack'].pop()
            elif cmd=='confirm_launch':
                try:releases.start(s,user,st.pop('launch_ticket'),request_id)
                except DeliveryBlocked:raise Invalid(409,'Проверка состава устарела. Откройте релиз заново.') from None
                st.update(view=['release',s.meta('bundle_release_lock')],stack=[['root'],['bundle']])
            elif cmd in releases.WINDOWS_ACTIONS or cmd in ('retry_release','authorize_public','verified_release','report_release'):
                version=screen['view'][1]
                if cmd=='report_release':
                    require(policy.accepting(s),policy.PAUSED)
                    if d and d.get('phase')!='creating' and not d.get('saved'):
                        d.update(saved=True,saved_view='draft')
                try:releases.respond(s,user,version,cmd,request_id)
                except DeliveryBlocked:raise Invalid(409,'Результат уже изменился.') from None
                if cmd=='report_release':
                    st['stack'].append(st['view'])
                    fresh(st,'bug')
                    draft(st)['release_problem']=version
            elif cmd.startswith('release:'):
                if cmd=='release:current':st.pop('submitted_release',None)
                st.update(view=['release',cmd.split(':')[1]],stack=[['root'],['bundle']])
            elif cmd.startswith('archive:'):
                st['stack'].append(st['view'])
                st['view']=['archive',cmd.split(':')[1],bundle.inspect(s,user)['version']]
            elif cmd=='archive_cancel':
                st['view']=st['stack'].pop()
            elif cmd.startswith('include:') or cmd in ('review_bundle','archive_confirm','reconcile'):
                if cmd=='reconcile':
                    op=bundle.read(s,'bundle_op')
                    require(policy.role(s,user)=='owner' and op.pop('blocked',None))
                    bundle.write(s,'bundle_op',op)
                else:
                    try:
                        if cmd.startswith('include:'):bundle.request(s,user,'include',cmd.split(':')[1])
                        elif cmd=='archive_confirm':bundle.request(s,user,'archive',st['view'][1])
                        else:
                            op=bundle.request(s,user,cmd,action_id=request_id)
                            if op.get('policy')==bundle.SINGLE_APPROVAL:
                                st['submitted_release']=dict(version=releases.target(op['base']),action=request_id)
                    except DeliveryBlocked:raise Invalid(409,'Состав изменился. Проверьте его заново.') from None
                if cmd=='archive_confirm':
                    st['view']=st['stack'].pop()
                elif cmd.startswith('include:'):
                    if name=='card':
                        st['stack'].append(screen['view'])
                        st['view']=['release','current']
                    else:st['view']=screen['view']
            elif cmd=='manage':
                require(policy.role(s,user)=='owner' or policy.switchable(s,user))
                st.update(view=['manage'],stack=[['root']])
            elif switching:
                require(name=='manage' and operator==policy.view_owner(s))
                role='sergey' if cmd=='view_sergey' else 'owner'
                st.update(view=['root'],stack=[])
                st.pop('launch_ticket',None)
                s.set_meta('owner_view',role)
                s.set_meta('owner_view_epoch',request_id)
                s.event('owner_view_changed',role+' '+request_id)
            elif cmd in ('pause_intake','resume_intake'):
                require(policy.role(s,user)=='owner' and name=='manage')
                s.set_meta('sergey_admission','open' if cmd=='resume_intake' else 'paused')
                s.set_meta('admission_epoch',request_id)
                s.event('sergey_admission',cmd)
            elif cmd in ('new','bug'):
                st['stack']=[['root']]
                st['next_kind']='bug' if cmd=='bug' else 'task'
                if d and not d.get('feedback_submit') and d['phase']!='creating' and not d.get('saved') and (d['sources'] or d['files'] or any(k.startswith(d['id']) and v for k,v in st['scratch'].items())):st['view']=['draft_choice']
                else:fresh(st,st.pop('next_kind'))
            elif cmd=='save_and_start':
                require(d and not d.get('feedback_submit'))
                d['saved']=True
                fresh(st,st.pop('next_kind'))
            elif cmd in ('list','show_tasks','show_bugs','show_archive','show_delegated'):
                if cmd!='list':st['list_kind']={'show_tasks':'task','show_bugs':'bug','show_archive':'archive','show_delegated':'delegated'}[cmd]
                elif name=='created':st['list_kind']=screen['task']['kind']
                elif screen.get('creation_issue'):st['list_kind']=d.get('kind','task')
                elif name=='release':st['list_kind']='task'
                if name=='release':st['stack'].append(st['view'])
                elif name!='list':st['stack']=[['root']]
                st['view']=['list',0]
            elif cmd in ('prev','next'):st['view']=['list',screen['view'][1]+(1 if cmd=='next' else -1)]
            elif cmd.startswith('resume_saved:'):
                st['stack'].append(st['view'])
                st.update(current=cmd.split(':')[1],view=['draft'])
                if draft(st)['phase']!='creating':st['view']=[draft(st).get('saved_view','draft')]
            elif cmd.startswith('inspect:'):
                number=cmd.split(':',1)[1]
                require(name=='list' and screen.get('list_kind')=='delegated' and sergey_card(s,user,number))
                st['stack'].append(screen['view'])
                st['view']=['sergey_task',number]
            elif cmd.startswith('task:') or cmd=='open':
                t=screen['task'] if cmd=='open' else next(x for x in screen['tasks'] if x['number']==cmd[5:])
                require(t['kind']!='delegated')
                st['list_kind']='archive' if t['stage']=='archived' else t['kind']
                if name=='list':st['stack'].append(screen['view'])
                else:st['stack']=[['root'],['list',0]]
                st['view']=['card',t['id']]
            elif cmd in ('keep_draft','discard_draft'):
                require(not d.get('feedback_submit'))
                if cmd=='keep_draft':
                    d['saved']=True
                    st['list_kind']=d.get('kind','task')
                else:del st['drafts'][d['id']]
                st.update(current=None,view=st['leave_to'],stack=[['root']] if st['leave_to'][0]=='list' else [])
            elif cmd=='restart':
                st.update(reset_from=st['view'],view=['reset_draft'])
            elif cmd=='reset_draft':
                require(not d.get('feedback_submit'))
                del st['drafts'][d['id']]
                fresh(st,d.get('kind','task'))
            elif cmd in ('cancel_reset','resume_draft'):st['view']=st['reset_from'] if cmd=='cancel_reset' else ['draft']
            elif cmd=='details':st['view']=['details']
            elif cmd=='retry':
                d['phase']='analyzing'
                d.pop('error',None)
            elif cmd=='confirm':
                require(not s.db.execute("SELECT 1 FROM outbox WHERE key=?",('linear:'+d['id'],)).fetchone(),
                        'Эта заявка уже подтверждена. Проверьте её в «Моих задачах».')
                require(not d.get('test_only') and not d.get('feedback_submit') and d['phase']=='ready')
                require(s.meta('paused')!='1','Приём задач приостановлен.')
                d.update(phase='creating',state='confirmed',user_id=user,role=policy.role(s,user),mini=True,release_flow=True,
                         confirmation_update=request_id,ui_version=2,owner_preview_mode=s.meta('owner_preview_mode'),
                         analyst_transfer_update=d['sources'][-1]['action'],base_release=latest)
                s.save(d)
                s.enqueue('linear:'+d['id'],'linear',contract(d))
            elif cmd=='resume_feedback':
                st['current']=screen['task']['id']
                st['view']=['draft']
            elif cmd=='changes':
                require(checked==binding(s,user,screen['task']['id']))
                st.update(view=['feedback',screen['task']['id']],feedback_binding=checked,feedback_files=[],feedback_form=request_id)
                st.pop('speech_status',None)
            elif cmd=='cancel':
                st.pop('feedback_files',None)
                st.pop('dictation',None)
                st.pop('speech_status',None)
                st['scratch'].pop(key,None)
                st['view']=['card',screen['task']['id']]
            elif cmd=='accept':
                t=screen['task']
                r=row(s,t['id'])
                b=json.loads(r['body'])
                require(policy.can_act(s,user,r['user_id']) and r['stage']=='review' and t['token'] and b['review_token']==t['token'] and r['revision']==t['revision'])
                b['acceptance_request']=dict(update_id=request_id,head=b['deployed_head'],deployment_id=b['deployment_id'],preview_revision=r['revision'],at=time.time())
                if r['user_id']!=user:
                    require(user==policy.OWNER_AS_REQUESTER and operator==policy.view_owner(s))
                    req=b['acceptance_request']
                    req.update(actor=user,operator=operator,task=t['id'],contract=r['contract_hash'])
                    bundle.write(s,'owner-acceptance:'+request_id,req)
                require(s.db.execute("UPDATE preview_queue SET stage='accept_requested',body=?,updated=? WHERE draft_id=? AND stage='review' AND revision=?",
                        (json.dumps(b),time.time(),t['id'],r['revision'])).rowcount==1)
            else:raise Invalid(403,'Выпуск отключён.')
        save(s,user,st)
        s.set_meta(receipt,cmd)
        s.event('mini_action',json.dumps([request_id,cmd,st.get('current'),st['view']]))
        if user==policy.OWNER_AS_REQUESTER:
            s.event('owner_as_requester',request_id+' '+cmd.partition(':')[0])
        return snapshot(s,policy.interface_user(s,operator))


def analyze_next(s,user,engine):
    st=load(s,user)
    speech=st.get('dictation')
    folder=engine.private_dir/'uploads'/str(user)
    if speech:
        message='Не удалось распознать речь. Повторите запись.'
        try:
            words=safe_text(engine.transcribe(folder/speech['file'])['text']).strip()
        except Exception as error:
            words=''
            message={'audio_duration_invalid':'Нужна запись длительностью от 0,25 секунды до трёх минут.',
                     'audio_unintelligible':message}.get(
                         str(error),'Не удалось расшифровать запись. Попробуйте ещё раз или введите текст.')
        with s.transaction():
            st=load(s,user)
            if st.get('dictation')==speech:
                k=speech['key']
                if words:
                    st['scratch'][k]=(st['scratch'].get(k,'').rstrip()+'\n'+words).strip()
                    message='Расшифровка готова. Проверьте текст перед отправкой.'
                st['speech_result']=dict(id=speech.get('id') or uuid.uuid4().hex,key=k,message=message)
                del st['dictation']
                save(s,user,st)
        return True
    d=next((x for x in st['drafts'].values() if x['phase'] in ('analyzing','transcribing')),None)
    if not d:return False
    try:
        for src in d['sources']:
            if src.get('audio') and not src.get('transcription'):
                try:
                    tr=engine.transcribe(folder/src['audio'])
                except Exception as error:
                    if str(error) in ('audio_unintelligible','audio_duration_invalid') and (src.get('text') or src is not d['sources'][-1]):
                        src['ignored_audio']=src.pop('audio')
                        continue
                    raise
                src['transcription']=tr
                src['text']=(src['text']+' '+tr['text']).strip()
                d['transcript']=tr['text']
                if 'TEST/ALE-528' in src['text']:d['test_only']=True
        d['mini']=True
        d['user_id']=user
        head=bundle.read(s,'owner_preview_base').get('production_head')
        if head and hasattr(engine,'root') and getattr(engine,'product_head',None)!=head:
            try:from .sergey_analyst import product_context
            except ImportError:from sergey_analyst import product_context
            engine.context=product_context(engine.root,head)
            engine.product_head=head
        _,a=engine.analyze(d)
        if d.get('kind')=='bug' and a['ready'] and not a.get('steps'):
            a.update(ready=False,questions=['Какие действия приводят к ошибке? Опишите их по порядку.'],choices=[])
        d['analysis']=a
        d['phase']='ready' if a['ready'] else 'question'
        d['choices']=a.pop('choices',[])
        if not a['ready'] and re.search(r'экран|вкладк|раздел', ' '.join(a['questions']),re.I):
            d['choices']=list(dict.fromkeys(d['choices']+['О программе','Кавалеры']))

        d['answers']={k:a[k] for k in ('screen','actual','expected','surface')}
        d['answers'].update(acceptance=' '.join(a['acceptance']),frozen=' '.join(a['frozen']))
        classify_analysis(d)
        if d.get('feedback_submit') and a['ready']:
            if d['tier'] not in policy.TIERS or d.get('test_only'):
                d.update(phase='question',choices=[])
                a['questions']=['Тестовую заявку нельзя отправить в работу.']
            else:
                d['phase']='creating'
    except Exception as e:
        code=str(e) if re.fullmatch('[a-z_]+',str(e)) else type(e).__name__
        s.event('mini_error',code)
        hint={'audio_unintelligible':'Речь не распознана. Добавьте текст или другую запись.',
              'audio_duration_invalid':'Нужна запись до трёх минут. Добавьте текст или другую запись.',
              'processing_timeout':'Истекло время ожидания. Повторите анализ.'}
        d.update(phase='error',error=hint.get(code,'Обработка не завершена. Данные сохранены, попробуйте ещё раз.'))
    with s.transaction():
        st=load(s,user)
        current=st['drafts'].get(d['id'])
        if not current or current['revision']!=d['revision'] or current['phase'] not in ('analyzing','transcribing'):return True
        d['saved']=current.get('saved',False)
        if d.get('feedback_submit') and d['phase']=='creating':
            r=row(s,d['id'])
            require(r['stage']=='feedback' and policy.can_act(s,user,r['user_id']))
            # Media is read from the editor's profile. The confirmed task keeps its author.
            d['user_id']=r['user_id']
            d['confirmation_update']=d['feedback_submit']
            d.pop('feedback_submit')
            d['state']='confirmed'
            payload=contract(d)
            remote=json.loads(s.db.execute('SELECT body FROM task_cache WHERE draft_id=? AND user_id=?',(d['id'],r['user_id'])).fetchone()[0])
            updated=d
            if user!=r['user_id']:
                previous=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(d['id'],r['user_id'])).fetchone()[0])
                updated=dict(d,sources=previous['sources']+d['sources'],feedback_start=len(previous['sources']))
            payload.update(updated_draft=updated,previous_hash=r['contract_hash'],review_state=remote['state']['id'],contract_revision=d['revision'],preview_revision=r['revision']+1)
            s.enqueue(f"preview-revision:{d['id']}:{d['revision']}",'linear_revision',payload)
            s.db.execute("UPDATE preview_queue SET stage='revision_sync' WHERE draft_id=?",(d['id'],))
        st['drafts'][d['id']]=d
        save(s,user,st)
        s.event('mini_analysis',json.dumps([d['id'],d['revision'],d['phase'],d.get('tier')]))
    return True


def process_jobs(path,user,engine,linear,stop):
    s=Store(path)
    try:
        while not stop.is_set():
            try:
                if s.meta('paused')!='1':
                    for actor in user if isinstance(user,tuple) else (user,):
                        if policy.role(s,actor):analyze_next(s,actor,engine)
            except Exception as e:s.event('mini_processing_error',type(e).__name__)
            stop.wait(0.6)
    finally:s.db.close()


def verify_binding(issue,r,d,expected_state):
    expected=contract(d)
    if not issue or issue['id']!=r['issue_id'] or issue['id']!=expected['id'] or issue['identifier']!=r['identifier']:
        raise DeliveryBlocked('mini_issue_identity_mismatch')
    if ((issue.get('parent') or {}).get('id')!=PARENT_ID or (issue.get('team') or {}).get('id')!=TEAM_ID
        or (issue.get('project') or {}).get('id')!=PROJECT_ID or (issue.get('creator') or {}).get('id')!=OWNER_LINEAR_ID):
        raise DeliveryBlocked('mini_provenance_mismatch')
    labels=issue['labels']['nodes']
    if d.get('kind')=='bug' and not any(x['id']==BUG_LABEL_ID and x['name']=='Bug' for x in labels):
        raise DeliveryBlocked('mini_bug_label_missing')
    tiers=[x['name'] for x in labels if re.fullmatch('T[1-4]',x['name'])]
    tier=d['tier']
    if (tier not in policy.TIERS or tiers!=[tier] or not {(tier,LABEL_IDS[tier]),('Telegram ALE-528',LABEL_IDS['origin'])}
            <= {(x['name'],x['id']) for x in labels}):
        raise DeliveryBlocked('mini_labels_mismatch')
    if issue['state']['id']!=expected_state:raise DeliveryBlocked('mini_status_mismatch')
    if (issue['url']!=d['issue_url'] or issue['title']!=expected['title'] or d['revision']!=r['contract_revision']
            or contract_hash(issue['description'])!=r['contract_hash'] or r['contract_hash']!=contract_hash(expected['description'])
            or d.get('test_only') or d['role'] not in ('owner','sergey') or d['user_id']!=r['user_id']):
        raise DeliveryBlocked('mini_confirmed_contract_mismatch')
    a=summary(d)
    if not all(a.get(k) for k in ('title','path','actual','expected','change','check','frozen')) or not re.fullmatch(r'\d+\.\d+\.\d+',d.get('base_release','')):
        raise DeliveryBlocked('mini_incomplete_contract')
    if r['revision']>1 and (not 0<d.get('previous_revision',0)<d['revision']
            or d['feedback_binding']['revision']+1!=r['revision'] or d['feedback_binding']['id']!=d['id']):
        raise DeliveryBlocked('feedback_scope_mismatch')


def preflight(worker,r):
    s=worker.intake
    d=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(r['draft_id'],r['user_id'])).fetchone()[0])
    body=json.loads(r['body'])
    try:
        try:from .sergey_recheck import QUERY
        except ImportError:from sergey_recheck import QUERY
        issue=worker.linear.call(QUERY,{'id':r['issue_id']})['issue']
        if issue['state']['type'] in ('completed','canceled'):
            worker.update(r,'cancelled',active=0)
            return False
        expected='queue' if r['revision']==1 else 'review'
        if body.get('resume'):
            if not resume_valid(s,r,body):raise DeliveryBlocked('mini_job_binding_mismatch')
            expected='working'
        verify_binding(issue,r,d,worker.config['linear_states'][expected])
        if (policy.role(s,r['user_id'])!=d['role'] or d.get('owner_preview_mode')!=worker.config['mode_id'] or body['confirmation_update']!=d['confirmation_update']
                or body['tier']!=d['tier'] or body['contract']!=contract(d)['description']):
            raise DeliveryBlocked('mini_queue_binding_mismatch')
        # Titles may legitimately repeat. The persisted dialogue UUID is unique.
        matches=[]
        cursor=None
        while True:
            children=worker.linear.call('query($id:String!,$after:String){issue(id:$id){children(first:100,after:$after){nodes{id description} pageInfo{hasNextPage endCursor}}}}',
                                        {'id':PARENT_ID,'after':cursor})['issue']['children']
            matches.extend(c['id'] for c in children['nodes'] if d['id'] in (c['description'] or ''))
            if not children['pageInfo']['hasNextPage']:break
            next_cursor=children['pageInfo']['endCursor']
            if not next_cursor or next_cursor==cursor:raise DeliveryBlocked('mini_incomplete_listing')
            cursor=next_cursor
        if matches!=[issue['id']]:raise DeliveryBlocked('mini_duplicate_or_incomplete_listing')
        body['validated']={'at':time.time(),'issue':issue['identifier'],'labels':[x['name'] for x in issue['labels']['nodes']],
                           'status':issue['state']['name'],'hash':r['contract_hash'],'revision':d['revision']}
        body.pop('validation_error',None)
        s.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',(d['id'],d['user_id'],json.dumps(issue),time.time()))
    except Exception as error:
        body['validation_error']='Запуск заблокирован. '+(str(error) if isinstance(error,DeliveryBlocked) else 'Не удалось сверить Linear')
        worker.retry_after=time.time()+12
        worker.update(r,'queued',body)
        return False
    return worker.update(r,'queued',body)
