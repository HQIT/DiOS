"""One pinned, read-through source per committed E2AG tool invocation."""
from array import array
from bisect import bisect_left
from jsonschema import Draft202012Validator

from app.config import settings
from app.runtime.database import RuntimeErrorCode
from app.runtime.store import encoded
from .knowledge_providers import knowledge_provider
from .task_console import TaskConsole


def _record(**fields):
    return dict(type='object', required=list(fields), properties=fields, additionalProperties=False)


_id = dict(type='string', minLength=1, maxLength=160)
_positive = dict(type='integer', minimum=1)
INPUT_SCHEMA = _record(
    query=dict(type='string', maxLength=500, pattern=r'\S'),
    read_mode=dict(const='direct'), source_limit=dict(const=1),
    passages_per_source=dict(type='integer', minimum=1, maximum=20),
    sources=dict(type='array', minItems=1, maxItems=1, items=_record(
        source_id=_id, source_revision=_positive,
        object_ref=_record(kind=dict(enum=['file', 'artifact']), id=_id, version=_positive))))
_validator = Draft202012Validator(INPUT_SCHEMA)


def passages(text, terms, limit):
    """Bounded literal excerpts. Selectors refer to the original decoded object."""
    folded = text.casefold()
    # Case folding can expand one code point (e.g. ß -> ss).
    offsets = None
    if len(folded) != len(text):
        offsets = array('I', (i for i, char in enumerate(text) for _ in char.casefold()))
    hits = []
    for term in set(terms):
        pos = folded.find(term)
        for _ in range(limit):
            if pos < 0:
                break
            end = pos + len(term)
            start = offsets[pos] if offsets is not None else pos
            stop = offsets[end - 1] + 1 if offsets is not None else end
            hits.append((start, stop))
            # Hits already shown in this excerpt must not consume the next slot.
            cursor = bisect_left(offsets, stop + 64) if offsets is not None else stop + 64
            pos = folded.find(term, cursor)
    result = []
    for start, end in sorted(hits):
        if result and end <= result[-1]['selector']['end']:
            continue
        start, end = max(0, start - 64), min(len(text), end + 64)
        result.append(dict(rank=len(result) + 1, text=text[start:end],
                           selector=dict(type='TextPositionSelector', start=start, end=end)))
        if len(result) == limit:
            break
    return result


async def _source(provider, target):
    source = await provider.source(target['source_id'])
    if source['revision'] != target['source_revision'] or source['object_ref'] != target['object_ref']:
        raise RuntimeErrorCode('KNOWLEDGE_VIEW_CHANGED')
    return source


async def _search(provider, arguments, receipt_id):
    target = arguments['sources'][0]
    source = await _source(provider, target)
    value, text = await provider.content(source['object_ref'])
    terms = arguments['query'].casefold().split()
    items = []
    if await provider.rank([(source, value, text)], terms):
        excerpts = passages(text, terms, arguments['passages_per_source'])
        if not excerpts:
            raise RuntimeErrorCode('KNOWLEDGE_LOCATION_UNAVAILABLE')
        items.append(dict(**target, provenance=source['provenance'], descriptor=value['descriptor'],
                          snapshot_id=value['descriptor']['digest'], passages=excerpts))
    # Re-read the binding and both object permissions, even for a miss.
    await _source(provider, target)
    return dict(contract='dios.knowledge/v2', receipt_id=receipt_id, read_mode='direct',
                ranking=provider.ranking, items=items)


async def _provider(gate, item, *, delivery=False):
    principal = await gate.recheck_dispatch(item, delivery=delivery)
    console = TaskConsole(gate.store.db, gate.store.scope, settings.runtime_profiles_dir,
                          gate.provider.root, policy=gate.policy).for_principal(principal)
    return knowledge_provider(console)


async def authorize_delivery(gate, item):
    provider = await _provider(gate, item, delivery=True)
    await _source(provider, item['arguments']['sources'][0])


async def search_dispatched(gate, item):
    try:
        arguments = item['arguments']
        if not _validator.is_valid(arguments):
            raise RuntimeErrorCode('INVALID_KNOWLEDGE_QUERY')
        result = await _search(await _provider(gate, item), arguments, item['id'])
        await gate.recheck_dispatch(item)
        return {'content': [{'type': 'text', 'text': encoded(result).decode()}], 'isError': False}
    except RuntimeErrorCode as exc:
        return {'content': [{'type': 'text', 'text': exc.code}], 'isError': True}
