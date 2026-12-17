"""Verified Skill compiler, deterministic executor with single-step self-healing, and registry."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from PIL import Image

from ..adapters.maa_bridge import PipelineSchemaConverter
from .schema import (
    ConditionSpec,
    ResolverSpec,
    SkillLifecycle,
    SkillParameter,
    SkillStep,
    TargetBinding,
    VerifiedSkill,
    render_params,
)
from .verifier import OutcomeVerificationReport, OutcomeVerifier

ResolverFn = Callable[[SkillStep, ResolverSpec, dict[str, Any]], dict[str, Any] | None]
CloudGroundingFn = Callable[[SkillStep, dict[str, Any]], dict[str, Any] | None]
StepRunnerFn = Callable[[SkillStep, dict[str, Any] | None, dict[str, Any]], bool]


def _parameterize_value(obj: Any, sorted_items: list[tuple[str, str]]) -> Any:
    """Replace literal values matching ``parameter_map`` with ``${param_name}`` placeholders."""
    if not sorted_items:
        if isinstance(obj, dict):
            return {k: _parameterize_value(v, sorted_items) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_parameterize_value(item, sorted_items) for item in obj]
        return obj

    if isinstance(obj, str):
        out = obj
        for literal, param_name in sorted_items:
            if literal and literal in out:
                out = out.replace(literal, f"${{{param_name}}}")
        return out
    if isinstance(obj, dict):
        return {k: _parameterize_value(v, sorted_items) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_parameterize_value(item, sorted_items) for item in obj]
    return obj


def _crop_template_patch(
    image: Image.Image,
    x_norm: int,
    y_norm: int,
    output_path: Path,
    *,
    radius_px: int = 32,
) -> Path:
    """Crop a small RGB template patch around ``(x_norm, y_norm)`` and save it as PNG."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    xn = max(0, min(1000, int(x_norm)))
    yn = max(0, min(1000, int(y_norm)))
    cx = int(round((xn / 1000.0) * max(0, w - 1)))
    cy = int(round((yn / 1000.0) * max(0, h - 1)))
    r = max(4, int(radius_px))

    left = max(0, cx - r)
    top = max(0, cy - r)
    right = min(w, cx + r)
    bottom = min(h, cy + r)
    if right <= left:
        right = min(w, left + 1)
    if bottom <= top:
        bottom = min(h, top + 1)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    rgb.crop((left, top, right, bottom)).save(output_path, format="PNG")
    return output_path


def _sanitize_filename(skill_id: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in skill_id.strip())
    return cleaned or "unnamed_skill"


@dataclass(slots=True)
class TrajectoryStep:
    """Recorded exploration or Teach-mode action step."""

    step_id: str
    action: str
    target_id: str = ""
    target_desc: str = ""
    x_norm: int | None = None
    y_norm: int | None = None
    params: dict[str, Any] = field(default_factory=dict)
    frame_before: Image.Image | None = None
    frame_after: Image.Image | None = None
    uia_name: str = ""
    dom_selector: str = ""
    ocr_text: str = ""
    used_cloud_grounding: bool = False


class TrajectoryRecorder:
    """In-memory recorder for exploration or user Teach-mode trajectories."""

    def __init__(self) -> None:
        self._steps: list[TrajectoryStep] = []

    @property
    def steps(self) -> list[TrajectoryStep]:
        return list(self._steps)

    def add_step(self, step: TrajectoryStep) -> TrajectoryStep:
        self._steps.append(step)
        return step

    def record(
        self,
        action: str,
        *,
        step_id: str | None = None,
        target_id: str = "",
        target_desc: str = "",
        x_norm: int | None = None,
        y_norm: int | None = None,
        params: dict[str, Any] | None = None,
        frame_before: Image.Image | None = None,
        frame_after: Image.Image | None = None,
        uia_name: str = "",
        dom_selector: str = "",
        ocr_text: str = "",
        used_cloud_grounding: bool = False,
    ) -> TrajectoryStep:
        sid = step_id or f"step_{len(self._steps) + 1:02d}"
        step = TrajectoryStep(
            step_id=sid,
            action=action,
            target_id=target_id,
            target_desc=target_desc,
            x_norm=x_norm,
            y_norm=y_norm,
            params=dict(params or {}),
            frame_before=frame_before,
            frame_after=frame_after,
            uia_name=uia_name,
            dom_selector=dom_selector,
            ocr_text=ocr_text,
            used_cloud_grounding=used_cloud_grounding,
        )
        self._steps.append(step)
        return step

    def clear(self) -> None:
        self._steps.clear()

    def __len__(self) -> int:
        return len(self._steps)


class SkillCompiler:
    """Compiles recorded trajectories into candidate :class:`VerifiedSkill` assets and exports."""

    def compile(
        self,
        skill_id: str,
        name: str,
        steps: Sequence[TrajectoryStep],
        *,
        parameter_map: dict[str, str] | None = None,
        preconditions: Sequence[ConditionSpec] | None = None,
        postconditions: Sequence[ConditionSpec] | None = None,
        assets_dir: Path | None = None,
        app_scope: str = "desktop",
        description: str = "",
        tags: Sequence[str] | None = None,
    ) -> VerifiedSkill:
        """Compile recorded trajectory steps into a parameterized ``candidate`` skill.

        Always emits ``status="candidate"`` so no skill is treated as verified before replay
        and independent :class:`OutcomeVerifier` verification.
        """
        pmap = dict(parameter_map or {})
        sorted_items = sorted(pmap.items(), key=lambda kv: len(kv[0]), reverse=True)

        seen_params: set[str] = set()
        skill_params: list[SkillParameter] = []
        for param_name in pmap.values():
            if param_name and param_name not in seen_params:
                seen_params.add(param_name)
                skill_params.append(SkillParameter(name=param_name, param_type="string", required=True))

        compiled_steps: list[SkillStep] = []
        safe_id = _sanitize_filename(skill_id)
        for idx, tstep in enumerate(steps):
            sid = tstep.step_id or f"step_{idx + 1:02d}"
            resolvers: list[ResolverSpec] = []

            if tstep.uia_name:
                resolvers.append(
                    ResolverSpec(
                        type="uia",
                        params={"name": _parameterize_value(tstep.uia_name, sorted_items)},
                    )
                )
            if tstep.dom_selector:
                resolvers.append(
                    ResolverSpec(
                        type="dom",
                        params={"selector": _parameterize_value(tstep.dom_selector, sorted_items)},
                    )
                )
            if (
                tstep.frame_before is not None
                and tstep.x_norm is not None
                and tstep.y_norm is not None
                and assets_dir is not None
            ):
                patch_path = Path(assets_dir) / f"{safe_id}_{_sanitize_filename(sid)}_template.png"
                saved = _crop_template_patch(tstep.frame_before, tstep.x_norm, tstep.y_norm, patch_path)
                resolvers.append(
                    ResolverSpec(
                        type="template",
                        params={
                            "template_path": str(saved),
                            "x_norm": int(tstep.x_norm),
                            "y_norm": int(tstep.y_norm),
                            "threshold": 0.82,
                        },
                    )
                )
            if tstep.ocr_text:
                resolvers.append(
                    ResolverSpec(
                        type="ocr",
                        params={"expected": _parameterize_value(tstep.ocr_text, sorted_items)},
                    )
                )
            if tstep.target_desc or (tstep.x_norm is not None and tstep.y_norm is not None):
                vg_params: dict[str, Any] = {}
                if tstep.target_desc:
                    vg_params["description"] = _parameterize_value(tstep.target_desc, sorted_items)
                if tstep.x_norm is not None and tstep.y_norm is not None:
                    vg_params["x_norm"] = int(tstep.x_norm)
                    vg_params["y_norm"] = int(tstep.y_norm)
                resolvers.append(ResolverSpec(type="vision_grounding", params=vg_params))

            target: TargetBinding | None = None
            if resolvers or tstep.target_id or tstep.target_desc:
                target = TargetBinding(
                    target_id=tstep.target_id or f"{sid}_target",
                    description=str(_parameterize_value(tstep.target_desc, sorted_items)),
                    resolvers=resolvers,
                )

            step_params = _parameterize_value(dict(tstep.params), sorted_items)
            compiled_steps.append(
                SkillStep(
                    step_id=sid,
                    action=tstep.action,
                    target=target,
                    params=step_params if isinstance(step_params, dict) else {},
                )
            )

        compiled_pre = [
            ConditionSpec(
                kind=c.kind,
                params=_parameterize_value(dict(c.params), sorted_items),
            )
            for c in (preconditions or [])
        ]
        compiled_post = [
            ConditionSpec(
                kind=c.kind,
                params=_parameterize_value(dict(c.params), sorted_items),
            )
            for c in (postconditions or [])
        ]

        return VerifiedSkill(
            skill_id=skill_id,
            name=name,
            version=1,
            description=description,
            app_scope=app_scope,
            status="candidate",
            parameters=skill_params,
            preconditions=compiled_pre,
            steps=compiled_steps,
            postconditions=compiled_post,
            tags=list(tags or []),
        )

    @staticmethod
    def _resolver_to_macro_recognizer(resolver: ResolverSpec) -> dict[str, Any] | None:
        if resolver.type == "uia":
            return {
                "type": "uia",
                "name": str(resolver.params.get("name", "")),
                "control_type": str(resolver.params.get("control_type", "")),
                "automation_id": str(resolver.params.get("automation_id", "")),
            }
        if resolver.type == "template":
            raw_tpl = resolver.params.get("templates")
            if isinstance(raw_tpl, list):
                templates = [str(x) for x in raw_tpl]
            elif resolver.params.get("template_path"):
                templates = [str(resolver.params["template_path"])]
            elif resolver.params.get("template"):
                templates = [str(resolver.params["template"])]
            else:
                return None
            rec: dict[str, Any] = {
                "type": "template",
                "templates": templates,
                "threshold": float(resolver.params.get("threshold", 0.82)),
            }
            if "roi_norm" in resolver.params:
                rec["roi_norm"] = resolver.params["roi_norm"]
            return rec
        if resolver.type == "ocr":
            expected = resolver.params.get("expected", "")
            rec_ocr: dict[str, Any] = {
                "type": "ocr",
                "expected": expected if isinstance(expected, list) else [str(expected)],
            }
            if "roi_norm" in resolver.params:
                rec_ocr["roi_norm"] = resolver.params["roi_norm"]
            return rec_ocr
        if resolver.type == "direct":
            rec_dir: dict[str, Any] = {"type": "direct"}
            if "roi_norm" in resolver.params:
                rec_dir["roi_norm"] = resolver.params["roi_norm"]
            return rec_dir
        return None

    def export_to_macro_graph_dict(
        self,
        skill: VerifiedSkill,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export a :class:`VerifiedSkill` to a dictionary compatible with ``MacroGraph.from_dict``."""
        if not skill.steps:
            raise ValueError(f"Cannot export skill {skill.skill_id!r} with zero steps to MacroGraph.")

        resolved_values = skill.resolve_parameter_values(params)
        nodes: dict[str, dict[str, Any]] = {}
        interrupts: list[str] = []
        seen_interrupts: set[str] = set()

        for idx, step in enumerate(skill.steps):
            rendered_params = render_params(step.params, resolved_values)
            children: list[dict[str, Any]] = []
            if step.target is not None:
                for res in step.target.resolvers:
                    r_rendered = ResolverSpec(
                        type=res.type,
                        params=render_params(res.params, resolved_values),
                    )
                    mapped = self._resolver_to_macro_recognizer(r_rendered)
                    if mapped is not None:
                        children.append(mapped)

            if not children:
                recognizer_dict: dict[str, Any] = {"type": "direct"}
            elif len(children) == 1:
                recognizer_dict = children[0]
            else:
                recognizer_dict = {"type": "or", "children": children}

            next_nodes = [skill.steps[idx + 1].step_id] if idx + 1 < len(skill.steps) else []
            node_cfg: dict[str, Any] = {
                "recognizer": recognizer_dict,
                "action": {
                    "kind": step.action,
                    "params": rendered_params if isinstance(rendered_params, dict) else {},
                },
                "next_nodes": next_nodes,
                "timeout_ms": int(step.timeout_ms),
            }
            if step.wait_freeze_ms > 0:
                node_cfg["wait_freeze"] = {"duration_ms": int(step.wait_freeze_ms)}
            nodes[step.step_id] = node_cfg

            for handler in step.interrupt_handlers:
                if handler not in seen_interrupts:
                    seen_interrupts.add(handler)
                    interrupts.append(handler)

        return {
            "entry": skill.steps[0].step_id,
            "nodes": nodes,
            "interrupt": interrupts,
        }

    @staticmethod
    def _resolver_to_maa_match(resolver: ResolverSpec) -> dict[str, Any]:
        if resolver.type == "template":
            tpl = resolver.params.get("template_path", resolver.params.get("template", ""))
            out: dict[str, Any] = {"type": "template", "templates": [str(tpl)] if tpl else []}
            if "threshold" in resolver.params:
                out["threshold"] = float(resolver.params["threshold"])
            return out
        if resolver.type == "ocr":
            expected = resolver.params.get("expected", "")
            return {
                "type": "ocr",
                "expected": expected if isinstance(expected, list) else [str(expected)],
            }
        if resolver.type == "vision_grounding":
            return {"type": "vlm_ground", **dict(resolver.params)}
        if resolver.type == "direct":
            return {"type": "direct"}
        return {"type": resolver.type, **dict(resolver.params)}

    def export_to_maa_pipeline(
        self,
        skill: VerifiedSkill,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export a :class:`VerifiedSkill` to a MaaFramework pipeline JSON dictionary."""
        resolved_values = skill.resolve_parameter_values(params)
        macro_nodes: dict[str, dict[str, Any]] = {}

        for idx, step in enumerate(skill.steps):
            rendered_params = render_params(step.params, resolved_values)
            param_dict = rendered_params if isinstance(rendered_params, dict) else {}

            match_items: list[dict[str, Any]] = []
            if step.target is not None:
                for res in step.target.resolvers:
                    r_rendered = ResolverSpec(
                        type=res.type,
                        params=render_params(res.params, resolved_values),
                    )
                    match_items.append(self._resolver_to_maa_match(r_rendered))

            if not match_items:
                match_spec: dict[str, Any] = {"type": "direct"}
            elif len(match_items) == 1:
                match_spec = match_items[0]
            else:
                match_spec = {"type": "any", "any_of": match_items}

            action_spec: dict[str, Any] = {"type": step.action, **param_dict}
            node_spec: dict[str, Any] = {
                "match": match_spec,
                "action": action_spec,
                "timeout": int(step.timeout_ms),
            }
            if idx + 1 < len(skill.steps):
                node_spec["next"] = [skill.steps[idx + 1].step_id]
            if step.interrupt_handlers:
                node_spec["interrupt"] = list(step.interrupt_handlers)
            if step.wait_freeze_ms > 0:
                node_spec["wait_freezes"] = {"time": int(step.wait_freeze_ms)}

            macro_nodes[step.step_id] = node_spec

        return PipelineSchemaConverter.patchwork_to_maa_pipeline({"nodes": macro_nodes})


@dataclass(slots=True)
class SkillExecutionResult:
    """Outcome of running or verifying a :class:`VerifiedSkill`."""

    ok: bool
    skill_id: str
    version: int
    steps_executed: int
    failed_step_id: str = ""
    cloud_calls: int = 0
    latency_ms: float = 0.0
    verification: OutcomeVerificationReport | None = None
    self_healed_steps: list[str] = field(default_factory=list)
    reason: str = ""


class SkillRegistry:
    """Persistent store of ``.skill.json`` files indexed by a WAL-mode SQLite metadata database."""

    def __init__(self, store_dir: Path | str) -> None:
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self.store_dir / "skills_index.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS skills_index (
                        skill_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        description TEXT NOT NULL,
                        app_scope TEXT NOT NULL,
                        status TEXT NOT NULL,
                        tags_json TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        is_catalog INTEGER NOT NULL DEFAULT 0,
                        updated_ms INTEGER NOT NULL
                    )
                    """
                )
        finally:
            conn.close()

    def save(self, skill: VerifiedSkill) -> Path:
        """Persist ``skill`` as ``<skill_id>.skill.json`` and update the SQLite index."""
        file_path = self.store_dir / f"{_sanitize_filename(skill.skill_id)}.skill.json"
        file_path.write_text(skill.to_json(indent=2), encoding="utf-8")
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO skills_index (
                        skill_id, name, version, description, app_scope,
                        status, tags_json, file_path, is_catalog, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(skill_id) DO UPDATE SET
                        name=excluded.name,
                        version=excluded.version,
                        description=excluded.description,
                        app_scope=excluded.app_scope,
                        status=excluded.status,
                        tags_json=excluded.tags_json,
                        file_path=excluded.file_path,
                        is_catalog=0,
                        updated_ms=excluded.updated_ms
                    """,
                    (
                        skill.skill_id,
                        skill.name,
                        int(skill.version),
                        skill.description,
                        skill.app_scope,
                        skill.status,
                        json.dumps(skill.tags, ensure_ascii=False),
                        str(file_path.resolve()),
                        now_ms,
                    ),
                )
        finally:
            conn.close()
        return file_path

    def get(self, skill_id: str) -> VerifiedSkill | None:
        """Load a skill by ``skill_id`` from the index (or direct store file fallback)."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT file_path FROM skills_index WHERE skill_id = ?",
                (skill_id,),
            ).fetchone()
        finally:
            conn.close()

        if row is not None:
            p = Path(str(row[0]))
            if p.is_file():
                return VerifiedSkill.from_json_file(p)

        direct = self.store_dir / f"{_sanitize_filename(skill_id)}.skill.json"
        if direct.is_file():
            return VerifiedSkill.from_json_file(direct)
        return None

    def list_skills(
        self,
        *,
        status: SkillLifecycle | None = None,
        app_scope: str | None = None,
    ) -> list[VerifiedSkill]:
        """List indexed skills filtered by optional ``status`` and ``app_scope``."""
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            args.append(status)
        if app_scope is not None:
            clauses.append("app_scope = ?")
            args.append(app_scope)
        sql = "SELECT file_path FROM skills_index"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY skill_id ASC"

        conn = self._connect()
        try:
            rows = conn.execute(sql, tuple(args)).fetchall()
        finally:
            conn.close()

        skills: list[VerifiedSkill] = []
        for (raw_path,) in rows:
            p = Path(str(raw_path))
            if p.is_file():
                skills.append(VerifiedSkill.from_json_file(p))
        return skills

    def search(self, query: str) -> list[VerifiedSkill]:
        """Case-insensitive substring search across skill id, name, description, scope, and tags."""
        q = query.strip().lower()
        if not q:
            return self.list_skills()
        like = f"%{q}%"
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT file_path FROM skills_index
                WHERE lower(skill_id) LIKE ?
                   OR lower(name) LIKE ?
                   OR lower(description) LIKE ?
                   OR lower(app_scope) LIKE ?
                   OR lower(tags_json) LIKE ?
                ORDER BY skill_id ASC
                """,
                (like, like, like, like, like),
            ).fetchall()
        finally:
            conn.close()

        results: list[VerifiedSkill] = []
        for (raw_path,) in rows:
            p = Path(str(raw_path))
            if p.is_file():
                results.append(VerifiedSkill.from_json_file(p))
        return results

    def load_catalog_dir(self, catalog_dir: Path | str) -> list[VerifiedSkill]:
        """Index read-only bundled ``*.skill.json`` catalog files without modifying them."""
        cdir = Path(catalog_dir)
        if not cdir.is_dir():
            return []

        loaded: list[VerifiedSkill] = []
        now_ms = int(time.time() * 1000)
        conn = self._connect()
        try:
            with conn:
                for path in sorted(cdir.glob("*.skill.json")):
                    skill = VerifiedSkill.from_json_file(path)
                    loaded.append(skill)
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO skills_index (
                            skill_id, name, version, description, app_scope,
                            status, tags_json, file_path, is_catalog, updated_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            skill.skill_id,
                            skill.name,
                            int(skill.version),
                            skill.description,
                            skill.app_scope,
                            skill.status,
                            json.dumps(skill.tags, ensure_ascii=False),
                            str(path.resolve()),
                            now_ms,
                        ),
                    )
        finally:
            conn.close()
        return loaded


def _build_healed_resolvers(grounded: dict[str, Any]) -> list[ResolverSpec]:
    """Convert a cloud-grounding healing payload into deterministic-first resolvers."""
    healed: list[ResolverSpec] = []
    raw_resolvers = grounded.get("resolvers")
    if isinstance(raw_resolvers, list):
        for item in raw_resolvers:
            if isinstance(item, ResolverSpec):
                healed.append(item)
            elif isinstance(item, dict):
                healed.append(ResolverSpec.from_dict(item))
        if healed:
            return healed

    single = grounded.get("resolver")
    if isinstance(single, ResolverSpec):
        return [single]
    if isinstance(single, dict):
        return [ResolverSpec.from_dict(single)]

    if grounded.get("uia_name"):
        healed.append(ResolverSpec(type="uia", params={"name": str(grounded["uia_name"])}))
    if grounded.get("dom_selector"):
        healed.append(ResolverSpec(type="dom", params={"selector": str(grounded["dom_selector"])}))
    if grounded.get("template_path"):
        tparams: dict[str, Any] = {"template_path": str(grounded["template_path"])}
        if "x_norm" in grounded and "y_norm" in grounded:
            tparams["x_norm"] = int(grounded["x_norm"])
            tparams["y_norm"] = int(grounded["y_norm"])
        healed.append(ResolverSpec(type="template", params=tparams))
    if grounded.get("ocr_text"):
        healed.append(ResolverSpec(type="ocr", params={"expected": str(grounded["ocr_text"])}))
    if not healed and "x_norm" in grounded and "y_norm" in grounded:
        healed.append(
            ResolverSpec(
                type="direct",
                params={"x_norm": int(grounded["x_norm"]), "y_norm": int(grounded["y_norm"])},
            )
        )
    return healed


def _apply_target_healing(target: TargetBinding, grounded: dict[str, Any]) -> None:
    """Update ``target.resolvers`` in-place with newly grounded deterministic resolvers."""
    new_resolvers = _build_healed_resolvers(grounded)
    if new_resolvers:
        existing_vg = [r for r in target.resolvers if r.type == "vision_grounding"]
        other_existing = [
            r
            for r in target.resolvers
            if r.type != "vision_grounding" and all(r.type != nr.type or r.params != nr.params for nr in new_resolvers)
        ]
        target.resolvers = [*new_resolvers, *other_existing, *existing_vg]

    if "x_norm" in grounded and "y_norm" in grounded:
        for res in target.resolvers:
            if res.type == "vision_grounding":
                res.params["x_norm"] = int(grounded["x_norm"])
                res.params["y_norm"] = int(grounded["y_norm"])


class SkillExecutor:
    """Deterministic-first executor with independent outcome verification and single-step self-healing."""

    def __init__(
        self,
        *,
        step_runner: StepRunnerFn | None = None,
        resolver_fn: ResolverFn | None = None,
        cloud_grounding_fn: CloudGroundingFn | None = None,
        verifier: OutcomeVerifier | None = None,
    ) -> None:
        self.step_runner = step_runner
        self.resolver_fn = resolver_fn
        self.cloud_grounding_fn = cloud_grounding_fn
        self.verifier = verifier if verifier is not None else OutcomeVerifier()

    def _record_stats(
        self,
        skill: VerifiedSkill,
        *,
        ok: bool,
        latency_ms: float,
        cloud_calls: int,
        steps_executed: int,
    ) -> None:
        prev_runs = skill.stats.runs
        skill.stats.runs = prev_runs + 1
        if ok:
            skill.stats.successes += 1
            skill.stats.consecutive_failures = 0
            skill.stats.cloud_calls_saved += max(0, steps_executed - cloud_calls)
        else:
            skill.stats.failures += 1
            skill.stats.consecutive_failures += 1
        skill.stats.avg_latency_ms = (
            (skill.stats.avg_latency_ms * prev_runs) + latency_ms
        ) / float(skill.stats.runs)

    def execute(
        self,
        skill: VerifiedSkill,
        *,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        registry: SkillRegistry | None = None,
        allow_self_heal: bool = True,
    ) -> SkillExecutionResult:
        """Execute ``skill`` deterministically, escalating only drifted steps to cloud grounding."""
        t0 = time.perf_counter()
        resolved_params = skill.resolve_parameter_values(params)
        exec_ctx: dict[str, Any] = dict(context or {})

        if skill.preconditions:
            pre_report = self.verifier.verify_all(
                skill.preconditions,
                params=resolved_params,
                context=exec_ctx,
            )
            if not pre_report.ok:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                self._record_stats(skill, ok=False, latency_ms=latency_ms, cloud_calls=0, steps_executed=0)
                return SkillExecutionResult(
                    ok=False,
                    skill_id=skill.skill_id,
                    version=skill.version,
                    steps_executed=0,
                    cloud_calls=0,
                    latency_ms=latency_ms,
                    verification=pre_report,
                    reason=f"Preconditions failed: {pre_report.summary}",
                )

        steps_executed = 0
        cloud_calls = 0
        pending_heals: list[tuple[SkillStep, dict[str, Any]]] = []

        for step in skill.steps:
            rendered_params = render_params(step.params, resolved_params)
            rendered_target: TargetBinding | None = None
            if step.target is not None:
                rendered_target = TargetBinding(
                    target_id=step.target.target_id,
                    description=str(render_params(step.target.description, resolved_params)),
                    resolvers=[
                        ResolverSpec(
                            type=r.type,
                            params=render_params(r.params, resolved_params),
                        )
                        for r in step.target.resolvers
                    ],
                )
            rendered_step = SkillStep(
                step_id=step.step_id,
                action=step.action,
                target=rendered_target,
                params=rendered_params if isinstance(rendered_params, dict) else {},
                wait_freeze_ms=step.wait_freeze_ms,
                timeout_ms=step.timeout_ms,
                interrupt_handlers=list(step.interrupt_handlers),
            )

            resolved_target: dict[str, Any] | None = None
            if rendered_target is not None:
                det_resolvers = [r for r in rendered_target.resolvers if r.type != "vision_grounding"]
                for resolver in det_resolvers:
                    if self.resolver_fn is not None:
                        hit = self.resolver_fn(rendered_step, resolver, exec_ctx)
                        if hit is not None:
                            resolved_target = hit
                            break
                    elif resolver.type == "direct":
                        resolved_target = dict(resolver.params)
                        break

                if resolved_target is None and rendered_target.resolvers:
                    if allow_self_heal and self.cloud_grounding_fn is not None:
                        cloud_calls += 1
                        grounded = self.cloud_grounding_fn(rendered_step, exec_ctx)
                        if grounded is not None:
                            resolved_target = grounded
                            pending_heals.append((step, grounded))
                    if resolved_target is None:
                        latency_ms = (time.perf_counter() - t0) * 1000.0
                        self._record_stats(
                            skill,
                            ok=False,
                            latency_ms=latency_ms,
                            cloud_calls=cloud_calls,
                            steps_executed=steps_executed,
                        )
                        return SkillExecutionResult(
                            ok=False,
                            skill_id=skill.skill_id,
                            version=skill.version,
                            steps_executed=steps_executed,
                            failed_step_id=step.step_id,
                            cloud_calls=cloud_calls,
                            latency_ms=latency_ms,
                            reason=f"Target resolution failed at step {step.step_id!r}.",
                        )

            step_ok = True
            if self.step_runner is not None:
                step_ok = bool(self.step_runner(rendered_step, resolved_target, exec_ctx))
            if not step_ok:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                self._record_stats(
                    skill,
                    ok=False,
                    latency_ms=latency_ms,
                    cloud_calls=cloud_calls,
                    steps_executed=steps_executed,
                )
                return SkillExecutionResult(
                    ok=False,
                    skill_id=skill.skill_id,
                    version=skill.version,
                    steps_executed=steps_executed,
                    failed_step_id=step.step_id,
                    cloud_calls=cloud_calls,
                    latency_ms=latency_ms,
                    reason=f"Step execution failed at step {step.step_id!r}.",
                )
            steps_executed += 1

        verification = self.verifier.verify_all(
            skill.postconditions,
            params=resolved_params,
            context=exec_ctx,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        if not verification.ok:
            self._record_stats(
                skill,
                ok=False,
                latency_ms=latency_ms,
                cloud_calls=cloud_calls,
                steps_executed=steps_executed,
            )
            return SkillExecutionResult(
                ok=False,
                skill_id=skill.skill_id,
                version=skill.version,
                steps_executed=steps_executed,
                cloud_calls=cloud_calls,
                latency_ms=latency_ms,
                verification=verification,
                reason=f"Postconditions failed: {verification.summary}",
            )

        healed_step_ids: list[str] = []
        if pending_heals:
            for orig_step, grounded in pending_heals:
                if orig_step.target is not None:
                    _apply_target_healing(orig_step.target, grounded)
                healed_step_ids.append(orig_step.step_id)
            skill.version += 1

        self._record_stats(
            skill,
            ok=True,
            latency_ms=latency_ms,
            cloud_calls=cloud_calls,
            steps_executed=steps_executed,
        )
        if healed_step_ids and registry is not None:
            registry.save(skill)

        return SkillExecutionResult(
            ok=True,
            skill_id=skill.skill_id,
            version=skill.version,
            steps_executed=steps_executed,
            cloud_calls=cloud_calls,
            latency_ms=latency_ms,
            verification=verification,
            self_healed_steps=healed_step_ids,
            reason=verification.summary,
        )

    def verify_and_promote(
        self,
        skill: VerifiedSkill,
        registry: SkillRegistry | None = None,
        *,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        allow_self_heal: bool = True,
    ) -> SkillExecutionResult:
        """Two-phase promotion: replay + verify; promote ``candidate -> verified`` ONLY on full pass."""
        result = self.execute(
            skill,
            params=params,
            context=context,
            registry=registry,
            allow_self_heal=allow_self_heal,
        )
        if result.ok and (result.verification is None or result.verification.ok):
            skill.status = "verified"
            skill.stats.last_verified_ms = int(time.time() * 1000)
            if registry is not None:
                registry.save(skill)
        return result


__all__ = [
    "CloudGroundingFn",
    "ResolverFn",
    "SkillCompiler",
    "SkillExecutionResult",
    "SkillExecutor",
    "SkillRegistry",
    "StepRunnerFn",
    "TrajectoryRecorder",
    "TrajectoryStep",
]
