"""Unit tests for mask_builder.py, router.py, config templates, and cloud privacy gates."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from mile_cleanup.core.mask_builder import build_protected_zone, evaluate_defects_metrics
from mile_cleanup.core.router import DynamicRouter
from mile_cleanup.plugins.base import (
    BaseDetector,
    CloudFallbackForbiddenError,
    CloudPrivacyLockError,
    PluginRegistry,
    guard_fallback_transition,
)
from mile_cleanup.schemas import (
    BBoxXYXY,
    DefectAction,
    DefectCategory,
    DetectedDefect,
    EnginesConfig,
    ImageState,
    MaskMetrics,
    PluginFailure,
    PrivacyConfig,
    RoutesConfig,
    load_engines_config,
    load_routes_config,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


class _DummyVlmDetector(BaseDetector):
    def _detect_impl(self, rgb: np.ndarray, subject_mask: np.ndarray | None = None) -> list[DetectedDefect]:
        return []


@pytest.fixture(scope="module")
def default_configs() -> tuple[EnginesConfig, RoutesConfig]:
    engines = load_engines_config(CONFIG_DIR / "engines.yaml")
    routes = load_routes_config(CONFIG_DIR / "routes.yaml")
    return engines, routes


def _safe_metrics(**overrides: object) -> MaskMetrics:
    base: dict[str, object] = {
        "dist_to_subject_px": 120.0,
        "dist_to_protected_zone_px": 70.0,
        "intersects_protected_zone": False,
        "edit_mask_touches_protected_zone": False,
        "local_bg_laplacian_var": 8.5,
        "is_isolated": True,
    }
    base.update(overrides)
    return MaskMetrics(**base)  # type: ignore[arg-type]


def test_config_templates_match_redline_defaults(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    engines, routes = default_configs
    assert engines.privacy.allow_cloud_upload is False
    assert engines.privacy.allow_cloud_fallback is False
    assert engines.active_profile == "default_local"
    assert engines.storage.dataset_mount_dir == "/Volumes/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库"

    assert routes.protection.subject_expand_px == 50
    assert routes.auto_repair.whitelist_categories == (DefectCategory.BACKGROUND_SPOT,)
    assert routes.auto_repair.max_bg_laplacian_var == 35.0
    assert routes.auto_repair.small_spot_max_side_px == 20
    assert routes.auto_repair.medium_spot_max_side_px == 150
    assert routes.auto_repair.enable_generative_removal is True
    assert DefectCategory.CLOTHING_STAIN in routes.review_policy.force_review_categories
    assert routes.review_policy.enable_ai_prepaint_layer_on_review is True


def test_storage_config_override_and_unmounted_nas_error(tmp_path: Path) -> None:
    """Verify external engines.local.yaml merges SMB URL and unmounted NAS raises clear mount hint."""
    mounted_dir = tmp_path / "nas_mount" / "局部修复参考库"
    mounted_dir.mkdir(parents=True)

    override_yaml = tmp_path / "engines.local.yaml"
    override_yaml.write_text(
        "storage:\n"
        f'  dataset_smb_url: "smb://nas-host/智能体盘/AGI资料库/05-AGI参考标准库/局部修复参考库"\n'
        f'  dataset_mount_dir: "{mounted_dir.as_posix()}"\n',
        encoding="utf-8",
    )

    merged = load_engines_config(CONFIG_DIR / "engines.yaml", override_yaml)
    assert merged.storage.resolve_dataset_dir() == mounted_dir.resolve()

    missing_dir = tmp_path / "unmounted_volume"
    with pytest.raises(FileNotFoundError, match="smb://nas-host/"):
        merged.storage.resolve_dataset_dir(explicit_dir=missing_dir)


def test_cloud_privacy_lock_and_fallback_block(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Redline #4: cloud plugin blocked when allow_cloud_upload=False; local failure cannot fallback to cloud."""
    engines, _ = default_configs
    bailian_spec = engines.detectors["vlm_bailian_qwen3_plus"]
    local_spec = engines.detectors["vlm_qwen3_local_3090"]

    # Local 3090 detector initializes and runs cleanly under default privacy lock
    local_det = _DummyVlmDetector("vlm_qwen3_local_3090", local_spec, engines.privacy)
    assert local_det.detect(np.zeros((64, 64, 3), dtype=np.uint8)) == []

    # Cloud Bailian detector immediately raises CloudPrivacyLockError under default lock
    with pytest.raises(CloudPrivacyLockError, match="allow_cloud_upload is False"):
        _DummyVlmDetector("vlm_bailian_qwen3_plus", bailian_spec, engines.privacy)

    # Even if cloud upload were enabled alone, local -> cloud fallback is still blocked when allow_cloud_fallback=False
    upload_only_privacy = PrivacyConfig(allow_cloud_upload=True, allow_cloud_fallback=False)
    with pytest.raises(CloudFallbackForbiddenError, match="allow_cloud_fallback is False"):
        guard_fallback_transition(
            local_spec,
            bailian_spec,
            upload_only_privacy,
            primary_id="vlm_qwen3_local_3090",
            fallback_id="vlm_bailian_qwen3_plus",
        )

    # Only when BOTH switches are explicitly unlocked is cloud fallback allowed
    unlocked = PrivacyConfig(allow_cloud_upload=True, allow_cloud_fallback=True)
    guard_fallback_transition(local_spec, bailian_spec, unlocked)
    cloud_det = _DummyVlmDetector("vlm_bailian_qwen3_plus", bailian_spec, unlocked)
    assert cloud_det.detect(np.zeros((64, 64, 3), dtype=np.uint8)) == []


def test_clean_and_verified_false_positive_routing(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    # 0 defects -> CLEAN
    empty_plan = router.evaluate(defects=[], metrics_by_id={})
    assert empty_plan.state == ImageState.CLEAN

    # Only blue-box hard negative (verified as FALSE_POSITIVE) -> IGNORE -> image state CLEAN
    hard_neg = DetectedDefect(
        defect_id="blue_btn_1",
        category=DefectCategory.FALSE_POSITIVE,
        bbox=BBoxXYXY(x0=100, y0=100, x1=114, y1=114),
        source_plugin="vlm_patch_qwen3_local_3090",
    )
    fp_plan = router.evaluate(defects=[hard_neg], metrics_by_id={})
    assert fp_plan.state == ImageState.CLEAN
    assert fp_plan.decisions[0].action == DefectAction.IGNORE


@pytest.mark.parametrize(
    "always_review_cat",
    [
        DefectCategory.CLOTHING_STAIN,
        DefectCategory.PROP_DAMAGE,
        DefectCategory.SHADOW_INTRUSION,
        DefectCategory.UNKNOWN,
    ],
)
def test_non_whitelist_and_hazard_categories_always_route_to_review(
    always_review_cat: DefectCategory,
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Clothes stain, prop damage, shadow intrusion, and unknown ALWAYS route to REVIEW regardless of distance."""
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    defect = DetectedDefect(
        defect_id=f"d_{always_review_cat.value}",
        category=always_review_cat,
        bbox=BBoxXYXY(x0=10, y0=10, x1=22, y1=22),
        source_plugin="vlm_qwen3_local_3090",
    )
    plan = router.evaluate([defect], {defect.defect_id: _safe_metrics()})
    assert plan.state == ImageState.REVIEW
    assert plan.decisions[0].action == DefectAction.REVIEW


@pytest.mark.parametrize(
    "gen_cat",
    [
        DefectCategory.LIGHT_STAND,
        DefectCategory.CLIP,
        DefectCategory.TAPE,
        DefectCategory.ADULT_HAND,
    ],
)
def test_generative_removal_dual_tier_background_vs_contact_subject(
    gen_cat: DefectCategory,
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Non-contact background hazards (outside 50px zone, <=600px) route to REPAIR_GENERATIVE;
    contact hazards (touching subject/shadow or inside 50px zone) or >600px MUST route to REVIEW.
    """
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    # 1. Background non-contact hazard (e.g. stand/clip/edge hand far from baby) -> REPAIR_GENERATIVE
    bg_hazard = DetectedDefect(
        defect_id=f"bg_{gen_cat.value}",
        category=gen_cat,
        bbox=BBoxXYXY(x0=300, y0=40, x1=390, y1=140),  # 90x100 <= 600
        source_plugin="vlm_qwen3_local_3090",
        touches_subject_or_shadow=False,
    )
    bg_plan = router.evaluate([bg_hazard], {bg_hazard.defect_id: _safe_metrics(dist_to_subject_px=120.0)})
    assert bg_plan.state == ImageState.REPAIRED
    assert bg_plan.decisions[0].action == DefectAction.REPAIR_GENERATIVE
    assert bg_plan.decisions[0].resolved_repairer_id == "comfyui_flux_fill_3090"
    assert bg_plan.decisions[0].enable_grain_restore is True

    # 2. Contact hazard (e.g. adult hand holding baby's shoulder) -> STRICTLY REVIEW (for PS prepaint layer)
    contact_hazard = DetectedDefect(
        defect_id=f"contact_{gen_cat.value}",
        category=gen_cat,
        bbox=BBoxXYXY(x0=100, y0=150, x1=180, y1=220),
        source_plugin="vlm_qwen3_local_3090",
        touches_subject_or_shadow=True,
    )
    contact_plan = router.evaluate([contact_hazard], {contact_hazard.defect_id: _safe_metrics()})
    assert contact_plan.state == ImageState.REVIEW
    assert contact_plan.decisions[0].action == DefectAction.REVIEW
    assert "generative_blocked_near_subject" in contact_plan.decisions[0].reason_code

    # 3. Inside 50px protected zone even if touches_subject_or_shadow=False -> STRICTLY REVIEW
    near_plan = router.evaluate(
        [bg_hazard],
        {bg_hazard.defect_id: _safe_metrics(dist_to_subject_px=35.0, intersects_protected_zone=True)},
    )
    assert near_plan.state == ImageState.REVIEW

    # 4. Oversized (> generative_max_side_px) -> STRICTLY REVIEW
    huge = DetectedDefect(
        defect_id=f"huge_{gen_cat.value}",
        category=gen_cat,
        bbox=BBoxXYXY(x0=10, y0=10, x1=routes.auto_repair.generative_max_side_px + 50, y1=120),
        source_plugin="vlm_qwen3_local_3090",
    )
    assert router.evaluate([huge], {huge.defect_id: _safe_metrics()}).state == ImageState.REVIEW


def test_size_tiers_20_150_and_laplacian_35_exact_boundaries(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Verify exact boundary cutoffs: <=20 small, 21..150 medium+grain, >150 review, Laplacian <=35.0 vs >35.0."""
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    # 1. Exact 20px side + exact Laplacian 35.0 -> REPAIR_SMALL (opencv_local, grain=False)
    d20 = DetectedDefect(
        defect_id="s20",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=100, y0=100, x1=120, y1=115),  # max_side = 20
        source_plugin="cv_spot_screener",
    )
    plan_20 = router.evaluate([d20], {"s20": _safe_metrics(local_bg_laplacian_var=35.0)})
    assert plan_20.state == ImageState.REPAIRED
    dec_20 = plan_20.decisions[0]
    assert dec_20.action == DefectAction.REPAIR_SMALL
    assert dec_20.resolved_repairer_id == "opencv_local"
    assert dec_20.enable_grain_restore is False

    # 2. 21px side -> REPAIR_MEDIUM (lama_3090, grain=True)
    d21 = DetectedDefect(
        defect_id="m21",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=100, y0=100, x1=121, y1=121),  # max_side = 21
        source_plugin="cv_spot_screener",
    )
    plan_21 = router.evaluate([d21], {"m21": _safe_metrics()})
    assert plan_21.state == ImageState.REPAIRED
    dec_21 = plan_21.decisions[0]
    assert dec_21.action == DefectAction.REPAIR_MEDIUM
    assert dec_21.resolved_repairer_id == "lama_3090"
    assert dec_21.enable_grain_restore is True

    # 3. Exact 150px side -> REPAIR_MEDIUM
    d150 = DetectedDefect(
        defect_id="m150",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=100, y0=100, x1=250, y1=180),  # max_side = 150
        source_plugin="cv_spot_screener",
    )
    plan_150 = router.evaluate([d150], {"m150": _safe_metrics()})
    assert plan_150.state == ImageState.REPAIRED
    assert plan_150.decisions[0].action == DefectAction.REPAIR_MEDIUM

    # 4. 151px side -> REVIEW (oversized)
    d151 = DetectedDefect(
        defect_id="over151",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=100, y0=100, x1=251, y1=180),  # max_side = 151
        source_plugin="cv_spot_screener",
    )
    plan_151 = router.evaluate([d151], {"over151": _safe_metrics()})
    assert plan_151.state == ImageState.REVIEW
    assert plan_151.decisions[0].action == DefectAction.REVIEW
    assert "oversized_spot" in plan_151.decisions[0].reason_code

    # 5. Laplacian variance 35.01 -> REVIEW (high texture)
    plan_tex = router.evaluate([d20], {"s20": _safe_metrics(local_bg_laplacian_var=35.01)})
    assert plan_tex.state == ImageState.REVIEW
    assert "high_bg_texture" in plan_tex.decisions[0].reason_code

    # 6. Non-isolated spot or touches_subject_or_shadow -> REVIEW
    plan_cluster = router.evaluate([d20], {"s20": _safe_metrics(is_isolated=False)})
    assert plan_cluster.state == ImageState.REVIEW

    d_shadow = DetectedDefect(
        defect_id="shadow_spot",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=100, y0=100, x1=112, y1=112),
        source_plugin="vlm_qwen3_local_3090",
        touches_subject_or_shadow=True,
    )
    assert router.evaluate([d_shadow], {"shadow_spot": _safe_metrics()}).state == ImageState.REVIEW


def test_50px_subject_protected_zone_and_real_mask_builder_integration(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Test real Euclidean 50px subject expansion, textured vs smooth background, and router integration."""
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    h, w = 500, 600
    # Smooth backdrop (gray=200) on left half, high-frequency checkerboard texture on right half (x >= 420)
    rgb = np.full((h, w, 3), 200, dtype=np.uint8)
    yy, xx = np.indices((h, 180))
    checker = ((yy // 2 + xx // 2) % 2) * 80 + 150
    rgb[:, 420:, :] = checker[..., np.newaxis].astype(np.uint8)

    # Person mask at [150:350, 100:200]
    person_mask = np.zeros((h, w), dtype=bool)
    person_mask[150:350, 100:200] = True

    pz = build_protected_zone((h, w), [person_mask], expand_px=routes.protection.subject_expand_px)
    # Pixel at x=250 (exact 50px right of x=199 -> dx=51? Wait: person ends at x=199 inclusive)
    assert pz.protected_zone_mask[250, 249] is np.True_  # distance 50px -> inside protected zone
    assert pz.protected_zone_mask[250, 250] is np.False_  # distance 51px -> outside protected zone

    # Defect A: inside 50px zone (at x=230..240, only 31px from subject) -> REVIEW
    d_near = DetectedDefect(
        defect_id="near_spot",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=230, y0=240, x1=240, y1=250),
        source_plugin="cv_spot_screener",
    )
    # Defect B: safely outside 50px zone on smooth backdrop (x=300..312, dist > 100px) -> REPAIR_SMALL
    rgb[240:252, 300:312] = 40
    d_safe = DetectedDefect(
        defect_id="safe_spot",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=300, y0=240, x1=312, y1=252),
        source_plugin="cv_spot_screener",
    )
    # Defect C: far from subject but on checkerboard high-texture wall (x=480..495) -> REVIEW
    d_textured = DetectedDefect(
        defect_id="tex_spot",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=480, y0=240, x1=495, y1=255),
        source_plugin="cv_spot_screener",
    )

    metrics = evaluate_defects_metrics(rgb, [d_near, d_safe, d_textured], pz, routes.protection)
    assert metrics["near_spot"].intersects_protected_zone is True
    assert metrics["safe_spot"].intersects_protected_zone is False
    assert metrics["safe_spot"].local_bg_laplacian_var <= 35.0
    assert metrics["tex_spot"].local_bg_laplacian_var > 35.0

    # Safe spot alone -> REPAIRED
    safe_only_plan = router.evaluate([d_safe], {"safe_spot": metrics["safe_spot"]})
    assert safe_only_plan.state == ImageState.REPAIRED

    # Mixed safe + near + textured -> image state REVIEW, with per-defect decisions preserved
    mixed_plan = router.evaluate([d_near, d_safe, d_textured], metrics)
    assert mixed_plan.state == ImageState.REVIEW
    assert mixed_plan.preclean_allowed is False
    by_id = {d.defect.defect_id: d.action for d in mixed_plan.decisions}
    assert by_id == {
        "near_spot": DefectAction.REVIEW,
        "safe_spot": DefectAction.REPAIR_SMALL,
        "tex_spot": DefectAction.REVIEW,
    }


def test_profile_hot_swap_switches_repairer_without_code_changes(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Redline #5: switching profile from default_local to comfyui_local swaps medium repairer dynamically."""
    engines, routes = default_configs
    comfy_router = DynamicRouter(routes, engines, profile_name="comfyui_local")

    d_med = DetectedDefect(
        defect_id="m50",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=50, y0=50, x1=100, y1=100),
        source_plugin="cv_spot_screener",
    )
    plan = comfy_router.evaluate([d_med], {"m50": _safe_metrics()})
    assert plan.state == ImageState.REPAIRED
    assert plan.decisions[0].resolved_repairer_id == "comfyui_lama_3090"


@pytest.mark.parametrize(
    ("stage", "err_type", "err_msg"),
    [
        ("detect", "TimeoutException", "3090 Qwen3-VL request timed out after 30.0s"),
        ("segment", "HTTPStatusError", "BiRefNet returned HTTP 503 Service Unavailable"),
        ("detect", "JSONDecodeError", "Malformed VLM JSON output: Unterminated string"),
    ],
)
def test_upstream_failures_strictly_force_error_never_clean(
    stage: str,
    err_type: str,
    err_msg: str,
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Redline #3: timeout, model HTTP failure, or JSON parse error MUST route to ERROR, never CLEAN."""
    engines, routes = default_configs
    router = DynamicRouter(routes, engines)

    failure = PluginFailure(stage=stage, plugin_id="test_plugin", error_type=err_type, message=err_msg)
    plan = router.evaluate(defects=[], metrics_by_id={}, failures=[failure])
    assert plan.state == ImageState.ERROR
    assert plan.state != ImageState.CLEAN
    assert len(plan.failures) == 1

    # Missing metrics for an actionable defect must also route to ERROR
    d_orphan = DetectedDefect(
        defect_id="orphan_spot",
        category=DefectCategory.BACKGROUND_SPOT,
        bbox=BBoxXYXY(x0=10, y0=10, x1=20, y1=20),
        source_plugin="cv_spot_screener",
    )
    orphan_plan = router.evaluate(defects=[d_orphan], metrics_by_id={})
    assert orphan_plan.state == ImageState.ERROR


def test_plugin_registry_dynamic_instantiation_and_duplicate_guard(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Verify PluginRegistry instantiates plugins by kind without hardcoded class imports."""
    engines, _ = default_configs
    reg = PluginRegistry()
    reg.register("detector", "openai_compat_vlm")(_DummyVlmDetector)

    with pytest.raises(ValueError, match="Duplicate plugin registration"):
        reg.register("detector", "openai_compat_vlm")(
            type("AnotherDet", (_DummyVlmDetector,), {})
        )

    inst = reg.create(
        category="detector",
        plugin_id="vlm_qwen3_local_3090",
        spec=engines.detectors["vlm_qwen3_local_3090"],
        privacy=engines.privacy,
    )
    assert isinstance(inst, _DummyVlmDetector)
    assert inst.plugin_id == "vlm_qwen3_local_3090"

    # Instantiating cloud plugin via registry under default privacy lock must still fail fast
    with pytest.raises(CloudPrivacyLockError):
        reg.create(
            category="detector",
            plugin_id="vlm_bailian_qwen3_plus",
            spec=engines.detectors["vlm_bailian_qwen3_plus"],
            privacy=engines.privacy,
        )


def test_outdoor_passerby_and_vehicle_generative_routing(
    default_configs: tuple[EnginesConfig, RoutesConfig],
) -> None:
    """Outdoor passerby/vehicle far from subject routes to FLUX-Fill; touching subject routes to REVIEW."""
    engines, routes = default_configs
    router = DynamicRouter(routes, engines, profile_name="default_local")

    d_vehicle_far = DetectedDefect(
        defect_id="veh_far",
        category=DefectCategory.VEHICLE,
        bbox=BBoxXYXY(x0=20, y0=20, x1=420, y1=320),
        source_plugin="vlm_deepseek_flash",
        touches_subject_or_shadow=False,
    )
    m_far = MaskMetrics(
        dist_to_subject_px=180.0,
        dist_to_protected_zone_px=130.0,
        intersects_protected_zone=False,
        edit_mask_touches_protected_zone=False,
        local_bg_laplacian_var=120.0,  # Complex outdoor background is allowed for FLUX-Fill
        is_isolated=True,
    )
    plan_far = router.evaluate([d_vehicle_far], {"veh_far": m_far})
    assert plan_far.state == ImageState.REPAIRED
    assert plan_far.decisions[0].action == DefectAction.REPAIR_GENERATIVE
    assert plan_far.decisions[0].resolved_repairer_id == "comfyui_flux_fill_3090"

    d_passerby_near = DetectedDefect(
        defect_id="passerby_near",
        category=DefectCategory.PASSERBY,
        bbox=BBoxXYXY(x0=300, y0=100, x1=460, y1=420),
        source_plugin="vlm_deepseek_flash",
        touches_subject_or_shadow=False,
    )
    m_near = MaskMetrics(
        dist_to_subject_px=35.0,
        dist_to_protected_zone_px=0.0,
        intersects_protected_zone=True,
        edit_mask_touches_protected_zone=True,
        local_bg_laplacian_var=95.0,
        is_isolated=True,
    )
    plan_near = router.evaluate([d_passerby_near], {"passerby_near": m_near})
    assert plan_near.state == ImageState.REVIEW
    assert plan_near.decisions[0].action == DefectAction.REVIEW
    assert "generative_blocked_near_subject:passerby" in plan_near.decisions[0].reason_code
