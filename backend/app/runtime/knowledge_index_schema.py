"""Versioned reservations and proof records for managed index publication."""
from hashlib import sha256
from pathlib import Path

from sqlalchemy import Column, Integer, JSON, MetaData, String, Table, inspect, select

metadata = MetaData()
slots = Table('runtime_knowledge_index_slots', metadata,
    Column('scope', String(160), primary_key=True), Column('target', String(64), primary_key=True),
    Column('ticket', String(64)), Column('expected', String(64)), Column('active', String(64)))
proofs = Table('runtime_knowledge_index_proofs', metadata,
    Column('scope', String(160), primary_key=True), Column('invocation', String(160), primary_key=True),
    Column('proof', JSON, nullable=False))
versions = Table('runtime_knowledge_index_schema', metadata,
    Column('version', Integer, primary_key=True), Column('checksum', String(64), nullable=False))
CHECKSUM = sha256(Path(__file__).read_bytes()).hexdigest()


async def migrate(c):
    from .database import RuntimeErrorCode
    names = set(await c.run_sync(lambda sync: inspect(sync).get_table_names()))
    if not names.intersection(metadata.tables):
        await c.run_sync(metadata.create_all)
        await c.execute(versions.insert().values(version=1, checksum=CHECKSUM))
        return True
    for name, table in metadata.tables.items():
        if name not in names:
            raise RuntimeErrorCode('KNOWLEDGE_INDEX_SCHEMA_INCOMPLETE')
        columns = await c.run_sync(lambda sync, n=name: inspect(sync).get_columns(n))
        if not set(table.columns.keys()).issubset(col['name'] for col in columns):
            raise RuntimeErrorCode('KNOWLEDGE_INDEX_SCHEMA_INCOMPLETE')
    if (await c.execute(select(versions))).all() != [(1, CHECKSUM)]:
        raise RuntimeErrorCode('KNOWLEDGE_INDEX_SCHEMA_INCOMPATIBLE')
    return False
