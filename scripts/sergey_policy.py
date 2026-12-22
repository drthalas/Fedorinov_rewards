"""Server-side roles, admission and preview risk policy."""
import json
import re

TIERS=('T1','T2','T3','T4')
TIER_GUIDE="""Оцени фактическое изменение и его последствия. Название раздела, текст в кавычках,
упоминание данных на экране и ограничения в frozen сами по себе не повышают риск.
T1 — только видимый текст, в том числе убрать фразу, переименовать кнопку, исправить опечатку, или документация.
T2 — локальное оформление, размер или положение картинки, иконка, простая кнопка с уже существующим
действием или переходом. T1 и T2 относятся к локальному интерфейсу без изменения правил работы.
T3 — переделка раздела, изменение сценария, алгоритма, действия кнопки или правил обработки,
даже на одном экране и без базы данных. Также сюда относятся связанные изменения нескольких экранов.
T4 — изменения записи или хранения данных, схемы БД, удаление записей или пользовательских файлов,
безопасность, авторизация, обновления, резервные копии и инфраструктура.
Выбирай наибольший риск изменяемых частей. Если неясно, меняется только вид кнопки или её действие,
только показ фото или сам файл, спроси об этом до подтверждения. Не включай неизменяемые условия в scope."""
PAUSED='Разработка временно приостановлена. Новые задачи пока не принимаются. Ваши материалы сохранены. Попробуйте позже.'


# Internal SQLite namespace, never accepted as a Telegram identity or sent as a chat ID.
OWNER_AS_REQUESTER=2**53-1


def enable_owner_view(s,bot_id,owner,sergey):
    identity=json.loads(s.meta('identity','[]'))
    if (len(identity)!=3 or str(identity[0])!=str(bot_id) or identity[1:]!=[sergey,owner]
            or len({bot_id,sergey,owner})!=3 or any(type(n) is not int or not 0<n<OWNER_AS_REQUESTER for n in (bot_id,sergey,owner))
            or s.meta('owner_preview_mode')=='ale537-mirror-v1'
            or s.meta('owner_preview_only')!='1' or s.meta('mini_railway_only')!='1'
            or int(s.meta('owner_preview_owner','0'))!=owner):
        raise ValueError('owner_view_identity_mismatch')
    binding=json.dumps(identity)
    if s.meta('owner_view_binding') not in ('',binding):
        raise ValueError('owner_view_binding_changed')
    if not s.meta('owner_view_binding'):s.set_meta('owner_view_binding',binding)


def view_owner(s):
    binding=s.meta('owner_view_binding')
    if not binding or s.meta('owner_preview_mode')=='ale537-mirror-v1':return None
    ids=json.loads(s.meta('identity','[]'))
    if len(ids)!=3 or ids[2]!=int(s.meta('owner_preview_owner','0')) or json.dumps(ids)!=binding:
        return None
    return ids[2]


def interface_user(s,operator):
    if operator==OWNER_AS_REQUESTER:raise ValueError('not_a_telegram_identity')
    if operator==view_owner(s) and s.meta('owner_view')=='sergey':
        return OWNER_AS_REQUESTER
    return operator


def switchable(s,user):
    owner=view_owner(s)
    return bool(owner and user in (owner,OWNER_AS_REQUESTER))


def recipient(s,user):
    if user!=OWNER_AS_REQUESTER:return user
    owner=view_owner(s)
    if not owner:raise ValueError('owner_view_binding_changed')
    return owner


def role(s,user):
    owner=int(s.meta('owner_preview_owner','0'))
    identity=json.loads(s.meta('identity','[]'))
    if len(identity)==3 and identity[2]!=owner:return None
    if type(user) is not int or user<=0:return None
    if user==OWNER_AS_REQUESTER:return 'sergey' if view_owner(s) else None
    if user==owner:return 'owner'
    if len(identity)==3 and user==identity[1]:return 'sergey'
    return None


def requester_ids(s,user):
    """Effective authors for submitted work only. Never use for an editor or media."""
    if user==OWNER_AS_REQUESTER and view_owner(s):
        return (user,json.loads(s.meta('identity'))[1])
    return (user,)


def can_act(s,user,author):
    return bool(role(s,user) and author in requester_ids(s,user))


def valid_acceptance(s,author,request,task,contract):
    actor=request.get('actor',author)
    if not can_act(s,actor,author):return False
    if actor!=author:
        if (actor!=OWNER_AS_REQUESTER or request.get('operator')!=view_owner(s)
                or request.get('task')!=task or request.get('contract')!=contract):return False
        saved=s.meta('owner-acceptance:'+request['update_id'])
        if not saved or json.loads(saved)!=request:return False
    return s.meta(f"mini-action:{actor}:"+request['update_id'])=='accept'


def accepting(s):
    return s.meta('sergey_admission','paused')=='open'


def risk(scope,surface):
    text=scope.lower().replace('ё','е')
    # Treat quoted UI copy as literal text. Destructive operations on stored objects
    # are still detected independently of the screen and checked again on the diff.
    literal=re.sub(r'«[^»]+»|"[^"]+"','…',text)
    ui=surface=='локальный интерфейс'
    destructive=r'удал(?:ить|ени\w*)|стереть|очистить|перезаписать|уничтожить'
    ui_object=r'(?:целиком\s+|всю\s+|весь\s+|только\s+)*(?:область|элемент|блок|надпись|подпись|поле ввода|панель|кнопк\w*|значок|строк\w* интерфейса|пункт меню|заголовок|виджет|вкладк\w*)\b'
    cleaned=re.sub(r'\b(?:'+destructive+r')\s+'+ui_object,'элемент интерфейса',literal) if ui else literal
    if ui:
        # A statement of what stays unchanged is not a request to edit the DB.
        cleaned=re.sub(r'\bбез (?:внесения )?изменени[яй] (?:в )?(?:логик[уие] (?:работы )?)?'
                       r'(?:баз[уыае] данных|бд|данных|поведения|логики)\b','',cleaned)
        cleaned=re.sub(r'\b(?:логик[уа]|баз[ау] данных|бд|данные|поведение) '
                       r'(?:не менять|не изменять|не меняется|не меняются|без изменений)\b','',cleaned)
        cleaned=re.sub(r'\b(?:удалить|убрать) (?:только )?(?:иконку|пиктограмму|иллюстрацию|'
                       r'(?:декоративную|фоновую) картинку|декоративное изображение)\b'
                       r'(?=\s*(?:…\s*)?(?:[.;]|$|с экрана|с кнопки|из интерфейса))','элемент интерфейса',cleaned)
        # A visible sentence is copy. Keep the rest of the request for the
        # independent data, cross-screen and structural checks below.
        phrase=(r'(?:(?:только|полностью|целиком|одну|одной|эту|этой|указанную|указанной|'
                r'текстовую|текстовой|следующую|поясняющую)\s+)*'
                r'(?:фразу|фразы|предложение|предложения|формулировку|формулировки)\b')
        # Only a stand-alone copy change or a named UI location. Do not mask
        # a second object ("фразу и записи") or edits to stored free text.
        location=(r'(?:из раздела|в разделе|из блока|в блоке|из подсказки|в подсказке|'
                  r'на вкладке|со страницы|на странице|с экрана|на экране|из интерфейса)')
        ending=r'(?=\s*(?:…\s*)?(?:[.!?;]|$|'+location+r'\s+…(?:[.!?;]|\s*$)))'
        cleaned=re.sub(r'\b(?:удалить|удаление|убрать)\s+'+phrase+ending,'текст',cleaned)
        cleaned=re.sub(r'\b'+phrase+r'\s+(?:полностью\s+)?(?:удалить|убрать)\b'+ending,'текст',cleaned)
        cleaned=re.sub(r'\b(кнопк\w*|пункт меню|иконк\w*) удаления\b',r'\1',cleaned)
    if re.search(r'\b(?:'+destructive+r')\b|\b(?:авторизац|аутентификац|парол|токен|секрет|миграц|шифров|криптограф|восстановлен|установщик|апдейтер|резервн\w* коп|цифров\w* подпис|электронн\w* подпис|схем\w* (?:данн|баз)|баз\w* данн|права доступа|sqlite|windows|updater|auth|signing|schema|migration)|(?:изменить|записать|импортировать|сохранить|заменить|переместить) (?:файл|фото|медиа|данн|запис|баз)',cleaned):
        return 'T4','Затронуты данные, файлы или системные операции.'
    if re.search(r'\b(?:записать|записывать|сохранять|добавить|обновить|менять|изменять|импортировать|'
                 r'перезаписывать|удалять|удаляет|сохраняет|записывает|удали|запиши|удалилась|удаляются)'
                 r'\s+(?:(?:все|новые|новую|исходные|выбранные|сохраненные|пользовательские)\s+)?'
                 r'(?:данны|запис|файл|фото|медиа|базу|строк\w* в бд)|\b(?:в|из) бд\b|'
                 r'\b(?:запис[ьи]|хранени[ея]|записыва\w+|изменени[ея]) (?:в базу|в бд|данных|файлов)|'
                 r'\b(?:структур\w*|схем\w*) (?:бд|таблиц)|\b(?:бд|данные) (?:обновляются|изменяются|удаляются)',cleaned):
        return 'T4','Меняются сохранённые данные или способ их хранения.'
    if re.search(r'между (?:вкладк|экран|раздел)|нескольк\w* (?:экран|вклад|раздел)|сквозн|синхрониз',cleaned):
        return 'T3','Связаны несколько экранов или сценариев.'
    if re.search(r'\b(?:переделать|переработать|перестроить|переписать|переработка|переделка|создать|добавить)'
                 r'\s+(?:(?:полностью|весь|целый|новый|всю|новую|целиком)\s+)*(?:раздел|модул|сценар|вкладк)|'
                 r'\b(?:изменить|менять|заменить|поменять|добавить|переделать|переписать|настроить|изменение|'
                 r'поменяй|измени|переработать|изменится|меняется)'
                 r'\s+(?:(?:новую|новый|существующую|основную|прежнюю)\s+)?'
                 r'(?:логик|механик|поведени|действи|обработчик|алгоритм|сценари|правил|порядок обработки|работу кнопк)|'
                 r'\b(?:по нажатию|при нажатии|кнопк\w* (?:… )?(?:должна |теперь )?)(?:[^.;]{0,40})'
                 r'(?:вместо|пересчит|рассчит|проверя|запуска|обрабатыва|выполня|сортир|фильтру)',cleaned):
        return 'T3','Меняется сценарий работы или логика действия.'
    if surface=='только документация':return 'T1','Изменение документации.'
    if ui:
        if re.search(r'элемент интерфейса|(?:добавить|убрать|скрыть|показать|переместить|переставить)\b|'
                     r'\b(?:размер|цвет|фон|шрифт|отступ|иконк|картинк|иллюстрац|оформлени|расположени|выравнив)',cleaned):
            return 'T2','Локальное изменение элемента интерфейса.'
        if re.search(r'текст|назван|заголов|переимен|надпис|подпис|опечат|формулиров|заменить … на …',cleaned):
            return 'T1','Локальная правка текста.'
        return 'T2','Изменение одного экрана.'
    return 'T3','Требуется проверка связей между сценариями.'


def release_decision(tier,customer,actor,phase,*,accepted=False,authorized=False,physical_pass=False):
    """Policy only. No side effects or live release capabilities."""
    if tier not in TIERS or customer not in ('owner','sergey') or not accepted:return False
    if phase=='candidate':return actor==(customer if tier in ('T1','T2') else 'owner')
    if phase=='production' and authorized and physical_pass:
        return actor==('codex' if tier in ('T1','T2') else 'owner')
    return False
