import sys,sqlite3,urllib.parse
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from tests.test_ale546_workspace import create_fixture
from tests.test_ale475_person_import import xlsx,row
from backend.app.config import get_base_settings
from backend.app.main import app
from backend.app.services import workspace
import uvicorn
cfg=get_base_settings()
r=cfg.rewards_data_dir
db=create_fixture(r,'Альфа','navy',count=2)
for n in ['SourceMark','default','GuideImages']:(r/n).mkdir(exist_ok=True)
(r/'default/nofoto.jpg').write_bytes((r/'Source/portrait-1.jpg').read_bytes())
with sqlite3.connect(db) as con:
 con.execute("ALTER TABLE person ADD COLUMN biography TEXT")
 con.execute("INSERT INTO guide(id,name) VALUES (10,'Красноармеец')")
 con.execute("INSERT INTO guide_lev_3 VALUES (4,1,'Тестовый орден')")
 for ident in (1,2):
  directory=r/'Source'/str(ident)
  (directory/str(ident)).mkdir(parents=True)
  (r/'Source'/f'portrait-{ident}.jpg').rename(directory/'portrait.jpg')
  (r/'Source'/f'medal-{ident}.jpg').rename(directory/str(ident)/'medal.jpg')
  con.execute('UPDATE person SET main_foto=? WHERE id=?',(f'Source/{ident}/portrait.jpg',ident))
  con.execute('UPDATE rewards SET front_foto=? WHERE id=?',(f'Source/{ident}/{ident}/medal.jpg',ident))
(root:=r.parent).joinpath('persons.xlsx').write_bytes(xlsx([row(777,surname='Пробный')]))
assert cfg.rewards_db_path.resolve()==db.resolve() and db.resolve().is_relative_to(root.resolve())
assert not cfg.update_check_enabled and cfg.app_install_dir.resolve().is_relative_to(root.resolve())
workspace.current=workspace.Workspace(cfg)
async def local(scope,receive,send):
 if scope['type']=='http':
  path=scope['path'].lower()
  if path.startswith(('/updates/apply','/runtime/','/legacy/about/workspace')) or path.rstrip('/').endswith('/open-folder'):
   from starlette.responses import Response
   return await Response(status_code=403)(scope,receive,send)
 async def safe_send(message):
  if message['type']=='http.response.start':
   location=dict(message['headers']).get(b'location',b'').decode('latin1')
   url=urllib.parse.urlsplit(location)
   if (url.scheme and url.scheme!='http') or (url.netloc and url.netloc!='127.0.0.1:'+str(cfg.app_port)) or chr(92) in location or location.startswith('//'):
    raise RuntimeError('preview_isolation_failed')
  await send(message)
 await app(scope,receive,safe_send)
uvicorn.run(local,host='127.0.0.1',port=cfg.app_port,log_level='error',access_log=False)
