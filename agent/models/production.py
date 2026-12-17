"""Production Studio data contracts. No generation or execution behavior."""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator

from agent.models.enums import Orientation
from agent.services.flow_target import FlowTarget, check_project

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Position = Annotated[int, Field(strict=True, ge=1)]
def _enabled_video_model(value):
    if value == 'macaron_cookie_r2v_8s':
        raise ValueError('Omni 1.2 Ingredients 8s is disabled.')
    return value


# Other historical/unknown keys remain readable; 8s cannot enter a new API write.
VideoModelKey = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9_]*$"), AfterValidator(_enabled_video_model)]
JobStatus = Literal[
    "DRAFT", "PREPARING", "GENERATING_IMAGE", "GENERATING_CLIPS",
    "FINALIZING", "COMPLETED", "FAILED", "WAITING_CONNECTION",
]
JobFilter = Literal["DRAFT", "RUNNING", "COMPLETED", "FAILED", "ARCHIVED"]
Stage = Literal["DRAFT", "PREPARING", "GENERATING_IMAGE", "GENERATING_CLIPS", "FINALIZING"]
ItemStatus = Literal["PENDING", "PROCESSING", "COMPLETED", "FAILED"]
ExecutionTarget = Literal["IMAGE", "CLIPS", "FINAL"]
AssetKind = Literal["REFERENCE", "GENERATED_IMAGE", "CLIP", "FINAL_VIDEO"]
ReferenceRole = Literal["LEGACY", "REF_A", "KOL"]
ReviewMode = Literal["AUTO", "PHASED", "HYBRID"]
VideoPromptMode = Literal["COMMON", "JSON"]
VideoEngine = Literal["FLOW", "GOOGLE_VIDS", "MUSE"]
VidsModel = Literal["OMNI_1080P", "OMNI_720P"]
VidsAspectRatio = Literal["9:16", "16:9"]
VidsDuration = Literal[8, 10]
MuseAspectRatio = Literal["9:16", "16:9"]
FlowImageModel = Literal["NANO_BANANA_3", "NANO_BANANA_2_1", "NANO_BANANA_2_LITE", "NANO_BANANA_PRO"]
FlowImageThinking = Literal["LOW", "MEDIUM", "HIGH"]
FlowImageResolution = Literal["1K", "2K"]


def json_prompts_allowed(review_mode, video_engine):
    """JSON video prompts: PHASED (Flow clips) or Flow x Muse (HYBRID + MUSE)."""
    return review_mode == "PHASED" or (review_mode == "HYBRID" and video_engine == "MUSE")
# Requested length only: Muse decides the real clip duration.
MuseDuration = Literal[5, 6, 8, 10]


class ProductionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptJSONClip(ProductionInput):
    position: Annotated[int, Field(strict=True, ge=1, le=5)]
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class PromptJSONProduct(ProductionInput):
    item_key: str = Field(pattern=r"^P[0-9]{3,}$", max_length=12)
    clips: list[PromptJSONClip] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def continuous_positions(self):
        if [clip.position for clip in self.clips] != list(range(1, len(self.clips) + 1)):
            raise ValueError("Clip positions must start at 1 and be continuous in order.")
        return self


class PromptJSONDocument(ProductionInput):
    schema_version: Literal['1.0']
    batch_manifest_id: UUID
    products: list[PromptJSONProduct] = Field(min_length=1, max_length=100)


class PromptJSONExport(ProductionInput):
    job_ids: list[UUID] = Field(min_length=1, max_length=100)


class PromptJSONApply(ProductionInput):
    document: PromptJSONDocument
    preview_fingerprint: str = Field(pattern=r'^[a-f0-9]{64}$')
    confirmed: Literal[True]


class FlowBoundInput(ProductionInput):
    flow_target: FlowTarget | None = None

    @model_validator(mode="after")
    def validate_flow_target(self):
        project = getattr(self, "flowkit_project_id", None)
        if self.flow_target is not None and project is not None:
            check_project(self.flow_target, project)
        return self


class ProductionClipCreate(ProductionInput):
    position: Position
    prompt: NonEmptyText


class ProductionReferenceCreate(ProductionInput):
    position: Position
    local_path: NonEmptyText | None = None
    flow_media_id: UUID | None = None
    remote_url: NonEmptyText | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    reference_role: ReferenceRole = "LEGACY"


class ProductionInputBatchCreate(FlowBoundInput):
    name: NonEmptyText
    flowkit_project_id: UUID | None = None
    orientation: Orientation = "HORIZONTAL"
    material: str = Field(default="realistic", pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: NonEmptyText
    image_engine: Literal['FLOW', 'MUSE'] = 'FLOW'
    image_model: FlowImageModel | None = None
    image_thinking: FlowImageThinking | None = None
    image_resolution: FlowImageResolution | None = None
    clip_prompts: list[NonEmptyText] = Field(default_factory=list, max_length=5)
    video_prompt_mode: VideoPromptMode = "COMMON"
    kol_enabled: bool = False
    video_model_key: VideoModelKey | None = None
    preset_id: UUID | None = None
    preset_name_at_creation: str | None = Field(default=None, max_length=120)
    preset_kol_asset_id: UUID | None = None
    review_mode: ReviewMode = "AUTO"
    video_engine: VideoEngine = "FLOW"
    vids_profile_id: NonEmptyText | None = None
    vids_model: VidsModel = "OMNI_1080P"
    vids_aspect_ratio: VidsAspectRatio = "9:16"
    vids_duration_sec: VidsDuration = 8
    muse_aspect_ratio: MuseAspectRatio = "9:16"
    muse_duration_sec: MuseDuration = 8

    @model_validator(mode="after")
    def validate_video_prompts(self):
        if self.flowkit_project_id is None and self.image_engine != 'MUSE':
            raise ValueError('Choose an existing active FlowKit project.')
        if self.video_prompt_mode == "JSON" and not json_prompts_allowed(self.review_mode, self.video_engine):
            raise ValueError("JSON video prompts require PHASED or Flow x Muse mode.")
        if self.video_prompt_mode == "COMMON" and not self.clip_prompts:
            raise ValueError("COMMON mode requires at least one clip prompt.")
        return self

    @field_validator("orientation", mode="before")
    @classmethod
    def normalize_orientation(cls, value):
        if isinstance(value, str):
            return {"LANDSCAPE": "HORIZONTAL", "PORTRAIT": "VERTICAL"}.get(value, value)
        return value


class ProductionInputBatchUpdate(FlowBoundInput):
    expected_updated_at: NonEmptyText
    name: NonEmptyText | None = None
    flowkit_project_id: UUID | None = None
    orientation: Orientation | None = None
    material: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: NonEmptyText | None = None
    image_engine: Literal['FLOW', 'MUSE'] | None = None
    image_model: FlowImageModel | None = None
    image_thinking: FlowImageThinking | None = None
    image_resolution: FlowImageResolution | None = None
    clip_prompts: list[NonEmptyText] | None = Field(default=None, max_length=5)
    video_prompt_mode: VideoPromptMode | None = None
    kol_enabled: bool | None = None
    video_model_key: VideoModelKey | None = None
    video_engine: VideoEngine | None = None
    vids_profile_id: NonEmptyText | None = None
    vids_model: VidsModel | None = None
    vids_aspect_ratio: VidsAspectRatio | None = None
    vids_duration_sec: VidsDuration | None = None
    muse_aspect_ratio: MuseAspectRatio | None = None
    muse_duration_sec: MuseDuration | None = None

    @field_validator("orientation", mode="before")
    @classmethod
    def normalize_orientation(cls, value):
        if isinstance(value, str):
            return {"LANDSCAPE": "HORIZONTAL", "PORTRAIT": "VERTICAL"}.get(value, value)
        return value


class ProductionDraftBatchUpdate(ProductionInputBatchCreate):
    """Full config plus a server-issued digest of every affected draft snapshot."""
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProductionInputOrder(ProductionInput):
    item_ids: list[UUID] = Field(min_length=1, max_length=100)


class ProductionInputBatchExecute(ProductionInput):
    target: ExecutionTarget
    idempotency_key: NonEmptyText


class PhasedImageSelect(ProductionInput):
    asset_id: UUID


class PhasedContinueClips(ProductionInput):
    # Optional: only the products the operator ticked advance. No body keeps the
    # historical "every eligible product" behaviour.
    job_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=100)


class VidsStartSelected(ProductionInput):
    # The exact products of one Hybrid video action; nothing else is touched.
    job_ids: list[UUID] = Field(min_length=1, max_length=100)


class VidsConcurrencyConfig(ProductionInput):
    # Max Workers of ONE Hybrid batch: generations inside a single profile/tab.
    # The band matches what one Chrome tab can really drive.
    max_workers: int = Field(ge=1, le=5)


class VidsAccountConfig(ProductionInput):
    # Issue #8 step 2 stores configuration only: no dispatch, no auto-switch.
    profile_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    auto_switch: bool = False
    backup_profile_ids: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]] = Field(default_factory=list, max_length=10)


class MuseClipGenerate(ProductionInput):
    # Flow x Muse: the gateway pins this account and runs the clip exactly once.
    account_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    # Request-local prompt override (this version only).
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, max_length=8000)] | None = None


class MuseBatchAccounts(ProductionInput):
    # Empty = clear the selection (the dashboard saves on every tick).
    account_ids: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]] = Field(
        max_length=500)


class MuseSchedulerLimits(ProductionInput):
    # None/0 for max_workers = one video per selected usable account.
    max_workers: int | None = Field(default=None, ge=0, le=50)
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    # Auto Retry video (Muse lane). The count is the operator's own budget: no
    # upper bound. It never counts the first try of a clip.
    retry_enabled: bool | None = None
    retry_max_attempts: int | None = Field(default=None, ge=1)
    retry_interval_seconds: int | None = Field(default=None, ge=5, le=3600)


class MuseReconcile(ProductionInput):
    # The operator checked muse.ai: the UNKNOWN clip produced no usable video.
    confirm_no_video: Literal[True]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None


class PhasedClipRegenerate(ProductionInput):
    asset_id: UUID | None = None
    expected_request_id: UUID | None = None
    confirmed: bool = False
    accept_unknown: bool = False
    # Request-local prompt override: attached to the new attempt only; the clip's
    # stored prompt and historical attempts are never rewritten.
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, max_length=8000)] | None = None


class PhasedConfirmLostVideos(ProductionInput):
    confirm: Literal[True]
    request_ids: list[UUID] = Field(min_length=1)


class PhasedImageRegenerate(ProductionInput):
    expected_asset_id: UUID | None = None
    image_prompt: Annotated[str, StringConstraints(strip_whitespace=True, max_length=8000)] | None = None
    accept_unknown: bool = False
    image_model: FlowImageModel | None = None
    image_thinking: FlowImageThinking | None = None
    image_resolution: FlowImageResolution | None = None


class PhasedAutoRetryConfig(ProductionInput):
    # Two independent switches; the attempt count and interval are shared per batch.
    image_enabled: bool = False
    video_enabled: bool = False
    max_attempts: int = Field(default=5, ge=1, le=50)
    interval_seconds: int = Field(default=30, ge=5, le=3600)
    # Per-batch cutoff before a video attempt is abandoned without a media ID.
    video_abandon_after_seconds: int = Field(default=120, ge=60, strict=True)


class PhasedVideoIngredientConfig(ProductionInput):
    # One switch per batch: send the original product photo as video ingredient 2.
    include_ref: bool


class PhasedPauseConfig(ProductionInput):
    # Two independent dispatch brakes; only omitted fields keep their value.
    image_paused: bool | None = None
    video_paused: bool | None = None


class PhasedDiscardPending(ProductionInput):
    # Require explicit confirmation before closing queued work.
    confirm: bool


class PhasedRetargetPreview(ProductionInput):
    target: FlowTarget


class PhasedRetargetApply(PhasedRetargetPreview):
    revision: int = Field(ge=0)
    idempotency_key: NonEmptyText


class PhasedRetargetContinue(ProductionInput):
    revision: int = Field(ge=0)


class ProductionJobCreate(FlowBoundInput):
    name: NonEmptyText
    flowkit_project_id: UUID
    orientation: Orientation = "HORIZONTAL"
    material: str = Field(default="realistic", pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: NonEmptyText
    references: list[ProductionReferenceCreate] = Field(default_factory=list)
    clips: list[ProductionClipCreate] = Field(min_length=1, max_length=5)
    video_model_key: VideoModelKey | None = None
    video_engine: VideoEngine = "FLOW"

    @field_validator("orientation", mode="before")
    @classmethod
    def normalize_orientation(cls, value):
        if isinstance(value, str):
            return {"LANDSCAPE": "HORIZONTAL", "PORTRAIT": "VERTICAL"}.get(value, value)
        return value

    @field_validator("video_engine")
    @classmethod
    def direct_jobs_use_flow_engine(cls, value):
        # GOOGLE_VIDS jobs only exist via Hybrid input-batch materialization; direct
        # creation has no Vids adapter, so it must never claim one.
        if value == "GOOGLE_VIDS":
            raise ValueError("GOOGLE_VIDS jobs are created only by materializing a Hybrid batch.")
        if value == "MUSE":
            raise ValueError("MUSE jobs are created only by materializing a Flow x Muse batch.")
        return value

    @model_validator(mode="after")
    def unique_positions(self):
        if self.video_model_key in ('macaron_cookie_r2v_10s', 'veo_3_1_r2v_lite_low_priority'):
            raise ValueError('Ingredients jobs require PHASED input-batch materialization.')
        for label, items in (("Clip", self.clips), ("Reference", self.references)):
            positions = [item.position for item in items]
            if len(positions) != len(set(positions)):
                raise ValueError(f"{label} positions must be unique.")
        return self


class ProductionBulkJobCreate(ProductionJobCreate):
    client_row_id: UUID
    references: list[ProductionReferenceCreate] = Field(default_factory=list, max_length=0)
    preset_id: UUID | None = None
    preset_name_at_creation: str | None = Field(default=None, max_length=120)
    preset_kol_asset_id: UUID | None = None

    @model_validator(mode="after")
    def validate_preset_kol(self):
        if self.preset_kol_asset_id and not self.preset_id:
            raise ValueError("preset_kol_asset_id requires preset provenance.")
        return self


class ProductionBulkCreate(ProductionInput):
    jobs: list[ProductionBulkJobCreate] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_rows(self):
        row_ids = [job.client_row_id for job in self.jobs]
        if len(row_ids) != len(set(row_ids)):
            raise ValueError("client_row_id values must be unique.")
        return self


class ProductionPresetCreate(ProductionInput):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    orientation: Orientation = "HORIZONTAL"
    material: str = Field(default="realistic", pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: str
    clip_count: int = Field(ge=1, le=5)
    clip_prompts: list[str] = Field(min_length=1, max_length=5)
    kol_enabled: bool = False
    image_model: FlowImageModel | None = None
    image_thinking: FlowImageThinking | None = None
    image_resolution: FlowImageResolution | None = None
    video_model_key: VideoModelKey | None = None
    vids_model: VidsModel | None = None
    vids_aspect_ratio: VidsAspectRatio | None = None
    vids_duration_sec: VidsDuration | None = None

    @field_validator("orientation", mode="before")
    @classmethod
    def normalize_orientation(cls, value):
        if isinstance(value, str):
            return {"LANDSCAPE": "HORIZONTAL", "PORTRAIT": "VERTICAL"}.get(value, value)
        return value

    @model_validator(mode="after")
    def matching_clip_count(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Preset name is required.")
        if not self.image_prompt.strip() or any(not prompt.strip() for prompt in self.clip_prompts):
            raise ValueError("Image and clip prompts must be non-empty.")
        if self.clip_count != len(self.clip_prompts):
            raise ValueError("clip_count must match clip_prompts.")
        return self


class ProductionPresetUpdate(ProductionInput):
    expected_updated_at: NonEmptyText
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    orientation: Orientation | None = None
    material: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: str | None = None
    clip_count: int | None = Field(default=None, ge=1, le=5)
    clip_prompts: list[str] | None = Field(default=None, min_length=1, max_length=5)
    kol_enabled: bool | None = None
    image_model: FlowImageModel | None = None
    image_thinking: FlowImageThinking | None = None
    image_resolution: FlowImageResolution | None = None
    video_model_key: VideoModelKey | None = None
    vids_model: VidsModel | None = None
    vids_aspect_ratio: VidsAspectRatio | None = None
    vids_duration_sec: VidsDuration | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        if len(self.model_fields_set) == 1:
            raise ValueError("Provide at least one field to update.")
        if self.name is not None:
            self.name = self.name.strip()
        if self.image_prompt is not None and not self.image_prompt.strip():
            raise ValueError("Image prompt must be non-empty.")
        if self.clip_prompts is not None and any(not prompt.strip() for prompt in self.clip_prompts):
            raise ValueError("Clip prompts must be non-empty.")
        if self.clip_count is not None and self.clip_prompts is None:
            raise ValueError("clip_count requires clip_prompts.")
        if self.clip_count is not None and self.clip_count != len(self.clip_prompts):
            raise ValueError("clip_count must match clip_prompts.")
        return self


class ProductionPresetDuplicate(ProductionInput):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value):
        value = value.strip()
        if not value: raise ValueError("Preset name is required.")
        return value


class ProductionJobUpdate(FlowBoundInput):
    name: NonEmptyText | None = None
    flowkit_project_id: UUID | None = None
    orientation: Orientation | None = None
    material: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_]{1,63}$")
    image_prompt: NonEmptyText | None = None
    clips: list[ProductionClipCreate] | None = Field(default=None, min_length=1, max_length=5)
    video_model_key: VideoModelKey | None = None

    @field_validator("orientation", mode="before")
    @classmethod
    def normalize_orientation(cls, value):
        if isinstance(value, str):
            return {"LANDSCAPE": "HORIZONTAL", "PORTRAIT": "VERTICAL"}.get(value, value)
        return value

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update.")
        if self.clips is not None:
            positions = [clip.position for clip in self.clips]
            if len(positions) != len(set(positions)):
                raise ValueError("Clip positions must be unique.")
        return self


class ProductionAssetCreate(ProductionInput):
    kind: AssetKind
    clip_id: UUID | None = None
    position: Position | None = None
    local_path: NonEmptyText | None = None
    flow_media_id: UUID | None = None
    remote_url: NonEmptyText | None = None
    status: ItemStatus = "PENDING"
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    reference_role: ReferenceRole | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if (self.kind == "CLIP") != (self.clip_id is not None):
            raise ValueError("Only clip outputs must specify a clip.")
        if (self.kind == "REFERENCE") != (self.position is not None):
            raise ValueError("Only references must specify a position.")
        if (self.kind == "REFERENCE") != (self.reference_role is not None):
            raise ValueError("References must have a role and other assets cannot have one.")
        return self


class ProductionAsset(BaseModel):
    download_status: ItemStatus | None = None
    file_url: str | None = None
    id: str
    job_id: str
    clip_id: str | None = None
    kind: AssetKind
    position: int | None = None
    local_path: str | None = None
    flow_media_id: str | None = None
    remote_url: str | None = None
    status: ItemStatus
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    reference_role: ReferenceRole | None = None
    created_at: str
    updated_at: str


class ProductionAttemptCreate(ProductionInput):
    stage: Literal["PREPARING", "GENERATING_IMAGE", "GENERATING_CLIPS", "FINALIZING"]
    clip_id: UUID | None = None
    asset_id: UUID | None = None
    request_id: UUID | None = None
    external_operation_id: NonEmptyText | None = None
    output_asset_id: UUID | None = None
    status: ItemStatus = "PENDING"
    error: str | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if (self.stage == "GENERATING_CLIPS") != (self.clip_id is not None):
            raise ValueError("Only clip generation attempts must specify a clip.")
        return self


class ProductionAttempt(BaseModel):
    id: str
    job_id: str
    clip_id: str | None = None
    asset_id: str | None = None
    stage: Stage
    attempt_number: int
    request_id: str | None = None
    external_operation_id: str | None = None
    output_asset_id: str | None = None
    status: ItemStatus
    error: str | None = None
    operation_started_at: str | None = None
    stalled_at: str | None = None
    stall_reason: str | None = None
    canonical_at: str | None = None
    superseded_by_attempt_id: str | None = None
    processing_state: Literal["QUEUED", "PROCESSING", "STALLED", "COMPLETED", "FAILED"] | None = None
    retry_eligible: bool = False
    created_at: str
    updated_at: str


class ProductionClip(BaseModel):
    id: str
    job_id: str
    position: int
    prompt: str
    effective_prompt: str | None = None
    flowkit_scene_id: str | None = None
    current_request_id: str | None = None
    output_asset_id: str | None = None
    status: ItemStatus
    error: str | None = None
    output_video: ProductionAsset | None = None
    created_at: str
    updated_at: str


BatchStatus = Literal["QUEUED", "RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"]
BatchItemStatus = Literal["QUEUED", "RUNNING", "COMPLETED", "FAILED"]


class ProductionBatchCreate(ProductionInput):
    job_ids: list[UUID] = Field(default_factory=list)
    run_all: bool = False
    idempotency_key: NonEmptyText
    target: ExecutionTarget = "FINAL"


class ProductionBatchItem(BaseModel):
    batch_id: str
    job_id: str
    position: int
    status: BatchItemStatus
    dispatch_started_at: str | None = None
    dispatched_at: str | None = None
    last_error: str | None = None
    job: "ProductionJob"


class ProductionBatch(BaseModel):
    id: str
    idempotency_key: str
    source: Literal["SELECTED", "ALL"]
    target: ExecutionTarget
    status: BatchStatus
    total_items: int
    completed_items: int
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    items: list[ProductionBatchItem] = Field(default_factory=list)


CleanupCandidateClass = Literal[
    "OWNER_CONFINED_ORPHAN_REFERENCE", "SUPERSEDED_OWNER_FILE",
    "MATERIALIZED_INPUT_ASSET", "TERMINAL_INPUT_PLAN_METADATA", "REPLACED_PRESET_KOL",
]


class ProductionCleanupPolicyOverrides(ProductionInput):
    enabled_candidate_classes: list[CleanupCandidateClass] = Field(min_length=1)
    minimum_ages: dict[CleanupCandidateClass, Annotated[int, Field(strict=True, ge=0, le=36500)]]

    @model_validator(mode="after")
    def exact_ages(self):
        if len(self.enabled_candidate_classes) != len(set(self.enabled_candidate_classes)):
            raise ValueError("Candidate classes must be unique.")
        if set(self.minimum_ages) != set(self.enabled_candidate_classes):
            raise ValueError("Each enabled candidate class requires exactly one minimum age.")
        return self


class ProductionCleanupScope(ProductionInput):
    job_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=200)
    input_batch_id: UUID | None = None

    @model_validator(mode="after")
    def one_scope(self):
        if (self.job_ids is None) == (self.input_batch_id is None):
            raise ValueError("Choose explicit jobs or one complete Auto Batch.")
        if self.job_ids and len(set(self.job_ids)) != len(self.job_ids):
            raise ValueError("Job IDs must be unique.")
        return self


class ProductionCleanupDryRunCreate(ProductionInput):
    policy_id: NonEmptyText = "production-safe-retention-v1"
    overrides: ProductionCleanupPolicyOverrides | None = None
    scope: ProductionCleanupScope | None = None
    manage_jobs: bool = False
    preview_fingerprint: str | None = Field(default=None, min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def preview_policy(self):
        if (self.preview_fingerprint or self.manage_jobs) and not self.scope:
            raise ValueError("A confirmed scoped preview is required.")
        if self.scope and (self.overrides is not None or self.policy_id != "production-safe-retention-v1"):
            raise ValueError("Scoped previews use the fixed completed-intermediates preview policy.")
        return self


class ProductionCleanupExecute(ProductionInput):
    """Explicit execution/retry confirmation bound to persisted candidates only."""

    candidate_fingerprint: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class ProductionJob(BaseModel):
    flow_target: FlowTarget | None = None
    can_retry_reference: bool = False
    id: str
    name: str
    flowkit_project_id: str
    flowkit_video_id: str | None = None
    orientation: Orientation
    material: str
    image_prompt: str
    image_scene_id: str | None = None
    video_prompt_mode: VideoPromptMode = "COMMON"
    video_prompt_status: Literal["WAITING_JSON", "READY"] = "READY"
    video_model_key: str | None = None
    execution_target: ExecutionTarget
    boundary_state: Literal["IMAGE_READY", "CLIPS_READY"] | None = None
    review_mode: ReviewMode = "AUTO"
    video_engine: VideoEngine = "FLOW"
    approved_image_asset_id: str | None = None
    ingredient_media_id: str | None = None
    status: JobStatus
    current_stage: Stage
    error: str | None = None
    generated_image_asset_id: str | None = None
    final_video_asset_id: str | None = None
    references: list[ProductionAsset] = Field(default_factory=list)
    generated_image: ProductionAsset | None = None
    clips: list[ProductionClip] = Field(default_factory=list)
    final_video: ProductionAsset | None = None
    assets: list[ProductionAsset] = Field(default_factory=list)
    attempts: list[ProductionAttempt] = Field(default_factory=list)
    archived_at: str | None = None
    created_at: str
    updated_at: str


# --- Task 12 Delivery Library (docs/production-task12-spec.md §14) ---

DeliveryStatus = Literal["IN_REVIEW", "APPROVED", "REJECTED", "PUBLISHED", "ARCHIVED"]
DeliveryTag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]


class DeliveryCreate(ProductionInput):
    """Single intake: canonical final identity is derived server-side only."""

    job_id: UUID


class DeliveryBulkCreate(ProductionInput):
    job_ids: list[UUID] = Field(min_length=1, max_length=50)


class DeliveryUpdate(ProductionInput):
    """Optimistically-concurrent metadata update and/or review transition.

    Only Task 12-approved metadata fields are accepted; server-owned identity,
    final evidence, and provenance are structurally forbidden (extra="forbid").
    ``status`` routes through the centralized repository state machine.
    """

    expected_updated_at: NonEmptyText
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    description: Annotated[str, StringConstraints(max_length=5000)] | None = None
    tags: list[DeliveryTag] | None = Field(default=None, max_length=30)
    channel: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    language: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=16)] | None = None
    scheduled_for: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None
    published_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)] | None = None
    notes: Annotated[str, StringConstraints(max_length=2000)] | None = None
    status: DeliveryStatus | None = None
    review_note: Annotated[str, StringConstraints(max_length=2000)] | None = None


class DeliveryPublish(ProductionInput):
    """Mark-published evidence only — no external publishing is performed."""

    expected_updated_at: NonEmptyText
    published_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)] | None = None
    scheduled_for: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None
    channel: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None


class DeliveryArchive(ProductionInput):
    expected_updated_at: NonEmptyText
