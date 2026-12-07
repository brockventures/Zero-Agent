# ruff: noqa
"""
bridge_stream.py — Stream Protocol, Event Ingestion & Session Transcript Harvesting.

Core Responsibilities:
1. Stream Parsing: Deterministic NDJSON event stream parser (`AgyStreamParser`)
   for `agy --output-format stream-json`.
2. Transcript Recovery: On-disk transcript parser (`harvest_transcript_response`)
   to salvage responses if output pipes are prematurely severed.
3. Command & Action Previews: Format tool and shell execution previews for status tickers.
4. Structured Error Triage: Parse and format `AGY_ERROR: {...}` payloads from model failures.
"""

from __future__ import annotations

from enum import Enum
import json
import os
import re
from pathlib import Path
from typing import Optional

from tools.bridge_safety import (
    classify_outbound_response,
    is_internal_cli_leak,
    is_silence_sentinel,
    strip_internal_cli_chatter,
    strip_trailing_silence_sentinels,
)


class TurnType(str, Enum):
    """Canonical turn types governing bridge stream & exit gates."""

    STANDARD_REPLY = "standard_reply"
    SILENT_BACKGROUND_WAIT = "silent_background_wait"
    HEARTBEAT_NOOP = "heartbeat_noop"
    BANANA_HANDOFF = "banana_handoff"
    STANDALONE_REACT = "standalone_react"


CANONICAL_TURN_TYPES: frozenset[str] = frozenset(t.value for t in TurnType)

_INTERMEDIATE_WAIT_PHRASES: tuple[str, ...] = (
    "no tools were called",
    "summary of accomplishments will be delivered",
    "will wait for it to finish",
    "i have launched the command",
    "completing silently",
    "executing silently",
)
_BANANA_HANDOFF_FENCE_RE = re.compile(r"```handoff\b", re.IGNORECASE)

GATE_TURN_TYPE_ALLOWLISTS: dict[str, frozenset[str]] = {
    "is_aborted_stream_stub": frozenset({TurnType.STANDARD_REPLY.value}),
    "reconcile_pre_wait_stub_discard": frozenset({
        TurnType.STANDARD_REPLY.value,
        TurnType.SILENT_BACKGROUND_WAIT.value,
    }),
    "reconcile_post_task_redraft_overlap": frozenset({TurnType.STANDARD_REPLY.value}),
    "reconcile_trailing_completion_stub_discard": frozenset({
        TurnType.STANDARD_REPLY.value,
        TurnType.SILENT_BACKGROUND_WAIT.value,
    }),
    "silent_background_wait_hold": frozenset({TurnType.SILENT_BACKGROUND_WAIT.value}),
    "heartbeat_noop_silence_emit": frozenset({TurnType.HEARTBEAT_NOOP.value}),
    "standalone_react_preserve": frozenset({TurnType.STANDALONE_REACT.value}),
    "substantive_outbound_emit": frozenset({
        TurnType.STANDARD_REPLY.value,
        TurnType.BANANA_HANDOFF.value,
        TurnType.STANDALONE_REACT.value,
    }),
}


def validate_gate_allowlists(
    registry: Optional[dict[str, frozenset[str]]] = None,
    canonical_types: frozenset[str] = CANONICAL_TURN_TYPES,
) -> dict[str, frozenset[str]]:
    """Validate that every declared stream/exit gate specifies a non-empty subset of canonical turn types."""
    reg = GATE_TURN_TYPE_ALLOWLISTS if registry is None else registry
    if not isinstance(reg, dict) or not reg:
        raise ValueError("GATE_TURN_TYPE_ALLOWLISTS must be a non-empty mapping.")
    for gate_name, allowed in reg.items():
        if not isinstance(allowed, (set, frozenset)) or not allowed:
            raise ValueError(f"Gate '{gate_name}' must declare a non-empty set of canonical turn types.")
        unknown = set(allowed) - set(canonical_types)
        if unknown:
            raise ValueError(f"Gate '{gate_name}' declares undeclared turn type(s): {sorted(unknown)}")
    return reg


def is_gate_allowed_for_turn_type(gate_name: str, turn_type: str) -> bool:
    """Return True iff gate_name is declared and governs turn_type. Fails closed on undeclared gates/types."""
    if gate_name not in GATE_TURN_TYPE_ALLOWLISTS:
        raise ValueError(f"Undeclared gate '{gate_name}' in GATE_TURN_TYPE_ALLOWLISTS.")
    allowed = GATE_TURN_TYPE_ALLOWLISTS[gate_name]
    if not allowed or not set(allowed).issubset(CANONICAL_TURN_TYPES):
        raise ValueError(f"Gate '{gate_name}' has invalid allowlist: {allowed!r}")
    if turn_type not in CANONICAL_TURN_TYPES:
        raise ValueError(f"Undeclared turn_type '{turn_type}' (expected one of {sorted(CANONICAL_TURN_TYPES)}).")
    return turn_type in allowed


def classify_turn_type(
    text: Optional[str] = None,
    *,
    has_pending_background_task: bool = False,
    has_active_tool: bool = False,
    is_explicit_silence: bool = False,
    turn_type: Optional[str] = None,
) -> str:
    """Deterministically classify a stream/transcript turn into a canonical TurnType value."""
    if turn_type is not None:
        norm = str(turn_type).strip()
        if norm not in CANONICAL_TURN_TYPES:
            raise ValueError(f"Undeclared turn_type '{turn_type}' (expected one of {sorted(CANONICAL_TURN_TYPES)}).")
        return norm

    if has_pending_background_task or has_active_tool:
        return TurnType.SILENT_BACKGROUND_WAIT.value

    raw = text.strip() if isinstance(text, str) else ""
    low = raw.lower()
    if raw and any(phrase in low for phrase in _INTERMEDIATE_WAIT_PHRASES):
        return TurnType.SILENT_BACKGROUND_WAIT.value

    if is_silence_sentinel(raw) or (is_explicit_silence and not raw):
        return TurnType.HEARTBEAT_NOOP.value

    if raw:
        cls = classify_outbound_response(raw, mode="home")
        if cls.kind == "react_only":
            return TurnType.STANDALONE_REACT.value
        if cls.kind == "silent":
            return TurnType.HEARTBEAT_NOOP.value
        if raw.startswith("🍌") or _BANANA_HANDOFF_FENCE_RE.search(raw):
            return TurnType.BANANA_HANDOFF.value

    return TurnType.STANDARD_REPLY.value


validate_gate_allowlists()


def format_command_preview(cmd_raw: str, max_len: int = 80) -> str:
    """Format command string for Discord status previews, stripping SSH boilerplate and showing host."""
    lines_list = cmd_raw.strip().splitlines()
    first_line = lines_list[0].strip() if lines_list else ""
    host_1 = os.environ.get("NAS_HOST_1_IP", "127.0.0.1")
    host_2 = os.environ.get("NAS_HOST_2_IP", "127.0.0.1")

    if first_line.startswith("ssh "):
        host_tag = ""
        if host_1 in first_line:
            host_tag = f"[{host_1}]"
        elif host_2 in first_line:
            host_tag = f"[{host_2}]"

        parts = re.split(rf"(?:{re.escape(host_1)}|{re.escape(host_2)})\s+", first_line, maxsplit=1)
        if len(parts) > 1:
            inner_cmd = parts[1].strip().strip('"').strip("'")
            snip = inner_cmd[:max_len]
            return f"Running {host_tag}: {snip}..."

    snip = first_line[:max_len]
    return f"Running: {snip}..."


_SHORT_STUB_LEN = 16
_PREFIX_FRAGMENT_MAX_LEN = 40
_TERMINAL_ENDINGS = (
    ".",
    "!",
    "?",
    "]",
    '."',
    '!"',
    '?"',
    ".'",
    "!'",
    "?'",
    ".)",
    "!)",
    "?)",
)
_DANGLING_SUFFIXES = (",", ":", ";", "—", "–", "-", "/", "\\", "(", "[", "{", "<", '"', "'")
_DANGLING_CONJUNCTION_RE = re.compile(
    r"(?:^|\s)(?:and|or|but|nor|so|yet|because|although|though|while|unless|until|whereas)\s*$",
    re.IGNORECASE,
)


def _has_closed_code_or_quotes(stripped: str) -> bool:
    """Return True if text ends with balanced code fences, inline backticks, or double quotes."""
    if stripped.endswith("```"):
        fence_count = stripped.count("```")
        return fence_count >= 2 and fence_count % 2 == 0
    if stripped.endswith("`") and not stripped.endswith("``"):
        tick_count = stripped.count("`")
        return tick_count >= 2 and tick_count % 2 == 0
    if stripped.endswith('"'):
        quote_count = stripped.count('"')
        return quote_count >= 2 and quote_count % 2 == 0
    if len(stripped) >= 3 and stripped.startswith("'") and stripped.endswith("'"):
        return stripped.count("'") == 2
    return False


def _has_dangling_structural_cutoff(stripped: str) -> bool:
    """Return True if a single-line unpunctuated prefix ends mid-clause or leaves a delimiter unclosed."""
    if stripped.endswith(_DANGLING_SUFFIXES):
        return True
    if _DANGLING_CONJUNCTION_RE.search(stripped):
        return True
    if stripped.count("```") % 2 == 1:
        return True
    if stripped.count("`") % 2 == 1:
        return True
    if stripped.count('"') % 2 == 1:
        return True
    for open_ch, close_ch in (("(", ")"), ("[", "]"), ("{", "}")):
        if stripped.count(open_ch) > stripped.count(close_ch):
            return True
    return False


def is_aborted_stream_stub(text: str, turn_type: Optional[str] = None) -> bool:
    """Return True if text is an unpunctuated single-line fragment from a stream interruption."""
    if not text or not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    try:
        resolved_tt = classify_turn_type(stripped, turn_type=turn_type)
    except ValueError:
        return True
    if not is_gate_allowed_for_turn_type("is_aborted_stream_stub", resolved_tt):
        return False
    if stripped.endswith(_TERMINAL_ENDINGS) or _has_closed_code_or_quotes(stripped):
        return False
    if "\n" in stripped:
        return False
    if len(stripped) < _SHORT_STUB_LEN:
        return True
    if len(stripped) < _PREFIX_FRAGMENT_MAX_LEN and _has_dangling_structural_cutoff(stripped):
        return True
    return False


def reconcile_step_segments(
    earlier: str,
    latest: str,
    is_interrupted: bool = False,
    earlier_turn_type: Optional[str] = None,
    latest_turn_type: Optional[str] = None,
) -> str:
    """Reconcile two consecutive agent response segments across a step boundary or stream interruption.

    Handles three recovery patterns:
    1. Full Redraft: The new step restarts from the beginning (matching opening line/prefix or subsuming earlier).
    2. Line/Bullet Restart: The new step restarts from the cut-off line or bullet at the end of `earlier`.
    3. Tail Continuation: The new step emits only the remaining tail after the cutoff (with suffix/prefix overlap dedup).
    """
    e_strip = (earlier or "").strip()
    l_strip = (latest or "").strip()
    e_tt = classify_turn_type(e_strip, turn_type=earlier_turn_type)
    l_tt = classify_turn_type(l_strip, turn_type=latest_turn_type)
    if is_interrupted and is_aborted_stream_stub(e_strip, turn_type=e_tt):
        return l_strip
    if not e_strip:
        return l_strip
    if not l_strip:
        return e_strip
    if e_tt == TurnType.HEARTBEAT_NOOP.value and l_tt != TurnType.HEARTBEAT_NOOP.value:
        return l_strip
    if l_tt == TurnType.HEARTBEAT_NOOP.value and e_tt != TurnType.HEARTBEAT_NOOP.value:
        return e_strip
    if is_internal_cli_leak(e_strip) and not is_internal_cli_leak(l_strip):
        return l_strip
    if is_internal_cli_leak(l_strip) and not is_internal_cli_leak(e_strip):
        return e_strip

    # Pre-system wait stub discard (only on declared turn types, never truncating banana_handoff/standalone_react)
    if (
        is_gate_allowed_for_turn_type("reconcile_pre_wait_stub_discard", e_tt)
        and (len(e_strip) < 40 or len(e_strip.split()) < 6)
        and len(l_strip) >= 80
        and len(l_strip) > len(e_strip) * 2
    ):
        return l_strip

    # 1. Full Redraft Detection: latest subsumes earlier or restarts with the same opening prefix/header
    if e_strip in l_strip or (len(e_strip) > 35 and e_strip[:35] in l_strip):
        return l_strip
    if l_strip in e_strip:
        return e_strip

    first_e_line = e_strip.splitlines()[0].strip()
    first_l_line = l_strip.splitlines()[0].strip()
    lead_status_re = r"^(?:done|added|updated|shipped|fixed|completed|handled|live|applied)\s*(?:—|--|-|:|,)\s*"
    norm_first_e = re.sub(lead_status_re, "", first_e_line, flags=re.IGNORECASE).strip()
    norm_first_l = re.sub(lead_status_re, "", first_l_line, flags=re.IGNORECASE).strip()
    if (
        (e_strip.startswith("🍌") and l_strip.startswith("🍌"))
        or (first_e_line and first_l_line and first_e_line == first_l_line)
        or (norm_first_e and norm_first_l and len(norm_first_e) >= 18 and norm_first_e[:24] == norm_first_l[:24])
        or (len(e_strip) >= 24 and len(l_strip) >= 24 and e_strip[:24] == l_strip[:24])
    ):
        return l_strip

    # 1b. Post-task redraft overlap detection (when earlier was a premature pre-completion draft)
    if (
        not is_interrupted
        and is_gate_allowed_for_turn_type("reconcile_post_task_redraft_overlap", e_tt)
        and len(e_strip) >= 40
        and len(l_strip) >= 60
    ):
        words_e = {w for w in re.findall(r"[a-z0-9_]{4,}", e_strip.lower())}
        words_l = {w for w in re.findall(r"[a-z0-9_]{4,}", l_strip.lower())}
        if len(words_e) >= 5 and len(words_l) >= 5:
            overlap_ratio = len(words_e & words_l) / float(min(len(words_e), len(words_l)))
            if overlap_ratio >= 0.45:
                return l_strip

    # Trailing generic task-completion stub discard
    if (
        is_gate_allowed_for_turn_type("reconcile_trailing_completion_stub_discard", l_tt)
        and any(
            k in l_strip.lower()
            for k in [
                "standing by",
                "no background tasks",
                "migrations and evaluations are complete",
                "evaluations are complete",
            ]
        )
        and len(e_strip) > len(l_strip) * 2
    ):
        return e_strip

    # 2. Line / Bullet Restart Detection (model restarted from the cut-off bullet/line at the tail of `earlier`)
    e_lines = earlier.rstrip().splitlines()
    if e_lines:
        last_e_line = e_lines[-1].strip()
        # Check if last line was cut off or shares a bullet/numbered prefix with the start of `l_strip`
        bullet_match_e = re.match(r"^([-*•]\s+(?:\*\*)?\d+\.|[-*•]\s+\*\*[^*]+\*\*|\d+\.\s+|###?\s+)", last_e_line)
        bullet_match_l = re.match(r"^([-*•]\s+(?:\*\*)?\d+\.|[-*•]\s+\*\*[^*]+\*\*|\d+\.\s+|###?\s+)", l_strip)
        if (
            (bullet_match_e and bullet_match_l and bullet_match_e.group(1) == bullet_match_l.group(1))
            or (len(last_e_line) >= 10 and l_strip.startswith(last_e_line[:10]))
        ):
            prefix_body = "\n".join(e_lines[:-1]).rstrip()
            return f"{prefix_body}\n{l_strip}" if prefix_body else l_strip

    # 3. Suffix/Prefix Overlap Deduplication (model backed up a few words/chars when continuing)
    max_ov = min(len(e_strip), len(l_strip), 300)
    for k in range(max_ov, 3, -1):
        if e_strip.endswith(l_strip[:k]):
            return e_strip + l_strip[k:]

    # 4. Mid-Sentence Tail Continuation (when interrupted or `earlier` lacks terminal punctuation)
    ends_incomplete = not e_strip.endswith((".", "!", "?", ":", "```", ")", "]", "*", "`", '"', "'"))
    if is_interrupted or ends_incomplete:
        if l_strip.startswith((".", ",", ";", ":", ")", "]")):
            return f"{e_strip}{l_strip}"
        if earlier.endswith("\n") or latest.startswith("\n"):
            return f"{e_strip}\n{l_strip}"
        return f"{e_strip} {l_strip}"

    return f"{e_strip}\n\n{l_strip}"


def harvest_transcript_response(
    conv_id: Optional[str],
    brain_base_dir: Optional[Path | str] = None,
    min_step_index: int = -1,
    turn_type: Optional[str] = None,
) -> Optional[str]:
    """Harvest completed response from transcript files if stdout was truncated or cut off.

    Enforces active turn boundary: stops immediately if a USER_INPUT or CHECKPOINT step is
    encountered (or if step_index <= min_step_index) before finding a substantive
    PLANNER_RESPONSE, preventing prior turn responses from ever being harvested or re-delivered.
    """
    if not conv_id:
        return None
    if turn_type is not None:
        try:
            explicit_tt = classify_turn_type(turn_type=turn_type)
        except ValueError:
            return None
        if is_gate_allowed_for_turn_type("silent_background_wait_hold", explicit_tt):
            return None
    base = Path(brain_base_dir) if brain_base_dir else Path("/root/.gemini/antigravity-cli/brain")
    brain_dir = base / str(conv_id) / ".system_generated" / "logs"
    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
        tpath = brain_dir / fname
        if not tpath.exists():
            continue
        try:
            with open(tpath, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            candidates: list[tuple[str, str]] = []
            post_interruption_count = 0
            saw_interruption = False
            hit_bg_completion_boundary = False
            for line in reversed(lines):
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    data = json.loads(line_s)
                    sidx = data.get("step_index")
                    if min_step_index >= 0 and sidx is not None and int(sidx) <= min_step_index:
                        break
                    step_type = data.get("type")
                    step_type_up = step_type.upper() if isinstance(step_type, str) else ""
                    source = data.get("source")
                    role = data.get("role")

                    # Turn boundary check: Never cross into prior conversation turns or checkpoints
                    if (
                        step_type in ("USER_INPUT", "CHECKPOINT", "user", "USER")
                        or source in ("USER_EXPLICIT", "USER")
                        or role in ("user", "USER")
                    ):
                        break

                    if step_type_up == "SYSTEM_MESSAGE" and _is_background_task_completion(line_s):
                        hit_bg_completion_boundary = True
                        break

                    if step_type == "ERROR_MESSAGE" or "stream was interrupted" in line_s.lower():
                        saw_interruption = True
                        continue

                    if step_type == "PLANNER_RESPONSE":
                        # Intermediate steps with tool calls are pre-tool scratchpad chatter, not final responses
                        if data.get("tool_calls"):
                            continue
                        content = data.get("content")
                        if content and isinstance(content, str) and content.strip():
                            stripped = content.strip()
                            cand_tt = classify_turn_type(stripped, turn_type=turn_type)
                            if is_gate_allowed_for_turn_type("silent_background_wait_hold", cand_tt):
                                continue
                            if is_internal_cli_leak(stripped):
                                continue

                            if saw_interruption:
                                out_tok = data.get("output_tokens")
                                if (
                                    (
                                        cand_tt != TurnType.STANDALONE_REACT.value
                                        and out_tok is not None
                                        and int(out_tok) <= 2
                                    )
                                    or is_aborted_stream_stub(stripped, turn_type=cand_tt)
                                ):
                                    continue
                                if (
                                    post_interruption_count == 0
                                    and cand_tt == TurnType.STANDARD_REPLY.value
                                    and len(stripped) < 40
                                ):
                                    continue
                            else:
                                post_interruption_count += 1

                            candidates.append((stripped, cand_tt))
                except Exception:
                    continue

            if not candidates:
                if hit_bg_completion_boundary:
                    return None
                continue

            if saw_interruption and post_interruption_count == 0:
                if all(
                    tt == TurnType.STANDARD_REPLY.value and len(c) < 40
                    for c, tt in candidates
                ):
                    return None

            if len(candidates) == 1:
                return candidates[0][0]

            # Reconcile candidates in chronological order (oldest to newest within active turn)
            chronological = list(reversed(candidates))
            reconciled, prev_tt = chronological[0]
            for nxt, nxt_tt in chronological[1:]:
                reconciled = reconcile_step_segments(
                    reconciled,
                    nxt,
                    is_interrupted=saw_interruption,
                    earlier_turn_type=prev_tt,
                    latest_turn_type=nxt_tt,
                )
                prev_tt = classify_turn_type(reconciled, turn_type=turn_type)
            return reconciled
        except Exception as e:
            print(f"[BridgeStream] Error reading transcript {tpath}: {e}")
    return None


_TRANSCRIPT_TAIL_BYTES = 65536


def _read_transcript_tail_lines(tpath: Path, max_bytes: int = _TRANSCRIPT_TAIL_BYTES) -> list[str]:
    """Read the last max_bytes of a transcript file, dropping any partial leading line if truncated."""
    with open(tpath, "rb") as f:
        f.seek(0, 2)
        fsize = f.tell()
        if fsize <= max_bytes:
            f.seek(0)
            raw = f.read()
            text = raw.decode("utf-8", errors="replace")
            return text.splitlines()
        f.seek(fsize - max_bytes)
        raw = f.read()
        nl_idx = raw.find(b"\n")
        if nl_idx != -1:
            raw = raw[nl_idx + 1 :]
        text = raw.decode("utf-8", errors="replace")
        return text.splitlines()


def _extract_step_index_from_lines(lines: list[str]) -> Optional[int]:
    """Extract the highest step_index scanning backwards through JSONL lines."""
    for line in reversed(lines):
        line_s = line.strip()
        if not line_s:
            continue
        try:
            data = json.loads(line_s)
            sidx = data.get("step_index")
            if sidx is not None:
                return int(sidx)
        except Exception:
            continue
    return None


def get_latest_transcript_step_index(
    conv_id: Optional[str],
    brain_base_dir: Optional[Path | str] = None,
) -> int:
    """Return the highest step_index currently recorded in the session transcript, or -1."""
    if not conv_id:
        return -1
    base = Path(brain_base_dir) if brain_base_dir else Path("/root/.gemini/antigravity-cli/brain")
    brain_dir = base / str(conv_id) / ".system_generated" / "logs"

    existing_paths: list[Path] = []
    best_tail_idx = -1
    for fname in ("transcript.jsonl", "transcript_full.jsonl"):
        tpath = brain_dir / fname
        if not tpath.exists():
            continue
        existing_paths.append(tpath)
        try:
            tail_lines = _read_transcript_tail_lines(tpath, max_bytes=32768)
            sidx = _extract_step_index_from_lines(tail_lines)
            if sidx is not None and sidx > best_tail_idx:
                best_tail_idx = sidx
        except Exception:
            continue

    if best_tail_idx >= 0:
        return best_tail_idx

    for tpath in existing_paths:
        try:
            if tpath.stat().st_size <= 32768:
                continue
            with open(tpath, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            sidx = _extract_step_index_from_lines(lines)
            if sidx is not None:
                return sidx
        except Exception:
            continue
    return -1


def check_transcript_turn_status(
    conv_id: Optional[str],
    min_step_index: int = -1,
    brain_base_dir: Optional[Path | str] = None,
    turn_type: Optional[str] = None,
) -> dict:
    """Inspect transcript to determine if the active turn has concluded or is waiting on a tool/task."""
    if turn_type is not None:
        try:
            classify_turn_type(turn_type=turn_type)
        except ValueError:
            return {"is_complete": False, "content": None, "reason": "undeclared_turn_type", "turn_type": turn_type}
    if not conv_id:
        return {"is_complete": False, "content": None, "reason": "no_conv_id"}
    base = Path(brain_base_dir) if brain_base_dir else Path("/root/.gemini/antigravity-cli/brain")
    brain_dir = base / str(conv_id) / ".system_generated" / "logs"
    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
        tpath = brain_dir / fname
        if not tpath.exists():
            continue
        try:
            lines = _read_transcript_tail_lines(tpath)
            saw_interruption = False
            interrupted_sidx = None
            empty_or_leak_sidx = None
            for line in reversed(lines):
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    data = json.loads(line_s)
                    sidx = data.get("step_index")
                    if min_step_index >= 0 and sidx is not None and int(sidx) <= min_step_index:
                        return {"is_complete": False, "content": None, "reason": "stale_prior_turn_step", "step_index": sidx}
                    stype = data.get("type")
                    stype_up = stype.upper() if isinstance(stype, str) else ""
                    source = data.get("source")
                    role = data.get("role")

                    if (
                        stype in ("USER_INPUT", "CHECKPOINT", "user", "USER")
                        or source in ("USER_EXPLICIT", "USER")
                        or role in ("user", "USER")
                    ):
                        if saw_interruption:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "stream_interrupted",
                                "step_index": interrupted_sidx or sidx,
                            }
                        if empty_or_leak_sidx is not None:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "empty_or_leak_content",
                                "step_index": empty_or_leak_sidx,
                            }
                        return {"is_complete": False, "content": None, "reason": "user_input_boundary"}

                    if stype_up == "SYSTEM_MESSAGE" and _is_background_task_completion(line_s):
                        if saw_interruption:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "stream_interrupted",
                                "step_index": interrupted_sidx or sidx,
                            }
                        if empty_or_leak_sidx is not None:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "empty_or_leak_content",
                                "step_index": empty_or_leak_sidx,
                            }
                        return {
                            "is_complete": False,
                            "content": None,
                            "has_active_tool": True,
                            "reason": "task_wakeup_pending",
                            "step_index": sidx,
                        }

                    if stype == "ERROR_MESSAGE" or "stream was interrupted" in line_s.lower():
                        saw_interruption = True
                        interrupted_sidx = sidx
                        continue

                    if stype == "PLANNER_RESPONSE":
                        if saw_interruption:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "stream_interrupted",
                                "step_index": sidx,
                            }

                        tool_calls = data.get("tool_calls", [])
                        if tool_calls:
                            return {
                                "is_complete": False,
                                "content": None,
                                "has_active_tool": True,
                                "reason": "tool_calls_pending",
                                "tool_count": len(tool_calls),
                                "step_index": sidx,
                                "turn_type": TurnType.SILENT_BACKGROUND_WAIT.value,
                            }

                        content = (data.get("content") or "").strip()
                        turn_tt = classify_turn_type(content, turn_type=turn_type)

                        if is_gate_allowed_for_turn_type("heartbeat_noop_silence_emit", turn_tt):
                            return {
                                "is_complete": True,
                                "content": "[NO_REPLY]",
                                "step_index": sidx,
                                "reason": "no_reply",
                                "turn_type": turn_tt,
                            }

                        if is_gate_allowed_for_turn_type("silent_background_wait_hold", turn_tt):
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "intermediate_task_wait",
                                "step_index": sidx,
                                "turn_type": turn_tt,
                            }

                        if content and is_gate_allowed_for_turn_type("standalone_react_preserve", turn_tt):
                            return {
                                "is_complete": True,
                                "content": content,
                                "step_index": sidx,
                                "reason": "complete",
                                "turn_type": turn_tt,
                            }

                        cleaned_test = strip_internal_cli_chatter(content).strip() if content else ""
                        if (
                            content
                            and is_gate_allowed_for_turn_type("substantive_outbound_emit", turn_tt)
                            and not is_aborted_stream_stub(content, turn_type=turn_tt)
                            and not is_internal_cli_leak(content)
                            and cleaned_test
                            and not is_internal_cli_leak(cleaned_test)
                        ):
                            return {
                                "is_complete": True,
                                "content": content,
                                "step_index": sidx,
                                "reason": "complete",
                                "turn_type": turn_tt,
                            }
                        empty_or_leak_sidx = sidx
                        continue

                    if stype in ("GENERIC", "tool"):
                        if saw_interruption:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "stream_interrupted",
                                "step_index": interrupted_sidx or sidx,
                            }
                        if empty_or_leak_sidx is not None:
                            return {
                                "is_complete": False,
                                "content": None,
                                "reason": "empty_or_leak_content",
                                "step_index": empty_or_leak_sidx,
                            }
                        return {
                            "is_complete": False,
                            "content": None,
                            "has_active_tool": True,
                            "reason": "tool_output_pending",
                            "step_index": sidx,
                        }
                except Exception:
                    continue

            if saw_interruption:
                return {
                    "is_complete": False,
                    "content": None,
                    "reason": "stream_interrupted",
                    "step_index": interrupted_sidx,
                }
            if empty_or_leak_sidx is not None:
                return {
                    "is_complete": False,
                    "content": None,
                    "reason": "empty_or_leak_content",
                    "step_index": empty_or_leak_sidx,
                }
        except Exception as e:
            print(f"[BridgeStream] Error checking transcript status {tpath}: {e}")
    return {"is_complete": False, "content": None, "reason": "no_entries"}


def _is_background_task_launch(payload_str: str) -> bool:
    """Return True if a serialized tool step/event indicates a non-daemon background task launch."""
    if not payload_str or not isinstance(payload_str, str):
        return False
    low = payload_str.lower()
    if re.search(r'\\?"is_?daemon\\?"\s*:\s*true\b', low):
        return False
    return (
        "tool is running as a background task" in low
        or "running as a background task with task id" in low
        or ("background task" in low and "task id" in low)
    )


def _is_background_task_completion(payload_str: str) -> bool:
    """Return True if a serialized system_message step/event indicates background task/subagent completion."""
    if not payload_str or not isinstance(payload_str, str):
        return False
    low = payload_str.lower()
    return any(
        marker in low
        for marker in (
            "task id",
            "finished with result",
            "/task-",
            "sender=",
            "a subagent has completed",
            "an async",
            "background task",
        )
    )


def _has_system_message_text(payload: dict) -> bool:
    """Return True if a system_message/system payload contains any non-empty text field."""
    if not isinstance(payload, dict):
        return False
    for key in ("content", "text", "text_delta", "message", "body", "summary"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, dict) and _has_system_message_text(val):
            return True
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    return True
                if isinstance(item, dict) and _has_system_message_text(item):
                    return True
    nested = payload.get("system_message")
    if isinstance(nested, dict) and _has_system_message_text(nested):
        return True
    return False


_STALE_WAIT_NARRATION_PHRASES: tuple[str, ...] = (
    "waiting for",
    "waiting on",
    "in the background",
    "pausing tool calls",
    "will wait for it",
    "launched the",
    "standing by",
    "stand by",
    "hold on",
    "hang tight",
    "one moment",
    "just a moment",
    "just a sec",
)

_INTERIM_PROGRESSIVE_WAIT_RE = re.compile(
    r"^(?:"
    r"(?:i(?:'m| am|'ll| will)\s+(?:going to\s+)?)?"
    r"(?:running|checking|starting|launching|kicking off|executing|polling|monitoring|scanning|testing|verifying|investigating|looking into)"
    r"[^.!?\n]*(?:\b(?:right\s+)?now\b|\.\.\.)\s*\.?$"
    r"|(?:let me|i(?:'m| am)\s+going to)\s+(?:check|run|verify|test|inspect|scan|look\s+into)\b[^.!?\n]*\.?$"
    r")",
    re.IGNORECASE,
)


def _is_stale_wait_narration(text: Optional[str]) -> bool:
    """Return True for short (< 200 char) single-block interim wait narration."""
    if not text or not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped or "\n\n" in stripped or len(stripped) >= 200:
        return False
    low = stripped.lower()
    if any(phrase in low for phrase in _INTERMEDIATE_WAIT_PHRASES):
        return True
    if any(phrase in low for phrase in _STALE_WAIT_NARRATION_PHRASES):
        return True
    return bool(_INTERIM_PROGRESSIVE_WAIT_RE.match(stripped))


class AgyStreamParser:
    """Deterministic state-machine parser for agy stream-json output."""

    def __init__(self, conv_id: Optional[str] = None):
        self.conv_id = conv_id
        self.accumulated_segment: list[str] = []
        self.last_substantive_response: str = ""
        self.interrupted_draft: str = ""
        self.final_result_response: str = ""
        self.error_response: str = ""
        self.is_explicit_silence: bool = False
        self.current_agent_step_index: Optional[int] = None
        self.last_agent_step_index: Optional[int] = None
        self.step_jump_before_current: bool = False
        self._discard_prior_on_replacement: bool = False
        self.interrupted_since_last_step: bool = False
        self.deferred_ack_text: str = ""
        self.has_pending_background_task: bool = False
        self._preserved_pre_wakeup_response: str = ""

    def _capture_deferred_ack(self) -> None:
        """Capture preliminary finding ending with [[defer]] before accumulated segment is cleared for a tool."""
        curr = "".join(self.accumulated_segment).strip()
        if "[[defer]]" in curr.lower() and not self.deferred_ack_text:
            cleaned = re.sub(r"\[\[defer\]\]", "", curr, flags=re.IGNORECASE).strip()
            cleaned = strip_internal_cli_chatter(cleaned)
            if cleaned and not self._is_silence_or_placeholder(cleaned):
                self.deferred_ack_text = cleaned

    def pop_deferred_ack(self) -> str:
        """Return and clear deferred ack text captured before a tool execution."""
        ack = self.deferred_ack_text
        self.deferred_ack_text = ""
        return ack

    @staticmethod
    def _strip_defer_tag(text: str) -> str:
        if not text:
            return ""
        if "[[defer]]" in text.lower():
            return re.sub(r"\[\[defer\]\]", "", text, flags=re.IGNORECASE).strip()
        return text.strip()

    def _clean_substantive_text(self, text: str, turn_type: Optional[str] = None) -> str:
        cleaned = self._strip_defer_tag(text)
        if not cleaned:
            return ""
        try:
            tt = classify_turn_type(cleaned, turn_type=turn_type)
        except ValueError:
            return ""
        if is_gate_allowed_for_turn_type("silent_background_wait_hold", tt):
            return ""
        if not is_gate_allowed_for_turn_type("substantive_outbound_emit", tt):
            return ""
        if is_gate_allowed_for_turn_type("standalone_react_preserve", tt):
            return cleaned
        stripped = strip_internal_cli_chatter(strip_trailing_silence_sentinels(cleaned)).strip()
        if not stripped or self._is_silence_or_placeholder(stripped):
            return ""
        return stripped

    def _is_preservable_substantive_response(self, text: str) -> bool:
        """Return True if text is a substantive user-facing reply (not silence, leak, or wait narration)."""
        cleaned = self._clean_substantive_text(text)
        if not cleaned:
            return False
        if self.interrupted_since_last_step and is_aborted_stream_stub(cleaned):
            return False
        if _is_stale_wait_narration(cleaned):
            return False
        return True

    def reset_pre_completion_draft(self, clear_pending_task: bool = False) -> None:
        """Discard premature response drafts emitted before an active background task or tool completed."""
        curr = "".join(self.accumulated_segment).strip()
        clean_last = (
            self._clean_substantive_text(self.last_substantive_response)
            if self._is_preservable_substantive_response(self.last_substantive_response)
            else ""
        )
        clean_curr = (
            self._clean_substantive_text(curr)
            if self._is_preservable_substantive_response(curr)
            else ""
        )
        if clean_last and clean_curr:
            candidate = reconcile_step_segments(
                clean_last,
                clean_curr,
                is_interrupted=self.interrupted_since_last_step,
            )
        else:
            candidate = clean_curr or clean_last
        if not candidate and self._is_preservable_substantive_response(self.final_result_response):
            candidate = self._clean_substantive_text(self.final_result_response)
        if candidate and self._is_preservable_substantive_response(candidate):
            self._preserved_pre_wakeup_response = candidate

        self.accumulated_segment.clear()
        self.last_substantive_response = ""
        self.interrupted_draft = ""
        self.final_result_response = ""
        self.is_explicit_silence = False
        self.current_agent_step_index = None
        self.last_agent_step_index = None
        self.step_jump_before_current = False
        self._discard_prior_on_replacement = False
        self.interrupted_since_last_step = False
        if clear_pending_task:
            self.has_pending_background_task = False

    @staticmethod
    def _is_silence_or_placeholder(text: str) -> bool:
        if not text or not isinstance(text, str):
            return True
        return classify_outbound_response(text, mode="home").kind in ("silent", "leak")

    def _rotate_accumulated_segment(self, interrupted: bool = False) -> None:
        """Rotate current accumulated_segment into interrupted_draft (if interrupted) or last_substantive_response."""
        curr = "".join(self.accumulated_segment).strip()
        if interrupted:
            self.final_result_response = ""
            if (
                curr
                and not self._is_silence_or_placeholder(curr)
                and not is_aborted_stream_stub(curr)
            ):
                if self.interrupted_draft and not self._is_silence_or_placeholder(self.interrupted_draft):
                    self.interrupted_draft = reconcile_step_segments(
                        self.interrupted_draft, curr, is_interrupted=True
                    )
                else:
                    self.interrupted_draft = curr
            self.accumulated_segment.clear()
            self.last_substantive_response = ""
            self.last_agent_step_index = None
            self.step_jump_before_current = False
            self._discard_prior_on_replacement = False
            self._preserved_pre_wakeup_response = ""
            self.interrupted_since_last_step = True
            return

        if curr and not self._is_silence_or_placeholder(curr):
            if self._is_preservable_substantive_response(curr):
                self._preserved_pre_wakeup_response = ""
            if self.last_substantive_response and not self._is_silence_or_placeholder(
                self.last_substantive_response
            ):
                self.last_substantive_response = reconcile_step_segments(
                    self.last_substantive_response,
                    curr,
                    is_interrupted=self.interrupted_since_last_step,
                )
            else:
                self.last_substantive_response = curr
        self.accumulated_segment.clear()

    def _reset_for_tool_event(self, payload: dict) -> None:
        """Clear pre-tool narration, rotated drafts, and step-jump tracking on tool execution."""
        self._capture_deferred_ack()
        self.accumulated_segment.clear()
        self.last_substantive_response = ""
        self.interrupted_draft = ""
        self.final_result_response = ""
        self.is_explicit_silence = False
        self.current_agent_step_index = None
        self.last_agent_step_index = None
        self.step_jump_before_current = False
        self._discard_prior_on_replacement = False
        self._preserved_pre_wakeup_response = ""
        if _is_background_task_launch(json.dumps(payload)):
            self.has_pending_background_task = True

    def _handle_system_event(self, payload: dict, kind: str) -> None:
        """Handle system_message/system/error step_update or top-level events consistently."""
        payload_str = json.dumps(payload).lower()
        is_int = (
            "interrupted" in payload_str
            or kind in ("error_message", "error")
            or payload.get("state") == "ERROR"
            or payload.get("type") == "ERROR_MESSAGE"
        )
        has_text = _has_system_message_text(payload)
        if not is_int and (
            _is_background_task_completion(payload_str)
            or (not has_text and self.has_pending_background_task)
        ):
            self.reset_pre_completion_draft(clear_pending_task=True)
        else:
            self._rotate_accumulated_segment(interrupted=is_int)
            self.current_agent_step_index = None
            if not is_int and not has_text and payload.get("state") == "DONE":
                self._discard_prior_on_replacement = True

    def process_event(self, event: dict) -> None:
        if not isinstance(event, dict):
            return

        ev_type = event.get("event") or event.get("type")

        # 1. Init event: extract conversation_id if present
        if ev_type == "init" or "conversation_id" in event:
            cid = event.get("conversation_id")
            if cid:
                self.conv_id = cid

        # 2. Result event: contains overall turn summary
        if ev_type == "result" or "result" in event:
            res = event.get("result", {})
            raw_res_text: Optional[str] = None
            if isinstance(res, dict):
                if res.get("response"):
                    raw_res_text = str(res["response"])
                if res.get("error"):
                    self.error_response = f"Error: {res.get('error')}"
                if res.get("conversation_id"):
                    self.conv_id = res["conversation_id"]
            elif isinstance(event.get("response"), str):
                raw_res_text = event["response"]

            if raw_res_text is not None:
                res_cls = classify_outbound_response(raw_res_text, mode="home")
                if res_cls.kind == "silent":
                    self.final_result_response = raw_res_text
                    self.is_explicit_silence = True
                elif not is_internal_cli_leak(raw_res_text):
                    self.final_result_response = raw_res_text
                    if self._is_preservable_substantive_response(raw_res_text):
                        self._preserved_pre_wakeup_response = ""
                        self.is_explicit_silence = False

        # 3. Step update event
        elif ev_type == "step_update" or "step_update" in event:
            step = event.get("step_update", {})
            if not isinstance(step, dict):
                return

            stype = step.get("step_type")
            tname = step.get("tool_name") or (step.get("tool_info") or {}).get("name")

            if (stype in ("tool",) or tname):
                # Tool execution: clear pre-tool narration, rotated drafts, and stale intermediate results
                self._reset_for_tool_event(step)

            elif stype in ("system_message", "system", "error_message", "error"):
                # Asynchronous system event or stream interruption
                self._handle_system_event(step, stype)

            elif stype == "agent_response":
                sidx = step.get("step_index")
                if sidx is not None:
                    try:
                        sidx_int = int(sidx)
                        if sidx_int != self.current_agent_step_index:
                            if self.current_agent_step_index is not None:
                                if self._discard_prior_on_replacement:
                                    curr_seg = "".join(self.accumulated_segment).strip()
                                    if curr_seg and not self._is_silence_or_placeholder(curr_seg):
                                        self.last_substantive_response = ""
                                        self.interrupted_draft = ""
                                        self._discard_prior_on_replacement = False
                                self._rotate_accumulated_segment(
                                    interrupted=self.interrupted_since_last_step
                                )
                            prev_sidx = (
                                self.current_agent_step_index
                                if self.current_agent_step_index is not None
                                else self.last_agent_step_index
                            )
                            self.step_jump_before_current = (
                                prev_sidx is not None and (sidx_int - prev_sidx) >= 2
                            )
                            self.current_agent_step_index = sidx_int
                            self.last_agent_step_index = sidx_int
                    except (ValueError, TypeError):
                        pass

                delta = step.get("text_delta") or step.get("text") or step.get("content")
                if delta and isinstance(delta, str):
                    self.accumulated_segment.append(delta)

                if step.get("state") == "DONE":
                    curr = "".join(self.accumulated_segment).strip()
                    if curr:
                        cls = classify_outbound_response(curr, mode="home")
                        self.is_explicit_silence = cls.kind in ("silent", "leak")
                        if self._is_preservable_substantive_response(curr):
                            self._preserved_pre_wakeup_response = ""

        elif ev_type in ("tool", "tool_call", "tool_use"):
            self._reset_for_tool_event(event)

        elif ev_type in ("system_message", "system", "error", "error_message"):
            self._handle_system_event(event, ev_type)

        elif ev_type in ("content", "message", "text", "delta"):
            content = event.get("content") or event.get("text") or event.get("delta")
            if content and isinstance(content, str):
                self.accumulated_segment.append(content)
                curr = "".join(self.accumulated_segment).strip()
                if curr and self._is_preservable_substantive_response(curr):
                    self._preserved_pre_wakeup_response = ""

    def process_line(self, line: str) -> bool:
        line_s = line.strip()
        if not line_s:
            return False

        # Find JSON boundaries
        start = line_s.find("{")
        end = line_s.rfind("}") + 1
        if start != -1 and end > start:
            json_substr = line_s[start:end]
            try:
                ev = json.loads(json_substr)
                self.process_event(ev)
                return True
            except Exception:
                decoder = json.JSONDecoder()
                idx = start
                parsed_any = False
                while idx < len(line_s):
                    while idx < len(line_s) and line_s[idx] != "{":
                        idx += 1
                    if idx >= len(line_s):
                        break
                    try:
                        ev, end_idx = decoder.raw_decode(line_s, idx)
                        self.process_event(ev)
                        parsed_any = True
                        idx = end_idx
                    except Exception:
                        idx += 1
                return parsed_any
        return False

    def classify_turn_type(self, fallback_result: str = "", turn_type: Optional[str] = None) -> str:
        """Classify the active parser state into a canonical TurnType."""
        curr = "".join(self.accumulated_segment).strip()
        if "[[defer]]" in curr.lower():
            curr = re.sub(r"\[\[defer\]\]", "", curr, flags=re.IGNORECASE).strip()
        frr = self.final_result_response.strip() or fallback_result.strip()
        if frr and "[[defer]]" in frr.lower():
            frr = re.sub(r"\[\[defer\]\]", "", frr, flags=re.IGNORECASE).strip()
        candidate = curr or self.last_substantive_response or self.interrupted_draft or frr
        return classify_turn_type(
            candidate,
            has_pending_background_task=self.has_pending_background_task,
            is_explicit_silence=self.is_explicit_silence,
            turn_type=turn_type,
        )

    def get_final_response(self, fallback_result: str = "", turn_type: Optional[str] = None) -> str:
        if turn_type is not None:
            try:
                explicit_tt = classify_turn_type(turn_type=turn_type)
            except ValueError:
                return ""
            if is_gate_allowed_for_turn_type("silent_background_wait_hold", explicit_tt):
                return ""
        elif self.has_pending_background_task:
            if is_gate_allowed_for_turn_type(
                "silent_background_wait_hold", TurnType.SILENT_BACKGROUND_WAIT.value
            ):
                return ""

        curr = "".join(self.accumulated_segment).strip()
        if "[[defer]]" in curr.lower():
            curr = re.sub(r"\[\[defer\]\]", "", curr, flags=re.IGNORECASE).strip()

        curr_tt = classify_turn_type(
            curr,
            is_explicit_silence=self.is_explicit_silence and not curr,
            turn_type=turn_type,
        )
        if curr and is_gate_allowed_for_turn_type("silent_background_wait_hold", curr_tt):
            return ""

        # Pre-compute and sanitize final result response from agy before reconciling segments
        frr = self.final_result_response.strip() or fallback_result.strip()
        if frr and "[[defer]]" in frr.lower():
            frr = re.sub(r"\[\[defer\]\]", "", frr, flags=re.IGNORECASE).strip()
        frr_tt = classify_turn_type(
            frr,
            is_explicit_silence=self.is_explicit_silence and not frr,
            turn_type=turn_type,
        )
        frr_cls = classify_outbound_response(frr, mode="home") if frr else None
        clean_frr = ""
        if (
            frr
            and frr_cls
            and frr_cls.kind not in ("silent", "leak")
            and not is_gate_allowed_for_turn_type("silent_background_wait_hold", frr_tt)
        ):
            if is_gate_allowed_for_turn_type("standalone_react_preserve", frr_tt):
                clean_frr = frr
            else:
                clean_frr = strip_internal_cli_chatter(strip_trailing_silence_sentinels(frr))
                if self._is_silence_or_placeholder(clean_frr) or is_internal_cli_leak(clean_frr):
                    clean_frr = ""

        preserved_prior = ""
        if self._preserved_pre_wakeup_response and self._is_preservable_substantive_response(
            self._preserved_pre_wakeup_response
        ):
            preserved_prior = self._clean_substantive_text(
                self._preserved_pre_wakeup_response, turn_type=turn_type
            )

        # Check if the current segment is an explicit silence request or internal CLI leak
        curr_cls = classify_outbound_response(curr, mode="home") if curr else None
        if curr_cls and curr_cls.kind in ("silent", "leak"):
            prior_is_preservable = self._is_preservable_substantive_response(
                self.last_substantive_response
            )
            if (
                (
                    self._discard_prior_on_replacement
                    and curr_cls.kind == "silent"
                    and not prior_is_preservable
                )
                or not self.last_substantive_response
                or self._is_silence_or_placeholder(self.last_substantive_response)
            ):
                if preserved_prior and (curr_cls.kind == "silent" or not clean_frr):
                    return preserved_prior
                return "[NO_REPLY]"

        clean_curr = ""
        if curr_cls and curr_cls.kind not in ("silent", "leak"):
            if is_gate_allowed_for_turn_type("standalone_react_preserve", curr_tt):
                clean_curr = curr
            else:
                clean_curr = strip_internal_cli_chatter(strip_trailing_silence_sentinels(curr))
                if self._is_silence_or_placeholder(clean_curr):
                    clean_curr = ""

        prior_draft = self.last_substantive_response or self.interrupted_draft
        if prior_draft and "[[defer]]" in prior_draft.lower():
            prior_draft = re.sub(r"\[\[defer\]\]", "", prior_draft, flags=re.IGNORECASE).strip()
        clean_last = ""
        last_tt = TurnType.STANDARD_REPLY.value
        if prior_draft and not self._is_silence_or_placeholder(prior_draft):
            last_tt = classify_turn_type(prior_draft, turn_type=turn_type)
            if is_gate_allowed_for_turn_type("standalone_react_preserve", last_tt):
                clean_last = prior_draft
            else:
                clean_last = strip_internal_cli_chatter(strip_trailing_silence_sentinels(prior_draft))
                if self._is_silence_or_placeholder(clean_last):
                    clean_last = ""

        # 1. Both prior draft (pre-interruption/pre-system-event) and current segment exist
        is_interrupted = self.interrupted_since_last_step or bool(self.interrupted_draft)
        if clean_last and clean_curr:
            if not is_interrupted:
                if self._discard_prior_on_replacement and is_gate_allowed_for_turn_type(
                    "substantive_outbound_emit", curr_tt
                ):
                    return re.sub(r"\[\[defer\]\]", "", clean_curr, flags=re.IGNORECASE).strip()
                if clean_frr:
                    norm_frr = " ".join(clean_frr.split())
                    norm_curr = " ".join(clean_curr.split())
                    norm_last = " ".join(clean_last.split())
                    if (
                        norm_frr == norm_curr
                        and norm_last not in norm_frr
                        and is_gate_allowed_for_turn_type("substantive_outbound_emit", curr_tt)
                    ):
                        return re.sub(r"\[\[defer\]\]", "", clean_curr, flags=re.IGNORECASE).strip()
            reconciled = reconcile_step_segments(
                clean_last,
                clean_curr,
                is_interrupted=is_interrupted,
                earlier_turn_type=last_tt,
                latest_turn_type=curr_tt,
            )
            return re.sub(r"\[\[defer\]\]", "", reconciled, flags=re.IGNORECASE).strip()

        # 2. Only current segment exists
        if clean_curr and is_gate_allowed_for_turn_type("substantive_outbound_emit", curr_tt):
            return re.sub(r"\[\[defer\]\]", "", clean_curr, flags=re.IGNORECASE).strip()

        # 3. Only last substantive response exists (not an uncompleted interrupted fragment)
        if self.last_substantive_response and clean_last and is_gate_allowed_for_turn_type("substantive_outbound_emit", last_tt):
            if self._discard_prior_on_replacement:
                if clean_frr and is_gate_allowed_for_turn_type("substantive_outbound_emit", frr_tt):
                    return re.sub(r"\[\[defer\]\]", "", clean_frr, flags=re.IGNORECASE).strip()
                if (
                    (self.is_explicit_silence or (frr_cls and frr_cls.kind == "silent"))
                    and not self._is_preservable_substantive_response(self.last_substantive_response)
                ):
                    return preserved_prior or "[NO_REPLY]"
            return re.sub(r"\[\[defer\]\]", "", clean_last, flags=re.IGNORECASE).strip()

        # 4. Check final result response from agy
        if frr and is_gate_allowed_for_turn_type("silent_background_wait_hold", frr_tt):
            return ""
        if self.interrupted_since_last_step and not clean_curr and not self.last_substantive_response:
            if is_aborted_stream_stub(frr, turn_type=frr_tt) or (self.interrupted_draft and frr == self.interrupted_draft.strip()):
                return ""
        if frr:
            if frr_cls and frr_cls.kind in ("silent", "leak"):
                if not self.last_substantive_response or self._is_silence_or_placeholder(
                    self.last_substantive_response
                ):
                    if preserved_prior:
                        return preserved_prior
                    return "[NO_REPLY]"
            if clean_frr and is_gate_allowed_for_turn_type("substantive_outbound_emit", frr_tt):
                return re.sub(r"\[\[defer\]\]", "", clean_frr, flags=re.IGNORECASE).strip()

        if self.is_explicit_silence or (
            turn_type is not None and is_gate_allowed_for_turn_type("heartbeat_noop_silence_emit", turn_type)
        ):
            if (
                self.is_explicit_silence
                and preserved_prior
                and not (
                    turn_type is not None
                    and is_gate_allowed_for_turn_type("heartbeat_noop_silence_emit", turn_type)
                )
            ):
                return preserved_prior
            return "[NO_REPLY]"

        if self.error_response:
            return self.error_response

        return ""


def parse_agy_error(text: str) -> Optional[dict]:
    """Extract and parse structured AGY_ERROR payload from output or stderr stream.

    The Antigravity CLI emits:
    AGY_ERROR: {"canonical_status":..., "code":..., "retryable":..., "error_id":..., "short_error":...}
    on stderr and exits with code 3 on agent/model API failures.
    """
    if not text:
        return None

    for line in text.splitlines():
        if "AGY_ERROR:" in line:
            payload_str = line.split("AGY_ERROR:", 1)[1].strip()
            try:
                data = json.loads(payload_str)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
            m = re.search(r"\{.*?\}", payload_str)
            if m:
                try:
                    data = json.loads(m.group(0))
                    if isinstance(data, dict):
                        return data
                except Exception:
                    pass
    return None


def format_agy_error_message(err: dict, elapsed_sec: int = 0, pid_str: str = "") -> str:
    """Format structured AGY_ERROR payload into an actionable Discord diagnostic."""
    canonical = err.get("canonical_status") or err.get("status") or "API_FAILURE"
    code = err.get("code") or err.get("http_code") or err.get("grpc_code") or ""
    retryable = err.get("retryable")
    error_id = err.get("error_id") or err.get("id") or ""
    msg = (
        err.get("short_error")
        or err.get("message")
        or err.get("error")
        or "Upstream model API failure"
    )

    header = "⚠️ **Model API Failure (CLI Exit Code 3):**"
    lines = [header, f"\n{msg}\n"]

    status_str = f"`{canonical}`"
    if code:
        status_str += f" (Code {code})"
    lines.append(f"• **Status:** {status_str}")

    if error_id:
        lines.append(f"• **Error ID:** `{error_id}`")
    if retryable is not None:
        lines.append(f"• **Retryable:** {'Yes' if retryable else 'No'}")
    if elapsed_sec:
        lines.append(f"• **Elapsed:** {elapsed_sec}s")
    if pid_str:
        lines.append(f"• **Process:** `{pid_str}`")

    return "\n".join(lines)
