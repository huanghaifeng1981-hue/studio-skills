"""Abstract plugin interfaces, ROI isolation container, and cloud privacy gates."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, TypeVar

import numpy as np

from mile_cleanup.schemas import (
    BBoxXYXY,
    DetectedDefect,
    ImageRoutePlan,
    PluginSpecConfig,
    PrivacyConfig,
)


class MileCleanupError(Exception):
    """Base exception for all mile-local-cleanup errors."""


class CloudPrivacyLockError(MileCleanupError):
    """Raised when attempting to invoke a cloud plugin while allow_cloud_upload is False."""


class CloudFallbackForbiddenError(MileCleanupError):
    """Raised when a local plugin fails and cloud fallback is attempted while allow_cloud_fallback is False."""


class ZeroOutsideMaskViolationError(MileCleanupError):
    """Raised when any pixel outside the effective editable mask differs from the source image."""


class PluginExecutionError(MileCleanupError):
    """Raised when a plugin times out, fails HTTP/inference, or returns malformed data."""


@dataclass(frozen=True)
class RoiPatch:
    """Isolated local crop passed to repair plugins (Redline #2: never pass full-res image)."""

    patch_rgb: np.ndarray
    local_inpaint_mask: np.ndarray
    roi_bbox: BBoxXYXY

    def __post_init__(self) -> None:
        if not isinstance(self.patch_rgb, np.ndarray):
            raise TypeError("patch_rgb must be a numpy.ndarray")
        if self.patch_rgb.ndim != 3 or self.patch_rgb.shape[2] != 3 or self.patch_rgb.dtype != np.uint8:
            raise ValueError(
                f"patch_rgb must be HxWx3 uint8 RGB array, got shape={self.patch_rgb.shape}, dtype={self.patch_rgb.dtype}"
            )
        if not isinstance(self.local_inpaint_mask, np.ndarray):
            raise TypeError("local_inpaint_mask must be a numpy.ndarray")
        if self.local_inpaint_mask.shape != self.patch_rgb.shape[:2] or self.local_inpaint_mask.dtype != np.uint8:
            raise ValueError(
                "local_inpaint_mask must be HxW uint8 matching patch_rgb spatial shape, "
                f"got shape={self.local_inpaint_mask.shape}, dtype={self.local_inpaint_mask.dtype}"
            )
        if (self.roi_bbox.height, self.roi_bbox.width) != self.patch_rgb.shape[:2]:
            raise ValueError(
                f"roi_bbox size ({self.roi_bbox.width}x{self.roi_bbox.height}) does not match "
                f"patch_rgb shape {self.patch_rgb.shape[:2]}"
            )

    def copy_rgb(self) -> np.ndarray:
        """Return a writable copy of patch_rgb for plugin computation."""
        return self.patch_rgb.copy()

    def copy_mask(self) -> np.ndarray:
        """Return a writable copy of local_inpaint_mask (0 or 255)."""
        return self.local_inpaint_mask.copy()


class BasePlugin(ABC):
    """Common base class enforcing configuration binding and cloud privacy lock."""

    plugin_category: ClassVar[str] = "generic"

    def __init__(self, plugin_id: str, spec: PluginSpecConfig, privacy: PrivacyConfig) -> None:
        self.plugin_id = plugin_id
        self.spec = spec
        self.privacy = privacy
        # Fail fast on initialization if cloud plugin is instantiated under privacy lock,
        # and re-verify before every execution call in case configs are inspected dynamically.
        self.enforce_privacy_gate()

    @property
    def is_cloud(self) -> bool:
        return bool(self.spec.is_cloud)

    def enforce_privacy_gate(self) -> None:
        """Hard block any cloud endpoint access unless allow_cloud_upload is explicitly True."""
        if self.is_cloud and not self.privacy.allow_cloud_upload:
            raise CloudPrivacyLockError(
                f"Cloud plugin '{self.plugin_id}' (kind='{self.spec.kind}') is blocked because "
                "privacy.allow_cloud_upload is False."
            )


class BaseSegmenter(BasePlugin):
    """Subject + main prop binary segmentation plugin interface."""

    plugin_category: ClassVar[str] = "segmenter"

    def segment(self, rgb: np.ndarray) -> np.ndarray:
        self.enforce_privacy_gate()
        if rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.dtype != np.uint8:
            raise ValueError(f"Input rgb must be HxWx3 uint8, got shape={rgb.shape}, dtype={rgb.dtype}")
        mask = self._segment_impl(rgb)
        if mask.shape != rgb.shape[:2]:
            raise PluginExecutionError(
                f"Segmenter '{self.plugin_id}' returned mask shape {mask.shape}, expected {rgb.shape[:2]}"
            )
        return mask.astype(bool, copy=False)

    @abstractmethod
    def _segment_impl(self, rgb: np.ndarray) -> np.ndarray:
        """Return HxW foreground mask (>0 or True for person and main props)."""


class BaseDetector(BasePlugin):
    """Global VLM scanner or local spot screener plugin interface."""

    plugin_category: ClassVar[str] = "detector"

    def detect(self, rgb: np.ndarray, subject_mask: np.ndarray | None = None) -> list[DetectedDefect]:
        self.enforce_privacy_gate()
        if rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.dtype != np.uint8:
            raise ValueError(f"Input rgb must be HxWx3 uint8, got shape={rgb.shape}, dtype={rgb.dtype}")
        return self._detect_impl(rgb, subject_mask)

    @abstractmethod
    def _detect_impl(self, rgb: np.ndarray, subject_mask: np.ndarray | None = None) -> list[DetectedDefect]:
        """Return detected defects in full-resolution upright image pixel coordinates."""


class BasePatchVerifier(BasePlugin):
    """256x256 local patch binary/semantic verifier interface."""

    plugin_category: ClassVar[str] = "verifier"

    def verify_patch(self, patch_rgb: np.ndarray, candidate: DetectedDefect) -> DetectedDefect:
        self.enforce_privacy_gate()
        if patch_rgb.ndim != 3 or patch_rgb.shape[2] != 3 or patch_rgb.dtype != np.uint8:
            raise ValueError(
                f"patch_rgb must be HxWx3 uint8, got shape={patch_rgb.shape}, dtype={patch_rgb.dtype}"
            )
        return self._verify_patch_impl(patch_rgb, candidate)

    @abstractmethod
    def _verify_patch_impl(self, patch_rgb: np.ndarray, candidate: DetectedDefect) -> DetectedDefect:
        """Return updated DetectedDefect (e.g. reclassified as FALSE_POSITIVE if hard negative)."""


class BaseRepairer(BasePlugin):
    """ROI-only local inpainting/repair plugin interface (Redline #2)."""

    plugin_category: ClassVar[str] = "repairer"

    def repair_roi(self, roi_patch: RoiPatch) -> np.ndarray:
        self.enforce_privacy_gate()
        if not isinstance(roi_patch, RoiPatch):
            raise TypeError(f"Repairer '{self.plugin_id}' only accepts RoiPatch, got {type(roi_patch).__name__}")
        # Pass isolated copies so external/plugin code can never mutate source buffers.
        isolated = RoiPatch(
            patch_rgb=roi_patch.copy_rgb(),
            local_inpaint_mask=roi_patch.copy_mask(),
            roi_bbox=roi_patch.roi_bbox,
        )
        repaired = self._repair_roi_impl(isolated)
        if (
            not isinstance(repaired, np.ndarray)
            or repaired.shape != roi_patch.patch_rgb.shape
            or repaired.dtype != np.uint8
        ):
            raise PluginExecutionError(
                f"Repairer '{self.plugin_id}' returned invalid array: "
                f"expected shape={roi_patch.patch_rgb.shape} uint8, "
                f"got { getattr(repaired, 'shape', None) } { getattr(repaired, 'dtype', None) }"
            )
        return repaired

    @abstractmethod
    def _repair_roi_impl(self, roi_patch: RoiPatch) -> np.ndarray:
        """Repair only masked pixels within the isolated ROI patch and return HxWx3 uint8 RGB."""


class BaseHandoffExporter(BasePlugin):
    """Photoshop review pack exporter plugin interface."""

    plugin_category: ClassVar[str] = "handoff"

    def export_review_pack(
        self,
        source_path: Path,
        output_dir: Path,
        plan: ImageRoutePlan,
        guide_masks: dict[str, np.ndarray] | None = None,
    ) -> Path:
        self.enforce_privacy_gate()
        return self._export_review_pack_impl(source_path, output_dir, plan, guide_masks)

    @abstractmethod
    def _export_review_pack_impl(
        self,
        source_path: Path,
        output_dir: Path,
        plan: ImageRoutePlan,
        guide_masks: dict[str, np.ndarray] | None = None,
    ) -> Path:
        """Write PS review pack files and return manifest path."""


def guard_fallback_transition(
    primary_spec: PluginSpecConfig,
    fallback_spec: PluginSpecConfig,
    privacy: PrivacyConfig,
    *,
    primary_id: str = "primary",
    fallback_id: str = "fallback",
) -> None:
    """Enforce Redline #4: local model failure must NEVER fall back to cloud when disabled."""
    if not primary_spec.is_cloud and fallback_spec.is_cloud and not privacy.allow_cloud_fallback:
        raise CloudFallbackForbiddenError(
            f"Local plugin '{primary_id}' failed, and fallback to cloud plugin '{fallback_id}' "
            "is strictly forbidden because privacy.allow_cloud_fallback is False."
        )
    if fallback_spec.is_cloud and not privacy.allow_cloud_upload:
        raise CloudPrivacyLockError(
            f"Fallback cloud plugin '{fallback_id}' is blocked because privacy.allow_cloud_upload is False."
        )


P = TypeVar("P", bound=BasePlugin)


class PluginRegistry:
    """Dynamic plugin class registry keyed by (plugin_category, kind)."""

    def __init__(self) -> None:
        self._builders: dict[tuple[str, str], type[BasePlugin]] = {}

    def register(self, category: str, kind: str) -> Callable[[type[P]], type[P]]:
        def _decorator(cls: type[P]) -> type[P]:
            key = (category, kind)
            if key in self._builders and self._builders[key] is not cls:
                raise ValueError(f"Duplicate plugin registration for category='{category}', kind='{kind}'")
            self._builders[key] = cls
            return cls

        return _decorator

    def create(
        self,
        category: str,
        plugin_id: str,
        spec: PluginSpecConfig,
        privacy: PrivacyConfig,
    ) -> BasePlugin:
        key = (category, spec.kind)
        if key not in self._builders:
            raise KeyError(
                f"No registered plugin implementation for category='{category}', kind='{spec.kind}' "
                f"(plugin_id='{plugin_id}')"
            )
        cls = self._builders[key]
        return cls(plugin_id=plugin_id, spec=spec, privacy=privacy)

    def registered_kinds(self, category: str | None = None) -> list[tuple[str, str]]:
        if category is None:
            return sorted(self._builders.keys())
        return sorted(k for k in self._builders if k[0] == category)


DEFAULT_REGISTRY = PluginRegistry()
