"""PHASED clip versions; existing slot output_asset_id is the durable selection."""
import json
from agent.db import crud, schema, production_phased as images
from agent.db.production import _get_job, _one, _rows
from agent.db.production_vids_accounts import attempt_provenance
from agent.db.production_workflow import transaction, _queue, _update, HOLD, POLL_WAIT, VERIFYING, UNKNOWN
from agent.worker._parsing import _is_uuid


async def _vids_task(db, attempt_id):
    return await _one(db, 'SELECT * FROM production_vids_task WHERE attempt_id=?', (attempt_id,))


async def _muse_task(db, attempt_id):
    return await _one(db, 'SELECT * FROM production_muse_task WHERE attempt_id=?', (attempt_id,))


def _muse_account(task):
    """The account a Muse task was pinned to. The gateway runs a pinned task only
    on that account (flowkit-patch), so the requested account is the executor."""
    return {'account_id': task['account_id'], 'label': task['account_label'],
            'sent': None if task['sent'] is None else bool(task['sent'])}


def _external(version):
    """The Hybrid-lane task row of a version (Google Vids or Muse), if any."""
    return version.get('_vids') or version.get('_muse')


async def _versions(db, job, clip):
    assets = {a['id']: a for a in job['assets']}
    # Raw clip prompt: the rebuild base. effective_prompt is the already-built
    # text (audio suffix appended); prefilling it would double-append on resubmit.
    base_prompt = clip.get('prompt')
    result = []
    for attempt in job['attempts']:
        if attempt['clip_id'] != clip['id'] or attempt['stage'] != 'GENERATING_CLIPS':
            continue
        # Google Vids lane (Task 02B): no Flow request row and no Flow media UUID.
        # Status and preview come from the vids task row plus the verified local file.
        if not attempt['request_id']:
            task = await _vids_task(db, attempt['id'])
            muse = None if task else await _muse_task(db, attempt['id'])
            row = task or muse
            if not row:
                continue
            asset = assets.get(attempt['output_asset_id'])
            if row['status'] == 'COMPLETED' and asset and asset['status'] == 'COMPLETED':
                status, url = 'READY', f"/api/production/assets/{asset['id']}/file"
            elif row['status'] == 'FAILED':
                status, url = 'FAILED', None
            elif row['status'] == 'UNKNOWN':
                status, url = 'UNKNOWN', None
            else:
                status, url = 'GENERATING', None
            result.append(dict(asset_id=attempt['output_asset_id'], version=attempt['attempt_number'],
                               status=status, url=url, prompt=row['prompt'] or base_prompt,
                               account=attempt_provenance(task) if task else _muse_account(muse),
                               _request=None, _attempt=attempt, _vids=task, _muse=muse))
            continue
        req = await _one(db, 'SELECT * FROM request WHERE id=?', (attempt['request_id'],))
        asset = assets.get(attempt['output_asset_id'])
        status = images._version_status(asset, req)
        # Unresolved dispatch always wins over a stale cached asset.
        if attempt.get('abandoned_at'):
            status = 'ABANDONED'
        elif not req or (req.get('error_message') or '').startswith((HOLD, POLL_WAIT, VERIFYING, UNKNOWN)):
            status = 'UNKNOWN'
        elif req['status'] in ('PENDING', 'PROCESSING'):
            status = 'GENERATING'
        url = None
        if status == 'READY' and asset:
            url = (f"/api/production/assets/{asset['id']}/file" if asset['download_status'] == 'COMPLETED'
                   else asset.get('remote_url'))
        # The prompt actually used by each version: a request-local override wins,
        # otherwise the clip prompt shared by every non-overridden version.
        result.append(dict(asset_id=attempt['output_asset_id'], version=attempt['attempt_number'],
                            status=status, url=url,
                            historical=bool(attempt.get('historical_result')),
                           prompt=(req.get('edit_prompt') or base_prompt) if req else base_prompt,
                           _request=req, _attempt=attempt))
    return result


def _chosen_ready(versions, clip):
    if not clip.get('output_asset_id'):
        return None
    return next((v for v in versions if v['status'] == 'READY' and v['asset_id'] == clip['output_asset_id']), None)


def _unresolved(version, clip, *, chosen=None):
    if version['_attempt'].get('superseded_by_attempt_id'):
        return False
    external = _external(version)
    if external:
        # Active in-flight tasks always fence the clip. An older historical UNKNOWN
        # never blocks a strictly newer selected READY version of the same clip.
        if external['status'] in ('PENDING', 'SUBMITTED'):
            return True
        if external['status'] == 'UNKNOWN':
            return not (chosen and chosen['version'] > version['version'])
        return False
    req = version['_request'] or {}
    return (req.get('status') in ('PENDING', 'PROCESSING')
            or (version['status'] == 'UNKNOWN' and req.get('id') == clip['current_request_id']))


def _blocked(job, clip, versions):
    if job.get('review_mode') == 'HYBRID':
        # Vids/Muse lane: regenerate into new versions is allowed once the
        # previous task is terminal; Final-locked jobs and unresolved tasks fence the slot.
        if job.get('execution_target') == 'FINAL' or job.get('final_video_asset_id'):
            return 'Sản phẩm đã ghép Final.'
        if not job.get('approved_image_asset_id'):
            return 'Chưa có ảnh đã chốt; hãy chọn ảnh ở Quản lý ảnh trước.'
        chosen = _chosen_ready(versions, clip)
        if any(_unresolved(v, clip, chosen=chosen) for v in versions):
            if job.get('video_engine') == 'MUSE':
                return 'Chờ task Muse hiện tại hoàn tất.'
            return 'Chờ task Google Vids hiện tại hoàn tất.'
        return None
    if job['review_mode'] != 'PHASED' or job['execution_target'] != 'CLIPS' or job.get('archived_at'):
        return 'Job không ở giai đoạn quản lý clip.'
    if not job.get('approved_image_asset_id') or not versions:
        return 'Chưa có ảnh đã chốt hoặc clip đầu tiên.'
    if any(_unresolved(v, clip) for v in versions):
        return 'Chờ request clip hoàn tất trước khi đổi phiên bản đang dùng.'
    if not clip.get('flowkit_scene_id'):
        return 'Không có cảnh tương ứng.'
    return None


async def review(batch_id):
    async with schema._db_lock:
        db = await schema.get_db()
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch:
            return None
        groups = []
        for item in await _rows(db, 'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,)):
            job = await _get_job(db, item['job_id']) if item['job_id'] else None
            if not job or job['review_mode'] not in ('PHASED', 'HYBRID'):
                continue
            # PHASED reaches Tab 3 after continue-clips; HYBRID (Task 02B) enters
            # directly from the image boundary with the Vids lane.
            if job['review_mode'] != 'HYBRID' and job['execution_target'] not in ('CLIPS', 'FINAL'):
                continue
            hybrid = job['review_mode'] == 'HYBRID'
            clips = []
            for clip in job['clips']:
                versions = await _versions(db, job, clip)
                vids_state = None
                if hybrid:
                    vids_versions = [v for v in versions if _external(v)]
                    chosen = _chosen_ready(vids_versions, clip)
                    pending = [v for v in vids_versions if _unresolved(v, clip, chosen=chosen)]
                    if pending:
                        vids_state = 'GENERATING' if any(v['status'] == 'GENERATING' for v in pending) else 'UNKNOWN'
                        state = 'REGENERATING' if len(vids_versions) > 1 and vids_state == 'GENERATING' else vids_state
                    elif chosen:
                        state = 'READY'
                    elif vids_versions and all(v['status'] == 'FAILED' for v in vids_versions):
                        vids_state, state = 'FAILED', 'FAILED'
                    elif vids_versions:
                        vids_state, state = vids_versions[-1]['status'], vids_versions[-1]['status']
                    else:
                        state = 'NOT_STARTED'
                else:
                    active = next((v for v in versions if v['_request'] and v['_request']['id'] == clip['current_request_id']), None)
                    state = active['status'] if active else 'NOT_STARTED'
                    if state == 'GENERATING' and len(versions) > 1:
                        state = 'REGENERATING'
                block = _blocked(job, clip, versions)
                from agent.db.production_auto_retry import auto_streak
                latest_vids = next((v for v in reversed(versions) if v.get('_vids')), None)
                latest_muse = next((v for v in reversed(versions) if v.get('_muse')), None)
                abandoned = next((v['_attempt'] for v in reversed(versions) if v['status'] == 'ABANDONED'), None)
                auto_count = auto_streak(versions)
                current = next((v for v in versions if v['_attempt']['request_id'] == clip['current_request_id']), None)
                retry_queued = bool(current and current['_attempt'].get('auto_retry')
                                    and (current['_request'] or {}).get('status') == 'PENDING'
                                    and not (current['_request'] or {}).get('request_id'))
                clips.append(dict(clip_id=clip['id'], position=clip['position'],
                    name=f"Clip {item['position']}{chr(64 + clip['position'])}", status=state,
                    selected_asset_id=clip['output_asset_id'], block_reason=block,
                    prompt=clip.get('prompt'), auto_count=auto_count, retry_queued=retry_queued,
                    abandoned=None if not abandoned else dict(at=abandoned['abandoned_at'],
                        operation_id=abandoned['external_operation_id'], reason=abandoned['abandon_reason'],
                        after_seconds=abandoned['abandon_after_seconds']),
                    vids=None if not latest_vids else dict(
                        status=latest_vids['_vids']['status'], lab_status=latest_vids['_vids']['lab_status'],
                        lab_task_id=latest_vids['_vids']['lab_task_id'],
                        error_code=latest_vids['_vids']['error_code'], error_message=latest_vids['_vids']['error_message'],
                        account=latest_vids['account']),
                    muse=None if not latest_muse else dict(
                        status=latest_muse['_muse']['status'], gateway_status=latest_muse['_muse']['gateway_status'],
                        gateway_task_id=latest_muse['_muse']['gateway_task_id'],
                        error_code=latest_muse['_muse']['error_code'],
                        error_message=latest_muse['_muse']['error_message'],
                        scheduled_task=bool(latest_muse['_muse'].get('scheduled_task')),
                        account=latest_muse['account']),
                    versions=[{k: v for k, v in version.items() if not k.startswith('_')} for version in versions]))
            from agent.db.production_phased_final import eligibility
            # Task 03B: eligibility is provider-aware — HYBRID admits finalization
            # from verified local Vids MP4s with the same atomic snapshot contract.
            eligible, final_state, _ = await eligibility(db, job)
            groups.append(dict(job_id=job['id'], name=job['name'], position=item['position'],
                review_mode=job['review_mode'], video_engine=job.get('video_engine') or 'FLOW',
                final_eligible=eligible, final_state=final_state,
                source_url=f"/api/production/assets/{job['approved_image_asset_id']}/file",
                ready=bool(clips) and all(c['status'] == 'READY' and c['selected_asset_id'] for c in clips), clips=clips))
        from agent.db.production_video_abandon import operator_candidates
        unknown_ids = ([row['rid'] for row in await operator_candidates(db, batch_id)]
                       if batch['review_mode'] == 'PHASED' and batch['video_engine'] == 'FLOW' else [])
        return dict(batch_id=batch_id, groups=groups, eligible_count=sum(g['final_eligible'] for g in groups),
                    unknown_video_request_ids=unknown_ids)


async def _regeneration_state(db, job, clip, versions):
    current = next((v for v in versions if v['_attempt']['request_id'] == clip['current_request_id']), None)
    source = next((a for a in job['assets'] if a['id'] == job.get('approved_image_asset_id')), None)
    reason = None
    if job.get('review_mode') == 'HYBRID':
        return 'Google Vids adapter chưa sẵn sàng; chưa thể tạo clip.'
    if job['review_mode'] != 'PHASED' or job['execution_target'] != 'CLIPS' or job.get('archived_at'):
        reason = 'Job không ở giai đoạn quản lý clip; không thể thay clip khi ghép Final.'
    elif not source or source['status'] != 'COMPLETED':
        reason = 'Ảnh nguồn đã chốt không hợp lệ.'
    elif not clip.get('flowkit_scene_id'):
        reason = 'Không có cảnh tương ứng.'
    elif (clip['current_request_id'] or versions) and (not current or not current['_request']):
        reason = 'Không đọc được request/attempt hiện tại; chưa thể bảo đảm an toàn.'
    from agent.db import production_retarget
    media = await production_retarget.target_media(db, job, source)
    if reason is None and not media:
        reason = 'Ảnh nguồn chưa sẵn sàng trên project Flow hiện tại.'
    # Manual retries deliberately accept duplicate spend. Auto policy is checked
    # separately, in the transaction that creates the replacement request.
    target = None
    if reason is None:
        from agent.services.flow_client import get_flow_client
        try:
            target = await get_flow_client().manual_regenerate_target(
                job['flowkit_project_id'], job.get('flow_target'))
        except ValueError as exc:
            reason = str(exc)
    return dict(allowed=reason is None, reason=reason, requires_credit_ack=False,
                expected_request_id=clip['current_request_id'],
                asset_id=versions[-1]['asset_id'] if versions else None, _flow_target=target)


async def regeneration_check(batch_id, job_id, clip_id):
    async with schema._db_lock:
        db = await schema.get_db()
        item, job = await images._phased_job(db, batch_id, job_id)
        if item is None:
            raise images.PhasedError('Không tìm thấy lô.', 404)
        clip = next((c for c in job['clips'] if c['id'] == clip_id), None)
        if not clip:
            raise images.PhasedError('Clip không thuộc Job.', 404)
        state = await _regeneration_state(db, job, clip, await _versions(db, job, clip))
        state.pop('_flow_target')
        return state


_UNSET = object()


async def change(batch_id, job_id, clip_id, asset_id, *, regenerate=False,
                 expected_request_id=_UNSET, accept_unknown=False, prompt=None, auto=False):
    async with transaction() as db:
        item, job = await images._phased_job(db, batch_id, job_id)
        if item is None:
            raise images.PhasedError('Không tìm thấy lô.', 404)
        from agent.db import production_retarget
        await production_retarget.require_unlocked(db, batch_id)
        clip = next((c for c in job['clips'] if c['id'] == clip_id), None)
        if not clip:
            raise images.PhasedError('Clip không thuộc Job.', 404)
        if regenerate and job['review_mode'] == 'PHASED':
            from agent.db.production_phased_pause import is_paused
            if await is_paused(db, batch_id, 'video'):
                raise images.PhasedError('Đang tạm dừng tạo video cho lô này. Bấm Tiếp tục tạo video rồi thử lại.')
        versions = await _versions(db, job, clip)
        block = _blocked(job, clip, versions)
        if block and not regenerate:
            raise images.PhasedError(block)
        if regenerate:
            if auto:
                from agent.db.production_auto_retry import require_video_retry
                await require_video_retry(db, batch_id, clip, versions, expected_request_id)
            state = await _regeneration_state(db, job, clip, versions)
            if not state['allowed']:
                raise images.PhasedError(state['reason'])
            await _regenerate(db, job, clip, versions, state['_flow_target'],
                              prompt=(prompt or '').strip() or None, auto=auto)
        else:
            chosen = next((v for v in versions if v['asset_id'] == asset_id and v['status'] == 'READY'), None)
            if not chosen:
                raise images.PhasedError('Phiên bản clip không hợp lệ.')
            aid = chosen['_attempt']['id']
            await db.execute('UPDATE production_attempt SET canonical_at=NULL,superseded_by_attempt_id=? WHERE clip_id=? AND id<>?', (aid, clip_id, aid))
            await _update(db, 'production_attempt', aid, canonical_at=crud._now(), superseded_by_attempt_id=None)
            await _update(db, 'production_clip', clip_id, output_asset_id=asset_id,
                          current_request_id=chosen['_request']['id'], status='COMPLETED', error=None)
            # Let the existing reconciler determine readiness of all other slots.
            await _update(db, 'production_job', job_id, status='GENERATING_CLIPS', boundary_state=None, error=None)
    if not auto:
        return await review(batch_id)


async def _regenerate(db, job, clip, versions, target, prompt=None, auto=False):
    from agent.db import production_retarget
    source = next(a for a in job['assets'] if a['id'] == job['approved_image_asset_id'])
    media = await production_retarget.target_media(db, job, source)
    if not media:
        raise images.PhasedError('Ảnh nguồn chưa sẵn sàng trên project Flow hiện tại.')
    prefix = 'vertical' if job['orientation'] == 'VERTICAL' else 'horizontal'
    # An explicit click preserves unfinished requests as independent versions.
    await db.execute('''UPDATE production_attempt SET independent_generation=1
        WHERE clip_id=? AND superseded_by_attempt_id IS NULL AND canonical_at IS NULL
        AND status IN ('PENDING','PROCESSING')''', (clip['id'],))
    await _update(db, 'scene', clip['flowkit_scene_id'], **{
        f'{prefix}_image_media_id': media[0],
        f'{prefix}_image_url': media[1], f'{prefix}_video_status': 'PENDING'})
    # prompt is request-local: only this attempt's request row carries it; the
    # scene and the clip's stored prompt (history) stay untouched.
    await _queue(db, job, clip, 'GENERATING_CLIPS', independent=True, edit_prompt=prompt,
                 auto=auto, target=target)
    new = await _one(db, 'SELECT id,output_asset_id FROM production_attempt WHERE clip_id=? ORDER BY attempt_number DESC LIMIT 1', (clip['id'],))
    previous = next((v['_attempt']['id'] for v in versions
                     if v['_attempt']['request_id'] == clip['current_request_id']), None)
    await _update(db, 'production_attempt', new['id'], retry_of_attempt_id=previous)
    # Existing candidate metadata keeps this explicit manual action request-local.
    await _update(db, 'production_asset', new['output_asset_id'],
                  metadata=json.dumps({'manual_regenerate_target': target}))
    # Older releases cleared selection when queuing regeneration. Recover a
    # verified prior version on this explicit action, without touching its file.
    fallback = next((v for v in reversed(versions) if v['status'] == 'READY' and not v.get('historical')), None)
    if not clip.get('output_asset_id') and fallback:
        await _update(db, 'production_clip', clip['id'], output_asset_id=fallback['asset_id'])
        await _update(db, 'production_attempt', fallback['_attempt']['id'], canonical_at=crud._now())
    # Keep the selected asset and its canonical evidence until a replacement succeeds.
    await _update(db, 'production_job', job['id'], status='GENERATING_CLIPS', boundary_state=None, error=None)
