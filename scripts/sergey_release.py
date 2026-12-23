"""Release decisions from authenticated Mini App actions, and the serialized worker journal."""
import json
import re
import time
import uuid
from contextvars import ContextVar

try:
    from . import sergey_bundle as b, sergey_policy as policy, sergey_steward as steward
    from .sergey_delivery import DeliveryBlocked
except ImportError:
    import sergey_bundle as b, sergey_policy as policy, sergey_steward as steward
    from sergey_delivery import DeliveryBlocked

PILOT='1d8931231ed39628fbf604ed9eb3c6b978bb13c9'
VERSION='2.0.41'
KEY='telegram_release:'
PARKED=('blocked','approval','complete','choose_windows','manual_review','manual_refresh')
WINDOWS_ACTIONS=('windows_auto','windows_manual','manual_pass','manual_fail','refresh_backup')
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
    'check_failed':'Проверка этапа не завершилась. Требуется сверка.',
    'codex_stage_unavailable':'Codex не завершил проверку. Результаты предыдущих этапов сохранены.',
    'codex_review_stopped':'Codex остановил этап для проверки Александром.',
    'codex_receipt_changed':'Изменились условия проверки Codex. Продолжение остановлено.',
    'codex_attempts_exhausted':'Попытки проверки исчерпаны. Александру нужно проверить работу Codex.',
    'manual_launch':'Запустите start_windows.bat из Public Current на COPEW-04C68047F. Откройте приложение в Edge. Дождитесь сообщения о резервной копии перед установкой.',
    'manual_update':'Копия проверена. В течение трёх минут в Edge откройте «О программе» → «Проверить обновления» → «Обновить». Дождитесь перезапуска и оставьте программу открытой для сверки.',
    'manual_refresh':'Нужна свежая резервная копия. Не нажимайте «Обновить» до завершения проверки.',
    'manual_rejected':'Александр отклонил результат проверки. Публикация запрещена.',
    'manual_invalid':'Не удалось связать ручную проверку с подтверждённым кандидатом. Публикация остановлена.',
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
    'write_pending':'Сверяем результат с сервисом. Уже выполненные действия не повторяем.',
    'write_exhausted':'После повторной попытки подтверждения нет. Дальше доступна только сверка.',
    'recovery_access':'Нет подтверждённых прав для восстановления. Повторная отправка остановлена.',
    'write_rejected':'Сервис отклонил изменение. Проверьте права и параметры операции.',
    'release_inventory_incomplete':'Не удалось проверить полный список выпусков и черновиков. Повторная запись не выполнялась.',
    'recovery_state_changed':'При повторной сверке изменилось внешнее состояние. Нужна проверка.',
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


# Only fixed identifiers may reach the UI, the event history or a diagnostic turn.
ACTIVITY = {
    'validate': 'Сверяем условия выпуска',
    'reconcile': 'Сверяем результат операции',
    'linear_read': 'Проверяем задачи в Linear',
    'git_read': 'Сверяем ветку и тег',
    'github_read': 'Проверяем версию на GitHub',
    'railway_read': 'Сверяем сборку на Railway',
    'windows_probe': 'Проверяем доступность Windows',
    'windows_prepare': 'Готовим сеанс проверки Windows',
    'windows_bat': 'Запускаем программу через BAT',
    'windows_session': 'Сверяем запущенный сеанс Windows',
    'edge_ready': 'Проверяем готовность Edge',
    'windows_capture': 'Сверяем исходную версию программы',
    'windows_backup': 'Создаём и проверяем резервную копию',
    'edge_apply': 'Проверяем пакет и передаём запрос обновления',
    'windows_restart': 'Проверяем установку и перезапуск',
    'windows_files': 'Сверяем установленные файлы и данные',
    'edge_verify': 'Проверяем обновлённую программу в Edge',
    'windows_cleanup': 'Завершаем проверочный сеанс Windows',
    'windows_manual': 'Сверяем состояние ручной проверки',
}
UNEXPECTED_WAITS = {
    'windows_uncertain','windows_verify_timeout','windows_edge_connect','windows_edge_page',
    'windows_edge_manifest','windows_edge_form',
}
_REPORT = ContextVar('telegram_release_progress',default=None)


def phase(name):
    """Report within the current serialized worker only, never during idle preflight."""
    report=_REPORT.get()
    if report:
        report(name)


def incident(run,code,exc):
    step=run.get('activity',run['stage'])
    if step not in ACTIVITY and step not in STEPS:step=run['stage']
    kind=type(exc).__name__
    if kind not in ('ReadRetry','ApiError','TimeoutExpired','URLError','TimeoutError',
                    'ConnectionError','ConnectionResetError','DeliveryBlocked','Wait'):
        kind='other'
    data=dict(operation=step,kind=kind,code=code,
              elapsed=max(0,int(time.time()-run.get('activity_at',time.time()))))
    cause=getattr(exc,'cause',None)
    if cause in steward.TRANSIENT_CAUSES+('access','rejected','trust','unknown','local'):
        data['cause']=cause
        status=getattr(exc,'http_status',None)
        if type(status) is int and 100<=status<=599:data['http']=status
        if step==run['stage'] and step in steward.RECOVERABLE_WRITES and getattr(exc,'write',None)==steward.RECOVERABLE_WRITES[step]:
            data['write']=exc.write
    limit=getattr(exc,'timeout',None)
    if kind=='TimeoutExpired' and type(limit) in (float,int) and 0<limit<=3600:
        data['timeout']=int(limit)
    return data


def last_cause(run):
    # A later failed read must not erase the reason we first entered recovery.
    for event in reversed(run.get('events',[])):
        if event.get('stage')!=run['stage']:continue
        incident=event.get('incident') or {}
        detail={'dns':'Не удалось определить адрес сервиса.',
                'connect':'Не удалось установить соединение.',
                'timeout':'Время ожидания ответа истекло.',
                'disconnect':'Соединение было прервано.',
                'server':'Внешний сервис вернул ошибку.',
                'rate_limit':'Сервис временно ограничил число запросов.',
                'access':'Сервис отказал в доступе.',
                'trust':'Не подтверждена подлинность сервиса.',
                'rejected':'Запрос отклонён сервисом.',
                'local':'Не удалось запустить локальную команду.',
                'cli_failed':'Команда GitHub завершилась с кодом 1 без подтверждения операции.'
                }.get(incident.get('cause'))
        if detail:
            status=incident.get('http')
            return detail+(' HTTP '+str(status) if type(status) is int and 100<=status<=599 else '')
    return ''


def failure_text(code,final):
    if final:
        stopped={
            'windows_verify_timeout':'Edge не завершил проверку установленной версии.',
            'windows_uncertain':'Не удалось подтвердить результат установки. Не запускайте обновление повторно.',
            'windows_installing':'Нет подтверждения перезапуска. Не запускайте обновление повторно.',
            'github_pending':'GitHub не подтвердил операцию. Нужна сверка результата.',
            'write_pending':'Сервис не подтвердил результат. Требуется сверка без повторной записи.',
            'remote_unavailable':'Не удалось завершить сверку. Проверьте доступность сервиса.',
        }
        if code in stopped:return stopped[code]
    return ERRORS.get(code,'Не удалось завершить этап. Нужна проверка Александра.')


def present_activity(run,label,progress):
    stage=run['stage']
    state=run['status']
    task=ACTIVITY.get(run.get('activity'),STEPS[stage])
    assistant=run.get('assistant')
    reason=run.get('error')
    public='Опубликован · ' if 'publish' in run['receipts'] else ''
    last=run.get('incident',{})
    where=ACTIVITY.get(last.get('operation'),STEPS[stage])
    if state=='waiting' and reason=='write_pending':
        return public+'Сверяем результат',STEPS[stage]+'. '+ERRORS['write_pending']
    if state=='diagnosing':
        title='Codex проверяет этап'
        message=('Codex готовит исправление для проверки Александром.' if assistant=='repair'
                 else 'Codex изучает журнал. Дождитесь результата.')
        return public+title, where+'. '+message
    if state=='running' and assistant=='review':
        return public+'Проверка Codex', STEPS[stage]+'. Codex проверяет условия этапа.'
    if state=='waiting' and (reason in UNEXPECTED_WAITS or reason in ('remote_unavailable','codex_stage_unavailable')
                             or assistant=='recheck'):
        if reason=='codex_stage_unavailable':
            return public+'Ожидаем Codex', STEPS[stage]+'. Проверку Codex повторим автоматически.'
        text=where+'. '
        if assistant=='recheck':text+='Codex запросил повторную сверку. '
        if run.get('recovery',{}).get('action')=='verify_installed':
            text+='Проверим результат без повторного запуска установки.'
        elif run.get('recovery',{}).get('action')=='reconcile':
            text+='Проверим результат без повторной отправки.'
        else:text+='Проверка продолжится автоматически.'
        return public+'Ожидаем повторной сверки',text
    if state=='waiting' and reason in ('windows_installing','windows_busy','windows_offline',
                                        'windows_cleanup_wait','github_pending','public_parity_pending'):
        return {
            'windows_installing': ('Установка обновления','Запрос принят. Ждём перезапуска программы.'),
            'windows_busy': ('Ждём готовности Windows',progress),
            'windows_offline': ('Ждём подключения Windows','Проверка продолжится после подключения.'),
            'windows_cleanup_wait': ('Завершаем проверку Windows',progress),
            'github_pending': ('Сверяем результат на GitHub','Ждём подтверждения уже отправленного запроса.'),
            'public_parity_pending': (public+'Сверяем пакет','Ждём доступности файлов обновления.'),
        }[reason]
    if state=='running' and run.get('activity'):
        if run.get('last_wait') in ('manual_launch','manual_update'):
            return label,progress
        if run.get('checking_again'):
            return public+'Повторная сверка',task+'. Дождитесь результата.'
        if task!=STEPS[stage]:
            return label,task+'.'
    return label,progress


def owner(s):
    return int(s.meta('owner_preview_owner'))


def notify(s,key,user,text):
    s.enqueue('release:'+key,'telegram',dict(chat_id=user,text=text))


def requests(s):
    if b.single_approval(s) or b.reserved(s):return {}
    base=b.read(s,'owner_preview_base')
    if not base.get('production_head'):return {}
    try:
        return {i['number']:i for i in b.accepted_items(s,base) if b.approval(s,i)=='pending'}
    except (DeliveryBlocked,KeyError,ValueError):return {}


def decide(s,user,command,request_id):
    b.check(not b.single_approval(s))
    verb,n=command.split(':')
    b.check(not b.reserved(s))
    base=b.read(s,'owner_preview_base')
    b.check(base.get('production_head'))
    item=next((i for i in b.accepted_items(s,base) if i['number']==n),None)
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
    review=hold['reviewed']
    reviewer=b.release_actor(s,hold)
    b.check(items and b.can_review(s,user,items) and set(hold['decisions'])==set(base['composition'][1:])
            and hold['stamp']==review['stamp']==stamp and policy.can_act(s,user,reviewer))
    single=b.owner_release(s,items)
    if single or review.get('policy'):
        b.check(single and review.get('policy')==b.SINGLE_APPROVAL and user==owner(s)
                and review.get('scope')==s.meta('telegram_release_enabled')
                and b.permitted(s,review['user'],items) and hold.get('preview')
                and s.meta(f"mini-action:{review['user']}:"+review['action'])=='review_bundle')
    b.check(all(i['tier'] in policy.TIERS for i in items))
    version=target(base)
    b.check(not s.meta(KEY+version))
    feedback=b.read(s,'release_feedback:'+base['composition'][0])
    b.check(feedback.get('answer')!='problem' or user==owner(s),'previous_release_problem')
    if not s.meta('telegram_pilot_complete'):
        b.check(user==owner(s) and version==VERSION and base['head']==PILOT
                and [(i['number'],i['revision']) for i in items]==[('ALE-549',1),('ALE-551',1),('ALE-553',1)])
    return dict(base=base,items=items,actor=user,version=version,risk=max(i['tier'] for i in items),
                **({'reviewer':reviewer} if reviewer!=user else {}),
                review=b.fingerprint(hold),preview=hold['preview'],stamp=stamp,
                **(dict(policy=b.SINGLE_APPROVAL,submitted_by=review['user'],submission=review['action'],
                        scope=review['scope']) if single else {}))


def launchable(s,user):
    if not s.meta('telegram_release_enabled') or s.meta('paused')=='1' or s.meta('delivery_paused')=='1':return None
    if time.time()-float(s.meta('telegram_release_heartbeat','0'))>90:return None
    if s.db.execute("SELECT 1 FROM preview_queue WHERE stage='queued'").fetchone():return None
    try:
        plan=proposal(s,user)
        checked=plan
        if 'reviewer' in plan:
            # The worker checked the author's exact plan. A proxy must still explicitly launch it.
            if plan['risk']>'T2' or user!=policy.OWNER_AS_REQUESTER:return None
            checked=dict(plan)
            checked['actor']=checked.pop('reviewer')
        if b.fingerprint(checked)!=s.meta('telegram_release_ready'):return None
        return plan
    except (KeyError,TypeError,ValueError,DeliveryBlocked):return None


def single(run):
    return run['plan'].get('policy')==b.SINGLE_APPROVAL


def consent_binding(run):
    return b.fingerprint([b.SINGLE_APPROVAL,run['id'],run['scope'],run['actor'],run['request'],run['plan']])


def start(s,user,ticket,request_id,*,command='confirm_launch'):
    plan=launchable(s,user)
    b.check(plan and ticket['expires']>time.time() and ticket['plan']==b.fingerprint(plan))
    b.check(ticket.get('scope')==s.meta('telegram_release_enabled'))
    if plan.get('policy'):
        b.check(command=='approve_release' and user==owner(s) and plan['policy']==b.SINGLE_APPROVAL
                and plan['risk'] in ('T3','T4') and plan['scope']==ticket['scope'])
    else:b.check(command=='confirm_launch')
    key=uuid.uuid4().hex
    run=dict(id=key,plan=plan,actor=user,at=time.time(),request=request_id,stage='preflight',
             receipts={},intent={},events=[],status='running',scope=s.meta('telegram_release_enabled'))
    if single(run):
        b.write(s,'release_consent:'+key,dict(binding=consent_binding(run),at=run['at']))
        s.event('release_approved',key)
    b.write(s,KEY+plan['version'],run)
    s.set_meta('bundle_release_lock',plan['version'])
    s.set_meta('telegram_release_ready','')
    s.event('release_authorized',key)


def runs(s):
    return [json.loads(row[0]) for row in s.db.execute("SELECT value FROM meta WHERE key GLOB 'telegram_release:[0-9]*' ORDER BY rowid DESC")]


def windows_binding(run):
    p=run['plan']
    package=run['receipts']['package']
    return b.fingerprint([run['id'],p['stamp'],p['version'],package['head'],package['sha256']])


def windows_mode(s,run):
    choice=run.get('windows_choice')
    if single(run) or run['plan']['risk']<='T2':
        b.check(not choice,'manual_invalid')
        return 'auto'
    b.check(choice and choice['user']==owner(s)==run['actor'] and choice['mode'] in ('manual','auto')
            and choice['artifact']==windows_binding(run)
            and s.meta(f"mini-action:{choice['user']}:"+choice['request'])=='windows_'+choice['mode'],'manual_invalid')
    return choice['mode']


def card(s,user,run):
    plan=run['plan']
    public='publish' in run['receipts']
    if not public and user not in (run['actor'],owner(s)) and not any(policy.can_act(s,user,i['user']) for i in plan['items']):return None
    error=run.get('error')
    step=STEPS[run['stage']]
    if single(run) and run['stage']=='authorize':step='Сверяем проверенную сборку перед публикацией'
    label=step
    if public:label='Опубликован' if run['stage']=='complete' else 'Опубликован · '+step
    if run['status']=='blocked':label='Опубликован с ошибкой' if public else 'Выпуск приостановлен'
    if run['status']=='waiting':label='Ожидает проверки Windows' if run['stage']=='windows' or error in ('windows_busy','windows_offline') else 'Повторная сверка'
    progress=step if error else ''
    gate=run['receipts'].get('windows',{})
    if not error and gate.get('cleanup'):
        progress=('Windows · '+gate['previous']+' → '+gate['version']+
                  '. Проверены перезапуск, код и данные. Стенд свободен.')
    if error and run['status'] in ('blocked','manual_refresh','waiting'):
        progress+='\n'+failure_text(error,run['status']=='blocked')
        if user==owner(s) and run.get('detail'):progress+='\n'+run['detail']
    actions=[]
    if run['status']=='choose_windows':
        label='Выбор проверки Windows'
        progress='Кандидат собран. Способ проверки выбирает Александр. Для публикации потребуется отдельное разрешение.'
        if user==owner(s):
            actions.extend([('Проверить автоматически','windows_auto'),('Проверю самостоятельно','windows_manual')])
    if run['status']=='manual_review':
        label='Ожидает личной проверки'
        progress='Переход с '+plan['base']['composition'][0]+' на '+plan['version']+' подтверждён. Код и данные сверены.'
        if user==owner(s):
            progress+=' Проверьте изменения, карточки и фотографии в Edge. Закройте вкладки приложения. Подтверждение завершит проверенный сервер без публикации.'
            actions.extend([('Проверил, всё работает','manual_pass'),('Есть проблема','manual_fail')])
    if run['status']=='manual_refresh':
        label='Нужна свежая копия'
        if user==owner(s):actions.append(('Обновить резервную копию','refresh_backup'))
    if run['status']=='waiting' and error in ('manual_launch','manual_update'):
        label='Ручная проверка Windows'
        progress=ERRORS[error] if user==owner(s) else 'Проверяет Александр.'
    if run['stage']=='windows' and run['status']=='running' and run.get('windows_choice',{}).get('mode')=='manual':
        label='Сверяем состояние Windows'
        progress='Дождитесь указаний в этой карточке. Бот не запускает установку в ручном режиме.'
    if run['status']=='blocked' and user==owner(s) and error!='manual_rejected':
        actions.append(('Повторить сверку','retry_release'))
    if run['stage']=='authorize' and run['status']=='approval' and user==owner(s):
        actions.append(('Разрешить публикацию','authorize_public'))
    label,progress=present_activity(run,label,progress)
    if public and 'parity' in run['receipts'] and 'notify_primary' in run['receipts']:
        delegated=user==policy.OWNER_AS_REQUESTER
        feedback=b.read(s,('owner_view_feedback:' if delegated else 'release_feedback:')+plan['version'])
        who='Александр в роли Сергея' if delegated else 'Сергей'
        progress+=('\n' if progress else '')+{'ok':who+' подтвердил работу версии.',
            'problem':who+' сообщил о проблеме.'}.get(feedback.get('answer'),'Ожидается ваш отзыв.' if delegated else 'Ожидается подтверждение Сергея.')
        if policy.role(s,user)=='sergey' and not feedback:
            actions.extend([('Обновил, всё работает','verified_release'),('Сообщить о проблеме','report_release')])
    if run['status']=='approval' and user==owner(s):
        progress='Windows обновлён с '+run['receipts']['windows']['previous']+' до '+plan['version']+'. Проверены перезапуск, файлы и сохранность данных. Публикация отправит проверенный пакет в GitHub и уведомления обоим получателям.'
    if run.get('assistant')=='recovered':
        progress=(progress+'\n' if progress else '')+steward.STATUS['recovered']
    if run['status']=='blocked' and run.get('incident'):
        where=ACTIVITY.get(run['incident']['operation'])
        if where:progress+='\nПоследний шаг — '+where[0].lower()+where[1:]+'.'
    if user==owner(s) and run['status']=='blocked':
        detail=last_cause(run)
        if detail:progress+='\n'+detail
    if user==owner(s) and run['status']=='blocked' and run.get('repair_draft'):
        progress+='\n'+steward.STATUS['draft']
    if user==owner(s) and run.get('diagnosis') in steward.REASONS and run['status']=='blocked':
        progress+='\nCodex · '+steward.REASONS[run['diagnosis']]
    waiting=run['status']=='waiting'
    if run['status'] in ('waiting','running','diagnosing') and s.meta('bundle_release_lock')==plan['version']:
        pulse=float(s.meta('release_worker_pulse') or s.meta('telegram_release_heartbeat') or 0)
        if s.meta('paused')=='1' or s.meta('delivery_paused')=='1':
            label='Обработка приостановлена'
            progress='Последний этап — '+step.lower()+'.'
            waiting=False
        elif pulse and time.time()-max(pulse,run.get('at',0))>60:
            label='Статус не обновляется'
            progress='Обработчик не отвечает. Последний этап — '+step.lower()+'.'
            waiting=False
    visible=[i for i in plan['items'] if user==owner(s) or policy.can_act(s,user,i['user'])]
    if public and not visible:
        visible=[dict(number='Изменение',title=line) for line in run['receipts']['package'].get('public_notes',[])]
    return dict(title='Релиз '+plan['version'],label=label,published=public,execution=True,
                items=[dict(number=i['number'],title=i['title']) for i in visible],
                progress=progress,actions=actions,completed=[('Проверенная сборка подтверждена' if k=='authorize' and single(run) else STEPS[k]) for k in STEPS if k in run['receipts']],
                retry_at=run.get('retry_at') if waiting else None,
                fingerprint=b.fingerprint(run))


def respond(s,user,version,cmd,request_id):
    run=b.read(s,KEY+version)
    view=card(s,user,run) if run else None
    b.check(view and cmd in {c for _,c in view['actions']})
    if cmd in ('verified_release','report_release'):
        delegated=user==policy.OWNER_AS_REQUESTER
        key=('owner_view_feedback:' if delegated else 'release_feedback:')+version
        b.check(policy.role(s,user)=='sergey' and not s.meta(key) and 'parity' in run['receipts'])
        ok=cmd=='verified_release'
        b.write(s,key,dict(answer='ok' if ok else 'problem',at=time.time(),user=user,request=request_id))
        if not delegated:
            notify(s,'feedback:'+version,owner(s),'Версия '+version+(' · Сергей подтвердил, что всё работает.' if ok else ' · Сергей сообщил о проблеме.'))
        return
    b.check(user==owner(s) and s.meta('bundle_release_lock')==version)
    if cmd in WINDOWS_ACTIONS:
        active(s,run)
        b.check(run['plan']['risk']>'T2' and run['actor']==user,'manual_invalid')
        decision=dict(request=request_id,user=user,at=time.time(),artifact=windows_binding(run))
        if cmd in ('windows_manual','windows_auto'):
            b.check(run['status']=='choose_windows' and run['stage']=='channel' and not run.get('windows_choice'))
            run['windows_choice']=dict(decision,mode=cmd.split('_')[1])
        elif cmd=='refresh_backup':
            b.check(run['status']=='manual_refresh' and run['stage']=='windows' and windows_mode(s,run)=='manual')
            run['refresh_backup']=decision
        else:
            b.check(run['status']=='manual_review' and run['stage']=='windows' and windows_mode(s,run)=='manual')
            run['manual_review']=dict(decision,passed=cmd=='manual_pass',proof=b.fingerprint(run['manual_proof']))
    elif cmd=='authorize_public':
        b.check(run['status']=='approval' and run['stage']=='authorize' and 'windows' in run['receipts'])
        run['production']=dict(request=request_id,user=user,at=time.time(),artifact=b.fingerprint(run['receipts']['windows']))
    else:
        b.check(cmd=='retry_release' and run['status']=='blocked')
        if (run.get('error') or '').startswith('codex_') and run['stage'] not in run['intent']:
            run['review_retry']=request_id
    run.pop('diagnosis',None)
    run.pop('assistant',None)
    run.pop('incident',None)
    run.update(status='running',error=None,retry_at=0)
    run.pop('since',None)
    b.write(s,KEY+version,run)


class Wait(Exception):
    pass


def require_installation(run,gate):
    p=run['plan']
    package=run['receipts']['package']
    b.check(gate.get('sha256')==package['sha256'] and gate.get('package_head')==package['head']
            and gate.get('previous')==p['base']['composition'][0] and gate.get('version')==p['version']
            and all(gate.get(k) is True for k in ('backup','writers','restart','data','parity')),'windows_failed')


def require_pass(run):
    gate=run['receipts']['windows']
    require_installation(run,gate)
    b.check(gate.get('ui') is True and gate.get('success') is True,'windows_failed')
    b.check(gate.get('cleanup') is True,'windows_cleanup')


def active(s,run):
    p=run['plan']
    b.check(s.meta('bundle_release_lock')==p['version'] and not b.busy(s) and not s.meta('bundle_op'))
    b.check(s.meta('telegram_release_enabled')==run['scope'] and run['scope']
            and s.meta('mini_railway_only')=='1' and s.meta('owner_preview_only')=='1')
    command=s.meta(f"mini-action:{run['actor']}:"+run['request'])
    if single(run):
        proof=b.read(s,'release_consent:'+run['id'])
        b.check(b.single_approval(s) and run['actor']==owner(s) and command=='approve_release'
                and p['risk'] in ('T3','T4') and p['scope']==run['scope']
                and proof.get('binding')==consent_binding(run)
                and b.permitted(s,p['submitted_by'],p['items'])
                and s.meta(f"mini-action:{p['submitted_by']}:"+p['submission'])=='review_bundle'
                and not run.get('windows_choice') and not run.get('production'),'release_scope_changed')
        if 'package' in run['receipts']:
            b.check(proof.get('package')==b.fingerprint(run['receipts']['package']),'candidate_conflict')
        if 'windows' in run['receipts']:
            require_pass(run)
            b.check(proof.get('windows')==b.fingerprint(run['receipts']['windows']),'windows_failed')
    else:
        b.check(command=='confirm_launch' and not p.get('policy') and not s.meta('release_consent:'+run['id']))
        b.check(not b.owner_release(s,p['items']),'release_scope_changed')
    b.check(p['version']==target(p['base']) and p['stamp']==b.fingerprint([p['base'],p['items']]))
    b.check(b.read(s,'owner_preview_base')==p['base'] and b.parts(s,p['base'])==p['items']
            and b.can_review(s,run['actor'],p['items']) and p['actor']==run['actor']
            and b.fingerprint(b.read(s,'bundle_hold'))==p['review'])
    b.check(max(i['tier'] for i in p['items'])==p['risk'])
    if 'reviewer' in p:
        b.check(p['risk']<='T2' and run['actor']==policy.OWNER_AS_REQUESTER
                and policy.can_act(s,run['actor'],p['reviewer'])
                and b.release_actor(s,b.read(s,'bundle_hold'))==p['reviewer'])
    elif run['actor']==policy.OWNER_AS_REQUESTER:
        b.check(b.release_actor(s,b.read(s,'bundle_hold'))==run['actor'])
    if run['stage'] not in ('preflight','package') and run.get('status')!='choose_windows':
        mode=windows_mode(s,run)
        if run.get('refresh_backup'):
            refresh=run['refresh_backup']
            b.check(mode=='manual' and refresh['user']==owner(s) and refresh['artifact']==windows_binding(run)
                    and s.meta(f"mini-action:{refresh['user']}:"+refresh['request'])=='refresh_backup','manual_invalid')
        if mode=='manual' and ('windows' in run['receipts'] or run.get('manual_review')):
            decision=run.get('manual_review')
            b.check(decision and decision['user']==owner(s) and decision['artifact']==windows_binding(run)
                    and decision['proof']==b.fingerprint(run['manual_proof'])
                    and s.meta(f"mini-action:{decision['user']}:"+decision['request'])==
                    ('manual_pass' if decision['passed'] else 'manual_fail'),'manual_invalid')
            if 'windows' in run['receipts']:b.check(decision['passed'],'manual_rejected')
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
    b.write(s,'bundle_choices',{})
    s.set_meta('bundle_release_lock','')
    s.set_meta('telegram_pilot_complete',run['id'])
    s.event('release_complete',run['id'])



def supervise(worker, adapter, run):
    guide = getattr(worker, 'steward', None)
    if not guide:
        return
    stage = run['stage']
    case = steward.release_case(run, stage)
    binding = steward.release_key(run)
    version = run['plan']['version']
    # Each phase can only start after the previous receipts and decisions exist.
    # Never delay a running updater or a manual backup window for inference.
    if stage not in steward.TOOLS or stage in run['intent']:
        return
    if run.get('supervised', {}).get(stage) == binding:
        return
    b.check(stage not in run.get('supervised', {}),'codex_receipt_changed')
    s = worker.intake
    run['assistant'] = 'review'
    b.write(s, KEY+version, run)
    files = {}
    if stage == 'package':
        case['changes'], files = adapter.documentation(run)
    result = guide.request(binding, stage, case, files)
    active(s, run)
    b.check(b.read(s, KEY+version) == run, 'codex_receipt_changed')
    if stage == 'package':
        run['editorial'] = dict(notes=result['notes'], checks=result['checks'], prose=result.get('prose',[]),
                                digest=b.fingerprint(case['changes']))
        if any('brief' in c for c in case['changes']):run['editorial']['source']='accepted-v1'
    run.setdefault('supervised', {})[stage] = binding
    run.pop('assistant', None)
    b.write(s, KEY+version, run)


def diagnose(worker, adapter, run, code, exc):
    guide = getattr(worker, 'steward', None)
    stage = run['stage']
    if (not guide or stage == 'authorize' or code.startswith(('manual_', 'codex_'))
            or run.get('recovery') or code == 'paused'):
        return False
    s = worker.intake
    key = KEY+run['plan']['version']
    try:
        active(s, run)
        case = steward.release_case(run, stage)
        evidence = steward.signals(getattr(adapter, 'root', None), stage)
        if stage=='windows' and evidence.get('bat-intent.json'):
            evidence['session_matches']=steward.session_matches(adapter.root,run)
        if run.get('incident'):
            evidence['incident']=run['incident']
        if code=='check_failed':
            evidence['frames']=steward.repair.frames(exc)
        run.update(assistant='diagnose', status='diagnosing', error=code, retry_at=0)
        b.write(s, key, run)
        # Crossing the submit boundary changes the available tools. A second,
        # independent incident can only inspect the existing install receipt.
        binding=steward.release_key(run)
        if stage=='windows' and run.get('verify_only'):
            evidence['verify_only']=True
            binding=b.fingerprint([binding,'verify_only'])
        decision_key=binding
        failure=run.get('incident',{})
        if (case['intent'] and stage in steward.RECOVERABLE_WRITES
                and failure.get('write')==steward.RECOVERABLE_WRITES[stage]
                and failure.get('cause') in steward.TRANSIENT_CAUSES
                and not s.meta('release_write_retry:'+run['id']+':'+stage)):
            evidence.update(write=failure['write'],cause=failure['cause'])
            decision_key=b.fingerprint([binding,'failed_write',run['intent'][stage]])
        decision = guide.recover(decision_key, case,
                                 code if code in ERRORS else 'check_failed', evidence)
        active(s, run)
        b.check(b.read(s, key) == run, 'codex_receipt_changed')
        if not decision:
            return False
        run['diagnosis'] = decision['reason']
        if (decision['action']=='stop' and decision['reason']=='defect' and code=='check_failed'
                and getattr(adapter,'root',None)):
            run['assistant']='repair'
            b.write(s,key,run)
            if guide.propose_fix(steward.release_key(run),case,evidence,adapter.root):
                run['repair_draft']=steward.release_key(run)
        if decision['action'] not in steward.recovery_options(
                stage, code, case['intent'], evidence, case['mode'] == 'manual'):
            return False
        run.update(recovery=dict(stage=stage, action=decision['action'], binding=steward.release_key(run)),
                   assistant='recheck', status='waiting', retry_at=time.time()+10)
        if decision['action']=='recover_write':
            run['recovery'].update(write=evidence['write'],cause=evidence['cause'],original=run['intent'][stage])
        run['events'].append(dict(stage=stage,at=time.time(), recovery=decision['action'], error=code))
        return True
    except Exception:
        return False

# A retry is tied to one immutable execution, the failed command and its original intent.
# Ambiguous sends, updater actions and crashes without failure evidence are never replayed.
VISIBILITY_SECONDS=120
PROBE_SPACING=30


def authorize_recovery(s,adapter,run):
    stage=run['stage']
    recovery=run['recovery']
    original=run['intent'][stage]
    key=KEY+run['plan']['version']
    fence='release_write_retry:'+run['id']+':'+stage
    b.check(stage in steward.RECOVERABLE_WRITES and recovery['action']=='recover_write'
            and recovery['binding']==steward.release_key(run)
            and recovery.get('write')==steward.RECOVERABLE_WRITES[stage]
            and recovery.get('cause') in steward.TRANSIENT_CAUSES
            and recovery.get('original')==original and stage not in run['receipts'],
            'codex_receipt_changed')
    active(s,run)
    require_pass(run)
    spent=b.read(s,fence)
    if spent:
        # Even if the worker crashed after the reservation, only reconciliation is safe.
        if time.time()-spent['at']<VISIBILITY_SECONDS:raise Wait('write_pending')
        raise DeliveryBlocked('write_exhausted')
    first=recovery.get('first')
    if first and (time.time()-first['at']<PROBE_SPACING or time.time()-original<VISIBILITY_SECONDS):
        raise Wait('write_pending')
    evidence=adapter.recovery_probe(stage,run)
    if first and adapter.reconcile(stage,run) is not None:
        # A late write became visible between the inventory and the final check.
        # Let the normal receipt path adopt it on the next tick.
        raise Wait('write_pending')
    b.check(isinstance(evidence,str) and re.fullmatch('[a-f0-9]{64}',evidence),'release_inventory_incomplete')
    now=time.time()
    with s.transaction():
        active(s,run)
        b.check(b.read(s,key)==run and not s.meta(fence),'codex_receipt_changed')
        if not first:
            recovery['first']=dict(at=now,evidence=evidence)
            run['events'].append(dict(stage=stage,at=now,absence_verified=True))
            b.write(s,key,run)
        else:
            b.check(first['evidence']==evidence,'recovery_state_changed')
            if now-first['at']>=PROBE_SPACING and now-original>=VISIBILITY_SECONDS:
                reservation=dict(at=now,binding=recovery['binding'],evidence=evidence,original=original)
                b.write(s,fence,reservation)
                run['events'].append(dict(stage=stage,at=now,retry_reserved=True))
                b.write(s,key,run)
                s.event('release_write_retry',run['plan']['version']+' '+stage)
                return
    raise Wait('write_pending')


def tick(worker,adapter):
    """Single launchd worker. Durable intent before mutation, verify the external outcome before advancing."""
    s=worker.intake
    version=s.meta('bundle_release_lock')
    if not version:return False
    run=b.read(s,KEY+version)
    if not run or run['status'] in PARKED or run.get('retry_at',0)>time.time():return True
    stage=run['stage']
    def save():
        b.write(s,KEY+version,run)
    def report(name):
        b.check(name in ACTIVITY or name==stage,'check_failed')
        run.update(activity=name,activity_at=time.time())
        save()
    observer=_REPORT.set(report)
    previous=run.get('error') or run.get('last_wait')
    try:
        if run['status']=='diagnosing':
            # Interrupted inference must never default to executing the failed action.
            run.update(status='blocked',retry_at=0)
            run.pop('assistant',None)
            save()
            return True
        active(s,run)
        if run['status']=='waiting':
            # Clear stale error copy before a slow call. Keep the wait reason for
            # notification deduplication and the original retry deadline.
            run.update(status='running',error=None,detail='',retry_at=0,
                       last_wait=previous,checking_again=True)
            run.pop('assistant',None)
        if stage=='authorize':
            require_pass(run)
            if not single(run) and run['plan']['risk']>'T2':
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
            if single(run):
                receipt.update(mode=b.SINGLE_APPROVAL,consent=consent_binding(run),
                               gate=b.fingerprint(run['receipts']['windows']))
        else:
            if stage in list(STEPS)[5:]:
                require_pass(run)
                b.check('authorize' in run['receipts'])
                if single(run):
                    authorization=run['receipts']['authorize']
                    b.check(authorization.get('mode')==b.SINGLE_APPROVAL
                            and authorization.get('consent')==consent_binding(run)
                            and authorization.get('gate')==b.fingerprint(run['receipts']['windows']),'release_scope_changed')
                elif run['plan']['risk']>'T2':
                    approval=run.get('production',{})
                    b.check(approval.get('user')==owner(s) and approval.get('artifact')==b.fingerprint(run['receipts']['windows'])
                            and s.meta(f"mini-action:{approval['user']}:"+approval['request'])=='authorize_public',
                            'manual_invalid')
            supervise(worker,adapter,run)
            recovery=run.get('recovery')
            if recovery:
                b.check(recovery['stage']==stage and recovery['binding']==steward.release_key(run),
                        'codex_receipt_changed')
            report('validate')
            adapter.check(run)
            report('reconcile')
            receipt=adapter.reconcile(stage,run)
            if receipt is None:
                active(s,run)
                if recovery and recovery['action']=='recover_write':
                    authorize_recovery(s,adapter,run)
                    active(s,run)
                else:
                    if stage in ('record','archive','manifest','publish') and stage in run['intent']:
                        if time.time()-run['intent'][stage]<VISIBILITY_SECONDS:raise Wait('github_pending')
                    if recovery and (recovery['action']=='reconcile' or (
                          recovery['action']=='retry_probe' and stage in steward.EXTERNAL and stage in run['intent'])):
                        raise DeliveryBlocked('uncertain')
                    if stage in run['intent'] and s.meta('release_write_retry:'+run['id']+':'+stage):
                        raise DeliveryBlocked('write_exhausted')
                    if stage in run['intent'] and (stage in steward.RECOVERABLE_WRITES or stage in ('notify_primary','notify_copy')):
                        raise DeliveryBlocked('uncertain')
                    if stage not in run['intent']:
                        if recovery and recovery['action']=='retry_probe' and stage in steward.RECOVERABLE_WRITES:
                            run.pop('recovery')
                            run.pop('diagnosis',None)
                        run['intent'][stage]=time.time()
                        save()
                report(stage)
                receipt=adapter.execute(stage,run)
                if receipt is None:
                    report('reconcile')
                    receipt=adapter.reconcile(stage,run)
                if receipt is None and stage in ('record','archive','manifest','publish'):
                    raise Wait('github_pending')
            b.check(receipt,'uncertain')
            if stage in ('notify_primary','notify_copy'):b.check(receipt.get('message_id'),'notification_uncertain')
        with s.transaction():
            active(s,run)
            for name in ('activity','activity_at','checking_again','last_wait','incident'):
                run.pop(name,None)
            if stage=='windows' and windows_mode(s,run)=='manual':
                if not run.get('manual_review'):
                    require_installation(run,receipt)
                    b.check(receipt.get('cleanup') is False and receipt.get('runtime') and receipt.get('ui') is False
                            and receipt.get('success') is False and receipt.get('binding')==windows_binding(run),'manual_invalid')
                    run.update(status='manual_review',manual_proof=receipt,error=None,retry_at=0)
                    notify(s,'manual:'+run['id'],owner(s),'Версия '+version+' установлена. Проверьте результат и отметьте его в карточке релиза.')
                    save()
                    return True
                b.check(run['manual_review']['passed'],'manual_rejected')
                b.check(all(receipt.get(k)==v for k,v in run['manual_proof'].items() if k!='cleanup')
                        and receipt.get('cleanup') is True,'manual_invalid')
                receipt=dict(receipt,ui=True,success=True,review=run['manual_review']['request'])
            run.pop('diagnosis',None)
            run.pop('assistant',None)
            if run.pop('recovery',None) or (stage=='windows' and any(e.get('session_resumed') for e in run['events'])):
                run['assistant']='recovered'
                run['events'].append(dict(stage=stage,at=time.time(),recovered=True))
            run['receipts'][stage]=receipt
            if stage=='windows':require_pass(run)
            run['events'].append(dict(stage=stage,at=time.time()))
            run.update(stage=list(STEPS)[list(STEPS).index(stage)+1],error=None,retry_at=0,status='running')
            run.pop('since',None)
            if single(run) and stage in ('package','windows'):
                proof=b.read(s,'release_consent:'+run['id'])
                b.check(stage not in proof,'release_scope_changed')
                proof[stage]=b.fingerprint(receipt)
                b.write(s,'release_consent:'+run['id'],proof)
            if stage=='package' and not single(run) and run['plan']['risk']>'T2':
                run['status']='choose_windows'
                notify(s,'choose:'+run['id'],owner(s),'Кандидат '+version+' собран. Выберите способ проверки Windows в карточке релиза.')
            if run['stage']=='complete':
                complete(s,run)
                run['status']='complete'
            save()
    except Exception as exc:
        # Never persist raw exceptions or release a partially published job.
        run=b.read(s,KEY+version)
        code=str(exc) if isinstance(exc,(DeliveryBlocked,Wait)) and re.fullmatch('[a-z_]{1,80}',str(exc)) else 'check_failed'
        retry=isinstance(exc,(Wait,TimeoutError,ConnectionError)) or type(exc).__name__ in ('ReadRetry','ApiError','TimeoutExpired','URLError')
        if retry and not isinstance(exc,Wait):code='remote_unavailable'
        if code=='codex_stage_unavailable':retry=True
        if stage in steward.RECOVERABLE_WRITES and getattr(exc,'cause',None) in ('access','rejected','trust','local'):
            code='recovery_access' if exc.cause=='access' else 'write_rejected'
            retry=False
        if code=='codex_review_stopped' and getattr(exc,'reason',None) in steward.REASONS:
            run['diagnosis']=exc.reason
        transient=code=='remote_unavailable' or code in UNEXPECTED_WAITS
        if transient or not retry:
            run['incident']=incident(run,code,exc)
            run['events'].append(dict(stage=stage,at=time.time(),incident=run['incident']))
        for name in ('activity','activity_at','checking_again','last_wait'):
            run.pop(name,None)
        if code=='manual_refresh':
            run.update(status='manual_refresh',error=code,retry_at=0)
            save()
            return True
        if previous!=code and code in ('windows_verify_timeout','windows_installing','manual_launch','manual_update'):
            run['since']=time.time()
            if code in ('manual_launch','manual_update'):
                notify(s,code+':'+run['id']+run.get('refresh_backup',{}).get('request',''),owner(s),'Версия '+version+'. '+ERRORS[code])
        run.setdefault('since',time.time())
        retry=retry and (code in ('windows_busy','windows_offline','windows_cleanup_wait','manual_launch','manual_update') or time.time()-run['since']<600)
        if stage=='windows' and code in ('windows_installing','windows_verify_timeout','windows_uncertain') and (
                run.get('windows_choice',{}).get('mode','auto')=='auto'):
            # Even loss of the local hard link after submission must not enable an apply.
            if not run.get('verify_only') and run.get('recovery',{}).get('action') in ('resume_session','retry_probe'):
                run.pop('recovery')
                run.pop('diagnosis',None)
                run['events'].append(dict(stage=stage,at=time.time(),session_resumed=True))
            run['verify_only']=True
        run.pop('assistant',None)
        detail=getattr(exc,'detail','') if isinstance(exc,Wait) and code in ('windows_busy','windows_cleanup_wait') else ''
        run.update(error=code,detail=detail,status='waiting' if retry else 'blocked',retry_at=time.time()+20)
        if retry and code=='write_pending':
            # Older Mini App servers also recognize this as an active check.
            run['assistant']='recheck'
        # A normal installation, a busy PC and manual actions are expected waits.
        # Investigate an unexpected interruption before advertising any failure.
        if (transient or not retry) and not run.get('recovery') and not run.get('diagnosis'):
            if diagnose(worker,adapter,run,code,exc):
                save()
                return True
            if run['status']=='diagnosing':
                # A veto or an interrupted decision cannot grant an operation.
                retry=False
        if not retry:
            run.pop('assistant',None)
            run.pop('detail',None)
            run.pop('recovery',None)
            run['status']='blocked'
            run['events'].append(dict(stage=stage,at=time.time(),error=code))
            notify(s,'blocked:'+run['id']+':'+stage+':'+code,owner(s),
                   'Релиз '+version+' · '+STEPS[stage]+'. '+failure_text(code,True))
        save()
    finally:
        _REPORT.reset(observer)
    return True
