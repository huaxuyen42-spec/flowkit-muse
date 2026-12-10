"""Process-local permission for the opt-in manual image acceptance session."""
import os


ENABLED = os.environ.get('FLOWKIT_MANUAL_IMAGE_ACCEPTANCE', '0') == '1'
_grants: dict[str, str] = {}


def reset_session():
    _grants.clear()


def grant(request_id, attempt_id):
    """Called only after an explicitly accepted manual retry commits."""
    if ENABLED:
        _grants[request_id] = attempt_id


async def allowed(db, request, *, consume=False):
    if not ENABLED:
        return True
    attempt_id = _grants.get(request['id'])
    if not attempt_id or request.get('type') != 'REGENERATE_IMAGE':
        return False
    row = await (await db.execute('''SELECT a.id FROM production_attempt a
        JOIN request r ON r.id=a.request_id JOIN production_job j ON j.id=a.job_id
        WHERE a.id=? AND r.id=? AND r.type='REGENERATE_IMAGE'
          AND r.status IN ('PENDING','PROCESSING') AND a.stage='GENERATING_IMAGE'
          AND a.clip_id IS NULL AND a.auto_retry=0 AND j.review_mode='PHASED'
          AND a.superseded_by_attempt_id IS NULL AND a.canonical_at IS NULL
          AND a.stalled_at IS NULL''', (attempt_id, request['id']))).fetchone()
    if row is None:
        return False
    if consume:
        # Remove before the external call: an uncertain send never earns another send.
        return _grants.pop(request['id'], None) == attempt_id
    return True


def require_vids_disabled():
    if ENABLED:
        raise RuntimeError('Google Vids dispatch is disabled in manual image acceptance mode.')
