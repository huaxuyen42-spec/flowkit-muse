"""Thin HTTP client for the Google Vids LAB API (Hybrid Task 02A).

Contract verified against the LAB source at checkpoint
`vids-e2e-pass-20261025` (commit 2c7c916, read-only):

- POST /api/tasks/create            multipart form: prompt, engine="vids",
  task_type="video", model ("Omni (1080p)"/"Omni (720p)"), start_image file,
  aspect_ratio ("9:16"/"16:9"), duration_sec (3..10), assigned_profile_id.
  The LAB validates the profile itself (400 when missing/disabled) and
  answers {"id": "task_…", "status": "queued", …}.
- GET  /api/tasks/{task_id}         status: queued, dispatching, running,
  verifying, completed, failed, retry_wait, cancelled; error_code,
  error_message, video_url.
- GET  /api/tasks/{task_id}/download  the produced MP4 (video/mp4).

FlowKit never stores LAB cookies/tokens; the LAB owns every Google account
credential. Transport failures raise VidsLabOffline so the adapter can keep
an UNKNOWN/unconfirmed submission distinct from a real LAB FAILED.
"""
import httpx

from agent.config import VIDS_LAB_TIMEOUT, VIDS_LAB_URL


class VidsLabError(ValueError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class VidsLabOffline(VidsLabError):
    """The LAB could not be reached; nothing is known about a possibly sent request."""


class VidsLabRejected(VidsLabError):
    """The LAB answered with an HTTP error (4xx/5xx)."""


class VidsTaskMissing(VidsLabRejected):
    """The LAB answered 404 for this task id."""


class VidsLabScopeUnsupported(VidsLabError):
    """The connected LAB predates scoped scheduling; FlowKit must fail closed
    instead of falling back to a global scheduler that could dispatch foreign tasks."""


# FlowKit model literal → the exact LAB model string the Vids worker keys on
# ("1080" in model ⇒ it drives the native 1080p setting; see vids_worker.py).
LAB_MODEL = {'OMNI_1080P': 'Omni (1080p)', 'OMNI_720P': 'Omni (720p)'}


class VidsLabClient:
    def __init__(self, base_url=None, timeout=None, transport=None):
        self._base_url = base_url or VIDS_LAB_URL
        self._timeout = timeout or VIDS_LAB_TIMEOUT
        self._transport = transport  # test seam: httpx.MockTransport

    def _client(self):
        return httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout, transport=self._transport)

    async def _request(self, method, path, **kwargs):
        try:
            async with self._client() as client:
                response = await client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            raise VidsLabOffline(f'Google Vids LAB không kết nối được ({self._base_url}).') from exc
        if response.status_code >= 400:
            detail = response.text[:300]
            if response.status_code == 404:
                raise VidsTaskMissing('LAB báo task không tồn tại.', 404)
            raise VidsLabRejected(f'LAB trả lỗi HTTP {response.status_code}: {detail}', response.status_code)
        return response

    async def profiles(self):
        response = await self._request('GET', '/api/profiles')
        data = response.json()
        if not isinstance(data, list):
            raise VidsLabRejected('LAB trả danh sách profile không đúng định dạng.', response.status_code)
        return data

    async def create_task(self, *, prompt, model, aspect_ratio, duration_sec,
                          profile_id, image_bytes, image_filename='reference.png'):
        response = await self._request('POST', '/api/tasks/create',
                                       data={'prompt': prompt, 'engine': 'vids', 'task_type': 'video',
                                             'model': model, 'aspect_ratio': aspect_ratio,
                                             'duration_sec': str(duration_sec),
                                             'assigned_profile_id': profile_id},
                                       files={'start_image': (image_filename, image_bytes)})
        payload = response.json()
        task_id = payload.get('id') if isinstance(payload, dict) else None
        if not task_id:
            raise VidsLabRejected('LAB không trả task id cho yêu cầu tạo video.', response.status_code)
        return payload

    async def task(self, lab_task_id):
        response = await self._request('GET', f'/api/tasks/{lab_task_id}')
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get('id'):
            raise VidsLabRejected('LAB trả chi tiết task không đúng định dạng.', response.status_code)
        return payload

    async def download(self, lab_task_id):
        response = await self._request('GET', f'/api/tasks/{lab_task_id}/download')
        return response.content, response.headers.get('content-type', '')

    async def cancel_task(self, lab_task_id):
        """Cancel a task the LAB has not started yet. The LAB refuses (409) once
        a worker owns it, so a 'cancelled' answer is its confirmation that no
        generation was sent."""
        response = await self._request('POST', f'/api/tasks/{lab_task_id}/cancel')
        try:
            payload = response.json()
        except ValueError:
            raise VidsLabRejected('LAB trả kết quả hủy task không đúng định dạng.',
                                  response.status_code) from None
        task = payload.get('task') if isinstance(payload, dict) else None
        if not isinstance(task, dict) or task.get('status') != 'cancelled':
            raise VidsLabRejected('LAB trả kết quả hủy task không đúng định dạng.',
                                  response.status_code)
        return payload

    # --- Scoped scheduler (one FlowKit turn) ---------------------------------
    # FlowKit never enables the LAB's global scheduler; these three calls are
    # the only scheduler surface it uses. An older LAB answers 404 for them and
    # the caller must fail closed (VidsLabScopeUnsupported).

    async def scheduler_scope(self):
        try:
            response = await self._request('GET', '/api/scheduler/scope')
        except VidsTaskMissing as exc:
            raise VidsLabScopeUnsupported(
                'LAB chưa hỗ trợ scheduler theo phạm vi; không bật scheduler toàn cục.') from exc
        payload = response.json()
        if not isinstance(payload, dict):
            raise VidsLabScopeUnsupported('LAB trả trạng thái scheduler không đúng định dạng.')
        return payload

    async def start_scheduler_scope(self, task_ids, owner=None, max_concurrent_generations=None):
        payload = {'task_ids': list(task_ids), 'owner': owner}
        if max_concurrent_generations is not None:
            payload['max_concurrent_generations'] = int(max_concurrent_generations)
        try:
            response = await self._request('POST', '/api/scheduler/start', json=payload)
        except VidsTaskMissing as exc:
            raise VidsLabScopeUnsupported(
                'LAB chưa hỗ trợ scheduler theo phạm vi; không bật scheduler toàn cục.') from exc
        return response.json()

    async def set_scheduler_limit(self, owner, max_concurrent_generations):
        try:
            response = await self._request('POST', '/api/scheduler/limit',
                                           json={'owner': owner,
                                                 'max_concurrent_generations': int(max_concurrent_generations)})
        except VidsTaskMissing as exc:
            raise VidsLabScopeUnsupported(
                'LAB chưa hỗ trợ đổi số video tạo đồng thời khi đang chạy.') from exc
        return response.json()

    async def stop_scheduler_scope(self, owner):
        try:
            response = await self._request('POST', '/api/scheduler/stop-scope', json={'owner': owner})
        except VidsTaskMissing as exc:
            raise VidsLabScopeUnsupported(
                'LAB chưa hỗ trợ scheduler theo phạm vi.') from exc
        return response.json()
