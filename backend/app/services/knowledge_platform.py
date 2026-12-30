"""Optional in-process Knowledge Platform SDK. DiOS owns only reservations and proofs."""
import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import select

from app.config import settings
from app.runtime.database import RuntimeErrorCode
from app.runtime.knowledge_index_schema import proofs, slots
from app.runtime.store import digest
from .knowledge import ObjectKnowledgeProvider
from .knowledge_index import IndexJobs, binding, require

MAX_PASSAGES = 160  # Existing per-call ceiling: 8 explicit sources x 20 passages.


class PlatformProvider(ObjectKnowledgeProvider):
    provider_id = 'knowledge-platform-v1'
    ranking = 'fts5-trigram-literal-terms-v1'

    def __init__(self, console):
        super().__init__(console)
        self.index_backend = self
        require(settings.runtime_knowledge_index_dir and settings.runtime_knowledge_index_profile,
                'KNOWLEDGE_INDEX_UNAVAILABLE')
        self.path = Path(settings.runtime_knowledge_index_dir) / (digest(self.scope) + '.db')

    def capabilities(self):
        return dict(super().capabilities(), index='pinned-generation', content_cache=True,
                    operations=['source.replace', 'source.delete', 'search.scoped'])

    async def search(self, query, limit=3):
        raise RuntimeErrorCode('WORK_AUTHORIZATION_REQUIRED')

    async def resolve(self, ref):
        rows, now = await self.snapshot()
        matches = [r for r in rows if r['object_ref'] == ref and r['state'] == 'active'
                   and (r['expires_at'] is None or r['expires_at'] > now)]
        require(len(matches) == 1, 'KNOWLEDGE_INDEX_UNAVAILABLE')
        view = next((r['view'] for r in await self.console._registrations(action='run.read')
                     if r['view']['id'] == settings.runtime_knowledge_index_profile), None)
        require(view, 'KNOWLEDGE_INDEX_UNAVAILABLE')
        row = matches[0]
        return dict(source_id=row['id'], source_revision=row['revision'], object_ref=ref,
                    profile_ref=dict(id=view['id'], version=view['profile_digest']))

    def slot(self, target):
        return slots.c.scope == self.scope, slots.c.target == digest(target)

    async def reserve(self, c, target, ticket):
        row = (await c.execute(select(slots).where(*self.slot(target)).with_for_update())).first()
        if row:
            await c.execute(slots.update().where(*self.slot(target)).values(ticket=ticket, expected=row.active))
        else:
            await c.execute(slots.insert().values(scope=self.scope, target=digest(target), ticket=ticket))

    async def head(self, c, target):
        row = (await c.execute(select(slots).where(*self.slot(target)).with_for_update())).first()
        return (row.ticket, row.expected, row.active) if row else (None, None, None)

    async def verification(self, c, reference):
        return await c.scalar(select(proofs.c.proof).where(
            proofs.c.scope == self.scope, proofs.c.invocation == reference))

    async def activate(self, c, target, generation):
        slot = slots.c
        changed = await c.execute(slots.update().where(*self.slot(target),
            slot.active.is_not_distinct_from(slot.expected)).values(active=generation))
        require(changed.rowcount == 1, 'VERSION_CONFLICT')

    def _candidate(self, target, sha, *, invocation=None, text=None, generation=None, query=None, limit=1):
        from knowledge_platform.offline import OfflineStore
        from knowledge_platform.fts5_provider import Fts5Provider, PROFILE
        # Keep the public execution profile intact. Pin the SDK artifact to its adapter revision too.
        profile = dict(id=PROFILE['id'], version=digest([target['profile_ref'], PROFILE]))
        target = dict(target, profile_ref=profile)
        principal = digest([self.scope, self.console.principal['issuer'], self.console.principal['id']])

        def grant(actor, action, requested, candidate):
            if actor == principal and requested == target:
                if action == 'search' and candidate == generation:
                    return sha
                if invocation and action in ('build', 'status'):
                    return sha

        with closing(sqlite3.connect(self.path)) as db:
            store = OfflineStore(db, {(profile['id'], profile['version']): Fts5Provider()}, grant)
            if invocation:
                job = store.submit(principal, dict(target=target, idempotency_key=invocation))
                job = store.run(principal, job['job_id'], lambda ref: text.encode())
                require(job['state'] == 'ready', 'KNOWLEDGE_BUILD_FAILED')
                generation = job['generation_id']
                query = text.strip().split(maxsplit=1)[0][:32]
            result = store.search(principal, dict(target=target, generation_id=generation,
                                                   query=query, limit=limit))
            if invocation:
                require(result['passages'], 'INVALID_INDEX_VERIFICATION')
            return result

    async def candidate(self, *args, **kwargs):
        try:
            return await asyncio.to_thread(self._candidate, *args, **kwargs)
        except RuntimeErrorCode:
            raise
        except (ImportError, sqlite3.Error, OSError, ValueError, KeyError, AttributeError) as exc:
            raise RuntimeErrorCode('KNOWLEDGE_INDEX_UNAVAILABLE') from exc

    async def build(self, gate, item):
        jobs = IndexJobs(self)
        run = await self.console.authorize(item['run_id'], 'run.read')
        request = binding(run, self.console.principal)
        target = request['target']
        require(item['arguments'] == {'target': target}, 'TOOL_BINDING_CHANGED')
        async with self.db.transaction(self.scope) as c:
            await jobs.guard(c, target)
            require((await self.head(c, target))[0] == request['ticket'])
        value, text = await self.content(target['object_ref'])
        checksum = value['descriptor']['digest']
        result = await self.candidate(target, checksum.removeprefix('sha256:'),
                                      invocation=item['id'], text=text)
        proof = dict(target=target, digest=checksum, attempt_id=item['attempt_id'], invocation_id=item['id'],
                     generation_id=result['generation_id'], complete=True, queryable=True)
        await gate.recheck_dispatch(item)
        async with self.db.transaction(self.scope) as c:
            await jobs.guard(c, target)
            await c.execute(proofs.insert().values(scope=self.scope, invocation=item['id'], proof=proof))
        return dict(generation_id=result['generation_id'])

    async def publish(self, gate, item):
        async with self.db.transaction(self.scope) as c:
            proof = await self.verification(c, item['id'])
            run = await self.console.store._run(c, item['run_id'])
        require(proof, 'INVALID_INDEX_VERIFICATION')
        await IndexJobs(self).publish_verified(gate, item['run_id'], run['version'], item['id'],
                                                proof['generation_id'], item['id'])

    async def pinned(self, ref):
        if ref['source_id'].startswith('library:'):
            from .published_library import published
            return await published(self, ref)
        target = await IndexJobs(self).resolve(ref['object_ref'], for_search=True)
        require(all(target[k] == ref[k] for k in ('source_id', 'source_revision')))
        async with self.db.transaction(self.scope) as c:
            await IndexJobs(self).guard(c, target)
            require((await self.head(c, target))[2] == ref['generation_id'])
        return target

    async def indexed(self, args, receipt):
        targets = [await self.pinned(ref) for ref in args['sources']]
        items, total = [], 0
        for target, ref in zip(targets, args['sources']):
            if ref['source_id'].startswith('library:'):
                from .published_library import published
                item = await published(self, ref, args)
                total += len(item['passages'])
                require(total <= MAX_PASSAGES, 'TOOL_RESULT_TOO_LARGE')
                if item['passages']:
                    items.append(item)
                continue
            source = await self.source(ref['source_id'])
            value = await self.reader.get(ref['object_ref'])
            checksum = value['descriptor']['digest']
            result = await self.candidate(target, checksum.removeprefix('sha256:'),
                query=args['query'], limit=args['passages_per_source'], generation=ref['generation_id'])
            total += len(result['passages'])
            require(total <= MAX_PASSAGES, 'TOOL_RESULT_TOO_LARGE')
            if result['passages']:
                items.append(dict(**ref, descriptor=value['descriptor'], provenance=source['provenance'],
                                  snapshot_id=checksum, passages=result['passages']))
        for ref in args['sources']:
            await self.pinned(ref)
        return dict(contract='dios.knowledge/v2', read_mode='indexed', receipt_id=receipt,
                    ranking=self.ranking, items=items)
