"""Pure math and computer-vision perceptual + geometric SVG scoring.

Replaces heavy neural backbones (ResNet-50 / AlexNet LPIPS) for vectorization
candidate ranking and refinement gating:

1. **Multi-scale CIELAB color fidelity** (`color_fidelity`):
   Compares original and rendered SVG in perceptual CIE Lab space across a
   1x / 2x / 4x pyramid, plus a 99th-percentile tail-error term so missing
   small high-contrast features (like an accent color or an "i" dot) produce
   a clear drop instead of getting averaged away.
2. **Edge and structure fidelity** (`edge_fidelity`):
   Measures local Scharr gradient magnitude + orientation alignment blended
   with structural similarity (SSIM), directly capturing letterform and logo
   contour crispness.
3. **Alpha-aware compositing**:
   Transparent PNG inputs are compared against RGBA SVG renders across both
   the alpha mask and a neutral matte so transparent logos are never penalized
   for missing an opaque background rectangle (and fake background rectangles
   ARE penalized).
4. **Vector parsimony / complexity penalty** (`complexity_penalty`):
   Penalizes excessive path counts and jagged stairstep micro-line segments so
   clean minimal cubic Bezier paths beat noisy over-detailed traces.
"""

from __future__ import annotations

import math
import re

import cv2
import numpy as np
from PIL import Image

from app.services.svg_raster import rasterize_svg, rasterize_svg_rgba

_PATH_D_RE = re.compile(r'<path[^>]*\bd\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_LINE_CMD_RE = re.compile(r"[LlHhVv]")
_CURVE_CMD_RE = re.compile(r"[CcSsQqTtAa]")
_SCORE_MAX_DIM = 512


def _has_transparency(img: Image.Image) -> bool:
    if img.mode not in ("RGBA", "LA", "PA"):
        return False
    alpha = np.array(img.convert("RGBA"))[..., 3]
    return bool((alpha < 250).sum() > max(4, int(0.002 * alpha.size)))


def _resize_cap(img: Image.Image, max_dim: int = _SCORE_MAX_DIM) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_dim:
        return img
    scale = max_dim / float(longest)
    return img.resize(
        (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
        Image.Resampling.LANCZOS,
    )


def _rgb_to_cie_lab(rgb: np.ndarray) -> np.ndarray:
    """Convert uint8 RGB image to float32 CIE Lab (L in [0,100], a/b in [-128,127])."""
    lab_u8 = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    cie = np.empty_like(lab_u8)
    cie[..., 0] = lab_u8[..., 0] * (100.0 / 255.0)
    cie[..., 1] = lab_u8[..., 1] - 128.0
    cie[..., 2] = lab_u8[..., 2] - 128.0
    return cie


def _composite_rgba_on(arr_rgba: np.ndarray, bg_rgb: tuple[int, int, int]) -> np.ndarray:
    alpha = arr_rgba[..., 3:4].astype(np.float32) / 255.0
    fg = arr_rgba[..., :3].astype(np.float32)
    bg = np.array(bg_rgb, dtype=np.float32).reshape(1, 1, 3)
    comp = fg * alpha + bg * (1.0 - alpha)
    return np.clip(np.round(comp), 0, 255).astype(np.uint8)


def _prepare_pair(
    original: Image.Image, rendered: Image.Image
) -> tuple[np.ndarray, np.ndarray, float]:
    """Align sizes and return `(orig_rgb, rend_rgb, alpha_score)`."""
    if original.size != rendered.size:
        rendered = rendered.resize(original.size, Image.Resampling.LANCZOS)

    orig_s = _resize_cap(original)
    rend_s = rendered if rendered.size == orig_s.size else rendered.resize(
        orig_s.size, Image.Resampling.LANCZOS
    )

    if _has_transparency(orig_s):
        o_rgba = np.array(orig_s.convert("RGBA"))
        r_rgba = np.array(rend_s.convert("RGBA"))
        o_alpha = o_rgba[..., 3].astype(np.float32) / 255.0
        r_alpha = r_rgba[..., 3].astype(np.float32) / 255.0
        alpha_mae = float(np.abs(o_alpha - r_alpha).mean())
        alpha_score = max(0.0, 1.0 - alpha_mae * 1.5)
        # Composite both onto mid-gray so both light and dark logos have strong contrast.
        o_rgb = _composite_rgba_on(o_rgba, (128, 128, 128))
        r_rgb = _composite_rgba_on(r_rgba, (128, 128, 128))
        return o_rgb, r_rgb, alpha_score

    return (
        np.array(orig_s.convert("RGB")),
        np.array(rend_s.convert("RGB")),
        1.0,
    )


def _lab_scale_score(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[float, float]:
    """Return `(mean_fidelity, tail_fidelity)` in [0, 1] for one pyramid scale."""
    o_lab = _rgb_to_cie_lab(orig_rgb)
    r_lab = _rgb_to_cie_lab(rend_rgb)
    de = np.linalg.norm(o_lab - r_lab, axis=2)

    mean_de = float(de.mean())
    p99_de = float(np.percentile(de, 99.0))
    # 3x3 local average error catches small missing features (e.g. letter counters,
    # "i" dots) that cover < 0.1% of the image while ignoring 1px AA edge shifts.
    local_de = cv2.blur(de, (3, 3))
    max_local_de = float(local_de.max())

    # Smooth exponential mapping: mean dE=0 -> 1.0, dE=2 -> ~0.94, dE=10 -> ~0.72
    mean_fid = math.exp(-mean_de / 30.0)
    tail_fid = 0.65 * math.exp(-p99_de / 90.0) + 0.35 * math.exp(-max_local_de / 120.0)
    return mean_fid, tail_fid


def color_fidelity_score(original: Image.Image, rendered: Image.Image) -> float:
    """Multi-scale perceptual CIELAB fidelity in [0, 1] (higher = better)."""
    o_rgb, r_rgb, alpha_score = _prepare_pair(original, rendered)

    scales: list[tuple[float, float, float]] = []
    cur_o, cur_r = o_rgb, r_rgb
    weights = (0.45, 0.35, 0.20)
    for w_scale in weights:
        m_fid, t_fid = _lab_scale_score(cur_o, cur_r)
        scales.append((w_scale, m_fid, t_fid))
        h, w = cur_o.shape[:2]
        if min(h, w) < 24:
            break
        nh, nw = max(8, h // 2), max(8, w // 2)
        cur_o = cv2.resize(cur_o, (nw, nh), interpolation=cv2.INTER_AREA)
        cur_r = cv2.resize(cur_r, (nw, nh), interpolation=cv2.INTER_AREA)

    w_sum = sum(w for w, _, _ in scales)
    mean_part = sum(w * m for w, m, _ in scales) / w_sum
    # Use the 2x-scale tail if available (forgiving of 1px AA shift, strict on missing shapes/colors)
    tail_part = scales[min(1, len(scales) - 1)][2]

    raw = 0.82 * mean_part + 0.18 * tail_part
    return float(max(0.0, min(1.0, raw * (0.5 + 0.5 * alpha_score))))


def _ssim_gray(g1: np.ndarray, g2: np.ndarray) -> float:
    """Fast single-channel SSIM in [0, 1]."""
    g1 = g1.astype(np.float32)
    g2 = g2.astype(np.float32)
    ksize = (7, 7)
    sigma = 1.5
    mu1 = cv2.GaussianBlur(g1, ksize, sigma)
    mu2 = cv2.GaussianBlur(g2, ksize, sigma)
    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu1_mu2 = mu1 * mu2
    s1_sq = np.maximum(0.0, cv2.GaussianBlur(g1 * g1, ksize, sigma) - mu1_sq)
    s2_sq = np.maximum(0.0, cv2.GaussianBlur(g2 * g2, ksize, sigma) - mu2_sq)
    s12 = cv2.GaussianBlur(g1 * g2, ksize, sigma) - mu1_mu2

    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    num = (2.0 * mu1_mu2 + c1) * (2.0 * s12 + c2)
    den = (mu1_sq + mu2_sq + c1) * (s1_sq + s2_sq + c2)
    ssim_map = num / np.maximum(den, 1e-6)
    return float(np.clip(ssim_map.mean(), 0.0, 1.0))


def edge_fidelity_score(original: Image.Image, rendered: Image.Image) -> float:
    """Local edge alignment + structural similarity (SSIM) in [0, 1]."""
    o_rgb, r_rgb, alpha_score = _prepare_pair(original, rendered)
    o_gray = cv2.cvtColor(o_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    r_gray = cv2.cvtColor(r_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)

    ssim = _ssim_gray(o_gray, r_gray)

    # Slight blur (sigma=0.6) prevents 0.5px subpixel edge shifts from zeroing out overlap
    o_soft = cv2.GaussianBlur(o_gray, (0, 0), 0.6)
    r_soft = cv2.GaussianBlur(r_gray, (0, 0), 0.6)

    ogx = cv2.Scharr(o_soft, cv2.CV_32F, 1, 0)
    ogy = cv2.Scharr(o_soft, cv2.CV_32F, 0, 1)
    rgx = cv2.Scharr(r_soft, cv2.CV_32F, 1, 0)
    rgy = cv2.Scharr(r_soft, cv2.CV_32F, 0, 1)

    omag = np.hypot(ogx, ogy)
    rmag = np.hypot(rgx, rgy)
    energy = float(omag.sum() + rmag.sum())
    if energy < 1e-3:
        grad_sim = 1.0
    else:
        # Cosine similarity of gradient vector fields (checks both edge location AND direction)
        dot = float((ogx * rgx + ogy * rgy).sum())
        norm_o = float(np.sqrt((ogx * ogx + ogy * ogy).sum()))
        norm_r = float(np.sqrt((rgx * rgx + rgy * rgy).sum()))
        cos_sim = max(0.0, dot / max(norm_o * norm_r, 1e-6))
        # Magnitude agreement penalizes missing or spurious extra edges
        mag_diff = float(np.abs(omag - rmag).sum())
        mag_sim = max(0.0, 1.0 - mag_diff / energy)
        grad_sim = 0.55 * cos_sim + 0.45 * mag_sim

    combined = 0.55 * ssim + 0.45 * grad_sim
    return float(max(0.0, min(1.0, combined * (0.5 + 0.5 * alpha_score))))


def svg_complexity_stats(svg: str) -> dict[str, int]:
    """Return path count, line command count, and curve command count."""
    ds = _PATH_D_RE.findall(svg)
    lines = sum(len(_LINE_CMD_RE.findall(d)) for d in ds)
    curves = sum(len(_CURVE_CMD_RE.findall(d)) for d in ds)
    return {
        "paths": len(ds),
        "lines": lines,
        "curves": curves,
        "commands": lines + curves,
    }


def complexity_penalty(svg: str, kind: str = "logo") -> float:
    """MDL parsimony penalty in [0, 0.15] that discourages over-detailed edges.

    Logos should be represented by clean, minimal Bezier paths. A 6-path logo
    with 40 smooth curves gets near-zero penalty, while a choppy 80-path trace
    with 900 stairstep line commands gets penalized so cleaner candidates win.
    """
    if kind == "photo":
        return 0.0
    stats = svg_complexity_stats(svg)
    paths = stats["paths"]
    commands = stats["commands"]
    lines = stats["lines"]
    if paths == 0 and commands == 0:
        return 0.0

    if kind == "logo":
        # Gentle logarithmic penalty only once paths/commands exceed clean logo range
        # so we penalize over-detailed/jagged edges without ever dropping real details
        # like small letter counters.
        path_pen = 0.006 * math.log1p(max(0, paths - 20) / 20.0)
        cmd_pen = 0.010 * math.log1p(max(0, commands - 140) / 140.0)
        # Extra penalty for stairstep-heavy line dominance when commands are plentiful
        line_ratio = lines / float(max(1, commands))
        jagged_pen = 0.015 * line_ratio if commands > 60 else 0.0
        return float(min(0.12, path_pen + cmd_pen + jagged_pen))

    # Illustrations allow more detail, still penalizing extreme bloat
    path_pen = 0.004 * math.log1p(max(0, paths - 60) / 60.0)
    cmd_pen = 0.008 * math.log1p(max(0, commands - 400) / 400.0)
    return float(min(0.06, path_pen + cmd_pen))


def score_flat_logo(original: Image.Image, svg: str) -> tuple[float, float] | None:
    """Accept a single opaque logo trace only if global and local details agree."""
    rendered = rasterize_svg(svg, *original.size)
    # The usual scores downsample to 512 px. Check full resolution as well:
    # a missing dot or counter can vanish in the average. Tolerate narrow
    # anti-aliasing bands, but not a whole 5x5 patch of large RGB errors.
    diff = cv2.absdiff(np.asarray(original.convert("RGB")), np.asarray(rendered))
    errors = diff.max(axis=2)
    if cv2.erode(errors, np.ones((5, 5), np.uint8)).max() > 48:
        return None
    color = color_fidelity_score(original, rendered)
    edge = edge_fidelity_score(original, rendered)
    if color < 0.94 or edge < 0.95 or rank_score(color, edge, svg) < 0.92:
        return None
    return color, edge


def score_svg_cv(
    original: Image.Image, svg: str, width: int, height: int
) -> tuple[float, float]:
    """Rasterize `svg` and return `(color_fidelity, edge_fidelity)` in [0, 1]."""
    try:
        if _has_transparency(original):
            rendered = rasterize_svg_rgba(svg, width, height)
        else:
            rendered = rasterize_svg(svg, width, height)
    except Exception:
        return 0.0, 0.0
    return (
        color_fidelity_score(original, rendered),
        edge_fidelity_score(original, rendered),
    )


def rank_score(
    color_fid: float, edge_fid: float, svg: str, kind: str = "logo"
) -> float:
    """Combined visual + parsimony objective used to pick clean, accurate SVGs."""
    if kind == "logo":
        base = 0.5 * (color_fid + edge_fid)
    elif kind == "illustration":
        base = 0.65 * color_fid + 0.35 * edge_fid
    else:
        base = color_fid
    return base - complexity_penalty(svg, kind=kind)
