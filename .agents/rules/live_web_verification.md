---
trigger: always_on
description: "Requires Turn-1 live web, status, and version verification before multi-turn local debugging of external services, upstream regressions, or software versions, while preserving zero-tool and local-only fast-paths."
---

# Turn-1 Live Web Verification Invariant

Before spending multiple turns hypothesizing or debugging locally against potentially stale training knowledge, execute a targeted Turn-1 live web check whenever external service state, upstream software behavior, or current release versions are in scope.

## Mandatory Turn-1 Verification Triggers

Run a concise live check (`search_web`, official status/release endpoints, or `context7-docs` for versioned library APIs) on **Turn 1** whenever any of the following conditions apply:

1. **Unexplained External Service/API Failures, Outages, or Sudden Regressions:**
   - A previously working third-party API, SaaS integration, webhook, OAuth/auth flow, cloud provider, or hosted dependency begins failing with unexpected 4xx/5xx errors, timeouts, schema changes, or rate limits.
   - Check the provider's official status page, incident feed, or recent breaking-change announcements before rewriting local client code or credentials.

2. **Package, CLI, SDK, or Docker Image Versions:**
   - Before installing, pinning, upgrading, or recommending a package, CLI tool, runtime, SDK, or Docker image tag.
   - Verify the latest stable release, supported version tags, and current CLI flags/API signatures against live registries or official release notes instead of relying on training-data defaults.

3. **Recent Upstream Issues, Changelogs, or Breaking Changes:**
   - Before launching a multi-turn local troubleshooting loop for unexpected bugs, build failures, or regressions in third-party libraries, frameworks, containers, or firmware.
   - Check recent upstream GitHub issues, release changelogs, and migration notices first to rule out known upstream bugs, regressions, or deprecations.

## Execution Discipline

- **Primary Sources First:** Prefer official status pages, GitHub Releases/Issues, package registries (PyPI, npm, Docker Hub/GHCR), and vendor changelogs over secondary commentary.
- **Stay Targeted:** Issue 1–2 tightly scoped queries on Turn 1 to confirm external state quickly without stalling the turn; combine with any required initial local state inspection in parallel when helpful.
- **Cite Ground Truth:** When an external outage, breaking change, or version bump explains the issue, surface the verified version/status directly instead of speculating.

## Explicit Exemptions (Preserve Fast-Paths)

Do **NOT** trigger live web verification for:

1. **Conversational & Opinion Zero-Tool Fast-Path:**
   - Strictly preserve the zero-tool fast-path in `.agents/rules/tool_roundtrip_minimization.md` for pure conversational, opinion, strategy, brainstorming, design feedback, or consensus prompts that do not depend on live external facts.

2. **Strictly Local Code & Infrastructure Tasks:**
   - Do not run web searches for self-contained local code edits, deterministic local unit-test failures, syntax/type errors, local git operations, or internal codebase/infrastructure tasks where the root cause is fully observable locally and independent of external outages, upstream regressions, or latest third-party versions.
