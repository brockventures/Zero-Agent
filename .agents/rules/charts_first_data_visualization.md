---
trigger: model_decision
description: >-
  Apply whenever presenting multi-point data, comparisons, trajectories, simulation spreads, model benchmarks, trends, regime shifts, or sensor, finance, and baseball metrics in Discord (Zero and Ivy).
---

# Charts-First Data Visualization Invariant

When data has shape, trend, spread, or 3+ items to compare, render a crisp light-themed PNG chart first instead of dumping a wall of numbers in chat.

## 1. Trigger Threshold (Chart First vs. Stay Plain Text)

- **Chart First (Render & Upload PNG):**
  - **Time series (3+ points):** Rolling metrics, player/team trajectories, spend trends, token/quota burn, or sensor history.
  - **Multi-item comparisons (3+ items):** Comparing 3+ players, projection models, budget categories, or system benchmarks.
  - **Distributions & simulation spreads:** Percentile intervals (`p10`/`p25`/`median`/`p75`/`p90`), win-total distributions, or uncertainty bands.
  - **Before/after regime shifts:** Any timeline with a discrete change point (model upgrade, roster move, config change, injury) — mark the shift with a vertical event annotation.
  - **Calibration & 2D relationships:** Predicted vs. actual scatter plots with an identity (`y = x`) or trend line.
- **Stay Plain Text (Do Not Render):**
  - Single-stat lookups (e.g., one player's slash line, current temperature, single balance).
  - Simple 2-item deltas or A-vs-B quick checks where a chart render adds latency without extra visual signal.

## 2. Mandatory Light Theme Invariant

- **ALL charts MUST be strictly light-themed:**
  - Crisp white canvas and plot background (`#FFFFFF`).
  - Dark charcoal typography (`#111827` primary, `#4B5563` secondary, `#6B7280` muted).
  - Subtle light-gray gridlines (`#E5E7EB`) and clean spines (`#D1D5DB`).
  - Colorblind-safe, high-contrast light palette (Cobalt Blue `#1D4ED8`, Burnt Orange `#D95F02`, Teal `#0D9488`, Violet `#7C3AED`, Amber `#D97706`, Slate `#64748B`, Crimson `#DC2626`).
- **NEVER render dark-mode charts** or override canvas/plot backgrounds to dark colors. The shared renderer enforces this in code and verifies white corners via Pillow.

## 3. Mobile Readability & Companion Prose

- **Shared Renderer:** Use `tools/chart_render.py` on Zero (`/workspace/tools/chart_render.py`) or `/opt/zero/workspace/tools/chart_render.py` on Ivy (see the `charts-first` skill for JSON specs and CLI flags).
- **Mobile-First Dimensions:** Render at 2x DPI (~900–1000px wide, default `figsize=(5.0, 3.3)` at `dpi=200`) so every label is legible on Discord mobile without pinch-zooming.
- **Explicit Context:** Always include explicit **units** and the **Pacific Time (`PT`) window** (or season/sample window) in the chart subtitle.
- **Direct Labels Over Noisy Legends:** Prefer direct data/end-of-line labels whenever clean; fall back to a compact frameless top legend only when series overlap or exceed 4 lines.
- **Headline Takeaway — No Bullet Wall:** Pair every uploaded chart with a **1–2 sentence headline takeaway** stating the conclusion and key driver. **NEVER** repeat the plotted numbers as a bullet wall below the chart.

## 4. Agent Scope (Zero + Ivy)

- **Ivy (`#baseball`):** Projection calibration (`scatter`), player and team trajectories (`line`), Monte Carlo simulation spreads (`range`), roster/trade value curves (`line` / `hbar`), and peer projection system benchmarks (`hbar` / `grouped_bar`).
- **Zero (Home Ops & Finances):** Token and quota efficiency (`line`), spending and category trends (`line` / `hbar` / `grouped_bar`), Home Assistant sensor history (`line` with regime annotations), and homelab/system benchmarks (`hbar` / `grouped_bar`).
