"""Task 11B retention/reachability foundation (strictly non-destructive).

This module persists immutable dry-run evidence.  It deliberately contains no
file deletion, remote operation, scheduling, worker, or public API capability.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from agent.db import schema
from agent.db.production import _one, _rows
from agent.utils.production_paths import (
    PathConfinementError,
    confined_regular_file,
    relative_evidence,
)

DECISIONS = ("PROTECTED", "CANDIDATE", "UNKNOWN")
RESULT_STATUSES = (
    "PENDING", "DELETED", "ALREADY_ABSENT", "SKIPPED_PROTECTED",
    "SKIPPED_CHANGED", "FAILED_RETRYABLE", "FAILED_TERMINAL",
)
RUN_LIFECYCLES = (
    "PLANNING", "READY", "EXECUTING", "COMPLETED",
    "COMPLETED_WITH_ERRORS", "FAILED", "STALE",
)
CANDIDATE_CLASSES = (
    "OWNER_CONFINED_ORPHAN_REFERENCE",
    "SUPERSEDED_OWNER_FILE",
    "MATERIALIZED_INPUT_ASSET",
    "TERMINAL_INPUT_PLAN_METADATA",
    "REPLACED_PRESET_KOL",
)
DEFAULT_POLICY_ID = "production-safe-retention-v1"

CLEANUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_retention_policy (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    description TEXT NOT NULL DEFAULT '',
    enabled_candidate_classes TEXT NOT NULL CHECK(json_valid(enabled_candidate_classes)),
    minimum_ages TEXT NOT NULL CHECK(json_valid(minimum_ages)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS production_cleanup_run (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_fingerprint TEXT NOT NULL,
    lifecycle TEXT NOT NULL DEFAULT 'PLANNING' CHECK(lifecycle IN
      ('PLANNING','READY','EXECUTING','COMPLETED','COMPLETED_WITH_ERRORS','FAILED','STALE')),
    policy_snapshot TEXT NOT NULL CHECK(json_valid(policy_snapshot)),
    scan_started_at TEXT NOT NULL,
    scan_completed_at TEXT,
    candidate_fingerprint TEXT,
    candidate_count INTEGER NOT NULL DEFAULT 0 CHECK(candidate_count >= 0),
    protected_count INTEGER NOT NULL DEFAULT 0 CHECK(protected_count >= 0),
    unknown_count INTEGER NOT NULL DEFAULT 0 CHECK(unknown_count >= 0),
    candidate_bytes INTEGER NOT NULL DEFAULT 0 CHECK(candidate_bytes >= 0),
    protected_bytes INTEGER NOT NULL DEFAULT 0 CHECK(protected_bytes >= 0),
    confirmation_evidence TEXT CHECK(confirmation_evidence IS NULL OR json_valid(confirmation_evidence)),
    claim_token TEXT,
    claim_expires_at TEXT,
    error_code TEXT,
    error TEXT,
    receipt TEXT CHECK(receipt IS NULL OR json_valid(receipt)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS production_cleanup_item (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES production_cleanup_run(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position > 0),
    owner_type TEXT NOT NULL CHECK(owner_type IN ('PRODUCTION_JOB','PRODUCTION_INPUT_BATCH','PRODUCTION_PRESET')),
    owner_id TEXT NOT NULL,
    record_type TEXT,
    record_id TEXT,
    relative_path TEXT,
    expected_root TEXT NOT NULL CHECK(expected_root IN ('production','production-input','production-presets')),
    reason_code TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('PROTECTED','CANDIDATE','UNKNOWN')),
    observed_size INTEGER CHECK(observed_size IS NULL OR observed_size >= 0),
    observed_sha256 TEXT,
    observed_mtime_ns INTEGER,
    source_updated_at TEXT,
    source_evidence TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(source_evidence)),
    result_status TEXT NOT NULL DEFAULT 'PENDING' CHECK(result_status IN
      ('PENDING','DELETED','ALREADY_ABSENT','SKIPPED_PROTECTED','SKIPPED_CHANGED','FAILED_RETRYABLE','FAILED_TERMINAL')),
    actual_reclaimed_bytes INTEGER NOT NULL DEFAULT 0 CHECK(actual_reclaimed_bytes >= 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    error_code TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(run_id, position)
);
CREATE INDEX IF NOT EXISTS production_cleanup_run_created
    ON production_cleanup_run(created_at DESC, id);
CREATE INDEX IF NOT EXISTS production_cleanup_item_run
    ON production_cleanup_item(run_id, position);
CREATE INDEX IF NOT EXISTS production_cleanup_item_owner
    ON production_cleanup_item(owner_type, owner_id, decision);
"""


class CleanupValidationError(ValueError):
    def __init__(self, message: str, status: int = 422, code: str = "VALIDATION_ERROR"):
        super().__init__(message)
        self.status = status
        self.code = code


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value) -> str:
    raw = value if isinstance(value, bytes) else _canonical(value).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def validate_policy_snapshot(value: dict) -> dict:
    """Validate and detach a complete immutable use-time policy snapshot."""
    if not isinstance(value, dict):
        raise CleanupValidationError("Policy snapshot must be an object.")
    allowed = {"policy_id", "name", "description", "enabled_candidate_classes", "minimum_ages"}
    if set(value) - allowed:
        raise CleanupValidationError("Policy snapshot contains unsupported fields.")
    classes = value.get("enabled_candidate_classes")
    ages = value.get("minimum_ages")
    if not isinstance(classes, list) or not classes or len(classes) != len(set(classes)):
        raise CleanupValidationError("Select at least one unique supported candidate class.")
    if any(item not in CANDIDATE_CLASSES for item in classes):
        raise CleanupValidationError("Policy contains an unsupported candidate class.")
    if not isinstance(ages, dict) or set(ages) != set(classes):
        raise CleanupValidationError("Each enabled candidate class requires one minimum age.")
    normalized_ages = {}
    for key in classes:
        age = ages[key]
        if isinstance(age, bool) or not isinstance(age, int) or age < 0 or age > 36500:
            raise CleanupValidationError("Minimum ages must be whole days from 0 through 36500.")
        normalized_ages[key] = age
    policy_id = value.get("policy_id")
    name = value.get("name")
    if not isinstance(policy_id, str) or not policy_id.strip() or len(policy_id) > 120:
        raise CleanupValidationError("Policy identity is required.")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise CleanupValidationError("Policy name is required.")
    description = value.get("description", "")
    if not isinstance(description, str) or len(description) > 2000:
        raise CleanupValidationError("Policy description is invalid.")
    # Canonical round trip prevents callers from mutating nested values later.
    return json.loads(_canonical({
        "policy_id": policy_id.strip(), "name": name.strip(), "description": description,
        "enabled_candidate_classes": list(classes), "minimum_ages": normalized_ages,
    }))


async def migrate(db) -> None:
    """Additive/idempotent migration; never scans storage or hashes media."""
    await db.executescript(CLEANUP_SCHEMA)
    from agent.services.production_lifecycle import migrate as migrate_deletion
    await migrate_deletion(db)
    classes = list(CANDIDATE_CLASSES)
    ages = {candidate_class: 30 for candidate_class in classes}
    await db.execute(
        """INSERT OR IGNORE INTO production_retention_policy
           (id,name,description,enabled_candidate_classes,minimum_ages)
           VALUES (?,?,?,?,?)""",
        (DEFAULT_POLICY_ID, "Conservative Production retention",
         "Fail-closed defaults; protection always overrides age.", _canonical(classes), _canonical(ages)),
    )


async def policy_snapshot(db, policy_id: str = DEFAULT_POLICY_ID, overrides: dict | None = None) -> dict:
    row = await _one(db, "SELECT * FROM production_retention_policy WHERE id=?", (policy_id,))
    if not row:
        raise CleanupValidationError("Retention policy was not found.", 404, "POLICY_NOT_FOUND")
    value = {
        "policy_id": row["id"], "name": row["name"], "description": row["description"],
        "enabled_candidate_classes": json.loads(row["enabled_candidate_classes"]),
        "minimum_ages": json.loads(row["minimum_ages"]),
    }
    if overrides:
        if not isinstance(overrides, dict) or set(overrides) - {"enabled_candidate_classes", "minimum_ages"}:
            raise CleanupValidationError("Policy overrides contain unsupported fields.")
        value.update(overrides)
    return validate_policy_snapshot(value)


def _roots() -> dict[str, Path]:
    from agent.config import OUTPUT_DIR
    root = Path(OUTPUT_DIR)
    return {
        "production": root / "production",
        "production-input": root / "production-input",
        "production-presets": root / "production-presets",
    }


def _age_eligible(path: Path, candidate_class: str, snapshot: dict) -> bool:
    age_seconds = max(0.0, datetime.now(timezone.utc).timestamp() - path.stat().st_mtime)
    return age_seconds >= snapshot["minimum_ages"][candidate_class] * 86400


# Documented, operator-facing reason catalog. Every emitted reason_code must be
# listed here (regression-enforced) so the Storage UI can explain every outcome
# without inventing its own interpretation.
REASON_CODES = (
    # PROTECTED — canonical, historical, or still-reachable production state.
    "CANONICAL_OR_GENERATED_MEDIA", "ATTEMPT_PROVENANCE", "LIVE_REFERENCE",
    "ACTIVE_OR_RECOVERABLE_JOB", "ACTIVE_PRODUCTION_BATCH",
    "ACTIVE_INPUT_PLAN", "ACTIVE_INPUT_BATCH_EXECUTION",
    "MATERIALIZED_PLAN_JOB_RECOVERABLE", "TERMINAL_INPUT_PLAN_METADATA_RETAINED",
    "LIVE_PRESET_ASSET", "ARCHIVED_PRESET_ASSET", "PRESET_KOL_RECOVERY_DEPENDENCY",
    "PRESET_KOL_OWNERSHIP_INCONSISTENT",
    "ACTIVE_OR_RECOVERABLE_OWNER", "OWNER_FILE_ALREADY_ABSENT",
    "POLICY_CLASS_DISABLED", "RETENTION_AGE_NOT_MET",
    # CANDIDATE — unreachable bytes that satisfy the persisted policy.
    "MATERIALIZED_INPUT_ASSET_COPIED", "REPLACED_PRESET_KOL_UNREACHABLE",
    "OWNER_CONFINED_ORPHAN_UNREACHABLE",
    # UNKNOWN — fail closed; never deletable.
    "BROKEN_OWNER_RELATIONSHIP", "BROKEN_COPIED_OWNERSHIP", "COPIED_OWNERSHIP_UNPROVEN",
    "COPIED_OWNERSHIP_HASH_MISMATCH", "INCOMPLETE_MATERIALIZATION",
    "UNCONFINED_OR_INVALID_PATH", "UNVERIFIABLE_FILE_EVIDENCE", "UNSUPPORTED_ORPHAN_LAYOUT",
)


def _file_state(root_name: str, relative_path: str | None) -> str:
    """Return 'present' | 'absent' | 'violation' without mutating anything."""
    if not relative_path:
        return "violation"
    try:
        probe = confined_regular_file(_roots()[root_name], relative_path, must_exist=False)
    except PathConfinementError:
        return "violation"
    except OSError:
        # A missing owner directory or file is absence, not an escape.
        return "absent"
    return "present" if (probe.exists() and not probe.is_symlink()) else "absent"


def plan_lifecycle(materialized_at, jobs: list) -> str:
    """Mirror the Auto Batch plan lifecycle labels from production_input."""
    if not materialized_at:
        return "DRAFT_INPUT"
    if jobs and all(job["status"] == "COMPLETED" for job in jobs):
        return "COMPLETED"
    if jobs and all(job["status"] == "DRAFT" and not job["attempts"] for job in jobs):
        return "JOBS_CREATED"
    return "PARTIALLY_EXECUTED"


def _item(owner_type, owner_id, record_type, record_id, root_name, relative_path,
          reason_code, decision, path=None, source_updated_at=None, source_evidence=None):
    evidence = {
        "owner_type": owner_type, "owner_id": owner_id, "record_type": record_type,
        "record_id": record_id, "expected_root": root_name, "relative_path": relative_path,
        "reason_code": reason_code, "decision": decision,
        "source_updated_at": source_updated_at, "source_evidence": source_evidence or {},
    }
    if path is not None:
        try:
            file_path = confined_regular_file(_roots()[root_name], relative_path)
            stat_result = file_path.stat()
            evidence.update(observed_size=stat_result.st_size,
                            observed_sha256=hashlib.sha256(file_path.read_bytes()).hexdigest(),
                            observed_mtime_ns=stat_result.st_mtime_ns)
        except (OSError, PathConfinementError):
            evidence.update(observed_size=None, observed_sha256=None, observed_mtime_ns=None)
            if _file_state(root_name, relative_path) == "absent":
                # Legitimately gone bytes are never reported as deletable, and
                # never as unverifiable evidence either.
                evidence["source_evidence"] = {**(source_evidence or {}), "file_absent": True}
                if decision == "CANDIDATE":
                    evidence["decision"] = "PROTECTED"
                    evidence["reason_code"] = "OWNER_FILE_ALREADY_ABSENT"
            else:
                evidence["decision"] = "UNKNOWN"
                evidence["reason_code"] = "UNVERIFIABLE_FILE_EVIDENCE"
    else:
        evidence.update(observed_size=None, observed_sha256=None, observed_mtime_ns=None)
    return evidence


async def _job_protection(db, row) -> tuple[str, str]:
    job = await _one(db, "SELECT * FROM production_job WHERE id=?", (row["job_id"],))
    if not job:
        return "UNKNOWN", "BROKEN_OWNER_RELATIONSHIP"
    if row["kind"] in ("GENERATED_IMAGE", "CLIP", "FINAL_VIDEO"):
        return "PROTECTED", "CANONICAL_OR_GENERATED_MEDIA"
    if job["status"] != "COMPLETED" or job.get("boundary_state"):
        return "PROTECTED", "ACTIVE_OR_RECOVERABLE_JOB"
    if await _one(db, "SELECT 1 FROM production_attempt WHERE job_id=? AND (asset_id=? OR output_asset_id=?)",
                  (job["id"], row["id"], row["id"])):
        return "PROTECTED", "ATTEMPT_PROVENANCE"
    if await _one(db, "SELECT 1 FROM production_batch_item i JOIN production_batch b ON b.id=i.batch_id "
                          "WHERE i.job_id=? AND b.completed_at IS NULL", (job["id"],)):
        return "PROTECTED", "ACTIVE_PRODUCTION_BATCH"
    return "PROTECTED", "LIVE_REFERENCE"


async def _input_protection(db, row, snapshot) -> tuple[str, str]:
    batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (row["input_batch_id"],))
    if not batch:
        return "UNKNOWN", "BROKEN_OWNER_RELATIONSHIP"
    if not batch["materialized_at"]:
        return "PROTECTED", "ACTIVE_INPUT_PLAN"
    active = await _one(db, """SELECT 1 FROM production_batch b
        JOIN production_batch_item i ON i.batch_id=b.id
        WHERE b.input_batch_id=? AND (b.completed_at IS NULL OR i.dispatched_at IS NULL) LIMIT 1""",
        (batch["id"],))
    if active:
        return "PROTECTED", "ACTIVE_INPUT_BATCH_EXECUTION"
    items = await _rows(db, "SELECT * FROM production_input_batch_item WHERE input_batch_id=?", (batch["id"],))
    if not items or any(not item["job_id"] for item in items):
        return "UNKNOWN", "INCOMPLETE_MATERIALIZATION"
    for item in items:
        job = await _one(db, "SELECT status,boundary_state FROM production_job WHERE id=?", (item["job_id"],))
        if not job:
            return "UNKNOWN", "BROKEN_COPIED_OWNERSHIP"
        if job["status"] != "COMPLETED" or job["boundary_state"]:
            return "PROTECTED", "MATERIALIZED_PLAN_JOB_RECOVERABLE"
    copies = await _rows(db, "SELECT id,job_id,local_path,metadata FROM production_asset WHERE kind='REFERENCE'")
    relevant = []
    for copy in copies:
        try:
            metadata = json.loads(copy["metadata"])
        except (TypeError, json.JSONDecodeError):
            continue
        if metadata.get("input_asset_id") == row["id"]:
            relevant.append((copy, metadata))
    expected = len(items) if row["role"] == "KOL" else 1
    if len(relevant) != expected:
        return "UNKNOWN", "COPIED_OWNERSHIP_UNPROVEN"
    for copy, metadata in relevant:
        if metadata.get("sha256") != row["sha256"]:
            return "UNKNOWN", "COPIED_OWNERSHIP_HASH_MISMATCH"
        try:
            # Use this service's approved-root registry rather than another
            # module's import-time configuration snapshot.
            job_root = _roots()["production"] / str(UUID(copy["job_id"]))
            relative = relative_evidence(job_root, Path(copy["local_path"]))
            owned = confined_regular_file(job_root, relative)
            if hashlib.sha256(owned.read_bytes()).hexdigest() != row["sha256"]:
                return "UNKNOWN", "COPIED_OWNERSHIP_HASH_MISMATCH"
        except (OSError, ValueError, PathConfinementError):
            return "UNKNOWN", "COPIED_OWNERSHIP_UNPROVEN"
    return "CANDIDATE", "MATERIALIZED_INPUT_ASSET_COPIED"


async def _plan_evidence(db, batch_id: str) -> dict:
    """Owner-lifecycle evidence for one Auto Batch input plan (no decisions here)."""
    batch = await _one(db, "SELECT * FROM production_input_batch WHERE id=?", (batch_id,))
    if not batch:
        return {"plan_exists": False}
    rows = await _rows(db, "SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?", (batch_id,))
    jobs = []
    for item in rows:
        if not item["job_id"]:
            continue
        job = await _one(db, """SELECT j.status,j.boundary_state,j.archived_at,
            (SELECT count(*) FROM production_attempt a WHERE a.job_id=j.id) AS attempts
            FROM production_job j WHERE j.id=?""", (item["job_id"],))
        if job:
            jobs.append({"status": job["status"], "attempts": job["attempts"],
                         "boundary_state": job["boundary_state"], "archived": bool(job["archived_at"])})
    keys = batch.keys()
    return {
        "plan_exists": True, "materialized": bool(batch["materialized_at"]),
        "materialized_at": batch["materialized_at"],
        "plan_lifecycle": plan_lifecycle(batch["materialized_at"], jobs),
        "job_count": len(jobs), "items_without_job": sum(1 for item in rows if not item["job_id"]),
        "jobs_recoverable": sum(1 for job in jobs if job["status"] != "COMPLETED" or job["boundary_state"]),
        "jobs_archived": sum(1 for job in jobs if job["archived"]),
        "preset_id": batch["preset_id"] if "preset_id" in keys else None,
        "preset_name_at_creation": batch["preset_name_at_creation"] if "preset_name_at_creation" in keys else None,
    }


async def _preset_kol_recovery_dependency(db, row) -> bool:
    """True when a job KOL copy sourced from this asset is missing or unverifiable."""
    copies = await _rows(db, "SELECT id,job_id,local_path,metadata FROM production_asset WHERE kind='REFERENCE'")
    for copy in copies:
        try:
            metadata = json.loads(copy["metadata"])
        except (TypeError, json.JSONDecodeError):
            continue
        if metadata.get("preset_asset_id") != row["id"]:
            continue
        if metadata.get("sha256") != row["sha256"]:
            return True
        try:
            job_root = _roots()["production"] / str(UUID(copy["job_id"]))
            relative = relative_evidence(job_root, Path(copy["local_path"]))
            owned = confined_regular_file(job_root, relative)
            if hashlib.sha256(owned.read_bytes()).hexdigest() != row["sha256"]:
                return True
        except (OSError, ValueError, PathConfinementError):
            return True
    return False


async def _preset_protection(db, row) -> tuple[str, str]:
    """Classify one preset-owned KOL asset against the current preset lifecycle."""
    preset = await _one(db, "SELECT id,archived_at FROM production_preset WHERE id=?", (row["preset_id"],))
    if not preset:
        return "UNKNOWN", "BROKEN_OWNER_RELATIONSHIP"
    if row["active"]:
        return ("PROTECTED", "ARCHIVED_PRESET_ASSET" if preset["archived_at"] else "LIVE_PRESET_ASSET")
    if await _preset_kol_recovery_dependency(db, row):
        return "PROTECTED", "PRESET_KOL_RECOVERY_DEPENDENCY"
    return "CANDIDATE", "REPLACED_PRESET_KOL_UNREACHABLE"


async def inventory(db, snapshot: dict) -> list[dict]:
    """Return deterministic evidence from authoritative rows and bounded roots."""
    snapshot = validate_policy_snapshot(snapshot)
    roots = _roots()
    items, reached = [], {name: set() for name in roots}
    plan_cache: dict[str, dict] = {}
    preset_cache: dict[str, dict] = {}

    async def plan_info(batch_id: str) -> dict:
        if batch_id not in plan_cache:
            plan_cache[batch_id] = await _plan_evidence(db, batch_id)
        return plan_cache[batch_id]

    async def preset_info(preset_id: str) -> dict:
        if preset_id not in preset_cache:
            row = await _one(db, "SELECT archived_at,kol_enabled FROM production_preset WHERE id=?", (preset_id,))
            preset_cache[preset_id] = {
                "preset_exists": bool(row),
                "preset_archived": bool(row["archived_at"]) if row else False,
                "kol_enabled": bool(row["kol_enabled"]) if row else False,
            }
        return preset_cache[preset_id]

    def gate(state: str, decision: str, reason: str, candidate_class: str, path, snapshot: dict):
        """Policy/age gating that never advertises bytes which are already gone."""
        if decision != "CANDIDATE":
            return decision, reason
        if state != "present":
            return "PROTECTED", "OWNER_FILE_ALREADY_ABSENT"
        if candidate_class not in snapshot["enabled_candidate_classes"]:
            return "PROTECTED", "POLICY_CLASS_DISABLED"
        if not _age_eligible(path, candidate_class, snapshot):
            return "PROTECTED", "RETENTION_AGE_NOT_MET"
        return decision, reason

    for row in await _rows(db, "SELECT * FROM production_asset WHERE local_path IS NOT NULL ORDER BY job_id,id"):
        root_name = "production"
        state, relative, path = "violation", None, None
        evidence = {"kind": row["kind"], "status": row["status"]}
        try:
            relative = relative_evidence(roots[root_name] / str(UUID(row["job_id"])), Path(row["local_path"]))
            relative = f"{row['job_id']}/{relative}"
            reached[root_name].add(relative.casefold())
            decision, reason = await _job_protection(db, row)
            state = _file_state(root_name, relative)
            if state == "violation":
                relative, decision, reason = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH"
            else:
                path = roots[root_name] / relative
            job = await _one(db, "SELECT status,archived_at,boundary_state FROM production_job WHERE id=?", (row["job_id"],))
            evidence["owner_lifecycle"] = {
                "job_status": job["status"] if job else None,
                "job_archived": bool(job["archived_at"]) if job else False,
                "boundary_state": job["boundary_state"] if job else None,
            }
        except (ValueError, PathConfinementError):
            relative, decision, reason, path = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH", None
        items.append(_item("PRODUCTION_JOB", row["job_id"], "PRODUCTION_ASSET", row["id"],
                           root_name, relative, reason, decision,
                           path, row["updated_at"], evidence))

    for row in await _rows(db, "SELECT * FROM production_input_asset ORDER BY input_batch_id,id"):
        root_name = "production-input"
        info = await plan_info(row["input_batch_id"])
        state, relative, path = "violation", None, None
        evidence = {**info, "role": row["role"], "sha256": row["sha256"]}
        try:
            relative = relative_evidence(roots[root_name] / str(UUID(row["input_batch_id"])), Path(row["local_path"]))
            relative = f"{row['input_batch_id']}/{relative}"
            reached[root_name].add(relative.casefold())
            decision, reason = await _input_protection(db, row, snapshot)
            if decision == "CANDIDATE":
                evidence["candidate_class"] = "MATERIALIZED_INPUT_ASSET"
            state = _file_state(root_name, relative)
            if state == "violation":
                relative, decision, reason = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH"
            else:
                path = roots[root_name] / relative
                decision, reason = gate(state, decision, reason, "MATERIALIZED_INPUT_ASSET", path, snapshot)
        except (ValueError, PathConfinementError):
            relative, decision, reason, path = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH", None
        items.append(_item("PRODUCTION_INPUT_BATCH", row["input_batch_id"], "PRODUCTION_INPUT_ASSET", row["id"],
                           root_name, relative, reason, decision, path, row["updated_at"], evidence))

    for row in await _rows(db, "SELECT * FROM production_preset_asset ORDER BY preset_id,id"):
        root_name = "production-presets"
        info = await preset_info(row["preset_id"])
        state, relative, path = "violation", None, None
        evidence = {**info, "active": bool(row["active"]), "sha256": row["sha256"]}
        try:
            relative = relative_evidence(roots[root_name] / str(UUID(row["preset_id"])), Path(row["local_path"]))
            relative = f"{row['preset_id']}/{relative}"
            reached[root_name].add(relative.casefold())
            decision, reason = await _preset_protection(db, row)
            if decision == "CANDIDATE":
                evidence["candidate_class"] = "REPLACED_PRESET_KOL"
            state = _file_state(root_name, relative)
            if state == "violation":
                relative, decision, reason = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH"
            else:
                path = roots[root_name] / relative
                decision, reason = gate(state, decision, reason, "REPLACED_PRESET_KOL", path, snapshot)
        except (ValueError, PathConfinementError):
            relative, decision, reason, path = None, "UNKNOWN", "UNCONFINED_OR_INVALID_PATH", None
        items.append(_item("PRODUCTION_PRESET", row["preset_id"], "PRODUCTION_PRESET_ASSET", row["id"],
                           root_name, relative, reason, decision, path, row["updated_at"], evidence))

    # Terminal plan metadata: fully materialized plans whose plan-owned bytes are
    # already gone keep an explicit, retained metadata row for provenance. This is
    # visibility only — Task 11 never deletes metadata, so the item stays PROTECTED
    # and can never enter a cleanup candidate set.
    for batch in await _rows(db, "SELECT id FROM production_input_batch ORDER BY id"):
        info = await plan_info(batch["id"])
        if not info.get("materialized") or info.get("plan_lifecycle") != "COMPLETED":
            continue
        assets = await _rows(
            db, "SELECT local_path FROM production_input_asset WHERE input_batch_id=?", (batch["id"],))
        if not assets:
            continue
        remaining = False
        for asset in assets:
            try:
                relative = relative_evidence(
                    roots["production-input"] / str(UUID(batch["id"])), Path(asset["local_path"]))
                relative = f"{batch['id']}/{relative}"
            except (ValueError, PathConfinementError):
                remaining = True
                break
            if _file_state("production-input", relative) == "present":
                remaining = True
                break
        if remaining:
            continue
        class_enabled = "TERMINAL_INPUT_PLAN_METADATA" in snapshot["enabled_candidate_classes"]
        items.append(_item(
            "PRODUCTION_INPUT_BATCH", batch["id"], "PRODUCTION_INPUT_BATCH_METADATA", batch["id"],
            "production-input", None,
            "TERMINAL_INPUT_PLAN_METADATA_RETAINED" if class_enabled else "POLICY_CLASS_DISABLED",
            "PROTECTED", None, info.get("materialized_at"),
            {**info, "metadata_only": True, "file_bytes_remaining": 0,
             "retained_metadata": ["production_input_batch", "production_input_batch_item", "job_provenance"]}))

    # Bounded orphan enumeration. Unsupported owner names/layouts are ignored,
    # never promoted to candidates. Job orphans are candidates only in references/.
    owner_types = {"production": "PRODUCTION_JOB", "production-input": "PRODUCTION_INPUT_BATCH",
                   "production-presets": "PRODUCTION_PRESET"}
    for root_name, root in roots.items():
        if not root.is_dir() or root.is_symlink():
            continue
        for owner_dir in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
            try:
                owner_id = str(UUID(owner_dir.name))
            except (ValueError, AttributeError):
                continue
            if not owner_dir.is_dir() or owner_dir.is_symlink():
                continue
            for path in sorted(owner_dir.rglob("*"), key=lambda p: p.as_posix().casefold()):
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    relative = relative_evidence(root, path)
                except PathConfinementError:
                    continue
                if relative.casefold() in reached[root_name]:
                    continue
                owner_type = owner_types[root_name]
                candidate_class = ("OWNER_CONFINED_ORPHAN_REFERENCE" if root_name == "production"
                                   else "SUPERSEDED_OWNER_FILE")
                recognized = root_name != "production" or relative.split("/", 2)[1] == "references"
                enabled = candidate_class in snapshot["enabled_candidate_classes"]
                active_owner = ambiguous_owner = False
                evidence = {"orphan": True, "candidate_class": candidate_class}
                if root_name == "production":
                    owner = await _one(db, "SELECT status,boundary_state,archived_at FROM production_job WHERE id=?",
                                       (owner_id,))
                    evidence["owner_lifecycle"] = {
                        "job_status": owner["status"] if owner else None,
                        "job_archived": bool(owner["archived_at"]) if owner else False,
                    }
                    if owner and (owner["status"] != "COMPLETED" or owner["boundary_state"]):
                        active_owner = True
                    elif owner and await _one(
                        db, "SELECT 1 FROM production_batch_item i JOIN production_batch b ON b.id=i.batch_id "
                            "WHERE i.job_id=? AND b.completed_at IS NULL", (owner_id,),
                    ):
                        active_owner = True
                elif root_name == "production-input":
                    owner = await _one(db, "SELECT materialized_at FROM production_input_batch WHERE id=?", (owner_id,))
                    evidence["owner_lifecycle"] = await plan_info(owner_id)
                    if owner and not owner["materialized_at"]:
                        active_owner = True
                    elif owner and await _one(
                        db, "SELECT 1 FROM production_batch WHERE input_batch_id=? AND completed_at IS NULL", (owner_id,),
                    ):
                        active_owner = True
                    elif owner and not await _one(
                        db, "SELECT 1 FROM production_input_batch_item WHERE input_batch_id=? AND job_id IS NOT NULL",
                        (owner_id,),
                    ):
                        # A materialized plan without any destination job cannot be judged.
                        ambiguous_owner = True
                elif root_name == "production-presets":
                    info = await preset_info(owner_id)
                    evidence["owner_lifecycle"] = info
                    if info["preset_exists"] and info["kol_enabled"] and not await _one(
                        db, "SELECT 1 FROM production_preset_asset WHERE preset_id=? AND active=1", (owner_id,)
                    ):
                        # The preset still advertises a KOL but no live asset row owns
                        # it; these bytes may be its last verified copy.
                        ambiguous_owner = True
                if not recognized:
                    decision, reason = "UNKNOWN", "UNSUPPORTED_ORPHAN_LAYOUT"
                elif active_owner:
                    decision, reason = "PROTECTED", "ACTIVE_OR_RECOVERABLE_OWNER"
                elif ambiguous_owner:
                    decision, reason = (
                        ("PROTECTED", "PRESET_KOL_OWNERSHIP_INCONSISTENT") if root_name == "production-presets"
                        else ("PROTECTED", "INCOMPLETE_MATERIALIZATION"))
                elif not enabled:
                    decision, reason = "PROTECTED", "POLICY_CLASS_DISABLED"
                elif not _age_eligible(path, candidate_class, snapshot):
                    decision, reason = "PROTECTED", "RETENTION_AGE_NOT_MET"
                else:
                    decision, reason = "CANDIDATE", "OWNER_CONFINED_ORPHAN_UNREACHABLE"
                items.append(_item(owner_type, owner_id, None, None, root_name, relative,
                                   reason, decision, path, None, evidence))

    rank = {"PRODUCTION_JOB": 0, "PRODUCTION_INPUT_BATCH": 1, "PRODUCTION_PRESET": 2}
    items.sort(key=lambda item: (rank[item["owner_type"]], item["owner_id"],
                                 item["relative_path"] or "", item["record_id"] or ""))
    return items


def candidate_fingerprint(snapshot: dict, items: list[dict]) -> str:
    stable = []
    for item in items:
        stable.append({key: item.get(key) for key in (
            "owner_type", "owner_id", "record_type", "record_id", "expected_root",
            "relative_path", "reason_code", "decision", "observed_size",
            "observed_sha256", "observed_mtime_ns", "source_updated_at", "source_evidence",
        )})
    return _sha({"policy_snapshot": validate_policy_snapshot(snapshot), "items": stable})


def _decode_run(row, items=None):
    if not row:
        return None
    value = dict(row)
    for key in ("policy_snapshot", "confirmation_evidence", "receipt"):
        value[key] = json.loads(value[key]) if value.get(key) else None
    if items is not None:
        value["items"] = items
    return value


def _decode_item(row):
    value = dict(row)
    value["source_evidence"] = json.loads(value["source_evidence"])
    return value


async def get_run_with_db(db, run_id: str):
    row = await _one(db, "SELECT * FROM production_cleanup_run WHERE id=?", (run_id,))
    if not row:
        return None
    items = [_decode_item(item) for item in await _rows(
        db, "SELECT * FROM production_cleanup_item WHERE run_id=? ORDER BY position", (run_id,))]
    return _decode_run(row, items)


async def get_run(run_id: str):
    async with schema._db_lock:
        return await get_run_with_db(await schema.get_db(), run_id)


async def list_runs(*, limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """List immutable dry-run headers newest first without re-scanning storage."""
    async with schema._db_lock:
        db = await schema.get_db()
        total_row = await _one(db, "SELECT count(*) AS total FROM production_cleanup_run")
        rows = await _rows(db, """SELECT * FROM production_cleanup_run
            ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?""", (limit, offset))
        return [_decode_run(row) for row in rows], total_row["total"]


async def create_run(*, idempotency_key: str, policy_id: str = DEFAULT_POLICY_ID,
                     overrides: dict | None = None) -> tuple[dict, bool]:
    """Atomically plan and persist an exact read-only dry run."""
    try:
        str(UUID(idempotency_key))
    except (ValueError, TypeError) as exc:
        raise CleanupValidationError("A UUID idempotency key is required.") from exc
    async with schema._db_lock:
        db = await schema.get_db()
        snapshot = await policy_snapshot(db, policy_id, overrides)
        request_fingerprint = _sha({"policy_snapshot": snapshot})
        existing = await _one(db, "SELECT * FROM production_cleanup_run WHERE idempotency_key=?", (idempotency_key,))
        if existing:
            if existing["request_fingerprint"] != request_fingerprint:
                raise CleanupValidationError("Idempotency key was already used for different policy intent.", 409,
                                             "IDEMPOTENCY_CONFLICT")
            return await get_run_with_db(db, existing["id"]), False
        run_id, started = str(uuid4()), _now()
        try:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("""INSERT INTO production_cleanup_run
                (id,idempotency_key,request_fingerprint,lifecycle,policy_snapshot,scan_started_at)
                VALUES (?,?,?,'PLANNING',?,?)""",
                (run_id, idempotency_key, request_fingerprint, _canonical(snapshot), started))
            evidence = await inventory(db, snapshot)
            fingerprint = candidate_fingerprint(snapshot, evidence)
            rows = []
            for position, item in enumerate(evidence, 1):
                rows.append((str(uuid4()), run_id, position, item["owner_type"], item["owner_id"],
                             item["record_type"], item["record_id"], item["relative_path"],
                             item["expected_root"], item["reason_code"], item["decision"],
                             item["observed_size"], item["observed_sha256"], item["observed_mtime_ns"],
                             item["source_updated_at"], _canonical(item["source_evidence"])))
            await db.executemany("""INSERT INTO production_cleanup_item
                (id,run_id,position,owner_type,owner_id,record_type,record_id,relative_path,
                 expected_root,reason_code,decision,observed_size,observed_sha256,observed_mtime_ns,
                 source_updated_at,source_evidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
            counts = {decision: sum(item["decision"] == decision for item in evidence) for decision in DECISIONS}
            candidate_bytes = sum(item["observed_size"] or 0 for item in evidence if item["decision"] == "CANDIDATE")
            protected_bytes = sum(item["observed_size"] or 0 for item in evidence if item["decision"] != "CANDIDATE")
            completed = _now()
            await db.execute("""UPDATE production_cleanup_run SET lifecycle='READY',scan_completed_at=?,
                candidate_fingerprint=?,candidate_count=?,protected_count=?,unknown_count=?,
                candidate_bytes=?,protected_bytes=?,updated_at=? WHERE id=? AND lifecycle='PLANNING'""",
                (completed, fingerprint, counts["CANDIDATE"], counts["PROTECTED"], counts["UNKNOWN"],
                 candidate_bytes, protected_bytes, completed, run_id))
            await db.commit()
            return await get_run_with_db(db, run_id), True
        except BaseException:
            await db.rollback()
            raise


_TRANSITIONS = {
    "PLANNING": {"READY", "FAILED"}, "READY": {"EXECUTING", "STALE", "FAILED"},
    "EXECUTING": {"COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED", "STALE"},
    "COMPLETED": set(), "COMPLETED_WITH_ERRORS": set(), "FAILED": set(), "STALE": set(),
}


async def transition_run_with_db(db, run_id: str, expected: str, target: str, **fields):
    """Internal checked transition primitive for later Task 11D; no execution here."""
    if expected not in _TRANSITIONS or target not in _TRANSITIONS[expected]:
        raise CleanupValidationError("Invalid cleanup lifecycle transition.", 409, "INVALID_TRANSITION")
    allowed = {"scan_completed_at", "candidate_fingerprint", "confirmation_evidence",
               "claim_token", "claim_expires_at", "error_code", "error", "receipt", "completed_at"}
    if set(fields) - allowed:
        raise CleanupValidationError("Unsupported cleanup transition fields.")
    values = {}
    for key, value in fields.items():
        values[key] = _canonical(value) if key in {"confirmation_evidence", "receipt"} and value is not None else value
    values.update(lifecycle=target, updated_at=_now())
    cursor = await db.execute(
        f"UPDATE production_cleanup_run SET {', '.join(key+'=?' for key in values)} WHERE id=? AND lifecycle=?",
        (*values.values(), run_id, expected),
    )
    if cursor.rowcount != 1:
        raise CleanupValidationError("Cleanup run changed or was not found.", 409, "STALE_RUN")
    return await get_run_with_db(db, run_id)
