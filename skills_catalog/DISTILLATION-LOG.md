# Patchwork-Use Catalog Distillation Provenance Log

> **Environment Transparency Notice (`deterministic_offline_sandbox`)**
>
> All 8 distillation provenance records under [`records/`](records/) were generated and machine-verified inside a **deterministic offline sandbox** (`execution_env: "deterministic_offline_sandbox"`, `live_cloud_run: false`) using [`examples/distill_catalog_suite.py`](../examples/distill_catalog_suite.py).
> No live cloud VLM API keys, SaaS accounts, or proprietary desktop applications are required — anyone can reproduce every trace, negative gate refusal, positive promotion, `$0` deterministic replay, and single-step drift self-heal locally and offline via:
>
> ```bash
> python -B -X utf8 examples/distill_catalog_suite.py
> ```

## 6-Stage Distillation & Verification Lifecycle

Every bundled skill in `skills_catalog/` is exercised through the exact Patchwork-Use distillation pipeline:

1. **Explore (`TrajectoryRecorder`)** — Record the multi-step workflow on synthetic UI frames, capturing deterministic locators (`uia` / `dom` / `ocr`), bounding coordinates, and `used_cloud_grounding` telemetry.
2. **Compile (`SkillCompiler.compile`)** — Distill the recorded trajectory into a parameterized `candidate` `VerifiedSkill`, cropping RGB template patches around each targeted step and exporting the paired MaaFramework Pipeline v2 graph (`SkillCompiler.export_to_maa_pipeline`).
3. **Negative Verification Gate (`OutcomeVerifier` + `verify_and_promote`)** — Execute the candidate skill without producing valid artifacts or runtime signals. `OutcomeVerifier` fails concrete postconditions and refuses promotion (`status` remains `"candidate"`).
4. **Positive Promotion (`OutcomeVerifier` + `verify_and_promote`)** — Execute the candidate skill producing real temporary files, CSV headers, JSON payloads, exit codes, DOM visibility signals, or ROI MAD visual diffs. All postconditions pass and status promotes `"candidate" -> "verified"`.
5. **`$0` Deterministic Replay (`SkillExecutor.execute`)** — Replay the verified skill with fresh parameters using deterministic resolvers only (`cloud_calls_replay == 0`, `deterministic_execution_ratio_replay == 1.0`).
6. **Single-Step Drift Self-Heal (`SkillExecutor.execute`)** — Inject UI/selector drift on one targeted step. Only that single step escalates to cloud grounding (`self_heal_cloud_calls == 1`), patches its deterministic resolver in-place (`version: 1 -> 2`), and returns to `$0` replay on the subsequent run (`post_heal_cloud_calls == 0`).

## Summary Matrix (All 8 Bundled Skills)

| Skill ID | Scope | Explore Cloud Calls | Negative Gate Refusal | Postconditions Verified | Replay Cloud Calls | Drift Step Self-Healed | Post-Heal Replay Calls | Provenance Record |
| --- | --- | ---: | --- | --- | ---: | --- | ---: | --- |
| `desktop_save_as_document` | `desktop` | 2 | `candidate` (`file_exists`, `file_nonempty`) | `file_exists`, `file_nonempty` | 0 | `confirm_save_button` (`v1 -> v2`, 1 call) | 0 | [`desktop_save_as_document.distillation.json`](records/desktop_save_as_document.distillation.json) |
| `browser_web_form_and_export` | `browser` | 2 | `candidate` (`file_exists`, `csv_columns`) | `file_exists`, `csv_columns` | 0 | `click_export_csv` (`v1 -> v2`, 1 call) | 0 | [`browser_web_form_and_export.distillation.json`](records/browser_web_form_and_export.distillation.json) |
| `windows_app_launch_and_healthcheck` | `desktop` | 2 | `candidate` (`file_exists`, `file_nonempty`) | `window_title_contains`, `file_exists`, `file_nonempty` | 0 | `verify_ui_ready` (`v1 -> v2`, 1 call) | 0 | [`windows_app_launch_and_healthcheck.distillation.json`](records/windows_app_launch_and_healthcheck.distillation.json) |
| `git_ci_build_verify_loop` | `hybrid` | 2 | `candidate` (`json_valid`) | `process_exit_zero`, `window_title_contains`, `json_valid` | 0 | `run_ui_smoke_check` (`v1 -> v2`, 1 call) | 0 | [`git_ci_build_verify_loop.distillation.json`](records/git_ci_build_verify_loop.distillation.json) |
| `excel_csv_table_cleanup_and_export` | `hybrid` | 3 | `candidate` (`file_exists`, `file_nonempty`, `csv_columns`) | `file_exists`, `file_nonempty`, `csv_columns` | 0 | `export_cleaned_csv` (`v1 -> v2`, 1 call) | 0 | [`excel_csv_table_cleanup_and_export.distillation.json`](records/excel_csv_table_cleanup_and_export.distillation.json) |
| `browser_download_and_pdf_archive` | `browser` | 2 | `candidate` (`dom_selector_visible`, `file_exists`, `file_nonempty`, `json_valid`) | `dom_selector_visible`, `file_exists`, `file_nonempty`, `json_valid` | 0 | `archive_pdf_and_receipt` (`v1 -> v2`, 1 call) | 0 | [`browser_download_and_pdf_archive.distillation.json`](records/browser_download_and_pdf_archive.distillation.json) |
| `ide_search_replace_and_run_tests` | `hybrid` | 2 | `candidate` (`process_exit_zero`, `json_valid`, `file_nonempty`) | `window_title_contains`, `process_exit_zero`, `json_valid`, `file_nonempty` | 0 | `execute_search_replace` (`v1 -> v2`, 1 call) | 0 | [`ide_search_replace_and_run_tests.distillation.json`](records/ide_search_replace_and_run_tests.distillation.json) |
| `desktop_batch_screenshot_and_archive` | `desktop` | 3 | `candidate` (`roi_mad_above`, `file_exists`, `json_valid`) | `roi_mad_above`, `file_exists`, `json_valid` | 0 | `save_archive_manifest` (`v1 -> v2`, 1 call) | 0 | [`desktop_batch_screenshot_and_archive.distillation.json`](records/desktop_batch_screenshot_and_archive.distillation.json) |
| **Total (8 skills)** | **3 desktop / 2 browser / 3 hybrid** | **18** | **8/8 refused** | **24 checks passed** | **0** | **8 single-step heals (8 calls)** | **0** | [`records/`](records/) |

---

## Per-Skill Provenance Details

### 1. `desktop_save_as_document`
- **Artifacts**: [`desktop_save_as_document.skill.json`](desktop_save_as_document.skill.json) · [`desktop_save_as_document.maa.json`](desktop_save_as_document.maa.json) · [`records/desktop_save_as_document.distillation.json`](records/desktop_save_as_document.distillation.json)
- **Scope**: `desktop` | **Parameters**: `window_title`, `output_path`, `min_bytes`
- **Exploration & Compilation**: 3 steps (2 targeted with cropped template patches, 2 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`file_exists`, `file_nonempty`); positive probe promoted to `verified`; replay ran at 0 cloud calls; drift injected on `confirm_save_button` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 2. `browser_web_form_and_export`
- **Artifacts**: [`browser_web_form_and_export.skill.json`](browser_web_form_and_export.skill.json) · [`browser_web_form_and_export.maa.json`](browser_web_form_and_export.maa.json) · [`records/browser_web_form_and_export.distillation.json`](records/browser_web_form_and_export.distillation.json)
- **Scope**: `browser` | **Parameters**: `report_url`, `query`, `output_csv_path`, `expected_columns`
- **Exploration & Compilation**: 3 steps (2 targeted with cropped template patches, 2 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`file_exists`, `csv_columns`); positive probe promoted to `verified`; replay ran at 0 cloud calls; drift injected on `click_export_csv` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 3. `windows_app_launch_and_healthcheck`
- **Artifacts**: [`windows_app_launch_and_healthcheck.skill.json`](windows_app_launch_and_healthcheck.skill.json) · [`windows_app_launch_and_healthcheck.maa.json`](windows_app_launch_and_healthcheck.maa.json) · [`records/windows_app_launch_and_healthcheck.distillation.json`](records/windows_app_launch_and_healthcheck.distillation.json)
- **Scope**: `desktop` | **Parameters**: `window_title`, `ready_log_path`, `launch_command`
- **Exploration & Compilation**: 2 steps (2 targeted with cropped template patches, 2 explore cloud calls), 2 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`file_exists`, `file_nonempty`); positive probe promoted to `verified` (`window_title_contains`, `file_exists`, `file_nonempty`); replay ran at 0 cloud calls; drift injected on `verify_ui_ready` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 4. `git_ci_build_verify_loop`
- **Artifacts**: [`git_ci_build_verify_loop.skill.json`](git_ci_build_verify_loop.skill.json) · [`git_ci_build_verify_loop.maa.json`](git_ci_build_verify_loop.maa.json) · [`records/git_ci_build_verify_loop.distillation.json`](records/git_ci_build_verify_loop.distillation.json)
- **Scope**: `hybrid` | **Parameters**: `build_command`, `window_title`, `report_path`
- **Exploration & Compilation**: 3 steps (2 targeted with cropped template patches, 2 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`json_valid`); positive probe promoted to `verified` (`process_exit_zero`, `window_title_contains`, `json_valid`); replay ran at 0 cloud calls; drift injected on `run_ui_smoke_check` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 5. `excel_csv_table_cleanup_and_export`
- **Artifacts**: [`excel_csv_table_cleanup_and_export.skill.json`](excel_csv_table_cleanup_and_export.skill.json) · [`excel_csv_table_cleanup_and_export.maa.json`](excel_csv_table_cleanup_and_export.maa.json) · [`records/excel_csv_table_cleanup_and_export.distillation.json`](records/excel_csv_table_cleanup_and_export.distillation.json)
- **Scope**: `hybrid` | **Parameters**: `window_title`, `input_csv_path`, `output_csv_path`, `expected_columns`, `min_bytes`
- **Exploration & Compilation**: 3 steps (3 targeted with cropped template patches, 3 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`file_exists`, `file_nonempty`, `csv_columns`); positive probe promoted to `verified` after deduplicating and normalizing headers; replay ran at 0 cloud calls; drift injected on `export_cleaned_csv` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 6. `browser_download_and_pdf_archive`
- **Artifacts**: [`browser_download_and_pdf_archive.skill.json`](browser_download_and_pdf_archive.skill.json) · [`browser_download_and_pdf_archive.maa.json`](browser_download_and_pdf_archive.maa.json) · [`records/browser_download_and_pdf_archive.distillation.json`](records/browser_download_and_pdf_archive.distillation.json)
- **Scope**: `browser` | **Parameters**: `report_url`, `download_selector`, `pdf_output_path`, `receipt_json_path`, `min_bytes`
- **Exploration & Compilation**: 3 steps (2 targeted with cropped template patches, 2 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`dom_selector_visible`, `file_exists`, `file_nonempty`, `json_valid`); positive probe promoted to `verified`; replay ran at 0 cloud calls; drift injected on `archive_pdf_and_receipt` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 7. `ide_search_replace_and_run_tests`
- **Artifacts**: [`ide_search_replace_and_run_tests.skill.json`](ide_search_replace_and_run_tests.skill.json) · [`ide_search_replace_and_run_tests.maa.json`](ide_search_replace_and_run_tests.maa.json) · [`records/ide_search_replace_and_run_tests.distillation.json`](records/ide_search_replace_and_run_tests.distillation.json)
- **Scope**: `hybrid` | **Parameters**: `workspace_title`, `find_text`, `replace_text`, `test_command`, `report_json_path`
- **Exploration & Compilation**: 3 steps (2 targeted with cropped template patches, 2 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`process_exit_zero`, `json_valid`, `file_nonempty`); positive probe promoted to `verified` (`window_title_contains`, `process_exit_zero`, `json_valid`, `file_nonempty`); replay ran at 0 cloud calls; drift injected on `execute_search_replace` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.

### 8. `desktop_batch_screenshot_and_archive`
- **Artifacts**: [`desktop_batch_screenshot_and_archive.skill.json`](desktop_batch_screenshot_and_archive.skill.json) · [`desktop_batch_screenshot_and_archive.maa.json`](desktop_batch_screenshot_and_archive.maa.json) · [`records/desktop_batch_screenshot_and_archive.distillation.json`](records/desktop_batch_screenshot_and_archive.distillation.json)
- **Scope**: `desktop` | **Parameters**: `window_title`, `screenshot_path`, `manifest_json_path`, `min_roi_mad`
- **Exploration & Compilation**: 3 steps (3 targeted with cropped template patches, 3 explore cloud calls), 3 exported MaaFramework nodes.
- **Verification & Self-Heal**: Negative probe refused promotion (`roi_mad_above`, `file_exists`, `json_valid`); positive probe promoted to `verified` with genuine PIL ROI MAD change; replay ran at 0 cloud calls; drift injected on `save_archive_manifest` healed in 1 call (`v1 -> v2`), returning to 0 calls on post-heal replay.
