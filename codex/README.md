[简体中文](../README.zh-CN.md)

# Codex skill texts

This folder keeps the November 2026 Codex versions of the Daily Paper Bio
skills, taken from a local `~/.codex/skills` checkout. The Python pipeline
in the repository root is shared: these files are the Codex-oriented
`SKILL.md` instructions only (PowerShell examples, Codex subagent UUIDs,
and the two-agent audit controller language).

## Install for Codex

From the repository root:

```bash
mkdir -p ~/.codex/skills
cp -R _shared daily-papers daily-papers-fetch daily-papers-review \
  daily-papers-notes paper-reader generate-mocs ~/.codex/skills/
# Replace the Grok Bot SKILL.md files with the Codex texts:
cp -R codex/daily-papers/. ~/.codex/skills/daily-papers/
cp -R codex/daily-papers-fetch/. ~/.codex/skills/daily-papers-fetch/
cp -R codex/daily-papers-notes/. ~/.codex/skills/daily-papers-notes/
cp -R codex/daily-papers-review/. ~/.codex/skills/daily-papers-review/
cp -R codex/generate-mocs/. ~/.codex/skills/generate-mocs/
cp -R codex/paper-reader/. ~/.codex/skills/paper-reader/
```

On Windows PowerShell, copy the same directories into
`$env:USERPROFILE\.codex\skills\`, then overlay the `codex\*` skill
texts.

Configure `_shared/user-config.json` and
`_shared/user-config.local.json` after the copy. The optional
`playwright/` helper skill remains in the repository root if you still
want it for Codex browser sessions. Grok Bot users should follow the
root README instead, and can ignore this folder.
