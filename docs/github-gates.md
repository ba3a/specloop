[Documentation](README.md) › GitHub gates

# GitHub gates

A [quality gate](quality-gates.md) can be set to run on GitHub Actions instead of on your machine. The Stop hook pushes a snapshot of your work to a temporary branch, waits for the workflow and reads the results, while the other gates run locally. A [manual run](#manual-runs) does the same outside the workflow.

specloop pushes only when you [consent](#consent) and a gate goes to GitHub, and then only to a [temporary branch](#temporary-branch).

## Setup

You need:

- the [GitHub CLI](https://cli.github.com) `gh` on `PATH`, signed in (`gh auth login`);
- a git remote that accepts a push without a password prompt;
- GitHub Actions enabled in the repository.

### 1. Add a workflow

Add a workflow that runs only for the temporary branches, for example `.github/workflows/specloop.yml`:

```yaml
name: specloop
on:
  push:
    branches:
      - 'specloop-ci/**'
permissions:
  contents: read
jobs:
  test:
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, windows-latest]
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 22
      - run: npm ci
      - run: npm test
```

The jobs are `test (ubuntu-latest)` and `test (windows-latest)`. `fail-fast: false` stops a failure on one system from cancelling the other job, which would leave its gate without a result. If you change `quality.github.branchPrefix`, change the pattern too.

### 2. Exclude the prefix from your normal CI

A push starts every workflow whose trigger matches. A workflow with a bare `on: push` also runs for each snapshot. Exclude the prefix:

```yaml
on:
  push:
    branches-ignore:
      - 'specloop-ci/**'
    tags:
      - '**'
```

Keep the `tags` lines only if the workflow must still run for tags: with a branch filter alone it does not. When the trigger already has a `branches` list that does not match the prefix, change nothing. When the list does match, add `'!specloop-ci/**'` as its last entry.

Commit both files.

### 3. Configure the gates

Write the [configuration](#configuration) by hand, or use the guided setup. [`/sl-quality init`](quality-gates.md#presets-and-guided-setup) lists the files in `.github/workflows/`, with no network call. The guided setup then:

- offers a GitHub gate only when one of these workflows runs the project's test command, and checks that it has a `push` trigger for the branch prefix;
- creates or changes no workflow file unless you ask;
- says whether the repository is public;
- asks whether to allow pushes, and writes `allowPush` only after a yes, only to `config.local.json`;
- asks separately whether to set `quality.mode` to `"mixed"`, because a GitHub gate runs locally in the default mode.

### 4. Try it

Run `/sl-quality run --github` before you start a feature. The first GitHub run can show failures that are older than your work: another machine lacks your git identity, runs tests that your system skips, or prints different output. Fix these first, so that a run does not have to.

## Configuration

Put the shared settings in `config.json`:

```json
{
  "quality": {
    "mode": "mixed",
    "github": { "workflow": "specloop.yml" },
    "gates": {
      "types": { "command": "npm run typecheck" },
      "tests": {
        "command": "npm test",
        "runOn": "github",
        "github": { "jobs": ["test (*)"], "logFrom": "failing tests:" }
      }
    }
  }
}
```

Each person who agrees to push sets this in `config.local.json`:

```json
{
  "quality": { "github": { "allowPush": true } }
}
```

| Key | Default | Meaning |
|-----|---------|---------|
| `quality.mode` | `"local"` | `"local"`: every gate runs its `command` here, whatever its `runOn` says. `"mixed"`: each gate runs where its `runOn` says. `"github"`: every gate with a `github` block runs there, the others here. |
| `quality.github.allowPush` | `false` | [Personal consent](#consent) to push snapshots. It counts only in `config.local.json`. |
| `quality.github.remote` | `"origin"` | The git remote that gets the snapshot. |
| `quality.github.branchPrefix` | `"specloop-ci/"` | Start of the name of the temporary branch. |
| `quality.github.workflow` | none | The workflow file name, for gates that do not set their own. |
| `quality.github.startTimeoutSec` | `300` | Seconds to wait for GitHub to list the run. |
| `quality.github.pollSec` | `15` | Seconds between two status requests. |
| `quality.github.onUnavailable` | `"pause"` | [When GitHub gives no result](#when-github-gives-no-result): `"pause"` pauses the run. `"local"` runs the `command` here. |

## Gate keys

`command` is required for every gate, so that it can always run locally.

| Key | Default | Meaning |
|-----|---------|---------|
| `runOn` | `"local"` | `"local"` or `"github"`: where the gate runs in mode `mixed`. |
| `github` | none | The gate's block, with the three keys below. `null` means no block. |
| `github.workflow` | `quality.github.workflow` | The workflow file name. |
| `github.jobs` | all jobs | Glob patterns of the job names that count. |
| `github.logFrom` | none | A regular expression; the reported log starts at its first match, and a shortened message keeps that start. |

## Example: Linux on every step, Windows at the end

With the workflow above, in [feature mode](feature-mode.md):

```json
{
  "quality": {
    "mode": "mixed",
    "github": { "workflow": "specloop.yml" },
    "gates": {
      "linux": { "command": "npm test", "runOn": "github", "github": { "jobs": ["test (ubuntu-latest)"] } },
      "windows": { "command": "npm test", "runOn": "github", "steps": "last", "github": { "jobs": ["test (windows-latest)"] } }
    }
  }
}
```

On all steps but the last, only `linux` is needed, so the engine cancels the run, and with it the Windows job, as soon as the Linux job is complete.

## Duplicate check

A phase `check` always runs locally. When the check of `implement` is the same command (spaces aside) as a gate of `implement` that runs on GitHub in the effective mode, `/sl-quality` warns once, names those gates and shows the setting:

```json
"phases": { "implement": { "check": null } }
```

It covers `feature.stepPhases.implement` too, which takes over this check when it has none of its own. A check of its own gets its own warning and setting.

## Modes and precedence

| Mode | A gate with a `github` block and `runOn: "github"` | A gate with a `github` block and `runOn: "local"` | A gate without a `github` block |
|------|------|------|------|
| `"local"` | local | local | local |
| `"mixed"` | GitHub | local | local |
| `"github"` | GitHub | GitHub | local |

The mode comes from the first of these that sets it: the choice stored for the current run (`qualityMode` in `state.json`, while the run is active, paused or stalled), `config.local.json`, `config.json`, `defaults.json`.

## Switching the mode

`/sl-quality mode` shows the effective mode, the file it comes from, and where each gate runs. `/sl-quality mode local|github|mixed` changes it:

- During a run (status `active`, `paused` or `stalled`) the choice is stored as `qualityMode` in `state.json`, with a history entry. It applies from the next Stop and ends with the run. A check that is already running is not interrupted.
- Without a run, or with `--save`, it is written to `quality.mode` in `config.local.json`, and the other keys are kept. During a run, `--save` sets both. A file that is not a valid JSON object is not overwritten, and nothing changes.

A mode that sends a gate to GitHub needs everything in [Consent](#consent). Otherwise the command lists what is missing and changes nothing.

You can also ask Claude in words: in the chat that owns the run, Claude runs `sh .claude/specloop/run.sh quality mode ...`. See [who may run it](guard-rails.md#switching-the-quality-mode).

## Consent

A snapshot contains unfinished work and unmerged commits, and is public in a public repository. **Deleting the temporary branch does not reliably remove a snapshot:** the commit can stay readable by its id, and the workflow run and its logs stay. So consent is personal: `quality.github.allowPush` counts only in `config.local.json`. `true` in `config.json` gives no consent.

When the mode sends a gate to GitHub, `/sl-go` refuses to start, `/sl-quality mode` refuses the change and `/sl-quality` lists an error, one for each of these problems:

- `allowPush` is not `true` in `config.local.json`;
- the `gh` program is not on `PATH`;
- the project is not a git work tree;
- `quality.github.remote` is not a configured remote.

The Stop hook checks the consent and the work tree again, and a gate that lacks one of them is [broken](quality-gates.md#broken-gates).

## Cost

Runs in a private repository use up the included GitHub Actions usage of its owner, and can be billed beyond it. See [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

## Snapshot

GitHub gets a snapshot: a commit on top of `HEAD` that holds what the [step commit](feature-mode.md) would hold. It has the tracked changes and the new files, without ignored files, `feature.commitExclude` and the files that were already untracked when the run started (`preexistingUntracked`), in single mode too. Making it does not change `HEAD`, the index, your branches or the working tree.

The author, committer and message are fixed, and the dates are those of `HEAD`. So the same content on the same `HEAD` gives the same commit id, and the snapshot does not show your git identity.

## Temporary branch

The snapshot is pushed to one branch: `branchPrefix` plus the current branch name in lower case, with `-` for other characters. When more than `/` had to change, or the name was cut at 50 characters, a short hash of the name is added. With a detached `HEAD` the short commit id is used. Nothing else is pushed, no tags and no submodules.

Before a push, specloop reads the repository that the push goes to. The push is refused, and the gate is broken, when `branchPrefix` is empty, does not give a valid branch name, or gives the current branch, the run's branch or the remote's default branch. Without a known default branch, or with several push URLs, nothing is pushed.

The push runs your `pre-push` hook, because Git LFS needs it. git never prompts for credentials. When the branch already points to the snapshot, it is deleted first, because a push of the same commit starts no run. The branch is deleted only while it points to the pushed commit.

The repository for `gh` comes from the push URL of the remote. It must be an `https`, `ssh` or `user@host:owner/repo` URL.

## Running and waiting

When a gate of the phase goes to GitHub, one Stop does this:

1. It checks [`protect` and `forbid`](quality-gates.md#protected-files) for every gate. A gate that fails here is not sent to GitHub. A check that cannot run, or a failing `block` gate with `failFast`, ends the Stop before anything is pushed.
2. It [reuses earlier passes](quality-gates.md#reusing-a-pass). A GitHub pass is reused without a `gh` call.
3. It pushes the snapshot, if a gate needs a new run.
4. It runs the local gates in declared order, while GitHub runs.
5. It waits for the GitHub gates.

The results are reported in declared order. A workflow edit, a commit or any other change to the tree gives a new snapshot and a new run.

The gates of one Stop share at most one push, and gates with the same workflow share one run.

A gate uses an existing run of the snapshot while its own jobs are in progress or have passed, whatever the conclusion of the run. Only when a gate has no such run is the snapshot pushed. When the runs cannot be listed for `startTimeoutSec`, nothing is pushed for those gates. A missing `gh` gives no result at once. GitHub does not know a workflow that is not on the default branch before its first run, so such a workflow counts as one without runs.

The status of each run is read every `pollSec` seconds. A failed call is retried at the next poll. The waiting ends at these limits:

- `startTimeoutSec` after the push, when GitHub lists no run. The workflow may then have no `push` trigger for `<branchPrefix>**`.
- The gate's `timeoutSec`, when it is set, counted from the push, or from the start of the Stop for an existing run.
- The time budget of the Stop, `quality.timeoutSec`.

A run is cancelled as soon as no gate waits for it. At the end, also after an error, the open runs are cancelled and the temporary branch is deleted. 60 seconds of the budget, at most a quarter of a small one, are kept for this, so local gates get that much less.

With `failFast`, the first failing `block` gate, local or GitHub, ends the waiting and cancels the runs. The first broken gate ends the waiting too. A gate without a result by then keeps its earlier one. With `failFast`, a failure wins over a GitHub gate that has no result, for example a job that GitHub cancelled: that gate is not broken, the phase is blocked and the run does not pause.

## Manual runs

[`/sl-quality run [gate...]`](quality-gates.md#trying-gates-with-run) sends each gate where the effective mode sends it. A flag overrides the mode for that call:

- `--local` runs every gate here. It makes no `gh` call and no push.
- `--github` sends every selected gate with a `github` block to GitHub, also in mode `"local"`. A named gate without a block is refused, and nothing runs. When no gate is named, such gates run here.

A gate on GitHub needs everything in [Consent](#consent). Otherwise the command lists what is missing and runs nothing. Before a push, it prints a line that names the remote and the branch.

A manual run reads `preexistingUntracked`, `baseRef`, `branch` and the ratchet baseline from `state.json`, and writes nothing to it. It reuses no earlier pass, but it uses an existing run of the same snapshot. `failFast` does not apply. `onUnavailable` does. The logs go to `run/quality-manual/`, and each result line names the place and the address of the run.

## Results

| Matching jobs | Gate result |
|---|---|
| At least one ran, and every one that ran succeeded | `pass` |
| Any `failure` | `fail`, or `warn` at that level |
| No failure, and any other conclusion | [no result](#when-github-gives-no-result) |
| No job matches, or all matching jobs were skipped | no result |
| Snapshot, push or lookup failed, `gh` missing, no run in time, a job that did not start, a time limit | no result |

Each result records `ranOn` (`"local"` or `"github"`) and, for GitHub, `url`, the address of the run. The log `run/quality/<gate>.log` of a GitHub gate holds that address, the files that were left out of the snapshot because they were untracked before the run, the output of each failed job (from `logFrom`, else the last 200 lines; up to the last `##[error]` line of the runner, so without the later steps and the cleanup of the job) and the notes of the cleanup, such as a branch that was not deleted.

## Where a gate ran

When a gate has a `github` block, these texts name the place:

- The `{quality_gates}` list that the agent sees marks the gates that run on GitHub.
- `run/quality.md` has a `Ran on` column: `local`, or `GitHub` with the address of the run. A fallback adds the reason.
- `/sl-status` and `/sl-quality` show where each gate ran last, the address of its last GitHub run and the reason of a fallback. `/sl-quality` also shows where each gate runs in the effective mode. The address stays after a later local run, as `lastUrl` in `state.json`.

In a failure message, the failed jobs of a GitHub gate share that gate's part of `maxOutputChars`, so a long log does not hide another job. A log that is too long keeps its start when `logFrom` matched, else its end. `run/last-failure.md` and the gate log hold the full text.

## When GitHub gives no result

`quality.github.onUnavailable` chooses what follows:

- `"pause"` (default): the gate is [broken](quality-gates.md#broken-gates). The run pauses and uses no iteration. The reason names the cause, with the annotations of a job that never started.
- `"local"`: the gate runs its `command` here after the waiting, in the time that is left. **It can start a very slow run without asking.** The result counts. The record has `ranOn` `"local"` and `githubReason`, and the log starts with that reason. If no time is left, or the command is broken, the gate is broken and the reason names both causes. A pass is reused only as a local pass, so the next Stop in a GitHub mode tries GitHub again.

A missing consent, a project that is not a git work tree and a refused `branchPrefix` make the gate broken with both values.

## Troubleshooting

`run/quality/<gate>.log` and the reason of a broken gate name the cause. After a fix, `/sl-go` retries the gate.

**A run never starts.** The reason says that GitHub listed no run of the workflow. Check that:

- the workflow in your working tree has a `push` trigger that matches `<branchPrefix>**`;
- no `paths` or `paths-ignore` filter skips the change;
- the workflow file is tracked or new, not a file that was untracked before the run;
- GitHub Actions is enabled in the repository.

**Not signed in.** The reason says that the runs cannot be listed, with the message of `gh`. Run `gh auth login` (add `--hostname` for GitHub Enterprise) and check with `gh auth status`. The push uses the credentials of git, not of `gh`. git never prompts, so store them in a credential helper or use an SSH key.

**A branch is left over.** A killed session or hook leaves the temporary branch and its run. The next Stop that sends a gate to GitHub from the same branch uses or replaces it, then deletes it. To delete it yourself, delete `specloop-ci/<name>` on the GitHub branches page or with git in your own terminal. [The guard](guard-rails.md#blocked-commands-in-both-modes) stops Claude from doing it during a run.

**A `pre-push` hook runs.** It runs for the push of a snapshot and for the deletion of the branch. If it fails, the push gives no result; if it is slow, it uses the time budget. Let the hook skip remote refs that start with `refs/heads/specloop-ci/`.

**Jobs with `needs`.** GitHub can list such a job only after the jobs that it needs are done. Give each job that must count its own pattern in `jobs`: a single pattern that matches both an early and a later job can decide the gate before the later one is listed. Include the needed job too. When it fails, the gate then fails; without it, the skipped jobs give no result.

**It passes here and fails on GitHub.** Look for a missing git identity, tests that your system skips, output that differs per platform, a shallow checkout (`fetch-depth: 0` gets the history) or a file that is [left out of the snapshot](#snapshot).

## Validation

`/sl-go` and the Stop hook check these settings with the rest of the [quality block](quality-gates.md#validation). They refuse:

- an unknown key or a wrong type;
- an unknown `mode`, `runOn` or `onUnavailable`;
- `runOn: "github"` without a `github` block;
- a `github` block with no workflow, its own or the default;
- a workflow that is not a plain `.yml` or `.yaml` file name, or is not in `.github/workflows/` at the top of the git work tree (the project root when there is none);
- `jobs` that is not a list of non-empty strings, and a `logFrom` that is not a valid regular expression;
- `startTimeoutSec` or `pollSec` that is not a positive integer;
- a `remote` that is empty or starts with `-`;
- a `branchPrefix` that is empty or cannot start a git branch name;
- a `metric`, `{changed_files}` or `{changed_files_file}` on a gate with a `github` block, because they need the local output or files.

A change to these keys during a run counts as a change to the [quality block](quality-gates.md#protected-files). `quality.mode` does not count, and neither does a `quality.github` key that holds its default.

## See also

- [Quality gates](quality-gates.md): the gates, their other keys and their results.
- [How it works](how-it-works.md): the hooks that run the gates.
- [Hacks and limitations](limitations.md#github-gates): what GitHub gates cannot do.
- [Configuration](configuration.md): the configuration files and their layering.
- [Feature mode](feature-mode.md): the step commit that a snapshot matches.
- [Commands](commands.md#sl-quality): the forms of `/sl-quality`.
- [Guard rails](guard-rails.md#switching-the-quality-mode): who may switch the mode.
