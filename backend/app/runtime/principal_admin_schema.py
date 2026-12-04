"""Additive durable receipts and actor audit for principal lifecycle API."""
import hashlib
from pathlib import Path
from sqlalchemy import MetaData, Table, Column as C, String as S, JSON as J, Float as F, Integer as I, inspect, select
from .database import RuntimeErrorCode
metadata=MetaData()
versions=Table('runtime_principal_admin_schema',metadata,C('version',I,primary_key=True),C('checksum',S(64),nullable=False))
receipts=Table('runtime_principal_admin_receipts',metadata,
    C('scope',S(160),primary_key=True),C('actor',S(160),primary_key=True),C('key',S(160),primary_key=True),
    C('request_digest',S(64),nullable=False),C('request',J,nullable=False),C('response',J,nullable=False),C('created_at',F,nullable=False))
CHECKSUM=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
async def check(c):
    tables=set(await c.run_sync(lambda s:inspect(s).get_table_names()))
    if not tables.intersection(metadata.tables):return False
    if not set(metadata.tables)<=tables:raise RuntimeErrorCode('PRINCIPAL_ADMIN_SCHEMA_INCOMPLETE')
    rows=(await c.execute(select(versions))).mappings().all()
    if len(rows)!=1 or rows[0]['version']!=1 or rows[0]['checksum']!=CHECKSUM:raise RuntimeErrorCode('PRINCIPAL_ADMIN_SCHEMA_INCOMPATIBLE')
    return True
async def require(c):
    if not await check(c):raise RuntimeErrorCode('PRINCIPAL_ADMIN_MIGRATION_REQUIRED')
async def migrate(c):
    if await check(c):return False
    await c.run_sync(metadata.create_all)
    await c.execute(versions.insert().values(version=1,checksum=CHECKSUM))
    return True
