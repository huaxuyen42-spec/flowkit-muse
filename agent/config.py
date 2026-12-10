"""Configuration constants."""
import json
import os
from pathlib import Path

# ─── Paths ───────────────────────────────────────────────────
ROOT_DIR = Path(__file__).parent.parent
BASE_DIR = Path(os.environ.get("FLOW_AGENT_DIR", ROOT_DIR))
DB_PATH = BASE_DIR / "flow_agent.db"

# ─── API Server ──────────────────────────────────────────────
API_HOST = os.environ.get("API_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("API_PORT", "8100"))

# ─── WebSocket Server (extension connects here) ─────────────
WS_HOST = os.environ.get("WS_HOST", "127.0.0.1")
WS_PORT = int(os.environ.get("WS_PORT", "9222"))

# ─── UI Display Modes (UI filter only, not authorization) ───
VALID_UI_MODES = ("AUTO", "CUSTOM", "PHASED", "HYBRID", "MUSE")


def parse_ui_modes(raw: str | None = None) -> tuple[str, ...]:
    """Parse FLOWKIT_MODES into a unique tuple of valid UI modes.

    Unset or blank preserves all modes (default behavior). Invalid entries
    raise ValueError with a clear message instead of falling back silently.
    """
    value = os.environ.get("FLOWKIT_MODES") if raw is None else raw
    if value is None or not value.strip():
        return VALID_UI_MODES
    parts = [part.strip().upper() for part in value.split(",")]
    if any(not part for part in parts):
        raise ValueError(
            f"Invalid FLOWKIT_MODES={value!r}: contains an empty mode entry. "
            f"Supported modes: {', '.join(VALID_UI_MODES)}."
        )
    invalid = [part for part in dict.fromkeys(parts) if part not in VALID_UI_MODES]
    if invalid:
        raise ValueError(
            f"Invalid FLOWKIT_MODES={value!r}: unsupported mode(s) {', '.join(invalid)}. "
            f"Supported modes: {', '.join(VALID_UI_MODES)}."
        )
    return tuple(dict.fromkeys(parts))


FLOWKIT_MODES: tuple[str, ...] = parse_ui_modes()


def ui_config() -> dict:
    modes = list(FLOWKIT_MODES)
    return {"modes": modes, "muse_only": modes == ["MUSE"]}

# ─── Google Vids LAB (Hybrid) ───────────────────────────────
# FlowKit talks to the standalone LAB API only: profile list reads (Task 01)
# and, since the Task 02A adapter, clip task create/poll/download for the
# one user-selected profile. No cookies or tokens are stored here; the LAB
# owns every Google account credential.
VIDS_LAB_URL = os.environ.get("VIDS_LAB_URL", "http://127.0.0.1:8088")
VIDS_LAB_TIMEOUT = float(os.environ.get("VIDS_LAB_TIMEOUT", "3"))
# LAB install folder; defaults to a sibling of this repository.
LAB_ROOT = os.environ.get("LAB_ROOT", str(ROOT_DIR.parent / "google-video-gen-lab"))
# Adapter (Task 02A): reference-image cap mirrors the LAB's own upload limit.
VIDS_IMAGE_MAX_BYTES = 32 * 1024 * 1024
# Accepted drift between the requested and probed MP4 duration.
VIDS_DURATION_TOLERANCE_SEC = 1.5

# ─── Muse (Flow x Muse lane) ────────────────────────────────
# FlowKit talks only to a local muse2api gateway (fork czg86389-hub/muse2api,
# branch flowkit-patch). The gateway owns every Muse cookie; FlowKit keeps only
# the gateway API key from the environment and never logs it.
MUSE2API_URL = os.environ.get("MUSE2API_URL", "http://127.0.0.1:18610")
MUSE2API_KEY = os.environ.get("MUSE2API_KEY", "")
# Folder holding the gateway install (app.py + .venv). FlowKit only ever runs a
# fixed uvicorn command inside it, and only when the user presses "Khởi động Muse".
MUSE2API_DIR = os.environ.get("MUSE2API_DIR", str(ROOT_DIR.parent / "muse2api-czg"))
MUSE2API_TIMEOUT = float(os.environ.get("MUSE2API_TIMEOUT", "30"))
# Muse accepts reference attachments up to 40 MiB each.
MUSE_IMAGE_MAX_BYTES = 40 * 1024 * 1024
# Muse decides the real clip length; anything shorter is not a usable clip.
MUSE_MIN_DURATION_SEC = 1.0

# ─── Google Flow API ────────────────────────────────────────
# Legacy REST host. Flow moved to flow.google.com in September 2026 and stopped
# minting the `Bearer ya29.…` this host needs, so these are only reachable with
# USE_BATCH_RPC=0 on a browser profile that still has an old token.
GOOGLE_FLOW_API = "https://aisandbox-pa.googleapis.com"
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY", "")
RECAPTCHA_SITE_KEY = os.environ.get("RECAPTCHA_SITE_KEY", "6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV")

# ─── Flow batchexecute (the current path) ───────────────────
# Every call is signed in the page with the session cookie plus a per-page `at`
# token, so the extension runs it inside a signed-in flow.google.com tab. Set
# USE_BATCH_RPC=0 only to fall back to the dead REST path for a post-mortem.
USE_BATCH_RPC = os.environ.get("USE_BATCH_RPC", "1") == "1"

# The Flow project every RPC is scoped to. Project creation went with the old
# labs.google tRPC endpoint, so a project is made once in the Flow UI and its
# uuid pinned here; POST /api/projects falls back to it when no id is given.
FLOW_PROJECT_ID = os.environ.get("FLOW_PROJECT_ID", "")

# Capabilities whose payloads were never captured off the new UI (4K upscale,
# reference-to-video, start+end-frame chaining) fail loudly by default. With
# this on, the two that have a sane fallback degrade instead: chaining and r2v
# both drop to plain i2v off the start frame. Upscale has no fallback.
FLOW_ALLOW_DEGRADED = os.environ.get("FLOW_ALLOW_DEGRADED", "0") == "1"

# The tier no longer picks a model — aspect is its own slot and the model names
# are fixed — so it is only carried for the DB column and the dashboard.
DEFAULT_PAYGATE_TIER = os.environ.get("DEFAULT_PAYGATE_TIER", "PAYGATE_TIER_TWO")

# ─── Worker ──────────────────────────────────────────────────
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "5"))
VIDEO_POLL_INTERVAL = int(os.environ.get("VIDEO_POLL_INTERVAL", "10"))  # polling interval for video/upscale status
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "5"))
VIDEO_POLL_TIMEOUT = int(os.environ.get("VIDEO_POLL_TIMEOUT", "420"))
API_COOLDOWN = int(os.environ.get("API_COOLDOWN", "10"))  # seconds between API calls (anti-spam)
MAX_CONCURRENT_REQUESTS = int(os.environ.get("MAX_CONCURRENT_REQUESTS", "5"))  # Google Flow max parallel requests
STALE_PROCESSING_TIMEOUT = int(os.environ.get("STALE_PROCESSING_TIMEOUT", "600"))  # 10 min
PRODUCTION_STALL_THRESHOLD = int(os.environ.get("PRODUCTION_STALL_THRESHOLD", "1800"))

# Poll-only verification of an operation that was already submitted (restart recovery,
# reconciliation, worker retry). It re-polls the persisted operation id — it can never
# resubmit it — so one round is bounded well below a render wait: a generation worker
# must not be held for the whole remote render, and the durable workflow re-schedules
# the next round from the persisted id.
PRODUCTION_VERIFY_POLL_TIMEOUT = int(os.environ.get("PRODUCTION_VERIFY_POLL_TIMEOUT", "90"))
# How long a clip may stay in verification before the outcome is declared unknowable.
# Past this the request fails closed with the operator-visible HOLD marker (explicit
# retry) instead of displaying an endless "verifying" state.
PRODUCTION_VERIFY_TIMEOUT = int(os.environ.get("PRODUCTION_VERIFY_TIMEOUT", "900"))

# ─── Model Keys (loaded from models.json for easy updates) ──
_MODELS_FILE = Path(__file__).parent / "models.json"
with open(_MODELS_FILE) as _f:
    _MODELS = json.load(_f)

VIDEO_MODELS = _MODELS["video_models"]
UPSCALE_MODELS = _MODELS["upscale_models"]
IMAGE_MODELS = _MODELS["image_models"]
# Nickname from image_models. The batch path accepts GEM_PIX_2 (Nano Banana Pro)
# and NARWHAL (Banana 2) and rejects everything else.
DEFAULT_IMAGE_MODEL = _MODELS.get("default_image_model", "NANO_BANANA_PRO")

# ─── API Endpoints ───────────────────────────────────────────
ENDPOINTS = {
    "generate_images": "/v1/projects/{project_id}/flowMedia:batchGenerateImages",
    "generate_video": "/v1/video:batchAsyncGenerateVideoStartImage",
    "generate_video_start_end": "/v1/video:batchAsyncGenerateVideoStartAndEndImage",
    "generate_video_references": "/v1/video:batchAsyncGenerateVideoReferenceImages",
    "upscale_video": "/v1/video:batchAsyncGenerateVideoUpsampleVideo",
    "upscale_image": "/v1/flow/upsampleImage",
    "upload_image": "/v1/flow/uploadImage",
    "check_video_status": "/v1/video:batchCheckAsyncVideoGenerationStatus",
    "get_credits": "/v1/credits",
    "get_media": "/v1/media/{media_id}",
}

# ─── Output Directories ─────────────────────────────────────
OUTPUT_DIR = BASE_DIR / "output"
SHARED_OUTPUT_DIR = OUTPUT_DIR / "_shared"
TTS_TEMPLATES_DIR = SHARED_OUTPUT_DIR / "tts_templates"
MUSIC_OUTPUT_DIR = SHARED_OUTPUT_DIR / "music"

# ─── TTS (OmniVoice) ─────────────────────────────────────────
TTS_MODEL = os.environ.get("TTS_MODEL", "k2-fsa/OmniVoice")
TTS_DEVICE = os.environ.get("TTS_DEVICE", "cpu")  # MPS produces gibberish; CPU+fp32 works
TTS_SAMPLE_RATE = int(os.environ.get("TTS_SAMPLE_RATE", "24000"))

# ─── Review / Claude Vision ──────────────────────────────────
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
REVIEW_MODEL = os.environ.get("REVIEW_MODEL", "claude-haiku-4-5-20251001")
REVIEW_FPS_LIGHT = float(os.environ.get("REVIEW_FPS_LIGHT", "4"))
REVIEW_FPS_DEEP = float(os.environ.get("REVIEW_FPS_DEEP", "8"))
REVIEW_MAX_FRAMES = int(os.environ.get("REVIEW_MAX_FRAMES", "64"))
REVIEW_SHEET_COLS = int(os.environ.get("REVIEW_SHEET_COLS", "3"))
REVIEW_SHEET_ROWS = int(os.environ.get("REVIEW_SHEET_ROWS", "3"))

# ─── CLI Providers (video review vision analysis) ────────────
_PROVIDERS_FILE = Path(__file__).parent / "providers.json"
with open(_PROVIDERS_FILE) as _pvf:
    CLI_PROVIDERS = json.load(_pvf)  # mutable dict, hot-reloaded like VIDEO_MODELS
REVIEW_CLI_TIMEOUT_S = float(os.environ.get("REVIEW_CLI_TIMEOUT_S", "120"))

# ─── Suno (Music Generation) — sunoapi.org ──────────────────
def _load_suno_key() -> str:
    """Load Suno API key: env var first, then channel_rules.json fallback."""
    key = os.environ.get("SUNO_API_KEY", "")
    if key:
        return key
    channels_dir = BASE_DIR / "youtube" / "channels"
    if channels_dir.exists():
        for rules_file in channels_dir.glob("*/channel_rules.json"):
            try:
                rules = json.loads(rules_file.read_text())
                key = rules.get("api_keys", {}).get("suno", "")
                if key:
                    return key
            except (json.JSONDecodeError, OSError):
                continue
    return ""

SUNO_API_KEY = _load_suno_key()
SUNO_BASE_URL = os.environ.get("SUNO_BASE_URL", "https://api.sunoapi.org")
SUNO_MODEL = os.environ.get("SUNO_MODEL", "V4")
SUNO_CALLBACK_URL = os.environ.get("SUNO_CALLBACK_URL", f"http://{API_HOST}:{API_PORT}/api/music/callback")
SUNO_POLL_INTERVAL = int(os.environ.get("SUNO_POLL_INTERVAL", "5"))
SUNO_POLL_TIMEOUT = int(os.environ.get("SUNO_POLL_TIMEOUT", "600"))

# ─── Header Randomization Pools ─────────────────────────────
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
]

CHROME_VERSIONS = [
    '"Google Chrome";v="109", "Chromium";v="109"',
    '"Google Chrome";v="110", "Chromium";v="110"',
    '"Google Chrome";v="111", "Chromium";v="111"',
    '"Google Chrome";v="113", "Not-A.Brand";v="24"',
    '"Google Chrome";v="120", "Not-A.Brand";v="24"',
    '"Google Chrome";v="141", "Not?A_Brand";v="8", "Chromium";v="141"',
]

BROWSER_VALIDATIONS = [
    "SgDQo8mvrGRdD61Pwo8wyWVgYgs=",
]

CLIENT_DATA = [
    "CKi1yQEIh7bJAQiktskBCKmdygEIvorLAQiUocsBCIagzQEYv6nKARjRp88BGKqwzwE=",
]
