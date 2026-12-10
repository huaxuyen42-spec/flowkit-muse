from uuid import uuid4
import pytest
from agent.services.flow_target import target_value, target_json
from tests.unit.test_flow_target import bridge, TARGET
from tests.unit.test_production import client, database


def enable(monkeypatch):
    for key, value in dict(FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB='ACCOUNT_UNVERIFIED_ACCEPTED',
                           API_HOST='127.0.0.1', WS_HOST='127.0.0.1', API_PORT='18100', WS_PORT='19222').items():
        monkeypatch.setenv(key, value)


def explicit():
    return {**TARGET, 'account_path': '', 'selected_url': f"https://flow.google.com/project/{TARGET['project_id']}"}


def test_gate_and_legacy(monkeypatch):
    monkeypatch.delenv('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB', raising=False)
    assert target_value(TARGET) == TARGET
    with pytest.raises(ValueError): target_value(explicit())
    enable(monkeypatch)
    assert target_value(target_json(explicit())) == explicit()
    assert target_value(TARGET) == TARGET
    for url in [explicit()['selected_url']+'?authuser=1', 'https://flow.google.com/project/'+str(uuid4())]:
        with pytest.raises(ValueError): target_value({**explicit(), 'selected_url': url})
    monkeypatch.setenv('API_PORT', '8100')
    with pytest.raises(ValueError): target_value(explicit())


def test_production_opt_in_requires_its_own_pinned_pair(monkeypatch):
    """Production and Staging opt-ins are separate and never enable each other."""
    monkeypatch.delenv('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB', raising=False)
    for key, value in dict(FLOW_PROD_EXPLICIT_TAB='ACCOUNT_UNVERIFIED_ACCEPTED',
                           API_HOST='127.0.0.1', WS_HOST='127.0.0.1').items():
        monkeypatch.setenv(key, value)
    for api_port, ws_port in [('18100', '19222'), ('8100', '19222'), ('18100', '9222')]:
        monkeypatch.setenv('API_PORT', api_port)
        monkeypatch.setenv('WS_PORT', ws_port)
        with pytest.raises(ValueError):
            target_value(explicit())
    monkeypatch.setenv('API_PORT', '8100')
    monkeypatch.setenv('WS_PORT', '9222')
    assert target_value(explicit()) == explicit()
    # The Staging acknowledgement cannot turn the Production ports on either.
    monkeypatch.setenv('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB', 'ACCOUNT_UNVERIFIED_ACCEPTED')
    assert target_value(explicit()) == explicit()             # production opt-in still valid
    monkeypatch.delenv('FLOW_PROD_EXPLICIT_TAB')
    with pytest.raises(ValueError):
        target_value(explicit())


async def test_listing_marks_account_unverified_never_as_verified(monkeypatch):
    enable(monkeypatch)
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    target = explicit()
    b.result = {'tabs': [{'binding': target, 'name': 'hehee', 'url': target['selected_url']},
                         {'binding': TARGET, 'name': 'account',
                          'url': f"https://flow.google.com{TARGET['account_path']}/project/{TARGET['project_id']}"}]}
    rows = (await flow.list_flow_tabs())['tabs']
    assert rows[0]['binding'] == target and rows[0]['account_verified'] is False
    assert rows[1]['binding'] == TARGET and rows[1]['account_verified'] is True


async def test_explicit_select_revalidates_without_generation(client, database, monkeypatch):
    enable(monkeypatch)
    flow, a, b = await bridge(monkeypatch)
    a.result = {'tabs': []}
    target = explicit()
    b.result = {'tabs': [{'binding': target, 'name': 'hehee', 'url': target['selected_url']}]}
    monkeypatch.setattr('agent.services.flow_client.get_flow_client', lambda: flow)
    response = await client.post('/api/production/flow-tabs/select', json=target)
    assert response.status_code == 200, response.text
    assert response.json()['binding'] == target
    assert response.json()['project']['name'] == 'hehee'
    assert all(m['method'] == 'list_flow_tabs' for m in a.sent + b.sent)
    assert (await (await database.execute('SELECT COUNT(*) FROM production_job')).fetchone())[0] == 0
    b.result = {'tabs': []}
    assert (await client.post('/api/production/flow-tabs/select', json=target)).status_code == 409
