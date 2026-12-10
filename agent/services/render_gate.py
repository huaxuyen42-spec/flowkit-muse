"""Operator brake on NEW video renders.

One switch, opt-in, no behaviour change when it is off. It exists because the
only 100%-safe way to reconcile the operations a batch already submitted is to
first make it impossible for the same batch to submit another one — including
the paths that no longer depend on ``flow_target`` or on
``independent_generation`` (Lô 2 flagged *both* attempts of every clip as
independent, so a state-based check alone is not the last line of defence).

Scope is deliberately narrow:

* blocked: a video render submission — the ``eb1hJf`` RPC and the request types
  that lead to it (``GENERATE_VIDEO``, ``REGENERATE_VIDEO``);
* allowed: everything read-only — operation polling (``jwpduf``), media lookup
  (``as29s``), project media (``Zzl0ze``), image generation, upload, finalize,
  TTS, concat.

It is checked at the moment of dispatch, not at job creation, so an existing
operation is still verified while the brake is on.

Opt-in, three ways, none of which touch stored data:

* ``FLOWKIT_BLOCK_VIDEO_SUBMIT=1`` in the service environment (read on every
  call, so it also works when set before a restart);
* ``render_gate.set_enabled(True)`` for an in-process toggle;
* ``render_gate.reset()`` to fall back to the environment again.
"""
import os

import logging

#: Environment variable read by :func:`enabled`.
BLOCK_ENV = "FLOWKIT_BLOCK_VIDEO_SUBMIT"

#: Request types whose execution submits a new Flow video render.
RENDER_TYPES = ("GENERATE_VIDEO", "REGENERATE_VIDEO", "GENERATE_VIDEO_REFS")

#: Operator-visible message; also the marker the UI/poller can look for.
MESSAGE = ("Đang tạm chặn render video mới (FLOWKIT_BLOCK_VIDEO_SUBMIT=1). "
           "Chỉ đọc/kiểm tra operation cũ được phép chạy.")

#: How long a parked request waits before the worker looks at it again.
RETRY_SECONDS = 60

_runtime: bool | None = None


class VideoSubmitBlocked(RuntimeError):
    """Raised before the submit RPC leaves the process."""

    code = "VIDEO_SUBMIT_BLOCKED"


def enabled() -> bool:
    """True when new video renders must not be submitted."""
    if _runtime is not None:
        return _runtime
    if os.getenv('FLOWKIT_DEV_OMNI12_E2E') == '1' or os.getenv('FLOWKIT_DEV_OMNI12_BATCH4') == '1':
        from agent.services import live_dispatch_safety
        if live_dispatch_safety.operator_render_active():
            return False
    return os.getenv(BLOCK_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def set_enabled(value: bool | None):
    """In-process override; ``None`` falls back to the environment."""
    global _runtime
    _runtime = None if value is None else bool(value)


def reset():
    global _runtime
    _runtime = None


def submit_is_new(req) -> bool:
    """True for a request that would submit a render it has not sent yet.

    An ``request_id`` is a Flow operation this request already owns; a
    ``verification_started_at`` marks a request that is poll-only. Both are
    existing work, so the brake never touches them — that is what keeps
    recovery reachable while generation is stopped.
    """
    if (req or {}).get("type") not in RENDER_TYPES:
        return False
    return not (req.get("request_id") or req.get("verification_started_at"))


def guard():
    """Raise :class:`VideoSubmitBlocked` when the brake is on."""
    if enabled():
        raise VideoSubmitBlocked(MESSAGE)


# One line at import time, so the service log states the switch state of *this*
# process. It is the only way to prove at runtime that the brake is active:
# with the extension disconnected the worker never reaches a dispatch, so no
# per-request marker is produced.
logger = logging.getLogger(__name__)
logger.info("Render brake %s (%s)", "ON" if enabled() else "off", BLOCK_ENV)
