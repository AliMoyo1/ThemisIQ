"""A sender typed as `Name <address>` in Email Settings survives both request cleaners (the JSON middleware and the
route's sanitize_dict), while every other bracketed value is still stripped."""
import pytest

from core.middleware import _strip_tags_deep
from core.sanitize import is_mailbox, sanitize_dict, strip_tags
from core import email as mail

KEPT = ["ThemisIQ <admin@example.test>", "<admin@example.test>", "  ThemisIQ Support <help.desk+ops@mail.example.co.zw> "]
STRIPPED = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "ThemisIQ <admin@example.test> <script>alert(1)</script>",
    'x" onmouseover="alert(1) <admin@example.test>',
    "<admin@example.test onclick=alert(1)>",
    "<a href=javascript:alert(1)>admin@example.test</a>",
    "Name <admin@example.test>\n<b>",
]


@pytest.mark.parametrize("value", KEPT)
def test_a_single_sender_keeps_its_address_in_both_cleaners(value):
    assert is_mailbox(value)
    assert strip_tags(value) == value.strip()
    assert sanitize_dict({"smtp_from": value})["smtp_from"] == value.strip()
    assert _strip_tags_deep({"smtp_from": value})["smtp_from"] == value


@pytest.mark.parametrize("value", STRIPPED)
def test_anything_else_in_brackets_is_still_stripped(value):
    assert not is_mailbox(value)
    for cleaned in (strip_tags(value), sanitize_dict({"f": value})["f"], _strip_tags_deep({"f": value})["f"]):
        assert "<" not in cleaned and ">" not in cleaned, cleaned


def test_escaped_markup_is_unescaped_then_stripped_by_the_middleware():
    assert "<" not in _strip_tags_deep("&lt;img src=x onerror=alert(1)&gt;")


def test_the_kept_sender_becomes_the_from_header():
    assert mail._sender_header({"from": "ThemisIQ <admin@example.test>", "user": "emailapikey"}, "smtp") \
        == '"ThemisIQ" <admin@example.test>'
