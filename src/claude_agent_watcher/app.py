"""macOS menu bar app: shows at a glance whether any Claude Code background
sub-agent is running, idle, stalled, or hitting an API error — anywhere on
the machine, across every project.

Polls the filesystem directly every POLL_INTERVAL_SECS (no separate poller
process / status file — a single small process is simpler to install and
reason about). Fires one native macOS notification per transition into a
state that needs a human (billing / auth / stalled), never on every poll.
"""
from __future__ import annotations

import subprocess
import time

import rumps

from . import scanner

POLL_INTERVAL_SECS = 10

TITLES = {
    scanner.HEALTH_RUNNING: "\U0001F7E2 running",       # green circle
    scanner.HEALTH_IDLE: "⚪ idle",                  # white circle
    scanner.HEALTH_STALLED: "\U0001F6D1 stalled",        # stop sign
    scanner.HEALTH_RATE_LIMITED: "⚠️ throttled",
    scanner.HEALTH_BILLING: "\U0001F4B3 billing",
    scanner.HEALTH_AUTH: "\U0001F511 auth",
}

STATE_LABELS = {
    scanner.HEALTH_RUNNING: "A background sub-agent is actively writing output",
    scanner.HEALTH_IDLE: "No background sub-agent activity recently (normal)",
    scanner.HEALTH_STALLED: "No sub-agent activity in a while, after a real burst of work — could be done, could be stuck. Worth a look, not a certainty.",
    scanner.HEALTH_RATE_LIMITED: "Rate-limited (429/529) — slow but alive",
    scanner.HEALTH_BILLING: "LLM billing/quota error — blocked, needs you",
    scanner.HEALTH_AUTH: "API key / auth error — blocked, needs you",
}

NOTIFY_COPY = {
    scanner.HEALTH_BILLING: ("Claude Agent Watcher: BILLING", "LLM credit/quota problem detected — a background agent is blocked."),
    scanner.HEALTH_AUTH: ("Claude Agent Watcher: AUTH", "API key / auth error detected — a background agent is blocked."),
    # Deliberately hedged: Claude Code writes no "done" marker into these
    # transcripts, so a finished agent and a stuck one look the same from
    # here. This can't promise something's wrong - only that it's worth a
    # glance. See scanner.STALLED_WINDOW_SECS for why the timing.
    scanner.HEALTH_STALLED: ("Claude Agent Watcher: no activity in a while", "A background sub-agent had a burst of activity, then went quiet. Might just be done — might be stuck. Worth checking."),
}


def _rel_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60}m"


def _notify(title: str, message: str) -> None:
    # osascript is used directly (rather than rumps.notification) because it
    # works reliably from an unsigned script without extra entitlements.
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{message}" with title "{title}" sound name "Basso"'],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass


class AgentWatcherApp(rumps.App):
    def __init__(self):
        super().__init__("\U0001F440 …", quit_button=None)
        self.menu = [
            rumps.MenuItem("Status"),
            rumps.MenuItem("Active project"),
            rumps.MenuItem("Last activity"),
            rumps.MenuItem("Detail"),
            None,
            rumps.MenuItem("Refresh now", callback=self.refresh),
            rumps.MenuItem("Quit", callback=rumps.quit_application),
        ]
        self._last_notified_health: str | None = None
        self.refresh(None)

    @rumps.timer(POLL_INTERVAL_SECS)
    def _tick(self, _sender):
        self.refresh(None)

    def refresh(self, _sender):
        snap = scanner.scan()
        self.title = TITLES.get(snap.health, snap.health)

        self.menu["Status"].title = f"Status: {STATE_LABELS.get(snap.health, snap.health)}"

        if snap.active_project:
            self.menu["Active project"].title = f"Active project: {snap.active_project}"
        else:
            self.menu["Active project"].title = "Active project: (none seen yet)"

        if snap.agent_age_secs is not None:
            self.menu["Last activity"].title = f"Last agent activity: {_rel_time(snap.agent_age_secs)} ago"
        else:
            self.menu["Last activity"].title = "Last agent activity: none found"

        detail_bits = []
        if not snap.scanned_project_root_exists:
            detail_bits.append("~/.claude/projects not found")
        if snap.rate_limit_hits:
            detail_bits.append(f"{snap.rate_limit_hits} rate-limit hits (5m)")
        if snap.billing_hits:
            detail_bits.append(f"{snap.billing_hits} billing-error files (5m)")
        if snap.auth_hits:
            detail_bits.append(f"{snap.auth_hits} auth-error files (5m)")
        self.menu["Detail"].title = "Detail: " + (", ".join(detail_bits) if detail_bits else f"{snap.checked_files} agent transcripts scanned")

        if snap.health in scanner.NEEDS_HUMAN and snap.health != self._last_notified_health:
            title, message = NOTIFY_COPY[snap.health]
            _notify(title, message)
        if snap.health not in scanner.NEEDS_HUMAN:
            self._last_notified_health = None
        else:
            self._last_notified_health = snap.health


def main():
    AgentWatcherApp().run()


if __name__ == "__main__":
    main()
