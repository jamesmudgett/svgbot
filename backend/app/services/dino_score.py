"""Perceptual fidelity scoring backed by pure math and OpenCV (`cv_score`).

Retains the `dino_score` / `lpips_score` / `score_svg` function names for API
and internal caller compatibility without requiring PyTorch or neural weights.
"""

from __future__ import annotations

from PIL import Image

from app.services import cv_score


def dino_score(original: Image.Image, rendered: Image.Image) -> float:
    """Global multi-scale CIELAB perceptual fidelity in [0, 1] (higher = better)."""
    return cv_score.color_fidelity_score(original, rendered)


def lpips_score(original: Image.Image, rendered: Image.Image) -> float:
    """Local Scharr gradient + SSIM edge fidelity in [0, 1] (higher = better)."""
    return cv_score.edge_fidelity_score(original, rendered)


def score_svg(
    original: Image.Image, svg: str, width: int, height: int
) -> tuple[float, float]:
    return cv_score.score_svg_cv(original, svg, width, height)
