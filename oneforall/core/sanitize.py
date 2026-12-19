"""Input sanitization utilities for request data.

All user-supplied strings entering through JSON bodies or form fields pass
through these functions before being used in business logic or stored.
"""

import re
import unicodedata
from typing import Any

_CTRL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_HTML_TAG = re.compile(r'<[^>]+>')

# Field names whose values may contain intentional HTML or markdown and should
# not have HTML tags stripped.
_RICH_TEXT_KEYS: frozenset[str] = frozenset({
    "content", "body", "policy_content", "plan_content",
    "description_html", "notes_html", "html_content",
})

_DEFAULT_MAX_LEN = 50_000


def clean(s: Any, max_len: int | None = None) -> Any:
    """Strip control characters, normalize unicode, strip surrounding whitespace.

    Non-string values are returned unchanged.
    """
    if not isinstance(s, str):
        return s
    s = _CTRL.sub("", s)
    s = unicodedata.normalize("NFC", s)
    s = s.strip()
    if max_len is not None:
        s = s[:max_len]
    return s


# A whole value that is one sender, "Name <local@domain>", is an address, not markup: the bracketed part cannot carry
# attributes or a script, and the name holds no brackets, quotes or control characters.
_MAILBOX = re.compile(r'[^<>"\x00-\x1f\x7f]{0,100}<[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+>')


def is_mailbox(s: Any) -> bool:
    """True when the whole string (surrounding spaces aside) is a single sender such as `ThemisIQ <admin@example.com>`."""
    return isinstance(s, str) and len(s) <= 400 and _MAILBOX.fullmatch(s.strip()) is not None


def strip_tags(s: Any) -> Any:
    """Remove HTML tags from a string. Non-strings returned unchanged. A value that is one sender keeps its address."""
    if not isinstance(s, str):
        return s
    if is_mailbox(s):
        return s.strip()
    return _HTML_TAG.sub("", s).strip()


def sanitize_str(s: Any, max_len: int | None = None, allow_html: bool = False) -> Any:
    """Clean a single user-supplied string field.

    Applies: control-char removal, unicode normalization, whitespace trim,
    HTML tag stripping (unless allow_html=True), length cap.
    """
    if not isinstance(s, str):
        return s
    s = clean(s, max_len)
    if not allow_html:
        s = strip_tags(s)
    return s


_MAX_SANITIZE_DEPTH = 100


def sanitize_dict(d: Any, max_len: int = _DEFAULT_MAX_LEN, _depth: int = 0) -> Any:
    """Recursively sanitize all string values in a JSON-decoded request body.

    Keys in _RICH_TEXT_KEYS have HTML stripping skipped so markdown/HTML
    content fields are preserved.

    Nesting beyond _MAX_SANITIZE_DEPTH is returned as-is rather than
    recursed into, so a pathologically deep payload can't blow Python's
    recursion limit and crash the request with an unhandled RecursionError
    (endpoints that accept nested structures, e.g. framework taxonomy
    import, enforce their own shallower depth caps and will reject such
    payloads cleanly once sanitization no longer crashes first).
    """
    if _depth >= _MAX_SANITIZE_DEPTH:
        return d
    if isinstance(d, dict):
        return {
            k: sanitize_dict(v, max_len, _depth + 1) if isinstance(v, (dict, list))
            else sanitize_str(v, max_len=max_len, allow_html=(k in _RICH_TEXT_KEYS))
            for k, v in d.items()
        }
    if isinstance(d, list):
        return [
            sanitize_dict(item, max_len, _depth + 1) if isinstance(item, (dict, list))
            else sanitize_str(item, max_len=max_len)
            for item in d
        ]
    return d
