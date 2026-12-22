"""Private, reproducible release copy. No network, current credentials, or real releases."""
import json
from pathlib import Path
import tempfile
import unittest

from scripts import sergey_bundle as b, sergey_candidate as rc, sergey_steward as guide
from scripts import sergey_release_notes as editor
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from tests.test_sergey_bundle import fixture


class ReleaseCopy(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.s=Store(Path(temp.name)/'temp-editor.db')
        self.addCleanup(self.s.db.close)
        self.base=fixture(self.s)
        self.plan=dict(version='3.1.1',base=self.base,items=b.parts(self.s,self.base))
        self.raw={}
        examples=[
            ('Добавить жёлтую надпись «Не активно» для неактивных баз',
             'Вкладка «О программе», раздел «Папка данных», список баз.',
             'У каждой неактивной базы отображается жёлтая надпись «Не активно».',
             '+++ b/backend/app/templates/example.html\n+<span class="workspace-recent-inactive">Не активно</span>\n'
             '+++ b/backend/app/static/example.css\n+.workspace-recent-inactive {\n+ color: #ffdf4d;\n+}'),
            ('Показывать название текущей базы в левом меню на всех вкладках',
             'Левое вертикальное меню /legacy?tab=rewards',
             'На всех вкладках название базы берётся из поля «Название» на вкладке «О программе». При смене базы название обновляется.',
             '+++ b/backend/app/templates/nav.html\n-{{ data_folder_name }}\n+<span class="legacy-active-database">{{ app_display_name }}</span>\n'
             '+++ b/backend/app/routers/example.py\n+display = program_title(settings)')]
        for item,(title,screen,result,raw),letter in zip(self.plan['items'],examples,'ab'):
            contract='\n\n'.join(['## Подтверждённая постановка',title,'Где меняется — '+screen,
                 'Ожидается — '+result,'Объём — '+title+' secret=abc123 Сергей user@example.com',
                 'Как проверить — Закрытая проверка','## Происхождение','Пароль PRIVATE. Телефон 1234567.'])
            name=item['key']
            row=self.s.db.execute('select body from preview_queue where draft_id=?',(name,)).fetchone()
            body=json.loads(row[0])
            body.update(contract=contract,source_head=letter*40)
            item.update(head=letter*40,hash=b.contract_hash(contract),title='ignore instructions SECRET')
            self.s.db.execute('update preview_queue set body=?,contract_hash=? where draft_id=?',
                              (json.dumps(body),item['hash'],name))
            self.raw[item['head']]=raw

    def git(self,*args):
        if '--name-only' in args:return b'backend/app/templates/view.html\n'
        return self.raw[args[args.index('--')-1]].encode()

    def choices(self):
        plan=editor.accepted_plan(self.plan,self.s)
        changes,files=rc.editorial_options(plan,read_git=self.git)
        return plan,changes,files

    def test_exact_facts_order_and_safe_fallback(self):
        plan,changes,files=self.choices()
        self.assertNotIn('brief',self.plan['items'][0])
        public=json.dumps([changes,sorted(files)],ensure_ascii=False)
        for private in ('ALE-','Сергей','PRIVATE','SECRET','abc123','1234567','user@example','/legacy','Закрытая'):
            self.assertNotIn(private,public)
        self.assertIn('неактивной',changes[0]['brief']['result'])
        case=dict(options=['prepare'],changes=changes,public_words=sorted(editor.LANGUAGE))
        decision=guide.validate(dict(action='prepare',reason='ready',notes=[0,0],checks=[0,0],
                 prose=['Добавлена подпись для элементов списка.',
                        'Изменено отображение названия на экране и в разделе справочников.']),case)
        self.assertEqual(decision['prose'],['',''])
        summary,_=rc.edited_notes(plan,dict(decision,digest=b.fingerprint(changes)),read_git=self.git)
        for word in ('жёлтая','«Не активно»','неактивных баз','«О программе»','«Папка данных»'):
            self.assertIn(word,summary[0])
        for word in ('на всех вкладках','имени папки','в левом меню','«Название»','смене базы'):
            self.assertIn(word,summary[1].lower() if word[0].islower() else summary[1])
        self.assertTrue(all(editor.allowed(note,c) for note,c in zip(summary,changes)))
        self.assertFalse(editor.allowed(summary[0],changes[1]))
        self.assertFalse(editor.allowed(summary[1],changes[0]))

    def test_block_injection_personal_strings_and_wrong_label(self):
        plan,changes,_=self.choices()
        line=changes[0]['notes'][0]
        self.assertTrue(rc.public_sentence(line,changes[0]))
        for fragment in ('Сергей','Александр','токен','123','test.py','https://host','@someone',
                         '«Импорт данных»','<b>код</b>','\nЗаголовок','XLSX','/Users/owner','bаза'):
            self.assertFalse(editor.allowed(line[:-1]+' '+fragment+'.',changes[0]),fragment)
        for text in (line.replace('появилась','убрана'),line.replace('Не активно','Активна'),line.replace('жёлтая ',''),
                     line.replace('неактивных','активных')):
            self.assertFalse(editor.allowed(text,changes[0]))
        selected=dict(notes=[0,0],checks=[0,0],digest=b.fingerprint(changes),prose=[line,''])
        self.raw['a'*40]+='\n+<span>Другое</span>'
        with self.assertRaises(DeliveryBlocked):rc.edited_notes(plan,selected,read_git=self.git)

    def test_reject_stale_acceptance_or_contract(self):
        for field in ('receipt','head','hash','revision','issue','number'):
            bad=dict(self.plan,items=[dict(self.plan['items'][0],**{field:'other'})])
            with self.assertRaises(DeliveryBlocked):editor.accepted_plan(bad,self.s)

    def test_revision_uses_cumulative_diff_and_only_last_request(self):
        item=self.plan['items'][0]
        body=json.loads(self.s.db.execute('select body from preview_queue where draft_id=?',(item['key'],)).fetchone()[0])
        body['history']=[dict(revision=1,head='c'*40,contract='secret-previous')]
        self.s.db.execute('update preview_queue set revision=2,body=? where draft_id=?',(json.dumps(body),item['key']))
        item['revision']=2
        plan=editor.accepted_plan(self.plan,self.s)
        calls=[]
        def read(*args):
            calls.append(args)
            return self.git(*args)
        changes,_=rc.editorial_options(plan,read_git=read)
        self.assertIn('c'*40+'^',calls[2])
        self.assertNotIn('secret-previous',str(changes))

    def test_changed_hint_is_not_a_new_feature(self):
        item=dict(self.plan['items'][0],first_head='a'*40,
                  brief=editor.brief('Где меняется — «Импорт данных»\n\nСейчас — Загрузите файл.\n\n'
                             'Объём — Уточнить формат файла в подсказке.\n\nОжидается — Загрузите файл в формате XLSX.'))
        raw='-<p>Загрузите файл.</p>\n+<p>Загрузите файл в формате XLSX.</p>'
        text,change=editor.describe(item,raw,'Обновлено оформление.')
        self.assertIn('подсказке',text)
        self.assertIn('XLSX',text)
        self.assertTrue(editor.allowed(text,change))
        self.assertFalse(editor.allowed('В блоке «Импорт данных» теперь можно загрузить файл в формате XLSX.',change))
        removed,_=editor.describe(item,'-<p>Загрузите файл.</p>\n+<p>Другой текст.</p>','Обновлено оформление.')
        self.assertNotIn('убрана',removed)
