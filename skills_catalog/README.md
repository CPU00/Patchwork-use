# Patchwork-Use Distilled Skills Catalog

This directory contains 8 bundled, verified, parameterized deterministic skills (`*.skill.json`), their exported MaaFramework Pipeline v2 counterparts (`*.maa.json`), and machine-readable distillation provenance records (`records/*.distillation.json`).

Every skill in this catalog follows the Patchwork-Use **Explore → Distill → Verify → Replay → Self-Heal** lifecycle:

- **Status**: `verified`
- **Multi-tier `TargetBinding` resolvers**: deterministic-first (`uia` / `dom` → `template` → `ocr` → `vision_grounding` fallback)
- **Explicit `preconditions` & `postconditions`**: machine-checkable assertions evaluated by `OutcomeVerifier`
- **MaaFramework Pipeline v2 Export**: each `*.maa.json` is generated directly via `SkillCompiler.export_to_maa_pipeline(skill)`
- **Transparent Provenance**: see [`DISTILLATION-LOG.md`](DISTILLATION-LOG.md) and [`records/`](records/) (reproducible offline via `python -B -X utf8 examples/distill_catalog_suite.py`)

## Bundled Skills (8)

| Skill ID | Scope | Parameters | Postconditions | Files |
| --- | --- | --- | --- | --- |
| `desktop_save_as_document` | `desktop` | `window_title`, `output_path`, `min_bytes` | `file_exists`, `file_nonempty` | `desktop_save_as_document.skill.json`, `desktop_save_as_document.maa.json`, `records/desktop_save_as_document.distillation.json` |
| `browser_web_form_and_export` | `browser` | `report_url`, `query`, `output_csv_path`, `expected_columns` | `file_exists`, `csv_columns` | `browser_web_form_and_export.skill.json`, `browser_web_form_and_export.maa.json`, `records/browser_web_form_and_export.distillation.json` |
| `windows_app_launch_and_healthcheck` | `desktop` | `window_title`, `ready_log_path`, `launch_command` | `window_title_contains`, `file_exists`, `file_nonempty` | `windows_app_launch_and_healthcheck.skill.json`, `windows_app_launch_and_healthcheck.maa.json`, `records/windows_app_launch_and_healthcheck.distillation.json` |
| `git_ci_build_verify_loop` | `hybrid` | `build_command`, `window_title`, `report_path` | `process_exit_zero`, `window_title_contains`, `json_valid` | `git_ci_build_verify_loop.skill.json`, `git_ci_build_verify_loop.maa.json`, `records/git_ci_build_verify_loop.distillation.json` |
| `excel_csv_table_cleanup_and_export` | `hybrid` | `window_title`, `input_csv_path`, `output_csv_path`, `expected_columns`, `min_bytes` | `file_exists`, `file_nonempty`, `csv_columns` | `excel_csv_table_cleanup_and_export.skill.json`, `excel_csv_table_cleanup_and_export.maa.json`, `records/excel_csv_table_cleanup_and_export.distillation.json` |
| `browser_download_and_pdf_archive` | `browser` | `report_url`, `download_selector`, `pdf_output_path`, `receipt_json_path`, `min_bytes` | `dom_selector_visible`, `file_exists`, `file_nonempty`, `json_valid` | `browser_download_and_pdf_archive.skill.json`, `browser_download_and_pdf_archive.maa.json`, `records/browser_download_and_pdf_archive.distillation.json` |
| `ide_search_replace_and_run_tests` | `hybrid` | `workspace_title`, `find_text`, `replace_text`, `test_command`, `report_json_path` | `window_title_contains`, `process_exit_zero`, `json_valid`, `file_nonempty` | `ide_search_replace_and_run_tests.skill.json`, `ide_search_replace_and_run_tests.maa.json`, `records/ide_search_replace_and_run_tests.distillation.json` |
| `desktop_batch_screenshot_and_archive` | `desktop` | `window_title`, `screenshot_path`, `manifest_json_path`, `min_roi_mad` | `roi_mad_above`, `file_exists`, `json_valid` | `desktop_batch_screenshot_and_archive.skill.json`, `desktop_batch_screenshot_and_archive.maa.json`, `records/desktop_batch_screenshot_and_archive.distillation.json` |

## Reproducible Provenance Suite

```bash
# Run the full 8-skill offline distillation, verification, replay, and self-heal suite
python -B -X utf8 examples/distill_catalog_suite.py

# Regenerate deterministic portable records under skills_catalog/records/
python -B -X utf8 examples/distill_catalog_suite.py --write-records
```

## CLI Usage

```bash
# List all 8 bundled verified skills (loads skills_catalog/ by default)
patchwork-use skill list

# Search skills by keyword
patchwork-use skill search --query csv

# Run a skill (dry-run by default; gated through ActionGateway)
patchwork-use skill run desktop_save_as_document --params-json '{"output_path": "report.txt"}'

# Export a verified skill to MaaFramework Pipeline v2 JSON
patchwork-use skill export-maa --skill-id desktop_save_as_document --output out.maa.json
```

## MCP Usage (`PatchworkMcpServer`)

When `PatchworkMcpServer` is started without a custom `skill_provider`, it automatically loads all 8 bundled `skills_catalog/` skills (read-only) alongside adapter skills:

- `tools/call` → `skill_list` (optional `{"query": "..."}`) discovers all 8 catalog skills with full metadata.
- `tools/call` → `skill_run` (`{"skill_id": "desktop_save_as_document", "params": {"output_path": "..."}}`) executes the skill through `ActionGateway`.

> **Backward-Compatibility Note**: Dotted MCP tool aliases (`skill.list`, `skill.run`) remain accepted for backward compatibility alongside the canonical underscore names (`skill_list`, `skill_run`).
