"""Isolated local No.N1 + DiOS Worker qualification environment; synthetic input only."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import time
import uvicorn
from fastapi import FastAPI
from app.config import settings
from app.api.os import runtime_tasks,application_contracts
from app.middleware.access_token import AccessTokenMiddleware
from app.runtime.database import Database
from app.runtime.docker_adapter import DockerRuntimeAdapter
from app.runtime.worker import Worker,read_profile
from app.runtime.work_policy import FileWorkPolicy
from app.runtime.work_authorizations import WorkAuthorizationVerifier
from app.services.task_console import TaskConsole
from dios_workforce.service import create_app

ROOT=Path(__file__).resolve().parents[1]
def write(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2));path.chmod(0o600)
def token(path):
    path.write_text(secrets.token_urlsafe(32));path.chmod(0o600)

async def main():
    parser=argparse.ArgumentParser();parser.add_argument('--state-dir',required=True);parser.add_argument('--image',required=True)
    args=parser.parse_args();root=Path(args.state_dir).resolve();root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.stat().st_mode & 0o077:raise ValueError('Private state directory required')
    config_path=root/'non1.json'
    db_url='sqlite+aiosqlite:///'+str(root/'runtime.sqlite');scope='non1-development'
    if not config_path.exists():
        profiles=root/'profiles';profiles.mkdir()
        catalog=json.loads((ROOT/'examples/runtime/review-inputs.json').read_text());catalog['requires_e2ag']=True
        write(root/'inputs.json',catalog)
        code="import json,time,uuid; s=str(uuid.uuid4()); print(json.dumps(dict(type='session',session_id=s)),flush=True); print(json.dumps(dict(type='output',text='Processing registered synthetic input')),flush=True); time.sleep(1); print(json.dumps(dict(type='result',session_id=s,result=dict(summary='No.N1 governed execution completed',evidence=['fixture:registered-input']))),flush=True)"
        profile=dict(id='review',bridge='jsonl-v1',governance={'mode':'e2ag'},console=dict(enabled=True,input_kind='inline-static-review',input_catalog=str(root/'inputs.json'),name='受控执行验证',implementation='deterministic-process',synthetic=True),launch=dict(image=args.image,command=['python','-c',code]))
        write(profiles/'review.json',profile);_,spec=read_profile(profiles/'review.json')
        permissions=[dict(action='runtime.'+a,resource_kind='runtime_profile',resource_id='review',resource_version=spec.fingerprint(),constraint_revision='non1-development-v1') for a in ('execute','accept_result')]
        now=time.time();identities=dict(version=1,issuer='non1:development',audience='dios-runtime',principals={});accounts={}
        for n in range(1,7):
            id='employee-account-'+str(n);file=root/(id+'.token');token(file)
            identities['principals'][id]=dict(subject='employee:'+str(n),actor='service:'+str(n),scope=scope,enabled=True,revision=1,expires_at=now+7*86400,
                tokens=[dict(sha256=hashlib.sha256(file.read_bytes()).hexdigest(),enabled=True,not_before=now-10,expires_at=now+7*86400)],
                profiles={'review':dict(actions=['run.submit','run.read','artifact.read','run.cancel','tool.read'],permissions=permissions)},objects={})
            accounts[id]=dict(base_url='http://127.0.0.1:13594',token_file=str(file))
        write(root/'principals.json',identities)
        write(root/'policy.json',dict(version=1,policy_id='non1-development-v1',subject='non1:operator',actor='non1:service',identity_catalog=str(root/'principals.json'),profiles={'review':dict(profile_digest=spec.fingerprint(),secret_refs=[],work_ttl_seconds=86400,permissions={layer:permissions for layer in ('caller','service','workload','resource')})}))
        token(root/'operator.token');token(root/'runtime-operator.token')
        definition=dict(name='通用执行验证',role='技术支持',responsibilities='处理登记输入并提供可核验成果（确定性进程，无模型调用）',owner='unassigned',audience='unassigned',capability_refs=['review'],knowledge_refs=[],bindings={'review':dict(profile_id='review',profile_digest=spec.fingerprint(),requires={'e2ag-work':'>=1,<2'})})
        write(config_path,dict(organization='No.N1 本地验证组织',state_dir=str(root/'platform'),allowed_origins=['http://localhost:13592','http://127.0.0.1:13592'],operators=[dict(id='local-admin',role='admin',token_file=str(root/'operator.token'))],templates={'technical-support':definition},accounts=accounts,admin=dict(command=[sys.executable,'-m','app.runtime.cli','--database-url',db_url],catalog=str(root/'principals.json'))))
    config=json.loads(config_path.read_text())
    settings.runtime_console_enabled=True;settings.access_token=(root/'runtime-operator.token').read_text()
    db=Database(db_url);await db.migrate()
    policy=FileWorkPolicy(root/'policy.json');console=TaskConsole(db,scope,root/'profiles',root/'objects',policy=policy)
    runtime=FastAPI();runtime.include_router(runtime_tasks.router,prefix='/api/os');runtime.include_router(application_contracts.router,prefix='/api/os');runtime.state.runtime_console=console;runtime.add_middleware(AccessTokenMiddleware)
    _,spec=read_profile(root/'profiles/review.json');adapter=DockerRuntimeAdapter(scope)
    worker=Worker(console.store,adapter,'review',spec,console.provider,authorization_verifier=WorkAuthorizationVerifier(console.store,policy),poll_interval=.1)
    async def work():
        while True:
            await worker.once();await asyncio.sleep(.5)
    servers=[uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,access_log=False)) for app,port in [(runtime,13594),(create_app(config),13593)]]
    task=asyncio.create_task(work())
    print('No.N1 API: http://127.0.0.1:13593; DiOS API: http://127.0.0.1:13594',flush=True)
    print('Credential file: '+str(root/'operator.token'),flush=True)
    try:await asyncio.gather(*(server.serve() for server in servers))
    finally:
        task.cancel()
        try:await task
        except asyncio.CancelledError:pass
        adapter.client.close();await db.close()

if __name__=='__main__':asyncio.run(main())
