from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from app.agent_runner import load_rules_and_skills
from app.lingxing_client import LingxingClient
from scripts import package_ecs_source, package_github_update, package_release

APPLEDOUBLE = b'\x00\x05\x16\x07' + b'\0'*41 + b'\xff'


class PolicyMetadata(unittest.TestCase):
    def test_rule_and_skill_loading_is_complete_and_strict(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rules, skills = root/'rules', root/'skills'
            rules.mkdir()
            (skills/'real').mkdir(parents=True)
            (rules/'normal.md').write_text('真实规则 keep all of this', encoding='utf-8')
            (skills/'real'/'SKILL.md').write_text('真实技能 keep all skill text', encoding='utf-8')
            baseline = load_rules_and_skills(rules, skills)
            (rules/'._normal.md').write_bytes(APPLEDOUBLE)
            (rules/'._other.md').write_bytes(APPLEDOUBLE)
            (skills/'real'/'._SKILL.md').write_bytes(APPLEDOUBLE)
            (skills/'__MACOSX').mkdir()
            (skills/'__MACOSX'/'SKILL.md').write_bytes(APPLEDOUBLE)
            self.assertEqual(load_rules_and_skills(rules, skills), baseline)
            client = LingxingClient(app_id='', app_secret='', rules_dir=rules, skills_dir=skills)
            with patch('app.structured_kb.retrieve_kb', return_value={'status':'not_found','matches':[]}):
                result = client.search_after_sales_kb('真实规则', include_internal_paths=True)
            self.assertTrue(any('真实规则' in row['content'] for row in result['matches']))
            (rules/'broken.md').write_bytes(APPLEDOUBLE)
            with self.assertRaisesRegex(UnicodeDecodeError, 'broken.md'):
                load_rules_and_skills(rules, skills)
            (rules/'broken.md').unlink()
            (skills/'real'/'SKILL.md').write_bytes(APPLEDOUBLE)
            with self.assertRaisesRegex(UnicodeDecodeError, 'SKILL.md'):
                load_rules_and_skills(rules, skills)

    def test_ecs_tar_and_zip_packers_exclude_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/'stage'; source = root/'source'; rules = source/'rules'
            rules.mkdir(parents=True)
            (root/'Dockerfile').write_text('FROM synthetic')
            originals = {'normal.md':b'valid rule','._normal.md':APPLEDOUBLE,'.DS_Store':APPLEDOUBLE}
            for name, payload in originals.items():(rules/name).write_bytes(payload)
            (rules/'__MACOSX').mkdir();(rules/'__MACOSX'/'hidden.md').write_bytes(APPLEDOUBLE)
            out = package_ecs_source.build(root, Path(directory)/'release.tar.gz')
            with tarfile.open(out) as archive:
                names=archive.getnames()
                self.assertFalse(any(package_ecs_source.macos_metadata(n) for n in names))
                self.assertEqual(archive.extractfile('source/rules/normal.md').read(), b'valid rule')
            kb=source/'knowledge-base';(kb/'index').mkdir(parents=True);(kb/'scripts').mkdir()
            (kb/'index/kb_index.json').write_text('{"cards":[{"id":"ok","status":"ready"}],"excluded_cards":[]}')
            (kb/'scripts/query_kb.py').write_text('# fixture')
            for module in (package_release,package_github_update):
                with self.subTest(module=module.__name__),patch.object(module,'ROOT',source):
                    zip_path=module.build(Path(directory)/(module.__name__.split('.')[-1]+'.zip'))
                    with zipfile.ZipFile(zip_path) as archive:
                        self.assertFalse(any(package_ecs_source.macos_metadata(n) for n in archive.namelist()))
                        self.assertTrue(any(n.endswith('/rules/normal.md') for n in archive.namelist()))
