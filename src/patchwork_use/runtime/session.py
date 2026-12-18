"""Unified PatchworkHost and Session SDK facade with uniform ResponseEnvelope."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import time
from typing import Any
import uuid

from ..core.gateway import ActionGateway, ActionIntent
from ..kernel.artifacts import ArtifactStore
from ..kernel.contracts import SnapshotProviderProtocol
from ..kernel.types import (
    CommitPointSpec,
    EnvelopeStatus,
    ExecutionProfile,
    ObservationDelta,
    ObservationSnapshot,
    ResponseEnvelope,
)
from ..kernel.world_model import WorldModel
from ..spi.decorators import CapabilityContext, invoke_capability_handler
from ..spi.pack import DomainPack, ObserverSpec, RecipeCallable, load_domain_pack
from .channel_router import ChannelRouter
from .code_mode import CodeModeRunner, PwRuntimeAPI
from .evidence import ExpectationEvaluator


class Session:
    """Ergonomic domain session wiring WorldModel, ChannelRouter, ActionGateway, Evidence, and Code Mode."""

    def __init__(
        self,
        domain: str = "default",
        *,
        packs: Sequence[DomainPack | Path | str] = (),
        profile: ExecutionProfile = "fast",
        dry_run: bool = False,
        gateway: ActionGateway | None = None,
        world_model: WorldModel | None = None,
        artifact_store: ArtifactStore | None = None,
        channel_router: ChannelRouter | None = None,
        evaluator: ExpectationEvaluator | None = None,
        write_roots: Sequence[Path | str] | None = None,
        session_id: str | None = None,
    ) -> None:
        self.session_id: str = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        self.domain: str = domain.strip() or "default"
        self.profile: ExecutionProfile = profile
        self.dry_run: bool = bool(dry_run)
        self.world_model: WorldModel = world_model if world_model is not None else WorldModel()
        self.artifact_store: ArtifactStore = artifact_store if artifact_store is not None else ArtifactStore()
        self.channel_router: ChannelRouter = channel_router if channel_router is not None else ChannelRouter()
        self.evaluator: ExpectationEvaluator = evaluator if evaluator is not None else ExpectationEvaluator()
        self.gateway: ActionGateway = (
            gateway
            if gateway is not None
            else ActionGateway(dry_run=dry_run, profile=profile, write_roots=write_roots)
        )
        self.code_runner: CodeModeRunner = CodeModeRunner()

        self._packs: list[DomainPack] = []
        self._observers: list[ObserverSpec] = []
        self._recipes: dict[str, RecipeCallable] = {}
        self._commit_points: dict[str, CommitPointSpec] = {}
        self._snapshot_provider: SnapshotProviderProtocol | None = None
        self._closed: bool = False

        for item in packs:
            self.attach_pack(load_domain_pack(item))

    def __enter__(self) -> Session:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for pack in self._packs:
            if pack.on_close is not None:
                try:
                    pack.on_close()
                except Exception:  # noqa: BLE001
                    pass

    def attach_pack(self, pack: DomainPack) -> None:
        """Register all capabilities, observers, verifiers, recipes, commit points, and snapshot hooks."""
        self._packs.append(pack)
        if pack.on_open is not None:
            pack.on_open(self)

        for cap_spec in pack.capability_specs():

            def _make_handler(spec: Any) -> Any:
                def _call(params: dict[str, Any]) -> dict[str, Any]:
                    ctx = CapabilityContext(
                        runtime_dry_run=self.dry_run,
                        world_state={
                            "revision": self.world_model.revision,
                            "artifact_store": self.artifact_store,
                        },
                        action_id=f"act_{uuid.uuid4().hex[:8]}",
                        params=dict(params),
                    )
                    return invoke_capability_handler(spec.handler, ctx, params)

                return _call

            self.channel_router.register(
                capability=cap_spec.name,
                handler=_make_handler(cap_spec),
                tier=cap_spec.tier,
                provider_name=cap_spec.adapter_name,
                reliability=cap_spec.reliability,
                description=cap_spec.description,
                side_effect=cap_spec.side_effect,
                commit_point=cap_spec.commit_point,
                params_schema=cap_spec.params_schema,
            )

        for cp_key, cp_spec in pack.commit_points.items():
            self._commit_points[cp_key] = cp_spec
            self.gateway.register_commit_point(cp_key, cp_spec)

        for obs_spec in pack.observer_specs():
            self._observers.append(obs_spec)

        for ver_spec in pack.verifier_specs():
            self.evaluator.register_verifier(ver_spec.name, ver_spec.handler)

        for rec in pack.recipes:
            rec_callable = rec if isinstance(rec, RecipeCallable) else RecipeCallable(rec)
            self._recipes[rec_callable.spec.name] = rec_callable

        if pack.snapshot_provider is not None:
            self._snapshot_provider = pack.snapshot_provider
            self.gateway.set_snapshot_provider(pack.snapshot_provider)

        # Populate initial world model state
        self._refresh_observers(scope=None, detail=None)

    def _refresh_observers(self, *, scope: str | None = None, detail: str | None = None) -> None:
        for obs in self._observers:
            if (
                scope
                and obs.scope != scope
                and not obs.scope.startswith(f"{scope}.")
                and not scope.startswith(f"{obs.scope}.")
            ):
                continue
            if (
                detail
                and detail != "all"
                and obs.detail != detail
                and obs.primary is False
                and detail == "semantic"
            ):
                continue
            try:
                entities = obs.observe()
            except Exception:  # noqa: BLE001
                continue
            if entities:
                self.world_model.replace_scope(
                    obs.scope,
                    entities,
                    source=obs.source,
                    primary=obs.primary,
                )

    def session_info(self) -> ResponseEnvelope:
        """Return a compact (~<300 tokens) summary of the open session and loaded packs."""
        caps = self.channel_router.search("", limit=50)
        info = {
            "session_id": self.session_id,
            "domain": self.domain,
            "profile": self.profile,
            "dry_run": self.dry_run,
            "world_revision": self.world_model.revision,
            "packs": [p.manifest.name for p in self._packs],
            "capabilities": [c["capability"] for c in caps],
            "observers": [o.scope for o in self._observers],
            "recipes": sorted(self._recipes.keys()),
            "verifiers": self.evaluator.list_verifiers(),
            "commit_points": sorted(self._commit_points.keys()),
        }
        return ResponseEnvelope(
            status="ok",
            summary=(
                f"Session {self.session_id} ({self.domain}, profile={self.profile}, "
                f"{len(caps)} capabilities, {len(self._recipes)} recipes)"
            ),
            data=info,
        )

    def capability_search(self, query: str = "", *, limit: int = 20) -> ResponseEnvelope:
        """Progressive capability discovery."""
        t0 = time.perf_counter()
        matches = self.channel_router.search(query=query, limit=limit)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ResponseEnvelope(
            status="ok",
            summary=f"Found {len(matches)} capabilities matching {query!r}",
            cost={"latency_ms": elapsed_ms},
            data={"query": query, "count": len(matches), "capabilities": matches},
        )

    def observe(
        self,
        scope: str | None = None,
        *,
        detail: str = "semantic",
        since: int | None = None,
        refresh: bool = True,
    ) -> ResponseEnvelope:
        """Observe the WorldModel (snapshot or incremental delta since ``since``)."""
        t0 = time.perf_counter()
        if refresh:
            self._refresh_observers(scope=scope, detail=detail)
        obs = self.world_model.observe(scope=scope, detail=detail, since=since)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        obs_dict = obs.to_dict()
        if isinstance(obs, ObservationDelta):
            summary = (
                f"Delta rev {obs.from_revision}->{obs.to_revision} "
                f"(+{len(obs.added)} ~{len(obs.updated)} -{len(obs.removed)})"
            )
            state_delta = obs_dict
        else:
            summary = f"Snapshot rev {obs.revision} ({len(obs.entities)} entities)"
            state_delta = {"revision": obs.revision, "entity_count": len(obs.entities)}
        return ResponseEnvelope(
            status="ok",
            summary=summary,
            state_delta=state_delta,
            artifacts=[a.to_dict() for a in obs.artifacts],
            cost={"latency_ms": elapsed_ms},
            data=obs_dict,
        )

    def snapshot(self) -> str | None:
        if self._snapshot_provider is None:
            return None
        return self._snapshot_provider.take_snapshot()

    def rollback(self, snapshot_id: str) -> bool:
        if self._snapshot_provider is None or not snapshot_id:
            return False
        restored = bool(self._snapshot_provider.restore_snapshot(snapshot_id))
        if restored:
            self._refresh_observers(scope=None, detail=None)
        return restored

    def act(
        self,
        capability: str,
        args: dict[str, Any] | None = None,
        *,
        expect: dict[str, Any] | Sequence[Any] | None = None,
        confirm_commit: bool = False,
        min_confidence: float = 0.7,
        latency_budget_ms: float | None = None,
    ) -> ResponseEnvelope:
        """Execute a single routed capability through ActionGateway + optional expectation verification."""
        t0 = time.perf_counter()
        rev_before = self.world_model.revision
        pre_snap: ObservationSnapshot | None = None
        if expect is not None:
            snap_or_delta = self.world_model.observe(scope=None, detail="semantic", since=None)
            if isinstance(snap_or_delta, ObservationSnapshot):
                pre_snap = snap_or_delta

        primary_prov = self.channel_router.get_primary_provider(capability)
        side_effect: Any = primary_prov.side_effect if primary_prov is not None else "local_write"
        params = dict(args or {})

        # Take an outer snapshot when expectations are specified so failed verification can roll back too.
        expect_snap_id: str | None = None
        if (
            expect is not None
            and not self.dry_run
            and side_effect != "read_only"
            and self._snapshot_provider is not None
        ):
            try:
                expect_snap_id = self._snapshot_provider.take_snapshot()
            except Exception:  # noqa: BLE001
                expect_snap_id = None

        route_holder: dict[str, Any] = {}

        def _exec() -> dict[str, Any]:
            rr = self.channel_router.route(
                capability,
                params,
                min_confidence=min_confidence,
                latency_budget_ms=latency_budget_ms,
            )
            route_holder["route"] = rr
            if not rr.ok:
                return {"ok": False, "reason": rr.reason, "route": rr.to_dict()}
            out = dict(rr.result)
            out.setdefault("ok", True)
            out.setdefault("confidence", rr.confidence)
            return out

        intent = ActionIntent(
            action_id=f"act_{uuid.uuid4().hex[:10]}",
            source="session",
            capability=capability,
            target=str(params.get("target", params.get("path", ""))),
            arguments=params,
            dry_run=self.dry_run,
            side_effect=side_effect,
            trust_level="user",
        )
        decision = self.gateway.dispatch(intent, _exec, confirm_commit=confirm_commit)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        if not decision.ok:
            needs_conf = decision.blocked_reason == "COMMIT_POINT_CONFIRMATION_REQUIRED"
            status: EnvelopeStatus = (
                "needs_confirmation"
                if needs_conf
                else ("blocked" if decision.execution_mode == "blocked" else "failed")
            )
            return ResponseEnvelope(
                status=status,
                summary=f"{capability} {status}: {decision.blocked_reason}",
                cost={"latency_ms": elapsed_ms},
                data={
                    "capability": capability,
                    "blocked_reason": decision.blocked_reason,
                    "detail": dict(decision.detail),
                    "rollback_applied": bool(decision.detail.get("rollback_applied", False)),
                },
            )

        # Refresh observers after live execution
        if decision.executed:
            self._refresh_observers(scope=None, detail=None)

        route_res = route_holder.get("route")
        action_result = dict(decision.detail)
        artifacts: list[dict[str, Any]] = []
        if isinstance(action_result.get("artifact"), dict):
            artifacts.append(dict(action_result["artifact"]))
        if isinstance(action_result.get("artifacts"), list):
            for a in action_result["artifacts"]:
                if isinstance(a, dict):
                    artifacts.append(dict(a))

        verification_dict: dict[str, Any] | None = None
        rollback_applied = bool(decision.detail.get("rollback_applied", False))
        final_status: EnvelopeStatus = "ok"
        summary = f"{capability} ok"

        if expect is not None and not decision.dry_run:
            vrep = self.evaluator.evaluate(
                expect,
                world_model=self.world_model,
                action_result=action_result,
                pre_snapshot=pre_snap,
            )
            verification_dict = vrep.to_dict()
            if not vrep.ok:
                final_status = "conflict" if vrep.conflicts else "failed"
                if expect_snap_id is not None and self.rollback(expect_snap_id):
                    rollback_applied = True
                summary = f"{capability} expectation {final_status}: {vrep.summary}"

        delta = self.world_model.observe(scope=None, detail="semantic", since=rev_before)
        delta_dict = delta.to_dict() if isinstance(delta, ObservationDelta) else {}
        evidence_list: list[dict[str, Any]] = []
        if verification_dict is not None:
            for chk in verification_dict.get("checks", []):
                evidence_list.extend(chk.get("evidence", []))

        return ResponseEnvelope(
            status=final_status,
            summary=summary,
            state_delta=delta_dict,
            evidence=evidence_list,
            artifacts=artifacts,
            cost={
                "latency_ms": elapsed_ms,
                "chosen_tier": route_res.chosen_tier if route_res is not None else None,
                "chosen_provider": route_res.chosen_provider if route_res is not None else "",
                "from_cache": route_res.from_cache if route_res is not None else False,
            },
            data={
                "capability": capability,
                "dry_run": decision.dry_run,
                "executed": decision.executed,
                "result": action_result,
                "route": route_res.to_dict() if route_res is not None else None,
                "verification": verification_dict,
                "rollback_applied": rollback_applied,
            },
        )

    def run(
        self,
        program: str,
        *,
        inputs: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
    ) -> ResponseEnvelope:
        """Execute a Code Mode restricted Python program locally in a single Agent turn."""
        b = dict(budget or {})
        max_steps = int(b.get("max_steps", 100))
        max_loop_iters = int(b.get("max_loop_iters", 1000))
        timeout_s = float(b.get("timeout_s", 30.0))

        rev_before = self.world_model.revision
        pw = PwRuntimeAPI(self, max_steps=max_steps)
        res = self.code_runner.run(
            program,
            pw,
            inputs=inputs,
            max_loop_iters=max_loop_iters,
            timeout_s=timeout_s,
        )
        delta = self.world_model.observe(scope=None, detail="semantic", since=rev_before)
        delta_dict = delta.to_dict() if isinstance(delta, ObservationDelta) else {}
        res.state_delta = delta_dict

        return ResponseEnvelope(
            status=res.status,
            summary=res.summary,
            state_delta=delta_dict,
            evidence=[res.verification] if res.verification is not None else [],
            artifacts=list(res.artifacts),
            cost={
                "latency_ms": res.elapsed_ms,
                "steps_executed": res.steps_executed,
                "actions_executed": res.actions_executed,
            },
            data=res.to_dict(),
        )

    def list_recipes(self) -> list[dict[str, Any]]:
        return [self._recipes[name].spec.to_dict() for name in sorted(self._recipes.keys())]

    def recipe(self, name: str, params: dict[str, Any] | None = None) -> ResponseEnvelope:
        """Run a registered parameterized ``@recipe`` locally."""
        t0 = time.perf_counter()
        rec = self._recipes.get(name)
        if rec is None:
            return ResponseEnvelope(
                status="failed",
                summary=f"UNKNOWN_RECIPE:{name}",
                data={"available_recipes": sorted(self._recipes.keys())},
            )
        rev_before = self.world_model.revision
        pw = PwRuntimeAPI(self, max_steps=200)
        try:
            raw_ret = rec.invoke(pw, params or {})
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return ResponseEnvelope(
                status="failed",
                summary=f"Recipe {name} failed: {exc}",
                artifacts=list(pw.collected_artifacts),
                cost={
                    "latency_ms": elapsed_ms,
                    "steps_executed": pw.steps_executed,
                    "actions_executed": pw.actions_executed,
                },
                data={"recipe": name, "error": f"{type(exc).__name__}:{exc}", "trace": list(pw.trace)},
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        delta = self.world_model.observe(scope=None, detail="semantic", since=rev_before)
        delta_dict = delta.to_dict() if isinstance(delta, ObservationDelta) else {}
        ver = pw.last_verification
        ok = True if ver is None else bool(ver.get("ok", True))
        state_label = "completed" if ok else "failed verification"
        return ResponseEnvelope(
            status="ok" if ok else "failed",
            summary=f"Recipe {name} {state_label} ({pw.actions_executed} actions)",
            state_delta=delta_dict,
            evidence=[ver] if ver is not None else [],
            artifacts=list(pw.collected_artifacts),
            cost={
                "latency_ms": elapsed_ms,
                "steps_executed": pw.steps_executed,
                "actions_executed": pw.actions_executed,
            },
            data={"recipe": name, "return_value": raw_ret, "verification": ver, "trace": list(pw.trace)},
        )

    def verify(self, assertions: dict[str, Any] | Sequence[Any]) -> ResponseEnvelope:
        """Refresh observers and independently evaluate assertions/verifiers."""
        t0 = time.perf_counter()
        self._refresh_observers(scope=None, detail=None)
        report = self.evaluator.evaluate(assertions, world_model=self.world_model)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        status: EnvelopeStatus = "ok" if report.ok else ("conflict" if report.conflicts else "failed")
        evidence = [ev.to_dict() for chk in report.checks for ev in chk.evidence]
        return ResponseEnvelope(
            status=status,
            summary=report.summary,
            evidence=evidence,
            cost={"latency_ms": elapsed_ms},
            data=report.to_dict(),
        )

    def artifact_get(
        self,
        handle: str,
        *,
        format: str = "auto",
        max_bytes: int | None = None,
        region: dict[str, int] | None = None,
    ) -> ResponseEnvelope:
        """Retrieve a stored artifact by handle on demand."""
        t0 = time.perf_counter()
        try:
            payload = self.artifact_store.get(handle, format=format, max_bytes=max_bytes, region=region)
        except (KeyError, FileNotFoundError) as exc:
            return ResponseEnvelope(
                status="failed",
                summary=str(exc),
                data={"handle": handle, "error": str(exc)},
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ResponseEnvelope(
            status="ok",
            summary=f"Artifact {handle} ({payload.get('format', 'metadata')})",
            artifacts=[payload["ref"]],
            cost={"latency_ms": elapsed_ms},
            data=payload,
        )


class PatchworkHost:
    """Single-process host managing installed DomainPacks and active :class:`Session` instances."""

    def __init__(
        self,
        *,
        packs: Sequence[DomainPack | Path | str] = (),
        default_profile: ExecutionProfile = "fast",
        default_dry_run: bool = False,
    ) -> None:
        self.default_profile: ExecutionProfile = default_profile
        self.default_dry_run: bool = bool(default_dry_run)
        self._registered_packs: dict[str, DomainPack] = {}
        self._sessions: dict[str, Session] = {}
        for item in packs:
            self.register_pack(load_domain_pack(item))

    def register_pack(self, pack: DomainPack) -> None:
        self._registered_packs[pack.manifest.name] = pack

    def list_packs(self) -> list[dict[str, Any]]:
        return [p.summary() for p in self._registered_packs.values()]

    def open_session(
        self,
        domain: str = "default",
        *,
        packs: Sequence[DomainPack | Path | str] | None = None,
        profile: ExecutionProfile | None = None,
        dry_run: bool | None = None,
    ) -> Session:
        selected_packs: list[DomainPack | Path | str] = []
        if packs is not None:
            selected_packs.extend(packs)
        else:
            # Attach registered packs matching domain or all registered packs if domain == "default"
            for name, pack in self._registered_packs.items():
                if domain in ("default", "", "*") or domain.lower() in name.lower():
                    selected_packs.append(pack)
            if not selected_packs and self._registered_packs:
                selected_packs.extend(self._registered_packs.values())

        session = Session(
            domain=domain,
            packs=selected_packs,
            profile=profile or self.default_profile,
            dry_run=self.default_dry_run if dry_run is None else dry_run,
        )
        self._sessions[session.session_id] = session
        return session

    def get_session(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def close_all(self) -> None:
        for sess in list(self._sessions.values()):
            sess.close()
        self._sessions.clear()


__all__ = [
    "PatchworkHost",
    "Session",
]
