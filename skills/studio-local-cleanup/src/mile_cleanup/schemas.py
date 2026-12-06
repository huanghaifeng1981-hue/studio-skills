"""Pydantic V2 data contracts and configuration schemas for mile-local-cleanup V0.2."""

from __future__ import annotations

from copy import deepcopy
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ImageState(StrEnum):
    """Strict 4-state terminal state machine (Redline #3)."""

    CLEAN = "clean"
    REPAIRED = "repaired"
    REVIEW = "review"
    ERROR = "error"


class DefectCategory(StrEnum):
    """Canonical defect and hard-negative categories (studio + outdoor full-scene)."""

    BACKGROUND_SPOT = "background_spot"
    ADULT_HAND = "adult_hand"
    LIGHT_STAND = "light_stand"
    CLIP = "clip"
    TAPE = "tape"
    PASSERBY = "passerby"
    VEHICLE = "vehicle"
    OUTDOOR_CLUTTER = "outdoor_clutter"
    CLOTHING_STAIN = "clothing_stain"
    PROP_DAMAGE = "prop_damage"
    SHADOW_INTRUSION = "shadow_intrusion"
    FALSE_POSITIVE = "false_positive"
    UNKNOWN = "unknown"


class DefectAction(StrEnum):
    """Per-defect routing action."""

    REPAIR_SMALL = "repair_small"
    REPAIR_MEDIUM = "repair_medium"
    REPAIR_GENERATIVE = "repair_generative"
    REVIEW = "review"
    IGNORE = "ignore"


class BBoxXYXY(BaseModel):
    """Half-open pixel bounding box [x0, y0, x1, y1) in upright full-res image coordinates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    x0: int = Field(ge=0)
    y0: int = Field(ge=0)
    x1: int = Field(gt=0)
    y1: int = Field(gt=0)

    @model_validator(mode="after")
    def _validate_positive_extent(self) -> BBoxXYXY:
        if self.x1 <= self.x0:
            raise ValueError(f"Invalid bbox x-range: x1 ({self.x1}) must be > x0 ({self.x0})")
        if self.y1 <= self.y0:
            raise ValueError(f"Invalid bbox y-range: y1 ({self.y1}) must be > y0 ({self.y0})")
        return self

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    @property
    def max_side(self) -> int:
        return max(self.width, self.height)

    @property
    def min_side(self) -> int:
        return min(self.width, self.height)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2.0, (self.y0 + self.y1) / 2.0)

    def expand_clipped(self, pad_px: int, img_w: int, img_h: int) -> BBoxXYXY:
        """Expand bbox by pad_px and clip safely to [0, img_w) x [0, img_h)."""
        if pad_px < 0:
            raise ValueError(f"pad_px must be >= 0, got {pad_px}")
        if img_w <= 0 or img_h <= 0:
            raise ValueError(f"Invalid image dimensions: ({img_w}, {img_h})")
        nx0 = max(0, min(self.x0 - pad_px, img_w - 1))
        ny0 = max(0, min(self.y0 - pad_px, img_h - 1))
        nx1 = max(nx0 + 1, min(self.x1 + pad_px, img_w))
        ny1 = max(ny0 + 1, min(self.y1 + pad_px, img_h))
        return BBoxXYXY(x0=nx0, y0=ny0, x1=nx1, y1=ny1)


class DetectedDefect(BaseModel):
    """Normalized defect candidate produced by global VLM or local screener + verifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    defect_id: str = Field(min_length=1)
    category: DefectCategory
    bbox: BBoxXYXY
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source_plugin: str = Field(min_length=1)
    touches_subject_or_shadow: bool = False
    notes: str = ""


class MaskMetrics(BaseModel):
    """Deterministic geometric and background texture measurements around a defect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dist_to_subject_px: float = Field(ge=0.0)
    dist_to_protected_zone_px: float = Field(ge=0.0)
    intersects_protected_zone: bool
    edit_mask_touches_protected_zone: bool
    local_bg_laplacian_var: float = Field(ge=0.0)
    is_isolated: bool = True


class DefectRouteDecision(BaseModel):
    """Routing verdict for a single defect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    defect: DetectedDefect
    metrics: MaskMetrics | None = None
    action: DefectAction
    repairer_slot: str | None = None
    resolved_repairer_id: str | None = None
    enable_grain_restore: bool = False
    reason_code: str = Field(min_length=1)


class PluginFailure(BaseModel):
    """Structured error record; any failure forces terminal state = ERROR (Redline #3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    error_type: str = Field(min_length=1)
    message: str = Field(min_length=1)
    cloud_fallback_blocked: bool = False


class ImageRoutePlan(BaseModel):
    """Image-level terminal state and per-defect dispatch plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: ImageState
    decisions: list[DefectRouteDecision] = Field(default_factory=list)
    failures: list[PluginFailure] = Field(default_factory=list)
    active_profile: str | None = None
    preclean_allowed: bool = False
    summary_reason: str = ""


# ---------------------------------------------------------------------------
# Dataset Ground-Truth & Batch Production Contracts (Milestone 2)
# ---------------------------------------------------------------------------


class AnnotationColorLabel(StrEnum):
    """Three-color Photoshop annotation semantic classes."""

    GREEN_SPOT = "green_spot"  # #00FF00 -> auto-repairable background spot
    RED_HAZARD = "red_hazard"  # #FF0000 -> high-risk manual review hazard
    BLUE_HARD_NEG = "blue_hard_neg"  # #0000FF -> do-not-touch hard negative


class GroundTruthBox(BaseModel):
    """Single extracted connected-component label box in upright full-res coordinates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    box_id: str = Field(min_length=1)
    color_label: AnnotationColorLabel
    expected_category: DefectCategory
    expected_action: str = Field(min_length=1)  # "auto_repair" | "review" | "ignore"
    bbox: BBoxXYXY
    pixel_count: int = Field(ge=1)
    crop_rel_path: str = Field(min_length=1)


class GroundTruthRecord(BaseModel):
    """Per-image ground-truth entry stored in dataset/ground_truth.jsonl."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    photo_id: str = Field(min_length=1)
    raw_filename: str = Field(min_length=1)
    annotated_filename: str = Field(min_length=1)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    original_orientation: int = Field(default=1, ge=1, le=8)
    boxes: list[GroundTruthBox] = Field(default_factory=list)


class ImageExecutionRecord(BaseModel):
    """Per-image production ledger entry persisted in manifest.jsonl."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    photo_id: str = Field(min_length=1)
    source_filename: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    source_sha256: str = Field(min_length=1)
    state: ImageState
    profile: str = Field(min_length=1)
    version_seq: int = Field(default=1, ge=1)
    output_path: str | None = None
    review_pack_dir: str | None = None
    elapsed_ms: float = Field(ge=0.0)
    repaired_count: int = Field(default=0, ge=0)
    review_count: int = Field(default=0, ge=0)
    ignored_count: int = Field(default=0, ge=0)
    stage_timings: StageTimingBreakdown = Field(default_factory=lambda: StageTimingBreakdown())
    cloud_vlm_calls: int = Field(default=0, ge=0)
    zero_outside_verified: bool = True
    plan: ImageRoutePlan
    archived_versions: list[str] = Field(default_factory=list)


class BatchSummary(BaseModel):
    """Batch-level execution summary written to batch_summary.json."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_dir: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    total_images: int = Field(ge=0)
    counts: dict[ImageState, int]
    photo_ids_by_state: dict[ImageState, list[str]]
    total_elapsed_ms: float = Field(ge=0.0)
    rerun_history_count: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# Benchmark Arena Contracts (Milestone 3: config/benchmark_profiles.yaml)
# ---------------------------------------------------------------------------


class BenchmarkGatesConfig(BaseModel):
    """Acceptance thresholds and redline gates for engine horse-race benchmarking."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    red_box_iou_threshold: float = Field(default=0.4, gt=0.0, le=1.0)
    green_center_hit_radius_px: float = Field(default=10.0, ge=0.0)
    max_blue_false_kill_rate: float = Field(default=0.01, gt=0.0, lt=1.0)
    min_zero_outside_mask_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    min_icc_preserved_rate: float = Field(default=1.0, ge=0.0, le=1.0)


class BenchmarkCostModelConfig(BaseModel):
    """Unit cost assumptions for per-image / per-100-image CNY estimation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    local_gpu_3090_cny_per_hour: float = Field(default=2.40, ge=0.0)
    cloud_vlm_cny_per_call: float = Field(default=0.015, ge=0.0)


class BenchmarkVisualReportConfig(BaseModel):
    """HTML dashboard rendering parameters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    crop_loupe_size_px: int = Field(default=160, ge=64, le=512)
    diff_heatmap_gain: float = Field(default=8.0, gt=0.0)
    max_visual_samples: int = Field(default=24, ge=1)


class BenchmarkCandidateSpec(BaseModel):
    """One engine + route candidate participating in a benchmark run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    routes_override: dict[str, Any] = Field(default_factory=dict)
    engines_override: dict[str, Any] = Field(default_factory=dict)


class BenchmarkSuiteConfig(BaseModel):
    """Full schema for config/benchmark_profiles.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = "0.2"
    gates: BenchmarkGatesConfig = Field(default_factory=BenchmarkGatesConfig)
    cost_model: BenchmarkCostModelConfig = Field(default_factory=BenchmarkCostModelConfig)
    visual_report: BenchmarkVisualReportConfig = Field(default_factory=BenchmarkVisualReportConfig)
    candidates: list[BenchmarkCandidateSpec] = Field(min_length=1)


class StageTimingBreakdown(BaseModel):
    """Mean per-image latency breakdown in milliseconds across pipeline stages."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    io_load_ms: float = 0.0
    segment_ms: float = 0.0
    vlm_global_ms: float = 0.0
    cv_screen_verify_ms: float = 0.0
    repair_and_save_ms: float = 0.0
    total_ms: float = 0.0


class CandidateBenchmarkMetrics(BaseModel):
    """Aggregated accuracy, safety redline, latency, and cost metrics for one candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    title: str
    profile: str
    total_images: int
    state_counts: dict[ImageState, int]

    # Red hazard metrics (IoU >= 0.4)
    red_gt_total: int
    red_tp: int
    red_fp: int
    red_fn: int
    red_precision: float
    red_recall: float
    red_f1: float

    # Green spot metrics (center +/- 10px neighborhood hit rate)
    green_gt_total: int
    green_hits: int
    green_hit_rate: float

    # Blue hard-negative false-kill rate (< 1% redline!)
    blue_gt_total: int
    blue_false_kills: int
    blue_false_kill_rate: float
    blue_redline_passed: bool

    # Engineering safety invariants (100% required)
    zero_outside_mask_rate: float
    icc_preserved_rate: float
    safety_gates_passed: bool
    overall_passed: bool

    # Timing & Cost
    timing_mean_ms: StageTimingBreakdown
    estimated_cost_per_100_images_cny: float


class BenchmarkSuiteReport(BaseModel):
    """Complete benchmark run summary persisted alongside benchmark_report.html."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_dir: str
    output_dir: str
    html_report_path: str
    total_gt_images: int
    gates: BenchmarkGatesConfig
    results: list[CandidateBenchmarkMetrics]


# ---------------------------------------------------------------------------
# Configuration Contracts (config/engines.yaml & config/routes.yaml)
# ---------------------------------------------------------------------------


class PrivacyConfig(BaseModel):
    """Cloud upload and fallback safety switches (Redline #4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allow_cloud_upload: bool = False
    allow_cloud_fallback: bool = False


class StorageConfig(BaseModel):
    """External NAS reference dataset and local StudioData output locations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_smb_url: str = "smb://nas-host/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库"
    dataset_mount_dir: str = "/Volumes/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库"
    outputs_dir: str = "~/Documents/ChatGPT/StudioData/outputs/studio-local-cleanup"

    def resolve_dataset_dir(self, explicit_dir: Path | None = None) -> Path:
        """Return verified mounted dataset directory, or raise FileNotFoundError with SMB mount hint."""
        target = (explicit_dir or Path(self.dataset_mount_dir).expanduser()).resolve()
        if not target.is_dir():
            raise FileNotFoundError(
                f"Reference dataset directory is not mounted or inaccessible: {target}. "
                f"Please mount NAS share first: {self.dataset_smb_url}"
            )
        return target

    def resolve_outputs_dir(self) -> Path:
        return Path(self.outputs_dir).expanduser().resolve()


class PluginSpecConfig(BaseModel):
    """Generic validated plugin endpoint/parameter configuration."""

    model_config = ConfigDict(extra="allow", frozen=True)

    kind: str = Field(min_length=1)
    is_cloud: bool = False
    base_url: str | None = None
    api_key_env: str | None = None
    timeout_sec: float = Field(default=30.0, gt=0.0)


class EngineProfileBinding(BaseModel):
    """Logical slot-to-plugin ID binding for hot-swappable engine combinations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = ""
    segmenter: str = Field(min_length=1)
    global_detector: str = Field(min_length=1)
    spot_screener: str = Field(min_length=1)
    patch_verifier: str = Field(min_length=1)
    small_repairer: str = Field(min_length=1)
    medium_repairer: str = Field(min_length=1)
    generative_repairer: str | None = None
    handoff_exporter: str = Field(min_length=1)

    @property
    def effective_generative_repairer(self) -> str:
        return self.generative_repairer or self.medium_repairer

    def resolve_slot(self, slot_name: str) -> str:
        """Resolve a logical slot name (from routes.yaml) to a registered plugin ID."""
        mapping = {
            "segmenter": self.segmenter,
            "global_detector": self.global_detector,
            "spot_screener": self.spot_screener,
            "patch_verifier": self.patch_verifier,
            "small_repairer": self.small_repairer,
            "medium_repairer": self.medium_repairer,
            "generative_repairer": self.effective_generative_repairer,
            "handoff_exporter": self.handoff_exporter,
        }
        if slot_name not in mapping:
            raise KeyError(f"Unknown engine profile slot '{slot_name}'. Valid slots: {sorted(mapping)}")
        return mapping[slot_name]


class EnginesConfig(BaseModel):
    """Full schema for config/engines.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = "0.2"
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    segmenters: dict[str, PluginSpecConfig]
    detectors: dict[str, PluginSpecConfig]
    verifiers: dict[str, PluginSpecConfig]
    repairers: dict[str, PluginSpecConfig]
    handoff: dict[str, PluginSpecConfig]
    active_profile: str = Field(min_length=1)
    profiles: dict[str, EngineProfileBinding]

    @model_validator(mode="after")
    def _validate_profile_references(self) -> EnginesConfig:
        if self.active_profile not in self.profiles:
            raise ValueError(
                f"active_profile '{self.active_profile}' not found in profiles {sorted(self.profiles)}"
            )
        for pname, prof in self.profiles.items():
            if prof.segmenter not in self.segmenters:
                raise ValueError(f"Profile '{pname}' references unknown segmenter '{prof.segmenter}'")
            if prof.global_detector not in self.detectors:
                raise ValueError(f"Profile '{pname}' references unknown global_detector '{prof.global_detector}'")
            if prof.spot_screener not in self.detectors:
                raise ValueError(f"Profile '{pname}' references unknown spot_screener '{prof.spot_screener}'")
            if prof.patch_verifier not in self.verifiers:
                raise ValueError(f"Profile '{pname}' references unknown patch_verifier '{prof.patch_verifier}'")
            if prof.small_repairer not in self.repairers:
                raise ValueError(f"Profile '{pname}' references unknown small_repairer '{prof.small_repairer}'")
            if prof.medium_repairer not in self.repairers:
                raise ValueError(f"Profile '{pname}' references unknown medium_repairer '{prof.medium_repairer}'")
            if prof.effective_generative_repairer not in self.repairers:
                raise ValueError(
                    f"Profile '{pname}' references unknown generative_repairer '{prof.effective_generative_repairer}'"
                )
            if prof.handoff_exporter not in self.handoff:
                raise ValueError(f"Profile '{pname}' references unknown handoff_exporter '{prof.handoff_exporter}'")
        return self

    def get_profile(self, profile_name: str | None = None) -> EngineProfileBinding:
        target = profile_name or self.active_profile
        if target not in self.profiles:
            raise KeyError(f"Engine profile '{target}' not found in {sorted(self.profiles)}")
        return self.profiles[target]


class ProtectionRouteConfig(BaseModel):
    """Subject hard protection zone and ROI padding geometry settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_expand_px: int = Field(default=50, ge=0)
    min_margin_outside_protected_zone_px: float = Field(default=0.0, ge=0.0)
    edit_dilate_px: int = Field(default=3, ge=0)
    edit_feather_px: int = Field(default=3, ge=0)
    roi_context_pad_px: int = Field(default=48, ge=8)
    bg_ring_inner_gap_px: int = Field(default=4, ge=1)
    bg_ring_outer_width_px: int = Field(default=28, ge=4)
    min_valid_bg_ring_pixels: int = Field(default=64, ge=8)


class AutoRepairRouteConfig(BaseModel):
    """Whitelist, texture threshold, and size-tier dispatch rules."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    whitelist_categories: tuple[DefectCategory, ...] = (DefectCategory.BACKGROUND_SPOT,)
    max_bg_laplacian_var: float = Field(default=35.0, ge=0.0)
    require_isolated: bool = True
    isolation_min_gap_px: float = Field(default=12.0, ge=0.0)
    small_spot_max_side_px: int = Field(default=20, ge=1)
    medium_spot_max_side_px: int = Field(default=150, ge=1)
    small_repairer_slot: str = "small_repairer"
    medium_repairer_slot: str = "medium_repairer"
    enable_medium_grain_restore: bool = True
    grain_gaussian_sigma: float = Field(default=1.2, gt=0.0)
    grain_strength: float = Field(default=1.0, ge=0.0, le=3.0)
    # Controlled ROI-isolated generative removal for non-contact background hazards
    enable_generative_removal: bool = True
    generative_categories: tuple[DefectCategory, ...] = (
        DefectCategory.LIGHT_STAND,
        DefectCategory.CLIP,
        DefectCategory.TAPE,
        DefectCategory.ADULT_HAND,
    )
    generative_max_side_px: int = Field(default=600, ge=64)
    generative_repairer_slot: str = "generative_repairer"

    @model_validator(mode="after")
    def _validate_size_tiers(self) -> AutoRepairRouteConfig:
        if self.medium_spot_max_side_px < self.small_spot_max_side_px:
            raise ValueError(
                f"medium_spot_max_side_px ({self.medium_spot_max_side_px}) must be >= "
                f"small_spot_max_side_px ({self.small_spot_max_side_px})"
            )
        return self


class ReviewPolicyConfig(BaseModel):
    """Mandatory Photoshop review handoff policy and AI prepaint candidate layer switches."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    force_review_categories: tuple[DefectCategory, ...] = (
        DefectCategory.CLOTHING_STAIN,
        DefectCategory.PROP_DAMAGE,
        DefectCategory.SHADOW_INTRUSION,
    )
    handoff_exporter_slot: str = "handoff_exporter"
    preclean_spots_before_review: bool = False
    enable_ai_prepaint_layer_on_review: bool = True
    ai_prepaint_categories: tuple[DefectCategory, ...] = (
        DefectCategory.ADULT_HAND,
        DefectCategory.LIGHT_STAND,
        DefectCategory.CLIP,
        DefectCategory.TAPE,
    )


class RoutesConfig(BaseModel):
    """Full schema for config/routes.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = "0.2"
    protection: ProtectionRouteConfig = Field(default_factory=ProtectionRouteConfig)
    auto_repair: AutoRepairRouteConfig = Field(default_factory=AutoRepairRouteConfig)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)


# ---------------------------------------------------------------------------
# YAML Config Loader with Optional External StudioData Override Merge
# ---------------------------------------------------------------------------


def _deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge_dict(merged[key], val)
        else:
            merged[key] = deepcopy(val)
    return merged


def _read_yaml_dict(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping at {path}, got {type(raw).__name__}")
    return raw


def load_engines_config(base_path: Path, override_path: Path | None = None) -> EnginesConfig:
    """Load and validate engines.yaml, optionally merging an external local override YAML."""
    data = _read_yaml_dict(base_path)
    if override_path is not None and override_path.is_file():
        data = _deep_merge_dict(data, _read_yaml_dict(override_path))
    return EnginesConfig.model_validate(data)


def load_routes_config(base_path: Path, override_path: Path | None = None) -> RoutesConfig:
    """Load and validate routes.yaml, optionally merging an external local override YAML."""
    data = _read_yaml_dict(base_path)
    if override_path is not None and override_path.is_file():
        data = _deep_merge_dict(data, _read_yaml_dict(override_path))
    return RoutesConfig.model_validate(data)


def load_benchmark_suite_config(base_path: Path, override_path: Path | None = None) -> BenchmarkSuiteConfig:
    """Load and validate benchmark_profiles.yaml with optional override YAML."""
    data = _read_yaml_dict(base_path)
    if override_path is not None and override_path.is_file():
        data = _deep_merge_dict(data, _read_yaml_dict(override_path))
    return BenchmarkSuiteConfig.model_validate(data)
