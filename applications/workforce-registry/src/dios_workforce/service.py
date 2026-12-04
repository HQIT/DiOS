"""Independent authenticated No.N1 API. DiOS accessed only via SDK/admin CLI."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import time
from fastapi import APIRouter, FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from dios_sdk import WorkloadError
from .cli import Client, Admin, load
from .registry import Registry, RegistryError, check, encoded, principal, validate
from .organization import Organization

class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
class Department(Strict):
    name: str=Field(min_length=1,max_length=120)
    parent_id: str|None=None
    leader_id: str|None=None
    active: bool=True
    expected_version: int=Field(default=0,ge=0)
class Member(Strict):
    name: str=Field(min_length=1,max_length=120)
    department_id: str
    active: bool=True
    expected_version: int=Field(default=0,ge=0)
class Employee(Strict):
    key: str=Field(min_length=1,max_length=120,pattern=r"^[a-zA-Z0-9._-]+$")
    name: str=Field(min_length=1,max_length=120)
    department_id: str
    owner_id: str
    template: str
    account: str
class Version(Strict):
    expected_version: int=Field(ge=1)
class Run(Strict):
    work_type: str
    sample: str
    goal: str=Field(min_length=1,max_length=4000)
    key: str=Field(min_length=1,max_length=120,pattern=r'^[a-zA-Z0-9._-]+$')


def create_app(config, *, client_factory=Client, admin_factory=Admin):
    app=FastAPI(title='No.N1', docs_url=None, redoc_url=None, openapi_url=None)
    router=APIRouter()
    lock=asyncio.Lock()
    operators=config['operators']
    check(operators and all(x['role'] in ('admin','reader') for x in operators),'INVALID_OPERATORS')
    for operator in operators:
        check(len(load(operator['token_file'],private=True).strip())>=32,'OPERATOR_TOKEN_TOO_SHORT')

    @app.middleware('http')
    async def boundary(request,call_next):
        if request.method not in ('GET','HEAD'):
            origin=request.headers.get('origin')
            if origin and origin not in config.get('allowed_origins',[]):
                return JSONResponse({'error':'ORIGIN_DENIED'},status_code=403)
            if request.headers.get('content-type','').split(';')[0] != 'application/json':
                return JSONResponse({'error':'JSON_REQUIRED'},status_code=415)
            data=bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data)>65536:return JSONResponse({'error':'BODY_TOO_LARGE'},status_code=413)
            request._body=bytes(data)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        return response

    async def actor(request:Request):
        auth=request.headers.get('authorization','')
        supplied=auth[7:] if auth.startswith('Bearer ') else ''
        for operator in operators:
            expected=load(operator['token_file'],private=True).decode().strip()
            if supplied and hmac.compare_digest(hashlib.sha256(supplied.encode()).digest(),hashlib.sha256(expected.encode()).digest()):
                if request.method!='GET' and operator['role']!='admin':raise HTTPException(403,'ADMIN_REQUIRED')
                return operator['id']
        raise HTTPException(401,'AUTHENTICATION_REQUIRED')

    @app.exception_handler(RegistryError)
    async def invalid(request,exc):return JSONResponse({'error':str(exc)},status_code=409)
    @app.exception_handler(WorkloadError)
    async def upstream(request,exc):return JSONResponse({'error':exc.code},status_code=502)
    @app.exception_handler(TimeoutError)
    async def timeout(request,exc):return JSONResponse({'error':'UPSTREAM_UNCONFIRMED'},status_code=503)
    @app.exception_handler(OSError)
    async def unavailable(request,exc):return JSONResponse({'error':'SERVICE_UNAVAILABLE'},status_code=503)

    @asynccontextmanager
    async def state():
        async with lock:
            r=Registry(config['state_dir'])
            try:yield r,Organization(r)
            finally:r.close()

    def client(account):
        check(account in config['accounts'],'ACCOUNT_NOT_AVAILABLE')
        return client_factory(config['accounts'][account])

    @router.get('/state')
    async def snapshot(who=Depends(actor)):
        async with state() as (r,o):
            used={x['account'] for x in o.rows('assignments')}
            return dict(organization=config['organization'],actor=who,
                role=next(x['role'] for x in operators if x['id']==who),
                departments=o.rows('departments'),members=o.rows('members'),employees=o.employees(),
                templates=[dict(id=k,name=v['name'],role=v['role']) for k,v in config['templates'].items()],
                accounts=[k for k in config['accounts'] if k not in used],
                work=o.work(),work_total=o.db.execute('SELECT count(*) FROM non1_requests').fetchone()[0])

    @router.post('/departments')
    async def department(value:Department,who=Depends(actor)):
        async with state() as (_,o):return o.save_department(value.model_dump(),who)
    @router.put('/departments/{id}')
    async def department_update(id:str,value:Department,who=Depends(actor)):
        async with state() as (_,o):return o.save_department(value.model_dump(),who,id)
    @router.post('/members')
    async def member(value:Member,who=Depends(actor)):
        async with state() as (_,o):return o.save_member(value.model_dump(),who)
    @router.put('/members/{id}')
    async def member_update(id:str,value:Member,who=Depends(actor)):
        async with state() as (_,o):return o.save_member(value.model_dump(),who,id)

    @router.post('/employees')
    async def employee(value:Employee,who=Depends(actor)):
        async with state() as (r,o):
            o.active('departments',value.department_id);o.active('members',value.owner_id)
            check(value.template in config['templates'],'TEMPLATE_NOT_FOUND')
            identity=principal(await client(value.account).identity())
            template=config['templates'][value.template]
            tid=value.template+'-'+hashlib.sha256(encoded(template).encode()).hexdigest()[:12]
            id='employee-'+hashlib.sha256(value.key.encode()).hexdigest()[:32]
            definition=dict(template,name=value.name,owner=value.owner_id,audience=value.department_id)
            previous=r.db.execute('SELECT * FROM employees WHERE id=?',(id,)).fetchone()
            if previous:
                check(json.loads(previous['identity'])==identity and r.revision(id,1)==definition,'IDEMPOTENCY_CONFLICT')
                assigned=r.db.execute('SELECT * FROM non1_assignments WHERE employee=?',(id,)).fetchone()
                if assigned:
                    check(assigned['account']==value.account and assigned['department_id']==value.department_id and assigned['owner_id']==value.owner_id,'IDEMPOTENCY_CONFLICT')
                    return dict(r.get(id),assignment=dict(assigned))
            else:
                check(not r.db.execute('SELECT 1 FROM non1_assignments WHERE account=?',(value.account,)).fetchone(),'ACCOUNT_ALREADY_ASSIGNED')
                r.template(tid,1,template)
                r.revise(id,tid,1,dict(name=value.name,owner=value.owner_id,audience=value.department_id),expected_version=0,identity=identity)
            # A retry with the same key repairs a crash between registry creation and organization linkage.
            with r.db:
                r.db.execute('INSERT INTO non1_assignments VALUES (?,?,?,?)',(id,value.department_id,value.owner_id,value.account))
                o.audit(who,'employee.created',id,value.model_dump())
            return dict(r.get(id),assignment=o.assignment(id))

    @router.get('/employees/{id}')
    async def employee_detail(id:str,who=Depends(actor)):
        async with state() as (r,o):
            o.assignment(id)
            return dict(r.history(id),requests=[dict(x) for x in r.db.execute('SELECT * FROM non1_requests WHERE employee=? ORDER BY rowid',(id,))])

    @router.get('/employees/{id}/inputs')
    async def inputs(id:str,who=Depends(actor)):
        async with state() as (_,o):
            c=client(o.eligible(id)['account'])
            return await c.inputs()

    @router.post('/employees/{id}/trial')
    async def trial(id:str,value:Run,who=Depends(actor)):
        async with state() as (r,o):
            a=o.eligible(id);row=r.get(id);check(row['state'] in ('draft','active'),'EMPLOYEE_NOT_ACTIVE')
            c=client(a['account']);definition=r.revision(id,row['draft'])
            await validate(definition,c,json.loads(row['identity']))
            check(value.work_type in definition['bindings'],'WORK_TYPE_UNAVAILABLE')
            payload=value.model_dump();key='trial:'+id+':'+value.key
            old=r.db.execute('SELECT * FROM non1_requests WHERE key=?',(key,)).fetchone()
            if old:
                check(old['request']==encoded(payload) and old['revision']==row['draft'],'IDEMPOTENCY_CONFLICT')
                if old['run_id']:return dict(old)
            else:
                with r.db:
                    r.db.execute('INSERT INTO non1_requests(key,employee,revision,kind,request) VALUES (?,?,?,?,?)',(key,id,row['draft'],'trial',encoded(payload)))
                    o.audit(who,'trial.requested',id,dict(key=key,revision=row['draft']))
            binding=definition['bindings'][value.work_type]
            run=await c.submit(profile_id=binding['profile_id'],sample_id=value.sample,goal=value.goal,
                idempotency_key='trial-'+hashlib.sha256(key.encode()).hexdigest(),expected_profile_digest=binding['profile_digest'])
            with r.db:r.db.execute('UPDATE non1_requests SET run_id=? WHERE key=?',(run['id'],key))
            return dict(run_id=run['id'],key=key)

    async def observe(r,o,id,run_id):
        a=o.assignment(id)
        linked=r.db.execute('SELECT 1 FROM non1_requests WHERE employee=? AND run_id=?',(id,run_id)).fetchone()
        check(linked,'RUN_NOT_LINKED')
        c=client(a['account']);detail=await c.get(run_id)
        if detail['state']=='succeeded':
            artifacts=detail.get('artifacts',[])
            check(any(x['kind']=='result' for x in artifacts),'RESULT_REQUIRED')
            for artifact in artifacts:
                content=await c.artifact(run_id,artifact['id'])
                if artifact['kind']=='result':
                    try:detail['verified_result']=json.loads(content.decode('utf-8'))
                    except (ValueError,UnicodeError):raise RegistryError('RESULT_FORMAT_INVALID')
        with r.db:r.db.execute('UPDATE non1_requests SET observation=?,observed_at=? WHERE employee=? AND run_id=?',(encoded(detail),time.time(),id,run_id))
        return detail

    @router.get('/employees/{id}/runs/{run_id}')
    async def observed(id:str,run_id:str,who=Depends(actor)):
        async with state() as (r,o):return await observe(r,o,id,run_id)

    @router.post('/employees/{id}/publish')
    async def publish(id:str,value:Version,who=Depends(actor)):
        async with state() as (r,o):
            a=o.eligible(id);row=r.get(id)
            check(row['version']==value.expected_version,'EMPLOYEE_VERSION_CONFLICT')
            trials=r.db.execute("SELECT run_id FROM non1_requests WHERE employee=? AND revision=? AND kind='trial' ORDER BY rowid DESC",(id,row['draft'])).fetchall()
            check(trials and trials[0]['run_id'],'SUCCESSFUL_TRIAL_REQUIRED')
            detail=await observe(r,o,id,trials[0]['run_id'])
            check(detail['state']=='succeeded','SUCCESSFUL_TRIAL_REQUIRED')
            result=await r.publish(id,client(a['account']),expected_version=value.expected_version)
            with r.db:o.audit(who,'employee.published',id,dict(revision=result['active']))
            return result

    @router.post('/employees/{id}/submit')
    async def submit(id:str,value:Run,who=Depends(actor)):
        async with state() as (r,o):
            a=o.eligible(id)
            result=await r.submit(id,value.work_type,value.sample,value.goal,value.key,client(a['account']))
            key='work:'+id+':'+value.key
            with r.db:
                r.db.execute('INSERT OR IGNORE INTO non1_requests(key,employee,revision,kind,request,run_id) VALUES (?,?,?,?,?,?)',
                    (key,id,result['revision'],'work',encoded(value.model_dump()),result['run_id']))
                o.audit(who,'work.submitted',id,dict(run_id=result['run_id']))
            return result

    @router.post('/employees/{id}/disable')
    async def disable(id:str,value:Version,who=Depends(actor)):
        async with state() as (r,o):
            o.assignment(id);identity=json.loads(r.get(id)['identity'])
            result=await r.disable(id,admin_factory(config['admin'],identity['scope'],r),expected_version=value.expected_version)
            with r.db:o.audit(who,'employee.disabled',id,dict(version=result['version']))
            return result
    app.include_router(router,prefix="/api/v1")
    app.include_router(router,prefix="/api/non1",include_in_schema=False)
    return app


def main():
    import uvicorn
    parser=argparse.ArgumentParser(description='No.N1 independent organization and workforce API')
    parser.add_argument('--config',required=True);parser.add_argument('--port',type=int,default=13593)
    args=parser.parse_args()
    config=json.loads(load(args.config,private=True))
    uvicorn.run(create_app(config),host='127.0.0.1',port=args.port,access_log=False)

if __name__=='__main__':main()
