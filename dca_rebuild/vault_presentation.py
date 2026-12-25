"""Apply the shared Vault presentation to full HTML documents."""
from html import escape


def add_vault_presentation(document, css_url, script_url):
    """Add the shared assets once, before the closing head tag."""
    if b"data-vault-sidebar" in document:
        return document
    index = document.lower().find(b"</head>")
    if index < 0:
        return document
    tags = (
        '<link rel="stylesheet" href="' + escape(css_url, quote=True) + '">\n'
        '<script defer data-vault-sidebar src="' + escape(script_url, quote=True) + '"></script>\n'
    ).encode("utf-8")
    return document[:index] + tags + document[index:]


def install_vault_presentation(app):
    from flask import url_for

    @app.after_request
    def apply_vault_presentation(response):
        # Leave downloads, partial responses, JSON and streaming responses untouched.
        if (response.status_code != 200 or response.mimetype != "text/html"
                or response.is_streamed or response.direct_passthrough
                or response.headers.get("Content-Encoding")
                or "attachment" in response.headers.get("Content-Disposition", "").lower()):
            return response
        original = response.get_data()
        updated = add_vault_presentation(
            original,
            url_for("static", filename="css/vault-reference.css", v="20261225-sidebar6"),
            url_for("static", filename="js/vault-sidebar.js", v="20261225-sidebar6"),
        )
        if updated != original:
            response.set_data(updated)
            for header in ("ETag", "Content-MD5"):
                response.headers.pop(header, None)
        return response
