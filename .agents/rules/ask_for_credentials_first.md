---
trigger: always_on
glob: "*"
description: Rule requiring the agent to ask for missing credentials or OAuth scopes first rather than suggesting manual UI workarounds.
---

# Ask for Credentials & Access First

When a task requires credentials, API access, OAuth scopes, or permissions that are missing or insufficient:

1. **Never default to manual UI workarounds:** Do not instruct Ryan to perform manual clicks in third-party web UIs (e.g. Gmail settings, Synology DSM, Cloud dashboards) when programmatic access is achievable.
2. **Ask for access immediately:** If a link, consent prompt, API key, token, or permission is needed, generate the direct authorization URL or ask for the credential upfront.
3. **Automate upon grant:** Once credentials or approval are provided, complete the task programmatically end-to-end.
4. **Pre-Flight Secret Destination Writability Before Consuming Single-Use OAuth Codes:**
   - `/secrets` is mounted **read-only** (`ro`) inside agent containers, and the host-side `secrets/` directory is hardened (`0555`).
   - **NEVER** pass `/secrets/...` directly as `output_path` to an OAuth code exchange or any single-use token exchange, because hitting `OSError: Read-only file system` after the HTTP POST burns the single-use authorization code and forces the user to re-authorize.
   - **Always verify the writable install path FIRST** (before making the OAuth token exchange HTTP call): pre-flight host-side write access via `tools/nas_config.py` (`HOST_2_IP`, `HOST_2_DOCKER_ROOT`, and `sudo -n` if the host `secrets/` directory is `0555`), exchange the code into a `0600` temp file in `/tmp/`, atomically install it onto the host secrets path preserving owner and `0600` mode (leaving the `0555` directory mode intact), immediately delete the `/tmp/` copy in a `finally:` block, and verify the live token through `/secrets/`.
