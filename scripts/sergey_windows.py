"""Physical updater driver. Never apply from a webhook or retry an uncertain click."""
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
function Bat-Instances {
 $scheduler=New-Object -ComObject 'Schedule.Service'
 $scheduler.Connect()
 $target=$task.TaskName
 if($botBat){
  if(!(Get-ScheduledTask -TaskName $botBat -ErrorAction SilentlyContinue)){return}
  $target=$botBat
 }
 $scheduler.GetFolder('\').GetTask($target).GetInstances(0) | ForEach-Object { $_ }
}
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
 $id=Invoke-RestMethod 'http://127.0.0.1:8080/runtime/identity' -TimeoutSec 6 -DisableKeepAlive
 if(!$id.managed -or $id.install_root -ne $root -or $id.pid -ne $server[0].ProcessId){throw 'runtime_changed'}
 if((Get-PSDrive C).Free -lt 1GB){throw 'space'}
}
"""


def ps(script,timeout=60):
    # Keep the fixed SSH command short. Only local code-controlled ASCII
    # scripts go through stdin, never issue descriptions or user input.
    cmd='powershell.exe -NoProfile -NonInteractive -Command "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"'
    r=subprocess.run([*SSH,HOST,cmd],input=(HEADER+script).encode('ascii'),
                     capture_output=True,timeout=timeout)
    if b'exec request failed' in r.stderr:raise DeliveryBlocked('windows_command_failed')
    if r.returncode==255:raise release.Wait('windows_offline')
    b.check(r.returncode==0,'windows_failed')
    value=r.stdout.decode('utf-8',errors='replace').strip()
    if value=='BUSY':raise release.Wait('windows_busy')
    return value


def probe():
    return json.loads(ps(r"""
$debug=@(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue)
$reason=''
if($session.Count -ne 1){$reason='session'}
elseif($listener.Count){$reason='port 8080'}
elseif($debug.Count){$reason='port 19241'}
elseif($task.State.ToString() -ne 'Ready'){$reason='BAT'}
elseif($writers.Count){
 $w=$writers[0]
 $reason=$w.Name+' PID '+$w.ProcessId
 $port=Get-NetTCPConnection -OwningProcess $w.ProcessId -State Listen -ErrorAction SilentlyContinue|Select-Object -First 1
 if($port){$reason+=' port '+$port.LocalPort}
}
[pscustomobject]@{busy=[bool]$reason;reason=$reason;
 bat=(Get-FileHash $bat).Hash; task=$task.TaskName;
 version=[string](Get-Content (Join-Path $root 'backend\app\version.py')|Where-Object {$_ -like 'APP_VERSION = *'})} | ConvertTo-Json -Compress
"""))


def edge(mode,req,config,prepared=None,intent=None):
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
        args=['node',str(Path(__file__).with_name('sergey_release_edge.cjs')),
              config['playwright_module'],str(port),mode,req['version'],req['sha256'],
              'yes' if req['version']==release.VERSION else 'no',
              *([str(prepared),str(intent)] if prepared else []),
              *([json.dumps(req.get('checks',[]),ensure_ascii=False)] if mode=='verify' else [])]
        try:
            r=subprocess.run(args,capture_output=True,timeout=240 if mode=='verify' else 150)
            lines=r.stderr.decode(errors='replace').strip().splitlines()
        except subprocess.TimeoutExpired as exc:
            lines=(exc.stderr or b'').decode(errors='replace').strip().splitlines()
            r=None
        if config.get('edge_evidence'):
            with Path(config['edge_evidence']).open('a') as log:
                for line in lines:
                    if re.fullmatch(r'(?:step [a-z]+|[a-z]+ (?:timeout|failed)) [0-9]+',line):
                        log.write(f'{int(time.time())} {mode} {line}\n')
                if r is None:log.write(f'{int(time.time())} {mode} process_timeout\n')
        if r is None:
            if mode=='verify':raise release.Wait('windows_verify_timeout')
            raise DeliveryBlocked('windows_failed')
        if mode=='verify' and r.returncode:
            if lines and re.fullmatch('[a-z]+ timeout [0-9]+',lines[-1]):
                raise release.Wait('windows_verify_timeout')
            raise DeliveryBlocked('windows_verify_failed')
        if mode=='apply' and r.returncode and lines:
            stage=lines[-1].split(' ')[0]
            if stage in ('connect','page','manifest','checksum','form','intent','version','rewards','person','photo','return'):
                raise DeliveryBlocked('windows_edge_'+stage)
        b.check(not r.returncode and r.stdout.strip()==b'PASS','windows_failed')
    finally:
        tunnel.terminate()
        tunnel.wait(timeout=10)


def busy_reason(host):
    reason=host.get('reason','')
    if reason=='session':return 'Нет единственного активного рабочего стола Windows.'
    if reason=='BAT':return 'Задание запуска приложения уже выполняется.'
    if re.fullmatch(r'port [0-9]+',reason):return 'Занят порт '+reason.split()[1]+'.'
    if re.fullmatch(r'[a-zA-Z0-9._-]+ PID [0-9]+( port [0-9]+)?',reason):
        return 'Обнаружен процесс '+reason.replace(' port ', ' на порту ')+'.'
    return 'Нужно проверить состояние Windows.' if host['busy'] else ''


def ensure_idle(host):
    if host['busy']:
        wait=release.Wait('windows_busy')
        wait.detail=busy_reason(host)
        raise wait


def prepare_stand(directory,config,guard):
    """Reconcile only a prior, proven bot session. Never clear a port by PID."""
    host=probe()
    if not host['busy']:return host
    for folder in sorted(directory.parent.iterdir(),reverse=True):
        if folder==directory or folder.is_symlink() or not re.fullmatch(r'\d+\.\d+\.\d+',folder.name):continue
        ready=folder/'bat-intent.json'
        if not ready.is_file() or (folder/'cleanup-complete.json').exists():continue
        task=json.loads(ready.read_text()).get('task','')
        if not re.fullmatch(r'ALE528-[a-f0-9]{32}-BAT',task):continue
        key=task[7:-4]
        verified=folder/('windows-verified-'+key+'.json')
        if not verified.is_file():continue
        proof=json.loads(verified.read_text())
        req=json.loads((folder/'request.json').read_text())
        b.check(proof['execution']==key and proof['request']==b.fingerprint(req)
                and proof['receipt']['sha256']==req['sha256'] and proof['receipt']['success']
                and proof['runtime']==(folder/'updated-runtime').read_text(),'windows_cleanup')
        _,header=execution_paths(task[:-4])
        owned=ps(header+checked_files(folder)+r"""
$launch=Get-Content (Join-Path $dir 'launch.json') -Raw|ConvertFrom-Json
if($launch.name -ne $name -or !$launch.guid){Busy}
Require-BotBat
$current=@(Bat-Instances)
if($current.Count -ne 1 -or [string]$current[0].InstanceGuid -ne $launch.guid){Busy}
if($listener.Count){
 $post=$true
 Require-Runtime
}
'OWNED'
""")
        b.check(owned=='OWNED','windows_cleanup')
        guard()
        cleanup(folder,header+"$post=$true\n",req,config,proof)
        candidate.atomic(folder/'cleanup-complete.json',candidate.encode(dict(execution=key)),True)
        return probe()
    return host


def checked_files(root):
    return r"""
if((Get-Item $dir).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'path'}
if((Get-FileHash (Join-Path $dir 'request.json')).Hash -ne 'REQHASH' -or
   (Get-FileHash (Join-Path $dir 'sergey_windows_probe.py')).Hash -ne 'TOOLHASH'){throw 'changed'}
""".replace('REQHASH',candidate.sha(root/'request.json')).replace('TOOLHASH',candidate.sha(Path(__file__).with_name('sergey_windows_probe.py')))


def cleanup(root,header,req,config,proof):
    """Reconcile the same cleanup after a crash. Never launch, update or stop by process name."""
    release.phase('windows_cleanup')
    runtime=proof['runtime']
    b.check(re.fullmatch('[a-f0-9]{64}',runtime),'windows_cleanup')
    try:
        result=ps(header+checked_files(root)+r"""
$launch=Get-Content (Join-Path $dir 'launch.json') -Raw|ConvertFrom-Json
if($launch.name -ne $name -or !$launch.guid){throw 'unknown_launch'}
$status=Get-Content (Join-Path $root 'updates\update_status.json') -Raw|ConvertFrom-Json
if($status.status -eq 'running'){Busy}
$debug=@(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue)
if($debug.Count){
 Require-Edge
 'CLOSE'
}else{'CLOSED'}
""")
        if result=='CLOSE':edge('close',req,config)
        else:b.check(result=='CLOSED','windows_cleanup')
        result=ps(header+checked_files(root)+r"""
$launch=Get-Content (Join-Path $dir 'launch.json') -Raw|ConvertFrom-Json
if($launch.name -ne $name -or !$launch.guid){throw 'unknown_launch'}
function Check-Idle {
 $status=Get-Content (Join-Path $root 'updates\update_status.json') -Raw|ConvertFrom-Json
 if($status.status -eq 'running' -or (Get-CimInstance Win32_Process|Where-Object {
  $_.Name -like 'python*' -and $_.CommandLine -like '*runtime_bootstrap.py* update *'})){Busy}
}
Check-Idle
for($i=0;$i -lt 12;$i++){
 $connections=@(Get-NetTCPConnection -State Established -LocalPort 8080 -ErrorAction SilentlyContinue)
 $debug=@(Get-NetTCPConnection -State Listen -LocalPort 19241 -ErrorAction SilentlyContinue)
 if(!$connections.Count -and !$debug.Count){break}
 Start-Sleep -Milliseconds 500
}
if($connections.Count){
 $clients=@(Get-NetTCPConnection -RemotePort 8080 -State Established -ErrorAction SilentlyContinue |
   Where-Object {$_.LocalPort -in $connections.RemotePort})
 $names=@($all|Where-Object {$_.ProcessId -in $clients.OwningProcess}|ForEach-Object {$_.Name})
 if($names -contains 'browser.exe'){'CLIENT_BROWSER';exit}
 'CLIENT';exit
}
if($debug.Count){Busy}
if($listener.Count){
 Require-Runtime
 Check-Idle
 if(Get-NetTCPConnection -State Established -LocalPort 8080 -ErrorAction SilentlyContinue){Busy}
 $result=& $exe -B (Join-Path $dir 'sergey_windows_probe.py') stop 'RUNTIME_HASH'
 if($LASTEXITCODE -ne 0 -or $result -ne 'STOPPED'){throw 'unconfirmed_stop'}
}
if(Get-NetTCPConnection -State Listen -LocalPort 8080 -ErrorAction SilentlyContinue){throw 'port_held'}
$prior=@(Get-Content (Join-Path $dir 'bootstrap.json') -Raw|ConvertFrom-Json)
for($i=0;$i -lt 24;$i++){
 $alive=@(Get-CimInstance Win32_Process|Where-Object {$_.ProcessId -in $prior.pid})
 if(!$alive.Count){break}
 Start-Sleep -Milliseconds 500
}
if($alive.Count){Busy}
Check-Idle
# The existing BAT ends with PAUSE. Stop only our scheduler instance, never
# a later invocation of the same task or a manually opened command window.
foreach($instance in @(Bat-Instances)){
 if([string]$instance.InstanceGuid -ne $launch.guid){Busy}
 $cmd=Get-CimInstance Win32_Process -Filter ('ProcessId='+[int]$launch.cmd)
 if(!$cmd -or [string]$cmd.CreationDate.Ticks -ne $launch.born -or $cmd.Name -ne 'cmd.exe' -or
    $cmd.CommandLine -notlike ('*'+$bat+'*')){throw 'bat_changed'}
 if(Get-CimInstance Win32_Process -Filter ('ParentProcessId='+[int]$launch.cmd)|Where-Object {$_.Name -ne 'conhost.exe'}){Busy}
 $instance.Stop()
 Start-Sleep -Milliseconds 500
}
$t=Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if($t){
 if($t.Actions.Execute -ne $edge -or $t.Actions.Arguments -notlike ('*--user-data-dir='+$edgeProfile+' *')){throw 'foreign_task'}
 Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
if($botBat -and (Get-ScheduledTask -TaskName $botBat -ErrorAction SilentlyContinue)){
 Require-BotBat
 if(@(Bat-Instances).Count){Busy}
 Unregister-ScheduledTask -TaskName $botBat -Confirm:$false
}
if(@(Bat-Instances).Count -or (Get-NetTCPConnection -State Listen -LocalPort 8080,19241 -ErrorAction SilentlyContinue)){Busy}
if(Get-CimInstance Win32_Process|Where-Object {
 ($_.ProcessId -eq $launch.cmd -and [string]$_.CreationDate.Ticks -eq $launch.born) -or
 ($_.Name -eq 'msedge.exe' -and $_.CommandLine -like ('*'+$edgeProfile+'*')) -or
 ($_.Name -like 'python*' -and $_.CommandLine -like ('*'+$root+'*runtime_server.py*'))}){Busy}
'CLEAN'
""".replace('RUNTIME_HASH',runtime),timeout=90)
        if result in ('CLIENT','CLIENT_BROWSER'):
            wait=release.Wait('windows_cleanup_wait')
            wait.detail=('Закройте вкладку приложения в браузере на Windows.' if result=='CLIENT_BROWSER'
                         else 'Есть подключение к приложению на Windows. Ожидаем отключения.')
            raise wait
        b.check(result=='CLEAN','windows_cleanup')
    except release.Wait as exc:
        if str(exc)=='windows_busy':raise release.Wait('windows_cleanup_wait') from None
        raise
    except DeliveryBlocked:
        raise DeliveryBlocked('windows_cleanup') from None
    return dict(proof['receipt'],cleanup=True,ports_released=[8080,19241])


def apply_record(root,key,req):
    intent=root/'apply-intent.json'
    resolution=root/'legacy-not-submitted.json'
    recovered=root/'apply-recovered-intent.json'
    if not resolution.exists():
        b.check(not recovered.exists(),'windows_uncertain')
        return intent
    # One operator-reviewed legacy case only. New attempts always use the
    # exclusive marker in Edge. Never reset or replace either intent.
    proof=json.loads(resolution.read_text())
    before=json.loads(intent.read_text())
    observed=proof['observed']
    browser=proof['edge']
    b.check(key==proof['execution']=='229de575eaf249ecb2f3b75113c1474f'
            and req['sha256']==proof['sha256']=='f8882966b2001392c10b04cdbff7eaade78f3bc372e9f833eb72c27e301ce29c'
            and proof['original']==candidate.sha(intent) and proof['request']==b.fingerprint(req)
            and observed['runtime']==proof['runtime']==before['runtime']==(root/'original-runtime').read_text()
            and observed['pid']==proof['pid']==before['pid']
            and not observed['zip'] and not observed['updating']
            and all(0<observed[k]<before['at'] for k in ('last','log','boot'))
            and not browser['apply_requests'] and not browser['checked'] and browser['progress_hidden']
            and proof['no_submit'] is True and proof['no_bootstrap'] is True
            and proof['no_download'] is True,'windows_uncertain')
    return recovered


def execution_paths(folder):
    b.check(re.fullmatch(r'ALE528-[a-f0-9]{32}',folder),'windows_failed')
    remote=r'C:\FedorinovGate\Evidence'+'\\'+folder
    header="$dir='"+remote+"'\n$name='"+folder+"'\n"+r'''
$work=Join-Path $env:LOCALAPPDATA ('FedorinovRewards\'+$name)
$edgeProfile=Join-Path $work 'Edge'
function Require-Edge {
 $debug=@(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue)
 $browser=@($all|Where-Object {$_.ProcessId -eq $debug[0].OwningProcess})
 $t=Get-ScheduledTask -TaskName $name
 if($t.Actions.Execute -ne $edge -or $t.Actions.WorkingDirectory -ne $work -or
    $t.Actions.Arguments -notlike ('*--user-data-dir='+$edgeProfile+' *') -or
    $debug.Count -ne 1 -or $debug[0].LocalAddress -ne '127.0.0.1' -or $browser.Count -ne 1 -or
    $browser[0].SessionId -ne $session[0] -or $browser[0].ExecutablePath -ne $edge -or
    $browser[0].CommandLine -notlike ('*--user-data-dir='+$edgeProfile+' *')){throw 'foreign_edge'}
}
$botBat=$name+'-BAT'
# Only this interactive task inherits the browser adapter. The ordinary task
# and the product's BAT, Python files and .env remain unchanged.
$browserCmd='.venv/Scripts/python.exe -I -B C:/FedorinovGate/Evidence/'+$name+'/sergey_windows_probe.py browser %s'
$batArgs='/d /c set "BROWSER='+$browserCmd+'" && call "'+$bat+'"'
function Require-BotBat {
 $bt=Get-ScheduledTask -TaskName $botBat
 if($bt.Actions.Execute -ne 'cmd.exe' -or $bt.Actions.WorkingDirectory -ne $root -or
    $bt.Actions.Arguments -cne $batArgs -or $bt.Principal.LogonType -ne 'Interactive' -or
    $bt.Principal.RunLevel -ne 'Limited'){throw 'wrong_bot_bat'}
}
'''
    return remote,header


def checked_relaunch(root,run,req,failure):
    """Validate a separate read-only BAT/Edge check after an evidenced update and cleanup."""
    key=run['id']
    failed=json.loads(failure.read_text())
    sub=b.fingerprint([key,'post-install-recheck'])[:32]
    path=root/('post-'+sub)
    evidence=path/'post-result.json'
    if not evidence.exists():return None
    data=json.loads(evidence.read_text())
    local=json.loads((path/'request.json').read_text())
    previous=json.loads(apply_record(root,key,req).read_text())
    after=data['post']
    actual=data['actual_update']
    log=path/'edge-steps.log'
    b.check(key=='229de575eaf249ecb2f3b75113c1474f' and failed['execution']==data['execution']==key
            and failed['request']==data['request']==b.fingerprint(req)
            and failed['error']=='windows_failed' and failed['runtime']==(root/'updated-runtime').read_text()
            and data['failure']==candidate.sha(failure) and data['verification']==candidate.sha(log)
            and ' verify step done ' in log.read_text().splitlines()[-1]
            and data['runtime']==after['runtime']==(path/'original-runtime').read_text()
            and actual['ok'] and actual['count']==1 and actual['pid']!=previous['pid']
            and previous['pid'] in actual['old'] and actual['zip']==req['sha256']
            and data['previous']==previous and previous['backup'] and previous['db']==after['db']
            and previous['version']==req['previous'] and after['version']==req['version']
            and local==dict(req,prior_execution=key,prior_request=candidate.sha(root/'request.json'),
                            verified_backup=previous['backup'],verified_db=previous['db'],
                            replacement_pid=actual['pid'],verified_update_log=actual['log']),'windows_failed')
    receipt=dict(previous=previous['version'],version=after['version'],sha256=req['sha256'],
                 package_head=run['receipts']['package']['head'],backup_sha=previous['backup'],
                 backup=True,writers=True,restart=True,parity=True,data=True,ui=True,success=True,
                 recheck=candidate.sha(evidence))
    return path,execution_paths('ALE528-'+sub)[1],local,dict(runtime=after['runtime'],receipt=receipt)


def perform(root,run,config,guard):
    config=dict(config,edge_evidence=root/'edge-steps.log')
    package=run['receipts']['package']
    key=run['id']
    b.check(re.fullmatch('[a-f0-9]{32}',key))
    folder='ALE528-'+key
    req=dict(files=package['files'],version=package['version'],sha256=package['sha256'],
             previous=run['plan']['base']['composition'][0],url=candidate.LAN+'/artifacts/'+package['filename'])
    if not (root/'request.json').exists():
        checks=about_checks(root,run['plan'].get('items',[]))
        if checks:req['checks']=checks
    else:
        recorded=json.loads((root/'request.json').read_text())
        if 'checks' in recorded:
            req['checks']=about_checks(root,run['plan'].get('items',[]))
            b.check(req==recorded,'artifact_changed')
    remote,header=execution_paths(folder)
    intent=apply_record(root,key,req)
    ready=root/'bat-intent.json'
    finished=root/('windows-verified-'+key+'.json')
    failure=root/('windows-failed-'+key+'.json')
    if failure.exists():
        proof=json.loads(failure.read_text())
        b.check(proof['execution']==key and proof['request']==b.fingerprint(req),'windows_cleanup')
        recheck=checked_relaunch(root,run,req,failure)
        if recheck:
            guard()
            path,session,request,checked=recheck
            return cleanup(path,session+"$post=$true\n",request,config,checked)
        cleanup(root,header+"$post=$true\n",req,config,proof)
        raise DeliveryBlocked(proof['error'])
    if finished.exists():
        proof=json.loads(finished.read_text())
        b.check(proof['execution']==key and proof['request']==b.fingerprint(req),'windows_cleanup')
        return finish_session(root,header,req,config,proof)
    try:
        return verify(root,run,config,guard,req,header,intent,ready,finished)
    except DeliveryBlocked as error:
        # A known failed check can be cleaned up, never an update in flight.
        # Keep the error durable so a restart cannot turn cleanup into a PASS.
        marker=root/('updated-runtime' if intent.exists() else 'original-runtime')
        if finished.exists() or not marker.exists() or str(error) not in ('backup_failed','windows_failed','windows_verify_failed'):
            raise
        proof=dict(execution=key,request=b.fingerprint(req),runtime=marker.read_text(),
                   receipt={},error=str(error))
        candidate.atomic(failure,candidate.encode(proof),True)
        cleanup(root,header+"$post=$true\n",req,config,proof)
        raise


def finish_session(root,header,req,config,proof):
    result=cleanup(root,header+"$post=$true\n",req,config,proof)
    candidate.atomic(root/'cleanup-complete.json',candidate.encode(dict(execution=proof['execution'])),True)
    return result


def about_checks(root,items):
    """Only plain visible labels, never commands, selectors or URLs from a task."""
    checks=[]
    for item in items:
        rev=item['revision']
        path=root.parent.parent/'tasks'/item['number']/f'build-r{rev}'/f'plan-r{rev}.json'
        plan=json.loads(path.read_text())
        if plan['browser_path']!='/legacy?tab=about' or plan['browser_actions']:continue
        text=plan['expect_text'].strip()
        if not re.fullmatch(r'[\w .«»–—()-]{1,120}',text):continue
        for edit in plan['edits']:
            if edit['path']!=candidate.TEMPLATE:continue
            for kind,fragment in [('term','<dt>'+text+'</dt>'),('role','<p class="about-team-role">'+text+'</p>')]:
                if edit['new']==fragment:
                    b.check(fragment in (root/'product'/candidate.TEMPLATE).read_text(),'artifact_changed')
                    checks.append([kind,text])
    return checks


def start_session(root,run,guard,req,header,ready,expected_version,capture):
    key=run['id']
    folder='ALE528-'+key
    b.check(capture in ('capture','verify_launch'),'windows_failed')
    if not ready.exists():
        release.phase('windows_probe')
        check=probe()
        ensure_idle(check)
        b.check(check['bat']==run['receipts']['preflight']['bat'] and check['version']=='APP_VERSION = "'+expected_version+'"','windows_failed')
        guard()
        release.phase('windows_prepare')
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
        release.phase('windows_bat')
        candidate.atomic(ready,candidate.encode(dict(at=time.time(),task=folder+'-BAT')),True)
        ps(header+checked_files(root)+r"""
if($writers.Count -or $listener.Count -or $session.Count -ne 1){Busy}
if((Get-FileHash $bat).Hash -ne 'BAT_HASH'){throw 'bat_changed'}
if($task.State.ToString() -ne 'Ready' -or (Get-ScheduledTask -TaskName $botBat -ErrorAction SilentlyContinue) -or
   (Test-Path (Join-Path $dir 'launch.json')) -or (Test-Path $work)){Busy}
if(Select-String -Path (Join-Path $root '.env') -Pattern '^\s*(export\s+)?BROWSER\s*=' -Quiet){throw 'browser_override'}
New-Item -ItemType Directory -Path $work | Out-Null
if((Get-Item $work).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'profile_path'}
$action=New-ScheduledTaskAction -Execute 'cmd.exe' -WorkingDirectory $root -Argument $batArgs
$principal=New-ScheduledTaskPrincipal -UserId 'codex' -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $botBat -Action $action -Principal $principal|Out-Null
Require-BotBat
$scheduler=New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$start=[DateTime]::Now
$instance=$scheduler.GetFolder('\').GetTask($botBat).Run($null)
if(!$instance.InstanceGuid){throw 'missing_instance'}
$launch=[pscustomobject]@{name=$name;guid=[string]$instance.InstanceGuid;start=[string]$start.Ticks;cmd=0;born=''}
$launch|ConvertTo-Json -Compress|Set-Content (Join-Path $dir 'launch.json') -Encoding UTF8
""".replace('BAT_HASH',check['bat']))
    # Do not relaunch the user installation on restart.
    release.phase('windows_session')
    if ps(header+r"""
if(!$listener.Count){'STARTING';exit}
Require-Runtime
Require-BotBat
if(!(Test-Path (Join-Path $work 'browser.json'))){'STARTING';exit}
$launch=Get-Content (Join-Path $dir 'launch.json') -Raw|ConvertFrom-Json
$current=@(Bat-Instances)
if($launch.name -ne $name -or $current.Count -ne 1 -or [string]$current[0].InstanceGuid -ne $launch.guid){throw 'wrong_launch'}
$cur=$all|Where-Object ProcessId -eq $listener[0].OwningProcess
for($i=0;$i -lt 6 -and $cur -and $cur.Name -ne 'cmd.exe';$i++){
 $cur=$all|Where-Object ProcessId -eq $cur.ParentProcessId
}
if(!$cur -or $cur.Name -ne 'cmd.exe' -or $cur.CommandLine -notlike ('*'+$bat+'*') -or
   $cur.CreationDate.Ticks -lt [long]$launch.start -or $cur.SessionId -ne $session[0]){throw 'bat_not_owned'}
if($launch.cmd -and ($cur.ProcessId -ne $launch.cmd -or [string]$cur.CreationDate.Ticks -ne $launch.born)){throw 'bat_changed'}
$launch.cmd=$cur.ProcessId
$launch.born=[string]$cur.CreationDate.Ticks
$launch|ConvertTo-Json -Compress|Set-Content (Join-Path $dir 'launch.json') -Encoding UTF8
if(!(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)){
 if(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue){Busy}
 if(Test-Path $edgeProfile){throw 'profile_exists'}
 if((Get-Item $work).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'profile_path'}
 $argsEdge='--user-data-dir='+$edgeProfile+' --remote-debugging-address=127.0.0.1 --remote-debugging-port=19241 --no-first-run --disable-features=msEdgeFirstRunExperience --new-window http://127.0.0.1:8080/legacy?tab=about'
 $action=New-ScheduledTaskAction -Execute $edge -Argument $argsEdge -WorkingDirectory $work
 $principal=New-ScheduledTaskPrincipal -UserId 'codex' -LogonType Interactive -RunLevel Limited
 Register-ScheduledTask -TaskName $name -Action $action -Principal $principal|Out-Null
 Start-ScheduledTask -TaskName $name
}
'READY'
""")=='STARTING':
        if time.time()-json.loads(ready.read_text())['at']<180:raise release.Wait('windows_busy')
        raise DeliveryBlocked('windows_failed')
    secure=header+checked_files(root)+"\nRequire-Runtime\nRequire-Edge\n"
    for attempt in range(5):
        release.phase('edge_ready')
        state=ps(header+r"""
$t=Get-ScheduledTask -TaskName $name
if(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue){
 Require-Edge
 'READY'
}elseif($t.State.ToString() -eq 'Ready'){
 [string](Get-ScheduledTaskInfo -TaskName $name).LastTaskResult
}else{'STARTING'}
""")
        if state=='READY':break
        if state=='21':raise DeliveryBlocked('windows_edge_profile')
        if state!='STARTING':raise DeliveryBlocked('windows_edge_start')
        time.sleep(2)
    else:raise DeliveryBlocked('windows_edge_start')
    guard()
    release.phase('windows_capture')
    original=ps(secure+r"""
$prior=@($writers|Where-Object {$_.CommandLine -like '*runtime_bootstrap.py*--wait*'}|ForEach-Object {[pscustomobject]@{pid=$_.ProcessId;born=$_.CreationDate.Ticks}})
ConvertTo-Json -InputObject $prior -Compress|Set-Content (Join-Path $dir 'bootstrap.json') -Encoding UTF8
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') CAPTURE_MODE
if($LASTEXITCODE -ne 0){throw 'capture'}
""".replace('CAPTURE_MODE',capture))
    b.check(re.fullmatch('[a-f0-9]{64}',original),'windows_failed')
    candidate.atomic(root/'original-runtime',original.encode(),True)
    return secure,original


def verify(root,run,config,guard,req,header,intent,ready,finished):
    key=run['id']
    folder='ALE528-'+key
    package=run['receipts']['package']
    action=run.get('recovery',{}).get('action')
    if action=='resume_session':
        b.check(ready==root/'bat-intent.json' and release.steward.session_matches(root,run)
                and intent==root/'apply-intent.json','windows_uncertain')
    if action=='verify_installed' or run.get('verify_only'):
        b.check(intent==root/'apply-intent.json' and intent.is_file(),'windows_uncertain')
    elif not intent.exists():
        secure,original=start_session(root,run,guard,req,header,ready,req['previous'],'capture')
        release.phase('windows_backup')
        try:
            before=json.loads(ps(secure+r"""
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') backup
if($LASTEXITCODE -ne 0){throw 'backup'}
""",300))
        except DeliveryBlocked:raise DeliveryBlocked('backup_failed') from None
        guard()
        release.phase('windows_backup')
        ps(secure+"if($listener[0].OwningProcess -ne "+str(int(before['pid']))+"){throw 'server_changed'}")
        b.check(before['runtime']==original and before['backup'] and abs(time.time()-before['at'])<180,'backup_failed')
        prepared=root/'apply-prepared.json'
        candidate.atomic(prepared,candidate.encode(before))
        release.phase('edge_apply')
        try:edge('apply',req,config,prepared,intent)
        except Exception as error:
            if intent.exists():raise release.Wait('windows_uncertain') from None
            code=str(error) if isinstance(error,DeliveryBlocked) and str(error).startswith('windows_edge_') else 'windows_edge_page'
            if code in ('windows_edge_connect','windows_edge_page','windows_edge_manifest','windows_edge_form'):
                raise release.Wait(code) from None
            raise DeliveryBlocked(code) from None
        b.check(intent.exists(),'windows_edge_intent')
        raise release.Wait('windows_installing')
    before=json.loads(intent.read_text())
    header+="$post=$true\n"
    # After an apply intent, only read evidence. Never click Update twice.
    release.phase('windows_restart')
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
    release.phase('windows_files')
    replacement=ps(header+checked_files(root)+r"""
Require-Runtime
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') replacement
if($LASTEXITCODE -ne 0){throw 'replacement'}
""")
    b.check(re.fullmatch('[a-f0-9]{64}',replacement),'windows_failed')
    candidate.atomic(root/'updated-runtime',replacement.encode(),True)
    after=json.loads(ps(header+checked_files(root)+r"""
Require-Runtime
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') post
if($LASTEXITCODE -ne 0){throw 'post'}
""",300))
    b.check(before['backup'] and before['db']==after['db'] and before['pid']!=after['pid']
            and before['version']==req['previous'] and after['version']==req['version'],'windows_failed')
    b.check(after['runtime']==replacement,'windows_failed')
    release.phase('edge_verify')
    ps(header+"Require-Edge\n")
    edge('verify',req,config)
    receipt=dict(previous=before['version'],version=after['version'],sha256=req['sha256'],package_head=package['head'],
                backup_sha=before['backup'],backup=True,writers=True,restart=True,parity=True,data=True,ui=True,success=True)
    proof=dict(execution=key,request=b.fingerprint(req),runtime=after['runtime'],receipt=receipt)
    candidate.atomic(finished,candidate.encode(proof),True)
    return finish_session(root,header,req,config,proof)


def manual(root,run,guard):
    """Observe the owner's BAT and updater. Never launch, click or close their browser."""
    package=run['receipts']['package']
    b.check(run['plan']['risk'] in ('T3','T4') and run['windows_choice']['mode']=='manual'
            and run['windows_choice']['artifact']==release.windows_binding(run),'manual_invalid')
    folder='ALE528-'+run['id']
    remote,header=execution_paths(folder)
    req=dict(files=package['files'],version=package['version'],sha256=package['sha256'],
             previous=run['plan']['base']['composition'][0],url=candidate.LAN+'/artifacts/'+package['filename'])
    b.check(not (root/'bat-intent.json').exists() and not (root/'apply-intent.json').exists(),'manual_invalid')
    request=root/'request.json'
    prepared=root/'manual-staged'
    refresh=run.get('refresh_backup')
    if refresh:
        b.check(refresh['artifact']==release.windows_binding(run) and re.fullmatch('[a-f0-9-]{36}',refresh['request']),'manual_invalid')
    saved=root/('manual-before-'+refresh['request']+'.json' if refresh else 'manual-before.json')
    finished=root/'manual-checked.json'
    if not prepared.exists():
        guard()
        candidate.atomic(request,candidate.encode(req),True)
        ps(header+r"""
New-Item -ItemType Directory -Force -Path $dir|Out-Null
if((Get-Item $dir).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'path'}
""")
        for local in (request,Path(__file__).with_name('sergey_windows_probe.py')):
            result=subprocess.run(['scp',*SSH[1:],str(local),HOST+':C:/FedorinovGate/Evidence/'+folder+'/'+local.name],
                                  capture_output=True,timeout=40)
            b.check(result.returncode==0,'windows_failed')
        candidate.atomic(prepared,b.fingerprint(req).encode(),True)
    b.check(prepared.read_text()==b.fingerprint(req) and request.read_bytes()==candidate.encode(req),'manual_invalid')
    secure=header+checked_files(root)+r"""
if((Get-FileHash $bat).Hash -ne 'BAT_HASH'){throw 'wrong_bat'}
if(Get-NetTCPConnection -LocalPort 19241 -State Listen -ErrorAction SilentlyContinue){Busy}
""".replace('BAT_HASH',run['receipts']['preflight']['bat'])
    release.phase('windows_manual')
    if finished.exists():
        result=json.loads(finished.read_text())
        b.check(result['binding']==release.windows_binding(run),'manual_invalid')
        if not run.get('manual_review'):return result
        b.check(run['manual_proof']==result,'manual_invalid')
        guard()
        # Explicit owner handoff covers only this proven replacement runtime.
        status=ps(secure+r"""
$post=$true
if($listener.Count){
 Require-Runtime
 if(Get-NetTCPConnection -LocalPort 8080 -State Established -ErrorAction SilentlyContinue){'CLIENT';exit}
 $out=& $exe -B (Join-Path $dir 'sergey_windows_probe.py') stop 'RUNTIME_HASH'
 if($LASTEXITCODE -ne 0 -or $out -ne 'STOPPED'){throw 'stop_failed'}
}
if(Get-NetTCPConnection -LocalPort 8080,19241 -State Listen -ErrorAction SilentlyContinue){Busy}
if(Get-CimInstance Win32_Process|Where-Object {$_.Name -match '^(python(w|[0-9.]*)?|sqlite.*|msaccess|dotnet|node)\.exe$'}){Busy}
'CLEAN'
""".replace('RUNTIME_HASH',result['runtime']),timeout=90)
        if status=='CLIENT':
            wait=release.Wait('windows_cleanup_wait')
            wait.detail='Закройте вкладки проверяемого приложения на Windows. Ваш браузер останется открыт.'
            raise wait
        b.check(status=='CLEAN','windows_cleanup')
        return dict(result,cleanup=True,ports_released=[8080,19241])
    if not saved.exists():
        state=ps(secure+r"""
if(!$listener.Count){'WAIT';exit}
Require-Runtime
$cur=$all|Where-Object ProcessId -eq $listener[0].OwningProcess
for($i=0;$i -lt 6 -and $cur -and $cur.Name -ne 'cmd.exe';$i++){
 $cur=$all|Where-Object ProcessId -eq $cur.ParentProcessId
}
if(!$cur -or $cur.Name -ne 'cmd.exe' -or $cur.CommandLine -notlike ('*'+$bat+'*') -or
   $cur.SessionId -ne $session[0] -or $cur.CreationDate.ToUniversalTime().Ticks -lt START_TICKS){throw 'wrong_bat'}
$prior=@($writers|Where-Object {$_.CommandLine -like '*runtime_bootstrap.py*--wait*'}|ForEach-Object {[pscustomobject]@{pid=$_.ProcessId;born=$_.CreationDate.Ticks}})
ConvertTo-Json -InputObject $prior -Compress|Set-Content (Join-Path $dir 'bootstrap.json') -Encoding UTF8
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') backup
if($LASTEXITCODE -ne 0){throw 'backup'}
""".replace('START_TICKS',str(621355968000000000+int(run['windows_choice']['at']*10000000))),300)
        if state=='WAIT':raise release.Wait('manual_launch')
        before=json.loads(state)
        b.check(before['version']==req['previous'] and before['backup'] and abs(time.time()-before['at'])<180,'backup_failed')
        candidate.atomic(saved,candidate.encode(before),True)
        raise release.Wait('manual_update')
    before=json.loads(saved.read_text())
    state=ps(secure+r"""
$post=$true
$status=Get-Content (Join-Path $root 'updates\update_status.json') -Raw|ConvertFrom-Json
if($status.status -eq 'running'){'INSTALLING';exit}
if($status.status -eq 'error'){throw 'update_error'}
if(!$listener.Count){'WAIT';exit}
Require-Runtime
if($listener[0].OwningProcess -eq OLD_PID){'WAIT';exit}
& $exe -B (Join-Path $dir 'sergey_windows_probe.py') manual_post
if($LASTEXITCODE -ne 0){throw 'post'}
""".replace('OLD_PID',str(int(before['pid']))),300)
    if state=='WAIT':
        if time.time()-before['at']>=180:raise release.Wait('manual_refresh')
        raise release.Wait('manual_update')
    if state=='INSTALLING':raise release.Wait('windows_installing')
    after=json.loads(state)
    b.check(before['pid']!=after['pid'] and before['db']==after['db'] and before['backup']
            and before['version']==req['previous'] and after['version']==req['version']
            and re.fullmatch('[a-f0-9]{64}',after['runtime']),'windows_failed')
    result=dict(binding=release.windows_binding(run),runtime=after['runtime'],previous=before['version'],
                version=after['version'],sha256=req['sha256'],package_head=package['head'],
                backup_sha=before['backup'],backup=True,writers=True,restart=True,parity=True,data=True,
                ui=False,success=False,cleanup=False)
    candidate.atomic(finished,candidate.encode(result),True)
    return result
