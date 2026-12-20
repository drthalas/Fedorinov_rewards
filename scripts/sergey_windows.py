"""Physical updater driver. Never apply from a webhook or retry an uncertain click."""
import base64
import json
from pathlib import Path
import re
import socket
import subprocess
import time
try:
    from . import sergey_bundle as b, sergey_candidate as candidate, sergey_release as release
    from .sergey_delivery import DeliveryBlocked
except ImportError:
    import sergey_bundle as b, sergey_candidate as candidate, sergey_release as release
    from sergey_delivery import DeliveryBlocked

SSH=['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8','-o','StrictHostKeyChecking=yes']
HOST='fedorinov-win-gate'
HEADER=r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
if($env:COMPUTERNAME -ne 'COPEW-04C68047F'){throw 'wrong_host'}
$root='C:\Users\codex\Desktop\Fedorinov Rewards - Public Current'
$task=Get-ScheduledTask -TaskName 'FedorinovRewards-Public-Current'
$bat=Join-Path $root 'start_windows.bat'
if($task.Actions.Execute -ne 'cmd.exe' -or $task.Actions.WorkingDirectory -ne $root -or $task.Actions.Arguments -ne ('/c call "' + $bat + '"') -or $task.Principal.LogonType -ne 'Interactive'){throw 'wrong_task'}
$exe=Join-Path $root '.venv\Scripts\python.exe'
$edge='C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
if(!(Test-Path $exe) -or (Get-AuthenticodeSignature $edge).Status -ne 'Valid'){throw 'runtime_missing'}
$all=@(Get-CimInstance Win32_Process)
$writers=@($all|Where-Object {$_.Name -match '^(python(w|[0-9.]*)?|sqlite.*|msaccess|dotnet|node)\.exe$'})
$listener=@(Get-NetTCPConnection -State Listen -LocalPort 8080 -ErrorAction SilentlyContinue)
$other=@($writers|Where-Object {$_.CommandLine -notlike '*runtime_bootstrap.py*' -and $_.CommandLine -notlike '*runtime_server.py*'})
$session=@($all|Where-Object {$_.Name -eq 'explorer.exe'}|Select-Object -ExpandProperty SessionId -Unique)
function Busy { Write-Output 'BUSY';exit 0 }
function Require-Runtime {
 if($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1' -or $other.Count -or $session.Count -ne 1){Busy}
 $server=@($writers|Where-Object {$_.ProcessId -eq $listener[0].OwningProcess -and $_.SessionId -eq $session[0] -and $_.CommandLine -like '*runtime_server.py*'})
 if($server.Count -ne 1){Busy}
 $tree=@($server[0].ProcessId)
 $cur=$server[0]
 for($i=0;$i -lt 8;$i++){
  $cur=$all|Where-Object {$_.ProcessId -eq $cur.ParentProcessId}|Select-Object -First 1
  if(!$cur){break}
  $tree+=$cur.ProcessId
 }
 $prior=@()
 if($post -and (Test-Path (Join-Path $dir 'bootstrap.json'))){
  $prior=@(Get-Content (Join-Path $dir 'bootstrap.json') -Raw | ConvertFrom-Json)
 }
 foreach($w in $writers){
  if($w.SessionId -ne $session[0]){Busy}
  if($w.ProcessId -notin $tree){
   # The BAT's original --wait supervisor can survive the updater restart.
   $known=@($prior|Where-Object {$_.pid -eq $w.ProcessId -and $_.born -eq $w.CreationDate.Ticks})
   if($known.Count -ne 1 -or $w.CommandLine -notlike '*runtime_bootstrap.py*--wait*'){Busy}
  }
 }
 $id=Invoke-RestMethod 'http://127.0.0.1:8080/runtime/identity' -TimeoutSec 6
 if(!$id.managed -or $id.install_root -ne $root -or $id.pid -ne $server[0].ProcessId){throw 'runtime_changed'}
 if((Get-PSDrive C).Free -lt 1GB){throw 'space'}
}
"""


def ps(script,timeout=60):
    cmd=base64.b64encode((HEADER+script).encode('utf-16le')).decode()
    r=subprocess.run([*SSH,HOST,'powershell.exe -NoProfile -NonInteractive -EncodedCommand '+cmd],
                     capture_output=True,timeout=timeout)
    if r.returncode==255:raise release.Wait('windows_offline')
    b.check(r.returncode==0,'windows_failed')
    value=r.stdout.decode('utf-8',errors='replace').strip()
    if value=='BUSY':raise release.Wait('windows_busy')
    return value


def probe():
    return json.loads(ps(r"""
[pscustomobject]@{busy=[bool]($writers.Count -or $listener.Count -or $session.Count -ne 1);
 bat=(Get-FileHash $bat).Hash; task=$task.TaskName;
 version=[string](Get-Content (Join-Path $root 'backend\app\version.py')|Where-Object {$_ -like 'APP_VERSION = *'})} | ConvertTo-Json -Compress
"""))


def edge(mode,req,config):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    tunnel=subprocess.Popen([*SSH,'-N','-o','ExitOnForwardFailure=yes','-L',f'127.0.0.1:{port}:127.0.0.1:19241',HOST],
                            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(25):
            if tunnel.poll() is not None:raise DeliveryBlocked('windows_failed')
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.4):break
            except OSError:time.sleep(.2)
        r=subprocess.run(['node',str(Path(__file__).with_name('sergey_release_edge.cjs')),
                          config['playwright_module'],str(port),mode,req['version'],req['sha256'],
                          'yes' if req['version']==release.VERSION else 'no'],capture_output=True,timeout=100)
        b.check(not r.returncode and r.stdout.strip()==b'PASS','windows_failed')
    finally:
        tunnel.terminate()
        tunnel.wait(timeout=10)


def perform(root,run,config,guard):
    package=run['receipts']['package']
    key=run['id']
    b.check(re.fullmatch('[a-f0-9]{32}',key))
    folder='ALE528-'+key
    req=dict(files=package['files'],version=package['version'],sha256=package['sha256'],
             previous=run['plan']['base']['composition'][0],url=candidate.LAN+'/artifacts/'+package['filename'])
    remote=r'C:\FedorinovGate\Evidence'+'\\'+folder
    header="$dir='"+remote+"'\n$name='"+folder+"'\n"
    intent=root/'apply-intent.json'
    ready=root/'bat-intent.json'
    if not intent.exists():
        if not ready.exists():
            check=probe()
            if check['busy']:raise release.Wait('windows_busy')
            b.check(check['bat']==run['receipts']['preflight']['bat'] and check['version']=='APP_VERSION = "'+req['previous']+'"','windows_failed')
            guard()
            ps(header+r"""
if($writers.Count -or $listener.Count -or $session.Count -ne 1){Busy}
if(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue){Busy}
New-Item -ItemType Directory -Force -Path $dir | Out-Null
if((Get-Item $dir).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'path'}
""")
            request=root/'request.json'
            candidate.atomic(request,candidate.encode(req),True)
            script=Path(__file__).with_name('sergey_windows_probe.py')
            for local in (request,script):
                r=subprocess.run(['scp',*SSH[1:],str(local),HOST+':C:/FedorinovGate/Evidence/'+folder+'/'+local.name],
                                 capture_output=True,timeout=40)
                b.check(not r.returncode,'windows_failed')
            guard()
            candidate.atomic(ready,candidate.encode(dict(at=time.time(),task=check['task'])),True)
            ps(header+r"""
if($writers.Count -or $listener.Count -or $session.Count -ne 1){Busy}
if((Get-FileHash $bat).Hash -ne 'BAT_HASH'){throw 'bat_changed'}
Start-ScheduledTask -TaskName $task.TaskName
""".replace('BAT_HASH',check['bat']))
        # Do not relaunch the user installation on restart.
        if ps(header+r"""
if(!$listener.Count){'STARTING';exit}
Require-Runtime
if(!(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)){
 if(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue){Busy}
 $argsEdge='--user-data-dir='+$dir+'\Edge --remote-debugging-address=127.0.0.1 --remote-debugging-port=19241 --no-first-run --no-default-browser-check --new-window http://127.0.0.1:8080/legacy?tab=about'
 $action=New-ScheduledTaskAction -Execute $edge -Argument $argsEdge
 $principal=New-ScheduledTaskPrincipal -UserId 'codex' -LogonType Interactive -RunLevel Limited
 Register-ScheduledTask -TaskName $name -Action $action -Principal $principal|Out-Null
 Start-ScheduledTask -TaskName $name
}
'READY'
""")=='STARTING':
            if time.time()-json.loads(ready.read_text())['at']<180:raise release.Wait('windows_busy')
            raise DeliveryBlocked('windows_failed')
        secure=header+r"""
Require-Runtime
$debug=Get-NetTCPConnection -LocalPort 19241 -State Listen
$browser=$all|Where-Object {$_.ProcessId -eq $debug.OwningProcess}
if($debug.LocalAddress -ne '127.0.0.1' -or $browser.ExecutablePath -ne $edge -or $browser.CommandLine -notlike ('*'+$dir+'\Edge*')){throw 'wrong_browser'}
if((Get-FileHash (Join-Path $dir 'request.json')).Hash -ne 'REQHASH' -or (Get-FileHash (Join-Path $dir 'sergey_windows_probe.py')).Hash -ne 'TOOLHASH'){throw 'changed'}
""".replace('REQHASH',candidate.sha(root/'request.json')).replace('TOOLHASH',candidate.sha(Path(__file__).with_name('sergey_windows_probe.py')))
        time.sleep(3)
        guard()
        try:
            before=json.loads(ps(secure+r"""
$prior=@($writers|Where-Object {$_.CommandLine -like '*runtime_bootstrap.py*--wait*'}|ForEach-Object {[pscustomobject]@{pid=$_.ProcessId;born=$_.CreationDate.Ticks}})
ConvertTo-Json -InputObject $prior -Compress|Set-Content (Join-Path $dir 'bootstrap.json') -Encoding UTF8
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') backup
if($LASTEXITCODE -ne 0){throw 'backup'}
""",300))
        except DeliveryBlocked:raise DeliveryBlocked('backup_failed') from None
        guard()
        ps(secure+"if($listener[0].OwningProcess -ne "+str(int(before['pid']))+"){throw 'server_changed'}")
        b.check(before['backup'] and abs(time.time()-before['at'])<180,'backup_failed')
        candidate.atomic(intent,candidate.encode(before),True)
        try:edge('apply',req,config)
        except Exception:raise release.Wait('windows_uncertain') from None
        raise release.Wait('windows_uncertain')
    before=json.loads(intent.read_text())
    header+="$post=$true\n"
    # After an apply intent, only read evidence. Never click Update twice.
    status=ps(header+r"""
$status=Get-Content (Join-Path $root 'updates\update_status.json') -Raw|ConvertFrom-Json
if($status.status -eq 'error'){'ERROR';exit}
if($status.status -ne 'success' -or !$listener.Count){'PENDING';exit}
Require-Runtime
if($listener[0].OwningProcess -eq OLD_PID){'PENDING';exit}
'RESTARTED'
""".replace('OLD_PID',str(int(before['pid']))))
    if status=='PENDING':raise release.Wait('windows_uncertain')
    b.check(status=='RESTARTED','windows_failed')
    after=json.loads(ps(header+r"""
Require-Runtime
if((Get-FileHash (Join-Path $dir 'request.json')).Hash -ne 'REQHASH' -or (Get-FileHash (Join-Path $dir 'sergey_windows_probe.py')).Hash -ne 'TOOLHASH'){throw 'changed'}
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') post
if($LASTEXITCODE -ne 0){throw 'post'}
""".replace('REQHASH',candidate.sha(root/'request.json')).replace('TOOLHASH',candidate.sha(Path(__file__).with_name('sergey_windows_probe.py'))),300))
    b.check(before['backup'] and before['db']==after['db'] and before['pid']!=after['pid']
            and before['version']==req['previous'] and after['version']==req['version'],'windows_failed')
    ps(header+r"""
$debug=Get-NetTCPConnection -LocalPort 19241 -State Listen
$browser=$all|Where-Object {$_.ProcessId -eq $debug.OwningProcess}
if($debug.LocalAddress -ne '127.0.0.1' -or $browser.ExecutablePath -ne $edge -or $browser.CommandLine -notlike ('*'+$dir+'\Edge*')){throw 'wrong_browser'}
""")
    edge('verify',req,config)
    ps(header+r"""
$t=Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if($t -and $t.Actions.Execute -eq $edge -and $t.Actions.Arguments -like ('*'+$dir+'\Edge*')){
 Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
""")
    return dict(previous=before['version'],version=after['version'],sha256=req['sha256'],package_head=package['head'],
                backup_sha=before['backup'],backup=True,writers=True,restart=True,parity=True,data=True,ui=True,success=True)
