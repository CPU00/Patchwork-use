"""Verified Skill schema, OutcomeVerifier, SkillCompiler, SkillExecutor, and SkillRegistry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .compiler import (
        CloudGroundingFn,
        ResolverFn,
        SkillCompiler,
        SkillExecutionResult,
        SkillExecutor,
        SkillRegistry,
        StepRunnerFn,
        TrajectoryRecorder,
        TrajectoryStep,
    )
    from .schema import (
        ConditionKind,
        ConditionSpec,
        ResolverSpec,
        ResolverType,
        SkillLifecycle,
        SkillParameter,
        SkillStats,
        SkillStep,
        TargetBinding,
        VerifiedSkill,
        render_params,
    )
    from .verifier import (
        OutcomeVerificationReport,
        OutcomeVerifier,
        VerificationCheckResult,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "CloudGroundingFn": (".compiler", "CloudGroundingFn"),
    "ResolverFn": (".compiler", "ResolverFn"),
    "SkillCompiler": (".compiler", "SkillCompiler"),
    "SkillExecutionResult": (".compiler", "SkillExecutionResult"),
    "SkillExecutor": (".compiler", "SkillExecutor"),
    "SkillRegistry": (".compiler", "SkillRegistry"),
    "StepRunnerFn": (".compiler", "StepRunnerFn"),
    "TrajectoryRecorder": (".compiler", "TrajectoryRecorder"),
    "TrajectoryStep": (".compiler", "TrajectoryStep"),
    "ConditionKind": (".schema", "ConditionKind"),
    "ConditionSpec": (".schema", "ConditionSpec"),
    "ResolverSpec": (".schema", "ResolverSpec"),
    "ResolverType": (".schema", "ResolverType"),
    "SkillLifecycle": (".schema", "SkillLifecycle"),
    "SkillParameter": (".schema", "SkillParameter"),
    "SkillStats": (".schema", "SkillStats"),
    "SkillStep": (".schema", "SkillStep"),
    "TargetBinding": (".schema", "TargetBinding"),
    "VerifiedSkill": (".schema", "VerifiedSkill"),
    "render_params": (".schema", "render_params"),
    "OutcomeVerificationReport": (".verifier", "OutcomeVerificationReport"),
    "OutcomeVerifier": (".verifier", "OutcomeVerifier"),
    "VerificationCheckResult": (".verifier", "VerificationCheckResult"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "CloudGroundingFn",
    "ConditionKind",
    "ConditionSpec",
    "OutcomeVerificationReport",
    "OutcomeVerifier",
    "ResolverFn",
    "ResolverSpec",
    "ResolverType",
    "SkillCompiler",
    "SkillExecutionResult",
    "SkillExecutor",
    "SkillLifecycle",
    "SkillParameter",
    "SkillRegistry",
    "SkillStats",
    "SkillStep",
    "StepRunnerFn",
    "TargetBinding",
    "TrajectoryRecorder",
    "TrajectoryStep",
    "VerificationCheckResult",
    "VerifiedSkill",
    "render_params",
]
