"""SQLite recovery bundles: consistent database snapshot plus referenced local blobs."""
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from sqlalchemy.engine import make_url

from .s3_artifacts import is_s3_file_provider
from .database import Database, RuntimeErrorCode, SCHEMA_CHECKSUM
from .schema import metadata as base_metadata
from .child_schema import metadata as child_metadata, CHECKSUM as CHILD_CHECKSUM
from .child_handoff_schema import metadata as handoff_metadata, CHECKSUM as HANDOFF_CHECKSUM
from .capacity_schema import metadata as capacity_metadata, CHECKSUM as CAPACITY_CHECKSUM
from .execution_budget_schema import metadata as execution_budget_metadata, CHECKSUM as EXECUTION_BUDGET_CHECKSUM
from .tool_budget_schema import metadata as tool_budget_metadata, CHECKSUM as TOOL_BUDGET_CHECKSUM
from .usage_schema import metadata as usage_metadata, CHECKSUM as USAGE_CHECKSUM
from .consumption_schema import metadata as consumption_metadata, CHECKSUM as CONSUMPTION_CHECKSUM
from .outcome_schema import metadata as outcome_metadata, CHECKSUM as OUTCOME_CHECKSUM
from .monitor_schema import metadata as monitor_metadata, CHECKSUM as MONITOR_CHECKSUM
from .revision_schema import metadata as revision_metadata, CHECKSUM as REVISION_CHECKSUM, GUARDS as REVISION_GUARDS
from .deployment_schema import metadata as deployment_metadata, CHECKSUM as DEPLOYMENT_CHECKSUM
from .compatibility_schema import metadata as compatibility_metadata, CHECKSUM as COMPATIBILITY_CHECKSUM
from .history_schema import metadata as history_metadata, CHECKSUM as HISTORY_CHECKSUM
from .history_archive_schema import metadata as history_archive_metadata, CHECKSUM as HISTORY_ARCHIVE_CHECKSUM
from .lifecycle_schema import metadata as lifecycle_metadata, CHECKSUM as LIFECYCLE_CHECKSUM
from .work_auth_schema import metadata as work_auth_metadata, CHECKSUM as WORK_AUTH_CHECKSUM
from .tool_schema import metadata as tool_metadata, CHECKSUM as TOOL_CHECKSUM
from .credential_schema import metadata as credential_metadata, CHECKSUM as CREDENTIAL_CHECKSUM
from .remote_schema import metadata as remote_metadata, CHECKSUM as REMOTE_CHECKSUM
from .fault_schema import metadata as fault_metadata, CHECKSUM as FAULT_CHECKSUM
from .identity_check_schema import metadata as identity_check_metadata, CHECKSUM as IDENTITY_CHECK_CHECKSUM
from .logout_schema import metadata as logout_metadata, CHECKSUM as LOGOUT_CHECKSUM
from .delegation_schema import metadata as delegation_metadata, CHECKSUM as DELEGATION_CHECKSUM
from .delegation_identity_schema import metadata as delegation_identity_metadata, CHECKSUM as DELEGATION_IDENTITY_CHECKSUM
from .delegation_check_schema import metadata as delegation_check_metadata, CHECKSUM as DELEGATION_CHECKSUM_CHECK
from .schedule_schema import metadata as schedule_metadata, CHECKSUM as SCHEDULE_CHECKSUM
from .lifecycle import Lifecycle
from .artifacts import LocalArtifacts
from .object_schema import metadata as object_metadata, CHECKSUM as OBJECT_CHECKSUM
from .object_access_schema import metadata as object_access_metadata, CHECKSUM as OBJECT_ACCESS_CHECKSUM
from .object_lifetime_schema import metadata as object_lifetime_metadata, CHECKSUM as OBJECT_LIFETIME_CHECKSUM
from .object_collection_schema import metadata as object_collection_metadata, CHECKSUM as OBJECT_COLLECTION_CHECKSUM
from .knowledge_schema import metadata as knowledge_metadata, CHECKSUM as KNOWLEDGE_CHECKSUM
from .knowledge_index_schema import metadata as index_metadata, CHECKSUM as INDEX_CHECKSUM
from .package_registry_schema import metadata as package_registry_metadata, CHECKSUM as PACKAGE_REGISTRY_CHECKSUM, GUARDS as PACKAGE_REGISTRY_GUARDS
from .package_admission_schema import metadata as package_admission_metadata, CHECKSUM as PACKAGE_ADMISSION_CHECKSUM, GUARDS as PACKAGE_ADMISSION_GUARDS
from .studio_release_schema import metadata as studio_metadata, CHECKSUM as STUDIO_CHECKSUM, GUARDS as STUDIO_GUARDS
from .principal_admin_schema import metadata as principal_admin_metadata, CHECKSUM as PRINCIPAL_ADMIN_CHECKSUM
from .technical_release_schema import metadata as technical_metadata, CHECKSUM as TECHNICAL_CHECKSUM, GUARDS as TECHNICAL_GUARDS


def sqlite_path(url):
    parsed=make_url(url)
    if parsed.get_backend_name()!='sqlite': raise RuntimeErrorCode('BACKUP_PROVIDER_UNSUPPORTED')
    if not parsed.database or parsed.database==':memory:' or parsed.query:
        raise RuntimeErrorCode('BACKUP_FILE_REQUIRED')
    path=Path(parsed.database).resolve()
    if not path.is_file(): raise RuntimeErrorCode('BACKUP_SOURCE_NOT_FOUND')
    return path


def _sync_dir(path):
    if os.name!='nt':
        fd=os.open(path,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)


def _write(path, chunks):
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    h=hashlib.sha256();size=0
    with os.fdopen(fd,'wb') as out:
        for chunk in chunks:
            out.write(chunk);h.update(chunk);size+=len(chunk)
        out.flush();os.fsync(out.fileno())
    return {'sha256':h.hexdigest(),'size':size}


def _chunks(path):
    if path.is_symlink(): raise RuntimeErrorCode('BACKUP_FILE_INVALID')
    with path.open('rb') as source:
        while chunk:=source.read(65536):yield chunk


def _file_info(path):
    h=hashlib.sha256();size=0
    for chunk in _chunks(path):h.update(chunk);size+=len(chunk)
    return {'sha256':h.hexdigest(),'size':size}


def _database_info(path):
    c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        if c.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
            raise RuntimeErrorCode('BACKUP_DATABASE_INVALID')
        if c.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeErrorCode('BACKUP_DATABASE_INVALID')
        tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        components=[('runtime_schema',base_metadata,SCHEMA_CHECKSUM),
            ('runtime_history_schema',history_metadata,HISTORY_CHECKSUM),
            ('runtime_history_archive_schema',history_archive_metadata,HISTORY_ARCHIVE_CHECKSUM),
            ('runtime_lifecycle_schema',lifecycle_metadata,LIFECYCLE_CHECKSUM),
            ('runtime_work_auth_schema',work_auth_metadata,WORK_AUTH_CHECKSUM),
            ('runtime_tool_schema',tool_metadata,TOOL_CHECKSUM),
            ('runtime_credential_schema',credential_metadata,CREDENTIAL_CHECKSUM),
            ('runtime_remote_schema',remote_metadata,REMOTE_CHECKSUM),
            ('runtime_fault_schema',fault_metadata,FAULT_CHECKSUM),
            ('runtime_identity_check_schema',identity_check_metadata,IDENTITY_CHECK_CHECKSUM),
            ('runtime_logout_schema',logout_metadata,LOGOUT_CHECKSUM),
            ('runtime_delegation_schema',delegation_metadata,DELEGATION_CHECKSUM),
            ('runtime_delegation_identity_schema',delegation_identity_metadata,DELEGATION_IDENTITY_CHECKSUM),
            ('runtime_delegation_check_schema',delegation_check_metadata,DELEGATION_CHECKSUM_CHECK),
            ('runtime_schedule_schema',schedule_metadata,SCHEDULE_CHECKSUM),
            ('runtime_child_schema',child_metadata,CHILD_CHECKSUM),
            ('runtime_child_handoff_schema',handoff_metadata,HANDOFF_CHECKSUM),
            ('runtime_capacity_schema',capacity_metadata,CAPACITY_CHECKSUM),
            ('runtime_execution_budget_schema',execution_budget_metadata,EXECUTION_BUDGET_CHECKSUM),
            ('runtime_tool_budget_schema',tool_budget_metadata,TOOL_BUDGET_CHECKSUM),
            ('runtime_usage_schema',usage_metadata,USAGE_CHECKSUM),
            ('runtime_consumption_schema',consumption_metadata,CONSUMPTION_CHECKSUM),
            ('runtime_monitor_schema',monitor_metadata,MONITOR_CHECKSUM),
            ('runtime_revision_schema',revision_metadata,REVISION_CHECKSUM),
            ('runtime_deployment_schema',deployment_metadata,DEPLOYMENT_CHECKSUM),
            ('runtime_compatibility_schema',compatibility_metadata,COMPATIBILITY_CHECKSUM),
            ('runtime_object_schema',object_metadata,OBJECT_CHECKSUM),
            ('runtime_object_access_schema',object_access_metadata,OBJECT_ACCESS_CHECKSUM),
            ('runtime_object_lifetime_schema',object_lifetime_metadata,OBJECT_LIFETIME_CHECKSUM),
            ('runtime_object_collection_schema',object_collection_metadata,OBJECT_COLLECTION_CHECKSUM),
            ('runtime_knowledge_schema',knowledge_metadata,KNOWLEDGE_CHECKSUM),
            ('runtime_knowledge_index_schema',index_metadata,INDEX_CHECKSUM),
            ('runtime_package_admission_schema',package_admission_metadata,PACKAGE_ADMISSION_CHECKSUM),
            ('runtime_package_registry_schema',package_registry_metadata,PACKAGE_REGISTRY_CHECKSUM),
            ('runtime_outcome_schema',outcome_metadata,OUTCOME_CHECKSUM),
            ('runtime_studio_release_schema',studio_metadata,STUDIO_CHECKSUM),
            ('runtime_technical_release_schema',technical_metadata,TECHNICAL_CHECKSUM),
            ('runtime_principal_admin_schema',principal_admin_metadata,PRINCIPAL_ADMIN_CHECKSUM)]
        known=set().union(*(set(m.tables) for _,m,_ in components))
        if any(t.startswith('runtime_') and t not in known for t in tables):
            raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
        schemas={}
        for version_table,meta,checksum in components:
            present=tables.intersection(meta.tables)
            if not present and version_table!='runtime_schema':continue
            if not set(meta.tables).issubset(tables): raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
            rows=c.execute('SELECT version,checksum FROM '+version_table).fetchall()
            if rows!=[(1,checksum)]: raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
            for name,table in meta.tables.items():
                actual={r[1] for r in c.execute('PRAGMA table_info('+name+')')}
                if not set(table.columns.keys()).issubset(actual): raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
            schemas[version_table]={'version':1,'checksum':checksum}
        objects={}
        for version_table, expected_guards in (
            ('runtime_studio_release_schema', STUDIO_GUARDS),
            ('runtime_technical_release_schema', TECHNICAL_GUARDS),
        ):
            if version_table in tables:
                guards={row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                if not set(expected_guards).issubset(guards):
                    raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
        if 'runtime_package_registry_schema' in tables:
            guards={row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not set(PACKAGE_REGISTRY_GUARDS).issubset(guards):
                raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
        if 'runtime_package_admission_schema' in tables:
            guards={row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not set(PACKAGE_ADMISSION_GUARDS).issubset(guards):
                raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
        if 'runtime_revision_schema' in tables:
            guards={row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not set(REVISION_GUARDS).issubset(guards):
                raise RuntimeErrorCode('BACKUP_SCHEMA_INCOMPATIBLE')
        released=set()
        if 'runtime_object_collection_schema' in tables:
            released={tuple(row) for row in c.execute("SELECT scope,kind,object_id,object_version FROM runtime_object_collections WHERE state IN ('pending','collected')")}
        for scope,oid,provider,key,hashed,size in c.execute('SELECT r.scope,a.id,a.provider,a.storage_key,a.digest,a.size FROM runtime_artifacts a JOIN runtime_runs r ON a.run_id=r.id'):
            if (scope,'artifact',oid,1) in released:continue
            if provider!=LocalArtifacts.name: raise RuntimeErrorCode('BACKUP_ARTIFACT_PROVIDER_UNSUPPORTED')
            if not re.fullmatch('[0-9a-f]{64}',key) or key!=hashed or size<0:
                raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
            entry={'sha256':hashed,'size':size}
            if key in objects and objects[key]!=entry: raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
            objects[key]=entry
        if 'runtime_object_schema' in tables:
            for scope,oid,version,provider,key,hashed,size in c.execute('SELECT scope,object_id,version,provider,storage_key,digest,size FROM runtime_object_versions'):
                if (scope,'file',oid,version) in released:continue
                if not re.fullmatch('[0-9a-f]{64}',key) or key!=hashed or size<0:
                    raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                if is_s3_file_provider(provider):continue
                if provider!=LocalArtifacts.name:raise RuntimeErrorCode('BACKUP_ARTIFACT_PROVIDER_UNSUPPORTED')
                expected={'sha256':key,'size':size}
                if key in objects and objects[key]!=expected:raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                objects[key]=expected
        if 'runtime_history_archive_schema' in tables:
            for provider,key,size in c.execute('SELECT provider,digest,size FROM runtime_history_archive_objects'):
                if provider!=LocalArtifacts.name or not re.fullmatch('[0-9a-f]{64}',key) or size<0:
                    raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                expected={'sha256':key,'size':size}
                if key in objects and objects[key]!=expected:raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                objects[key]=expected
        if 'runtime_remote_schema' in tables:
            for key,size in c.execute('SELECT key,size FROM runtime_remote_chunks UNION SELECT key,size FROM runtime_remote_uploads WHERE complete=1'):
                if not re.fullmatch('[0-9a-f]{64}',key) or size<0:raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                if key in objects and objects[key]!={'sha256':key,'size':size}:raise RuntimeErrorCode('BACKUP_ARTIFACT_INVALID')
                objects[key]={'sha256':key,'size':size}
        counts={name:c.execute('SELECT COUNT(*) FROM '+name).fetchone()[0]
            for name in ('runtime_runs','runtime_attempts','runtime_events','runtime_artifacts','runtime_imports')}
        return {'schemas':schemas,'objects':objects,'counts':counts}
    finally:c.close()


def backup_sqlite(url, artifact_root, destination, *, timeout=60, config_files=()):
    from .storage_lease import StorageLease,database_lock,artifacts_lock
    if not Path(artifact_root).is_dir():raise RuntimeErrorCode('BACKUP_ARTIFACT_ROOT_REQUIRED')
    with StorageLease(database_lock(sqlite_path(url))),StorageLease(artifacts_lock(artifact_root)):
        return _backup_sqlite(url,artifact_root,destination,timeout=timeout,config_files=config_files)


def _backup_sqlite(url, artifact_root, destination, *, timeout=60, config_files=()):
    """Online SQLite snapshot. Call from a worker thread, never an async event loop."""
    started=time.monotonic()
    if not math.isfinite(timeout) or timeout<=0: raise RuntimeErrorCode('INVALID_BACKUP_LIMIT')
    source=sqlite_path(url)
    from .backup_inventory import configuration_files, inventory
    configurations=configuration_files(config_files)
    artifact_root=Path(artifact_root).resolve()
    if not artifact_root.is_dir(): raise RuntimeErrorCode('BACKUP_ARTIFACT_ROOT_REQUIRED')
    destination=Path(destination).resolve()
    # A reserved new directory prevents overwrite; no manifest means incomplete.
    destination.mkdir(mode=0o700)
    objects_dir=destination/'objects';objects_dir.mkdir(mode=0o700)
    snapshot=destination/'state.sqlite'
    fd=os.open(snapshot,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    incoming=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=1)
    outgoing=sqlite3.connect(snapshot)
    def budget(*_):
        if time.monotonic()-started>timeout: raise RuntimeErrorCode('BACKUP_TIMEOUT')
    try:
        incoming.backup(outgoing,pages=256,progress=budget,sleep=.01)
        outgoing.execute('PRAGMA journal_mode=DELETE')
    finally:outgoing.close();incoming.close()
    info=_database_info(snapshot)
    catalog=inventory(snapshot,budget)
    for key,expected in info['objects'].items():
        budget()
        def chunks():
            for chunk in _chunks(artifact_root/key):budget();yield chunk
        if _write(objects_dir/key,chunks())!=expected:
            raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
    from .tool_receipt_backup import collect
    tool_receipts,sources=collect(snapshot,artifact_root,budget)
    if sources:
        receipt_dir=destination/'tool-receipts';receipt_dir.mkdir(mode=0o700)
        for name,path in sources.items():
            budget()
            if _write(receipt_dir/name,_chunks(path))!=tool_receipts['files'][name]:raise RuntimeErrorCode('BACKUP_TOOL_RECEIPTS_INVALID')
        for key,expected in tool_receipts['objects'].items():
            budget()
            if key in info['objects']:
                if info['objects'][key]!=expected:raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
            elif _write(objects_dir/key,_chunks(artifact_root/key))!=expected:raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
        _sync_dir(receipt_dir)
    # Flush database pages before publishing the complete manifest.
    with snapshot.open('rb') as f:os.fsync(f.fileno())
    _sync_dir(objects_dir)
    configuration={}
    if configurations:
        config_dir=destination/'configuration';config_dir.mkdir(mode=0o700)
        for name,(path,raw) in configurations.items():
            budget()
            expected=_write(config_dir/name,[raw])
            if _file_info(path)!=expected:raise RuntimeErrorCode('BACKUP_CONFIGURATION_CHANGED')
            configuration[name]=expected
        _sync_dir(config_dir)
        for name,(path,_) in configurations.items():
            budget()
            if _file_info(path)!=configuration[name]:raise RuntimeErrorCode('BACKUP_CONFIGURATION_CHANGED')
    manifest={'format':3,'provider':'sqlite-local-v1','created_at':time.time(),
        'database':_file_info(snapshot),**info,'duration_seconds':round(time.monotonic()-started,3)}
    manifest.update(inventory=catalog,configuration=configuration)
    if sources:manifest.update(tool_receipts=tool_receipts)
    encoded_manifest=json.dumps(manifest,ensure_ascii=False,sort_keys=True).encode('utf-8')
    if len(encoded_manifest)>8*1024*1024:raise RuntimeErrorCode('BACKUP_MANIFEST_TOO_LARGE')
    _write(destination/'manifest.json',[encoded_manifest])
    _sync_dir(destination);_sync_dir(destination.parent)
    return manifest


def verify_backup(bundle):
    bundle=Path(bundle).resolve()
    path=bundle/'manifest.json'
    if (bundle/'objects').is_symlink():raise RuntimeErrorCode('BACKUP_FILE_INVALID')
    if not path.is_file() or path.is_symlink() or path.stat().st_size>8*1024*1024:
        raise RuntimeErrorCode('BACKUP_MANIFEST_INVALID')
    try:
        manifest=json.loads(path.read_text(encoding='utf-8'))
        if manifest['format'] not in {1,2,3} or manifest['provider']!='sqlite-local-v1':raise ValueError()
        if not isinstance(manifest['objects'],dict):raise ValueError()
        for key,value in manifest['objects'].items():
            if not re.fullmatch('[0-9a-f]{64}',key) or value['sha256']!=key or type(value['size']) is not int or value['size']<0:
                raise ValueError()
        if _file_info(bundle/'state.sqlite')!=manifest['database']:
            raise RuntimeErrorCode('BACKUP_DATABASE_MISMATCH')
        actual=_database_info(bundle/'state.sqlite')
        if any(actual[k]!=manifest[k] for k in ('schemas','objects','counts')):
            raise RuntimeErrorCode('BACKUP_MANIFEST_MISMATCH')
        for key,value in manifest['objects'].items():
            if _file_info(bundle/'objects'/key)!=value:raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
        if manifest['format']==2 or (manifest['format']==3 and 'tool_receipts' in manifest):
            from .tool_receipt_backup import verify
            verify(bundle/'state.sqlite',bundle/'tool-receipts',bundle/'objects',manifest['tool_receipts'])
        elif 'tool_receipts' in manifest:raise RuntimeErrorCode('BACKUP_MANIFEST_INVALID')
        if manifest['format']==3:
            from .backup_inventory import inventory
            if inventory(bundle/'state.sqlite')!=manifest['inventory']:raise RuntimeErrorCode('BACKUP_INVENTORY_MISMATCH')
            if not isinstance(manifest['configuration'],dict) or len(manifest['configuration'])>64:raise ValueError()
            if (bundle/'configuration').is_symlink():raise RuntimeErrorCode('BACKUP_FILE_INVALID')
            for name,expected in manifest['configuration'].items():
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}',name):raise ValueError()
                if _file_info(bundle/'configuration'/name)!=expected:raise RuntimeErrorCode('BACKUP_CONFIGURATION_MISMATCH')
        return manifest
    except (KeyError,TypeError,ValueError,UnicodeError) as exc:
        if isinstance(exc,RuntimeErrorCode):raise
        raise RuntimeErrorCode('BACKUP_MANIFEST_INVALID') from None
    except FileNotFoundError:
        raise RuntimeErrorCode('BACKUP_FILE_MISSING') from None


def _prepare_restore(bundle,destination):
    manifest=verify_backup(bundle)
    destination.mkdir(mode=0o700)
    (destination/'objects').mkdir(mode=0o700)
    if _write(destination/'restore.pending.sqlite',_chunks(bundle/'state.sqlite'))!=manifest['database']:
        raise RuntimeErrorCode('BACKUP_DATABASE_MISMATCH')
    for key,expected in manifest['objects'].items():
        if _write(destination/'objects'/key,_chunks(bundle/'objects'/key))!=expected:
            raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
    if manifest['format']==2 or (manifest['format']==3 and 'tool_receipts' in manifest):
        from .tool_receipt_backup import install
        section=manifest['tool_receipts']
        for key,expected in section['objects'].items():
            if key not in manifest['objects'] and _write(destination/'objects'/key,_chunks(bundle/'objects'/key))!=expected:
                raise RuntimeErrorCode('BACKUP_ARTIFACT_MISMATCH')
        install(bundle/'tool-receipts',LocalArtifacts(destination/'objects'),section)
    if manifest.get('configuration'):
        (destination/'configuration').mkdir(mode=0o700)
        for name,expected in manifest['configuration'].items():
            if _write(destination/'configuration'/name,_chunks(bundle/'configuration'/name))!=expected:
                raise RuntimeErrorCode('BACKUP_CONFIGURATION_MISMATCH')
        _sync_dir(destination/'configuration')
    return manifest


async def restore_sqlite(bundle,destination):
    """Restore to a fresh private directory and hold all scheduling before publication."""
    started=time.monotonic()
    bundle,destination=Path(bundle).resolve(),Path(destination).resolve()
    manifest=await asyncio.to_thread(_prepare_restore,bundle,destination)
    pending=destination/'restore.pending.sqlite'
    db=Database('sqlite+aiosqlite:///'+str(pending))
    try:
        await db.migrate()
        await Lifecycle(db,'local').hold_restored()
    finally:await db.close()
    def publish():
        with pending.open('rb') as f:os.fsync(f.fileno())
        _sync_dir(destination/'objects')
        os.link(pending,destination/'state.sqlite')  # exclusive publication, no replacement
        pending.unlink()
        receipt={'format':1,'mode':'restore_hold','source_database':manifest['database'],
            'restored_database':_file_info(destination/'state.sqlite'),
            'counts':manifest['counts'],'duration_seconds':round(time.monotonic()-started,3),
            'configuration':manifest.get('configuration',{}),
            'external_recovery':manifest.get('inventory',{}).get('external',[]),
            'requires':['source-controller-isolation','remote-reference-reauthentication','task-and-effect-reconciliation']}
        _write(destination/'restore.json',[json.dumps(receipt,sort_keys=True).encode()])
        _sync_dir(destination);_sync_dir(destination.parent)
        return receipt
    return await asyncio.to_thread(publish)
