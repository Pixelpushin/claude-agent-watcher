"""Core, UI-free scanning logic.

Watches ~/.claude/projects/**/subagents/**/agent-*.jsonl — the transcript files
Claude Code writes, one per background Agent/Workflow (sub-agent) call, across
every project and session on the machine. There is no per-project or per-repo
concept here; this module only ever answers one question: "is any Claude Code
background sub-agent active right now, anywhere on this machine, and if not,
why not."

Nothing in this module is specific to any one project, repo, or user — it only
ever touches paths under $HOME, resolved at runtime.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

CLAUDE_PROJECTS_DIR = Path(os.path.expanduser("~/.claude/projects"))

# --- tunables -----------------------------------------------------------
# An agent transcript is written to (appended) roughly every few seconds to
# tens of seconds while that sub-agent is actively doing work (each tool
# call / model turn is a new line). Once a sub-agent finishes, its file just
# stops changing — there is no explicit "done" marker in the transcript or
# its sibling *.meta.json, so recency-of-mtime is the best liveness signal
# available (confirmed empirically: `lsof` does not reliably show these
# files as held open by the writing process, so we can't rely on that).
RUNNING_WINDOW_SECS = 90          # touched this recently -> actively running
# IMPORTANT, HONEST LIMITATION: Claude Code writes no explicit "this agent is
# done" marker into these transcripts. A sub-agent that finished normally and
# one that died mid-task look IDENTICAL from the outside: a burst of writes,
# then silence. There is no way to tell them apart from the filesystem alone.
# Given that, this threshold is set deliberately long — long enough that a
# real gap this size is genuinely unusual, not just "the normal pause between
# one agent finishing and the next one being dispatched" (which routinely
# runs several minutes on its own). Even so, treat "stalled" as a nudge to go
# check, not a confident diagnosis — see the notification copy in app.py.
STALLED_WINDOW_SECS = 30 * 60
ERROR_SCAN_WINDOW_SECS = 5 * 60   # only grep files touched in the last 5 min
RATE_LIMIT_LINE_THRESHOLD = 25    # >this many 429/529 hits -> rate_limited

# --- stall detection: cadence, not just a raw time window -----------------
# A pure "time since last write" window can't distinguish "was actively
# working and abruptly died" from "the last agent finished a while ago and
# nothing new has started since" — the second case is the NORMAL, common
# state (most of the time nothing is running) and must never be reported as
# "stalled". To tell them apart, we look at how quickly the file's last few
# lines were written relative to each other (its recent "cadence") before it
# went quiet. If it was writing every few seconds/tens of seconds right up
# until the last line, that's real evidence a task was actively in flight —
# an abrupt gap after that IS a meaningful stall signal. If the file has too
# few lines, or its own recent cadence was already slow/sparse, there's no
# evidence anything was "in flight" at all, so we do not call it stalled.
CADENCE_LOOKBACK_LINES = 6        # how many trailing lines to sample for cadence
CADENCE_ACTIVE_MAX_GAP_SECS = 60  # median inter-line gap must be under this to
                                   # count as "was in an active rhythm"
CADENCE_MIN_SAMPLES = 2           # need at least this many parsed timestamps

# Matched against raw transcript text, which is JSON-serialized and can
# contain arbitrary user/assistant prose (including, e.g., someone asking
# Claude to build error-handling code that itself *mentions* "429" or
# "billing_error" in a comment or string literal). To keep false positives
# low, these patterns require the shape of an actual structured API error
# (a JSON "status"/"type" field, or the literal Anthropic error message)
# rather than bare keyword mentions.
RATE_LIMIT_RE = re.compile(r'"status"\s*:\s*"?(429|529)|rate_limit_error|overloaded_error')
BILLING_RE = re.compile(r"credit balance is too low|insufficient_quota|\"type\"\s*:\s*\"billing_error\"", re.I)
AUTH_RE = re.compile(r'"type"\s*:\s*"authentication_error"|invalid x-api-key', re.I)

# Health states, in priority order (first match wins when multiple could apply).
HEALTH_BILLING = "billing_blocked"
HEALTH_AUTH = "auth_blocked"
HEALTH_STALLED = "stalled"
HEALTH_RATE_LIMITED = "rate_limited"
HEALTH_RUNNING = "running"
HEALTH_IDLE = "idle"

# States that should page the user (fire a notification) once, on transition in.
NEEDS_HUMAN = {HEALTH_BILLING, HEALTH_AUTH, HEALTH_STALLED}


@dataclass
class AgentFile:
    path: Path
    mtime: float


@dataclass
class Snapshot:
    health: str
    now: float
    newest_file: Optional[Path]
    newest_mtime: Optional[float]
    agent_age_secs: Optional[float]     # seconds since newest agent file was touched
    active_project: Optional[str]       # best-effort decoded readable path
    rate_limit_hits: int
    billing_hits: int
    auth_hits: int
    scanned_project_root_exists: bool
    checked_files: int = field(default=0)


def decode_project_dir(dirname: str) -> str:
    """Best-effort decode of Claude Code's flattened project-directory name
    back into a readable path, e.g. '-Users-foo-Documents-Github-bar' ->
    '/Users/foo/Documents/Github/bar'.

    Claude Code encodes a project's absolute path by replacing path
    separators with '-'. This is lossy — a literal '-' inside a real
    directory name (e.g. "aquaprime-sandbox") is indistinguishable from an
    encoded '/' — so this is a readable approximation for display purposes
    only, not a guaranteed-exact reverse mapping.
    """
    name = dirname[1:] if dirname.startswith("-") else dirname
    return "/" + name.replace("-", "/")


def _find_newest_agent_file(root: Path = CLAUDE_PROJECTS_DIR) -> tuple[Optional[Path], int]:
    """Return (newest agent-*.jsonl file under any */subagents/** dir, files_checked)."""
    newest_path: Optional[Path] = None
    newest_mtime = -1.0
    checked = 0
    if not root.is_dir():
        return None, 0
    for path in root.glob("*/*/subagents/**/agent-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        checked += 1
        if mtime > newest_mtime:
            newest_mtime = mtime
            newest_path = path
    return newest_path, checked


def _project_dir_for(agent_file: Path, root: Path) -> Optional[str]:
    try:
        rel = agent_file.relative_to(root)
    except ValueError:
        return None
    parts = rel.parts
    if not parts:
        return None
    return parts[0]


def _scan_fresh_files_for_errors(root: Path, now: float) -> tuple[int, int, int, int]:
    """Grep every agent-*.jsonl touched within ERROR_SCAN_WINDOW_SECS for the
    three API-error fingerprints. Returns (rate_limit_hits, billing_hits,
    auth_hits, files_scanned)."""
    rl = billing = auth = scanned = 0
    if not root.is_dir():
        return 0, 0, 0, 0
    for path in root.glob("*/*/subagents/**/agent-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if now - mtime > ERROR_SCAN_WINDOW_SECS:
            continue
        scanned += 1
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        rl += len(RATE_LIMIT_RE.findall(text))
        if BILLING_RE.search(text):
            billing += 1
        if AUTH_RE.search(text):
            auth += 1
    return rl, billing, auth, scanned


def _tail_lines(path: Path, n: int) -> list[str]:
    """Read the last n non-empty lines of a (potentially large) file cheaply,
    without loading the whole thing — these transcripts can be MBs. Reads in
    growing chunks from the end until n lines are found or the file start is
    reached."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    chunk = 8192
    data = b""
    with open(path, "rb") as f:
        pos = size
        while pos > 0 and data.count(b"\n") <= n:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
            chunk *= 2
    lines = [ln.decode("utf-8", errors="ignore") for ln in data.splitlines() if ln.strip()]
    return lines[-n:]


def _parse_ts(line: str) -> Optional[float]:
    """Extract the "timestamp" field (ISO 8601, e.g. 2026-08-23T04:52:14.020Z)
    from one transcript JSON line, as a unix epoch float. Returns None if the
    line isn't valid JSON or has no timestamp — both are treated as "no
    evidence", not an error."""
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    ts = obj.get("timestamp") if isinstance(obj, dict) else None
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def _was_in_active_rhythm(path: Path) -> bool:
    """True only if the file's trailing lines show a genuine tight write
    cadence (real evidence a task was actively mid-flight), not just a
    single isolated write. This is what turns "quiet for a while" into a
    meaningful stall signal instead of a guess."""
    lines = _tail_lines(path, CADENCE_LOOKBACK_LINES)
    timestamps = sorted(t for t in (_parse_ts(ln) for ln in lines) if t is not None)
    if len(timestamps) < CADENCE_MIN_SAMPLES:
        return False  # not enough evidence to claim it was "active"
    gaps = [b - a for a, b in zip(timestamps, timestamps[1:])]
    gaps.sort()
    median_gap = gaps[len(gaps) // 2]
    return median_gap <= CADENCE_ACTIVE_MAX_GAP_SECS


def classify_health(
    agent_age_secs: Optional[float],
    rate_limit_hits: int,
    billing_hits: int,
    auth_hits: int,
    newest_file: Optional[Path] = None,
) -> str:
    """Priority: billing > auth > stalled > rate_limited > running > idle.

    "stalled" additionally requires cadence evidence (see
    _was_in_active_rhythm) - being quiet for 90s-10min alone is NOT enough,
    since that's also just the normal gap between one agent finishing and
    the next one being dispatched. Without a file to check cadence on, we
    can never prove a stall, so we fall through to idle rather than guess.
    """
    if billing_hits > 0:
        return HEALTH_BILLING
    if auth_hits > 0:
        return HEALTH_AUTH
    if (
        agent_age_secs is not None
        and RUNNING_WINDOW_SECS < agent_age_secs <= STALLED_WINDOW_SECS
        and newest_file is not None
        and _was_in_active_rhythm(newest_file)
    ):
        return HEALTH_STALLED
    if rate_limit_hits > RATE_LIMIT_LINE_THRESHOLD:
        return HEALTH_RATE_LIMITED
    if agent_age_secs is not None and agent_age_secs <= RUNNING_WINDOW_SECS:
        return HEALTH_RUNNING
    return HEALTH_IDLE


def scan(root: Path = CLAUDE_PROJECTS_DIR) -> Snapshot:
    now = time.time()
    newest_path, checked = _find_newest_agent_file(root)
    newest_mtime = newest_path.stat().st_mtime if newest_path else None
    agent_age = (now - newest_mtime) if newest_mtime is not None else None

    active_project = None
    if newest_path is not None:
        raw = _project_dir_for(newest_path, root)
        if raw:
            active_project = decode_project_dir(raw)

    rl, billing, auth, _ = _scan_fresh_files_for_errors(root, now)
    health = classify_health(agent_age, rl, billing, auth, newest_path)

    return Snapshot(
        health=health,
        now=now,
        newest_file=newest_path,
        newest_mtime=newest_mtime,
        agent_age_secs=agent_age,
        active_project=active_project,
        rate_limit_hits=rl,
        billing_hits=billing,
        auth_hits=auth,
        scanned_project_root_exists=root.is_dir(),
        checked_files=checked,
    )
