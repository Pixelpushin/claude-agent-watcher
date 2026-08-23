# claude-agent-watcher

A tiny macOS menu bar app that watches [Claude Code](https://claude.com/claude-code)
background sub-agent activity — across **every** project and session on your
machine — so you're not just sitting there waiting for a "task complete"
notification with zero visibility in between.

**The problem it solves:** you dispatch a background `Agent`/`Workflow` call
(or several), tab away, and then have no idea whether it's still working, it
finished ages ago, or it's silently stuck on a rate limit / billing / auth
error until you happen to check back. This puts that state in your menu bar,
live.

![screenshot placeholder — menu bar icon + dropdown, not yet captured](docs/screenshot-placeholder.png)

## What it shows

A menu bar icon that reflects one of these states, updated every 10 seconds:

| State | Meaning |
|---|---|
| 🟢 running | A background sub-agent is actively writing output right now |
| ⚪ idle | No recent sub-agent activity — the normal, common state |
| 🛑 stalled | Was active moments ago, then abruptly went quiet — may be hung |
| ⚠️ throttled | Rate-limited (HTTP 429/529 seen in recent logs) — slow but alive |
| 💳 billing | LLM credit/quota error — blocked, needs you |
| 🔑 auth | API key / auth error — blocked, needs you |

Click the icon for a dropdown with the current status, which project's agent
was most recently active, how long ago that was, and a raw detail line (error
counts, files scanned).

A native macOS notification fires once per **transition into** `stalled`,
`billing`, or `auth` — not on every poll, so it won't spam you.

## How it works

Claude Code writes one transcript file per background sub-agent call to:

```
~/.claude/projects/<project>/<session>/subagents/**/agent-*.jsonl
```

This is standard Claude Code behavior on any machine, not tied to one user or
repo. This tool:

1. Finds the single most-recently-modified `agent-*.jsonl` file, system-wide,
   across every project — its mtime is the best available "something is
   working right now" signal (there's no explicit "done" marker in the
   transcript or its sibling `.meta.json`, and neither is a writer process
   reliably detectable via `lsof` — recency-of-mtime is what's actually
   available).
2. Classifies "running" vs. "idle" vs. "stalled" from how long ago that file
   was touched (see `RUNNING_WINDOW_SECS` / `STALLED_WINDOW_SECS` in
   `src/claude_agent_watcher/scanner.py` if you want to tune the thresholds —
   there's no fixed "expected duration" for a generic background agent, so
   this is a judgment call, documented in the code).
3. Greps `agent-*.jsonl` files touched in the last 5 minutes for `429`/`529`
   (rate limiting), `credit balance` / `insufficient_quota` / `billing_error`
   (billing), and `authentication_error` / `invalid x-api-key` (auth) to
   classify hard-blocked states.
4. Best-effort decodes the flattened project directory name (e.g.
   `-Users-you-code-myproject`) back into a readable path for display. This
   is inherently a lossy guess (Claude Code's own encoding can't be reversed
   exactly when a real directory name contains a literal `-`), shown for
   convenience only.

No commit counting, no per-project targets, no hardcoded paths — this only
ever answers "is a Claude Code background agent alive anywhere, and if not,
why."

**Known limitation:** the error-fingerprint scan is a substring match over
raw transcript text, scoped to files touched in the last 5 minutes. If you
ask Claude to work on something that itself discusses these exact error
identifiers (for example, a session building or documenting an error
detector like this one) it can trigger a false positive for that narrow
5-minute window. In ordinary day-to-day coding sessions this is rare.

## Requirements

- **macOS only.** This depends on [`rumps`](https://github.com/jaredks/rumps),
  a macOS-only menu bar toolkit (it wraps Cocoa/`NSStatusItem` via PyObjC).
  There is no Windows/Linux equivalent here.
- Python 3.9+
- Claude Code installed and used at least once (so `~/.claude/projects`
  exists) — the app runs fine with nothing there yet, it'll just show `idle`.

## Install

```bash
git clone https://github.com/Pixelpushin/claude-agent-watcher.git
cd claude-agent-watcher
./install.sh
```

This creates a local virtualenv (`.venv/`), installs the package into it, and
asks whether you want it registered as a `launchd` LaunchAgent so it starts
automatically at login and keeps running across reboots (`~/Library/LaunchAgents/com.pixelpushin.claude-agent-watcher.plist`).
Say no and it'll just print the path to run manually instead — nothing is
installed system-wide, and no personal paths are hardcoded (everything
resolves relative to `$HOME` at runtime).

Alternatively, install it as a normal Python package:

```bash
pip install .
claude-agent-watcher
```

## Uninstall

```bash
# If you installed the launchd service:
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.pixelpushin.claude-agent-watcher.plist
rm ~/Library/LaunchAgents/com.pixelpushin.claude-agent-watcher.plist

# Then just delete the clone (it's fully self-contained in .venv/):
rm -rf /path/to/claude-agent-watcher
```

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
python -m claude_agent_watcher
```

`src/claude_agent_watcher/scanner.py` has no dependency on `rumps` and can be
imported/tested standalone; `src/claude_agent_watcher/app.py` is the thin
menu bar UI layer on top of it.

## License

MIT — see [LICENSE](LICENSE).
