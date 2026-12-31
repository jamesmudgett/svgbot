"""Tests for the diagnostic CLI at ``backend/scripts/debug_image.py``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "backend" / "scripts" / "debug_image.py"


def _load_debug_image_module():
    spec = importlib.util.spec_from_file_location("debug_image_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None, "debug_image.py must exist"
    module = importlib.util.module_from_spec(spec)
    sys.modules["debug_image_under_test"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def debug_image():
    return _load_debug_image_module()


def test_parse_engines_default_includes_vtracer_variants(debug_image):
    parsed = debug_image.parse_args(["--image", "x.png", "--output-dir", "out"])
    assert "vtracer" in parsed.engines
    assert "vtracer_smooth" in parsed.engines


def test_parse_engines_rejects_unknown(debug_image):
    with pytest.raises(SystemExit):
        debug_image.parse_args(
            ["--image", "x.png", "--output-dir", "out", "--engines", "midjourney"]
        )


def test_run_writes_outputs_for_vtracer(debug_image, tmp_path: Path):
    img = Image.new("RGB", (32, 32), (255, 255, 255))
    for x in range(8, 24):
        for y in range(8, 24):
            img.putpixel((x, y), (200, 60, 50))
    image_path = tmp_path / "synthetic.png"
    img.save(image_path)

    out_dir = tmp_path / "out"

    summaries = debug_image.run(
        image_path=image_path,
        output_dir=out_dir,
        engines=("vtracer",),
        refine=False,
    )

    assert len(summaries) == 1
    row = summaries[0]
    assert row.engine == "vtracer"
    assert row.svg_path.is_file()
    assert row.render_path.is_file()
    assert row.svg_path.suffix == ".svg"
    assert row.render_path.suffix == ".png"
    assert row.dino_score > 0.0


def test_run_with_refine_records_pass_count(debug_image, tmp_path: Path):
    img = Image.new("RGB", (40, 40), (255, 255, 255))
    for x in range(10, 30):
        for y in range(10, 30):
            img.putpixel((x, y), (30, 30, 30))
    image_path = tmp_path / "synthetic.png"
    img.save(image_path)

    summaries = debug_image.run(
        image_path=image_path,
        output_dir=tmp_path / "out",
        engines=("vtracer",),
        refine=True,
    )

    assert summaries[0].refine_passes >= 0
    assert summaries[0].render_path.is_file()


def test_format_summary_table_includes_each_engine(debug_image, tmp_path: Path):
    rows = [
        debug_image.EngineSummary(
            engine="vtracer",
            dino_score=0.81,
            lpips=0.74,
            path_count=12,
            refine_passes=2,
            ms=130,
            svg_path=tmp_path / "vtracer.svg",
            render_path=tmp_path / "vtracer.png",
            candidate_scores=[],
        ),
        debug_image.EngineSummary(
            engine="vtracer_smooth",
            dino_score=0.84,
            lpips=0.79,
            path_count=8,
            refine_passes=1,
            ms=210,
            svg_path=tmp_path / "vtracer_smooth.svg",
            render_path=tmp_path / "vtracer_smooth.png",
            candidate_scores=[],
        ),
    ]
    table = debug_image.format_summary_table(rows)
    assert "vtracer" in table
    assert "vtracer_smooth" in table
    assert "0.84" in table
