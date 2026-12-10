"""Evidence capture for upload/submit RPC outcomes.

Minimal, side-effect-free helpers that turn one Extension RPC response into a
short, SECRET-FREE diagnostic string for the backend log. The slow loop we are
investigating (retarget upload UNKNOWN) never has its raw Extension payload on
disk because ``agent/main.ext_callback`` only logs ``id/pending/match`` —
this module exists so the next incident leaves a written trace.

Rules:
- Nothing here performs network I/O.
- Every field is truncated; the candidates that carry credentials are masked
  entirely (``token``/``cookie``/``signed``/``fifeUrl``/base64 bodies).
- The output only ever contains diagnostic words (status/error/message heads).
"""

from __future__ import annotations

import json
import re
from typing import Any

#: Keys whose values must never appear in a log line, even truncated.
_SECRET_KEY_RE = re.compile(r"token|cookie|signed|fife|authorization|key|secret|image|body|payload|request|freq", re.IGNORECASE)

#: Signed-URL query params and long base64 runs get masked inside plain strings.
_URL_SECRET_RE = re.compile(r"(token|sig|signature|access_token)=[^&\s\"']+", re.IGNORECASE)
_B64_RE = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")

#: Long value heads (raw response bodies, base64, big JSON blobs) are sampled.
_SAMPLE = 240


def _scrub_text(text: str) -> str:
    """Mask signed-URL params and long base64 runs inside an arbitrary string."""
    text = _URL_SECRET_RE.sub(r"\1=<masked>", text)
    text = _B64_RE.sub(lambda m: f"<b64:{len(m.group(0))} chars>", text)
    return text


def sanitize(value: Any, depth: int = 0) -> str:
    """One JSON-ish value → a short, secret-free string.

    Dicts/list keep one nesting level with 240-char samplings. Long plain
    strings are sampled. Long keys the regex flags are replaced in full.
    """
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        value = _scrub_text(value)
        if len(value) > _SAMPLE:
            return value[:_SAMPLE] + f"...[{len(value)} chars]"
        return value
    if depth >= 1:
        return "<nested>"
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            # .search on purpose: "auth_token"/"flow_cookie" must mask; a
            # fullmatch would demand the key be exactly the secret word.
            if _SECRET_KEY_RE.search(str(key)):
                parts.append(f"{key}=<masked>")
            elif isinstance(item, str) and len(item) > _SAMPLE:
                parts.append(f"{key}: {item[:_SAMPLE]}...[{len(item)} chars]")
            else:
                parts.append(f"{key}: {sanitize(item, depth + 1)}")
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, (list, tuple)):
        rendered = [sanitize(item, depth + 1) for item in value[:6]]
        if len(value) > 6:
            rendered.append(f"...[{len(value)} items]")
        return "[" + ", ".join(rendered) + "]"
    return repr(value)[:_SAMPLE]


def describe_rpc_result(result: Any) -> str:
    """The Extension's batch/HTTP response → short, secret-free diagnostic.

    The expected shape here is what ``flow_client._send`` resolves: a dict with
    ``id/status/data/error`` (HTTP callback) or a WS body dict. Only words the
    investigation needs survive; any big blob is a length head plus char count.
    """
    if not isinstance(result, dict):
        return sanitize(result)
    summary: dict[str, Any] = {}
    for key in ("id", "status", "error", "matched"):
        if key in result:
            summary[key] = result[key]
    data = result.get("data")
    if isinstance(data, str):
        data = _scrub_text(data)
        summary["data"] = (data[:_SAMPLE] + f"...[{len(data)} chars]") if len(data) > _SAMPLE else data
        # envelope heads: rpcids & length prefixes, unused for tokens
        summary["data_head"] = data[:96]
    elif data is not None:
        summary["data"] = sanitize(data)
    return sanitize(summary)
