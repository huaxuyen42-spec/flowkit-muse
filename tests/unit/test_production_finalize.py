"""Real ffmpeg/SQLite/API acceptance with local synthetic clips; no Google calls."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agent.db import crud, production, schema
from agent.services import production_assets as assets, production_finalize as finalizer
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.sdk.services import operations
from agent.worker import processor
from tests.unit.test_production import database, client, payload
from tests.unit.test_production_orchestrator import FakeFlow, no_delay


@pytest.fixture(scope='module')
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp('production-media')
    for n, color in enumerate(['red','blue','green','yellow','purple'], 1):
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',f'color={color}:s=160x96:r=24',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000',
                        '-t','1','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-ac','2',
                        str(root/f'{n}.mp4')],check=True,capture_output=True)
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=blue:s=192x128:r=30',
                    '-t','1','-c:v','libx264','-pix_fmt','yuv420p',str(root/'mixed.mp4')],check=True,capture_output=True)
    return root


@pytest.fixture
async def env(client, monkeypatch, tmp_path, media):
    monkeypatch.setattr(crud, '_db_lock', schema._db_lock)
    monkeypatch.setattr(assets, 'OUTPUT_DIR', tmp_path/'outputs')
    flow = FakeFlow()
    flow.get_media = AsyncMock(return_value={'data':{'video':{'fifeUrl':'https://example.test/1.mp4'}}})
    monkeypatch.setattr(operations, '_ops', operations.OperationService(flow, None))
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    # Orchestrator and worker share the one extension connection in Production; the
    # worker must resolve the binding through the same fake, never a real client.
    monkeypatch.setattr(processor, 'get_flow_client', lambda: flow)
    monkeypatch.setattr(processor.get_worker_controller(), 'api_slot', no_delay)
    runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    downloads = []
    async def download(url, dest):
        downloads.append(url)
        shutil.copyfile(media/Path(url).name, dest)
    monkeypatch.setattr(assets, '_download_video', download)
    return client, flow, runner, downloads, media


async def ready(env, count=2):
    client, flow, runner, _, _ = env
    job=(await client.post('/api/production/jobs',json=payload(count))).json()
    await client.post(f'/api/production/jobs/{job["id"]}/run')
    await runner.tick()
    for stage in range(2):
        job=await production.get_job(job['id'])
        for req in await crud.list_requests(video_id=job['flowkit_video_id']):
            if req['status']=='PENDING':
                await processor._process_one(req)
        await runner.tick()
    job=await production.get_job(job['id'])
    assert job['status']=='FINALIZING'
    for clip in job['clips']:
        await assets.save_asset(clip['output_asset_id'],remote_url=f'https://example.test/{clip["position"]}.mp4')
    return await production.get_job(job['id'])


def verified(flow, project='10000000-0000-4000-8000-000000000001'):
    """Install the verified ``list_flow_tabs`` contract a connected extension has.

    Finalization's only Flow RPC is the expired-URL refresh, and it is allowed
    only when the job resolved a verified project tab. A fake without
    ``list_flow_tabs`` has no binding at all, which is what the no-binding tests
    below rely on; these tests need the opposite.
    """
    tab = {'project_id': project, 'account_path': '/u/1', 'tab_id': 2,
           'connection_id': str(uuid4())}
    flow.tabs = [tab]
    flow.has_bound_connection = lambda connection_id: connection_id == tab['connection_id']
    async def list_flow_tabs():
        return {'tabs': [{'binding': dict(tab), 'name': 'Flow tab',
                          'url': f'https://flow.google.com/u/1/project/{project}'}],
                'errors': []}
    flow.list_flow_tabs = list_flow_tabs
    return tab


async def reopen():
    await schema.close_db()
    await schema.init_db()


@pytest.mark.parametrize('count',[2,5])
async def test_full_workflow_order_final_metadata_and_range_api(env,count):
    client,flow,runner,downloads,media=env
    job=await ready(env,count)
    await runner.tick()
    saved=(await client.get(f'/api/production/jobs/{job["id"]}')).json()
    assert saved['status']=='COMPLETED', saved['error']
    final=saved['final_video'];meta=final['metadata']
    assert meta['concat_mode']=='copy'
    assert meta['duration']==pytest.approx(count,abs=.25)
    assert meta['audio_present'] and meta['width']==160 and meta['height']==96
    assert [s['position'] for s in meta['sources']]==list(range(1,count+1))
    assert len(downloads)==count
    assert all(c['status']=='COMPLETED' and c['output_video']['download_status']=='COMPLETED' for c in saved['clips'])
    # Verify actual frame ordering, not just the list passed to concat.
    for n in range(count):
        def pixel(path,time):
            return subprocess.check_output(['ffmpeg','-v','error','-ss',str(time),'-i',str(path),
                '-frames:v','1','-vf','scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
        assert pixel(final['local_path'], n+.5)==pixel(media/f'{n+1}.mp4',.5)
    response=await client.get(final['file_url'],headers={'Range':'bytes=0-31'})
    assert response.status_code==206 and len(response.content)==32
    assert response.headers['content-type']=='video/mp4'
    assert 'bytes 0-31/' in response.headers['content-range']
    assert response.content==Path(final['local_path']).read_bytes()[:32]
    await reopen()
    assert (await production.get_job(job['id']))['final_video']['metadata']==meta


async def test_double_run_ticks_restart_do_not_duplicate(env,monkeypatch):
    client,flow,runner,downloads,_=env
    job=await ready(env)
    original=finalizer.merge_videos
    calls=[]
    def merge(paths,out):
        calls.append(paths);return original(paths,out)
    monkeypatch.setattr(finalizer,'merge_videos',merge)
    await asyncio.gather(runner.tick(),ProductionOrchestrator(flow,rate_limiter=no_delay).tick())
    saved=await production.get_job(job['id']);final=Path(saved['final_video']['local_path']);stamp=final.stat().st_mtime_ns
    await asyncio.gather(client.post(f'/api/production/jobs/{job["id"]}/run'),client.post(f'/api/production/jobs/{job["id"]}/run'))
    await runner.tick();await reopen();await runner.tick()
    assert await production.get_job(job['id'])==saved
    assert final.stat().st_mtime_ns==stamp and len(calls)==1 and len(downloads)==2
    assert len(flow.images)==1 and len(flow.videos)==2
    assert len([a for a in saved['assets'] if a['kind']=='FINAL_VIDEO'])==1


@pytest.mark.parametrize('downloaded',[1,2])
async def test_restart_reuses_downloaded_clips(env,downloaded):
    _,flow,runner,downloads,_=env
    job=await ready(env)
    for clip in job['clips'][:downloaded]:
        await assets.ensure_clip(job,clip,flow)
    await reopen();await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='COMPLETED'
    assert len(downloads)==2 and len(flow.videos)==2


async def test_expired_url_refresh_persists_without_generation(env,monkeypatch):
    _,flow,runner,downloads,media=env
    verified(flow)   # the refresh is an RPC; it requires the job's own verified tab
    job=await ready(env)
    await assets.save_asset(job['clips'][0]['output_asset_id'],remote_url='https://expired.test/clip.mp4')
    original=assets._download_video
    async def download(url,dest):
        if 'expired.test' in url:
            raise ValueError('HTTP 403 with sensitive URL')
        await original(url,dest)
    monkeypatch.setattr(assets,'_download_video',download)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='COMPLETED'
    flow.get_media.assert_awaited_once_with(job['clips'][0]['output_video']['flow_media_id'])
    assert saved['clips'][0]['output_video']['remote_url']=='https://example.test/1.mp4'
    assert len(flow.images)==1 and len(flow.videos)==2


async def test_corrupt_download_fails_and_resumes_only_missing_clip(env,monkeypatch):
    client,flow,runner,downloads,media=env
    verified(flow)   # a second URL fetch is an RPC; it requires a verified tab
    job=await ready(env)
    flow.get_media.return_value={'data':{'video':{'fifeUrl':'https://example.test/2.mp4'}}}
    original=assets._download_video
    async def corrupt(url,dest):
        if url.endswith('/2.mp4'):
            dest.write_bytes(b'HTTP 200 but not a video')
        else: await original(url,dest)
    monkeypatch.setattr(assets,'_download_video',corrupt)
    await runner.tick()
    failed=await production.get_job(job['id'])
    assert failed['status']=='FAILED' and failed['current_stage']=='FINALIZING'
    assert failed['clips'][0]['output_video']['download_status']=='COMPLETED'
    assert failed['clips'][1]['output_video']['download_status']=='FAILED'
    assert all(c['status']=='COMPLETED' for c in failed['clips'])
    assert not assets.clip_path(job['id'],job['clips'][1]).exists()
    await runner.tick()  # FAILED finalization must not fall back into generation/retry itself.
    assert (await production.get_job(job['id']))['status']=='FAILED'
    monkeypatch.setattr(assets,'_download_video',original)
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='COMPLETED' and len(downloads)==2
    assert len(flow.images)==1 and len(flow.videos)==2
    # Source acquisition failed before final output allocation; the successful retry allocates once.
    assert [a['status'] for a in saved['attempts'] if a['stage']=='FINALIZING']==['COMPLETED']


async def test_incompatible_video_and_mixed_audio_normalize(env):
    _,_,runner,_,_=env
    job=await ready(env)
    await assets.save_asset(job['clips'][1]['output_asset_id'],remote_url='https://example.test/mixed.mp4')
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='COMPLETED',saved['error']
    meta=saved['final_video']['metadata']
    assert meta['concat_mode']=='normalized' and meta['audio_present']
    assert meta['width']==160 and meta['height']==96 and meta['fps']==24
    assert meta['duration']==pytest.approx(2,abs=.25)


async def test_concat_failure_retry_preserves_generation_and_downloads(env,monkeypatch):
    client,flow,runner,downloads,_=env
    job=await ready(env)
    original=finalizer.merge_videos
    monkeypatch.setattr(finalizer,'merge_videos',lambda *_:False)
    await runner.tick()
    failed=await production.get_job(job['id'])
    assert failed['status']=='FAILED'
    assert all(c['output_video']['download_status']=='COMPLETED' for c in failed['clips'])
    monkeypatch.setattr(finalizer,'merge_videos',original)
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick()
    assert (await production.get_job(job['id']))['status']=='COMPLETED'
    assert len(downloads)==2 and len(flow.videos)==2


async def test_restart_after_final_rename_before_db_update_reconciles(env,monkeypatch):
    _,flow,runner,downloads,_=env
    job=await ready(env)
    original=finalizer.complete
    monkeypatch.setattr(finalizer,'complete',AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError): await runner.tick()
    path=assets.job_dir(job['id'])/'final/final.mp4';stamp=path.stat().st_mtime_ns
    assert (await production.get_job(job['id']))['status']=='FINALIZING'
    await reopen()
    monkeypatch.setattr(finalizer,'complete',original)
    monkeypatch.setattr(finalizer,'merge_videos',lambda *_:pytest.fail('must reuse existing verified final'))
    await runner.tick()
    assert (await production.get_job(job['id']))['status']=='COMPLETED'
    assert path.stat().st_mtime_ns==stamp and len(downloads)==2 and len(flow.videos)==2


async def test_interrupted_download_resumes_and_ignores_partial_file(env,monkeypatch):
    _,flow,runner,downloads,_=env
    job=await ready(env)
    before=(len(job['assets']),len(job['attempts']))
    original=assets._download_video
    async def cancel(url,dest):
        dest.write_bytes(b'partial');raise asyncio.CancelledError
    monkeypatch.setattr(assets,'_download_video',cancel)
    with pytest.raises(asyncio.CancelledError):await runner.tick()
    interrupted=await production.get_job(job['id'])
    assert (len(interrupted['assets']),len(interrupted['attempts']))==before
    assert interrupted['final_video_asset_id'] is None
    assert interrupted['clips'][0]['output_video']['download_status']=='PENDING'
    assert 'interrupted' in interrupted['clips'][0]['output_video']['metadata']['download_error']
    assert not assets.clip_path(job['id'],job['clips'][0]).exists()
    assert not assets.clip_path(job['id'],job['clips'][0]).with_suffix('.part.mp4').exists()
    await reopen();monkeypatch.setattr(assets,'_download_video',original);await runner.tick()
    completed=await production.get_job(job['id'])
    assert completed['status']=='COMPLETED'
    assert len(completed['assets'])==before[0]+1 and len(completed['attempts'])==before[1]+1
    assert len(flow.videos)==2


async def test_fresh_final_all_sources_verified_before_allocation(env,monkeypatch):
    _,flow,runner,_,_=env
    job=await ready(env)
    observed=[]
    original=assets.ensure_clip
    async def ensure(current,clip,client,*,require_bound=False):
        saved=await production.get_job(current['id'])
        observed.append((clip['position'],saved['final_video_asset_id'],
                         len([a for a in saved['attempts'] if a['stage']=='FINALIZING'])))
        return await original(current,clip,client,require_bound=require_bound)
    monkeypatch.setattr(assets,'ensure_clip',ensure)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert observed==[(1,None,0),(2,None,0)]
    assert saved['status']=='COMPLETED'
    assert len([a for a in saved['assets'] if a['kind']=='FINAL_VIDEO'])==1
    assert len([a for a in saved['attempts'] if a['stage']=='FINALIZING'])==1


async def test_resume_reuses_existing_final_asset_and_attempt(env,monkeypatch):
    _,flow,runner,_,_=env
    job=await ready(env)
    paths=[]
    for clip in job['clips']:
        path,meta=await assets.ensure_clip(job,clip,flow)
        paths.append((path,meta))
    started=await finalizer.begin(job['id'])
    _,final_id,attempt_id=started
    before=await production.get_job(job['id'])
    await reopen()
    monkeypatch.setattr(assets,'ensure_clip',AsyncMock(side_effect=paths))
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='COMPLETED'
    assert saved['final_video_asset_id']==final_id
    assert next(a for a in saved['attempts'] if a['stage']=='FINALIZING')['id']==attempt_id
    assert len(saved['assets'])==len(before['assets']) and len(saved['attempts'])==len(before['attempts'])


async def test_bad_duration_never_marks_final_completed(env,monkeypatch):
    client,flow,runner,downloads,media=env
    job=await ready(env)
    def short_output(paths,out):shutil.copyfile(media/'1.mp4',out);return True
    monkeypatch.setattr(finalizer,'merge_videos',short_output)
    await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='FAILED' and 'duration' in saved['error']
    assert saved['final_video']['status']=='FAILED' and not saved['final_video']['local_path']
    assert len(flow.videos)==2


async def test_file_endpoint_unknown_traversal_and_external_db_path(env,tmp_path):
    client,_,runner,_,media=env
    job=await ready(env);await runner.tick()
    saved=await production.get_job(job['id']);final=saved['final_video']
    assert (await client.get(f'/api/production/assets/{uuid4()}/file')).status_code==404
    for path in ['%2E%2E%2Fsecret','..%5Csecret','C:%5CWindows%5Cwin.ini']:
        assert (await client.get(f'/api/production/assets/{path}/file')).status_code in (404,422)
    await assets.save_asset(final['id'],local_path=str(media/'1.mp4'))
    assert (await client.get(final['file_url'])).status_code==404
    with pytest.raises(assets.OutputError):assets.confined(job['id'],tmp_path/'elsewhere.mp4')
    assert assets.job_dir(job['id'])!=assets.job_dir(str(uuid4()))


def test_probe_rejects_zero_file_and_audio_only(tmp_path):
    path=tmp_path/'empty.mp4';path.touch()
    with pytest.raises(assets.OutputError):assets.probe(path)
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','sine=frequency=440',
                    '-t','0.2','-c:a','aac',str(path)],check=True,capture_output=True)
    with pytest.raises(assets.OutputError):assets.probe(path)


def test_duration_tolerance():
    finalizer.validate_duration({'duration':16.1},16)
    with pytest.raises(assets.OutputError):finalizer.validate_duration({'duration':14},16)


async def test_restart_during_concat_rebuilds_partial_output_only(env, monkeypatch):
    client, flow, runner, downloads, media = env
    job = await ready(env)
    original = finalizer.assemble
    def interrupted(job_id, paths, metadata, sources):
        directory = assets.job_dir(job_id) / 'final'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'final.part.mp4').write_bytes(b'interrupted encoding')
        raise asyncio.CancelledError
    monkeypatch.setattr(finalizer, 'assemble', interrupted)
    with pytest.raises(asyncio.CancelledError):
        await runner.tick()
    await reopen()
    monkeypatch.setattr(finalizer, 'assemble', original)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'COMPLETED'
    assert len(downloads) == 2 and len(flow.videos) == 2


async def test_stale_final_receipt_cannot_reuse_wrong_order(env, monkeypatch):
    _, flow, runner, downloads, _ = env
    job = await ready(env)
    original = finalizer.complete
    monkeypatch.setattr(finalizer, 'complete', AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await runner.tick()
    receipt = assets.job_dir(job['id']) / 'final/final.json'
    record = json.loads(receipt.read_text())
    record['sources'].reverse()
    receipt.write_text(json.dumps(record))
    monkeypatch.setattr(finalizer, 'complete', original)
    merge = finalizer.merge_videos
    calls = []
    def tracked(paths, output):
        calls.append(paths)
        return merge(paths, output)
    monkeypatch.setattr(finalizer, 'merge_videos', tracked)
    await runner.tick()
    assert (await production.get_job(job['id']))['status'] == 'COMPLETED'
    assert len(calls) == 1 and len(downloads) == 2


async def test_all_silent_clips_preserve_absence_of_audio(env):
    _, _, runner, _, _ = env
    job = await ready(env)
    for clip in job['clips']:
        await assets.save_asset(clip['output_asset_id'], remote_url='https://example.test/mixed.mp4')
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'COMPLETED', saved['error']
    assert saved['final_video']['metadata']['audio_present'] is False
    assert saved['final_video']['metadata']['concat_mode'] == 'copy'

async def test_changed_valid_local_file_is_redownloaded(env):
    _, flow, runner, downloads, media = env
    job = await ready(env)
    path, _ = await assets.ensure_clip(job, job['clips'][0], flow)
    shutil.copyfile(media / '2.mp4', path)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'COMPLETED'
    assert len(downloads) == 3
    assert saved['clips'][0]['output_video']['metadata']['sha256'] == assets.digest(media / '1.mp4')


async def test_cancellation_waits_for_media_thread_before_releasing_lock(env, monkeypatch):
    import threading
    _, flow, runner, _, _ = env
    job = await ready(env)
    started, release = threading.Event(), threading.Event()
    def slow_assemble(*args):
        started.set()
        assert release.wait(5)
        raise assets.OutputError('Cancelled test')
    monkeypatch.setattr(finalizer, 'assemble', slow_assemble)
    task = asyncio.create_task(runner.tick())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(.01)
        with finalizer.output_lock(job['id']) as locked:
            assert not locked
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with finalizer.output_lock(job['id']) as locked:
        assert locked

async def test_expired_url_waits_for_startup_connection_then_resumes(env, monkeypatch):
    _, flow, runner, downloads, _ = env
    verified(flow)   # the resume needs the job's own verified tab, not any open tab
    job = await ready(env)
    await assets.save_asset(job['clips'][0]['output_asset_id'], remote_url='https://expired.test/old.mp4')
    original = assets._download_video
    async def expired(url, dest):
        if 'expired.test' in url:
            raise ValueError('Expired')
        await original(url, dest)
    monkeypatch.setattr(assets, '_download_video', expired)
    flow.connected = False
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'WAITING_CONNECTION' and saved['current_stage'] == 'FINALIZING'
    await runner.tick()
    flow.get_media.assert_not_awaited()
    flow.connected = True
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert len(flow.images) == 1 and len(flow.videos) == 2


async def test_missing_local_clip_without_a_verified_binding_waits_and_never_refreshes(env):
    """R2: a finalize that needs a Flow RPC without a verified tab holds safely.

    Downloading is HTTP/local; the only RPC on this path is ``refresh_url``. With
    no verified project tab the extension would pick whichever Flow tab is open
    - the cross-project risk - so finalization must wait for the operator.
    """
    _, flow, runner, downloads, _ = env
    job = await ready(env)
    clip = job['clips'][0]
    # ready() records signed URLs only; nothing has been downloaded yet, so the
    # first clip needs a URL and there is no local file to verify.
    await assets.save_asset(clip['output_asset_id'], remote_url=None)
    await runner.tick()
    held = await production.get_job(job['id'])
    assert held['status'] == 'WAITING_CONNECTION'
    assert held['current_stage'] == 'FINALIZING'
    assert 'verified Flow tab' in held['error']
    flow.get_media.assert_not_awaited()                   # no RPC without a binding
    assert downloads == []                                # nothing was fetched either
    assert len(flow.videos) == 2 and len(flow.images) == 1   # no generation/retry

    # The operator opens the project tab (URL contains /u/N/): the same job
    # resumes on the next tick, with no new generation.
    verified(flow)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'COMPLETED', saved['error']
    flow.get_media.assert_awaited_once_with(clip['output_video']['flow_media_id'])
    assert len(flow.videos) == 2 and len(flow.images) == 1
    assert saved['final_video']['local_path']


async def test_complete_local_media_finalizes_without_a_binding_or_rpc(env):
    """R2: finals whose clips are already local must never need a Flow tab."""
    _, flow, runner, downloads, _ = env
    job = await ready(env)
    for clip in job['clips']:
        await assets.ensure_clip(job, clip, flow)         # HTTP download only
        await assets.save_asset(clip['output_asset_id'], remote_url=None)
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'COMPLETED', saved['error']
    flow.get_media.assert_not_awaited()
    assert len(downloads) == 2
    assert len(flow.videos) == 2 and len(flow.images) == 1
    assert all(c['output_video']['download_status'] == 'COMPLETED' for c in saved['clips'])
