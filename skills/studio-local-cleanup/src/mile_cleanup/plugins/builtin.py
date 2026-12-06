"""Idempotent registration loader for all built-in Milestone 2 plugins."""

from __future__ import annotations

_LOADED = False


def ensure_builtin_plugins_registered() -> None:
    """Import all built-in plugin modules so @DEFAULT_REGISTRY.register decorators execute."""
    global _LOADED
    if _LOADED:
        return

    from mile_cleanup.plugins.detectors import openai_vl as _openai_vl  # noqa: F401
    from mile_cleanup.plugins.detectors import opencv_spot as _opencv_spot  # noqa: F401
    from mile_cleanup.plugins.handoff import photocraft_review_pack as _photocraft_review_pack  # noqa: F401
    from mile_cleanup.plugins.repairers import cloud_inpaint_api as _cloud_inpaint_api  # noqa: F401
    from mile_cleanup.plugins.repairers import comfyui_flux_fill as _comfyui_flux_fill  # noqa: F401
    from mile_cleanup.plugins.repairers import comfyui_inpaint as _comfyui_inpaint  # noqa: F401
    from mile_cleanup.plugins.repairers import lama_api as _lama_api  # noqa: F401
    from mile_cleanup.plugins.repairers import opencv_poisson as _opencv_poisson  # noqa: F401
    from mile_cleanup.plugins.segmenters import birefnet_api as _birefnet_api  # noqa: F401
    from mile_cleanup.plugins.segmenters import comfyui_seg as _comfyui_seg  # noqa: F401
    from mile_cleanup.plugins.segmenters import vlm_box_seg as _vlm_box_seg  # noqa: F401

    _LOADED = True
