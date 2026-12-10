import type { AutoBatchDraft } from './types'
import { inputBatchBody } from './api'

/* Auto Batch create idempotency for `POST /api/production/input-batches`.
 *
 * The backend binds exactly one immutable input-batch row to each
 * `Idempotency-Key` and answers 409 when a key returns with different input.
 * The frontend therefore keeps one submit attempt = `{ fingerprint, key }`:
 *
 *   - same canonical payload -> same key (double click, retry, network retry)
 *   - any meaningful change  -> new key  (a new plan, never the old key)
 *
 * The attempt is derived from the payload on every submit instead of being
 * hand-cleared in each input handler, and it is persisted so that a page reload
 * after an unanswered submit still replays instead of creating a second plan. */

export const AUTO_ATTEMPT_KEY = 'flowkit.production.autoBatch.attempt.v1'
/** Pre-fix slot that held one bare key forever. Its payload binding is
 * unknowable, so it is discarded rather than reused for different input. */
export const LEGACY_CREATE_KEY = 'flowkit.production.autoBatch.createKey.v1'

export interface AutoAttempt { fingerprint: string; key: string }
export interface AttemptFileIdentity { name: string; size: number; lastModified: number }
export interface AttemptStorage {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

const memory = new Map<string, string>()
const memoryStorage: AttemptStorage = {
  getItem: key => (memory.has(key) ? memory.get(key)! : null),
  setItem: (key, value) => { memory.set(key, String(value)) },
  removeItem: key => { memory.delete(key) },
}

/** localStorage when the browser allows it; an in-memory mirror otherwise, so a
 * blocked/quota-exceeded storage still protects one page session. */
export function attemptStorage(): AttemptStorage {
  try {
    if (typeof localStorage !== 'undefined' && localStorage) return localStorage
  } catch { /* blocked storage falls back to the in-memory mirror */ }
  return memoryStorage
}

/** Byte-free ordered identity of the local files one submit attaches after
 * creation. Browser bytes are never hashed: the workflow uploads the files right
 * after creation and the backend stays authoritative for their content. */
export function fileIdentity(files: File[] = []): AttemptFileIdentity[] {
  return files.map(file => ({ name: file.name, size: file.size, lastModified: file.lastModified }))
}

/** Key order independent canonical JSON (mirrors the backend's `_canonical`), so
 * an identical value always produces an identical fingerprint. */
function canonicalJSON(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJSON).join(',')}]`
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>)
      .filter(([, item]) => item !== undefined)
      .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    return `{${entries.map(([key, item]) => `${JSON.stringify(key)}:${canonicalJSON(item)}`).join(',')}}`
  }
  return JSON.stringify(value) ?? 'null'
}

/** Fingerprint of everything one create attempt means to the server: the exact
 * create body plus its ordered pending attachments (Ref A order, KOL). */
export function attemptFingerprint(draft: AutoBatchDraft, files: File[] = [], kolFile: File | null = null): string {
  return canonicalJSON({
    body: { ...inputBatchBody(draft) },
    ref_a: fileIdentity(files),
    kol: kolFile ? fileIdentity([kolFile])[0] : null,
  })
}

/** Reuses the key only for an identical fingerprint; a changed payload mints a
 * new one. Rerenders are irrelevant because the value is never render-derived. */
export function attemptFor(current: AutoAttempt | null, fingerprint: string, newKey: () => string = () => crypto.randomUUID()): AutoAttempt {
  return current && current.fingerprint === fingerprint ? current : { fingerprint, key: newKey() }
}

function parseAttempt(raw: string | null): AutoAttempt | null {
  if (!raw) return null
  try {
    const value = JSON.parse(raw) as Partial<AutoAttempt> | null
    if (value && typeof value.fingerprint === 'string' && value.fingerprint && typeof value.key === 'string' && value.key) return { fingerprint: value.fingerprint, key: value.key }
  } catch { /* legacy or damaged values are treated as no attempt at all */ }
  return null
}

export function readAttempt(store: AttemptStorage = attemptStorage()): AutoAttempt | null {
  return parseAttempt(store.getItem(AUTO_ATTEMPT_KEY))
}

/** The page-facing entry point: one persisted attempt per exact create payload. */
export function nextAttemptKey(draft: AutoBatchDraft, files: File[] = [], kolFile: File | null = null,
  store: AttemptStorage = attemptStorage(), newKey?: () => string): AutoAttempt {
  store.removeItem(LEGACY_CREATE_KEY)
  const fingerprint = attemptFingerprint(draft, files, kolFile)
  const attempt = attemptFor(readAttempt(store), fingerprint, newKey)
  store.setItem(AUTO_ATTEMPT_KEY, JSON.stringify(attempt))
  return attempt
}

/** A key already bound to different input can never succeed again, so it is
 * dropped after a proven conflict: the next submit starts a new attempt. */
export function discardAttempt(store: AttemptStorage = attemptStorage()): void {
  store.removeItem(AUTO_ATTEMPT_KEY)
}
