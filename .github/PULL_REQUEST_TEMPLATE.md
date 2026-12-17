## Summary

<!-- Describe what this PR changes and why. -->

## Linked Issue

<!-- e.g. Closes #123 -->
Closes #

## Change Type

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] Feature (new `ModelProvider`, `SkillAdapter`, capability, or runtime improvement)
- [ ] Distilled Skill (`skills_catalog/` addition or provenance update)
- [ ] Safety / Policy / Arbitrator hardening
- [ ] Documentation / Examples / CI

## Mandatory Checklist

- [ ] `pyright src tests examples scripts` passes with **0 errors**
- [ ] `python -B -X utf8 -m pytest -q -p no:cacheprovider` passes
- [ ] `python -B -X utf8 scripts/check_docs_drift.py` passes
- [ ] Zero secrets, API keys, credentials, or private local paths introduced
- [ ] `dry_run_input=True` default preserved (no live OS input triggered in tests or default configs)
- [ ] If adding or updating a skill in `skills_catalog/`, `python -B -X utf8 examples/distill_catalog_suite.py` passes with valid `.skill.json`, `.maa.json`, and provenance record
