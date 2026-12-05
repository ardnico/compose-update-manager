import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_recovery', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class StagingRecovery(unittest.TestCase):
    def test_cleanup_requires_verified_identity_and_no_inflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app'}
            ref = 'svc-update-build:' + 'a' * 32
            record = mod.record_staging(root, svc, ref, 'sha256:old')
            journal = record.parent / 'inflight.json'
            journal.touch()
            with patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'Interrupted deployment'):
                    mod.recover_staging(root, svc, True)
                command.assert_not_called()
            journal.unlink()
            with patch.object(mod, 'tagged_image_id', return_value='sha256:other'), \
                 patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'identity'):
                    mod.recover_staging(root, svc, True)
                command.assert_not_called()
            with patch.object(mod, 'tagged_image_id', return_value='sha256:old'), \
                 patch.object(mod, 'containers_using_tag', return_value=[{}]):
                with self.assertRaisesRegex(mod.UpdateError, 'used by'):
                    mod.recover_staging(root, svc, True)
            with patch.object(mod, 'tagged_image_id', return_value='sha256:old'), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                mod.recover_staging(root, svc)
                command.assert_not_called()
                self.assertTrue(record.exists())
            with patch.object(mod, 'tagged_image_id', side_effect=['sha256:old', None]), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                mod.recover_staging(root, svc, True)
                command.assert_called_once_with(['docker', 'image', 'rm', '--no-prune', ref])
            self.assertFalse(record.exists())

    def test_unknown_id_requires_manual_review_if_tag_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app'}
            record = mod.record_staging(root, svc, 'svc-update-build:' + 'b' * 32)
            with patch.object(mod, 'tagged_image_id', return_value='sha256:unknown'):
                with self.assertRaisesRegex(mod.UpdateError, 'identity'):
                    mod.recover_staging(root, svc, True)
            self.assertTrue(record.exists())
            with patch.object(mod, 'tagged_image_id', return_value=None):
                mod.recover_staging(root, svc, True)
            self.assertFalse(record.exists())

    def test_inventory_is_read_only_and_checks_old_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app', 'compose_service': 'app', 'image': 'busybox'}
            path = root / 'app' / '20261205T000000Z'
            path.mkdir(parents=True)
            manifest = {'format': 3, 'scope': 'target', 'service': 'app',
                        'compose_service': 'app', 'old_version': '1.2.3',
                        'old_image_id': 'sha256:old', 'old_image_ref': 'app:old'}
            (path / 'manifest.json').write_text(json.dumps(manifest))
            with patch.object(mod, 'tagged_image_id', return_value='sha256:other'), \
                 patch('builtins.print') as output:
                mod.list_backups(root, svc)
                self.assertIn('MISSING_OR_CHANGED', output.call_args.args[0])
            with patch.object(mod, 'tagged_image_id', return_value='sha256:old'), \
                 patch('builtins.print') as output:
                mod.list_backups(root, svc)
                self.assertIn('image_status=MATCH', output.call_args.args[0])
            self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main()
