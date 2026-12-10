"""GOOGLE_API_KEY is opt-in via env for legacy REST only; USE_BATCH_RPC=1 stays unaffected."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent import config
from agent.services.flow_client import FlowClient

REPO = Path(__file__).resolve().parents[2]


def test_google_api_key_defaults_empty_and_accepts_env():
    keep = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "PATH", "TEMP", "TMP")}
    code = "import json; from agent import config; print(json.dumps([config.GOOGLE_API_KEY, config.USE_BATCH_RPC]))"
    out_default = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=keep,
                                 capture_output=True, text=True, check=True).stdout
    assert json.loads(out_default) == ["", True]

    out_env = subprocess.run([sys.executable, "-c", code], cwd=REPO, env={**keep, "GOOGLE_API_KEY": "env-test-key"},
                             capture_output=True, text=True, check=True).stdout
    assert json.loads(out_env) == ["env-test-key", True]


def test_extension_background_has_no_embedded_api_key():
    bg = (REPO / "extension" / "background.js").read_text(encoding="utf-8")
    assert "const API_KEY" not in bg
    assert "AIza" not in bg


async def test_legacy_rest_fails_clearly_without_key_and_works_when_env_set(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "")
    client = FlowClient()

    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY is required"):
        client._build_url("get_credits")

    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY is required"):
        await client._legacy_get_media("11111111-1111-4111-8111-111111111111")

    # Supplying key via env keeps legacy REST URL builders working.
    monkeypatch.setenv("GOOGLE_API_KEY", "legacy-env-key")
    url = client._build_url("get_credits")
    assert "key=legacy-env-key" in url

    sent = []

    async def fake_send(action, payload, timeout=15):
        sent.append((action, payload))
        return {"ok": True}

    monkeypatch.setattr(client, "_send", fake_send)
    await client._legacy_get_media("11111111-1111-4111-8111-111111111111")
    assert len(sent) == 1 and "key=legacy-env-key" in sent[0][1]["url"]
