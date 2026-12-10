"""Phase A scoped cleanup preview. No writes, executor calls or remote requests.

Reuses the retention roots, confinement and canonical fingerprint infrastructure.
Deliberately not a production_cleanup_run: the existing executor cannot execute it.
"""
import asyncio
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from collections import defaultdict
from pathlib import Path

from agent.db import production, production_cleanup as retention, production_input, schema
from agent.services.production_assets import probe
from agent.utils.production_paths import confined_regular_file, relative_evidence

VERSION = 'completed-intermediates-preview-v1'


class _FileReason(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _key(path):
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def _no_links(path):
    for part in [path, *path.parents]:
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            raise _FileReason('UNSAFE_PATH')


def _file(root, job_id, value, references, owner):
    path = Path(value)
    _no_links(root)
    relative = relative_evidence(root / job_id, path)
    path = confined_regular_file(root, job_id + '/' + relative)
    info = path.stat()
    if info.st_nlink != 1:
        raise _FileReason('HARDLINK')
    if references.get(_key(path), set()) - {owner}:
        raise _FileReason('SHARED_PATH')
    return path, relative, info


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


@contextmanager
def _finalizer_idle(root, job_id):
    """Read-lock an existing finalizer guard; never create or write a lock file."""
    path = root / job_id / '.finalize.lock'
    if not path.exists() and not path.is_symlink():
        yield
        return
    _no_links(root)
    path = confined_regular_file(root, job_id + '/.finalize.lock')
    if path.stat().st_nlink != 1 or path.stat().st_size < 1:
        raise ValueError('UNSAFE_LOCK')
    with path.open('rb') as stream:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBRLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _inspect_files(job, references):
    try:
        with _finalizer_idle(retention._roots()['production'].absolute(), job['id']):
            return _inspect_idle_files(job, references)
    except (OSError, ValueError):
        return dict(job_id=job['id'], name=job['name'], decision='BLOCKED',
                    reason='IN_FLIGHT_OR_UNKNOWN_OPERATION', preserved_final=None, candidates=[], exclusions=[])


def _inspect_idle_files(job, references):
    root = retention._roots()['production'].absolute()
    final = job.get('final_video')
    result = dict(job_id=job['id'], name=job['name'], decision='UNRESOLVED', reason='FINAL_UNVERIFIED',
                  preserved_final=None, candidates=[], exclusions=[])
    try:
        if not final or final['kind'] != 'FINAL_VIDEO' or final['status'] != 'COMPLETED' or final['download_status'] != 'COMPLETED':
            return result
        path, relative, before = _file(root, job['id'], final['local_path'], references, ('production_asset', final['id']))
        if relative != 'final/final.mp4':
            return result
        receipt, _, receipt_before = _file(root, job['id'], str(path.with_name('final.json')), references, None)
        saved = json.loads(receipt.read_text(encoding='utf-8'))
        meta = final['metadata']
        checked = probe(path)  # ffprobe + full local decode; never downloads.
        sources = []
        for clip in job['clips']:
            asset = clip['output_video']
            canonical = any(a['clip_id'] == clip['id'] and a['output_asset_id'] == clip['output_asset_id']
                            and a.get('canonical_at') and a['status'] == 'COMPLETED' for a in job['attempts'])
            if clip['status'] != 'COMPLETED' or not asset or asset['status'] != 'COMPLETED' or not canonical:
                return result
            sources.append(dict(position=clip['position'], asset_id=asset['id'], media_id=asset['flow_media_id'], sha256=asset['metadata'].get('sha256')))
        if (not sources or saved.get('sources') != sources or meta.get('sources') != sources
                or saved.get('sha256') != checked['sha256'] or meta.get('sha256') != checked['sha256']
                or meta.get('size_bytes') != checked['size_bytes'] or _identity(before) != _identity(path.stat())
                or _identity(receipt_before) != _identity(receipt.stat())):
            return result
        result.update(decision='ELIGIBLE', reason=None, preserved_final=dict(asset_id=final['id'],
                      relative_path=job['id']+'/'+relative, sha256=checked['sha256'], size_bytes=checked['size_bytes'],
                      receipt_sha256=_hash(receipt), identity=_identity(before)))
    except (OSError, ValueError, TypeError, KeyError):
        return result

    def candidate(path_value, category, owner=None, asset=None):
        label = dict(asset_id=asset['id'] if asset else None, category=category, relative_path=None)
        try:
            path, relative, before = _file(root, job['id'], path_value, references, owner)
            label['relative_path'] = job['id']+'/'+relative
            expected_prefix = {'IMAGE': 'generated/', 'CLIP': 'clips/', 'TEMP': 'final/'}[category]
            if not relative.startswith(expected_prefix):
                raise _FileReason('UNEXPECTED_LAYOUT')
            if asset and (asset['status'] != 'COMPLETED' or asset['metadata'].get('size_bytes') != before.st_size
                          or asset['metadata'].get('sha256') != _hash(path)):
                raise _FileReason('ASSET_UNVERIFIED')
            if category == 'TEMP':
                # Only finalizer-owned, older-than-published-final files are proven obsolete.
                if before.st_mtime_ns > result['preserved_final']['identity'][3]:
                    raise _FileReason('TEMP_NOT_OBSOLETE')
                match = re.fullmatch(r'normalized-(\d{3})\.mp4', path.name)
                if match:
                    if int(match[1]) >= len(job['clips']):
                        raise _FileReason('UNKNOWN_TEMP')
                    probe(path)
                elif path.name not in ('final.part.mp4', 'final.part.json'):
                    raise _FileReason('UNKNOWN_TEMP')
            digest = _hash(path)
            if _identity(before) != _identity(path.stat()):
                raise _FileReason('FILE_CHANGED')
            result['candidates'].append({**label, 'size_bytes': before.st_size, 'sha256': digest, 'identity': _identity(before)})
        except (OSError, ValueError, TypeError) as exc:
            # Only internal categories, never raw exceptions or external paths.
            reason = exc.code if isinstance(exc, _FileReason) else 'OWNERSHIP_OR_FILE_UNVERIFIED'
            result['exclusions'].append({**label, 'reason': reason})

    for asset in job['assets']:
        if asset['kind'] in ('GENERATED_IMAGE', 'CLIP') and asset['local_path'] and asset['metadata'].get('local_cleanup', {}).get('state') != 'CLEANED':
            candidate(asset['local_path'], 'IMAGE' if asset['kind'] == 'GENERATED_IMAGE' else 'CLIP', ('production_asset', asset['id']), asset)
    # No recursive scan: only known finalizer artifacts beside the verified final.
    try:
        for entry in sorted(path.parent.iterdir()):
            if entry.name in ('final.mp4', 'final.json'):
                continue
            candidate(str(entry), 'TEMP')
    except OSError:
        result['exclusions'].append(dict(asset_id=None, relative_path=None, category='TEMP', reason='DIRECTORY_UNREADABLE'))
    return result


async def _snapshot_scope(scope):
    if schema._db_lock.locked():
        raise retention.CleanupValidationError('Agent đang xử lý dữ liệu. Hãy kiểm tra lại sau.', 409, 'DATA_BUSY')
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN')
        try:
            return await snapshot_with_db(db, scope)
        finally:
            await db.rollback()


async def snapshot_with_db(db, scope, cleanup_run_id=None):
    batch_state = None
    missing_items = []
    if 'input_batch_id' in scope:
        bid = scope['input_batch_id']
        batch = await production._one(db, 'SELECT id,name FROM production_input_batch WHERE id=?', (bid,))
        if not batch:
            raise retention.CleanupValidationError('Không tìm thấy lô.', 404, 'SCOPE_NOT_FOUND')
        items = await production._rows(db, 'SELECT id,job_id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (bid,))
        ids = [i['job_id'] for i in items if i['job_id']]
        missing_items = [i['id'] for i in items if not i['job_id']]
        # Include orphaned ownership evidence rather than silently reporting only linked rows.
        owned = await production._rows(db, '''SELECT DISTINCT a.job_id FROM production_asset a
            JOIN production_input_asset i ON json_extract(a.metadata,'$.input_asset_id')=i.id
            WHERE i.input_batch_id=? ORDER BY a.job_id''', (bid,))
        unlinked = [r['job_id'] for r in owned if r['job_id'] not in ids]
        ids.extend(unlinked)
        batch_state = await production_input._materialization_state(db, bid)
        resolved = dict(input_batch_id=bid, name=batch['name'], job_ids=ids, input_item_count=len(items), unmaterialized_item_ids=missing_items, unlinked_job_ids=unlinked)
    else:
        ids = sorted(scope['job_ids'])
        resolved = dict(job_ids=ids)
    jobs = [await production._get_job(db, jid) for jid in ids]
    if 'job_ids' in scope and any(j is None for j in jobs):
        raise retention.CleanupValidationError('Một job được chọn không tồn tại.', 404, 'SCOPE_NOT_FOUND')
    references = defaultdict(set)
    for table in ('production_asset', 'production_input_asset', 'production_preset_asset'):
        for row in await production._rows(db, f'SELECT id,local_path FROM {table} WHERE local_path IS NOT NULL'):
            try:
                references[_key(row['local_path'])].add((table, row['id']))
            except (OSError, RuntimeError, ValueError):
                raise retention.CleanupValidationError('Cannot verify stored file ownership.', 409, 'OWNERSHIP_UNRESOLVED') from None
    results = []
    for jid, job in zip(ids, jobs):
        row = dict(job_id=jid, name=job['name'] if job else '', decision='BLOCKED', reason='NOT_COMPLETED', preserved_final=None, candidates=[], exclusions=[])
        if not job or batch_state == 'UNKNOWN':
            row.update(decision='UNRESOLVED', reason='INCONSISTENT_BATCH')
        elif job['status'] == 'COMPLETED':
            parents = await production._rows(db, '''SELECT input_batch_id FROM production_input_batch_item WHERE job_id=?
                UNION SELECT i.input_batch_id FROM production_asset a JOIN production_input_asset i
                ON json_extract(a.metadata,'$.input_asset_id')=i.id WHERE a.job_id=?''', (jid,jid))
            parent_states = [await production_input._materialization_state(db, p['input_batch_id']) for p in parents]
            if 'UNKNOWN' in parent_states:
                row.update(decision='UNRESOLVED', reason='INCONSISTENT_BATCH')
                results.append(row)
                continue
            asset_busy = any(a['metadata'].get('download_status') == 'PROCESSING' or
                (a['metadata'].get('local_cleanup', {}).get('state') == 'PENDING'
                 and a['metadata']['local_cleanup'].get('run_id') != cleanup_run_id) for a in job['assets'])
            active = (asset_busy or job['boundary_state'] or job['error'] or any(a['status'] in ('PENDING','PROCESSING') or
                      (a['external_operation_id'] and a['status'] != 'COMPLETED') for a in job['attempts']))
            active = active or await production._one(db, '''SELECT 1 FROM production_batch_item i JOIN production_batch b ON b.id=i.batch_id
                WHERE i.job_id=? AND (b.completed_at IS NULL OR i.dispatched_at IS NULL)''', (jid,))
            active = active or await production._one(db, '''SELECT 1 FROM request WHERE status IN ('PENDING','PROCESSING') AND
                (video_id=? OR id IN (SELECT request_id FROM production_attempt WHERE job_id=?)
                 OR id IN (SELECT current_request_id FROM production_clip WHERE job_id=?))''', (job['flowkit_video_id'], jid, jid))
            if active:
                row['reason'] = 'IN_FLIGHT_OR_UNKNOWN_OPERATION'
            else:
                row['_verify_files'] = True
        results.append(row)
    result = dict(preview_only=True, executable=False, version=VERSION, scope=resolved,
                  coverage_complete=not missing_items and batch_state != 'UNKNOWN' and all(j is not None for j in jobs), jobs=results)
    fingerprint = retention._sha(dict(snapshot=result, db_jobs=jobs, batch_state=batch_state,
        references=[(key, sorted(owners)) for key, owners in sorted(references.items())]))
    return result, jobs, references, fingerprint


async def preview_scope(scope):
    # File decoding must not hold the shared DB lock or pause unrelated production work.
    result, jobs, references, snapshot_fingerprint = await _snapshot_scope(scope)
    results = result['jobs']
    for index, row in enumerate(results):
        if row.pop('_verify_files', False):
            results[index] = await asyncio.to_thread(_inspect_files, jobs[index], references)
    # Recheck authoritative state after potentially slow local IO. Fail closed on any drift.
    _, _, _, current_fingerprint = await _snapshot_scope(scope)
    if current_fingerprint != snapshot_fingerprint:
        raise retention.CleanupValidationError('State changed during preview. Check again.', 409, 'PREVIEW_CHANGED')
    candidates = [f for r in results for f in r['candidates']]
    result['summary'] = dict(selected_jobs=len(results), eligible_jobs=sum(r['decision']=='ELIGIBLE' for r in results),
        blocked_jobs=sum(r['decision']=='BLOCKED' for r in results), unresolved_jobs=sum(r['decision']=='UNRESOLVED' for r in results),
        unresolved_input_items=len(result['scope'].get('unmaterialized_item_ids', [])), preserved_finals=sum(r['preserved_final'] is not None for r in results),
        candidate_bytes=sum(f['size_bytes'] for f in candidates), images=sum(f['category']=='IMAGE' for f in candidates),
        clips=sum(f['category']=='CLIP' for f in candidates), temps=sum(f['category']=='TEMP' for f in candidates),
        excluded_files=sum(len(r['exclusions']) for r in results))
    # Bind both public file identity and private DB state; never expose credentials/URLs.
    result['fingerprint'] = retention._sha(dict(preview=result, source_snapshot=snapshot_fingerprint))
    return result
