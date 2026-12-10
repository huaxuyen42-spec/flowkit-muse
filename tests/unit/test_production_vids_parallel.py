"""PER-BATCH MAX WORKERS (HYBRID): the setting is stored per batch, handed to
every scoped start/resume and hot-applied to this batch's running LAB scope.
The LAB is a scriptable stub: no real generation, no real scheduler."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agent.db import production_vids
from agent.db import production_vids_pipeline as pipeline
from agent.db.production_vids import VidsTaskError
from agent.models.production import VidsConcurrencyConfig
from agent.services.vids_client import VidsLabRejected, VidsLabScopeUnsupported
from tests.unit.test_production_vids_bulk import (  # noqa: F401 - fixture re-export
    BATCH_ID, CLIP_A1, JOB_A, ScopedLabStub, database, install_lab,
    seed_vids_task, start,
)


class LimitLabStub(ScopedLabStub):
    """Scoped stub plus the hot-limit surface of the parallel LAB."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.limit_calls = []
        self.max_concurrent_generations = 1
        self.active_generations = 0

    async def scheduler_scope(self):
        state = await super().scheduler_scope()
        state.update(max_concurrent_generations=self.max_concurrent_generations,
                     active_generations=self.active_generations)
        return state

    async def start_scheduler_scope(self, task_ids, owner=None, max_concurrent_generations=None):
        result = await super().start_scheduler_scope(
            task_ids, owner=owner, max_concurrent_generations=max_concurrent_generations)
        if max_concurrent_generations is not None:
            self.max_concurrent_generations = max_concurrent_generations
        result['max_concurrent_generations'] = self.max_concurrent_generations
        return result

    async def set_scheduler_limit(self, owner, max_concurrent_generations):
        if self.unsupported:
            raise VidsLabScopeUnsupported('LAB cũ chưa hỗ trợ hot limit')
        self.limit_calls.append((owner, max_concurrent_generations))
        if not self.scheduler_running or owner != self.scope_owner:
            raise VidsLabRejected('owner mismatch', 409)
        self.max_concurrent_generations = max_concurrent_generations
        return {'updated': True, 'owner': owner,
                'max_concurrent_generations': max_concurrent_generations,
                'active_generations': self.active_generations}


async def test_max_workers_defaults_to_one_and_is_stored_per_batch(database):
    assert await production_vids.get_max_workers(database, BATCH_ID) == 1
    assert await production_vids.set_max_workers(database, BATCH_ID, 3) == 3
    assert await production_vids.get_max_workers(database, BATCH_ID) == 3
    other = str(uuid4())
    assert await production_vids.get_max_workers(database, other) == 1
    await production_vids.set_max_workers(database, other, 2)
    assert await production_vids.get_max_workers(database, BATCH_ID) == 3
    assert await production_vids.get_max_workers(database, other) == 2


async def test_max_workers_is_validated_and_limited(database, monkeypatch):
    install_lab(monkeypatch, LimitLabStub())
    assert await production_vids.set_max_workers(database, BATCH_ID, 99) == production_vids.MAX_WORKERS_MAX
    assert await production_vids.set_max_workers(database, BATCH_ID, "2") == 2
    with pytest.raises(VidsTaskError) as low:
        await pipeline.set_max_workers(BATCH_ID, 0)
    assert low.value.code == 'VIDS_MAX_WORKERS_INVALID' and low.value.status == 400
    assert await production_vids.get_max_workers(database, BATCH_ID) == 2
    assert (await pipeline.set_max_workers(BATCH_ID, 9))['max_workers'] == production_vids.MAX_WORKERS_MAX


def test_concurrency_config_bounds():
    assert VidsConcurrencyConfig(max_workers=5).max_workers == 5
    for invalid in (0, 6, -1):
        with pytest.raises(ValidationError):
            VidsConcurrencyConfig(max_workers=invalid)


async def test_start_selected_hands_the_batch_max_workers_to_the_lab(database, monkeypatch):
    stub = LimitLabStub()
    install_lab(monkeypatch, stub)
    await production_vids.set_max_workers(database, BATCH_ID, 4)
    payload = await start([JOB_A])
    assert stub.started_with == 4
    assert stub.max_concurrent_generations == 4
    assert payload['action']['scheduler']['max_concurrent_generations'] == 4
    assert pipeline._ACTION_SCOPES[BATCH_ID]['max_workers'] == 4


async def test_resume_hands_the_stored_max_workers_to_the_lab(database, monkeypatch):
    stub = LimitLabStub()
    install_lab(monkeypatch, stub)
    await production_vids.set_max_workers(database, BATCH_ID, 3)
    await seed_vids_task(database, JOB_A, CLIP_A1, 'SUBMITTED',
                         lab_status='queued', lab_task_id='lab-queued-1')
    payload = await pipeline.resume_batch(BATCH_ID)
    assert stub.started_with == 3
    assert payload['resume']['max_concurrent_generations'] == 3


async def test_saving_hot_applies_to_this_batch_running_scope(database, monkeypatch):
    stub = LimitLabStub()
    install_lab(monkeypatch, stub)
    await start([JOB_A])
    owner = pipeline._ACTION_SCOPES[BATCH_ID]['owner']
    stub.active_generations = 2
    state = await pipeline.set_max_workers(BATCH_ID, 4)
    assert stub.limit_calls == [(owner, 4)]
    assert state['hot_applied'] is True and state['hot_error'] is None
    assert state['saved'] == 4 and state['max_workers'] == 4
    assert state['active_generations'] == 2
    assert state['max_concurrent_generations'] == 4
    # Lowering the limit updates the scope but never stops it or aborts a run.
    lowered = await pipeline.set_max_workers(BATCH_ID, 1)
    assert lowered['hot_applied'] is True and stub.scheduler_running is True
    assert [event[0] for event in stub.events][-1] == 'start'


async def test_saving_never_touches_another_owners_scope(database, monkeypatch):
    stub = LimitLabStub()
    stub.scheduler_running = True
    stub.scope_active = True
    stub.scope_owner = 'flowkit:other-batch:abc123'
    stub.scope_ids = ['lab-foreign']
    install_lab(monkeypatch, stub)
    pipeline._ACTION_SCOPES.clear()
    state = await pipeline.set_max_workers(BATCH_ID, 2)
    assert stub.limit_calls == []
    assert state['hot_applied'] is False and state['saved'] == 2
    assert await production_vids.get_max_workers(database, BATCH_ID) == 2


async def test_scheduler_state_reports_limit_and_live_generations(database, monkeypatch):
    stub = LimitLabStub()
    install_lab(monkeypatch, stub)
    await start([JOB_A])
    stub.active_generations = 3
    stub.max_concurrent_generations = 5
    state = await pipeline.scheduler_state(BATCH_ID)
    assert state['reachable'] is True and state['owned'] is True
    assert state['max_workers'] == 1 and state['max_concurrent_generations'] == 5
    assert state['active_generations'] == 3


async def test_max_workers_write_requires_a_known_batch(database, monkeypatch):
    install_lab(monkeypatch, LimitLabStub())
    with pytest.raises(VidsTaskError) as missing:
        await pipeline.set_max_workers(str(uuid4()), 2)
    assert missing.value.code == 'VIDS_BATCH_UNKNOWN' and missing.value.status == 404


async def test_old_lab_reports_the_saved_value_without_a_hot_apply(database, monkeypatch):
    stub = LimitLabStub()
    install_lab(monkeypatch, stub)
    await start([JOB_A])
    stub.unsupported = True
    state = await pipeline.set_max_workers(BATCH_ID, 3)
    assert state['saved'] == 3 and state['hot_applied'] is False
    assert 'chưa hỗ trợ' in state['hot_error']
    assert stub.max_concurrent_generations == 1
