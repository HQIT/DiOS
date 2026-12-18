"""Scoped principal lifecycle API. No caller-supplied catalog or permission changes."""
import asyncio
from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from app.runtime.database import RuntimeErrorCode
from app.runtime.principals import FilePrincipals
from app.runtime.principal_updates import projection, update
from app.runtime.store import digest, identifier

class Enabled(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    expected_revision: int=Field(ge=1)
    enabled: bool
    expected_scope: str=Field(min_length=1,max_length=160)
    expected_issuer: str=Field(min_length=1,max_length=160)
    idempotency_key: str=Field(min_length=1,max_length=160)

async def authorize(s,request,target,action):
    identifier(target)
    # Management is an explicit grant to an authenticated principal, not the bootstrap operator token.
    auth=request.headers.get('authorization','')
    if not auth.lower().startswith('bearer ') or s.principal is None:raise RuntimeErrorCode('AUTH_ACTION_DENIED')
    provider=await asyncio.to_thread(s.identity_provider)
    if not isinstance(provider,FilePrincipals):raise RuntimeErrorCode('AUTH_PROVIDER_UNAVAILABLE')
    current=await asyncio.to_thread(provider.authenticate,auth[7:].strip(),s.scope)
    if current!=s.principal:raise RuntimeErrorCode('AUTH_PRINCIPAL_REVOKED')
    row=await asyncio.to_thread(provider.current,current)
    if action not in row.get('principal_management',{}).get(target,[]):raise RuntimeErrorCode('AUTH_ACTION_DENIED')
    return provider

def register(router,service):
    @router.get('/principals/{id}')
    async def read(id:str,request:Request,s=Depends(service)):
        provider=await authorize(s,request,id,'principal.read')
        return await asyncio.to_thread(projection,provider.path,id,s.scope)

    @router.put('/principals/{id}/enabled')
    async def enabled(id:str,value:Enabled,request:Request,s=Depends(service)):
        provider=await authorize(s,request,id,'principal.set_enabled')
        async def recheck():
            current=await authorize(s,request,id,'principal.set_enabled')
            if current.path!=provider.path:raise RuntimeErrorCode('AUTH_PROVIDER_UNAVAILABLE')
            document=await asyncio.to_thread(current.document)
            if s.scope!=value.expected_scope or document['issuer']!=value.expected_issuer:raise RuntimeErrorCode('AUTH_PRINCIPAL_MISMATCH')
        await recheck()
        body=dict(principal_id=id,**value.model_dump(exclude={'idempotency_key'}))
        administration=dict(actor=s.principal['id'],key=value.idempotency_key,request=body,request_digest=digest(body))
        return await update(s.store,provider.path,id,value.expected_revision,{'enabled':value.enabled},authorize=recheck,administration=administration)
