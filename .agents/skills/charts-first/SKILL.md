---
name: charts-first
description: >-
  Use this skill whenever rendering and delivering data visualizations (time series, multi-item comparisons, grouped benchmarks, calibration scatters, or simulation spreads) to Discord for Zero or Ivy. Enforces strictly light-themed, mobile-first 2x PNG charts via tools/chart_render.py and concise companion takeaways.
---

# 📊 Charts-First Visualization Skill (Zero + Ivy)

Shared operator runbook for rendering crisp, mobile-first, **strictly light-themed** matplotlib PNGs via `tools/chart_render.py` and delivering them cleanly to Discord.

---

## 🎯 When to Use

- **Render a chart** for time series (3+ points), 3+ item comparisons, grouped benchmarks, calibration/2D scatters, distributions/simulation spreads, or before/after regime shifts.
- **Skip charting** for single-stat lookups or 2-item deltas — answer directly in plain text.
- See `.agents/rules/charts_first_data_visualization.md` for full policy thresholds and Zero/Ivy domain scope.

---

## 🛠️ CLI Execution Runbook

Zero workspace path: `/workspace/tools/chart_render.py`
Ivy workspace path: `/opt/zero/workspace/tools/chart_render.py`

### Render + Direct Discord Upload (Recommended)
Pipe a JSON spec via `--spec -` (or pass a `.json` file path) and upload in one command:

```bash
python3 /workspace/tools/chart_render.py \
  --spec /tmp/chart_spec.json \
  --output /tmp/chart_out.png \
  --deliver \
  --channel zero-chat \
  --caption "Optional short caption" \
  --json
```

On **Ivy**, swap the script path to `/opt/zero/workspace/tools/chart_render.py` and set `--channel baseball` (or target channel ID):

```bash
cat <<'EOF' | python3 /opt/zero/workspace/tools/chart_render.py \
  --spec - \
  --output /tmp/ivy_chart.png \
  --deliver \
  --channel baseball \
  --json
{ ... }
EOF
```

### Render Only + Manual Upload via `deliver_image.py`
If you want to inspect the PNG metadata before uploading:

```bash
python3 /workspace/tools/chart_render.py --spec /tmp/spec.json --output /tmp/chart.png --json
python3 /workspace/tools/deliver_image.py --upload /tmp/chart.png --channel zero-chat --json
```

- `--deliver` shells out to `deliver_image.py` automatically (resolved across `tools/`, `/workspace/tools/`, and `/opt/zero/workspace/tools/`).
- Every render self-verifies via Pillow that the PNG is non-empty, has valid dimensions, and has white light-theme corners (`RGB >= 240`).

---

## 📐 JSON Spec Examples

Common optional top-level keys for all chart types:
`title`, `subtitle`, `units`, `time_window` (include PT window or sample scope), `x_label`, `y_label`, `source`, `reference_lines`, `figsize` (default `[5.0, 3.3]`), `dpi` (default `200`, producing ~1000px wide PNGs).

### 1. `line` (Time Series + Vertical Regime-Shift Annotations)
Aliases: `line`, `timeseries`, `time_series`. Supports ISO dates, numeric, or categorical `x`, optional `band_low`/`band_high` shading, and vertical `annotations`. Direct end-of-line labels are automatic for 1–4 well-separated series.

```json
{
  "type": "line",
  "title": "Daily Token Burn Before & After Context Compaction",
  "units": "k tokens/day",
  "time_window": "Nov 28–Dec 9 PT",
  "y_label": "Tokens (k)",
  "series": [
    {
      "label": "Zero",
      "x": ["2026-11-28", "2026-12-01", "2026-12-04", "2026-12-07", "2026-12-09"],
      "y": [420, 445, 290, 260, 245]
    },
    {
      "label": "Ivy",
      "x": ["2026-11-28", "2026-12-01", "2026-12-04", "2026-12-07", "2026-12-09"],
      "y": [180, 195, 140, 132, 128]
    }
  ],
  "annotations": [
    { "x": "2026-12-03", "label": "Compaction v2" }
  ],
  "source": "Zero telemetry"
}
```

### 2. `hbar` (Ranked Horizontal Bar Comparison)
Use `hbar` for 3+ ranked items (long labels read cleanly horizontally). Use `highlight` to accent focus items while muting peers to neutral slate.

```json
{
  "type": "hbar",
  "title": "Projection System RMSE — 2026 Batters",
  "units": "wOBA points (lower is better)",
  "time_window": "Full Season PT",
  "value_format": ".1f",
  "highlight": ["Ivy"],
  "items": [
    { "label": "Ivy", "value": 24.1 },
    { "label": "OOPSY", "value": 24.8 },
    { "label": "ATC", "value": 25.0 },
    { "label": "Steamer", "value": 25.6 },
    { "label": "ZiPS", "value": 26.2 }
  ]
}
```

### 3. `grouped_bar` (Multi-Series Category Comparison)
Use `grouped_bar` to compare 2–4 series across shared categories.

```json
{
  "type": "grouped_bar",
  "title": "Monthly Household Spend by Category",
  "units": "USD",
  "time_window": "Oct–Nov 2026 PT",
  "value_prefix": "$",
  "categories": ["Groceries", "Dining", "Utilities", "Travel"],
  "series": [
    { "label": "Oct", "values": [980, 410, 320, 250] },
    { "label": "Nov", "values": [910, 360, 345, 520] }
  ]
}
```

### 4. `scatter` (Calibration & 2D Relationship)
Supports `points` (`[{x, y, label?}]`), `series`, or parallel `x`/`y`/`labels`. Set `identity_line: true` for calibration (`y = x`) and `trendline: true` for OLS fit with R².

```json
{
  "type": "scatter",
  "title": "Projected vs. Actual Team Wins",
  "units": "Wins",
  "time_window": "2026 Season PT",
  "x_label": "Projected Wins",
  "y_label": "Actual Wins",
  "identity_line": true,
  "trendline": true,
  "points": [
    { "x": 88, "y": 91, "label": "CHC" },
    { "x": 96, "y": 95, "label": "LAD" },
    { "x": 82, "y": 79, "label": "MIL" },
    { "x": 74, "y": 76, "label": "STL" }
  ]
}
```

### 5. `range` (Simulation Spreads & Percentile Intervals)
Alias: `distribution`. Plots outer whisker (`p10`–`p90` or `low`–`high`), inner IQR bar (`p25`–`p75` or `q1`–`q3`), and a bold `median` (`mid`) marker with direct label.

```json
{
  "type": "range",
  "title": "NL Central Projected Win Distributions",
  "units": "Wins (10k sims)",
  "time_window": "As of Dec 9 PT",
  "items": [
    { "label": "CHC", "p10": 78, "p25": 83, "median": 88, "p75": 93, "p90": 98, "highlight": true },
    { "label": "MIL", "p10": 74, "p25": 79, "median": 84, "p75": 89, "p90": 94 },
    { "label": "STL", "p10": 69, "p25": 74, "median": 79, "p75": 84, "p90": 89 },
    { "label": "CIN", "p10": 68, "p25": 73, "median": 78, "p75": 83, "p90": 88 }
  ]
}
```

---

## 🔒 Mandatory Light-Theme & Delivery Discipline

1. **Strict Light Theme Only:** Canvas and plot backgrounds are unconditionally locked to `#FFFFFF` with dark charcoal text (`#111827` / `#4B5563`), `#E5E7EB` gridlines, and a colorblind-safe light palette. Never pass dark-mode overrides (`theme: "dark"`, dark backgrounds) — the renderer rejects/coerces them and enforces white corners via Pillow.
2. **Explicit Units & PT Window:** Always populate `units` and `time_window` (in Pacific Time, e.g., `Dec 1–9 PT`) so the chart stands on its own.
3. **1–2 Sentence Headline Takeaway:** After uploading the chart, reply with **1–2 crisp sentences** giving the headline takeaway and key driver. **NEVER** dump a bullet wall repeating the plotted values below the image.
