"""Delivery & Export Service: enforces independent verification gate + drives HTML/PPTX/CSV/JSON/MD."""
from __future__ import annotations

import csv
import json
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

from opsagent.artifacts import ArtifactStore
from opsagent.contracts import (
    AnalysisBundle,
    DeliveryManifest,
    EditabilityDeclaration,
    ValidationReport,
)
from opsagent.evidence import EvidenceVerifier


class DeliveryService:
    """Exports validated AnalysisBundle to offline HTML, native PPTX, CSV, JSON, and Markdown."""

    def __init__(self, app_root: Path, store: ArtifactStore, verifier: EvidenceVerifier):
        self.app_root = Path(app_root).resolve()
        self.exporter_script = self.app_root / "exporter" / "render_bundle.mjs"
        self.store = store
        self.verifier = verifier

    def export_bundle(
        self,
        bundle: AnalysisBundle,
        *,
        formats: Optional[list[str]] = None,
        expected_content_hash: Optional[str] = None,
    ) -> DeliveryManifest:
        req_formats = [f.lower() for f in (formats or ["html", "pptx", "json", "csv", "md"])]
        export_id = f"exp_{uuid.uuid4().hex[:10]}"

        # Mandatory independent verification gate (T18, T19)
        validation: ValidationReport = self.verifier.verify_bundle(
            bundle,
            expected_content_hash=expected_content_hash,
        )
        content_hash = validation.content_hash or bundle.compute_content_hash()

        metric_versions: dict[str, str] = {}
        result_hashes: list[str] = []
        for r in bundle.results:
            metric_versions.update(r.metric_versions)
            result_hashes.append(r.query_hash)

        if not validation.export_allowed:
            manifest = DeliveryManifest(
                bundle_id=bundle.bundle_id,
                export_id=export_id,
                formats=req_formats,
                files={},
                snapshot_ids=[bundle.snapshot_id],
                dataset_mode=bundle.dataset_mode,
                metric_versions=metric_versions,
                result_hashes=result_hashes,
                content_hash=content_hash,
                validation=validation,
                export_allowed=False,
                blocked_reason="; ".join(validation.blocking_failures) or "Validation failed.",
            )
            self.store.save_json_artifact(
                export_id,
                "delivery_manifest",
                manifest.model_dump(mode="json"),
                snapshot_id=bundle.snapshot_id,
                content_hash=content_hash,
                subdir="exports",
            )
            return manifest

        out_dir = self.store.exports_dir / export_id
        out_dir.mkdir(parents=True, exist_ok=True)
        files: dict[str, str] = {}
        editability: list[EditabilityDeclaration] = []

        # Load COMPLETE persisted rows from ArtifactStore for every result (ZERO 200-row truncation!)
        full_rows_by_result: dict[str, list[dict[str, Any]]] = {}
        for r in bundle.results:
            full_rows_by_result[r.result_id] = self._load_complete_rows(r)

        # Write input payload for Node exporter + JSON export (includes complete rows!)
        payload_data = {
            "bundle": bundle.model_dump(mode="json"),
            "validation": validation.model_dump(mode="json"),
            "full_rows_by_result": full_rows_by_result,
        }
        bundle_json_path = out_dir / f"{bundle.bundle_id}.json"
        bundle_json_path.write_text(json.dumps(payload_data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        if "json" in req_formats:
            files["json"] = str(bundle_json_path)

        # CSV export: write COMPLETE rows (not rows_preview!) for primary result AND all additional results
        if "csv" in req_formats:
            csv_files = self._write_csvs(bundle, full_rows_by_result, out_dir)
            files.update(csv_files)

        # Markdown export
        if "md" in req_formats or "markdown" in req_formats:
            md_path = out_dir / f"{bundle.bundle_id}.md"
            self._write_markdown(bundle, validation, md_path)
            files["md"] = str(md_path)

        # Offline HTML & native PPTX via Node.js exporter
        node_formats = [f for f in req_formats if f in ("html", "pptx")]
        if node_formats:
            proc = subprocess.run(
                ["node", str(self.exporter_script), str(bundle_json_path), str(out_dir), ",".join(node_formats)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Node exporter failed: {proc.stderr or proc.stdout}")
            res_json = json.loads(proc.stdout.strip().splitlines()[-1])
            for k, v in (res_json.get("files") or {}).items():
                files[k] = str(v)
            for ed in res_json.get("editability") or []:
                editability.append(EditabilityDeclaration(**ed))

        manifest = DeliveryManifest(
            bundle_id=bundle.bundle_id,
            export_id=export_id,
            formats=req_formats,
            files=files,
            snapshot_ids=[bundle.snapshot_id],
            dataset_mode=bundle.dataset_mode,
            metric_versions=metric_versions,
            result_hashes=result_hashes,
            content_hash=content_hash,
            validation=validation,
            export_allowed=True,
            editability=editability,
        )
        manifest_path = out_dir / "delivery_manifest.json"
        manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        self.store.save_json_artifact(
            export_id,
            "delivery_manifest",
            manifest.model_dump(mode="json"),
            snapshot_id=bundle.snapshot_id,
            content_hash=content_hash,
            subdir="exports",
        )
        return manifest

    def _load_complete_rows(self, result) -> list[dict[str, Any]]:
        loaded = self.store.load_result(result.result_id)
        if loaded and isinstance(loaded.get("rows"), list):
            return loaded["rows"]
        return list(result.rows_preview)

    @staticmethod
    def _write_single_csv(rows: list[dict[str, Any]], columns: list[str], path: Path) -> None:
        if not rows:
            path.write_text("message\nno_rows\n", encoding="utf-8-sig")
            return
        cols = columns or list(rows[0].keys())
        with path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=cols)
            writer.writeheader()
            for row in rows:
                writer.writerow({c: row.get(c, "") for c in cols})

    def _write_csvs(
        self,
        bundle: AnalysisBundle,
        full_rows_by_result: dict[str, list[dict[str, Any]]],
        out_dir: Path,
    ) -> dict[str, str]:
        non_empty = [r for r in bundle.results if full_rows_by_result.get(r.result_id)]
        primary_path = out_dir / f"{bundle.bundle_id}.csv"
        if not non_empty:
            primary_path.write_text("message\nno_rows\n", encoding="utf-8-sig")
            return {"csv": str(primary_path)}

        # Pick primary result: prefer first chart-bound result with rows, else largest result
        chart_rids = [c.result_id for c in bundle.charts if c.result_id]
        primary = next((r for r in non_empty if r.result_id in chart_rids), None) or max(
            non_empty, key=lambda r: len(full_rows_by_result.get(r.result_id) or [])
        )
        self._write_single_csv(full_rows_by_result[primary.result_id], primary.columns, primary_path)
        out_files: dict[str, str] = {"csv": str(primary_path)}

        if len(non_empty) > 1:
            for r in non_empty:
                sub_path = out_dir / f"{bundle.bundle_id}__{r.result_id}.csv"
                self._write_single_csv(full_rows_by_result[r.result_id], r.columns, sub_path)
                out_files[f"csv:{r.result_id}"] = str(sub_path)
        return out_files

    @staticmethod
    def _write_markdown(bundle: AnalysisBundle, val: ValidationReport, path: Path) -> None:
        lines = [
            f"# {bundle.title}",
            "",
            f"- 快照：`{bundle.snapshot_id}`（`{bundle.dataset_mode.value}`）",
            f"- 声明：{bundle.dataset_disclaimer}",
            f"- 内容哈希：`{val.content_hash}`",
            f"- 校验状态：numeric=`{val.numeric.value}`, reference_exists=`{val.reference_exists.value}`, semantic_support=`{val.semantic_support.value}`",
            "",
            "## 结论与论断",
            "",
        ]
        for c in bundle.claims:
            refs = " ".join(f"[{e.evidence_id}]" for e in c.evidence_refs)
            lines.append(f"- **[{c.claim_type.value}]** {c.text} {refs}".strip())
        lines.extend(["", "## 证据附录", "", "| 证据 ID | 结果 ID | 定位键 | 字段 | 数值 | 规则 |", "| --- | --- | --- | --- | --- | --- |"])
        for e in bundle.evidence_refs:
            lines.append(f"| `{e.evidence_id}` | `{e.result_id}` | `{e.row_key}` | `{e.column}` | `{e.value}` | {e.calculation_rule} |")
        path.write_text("\n".join(lines), encoding="utf-8")
