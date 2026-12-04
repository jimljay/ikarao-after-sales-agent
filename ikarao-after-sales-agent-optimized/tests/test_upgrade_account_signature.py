"""Deployment preservation checks survive additive account schema migration."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from scripts.upgrade_ecs import account_signature


class UpgradeAccountSignature(unittest.TestCase):
    def test_new_revision_column_does_not_look_like_an_account_change(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with sqlite3.connect(root / 'workbench-users.db') as db:
                db.execute('CREATE TABLE users(id,username,name,password,role,active,created_at)')
                db.execute('INSERT INTO users VALUES (?,?,?,?,?,?,?)',
                           ('synthetic-id', 'review.admin', 'Admin', 'synthetic-password-hash', 'admin', 1, 1))
            old = account_signature(root)
            with sqlite3.connect(root / 'workbench-users.db') as db:
                db.execute('ALTER TABLE users ADD COLUMN revision INTEGER NOT NULL DEFAULT 1')
            self.assertEqual(account_signature(root), old)
            with sqlite3.connect(root / 'workbench-users.db') as db:
                db.execute("UPDATE users SET password='changed-synthetic-hash'")
            self.assertNotEqual(account_signature(root), old)
