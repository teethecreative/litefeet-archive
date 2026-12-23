import unittest
from unittest.mock import patch

from dca_rebuild.legacy_profile_routes import legacy_dancer_profile


class LegacyClaimRecoveryTests(unittest.TestCase):
    def test_exact_preserved_alias_resolves_only_existing_public_profile(self):
        rows = (dict(source_id=16, name="Example Dancer", legacy_slug="exampledancer"),)
        profile = dict(name="Example Dancer", href="/people/example-dancer", is_team=False)
        with patch("dca_rebuild.legacy_profile_routes.recovery_candidates", return_value=rows), \
             patch("dca_rebuild.public_profiles.profile_index") as index:
            index.return_value.by_name.return_value = profile
            for path in ("/dancers/16", "/dancers/exampledancer", "/people/dancers/exampledancer"):
                self.assertEqual(legacy_dancer_profile(path, None), profile)
            self.assertIsNone(legacy_dancer_profile("/dancers/unknown", None))
            self.assertIsNone(legacy_dancer_profile("https://example.com/dancers/16", None))
            index.return_value.by_name.return_value = None
            self.assertIsNone(legacy_dancer_profile("/dancers/16", None))

    def test_ambiguous_name_never_redirects(self):
        rows = (dict(source_id=16, name="Example Dancer", legacy_slug="exampledancer"),
                dict(source_id=17, name="Example-Dancer", legacy_slug="exampledancer2"))
        with patch("dca_rebuild.legacy_profile_routes.recovery_candidates", return_value=rows):
            self.assertIsNone(legacy_dancer_profile("/dancers/16", None))

    def test_wrong_identity_or_team_never_redirects(self):
        rows = (dict(source_id=16, name="Example Dancer", legacy_slug="exampledancer"),)
        with patch("dca_rebuild.legacy_profile_routes.recovery_candidates", return_value=rows), \
             patch("dca_rebuild.public_profiles.profile_index") as index:
            for profile in (dict(name="Another Person", href="/people/another", is_team=False),
                            dict(name="Example Dancer", href="/people/example-dancer", is_team=True)):
                index.return_value.by_name.return_value = profile
                self.assertIsNone(legacy_dancer_profile("/dancers/16", None))


if __name__ == "__main__":
    unittest.main()
