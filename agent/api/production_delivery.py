"""Task 12C Production Studio Delivery APIs — strict HTTP surface over Task 12B.

Routes (docs/production-task12-spec.md §14) live under ``/api/production/deliveries``
plus the job-page helper ``GET /api/production/jobs/{job_id}/delivery``. Every
behavioral rule (intake guards, state machine, optimistic concurrency,
idempotency, bulk reports, manifest helpers) lives in
``agent.db.production_delivery``; this module only maps domain failures to the
repository error shape ``{code, message}`` with 422/404/409. Deliveries are
metadata-only: no media bytes are created, copied, moved, or deleted, and no
external publishing is performed.
"""
import csv
import io
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from agent.db import production_delivery as delivery
from agent.db import schema
from agent.models.production import (
    DeliveryArchive, DeliveryBulkCreate, DeliveryCreate, DeliveryPublish, DeliveryUpdate,
)

router = APIRouter(prefix="/production/deliveries", tags=["production"])
job_router = APIRouter(prefix="/production", tags=["production"])

# Static paths are declared before the dynamic /{delivery_id} routes so they
# are never captured by it.
STATUS_PATTERN = "^(IN_REVIEW|APPROVED|REJECTED|PUBLISHED|ARCHIVED)$"
ORIENTATION_PATTERN = "^(HORIZONTAL|VERTICAL)$"
MATERIAL_PATTERN = r"^[a-z0-9][a-z0-9_]{1,63}$"
CSV_RISKY_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _delivery_error(exc):
    return HTTPException(getattr(exc, "status", 422), {
        "code": getattr(exc, "code", "VALIDATION_ERROR"), "message": str(exc),
    })


def _not_found(code="DELIVERY_NOT_FOUND", message="Delivery was not found."):
    return HTTPException(404, {"code": code, "message": message})


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, {
            "code": "IDEMPOTENCY_KEY_REQUIRED",
            "message": "Idempotency-Key header is required.",
        })
    return key


def _list_filters(status=None, preset_id=None, material=None, orientation=None,
                  search=None, date_from=None, date_to=None):
    return {
        "status": status, "preset_id": str(preset_id) if preset_id else None,
        "material": material, "orientation": orientation, "search": search,
        "date_from": date_from, "date_to": date_to,
    }


@router.get("")
async def list_deliveries(
    status: str | None = Query(None, pattern=STATUS_PATTERN),
    preset_id: UUID | None = Query(None),
    material: str | None = Query(None, pattern=MATERIAL_PATTERN),
    orientation: str | None = Query(None, pattern=ORIENTATION_PATTERN),
    search: str | None = Query(None, max_length=200),
    date_from: str | None = Query(None, alias="from", max_length=64),
    date_to: str | None = Query(None, alias="to", max_length=64),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    """Server-side listing; invalid filters never silently broaden the query."""
    try:
        return await delivery.list_deliveries(
            **_list_filters(status, preset_id, material, orientation, search,
                            date_from, date_to),
            limit=limit, offset=offset)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None


@router.get("/summary")
async def delivery_summary():
    """Authoritative persisted counts/bytes by status — no client-side totals."""
    return await delivery.summary()


@router.get("/export")
async def export_deliveries(
    format: str = Query("json", pattern="^(json|csv)$"),
    status: str | None = Query(None, pattern=STATUS_PATTERN),
    preset_id: UUID | None = Query(None),
    material: str | None = Query(None, pattern=MATERIAL_PATTERN),
    orientation: str | None = Query(None, pattern=ORIENTATION_PATTERN),
    search: str | None = Query(None, max_length=200),
    date_from: str | None = Query(None, alias="from", max_length=64),
    date_to: str | None = Query(None, alias="to", max_length=64),
):
    """Deterministic manifest for the current filter set; in-memory only."""
    filters = _list_filters(status, preset_id, material, orientation, search,
                            date_from, date_to)
    try:
        items, offset = [], 0
        while True:  # paginate internally: export covers the whole filter set
            page = await delivery.list_deliveries(limit=100, offset=offset, **filters)
            items.extend(page["items"])
            if not page["items"] or len(items) >= page["total"]:
                break
            offset += len(page["items"])
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None
    if format == "csv":
        return _csv_response(items)
    return JSONResponse(delivery.manifest_json(items))


def _csv_safe(value):
    """Neutralize spreadsheet formula injection for CSV text fields."""
    if isinstance(value, str) and value.startswith(CSV_RISKY_PREFIXES):
        return "'" + value
    return value


def _csv_response(deliveries):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(delivery.MANIFEST_FIELDS),
                            quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writeheader()
    for row in delivery.manifest_rows(deliveries):
        writer.writerow({name: _csv_safe(row[name]) for name in delivery.MANIFEST_FIELDS})
    return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="delivery-manifest.csv"',
    })


@router.post("")
async def create_delivery(body: DeliveryCreate, request: Request):
    """Idempotent single intake; 201 created, 200 replayed/duplicate job."""
    key = _idempotency_key(request)
    try:
        record, created = await delivery.create_delivery(str(body.job_id), key)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None
    return JSONResponse(record, status_code=201 if created else 200)


@router.post("/bulk")
async def bulk_create_deliveries(body: DeliveryBulkCreate, request: Request):
    """Idempotent bulk intake; unknown jobs are per-item NOT_FOUND skips."""
    key = _idempotency_key(request)
    try:
        report, _ = await delivery.bulk_create([str(value) for value in body.job_ids], key)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None
    return JSONResponse(report)


# --- Dynamic delivery-record surfaces ---


@router.get("/{delivery_id}")
async def get_delivery(delivery_id: UUID):
    record = await delivery.get(str(delivery_id))
    if record is None:
        raise _not_found()
    payload = dict(record)
    payload["download_url"] = f"{record['file_url']}?download=true"
    payload["job_url"] = f"/production/{record['job_id']}"
    async with schema._db_lock:
        db = await schema.get_db()
        job = await delivery._one(db, "SELECT name FROM production_job WHERE id=?",
                                  (record["job_id"],))
        batch = await delivery._one(
            db, "SELECT batch_id FROM production_batch_item WHERE job_id=? "
                "ORDER BY rowid LIMIT 1", (record["job_id"],))
    payload["suggested_title"] = job["name"] if job else record["title"]
    payload["batch_url"] = f"/production/batches/{batch['batch_id']}" if batch else None
    return payload


@router.patch("/{delivery_id}")
async def update_delivery(delivery_id: UUID, body: DeliveryUpdate):
    """Metadata update and/or a centralized state-machine transition.

    Server-owned identity, final evidence, and provenance are rejected by the
    strict request model; transitions never bypass repository validation.
    """
    delivery_id = str(delivery_id)
    values = body.model_dump(exclude_unset=True,
                             exclude={"expected_updated_at", "status", "review_note"})
    try:
        record = await delivery.get(delivery_id)
        if record is None:
            raise _not_found()
        if body.status is not None and body.status == record["status"]:
            raise HTTPException(409, {
                "code": "INVALID_TRANSITION",
                "message": f"The delivery is already {body.status}.",
            })
        if body.review_note is not None and body.status != "REJECTED":
            raise HTTPException(422, {
                "code": "VALIDATION_ERROR",
                "message": "review_note can only be set by a rejection decision.",
            })
        expected = body.expected_updated_at
        if values:
            record = await delivery.update_metadata(delivery_id, expected, **values)
            expected = record["updated_at"]
        if body.status is not None:
            record = await delivery.transition(
                delivery_id, body.status, expected, review_note=body.review_note,
                published_url=values.get("published_url"),
                scheduled_for=values.get("scheduled_for"),
                channel=values.get("channel"))
        return record
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None


@router.post("/{delivery_id}/publish")
async def publish_delivery(delivery_id: UUID, body: DeliveryPublish):
    """Record publication evidence on an APPROVED delivery; metadata only."""
    try:
        return await delivery.transition(
            str(delivery_id), "PUBLISHED", body.expected_updated_at,
            published_url=body.published_url, scheduled_for=body.scheduled_for,
            channel=body.channel)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None


@router.post("/{delivery_id}/archive")
async def archive_delivery(delivery_id: UUID, body: DeliveryArchive):
    try:
        return await delivery.set_archived(str(delivery_id), True, body.expected_updated_at)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None


@router.delete("/{delivery_id}/archive")
async def restore_delivery(delivery_id: UUID, expected_updated_at: str = Query(..., min_length=1)):
    try:
        return await delivery.set_archived(str(delivery_id), False, expected_updated_at)
    except delivery.DeliveryError as exc:
        raise _delivery_error(exc) from None


@router.delete("/{delivery_id}", status_code=204)
async def delete_delivery(delivery_id: UUID):
    """Metadata-only delete: removes the record and receipts, never media."""
    result = await delivery.delete_delivery(str(delivery_id))
    if result is None:
        raise _not_found()
    return Response(status_code=204)


@job_router.get("/jobs/{job_id}/delivery")
async def job_delivery(job_id: UUID):
    """Job-page helper: eligibility + existing delivery without creating anything."""
    job_id = str(job_id)
    existing = await delivery.get_for_job(job_id)
    if existing is not None:
        return {"job_id": job_id, "eligible": True, "reason": None,
                "delivery_id": existing["id"], "delivery_status": existing["status"],
                "delivery": existing}
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await delivery.intake_evidence(db, job_id)
        except delivery.DeliveryError as exc:
            if exc.code == "JOB_NOT_FOUND":
                raise _not_found("JOB_NOT_FOUND", str(exc)) from None
            return {"job_id": job_id, "eligible": False, "reason": exc.code,
                    "delivery_id": None, "delivery_status": None, "delivery": None}
    return {"job_id": job_id, "eligible": True, "reason": None,
            "delivery_id": None, "delivery_status": None, "delivery": None}