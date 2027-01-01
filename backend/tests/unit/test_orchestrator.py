from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.config import get_settings
from app.services import orchestrator


def test_pick_best_candidate_prefers_higher_combined_score_for_logos():
    """For logos, rank by mean(color_fidelity, edge_fidelity), not color alone."""
    candidates = [
        orchestrator._Candidate(
            svg="<svg id='a'/>",
            dino=0.936,
            lpips=0.91,
            engine="vtracer",
            tried=3,
        ),
        orchestrator._Candidate(
            svg="<svg id='b'/>",
            dino=0.930,
            lpips=0.95,
            engine="vtracer_smooth",
            tried=4,
        ),
    ]
    winner = orchestrator._pick_best_candidate(candidates, kind="logo")
    assert winner.engine == "vtracer_smooth"


def test_pick_best_candidate_picks_high_edge_even_when_color_gap_is_large():
    """When one candidate dominates on edge fidelity the visual result is crisper."""
    candidates = [
        orchestrator._Candidate(
            svg="<svg id='vt'/>",
            dino=0.960,
            lpips=0.90,
            engine="vtracer",
            tried=3,
        ),
        orchestrator._Candidate(
            svg="<svg id='sm'/>",
            dino=0.920,
            lpips=0.98,
            engine="vtracer_smooth",
            tried=4,
        ),
    ]
    winner = orchestrator._pick_best_candidate(candidates, kind="logo")
    assert winner.engine == "vtracer_smooth"


def test_pick_best_candidate_with_cleo_numbers_picks_smooth_candidate():
    candidates = [
        orchestrator._Candidate(
            svg="<svg id='vt'/>",
            dino=0.951,
            lpips=0.962,
            engine="vtracer",
            tried=3,
        ),
        orchestrator._Candidate(
            svg="<svg id='sm'/>",
            dino=0.925,
            lpips=0.990,
            engine="vtracer_smooth",
            tried=4,
        ),
        orchestrator._Candidate(
            svg="<svg id='mn'/>",
            dino=0.945,
            lpips=0.992,
            engine="vtracer_mono",
            tried=3,
        ),
    ]
    winner = orchestrator._pick_best_candidate(candidates, kind="logo")
    assert winner.engine == "vtracer_mono"


def test_pick_best_candidate_uses_pure_color_fidelity_for_photos():
    candidates = [
        orchestrator._Candidate(
            svg="<svg id='vt'/>",
            dino=0.936,
            lpips=0.91,
            engine="vtracer",
            tried=3,
        ),
        orchestrator._Candidate(
            svg="<svg id='sm'/>",
            dino=0.930,
            lpips=0.95,
            engine="vtracer_smooth",
            tried=4,
        ),
    ]
    winner = orchestrator._pick_best_candidate(candidates, kind="photo")
    assert winner.engine == "vtracer"


def test_pick_best_candidate_uses_pure_color_fidelity_for_illustrations():
    candidates = [
        orchestrator._Candidate(
            svg="<svg id='vt'/>",
            dino=0.94,
            lpips=0.85,
            engine="vtracer",
            tried=3,
        ),
        orchestrator._Candidate(
            svg="<svg id='sm'/>",
            dino=0.92,
            lpips=0.95,
            engine="vtracer_smooth",
            tried=4,
        ),
    ]
    winner = orchestrator._pick_best_candidate(candidates, kind="illustration")
    assert winner.engine == "vtracer"


def _make_logo_png() -> bytes:
    """Synthetic 2-color logo: dark square on light background."""
    img = Image.new("RGB", (256, 256), (250, 245, 235))
    arr = np.array(img)
    arr[40:200, 40:200] = (40, 30, 25)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def test_vectorize_bytes_standard_quality_runs_fewer_refine_passes(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services import refine as refine_module

    captured: dict[str, int] = {}

    def fake_iterative_refine(img, base_svg, width, height, *, max_passes=None, **kw):
        _ = img, width, height, kw
        captured["max_passes"] = max_passes if max_passes is not None else -1
        return refine_module.RefineResult(
            svg=base_svg, score=0.9, passes=0, coverage=0.0
        )

    monkeypatch.setattr(refine_module, "iterative_refine", fake_iterative_refine)
    monkeypatch.setattr(orchestrator.refine, "iterative_refine", fake_iterative_refine)

    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=True,
    )
    assert "max_passes" in captured
    standard_cap = captured["max_passes"]

    captured.clear()
    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="high",
        engine="vtracer",
        fontless=True,
    )
    high_cap = captured["max_passes"]

    assert standard_cap > 0 and high_cap > 0
    assert standard_cap < high_cap


def test_vectorize_bytes_high_quality_respects_settings_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services import refine as refine_module

    settings = get_settings()
    captured: dict[str, int] = {}

    def fake_iterative_refine(img, base_svg, width, height, *, max_passes=None, **kw):
        _ = img, width, height, kw
        captured["max_passes"] = max_passes if max_passes is not None else -1
        return refine_module.RefineResult(
            svg=base_svg, score=0.9, passes=0, coverage=0.0
        )

    monkeypatch.setattr(orchestrator.refine, "iterative_refine", fake_iterative_refine)

    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="high",
        engine="vtracer",
        fontless=True,
    )
    assert abs(captured["max_passes"] - settings.refine_max_passes) <= 1


def test_vectorize_bytes_auto_engine_emits_monochrome_candidate_for_cleo_like_logo():
    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="auto",
        fontless=True,
    )
    assert any(c["engine"] == "vtracer_mono" for c in out.candidate_scores)


def test_high_auto_flat_jpeg_uses_one_trace(monkeypatch: pytest.MonkeyPatch):
    """A compressed logo has many raw RGB values but only three interior colors."""
    img = Image.new("RGB", (320, 320), "#D8E9E3")
    draw = ImageDraw.Draw(img)
    draw.ellipse((40, 40, 280, 280), fill="#3C6246")
    draw.ellipse((80, 80, 240, 240), fill="#FEFFFD")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)

    calls = []
    trace = orchestrator.vtracer_engine.vectorize

    def track_trace(image, **kwargs):
        calls.append(image.size)
        return trace(image, **kwargs)

    def unexpected_pass(*args, **kwargs):
        pytest.fail("An accepted flat logo should not be refined or retraced")

    monkeypatch.setattr(orchestrator.vtracer_engine, "vectorize", track_trace)
    monkeypatch.setattr(orchestrator.refine, "iterative_refine", unexpected_pass)
    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", unexpected_pass)
    out = orchestrator.vectorize_bytes(buf.getvalue(), quality="high")
    assert calls == [(1280, 1280)]
    assert out.candidates_tried == 1 and out.engine == "vtracer_smooth"
    assert out.smoothing_method == "supersample" and out.refine_passes == 0
    assert out.dino_score >= 0.94 and out.lpips >= 0.95
    assert out.path_count >= 3 and 'viewBox="0 0 320 320"' in out.svg


def test_flat_logo_rejects_missing_interior_detail():
    img = Image.new("RGB", (512, 512), "white")
    ImageDraw.Draw(img).rectangle((100, 100, 105, 105), fill="black")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512">'
        '<rect width="512" height="512" fill="white"/></svg>'
    )
    assert orchestrator.cv_score.score_flat_logo(img, svg) is None


def test_flat_logo_rejects_dropped_accent(monkeypatch: pytest.MonkeyPatch):
    img = Image.new("RGB", (128, 128), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((32, 32, 96, 96), fill="black")
    draw.rectangle((12, 12, 15, 15), fill="red")
    missing_red = '<svg><path fill="#FFFFFF"/><path fill="#000000"/></svg>'
    monkeypatch.setattr(
        orchestrator.vtracer_engine, "trace_candidate", lambda *a, **kw: missing_red
    )
    monkeypatch.setattr(orchestrator.cv_score, "score_flat_logo", lambda *a: (1.0, 1.0))
    assert orchestrator._try_flat_logo(img, is_mono=False) is None


def test_rejected_flat_trace_keeps_full_high_search(monkeypatch: pytest.MonkeyPatch):
    checked = []

    def reject_trace(img, svg):
        checked.append(svg)
        return None

    monkeypatch.setattr(orchestrator.cv_score, "score_flat_logo", reject_trace)
    out = orchestrator.vectorize_bytes(_make_logo_png(), quality="high")
    assert len(checked) == 1
    assert {c["engine"] for c in out.candidate_scores} == {
        "vtracer", "vtracer_smooth", "vtracer_mono"
    }


def test_vectorize_bytes_runs_mono_pass_for_monochrome_image_classified_as_illustration(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(orchestrator.preprocess, "is_monochrome_logo", lambda arr: True)
    monkeypatch.setattr(orchestrator, "classify_image", lambda stats: "illustration")
    monkeypatch.setattr(get_settings(), "path_smoothing_enabled", False)

    seen: list[str] = []
    real_mono = orchestrator._run_vtracer_mono

    def tracked_mono(img, w, h, kind):
        seen.append(kind)
        return real_mono(img, w, h, kind)

    monkeypatch.setattr(orchestrator, "_run_vtracer_mono", tracked_mono)

    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="auto",
        fontless=True,
    )
    assert seen
    assert seen[0] == "logo"


def test_vectorize_bytes_emits_per_engine_score_messages():
    messages: list[tuple[str, str]] = []

    def cb(phase: str, message: str) -> None:
        messages.append((phase, message))

    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="auto",
        fontless=True,
        progress_callback=cb,
    )

    text = " ".join(m for _, m in messages).lower()
    assert "vtracer" in text
    assert any("dino" in m.lower() and "lpips" in m.lower() for _, m in messages)
    assert any("chose" in m.lower() or "winner" in m.lower() for _, m in messages)


def test_vectorize_output_carries_candidate_scores_and_decision():
    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=True,
    )
    assert isinstance(out.candidate_scores, list)
    assert len(out.candidate_scores) >= 1
    first = out.candidate_scores[0]
    assert {"engine", "dino", "lpips", "selected"} <= set(first.keys())
    assert any(c["selected"] for c in out.candidate_scores)
    assert isinstance(out.decision, str) and out.decision


def test_orchestrator_runs_hybrid_smoothing_for_logos(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict[str, object] = {}

    def fake_smooth_svg(
        svg, width, height, *, kind, score_fn, settings, source_image=None
    ):
        _ = width, height, score_fn, settings, source_image
        captured["called"] = True
        captured["kind"] = kind
        captured["in_svg"] = svg
        return ("<svg id='smoothed'/>", "supersample", 0.0012)

    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", fake_smooth_svg)

    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=False,
    )

    assert captured.get("called") is True
    assert captured["kind"] == "logo"
    assert out.smoothing_applied is True
    assert out.smoothing_method == "supersample"
    assert abs(out.smoothing_delta - 0.0012) < 1e-6


def test_orchestrator_skips_smoothing_for_photos(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(orchestrator, "classify_image", lambda stats: "photo")
    monkeypatch.setattr(orchestrator.preprocess, "is_monochrome_logo", lambda arr: False)

    calls: list[tuple] = []

    def fake_smooth_svg(*args, **kwargs):
        calls.append((args, kwargs))
        return (args[0], "supersample", 0.0)

    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", fake_smooth_svg)

    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=False,
    )

    assert not calls
    assert out.smoothing_applied is False
    assert out.smoothing_method == "none"


def test_orchestrator_records_bezier_refit_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_smooth_svg(
        svg, width, height, *, kind, score_fn, settings, source_image=None
    ):
        _ = svg, width, height, kind, score_fn, settings, source_image
        return ("<svg id='refit'/>", "bezier_refit", -0.0008)

    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", fake_smooth_svg)

    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=False,
    )

    assert out.smoothing_applied is True
    assert out.smoothing_method == "bezier_refit"
    assert out.smoothing_delta < 0


def test_orchestrator_records_no_op_when_both_methods_fail(
    monkeypatch: pytest.MonkeyPatch,
):
    pre_smoothing_marker = {"svg": None}

    def fake_smooth_svg(
        svg, width, height, *, kind, score_fn, settings, source_image=None
    ):
        _ = width, height, score_fn, settings, source_image
        pre_smoothing_marker["svg"] = svg
        return (svg, "none", 0.0)

    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", fake_smooth_svg)

    out = orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=False,
    )

    assert out.smoothing_applied is False
    assert out.smoothing_method == "none"
    assert out.smoothing_delta == 0.0
    assert out.svg == pre_smoothing_marker["svg"]


def test_orchestrator_emits_smoothing_progress_message(
    monkeypatch: pytest.MonkeyPatch,
):
    def fake_smooth_svg(
        svg, width, height, *, kind, score_fn, settings, source_image=None
    ):
        _ = svg, width, height, kind, score_fn, settings, source_image
        return ("<svg id='smoothed'/>", "supersample", 0.0010)

    monkeypatch.setattr(orchestrator.smooth_paths, "smooth_svg", fake_smooth_svg)

    messages: list[tuple[str, str]] = []
    orchestrator.vectorize_bytes(
        _make_logo_png(),
        quality="standard",
        engine="vtracer",
        fontless=False,
        progress_callback=lambda phase, message: messages.append((phase, message)),
    )

    smoothing_msgs = [m for phase, m in messages if phase == "smoothing"]
    assert smoothing_msgs
    assert any("supersample" in m.lower() for m in smoothing_msgs)
