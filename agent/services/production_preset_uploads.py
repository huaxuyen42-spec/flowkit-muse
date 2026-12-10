"""Secure singleton KOL intake for Production Presets."""
from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile

from agent.db import production_preset
from agent.services.production_assets import blocking
from agent.services.production_references import decode_image, MAX_BODY_BYTES, MAX_IMAGE_BYTES


async def upload(preset_id, request: Request):
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(422, "Idempotency-Key is required.")
    stream = request.stream(); total = 0

    async def receive():
        nonlocal total
        chunk = await anext(stream, b""); total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(413, "Each upload request is limited to 400 MB.")
        return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

    bounded = Request(request.scope, receive)
    async with bounded.form(max_files=1, max_fields=0) as form:
        files = form.getlist("files")
        if len(files) != 1 or len(form.multi_items()) != 1 or not isinstance(files[0], UploadFile):
            raise HTTPException(422, "Upload exactly one KOL image.")
        raw = await files[0].read(MAX_IMAGE_BYTES + 1)
        try:
            prepared, metadata = await blocking(decode_image, raw, files[0].filename)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    try:
        result, _ = await production_preset.replace_kol(preset_id, prepared, metadata, key)
    except production_preset.PresetError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if result is None:
        raise HTTPException(404, "Production preset not found.")
    return result
