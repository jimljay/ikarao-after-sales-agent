"""Release packaging must never include private runtime/source documents."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import package_github_update, package_release


class ReleasePrivacy(unittest.TestCase):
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
            (root/'outside.py').symlink_to(root/'.data/customer.json')
            for module in (package_github_update,package_release):
                with self.subTest(module=module.__name__),patch.object(module,'ROOT',root):
                    output=Path(folder)/(module.__name__.split('.')[-1]+'.zip')
                    module.build(output)
                    with zipfile.ZipFile(output) as archive:
                        paths={name.split('/',1)[1] for name in archive.namelist()}
                    self.assertEqual(paths,{'app/main.py','Dockerfile','.env.example','docs/release.md','MANIFEST.sha256'})
