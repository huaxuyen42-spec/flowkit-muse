"""Production-only finalization; generated media and queue rows are never changed."""
import json
import os
from contextlib import contextmanager

from agent.db import production
from agent.db.production_workflow import transaction, _update, _state, _new_attempt
from agent.models.production import ProductionAssetCreate
from agent.services import production_assets as assets
from agent.services.post_process import merge_videos


@contextmanager
def output_lock(job_id):
    """OS lock survives overlapping ticks and releases automatically on process death.

    Persistent progress is in SQLite/files; this lock only serializes local writers.
    """
    root = assets.job_dir(job_id)
    root.mkdir(parents=True, exist_ok=True)
    path = assets.confined(job_id, root / '.finalize.lock')
    with path.open('a+b') as handle:
        if path.stat().st_size == 0:
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _canonical_sources(job):
    if job.get('review_mode') == 'PHASED':
        snapshot = (job.get('final_video') or {}).get('metadata', {}).get('phased_sources')
        actual = [(c['id'], c['position'], c['output_asset_id']) for c in sorted(job['clips'], key=lambda c: c['position'])]
        if not snapshot or actual != [(s['clip_id'], s['position'], s['asset_id']) for s in snapshot]:
            return False
    if not job['clips']:
        return False
    for clip in job['clips']:
        asset = clip.get('output_video')
        canonical = next((attempt for attempt in job['attempts']
                          if attempt.get('clip_id') == clip['id']
                          and attempt.get('output_asset_id') == clip.get('output_asset_id')
                          and attempt.get('canonical_at')), None)
        if (clip['status'] != 'COMPLETED' or not asset or asset['status'] != 'COMPLETED'
                or not canonical or not (asset.get('flow_media_id') or asset.get('local_path'))):
            return False
    return True


async def inspect(job_id):
    """Read and validate canonical sources without allocating final output state."""
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'JOB',job_id): return None
        from agent.db.production_management import cleanup_pending
        if await cleanup_pending(db, job_id): return None
        job = await production._get_job(db, job_id)
        if not job or job['current_stage'] != 'FINALIZING' or job['status'] not in ('FINALIZING', 'WAITING_CONNECTION'):
            return None
        if not _canonical_sources(job):
            raise assets.OutputError('Finalization requires all current clip generations to be completed.')
        return job


async def begin(job_id, expected_clips=None):
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'JOB',job_id): return None
        from agent.db.production_management import cleanup_pending
        if await cleanup_pending(db, job_id): return None
        job = await production._get_job(db, job_id)
        if not job or job['current_stage'] != 'FINALIZING' or job['status'] not in ('FINALIZING', 'WAITING_CONNECTION'):
            return None
        if expected_clips is not None and [c['id'] for c in job['clips']] != expected_clips:
            return None
        if not _canonical_sources(job):
            raise assets.OutputError('Finalization requires all current clip generations to be completed.')
        await _state(db, job_id, 'FINALIZING', 'FINALIZING')
        final_id = job['final_video_asset_id']
        if not final_id:
            final_id = await production._insert_asset(db, job_id, ProductionAssetCreate(kind='FINAL_VIDEO'))
            await _update(db, 'production_job', job_id, final_video_asset_id=final_id)
        attempts = [a for a in job['attempts'] if a['stage'] == 'FINALIZING']
        if attempts and attempts[-1]['status'] in ('PENDING', 'PROCESSING'):
            attempt_id = attempts[-1]['id']
        else:
            attempt_id = await _new_attempt(db, job_id, 'FINALIZING', output_asset_id=final_id)
        await _update(db, 'production_attempt', attempt_id, status='PROCESSING', error=None)
        await _update(db, 'production_asset', final_id, status='PROCESSING')
        return job, final_id, attempt_id


def compatible(metadata):
    first = metadata[0]
    return all(m['video'] == first['video'] and m['audio'] == first['audio'] for m in metadata)


def validate_duration(metadata, expected):
    # Video track durations avoid accumulating AAC padding across clips.
    tolerance = max(0.25, expected * 0.02)
    if abs(metadata['duration'] - expected) > tolerance:
        raise assets.OutputError('Final video duration does not match the ordered clips.')


def normalize(paths, metadata, directory):
    first = metadata[0]
    width, height = first['width'] // 2 * 2, first['height'] // 2 * 2
    fps = first['video']['avg_frame_rate']
    audio = any(m['audio_present'] for m in metadata)
    result = []
    for n, (path, meta) in enumerate(zip(paths, metadata)):
        dest = directory / f'normalized-{n:03d}.mp4'
        cmd = ['ffmpeg', '-v', 'error', '-y', '-i', str(path)]
        if audio and not meta['audio_present']:
            cmd += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
        cmd += ['-map', '0:v:0', '-vf',
                f'scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},setpts=PTS-STARTPTS',
                '-c:v', 'libx264', '-preset', 'medium', '-crf', '18', '-pix_fmt', 'yuv420p',
                '-video_track_timescale', '90000']
        if audio:
            cmd += ['-map', '0:a:0' if meta['audio_present'] else '1:a:0',
                    '-af', 'aresample=48000:async=1:first_pts=0,apad',
                    '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2']
        else:
            cmd += ['-an']
        cmd += ['-t', str(meta['duration']), '-movflags', '+faststart', str(dest)]
        assets.command(cmd)
        checked = assets.probe(dest)
        validate_duration(checked, meta['duration'])
        result.append(dest)
    return result


def assemble(job_id, paths, metadata, source_manifest):
    directory = assets.confined(job_id, assets.job_dir(job_id) / 'final')
    directory.mkdir(parents=True, exist_ok=True)
    final = assets.confined(job_id, directory / 'final.mp4')
    receipt = assets.confined(job_id, directory / 'final.json')
    expected = sum(m['duration'] for m in metadata)
    # Receipt binds the final to source identity, order, bytes and final bytes.
    # It is written before the atomic final rename, closing the file/DB crash gap.
    try:
        saved = json.loads(receipt.read_text(encoding='utf-8'))
        checked = assets.probe(final)
        validate_duration(checked, expected)
        if saved['sources'] == source_manifest and saved['sha256'] == checked['sha256']:
            return final, {**checked, 'sources': source_manifest, 'concat_mode': saved['concat_mode']}
    except (OSError, ValueError, KeyError):
        pass
    temp = assets.confined(job_id, directory / 'final.part.mp4')
    mode = 'copy' if compatible(metadata) else 'normalized'
    inputs = paths if mode == 'copy' else normalize(paths, metadata, directory)
    if not merge_videos([p.as_posix() for p in inputs], temp.as_posix()):
        raise assets.OutputError('Concat failed. Downloaded clips are preserved; Run again to retry concat.')
    checked = assets.probe(temp)
    validate_duration(checked, expected)
    if checked['audio_present'] != any(m['audio_present'] for m in metadata):
        raise assets.OutputError('Final video audio layout does not match the clips.')
    record = {'sources': source_manifest, 'sha256': checked['sha256'], 'concat_mode': mode}
    receipt_temp = assets.confined(job_id, directory / 'final.part.json')
    receipt_temp.write_text(json.dumps(record, indent=2), encoding='utf-8')
    # Publish in complete's DB transaction, serialized against deletion fences.
    return temp, {**checked, 'sources': source_manifest, 'concat_mode': mode}


async def complete(job_id, final_id, attempt_id, path, metadata):
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db, 'JOB', job_id) or not await production._get_job(db, job_id):
            return
        if await fenced(db, 'ATTEMPT', attempt_id) or not await production._one(db,
                'SELECT 1 FROM production_attempt WHERE id=? AND job_id=? AND output_asset_id=?', (attempt_id,job_id,final_id)):
            return
        if path.name == 'final.part.mp4':
            receipt = assets.confined(job_id, path.with_name('final.part.json'))
            receipt.replace(assets.confined(job_id, path.with_name('final.json')))
            final = assets.confined(job_id, path.with_name('final.mp4'))
            path.replace(final)
            path = final
        await _update(db, 'production_asset', final_id, local_path=str(path), status='COMPLETED',
                      metadata=json.dumps({**metadata, 'download_status': 'COMPLETED'}))
        await _update(db, 'production_attempt', attempt_id, status='COMPLETED', error=None)
        await _state(db, job_id, 'COMPLETED', 'FINALIZING')


async def finalize_job(job_id, client, *, require_bound=False):
    with output_lock(job_id) as locked:
        if not locked:
            return
        attempt_id = final_id = None
        job = None
        try:
            job = await production.get_job(job_id)
            job = await inspect(job_id)
            if not job:
                return
            paths, metadata, sources = [], [], []
            for clip in sorted(job['clips'], key=lambda c: c['position']):
                path, meta = await assets.ensure_clip(job, clip, client, require_bound=require_bound)
                paths.append(path); metadata.append(meta)
                sources.append(dict(position=clip['position'], asset_id=clip['output_asset_id'],
                                    media_id=clip['output_video']['flow_media_id'], sha256=meta['sha256']))
            started = await begin(job_id, [c['id'] for c in job['clips']])
            if not started:
                return
            _, final_id, attempt_id = started
            path, meta = await assets.blocking(assemble, job_id, paths, metadata, sources)
            await complete(job_id, final_id, attempt_id, path, meta)
        except Exception as exc:
            message = str(exc) if isinstance(exc, assets.OutputError) else 'Finalization failed. Check local storage/media tools and Run again; generation is preserved.'
            waiting = isinstance(exc, assets.ConnectionRequired)
            item_status = 'PENDING' if waiting else 'FAILED'
            async with transaction() as db:
                from agent.services.production_lifecycle import fenced
                if await fenced(db, 'JOB', job_id): return
                if attempt_id and (await fenced(db, 'ATTEMPT', attempt_id) or not await production._one(db, 'SELECT 1 FROM production_attempt WHERE id=?', (attempt_id,))): return
                if not attempt_id:
                    current = await production._get_job(db, job_id)
                    if not current or not job or [c['id'] for c in current['clips']] != [c['id'] for c in job['clips']]: return
                if final_id:
                    await _update(db, 'production_asset', final_id, status=item_status)
                if attempt_id:
                    await _update(db, 'production_attempt', attempt_id, status=item_status, error=message)
                await _state(db, job_id, 'WAITING_CONNECTION' if waiting else 'FAILED', 'FINALIZING', message)
        finally:
            async with transaction() as db:
                from agent.services.production_lifecycle import fenced
                deleted = await fenced(db, 'JOB', job_id) or (attempt_id and await fenced(db, 'ATTEMPT', attempt_id))
            if deleted:
                # Only this writer's staging names; never a retained Final.
                directory = assets.confined(job_id, assets.job_dir(job_id) / 'final')
                for name in ('final.part.mp4', 'final.part.json', *(f'normalized-{n:03d}.mp4' for n in range(len(job['clips']) if job else 0))):
                    try:
                        assets.confined(job_id, directory / name).unlink(missing_ok=True)
                    except OSError:
                        pass  # Cleanup receipt reports possible live-writer residue.
