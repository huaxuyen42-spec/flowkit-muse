"""FLOWKIT_MODES UI display config: defaults, MUSE-only, validation and batch-center routing."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent import config
from tests.unit.test_production_input import client, database, create_plan, PROJECT_ID  # noqa: F401

REPO = Path(__file__).resolve().parents[2]


def _import_modes(env):
    keep = {k: v for k, v in os.environ.items() if k in ('SYSTEMROOT', 'PATH', 'TEMP', 'TMP')}
    code = 'import json; from agent import config; print(json.dumps(config.ui_config()))'
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=REPO,
        env={**keep, **env},
        capture_output=True,
        text=True,
    )


def test_parse_ui_modes_defaults_subset_and_dedup():
    assert config.parse_ui_modes('') == config.VALID_UI_MODES
    assert config.parse_ui_modes('   ') == config.VALID_UI_MODES
    assert config.parse_ui_modes('MUSE') == ('MUSE',)
    assert config.parse_ui_modes(' muse , phased , MUSE ') == ('MUSE', 'PHASED')
    assert config.parse_ui_modes('AUTO,CUSTOM,PHASED,HYBRID,MUSE') == config.VALID_UI_MODES


@pytest.mark.parametrize('bad', ['INVALID', 'MUSE,BOGUS', ',', 'MUSE,', ',MUSE', 'AUTO,,MUSE', 'VIDS'])
def test_parse_ui_modes_rejects_invalid_values_clearly(bad):
    with pytest.raises(ValueError, match='Invalid FLOWKIT_MODES'):
        config.parse_ui_modes(bad)


def test_process_startup_reads_flowkit_modes_and_fails_fast_on_invalid():
    default = _import_modes({})
    assert default.returncode == 0, default.stderr
    assert json.loads(default.stdout) == {
        'modes': ['AUTO', 'CUSTOM', 'PHASED', 'HYBRID', 'MUSE'],
        'muse_only': False,
    }

    blank = _import_modes({'FLOWKIT_MODES': '  '})
    assert blank.returncode == 0, blank.stderr
    assert json.loads(blank.stdout)['muse_only'] is False
    assert json.loads(blank.stdout)['modes'] == list(config.VALID_UI_MODES)

    muse = _import_modes({'FLOWKIT_MODES': 'MUSE'})
    assert muse.returncode == 0, muse.stderr
    assert json.loads(muse.stdout) == {'modes': ['MUSE'], 'muse_only': True}

    bad = _import_modes({'FLOWKIT_MODES': 'MUSE,UNKNOWN_MODE'})
    assert bad.returncode != 0
    assert 'Invalid FLOWKIT_MODES' in bad.stderr
    assert 'UNKNOWN_MODE' in bad.stderr


async def test_ui_config_endpoint_and_non_muse_apis_remain_intact(client, database, monkeypatch):
    # Default: all modes, muse_only false.
    monkeypatch.setattr(config, 'FLOWKIT_MODES', config.VALID_UI_MODES)
    res = await client.get('/api/production/ui-config')
    assert res.status_code == 200
    assert res.json() == {'modes': list(config.VALID_UI_MODES), 'muse_only': False}

    # MUSE-only: endpoint reports single MUSE mode, but other mode APIs stay untouched.
    monkeypatch.setattr(config, 'FLOWKIT_MODES', ('MUSE',))
    res = await client.get('/api/production/ui-config')
    assert res.status_code == 200
    assert res.json() == {'modes': ['MUSE'], 'muse_only': True}

    auto = await create_plan(client, name='Auto batch', review_mode='AUTO')
    phased = await create_plan(client, name='Phased batch', review_mode='PHASED')
    muse = await create_plan(client, name='Muse batch', review_mode='HYBRID', video_engine='MUSE',
                             muse_aspect_ratio='9:16', muse_duration_sec=8)
    assert auto['id'] and phased['id'] and muse['id']

    # Unfiltered batch-center still returns all batches; kind=MUSE filters strictly to Flow x Muse.
    all_rows = (await client.get('/api/production/batch-center')).json()
    assert all_rows['total'] == 3
    by_id = {item['id']: item for item in all_rows['items']}
    assert by_id[muse['id']]['kind'] == 'HYBRID'
    assert by_id[muse['id']]['video_engine'] == 'MUSE'
    assert by_id[muse['id']]['can_clone'] is True
    assert by_id[phased['id']]['video_engine'] == 'FLOW'

    muse_only_rows = (await client.get('/api/production/batch-center?kind=MUSE')).json()
    assert muse_only_rows['total'] == 1
    assert [item['id'] for item in muse_only_rows['items']] == [muse['id']]
    assert muse_only_rows['items'][0]['video_engine'] == 'MUSE'

    # Detail route stays compatible with existing HYBRID kind key.
    detail = await client.get(f"/api/production/batch-center/HYBRID/{muse['id']}")
    assert detail.status_code == 200
    assert detail.json()['summary']['video_engine'] == 'MUSE'
