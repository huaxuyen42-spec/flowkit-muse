export type ProductionStatus = 'DRAFT' | 'PREPARING' | 'GENERATING_IMAGE' | 'GENERATING_CLIPS' | 'FINALIZING' | 'COMPLETED' | 'FAILED' | 'WAITING_CONNECTION'
export interface FlowTarget { project_id: string; account_path: string; tab_id: number; connection_id: string; selected_url?: string }
export type ItemStatus = 'PENDING' | 'PROCESSING' | 'COMPLETED' | 'FAILED'
export interface ProductionAsset {
  id: string; job_id: string; kind: 'REFERENCE' | 'GENERATED_IMAGE' | 'CLIP' | 'FINAL_VIDEO'
  status: ItemStatus; download_status: ItemStatus | null; file_url: string | null
  flow_media_id: string | null; remote_url: string | null; local_path: string | null
  metadata: { video_reset_retained?: boolean; local_cleanup?: { state: 'PENDING' | 'CLEANED' | 'RETAINED'; run_id: string }; filename?: string; width?: number; height?: number; duration?: number; local_verified?: boolean; download_error?: string | null }
}
export interface ProductionClip {
  id: string; position: number; prompt: string; status: ItemStatus; error: string | null; output_video: ProductionAsset | null
}
export interface ProductionJob {
  execution_target?: 'IMAGE' | 'CLIPS' | 'FINAL'
  flow_target?: FlowTarget | null
  can_retry_reference?: boolean
  id: string; name: string; status: ProductionStatus; current_stage: string; created_at: string; updated_at?: string
  archived_at?: string | null; flowkit_project_id: string; orientation: string; material: string
  error: string | null; image_prompt: string; references: ProductionAsset[]; generated_image: ProductionAsset | null
  clips: ProductionClip[]; final_video: ProductionAsset | null
  assets?: ProductionAsset[]
  /** Persisted video model; null/absent = not recorded (historical job). */
  video_model_key?: string | null
  ingredient_media_id?: string | null
  review_mode?: ReviewMode; approved_image_asset_id?: string | null
  video_engine?: VideoEngine
}
export type ReviewMode = 'AUTO' | 'PHASED' | 'HYBRID'
/** Batch pages: MUSE is a HYBRID batch whose clips run on Muse (video_engine MUSE). */
export type BatchPageMode = ReviewMode | 'MUSE'
export type VideoEngine = 'FLOW' | 'GOOGLE_VIDS' | 'MUSE'
export type BatchStatus = 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'COMPLETED_WITH_ERRORS' | 'FAILED'
export interface ProductionBatchItem {
  batch_id: string; job_id: string; position: number; status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED'
  dispatch_started_at: string | null; dispatched_at: string | null; last_error: string | null; job: ProductionJob
}
export interface ProductionBatch {
  id: string; deleted_items?: number; source: 'SELECTED' | 'ALL'; status: BatchStatus; total_items: number; completed_items: number
  created_at: string; started_at: string | null; completed_at: string | null; items: ProductionBatchItem[]
}
export interface JobInput {
  flow_target?: FlowTarget | null
  name: string; flowkit_project_id: string; image_prompt: string; orientation: string; material: string
  clips: { position: number; prompt: string }[]
  video_model_key?: string
}
export interface ProjectOption { id: string; name: string; status: string }
export interface MaterialOption { id: string; name: string }
export interface ProductionPresetAsset {
  id: string; file_url: string; metadata: { filename?: string; width?: number; height?: number; size_bytes?: number; content_type?: string }
}
export interface ProductionPreset {
  id: string; name: string; description: string | null
  orientation: string; material: string; image_prompt: string; clip_prompts: string[]
  image_model?: FlowImageModel | null; image_thinking?: FlowImageThinking | null; image_resolution?: FlowImageResolution | null
  video_model_key?: string | null; vids_model?: VidsModel | null; vids_aspect_ratio?: VidsAspectRatio | null; vids_duration_sec?: VidsDuration | null
  kol_enabled: boolean; kol_asset: ProductionPresetAsset | null; archived_at: string | null; created_at: string; updated_at: string
}
export interface ProductionPresetDraft {
  name: string; description: string; orientation: string; material: string
  image_prompt: string; clip_prompts: string[]; kol_enabled: boolean
  image_model?: FlowImageModel | null; image_thinking?: FlowImageThinking | null; image_resolution?: FlowImageResolution | null
  video_model_key?: string | null; vids_model?: VidsModel | null; vids_aspect_ratio?: VidsAspectRatio | null; vids_duration_sec?: VidsDuration | null
}
export interface CustomDefaults {
  flow_target?: FlowTarget | null
  flowkit_project_id: string; orientation: string; material: string; image_prompt: string; clip_prompts: string[]
  applied_preset?: AppliedPresetSnapshot | null
  /** Batch-level video model, copied into every job when the batch is saved. */
  video_model_key?: string
}
export interface CustomJobDraft {
  flow_target?: FlowTarget | null
  client_row_id: string; name: string; image_prompt: string; files: File[]
  flowkit_project_id: string; orientation: string; material: string; clip_prompts: string[]
  preset_id?: string | null; preset_name_at_creation?: string | null; preset_kol_asset_id?: string | null
}
export interface ProductionBulkResult { jobs: { client_row_id: string; job: ProductionJob }[] }

export interface AppliedPresetSnapshot {
  preset_id: string; preset_name_at_creation: string; preset_kol_asset_id: string | null; kol_asset: ProductionPresetAsset | null
}
export interface AutoBatchDraft {
  image_engine?: 'FLOW' | 'MUSE'
  image_model?: FlowImageModel | null
  image_thinking?: FlowImageThinking | null
  image_resolution?: FlowImageResolution | null
  video_prompt_mode?: 'COMMON' | 'JSON'
  flow_target?: FlowTarget | null
  name: string; flowkit_project_id: string; orientation: string; material: string; image_prompt: string
  clip_prompts: string[]; kol_enabled: boolean; applied_preset?: AppliedPresetSnapshot | null
  pending_file_names?: string[]; pending_kol_name?: string
  /** New plans default to Lite; a stored plan keeps exactly what was persisted (null = not recorded). */
  video_model_key?: string | null
  /** Only sent when PHASED or HYBRID, so AUTO create payloads stay byte-identical. */
  review_mode?: ReviewMode
  /** Hybrid-only engine config; sent only when review_mode is HYBRID. */
  video_engine?: VideoEngine
  vids_profile_id?: string | null
  vids_model?: VidsModel
  vids_aspect_ratio?: VidsAspectRatio
  vids_duration_sec?: VidsDuration
  /** Flow x Muse only: requested clip length (Muse decides the real one). */
  muse_duration_sec?: MuseDuration
}
export type MuseDuration = 5 | 6 | 8 | 10
export type FlowImageModel = 'NANO_BANANA_3' | 'NANO_BANANA_2_1' | 'NANO_BANANA_2_LITE' | 'NANO_BANANA_PRO'
export type FlowImageThinking = 'LOW' | 'MEDIUM' | 'HIGH'
export type FlowImageResolution = '1K' | '2K'
export type VidsModel = 'OMNI_1080P' | 'OMNI_720P'
export type VidsAspectRatio = '9:16' | '16:9'
export type VidsDuration = 8 | 10
/** Read-only projection of one LAB profile (GET /api/profiles). FlowKit never stores credentials. */
/** Identity observed by the LAB (step 1 of Issue #8). Only `verified` plus an
 * email is a real Google identity; `account_label` never is. */
export interface VidsProfileIdentity {
  email?: string | null; name?: string | null
  status?: 'verified' | 'unverified' | 'changed' | 'error' | string | null
  verified_at?: string | null; checked_at?: string | null; error?: string | null
}
/** Known quota evidence only: status unknown/ok/capped, never an invented reset. */
export interface VidsProfileQuota { status?: string | null; evidence?: string | null; observed_at?: string | null }
export interface VidsProfile {
  id: string; name: string; account_label?: string | null; status?: string | null
  human_status?: string | null; enabled?: boolean; watermark_mode?: string | null
  cooldown_until?: string | null
  identity?: VidsProfileIdentity | null; quota?: VidsProfileQuota | null
}
export interface VidsProfilesResult {
  available: boolean; profiles: VidsProfile[]; error: string | null
  management_url?: string | null
}
/** Ordered backup account of ONE batch, with its identity snapshot at save time. */
export interface VidsAccountBackup { profile_id: string; position: number; identity?: VidsProfileIdentity | null }
/** Requested vs actual account evidence of one Vids attempt. `actual_status`
 * is UNVERIFIED until the LAB records real execution proof — never inferred
 * from the profile's current account. */
export interface VidsAttemptAccount {
  requested_profile_id: string; requested_identity?: VidsProfileIdentity | null
  requested_identity_verified: boolean
  actual_profile_id?: string | null; actual_identity?: VidsProfileIdentity | null
  actual_evidence?: string | null; actual_recorded_at?: string | null
  actual_status: 'VERIFIED' | 'UNVERIFIED'; actual_label: string
}
export interface VidsAccountAttempt extends VidsAttemptAccount {
  attempt_id: string; job_id: string; job_name?: string | null
  clip_id?: string | null; clip_position?: number | null
  created_at: string; task_status: string; lab_status?: string | null; lab_task_id?: string | null
}
/** Short, durable status of the auto-switch service of ONE batch. */
export interface VidsSwitchStatus {
  state: 'NONE' | 'WAITING' | 'UNKNOWN' | 'STOPPED' | 'SWITCHED' | string
  message: string | null
  counts: Record<string, number>
  active: number; switched: number; stopped: number; unknown: number
  source_profile_id?: string | null; target_profile_id?: string | null
  source_identity_email?: string | null; source_identity_name?: string | null
  target_identity_email?: string | null; target_identity_name?: string | null
  updated_at?: string | null
}
export interface VidsAccountsResult {
  batch_id: string; profile_id: string | null; auto_switch: boolean
  backups: VidsAccountBackup[]; attempts: VidsAccountAttempt[]
  lab: { available: boolean; profiles: VidsProfile[]; error: string | null; management_url: string }
  switching_active: boolean; switch: VidsSwitchStatus; unverified_actual_label: string
}
/** One-line result of the shared "Tiếp tục tạo video" action (HYBRID lane). */
export interface VidsBulkItem { job_id: string; clip_id?: string; lab_task_id?: string | null; reason?: string | null; message?: string | null }
export interface VidsBulkScheduler { started: boolean; owned: boolean; running: boolean; scope_size: number; owner: string | null; reason: string | null }
export interface VidsBulkSummary {
  requested: number; approved: string[]; already_approved?: string[]; submitted: VidsBulkItem[]; skipped: VidsBulkItem[]
  blocked: VidsBulkItem[]; errors: VidsBulkItem[]; scheduler: VidsBulkScheduler
}
/** 202 payload of `/vids/start`: the Tab-3 video review plus this turn's action
 * summary. It has `groups`, not `items`/`counts`, and must never replace the
 * Tab-2 image review state. */
export interface VidsStartResult { action?: VidsBulkSummary }
/** 202 payload of `/vids/retry-failed`: bulk retry of terminally FAILED Vids
 * clips. Max Workers bounds the generations running at once, never the number
 * of queued tasks; `queued` counts every task the single scope covers. */
export interface VidsBulkRetrySummary {
  candidates: number; submitted: VidsBulkItem[]; skipped: VidsBulkItem[]; errors: VidsBulkItem[]
  queued: number; resume_hint?: boolean
  scheduler: { started: boolean; running: boolean; queued: number; owner: string | null
               reason: string | null; max_concurrent_generations?: number; error?: string | null }
}
export interface VidsSchedulerState {
  reachable: boolean; running: boolean; scope_active: boolean; scope_size: number
  queued_tasks: number; can_resume: boolean; resume_block_reason: string | null; error: string | null
  /** Per-batch Max Workers (generations inside ONE profile/tab) and the live count. */
  max_workers?: number; max_concurrent_generations?: number; active_generations?: number; owned?: boolean
  /** Response of the concurrency PUT: what was stored and whether the running scope took it. */
  saved?: number; hot_applied?: boolean; hot_error?: string | null
}
export interface ProductionInputAsset {
  id: string; role: 'REF_A' | 'KOL'; file_url: string
  metadata: { filename?: string; width?: number; height?: number; size_bytes?: number; content_type?: string }
}
export interface ProductionInputItem {
  id: string; position: number; original_filename: string; job_id: string | null
  /** Null for legacy/fixture rows created without a persisted input asset upload. */
  ref_asset: ProductionInputAsset | null
}
export interface ProductionInputSummary {
  production_jobs_expected: number; generated_images_expected: number; generated_clips_expected: number
  final_videos_expected: number; kol_images: number; draft: number; completed: number; failed: number; waiting: number
}
export type ProductionExecutionTarget = 'IMAGE' | 'CLIPS' | 'FINAL'
export interface ProductionInputStageSummary { images_completed: number; clips_completed: number; finals_completed: number }
export interface ProductionInputExecution {
  job_id: string; target: ProductionExecutionTarget | null; boundary_state: string | null
  image_completed: boolean; clips_completed: number; clips_expected: number; final_completed: boolean; status: ProductionStatus
  coordinator_batch_id: string | null; coordinator_target: ProductionExecutionTarget | null; coordinator_error: string | null
}
export interface ProductionInputBatch extends AutoBatchDraft {
  id: string; mode: 'AUTO'; review_mode?: ReviewMode; materialized_at: string | null; created_at: string; updated_at: string
  lifecycle: 'DRAFT_INPUT' | 'JOBS_CREATED' | 'PARTIALLY_EXECUTED' | 'COMPLETED'
  items: ProductionInputItem[]; kol_asset: ProductionInputAsset | null; jobs: ProductionJob[]; summary: ProductionInputSummary
  stage_summary: ProductionInputStageSummary; execution: ProductionInputExecution[]
}
export interface ProductionInputExecuteResult {
  batch: ProductionBatch; created: boolean; eligible_count: number; excluded_count: number
  excluded: { item_id?: string; job_id?: string; reason: string }[]
}

export type CleanupDecision = 'PROTECTED' | 'CANDIDATE' | 'UNKNOWN'
export type CleanupOwnerType = 'PRODUCTION_JOB' | 'PRODUCTION_INPUT_BATCH' | 'PRODUCTION_PRESET'
export type CleanupCandidateClass = 'OWNER_CONFINED_ORPHAN_REFERENCE' | 'SUPERSEDED_OWNER_FILE' | 'MATERIALIZED_INPUT_ASSET' | 'TERMINAL_INPUT_PLAN_METADATA' | 'REPLACED_PRESET_KOL' | 'SCOPED_JOB_FILE' | 'COMPLETED_INTERMEDIATE'
export interface CleanupPolicySnapshot {
  policy_id: string; name: string; description: string; enabled_candidate_classes: CleanupCandidateClass[]
  minimum_ages: Record<CleanupCandidateClass, number>
}
export interface CleanupPolicyOverrides { enabled_candidate_classes: CleanupCandidateClass[]; minimum_ages: Record<CleanupCandidateClass, number> }
export interface CleanupDecisionTotal { count: number; bytes: number }
export interface CleanupTotals {
  total_count: number; total_bytes: number; by_decision: Record<CleanupDecision, CleanupDecisionTotal>
  by_owner_type?: Record<string, CleanupDecisionTotal>; by_reason?: Record<string, CleanupDecisionTotal>
  by_candidate_class?: Record<string, CleanupDecisionTotal>
}
export interface CleanupStorageSummary extends CleanupTotals { policy: CleanupPolicySnapshot }
export interface CleanupInventoryItem {
  id: string; run_id?: string; position?: number; owner_type: CleanupOwnerType; owner_id: string
  record_type: string | null; record_id: string | null; relative_path: string | null; expected_root: string
  reason_code: string; decision: CleanupDecision; observed_size: number | null; observed_sha256: string | null
  observed_mtime_ns: number | null; source_updated_at: string | null; source_evidence: Record<string, unknown>
  candidate_class?: CleanupCandidateClass | null; age_days?: number | null
  result_status?: string; actual_reclaimed_bytes?: number | null; error_code?: string | null; error?: string | null
}
export interface CleanupInventoryPage { policy: CleanupPolicySnapshot; total: number; limit: number; offset: number; items: CleanupInventoryItem[] }
export type CleanupItemResult = 'PENDING' | 'DELETED' | 'ALREADY_ABSENT' | 'SKIPPED_PROTECTED' | 'SKIPPED_CHANGED' | 'FAILED_RETRYABLE' | 'FAILED_TERMINAL'
export interface CleanupReceiptItem {
  id: string; position: number; owner_type: CleanupOwnerType; owner_id: string
  record_type: string | null; record_id: string | null; expected_root: string; relative_path: string | null
  expected_size: number | null; expected_sha256: string | null
  result_status: CleanupItemResult; actual_reclaimed_bytes: number; attempts: number
  error_code: string | null; error: string | null
}
export interface CleanupReceipt {
  action: 'execute' | 'retry'; executed_at: string
  deleted_count: number; deleted_bytes: number; already_absent_count: number
  skipped_protected_count: number; skipped_changed_count: number
  failed_retryable_count: number; failed_terminal_count: number; pending_count: number
  items: CleanupReceiptItem[]
}
export interface CleanupDryRun extends CleanupTotals {
  id: string; lifecycle: 'PLANNING' | 'READY' | 'EXECUTING' | 'COMPLETED' | 'COMPLETED_WITH_ERRORS' | 'FAILED' | 'STALE'
  policy_snapshot: CleanupPolicySnapshot; scan_started_at: string; scan_completed_at: string | null; candidate_fingerprint: string | null
  candidate_count: number; protected_count: number; unknown_count: number; candidate_bytes: number; protected_bytes: number
  created_at: string; updated_at: string; completed_at?: string | null; error_code?: string | null; error?: string | null
  receipt?: CleanupReceipt | null
  totals: CleanupTotals; items: CleanupInventoryItem[]
}
export interface CleanupDryRunList { total: number; limit: number; offset: number; items: CleanupDryRun[] }

// --- Task 12D Delivery Library (docs/production-task12-spec.md §11) ---

export type DeliveryStatus = 'IN_REVIEW' | 'APPROVED' | 'REJECTED' | 'PUBLISHED' | 'ARCHIVED'
export type DeliveryFormatHint = 'SHORT' | 'LONG'
export interface DeliverySummaryStatus { count: number; bytes: number }
export interface DeliverySummary {
  total: number; total_bytes: number
  by_status: Record<DeliveryStatus, { count: number; bytes: number }>
}
export interface Delivery {
  id: string; job_id: string; final_asset_id: string
  final_sha256: string; final_size_bytes: number; final_duration: number
  final_width: number; final_height: number; final_fps: number; audio_present: boolean
  orientation: 'HORIZONTAL' | 'VERTICAL'; material: string; flowkit_project_id: string
  preset_id: string | null; preset_name_at_creation: string | null; clip_count: number
  title: string; description: string | null; tags: string[]; channel: string | null
  language: string | null; scheduled_for: string | null; published_url: string | null
  status: DeliveryStatus; review_note: string | null; notes: string | null
  previous_status: DeliveryStatus | null
  job_created_at: string; created_at: string; updated_at: string
  reviewed_at: string | null; published_at: string | null; archived_at: string | null
  format_hint: DeliveryFormatHint; file_url: string
}
export interface DeliveryDetail extends Delivery {
  download_url: string; job_url: string; batch_url: string | null; suggested_title: string
}
export interface DeliveryList { total: number; limit: number; offset: number; items: Delivery[]; by_status: Record<DeliveryStatus, number> }
export interface DeliveryFilters {
  status?: string; preset_id?: string; material?: string; orientation?: string
  search?: string; date_from?: string; date_to?: string
}
export interface DeliveryMetadataDraft {
  title: string; description: string; tagsText: string; channel: string
  language: string; scheduled_for: string; published_url: string; notes: string
}

// --- Task 12E Delivery workflow integration (docs/production-task12-spec.md §11) ---

/** Task 12C job helper `GET /api/production/jobs/{job_id}/delivery`. The backend
 * owns eligibility and reflected persisted state; the UI never re-derives it. */
export interface JobDeliveryState {
  job_id: string; eligible: boolean; reason: string | null
  delivery_id: string | null; delivery_status: DeliveryStatus | null; delivery: Delivery | null
}
export interface DeliveryIntakeSkip { job_id: string; reason: string }
export interface DeliveryBulkReport { created: Delivery[]; existing: Delivery[]; skipped: DeliveryIntakeSkip[] }

export type PhasedPhase = 'SETUP' | 'IMAGE_GENERATION' | 'IMAGE_REVIEW' | 'IMAGES_READY' | 'CLIP_GENERATION' | 'CLIPS_READY'
export type PhasedImageState = 'NOT_STARTED' | 'GENERATING' | 'REGENERATING' | 'WAITING' | 'READY' | 'FAILED' | 'UNKNOWN'
export interface PhasedImageVersion {
  image_engine?: 'FLOW' | 'MUSE' | 'MANUAL'; aspect_warning?: boolean; config_warning?: string | null; history_only?: boolean
  image_model?: FlowImageModel | null; image_thinking?: FlowImageThinking | null; image_resolution?: FlowImageResolution | null
  asset_id: string; version: number; status: 'READY' | 'GENERATING' | 'FAILED' | 'UNKNOWN'
  decision: 'PENDING' | 'APPROVED' | 'REJECTED'; prompt: string | null; preview_url: string | null; error: string | null; created_at: string
}
export interface PhasedReviewItem {
  can_upload_manual?: boolean; manual_upload_block_reason?: string | null
  ai_export_stale?: boolean
  image_model?: FlowImageModel | null; image_thinking?: FlowImageThinking | null; image_resolution?: FlowImageResolution | null
  item_id: string; position: number; original_filename: string; ref_asset_url: string | null
  job_id: string; name: string; job_status: ProductionStatus; error: string | null; image_prompt: string
  image_state: PhasedImageState; selected_asset_id: string | null; selection: 'AUTO' | 'MANUAL' | null
  current_asset_id: string | null; ready_for_video: boolean
  video_block_reason: string | null; clips_started: boolean; clips_completed: number; clips_total: number
  clip_state: 'NOT_STARTED' | 'GENERATING' | 'READY' | 'FAILED'
  can_regenerate: boolean; regenerate_block_reason: string | null; versions: PhasedImageVersion[]
  regenerate_requires_confirmation?: boolean
  auto_count: number
  can_retry_upload?: boolean; retry_upload_reason?: string | null
}
export interface PhasedAutoRetryConfig {
  batch_id: string | null; image_enabled: boolean; video_enabled: boolean
  max_attempts: number; interval_seconds: number
  /** Batch-specific timeout before media ID discovery. */
  video_abandon_after_seconds: number
}
export interface PhasedPauseState {
  batch_id: string; image_paused: boolean; video_paused: boolean; updated_at: string | null
}
export interface PhasedReview {
  batch_id: string; review_mode: ReviewMode; phase: PhasedPhase; total: number
  video_engine?: VideoEngine; video_prompt_mode?: 'COMMON' | 'JSON'
  counts: Record<PhasedImageState, number>; items: PhasedReviewItem[]
  can_continue: boolean; continue_block_reason: string | null
  eligible_count: number; transitioned_job_ids?: string[]; skipped_job_ids?: string[]
}

export interface PromptJSONDocument {
  schema_version: '1.0'; batch_manifest_id: string
  products: { item_key: string; clips: { position: number; prompt: string }[] }[]
}
export interface PromptJSONPreview {
  valid: boolean; preview_fingerprint: string; batch_manifest_id: string
  products: { item_key: string; job_id: string | null; product_name: string | null; selected_asset_id: string | null; clips: { position: number; prompt: string }[]; error: string | null }[]
  missing: { item_key: string; job_id: string; product_name: string }[]
}
export interface PromptJSONReceipt {
  batch_id: string; batch_manifest_id: string; applied_job_ids: string[]; idempotency_key: string
}

// --- Mid-flight Flow target switch (PHASED only) ---

export type RetargetStatus = 'IDLE' | 'SWITCHING' | 'PREPARED' | 'CONTINUING' | 'APPLIED' | 'FAILED'
export type RetargetMediaStatus = 'PENDING' | 'UPLOADING' | 'COMPLETED' | 'UNKNOWN' | 'FAILED'
export type RetargetJobStatus = 'PENDING' | 'BLOCKED' | 'FAILED' | 'READY'
export interface RetargetJobState {
  job_id: string; status: RetargetJobStatus | string; target_key: string
  progress: { media_total?: number; media_completed?: number; [key: string]: unknown }
  error: string | null
}
export interface RetargetMediaState {
  asset_id: string; job_id: string; kind: 'REFERENCE' | 'GENERATED_IMAGE' | 'CLIP' | string
  status: RetargetMediaStatus; error: string | null
}
/** Persisted switch state; `locked` blocks every new dispatch of the batch. */
export interface RetargetState {
  batch_id: string; revision: number; status: RetargetStatus; target: FlowTarget | null
  previous_targets: FlowTarget[]; error: string | null
  jobs: RetargetJobState[]; media: RetargetMediaState[]
  can_continue: boolean; locked: boolean
}
export interface RetargetContinue extends RetargetState { queued: number }
export interface RetargetBlocked {
  job_id: string; position: number; name: string; scope: 'JOB' | 'CLIP'; clip_position?: number; reason: string
}
export interface RetargetMediaNeed {
  job_id: string; name: string; asset_id: string; kind: 'REFERENCE' | 'GENERATED_IMAGE' | 'CLIP'
  clip_position?: number; local_available: boolean; reason: string | null
}
export interface RetargetJobNeed {
  job_id: string; position: number; name: string; phase: 'IMAGE' | 'CLIPS'; missing_clips: number; clips: number
}
/** Read-only preview: what would move, what stays, what is blocked. */
export interface RetargetPreview {
  batch_id: string; revision: number; current_targets: FlowTarget[]; target: FlowTarget; project_name: string
  phase: 'IMAGE' | 'CLIPS'; jobs_total: number; clips_total: number; clips_completed: number; clips_eligible: number
  jobs: RetargetJobNeed[]; blocked: RetargetBlocked[]; media: RetargetMediaNeed[]
  warnings: string[]; apply_hint: string
}
