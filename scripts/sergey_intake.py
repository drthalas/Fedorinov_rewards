#!/usr/bin/env python3
"""ALE-528: isolated, text-first Telegram intake. No delivery/release executor.

Only stdlib dependencies. Runtime data must live outside the product DB/media.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
import fcntl
import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
try:
    from . import sergey_policy as policy
except ImportError:
    import sergey_policy as policy
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
import uuid


QUESTIONS = (
    ("screen", "Где нужна доработка: экран, путь в меню или адрес страницы?"),
    ("actual", "Что происходит сейчас? Опишите шаги и наблюдаемый результат."),
    ("expected", "Какой результат нужен вместо этого?"),
    ("frozen", "Что обязательно сохранить без изменений? Если ограничений нет, напишите «нет»."),
    ("acceptance", "Как проверить готовность: какие действия выполнить и что должно получиться?"),
    ("surface", "Что затрагивает задача? Напишите: «только документация», «локальный интерфейс» "
     "или опишите другое. Укажите, если нужны изменения данных, обновления, доступа или Windows."),
)
TEAM_ID = "cc0f1982-1457-48af-967b-d56a672ee8ae"
PROJECT_ID = "d7ae5979-8aa5-4bc9-a6ee-479c898e15c2"
PARENT_ID = "d05f2c4e-b1be-4ab3-a1bb-98ddd7a2c205"
OWNER_LINEAR_ID = "0b34be60-67c7-46a0-925c-607afdc3180d"
BUG_LABEL_ID = "3040bb39-c2f4-4b52-b8db-41d68514f9ab"
LABEL_IDS = {
    "origin": "eaa83323-49ce-444c-8318-269629aa1f79",
    "T1": "6d2b7221-d983-465b-a152-90e9bcab715a",
    "T2": "48b2d173-a091-4777-9780-2be932c9c474",
    "T3": "e3687560-eefb-40d9-87bf-ee7e07344f46",
    "T4": "d1a2ee57-dc7d-4804-ab10-a434e92b40da",
}
SECRET_PATTERNS = (
    r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b",
    r"\b(?:lin_api_|sk-|ghp_|github_pat_)[A-Za-z0-9_-]{10,}\b",
    r"(?i)\b(?:bearer|token|password|api_key|пароль|токен)\s*[:= ]\s*\S+",
)


def safe_text(value: str) -> str:
    for pattern in SECRET_PATTERNS:
        value = re.sub(pattern, "[СЕКРЕТ СКРЫТ]", value)
    return value


def classify(draft: dict) -> tuple[str, str]:
    """Conservative proposal, never an execution authorization."""
    text = " ".join([draft["request"], *draft["answers"].values()]).lower()
    if draft.get("mini"):
        return policy.risk(draft['request']+'; '+draft['answers']['expected'],draft['answers'].get('surface',''))
    if re.search(r"updat|recover|packag|migrat|schema|signing|auth|secret|windows|"
                 r"обновлен|обновить|восстанов|упаков|миграц|схем|удален|удалить|"
                 r"удалён|подпис|авторизац|секрет|парол|токен|sqlite|баз[ауые]|медиа", text):
        return "T4", "Данные или защищённая системная область: требуется Александр."
    surface = draft["answers"].get("surface", "").strip().lower().rstrip(".")
    if surface == "только документация":
        return "T1", "Заявлена только документация; исполнитель проверяет фактический diff."
    if surface == "локальный интерфейс":
        return "T2", "Заявлен узкий локальный интерфейс; зависимости и diff требуют перепроверки."
    return "T3", "Сложность или границы неоднозначны: требуется Александр."


class Store:
    def __init__(self, path: Path, *, read_only: bool = False):
        application_id = 0x414C4535
        if path.is_symlink():
            raise ApiError("State must not be a symlink")
        if path.exists() and path.stat().st_size:
            # Inspect without writes before journal mode, permissions or migrations.
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as probe:
                if probe.execute("PRAGMA application_id").fetchone()[0] != application_id:
                    raise ApiError("Refusing non-intake database; select a dedicated new state path")
        if read_only:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(f"PRAGMA application_id={application_id}")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS updates(id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS drafts(
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox(
                key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', result TEXT, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS analysis_jobs(
                id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, revision INTEGER NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS material_jobs(
                id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, source_update INTEGER NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS task_cache(
                draft_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, body TEXT NOT NULL, fetched REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS preview_queue(
                draft_id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,issue_id TEXT NOT NULL,identifier TEXT NOT NULL,
                revision INTEGER NOT NULL,contract_revision INTEGER NOT NULL,contract_hash TEXT NOT NULL,
                stage TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 0,owner TEXT,fence INTEGER NOT NULL DEFAULT 0,
                lease_until REAL NOT NULL DEFAULT 0,body TEXT NOT NULL,updated REAL NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS one_owner_preview ON preview_queue(active) WHERE active=1;
        """)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def meta(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))

    def save(self, draft: dict):
        draft["updated_at"] = time.time()
        self.db.execute("INSERT OR REPLACE INTO drafts VALUES(?,?,?)",
                        (draft["id"], draft["user_id"], json.dumps(draft, ensure_ascii=False)))

    def current(self, user_id: int) -> dict | None:
        row = self.db.execute("SELECT body FROM drafts WHERE id=? AND user_id=?",
                              (self.meta(f"current:{user_id}"), user_id)).fetchone()
        return json.loads(row[0]) if row else None

    def enqueue(self, key: str, kind: str, payload: dict):
        if kind=='telegram' and payload.get('chat_id')==policy.OWNER_AS_REQUESTER:
            payload=dict(payload,chat_id=policy.recipient(self,policy.OWNER_AS_REQUESTER),
                         text='Режим Сергея · '+payload['text'])
        self.db.execute("INSERT OR IGNORE INTO outbox(key,kind,payload,updated) VALUES(?,?,?,?)",
                        (key, kind, json.dumps(payload, ensure_ascii=False), time.time()))

    def event(self, kind: str, detail: str):
        # Deliberately no raw API errors, credentials, chat IDs or message bodies.
        self.db.execute("INSERT INTO events(at,kind,detail) VALUES(?,?,?)", (time.time(), kind, detail))

    def queue_analysis(self, draft: dict):
        self.db.execute("UPDATE analysis_jobs SET status='superseded',updated=? WHERE draft_id=? AND status='pending' AND revision<?",
                        (time.time(), draft["id"], draft["revision"]))
        self.db.execute("INSERT OR IGNORE INTO analysis_jobs(id,draft_id,revision,payload,updated) VALUES(?,?,?,?,?)",
                        (f"{draft['id']}:{draft['revision']}", draft["id"], draft["revision"],
                         json.dumps(draft, ensure_ascii=False), time.time()))

    def recover_analysis(self):
        with self.transaction():
            self.db.execute("UPDATE analysis_jobs SET status='pending',updated=? WHERE status='running' AND attempts<2", (time.time(),))
            for row in self.db.execute("SELECT * FROM analysis_jobs WHERE status='running' AND attempts>=2").fetchall():
                self.db.execute("UPDATE analysis_jobs SET status='failed',error='interrupted_limit',updated=? WHERE id=?", (time.time(), row["id"]))
                draft_row = self.db.execute("SELECT body FROM drafts WHERE id=?", (row["draft_id"],)).fetchone()
                draft = json.loads(draft_row[0]) if draft_row else None
                if draft and draft["revision"] == row["revision"] and draft["state"] == "analyzing":
                    draft["state"] = "analysis_failed"
                    self.save(draft)

    def claim(self) -> dict | None:
        with self.transaction():
            row = self.db.execute("SELECT * FROM outbox WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE outbox SET status='sending', updated=? WHERE key=?", (time.time(), row["key"]))
                return dict(row)
        return None

    def recover(self):
        with self.transaction():
            self.db.execute("UPDATE outbox SET status='pending' WHERE status IN ('sending','uncertain') AND kind='ui_read'")
            self.db.execute("UPDATE outbox SET status='pending' WHERE status IN ('sending','uncertain') AND kind IN ('telegram_markup')")
            for r in self.db.execute("SELECT key,payload FROM outbox WHERE status IN ('sending','uncertain') AND kind='ui_screen'").fetchall():
                user=json.loads(r['payload'])['user_id'];nav=json.loads(self.meta('nav:'+str(user),'{}'))
                if nav.get('message_id'):self.db.execute("UPDATE outbox SET status='pending' WHERE key=?",(r['key'],))
            self.db.execute("UPDATE outbox SET status='uncertain',updated=? WHERE status='sending'", (time.time(),))

    def status(self) -> dict:
        has_analysis = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analysis_jobs'").fetchone()
        return {"paused": self.meta("paused") == "1", "offset": int(self.meta("offset", "0")),
                "heartbeat_unix": self.meta("heartbeat"),
                "linear_connection": self.meta("linear_connection", "not_checked"),
                "analyst_runtime": self.meta("analyst_runtime", "legacy-questionnaire"),
                "analysis_jobs": [dict(r) for r in self.db.execute("SELECT status,count(*) AS count FROM analysis_jobs GROUP BY status")] if has_analysis else [],
                "outbox": [dict(r) for r in self.db.execute(
                    "SELECT kind,status,count(*) AS count FROM outbox GROUP BY kind,status")],
                "delivery_executor": "not_connected", "physical_updater_gate": "not_connected"}


def summary(draft: dict) -> str:
    if draft.get("analysis"):
        a = draft["analysis"]
        marker = "TEST/ALE-528 — только QA, исполнение/release запрещены.\n" if draft.get("test_only") or any("TEST/ALE-528" in s["text"] for s in draft["sources"]) else ""
        if not marker and draft["role"] == "owner" and any("DELIVERY PILOT/ALE-528" in s["text"] for s in draft["sources"]):
            marker = "DELIVERY PILOT/ALE-528 — только реализация и Railway preview по exact ID/revision; release выключен.\n"
        text = (marker + f"Задача: {a['title']}\nГде: {a['screen']}\nСейчас: {a['actual']}\nНужно: {a['expected']}\n"
                + "Scope: " + "; ".join(a["scope"]) + "\n"
                + "Сохранить: " + "; ".join(a["frozen"]) + "\n"
                + "Проверка: " + "; ".join(a["acceptance"]) + "\n"
                + f"Tier: {draft['tier']}. {draft['tier_reason']}\n")
        if a["image_observations"]:
            text += "На скриншоте: " + "; ".join(a["image_observations"]) + "\n"
        footer=('Подтверждение создаст одну Linear issue и поставит T1/T2 в Owner-очередь реализации до Railway. T3/T4 ждут решения Owner; candidate/Windows/main/production выключены.' if draft.get('owner_preview_mode') and not marker.startswith('TEST') else 'После подтверждения она появится в «Мои задачи»; исполнение требует разрешения.')
        return text + ('Подтвердить доработку той же задачи Linear? Новая issue не создаётся; затем новый Railway preview.' if draft.get('feedback_for') else "Создать задачу в Linear? "+footer)
    answers = draft["answers"]
    return (f"Задача: {draft['request']}\nГде: {answers['screen']}\nСейчас: {answers['actual']}\n"
            f"Нужно: {answers['expected']}\nСохранить: {answers['frozen']}\n"
            f"Проверка: {answers['acceptance']}\nОбласть: {answers['surface']}\n"
            f"Предварительный tier: {draft['tier']}. {draft['tier_reason']}\n"
            "Создать эту задачу в Linear? Это подтверждает постановку задачи; исполнение ещё не подключено.")


def buttons(draft: dict) -> list:
    return [[{"text": title, "callback_data": f"{action}:{draft['id']}:{draft['revision']}"}]
            for title, action in [("Подтвердить доработку" if draft.get('feedback_for') else "Создать задачу", "create"), ("Уточнить", "edit"), ("Отменить замечания" if draft.get('feedback_for') else "Отмена", "cancel")]]


def contract(draft: dict) -> dict:
    sources = "\n".join(f"- Telegram message_id={s['message_id']}, update_id={s['update_id']}"
                        + (f", ответ на уточнение {s['question_round']}" if 'question_round' in s else '') + f": {s['text']}"
                        for s in draft["sources"])
    role = "Сергея" if draft["role"] == "sergey" else "Александра (Owner)"
    test_only = bool(draft.get("test_only")) or any("TEST/ALE-528" in s["text"] for s in draft["sources"])
    delivery_pilot = not draft.get('owner_preview_mode') and not test_only and draft["role"] == "owner" and any("DELIVERY PILOT/ALE-528" in s["text"] for s in draft["sources"])
    title = draft.get("analysis", {}).get("title", draft["request"])[:110]
    if test_only and "TEST/ALE-528" not in title:
        title = "TEST/ALE-528: " + title
    if delivery_pilot and "DELIVERY PILOT/ALE-528" not in title:
        title = "DELIVERY PILOT/ALE-528: " + title
    test_guard = ("## TEST/ALE-528 — только E2E\n\n"
                  f"Фактический инициатор: {role}. Сценарий имитирует запрос Сергея.\n"
                  "EXECUTION_ALLOWED=false\nRELEASE_ALLOWED=false\n"
                  "Не реализовывать и не выпускать. После проверки перевести задачу в отменённый статус.\n\n"
                  if test_only else "")
    pilot_guard = ("## DELIVERY PILOT/ALE-528\n\n"
                   "Запрошены только реализация согласованного scope и Railway preview. "
                   "Разрешение задаётся в private pilot config точными issue ID, revision и contract hash. "
                   "Сам marker не даёт права исполнения. GENERAL_QUEUE_ALLOWED=false; RELEASE_ALLOWED=false.\n"
                   f"Worker branch: `delivery/{draft['id']}-r{draft['revision']}`. "
                   "Изолированный worktree/session; ветку живой intake-сессии не переключать.\n\n"
                   if delivery_pilot else "")
    owner_guard=("## OWNER PREVIEW PILOT\n\n"
                 f"Code-assigned mode {draft['owner_preview_mode']}; issue/revision assigned after confirmed Linear create. "
                 "Owner confirmed task; T1/T2 implementation and Railway only. One active delivery, others queued. "
                 "T3/T4 require Owner decision. CANDIDATE_ALLOWED=false; WINDOWS_UPDATER_ALLOWED=false; "
                 "PRODUCT_MAIN_ALLOWED=false; RELEASE_ALLOWED=false; SERGEY_NOTIFICATIONS_ALLOWED=false.\n\n"
                 if draft.get('owner_preview_mode') and not test_only else '')
    return {
        # Draft IDs are already uuid4 and are persisted before confirmation.
        # Linear explicitly requires v4: a deterministic uuid5 is rejected.
        "id": str(uuid.UUID(draft["id"])),
        "title": f"[{draft['tier']}] " + title,
        "tier": draft["tier"],
        "test_only": test_only,
        "delivery_pilot": delivery_pilot,
        "description": (
            test_guard + owner_guard + pilot_guard +
            f"## Подтверждённая постановка от {role}\n\n{summary(draft)}\n\n"
            f"## Происхождение\n\nДиалог `{draft['id']}`, revision `{draft['revision']}`. "
            "Автор Linear — подключённая интеграция; происхождение не подменяет автора. "
            f"Явное подтверждение создания: update_id={draft['confirmation_update']}.\n\n" +
            (f"Завершение описания: update_id={draft.get('description_finished_update')}; "
             f"явная передача аналитику: update_id={draft.get('analyst_transfer_update')}.\n\n" if draft.get('ui_version') else '') +
            f"## Исходные сообщения и ответы\n\n{sources}\n\n"
            "Private Telegram не даёт общедоступных ссылок: материалы связаны по message_id/update_id "
            "и сохраняются в защищённом локальном журнале диалога.\n\n"
            "## Ограничения исполнения\n\n" +
            ("Статус: isolated delivery pilot; исполнение только по exact private authorization. " if delivery_pilot else
             ('Статус: Owner preview queue; только T1/T2 до Railway, T3/T4 — решение Owner; релизные стадии запрещены. ' if owner_guard else "Статус: intake-only, автоматическое исполнение выключено до Owner acceptance системы. ")) +
            "Tier предварительный по docs/context/LINEAR_PROCESS.md. Исполнитель повторно проверяет "
            "сложность, фактический diff и зависимости; неоднозначность и T3/T4 передаются Александру. "
            "Updater/recovery/packaging, schema/migrations, удаление данных, signing/auth/secrets "
            "и Windows system behavior требуют Owner. Все write-тесты только TEMP.\n\n"
            "## Последующие gates (не подключены)\n\n"
            "Railway exact HEAD + revision → явная приёмка Сергея → candidate exact HEAD → "
            "самостоятельный physical Windows updater gate → production → штатный notification journal. "
            "Любое изменение HEAD/контракта инвалидирует приёмку. Без product PASS и physical updater "
            "PASS production запрещён. Общие repo rules сохраняются."
        ),
    }


class Intake:
    def __init__(self, store: Store, sergey_id: int, owner_id: int, *, contextual: bool = False, menu_ui: bool = False):
        if min(sergey_id, owner_id) <= 0 or sergey_id == owner_id:
            raise ValueError("Нужны два различных проверенных Telegram user ID")
        self.store = store
        self.roles = {sergey_id: "sergey", owner_id: "owner"}
        self.contextual = contextual
        self.menu_ui = menu_ui

    def process(self, update: dict):
        s = self.store
        update_id = int(update["update_id"])
        with s.transaction():
            if s.db.execute("SELECT 1 FROM updates WHERE id=?", (update_id,)).fetchone():
                return
            s.db.execute("INSERT INTO updates VALUES(?)", (update_id,))
            s.set_meta("offset", str(max(update_id + 1, int(s.meta("offset", "0")))))
            callback = update.get("callback_query")
            message = (callback or {}).get("message") if callback else update.get("message")
            actor = (callback or message or {}).get("from", {})
            user_id = actor.get("id")
            chat = (message or {}).get("chat", {})
            if (user_id not in self.roles or actor.get("is_bot") or chat.get("type") != "private"
                    or chat.get("id") != user_id):
                s.event("input_rejected", "unauthorized_or_unsupported")
                return
            s.event("input_accepted", json.dumps({
                "update_id": update_id, "message_id": message.get("message_id"),
                "role": self.roles[user_id], "kind": "callback" if callback else "message"}))
            if s.meta('owner_preview_only')=='1' and self.roles[user_id]!='owner':
                if s.meta('mini_railway_only')=='1' and policy.role(s,user_id)=='sergey':
                    notice=policy.PAUSED if not policy.accepting(s) else 'Откройте «Меню» рядом с полем ввода, чтобы создать задачу или посмотреть свои задачи.'
                    if callback:
                        s.enqueue(f'ack:{update_id}','telegram_ack',{'callback_query_id':callback['id'],'text':notice,'show_alert':True})
                    else:
                        s.enqueue(f'sergey-entry:{update_id}','telegram',{'chat_id':user_id,'text':notice})
                else:s.event('owner_preview_input_held','non_owner')
                return
            if s.meta('mini_railway_only')=='1':
                if callback:
                    s.enqueue(f"ack:{update_id}", "telegram_ack", {"callback_query_id": callback["id"], "text":"Откройте «Меню» рядом с полем ввода."})
                    return
                if message.get('text','').strip() in ('/start','/menu','Меню','/new','/mytasks','Создать задачу','Мои задачи'):
                    s.enqueue(f"mini-launch:{update_id}",'telegram',{'chat_id':user_id,'text':'Откройте «Меню» рядом с полем ввода. Ваши материалы сохранены.','reply_markup':{'remove_keyboard':True}})
                    return
            if callback:
                s.enqueue(f"ack:{update_id}", "telegram_ack", {"callback_query_id": callback["id"]})

            def reply(text: str, keyboard: list | None = None):
                if s.meta('navigation_enabled') == '1':
                    try:from .sergey_navigation import emit
                    except ImportError:from sergey_navigation import emit
                    emit(s,user_id,f'reply:{update_id}',text,keyboard);return
                payload = {"chat_id": user_id, "text": text}
                if keyboard:
                    payload["reply_markup"] = {"inline_keyboard": keyboard}
                s.enqueue(f"reply:{update_id}", "telegram", payload)

            text = safe_text(str((message or {}).get("text", "")).strip()) if not callback else ""
            draft = s.current(user_id)
            if s.meta('owner_preview_only')=='1' and callback and callback.get('data','').startswith(('prod:','gate:')):
                reply('В Owner preview-пилоте candidate, Windows updater и production отключены.');return
            if s.meta('navigation_enabled')=='1':
                try:from .sergey_navigation import before as navigation_before
                except ImportError:from sergey_navigation import before as navigation_before
                try:consumed,text,callback=navigation_before(s,user_id,text,callback)
                except (ValueError,KeyError,IndexError):reply('Кнопка устарела. Откройте «Меню»; данные сохранены.');return
                if consumed:return
                if callback:
                    update={**update,'callback_query':callback}
                draft=s.current(user_id)
            if s.meta('owner_preview_only')=='1' and callback and callback.get('data','').startswith(('prod:','gate:')):
                reply('Релизные стадии отключены в Owner preview-пилоте.');return
            if s.meta('owner_preview_only')=='1':
                try:from .sergey_preview import handle_feedback
                except ImportError:from sergey_preview import handle_feedback
                if handle_feedback(self,update,message,callback,user_id,text):return
            if callback and callback.get("data", "").startswith("prod:"):
                try:
                    from .sergey_production import callback as production_callback
                except ImportError:
                    from sergey_production import callback as production_callback
                reply(production_callback(s, update, user_id, self.roles[user_id]))
                return
            if callback and callback.get("data", "").startswith("gate:"):
                try:
                    from .sergey_acceptance import callback as acceptance_callback
                except ImportError:
                    from sergey_acceptance import callback as acceptance_callback
                reply(acceptance_callback(s, update, user_id, self.roles[user_id]))
                return
            if text in {"/pause", "/resume"}:
                if self.roles[user_id] != "owner":
                    reply("Пауза и возобновление доступны Александру.")
                else:
                    s.set_meta("paused", "1" if text == "/pause" else "0")
                    reply("Приём приостановлен." if text == "/pause" else "Приём возобновлён.")
                return
            if text.startswith("/delivery_"):
                if self.roles[user_id] != "owner":
                    reply("Delivery controls доступны только Александру.")
                    return
                command, _, argument = text.partition(" ")
                if command in {"/delivery_pause", "/delivery_resume"}:
                    s.set_meta("delivery_paused", "1" if command == "/delivery_pause" else "0")
                    reply("Delivery на паузе." if command == "/delivery_pause" else "Delivery resume запрошен; только точный разрешённый пилот.")
                elif command == "/delivery_cancel" and re.fullmatch(r"ALE-\d+", argument.strip()):
                    s.set_meta("delivery_cancel:" + argument.strip(), "1")
                    reply("Отмена delivery сохранена. Уже отправленный запрос deployment не отзывается.")
                elif command == "/delivery_status":
                    reply(s.meta("delivery_status", "Delivery worker не подключён. Общая очередь и release выключены."))
                else:
                    reply("Команды: /delivery_status, /delivery_pause, /delivery_resume, /delivery_cancel ALE-ID.")
                return
            if self.menu_ui:
                try:
                    from .sergey_ui import handle as ui_handle
                except ImportError:
                    from sergey_ui import handle as ui_handle
                if ui_handle(self, update, message, callback, user_id, text):
                    return
            if text == "/status":
                if draft and draft["state"] == "summary" and s.meta("paused") != "1":
                    reply(summary(draft), buttons(draft))
                    return
                uncertain = s.db.execute("SELECT count(*) FROM outbox WHERE status='uncertain'").fetchone()[0]
                acceptance = json.loads(s.meta("acceptance_current", "null"))
                reply(f"Приём: {'пауза' if s.meta('paused') == '1' else 'включён'}. "
                      f"Диалог: {draft['state'] if draft else 'нет'}. "
                      f"{draft.get('issue_url', '') if draft else ''} "
                      f"Linear: {'ожидает подключения' if s.meta('linear_connection') == 'not_connected' else 'проверяется сервисом'}. "
                      f"Операций для сверки Александром: {uncertain}. Delivery: /delivery_status. "
                      f"Candidate/updater approval: {acceptance['state'] if acceptance else 'не запрошено'}. "
                      f"Production: {s.meta('production_status', 'не запрошена')}. Общая очередь выключена.")
                return
            if s.meta("paused") == "1":
                reply("Приём на паузе Александра. Подтверждения сохранены; новые задачи не создаются.")
                return
            if callback:
                parts = callback.get("data", "").split(":")
                if (len(parts) != 3 or not draft or parts[1] != draft["id"]
                        or parts[2] != str(draft["revision"]) or draft["state"] != "summary"):
                    reply("Эта кнопка уже обработана или резюме изменилось. Используйте /status.")
                    return
                if parts[0] == "create":
                    if draft.get('feedback_for'):
                        if s.meta('owner_preview_only')!='1':reply('Owner preview-пилот отключён; доработка сохранена.');return
                        try:from .sergey_preview import confirm_revision
                        except ImportError:from sergey_preview import confirm_revision
                        try:confirm_revision(s,draft,update_id)
                        except ValueError:reply('Шаг доработки изменился. Обновите карточку, материалы сохранены.');return
                        reply('Новая постановка подтверждена. Обновляю ту же задачу Linear; затем доработка и новый preview.');return
                    draft["state"] = "confirmed"
                    draft["confirmation_update"] = update_id
                    if s.meta('owner_preview_only')=='1' and self.roles[user_id]=='owner':
                        draft['owner_preview_mode']=s.meta('owner_preview_mode')
                    s.save(draft)
                    s.enqueue(f"linear:{draft['id']}", "linear", {"draft_id": draft["id"], **contract(draft)})
                    s.event("confirmed", draft["id"])
                    if s.meta("linear_connection") == "not_connected":
                        reply("Подтверждение сохранено локально. Linear ожидает подключения; "
                              "задача там ещё не создана. Ссылку пришлю после подтверждённой записи.")
                    else:
                        reply("Подтверждение сохранено. Создаю задачу в Linear; ссылку пришлю после ответа сервиса.")
                elif parts[0] == "edit":
                    draft.update(state="asking", answers={}, revision=draft["revision"] + 1)
                    s.save(draft)
                    reply("Что изменить в резюме? Остальной контекст сохранён." if self.contextual
                          else "Уточним постановку заново. " + QUESTIONS[0][1])
                elif parts[0] == "cancel":
                    if draft.get('feedback_for'):
                        try:from .sergey_preview import cancel_feedback
                        except ImportError:from sergey_preview import cancel_feedback
                        cancel_feedback(s,draft,update_id);reply('Замечания отменены. Сама задача и preview сохранены.');return
                    draft["state"] = "cancelled"
                    s.save(draft)
                    reply("Создание отменено. Для новой задачи — /new.")
                return
            if text == "/cancel":
                if draft and draft["state"] in {"asking", "summary", "analyzing", "analysis_failed"}:
                    draft["state"] = "cancelled"
                    s.save(draft)
                    reply("Создание отменено.")
                else:
                    reply("Нет неподтверждённой задачи. Подтверждённую запись отменяет Александр в Linear.")
                return
            if text in {"/start", "/new"}:
                if draft and draft["state"] in {"asking", "summary", "confirmed", "analyzing", "analysis_failed"}:
                    reply("Уже есть диалог. Продолжите ответы, /status или /cancel до подтверждения.")
                else:
                    s.set_meta(f"current:{user_id}", "")
                    reply("Опишите одну доработку текстом, голосом или приложите скриншот. "
                          "Не присылайте пароли или токены." if self.contextual else
                          "Опишите одну доработку. Не присылайте пароли или токены. "
                          "Текстовый пилот: голос пока нужно расшифровать вручную, скриншот можно приложить как контекст.")
                return
            if self.contextual:
                self.contextual_input(update_id, message, user_id, text, draft, reply)
                return
            if (message or {}).get("photo"):
                if not draft or draft["state"] not in {"asking", "summary"}:
                    reply("Сначала опишите задачу текстом, затем приложите скриншот.")
                else:
                    # Store opaque Telegram reference only, never token-bearing getFile URLs.
                    draft.setdefault("attachments", []).append({
                        "message_id": message["message_id"], "file_id": message["photo"][-1]["file_id"]})
                    draft["sources"].append({"message_id": message["message_id"], "update_id": update_id,
                                             "text": "[Скриншот: контекст; визуально ещё не проанализирован]"})
                    if draft["state"] == "summary":
                        draft.update(state="asking", answers={}, revision=draft["revision"] + 1)
                    s.save(draft)
                    reply("Скриншот связан с диалогом. Опишите важное на нём текстом. "
                          + QUESTIONS[len(draft["answers"])][1])
                return
            if not text:
                reply("Для текстового пилота пришлите текст или ручную расшифровку голоса. Ответ не засчитан.")
                return
            if len(text) > 450:
                reply("Сократите ответ до 450 символов, чтобы резюме целиком поместилось в сообщение.")
                return
            if text.lower().strip(". !") in {"не знаю", "непонятно", "как обычно", "сам реши", "потом", "?"}:
                reply("Нужно конкретное наблюдаемое описание. " +
                      (QUESTIONS[len(draft["answers"])][1] if draft and draft["state"] == "asking"
                       else "Опишите одну доработку и её результат."))
                return
            if text.startswith("/"):
                reply("Команды: /new, /status, /cancel. Александр: /pause, /resume.")
                return
            if draft and draft["state"] in {"summary", "confirmed", "created"}:
                reply("Используйте кнопки под резюме, /status или /new после завершения диалога.")
                return
            source = {"message_id": message["message_id"], "update_id": update_id, "text": text}
            if not draft or draft["state"] == "cancelled":
                draft = {"id": uuid.uuid4().hex, "user_id": user_id, "role": self.roles[user_id],
                         "request": text, "answers": {}, "sources": [source], "revision": 1, "state": "asking"}
                s.set_meta(f"current:{user_id}", draft["id"])
                reply(QUESTIONS[0][1])
            else:
                draft["sources"].append(source)
                draft["answers"][QUESTIONS[len(draft["answers"])][0]] = text
                if len(draft["answers"]) == len(QUESTIONS):
                    draft["tier"], draft["tier_reason"] = classify(draft)
                    draft["state"] = "summary"
                    reply(summary(draft), buttons(draft))
                else:
                    reply(QUESTIONS[len(draft["answers"])][1])
            s.save(draft)

    def contextual_input(self, update_id, message, user_id, text, draft, reply):
        s = self.store
        if text == "/retry":
            if not draft or draft["state"] != "analysis_failed":
                reply("Нет неудавшегося анализа. Текущая операция уже сохранена.")
                return
            key = f"{draft['id']}:{draft['revision']}"
            changed = s.db.execute("UPDATE analysis_jobs SET status='pending',updated=? WHERE id=? AND status='failed' AND attempts<2", (time.time(), key)).rowcount
            if changed:
                draft["state"] = "analyzing"; s.save(draft)
                reply("Повторяю анализ сохранённого сообщения. Задача ещё не создаётся.")
            else:
                reply("Лимит повторов исчерпан. Добавьте уточнение новым сообщением или /cancel.")
            return
        if text.startswith("/"):
            reply("Команды: /new, /status, /cancel, /retry. Александр: /pause, /resume.")
            return
        if draft and draft["state"] in {"confirmed", "created"}:
            reply("Подтверждённая постановка сохранена. Для новой задачи — /new.")
            return
        media = None
        if message.get("photo"):
            media = {**message["photo"][-1], "kind": "photo"}
        elif message.get("voice") or message.get("audio"):
            media = {**(message.get("voice") or message["audio"]), "kind": "voice" if message.get("voice") else "audio"}
        elif message.get("document"):
            document = message["document"]
            mime = document.get("mime_type", "")
            if mime in {"image/png", "image/jpeg", "image/webp"}:
                media = {**document, "kind": "photo"}
            elif mime.startswith("audio/"):
                media = {**document, "kind": "audio-document"}
        if not text and not media:
            reply("Поддерживаются текст, голос/аудио и PNG/JPEG/WebP. Пришлите понятное описание.")
            return
        text = safe_text(text or str(message.get("caption", "")))
        if len(text) > 4000:
            reply("Сократите сообщение до 4000 символов.")
            return
        if media and (media.get("file_size", 0) > 15 * 1024 * 1024 or media.get("duration", 0) > 180):
            reply("Вложение слишком большое: до 15 МБ, голос до 3 минут.")
            return
        source = {"message_id": message["message_id"], "update_id": update_id,
                  "text": text or ("[Скриншот]" if media["kind"] == "photo" else "[Голосовое сообщение]")}
        if media:
            source.update(media=media, caption=text)
        if not draft or draft["state"] == "cancelled":
            draft = {"id": uuid.uuid4().hex, "user_id": user_id, "role": self.roles[user_id],
                     "request": source["text"], "answers": {}, "sources": [], "revision": 0}
            s.set_meta(f"current:{user_id}", draft["id"])
        if len(draft["sources"]) >= 30:
            reply("Слишком длинный диалог. Сохраните постановку или отмените её командой /cancel.")
            return
        draft["sources"].append(source)
        draft.update(state="analyzing", revision=draft["revision"] + 1)
        s.save(draft); s.queue_analysis(draft)
        reply("Сообщение сохранено. Анализирую контекст; задачу создам только после вашего подтверждения.")


def analysis_one(store: Store, engine) -> bool:
    with store.transaction():
        if store.meta("paused") == "1":
            return False
        row = store.db.execute("SELECT * FROM analysis_jobs WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
        if not row:
            return False
        store.db.execute("UPDATE analysis_jobs SET status='running',attempts=attempts+1,updated=? WHERE id=?", (time.time(), row["id"]))
    draft = json.loads(row["payload"])
    try:
        prepared, result = engine.analyze(draft)
        # Engine boundary is also validated in code, even for a replaced adapter.
        try:
            from .sergey_analyst import validate_result
        except ImportError:
            from sergey_analyst import validate_result
        result = {k: safe_text(v) if isinstance(v, str) else [safe_text(x) for x in v] if isinstance(v, list) else v
                  for k, v in result.items()}
        validate_result(result)
        with store.transaction():
            current = store.current(draft["user_id"])
            if not current or current["id"] != draft["id"] or current["revision"] != draft["revision"] or current["state"] != "analyzing":
                store.db.execute("UPDATE analysis_jobs SET status='superseded',updated=? WHERE id=?", (time.time(), row["id"]))
                return True
            current["sources"] = prepared["sources"]
            current["analysis_runtime"] = engine.runtime() if hasattr(engine, "runtime") else {"analyst": "test-adapter"}
            current["analysis"] = result
            if store.meta('owner_preview_only')=='1' and current['role']=='owner':current['owner_preview_mode']=store.meta('owner_preview_mode')
            current["answers"] = {k: result[k] for k in ["screen", "actual", "expected", "surface"]}
            current["answers"].update(frozen="; ".join(result["frozen"]), acceptance="; ".join(result["acceptance"]))
            guard_tier, guard_reason = classify(current)
            current["tier"] = max(result["tier"], guard_tier)
            current["tier_reason"] = safe_text(result["tier_reason"] + (" " + guard_reason if guard_tier > result["tier"] else ""))
            current["state"] = "summary" if result["ready"] else "asking"
            if not result["ready"]:
                current["question_round"] = current.get("question_round", 0) + 1
            store.save(current)
            payload = {"chat_id": current["user_id"], "text": summary(current) if result["ready"] else "\n".join(result["questions"])}
            if result["ready"]:
                payload["reply_markup"] = {"inline_keyboard": buttons(current)}
            elif current.get("ui_version"):
                payload["text"] = "Уточнение по заявке " + current["id"][:8] + ":\n" + payload["text"] + "\nОтветьте voice, текстом или screenshot."
                try:
                    from .sergey_ui import keyboard as ui_keyboard
                except ImportError:
                    from sergey_ui import keyboard as ui_keyboard
                payload["reply_markup"] = {"inline_keyboard": ui_keyboard(current, [("Отменить", "cancel")])}
            if len(payload["text"]) > 4096:
                raise ValueError("summary_too_long")
            if store.meta('navigation_enabled')=='1':
                try:from .sergey_navigation import emit
                except ImportError:from sergey_navigation import emit
                emit(store,current['user_id'],f"analysis:{row['id']}:ready",payload['text'],payload.get('reply_markup',{}).get('inline_keyboard'),async_draft=current)
            else:store.enqueue(f"analysis:{row['id']}:ready", "telegram", payload)
            store.db.execute("UPDATE analysis_jobs SET status='done',updated=? WHERE id=?", (time.time(), row["id"]))
            store.event("analysis_applied", row["id"])
    except Exception as error:
        code = str(error) if re.fullmatch(r"[a-z_]{1,60}", str(error)) else "analysis_failed"
        with store.transaction():
            store.db.execute("UPDATE analysis_jobs SET status='failed',error=?,updated=? WHERE id=?", (code, time.time(), row["id"]))
            current = store.current(draft["user_id"])
            if current and current["id"] == draft["id"] and current["revision"] == draft["revision"] and current["state"] == "analyzing":
                prepared = getattr(engine, "prepared", None)
                if prepared and prepared["id"] == current["id"] and prepared["revision"] == current["revision"]:
                    current["sources"] = prepared["sources"]
                current["state"] = "analysis_failed"; store.save(current)
                store.enqueue(f"analysis:{row['id']}:failed:{row['attempts'] + 1}", "telegram", {
                    "chat_id": current["user_id"], "text": f"Анализ не завершён ({code}). История сохранена, задача не создана. "
                    "При неразборчивом вложении пришлите другое или уточнение текстом. /retry — повтор, /cancel — отмена."})
            store.event("analysis_failed", row["id"] + ":" + code)
    return True


class ApiError(RuntimeError):
    pass


def linear_failure(data, status=None):
    """Classify without persisting server text, submitted fields, URLs or credentials."""
    messages=[]
    for entry in data.get('errors') or []:
        if not isinstance(entry,dict):continue
        ext=entry.get('extensions')
        if not isinstance(ext,dict):ext={}
        messages.extend(str(v) for v in (entry.get('message'),ext.get('code'),ext.get('type'),
                                        ext.get('userPresentableMessage'),ext.get('userPresentableError')))
    messages.extend(str(data.get(k,'')) for k in ('message','error','description'))
    text=re.sub(r'[_-]+',' ',' '.join(messages).lower())
    if status==429 or re.search(r'rate ?limit|too many requests|request quota|complexity limit',text):
        return 'rate_limit'
    if re.search(r'\bissues? *(?:count |creation )?(?:limit|quota)|(?:limit|quota) (?:of |for )?(?:\d+ )?issues?\b'
                 r'|(?:maximum (?:number of )?|too many )issues|(?:free plan|workspace|plan limit).{0,80}\d+ issues'
                 r'|(?:create|more) issues.{0,80}upgrade|upgrade.{0,80}(?:create|more) issues',text):
        return 'issue_limit'
    if status in (401,403) or re.search('forbidden|permission denied|unauthorized|authentication required',text):
        return 'permission'
    return 'rejected' if (status and 400<=status<500) or data.get('errors') else 'unknown'


def request_json(url: str, payload: dict, headers: dict | None = None, timeout: int = 40) -> dict:
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:data=json.loads(exc.read(16384))
        except Exception:data={}
        if not isinstance(data,dict):data={}
        error=ApiError('API request rejected')
        if url=='https://api.linear.app/graphql':
            error.linear_reason=linear_failure(data,exc.code)
        error.api_description=safe_text(str(data.get('description','')))
        error.api_code=data.get('error_code',exc.code)
        raise error from None
    except Exception:
        # URL may contain a bot token. Never propagate exception text or chains.
        raise ApiError("API transport failure; result may be uncertain") from None


class Telegram:
    def __init__(self, token: str):
        self.token = token

    def call(self, method: str, payload: dict) -> dict | list | bool:
        data = request_json(f"https://api.telegram.org/bot{self.token}/{method}", payload)
        if not data.get("ok"):
            error=ApiError('Telegram API rejected request');error.api_description=safe_text(str(data.get('description','')));error.api_code=data.get('error_code');raise error
        return data["result"]

    def preflight(self):
        identity = self.call("getMe", {})
        if self.call("getWebhookInfo", {}).get("url"):
            raise ApiError("Webhook configured; polling disabled, no automatic deletion")
        return identity["id"]


class Linear:
    def __init__(self, token: str, labels: dict):
        self.token, self.labels = token, labels

    def call(self, query: str, variables: dict) -> dict:
        data = request_json("https://api.linear.app/graphql", {"query": query, "variables": variables},
                            {"Authorization": self.token})
        if data.get("errors") or "data" not in data:
            error=ApiError("Linear API rejected request; inspect securely, no blind retry")
            error.linear_reason=linear_failure(data)
            raise error
        return data["data"]

    def preflight(self):
        # Fail before the first write if client-generated issue IDs are unsupported.
        data = self.call('{ __type(name:"IssueCreateInput") { inputFields { name } } }', {})
        if "id" not in {f["name"] for f in data["__type"]["inputFields"]}:
            raise ApiError("Linear IssueCreateInput.id unavailable; dedup contract unsupported")
        query = ('query($team:String!,$project:String!,$parent:String!){'
                 'viewer{id} team(id:$team){id} project(id:$project){id} '
                 'issue(id:$parent){id team{id} project{id}}}')
        scope = self.call(query, {"team": TEAM_ID, "project": PROJECT_ID, "parent": PARENT_ID})
        if (scope.get("viewer", {}).get("id") != OWNER_LINEAR_ID
                or (scope.get("team") or {}).get("id") != TEAM_ID
                or (scope.get("project") or {}).get("id") != PROJECT_ID
                or (scope.get("issue") or {}).get("id") != PARENT_ID
                or (scope["issue"].get("team") or {}).get("id") != TEAM_ID
                or (scope["issue"].get("project") or {}).get("id") != PROJECT_ID):
            raise ApiError("Linear identity/team/project mismatch; no writes allowed")

    def create(self, payload: dict) -> dict:
        if uuid.UUID(payload["id"]).version != 4:
            raise ApiError("Linear create requires a persisted UUID v4; request not sent")
        labels = [self.labels["origin"], self.labels[payload["tier"]]]
        if payload.get("kind") == "bug":
            labels.append(BUG_LABEL_ID)
        result = self.call("mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{id identifier url}}}",
                           {"input": {"id": payload["id"], "title": payload["title"],
                                      "description": payload["description"], "teamId": TEAM_ID,
                                      "projectId": PROJECT_ID, "parentId": PARENT_ID,
                                      "labelIds": labels}})["issueCreate"]
        if not result.get("success") or not result.get("issue"):
            raise ApiError("Linear create unconfirmed")
        return result["issue"]

    def find(self, issue_id: str) -> dict | None:
        # A missing issue(id:) can be a GraphQL error. A complete empty
        # collection distinguishes absence from permission/transport failures.
        data=self.call("query($id:ID!){issues(filter:{id:{eq:$id}},includeArchived:true,first:2)"
                       "{nodes{id identifier url description} pageInfo{hasNextPage}}}",{"id":issue_id})['issues']
        if data['pageInfo']['hasNextPage'] or len(data['nodes'])>1:
            raise ApiError('Incomplete Linear lookup')
        return next(iter(data['nodes']),None)

    def possible_issue_limit(self):
        # Advisory only. Do not block a create based on plan or count alone.
        data=self.call('{organization{subscription{__typename} trialEndsAt} '
                       'issues(first:250,includeArchived:false){nodes{id} pageInfo{hasNextPage}}}',{})
        org=data['organization']
        return (org['subscription'] is None and not org['trialEndsAt']
                and len(data['issues']['nodes'])>=250)


def notify_owner_created(store: Store, draft: dict, payload: dict, result: dict):
    """Enqueue with the Linear receipt, including a receipt recovered after a timeout."""
    author = draft["user_id"]
    if (author == policy.OWNER_AS_REQUESTER or draft.get("role") != "sergey"
            or not draft.get("mini") or not draft.get("confirmation_update")
            or draft.get("test_only") or payload.get("test_only")
            or policy.role(store, author) != "sergey"):
        return
    owner = int(store.meta("owner_preview_owner", "0"))
    if policy.role(store, owner) != "owner" or owner == author:
        return
    number = result["identifier"]
    event = "Сергей зарегистрировал баг" if payload.get("kind") == "bug" else "Сергей создал задачу"
    title = " ".join(safe_text(payload["title"]).split())
    if len(title) > 200:
        title = title[:199].rstrip() + "…"
    notice = dict(chat_id=owner, text=f"{event}\n{number} · {draft['tier']}\n\n{title}",
                  disable_web_page_preview=True)
    if re.fullmatch(r"ALE-[0-9]+", number):
        notice["reply_markup"] = {"inline_keyboard": [[
            {"text": "Открыть в Linear", "url": "https://linear.app/drthalas/issue/" + number}
        ]]}
    store.enqueue("owner-created:" + result["id"], "telegram", notice)


def complete_linear(store: Store, item: dict, result: dict):
    payload = json.loads(item["payload"])
    if result.get("id") != payload["id"] or not str(result.get("url", "")).startswith("https://linear.app/"):
        raise ApiError("Linear returned unexpected identity")
    row = store.db.execute("SELECT body FROM drafts WHERE id=?", (payload["draft_id"],)).fetchone()
    draft = json.loads(row[0])
    draft.update(state="created", issue_id=result["id"], issue_url=result["url"])
    store.save(draft)
    if store.meta('owner_preview_only')=='1':
        try:from .sergey_preview import enqueue_created
        except ImportError:from sergey_preview import enqueue_created
        enqueue_created(store,draft,payload,result)
    if payload.get('mini'):
        notify_owner_created(store, draft, payload, result)
        store.event("linear_created", draft["id"])
        return
    text=f"Задача создана: {result['url']}\n{draft['tier']}. "+('Owner preview-пилот: T1/T2 — очередь до Railway; T3/T4 — решение Owner. Релизные стадии выключены.' if draft.get('owner_preview_mode') else 'Исполнение ожидает разрешения. Откройте «Мои задачи».')
    if store.meta('navigation_enabled')=='1':
        try:from .sergey_navigation import emit
        except ImportError:from sergey_navigation import emit
        emit(store,draft['user_id'],f"created:{draft['id']}",text,async_draft=draft)
    else:store.enqueue(f"created:{draft['id']}",'telegram',{'chat_id':draft['user_id'],'text':text})
    store.event("linear_created", draft["id"])


def dispatch_one(store: Store, telegram: Telegram, linear: Linear | None) -> bool:
    # Pause also blocks confirmed-but-not-yet-dispatched Linear writes.
    if store.meta('navigation_enabled')=='1':
        with store.transaction():
            excluded="AND kind NOT IN ('linear','linear_revision')" if store.meta('paused')=='1' or linear is None else ''
            row=store.db.execute("SELECT * FROM outbox WHERE status='pending' AND kind!='telegram_markup' "+excluded+" ORDER BY rowid LIMIT 1").fetchone()
            if not row and time.time()-float(store.meta('nav_cleanup_at','0'))>=2:
                row=store.db.execute("SELECT * FROM outbox WHERE status='pending' AND kind='telegram_markup' ORDER BY rowid LIMIT 1").fetchone()
                if row:store.set_meta('nav_cleanup_at',str(time.time()))
            item=dict(row) if row else None
            if item:store.db.execute("UPDATE outbox SET status='sending',updated=? WHERE key=?",(time.time(),item['key']))
    elif store.meta("paused") == "1" or linear is None:
        with store.transaction():
            row = store.db.execute("SELECT * FROM outbox WHERE status='pending' AND kind NOT IN ('linear','linear_revision') ORDER BY rowid LIMIT 1").fetchone()
            item = dict(row) if row else None
            if item:
                store.db.execute("UPDATE outbox SET status='sending',updated=? WHERE key=?", (time.time(), item["key"]))
    else:
        item = store.claim()
    if not item:
        return False
    payload = json.loads(item["payload"])
    try:
        if item["kind"] == "linear":
            result = linear.create(payload)
        elif item['kind']=='linear_revision':
            if payload.get('mini'):
                try:from .sergey_recheck import dispatch
                except ImportError:from sergey_recheck import dispatch
                dispatch(store,linear,item,payload)
                return True
            data=linear.call('mutation($id:String!,$t:String!,$d:String!){issueUpdate(id:$id,input:{title:$t,description:$d}){success}}',{'id':payload['id'],'t':payload['title'],'d':payload['description']})
            if not data['issueUpdate']['success']:raise ApiError('Linear revision unconfirmed')
            actual=linear.find(payload['id'])
            if not actual or not equivalent_linear_description(actual['description'],payload['description']):raise ApiError('Linear revision mismatch')
            result={'updated':True}
        elif item['kind']=='ui_screen':
            try:from .sergey_navigation import dispatch_screen
            except ImportError:from sergey_navigation import dispatch_screen
            result=dispatch_screen(store,telegram,item,payload)
        elif item['kind']=='telegram_markup':
            try:result=telegram.call('editMessageReplyMarkup',payload)
            except ApiError as error:
                if not any(x in getattr(error,'api_description','').lower() for x in ['message is not modified','message to edit not found']):raise
                result={'removed':True}
        elif item["kind"] == "ui_read":
            try:
                from .sergey_ui import task_read
            except ImportError:
                from sergey_ui import task_read
            result = task_read(store, payload, linear, item["key"])
        else:
            method = "answerCallbackQuery" if item["kind"] == "telegram_ack" else "sendMessage"
            result = telegram.call(method, payload)
        with store.transaction():
            if item["kind"] == "linear":
                complete_linear(store, item, result)
                store.set_meta('linear_error:'+payload['draft_id'],'')
            elif item['kind']=='linear_revision':
                try:from .sergey_preview import complete_revision
                except ImportError:from sergey_preview import complete_revision
                complete_revision(store,payload)
            stored = {"message_id": result.get("message_id")} if item["kind"] == "telegram" else result
            store.db.execute("UPDATE outbox SET status='sent',result=?,updated=? WHERE key=?",
                             (json.dumps(stored), time.time(), item["key"]))
            store.event("outbound_sent", item["key"])
    except Exception as error:
        with store.transaction():
            store.db.execute("UPDATE outbox SET status='uncertain',updated=? WHERE key=?", (time.time(), item["key"]))
            if item['kind']=='linear':
                reason=getattr(error,'linear_reason','unknown')
                if reason not in ('issue_limit','permission','rate_limit','rejected'):reason='unknown'
                store.set_meta('linear_error:'+payload['draft_id'],reason)
                store.event('linear_create_'+reason,item['key'])
                if reason=='issue_limit' and payload.get('mini') and store.meta('owner_preview_owner'):
                    store.enqueue('linear-limit:'+payload['draft_id'],'telegram',dict(
                        chat_id=int(store.meta('owner_preview_owner')),
                        text='В Linear достигнут лимит задач. Заявка сохранена в «Моих задачах». Проверьте лимит рабочего пространства.'))
            store.event("outbound_uncertain", item["key"])
        # A Telegram timeout cannot safely be retried: sendMessage has no idempotency key.
    return True


def equivalent_linear_description(actual: str, expected: str) -> bool:
    # Linear canonicalizes unordered list markers and the final newline.
    # Keep every content character and indentation; semantic edits stay blocked.
    def canonical(text: str) -> str:
        return re.sub(r"(?m)^([ \t]*)[-*+] ", r"\1- ", text).strip("\n")
    return canonical(actual) == canonical(expected)


def reconcile_linear(store: Store, linear: Linear) -> int:
    """Read-only lookup after uncertain create. Never repeat issueCreate."""
    count = 0
    for row in store.db.execute("SELECT * FROM outbox WHERE status='uncertain' AND kind IN ('linear','linear_revision')").fetchall():
        payload = json.loads(row["payload"])
        try:
            if row['kind']=='linear_revision' and payload.get('mini'):
                if store.meta('paused')!='1':
                    try:from .sergey_recheck import dispatch
                    except ImportError:from sergey_recheck import dispatch
                    count+=int(dispatch(store,linear,row,payload))
                continue
            result = linear.find(payload["id"])
            if not result and row['kind']=='linear' and payload.get('mini') and isinstance(linear,Linear):
                key='linear_error:'+payload['draft_id']
                if time.time()-row['updated']>45 and store.meta(key) in ('','unknown','possible_issue_limit'):
                    checked='linear_quota_checked:'+payload['draft_id']
                    if time.time()-float(store.meta(checked,'0'))>600:
                        store.set_meta(checked,str(time.time()))
                        advisory=linear.possible_issue_limit()
                        with store.transaction():
                            if store.db.execute("SELECT 1 FROM outbox WHERE key=? AND status='uncertain' AND updated=?",
                                                (row['key'],row['updated'])).fetchone():
                                store.set_meta(key,'possible_issue_limit' if advisory else 'unknown')
            if not result or not equivalent_linear_description(result.get("description", ""), payload["description"]):
                continue
            with store.transaction():
                if not store.db.execute("SELECT 1 FROM outbox WHERE key=? AND status='uncertain' AND updated=?",
                                        (row['key'],row['updated'])).fetchone():continue
                if row['kind']=='linear_revision':
                    try:from .sergey_preview import complete_revision
                    except ImportError:from sergey_preview import complete_revision
                    complete_revision(store,payload)
                else:
                    if not result.get('identifier'):continue
                    complete_linear(store, dict(row), result)
                    receipt={k:result[k] for k in ('id','identifier','url')}
                    store.db.execute("UPDATE outbox SET result=? WHERE key=?", (json.dumps(receipt),row['key']))
                    store.set_meta('linear_error:'+payload['draft_id'],'')
                store.db.execute("UPDATE outbox SET status='sent',updated=? WHERE key=?", (time.time(), row["key"]))
            count += 1
        except ApiError:
            continue
    return count


@contextmanager
def service_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as handle:
        os.chmod(path, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ApiError("Intake service already running for this state") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def config(environ: dict, *, require_linear: bool = True) -> dict:
    prefix = "SERGEY_INTAKE_"
    names = ["BOT_TOKEN", "SERGEY_USER_ID", "OWNER_USER_ID"]
    if require_linear:
        names.append("LINEAR_API_KEY")
    missing = [prefix + n for n in names if not environ.get(prefix + n)]
    if missing:
        raise ApiError("Missing protected configuration: " + ", ".join(missing))
    try:
        result = {n: environ[prefix + n] for n in names}
        result["LINEAR_API_KEY"] = environ.get(prefix + "LINEAR_API_KEY", "")
        result["LABEL_IDS"] = json.loads(environ[prefix + "LABEL_IDS"]) if environ.get(prefix + "LABEL_IDS") else LABEL_IDS
        for key in ["origin", "T1", "T2", "T3", "T4"]:
            uuid.UUID(result["LABEL_IDS"][key])
        result["SERGEY_USER_ID"] = int(result["SERGEY_USER_ID"])
        result["OWNER_USER_ID"] = int(result["OWNER_USER_ID"])
        if min(result["SERGEY_USER_ID"], result["OWNER_USER_ID"]) <= 0 or result["SERGEY_USER_ID"] == result["OWNER_USER_ID"]:
            raise ValueError
        return result
    except (ValueError, KeyError, TypeError):
        raise ApiError("Invalid protected configuration; values withheld") from None


def protected_config(path: Path | None, *, require_linear: bool = True) -> dict:
    values = {}
    if path:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ApiError("Credentials file must be a regular owner-only file (0600)")
        try:
            values = json.loads(path.read_text())
            if not isinstance(values, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ApiError("Invalid credentials file; contents withheld") from None
    values.update({k: v for k, v in os.environ.items() if k.startswith("SERGEY_INTAKE_")})
    return config(values, require_linear=require_linear)


def install_linear_key(path: Path, token: str):
    """Validate read-only, then atomically replace one private credential field."""
    if not re.fullmatch(r"lin_api_[A-Za-z0-9_-]{20,}", token):
        raise ApiError("Invalid Linear personal key format; value withheld")
    cfg = protected_config(path, require_linear=False)
    Linear(token, cfg["LABEL_IDS"]).preflight()
    values = json.loads(path.read_text())
    values["SERGEY_INTAKE_LINEAR_API_KEY"] = token
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".credentials-", delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            json.dump(values, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def serve_linear_key(path: Path, *, installer=None):
    """One-shot loopback-only secret input. No request logging or external assets."""
    csrf = secrets.token_urlsafe(32)
    done = False

    class PrivateServer(HTTPServer):
        def handle_error(self, request, client_address):
            print("Local key input connection interrupted; diagnostic contents suppressed", flush=True)

    class KeyInput(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def page(self, status: int, body: str):
            content = ("<!doctype html><html lang='ru'><meta charset='utf-8'>"
                       "<meta name='viewport' content='width=device-width'>"
                       "<title>ALE-528 · локальный ввод ключа</title>"
                       "<style>body{font:18px system-ui;max-width:650px;margin:60px auto;padding:24px}"
                       "input,button{font:inherit;padding:12px;margin:8px 0;width:100%;box-sizing:border-box}"
                       "small{color:#555}</style><h1>ALE-528 · ключ Linear</h1>" + body + "</html>").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if self.path != "/" or self.headers.get("Host") != origin.removeprefix("http://"):
                self.page(404, "<p>Страница недоступна.</p>")
                return
            permissions = "Read + Write для автоархивации" if installer else "Read + Create and update issues"
            self.page(200, "<p>Вставьте новый Personal API key в скрытое поле. Ключ проверяется "
                      "через api.linear.app и сохраняется только в локальный файл 0600.</p>"
                      f"<p>{permissions}, только команда Alex.</p>"
                      f"<form method='post' action='/'><input type='hidden' name='csrf' value='{csrf}'>"
                      "<label>Ключ Linear<input name='key' type='password' autocomplete='off' "
                      "spellcheck='false' maxlength='200' required autofocus></label>"
                      "<button type='submit'>Проверить и сохранить локально</button></form>"
                      "<small>Не вводите ключ в чат. Нет сторонних скриптов, аналитики или журналирования запросов.</small>")

        def do_POST(self):
            nonlocal done
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if (self.path != "/" or self.headers.get("Origin") != origin
                        or self.headers.get("Host") != origin.removeprefix("http://")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                        or not 0 < size <= 1024):
                    self.page(403, "<p>Запрос отклонён. Откройте локальную форму заново.</p>")
                    return
                fields = urllib.parse.parse_qs(self.rfile.read(size).decode())
                if not secrets.compare_digest(fields.get("csrf", [""])[0], csrf):
                    self.page(403, "<p>Запрос отклонён.</p>")
                    return
                (installer or install_linear_key)(path, fields.get("key", [""])[0].strip())
            except Exception:
                self.page(400, "<p>Ключ не сохранён: проверьте формат, права, аккаунт и доступ к проекту. "
                          "Значение и подробности не журналируются. Вернитесь назад для повторного ввода.</p>")
                return
            done = True
            print("Linear key validated and saved privately; local input finished", flush=True)
            self.page(200, "<h2>Ключ сохранён</h2><p>Аккаунт Owner, команда Alex, проект и схема проверены. "
                      "Поле ввода очищено. Сообщите в чате «готово», не отправляя сам ключ.</p>")

    with PrivateServer(("127.0.0.1", 0), KeyInput) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        server.timeout = 1
        deadline = time.monotonic() + 900
        print("Local private key input: " + origin, flush=True)
        while not done and time.monotonic() < deadline:
            server.handle_request()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "check-config", "set-linear-key", "serve-linear-key", "status", "run", "reconcile"])
    parser.add_argument("--state", type=Path, required=True, help="Dedicated private intake SQLite; never product DB")
    parser.add_argument("--credentials-file", type=Path, help="Private 0600 JSON, outside Git; environment overrides")
    parser.add_argument("--intake-only", action="store_true", help="Explicit Telegram-only mode; confirmed Linear writes remain pending")
    parser.add_argument("--analyst", choices=["legacy", "codex"], default="legacy")
    parser.add_argument("--analyst-model", help="Explicit agreed CLI model override; leaves UI/global config unchanged")
    args = parser.parse_args()
    if args.intake_only and args.action == "reconcile":
        parser.error("reconcile requires the Linear connection")
    os.umask(0o077)
    try:
        if args.action == "serve-linear-key":
            if not args.credentials_file:
                raise ApiError("--credentials-file required")
            protected_config(args.credentials_file, require_linear=False)
            serve_linear_key(args.credentials_file)
            return 0
        if args.action == "set-linear-key":
            if not args.credentials_file or not sys.stdin.isatty():
                raise ApiError("Use a local interactive terminal and --credentials-file; key input must not be echoed")
            token = getpass.getpass("Linear API key (hidden input; paste then Return): ").strip()
            install_linear_key(args.credentials_file, token)
            print("Linear identity/team/project and schema verified; key saved privately (0600).")
            return 0
        if args.action == "check-config":
            protected_config(args.credentials_file, require_linear=not args.intake_only)
            print("Configuration present; identity and API validation require run")
            return 0
        if args.action == "status":
            store = Store(args.state, read_only=True)
            print(json.dumps(store.status(), ensure_ascii=False))
            return 0
        with service_lock(args.state.with_suffix(".lock")):
            store = Store(args.state)
            if args.action == "init":
                with store.transaction():
                    if store.meta("initialized") != "1":
                        store.set_meta("initialized", "1")
                        store.set_meta("paused", "1")
                        store.event("initialized", "paused_until_owner_resume")
                print("Dedicated intake state initialized; Owner pause enabled")
                return 0
            if store.meta("initialized") != "1":
                raise ApiError("Initialize dedicated state with init before connecting the bot")
            cfg = protected_config(args.credentials_file, require_linear=not args.intake_only)
            bot = Telegram(cfg["BOT_TOKEN"])
            linear = None if args.intake_only else Linear(cfg["LINEAR_API_KEY"], cfg["LABEL_IDS"])
            if linear:
                linear.preflight()
            store.set_meta("linear_connection", "connected" if linear else "not_connected")
            store.recover()
            if args.action == "reconcile":
                print(json.dumps({"reconciled": reconcile_linear(store, linear)}))
                return 0
            bot_id = str(bot.preflight())
            binding = json.dumps([bot_id, cfg["SERGEY_USER_ID"], cfg["OWNER_USER_ID"]])
            if store.meta("identity") and store.meta("identity") != binding:
                raise ApiError("Bot/allowlist identity changed; use separate state after explicit review")
            store.set_meta("identity", binding)
            engine = None
            stop_analysis = threading.Event()
            worker = None
            if args.analyst == "codex":
                from sergey_analyst import CodexAnalyst
                engine = CodexAnalyst(Path(__file__).resolve().parents[1], args.state.parent / "multimodal", bot,
                                      model=args.analyst_model, redactor=safe_text)
                store.set_meta("analyst_runtime", json.dumps(engine.runtime(), ensure_ascii=False))
                store.recover_analysis()
                from sergey_ui import recover_material, material_one
                recover_material(store)

                def analysis_loop():
                    worker_store = Store(args.state)
                    try:
                        while not stop_analysis.is_set():
                            if not material_one(worker_store, engine) and not analysis_one(worker_store, engine):
                                stop_analysis.wait(0.5)
                    finally:
                        worker_store.db.close()

                def stop_service(signum, frame):
                    stop_analysis.set()
                    engine.cancel()
                    raise KeyboardInterrupt

                signal.signal(signal.SIGTERM, stop_service)
                worker = threading.Thread(target=analysis_loop, name="intake-analyst", daemon=True)
                worker.start()
            else:
                store.set_meta("analyst_runtime", "legacy-questionnaire")
            menu_version='ale534-nav-v2' if store.meta('navigation_enabled')=='1' else 'ale534-v1'
            if store.meta("ui_menu_version") != menu_version:
                commands=[
                    {"command": "new", "description": "Создать задачу"},
                    {"command": "mytasks", "description": "Мои задачи"},
                    {"command": "help", "description": "Помощь"}]
                if store.meta('navigation_enabled')=='1':commands=[{'command':'menu','description':'Меню'},{'command':'help','description':'Помощь'}]
                bot.call("setMyCommands", {"commands": commands})
                bot.call("setChatMenuButton", {"menu_button": {"type": "commands"}})
                store.set_meta("ui_menu_version", menu_version)
            store.set_meta("delivery_state_path", str(args.state.parent.parent / "sergey-delivery" / "delivery.sqlite3"))
            intake = Intake(store, cfg["SERGEY_USER_ID"], cfg["OWNER_USER_ID"], contextual=engine is not None, menu_ui=engine is not None)
            print("Intake running; delivery executor and physical updater gate disconnected", flush=True)
            try:
                while True:
                    try:
                        updates = bot.call("getUpdates", {"offset": int(store.meta("offset", "0")),
                                           "timeout": 2 if engine else 25, "allowed_updates": ["message", "callback_query"]})
                        for update in updates:
                            intake.process(update)
                        if linear and store.meta('owner_preview_only')=='1' and time.time()-float(store.meta('preview_linear_reconcile_at','0'))>10:
                            reconcile_linear(store,linear);store.set_meta('preview_linear_reconcile_at',str(time.time()))
                        for _ in range(100):
                            if not dispatch_one(store, bot, linear):
                                break
                        store.set_meta("heartbeat", str(time.time()))
                    except ApiError:
                        store.event("poll_failed", "safe_retry_read_only")
                        time.sleep(5)
            finally:
                stop_analysis.set()
                if engine:
                    engine.cancel()
                if worker:
                    worker.join(timeout=3)
    except (ApiError, ValueError) as exc:
        print(str(exc))
        return 2
    except (OSError, sqlite3.Error):
        print("Local state/configuration failure; inspect paths and permissions securely")
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
