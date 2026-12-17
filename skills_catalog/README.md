# Patchwork-Use Distilled Skills Catalog

This directory contains bundled, verified, parameterized deterministic skills (`*.skill.json`) together with their exported MaaFramework Pipeline v2 counterparts (`*.maa.json`).

Every skill in this catalog follows the Patchwork-Use **Explore → Distill → Verify → Replay** lifecycle:

- **Status**: `verified`
- **Multi-tier `TargetBinding` resolvers**: deterministic-first (`uia` / `dom` → `template` → `ocr` → `vision_grounding` fallback)
- **Explicit `preconditions` & `postconditions`**: machine-checkable assertions evaluated by `OutcomeVerifier`
- **MaaFramework Pipeline v2 Export**: each `*.maa.json` is generated directly via `SkillCompiler.export_to_maa_pipeline(skill)`

## Bundled Skills

| Skill ID | Scope | Parameters | Postconditions | Files |
| --- | --- | --- | --- | --- |
| `desktop_save_as_document` | `desktop` | `window_title`, `output_path`, `min_bytes` | `file_exists`, `file_nonempty` | `desktop_save_as_document.skill.json`, `desktop_save_as_document.maa.json` |
| `browser_web_form_and_export` | `browser` | `report_url`, `query`, `output_csv_path`, `expected_columns` | `file_exists`, `csv_columns` | `browser_web_form_and_export.skill.json`, `browser_web_form_and_export.maa.json` |
| `windows_app_launch_and_healthcheck` | `desktop` | `window_title`, `ready_log_path`, `launch_command` | `window_title_contains`, `file_exists`, `file_nonempty` | `windows_app_launch_and_healthcheck.skill.json`, `windows_app_launch_and_healthcheck.maa.json` |
| `git_ci_build_verify_loop` | `hybrid` | `build_command`, `window_title`, `report_path` | `process_exit_zero`, `window_title_contains`, `json_valid` | `git_ci_build_verify_loop.skill.json`, `git_ci_build_verify_loop.maa.json` |

## CLI Usage

```bash
# List all bundled verified skills (loads skills_catalog/ by default)
patchwork-use skill list

# Search skills by keyword
patchwork-use skill search --query csv

# Run a skill (dry-run by default; gated through ActionGateway)
patchwork-use skill run desktop_save_as_document --params-json '{"output_path": "report.txt"}'

# Export a verified skill to MaaFramework Pipeline v2 JSON
patchwork-use skill export-maa --skill-id desktop_save_as_document --output out.maa.json
```

## MCP Usage (`PatchworkMcpServer`)

When `PatchworkMcpServer` is started without a custom `skill_provider`, it automatically loads the bundled `skills_catalog/` skills (read-only) alongside adapter skills:

- `tools/call` → `skill.list` (optional `{"query": "..."}`) discovers all 4 catalog skills with full metadata.
- `tools/call` → `skill.run` (`{"skill_id": "desktop_save_as_document", "params": {"output_path": "..."}}`) executes the skill through `ActionGateway`.
