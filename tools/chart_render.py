#!/usr/bin/env python3
"""
chart_render.py - Headless, Mobile-First, Strictly Light-Themed Chart Renderer.

Shared visualization renderer for Zero and Ivy using matplotlib (Agg backend)
and Pillow. Produces crisp, high-contrast light-themed PNGs tuned for Discord
mobile readability (~900-1050px wide at 2x DPI) without pinch-zooming.

Light-Theme Enforcement:
    All charts are unconditionally locked to the light theme (white #FFFFFF
    canvas and plot background, dark charcoal typography, subtle gray gridlines,
    and a colorblind-safe high-contrast palette). Any spec requesting a non-light
    theme (e.g. ``theme="dark"``) is coerced to ``"light"`` with a UserWarning,
    and any background override keys are ignored so dark charts can never be
    produced.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image

# ---------------------------------------------------------------------------
# Strict Light Theme & Colorblind-Safe High-Contrast Palette
# ---------------------------------------------------------------------------
CANVAS_BG = "#FFFFFF"
PLOT_BG = "#FFFFFF"
TEXT_PRIMARY = "#111827"
TEXT_SECONDARY = "#4B5563"
TEXT_MUTED = "#6B7280"
GRID_COLOR = "#E5E7EB"
SPINE_COLOR = "#D1D5DB"
NEUTRAL_BAR_COLOR = "#CBD5E1"

PALETTE = [
    "#1D4ED8",  # Cobalt Blue
    "#D95F02",  # Burnt Orange
    "#0D9488",  # Teal
    "#7C3AED",  # Violet
    "#D97706",  # Amber
    "#64748B",  # Slate
    "#DC2626",  # Crimson
]

DEFAULT_DPI = 200
DEFAULT_FIGSIZE = (5.0, 3.3)
MIN_CORNER_RGB = 240

CHART_TYPE_ALIASES = {
    "line": "line",
    "timeseries": "line",
    "time_series": "line",
    "hbar": "hbar",
    "bar": "bar",
    "grouped_bar": "grouped_bar",
    "scatter": "scatter",
    "range": "range",
    "distribution": "range",
}


# ---------------------------------------------------------------------------
# Formatting & Parsing Helpers
# ---------------------------------------------------------------------------
def _format_number(
    value: float,
    fmt: str | None = None,
    prefix: str = "",
    suffix: str = "",
) -> str:
    """Format a numeric value cleanly for direct chart data labels."""
    if fmt:
        try:
            return f"{prefix}{format(value, fmt)}{suffix}"
        except (ValueError, TypeError):
            pass

    abs_val = abs(value)
    if abs_val >= 1_000_000:
        text = f"{value / 1_000_000:.2f}M".rstrip("0").rstrip(".")
    elif abs_val >= 10_000:
        text = f"{value / 1_000:.1f}k".rstrip("0").rstrip(".")
    elif abs_val == 0:
        text = "0"
    elif float(value).is_integer():
        text = f"{int(value):,}"
    elif abs_val >= 100:
        text = f"{value:,.1f}"
    elif abs_val >= 1:
        text = f"{value:.2f}".rstrip("0").rstrip(".")
    else:
        text = f"{value:.3f}".rstrip("0").rstrip(".")
    return f"{prefix}{text}{suffix}"


def _try_parse_iso_dates(values: list[Any]) -> list[datetime] | None:
    """Parse a sequence of ISO date/datetime strings if all elements parse cleanly."""
    if not values or not all(isinstance(v, str) for v in values):
        return None
    parsed: list[datetime] = []
    for v in values:
        text = v.strip()
        if len(text) < 8:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed.append(datetime.fromisoformat(text))
        except ValueError:
            return None
    return parsed


def _is_numeric_sequence(values: list[Any]) -> bool:
    """Return True if all elements are int/float (excluding bool)."""
    return bool(values) and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in values
    )


def _normalize_chart_type(spec: dict[str, Any]) -> str:
    raw = spec.get("type") or spec.get("chart_type")
    if not raw or not isinstance(raw, str):
        raise ValueError("Chart spec must specify a string 'type' or 'chart_type'.")
    key = raw.strip().lower()
    if key not in CHART_TYPE_ALIASES:
        supported = ", ".join(sorted(set(CHART_TYPE_ALIASES.keys())))
        raise ValueError(f"Unsupported chart type '{raw}'. Supported types: {supported}")
    return CHART_TYPE_ALIASES[key]


def _enforce_light_theme(spec: dict[str, Any]) -> tuple[bool, list[str]]:
    """Enforce strict light theme; coerce non-light requests with a warning."""
    coerced = False
    warn_messages: list[str] = []

    raw_theme = spec.get("theme")
    if raw_theme is not None and str(raw_theme).strip().lower() != "light":
        msg = (
            f"Dark/custom theme '{raw_theme}' is not permitted; "
            "coercing unconditionally to strict 'light' theme."
        )
        warnings.warn(msg, UserWarning, stacklevel=3)
        warn_messages.append(msg)
        coerced = True

    for forbidden_key in ("canvas_bg", "plot_bg", "bg_color", "background", "dark_mode"):
        if spec.get(forbidden_key):
            val = str(spec[forbidden_key]).strip().lower()
            if forbidden_key == "dark_mode" or val not in ("#ffffff", "#fff", "white", "false"):
                msg = (
                    f"Ignoring '{forbidden_key}' override; "
                    "charts are locked to #FFFFFF light theme."
                )
                warnings.warn(msg, UserWarning, stacklevel=3)
                warn_messages.append(msg)
                coerced = True

    return coerced, warn_messages


def _build_subtitle(spec: dict[str, Any]) -> str:
    """Compose subtitle from explicit subtitle, units, and time_window fields."""
    parts: list[str] = []
    if spec.get("subtitle"):
        parts.append(str(spec["subtitle"]).strip())
    if spec.get("units"):
        units_str = str(spec["units"]).strip()
        if not any(units_str.lower() in p.lower() for p in parts):
            parts.append(f"Units: {units_str}")
    if spec.get("time_window"):
        tw_str = str(spec["time_window"]).strip()
        if not any(tw_str.lower() in p.lower() for p in parts):
            parts.append(tw_str)
    return "  •  ".join(p for p in parts if p)


def _compute_figsize(
    spec: dict[str, Any],
    chart_type: str,
    item_count: int = 0,
) -> tuple[float, float]:
    """Compute mobile-first figure size (inches at 200 DPI -> ~1000px wide)."""
    custom = spec.get("figsize")
    if (
        isinstance(custom, (list, tuple))
        and len(custom) == 2
        and all(isinstance(v, (int, float)) and v > 0 for v in custom)
    ):
        w = max(3.5, min(7.0, float(custom[0])))
        h = max(2.2, min(8.0, float(custom[1])))
        return (w, h)

    width, height = DEFAULT_FIGSIZE
    if chart_type in ("hbar", "range") and item_count >= 6:
        height = min(7.0, max(DEFAULT_FIGSIZE[1], 1.35 + 0.36 * item_count))
    return (width, height)


def _apply_light_rcparams() -> None:
    """Apply clean mobile-first light-theme typography defaults."""
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["DejaVu Sans", "Liberation Sans", "Arial", "sans-serif"],
            "figure.facecolor": CANVAS_BG,
            "axes.facecolor": PLOT_BG,
            "axes.edgecolor": SPINE_COLOR,
            "axes.labelcolor": TEXT_SECONDARY,
            "text.color": TEXT_PRIMARY,
            "xtick.color": TEXT_SECONDARY,
            "ytick.color": TEXT_SECONDARY,
            "grid.color": GRID_COLOR,
            "grid.linewidth": 0.7,
            "savefig.facecolor": CANVAS_BG,
            "savefig.edgecolor": CANVAS_BG,
        }
    )


def _style_axes(ax: plt.Axes, grid_axis: str = "y") -> None:
    """Apply standard light-theme spine, grid, and tick styling."""
    ax.set_facecolor(PLOT_BG)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(SPINE_COLOR)
    ax.spines["left"].set_linewidth(0.8)
    ax.spines["bottom"].set_color(SPINE_COLOR)
    ax.spines["bottom"].set_linewidth(0.8)

    ax.set_axisbelow(True)
    if grid_axis in ("x", "y", "both"):
        ax.grid(True, axis=grid_axis, color=GRID_COLOR, linewidth=0.7, linestyle="-")
    else:
        ax.grid(False)

    ax.tick_params(axis="both", which="major", labelsize=8.5, colors=TEXT_SECONDARY, length=3)


def _draw_reference_lines(
    ax: plt.Axes,
    ref_lines: list[dict[str, Any]] | None,
    default_orientation: str = "horizontal",
) -> None:
    """Draw horizontal or vertical reference lines with clean inline labels."""
    if not ref_lines:
        return

    for ref in ref_lines:
        if not isinstance(ref, dict):
            continue
        style = str(ref.get("style", "--"))
        color = str(ref.get("color", TEXT_MUTED))
        label = ref.get("label")

        is_vertical = (
            ("x" in ref and "y" not in ref)
            or (default_orientation == "vertical" and "y" not in ref)
        )
        if is_vertical:
            val = ref.get("x", ref.get("value"))
            if val is None:
                continue
            ax.axvline(val, color=color, linestyle=style, linewidth=1.0, zorder=2)
            if label:
                ax.annotate(
                    str(label),
                    xy=(val, 0.98),
                    xycoords=("data", "axes fraction"),
                    xytext=(4, -2),
                    textcoords="offset points",
                    fontsize=7.5,
                    color=color,
                    ha="left",
                    va="top",
                    bbox={"boxstyle": "round,pad=0.15", "fc": CANVAS_BG, "ec": "none", "alpha": 0.85},
                )
        else:
            val = ref.get("y", ref.get("value"))
            if val is None:
                continue
            ax.axhline(val, color=color, linestyle=style, linewidth=1.0, zorder=2)
            if label:
                ax.annotate(
                    str(label),
                    xy=(0.99, val),
                    xycoords=("axes fraction", "data"),
                    xytext=(-2, 3),
                    textcoords="offset points",
                    fontsize=7.5,
                    color=color,
                    ha="right",
                    va="bottom",
                    bbox={"boxstyle": "round,pad=0.15", "fc": CANVAS_BG, "ec": "none", "alpha": 0.85},
                )


def _add_titles_and_source(
    fig: plt.Figure,
    ax: plt.Axes,
    spec: dict[str, Any],
    has_top_legend: bool = False,
) -> None:
    """Render bold title, explicit subtitle (units/PT window), axis labels, and source note."""
    title = str(spec.get("title", "")).strip()
    subtitle = _build_subtitle(spec)

    if spec.get("x_label"):
        ax.set_xlabel(str(spec["x_label"]), fontsize=9.0, color=TEXT_SECONDARY, labelpad=6)
    if spec.get("y_label"):
        ax.set_ylabel(str(spec["y_label"]), fontsize=9.0, color=TEXT_SECONDARY, labelpad=6)

    # Reserve vertical space for title + subtitle (+ optional top legend)
    title_y = 1.13 if (subtitle and has_top_legend) else (1.09 if (subtitle or has_top_legend) else 1.04)
    subtitle_y = 1.07 if has_top_legend else 1.02

    if title:
        ax.text(
            0.0,
            title_y,
            title,
            transform=ax.transAxes,
            fontsize=11.5,
            fontweight="bold",
            color=TEXT_PRIMARY,
            ha="left",
            va="bottom",
        )
    if subtitle:
        ax.text(
            0.0,
            subtitle_y,
            subtitle,
            transform=ax.transAxes,
            fontsize=8.2,
            color=TEXT_SECONDARY,
            ha="left",
            va="bottom",
        )

    source = spec.get("source")
    if source:
        fig.text(
            0.01,
            -0.02,
            str(source).strip(),
            fontsize=7.2,
            color=TEXT_MUTED,
            ha="left",
            va="top",
        )


# ---------------------------------------------------------------------------
# Chart Type Renderers
# ---------------------------------------------------------------------------
def _render_line(fig: plt.Figure, ax: plt.Axes, spec: dict[str, Any]) -> bool:
    """Render line / timeseries chart with optional bands, regime annotations, and direct labels."""
    raw_series = spec.get("series")
    if raw_series is None:
        if "x" in spec and "y" in spec:
            raw_series = [{"label": spec.get("series_label", ""), "x": spec["x"], "y": spec["y"]}]
        else:
            raise ValueError("Line chart requires 'series' (list of {x, y, ...}) or top-level 'x' and 'y'.")

    if not isinstance(raw_series, list) or len(raw_series) == 0:
        raise ValueError("Line chart 'series' must be a non-empty list.")

    shared_x = spec.get("x")
    normalized_series: list[dict[str, Any]] = []
    for idx, s in enumerate(raw_series):
        if not isinstance(s, dict):
            raise TypeError(f"Series at index {idx} must be a dict.")
        xs = s.get("x", shared_x)
        ys = s.get("y")
        if not isinstance(xs, list) or not isinstance(ys, list) or len(xs) == 0:
            raise ValueError(f"Series at index {idx} must have non-empty 'x' and 'y' lists.")
        if len(xs) != len(ys):
            raise ValueError(
                f"Series at index {idx} has mismatched lengths: len(x)={len(xs)} != len(y)={len(ys)}."
            )
        normalized_series.append(
            {
                "label": str(s.get("label") or s.get("name") or f"Series {idx + 1}"),
                "x": xs,
                "y": [float(v) for v in ys],
                "color": str(s.get("color") or PALETTE[idx % len(PALETTE)]),
                "linewidth": float(s.get("linewidth", 2.0)),
                "linestyle": str(s.get("linestyle", "-")),
                "marker": s.get("marker"),
                "band_low": s.get("band_low"),
                "band_high": s.get("band_high"),
            }
        )

    # Determine x-axis coordinate mode (date, numeric, or categorical)
    first_x = normalized_series[0]["x"]
    parsed_dates = _try_parse_iso_dates(first_x)
    x_mode = "date" if parsed_dates is not None else ("numeric" if _is_numeric_sequence(first_x) else "category")
    cat_index: dict[str, int] = {}
    if x_mode == "category":
        cat_labels = [str(v) for v in first_x]
        cat_index = {lbl: i for i, lbl in enumerate(cat_labels)}

    def _map_x(x_vals: list[Any]) -> list[Any]:
        if x_mode == "date":
            dt = _try_parse_iso_dates(x_vals)
            if dt is None:
                raise ValueError("All series must share ISO date x-values when using date mode.")
            return dt
        if x_mode == "numeric":
            return [float(v) for v in x_vals]
        return [cat_index.get(str(v), i) for i, v in enumerate(x_vals)]

    plotted_ends: list[tuple[Any, float, str, str]] = []
    all_y_vals: list[float] = []

    for s in normalized_series:
        mx = _map_x(s["x"])
        ys = s["y"]
        all_y_vals.extend(ys)
        marker = s["marker"]
        if marker is None and len(ys) <= 12:
            marker = "o"
        ax.plot(
            mx,
            ys,
            color=s["color"],
            linewidth=s["linewidth"],
            linestyle=s["linestyle"],
            marker=marker,
            markersize=3.8 if marker else 0,
            label=s["label"],
            zorder=3,
        )
        if s["band_low"] is not None and s["band_high"] is not None:
            bl = [float(v) for v in s["band_low"]]
            bh = [float(v) for v in s["band_high"]]
            if len(bl) == len(mx) and len(bh) == len(mx):
                ax.fill_between(mx, bl, bh, color=s["color"], alpha=0.15, linewidth=0, zorder=1)
                all_y_vals.extend(bl)
                all_y_vals.extend(bh)

        plotted_ends.append((mx[-1], ys[-1], s["label"], s["color"]))

    if x_mode == "date":
        locator = mdates.AutoDateLocator(minticks=3, maxticks=6)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    elif x_mode == "category":
        cat_labels = [str(v) for v in first_x]
        ax.set_xticks(range(len(cat_labels)))
        ax.set_xticklabels(cat_labels)
        if len(cat_labels) > 7 or max(len(lbl) for lbl in cat_labels) > 8:
            ax.tick_params(axis="x", labelrotation=25)

    # Vertical regime-shift annotations
    annotations = spec.get("annotations") or []
    for ann in annotations:
        if not isinstance(ann, dict) or "x" not in ann:
            continue
        raw_ax_x = ann["x"]
        if x_mode == "date":
            dt = _try_parse_iso_dates([str(raw_ax_x)])
            ann_x = dt[0] if dt else raw_ax_x
        elif x_mode == "category":
            ann_x = cat_index.get(str(raw_ax_x), raw_ax_x)
        else:
            ann_x = float(raw_ax_x)

        ann_color = str(ann.get("color") or TEXT_MUTED)
        ax.axvline(ann_x, color=ann_color, linestyle="--", linewidth=1.1, zorder=2)
        if ann.get("label"):
            ax.annotate(
                str(ann["label"]),
                xy=(ann_x, 0.97),
                xycoords=("data", "axes fraction"),
                xytext=(4, -2),
                textcoords="offset points",
                fontsize=7.5,
                fontweight="medium",
                color=ann_color,
                ha="left",
                va="top",
                bbox={"boxstyle": "round,pad=0.18", "fc": CANVAS_BG, "ec": GRID_COLOR, "lw": 0.6, "alpha": 0.92},
                zorder=5,
            )

    _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="horizontal")
    _style_axes(ax, grid_axis="y")

    # Decide direct end-of-line labels vs compact top legend
    y_min = min(all_y_vals)
    y_max = max(all_y_vals)
    y_span = max(y_max - y_min, 1e-9)

    force_legend = spec.get("legend") == "top"
    use_direct_labels = (not force_legend) and (1 <= len(normalized_series) <= 4)

    if use_direct_labels and len(normalized_series) > 1:
        end_ys = sorted(item[1] for item in plotted_ends)
        min_gap = min(end_ys[i + 1] - end_ys[i] for i in range(len(end_ys) - 1))
        if min_gap < 0.06 * y_span:
            use_direct_labels = False

    has_top_legend = False
    if use_direct_labels:
        # Only label if series actually have non-empty names
        labeled = [item for item in plotted_ends if item[2].strip()]
        if labeled:
            x0, x1 = ax.get_xlim()
            ax.set_xlim(x0, x1 + (x1 - x0) * 0.16)
            for end_x, end_y, lbl, col in labeled:
                ax.annotate(
                    lbl,
                    xy=(end_x, end_y),
                    xytext=(5, 0),
                    textcoords="offset points",
                    fontsize=8.0,
                    fontweight="semibold",
                    color=col,
                    va="center",
                    ha="left",
                )
    elif len(normalized_series) > 1:
        ax.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.00),
            ncol=min(len(normalized_series), 3),
            frameon=False,
            fontsize=8.0,
            handlelength=1.4,
            columnspacing=1.0,
        )
        has_top_legend = True

    return has_top_legend


def _extract_bar_items(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize bar/hbar input from either 'items' or parallel 'labels'/'values'."""
    highlight_set: set[str] = set()
    highlight_colors: dict[str, str] = {}
    raw_hl = spec.get("highlight")
    if isinstance(raw_hl, list):
        highlight_set = {str(h) for h in raw_hl}
    elif isinstance(raw_hl, dict):
        highlight_colors = {str(k): str(v) for k, v in raw_hl.items()}
        highlight_set = set(highlight_colors.keys())
    elif isinstance(raw_hl, str):
        highlight_set = {raw_hl}

    items: list[dict[str, Any]] = []
    if "items" in spec:
        raw_items = spec["items"]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("Bar chart 'items' must be a non-empty list.")
        for idx, it in enumerate(raw_items):
            if not isinstance(it, dict) or "value" not in it:
                raise ValueError(f"Bar item at index {idx} must be a dict containing 'value'.")
            label = str(it.get("label") or it.get("name") or f"Item {idx + 1}")
            is_hl = bool(it.get("highlight")) or (label in highlight_set)
            items.append(
                {
                    "label": label,
                    "value": float(it["value"]),
                    "err": float(it["err"]) if it.get("err") is not None else None,
                    "color": it.get("color") or highlight_colors.get(label),
                    "highlight": is_hl,
                }
            )
    else:
        labels = spec.get("labels") or spec.get("categories")
        values = spec.get("values")
        if not isinstance(labels, list) or not isinstance(values, list) or not labels:
            raise ValueError("Bar chart requires 'items' or non-empty 'labels' and 'values'.")
        if len(labels) != len(values):
            raise ValueError(
                f"Bar chart mismatched lengths: len(labels)={len(labels)} != len(values)={len(values)}."
            )
        errs = spec.get("err") or spec.get("errors") or [None] * len(labels)
        colors = spec.get("colors") or [None] * len(labels)
        for idx, (lbl, val) in enumerate(zip(labels, values)):
            lbl_s = str(lbl)
            err_val = errs[idx] if idx < len(errs) else None
            col_val = colors[idx] if idx < len(colors) else None
            items.append(
                {
                    "label": lbl_s,
                    "value": float(val),
                    "err": float(err_val) if err_val is not None else None,
                    "color": col_val or highlight_colors.get(lbl_s),
                    "highlight": lbl_s in highlight_set,
                }
            )

    any_highlight = any(it["highlight"] for it in items)
    for idx, it in enumerate(items):
        if it["color"]:
            continue
        if any_highlight:
            it["color"] = PALETTE[0] if it["highlight"] else NEUTRAL_BAR_COLOR
        else:
            it["color"] = PALETTE[0]
    return items


def _render_bar(fig: plt.Figure, ax: plt.Axes, spec: dict[str, Any], horizontal: bool) -> bool:
    """Render horizontal (hbar) or vertical (bar) chart with direct value labels."""
    items = _extract_bar_items(spec)
    labels = [it["label"] for it in items]
    values = [it["value"] for it in items]
    colors = [it["color"] for it in items]
    has_err = any(it["err"] is not None for it in items)
    errs = [it["err"] if it["err"] is not None else 0.0 for it in items] if has_err else None

    fmt = spec.get("value_format")
    prefix = str(spec.get("value_prefix", ""))
    suffix = str(spec.get("value_suffix", ""))

    positions = np.arange(len(items))
    err_kw = {"ecolor": TEXT_SECONDARY, "elinewidth": 1.1, "capsize": 3}

    if horizontal:
        ax.barh(
            positions,
            values,
            height=0.62,
            color=colors,
            xerr=errs,
            error_kw=err_kw if has_err else None,
            zorder=3,
        )
        ax.set_yticks(positions)
        ax.set_yticklabels(labels)
        ax.invert_yaxis()

        max_extent = max(
            abs(v) + (errs[i] if errs else 0.0) for i, v in enumerate(values)
        )
        span = max(max_extent, 1e-9)
        x_lo, x_hi = ax.get_xlim()
        ax.set_xlim(x_lo, x_hi + span * 0.18)

        for i, val in enumerate(values):
            offset_val = val + (errs[i] if (errs and val >= 0) else 0.0)
            ha = "left" if val >= 0 else "right"
            dx = 4 if val >= 0 else -4
            ax.annotate(
                _format_number(val, fmt, prefix, suffix),
                xy=(offset_val, i),
                xytext=(dx, 0),
                textcoords="offset points",
                fontsize=8.0,
                fontweight="semibold",
                color=TEXT_PRIMARY,
                ha=ha,
                va="center",
            )
        _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="vertical")
        _style_axes(ax, grid_axis="x")
    else:
        ax.bar(
            positions,
            values,
            width=0.58,
            color=colors,
            yerr=errs,
            error_kw=err_kw if has_err else None,
            zorder=3,
        )
        ax.set_xticks(positions)
        ax.set_xticklabels(labels)
        if len(labels) > 6 or max(len(lbl) for lbl in labels) > 10:
            ax.tick_params(axis="x", labelrotation=20)

        max_extent = max(
            abs(v) + (errs[i] if errs else 0.0) for i, v in enumerate(values)
        )
        span = max(max_extent, 1e-9)
        y_lo, y_hi = ax.get_ylim()
        ax.set_ylim(y_lo, y_hi + span * 0.15)

        for i, val in enumerate(values):
            offset_val = val + (errs[i] if (errs and val >= 0) else 0.0)
            va = "bottom" if val >= 0 else "top"
            dy = 3 if val >= 0 else -3
            ax.annotate(
                _format_number(val, fmt, prefix, suffix),
                xy=(i, offset_val),
                xytext=(0, dy),
                textcoords="offset points",
                fontsize=8.0,
                fontweight="semibold",
                color=TEXT_PRIMARY,
                ha="center",
                va=va,
            )
        _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="horizontal")
        _style_axes(ax, grid_axis="y")

    return False


def _render_grouped_bar(fig: plt.Figure, ax: plt.Axes, spec: dict[str, Any]) -> bool:
    """Render grouped multi-series bar comparison across categories."""
    categories = spec.get("categories") or spec.get("labels") or spec.get("x")
    raw_series = spec.get("series")
    if not isinstance(categories, list) or not categories:
        raise ValueError("Grouped bar chart requires a non-empty 'categories' list.")
    if not isinstance(raw_series, list) or not raw_series:
        raise ValueError("Grouped bar chart requires a non-empty 'series' list.")

    n_cats = len(categories)
    n_series = len(raw_series)
    group_width = 0.78
    bar_width = group_width / n_series
    x_pos = np.arange(n_cats)

    fmt = spec.get("value_format")
    prefix = str(spec.get("value_prefix", ""))
    suffix = str(spec.get("value_suffix", ""))
    show_labels = (n_cats * n_series) <= 20

    max_val = 0.0
    for s_idx, s in enumerate(raw_series):
        if not isinstance(s, dict):
            raise TypeError(f"Grouped bar series {s_idx} must be a dict.")
        vals = s.get("values") if "values" in s else s.get("y")
        if not isinstance(vals, list) or len(vals) != n_cats:
            raise ValueError(
                f"Grouped bar series {s_idx} must have 'values' matching len(categories)={n_cats}."
            )
        fvals = [float(v) for v in vals]
        max_val = max(max_val, max((abs(v) for v in fvals), default=0.0))
        color = str(s.get("color") or PALETTE[s_idx % len(PALETTE)])
        label = str(s.get("label") or s.get("name") or f"Series {s_idx + 1}")
        offsets = x_pos - (group_width / 2) + (s_idx + 0.5) * bar_width
        errs = s.get("err")
        ax.bar(
            offsets,
            fvals,
            width=bar_width * 0.92,
            color=color,
            label=label,
            yerr=errs,
            error_kw={"ecolor": TEXT_SECONDARY, "elinewidth": 0.9, "capsize": 2} if errs else None,
            zorder=3,
        )
        if show_labels:
            for xi, v in zip(offsets, fvals):
                ax.annotate(
                    _format_number(v, fmt, prefix, suffix),
                    xy=(xi, v),
                    xytext=(0, 3 if v >= 0 else -3),
                    textcoords="offset points",
                    fontsize=7.2,
                    fontweight="semibold",
                    color=TEXT_PRIMARY,
                    ha="center",
                    va="bottom" if v >= 0 else "top",
                )

    ax.set_xticks(x_pos)
    ax.set_xticklabels([str(c) for c in categories])
    if n_cats > 6 or max(len(str(c)) for c in categories) > 10:
        ax.tick_params(axis="x", labelrotation=20)

    y_lo, y_hi = ax.get_ylim()
    ax.set_ylim(y_lo, y_hi + max(max_val, 1e-9) * 0.14)

    _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="horizontal")
    _style_axes(ax, grid_axis="y")

    ax.legend(
        loc="lower left",
        bbox_to_anchor=(0.0, 1.00),
        ncol=min(n_series, 4),
        frameon=False,
        fontsize=8.0,
        handlelength=1.2,
        columnspacing=1.0,
    )
    return True


def _render_scatter(fig: plt.Figure, ax: plt.Axes, spec: dict[str, Any]) -> bool:
    """Render 2D scatter / calibration plot with optional labels, identity line, and trendline."""
    all_x: list[float] = []
    all_y: list[float] = []
    has_top_legend = False

    if "series" in spec:
        raw_series = spec["series"]
        if not isinstance(raw_series, list) or not raw_series:
            raise ValueError("Scatter 'series' must be a non-empty list.")
        for idx, s in enumerate(raw_series):
            xs = [float(v) for v in s.get("x", [])]
            ys = [float(v) for v in s.get("y", [])]
            if not xs or len(xs) != len(ys):
                raise ValueError(f"Scatter series {idx} requires non-empty matching 'x' and 'y'.")
            col = str(s.get("color") or PALETTE[idx % len(PALETTE)])
            lbl = str(s.get("label") or s.get("name") or f"Group {idx + 1}")
            sizes = s.get("sizes", 44)
            ax.scatter(xs, ys, s=sizes, color=col, edgecolors=CANVAS_BG, linewidths=0.7, label=lbl, zorder=4)
            all_x.extend(xs)
            all_y.extend(ys)
            pt_labels = s.get("labels") or []
            for px, py, pl in zip(xs, ys, pt_labels):
                if pl:
                    ax.annotate(
                        str(pl),
                        xy=(px, py),
                        xytext=(5, 4),
                        textcoords="offset points",
                        fontsize=7.5,
                        color=TEXT_PRIMARY,
                    )
        if len(raw_series) > 1:
            ax.legend(
                loc="lower left",
                bbox_to_anchor=(0.0, 1.00),
                ncol=min(len(raw_series), 4),
                frameon=False,
                fontsize=8.0,
            )
            has_top_legend = True
    elif "points" in spec:
        pts = spec["points"]
        if not isinstance(pts, list) or not pts:
            raise ValueError("Scatter 'points' must be a non-empty list.")
        for idx, pt in enumerate(pts):
            if not isinstance(pt, dict) or "x" not in pt or "y" not in pt:
                raise ValueError(f"Scatter point {idx} must contain 'x' and 'y'.")
            px = float(pt["x"])
            py = float(pt["y"])
            col = str(pt.get("color") or PALETTE[0])
            sz = float(pt.get("size", 46))
            ax.scatter([px], [py], s=sz, color=col, edgecolors=CANVAS_BG, linewidths=0.7, zorder=4)
            all_x.append(px)
            all_y.append(py)
            if pt.get("label"):
                ax.annotate(
                    str(pt["label"]),
                    xy=(px, py),
                    xytext=(5, 4),
                    textcoords="offset points",
                    fontsize=7.5,
                    color=TEXT_PRIMARY,
                )
    else:
        raw_x = spec.get("x")
        raw_y = spec.get("y")
        if not isinstance(raw_x, list) or not isinstance(raw_y, list) or not raw_x:
            raise ValueError("Scatter chart requires 'points', 'series', or non-empty 'x' and 'y'.")
        if len(raw_x) != len(raw_y):
            raise ValueError(
                f"Scatter chart mismatched lengths: len(x)={len(raw_x)} != len(y)={len(raw_y)}."
            )
        all_x = [float(v) for v in raw_x]
        all_y = [float(v) for v in raw_y]
        colors = spec.get("colors") or PALETTE[0]
        sizes = spec.get("sizes") or 46
        ax.scatter(all_x, all_y, s=sizes, color=colors, edgecolors=CANVAS_BG, linewidths=0.7, zorder=4)
        for px, py, pl in zip(all_x, all_y, spec.get("labels") or []):
            if pl:
                ax.annotate(
                    str(pl),
                    xy=(px, py),
                    xytext=(5, 4),
                    textcoords="offset points",
                    fontsize=7.5,
                    color=TEXT_PRIMARY,
                )

    if spec.get("identity_line") and all_x and all_y:
        lo = min(min(all_x), min(all_y))
        hi = max(max(all_x), max(all_y))
        pad = max((hi - lo) * 0.05, 1e-6)
        ax.plot(
            [lo - pad, hi + pad],
            [lo - pad, hi + pad],
            color=TEXT_MUTED,
            linestyle="--",
            linewidth=1.1,
            zorder=2,
        )
        ax.annotate(
            "y = x",
            xy=(hi, hi),
            xytext=(-6, -12),
            textcoords="offset points",
            fontsize=7.5,
            color=TEXT_MUTED,
            ha="right",
        )

    if spec.get("trendline") and len(all_x) >= 2 and len(set(all_x)) >= 2:
        x_arr = np.asarray(all_x, dtype=float)
        y_arr = np.asarray(all_y, dtype=float)
        slope, intercept = np.polyfit(x_arr, y_arr, 1)
        xs_line = np.linspace(float(x_arr.min()), float(x_arr.max()), 50)
        ys_line = slope * xs_line + intercept
        ax.plot(xs_line, ys_line, color=PALETTE[1], linestyle="--", linewidth=1.3, zorder=3)

        # Compute R^2 for subtle calibration readout
        y_pred = slope * x_arr + intercept
        ss_res = float(np.sum((y_arr - y_pred) ** 2))
        ss_tot = float(np.sum((y_arr - np.mean(y_arr)) ** 2))
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 1.0
        ax.annotate(
            f"Trend (R²={r2:.2f})",
            xy=(xs_line[-1], ys_line[-1]),
            xytext=(-4, 5),
            textcoords="offset points",
            fontsize=7.5,
            color=PALETTE[1],
            ha="right",
            bbox={"boxstyle": "round,pad=0.15", "fc": CANVAS_BG, "ec": "none", "alpha": 0.85},
        )

    _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="horizontal")
    _style_axes(ax, grid_axis="both")
    return has_top_legend


def _render_range(fig: plt.Figure, ax: plt.Axes, spec: dict[str, Any]) -> bool:
    """Render horizontal interval/spread plot (p10/p25/median/p75/p90 or low/mid/high)."""
    raw_items = spec.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("Range/distribution chart requires a non-empty 'items' list.")

    fmt = spec.get("value_format")
    prefix = str(spec.get("value_prefix", ""))
    suffix = str(spec.get("value_suffix", ""))

    labels: list[str] = []
    all_vals: list[float] = []
    has_iqr = False

    for idx, it in enumerate(raw_items):
        if not isinstance(it, dict):
            raise TypeError(f"Range item {idx} must be a dict.")
        lbl = str(it.get("label") or it.get("name") or f"Item {idx + 1}")
        low = it.get("p10", it.get("low"))
        high = it.get("p90", it.get("high"))
        q1 = it.get("p25", it.get("q1"))
        q3 = it.get("p75", it.get("q3"))
        mid = it.get("median", it.get("mid"))

        if mid is None:
            raise ValueError(f"Range item {idx} ('{lbl}') must specify 'median' or 'mid'.")
        mid_f = float(mid)
        low_f = float(low) if low is not None else (float(q1) if q1 is not None else mid_f)
        high_f = float(high) if high is not None else (float(q3) if q3 is not None else mid_f)

        color = str(it.get("color") or PALETTE[0])
        if it.get("highlight"):
            color = str(it.get("color") or PALETTE[1])

        # Outer whisker (p10 - p90 / low - high)
        ax.hlines(idx, low_f, high_f, color=color, linewidth=2.0, alpha=0.45, zorder=2)
        ax.plot([low_f, high_f], [idx, idx], "|", color=color, markersize=6, markeredgewidth=1.4, alpha=0.65, zorder=2)

        # Inner IQR (p25 - p75 / q1 - q3)
        if q1 is not None and q3 is not None:
            has_iqr = True
            q1_f, q3_f = float(q1), float(q3)
            ax.hlines(idx, q1_f, q3_f, color=color, linewidth=8.0, alpha=0.85, zorder=3)
            all_vals.extend([q1_f, q3_f])

        # Median dot
        ax.scatter(
            [mid_f],
            [idx],
            s=46,
            color=TEXT_PRIMARY,
            edgecolors=CANVAS_BG,
            linewidths=1.2,
            zorder=4,
        )

        # Direct median label placed cleanly above median dot
        ax.annotate(
            _format_number(mid_f, fmt, prefix, suffix),
            xy=(mid_f, idx),
            xytext=(0, 7),
            textcoords="offset points",
            fontsize=7.8,
            fontweight="semibold",
            color=TEXT_PRIMARY,
            ha="center",
            va="bottom",
        )

        labels.append(lbl)
        all_vals.extend([low_f, mid_f, high_f])

    ax.set_yticks(np.arange(len(labels)))
    ax.set_yticklabels(labels)
    ax.invert_yaxis()
    ax.set_ylim(len(labels) - 0.35, -0.75)

    span = max(max(all_vals) - min(all_vals), 1e-9)
    x_lo, x_hi = ax.get_xlim()
    ax.set_xlim(x_lo - span * 0.04, x_hi + span * 0.06)

    _draw_reference_lines(ax, spec.get("reference_lines"), default_orientation="vertical")
    _style_axes(ax, grid_axis="x")

    # Compact legend key for spread anatomy
    handles = [
        plt.Line2D([0], [0], color=PALETTE[0], lw=2.0, alpha=0.5, label="p10–p90" if has_iqr else "Range"),
    ]
    if has_iqr:
        handles.append(plt.Line2D([0], [0], color=PALETTE[0], lw=6.5, alpha=0.85, label="p25–p75"))
    handles.append(
        plt.Line2D(
            [0],
            [0],
            marker="o",
            color="none",
            markerfacecolor=TEXT_PRIMARY,
            markeredgecolor=CANVAS_BG,
            markersize=6.5,
            label="Median",
        )
    )
    ax.legend(
        handles=handles,
        loc="lower left",
        bbox_to_anchor=(0.0, 1.00),
        ncol=len(handles),
        frameon=False,
        fontsize=7.8,
        handlelength=1.4,
        columnspacing=1.0,
    )
    return True


# ---------------------------------------------------------------------------
# Verification & Core Public Entrypoint
# ---------------------------------------------------------------------------
def verify_rendered_png(png_path: str | Path) -> dict[str, Any]:
    """Verify rendered PNG via Pillow: non-empty, valid dimensions, white light-theme corners."""
    p = Path(png_path).resolve()
    if not p.exists() or not p.is_file():
        raise RuntimeError(f"Rendered chart file does not exist: {p}")
    size_bytes = p.stat().st_size
    if size_bytes == 0:
        raise RuntimeError(f"Rendered chart file is empty: {p}")

    with Image.open(p) as img:
        img.load()
        width, height = img.size
        img_format = img.format
        if width <= 0 or height <= 0:
            raise RuntimeError(f"Invalid rendered chart dimensions: {width}x{height}")

        rgb = img.convert("RGB")
        corners = [
            rgb.getpixel((0, 0)),
            rgb.getpixel((width - 1, 0)),
            rgb.getpixel((0, height - 1)),
            rgb.getpixel((width - 1, height - 1)),
        ]
        corner_rgb_min = min(min(px) for px in corners)

    return {
        "path": str(p),
        "format": img_format,
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "corner_rgb_min": int(corner_rgb_min),
    }


def render_chart(spec: dict[str, Any], output_path: str | Path) -> dict[str, Any]:
    """
    Render a strictly light-themed, mobile-first chart PNG from a JSON spec.

    Args:
        spec: Chart specification dictionary containing 'type'/'chart_type' and data.
        output_path: Destination PNG path (parent directories created automatically).

    Returns:
        Structured metadata dict with keys: ok, path, width, height, size_bytes,
        theme ('light'), chart_type, theme_coerced, corner_rgb_min.
    """
    if not isinstance(spec, dict):
        raise TypeError("Chart spec must be a JSON object (dict).")

    chart_type = _normalize_chart_type(spec)
    theme_coerced, warn_messages = _enforce_light_theme(spec)

    # Estimate item count for vertical auto-scaling on horizontal charts
    item_count = 0
    if chart_type in ("hbar", "range"):
        if isinstance(spec.get("items"), list):
            item_count = len(spec["items"])
        elif isinstance(spec.get("labels"), list):
            item_count = len(spec["labels"])
        elif isinstance(spec.get("categories"), list):
            item_count = len(spec["categories"])

    dpi = int(spec.get("dpi", DEFAULT_DPI))
    if dpi < 100 or dpi > 400:
        raise ValueError(f"DPI must be between 100 and 400, got {dpi}.")
    figsize = _compute_figsize(spec, chart_type, item_count=item_count)

    _apply_light_rcparams()

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    fig, ax = plt.subplots(figsize=figsize, dpi=dpi)
    try:
        fig.patch.set_facecolor(CANVAS_BG)
        ax.set_facecolor(PLOT_BG)

        if chart_type == "line":
            has_top_legend = _render_line(fig, ax, spec)
        elif chart_type == "hbar":
            has_top_legend = _render_bar(fig, ax, spec, horizontal=True)
        elif chart_type == "bar":
            has_top_legend = _render_bar(fig, ax, spec, horizontal=False)
        elif chart_type == "grouped_bar":
            has_top_legend = _render_grouped_bar(fig, ax, spec)
        elif chart_type == "scatter":
            has_top_legend = _render_scatter(fig, ax, spec)
        elif chart_type == "range":
            has_top_legend = _render_range(fig, ax, spec)
        else:  # pragma: no cover - guarded by _normalize_chart_type
            raise ValueError(f"Unsupported chart type: {chart_type}")

        _add_titles_and_source(fig, ax, spec, has_top_legend=has_top_legend)

        fig.savefig(
            out_path,
            format="png",
            dpi=dpi,
            facecolor=CANVAS_BG,
            edgecolor=CANVAS_BG,
            bbox_inches="tight",
            pad_inches=0.18,
        )
    finally:
        plt.close(fig)

    verified = verify_rendered_png(out_path)
    if verified["corner_rgb_min"] < MIN_CORNER_RGB:
        raise RuntimeError(
            f"Light-theme invariant violated: corner pixel RGB min={verified['corner_rgb_min']} < {MIN_CORNER_RGB}"
        )

    result: dict[str, Any] = {
        "ok": True,
        "path": verified["path"],
        "width": verified["width"],
        "height": verified["height"],
        "size_bytes": verified["size_bytes"],
        "theme": "light",
        "chart_type": chart_type,
        "theme_coerced": theme_coerced,
        "corner_rgb_min": verified["corner_rgb_min"],
    }
    if warn_messages:
        result["warnings"] = warn_messages
    return result


# ---------------------------------------------------------------------------
# Discord Delivery Integration
# ---------------------------------------------------------------------------
def _find_deliver_script() -> Path:
    """Locate deliver_image.py across Zero and Ivy workspaces."""
    candidates = [
        Path(__file__).resolve().parent / "deliver_image.py",
        Path("/workspace/tools/deliver_image.py"),
        Path("/opt/zero/workspace/tools/deliver_image.py"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "Could not locate deliver_image.py in tools/, /workspace/tools/, or /opt/zero/workspace/tools/."
    )


def deliver_chart(
    image_path: str | Path,
    channel: str,
    caption: str | None = None,
) -> dict[str, Any]:
    """Shell out to deliver_image.py to upload a rendered chart PNG to Discord."""
    script = _find_deliver_script()
    cmd = [
        sys.executable,
        str(script),
        "--upload",
        str(Path(image_path).resolve()),
        "--channel",
        str(channel),
        "--json",
    ]
    if caption:
        cmd.extend(["--caption", caption])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()

    parsed: dict[str, Any] = {}
    if stdout:
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            parsed = {"raw_stdout": stdout}

    if proc.returncode != 0:
        return {
            "success": False,
            "returncode": proc.returncode,
            "error": parsed.get("error") or stderr or stdout or "deliver_image.py failed",
        }
    return parsed if parsed else {"success": True}


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def _load_spec(spec_arg: str) -> dict[str, Any]:
    """Load JSON chart spec from a file path or '-' (stdin)."""
    if spec_arg == "-":
        raw_text = sys.stdin.read()
    else:
        p = Path(spec_arg)
        if not p.is_file():
            raise FileNotFoundError(f"Spec file not found: {p}")
        raw_text = p.read_text(encoding="utf-8")

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in chart spec: {exc}") from exc

    if not isinstance(data, dict):
        raise TypeError("Chart spec JSON root must be an object.")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render strictly light-themed, mobile-first charts as PNGs for Discord.",
    )
    parser.add_argument(
        "--spec",
        required=True,
        help="Path to JSON chart specification file, or '-' to read from stdin.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output PNG file path.",
    )
    parser.add_argument(
        "--deliver",
        action="store_true",
        help="Deliver the rendered PNG to Discord via deliver_image.py.",
    )
    parser.add_argument(
        "--channel",
        help="Target Discord channel name or ID (required with --deliver).",
    )
    parser.add_argument(
        "--caption",
        help="Optional caption text for Discord delivery.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print structured JSON result to stdout.",
    )

    args = parser.parse_args(argv)

    if args.deliver and not args.channel:
        err = {"ok": False, "error": "--channel is required when --deliver is set."}
        if args.as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"Error: {err['error']}", file=sys.stderr)
        return 2

    try:
        spec = _load_spec(args.spec)
        result = render_chart(spec, args.output)
    except (ValueError, TypeError, FileNotFoundError, OSError, RuntimeError) as exc:
        err = {"ok": False, "error": str(exc)}
        if args.as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.deliver:
        delivery = deliver_chart(result["path"], channel=args.channel, caption=args.caption)
        result["delivery"] = delivery
        if not delivery.get("success", False):
            result["ok"] = False

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        if result["ok"]:
            print(
                f"Rendered {result['chart_type']} chart ({result['width']}x{result['height']}, "
                f"theme={result['theme']}) -> {result['path']}"
            )
        else:
            print(f"Delivery failed: {result.get('delivery', {}).get('error')}", file=sys.stderr)

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
