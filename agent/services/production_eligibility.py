"""Evidence-based dispatch eligibility for PHASED image/clip work.

A missing part may be sent to a Flow target only when its complete attempt
history proves one of two things:

* it was never sent (queued, never claimed/dispatched, no external operation), or
* every send was definitively rejected by Google itself (named application
  rejection such as PUBLIC_ERROR_USER_QUOTA_REACHED) or by a pre-send guard.

Everything else is unresolved. A transport error, timeout, HTTP 5xx, missing
media or an operation id without a terminal outcome does NOT prove the render
never happened, and an older unresolved attempt keeps blocking the slot even
when a newer attempt reports quota. The verdict is therefore fail-closed and is
shared by manual regenerate, continue and Auto Retry.

Evidence is read from the append-only allowlisted JSONL written by
``production_evidence`` for the exact request id; rpc_error_code 8 alone is
never treated as quota.
"""
import json

from agent.services import production_evidence as evidence

UNSENT = "UNSENT"
REJECTED = "REJECTED"
UNRESOLVED = "UNRESOLVED"
COMPLETED = "COMPLETED"

#: Named rejections where Google answered the submit and no render exists.
REJECTION_CODES = frozenset({
    "PUBLIC_ERROR_USER_QUOTA_REACHED",
    "PUBLIC_ERROR_UNSAFE_GENERATION",
    "PUBLIC_ERROR_MODEL_ACCESS_DENIED",
    "PUBLIC_ERROR_UNUSUAL_ACTIVITY",
})
#: Positive pre-send evidence: the request was refused before any RPC reached
#: Google, or FlowKit rejected it locally before dispatch.
PRE_SEND_MARKERS = (
    "NO_FLOW_TAB", "NO_AT_TOKEN", "FLOW_TAB_DISCARDED", "CAPTCHA_FAILED",
    "NO_FLOW_PROJECT", "UNSUPPORTED_ON_BATCH_API", "SCENE NOT FOUND",
    "WAITING FOR REFERENCE IMAGES",
)
#: Durable marker written by generation_failure when Google's submit response
#: named quota exhaustion.
QUOTA_MARKERS = ("PRODUCTION_QUOTA_REJECTED", "PUBLIC_ERROR_USER_QUOTA_REACHED")
#: Durable marker written when FlowKit itself classified the submit response as
#: a named rejection (operation failed / permission / invalid argument).
REJECTED_MARKERS = ("PRODUCTION_REJECTED",)
#: FlowKit closed a queued, never-claimed request during a target switch.
UNSENT_MARKERS = ("PRODUCTION_RETARGET_UNSENT",)
HOLD_MARKERS = ("PRODUCTION_OUTCOME_UNKNOWN", "PRODUCTION_POLL_WAIT",
                "PRODUCTION_CONNECTION_WAIT", "PRODUCTION_VERIFYING")
#: Receipt classes that prove an earlier send in the SAME request may still have
#: reached Google (or produced media). A named rejection later in that request
#: cannot erase them: the slot must stay unresolved.
AMBIGUOUS_EVIDENCE = frozenset({
    "TRANSPORT_ERROR", "RPC_EXCEPTION_OR_CANCELLED", "OPERATION_ID_UNREADABLE",
    "PARSE_UNRESOLVED", "EVIDENCE_PARSE_UNAVAILABLE", "LISTING_MATCH",
    "LISTING_UNRESOLVED", "MEDIA_FOUND", "MEDIA_URL_RETURNED",
    "MEDIA_GENERATION_STATUS_SUCCESSFUL", "MEDIA_GENERATION_STATUS_FAILED",
    "MEDIA_NOT_FOUND",
})


def _clean_rejection(rows, request):
    """True when the only submit outcome recorded for this request is a named
    rejection: no operation id, no media and no transport/parse ambiguity before
    it. The durable request message is often rewritten to the generic HOLD marker
    after the worker exits, so the append-only receipt is the precise evidence."""
    if request.get("request_id") or request.get("media_id") or request.get("output_url"):
        return False
    starts = results = 0
    for row in rows:
        if row.get("operation_id") or row.get("media_id") or row.get("output_url"):
            return False
        if row.get("event") == "rpc_start":
            starts += 1
        elif row.get("event") == "rpc_result":
            results += 1
        classification = row.get("classification")
        if classification in AMBIGUOUS_EVIDENCE:
            return False
        if classification in ("RPC_APPLICATION_ERROR", "ADAPTER_ERROR"):
            if not (set(row.get("application_error_codes") or []) & REJECTION_CODES):
                return False
    # A started RPC without a receipt leaves the send's fate unknown.
    return starts <= results


def events(job_id, request_id):
    """Allowlisted evidence rows for one request; a missing file is not proof."""
    if not job_id or not request_id:
        return []
    path = evidence.ROOT / str(job_id) / f"{request_id}.jsonl"
    rows = []
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


def _codes(rows):
    found = set()
    for row in rows:
        for code in row.get("application_error_codes") or []:
            if isinstance(code, str):
                found.add(code)
    return found


def _operation_failed(rows):
    """A terminal Google operation failure: an operation id exists, the adapter
    observed a FAILED status and no media was ever returned."""
    for row in rows:
        # Only the remote status is proof. A bare ``FAILED`` row is the worker's
        # own wrapper classification and says nothing about the render.
        if (row.get("classification") == "MEDIA_GENERATION_STATUS_FAILED"
                and row.get("operation_id") and not row.get("media_id")):
            return True
    return False


def classify(attempt, request, rows):
    """Classify one attempt as UNSENT / REJECTED / COMPLETED / UNRESOLVED."""
    if attempt.get("status") == "COMPLETED" and attempt.get("output_asset_id"):
        # The slot itself proves this send produced media, even if a late
        # callback left the request row terminal.
        return COMPLETED, "Lần gửi cũ đã có kết quả."
    if not request:
        return UNRESOLVED, "Không đọc được request của lần gửi cũ."
    message = (request.get("error_message") or "").upper()
    if request["status"] == "COMPLETED":
        if request.get("media_id") and request.get("output_url"):
            return COMPLETED, None
        return UNRESOLVED, "Request báo hoàn tất nhưng thiếu media."
    if request["status"] in ("PENDING", "PROCESSING"):
        # PROCESSING means the worker holds the claim: the turn is in flight, not
        # unsent. Only a never-claimed PENDING row is provably untouched.
        if (request["status"] == "PENDING" and not attempt.get("dispatched_at")
                and not request.get("request_id")):
            return UNSENT, None
        return UNRESOLVED, "Còn một lượt gửi đang mở."
    codes = _codes(rows)
    if codes & REJECTION_CODES and _clean_rejection(rows, request):
        # The request row often ends on the generic HOLD marker, but a clean
        # named rejection in its own receipt is definitive: Google answered and
        # no render exists.
        return REJECTED, None
    if any(marker in message for marker in QUOTA_MARKERS):
        return REJECTED, None
    if any(marker in message for marker in UNSENT_MARKERS):
        return UNSENT, None
    if any(marker in message for marker in REJECTED_MARKERS):
        return REJECTED, None
    if any(marker in message for marker in HOLD_MARKERS):
        return UNRESOLVED, "Lần gửi cũ chưa xác định được kết quả."
    if any(code in message for code in REJECTION_CODES):
        return REJECTED, None
    if any(marker in message for marker in PRE_SEND_MARKERS):
        return REJECTED, None
    if _operation_failed(rows):
        return REJECTED, None
    if request.get("request_id"):
        # An operation exists; its fate is not proven by a local FAILED row.
        return UNRESOLVED, "Operation cũ chưa có kết quả cuối cùng."
    # No operation id, no named rejection: a 500/timeout/unknown transport
    # outcome can still have reached Google.
    return UNRESOLVED, "Lần gửi cũ không có bằng chứng đã bị từ chối."


async def history(db, job, clip_id, stage):
    """Every send of one slot, oldest first, with its classification."""
    result = []
    for attempt in job["attempts"]:
        if attempt["stage"] != stage:
            continue
        if clip_id is not None and attempt.get("clip_id") != clip_id:
            continue
        request = None
        if attempt.get("request_id"):
            from agent.db.production import _one
            request = await _one(db, "SELECT * FROM request WHERE id=?", (attempt["request_id"],))
        kind, reason = classify(attempt, request, events(job["id"], attempt.get("request_id")))
        result.append(dict(attempt=attempt, request=request, kind=kind, reason=reason))
    return result


def _verdict(items, *, completed_reason):
    unresolved = [entry for entry in items if entry["kind"] == UNRESOLVED]
    if unresolved:
        first = unresolved[0]
        return False, (f"Lần gửi #{first['attempt']['attempt_number']} chưa được xác định "
                       f"({first['reason']}) — không gửi lại.")
    if any(entry["kind"] == COMPLETED for entry in items):
        return False, completed_reason
    return True, None


async def clip_guard(db, job, clip):
    """(eligible, reason) for re-dispatching one PHASED clip slot."""
    if clip.get("status") == "COMPLETED" and clip.get("output_asset_id"):
        return False, "Clip này đã có media; dùng Tạo lại nếu muốn phiên bản mới."
    items = await history(db, job, clip["id"], "GENERATING_CLIPS")
    return _verdict(items, completed_reason="Clip này đã có kết quả; chọn phiên bản thay vì gửi lại.")


async def image_guard(db, job, *, allow_completed=True):
    """(eligible, reason) for dispatching a NEW image version of one job.

    Manual regeneration may follow a finished image (``allow_completed``); a
    retarget continuation only re-sends a slot that has no usable image yet.
    An unresolved historical send blocks in both cases.
    """
    items = await history(db, job, None, "GENERATING_IMAGE")
    blocked = [entry for entry in items if entry["kind"] == UNRESOLVED]
    if blocked:
        first = blocked[0]
        return False, (f"Lần gửi ảnh #{first['attempt']['attempt_number']} chưa được xác định "
                       f"({first['reason']}) — không gửi lại.")
    if not allow_completed and any(entry["kind"] == COMPLETED for entry in items):
        return False, "Ảnh này đã có kết quả; không cần gửi lại."
    return True, None


async def unresolved_slots(db, job, stage, clip_id=None):
    items = await history(db, job, clip_id, stage)
    return [entry for entry in items if entry["kind"] == UNRESOLVED]
