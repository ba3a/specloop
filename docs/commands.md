[Documentation](README.md) › Commands

# Commands

`sl-` is the default prefix of the slash commands. The installer's `--prefix` option sets another one (`--prefix ""` gives plain `/spec`, `/go`, …; see [Installation](installation.md#installer-options)), which is stored as `commandPrefix` in the [configuration](configuration.md). This documentation always writes the default.

## `/sl-spec`

`/sl-spec <file>` loads a spec; status `ready`. Clears the previous run's `run/` artifacts (plan, reviews). Refused while a workflow is `active`, `paused` or `stalled`; run `/sl-reset` first. Claude summarizes the spec and waits. A spec that looks too big prints a [size warning](size-warnings.md).

## `/sl-feature`

`/sl-feature <file>` loads a spec in [feature mode](feature-mode.md) (one commit per planned step). Also clears `run/`, and is refused in the same cases.

## `/sl-go`

Start, or resume after pause/stall. The chat that types it becomes the [owner](multiple-chats.md#who-drives) of the workflow.

## `/sl-pause`

Stop driving the session; keep the phase. Works from any chat. A workflow that has not started or is done stays as it is.

## `/sl-status`

Show the state: the raw state JSON in single mode, a step summary in feature mode (see [Context and status](feature-mode.md#context-and-status)). Works from any chat, and lists reviews that arrived too late to count (see [Review attempts](review-attempts.md)).

## `/sl-advance`

Force-pass the current phase. Blocked in a chat that is not the owner while the workflow is `active`. It also works from a run paused by a [broken gate](quality-gates.md#broken-gates): it clears `pausedFor` and moves on. The [quality gates](quality-gates.md#waived-gates) the phase would have run are skipped, not run, and recorded in `qualityWaived` in `state.json`; `/sl-status` and `run/quality.md` list them, and the reviewer treats each as a finding.

## `/sl-reset`

Delete the state and the `run/` artifacts. Blocked in a chat that is not the owner while the workflow is `active`.

## `/sl-update`

`/sl-update [check|skip|never]` checks for a newer kit and applies it, or only reports (`check`), or silences a version (`skip`, `never`). Refused while a workflow is busy. See [Updates](updates.md#the-sl-update-command) for the forms.

## `/sl-quality`

`/sl-quality` lists the [quality gates](quality-gates.md): for each gate in the order it runs, its phases, level, steps and last result with the metric value. It then prints the configuration errors, a warning when `quality.timeoutSec` is above the budget the installed Stop hook leaves (naming the install command that fixes it), and the programs that gates start but that are neither on `PATH` nor files of the project, judged by the first word of each command. It changes nothing and works from any chat. Any other argument prints the usage. See [Quality gates](quality-gates.md#the-sl-quality-command).

`/sl-quality accept` needs a run (status `active`, `paused` or `stalled`) and refuses with an explanation otherwise. It takes the protected files, the `quality` block and the forbidden lines as they are now as the run's own, so the gates stop reporting them, and prints each change it accepted. Only a person can run it: Claude cannot invoke it, and PreToolUse denies it in Bash. See [Quality gates](quality-gates.md#accepting-changes).

`/sl-quality init [preset]` starts guided setup of the `quality` block. It refuses while a run is going (status `active`, `paused` or `stalled`). Otherwise it prints the [presets](quality-gates.md#presets-and-guided-setup) whose detect files exist in the project, or the named preset, each with its block; an unknown name lists the valid ones. It also lists the workflow files, for [GitHub gates](github-gates.md#setup). It changes nothing: the command template then has Claude adapt the preset, try the gates with `quality run` and write the `quality` key of `config.json` only after you approve. See [Quality gates](quality-gates.md#presets-and-guided-setup).

`/sl-quality mode [local|github|mixed [--save]]` shows or changes where the gates run: for the current run, or in `config.local.json` with `--save` or without a run. Claude may run it in the chat that owns the run. See [GitHub gates](github-gates.md#switching-the-mode).

`/sl-quality run [--local|--github] [gate...]` runs the named gates, or all of them, now and in declared order, each where the mode or the flag sends it ([manual runs on GitHub](github-gates.md#manual-runs)), with the same runner, exit-code and metric rules and time budget as a run, but with no change to the workflow: no state write, no iteration, no pause. It prints one line per gate with its result, duration, metric value and log path, then the end of the output of each gate that did not pass. Logs go to `run/quality-manual/`; `run/quality/` is untouched. It honours neither `steps` nor the phase, and does not check protected files or forbidden lines. An unknown gate name prints the valid names. Because it can outlast the time limit of a `!` line, that line runs no gate, and the command template has Claude run them once through Bash with a suitable timeout. See [Quality gates](quality-gates.md#trying-gates-with-run).

`/sl-status` also prints one line per gate from the last gate run, and the gates a person waived.

With a tier or a phase `agent` key in use, `/sl-status` also shows the tier, the escalation, the settings of each delegated phase and unused tier entries. See [Status](agent-models.md#status).

## Notes

Claude cannot run `/sl-spec`, `/sl-feature`, `/sl-go`, `/sl-advance`, `/sl-pause`, `/sl-reset`, `/sl-quality` or `/sl-update` itself: their templates set `disable-model-invocation: true`, so taking over a workflow or force-passing a phase is always your decision.

If specloop is busy (another process holds `state.lock`), a command prints one line asking you to retry and changes nothing.

## See also

- [How it works](how-it-works.md): the phases the commands move through.
- [Several chats in one project](multiple-chats.md): which chat may run which command.
- [Updates](updates.md): the forms of `/sl-update`.
- [Configuration](configuration.md): `commandPrefix`.
- [Quality gates](quality-gates.md): what `/sl-quality` lists, runs and accepts.
- [GitHub gates](github-gates.md): `/sl-quality mode` and runs on GitHub.
