"""Server-side roles, admission and preview risk policy."""
import json
import re

TIERS=('T1','T2','T3','T4')
PAUSED='Разработка временно приостановлена. Новые задачи пока не принимаются. Ваши материалы сохранены. Попробуйте позже.'


def role(s,user):
    owner=int(s.meta('owner_preview_owner','0'))
    identity=json.loads(s.meta('identity','[]'))
    if len(identity)==3 and identity[2]!=owner:return None
    if type(user) is not int or user<=0:return None
    if user==owner:return 'owner'
    if len(identity)==3 and user==identity[1]:return 'sergey'
    return None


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
        cleaned=re.sub(r'\b(кнопк\w*|пункт меню|иконк\w*) удаления\b',r'\1',cleaned)
    if re.search(r'\b(?:'+destructive+r')\b|\b(?:авторизац|аутентификац|парол|токен|секрет|миграц|шифров|криптограф|восстановлен|установщик|апдейтер|резервн\w* коп|цифров\w* подпис|электронн\w* подпис|схем\w* (?:данн|баз)|баз\w* данн|права доступа|sqlite|windows|updater|auth|signing|schema|migration)|(?:изменить|записать|импортировать|сохранить|заменить|переместить) (?:файл|фото|медиа|данн|запис|баз)',cleaned):
        return 'T4','Затронуты данные, файлы или системные операции.'
    if re.search(r'между (?:вкладк|экран|раздел)|нескольк\w* (?:экран|вклад|раздел)|сквозн|синхрониз',literal):
        return 'T3','Связаны несколько экранов или сценариев.'
    if surface=='только документация':return 'T1','Изменение документации.'
    if ui:
        if re.search(r'элемент интерфейса|(?:добавить|убрать|скрыть|показать|изменить поведение|переместить|переставить)\b',cleaned):
            return 'T2','Локальное изменение элемента интерфейса.'
        if re.search(r'текст|назван|заголов|переимен|надпис|подпис|опечат|формулиров|заменить … на …',literal):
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
