[Documentation](README.md) › GitHub gates

# GitHub gates

A [quality gate](quality-gates.md) can be set to run on GitHub Actions instead of on your machine. This version only reads and validates the settings: every gate still runs its `command` locally, and nothing is pushed.

## Configuration

Put the shared settings in `config.json`:

```json
{
  "quality": {
    "mode": "mixed",
    "github": { "workflow": "ci.yml" },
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
| `quality.github.allowPush` | `false` | Personal consent to push snapshots, set in `config.local.json`. |
| `quality.github.remote` | `"origin"` | The git remote that gets the snapshot. |
| `quality.github.branchPrefix` | `"specloop-ci/"` | Start of the name of the temporary branch. |
| `quality.github.workflow` | none | The workflow file name, for gates that do not set their own. |
| `quality.github.startTimeoutSec` | `300` | Seconds to wait for GitHub to list the run. |
| `quality.github.pollSec` | `15` | Seconds between two status requests. |
| `quality.github.onUnavailable` | `"pause"` | When GitHub gives no result: `"pause"` pauses the run, `"local"` runs the `command` here. |

## Gate keys

`command` is required for every gate, so that it can always run locally.

| Key | Default | Meaning |
|-----|---------|---------|
| `runOn` | `"local"` | `"local"` or `"github"`: where the gate runs in mode `mixed`. |
| `github` | none | The gate's block, with the three keys below. `null` means no block. |
| `github.workflow` | `quality.github.workflow` | The workflow file name. |
| `github.jobs` | all jobs | Glob patterns of the job names that count. |
| `github.logFrom` | none | A regular expression; the reported log starts at its first match. |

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
- [Configuration](configuration.md): the configuration files and their layering.
