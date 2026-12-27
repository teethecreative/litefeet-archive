"""Keep shared public navigation available on every standalone public page."""
from pathlib import Path
import re

TEMPLATES = Path(__file__).resolve().parents[1] / "dca_rebuild" / "templates"


def test_all_standalone_public_templates_use_shared_navigation():
    missing = []
    for path in TEMPLATES.glob("*.html"):
        if path.name.startswith(("_", "admin_")) or path.stem in {
            "dca_final_admin", "round1_admin", "phase9e_admin_controls",
        }:
            continue
        source = path.read_text(encoding="utf-8")
        if re.search(r"<!doctype|<html\b", source, re.I) and '"_navigation.html"' not in source:
            missing.append(path.name)
    assert not missing, missing
    shared = (TEMPLATES / "_navigation.html").read_text(encoding="utf-8")
    assert "js/litefeet-sitewide.js" in shared
    assert "defer" in shared


def test_profile_claim_and_account_templates_inherit_navigation_controller():
    for name in ("profile_claim_request", "profile_owner_dashboard",
                 "profile_wall_owner_queue", "vault_account",
                 "vault_development_feedback", "music_release_public",
                 "world_record_thanks"):
        assert '"_navigation.html"' in (TEMPLATES / (name + ".html")).read_text(encoding="utf-8")


def test_cleaned_templates_do_not_load_navigation_twice():
    for name in ("about_founder", "about_story", "archive_record", "dca_2023_archive", "dca_final_voting", "public_profile", "vault_calendar", "vault_calendar_event"):
        source = (TEMPLATES / (name + '.html')).read_text(encoding='utf-8')
        assert '"_navigation.html"' in source, name
        assert 'js/litefeet-sitewide.js' not in source, name
