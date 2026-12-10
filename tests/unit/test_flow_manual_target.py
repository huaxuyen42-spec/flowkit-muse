"""Offline Manual Retry routing checks, ported from DEV; no generation."""
import pytest

from tests.unit.test_flow_target import bridge, TARGET, CONNECTION, OTHER


async def test_A_single_valid_target(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': dict(TARGET)}]}
    assert await flow.manual_regenerate_target(TARGET['project_id']) == TARGET


async def test_B_active_connection_empty_finds_other_connection(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': dict(TARGET)}]}
    assert await flow.manual_regenerate_target(TARGET['project_id']) == TARGET


async def test_C_wrong_project_binding_rejected_before_rpc(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': dict(TARGET)}]}
    wrong = {**TARGET, 'project_id': OTHER}
    with pytest.raises(ValueError, match='FLOW_TARGET_PROJECT_MISMATCH'):
        await flow.manual_regenerate_target(TARGET['project_id'], wrong)
    assert a.sent == [] and b.sent == []


async def test_D_stale_binding_recovers_same_project_account(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    live = {**TARGET, 'tab_id': 11, 'connection_id': str(CONNECTION)}
    b.result = {'tabs': [{'binding': live}]}
    stale = {**TARGET, 'tab_id': 2, 'connection_id': 'dddddddd-dddd-4ddd-8ddd-eeeeeeeeeeee'}
    assert await flow.manual_regenerate_target(TARGET['project_id'], stale) == live


async def test_E_ambiguous_targets_reject(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': [{'binding': {**TARGET, 'tab_id': 1, 'connection_id': OTHER}}]}
    b.result = {'tabs': [{'binding': dict(TARGET)}]}
    with pytest.raises(ValueError, match='FLOW_TARGET_AMBIGUOUS'):
        await flow.manual_regenerate_target(TARGET['project_id'])


async def test_F_verified_account_never_switches(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': {**TARGET, 'account_path': '/u/9'}}]}
    with pytest.raises(ValueError, match='FLOW_TARGET_ACCOUNT_MISMATCH'):
        await flow.manual_regenerate_target(TARGET['project_id'], TARGET)


async def test_G_no_target_raises(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': []}
    with pytest.raises(ValueError, match='FLOW_TARGET_UNAVAILABLE'):
        await flow.manual_regenerate_target(TARGET['project_id'])


async def test_H_no_matching_project_tab_is_unavailable_even_with_persisted(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': {**TARGET, 'project_id': 'other-project'}}]}
    with pytest.raises(ValueError, match='FLOW_TARGET_UNAVAILABLE'):
        await flow.manual_regenerate_target(TARGET['project_id'], TARGET)


async def test_I_invalid_persisted_binding_fails_closed(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    b.result = {'tabs': [{'binding': {**TARGET, 'account_path': '/u/9'}}]}
    with pytest.raises(ValueError, match='FLOW_TARGET_UNAVAILABLE'):
        await flow.manual_regenerate_target(TARGET['project_id'], {'project_id': TARGET['project_id']})


async def test_J_persisted_account_constraint_spans_connections(monkeypatch):
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': [{'binding': {**TARGET, 'account_path': '/u/9', 'tab_id': 5, 'connection_id': OTHER}}]}
    b.result = {'tabs': []}
    stale = {**TARGET, 'connection_id': 'dddddddd-dddd-4ddd-8ddd-eeeeeeeeeeee'}
    with pytest.raises(ValueError, match='FLOW_TARGET_ACCOUNT_MISMATCH'):
        await flow.manual_regenerate_target(TARGET['project_id'], stale)
