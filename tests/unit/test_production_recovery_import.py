"""TASK 06: verified recovery import + Final from two Flow targets.

Google stays the fake transport. The recovered MP4 bytes are real synthetic
files written only under the test temp dir; nothing touches Production.
"""
import json
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import crud, production
from agent.services import production_assets as assets
from agent.services import production_finalize as finalizer
from agent.services import production_recovery_import as recovery
from tests.unit.test_production_input import _settle
from tests.unit.test_production_phased import client, database, phased
from tests.unit.test_production_retarget import (
    apply, clip_phase_batch, endpoint, live, prepare, preview,
)

REAL_FINALIZE = finalizer.finalize_job


def clip_file(root, name, color):
    path = Path(root) / name
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'color={color}:s=160x96:r=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                    '-t', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ac', '2',
                    str(path)], check=True, capture_output=True)
    return path


def row_for(path, **fields):
    row = dict(filename=Path(path).name, size_bytes=Path(path).stat().st_size,
               sha256=assets.digest(path), status='RECOVERED')
    row.update(fields)
    return row


def write_manifest(root, rows):
    path = Path(root) / 'recovery.json'
    path.write_text(json.dumps({'clips': rows}, ensure_ascii=False), encoding='utf-8')
    return path


async def pending_clip(database, job):
    """Quota-failed clip B turned into a resolvable 'outcome unknown' send."""
    clip = job['clips'][1]
    attempt = next(a for a in job['attempts']
                   if a['clip_id'] == clip['id'] and a['stage'] == 'GENERATING_CLIPS')
    operation = str(uuid4())
    await database.execute("""UPDATE request SET status='FAILED', request_id=?,
        error_message='PRODUCTION_OUTCOME_UNKNOWN' WHERE id=?""",
        (operation, clip['current_request_id']))
    await database.execute("UPDATE production_attempt SET error='PRODUCTION_OUTCOME_UNKNOWN' "
                           "WHERE request_id=?", (clip['current_request_id'],))
    sibling = str(uuid4())
    await database.execute("""INSERT INTO production_attempt
        (id,job_id,stage,clip_id,attempt_number,status,error)
        VALUES (?,?,'GENERATING_CLIPS',?,99,'FAILED','retired')""",
        (sibling, job['id'], clip['id']))
    await database.commit()
    return clip, attempt, operation, sibling


async def test_recovery_import_verifies_ownership_hash_and_is_idempotent(
        phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    clip, attempt, operation, sibling = await pending_clip(database, job)
    asset_id = attempt['output_asset_id']
    assert asset_id

    src = tmp_path / 'recovered'
    src.mkdir()
    good = clip_file(src, 'clip-b.mp4', 'teal')
    bad_hash = (src / 'bad-hash.mp4'); shutil.copyfile(good, bad_hash)
    wrong_job = (src / 'wrong-job.mp4'); shutil.copyfile(good, wrong_job)
    no_clip = (src / 'no-clip.mp4'); shutil.copyfile(good, no_clip)
    no_attempt = (src / 'no-attempt.mp4'); shutil.copyfile(good, no_attempt)
    failed = (src / 'failed.mp4'); shutil.copyfile(good, failed)
    empty = src / 'empty.mp4'; empty.write_bytes(b'')
    missing = src / 'missing.mp4'
    owned = dict(job_id=job['id'], clip_id=clip['id'], asset_id=asset_id)
    rows = [
        row_for(good, **owned, operation_id=operation, media_id=str(uuid4())),
        {**row_for(bad_hash, **owned), 'sha256': '0' * 64},
        row_for(wrong_job, **{**owned, 'job_id': str(uuid4())}),
        row_for(no_clip, **{**owned, 'clip_id': str(uuid4())}),
        row_for(no_attempt, **{**owned, 'clip_id': job['clips'][0]['id']}),
        row_for(failed, **owned, status='FAILED'),
        row_for(empty, **owned),
        {**row_for(good, **owned), 'filename': missing.name},
    ]
    manifest = write_manifest(tmp_path, rows)

    plan = await recovery.build_plan(recovery.load_manifest(manifest), src, batch_id=batch['id'])
    verdicts = {entry['filename']: entry['verdict'] for entry in plan}
    assert verdicts == {
        'clip-b.mp4': recovery.ADOPTED,
        'bad-hash.mp4': 'SKIP_HASH_MISMATCH',
        'wrong-job.mp4': 'SKIP_JOB_MISMATCH',
        'no-clip.mp4': 'SKIP_NO_CLIP',
        'no-attempt.mp4': 'SKIP_NO_ATTEMPT_FOR_OPERATION',
        'failed.mp4': 'SKIP_MANIFEST_FAILED',
        'empty.mp4': 'SKIP_PROBE_FAILED',
        'missing.mp4': 'SKIP_MISSING_FILE',
    }
    target = Path(next(entry for entry in plan if entry['filename'] == 'clip-b.mp4')['target'])
    assert not target.exists()
    assert (await production.get_job(job['id']))['clips'][1]['status'] == 'FAILED'

    dry = await recovery.run(manifest, src, execute=False, batch_id=batch['id'])
    assert [entry['filename'] for entry in dry['planned']] == ['clip-b.mp4']
    assert dry['adopted'] == [] and not target.exists()
    assert (await production.get_job(job['id']))['clips'][1]['status'] == 'FAILED'

    report = await recovery.run(manifest, src, execute=True, batch_id=batch['id'])
    assert [entry['filename'] for entry in report['adopted']] == ['clip-b.mp4']
    assert report['errors'] == []
    assert target.is_file() and assets.digest(target) == assets.digest(good)
    # The recovery source is never moved or deleted.
    assert good.is_file() and assets.digest(good) == rows[0]['sha256']

    detail = await production.get_job(job['id'])
    imported = detail['clips'][1]
    assert imported['status'] == 'COMPLETED' and imported['output_asset_id'] == asset_id
    asset = next(a for a in detail['assets'] if a['id'] == asset_id)
    assert asset['status'] == 'COMPLETED' and asset['local_path'] == str(target)
    meta = asset['metadata']
    assert meta['sha256'] == rows[0]['sha256'] and meta['download_status'] == 'COMPLETED'
    assert meta['duration'] == pytest.approx(1, abs=.2)
    assert meta['recovery_import']['sha256'] == rows[0]['sha256']
    assert meta['recovery_import']['operation_id'] == operation
    assert meta['recovery_import']['media_id'] == rows[0]['media_id']
    assert meta['recovery_import']['source'] == 'clip-b.mp4'
    winner = next(a for a in detail['attempts'] if a['request_id'] == clip['current_request_id'])
    assert winner['status'] == 'COMPLETED' and winner['canonical_at']
    retired = next(a for a in detail['attempts'] if a['id'] == sibling)
    assert retired['superseded_by_attempt_id'] == winner['id']
    request = next(r for r in await crud.list_requests(video_id=detail['flowkit_video_id'])
                   if r['id'] == clip['current_request_id'])
    assert request['status'] == 'COMPLETED' and request['media_id'] == rows[0]['media_id']
    assert request['request_id'] == operation
    assert request['output_url'] == f'/api/production/assets/{asset_id}/file'

    stamp = target.stat().st_mtime_ns
    again = await recovery.run(manifest, src, execute=True, batch_id=batch['id'])
    assert again['adopted'] == []
    repeated = next(entry for entry in again['skipped'] if entry['filename'] == 'clip-b.mp4')
    assert repeated['verdict'] == recovery.ALREADY
    assert target.stat().st_mtime_ns == stamp
    assert len([a for a in (await production.get_job(job['id']))['assets']
                if a['id'] == asset_id]) == 1


async def test_final_assembly_uses_recovered_old_clip_and_new_target_clip(
        phased, database, monkeypatch, tmp_path):
    client, flow, runner, batch, job, image = await clip_phase_batch(phased, database, monkeypatch, tmp_path)
    old_asset_id = job['clips'][0]['output_asset_id']
    assert old_asset_id
    live(monkeypatch, flow)
    view = await preview(client, batch['id'])
    state = await apply(client, batch['id'], view['revision'], 'recover-final')
    await prepare(runner, ticks=3)
    resumed = await client.post(endpoint(batch['id']) + '/continue',
                                json={'revision': state['revision']})
    assert resumed.status_code == 202 and resumed.json()['queued'] == 1
    await _settle(runner, batch['jobs'])
    switched = await production.get_job(job['id'])
    assert switched['status'] == 'DRAFT' and switched['boundary_state'] == 'CLIPS_READY'
    old_clip, new_clip = switched['clips']
    assert old_clip['status'] == 'COMPLETED' and new_clip['status'] == 'COMPLETED'
    assert old_clip['output_asset_id'] == old_asset_id
    assert new_clip['output_asset_id'] != old_asset_id

    # Clip 1: only a hand-kept render exists (old account); import its bytes.
    src = tmp_path / 'kept'
    src.mkdir()
    kept = clip_file(src, 'old-clip.mp4', 'red')
    old_asset = next(a for a in switched['assets'] if a['id'] == old_asset_id)
    manifest = write_manifest(tmp_path, [row_for(
        kept, job_id=job['id'], clip_id=old_clip['id'], asset_id=old_asset_id,
        media_id=old_asset['flow_media_id'])])
    report = await recovery.run(manifest, src, execute=True, batch_id=batch['id'])
    assert [entry['filename'] for entry in report['adopted']] == ['old-clip.mp4']
    adopted_path = Path(report['adopted'][0]['target'])
    assert adopted_path.is_file()

    # Clip 2: rendered on the NEW target; its verified local copy is in place.
    fresh = clip_file(src, 'new-clip.mp4', 'blue')
    fresh_path = assets.clip_path(job['id'], new_clip)
    fresh_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fresh, fresh_path)
    await assets.save_asset(new_clip['output_asset_id'], local_path=str(fresh_path),
                            metadata={**assets.probe(fresh_path), 'download_status': 'COMPLETED'})

    monkeypatch.setattr(finalizer, 'finalize_job', REAL_FINALIZE)

    async def forbidden(*args, **kwargs):
        pytest.fail('Final assembly must use recovered/local media, never download again')
    monkeypatch.setattr(assets, '_download_video', forbidden)
    videos_before = len(flow.videos)
    started = await client.post(f"/api/production/input-batches/{batch['id']}/phased/finalize")
    assert started.status_code == 202 and started.json()['started_job_ids'] == [job['id']]
    await runner.tick()
    final = await production.get_job(job['id'])
    assert final['status'] == 'COMPLETED', final['error']
    output = final['final_video']
    output_path = Path(output['local_path'])
    sources = output['metadata']['sources']
    assert [entry['position'] for entry in sources] == [1, 2]
    assert [entry['asset_id'] for entry in sources] == [old_asset_id, new_clip['output_asset_id']]
    assert assets.probe(output_path)['duration'] == pytest.approx(2, abs=.25)
    assert len(flow.videos) == videos_before  # no generation on either target

    def pixel(path, time):
        return subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', str(time), '-i', str(path),
                                        '-frames:v', '1', '-vf', 'scale=1:1', '-pix_fmt', 'rgb24',
                                        '-f', 'rawvideo', '-'])

    assert pixel(output_path, .5) == pixel(kept, .5)
    assert pixel(output_path, 1.5) == pixel(fresh, .5)
    # Provenance of the recovered old-target media survives finalization.
    imported = next(a for a in final['assets'] if a['id'] == old_asset_id)
    assert imported['local_path'] == str(adopted_path)
    assert imported['metadata']['recovery_import']['sha256'] == assets.digest(kept)
    new_asset = next(a for a in final['assets'] if a['id'] == new_clip['output_asset_id'])
    assert new_asset['local_path'] == str(fresh_path)
