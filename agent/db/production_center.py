"""Read-only projections of user batches. Never dispatch, reconcile, or migrate."""
import hashlib
import json
from collections import defaultdict

from agent.db import schema
from agent.db.production import _rows


async def _catalog(db):
    # Read canonical selections, not every historical attempt/version.
    jobs = await _rows(db, """SELECT j.*, a.status AS image_status, f.status AS final_status
        FROM production_job j
        LEFT JOIN production_asset a ON a.id=j.generated_image_asset_id AND a.job_id=j.id
        LEFT JOIN production_asset f ON f.id=j.final_video_asset_id AND f.job_id=j.id""")
    # Task 14C FIX B: archived jobs (e.g. a COMPLETED job archived by cleanup, final
    # retained) live only in the Completed Videos library; they must never resurface as
    # an active Batch Center group (AUTO/PHASED/CUSTOM/LEGACY). Projection-only filter —
    # the rows are not deleted and stay served by /api/production/jobs.
    jobs = [job for job in jobs if not job['archived_at']]
    clips = defaultdict(list)
    for clip in await _rows(db, "SELECT job_id,position,prompt,status,updated_at FROM production_clip ORDER BY position"):
        clips[clip['job_id']].append(clip)
    by_id = {j['id']: j for j in jobs}
    for job in jobs:
        job['clips'] = clips[job['id']]
    seen = set()
    for item in await _rows(db, """SELECT i.job_id,i.last_error FROM production_batch_item i
            JOIN production_batch b ON b.id=i.batch_id ORDER BY b.created_at DESC,b.rowid DESC"""):
        if item['job_id'] in by_id and item['job_id'] not in seen:
            seen.add(item['job_id'])
            by_id[item['job_id']]['coordinator_error'] = item['last_error']
    members = defaultdict(list)
    for item in await _rows(db, 'SELECT input_batch_id,job_id FROM production_input_batch_item ORDER BY position'):
        members[item['input_batch_id']].append(item['job_id'])
    groups, owned = [], set()
    for plan in await _rows(db, 'SELECT * FROM production_input_batch'):
        ids = members[plan['id']]
        owned.update(i for i in ids if i)
        groups.append((dict(id=plan['id'], kind=plan['review_mode'],
                            video_engine=plan.get('video_engine', 'FLOW'), name=plan['name'],
                            created_at=plan['created_at'], updated_at=plan['updated_at'],
                            materialized=bool(plan['materialized_at']), expected=len(ids),
                            clip_count=len(json.loads(plan['clip_prompts']))),
                       [by_id[i] for i in ids if i in by_id]))
    # A bulk creation receipt is evidence of a Custom user group. A coordinator
    # batch is NOT: it may overlap others and only describes an execution pass.
    for receipt in await _rows(db, 'SELECT idempotency_key,result,created_at FROM production_bulk_receipt ORDER BY created_at,rowid'):
        # Cleanup keeps replay tombstones ({job_id}), not the original job snapshot.
        ids = [m.get('job_id') or m.get('id') or m.get('job', {}).get('id')
               for m in json.loads(receipt['result']).get('jobs', [])]
        current = [by_id[i] for i in dict.fromkeys(ids) if i in by_id and i not in owned]
        if not current:
            continue
        owned.update(j['id'] for j in current)
        key = hashlib.sha256(receipt['idempotency_key'].encode()).hexdigest()
        groups.append((dict(id=key, kind='CUSTOM', name='Custom · ' + current[0]['name'],
                            created_at=receipt['created_at'], updated_at=receipt['created_at'],
                            materialized=True, expected=len(current), clip_count=0), current))
    for job in jobs:
        if job['id'] not in owned:
            groups.append((dict(id=job['id'], kind='LEGACY', name=job['name'],
                                created_at=job['created_at'], updated_at=job['updated_at'],
                                materialized=True, expected=1, clip_count=0), [job]))
    return groups


def _summary(group, jobs):
    n = group['expected']
    images = sum(j['image_status'] == 'COMPLETED' for j in jobs)
    finals = sum(j['final_status'] == 'COMPLETED' for j in jobs)
    clips = [c for j in jobs for c in j['clips']]
    done = sum(c['status'] == 'COMPLETED' for c in clips)
    states = {j['status'] for j in jobs}
    # Job.error includes the worker's HOLD/UNKNOWN/VERIFYING explanation. Do not
    # interpret waiting as safe-to-retry; the center exposes navigation only.
    errors = [e for j in jobs for e in (j.get('error'), j.get('coordinator_error')) if e]
    uncertain = any(any(word in e.upper() for word in ('UNKNOWN', 'VERIFY', 'UNCONFIRMED', 'HOLD')) for e in errors)
    if uncertain or any(j.get('coordinator_error') for j in jobs) or 'FAILED' in states or any(c['status'] == 'FAILED' for c in clips):
        state = 'ATTENTION'
    elif 'WAITING_CONNECTION' in states:
        state = 'WAITING'
    elif states & {'PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING'}:
        state = 'RUNNING'
    elif n and len(jobs) == n and finals == n and states == {'COMPLETED'}:
        state = 'COMPLETED'
    elif not group['materialized']:
        state = 'DRAFT'
    elif jobs and all(j['status'] == 'DRAFT' and not j['boundary_state'] and not j['generated_image_asset_id'] for j in jobs):
        state = 'READY'
    else:
        state = 'REVIEW'
    tab = 'config'
    if state == 'COMPLETED':
        tab = 'finals'
    elif any(j['execution_target'] in ('CLIPS', 'FINAL') and (j['boundary_state'] or j['current_stage'] != 'DRAFT') for j in jobs):
        tab = 'videos'
    elif images or any(j['status'] != 'DRAFT' for j in jobs):
        tab = 'images'
    timestamps = [group['updated_at']] + [j['updated_at'] for j in jobs] + [c['updated_at'] for c in clips]
    return {**group, 'updated_at': max(timestamps), 'status': state, 'next_tab': tab,
            'can_clone': group['kind'] in ('AUTO', 'PHASED', 'HYBRID') or (0 < len(jobs) <= 100
                and len({j.get('video_model_key') for j in jobs}) == 1
                and all(j.get('review_mode', 'AUTO') == 'AUTO' for j in jobs)),
            'jobs_total': n, 'jobs_saved': len(jobs), 'images_completed': images,
            'clips_completed': done, 'clips_total': len(clips) if jobs else n * group['clip_count'],
            'finals_completed': finals, 'needs_verification': uncertain,
            'note': 'Có kết quả cần kiểm tra; mở lô không tự gửi lại yêu cầu.' if uncertain else
                    'Có Job/clip lỗi; xem chi tiết trước khi tiếp tục.' if state == 'ATTENTION' else
                    'Chờ kết nối hoặc xác minh; không tự thử lại.' if state == 'WAITING' else ''}


async def list_groups(search='', status='', kind='', sort='updated', limit=20, offset=0):
    async with schema._db_lock:
        groups = [_summary(g, jobs) for g, jobs in await _catalog(await schema.get_db())]
    query = search.casefold().strip()
    groups = [g for g in groups if (not query or query in g['name'].casefold() or query in g['id'])
              and (not status or g['status'] == status)
              and (not kind or (g['kind'] == 'HYBRID' and g.get('video_engine') == 'MUSE' if kind == 'MUSE' else g['kind'] == kind))]
    field = 'created_at' if sort == 'created' else 'name' if sort == 'name' else 'updated_at'
    groups.sort(key=lambda g: (g[field].casefold(), g['id']), reverse=sort != 'name')
    return dict(items=groups[offset:offset + limit], total=len(groups), offset=offset, limit=limit)


async def detail(kind, identifier):
    async with schema._db_lock:
        for group, jobs in await _catalog(await schema.get_db()):
            if group['kind'] != kind or group['id'] != identifier:
                continue
            # No stored paths, refs, presets, bindings, operations or receipt keys
            # escape through the clone projection. User must select fresh inputs.
            configs = [dict(name=j['name'], orientation=j['orientation'], material=j['material'],
                            image_prompt=j['image_prompt'], clip_prompts=[c['prompt'] for c in j['clips']],
                            video_model_key=j.get('video_model_key')) for j in jobs]
            return dict(summary=_summary(group, jobs), configs=configs,
                        jobs=[dict(id=j['id'], name=j['name'], status=j['status'],
                                   current_stage=j['current_stage'], error=j['error'] or j.get('coordinator_error')) for j in jobs])
    return None
