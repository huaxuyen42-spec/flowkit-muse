"""Thin HTTP client for the local muse2api gateway (Flow x Muse lane).

Contract: fork czg86389-hub/muse2api, branch flowkit-patch (commit 8f39853),
test tests/test_flowkit_video_contract.py in that repo.

- POST /v1/videos  JSON {prompt, images[data URL], duration, size, account_id}
  + header Idempotency-Key. A pinned account runs exactly once (no rotation,
  retry or hedge). 409 = unknown/disabled account or key reused differently.
- GET  /v1/videos/{id}  status queued|processing|completed|failed, plus
  error_code, sent, account, result{filename,bytes}.
- GET  /v1/media/{filename}  the produced file (no auth).
- GET  /admin/accounts  pool with ok/enabled/busy/quota (cached).

FlowKit keeps only the gateway API key (environment); it never sees Muse cookies.
Transport failures raise MuseGatewayOffline so the caller can keep a possibly
sent request distinct from a confirmed answer.
"""
import base64
import re
from urllib.parse import urlsplit

import httpx

from agent.config import MUSE2API_TIMEOUT, MUSE2API_URL
from agent.services.muse_gateway_process import gateway_key


class MuseGatewayError(ValueError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class MuseGatewayOffline(MuseGatewayError):
    """No answer from the gateway; a POST may or may not have been accepted."""


class MuseGatewayRejected(MuseGatewayError):
    """The gateway answered with an HTTP error."""


class MuseGatewayConfigError(MuseGatewayError):
    """FlowKit is not configured to talk to a local gateway."""


_FILENAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _check_base_url(url):
    parsed = urlsplit(url or "")
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost")
            or not parsed.port or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise MuseGatewayConfigError("MUSE2API_URL phải là gateway cục bộ dạng http://127.0.0.1:<port>.")
    return url.rstrip("/")


class MuseGatewayClient:
    def __init__(self, base_url=None, api_key=None, timeout=None, transport=None):
        self._base_url = _check_base_url(base_url or MUSE2API_URL)
        self._key = api_key if api_key is not None else gateway_key()
        if not self._key or "\r" in self._key or "\n" in self._key:
            raise MuseGatewayConfigError("Chưa cấu hình MUSE2API_KEY cho FlowKit.")
        self._timeout = timeout or MUSE2API_TIMEOUT
        self._transport = transport  # test seam: httpx.MockTransport

    def _client(self):
        # trust_env=False: never route the local gateway through a proxy from the environment.
        return httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout,
                                 transport=self._transport, trust_env=False, follow_redirects=False)

    async def _request(self, method, path, *, auth=True, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        if auth:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            async with self._client() as client:
                response = await client.request(method, path, headers=headers, **kwargs)
        except httpx.TransportError as exc:
            raise MuseGatewayOffline(f"Không kết nối được gateway Muse ({self._base_url}).") from exc
        if response.status_code >= 400:
            detail = response.text[:300]
            raise MuseGatewayRejected(f"Gateway Muse trả lỗi HTTP {response.status_code}: {detail}",
                                      response.status_code)
        return response

    async def accounts(self):
        payload = (await self._request("GET", "/admin/accounts")).json()
        accounts = payload.get("accounts") if isinstance(payload, dict) else None
        if not isinstance(accounts, list):
            raise MuseGatewayRejected("Gateway trả danh sách tài khoản không đúng định dạng.")
        return accounts

    async def create_video(self, *, prompt, images, duration_sec, aspect_ratio,
                           account_id, idempotency_key):
        """images: [(bytes, mime)] in send order — first is the start frame, the
        rest are subject/scene references (gateway accepts up to 10 files)."""
        if not images:
            raise MuseGatewayRejected("Yêu cầu tạo video Muse thiếu ảnh nguồn.")
        data_urls = [f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
                     for data, mime in images]
        response = await self._request(
            "POST", "/v1/videos",
            headers={"Idempotency-Key": idempotency_key},
            json={"prompt": prompt, "images": data_urls, "duration": int(duration_sec),
                  "size": aspect_ratio, "account_id": account_id})
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise MuseGatewayRejected("Gateway không trả task id cho yêu cầu tạo video.", response.status_code)
        if payload.get("account_id") != account_id:
            # The patched gateway echoes the pinned account; anything else is an
            # unpatched gateway that may rotate accounts behind FlowKit's back.
            raise MuseGatewayRejected("Gateway không xác nhận tài khoản đã chỉ định (thiếu bản vá flowkit-patch?).",
                                      response.status_code)
        return payload

    async def task(self, gateway_task_id):
        response = await self._request("GET", f"/v1/videos/{gateway_task_id}")
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise MuseGatewayRejected("Gateway trả chi tiết task không đúng định dạng.", response.status_code)
        return payload

    async def quota(self, account_id):
        """Read one account's usage from Muse Settings (no generation; the
        gateway briefly leases the account, so call it only while idle)."""
        response = await self._request("POST", f"/admin/accounts/{account_id}/quota", timeout=240)
        payload = response.json()
        if not isinstance(payload, dict):
            raise MuseGatewayRejected("Gateway trả quota không đúng định dạng.", response.status_code)
        return payload

    async def media(self, filename):
        if not _FILENAME.match(filename or "") or ".." in filename:
            raise MuseGatewayRejected("Tên tệp kết quả từ gateway không hợp lệ.")
        response = await self._request("GET", f"/v1/media/{filename}", auth=False)
        return response.content, response.headers.get("content-type", "")
