"""Entrypoint run only inside the disposable Linux QA container."""
import json
import sqlite3
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

sys.path.insert(0,'/tmp')
origin='http://127.0.0.1:8080'
for _ in range(100):
    try:
        with urllib.request.urlopen(origin+'/health',timeout=2) as r:
            health=json.load(r)
        break
    except OSError:
        time.sleep(.15)
else:
    raise RuntimeError('preview unavailable')
assert health['status']=='ok' and health['data_dir']=='/tmp/profile'
from qa_browser import check

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path='/usr/bin/chromium',headless=True)
    page=browser.new_page()
    seen=[]
    errors=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.on('console',lambda msg:errors.append('console') if msg.type=='error'
            and not msg.text.startswith('Failed to load resource:') else None)
    page.on('response',lambda r:seen.append(r.status) if r.url.startswith(origin+'/') else None)
    check(page,origin)
    assert 200 in seen and not errors and all(code<500 for code in seen)
    browser.close()
with sqlite3.connect('file:/tmp/profile/database/MyDatabase.sqlite?mode=ro',uri=True) as db:
    assert db.execute('pragma quick_check').fetchall()==[('ok',)]
print('BROWSER OK')
