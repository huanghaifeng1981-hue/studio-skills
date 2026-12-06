"""Configuration-driven 4-state state machine and tiered dynamic defect router.

Engineering Redlines Enforced:
- Redline #3: Strictly separate clean / repaired / review / error. Any timeout, HTTP error,
  model failure, JSON parse failure, or missing metrics MUST route to ImageState.ERROR
  (NEVER silently downgrade to clean).
- Redline #5: Zero hardcoded tool/plugin class names; repairer slots are resolved purely
  through RoutesConfig + EnginesConfig profile bindings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from mile_cleanup.schemas import (
    DefectAction,
    DefectCategory,
    DefectRouteDecision,
    DetectedDefect,
    EngineProfileBinding,
    EnginesConfig,
    ImageRoutePlan,
    ImageState,
    MaskMetrics,
    PluginFailure,
    RoutesConfig,
)


class DynamicRouter:
    """Pure, deterministic defect-to-tool router driven by routes.yaml and engines.yaml."""

    def __init__(
        self,
        routes_cfg: RoutesConfig,
        engines_cfg: EnginesConfig,
        profile_name: str | None = None,
    ) -> None:
        self.routes_cfg = routes_cfg
        self.engines_cfg = engines_cfg
        self.profile_name = profile_name or engines_cfg.active_profile
        self.profile: EngineProfileBinding = engines_cfg.get_profile(self.profile_name)

        # Validate upfront that configured logical repairer/handoff slots exist in the active profile.
        self._small_repairer_id = self.profile.resolve_slot(routes_cfg.auto_repair.small_repairer_slot)
        self._medium_repairer_id = self.profile.resolve_slot(routes_cfg.auto_repair.medium_repairer_slot)
        self._generative_repairer_id = self.profile.resolve_slot(routes_cfg.auto_repair.generative_repairer_slot)
        self._handoff_id = self.profile.resolve_slot(routes_cfg.review_policy.handoff_exporter_slot)

    def _route_single_defect(
        self,
        defect: DetectedDefect,
        metrics: MaskMetrics,
    ) -> DefectRouteDecision:
        prot = self.routes_cfg.protection
        auto = self.routes_cfg.auto_repair
        rev = self.routes_cfg.review_policy

        # 0. Verified hard negatives (e.g. blue-box buttons / props) are safely ignored.
        if defect.category == DefectCategory.FALSE_POSITIVE:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.IGNORE,
                reason_code="verified_false_positive",
            )

        # 1. Explicit never-auto force-review categories (clothing stain, prop damage, shadow intrusion).
        if defect.category in rev.force_review_categories:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code=f"force_review_category:{defect.category.value}",
            )

        min_subject_clearance = float(prot.subject_expand_px) + float(prot.min_margin_outside_protected_zone_px)
        violates_subject_safety = (
            defect.touches_subject_or_shadow
            or metrics.intersects_protected_zone
            or metrics.edit_mask_touches_protected_zone
            or metrics.dist_to_subject_px <= min_subject_clearance
            or (
                prot.min_margin_outside_protected_zone_px > 0.0
                and metrics.dist_to_protected_zone_px <= prot.min_margin_outside_protected_zone_px
            )
        )

        # 2. Controlled ROI-isolated generative object removal for non-contact background hazards
        # (light_stand, clip, tape, edge adult_hand completely outside 50px subject protected zone).
        if auto.enable_generative_removal and defect.category in auto.generative_categories:
            if violates_subject_safety:
                return DefectRouteDecision(
                    defect=defect,
                    metrics=metrics,
                    action=DefectAction.REVIEW,
                    reason_code=f"generative_blocked_near_subject:{defect.category.value}",
                )
            if defect.bbox.max_side > auto.generative_max_side_px:
                return DefectRouteDecision(
                    defect=defect,
                    metrics=metrics,
                    action=DefectAction.REVIEW,
                    reason_code=(
                        f"generative_oversized:{defect.bbox.max_side}>{auto.generative_max_side_px}"
                    ),
                )
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REPAIR_GENERATIVE,
                repairer_slot=auto.generative_repairer_slot,
                resolved_repairer_id=self._generative_repairer_id,
                enable_grain_restore=True,
                reason_code=f"auto_generative_removal:{defect.category.value}:max_side={defect.bbox.max_side}",
            )

        # 3. Strict background-spot whitelist check.
        if defect.category not in auto.whitelist_categories:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code=f"category_not_whitelisted:{defect.category.value}",
            )

        # 4. Subject/shadow collision or 50px hard protected zone violation for background spots.
        if defect.touches_subject_or_shadow:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code="touches_subject_or_shadow",
            )

        if violates_subject_safety:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code=(
                    f"protected_zone_violation:dist_subject={metrics.dist_to_subject_px:.2f}px,"
                    f"dist_zone={metrics.dist_to_protected_zone_px:.2f}px"
                ),
            )

        # 4. Isolation requirement (clustered spots go to review).
        if auto.require_isolated and not metrics.is_isolated:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code="non_isolated_cluster",
            )

        # 5. Maximum auto-repair size ceiling (> 150px -> review).
        max_side = defect.bbox.max_side
        if max_side > auto.medium_spot_max_side_px:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code=f"oversized_spot:{max_side}>{auto.medium_spot_max_side_px}",
            )

        # 6. Local background texture complexity ceiling (Laplacian variance > 35.0 -> review).
        if not np.isfinite(metrics.local_bg_laplacian_var) or (
            metrics.local_bg_laplacian_var > auto.max_bg_laplacian_var
        ):
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REVIEW,
                reason_code=(
                    f"high_bg_texture:{metrics.local_bg_laplacian_var:.2f}>{auto.max_bg_laplacian_var:.2f}"
                ),
            )

        # 7. Safe tiered dispatch via abstract configuration slots.
        if max_side <= auto.small_spot_max_side_px:
            return DefectRouteDecision(
                defect=defect,
                metrics=metrics,
                action=DefectAction.REPAIR_SMALL,
                repairer_slot=auto.small_repairer_slot,
                resolved_repairer_id=self._small_repairer_id,
                enable_grain_restore=False,
                reason_code=f"auto_repair_small:max_side={max_side}<={auto.small_spot_max_side_px}",
            )

        return DefectRouteDecision(
            defect=defect,
            metrics=metrics,
            action=DefectAction.REPAIR_MEDIUM,
            repairer_slot=auto.medium_repairer_slot,
            resolved_repairer_id=self._medium_repairer_id,
            enable_grain_restore=auto.enable_medium_grain_restore,
            reason_code=(
                f"auto_repair_medium:{auto.small_spot_max_side_px}<max_side={max_side}"
                f"<={auto.medium_spot_max_side_px}"
            ),
        )

    def evaluate(
        self,
        defects: Sequence[DetectedDefect],
        metrics_by_id: Mapping[str, MaskMetrics],
        failures: Sequence[PluginFailure] = (),
    ) -> ImageRoutePlan:
        """Compute image-level terminal state and per-defect dispatch plan."""
        # Redline #3: ANY upstream failure forces terminal state = ERROR (never clean/review).
        if failures:
            first = failures[0]
            return ImageRoutePlan(
                state=ImageState.ERROR,
                decisions=[],
                failures=list(failures),
                active_profile=self.profile_name,
                preclean_allowed=False,
                summary_reason=f"upstream_failure:{first.stage}:{first.plugin_id}:{first.error_type}",
            )

        # Missing metrics for a non-ignored defect is an internal contract failure -> ERROR.
        missing_ids = [
            d.defect_id
            for d in defects
            if d.category != DefectCategory.FALSE_POSITIVE and d.defect_id not in metrics_by_id
        ]
        if missing_ids:
            err = PluginFailure(
                stage="mask_metrics",
                plugin_id="mask_builder",
                error_type="MissingMaskMetricsError",
                message=f"Missing MaskMetrics for defect IDs: {missing_ids}",
            )
            return ImageRoutePlan(
                state=ImageState.ERROR,
                decisions=[],
                failures=[err],
                active_profile=self.profile_name,
                preclean_allowed=False,
                summary_reason=f"missing_metrics:{missing_ids[0]}",
            )

        decisions: list[DefectRouteDecision] = []
        for d in defects:
            if d.category == DefectCategory.FALSE_POSITIVE and d.defect_id not in metrics_by_id:
                decisions.append(
                    DefectRouteDecision(
                        defect=d,
                        metrics=None,
                        action=DefectAction.IGNORE,
                        reason_code="verified_false_positive",
                    )
                )
            else:
                decisions.append(self._route_single_defect(d, metrics_by_id[d.defect_id]))

        active_decisions = [dec for dec in decisions if dec.action != DefectAction.IGNORE]
        if not active_decisions:
            return ImageRoutePlan(
                state=ImageState.CLEAN,
                decisions=decisions,
                failures=[],
                active_profile=self.profile_name,
                preclean_allowed=False,
                summary_reason="no_actionable_defects",
            )

        has_review = any(dec.action == DefectAction.REVIEW for dec in active_decisions)
        has_repair = any(
            dec.action in (DefectAction.REPAIR_SMALL, DefectAction.REPAIR_MEDIUM, DefectAction.REPAIR_GENERATIVE)
            for dec in active_decisions
        )

        if has_review:
            preclean = bool(self.routes_cfg.review_policy.preclean_spots_before_review and has_repair)
            review_reasons = [dec.reason_code for dec in active_decisions if dec.action == DefectAction.REVIEW]
            return ImageRoutePlan(
                state=ImageState.REVIEW,
                decisions=decisions,
                failures=[],
                active_profile=self.profile_name,
                preclean_allowed=preclean,
                summary_reason=f"routed_to_review({len(review_reasons)}):{review_reasons[0]}",
            )

        return ImageRoutePlan(
            state=ImageState.REPAIRED,
            decisions=decisions,
            failures=[],
            active_profile=self.profile_name,
            preclean_allowed=False,
            summary_reason=f"all_defects_auto_repairable({len(active_decisions)})",
        )
