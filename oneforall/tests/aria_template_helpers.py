"""Test helper: give template rows an approved design profile, as a reviewed template has in production."""
from modules.aria.policy_template_profile import EXTRACTOR_VERSION, SCHEMA_VERSION, canonical, profile_sha256

DESIGN_PROFILE = {
    "schema_version": SCHEMA_VERSION, "mode": "design_profile", "extractor_version": EXTRACTOR_VERSION,
    "page": {"width_twips": 11906, "height_twips": 16838,
             "margins_twips": {"top": 1440, "right": 1200, "bottom": 1440, "left": 1200}},
    "theme": {"text": "253235", "accent": "8A6C31"},
    "roles": {"body": {"font": "Calibri", "size_half_points": 22, "color": "253235"},
              "title": {"font": "Calibri", "size_half_points": 40, "bold": True},
              "heading_1": {"font": "Calibri", "size_half_points": 30, "bold": True, "color": "8A6C31"}},
    "table": {"header_fill": "E8EAE6", "border_color": "BBC5C0", "border_size_eighth_points": 4},
    "header": {"show_title": True}, "footer": {"page_numbers": True},
}


def approve_template_designs(db, profile=None) -> None:
    """Mark every template without a design review as reviewed and approved with `profile`."""
    profile = profile or DESIGN_PROFILE
    db.execute(
        "UPDATE aria_doc_templates SET design_state='approved', profile_json=%s, profile_sha256=%s, "
        "profile_issues_json='[]', extractor_version=%s WHERE design_state IS NULL",
        (canonical(profile), profile_sha256(profile), EXTRACTOR_VERSION),
    )
    db.commit()
