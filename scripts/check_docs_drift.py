"""Automated documentation drift, link-integrity, and hygiene gate for Patchwork-Use.

Stdlib-only checker usable from CLI (`python scripts/check_docs_drift.py [--json]`)
and unit tests (`run_checks(repo_root)`).
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

EXPECTED_SKILL_COUNT = 8
EXPECTED_MCP_TOOL_COUNT = 11

ROOT_MARKDOWN_FILES: tuple[str, ...] = (
    "README.md",
    "README.zh-CN.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
)

ACTIVE_DRIFT_DOCS: tuple[str, ...] = (
    "README.md",
    "README.zh-CN.md",
    "docs/ARCHITECTURE.md",
    "docs/SKILL.md",
    "docs/LANDSCAPE-AND-POSITIONING.md",
    "skills_catalog/README.md",
)

STALE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("10-tool", re.compile(r"\b10-tool\b", re.IGNORECASE)),
    ("10 tools", re.compile(r"\b10\s+tools\b", re.IGNORECASE)),
    ("10 stdio", re.compile(r"\b10\s+stdio\b", re.IGNORECASE)),
    ("4 verified skills", re.compile(r"\b4\s+verified\s+skills\b", re.IGNORECASE)),
    ("4 bundled", re.compile(r"\b4\s+bundled\b", re.IGNORECASE)),
    ("7 hard gates", re.compile(r"\b7\s+hard\s+gates\b", re.IGNORECASE)),
    ("world.state", re.compile(r"\bworld\.state\b")),
    ("action.execute", re.compile(r"\baction\.execute\b")),
    ("delegate.verdict", re.compile(r"\bdelegate\.verdict\b")),
)

COMMUNITY_INFRA_FILES: tuple[str, ...] = (
    ".github/workflows/ci.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
)

# Generic secret and host-path leak patterns (no literal vendor/private tokens).
GENERIC_LEAK_REGEX = re.compile(
    r"(?:[A-Za-z]:\\Users\\|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
)

_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _collect_markdown_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in ROOT_MARKDOWN_FILES:
        path = repo_root / rel
        if path.is_file():
            files.append(path)
    for folder in ("docs", "skills_catalog"):
        dir_path = repo_root / folder
        if dir_path.is_dir():
            files.extend(sorted(dir_path.glob("*.md")))
    return files


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if isinstance(project, dict):
        ver = project.get("version")
        if isinstance(ver, str):
            return ver
    return None


def _read_init_version(repo_root: Path) -> str | None:
    init_path = repo_root / "src" / "patchwork_use" / "__init__.py"
    if not init_path.is_file():
        return None
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value
    return None


def _read_mcp_canonical_tool_count(repo_root: Path) -> int | None:
    mcp_path = repo_root / "src" / "patchwork_use" / "agents" / "mcp_server.py"
    if not mcp_path.is_file():
        return None
    tree = ast.parse(mcp_path.read_text(encoding="utf-8"), filename=str(mcp_path))
    for node in tree.body:
        target_name: str | None = None
        value_node: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value_node = node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value_node = node.value
        if target_name == "TOOL_NAME_ALIASES" and isinstance(value_node, ast.Dict):
            canonical: set[str] = set()
            for val in value_node.values:
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    canonical.add(val.value)
            return len(canonical)
    return None


def _check_relative_links(repo_root: Path, md_files: list[Path]) -> list[dict[str, Any]]:
    broken: list[dict[str, Any]] = []
    for md_path in md_files:
        rel_doc = md_path.relative_to(repo_root).as_posix()
        in_fence = False
        for lineno, line in enumerate(md_path.read_text(encoding="utf-8").splitlines(), start=1):
            if _FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            # Strip inline code spans so code examples don't trigger false link checks.
            cleaned = re.sub(r"`[^`]*`", "", line)
            for match in _MD_LINK_RE.finditer(cleaned):
                raw_target = match.group(1).strip()
                if not raw_target:
                    continue
                # Handle optional markdown link title: path "title"
                if raw_target.startswith("<") and ">" in raw_target:
                    target = raw_target[1 : raw_target.index(">")].strip()
                else:
                    target = raw_target.split()[0].strip()
                lower = target.lower()
                if lower.startswith(("http://", "https://", "mailto:", "tel:", "data:", "#")):
                    continue
                path_part = target.split("#", 1)[0].split("?", 1)[0].strip()
                if not path_part:
                    continue
                resolved = (md_path.parent / path_part).resolve()
                if not resolved.exists():
                    broken.append(
                        {
                            "file": rel_doc,
                            "line": lineno,
                            "target": target,
                        }
                    )
    return broken


def _check_stale_drift(repo_root: Path) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for rel in ACTIVE_DRIFT_DOCS:
        path = repo_root / rel
        if not path.is_file():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for label, pattern in STALE_PATTERNS:
                if pattern.search(line):
                    hits.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "pattern": label,
                            "snippet": line.strip()[:160],
                        }
                    )
    return hits


def _check_doc_count_parity(repo_root: Path) -> list[str]:
    errors: list[str] = []
    catalog_dir = repo_root / "skills_catalog"
    skill_count = len(list(catalog_dir.glob("*.skill.json"))) if catalog_dir.is_dir() else 0
    if skill_count != EXPECTED_SKILL_COUNT:
        errors.append(
            f"skills_catalog/*.skill.json count is {skill_count}, expected {EXPECTED_SKILL_COUNT}"
        )

    mcp_count = _read_mcp_canonical_tool_count(repo_root)
    if mcp_count != EXPECTED_MCP_TOOL_COUNT:
        errors.append(
            f"TOOL_NAME_ALIASES canonical MCP tool count is {mcp_count}, expected {EXPECTED_MCP_TOOL_COUNT}"
        )

    mcp_doc_re = re.compile(r"\b11(?:-tool|\s+(?:canonical\s+underscore\s+)?stdio|\s+MCP\s+tools)", re.IGNORECASE)
    skill_doc_re = re.compile(r"\b8\s+(?:verified\s+)?(?:distilled\s+)?skills\b", re.IGNORECASE)

    for rel in ("README.md", "docs/ARCHITECTURE.md"):
        path = repo_root / rel
        if not path.is_file():
            errors.append(f"Missing required doc for parity check: {rel}")
            continue
        text = path.read_text(encoding="utf-8")
        if not mcp_doc_re.search(text):
            errors.append(f"{rel} does not clearly document {EXPECTED_MCP_TOOL_COUNT} MCP tools")
        if not skill_doc_re.search(text):
            errors.append(f"{rel} does not clearly document {EXPECTED_SKILL_COUNT} verified skills")

    return errors


def _check_leaks(repo_root: Path, md_files: list[Path]) -> list[dict[str, Any]]:
    leaks: list[dict[str, Any]] = []
    targets: list[Path] = list(md_files)
    self_script = repo_root / "scripts" / "check_docs_drift.py"
    if self_script.is_file():
        targets.append(self_script)

    for path in targets:
        rel = path.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = GENERIC_LEAK_REGEX.search(line)
            if match:
                leaks.append(
                    {
                        "file": rel,
                        "line": lineno,
                        "match": match.group(0),
                    }
                )
    return leaks


def run_checks(repo_root: Path) -> dict[str, Any]:
    """Run all documentation drift, link integrity, parity, and hygiene checks."""
    root = repo_root.resolve()
    errors: list[str] = []

    # 1. Version consistency
    pyproject_ver = _read_pyproject_version(root)
    init_ver = _read_init_version(root)
    version_ok = pyproject_ver is not None and pyproject_ver == init_ver
    if not version_ok:
        errors.append(
            f"Version mismatch: pyproject.toml={pyproject_ver!r} vs __init__.py={init_ver!r}"
        )

    md_files = _collect_markdown_files(root)

    # 2. Relative markdown links
    broken_links = _check_relative_links(root, md_files)
    if broken_links:
        errors.append(f"Found {len(broken_links)} broken relative markdown link(s)")

    # 3. Active-doc stale drift detector
    stale_hits = _check_stale_drift(root)
    if stale_hits:
        errors.append(f"Found {len(stale_hits)} stale drift pattern hit(s)")

    # 4. Code-vs-doc count parity
    parity_errors = _check_doc_count_parity(root)
    errors.extend(parity_errors)

    # 5. Community infra presence
    missing_community = [rel for rel in COMMUNITY_INFRA_FILES if not (root / rel).is_file()]
    if missing_community:
        errors.append(f"Missing community infra file(s): {', '.join(missing_community)}")

    # 6. Generic secret / host-path leak check
    leak_hits = _check_leaks(root, md_files)
    if leak_hits:
        errors.append(f"Found {len(leak_hits)} potential secret/host-path leak(s)")

    return {
        "ok": len(errors) == 0,
        "repo_root": str(root),
        "version": {
            "pyproject": pyproject_ver,
            "init": init_ver,
            "ok": version_ok,
        },
        "checked_markdown_files": [p.relative_to(root).as_posix() for p in md_files],
        "broken_links": broken_links,
        "stale_drift_hits": stale_hits,
        "parity_errors": parity_errors,
        "missing_community_files": missing_community,
        "leak_hits": leak_hits,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Patchwork-Use documentation drift, links, parity, and hygiene."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report.",
    )
    args = parser.parse_args(argv)
    report = run_checks(args.repo_root)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(
            f"[check_docs_drift] {status} "
            f"(version={report['version']['pyproject']}, "
            f"docs={len(report['checked_markdown_files'])}, "
            f"broken_links={len(report['broken_links'])}, "
            f"stale_hits={len(report['stale_drift_hits'])}, "
            f"missing_community={len(report['missing_community_files'])}, "
            f"leaks={len(report['leak_hits'])})"
        )
        for err in report["errors"]:
            print(f"  ERROR: {err}")
        for item in report["broken_links"]:
            print(f"  BROKEN LINK: {item['file']}:{item['line']} -> {item['target']}")
        for item in report["stale_drift_hits"]:
            print(f"  STALE DRIFT: {item['file']}:{item['line']} [{item['pattern']}] {item['snippet']}")
        for item in report["leak_hits"]:
            print(f"  LEAK HIT: {item['file']}:{item['line']} -> {item['match']}")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
