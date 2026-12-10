"""On-demand final MP4 thumbnails. No production writes, downloads or Flow calls."""
import asyncio
import hashlib
import json
import re
import stat
import subprocess
import time
from pathlib import Path
from uuid import UUID

from agent.db import production, schema
from agent.services import production_assets as assets
from agent.utils.production_paths import confined_regular_file, relative_evidence

MAX_FILES = 256
MAX_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 1024 * 1024
MAX_PENDING = 24
TIMEOUT = 15
_slot = asyncio.Semaphore(1)
_pending = 0
_failures = {}


class ThumbnailUnavailable(ValueError):
    pass


def _directory(path, create=False):
    path = Path(path).absolute()
    for parent in reversed((path, *path.parents)):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ThumbnailUnavailable('Unsafe media directory.')
        if not stat.S_ISDIR(info.st_mode):
            raise ThumbnailUnavailable('Invalid media directory.')
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _source(asset):
    root = _directory(assets.OUTPUT_DIR / 'production')
    path = confined_regular_file(root, relative_evidence(root, Path(asset['local_path'])))
    expected = root / asset['job_id'] / 'final' / 'final.mp4'
    if path != expected or path.stat().st_nlink != 1:
        raise ThumbnailUnavailable('Unverified final ownership.')
    info = path.stat()
    if info.st_size <= 0 or info.st_size != asset['metadata'].get('size_bytes'):
        raise ThumbnailUnavailable('Final file missing or changed.')
    identity = (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    key = hashlib.sha256(json.dumps(['v1', asset['id'], asset['job_id'], identity]).encode()).hexdigest()
    return path, key


def _cache_entries(root):
    entries = []
    for path in root.iterdir():
        if not re.fullmatch(r'[a-f0-9]{64}\.jpg', path.name):
            continue
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400 and info.st_nlink == 1:
            entries.append((info.st_mtime_ns, info.st_size, path))
    return sorted(entries)


def _extract(path):
    # Force local MP4 demuxing; never resolve network protocols from media input.
    result = subprocess.run([
        'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-threads', '1', '-filter_threads', '1', '-protocol_whitelist', 'file,pipe',
        '-f', 'mov', '-i', str(path), '-map', '0:v:0', '-an',
        '-vf', 'thumbnail=30,scale=480:480:force_original_aspect_ratio=decrease,setsar=1',
        '-frames:v', '1', '-threads', '1', '-q:v', '4', '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1',
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    data = result.stdout
    if result.returncode or not 100 <= len(data) <= MAX_IMAGE_BYTES or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
        raise ThumbnailUnavailable('No usable frame.')
    return data


def _load(asset):
    path, key = _source(asset)  # Validate the MP4 even on cache hits.
    root = _directory(assets.OUTPUT_DIR / 'production_thumbnails' / 'v1', create=True)
    cached = root / (key + '.jpg')
    entries = _cache_entries(root)
    # Only our regular, exclusively owned cache files are eligible for eviction.
    total = sum(size for _, size, _ in entries)
    while entries and (len(entries) > MAX_FILES or total > MAX_BYTES):
        _, size, victim = entries.pop(0)
        victim.unlink()
        total -= size
    if any(p == cached for _, _, p in entries):
        data = cached.read_bytes()
        if 100 <= len(data) <= MAX_IMAGE_BYTES and data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
            return data
        cached.unlink()
        entries = _cache_entries(root)
        total = sum(size for _, size, _ in entries)
    if _failures.get(key, 0) > time.monotonic():
        raise ThumbnailUnavailable('Frame temporarily unavailable.')
    try:
        data = _extract(path)
        if _source(asset)[1] != key:
            raise ThumbnailUnavailable('Final changed during extraction.')
    except (OSError, subprocess.SubprocessError, ValueError):
        if len(_failures) >= MAX_FILES:
            _failures.pop(next(iter(_failures)))
        _failures[key] = time.monotonic() + 60
        raise ThumbnailUnavailable('Thumbnail extraction unavailable.') from None
    while entries and (len(entries) >= MAX_FILES or total + len(data) > MAX_BYTES):
        _, size, victim = entries.pop(0)
        victim.unlink()
        total -= size
    # Exclusive create prevents following an unexpected link or replacing anything.
    # The service serializes all reads/extraction; partial files are removed on error.
    created = False
    try:
        with cached.open('xb') as stream:
            created = True
            stream.write(data)
    except FileExistsError:
        # Another Agent may have populated the same key; serve our verified bytes.
        pass
    except OSError:
        try:
            if created and cached.is_file() and not cached.is_symlink() and cached.stat().st_nlink == 1:
                cached.unlink()
        except OSError:
            pass
        raise
    return data


async def thumbnail(asset_id):
    global _pending
    try:
        asset_id = str(UUID(asset_id))
    except ValueError:
        raise ThumbnailUnavailable('Unknown final asset.') from None
    async with schema._db_lock:
        db = await schema.get_db()
        row = await production._one(db, '''SELECT a.* FROM production_asset a
            JOIN production_job j ON j.id=a.job_id AND j.final_video_asset_id=a.id
             WHERE a.id=? AND a.kind='FINAL_VIDEO' AND a.status='COMPLETED' AND j.status='COMPLETED' ''', (asset_id,))
        if not row:
            retained = await production._one(db,'SELECT * FROM production_retained_final WHERE id=?',(asset_id,))
            if retained:
                from agent.services.production_lifecycle import retained_asset
                row = retained_asset(retained)
    if not row:
        raise ThumbnailUnavailable('Unknown final asset.')
    asset = production._asset(row)
    if not asset['local_path'] or asset['download_status'] != 'COMPLETED' or asset['metadata'].get('local_cleanup', {}).get('state') in ('PENDING', 'CLEANED'):
        raise ThumbnailUnavailable('Verified final unavailable.')
    if _pending >= MAX_PENDING:
        raise ThumbnailUnavailable('Thumbnail queue busy.')
    _pending += 1
    acquired = False
    try:
        await asyncio.wait_for(_slot.acquire(), timeout=30)
        acquired = True
        # Keep the concurrency permit until the subprocess has actually stopped.
        return await assets.blocking(_load, asset)
    except (OSError, ValueError, asyncio.TimeoutError, subprocess.SubprocessError):
        raise ThumbnailUnavailable('Thumbnail unavailable.') from None
    finally:
        if acquired:
            _slot.release()
        _pending -= 1
