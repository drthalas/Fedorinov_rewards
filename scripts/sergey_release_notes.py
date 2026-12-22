"""Public wording for Telegram delivery. Inputs are accepted revisions, never the chat."""
import json
import re
from html import unescape

try:
    from . import sergey_bundle as b
except ImportError:
    import sergey_bundle as b


# Public product language. A task may supply facts, but cannot add arbitrary words
# to the publication vocabulary. Quoted labels must also have evidence in the UI.
LANGUAGE = frozenset("""
а абзац автоматически активна активная активно активной активных баз база базам базе базой базу
базы без безопасный берётся блок блоке блоком боковом более больше букв буквах буклет буклета
был было быстро быстрого быстрый в введённых ввода вводе вернули вернуть версии версия
вертикальное вертикальном вид виден видимой видимость видимый видимым видна видно видны вкладка
вкладках вкладке вкладки вкладку вкладок вложений вложения вместо внесения вносит во
возвращается возвращена возвращено всем всему всех выбор выбора выборе выборка выбранная
выбранного выбранной выбранном выбранному выбранные выбранных выбрать выводится выгрузить
выгрузка выгрузки выделены выделяется высота главном горизонтального данные данных дата дате
даты двойники деталях для до добавили добавить добавлен добавлена добавлении добавлено
добавлены добавлять документов доступен доступна доступно доступны другие других другой есть
желтая желтой желтую желтым жёлтая жёлтого жёлтой жёлтую жёлтым за завершения заголовка
заголовок загружается загружать загружаются загруженного загруженные загрузите загрузить
загрузка загрузке загрузки загрузку закрытия заменена заменены заменили заменить заменён записи
записываются запись заполнении заполнения заполненный здесь знаки знаков значение значением
значения значит значка значок и идёт из изменена изменение изменении изменений изменения
изменениях изменено изменены изменили изменить изменяет изменять изменяются изменён изображение
изображений изображения или именам именем имени импорт импорта импортировать имя инструкции
инструкция интерфейса информации информацию информация использование используется исправили
исправить исправлен исправлена исправление исправления исправлено исправлены исправляет к
кавалера кавалеров кавалеры каждой каждом карточка карточках карточке карточки карточку кнопка
кнопке кнопки кнопкой кнопок команда команды комментарий комментария копии копия корректно
которая латинские латинских левого левое левой левом левую личности между меню меняет меняется
метка меткой можно на набор наград награду награды награждения награждённых над надписей
надписи надпись надписью надписями нажатии нажать нажмите название названием названию названия
названиям названиями называется написан написано наполнение напротив настроек настройка
настройками настройках не неактивная неактивной неактивные неактивными неактивных неверно
недавние недавних недоступна необходимо неоднозначные неполные нескольких новой новую новый
номер номера номеру нужно нужной о об обновили обновлена обновления обновлено обновлены
обновляется обновлять обновляются обновлён обслуживание одним одном окна окнах окне окно оно
описание описания остальные остальных остаются остаётся от отдельном открывается открывать
открытии открытия открыть отметка отметкой отмечается отмечены отображаемое отображается
отображалась отображались отображалось отображать отображаются отображение отображения
оформление ошибка ошибке ошибкой ошибку панели панель папка папке папки папку папок
перезагрузки переименован переименована переименовать переключение переключении переключения
переместили перенесена перенесли печати печать по повторить повторном под подписан подписана
подписано подписи подпись подписью подсказка подсказке подсказки подсказку подсказок
подставляется подставлять подтверждение подтверждении подтверждения подтверждён поиск поиска
показана показанный показано показать показывает показывается показывать показывают
показываются поле полностью положение пользователь пользователя полю поля полях пометка
пометкой помечены портрет портрета порядок после последнее последние появилась появились
появилось появился появление появляется пояснение пояснении поясняющий превратилась
предупреждение предупреждения предыдущая предыдущий прежняя при приложении примечание проверить
проверка проверках проверке проверки проверкой проверку проверок проверять программа программе
программы проект проекта производится пропадал пропадала пропадало просматривать просмотр
просмотра просмотре проще пункт пункте пустой пустом работы рабочий раздел раздела разделах
разделе размер разработка разработчик разработчиках разработчики ранее раньше расположена
расположение регистр режим режима резервной результат результата результатам результатов
результаты ручная ручной рядом с сведений сведения сейчас селектор скачать слева слов смене
сменить смены снова со содержание создания сообщение сообщении соответствующее соответствующий
сортировка сортировки сохранена сохранении сохранения сохранено сохранены сохранит сохранить
сохраняется сохраняются сохранён списка списке списком список способа справа справка справке
справки справочник справочников срабатывает сразу стал стала стало стандартизации
стандартизация стандартной статус статуса статусов страницах странице страницу страницы строка
строками строках строке строки строкой строку таблица таблицах таблице таблицу таблицы также
текст текста текущая текущего текущей текущих текущую теперь только у убрали убран убрана
убрано убрать удалена удалено удалены удалили удалить удалять удалён удобнее указан указана
указанное указано улучшен улучшена улучшено установлено уточнена уточнено уточнены уточнили
уточнить уточнён участники файл файла файле файлов файлы фильтр фильтра фильтрам фильтрации
фильтрация фильтров фильтры формат формата формате форматов форматом форме формулировка
формулировку формы фото фотографии фотографий фразу фразы цвет цветом целиком часть читабельнее
ширина экрана экране экрану экспорта элемента элементов этом
""".split())
ABBREVIATIONS = {'ФИО','XLS','XLSX','PDF','CSV','DOCX'}
SURFACES = ('О программе','Кавалеры','Поиск','Знаки','Сводная таблица','Справочник',
            'Обслуживание данных','Наполнение данных','Исправление данных','Стандартизация ФИО',
            'Импорт данных')
KNOWN_LABELS = SURFACES+('Последние базы','Папка данных','Название','База')
FIELDS = {'Задача':'goal','Где меняется':'screen','Где возникает':'screen','Сейчас':'before',
          'Фактически':'before','Ожидается':'result','Объём':'change'}
TOKEN = re.compile(r'[А-Яа-яЁё]+|[A-Z]+')
PRIVATE = re.compile(r'(?i)https?://\S+|\S*@\S*|[/\\]\S+|\b(?:ALE|TEST)-\d+|'
                     r'\b(?:токен|пароль|секрет|ключ|логин|password|token|key)\b\s*[:=]?\s*\S+|'
                     r'\b\w*\d\w*\b')
PRODUCT = ('баз','файл','папк','знак','наград','фото','изображ','кавалер','справочник',
           'вкладк','поле','меню','импорт','поиск','карточк','фильтр','буклет','режим',
           'печати','экспорт','подтвержден','портрет','формат','загруз','таблиц','фио','xlsx')


def brief(contract):
    """Project just the approved user-facing fields into a bounded set of public terms."""
    sections=contract.partition('\n\n## Происхождение')[0].split('\n\n')
    fields={}
    if len(sections)>1 and sections[0] in ('## Подтверждённая постановка','## Баг'):
        sections[1]='Задача — '+sections[1]
    for section in sections:
        name,sep,value=section.partition(' — ')
        if not sep or name not in FIELDS or FIELDS[name] in fields:continue
        tokens=TOKEN.findall(PRIVATE.sub(' ',value[:900]))
        terms=[t if t in ABBREVIATIONS else t.lower() for t in tokens
               if t in ABBREVIATIONS or t.lower() in LANGUAGE]
        if terms:fields[FIELDS[name]]=' '.join(terms[:60])
    return fields


def accepted_plan(plan,store):
    """Make an ephemeral copy for the writer. Do not mutate the signed release plan."""
    items=[]
    for item in plan['items']:
        row=store.db.execute('SELECT * FROM preview_queue WHERE draft_id=?',(item['key'],)).fetchone()
        b.check(row and row['identifier']==item['number'] and row['issue_id']==item['issue'],'knowledge_missing')
        body=json.loads(row['body'])
        history=body.get('history',[])
        if row['revision']==item['revision']:
            entry=dict(body,head=body['source_head'],contract_hash=row['contract_hash'])
        else:
            entry=next((x for x in history if x['revision']==item['revision']),{})
        b.check(entry.get('head')==item['head'] and entry.get('contract_hash')==item['hash']
                and b.contract_hash(entry['contract'])==item['hash']
                and entry.get('accepted_at') and entry.get('railway_only_acceptance')
                and b.fingerprint(entry['acceptance_request'])==item['receipt'],'knowledge_missing')
        first=history[0]['head'] if history else item['head']
        b.check(re.fullmatch('[a-f0-9]{40}',first),'knowledge_missing')
        items.append(dict(item,brief=brief(entry['contract']),first_head=first))
    return dict(plan,items=items)


def normalized(text):
    return ' '.join(text.lower().replace('ё','е').split())


def public_fragment(value):
    return (2<=len(value)<=78 and re.fullmatch(r'[А-Яа-яЁёA-Z ]+',value)
            and all(t in ABBREVIATIONS or t.lower() in LANGUAGE for t in value.split())
            and all(t in ABBREVIATIONS or t.islower() or (i==0 and t.istitle())
                    for i,t in enumerate(value.split())))


def visible(lines):
    # Literal HTML text only. Attributes, paths, template expressions and code are not labels.
    return list(dict.fromkeys(t for line in lines for fragment in re.findall(r'>([^<>{}]{2,450})<',line)
                             for raw in re.split(r'\.\s+',fragment)
                             if public_fragment(t:=' '.join(unescape(raw).strip(' .').split()))))


def describe(item,raw,default):
    """Derive concrete wording and required anchors from this change's own evidence."""
    context=item['brief']
    screen=context.get('screen','')
    target=' '.join(context.get(k,'') for k in ('goal','result','change'))
    evidence=screen+' '+target
    added=[l[1:] for l in raw.splitlines() if l.startswith('+') and not l.startswith('+++')]
    removed=[l[1:] for l in raw.splitlines() if l.startswith('-') and not l.startswith('---')]
    plus='\n'.join(added)
    minus='\n'.join(removed)
    now,old=visible(added),visible(removed)
    # Count distinct occurrences when a value and its label used to be identical.
    old_only=[t for t in old if minus.count('>'+t+'<')>plus.count('>'+t+'<')]
    labels=[t for t in KNOWN_LABELS if normalized(t) in normalized(evidence)]
    new=[t for t in now if t not in old and normalized(t) in normalized(target)]
    previous=normalized(evidence+' '+context.get('before',''))
    gone=[t for t in old if (t not in now or t in old_only) and (normalized(t) in previous or
          (len(t.split())>=3 and normalized(t).replace('xlsx','xls') in previous))]
    added_text=[t for t in now if t not in old]
    labels=list(dict.fromkeys(labels+new+gone))
    required=[]
    subject=next((t for t in reversed(SURFACES) if normalized(t) in normalized(screen)),None)
    place='В разделе «'+subject+'»' if subject else 'В программе'
    if subject in SURFACES[:5]:place='На вкладке «'+subject+'»'
    elif subject=='Импорт данных':place='В блоке «Импорт данных»'
    fallback=default
    operation=''
    # Prefer changes to the displayed value over an incidental stylesheet or router change.
    if ('legacy-active-database' in plus and 'app_display_name' in plus and 'program_title(' in plus
            and 'баз' in target and 'назван' in target and 'меню' in screen
            and 'всех вкладк' in target and 'лев' in screen and 'О программе' in labels and 'Название' in labels):
        previous_name=' вместо имени папки' if 'data_folder' in minus else ''
        fallback='В левом меню на всех вкладках'+previous_name+' теперь видно название текущей базы из поля «Название» на вкладке «О программе».'
        required=['баз','назван','лев','меню','всех вкладк','«название»','«о программе»']
        if 'смен' in target or 'переключ' in target:
            fallback+=' При смене базы оно обновляется автоматически.'
            required.append('смен|переключ')
        if previous_name:required.append('папк')
        operation='show'
    elif ('workspace-recent-inactive' in plus and 'Не активно' in new and 'неактивн' in target):
        yellow=bool(re.search(r'\.workspace-recent-inactive\s*\{[^}]*color:\s*#ffdf4d\b',plus,re.I))
        section=' в разделе «Папка данных»' if 'Папка данных' in labels else ''
        fallback=place+section+' у неактивных баз появилась '+('жёлтая ' if yellow else '')+'надпись «Не активно».'
        required=['баз','неактивн','«не активно»']
        if yellow:required.append('желт')
        if section:required.append('«папка данных»')
        operation='show'
    elif new:
        formats=[t for t in ('XLSX','XLS','PDF','CSV','DOCX') if t in TOKEN.findall(new[0])]
        if 'подсказк' in target and 'формат' in target and len(formats)==1:
            fallback=place+' в подсказке указан формат файла '+formats[0]+'.'
            required=['подсказ',formats[0].lower()]
        elif gone and max(len(gone[0]),len(new[0]))<=40:
            fallback=place+' вместо «'+gone[0]+'» теперь указано «'+new[0]+'».'
        elif 'вернуть' in target:
            fallback=place+' вернули пояснение «'+new[0]+'».'
        else:
            replaced=gone or 'заменить' in target or 'изменить' in target
            fallback=place+(' уточнили текст' if replaced else ' добавили надпись')+' «'+new[0]+'».'
        operation='replace' if gone else 'show'
        if not required:required=['«'+normalized(new[0])+'»']
    elif gone and not added_text and ('убрать' in target or 'удалить' in target):
        fallback=place+' убрана надпись «'+gone[0]+'».'
        operation='remove'
        required=['«'+normalized(gone[0])+'»','убра|удале']
    elif subject and ('убрать' in target or 'удалить' in target) and not added_text and set(old)-set(now):
        # The request may paraphrase the removed text. Quote only a verified fragment
        # that also matches at least two meaningful words in the approved task.
        removed_text=next((line for line in old if line not in now and
            len({w for w in normalized(line).split() if len(w)>4} & set(previous.split()))>=2),None)
        if removed_text:
            labels.append(removed_text)
            fallback=place+' убрана фраза «'+removed_text+'».'
            operation='remove'
            required=['убра|удале','«'+normalized(removed_text)+'»']
        else:fallback=place+' изменили текст подсказки.'
    elif subject:
        if 'подсказк' in target or 'текст' in target or 'фраз' in target:
            fallback=place+' изменили текст подсказки.'
        elif '.css' in raw:fallback=place+' обновлено оформление.'
        else:fallback=place+' обновлён интерфейс.'
    if subject and subject in labels and '«'+subject+'»' in fallback:
        required.append('«'+normalized(subject)+'»')
    facts=dict(brief=context,labels=labels,required=required,operation=operation,
               topics=[w for w in PRODUCT if w in normalized(evidence)],
               acronyms=sorted(t for t in ABBREVIATIONS if t in TOKEN.findall(evidence) and t in TOKEN.findall(raw)),
               evidence=b.fingerprint([item['hash'],item['head'],item['first_head'],raw]))
    return fallback,facts


def allowed(text,change):
    """Public prose can only use product language and labels anchored to this particular change."""
    if not isinstance(text,str) or not 16<=len(text)<=245 or text!=text.strip():return False
    if not re.fullmatch(r'[А-ЯЁ][А-Яа-яЁёA-Z «»,.—]{14,243}[.а-яё»A-Z]',text):return False
    if '  ' in text or re.search(r'\.(?! [А-ЯЁ]|$)',text) or len(text.split('. '))>2:return False
    plain=text
    for label in change['labels']:plain=plain.replace('«'+label+'»',' ')
    if '«' in plain or '»' in plain:return False
    for sentence in plain.rstrip('.').split('. '):
        for i,word in enumerate(TOKEN.findall(sentence)):
            if word in change['acronyms']:continue
            if word.lower() not in LANGUAGE or not (word.islower() or i==0 and word.istitle()):return False
    content=normalized(text)
    if any(not any(part in content for part in group.split('|')) for group in change['required']):return False
    if not any(w in content for w in change['topics']) and not any('«'+t+'»' in text for t in change['labels']):return False
    if not change['operation']:
        # A screen name alone does not make a generic description useful.
        detail=content
        for surface in SURFACES:detail=detail.replace('«'+normalized(surface)+'»','')
        if not any(w in detail for w in change['topics']) and not any(
                t not in SURFACES and '«'+t+'»' in text for t in change['labels']):return False
    if change['operation'] in ('show','replace') and re.search(
            r'убра|удале|не обнов|не отображ|не появ|не вид|не показыва',normalized(plain)):return False
    if change['operation']=='remove' and re.search(r'добав|появ|верну',normalized(plain)):return False
    if 'желт' in content and 'желт' not in change['required'] and 'желт' not in normalized(str(change['brief'])):return False
    return True
