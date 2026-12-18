"""Zero-dependency MacroGraph execution engine and visual/semantic recognizers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._lazy import attach_lazy

if TYPE_CHECKING:
    from .engine import (
        MacroActionSpec,
        MacroGraph,
        MacroNode,
        MacroRunResult,
        MacroRunner,
        MacroSkillAdapter,
        WaitFreezeSpec,
    )
    from .recognizers import (
        ColorMatchRecognizer,
        DirectHitRecognizer,
        FeatureMatchRecognizer,
        LogicalAndRecognizer,
        LogicalOrRecognizer,
        MockOcrBackend,
        MockUiaProvider,
        OcrBackend,
        OcrBox,
        OcrRecognizer,
        PywinautoUiaProvider,
        RapidOcrBackend,
        RecognitionHit,
        Recognizer,
        SpatialRelation,
        TemplateMatchRecognizer,
        UiaElement,
        UiaProvider,
        UiaRecognizer,
        VlmDecisionRecognizer,
        WinRtOcrBackend,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "MacroActionSpec": (".engine", "MacroActionSpec"),
    "MacroGraph": (".engine", "MacroGraph"),
    "MacroNode": (".engine", "MacroNode"),
    "MacroRunResult": (".engine", "MacroRunResult"),
    "MacroRunner": (".engine", "MacroRunner"),
    "MacroSkillAdapter": (".engine", "MacroSkillAdapter"),
    "WaitFreezeSpec": (".engine", "WaitFreezeSpec"),
    "ColorMatchRecognizer": (".recognizers", "ColorMatchRecognizer"),
    "DirectHitRecognizer": (".recognizers", "DirectHitRecognizer"),
    "FeatureMatchRecognizer": (".recognizers", "FeatureMatchRecognizer"),
    "LogicalAndRecognizer": (".recognizers", "LogicalAndRecognizer"),
    "LogicalOrRecognizer": (".recognizers", "LogicalOrRecognizer"),
    "MockOcrBackend": (".recognizers", "MockOcrBackend"),
    "MockUiaProvider": (".recognizers", "MockUiaProvider"),
    "OcrBackend": (".recognizers", "OcrBackend"),
    "OcrBox": (".recognizers", "OcrBox"),
    "OcrRecognizer": (".recognizers", "OcrRecognizer"),
    "PywinautoUiaProvider": (".recognizers", "PywinautoUiaProvider"),
    "RapidOcrBackend": (".recognizers", "RapidOcrBackend"),
    "RecognitionHit": (".recognizers", "RecognitionHit"),
    "Recognizer": (".recognizers", "Recognizer"),
    "SpatialRelation": (".recognizers", "SpatialRelation"),
    "TemplateMatchRecognizer": (".recognizers", "TemplateMatchRecognizer"),
    "UiaElement": (".recognizers", "UiaElement"),
    "UiaProvider": (".recognizers", "UiaProvider"),
    "UiaRecognizer": (".recognizers", "UiaRecognizer"),
    "VlmDecisionRecognizer": (".recognizers", "VlmDecisionRecognizer"),
    "WinRtOcrBackend": (".recognizers", "WinRtOcrBackend"),
}

__getattr__, __dir__ = attach_lazy(__name__, globals(), _EXPORTS)

__all__ = [
    "ColorMatchRecognizer",
    "DirectHitRecognizer",
    "FeatureMatchRecognizer",
    "LogicalAndRecognizer",
    "LogicalOrRecognizer",
    "MacroActionSpec",
    "MacroGraph",
    "MacroNode",
    "MacroRunResult",
    "MacroRunner",
    "MacroSkillAdapter",
    "MockOcrBackend",
    "MockUiaProvider",
    "OcrBackend",
    "OcrBox",
    "OcrRecognizer",
    "PywinautoUiaProvider",
    "RapidOcrBackend",
    "RecognitionHit",
    "Recognizer",
    "SpatialRelation",
    "TemplateMatchRecognizer",
    "UiaElement",
    "UiaProvider",
    "UiaRecognizer",
    "VlmDecisionRecognizer",
    "WaitFreezeSpec",
    "WinRtOcrBackend",
]
