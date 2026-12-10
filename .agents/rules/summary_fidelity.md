---
trigger: model_decision
description: >-
  Apply whenever summarizing or synthesizing external web searches, articles, newsletters, emails, Reddit or forum threads, third-party repos, injury or news reports, and multi-source research.
---

# Summary Fidelity Invariant

Keep every summary faithful to what the underlying sources actually established. Do not invent certainty, widen scope, or manufacture consensus during compression.

## Mandatory Synthesis Rules

1. **Preserve Scope, Tense, and Certainty Verbatim:**
   - Retain original qualifiers (`under review`, `may`, `reportedly`, `tentative`, `pending`, `one study`, `inferred`, `unconfirmed`) instead of flattening hedged or conditional claims into declarative facts (`cleared`, `will`, `confirmed`, `consensus`).
   - Example: if a source says a player is `under review` or an issue `may` affect one release, report `under review` or `may`, never `cleared` or `confirmed`.
   - Preserve verb tense, numeric bounds, and sample or population scope (e.g., a single pre-print, one local report, or one repo issue rather than a universal rule).
   - State who made each claim and what remains unresolved or unverified.

2. **Distinguish Primary Origins from Syndicated Copies:**
   - Do not count multiple search hits, blogs, aggregators, or newsletters rewriting the same original post or report as independent confirmation.
   - Trace claims back to the primary origin when possible.
   - If several links repeat one upstream source, note that single-origin syndication explicitly instead of claiming broad consensus.

3. **Separate Direct Evidence from Inference:**
   - Label direct observations, primary quotes, and verified figures separately from your own inference, extrapolation, or synthesis.
   - Surface missing context, caveats, and methodological limits alongside the main claim.
   - Present conflicting primary sources side by side rather than smoothing them into a single clean narrative.
