"""Best-effort, allowlisted evidence for Production video calls only.

Never records request bodies, free-form errors, headers or raw response strings.
Files are append-only JSONL under the already ignored output/ directory. Every
record is flushed/fsynced before returning; a partial last line after a power
loss may be ignored. Diagnostics failures never drive generation decisions.
"""
import asyncio
import contextvars
import functools
import json
import logging
import os
import re
import subprocess

import aiohttp
from datetime import datetime, timezone
from urllib.parse import urlsplit

from agent.config import BASE_DIR
from agent.services import flow_batch as fb

ROOT = BASE_DIR / "output" / "production_evidence"
_context = contextvars.ContextVar("production_video_evidence", default=None)
logger = logging.getLogger(__name__)
RPCS = {"eb1hJf", "MZZa6b", "jwpduf", "Zzl0ze", "as29s"}
CODES = {
    "PUBLIC_ERROR_UNUSUAL_ACTIVITY", "PUBLIC_ERROR_UNSAFE_GENERATION",
    "PUBLIC_ERROR_USER_QUOTA_REACHED", "PUBLIC_ERROR_MODEL_ACCESS_DENIED",
    "PRODUCTION_OUTCOME_UNKNOWN", "PRODUCTION_POLL_WAIT", "PRODUCTION_CONNECTION_WAIT",
    "PRODUCTION_VIDEO_ABANDONED",
    "FLOW_TARGET_CONNECTION_MISMATCH",
}
STATUSES = {
    "PENDING", "PROCESSING", "FAILED", "COMPLETED",
    "MEDIA_GENERATION_STATUS_PENDING", "MEDIA_GENERATION_STATUS_ACTIVE",
    "MEDIA_GENERATION_STATUS_SUCCESSFUL", "MEDIA_GENERATION_STATUS_FAILED",
}
UUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def uid(value):
    return value if isinstance(value, str) and UUID.fullmatch(value) else None


def output_url(value):
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value)
    parts = parsed.path.split("/")
    if (parsed.scheme == "https" and parsed.hostname == "flow-content.google"
            and len(parts) == 3 and parts[1] in ("image", "video") and uid(parts[2])):
        return f"https://flow-content.google/{parts[1]}/{parts[2]}"
    return None


def codes(value):
    # Return only known constants, never suffixes or arbitrary error text.
    text = value if isinstance(value, str) else json.dumps(value)
    return sorted(code for code in CODES if code in text)


def error_category(value):
    text = str(value or "").lower()
    for fragment, category in (
        ("unusual_activity", "UNUSUAL_ACTIVITY"), ("high demand", "HIGH_DEMAND"),
        ("resource exhausted", "RESOURCE_EXHAUSTED"), ("media not found", "MEDIA_NOT_FOUND"),
        ("permission denied", "PERMISSION_DENIED"), ("polling timeout", "POLL_TIMEOUT"),
        ("model_access_denied", "MODEL_ACCESS_DENIED"),
    ):
        if fragment in text:
            return category
    return None


def shape(value, depth=0, budget=None):
    """Bounded positional structure, not raw content. Object keys are redacted too."""
    budget = [160] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or depth > 10:
        return "<truncated>"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return "<number>"
    if isinstance(value, str):
        return value if value in STATUSES or value in CODES else "<string>"
    if isinstance(value, list):
        return [shape(v, depth + 1, budget) for v in value[:24]] + (["<truncated>"] if len(value) > 24 else [])
    return "<object>"


def write(event, **fields):
    ctx = _context.get()
    if not ctx:
        return
    try:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event, "job_id": ctx["job_id"],
            "generation_request_id": ctx["generation_request_id"],
            "attempt_id": ctx["attempt_id"], "rpc": None, "http_status": None,
            "application_status": None, "application_error_codes": [], "application_error_category": None,
            "operation_id": ctx.get("operation_id"), "media_id": None,
            "output_url": None, "classification": None,
            **fields,
        }
        directory = ROOT / ctx["job_id"]
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / ((ctx["generation_request_id"] or "delivery-" + ctx["asset_id"]) + ".jsonl")).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        logger.warning("Production video evidence write failed (details omitted)")


def media_not_found_poll_streak(job_id, request_id, operation_id):
    """Count final consecutive MEDIA_NOT_FOUND polls, including legacy RPC evidence.

    A legacy round is accepted only when the operation RPC explicitly returned
    MEDIA_NOT_FOUND and its listing RPC completed with HTTP 200 but could not
    resolve the listing. Transport, parse, timeout, other operation, or a found
    listing breaks the streak.
    """
    if not all(uid(value) for value in (job_id, request_id, operation_id)):
        return 0
    streak = 0
    poll_open = False
    outcome_unknown = False
    operation_missing = False
    listing_unresolved = False
    path = ROOT / job_id / f'{request_id}.jsonl'

    def finish_poll(classification):
        nonlocal streak, poll_open, operation_missing, listing_unresolved
        explicit = classification in ('MEDIA_NOT_FOUND', 'VERIFIED_MEDIA_MISSING')
        legacy = operation_missing and listing_unresolved
        if explicit or legacy:
            streak += 1
        else:
            streak = 0
        poll_open = False
        operation_missing = False
        listing_unresolved = False

    try:
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                row = json.loads(line)
                if row.get('job_id') != job_id or row.get('generation_request_id') != request_id:
                    return 0
                event = row.get('event')
                outcome_unknown = (event == 'worker_result' and row.get('operation_id') == operation_id
                                   and row.get('classification') == 'OUTCOME_UNKNOWN')
                if event == 'worker_start':
                    outcome_unknown = False
                    streak = 0
                    poll_open = False
                    operation_missing = False
                    listing_unresolved = False
                elif event == 'video_poll_start':
                    if poll_open or row.get('operation_id') != operation_id:
                        streak = 0
                    poll_open = row.get('operation_id') == operation_id
                    operation_missing = False
                    listing_unresolved = False
                elif event == 'rpc_result' and poll_open and row.get('operation_id') == operation_id:
                    if row.get('rpc') == 'jwpduf':
                        operation_missing = row.get('application_error_category') == 'MEDIA_NOT_FOUND'
                    elif row.get('rpc') == 'Zzl0ze':
                        listing_unresolved = (row.get('http_status') == 200
                                              and row.get('classification') == 'LISTING_UNRESOLVED')
                elif event == 'video_poll_result':
                    if poll_open and row.get('operation_id') == operation_id:
                        finish_poll(row.get('classification'))
                    else:
                        streak = 0
                        poll_open = False
                        operation_missing = False
                        listing_unresolved = False
    except (OSError, ValueError, AttributeError):
        return 0
    return streak if outcome_unknown and not poll_open else 0


async def snapshot(rid):
    # Read the existing connection only: never initialize/migrate a DB for logging.
    from agent.db import schema
    async with schema._db_lock:
        db = schema._db_connection
        if db is None:
            return None
        cursor = await db.execute("""SELECT a.job_id, a.id AS attempt_id,
            r.id AS generation_request_id, r.request_id AS operation_id,
            r.status, r.error_message, r.media_id, r.output_url
            FROM production_attempt a JOIN request r ON r.id=a.request_id
            WHERE r.id=? AND r.type='GENERATE_VIDEO' AND a.stage='GENERATING_CLIPS'""", (rid,))
        try:
            row = await cursor.fetchone()
            return dict(row) if row else None
        finally:
            await cursor.close()


def production_video(function):
    @functools.wraps(function)
    async def wrapped(req, *args, **kwargs):
        ctx = None
        if req.get("type") == "GENERATE_VIDEO":
            try:
                ctx = await snapshot(req["id"])
                if ctx and not all(uid(ctx.get(k)) for k in ("job_id", "attempt_id", "generation_request_id")):
                    ctx = None
                if ctx:
                    ctx = {k: uid(ctx.get(k)) for k in ("job_id", "attempt_id", "generation_request_id", "operation_id")}
            except Exception:
                logger.warning("Production video evidence context unavailable")
        token = _context.set(ctx)
        try:
            write("worker_start", classification="WORKER_ENTERED")
            return await function(req, *args, **kwargs)
        finally:
            try:
                if ctx:
                    state = await snapshot(req["id"])
                    if state:
                        error_codes = codes(state.get("error_message") or "")
                        classification = ("ABANDONED" if "PRODUCTION_VIDEO_ABANDONED" in error_codes
                                          else "OUTCOME_UNKNOWN" if "PRODUCTION_OUTCOME_UNKNOWN" in error_codes
                                          else "VERIFYING_EXISTING_OPERATION" if "PRODUCTION_POLL_WAIT" in error_codes
                                          else state["status"] if state["status"] in STATUSES else "UNKNOWN")
                        write("worker_result", classification=classification,
                              application_status=state["status"] if state["status"] in STATUSES else None,
                              application_error_codes=error_codes, operation_id=uid(state.get("operation_id")),
                              media_id=uid(state.get("media_id")), output_url=output_url(state.get("output_url")))
                    else:
                        write("worker_result", classification="EVIDENCE_STATE_UNAVAILABLE")
            except Exception:
                logger.warning("Production video evidence final state unavailable")
            finally:
                _context.reset(token)
    return wrapped


def rpc_result(rpc, freq, match, result):
    """Observe the actual transport receipt without replacing the normal parser."""
    ctx = _context.get()
    fields = {"rpc": rpc, "http_status": result.get("status") if type(result.get("status")) is int else None,
              "classification": "HTTP_RECEIPT_ONLY"}
    raw = result.get("data") or ""
    fields["application_error_codes"] = codes(raw) + codes(result.get("error") or "")
    fields["application_error_category"] = error_category(raw) or error_category(result.get("error"))
    try:
        inner = json.loads(json.loads(freq)[0][0][1])
        if rpc == "jwpduf":
            ctx["operation_id"] = uid(inner[2][0][0]) or ctx.get("operation_id")
        if rpc == "eb1hJf":
            model = inner[0][0][1]
            if model in fb.VIDEO_MODELS or re.fullmatch(r"abra_i2v_(4|6|8|10)s(_360p)?", str(model)):
                fields["submitted_model"] = model
        if rpc == fb.RPC_GEN_VIDEO_INGREDIENTS and inner[0][0][2] in fb.INGREDIENTS_MODELS:
            fields['submitted_model'] = inner[0][0][2]
    except Exception:
        pass
    if result.get("error"):
        fields["classification"] = "TRANSPORT_ERROR"
    else:
        try:
            payload = fb.first_payload(raw, rpc)
            fields["response_shape"] = shape(payload)
            if rpc in ("eb1hJf", "MZZa6b", "jwpduf"):
                op = fb.read_operation(payload)
                op_id = uid(op.operation_id)
                if op_id:
                    ctx["operation_id"] = op_id
                fields["application_status"] = op.status if type(op.status) is int else None
                fields["application_error_codes"] += codes(op.error or "")
                fields["operation_error_present"] = bool(op.error)
                fields["returned_operation_id"] = op_id
                fields["application_error_category"] = error_category(op.error) or fields["application_error_category"]
                fields["classification"] = "OPERATION_RECEIPT" if op_id else "OPERATION_ID_UNREADABLE"
            elif rpc == "as29s":
                urls = fb.read_media_urls(payload, "")
                url = output_url(urls.video or urls.image)
                fields.update(output_url=url, media_id=uid(url.rsplit("/", 1)[-1]) if url else None,
                              classification="MEDIA_URL_RETURNED" if url else "NO_MEDIA_URL")
        except fb.RpcError as exc:
            fields["rpc_error_detail_shape"] = shape(exc.detail)
            fields["rpc_error_code"] = (exc.detail[0] if isinstance(exc.detail, list) and exc.detail
                                       and type(exc.detail[0]) is int and 0 <= exc.detail[0] <= 32 else None)
            fields["classification"] = "RPC_APPLICATION_ERROR"
        except Exception:
            fields["classification"] = "PARSE_UNRESOLVED"
        if rpc == "Zzl0ze":
            op_id = uid(match)
            if op_id:
                ctx["operation_id"] = op_id
                media = uid(fb.find_media_id_in_text(raw, op_id))
                matched = result.get("matched") if type(result.get("matched")) is bool else None
                verified = result.get("listingVerified") is True
                classification = ("MEDIA_ID_FOUND" if media else
                                  "OPERATION_ID_MATCHED_MEDIA_UNREADABLE" if matched is True else
                                  "OPERATION_ID_NOT_IN_LISTING" if matched is False and verified else
                                  "LISTING_LOOKUP_UNRESOLVED")
                fields.update(media_id=media, classification=classification,
                              matched=matched, listingVerified=verified)
    write("rpc_result", **fields)


def rpc(function):
    @functools.wraps(function)
    async def wrapped(self, rpcid, freq, *args, **kwargs):
        enabled = _context.get() is not None and rpcid in RPCS
        if enabled:
            write("rpc_start", rpc=rpcid, classification="RPC_CALL_STARTED")
        try:
            result = await function(self, rpcid, freq, *args, **kwargs)
        except BaseException:
            if enabled:
                write("rpc_result", rpc=rpcid, classification="RPC_EXCEPTION_OR_CANCELLED")
            raise
        if enabled:
            try:
                match = kwargs.get("match", args[1] if len(args) > 1 else None)
                rpc_result(rpcid, freq, match, result)
            except Exception:
                write("rpc_result", rpc=rpcid, classification="EVIDENCE_PARSE_UNAVAILABLE")
        return result
    return wrapped


def classified(event, *, submit_rpc="eb1hJf"):
    """Record FlowKit's actual adapter result separately from Google's receipt."""
    def decorate(function):
        @functools.wraps(function)
        async def wrapped(*args, **kwargs):
            result = await function(*args, **kwargs)
            if _context.get():
                try:
                    if event == "media_lookup":
                        write(event, rpc="Zzl0ze", media_id=uid(result),
                              classification="MEDIA_FOUND" if uid(result) else "MEDIA_NOT_FOUND")
                    else:
                        operations = (result.get("data") or {}).get("operations") if event == "submit_classification" else [result]
                        for entry in operations or []:
                            operation = entry.get("operation") or {}
                            video = (operation.get("metadata") or {}).get("video") or {}
                            operation_id = uid(operation.get("name"))
                            if operation_id:
                                _context.get()["operation_id"] = operation_id
                            status = entry.get("status")
                            write(event, rpc=submit_rpc if event == "submit_classification" else None,
                                  classification=status if status in STATUSES else "UNKNOWN",
                                  application_error_codes=codes(entry.get("error") or entry.get("complaint") or ""),
                                  media_id=uid(video.get("mediaId")), output_url=output_url(video.get("fifeUrl")))
                        if not operations:
                            write(event, classification="ADAPTER_ERROR", application_error_codes=codes(result.get("error") or ""))
                except Exception:
                    write(event, classification="EVIDENCE_PARSE_UNAVAILABLE")
            return result
        return wrapped
    return decorate


DELIVERY_STAGES = {"LOCAL_VERIFY", "URL_REFRESH", "HTTP_DOWNLOAD", "FILE_VERIFY", "LOCAL_PUBLISH"}
DELIVERY_CATEGORIES = {"TIMEOUT", "HTTP_ERROR", "NETWORK_ERROR", "FILE_IO_ERROR",
                       "INVALID_FILE", "TOOL_EXIT", "TOOL_UNAVAILABLE", "CANCELLED", "UNKNOWN"}


def delivery_event(stage, outcome, *, error=None, category=None, http_status=None,
                   tool=None, returncode=None):
    """Allowlisted delivery evidence. Never stringify exceptions or accept URLs."""
    try:
        ctx = _context.get()
        if not ctx or not ctx.get("delivery"):
            return
        if stage not in DELIVERY_STAGES or outcome not in {"STARTED", "COMPLETED", "FAILED", "RESPONSE"}:
            return
        if category not in DELIVERY_CATEGORIES:
            category = None
        if error is not None and category is None:
            if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                category = "TIMEOUT"
            elif isinstance(error, asyncio.CancelledError):
                category = "CANCELLED"
            elif isinstance(error, aiohttp.ClientResponseError):
                category, http_status = "HTTP_ERROR", error.status
            elif isinstance(error, aiohttp.ClientError):
                category = "NETWORK_ERROR"
            elif isinstance(error, OSError):
                category = "FILE_IO_ERROR"
            else:
                category = "UNKNOWN"
        tool = tool if tool in {"ffprobe", "ffmpeg"} else None
        write("delivery", stage=stage, failed_stage=stage if outcome == "FAILED" else None,
              classification=outcome, error_category=category,
              http_status=http_status if type(http_status) is int and 100 <= http_status <= 599 else None,
              tool=tool, tool_returncode=returncode if type(returncode) is int else None,
              ffprobe_returncode=returncode if tool == "ffprobe" and type(returncode) is int else None,
              clip_id=ctx["clip_id"], asset_id=ctx["asset_id"], media_id=ctx["media_id"])
    except Exception:
        # Even a broken observer must not affect downloads or verification.
        pass


def delivery_clip(function):
    """Use the existing job snapshot; no DB reads/writes for diagnostics."""
    @functools.wraps(function)
    async def wrapped(job, clip, *args, **kwargs):
        ctx = None
        try:
            asset = clip.get("output_video") or {}
            rid = uid(clip.get("current_request_id"))
            attempt = next((a for a in job.get("attempts", [])
                            if a.get("request_id") == rid and rid
                            and a.get("clip_id") == clip.get("id")
                            and a.get("output_asset_id") == asset.get("id")), {})
            ctx = dict(delivery=True, job_id=uid(job.get("id")), clip_id=uid(clip.get("id")),
                       asset_id=uid(asset.get("id")), media_id=uid(asset.get("flow_media_id")),
                       generation_request_id=rid, attempt_id=uid(attempt.get("id")),
                       operation_id=uid(attempt.get("external_operation_id")))
            if not ctx["job_id"] or not ctx["asset_id"]:
                ctx = None
        except Exception:
            ctx = None
        token = _context.set(ctx)
        try:
            return await function(job, clip, *args, **kwargs)
        finally:
            _context.reset(token)
    return wrapped
