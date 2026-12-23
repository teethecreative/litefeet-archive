import unittest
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


if __name__ == "__main__":
    unittest.main()
