"""Adopt verified Flow clip renders recovered outside FlowKit.

Incident context: a PHASED batch was switched to another Flow account while
some clips were still on the old target. The old Flow project may become
unreachable, so the operator keeps verified MP4 bytes by hand. This module
publishes those bytes as the canonical clip media so final assembly can mix
clips from the old and the new target without re-downloading or re-rendering.

Safety properties:

* read-only unless ``execute=True``;
* every row is verified against durable ownership (job, clip, attempt, asset,
  operation/media id), the file size, the SHA-256 and ffprobe before adoption;
  a row is never partially adopted and one bad row never blocks the others;
* the canonical file is written to the exact path finalization expects
  (``clips/{position:03d}-{asset}.mp4``), atomically; the recovery source is
  never moved or deleted;
* the written state matches the operator's own "choose this version" action:
  the winning attempt gets ``canonical_at``, sibling attempts are superseded,
  and the clip points at the winning request — so nothing re-submits it.
"""
import asyncio
import csv
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

from agent.db.production import _one
from agent.db.production_workflow import transaction, _update
from agent.services import production_assets as assets
from agent.services.production_lifecycle import writer, fenced

logger = logging.getLogger(__name__)

ADOPTED = "ADOPTED"
ALREADY = "ALREADY_IMPORTED"
RETIRED = "RECOVERY_IMPORT_SUPERSEDED"


def _sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _source_problem(source, entry):
    """None when the recovered bytes satisfy the manifest row, else the verdict.

    The historical CSV manifest has no hash column, so a row without ``sha256``
    is verified by size alone; a JSON report that carries a SHA-256 is verified
    by size AND hash.
    """
    if not source.is_file():
        return "SKIP_MISSING_FILE"
    if source.stat().st_size != entry["size"]:
        return "SKIP_SIZE_MISMATCH"
    if entry["sha256"] and _sha256(source) != entry["sha256"]:
        return "SKIP_HASH_MISMATCH"
    return None


def load_manifest(path):
    """Accept the recovery JSON report (``{"clips": [...]}``) or a CSV manifest."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = data.get("clips") if isinstance(data, dict) else data
    else:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = [dict(row) for row in csv.DictReader(handle)]
    if not rows:
        raise ValueError("Recovery manifest is empty.")
    return rows


def _normalize(row):
    entry = dict(row)
    entry["job_id"] = str(entry.get("job_id") or entry.get("job") or "").strip() or None
    entry["clip_id"] = str(entry.get("clip_id") or entry.get("clip") or "").strip() or None
    entry["asset_id"] = str(entry.get("asset_id") or "").strip() or None
    entry["media_id"] = str(entry.get("flow_media_id") or entry.get("media_id") or "").strip() or None
    entry["operation_id"] = str(entry.get("operation_id") or "").strip() or None
    entry["filename"] = Path(str(entry.get("filename") or entry.get("path") or "")).name
    entry["size"] = int(entry.get("size_bytes") or entry.get("size") or 0)
    entry["sha256"] = str(entry.get("sha256") or "").strip().lower() or None
    entry["declared_probe"] = entry.get("ffprobe")
    return entry


async def _attempt_for_asset(db, clip_id, asset_id, operation_id=None, media_id=None):
    """The attempt that owns this recovered render, or None.

    The asset id is the strongest local link; the operation/media ids are the
    durable remote evidence. Every candidate must belong to the SAME clip.
    """
    rows = await db.execute(
        """SELECT a.*, r.request_id AS operation, r.media_id AS request_media
           FROM production_attempt a LEFT JOIN request r ON r.id=a.request_id
           WHERE a.clip_id=? AND (a.output_asset_id=? OR a.asset_id=?
                 OR a.external_operation_id=? OR r.request_id=? OR r.media_id=?)
           ORDER BY a.attempt_number""",
        (clip_id, asset_id, asset_id, operation_id, operation_id, media_id))
    return rows and await rows.fetchone() or None


async def build_plan(manifest, source_dir, *, batch_id=None):
    """Validate every manifest row without touching the database or the files."""
    from agent.db import schema
    source_dir = Path(source_dir).resolve()
    async with schema._db_lock:
        db = await schema.get_db()
        plan = []
        for raw in manifest:
            entry = _normalize(raw)
            source = (source_dir / entry["filename"]).resolve()
            if (entry.get("status") or "").upper() == "FAILED":
                plan.append({**entry, "verdict": "SKIP_MANIFEST_FAILED", "source": str(source)})
                continue
            if not entry["clip_id"]:
                plan.append({**entry, "verdict": "SKIP_INCOMPLETE_ROW", "source": str(source)})
                continue
            problem = _source_problem(source, entry)
            if problem:
                plan.append({**entry, "verdict": problem, "source": str(source)})
                continue
            clip = await _one(db, "SELECT * FROM production_clip WHERE id=?", (entry["clip_id"],))
            if not clip:
                plan.append({**entry, "verdict": "SKIP_NO_CLIP", "source": str(source)})
                continue
            job = await _one(db, "SELECT id,name,review_mode,archived_at FROM production_job WHERE id=?",
                             (clip["job_id"],))
            if not job or job.get("archived_at"):
                plan.append({**entry, "verdict": "SKIP_NO_JOB", "source": str(source)})
                continue
            if entry["job_id"] and entry["job_id"] != job["id"]:
                plan.append({**entry, "verdict": "SKIP_JOB_MISMATCH", "source": str(source)})
                continue
            if batch_id:
                owner = await _one(db, '''SELECT input_batch_id FROM production_input_batch_item
                    WHERE job_id=? AND input_batch_id=?''', (job["id"], str(batch_id)))
                if not owner:
                    plan.append({**entry, "verdict": "SKIP_BATCH_MISMATCH", "source": str(source)})
                    continue
            attempt = await _attempt_for_asset(db, clip["id"], entry["asset_id"],
                                               entry["operation_id"], entry["media_id"])
            if not attempt:
                plan.append({**entry, "verdict": "SKIP_NO_ATTEMPT_FOR_OPERATION", "source": str(source)})
                continue
            asset = await _one(db, "SELECT * FROM production_asset WHERE id=?",
                               (attempt["output_asset_id"],))
            if (not asset or asset["job_id"] != job["id"]
                    or (asset.get("clip_id") and asset["clip_id"] != clip["id"])
                    or (entry["asset_id"] and asset["id"] != entry["asset_id"])):
                plan.append({**entry, "verdict": "SKIP_NO_OWNED_ASSET", "source": str(source)})
                continue
            if entry["media_id"] and asset.get("flow_media_id") and asset["flow_media_id"] != entry["media_id"]:
                plan.append({**entry, "verdict": "SKIP_MEDIA_MISMATCH", "source": str(source)})
                continue
            try:
                probe = await assets.blocking(assets.probe, source)
            except Exception:
                plan.append({**entry, "verdict": "SKIP_PROBE_FAILED", "source": str(source)})
                continue
            target = assets.clip_path(job["id"], {**clip, "output_asset_id": asset["id"]})
            local = Path(asset["local_path"]) if asset.get("local_path") else None
            done = (clip["status"] == "COMPLETED" and clip["output_asset_id"] == asset["id"]
                    and asset["status"] == "COMPLETED" and local is not None and local.is_file()
                    and local.stat().st_size == entry["size"]
                    and (not entry["sha256"] or _sha256(local) == entry["sha256"]))
            plan.append({**entry, "verdict": ALREADY if done else ADOPTED,
                         "job_id": job["id"], "job_name": job["name"],
                         "review_mode": job["review_mode"], "clip_position": clip["position"],
                         "attempt_id": attempt["id"], "attempt_number": attempt["attempt_number"],
                         "asset_id": asset["id"], "source": str(source), "probe": probe,
                         "target": str(target), "job_dir_id": job["id"]})
    return plan


async def _retire_siblings(db, clip, winner_attempt_id):
    rows = await db.execute("SELECT id FROM production_attempt WHERE clip_id=? AND id<>?",
                            (clip["id"], winner_attempt_id))
    for sibling in await rows.fetchall():
        await _update(db, "production_attempt", sibling["id"],
                      superseded_by_attempt_id=winner_attempt_id, error=RETIRED)


async def adopt(entry):
    """Publish one verified row and write the canonical slot state atomically."""
    from agent.db import crud, schema
    job_id, clip_id, asset_id = entry["job_id"], entry["clip_id"], entry["asset_id"]
    async with schema._db_lock:
        db = await schema.get_db()
        if await fenced(db, "JOB", job_id) or await fenced(db, "CLIP", clip_id):
            return "SKIP_JOB_FENCED", "Job is fenced for deletion."
    async with writer(job_id) as held:
        if not held:
            return "SKIP_JOB_BUSY", "Job is being written by the worker; retry shortly."
        source = Path(entry["source"]).resolve()
        if _source_problem(source, entry):
            return "SKIP_SOURCE_CHANGED", "Recovery source changed after validation."
        async with schema._db_lock:
            db = await schema.get_db()
            clip = await _one(db, "SELECT * FROM production_clip WHERE id=?", (clip_id,))
            job = await _one(db, "SELECT id,review_mode FROM production_job WHERE id=?", (job_id,))
        if not clip or not job:
            return "SKIP_VANISHED", "Clip or job disappeared before adoption."
        target = assets.clip_path(job_id, {**clip, "output_asset_id": asset_id})
        target.parent.mkdir(parents=True, exist_ok=True)
        if source != target.resolve():
            part = target.with_suffix(".mp4.part")
            shutil.copyfile(source, part)
            os.replace(part, target)
        if _source_problem(target, entry):
            return "SKIP_PUBLISH_FAILED", "Canonical file was not published intact."
        probe = await assets.blocking(assets.probe, target)
        async with transaction() as db:
            if await fenced(db, "CLIP", clip_id) or await fenced(db, "ASSET", asset_id):
                return "SKIP_JOB_FENCED", "Old video graph is fenced for deletion."
            current = await _one(db, "SELECT * FROM production_clip WHERE id=?", (clip_id,))
            attempt = await _one(db, "SELECT * FROM production_attempt WHERE id=?", (entry["attempt_id"],))
            asset = await _one(db, "SELECT * FROM production_asset WHERE id=?", (asset_id,))
            if not current or not attempt or not asset:
                raise RuntimeError("Adoption target disappeared.")
            if current["output_asset_id"] not in (None, asset_id):
                return "SKIP_SLOT_TAKEN", "This slot already points at different media."
            now = crud._now()
            metadata = json.loads(asset["metadata"] or "{}")
            metadata.update(probe)
            metadata.update(download_status="COMPLETED", download_error=None,
                            recovery_import={"source": Path(entry["source"]).name,
                                             "sha256": entry["sha256"],
                                             "operation_id": entry["operation_id"],
                                             "media_id": entry["media_id"],
                                             "imported_at": now})
            await _update(db, "production_asset", asset_id, status="COMPLETED",
                          flow_media_id=entry["media_id"] or asset.get("flow_media_id"),
                          local_path=str(target), metadata=json.dumps(metadata))
            if attempt["request_id"]:
                # The recovered render has no live Flow URL. A local asset URL is
                # what the application reports for a locally complete asset.
                existing = await _one(db, "SELECT request_id FROM request WHERE id=?",
                                      (attempt["request_id"],))
                await _update(db, "request", attempt["request_id"], status="COMPLETED",
                              media_id=entry["media_id"] or asset.get("flow_media_id"),
                              request_id=(entry["operation_id"]
                                          or (existing and existing["request_id"]) or None),
                              output_url=f"/api/production/assets/{asset_id}/file",
                              verification_started_at=None, error_message=None)
            await _update(db, "production_attempt", entry["attempt_id"], status="COMPLETED",
                          output_asset_id=asset_id,
                          external_operation_id=entry["operation_id"] or attempt.get("external_operation_id"),
                          canonical_at=attempt["canonical_at"] or now,
                          superseded_by_attempt_id=None, error=None)
            await _update(db, "production_clip", clip_id, output_asset_id=asset_id,
                          current_request_id=attempt["request_id"], status="COMPLETED", error=None)
            await _retire_siblings(db, current, entry["attempt_id"])
        logger.info("Recovery import adopted %s clip %s", entry["job_name"], entry["clip_position"])
        return ADOPTED, str(target)


async def hold_missing_slot(clip_id, reason):
    """Retire a queued retry for a slot whose render cannot be recovered.

    The operation was already submitted, so letting the queued retry run would
    spend a second render on an unknown outcome. Fail closed instead; the
    operator keeps the explicit ``POST /jobs/{id}/clips/{position}/retry`` path.
    """
    from agent.db import schema
    async with schema._db_lock:
        db = await schema.get_db()
        clip = await _one(db, "SELECT * FROM production_clip WHERE id=?", (clip_id,))
    if not clip:
        return "SKIP_NO_CLIP"
    async with transaction() as db:
        clip = await _one(db, "SELECT * FROM production_clip WHERE id=?", (clip_id,))
        if not clip or clip["status"] == "COMPLETED":
            return "SKIP_SLOT_SETTLED"
        attempts = await db.execute(
            "SELECT id FROM production_attempt WHERE clip_id=? AND canonical_at IS NULL "
            "AND superseded_by_attempt_id IS NULL AND status IN ('PENDING','PROCESSING')",
            (clip_id,))
        winner = await _one(db, "SELECT id FROM production_attempt WHERE clip_id=? AND status='FAILED' "
                                "ORDER BY attempt_number LIMIT 1", (clip_id,))
        for row in await attempts.fetchall():
            await _update(db, "production_attempt", row["id"],
                          superseded_by_attempt_id=(winner["id"] if winner else None), error=RETIRED)
        await _update(db, "production_clip", clip_id, status="PENDING", error=reason)
    return "HELD"


async def _job_completion(job_id):
    """Let the existing reconciler decide readiness; report what it settled on."""
    from agent.db import schema
    async with schema._db_lock:
        db = await schema.get_db()
        row = await _one(db, "SELECT status,boundary_state FROM production_job WHERE id=?", (job_id,))
    return row


async def _selected_local_asset(db, entry, batch_id):
    """Read-only guard; no adoption or generation history writes in this lane."""
    return await _one(db, '''SELECT s.*, c.position AS clip_position,
        c.current_request_id, a.id AS attempt_id, a.canonical_at,
        a.external_operation_id, r.request_id AS operation_id
        FROM production_asset s
        JOIN production_clip c ON c.id=s.clip_id AND c.job_id=s.job_id
        JOIN production_job j ON j.id=c.job_id
        JOIN production_input_batch_item i ON i.job_id=j.id
        JOIN production_attempt a ON a.clip_id=c.id AND a.job_id=j.id
            AND a.output_asset_id=s.id AND a.request_id=c.current_request_id
        JOIN request r ON r.id=a.request_id
        WHERE i.input_batch_id=? AND j.id=? AND c.id=? AND s.id=?
            AND c.position=? AND s.kind='CLIP'
            AND j.archived_at IS NULL AND j.review_mode='PHASED'
            AND c.status='COMPLETED' AND c.output_asset_id=s.id
            AND s.status='COMPLETED' AND s.flow_media_id=?
            AND a.stage='GENERATING_CLIPS' AND a.status='COMPLETED'
            AND a.canonical_at IS NOT NULL AND a.superseded_by_attempt_id IS NULL
            AND r.status='COMPLETED' AND r.media_id=s.flow_media_id''',
        (batch_id, entry['job_id'], entry['clip_id'], entry['asset_id'],
         entry['clip_position'], entry['media_id']))


async def localize_selected(row, source_dir, *, batch_id, execute=False):
    """Opt-in local-only recovery. Existing canonical files are never replaced.

    A matching file present at entry is replayable after a failed DB commit.
    A file arriving later is a conflict, even if its bytes happen to match.
    """
    from agent.db import schema
    try:
        entry = _normalize(row)
        for value in (batch_id, entry['job_id'], entry['clip_id'],
                      entry['asset_id'], entry['media_id']):
            if str(UUID(value)) != value:
                raise ValueError('Canonical full UUID required.')
        entry['clip_position'] = int(row['clip_position'])
        if (entry['clip_position'] <= 0 or entry['size'] <= 0
                or len(entry['sha256'] or '') != 64):
            raise ValueError('Size, position and SHA-256 are required.')
        int(entry['sha256'], 16)
    except (TypeError, ValueError, KeyError, AttributeError):
        return 'SKIP_INVALID_LOCALIZE_ROW', 'Full ownership IDs, size and SHA-256 required.'
    source_dir = Path(source_dir).resolve()
    source = (source_dir / entry['filename']).resolve()
    if source.parent != source_dir:
        return 'SKIP_SOURCE_PATH', str(source)
    part = None
    published = False
    verified_existing = False
    target = None
    try:
        async with (writer(entry['job_id']) if execute else nullcontext(True)) as held:
            if not held:
                return 'SKIP_JOB_BUSY', 'Job is fenced, absent or unavailable.'
            async with schema._db_lock:
                db = await schema.get_db()
                before = await _selected_local_asset(db, entry, batch_id)
            if not before or (entry['operation_id'] and entry['operation_id'] not in
                              (before['operation_id'], before['external_operation_id'])):
                return 'SKIP_NOT_SELECTED_COMPLETED', 'Ownership or canonical selection mismatch.'
            problem = _source_problem(source, entry)
            if problem:
                return problem, str(source)
            target = (assets.job_dir(entry['job_id']) / 'clips' /
                      f"{entry['clip_position']:03d}-{entry['asset_id']}.mp4")
            assets.confined(entry['job_id'], target)
            if before['local_path'] and Path(before['local_path']) != target:
                return 'SKIP_LOCAL_PATH_CONFLICT', before['local_path']
            # Ceiling: regular local files only. Unsupported hard links fail closed;
            # add a platform-specific no-replace primitive if another filesystem is needed.
            existing = os.path.lexists(target)
            if existing and (target.is_symlink() or _source_problem(target, entry)):
                return 'SKIP_TARGET_CONFLICT', str(target)
            verified_existing = existing
            await assets.blocking(assets.probe, source)
            if not execute:
                return 'LOCALIZE_PLANNED', str(target)
            if not existing:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.localize-',
                                                 suffix='.mp4', delete=False) as out:
                    part = Path(out.name)
                    with source.open('rb') as inp:
                        shutil.copyfileobj(inp, out)
                    out.flush()
                    os.fsync(out.fileno())
                if _source_problem(part, entry):
                    return 'SKIP_SOURCE_CHANGED', str(source)
                await assets.blocking(assets.probe, part)
            async with transaction() as db:
                current = await _selected_local_asset(db, entry, batch_id)
                # Reconciliation may touch updated_at without changing ownership or content.
                # Compare every business field, including local_path and metadata; write
                # metadata from this transaction's authoritative row, never the snapshot.
                if (not current or any(current[k] != before[k] for k in before if k != 'updated_at')
                        or await fenced(db, 'JOB', entry['job_id'])):
                    return 'SKIP_SELECTION_CHANGED', str(target)
                if not existing:
                    # Atomic create-if-absent on Windows/NTFS and POSIX. No replace fallback.
                    try:
                        os.link(part, target)
                    except FileExistsError:
                        return 'SKIP_TARGET_CONFLICT', str(target)
                    published = True
                if target.is_symlink() or _source_problem(target, entry):
                    raise RuntimeError('Canonical file verification failed; metadata not updated.')
                metadata = json.loads(current['metadata'] or '{}')
                metadata.update(download_status='COMPLETED', download_error=None)
                encoded = json.dumps(metadata)
                if current['local_path'] != str(target) or metadata != json.loads(current['metadata'] or '{}'):
                    # Intentionally bypass _update: even asset.updated_at stays unchanged.
                    await db.execute('UPDATE production_asset SET local_path=?,metadata=? WHERE id=?',
                                     (str(target), encoded, entry['asset_id']))
            return ('LOCALIZED' if published else 'LOCALIZE_RECONCILED'), str(target)
    except Exception as exc:
        verdict = ('ERROR_PUBLISHED_METADATA_PENDING' if published or verified_existing
                   else 'ERROR_LOCALIZE')
        return verdict, f'{target}: {type(exc).__name__}: {exc}'
    finally:
        if part is not None:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                logger.warning('Localize temporary file cleanup failed: %s', part)


async def run(manifest_path, source_dir, *, execute=False, batch_id=None, hold_clips=()):
    """Validate (and optionally adopt) a recovery manifest for one batch."""
    manifest = load_manifest(manifest_path)
    plan = await build_plan(manifest, source_dir, batch_id=batch_id)
    report = {"manifest": str(manifest_path), "execute": bool(execute),
              "batch_id": str(batch_id) if batch_id else None,
              "rows": [{k: v for k, v in e.items() if k != "probe"} for e in plan],
              "planned": [], "adopted": [], "skipped": [], "errors": []}
    for entry in plan:
        if entry["verdict"] != ADOPTED:
            report["skipped"].append(entry)
            continue
        if not execute:
            report["planned"].append(entry)  # dry run: nothing is written
            continue
        try:
            verdict, detail = await adopt(entry)
        except Exception as exc:  # fail closed per row; other rows still proceed
            logger.exception("Recovery import failed for clip %s", entry["clip_id"])
            report["errors"].append({**entry, "error": f"{type(exc).__name__}: {exc}"})
            continue
        entry["result"] = detail
        (report["adopted"] if verdict == ADOPTED else report["skipped"]).append(
            {**entry, "verdict": verdict})
    if execute and hold_clips:
        report["held"] = []
        for clip_id, reason in hold_clips:
            verdict = await hold_missing_slot(clip_id, reason)
            report["held"].append({"clip": clip_id, "verdict": verdict})
    if execute:
        job_ids = {e["job_id"] for e in report["adopted"] if e.get("job_id")}
        report["jobs"] = {jid: await _job_completion(jid) for jid in sorted(job_ids)}
    return report


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Adopt recovered Flow clip renders.")
    parser.add_argument("manifest")
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--batch-id", default=None)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--localize-selected", action="store_true",
                        help="Only localize already selected COMPLETED assets; preserve generation history")
    parser.add_argument("--hold-clip", action="append", default=[],
                        help="clip_id=reason: retire a queued retry for an unrecoverable slot")
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    if args.localize_selected and (not args.batch_id or args.hold_clip):
        parser.error('--localize-selected requires --batch-id and forbids --hold-clip')
    holds = []
    for item in args.hold_clip:
        clip_id, _, reason = item.partition("=")
        holds.append((clip_id, reason or "Recovery source unavailable; outcome held for review."))

    async def _main():
        try:
            if args.localize_selected:
                return [dict(clip_id=row.get('clip_id'), verdict=result[0], detail=result[1])
                        for row in load_manifest(args.manifest)
                        for result in [await localize_selected(
                            row, args.source_dir, batch_id=args.batch_id, execute=args.execute)]]
            return await run(args.manifest, args.source_dir, execute=args.execute,
                             batch_id=args.batch_id, hold_clips=holds)
        finally:
            from agent.db import schema
            await schema.close_db()

    report = asyncio.run(_main())
    text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
