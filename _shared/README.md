[简体中文](../README.zh-CN.md)

# Shared Daily Paper Bio files

Configuration and helper modules used by the Daily Paper Bio skills, for
both the Grok Bot skills in the repository root and the Codex skill texts
under `codex/`.

See the main [README](../README.md) for install, configuration, and usage.

Important files:

- `user-config.json`: public, editable main configuration template.
- `user-config.local.json.example`: copy to `user-config.local.json` for private API keys and machine-specific paths.
- `user-config.local.json`: local private override; ignored by git.
- `cas_quartiles.py` and `data/cas_quartiles_2025.xlsx`: optional CAS journal quartile filter.
- `generate_paper_mocs.py` / `generate_concept_mocs.py`: Obsidian MOC refresh helpers.
- `workflow_state.py`, `audit_challenge.py`, `independent_audit.py`: run-scoped manifests, frozen audits, and one-time audit tokens.

Do not commit real API keys, cookies, personal machine paths, emails, or IP addresses.
