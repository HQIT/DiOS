"""Business-neutral knowledge API; caller identity comes from runtime service."""
from typing import Literal
from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field
from app.runtime.database import RuntimeErrorCode
from app.runtime.objects import validate_ref
from app.services.knowledge_index import IndexJobs
from app.services.knowledge_providers import knowledge_provider


class IndexMessage(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class IndexTarget(IndexMessage):
    source_id: str = Field(min_length=1, max_length=160, pattern=r'\S')
    source_revision: int = Field(ge=1)
    object_ref: dict
    profile_ref: dict[str, str]


class IndexSubmission(IndexMessage):
    target: IndexTarget
    idempotency_key: str = Field(min_length=1, max_length=160, pattern=r'\S')


class IndexCancellation(IndexMessage):
    operation_id: str = Field(min_length=1, max_length=160, pattern=r'\S')
    expected_version: int = Field(ge=1)


class TextPosition(IndexMessage):
    type: Literal['TextPositionSelector']
    start: int = Field(ge=0)
    end: int = Field(ge=1)


class ExcerptRequest(IndexMessage):
    object_ref: dict[str, str | int]
    snapshot_id: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')
    selectors: list[TextPosition] = Field(min_length=1, max_length=20)


class KnowledgeQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=3, ge=1, le=20, strict=True)


class KnowledgeSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=0, strict=True)
    idempotency_key: str = Field(min_length=1, max_length=160)
    state: str = 'active'
    object_ref: dict | None = None
    provenance: dict | None = None
    expires_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)


def register(router, service):
    dependency = Depends(service)

    @router.get('/knowledge/capabilities')
    async def capabilities(s=dependency):
        provider = knowledge_provider(s)
        caps = provider.capabilities()
        if getattr(provider, 'index_backend', None) and s.principal:
            return dict(caps, operations=[*caps['operations'], 'index.submit', 'index.status', 'index.cancel'])
        return caps

    @router.post('/knowledge/index-target')
    async def target(ref: dict, s=dependency):
        jobs = IndexJobs(knowledge_provider(s))
        target = await jobs.resolve(ref)
        async with s.db.transaction(s.scope) as c:
            await jobs.guard(c, target)
            _, _, active = await jobs.backend.head(c, target)
        return dict(target=target, active_generation_id=active)

    @router.post('/knowledge/index-jobs')
    async def submit(body: IndexSubmission, s=dependency):
        return await IndexJobs(knowledge_provider(s)).submit(body.target.model_dump(), body.idempotency_key)

    @router.get('/knowledge/index-jobs/{operation_id}')
    async def status(operation_id: str, s=dependency):
        return await IndexJobs(knowledge_provider(s)).status(operation_id)

    @router.post('/knowledge/index-jobs/{operation_id}/cancel')
    async def cancel(operation_id: str, body: IndexCancellation, s=dependency):
        if body.operation_id != operation_id:
            raise RuntimeErrorCode('INVALID_INDEX_TARGET')
        return await IndexJobs(knowledge_provider(s)).status(operation_id, cancel_version=body.expected_version)

    @router.post('/knowledge/search')
    async def search(body: KnowledgeQuery, s=dependency):
        return await knowledge_provider(s).search(body.query, body.limit)

    @router.post('/knowledge/excerpts')
    async def excerpts(body: ExcerptRequest, s=dependency):
        provider = knowledge_provider(s)
        value, text = await provider.content(validate_ref(body.object_ref))
        if value['descriptor']['digest'] != body.snapshot_id:
            raise RuntimeErrorCode('KNOWLEDGE_VIEW_CHANGED')
        result, size = [], 0
        for selector in body.selectors:
            if not selector.start < selector.end <= len(text):
                raise RuntimeErrorCode('INVALID_KNOWLEDGE_SELECTOR')
            result.append(text[selector.start:selector.end])
            size += len(result[-1].encode())
            if size > 1024 * 1024:
                raise RuntimeErrorCode('KNOWLEDGE_EXCERPTS_TOO_LARGE')
        # Permissions may change after the verified stream was buffered.
        await provider.reader.authorize(value, 'object.read')
        await provider.reader.authorize(value, 'object.download')
        return dict(object_ref=value['ref'], snapshot_id=body.snapshot_id, excerpts=result)

    @router.get('/knowledge/sources/{source_id}')
    async def source(source_id: str, s=dependency):
        return await knowledge_provider(s).source(source_id)

    @router.put('/knowledge/sources/{source_id}')
    async def change(source_id: str, body: KnowledgeSource, s=dependency):
        return await knowledge_provider(s).change(source_id, body.model_dump())
