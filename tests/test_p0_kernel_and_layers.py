"""P0 tests for L0 stdlib-only kernel, import/AST layering, path guards, WorldModel, and ArtifactStore."""

from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from patchwork_use.kernel.artifacts import ArtifactStore
from patchwork_use.kernel.paths import is_unc_or_device_path, safe_resolve_local_path
from patchwork_use.kernel.types import (
    ChannelTier,
    ObservationDelta,
    ObservationSnapshot,
    StateEntity,
)
from patchwork_use.kernel.world_model import WorldModel

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
_KERNEL_DIR = _SRC_DIR / "patchwork_use" / "kernel"

_FORBIDDEN_THIRD_PARTY = ("numpy", "PIL", "pydantic", "google")
_FORBIDDEN_UPPER_LAYERS = (
    "patchwork_use.core",
    "patchwork_use.runtime",
    "patchwork_use.adapters",
    "patchwork_use.agents",
    "patchwork_use.live",
    "patchwork_use.perception",
    "patchwork_use.providers",
)


def test_kernel_cold_import_zero_heavy_deps_and_fast() -> None:
    """Subprocess cold import of patchwork_use.kernel loads zero 3P/upper modules and is < 200 ms."""
    script = (
        "import json, sys, time\n"
        f"sys.path.insert(0, {str(_SRC_DIR)!r})\n"
        "t0 = time.perf_counter()\n"
        "import patchwork_use.kernel as k\n"
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0\n"
        "# Touch lazy exports too to confirm none pull in upper layers or 3P libs\n"
        "_ = (k.WorldModel, k.ArtifactStore, k.is_unc_or_device_path, k.ChannelTier, k.ResponseEnvelope)\n"
        "mods = sorted(sys.modules.keys())\n"
        "print(json.dumps({'elapsed_ms': elapsed_ms, 'modules': mods}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    payload = json.loads(proc.stdout.strip())
    elapsed_ms = float(payload["elapsed_ms"])
    loaded: list[str] = list(payload["modules"])

    assert elapsed_ms < 200.0, f"Cold import of patchwork_use.kernel took {elapsed_ms:.2f} ms (>= 200 ms)"

    for bad_3p in _FORBIDDEN_THIRD_PARTY:
        matches = [m for m in loaded if m == bad_3p or m.startswith(f"{bad_3p}.")]
        assert not matches, f"Kernel cold import loaded third-party module(s): {matches}"

    for bad_layer in _FORBIDDEN_UPPER_LAYERS:
        matches = [m for m in loaded if m == bad_layer or m.startswith(f"{bad_layer}.")]
        assert not matches, f"Kernel cold import loaded upper-layer module(s): {matches}"


def test_kernel_static_ast_layering_stdlib_only() -> None:
    """Every file in src/patchwork_use/kernel/*.py imports only stdlib, patchwork_use._lazy, or kernel."""
    py_files = sorted(_KERNEL_DIR.glob("*.py"))
    assert py_files, f"No Python files found in {_KERNEL_DIR}"

    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
    violations: list[str] = []

    for py_path in py_files:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in stdlib_names and alias.name != "patchwork_use._lazy":
                        violations.append(f"{py_path.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    mod = node.module or ""
                    top = mod.split(".", 1)[0]
                    allowed_abs = (
                        top in stdlib_names
                        or mod == "patchwork_use._lazy"
                        or mod == "patchwork_use.kernel"
                        or mod.startswith("patchwork_use.kernel.")
                    )
                    if not allowed_abs:
                        violations.append(f"{py_path.name}:{node.lineno}: from {mod} import ...")
                elif node.level == 1:
                    # Relative import inside kernel/
                    continue
                elif node.level == 2 and node.module == "_lazy":
                    # `from .._lazy import attach_lazy`
                    continue
                else:
                    violations.append(
                        f"{py_path.name}:{node.lineno}: disallowed relative import "
                        f"level={node.level} module={node.module!r}"
                    )

    assert not violations, "Kernel layering violations:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "raw_path",
    [
        r"\\host\share\a",
        "//host/share/a",
        r"\\?\UNC\host\share\a",
        r"\\.\PhysicalDrive0",
        r"\??\C:\Windows\System32",
        "CON",
        "NUL",
        "COM1",
        "LPT1.txt",
        r"C:\tmp\nul.log",
        "aux",
        "prn",
        "foo\x00bar",
    ],
)
def test_unc_and_windows_device_paths_rejected(raw_path: str) -> None:
    assert is_unc_or_device_path(raw_path) is True
    assert safe_resolve_local_path(raw_path) is None


def test_normal_local_path_allowed_and_resolved(tmp_path: Path) -> None:
    target = tmp_path / "subdir" / "file.txt"
    assert is_unc_or_device_path(target) is False
    assert is_unc_or_device_path(str(target)) is False
    resolved = safe_resolve_local_path(target)
    assert resolved == target.resolve(strict=False)
    assert is_unc_or_device_path("") is False
    assert safe_resolve_local_path("") is None


def test_world_model_crud_monotonic_revisions_and_deltas() -> None:
    wm = WorldModel(max_history=32)
    assert wm.revision == 0

    r1 = wm.upsert_entity(
        StateEntity(
            scope="canvas",
            entity_id="doc1",
            kind="document",
            attributes={"layers": 2, "meta": {"title": "Hero", "tags": ["a", "b"]}},
            source="native_api",
            confidence=0.98,
        )
    )
    assert r1 == 1

    r2 = wm.upsert_entity(
        StateEntity(
            scope="canvas.layer",
            entity_id="bg",
            kind="layer",
            attributes={"visible": True, "opacity": 100},
            source="native_api",
            confidence=0.95,
        )
    )
    assert r2 > r1

    # Full snapshot
    snap = wm.observe(scope="canvas", detail="semantic", since=None)
    assert isinstance(snap, ObservationSnapshot)
    assert snap.revision == r2
    assert set(snap.entities.keys()) == {"canvas:doc1", "canvas.layer:bg"}

    # No-change delta
    no_change = wm.observe(scope="canvas", since=r2)
    assert isinstance(no_change, ObservationDelta)
    assert no_change.has_changes is False
    assert no_change.added == {}
    assert no_change.updated == {}
    assert no_change.removed == []

    # Add + update + remove -> incremental delta
    r3 = wm.upsert_entity(
        StateEntity(
            scope="canvas",
            entity_id="doc1",
            kind="document",
            attributes={"layers": 3, "meta": {"title": "Hero v2", "tags": ["a", "b"]}},
            source="native_api",
            confidence=0.99,
        )
    )
    r4 = wm.upsert_entity(
        StateEntity(
            scope="canvas",
            entity_id="doc2",
            kind="document",
            attributes={"layers": 1},
            source="native_api",
        )
    )
    r5 = wm.remove_entity("canvas.layer", "bg")
    assert r5 is not None and r5 > r4 > r3
    assert wm.remove_entity("canvas.layer", "missing") is None

    delta = wm.observe(scope="canvas", since=r2)
    assert isinstance(delta, ObservationDelta)
    assert delta.has_changes is True
    assert delta.full_resync is False
    assert delta.from_revision == r2
    assert delta.to_revision == r5
    assert "canvas:doc2" in delta.added
    assert "canvas:doc1" in delta.updated
    assert delta.updated["canvas:doc1"]["attributes"]["layers"] == 3
    assert "canvas.layer:bg" in delta.removed

    # replace_scope removes stale entities in the same scope
    r6 = wm.replace_scope(
        "canvas",
        [
            StateEntity(
                scope="canvas",
                entity_id="doc1",
                kind="document",
                attributes={"layers": 4, "meta": {"title": "Replaced", "tags": ["z"]}},
            )
        ],
    )
    assert r6 > r5
    assert wm.get_entity("canvas", "doc2") is None
    doc1 = wm.get_entity("canvas", "doc1")
    assert doc1 is not None and doc1.get("layers") == 4

    # Dotted queries
    ok, val, ent = wm.query("canvas:doc1.meta.title")
    assert ok is True and val == "Replaced" and ent is not None
    ok2, val2, _ = wm.query("canvas.doc1.meta.tags.0")
    assert ok2 is True and val2 == "z"
    ok3, val3, _ = wm.query("canvas.layers")
    assert ok3 is True and val3 == 4
    ok4, val4, _ = wm.query("layers")
    assert ok4 is True and val4 == 4
    ok5, _, _ = wm.query("canvas.nonexistent")
    assert ok5 is False


def test_world_model_wait_until_event_driven_wakeup_latency() -> None:
    wm = WorldModel()
    wm.upsert_entity(StateEntity(scope="job", entity_id="j1", kind="job", attributes={"done": False}))

    t_update: list[float] = []

    def _worker() -> None:
        time.sleep(0.02)
        t_update.append(time.perf_counter())
        wm.upsert_entity(StateEntity(scope="job", entity_id="j1", kind="job", attributes={"done": True}))

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    ok, snap = wm.wait_until(
        lambda s: s.entities.get("job:j1") is not None and s.entities["job:j1"].get("done") is True,
        timeout_s=2.0,
        scope="job",
    )
    wakeup_time = time.perf_counter()
    thread.join(timeout=1.0)

    assert ok is True
    assert snap.entities["job:j1"].get("done") is True
    assert len(t_update) == 1
    latency_ms = (wakeup_time - t_update[0]) * 1000.0
    assert latency_ms < 100.0, f"wait_until wakeup took {latency_ms:.2f} ms (>= 100 ms)"

    # Timeout path returns (False, snap)
    timed_out, _ = wm.wait_until(lambda _s: False, timeout_s=0.02, scope="job")
    assert timed_out is False


@pytest.mark.parametrize("use_dir", [False, True])
def test_artifact_store_in_memory_and_dir_backed(tmp_path: Path, use_dir: bool) -> None:
    root = (tmp_path / "artifacts") if use_dir else None
    store = ArtifactStore(root_dir=root)

    ref_bytes = store.put_bytes(b"\x00\x01\x02hello", media_type="application/octet-stream", summary="raw")
    ref_text = store.put_text("hello world 1234567890", summary="greeting")
    ref_json = store.put_json({"tier": int(ChannelTier.P0_NATIVE_API), "ok": True}, summary="meta")

    for ref in (ref_bytes, ref_text, ref_json):
        assert ref.handle.startswith("art_")
        assert len(ref.sha256) == 64
        assert store.get_ref(ref.handle) is not None

    if root is not None:
        assert (root / f"{ref_bytes.handle}.bin").is_file()

    # metadata format
    meta_out = store.get(ref_text.handle, format="metadata")
    assert meta_out["ok"] is True
    assert "content" not in meta_out
    assert meta_out["ref"]["handle"] == ref_text.handle

    # auto formats
    assert store.get(ref_text.handle, format="auto")["format"] == "text"
    assert store.get(ref_text.handle, format="auto")["content"] == "hello world 1234567890"
    json_out = store.get(ref_json.handle, format="auto")
    assert json_out["format"] == "json"
    assert json_out["content"] == {"tier": 0, "ok": True}
    b64_out = store.get(ref_bytes.handle, format="auto")
    assert b64_out["format"] == "base64"
    assert base64.b64decode(b64_out["content"]) == b"\x00\x01\x02hello"

    # explicit base64 + max_bytes truncation
    trunc = store.get(ref_text.handle, format="text", max_bytes=5)
    assert trunc["truncated"] is True
    assert trunc["content"] == "hello"

    # delete removes payload & backing file
    assert store.delete(ref_bytes.handle) is True
    assert store.delete(ref_bytes.handle) is False
    if root is not None:
        assert not (root / f"{ref_bytes.handle}.bin").exists()
    with pytest.raises(KeyError):
        store.get(ref_bytes.handle)


def test_artifact_store_rejects_unc_root_dir() -> None:
    with pytest.raises(ValueError):
        ArtifactStore(root_dir=r"\\192.0.2.10\share\artifacts")
