"""Secure multipart intake for Auto Batch planning references."""
from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile

from agent.db import production_input
from agent.services.production_assets import blocking
from agent.services.production_references import decode_image, MAX_BODY_BYTES, MAX_FILES, MAX_IMAGE_BYTES


async def upload(batch_id, request: Request, role: str, after_item_id=None):
    stream = request.stream()
    total = 0

    async def receive():
        nonlocal total
        chunk = await anext(stream, b"")
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(413, "Each upload request is limited to 400 MB.")
        return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

    bounded = Request(request.scope, receive)
    prepared = []
    async with bounded.form(max_files=MAX_FILES, max_fields=0) as form:
        files = form.getlist("files")
        expected = 1 if role == "KOL" else None
        if not files or len(files) != len(form.multi_items()) or any(not isinstance(f, UploadFile) for f in files):
            raise HTTPException(422, "Upload image files only.")
        if expected and len(files) != expected:
            raise HTTPException(422, "Upload exactly one KOL image.")
        if len(files) > MAX_FILES:
            raise HTTPException(422, "Upload at most 100 images per request.")
        try:
            for file in files:
                raw = await file.read(MAX_IMAGE_BYTES + 1)
                prepared.append(await blocking(decode_image, raw, file.filename))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    try:
        return await production_input.add_assets(batch_id, prepared, role, after_item_id)
    except production_input.InputValidationError as exc:
        raise HTTPException(exc.status, str(exc)) from None
