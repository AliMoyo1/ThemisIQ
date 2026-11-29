"""
ARIA module -- policy markdown to DOCX.

build_policy_docx() turns a policy's markdown into a Word document. The
look of a template is applied separately by policy_design_renderer from an
approved design profile; the old merger that kept a template's own body
(and so its sample text) was removed in the template design build
(plans/2026-11-aria-template-build-ledger.md).
"""
from __future__ import annotations

import re

from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH


def _sanitise(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text)).strip()


def build_policy_docx(
    content: str,
    org_name: str = "",
    doc_heading: str = "",
    control_label: str = "",
    include_preamble: bool = True,
) -> Document:
    """Parse policy markdown into a python-docx Document.

    Extracted from routes.py's export_word (PLAN-35 T03), which owns the
    only prior copy of this parser. include_preamble=True reproduces
    export_word's exact prior behavior: a centered org-name heading (level
    0) plus a control-label heading (level 1) before the parsed content --
    used for the standalone Word export, which has no branding template of
    its own to supply a cover. include_preamble=False is the authoring
    path: policy_design_renderer adds the cover from the draft's governed
    details, so the generated body starts directly with real content.

    doc_heading, when given, is used as the level-0 heading instead of
    org_name (kept as a separate parameter for callers that already have a
    document title rather than an organisation name).
    """
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)

    if include_preamble:
        heading = doc.add_heading(_sanitise(doc_heading or org_name) or "Policy Document", level=0)
        heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if control_label:
            sub = doc.add_heading(_sanitise(control_label), level=1)
            sub.alignment = WD_ALIGN_PARAGRAPH.LEFT
        doc.add_paragraph("")

    def _add_formatted_runs(paragraph, text):
        """Parse inline markdown (bold, italic) into Word runs."""
        parts = re.split(r'(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|\*[^*]+\*)', text)
        for part in parts:
            if not part:
                continue
            if part.startswith("***") and part.endswith("***"):
                run = paragraph.add_run(part[3:-3])
                run.bold = True
                run.italic = True
            elif part.startswith("**") and part.endswith("**"):
                run = paragraph.add_run(part[2:-2])
                run.bold = True
            elif part.startswith("*") and part.endswith("*"):
                run = paragraph.add_run(part[1:-1])
                run.italic = True
            else:
                paragraph.add_run(part)

    # XML-invalid control characters would otherwise raise inside
    # python-docx (or silently corrupt the saved package); strip them the
    # same way _sanitise() already does for template metadata fields, but
    # per-line so legitimate newlines between lines are preserved.
    clean_content = "\n".join(_sanitise(line) for line in content.splitlines())

    lines = clean_content.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].rstrip()

        if stripped.startswith("### "):
            doc.add_heading(stripped[4:], level=3)
        elif stripped.startswith("## "):
            doc.add_heading(stripped[3:], level=2)
        elif stripped.startswith("# "):
            doc.add_heading(stripped[2:], level=1)
        elif stripped.startswith("- ") or stripped.startswith("* "):
            p = doc.add_paragraph(style="List Bullet")
            _add_formatted_runs(p, stripped[2:])
        elif re.match(r'^\d+[\.\)]\s', stripped):
            p = doc.add_paragraph(style="List Number")
            _add_formatted_runs(p, re.sub(r'^\d+[\.\)]\s', '', stripped))
        elif stripped.startswith("|") and stripped.endswith("|"):
            table_lines = []
            while i < len(lines) and lines[i].rstrip().startswith("|") and lines[i].rstrip().endswith("|"):
                row_text = lines[i].rstrip()
                if not re.match(r'^\|[\s\-:|]+\|$', row_text):
                    cells = [c.strip() for c in row_text.strip("|").split("|")]
                    table_lines.append(cells)
                i += 1
            if table_lines:
                cols = max(len(r) for r in table_lines)
                tbl = doc.add_table(rows=len(table_lines), cols=cols, style="Table Grid")
                for ri, row_cells in enumerate(table_lines):
                    for ci, cell_text in enumerate(row_cells):
                        if ci < cols:
                            cell = tbl.cell(ri, ci)
                            cell.text = ""
                            p = cell.paragraphs[0]
                            _add_formatted_runs(p, cell_text)
                            if ri == 0:
                                for run in p.runs:
                                    run.bold = True
            continue
        elif stripped == "":
            doc.add_paragraph("")
        else:
            p = doc.add_paragraph()
            _add_formatted_runs(p, stripped)

        i += 1

    return doc
