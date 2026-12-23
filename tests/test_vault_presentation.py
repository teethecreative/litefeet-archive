import unittest
import re
from pathlib import Path
from dca_rebuild.vault_presentation import add_vault_presentation


class VaultPresentationTests(unittest.TestCase):
    def test_adds_assets_before_head_and_escapes_urls(self):
        result = add_vault_presentation(b"<html><head></head><body>Page</body></html>",
                                        "/static/style.css?a=1&b=2", "/static/sidebar.js")
        self.assertIn(b"/static/style.css?a=1&amp;b=2", result)
        self.assertIn(b"data-vault-sidebar", result)
        self.assertLess(result.index(b"data-vault-sidebar"), result.index(b"</head>"))

    def test_does_not_duplicate_assets(self):
        first = add_vault_presentation(b"<HEAD></HEAD>", "/style", "/script")
        self.assertEqual(first, add_vault_presentation(first, "/style", "/script"))

    def test_leaves_fragments_untouched(self):
        fragment = b"<section>Partial content</section>"
        self.assertEqual(fragment, add_vault_presentation(fragment, "/style", "/script"))

    def test_sidebar_styles_and_script_share_mobile_breakpoint(self):
        static_dir = Path(__file__).resolve().parents[1] / "dca_rebuild" / "static"
        css = (static_dir / "css" / "vault-reference.css").read_text()
        js = (static_dir / "js" / "vault-sidebar.js").read_text()
        breakpoint = re.search(r"matchMedia\('\(max-width: (\d+)px\)'\)", js)
        self.assertIsNotNone(breakpoint)
        self.assertIn("@media(max-width:" + breakpoint.group(1) + "px)", css)


if __name__ == "__main__":
    unittest.main()
