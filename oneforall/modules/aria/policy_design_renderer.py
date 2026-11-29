"""
ARIA design renderer (plans/2026-11-aria-template-build-ledger.md).

Builds a fresh DOCX from a draft's own content and governed details, then gives it the look of an approved design
profile. It never opens the uploaded template: every word in the output comes from the draft, so a sample cover that
says "ISO 42001" cannot reach a PCI DSS document. The one picture it places is the logo named in the approved design,
as a clean PNG checked against that name. The old merger, which kept the sample's body, was removed.

render_policy() returns the document and a list of issues; an issue with blocking=True stops a build.
residue_issues() is the independent gate: it reads the finished document and refuses any framework name the draft did
not choose, outside the draft's own body text.
"""
from __future__ import annotations

import hashlib
import io
import re

from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor, Twips

from modules.aria.branding_engine import _sanitise, build_policy_docx

RENDERER_VERSION = 2  # 2: logo in header and on cover

_STYLE_BY_ROLE = {"body": "Normal", "title": "Title", "subtitle": "Subtitle", "heading_1": "Heading 1",
                  "heading_2": "Heading 2", "heading_3": "Heading 3", "caption": "Caption"}
_ALIGN = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER,
          "right": WD_ALIGN_PARAGRAPH.RIGHT, "both": WD_ALIGN_PARAGRAPH.JUSTIFY}
_THEME_FONT_ATTRS = ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme")
_REQUIRED = (("title", "Title"), ("doc_id", "Document ID"), ("version", "Version"))


def _style_role(style, spec: dict) -> None:
    font = style.font
    if "font" in spec:
        font.name = spec["font"]
        rfonts = style.element.rPr.find(qn("w:rFonts")) if style.element.rPr is not None else None
        if rfonts is not None:
            # A theme font attribute wins over the named font in Word; the profile names the font itself.
            for attr in _THEME_FONT_ATTRS:
                rfonts.attrib.pop(qn(attr), None)
            rfonts.set(qn("w:eastAsia"), spec["font"])
            rfonts.set(qn("w:cs"), spec["font"])
    if "size_half_points" in spec:
        font.size = Pt(spec["size_half_points"] / 2)
    if "color" in spec:
        font.color.rgb = RGBColor.from_string(spec["color"])
    if "bold" in spec:
        font.bold = spec["bold"]
    if "italic" in spec:
        font.italic = spec["italic"]
    fmt = style.paragraph_format
    if "space_before_twips" in spec:
        fmt.space_before = Twips(spec["space_before_twips"])
    if "space_after_twips" in spec:
        fmt.space_after = Twips(spec["space_after_twips"])
    if "align" in spec:
        fmt.alignment = _ALIGN[spec["align"]]


def _style_tables(document, table_spec: dict) -> None:
    colour = table_spec.get("border_color", "BFBFBF")
    size = str(table_spec.get("border_size_eighth_points", 4))
    fill = table_spec.get("header_fill")
    for table in document.tables:
        tbl_pr = table._tbl.tblPr
        for old in tbl_pr.findall(qn("w:tblBorders")):
            tbl_pr.remove(old)
        borders = OxmlElement("w:tblBorders")
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), size)
            el.set(qn("w:space"), "0")
            el.set(qn("w:color"), colour)
            borders.append(el)
        tbl_pr.append(borders)
        if fill and table.rows:
            for cell in table.rows[0].cells:
                tc_pr = cell._tc.get_or_add_tcPr()
                for old in tc_pr.findall(qn("w:shd")):
                    tc_pr.remove(old)
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), fill)
                tc_pr.append(shd)


def apply_profile(document, profile: dict) -> None:
    """Give an existing document the profile's page layout, styles and table look. Text is not touched."""
    page = profile["page"]
    for section in document.sections:
        section.page_width = Twips(page["width_twips"])
        section.page_height = Twips(page["height_twips"])
        margins = page["margins_twips"]
        section.top_margin, section.right_margin = Twips(margins["top"]), Twips(margins["right"])
        section.bottom_margin, section.left_margin = Twips(margins["bottom"]), Twips(margins["left"])
    for role, spec in profile.get("roles", {}).items():
        try:
            style = document.styles[_STYLE_BY_ROLE[role]]
        except KeyError:
            continue
        _style_role(style, spec)
    _style_tables(document, profile.get("table", {}))


def _page_number(paragraph) -> None:
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "1"
    run.append(text)
    field.append(run)
    paragraph._p.append(field)


_LOGO_ALT = "Organization logo"


def _checked_logo(profile: dict, logo_png: bytes | None) -> bytes | None:
    """The approved logo's bytes, or None when the design has no logo. A missing or different picture refuses."""
    logo = profile.get("logo")
    if not logo:
        return None
    if not logo_png or hashlib.sha256(logo_png).hexdigest() != logo["sha256"]:
        raise ValueError("The logo does not match the approved design.")
    return logo_png


def _picture(paragraph, png: bytes, width_mm: int) -> None:
    shape = paragraph.add_run().add_picture(io.BytesIO(png), width=Mm(width_mm))
    shape._inline.docPr.set("descr", _LOGO_ALT)


def add_header_logo(document, profile: dict, logo_png: bytes | None, title: str = "") -> None:
    """Header of every section: the logo on the left (when the design puts it there) and, when the design shows the
    title, the title against the right margin."""
    logo = _checked_logo(profile, logo_png)
    show_title = bool(profile.get("header", {}).get("show_title") and title)
    in_header = bool(logo and profile["logo"]["header"])
    if not (in_header or show_title):
        return
    for section in document.sections:
        paragraph = section.header.paragraphs[0]
        paragraph.text = ""
        if in_header:
            _picture(paragraph, logo, min(profile["logo"]["width_mm"], 45))
        if show_title:
            if in_header:
                usable = section.page_width - section.left_margin - section.right_margin
                paragraph.paragraph_format.tab_stops.add_tab_stop(usable, WD_TAB_ALIGNMENT.RIGHT)
                paragraph.add_run("\t" + title)
            else:
                paragraph.add_run(title)
                paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT


def _cover(document, meta: dict, profile: dict, logo: bytes | None) -> tuple[list, list]:
    """Cover elements, built at the end of the document then moved to the front, and missing-field issues."""
    issues, made = [], []
    values = {}
    if logo and profile["logo"]["cover"]:
        paragraph = document.add_paragraph()
        _picture(paragraph, logo, min(profile["logo"]["width_mm"], 80))
        made.append(paragraph._p)
    for key, label in _REQUIRED:
        value = _sanitise(meta.get(key))
        if not value:
            issues.append({"code": "MISSING_REQUIRED_FIELD", "blocking": True, "field": label})
            value = f"[Not set: {label}]"
        values[key] = value
    title = document.add_paragraph(values["title"], style="Title")
    made.append(title._p)
    frameworks = _sanitise(meta.get("framework_label"))
    if frameworks:
        made.append(document.add_paragraph(frameworks, style="Subtitle")._p)
    rows = [("Document ID", values["doc_id"]), ("Version", values["version"]),
            ("Document type", _sanitise(meta.get("doc_type"))), ("Organization", _sanitise(meta.get("org_name"))),
            ("Business unit", _sanitise(meta.get("business_unit_name"))),
            ("Effective date", _sanitise(meta.get("effective_date"))),
            ("Review date", _sanitise(meta.get("review_date"))),
            ("Status", _sanitise(meta.get("status")) or "Draft for review")]
    rows = [(k, v) for k, v in rows if v]
    table = document.add_table(rows=len(rows), cols=2)
    for i, (label, value) in enumerate(rows):
        table.cell(i, 0).text, table.cell(i, 1).text = label, value
        for run in table.cell(i, 0).paragraphs[0].runs:
            run.bold = True
    made.append(table._tbl)
    breaker = document.add_paragraph()
    breaker.add_run().add_break(WD_BREAK.PAGE)
    made.append(breaker._p)
    return made, issues


def render_policy(body_markdown: str, profile: dict, meta: dict, logo_png: bytes | None = None):
    """Return (document, issues). meta holds governed draft values only: title, doc_id, version, framework_label,
    doc_type, org_name, business_unit_name, effective_date, review_date, status. The only thing taken from a
    template besides its look is the logo a person chose and confirmed, checked against the approved design."""
    logo = _checked_logo(profile, logo_png)
    document = build_policy_docx(body_markdown or "", include_preamble=False)
    made, issues = _cover(document, meta, profile, logo)
    body = document.element.body
    for index, element in enumerate(made):
        body.remove(element)
        body.insert(index, element)
    apply_profile(document, profile)
    title = _sanitise(meta.get("title"))
    add_header_logo(document, profile, logo, title)
    for section in document.sections:
        if profile.get("footer", {}).get("page_numbers"):
            footer = section.footer.paragraphs[0]
            footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _page_number(footer)
    return document, issues


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def document_text(document) -> str:
    """All visible text: body paragraphs and tables, headers and footers."""
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        parts += [cell.text for row in table.rows for cell in row.cells]
    for section in document.sections:
        for part in (section.header, section.footer):
            parts += [p.text for p in part.paragraphs]
    return "\n".join(parts)


def residue_issues(document, *, chosen_text: str, body_text: str, known_labels) -> list:
    """Refuse a framework name the draft did not choose that appears outside the draft's own body. A name the body
    itself discusses is the author's text and passes. Labels shorter than four characters are ignored."""
    output = f" {_norm(document_text(document))} "
    allowed = f" {_norm(chosen_text)} "
    body = f" {_norm(body_text)} "
    issues = []
    for label in sorted({_norm(x) for x in known_labels if x}):
        if len(label) < 4 or f" {label} " in allowed or f" {label} " in body:
            continue
        if f" {label} " in output:
            issues.append({"code": "STALE_SAMPLE_TEXT", "blocking": True, "label": label})
    return issues
