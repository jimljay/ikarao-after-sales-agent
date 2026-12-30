"""Release packaging must never include private runtime/source documents."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import package_github_update, package_release, stage_structured_kb


class ReleasePrivacy(unittest.TestCase):
    def test_github_update_excludes_entire_kb_inbox(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'source'
            kb = root / 'knowledge-base'
            with patch.object(package_github_update, 'ROOT', root):
                for name in ('watchlist.md', 'e200-303-karafun-community-songs.md',
                             'pending-reviews/foo.md', 'README.md', 'notes.json'):
                    with self.subTest(name=name):
                        path = kb / '00-inbox' / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text('synthetic')
                        self.assertFalse(package_github_update.included(path))

                index = kb / 'index/kb_index.json'
                index.parent.mkdir()
                index.write_text('{}')
                self.assertTrue(package_github_update.included(index))
                output = package_github_update.build(Path(folder) / 'update.zip')
                with zipfile.ZipFile(output) as archive:
                    paths = {name.split('/', 1)[1] for name in archive.namelist()}
                    self.assertEqual(paths, {'knowledge-base/index/kb_index.json', 'MANIFEST.sha256'})

    def test_public_zip_contains_only_allowed_source_and_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'source';root.mkdir()
            files=['app/main.py','Dockerfile','.env.example','.env','.data/mail.db',
                   '.data/customer.json','credentials.json','client_secret.json','token.json',
                   'product.xlsx','private.pem','.venv/lib/code.py',
                   'docs/emotion_factor_calibration_audit_v2.md',
                   'docs/emotion_factor_supplement_v2.csv','docs/release.md']
            for name in files:
                target=root/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_text('synthetic')
            kb=Path(folder)/'knowledge-base'
            (kb/'index').mkdir(parents=True);(kb/'scripts').mkdir()
            (kb/'index/kb_index.json').write_text('{"cards":[{"id":"approved","status":"ready"}],"excluded_cards":[]}')
            (kb/'scripts/query_kb.py').write_text('# synthetic query')
            (kb/'private.csv').write_text('synthetic private')
            (root/'outside.py').symlink_to(root/'.data/customer.json')
            for module in (package_github_update,package_release):
                with self.subTest(module=module.__name__),patch.object(module,'ROOT',root):
                    output=Path(folder)/(module.__name__.split('.')[-1]+'.zip')
                    module.build(output)
                    with zipfile.ZipFile(output) as archive:
                        paths={name.split('/',1)[1] for name in archive.namelist()}
                    expected={'app/main.py','Dockerfile','.env.example','docs/release.md','MANIFEST.sha256'}
                    if module is package_release:
                        expected.update({'knowledge-base/index/kb_index.json','knowledge-base/scripts/query_kb.py'})
                    self.assertEqual(paths,expected)
            stage_structured_kb.stage(root)
            for asset in stage_structured_kb.ASSETS:
                self.assertEqual((root/'knowledge-base'/asset).read_bytes(),(kb/asset).read_bytes())
            self.assertFalse((root/'knowledge-base/private.csv').exists())
            (kb/'scripts/query_kb.py').unlink()
            with self.assertRaises(FileNotFoundError):
                stage_structured_kb.stage(root)
