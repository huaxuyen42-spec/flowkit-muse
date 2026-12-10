"""Local deletion fences and live writer leases; no remote cancellation.

OS locks, not timestamps or persisted PROCESSING flags, establish activity.
The existing output lock gates registration; DB fences serialize late publication.
"""
import os
from contextlib import asynccontextmanager, contextmanager
from uuid import uuid4, UUID
from agent.db import production, schema
from agent.utils.production_paths import confined_regular_file

async def migrate(db):
    # Additive version 1. Never remove tombstones during rollback to older code.
    await db.executescript("""
    BEGIN;
    CREATE TABLE IF NOT EXISTS production_delete_migration(version INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS production_delete_marker(
        kind TEXT NOT NULL, entity_id TEXT NOT NULL, run_id TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(evidence)),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        PRIMARY KEY(kind,entity_id));
    CREATE TABLE IF NOT EXISTS production_retained_final(
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        orientation TEXT NOT NULL, local_path TEXT NOT NULL, metadata TEXT NOT NULL CHECK(json_valid(metadata)),
        created_at TEXT NOT NULL, deleted_at TEXT NOT NULL);
    CREATE TRIGGER IF NOT EXISTS production_no_resurrect_job BEFORE INSERT ON production_job
      WHEN EXISTS(SELECT 1 FROM production_delete_marker WHERE kind='JOB' AND entity_id=NEW.id)
      BEGIN SELECT RAISE(ABORT,'PRODUCTION_DELETED'); END;
    CREATE TRIGGER IF NOT EXISTS production_no_resurrect_request BEFORE INSERT ON request
      WHEN EXISTS(SELECT 1 FROM production_delete_marker WHERE kind='REQUEST' AND entity_id=NEW.id)
      BEGIN SELECT RAISE(ABORT,'PRODUCTION_DELETED'); END;
    CREATE TRIGGER IF NOT EXISTS production_no_resurrect_input BEFORE INSERT ON production_input_batch
      WHEN EXISTS(SELECT 1 FROM production_delete_marker WHERE
        (kind='INPUT_BATCH' AND entity_id=NEW.id) OR (kind='INPUT_KEY' AND entity_id=NEW.idempotency_key))
      BEGIN SELECT RAISE(ABORT,'PRODUCTION_DELETED'); END;
    INSERT OR IGNORE INTO production_delete_migration VALUES(1);
    COMMIT;
    """)

async def fenced(db, kind, entity_id, ignore_run=None):
    if not entity_id: return False
    return bool(await production._one(db, "SELECT 1 FROM production_delete_marker WHERE kind=? AND entity_id=? AND (? IS NULL OR run_id<>?)", (kind,entity_id,ignore_run,ignore_run)))

async def remember(db,kind,entity_id,run_id,evidence=None):
    import json
    await db.execute('INSERT OR IGNORE INTO production_delete_marker(kind,entity_id,run_id,evidence) VALUES(?,?,?,?)',
                     (kind,entity_id,run_id,json.dumps(evidence or {},sort_keys=True)))

def retained_asset(row):
    return dict(id=row['id'],job_id=row['job_id'],kind='FINAL_VIDEO',clip_id=None,position=None,
        local_path=row['local_path'],flow_media_id=None,remote_url=None,status='COMPLETED',
        metadata=row['metadata'],created_at=row['created_at'],updated_at=row['deleted_at'])

def retained_job(row):
    # Compatibility projection for Video hoàn thành, not a live production job.
    asset=production._asset(retained_asset(row))
    return dict(id=row['job_id'],name=row['name'],orientation=row['orientation'],flowkit_project_id='',
        material='',image_prompt='',execution_target='FINAL',current_stage='FINALIZING',status='COMPLETED',
        archived_at=row['deleted_at'],created_at=row['created_at'],updated_at=row['deleted_at'],
        final_video_asset_id=row['id'],final_video=asset,assets=[asset],references=[],clips=[],attempts=[])

@contextmanager
def lease_file(path, create=False):
    with path.open('a+b' if create else 'rb') as handle:
        if create and path.stat().st_size == 0: handle.write(b'0');handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK if create else msvcrt.LK_NBRLCK,1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
        try: yield
        finally:
            handle.seek(0)
            if os.name == 'nt': msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(handle.fileno(),fcntl.LOCK_UN)

def writers_idle(root, job_id):
    directory=root/job_id
    if not directory.exists(): return True
    try:
        for path in directory.glob('.writer-*.lock'):
            UUID(path.name[len('.writer-'):-len('.lock')])
            checked=confined_regular_file(root,job_id+'/'+path.name)
            if checked.stat().st_nlink != 1 or checked.stat().st_size != 1: return False
            with lease_file(checked): pass
        return True
    except (OSError,ValueError): return False

@asynccontextmanager
async def writer(job_id):
    from agent.services.production_finalize import output_lock
    from agent.services.production_assets import job_dir,confined
    lease=None
    async with schema._db_lock:
        db=await schema.get_db()
        exists=await production._one(db,'SELECT id FROM production_job WHERE id=?',(job_id,))
        if exists and not await fenced(db,'JOB',job_id):
            with output_lock(job_id) as gate:
                # Re-read under the cross-process registration gate: cleanup may
                # have committed between the first SELECT and lock acquisition.
                from agent.db.production_management import cleanup_pending
                if gate and await production._one(db,'SELECT id FROM production_job WHERE id=?',(job_id,)) and not await cleanup_pending(db,job_id):
                    path=confined(job_id,job_dir(job_id)/('.writer-'+str(uuid4())+'.lock'))
                    lease=lease_file(path,create=True);lease.__enter__()
    try: yield lease is not None
    finally:
        if lease: lease.__exit__(None,None,None)
