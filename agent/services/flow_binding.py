"""Self-healing Flow binding for Production work; same project only, fail-closed.

Every Chrome/extension reconnect mints a new ``flowConnectionId``, and a Flow tab
that navigates or gets recreated gets a new ``tab_id``. A Job carrying the old
pair is rejected by the extension before any RPC (``FLOW_TARGET_CONNECTION_MISMATCH``
or ``FLOW_TARGET_TAB_MISMATCH``). Dropping the target instead — the previous
fallback — makes the extension fall back to ``chrome.tabs.query``, i.e. it picks
whichever Flow tab happens to be open. That is how a Job was routed into another
project's tab during the 2026-10-27 incident.

This module resolves the live binding for a Job's OWN Flow project from the
extension's verified tab listing (``list_flow_tabs`` already applies
``validTarget`` + ``boundTabMatches`` inside the extension) and raises
``FlowBindingError`` when it cannot prove a single matching tab. It never
changes the project and never invents a tab.
"""
import logging

from agent.services.flow_target import target_value

logger = logging.getLogger(__name__)

#: Operator-facing explanation per failure; the job/request keeps this code so the
#: UI shows why production is waiting instead of silently retrying.
MESSAGES = {
    'FLOW_TARGET_PROJECT_MISMATCH': 'Saved Flow binding belongs to another project; re-select the tab for this project.',
    'FLOW_TARGET_AMBIGUOUS': 'More than one open Flow tab matches this project; leave exactly one tab open.',
    'FLOW_TARGET_ACCOUNT_MISMATCH': 'The open tab for this project uses another Flow account; re-select the bound tab.',
    'FLOW_TARGET_UNVERIFIED': 'No verified Flow tab for this project; open it once in Chrome on the connected extension '
                              '(an account-unverified /project/ tab is used only when the explicit-tab opt-in is enabled).',
    'FLOW_TARGET_PERSIST_FAILED': 'The verified Flow tab could not be saved for this job; generation is waiting instead of running on an unverified binding.',
}


class FlowBindingError(ValueError):
    def __init__(self, code, detail='', target=None):
        self.code = code
        self.detail = detail
        #: The verified binding the failed call had resolved, when there was one.
        self.target = target
        super().__init__(f'{code}: {detail or MESSAGES.get(code, code)}')


def supported(client):
    """True when the transport can report verified tabs (bound extension build)."""
    return hasattr(client, 'list_flow_tabs') and hasattr(client, 'has_bound_connection')


class Tabs:
    """One verified ``list_flow_tabs`` snapshot, fetched at most once per tick."""

    def __init__(self, client):
        self.client = client
        self._listing = None

    async def bindings(self):
        if self._listing is None:
            try:
                self._listing = await self.client.list_flow_tabs()
            except Exception as exc:                     # noqa: BLE001 - fail closed
                logger.warning('Flow tab listing failed: %s', exc)
                self._listing = {'tabs': [], 'errors': [str(exc)]}
        return self._listing


def _verified(listing):
    seen = []
    for tab in (listing or {}).get('tabs') or []:
        try:
            binding = target_value(tab.get('binding'))
        except (TypeError, ValueError):
            continue
        if binding and binding not in seen:
            seen.append(binding)
    return seen


async def resolve(client, project_id, persisted=None, *, tabs=None):
    """Return the ONLY verified binding for ``project_id``; raise otherwise.

    ``None`` means there is nothing to verify: either the transport cannot report
    verified tabs at all (fake client in an isolated test), or the Job never
    recorded a binding while the connected extension build is too old to report
    sessions (``binding_capable`` false) / nothing is connected. The historical
    unbound routing is then kept. A Job that DID record a binding is never
    downgraded to ``None``: it either resolves to a verified tab or raises.
    """
    if not supported(client):
        return None
    try:
        persisted = target_value(persisted) if persisted is not None else None
    except (TypeError, ValueError):
        persisted = None
    if persisted is None and not (getattr(client, 'binding_capable', True)
                                  and getattr(client, 'connected', False)):
        # Legacy Job with no recorded binding, connected extension too old to
        # report one, or nothing connected: the historical unbound routing stays.
        # A Job that DID record a binding is never downgraded this way.
        return None
    project_id = str(project_id).lower()
    listing = await (tabs or Tabs(client)).bindings()
    errors = (listing or {}).get('errors') or []
    live = [binding for binding in _verified(listing)
            if client.has_bound_connection(binding['connection_id'])]
    if persisted is not None:
        if persisted['project_id'] != project_id:
            raise FlowBindingError('FLOW_TARGET_PROJECT_MISMATCH')
        if persisted in live:
            return persisted
    candidates = [binding for binding in live if binding['project_id'] == project_id
                  # ``account_path == ''`` is the opt-in explicit-tab binding: the
                  # account is unverified (conditionally allowed), so it may only
                  # replace another unverified binding for the SAME project —
                  # never a /u/N/ binding and never the reverse.
                  and (persisted is None or binding['account_path'] == persisted['account_path'])]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise FlowBindingError('FLOW_TARGET_AMBIGUOUS')
    if persisted is not None and any(binding['project_id'] == project_id for binding in live):
        # Same project is open, but under another account: never switch accounts.
        raise FlowBindingError('FLOW_TARGET_ACCOUNT_MISMATCH')
    raise FlowBindingError('FLOW_TARGET_UNVERIFIED', '; '.join(str(e) for e in errors))


async def resolve_job(client, job, persisted=None, *, tabs=None, adopt=True, project_id=None):
    """Resolve a Job's target and persist a verified re-bind (same project only).

    ``project_id`` overrides the job's current project for a request whose own
    attempt snapshot predates a batch target switch: it is verified against the
    project it was queued for, never the new one. Such a caller passes
    ``adopt=False`` so the resolved old-project binding is never written back as
    the job's stored target.

    A binding that cannot be recorded is not safe dispatch state. When ``adopt``
    cannot store the verified target, ``FLOW_TARGET_PERSIST_FAILED`` is raised and
    carries the verified ``target``: a caller that already owns an operation may
    still finish its read-only poll, while a new submission must be held rather
    than run on an unproven stored binding.
    """
    target = await resolve(client, project_id or job['flowkit_project_id'], persisted, tabs=tabs)
    if target is None or not adopt:
        return target
    try:
        previous = target_value(persisted) if persisted is not None else None
    except (TypeError, ValueError):
        previous = None
    # The job's own stored binding is what a dispatch would fall back to, so an
    # already-correct stored binding needs no write (and must not be mistaken for
    # a failed persistence when set_flow_target reports "unchanged").
    stored = job.get('flow_target')
    if target == previous or target == stored:
        return target
    from agent.db import production
    try:
        changed = await production.set_flow_target(job['id'], target)
        if not changed:
            # "No change" also happens when a concurrent writer stored the same
            # verified binding; only an actually stale stored binding fails closed.
            changed = (await production.get_job(job['id']) or {}).get('flow_target') == target
    except Exception as exc:                             # noqa: BLE001 - never dispatch blind
        logger.warning('Could not persist the re-bound Flow target for job %s: %s',
                       job['id'][:8], exc)
        raise FlowBindingError('FLOW_TARGET_PERSIST_FAILED', str(exc), target=target) from None
    if not changed:
        logger.warning('Job %s could not store the verified tab %s on connection %s',
                       job['id'][:8], target['tab_id'], target['connection_id'][:8])
        raise FlowBindingError('FLOW_TARGET_PERSIST_FAILED',
                               'the stored binding could not be updated', target=target)
    logger.warning('Job %s re-bound to the verified tab %s on connection %s',
                   job['id'][:8], target['tab_id'], target['connection_id'][:8])
    return target
