---
name: generate-mocs
description: >-
  Rebuild Obsidian map-of-content (MOC) / index pages for paper notes and
  concepts. Use when the user asks to update indexes, refresh paper and
  concept catalogs, or refresh MOCs (Chinese triggers include 更新索引,
  更新论文和概念目录, 刷新MOC).
---

# Generate MOCs (Grok Bot)

Use this skill to rebuild the Obsidian catalog / navigation pages (MOCs)
by hand. Daily closeout can also refresh them when
`automation.auto_refresh_indexes` is true; a user-initiated run of this
skill ignores that switch and always rebuilds.

Run commands from `REPO_ROOT`.

## 0. Read shared config

Load `_shared/user-config.json`, then overlay
`_shared/user-config.local.json` if it exists. Resolve:

- `VAULT_PATH` from `paths.obsidian_vault`
- `NOTES_PATH = {VAULT_PATH}/{paper_notes_folder}`
- `CONCEPTS_PATH = {NOTES_PATH}/{concepts_folder}`
- `AUTO_REFRESH_INDEXES`, `GIT_COMMIT_ENABLED`, `GIT_PUSH_ENABLED`

`GIT_PUSH_ENABLED` can be true only when `GIT_COMMIT_ENABLED` is true.

Do not print API keys or other secret values from the local config.

## Steps

1. Rebuild concept catalog pages:

```bash
python3 _shared/generate_concept_mocs.py
```

2. Rebuild paper catalog pages:

```bash
python3 _shared/generate_paper_mocs.py
```

3. Report how many directories were scanned, how many catalog pages were
   created or updated, and where they were written.

## Git automation

Defaults are `AUTO_REFRESH_INDEXES=true`, `GIT_COMMIT_ENABLED=false`,
and `GIT_PUSH_ENABLED=false`.

Only if `GIT_COMMIT_ENABLED` is true:

1. Check that `VAULT_PATH/.git` exists.
2. Run `git add` and confirm there are staged changes.
3. Commit only when both checks pass.

Push only when `GIT_PUSH_ENABLED` is true *and* the vault already has a
remote. Never invent a remote or force-push. If this skill is running
inside a routine that did not explicitly ask to push the vault, leave
git alone even when the flags are true, and mention that the flags are
set so the user can decide.

## Requirements

- Catalog logic must come from this repository's scripts, not from
  `VAULT_PATH/scripts/*`.
- Re-runs should be idempotent.
