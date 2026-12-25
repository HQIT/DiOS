"""Authorized direct and indexed retrieval within a committed E2AG tool invocation."""
from array import array
from bisect import bisect_left
from jsonschema import Draft202012Validator

from app.config import settings
from app.runtime.database import RuntimeErrorCode
from app.runtime.store import encoded
from app.runtime.tool_receipts import MAX_OUTPUT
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
# Without sources, the immutable input of the current Run is the whole scope.
INDEXED_SCHEMA = dict(_record(
    query=INPUT_SCHEMA['properties']['query'], read_mode=dict(const='indexed'),
    source_limit=dict(type='integer', minimum=1, maximum=8),
    passages_per_source=INPUT_SCHEMA['properties']['passages_per_source'],
    sources=dict(type='array', minItems=1, maxItems=8, uniqueItems=True, items=_record(
        **INPUT_SCHEMA['properties']['sources']['items']['properties'], generation_id=_id))),
    required=['query', 'read_mode', 'passages_per_source'],
    dependentRequired=dict(sources=['source_limit'], source_limit=['sources']))
# Register only these fields for agents that search the whole authorized Run.
RUN_SCOPE_SCHEMA = _record(
    query=INDEXED_SCHEMA['properties']['query'], read_mode=dict(type='string', enum=['indexed']),
    passages_per_source=INDEXED_SCHEMA['properties']['passages_per_source'])
RUN_SCOPE_SCHEMA['description'] = (
    '一次检索当前任务全部已授权资料。items 按命中资料返回，passages 是原文片段。'
    '证据充分时直接作答并注明出处。证据不足时说明哪些内容未找到，不推断缺失信息。')
RUN_SCOPE_SCHEMA['properties']['query'] = dict(
    RUN_SCOPE_SCHEMA['properties']['query'], pattern=r'^[\s\S]*\S[\s\S]*$',
    description='输入原文可能包含的完整关键词或短语，多个词用空格分开，按字面匹配。不支持查询语法、引号或资料编号筛选。')
_indexed = Draft202012Validator(INDEXED_SCHEMA)
_scope = Draft202012Validator({key: value for key, value in INDEXED_SCHEMA['properties']['sources'].items()
                               if key != 'maxItems'})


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
    provider = knowledge_provider(console)
    refs = None
    if getattr(provider, 'indexed', None) and item['permission']['action'] != 'knowledge.index.build':
        args = item['arguments']
        if not _indexed.is_valid(args) or 'sources' in args and args['source_limit'] != len(args['sources']):
            raise RuntimeErrorCode('INVALID_KNOWLEDGE_QUERY')
        # A tool can narrow the immutable task input, never expand it with model-supplied IDs.
        run = await console.authorize(item['run_id'], 'run.read')
        payload = run['input'].get('payload')
        sample = payload.get('sample') if isinstance(payload, dict) else None
        allowed = sample.get('knowledge_sources') if isinstance(sample, dict) else None
        if item['permission']['action'] != 'knowledge.search' or not _scope.is_valid(allowed) or any(ref not in allowed for ref in args.get('sources', ())):
            raise RuntimeErrorCode('KNOWLEDGE_SCOPE_DENIED')
        refs = args.get('sources', allowed)
    return provider, refs


async def authorize_delivery(gate, item):
    provider, refs = await _provider(gate, item, delivery=True)
    if item['permission']['action'] == 'knowledge.index.build':
        await provider.publish(gate, item)
    elif refs is not None:
        for ref in refs:
            await provider.pinned(ref)
    else:
        await _source(provider, item['arguments']['sources'][0])


async def search_dispatched(gate, item):
    try:
        arguments = item['arguments']
        provider, refs = await _provider(gate, item)
        if item['permission']['action'] == 'knowledge.index.build':
            if not getattr(provider, 'index_backend', None):
                raise RuntimeErrorCode('KNOWLEDGE_INDEX_UNAVAILABLE')
            result = await provider.build(gate, item)
        elif refs is not None:
            result = await provider.indexed(dict(arguments, sources=refs), item['id'])
        elif _validator.is_valid(arguments):
            result = await _search(provider, arguments, item['id'])
        else:
            raise RuntimeErrorCode('INVALID_KNOWLEDGE_QUERY')
        response = {'content': [{'type': 'text', 'text': encoded(result).decode()}], 'isError': False}
        if len(encoded(response)) > MAX_OUTPUT:
            raise RuntimeErrorCode('TOOL_RESULT_TOO_LARGE')
        await gate.recheck_dispatch(item)
        return response
    except RuntimeErrorCode as exc:
        return {'content': [{'type': 'text', 'text': exc.code}], 'isError': True}
