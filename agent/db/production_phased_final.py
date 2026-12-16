"""Explicit, atomic finalization admission; generation is never queued here.

PHASED keeps its Flow contract unchanged. HYBRID (Task 03B) enters with the
same atomic admission, snapshot and FINAL lock, consuming verified local
Google Vids MP4s — no Flow media UUID and no LAB connectivity required.
"""
from pathlib import Path

from agent.db import production
from agent.db.production_phased import PhasedError
from agent.db.production_management import cleanup_pending
from agent.db.production_workflow import transaction, _update, _new_attempt
from agent.models.production import ProductionAssetCreate


async def _hybrid_eligibility(db, job):
    """Final admission for the Google Vids lane (Task 03B): every clip must
    have a selected, verified local Vids MP4 and NO unresolved task. The
    selected version — not the newest one — is what the finalizer consumes."""
    from agent.db.production_phased_video import _versions, _unresolved
    clips = sorted(job['clips'], key=lambda c: c['position'])
    config = await production._one(db, 'SELECT json_array_length(b.clip_prompts) AS clip_count FROM production_input_batch b JOIN production_input_batch_item i ON i.input_batch_id=b.id WHERE i.job_id=?', (job['id'],))
    # JSON prompts (Flow x Muse) give each product its own clip count; COMMON uses the batch count.
    expected = len(clips) if job.get('video_prompt_mode') == 'JSON' else config['clip_count'] if config else None
    if not clips or expected is None or len(clips) != expected or [c['position'] for c in clips] != list(range(1, len(clips) + 1)):
        return False, 'Chưa đủ clip', []
    snapshot = []
    for clip in clips:
        versions = await _versions(db, job, clip)
        chosen = next((v for v in versions if v['asset_id'] == clip['output_asset_id']), None)
        chosen_ready = chosen if chosen and chosen['status'] == 'READY' else None
        asset = clip.get('output_video')
        if (any(_unresolved(v, clip, chosen=chosen_ready) for v in versions)
                or clip['status'] != 'COMPLETED' or not chosen_ready
                or not chosen_ready['_attempt'].get('canonical_at') or not asset or asset['status'] != 'COMPLETED'
                or asset['job_id'] != job['id']
                or not (asset.get('local_path') and Path(asset['local_path']).is_file())):
            return False, 'Chưa đủ clip', []
        snapshot.append(dict(clip_id=clip['id'], position=clip['position'], asset_id=asset['id'], version=chosen_ready['version']))
    return True, 'Sẵn sàng ghép', snapshot


async def eligibility(db, job):
    from agent.db.production_phased_video import _versions, _unresolved
    if production.waiting_video_prompts(job):
        return False, 'Chờ nhập JSON video', []
    if job['execution_target'] == 'FINAL' or job.get('final_video_asset_id'):
        return False, {'COMPLETED': 'Đã hoàn thành', 'FAILED': 'Ghép lỗi'}.get(job['status'], 'Đang ghép'), []
    if job['review_mode'] == 'HYBRID':
        # Stale image-stage FAILED/WAITING_CONNECTION on a job whose image is already
        # approved and whose clips are all verified local MP4s must not block Final;
        # only an active image generation, Final lock, archive or cleanup fences it.
        active_image = any(
            a['stage'] == 'GENERATING_IMAGE' and a['status'] in ('PENDING', 'PROCESSING')
            and not a.get('superseded_by_attempt_id')
            for a in (job.get('attempts') or [])
        )
        if (job['status'] in ('COMPLETED', 'FINALIZING') or active_image
                or job.get('archived_at') or await cleanup_pending(db, job['id'])):
            return False, 'Chưa đủ clip', []
        return await _hybrid_eligibility(db, job)
    if (job['review_mode'] != 'PHASED' or job['execution_target'] != 'CLIPS'
            or job['boundary_state'] != 'CLIPS_READY' or job['status'] != 'DRAFT'
            or job.get('archived_at') or await cleanup_pending(db, job['id'])):
        return False, 'Chưa đủ clip', []
    clips = sorted(job['clips'], key=lambda c: c['position'])
    config = await production._one(db, 'SELECT json_array_length(b.clip_prompts) AS clip_count FROM production_input_batch b JOIN production_input_batch_item i ON i.input_batch_id=b.id WHERE i.job_id=?', (job['id'],))
    expected = len(clips) if job.get('video_prompt_mode') == 'JSON' else config['clip_count'] if config else None
    if not clips or expected is None or len(clips) != expected or [c['position'] for c in clips] != list(range(1, len(clips) + 1)):
        return False, 'Chưa đủ clip', []
    snapshot = []
    for clip in clips:
        versions = await _versions(db, job, clip)
        chosen = next((v for v in versions if v['asset_id'] == clip['output_asset_id']), None)
        asset = clip.get('output_video')
        if (clip['status'] != 'COMPLETED' or not chosen or chosen['status'] != 'READY'
                # Independent historical requests do not own the selected source.
                # Their results may arrive later without changing this Final snapshot.
                or any(_unresolved(v, clip) and (
                    not v['_attempt'].get('independent_generation')
                    or v['_attempt']['request_id'] == clip['current_request_id']) for v in versions)
                or not chosen['_attempt'].get('canonical_at') or not asset or asset['status'] != 'COMPLETED'
                or asset['job_id'] != job['id']
                or not (asset.get('remote_url') or (asset.get('local_path') and Path(asset['local_path']).is_file()))):
            return False, 'Chưa đủ clip', []
        snapshot.append(dict(clip_id=clip['id'], position=clip['position'], asset_id=asset['id'], version=chosen['version']))
    return True, 'Sẵn sàng ghép', snapshot


async def start(batch_id):
    started = []
    retried = []
    async with transaction() as db:
        batch = await production._one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch:
            raise PhasedError('Không tìm thấy lô.', 404)
        if batch['review_mode'] not in ('PHASED', 'HYBRID'):
            raise PhasedError('Chỉ áp dụng cho lô PHASED hoặc HYBRID.')
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        for item in await production._rows(db, 'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,)):
            job = await production._get_job(db, item['job_id']) if item['job_id'] else None
            if not job:
                continue
            eligible, _, snapshot = await eligibility(db, job)
            if not eligible:
                continue
            final_id = await production._insert_asset(db, job['id'], ProductionAssetCreate(
                kind='FINAL_VIDEO', metadata={'phased_sources': snapshot}))
            await _new_attempt(db, job['id'], 'FINALIZING', output_asset_id=final_id)
            # FINAL locks the existing clip selection API. The finalizer consumes
            # these exact output_asset_ids in position order, never newest versions.
            await _update(db, 'production_job', job['id'], execution_target='FINAL',
                          status='FINALIZING', current_stage='FINALIZING', boundary_state=None,
                          final_video_asset_id=final_id, error=None)
            started.append(job['id'])
        # Hybrid retry: a FAILED finalize is local work only (FFmpeg/verify) — the
        # same explicit button re-arms it; no generation is ever re-queued here.
        if batch['review_mode'] == 'HYBRID':
            for item in await production._rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,)):
                job = await production._get_job(db, item['job_id']) if item['job_id'] else None
                if not job or job['id'] in started:
                    continue
                if job['status'] != 'FAILED' or job['current_stage'] != 'FINALIZING' or not job.get('final_video_asset_id'):
                    continue
                if await cleanup_pending(db, job['id']):
                    continue
                final = next((a for a in job['assets'] if a['id'] == job['final_video_asset_id']), None)
                if not final or final['status'] == 'COMPLETED':
                    continue
                await _update(db, 'production_asset', final['id'], status='PROCESSING')
                attempts = [a for a in job['attempts'] if a['stage'] == 'FINALIZING']
                if attempts:
                    await _update(db, 'production_attempt', attempts[-1]['id'], status='PROCESSING', error=None)
                await _update(db, 'production_job', job['id'], status='FINALIZING', error=None)
                retried.append(job['id'])
    from agent.db.production_phased_video import review
    result = await review(batch_id)
    return {**result, 'started_job_ids': started, 'retried_job_ids': retried}
