"""Runnable Example 02: PlaywrightAdapter (mock DOM -> SoM) + SkillCompiler CSV export & MAA export.

Demonstrates:
1. Using PlaywrightAdapter with an injected mock DOM page to extract real SomBox overlays.
2. Recording a web form fill + CSV report export trajectory and compiling it via SkillCompiler.
3. Replaying deterministically to write a real temp .csv file and verifying it with OutcomeVerifier
   (file_exists + csv_columns: ["id", "name", "amount"]).
4. Exporting the verified skill to a MaaFramework Pipeline v2 JSON dict and validating its nodes.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from PIL import Image, ImageDraw

from patchwork_use.adapters.playwright_adapter import PlaywrightAdapter, PlaywrightConfig
from patchwork_use.skills import (
    ConditionSpec,
    ResolverSpec,
    SkillCompiler,
    SkillExecutor,
    SkillStep,
    TrajectoryRecorder,
)


class _MockLocator:
    def __init__(self, page: _MockDomPage, selector: str) -> None:
        self._page = page
        self._selector = selector

    def fill(self, value: str) -> None:
        self._page.filled_values[self._selector] = value

    def click(self) -> None:
        self._page.clicked_selectors.append(self._selector)
        if "export" in self._selector and self._page.export_csv_path is not None:
            out = self._page.export_csv_path
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["id", "name", "amount"])
                writer.writerow(["101", "Alpha Widget", "42.50"])
                writer.writerow(["102", "Beta Widget", "89.00"])


class _MockDomPage:
    """Offline mock Playwright page supporting goto, locator, evaluate, and screenshot."""

    def __init__(self) -> None:
        self.url: str = "about:blank"
        self.filled_values: dict[str, str] = {}
        self.clicked_selectors: list[str] = []
        self.export_csv_path: Path | None = None

    def goto(self, url: str) -> None:
        self.url = url

    def locator(self, selector: str) -> _MockLocator:
        return _MockLocator(self, selector)

    def evaluate(self, _expr: str) -> list[dict[str, Any]]:
        return [
            {"label": "Report Query", "tag": "input", "role": "textbox", "x1": 120, "y1": 120, "x2": 520, "y2": 168},
            {"label": "Export CSV", "tag": "button", "role": "button", "x1": 560, "y1": 120, "x2": 720, "y2": 168},
        ]

    def screenshot(self, *, type: str = "png") -> bytes:  # noqa: A002
        _ = type
        img = Image.new("RGB", (1280, 720), (20, 24, 34))
        draw = ImageDraw.Draw(img)
        draw.rectangle([120, 120, 520, 168], fill=(34, 42, 60), outline=(170, 185, 210), width=2)
        draw.rectangle([560, 120, 720, 168], fill=(38, 130, 95), outline=(220, 245, 235), width=2)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pw_distill_02_") as tmp_dir_str:
        work_dir = Path(tmp_dir_str)
        sample_url = "https://reports.example.local/sales"
        sample_query = "region:north"
        sample_csv = work_dir / "initial_sales.csv"
        replay_csv = work_dir / "replayed_sales.csv"

        mock_page = _MockDomPage()
        adapter = PlaywrightAdapter(
            PlaywrightConfig(viewport=(1280, 720), dry_run=False),
            page=mock_page,
        )
        attach_res = adapter.attach(dry_run=False)
        nav_res = adapter.run_skill("navigate", {"url": sample_url})
        pkt = adapter.grab_frame_som()
        assert pkt is not None

        # Record trajectory using DOM selectors extracted from the page
        recorder = TrajectoryRecorder()
        recorder.record(
            "navigate",
            step_id="navigate_report",
            params={"url": sample_url},
        )
        recorder.record(
            "fill_selector",
            step_id="fill_query",
            target_id="query_input",
            target_desc="Sales report query input",
            x_norm=250,
            y_norm=200,
            params={"selector": "input[name='query']", "value": sample_query},
            frame_before=pkt.image,
            dom_selector="input[name='query']",
            ocr_text="Report Query",
            used_cloud_grounding=True,
        )
        recorder.record(
            "click_selector",
            step_id="click_export_csv",
            target_id="export_csv_btn",
            target_desc="Export CSV button",
            x_norm=500,
            y_norm=200,
            params={"selector": "button[data-testid='export-csv']"},
            frame_before=pkt.image,
            dom_selector="button[data-testid='export-csv']",
            ocr_text="Export CSV",
            used_cloud_grounding=True,
        )

        compiler = SkillCompiler()
        skill = compiler.compile(
            skill_id="distilled_web_csv_export",
            name="Distilled Web Form & CSV Export",
            steps=recorder.steps,
            parameter_map={
                sample_url: "report_url",
                sample_query: "query",
                str(sample_csv): "output_csv_path",
            },
            preconditions=[ConditionSpec(kind="dom_selector_visible", params={"selector": "body"})],
            postconditions=[
                ConditionSpec(kind="file_exists", params={"path": str(sample_csv)}),
                ConditionSpec(
                    kind="csv_columns",
                    params={
                        "path": str(sample_csv),
                        "expected_columns": ["id", "name", "amount"],
                        "min_rows": 2,
                    },
                ),
            ],
            assets_dir=work_dir / "templates",
            app_scope="browser",
            description="Distilled Playwright form fill and CSV export skill.",
            tags=["browser", "playwright", "csv"],
        )

        def _resolver_fn(
            _step: SkillStep,
            resolver: ResolverSpec,
            _ctx: dict[str, Any],
        ) -> dict[str, Any] | None:
            if resolver.type == "dom":
                return {"resolver": "dom", "selector": str(resolver.params.get("selector", ""))}
            return None

        def _step_runner(
            step: SkillStep,
            _target: dict[str, Any] | None,
            ctx: dict[str, Any],
        ) -> bool:
            mock_page.export_csv_path = Path(str(ctx["output_csv_path"]))
            res = adapter.run_skill(step.action, step.params)
            return bool(res.get("ok"))

        executor = SkillExecutor(step_runner=_step_runner, resolver_fn=_resolver_fn)
        verify_res = executor.verify_and_promote(
            skill,
            params={
                "report_url": "https://reports.example.local/q4",
                "query": "status:closed",
                "output_csv_path": str(replay_csv),
            },
            context={
                "visible_selectors": {"body"},
                "output_csv_path": str(replay_csv),
            },
        )

        # Export to MaaFramework Pipeline v2 JSON and validate structure
        maa_pipeline = compiler.export_to_maa_pipeline(
            skill,
            params={
                "report_url": "https://reports.example.local/q4",
                "query": "status:closed",
                "output_csv_path": str(replay_csv),
            },
        )
        maa_valid = (
            isinstance(maa_pipeline, dict)
            and set(maa_pipeline.keys()) == {"navigate_report", "fill_query", "click_export_csv"}
            and all(isinstance(v, dict) and "recognition" in v and "action" in v for v in maa_pipeline.values())
        )

        ok = bool(
            attach_res.get("ok")
            and nav_res.get("ok")
            and len(pkt.som_boxes) == 2
            and verify_res.ok
            and skill.status == "verified"
            and verify_res.cloud_calls == 0
            and replay_csv.is_file()
            and maa_valid
        )

        summary = {
            "ok": ok,
            "example": "distill_02_web_form_and_csv_export",
            "adapter": adapter.name,
            "som_box_count": len(pkt.som_boxes),
            "skill_id": skill.skill_id,
            "skill_status": skill.status,
            "cloud_calls_replay": verify_res.cloud_calls,
            "csv_columns_verified": ["id", "name", "amount"],
            "maa_pipeline_nodes": sorted(maa_pipeline.keys()),
            "maa_pipeline_valid": maa_valid,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
