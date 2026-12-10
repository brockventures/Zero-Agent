"""Unit tests for tools/chart_render.py (strictly light-themed mobile-first chart renderer)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chart_render


def _assert_valid_light_png(
    png_path: Path,
    min_width: int = 800,
    max_width: int = 1250,
) -> tuple[int, int]:
    """Assert PNG exists, is valid, mobile-sized, and has pure light-theme white corners."""
    assert png_path.is_file(), f"Expected PNG file at {png_path}"
    assert png_path.stat().st_size > 0, "Rendered PNG must be non-empty"

    with Image.open(png_path) as img:
        assert img.format == "PNG"
        width, height = img.size
        assert min_width <= width <= max_width, (
            f"Expected mobile width in [{min_width}, {max_width}], got {width}x{height}"
        )
        assert height >= 400, f"Unexpectedly short chart height: {height}"

        rgb = img.convert("RGB")
        corners = [
            rgb.getpixel((0, 0)),
            rgb.getpixel((width - 1, 0)),
            rgb.getpixel((0, height - 1)),
            rgb.getpixel((width - 1, height - 1)),
        ]
        for corner in corners:
            assert all(channel > 240 for channel in corner), (
                f"Expected light-theme white corner RGB > 240, got {corner}"
            )
    return width, height


def test_render_line_with_regime_annotations_and_bands(tmp_path: Path) -> None:
    out = tmp_path / "line_regime.png"
    spec = {
        "type": "timeseries",
        "title": "Latency Before & After Pool Tuning",
        "subtitle": "p50 & p95 API latency",
        "units": "ms",
        "time_window": "Last 7d (PT)",
        "x_label": "Date",
        "y_label": "Latency (ms)",
        "source": "Source: Host 2 Telemetry",
        "series": [
            {
                "label": "p50",
                "x": [
                    "2026-12-01",
                    "2026-12-02",
                    "2026-12-03",
                    "2026-12-04",
                    "2026-12-05",
                    "2026-12-06",
                    "2026-12-07",
                ],
                "y": [145, 152, 148, 92, 88, 85, 84],
                "band_low": [130, 136, 132, 80, 76, 74, 72],
                "band_high": [165, 170, 166, 108, 101, 98, 96],
            },
            {
                "label": "p95",
                "x": [
                    "2026-12-01",
                    "2026-12-02",
                    "2026-12-03",
                    "2026-12-04",
                    "2026-12-05",
                    "2026-12-06",
                    "2026-12-07",
                ],
                "y": [310, 325, 318, 195, 188, 182, 179],
            },
        ],
        "annotations": [
            {"x": "2026-12-04", "label": "Pool tuning deployed", "color": "#DC2626"},
        ],
        "reference_lines": [
            {"y": 200, "label": "SLO target (200ms)", "style": ":"},
        ],
    }

    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["chart_type"] == "line"
    assert res["theme_coerced"] is False
    assert res["corner_rgb_min"] > 240
    width, height = _assert_valid_light_png(out)
    assert res["width"] == width
    assert res["height"] == height


def test_render_hbar_with_highlights_errors_and_autoscale(tmp_path: Path) -> None:
    out = tmp_path / "hbar_autoscale.png"
    spec = {
        "type": "hbar",
        "title": "Container RSS Memory by Service",
        "units": "MB",
        "time_window": "Snapshot 21:00 PT",
        "x_label": "Memory (MB)",
        "value_suffix": " MB",
        "highlight": ["bridge-runner", "postgres"],
        "items": [
            {"label": "bridge-runner", "value": 420, "err": 25},
            {"label": "postgres", "value": 385, "err": 18},
            {"label": "homeassistant", "value": 310, "err": 15},
            {"label": "plex-helper", "value": 245, "err": 12},
            {"label": "mealie", "value": 190, "err": 10},
            {"label": "caddy", "value": 115, "err": 8},
            {"label": "grafana", "value": 95, "err": 6},
        ],
        "reference_lines": [
            {"x": 400, "label": "Alert threshold", "style": "--"},
        ],
    }

    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["chart_type"] == "hbar"
    _, height = _assert_valid_light_png(out)
    # 7 items should auto-scale height taller than default 3.3in (~660px)
    assert height > 700


def test_render_vertical_bar(tmp_path: Path) -> None:
    out = tmp_path / "bar_vertical.png"
    spec = {
        "type": "bar",
        "title": "Quarterly Build Count",
        "units": "builds",
        "labels": ["Q1", "Q2", "Q3", "Q4"],
        "values": [24, 31, 45, 52],
        "highlight": ["Q4"],
    }
    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["chart_type"] == "bar"
    _assert_valid_light_png(out)


def test_render_grouped_bar(tmp_path: Path) -> None:
    out = tmp_path / "grouped_bar.png"
    spec = {
        "type": "grouped_bar",
        "title": "Model Win Rate by Evaluation Suite",
        "units": "%",
        "time_window": "Dec 2026 (PT)",
        "y_label": "Pass Rate (%)",
        "value_suffix": "%",
        "categories": ["Unit", "Integration", "Lint", "E2E"],
        "series": [
            {"label": "Baseline", "values": [84, 72, 91, 65]},
            {"label": "Candidate", "values": [93, 86, 98, 81]},
        ],
        "reference_lines": [
            {"y": 90, "label": "Target 90%"},
        ],
    }

    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["chart_type"] == "grouped_bar"
    _assert_valid_light_png(out)


def test_render_scatter_with_identity_and_trendline(tmp_path: Path) -> None:
    out = tmp_path / "scatter_calibration.png"
    spec = {
        "type": "scatter",
        "title": "Projected vs Actual Runs",
        "subtitle": "Model calibration check",
        "units": "runs",
        "time_window": "2026 Season (PT)",
        "x_label": "Projected",
        "y_label": "Actual",
        "identity_line": True,
        "trendline": True,
        "points": [
            {"x": 3.8, "y": 4.0, "label": "CHC"},
            {"x": 4.9, "y": 5.1, "label": "LAD"},
            {"x": 4.2, "y": 3.9, "label": "MIL"},
            {"x": 3.5, "y": 3.4, "label": "STL"},
            {"x": 4.6, "y": 4.8, "label": "PHI"},
            {"x": 5.1, "y": 4.9, "label": "NYY"},
        ],
        "reference_lines": [
            {"y": 4.5, "label": "League avg"},
        ],
    }

    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["chart_type"] == "scatter"
    _assert_valid_light_png(out)


def test_render_range_distribution(tmp_path: Path) -> None:
    out = tmp_path / "range_spread.png"
    spec = {
        "type": "range",
        "title": "Season Win Total Projection Spread",
        "subtitle": "10,000 Monte Carlo sims",
        "units": "wins",
        "time_window": "As of Dec 9 (PT)",
        "x_label": "Projected Wins",
        "items": [
            {"label": "LAD", "p10": 88, "p25": 93, "median": 97, "p75": 101, "p90": 105},
            {"label": "CHC", "p10": 78, "p25": 83, "median": 88, "p75": 92, "p90": 96, "highlight": True},
            {"label": "MIL", "p10": 76, "p25": 81, "median": 85, "p75": 89, "p90": 93},
            {"label": "CIN", "low": 71, "mid": 79, "high": 87},
        ],
        "reference_lines": [
            {"x": 88, "label": "Wild Card cutoff", "style": "--"},
        ],
    }

    res = chart_render.render_chart(spec, out)
    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["chart_type"] == "range"
    _assert_valid_light_png(out)


def test_dark_theme_coerced_unconditionally_to_light(tmp_path: Path) -> None:
    out = tmp_path / "dark_rejected.png"
    spec = {
        "type": "hbar",
        "theme": "dark",
        "canvas_bg": "#000000",
        "dark_mode": True,
        "title": "Attempted Dark Chart",
        "labels": ["Alpha", "Beta", "Gamma"],
        "values": [10, 25, 18],
    }

    with pytest.warns(UserWarning, match="strict 'light' theme"):
        res = chart_render.render_chart(spec, out)

    assert res["ok"] is True
    assert res["theme"] == "light"
    assert res["theme_coerced"] is True
    assert res["corner_rgb_min"] > 240
    _assert_valid_light_png(out)


@pytest.mark.parametrize(
    "bad_spec,match",
    [
        ({}, "type"),
        ({"type": "pie_3d"}, "Unsupported chart type"),
        ({"type": "line", "series": []}, "non-empty"),
        ({"type": "line", "series": [{"x": [1, 2], "y": [1]}]}, "mismatched"),
        ({"type": "hbar", "labels": ["a"], "values": [1, 2]}, "mismatched"),
        ({"type": "grouped_bar", "categories": ["A"], "series": [{"values": [1, 2]}]}, "matching"),
        ({"type": "scatter", "x": [1, 2], "y": [1]}, "mismatched"),
        ({"type": "range", "items": [{"label": "X", "p10": 1, "p90": 5}]}, "median"),
    ],
)
def test_invalid_spec_raises_value_error(tmp_path: Path, bad_spec: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        chart_render.render_chart(bad_spec, tmp_path / "bad.png")


def test_cli_file_and_stdin_execution(tmp_path: Path) -> None:
    spec = {
        "type": "line",
        "title": "CLI Render Verification",
        "units": "count",
        "time_window": "Last 4h (PT)",
        "series": [{"label": "Requests", "x": [1, 2, 3, 4], "y": [12, 19, 15, 24]}],
    }
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    # 1. File input
    out_file = tmp_path / "cli_file.png"
    proc_file = subprocess.run(
        [
            sys.executable,
            "tools/chart_render.py",
            "--spec",
            str(spec_file),
            "--output",
            str(out_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_file.returncode == 0, proc_file.stderr
    payload_file = json.loads(proc_file.stdout)
    assert payload_file["ok"] is True
    assert payload_file["theme"] == "light"
    assert payload_file["chart_type"] == "line"
    _assert_valid_light_png(out_file)

    # 2. Stdin input ('-')
    out_stdin = tmp_path / "cli_stdin.png"
    proc_stdin = subprocess.run(
        [
            sys.executable,
            "tools/chart_render.py",
            "--spec",
            "-",
            "--output",
            str(out_stdin),
            "--json",
        ],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_stdin.returncode == 0, proc_stdin.stderr
    payload_stdin = json.loads(proc_stdin.stdout)
    assert payload_stdin["ok"] is True
    assert payload_stdin["theme"] == "light"
    _assert_valid_light_png(out_stdin)


def test_cli_deliver_flags_and_subprocess_invocation(tmp_path: Path) -> None:
    spec = {
        "type": "hbar",
        "title": "Delivery Test",
        "labels": ["A", "B", "C"],
        "values": [3, 5, 2],
    }
    spec_file = tmp_path / "deliver_spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    out_png = tmp_path / "deliver.png"

    # Missing --channel with --deliver returns exit code 2
    rc_missing = chart_render.main(
        ["--spec", str(spec_file), "--output", str(out_png), "--deliver", "--json"]
    )
    assert rc_missing == 2

    # Mock deliver_image.py subprocess invocation
    fake_proc = mock.Mock(
        returncode=0,
        stdout=json.dumps({"success": True, "channel": "zero-chat", "message_id": "12345"}),
        stderr="",
    )
    with mock.patch.object(chart_render.subprocess, "run", return_value=fake_proc) as mock_run:
        rc_ok = chart_render.main(
            [
                "--spec",
                str(spec_file),
                "--output",
                str(out_png),
                "--deliver",
                "--channel",
                "zero-chat",
                "--caption",
                "Chart caption",
                "--json",
            ]
        )
        assert rc_ok == 0
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert "--upload" in cmd
        assert "--channel" in cmd
        assert "zero-chat" in cmd
        assert "--caption" in cmd
        assert "Chart caption" in cmd
