# Changelog

All notable changes to specloop are recorded here. The format follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). To update a project, see [Installation](docs/installation.md#updating).

## [Unreleased]

## [0.6.1] - 2026-12-26

### Fixed

- The failure message of a GitHub gate shows the failure instead of the cleanup of the job. The log of a failed job now ends at the last `##[error]` line of the runner, and a log that starts at `logFrom` keeps its start when the message is shortened. See [Where a gate ran](docs/github-gates.md#where-a-gate-ran).

## [0.6.0] - 2026-12-25

### Added

- GitHub gates: a quality gate can run on GitHub Actions. specloop pushes only with your consent, and then only to a temporary branch. The guide covers setup, consent, cost and troubleshooting. Not yet verified against a real GitHub repository. See [GitHub gates](docs/github-gates.md).
- Configuration keys for these gates: `quality.mode`, `quality.github`, and the gate keys `runOn` and `github`. `/sl-go` and the Stop hook validate them.
- The Stop hook runs the gates that the mode sends to GitHub: it pushes a snapshot to a temporary branch, runs the local gates meanwhile and reads the results. No result pauses the run by default. Each gate result records `ranOn` and, for GitHub, `url`. See [Running and waiting](docs/github-gates.md#running-and-waiting).
- With `quality.github.onUnavailable` `"local"`, a gate that gets no result from GitHub runs its `command` locally, and its record keeps the reason. See [When GitHub gives no result](docs/github-gates.md#when-github-gives-no-result).
- When the quality mode sends a gate to GitHub, `/sl-go` requires personal consent (`quality.github.allowPush` in `config.local.json`), `gh`, a git work tree and the configured remote. See [Consent](docs/github-gates.md#consent).
- When a gate has a `github` block, `run/quality.md`, `/sl-status`, `/sl-quality` and the gate list of the agent show where each gate runs or ran. The failed jobs of a GitHub gate share the message limit. See [Where a gate ran](docs/github-gates.md#where-a-gate-ran).
- `/sl-quality run` sends each gate where the mode sends it, and `--local` or `--github` overrides that for one call. It says before a push that it pushes. See [Manual runs](docs/github-gates.md#manual-runs).
- `/sl-quality mode` shows where the gates run and switches the mode, for the run or in `config.local.json`. Claude may run it in the chat that owns the run, not in a subagent. See [Switching the mode](docs/github-gates.md#switching-the-mode).
- `/sl-quality init` lists the workflow files, and the guided setup offers GitHub gates and asks separately for push consent and for mode `"mixed"`. See [Setup](docs/github-gates.md#setup).
- `/sl-quality` warns when the `implement` check runs the same command as a gate on GitHub. See [Duplicate check](docs/github-gates.md#duplicate-check).

### Changed

- The final message of a feature run says that specloop does not push the feature branch, instead of that it never pushes.

### Fixed

- PreToolUse now also denies the commands that only a person may run when their arguments are quoted.
- A typed `/sl-quality run` now runs the gates once, through Bash, not also in the `!` line of the command.
- A command no longer fails without output when a result holds a character that the console encoding lacks.
- A gate no longer reuses an earlier pass when a file changed but kept its size and modification time, right after git wrote its index.

## [0.5.0] - 2026-12-22

### Changed

- Agent settings are applied, not demanded: with `agents.enforce`, PreToolUse puts the phase's `model` and `effort` into a main-session `Agent` call that lacks them, instead of denying the call until Claude repeats it. Not yet verified in a live run. See [Enforcement](docs/agent-models.md#enforcement).
- Size warnings no longer stop a run. A big spec starts on the first `/sl-go`, and a plan with too many items shows the warning and continues in `implement`. See [Size warnings](docs/size-warnings.md).
- The planning and replanning instructions ask for the fewest steps that still make coherent commits, instead of many small steps of about 300 changed lines. See [Feature mode](docs/feature-mode.md).
- The rule to run long commands in the foreground is only in `delegate.md`, and the rule to run targeted tests is only in the implement phase files. The shipped agents no longer repeat them. An override of `delegate.md` must keep the foreground rule. See [Gates while a subagent runs](docs/delegation.md#gates-while-a-subagent-runs).

### Removed

- `agents.maxDenials`, the denial count, and the "not applied" notes in the history, the Stop message and `/sl-status`. A `config.json` that still sets the key stays valid; the key has no effect. See [Enforcement](docs/agent-models.md#enforcement).

## [0.4.0] - 2026-12-22

### Added

- Gate history entries in a delegated phase with agent settings carry `model` and `effort` (only those set). See [History](docs/agent-models.md#history).
- Agent settings in `/sl-status`: the run tier, the escalation origin and reason, the effective model and effort of each delegated phase, unused tier entries and the not-applied note. Output is unchanged when no tier and no `agent` key is in use. See [Status](docs/agent-models.md#status).
- Escalation on stall: with `agents.escalateOnStall` (default `true`), a run on a tier with `escalateTo` that reaches `maxIterations` moves to that tier instead of stalling. It resets the iteration counter, starts a new attempt, keeps the working tree, restarts at the stalled phase (`feature.stepInitialPhase` in a step), records an `escalated` history entry and names both tiers in the Stop message. A broken gate never escalates. See [Escalation on stall](docs/agent-models.md#escalation-on-stall).
- Escalation after rejections: with `agents.escalateAfterRejects` above 0, the N-th review rejection of a step (single mode: of the run) on a tier with `escalateTo` moves the run to that tier instead of returning to the previous phase. It counts rejections per step in `rejectCounts`, resets the count, and restarts at `feature.stepInitialPhase` (single mode: the `onReject` phase). See [Escalation after rejections](docs/agent-models.md#escalation-after-rejections).
- Enforcement of agent settings: with `agents.enforce` (default `true`), PreToolUse denies a main-session `Agent` or `Task` call in a delegated phase whose `model` or `effort` differs from the phase's settings, and names the `subagent_type`, `model` and `effort` to pass. Denials are counted per attempt in `agentDenials`. The installer adds `Agent|Task` to the PreToolUse matcher; run it again to update. See [Enforcement](docs/agent-models.md#enforcement).
- Give-up of agent settings enforcement: after `agents.maxDenials` denials in an attempt the next `Agent` call is allowed, the history records `agentSettings: "not applied"`, and the Stop message notes that the Claude Code version may lack the parameter. The next attempt enforces again. See [Enforcement](docs/agent-models.md#enforcement).
- `agents` block and phase `agent` key: named tiers (`light`, `standard`, `heavy`) set the model and effort of delegated phases, and `config.local.json` can pick a tier. `/sl-go` refuses an invalid block. The delegation preamble gets an `{agent_settings}` placeholder that names the Agent tool arguments, and the context header shows the phase's settings and the tier, such as `(haiku, effort high, tier light)`. Enforcement and escalation follow in later steps. See [Model and effort per phase](docs/agent-models.md).
- Documentation: [Native Claude Code features](docs/native-features.md) lists `/goal`, workflows, agent teams, deny rules, worktrees, plugins and agent definitions with what each does, what specloop uses it for and why it does not replace the engine. It states the check date and the Claude Code version.
- `feature.branchMode` (`"create"` by default, or `"current"`): with `"current"` a feature run records the checked-out branch and creates none, so it can run in a linked worktree (`claude -w`) on that worktree's branch. The refusals for a detached `HEAD` and a dirty tree stay; another value makes `/sl-go` refuse. See [Branch](docs/feature-mode.md#branch) and [Git worktrees](docs/installation.md#git-worktrees).
- A passing gate is not rerun when nothing it depends on changed. The key is the gate name, its definition and command, and a content hash of the working tree (tracked changes, untracked files, HEAD), stored with `qualityResults`. Any change reruns it; a failed, warned, broken or missing result always runs. See [Reusing a pass](docs/quality-gates.md#reusing-a-pass).
- A logo. The README shows it, and the logo, favicons and social preview image are in [`assets/brand/`](assets/brand/README.md).
- Quality gates: named commands such as a linter, the test suite or a coverage report that a phase must pass before the workflow leaves it. They are declared in the new `quality` block (`timeoutSec`, `failFast`, `legacy`, `gates`; an empty `gates` block changes nothing). `gates` is an object in declared order, so `config.local.json` can change one key of one gate or set a gate to `null` to remove it. `/sl-go` validates the block and refuses to start or resume while it has errors. See [Quality gates](docs/quality-gates.md).
- Gates run after a phase's `check` passes, by default in `implement`, in single mode and in feature-mode steps (planning and replanning never run them). A failing `block` gate keeps the phase and uses one iteration however many gates failed; one message lists every failure with its `hint` and the end of its output, `quality.failFast` stops at the first, and a failing `warn` gate is only reported. A gate with `steps: "last"` runs once, on the last step, and moves when a replan adds a step. Output goes to `run/quality/<gate>.log` and `run/quality.md`, the last results to `qualityResults` in `state.json`. See [Running gates](docs/quality-gates.md#running-gates) and [Feature mode](docs/quality-gates.md#feature-mode).
- Pass criteria: `passExitCodes` (default `[0]`) and a `metric` read from the output or a project file with a regular expression (`pattern`) or a dotted JSON path (`json`), held to inclusive `min` and `max` limits. See [Pass criteria](docs/quality-gates.md#pass-criteria).
- Broken gates pause the run instead of failing it, using no iteration: exit code 126 or 127, a timeout, a command that cannot be started, an unreadable metric, a used-up budget or an invalid definition. `pausedFor` in `state.json` records the gate and the reason; `/sl-go` retries and `/sl-advance` skips. `quality.timeoutSec` is one time budget for all gates of a stop, and the installer sizes the Stop hook as `checkTimeoutSec + quality.timeoutSec + 60`, records it in `manifest.json` as `stopTimeoutSec` and caps the effective budget by it; run the installer again after raising a timeout. See [Broken gates](docs/quality-gates.md#broken-gates) and [Time budget](docs/quality-gates.md#time-budget).
- Existing problems: a command may contain `{changed_files}` and `{changed_files_file}` (the files this run changed, compared with `HEAD` for a feature-mode `steps: "each"` gate and with `baseRef` otherwise), narrowed by `changedGlob`; single mode now records `baseRef` and `preexistingUntracked` on its first `/sl-go` in a git repository without requiring a clean tree. `legacy: "ratchet"` lets a gate with a `metric` pass when the value is no worse than the one measured before the run, once, on the Stop that passes the planning phase, stored in `qualityBaseline`. See [Changed files](docs/quality-gates.md#changed-files) and [Existing problems](docs/quality-gates.md#existing-problems).
- Protection against gaming a gate: `protect` (files and directories the run may not change) and `forbid` (patterns that new lines may not match). The first `/sl-go` stores SHA-256 fingerprints of the protected files and the `quality` block in `qualityFingerprints`; before a gate's command runs, a changed file, a forbidden added line or a changed `quality` block fails the gate, however the change was made, Bash included. PreToolUse also denies `Edit`, `Write`, `MultiEdit` and `NotebookEdit` on protected paths, and Bash commands containing `run.sh advance` or `run.sh quality accept`, as early feedback. `/sl-quality accept` lets a person allow the current state (`qualityAccepted`). See [Protected files](docs/quality-gates.md#protected-files), [Forbidden patterns](docs/quality-gates.md#forbidden-patterns), [Accepting changes](docs/quality-gates.md#accepting-changes), [Guard rails](docs/guard-rails.md#protected-quality-gate-files) and [Hacks and limitations](docs/limitations.md#pretooluse-is-only-early-feedback).
- The reviewer and the agent see the gates: the `{quality_gates}` placeholder renders the gates of the current phase and step with their protected paths and forbidden patterns, and the shipped `review.md` and `step-review.md` tell the reviewer to read `run/quality.md`, judge warnings and accepted changes, and treat a waived gate as a finding unless the spec allows it. The phase brief lists `run/quality.md`, and feature-mode steps move `quality.md` and `quality/` to `run/steps/<id>/`. `/sl-advance` skips the gates of the phase it passes and records them in `qualityWaived`; `/sl-status` and `run/quality.md` list them. See [What the agent and the reviewer see](docs/quality-gates.md#what-the-agent-and-the-reviewer-see) and [Waived gates](docs/quality-gates.md#waived-gates).
- `/sl-quality`: with no argument it lists the gates with their last results, the configuration errors, a budget warning and the programs that are not on `PATH`; `run [gate...]` runs gates now without any change to the workflow, with logs in `run/quality-manual/`; `accept` is described above; `init [preset]` starts guided setup from the shipped presets `kotlin-gradle`, `java-gradle`, `java-maven`, `python`, `node`, `go` and `rust` (`presets/<name>.json`, replaced on update, never applied by themselves) and writes the `quality` key of `config.json` only after you approve. `/sl-status` prints one line per gate. See [The /sl-quality command](docs/quality-gates.md#the-sl-quality-command), [Presets and guided setup](docs/quality-gates.md#presets-and-guided-setup) and [Commands](docs/commands.md#sl-quality).
- Subagent definitions: the installer copies `specloop-planner.md`, `specloop-implementer.md`, `specloop-reviewer.md` and `specloop-orchestrator.md` to `.claude/agents/`, records them in `manifest.json` under `agents`, lists them in the managed `.gitignore` block, replaces them on every install and removes exactly them on uninstall. Your own files in `.claude/agents/` are never touched. The three role agents carry the standing rules and craft rules of their role; the orchestrator may only use `Agent`, `Read`, `Grep` and `Glob`. Nothing selects them yet. See [Files and ownership](docs/how-it-works.md#files-and-ownership).
- A phase may set `subagent`, the agent that runs it when delegated. The shipped phases default to `specloop-planner` (`plan`, `feature-plan`, `feature-replan`), `specloop-implementer` (`implement`) and `specloop-reviewer` (`review`); a phase you add uses `general-purpose`. `/sl-go` refuses a name that does not match `^[A-Za-z0-9][A-Za-z0-9_-]*$`. Existing `config.json` files keep working unchanged. See [Choosing the subagent](docs/delegation.md#choosing-the-subagent).
- The orchestration preamble names the phase's `subagent_type`: `delegate.md` has a `{subagent}` placeholder, and the delegated-phase context line and the `enforceDelegation` denial name it too. An override of `delegate.md` without `{subagent}` keeps working. See [The orchestrator and the phase brief](docs/delegation.md#the-orchestrator-and-the-phase-brief).

- `/sl-go` appends a `[specloop] Note:` when a delegated phase names a subagent that has no file in `.claude/agents/` or `~/.claude/agents/`: the Agent tool fails for it until the installer runs again. The run still starts. See [Choosing the subagent](docs/delegation.md#choosing-the-subagent).

- Documentation: `claude --agent specloop-orchestrator` as an experimental route to enforced delegation. The main thread gets only `Agent`, `Read`, `Grep` and `Glob`, so it cannot edit files or run Bash. The by-hand checks are not yet reported. `feature.enforceDelegation` stays for sessions without `--agent`. See [The orchestrator agent route](docs/delegation.md#the-orchestrator-agent-route) and [Hacks and limitations](docs/limitations.md#delegation-is-instruction-only-and-not-guaranteed).

### Changed

- The craft rules of the implementer and the reviewer (work test-first, no leftover debug code, follow the project's conventions, look for correctness bugs and edge cases) moved from the shipped phase files into the bodies of `specloop-implementer` and `specloop-reviewer`. Non-delegated phases no longer carry these rules. The phase files keep the verdict lines, `replan.md`, `last-failure.md`, acceptance coverage, step scope and the quality-gate review items. See [Choosing the subagent](docs/delegation.md#choosing-the-subagent).
- The shipped implement instructions (`implement.md`, `step-implement.md`) and `specloop-implementer` tell the agent to run only targeted tests, plus the linter and type checker, and to leave the full suite to the quality gates, which are the guarantee. This avoids running the suite twice. See [Choosing the subagent](docs/delegation.md#choosing-the-subagent) and [Running gates](docs/quality-gates.md#running-gates).
- The documentation moved from one long `README.md` into focused pages under [`docs/`](docs/README.md). The README is now a short introduction. Old README anchors such as `README.md#feature-mode` no longer exist; use the page for the topic, for example [Feature mode](docs/feature-mode.md). Behaviour is unchanged.

### Fixed

- On Windows, a check, gate or git call that times out is now killed with every process it started. Processes started through Git Bash often survived and slowed down the retry. If processes may still be running, the timeout message says so. See [Timeouts](docs/configuration.md#timeouts).
- Tests no longer inherit `CLAUDE_PROJECT_DIR`. Under the quality gates, a hook subprocess in `tests/test_multi_chat.py` paused the real run instead of the test project.
- A `verdict` check no longer approves a review that only mentions `VERDICT: APPROVE`, for example inside a sentence, a code block or a quotation, while requesting changes. The check now reads whole verdict lines and the last one wins; a marker in a fenced or indented code block or a blockquote does not count. `reject` is optional. See [Verdict lines](docs/phases.md#verdict-lines).

## [0.3.0] - 2026-10-31

### Added

- Update checks. specloop compares the installed kit with the clone it was installed from and tells you at a safe point when a newer version exists. See [Updates](docs/updates.md).
- `/sl-update` with the forms `check`, `skip` and `never`. A plain `/sl-update` fast-forwards the clone and reinstalls the kit into the project. See [Commands](docs/commands.md#sl-update).
- The `update` configuration block (`mode`: `off`, `notify` or `auto`; `intervalHours`; `timeoutSec`). Checks are off when `CI` or `SPECLOOP_DISABLED=1` is set.
- `config.local.json`, a personal, git-ignored configuration layer merged over `config.json`. The installer never creates, changes or removes it. See [Configuration](docs/configuration.md#personal-configuration-configlocaljson).
- `manifest.json` records `source`, the clone that ran the installer. A kit installed before 0.3.0 cannot check for updates until you rerun `install.py <project>` once from the clone.
- `/sl-status` shows the update state.

### Changed

- The update notice is added to the final message of a finished workflow.
- Subprocesses started by the engine now honour their timeouts.

## [0.2.1] - 2026-10-30

### Added

- Several chats in one project are safe. A workflow has one owner, the chat that last typed `/sl-go`; hooks in other chats leave it alone, and `/sl-advance` and `/sl-reset` are blocked there while the workflow is active. See [Several chats in one project](docs/multiple-chats.md).
- Reviews and replan requests belong to an attempt under `run/attempts/`, so a late result cannot count for a later step. `/sl-status` lists late reviews. See [Review attempts](docs/review-attempts.md).
- The Stop hook does nothing while the task registry lists a running subagent, workflow or teammate. See [Delegating a phase](docs/delegation.md).

### Changed

- State writes are atomic and locked, so a `/sl-pause` is never lost.
- `/sl-spec` and `/sl-feature` are refused while a workflow is active, paused or stalled.
- Overrides written for 0.2.0 or earlier that send a review to `{run_dir}/review.md` or a replan request to `{run_dir}/replan.md` must switch to `{review_file}` and `{attempt_dir}/replan.md`. `/sl-go` warns about each such file. See [Installation](docs/installation.md#updating).

## [0.2.0] - 2026-10-29

### Added

- Feature mode (`/sl-feature`): a planning subagent splits the spec into steps; each step runs implement → review and ends in one commit on a dedicated branch. See [Feature mode](docs/feature-mode.md).
- Guard rails for feature runs: blocked git commands, protection of the approved steps file. See [Guard rails](docs/guard-rails.md).
- Replanning a feature run when a step shows that the rest of the plan is wrong (`feature.replan`: `stall` or `auto`). See [Replanning](docs/replanning.md).
- Phase delegation (`delegate`), the phase brief, `run/last-failure.md` and `feature.enforceDelegation`. See [Delegating a phase](docs/delegation.md).
- `steps.json` validation and the `steps` check type. See [Phases](docs/phases.md).
- Size warnings for specs and plans that are too big for single mode. See [Size warnings](docs/size-warnings.md).
- The installer keeps a managed `# >>> specloop` block in `.gitignore`; `--no-gitignore` skips it. See [Installation](docs/installation.md).

## [0.1.0] - 2026-10-29

### Added

- First release: the single-mode plan → implement → review loop, driven by the Stop, PreToolUse, SessionStart and UserPromptSubmit hooks.
- Slash commands `/sl-spec`, `/sl-go`, `/sl-pause`, `/sl-status`, `/sl-advance` and `/sl-reset`.
- A project installer for POSIX shells and Windows, with test command detection. See [Installation](docs/installation.md).
