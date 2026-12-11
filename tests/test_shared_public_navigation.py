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



def test_audited_pages_load_navigation_controller_only_from_shared_partial():
    shared = (TEMPLATES / "_navigation.html").read_text(encoding="utf-8")
    assert shared.count("js/litefeet-sitewide.js") == 1
    for name in (
        "ledger_home.html",
        "award_landing.html",
        "vault_section.html",
        "world_record.html",
        "public_profile.html",
        "calendar_public.html",
        "dca_final_voting.html",
        "media_home.html",
        "music_timeline.html",
        "about_founder.html",
        "about_story.html",
        "vault_calendar.html",
        "vault_submit.html",
        "archive_record.html",
        "dca_2023_archive.html",
        "vault_calendar_event.html",
        "lfa_home.html",
        "hypeitup_awards.html",
    ):
        source = (TEMPLATES / name).read_text(encoding="utf-8")
        assert source.count('"_navigation.html"') == 1, name
        assert "js/litefeet-sitewide.js" not in source, name
        head = re.split(r"</head>", source, maxsplit=1, flags=re.I)[0]
        assert head.count("js/lfv-theme-init.js") == 1, name
        assert head.index("js/lfv-theme-init.js") < head.index("stylesheet"), name
        assert "litefeet-ledger-theme" not in head, name
