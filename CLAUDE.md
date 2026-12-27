# CLAUDE.md - Dexscreener Unofficial CLI + MCP + Skills

## What This Is

An **unofficial** CLI scanner, MCP server, and AI skill for Dexscreener token signals. Not affiliated with or endorsed by Dexscreener. The CLI is the primary product and the best live experience. MCP and `SKILL.md` exist to help agents guide users and operate the scanner in natural language.

All APIs used are free and public. The scanner scores tokens 0-100 based on volume, liquidity, momentum, and flow pressure across the main supported chains.

## Quick Commands

Wrapper scripts (`ds.bat` / `ds` shell script) live in the repo root so users don't need to type `.venv` paths:

```bash
# Mac / Linux (from repo root)
./ds doctor
./ds hot --chains solana,base --limit 10
./ds new-runners-watch --chain=solana --watch-chains=solana,base --profile=discovery --max-age-hours=48 --include-unknown-age --interval=2
./dexscreener-mcp
```

```cmd
:: Windows (from repo root)
ds doctor
ds hot --chains=solana,base --limit=10
ds new-runners-watch --chain=solana --watch-chains=solana,base --profile=discovery --max-age-hours=48 --include-unknown-age --interval=2
dexscreener-mcp
```

Full `.venv` paths also work: `.\.venv\Scripts\ds.exe` (Windows) or `./.venv/bin/ds` (Mac/Linux).

## Project Structure

```
dexscreener_cli/
  cli.py          - CLI commands (Typer). Entry point: ds
  ui.py           - Terminal rendering (Rich). All visual code here.
  scanner.py      - Token discovery, scoring pipeline
  scoring.py      - 8-component scoring engine (0-100)
  models.py       - PairSnapshot, HotTokenCandidate, CandidateAnalytics
  holders.py      - Multi-provider holder counts (GeckoTerminal -> Moralis -> Blockscout -> Honeypot)
  client.py       - Dexscreener API client with rate limiting
  config.py       - Constants, ScanFilters dataclass
  state.py        - Presets/tasks persistence (~/.dexscreener-cli/)
  mcp_server.py   - MCP server (FastMCP). Entry point: dexscreener-mcp
  alerts.py       - Discord/Telegram/webhook alert delivery
  task_runner.py   - Task execution and scheduling
  watch_controls.py - Keyboard controls for live mode
  sniper.py       - Boost sniper (ds snipe): watch, trap checks, Jupiter swaps, exits. Paper by default
```

## Key Architecture

- **Filter cascade**: `_resolved_filters()` in cli.py resolves: hardcoded defaults -> "default" preset -> explicit preset -> CLI flags
- **Scoring**: 8 weighted components in scoring.py produce a 0-100 score per token
- **Scan profiles**: strict/balanced/discovery baselines in cli.py with chain multipliers
- **UI separation**: Only cli.py imports from ui.py. All rendering in ui.py.
- **MCP server**: Mirrors CLI functionality via FastMCP tools in mcp_server.py
- **Quickstart surfaces**: use `ds quickstart`, `get_cli_quickstart`, `cli_quickstart_guide`, and `dexscreener://cli-guide`
- **State**: JSON files in ~/.dexscreener-cli/ (presets.json, tasks.json, runs.json)
- **Live mode**: polling live public APIs, not websocket streaming
- **Cache default**: Dex cache TTL defaults to 10 seconds and can be overridden with `DS_CACHE_TTL_SECONDS`

## UI Style Rules (read docs/UI_UX_SPEC.md for full guide)

- **All visual code in ui.py** - cli.py only imports, never hardcodes colors or Unicode
- **Tables**: `box.SIMPLE_HEAVY`, `row_styles=["", f"on {C_ROW_ALT}"]`, `border_style=C_BORDER`
- **Panels**: `box.HEAVY`, `border_style=C_BORDER`
- **Row alternation**: black / `C_ROW_ALT` (`#1e2029`). Never override with per-row `style=` in one-shot scans
- **Use ui.py helpers**: `_rank_badge()`, `_momentum_text()`, `_age_badge()`, `_vol_heat()`, etc.
- **Wrap Unicode** in `_safe_text()`

## Testing

```bash
./ds doctor
./ds hot --chains=solana,base --limit=5
./ds quickstart --shell bash --goal live
```

## Dependencies

Python 3.11+, httpx, rich, typer, mcp, python-dotenv, websockets, solders. Optional: MORALIS_API_KEY env var for holder data.

<!-- verity-memory:start -->
## Project Memory

This project has a knowledge graph maintained at `.verity/memory/`. Before starting
non-trivial work, scan `.verity/memory/index.md` for decisions, gotchas, and patterns
that may apply to the change you are about to make. Open specific node files via
the Read tool when the title or scope suggests relevance.

The graph is auto-maintained by Verity. Files at `.verity/memory/_archive/` are
superseded — ignore them unless investigating history.

Knowledge the organization's other repositories learned is mirrored outside the
repo at `~/.verity/orgs/<host>/<owner>/memory/` (`verity memory org` lists it).
Each claim says where it came from; one that is wrong here is demoted for
everyone with `verity memory demote <id> --reason "…"`.

## Quality gate: accepted risks

When the Verity pre-commit/pre-push gate FAILs, fix the findings — that is the
default. Use `verity waive <pattern-id> --file <path> --reason "…"` ONLY to relay
a risk a human has explicitly accepted: a named code-review finding, an ADR, or
the user saying so in this conversation. The --reason must cite that source.

Never waive on your own judgment, to get past a block, or pre-emptively. A waive
binds to the file's current bytes and voids automatically when the file changes,
and every waive is recorded in the run ledger. For a pattern-level false positive
use `verity feedback finding <run-id> <pattern-id> false_positive` instead.

## Post-task reflection

When a task is complete (you've created a PR, the user says "done" or "ship it",
or the work is clearly finished), **draft the reflection yourself** — 1–3
concrete things worth remembering (a decision, a gotcha, or a pattern), each
cited with the files / PR / commands / error-signatures it came from. Skip
entirely if nothing non-obvious happened — that judgement is the ONLY filter,
because nothing reviews the reflection before it lands.

Then record it straight away. There is no confirm step, in any environment:

```bash
verity reflect --user-input - --kind <kind> <<'VERITY_EOF_<random>'
<your draft>
VERITY_EOF_<random>
```

The draft goes through the quoted heredoc, never inside `"…"` on the command
line, where a `"` or `$(…)` in it would run in the shell. Replace `<random>`
with 8 random letters and digits that you pick for this call, the same at both
ends. Text written before you picked them cannot end the heredoc early.

Add `--confirmed` ONLY when the user authored or dictated the words. Without
it the node is stored as `source: agent` — Verity thought this, nobody checked
it. With it, `source: user` at full confidence — a person stands behind this.
Never claim the second for your own draft, however good it is.

**Name the files in the text.** Verity scopes the reflection to the paths it
cites, and a reflection that names no file in this repo is never retrieved for
a later review — it is recorded and then invisible. The command says so when it
happens; `--file-globs '<path or glob>'` is the fix when the prose cannot carry
the paths.

Then tell the user, in one line, what you recorded and where: the command
prints the node id, the path under `.verity/memory/`, and a dashboard link.
They did not agree to it in advance, so say it happened — editing or deleting
that file is how they correct it.

> Durable, hand-curated guidance goes in the preserve region below (it survives
> regeneration) or anywhere OUTSIDE these markers. Everything else between the
> markers is tool-owned and overwritten on each run.

## Housekeeping Turns

When a turn will be pure housekeeping — pulling, installing dependencies,
rebasing, a formatting sweep you are not authoring — declare it BEFORE doing it:

```bash
verity ignore --turn --agent --reason "pulling latest before starting"
```

This skips the review for that turn, which saves the turn Verity would
otherwise spend saying it had nothing to say. Use `--for 30m` instead of
`--turn` when a single piece of housekeeping spans several turns.

**It is a claim about the turn, not a way to silence review.** The declaration
is checked against what the turn actually did: if anything is authored — by you,
by a subagent, or by a shell command that can write files — it voids, the review
runs anyway, and the broken declaration is reported. So declare housekeeping you
are about to do, never work you have already done, and never as a way to get past
a finding. Declarations are budgeted per session and every one is recorded with
its reason.

## Verity settings

Change these only when the user asks. Each command prints what it changed.

- When Verity reviews: `verity config moments turn,commit,push`. Give any of the
  three, or `none`. With no list, it prints the current setting.
- Formal verification at push: `verity config formal push`, or `verity config formal off`.
- The line Verity prints when a turn has nothing new to review: `verity config verbose on`,
  or `verity config verbose off` (the default).
- Project rules, written by Verity from this repository's history and docs:
  `verity standard generate`. It works only for a project with no Standard on the
  service. It writes `.verity/repo-profile.json` and sends nothing without consent.
  Show the user that file. Run the command again with `--yes` only after they agree.
- The rules themselves: run `verity standard pull` first (the file here can be behind
  the team's), edit `.verity/standard.yaml`, then run `verity standard push`.

<!-- verity-memory:preserve -->
<!-- Add binding, hand-curated guidance here; it survives Verity regeneration. -->
<!-- /verity-memory:preserve -->
<!-- verity-memory:end -->
