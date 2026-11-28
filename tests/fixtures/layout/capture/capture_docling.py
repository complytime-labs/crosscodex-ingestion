"""Capture a PDF's DoclingDocument for the layout-repair and document-mapping specs.

Usage: python capture_docling.py [--pdf-backend docling_parse|pypdfium2] <pdf> <case dir>

Writes `<case dir>/docling.json` (`doc.export_to_dict()`), `<case dir>/export.md`
(`doc.export_to_markdown()`) and `<case dir>/capture.json` (`{"pdf_backend": ...}`, the backend used). The
converter is the worker's own, `converter.build_document_converter("pdf", ...)`, so a capture converts as the
worker does for a mapping with that `document.pdf_backend` (docling_parse, the default, is also the fallback's).
Set DOCLING_ARTIFACTS_PATH to the models directory (task test:models). Like the worker, which runs with
HF_HUB_OFFLINE=1 in its environment, the script sets HF_HUB_OFFLINE=1 before importing Docling, so no model is
fetched from the network. Any status other than SUCCESS fails the capture, as it fails the worker.
"""

import argparse
import json
import os
from pathlib import Path

# Set before Docling (and huggingface_hub) is imported: the hub reads it at import time.
os.environ["HF_HUB_OFFLINE"] = "1"

from docling.datamodel.base_models import ConversionStatus

from crosscodex_ingestion.converter import build_document_converter
from crosscodex_ingestion.html_backend import html_backend_for


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture a PDF's DoclingDocument for the layout specs.")
    parser.add_argument("--pdf-backend", choices=["docling_parse", "pypdfium2"], default="docling_parse")
    parser.add_argument("source", type=Path, help="the PDF to convert")
    parser.add_argument("case_dir", type=Path, help="the case directory to write")
    args = parser.parse_args()
    artifacts_path = os.environ.get("DOCLING_ARTIFACTS_PATH")
    if not artifacts_path:
        parser.exit(2, "DOCLING_ARTIFACTS_PATH is not set: point it at the models directory (task test:models).\n")
    # The HTML backend is unused for a PDF; the builder needs one for its HTML format option.
    converter = build_document_converter("pdf", artifacts_path, html_backend_for([]), args.pdf_backend)
    result = converter.convert(args.source, raises_on_error=False)
    if result.status != ConversionStatus.SUCCESS:
        errors = "".join(f"\n{error.error_message}" for error in result.errors)
        parser.exit(1, f"conversion of {args.source} ended with status {result.status}{errors}\n")
    doc = result.document
    args.case_dir.mkdir(parents=True, exist_ok=True)
    (args.case_dir / "docling.json").write_text(
        json.dumps(doc.export_to_dict(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (args.case_dir / "export.md").write_text(doc.export_to_markdown(), encoding="utf-8")
    (args.case_dir / "capture.json").write_text(
        json.dumps({"pdf_backend": args.pdf_backend}, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
