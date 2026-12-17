"""Allowlisted Tier P0 CLI & filesystem capability pack (``dry_run=True`` default)."""

from __future__ import annotations

from collections.abc import Iterable
import csv
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Any

from ..adapters.base import SkillAdapter
from ..core.policy import SecurityPolicyEngine
from ..core.protocol import AdapterEvent, AdapterState, AdapterStatus

DEFAULT_ALLOWED_COMMANDS: frozenset[str] = frozenset(
    {
        "echo",
        "python",
        "python3",
        "pytest",
        "ls",
        "dir",
        "cat",
        "head",
        "tail",
        "find",
        "rg",
        "whoami",
    }
)


DEFAULT_MAX_CSV_INSPECT_BYTES: int = 2_000_000

_PYTHON_EXES: frozenset[str] = frozenset({"python", "python3", "py"})
_JS_EXES: frozenset[str] = frozenset({"node", "nodejs", "deno", "bun"})
_POWERSHELL_EXES: frozenset[str] = frozenset({"powershell", "pwsh"})
_SHELL_EXES: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "cmd"})
_SCRIPT_EXES: frozenset[str] = frozenset({"perl", "ruby", "php"})
_POWERSHELL_INLINE_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "-co",
        "-com",
        "-comm",
        "-comma",
        "-comman",
        "-command",
        "-e",
        "-ec",
        "-en",
        "-enc",
        "-enco",
        "-encod",
        "-encode",
        "-encoded",
        "-encodedc",
        "-encodedco",
        "-encodedcom",
        "-encodedcomm",
        "-encodedcomma",
        "-encodedcomman",
        "-encodedcommand",
    }
)
_WRITE_COMMANDS: frozenset[str] = frozenset(
    {"rm", "rmdir", "rd", "del", "mv", "cp", "mkdir", "touch", "chmod", "chown", "tee", "dd"}
)
_WRITE_FLAG_NAMES: frozenset[str] = frozenset({"-o", "--output", "-w", "--write"})
_PYTHON_SHORT_C_RE = re.compile(r"^-[bBEiIOqRsSuvVxX]*c.*")
_WIN_SWITCH_RE = re.compile(r"^/[a-zA-Z]{1,2}$")
_SENSITIVE_BARE_NAMES: frozenset[str] = frozenset({"id_rsa", "id_ed25519", "cookies", "credentials"})


def _normalize_exe_name(raw_exe: str) -> str:
    name = Path(raw_exe).name.strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _is_path_like_cli_token(token: str) -> bool:
    s = token.strip()
    if not s:
        return False
    low = s.lower()
    if low.startswith(("http://", "https://", "ws://", "wss://")):
        return False
    if _WIN_SWITCH_RE.match(s):
        return False
    if "/" in s or "\\" in s or s.startswith("~") or s.startswith("."):
        return True
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return True
    if "." in s:
        return True
    return low in _SENSITIVE_BARE_NAMES


class CliCapabilityAdapter(SkillAdapter):
    """Safe, allowlisted CLI & filesystem capability pack.

    Supports:
    - ``terminal.run``: enforces ``allowed_commands`` whitelist; simulates without
      spawning a subprocess when ``dry_run=True``.
    - ``file.exists``: checks file/directory existence.
    - ``file.read``: reads bounded UTF-8 text up to ``max_bytes``.
    - ``file.csv_inspect``: returns CSV headers, column count, row count, and sample rows.
    """

    name: str = "cli_pack"

    def __init__(
        self,
        *,
        allowed_commands: Iterable[str] | None = None,
        dry_run: bool = True,
        max_read_bytes: int = 65_536,
        max_csv_bytes: int = DEFAULT_MAX_CSV_INSPECT_BYTES,
        timeout_s: float = 15.0,
        working_dir: str | Path | None = None,
        policy_engine: SecurityPolicyEngine | None = None,
        allow_inline_code: bool = False,
    ) -> None:
        self.allowed_commands: frozenset[str] = (
            frozenset(_normalize_exe_name(c) for c in allowed_commands if c.strip())
            if allowed_commands is not None
            else DEFAULT_ALLOWED_COMMANDS
        )
        self._dry_run: bool = bool(dry_run)
        self.max_read_bytes: int = max(1, int(max_read_bytes))
        self.max_csv_bytes: int = max(1, int(max_csv_bytes))
        self.timeout_s: float = max(0.1, float(timeout_s))
        self.working_dir: Path | None = Path(working_dir) if working_dir is not None else None
        self.policy_engine: SecurityPolicyEngine = (
            policy_engine if policy_engine is not None else SecurityPolicyEngine()
        )
        self.allow_inline_code: bool = bool(allow_inline_code)

        self._state: AdapterState = "IDLE"
        self._active_task: str = ""
        self._last_nodes: list[str] = []
        self._events: list[AdapterEvent] = []
        self._logs: list[str] = []

    def _log(self, msg: str) -> None:
        self._logs.append(f"[{int(time.time() * 1000)}] {msg}")
        if len(self._logs) > 200:
            self._logs = self._logs[-200:]

    def _push_node(self, node_name: str) -> None:
        if node_name:
            self._last_nodes.append(node_name)
            self._last_nodes = self._last_nodes[-5:]

    def _emit_event(
        self,
        kind: str,
        *,
        task_name: str = "",
        node_name: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._events.append(
            AdapterEvent(
                timestamp_ms=int(time.time() * 1000),
                adapter=self.name,
                kind=kind,
                task_name=task_name or self._active_task,
                node_name=node_name,
                detail=dict(detail or {}),
            )
        )

    def attach(self, *, dry_run: bool = True) -> dict[str, Any]:
        self._dry_run = bool(dry_run)
        self._state = "IDLE"
        self._log(f"attach(dry_run={self._dry_run})")
        return {
            "ok": True,
            "adapter": self.name,
            "dry_run": self._dry_run,
            "allowed_commands": sorted(self.allowed_commands),
        }

    def capabilities(self) -> list[str]:
        return ["terminal.run", "file.exists", "file.read", "file.csv_inspect"]

    def list_skills(self) -> list[str]:
        return self.capabilities()

    def _parse_command(self, options: dict[str, Any]) -> list[str]:
        cmd = options.get("command")
        extra_args = options.get("args")
        argv: list[str] = []
        if isinstance(cmd, str):
            argv = shlex.split(cmd, posix=False)
            argv = [tok.strip('"').strip("'") for tok in argv if tok.strip()]
        elif isinstance(cmd, (list, tuple)):
            argv = [str(x) for x in cmd if str(x).strip()]
        if isinstance(extra_args, (list, tuple)):
            argv.extend(str(x) for x in extra_args)
        return argv

    def _resolve_path(self, raw_path: Any) -> Path | None:
        if not isinstance(raw_path, (str, Path)):
            return None
        text = os.path.expandvars(str(raw_path).strip())
        if not text:
            return None
        p = Path(text).expanduser()
        if not p.is_absolute() and self.working_dir is not None:
            p = self.working_dir / p
        return p

    def _check_argv_restrictions(self, exe: str, argv: list[str]) -> str | None:
        args = argv[1:]
        if exe in {"rg", "ripgrep"}:
            for tok in args:
                low = tok.strip().lower()
                if low == "--pre" or low.startswith("--pre="):
                    return "DANGEROUS_FLAG_BLOCKED:rg:--pre"
        elif exe == "find":
            for tok in args:
                low = tok.strip().lower()
                if low in {"-exec", "-execdir", "-delete", "-ok", "-okdir"} or low.startswith(
                    ("-exec=", "-execdir=", "-ok=", "-okdir=")
                ):
                    return f"DANGEROUS_FLAG_BLOCKED:find:{low}"

        if not self.allow_inline_code:
            if exe in _PYTHON_EXES:
                for tok in args:
                    t = tok.strip()
                    low = t.lower()
                    if (
                        low in {"-c", "--command"}
                        or low.startswith(("-c=", "--command="))
                        or _PYTHON_SHORT_C_RE.match(t)
                    ):
                        return f"INLINE_CODE_BLOCKED:{exe}:{t}"
            elif exe in _JS_EXES:
                for idx, tok in enumerate(args):
                    low = tok.strip().lower()
                    if low in {"-e", "--eval", "-p", "--print"} or low.startswith(
                        ("-e=", "--eval=", "-p=", "--print=")
                    ):
                        return f"INLINE_CODE_BLOCKED:{exe}:{low}"
                    if idx == 0 and exe in {"deno", "bun"} and low == "eval":
                        return f"INLINE_CODE_BLOCKED:{exe}:eval"
            elif exe in _POWERSHELL_EXES:
                for tok in args:
                    flag = tok.strip().lower().split("=", 1)[0]
                    if flag in _POWERSHELL_INLINE_FLAGS:
                        return f"INLINE_CODE_BLOCKED:{exe}:{flag}"
            elif exe in _SHELL_EXES:
                for tok in args:
                    low = tok.strip().lower()
                    if low in {"-c", "/c", "/k"} or low.startswith(("-c=", "/c:", "/k:")):
                        return f"INLINE_CODE_BLOCKED:{exe}:{low}"
            elif exe in _SCRIPT_EXES:
                for tok in args:
                    low = tok.strip().lower()
                    if low in {"-e", "-r"} or low.startswith(("-e=", "-r=")):
                        return f"INLINE_CODE_BLOCKED:{exe}:{low}"
        return None

    def _extract_argv_path_candidates(
        self,
        exe: str,
        argv: list[str],
        *,
        force_write: bool = False,
    ) -> list[tuple[str, bool]]:
        cmd_is_write = bool(force_write or exe in _WRITE_COMMANDS)
        out: list[tuple[str, bool]] = []
        expect_write_target = False
        for tok in argv[1:]:
            s = tok.strip()
            if not s:
                continue
            if s.startswith("-") and "=" in s:
                flag_name, val = s.split("=", 1)
                is_write = cmd_is_write or (flag_name.lower() in _WRITE_FLAG_NAMES)
                if _is_path_like_cli_token(val):
                    out.append((val, is_write))
                expect_write_target = False
                continue
            if s.startswith("-"):
                if "/" in s or "\\" in s or "~" in s:
                    for idx, ch in enumerate(s):
                        if ch in {"/", "\\", "~"}:
                            cand = s[idx:]
                            if _is_path_like_cli_token(cand):
                                out.append((cand, cmd_is_write or expect_write_target))
                            break
                expect_write_target = s.lower() in _WRITE_FLAG_NAMES
                continue
            is_write = cmd_is_write or expect_write_target
            expect_write_target = False
            if _is_path_like_cli_token(s):
                out.append((s, is_write))
        return out

    def _run_terminal(self, options: dict[str, Any]) -> dict[str, Any]:
        eff_dry_run = bool(self._dry_run or options.get("dry_run", False))
        argv = self._parse_command(options)
        if not argv:
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": "EMPTY_COMMAND",
                "dry_run": eff_dry_run,
            }

        exe = _normalize_exe_name(argv[0])
        if exe not in self.allowed_commands:
            self._log(f"terminal.run blocked: {exe}")
            self._emit_event(
                "command_blocked",
                task_name="terminal.run",
                node_name=exe,
                detail={"executable": exe, "command": argv},
            )
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": f"COMMAND_NOT_ALLOWED:{exe}",
                "executable": exe,
                "command": argv,
                "dry_run": eff_dry_run,
            }

        raw_cmd = options.get("command")
        cmd_for_policy: str | list[str] = (
            raw_cmd if isinstance(raw_cmd, str) and not options.get("args") else argv
        )
        policy_dec = self.policy_engine.evaluate_command(cmd_for_policy)
        if not policy_dec.allowed:
            self._log(f"terminal.run policy blocked: {policy_dec.reason}")
            self._emit_event(
                "command_blocked",
                task_name="terminal.run",
                node_name=exe,
                detail={"executable": exe, "command": argv, "policy": policy_dec.to_dict()},
            )
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": policy_dec.reason,
                "policy": policy_dec.to_dict(),
                "executable": exe,
                "command": argv,
                "dry_run": eff_dry_run,
            }

        flag_err = self._check_argv_restrictions(exe, argv)
        if flag_err is not None:
            self._log(f"terminal.run blocked: {flag_err}")
            self._emit_event(
                "command_blocked",
                task_name="terminal.run",
                node_name=exe,
                detail={"executable": exe, "command": argv, "reason": flag_err},
            )
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": flag_err,
                "executable": exe,
                "command": argv,
                "dry_run": eff_dry_run,
            }

        for tok_path, tok_is_write in self._extract_argv_path_candidates(
            exe,
            argv,
            force_write=bool(options.get("is_write", False)),
        ):
            resolved_tok = self._resolve_path(tok_path)
            path_target: str | Path = resolved_tok if resolved_tok is not None else tok_path
            tok_dec = self.policy_engine.evaluate_path(path_target, is_write=tok_is_write)
            if not tok_dec.allowed:
                self._log(f"terminal.run arg path blocked: {tok_dec.reason}")
                self._emit_event(
                    "path_blocked",
                    task_name="terminal.run",
                    node_name=exe,
                    detail={
                        "executable": exe,
                        "command": argv,
                        "path": str(path_target),
                        "policy": tok_dec.to_dict(),
                    },
                )
                return {
                    "ok": False,
                    "capability": "terminal.run",
                    "reason": tok_dec.reason,
                    "policy": tok_dec.to_dict(),
                    "executable": exe,
                    "command": argv,
                    "dry_run": eff_dry_run,
                }

        cwd_val = options.get("cwd")
        if cwd_val is not None:
            cwd_path = self._resolve_path(cwd_val)
            if cwd_path is not None:
                cwd_dec = self.policy_engine.evaluate_path(cwd_path, is_write=False)
                if not cwd_dec.allowed:
                    self._log(f"terminal.run cwd blocked: {cwd_dec.reason}")
                    return {
                        "ok": False,
                        "capability": "terminal.run",
                        "reason": cwd_dec.reason,
                        "policy": cwd_dec.to_dict(),
                        "executable": exe,
                        "command": argv,
                        "dry_run": eff_dry_run,
                    }

        if eff_dry_run:
            self._log(f"terminal.run simulated: {argv}")
            self._emit_event(
                "command_simulated",
                task_name="terminal.run",
                node_name=exe,
                detail={"executable": exe, "command": argv},
            )
            return {
                "ok": True,
                "capability": "terminal.run",
                "simulated": True,
                "dry_run": True,
                "executable": exe,
                "command": argv,
                "returncode": 0,
                "stdout": "",
                "stderr": "",
            }

        cwd_val = options.get("cwd")
        cwd = str(self._resolve_path(cwd_val)) if cwd_val is not None else (
            str(self.working_dir) if self.working_dir is not None else None
        )
        timeout = float(options.get("timeout_s", self.timeout_s))

        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=max(0.1, timeout),
                cwd=cwd,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": "COMMAND_TIMEOUT",
                "executable": exe,
                "command": argv,
                "dry_run": False,
            }
        except OSError as exc:
            return {
                "ok": False,
                "capability": "terminal.run",
                "reason": f"COMMAND_OS_ERROR:{type(exc).__name__}",
                "error": str(exc),
                "executable": exe,
                "command": argv,
                "dry_run": False,
            }

        ok = proc.returncode == 0
        self._log(f"terminal.run executed: {exe} rc={proc.returncode}")
        self._emit_event(
            "command_executed",
            task_name="terminal.run",
            node_name=exe,
            detail={"returncode": proc.returncode},
        )
        return {
            "ok": ok,
            "capability": "terminal.run",
            "simulated": False,
            "dry_run": False,
            "executable": exe,
            "command": argv,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "reason": "" if ok else f"NONZERO_EXIT:{proc.returncode}",
        }

    def _run_file_exists(self, options: dict[str, Any]) -> dict[str, Any]:
        p = self._resolve_path(options.get("path"))
        if p is None:
            return {
                "ok": False,
                "capability": "file.exists",
                "reason": "MISSING_PATH",
            }
        policy_dec = self.policy_engine.evaluate_path(p, is_write=False)
        if not policy_dec.allowed:
            self._log(f"file.exists policy blocked: {policy_dec.reason}")
            self._emit_event(
                "path_blocked",
                task_name="file.exists",
                node_name="file.exists",
                detail={"path": str(p), "policy": policy_dec.to_dict()},
            )
            return {
                "ok": False,
                "capability": "file.exists",
                "reason": policy_dec.reason,
                "policy": policy_dec.to_dict(),
                "path": str(p),
            }
        exists = p.exists()
        return {
            "ok": True,
            "capability": "file.exists",
            "path": str(p),
            "exists": exists,
            "is_file": p.is_file() if exists else False,
            "is_dir": p.is_dir() if exists else False,
        }

    def _run_file_read(self, options: dict[str, Any]) -> dict[str, Any]:
        p = self._resolve_path(options.get("path"))
        if p is None:
            return {
                "ok": False,
                "capability": "file.read",
                "reason": "MISSING_PATH",
            }
        policy_dec = self.policy_engine.evaluate_path(p, is_write=False)
        if not policy_dec.allowed:
            self._log(f"file.read policy blocked: {policy_dec.reason}")
            self._emit_event(
                "path_blocked",
                task_name="file.read",
                node_name="file.read",
                detail={"path": str(p), "policy": policy_dec.to_dict()},
            )
            return {
                "ok": False,
                "capability": "file.read",
                "reason": policy_dec.reason,
                "policy": policy_dec.to_dict(),
                "path": str(p),
            }
        if not p.exists() or not p.is_file():
            return {
                "ok": False,
                "capability": "file.read",
                "reason": "FILE_NOT_FOUND",
                "path": str(p),
            }

        req_max = options.get("max_bytes", self.max_read_bytes)
        limit = max(1, min(int(req_max), self.max_read_bytes))
        encoding = str(options.get("encoding", "utf-8"))

        with p.open("rb") as fh:
            raw = fh.read(limit + 1)

        truncated = len(raw) > limit
        chunk = raw[:limit]
        content = chunk.decode(encoding, errors="replace")
        return {
            "ok": True,
            "capability": "file.read",
            "path": str(p),
            "content": content,
            "bytes_read": len(chunk),
            "max_bytes": limit,
            "truncated": truncated,
        }

    def _run_csv_inspect(self, options: dict[str, Any]) -> dict[str, Any]:
        p = self._resolve_path(options.get("path"))
        if p is None:
            return {
                "ok": False,
                "capability": "file.csv_inspect",
                "reason": "MISSING_PATH",
            }
        policy_dec = self.policy_engine.evaluate_path(p, is_write=False)
        if not policy_dec.allowed:
            self._log(f"file.csv_inspect policy blocked: {policy_dec.reason}")
            self._emit_event(
                "path_blocked",
                task_name="file.csv_inspect",
                node_name="file.csv_inspect",
                detail={"path": str(p), "policy": policy_dec.to_dict()},
            )
            return {
                "ok": False,
                "capability": "file.csv_inspect",
                "reason": policy_dec.reason,
                "policy": policy_dec.to_dict(),
                "path": str(p),
            }
        if not p.exists() or not p.is_file():
            return {
                "ok": False,
                "capability": "file.csv_inspect",
                "reason": "FILE_NOT_FOUND",
                "path": str(p),
            }

        delimiter = str(options.get("delimiter", ",")) or ","
        sample_limit = max(0, int(options.get("sample_rows", 5)))
        encoding = str(options.get("encoding", "utf-8-sig"))
        req_max = options.get("max_bytes", self.max_csv_bytes)
        limit = max(1, min(int(req_max), self.max_csv_bytes))

        with p.open("rb") as fh:
            raw = fh.read(limit + 1)

        truncated = len(raw) > limit
        chunk = raw[:limit]
        text = chunk.decode(encoding, errors="replace")
        if truncated and "\n" in text:
            text = text.rsplit("\n", 1)[0]

        headers: list[str] = []
        row_count = 0
        samples: list[list[str]] = []

        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter[0])
        for idx, row in enumerate(reader):
            if idx == 0:
                headers = list(row)
                continue
            row_count += 1
            if len(samples) < sample_limit:
                samples.append(list(row))

        return {
            "ok": True,
            "capability": "file.csv_inspect",
            "path": str(p),
            "headers": headers,
            "column_count": len(headers),
            "row_count": row_count,
            "sample_rows": samples,
            "bytes_read": len(chunk),
            "max_bytes": limit,
            "truncated": truncated,
        }

    def run_skill(self, skill_name: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(options or {})
        cap = skill_name.strip().lower()
        self._active_task = cap
        self._state = "RUNNING"
        self._push_node(cap)

        try:
            if cap == "terminal.run":
                res = self._run_terminal(opts)
            elif cap == "file.exists":
                res = self._run_file_exists(opts)
            elif cap == "file.read":
                res = self._run_file_read(opts)
            elif cap == "file.csv_inspect":
                res = self._run_csv_inspect(opts)
            else:
                res = {
                    "ok": False,
                    "capability": cap,
                    "reason": f"CAPABILITY_NOT_SUPPORTED:{cap}:{self.name}",
                }
        finally:
            self._state = "IDLE"

        return res

    def stop_skill(self) -> dict[str, Any]:
        self._state = "STOPPED"
        self._active_task = ""
        self._log("stop_skill()")
        return {"ok": True, "adapter": self.name, "state": self._state}

    def poll_events(self) -> list[AdapterEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def get_status(self) -> AdapterStatus:
        return AdapterStatus(
            adapter=self.name,
            state=self._state,
            active_task=self._active_task,
            last_node=self._last_nodes[-1] if self._last_nodes else "",
            last_5_nodes=list(self._last_nodes),
            supports_background=True,
            pid=None,
        )

    def tail_logs(self, lines: int = 80) -> list[str]:
        n = max(1, int(lines))
        return list(self._logs[-n:])


__all__ = [
    "CliCapabilityAdapter",
    "DEFAULT_ALLOWED_COMMANDS",
    "DEFAULT_MAX_CSV_INSPECT_BYTES",
]
