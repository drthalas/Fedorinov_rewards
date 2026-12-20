"""Release decisions from authenticated Mini App actions, and the serialized worker journal."""
import json
import re
import time
import uuid

try:
    from . import sergey_bundle as b, sergey_policy as policy
    from .sergey_delivery import DeliveryBlocked
except ImportError:
    import sergey_bundle as b, sergey_policy as policy
    from sergey_delivery import DeliveryBlocked

PILOT='1d8931231ed39628fbf604ed9eb3c6b978bb13c9'
VERSION='2.0.41'
KEY='telegram_release:'
STEPS={
    'preflight':'Проверка состава и версии',
    'package':'Сборка релиз-кандидата',
    'channel':'Проверка и размещение кандидата',
    'windows':'Проверка обновления Windows',
    'authorize':'Ожидает решения Александра',
    'merge':'Перенос проверенной сборки в main',
    'tag':'Регистрация версии',
    'record':'Создание черновика выпуска',
    'archive':'Загрузка пакета',
    'manifest':'Загрузка описания обновления',
    'publish':'Публикация',
    'parity':'Проверка доступности обновления',
    'notify_primary':'Уведомление Сергея',
    'notify_copy':'Уведомление Александра',
    'linear':'Сохранение результата в Linear',
    'complete':'Опубликован'
}
ERRORS={
    'bundle_production_changed':'Версия продукта изменилась. Нужна сверка с ручным выпуском.',
    'bundle_preview_changed':'На стенде другая сборка. Нужно заново проверить состав.',
    'bundle_changed':'Изменились состав или приёмки. Требуется сверка.',
    'release_scope_changed':'В Linear изменились условия выпуска.',
    'candidate_conflict':'Канал кандидата изменился или номер версии уже занят.',
    'artifact_changed':'Пакет или описание обновления не совпадает с проверенным экземпляром.',
    'windows_failed':'Не подтверждены обновление, перезапуск или сохранность данных на Windows.',
    'windows_edge_profile':'Edge завершился с кодом 21 до проверки обновления. Не удалось открыть проверочный профиль.',
    'windows_edge_start':'Нет подключения к проверочному окну Edge. Установка ещё не началась.',
    'windows_edge_connect':'Не удалось подключиться к Edge. Установка не запускалась.',
    'windows_edge_page':'Не удалось открыть страницу обновления в Edge. Установка не запускалась.',
    'windows_edge_manifest':'Edge не показал ожидаемое обновление. Установка не запускалась.',
    'windows_edge_checksum':'Не удалось подтвердить контрольную сумму в Edge. Установка не запускалась.',
    'windows_edge_form':'Форма обновления в Edge не готова. Установка не запускалась.',
    'windows_edge_intent':'Не удалось сохранить подтверждение перед установкой. Обновление не запускалось.',
    'windows_busy':'Проверка Windows отложена. Повторим проверку автоматически.',
    'windows_command_failed':'Windows доступен, но отказал в запуске команды проверки.',
    'windows_cleanup_wait':'Ждём завершения подключений и процессов проверки Windows.',
    'windows_cleanup':'Не удалось подтвердить остановку проверочного экземпляра. Публикация приостановлена.',
    'windows_offline':'Нет связи с Windows. Ожидаем подключения.',
    'backup_failed':'Не удалось проверить резервную копию. Установка не начата.',
    'windows_uncertain':'Проверяем установку и перезапуск программы. Повторно запускать обновление не нужно.',
    'windows_installing':'Windows принял запрос обновления. Проверяем перезапуск программы.',
    'windows_verify_timeout':'Версия установлена. Edge не успел завершить проверку. Повторим только проверку без установки.',
    'windows_verify_failed':'Версия установлена. Проверка версии или доступности данных в Edge не прошла.',
    'uncertain':'Нет подтверждения операции. Нужна сверка, повторная отправка запрещена.',
    'github_pending':'GitHub ещё не вернул результат. Проверяем состояние без повторной отправки.',
    'release_conflict':'В GitHub найдена другая версия или изменился main.',
    'linear_changed':'Изменились постановка или статус задачи в Linear.',
    'knowledge_missing':'Нет проверенного описания изменений для выпуска.',
    'notification_uncertain':'Доставка не подтверждена. Перед повтором нужно сверить журнал.',
    'public_parity_pending':'Публичный пакет пока не совпадает с кандидатом.',
    'remote_unavailable':'Сервис временно недоступен. Не удалось завершить сверку.',
    'package_failed':'Сборка или проверка пакета не прошла.',
    'about_contract_changed':'Подписи на вкладке «О программе» не прошли сверку с принятыми изменениями и проверками предыдущего релиза.',
    'paused':'Выполнение приостановлено.',
    'integration_unavailable':'Не удалось проверить подключение к сервисам выпуска.',
    'release_risk_changed':'Уровень риска изменился. Нужна повторная проверка состава.',
    'previous_release_problem':'Сергей сообщил о проблеме в предыдущей версии. Требуется решение Александра.',
}


def owner(s):
    return int(s.meta('owner_preview_owner'))


def notify(s,key,user,text):
    s.enqueue('release:'+key,'telegram',dict(chat_id=user,text=text))


def requests(s):
    if b.reserved(s) or b.busy(s):return {}
    base=b.read(s,'owner_preview_base')
    if not base.get('production_head') or base.get('current_head')!=base['head']:return {}
    try:
        return {i['number']:i for i in b.parts(s,base) if b.approval(s,i)=='pending'}
    except (DeliveryBlocked,KeyError,ValueError):return {}


def decide(s,user,command,request_id):
    verb,n=command.split(':')
    b.check(not b.reserved(s) and not b.busy(s))
    base=b.read(s,'owner_preview_base')
    b.check(base['head']==base['current_head'])
    item=next((i for i in b.parts(s,base) if i['number']==n),None)
    b.check(item and item['tier'] in ('T3','T4') and policy.role(s,item['user'])=='sergey')
    old=b.approval(s,item)
    if verb=='ask':
        b.check(item['user']==user and old=='missing')
        status='pending'
        notify(s,request_id,owner(s),n+' · '+item['tier']+' · Сергей запросил включение в релиз. Откройте «Управление разработкой».')
    else:
        b.check(policy.role(s,user)=='owner' and old=='pending')
        status={'allow':'approved','return':'returned','reject':'rejected'}[verb]
        notify(s,request_id,item['user'],n+' · '+dict(approved='Включение в релиз согласовано.',returned='Нужна доработка перед выпуском.',rejected='Включение в релиз отклонено.')[status])
    record=dict(status=status,actor=user,at=time.time(),request=request_id,item=item)
    b.write(s,'inclusion:'+b.fingerprint(item),record)
    b.write(s,'inclusion_event:'+request_id,record)
    s.event('inclusion_'+status,n)


def target(base):
    major,minor,patch=base['composition'][0].split('.')
    return f'{major}.{minor}.{int(patch)+1}'


def proposal(s,user):
    base=b.read(s,'owner_preview_base')
    hold=b.read(s,'bundle_hold')
    b.check(not b.reserved(s) and not b.busy(s) and base['head']==base['current_head']
            and not hold.get('editing') and hold.get('reviewed') and not s.meta('bundle_error'))
    items=b.parts(s,base)
    stamp=b.fingerprint([base,items])
    b.check(items and b.can_review(s,user,items) and set(hold['decisions'])==set(base['composition'][1:])
            and hold['stamp']==hold['reviewed']['stamp']==stamp and hold['reviewed']['user']==user)
    b.check(all(i['tier'] in policy.TIERS for i in items))
    version=target(base)
    b.check(not s.meta(KEY+version))
    feedback=b.read(s,'release_feedback:'+base['composition'][0])
    b.check(feedback.get('answer')!='problem' or user==owner(s),'previous_release_problem')
    if not s.meta('telegram_pilot_complete'):
        b.check(user==owner(s) and version==VERSION and base['head']==PILOT
                and [(i['number'],i['revision']) for i in items]==[('ALE-549',1),('ALE-551',1),('ALE-553',1)])
    return dict(base=base,items=items,actor=user,version=version,risk=max(i['tier'] for i in items),
                review=b.fingerprint(hold),preview=hold['preview'],stamp=stamp)


def launchable(s,user):
    if not s.meta('telegram_release_enabled') or s.meta('paused')=='1' or s.meta('delivery_paused')=='1':return None
    if time.time()-float(s.meta('telegram_release_heartbeat','0'))>90:return None
    if s.db.execute("SELECT 1 FROM preview_queue WHERE stage='queued'").fetchone():return None
    try:
        plan=proposal(s,user)
        if b.fingerprint(plan)!=s.meta('telegram_release_ready'):return None
        return plan
    except (KeyError,TypeError,ValueError,DeliveryBlocked):return None


def start(s,user,ticket,request_id):
    plan=launchable(s,user)
    b.check(plan and ticket['expires']>time.time() and ticket['plan']==b.fingerprint(plan))
    b.check(ticket.get('scope')==s.meta('telegram_release_enabled'))
    key=uuid.uuid4().hex
    run=dict(id=key,plan=plan,actor=user,at=time.time(),request=request_id,stage='preflight',
             receipts={},intent={},events=[],status='running',scope=s.meta('telegram_release_enabled'))
    b.write(s,KEY+plan['version'],run)
    s.set_meta('bundle_release_lock',plan['version'])
    s.set_meta('telegram_release_ready','')
    s.event('release_authorized',key)


def runs(s):
    return [json.loads(row[0]) for row in s.db.execute("SELECT value FROM meta WHERE key GLOB 'telegram_release:[0-9]*' ORDER BY rowid DESC")]


def card(s,user,run):
    plan=run['plan']
    public='publish' in run['receipts']
    if not public and user not in (run['actor'],owner(s)) and not any(i['user']==user for i in plan['items']):return None
    error=run.get('error')
    step=STEPS[run['stage']]
    label=step
    if public:label='Опубликован' if run['stage']=='complete' else 'Опубликован · '+step
    if run['status']=='blocked':label='Опубликован с ошибкой' if public else 'Выпуск приостановлен'
    if run['status']=='waiting':label='Ожидает проверки Windows' if run['stage']=='windows' or error in ('windows_busy','windows_offline') else 'Повторная сверка'
    progress=step if error else ''
    if not error and run['receipts'].get('windows',{}).get('cleanup'):
        progress='Проверка Windows завершена. Тестовые процессы закрыты.'
    if error:
        progress+='\n'+ERRORS.get(error,'Не удалось завершить этап. Нужна проверка Александра.')
        if user==owner(s) and run.get('detail'):progress+='\n'+run['detail']
    actions=[]
    if run['status']=='blocked' and user==owner(s):
        actions.append(('Повторить сверку','retry_release'))
    if run['stage']=='authorize' and run['status']=='approval' and user==owner(s):
        actions.append(('Разрешить публикацию','authorize_public'))
    if public and 'parity' in run['receipts']:
        feedback=b.read(s,'release_feedback:'+plan['version'])
        progress+=('\n' if progress else '')+{'ok':'Сергей подтвердил работу версии.',
            'problem':'Сергей сообщил о проблеме.'}.get(feedback.get('answer'),'Ожидается подтверждение Сергея.')
        if policy.role(s,user)=='sergey' and not feedback:
            actions.extend([('Обновил, всё работает','verified_release'),('Сообщить о проблеме','report_release')])
    if run['status']=='approval' and user==owner(s):
        progress='Установлена версия '+plan['version']+'. Обновление и данные проверены. Публикация отправит проверенный пакет в GitHub и уведомления обоим получателям.'
    visible=[i for i in plan['items'] if user==owner(s) or i['user']==user]
    if public and not visible:
        visible=[dict(number='Изменение',title=line) for line in run['receipts']['package'].get('public_notes',[])]
    return dict(title='Релиз '+plan['version'],label=label,published=public,execution=True,
                items=[dict(number=i['number'],title=i['title']) for i in visible],
                progress=progress,actions=actions,completed=[STEPS[k] for k in STEPS if k in run['receipts']],
                fingerprint=b.fingerprint(run))


def respond(s,user,version,cmd,request_id):
    run=b.read(s,KEY+version)
    view=card(s,user,run) if run else None
    b.check(view and cmd in {c for _,c in view['actions']})
    if cmd in ('verified_release','report_release'):
        key='release_feedback:'+version
        b.check(policy.role(s,user)=='sergey' and not s.meta(key) and 'parity' in run['receipts'])
        ok=cmd=='verified_release'
        b.write(s,key,dict(answer='ok' if ok else 'problem',at=time.time(),user=user,request=request_id))
        notify(s,'feedback:'+version,owner(s),'Версия '+version+(' · Сергей подтвердил, что всё работает.' if ok else ' · Сергей сообщил о проблеме.'))
        return
    b.check(user==owner(s) and s.meta('bundle_release_lock')==version)
    if cmd=='authorize_public':
        b.check(run['status']=='approval' and run['stage']=='authorize' and 'windows' in run['receipts'])
        run['production']=dict(request=request_id,user=user,at=time.time(),artifact=b.fingerprint(run['receipts']['windows']))
    else:
        b.check(cmd=='retry_release' and run['status']=='blocked')
    run.update(status='running',error=None,retry_at=0)
    run.pop('since',None)
    b.write(s,KEY+version,run)


class Wait(Exception):
    pass


def require_pass(run):
    p=run['plan']
    gate=run['receipts']['windows']
    package=run['receipts']['package']
    b.check(gate.get('sha256')==package['sha256'] and gate.get('package_head')==package['head']
            and gate.get('previous')==p['base']['composition'][0] and gate.get('version')==p['version']
            and all(gate.get(k) is True for k in ('backup','writers','restart','data','parity','ui','success')),'windows_failed')
    b.check(gate.get('cleanup') is True,'windows_cleanup')


def active(s,run):
    p=run['plan']
    b.check(s.meta('bundle_release_lock')==p['version'] and not b.busy(s) and not s.meta('bundle_op'))
    b.check(s.meta('telegram_release_enabled')==run['scope'] and run['scope']
            and s.meta('mini_railway_only')=='1' and s.meta('owner_preview_only')=='1')
    b.check(s.meta(f"mini-action:{run['actor']}:"+run['request'])=='confirm_launch')
    b.check(p['version']==target(p['base']) and p['stamp']==b.fingerprint([p['base'],p['items']]))
    b.check(b.read(s,'owner_preview_base')==p['base'] and b.parts(s,p['base'])==p['items']
            and b.can_review(s,run['actor'],p['items']) and p['actor']==run['actor']
            and b.fingerprint(b.read(s,'bundle_hold'))==p['review'])
    b.check(max(i['tier'] for i in p['items'])==p['risk'])
    b.check(s.meta('paused')!='1' and s.meta('delivery_paused')!='1','paused')


def complete(s,run):
    p=run['plan']
    package=run['receipts']['package']
    old=p['base']
    for i in p['items']:
        s.set_meta('released:'+i['key'],p['version'])
        s.set_meta('released_revision:'+i['key'],str(i['revision']))
    # Product code and the metadata-only packaging commit have the same deployed
    # feature tree. A new task starts at the published commit, verifies the old
    # stand identity, and replaces it only on successful preview deployment.
    new=dict(head=package['head'],current_head=old['current_head'],production_head=package['head'],
             current_deployment=old['current_deployment'],composition=[p['version']],
             released_preview=b.identity(old,p['items']))
    b.write(s,'owner_preview_base',new)
    b.write(s,'bundle_hold',{})
    s.set_meta('bundle_release_lock','')
    s.set_meta('telegram_pilot_complete',run['id'])
    s.event('release_complete',run['id'])


def tick(worker,adapter):
    """Single launchd worker. Durable intent before mutation, verify the external outcome before advancing."""
    s=worker.intake
    version=s.meta('bundle_release_lock')
    if not version:return False
    run=b.read(s,KEY+version)
    if not run or run['status'] in ('blocked','approval','complete') or run.get('retry_at',0)>time.time():return True
    stage=run['stage']
    def save():
        b.write(s,KEY+version,run)
    try:
        active(s,run)
        if stage=='authorize':
            require_pass(run)
            if run['plan']['risk']>'T2':
                if not run.get('production'):
                    with s.transaction():
                        run['status']='approval'
                        notify(s,'production:'+run['id'],owner(s),'Windows проверен. В «Управлении релизами» требуется решение о публикации '+version+'.')
                        save()
                    return True
                a=run['production']
                b.check(a['user']==owner(s) and a['artifact']==b.fingerprint(run['receipts']['windows'])
                        and s.meta(f"mini-action:{a['user']}:"+a['request'])=='authorize_public')
            receipt=dict(at=time.time(),mode='automatic' if run['plan']['risk']<='T2' else 'owner')
        else:
            if stage in list(STEPS)[5:]:
                require_pass(run)
                b.check('authorize' in run['receipts'])
            adapter.check(run)
            receipt=adapter.reconcile(stage,run)
            if receipt is None:
                active(s,run)
                if stage in ('record','archive','manifest','publish') and stage in run['intent']:
                    if time.time()-run['intent'][stage]<120:raise Wait('github_pending')
                if stage in run['intent'] and stage in ('record','notify_primary','notify_copy'):
                    raise DeliveryBlocked('uncertain')
                if stage not in run['intent']:
                    run['intent'][stage]=time.time()
                    save()
                receipt=adapter.execute(stage,run)
                if receipt is None:receipt=adapter.reconcile(stage,run)
                if receipt is None and stage in ('record','archive','manifest','publish'):
                    raise Wait('github_pending')
            b.check(receipt,'uncertain')
            if stage in ('notify_primary','notify_copy'):b.check(receipt.get('message_id'),'notification_uncertain')
        with s.transaction():
            active(s,run)
            run['receipts'][stage]=receipt
            if stage=='windows':require_pass(run)
            run['events'].append(dict(stage=stage,at=time.time()))
            run.update(stage=list(STEPS)[list(STEPS).index(stage)+1],error=None,retry_at=0,status='running')
            run.pop('since',None)
            if run['stage']=='complete':
                complete(s,run)
                run['status']='complete'
            save()
    except Exception as exc:
        # Never persist raw exceptions or release a partially published job.
        run=b.read(s,KEY+version)
        code=str(exc) if isinstance(exc,(DeliveryBlocked,Wait)) and re.fullmatch('[a-z_]{1,80}',str(exc)) else 'check_failed'
        retry=isinstance(exc,Wait) or type(exc).__name__ in ('ReadRetry','ApiError','TimeoutExpired','URLError')
        if retry and not isinstance(exc,Wait):code='remote_unavailable'
        if run.get('error')!=code and code in ('windows_verify_timeout','windows_installing'):
            run['since']=time.time()
        run.setdefault('since',time.time())
        retry=retry and (code in ('windows_busy','windows_offline','windows_cleanup_wait') or time.time()-run['since']<600)
        run.update(error=code,detail=getattr(exc,'detail',''),status='waiting' if retry else 'blocked',retry_at=time.time()+20)
        if not retry:
            run['events'].append(dict(stage=stage,at=time.time(),error=code))
            notify(s,'blocked:'+run['id']+':'+stage+':'+code,owner(s),
                   'Релиз '+version+' · '+STEPS[stage]+'. '+ERRORS.get(code,'Требуется сверка.'))
        save()
    return True
