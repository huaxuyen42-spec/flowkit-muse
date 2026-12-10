"""UNIFIED BULK VIDEO ACTION (HYBRID): one click approves the exact shown
images, submits only missing clips, starts a scheduler scoped to this turn and
never duplicates/resubmits. The LAB is a scriptable stub; no real generation,
no real scheduler, no Flow dispatch."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent.db import production_vids_pipeline as pipeline
from agent.db import schema
from agent.db.production_vids import VidsTaskError
from agent.services import production_assets, vids_adapter
from agent.services.vids_client import VidsLabOffline, VidsLabRejected, VidsLabScopeUnsupported
from tests.unit.test_production_vids import LabStub, png_bytes

BATCH_ID = str(uuid4())
JOB_A = str(uuid4())
JOB_B = str(uuid4())
CLIP_A1 = str(uuid4())
CLIP_A2 = str(uuid4())
CLIP_B1 = str(uuid4())
IMAGE_A = str(uuid4())
IMAGE_B = str(uuid4())
PROFILE_ID = "prof_e1f9db5a"


class ScopedLabStub(LabStub):
    """LabStub plus the scoped scheduler surface; records the action order."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.events = []
        self.offline = False
        self.unsupported = False
        self.profiles_value = None
        self.scheduler_running = False
        self.scope_active = False
        self.scope_owner = None
        self.scope_ids = []
        self.start_error = None
        self.start_delay = 0.0
        self.fail_create_after = None
        self.started_with = None

    async def profiles(self):
        if self.offline:
            raise VidsLabOffline('LAB offline')
        return self.profiles_value or await super().profiles()

    async def create_task(self, **kwargs):
        if self.fail_create_after is not None and self.creates >= self.fail_create_after:
            raise VidsLabRejected('LAB rejected the create', 500)
        row = await super().create_task(**kwargs)
        self.events.append(('create', row['id']))
        return row

    async def scheduler_scope(self):
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        if self.offline:
            raise VidsLabOffline('LAB offline')
        if self.unsupported:
            raise VidsLabScopeUnsupported('old LAB without scoped scheduling')
        return {'scheduler_running': self.scheduler_running, 'scope_active': self.scope_active,
                'scope_size': len(self.scope_ids), 'scope_remaining': 0,
                'owner': self.scope_owner, 'scope_ids': list(self.scope_ids)}

    async def start_scheduler_scope(self, task_ids, owner=None, max_concurrent_generations=None):
        if self.start_error:
            raise self.start_error
        self.started_with = max_concurrent_generations
        self.events.append(('start', list(task_ids), owner))
        if self.scheduler_running:
            return {'started': False, 'running': True, 'scope_active': True, 'scope_size': len(task_ids),
                    'owner': self.scope_owner, 'owned': self.scope_owner == owner, 'reason': 'already_running'}
        self.scheduler_running = True
        self.scope_active = True
        self.scope_ids = list(task_ids)
        self.scope_owner = owner
        return {'started': True, 'running': True, 'scope_active': True, 'scope_size': len(task_ids),
                'owner': owner, 'owned': True, 'reason': None}

    async def stop_scheduler_scope(self, owner):
        self.events.append(('stop', owner))
        if not self.scheduler_running:
            return {'stopped': False, 'running': False, 'reason': 'not_running'}
        if owner != self.scope_owner:
            return {'stopped': False, 'running': True, 'reason': 'owner_mismatch'}
        self.scheduler_running = False
        self.scope_active = False
        self.scope_ids = []
        self.scope_owner = None
        return {'stopped': True, 'running': False, 'reason': None}


@pytest.fixture
async def database(tmp_path, monkeypatch):
    await schema.close_db()
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "vidsbulk.db")
    monkeypatch.setattr(schema, "_db_lock", asyncio.Lock())
    monkeypatch.setattr(production_assets, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(vids_adapter, "OUTPUT_DIR", tmp_path / "output")
    import agent.config
    monkeypatch.setattr(agent.config, "OUTPUT_DIR", tmp_path / "output")
    pipeline._ACTIVE_BATCHES.clear()
    pipeline._ACTION_SCOPES.clear()
    await schema.init_db()
    db = await schema.get_db()
    await db.execute("INSERT INTO project (id,name) VALUES (?,?)", (JOB_A, "Bulk project"))
    for job_id, name, approved in ((JOB_A, "Job A", IMAGE_A), (JOB_B, "Job B", None)):
        await db.execute("""INSERT INTO production_job
            (id,name,flowkit_project_id,orientation,material,image_prompt,review_mode,video_engine,
             execution_target,boundary_state,status,current_stage,approved_image_asset_id)
            VALUES (?,?,?, 'VERTICAL','realistic','prompt','HYBRID','GOOGLE_VIDS',
                    'IMAGE','IMAGE_READY','DRAFT','GENERATING_IMAGE',?)""",
            (job_id, name, JOB_A, approved))
    for clip_id, job_id, position in ((CLIP_A1, JOB_A, 1), (CLIP_A2, JOB_A, 2), (CLIP_B1, JOB_B, 1)):
        await db.execute("INSERT INTO production_clip (id,job_id,position,prompt) VALUES (?,?,?,?)",
                         (clip_id, job_id, position, f"Motion {position}"))
    for job_id, image_id in ((JOB_A, IMAGE_A), (JOB_B, IMAGE_B)):
        job_dir = tmp_path / "output" / "production" / job_id / "generated"
        job_dir.mkdir(parents=True)
        image = job_dir / f"{image_id}.png"
        image.write_bytes(png_bytes())
        await db.execute("""INSERT INTO production_asset
            (id,job_id,kind,status,local_path,flow_media_id,metadata)
            VALUES (?,?,'GENERATED_IMAGE','COMPLETED',?,?,?)""",
            (image_id, job_id, str(image), str(uuid4()),
             json.dumps({"local_verified": True, "content_type": "image/png",
                         "size_bytes": image.stat().st_size})))
        await db.execute("""INSERT INTO production_attempt
            (id,job_id,stage,attempt_number,output_asset_id,status)
            VALUES (?,?,'GENERATING_IMAGE',1,?,'COMPLETED')""", (str(uuid4()), job_id, image_id))
    await db.execute("""INSERT INTO production_input_batch
        (id,idempotency_key,request_fingerprint,name,flowkit_project_id,orientation,material,image_prompt,
         clip_prompts,kol_enabled,review_mode,video_engine,vids_profile_id,vids_model,vids_aspect_ratio,
         vids_duration_sec,materialized_at)
        VALUES (?,?,'fp','Lô bulk',?, 'VERTICAL','realistic','image prompt',?,0,'HYBRID','GOOGLE_VIDS',?,
                'OMNI_1080P','9:16',8, strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
        (BATCH_ID, f"key-{BATCH_ID}", JOB_A, json.dumps(["a", "b", "c"]), PROFILE_ID))
    await db.execute("""INSERT INTO production_input_batch_item (input_batch_id,job_id,position,original_filename)
        VALUES (?,?,1,'a.png'),(?,?,2,'b.png')""", (BATCH_ID, JOB_A, BATCH_ID, JOB_B))
    await db.commit()
    yield db
    pipeline._ACTIVE_BATCHES.clear()
    pipeline._ACTION_SCOPES.clear()
    await schema.close_db()


def install_lab(monkeypatch, stub):
    monkeypatch.setattr(vids_adapter, "VidsLabClient", lambda *a, **k: stub)


async def start(job_ids):
    return await pipeline.start_selected(BATCH_ID, job_ids)


async def approved_image(db, job_id):
    cursor = await db.execute("SELECT approved_image_asset_id FROM production_job WHERE id=?", (job_id,))
    return (await cursor.fetchone())[0]


async def vids_rows(db, job_id):
    cursor = await db.execute("SELECT status,lab_task_id,error_code FROM production_vids_task WHERE job_id=? ORDER BY rowid",
                              (job_id,))
    return await cursor.fetchall()


async def seed_vids_task(db, job_id, clip_id, status, lab_status=None, lab_task_id=None):
    attempt_id = str(uuid4())
    await db.execute("""INSERT INTO production_attempt (id,job_id,clip_id,stage,attempt_number,status)
        VALUES (?,?,?,'GENERATING_CLIPS',1,'PROCESSING')""", (attempt_id, job_id, clip_id))
    await db.execute("""INSERT INTO production_vids_task
        (id,attempt_id,job_id,clip_id,position,prompt,profile_id,model,aspect_ratio,duration_sec,
         lab_task_id,lab_status,status)
        VALUES (?,?,?,?,1,'prompt',?,'OMNI_1080P','9:16',8,?,?,?)""",
        (str(uuid4()), attempt_id, job_id, clip_id, PROFILE_ID, lab_task_id, lab_status, status))
    await db.commit()
    return attempt_id


async def test_one_click_approves_enqueues_then_starts_scoped_scheduler(database, monkeypatch):
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    payload = await start([JOB_A, JOB_B])
    action = payload["action"]
    # Job A was already approved (skip); Job B is approved exactly at its shown READY version.
    assert action["approved"] == [JOB_B] and action["already_approved"] == [JOB_A]
    assert await approved_image(database, JOB_B) == IMAGE_B
    assert {item["clip_id"] for item in action["submitted"]} == {CLIP_A1, CLIP_A2, CLIP_B1}
    assert action["blocked"] == [] and action["errors"] == []
    assert stub.creates == 3
    # One scoped start, after every submission, covering exactly this turn's LAB tasks.
    assert [event[0] for event in stub.events] == ["create", "create", "create", "start"]
    task_ids = {item["lab_task_id"] for item in action["submitted"]}
    assert set(stub.scope_ids) == task_ids
    assert action["scheduler"]["started"] is True and action["scheduler"]["running"] is True
    assert pipeline._ACTION_SCOPES[BATCH_ID]["task_ids"] == sorted(task_ids)


async def test_only_ticked_products_are_approved_and_submitted(database, monkeypatch):
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    action = (await start([JOB_A]))["action"]
    assert action["approved"] == []
    assert {item["clip_id"] for item in action["submitted"]} == {CLIP_A1, CLIP_A2}
    assert stub.creates == 2
    assert await approved_image(database, JOB_B) is None
    assert await vids_rows(database, JOB_B) == []
    assert len(stub.scope_ids) == 2


async def test_double_click_never_submits_twice(database, monkeypatch):
    stub = ScopedLabStub()
    stub.start_delay = 0.05
    install_lab(monkeypatch, stub)
    results = await asyncio.gather(start([JOB_A]), start([JOB_A]), return_exceptions=True)
    failures = [value for value in results if isinstance(value, Exception)]
    assert len(failures) == 1 and failures[0].code == "VIDS_BATCH_BUSY"
    assert stub.creates == 2
    assert len([row for row in await vids_rows(database, JOB_A)]) == 2


async def test_lab_offline_blocks_before_any_approval_or_submission(database, monkeypatch):
    stub = ScopedLabStub()
    stub.offline = True
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await start([JOB_A, JOB_B])
    assert info.value.code == "VIDS_LAB_OFFLINE"
    assert stub.creates == 0
    assert await approved_image(database, JOB_B) is None
    assert await vids_rows(database, JOB_A) == []


async def test_disabled_profile_blocks_before_any_approval(database, monkeypatch):
    stub = ScopedLabStub()
    stub.profiles_value = [{"id": PROFILE_ID, "enabled": False, "status": "disabled"}]
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await start([JOB_B])
    assert info.value.code == "VIDS_PROFILE_DISABLED"
    assert stub.creates == 0
    assert await approved_image(database, JOB_B) is None


async def test_foreign_or_global_scheduler_run_blocks_the_action(database, monkeypatch):
    stub = ScopedLabStub()
    stub.scheduler_running = True
    stub.scope_active = False
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await start([JOB_B])
    assert info.value.code == "VIDS_SCHEDULER_BUSY"
    assert stub.creates == 0
    assert await approved_image(database, JOB_B) is None


async def test_old_lab_without_scoped_scheduling_fails_closed(database, monkeypatch):
    stub = ScopedLabStub()
    stub.unsupported = True
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await start([JOB_A])
    assert info.value.code == "VIDS_SCOPE_UNSUPPORTED"
    assert stub.creates == 0


async def test_in_flight_and_unknown_tasks_are_never_duplicated(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="queued", lab_task_id="task_live")
    await seed_vids_task(database, JOB_A, CLIP_A2, "UNKNOWN")
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    action = (await start([JOB_A]))["action"]
    assert stub.creates == 0
    assert action["submitted"] == []
    assert [item["clip_id"] for item in action["skipped"]] == [CLIP_A1]
    assert [item["clip_id"] for item in action["blocked"]] == [CLIP_A2]
    # Only the already queued task is put in scope; the unknown one is never resent.
    assert stub.scope_ids == ["task_live"]


async def test_partial_submit_failure_keeps_successes_and_reports_the_rest(database, monkeypatch):
    stub = ScopedLabStub()
    stub.fail_create_after = 1
    install_lab(monkeypatch, stub)
    action = (await start([JOB_A]))["action"]
    assert len(action["submitted"]) == 1
    assert len(action["errors"]) == 1
    assert stub.creates == 1
    statuses = sorted(row[0] for row in await vids_rows(database, JOB_A))
    assert statuses == ["FAILED", "SUBMITTED"]
    assert set(stub.scope_ids) == {action["submitted"][0]["lab_task_id"]}
    # A later click never resubmits the failed/terminal attempt. The previous
    # scoped run has finished (the LAB turned itself OFF).
    stub.scheduler_running = False
    stub.scope_active = False
    stub.fail_create_after = None
    second = (await start([JOB_A]))["action"]
    assert second["submitted"] == [] and stub.creates == 1


async def test_scheduler_start_failure_reports_honestly_without_rollback(database, monkeypatch):
    stub = ScopedLabStub()
    stub.start_error = VidsLabRejected('LAB scheduler refused', 500)
    install_lab(monkeypatch, stub)
    action = (await start([JOB_A]))["action"]
    assert len(action["submitted"]) == 2
    assert action["scheduler"]["started"] is False and action["scheduler"]["running"] is False
    assert 'refused' in action["scheduler"]["reason"]
    assert pipeline._ACTION_SCOPES == {}
    assert len(await vids_rows(database, JOB_A)) == 2


async def test_resume_reuses_queued_tasks_and_never_creates_new_ones(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="queued", lab_task_id="task_q1")
    await seed_vids_task(database, JOB_A, CLIP_A2, "SUBMITTED", lab_status="retry_wait", lab_task_id="task_q2")
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    state = await pipeline.scheduler_state(BATCH_ID)
    assert state["queued_tasks"] == 2 and state["can_resume"] is True and state["running"] is False
    payload = await pipeline.resume_batch(BATCH_ID)
    assert payload["resume"]["started"] is True and payload["resume"]["queued"] == 2
    assert stub.creates == 0
    assert sorted(stub.scope_ids) == ["task_q1", "task_q2"]
    # While that run is active a second resume is refused, never widened.
    with pytest.raises(VidsTaskError) as info:
        await pipeline.resume_batch(BATCH_ID)
    assert info.value.code == "VIDS_SCHEDULER_BUSY"


async def test_scope_released_only_after_all_tasks_are_terminal(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="queued", lab_task_id="task_q1")
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    await pipeline.resume_batch(BATCH_ID)
    assert await pipeline.release_owned_scope(BATCH_ID) is None
    assert stub.scheduler_running is True and BATCH_ID in pipeline._ACTION_SCOPES
    await database.execute("UPDATE production_vids_task SET status='COMPLETED' WHERE lab_task_id='task_q1'")
    await database.commit()
    result = await pipeline.release_owned_scope(BATCH_ID)
    assert result == {"stopped": True, "running": False, "reason": None}
    assert stub.scheduler_running is False and BATCH_ID not in pipeline._ACTION_SCOPES
    # Second call is a no-op (nothing was started by this turn anymore).
    assert await pipeline.release_owned_scope(BATCH_ID) is None


async def test_resume_action_is_hidden_when_scheduler_runs_or_lab_is_offline(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="queued", lab_task_id="task_q1")
    stub = ScopedLabStub()
    stub.scheduler_running = True
    stub.scope_active = True
    install_lab(monkeypatch, stub)
    state = await pipeline.scheduler_state(BATCH_ID)
    assert state["can_resume"] is False and state["running"] is True
    stub.scheduler_running = False
    stub.scope_active = False
    stub.offline = True
    offline = await pipeline.scheduler_state(BATCH_ID)
    assert offline["reachable"] is False and offline["can_resume"] is False
    assert offline["queued_tasks"] == 1 and offline["error"]


async def test_single_retry_reuses_the_queued_lab_task_and_dispatches_it(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="queued", lab_task_id="task_q1")
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    payload = await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    # The exact stored task is dispatched; nothing is submitted a second time.
    assert stub.creates == 0
    assert [event[0] for event in stub.events] == ["start"]
    assert stub.events[0][1] == ["task_q1"]
    assert stub.events[0][2].startswith(f"flowkit:{BATCH_ID}:")
    assert payload["retry"]["reused"] is True
    assert payload["retry"]["scheduler"]["started"] is True
    assert [tuple(row) for row in await vids_rows(database, JOB_A)] == [("SUBMITTED", "task_q1", None)]
    assert pipeline._ACTION_SCOPES[BATCH_ID]["task_ids"] == ["task_q1"]


async def test_single_retry_submits_once_then_starts_the_scoped_scheduler(database, monkeypatch):
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    payload = await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert stub.creates == 1
    rows = await vids_rows(database, JOB_A)
    assert len(rows) == 1 and rows[0][0] == "SUBMITTED"
    assert payload["retry"]["reused"] is False
    assert stub.scope_ids == [rows[0][1]]
    # The same click again on a queued clip never resubmits; it only re-dispatches.
    again = await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert stub.creates == 1 and again["retry"]["reused"] is True


async def test_single_retry_never_creates_a_task_the_lab_cannot_dispatch(database, monkeypatch):
    stub = ScopedLabStub()
    stub.offline = True
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert info.value.code == "VIDS_LAB_OFFLINE"
    assert stub.creates == 0 and await vids_rows(database, JOB_A) == []
    stub.offline = False
    stub.scheduler_running = True  # another turn owns the LAB right now
    with pytest.raises(VidsTaskError) as busy:
        await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert busy.value.code == "VIDS_SCHEDULER_BUSY"
    assert stub.creates == 0 and await vids_rows(database, JOB_A) == []


async def test_single_retry_refuses_while_the_task_is_still_running(database, monkeypatch):
    await seed_vids_task(database, JOB_A, CLIP_A1, "SUBMITTED", lab_status="running", lab_task_id="task_run")
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert info.value.code == "VIDS_TASK_UNRESOLVED"
    assert stub.events == [] and stub.creates == 0


async def test_single_retry_reports_a_scheduler_failure_instead_of_a_silent_queue(database, monkeypatch):
    stub = ScopedLabStub()
    stub.start_error = VidsLabRejected('LAB scheduler đang chạy cho phạm vi khác', 409)
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as info:
        await pipeline.generate_clip(BATCH_ID, JOB_A, CLIP_A1, auto_dispatch=True)
    assert info.value.code == "VIDS_SCHEDULER_START_FAILED"
    assert "xếp hàng" in str(info.value)
    rows = await vids_rows(database, JOB_A)
    assert len(rows) == 1 and rows[0][0] == "SUBMITTED"
    # The queued task is still rescuable with the exact stored lab_task_id.
    stub.start_error = None
    payload = await pipeline.resume_batch(BATCH_ID)
    assert payload["resume"]["started"] is True
    assert stub.scope_ids == [rows[0][1]] and stub.creates == 1


async def test_explicit_empty_selection_is_refused_and_never_means_all(database, monkeypatch):
    stub = ScopedLabStub()
    install_lab(monkeypatch, stub)
    with pytest.raises(VidsTaskError) as refused:
        await start([])
    assert refused.value.code == "VIDS_JOB_REQUIRED" and refused.value.status == 400
    # An empty list is a no-op with no side effects, never "every product".
    assert stub.events == [] and stub.creates == 0
    assert await approved_image(database, JOB_A) == IMAGE_A
    assert await approved_image(database, JOB_B) is None
    assert await vids_rows(database, JOB_A) == [] and await vids_rows(database, JOB_B) == []
    assert pipeline._ACTION_SCOPES == {}
