"""Task 11C/11E non-destructive storage inventory, dry-run, and operator service."""
from __future__ import annotations

from datetime import datetime, timezone

from agent.db import production_cleanup as repository, schema


def _grouped(items: list[dict], key) -> dict:
    grouped: dict[str, dict] = {}
    for item in items:
        label = key(item)
        bucket = grouped.setdefault(label, {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += item.get("observed_size") or 0
    return {name: grouped[name] for name in sorted(grouped)}


def _totals(items: list[dict]) -> dict:
    by_decision = {
        decision: {
            "count": sum(item["decision"] == decision for item in items),
            "bytes": sum((item.get("observed_size") or 0) for item in items if item["decision"] == decision),
        }
        for decision in repository.DECISIONS
    }
    return {
        "total_count": len(items),
        "total_bytes": sum(item.get("observed_size") or 0 for item in items),
        "by_decision": by_decision,
        "by_owner_type": _grouped(items, lambda item: item["owner_type"]),
        "by_reason": _grouped(items, lambda item: item["reason_code"]),
        "by_candidate_class": _grouped(
            items, lambda item: item["source_evidence"].get("candidate_class") or "NOT_A_CLEANUP_CANDIDATE"),
    }


def _candidate_class(item: dict) -> str | None:
    value = (item.get("source_evidence") or {}).get("candidate_class")
    return value if isinstance(value, str) else None


def _age_days(item: dict) -> float | None:
    observed = item.get("observed_mtime_ns")
    if not observed:
        return None
    return round(max(0.0, (datetime.now(timezone.utc).timestamp() - observed / 1_000_000_000) / 86400), 2)


def _public_item(item: dict) -> dict:
    """Expose only owner-confined labels and classifier evidence, never host paths."""
    allowed = (
        "id", "run_id", "position", "owner_type", "owner_id", "record_type", "record_id",
        "relative_path", "expected_root", "reason_code", "decision", "observed_size",
        "observed_sha256", "observed_mtime_ns", "source_updated_at", "source_evidence",
        "result_status", "actual_reclaimed_bytes", "error_code", "error", "created_at", "updated_at",
    )
    result = {key: item.get(key) for key in allowed if key in item}
    result["candidate_class"] = _candidate_class(item)
    result["age_days"] = _age_days(item)
    return result


def _public_run(run: dict, *, include_items: bool = True) -> dict:
    result = {key: value for key, value in run.items() if key not in {
        "claim_token", "claim_expires_at", "confirmation_evidence", "items"
    }}
    if run.get('policy_snapshot', {}).get('policy_id') in ('completed-intermediates-execution-v1','unified-job-cleanup-v1','unified-job-cleanup-v2','phased-video-reset-v1'):
        result['can_resume'] = run['lifecycle'] == 'EXECUTING' and (not run.get('claim_expires_at') or run['claim_expires_at'] <= repository._now())
    items = run.get("items", [])
    result["totals"] = _totals(items)
    if include_items:
        result["items"] = [_public_item(item) for item in items]
    return result


async def storage_summary() -> dict:
    db = await schema.get_db()
    snapshot = await repository.policy_snapshot(db)
    items = await repository.inventory(db, snapshot)
    return {"policy": snapshot, **_totals(items)}


async def storage_candidates(*, decision: str | None = None, owner_type: str | None = None,
                             reason_code: str | None = None, candidate_class: str | None = None,
                             limit: int = 50, offset: int = 0) -> dict:
    db = await schema.get_db()
    snapshot = await repository.policy_snapshot(db)
    items = await repository.inventory(db, snapshot)
    if decision:
        items = [item for item in items if item["decision"] == decision]
    if owner_type:
        items = [item for item in items if item["owner_type"] == owner_type]
    if reason_code:
        items = [item for item in items if item["reason_code"] == reason_code]
    if candidate_class:
        items = [item for item in items if _candidate_class(item) == candidate_class]
    total = len(items)
    return {
        "policy": snapshot, "total": total, "limit": limit, "offset": offset,
        "items": [_public_item(item) for item in items[offset:offset + limit]],
    }


async def create_dry_run(*, idempotency_key: str, policy_id: str, overrides: dict | None):
    run, created = await repository.create_run(
        idempotency_key=idempotency_key, policy_id=policy_id, overrides=overrides,
    )
    return _public_run(run), created


async def list_dry_runs(*, limit: int = 50, offset: int = 0) -> dict:
    runs, total = await repository.list_runs(limit=limit, offset=offset)
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [_public_run(run, include_items=False) for run in runs],
    }


async def get_dry_run(cleanup_run_id: str) -> dict | None:
    run = await repository.get_run(cleanup_run_id)
    return _public_run(run) if run else None
