"""Fail-closed resend eligibility (§2): a part may only be sent again when its
complete history proves it was never sent or was definitively rejected by Google.
No live Flow, no external calls."""
import pytest

from agent.services import production_eligibility as eligibility


def attempt(number=1, dispatched=False, **extra):
    return {"id": f"a{number}", "attempt_number": number,
            "dispatched_at": "2026-01-01T00:00:00Z" if dispatched else None, **extra}


def request(status="FAILED", message=None, operation=None, media=None, url=None):
    return {"status": status, "error_message": message, "request_id": operation,
            "media_id": media, "output_url": url}


def test_never_claimed_is_unsent():
    kind, reason = eligibility.classify(attempt(dispatched=False), request(status="PENDING"), [])
    assert kind == eligibility.UNSENT and reason is None


def test_claimed_processing_is_in_flight_not_unsent():
    # A PROCESSING row means the worker holds the claim: never replaceable.
    kind, _ = eligibility.classify(attempt(dispatched=False), request(status="PROCESSING"), [])
    assert kind == eligibility.UNRESOLVED


def test_claimed_without_operation_is_unresolved():
    kind, _ = eligibility.classify(attempt(dispatched=True), request(status="PROCESSING"), [])
    assert kind == eligibility.UNRESOLVED


@pytest.mark.parametrize("message", [
    "PRODUCTION_QUOTA_REJECTED: PUBLIC_ERROR_USER_QUOTA_REACHED — hết quota",
    "PUBLIC_ERROR_USER_QUOTA_REACHED",
    "PRODUCTION_REJECTED: Flow rejected or failed the production generation.",
    "PUBLIC_ERROR_UNSAFE_GENERATION was returned by Flow",
    "NO_FLOW_TAB: no tab",
])
def test_named_rejection_is_rejected(message):
    kind, reason = eligibility.classify(attempt(dispatched=True), request(message=message), [])
    assert kind == eligibility.REJECTED and reason is None


@pytest.mark.parametrize("message", [
    "PRODUCTION_OUTCOME_UNKNOWN",
    "PRODUCTION_POLL_WAIT",
    "PRODUCTION_VERIFYING",
    "PRODUCTION_CONNECTION_WAIT",
])
def test_hold_markers_are_unresolved(message):
    kind, _ = eligibility.classify(attempt(dispatched=True), request(message=message), [])
    assert kind == eligibility.UNRESOLVED


@pytest.mark.parametrize("row", [
    {"classification": "FAILED", "rpc_error_code": 8},
    {"classification": "FAILED", "operation_id": "20000000-0000-4000-8000-000000000001"},
    {"classification": "HTTP_RECEIPT_ONLY", "http_status": 500},
    {"classification": "UNKNOWN"},
])
def test_transport_evidence_never_proves_absence(row):
    kind, _ = eligibility.classify(
        attempt(dispatched=True),
        request(message="Operation failed", operation="20000000-0000-4000-8000-000000000001"),
        [row])
    assert kind == eligibility.UNRESOLVED


def test_terminal_operation_failure_without_media_is_rejected():
    rows = [{"classification": "MEDIA_GENERATION_STATUS_FAILED",
             "operation_id": "20000000-0000-4000-8000-000000000001"}]
    kind, _ = eligibility.classify(attempt(dispatched=True), request(status="FAILED"), rows)
    assert kind == eligibility.REJECTED


def test_terminal_operation_failure_with_media_is_not_rejected():
    rows = [{"classification": "MEDIA_GENERATION_STATUS_FAILED",
             "operation_id": "20000000-0000-4000-8000-000000000001", "media_id": "m"}]
    kind, _ = eligibility.classify(attempt(dispatched=True), request(status="FAILED"), rows)
    assert kind == eligibility.UNRESOLVED


def test_quota_code_without_named_message_is_not_quota():
    # rpc_error_code 8 alone (or an unclassified 500) proves nothing.
    kind, _ = eligibility.classify(attempt(dispatched=True), request(message="500"), [
        {"classification": "FAILED", "rpc_error_code": 8}])
    assert kind == eligibility.UNRESOLVED


def test_completed_request_requires_media():
    assert eligibility.classify(attempt(), request(status="COMPLETED", media="m",
                                                  url="https://example.com/v"), [])[0] == eligibility.COMPLETED
    assert eligibility.classify(attempt(), request(status="COMPLETED"), [])[0] == eligibility.UNRESOLVED


def test_old_unresolved_blocks_even_when_a_later_attempt_reports_quota():
    items = [
        dict(kind=eligibility.UNRESOLVED, reason="cũ", attempt=attempt(1)),
        dict(kind=eligibility.REJECTED, reason=None, attempt=attempt(2)),
    ]
    allowed, reason = eligibility._verdict(items, completed_reason="x")
    assert not allowed and "#1" in reason


def test_rejected_history_is_eligible():
    items = [dict(kind=eligibility.REJECTED, reason=None, attempt=attempt(1, dispatched=True))]
    assert eligibility._verdict(items, completed_reason="x") == (True, None)


def test_completed_history_is_not_re_sent():
    items = [dict(kind=eligibility.COMPLETED, reason=None, attempt=attempt(1))]
    allowed, reason = eligibility._verdict(items, completed_reason="đã có kết quả")
    assert not allowed and reason == "đã có kết quả"


QUOTA_RECEIPT = [
    {"event": "worker_start", "classification": "WORKER_ENTERED", "application_error_codes": []},
    {"event": "rpc_start", "rpc": "eb1hJf", "classification": "RPC_CALL_STARTED",
     "application_error_codes": []},
    {"event": "rpc_result", "rpc": "eb1hJf", "http_status": 200,
     "classification": "RPC_APPLICATION_ERROR",
     "application_error_codes": ["PUBLIC_ERROR_USER_QUOTA_REACHED"]},
    {"event": "submit_classification", "classification": "ADAPTER_ERROR",
     "application_error_codes": ["PUBLIC_ERROR_USER_QUOTA_REACHED"]},
    {"event": "worker_result", "classification": "OUTCOME_UNKNOWN",
     "application_error_codes": ["PRODUCTION_OUTCOME_UNKNOWN"]},
]


def test_clean_quota_receipt_overrides_generic_hold_marker():
    # The request message is rewritten to PRODUCTION_OUTCOME_UNKNOWN after the
    # worker exits; the request's own receipt still proves Google rejected it.
    kind, reason = eligibility.classify(
        attempt(dispatched=True), request(message="PRODUCTION_OUTCOME_UNKNOWN"), QUOTA_RECEIPT)
    assert kind == eligibility.REJECTED and reason is None


def test_quota_receipt_after_transport_error_stays_unresolved():
    rows = [
        {"event": "rpc_start", "rpc": "eb1hJf", "classification": "RPC_CALL_STARTED"},
        {"event": "rpc_result", "rpc": "eb1hJf", "http_status": 502,
         "classification": "TRANSPORT_ERROR"},
        {"event": "submit_classification", "classification": "ADAPTER_ERROR"},
        *QUOTA_RECEIPT,
    ]
    kind, _ = eligibility.classify(
        attempt(dispatched=True), request(message="PRODUCTION_OUTCOME_UNKNOWN"), rows)
    assert kind == eligibility.UNRESOLVED


def test_quota_receipt_with_operation_stays_unresolved():
    kind, _ = eligibility.classify(
        attempt(dispatched=True),
        request(message="PRODUCTION_OUTCOME_UNKNOWN",
                operation="20000000-0000-4000-8000-000000000001"),
        QUOTA_RECEIPT)
    assert kind == eligibility.UNRESOLVED


async def test_video_regenerate_blocks_old_unknown_then_quota(monkeypatch):
    """Manual video regenerate uses the same fail-closed history: a later quota
    rejection never unlocks a slot whose earlier attempt is unproven."""
    import aiosqlite
    from agent.db import production_phased_video, production_retarget

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("""CREATE TABLE request (
        id TEXT PRIMARY KEY, status TEXT, error_message TEXT, request_id TEXT,
        media_id TEXT, output_url TEXT)""")
    await db.execute("INSERT INTO request VALUES (?,?,?,?,?,?)",
                     ("old", "FAILED", "PRODUCTION_OUTCOME_UNKNOWN", None, None, None))
    await db.execute("INSERT INTO request VALUES (?,?,?,?,?,?)",
                     ("new", "FAILED",
                      "PRODUCTION_QUOTA_REJECTED: PUBLIC_ERROR_USER_QUOTA_REACHED", None, None, None))
    await db.commit()

    async def fake_media(db, job, source):
        return {"media_id": "media-1"}

    monkeypatch.setattr(production_retarget, "target_media", fake_media)
    job = {
        "id": "job-1", "flowkit_project_id": "project-1", "review_mode": "PHASED",
        "execution_target": "CLIPS", "archived_at": None,
        "approved_image_asset_id": "image-1",
        "assets": [{"id": "image-1", "status": "COMPLETED"}],
        "attempts": [
            {"id": "a1", "stage": "GENERATING_CLIPS", "clip_id": "clip-1",
             "request_id": "old", "attempt_number": 1, "status": "FAILED"},
            {"id": "a2", "stage": "GENERATING_CLIPS", "clip_id": "clip-1",
             "request_id": "new", "attempt_number": 2, "status": "FAILED"},
        ],
    }
    clip = {"id": "clip-1", "current_request_id": "new", "flowkit_scene_id": "scene-1"}
    versions = [{"_attempt": {"request_id": "new"}, "_request": {"id": "new", "status": "FAILED"},
                 "asset_id": "asset-new"}]
    try:
        state = await production_phased_video._regeneration_state(db, job, clip, versions)
    finally:
        await db.close()
    assert state["allowed"] is False
    assert "#1" in state["reason"] and "chưa được xác định" in state["reason"]
