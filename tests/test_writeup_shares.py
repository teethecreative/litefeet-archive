import re
import unittest
from pathlib import Path

from flask import Flask, session
from sqlalchemy import create_engine, text
from writeups import register_writeups


class WriteupSharingTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        self.app.secret_key = 'test-only'
        self.engine = create_engine('sqlite://')
        register_writeups(self.app, self.engine, lambda: bool(session.get('admin_logged_in')))
        self.app.jinja_loader = __import__('jinja2').ChoiceLoader([
            __import__('jinja2').DictLoader({'base.html': '{% block content %}{% endblock %}'}),
            self.app.jinja_loader])
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess['admin_logged_in'] = True
        response = self.client.post('/admin/write-ups/new', data={
            'csrf': self.csrf(), 'action': 'draft', 'title': 'Test',
            'event_date': '2026-12-27', 'category': 'Culture', 'body': '<p>Draft</p>'})
        self.assertEqual(response.status_code, 302)
        self.article = response.location.split('/')[3]

    def csrf(self):
        self.client.get('/admin/write-ups/new')
        with self.client.session_transaction() as sess:
            return sess['writeups_csrf']

    def share(self, role):
        response = self.client.post(f'/admin/write-ups/{self.article}/shares',
            data={'csrf': self.csrf(), 'action': 'create', 'role': role})
        self.assertEqual(response.status_code, 200)
        return re.search(r'id="share-url" value="([^"]+)"', response.text).group(1).split('localhost')[-1]

    def test_role_permissions_and_revocation(self):
        link = self.share('writer')
        share_id = None
        with self.engine.connect() as conn:
            share_id = conn.execute(text('SELECT id FROM vault_writeup_shares')).scalar_one()
        visitor = self.app.test_client()
        self.assertEqual(visitor.get(f'/admin/write-ups/{self.article}/preview').status_code, 403)
        response = visitor.get(link)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        edit = visitor.get(link + '/edit')
        self.assertEqual(edit.status_code, 200)
        with visitor.session_transaction() as sess:
            csrf = sess['writeups_csrf']
        revision = re.search(r'name="revision" value="([^"]+)"', edit.text).group(1)
        self.assertEqual(visitor.post(link + '/edit', data={'csrf': csrf, 'revision': revision,
            'action': 'publish', 'body': 'Attempt'}).status_code, 403)
        self.assertEqual(visitor.post(link + '/edit', data={'csrf': csrf, 'revision': revision,
            'action': 'save', 'title': 'Injected', 'body': '<p>Updated</p>'}).status_code, 302)
        self.assertIn('Updated', visitor.get(link).text)
        self.assertIn('Test', visitor.get(link).text)
        self.assertEqual(visitor.post(link + '/edit', data={'csrf': csrf, 'revision': revision,
            'action': 'save', 'body': 'Stale'}).status_code, 409)
        self.client.post(f'/admin/write-ups/{self.article}/shares', data={
            'csrf': self.csrf(), 'action': 'revoke', 'share_id': share_id})
        self.assertEqual(visitor.get(link).status_code, 404)

    def test_viewer_and_expiration(self):
        link = self.share('viewer')
        visitor = self.app.test_client()
        response = visitor.get(link)
        self.assertIn('Draft', response.text)
        self.assertNotIn('Edit write-up', response.text)
        self.assertEqual(visitor.get(link + '/edit').status_code, 403)
        self.assertEqual(visitor.post(link + '/edit').status_code, 403)
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE vault_writeup_shares SET expires_at=0"))
        self.assertEqual(visitor.get(link).status_code, 404)

    def test_editor_and_admin(self):
        editor = self.share('editor')
        admin = self.share('admin')
        visitor = self.app.test_client()
        response = visitor.get(editor + '/edit')
        self.assertIn('name="title"', response.text)
        self.assertNotIn('value="publish"', response.text)
        response = visitor.get(admin + '/edit')
        self.assertIn('value="publish"', response.text)
        with visitor.session_transaction() as sess:
            csrf = sess['writeups_csrf']
        revision = re.search(r'name="revision" value="([^"]+)"', response.text).group(1)
        result = visitor.post(admin + '/edit', data={'csrf': csrf, 'revision': revision,
            'action': 'publish', 'title': 'Test', 'subtitle': '', 'body': '<p>Ready</p>'})
        self.assertEqual(result.status_code, 302)
        self.assertEqual(visitor.get(editor + '/edit').status_code, 403)
        self.assertEqual(visitor.get(f'/timeline/{self.article}').status_code, 200)


if __name__ == '__main__':
    unittest.main()
