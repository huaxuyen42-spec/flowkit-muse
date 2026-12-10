"""Task 11D persisted cleanup execution claims, item receipts, and finalization.

This module only persists execution bookkeeping for ``production_cleanup_run`` /
``production_cleanup_item`` rows created by the Task 11B dry-run foundation.  It
contains no filesystem mutation, remote operation, scheduling, worker, or public
API capability; confined deletion lives in
``agent.services.production_cleanup_execution`` after fail-closed revalidation.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agent.db import production_cleanup as repository
from agent.db.production_cleanup import CleanupValidationError

# Independent execution claim/lease.  An expired EXECUTING claim is reconciled by
# the next explicit execute/retry call; nothing runs automatically at startup.
CLAIM_LEASE_SECONDS = 300

EXECUTE_SOURCE_LIFECYCLES = ("READY",)
RETRY_SOURCE_LIFECYCLES = ("COMPLETED_WITH_ERRORS",)
ELIGIBLE_ITEM_STATUSES = {"execute": ("PENDING",), "retry": ("FAILED_RETRYABLE",)}


def _now() -> str:
    return repository._now()


def _lease_expiry() -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=CLAIM_LEASE_SECONDS)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


async def claim_execution(db, run_id: str, *, action: str, fingerprint: str,
                          source_lifecycles: tuple[str, ...]) -> tuple[dict, str]:
    """Atomically claim one run for exactly one logical executor.

    Returns ``(run, persisted_action)``.  ``persisted_action`` is the action
    recorded when the run entered EXECUTING, so a crashed executor is resumed
    with its original mode rather than the caller's.  Raises 409 when another
    live claim exists or the lifecycle is not executable.
    """
    token = uuid4().hex
    evidence = {"action": action, "candidate_fingerprint": fingerprint, "claimed_at": _now()}
    try:
        await db.execute("BEGIN IMMEDIATE")
        row = await repository._one(
            db, "SELECT lifecycle, claim_expires_at, confirmation_evidence FROM production_cleanup_run WHERE id=?",
            (run_id,))
        if not row:
            raise CleanupValidationError("Cleanup run was not found.", 404, "CLEANUP_RUN_NOT_FOUND")
        lifecycle = row["lifecycle"]
        if lifecycle == "EXECUTING":
            now = _now()
            if row["claim_expires_at"] and row["claim_expires_at"] > now:
                raise CleanupValidationError(
                    "Cleanup run is already claimed by an active executor.", 409, "CLEANUP_CLAIM_ACTIVE")
            persisted = json.loads(row["confirmation_evidence"]) if row["confirmation_evidence"] else {}
            if persisted.get("candidate_fingerprint") not in (None, fingerprint):
                raise CleanupValidationError(
                    "Cleanup run claim evidence no longer matches the persisted candidates.", 409,
                    "STALE_CANDIDATE_FINGERPRINT")
            action = persisted.get("action", action)
            cursor = await db.execute(
                """UPDATE production_cleanup_run SET claim_token=?, claim_expires_at=?, updated_at=?
                   WHERE id=? AND lifecycle='EXECUTING'
                     AND (claim_expires_at IS NULL OR claim_expires_at <= ?)""",
                (token, _lease_expiry(), now, run_id, now))
        elif lifecycle in source_lifecycles:
            cursor = await db.execute(
                f"""UPDATE production_cleanup_run SET lifecycle='EXECUTING', claim_token=?, claim_expires_at=?,
                    confirmation_evidence=?, error_code=NULL, error=NULL, completed_at=NULL, updated_at=?
                    WHERE id=? AND lifecycle IN ({','.join('?' for _ in source_lifecycles)})""",
                (token, _lease_expiry(), repository._canonical(evidence), _now(), run_id, *source_lifecycles))
        else:
            raise CleanupValidationError(
                "Cleanup run is not in an executable state.", 409,
                "INVALID_OPERATION_STATE" if action == "execute" else "INVALID_RETRY_STATE")
        if cursor.rowcount != 1:
            raise CleanupValidationError(
                "Cleanup run changed while claiming execution.", 409, "STALE_RUN")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return await repository.get_run_with_db(db, run_id), action



async def expire_claim(db, run_id: str, *, error_code: str, error: str) -> None:
    """Best-effort claim expiry after an unexpected interruption.

    The run stays EXECUTING with an expired claim so the next explicit call
    reconciles PENDING items against current reality instead of assuming
    anything about the crashed executor.
    """
    try:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            """UPDATE production_cleanup_run SET claim_expires_at=?, error_code=?, error=?, updated_at=?
               WHERE id=? AND lifecycle='EXECUTING'""",
            (_now(), error_code, error, _now(), run_id))
        await db.commit()
    except BaseException:
        await db.rollback()


async def record_item_outcome(db, item_id: str, run_id: str, *, expected_status: str,
                              result_status: str, actual_bytes: int,
                              error_code: str | None, error: str | None, transaction_open: bool = False) -> bool:
    """Durably persist one item receipt before the executor advances.

    The ``result_status`` predicate makes the write idempotent: a second
    executor (or a retry of an already-resolved item) converges without
    duplicate destructive work.  Returns True when this call recorded the
    outcome.
    """
    if result_status not in repository.RESULT_STATUSES or result_status == "PENDING":
        raise CleanupValidationError("Unsupported cleanup item outcome.")
    if actual_bytes < 0:
        raise CleanupValidationError("Cleanup receipt bytes cannot be negative.")
    try:
        if not transaction_open:
            await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            """UPDATE production_cleanup_item SET result_status=?, actual_reclaimed_bytes=?,
                   error_code=?, error=?, attempts=attempts+1, updated_at=?
               WHERE id=? AND run_id=? AND result_status=?""",
            (result_status, actual_bytes, error_code, error, _now(), item_id, run_id, expected_status))
        if not transaction_open:
            await db.commit()
    except BaseException:
        if not transaction_open:
            await db.rollback()
        raise
    return cursor.rowcount == 1


async def list_items(db, run_id: str) -> list[dict]:
    rows = await repository._rows(
        db, "SELECT * FROM production_cleanup_item WHERE run_id=? ORDER BY position", (run_id,))
    return [repository._decode_item(row) for row in rows]


async def finalize_execution(db, run_id: str, *, action: str) -> dict:
    """Aggregate item receipts into the durable run receipt and terminal state."""
    run = await repository.get_run_with_db(db, run_id)
    if not run or run["lifecycle"] != "EXECUTING":
        raise CleanupValidationError("Cleanup run is not executing.", 409, "INVALID_OPERATION_STATE")
    items = run["items"]
    counts = {status: sum(item["result_status"] == status for item in items)
              for status in repository.RESULT_STATUSES}
    reclaimed = sum(item["actual_reclaimed_bytes"] or 0 for item in items if item["result_status"] == "DELETED")
    attempted = [item for item in items if item["result_status"] != "PENDING"]
    pending_candidates = sum(
        item["decision"] == "CANDIDATE" and item["result_status"] == "PENDING" for item in items)
    failures = counts["FAILED_RETRYABLE"] + counts["FAILED_TERMINAL"] + pending_candidates
    receipt = {
        "action": action,
        "executed_at": _now(),
        "deleted_count": counts["DELETED"],
        "deleted_bytes": reclaimed,
        "already_absent_count": counts["ALREADY_ABSENT"],
        "skipped_protected_count": counts["SKIPPED_PROTECTED"],
        "skipped_changed_count": counts["SKIPPED_CHANGED"],
        "failed_retryable_count": counts["FAILED_RETRYABLE"],
        "failed_terminal_count": counts["FAILED_TERMINAL"],
        "pending_count": pending_candidates,
        "items": [
            {
                "id": item["id"], "position": item["position"],
                "owner_type": item["owner_type"], "owner_id": item["owner_id"],
                "record_type": item["record_type"], "record_id": item["record_id"],
                "expected_root": item["expected_root"], "relative_path": item["relative_path"],
                "expected_size": item["observed_size"], "expected_sha256": item["observed_sha256"],
                "result_status": item["result_status"], "actual_reclaimed_bytes": item["actual_reclaimed_bytes"] or 0,
                "attempts": item["attempts"], "error_code": item["error_code"], "error": item["error"],
            }
            for item in attempted
        ],
    }
    unified=run['policy_snapshot'].get('policy_id') in ('unified-job-cleanup-v1','unified-job-cleanup-v2','phased-video-reset-v1')
    try:
        if unified:
            from agent.services.production_cleanup_scoped import policy_handler
            finish=policy_handler(run).finish
            await db.execute('BEGIN IMMEDIATE')
            done=await finish(db,run_id,receipt)
            if not done: failures=max(1,failures)
        target = "COMPLETED" if failures == 0 else "COMPLETED_WITH_ERRORS"
        result = await repository.transition_run_with_db(
            db, run_id, "EXECUTING", target,
            receipt=receipt, claim_token=None, claim_expires_at=None, completed_at=_now(),
            error_code=None if target == "COMPLETED" else "PARTIAL_EXECUTION",
            error=None if target == "COMPLETED" else
            "One or more cleanup items failed or remain unresolved; only retryable failures may be retried.",
        )
        await db.commit()
        return result
    except BaseException:
        await db.rollback()
        raise
