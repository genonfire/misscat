# MissCat
[![PyPI](https://img.shields.io/pypi/v/misscat.svg)](https://pypi.org/project/misscat/)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/misscat?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/misscat)

**Never miss a single commit.**

> *I’ll catch ’em all, meow.*

MissCat is a small CLI that watches a GitHub repository and automatically runs an AI code review whenever a new pull request or commit appears.

It watches the **repository**, not a single PR.

## Why MissCat?

AI reviewers are useful, but somebody still has to notice that a PR changed and ask them to review it again.

MissCat does that part.

```text
new PR
  → review

new commit
  → review again

nothing changed
  → do nothing
```

No webhook server.  
No API keys stored by MissCat.  
No repeated review of the same commit with the same profile.

## Prerequisites

Before running MissCat, ensure you have:

- **Python**: Python 3.9 or newer
- **Git**: Configured with credentials to clone and fetch the target repository (HTTPS users using GitHub CLI can run `gh auth setup-git`)
- **GitHub CLI (`gh`)**: Installed and authenticated (`gh auth login`)
- **At least one AI reviewer CLI**: Installed and authenticated:
  - [Claude Code](https://docs.anthropic.com/en/docs/agents-and-tools/claude-code) (`claude`)
  - [Codex CLI](https://github.com/openai/codex) (`codex`)
  - [Antigravity CLI](https://github.com/google/antigravity) (`agy`) for Gemini

## Installation

Install MissCat with [pipx](https://pypa.github.io/pipx/):

```bash
pipx install misscat
```

To upgrade MissCat to the latest version:

```bash
pipx upgrade misscat --pip-args="--no-cache-dir"
```

## Releasing (maintainers)

Releases are published to PyPI by `.github/workflows/publish.yml` when a `vMAJOR.MINOR.PATCH` tag is pushed. It uses PyPI [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC), so no PyPI token is stored in GitHub secrets.

### One-time setup

1. On PyPI, add a trusted publisher for the `misscat` project (Project → Publishing; for a first release use "Add a pending publisher"):
   - Owner: `genonfire`
   - Repository: `misscat`
   - Workflow name: `publish.yml`
   - Environment name: `pypi`
2. In the GitHub repository, create an environment named `pypi` (Settings → Environments). Recommended: add required reviewers so every release needs a manual approval, and add a tag ruleset (Settings → Rules) so only maintainers can create `v*` tags. A deployment tag rule alone is not enough, since it matches the tag name, not the commit.

### Release procedure

1. Check that the version is not already on PyPI (versions are immutable and cannot be re-uploaded): <https://pypi.org/project/misscat/#history>
2. Bump `version` in `pyproject.toml` **and** `__version__` in `src/misscat/__init__.py` (the workflow fails if they differ), then merge to `master`.
3. Tag the merge commit and push the tag (the tag must equal `v` + the `pyproject.toml` version):

   ```bash
   git tag v1.0.1
   git push origin v1.0.1
   ```

4. The workflow fails before publishing if the tagged commit is not on `master`, the tag is malformed, the tag does not match `pyproject.toml` or `__version__`, or `python -m build` / `twine check` fails.
5. Confirm the release:

   ```bash
   pipx upgrade misscat
   misscat --version
   pip index versions misscat
   ```

## Quick Start / First Run

On the first normal run, if `~/.config/misscat/` does not exist, MissCat creates it and copies the bundled reviewer profiles (`luna.yml`, `sol.yml`, `sonnet.yml`, `opus.yml`, `gemini.yml`, `opencode.yml`) into it before loading your profile. Edit them freely. If the directory already exists, nothing is copied automatically, so existing configs are preserved across upgrades. `--help` and `--version` never touch the filesystem.

Watch a repository and review new PRs using the default profile:

```bash
misscat <owner/repo>
```

Example:

```bash
misscat genonfire/misscat
```

Use a specific reviewer profile:

```bash
misscat genonfire/misscat sol
```

MissCat resolves `sol` as:

```text
~/.config/misscat/sol.yml
```

Running `misscat` with no arguments (or `misscat --help`) shows usage help:

```bash
misscat --help
```

Repository names are canonicalized to lowercase, so `Genonfire/MissCat` and `genonfire/misscat` refer to the same local workspace and state.

### Log output and `--loud`

By default MissCat logs review status only: review start/done/failed with elapsed time and `[cat-N]`, reviewer progress and usage (`reviewer: working`, `reviewer: turn done (input=…, output=…)`, `reviewer: claude done (turns=…, cost=…)`), the `nothing to review …` polling lines, and every warning and error. Failed reviewer tool activity (`exec: failed`, a non-zero exit code, a failed MCP or Claude tool call) is a warning and is always shown.

```bash
misscat . sol --cat 2 --loud
```

`--loud` additionally shows successful reviewer tool activity (`exec: …`, `exec: completed (0)`, MCP calls, web searches, Claude `tool: …` lines, Gemini tool steps) and raw, non-JSON reviewer CLI output at `DEBUG`.

### Concurrent reviews: `--cat N`

```bash
misscat . sol --cat 3
```

`--cat N` (default 1) runs up to **N** reviews at the same time, each in its own persistent `cat-N` worktree. The cats are independent:

- A finished review is verified against GitHub and recorded **immediately**, without waiting for the other cats (`review done in … [cat-K]`).
- New work is assigned **only at the regular poll**. A cat that just finished stays idle until the next poll; a completion neither lists PRs nor moves the next poll time.
- The poll uses the `active` schedule while at least one cat is reviewing and the `idle` schedule when none is; changing between the two restarts the schedule.
- A PR that is being reviewed is not assigned again, even if its HEAD changes meanwhile; the new HEAD is picked up by the first poll after the run was recorded.
- A HEAD whose review failed is not retried for 5 minutes, and then goes after the other waiting PRs of its priority. A failed workspace sync delays the next poll by at least 5 minutes without penalizing any HEAD; running cats are unaffected.

### Title-based profile routing: `--route`

```bash
misscat . luna --route=s2:sonnet,s3:terra
misscat . luna --route=docs:opus
misscat . luna                    # unchanged: every PR uses luna
```

`--route=NAME:PROFILE[,NAME:PROFILE...]` reviews a PR with `PROFILE` when its title matches the route's `title_regex`. Every other PR uses the default profile (the positional `profile`, or the bundled defaults). Route names mean nothing to MissCat. Each route's regex is defined under the optional `routes` key of the **default profile's** YAML (here `~/.config/misscat/luna.yml`):

```yaml
routes:
  s2:
    title_regex: '^\[S2/[^]]+\]'
  s3:
    title_regex: '^\[S3/[^]]+\]'
  docs:
    title_regex: '^\[Docs\]'
```

With `--route=s2:sonnet,s3:terra`:

| PR title | Reviewer profile |
| --- | --- |
| `[S2/Codex] 063_02 Part 01` | sonnet |
| `[S3/Claude] 063` | terra |
| `[C/Codex] 063_02`, implementation, everything else | luna |

- Routes are tried **in the order given on the command line**, and the first match wins. The order of keys in the YAML does not matter. Matching uses `re.search` against the current PR title, so anchor your regex (`^`) if you need to.
- The route is chosen when the PR is dispatched. The matching profile supplies its own `reviewer` (provider, model, args) and `prompt`. Polling schedule, draft inclusion and everything else stay those of the default profile. `--cat N` may run different profiles at the same time.
- Completion stays per PR + HEAD. The profile that actually ran is recorded as metadata in pending and completed records. Changing a title or a route never re-reviews a completed HEAD.
- Only the routes named on the command line are validated, at startup. Each of these is a clear error with exit code 2, and MissCat never falls back to the default profile:
  - a malformed `NAME:PROFILE` or a duplicated name
  - an unknown route
  - a missing or invalid `title_regex`
  - a missing or invalid target profile
  - a missing reviewer CLI
- Without `--route`, `routes` is ignored and not validated.
- A title match is only a hint for choosing the reviewer. The reviewer must still check the PR's actual changes under the repository's `REVIEW.md`.

### Using `.` for the current repository

`.` **always means the GitHub repository of the current Git checkout's `origin` remote**; `upstream` and other remotes are never used.

```bash
misscat .           # watch origin's repository with the default profile
misscat . luna      # same repository, luna profile
misscat state .     # manage that repository's review state (--compact: drop closed PRs)
```

MissCat prints `resolved . -> owner/repo` and then behaves exactly as if you had typed that name (same state, lock and workspace). It works from subdirectories and worktrees, and understands `git@github.com:owner/repo.git`, `https://github.com/owner/repo(.git)` and `ssh://git@github.com/owner/repo(.git)`. It fails, before touching any state, when outside a Git repository, when `origin` is missing, or when `origin` is not on `github.com` (SSH host aliases are not interpreted).

## Bundled profiles: `misscat init`

```bash
misscat init          # create the config dir if needed; copy only missing bundled profiles
misscat init --force  # overwrite files named like bundled profiles with fresh copies
```

- `init` never modifies existing files. `init --force` replaces only `luna.yml`, `sol.yml`, `sonnet.yml`, `opus.yml`, `gemini.yml` and `opencode.yml`; custom profiles, per-repository state JSONs and the review cache are never touched.
- After upgrading MissCat, new or updated bundled profiles are not applied automatically: run `misscat init` for new ones, or `misscat init --force` to reset the bundled ones (this discards your edits to them).
- If the automatic first-run copy is interrupted, `misscat init` restores the missing profiles.
- `default.yml` is the internal base configuration and is not copied. Each bundled profile carries its own editable copy of the default `prompt`, so you can customize a reviewer's prompt in place; `default.yml` remains the fallback.

## Review state manager

Stop the watcher before opening the terminal state manager:

```bash
misscat state genonfire/typewriter
```

The list shows the most recently completed reviews first, across all PRs and profiles (sorted by `reviewed_at`; the stored State order is unchanged). Use **↑/↓** to select any completed review, **Enter** for its full HEAD SHA, profile, and local review completion time, and **Esc/Q** to exit. **Delete** or **Backspace** only operates on the *most recently reviewed HEAD of that PR* (by `reviewed_at`), with a `[y/N]` prompt that names how many records (one per profile that recorded the HEAD) are removed; reply history is kept. A HEAD with an unsettled review attempt cannot be removed until the watcher has settled it. Older HEADs are read-only until newer ones in that PR have been removed. Nothing is deleted on Enter or when you decline confirmation.

The manager works from local State JSON; it does not call GitHub. Removing a HEAD's records (all profiles) makes that PR/HEAD eligible for review again, **but only when the HEAD is the PR's current open HEAD** at the next watcher run. Removing historical HEADs does not trigger review of historical commits.

### Compacting state

State keeps every reviewed HEAD of every PR, so a busy repository's JSON keeps growing (and is rewritten on every review). Stop the watcher, then:

```bash
misscat state genonfire/typewriter --compact
```

This runs immediately, without a prompt: it asks GitHub for the repository's open PRs and **permanently deletes** the review and reply records of every other (closed or merged) PR, then prints how many PRs and rows were removed. Unlike the interactive manager it calls GitHub (`gh`). PRs with an unsettled review attempt are kept. If GitHub cannot be reached, or the open-PR list may be incomplete (5,000 or more open PRs), nothing is changed. If a compacted PR is reopened later, its current HEAD is reviewed again.

### State v2 and process safety

- Every successful review now stores `reviewed_at` as an ISO 8601 UTC timestamp. Display uses local time. The review identity is PR + HEAD (the row `profile` is metadata only); the JSON sorting convention is unchanged.
- **Breaking state reset:** **stop all previously running MissCat watchers before upgrading to this version**; older watchers do not participate in the new OS locking scheme and may restore v1 records from memory. On first State access after upgrade, any **v1** reviewed history is intentionally discarded and the file is rewritten as an empty **v2** State. Consequently, open PR HEADs previously marked complete become eligible for a new AI review. This may consume additional reviewer tokens. Unknown versions and corrupt State files cause errors instead of being discarded.
- A per-repository OS file lock prevents a watcher and a state manager—or two watchers—from running on the same repository simultaneously, even with different profiles. Stop the watcher before editing state. The lock file lives under `~/.cache/misscat/locks/` (never in the config directory) and may remain on disk after exit; the OS releases its lock when the process exits. Do not use the file's existence as an indication of an active watcher.
- State manager needs an interactive TTY. It does not touch profile YAML files or cache workspaces.

## Configuration

MissCat ships with a bundled `default.yml` inside the package, so installed copies do not depend on the source checkout or current working directory.

User configuration and persistent data are kept entirely outside the package:

- **Profiles**: `~/.config/misscat/<profile>.yml`
- **Per-repository state**: `~/.config/misscat/<owner>__<repo>.json`
- **Persistent workspace**: `~/.cache/misscat/repos/<owner>/<repo>/`

Directory layout:

```text
~/.config/misscat/
├── sol.yml
├── sonnet.yml
├── opus.yml
├── genonfire__typewriter.json
└── genonfire__misscat.json
```

Example `default.yml`:

```yaml
reviewer:
  # provider: claude
  # model: claude-sonnet-5-5
  # args:
  #   - --allowedTools
  #   - "Bash(gh *)"

  lean: true
  provider: codex
  model: gpt-6-luna
  args:
    - --sandbox
    - workspace-write
    - -c
    - sandbox_workspace_write.network_access=true
    - -c
    - apps._default.enabled=false
    - -c
    - model_reasoning_effort=max

prompt: |
  Read REVIEW.md if exist and act as the 1st reviewer.
  Use the gh CLI for GitHub operations, including posting the review.

watch:
  idle: [60, 120, 180, 240, 300]
  active: [300, 240, 180, 120, 60]

review:
  include_drafts: true
```

Example `~/.config/misscat/sol.yml`:

```yaml
reviewer:
  provider: codex
  model: gpt-6.1-sol
  args:
    - --sandbox
    - workspace-write
    - -c
    - sandbox_workspace_write.network_access=true
    - -c
    - apps._default.enabled=false
    - -c
    - model_reasoning_effort=medium
```

The selected local profile overrides the bundled defaults. A profile may also define optional `routes` used only by [`--route`](#title-based-profile-routing---route).

When creating a local profile, use `default.yml` as the reference and specify `provider`, `model`, and `args` explicitly for that reviewer CLI. Do not rely on `args` inherited from a different provider.

The `args` field under `reviewer` is passed to the selected reviewer CLI unchanged.

### Token-saving lean mode

`reviewer.lean` is `true` in the bundled defaults, so every profile uses it without editing your profile files. It trims the fixed prompt the Claude and Codex CLIs send on every run. The model, reasoning effort, prompt, default tools, permissions, authentication and the repository's AGENTS.md/CLAUDE.md loading are unchanged. Gemini and OpenCode are not affected.

- **Claude**: runs with `FORCE_PROMPT_CACHING_5M=1` (5-minute prompt cache; cache writes cost 1.25× input instead of 2×), `--strict-mcp-config` (your configured MCP servers are not loaded; reviews use the `gh` CLI), and `--exclude-dynamic-system-prompt-sections` (the system prompt cache is shared across cats and PR HEADs).
- **Codex**: `-c web_search="disabled"`, `-c skills.include_instructions=false`, and `-c features.<name>=false` for `apps`, `plugins`, `remote_plugin`, `multi_agent`, `computer_use`, `browser_use`, `in_app_browser`, `image_generation`, `tool_suggest` and `sleep_tool`.

MissCat checks once per process which of these the installed CLI supports (`claude --help`, `codex features list`) and applies only those. If the check fails, it logs a warning and reviews without them. Lean options come before `reviewer.args`, so a profile can still override a Codex setting with its own `-c key=value` or `--enable <feature>`.

To opt out, set `lean: false` under `reviewer` in a profile; the reviewer command is then exactly what it was before lean mode. Codex's AGENTS.md loading is kept on purpose; to turn it off too, add `-c` and `project_doc_max_bytes=0` to that profile's `args`.

Completed reviews log the token usage the CLI reports: Claude shows input, cache write, cache read, output and cost; Codex shows input, cached, uncached and output.

Reviewed state is stored per repository and keyed by PR and HEAD SHA, whichever profile ran the review (the profile is kept in each record as metadata only). A HEAD reviewed with `luna` is therefore not reviewed again by `sol` or `opencode`; a new HEAD is.

### Gemini (Antigravity CLI)

Allow `gh` and `git` in `~/.gemini/antigravity-cli/settings.json` (keep your other settings):

```json
{
  "toolPermission": "proceed-in-sandbox",
  "enableTerminalSandbox": true,
  "permissions": { "allow": ["command(gh)", "command(git)"] }
}
```

```yaml
reviewer:
  provider: gemini
  model: gemini-3.8-flash-low
  args: [--print-timeout, 30m]
```

In headless mode a denied permission can end the run without posting a review; use `--loud` to inspect.

### OpenCode

`opencode` is a regular provider. Run it with your already configured [OpenCode](https://opencode.ai/docs/cli/) CLI like any other profile (`opencode.yml` is bundled and installed by `misscat init`). It targets the **OpenCode native V2 v2.0.32** interface (V1 flags and events are not supported).

```bash
misscat . opencode
misscat owner/repo opencode --cat 2 --loud
```

`~/.config/misscat/opencode.yml` is read by MissCat itself (not an OpenCode-native config); it has the usual `reviewer` (`provider: opencode`, `model`, `args`) and `prompt` fields, and MissCat runs, inside the exact-HEAD `cat-N` worktree:

```text
opencode run --standalone --format json <reviewer.args> --model <reviewer.model> <prompt>
```

Every review starts a fresh OpenCode session, `--standalone` gives each run a private OpenCode server (never your managed background one), and the child gets `PWD` set to the worktree. `reviewer.model` is passed unchanged as `provider/model#variant` (default `openai/gpt-6-luna#xhigh`; the variant must exist in your OpenCode).

- **Completion:** same as every provider: a submitted `COMMENT` review with the verdict, the exact HEAD and the run's `MissCat-Run:` line, never exit status alone. A review submitted before OpenCode fails is still settled.
- **Output:** compact progress, tool failures and, when OpenCode reports them, token usage and a cost estimate (summed per step; missing data is omitted, never shown as zero).
- **Fatal errors:** clearly non-retryable errors (`provider.auth`, `provider.no-route`) assign nothing more, let the reviews already running finish and be recorded, then stop the watch with exit code 2 and advice (`opencode auth login`, or check `reviewer.model` in the profile). Other failures follow the normal retry wait.

### Upgrading to 1.7.0

- `--cat N` still runs up to N reviews concurrently, but reviews are now independent: each result is recorded as soon as it finishes, and idle cats receive new work at the next regular poll. The batch barrier has been removed (see [Concurrent reviews](#concurrent-reviews---cat-n)). Profiles, state files, locks and worktree paths are unchanged.

- The separate `mscat` command is gone: use `misscat . opencode`. Run `misscat init` once to install `opencode.yml` (an existing file is never overwritten). Your edited `~/.config/misscat/opencode.yml` keeps working unchanged.
- A review is now complete per PR + HEAD, not per profile. Existing State v2 files are read as they are: records written under any profile (including `mscat/opencode`) count, so switching profiles does not review the same HEAD again. Nothing in the files is rewritten or discarded.

## BadCat

`pipx install misscat` also installs `badcat`, a deterministic watcher of submitted PR reviews (no AI). By default it only reports; it merges (squash) only with `--merge`.

```bash
badcat owner/repo                          # report only, no GitHub writes
badcat . --merge                           # merge after +1 (same as --merge=1)
badcat . --merge=2                         # merge after +1 then +2 (batch-labeled PRs at +1)
badcat . --merge --trusted-reviewer luna   # trust reviews by this login (default: your gh user)
```

### Watching several repositories

Pass several repositories (`owner/repo`, `.`, or a path to a local checkout: absolute, `./x`, `../x` or `~/x`; write a relative directory as `./foo/bar` so it is not read as `owner/repo`) to watch them all in one process:

```bash
badcat ~/git/neverworkalone/{typewriter,three-kingdoms-gis} --merge
```

```text
15:56:08 INFO [typewriter]         PR #11739: +1
15:56:14 INFO [typewriter]         PR #11739: merged
15:56:32 INFO [three-kingdoms-gis] PR #322: new
```

- Each repository gets its own worker thread, state file, lock and backoff; the merge policy and every gate are unchanged, and each `gh` call names its repository explicitly. A slow or failing repository never blocks the others; an unexpected error ends only that repository's worker (logged with its label).
- Arguments resolve to canonical `owner/repo`; duplicates (`o/r`, `O/R`, a path to the same origin) run once. A single repository behaves exactly as before, with no label.
- Lines are prefixed with the repository name (`owner/repo` only for repositories whose names collide). The `PR #` column is aligned by padding after the `]` to the longest label; the label is blue by default; append `:color` to a target to change it (e.g. `~/git/neverworkalone/typewriter:green`). Colors: `red`, `green`, `yellow`, `blue`, `magenta`, `cyan`, `white` and their `bright-` versions. An unknown color, or two different colors for the same repository, exits 2. Colors appear only on a TTY and never when `NO_COLOR` is set; a single repository has no label, so its color is ignored.
- If any repository's lock is unavailable, nothing starts (exit 2). Ctrl+C stops every worker, releases the locks and exits 130; a second Ctrl+C exits immediately. No merge is started while stopping, and a merge interrupted with an unknown outcome is reported as such and never recorded; the next run re-verifies every gate.

If a merge request fails temporarily (a GitHub 5xx, a rate limit, a timeout or a dropped connection), BadCat first checks whether GitHub merged the PR anyway; if not, it logs the failure once and, on the next poll, re-verifies every gate (reviews, labels, exact-HEAD CI, mergeability) before retrying the same HEAD. Draft PRs are never merged (BadCat skips them until they are marked ready for review). A deterministic refusal such as branch protection (HTTP 405) or a stale SHA (HTTP 409) is reported once and not re-requested until the PR's state changes.

With `--merge`, BadCat also re-runs workflows that ended in `startup_failure` (GitHub could not start them) on the current HEAD of a review-ready PR that is not yet mergeable. `failure`, `cancelled` and `timed_out` runs are never re-run, and notify-only mode never writes. BadCat sets no attempt limit: it waits 1, 2, 4, 8, 16 and then at most 30 minutes after each failed attempt, based on GitHub's own attempt number and completion time (30 minutes when that time is unavailable). A temporary request failure is retried like a merge; a refused request is reported once and tried again every 30 minutes. If the workflow is really broken, this continues every 30 minutes until a new commit changes the HEAD (or the PR is no longer review-ready). GitHub itself allows [at most 50 re-runs of a run, within 30 days](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs); past that its requests are refused and a new commit is needed.

A PR labeled exactly `no-review` is eligible only when it has both a `+1` and a GitHub approval (`APPROVED`) from trusted reviewers on its current HEAD; protocol reviews alone (`+1`, `+2`) and `batch`/`urgent` labels never make it eligible. The simplest form is one approving review whose first line is `+1` (no `HEAD:` line needed); a protocol `+1` comment plus a separate approval also works. This applies to both `--merge=1` and `--merge=2`, and CI and mergeability gates still apply. A later `-1`, change request or comment review from a trusted reviewer on that HEAD, or dismissing the approval, revokes it. Labels and reviews are re-read from GitHub just before a merge. The read-only `badcat-host` Chrome host likewise emits no `+1` event for a `no-review` PR (like a draft), and emits one again once the label is removed. MissCat skips `no-review` PRs too.

A review counts only if it is a submitted `COMMENTED` review by a trusted login whose body starts with:

```text
+1
HEAD: <40-hex sha of the PR's current HEAD>

<review evidence>
```

## What MissCat does

- Watches all open PRs in a repository
- Discovers PRs created after MissCat starts
- Detects changes by PR HEAD SHA
- Reviews every new PR HEAD once, whichever profile ran it
- Avoids duplicate reviews
- Remembers reviewed commits across restarts
- Uses an isolated persistent review workspace
- Supports multiple reviewer backends

MissCat does **not** modify code, push commits, or merge PRs.

It watches. It catches. It reviews.

(BadCat is the separate, opt-in merge operator described above.)
