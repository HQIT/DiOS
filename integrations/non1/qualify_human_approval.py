"""No.N+1 human approval over TCP, existing DiOS identities/E2AG and Worker socket.

Run with installed No.N+1 dependencies; all identities, data and MCP tool are isolated.
No customer login, model or native agent process is exercised.
"""
import asyncio, hashlib, json, os, secrets, socket, sys, time
from pathlib import Path
import httpx, uvicorn
from fastapi import FastAPI, Request, Response
from dataclasses import replace
R=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(R/'integrations/non1/workforce-registry/tests'),str(R/'backend'),str(R/'backend/tests')]
from test_runtime_integration import RuntimeIntegrationTests
from app.runtime.tool_catalog import FileApprovers,FileToolCatalog
from app.runtime.tool_invocations import ToolInvocations
from app.runtime.mcp_tool_transport import McpHttpTransport
from app.runtime.worker_tool_channel import WorkerToolChannel
from app.runtime.tool_channel_client import ToolChannelClient
from app.runtime.database import RuntimeErrorCode
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.store import digest
from dios_workforce.organization import Organization
from dios_workforce.service import create_app

servers=[]
async def serve(app):
 s=socket.socket();s.bind(('127.0.0.1',0));s.listen(128);s.setblocking(False)
 port=s.getsockname()[1]
 server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error',lifespan='off'))
 task=asyncio.create_task(server.serve(sockets=[s]));servers.append((server,task,s))
 for _ in range(100):
  if server.started:return 'http://127.0.0.1:'+str(port)
  if task.done():await task
  await asyncio.sleep(.01)
 raise RuntimeError('HTTP startup failed')

def secret(path,text):path.write_text(text);path.chmod(0o600);return str(path)

async def main(output):
 f=RuntimeIntegrationTests();await f.asyncSetUp();channel=None
 report={'result':'FAIL','boundary':'customer HTTP -> No.N+1 API -> public DiOS HTTP/SDK -> real E2AG -> Worker Unix channel -> MCP HTTP','identity':'existing DiOS FilePrincipals/FileApprovers mechanisms; isolated synthetic human c and employee a','cases':[]}
 try:
  calls=[];mcp=FastAPI()
  @mcp.post('/mcp')
  async def invoke(request:Request):
   body=await request.json();method=body['method']
   if method=='notifications/initialized':return Response(status_code=202)
   if method=='initialize':value={'protocolVersion':'2025-06-18','capabilities':{'tools':{}},'serverInfo':{'name':'isolated-read-only-evidence','version':'1'}}
   elif method=='tools/call':
    calls.append(body['params']);value={'content':[{'type':'text','text':'中文检索证据：人工审批已生效'}]}
   else:raise RuntimeError(method)
   return {'jsonrpc':'2.0','id':body['id'],'result':value}
  mcp_url=await serve(mcp)
  registration=dict(enabled=True,transport='mcp-http',url=mcp_url+'/mcp',name='search',approval_required=True,input_schema={'type':'object'},result_schema={'type':'object'})
  permission=dict(action='repository.search',resource_kind='mcp_tool',resource_id='review/search',resource_version=digest({k:v for k,v in registration.items() if k!='enabled'}),constraint_revision='test-policy')
  registration['permission']=permission
  policy=json.loads(f.policy.path.read_text())
  for values in policy['profiles']['review']['permissions'].values():values.append(permission)
  f.policy.path.write_text(json.dumps(policy));f.directory['principals']['a']['profiles']['review']['permissions'].append(permission);f.save()
  catalog=f.root/'tools.json';catalog.write_text(json.dumps({'version':1,'tools':{'search':registration}}))
  approval_token=secrets.token_urlsafe(32);approvers=f.root/'approvers.json'
  entries={'version':1,'approvers':[dict(enabled=True,subject='subject:c',token_sha256=hashlib.sha256(approval_token.encode()).hexdigest(),scopes=['one'],tools=['search'])]}
  approvers.write_text(json.dumps(entries));approvers.chmod(0o600)
  gate=ToolInvocations(f.console.store,f.policy,FileToolCatalog(catalog),f.console.provider,McpHttpTransport(),FileApprovers(approvers));f.console.tools=gate
  runtime_url=await serve(f.app)
  organization=Organization(f.registry);organization.root('独立人工审批验证组织')
  dep=organization.save_department(dict(name='验证部门',parent_id=None,leader_id=None,active=True,expected_version=0),'customer-reviewer')['id']
  with f.registry.db:f.registry.db.execute('INSERT INTO non1_assignments VALUES (?,?,?,?)',('employee-a',dep,'','worker'))
  app_token=secrets.token_urlsafe(32)
  config=dict(state_dir=str(f.root/'workforce'),organization='独立人工审批验证组织',operators=[dict(id='customer-reviewer',role='admin',token_file=secret(f.root/'customer.token',app_token),runtime_approval=dict(account='human',token_file=secret(f.root/'approval.token',approval_token)))],accounts={'worker':dict(base_url=runtime_url,token_file=secret(f.root/'worker.token',f.tokens['a'])),'human':dict(base_url=runtime_url,token_file=secret(f.root/'human.token',f.tokens['c']))},templates={})
  f.registry.close()
  app_url=await serve(create_app(config));report['transport']='real TCP HTTP and Linux Unix socket; no mocked authentication, approval, policy or tool transport'
  async with httpx.AsyncClient(base_url=app_url+'/api/v1',headers={'Authorization':'Bearer '+app_token},timeout=20,trust_env=False) as client:
   async def api(method,path,body=None,expected=200):
    res=await client.request(method,path,json=body)
    assert res.status_code==expected,(path,res.status_code,res.text)
    return res.json()
   d=await api('POST','/work-items',dict(key='human-approval-live',title='人工工具审批联验',goal='检索受控证据',department_id=dep,work_type='review',sample='first-item',completion='manual'))
   path='/work-items/'+d['work_item']['id'];d=await api('POST',path+'/assign',dict(expected_version=d['work_item']['version'],employee='employee-a'))
   d=await api('POST',path+'/dispatch',dict(expected_version=d['work_item']['version']));row=d['work_item'];run=row['run_id']
   report.update(work_id=row['id'],run_id=run)
   f.directory['principals']['c']['objects'][run]=['run.read','artifact.read','tool.read','tool.approve'];f.save()
   store=f.console.store;await store.register_worker('hil-worker','instance','localhost',os.getpid());attempt=await store.claim('hil-worker','instance')
   binding=(run,attempt['id'],'hil-worker','instance',attempt['epoch']);raw=await store.get(run)
   ctx=WorkAuthorizationContext('one',run,attempt['id'],'hil-worker','instance',attempt['epoch'],attempt['authorization_epoch'],None,raw['input']['work_authorization_ref'])
   await f.verifier(ctx,'execute');await store.report(*binding,1,'preparing');await store.report(*binding,2,'creating_session')
   session='hil-live-session';await f.verifier(replace(ctx,session_id=session),'execute');await store.report(*binding,3,'waiting_model',session_id=session)
   channel=WorkerToolChannel(gate,binding,{'tools':{'search':'search'},'acp_names':{}},os.getuid());await channel.open();await channel.bind_session(session)
   tools=ToolChannelClient(str(channel.directory/'channel.sock'))
   async def pending(key):
    item=await tools.request('request',dict(tool='search',arguments={'query':key},key=key))
    assert item['state']=='awaiting_approval',item
    observed=await api('POST',path+'/approvals/refresh',dict(expected_version=row['version'],invocation_id=item['id']))
    return next(x for x in observed['approvals'] if x['id']==item['id'])
   def body(item,decision='approved'):
    return dict(expected_version=row['version'],round_number=row['round_number'],invocation_version=item['version'],attempt_id=item['attempt_id'],session_id=item['session_id'],arguments_digest=item['arguments_digest'],decision=decision,reason='独立验证审批')
   item=await pending('approved');url=path+'/approvals/'+item['id']+'/decision';payload=body(item)
   for field,value in [('session_id','replaced-session'),('arguments_digest','changed')]:
    await api('POST',url,{**payload,field:value},expected=409)
   assert not calls
   report['cases'].append({'name':'changed session/arguments rejected before decision','result':'PASS'})
   async with httpx.AsyncClient(trust_env=False) as rawhttp:
    denied=await rawhttp.post(runtime_url+'/api/os/runtime/runs/'+run+'/tools/'+item['id']+'/approval',headers={'Authorization':'Bearer '+f.tokens['a'],'X-DiOS-Approver-Token':approval_token},json={'expected_version':item['version'],'decision':'approved','reason':'self'})
    assert denied.status_code in (403,404),(denied.status_code,denied.text)
   report['cases'].append({'name':'employee identity cannot act as independent human','result':'PASS'})
   await api('POST',url,payload)
   result=await tools.request('advance',{'invocation_id':item['id']});assert result['state']=='succeeded',result
   assert len(calls)==1
   replay=await api('POST',url,payload);assert replay['decision_replayed']
   replay_tool=await tools.request('advance',{'invocation_id':item['id']});assert replay_tool['state']=='succeeded' and len(calls)==1
   report['cases'].append({'name':'human approves, Worker executes MCP once, reply replay safe','result':'PASS','invocation_id':item['id'],'approver':'subject:c'})
   item=await pending('denied');await api('POST',path+'/approvals/'+item['id']+'/decision',body(item,'denied'))
   out=await tools.request('advance',{'invocation_id':item['id']})
   assert len(calls)==1 and out['state']=='denied',out
   report['cases'].append({'name':'human rejection prevents tool execution','result':'PASS','invocation_id':item['id'],'outcome':out['state']})
   item=await pending('revoked');await api('POST',path+'/approvals/'+item['id']+'/decision',body(item))
   entries['approvers'][0]['enabled']=False;approvers.write_text(json.dumps(entries))
   try:
    await tools.request('advance',{'invocation_id':item['id']})
   except RuntimeErrorCode as exc:
    if exc.code!='APPROVER_FORBIDDEN':raise
    revoked_code=exc.code
   else:
    raise AssertionError('Expected APPROVER_FORBIDDEN after revocation')
   assert len(calls)==1,calls
   d=await api('POST',path+'/approvals/refresh',dict(expected_version=row['version'],invocation_id=item['id']))
   approved=next(x for x in d['approvals'] if x['id']==item['id'])
   assert approved['approval_state']=='invalidated',approved
   assert d['work_item']['state']=='running' and d['work_item']['decision'] is None
   report['cases'].append({'name':'revoked human approval blocked by E2AG at execution and observed by No.N+1','result':'PASS','invocation_id':item['id'],'outcome':revoked_code})
   report.update(result='PASS',tool_executions=len(calls),work_state=d['work_item']['state'],business_confirmation=None,not_qualified=['customer workflow or named business approver','IdP login (unchanged)','native agent/model process (unchanged)'])
 finally:
  if channel:await channel.close()
  for server,task,sock in reversed(servers):
   server.should_exit=True
   await asyncio.wait_for(task,5);sock.close()
  from dios_workforce.registry import Registry
  f.registry=Registry(f.root/'workforce')
  await f.asyncTearDown()
  output.parent.mkdir(parents=True,exist_ok=True)
  output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
 print(json.dumps(report,ensure_ascii=False))
if __name__=='__main__':
 import argparse
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--output',type=Path,required=True)
 args=parser.parse_args()
 asyncio.run(main(args.output))
