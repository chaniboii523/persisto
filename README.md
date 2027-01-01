# persisto

A deadline-driven, verification-gated persistent development control plane for coding agents (skill + soul + hooks).

**English** · [한국어](README.ko.md)

> **Language note:** CLI output, hook prompts, `SKILL.md`, `SOUL.md`, `CHANGELOG.md`, and `SECURITY.md` are currently written in Korean.

`persisto` keeps agents cycling through **attempt → verify → record** until a real machine-checkable gate passes, a deadline expires, or a quota/iteration cap is hit. Rather than trying to replicate ChatGPT/Codex's built-in Persistent mode (which you can enable directly on supported Codex models via `/persistent` or `/goal`), it acts as an external control plane around any coding agent:

- **Verification gates over self-report:** Completion is determined by running a real command that must fail at start, and passing is revoked if the gate later fails.
- **Deadline & quota pacing:** Tracks wall-clock deadlines, attempt limits, stall counts, and usage-quota budgets across `explore` → `converge` → `verify` → `wrap-up` → `expired`.
- **Fail-closed guardrails & recovery:** Parses shell commands to block pushes, deploys, secret access, and self-tampering until a human runs `release`; provides non-destructive snapshots (`checkpoint` / `restore`).
- **Multi-agent support:** Full hook, guard, watchdog, and session-resume support for Claude Code, plus hook, guard, and watchdog support for Antigravity CLI (`agy`).

## Components

| Piece | Role |
|---|---|
| `SOUL.md` | Time allocation, phase discipline, pivoting on stalls, resting while waiting |
| `SKILL.md` | Attempt–verify–record loop and verification gate rules |
| `scripts/persist.py` | Clock, phase calculation, ledger, gates, verdict engine, checkpoints |
| `hooks/` | Prevents premature stops and blocks dangerous commands |
| `scripts/watchdog.py` | Headless supervisor that restarts or resumes sessions until done |

## Agent Support

| Agent | Status |
|---|---|
| Claude Code | Primary target. Full support for hooks, guardrails, watchdog, and session resume |
| Codex | Watchdog, parallel runs, and review only. No guard hook; every relaunch starts a fresh session. Sandbox may block `git commit` |
| Antigravity CLI (`agy`) | Hooks, guardrails, and watchdog supported. Every relaunch starts a fresh conversation. Sandbox blocks writes outside the workspace, not network access |
| Gemini CLI | Hooks and settings are included, but **live execution has not been verified**. Consumer Gemini CLI service ended on 2026-06-18 |

Targets macOS and Linux. Requires Python 3.9+ and `git`.

## Installation

```bash
git clone https://github.com/chaniboii523/persisto.git
cd persisto

python3 install.py --project /path/to/repo --claude       # Project install (adds SOUL to CLAUDE.md)
python3 install.py --project /path/to/repo --antigravity  # Project install (Antigravity)
python3 install.py --user --claude                        # Global (~/.claude or $CLAUDE_CONFIG_DIR); skips SOUL by default
python3 install.py --user --claude --with-soul            # Global + add SOUL block to ~/.claude/CLAUDE.md
python3 install.py --user --antigravity                   # Global (~/.gemini/config); never adds SOUL
```

Re-running is idempotent and updates in place. Existing `settings.json` / `hooks.json` files are preserved and merged, with an initial `.persist-backup` created once.
Global installs (`--user`) skip adding SOUL text to `CLAUDE.md` / `GEMINI.md` by default so unrelated chats are unaffected. Pass `--with-soul` to opt in or `--no-soul` to strip an existing block.
Do not install both globally and per-project at the same time, or hooks will run twice.

### Uninstall

```bash
python3 install.py --uninstall --project /path/to/repo --claude
python3 install.py --uninstall --user --claude
python3 install.py --uninstall --user --antigravity
```

Existing settings, other hooks, and text outside the SOUL markers are preserved. If the resulting config matches `.persist-backup`, the backup is removed too. If `.persist/` still exists in a project, its `.persist/` entry in `.gitignore` is kept.

## Usage

In Claude Code (or Antigravity), start with `/persisto` and describe the task, completion criteria, verification gate, and deadline. You can also fill in `templates/task-brief.md` beforehand.

To initialize directly from the terminal:

```bash
# Project install
P=.claude/skills/persisto/scripts
# Global install (Claude / Antigravity)
# P=~/.claude/skills/persisto/scripts
# P=~/.gemini/config/skills/persisto/scripts

python3 $P/persist.py init --task "auth migration" \
  --done-when "all auth tests pass, zero oldAuth() calls" \
  --gate 'npm test -- auth && ! grep -rn "oldAuth(" src' --hours 4
```

**The gate must fail at initialization.** If it already passes, `init` refuses to start (use `--allow-green` for regression-guard refactors where at least one logged attempt is required).

When finished, review the changes and release the guard:

```bash
python3 $P/persist.py release
```

## Overnight Runs — Watchdog

```bash
python3 $P/watchdog.py --project . --agent claude --caffeinate
```

- Checks the verdict after each run and resumes the same Claude session if still `continue`, with exponential backoff from 1 min to 15 min.
- Waits until the reset timestamp reported by Claude when rate-limited.
- Gives a grace window (default 5 min) for a final report after `done`, deadline expiry, or `block`, then notifies and writes `HANDOFF.md`. The last report is saved at `.persist/last-report.md`.
- Ctrl+C / termination signals cleanly stop the agent process group too; re-running resumes where it left off.
- Stops after 5 consecutive relaunches with no logged attempt or tree change, or at the overall cap of 20 relaunches.
- Extends the deadline by elapsed macOS sleep time (`--no-extend-on-sleep` disables this).
- `--sandbox` runs Claude shell commands inside the OS sandbox.

Start with 30-minute and 2-hour runs before attempting overnight runs.

**macOS sleep:** `--caffeinate` prevents idle sleep, not closing the lid. Keep the lid open and connected to power.

## Commands

| Command | Description |
|---|---|
| `init` | Initialize a run and verify the baseline gate fails |
| `status` / `decide` | Remaining time, current phase, and verdict |
| `log` | Record an attempt; `--score` enables trend-based stall detection |
| `gate` | Re-run the verification gate (fresh execution; revokes `done` on later failure) |
| `checkpoint` / `restore` | Snapshot / restore the working tree without touching staging or commit history |
| `wait` | Sleep for an external job without oversleeping the deadline |
| `quota` | Record usage percentage (`--used-percent` or `--from-live`) |
| `block` / `handoff` / `notify` | Mark blocked / write handoff memo / send notification |
| `release` | **Human-only.** Lift the command guard |
| `resume` | **Human-only.** Resume a run (`--extend-hours`, `--max-iterations`) |
| `finish` / `pause` / `extend` | **Human-only.** |
| `attach` | Bind a new session to an active run |

## Phases

The active phase is driven by whichever budget is tighter: remaining time or remaining quota.

- **explore** (>50%) → **converge** (20–50%) → **verify** (5–20%) → **wrap-up** (≤5%) → **expired**
- Improving scores keep `explore` open down to 40% remaining; flat or worsening scores switch to `converge` at 65%. Scores never delay `verify` or `wrap-up`.

## Quota Budget

Configure with flags such as `--quota-cap-percent 60 --quota-start-percent 10`.

- Interactive Claude Code: hook up `hooks/claude-statusline.py` as your status line to feed live usage automatically (merge if you already have one).
- Headless watchdog (Claude): reads utilization from the output stream automatically. Because this field is undocumented, Claude Code updates may break it — if the timestamp in `status` looks stale, pass `quota --used-percent` manually. Pair with deadlines, iteration caps, and `--agent-args "--max-budget-usd 20"` for a hard bound.
- Codex / Gemini: not read automatically; update usage manually.

## Parallel Attempts & Separate Review

```bash
python3 $P/parallel.py --project . --agent claude --count 3 --setup-command "npm ci"
python3 $P/review.py --project . --agent codex
```

- `parallel.py` branches worktrees from your current working tree (including uncommitted changes), saves per-attempt patches under `.persist/parallel/<run-id>/`, and never auto-merges. `--cleanup` removes only worktrees and branches whose patches were saved.
- `review.py` inspects all changes since the baseline commit (committed and untracked files included) and writes `.persist/REVIEW.md`.

## Using with `/goal`

Optional. If you pair it with `/goal`, remember the judge model only sees conversation text, so watch for the exact Korean output strings emitted by `persist.py status`:

```text
/goal persist.py status 출력에 "판정: done" 또는 "판정: stop" 이 보이면 끝이다.
```

## Tests

```bash
python3 -B -m unittest discover -s tests
```

## Verified Scope & Limitations

- **Verified:** macOS (Python 3.9 and 3.13), Linux CI (Ubuntu, Python 3.9 and 3.13 via `.github/workflows/test.yml`), full unit and regression test suite, and short live Claude Code & Antigravity sessions.
- **Not yet verified live:** live agent sessions on Linux, multi-hour overnight runs, real macOS sleep/wake cycles, live Codex execution, and live Gemini CLI execution.

See [`CHANGELOG.md`](CHANGELOG.md) for release notes, [`SECURITY.md`](SECURITY.md) for guardrails and honest limitations, and [`LICENSE`](LICENSE) (MIT).
