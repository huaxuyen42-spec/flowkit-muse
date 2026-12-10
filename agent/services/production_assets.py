"""Local production output paths, verification and bounded downloads (no generation)."""
import asyncio
import hashlib
import json
import math
import subprocess
from fractions import Fraction
from pathlib import Path
from uuid import UUID

from agent.config import OUTPUT_DIR
from agent.db import production
from agent.db.production_workflow import transaction, _update
from agent.services.video_reviewer import _download_video
from agent.services import production_evidence as evidence


class OutputError(ValueError):
    """A safe diagnostic that can be shown in job detail."""


class ConnectionRequired(OutputError):
    """An expired URL needs the extension to reconnect before refreshing."""


def job_dir(job_id):
    root = (OUTPUT_DIR / 'production').resolve()
    path = root / str(UUID(job_id))
    if not path.resolve().is_relative_to(root):
        raise OutputError('Production output directory escapes its root.')
    return path


def confined(job_id, path):
    path = Path(path).resolve()
    if not path.is_relative_to(job_dir(job_id)):
        raise OutputError('Asset path is outside its production job directory.')
    return path


def clip_path(job_id, clip):
    return confined(job_id, job_dir(job_id) / 'clips' /
                    f"{int(clip['position']):03d}-{UUID(clip['output_asset_id'])}.mp4")


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


async def blocking(function, *args):
    """Keep the output lock until a subprocess/thread has really stopped on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def command(args, timeout=600):
    tool = args[0] if args[0] in ("ffprobe", "ffmpeg") else None
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        evidence.delivery_event('FILE_VERIFY', 'FAILED', error=exc, tool=tool,
                                category='TIMEOUT' if isinstance(exc, subprocess.TimeoutExpired) else 'TOOL_UNAVAILABLE')
        raise OutputError('Media tool unavailable or timed out; check ffmpeg/ffprobe.') from exc
    evidence.delivery_event('FILE_VERIFY', 'FAILED' if result.returncode else 'COMPLETED',
                            tool=tool, returncode=result.returncode,
                            category='TOOL_EXIT' if result.returncode else None)
    if result.returncode:
        raise OutputError('Media verification or conversion failed; preserve inputs and retry finalization.')
    return result.stdout


def probe(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        evidence.delivery_event('FILE_VERIFY', 'FAILED', category='INVALID_FILE')
        raise OutputError('Video file is missing or empty.')
    try:
        data = json.loads(command(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                                  '-show_data_hash', 'sha256', '-of', 'json', str(path)], 30))
        streams = data['streams']
        videos = [s for s in streams if s['codec_type'] == 'video' and not s.get('disposition', {}).get('attached_pic')]
        audios = [s for s in streams if s['codec_type'] == 'audio']
        if len(videos) != 1 or len(audios) > 1 or len(streams) != len(videos) + len(audios):
            raise ValueError('Unsupported stream layout')
        video = videos[0]
        duration = float(video.get('duration') or data['format']['duration'])
        fps = float(Fraction(video['avg_frame_rate']))
        width, height = int(video['width']), int(video['height'])
        if not math.isfinite(duration) or duration <= 0 or not math.isfinite(fps) or fps <= 0 or width <= 0 or height <= 0:
            raise ValueError('Invalid video properties')
        # A parseable MP4 header is insufficient: decode the full video and audio.
        command(['ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:v:0',
                 '-map', '0:a:0?', '-f', 'null', '-'])
        vk = ('codec_name', 'profile', 'level', 'width', 'height', 'pix_fmt', 'sample_aspect_ratio',
              'avg_frame_rate', 'r_frame_rate', 'time_base', 'field_order', 'color_range',
              'color_space', 'color_transfer', 'color_primaries', 'extradata_hash')
        ak = ('codec_name', 'profile', 'sample_fmt', 'sample_rate', 'channels', 'channel_layout',
              'time_base', 'extradata_hash')
        return dict(duration=duration, width=width, height=height, fps=fps,
                    size_bytes=path.stat().st_size, audio_present=bool(audios),
                    video={k: video.get(k) for k in vk},
                    audio={k: audios[0].get(k) for k in ak} if audios else None,
                    sha256=digest(path))
    except (KeyError, ValueError, ZeroDivisionError, TypeError) as exc:
        evidence.delivery_event('FILE_VERIFY', 'FAILED', category='INVALID_FILE')
        raise OutputError('Invalid or corrupt video file.') from exc


async def save_asset(asset_id, **values):
    async with transaction() as db:
        row = await production._one(db, 'SELECT * FROM production_asset WHERE id=?', (asset_id,))
        if not row: return
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'JOB',row['job_id']) or await fenced(db,'ASSET',asset_id): return
        metadata = json.loads(row['metadata'])
        metadata.update(values.pop('metadata', {}))
        await _update(db, 'production_asset', asset_id, metadata=json.dumps(metadata), **values)


async def refresh_url(client, media_id):
    from agent.worker.processor import get_worker_controller
    if not client.connected:
        raise ConnectionRequired('Reconnect the Flow extension to refresh the expired video URL, then Run again.')
    # Existing Flow media lookup, sharing generation/upload throttling.
    async with get_worker_controller().api_slot():
        result = await asyncio.wait_for(client.get_media(media_id), timeout=90)
    evidence.delivery_event('URL_REFRESH', 'RESPONSE', http_status=result.get('status'))
    data = result.get('data', {})
    video = data.get('video', {}) if isinstance(data, dict) else {}
    url = video.get('fifeUrl') if isinstance(video, dict) else None
    url = url or (data.get('fifeUrl') if isinstance(data, dict) else None)
    if result.get('error') or not isinstance(url, str) or not url.startswith('https://'):
        raise OutputError('Cannot refresh the clip URL. Reconnect Flow and Run again; generation is preserved.')
    return url


async def _allow_local_cache(asset):
    # Re-read durable cleanup intent, including callers holding an old job snapshot.
    from agent.db import schema
    async with schema._db_lock:
        db=await schema.get_db()
        row = await production._one(db, 'SELECT metadata FROM production_asset WHERE id=?', (asset['id'],))
        from agent.services.production_lifecycle import fenced
        if not row or await fenced(db,'JOB',asset['job_id']) or await fenced(db,'ASSET',asset['id']):
            raise OutputError('Production output is locally deleted or fenced.')
    if row and json.loads(row['metadata']).get('local_cleanup', {}).get('state') in ('PENDING', 'CLEANED'):
        raise OutputError('Local intermediate was cleaned or cleanup is unresolved; automatic download is disabled.')


async def _publish_local_cache(asset, source, target):
    # No await between fence check and rename; deletion uses the same DB lock.
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db, 'JOB', asset['job_id']) or await fenced(db,'ASSET',asset['id']) or not await production._one(db, 'SELECT 1 FROM production_asset WHERE id=?', (asset['id'],)):
            raise OutputError('Production output is locally deleted or fenced.')
        source.replace(target)


@evidence.delivery_clip
async def ensure_clip(job, clip, client, *, require_bound=False):
    asset = clip['output_video']
    if asset:
        await _allow_local_cache(asset)
    if clip['status'] != 'COMPLETED' or not asset or asset['status'] != 'COMPLETED':
        raise OutputError('All current clips must finish generation before finalization.')
    path = clip_path(job['id'], clip)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence.delivery_event('LOCAL_VERIFY', 'STARTED')
    try:
        meta = await blocking(probe, path)
        recorded_hash = asset.get('metadata', {}).get('sha256')
        if recorded_hash and recorded_hash != meta['sha256']:
            raise OutputError('Local clip changed since verification; download the current output again.')
        # Asset UUID in the deterministic path binds the file to this current output.
        await save_asset(asset['id'], local_path=str(path), metadata={**meta, 'download_status': 'COMPLETED', 'download_error': None})
        evidence.delivery_event('LOCAL_VERIFY', 'COMPLETED')
        return path, meta
    except OutputError as exc:
        evidence.delivery_event('LOCAL_VERIFY', 'FAILED', error=exc)
    part = confined(job['id'], path.with_suffix('.part.mp4'))
    await save_asset(asset['id'], metadata={'download_status': 'PROCESSING', 'download_error': None})
    url = asset.get('remote_url')
    try:
        for attempt in range(2):
            await _allow_local_cache(asset)
            stage = 'URL_REFRESH' if attempt or not url else 'HTTP_DOWNLOAD'
            try:
                if attempt or not url:
                    if require_bound:
                        # Local verification failed and a signed URL must be
                        # re-issued, which is the only Flow RPC on this path.
                        # Without a verified target the extension would choose
                        # whichever tab is open, so wait for the operator instead.
                        raise ConnectionRequired(
                            'This clip needs its Flow URL refreshed, but no verified Flow tab is bound '
                            'to this project. Open the project tab (URL must contain /u/N/) and Run '
                            'again; clips already downloaded are preserved.')
                    evidence.delivery_event(stage, 'STARTED')
                    url = await refresh_url(client, asset['flow_media_id'])
                    evidence.delivery_event(stage, 'COMPLETED')
                    await save_asset(asset['id'], remote_url=url)
                stage = 'HTTP_DOWNLOAD'
                evidence.delivery_event(stage, 'STARTED')
                await asyncio.wait_for(_download_video(url, part), timeout=180)
                evidence.delivery_event(stage, 'COMPLETED')
                stage = 'FILE_VERIFY'
                evidence.delivery_event(stage, 'STARTED')
                meta = await blocking(probe, part)
                evidence.delivery_event(stage, 'COMPLETED')
                stage = 'LOCAL_PUBLISH'
                evidence.delivery_event(stage, 'STARTED')
                await _publish_local_cache(asset, part, path)
                await save_asset(asset['id'], local_path=str(path), metadata={**meta, 'download_status': 'COMPLETED', 'download_error': None})
                evidence.delivery_event(stage, 'COMPLETED')
                return path, meta
            except (asyncio.CancelledError, ConnectionRequired) as exc:
                evidence.delivery_event(stage, 'FAILED', error=exc)
                raise
            except Exception as exc:
                evidence.delivery_event(stage, 'FAILED', error=exc)
                if attempt:
                    raise OutputError('Clip download/verification failed after URL refresh. Completed local clips are preserved; Run again to resume.') from None
    except asyncio.CancelledError:
        await save_asset(asset['id'], metadata={
            'download_status': 'PENDING',
            'download_error': 'Clip download was interrupted; finalization will resume from existing media.',
        })
        raise
    except OutputError as exc:
        await save_asset(asset['id'], metadata={'download_status': 'PENDING' if isinstance(exc, ConnectionRequired) else 'FAILED', 'download_error': str(exc)})
        raise
    finally:
        part.unlink(missing_ok=True)

async def ensure_generated_image(asset, client):
    """Serialize lazy cache writes with cleanup and finalization for the same job."""
    from agent.services.production_finalize import output_lock
    if asset['metadata'].get('image_engine') == 'MANUAL':
        raise OutputError('Ảnh thủ công không còn tệp local hợp lệ.')
    if asset['metadata'].get('image_engine') == 'MUSE':
        raise OutputError('Ảnh Muse không còn tệp local hợp lệ.')
    await _allow_local_cache(asset)
    with output_lock(asset['job_id']) as acquired:
        if not acquired:
            raise OutputError('Local output is in use; preview download is temporarily blocked.')
        await _allow_local_cache(asset)
        await _cache_generated_image(asset, client)


async def _cache_generated_image(asset, client):
    """Caller holds the existing job output lock through publish and metadata save."""
    from PIL import Image
    from agent.services.production_references import decode_image, MAX_IMAGE_BYTES, FORMATS
    directory = confined(asset['job_id'], job_dir(asset['job_id']) / 'generated')
    directory.mkdir(parents=True, exist_ok=True)
    from uuid import uuid4
    temp = confined(asset['job_id'], directory / f'{uuid4()}.part')
    url = asset.get('remote_url')
    try:
        for attempt in range(2):
            await _allow_local_cache(asset)
            try:
                if attempt or not url:
                    if not client.connected:
                        raise OutputError('Mở Google Flow để tải lại ảnh xem trước.')
                    result = await asyncio.wait_for(client.get_media(asset['flow_media_id']), 90)
                    url = result.get('data', {}).get('image', {}).get('fifeUrl')
                    if not url:
                        raise OutputError('Chưa lấy được ảnh xem trước từ Google Flow.')
                    await save_asset(asset['id'], remote_url=url)
                await asyncio.wait_for(_download_video(url, temp), 90)
                if temp.stat().st_size > MAX_IMAGE_BYTES:
                    raise OutputError('Ảnh xem trước vượt quá 20 MB.')
                def verify_image():
                    with Image.open(temp) as image:
                        suffix = FORMATS[image.format][0]
                    return decode_image(temp.read_bytes(), 'generated' + suffix)
                raw, meta = await blocking(verify_image)
                path = confined(asset['job_id'], directory / (str(UUID(asset['id'])) + meta.pop('extension')))
                temp.write_bytes(raw)
                await _publish_local_cache(asset, temp, path)
                await save_asset(asset['id'], local_path=str(path), metadata=meta)
                return
            except Exception:
                if attempt:
                    raise OutputError('Chưa tải được ảnh xem trước. Hãy mở Google Flow rồi thử lại.') from None
    finally:
        temp.unlink(missing_ok=True)
