"""Restricted Python Code Mode executor (``run(program)``) for multi-step local execution."""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
import time
from typing import Any

from ..kernel.types import RunProgramResult


class CodeModeError(RuntimeError):
    """Base error raised during Code Mode validation or execution."""


class CodeModeSecurityError(CodeModeError):
    """Raised when a Code Mode program violates AST sandbox restrictions."""


class CodeModeBudgetExceededError(CodeModeError):
    """Raised when a Code Mode program exceeds step, loop, or wall-clock limits."""


class AttrDict(dict[str, Any]):
    """Recursive dict supporting attribute lookup (e.g. ``doc.active_layer.id``) inside Code Mode."""

    def __getattr__(self, key: str) -> Any:
        if key.startswith("__") and key.endswith("__"):
            raise AttributeError(key)
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(f"No attribute {key!r}") from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = _wrap_attr(value)


def _wrap_attr(value: Any) -> Any:
    if isinstance(value, AttrDict):
        return value
    if isinstance(value, dict):
        return AttrDict({k: _wrap_attr(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap_attr(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_wrap_attr(v) for v in value)
    return value


def _unwrap_plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _unwrap_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwrap_plain(v) for v in value]
    if isinstance(value, tuple):
        return [_unwrap_plain(v) for v in value]
    return value


_FORBIDDEN_AST_NODES: tuple[type[ast.AST], ...] = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.Await,
    ast.AsyncFor,
    ast.AsyncWith,
    ast.Yield,
    ast.YieldFrom,
    ast.Delete,
)

_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "__import__",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__package__",
        "__file__",
        "eval",
        "exec",
        "compile",
        "open",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "dir",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "type",
        "object",
        "super",
        "memoryview",
        "help",
        "exit",
        "quit",
    }
)


def _safe_isinstance(obj: Any, cls_or_tuple: Any) -> bool:
    allowed_types = (dict, list, tuple, set, str, int, float, bool, type(None))
    if isinstance(cls_or_tuple, tuple):
        if not all(t in allowed_types for t in cls_or_tuple):
            raise CodeModeSecurityError("isinstance() only permitted with basic value types")
        return isinstance(obj, cls_or_tuple)
    if cls_or_tuple not in allowed_types:
        raise CodeModeSecurityError("isinstance() only permitted with basic value types")
    return isinstance(obj, cls_or_tuple)


def _build_safe_builtins() -> dict[str, Any]:
    return {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "dict": dict,
        "enumerate": enumerate,
        "float": float,
        "int": int,
        "isinstance": _safe_isinstance,
        "len": len,
        "list": list,
        "max": max,
        "min": min,
        "range": range,
        "round": round,
        "set": set,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
        "Exception": Exception,
        "RuntimeError": RuntimeError,
        "ValueError": ValueError,
        "KeyError": KeyError,
        "IndexError": IndexError,
        "TypeError": TypeError,
        "True": True,
        "False": False,
        "None": None,
    }


class _LoopInstrumenter(ast.NodeTransformer):
    """Injects ``__pw_tick__()`` at loop and function entries for deterministic iteration/time caps."""

    @staticmethod
    def _tick_stmt() -> ast.Expr:
        return ast.Expr(
            value=ast.Call(
                func=ast.Name(id="__pw_tick__", ctx=ast.Load()),
                args=[],
                keywords=[],
            )
        )

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_While(self, node: ast.While) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self.generic_visit(node)
        node.body.insert(0, self._tick_stmt())
        return node


def validate_code_mode_ast(tree: ast.AST) -> None:
    """Validate that ``tree`` obeys all restricted-Python sandbox rules."""
    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_AST_NODES):
            raise CodeModeSecurityError(f"Disallowed syntax in Code Mode: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise CodeModeSecurityError(f"Disallowed dunder attribute access: {node.attr!r}")
        if isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES or node.id.startswith("__"):
                raise CodeModeSecurityError(f"Disallowed identifier in Code Mode: {node.id!r}")
        if isinstance(node, ast.FunctionDef) and node.name.startswith("__"):
            raise CodeModeSecurityError(f"Disallowed dunder function name: {node.name!r}")
        if isinstance(node, ast.arg) and node.arg.startswith("__"):
            raise CodeModeSecurityError(f"Disallowed dunder parameter name: {node.arg!r}")


class PwRuntimeAPI:
    """Ergonomic ``pw`` facade exposed inside Code Mode programs and ``@recipe`` functions."""

    def __init__(
        self,
        session: Any,
        *,
        max_steps: int = 100,
    ) -> None:
        self._session = session
        self._max_steps = max(1, int(max_steps))
        self.steps_executed: int = 0
        self.actions_executed: int = 0
        self.trace: list[dict[str, Any]] = []
        self.collected_artifacts: list[dict[str, Any]] = []
        self.last_verification: dict[str, Any] | None = None

    def _consume_step(self, op: str, detail: str = "") -> None:
        self.steps_executed += 1
        if self.steps_executed > self._max_steps:
            raise CodeModeBudgetExceededError(f"Code Mode max_steps exceeded ({self._max_steps}) during {op}")
        self.trace.append({"step": self.steps_executed, "op": op, "detail": detail})

    def observe(
        self,
        scope: str | None = None,
        *,
        detail: str = "semantic",
        since: int | None = None,
    ) -> AttrDict:
        self._consume_step("observe", str(scope or "*"))
        env = self._session.observe(scope=scope, detail=detail, since=since)
        self.collected_artifacts.extend(env.artifacts)
        data = dict(env.data)
        # Flatten single-entity attributes onto top-level for ergonomic `doc.active_layer.id` access.
        entities = data.get("entities")
        if isinstance(entities, dict) and len(entities) == 1:
            only_ent = next(iter(entities.values()))
            if isinstance(only_ent, dict) and isinstance(only_ent.get("attributes"), dict):
                for k, v in only_ent["attributes"].items():
                    data.setdefault(k, v)
        return _wrap_attr(data)

    def act(
        self,
        capability: str,
        args: dict[str, Any] | None = None,
        *,
        expect: dict[str, Any] | Sequence[str] | None = None,
        confirm_commit: bool = False,
        min_confidence: float = 0.7,
        latency_budget_ms: float | None = None,
    ) -> AttrDict:
        self._consume_step("act", capability)
        self.actions_executed += 1
        env = self._session.act(
            capability,
            args or {},
            expect=expect,
            confirm_commit=confirm_commit,
            min_confidence=min_confidence,
            latency_budget_ms=latency_budget_ms,
        )
        self.collected_artifacts.extend(env.artifacts)
        payload = dict(env.data)
        result_map = payload.get("result")
        if isinstance(result_map, dict):
            for k, v in result_map.items():
                payload.setdefault(k, v)
        payload["ok"] = env.ok
        payload["status"] = env.status
        payload["summary"] = env.summary
        if isinstance(payload.get("verification"), dict):
            self.last_verification = dict(payload["verification"])
        if not env.ok:
            raise CodeModeError(f"act({capability!r}) failed [{env.status}]: {env.summary}")
        return _wrap_attr(payload)

    def wait_until(
        self,
        predicate: Callable[[Any], Any],
        *,
        timeout_s: float = 5.0,
        scope: str | None = None,
    ) -> AttrDict:
        self._consume_step("wait_until", str(scope or "*"))

        def _wrapped_pred(snap: Any) -> bool:
            raw = snap.to_dict()
            ents = raw.get("entities", {})
            if isinstance(ents, dict) and len(ents) == 1:
                only = next(iter(ents.values()))
                if isinstance(only, dict) and isinstance(only.get("attributes"), dict):
                    for k, v in only["attributes"].items():
                        raw.setdefault(k, v)
            return bool(predicate(_wrap_attr(raw)))

        ok, snap = self._session.world_model.wait_until(
            _wrapped_pred,
            timeout_s=timeout_s,
            scope=scope,
        )
        out = snap.to_dict()
        out["ok"] = ok
        return _wrap_attr(out)

    def verify(self, assertions: dict[str, Any] | Sequence[Any]) -> AttrDict:
        self._consume_step("verify", f"{len(assertions)} checks")
        env = self._session.verify(assertions)
        report = dict(env.data)
        report["ok"] = env.ok
        report["status"] = env.status
        self.last_verification = report
        return _wrap_attr(report)

    def recipe(self, name: str, params: dict[str, Any] | None = None) -> AttrDict:
        self._consume_step("recipe", name)
        env = self._session.recipe(name, params or {})
        self.collected_artifacts.extend(env.artifacts)
        out = dict(env.data)
        out["ok"] = env.ok
        out["status"] = env.status
        out["summary"] = env.summary
        if not env.ok:
            raise CodeModeError(f"recipe({name!r}) failed [{env.status}]: {env.summary}")
        return _wrap_attr(out)

    def artifact(
        self,
        handle: str,
        *,
        format: str = "auto",
        region: dict[str, int] | None = None,
    ) -> AttrDict:
        self._consume_step("artifact", handle)
        env = self._session.artifact_get(handle, format=format, region=region)
        return _wrap_attr(dict(env.data))

    def snapshot(self) -> str:
        self._consume_step("snapshot")
        return str(self._session.snapshot() or "")

    def rollback(self, snapshot_id: str) -> bool:
        self._consume_step("rollback", snapshot_id)
        return bool(self._session.rollback(snapshot_id))

    def capability_search(self, query: str = "", limit: int = 20) -> list[Any]:
        self._consume_step("capability_search", query)
        env = self._session.capability_search(query=query, limit=limit)
        return list(env.data.get("capabilities", []))

    def log(self, message: str) -> None:
        self.trace.append({"step": self.steps_executed, "op": "log", "detail": str(message)})


class CodeModeRunner:
    """Compiles, validates, instruments, and executes restricted Python Code Mode programs."""

    def run(
        self,
        program: str,
        pw: PwRuntimeAPI,
        *,
        inputs: dict[str, Any] | None = None,
        max_loop_iters: int = 1000,
        timeout_s: float = 30.0,
    ) -> RunProgramResult:
        t0 = time.perf_counter()
        source = program.strip("\r\n")
        if not source.strip():
            return RunProgramResult(
                ok=True,
                status="ok",
                return_value=None,
                summary="Empty program executed (0 steps)",
            )

        # Wrap top-level statements inside a synthetic function so top-level `return` works.
        try:
            parsed = ast.parse(source, filename="<patchwork_code_mode>", mode="exec")
        except SyntaxError:
            # Allow top-level `return` by parsing inside a function wrapper
            indented = "\n".join(f"    {line}" for line in source.splitlines())
            wrapped_src = f"def __pw_entry__(pw, inputs):\n{indented}\n"
            try:
                wrapped_tree = ast.parse(wrapped_src, filename="<patchwork_code_mode>", mode="exec")
            except SyntaxError as exc2:
                return RunProgramResult(
                    ok=False,
                    status="failed",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    summary=f"SyntaxError: {exc2.msg} (line {exc2.lineno})",
                    error=f"SYNTAX_ERROR:{exc2.msg}",
                )
            func_def = wrapped_tree.body[0]
            assert isinstance(func_def, ast.FunctionDef)
            body_stmts = func_def.body
        else:
            body_stmts = parsed.body

        # Validate the user's statements before wrapping
        user_mod = ast.Module(body=body_stmts, type_ignores=[])
        try:
            validate_code_mode_ast(user_mod)
        except CodeModeSecurityError as exc:
            return RunProgramResult(
                ok=False,
                status="blocked",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                summary=f"Code Mode security violation: {exc}",
                error=f"CODE_MODE_SECURITY:{exc}",
            )

        # Instrument loops/functions and wrap into __pw_program__(pw, inputs)
        instrumenter = _LoopInstrumenter()
        instrumented_mod = instrumenter.visit(user_mod)
        assert isinstance(instrumented_mod, ast.Module)

        entry_fn = ast.FunctionDef(
            name="__pw_program__",
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="pw"), ast.arg(arg="inputs")],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=instrumented_mod.body or [ast.Pass()],
            decorator_list=[],
            type_params=[],
        )
        exec_mod = ast.Module(body=[entry_fn], type_ignores=[])
        ast.fix_missing_locations(exec_mod)

        ticks = 0
        max_ticks = max(1, int(max_loop_iters))
        deadline = time.monotonic() + max(0.05, float(timeout_s))

        def __pw_tick__() -> None:
            nonlocal ticks
            ticks += 1
            if ticks > max_ticks:
                raise CodeModeBudgetExceededError(f"Code Mode max_loop_iters exceeded ({max_ticks})")
            if time.monotonic() > deadline:
                raise CodeModeBudgetExceededError(f"Code Mode timeout exceeded ({timeout_s}s)")

        exec_globals: dict[str, Any] = {
            "__builtins__": _build_safe_builtins(),
            "__pw_tick__": __pw_tick__,
        }

        try:
            code_obj = compile(exec_mod, "<patchwork_code_mode>", "exec")
            exec(code_obj, exec_globals, exec_globals)
            program_fn = exec_globals["__pw_program__"]
            ret_val = program_fn(pw, _wrap_attr(dict(inputs or {})))
        except CodeModeSecurityError as exc:
            return RunProgramResult(
                ok=False,
                status="blocked",
                steps_executed=pw.steps_executed,
                actions_executed=pw.actions_executed,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                summary=f"Code Mode security violation: {exc}",
                artifacts=list(pw.collected_artifacts),
                error=f"CODE_MODE_SECURITY:{exc}",
                trace=list(pw.trace),
            )
        except CodeModeBudgetExceededError as exc:
            return RunProgramResult(
                ok=False,
                status="blocked",
                steps_executed=pw.steps_executed,
                actions_executed=pw.actions_executed,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                summary=str(exc),
                artifacts=list(pw.collected_artifacts),
                error=f"CODE_MODE_BUDGET:{exc}",
                trace=list(pw.trace),
            )
        except Exception as exc:  # noqa: BLE001
            return RunProgramResult(
                ok=False,
                status="failed",
                steps_executed=pw.steps_executed,
                actions_executed=pw.actions_executed,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                summary=f"{type(exc).__name__}: {exc}",
                verification=pw.last_verification,
                artifacts=list(pw.collected_artifacts),
                error=f"{type(exc).__name__}:{exc}",
                trace=list(pw.trace),
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        plain_ret = _unwrap_plain(ret_val)
        ver_ok = True
        if isinstance(pw.last_verification, dict) and pw.last_verification.get("ok") is False:
            ver_ok = False
        return RunProgramResult(
            ok=ver_ok,
            status="ok" if ver_ok else "failed",
            return_value=plain_ret,
            steps_executed=pw.steps_executed,
            actions_executed=pw.actions_executed,
            elapsed_ms=elapsed_ms,
            summary=(
                f"Program completed ({pw.actions_executed} actions, "
                f"{pw.steps_executed} steps, {elapsed_ms:.1f}ms)"
                if ver_ok
                else f"Program verification failed ({pw.actions_executed} actions, {elapsed_ms:.1f}ms)"
            ),
            verification=pw.last_verification,
            artifacts=list(pw.collected_artifacts),
            trace=list(pw.trace),
        )


__all__ = [
    "AttrDict",
    "CodeModeBudgetExceededError",
    "CodeModeError",
    "CodeModeRunner",
    "CodeModeSecurityError",
    "PwRuntimeAPI",
    "validate_code_mode_ast",
]
