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

import os
import re
import time
from dataclasses import dataclass, field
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
STALLED_WINDOW_SECS = 10 * 60     # touched more recently than this (but not
                                   # within RUNNING_WINDOW_SECS) -> "stalled":
                                   # it was active a moment ago and then the
                                   # single most-recent file abruptly stopped
                                   # growing. Beyond this window we assume the
                                   # sub-agent simply finished (or the machine
                                   # has been idle) and call it "idle" — that
                                   # is the normal, common case and NOT an
                                   # error state.
ERROR_SCAN_WINDOW_SECS = 5 * 60   # only grep files touched in the last 5 min
RATE_LIMIT_LINE_THRESHOLD = 25    # >this many 429/529 hits -> rate_limited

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


def classify_health(
    agent_age_secs: Optional[float],
    rate_limit_hits: int,
    billing_hits: int,
    auth_hits: int,
) -> str:
    """Priority: billing > auth > stalled > rate_limited > running > idle."""
    if billing_hits > 0:
        return HEALTH_BILLING
    if auth_hits > 0:
        return HEALTH_AUTH
    if agent_age_secs is not None and RUNNING_WINDOW_SECS < agent_age_secs <= STALLED_WINDOW_SECS:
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
    health = classify_health(agent_age, rl, billing, auth)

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
