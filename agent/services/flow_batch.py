"""Flow's batchexecute API — the transport Flow moved to in September 2026.

The old world was a REST call to ``aisandbox-pa.googleapis.com`` carrying a
``Bearer ya29.…`` the extension sniffed off the page. That token no longer
exists: the rewritten frontend on ``flow.google.com`` signs every call with the
session cookie plus a per-page ``at`` token, against a single batchexecute
endpoint. Nothing can be replayed from outside the browser — a generate call
also carries a **single-use** reCAPTCHA token, and a replayed one comes back
``PUBLIC_ERROR_UNUSUAL_ACTIVITY``.

So this module never touches the network. It builds request envelopes and reads
responses; issuing the request is the job of the Chrome extension, which runs
the payload inside the Flow tab (see ``FlowClient.batch_rpc``).

The wire format is Google's usual batchexecute:

    f.req = [[[rpcid, "<inner payload as a JSON string>", null, "generic"]]]

and the response is a ``)]}'`` sentinel followed by length-prefixed chunks of
``["wrb.fr", rpcid, "<payload as a JSON string>", …]`` envelopes.

Ported from postforge/bridges/flowgen/flow_batch.py — see its MIGRATION.md for
the traps behind each of the comments below.
"""
from __future__ import annotations

import json
import random
import re
import uuid
from dataclasses import dataclass
from typing import Any, Optional

BATCH_PATH = "/_/AiSandboxAngularFrontend/data/batchexecute"
MEDIA_HOST = "flow-content.google"

RPC_GEN_IMAGE = "ogiZ0b"
RPC_GEN_IMAGE_ASYNC = "Z9cAtf"
RPC_POLL_IMAGE = "iFxMud"
RPC_GEN_VIDEO = "eb1hJf"
RPC_GEN_VIDEO_INGREDIENTS = "MZZa6b"
OMNI_INGREDIENTS_MODEL = "macaron_cookie_r2v_10s"
#: Captured 2026-12-07 from Flow web (Ingredients, 9:16, 8s, x1, two images):
#: the UI label "Omni 1.2 Flash 8s" submitted this key on that account.
VEO_LITE_LOW_INGREDIENTS_MODEL = "veo_3_1_r2v_lite_low_priority"
#: Every key that routes through the captured MZZa6b Ingredients layout.
INGREDIENTS_MODELS = frozenset({OMNI_INGREDIENTS_MODEL, VEO_LITE_LOW_INGREDIENTS_MODEL})
#: Trailing control slot ``inner[2][1]`` per lane. The 10s lane keeps the value
#: FlowKit has run in production; the 8s lane copies its web capture exactly.
_INGREDIENTS_CONTROL = {OMNI_INGREDIENTS_MODEL: 1, VEO_LITE_LOW_INGREDIENTS_MODEL: 2}


def ingredients_control(model: str) -> int:
    """Expected ``inner[2][1]`` for an Ingredients lane (KeyError for unknown keys)."""
    return _INGREDIENTS_CONTROL[model]
RPC_GEN_VIDEO_TEXT = "YhhmEf"
RPC_OPERATION = "jwpduf"
RPC_PROJECT_MEDIA = "Zzl0ze"
RPC_MEDIA = "as29s"
RPC_UPLOAD_IMAGE = "maseQ"

CAPTCHA_IMAGE = "IMAGE_GENERATION"
CAPTCHA_VIDEO = "VIDEO_GENERATION"

#: The extension substitutes a freshly minted reCAPTCHA token for this marker.
#: It has to be a placeholder rather than a real token because the mint has to
#: happen in the page, moments before the request leaves.
CAPTCHA_SLOT = "__CAPTCHA__"

#: Wire names this path accepts (verified via live capture on flow.google.com).
#: Unknown models are rejected rather than silently falling back to another model.
IMAGE_MODELS = {
    "GEM_PIX_2", "NARWHAL", "HARBOR_SEAL",
    "BELUGA", "BELUGA_THINKING_LOW", "BELUGA_THINKING_MED", "BELUGA_THINKING_HIGH",
}
IMAGE_MODEL = "GEM_PIX_2"

#: The nicknames models.json speaks, resolved to wire names.
#: NARWHAL was retired by Google ([5] NOT_FOUND); NANO_BANANA_2 aliases to BELUGA.
IMAGE_MODEL_BY_NICKNAME = {
    "NANO_BANANA_PRO": "GEM_PIX_2",
    "NANO_BANANA_2": "BELUGA",
    "NANO_BANANA_2_1": "BELUGA",
    "NANO_BANANA_3": "BELUGA_THINKING_MED",
    "NANO_BANANA_2_LITE": "HARBOR_SEAL",
    "NANO_BANANA_LITE": "HARBOR_SEAL",
}
IMAGE_NICKNAME_BY_WIRE = {
    "BELUGA_THINKING_MED": "NANO_BANANA_3",
    "BELUGA": "NANO_BANANA_2_1",
    "HARBOR_SEAL": "NANO_BANANA_2_LITE",
    "GEM_PIX_2": "NANO_BANANA_PRO",
}
FLOW_IMAGE_MODEL_KEYS = ("NANO_BANANA_3", "NANO_BANANA_2_1", "NANO_BANANA_2_LITE", "NANO_BANANA_PRO")
DEFAULT_FLOW_IMAGE_MODEL = "NANO_BANANA_3"
DEFAULT_FLOW_IMAGE_THINKING = "MEDIUM"
DEFAULT_FLOW_IMAGE_RESOLUTION = "1K"

#: Thinking levels (`Z9cAtf` item[14]) verified across live captures.
IMAGE_THINKING_CODES = {"LOW": 2, "MEDIUM": 3, "HIGH": 4}
#: Direct generation resolution (`Z9cAtf` item[17]) verified across live captures.
IMAGE_RESOLUTION_CODES = {"1K": 1, "2K": 2}
#: Per-wire-model capabilities verified across 9 live captures.
IMAGE_MODEL_CAPABILITIES = {
    "BELUGA_THINKING_MED": {"thinking": True, "resolution_2k": True},
    "BELUGA":              {"thinking": True, "resolution_2k": False},
    "HARBOR_SEAL":         {"thinking": False, "resolution_2k": False},
    "GEM_PIX_2":           {"thinking": False, "resolution_2k": False},
}

#: Image aspect ratios, measured by generating one of each and reading the
#: JPEG header. This slot was mistaken for a variant count at first — 1 means
#: square, which is why a `count=1` request looked like it was working.
ASPECT_SQUARE = 1           # 1024x1024
ASPECT_PORTRAIT = 2         # 768x1376  (9:16)
ASPECT_LANDSCAPE = 3        # 1376x768  (16:9)
ASPECT_PORTRAIT_4_3 = 4     # 896x1200  (3:4)
ASPECT_LANDSCAPE_4_3 = 5    # 1200x896  (4:3)

#: The names the REST payload used, so callers can keep speaking them.
ASPECT_BY_NAME = {
    "IMAGE_ASPECT_RATIO_SQUARE": ASPECT_SQUARE,
    "IMAGE_ASPECT_RATIO_PORTRAIT": ASPECT_PORTRAIT,
    "IMAGE_ASPECT_RATIO_LANDSCAPE": ASPECT_LANDSCAPE,
    "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_THREE": ASPECT_PORTRAIT_4_3,
    "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE": ASPECT_LANDSCAPE_4_3,
}

#: Video models this path accepts. The REST-era map was keyed by
#: [tier][quality][aspect] and carried `…_portrait` / `…_fl` / `…_relaxed`
#: variants; those are gone — aspect is its own slot now, and the suffixed
#: names are rejected.
VIDEO_MODEL = "veo_3_1_i2v_lite"
VIDEO_MODELS = {
    "veo_3_1_i2v_lite_low_priority",
    "veo_3_1_i2v_lite",
    "veo_3_1_i2v_s_fast_ultra",
}

#: Video aspect, and note it does NOT share the image encoding: here 1 is
#: portrait, where for an image 1 is square. Measured by rendering one of each
#: from the same portrait still — 720x1280 against 1280x720.
VIDEO_ASPECT_PORTRAIT = 1
VIDEO_ASPECT_LANDSCAPE = 2

VIDEO_ASPECT_BY_NAME = {
    "VIDEO_ASPECT_RATIO_PORTRAIT": VIDEO_ASPECT_PORTRAIT,
    "VIDEO_ASPECT_RATIO_LANDSCAPE": VIDEO_ASPECT_LANDSCAPE,
}

#: `CAE` is the operation's terminal state. Anything else means still working.
STATUS_DONE = "CAE"

#: Outcome codes seen in the operation's status block. Code 4 carries a
#: message like "Media not found." — but it is NOT a verdict: jobs that report
#: it still finish, and the finished media shows up in the project listing
#: seconds later. Treat it as something to quote on a timeout, never as a
#: reason to stop waiting.
OUTCOME_OK = 3
OUTCOME_COMPLAINT = 4

#: Surface id the web client stamps on every call. Constant in every capture.
SURFACE_ID = 22

#: Crop box on the reference image, verbatim from the UI when nothing was
#: reframed by hand: a hair inside the edges, spanning 128/129 of the frame.
FULL_FRAME_CROP = [None, 0.0038759689922481244, 1, 0.9961240310077519]

#: Audited Omni first-frame crop; keep the existing Veo wire contract separate.
OMNI_FULL_FRAME_CROP = [None, None, 1, 1]

#: A reference image, as the UI sends it: the media id FIRST and a type flag
#: four slots later. Probing never found this — the id sat in the wrong
#: position, the payload was accepted, and the picture quietly ignored it.
REF_TYPE_IMAGE = 1


class RpcError(RuntimeError):
    """A batchexecute envelope came back with an error slot instead of data."""

    def __init__(self, rpcid: str, detail: Any):
        super().__init__(f"{rpcid} failed: {detail!r}")
        self.rpcid = rpcid
        self.detail = detail


class FlowBatchError(RuntimeError):
    """The call succeeded but the payload did not hold what we came for."""


@dataclass(frozen=True)
class RpcResult:
    rpcid: str
    data: Any
    error: Any = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class GeneratedImage:
    media_id: str
    url: str
    actual: Optional[dict[str, Any]] = None
    config_warning: Optional[str] = None


@dataclass(frozen=True)
class Operation:
    operation_id: str
    project_id: Optional[str]
    status: Optional[str]
    error: Optional[str] = None

    @property
    def done(self) -> bool:
        return self.status == STATUS_DONE

    @property
    def complained(self) -> bool:
        """The poll grumbled. Observed to be survivable — check the listing."""
        return self.error is not None


@dataclass(frozen=True)
class MediaUrls:
    media_id: str
    video: Optional[str] = None
    image: Optional[str] = None
    actual: Optional[dict[str, Any]] = None


# ── model / aspect resolvers ─────────────────────────────────────────────────

def resolve_image_model(key: Optional[str]) -> str:
    """Nickname or wire name in, wire name out; never silently falls back on unknown models."""
    if key is None or (isinstance(key, str) and not key.strip()):
        return IMAGE_MODEL
    if isinstance(key, str):
        cleaned = key.strip()
        if cleaned in IMAGE_MODEL_BY_NICKNAME:
            return IMAGE_MODEL_BY_NICKNAME[cleaned]
        if cleaned in IMAGE_MODELS:
            return cleaned
    raise ValueError(f"Unsupported Flow image model: {key!r}")


def resolve_image_thinking(level: Optional[str | int]) -> int:
    if level is None or (isinstance(level, str) and not level.strip()):
        return IMAGE_THINKING_CODES[DEFAULT_FLOW_IMAGE_THINKING]
    if isinstance(level, int) and not isinstance(level, bool) and level in IMAGE_THINKING_CODES.values():
        return level
    key = str(level).strip().upper()
    if key in IMAGE_THINKING_CODES:
        return IMAGE_THINKING_CODES[key]
    raise ValueError(f"Unsupported Flow image thinking level: {level!r}")


def resolve_image_resolution(resolution: Optional[str | int]) -> int:
    if resolution is None or (isinstance(resolution, str) and not resolution.strip()):
        return IMAGE_RESOLUTION_CODES[DEFAULT_FLOW_IMAGE_RESOLUTION]
    if isinstance(resolution, int) and not isinstance(resolution, bool) and resolution in IMAGE_RESOLUTION_CODES.values():
        return resolution
    key = str(resolution).strip().upper()
    if key in IMAGE_RESOLUTION_CODES:
        return IMAGE_RESOLUTION_CODES[key]
    raise ValueError(f"Unsupported Flow image resolution: {resolution!r}")


def normalize_flow_image_config(model: Optional[str], thinking: Optional[str] = None,
                                resolution: Optional[str] = None) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate and canonicalize (image_model, image_thinking, image_resolution) for storage.

    When `model` is None (legacy/omitted), rejects stray thinking/resolution overrides
    and returns (None, None, None) so existing batches keep their historical behavior.
    """
    if model is None or (isinstance(model, str) and not model.strip()):
        if thinking is not None or resolution is not None:
            raise ValueError("image_model is required when specifying image_thinking or image_resolution.")
        return None, None, None
    wire = resolve_image_model(model)
    canonical = IMAGE_NICKNAME_BY_WIRE.get(wire)
    if not canonical or wire not in IMAGE_MODEL_CAPABILITIES:
        raise ValueError(f"Unsupported Flow image model: {model!r}")
    caps = IMAGE_MODEL_CAPABILITIES[wire]

    norm_thinking: Optional[str] = None
    if caps["thinking"]:
        if thinking is None or (isinstance(thinking, str) and not thinking.strip()):
            norm_thinking = DEFAULT_FLOW_IMAGE_THINKING
        else:
            key = str(thinking).strip().upper()
            if key not in IMAGE_THINKING_CODES:
                raise ValueError(f"Unsupported Flow image thinking level: {thinking!r}")
            norm_thinking = key
    elif thinking is not None and str(thinking).strip():
        raise ValueError(f"Model {canonical} does not support thinking level.")

    norm_resolution: Optional[str] = None
    if caps["resolution_2k"]:
        if resolution is None or (isinstance(resolution, str) and not resolution.strip()):
            norm_resolution = DEFAULT_FLOW_IMAGE_RESOLUTION
        else:
            key = str(resolution).strip().upper()
            if key not in IMAGE_RESOLUTION_CODES:
                raise ValueError(f"Unsupported Flow image resolution: {resolution!r}")
            norm_resolution = key
    elif resolution is not None and str(resolution).strip():
        key = str(resolution).strip().upper()
        if key != "1K":
            raise ValueError(f"Model {canonical} does not support {key} direct image resolution.")
        norm_resolution = None

    return canonical, norm_thinking, norm_resolution


def resolve_video_model(key: Optional[str]) -> str:
    """Map a REST-era model key onto one the batch path accepts.

    The old keys encoded tier, quality, aspect and chaining in the name
    (``veo_3_1_i2v_s_fast_ultra_relaxed``, ``…_portrait``, ``…_fl``). Aspect
    and chaining are their own slots now and the suffixed names are rejected,
    so the tier/quality intent is all that survives: anything that asked for
    "ultra" gets the ultra model, anything else lands on the lite default.
    """
    if isinstance(key, str):
        if key in VIDEO_MODELS:
            return key
        if "ultra" in key:
            return "veo_3_1_i2v_s_fast_ultra"
        if "lite_low_priority" in key:
            return "veo_3_1_i2v_lite_low_priority"
        if "lite" in key:
            return "veo_3_1_i2v_lite"
    return VIDEO_MODEL


def resolve_aspect(aspect: Any) -> int:
    """Take either the wire value or the REST-era name."""
    if isinstance(aspect, int):
        return aspect
    try:
        return ASPECT_BY_NAME[aspect]
    except KeyError:
        raise ValueError(
            f"unknown aspect {aspect!r} — use one of {sorted(ASPECT_BY_NAME)} or 1-5"
        ) from None


def resolve_video_aspect(aspect: Any) -> int:
    if isinstance(aspect, int):
        if aspect not in (VIDEO_ASPECT_PORTRAIT, VIDEO_ASPECT_LANDSCAPE):
            # 3 is a perfectly good IMAGE aspect and a meaningless video one
            raise ValueError(f"video aspect must be 1 or 2, got {aspect}")
        return aspect
    try:
        return VIDEO_ASPECT_BY_NAME[aspect]
    except KeyError:
        raise ValueError(
            f"unknown video aspect {aspect!r} — use one of "
            f"{sorted(VIDEO_ASPECT_BY_NAME)} or 1-2"
        ) from None


# ── envelope codec ───────────────────────────────────────────────────────────

def build_envelope(rpcid: str, inner: Any) -> str:
    """Wrap an inner payload as the ``f.req`` string batchexecute expects."""
    return json.dumps(
        [[[rpcid, json.dumps(inner, separators=(",", ":"), ensure_ascii=False), None, "generic"]]],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def parse_envelope(text: str) -> list[RpcResult]:
    """Unwrap the `)]}'` sentinel and the length-prefixed chunks.

    The chunk lengths count characters, but a payload can disagree with them by
    a byte or two once escapes are involved, so the JSON is decoded by scanning
    rather than by trusting the prefix.
    """
    if not text:
        return []
    body = text.split("\n", 1)[1] if text.startswith(")]}'") else text
    decoder = json.JSONDecoder()
    results: list[RpcResult] = []
    index = 0
    while index < len(body):
        start = body.find("[", index)
        if start == -1:
            break
        try:
            chunk, consumed = decoder.raw_decode(body[start:])
        except json.JSONDecodeError:
            # step past this `[` and keep scanning — a chunk boundary landing
            # mid-token should not cost us the envelopes that follow it
            index = start + 1
            continue
        index = start + consumed
        for entry in chunk if isinstance(chunk, list) else []:
            if not isinstance(entry, list) or not entry or entry[0] != "wrb.fr":
                continue
            rpcid = entry[1] if len(entry) > 1 else "?"
            payload = entry[2] if len(entry) > 2 else None
            if payload is None:
                # index 5 is the error slot; it is `[5]`-style codes, not text
                results.append(RpcResult(rpcid, None, entry[5] if len(entry) > 5 else True))
                continue
            results.append(
                RpcResult(rpcid, json.loads(payload) if isinstance(payload, str) else payload)
            )
    return results


def first_payload(text: str, rpcid: str) -> Any:
    """The payload of the first matching envelope, or raise what went wrong."""
    results = parse_envelope(text)
    for result in results:
        if result.rpcid != rpcid:
            continue
        if not result.ok:
            raise RpcError(rpcid, result.error)
        return result.data
    raise FlowBatchError(f"no {rpcid} envelope in response ({len(results)} others)")


# ── request builders ─────────────────────────────────────────────────────────

def _client_uuid() -> str:
    """Client-side request ids. The UI sends them upper-case; match it."""
    return str(uuid.uuid4()).upper()


def _context(project_id: str) -> list:
    """The surface/project/captcha envelope every generate call repeats."""
    return [None, SURFACE_ID, None, None, None, project_id, None, None, None, None,
            [CAPTCHA_SLOT, 1]]


def _reference(media_id: str) -> list:
    return [media_id, None, None, None, REF_TYPE_IMAGE]


def omni_ingredients_request(prompt: str, project_id: str, source_media_id: str,
                             ref_media_id: Optional[str] = None,
                             model: str = OMNI_INGREDIENTS_MODEL) -> str:
    """Captured Ingredients 720p portrait layout; ingredient order is the order given.

    ``source_media_id`` is the approved image (slot 1), ``ref_media_id`` the
    original product photo (slot 2). ``model`` selects the lane: the 10s Omni
    key (default) or the captured 8s Veo 3.1 Lite Low key.
    """
    if model not in INGREDIENTS_MODELS:
        raise ValueError(f"Unsupported Ingredients model {model!r}")
    uuid.UUID(project_id)
    uuid.UUID(source_media_id)
    if ref_media_id is not None:
        uuid.UUID(ref_media_id)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Ingredients prompt is required")
    ingredients = [[None, source_media_id]]
    if ref_media_id:
        ingredients.append([None, ref_media_id])
    item = [[None, None, [[[prompt]]]], ingredients,
            model, VIDEO_ASPECT_PORTRAIT, None,
            [None, None, None, None, _client_uuid(), _client_uuid()]]
    return build_envelope(RPC_GEN_VIDEO_INGREDIENTS,
                          [[item], _context(project_id), [_client_uuid(), _INGREDIENTS_CONTROL[model]]])


IMAGE_POLL_DONE = 3
IMAGE_POLL_FAILED = 4


def image_async_request(prompt: str, project_id: str, count: int = 1,
                        aspect: Any = ASPECT_SQUARE, seed: Optional[int] = None,
                        prompts: Optional[list[str]] = None,
                        model: str = IMAGE_MODEL,
                        ref_media_ids: Optional[list[str]] = None,
                        thinking_level: Optional[str | int] = None,
                        resolution: Optional[str | int] = None) -> str:
    """Async image generation submit (`Z9cAtf`), polled with `iFxMud`.

    Exact array length & slots match the 9 live Flow captures:
    - BELUGA_THINKING_MED (Banana 3): len 18 — item[14]=thinking(2|3|4), item[17]=res(1|2).
    - BELUGA (Banana 2.1):            len 15 — item[14]=thinking(2|3|4), no item[17].
    - HARBOR_SEAL / GEM_PIX_2:        len 14 — no item[14..17].
    """
    wire_model = resolve_image_model(model)
    caps = IMAGE_MODEL_CAPABILITIES.get(wire_model, {"thinking": False, "resolution_2k": False})
    think_code = resolve_image_thinking(thinking_level) if caps["thinking"] else None
    res_code = resolve_image_resolution(resolution) if caps["resolution_2k"] else None
    if not caps["thinking"] and thinking_level is not None and str(thinking_level).strip():
        raise ValueError(f"Model {wire_model} does not support thinking_level")
    if not caps["resolution_2k"] and resolution is not None and str(resolution).strip() and str(resolution).strip().upper() != "1K":
        raise ValueError(f"Model {wire_model} does not support direct resolution {resolution!r}")
    ratio = resolve_aspect(aspect)
    base = seed if seed is not None else random.randint(1, 10**9)
    items = []
    for index in range(max(1, count)):
        text = prompts[index] if prompts and index < len(prompts) else prompt
        refs = [_reference(mid) for mid in (ref_media_ids or [])] or None
        item: list[Any] = [None, None, refs, base + index * 9973, ratio, wire_model, None,
                           _context(project_id), [[[text]]], None, None, None,
                           _client_uuid(), _client_uuid()]
        if caps["resolution_2k"]:
            item.extend([think_code, None, None, res_code])
        elif caps["thinking"]:
            item.append(think_code)
        items.append(item)
    return build_envelope(RPC_GEN_IMAGE_ASYNC,
                          [items, None, _context(project_id), [_client_uuid()]])


def poll_image_request(media_ids: list[str]) -> str:
    """Poll one or more async image media IDs (`iFxMud`)."""
    return build_envelope(RPC_POLL_IMAGE, [list(media_ids), None, None, [1]])


def read_image_async_submit(payload: Any) -> list[str]:
    """Extract submitted media UUIDs from a `Z9cAtf` response payload."""
    records = payload[0] if isinstance(payload, list) and payload else None
    if not isinstance(records, list):
        return []
    media_ids: list[str] = []
    seen: set[str] = set()
    for record in records:
        mid = record[0] if isinstance(record, list) and record else None
        if isinstance(mid, str) and _UUID_RE.fullmatch(mid) and mid not in seen:
            seen.add(mid)
            media_ids.append(mid)
    return media_ids


_THINKING_BY_CODE = {code: name for name, code in IMAGE_THINKING_CODES.items()}
_RESOLUTION_BY_CODE = {code: name for name, code in IMAGE_RESOLUTION_CODES.items()}
_THINKING_LABELS_VI = {"LOW": "Thấp", "MEDIUM": "Trung bình", "HIGH": "Cao"}


def read_image_actual_config(record: Any) -> dict[str, Any]:
    """Read server-recorded (image_thinking, image_resolution, width, height) from iFxMud/as29s."""
    out: dict[str, Any] = {}
    if not isinstance(record, list):
        return out
    detail = record[5] if len(record) > 5 and isinstance(record[5], list) else None
    gen = detail[6] if detail and len(detail) > 6 and isinstance(detail[6], list) else None
    params = gen[3] if gen and len(gen) > 3 and isinstance(gen[3], list) else None
    if params:
        if len(params) > 3 and isinstance(params[3], int) and params[3] in _THINKING_BY_CODE:
            out["image_thinking"] = _THINKING_BY_CODE[params[3]]
        if len(params) > 6 and isinstance(params[6], int) and params[6] in _RESOLUTION_BY_CODE:
            out["image_resolution"] = _RESOLUTION_BY_CODE[params[6]]
    info = record[6] if len(record) > 6 and isinstance(record[6], list) else None
    dims = info[2] if info and len(info) > 2 and isinstance(info[2], list) and len(info[2]) >= 2 else None
    if dims and isinstance(dims[0], int) and isinstance(dims[1], int):
        out["width"], out["height"] = dims[0], dims[1]
    return out


def detect_image_downgrade(
    requested_model: Optional[str],
    requested_thinking: Optional[str],
    requested_resolution: Optional[str],
    actual: Optional[dict[str, Any]],
) -> Optional[str]:
    """Return a non-blocking warning when Flow downgraded thinking or resolution below requested."""
    if not actual or not isinstance(actual, dict):
        return None
    diffs: list[str] = []
    req_th = str(requested_thinking).strip().upper() if requested_thinking else None
    act_th = actual.get("image_thinking")
    if req_th in IMAGE_THINKING_CODES and act_th in IMAGE_THINKING_CODES:
        if IMAGE_THINKING_CODES[act_th] < IMAGE_THINKING_CODES[req_th]:
            diffs.append(f"tư duy {_THINKING_LABELS_VI[req_th]} → {_THINKING_LABELS_VI[act_th]}")
    req_res = str(requested_resolution).strip().upper() if requested_resolution else None
    act_res = actual.get("image_resolution")
    if req_res in IMAGE_RESOLUTION_CODES:
        res_downgraded = (
            act_res in IMAGE_RESOLUTION_CODES
            and IMAGE_RESOLUTION_CODES[act_res] < IMAGE_RESOLUTION_CODES[req_res]
        )
        w, h = actual.get("width"), actual.get("height")
        if res_downgraded:
            diffs.append(f"độ phân giải {req_res} → {act_res}")
        elif req_res == "2K" and isinstance(w, int) and isinstance(h, int) and max(w, h) < 2000:
            diffs.append(f"độ phân giải 2K → {w}×{h}")
    if not diffs:
        return None
    return f"Google Flow đã hạ cấu hình so với yêu cầu ({', '.join(diffs)}) — giữ nguyên ảnh."


def read_image_poll(payload: Any) -> list[dict]:
    """Read per-media status from an `iFxMud` poll response."""
    records = payload[0] if isinstance(payload, list) and payload else None
    if not isinstance(records, list):
        return []
    out: list[dict] = []
    for record in records:
        if not isinstance(record, list) or not record or not isinstance(record[0], str):
            continue
        detail = record[5] if len(record) > 5 and isinstance(record[5], list) else None
        block = detail[8] if detail and len(detail) > 8 and isinstance(detail[8], list) else None
        code = block[0] if block and isinstance(block[0], int) else None
        imgs = read_images([record])
        url = imgs[0].url if imgs else None
        error = read_operation_error(record) if code == IMAGE_POLL_FAILED else None
        entry = {
            "media_id": record[0],
            "status_code": code,
            "done": code == IMAGE_POLL_DONE or bool(url),
            "failed": code == IMAGE_POLL_FAILED,
            "error": error,
            "url": url,
        }
        actual = read_image_actual_config(record)
        if actual:
            entry["actual"] = actual
        out.append(entry)
    return out


def image_request(prompt: str, project_id: str, count: int = 1,
                  aspect: Any = ASPECT_SQUARE, seed: Optional[int] = None,
                  prompts: Optional[list[str]] = None,
                  model: str = IMAGE_MODEL,
                  ref_media_ids: Optional[list[str]] = None) -> str:
    """One request item per variant, exactly as the REST payload did it.

    There is no "how many" field: Flow returns one image per item in the list,
    so `count` replicates the item under fresh seeds. `ref_media_ids` conditions
    the result on images already in the project — this is what keeps a character
    the same person from beat to beat.
    """
    ratio = resolve_aspect(aspect)
    base = seed if seed is not None else random.randint(1, 10**9)
    items = []
    for index in range(max(1, count)):
        text = prompts[index] if prompts and index < len(prompts) else prompt
        refs = [_reference(mid) for mid in (ref_media_ids or [])] or None
        items.append([None, None, refs, base + index * 9973, ratio, model, None,
                      _context(project_id), [[[text]]], None, None, None,
                      None, _client_uuid()])
    return build_envelope(RPC_GEN_IMAGE, [None, items, 1, _context(project_id),
                                          [_client_uuid()]])


def video_request(prompt: str, project_id: str, source_media_id: str,
                  crop: Optional[list] = None,
                  aspect: Any = VIDEO_ASPECT_LANDSCAPE,
                  model: str = VIDEO_MODEL) -> str:
    inner = [
        [[[None, None, [[[prompt]]]], model, resolve_video_aspect(aspect), None,
          [None, source_media_id, None, None, None,
           FULL_FRAME_CROP if crop is None else crop],
          [None, None, None, None, _client_uuid(), _client_uuid()]]],
        _context(project_id),
        [_client_uuid(), 2],
    ]
    return build_envelope(RPC_GEN_VIDEO, inner)


def omni_first_frame_request(prompt: str, project_id: str, source_media_id: str,
                             *, duration_s: int = 8, resolution: str = "720p",
                             aspect: Any = VIDEO_ASPECT_LANDSCAPE,
                             crop: Optional[list] = None) -> str:
    """Build current Omni first-frame I2V (RPC ``eb1hJf``).

    Live-captured from Flow on 2026-09-14. 720p uses ``abra_i2v_<N>s``;
    360p appends ``_360p`` and carries the UI's low-resolution option slot.
    """
    if duration_s not in (4, 6, 8, 10):
        raise ValueError("Omni duration must be 4, 6, 8 or 10 seconds")
    res = str(resolution).strip().lower()
    if res not in {"360p", "720p"}:
        raise ValueError("Omni resolution must be 360p or 720p")
    model = f"abra_i2v_{duration_s}s" + ("_360p" if res == "360p" else "")
    request = [
        [None, None, [[[prompt]]]],
        model,
        resolve_video_aspect(aspect),
        None,
        [None, source_media_id, None, None, None,
         OMNI_FULL_FRAME_CROP if crop is None else crop],
        [None, None, None, None, _client_uuid(), _client_uuid()],
    ]
    if res == "360p":
        request.extend([None, None, None, [4]])
    return build_envelope(RPC_GEN_VIDEO, [
        [request],
        _context(project_id),
        [_client_uuid(), 2],
    ])


def text_video_request(prompt: str, project_id: str,
                       aspect: Any = VIDEO_ASPECT_LANDSCAPE,
                       model: str = "abra_t2v_4s") -> str:
    """Build the migrated text-to-video submit (YhhmEf)."""
    request = [
        [None, None, [[[prompt]]]],
        model,
        resolve_video_aspect(aspect),
        None,
        [None, None, None, None, _client_uuid(), _client_uuid()],
    ]
    return build_envelope(RPC_GEN_VIDEO_TEXT, [
        [request],
        _context(project_id),
        [_client_uuid(), 1],
    ])


def upload_request(image_b64: str, project_id: str, mime_type: str = "image/jpeg",
                   file_name: str = "upload.jpg") -> str:
    """Put a local image into the project so it can be used as a reference.

    The bytes ride inside the RPC as plain base64 — no data: prefix, no separate
    upload endpoint — and the call carries a captcha like a generate does.
    """
    return build_envelope(RPC_UPLOAD_IMAGE, [
        _context(project_id), image_b64, mime_type, 1, None, None, None, None,
        file_name, None, _client_uuid(), _client_uuid(),
    ])


def operation_request(operation_id: str) -> str:
    return build_envelope(RPC_OPERATION, [None, None, [[operation_id]]])


def project_media_request(project_id: str) -> str:
    return build_envelope(RPC_PROJECT_MEDIA, [f"projects/{project_id}", None, None, None, [1]])


def media_request(media_id: str) -> str:
    return build_envelope(RPC_MEDIA, [media_id])


# ── response readers ─────────────────────────────────────────────────────────

def _walk_strings(node: Any):
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from _walk_strings(item)


def _walk_lists(node: Any):
    if isinstance(node, list):
        yield node
        for item in node:
            yield from _walk_lists(item)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ASB_IMAGE_URL_RE = re.compile(
    r"^https://(?:lh3\.googleusercontent\.com|flow\.google\.com)/asb/"
)


def read_images(payload: Any) -> list[GeneratedImage]:
    """Read generated image records from a batchexecute image payload.

    Prefer signed ``flow-content.google/image/<media_id>`` URLs when present.
    Since December 2026 Flow can instead return media records whose inline URL
    points to ``lh3.googleusercontent.com/asb/...`` (which requires resolving a
    downloadable CDN URL via ``as29s`` using the record's leading ``media_id``).
    """
    images: list[GeneratedImage] = []
    seen: set[str] = set()
    for text in _walk_strings(payload):
        if MEDIA_HOST + "/image/" not in text:
            continue
        media_id = text.split("/image/", 1)[1].split("?", 1)[0]
        if media_id in seen:
            continue
        seen.add(media_id)
        images.append(GeneratedImage(media_id=media_id, url=text))
    if images:
        return images
    for node in _walk_lists(payload):
        if len(node) < 6:
            continue
        media_id = node[0]
        project_id = node[1]
        if not (isinstance(media_id, str) and _UUID_RE.fullmatch(media_id)):
            continue
        if project_id is not None and not (isinstance(project_id, str) and _UUID_RE.fullmatch(project_id)):
            continue
        if media_id in seen:
            continue
        url = next((s for s in _walk_strings(node[5:]) if _ASB_IMAGE_URL_RE.match(s)), None)
        if not url:
            continue
        seen.add(media_id)
        images.append(GeneratedImage(media_id=media_id, url=url))
    return images


def read_uploaded_media_id(payload: Any) -> str:
    """`[[mediaId, projectId, operationId, "CAE", …]]` — the id is the handle a
    later generate passes as a reference."""
    record = payload[0] if isinstance(payload, list) and payload else None
    media_id = record[0] if isinstance(record, list) and record else None
    if not isinstance(media_id, str) or not media_id:
        raise FlowBatchError("upload response carried no media id")
    return media_id


def read_text_video_submit(payload: Any) -> dict:
    """Read YhhmEf's submitted media/workflow record."""
    records = payload[3] if isinstance(payload, list) and len(payload) > 3 else None
    record = records[0] if isinstance(records, list) and records else None
    if not isinstance(record, list) or not record:
        raise FlowBatchError("text-video submit carried no generation record")
    media_id = record[0] if len(record) > 0 else None
    project_id = record[1] if len(record) > 1 else None
    workflow_id = record[2] if len(record) > 2 else None
    status = record[3] if len(record) > 3 else None
    if not isinstance(media_id, str) or not media_id:
        raise FlowBatchError("text-video submit carried no media id")
    return {
        "media_id": media_id,
        "project_id": project_id if isinstance(project_id, str) else None,
        "workflow_id": workflow_id if isinstance(workflow_id, str) else media_id,
        "status": status if isinstance(status, str) else None,
    }


def read_operation(payload: Any) -> Operation:
    """`[null, 50, [[opId, projectId, sceneId, status, …]]]`.

    Note the third uuid is the **scene**, not the media. Reading it as a media
    id is what made every `as29s` lookup answer NOT_FOUND.
    """
    records = payload[2] if isinstance(payload, list) and len(payload) > 2 else None
    record = records[0] if isinstance(records, list) and records else None
    if not isinstance(record, list) or not record:
        raise FlowBatchError("operation payload carried no record")
    return Operation(
        operation_id=record[0],
        project_id=record[1] if len(record) > 1 else None,
        status=record[3] if len(record) > 3 else None,
        error=read_operation_error(record),
    )


def read_operation_error(record: list) -> Optional[str]:
    """The complaint attached to this operation, if it carries one.

    It hides in the detail block's status slot as
    ``[4, [null, "Media not found."], ["Media not found."]]``. Measured
    behaviour: an operation can report exactly that and still deliver a
    finished 8-second clip, so this is a diagnostic string and nothing more.
    """
    detail = record[5] if len(record) > 5 else None
    if not isinstance(detail, list) or len(detail) <= 8:
        return None
    block = detail[8]
    if not isinstance(block, list) or not block or block[0] != OUTCOME_COMPLAINT:
        return None
    for text in _walk_strings(block):
        return text
    return "operation failed without a message"


def find_media_id(payload: Any, operation_id: str) -> Optional[str]:
    """Look an operation up in the project listing and take its media id.

    Entries look like
    ``[opId, null, null, [title, created, null, null, mediaId, clientUuid, done], projectId]``.
    """
    for node in _walk_lists(payload):
        if len(node) < 4 or node[0] != operation_id:
            continue
        detail = node[3]
        if isinstance(detail, list) and len(detail) > 4 and isinstance(detail[4], str):
            return detail[4]
    return None


# Anchor to this entry's detail slot; never scan into a neighbouring operation.
_MEDIA_SLOT = re.compile(
    r'^",null,null,\["(?:[^"\\]|\\.)*",\[\d+,\d+\],null,null,"'
    r'([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"')


def find_media_id_in_text(text: str, operation_id: str) -> Optional[str]:
    """Same lookup as :func:`find_media_id`, but on an unparsed listing.

    The project listing has no page size that shrinks it and grows with every
    generation, so it will outrun whatever response cap is in place — and a
    truncated tail cannot be JSON-decoded even though the entry we want is
    sitting in it intact. Scanning the text finds it anyway.
    """
    start = text.find(operation_id)
    if start == -1:
        return None
    tail = text[start + len(operation_id):start + 800]
    if tail.startswith(r'\"'):
        # Decode one envelope-string layer even when the window ends mid-string.
        tail = re.sub(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})',
                      lambda m: json.loads('"' + m.group() + '"'), tail)
    match = _MEDIA_SLOT.match(tail)
    return match.group(1) if match else None


def read_media_urls(payload: Any, media_id: str) -> MediaUrls:
    video = image = None
    for text in _walk_strings(payload):
        if not text.startswith("https://"):
            continue
        if MEDIA_HOST + "/video/" in text and video is None:
            video = text
        elif MEDIA_HOST + "/image/" in text and image is None:
            image = text
    return MediaUrls(
        media_id=media_id, video=video, image=image,
        actual=read_image_actual_config(payload) or None,
    )
