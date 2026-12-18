"""Game automation backends and config-driven backend factory."""

from __future__ import annotations

from ..profile import BackendConfig
from .maa_backend import MaaFrameworkBackend
from .ok_mcp_backend import OkMcpBackend, parse_mcp_http_body
from .protocol import BackendTaskResult, GameBackendProtocol
from .rpc_shim_backend import GenericRpcShimBackend
from .win32_local_backend import InMemoryMockBackend, Win32LocalBackend


def build_backend_from_config(cfg: BackendConfig) -> GameBackendProtocol:
    """Instantiate a :class:`GameBackendProtocol` implementation from a :class:`BackendConfig`."""
    if cfg.kind == "maa":
        return MaaFrameworkBackend(config=cfg)
    if cfg.kind == "ok_mcp":
        return OkMcpBackend(config=cfg)
    if cfg.kind == "rpc_shim":
        return GenericRpcShimBackend(config=cfg)
    if cfg.kind == "win32_local":
        return Win32LocalBackend(config=cfg)
    if cfg.kind == "mock":
        return InMemoryMockBackend(
            name=cfg.name or "mock",
            initial_screen=str(cfg.extra.get("initial_screen", "title")),
            silent_noop_mode=bool(cfg.extra.get("silent_noop_mode", False)),
            visual_conflict_mode=bool(cfg.extra.get("visual_conflict_mode", False)),
            cold_restart_rollback_mode=bool(cfg.extra.get("cold_restart_rollback_mode", False)),
            curtain_ticks=int(cfg.extra.get("curtain_ticks", 0)),
        )
    raise ValueError(f"Unsupported backend kind: {cfg.kind!r}")


__all__ = [
    "BackendTaskResult",
    "GameBackendProtocol",
    "GenericRpcShimBackend",
    "InMemoryMockBackend",
    "MaaFrameworkBackend",
    "OkMcpBackend",
    "Win32LocalBackend",
    "build_backend_from_config",
    "parse_mcp_http_body",
]
