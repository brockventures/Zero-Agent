#!/usr/bin/env python3
# ruff: noqa: EXE001
"""
provision_ivy.py — Host 2 Cutover & Rollback Provisioner for Ivy (`discord-ivy-agent`).

Modeled on `tools/provision_vulcan.py` with strict dry-run-by-default semantics:
- Default invocation (`--dry-run`, or without `--apply`) renders and validates
  the unified Host 2 `docker-compose.yml` for `discord-ivy-agent` (mounting
  Zero's shared `/app/bridge.py`, `/app/entrypoint.sh`, `/opt/zero/workspace`,
  and `/app/tools` with `PYTHONPATH` configured) while preserving Ivy's
  isolated `/workspace` baseball repo, `/baseball` mount, and data volume.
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


def render_ivy_compose_yaml(
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    image: str = IMAGE_NAME,
) -> str:
    """Render the unified Host 2 docker-compose.yml for `discord-ivy-agent`."""
    d_root = _resolve_docker_root(docker_root)
    zero_dir = f"{d_root}/discord-agy-agent"
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    bb_host_dir = _resolve_baseball_dir(d_root, baseball_dir=baseball_dir)

    volume_lines = [
        f"      - {ivy_dir}/workspace:/workspace",
        f"      - {bb_host_dir}:/baseball",
        f"      - {ivy_dir}/data:/workspace/data",
        f"      - {ivy_dir}/gemini:/root/.gemini",
        f"      - {ivy_dir}/secrets:/secrets",
        f"      - {zero_dir}/app/bridge.py:/app/bridge.py:ro",
        f"      - {zero_dir}/app/entrypoint.sh:/app/entrypoint.sh:ro",
        f"      - {zero_dir}/workspace:/opt/zero/workspace:ro",
        f"      - {zero_dir}/workspace/tools:/app/tools:ro",
    ]
    if mount_git_credentials:
        volume_lines.append(
            f"      - {ivy_dir}/secrets/id_ed25519:/root/.ssh/id_ed25519:ro"
        )
    volumes_block = "\n".join(volume_lines)

    return f"""version: "3.8"

services:
  {SERVICE_NAME}:
    image: {image}
    container_name: {CONTAINER_NAME}
    restart: unless-stopped
    mem_limit: 4000m
    cpu_shares: 512
    environment:
      - AGENT_ROLE=ivy
      - AGENT_NAME=Ivy
      - DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}
      - DISCORD_IVY_USER_ID={IVY_USER_ID}
      - AGY_EXTRA_DIRS=/baseball
      - AGY_PRINT_TIMEOUT=60m
      - DISABLE_ZERO_SIDECARS=1
      - GIT_TERMINAL_PROMPT=0
      - PYTHONPATH=/opt/zero/workspace:/app:/workspace
      - TZ=America/Los_Angeles
    env_file:
      - {ivy_dir}/.env
    volumes:
{volumes_block}
"""


def render_ivy_rollback_compose_yaml(
    docker_root: str | None = None,
    baseball_dir: str | None = None,
    mount_git_credentials: bool = True,
    image: str = IMAGE_NAME,
) -> str:
    """Render the standalone rollback docker-compose.yml reverting to Ivy's standalone bridge.py."""
    d_root = _resolve_docker_root(docker_root)
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    bb_host_dir = _resolve_baseball_dir(d_root, baseball_dir=baseball_dir)

    volume_lines = [
        f"      - {ivy_dir}/workspace:/workspace",
        f"      - {bb_host_dir}:/baseball",
        f"      - {ivy_dir}/data:/workspace/data",
        f"      - {ivy_dir}/gemini:/root/.gemini",
        f"      - {ivy_dir}/secrets:/secrets",
        f"      - {ivy_dir}/workspace/bridge.py:/app/bridge.py:ro",
    ]
    if mount_git_credentials:
        volume_lines.append(
            f"      - {ivy_dir}/secrets/id_ed25519:/root/.ssh/id_ed25519:ro"
        )
    volumes_block = "\n".join(volume_lines)

    return f"""version: "3.8"

services:
  {SERVICE_NAME}:
    image: {image}
    container_name: {CONTAINER_NAME}
    restart: unless-stopped
    mem_limit: 4000m
    cpu_shares: 512
    environment:
      - AGENT_ROLE=ivy
      - AGENT_NAME=Ivy
      - DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}
      - DISCORD_IVY_USER_ID={IVY_USER_ID}
      - AGY_EXTRA_DIRS=/baseball
      - AGY_PRINT_TIMEOUT=60m
      - GIT_TERMINAL_PROMPT=0
      - PYTHONPATH=/workspace
      - TZ=America/Los_Angeles
    env_file:
      - {ivy_dir}/.env
    volumes:
{volumes_block}
"""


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
    if "discord-agy-agent/workspace:/workspace\n" in compose_yaml:
        errors.append("Isolation violation: mounts Zero's workspace at /workspace")
    if "discord-agy-agent/data:/workspace/data" in compose_yaml:
        errors.append("Isolation violation: mounts Zero's data volume at /workspace/data")
    if f"{CONTAINER_NAME}/workspace:/workspace" not in compose_yaml:
        errors.append("Missing isolated Ivy /workspace mount")
    if ":/baseball" not in compose_yaml:
        errors.append("Missing /baseball mount")
    if f"{CONTAINER_NAME}/data:/workspace/data" not in compose_yaml:
        errors.append("Missing isolated Ivy /workspace/data mount")

    if f"DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}" not in compose_yaml:
        errors.append(f"Missing DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}")
    if "AGY_EXTRA_DIRS=/baseball" not in compose_yaml:
        errors.append("Missing AGY_EXTRA_DIRS=/baseball")
    if "AGY_PRINT_TIMEOUT=60m" not in compose_yaml:
        errors.append("Missing AGY_PRINT_TIMEOUT=60m")
    if "AGENT_ROLE=ivy" not in compose_yaml:
        errors.append("Missing AGENT_ROLE=ivy")

    if mode == "unified":
        if ":/app/bridge.py" not in compose_yaml:
            errors.append("Missing shared /app/bridge.py mount")
        if ":/app/entrypoint.sh" not in compose_yaml:
            errors.append("Missing shared /app/entrypoint.sh mount")
        has_shared_modules = (
            ":/opt/zero/workspace" in compose_yaml and ":/app/tools" in compose_yaml
        )
        if not has_shared_modules:
            errors.append(
                "Missing Zero shared bridge module mounts (/opt/zero/workspace and /app/tools)"
            )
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
        if ":/app/entrypoint.sh" in compose_yaml:
            errors.append("Rollback compose must not mount Zero's /app/entrypoint.sh")
        if ":/opt/zero/workspace" in compose_yaml or ":/app/tools" in compose_yaml:
            errors.append("Rollback compose must not mount Zero's shared workspace/tools")
        if f"{CONTAINER_NAME}/workspace/bridge.py:/app/bridge.py" not in compose_yaml:
            errors.append("Rollback compose must mount Ivy's standalone /workspace/bridge.py")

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
) -> dict[str, str]:
    """Build staged configuration files inside `$NAS_HOST_2_DOCKER_ROOT/discord-ivy-agent/`."""
    d_root = _resolve_docker_root(docker_root)
    ivy_dir = f"{d_root}/{CONTAINER_NAME}"
    compose_yml = render_ivy_compose_yaml(
        docker_root=d_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
    )
    rollback_yml = render_ivy_rollback_compose_yaml(
        docker_root=d_root,
        baseball_dir=baseball_dir,
        mount_git_credentials=mount_git_credentials,
    )

    env_lines = [
        "AGENT_ROLE=ivy",
        "AGENT_NAME=Ivy",
        f"DISCORD_CHANNEL_ID={BASEBALL_CHANNEL_ID}",
        f"DISCORD_IVY_USER_ID={IVY_USER_ID}",
        "AGY_EXTRA_DIRS=/baseball",
        "AGY_PRINT_TIMEOUT=60m",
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


def _build_rollback_plan(ivy_dir: str) -> list[str]:
    """Return ordered rollback commands to revert discord-ivy-agent to standalone bridge.py."""
    return [
        f"cd {shlex.quote(ivy_dir)}",
        (
            "if [ -f docker-compose.yml.pre-unification.bak ]; then "
            "cp -f docker-compose.yml.pre-unification.bak docker-compose.yml; "
            "else cp -f docker-compose.rollback.yml docker-compose.yml; fi"
        ),
        f"sudo /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate",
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
        )
        validation = validate_ivy_compose_yaml(rollback_yml, mode="rollback")
        rollback_plan = _build_rollback_plan(ivy_dir)
        files = {f"{ivy_dir}/docker-compose.yml": rollback_yml}

        if not validation["ok"]:
            return {
                "ok": False,
                "dry_run": effective_dry_run,
                "action": "rollback",
                "host": nas_config.HOST_2_IP,
                "ivy_dir": ivy_dir,
                "validation": validation,
                "rollback_plan": rollback_plan,
                "files": files,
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
            "import base64, pathlib, shutil\n"
            f"ivy_dir = pathlib.Path({ivy_dir!r})\n"
            "ivy_dir.mkdir(parents=True, exist_ok=True)\n"
            "bak = ivy_dir / 'docker-compose.yml.pre-unification.bak'\n"
            "compose_p = ivy_dir / 'docker-compose.yml'\n"
            "if bak.exists():\n"
            "    shutil.copy2(bak, compose_p)\n"
            "    print('ROLLBACK_RESTORED_BACKUP')\n"
            "else:\n"
            f"    compose_p.write_text(base64.b64decode({encoded!r}).decode('utf-8'), encoding='utf-8')\n"
            "    print('ROLLBACK_WROTE_STANDALONE')\n"
        )
        remote_cmd = f"python3 -c {json.dumps(remote_py)}"
        if start_container:
            remote_cmd += (
                f" && cd {shlex.quote(ivy_dir)} && "
                f"sudo /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate"
            )
        res = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=60)
        if isinstance(res, tuple):
            rc, out, err = res
        else:
            rc = getattr(res, "returncode", 1)
            out = getattr(res, "stdout", "")
            err = getattr(res, "stderr", "")
        ok = rc == 0 and ("ROLLBACK_RESTORED_BACKUP" in (out or "") or "ROLLBACK_WROTE_STANDALONE" in (out or ""))
        return {
            "ok": ok,
            "dry_run": False,
            "action": "rollback",
            "returncode": rc,
            "stdout": (out or "").strip(),
            "stderr": (err or "").strip(),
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
    )
    compose_yml = files[f"{ivy_dir}/docker-compose.yml"]
    validation = validate_ivy_compose_yaml(compose_yml, mode="unified")
    rollback_plan = _build_rollback_plan(ivy_dir)

    if not validation["ok"]:
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "action": "cutover",
            "host": nas_config.HOST_2_IP,
            "ivy_dir": ivy_dir,
            "validation": validation,
            "rollback_plan": rollback_plan,
            "files": files,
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
        "import base64, json, pathlib, shutil\n"
        f"zero_dir = pathlib.Path({d_root!r}) / 'discord-agy-agent'\n"
        f"ivy_dir = pathlib.Path({ivy_dir!r})\n"
        "ivy_dir.mkdir(parents=True, exist_ok=True)\n"
        "compose_p = ivy_dir / 'docker-compose.yml'\n"
        "bak_p = ivy_dir / 'docker-compose.yml.pre-unification.bak'\n"
        "if compose_p.exists() and not bak_p.exists():\n"
        "    shutil.copy2(compose_p, bak_p)\n"
        f"data = json.loads(base64.b64decode({payload_b64!r}).decode('utf-8'))\n"
        "for fpath, b64_txt in data.items():\n"
        "    p = pathlib.Path(fpath)\n"
        "    p.parent.mkdir(parents=True, exist_ok=True)\n"
        "    p.write_text(base64.b64decode(b64_txt).decode('utf-8'), encoding='utf-8')\n"
        "ws_tools = zero_dir / 'workspace' / 'tools'\n"
        "app_dir = zero_dir / 'app'\n"
        "if ws_tools.exists() and app_dir.exists():\n"
        "    for src in sorted(ws_tools.glob('bridge*.py')):\n"
        "        dst = app_dir / src.name\n"
        "        try:\n"
        "            if dst.is_symlink() and not dst.exists():\n"
        "                dst.unlink()\n"
        "            if not dst.is_symlink():\n"
        "                shutil.copy2(src, dst)\n"
        "        except Exception:\n"
        "            pass\n"
        "env_p = ivy_dir / '.env'\n"
        "def_p = ivy_dir / '.env.defaults'\n"
        "if not env_p.exists() and def_p.exists():\n"
        "    env_p.write_text(def_p.read_text(encoding='utf-8'), encoding='utf-8')\n"
        "print('STAGED_OK')\n"
    )
    remote_cmd = f"python3 -c {json.dumps(remote_py)}"
    if start_container:
        remote_cmd += (
            f" && cd {shlex.quote(ivy_dir)} && "
            f"sudo /usr/local/bin/docker compose -f {shlex.quote(ivy_dir)}/docker-compose.yml up -d --force-recreate"
        )

    res = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=60)
    if isinstance(res, tuple):
        rc, out, err = res
    else:
        rc = getattr(res, "returncode", 1)
        out = getattr(res, "stdout", "")
        err = getattr(res, "stderr", "")
    ok = rc == 0 and "STAGED_OK" in (out or "")
    return {
        "ok": ok,
        "dry_run": False,
        "action": "cutover",
        "returncode": rc,
        "stdout": (out or "").strip(),
        "stderr": (err or "").strip(),
        "ivy_dir": ivy_dir,
        "validation": validation,
        "rollback_plan": rollback_plan,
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
        "--docker-root",
        default=None,
        help="Override Host 2 Docker root path.",
    )
    parser.add_argument(
        "--baseball-dir",
        default=None,
        help="Override Host 2 baseball directory mount path.",
    )
    args = parser.parse_args(argv)

    dry_run = True if args.dry_run else (not args.apply)
    result = provision_ivy_on_host2(
        apply=args.apply,
        dry_run=dry_run,
        rollback=args.rollback,
        start_container=args.start,
        docker_root=args.docker_root,
        baseball_dir=args.baseball_dir,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
