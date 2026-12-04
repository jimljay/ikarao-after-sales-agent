"""Portable workbench launch checks; no real server, browser, or mailbox access."""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).parents[1]/'scripts/start_workbench.py'
spec = importlib.util.spec_from_file_location('workbench_launcher', SCRIPT)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class TestPortableLauncher(unittest.TestCase):
    def test_defaults_use_this_checkout_and_current_python(self):
        with patch.object(launcher,'launch') as launch, patch.dict(os.environ,{},clear=True):
            launcher.main([])
        launch.assert_called_once_with(SCRIPT.parent.parent,8082,Path(sys.executable))

    def test_custom_config_reuses_instance_without_exposing_secret_in_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);secret='synthetic-local-access-secret-only'
            (root/'.env').write_text('SUPPORT_EMAIL=help@example.com\nCRON_SHARED_SECRET='+secret+'\n')
            replies=[io.BytesIO(json.dumps({'enabled':True}).encode()),io.BytesIO(json.dumps({'path':'/workbench#connect=synthetic-one-use-ticket'}).encode())]
            with patch.object(launcher,'health',return_value={'workbench_enabled':True,'support_email':'help@example.com','version':launcher.VERSION}), patch.object(launcher.subprocess,'Popen') as popen, patch.object(launcher.urllib.request,'urlopen',side_effect=replies) as open_url, patch.dict(os.environ,{'NO_OPEN_BROWSER':'1'},clear=True):
                launcher.launch(root,8098,Path(sys.executable))
            popen.assert_not_called()
            self.assertEqual(open_url.call_args.args[0].get_header('X-cron-secret'),secret)
            self.assertNotIn(secret,open_url.call_args.args[0].full_url)
            entry=json.loads((root/'.data/workbench-entry.json').read_text())
            self.assertIn('127.0.0.1:8098/workbench#connect=',entry['url'])
            self.assertNotIn(secret,entry['url'])

    def test_foreign_mailbox_or_invalid_port_does_not_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'.env').write_text('SUPPORT_EMAIL=help@example.com\n')
            with patch.object(launcher,'health',return_value={'workbench_enabled':True,'support_email':'other@example.com'}), patch.object(launcher.urllib.request,'urlopen') as connect:
                with self.assertRaises(RuntimeError):launcher.launch(root,8098,Path(sys.executable))
                with self.assertRaises(ValueError):launcher.launch(root,80,Path(sys.executable))
            connect.assert_not_called()
            with patch.object(launcher,'health',return_value={'workbench_enabled':True,'support_email':'help@example.com','version':'1.2.2-local'}):
                with self.assertRaisesRegex(RuntimeError,'旧版'):
                    launcher.launch(root,8098,Path(sys.executable))
