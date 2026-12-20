"""Private stdio terminal for a single Codex turn. No host paths in the tool protocol."""
import json
import re
import subprocess
import sys

DOCKER='/opt/homebrew/bin/docker'
TOOL={'name':'terminal','description':'Run bash in your writable isolated Linux development workspace /work. Files persist across calls. Python, pytest, git, rg, Chromium, playwright.sync_api, node available. Use heredocs to write files and run tests.',
      'inputSchema':{'type':'object','properties':{'command':{'type':'string'}},'required':['command'],'additionalProperties':False}}


def execute(container,cmd):
    if not re.fullmatch(r'[0-9a-f]{64}',container) or not isinstance(cmd,str):
        raise ValueError()
    result=subprocess.run([DOCKER,'--context','colima','exec','-i',container,'timeout','600','bash','-s'],
                          input=cmd.encode(),capture_output=True,timeout=615)
    text=(result.stdout+result.stderr).decode(errors='replace')
    if len(text)>40000:text=text[:20000]+'\n[truncated]\n'+text[-20000:]
    return {'content':[{'type':'text','text':f'Exit {result.returncode}\n{text}'}],'isError':bool(result.returncode)}


def dispatch(request,container):
    method=request['method']
    params=request.get('params',{})
    if method=='initialize':
        return dict(protocolVersion=params['protocolVersion'],capabilities={'tools':{}},serverInfo={'name':'workshop','version':'1'})
    if method=='tools/list':return {'tools':[TOOL]}
    if method=='tools/call' and params['name']=='terminal':return execute(container,params['arguments']['command'])
    if method=='ping':return {}
    if method=='resources/list':return {'resources':[]}
    if method=='resources/templates/list':return {'resourceTemplates':[]}
    raise ValueError()


if __name__=='__main__':
    for line in sys.stdin:
        req=json.loads(line)
        if 'id' not in req:continue
        response={'jsonrpc':'2.0','id':req['id']}
        try:response['result']=dispatch(req,sys.argv[1])
        except Exception:response['error']={'code':-32603,'message':'Development terminal unavailable'}
        print(json.dumps(response),flush=True)
