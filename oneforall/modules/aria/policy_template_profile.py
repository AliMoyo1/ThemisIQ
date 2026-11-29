"""
ARIA template design profiles (plans/2026-11-aria-template-design-extraction.md, design profile mode).

A design profile is the look of an uploaded Word template and nothing else: page size and margins, theme colours,
the font, size, colour and spacing of the body, title and heading styles, table borders and header fill, and whether
the header shows the title and the footer page numbers. It never holds a word of the sample's text, so a sample that
says "ISO 42001" on its cover cannot put that heading into a PCI DSS document.

extract_profile() reads an untrusted DOCX and must run only inside the isolated extraction worker. validate_profile()
is the strict schema; the web process runs it on everything the worker returns and on every stored profile before use.
"""
from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import zipfile

EXTRACTOR_VERSION = 2  # 2: logo candidates
SCHEMA_VERSION = 1
MAX_PROFILE_BYTES = 16 * 1024

ROLES = ("body", "title", "subtitle", "heading_1", "heading_2", "heading_3", "caption")
_ROLE_BY_STYLE_NAME = {
    "normal": "body", "title": "title", "subtitle": "subtitle", "heading 1": "heading_1",
    "heading 2": "heading_2", "heading 3": "heading_3", "caption": "caption",
}
_ALIGNMENTS = ("left", "center", "right", "both")
_HEX = re.compile(r"^[0-9A-F]{6}$")
_FONT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 \-]{0,62}$")
_ISSUE_CODES = {
    "TEXT_BOXES": "Text boxes are not reproduced.",
    "SHAPES": "Drawn shapes are not reproduced.",
    "SMARTART": "SmartArt is not reproduced.",
    "CHARTS": "Charts are not reproduced.",
    "TRACKED_CHANGES": "Tracked changes in the sample are ignored.",
    "CONTENT_CONTROLS": "Content controls are ignored; only the look is reused.",
    "MULTIPLE_SECTIONS": "Only the first page layout is reused.",
    "IMAGES": "Pictures other than the chosen logo are not carried over.",
    "LOGO_UNSUPPORTED": "A picture in the header or on the cover is in a format that cannot be reused (for example "
                        "a vector drawing). Upload the logo as a PNG or JPEG instead.",
    "NO_STYLES": "The sample defines no styles; platform defaults are used.",
}

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_A_BLIP = f"{{{_A}}}blip"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_R_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_R_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MAX_LOGOS = 3
MAX_LOGO_SOURCE = 2 * 1024 * 1024
MAX_LOGO_PNG = 300 * 1024  # three of these, base64, fit inside the worker's 1.5 MB reply
_SHA = re.compile(r"^[0-9a-f]{64}$")
_PART_LIMITS = {"word/document.xml": 40 * 1024 * 1024, "word/styles.xml": 8 * 1024 * 1024,
                "word/theme/theme1.xml": 4 * 1024 * 1024}
_HEADER_FOOTER_LIMIT = 4 * 1024 * 1024
_MAX_NODES = 600_000


class ProfileError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


# ── Validation (web process and worker) ──────────────────────────────────────────────────────────────────────────

def _int(value, low, high, where):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ProfileError("PROFILE_INVALID", f"{where} is out of range.")
    return value


def _keys(obj, allowed, where, required=()):
    if not isinstance(obj, dict):
        raise ProfileError("PROFILE_INVALID", f"{where} must be an object.")
    extra = set(obj) - set(allowed)
    if extra:
        raise ProfileError("PROFILE_INVALID", f"{where} has unknown fields.")
    missing = set(required) - set(obj)
    if missing:
        raise ProfileError("PROFILE_INVALID", f"{where} is missing fields.")


def _hex(value, where):
    if not isinstance(value, str) or not _HEX.match(value):
        raise ProfileError("PROFILE_INVALID", f"{where} must be a six digit colour.")
    return value


def _role(spec, where):
    _keys(spec, ("font", "size_half_points", "color", "bold", "italic", "space_before_twips",
                 "space_after_twips", "align"), where)
    if "font" in spec and (not isinstance(spec["font"], str) or not _FONT.match(spec["font"])):
        raise ProfileError("PROFILE_INVALID", f"{where} font name is not allowed.")
    if "size_half_points" in spec:
        _int(spec["size_half_points"], 12, 144, f"{where} size")
    if "color" in spec:
        _hex(spec["color"], f"{where} colour")
    for flag in ("bold", "italic"):
        if flag in spec and not isinstance(spec[flag], bool):
            raise ProfileError("PROFILE_INVALID", f"{where} {flag} must be true or false.")
    for gap in ("space_before_twips", "space_after_twips"):
        if gap in spec:
            _int(spec[gap], 0, 1440, f"{where} spacing")
    if "align" in spec and spec["align"] not in _ALIGNMENTS:
        raise ProfileError("PROFILE_INVALID", f"{where} alignment is not allowed.")


def validate_profile(profile) -> dict:
    """Raise ProfileError unless profile is exactly the schema; return it unchanged."""
    _keys(profile, ("schema_version", "mode", "extractor_version", "page", "theme", "roles", "table", "header",
                    "footer", "provenance", "logo"), "Profile",
          required=("schema_version", "mode", "extractor_version", "page", "roles"))
    if profile["schema_version"] != SCHEMA_VERSION or profile["mode"] != "design_profile":
        raise ProfileError("PROFILE_INVALID", "Unsupported profile version.")
    _int(profile["extractor_version"], 1, 1000, "Extractor version")
    page = profile["page"]
    _keys(page, ("width_twips", "height_twips", "margins_twips"), "Page",
          required=("width_twips", "height_twips", "margins_twips"))
    _int(page["width_twips"], 5000, 24000, "Page width")
    _int(page["height_twips"], 5000, 24000, "Page height")
    _keys(page["margins_twips"], ("top", "right", "bottom", "left"), "Margins",
          required=("top", "right", "bottom", "left"))
    for side, value in page["margins_twips"].items():
        _int(value, 0, 4320, f"Margin {side}")
    if page["margins_twips"]["left"] + page["margins_twips"]["right"] > page["width_twips"] - 2880:
        raise ProfileError("PROFILE_INVALID", "Margins leave no room for text.")
    if "theme" in profile:
        _keys(profile["theme"], ("text", "accent"), "Theme")
        for name, value in profile["theme"].items():
            _hex(value, f"Theme {name}")
    _keys(profile["roles"], ROLES, "Roles")
    for name, spec in profile["roles"].items():
        _role(spec, f"Role {name}")
    if "table" in profile:
        _keys(profile["table"], ("header_fill", "border_color", "border_size_eighth_points"), "Table")
        for name in ("header_fill", "border_color"):
            if name in profile["table"]:
                _hex(profile["table"][name], f"Table {name}")
        if "border_size_eighth_points" in profile["table"]:
            _int(profile["table"]["border_size_eighth_points"], 2, 48, "Table border")
    if "header" in profile:
        _keys(profile["header"], ("show_title",), "Header")
        if not isinstance(profile["header"].get("show_title", False), bool):
            raise ProfileError("PROFILE_INVALID", "Header setting must be true or false.")
    if "footer" in profile:
        _keys(profile["footer"], ("page_numbers",), "Footer")
        if not isinstance(profile["footer"].get("page_numbers", False), bool):
            raise ProfileError("PROFILE_INVALID", "Footer setting must be true or false.")
    if "logo" in profile:
        logo = profile["logo"]
        _keys(logo, ("sha256", "width_mm", "header", "cover"), "Logo", required=("sha256", "width_mm", "header", "cover"))
        if not isinstance(logo["sha256"], str) or not _SHA.match(logo["sha256"]):
            raise ProfileError("PROFILE_INVALID", "Logo fingerprint is invalid.")
        _int(logo["width_mm"], 10, 120, "Logo width")
        if not isinstance(logo["header"], bool) or not isinstance(logo["cover"], bool) \
                or not (logo["header"] or logo["cover"]):
            raise ProfileError("PROFILE_INVALID", "Logo must appear in the header, on the cover, or both.")
    if "provenance" in profile:
        _keys(profile["provenance"], ROLES, "Provenance")
        for value in profile["provenance"].values():
            if not isinstance(value, str) or not re.match(r"^[A-Za-z0-9_\-]{1,64}$", value):
                raise ProfileError("PROFILE_INVALID", "Provenance must name a style id.")
    if len(canonical(profile)) > MAX_PROFILE_BYTES:
        raise ProfileError("PROFILE_INVALID", "Profile is too large.")
    return profile


def validate_issues(issues) -> list:
    if not isinstance(issues, list) or len(issues) > len(_ISSUE_CODES):
        raise ProfileError("PROFILE_INVALID", "Issue list is invalid.")
    for issue in issues:
        _keys(issue, ("code", "count"), "Issue", required=("code", "count"))
        if issue["code"] not in _ISSUE_CODES:
            raise ProfileError("PROFILE_INVALID", "Unknown issue code.")
        _int(issue["count"], 1, 10_000_000, "Issue count")
    return issues


def issue_message(code: str) -> str:
    return _ISSUE_CODES.get(code, "")


def canonical(profile: dict) -> str:
    return json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def profile_sha256(profile: dict) -> str:
    return hashlib.sha256(canonical(profile).encode("ascii")).hexdigest()


# ── Extraction (isolated worker only) ────────────────────────────────────────────────────────────────────────────

def _parse(archive: zipfile.ZipFile, name: str, limit: int):
    from lxml import etree
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > limit:
        raise ProfileError("ARCHIVE_TOO_LARGE", "A part of the document is too large to inspect.")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False)
    try:
        root = etree.fromstring(archive.read(name), parser)
    except etree.XMLSyntaxError as exc:
        raise ProfileError("INVALID_DOCX", "The document is not well formed.") from exc
    count = 0
    for _ in root.iter():
        count += 1
        if count > _MAX_NODES:
            raise ProfileError("ARCHIVE_TOO_LARGE", "The document is too complex to inspect.")
    return root


def _w(name: str) -> str:
    return f"{{{_W}}}{name}"


def _val(el, attr="val"):
    return None if el is None else el.get(_w(attr))


def _on(el) -> bool | None:
    if el is None:
        return None
    return _val(el) not in ("0", "false", "off")


def _theme(root) -> tuple[dict, dict]:
    colours, fonts = {}, {}
    if root is None:
        return colours, fonts
    scheme = root.find(f".//{{{_A}}}clrScheme")
    if scheme is not None:
        for child in scheme:
            name = child.tag.split("}")[-1]
            srgb = child.find(f"{{{_A}}}srgbClr")
            sys_clr = child.find(f"{{{_A}}}sysClr")
            value = srgb.get("val") if srgb is not None else (sys_clr.get("lastClr") if sys_clr is not None else None)
            if value and _HEX.match(value.upper()):
                colours[name] = value.upper()
    for kind in ("major", "minor"):
        latin = root.find(f".//{{{_A}}}{kind}Font/{{{_A}}}latin")
        if latin is not None and latin.get("typeface") and _FONT.match(latin.get("typeface")):
            fonts[kind] = latin.get("typeface")
    return colours, fonts


_THEME_COLOUR_NAMES = {"text1": "dk1", "text2": "dk2", "background1": "lt1", "background2": "lt2",
                       "dark1": "dk1", "dark2": "dk2", "light1": "lt1", "light2": "lt2",
                       **{f"accent{i}": f"accent{i}" for i in range(1, 7)}}


def _run_props(rpr, colours, fonts) -> dict:
    out = {}
    if rpr is None:
        return out
    rfonts = rpr.find(_w("rFonts"))
    if rfonts is not None:
        name = rfonts.get(_w("ascii")) or rfonts.get(_w("hAnsi"))
        theme_font = rfonts.get(_w("asciiTheme")) or rfonts.get(_w("hAnsiTheme"))
        if name and _FONT.match(name):
            out["font"] = name
        elif theme_font and theme_font.startswith(("major", "minor")):
            font = fonts.get("major" if theme_font.startswith("major") else "minor")
            if font:
                out["font"] = font
    size = _val(rpr.find(_w("sz")))
    if size and size.isdigit():
        out["size_half_points"] = max(12, min(144, int(size)))
    colour = rpr.find(_w("color"))
    if colour is not None:
        theme_colour = _THEME_COLOUR_NAMES.get(colour.get(_w("themeColor")) or "")
        value = colours.get(theme_colour) if theme_colour else (colour.get(_w("val")) or "").upper()
        if value and _HEX.match(value):
            out["color"] = value
    for flag, tag in (("bold", "b"), ("italic", "i")):
        state = _on(rpr.find(_w(tag)))
        if state is not None:
            out[flag] = state
    return out


def _para_props(ppr) -> dict:
    out = {}
    if ppr is None:
        return out
    spacing = ppr.find(_w("spacing"))
    for attr, key in (("before", "space_before_twips"), ("after", "space_after_twips")):
        value = _val(spacing, attr)
        if value and value.isdigit():
            out[key] = min(1440, int(value))
    align = _val(ppr.find(_w("jc")))
    align = {"start": "left", "end": "right", "justify": "both"}.get(align, align)
    if align in _ALIGNMENTS:
        out["align"] = align
    return out


def _styles(root, colours, fonts) -> tuple[dict, dict]:
    """Resolve each role's look through basedOn chains and document defaults."""
    if root is None:
        return {}, {}
    by_id = {}
    for style in root.findall(_w("style")):
        if style.get(_w("type")) == "paragraph" and style.get(_w("styleId")):
            by_id[style.get(_w("styleId"))] = style
    defaults = {}
    rpr_default = root.find(f"{_w('docDefaults')}/{_w('rPrDefault')}/{_w('rPr')}")
    defaults.update(_run_props(rpr_default, colours, fonts))
    ppr_default = root.find(f"{_w('docDefaults')}/{_w('pPrDefault')}/{_w('pPr')}")
    defaults.update(_para_props(ppr_default))
    if "font" not in defaults and fonts.get("minor"):
        defaults["font"] = fonts["minor"]

    def resolved(style, depth=0):
        if style is None or depth > 12:
            return dict(defaults)
        parent = by_id.get(_val(style.find(_w("basedOn"))) or "")
        out = resolved(parent, depth + 1) if parent is not None and parent is not style else dict(defaults)
        out.update(_para_props(style.find(_w("pPr"))))
        out.update(_run_props(style.find(_w("rPr")), colours, fonts))
        return out

    roles, provenance = {}, {}
    for style_id, style in by_id.items():
        role = _ROLE_BY_STYLE_NAME.get((_val(style.find(_w("name"))) or "").strip().lower())
        if role and role not in roles and re.match(r"^[A-Za-z0-9_\-]{1,64}$", style_id):
            roles[role] = resolved(style)
            provenance[role] = style_id
    if "body" not in roles and defaults:
        roles["body"] = dict(defaults)
    return roles, provenance


def _page(document) -> dict:
    page = {"width_twips": 11906, "height_twips": 16838,
            "margins_twips": {"top": 1440, "right": 1440, "bottom": 1440, "left": 1440}}
    if document is None:
        return page
    sect = document.find(f"{_w('body')}/{_w('sectPr')}")
    if sect is None:
        sects = document.findall(f".//{_w('sectPr')}")
        sect = sects[0] if sects else None
    if sect is None:
        return page
    size = sect.find(_w("pgSz"))
    for attr, key in (("w", "width_twips"), ("h", "height_twips")):
        value = _val(size, attr)
        if value and value.isdigit() and 5000 <= int(value) <= 24000:
            page[key] = int(value)
    margins = sect.find(_w("pgMar"))
    for side in ("top", "right", "bottom", "left"):
        value = (_val(margins, side) or "").lstrip("-")
        if value.isdigit():
            page["margins_twips"][side] = min(4320, int(value))
    if page["margins_twips"]["left"] + page["margins_twips"]["right"] > page["width_twips"] - 2880:
        page["margins_twips"]["left"] = page["margins_twips"]["right"] = 1440
    return page


def _table(document, styles_root) -> dict:
    out = {}
    if document is None:
        return out
    table = document.find(f".//{_w('tbl')}")
    if table is None:
        return out
    borders = table.find(f"{_w('tblPr')}/{_w('tblBorders')}")
    if borders is None and styles_root is not None:
        style_id = _val(table.find(f"{_w('tblPr')}/{_w('tblStyle')}"))
        for style in styles_root.findall(_w("style")):
            if style.get(_w("styleId")) == style_id:
                borders = style.find(f"{_w('tblPr')}/{_w('tblBorders')}")
                break
    edge = None
    if borders is not None:  # an lxml element with no children is falsy, so no `or` here
        edge = borders.find(_w("top"))
        if edge is None:
            edge = borders.find(_w("insideH"))
    if edge is not None:
        colour = (edge.get(_w("color")) or "").upper()
        if _HEX.match(colour):
            out["border_color"] = colour
        size = edge.get(_w("sz")) or ""
        if size.isdigit():
            out["border_size_eighth_points"] = max(2, min(48, int(size)))
    shading = table.find(f"{_w('tr')}/{_w('tc')}/{_w('tcPr')}/{_w('shd')}")
    fill = (_val(shading, "fill") or "").upper()
    if _HEX.match(fill) and fill != "FFFFFF":
        out["header_fill"] = fill
    return out


def _header_footer(archive, document) -> tuple[dict, dict, list, list]:
    """Header and footer flags, their parsed roots, and (part name, root) for each header."""
    header, footer, roots, headers = {"show_title": False}, {"page_numbers": False}, [], []
    rels = _parse(archive, "word/_rels/document.xml.rels", _HEADER_FOOTER_LIMIT)
    if rels is None:
        return header, footer, roots, headers
    for rel in rels.findall(f"{{{_R_NS}}}Relationship"):
        kind = (rel.get("Type") or "").rsplit("/", 1)[-1]
        target = rel.get("Target") or ""
        if kind not in ("header", "footer") or rel.get("TargetMode") == "External" or "/" in target.strip("/"):
            continue
        part = f"word/{target.strip('/')}"
        root = _parse(archive, part, _HEADER_FOOTER_LIMIT)
        if root is None:
            continue
        roots.append(root)
        if kind == "header":
            headers.append((part, root))
        has_text = any((t.text or "").strip() for t in root.iter(_w("t")))
        fields = [el.get(_w("instr")) or "" for el in root.iter(_w("fldSimple"))]
        fields += [el.text or "" for el in root.iter(_w("instrText"))]
        if kind == "header" and has_text:
            header["show_title"] = True
        if kind == "footer" and any(re.search(r"\bPAGE\b", f) for f in fields):
            footer["page_numbers"] = True
    return header, footer, roots, headers


# ── Logo candidates (worker only: pictures are decoded here, never in the web process) ──────────────────────────

def _media_rels(archive, part: str) -> dict:
    """Relationship id -> picture inside word/media for one part. External or escaping targets are ignored."""
    folder, name = part.rsplit("/", 1)
    root = _parse(archive, f"{folder}/_rels/{name}.rels", _HEADER_FOOTER_LIMIT)
    out = {}
    if root is None:
        return out
    for rel in root.findall(f"{{{_R_NS}}}Relationship"):
        if (rel.get("TargetMode") or "").lower() == "external":
            continue
        target = (rel.get("Target") or "").replace("\\", "/")
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(f"{folder}/{target}")
        if path.startswith("word/media/") and ".." not in path.split("/"):
            out[rel.get("Id")] = path
    return out


def normalize_logo(raw: bytes) -> bytes | None:
    """A PNG, JPEG or GIF of at most 2 megapixels, re-encoded as a PNG (transparency kept) of at most 300 KB;
    None for anything else. Re-encoding drops whatever the original file carried besides its pixels."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    if len(raw) > MAX_LOGO_SOURCE:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in ("PNG", "JPEG", "GIF") or image.width * image.height > 2_000_000:
                return None
            clean = ImageOps.exif_transpose(image).convert("RGBA")
            clean.thumbnail((1000, 1000))
            out = io.BytesIO()
            clean.save(out, format="PNG", optimize=True)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None
    data = out.getvalue()
    return data if len(data) <= MAX_LOGO_PNG else None


def _drawings_on_first_page(document) -> list:
    """Drawings in the body before the first page break or section end (the cover), at most 80 blocks in."""
    body = None if document is None else document.find(_w("body"))
    found = []
    if body is None:
        return found
    for count, block in enumerate(body):
        if count >= 80:
            break
        found.extend(block.iter(_w("drawing")))
        if any(br.get(_w("type")) == "page" for br in block.iter(_w("br"))) or block.find(f".//{_w('sectPr')}") is not None:
            break
    return found


def _logo_candidates(archive, document, headers) -> tuple[list, int]:
    """Up to MAX_LOGOS distinct pictures from the headers, then from the cover, as clean PNGs; and how many
    pictures there were in a format that cannot be reused."""
    import base64
    sources = [(part, root.iter(_w("drawing")), "header") for part, root in headers]
    sources.append(("word/document.xml", iter(_drawings_on_first_page(document)), "cover"))
    logos, seen, unsupported = [], set(), 0
    for part, drawings, placement in sources:
        media = _media_rels(archive, part)
        for drawing in drawings:
            if len(logos) >= MAX_LOGOS:
                return logos, unsupported
            blip = drawing.find(f".//{_A_BLIP}")
            path = media.get(blip.get(f"{{{_R_OFFICE}}}embed")) if blip is not None else None
            if not path:
                continue
            try:
                info = archive.getinfo(path)
            except KeyError:
                continue
            png = normalize_logo(archive.read(info)) if info.file_size <= MAX_LOGO_SOURCE else None
            if png is None:
                unsupported += 1
                continue
            digest = hashlib.sha256(png).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            extent = drawing.find(f".//{{{_WP}}}extent")
            cx = (extent.get("cx") or "") if extent is not None else ""
            width_mm = max(10, min(120, round(int(cx) / 36000))) if cx.isdigit() else 35
            logos.append({"png_base64": base64.b64encode(png).decode("ascii"), "sha256": digest,
                          "width_mm": width_mm, "placement": placement})
    return logos, unsupported


def validate_logos(logos) -> list:
    """Strict check of the worker's logo candidates (web process): returns [(meta, png bytes)]."""
    import base64
    import binascii
    if not isinstance(logos, list) or len(logos) > MAX_LOGOS:
        raise ProfileError("PROFILE_INVALID", "Logo list is invalid.")
    out = []
    for logo in logos:
        _keys(logo, ("png_base64", "sha256", "width_mm", "placement"), "Logo",
              required=("png_base64", "sha256", "width_mm", "placement"))
        if not isinstance(logo["png_base64"], str) or len(logo["png_base64"]) > MAX_LOGO_PNG * 4 // 3 + 8:
            raise ProfileError("PROFILE_INVALID", "Logo is too large.")
        try:
            png = base64.b64decode(logo["png_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise ProfileError("PROFILE_INVALID", "Logo is not readable.") from None
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or hashlib.sha256(png).hexdigest() != logo["sha256"]:
            raise ProfileError("PROFILE_INVALID", "Logo does not match its fingerprint.")
        _int(logo["width_mm"], 10, 120, "Logo width")
        if logo["placement"] not in ("header", "cover"):
            raise ProfileError("PROFILE_INVALID", "Logo placement is not allowed.")
        out.append(({"sha256": logo["sha256"], "width_mm": logo["width_mm"], "placement": logo["placement"]}, png))
    return out


def _issues(document, extra_roots) -> list:
    counts = dict.fromkeys(_ISSUE_CODES, 0)
    roots = [r for r in [document, *extra_roots] if r is not None]
    for root in roots:
        for el in root.iter():
            tag = el.tag if isinstance(el.tag, str) else ""
            local, ns = tag.split("}")[-1], tag[1:].split("}")[0] if tag.startswith("{") else ""
            if local == "txbxContent":
                counts["TEXT_BOXES"] += 1
            elif local in ("wsp", "shape") or (local == "rect" and "vml" in ns):
                counts["SHAPES"] += 1
            elif local == "relIds" and "diagram" in ns:
                counts["SMARTART"] += 1
            elif local == "chart" and "chart" in ns:
                counts["CHARTS"] += 1
            elif local in ("ins", "del") and ns == _W:
                counts["TRACKED_CHANGES"] += 1
            elif local == "sdt" and ns == _W:
                counts["CONTENT_CONTROLS"] += 1
            elif local in ("pic", "imagedata"):
                counts["IMAGES"] += 1
    if document is not None:
        sections = len(document.findall(f".//{_w('sectPr')}"))
        if sections > 1:
            counts["MULTIPLE_SECTIONS"] = sections
    return [{"code": code, "count": n} for code, n in counts.items() if n]


def extract_profile(payload: bytes) -> dict:
    """Return {"profile": ..., "issues": [...], "logos": [...]} for one DOCX. Worker only: the bytes are untrusted.
    The profile never names a logo: choosing one, and confirming the organization may use it, is a person's step."""
    from modules.aria.policy_docx_validation import reject_external_parts, validate_docx_stream
    stream = io.BytesIO(payload)
    validate_docx_stream(stream, "template.docx")
    stream.seek(0)
    reject_external_parts(stream)
    stream.seek(0)
    with zipfile.ZipFile(stream) as archive:
        document = _parse(archive, "word/document.xml", _PART_LIMITS["word/document.xml"])
        styles_root = _parse(archive, "word/styles.xml", _PART_LIMITS["word/styles.xml"])
        theme_root = _parse(archive, "word/theme/theme1.xml", _PART_LIMITS["word/theme/theme1.xml"])
        colours, fonts = _theme(theme_root)
        roles, provenance = _styles(styles_root, colours, fonts)
        header, footer, extra_roots, headers = _header_footer(archive, document)
        issues = _issues(document, extra_roots)
        if styles_root is None:
            issues.append({"code": "NO_STYLES", "count": 1})
        logos, unsupported = _logo_candidates(archive, document, headers)
        if unsupported:
            issues.append({"code": "LOGO_UNSUPPORTED", "count": unsupported})
        profile = {
            "schema_version": SCHEMA_VERSION, "mode": "design_profile", "extractor_version": EXTRACTOR_VERSION,
            "page": _page(document), "roles": roles, "provenance": provenance,
            "table": _table(document, styles_root), "header": header, "footer": footer,
        }
        theme = {}
        if colours.get("dk2") or colours.get("dk1"):
            theme["text"] = colours.get("dk1") or colours.get("dk2")
        if colours.get("accent1"):
            theme["accent"] = colours["accent1"]
        if theme:
            profile["theme"] = theme
    validate_logos(logos)
    return {"profile": validate_profile(profile), "issues": validate_issues(issues), "logos": logos}
