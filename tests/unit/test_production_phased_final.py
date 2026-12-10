"""TASK05: real local MP4 finalization with SQLite/HTTP, no Google generation."""
import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest
from agent.db import production, schema
from agent.db import production_phased_final as finals, production_phased_video as videos
from agent.services import production_assets as assets, production_finalize as finalizer
from tests.unit.test_production_phased_video import setup
from tests.unit.test_production_phased import client, database, phased, all_requests
from tests.unit.test_production_finalize import media
from tests.unit.test_production_input import _settle
from tests.unit.test_production_input import create_plan, picture
from tests.unit.test_production_phased import generate_all_images
from tests.unit.test_production_phased_clips import advance
from agent.sdk.services import operations

REAL_FINALIZE = finalizer.finalize_job


async def cache(batch, media):
    for entry in batch['jobs']:
        job = await production.get_job(entry['id'])
        for clip in job['clips']:
            path = assets.clip_path(job['id'], clip)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(media / f"{clip['position']}.mp4", path)
            await assets.save_asset(clip['output_asset_id'], local_path=str(path),
                                    metadata={**assets.probe(path), 'download_status': 'COMPLETED'})


async def prepared(phased, monkeypatch, media):
    result = await setup(phased, monkeypatch)
    await cache(result[3], media)
    monkeypatch.setattr(finalizer, 'finalize_job', REAL_FINALIZE)
    async def forbidden(*args, **kwargs):
        pytest.fail('Finalization must use cached local clips, never Google/download')
    monkeypatch.setattr(assets, '_download_video', forbidden)
    return result


async def test_selected_old_version_order_duplicate_restart_and_download(phased, monkeypatch, media):
    client, flow, runner, batch = await prepared(phased, monkeypatch, media)
    group = (await videos.review(batch['id']))['groups'][1]
    clip = group['clips'][1]; old = clip['selected_asset_id']
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], old, regenerate=True)
    await _settle(runner, batch['jobs'])
    await cache(batch, media)
    newest_job = await production.get_job(group['job_id'])
    newest_clip = newest_job['clips'][1]
    newest_path = assets.clip_path(group['job_id'], newest_clip)
    shutil.copyfile(media / '4.mp4', newest_path)
    await assets.save_asset(newest_clip['output_asset_id'], metadata={**assets.probe(newest_path), 'download_status': 'COMPLETED'})
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], old)
    await _settle(runner, batch['jobs'])
    before = await all_requests(batch['jobs'])
    endpoint = f"/api/production/input-batches/{batch['id']}/phased/finalize"
    responses = await asyncio.gather(client.post(endpoint), client.post(endpoint))
    assert sorted(len(r.json()['started_job_ids']) for r in responses) == [0, 2]
    frozen = await production.get_job(group['job_id'])
    assert frozen['final_video']['metadata']['phased_sources'][1]['asset_id'] == old
    with pytest.raises(ValueError):
        await videos.change(batch['id'], group['job_id'], clip['clip_id'], old)
    await runner.tick()
    job = await production.get_job(group['job_id'])
    assert job['status'] == 'COMPLETED', job['error']
    final = job['final_video']; path = Path(final['local_path'])
    assert final['metadata']['sources'][1]['asset_id'] == old
    assert assets.probe(path)['duration'] == pytest.approx(3, abs=.25)
    def pixel(path, time):
        return subprocess.check_output(['ffmpeg','-v','error','-ss',str(time),'-i',str(path),
            '-frames:v','1','-vf','scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
    for n in range(3):
        assert pixel(path,n+.5) == pixel(media/f'{n+1}.mp4',.5)
    response = await client.get(final['file_url'] + '?download=true')
    assert response.status_code == 200 and response.content == path.read_bytes()
    stamp = path.stat().st_mtime_ns
    await schema.close_db()
    assert (await client.post(endpoint)).json()['started_job_ids'] == []
    await client.post(f"/api/production/jobs/{job['id']}/run")
    await runner.tick()
    assert path.stat().st_mtime_ns == stamp
    assert await all_requests(batch['jobs']) == before
    assert len([a for a in (await production.get_job(job['id']))['attempts'] if a['stage']=='FINALIZING']) == 1


async def test_failure_isolated_and_snapshot_tampering_blocks(phased, monkeypatch, media, database):
    _, _, runner, batch = await prepared(phased, monkeypatch, media)
    await finals.start(batch['id'])
    # Simulate contradictory persisted evidence; no output may be assembled.
    first = await production.get_job(batch['jobs'][0]['id'])
    await database.execute('UPDATE production_clip SET output_asset_id=NULL WHERE id=?', (first['clips'][0]['id'],))
    await database.commit()
    await runner.tick()
    states = [await production.get_job(j['id']) for j in batch['jobs']]
    assert [j['status'] for j in states] == ['FAILED', 'COMPLETED']
    assert (await finals.start(batch['id']))['started_job_ids'] == []
    await runner.tick()
    assert (await production.get_job(first['id']))['status'] == 'FAILED'


@pytest.mark.parametrize('error,status', [('PRODUCTION_OUTCOME_UNKNOWN','FAILED'), ('','PROCESSING')])
async def test_unresolved_excludes_only_affected_job(phased, monkeypatch, media, database, error, status):
    _, _, _, batch = await prepared(phased, monkeypatch, media)
    job = await production.get_job(batch['jobs'][0]['id'])
    await database.execute('UPDATE request SET status=?,error_message=? WHERE id=?', (status,error,job['clips'][0]['current_request_id']))
    await database.commit()
    result = await finals.start(batch['id'])
    assert result['started_job_ids'] == [batch['jobs'][1]['id']]


async def test_eight_ready_two_later_and_batch_isolation(phased, monkeypatch, media, database):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    plan = await create_plan(client, kol_enabled=False, review_mode='PHASED', clip_prompts=['A', 'B'])
    files = [('files', (f'p{n}.png', picture(f'#{n*20:02x}8070'), 'image/png')) for n in range(10)]
    assert (await client.post(f"/api/production/input-batches/{plan['id']}/ref-a", files=files)).status_code == 201
    batch = (await client.post(f"/api/production/input-batches/{plan['id']}/materialize", headers={'Idempotency-Key': plan['id']})).json()
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    await cache(batch, media)
    other = await create_plan(client, kol_enabled=False, review_mode='PHASED')
    last = [await production.get_job(j['id']) for j in batch['jobs'][-2:]]
    for job in last:
        await database.execute("UPDATE production_clip SET status='FAILED' WHERE id=?", (job['clips'][0]['id'],))
    await database.commit()
    before = await all_requests(batch['jobs'])
    monkeypatch.setattr(finalizer, 'finalize_job', REAL_FINALIZE)
    result = await finals.start(batch['id'])
    assert len(result['started_job_ids']) == 8
    assert (await finals.start(other['id']))['started_job_ids'] == []
    await runner.tick()
    completed = [await production.get_job(j['id']) for j in batch['jobs'][:8]]
    assert all(j['status']=='COMPLETED' for j in completed)
    stamps = [Path(j['final_video']['local_path']).stat().st_mtime_ns for j in completed]
    for job in last:
        await database.execute("UPDATE production_clip SET status='COMPLETED' WHERE id=?", (job['clips'][0]['id'],))
    await database.commit()
    assert len((await finals.start(batch['id']))['started_job_ids']) == 2
    await runner.tick()
    assert all([(await production.get_job(j['id']))['status']=='COMPLETED' for j in last])
    assert [Path(j['final_video']['local_path']).stat().st_mtime_ns for j in completed] == stamps
    assert await all_requests(batch['jobs']) == before
