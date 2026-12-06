#!/usr/bin/env python3
# ruff: noqa: EXE001
"""
provision_ivy.py — Host 2 Cutover & Rollback Provisioner for Ivy (`discord-ivy-agent`).

Modeled on `tools/provision_vulcan.py` with strict dry-run-by-default semantics:
- Default invocation (`--dry-run`, or without `--apply`) renders and validates
  the unified Host 2 `docker-compose.yml` for `discord-ivy-agent` (mounting
  Zero's shared `bridge.py` at `/app/bridge.py:ro`, `/opt/zero:ro`, and
  `/opt/agy-bin:ro` with `UNIFIED_SHARED_BRIDGE=1` and `PYTHONPATH` configured)
  while preserving Ivy's isolated `/workspace`, USB scratch, `agents.md` mounts,
  `entrypoint.sh`, `/baseball` mount, `baseball_default` network, and DB env vars.
- `--rollback` (without `--apply`) renders and validates the standalone
  rollback `docker-compose.yml` and procedure without executing SSH.
- Only explicit `--apply` performs remote Host 2 staging, cutover, or rollback
  via `tools/nas_config.py`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_REPO_ROOT / "tools"), str(_REPO_ROOT)):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
for _fallback in ("/workspace", "/workspace/tools"):
    if _fallback not in sys.path:
        sys.path.append(_fallback)

from tools import nas_config
from tools.bridge_state import BASEBALL_CHANNEL_ID, IVY_USER_ID

CONTAINER_NAME = "discord-ivy-agent"
SERVICE_NAME = "ivy-baseball-agent"
IMAGE_NAME = "discord-agy-agent-antigravity-agent:latest"

_RFC1918_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)


def _resolve_docker_root(docker_root: str | None = None) -> str:
    """Resolve Host 2 Docker root dynamically without hardcoded topology literals."""
    raw = docker_root or getattr(nas_config, "HOST_2_DOCKER_ROOT", "") or getattr(nas_config, "DOCKER_ROOT", "")
    return str(raw).rstrip("/")


def _resolve_baseball_dir(d_root: str, baseball_dir: str | None = None) -> str:
    """Resolve host baseball directory mount cleanly from parameter, env, or docker_root."""
    raw = baseball_dir or os.getenv("IVY_HOST_BASEBALL_DIR", "").strip() or f"{d_root}/baseball"
    return str(raw).rstrip("/")


def _resolve_scratch_dir(scratch_dir: str | None = None) -> str:
    """Resolve host scratch directory mount cleanly from parameter, env, or default USB path."""
    raw = scratch_dir or os.getenv("IVY_SCRATCH_DIR", "").strip() or "/volumeUSB1/usbshare/scratch/ivy"
    return str(raw).rstrip("/")


def _render_compose_yaml(
    *,
    unified: bool,
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    image: str = IMAGE_NAME,
    scratch_dir: str | None = None,
    db_password_expr: str = "${DB_PASSWORD:-mypassword}",
) -> str:
    """Render unified or standalone rollback docker-compose.yml for `discord-ivy-agent`."""
    d_root = _resolve_docker_root(docker_root)
    zero_dir = f"{d_root}/discord-agy-agent"
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    bb_host_dir = _resolve_baseball_dir(d_root, baseball_dir=baseball_dir)
    scratch_host_dir = _resolve_scratch_dir(scratch_dir=scratch_dir)

    bridge_mount = (
        f"      - {zero_dir}/bridge.py:/app/bridge.py:ro"
        if unified
        else f"      - {ivy_dir}/bridge.py:/app/bridge.py:rw"
    )
    volume_lines = [
        f"      - {ivy_dir}/workspace:/workspace:rw",
        f"      - {scratch_host_dir}:/workspace/scratch:rw",
        f"      - {ivy_dir}/agents.md:/workspace/agents.md:rw",
        f"      - {ivy_dir}/agents.md:/workspace/AGY.md:rw",
        f"      - {ivy_dir}/agents.md:/workspace/GEMINI.md:rw",
        f"      - {ivy_dir}/gemini:/root/.gemini:rw",
        bridge_mount,
        f"      - {ivy_dir}/entrypoint.sh:/app/entrypoint.sh:rw",
        f"      - {bb_host_dir}:/baseball:rw",
        "      - /var/run/docker.sock:/var/run/docker.sock:rw",
        f"      - {zero_dir}:/opt/zero:ro",
        f"      - {zero_dir}/bin:/opt/agy-bin:ro",
    ]
    if mount_git_credentials:
        volume_lines.append(
            f"      - {zero_dir}/secrets/id_ed25519:/root/.ssh/id_ed25519:ro"
        )
    volumes_block = "\n".join(volume_lines)

    env_lines = [
        "      - PYTHONUNBUFFERED=1",
        "      - OMP_NUM_THREADS=2",
        "      - OPENBLAS_NUM_THREADS=2",
        "      - MKL_NUM_THREADS=2",
        "      - AGY_PRINT_TIMEOUT=60m",
        "      - AGY_MODEL=gemini-4-neon-high",
        "      - DB_HOST=baseball_db",
        "      - DB_PORT=5432",
        "      - DB_USER=myuser",
        f"      - DB_PASSWORD={db_password_expr}",
        "      - DB_NAME=baseball_data",
        "      - BASEBALL_DIR=/baseball",
        "      - AGENT_ROLE=ivy",
        "      - AGENT_NAME=Ivy",
    ]
    if unified:
        env_lines.append("      - UNIFIED_SHARED_BRIDGE=1")
    env_lines.extend([
        f"      - DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}",
        f"      - DISCORD_IVY_USER_ID={IVY_USER_ID}",
        "      - AGY_EXTRA_DIRS=/baseball",
    ])
    if unified:
        env_lines.append("      - DISABLE_ZERO_SIDECARS=1")
    env_lines.extend([
        "      - GIT_TERMINAL_PROMPT=0",
        f"      - PYTHONPATH={'/opt/zero/workspace:/app:/workspace' if unified else '/workspace'}",
        "      - TZ=America/Los_Angeles",
    ])
    env_block = "\n".join(env_lines)

    return f"""version: "3.8"

services:
  {SERVICE_NAME}:
    image: {image}
    container_name: {CONTAINER_NAME}
    restart: unless-stopped
    mem_limit: 3584m
    cpu_shares: 512
    working_dir: /workspace
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
    environment:
{env_block}
    env_file:
      - .env
    volumes:
{volumes_block}
    networks:
      - baseball_default
      - default

networks:
  baseball_default:
    external: true
"""


def render_ivy_compose_yaml(
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    image: str = IMAGE_NAME,
    scratch_dir: str | None = None,
    db_password_expr: str = "${DB_PASSWORD:-mypassword}",
) -> str:
    """Render the unified Host 2 docker-compose.yml for `discord-ivy-agent`."""
    return _render_compose_yaml(
        unified=True,
        docker_root=docker_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
        image=image,
        scratch_dir=scratch_dir,
        db_password_expr=db_password_expr,
    )


def render_ivy_rollback_compose_yaml(
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    image: str = IMAGE_NAME,
    scratch_dir: str | None = None,
    db_password_expr: str = "${DB_PASSWORD:-mypassword}",
) -> str:
    """Render the standalone rollback docker-compose.yml reverting to Ivy's standalone bridge.py."""
    return _render_compose_yaml(
        unified=False,
        docker_root=docker_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
        image=image,
        scratch_dir=scratch_dir,
        db_password_expr=db_password_expr,
    )


def validate_ivy_compose_yaml(compose_yaml: str, *, mode: str = "unified") -> dict:
    """Validate unified or rollback docker-compose.yml invariants for `discord-ivy-agent`."""
    errors: list[str] = []

    if f"container_name: {CONTAINER_NAME}" not in compose_yaml:
        errors.append(f"Missing container_name: {CONTAINER_NAME}")
    if f"  {SERVICE_NAME}:" not in compose_yaml:
        errors.append(f"Missing service definition: {SERVICE_NAME}")
    if _RFC1918_RE.search(compose_yaml):
        errors.append("Hardcoded RFC 1918 private IP address detected in compose YAML")

    # Isolation checks: Ivy must never mount Zero's /workspace or /workspace/data
    if re.search(r"discord-agy-agent/workspace:/workspace(?::|\s|$)", compose_yaml):
        errors.append("Isolation violation: mounts Zero's workspace at /workspace")
    if "discord-agy-agent/data:/workspace/data" in compose_yaml:
        errors.append("Isolation violation: mounts Zero's data volume at /workspace/data")
    if f"{CONTAINER_NAME}/workspace:/workspace" not in compose_yaml:
        errors.append("Missing isolated Ivy /workspace mount")
    if ":/baseball" not in compose_yaml:
        errors.append("Missing /baseball mount")

    # Live Host 2 network, mount, and env invariants
    if not re.search(r"(?m)^\s*-\s+baseball_default\b", compose_yaml) or not re.search(
        r"(?m)^networks:\s*\n\s+baseball_default:\s*\n\s+external:\s*true\b",
        compose_yaml,
    ):
        errors.append("Missing external baseball_default network configuration")
    if f"{CONTAINER_NAME}/agents.md:/workspace/agents.md" not in compose_yaml:
        errors.append("Missing Ivy agents.md mount at /workspace/agents.md")
    if ":/opt/agy-bin:ro" not in compose_yaml:
        errors.append("Missing /opt/agy-bin:ro mount")
    if ":/opt/zero:ro" not in compose_yaml:
        errors.append("Missing /opt/zero:ro mount")
    if ":/app/entrypoint.sh" not in compose_yaml:
        errors.append("Missing /app/entrypoint.sh mount")

    if "DB_HOST=baseball_db" not in compose_yaml:
        errors.append("Missing DB_HOST=baseball_db")
    if "AGY_MODEL=" not in compose_yaml:
        errors.append("Missing AGY_MODEL= configuration")
    if f"DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}" not in compose_yaml:
        errors.append(f"Missing DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}")
    if "AGY_EXTRA_DIRS=/baseball" not in compose_yaml:
        errors.append("Missing AGY_EXTRA_DIRS=/baseball")
    if "AGY_PRINT_TIMEOUT=60m" not in compose_yaml:
        errors.append("Missing AGY_PRINT_TIMEOUT=60m")
    if "AGENT_ROLE=ivy" not in compose_yaml:
        errors.append("Missing AGENT_ROLE=ivy")

    if mode == "unified":
        if "discord-agy-agent/app/" in compose_yaml:
            errors.append("Legacy mount violation: references nonexistent discord-agy-agent/app/ path")
        if "discord-agy-agent/bridge.py:/app/bridge.py:ro" not in compose_yaml:
            errors.append("Missing shared Zero /app/bridge.py:ro mount")
        if "UNIFIED_SHARED_BRIDGE=1" not in compose_yaml:
            errors.append("Missing UNIFIED_SHARED_BRIDGE=1 environment configuration")
        pypath_match = re.search(r"PYTHONPATH=([^\s\n]+)", compose_yaml)
        if not pypath_match:
            errors.append("Missing PYTHONPATH environment configuration for shared bridge modules")
        else:
            pypath_val = pypath_match.group(1)
            parts = pypath_val.split(":")
            if "/opt/zero/workspace" not in parts or "/app" not in parts:
                errors.append(
                    f"PYTHONPATH ({pypath_val}) must include both /opt/zero/workspace and /app"
                )
    elif mode == "rollback":
        if f"{CONTAINER_NAME}/bridge.py:/app/bridge.py:rw" not in compose_yaml:
            errors.append("Rollback compose must mount Ivy's standalone bridge.py at /app/bridge.py:rw")
        if re.search(r"UNIFIED_SHARED_BRIDGE\s*=", compose_yaml):
            errors.append("Rollback compose must not enable UNIFIED_SHARED_BRIDGE=1")
    else:
        errors.append(f"Unsupported validation mode: {mode}")

    return {
        "ok": len(errors) == 0,
        "mode": mode,
        "errors": errors,
    }


def build_remote_staging_payload(
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    discord_bot_token: str | None = None,
    mount_git_credentials: bool = True,
    scratch_dir: str | None = None,
    db_password_expr: str = "${DB_PASSWORD:-mypassword}",
) -> dict[str, str]:
    """Build staged configuration files inside `$NAS_HOST_2_DOCKER_ROOT/discord-ivy-agent/`."""
    d_root = _resolve_docker_root(docker_root)
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    compose_yml = render_ivy_compose_yaml(
        docker_root=d_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
        scratch_dir=scratch_dir,
        db_password_expr=db_password_expr,
    )
    rollback_yml = render_ivy_rollback_compose_yaml(
        docker_root=d_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
        scratch_dir=scratch_dir,
        db_password_expr=db_password_expr,
    )

    env_lines = [
        "AGENT_ROLE=ivy",
        "AGENT_NAME=Ivy",
        "UNIFIED_SHARED_BRIDGE=1",
        f"DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}",
        f"DISCORD_IVY_USER_ID={IVY_USER_ID}",
        "AGY_EXTRA_DIRS=/baseball",
        "AGY_PRINT_TIMEOUT=60m",
        "AGY_MODEL=gemini-4-neon-high",
        "BASEBALL_DIR=/baseball",
        "DISABLE_ZERO_SIDECARS=1",
        "GIT_TERMINAL_PROMPT=0",
        "PYTHONPATH=/opt/zero/workspace:/app:/workspace",
    ]
    if discord_bot_token:
        env_lines.append(f"DISCORD_BOT_TOKEN={discord_bot_token}")
        env_lines.append(f"IVY_DISCORD_TOKEN={discord_bot_token}")

    return {
        f"{ivy_dir}/docker-compose.yml": compose_yml,
        f"{ivy_dir}/docker-compose.rollback.yml": rollback_yml,
        f"{ivy_dir}/.env.defaults": "\n".join(env_lines) + "\n",
    }


def resolve_ivy_bot_token() -> str:
    """Resolve Ivy's Discord bot token from environment or /secrets/env.json if present."""
    for k in ("IVY_DISCORD_TOKEN", "IVY_BOT_TOKEN"):
        val = os.getenv(k, "").strip()
        if val:
            return val
    sec_path = Path("/secrets/env.json")
    if sec_path.exists():
        try:
            data = json.loads(sec_path.read_text(encoding="utf-8"))
            for k in ("IVY_DISCORD_TOKEN", "IVY_BOT_TOKEN"):
                val = str(data.get(k) or "").strip()
                if val:
                    return val
        except Exception:  # noqa: BLE001, S110
            pass
    return ""


def _extract_last_meaningful_line(text: str | None) -> str:
    """Return the last non-empty stripped line from command output."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _extract_concise_error(
    stdout: str | None,
    stderr: str | None,
    *,
    returncode: int | None = None,
    default: str = "Operation failed",
) -> str:
    """Return a concise single-line error from stderr, stdout, or exit code."""
    err_line = _extract_last_meaningful_line(stderr)
    if err_line:
        return err_line
    out_line = _extract_last_meaningful_line(stdout)
    if out_line and out_line not in {
        "STAGED_OK",
        "ROLLBACK_RESTORED_BACKUP",
        "ROLLBACK_WROTE_STANDALONE",
        "ROLLBACK_RESTORED_ENTRYPOINT",
    }:
        return out_line
    if returncode is not None and returncode != 0:
        return f"Remote SSH command exited with code {returncode}"
    return default


def _build_rollback_plan(ivy_dir: str) -> list[str]:
    """Return ordered rollback commands to revert discord-ivy-agent to standalone bridge.py."""
    return [
        f"cd {shlex.quote(ivy_dir)}",
        (
            "if [ -f docker-compose.yml.pre-unification.bak ]; then "
            "sudo -n cp -f docker-compose.yml.pre-unification.bak docker-compose.yml; "
            "else sudo -n cp -f docker-compose.rollback.yml docker-compose.yml; fi"
        ),
        (
            "if [ -f entrypoint.sh.pre-unification.bak ]; then "
            "sudo -n cp -f entrypoint.sh.pre-unification.bak entrypoint.sh; fi"
        ),
        f"sudo -n /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate",
    ]


def provision_ivy_on_host2(
    *,
    apply: bool = False,
    dry_run: bool | None = None,
    rollback: bool = False,
    start_container: bool = False,
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    scratch_dir: str | None = None,
    db_password_expr: str = "${DB_PASSWORD:-mypassword}",
) -> dict:
    """Render, validate, and optionally apply Host 2 cutover or rollback for `discord-ivy-agent`.

    Strictly dry-run by default: performs zero SSH calls unless `apply=True` and `dry_run` is not True.
    """
    effective_dry_run = (not apply) if dry_run is None else (bool(dry_run) or not apply)
    d_root = _resolve_docker_root(docker_root)
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"

    if rollback:
        rollback_yml = render_ivy_rollback_compose_yaml(
            docker_root=d_root,
            baseball_dir=baseball_dir,
            mount_git_credentials=mount_git_credentials,
            scratch_dir=scratch_dir,
            db_password_expr=db_password_expr,
        )
        validation = validate_ivy_compose_yaml(rollback_yml, mode="rollback")
        rollback_plan = _build_rollback_plan(ivy_dir)
        files = {f"{ivy_dir}/docker-compose.yml": rollback_yml}

        if not validation["ok"]:
            val_errors = [str(e).strip() for e in validation.get("errors", []) if str(e).strip()]
            return {
                "ok": False,
                "dry_run": effective_dry_run,
                "action": "rollback",
                "host": nas_config.HOST_2_IP,
                "ivy_dir": ivy_dir,
                "validation": validation,
                "rollback_plan": rollback_plan,
                "files": files,
                "error": "; ".join(val_errors) or "Rollback compose validation failed",
            }

        if effective_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "action": "rollback",
                "host": nas_config.HOST_2_IP,
                "ivy_dir": ivy_dir,
                "validation": validation,
                "rollback_plan": rollback_plan,
                "files": files,
            }

        encoded = base64.b64encode(rollback_yml.encode("utf-8")).decode("ascii")
        remote_py = (
            "import base64, pathlib, re, shutil\n"
            f"ivy_dir = pathlib.Path({ivy_dir!r})\n"
            "ivy_dir.mkdir(parents=True, exist_ok=True)\n"
            "bak = ivy_dir / 'docker-compose.yml.pre-unification.bak'\n"
            "compose_p = ivy_dir / 'docker-compose.yml'\n"
            "if bak.exists():\n"
            "    shutil.copy2(bak, compose_p)\n"
            "    print('ROLLBACK_RESTORED_BACKUP')\n"
            "else:\n"
            "    preserved_db_pw = None\n"
            "    if compose_p.exists():\n"
            "        txt = compose_p.read_text(encoding='utf-8')\n"
            "        m = re.search(r'(?m)^\\s*-\\s*DB_PASSWORD=([^\\r\\n]+)', txt) or re.search(r'(?m)^\\s*DB_PASSWORD:\\s*([^\\r\\n]+)', txt)\n"
            "        if m:\n"
            "            val = m.group(1).strip()\n"
            "            if val and not val.startswith('${'):\n"
            "                preserved_db_pw = val\n"
            f"    rb_txt = base64.b64decode({encoded!r}).decode('utf-8')\n"
            "    if preserved_db_pw is not None:\n"
            "        rb_txt = re.sub(r'(?m)^(\\s*-\\s*DB_PASSWORD=)[^\\r\\n]*', lambda m, pw=preserved_db_pw: m.group(1) + pw, rb_txt)\n"
            "    compose_p.write_text(rb_txt, encoding='utf-8')\n"
            "    print('ROLLBACK_WROTE_STANDALONE')\n"
            "ep_bak = ivy_dir / 'entrypoint.sh.pre-unification.bak'\n"
            "ep_p = ivy_dir / 'entrypoint.sh'\n"
            "if ep_bak.exists():\n"
            "    shutil.copy2(ep_bak, ep_p)\n"
            "    print('ROLLBACK_RESTORED_ENTRYPOINT')\n"
        )
        remote_cmd = f"sudo -n python3 -c {shlex.quote(remote_py)}"
        if start_container:
            remote_cmd += (
                f" && cd {shlex.quote(ivy_dir)} && "
                f"sudo -n /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate"
            )
        res = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=60)
        if isinstance(res, tuple):
            rc, out, err = res
        else:
            rc = getattr(res, "returncode", 1)
            out = getattr(res, "stdout", "")
            err = getattr(res, "stderr", "")
        ok = rc == 0 and ("ROLLBACK_RESTORED_BACKUP" in (out or "") or "ROLLBACK_WROTE_STANDALONE" in (out or ""))
        error_msg = None if ok else _extract_concise_error(
            out,
            err,
            returncode=rc,
            default="Host 2 rollback failed without expected completion marker",
        )
        return {
            "ok": ok,
            "dry_run": False,
            "action": "rollback",
            "returncode": rc,
            "stdout": (out or "").strip(),
            "stderr": (err or "").strip(),
            "error": error_msg,
            "ivy_dir": ivy_dir,
            "validation": validation,
            "rollback_plan": rollback_plan,
        }

    token = resolve_ivy_bot_token()
    files = build_remote_staging_payload(
        docker_root=d_root,
        baseball_dir=baseball_dir,
        discord_bot_token=token,
        mount_git_credentials=mount_git_credentials,
        scratch_dir=scratch_dir,
        db_password_expr=db_password_expr,
    )
    compose_yml = files[f"{ivy_dir}/docker-compose.yml"]
    validation = validate_ivy_compose_yaml(compose_yml, mode="unified")
    rollback_plan = _build_rollback_plan(ivy_dir)

    if not validation["ok"]:
        val_errors = [str(e).strip() for e in validation.get("errors", []) if str(e).strip()]
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "action": "cutover",
            "host": nas_config.HOST_2_IP,
            "ivy_dir": ivy_dir,
            "validation": validation,
            "rollback_plan": rollback_plan,
            "files": files,
            "error": "; ".join(val_errors) or "Unified compose validation failed",
        }

    if effective_dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "cutover",
            "host": nas_config.HOST_2_IP,
            "ivy_dir": ivy_dir,
            "validation": validation,
            "rollback_plan": rollback_plan,
            "files": files,
        }

    encoded_files = {
        path: base64.b64encode(content.encode("utf-8")).decode("ascii")
        for path, content in files.items()
    }
    payload_b64 = base64.b64encode(json.dumps(encoded_files).encode("utf-8")).decode("ascii")

    remote_py = (
        "import base64, json, os, pathlib, re, shutil, stat\n"
        f"zero_dir = pathlib.Path({d_root!r}) / 'discord-agy-agent'\n"
        f"ivy_dir = pathlib.Path({ivy_dir!r})\n"
        "ivy_dir.mkdir(parents=True, exist_ok=True)\n"
        "compose_p = ivy_dir / 'docker-compose.yml'\n"
        "bak_p = ivy_dir / 'docker-compose.yml.pre-unification.bak'\n"
        "if compose_p.exists() and not bak_p.exists():\n"
        "    shutil.copy2(compose_p, bak_p)\n"
        "preserved_db_pw = None\n"
        "for src_p in (compose_p, bak_p):\n"
        "    if src_p.exists():\n"
        "        txt = src_p.read_text(encoding='utf-8')\n"
        "        m = re.search(r'(?m)^\\s*-\\s*DB_PASSWORD=([^\\r\\n]+)', txt) or re.search(r'(?m)^\\s*DB_PASSWORD:\\s*([^\\r\\n]+)', txt)\n"
        "        if m:\n"
        "            val = m.group(1).strip()\n"
        "            if val and not val.startswith('${'):\n"
        "                preserved_db_pw = val\n"
        "                break\n"
        f"data = json.loads(base64.b64decode({payload_b64!r}).decode('utf-8'))\n"
        "for fpath, b64_txt in data.items():\n"
        "    p = pathlib.Path(fpath)\n"
        "    p.parent.mkdir(parents=True, exist_ok=True)\n"
        "    content = base64.b64decode(b64_txt).decode('utf-8')\n"
        "    if preserved_db_pw is not None and p.name in ('docker-compose.yml', 'docker-compose.rollback.yml'):\n"
        "        content = re.sub(\n"
        "            r'(?m)^(\\s*-\\s*DB_PASSWORD=)[^\\r\\n]*',\n"
        "            lambda m, pw=preserved_db_pw: m.group(1) + pw,\n"
        "            content,\n"
        "        )\n"
        "    p.write_text(content, encoding='utf-8')\n"
        "ws_bridge = zero_dir / 'workspace' / 'tools' / 'bridge.py'\n"
        "dst_bridge = zero_dir / 'bridge.py'\n"
        "if ws_bridge.exists():\n"
        "    try:\n"
        "        if dst_bridge.is_symlink() and not dst_bridge.exists():\n"
        "            dst_bridge.unlink()\n"
        "        if not dst_bridge.is_symlink():\n"
        "            shutil.copy2(ws_bridge, dst_bridge)\n"
        "    except Exception:\n"
        "        pass\n"
        "ep_p = ivy_dir / 'entrypoint.sh'\n"
        "ep_bak = ivy_dir / 'entrypoint.sh.pre-unification.bak'\n"
        "if ep_p.exists():\n"
        "    if not ep_bak.exists():\n"
        "        shutil.copy2(ep_p, ep_bak)\n"
        "    ep_txt = ep_p.read_text(encoding='utf-8')\n"
        "    if 'UNIFIED_SHARED_BRIDGE' not in ep_txt:\n"
        "        old_cond = 'if [ -f /workspace/bridge.py ] && [ -f /app/bridge.py ]; then'\n"
        '        new_cond = \'if [ -z "${UNIFIED_SHARED_BRIDGE:-}" ] && [ -f /workspace/bridge.py ] && [ -f /app/bridge.py ]; then\'\n'
        "        if old_cond in ep_txt:\n"
        "            ep_mode = stat.S_IMODE(ep_p.stat().st_mode)\n"
        "            ep_p.write_text(ep_txt.replace(old_cond, new_cond, 1), encoding='utf-8')\n"
        "            os.chmod(ep_p, ep_mode)\n"
        "env_p = ivy_dir / '.env'\n"
        "def_p = ivy_dir / '.env.defaults'\n"
        "if not env_p.exists() and def_p.exists():\n"
        "    env_p.write_text(def_p.read_text(encoding='utf-8'), encoding='utf-8')\n"
        "print('STAGED_OK')\n"
    )
    remote_cmd = f"sudo -n python3 -c {shlex.quote(remote_py)}"
    if start_container:
        remote_cmd += (
            f" && cd {shlex.quote(ivy_dir)} && "
            f"sudo -n /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate"
        )

    res = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=60)
    if isinstance(res, tuple):
        rc, out, err = res
    else:
        rc = getattr(res, "returncode", 1)
        out = getattr(res, "stdout", "")
        err = getattr(res, "stderr", "")
    ok = rc == 0 and "STAGED_OK" in (out or "")
    error_msg = None if ok else _extract_concise_error(
        out,
        err,
        returncode=rc,
        default="Host 2 cutover failed without STAGED_OK marker",
    )
    return {
        "ok": ok,
        "dry_run": False,
        "action": "cutover",
        "returncode": rc,
        "stdout": (out or "").strip(),
        "stderr": (err or "").strip(),
        "error": error_msg,
        "ivy_dir": ivy_dir,
        "validation": validation,
        "rollback_plan": rollback_plan,
    }


def preflight_ivy_on_host2(
    *,
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    scratch_dir: str | None = None,
) -> dict:
    """Run a read-only Host 2 SSH preflight verifying sudo -n privileges, paths, and docker compose."""
    d_root = _resolve_docker_root(docker_root)
    zero_dir = f"{d_root}/discord-agy-agent"
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    bb_host_dir = _resolve_baseball_dir(d_root, baseball_dir=baseball_dir)
    scratch_host_dir = _resolve_scratch_dir(scratch_dir=scratch_dir)

    q_ivy = shlex.quote(ivy_dir)
    q_zero_bridge = shlex.quote(f"{zero_dir}/bridge.py")
    q_zero_ws_bridge = shlex.quote(f"{zero_dir}/workspace/tools/bridge.py")

    remote_checks = [
        'if sudo -n true; then echo "CHECK_SUDO_TRUE=1"; else echo "CHECK_SUDO_TRUE=0"; fi',
        'if sudo -n python3 -c "print(\'PREFLIGHT_SUDO_PY_OK\')"; then echo "CHECK_SUDO_PYTHON3=1"; else echo "CHECK_SUDO_PYTHON3=0"; fi',
        f'if test -d {q_ivy} || sudo -n test -d {q_ivy}; then echo "CHECK_IVY_DIR_EXISTS=1"; else echo "CHECK_IVY_DIR_EXISTS=0"; fi',
        f'if sudo -n test -w {q_ivy}; then echo "CHECK_IVY_DIR_WRITABLE_SUDO=1"; else echo "CHECK_IVY_DIR_WRITABLE_SUDO=0"; fi',
        f'if test -w {q_ivy}; then echo "CHECK_IVY_DIR_WRITABLE_UNPRIVILEGED=1"; else echo "CHECK_IVY_DIR_WRITABLE_UNPRIVILEGED=0"; fi',
        f'if test -f {q_zero_bridge} || sudo -n test -f {q_zero_bridge}; then echo "CHECK_ZERO_BRIDGE_ROOT=1"; else echo "CHECK_ZERO_BRIDGE_ROOT=0"; fi',
        f'if test -f {q_zero_ws_bridge} || sudo -n test -f {q_zero_ws_bridge}; then echo "CHECK_ZERO_BRIDGE_WORKSPACE=1"; else echo "CHECK_ZERO_BRIDGE_WORKSPACE=0"; fi',
        'if sudo -n /usr/local/bin/docker compose version; then echo "CHECK_DOCKER_COMPOSE_SUDO=1"; else echo "CHECK_DOCKER_COMPOSE_SUDO=0"; fi',
    ]
    remote_cmd = "; ".join(remote_checks)

    res = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=30)
    if isinstance(res, tuple):
        rc, out, err = res
    else:
        rc = getattr(res, "returncode", 1)
        out = getattr(res, "stdout", "")
        err = getattr(res, "stderr", "")

    out_str = out or ""
    err_str = err or ""

    sudo_true = "CHECK_SUDO_TRUE=1" in out_str
    sudo_python3 = "PREFLIGHT_SUDO_PY_OK" in out_str and "CHECK_SUDO_PYTHON3=1" in out_str
    ivy_dir_exists = "CHECK_IVY_DIR_EXISTS=1" in out_str
    ivy_dir_writable_sudo = "CHECK_IVY_DIR_WRITABLE_SUDO=1" in out_str
    ivy_dir_writable_unprivileged = "CHECK_IVY_DIR_WRITABLE_UNPRIVILEGED=1" in out_str
    zero_bridge_root_exists = "CHECK_ZERO_BRIDGE_ROOT=1" in out_str
    zero_bridge_workspace_exists = "CHECK_ZERO_BRIDGE_WORKSPACE=1" in out_str
    zero_bridge_exists = zero_bridge_root_exists or zero_bridge_workspace_exists
    docker_compose_sudo = "CHECK_DOCKER_COMPOSE_SUDO=1" in out_str

    checks = {
        "sudo_true": sudo_true,
        "sudo_python3": sudo_python3,
        "ivy_dir_exists": ivy_dir_exists,
        "ivy_dir_writable_sudo": ivy_dir_writable_sudo,
        "ivy_dir_writable_unprivileged": ivy_dir_writable_unprivileged,
        "zero_bridge_exists": zero_bridge_exists,
        "zero_bridge_root_exists": zero_bridge_root_exists,
        "zero_bridge_workspace_exists": zero_bridge_workspace_exists,
        "docker_compose_sudo": docker_compose_sudo,
    }
    required_checks = (
        "sudo_true",
        "sudo_python3",
        "ivy_dir_exists",
        "ivy_dir_writable_sudo",
        "zero_bridge_exists",
        "docker_compose_sudo",
    )
    ok = rc == 0 and all(checks[k] for k in required_checks)

    error_msg: str | None = None
    if not ok:
        if rc != 0:
            error_msg = _extract_concise_error(
                out_str,
                err_str,
                returncode=rc,
                default="Host 2 SSH preflight command failed",
            )
        else:
            failed = [k for k in required_checks if not checks[k]]
            detail = _extract_last_meaningful_line(err_str) or _extract_last_meaningful_line(out_str)
            if detail and not detail.startswith("CHECK_"):
                error_msg = f"Preflight failed ({', '.join(failed)}): {detail}"
            else:
                error_msg = f"Preflight failed: {', '.join(failed)}"

    return {
        "ok": ok,
        "action": "preflight",
        "host": nas_config.HOST_2_IP,
        "ivy_dir": ivy_dir,
        "zero_dir": zero_dir,
        "baseball_dir": bb_host_dir,
        "scratch_dir": scratch_host_dir,
        "checks": checks,
        "returncode": rc,
        "stdout": out_str.strip(),
        "stderr": err_str.strip(),
        "error": error_msg,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Provision or rollback unified bridge config for discord-ivy-agent on Host 2 (dry-run by default)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render and validate configuration without SSH execution (default behavior unless --apply is set).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute remote Host 2 cutover or rollback via SSH.",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Render or execute rollback to Ivy's standalone bridge.py configuration.",
    )
    parser.add_argument(
        "--start",
        action="store_true",
        help="Recreate/restart discord-ivy-agent via docker compose up -d after --apply.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Run read-only Host 2 SSH preflight check without modifying files.",
    )
    parser.add_argument(
        "--docker-root",
        default=None,
        help="Override Host 2 Docker root path.",
    )
    parser.add_argument(
        "--baseball-dir",
        default=None,
        help="Override Host 2 baseball directory mount path.",
    )
    parser.add_argument(
        "--scratch-dir",
        default=None,
        help="Override Host 2 Ivy scratch directory mount path.",
    )
    args = parser.parse_args(argv)

    if args.preflight:
        result = preflight_ivy_on_host2(
            docker_root=args.docker_root,
            baseball_dir=args.baseball_dir,
            scratch_dir=args.scratch_dir,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1

    dry_run = True if args.dry_run else (not args.apply)
    result = provision_ivy_on_host2(
        apply=args.apply,
        dry_run=dry_run,
        rollback=args.rollback,
        start_container=args.start,
        docker_root=args.docker_root,
        baseball_dir=args.baseball_dir,
        scratch_dir=args.scratch_dir,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
