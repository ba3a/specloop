---
description: "specloop: list the quality gates and set them up"
argument-hint: [run [--local|--github] [gate...]|init [preset]|mode [local|github|mixed [--save]]|accept]
disable-model-invocation: true
allowed-tools: Bash(sh .claude/specloop/run.sh:*)
---
!`sh .claude/specloop/run.sh quality --typed "$ARGUMENTS"`

Show the output above as it is, then summarize in one line what needs the user's attention, if anything. Do not run any other command or change any file, except as the next paragraph and the guided setup below say. The forms of /{{prefix}}quality are `run [--local|--github] [gate...]`, `init [preset]`, `mode [local|github|mixed [--save]]` and `accept`.

`quality run` may outlast the time limit of a `!` line, so that line runs no gate. When the arguments start with `run`, run `sh .claude/specloop/run.sh quality run` with the same flags and gate names, each as its own word (for example `sh .claude/specloop/run.sh quality run --github tests`), through the Bash tool instead, in the foreground, with a `timeout` long enough for the gates (up to 600000 ms), and show that output. If gates on GitHub can take longer than that, set `run_in_background` and show the output when the command ends.

## Guided setup: `init`

When the arguments start with `init`, the output above is a starting point, not the result. If it says nothing was set up because a run is going, stop there. Otherwise set up the `quality` block of this project with the user:

1. Read the project's build files (for example `build.gradle.kts`, `pom.xml`, `pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml`) and the tool configuration files next to them. If no preset was printed, or the project fits none, build the block from what the project has. Never invent a tool the project does not use.
2. Adapt the preset. Keep only the gates whose tasks and tools exist: for Gradle, check with `./gradlew tasks --all` that a task such as `detekt` exists; drop the gates for tools that are not set up, and add a gate for a tool the project has that the preset lacks. Adjust commands to the project's real setup.
3. Propose `protect` entries (the tool's configuration files and directories that exist) and `forbid` entries (the pattern that suppresses the tool's findings, with a `glob` and a `message`). Forbidding a pattern only helps if the project does not already use it legitimately.
4. Run every gate once with `sh .claude/specloop/run.sh quality run`, through the Bash tool in the foreground with a `timeout` up to 600000 ms. If the project is not clean today, suggest a baseline of the tool itself (for example a detekt baseline file) or `legacy: "ratchet"` on a gate with a `metric`, instead of a gate that can never pass. Fix commands that are `broken` (missing tool, wrong path) before going on.
5. Offer a GitHub gate only if a workflow that the output above lists in `.github/workflows/` runs the project's test command. Read the workflow to check that, and that it has a `push` trigger that matches the branch prefix (`quality.github.branchPrefix`, by default `specloop-ci/**`). If the trigger is missing, say so and what to add, and offer no GitHub gate. Never create or change a workflow file unless the user asks. A GitHub gate has `runOn: "github"`, a `github` block with `workflow` and `jobs`, and keeps its `command`.
6. Show the user the proposed block and the results of the run, and ask whether to write it. Write nothing before the user approves.
7. After approval, write the block to `.claude/specloop/config.json` as its `quality` key. Change only that key and keep every other key of the file as it is. Never write `allowPush` to this file.
8. If the written block has a GitHub gate, find out whether the repository is public with `gh repo view <push URL of the remote> --json visibility`, and tell the user. If `gh` cannot say, say that the visibility is unknown. Then ask, as a question of its own, whether to allow pushes: specloop pushes snapshots of the work, with unfinished changes and unmerged commits, to a temporary branch, and in a public repository everyone can see them, also after the branch is deleted. Only after a yes, set `quality.github.allowPush` to `true` in `.claude/specloop/config.local.json`, and keep every other key of that file. If the file is not valid JSON, do not touch it; say why. This is the only change to make to that file by hand.
9. A GitHub gate runs locally in the default mode. So, after a yes to the pushes, ask as another question of its own whether to set `quality.mode` to `"mixed"`. Only after a yes, run `sh .claude/specloop/run.sh quality mode mixed`, and show its output.
10. If the block's `timeoutSec` is above the budget `/{{prefix}}quality` reports as the one in force, say that the install command it prints must be run again, because the Stop hook's timeout is written at install.
