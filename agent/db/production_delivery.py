"""Task 12B Production Studio Delivery Library — persistence foundation.

Deliveries are metadata/review records that REFERENCE an existing job-owned
canonical final. They never own, copy, move, rename, or delete production
media bytes; Task 11 cleanup classification and ownership stay authoritative.
No HTTP surface and no generation live here (Task 12C owns the API layer).
"""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from agent.db import schema
from agent.db.production import _one, _rows

DELIVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS production_delivery (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES production_job(id) ON DELETE CASCADE,
    final_asset_id TEXT NOT NULL,
    final_sha256 TEXT NOT NULL,
    final_size_bytes INTEGER NOT NULL CHECK(final_size_bytes > 0),
    final_duration REAL NOT NULL CHECK(final_duration > 0),
    final_width INTEGER NOT NULL CHECK(final_width > 0),
    final_height INTEGER NOT NULL CHECK(final_height > 0),
    final_fps REAL NOT NULL CHECK(final_fps > 0),
    audio_present INTEGER NOT NULL CHECK(audio_present IN (0,1)),
    orientation TEXT NOT NULL CHECK(orientation IN ('HORIZONTAL','VERTICAL')),
    material TEXT NOT NULL,
    flowkit_project_id TEXT NOT NULL,
    preset_id TEXT,
    preset_name_at_creation TEXT,
    clip_count INTEGER NOT NULL CHECK(clip_count > 0),
    title TEXT NOT NULL CHECK(length(trim(title)) BETWEEN 1 AND 120),
    description TEXT CHECK(description IS NULL OR length(description) <= 5000),
    tags TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags)),
    channel TEXT CHECK(channel IS NULL OR length(channel) <= 120),
    language TEXT CHECK(language IS NULL OR length(language) BETWEEN 2 AND 16),
    scheduled_for TEXT,
    published_url TEXT CHECK(published_url IS NULL OR published_url LIKE 'http%'),
    status TEXT NOT NULL DEFAULT 'IN_REVIEW' CHECK(status IN
        ('IN_REVIEW','APPROVED','REJECTED','PUBLISHED','ARCHIVED')),
    review_note TEXT CHECK(review_note IS NULL OR length(review_note) <= 2000),
    notes TEXT CHECK(notes IS NULL OR length(notes) <= 2000),
    previous_status TEXT CHECK(previous_status IS NULL OR previous_status IN
        ('IN_REVIEW','APPROVED','REJECTED','PUBLISHED')),
    job_created_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    reviewed_at TEXT,
    published_at TEXT,
    archived_at TEXT,
    UNIQUE(job_id)
);
CREATE INDEX IF NOT EXISTS production_delivery_status
    ON production_delivery(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS production_delivery_job
    ON production_delivery(job_id);
CREATE INDEX IF NOT EXISTS production_delivery_preset
    ON production_delivery(preset_id);
CREATE INDEX IF NOT EXISTS production_delivery_created
    ON production_delivery(created_at DESC);
CREATE TABLE IF NOT EXISTS production_delivery_receipt (
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    result_id TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(operation, idempotency_key)
);
"""


class DeliveryError(ValueError):
    """Safe, user-facing delivery validation failure with an error code."""

    def __init__(self, message, status=422, code="VALIDATION_ERROR"):
        super().__init__(message)
        self.status = status
        self.code = code


# --- Centralized review state model (docs/production-task12-spec.md §13) ---

STATUSES = ("IN_REVIEW", "APPROVED", "REJECTED", "PUBLISHED", "ARCHIVED")
RESTORABLE_STATUSES = ("IN_REVIEW", "APPROVED", "REJECTED", "PUBLISHED")
ALLOWED_TRANSITIONS = {
    "IN_REVIEW": frozenset({"APPROVED", "REJECTED"}),
    "APPROVED": frozenset({"IN_REVIEW", "PUBLISHED"}),
    "REJECTED": frozenset({"IN_REVIEW"}),
    "PUBLISHED": frozenset(),
}
# Metadata editable in any non-archived state; everything else is immutable
# evidence (final_*, provenance, job_created_at, timestamps).
METADATA_FIELDS = (
    "title", "description", "tags", "channel", "language",
    "scheduled_for", "published_url", "notes",
)
IMMUTABLE_FIELDS = (
    "final_asset_id", "final_sha256", "final_size_bytes", "final_duration",
    "final_width", "final_height", "final_fps", "audio_present", "orientation",
    "material", "flowkit_project_id", "preset_id", "preset_name_at_creation",
    "clip_count", "job_created_at", "created_at", "reviewed_at",
    "published_at", "archived_at", "status", "previous_status", "id", "job_id",
)
SKIP_REASONS = ("NOT_COMPLETED", "NO_FINAL", "FINAL_UNVERIFIED", "ARCHIVED_JOB")
MANIFEST_VERSION = "1"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:23] + "Z"



def _next_updated_at(previous, now):
    """Advance the millisecond concurrency token, even if the clock stalls/rewinds.

    Call only after loading/checking the current row inside BEGIN IMMEDIATE.
    Event timestamps remain wall-clock times; updated_at also serves as a version.
    """
    minimum = datetime.fromisoformat(previous.replace("Z", "+00:00")) + timedelta(milliseconds=1)
    return max(now, minimum.isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _timestamp_text(value, field):
    """Accept only parseable ISO-8601 date-times (UTC or offset-aware)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DeliveryError(f"{field} must be an ISO-8601 date-time or empty.")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise DeliveryError(f"{field} must be an ISO-8601 date-time.") from None
    if parsed.tzinfo is None:
        raise DeliveryError(f"{field} must include a timezone offset.")
    return text


def _validate_metadata(values):
    """Strictly validate caller-supplied metadata; fail closed, never coerce."""
    unknown = set(values) - set(METADATA_FIELDS)
    if unknown:
        raise DeliveryError(f"Unknown delivery fields: {', '.join(sorted(unknown))}.")
    immutable = set(values) & set(IMMUTABLE_FIELDS)
    if immutable:
        raise DeliveryError(
            f"Immutable delivery fields cannot be changed: {', '.join(sorted(immutable))}.")
    if "review_note" in values:
        raise DeliveryError("review_note can only be set by a rejection decision.")
    clean = {}
    if "title" in values:
        title = values["title"]
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
            raise DeliveryError("Title must be 1-120 characters.")
        clean["title"] = title.strip()
    if "description" in values:
        description = values["description"]
        if description is not None and (not isinstance(description, str) or len(description) > 5000):
            raise DeliveryError("Description must be empty or at most 5000 characters.")
        clean["description"] = description
    if "tags" in values:
        tags = values["tags"]
        if not isinstance(tags, list) or len(tags) > 30:
            raise DeliveryError("Tags must be a list of at most 30 tags.")
        normalized = []
        for tag in tags:
            if not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 50:
                raise DeliveryError("Every tag must be 1-50 characters.")
            normalized.append(tag.strip())
        clean["tags"] = _canonical(normalized)
    if "channel" in values:
        channel = values["channel"]
        if channel is not None and (not isinstance(channel, str) or len(channel.strip()) > 120):
            raise DeliveryError("Channel must be empty or at most 120 characters.")
        clean["channel"] = channel.strip() if isinstance(channel, str) else None
    if "language" in values:
        language = values["language"]
        if language is not None and (not isinstance(language, str) or not 2 <= len(language.strip()) <= 16):
            raise DeliveryError("Language must be a short code or empty.")
        clean["language"] = language.strip() if isinstance(language, str) else None
    if "scheduled_for" in values:
        clean["scheduled_for"] = _timestamp_text(values["scheduled_for"], "scheduled_for")
    if "published_url" in values:
        url = values["published_url"]
        if url is not None and (not isinstance(url, str) or not url.strip().startswith(("http://", "https://"))):
            raise DeliveryError("published_url must be an http(s) URL or empty.")
        clean["published_url"] = url.strip() if isinstance(url, str) else None
    if "notes" in values:
        notes = values["notes"]
        if notes is not None and (not isinstance(notes, str) or len(notes) > 2000):
            raise DeliveryError("Notes must be empty or at most 2000 characters.")
        clean["notes"] = notes
    return clean


def format_hint(row):
    """Backend-computed publish hint: SHORT for vertical clips up to 61s."""
    return "SHORT" if row["final_duration"] <= 61 and row["orientation"] == "VERTICAL" else "LONG"


def serialize(row):
    """Public delivery shape: parsed tags, booleans, computed hints, no paths."""
    value = dict(row)
    value["tags"] = json.loads(value["tags"])
    value["audio_present"] = bool(value["audio_present"])
    value["format_hint"] = format_hint(value)
    value["file_url"] = f"/api/production/assets/{value['final_asset_id']}/file"
    return value


async def get(delivery_id):
    async with schema._db_lock:
        row = await _one(await schema.get_db(), "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))
    return serialize(row) if row else None


async def get_for_job(job_id):
    async with schema._db_lock:
        row = await _one(await schema.get_db(), "SELECT * FROM production_delivery WHERE job_id=?", (job_id,))
    return serialize(row) if row else None


async def _receipt(db, operation, key):
    return await _one(
        db, "SELECT * FROM production_delivery_receipt WHERE operation=? AND idempotency_key=?",
        (operation, key))


def _validate_filters(*, status=None, orientation=None, preset_id=None, material=None,
                      search=None, date_from=None, date_to=None, limit=50, offset=0):
    if status is not None and status not in STATUSES:
        raise DeliveryError("Unknown delivery status filter.")
    if orientation is not None and orientation not in ("HORIZONTAL", "VERTICAL"):
        raise DeliveryError("Unknown delivery orientation filter.")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise DeliveryError("limit must be between 1 and 100.")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise DeliveryError("offset must not be negative.")
    for name, value in (("from", date_from), ("to", date_to)):
        if value is not None:
            _timestamp_text(value, f"{name} filter")
    clauses, params = [], []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if preset_id:
        clauses.append("preset_id = ?")
        params.append(str(preset_id))
    if material:
        clauses.append("material = ?")
        params.append(material)
    if orientation:
        clauses.append("orientation = ?")
        params.append(orientation)
    if search:
        term = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append("(title LIKE ? ESCAPE '\\' COLLATE NOCASE OR tags LIKE ? ESCAPE '\\')")
        params.extend([f"%{term}%", f"%{term}%"])
    if date_from:
        clauses.append("job_created_at >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("job_created_at <= ?")
        params.append(date_to)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params, limit, offset


async def list_deliveries(*, status=None, preset_id=None, material=None, orientation=None,
                          search=None, date_from=None, date_to=None, limit=50, offset=0):
    """Filtered list primitive: {total, limit, offset, items, by_status}."""
    where, params, limit, offset = _validate_filters(
        status=status, preset_id=preset_id, material=material, orientation=orientation,
        search=search, date_from=date_from, date_to=date_to, limit=limit, offset=offset)
    async with schema._db_lock:
        db = await schema.get_db()
        total = (await _one(db, f"SELECT count(*) AS n FROM production_delivery {where}", tuple(params)))["n"]
        by_status = {name: 0 for name in STATUSES}
        for row in await _rows(db, f"SELECT status, count(*) AS n FROM production_delivery {where} "
                                   "GROUP BY status", tuple(params)):
            by_status[row["status"]] = row["n"]
        rows = await _rows(db, f"SELECT * FROM production_delivery {where} "
                               "ORDER BY job_created_at DESC, created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                           (*params, limit, offset))
    return {"total": total, "limit": limit, "offset": offset,
            "items": [serialize(row) for row in rows], "by_status": by_status}


async def summary():
    """Counts and bytes by status plus totals for the library header."""
    async with schema._db_lock:
        db = await schema.get_db()
        rows = await _rows(db, "SELECT status, count(*) AS count, "
                               "coalesce(sum(final_size_bytes), 0) AS bytes "
                               "FROM production_delivery GROUP BY status")
    by_status = {name: {"count": 0, "bytes": 0} for name in STATUSES}
    for row in rows:
        by_status[row["status"]] = {"count": row["count"], "bytes": row["bytes"]}
    return {
        "total": sum(value["count"] for value in by_status.values()),
        "total_bytes": sum(value["bytes"] for value in by_status.values()),
        "by_status": by_status,
    }


def _final_metadata(job, asset):
    """Extract and strictly validate the repository-authoritative final probe."""
    try:
        meta = json.loads(asset["metadata"])
    except (TypeError, ValueError):
        raise DeliveryError("The job's final video metadata is not verifiable.",
                            409, "FINAL_UNVERIFIED") from None
    if asset["status"] != "COMPLETED" or not meta.get("local_verified") \
            or meta.get("download_status", "COMPLETED") != "COMPLETED":
        raise DeliveryError("The job's final video is not locally verified.",
                            409, "FINAL_UNVERIFIED")
    sha = meta.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        raise DeliveryError("The job's final video has no verified sha256 evidence.",
                            409, "FINAL_UNVERIFIED")
    evidence = {}
    for name, cast in (("size_bytes", int), ("duration", float), ("width", int),
                       ("height", int), ("fps", float)):
        try:
            value = cast(meta.get(name))
        except (TypeError, ValueError):
            raise DeliveryError(f"The job's final video probe is missing {name}.",
                                409, "FINAL_UNVERIFIED") from None
        if value <= 0:
            raise DeliveryError(f"The job's final video probe has an invalid {name}.",
                                409, "FINAL_UNVERIFIED")
        evidence[name] = value
    # Re-verify the bound bytes: intake must never silently bind a different
    # final than the persisted identity claims.
    from agent.services.production_assets import confined, digest
    try:
        path = confined(job["id"], asset["local_path"])
    except Exception:
        raise DeliveryError("The job's final video path is not confined to its job.",
                            409, "FINAL_UNVERIFIED") from None
    if not path.is_file() or path.stat().st_size != evidence["size_bytes"] \
            or digest(path) != sha:
        raise DeliveryError("The job's final video file no longer matches its verified identity.",
                            409, "FINAL_UNVERIFIED")
    return {"sha256": sha, "audio_present": bool(meta.get("audio_present")), **evidence}


async def intake_evidence(db, job_id):
    """Verify the job owns a completed, canonical, locally verified final."""
    job = await _one(db, "SELECT * FROM production_job WHERE id=?", (job_id,))
    if job is None:
        raise DeliveryError("Production job was not found.", 404, "JOB_NOT_FOUND")
    if job["archived_at"]:
        raise DeliveryError("Archived jobs cannot be sent to the delivery library.",
                            409, "ARCHIVED_JOB")
    if job["status"] != "COMPLETED":
        raise DeliveryError("Only completed jobs can be sent to the delivery library.",
                            409, "NOT_COMPLETED")
    if not job["final_video_asset_id"]:
        raise DeliveryError("The job has no final video.", 409, "NO_FINAL")
    asset = await _one(db, "SELECT * FROM production_asset WHERE id=? AND job_id=?",
                       (job["final_video_asset_id"], job_id))
    if asset is None or asset["kind"] != "FINAL_VIDEO":
        raise DeliveryError("The job has no final video.", 409, "NO_FINAL")
    evidence = _final_metadata(job, asset)
    clip_count = (await _one(db, "SELECT count(*) AS n FROM production_clip WHERE job_id=?",
                              (job_id,)))["n"]
    if clip_count <= 0:
        raise DeliveryError("The job has no final video.", 409, "NO_FINAL")
    return job, asset, evidence, clip_count


async def _insert_delivery(db, job, asset, evidence, clip_count, title):
    """Insert one delivery row bound to the canonical final identity."""
    delivery_id = str(uuid4())
    await db.execute(
        """INSERT INTO production_delivery
           (id,job_id,final_asset_id,final_sha256,final_size_bytes,final_duration,
            final_width,final_height,final_fps,audio_present,orientation,material,
            flowkit_project_id,preset_id,preset_name_at_creation,clip_count,title,job_created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (delivery_id, job["id"], asset["id"], evidence["sha256"], evidence["size_bytes"],
         evidence["duration"], evidence["width"], evidence["height"], evidence["fps"],
         int(evidence["audio_present"]), job["orientation"], job["material"],
         job["flowkit_project_id"], job["preset_id"], job["preset_name_at_creation"],
         clip_count, title, job["created_at"]))
    return await _one(db, "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))


async def create_delivery(job_id, idempotency_key, title=None):
    """Idempotent single intake. Returns (delivery, created).

    Repeating the same request returns the existing record; the same key with a
    different body fails safely. The delivery snapshots the job's canonical
    final identity from repository-owned data, never from caller input.
    """
    fingerprint = _canonical({"job_id": str(job_id), "title": title})
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await _receipt(db, "create", idempotency_key)
            if receipt:
                if receipt["request_fingerprint"] != fingerprint:
                    raise DeliveryError("Idempotency key was already used for a different delivery request.",
                                        409, "IDEMPOTENCY_CONFLICT")
                row = await _one(db, "SELECT * FROM production_delivery WHERE id=?", (receipt["result_id"],))
                await db.commit()
                return (serialize(row), False) if row else (None, False)
            existing = await _one(db, "SELECT * FROM production_delivery WHERE job_id=?", (job_id,))
            if existing:
                await db.execute(
                    "INSERT OR REPLACE INTO production_delivery_receipt"
                    "(operation,idempotency_key,request_fingerprint,result_id) VALUES('create',?,?,?)",
                    (idempotency_key, fingerprint, existing["id"]))
                await db.commit()
                return serialize(existing), False
            job, asset, evidence, clip_count = await intake_evidence(db, job_id)
            delivery_title = title if title is not None else job["name"]
            clean_title = _validate_metadata({"title": delivery_title})["title"]
            row = await _insert_delivery(db, job, asset, evidence, clip_count, clean_title)
            await db.execute(
                "INSERT INTO production_delivery_receipt"
                "(operation,idempotency_key,request_fingerprint,result_id) VALUES('create',?,?,?)",
                (idempotency_key, fingerprint, row["id"]))
            await db.commit()
            return serialize(row), True
        except DeliveryError:
            await db.rollback()
            raise
        except BaseException:
            await db.rollback()
            raise


async def _intake_within_bulk(db, job_id):
    """Single intake reusing the caller's open bulk transaction."""
    existing = await _one(db, "SELECT * FROM production_delivery WHERE job_id=?", (job_id,))
    if existing:
        return serialize(existing), False
    job, asset, evidence, clip_count = await intake_evidence(db, job_id)
    clean_title = _validate_metadata({"title": job["name"]})["title"]
    row = await _insert_delivery(db, job, asset, evidence, clip_count, clean_title)
    return serialize(row), True


async def bulk_create(job_ids, idempotency_key):
    """Idempotent bulk intake; one transaction, one receipt, convergent report.

    Returns (report, created) where report is
    {created: [delivery...], existing: [delivery...], skipped: [{job_id, reason}]}.
    Unknown jobs are skipped with reason NOT_FOUND; ineligible jobs with the
    spec reasons NOT_COMPLETED / NO_FINAL / FINAL_UNVERIFIED / ARCHIVED_JOB.
    """
    fingerprint = _canonical({"job_ids": [str(value) for value in job_ids]})
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await _receipt(db, "bulk", idempotency_key)
            if receipt:
                if receipt["request_fingerprint"] != fingerprint:
                    raise DeliveryError("Idempotency key was already used for a different bulk request.",
                                        409, "IDEMPOTENCY_CONFLICT")
                report = json.loads(receipt["result_id"])
                await db.commit()
                return report, False
            report = {"created": [], "existing": [], "skipped": []}
            seen = set()
            for job_id in job_ids:
                job_id = str(job_id)
                if job_id in seen:
                    continue
                seen.add(job_id)
                try:
                    delivery, fresh = await _intake_within_bulk(db, job_id)
                    report["created" if fresh else "existing"].append(delivery)
                except DeliveryError as exc:
                    reason = exc.code if exc.code in SKIP_REASONS else (
                        "NOT_FOUND" if exc.code == "JOB_NOT_FOUND" else "NOT_COMPLETED")
                    report["skipped"].append({"job_id": job_id, "reason": reason})
            await db.execute(
                "INSERT INTO production_delivery_receipt"
                "(operation,idempotency_key,request_fingerprint,result_id) VALUES('bulk',?,?,?)",
                (idempotency_key, fingerprint, _canonical(report)))
            await db.commit()
            return report, True
        except DeliveryError:
            await db.rollback()
            raise
        except BaseException:
            await db.rollback()
            raise


async def _load_for_update(db, delivery_id, expected_updated_at):
    row = await _one(db, "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))
    if row is None:
        raise DeliveryError("Delivery was not found.", 404, "DELIVERY_NOT_FOUND")
    if expected_updated_at is None:
        raise DeliveryError("expected_updated_at is required for every delivery mutation.",
                            422, "EXPECTED_UPDATED_AT_REQUIRED")
    if expected_updated_at != row["updated_at"]:
        raise DeliveryError("This delivery changed elsewhere; reload and retry.",
                            409, "STALE_UPDATE")
    return row


async def update_metadata(delivery_id, expected_updated_at, **values):
    """Optimistically-concurrent metadata update; immutable/unknown fields fail closed."""
    clean = _validate_metadata(values)
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await _load_for_update(db, delivery_id, expected_updated_at)
            if row["status"] == "ARCHIVED":
                raise DeliveryError("Archived deliveries must be restored before editing.",
                                    409, "DELIVERY_ARCHIVED")
            if clean:
                assignments = ", ".join(f"{name}=?" for name in clean)
                await db.execute(
                    f"UPDATE production_delivery SET {assignments}, "
                    "updated_at=? WHERE id=?",
                    (*clean.values(), _next_updated_at(row["updated_at"], _now()), delivery_id))
                row = await _one(db, "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))
            await db.commit()
            return serialize(row)
        except DeliveryError:
            await db.rollback()
            raise
        except BaseException:
            await db.rollback()
            raise


async def set_archived(delivery_id, archived, expected_updated_at):
    """Metadata-only archive/restore; never touches bytes or Task 11 evidence."""
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))
    if row is None:
        raise DeliveryError("Delivery was not found.", 404, "DELIVERY_NOT_FOUND")
    if archived:
        return await transition(delivery_id, "ARCHIVED", expected_updated_at)
    if row["previous_status"] is None:
        raise DeliveryError("The delivery is not archived.", 409, "INVALID_TRANSITION")
    return await transition(delivery_id, row["previous_status"], expected_updated_at)


async def delete_delivery(delivery_id):
    """Metadata-only delete of the record and its intake receipts.

    Never unlinks final assets, modifies canonical media, invokes Task 11
    cleanup, or invalidates ProductionJob ownership. Returns None when the
    delivery does not exist, otherwise True.
    """
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await _one(db, "SELECT id FROM production_delivery WHERE id=?", (delivery_id,))
            if row is None:
                await db.rollback()
                return None
            await db.execute("DELETE FROM production_delivery WHERE id=?", (delivery_id,))
            await db.execute("DELETE FROM production_delivery_receipt "
                             "WHERE operation='create' AND result_id=?", (delivery_id,))
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise


def migrate(db):
    """Additive/idempotent migration; applied by schema.init_db on every startup."""
    return db.executescript(DELIVERY_SCHEMA)


# --- Manifest export helpers (Task 12C wires them to HTTP) ---

MANIFEST_FIELDS = (
    "id", "job_id", "title", "status", "material", "orientation",
    "duration_seconds", "width", "height", "fps", "size_bytes", "sha256",
    "audio_present", "clip_count", "preset_id", "preset_name_at_creation",
    "tags", "channel", "language", "scheduled_for", "published_url",
    "published_at", "reviewed_at", "archived_at", "created_at", "job_created_at",
    "file_url",
)


def manifest_rows(deliveries):
    """Flat, path-free manifest rows; playback reuses the confined asset URL."""
    return [{
        "id": item["id"], "job_id": item["job_id"],
        "title": item["title"], "status": item["status"],
        "material": item["material"], "orientation": item["orientation"],
        "duration_seconds": item["final_duration"], "width": item["final_width"],
        "height": item["final_height"], "fps": item["final_fps"],
        "size_bytes": item["final_size_bytes"], "sha256": item["final_sha256"],
        "audio_present": item["audio_present"], "clip_count": item["clip_count"],
        "preset_id": item["preset_id"],
        "preset_name_at_creation": item["preset_name_at_creation"],
        "tags": ", ".join(item["tags"]), "channel": item["channel"],
        "language": item["language"], "scheduled_for": item["scheduled_for"],
        "published_url": item["published_url"], "published_at": item["published_at"],
        "reviewed_at": item["reviewed_at"], "archived_at": item["archived_at"],
        "created_at": item["created_at"], "job_created_at": item["job_created_at"],
        "file_url": item["file_url"],
    } for item in deliveries]


def manifest_json(deliveries):
    return {"version": MANIFEST_VERSION, "count": len(deliveries), "items": manifest_rows(deliveries)}


def manifest_csv(deliveries):
    import csv
    import io
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(MANIFEST_FIELDS), quoting=csv.QUOTE_ALL)
    writer.writeheader()
    for row in manifest_rows(deliveries):
        writer.writerow({name: row[name] for name in MANIFEST_FIELDS})
    return buffer.getvalue()


def _validate_transition(row, target):
    """Single source of truth for the §13 review state machine."""
    if target not in STATUSES:
        raise DeliveryError("Unknown delivery status.", 422, "INVALID_STATUS")
    current = row["status"]
    if current == target:
        raise DeliveryError(f"The delivery is already {target}.", 409, "INVALID_TRANSITION")
    if current == "ARCHIVED":
        if target != row["previous_status"]:
            raise DeliveryError("Restore the delivery before changing its review state.",
                                409, "DELIVERY_ARCHIVED")
        return  # un-archive restores previous_status
    if target == "ARCHIVED":
        return  # archive is allowed from every non-archived state
    if target == "PUBLISHED" and current != "APPROVED":
        raise DeliveryError("Only an approved delivery can be marked published.",
                            409, "DELIVERY_NOT_APPROVED")
    if target not in ALLOWED_TRANSITIONS[current]:
        raise DeliveryError(f"A {current} delivery cannot move to {target}.", 409, "INVALID_TRANSITION")


async def transition(delivery_id, target, expected_updated_at, *, review_note=None,
                     published_url=None, scheduled_for=None, channel=None):
    """Centralized review state transition. Publish writes its evidence in the
    same transaction as the status change."""
    extra = _validate_metadata({name: value for name, value in (
        ("published_url", published_url), ("scheduled_for", scheduled_for),
        ("channel", channel)) if value is not None})
    if review_note is not None and (not isinstance(review_note, str) or len(review_note) > 2000):
        raise DeliveryError("review_note must be empty or at most 2000 characters.")
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await _load_for_update(db, delivery_id, expected_updated_at)
            _validate_transition(row, target)
            now = _now()
            unarchiving = row["status"] == "ARCHIVED"
            fields = {"status": target, "updated_at": _next_updated_at(row["updated_at"], now)}
            if target == "REJECTED":
                if review_note is None or not review_note.strip():
                    raise DeliveryError("A rejection requires a review note.",
                                        422, "REVIEW_NOTE_REQUIRED")
                fields["review_note"] = review_note.strip()
                fields["reviewed_at"] = now
            elif target in ("APPROVED", "IN_REVIEW"):
                fields["reviewed_at"] = now
            elif target == "PUBLISHED" and not unarchiving:
                fields["published_at"] = now
                fields.update({name: value for name, value in extra.items() if value is not None})
            elif target == "ARCHIVED":
                fields["previous_status"] = row["status"]
                fields["archived_at"] = now
            if unarchiving:  # un-archive: restore previous_status
                fields["archived_at"] = None
                fields["previous_status"] = None
            assignments = ", ".join(f"{name}=?" for name in fields)
            await db.execute(f"UPDATE production_delivery SET {assignments} WHERE id=?",
                             (*fields.values(), delivery_id))
            row = await _one(db, "SELECT * FROM production_delivery WHERE id=?", (delivery_id,))
            await db.commit()
            return serialize(row)
        except DeliveryError:
            await db.rollback()
            raise
        except BaseException:
            await db.rollback()
            raise
