"""Task 11D idempotent confined cleanup execution service.

Execution flow (strictly explicit, never automatic):

persisted dry run -> explicit execute/retry request -> transactional claim ->
execution-time revalidation -> confined filesystem unlink -> durable per-item
receipt -> durable run receipt -> restart-safe reconciliation on the next call.

Targets are derived only from the persisted run, its ordered items, current
authoritative ownership, and current filesystem evidence.  Client-supplied
paths, classifications, and fingerprints are never trusted; the confirmation
fingerprint must equal the persisted candidate fingerprint exactly.
"""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from agent.db import production_cleanup as repository
from agent.db import production_cleanup_execution as execution_repository
from agent.db import schema
from agent.db.production_cleanup import CleanupValidationError
from agent.services.production_cleanup import _public_run
from agent.utils.production_paths import PathConfinementError, confined_regular_file

# An outcome is (result_status, actual_bytes, error_code, error).
_OUTCOME = tuple


def _unlink(path: Path) -> None:
    """Isolated unlink seam (kept tiny so the revalidation window stays small)."""
    os.unlink(path)


def _file_sha256(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _safe_root(expected_root: str) -> Path:
    """Resolve an approved storage root, refusing symlinked/reparse roots."""
    roots = repository._roots()
    if expected_root not in roots:
        raise PathConfinementError("Unknown storage root.")
    root = Path(roots[expected_root])
    if os.path.islink(root):
        raise PathConfinementError("A storage root may never be a symbolic link.")
    try:
        attributes = os.stat(root, follow_symlinks=False).st_file_attributes
    except (AttributeError, OSError):
        attributes = 0
    if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        raise PathConfinementError("A storage root may never be a reparse point.")
    return root


def _probe(root: Path, relative_path: str) -> str:
    """Return 'absent' | 'present' | 'violation' without ever mutating."""
    try:
        probe = confined_regular_file(root, relative_path, must_exist=False)
    except PathConfinementError:
        return "violation"
    if not probe.exists() and not probe.is_symlink():
        return "absent"
    return "present"


def _classify_absent_or_terminal(root: Path, relative_path: str) -> _OUTCOME:
    """Distinguish 'already gone' from 'cannot be proven safe'."""
    if _probe(root, relative_path) == "absent":
        return "ALREADY_ABSENT", 0, None, None
    return ("FAILED_TERMINAL", 0, "CONFINEMENT_VIOLATION",
            "Target path cannot be proven to be a confined regular file; it was not touched.")


def _remove_confined(root: Path, item: dict) -> tuple:
    """Revalidate identity immediately before one confined unlink (TOCTOU-tight)."""
    relative_path = item["relative_path"]
    try:
        target = confined_regular_file(root, relative_path, must_exist=True)
    except PathConfinementError:
        return _classify_absent_or_terminal(root, relative_path)
    try:
        first = os.stat(target, follow_symlinks=False)
        scoped = item.get('source_evidence', {}).get('candidate_class') in ('COMPLETED_INTERMEDIATE','SCOPED_JOB_FILE')
        if scoped and (first.st_nlink != 1 or [first.st_dev,first.st_ino,first.st_size,first.st_mtime_ns] != item['source_evidence']['file']['identity']):
            return 'SKIPPED_CHANGED', 0, 'IDENTITY_CHANGED', 'File identity or link count changed.'
        if not stat.S_ISREG(first.st_mode):
            raise PathConfinementError("Only regular files are supported.")
        if (first.st_size, first.st_mtime_ns) != (item["observed_size"], item["observed_mtime_ns"]) \
                or _file_sha256(target) != item["observed_sha256"]:
            return ("SKIPPED_CHANGED", 0, "EVIDENCE_CHANGED",
                    "File evidence changed after the dry run; it was not deleted.")
        # Final confinement + identity check immediately before mutation.
        target = confined_regular_file(root, relative_path, must_exist=True)
        last = os.stat(target, follow_symlinks=False)
        if scoped and (last.st_nlink != 1 or (last.st_dev,last.st_ino) != (first.st_dev,first.st_ino)):
            return 'SKIPPED_CHANGED', 0, 'IDENTITY_CHANGED', 'File identity or link count changed.'
        if not stat.S_ISREG(last.st_mode):
            raise PathConfinementError("Only regular files are supported.")
        if (last.st_size, last.st_mtime_ns) != (first.st_size, first.st_mtime_ns):
            return ("SKIPPED_CHANGED", 0, "EVIDENCE_CHANGED",
                    "File evidence changed during execution; it was not deleted.")
    except PathConfinementError:
        return _classify_absent_or_terminal(root, relative_path)
    try:
        _unlink(target)
    except FileNotFoundError:
        return "ALREADY_ABSENT", 0, None, None
    except (PermissionError, IsADirectoryError, OSError) as exc:
        return "FAILED_RETRYABLE", 0, "IO_FAILURE", f"Confined delete failed: {type(exc).__name__}."
    return "DELETED", int(last.st_size), None, None


def _revalidate_and_remove(item: dict, current: dict | None) -> tuple:
    """Fail closed unless current reality still exactly matches the dry run."""
    relative_path = item["relative_path"]
    if not relative_path:
        return ("FAILED_TERMINAL", 0, "NO_CONFINED_PATH",
                "Persisted evidence has no confined path; nothing was deleted.")
    try:
        root = _safe_root(item["expected_root"])
    except PathConfinementError:
        return ("FAILED_TERMINAL", 0, "CONFINEMENT_VIOLATION",
                "Storage root cannot be proven safe; nothing was deleted.")
    if current is None:
        probe = _probe(root, relative_path)
        if probe == "absent":
            return "ALREADY_ABSENT", 0, None, None
        if probe == "violation":
            return ("FAILED_TERMINAL", 0, "CONFINEMENT_VIOLATION",
                    "Target path cannot be proven confined; it was not touched.")
        return ("SKIPPED_PROTECTED", 0, "OWNER_OR_RECORD_CHANGED",
                "Owner or record no longer matches the persisted evidence; it was not deleted.")
    if current["decision"] != "CANDIDATE":
        return ("SKIPPED_PROTECTED", 0, current["reason_code"],
                "Item became protected or unknown before execution; it was not deleted.")
    for field in ("reason_code", "observed_size", "observed_sha256",
                  "observed_mtime_ns", "source_updated_at"):
        if current[field] != item[field]:
            return ("SKIPPED_CHANGED", 0, "EVIDENCE_CHANGED",
                    f"Current {field} no longer matches the persisted evidence; it was not deleted.")
    return _remove_confined(root, item)



async def _process_items(db, run: dict, action: str) -> dict:
    """Process each eligible persisted candidate and persist its receipt first."""
    from agent.services import production_cleanup_scoped as scoped
    if scoped.policy_handler(run):
        await _process_scoped_items(db, run, action)
        return await execution_repository.finalize_execution(db, run['id'], action=action)
    snapshot = repository.validate_policy_snapshot(run["policy_snapshot"])
    current_inventory = await repository.inventory(db, snapshot)
    current_map = {
        (entry["expected_root"], entry["owner_type"], entry["owner_id"], entry["relative_path"]): entry
        for entry in current_inventory if entry["relative_path"] is not None
    }
    eligible = execution_repository.ELIGIBLE_ITEM_STATUSES[action]
    for item in await execution_repository.list_items(db, run["id"]):
        if item["decision"] != "CANDIDATE" or item["result_status"] not in eligible:
            continue
        current = current_map.get(
            (item["expected_root"], item["owner_type"], item["owner_id"], item["relative_path"]))
        status, actual_bytes, error_code, error = _revalidate_and_remove(item, current)
        await execution_repository.record_item_outcome(
            db, item["id"], run["id"], expected_status=item["result_status"],
            result_status=status, actual_bytes=actual_bytes,
            error_code=error_code, error=error)
    return await execution_repository.finalize_execution(db, run["id"], action=action)


async def _process_scoped_items(db, run, action):
    """Policy-specific guards; uses the same unlink and durable outcome machinery."""
    from agent.services.production_cleanup_scoped import policy_handler
    scoped=policy_handler(run)
    for item in await execution_repository.list_items(db, run['id']):
        if item['result_status'] not in execution_repository.ELIGIBLE_ITEM_STATUSES[action]:
            continue
        # Persist intent BEFORE unlink so a process interruption cannot allow lazy re-download.
        try:
            await db.execute('BEGIN IMMEDIATE')
            await scoped.validate(db,run)
            await scoped.mark_asset(db,item,run['id'],'PENDING')
            await db.execute("UPDATE production_cleanup_item SET error_code='UNLINK_INTENT' WHERE id=?",(item['id'],))
            await db.commit()
            await db.execute('BEGIN IMMEDIATE')
            current = await scoped.validate(db,run)
            files = current[item['owner_id']]['candidates']
            matching = next((f for f in files if f['relative_path']==item['relative_path']), None)
            root = _safe_root(item['expected_root'])
            if matching == item['source_evidence']['file']:
                status,actual,code,error = _remove_confined(root,item)
            elif _probe(root,item['relative_path']) == 'absent':
                status,actual,code,error = 'ALREADY_ABSENT',0,'ABSENCE_NOT_ATTRIBUTED','File is absent; reclaimed bytes cannot be attributed to this execution.'
            else:
                status,actual,code,error = 'SKIPPED_CHANGED',0,'EVIDENCE_CHANGED','File no longer matches the confirmed preview.'
            await scoped.mark_asset(db,item,run['id'],'CLEANED' if status in ('DELETED','ALREADY_ABSENT') else 'RETAINED')
            await execution_repository.record_item_outcome(db,item['id'],run['id'],expected_status=item['result_status'],
                result_status=status,actual_bytes=actual,error_code=code,error=error,transaction_open=True)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def _execute(run_id: str, *, candidate_fingerprint: str, action: str) -> dict:
    async with schema._db_lock:
        db = await schema.get_db()
        run = await repository.get_run_with_db(db, run_id)
        if not run:
            raise CleanupValidationError("Cleanup run was not found.", 404, "CLEANUP_RUN_NOT_FOUND")
        fingerprint = run["candidate_fingerprint"]
        if not fingerprint or candidate_fingerprint != fingerprint:
            raise CleanupValidationError(
                "Confirmation fingerprint does not match the persisted dry-run candidates.",
                409, "STALE_CANDIDATE_FINGERPRINT")
        lifecycle = run["lifecycle"]
        if lifecycle in ("COMPLETED", "COMPLETED_WITH_ERRORS"):
            # Monotonic idempotency: repeated execute never creates new work.
            if action == "execute" or lifecycle == "COMPLETED":
                return _public_run(run)
        elif lifecycle != "EXECUTING":
            valid = (lifecycle in execution_repository.EXECUTE_SOURCE_LIFECYCLES) if action == "execute" \
                else (lifecycle in execution_repository.RETRY_SOURCE_LIFECYCLES)
            if not valid:
                raise CleanupValidationError(
                    "Cleanup run is not in an executable state.", 409,
                    "INVALID_OPERATION_STATE" if action == "execute" else "INVALID_RETRY_STATE")
        sources = execution_repository.EXECUTE_SOURCE_LIFECYCLES if action == "execute" \
            else execution_repository.RETRY_SOURCE_LIFECYCLES
        from agent.services import production_cleanup_scoped as scoped, production_cleanup_preview as preview
        with ExitStack() as locks:
            if scoped.policy_handler(run):
                from agent.services.production_finalize import output_lock
                from uuid import UUID
                try:
                    root = _safe_root('production').absolute()
                    # A pristine draft may have no output tree at all. Validate
                    # the nearest existing ancestor before creating lock dirs;
                    # lstat still detects dangling symlinks/junctions.
                    ancestor=root
                    while True:
                        try:
                            ancestor.lstat()
                            break
                        except FileNotFoundError:
                            ancestor=ancestor.parent
                    preview._no_links(ancestor)
                    for jid in sorted(run['policy_snapshot']['preview']['scope']['job_ids']):
                        if str(UUID(jid)) != jid: scoped.reject('INVALID_JOB_OWNER')
                        universal=run['policy_snapshot'].get('policy_id') in ('unified-job-cleanup-v2','phased-video-reset-v1')
                        if universal:
                            try:
                                if (root/jid).exists(): preview._no_links(root/jid)
                            except (OSError, ValueError):
                                continue  # Unsafe files stay; deleting DB ownership remains allowed.
                        if run['policy_snapshot'].get('policy_id')==scoped.POLICY:
                            confined_regular_file(root,jid+'/final/final.json')
                        else:
                            if (root/jid).exists(): preview._no_links(root/jid)
                        if not locks.enter_context(output_lock(jid)) and not universal:
                            scoped.reject('OUTPUT_LOCK_ACTIVE')
                        from agent.services.production_lifecycle import writers_idle
                        if not writers_idle(root,jid) and not universal: scoped.reject('LOCAL_WRITER_ACTIVE')
                except CleanupValidationError:
                    raise
                except (OSError, ValueError):
                    scoped.reject('OUTPUT_CONFINEMENT_UNVERIFIED')
                try:
                    await db.execute('BEGIN IMMEDIATE')
                    await scoped.policy_handler(run).validate(db,run,initial=run['lifecycle']=='READY')
                except CleanupValidationError:
                    await db.rollback()
                    if run['lifecycle'] == 'READY':
                        await repository.transition_run_with_db(db,run_id,'READY','STALE',error_code='SCOPED_PREVIEW_CHANGED')
                        await db.commit()
                    raise
                finally:
                    await db.rollback()
            run, persisted_action = await execution_repository.claim_execution(
                db, run_id, action=action, fingerprint=fingerprint, source_lifecycles=sources)
            try:
                if run['policy_snapshot'].get('policy_id') in ('unified-job-cleanup-v1','unified-job-cleanup-v2','phased-video-reset-v1'):
                    from agent.services.production_cleanup_universal import fence
                    if run['policy_snapshot'].get('policy_id') == 'phased-video-reset-v1':
                        fence = scoped.policy_handler(run).fence
                    try:
                        await db.execute('BEGIN IMMEDIATE')
                        await fence(db,run)
                        await db.commit()
                    except BaseException:
                        await db.rollback()
                        raise
                result = await _process_items(db, run, persisted_action)
            except CleanupValidationError:
                if scoped.policy_handler(run):
                    await execution_repository.expire_claim(db,run_id,error_code='REVALIDATION_BLOCKED',error='Cleanup stopped; explicit recovery requires verified current evidence.')
                raise
            except BaseException as exc:
                await execution_repository.expire_claim(
                    db, run_id, error_code="EXECUTION_INTERRUPTED",
                    error="Cleanup execution was interrupted; unresolved items require a new explicit "
                          "execution and are revalidated against current reality.")
                raise exc
            return _public_run(result)


async def execute_run(run_id: str, *, candidate_fingerprint: str) -> dict:
    """Explicitly execute one persisted dry run (idempotent, fail closed)."""
    return await _execute(run_id, candidate_fingerprint=candidate_fingerprint, action="execute")


async def retry_run(run_id: str, *, candidate_fingerprint: str) -> dict:
    """Retry only FAILED_RETRYABLE items of one persisted run (idempotent)."""
    return await _execute(run_id, candidate_fingerprint=candidate_fingerprint, action="retry")
