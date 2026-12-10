"""TASK06 gaps: fresh-process final recovery and startup classification for PHASED."""
import asyncio
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from agent.db import crud, production, schema, production_workflow as workflow
from agent.db import production_phased_final as finals
from agent.sdk.services import operations
from agent.services import production_assets as assets
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker import processor
from tests.unit.test_production_phased import client, database, phased, materialized, generate_all_images, all_requests
from tests.unit.test_production_phased_clips import advance
from tests.unit.test_production_phased_final import prepared
from tests.unit.test_production_finalize import media
from tests.unit.test_production_orchestrator import no_delay


async def test_finalizing_recovers_in_fresh_process_without_reassembling_completed(phased, monkeypatch, media):
    client, flow, runner, batch = await prepared(phased, monkeypatch, media)
    before = await all_requests(batch['jobs'])
    await finals.start(batch['id'])
    await schema.close_db()
    # New interpreter, real SQLite, real orchestrator and finalizer. No seed/reset.
    code = '''
import asyncio, sys
from pathlib import Path
def no_network(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        raise RuntimeError('TASK06: network forbidden')
from agent.db import schema, crud
from agent.services import production_assets as assets
from agent.services.production_orchestrator import ProductionOrchestrator
from agent.worker.processor import WorkerController
from tests.unit.test_production_orchestrator import FakeFlow, no_delay
schema.DB_PATH = Path(sys.argv[1])
assets.OUTPUT_DIR = Path(sys.argv[2])
async def main():
    # Windows asyncio creates its internal socketpair while constructing the loop.
    # Install the deny-all hook after that, before any application recovery work.
    sys.addaudithook(no_network)
    crud._db_lock = schema._db_lock
    await WorkerController()._cleanup_stale_processing()
    flow = FakeFlow()
    await ProductionOrchestrator(flow, rate_limiter=no_delay).tick()
    assert not flow.images and not flow.videos and not flow.uploads
    await schema.close_db()
asyncio.run(main())
'''
    command = [sys.executable, '-B', '-c', code, str(schema.DB_PATH), str(assets.OUTPUT_DIR)]
    result = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    saved = [await production.get_job(j['id']) for j in batch['jobs']]
    assert all(j['status'] == 'COMPLETED' for j in saved)
    stamps = [Path(j['final_video']['local_path']).stat().st_mtime_ns for j in saved]
    await schema.close_db()
    result = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    assert [await production.get_job(j['id']) for j in batch['jobs']] == saved
    assert [Path(j['final_video']['local_path']).stat().st_mtime_ns for j in saved] == stamps
    assert await all_requests(batch['jobs']) == before
    # Repeated dashboard data reads are passive and return identical selections.
    endpoint = f"/api/production/input-batches/{batch['id']}/phased/videos"
    first = (await client.get(endpoint)).json()
    assert (await client.get(endpoint)).json() == first
    assert (await finals.start(batch['id']))['started_job_ids'] == []


@pytest.mark.parametrize('known_operation', [False, True])
async def test_clip_startup_recovery_never_resubmits(phased, monkeypatch, known_operation):
    client, flow, runner = phased
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    batch = await materialized(client, 1, clip_prompts=['A'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()
    req = next(r for r in await all_requests(batch['jobs']) if r['type'] == 'GENERATE_VIDEO')
    assert await workflow.claim_generation(req['id'])
    op = str(uuid4())
    if known_operation:
        await crud.update_request(req['id'], request_id=op)
    await schema.close_db()
    await processor.WorkerController()._cleanup_stale_processing()
    resumed = await crud.get_request(req['id'])
    new_runner = ProductionOrchestrator(flow, rate_limiter=no_delay)
    if known_operation:
        assert resumed['request_id'] == op and resumed['status'] == 'PENDING'
        await processor._process_one(resumed)
        assert flow.polls[0][0]['operation']['name'] == op
    else:
        assert resumed['status'] == 'FAILED' and resumed['error_message'].startswith(workflow.HOLD)
    await new_runner.tick()
    await advance(client, batch)
    await new_runner.tick()
    assert flow.videos == []
    assert len([r for r in await all_requests(batch['jobs']) if r['type']=='GENERATE_VIDEO']) == 1
    job = await production.get_job(batch['jobs'][0]['id'])
    assert job['boundary_state'] == 'CLIPS_READY' if known_operation else job['status'] == 'WAITING_CONNECTION'
