"""A small, fixed slice of the scan benchmark (scripts/scan_accuracy.py runs the full one).

Eight generated scans covering solid, grey and double-line walls, 150 to 300 dpi, 1:50 to 1:200,
tilted and straight. If a change to the reader makes these worse, this fails.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from src.takeoff import raster

pytestmark = pytest.mark.skipif(not raster.available(), reason="Tesseract or OpenCV not installed")

SEEDS = (1, 2, 4, 8, 14, 34, 47, 54)


def test_benchmark_slice_stays_accurate() -> None:
    path = Path(__file__).resolve().parents[1] / "scripts" / "scan_accuracy.py"
    spec = importlib.util.spec_from_file_location("scan_accuracy", path)
    assert spec and spec.loader
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    report = bench.run(SEEDS)
    assert report["scale_read"] == 1.0, report
    assert report["rooms_found"] >= 0.95, report
    assert report["reported_correct"] >= 0.98, report
    assert report["area_within_2pct"] >= 0.9, report
    assert report["confident_rooms_within_5pct"] >= 0.95, report
