"""TASK 09.4 — Production opt-in for the non-/u/N/ ("account-unverified") tab binding.

Mirrors tests/unit/test_staging_explicit_tab.py on the Production ports via the
separate FLOW_PROD_EXPLICIT_TAB opt-in. Proves: default OFF, /u/N/ never regresses,
the Staging and Production opt-ins never cross, and selecting a tab still only
revalidates (no Job / generation is created).
"""
from uuid import uuid4
import pytest
from agent.services.flow_target import target_value, target_json
from tests.unit.test_flow_target import bridge, TARGET
from tests.unit.test_production import client, database

ACK = 'ACCOUNT_UNVERIFIED_ACCEPTED'


def _ports(monkeypatch, api, ws):
    monkeypatch.setenv('API_HOST', '127.0.0.1')
    monkeypatch.setenv('WS_HOST', '127.0.0.1')
    monkeypatch.setenv('API_PORT', api)
    monkeypatch.setenv('WS_PORT', ws)


def _tokens(monkeypatch, prod=None, staging=None):
    for key, value in (('FLOW_PROD_EXPLICIT_TAB', prod),
                       ('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB', staging)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def enable(monkeypatch):
    """Turn the Production opt-in ON: exact token + pinned Production ports/host."""
    _ports(monkeypatch, '8100', '9222')
    _tokens(monkeypatch, prod=ACK)


def explicit():
    return {**TARGET, 'account_path': '',
            'selected_url': f"https://flow.google.com/project/{TARGET['project_id']}"}


def test_gate_default_off_and_legacy_uN_preserved(monkeypatch):
    # Default OFF: no opt-in token even while the Production ports are set.
    _ports(monkeypatch, '8100', '9222')
    _tokens(monkeypatch)
    assert target_value(TARGET) == TARGET                      # /u/N/ always accepted
    with pytest.raises(ValueError):                            # account-unverified blocked
        target_value(explicit())
    # Turn the Production opt-in ON.
    enable(monkeypatch)
    assert target_value(target_json(explicit())) == explicit()  # explicit now accepted
    assert target_value(TARGET) == TARGET                       # /u/N/ byte-for-byte unchanged
    # The URL is pinned: a query string or a different project is rejected.
    for url in [explicit()['selected_url'] + '?authuser=1',
                'https://flow.google.com/project/' + str(uuid4())]:
        with pytest.raises(ValueError):
            target_value({**explicit(), 'selected_url': url})
    # /u/N/ must never carry an explicit-tab URL, opt-in or not.
    with pytest.raises(ValueError):
        target_value({**TARGET, 'selected_url': explicit()['selected_url']})


def test_staging_and_production_opt_ins_never_cross(monkeypatch):
    # Production token but on the Staging ports -> OFF.
    _ports(monkeypatch, '18100', '19222')
    _tokens(monkeypatch, prod=ACK)
    with pytest.raises(ValueError):
        target_value(explicit())
    # Staging token on the Production ports -> OFF (Staging key cannot open Production).
    _ports(monkeypatch, '8100', '9222')
    _tokens(monkeypatch, staging=ACK)
    with pytest.raises(ValueError):
        target_value(explicit())
    # Wrong token value on the right Production ports -> OFF.
    _ports(monkeypatch, '8100', '9222')
    _tokens(monkeypatch, prod='yes')
    with pytest.raises(ValueError):
        target_value(explicit())
    # Control: the correct Production token + ports is the only thing that opens it.
    _ports(monkeypatch, '8100', '9222')
    _tokens(monkeypatch, prod=ACK)
    assert target_value(explicit()) == explicit()


async def test_production_explicit_select_revalidates_without_generation(client, database, monkeypatch):
    enable(monkeypatch)
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    target = explicit()
    b.result = {'tabs': [{'binding': target, 'name': 'prod-explicit', 'url': target['selected_url']}]}
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)
    response = await client.post('/api/production/flow-tabs/select', json=target)
    assert response.status_code == 200, response.text
    assert response.json()['binding'] == target
    assert response.json()['project']['name'] == 'prod-explicit'
    assert all(m['method'] == 'list_flow_tabs' for m in a.sent + b.sent)
    assert (await (await database.execute('SELECT COUNT(*) FROM production_job')).fetchone())[0] == 0
    # A tab that no longer matches fails closed; nothing is created.
    b.result = {'tabs': []}
    assert (await client.post('/api/production/flow-tabs/select', json=target)).status_code == 409


async def test_multi_tab_and_multi_account_isolation_with_explicit_tab_enabled(monkeypatch):
    """With FLOW_PROD_EXPLICIT_TAB enabled, /u/0, /u/1 and unverified tabs stay strictly
    isolated: no cross-account fallback and ambiguous duplicates still fail closed."""
    from agent.services import flow_binding
    enable(monkeypatch)
    flow, a, b = await bridge(monkeypatch)
    u0 = {**TARGET, 'account_path': '/u/0', 'tab_id': 10}
    u1 = {**TARGET, 'account_path': '/u/1', 'tab_id': 11}
    unv1 = {**explicit(), 'tab_id': 12}
    unv2 = {**explicit(), 'tab_id': 13}
    a.result = {'tabs': []}
    b.result = {'tabs': [
        {'binding': u0, 'name': 'Acc0', 'url': f"https://flow.google.com/u/0/project/{TARGET['project_id']}"},
        {'binding': u1, 'name': 'Acc1', 'url': f"https://flow.google.com/u/1/project/{TARGET['project_id']}"},
        {'binding': unv1, 'name': 'Unv', 'url': unv1['selected_url']},
    ]}
    listing = await flow.list_flow_tabs()
    assert [(t['binding']['account_path'], t['account_verified']) for t in listing['tabs']] == [
        ('/u/0', True), ('/u/1', True), ('', False),
    ]
    resolved = await flow_binding.resolve(flow, TARGET['project_id'], u0)
    assert resolved == u0
    b.result = {'tabs': [
        {'binding': u1, 'name': 'Acc1', 'url': f"https://flow.google.com/u/1/project/{TARGET['project_id']}"},
        {'binding': unv1, 'name': 'Unv', 'url': unv1['selected_url']},
    ]}
    with pytest.raises(flow_binding.FlowBindingError) as exc:
        await flow_binding.resolve(flow, TARGET['project_id'], u0)
    assert exc.value.code == 'FLOW_TARGET_ACCOUNT_MISMATCH'
    b.result = {'tabs': [
        {'binding': unv1, 'name': 'Unv1', 'url': unv1['selected_url']},
        {'binding': unv2, 'name': 'Unv2', 'url': unv2['selected_url']},
    ]}
    with pytest.raises(flow_binding.FlowBindingError) as exc2:
        await flow_binding.resolve(flow, TARGET['project_id'], {**unv1, 'tab_id': 99})
    assert exc2.value.code == 'FLOW_TARGET_AMBIGUOUS'
