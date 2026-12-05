"""Regression tests for preparation notifications and packaged systemd unit."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('svc_update_notifications', ROOT / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class PreparationFailure(unittest.TestCase):
    def test_failed_local_build_notifies_without_deploying(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            versions = root / 'versions.env'
            versions.write_text('BASE_VERSION=1.2.3\n')
            svc = {'_dir': root, '_name': 'app', 'image': 'busybox',
                   'version_variable': 'BASE_VERSION', 'compose_service': 'app',
                   'local_build': {'base_argument': 'BASE_IMAGE', 'exclusive_staging_namespace': True}}
            conf = {'_backup_root': root / 'backup', 'global': {}}
            with patch.object(mod, 'compose_config', return_value={}), \
                 patch.object(mod, 'inspect_stack', return_value={'volumes': [], 'binds': []}), \
                 patch.object(mod, 'target_image', return_value='my-app:1.2.3'), \
                 patch.object(mod, 'image_id', return_value='sha256:old'), \
                 patch.object(mod, 'verify_candidate', return_value='my-app:1.2.4'), \
                 patch.object(mod, 'tagged_image_id', return_value=None), \
                 patch.object(mod, 'build_candidate', side_effect=mod.UpdateError('build failed')), \
                 patch.object(mod, 'deploy_update') as deploy, \
                 patch.object(mod, 'compose') as compose, \
                 patch.object(mod, 'remove_temporary_image'), \
                 patch.object(mod, 'notify') as notify:
                with self.assertRaisesRegex(mod.UpdateError, 'build failed'):
                    mod.do_upgrade(conf, svc, '1.2.4', apply=True)
                deploy.assert_not_called()
                compose.assert_not_called()
                notify.assert_called_once()
                self.assertIn('ABORTED app', notify.call_args.args[1])
                self.assertIn('build failed', notify.call_args.args[2])
            self.assertEqual(versions.read_text(), 'BASE_VERSION=1.2.3\n')
            self.assertFalse((root / 'backup' / 'app' / 'inflight.json').exists())

    def test_deployment_failure_does_not_duplicate_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'versions.env').write_text('BASE_VERSION=1.2.3\n')
            svc = {'_dir': root, '_name': 'app', 'image': 'busybox',
                   'version_variable': 'BASE_VERSION', 'compose_service': 'app'}
            conf = {'_backup_root': root / 'backup', 'global': {}}
            def failed_deploy(*args):
                mod.emit(conf, 'ROLLED BACK app', 'deployment failure')
                raise mod.UpdateError('deployment failure')
            with patch.object(mod, 'compose_config', return_value={}), \
                 patch.object(mod, 'inspect_stack', return_value={'volumes': [], 'binds': []}), \
                 patch.object(mod, 'target_image', return_value='busybox:1.2.3'), \
                 patch.object(mod, 'image_id', return_value='sha256:old'), \
                 patch.object(mod, 'verify_candidate', return_value='busybox:1.2.4'), \
                 patch.object(mod, 'cmd'), \
                 patch.object(mod, 'deploy_update', side_effect=failed_deploy), \
                 patch.object(mod, 'notify') as notify:
                with self.assertRaisesRegex(mod.UpdateError, 'deployment failure'):
                    mod.do_upgrade(conf, svc, '1.2.4', apply=True)
                notify.assert_called_once()
                self.assertEqual(notify.call_args.args[1], 'ROLLED BACK app')


class PackagedUnit(unittest.TestCase):
    def test_private_docker_config_outside_protected_home(self):
        unit = (ROOT / 'systemd' / 'svc-update.service').read_text()
        self.assertIn('ProtectHome=true', unit.splitlines())
        self.assertIn('StateDirectory=svc-update-docker', unit.splitlines())
        self.assertIn('StateDirectoryMode=0700', unit.splitlines())
        self.assertIn('Environment=DOCKER_CONFIG=/var/lib/svc-update-docker', unit.splitlines())


if __name__ == '__main__':
    unittest.main()
