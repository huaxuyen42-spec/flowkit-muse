import type { VidsAttemptAccount, VidsProfile, VidsSwitchStatus } from './types'

/** Actual-account fallback when no execution proof was recorded. */
export const ACTUAL_UNVERIFIED = 'Chưa xác minh thực thi'

/** One short line for the panel: waiting on the old turn, switched, unknown
 * submit or stopped without a usable account. NONE renders nothing. */
export function switchLine(status?: VidsSwitchStatus | null) {
  if (!status || status.state === 'NONE') return ''
  return status.message || ''
}

export const isVerifiedProfile = (profile?: VidsProfile | null) =>
  profile?.identity?.status === 'verified' && !!profile.identity?.email

export function identityLabel(profile?: VidsProfile | null) {
  if (!profile) return 'Không có trên LAB'
  const identity = profile.identity
  if (identity?.status === 'verified' && identity.email) {
    return `${identity.name ? `${identity.name} · ` : ''}${identity.email}`
  }
  if (identity?.status === 'changed') return `Danh tính đã thay đổi${identity.email ? ` · ${identity.email}` : ''} — cần xác minh lại`
  if (identity?.status === 'error') return `Xác minh lỗi${identity.error ? ` · ${identity.error}` : ''}`
  return 'Chưa xác minh danh tính'
}

export function accountStatusLabel(profile?: VidsProfile | null) {
  if (!profile) return 'Không rõ'
  if (profile.enabled === false || profile.status === 'disabled') return 'Đã tắt'
  if (profile.status === 'busy') return 'Đang bận'
  if (profile.status === 'cooldown') return 'Đang cooldown'
  if (profile.status === 'restricted') return 'Hạn chế (chỉ nháp)'
  return 'Sẵn sàng'
}

export function quotaLabel(profile?: VidsProfile | null) {
  const status = String(profile?.quota?.status || 'unknown').toLowerCase()
  if (status === 'capped') return 'Đã chạm giới hạn'
  if (status === 'ok') return 'Còn khả dụng'
  return 'Chưa rõ quota'
}

/** One line for the requested account of an attempt: snapshot only, never the
 * profile's current account. */
export function requestedLine(account?: VidsAttemptAccount | null) {
  if (!account) return 'Chưa có task Google Vids'
  const identity = account.requested_identity
  const id = account.requested_profile_id
  if (!identity?.email) return id
  const who = `${identity.name ? `${identity.name} · ` : ''}${identity.email}`
  return `${who} (${id})`
}

/** Identity shown only when recorded with real execution proof; otherwise the
 * attempt keeps the neutral "Chưa xác minh thực thi". */
export function actualLine(account?: VidsAttemptAccount | null) {
  if (!account) return ACTUAL_UNVERIFIED
  if (account.actual_status !== 'VERIFIED') return account.actual_label || ACTUAL_UNVERIFIED
  const id = account.actual_profile_id || 'Không rõ profile'
  const identity = account.actual_identity
  const who = identity?.email ? `${identity.name ? `${identity.name} · ` : ''}${identity.email}` : ''
  return `${who ? `${who} (${id})` : id} · đã có bằng chứng`
}

const emailOf = (profile: VidsProfile) => String(profile.identity?.email || '').trim().toLowerCase()

/** Frontend guard only; the accounts API remains authoritative at save time. */
export function accountConfigError(profiles: VidsProfile[], primary: string, auto: boolean, backups: string[], emptyBackupOn = false) {
  if (!primary) return 'Hãy chọn tài khoản Google Vids chính.'
  if (!auto) return ''
  if (!backups.length && !emptyBackupOn) return 'Bật tự đổi khi hết quota cần ít nhất một tài khoản dự phòng.'
  const owner = profiles.find(p => p.id === primary)
  if (!owner || owner.enabled === false || owner.status === 'disabled' || !isVerifiedProfile(owner))
    return 'Chưa lưu Auto Switch: tài khoản chính phải khả dụng và có danh tính Google đã xác minh.'
  const emails = new Set([emailOf(owner)])
  for (const id of backups) {
    const profile = profiles.find(p => p.id === id)
    if (!profile || profile.enabled === false || profile.status === 'disabled' || !isVerifiedProfile(profile) || emails.has(emailOf(profile)))
      return 'Chưa lưu Auto Switch: tài khoản dự phòng phải khả dụng, đã xác minh và có danh tính riêng biệt.'
    emails.add(emailOf(profile))
  }
  if (backups.length > 10) return 'Chỉ chọn tối đa 10 tài khoản dự phòng.'
  return ''
}

/** Accounts that can be a backup: present on the LAB, enabled, verified, and
 * with a Google email not already used by the primary or another backup. */
export function backupCandidates(profiles: VidsProfile[], primaryId: string, selected: string[]) {
  const primary = profiles.find(p => p.id === primaryId)
  const primaryEmail = primary ? emailOf(primary) : ''
  const selectedEmails = new Set(profiles.filter(p => selected.includes(p.id) && p.id !== primaryId)
    .map(emailOf).filter(Boolean))
  return profiles.filter(p => p.id !== primaryId && !selected.includes(p.id)
    && p.enabled !== false && p.status !== 'disabled'
    && isVerifiedProfile(p)
    && emailOf(p) !== primaryEmail && !selectedEmails.has(emailOf(p)))
}
