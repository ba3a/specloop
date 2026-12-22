[Documentation](README.md) › Size warnings

# Large specs and plans

A single plan → implement → review cycle works best for changes that fit in one commit. specloop warns when a spec or plan looks bigger than that, and recommends `/sl-feature` ([feature mode](feature-mode.md), which splits work into multiple commits) instead.

| Key | Default | Check |
|-----|---------|-------|
| `largeSpecWarning.maxLines` | `200` | spec has more lines than this |
| `largeSpecWarning.maxWords` | `2000` | spec has more words than this |
| `largeSpecWarning.maxPlanItems` | `12` | `run/plan.md` has more checklist items (`- [ ]` / `- [x]`) than this |

- **Spec size.** `/sl-spec` prints a warning with the spec's line and word counts and the limits.
- **Plan size.** When the `plan` phase passes with too many checklist items, you see a warning with the count and the limit.

A warning never stops the run. To split the work into commits, run `/sl-pause` if the run is active, then `/sl-reset` and `/sl-feature`.

Set a key to `null` to disable that check, or the whole block to disable all of them:

```json
{ "largeSpecWarning": { "maxPlanItems": null } }
```

## See also

- [Feature mode](feature-mode.md): the alternative for big specs.
- [Commands](commands.md): `/sl-spec`, `/sl-feature` and `/sl-go`.
- [Configuration](configuration.md): where the `largeSpecWarning` block is set.
