"""Two-role Mini App preview queue. Queue ends at Railway acceptance, never release."""
from __future__ import annotations
import copy
try:
    from . import sergey_policy as policy, sergey_bundle as bundle
except ImportError:
    import sergey_policy as policy, sergey_bundle as bundle
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid

try:
    from .sergey_intake import Store,Linear,contract,safe_text,equivalent_linear_description,ApiError
    from .sergey_delivery import DeliveryStore,DeliveryBlocked,contract_hash,private_json
    from .sergey_navigation import render,transition,show,load as nav_load
except ImportError:
    from sergey_intake import Store,Linear,contract,safe_text,equivalent_linear_description,ApiError
    from sergey_delivery import DeliveryStore,DeliveryBlocked,contract_hash,private_json
    from sergey_navigation import render,transition,show,load as nav_load

SCHEMA='''CREATE TABLE IF NOT EXISTS preview_queue(
 draft_id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,issue_id TEXT NOT NULL,identifier TEXT NOT NULL,
 revision INTEGER NOT NULL,contract_revision INTEGER NOT NULL,contract_hash TEXT NOT NULL,
 stage TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 0,owner TEXT,fence INTEGER NOT NULL DEFAULT 0,
 lease_until REAL NOT NULL DEFAULT 0,body TEXT NOT NULL,updated REAL NOT NULL);
 CREATE UNIQUE INDEX IF NOT EXISTS one_owner_preview ON preview_queue(active) WHERE active=1;'''
STAGES={'deferred':'Ожидает приёмки предыдущей задачи','queued':'В очереди','planning':'Подготовка реализации','implementing':'В работе','deploying':'Обновляем тестовый стенд','verifying':'Проверяем на тестовом стенде','review':'Готово к проверке','feedback':'Нужны исправления','revision_sync':'Сохранение новой постановки','accept_requested':'Сохраняем приёмку','accepted':'Принято на тестовом стенде','needs_owner':'Нужно решение Александра','blocked':'Остановлено','cancelled':'Отменено'}
TERMINAL={'accepted','cancelled'}


def row(s,draft_id):
    r=s.db.execute('SELECT * FROM preview_queue WHERE draft_id=?',(draft_id,)).fetchone()
    return dict(r) if r else None


def confirmed_mini(s,r):
    """Bind the queue entry to its own confirmed Mini App create receipt."""
    if not r or not policy.role(s,r['user_id']):
        return False
    saved=s.db.execute("""SELECT payload,result FROM outbox
        WHERE key=? AND kind='linear' AND status='sent'""",('linear:'+r['draft_id'],)).fetchone()
    if not saved:return False
    payload=json.loads(saved['payload'])
    result=json.loads(saved['result'] or '{}')
    b=json.loads(r['body'])
    return (payload.get('mini') is True and not payload.get('test_only')
            and payload.get('draft_id')==r['draft_id'] and payload.get('id')==r['issue_id']
            and result.get('id')==r['issue_id'] and result.get('identifier')==r['identifier']
            and b.get('mode')==s.meta('owner_preview_mode') and bool(b.get('confirmation_update')))


def job_id(r):return f"owner-preview:{r['draft_id']}:r{r['revision']}"


def defer_after_acceptance(worker,number,predecessor):
    """Operator-only recovery of an uncommitted attempt. No role or review is granted."""
    s=worker.intake
    with s.transaction():
        bundle.check(s.meta('owner_preview_only')==s.meta('mini_railway_only')=='1'
                     and not bundle.reserved(s) and not s.meta('bundle_hold'))
        def find(n):
            rows=s.db.execute('SELECT * FROM preview_queue WHERE identifier=?',(n,)).fetchall()
            bundle.check(len(rows)==1 and confirmed_mini(s,rows[0]))
            return dict(rows[0])
        r=find(number)
        other=find(predecessor)
        body=json.loads(r['body'])
        check=json.loads(other['body'])
        bundle.check(r['stage']=='needs_owner' and not r['active'] and not body.get('history')
                     and not body.get('source_head') and not body.get('deployed_head')
                     and body.get('blocked_stage')=='planning'
                     and body.get('blocker') in ('actual_diff_requires_owner_decision','protected_or_invalid_product_path')
                     and body['validated']['hash']==r['contract_hash'] and body['mode']==worker.config['mode_id'])
        bundle.check(not worker.state.db.execute('SELECT 1 FROM operations WHERE job_id=?',(job_id(r),)).fetchone())
        base=bundle.read(s,'owner_preview_base')
        bundle.check(other['stage']=='review' and other['active']
                     and check['verified_revision']==other['revision']
                     and check['source_head']==check['deployed_head']==base['current_head']
                     and check['deployment_id']==base['current_deployment'])
        record=dict(id=uuid.uuid4().hex,number=number,revision=r['revision'],contract=r['contract_hash'],
                    previous=body.pop('blocker'),after=other['draft_id'],after_number=predecessor,at=time.time())
        body.pop('blocked_stage')
        body['resume']=record
        bundle.write(s,'preview_resume:'+job_id(r),record)
        bundle.check(worker.update(r,'deferred',body,active=0))
        s.event('preview_deferred',number+' after '+predecessor)


def resume_valid(s,r,body):
    decision=body.get('resume')
    return (bool(decision) and decision==bundle.read(s,'preview_resume:'+job_id(r))
            and r['identifier']==decision['number'] and r['revision']==decision['revision']
            and r['contract_hash']==decision['contract'] and confirmed_mini(s,r))


def activate_deferred(s):
    """Called under the worker's claim transaction after the previous task releases the slot."""
    deferred=s.db.execute("SELECT * FROM preview_queue WHERE stage='deferred' AND active=0 ORDER BY rowid").fetchall()
    if not deferred:return
    base=bundle.read(s,'owner_preview_base')
    for r in deferred:
        body=json.loads(r['body'])
        if not resume_valid(s,r,body):continue
        target=body['resume']
        previous=row(s,target['after'])
        if not previous or previous['identifier']!=target['after_number'] or previous['stage']!='accepted':continue
        if not any(item['key']==target['after'] for item in bundle.parts(s,base)):continue
        s.db.execute("UPDATE preview_queue SET stage='queued',updated=? WHERE draft_id=? AND stage='deferred'",
                     (time.time(),r['draft_id']))
        s.event('preview_retry_queued',r['identifier'])


PREVIEW_STEPS={
    'develop':'Codex разрабатывает изменение',
    'repair':'Codex дорабатывает решение',
    'replay':'Проверяем новые тесты и интерфейс',
    'review':'Проверяем изменения и границы задачи',
    'tests':'Выполняем проверки проекта',
    'publish':'Готовим выкладку на стенд',
    'recheck_publish':'Codex повторно проверяет готовность к выкладке',
    'reconnect':'Повторно проверяем доступность стенда',
}


def stage_label(stage,body):
    if stage=='deferred':
        return 'Ждём приёмки '+body['resume']['after_number']
    if stage in ('queued','planning','implementing','deploying','verifying'):
        label=PREVIEW_STEPS.get(body.get('preview_step'))
        if label:
            attempt=body.get('preview_attempt',0)
            return label+(' · попытка '+str(attempt) if attempt>1 else '')
    return STAGES[stage]


def accepted_message(r,body):
    suffix=' Приёмку выполнил Александр.' if (body.get('acceptance_request') or {}).get('actor')==policy.OWNER_AS_REQUESTER else ''
    return r['identifier']+' · '+STAGES['accepted']+'.'+suffix


def baseline_note(body):
    count=body.get('preview_baseline_failures',0)
    return (f' В исходной версии уже не проходило проверок — {count}. Новых сбоев не обнаружено.' if count else '')


def ready_message(r):
    return (r['identifier']+' · Готово к проверке на тестовом стенде.\n'
            'Откройте «Мои задачи», выберите заявку и нажмите «Посмотреть результат».'+baseline_note(json.loads(r["body"])))


def stop_reason(code):
    if code in ('codex_stage_unavailable','codex_review_stopped','codex_attempts_exhausted'):
        return 'Codex не подтвердил готовность изменений к выкладке. Заявка сохранена.'
    if code=='preview_push_uncertain':return 'Не удалось подтвердить отправку ветки в Git. Повторная отправка остановлена.'
    if code=='preview_stand_unavailable':return 'Не удалось открыть страницу стенда в браузере. Повторная выкладка не требуется.'
    if code=='codex_workspace_failed':return 'Не удалось подготовить изолированную среду Codex на Mac mini. Заявка сохранена.'
    if code in ('codex_terminal_unused','codex_failed','processing_timeout'):return 'Сессия Codex не смогла завершить работу. Заявка сохранена.'
    if code in ('codex_task_incomplete','codex_empty_change'):return 'Codex не подтвердил выполнение задачи после повторной проверки. Заявка сохранена.'
    if code=='codex_browser_failed':return 'Не удалось повторить сценарий в чистом браузере. Выкладка остановлена.'
    if code=='codex_tests_failed':return 'Новые или изменённые тесты не прошли повторную проверку. Выкладка остановлена.'
    if code in ('codex_invalid_tree','codex_receipt_changed'):return 'Состав изменений не совпадает с проверенным результатом Codex. Нужна сверка.'
    if code=='unsafe_browser_route':return 'Проверка остановлена до открытия страницы. Для этого раздела нужен безопасный сценарий проверки.'
    if code=='unsafe_browser_action':return 'Не удалось составить безопасный сценарий для браузера. Заявка сохранена.'
    if code=='preview_browser_timeout':return 'После двух попыток браузер не дождался нужного элемента или результата действия.'
    if code=='preview_removed_text_present':return 'При проверке на странице остался текст, который нужно было убрать.'
    if code=='preview_regression':return 'После изменения появилась новая ошибка проверки или изменился прежний сбой. Выкладка остановлена.'
    if code=='preview_suite_changed':return 'Набор выполненных проверок изменился. Нужна сверка с исходной версией.'
    if code in ('preview_suite_failed','focused_test_missing'):return 'Не удалось подтвердить результат автоматических проверок на временных данных.'
    if code in ('temp_browser_runtime_failed','temp_runtime_timeout'):return 'Не удалось запустить временную копию программы для проверки.'
    if code=='preview_checks_timeout':return 'Проверки на временных данных не завершились вовремя. Заявка сохранена.'
    if code=='preview_database_failed':return 'Временная база не прошла проверку целостности после изменения.'
    if code in ('preview_isolation_failed','preview_sandbox_unavailable','preview_snapshot_invalid'):
        return 'Не удалось подтвердить изоляцию тестовой среды. Проверка остановлена.'
    if code=='preview_menu_mismatch':return 'Ссылка из меню ведёт на другую страницу. Нужно сверить адрес проверки.'
    if code=='preview_probe_unavailable':return 'Стенд не отвечает на проверку версии или доступа. Повторная выкладка не требуется.'
    if code=='preview_verification_failed':return 'Не удалось завершить сверку сборки на стенде. Проверим уже загруженную версию.'
    if code=='preview_page_missing':return 'Страница для проверки не найдена (404). Нужно сверить адрес с меню программы.'
    if code=='preview_page_failed':return 'Не удалось открыть страницу при проверке изменения. Заявка сохранена.'
    if code=='preview_browser_failed':return 'Браузер не подтвердил ожидаемый результат на странице. Заявка сохранена.'
    if code=='preview_checks_failed':return 'Не прошли проверки на временных данных. Заявка сохранена.'
    if code in ('actual_diff_requires_owner_decision','protected_or_invalid_product_path','protected_or_network_change_requires_owner'):
        return 'Не найден допустимый вариант правки без изменения защищённых файлов или операций. Стенд не изменён.'
    if code in ('codex_scope_rejected','codex_protected_proposal'):
        return 'Не удалось подготовить безопасную правку в границах задачи. Стенд не изменён.'
    if code=='codex_qa_rejected':
        return 'После доработки тесты не подтвердили все условия задачи. Стенд не изменён.'
    if code=='accepted_preview_no_longer_deployed':
        return 'На тестовом стенде уже другая версия. Нужна повторная проверка.'
    if code and code.startswith(('preview_linear','mini_')):
        return 'Не удалось сверить постановку. Повторно отправлять заявку не нужно.'
    if code and ('railway' in code or 'deployment' in code or 'preview_identity' in code):
        return 'Не удалось подтвердить обновление тестового стенда. Заявка сохранена.'
    return 'Нужна дополнительная проверка. Заявка сохранена.'


def enqueue_created(s,d,payload,result):
    if (not s.meta('owner_preview_mode') or d.get('owner_preview_mode')!=s.meta('owner_preview_mode') or policy.role(s,d['user_id'])!=d['role']
            or (d['role']!='owner' and not payload.get('mini'))
            or d.get('state')!='created' or not d.get('ui_version') or not d.get('confirmation_update') or not d.get('analyst_transfer_update')
            or payload.get('test_only') or d.get('test_only') or any('TEST/ALE-528' in x['text'] for x in d['sources'])):return
    if s.meta('mini_railway_only')=='1' and (not payload.get('mini') or not d.get('mini')
            or payload['id']!=str(uuid.UUID(d['id'])) or payload['draft_id']!=d['id']):return
    stage='queued' if d['tier'] in (policy.TIERS if payload.get('mini') else ('T1','T2')) else 'needs_owner'
    body={'mode':s.meta('owner_preview_mode'),'tier':d['tier'],'contract':payload['description'],'confirmation_update':d['confirmation_update'],
          'branch':'preview/'+d['id'],'url':result['url'],'history':[],'owner_decisions':[]}
    s.db.execute('INSERT OR IGNORE INTO preview_queue(draft_id,user_id,issue_id,identifier,revision,contract_revision,contract_hash,stage,body,updated) VALUES(?,?,?,?,?,?,?,?,?,?)',
                 (d['id'],d['user_id'],result['id'],result['identifier'],1,d['revision'],contract_hash(payload['description']),stage,json.dumps(body),time.time()))


def card(s,d):
    r=row(s,d['id'])
    if not r:
        candidates=json.loads(s.meta('owner_preview_adoptions','{}'))
        if d['id'] in candidates:return 'Ожидает выбора Owner','Включите ранее подтверждённую задачу в текущий preview-пилот.',False,{},[[{'text':'Включить в Owner-пилот','callback_data':'p:adopt:'+d['id']}]],''
        return None
    if s.meta('archive:'+d['id']):return 'В архиве','Снято со стенда. В следующие выпуски не войдёт.',True,{},[],''
    b=json.loads(r['body']);title=stage_label(r['stage'],b);action='Мы сообщим, когда результат будет готов.'
    cached=s.db.execute('SELECT body FROM task_cache WHERE draft_id=? AND user_id=?',(d['id'],d['user_id'])).fetchone()
    cancelled=cached and json.loads(cached[0])['state']['type']=='canceled'
    if cancelled:return 'Отменено','Сервис сверяет остановку; новых действий не требуется.',True,{'railway':b.get('preview_url')},[],''
    if r['stage']=='deferred':action='После приёмки предыдущего результата бот сам продолжит разработку.'
    elif r['stage']=='queued' and b.get('preview_step')=='reconnect':action='Проверка повторится автоматически.'
    elif r['stage']=='queued':action='Ждёт завершения проверки текущего общего стенда.'
    elif r['stage']=='review':action='Посмотрите результат на тестовом стенде и примите его или отправьте замечания.'
    elif r['stage']=='feedback':action='Добавьте замечания и явно закончите описание; затем подтвердите новую постановку.'
    elif r['stage']=='accepted':action='Результат принят на тестовом стенде.'
    elif r['stage']=='needs_owner':action='Требуется проверка защищённых изменений или границ задачи. Автоматический запуск остановлен.'
    elif r['stage']=='blocked':action=stop_reason(b.get('blocker'))
    if r['stage'] in ('review','accepted'):action+=baseline_note(b)
    links={'railway':b.get('preview_url')};actions=[]
    token=b.get('review_token')
    if r['stage']=='review' and token:
        actions=[[{'text':'Принять на стенде','callback_data':'p:accept:'+token}],[{'text':'Нужны исправления','callback_data':'p:fix:'+token}]]
    elif r['stage']=='feedback':actions=[[{'text':'Продолжить замечания','callback_data':f"u:resume:{d['id']}:{d['revision']}"}]]
    elif r['stage']=='needs_owner':actions=[[{'text':'Решение Owner','callback_data':'p:decision:'+r['draft_id']}]]
    elif r['stage']=='blocked':actions=[[{'text':'Повторить сверку','callback_data':'p:reconcile:'+r['draft_id']}]]
    extra=''
    return title,action,r['stage'] in TERMINAL,links,actions,extra


def feedback_screen(s,user,draft_id):
    d=s.current(user);r=row(s,draft_id)
    if not r:return 'Заявка недоступна.',[]
    if r['stage']=='needs_owner':return 'Требуется решение Owner. Можно уточнить постановку до безопасного T1/T2. Защищённые области в этом режиме не разрешаются.',[[{'text':'Уточнить постановку','callback_data':'p:refine:'+draft_id}]]
    try:from .sergey_ui import show_draft
    except ImportError:from sergey_ui import show_draft
    out=[];show_draft(d,lambda text,inline=None:out.append((text,inline)))
    return out[-1] if out else ('Замечания сохранены.',[])


def begin_feedback(s,user,r,update_id):
    d=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(r['draft_id'],user)).fetchone()[0]);b=json.loads(r['body'])
    d.setdefault('dialogue_history',[]).append({'revision':d['revision'],'analysis':copy.deepcopy(d.get('analysis')),'analyst_transfer_update':d.get('analyst_transfer_update'),
        'confirmation_update':d.get('confirmation_update'),'preview_revision':r['revision'],'deployed_head':b.get('deployed_head'),'feedback_requested_update':update_id,
        'sources':copy.deepcopy(d['sources']),'answers':copy.deepcopy(d['answers']),'from_stage':r['stage'],'active':r['active'],'other_current':s.meta(f'current:{user}')})
    d.update(state='collecting',feedback_for=r['draft_id'],analyst_transfer_update=None,description_finished_update=None)
    d['feedback_context']={'preview_revision':r['revision'],'head':b.get('deployed_head'),'task':b['contract']}
    s.save(d);s.set_meta(f'current:{user}',d['id'])
    s.db.execute("UPDATE preview_queue SET stage='feedback',body=?,updated=? WHERE draft_id=?",(json.dumps(b),time.time(),r['draft_id']))
    transition(s,user,{'name':'stage','feedback_job':r['draft_id']})
    try:from .sergey_ui import collection_actions
    except ImportError:from sergey_ui import collection_actions
    render(s,user,'Опишите замечания voice/текстом/screenshots. Предыдущие материалы остаются в контексте. Новая issue не создаётся. После ввода — «Закончить описание».',
           collection_actions(d))


def cancel_feedback(s,d,update_id):
    r=row(s,d['id']);snapshot=d['dialogue_history'][-1];body=json.loads(r['body'])
    snapshot['cancelled_at']=time.time();snapshot['cancel_update']=update_id;snapshot['cancelled_feedback_sources']=copy.deepcopy(d['sources'])
    d.update(state='created',analysis=copy.deepcopy(snapshot['analysis']),sources=copy.deepcopy(snapshot['sources']),answers=copy.deepcopy(snapshot['answers']),
             analyst_transfer_update=snapshot['analyst_transfer_update'],revision=d['revision']+1)
    d.pop('feedback_for',None);d.pop('feedback_context',None);s.save(d)
    s.db.execute("UPDATE analysis_jobs SET status='superseded' WHERE draft_id=? AND status='pending'",(d['id'],))
    s.db.execute("UPDATE material_jobs SET status='cancelled' WHERE draft_id=? AND status IN ('pending','running')",(d['id'],))
    body['review_token']=uuid.uuid4().hex
    s.db.execute('UPDATE preview_queue SET stage=?,active=?,body=?,updated=? WHERE draft_id=?',(snapshot['from_stage'],snapshot['active'],json.dumps(body),time.time(),d['id']))
    other=snapshot.get('other_current')
    if other and other!=d['id'] and s.db.execute('SELECT 1 FROM drafts WHERE id=? AND user_id=?',(other,d['user_id'])).fetchone():s.set_meta(f"current:{d['user_id']}",other)


def handle_feedback(intake,update,message,callback,user,text):
    s=intake.store
    if not callback or not callback.get('data','').startswith('p:'):return False
    if intake.roles[user]!='owner':return True
    parts=callback['data'].split(':')
    if len(parts)!=3:return True
    action,token=parts[1:]
    if action=='adopt':
        candidates=json.loads(s.meta('owner_preview_adoptions','{}'));candidate=candidates.get(token)
        saved=s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(token,user)).fetchone()
        if not candidate or not saved:return True
        d=json.loads(saved[0])
        if d['state']!='created' or d['revision']!=candidate['contract_revision']:return True
        d['owner_preview_mode']=s.meta('owner_preview_mode');d['preview_adoption_update']=update['update_id'];s.save(d)
        enqueue_created(s,d,candidate['payload'],candidate['result']);candidates.pop(token);s.set_meta('owner_preview_adoptions',json.dumps(candidates))
        render(s,user,'Ранее подтверждённая задача включена в Owner preview-пилот.');return True
    if action=='reconcile':
        r=row(s,token)
        if not r or r['user_id']!=user or r['stage']!='blocked':return True
        b=json.loads(r['body']);stage=b.get('blocked_stage')
        if stage not in {'queued','planning','implementing','deploying','verifying','accept_requested'}:return True
        b.pop('blocker',None);s.db.execute('UPDATE preview_queue SET stage=?,owner=NULL,lease_until=0,body=?,updated=? WHERE draft_id=?',(stage,json.dumps(b),time.time(),token))
        render(s,user,'Сверяю тот же checkpoint. Подтверждённые операции не повторяются.');return True
    if action in {'decision','refine'}:
        r=row(s,token)
        if not r or r['user_id']!=user or r['stage']!='needs_owner':return True
        if action=='refine':begin_feedback(s,user,r,update['update_id'])
        else:transition(s,user,{'name':'preview_feedback','job_id':token});show(s,user)
        return True
    match=s.db.execute("SELECT * FROM preview_queue WHERE user_id=? AND json_extract(body,'$.review_token')=?",(user,token)).fetchone()
    if not match:return True
    r=dict(match);b=json.loads(r['body'])
    if r['stage']!='review':return True
    if action=='fix':begin_feedback(s,user,r,update['update_id'])
    elif action=='accept':
        b['acceptance_request']={'update_id':update['update_id'],'head':b['deployed_head'],'deployment_id':b['deployment_id'],'preview_revision':r['revision'],'at':time.time()}
        s.db.execute("UPDATE preview_queue SET stage='accept_requested',body=?,updated=? WHERE draft_id=? AND stage='review'",(json.dumps(b),time.time(),r['draft_id']))
        render(s,user,'Проверяю результат и сохраняю приёмку на тестовом стенде.')
    return True


def confirm_revision(s,d,update_id):
    r=row(s,d['feedback_for'])
    if not r or r['stage']!='feedback' or r['user_id']!=d['user_id']:raise ValueError('feedback_scope_changed')
    d['feedback_confirmation_update']=update_id;d['state']='confirmed';s.save(d)
    payload=contract(d);payload['description']+='\n\n## Owner preview corrections\n'+f"Preview revision {r['revision']} → {r['revision']+1}. Explicit feedback confirmation update_id={update_id}. Candidate/Windows/main/production disabled.\n"
    s.enqueue(f"preview-revision:{d['id']}:{d['revision']}",'linear_revision',{'draft_id':d['id'],'id':r['issue_id'],'description':payload['description'],'title':payload['title'],'tier':d['tier'],'contract_revision':d['revision'],'preview_revision':r['revision']+1})
    s.db.execute("UPDATE preview_queue SET stage='revision_sync',updated=? WHERE draft_id=?",(time.time(),r['draft_id']))


def complete_revision(s,payload):
    d=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=?',(payload['draft_id'],)).fetchone()[0]);r=row(s,d['id']);b=json.loads(r['body'])
    if r['stage']!='revision_sync' or payload['preview_revision']!=r['revision']+1:
        raise DeliveryBlocked('stale_preview_revision')
    history={'revision':r['revision'],'contract_revision':r['contract_revision'],'contract_hash':r['contract_hash'],
             'contract':b['contract'],'head':b.get('deployed_head'),'deployment_id':b.get('deployment_id')}
    if payload.get('mini'):
        for field in ('acceptance_request','accepted_at','railway_only_acceptance','validated','confirmation_update'):
            history[field]=b.pop(field,None)
        if history['accepted_at']:b['original_base']=b['deployed_head']
        b.update(confirmation_update=d['confirmation_update'],url=d['issue_url'])
        for field in ('deployment_id','verified_revision','source_head','preview_url','data_preserved','assistant','recheck','preview_step','preview_attempt','probe_attempt','resume'):
            b.pop(field,None)
    b['history'].append(history)
    b.update(contract=payload['description'],tier=payload['tier'],base_head=b.get('deployed_head') or b.get('base_head'));b.pop('review_token',None)
    if payload.get('mini'):b.pop('deployed_head',None)
    stage='queued' if payload['tier'] in (policy.TIERS if payload.get('mini') else ('T1','T2')) else 'needs_owner'
    s.db.execute('UPDATE preview_queue SET revision=?,contract_revision=?,contract_hash=?,stage=?,owner=NULL,lease_until=0,body=?,updated=? WHERE draft_id=?',
        (payload['preview_revision'],payload['contract_revision'],contract_hash(payload['description']),stage,json.dumps(b),time.time(),d['id']))
    d['state']='created';s.save(d)


class Facade:
    def __init__(self,worker,r):self.worker=worker;self.r=r
    def operation(self,*a,**k):return self.worker.state.operation(*a,**k)
    def event(self,*a):return self.worker.state.event(*a)
    def progress(self,job,step,attempt):
        s=self.worker.intake
        with s.transaction():
            r=row(s,self.r['draft_id'])
            if (not r or r['owner']!=self.worker.owner or r['fence']!=job['fence']
                    or r['stage'] not in ('planning','implementing') or not r['active']
                    or r['lease_until']<=time.time() or job_id(r)!=job['id']
                    or r['contract_hash']!=self.r['contract_hash']):
                raise DeliveryBlocked('preview_lease_lost')
            body=json.loads(r['body'])
            body.update(preview_step=step,preview_attempt=attempt)
            if not self.worker.update(r,r['stage'],body):raise DeliveryBlocked('preview_lease_lost')
            s.event('preview_progress',job['id']+':'+step+':'+str(attempt))

    def guard(self,job):
        current=row(self.worker.intake,self.r['draft_id'])
        if (not current or current['owner']!=self.worker.owner or current['fence']!=job['fence'] or current['revision']!=self.r['revision'] or current['lease_until']<=time.time()):raise DeliveryBlocked('preview_lease_lost')
        if self.worker.intake.meta('paused')=='1' or self.worker.intake.meta('delivery_paused')=='1':raise DeliveryBlocked('paused')
        issue=self.worker.issue(current)
        if issue['state']['type']=='canceled' and not getattr(self,'allow_cancelled_reconcile',False):raise DeliveryBlocked('preview_issue_cancelled')


class PreviewWorker:
    def __init__(self,config):
        self.config=config;self.intake=Store(Path(config['intake_state']));self.state=DeliveryStore(Path(config['delivery_state']))
        try:from .sergey_steward import Steward
        except ImportError:from sergey_steward import Steward
        self.steward=Steward(self.intake)
        self.owner=uuid.uuid4().hex;self.stop=threading.Event();self.adapters={};self.next_poll=0
        if config.get('general_queue') is not False or config.get('release') is not False or config.get('capabilities')!=['implement','railway_preview']:
            raise DeliveryBlocked('owner_preview_capability_violation')
        self.credentials=private_json(Path(config['credentials']));self.linear=Linear(self.credentials['linear_api_key'],{})
        if int(self.credentials['owner_user_id'])!=config['owner_id']:raise DeliveryBlocked('preview_owner_identity_changed')
        template=private_json(Path(config['template_config']))
        for proof_path in Path(template['work_root']).glob('*/build-r*/access/access.json'):
            proof=json.loads(proof_path.read_text())
            if proof.get('closed'):continue
            local=Path(proof['local_key'])
            if local.parent!=Path.home()/'.ssh' or not re.fullmatch('ale528-owner-preview-[a-f0-9]{32}',local.name):raise DeliveryBlocked('unknown_preview_access_record')
            result=subprocess.run([shutil.which('railway') or '/opt/homebrew/bin/railway','ssh','keys','remove',proof['fingerprint']],capture_output=True,timeout=40)
            if result.returncode:raise DeliveryBlocked('railway_temporary_access_cleanup_required')
            for path in [local,local.with_suffix('.pub'),proof_path.parent/'temporary-key',proof_path.parent/'temporary-key.pub']:path.unlink(missing_ok=True)
            proof['closed']=True;proof_path.write_text(json.dumps(proof))
    def cancel(self):
        self.stop.set()
        self.steward.cancel()
        for adapter in self.adapters.values():adapter.cancel()
    def claim(self):
        with self.intake.transaction():
            if bundle.reserved(self.intake):return None
            r=self.intake.db.execute('SELECT * FROM preview_queue WHERE active=1').fetchone()
            if not r:
                if self.intake.meta('mini_railway_only')=='1':activate_deferred(self.intake)
                candidates=self.intake.db.execute("""SELECT * FROM preview_queue
                    WHERE stage='queued' AND active=0 AND json_extract(body,'$.mode')=?
                    AND json_extract(body,'$.tier') IN ('T1','T2','T3','T4') ORDER BY rowid""",
                    (self.config['mode_id'],))
                mini=self.intake.meta('mini_railway_only')=='1'
                r=next((x for x in candidates if (confirmed_mini(self.intake,x) if mini else x['user_id']==self.config['owner_id'])),None)
            if not r:return None
            r=dict(r)
            if (r['user_id']!=self.config['owner_id'] and not (self.intake.meta('mini_railway_only')=='1' and confirmed_mini(self.intake,r))) or json.loads(r['body'])['mode']!=self.config['mode_id']:raise DeliveryBlocked('preview_mode_job_mismatch')
            if r['stage'] in {'feedback','review','needs_owner','revision_sync'}:return r
            if r['owner']!=self.owner and r['lease_until']>time.time():return None
            if not r['active'] and r['stage']=='queued':
                bundle.extend(self.intake,r)
            self.intake.db.execute('UPDATE preview_queue SET active=1,owner=?,fence=fence+?,lease_until=? WHERE draft_id=?',
                (self.owner,0 if r['owner']==self.owner else 1,time.time()+30,r['draft_id']))
            return row(self.intake,r['draft_id'])
    def heartbeat(self):
        s=Store(Path(self.config['intake_state']))
        try:
            while not self.stop.wait(5):
                s.db.execute('UPDATE preview_queue SET lease_until=? WHERE owner=? AND active=1 AND lease_until>?',(time.time()+30,self.owner,time.time()))
                if s.meta('bundle_release_lock'):
                    s.set_meta('release_worker_pulse',str(time.time()))
        finally:s.db.close()
    def update(self,r,stage,body=None,active=None):
        if active==0 and stage in ('cancelled','needs_owner','blocked'):
            with self.intake.transaction():
                changed=self._update(r,stage,body,active)
                if changed:bundle.cancel_extension(self.intake,r)
                return changed
        return self._update(r,stage,body,active)
    def _update(self,r,stage,body,active):
        return self.intake.db.execute('UPDATE preview_queue SET stage=?,body=?,active=?,updated=? WHERE draft_id=? AND revision=? AND fence=? AND stage=?',
            (stage,json.dumps(body if body is not None else json.loads(r['body'])),r['active'] if active is None else active,time.time(),r['draft_id'],r['revision'],r['fence'],r['stage'])).rowcount==1
    def issue(self,r):
        i=self.linear.call('query($id:String!){issue(id:$id){id identifier description title url parent{id} labels{nodes{id name}} state{id type name} creator{id} team{id} project{id}}}',{'id':r['issue_id']})['issue']
        if not i or i['id']!=r['issue_id'] or i['identifier']!=r['identifier']:raise DeliveryBlocked('preview_linear_identity_changed')
        if self.intake.meta('mini_railway_only')=='1' and i['state']['type']!='canceled':
            try:from .sergey_mini_flow import verify_binding
            except ImportError:from sergey_mini_flow import verify_binding
            d=json.loads(self.intake.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(r['draft_id'],r['user_id'])).fetchone()[0])
            verify_binding(i,r,d,i['state']['id'])
            receipt=json.loads(r['body']).get('validated') or {}
            if (policy.role(self.intake,r['user_id'])!=d['role'] or not confirmed_mini(self.intake,r) or receipt.get('hash')!=r['contract_hash']
                    or receipt.get('revision')!=r['contract_revision'] or receipt.get('issue')!=r['identifier']):
                raise DeliveryBlocked('mini_readback_required')
        if contract_hash(i['description'])!=r['contract_hash']:raise DeliveryBlocked('preview_linear_contract_changed')
        if (i.get('creator',{}).get('id')!='0b34be60-67c7-46a0-925c-607afdc3180d' or i.get('team',{}).get('id')!='cc0f1982-1457-48af-967b-d56a672ee8ae' or i.get('project',{}).get('id')!='d7ae5979-8aa5-4bc9-a6ee-479c898e15c2'):raise DeliveryBlocked('preview_linear_provenance_changed')
        return i
    def sync(self,r,name):
        issue=self.issue(r);target=self.config['linear_states'][name]
        if issue['state']['id']!=target:self.linear.call('mutation($id:String!,$s:String!){issueUpdate(id:$id,input:{stateId:$s}){success}}',{'id':r['issue_id'],'s':target})
        if self.intake.meta('mini_railway_only')=='1':
            saved=self.linear.call('query($id:String!){issue(id:$id){id identifier title url updatedAt state{id name type}}}',{'id':r['issue_id']})['issue']
            if saved['state']['id']!=target:raise DeliveryBlocked('mini_linear_status_not_confirmed')
            self.intake.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',(r['draft_id'],r['user_id'],json.dumps(saved),time.time()))
    def comment(self,r,label,text):
        kind='preview-comment:'+label;key=job_id(r);op=self.state.operation(key,kind);marker='Owner preview receipt '+key+' '+label
        if op and op['status']=='done':return
        data=self.linear.call('query($id:String!){issue(id:$id){comments{nodes{id body}}}}',{'id':r['issue_id']})['issue']['comments']['nodes']
        found=[c for c in data if marker in c['body']]
        if found:self.state.operation(key,kind,'done',{'id':found[0]['id']});return
        if op:raise DeliveryBlocked('linear_preview_comment_uncertain')
        self.state.operation(key,kind,'intent',{'at':time.time()})
        result=self.linear.call('mutation($id:String!,$b:String!){commentCreate(input:{issueId:$id,body:$b}){success comment{id}}}',{'id':r['issue_id'],'b':text+'\n\n'+marker})['commentCreate']
        if not result.get('success'):raise DeliveryBlocked('linear_preview_comment_unconfirmed')
        self.state.operation(key,kind,'done',{'id':result['comment']['id']})
    def finish_mini_acceptance(self,r,body,issue,adapter):
        # This pilot must stay open in Linear. The intake key can read comments
        # and update issues, but cannot create comments. Reconcile legacy intent
        # read-only, and persist the actual Owner action as the acceptance record.
        req=body['acceptance_request']
        if 'actor' in req and not policy.valid_acceptance(self.intake,r['user_id'],req,r['draft_id'],r['contract_hash']):
            raise DeliveryBlocked('preview_acceptance_binding_changed')
        if (issue['state']['id']!=self.config['linear_states']['review']
                or req['preview_revision']!=r['revision'] or r['revision']!=body['verified_revision']
                or req['head']!=body['deployed_head'] or req['head']!=body['source_head']
                or req['deployment_id']!=body['deployment_id']):
            raise DeliveryBlocked('preview_acceptance_binding_changed')
        current=adapter.status()['latestDeployment']
        status,raw=adapter.http('/preview/identity')
        identity=json.loads(raw) if status==200 else {}
        if (current['id']!=req['deployment_id'] or current['status']!='SUCCESS'
                or identity.get('source_head')!=req['head'] or identity.get('delivery_issue')!=r['identifier']
                or identity.get('contract_revision')!=r['revision']):
            raise DeliveryBlocked('accepted_preview_no_longer_deployed')
        key=job_id(r)
        kind='preview-comment:accepted'
        op=self.state.operation(key,kind)
        if op and op['status']!='done':
            marker='Owner preview receipt '+key+' accepted'
            comments=self.linear.call('query($id:String!){issue(id:$id){comments(first:100){nodes{id body} pageInfo{hasNextPage}}}}',
                                      {'id':r['issue_id']})['issue']['comments']
            matches=[c for c in comments['nodes'] if marker in c['body'] and req['head'] in c['body']]
            if len(matches)!=1 or comments['pageInfo']['hasNextPage']:
                self.retry_after=time.time()+30
                return
            self.state.operation(key,kind,'done',{'id':matches[0]['id'],'reconciled':True})
        body.pop('blocker',None)
        body.pop('blocked_stage',None)
        body.update(accepted_at=req['at'],railway_only_acceptance=True)
        with self.intake.transaction():
            saved=row(self.intake,r['draft_id'])
            if (saved['owner']!=self.owner or saved['lease_until']<=time.time()
                    or not confirmed_mini(self.intake,saved)
                    or self.intake.meta('mini_railway_only')!='1'
                    or self.intake.meta('delivery_paused')=='1' or self.intake.meta('paused')=='1'):
                return
            base=json.loads(self.intake.meta('owner_preview_base'))
            if base['current_deployment']!=req['deployment_id'] or base['current_head']!=req['head']:
                raise DeliveryBlocked('accepted_preview_no_longer_deployed')
            if 'actor' in req and not policy.valid_acceptance(self.intake,r['user_id'],req,r['draft_id'],r['contract_hash']):
                raise DeliveryBlocked('preview_acceptance_binding_changed')
            if not self.update(r,'accepted',body,active=0):return
            base.update(head=req['head'],composition=body['composition'])
            bundle.accept_extension(self.intake,r,base,body.get('preview_url'))
            self.intake.set_meta('owner_preview_base',json.dumps(base))
            self.intake.set_meta('owner_preview_status','Принято на тестовом стенде.')
            self.intake.event('mini_railway_accepted',key)
            self.intake.enqueue('preview-accepted:'+key,'telegram',{'chat_id':r['user_id'],'text':accepted_message(r,body)})

    def adapter(self,r):
        key=job_id(r)
        if key not in self.adapters:
            try:from .sergey_preview_executor import DynamicPreviewAdapter
            except ImportError:from sergey_preview_executor import DynamicPreviewAdapter
            body=json.loads(r['body']);base=json.loads(self.intake.meta('owner_preview_base'))
            c=copy.deepcopy(private_json(Path(self.config['template_config'])))
            c.update(expected_deployment=base['current_deployment'],origin=self.config['origin'],playwright_module=self.config['playwright_module'],test_python=self.config['test_python'],dependency_dir=self.config.get('dependency_dir',''),accepted_base_head=body.get('original_base') or base['head'])
            c['pilot']={'issue_id':r['identifier'],'issue_uuid':r['issue_id'],'draft_id':r['draft_id'],'revision':r['revision'],'contract_hash':r['contract_hash'],'base_head':body['base_head'],
                        'tier':body['tier'],'description':body['contract'],'branch':body['branch']}
            if body.get('resume'):
                bundle.check(resume_valid(self.intake,r,body),'mini_job_binding_mismatch')
                c['pilot'].update(resume=body['resume']['id'],resume_feedback=(
                    'The previous attempt stopped during independent review. Start over on this current base. '
                    'Use isolated test fixtures for all required scenarios, including multiple profiles if relevant. '
                    'Do not skip any criterion. Preserve settings, active data and existing tests.'))
            a=DynamicPreviewAdapter(Facade(self,r),c,self.credentials);self.adapters[key]=a
        return self.adapters[key]

    def recover_preview(self,r,stage,body,code):
        if (not getattr(self,'steward',None) or stage not in ('deploying','verifying')
                or self.intake.meta('mini_railway_only')!='1' or not confirmed_mini(self.intake,r)):
            return False
        try:
            from .sergey_steward import recovery_options
        except ImportError:
            from sergey_steward import recovery_options
        deployment=self.state.operation(job_id(r),'deployment')
        if not deployment or not recovery_options(stage,code,True,{}):return False
        binding=bundle.fingerprint([job_id(r),r['contract_hash'],body['source_head'],deployment])
        case=dict(stage=stage,intent=True,risk=body['tier'])
        body['assistant']='diagnose'
        if not self.update(r,stage,body):return True
        try:
            latest=self.adapter(r).status()['latestDeployment']
            evidence=dict(ready=latest['status']=='SUCCESS',matched=latest['id']==deployment['body'].get('id'))
            if stage=='verifying' and not evidence['matched']:return False
        except Exception:
            evidence=dict(offline=True)
        result=self.steward.recover(binding,case,code,evidence)
        if not result or result['action'] not in recovery_options(stage,code,True,evidence):return False
        if self.state.operation(job_id(r),'deployment')!=deployment:return False
        body.update(assistant='recheck',recheck=binding)
        self.update(r,stage,body)
        self.retry_after=time.time()+10
        return True

    def background(self):
        if self.intake.meta('telegram_release_enabled'):
            try:from .sergey_release_live import service
            except ImportError:from sergey_release_live import service
            if service(self):return True
        return bundle.tick(self)

    def verify_base(self,base,check_stand):
        bundle.baseline(base)
        if check_stand:
            try:from .sergey_recheck import live_build
            except ImportError:from sergey_recheck import live_build
            bundle.check(live_build(bundle.identity(base,bundle.parts(self.intake,base)),report_unavailable=True),'bundle_preview_changed')

    def tick(self):
        self.intake.set_meta('owner_preview_worker_heartbeat',str(time.time()));self.intake.set_meta('owner_preview_worker_mode',self.config['mode_id'])
        if self.intake.meta('owner_preview_only')!='1' or self.intake.meta('owner_preview_mode')!=self.config['mode_id']:return
        self.reconcile_notifications()
        counts={x['stage']:x['n'] for x in self.intake.db.execute('SELECT stage,count(*) n FROM preview_queue WHERE user_id=? GROUP BY stage',(self.config['owner_id'],))}
        active=self.intake.db.execute('SELECT identifier,stage,body FROM preview_queue WHERE active=1').fetchone()
        self.intake.set_meta('delivery_status',(active['identifier']+' · '+stage_label(active['stage'],json.loads(active['body'])) if active else 'Нет активных задач.')+f" В очереди: {counts.get('queued',0)}. Приём Сергея: {'открыт' if policy.accepting(self.intake) else 'на паузе'}.")
        if self.intake.meta('paused')=='1' or self.intake.meta('delivery_paused')=='1':return
        if time.time()<getattr(self,'retry_after',0):return
        if self.intake.meta('tier_operation'):
            try:from . import sergey_tiers
            except ImportError:import sergey_tiers
            if sergey_tiers.tick(self):return
        if self.background():return
        r=self.claim()
        if not r:return
        body=json.loads(r['body']);stage=r['stage']
        if self.intake.meta('mini_railway_only')=='1':
            if not confirmed_mini(self.intake,r):return
            if stage=='queued':
                try:from .sergey_mini_flow import preflight
                except ImportError:from sergey_mini_flow import preflight
                if not preflight(self,r):return
                r=row(self.intake,r['draft_id'])
                body=json.loads(r['body'])
        if stage=='revision_sync' or (self.intake.meta('mini_railway_only')=='1' and stage=='feedback'):return
        try:
            if stage in {'feedback','review','needs_owner','revision_sync','blocked'} and time.time()<self.next_poll:return
            if stage in {'feedback','review','needs_owner','revision_sync','blocked'}:self.next_poll=time.time()+10
            issue=self.issue(r)
            if issue['state']['type']=='canceled':
                deployment=self.state.operation(job_id(r),'deployment')
                if deployment and deployment['status']=='started':
                    a=self.adapter(r);a.state.allow_cancelled_reconcile=True
                    try:result=a.deploy({'id':job_id(r),'owner':r['owner'],'fence':r['fence'],'body':r['body']})
                    finally:a.state.allow_cancelled_reconcile=False
                    if not result:return
                    base=json.loads(self.intake.meta('owner_preview_base'));base.update(current_deployment=result['deployment_id'],current_head=body['source_head']);self.intake.set_meta('owner_preview_base',json.dumps(base))
                self.update(r,'cancelled',active=0);return
            if self.intake.meta('mini_railway_only')=='1' and (
                    stage=='accept_requested' or (stage=='blocked' and body.get('blocked_stage')=='accept_requested'
                    and body.get('blocker')=='linear_preview_comment_uncertain')):
                self.finish_mini_acceptance(r,body,issue,self.adapter(r))
                return
            if stage in {'feedback','review','needs_owner','revision_sync','blocked'}:return
            if issue['state']['type']=='completed' and stage=='queued':self.update(r,'cancelled',active=0);return
            if stage=='queued':
                base=json.loads(self.intake.meta('owner_preview_base'))
                if base.get('production_head'):
                    self.verify_base(base,not body.get('history'))
                body.pop('probe_attempt',None)
                body.pop('preview_step',None)
                if not body.get('deployed_head') and not body.get('history'):body['base_head']=base['head'];body['original_base']=base['head']
                body['composition']=list(dict.fromkeys(base['composition']+[r['identifier']]))
                if not self.update(r,'planning',body):return
                self.sync(r,'working');return
            a=self.adapter(r);job={'id':job_id(r),'owner':r['owner'],'fence':r['fence'],'body':json.dumps(body)}
            if body.get('recheck'):
                deployment=self.state.operation(job_id(r),'deployment')
                bundle.check(deployment and body['recheck']==bundle.fingerprint(
                    [job_id(r),r['contract_hash'],body['source_head'],deployment]),'codex_receipt_changed')
            if stage in {'planning','implementing'}:
                self.sync(r,'working')
                body.update(a.implement(job))
                for field in ('preview_step','preview_attempt','resume'):body.pop(field,None)
                self.update(r,'deploying',body)
            elif stage=='deploying':
                base=json.loads(self.intake.meta('owner_preview_base'))
                if base.get('production_head') and not self.state.operation(job['id'],'deployment'):self.verify_base(base,False)
                result=a.deploy(job)
                if result:
                    body.pop('recheck',None)
                    body.update(result)
                    self.update(r,'verifying',body)
                elif body.pop('recheck',None):
                    body.pop('assistant',None)
                    self.update(r,stage,body)
            elif stage=='verifying':
                body.update(a.verify(job));body['verified_revision']=r['revision'];body['preview_url']=self.config['origin']+body.get('preview_path','/legacy?tab=about');body['review_token']=uuid.uuid4().hex
                base=json.loads(self.intake.meta('owner_preview_base'));base.update(current_deployment=body['deployment_id'],current_head=body['deployed_head']);self.intake.set_meta('owner_preview_base',json.dumps(base))
                if body.pop('recheck',None) or body.get('assistant')=='recheck':body['assistant']='recovered'
                self.sync(r,'review');self.update(r,'review',body)
                self.intake.enqueue('preview-ready:'+job_id(r),'telegram',{'chat_id':r['user_id'],'text':ready_message(r)})
            elif stage=='accept_requested':
                request=body['acceptance_request'];current=a.status();status,raw=a.http('/preview/identity')
                if status!=200 or json.loads(raw).get('source_head')!=request['head'] or current['latestDeployment']['id']!=request['deployment_id']:raise DeliveryBlocked('accepted_preview_no_longer_deployed')
                self.comment(r,'accepted','Принято на Railway Owner через Telegram. Preview r'+str(r['revision'])+'; HEAD '+request['head']+'.\nЭто не production и не разрешение candidate/updater/release.')
                self.sync(r,'accepted');base=json.loads(self.intake.meta('owner_preview_base'));base.update(head=request['head'],composition=body['composition']);self.intake.set_meta('owner_preview_base',json.dumps(base))
                body['accepted_at']=time.time();self.update(r,'accepted',body,active=0)
                self.intake.enqueue('preview-accepted:'+job_id(r),'telegram',{'chat_id':r['user_id'],'text':accepted_message(r,body)})
        except ApiError:
            self.retry_after=time.time()+10
            self.intake.set_meta('owner_preview_status','Linear временно недоступен; тот же checkpoint сохранён')
        except Exception as error:
            code=str(error) if re.fullmatch('[a-z_]+',str(error)) else 'preview_operation_failed'
            if stage=='verifying' and code=='preview_operation_failed':
                code='preview_verification_failed'
                self.intake.event('preview_verify_error',job_id(r)+':'+type(error).__name__)
            if code=='paused':return
            mini=self.intake.meta('mini_railway_only')=='1'
            if (mini and stage=='queued' and (isinstance(error,(subprocess.TimeoutExpired,TimeoutError,
                    ConnectionError,subprocess.CalledProcessError)) or code=='bundle_railway_unavailable' or isinstance(error,DeliveryBlocked) and str(error)=='bundle_git_ls-remote')
                    and body.get('probe_attempt',0)<2):
                body['probe_attempt']=body.get('probe_attempt',0)+1
                body['preview_step']='reconnect'
                self.update(r,stage,body)
                self.retry_after=time.time()+5*body['probe_attempt']
                return
            if self.recover_preview(r,stage,body,code):return
            for field in ('assistant','recheck','preview_step','preview_attempt'):
                body.pop(field,None)
            body['blocker']=code;body['blocked_stage']=stage
            need_owner=not mini and code in {'actual_diff_requires_owner_decision','protected_or_invalid_product_path','protected_or_network_change_requires_owner'}
            # A rejected draft with no external effect cannot occupy the shared stand.
            unused=(mini and stage in ('queued','planning','implementing') and not body.get('history')
                    and not body.get('deployed_head') and not body.get('source_head')
                    and not self.state.operation(job_id(r),'preview_push')
                    and not self.state.operation(job_id(r),'deployment'))
            release_slot=unused or (need_owner and not body.get('deployed_head'))
            if not self.update(r,'needs_owner' if need_owner else 'blocked',body,active=0 if release_slot else r['active']):return
            self.intake.enqueue('preview-blocker:'+job_id(r)+':'+code,'telegram',{'chat_id':r['user_id'],'text':r['identifier']+' · '+stop_reason(code)})
    def reconcile_notifications(self):
        # Restore the report after a crash between checkpoint commit and outbox insert.
        # INSERT OR IGNORE preserves known sends and uncertain outcomes.
        for saved in self.intake.db.execute("SELECT * FROM preview_queue WHERE json_extract(body,'$.mode')=?",(self.config['mode_id'],)).fetchall():
            r=dict(saved);body=json.loads(r['body']);stage=r['stage'];key=None;text=None
            if r['user_id']!=self.config['owner_id'] and not (self.intake.meta('mini_railway_only')=='1' and confirmed_mini(self.intake,r)):continue
            if stage=='planning':
                key='preview-start:'+job_id(r);text=r['identifier']+' · Начинаю работу. Сообщу, когда результат можно будет проверить на тестовом стенде.'
            elif stage=='review':
                key='preview-ready:'+job_id(r);text=ready_message(r)
            elif stage=='accepted':
                key='preview-accepted:'+job_id(r);text=accepted_message(r,body)
            elif stage in {'blocked','needs_owner'} and body.get('blocker'):
                code=body['blocker'];key='preview-blocker:'+job_id(r)+':'+code;text=r['identifier']+' · '+stop_reason(code)
            if key:self.intake.enqueue(key,'telegram',{'chat_id':r['user_id'],'text':text})
    def run(self):
        thread=threading.Thread(target=self.heartbeat,daemon=True);thread.start()
        try:
            while not self.stop.is_set():
                try:self.tick()
                except Exception:self.intake.set_meta('owner_preview_status','Ошибка проверки очереди; данные сохранены')
                self.stop.wait(2)
        finally:self.cancel();thread.join(timeout=6)
