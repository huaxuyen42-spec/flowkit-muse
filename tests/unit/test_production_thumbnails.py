"""UI-05C: disposable DB/video fixtures only; no Flow or live media access."""
import asyncio
import io
import json
import os
import subprocess
import threading
from unittest.mock import Mock

import pytest
from PIL import Image
from agent.db import production
from agent.services import production_thumbnails as thumbs
from tests.unit.test_production_cleanup_preview import context, video, seed, snapshot  # noqa: F401


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(thumbs, '_slot', asyncio.Semaphore(1))
    monkeypatch.setattr(thumbs, '_pending', 0)
    monkeypatch.setattr(thumbs, '_failures', {})
    def forbidden(*args, **kwargs):
        raise AssertionError('Network forbidden')
    monkeypatch.setattr('socket.create_connection', forbidden)


def url(asset):
    return '/api/production/assets/' + asset['id'] + '/thumbnail'


async def test_real_frames_distinct_portrait_old_archived_cache_no_production_writes(context, video, tmp_path, monkeypatch):
    client, db, out, _ = context
    jid, first = await seed(db, out, video)
    portrait = tmp_path / 'red.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=180x320:r=24',
                    '-t', '0.2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(portrait)], check=True, capture_output=True)
    _, second = await seed(db, out, portrait.read_bytes())
    await db.execute("UPDATE production_job SET archived_at='2020-01-01',created_at='2020-01-01' WHERE id=?", (jid,))
    await db.commit()
    before = await snapshot(db)
    originals = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (out / 'production').rglob('*') if p.is_file()}
    a, b = await asyncio.gather(client.get(url(first['FINAL_VIDEO'])), client.get(url(second['FINAL_VIDEO'])))
    assert a.status_code == b.status_code == 200
    assert a.headers['content-type'] == 'image/jpeg'
    assert a.content != b.content
    blue, red = Image.open(io.BytesIO(a.content)), Image.open(io.BytesIO(b.content))
    assert blue.getpixel((10, 10))[2] > 200 and red.getpixel((10, 10))[0] > 200
    assert red.width / red.height == pytest.approx(9/16, abs=.01)
    assert max(red.size) <= 480
    cached = list((out / 'production_thumbnails' / 'v1').glob('*.jpg'))
    assert len(cached) == 2
    # Simulate a fresh service cache: durable JPEG must avoid extraction.
    monkeypatch.setattr(thumbs, '_failures', {})
    monkeypatch.setattr(thumbs, '_extract', Mock(side_effect=AssertionError('cache miss')))
    assert (await client.get(url(first['FINAL_VIDEO']))).content == a.content
    assert before == await snapshot(db)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in originals} == originals
    assert (await client.get(f"/api/production/assets/{first['FINAL_VIDEO']['id']}/file", headers={'Range': 'bytes=0-15'})).content == video[:16]


@pytest.mark.parametrize('defect', ['missing', 'corrupt', 'size', 'other-kind', 'cross-job', 'outside', 'hardlink'])
async def test_invalid_source_falls_back_without_cache_or_network(context, video, defect):
    client, db, out, _ = context
    jid, all_assets = await seed(db, out, video)
    a = all_assets['FINAL_VIDEO']
    if defect == 'missing': a['path'].unlink()
    if defect == 'corrupt': a['path'].write_bytes(b'x' * len(video))
    if defect == 'size': a['path'].write_bytes(b'x')
    if defect == 'other-kind': a = all_assets['CLIP']
    if defect == 'cross-job':
        _, other_assets = await seed(db, out, video)
        await db.execute('UPDATE production_asset SET local_path=? WHERE id=?', (str(other_assets['FINAL_VIDEO']['path']), a['id']))
    if defect == 'outside':
        await db.execute('UPDATE production_asset SET local_path=? WHERE id=?', (str(out.parent/'outside.mp4'), a['id']))
    if defect == 'hardlink': os.link(a['path'], a['path'].with_name('shared.mp4'))
    await db.commit()
    response = await client.get(url(a))
    assert response.status_code == 404 and response.json() == {'detail': 'Thumbnail unavailable.'}
    assert response.headers['cache-control'] == 'no-store'
    assert not list((out / 'production_thumbnails').rglob('*.jpg'))
    assert (await client.get('/api/production/jobs')).status_code == 200


@pytest.mark.parametrize('failure', ['timeout', 'missing-tool', 'exit'])
async def test_extractor_errors_are_safe_and_negatively_cached(context, video, monkeypatch, failure):
    client, db, out, _ = context
    _, a = await seed(db, out, video)
    error = subprocess.TimeoutExpired('private-path secret', 15) if failure == 'timeout' else FileNotFoundError('private secret')
    run = Mock(return_value=subprocess.CompletedProcess([], 1, b'')) if failure == 'exit' else Mock(side_effect=error)
    monkeypatch.setattr(thumbs.subprocess, 'run', run)
    for _ in range(2):
        response = await client.get(url(a['FINAL_VIDEO']))
        assert response.status_code == 404 and 'secret' not in response.text and 'private' not in response.text
    assert run.call_count == 1 and run.call_args.kwargs['timeout'] == 15
    assert run.call_args.args[0][:2] == ['ffmpeg', '-nostdin']


async def test_source_identity_invalidates_cache_and_missing_file_never_serves_stale(context, video, monkeypatch):
    client, db, out, _ = context
    _, a = await seed(db, out, video); final = a['FINAL_VIDEO']
    original = thumbs._extract; run = Mock(wraps=original)
    monkeypatch.setattr(thumbs, '_extract', run)
    assert (await client.get(url(final))).status_code == 200
    info = final['path'].stat()
    os.utime(final['path'], ns=(info.st_atime_ns, info.st_mtime_ns + 1000000))
    assert (await client.get(url(final))).status_code == 200 and run.call_count == 2
    final['path'].unlink()
    assert (await client.get(url(final))).status_code == 404


async def test_cache_bounds_only_remove_managed_jpegs(context, video, monkeypatch):
    client, db, out, _ = context
    monkeypatch.setattr(thumbs, 'MAX_FILES', 2)
    monkeypatch.setattr(thumbs, 'MAX_BYTES', 8000)
    for _ in range(4):
        _, a = await seed(db, out, video)
        assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 200
    root = out/'production_thumbnails'/'v1'
    keep = root/'user.txt'; keep.write_text('keep')
    _, a = await seed(db, out, video)
    assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 200
    entries = list(root.glob('*.jpg'))
    assert len(entries) <= 2 and sum(p.stat().st_size for p in entries) <= 8000
    assert keep.read_text() == 'keep'


async def test_queue_is_bounded_single_flight_and_does_not_block_list(context, video, monkeypatch):
    client, db, out, _ = context
    _, a = await seed(db, out, video)
    entered, release = threading.Event(), threading.Event()
    real = thumbs._extract
    def extract(path):
        entered.set()
        assert release.wait(10)
        return real(path)
    run = Mock(side_effect=extract)
    monkeypatch.setattr(thumbs, '_extract', run)
    monkeypatch.setattr(thumbs, 'MAX_PENDING', 1)
    pending = asyncio.create_task(client.get(url(a['FINAL_VIDEO'])))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert (await asyncio.wait_for(client.get('/api/production/jobs'), 2)).status_code == 200
        assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 404
    finally:
        release.set()
    assert (await pending).status_code == 200
    assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 200
    assert run.call_count == 1 and thumbs._pending == 0


async def test_changed_source_during_extraction_is_not_cached(context, video, monkeypatch):
    client, db, out, _ = context; _, a = await seed(db, out, video)
    real = thumbs._extract
    def changed(path):
        data = real(path)
        info = path.stat(); os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns+1000000))
        return data
    monkeypatch.setattr(thumbs, '_extract', changed)
    assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 404
    assert not list((out/'production_thumbnails').rglob('*.jpg'))

async def test_completed_cleanup_keeps_thumbnail_and_final(context, video, monkeypatch):
    from tests.unit.test_production_cleanup_unified import plan, execute
    client, db, out, _ = context
    jid, a = await seed(db, out, video)
    initial = await client.get(url(a['FINAL_VIDEO']))
    assert initial.status_code == 200
    _, prepared = await plan(client, {'job_ids': [jid]})
    assert prepared.status_code == 200, prepared.text
    assert (await execute(client, prepared.json())).status_code == 200
    monkeypatch.setattr(thumbs, '_extract', Mock(side_effect=AssertionError('durable cache expected')))
    assert (await client.get(url(a['FINAL_VIDEO']))).content == initial.content
    assert a['FINAL_VIDEO']['path'].read_bytes() == video
    assert (await production.get_job(jid))['archived_at']


async def test_multiple_identical_requests_share_one_extraction(context, video, monkeypatch):
    client, db, out, _ = context; _, a = await seed(db, out, video)
    extract = Mock(wraps=thumbs._extract)
    monkeypatch.setattr(thumbs, '_extract', extract)
    replies = await asyncio.gather(*(client.get(url(a['FINAL_VIDEO'])) for _ in range(8)))
    assert all(r.status_code == 200 for r in replies)
    assert len({r.content for r in replies}) == 1 and extract.call_count == 1
    assert thumbs._pending == 0


async def test_cache_reparse_directory_fails_closed(context, video, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    client, db, out, _ = context; _, a = await seed(db, out, video)
    root = out/'production_thumbnails'
    root.mkdir()
    original = Path.lstat
    def lstat(path, *args, **kwargs):
        if path == root:
            return SimpleNamespace(st_mode=original(path).st_mode, st_file_attributes=0x400)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'lstat', lstat)
    assert (await client.get(url(a['FINAL_VIDEO']))).status_code == 404
    assert list(root.iterdir()) == []
