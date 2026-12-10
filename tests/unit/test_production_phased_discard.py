"""Operator discard closes only UNSENT pending requests; sent work stays untouched."""
from uuid import uuid4

from agent.db import crud, production, production_workflow as workflow
from tests.unit.test_production_phased import (
    phased, client, database, materialized, generate_all_images, review,
)

URL = '/api/production/input-batches/{bid}/phased/discard-pending'


async def _pending_rows(database, batch):
    cur = await database.execute(
        """SELECT r.id, r.status, r.request_id FROM request r
           WHERE r.status='PENDING' AND r.id IN
             (SELECT request_id FROM production_attempt a
              JOIN production_input_batch_item i ON i.job_id=a.job_id
              WHERE i.input_batch_id=?)""", (batch['id'],))
    return [dict(r) for r in await cur.fetchall()]


async def test_discard_closes_unsent_pending_and_blocks_reclaim(phased, database):
    client_, flow, runner = phased
    batch = await materialized(client_, 2)
    # Two jobs get a queued-but-unsent regenerate request each (like the Denx state).
    from agent.db import crud
    for item in (await review(client_, batch))['items']:
        job = await production.get_job(item['job_id'])
        rid = await crud.insert_request(database, 'REGENERATE_IMAGE',
                                        orientation=job['orientation'],
                                        project_id=job['flowkit_project_id'],
                                        video_id=job['flowkit_video_id'])
        await database.execute(
            "INSERT INTO production_attempt(id,job_id,stage,attempt_number,request_id,status)"
            " VALUES(?,?,?,?,?, 'PENDING')",
            (str(uuid4()), job['id'], 'GENERATING_IMAGE', 90, rid))
    await database.commit()
    assert len(await _pending_rows(database, batch)) == 2

    # Refusal without confirm.
    response = await client_.post(URL.format(bid=batch['id']), json={'confirm': False})
    assert response.status_code == 422
    assert len(await _pending_rows(database, batch)) == 2

    result = (await client_.post(URL.format(bid=batch['id']), json={'confirm': True})).json()
    assert result == {'closed_requests': 2, 'closed_attempts': 2, 'stopped_jobs': 0, 'skipped': 0}
    assert await _pending_rows(database, batch) == []
    # Every closed attempt is terminal and marked with the discard marker.
    jobs = [await production.get_job(i['job_id']) for i in (await review(client_, batch))['items']]
    closed = [a for job in jobs for a in job['attempts'] if a['attempt_number'] == 90]
    assert len(closed) == 2
    assert all(a['status'] == 'FAILED' and a['error'] == workflow.OPERATOR_DISCARD for a in closed)
    for attempt in closed:
        rid = attempt['request_id']
        await workflow.record_binding_wait(rid, 'stale lookup')
        assert await workflow.claim_generation(rid) is False
        assert (await crud.get_request(rid))['error_message'] == workflow.OPERATOR_DISCARD


async def test_discard_unknown_batch_404(client):
    response = await client.post(URL.format(bid=str(uuid4())), json={'confirm': True})
    assert response.status_code == 404


async def test_discard_skips_sent_and_terminal_work(phased, database):
    client_, flow, runner = phased
    batch = await materialized(client_, 1)
    await generate_all_images(runner, batch)
    # Simulate the Denx mix: one unsent PENDING + one sent PROCESSING (has op id).
    item = (await review(client_, batch))['items'][0]
    job = await production.get_job(item['job_id'])
    image_attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    from agent.db import crud
    rid = await crud.insert_request(database, 'REGENERATE_IMAGE',
                                    orientation=job['orientation'],
                                    project_id=job['flowkit_project_id'],
                                    video_id=job['flowkit_video_id'])
    await database.execute(
        "INSERT INTO production_attempt(id,job_id,stage,attempt_number,request_id,status)"
        " VALUES(?,?,?,?,?, 'PENDING')",
        (str(uuid4()), job['id'], 'GENERATING_IMAGE', 91, rid))
    # The completed image attempt already went through Google: op id + COMPLETED.
    await database.execute(
        "UPDATE request SET request_id=? WHERE id=?",
        (str(uuid4()), image_attempt['request_id']))
    await database.commit()
    result = (await client_.post(URL.format(bid=batch['id']), json={'confirm': True})).json()
    assert result['closed_requests'] == 1, 'only the unsent request closes'
    row = dict(await (await database.execute(
        "SELECT status FROM request WHERE id=?", (image_attempt['request_id'],))).fetchone())
    assert row['status'] == 'COMPLETED', 'sent work is never touched'
    # Re-running is a no-op.
    result2 = (await client_.post(URL.format(bid=batch['id']), json={'confirm': True})).json()
    assert result2 == {'closed_requests': 0, 'closed_attempts': 0, 'stopped_jobs': 0, 'skipped': 0}


async def test_discard_stops_unqueued_preparation(phased, database):
    client_, flow, runner = phased
    batch = await materialized(client_, 2)
    other = await materialized(client_, 1)
    jobs = [job['id'] for job in batch['jobs']]
    outside = other['jobs'][0]['id']
    await database.executemany('''UPDATE production_job SET status='WAITING_CONNECTION',
                                  current_stage='PREPARING' WHERE id=?''', [(j,) for j in jobs + [outside]])
    await workflow._new_attempt(database, jobs[0], 'PREPARING')
    await database.commit()
    result = await client_.post(URL.format(bid=batch['id']), json={'confirm': True})
    assert result.json() == {'closed_requests': 0, 'closed_attempts': 1, 'stopped_jobs': 2, 'skipped': 0}
    for jid in jobs:
        assert await workflow.reconcile(jid, connected=True, batch=True, effective_prompts={}) is None
        job = await production.get_job(jid)
        assert job['status'] == 'FAILED' and job['error'] == workflow.OPERATOR_DISCARD
    assert (await production.get_job(outside))['status'] == 'WAITING_CONNECTION'
