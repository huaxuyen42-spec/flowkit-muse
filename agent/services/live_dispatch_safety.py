"""Opt-in, fail-closed dispatch ledger for the pinned DEV acceptance runtime only."""
import hashlib
import json
import os
import stat
import aiosqlite
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from uuid import UUID, uuid4

from agent import config
from agent.db import schema
from agent.db.production_workflow import transaction
from agent.services import flow_batch as fb
from agent.services.flow_target import staging_explicit_tab_enabled, target_json, target_value, target_scope

ENABLED = os.environ.get('FLOWKIT_DEV_LIVE_DISPATCH_SAFETY', '0') == '1'
def _pinned(name):
    # No default: an unset or relative pin denies instead of guessing a location.
    value = os.environ.get(name, '')
    return Path(value) if value and os.path.isabs(value) else None


WORKSPACE = _pinned('FLOWKIT_DEV_WORKSPACE')
CANDIDATE_EXTENSION = _pinned('FLOWKIT_DEV_CANDIDATE_EXTENSION')
VALIDATION_EXTENSION = _pinned('FLOWKIT_DEV_VALIDATION_EXTENSION')
VALIDATION_HASHES = {
    'background.js': '00f3248b0ee9f44e3291d96c3b89edb605fe21ca9529086d1e9e696a6fbf11e0',
    'content.js': '054d6083b192ef2088a0f593ac9420596c6506464be3d93c329adccd9f9de984',
    'endpoints.js': '1670e0aac1b422fdad461167a6e16a83a8600a98de048687e7150ff24072dcd8',
    'hijack_bypass.js': 'e26a81fc82d068bebc83719ab07e6cb11eab58af0eaf19624ec96ae90545dde8',
    'injected.js': '01ebaf3bc101f7f603bb091d7d84e34cf17d2c14ba5b61307d6ca2068fe0f285',
    'manifest.json': '41e38aeab4cb69d00404386879158055db0714e9ed2dd5c24ed0e7a4a586908d',
    'popup.html': '6f97755a00d52da8299a17aa59576de16df981773d88f8a2bc75c7f42194f1a6',
    'popup.js': 'd2e7b779d91dfa2afeea33974b90620391d65f0d657c87763d3134ae4fe4ab3c',
    'recaptcha__en.js': '1f4d7a157967738d7ca86a548e4f8e951f9309d7dcc7e5f5ca9210a3f75033ba',
    'recaptcha_enterprise.js': '4877f24a1c24b1877e0ed767ce3137e5e50bbd55b592d7a32545137b6075b1f7',
    'rules.json': 'fbde1d7bbf1827bc42f7bacb314c085afc0b95bb3e3ef77156156b0df8f7f6a7',
    'side_panel.html': 'd4a0e10e0c30620fd7606a7c02c72e5e5dc0e8fe531665ec2034d191316a93de',
    'side_panel.js': '34c3a1c0d1cdc6767241275541800a2cf32b53f2f2393bcd00a940ecdcd2c255',
}
SESSION = str(uuid4())
_request = ContextVar('dev_live_dispatch_request', default=None)
_reference = ContextVar('dev_live_reference_attempt', default=None)
_preparing = ContextVar('dev_live_preparing', default=False)
_operator_request = ContextVar('dev_live_omni12_operator_request', default=None)

DDL = '''
CREATE TABLE IF NOT EXISTS dev_live_session (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), session TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dev_live_scope (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), batch_id TEXT NOT NULL,
    jobs TEXT NOT NULL, target TEXT NOT NULL,
    image_limit INTEGER NOT NULL CHECK(image_limit=2), video_limit INTEGER NOT NULL CHECK(video_limit=2)
);
CREATE TABLE IF NOT EXISTS dev_live_dispatch (
    request_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL, job_id TEXT NOT NULL, stage TEXT NOT NULL, clip_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('IMAGE','VIDEO')),
    approval_id TEXT NOT NULL UNIQUE, approved_by TEXT NOT NULL, approval_note TEXT NOT NULL,
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, session TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('APPROVED','UNKNOWN','ACKNOWLEDGED','RESOLVED')),
    spent_at TEXT, wire_id TEXT UNIQUE, payload_sha256 TEXT, operation_id TEXT, media_id TEXT
);
CREATE TABLE IF NOT EXISTS dev_live_prepare (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), batch_id TEXT,
    active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS dev_live_reference (
    attempt_id TEXT PRIMARY KEY, action TEXT NOT NULL, sha256 TEXT NOT NULL,
    approved_by TEXT, approval_note TEXT, session TEXT, spent_at TEXT,
    wire_id TEXT UNIQUE, state TEXT NOT NULL CHECK(state IN ('WAITING','APPROVED','UNKNOWN','RESOLVED'))
);
'''


class Denied(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Denied('DEV_LIVE_DISPATCH_DENIED: ' + reason)


def product_limit():
    mode = os.environ.get('FLOWKIT_DEV_OMNI12_E2E', '0')
    batch4 = os.environ.get('FLOWKIT_DEV_OMNI12_BATCH4', '0')
    require(mode in ('0', '1'), 'invalid Omni E2E mode')
    require(batch4 in ('0', '1') and not (mode == batch4 == '1'), 'invalid Omni batch4 mode')
    if mode == '1' or batch4 == '1':
        runtime = 'omni12-batch4-dev' if batch4 == '1' else 'omni12-ui-copy-20261122T132559Z'
        require(ENABLED and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1'
                and os.environ.get('FLOWKIT_BLOCK_VIDEO_SUBMIT') == '1'
                and WORKSPACE is not None
                and os.environ.get('FLOW_AGENT_DIR') == str(WORKSPACE / '.local-runtime' / runtime / 'data'),
                'Omni operator isolation')
        return 4 if batch4 == '1' else 1
    return 2


def operator_render_active():
    return bool(_operator_request.get() and product_limit() in (1, 4))


@contextmanager
def operator_request(rid):
    require(product_limit() in (1, 4), 'Omni operator lane required')
    isolation()
    token = _operator_request.set(rid)
    try:
        yield
    finally:
        _operator_request.reset(token)


def ui_plan_write_allowed(method, path):
    """Allow local input plans and no-media drafts in the approved disposable UI runtime."""
    import re
    e2e_action = (method == 'POST' and path == '/api/dev-live/omni12/action'
                  and os.environ.get('FLOWKIT_DEV_OMNI12_E2E') == '1')
    if os.environ.get('FLOWKIT_DEV_OMNI12_BATCH4') == '1':
        if method != 'POST' or path != '/api/dev-live/omni12/action':
            return False
        require(product_limit() == 4 and isolation() == WORKSPACE / '.local-runtime/omni12-batch4-dev/data',
                'batch4 operator runtime')
        return True
    if os.environ.get('FLOWKIT_DEV_UI_PLAN_SAVE') != '1' and not e2e_action:
        return False
    base = '/api/production/input-batches'
    uuid = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
    if not (e2e_action or (method == 'POST' and path == base)
            or (method == 'PATCH' and re.fullmatch(base + '/' + uuid, path))
            or (method == 'POST' and re.fullmatch(base + '/' + uuid + '/(?:ref-a|materialize)', path))):
        return False
    require(ENABLED and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1'
            and os.environ.get('FLOWKIT_BLOCK_VIDEO_SUBMIT') == '1', 'UI plan save safety')
    require(isolation() == WORKSPACE / '.local-runtime/omni12-ui-copy-20261122T132559Z/data',
            'UI plan save runtime')
    if e2e_action:
        require(product_limit() == 1, 'single-product E2E required')
    return True


def isolation():
    """Validate before opening a database or emitting any Extension command."""
    variant = os.environ.get('FLOWKIT_DEV_LIVE_PAGE_RECAPTCHA_ONLY', '0')
    require(variant in ('0', '1'), 'invalid page-reCAPTCHA-only mode')
    if variant == '1':
        require(ENABLED and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1',
                'page-reCAPTCHA-only requires worker-free live safety')
    selector = os.environ.get('FLOWKIT_DEV_LIVE_EXTENSION_PACKAGE')
    if selector is not None:
        require(selector in {str(p) for p in (CANDIDATE_EXTENSION, VALIDATION_EXTENSION) if p is not None},
                'invalid Extension package selector')
        require(ENABLED and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1' and variant == '1',
                'candidate package requires worker-free live safety and variant')
    root = Path(__file__).resolve().parents[2]
    require(WORKSPACE is not None and root == WORKSPACE, 'workspace')
    runtimes = (root / '.local-runtime' / 'prompt-mapping-live-3b',
                root / '.local-runtime' / 'omni12-ui-copy-20261122T132559Z',
                root / '.local-runtime' / 'omni12-batch4-dev')
    runtime = next((path for path in runtimes
                    if os.environ.get('FLOW_AGENT_DIR') == str(path / 'data')), None)
    require(runtime is not None, 'FLOW_AGENT_DIR')
    product_limit()
    if runtime == runtimes[2]:
        require(os.environ.get('FLOWKIT_DEV_OMNI12_BATCH4') == '1', 'batch4 opt-in required')
    if runtime in runtimes[1:]:
        require(ENABLED and os.environ.get('FLOWKIT_DEV_LIVE_WORKER_FREE') == '1'
                and os.environ.get('FLOWKIT_BLOCK_VIDEO_SUBMIT') == '1',
                'UI copy requires worker-free live safety and render brake')
    data = runtime / 'data'
    require(os.environ.get('FLOW_AGENT_DIR') == str(data), 'FLOW_AGENT_DIR')
    require(config.BASE_DIR == data and config.DB_PATH == data / 'flow_agent.db'
            and schema.DB_PATH == config.DB_PATH, 'database path')
    require(config.OUTPUT_DIR == data / 'output', 'output path')
    for path in (runtime, data, config.DB_PATH):
        for ancestor in (path, *path.parents):
            if ancestor.exists():
                attrs = getattr(ancestor.stat(), 'st_file_attributes', 0)
                require(not ancestor.is_symlink() and not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                        'linked runtime path')
        if path.is_file():
            require(path.stat().st_nlink == 1, 'hard-linked database')
    expected = {'API_HOST': '127.0.0.1', 'API_PORT': '18100',
                'WS_HOST': '127.0.0.1', 'WS_PORT': '19222',
                'MAX_CONCURRENT_REQUESTS': '1', 'GLA_RELOAD': '0', 'USE_BATCH_RPC': '1'}
    for key, value in expected.items():
        require(os.environ.get(key) == value, key)
        if hasattr(config, key):
            require(str(getattr(config, key)) == (str(True) if key == 'USE_BATCH_RPC' else value),
                    'loaded ' + key)
    require(not any(os.environ.get(key) for key in (
        'FLOW_PROD_EXPLICIT_TAB', 'FLOW_DEV_EXPLICIT_TAB',
        'FLOWKIT_MANUAL_IMAGE_ACCEPTANCE', 'FLOWKIT_MUSE_DEV')), 'conflicting mode')
    # Batch4 reuses the verified installed DEV package; it never rewrites or reloads it.
    package = (runtimes[1] if runtime == runtimes[2] else runtime) / 'extension' if selector is None else Path(selector)
    if selector is not None:
        require(package.is_dir(), 'missing candidate package')
        for path in (*package.parents, package, *package.rglob('*')):
            attrs = path.lstat()
            require(not path.is_symlink() and not getattr(attrs, 'st_file_attributes', 0)
                    & stat.FILE_ATTRIBUTE_REPARSE_POINT, 'linked candidate package')
            if path.is_file():
                require(attrs.st_nlink == 1, 'hard-linked candidate asset')
    text = (package / 'endpoints.js').read_text(encoding='utf-8').strip()
    expected_endpoints = {'ws': 'ws://127.0.0.1:19222', 'http': 'http://127.0.0.1:18100'}
    if os.environ.get('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB'):
        require(staging_explicit_tab_enabled(), 'staging explicit opt-in')
        expected_endpoints['phasedLiveExplicitTab'] = 'ACCOUNT_UNVERIFIED_ACCEPTED'
    require(text == 'globalThis.FLOW_ENDPOINTS = Object.freeze(' + json.dumps(expected_endpoints) + ');',
            'Extension endpoints')
    source = root / 'extension'
    source_files = {p.relative_to(source) for p in source.rglob('*') if p.is_file()}
    # Chrome writes only this compiled DNR cache when loading the unpacked package.
    generated = Path('_metadata/generated_indexed_rulesets/_ruleset1')
    require(source_files == {p.relative_to(package) for p in package.rglob('*')
                              if p.is_file() and p.relative_to(package) != generated},
             'Extension file set')
    if VALIDATION_EXTENSION is not None and selector == str(VALIDATION_EXTENSION):
        require({p.as_posix() for p in source_files} == set(VALIDATION_HASHES), 'validation file set')
        require(all(hashlib.sha256((package / name).read_bytes()).hexdigest() == digest
                    for name, digest in VALIDATION_HASHES.items()), 'validation package hash')
    for relative in source_files - {Path('endpoints.js'), Path('manifest.json')}:
        require((source / relative).read_bytes() == (package / relative).read_bytes(),
                'Extension source mismatch')
    original = json.loads((source / 'manifest.json').read_text(encoding='utf-8'))
    original['name'] = 'Flow Kit STAGING — 18100 / 19222'
    original['host_permissions'] = ['http://127.0.0.1:18100/*' if h == 'http://127.0.0.1:8100/*'
                                    else h for h in original['host_permissions']]
    if variant == '1':
        for entry in original.get('content_scripts', []):
            entry['js'] = [name for name in entry.get('js', [])
                           if name not in ('recaptcha_enterprise.js', 'recaptcha__en.js')]
    require(json.loads((package / 'manifest.json').read_text(encoding='utf-8')) == original,
            'Extension manifest')
    return data


async def checked_db(db):
    isolation()
    paths = await (await db.execute('PRAGMA database_list')).fetchall()
    require(next(Path(row[2]) for row in paths if row[1] == 'main') == config.DB_PATH, 'open database')


async def row(db, query, args=()):
    result = await (await db.execute(query, args)).fetchone()
    return dict(result) if result else None


async def scope_request(db, rid):
    scope = await row(db, 'SELECT * FROM dev_live_scope WHERE singleton=1')
    require(scope, 'no allowlist')
    members = await (await db.execute('SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?',
                                      (scope['batch_id'],))).fetchall()
    require(len(members) == product_limit() and {r[0] for r in members} == set(json.loads(scope['jobs'])), 'exact job membership')
    req = await row(db, '''SELECT r.*, a.id AS attempt_id, a.job_id, a.stage, a.clip_id,
        a.auto_retry, a.canonical_at, a.superseded_by_attempt_id, a.stalled_at,
        a.flow_target AS attempt_target, j.flow_target AS job_target,
        j.review_mode, j.video_prompt_mode, j.video_engine, i.input_batch_id
         FROM request r JOIN production_attempt a ON a.request_id=r.id
        JOIN production_job j ON j.id=a.job_id
        JOIN production_input_batch_item i ON i.job_id=j.id WHERE r.id=?''', (rid,))
    require(req and req['input_batch_id'] == scope['batch_id']
            and req['job_id'] in json.loads(scope['jobs']), 'batch/job/request')
    batch = await row(db, 'SELECT * FROM production_input_batch WHERE id=?', (scope['batch_id'],))
    require(batch and batch['review_mode'] == 'PHASED' and batch['video_prompt_mode'] == 'JSON', 'batch mode')
    require(req['review_mode'] == 'PHASED' and req['video_prompt_mode'] == 'JSON'
            and req['video_engine'] == 'FLOW' and not req['auto_retry'], 'workflow')
    kind = {'GENERATE_IMAGE': 'IMAGE', 'GENERATE_VIDEO': 'VIDEO'}.get(req['type'])
    require(kind and req['stage'] == ('GENERATING_IMAGE' if kind == 'IMAGE' else 'GENERATING_CLIPS'),
            'stage/type; retries and regeneration forbidden')
    if product_limit() in (1, 4):
        job = await row(db, 'SELECT video_model_key,orientation FROM production_job WHERE id=?', (req['job_id'],))
        require(job['video_model_key'] == fb.OMNI_INGREDIENTS_MODEL and job['orientation'] == 'VERTICAL', 'Omni E2E snapshot')
    require(not req['superseded_by_attempt_id'] and not req['stalled_at'], 'retired attempt')
    require(target_json(req['attempt_target']) == scope['target']
            and target_json(req['job_target']) == scope['target'], 'frozen binding')
    target = json.loads(scope['target'])
    require(req['project_id'] == target['project_id'] and target_value(target), 'project/tab binding')
    require(not config.FLOW_PROJECT_ID or config.FLOW_PROJECT_ID == target['project_id'], 'fallback project')
    if kind == 'VIDEO':
        clip = await row(db, 'SELECT * FROM production_clip WHERE id=? AND job_id=?',
                         (req['clip_id'], req['job_id']))
        require(clip and clip['current_request_id'] == rid, 'clip')
    else:
        require(req['clip_id'] is None, 'image clip')
    return scope, req, kind


async def refresh(db):
    # Only canonical completion releases the global slot. Errors/UNKNOWN never do.
    await db.execute('''UPDATE dev_live_dispatch SET state='RESOLVED'
        WHERE state='ACKNOWLEDGED' AND EXISTS (
          SELECT 1 FROM request r JOIN production_attempt a ON a.request_id=r.id
          WHERE r.id=dev_live_dispatch.request_id AND a.id=dev_live_dispatch.attempt_id
          AND r.status='COMPLETED' AND a.canonical_at IS NOT NULL
          AND r.media_id IS NOT NULL AND r.media_id<>''
          AND ((dev_live_dispatch.kind='VIDEO' AND r.request_id=dev_live_dispatch.operation_id)
            OR (dev_live_dispatch.kind='IMAGE' AND r.media_id=dev_live_dispatch.media_id)))''')


async def initial_only(db, req):
    attempts = await row(db, 'SELECT count(*) AS n FROM production_attempt WHERE job_id=? AND stage=?',
                          (req['job_id'], req['stage']))
    replacement = await replacement_for(db, req['id'])
    diagnostic = await diagnostic_for(db, req['id'])
    require(attempts['n'] == (2 if replacement or diagnostic else 1), 'only initial generation per job/stage')


async def replacement_for(db, rid=None):
    if product_limit() != 4:
        return None
    return await row(db, 'SELECT * FROM dev_live_video_replacement WHERE singleton=1'
                     + (' AND new_request_id=?' if rid else ''), (rid,) if rid else ())


async def dispatch_limit(db, scope, kind):
    limit = min(product_limit(), scope[kind.lower() + '_limit'])
    return limit + int(kind == 'VIDEO' and bool(await replacement_for(db))) + int(
        kind == 'VIDEO' and bool(await diagnostic_for(db)))


async def diagnostic_for(db, rid=None):
    if product_limit() != 4:
        return None
    return await row(db, 'SELECT * FROM dev_live_video_diagnostic WHERE singleton=1'
                     + (' AND new_request_id=?' if rid else ''), (rid,) if rid else ())


async def unresolved_dispatch(db, states=('UNKNOWN', 'ACKNOWLEDGED')):
    replacement = await replacement_for(db)
    diagnostic = await diagnostic_for(db)
    deferred = set()
    if product_limit() == 4:
        deferred = {r[0] for r in await (await db.execute('SELECT request_id FROM dev_live_deferred_video')).fetchall()}
    entries = await (await db.execute('SELECT * FROM dev_live_dispatch WHERE state IN ('
                    + ','.join('?' for _ in states) + ')', states)).fetchall()
    # Explicit human exception releases only the old acknowledged slot, never UNKNOWN.
    return any(not (entry['state'] == 'ACKNOWLEDGED' and
                    ((replacement and entry['request_id'] == replacement['old_request_id'])
                     or (diagnostic and entry['request_id'] == diagnostic['old_request_id'])
                     or entry['request_id'] in deferred)) for entry in entries)


async def defer_video(rid, approved_by, note):
    """Human-approved continuation past one known video; never resolve or resend it."""
    require(ENABLED and product_limit() == 4 and approved_by.strip() and note.strip(),
            'batch4 continuation approval required')
    isolation()
    async with transaction() as db:
        await prepared_scope(db)
        _, req, kind = await scope_request(db, rid)
        receipt = await row(db, 'SELECT * FROM dev_live_dispatch WHERE request_id=?', (rid,))
        require(kind == 'VIDEO' and receipt and receipt['state'] == 'ACKNOWLEDGED'
                and receipt['spent_at'] and receipt['operation_id'] == req['request_id']
                and req['request_id'] and req['status'] in ('PENDING', 'PROCESSING')
                and not req['media_id'] and not req['output_url'] and not req['canonical_at'],
                'known unfinished video only')
        require(not await row(db, "SELECT 1 FROM dev_live_dispatch WHERE state IN ('APPROVED','UNKNOWN')"),
                'unknown or approved dispatch blocks continuation')
        require((await row(db, 'SELECT count(*) AS n FROM dev_live_deferred_video'))['n'] < 2,
                'continuation cap reached')
        await db.execute('INSERT INTO dev_live_deferred_video(request_id,approved_by,approval_note) VALUES(?,?,?)',
                         (rid, approved_by.strip(), note.strip()))
        return dict(request_id=rid, deferred=True, generation_submitted=False)


async def replace_video(rid, approved_by, note, *, diagnostic=False):
    """Queue one human-approved replacement; retain the old operation and debit unchanged."""
    from agent.db import production, production_workflow as workflow
    from agent.services.production_lifecycle import fenced
    require(ENABLED and product_limit() == 4 and approved_by.strip() and note.strip(),
            'batch4 replacement human approval required')
    isolation()
    async with transaction() as db:
        await prepared_scope(db)
        scope, req, kind = await scope_request(db, rid)
        require(kind == 'VIDEO', 'video only')
        if diagnostic:
            require(await replacement_for(db) and not await diagnostic_for(db), 'one diagnostic after replacement only')
            require((await row(db, "SELECT count(*) AS n FROM dev_live_dispatch WHERE kind='VIDEO' AND spent_at IS NOT NULL"))['n'] == 5,
                    'diagnostic requires five prior video debits')
        else:
            require(not await replacement_for(db), 'one replacement only')
        await initial_only(db, req)
        receipt = await row(db, 'SELECT * FROM dev_live_dispatch WHERE request_id=?', (rid,))
        require(receipt and receipt['state'] == 'ACKNOWLEDGED' and receipt['spent_at']
                and receipt['operation_id'] == req['request_id'] and req['request_id']
                and req['status'] == 'PENDING' and req['error_message'] == workflow.POLL_WAIT
                and not req['media_id'] and not req['output_url'] and not req['canonical_at'],
                'replacement requires known unfinished operation')
        if diagnostic:
            require(await row(db, 'SELECT 1 FROM dev_live_deferred_video WHERE request_id=?', (rid,))
                    and not await unresolved_dispatch(db, ('APPROVED', 'UNKNOWN', 'ACKNOWLEDGED')),
                    'explicit continuation required; another dispatch unresolved')
        else:
            require(not await row(db, 'SELECT 1 FROM dev_live_dispatch WHERE request_id<>? '
                                  "AND state IN ('APPROVED','UNKNOWN','ACKNOWLEDGED')", (rid,)),
                    'another dispatch unresolved')
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1')
                and not await row(db, "SELECT 1 FROM dev_live_reference WHERE state<>'RESOLVED'"),
                'prepare/reference unresolved')
        await workflow.assert_not_cleaning(db, req['job_id'])
        require(not await fenced(db, 'REQUEST', rid), 'request fenced')
        job = await production._get_job(db, req['job_id'])
        clip = next(c for c in job['clips'] if c['id'] == req['clip_id'])
        require(not clip.get('output_asset_id') and clip['status'] != 'COMPLETED'
                and not job.get('final_video_asset_id'), 'clip already complete')
        # Retire locally without claiming the remote generation failed or was cancelled.
        await workflow._update(db, 'production_attempt', req['attempt_id'], stalled_at=workflow.crud._now())
        await workflow._queue(db, job, clip, 'GENERATING_CLIPS', edit_prompt=req['edit_prompt'])
        current = await row(db, 'SELECT current_request_id FROM production_clip WHERE id=?', (clip['id'],))
        new = await row(db, 'SELECT id FROM production_attempt WHERE request_id=?', (current['current_request_id'],))
        await workflow._update(db, 'production_attempt', req['attempt_id'], superseded_by_attempt_id=new['id'])
        table = 'dev_live_video_diagnostic' if diagnostic else 'dev_live_video_replacement'
        await db.execute('INSERT INTO ' + table + ' '
                         '(singleton,old_request_id,new_request_id,approved_by,approval_note) VALUES(1,?,?,?,?)',
                         (rid, current['current_request_id'], approved_by.strip(), note.strip()))
        await workflow._state(db, job['id'], 'GENERATING_CLIPS', 'GENERATING_CLIPS', None)
        return dict(old_request_id=rid, request_id=current['current_request_id'], status='PENDING',
                    video_limit=await dispatch_limit(db, scope, 'VIDEO'))


async def reconnect_video_target(target):
    """Confirm a new connection for the same tab; never rewrite sent-attempt snapshots."""
    require(ENABLED and product_limit() == 4, 'batch4 reconnect only')
    isolation()
    target = target_value(target)
    require(target, 'explicit target confirmation required')
    async with transaction() as db:
        scope = await prepared_scope(db)
        old = json.loads(scope['target'])
        require({k: v for k, v in target.items() if k != 'connection_id'}
                == {k: v for k, v in old.items() if k != 'connection_id'}, 'same project/account/tab only')
        require(await replacement_for(db) and not await unresolved_dispatch(db, ('APPROVED', 'UNKNOWN', 'ACKNOWLEDGED')),
                'replacement prepared; no new dispatch active')
        binding = target_json(target)
        await db.execute('UPDATE dev_live_scope SET target=? WHERE singleton=1', (binding,))
        await db.execute('UPDATE production_input_batch SET flow_target=? WHERE id=?', (binding, scope['batch_id']))
        for jid in json.loads(scope['jobs']):
            await db.execute('UPDATE production_job SET flow_target=? WHERE id=?', (binding, jid))
            await db.execute('''UPDATE production_attempt SET flow_target=? WHERE job_id=?
                AND request_id IN (SELECT id FROM request WHERE request_id IS NULL AND status='PENDING')
                AND dispatched_at IS NULL AND superseded_by_attempt_id IS NULL AND canonical_at IS NULL''',
                (binding, jid))
        return dict(target=target, sent_attempts_unchanged=True)


async def create_tables(db):
    # Only a fresh batch4 database gets four-slot CHECKs; existing ledgers are never migrated.
    if product_limit() == 4:
        existing = await row(db, "SELECT sql FROM sqlite_master WHERE name='dev_live_scope'")
        require(not existing or ('CHECK(image_limit=4)' in existing['sql']
                                 and 'CHECK(video_limit=4)' in existing['sql']), 'batch4 requires fresh ledger')
    ddl = DDL.replace('CHECK(image_limit=2)', 'CHECK(image_limit=4)').replace(
        'CHECK(video_limit=2)', 'CHECK(video_limit=4)') if product_limit() == 4 else DDL
    for statement in ddl.split(';'):
        if statement.strip():
            await db.execute(statement)
    if product_limit() == 4:
        await db.execute('''CREATE TABLE IF NOT EXISTS dev_live_deferred_video (
            request_id TEXT PRIMARY KEY REFERENCES request(id), approved_by TEXT NOT NULL,
            approval_note TEXT NOT NULL, approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        await db.execute('''CREATE TABLE IF NOT EXISTS dev_live_video_replacement (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            old_request_id TEXT NOT NULL UNIQUE REFERENCES request(id),
            new_request_id TEXT NOT NULL UNIQUE REFERENCES request(id),
            approved_by TEXT NOT NULL, approval_note TEXT NOT NULL,
            approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK(old_request_id<>new_request_id))''')
        await db.execute('''CREATE TABLE IF NOT EXISTS dev_live_video_diagnostic (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            old_request_id TEXT NOT NULL UNIQUE REFERENCES request(id),
            new_request_id TEXT NOT NULL UNIQUE REFERENCES request(id),
            approved_by TEXT NOT NULL, approval_note TEXT NOT NULL,
            approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK(old_request_id<>new_request_id))''')


async def start_session():
    """Called by backend startup only, never by the operator approval command."""
    isolation()
    async with transaction() as db:
        await checked_db(db)
        await create_tables(db)
        await db.execute('INSERT OR REPLACE INTO dev_live_session VALUES(1,?)', (SESSION,))


async def configure(batch_id, job_ids, target):
    require(ENABLED, 'gate disabled')
    isolation()
    target = target_value(target)
    require(target, 'binding required')
    require(len(job_ids) == product_limit() and len(set(job_ids)) == product_limit(), 'exact job count')
    async with transaction() as db:
        await checked_db(db)
        # DDL is explicit DEV setup, never a normal Production migration.
        await create_tables(db)
        require(not await row(db, 'SELECT 1 FROM dev_live_scope'), 'allowlist already pinned')
        batch = await row(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        require(batch and batch['review_mode'] == 'PHASED' and batch['video_prompt_mode'] == 'JSON', 'batch mode')
        jobs = await (await db.execute('SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?',
                                      (batch_id,))).fetchall()
        require(len(jobs) == product_limit() and {r[0] for r in jobs} == set(job_ids), 'exact batch jobs')
        await db.execute('INSERT INTO dev_live_scope VALUES(1,?,?,?,?,?)',
                         (batch_id, json.dumps(sorted(job_ids)), target_json(target),
                          4 if product_limit() == 4 else 2, 4 if product_limit() == 4 else 2))


async def approve(rid, approved_by, note):
    """Local operator call after separate human approval; never called by HTTP/worker."""
    require(ENABLED and approved_by.strip() and note.strip(), 'human approval audit required')
    isolation()
    async with transaction() as db:
        await checked_db(db)
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1'), 'PREPARE active')
        require(not await row(db, "SELECT 1 FROM dev_live_reference WHERE state IN ('APPROVED','UNKNOWN')"), 'reference unresolved')
        scope, req, kind = await scope_request(db, rid)
        session = await row(db, 'SELECT session FROM dev_live_session WHERE singleton=1')
        require(session, 'backend session not started')
        retry = await row(db, 'SELECT * FROM production_auto_retry WHERE batch_id=?', (scope['batch_id'],))
        require(not retry or not (retry['image_enabled'] or retry['video_enabled']), 'Auto Retry must be OFF')
        await refresh(db)
        require(not await unresolved_dispatch(db),
                'unresolved dispatch')
        require(not await row(db, "SELECT 1 FROM dev_live_dispatch WHERE state='APPROVED' AND session=?", (session['session'],)),
                'one approval at a time')
        require(req['status'] in ('PENDING', 'PROCESSING') and not req['request_id']
                and not req['canonical_at'], 'request not new')
        spent = await row(db, 'SELECT count(*) AS n FROM dev_live_dispatch WHERE kind=? AND spent_at IS NOT NULL', (kind,))
        # The one-product lane clamps its legacy two-slot ledger without migration.
        require(spent['n'] < await dispatch_limit(db, scope, kind), 'budget exhausted')
        await initial_only(db, req)
        require(not await row(db, 'SELECT 1 FROM dev_live_dispatch WHERE request_id=?', (rid,)), 'duplicate approval')
        approval_id = str(uuid4())
        await db.execute('''INSERT INTO dev_live_dispatch
            (request_id,attempt_id,batch_id,job_id,stage,clip_id,kind,approval_id,approved_by,approval_note,session,state)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'APPROVED')''',
            (rid, req['attempt_id'], scope['batch_id'], req['job_id'], req['stage'], req['clip_id'],
             kind, approval_id, approved_by.strip(), note.strip(), session['session']))
        return approval_id


async def admitted(rid):
    """Hold producers before they mutate request history; transport remains authoritative."""
    if not ENABLED:
        return True
    try:
        isolation()
        async with schema._db_lock:
            db = await schema.get_db()
            await checked_db(db)
            _, req, _ = await scope_request(db, rid)
            approval = await row(db, 'SELECT * FROM dev_live_dispatch WHERE request_id=?', (rid,))
            return bool(approval and (
                (approval['session'] == SESSION and approval['state'] == 'APPROVED')
                or (approval['operation_id'] and req['request_id'] == approval['operation_id'])))
    except (Denied, ValueError, TypeError, OSError, aiosqlite.Error):
        return False


def worker_request(function):
    @wraps(function)
    async def guarded(req, *args, **kwargs):
        if ENABLED:
            require(await admitted(req['id']), 'worker request not approved')
        with request_scope(req['id']):
            return await function(req, *args, **kwargs)
    return guarded


@contextmanager
def request_scope(rid):
    token = _request.set(rid)
    try:
        yield
    finally:
        _request.reset(token)


def payload(params):
    """Accept one canonical envelope only; reject unknown RPCs and hidden extra items."""
    rpc = params.get('rpcid')
    outer = json.loads(params['freq'])
    entry = outer[0][0]
    inner = json.loads(entry[1])
    require(outer == [[[rpc, entry[1], None, 'generic']]], 'RPC envelope')
    return rpc, inner


def generation_payload(rpc, inner, project):
    """Pin the known single-output wire layouts, including every reserved slot."""
    if rpc == fb.RPC_GEN_IMAGE:
        require(len(inner[1]) == 1, 'one image output')
        item = inner[1][0]
        require(isinstance(item[8][0][0][0], str), 'image prompt')
        require(type(item[3]) is int and item[5] in fb.IMAGE_MODELS, 'image seed/model')
        refs = item[2]
        require(refs is None or all(r == [r[0], None, None, None, fb.REF_TYPE_IMAGE]
                                   and isinstance(r[0], str) for r in refs), 'image references')
        expected = json.loads(json.loads(fb.image_request(item[8][0][0][0], project,
            seed=item[3], aspect=item[4], model=item[5], ref_media_ids=[r[0] for r in refs] if refs else None))[0][0][1])
        expected[1][0][13] = item[13]
        expected[4] = inner[4]
        kind = 'IMAGE'
    elif rpc == fb.RPC_GEN_VIDEO_INGREDIENTS:
        require(len(inner[0]) == 1, 'one ingredient clip output')
        item = inner[0][0]
        # The 10s lane stays one-ingredient here; the 8s lane was captured with two.
        allowed = (1, 2) if item[2] == fb.VEO_LITE_LOW_INGREDIENTS_MODEL else (1,)
        require(len(item[1]) in allowed and all(slot[0] is None for slot in item[1]), 'ingredient count')
        source = item[1][0][1]
        require(str(UUID(source)) == source.lower(), 'ingredient UUID')
        ref = item[1][1][1] if len(item[1]) == 2 else None
        require(ref is None or str(UUID(ref)) == ref.lower(), 'second ingredient UUID')
        require(item[2] in fb.INGREDIENTS_MODELS and type(item[3]) is int
                and item[3] == fb.VIDEO_ASPECT_PORTRAIT, 'ingredient model/aspect')
        expected = json.loads(json.loads(fb.omni_ingredients_request(
            item[0][2][0][0][0], project, source, ref, model=item[2]))[0][0][1])
        expected[0][0][5][4:] = item[5][4:]
        expected[2][0] = inner[2][0]
        kind = 'VIDEO'
    else:
        require(rpc == fb.RPC_GEN_VIDEO and len(inner[0]) == 1, 'one clip output')
        item = inner[0][0]
        require(isinstance(item[0][2][0][0][0], str) and isinstance(item[4][1], str),
                'video prompt/source')
        require(item[5] == [None, None, None, None, item[5][4], item[5][5]], 'video nonce slots')
        model = item[1]
        if model.startswith('abra_i2v_'):
            resolution = '360p' if model.endswith('_360p') else '720p'
            duration = int(model.removeprefix('abra_i2v_').split('s')[0])
            freq = fb.omni_first_frame_request(item[0][2][0][0][0], project, item[4][1],
                crop=item[4][5], aspect=item[2], duration_s=duration, resolution=resolution)
        else:
            require(model == fb.VIDEO_MODEL, 'unsupported video layout/model')
            freq = fb.video_request(item[0][2][0][0][0], project, item[4][1],
                                   crop=item[4][5], aspect=item[2], model=model)
        expected = json.loads(json.loads(freq)[0][0][1])
        expected[0][0][5] = item[5]
        expected[2] = inner[2]
        kind = 'VIDEO'
    require(json.dumps(inner) == json.dumps(expected), 'noncanonical generation payload')
    # Only the documented nonce positions may differ from the canonical builder.
    nonces = ([item[13], inner[4][0]] if kind == 'IMAGE' else [item[5][4], item[5][5], inner[2][0]])
    require(all(str(UUID(n)).upper() == n for n in nonces), 'payload nonce')
    require((kind != 'IMAGE' or len(inner[4]) == 1)
            and (kind != 'VIDEO' or inner[2] == [inner[2][0],
                 fb.ingredients_control(item[2]) if rpc == fb.RPC_GEN_VIDEO_INGREDIENTS else 2]), 'output control')
    return kind


async def before_send(method, params, wire_id):
    """Runs inside each actual WS send iteration; debit commits before send."""
    isolation()
    require(not _preparing.get(), 'PREPARE has no external transport')
    if method in ('list_flow_tabs', 'get_status'):
        require(params == {}, 'read command parameters')
        return None
    require(method == 'batch_rpc', 'legacy/direct/unknown transport')
    rpc, inner = payload(params)
    if rpc == fb.RPC_UPLOAD_IMAGE:
        await reference_before_send(params, inner, wire_id)
        return None
    readers = {fb.RPC_OPERATION: lambda: fb.operation_request(inner[2][0][0]),
               fb.RPC_MEDIA: lambda: fb.media_request(inner[0]),
               fb.RPC_PROJECT_MEDIA: lambda: fb.project_media_request(inner[0].removeprefix('projects/'))}
    if rpc in readers:
        require(json.loads(readers[rpc]())[0][0][1] == json.dumps(inner, separators=(',', ':'), ensure_ascii=False),
                'noncanonical read payload')
        return None
    rid = _request.get()
    require(rid, 'no worker request context')
    if product_limit() in (1, 4):
        require(_operator_request.get() == rid, 'explicit operator request required')
        require(rpc in (fb.RPC_GEN_IMAGE, fb.RPC_GEN_VIDEO_INGREDIENTS), 'Omni E2E RPC only')
    async with transaction() as db:
        await checked_db(db)
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1'), 'PREPARE active')
        require(not await row(db, "SELECT 1 FROM dev_live_reference WHERE state IN ('APPROVED','UNKNOWN')"), 'reference unresolved')
        scope, req, kind = await scope_request(db, rid)
        require(target_json(params.get('flowTarget')) == scope['target'], 'live binding')
        approval = await row(db, 'SELECT * FROM dev_live_dispatch WHERE request_id=?', (rid,))
        session = await row(db, 'SELECT session FROM dev_live_session WHERE singleton=1')
        require(session and session['session'] == SESSION, 'backend session changed')
        require(approval and approval['attempt_id'] == req['attempt_id'] and approval['session'] == SESSION
                and approval['state'] == 'APPROVED', 'no current one-shot approval')
        require(req['status'] == 'PROCESSING' and not req['request_id'] and not req['canonical_at'], 'not new processing request')
        retry = await row(db, 'SELECT * FROM production_auto_retry WHERE batch_id=?', (scope['batch_id'],))
        require(not retry or not (retry['image_enabled'] or retry['video_enabled']), 'Auto Retry must be OFF')
        require(generation_payload(rpc, inner, json.loads(scope['target'])['project_id']) == kind, 'wrong generation kind')
        if req.get('video_model_key') in fb.INGREDIENTS_MODELS:
            require(rpc == fb.RPC_GEN_VIDEO_INGREDIENTS, 'Ingredients must not route to I2V')
        if rpc == fb.RPC_GEN_VIDEO_INGREDIENTS:
            frozen = await row(db, '''SELECT j.ingredient_media_id,j.approved_image_asset_id,
                j.video_model_key AS job_model,j.orientation AS job_orientation,a.flow_media_id
                FROM production_job j JOIN production_asset a ON a.id=j.approved_image_asset_id
                AND a.job_id=j.id WHERE j.id=?''', (req['job_id'],))
            require(frozen and frozen['job_model'] == req.get('video_model_key') == inner[0][0][2]
                    and req.get('video_model_key') in fb.INGREDIENTS_MODELS
                    and req['orientation'] == frozen['job_orientation'] == 'VERTICAL'
                    and req.get('source_media_id') == frozen['ingredient_media_id']
                     == frozen['flow_media_id'] == inner[0][0][1][0][1], 'frozen ingredient binding')
            sent_ref = inner[0][0][1][1][1] if len(inner[0][0][1]) == 2 else None
            require(sent_ref is None or sent_ref == req.get('source_ref_media_id'),
                    'second ingredient matches request snapshot')
        if product_limit() in (1, 4) and kind == 'IMAGE':
            refs = await (await db.execute("SELECT flow_media_id FROM production_asset WHERE job_id=? AND kind='REFERENCE'", (req['job_id'],))).fetchall()
            require(len(refs) == 1 and inner[1][0][2] and [r[0] for r in inner[1][0][2]] == [refs[0][0]],
                    'own product reference only')
        require(params.get('captchaAction') == (fb.CAPTCHA_IMAGE if kind == 'IMAGE' else fb.CAPTCHA_VIDEO), 'captcha action')
        await refresh(db)
        require(not await unresolved_dispatch(db), 'generation already active/unknown')
        spent = await row(db, 'SELECT count(*) AS n FROM dev_live_dispatch WHERE kind=? AND spent_at IS NOT NULL', (kind,))
        require(spent['n'] < await dispatch_limit(db, scope, kind), 'budget exhausted')
        await initial_only(db, req)
        await db.execute("""UPDATE dev_live_dispatch SET state='UNKNOWN',spent_at=CURRENT_TIMESTAMP,
            wire_id=?,payload_sha256=? WHERE request_id=?""",
            (wire_id, hashlib.sha256(params['freq'].encode()).hexdigest(), rid))
        return rid


async def received(rid, rpc, result):
    """Receipt is not completion. Unparseable/error responses retain UNKNOWN."""
    if result.get('error'):
        return
    payload = fb.first_payload(result.get('data') or '', rpc)
    operation = media = None
    if rpc == fb.RPC_GEN_IMAGE:
        images = fb.read_images(payload)
        require(len(images) == 1, 'unexpected image output count')
        media = images[0].media_id
    else:
        operation = fb.read_operation(payload).operation_id
        require(len(payload[2]) == 1, 'unexpected operation count')
        require(operation, 'missing operation')
    async with transaction() as db:
        await checked_db(db)
        await db.execute("""UPDATE dev_live_dispatch SET state='ACKNOWLEDGED',operation_id=?,media_id=?
            WHERE request_id=? AND state='UNKNOWN'""", (operation, media, rid))


async def prepared_scope(db):
    await checked_db(db)
    scope = await row(db, 'SELECT * FROM dev_live_scope WHERE singleton=1')
    prepared = await row(db, 'SELECT * FROM dev_live_prepare WHERE singleton=1')
    require(scope and prepared and prepared['batch_id'] == scope['batch_id'], 'no prepared scope')
    items = await (await db.execute('SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?',
                                    (scope['batch_id'],))).fetchall()
    require(len(items) == product_limit() and {r[0] for r in items} == set(json.loads(scope['jobs'])), 'exact job membership')
    retry = await row(db, 'SELECT * FROM production_auto_retry WHERE batch_id=?', (scope['batch_id'],))
    require(not retry or not (retry['image_enabled'] or retry['video_enabled']), 'Auto Retry must be OFF')
    from agent.db.production import _get_job
    for jid in json.loads(scope['jobs']):
        job = await _get_job(db, jid)
        require(job and job['review_mode'] == 'PHASED' and job['video_prompt_mode'] == 'JSON'
                and job['video_engine'] == 'FLOW' and target_json(job['flow_target']) == scope['target']
                 and len(job['references']) == 1 and len(job['clips']) <= 1, 'prepared job changed')
        if product_limit() in (1, 4):
            require(job['video_model_key'] == fb.OMNI_INGREDIENTS_MODEL and job['orientation'] == 'VERTICAL', 'Omni E2E model')
    return scope


async def prepare(spec):
    """Local intake only. A failed reservation stays closed for operator inspection."""
    from agent.db import crud, production_input
    from agent.models.production import ProductionInputBatchCreate
    from agent.services.production_references import decode_image
    require(ENABLED, 'gate disabled')
    isolation()
    require(set(spec) == {'batch', 'references', 'key'}, 'prepare fields')
    body = ProductionInputBatchCreate.model_validate(spec['batch'])
    require(body.review_mode == 'PHASED' and body.video_prompt_mode == 'JSON'
            and body.video_engine == 'FLOW' and not body.kol_enabled and not body.clip_prompts
            and not body.preset_id and not body.preset_kol_asset_id and body.flow_target,
            'PHASED JSON, one own reference per job, no preset')
    require(len(spec['references']) == product_limit() and isinstance(spec['key'], str) and spec['key'].strip(), 'exact references/key')
    if product_limit() in (1, 4):
        require(body.video_model_key == fb.OMNI_INGREDIENTS_MODEL and body.orientation == 'VERTICAL', 'Omni E2E model')
    images = [decode_image(Path(p).read_bytes(), Path(p).name) for p in spec['references']]
    require(len({meta['sha256'] for _, meta in images}) == product_limit(), 'distinct references')
    await schema.init_db()
    async with transaction() as db:
        await checked_db(db)
        await create_tables(db)
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare'), 'preparation already reserved')
        tables = ('dev_live_scope',) if product_limit() == 1 else ('production_input_batch', 'production_job', 'request', 'dev_live_scope')
        for table in tables:
            require(not await row(db, f'SELECT 1 FROM {table}'), 'preparation requires empty DEV queue')
        await db.execute('INSERT INTO dev_live_prepare(singleton,batch_id) VALUES(1,NULL)')
    token = _preparing.set(True)
    try:
        if not await crud.get_project(str(body.flowkit_project_id)):
            await crud.create_project(body.name, id=str(body.flowkit_project_id))
        batch, _ = await production_input.create(body, spec['key'])
        await production_input.add_assets(batch['id'], images, 'REF_A')
        batch = await production_input.materialize(batch['id'], spec['key'])
        await configure(batch['id'], [j['id'] for j in batch['jobs']], body.flow_target)
        async with transaction() as db:
            await db.execute('UPDATE dev_live_prepare SET batch_id=? WHERE singleton=1', (batch['id'],))
        await prepare_step('reconcile')
        return await production_input.get(batch['id'])
    finally:
        _preparing.reset(token)


async def prepare_step(action, document=None, key=None):
    """Scoped DB-only progress. Never runs the orchestrator or any transport."""
    from agent.db import production, production_workflow as workflow, production_prompt_mapping as mapping
    from agent.db import production_phased
    from agent.models.production import PromptJSONDocument, PromptJSONApply
    from agent.services.production_assets import confined
    require(ENABLED, 'gate disabled')
    isolation()
    async with transaction() as db:
        scope = await prepared_scope(db)
        await refresh(db)
        unresolved = (await unresolved_dispatch(db, ('APPROVED', 'UNKNOWN', 'ACKNOWLEDGED'))
                      if action == 'reconcile' else await row(db,
                      "SELECT 1 FROM dev_live_dispatch WHERE state IN ('APPROVED','UNKNOWN','ACKNOWLEDGED')"))
        require(not unresolved, 'generation still approved or unresolved')
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1'), 'PREPARE already active')
        await db.execute('UPDATE dev_live_prepare SET active=1 WHERE singleton=1')
    token = _preparing.set(True)
    try:
        jobs = json.loads(scope['jobs'])
        if action == 'export':
            return await mapping.export_images(scope['batch_id'], jobs)
        if action == 'import':
            require(isinstance(key, str) and key.strip(), 'import idempotency key')
            doc = PromptJSONDocument.model_validate(document)
            require(len(doc.products) == product_limit() and all(len(p.clips) == 1 for p in doc.products), 'exact products, one clip each')
            view = await mapping.preview(scope['batch_id'], doc)
            require(view['valid'] and not view['missing'] and {p['job_id'] for p in view['products']} == set(jobs), 'exact prompt mapping')
            body = PromptJSONApply(document=doc, preview_fingerprint=view['preview_fingerprint'], confirmed=True)
            return await mapping.apply(scope['batch_id'], body, key)
        if action == 'clips':
            await production_phased.continue_clips(scope['batch_id'], jobs)
        else:
            require(action == 'reconcile', 'unknown preparation action')
        for jid in jobs:
            job = await production.get_job(jid)
            if job['current_stage'] == 'DRAFT':
                await workflow.run_job(jid, 'IMAGE')
                job = await production.get_job(jid)
            # Never let normal upload recovery mint a second external operation.
            if any(a['stage'] == 'PREPARING' and a['status'] != 'COMPLETED' for a in job['attempts']):
                continue
            effective = {c['id']: c['prompt'] for c in job['clips']}
            with target_scope(json.loads(scope['target'])):
                upload = await workflow.reconcile(jid, connected=True, batch=True, effective_prompts=effective)
            if upload:
                path = confined(jid, upload['local_path'])
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                require(sha == job['references'][0]['metadata']['sha256'], 'reference changed')
                async with transaction() as db:
                    await db.execute('UPDATE production_attempt SET flow_target=? WHERE id=?',
                                     (scope['target'], upload['attempt_id']))
                    await db.execute("INSERT INTO dev_live_reference(attempt_id,action,sha256,state) VALUES(?,?,?,'WAITING')",
                                     (upload['attempt_id'], json.dumps(upload), sha))
        return {'batch_id': scope['batch_id'], 'job_ids': jobs, 'generation_approved': False}
    finally:
        _preparing.reset(token)
        async with transaction() as db:
            await db.execute('UPDATE dev_live_prepare SET active=0 WHERE singleton=1')


async def reference_record(db, aid):
    scope = await prepared_scope(db)
    ref = await row(db, 'SELECT * FROM dev_live_reference WHERE attempt_id=?', (aid,))
    require(ref, 'unknown reference attempt')
    action = json.loads(ref['action'])
    attempt = await row(db, 'SELECT * FROM production_attempt WHERE id=?', (aid,))
    asset = await row(db, 'SELECT * FROM production_asset WHERE id=?', (action['asset_id'],))
    require(attempt and asset and action['job_id'] in json.loads(scope['jobs'])
            and attempt['job_id'] == asset['job_id'] == action['job_id']
            and attempt['asset_id'] == asset['id'] and attempt['stage'] == 'PREPARING'
            and attempt['status'] == 'PROCESSING' and not asset['flow_media_id']
            and asset['kind'] == 'REFERENCE' and asset['local_path'] == action['local_path']
            and action['project_id'] == json.loads(scope['target'])['project_id']
            and target_json(attempt['flow_target']) == scope['target'], 'reference ownership/binding')
    return scope, ref, action


async def approve_reference(aid, approved_by, note):
    require(ENABLED and approved_by.strip() and note.strip(), 'human reference approval audit required')
    isolation()
    async with transaction() as db:
        _, ref, _ = await reference_record(db, aid)
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1'), 'PREPARE active')
        await refresh(db)
        require(not await row(db, "SELECT 1 FROM dev_live_dispatch WHERE state IN ('APPROVED','UNKNOWN','ACKNOWLEDGED')"), 'generation unresolved')
        session = await row(db, 'SELECT session FROM dev_live_session WHERE singleton=1')
        require(session and ref['state'] == 'WAITING', 'reference approval/session')
        require(not await row(db, "SELECT 1 FROM dev_live_reference WHERE state IN ('APPROVED','UNKNOWN')"), 'reference unresolved')
        await db.execute("UPDATE dev_live_reference SET state='APPROVED',approved_by=?,approval_note=?,session=? WHERE attempt_id=?",
                         (approved_by.strip(), note.strip(), session['session'], aid))


async def reference_before_send(params, inner, wire_id):
    from agent.services.production_orchestrator import _read_reference
    from agent.services.production_assets import confined
    aid = _reference.get()
    require(aid and ENABLED, 'no separate reference approval context')
    async with transaction() as db:
        scope, ref, action = await reference_record(db, aid)
        require(not await row(db, 'SELECT 1 FROM dev_live_prepare WHERE active=1'), 'PREPARE active')
        session = await row(db, 'SELECT session FROM dev_live_session WHERE singleton=1')
        require(session and session['session'] == ref['session'] == SESSION and ref['state'] == 'APPROVED'
                and not ref['spent_at'], 'reference one-shot approval')
        path = confined(action['job_id'], action['local_path'])
        require(hashlib.sha256(path.read_bytes()).hexdigest() == ref['sha256'], 'reference changed')
        encoded, mime, name = _read_reference(path)
        wanted = json.loads(json.loads(fb.upload_request(encoded, action['project_id'], mime, name))[0][0][1])
        wanted[10:12] = inner[10:12]
        require(inner == wanted and target_json(params.get('flowTarget')) == scope['target']
                and params.get('captchaAction') == fb.CAPTCHA_IMAGE, 'reference payload/binding')
        await db.execute("UPDATE dev_live_reference SET state='UNKNOWN',spent_at=CURRENT_TIMESTAMP,wire_id=? WHERE attempt_id=?",
                         (wire_id, aid))


async def send_reference(aid, client):
    """Explicit HTTP operator action; only the approved upload RPC can pass transport."""
    from agent.db import production_workflow as workflow
    from agent.services.production_orchestrator import _read_reference
    require(ENABLED, 'gate disabled')
    isolation()
    async with transaction() as db:
        scope, ref, action = await reference_record(db, aid)
        require(ref['state'] == 'APPROVED' and ref['session'] == SESSION, 'reference not approved')
    encoded, mime, name = _read_reference(action['local_path'])
    token = _reference.set(aid)
    try:
        with target_scope(json.loads(scope['target'])):
            result = await client.upload_image(encoded, mime_type=mime, project_id=action['project_id'], file_name=name)
    finally:
        _reference.reset(token)
    media = result.get('_mediaId')
    try:
        valid_media = isinstance(media, str) and str(UUID(media)) == media
    except ValueError:
        valid_media = False
    if not result.get('error') and valid_media:
        await workflow.finish_upload(action, media_id=media)
        async with transaction() as db:
            await db.execute("UPDATE dev_live_reference SET state='RESOLVED' WHERE attempt_id=? AND state='UNKNOWN'", (aid,))
        return {'attempt_id': aid, 'state': 'RESOLVED'}
    return {'attempt_id': aid, 'state': 'UNKNOWN', 'detail': 'No resend; inspect reference ledger.'}


async def operator_command(args):
    try:
        if args.command == 'configure':
            spec = json.loads(Path(args.file).read_text(encoding='utf-8'))
            await configure(spec['batch_id'], spec['job_ids'], spec['target'])
            print('DEV allowlist pinned; no dispatch approved.')
        elif args.command in ('approve', 'approve-reference'):
            if args.command == 'approve-reference':
                await approve_reference(args.request_id, args.by, args.note)
                print('Reference approved; no upload sent.')
                return
            print(await approve(args.request_id, args.by, args.note))
        elif args.command == 'prepare':
            print(json.dumps(await prepare(json.loads(Path(args.file).read_text(encoding='utf-8')))))
        else:
            document = json.loads(Path(args.file).read_text(encoding='utf-8')) if args.command == 'import' else None
            result = await prepare_step(args.command, document, getattr(args, 'key', None))
            if args.command == 'export':
                with Path(args.file).open('xb') as output:
                    output.write(result[0])
                print(json.dumps(result[1]))
            else:
                print(json.dumps(result))
    finally:
        await schema.close_db()


if __name__ == '__main__':
    import argparse
    import asyncio
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('configure').add_argument('file')
    commands.add_parser('prepare').add_argument('file')
    commands.add_parser('reconcile')
    commands.add_parser('clips')
    commands.add_parser('export').add_argument('file')
    importer = commands.add_parser('import')
    importer.add_argument('file')
    importer.add_argument('--key', required=True)
    for command in ('approve', 'approve-reference'):
        approval = commands.add_parser(command)
        approval.add_argument('request_id')
        approval.add_argument('--by', required=True)
        approval.add_argument('--note', required=True)
    asyncio.run(operator_command(parser.parse_args()))
