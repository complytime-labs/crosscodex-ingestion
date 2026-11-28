#!/usr/bin/env python3
"""Generate test document fixtures for integration tests."""

from pathlib import Path

from docx import Document
from fpdf import FPDF


def generate_pdf() -> None:
    """Generate sample PDF of body-text paragraphs only.

    No headings, tables or numbered lines: the fallback structurer must find nothing. A bold heading
    line would leave the result to Docling's layout model, which labels it a heading on some CPUs only.
    """
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(
        w=0,
        text=(
            "Organizations shall implement access control mechanisms that enforce "
            "the principle of least privilege. Access shall be granted based on "
            "roles and responsibilities, with periodic reviews to ensure continued necessity."
        ),
    )
    pdf.ln(5)

    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(
        w=0,
        text=(
            "All access events must be logged and monitored. Audit logs shall include "
            "user identification, timestamp, resource accessed, and action performed. "
            "Logs must be retained for a minimum of 90 days and protected from tampering."
        ),
    )

    output_path = Path(__file__).parent / "documents" / "sample.pdf"
    pdf.output(output_path)
    print(f"Generated: {output_path}")


def generate_docx() -> None:
    """Generate sample DOCX with headings and paragraphs."""
    doc = Document()
    doc.add_heading("Section One: Access Control", level=1)
    doc.add_paragraph(
        "Organizations shall implement access control mechanisms that enforce "
        "the principle of least privilege. Access shall be granted based on "
        "roles and responsibilities, with periodic reviews to ensure continued necessity."
    )

    doc.add_heading("Section Two: Audit Logging", level=1)
    doc.add_paragraph(
        "All access events must be logged and monitored. Audit logs shall include "
        "user identification, timestamp, resource accessed, and action performed. "
        "Logs must be retained for a minimum of 90 days and protected from tampering."
    )

    output_path = Path(__file__).parent / "documents" / "sample.docx"
    doc.save(output_path)
    print(f"Generated: {output_path}")


def generate_numbered_docx() -> None:
    """Generate a DOCX whose numbered headings and lines a document mapping reads (headings and lines rules).

    Requirement lines start with their ID; the unnumbered paragraph after 1.2 continues its text.
    """
    doc = Document()
    doc.add_heading("1 Access Control", level=1)
    doc.add_paragraph("1.1 Define the types of system accounts allowed and prohibited.")
    doc.add_paragraph("1.2 Review accounts for compliance with account management requirements.")
    doc.add_paragraph("Reviews are recorded and kept for one year.")
    doc.add_heading("2 Audit Logging", level=1)
    doc.add_paragraph("2.1 Log access events with user identification and timestamp.")

    output_path = Path(__file__).parent / "documents" / "numbered-lines.docx"
    doc.save(output_path)
    print(f"Generated: {output_path}")


if __name__ == "__main__":
    generate_pdf()
    generate_docx()
    generate_numbered_docx()
