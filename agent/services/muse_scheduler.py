"""Pure scheduling rules for the Flow x Muse lane (no I/O, fully unit-testable).

Unit of work = one clip. Each Muse account runs ONE video at a time (muse2api
leases an account exclusively), so with N usable accounts the batch finishes in
about ceil(clips / N) rounds. The only real choices are therefore:
- keep every free account busy (fill all free slots every tick),
- order clips product-first (product 1 clip 1, 1-2, 2-1 ...) so whole products
  become ready for Final early,
- prefer accounts with the most quota left, then the least recently used,
- take an account out of rotation on the evidence the gateway gives us.
"""
from datetime import datetime, timedelta, timezone
import math
import os
import re

# Live evidence, 8 s videos: L1 0% -> 2% for 1 video; L3 5% -> 10% and 2% -> 7% for
# 2 videos each. Muse rounds the percentage. Operator measurement on the current
# accounts: ~10 points per clip, four times the 2.5 the tiny early samples imply,
# so plan with 10 and treat a shortfall as real.
WEEKLY_PCT_PER_VIDEO = 10.0
# Paid tokens are real money, so an account with no weekly points left is out of
# rotation unless the operator opts in explicitly.
ALLOW_EXTRA_TOKENS_ENV = 'MUSE_ALLOW_EXTRA_TOKENS'
# L3: an account with the weekly bucket at 100% still produced 2 videos and its
# additional tokens went 697M -> 691M (~3M per video). Muse does spend them on video.
TOKENS_PER_VIDEO = 3_000_000
_TOKEN_UNITS = {'': 1, 'k': 1_000, 'm': 1_000_000, 'b': 1_000_000_000}
DEFAULT_CLIP_SECONDS = 120
# A clip is retried automatically at most this often for faults of the clip
# itself (unusable output); account/service failures never exhaust it, but the
# hard cap below still bounds total automatic tries.
CLIP_FAULT_CODES = ('MUSE_DOWNLOAD_EMPTY', 'MUSE_DOWNLOAD_NOT_MP4', 'MUSE_DURATION_TOO_SHORT',
                    'MUSE_OUTPUT_INVALID')
HARD_CAP_FAILED_TRIES = 10
# Muse needs a human: the prompt/content was refused.
NEEDS_OPERATOR_CODES = ('REFUSAL_POLICY',)
SHORT_COOLDOWN = timedelta(seconds=60)
LIMIT_COOLDOWN = timedelta(hours=24)
# Weekly video limit cycle is independent of token quota; when upstream provides no
# explicit reset timestamp, probe every 6h instead of hard-locking 7 days or guessing
# from the token weekly_reset date.
WEEKLY_VIDEO_PROBE_COOLDOWN = timedelta(hours=6)
BACKOFF_STEPS = (30, 60, 120)

_MONTHS = {m: i for i, m in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), start=1)}


def utcnow():
    return datetime.now(timezone.utc)


def parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ') if value else None


def next_weekly_reset(text, now):
    """'Nov 28' / 'Dec 3' (from Muse Settings) -> the end of that day, UTC, in the
    nearest future year. None when the text is not understood."""
    match = re.search(r'([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})', str(text or ''))
    if not match or match.group(1).lower() not in _MONTHS:
        return None
    month, day = _MONTHS[match.group(1).lower()], int(match.group(2))
    for year in (now.year, now.year + 1):
        try:
            candidate = datetime(year, month, day, 23, 59, tzinfo=timezone.utc)
        except ValueError:
            return None
        if candidate > now - timedelta(days=1):
            return candidate
    return None


def _extra_tokens_left(quota):
    left = str((quota or {}).get('extra_left') or '').strip().lower()
    used = (quota or {}).get('extra_used_pct')
    if isinstance(used, (int, float)) and used >= 100:
        return False
    return bool(left) and not left.startswith('0')


def tokens_left(quota):
    """'691M tokens left' / '1B tokens left' -> integer tokens (None if unknown)."""
    match = re.search(r'([\d.,]+)\s*([kmb]?)\s*tokens?\s+left', str((quota or {}).get('extra_left') or ''), re.I)
    if not match:
        return None
    try:
        return int(float(match.group(1).replace(',', '')) * _TOKEN_UNITS[match.group(2).lower()])
    except ValueError:
        return None


def quota_rank(quota):
    """(tier, weekly_remaining_pct) — higher sorts first; None = not usable.

    tier 2: free weekly bucket known and not exhausted.
    tier 1: quota never read (unknown) — usable, middle priority.
    tier 0: weekly bucket exhausted but additional tokens remain. Muse spends
            them on video (L3), but they never expire while the weekly bucket
            resets, so these accounts go last.
    """
    if not quota or not quota.get('found', True) or quota.get('weekly_used_pct') is None:
        return (1, 50)
    weekly = float(quota['weekly_used_pct'])
    if weekly < 100:
        return (2, 100 - weekly)
    return (0, 0) if _extra_tokens_left(quota) and extra_tokens_allowed() else None


def extra_tokens_allowed():
    """Paid Muse tokens are real money; spending them needs an explicit opt-in."""
    return os.environ.get(ALLOW_EXTRA_TOKENS_ENV) == '1'


# Only these live in our own rows, so only these can be cleared from the dashboard
# (e.g. after upgrading or confirming on muse.ai that the weekly video limit reopened).
UNBLOCKABLE_CODES = ('BLOCKED', 'COOLDOWN', 'WEEKLY_VIDEO_LIMIT')


def can_unblock(block_code):
    return block_code in UNBLOCKABLE_CODES


def estimated_capacity(quota):
    """Videos the account can still make: weekly bucket + additional tokens
    (None = unknown). An estimate from live samples, never a guarantee."""
    rank = quota_rank(quota)
    if rank is None:
        return 0
    if rank[0] == 1:
        return None
    weekly = int(rank[1] // WEEKLY_PCT_PER_VIDEO) if rank[0] == 2 else 0
    tokens = tokens_left(quota) if _extra_tokens_left(quota) and extra_tokens_allowed() else 0
    return weekly + (tokens // TOKENS_PER_VIDEO if tokens else 0)


def account_effect(code, now, quota=None, *, video_limit_reset_at=None):
    """What a terminal task tells us about its account.

    Returns dict(cooldown_until, blocked_reason, reason, batch_backoff) — all
    optional. Only gateway evidence moves an account out of rotation."""
    code = str(code or '').upper()
    if code == 'QUOTA_EXHAUSTED':
        until = next_weekly_reset((quota or {}).get('weekly_reset'), now) or now + LIMIT_COOLDOWN
        return dict(cooldown_until=until, reason='Hết quota Muse; chờ reset tuần.')
    if code == 'LIMIT_REACHED':
        reset = None
        try:
            parsed = datetime.fromisoformat(video_limit_reset_at.replace('Z', '+00:00'))
            if parsed.tzinfo:
                reset = parsed.astimezone(timezone.utc)
        except (AttributeError, ValueError, OverflowError):
            pass
        until = reset if reset and reset > now else now + LIMIT_COOLDOWN
        return dict(cooldown_until=until, reason='Muse báo chạm giới hạn tạo video theo ngày.')
    if code == 'WEEKLY_VIDEO_LIMIT':
        reset = None
        try:
            parsed = datetime.fromisoformat(video_limit_reset_at.replace('Z', '+00:00'))
            if parsed.tzinfo:
                reset = parsed.astimezone(timezone.utc)
        except (AttributeError, ValueError, OverflowError):
            pass
        known = bool(reset and reset > now)
        until = reset if known else now + WEEKLY_VIDEO_PROBE_COOLDOWN
        reason = ('Hết hạn mức video tuần trên Muse.'
                  if known else 'Hết hạn mức video tuần trên Muse (chưa rõ giờ mở lại; tạm nghỉ chờ kiểm tra lại).')
        return dict(
            weekly_video_limit_until=until,
            weekly_video_limit_reset_known=known,
            reason=reason,
        )
    if code in ('AUTH',):
        return dict(blocked_reason='Phiên đăng nhập Muse lỗi; cần nhập lại cookie rồi mở khóa.')
    if code in ('PROXY',):
        return dict(blocked_reason='Proxy của tài khoản lỗi; kiểm tra rồi mở khóa.')
    if code == 'REFUSAL_REGION':
        return dict(blocked_reason='Muse từ chối tạo video cho tài khoản/khu vực này.')
    if code in ('NOT_SENT', 'GATEWAY_REJECTED'):
        return dict(cooldown_until=now + SHORT_COOLDOWN, reason='Gateway chưa gửi được; thử lại sau 1 phút.')
    if code == 'SERVICE_BUSY':
        return dict(batch_backoff=True, reason='Muse đang quá tải.')
    return {}


def backoff_seconds(step):
    return BACKOFF_STEPS[min(max(step, 0), len(BACKOFF_STEPS) - 1)]


def clip_waiting(clip_tasks, max_attempts):
    """Whether a clip without a selected video should get a new automatic try.

    `clip_tasks` are this clip's Muse task rows (oldest first)."""
    if any(t['status'] in ('PENDING', 'SUBMITTED', 'UNKNOWN') for t in clip_tasks):
        return False, 'open'
    if any(t['status'] == 'COMPLETED' for t in clip_tasks):
        return False, 'done'
    failed = [t for t in clip_tasks if t['status'] == 'FAILED']
    if failed and str(failed[-1]['error_code'] or '').upper() in NEEDS_OPERATOR_CODES:
        return False, 'needs_operator'
    faults = sum(str(t['error_code'] or '').upper() in CLIP_FAULT_CODES for t in failed)
    capped_fails = sum(str(t['error_code'] or '').upper() not in ('WEEKLY_VIDEO_LIMIT', 'LIMIT_REACHED') for t in failed)
    if faults >= max_attempts or capped_fails >= HARD_CAP_FAILED_TRIES:
        return False, 'exhausted'
    return True, 'waiting'


def choose(waiting, accounts, free_slots):
    """Pair waiting clips with free accounts.

    waiting: clip keys already in product-first order.
    accounts: dicts with id, usable (bool), occupied (bool), rank (tuple|None),
              last_assigned (datetime|None).
    """
    if free_slots <= 0:
        return []
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    free = [a for a in accounts if a['usable'] and not a['occupied'] and a['rank'] is not None]
    free.sort(key=lambda a: (-a['rank'][0], -a['rank'][1], a['last_assigned'] or epoch, a['id']))
    return list(zip(waiting, [a['id'] for a in free]))[:free_slots]


def eta_seconds(waiting, open_count, slots, avg_clip_seconds):
    if not waiting and not open_count:
        return 0
    slots = max(1, slots)
    rounds = math.ceil(waiting / slots) if waiting else 0
    return int(rounds * avg_clip_seconds + (avg_clip_seconds / 2 if open_count else 0))
