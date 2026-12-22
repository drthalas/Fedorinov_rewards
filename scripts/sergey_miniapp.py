#!/usr/bin/env python3
"""Authenticated Telegram Mini App for the Railway-only pilot."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import subprocess
import time
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen

try:
    from .sergey_intake import Store
    from .sergey_mini_flow import snapshot, mutate, Invalid
    from .sergey_policy import interface_user
except ImportError:
    from sergey_intake import Store
    from sergey_mini_flow import snapshot, mutate, Invalid
    from sergey_policy import interface_user

ASSETS = Path(__file__).resolve().parent / 'sergey_miniapp'
MAX_BODY = 22 * 1024 * 1024
AUTH_AGE = 86400
PUBLIC_RELEASE_MANIFEST = 'https://github.com/drthalas/Fedorinov_rewards/releases/latest/download/latest.json'
class Rejected(Exception):
    def __init__(self, status, message, **details):
        self.status, self.message = status, message
        self.body = {'error': message, **details}


def published_version():
    request = Request(f'{PUBLIC_RELEASE_MANIFEST}?check={time.time_ns()}', headers={
        'Cache-Control': 'no-cache, no-store', 'Pragma': 'no-cache',
        'User-Agent': 'FedorinovRewardsMiniApp/1.0',
    })
    try:
        with urlopen(request, timeout=5) as response:
            manifest = json.loads(response.read(131072))
        version = manifest.get('version') if isinstance(manifest, dict) else None
        if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
            raise ValueError('Invalid public release version')
        return version
    except (OSError, ValueError):
        raise Rejected(503, 'Не удалось проверить текущий релиз. Повторите проверку.', release_unavailable=True) from None


def authorize(init_data, token, owner_id, *, now=None, sergey_id=None):
    now = time.time() if now is None else now
    if not init_data or len(init_data) > 16384:
        raise Rejected(401, 'Откройте приложение через «Меню» в Telegram.')
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=30)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError
        supplied = data.pop('hash')
        check = '\n'.join(f'{key}={value}' for key, value in sorted(data.items()))
        secret = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        age = now - int(data['auth_date'])
        user = json.loads(data['user'])
        if not isinstance(user, dict):
            raise ValueError
        if not -30 <= age <= AUTH_AGE or user.get('is_bot'):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Rejected(401, 'Вход устарел. Закройте приложение и откройте «Меню» снова.') from None
    if type(user.get('id')) is not int or user['id'] not in (owner_id,sergey_id):
        raise Rejected(403, 'Для этого аккаунта доступ закрыт.')
    return user['id']


def build_id():
    return subprocess.check_output(['git', '-C', str(ASSETS.parents[1]), 'rev-parse', 'HEAD'], text=True).strip()


def make_server(address, state_path, token, owner_id, *, qa_key=None, release_reader=None, sergey_id=None, mirror=None):
    if qa_key and (address[0]!='127.0.0.1' or not state_path.name.startswith('temp-')):
        raise ValueError('QA requires a separate temporary database')
    identity = build_id()
    release_reader = release_reader or published_version
    # Health must never advertise a build whose interface files cannot be served.
    assets = {
        filename: ((ASSETS / filename).read_bytes(), mime + '; charset=utf-8')
        for filename, mime in (
            ('index.html', 'text/html'), ('app.js', 'text/javascript'), ('style.css', 'text/css'),
        )
    }

    if mirror is not None:
        if qa_key or sergey_id is not None or not mirror.bound(state_path,owner_id,token):
            raise ValueError('invalid mirror binding')
        mirror.decorate(assets)

    class Handler(BaseHTTPRequestHandler):
        server_version = 'MiniApp'
        sys_version = ''

        def log_message(self, *args):
            pass

        def reply(self, status, data, mime='application/json; charset=utf-8'):
            encoded = json.dumps(data, ensure_ascii=False).encode() if isinstance(data, dict) else data
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(encoded)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Miniapp-Build', identity)
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; script-src 'self' https://telegram.org; "
                             "style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; "
                             "media-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'self' https://*.telegram.org https://telegram.org")
            self.end_headers()
            self.wfile.write(encoded)

        def api(self):
            auth = self.headers.get('Authorization', '')
            qa = qa_key and self.client_address[0] == '127.0.0.1' and hmac.compare_digest(auth, 'QA ' + qa_key)
            user = owner_id if qa else authorize(auth.removeprefix('Telegram '), token, owner_id,sergey_id=sergey_id)
            if self.command == 'GET' and urlsplit(self.path).path == '/api/release':
                return {'release_version': release_reader()}
            store = Store(state_path, read_only=self.command=="GET")
            with closing(store.db):

                if mirror is not None:
                    user=mirror.actor(user,self.headers.get('X-Mirror-Role'),store)
                if self.command == 'POST':
                    try:
                        size = int(self.headers.get('Content-Length', '0'))
                        if not 0 < size <= MAX_BODY:
                            raise ValueError
                        payload = json.loads(self.rfile.read(size))
                        if not isinstance(payload, dict):
                            raise ValueError
                    except (ValueError, TypeError):
                        raise Rejected(400, 'Некорректный запрос.') from None
                    if mirror is not None:
                        return mirror.action(store,user,payload,release_reader)
                    return mutate(store, user, payload, release_reader=release_reader)
                result=snapshot(store,interface_user(store,user))
                return mirror.screen(result) if mirror is not None else result

        def do_GET(self):
            try:
                path = urlsplit(self.path).path
                if path == '/health':
                    self.reply(200, {'ok': True, 'build': identity})
                elif path in {'/api/state', '/api/release'}:
                    self.reply(200, self.api())
                elif path in {'/', '/index.html', '/app.js', '/style.css'}:
                    filename = 'index.html' if path in {'/', '/index.html'} else path[1:]
                    body, mime = assets[filename]
                    self.reply(200, body, mime)
                else:
                    self.reply(404, {'error': 'Страница не найдена.'})
            except (Rejected, Invalid) as error:
                self.reply(error.status, error.body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                print('Mini App GET failed: ' + type(error).__name__, flush=True)
                if urlsplit(self.path).path in {'/', '/index.html'}:
                    self.reply(500, (
                        '<!doctype html><html lang="ru"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>Задачи</title><body><h1>Не удалось открыть приложение</h1>'
                        '<p>Попробуйте открыть его снова через «Меню» в Telegram.</p>'
                        '<p><a href="/">Повторить открытие</a></p></body></html>'
                    ).encode(), 'text/html; charset=utf-8')
                else:
                    self.reply(500, {'error': 'Не удалось открыть экран. Повторите попытку.'})

        def do_POST(self):
            try:
                if urlsplit(self.path).path != '/api/action':
                    self.reply(404, {'error': 'Страница не найдена.'})
                    return
                self.reply(200, self.api())
            except (Rejected, Invalid) as error:
                self.reply(error.status, error.body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                print('Mini App POST failed: ' + type(error).__name__, flush=True)
                self.reply(500, {'error': 'Не удалось сохранить действие. Повторите тот же запрос.'})

    return ThreadingHTTPServer(address, Handler)


