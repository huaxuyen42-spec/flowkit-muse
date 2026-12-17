"""
Flow Client — communicates with Google Flow via the Chrome extension bridge.

Agent runs a WS server. Extension connects as client. Agent sends requests,
extension executes them in browser context (residential IP, cookies, reCAPTCHA).

Two transports live here. The current one is Flow's ``batchexecute`` endpoint on
flow.google.com, whose calls only a signed-in page can sign — the agent builds
the envelope, the extension runs it in the tab (see :mod:`agent.services.flow_batch`).
The old REST path against ``aisandbox-pa.googleapis.com`` is kept behind
``USE_BATCH_RPC=0``; it needs a ``Bearer ya29.…`` that Flow stopped minting in
the September 2026 migration, so it is a post-mortem tool, not a fallback.

Both shape their answers the same way, so everything downstream — the worker's
parsers, the operation poller, the scene/character updaters — is transport-blind.
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Optional

from agent.config import (
    GOOGLE_FLOW_API, GOOGLE_API_KEY, ENDPOINTS,
    VIDEO_MODELS, UPSCALE_MODELS, IMAGE_MODELS, VIDEO_POLL_TIMEOUT,
    USE_BATCH_RPC, FLOW_PROJECT_ID, FLOW_ALLOW_DEGRADED,
    DEFAULT_PAYGATE_TIER,
)
from agent import config as _config
from agent.db.production_phased_pause import IMAGE_PAUSED, image_send_gate
from agent.services import flow_batch as fb
from agent.services import production_evidence, render_gate, live_dispatch_safety
from agent.services.flow_target import account_verified, current_target, target_scope, target_value
from agent.services.headers import random_headers

logger = logging.getLogger(__name__)


class FlowClient:
    """Sends commands to Chrome extension via WebSocket."""

    def __init__(self):
        self._extension_ws = None  # Active authenticated extension connection
        self._extensions: dict[object, dict] = {}
        self._pending: dict[str, asyncio.Future] = {}
        self._pending_ws: dict[str, object] = {}
        self._pending_bound: set[str] = set()
        self._flow_key: Optional[str] = None
        # Per-operation poll state. `_operation_projects` says which project
        # listing to look a finished media up in; `_operation_media` caches the
        # id once the listing has it, so later rounds skip the listing entirely;
        # `_operation_polls` counts rounds, to keep the listing off most of them.
        self._operation_projects: dict[str, str] = {}
        self._operation_media: dict[str, str] = {}
        self._operation_polls: dict[str, int] = {}
        # WS stats
        self._ws_connect_count = 0
        self._ws_disconnect_count = 0
        self._ws_connected_at: Optional[float] = None
        self._ws_last_disconnect_at: Optional[float] = None

    def set_extension(self, ws):
        """Called when extension connects via WS."""
        self._extensions[ws] = {
            "connected_at": time.time(),
            "flow_key": None,
            "token_captured_at": None,
            "extension_version": None,
            "connection_id": None,
            "flow_url_supported": None,
            "unavailable_until": 0,
        }
        # A new unauthenticated profile must not displace an already
        # authenticated extension. It becomes active after token_captured.
        if self._extension_ws is None:
            self._extension_ws = ws
        self._ws_connect_count += 1
        self._ws_connected_at = time.time()
        logger.info(
            "Extension connected #%d (%d active connection(s)); "
            "waiting for extension_ready/token_captured to sync",
            self._ws_connect_count,
            len(self._extensions),
        )

    def clear_extension(self, ws=None):
        """Called when extension disconnects."""
        disconnected_ws = ws or self._extension_ws
        if disconnected_ws is None:
            return

        self._extensions.pop(disconnected_ws, None)
        self._ws_disconnect_count += 1
        self._ws_last_disconnect_at = time.time()

        # Only cancel requests that were sent through the disconnected socket.
        # Requests owned by other Chrome profiles are still valid.
        disconnected_pending = [
            (req_id, self._pending.get(req_id))
            for req_id, pending_ws in list(self._pending_ws.items())
            if pending_ws is disconnected_ws
        ]
        for req_id, future in disconnected_pending:
            if future is not None and not future.done():
                future.set_exception(ConnectionError("Extension disconnected"))
            self._pending_ws.pop(req_id, None)

        if self._extension_ws is disconnected_ws:
            self._extension_ws = self._select_extension(require_token=True)
            if self._extension_ws is None:
                self._extension_ws = self._select_extension(require_token=False)

        active_session = self._extensions.get(self._extension_ws, {})
        self._flow_key = active_session.get("flow_key")
        logger.warning(
            "Extension disconnected, cancelled %d owned request(s); "
            "%d extension connection(s) remain",
            len(disconnected_pending),
            len(self._extensions),
        )

    def _extension_candidates(self, require_token: bool):
        """Return usable extensions in preferred routing order."""
        now = time.time()
        candidates = []
        for ws, session in self._extensions.items():
            if require_token and not session.get("flow_key"):
                continue
            recency = (
                session.get("token_captured_at")
                if require_token
                else session.get("connected_at")
            )
            candidates.append({
                "ws": ws,
                "available": session.get("unavailable_until", 0) <= now,
                "active": ws is self._extension_ws,
                "recency": recency or 0,
            })

        # Prefer an available active session, then the most recently
        # authenticated alternatives. Temporarily unavailable sessions remain
        # last-resort candidates so a single-profile setup can still recover.
        candidates.sort(
            key=lambda item: (
                item["available"],
                item["active"] and item["available"],
                item["recency"],
            ),
            reverse=True,
        )
        return [item["ws"] for item in candidates]

    def _select_extension(self, require_token: bool):
        """Choose the preferred authenticated or connected extension."""
        candidates = self._extension_candidates(require_token)
        return candidates[0] if candidates else None

    @staticmethod
    def _should_failover(result: dict) -> bool:
        """Return true for profile-local failures that another tab can solve."""
        message = str(result.get("error") or result.get("data") or "").lower()
        return any(marker in message for marker in (
            "no_flow_key",
            "no_flow_tab",
            # Batch path: this profile's Flow tab cannot sign a request — it is
            # signed out, still booting, or Chrome discarded it. Another
            # profile's tab may be perfectly able to.
            "no_at_token",
            "flow_tab_discarded",
            "no current window",
            "extension not connected",
            "extension disconnected",
            "extension_switched",
            "public_error_per_model_daily_quota_reached",
            "public_error_user_quota_reached",
        ))

    def set_flow_key(self, key: str):
        self._flow_key = key
        if self._extension_ws in self._extensions:
            self._extensions[self._extension_ws]["flow_key"] = key
            self._extensions[self._extension_ws]["token_captured_at"] = time.time()

    @property
    def connected(self) -> bool:
        return bool(self._extensions)

    @property
    def ws_stats(self) -> dict:
        uptime = None
        if self._ws_connected_at and self.connected:
            uptime = int(time.time() - self._ws_connected_at)
        versions = sorted({
            str(session["extension_version"])
            for session in self._extensions.values()
            if session.get("extension_version")
        })
        flow_url_support = [
            session.get("flow_url_supported")
            for session in self._extensions.values()
            if session.get("flow_url_supported") is not None
        ]
        return {
            "connected": self.connected,
            "active_connections": len(self._extensions),
            "authenticated_connections": sum(
                1 for session in self._extensions.values()
                if session.get("flow_key")
            ),
            "extension_versions": versions,
            "flow_url_supported": all(flow_url_support) if flow_url_support else None,
            "connects": self._ws_connect_count,
            "disconnects": self._ws_disconnect_count,
            "uptime_s": uptime,
        }

    async def handle_message(self, data: dict, websocket=None):
        """Handle incoming message from extension."""
        if data.get("type") == "token_captured":
            key = data.get("flowKey")
            source_ws = websocket or self._extension_ws
            if source_ws is not None and source_ws in self._extensions:
                self._extensions[source_ws]["flow_key"] = key
                self._extensions[source_ws]["token_captured_at"] = time.time()
                self._extension_ws = source_ws
            self._flow_key = key
            logger.info("Flow key captured from extension")
            asyncio.create_task(self._sync_tier())
            return

        if data.get("type") == "extension_ready":
            source_ws = websocket or self._extension_ws
            version = data.get("extensionVersion")
            flow_supported = data.get("flowUrlSupported")
            if source_ws is not None and source_ws in self._extensions:
                self._extensions[source_ws]["extension_version"] = version
                connection = data.get("flowConnectionId")
                try:
                    connection = str(uuid.UUID(connection)) if data.get("targetBindingVersion") == 1 and websocket is not None else None
                except (ValueError, TypeError, AttributeError):
                    connection = None
                self._extensions[source_ws]["connection_id"] = connection
                self._extensions[source_ws]["flow_url_supported"] = flow_supported
                self._extensions[source_ws]["project_media_validation"] = data.get("projectMediaValidationVersion") == 1
            logger.info(
                "Extension ready, flowKey=%s version=%s flow.google.com=%s",
                "yes" if data.get("flowKeyPresent") else "no",
                version or "unknown",
                "yes" if flow_supported is True else "no" if flow_supported is False else "unknown",
            )
            asyncio.create_task(self._sync_tier())
            return

        if data.get("type") == "media_urls_refresh":
            asyncio.create_task(self._refresh_media_urls(data.get("urls", [])))
            return

        if data.get("type") == "pong":
            return

        if data.get("type") == "ping":
            # Respond to keepalive
            target_ws = websocket or self._extension_ws
            if target_ws:
                await target_ws.send(json.dumps({"type": "pong"}))
            return

        # Response to a pending request
        req_id = data.get("id")
        if req_id and req_id in self._pending:
            if req_id in self._pending_bound and websocket is not self._pending_ws.get(req_id):
                return
            if websocket is not None and self._pending_ws.get(req_id) is not websocket:
                return
            if not self._pending[req_id].done():
                self._pending[req_id].set_result(data)
            return

    async def _sync_tier(self):
        """Detect current tier from credits API and update all active projects."""
        if getattr(self, '_sync_in_progress', False):
            return
        self._sync_in_progress = True
        try:
            result = await self.get_credits()
            data = result.get("data", result)
            tier = data.get("userPaygateTier", "PAYGATE_TIER_ONE")
            logger.info("Syncing tier: %s", tier)

            from agent.db import crud
            projects = await crud.list_projects(status="ACTIVE")
            for p in projects:
                if p.get("user_paygate_tier") != tier:
                    await crud.update_project(p["id"], user_paygate_tier=tier)
                    logger.info("Updated project %s tier: %s -> %s",
                                p["id"][:12], p.get("user_paygate_tier"), tier)
        except Exception as e:
            logger.warning("Failed to sync tier: %s", e)
        finally:
            self._sync_in_progress = False

    _UUID_RE = __import__("re").compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
    # flow-content.google is where the rewritten frontend serves media from;
    # the other two are the pre-migration hosts, still seen on older media.
    _SAFE_URL_RE = __import__("re").compile(
        r'^https://(storage\.googleapis\.com|lh3\.googleusercontent\.com|flow-content\.google)/')

    async def _refresh_media_urls(self, urls: list[dict]):
        """Update scene/character URLs in DB from fresh TRPC-captured signed URLs.

        Each entry: {mediaId: str, mediaType: 'image'|'video', url: str}
        """
        from agent.db import crud
        from agent.services.event_bus import event_bus

        updated = 0
        for entry in urls:
            media_id = entry.get("mediaId", "")
            media_type = entry.get("mediaType", "")
            url = entry.get("url", "")
            if not media_id or not url:
                continue
            # Validate media_id is UUID and url is from trusted domains
            if not self._UUID_RE.match(media_id):
                logger.warning("Rejected invalid media_id: %s", media_id[:20])
                continue
            if not self._SAFE_URL_RE.match(url):
                logger.warning("Rejected untrusted URL domain for media %s", media_id[:12])
                continue
            if media_type not in ("image", "video"):
                continue

            # Try matching against scenes (check both orientations)
            scenes = await crud.list_scenes_by_media_id(media_id)
            for scene in scenes:
                updates = {}
                if media_type == "image":
                    # Update whichever orientation matches
                    if scene.get("vertical_image_media_id") == media_id:
                        updates["vertical_image_url"] = url
                    if scene.get("horizontal_image_media_id") == media_id:
                        updates["horizontal_image_url"] = url
                elif media_type == "video":
                    if scene.get("vertical_video_media_id") == media_id:
                        updates["vertical_video_url"] = url
                    if scene.get("horizontal_video_media_id") == media_id:
                        updates["horizontal_video_url"] = url
                    if scene.get("vertical_upscale_media_id") == media_id:
                        updates["vertical_upscale_url"] = url
                    if scene.get("horizontal_upscale_media_id") == media_id:
                        updates["horizontal_upscale_url"] = url
                if updates:
                    await crud.update_scene(scene["id"], **updates)
                    updated += 1

            # Try matching against characters
            chars = await crud.list_characters_by_media_id(media_id)
            for char in chars:
                if media_type == "image" and char.get("media_id") == media_id:
                    await crud.update_character(char["id"], reference_image_url=url)
                    updated += 1

        if updated:
            logger.info("Refreshed %d media URLs from TRPC intercept", updated)
            await event_bus.emit("urls_refreshed", {"count": updated})

    async def refresh_project_urls(self, project_id: str) -> dict:
        """Re-sign every stored media url for a project.

        The batch path can do this properly: the media rpc answers a media id
        with a freshly signed url, so we walk the project's scenes and entities
        and refresh each id we hold. The legacy path could not — its media
        endpoint returned base64 content rather than a url — so it still asks
        the user to open the project in Chrome and let the intercept catch them.
        """
        if not USE_BATCH_RPC:
            logger.info("URL refresh requested for project %s — legacy path has no "
                        "url-serving media endpoint", project_id[:12])
            return {"refreshed": 0, "found": 0, "note": "Legacy REST path: no URL refresh. "
                    "Open the project in Google Flow in Chrome and let the extension "
                    "intercept fresh URLs, or set USE_BATCH_RPC=1."}

        from agent.db import crud

        # (media_id, kind) -> the scene/character fields it should land in
        targets: dict[tuple[str, str], list[tuple[str, str, str]]] = {}

        def want(media_id, kind, table, row_id, field):
            if media_id and self._UUID_RE.match(media_id):
                targets.setdefault((media_id, kind), []).append((table, row_id, field))

        scenes = []
        for video in await crud.list_videos(project_id):
            scenes.extend(await crud.list_scenes(video["id"]))

        for scene in scenes:
            for prefix in ("vertical", "horizontal"):
                want(scene.get(f"{prefix}_image_media_id"), "image",
                     "scene", scene["id"], f"{prefix}_image_url")
                want(scene.get(f"{prefix}_video_media_id"), "video",
                     "scene", scene["id"], f"{prefix}_video_url")
                want(scene.get(f"{prefix}_upscale_media_id"), "video",
                     "scene", scene["id"], f"{prefix}_upscale_url")
        for char in await crud.get_project_characters(project_id):
            want(char.get("media_id"), "image", "character", char["id"], "reference_image_url")

        refreshed = 0
        for (media_id, kind), fields in targets.items():
            try:
                urls = await self._batch_media_urls(media_id)
            except Exception as e:
                logger.warning("Refresh failed for media %s: %s", media_id[:12], e)
                continue
            url = urls.video if kind == "video" else urls.image
            if not url:
                continue
            for table, row_id, field in fields:
                if table == "scene":
                    await crud.update_scene(row_id, **{field: url})
                else:
                    await crud.update_character(row_id, **{field: url})
                refreshed += 1

        logger.info("Refreshed %d/%d media urls for project %s",
                    refreshed, len(targets), project_id[:12])
        return {"refreshed": refreshed, "found": len(targets)}

    @property
    def binding_capable(self) -> bool:
        """True when at least one connected extension build reports a session.

        Older extension builds never send ``connection_id``; for them tab binding
        cannot be verified at all, so callers must keep the historical unbound
        routing instead of holding every Job forever.
        """
        return any(session.get('connection_id') for session in self._extensions.values())

    def has_bound_connection(self, connection_id: str) -> bool:
        """Read-only admission check; never retarget a persisted Job on reconnect."""
        return self.connected and sum(
            session.get('connection_id') == connection_id
            for session in self._extensions.values()
        ) == 1

    async def _send(self, method: str, params: dict, timeout: float = 300, *, connection_id: str | None = None) -> dict:
        """Send request to extension and wait for response.

        Always returns a dict. On error, returns {"error": "<reason>"} — callers
        must check result.get("error") or use _is_ws_error() before reading data.
        Never raises; exceptions are caught and returned as error dicts.
        """
        target = current_target.get()
        if target is not None:
            if method != "batch_rpc" or not USE_BATCH_RPC:
                return {"error": "FLOW_TARGET_UNSUPPORTED_TRANSPORT"}
            target = target_value(target)
            connection_id = target["connection_id"]
            params = {**params, "flowTarget": target}
        if not self.connected:
            return {"error": "FLOW_TARGET_CONNECTION_MISMATCH" if connection_id else "Extension not connected"}

        # A bearer token is only worth routing on when something is going to
        # send one. The batchexecute path authenticates in the page with the
        # session cookie, so demanding a flow key there would reject every
        # profile — no profile on that path ever captures one.
        needs_token = not USE_BATCH_RPC
        extension_candidates = self._extension_candidates(require_token=needs_token)
        if connection_id:
            extension_candidates = [ws for ws, session in self._extensions.items()
                                    if session.get("connection_id") == connection_id]
            if len(extension_candidates) != 1:
                return {"error": "FLOW_TARGET_CONNECTION_MISMATCH"}
        if not extension_candidates and needs_token:
            return {"error": "NO_FLOW_KEY"}
        if not extension_candidates:
            return {"error": "Extension not connected"}
        if params.get('validationOnly') and (not connection_id or any(
                not self._extensions[ws].get('project_media_validation') for ws in extension_candidates)):
            return {"error": "RPC_VALIDATION_UNSUPPORTED"}

        last_result = {"error": "Extension not connected"}
        for index, extension_ws in enumerate(extension_candidates):
            if extension_ws not in self._extensions:
                continue

            if not connection_id:
                self._extension_ws = extension_ws
                self._flow_key = self._extensions[extension_ws].get("flow_key")
            req_id = str(uuid.uuid4())
            future = asyncio.get_running_loop().create_future()
            self._pending[req_id] = future
            self._pending_ws[req_id] = extension_ws
            if connection_id:
                self._pending_bound.add(req_id)

            try:
                dispatch = None
                if live_dispatch_safety.ENABLED:
                    dispatch = await live_dispatch_safety.before_send(method, params, req_id)
                message = json.dumps({
                    "id": req_id,
                    "method": method,
                    "params": params,
                })
                image_write = (method == 'api_request' or (method == 'batch_rpc'
                               and params.get('rpcid') in (fb.RPC_GEN_IMAGE, fb.RPC_GEN_IMAGE_ASYNC, fb.RPC_UPLOAD_IMAGE)))
                async with image_send_gate(check=image_write) as allowed:
                    if not allowed:
                        return {"error": IMAGE_PAUSED}
                    from agent.db.production_auto_retry import VIDEO_RETRY_WAIT, video_retry_send_gate
                    async with video_retry_send_gate(check=method == 'batch_rpc'
                                                     and params.get('rpcid') in _SUBMIT_RPCS) as allowed:
                        if not allowed:
                            return {"error": VIDEO_RETRY_WAIT}
                        await extension_ws.send(message)
                last_result = await asyncio.wait_for(future, timeout=timeout)
                if dispatch:
                    await live_dispatch_safety.received(dispatch, params['rpcid'], last_result)
            except asyncio.TimeoutError:
                last_result = {"error": f"Timeout ({timeout}s) waiting for {method}"}
            except Exception as e:
                last_result = {"error": str(e)}
            finally:
                self._pending.pop(req_id, None)
                self._pending_ws.pop(req_id, None)
                self._pending_bound.discard(req_id)

            has_alternative = index + 1 < len(extension_candidates)
            if self._should_failover(last_result) and has_alternative:
                if extension_ws in self._extensions:
                    self._extensions[extension_ws]["unavailable_until"] = (
                        time.time() + 60
                    )
                logger.warning(
                    "Extension profile unavailable for %s; retrying through "
                    "another authenticated profile",
                    method,
                )
                continue

            return last_result

        return last_result

    async def manual_regenerate_target(self, project_id, persisted=None):
        """Resolve the unique live Flow tab for ``project_id``, without submitting.

        Every valid bound connection is consulted, not just the runtime-active
        one: a target open on another Chrome profile's connection is still a
        valid target. ``persisted`` (the job's recorded binding) is preferred
        verbatim while still live and otherwise constrains the account — a
        ``/u/N/`` binding never switches accounts, an explicit-tab binding
        stays account-unverified. Missing or ambiguous matches fail closed.
        Only explicit manual recovery uses this policy; ordinary Job routing
        and bound RPC failover rules remain unchanged.
        """
        if not USE_BATCH_RPC:
            raise ValueError('FLOW_TARGET_UNAVAILABLE: Extension chưa kết nối hoặc chưa hỗ trợ target hợp lệ.')
        try:
            persisted = target_value(persisted) if persisted is not None else None
        except (ValueError, TypeError):
            # A corrupt/unparseable saved binding fails closed: it never widens
            # the search to any account.
            raise ValueError('FLOW_TARGET_UNAVAILABLE: Binding đã lưu không đọc được; hãy ràng buộc lại tab Flow cho project này.') from None
        project_id = str(project_id).lower()
        if persisted is not None and persisted['project_id'] != project_id:
            raise ValueError('FLOW_TARGET_PROJECT_MISMATCH: Binding đã lưu thuộc project khác; chọn lại tab cho project này.')
        token = current_target.set(None)
        try:
            listing = await self.list_flow_tabs()
        finally:
            current_target.reset(token)
        targets = []
        for tab in listing.get('tabs') or []:
            binding = tab.get('binding')
            if (not binding or binding.get('project_id') != project_id
                    or binding in targets
                    or not self.has_bound_connection(binding['connection_id'])):
                continue
            targets.append(binding)
        if persisted is not None:
            if persisted in targets:
                return persisted
            same_project = list(targets)
            targets = [binding for binding in targets
                       if binding['account_path'] == persisted['account_path']]
            if not targets:
                # No tab of this project at all: the target is simply not
                # available. ACCOUNT_MISMATCH is reserved for the case where a
                # matching-project tab exists but the account constraint
                # excludes it.
                if not same_project:
                    raise ValueError('FLOW_TARGET_UNAVAILABLE: Chưa có tab Flow hợp lệ nào cho project này trên Extension đang kết nối; chưa tạo request.')
                raise ValueError('FLOW_TARGET_ACCOUNT_MISMATCH: Tab Flow cho project này đang mở với tài khoản khác bản đã ràng buộc; chọn lại tab đã ràng buộc.')
        if len(targets) == 1:
            return targets[0]
        if not targets:
            raise ValueError('FLOW_TARGET_UNAVAILABLE: Chưa có tab Flow hợp lệ nào cho project này trên Extension đang kết nối; chưa tạo request.')
        raise ValueError('FLOW_TARGET_AMBIGUOUS: Cần đúng một tab Flow hợp lệ cho project này; đang có nhiều hơn một.')

    async def list_flow_tabs(self):
        tabs, errors = [], []
        for session in list(self._extensions.values()):
            connection = session.get("connection_id")
            if not connection:
                errors.append("Extension chưa hỗ trợ binding phiên kết nối; cần bản thử nghiệm tương thích.")
                continue
            # Discovery verifies every connection, not the caller's possibly stale target.
            with target_scope(None):
                result = await self._send("list_flow_tabs", {}, timeout=10, connection_id=connection)
            if result.get("error"):
                errors.append(result["error"])
                continue
            for tab in result.get("tabs", []):
                try:
                    binding = target_value(tab.get("binding"))
                    if not binding or binding["connection_id"] != connection:
                        raise ValueError()
                    tabs.append({"binding": binding, "name": str(tab.get("name") or binding["project_id"])[:200],
                                 "url": str(tab.get("url") or ""),
                                 # False for the opt-in explicit-tab binding: the
                                 # account is conditionally allowed, not verified.
                                 "account_verified": account_verified(binding)})
                except (ValueError, TypeError):
                    errors.append("FLOW_TARGET_INVALID_TAB")
        return {"tabs": tabs, "errors": errors}

    def _require_legacy_api_key(self) -> str:
        """Legacy REST (USE_BATCH_RPC=0) requires an operator-supplied GOOGLE_API_KEY."""
        key = (os.environ.get("GOOGLE_API_KEY") or _config.GOOGLE_API_KEY or GOOGLE_API_KEY or "").strip()
        if not key:
            raise RuntimeError(
                "GOOGLE_API_KEY is required for legacy REST endpoints (USE_BATCH_RPC=0). "
                "Set GOOGLE_API_KEY in the environment or use default USE_BATCH_RPC=1."
            )
        return key

    def _build_url(self, endpoint_key: str, **kwargs) -> str:
        """Build full legacy REST API URL."""
        path = ENDPOINTS[endpoint_key].format(**kwargs)
        sep = "&" if "?" in path else "?"
        return f"{GOOGLE_FLOW_API}{path}{sep}key={self._require_legacy_api_key()}"

    def _client_context(self, project_id: str, user_paygate_tier: str = "PAYGATE_TIER_TWO") -> dict:
        """Build clientContext with recaptcha placeholder."""
        return {
            "projectId": str(project_id),
            "recaptchaContext": {
                "applicationType": "RECAPTCHA_APPLICATION_TYPE_WEB",
                "token": "",  # Extension injects real token
            },
            "sessionId": f";{int(time.time() * 1000)}",
            "tool": "PINHOLE",
            "userPaygateTier": user_paygate_tier,
        }

    # ─── batchexecute transport ──────────────────────────────
    #
    # Flow's rewritten frontend signs every call with the session cookie plus a
    # per-page `at` token, and a generate also carries a single-use reCAPTCHA.
    # None of that can be replayed from here, so the agent builds the envelope
    # and the extension runs it inside a signed-in flow.google.com tab.

    @production_evidence.rpc
    async def batch_rpc(self, rpcid: str, freq: str,
                        captcha_action: str | None = None,
                        match: str | None = None,
                        timeout: float = 300, *, validation_only: bool = False) -> dict:
        """Run one batchexecute RPC in the Flow page. Returns the raw body.

        ``match`` asks the extension to cut the response down to an 800 UTF-16 code-unit
        window around that string before handing it back. The project listing
        is tens of megabytes for the one entry we want, and the cheapest place
        to throw the rest away is inside the tab. ``validation_only`` instead
        returns sanitized project-media RPC metadata, without the raw body.
        """
        params: dict = {"rpcid": rpcid, "freq": freq}
        if validation_only:
            if rpcid != fb.RPC_PROJECT_MEDIA or captcha_action:
                return {"error": "INVALID_RPC_VALIDATION"}
            params["validationOnly"] = True
        if captcha_action:
            params["captchaAction"] = captcha_action
        if match:
            params["match"] = match
        return await self._send("batch_rpc", params, timeout=timeout)

    async def _batch_payload(self, rpcid: str, freq: str,
                             captcha_action: str | None = None,
                             timeout: float = 300):
        """One RPC, unwrapped to its inner payload. Raises on anything else."""
        if rpcid in _SUBMIT_RPCS:
            # Last line of defence: even a caller that forgot the worker-level
            # brake cannot put a render on the wire while it is on. Read-only
            # rpcs (operation/media/project media) are never touched.
            render_gate.guard()
        result = await self.batch_rpc(rpcid, freq, captcha_action, timeout=timeout)
        if result.get("error") or (rpcid == fb.RPC_OPERATION and result.get('status', 200) != 200):
            from agent.services import rpc_evidence
            logger.warning("batch RPC %s failed before parse; raw: %s",
                           rpcid, rpc_evidence.describe_rpc_result(result))
            raise fb.FlowBatchError(f"{rpcid}: {result.get('error') or result.get('status')}")
        return fb.first_payload(result.get("data") or "", rpcid)

    def _batch_project_id(self, project_id: str) -> str:
        """The Flow project an RPC is scoped to.

        Flow Kit stores the Flow project uuid as the local project id, but a
        few call sites pass "0" or "" for project-less work; those fall back to
        the pinned FLOW_PROJECT_ID.
        """
        if project_id and self._UUID_RE.match(str(project_id)):
            return str(project_id)
        if FLOW_PROJECT_ID:
            return FLOW_PROJECT_ID
        raise fb.FlowBatchError(
            "NO_FLOW_PROJECT: every batchexecute call is scoped to a Flow project. "
            "Create one in the Flow UI and pin its uuid as FLOW_PROJECT_ID."
        )

    def _batch_image_model(self, override: str | None = None) -> str:
        # Read through the module: PATCH /api/models hot-reloads both of these.
        nickname = _config.DEFAULT_IMAGE_MODEL
        return fb.resolve_image_model(
            override or _config.IMAGE_MODELS.get(nickname) or nickname
        )

    def _batch_video_model(self, tier: str, gen_type: str, aspect_ratio: str) -> str:
        legacy = VIDEO_MODELS.get(tier, {}).get(gen_type, {}).get(aspect_ratio)
        return fb.resolve_video_model(legacy)

    def _remember_operation(self, operation_id: str, project_id: str):
        """Which project an operation belongs to — the listing lookup needs it.

        A poll record usually carries the project id, but old operations decay
        to a bare id, so keep our own note. Bounded: this is a cache, and the
        pinned project is always a workable fallback.
        """
        if not operation_id:
            return
        if len(self._operation_projects) > 512:
            self._operation_projects.clear()
            self._operation_media.clear()
            self._operation_polls.clear()
        self._operation_projects[operation_id] = project_id

    # ─── High-level API Methods ──────────────────────────────

    def flow_project_id(self, requested: str | None = None) -> str | None:
        """The Flow project to attach a new Flow Kit project to, if any.

        Project creation went with the labs.google tRPC endpoint the migration
        unauthenticated, so on the batch path a project is made once in the
        Flow UI and its uuid supplied here or pinned as FLOW_PROJECT_ID.
        """
        if requested and self._UUID_RE.match(requested):
            return requested
        return FLOW_PROJECT_ID or None

    async def create_project(self, project_title: str, tool_name: str = "PINHOLE") -> dict:
        if not USE_BATCH_RPC:
            return await self._legacy_create_project(project_title, tool_name)
        pid = self.flow_project_id()
        if not pid:
            return {"error": _UNSUPPORTED_CREATE_PROJECT}
        logger.info("Reusing pinned Flow project %s for '%s'", pid[:12], project_title)
        return {"status": 200, "data": {"projectId": pid}}

    async def generate_images(self, prompt: str, project_id: str,
                               aspect_ratio: str = "IMAGE_ASPECT_RATIO_PORTRAIT",
                               user_paygate_tier: str = "PAYGATE_TIER_TWO",
                               character_media_ids: list[str] = None,
                               image_model: str = None,
                               image_thinking: str = None,
                               image_resolution: str = None) -> dict:
        """Generate image(s).

        ``character_media_ids`` are attached as reference images, which is what
        keeps an entity the same across scenes. Response is shaped like the
        old REST one so the parsers downstream do not have to care which
        transport produced it.
        """
        if not USE_BATCH_RPC:
            return await self._legacy_generate_images(
                prompt, project_id, aspect_ratio, user_paygate_tier, character_media_ids)

        raw = ""
        result = {}
        stage = "request"
        use_async = os.environ.get("FLOW_IMAGE_ASYNC_RPC", "1").strip().lower() not in ("0", "false", "no", "off")
        try:
            pid = self._batch_project_id(project_id)
            model = self._batch_image_model(image_model)
            refs = list(character_media_ids or []) or None
            if use_async:
                return await self._generate_images_async(
                    prompt, pid, aspect_ratio, model, refs,
                    image_thinking=image_thinking, image_resolution=image_resolution,
                )
            freq = fb.image_request(
                prompt, pid, count=1, aspect=aspect_ratio,
                model=model, ref_media_ids=refs,
            )
            # Same as _batch_payload, but keeps the raw body: Google can answer
            # HTTP 200 with the rejection reason only there, and envelope
            # parsing drops it.
            stage = "transport"
            result = await self.batch_rpc(fb.RPC_GEN_IMAGE, freq, fb.CAPTCHA_IMAGE)
            if result.get("error") == IMAGE_PAUSED:
                return result
            if result.get("error"):
                raise fb.FlowBatchError(f"{fb.RPC_GEN_IMAGE}: {result['error']}")
            raw = result.get("data") or ""
            stage = "envelope"
            try:
                payload = fb.first_payload(raw, fb.RPC_GEN_IMAGE)
            except (fb.FlowBatchError, fb.RpcError) as e:
                code = _public_error_code(raw)
                if code:
                    raise fb.FlowBatchError(f"{code}: {e}") from e
                raise
        except Exception as e:
            _log_image_response(stage, result, raw, exc=e)
            return _batch_error(e)

        images = fb.read_images(payload)
        if not images:
            _log_image_response("no_image", result, raw)
            code = _public_error_code(raw)
            return {"status": 502, "error": f"{code}: Image generation returned no media url"
                    if code else "Image generation returned no media url"}
        resolved: list[fb.GeneratedImage] = []
        for img in images:
            if fb.MEDIA_HOST + "/image/" not in img.url:
                try:
                    urls = await self._batch_media_urls(img.media_id)
                    if urls.image:
                        img = fb.GeneratedImage(media_id=img.media_id, url=urls.image)
                except Exception as exc:
                    logger.warning("Failed to resolve signed image URL via %s for %s: %s",
                                   fb.RPC_MEDIA, img.media_id[:12], type(exc).__name__)
            resolved.append(img)
        return {"status": 200, "data": {"media": [_as_media_record(i) for i in resolved]}}

    async def _generate_images_async(self, prompt: str, project_id: str,
                                     aspect_ratio: str, model: str,
                                     ref_media_ids: list[str] | None,
                                     image_thinking: str | None = None,
                                     image_resolution: str | None = None) -> dict:
        """Submit image generation via `Z9cAtf`, poll via `iFxMud`, resolve CDN URL via `as29s`."""
        raw = ""
        result = {}
        stage = "request"
        try:
            freq = fb.image_async_request(
                prompt, project_id, count=1, aspect=aspect_ratio,
                model=model, ref_media_ids=ref_media_ids,
                thinking_level=image_thinking, resolution=image_resolution,
            )
            stage = "transport"
            result = await self.batch_rpc(fb.RPC_GEN_IMAGE_ASYNC, freq, fb.CAPTCHA_IMAGE)
            if result.get("error") == IMAGE_PAUSED:
                return result
            if result.get("error"):
                raise fb.FlowBatchError(f"{fb.RPC_GEN_IMAGE_ASYNC}: {result['error']}")
            raw = result.get("data") or ""
            stage = "envelope"
            try:
                payload = fb.first_payload(raw, fb.RPC_GEN_IMAGE_ASYNC)
            except (fb.FlowBatchError, fb.RpcError) as e:
                code = _public_error_code(raw)
                if code:
                    raise fb.FlowBatchError(f"{code}: {e}") from e
                raise
            media_ids = fb.read_image_async_submit(payload)
            if not media_ids:
                _log_image_response("no_image", result, raw)
                code = _public_error_code(raw)
                return {"status": 502, "error": f"{code}: Image generation returned no media id"
                        if code else "Image generation returned no media id"}
        except Exception as e:
            _log_image_response(stage, result, raw, exc=e)
            return _batch_error(e)

        # Poll `iFxMud` until every submitted media_id finishes or fails.
        poll_timeout = float(os.environ.get("FLOW_IMAGE_POLL_TIMEOUT", "180"))
        poll_interval = float(os.environ.get("FLOW_IMAGE_POLL_INTERVAL", "4"))
        deadline = time.monotonic() + poll_timeout
        completed: dict[str, fb.GeneratedImage] = {}
        pending_ids = list(media_ids)

        while pending_ids and time.monotonic() < deadline:
            if poll_interval > 0:
                await asyncio.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            poll_freq = fb.poll_image_request(pending_ids)
            poll_res = await self.batch_rpc(fb.RPC_POLL_IMAGE, poll_freq, timeout=60)
            if poll_res.get("error"):
                logger.warning("Image poll %s error (will retry until timeout): %s",
                               fb.RPC_POLL_IMAGE, poll_res.get("error"))
                continue
            poll_raw = poll_res.get("data") or ""
            try:
                poll_payload = fb.first_payload(poll_raw, fb.RPC_POLL_IMAGE)
            except (fb.FlowBatchError, fb.RpcError) as e:
                logger.warning("Image poll %s parse/rpc error: %s", fb.RPC_POLL_IMAGE, e)
                continue
            for entry in fb.read_image_poll(poll_payload):
                mid = entry["media_id"]
                if entry["failed"]:
                    err = entry.get("error") or _public_error_code(poll_raw) or "Image generation failed"
                    return {"status": 502, "error": f"operation failed: {err}"}
                if entry["done"] and mid in pending_ids:
                    url = entry.get("url") or ""
                    actual = dict(entry.get("actual") or {})
                    if fb.MEDIA_HOST + "/image/" not in url or (
                        (image_thinking or image_resolution)
                        and ("image_thinking" not in actual or "image_resolution" not in actual)
                    ):
                        try:
                            urls = await self._batch_media_urls(mid)
                            if urls.image:
                                url = urls.image
                            if urls.actual:
                                actual.update(urls.actual)
                        except Exception as exc:
                            logger.warning("Failed to resolve signed image URL via %s for %s: %s",
                                           fb.RPC_MEDIA, mid[:12], type(exc).__name__)
                    if url:
                        warning = fb.detect_image_downgrade(model, image_thinking, image_resolution, actual)
                        if warning:
                            logger.warning("Flow image config downgraded for %s: %s (actual=%s)",
                                           mid[:12], warning, actual)
                        completed[mid] = fb.GeneratedImage(
                            media_id=mid, url=url,
                            actual=actual or None, config_warning=warning,
                        )
                        pending_ids.remove(mid)

        if not completed:
            return {"status": 502, "error": f"Image polling timeout after {int(poll_timeout)}s"}
        ordered = [completed[mid] for mid in media_ids if mid in completed]
        return {"status": 200, "data": {"media": [_as_media_record(i) for i in ordered]}}

    async def edit_image(self, prompt: str, source_media_id: str,
                          project_id: str,
                          aspect_ratio: str = "IMAGE_ASPECT_RATIO_PORTRAIT",
                          user_paygate_tier: str = "PAYGATE_TIER_ONE",
                          character_media_ids: list[str] = None) -> dict:
        """Regenerate from an existing image plus any entity references.

        The REST path had a dedicated base-image input type; the new payload's
        reference slot was captured but a base-image variant of it was not, so
        here the source rides in as the first reference. In practice that
        conditions the result on the source rather than editing it in place —
        good enough for continuation scenes, not identical to the old edit.
        Capturing the real slot is the fix; see docs/CAPTURE.md.
        """
        if not USE_BATCH_RPC:
            return await self._legacy_edit_image(
                prompt, source_media_id, project_id, aspect_ratio,
                user_paygate_tier, character_media_ids)

        refs = [source_media_id] + [
            mid for mid in (character_media_ids or []) if mid != source_media_id
        ]
        return await self.generate_images(
            prompt=prompt, project_id=project_id, aspect_ratio=aspect_ratio,
            user_paygate_tier=user_paygate_tier, character_media_ids=refs,
        )

    async def generate_video(self, start_image_media_id: str, prompt: str,
                              project_id: str, scene_id: str,
                              aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                              end_image_media_id: str = None,
                              user_paygate_tier: str = "PAYGATE_TIER_TWO",
                              video_model_key: str | None = None) -> dict:
        """Submit an i2v generation. Returns operations for the poller.

        ``video_model_key=None`` keeps the tier/global-config resolver. An
        explicit key (Production's per-job snapshot) is used as-is and never
        consults or changes global model configuration.
        """
        render_gate.guard()
        if video_model_key is not None:
            return await self._generate_video_explicit(
                start_image_media_id, prompt, project_id, aspect_ratio,
                end_image_media_id, video_model_key)
        if not USE_BATCH_RPC:
            return await self._legacy_generate_video(
                start_image_media_id, prompt, project_id, scene_id,
                aspect_ratio, end_image_media_id, user_paygate_tier)

        if end_image_media_id:
            if not FLOW_ALLOW_DEGRADED:
                return {"error": _unsupported(
                    "start+end frame chaining",
                    "the new payload's end-image slot was never captured",
                )}
            logger.warning(
                "Scene %s: dropping end frame %s — chaining is not on the batch path, "
                "running plain i2v because FLOW_ALLOW_DEGRADED=1",
                str(scene_id)[:12], end_image_media_id[:12])

        gen_type = "start_end_frame_2_video" if end_image_media_id else "frame_2_video"
        try:
            pid = self._batch_project_id(project_id)
            freq = fb.video_request(
                prompt, pid, start_image_media_id, aspect=aspect_ratio,
                model=self._batch_video_model(user_paygate_tier, gen_type, aspect_ratio),
            )
            payload = await self._batch_payload(
                fb.RPC_GEN_VIDEO, freq, fb.CAPTCHA_VIDEO, timeout=120)
            operation = fb.read_operation(payload)
        except Exception as e:
            return _batch_error(e)

        self._remember_operation(operation.operation_id, pid)
        return {"status": 200, "data": {"operations": [_as_pending_operation(operation.operation_id)]}}

    @production_evidence.classified("submit_classification")
    async def _generate_video_explicit(self, start_image_media_id: str, prompt: str,
                                       project_id: str, aspect_ratio: str,
                                       end_image_media_id: str | None,
                                       model: str) -> dict:
        """Submit first-frame i2v with an explicit Veo or Omni model key.

        Unsupported combinations fail before any RPC. Veo and Omni first-frame
        share the RPC, receipt and poller; only the payload builder differs.
        """
        if not USE_BATCH_RPC:
            return {"error": "Invalid argument: an explicit video model requires the batch transport"}
        if end_image_media_id:
            return {"error": "Invalid argument: an explicit video model supports first-frame video only"}
        omni = _OMNI_I2V_MODEL.fullmatch(model)
        if model not in fb.VIDEO_MODELS and not omni:
            return {"error": f"Invalid argument: unsupported video model {model!r}"}
        try:
            pid = self._batch_project_id(project_id)
            if omni:
                freq = fb.omni_first_frame_request(
                    prompt, pid, start_image_media_id,
                    duration_s=int(omni.group(1)), aspect=aspect_ratio)
            else:
                freq = fb.video_request(
                    prompt, pid, start_image_media_id, aspect=aspect_ratio, model=model)
            payload = await self._batch_payload(
                fb.RPC_GEN_VIDEO, freq, fb.CAPTCHA_VIDEO, timeout=120)
            operation = fb.read_operation(payload)
        except Exception as e:
            return _batch_error(e)

        self._remember_operation(operation.operation_id, pid)
        return {"status": 200, "data": {"operations": [_as_pending_operation(operation.operation_id)]}}

    @production_evidence.classified("submit_classification", submit_rpc=fb.RPC_GEN_VIDEO_INGREDIENTS)
    async def generate_video_ingredients(self, source_media_id: str, prompt: str,
                                         project_id: str,
                                         ref_media_id: str | None = None,
                                         video_model_key: str = fb.OMNI_INGREDIENTS_MODEL) -> dict:
        """Narrow captured Ingredients lane; never use the generic r2v fallback.

        ``ref_media_id`` adds a second ingredient after the approved image; the
        result is only as faithful as that second reference, so it stays opt-in.
        ``video_model_key`` must be one of the captured Ingredients lanes.
        """
        render_gate.guard()
        if video_model_key not in fb.INGREDIENTS_MODELS:
            return {"error": f"Unsupported Ingredients model {video_model_key!r}"}
        if not USE_BATCH_RPC or not current_target.get():
            return {"error": "Ingredients requires batch transport and explicit Flow target"}
        if str(project_id) != current_target.get()['project_id']:
            return {"error": "FLOW_TARGET_PROJECT_MISMATCH"}
        try:
            pid = self._batch_project_id(project_id)
            freq = fb.omni_ingredients_request(prompt, pid, source_media_id, ref_media_id,
                                               model=video_model_key)
            payload = await self._batch_payload(
                fb.RPC_GEN_VIDEO_INGREDIENTS, freq, fb.CAPTCHA_VIDEO, timeout=120)
            operation = fb.read_operation(payload)
            if len(payload[2]) != 1 or not self._UUID_RE.fullmatch(str(operation.operation_id)):
                raise fb.FlowBatchError('Ingredients receipt must contain exactly one operation UUID')
        except Exception as e:
            return _batch_error(e)
        self._remember_operation(operation.operation_id, pid)
        return {"status": 200, "data": {"operations": [_as_pending_operation(operation.operation_id)]}}

    async def generate_video_from_references(self, reference_media_ids: list[str],
                                              prompt: str, project_id: str, scene_id: str,
                                              aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                                              user_paygate_tier: str = "PAYGATE_TIER_TWO") -> dict:
        """Generate video from multiple reference images (r2v)."""
        render_gate.guard()
        if not USE_BATCH_RPC:
            return await self._legacy_generate_video_from_references(
                reference_media_ids, prompt, project_id, scene_id,
                aspect_ratio, user_paygate_tier)

        if not FLOW_ALLOW_DEGRADED:
            return {"error": _unsupported(
                "reference-to-video (r2v)",
                "its payload was never captured off the new UI",
            )}
        if not reference_media_ids:
            return {"error": "No reference media_ids for r2v"}
        logger.warning(
            "Scene %s: r2v is not on the batch path — running i2v off the first "
            "reference %s because FLOW_ALLOW_DEGRADED=1",
            str(scene_id)[:12], reference_media_ids[0][:12])
        return await self.generate_video(
            start_image_media_id=reference_media_ids[0], prompt=prompt,
            project_id=project_id, scene_id=scene_id, aspect_ratio=aspect_ratio,
            user_paygate_tier=user_paygate_tier,
        )

    async def upscale_video(self, media_id: str, scene_id: str,
                             aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                             resolution: str = "VIDEO_RESOLUTION_4K") -> dict:
        """Upscale a video."""
        if not USE_BATCH_RPC:
            return await self._legacy_upscale_video(media_id, scene_id, aspect_ratio, resolution)
        return {"error": _unsupported(
            "video upscale",
            "no upsampler rpc appears in the new frontend's captures",
        )}

    async def check_video_status(self, operations: list[dict],
                                 project_id: str | None = None,
                                 request_id: str | None = None) -> dict:
        """One poll round for each submitted operation.

        Three signals have to agree before a clip can be downloaded, and they
        arrive out of order:

        * the operation poll says how the job is going — but it can sit at no
          status at all on a job that finished, and a "Media not found."
          complaint on it is survivable rather than fatal;
        * the project listing is what actually gains a media id;
        * the media record serves the poster image first and grows the
          ``/video/`` url in later.

        So an operation only reports SUCCESSFUL once there is a video url.
        Everything short of that is PENDING, and the caller's own poll loop
        owns the timeout.

        ``project_id`` is the Flow project the operations belong to, as
        persisted by the caller (see ``_find_operation_media``): a resumed
        operation cannot be looked up in a listing nobody scoped.
        """
        if not USE_BATCH_RPC:
            return await self._legacy_check_video_status(operations)

        out = []
        for entry in operations or []:
            op_id = (entry.get("operation") or {}).get("name") or entry.get("name") or ""
            if not op_id:
                out.append({"operation": {}, "status": "MEDIA_GENERATION_STATUS_FAILED",
                            "error": "operation carried no name"})
                continue
            try:
                out.append(await self._poll_batch_operation(op_id, project_id, request_id=request_id))
            except Exception as e:
                # A hiccup on one poll round costs a round, not the job.
                logger.warning("Operation %s poll failed: %s", op_id[:20], e)
                out.append(_as_pending_operation(op_id, error=str(e)))
        return {"status": 200, "data": {"operations": out}}

    @production_evidence.classified("poll_classification")
    async def _poll_batch_operation(self, operation_id: str,
                                    project_id: str | None = None,
                                    request_id: str | None = None) -> dict:
        media_id = self._operation_media.get(operation_id)
        complaint = None

        if project_id:
            # The caller's project is the operation's persisted scope: remember it
            # before the listing is consulted, so a restart that emptied the cache
            # does not turn verification into an endless, unscoped poll.
            self._remember_operation(operation_id, project_id)

        if not media_id:
            media_id, complaint, media_not_found, confirmed_missing = await self._find_operation_media(operation_id)
            if not media_id:
                pending = _as_pending_operation(operation_id, error=complaint)
                if confirmed_missing:
                    pending['confirmed_media_missing'] = True
                elif media_not_found:
                    # The operation endpoint explicitly said "Media not found",
                    # but the project listing could not confirm absence. This is
                    # diagnostic only; retirement uses the submit deadline.
                    pending['media_not_found'] = True
                return pending
            self._operation_media[operation_id] = media_id

        # Persist the matching media ID before requesting its video URL. Near
        # the batch's cutoff, that URL RPC may exceed the remaining budget;
        # timely media gets the max(300s, batch cutoff) window from submitted_at.
        if request_id:
            from agent.db import production_video_abandon
            await production_video_abandon.note_media(request_id, operation_id, media_id)

        try:
            urls = await self._batch_media_urls(media_id)
        except fb.RpcError as exc:
            if (exc.rpcid != fb.RPC_MEDIA or not isinstance(exc.detail, list)
                    or not exc.detail or type(exc.detail[0]) is not int or exc.detail[0] != 5):
                raise
            # Refresh only this operation after a media-not-found response.
            # Leave the next media read to the caller's existing bounded poll loop.
            if self._operation_media.get(operation_id) == media_id:
                self._operation_media.pop(operation_id, None)
            scope = self._operation_projects.get(operation_id)
            if scope:
                refreshed = await self._media_id_for(operation_id, scope)
                if refreshed and refreshed != media_id:
                    self._operation_media[operation_id] = refreshed
            return _as_pending_operation(operation_id, error=str(exc))
        if not urls.video:
            # The id landed but the clip is still being written; downloading
            # now would save the poster still instead of the video.
            return _as_pending_operation(operation_id, error=complaint, media_id=media_id)

        # The media id stays cached rather than being cleared here: a batch
        # with several operations re-polls the finished ones alongside the
        # pending ones, and a cleared entry would report them PENDING again.
        # Growth is bounded by _remember_operation.
        return {
            "operation": {
                "name": operation_id,
                "metadata": {"video": {"mediaId": media_id, "fifeUrl": urls.video}},
            },
            "status": "MEDIA_GENERATION_STATUS_SUCCESSFUL",
        }

    async def _find_operation_media(self, operation_id: str,
                                    project_id: str | None = None) -> tuple[str | None, str | None, bool, bool]:
        """Ask the operation how it is going, then the listing where its media is.

        The listing is the authority — the poll has been seen to never report a
        finished job the listing already knows about — but it is also the
        expensive call, so it is only consulted when the poll says something
        happened, when the poll is unreadable, or every third round regardless.

        The listing is scoped by the operation's project. Three sources answer,
        in order: our own note from the submit, the caller's persisted scope
        (``check_video_status(project_id=...)`` — the only one that survives a
        restart), and the pinned fallback. An operation resumed after a restart
        decays to a bare id, so without that persisted scope a finished render
        could never be found and verification would poll forever.
        """
        rounds = self._operation_polls.get(operation_id, 0) + 1
        self._operation_polls[operation_id] = rounds

        project_id = self._operation_projects.get(operation_id) or project_id or FLOW_PROJECT_ID
        complaint = None
        missing = False
        worth_looking = rounds % 3 == 0
        try:
            operation = fb.read_operation(
                await self._batch_payload(
                    fb.RPC_OPERATION, fb.operation_request(operation_id), timeout=60)
            )
            complaint = operation.error
            missing = bool(operation.operation_id == operation_id and project_id
                           and operation.project_id == project_id and not operation.done
                           and (complaint or '').strip().rstrip('.').lower() == 'media not found')
            project_id = operation.project_id or project_id
            if project_id:
                self._remember_operation(operation_id, project_id)
            worth_looking = worth_looking or operation.done or operation.complained
        except Exception as e:
            # An operation that has decayed to a bare id still shows up in the
            # listing, so a failed poll is a reason to look there, not to stop.
            logger.debug("Operation %s poll unreadable (%s), trying the listing",
                         operation_id[:20], e)
            worth_looking = True

        if not worth_looking:
            return None, complaint, False, False
        if not project_id:
            return None, "no project id for the listing lookup", False, False
        found, absent = await self._lookup_operation_media(operation_id, project_id)
        media_not_found = missing and not found
        return found, complaint, media_not_found, media_not_found and absent

    @production_evidence.classified("media_lookup")
    async def _media_id_for(self, operation_id: str, project_id: str) -> str | None:
        return (await self._lookup_operation_media(operation_id, project_id))[0]

    async def _lookup_operation_media(self, operation_id: str, project_id: str) -> tuple[str | None, bool]:
        """Find an operation's media id in the project listing.

        Asks the extension for an 800-byte window around the operation id
        rather than the whole listing — that payload is past 17 MB and grows
        with every generation, so anything that ships it whole gets truncated
        and loses roughly half of all lookups.
        """
        result = await self.batch_rpc(
            fb.RPC_PROJECT_MEDIA, fb.project_media_request(project_id),
            match=operation_id, timeout=120,
        )
        if result.get("error") or result.get('status', 200) != 200:
            raise fb.FlowBatchError(f"{fb.RPC_PROJECT_MEDIA}: {result.get('error') or result.get('status')}")
        raw = result.get("data") or ""
        media_id = fb.find_media_id_in_text(raw, operation_id)
        if not media_id and raw.lstrip().startswith(")]}"):
            # an extension that cannot filter hands back the whole envelope
            try:
                media_id = fb.find_media_id(
                    fb.first_payload(raw, fb.RPC_PROJECT_MEDIA), operation_id)
            except (fb.FlowBatchError, fb.RpcError, json.JSONDecodeError):
                media_id = None
        matched = result.get('matched')
        verified = result.get('listingVerified') is True
        classification = ('MEDIA_ID_FOUND' if media_id else
                          'OPERATION_ID_MATCHED_MEDIA_UNREADABLE' if matched is True else
                          'OPERATION_ID_NOT_IN_LISTING' if matched is False and verified else
                          'LISTING_LOOKUP_UNRESOLVED')
        production_evidence.write('media_lookup', rpc=fb.RPC_PROJECT_MEDIA,
                                  media_id=production_evidence.uid(media_id), matched=matched,
                                  listingVerified=verified, classification=classification)
        return media_id, result.get('status') == 200 and result.get('listingVerified') is True and raw == ''

    async def _batch_media_urls(self, media_id: str) -> "fb.MediaUrls":
        payload = await self._batch_payload(
            fb.RPC_MEDIA, fb.media_request(media_id), timeout=60)
        return fb.read_media_urls(payload, media_id)

    async def get_credits(self) -> dict:
        """Get user credits and tier.

        The new frontend has no captured credits rpc, and the tier no longer
        selects a model — aspect is its own slot and the model names are
        fixed — so on the batch path this answers with the configured default
        rather than pretending to know.
        """
        if not USE_BATCH_RPC:
            return await self._legacy_get_credits()
        return {"status": 200, "data": {
            "userPaygateTier": DEFAULT_PAYGATE_TIER,
            "note": "batchexecute path: tier is configured (DEFAULT_PAYGATE_TIER), not fetched",
        }}

    async def validate_media_id(self, media_id: str) -> bool:
        """Check if a mediaId is still valid."""
        result = await self.get_media(media_id)
        status = result.get("status", 500)
        return isinstance(status, int) and status == 200

    async def get_media(self, media_id: str) -> dict:
        """Fetch a media record, which is where a fresh signed url lives."""
        if not USE_BATCH_RPC:
            return await self._legacy_get_media(media_id)
        try:
            urls = await self._batch_media_urls(media_id)
        except Exception as e:
            return _batch_error(e)
        if not urls.video and not urls.image:
            return {"status": 404, "error": f"No urls for media {media_id}"}
        data: dict = {}
        if urls.video:
            data["video"] = {"fifeUrl": urls.video}
        if urls.image:
            data["image"] = {"fifeUrl": urls.image}
        return {"status": 200, "data": data}

    async def upload_image(self, image_base64: str, mime_type: str = "image/jpeg",
                            project_id: str = "", file_name: str = "image.jpg") -> dict:
        """Upload an image into the project so it can be used as a reference."""
        if not USE_BATCH_RPC:
            return await self._legacy_upload_image(image_base64, mime_type, project_id, file_name)
        try:
            pid = self._batch_project_id(project_id)
            payload = await self._batch_payload(
                fb.RPC_UPLOAD_IMAGE,
                fb.upload_request(image_base64, pid, mime_type, file_name),
                fb.CAPTCHA_IMAGE, timeout=120,
            )
            media_id = fb.read_uploaded_media_id(payload)
        except Exception as e:
            if str(e) == f'{fb.RPC_UPLOAD_IMAGE}: {IMAGE_PAUSED}':
                return {"error": IMAGE_PAUSED}
            return _batch_error(e)
        return {"status": 200, "data": {"media": {"name": media_id}}, "_mediaId": media_id}

    # ─── Legacy REST methods (aisandbox-pa, pre-migration) ───

    async def _legacy_create_project(self, project_title: str, tool_name: str = "PINHOLE") -> dict:
        """Create a project on Google Flow via tRPC endpoint.

        Returns the full response including projectId.
        """
        url = "https://labs.google/fx/api/trpc/project.createProject"
        body = {"json": {"projectTitle": project_title, "toolName": tool_name}}

        return await self._send("trpc_request", {
            "url": url,
            "method": "POST",
            "headers": {
                "content-type": "application/json",
                "accept": "*/*",
            },
            "body": body,
        }, timeout=30)

    async def _legacy_generate_images(self, prompt: str, project_id: str,
                               aspect_ratio: str = "IMAGE_ASPECT_RATIO_PORTRAIT",
                               user_paygate_tier: str = "PAYGATE_TIER_TWO",
                               character_media_ids: list[str] = None) -> dict:
        """Generate image(s).

        If character_media_ids is provided, uses edit_image flow (batchGenerateImages
        with imageInputs) — same endpoint, but includes character references.
        Without characters, uses plain generate_images.

        Response structure:
            data.media[].name = mediaId (used for video gen)
        """
        ts = int(time.time() * 1000)
        ctx = self._client_context(project_id, user_paygate_tier)

        request_item = {
            "clientContext": {**ctx, "sessionId": f";{ts}"},
            "seed": ts % 1000000,
            "structuredPrompt": {"parts": [{"text": prompt}]},
            "imageAspectRatio": aspect_ratio,
            "imageModelName": IMAGE_MODELS["NANO_BANANA_PRO"],
        }

        # Add character references if provided (edit_image flow)
        if character_media_ids:
            request_item["imageInputs"] = [
                {"name": mid, "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"}
                for mid in character_media_ids
            ]

        batch_id = f"{uuid.uuid4()}" if character_media_ids else None
        body = {
            "clientContext": ctx,
            "requests": [request_item],
        }
        if batch_id:
            body["mediaGenerationContext"] = {"batchId": batch_id}
            body["useNewMedia"] = True

        url = self._build_url("generate_images", project_id=project_id)
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
            "captchaAction": "IMAGE_GENERATION",
        })

    async def _legacy_edit_image(self, prompt: str, source_media_id: str,
                          project_id: str,
                          aspect_ratio: str = "IMAGE_ASPECT_RATIO_PORTRAIT",
                          user_paygate_tier: str = "PAYGATE_TIER_ONE",
                          character_media_ids: list[str] = None) -> dict:
        """Edit an existing image using IMAGE_INPUT_TYPE_BASE_IMAGE.

        If character_media_ids is provided, appends them as IMAGE_INPUT_TYPE_REFERENCE
        after the base image. Order: [base_image, char_A, char_B, ...].
        This helps Google Flow detect characters for consistent edits.
        """
        ts = int(time.time() * 1000)
        ctx = self._client_context(project_id, user_paygate_tier)

        image_inputs = [
            {"name": source_media_id, "imageInputType": "IMAGE_INPUT_TYPE_BASE_IMAGE"}
        ]
        if character_media_ids:
            for mid in character_media_ids:
                image_inputs.append({"name": mid, "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"})

        request_item = {
            "clientContext": {**ctx, "sessionId": f";{ts}"},
            "seed": ts % 1000000,
            "structuredPrompt": {"parts": [{"text": prompt}]},
            "imageAspectRatio": aspect_ratio,
            "imageModelName": IMAGE_MODELS["NANO_BANANA_PRO"],
            "imageInputs": image_inputs,
        }

        body = {
            "clientContext": ctx,
            "mediaGenerationContext": {"batchId": f"{uuid.uuid4()}"},
            "useNewMedia": True,
            "requests": [request_item],
        }

        url = self._build_url("generate_images", project_id=project_id)
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
            "captchaAction": "IMAGE_GENERATION",
        })

    async def _legacy_generate_video(self, start_image_media_id: str, prompt: str,
                              project_id: str, scene_id: str,
                              aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                              end_image_media_id: str = None,
                              user_paygate_tier: str = "PAYGATE_TIER_TWO") -> dict:
        """Generate video from start image (i2v).

        Two sub-types:
        - frame_2_video (i2v): startImage only
        - start_end_frame_2_video (i2v_fl): startImage + endImage (for scene chaining)
        """
        gen_type = "start_end_frame_2_video" if end_image_media_id else "frame_2_video"
        model_key = VIDEO_MODELS.get(user_paygate_tier, {}).get(gen_type, {}).get(aspect_ratio)

        if not model_key:
            return {"error": f"No model for tier={user_paygate_tier} type={gen_type} ratio={aspect_ratio}"}

        request = {
            "aspectRatio": aspect_ratio,
            "seed": int(time.time()) % 10000,
            "textInput": {"structuredPrompt": {"parts": [{"text": prompt}]}},
            "videoModelKey": model_key,
            "startImage": {"mediaId": start_image_media_id},
            "metadata": {"sceneId": scene_id},
        }

        if end_image_media_id:
            request["endImage"] = {"mediaId": end_image_media_id}

        endpoint_key = "generate_video_start_end" if end_image_media_id else "generate_video"
        body = {
            "mediaGenerationContext": {"batchId": f"{uuid.uuid4()}"},
            "clientContext": self._client_context(project_id, user_paygate_tier),
            "requests": [request],
            "useV2ModelConfig": True,
        }

        url = self._build_url(endpoint_key)
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
            "captchaAction": "VIDEO_GENERATION",
        }, timeout=60)  # Submit only — polling is separate

    async def _legacy_generate_video_from_references(self, reference_media_ids: list[str],
                                              prompt: str, project_id: str, scene_id: str,
                                              aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                                              user_paygate_tier: str = "PAYGATE_TIER_TWO") -> dict:
        """Generate video from multiple reference images (r2v).

        Uses referenceImages instead of startImage — the model composes
        a video from all provided reference character images.

        Args:
            reference_media_ids: List of character media_ids (from uploadImage)
        """
        gen_type = "reference_frame_2_video"
        model_key = VIDEO_MODELS.get(user_paygate_tier, {}).get(gen_type, {}).get(aspect_ratio)

        if not model_key:
            return {"error": f"No model for tier={user_paygate_tier} type={gen_type} ratio={aspect_ratio}"}

        request = {
            "aspectRatio": aspect_ratio,
            "seed": int(time.time()) % 10000,
            "textInput": {"structuredPrompt": {"parts": [{"text": prompt}]}},
            "videoModelKey": model_key,
            "referenceImages": [
                {"mediaId": mid, "imageUsageType": "IMAGE_USAGE_TYPE_ASSET"}
                for mid in reference_media_ids
            ],
            "metadata": {},
        }

        body = {
            "mediaGenerationContext": {"batchId": f"{uuid.uuid4()}"},
            "clientContext": self._client_context(project_id, user_paygate_tier),
            "requests": [request],
            "useV2ModelConfig": True,
        }

        url = self._build_url("generate_video_references")
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
            "captchaAction": "VIDEO_GENERATION",
        }, timeout=60)

    async def _legacy_upscale_video(self, media_id: str, scene_id: str,
                             aspect_ratio: str = "VIDEO_ASPECT_RATIO_PORTRAIT",
                             resolution: str = "VIDEO_RESOLUTION_4K") -> dict:
        """Upscale a video."""
        model_key = UPSCALE_MODELS.get(resolution, "veo_3_1_upsampler_4k")

        body = {
            "clientContext": {
                "sessionId": f";{int(time.time() * 1000)}",
                "recaptchaContext": {
                    "applicationType": "RECAPTCHA_APPLICATION_TYPE_WEB",
                    "token": "",
                },
            },
            "requests": [{
                "aspectRatio": aspect_ratio,
                "resolution": resolution,
                "seed": int(time.time()) % 100000,
                "metadata": {"sceneId": scene_id},
                "videoInput": {"mediaId": media_id},
                "videoModelKey": model_key,
            }],
        }

        url = self._build_url("upscale_video")
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
            "captchaAction": "VIDEO_GENERATION",
        }, timeout=60)

    async def _legacy_check_video_status(self, operations: list[dict]) -> dict:
        """Check status of video generation operations."""
        body = {"operations": operations}
        url = self._build_url("check_video_status")
        return await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
        }, timeout=30)  # No captcha needed

    async def _legacy_get_credits(self) -> dict:
        """Get user credits and tier."""
        url = self._build_url("get_credits")
        return await self._send("api_request", {
            "url": url,
            "method": "GET",
            "headers": random_headers(),
        }, timeout=15)

    async def _legacy_get_media(self, media_id: str) -> dict:
        """Fetch media metadata from Google Flow.

        Returns the raw API response which contains a fresh signed URL
        in data.fifeUrl or data.servingUri.
        """
        url = f"{GOOGLE_FLOW_API}/v1/media/{media_id}?key={self._require_legacy_api_key()}&clientContext.tool=PINHOLE"
        return await self._send("api_request", {
            "url": url,
            "method": "GET",
            "headers": random_headers(),
        }, timeout=15)

    async def _legacy_upload_image(self, image_base64: str, mime_type: str = "image/jpeg",
                            project_id: str = "", file_name: str = "image.jpg") -> dict:
        """Upload an image for use as start/end frame.

        Uses /v1/flow/uploadImage endpoint.
        Response: {media: {name: "uuid", ...}, workflow: {...}}
        We store media.name as the mediaId for video generation.
        """
        body = {
            "clientContext": {
                "projectId": project_id,
                "tool": "PINHOLE",
            },
            "fileName": file_name,
            "imageBytes": image_base64,
            "isHidden": False,
            "isUserUploaded": True,
            "mimeType": mime_type,
        }

        url = self._build_url("upload_image")
        result = await self._send("api_request", {
            "url": url,
            "method": "POST",
            "headers": random_headers(),
            "body": body,
        }, timeout=60)

        # Extract media.name for convenience (used as mediaId in video gen)
        if not _is_ws_error(result):
            data = result.get("data", {})
            if isinstance(data, dict):
                media = data.get("media", {})
                if isinstance(media, dict) and media.get("name"):
                    result["_mediaId"] = media["name"]

        return result

# ─── Response shaping ────────────────────────────────────────
#
# The batch path answers in Flow's positional arrays; everything downstream
# reads the old REST shapes. These put one back on the other so the parsers,
# the poller and the DB writers never learn which transport ran.

_CAPTURE_HINT = "see docs/CAPTURE.md to record its payload off the new UI"

_UNSUPPORTED_CREATE_PROJECT = (
    "NO_FLOW_PROJECT: Flow's project.createProject endpoint went with the September 2026 "
    "migration, so Flow Kit cannot create one. Make a project in the Flow UI, then either "
    "pass its uuid as flow_project_id or pin it as FLOW_PROJECT_ID."
)


def _unsupported(feature: str, why: str) -> str:
    return f"UNSUPPORTED_ON_BATCH_API: {feature} — {why}; {_CAPTURE_HINT}."


#: Google's application-level rejection codes, e.g. PUBLIC_ERROR_UNUSUAL_ACTIVITY.
_PUBLIC_ERROR = re.compile(r"PUBLIC_ERROR_[A-Z_]+")


def _public_error_code(raw: str) -> str | None:
    """The first Google ``PUBLIC_ERROR_*`` code in a raw response body, if any."""
    match = _PUBLIC_ERROR.search(raw) if isinstance(raw, str) else None
    return match.group(0) if match else None


#: Omni first-frame I2V keys the Stage 2A builder accepts (720p).
_OMNI_I2V_MODEL = re.compile(r"abra_i2v_(4|6|8|10)s")

#: Rpcs that create a new video render; the runtime brake refuses these only.
_SUBMIT_RPCS = frozenset({fb.RPC_GEN_VIDEO, fb.RPC_GEN_VIDEO_TEXT, fb.RPC_GEN_VIDEO_INGREDIENTS})


def _batch_error(exc: Exception) -> dict:
    """An exception from the batch path, in the error shape callers expect."""
    from agent.db.production_auto_retry import VIDEO_RETRY_WAIT
    if isinstance(exc, fb.FlowBatchError) and str(exc).partition(': ')[2] == VIDEO_RETRY_WAIT:
        return {"error": VIDEO_RETRY_WAIT}
    return {"status": 502, "error": f"{type(exc).__name__}: {exc}"}


def _log_image_response(stage: str, result: dict, raw: str, exc: Exception | None = None) -> None:
    # Correlate with ext/callback without logging Flow payloads or signed URLs.
    if not isinstance(result, dict):
        result = {}
    response_id = result.get("id")
    status = result.get("status")
    public_error = _public_error_code(raw)
    rpc_error = None
    if isinstance(exc, fb.RpcError):
        rpc_error = repr(exc.detail)[:120]
    elif exc is not None:
        cause = exc.__cause__
        if isinstance(cause, fb.RpcError):
            rpc_error = repr(cause.detail)[:120]
        else:
            rpc_error = type(exc).__name__
    logger.warning(
        "Flow image result missing: stage=%s callback=%s status=%s response_chars=%d public_error=%s rpc_error=%s",
        stage,
        response_id[:8] if isinstance(response_id, str) and FlowClient._UUID_RE.fullmatch(response_id) else "none",
        status if type(status) is int and 100 <= status <= 599 else None,
        len(raw) if isinstance(raw, str) else 0,
        public_error or "none",
        rpc_error or "none",
    )


def _as_media_record(image: "fb.GeneratedImage") -> dict:
    """One generated image, in the REST response's `media[]` shape."""
    generated: dict = {"mediaId": image.media_id, "fifeUrl": image.url}
    if image.actual:
        generated["actualConfig"] = image.actual
    if image.config_warning:
        generated["configWarning"] = image.config_warning
    return {"name": image.media_id, "image": {"generatedImage": generated}}


def _as_pending_operation(operation_id: str, error: str | None = None,
                          media_id: str | None = None) -> dict:
    """An operation that has not produced a fetchable clip yet.

    ``error`` is carried, not acted on: a poll complaint is a diagnostic that
    finished jobs also report, so it exists to make a timeout message useful.
    """
    entry: dict = {
        "operation": {"name": operation_id},
        "status": "MEDIA_GENERATION_STATUS_PENDING",
    }
    if media_id:
        entry["operation"]["metadata"] = {"video": {"mediaId": media_id}}
    if error:
        entry["complaint"] = error
    return entry



def _is_ws_error(result: dict) -> bool:
    return bool(result.get("error")) or (isinstance(result.get("status"), int) and result["status"] >= 400)


# Singleton
_client: Optional[FlowClient] = None


def get_flow_client() -> FlowClient:
    global _client
    if _client is None:
        _client = FlowClient()
    return _client
