"""Mini-RPG Client-Server Arena pilot benchmark for Patchwork-Use v0.1.4.

Demonstrates strict isolation between:
- Black-Box Player Agent (PatchworkRuntime + @capability SPI + 480x320 RGB viewport)
- Authoritative Localhost HTTP + SQLite WAL Game Server
- White-Box Independent Oracle (ReadOnlySqliteObserver ?mode=ro + 4-stage ladder)
"""

from __future__ import annotations

from .client import ArenaViewportClient, BlackBoxPlayerView, ButtonRect
from .contract_skills import ContractSkill, ContractSkillRunner, FailureMemoryStore
from .oracle import DefectRecord, GameOracle, OracleEvaluation
from .server import MiniRpgServer, ScenarioKind, ServerConfig

__all__ = [
    "ArenaViewportClient",
    "BlackBoxPlayerView",
    "ButtonRect",
    "ContractSkill",
    "ContractSkillRunner",
    "DefectRecord",
    "FailureMemoryStore",
    "GameOracle",
    "MiniRpgServer",
    "OracleEvaluation",
    "ScenarioKind",
    "ServerConfig",
]
