#!/usr/bin/env python3
"""Keep the Mac mini HTTP service and its HTTPS preview tunnel together."""
from contextlib import closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import urllib.error

if __package__:
    from .sergey_intake import service_lock, Store, Telegram, protected_config, safe_text, Linear
    from .sergey_analyst import CodexAnalyst
    from .sergey_mini_flow import process_jobs
    from .sergey_miniapp import ASSETS, build_id, make_server, published_version
    from .sergey_linear_archive import ArchiveClient, monitor
else:
    from sergey_intake import service_lock, Store, Telegram, protected_config, safe_text, Linear
    from sergey_analyst import CodexAnalyst
    from sergey_mini_flow import process_jobs
    from sergey_miniapp import ASSETS, build_id, make_server, published_version
    from sergey_linear_archive import ArchiveClient, monitor
PRIVATE = Path(__file__).resolve().parents[1] / 'data/sergey-intake'


def verify_bot(bot, config):
    if bot.call('getMe', {})['username'] != 'dev_rewards_bot':
        raise RuntimeError('Unexpected bot identity')

PORT = 18747
CLOUDFLARED = '/opt/homebrew/bin/cloudflared'


def public_content(url, path):
    try:
        with urllib.request.urlopen(url + path, timeout=8) as response:
            return response.read()
    except urllib.error.URLError as error:
        if not isinstance(error.reason, socket.gaierror):
            raise
    # Local DNS can filter the preview suffix. Keep system DNS intact and retain TLS hostname validation.
    hostname = url.removeprefix('https://')
    addresses = []
    for name in (hostname, 'trycloudflare.com'):
        records = subprocess.run(
            ['/usr/bin/dig', '@1.1.1.1', '+short', '+time=2', '+tries=1', name, 'A'],
            capture_output=True, text=True, timeout=5, check=True,
        )
        addresses.extend(records.stdout.splitlines())
    for value in addresses:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        if address.version != 4 or not address.is_global:
            continue
        probe = subprocess.run(
            ['/usr/bin/curl', '--fail', '--silent', '--show-error', '--max-time', '10',
             '--resolve', f'{hostname}:443:{address}', url + path],
            capture_output=True, timeout=12,
        )
        if probe.returncode == 0:
            return probe.stdout
    raise RuntimeError('HTTPS health unavailable through public DNS')


def health(url):
    return json.loads(public_content(url, '/health'))


def publish(url, config, bot, stopped):
    # Prove HTTPS reaches this service before changing the bot's launch controls.
    print(f'HTTPS address allocated {url}', flush=True)
    failure = 'not_ready'
    for attempt in range(48):
        if stopped.is_set():
            return
        try:
            if health(url).get('build') == build_id():
                for path in ('/index.html', '/app.js', '/style.css'):
                    if public_content(url, path) != (ASSETS / path[1:]).read_bytes():
                        raise RuntimeError('HTTPS interface assets do not match the build')
                break
        except Exception as error:
            failure = type(error).__name__ + ':' + str(getattr(error, 'code', 'transport'))
            if attempt == 47:
                raise RuntimeError('HTTPS tunnel readiness failed ' + failure) from None
            stopped.wait(3)
    else:
        raise RuntimeError('HTTPS tunnel serves an unexpected build')
    print('HTTPS health verified.', flush=True)
    owner = config["owner_id"]
    setting = {'type': 'web_app', 'text': 'Меню', 'web_app': {'url': url}}
    for attempt in range(10):
        if stopped.is_set():return
        try:
            current=bot.call('getChatMenuButton', {'chat_id':owner})
            if current.get('web_app',{}).get('url','').rstrip('/')==url.rstrip('/'):break
            bot.call('setChatMenuButton', {'chat_id':owner,'menu_button':setting})
        except Exception:
            stopped.wait(2)
    else:
        raise RuntimeError('Telegram Mini App menu configuration did not match')
    with closing(Store(PRIVATE / 'intake.sqlite3').db) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute("INSERT OR REPLACE INTO meta VALUES('miniapp_url', ?)", (url,))
            key = 'miniapp:launcher:owner-v1'
            payload = {
                'chat_id': owner, 'text': 'Mini App готово. Откройте «Меню» рядом с полем ввода.',
                # Native chat-menu launch supplies signed initData. Reply-keyboard launches do not.
                'reply_markup': {'remove_keyboard': True},
            }
            db.execute("INSERT OR IGNORE INTO outbox(key,kind,payload,updated) VALUES(?,'telegram',?,?)",
                       (key, json.dumps(payload, ensure_ascii=False), time.time()))

            db.commit()
        except BaseException:
            db.rollback()
            raise
    print(f'Mini App ready {url} · {build_id()}', flush=True)


def sync_sergey_menu(bot,user,stopped):
    # A user must have started the bot before Telegram permits a chat-specific menu.
    store=Store(PRIVATE / 'intake.sqlite3')
    try:
        while not stopped.wait(4):
            url=store.meta('miniapp_url')
            if not url or store.meta('sergey_menu_url')==url:continue
            if store.meta('sergey_admission')!='open' and not store.meta('sergey_menu_url'):continue
            try:
                menu={'type':'web_app','text':'Меню','web_app':{'url':url}}
                if bot.call('getChatMenuButton',{'chat_id':user}).get('web_app',{}).get('url','').rstrip('/')!=url:
                    bot.call('setChatMenuButton',{'chat_id':user,'menu_button':menu})
                store.set_meta('sergey_menu_url',url)
            except Exception:
                stopped.wait(10)
    finally:store.db.close()


def main():
    os.umask(0o077)
    cfg = protected_config(PRIVATE / 'credentials.json')
    config = {'token':cfg['BOT_TOKEN'], 'owner_id':cfg['OWNER_USER_ID']}
    bot = Telegram(config['token'])
    verify_bot(bot, config)
    stopped = threading.Event()
    process = None
    with service_lock(PRIVATE / 'miniapp.lock'):
        server = make_server(('127.0.0.1', PORT), PRIVATE / 'intake.sqlite3', config['token'], config['owner_id'],sergey_id=cfg['SERGEY_USER_ID'])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        analyst = CodexAnalyst(PRIVATE.parents[1], PRIVATE / 'mini-media', bot, redactor=safe_text)
        worker = threading.Thread(target=process_jobs, args=(PRIVATE / 'intake.sqlite3', (config['owner_id'],cfg['SERGEY_USER_ID']), analyst, Linear(cfg['LINEAR_API_KEY'],cfg['LABEL_IDS']), stopped),daemon=True)
        worker.start()
        threading.Thread(target=monitor,args=(PRIVATE/'intake.sqlite3', ArchiveClient(PRIVATE/'linear-archive.json'),
                                               published_version,stopped),daemon=True).start()
        threading.Thread(target=sync_sergey_menu,args=(bot,cfg['SERGEY_USER_ID'],stopped),daemon=True).start()

        def stop(signum, frame):
            stopped.set()
            if process and process.poll() is None:
                process.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            while not stopped.is_set():
                process = subprocess.Popen(
                    [CLOUDFLARED, 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{PORT}',
                     '--protocol', 'http2', '--metrics', '127.0.0.1:18749'],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
                announced = False
                try:
                    for line in process.stdout:
                        match = re.search(r'https://[a-z0-9-]+\.trycloudflare\.com', line)
                        if match and match[0] != 'https://api.trycloudflare.com' and not announced and not stopped.is_set():
                            publish(match[0], config, bot, stopped)
                            announced = True
                        if stopped.is_set():
                            break
                except Exception as error:
                    # Only our own runtime diagnostics and numeric API codes enter the log.
                    detail = str(error) if isinstance(error, RuntimeError) else (
                        type(error).__name__ + ':' + str(getattr(error, 'api_code', 'local'))
                    )
                    print('Mini App tunnel setup failed. ' + detail, flush=True)
                finally:
                    process.stdout.close()
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                stopped.wait(5)
        finally:
            analyst.cancel()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Mini App runtime stopped. Check local configuration and port availability.', flush=True)
        raise SystemExit(2) from None
