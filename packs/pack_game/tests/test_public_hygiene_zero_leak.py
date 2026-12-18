"""Public open-source hygiene and plugin manifest integrity tests for patchwork-pack-game."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re

from patchwork_use.spi.manifest import load_plugin_manifest

PACK_ROOT = Path(__file__).resolve().parents[1]

_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".json", ".toml", ".md", ".txt", ".yml", ".yaml", ".cfg", ".ini"}
)

# Encoded proprietary / private zone tokens (decoded at runtime so this test file contains zero literals).
_ENCODED_PRIVATE_TOKENS: tuple[str, ...] = (
    "ZW5kZmllbGQ=",
    "ZWYxNzI=",
    "YmExNzM=",
    "Z2YyXzQwNQ==",
    "YmFfcHk=",
    "Z2Yyc2VydmVyX3B5",
    "ZWZzcnNh",
    "aGFuX2RsbA==",
    "ZGFpeWFuLXJz",
    "Z2Vuc2hpbl9weQ==",
    "d3V3YV9weQ==",
    "YnJvd25kdXN0Mg==",
    "c25vd2JyZWFr",
    "YXp1cmxhbmU=",
    "aHNyX3B5",
    "enp6X3B5",
    "aGkzX3B5",
    "bnRlX3B5",
)

# Encoded private workspace path prefixes (decoded at runtime).
_ENCODED_HOST_PREFIXES: tuple[str, ...] = (
    "QzpcVXNlcnNc",
    "QjpcR2FjaGE=",
    "QjpcV29yaw==",
)


def _iter_pack_text_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(PACK_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in ("__pycache__", ".pytest_cache", ".venv") for part in path.parts):
            continue
        if path.suffix.lower() in _TEXT_SUFFIXES:
            files.append(path)
    return files


def _build_host_path_regex() -> re.Pattern[str]:
    bs = chr(92)
    win_users = r"[A-Za-z]:" + bs + bs + "Users" + bs + bs
    prefixes = [re.escape(base64.b64decode(p).decode("utf-8")) for p in _ENCODED_HOST_PREFIXES]
    return re.compile("|".join([win_users, *prefixes]), re.IGNORECASE)


def _build_secret_regex() -> re.Pattern[str]:
    parts = [
        "sk" + r"-[A-Za-z0-9]{20,}",
        "ghp" + r"_[A-Za-z0-9]{20,}",
        "github" + r"_pat_[A-Za-z0-9_]{20,}",
        "AI" + r"za[0-9A-Za-z_-]{30,}",
        "AK" + r"IA[0-9A-Z]{16}",
    ]
    return re.compile("|".join(parts))


def _build_private_token_regex() -> re.Pattern[str]:
    decoded = [re.escape(base64.b64decode(tok).decode("utf-8")) for tok in _ENCODED_PRIVATE_TOKENS]
    return re.compile("|".join(decoded), re.IGNORECASE)


def test_zero_host_paths_secrets_and_private_tokens_across_pack() -> None:
    """Every text/code/json/md file under packs/pack_game/ has zero leaks."""
    files = _iter_pack_text_files()
    assert len(files) >= 15

    host_re = _build_host_path_regex()
    secret_re = _build_secret_regex()
    private_re = _build_private_token_regex()

    violations: list[str] = []
    for file_path in files:
        rel = file_path.relative_to(PACK_ROOT).as_posix()
        text = file_path.read_text(encoding="utf-8", errors="strict")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pat in (
                ("host_path", host_re),
                ("secret", secret_re),
                ("private_token", private_re),
            ):
                m = pat.search(line)
                if m is not None:
                    violations.append(f"{rel}:{lineno} [{label}] matched={m.group(0)!r}")

    assert violations == [], "Public open-source hygiene violations:\n" + "\n".join(violations)


def test_plugin_manifest_is_valid_and_complete() -> None:
    """patchwork.plugin.json parses cleanly and declares expected capabilities, observers, verifiers, and recipes."""
    manifest_path = PACK_ROOT / "patchwork.plugin.json"
    assert manifest_path.is_file()

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert raw["name"] == "pack-game"
    assert raw["entry_point"] == "patchwork_pack_game.pack:create_game_pack"

    manifest = load_plugin_manifest(manifest_path)
    assert manifest.name == "pack-game"
    assert len(manifest.capabilities) == 10
    assert len(manifest.observations) == 4
    assert len(manifest.verifiers) == 5
    assert len(manifest.recipes) == 4
    assert "game.commit_destructive" in manifest.commit_points
