"""Project environment metadata and private state regression tests."""
import importlib.util
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_env_metadata', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
OLD = 'sha256:' + 'a' * 64
NEW = 'sha256:' + 'b' * 64


def metadata(path):
    info = path.stat()
    return stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid


class EnvironmentMetadata(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = self.root / 'versions.env'
        self.env.write_text('APP_VERSION=1.2.3\nOTHER_VERSION=2.0.0\n')
        self.svc = {'_dir': self.root, '_name': 'app', 'compose_service': 'app',
                    'image': 'busybox', 'version_variable': 'APP_VERSION'}

    def test_replace_preserves_metadata_under_different_umasks(self):
        for mask in (0o002, 0o022, 0o077):
            old_mask = os.umask(mask)
            try:
                for mode in (0o664, 0o640, 0o600):
                    with self.subTest(mask=mask, mode=mode):
                        self.env.chmod(mode)
                        before = metadata(self.env)
                        mod.replace_env(self.env, 'APP_VERSION', '1.2.4')
                        self.assertEqual(metadata(self.env), before)
                        self.assertEqual(self.env.read_text(), 'APP_VERSION=1.2.4\nOTHER_VERSION=2.0.0\n')
                        mod.replace_env(self.env, 'APP_VERSION', '1.2.3')
                        self.assertEqual(metadata(self.env), before)
            finally:
                os.umask(old_mask)

    def test_metadata_failure_leaves_original_untouched(self):
        self.env.chmod(0o664)
        before = metadata(self.env), self.env.read_bytes(), self.env.stat().st_ino
        with patch.object(mod.os, 'fchmod', side_effect=PermissionError('injected')):
            with self.assertRaises(PermissionError):
                mod.replace_env(self.env, 'APP_VERSION', '1.2.4')
        self.assertEqual((metadata(self.env), self.env.read_bytes(), self.env.stat().st_ino), before)
        self.assertEqual(list(self.root.glob('versions.env.tmp.*')), [])

    def test_candidate_env_is_private_and_source_unchanged(self):
        self.env.chmod(0o664)
        before = metadata(self.env), self.env.read_bytes()
        with mod.candidate_env(self.svc, '1.2.4') as candidate:
            self.assertEqual(metadata(candidate)[0], 0o600)
            self.assertEqual(mod.parse_env(candidate)['APP_VERSION'], '1.2.4')
        self.assertEqual((metadata(self.env), self.env.read_bytes()), before)

    def test_deployment_and_automatic_rollback_preserve_source_metadata(self):
        self.env.chmod(0o664)
        before = metadata(self.env)
        previous = mod.ImageVersion('1.2.3', 'busybox:1.2.3', OLD)
        upcoming = mod.ImageVersion('1.2.4', 'busybox:1.2.4', NEW)
        for fail in (False, True):
            with self.subTest(fail=fail):
                mod.replace_env(self.env, 'APP_VERSION', '1.2.3')
                root = self.root / ('rollback' if fail else 'success')
                root.mkdir(mode=0o700)
                conf = {'_backup_root': root, 'global': {}}
                with patch.object(mod, 'compose_config', return_value={}), \
                     patch.object(mod, 'compose'), \
                     patch.object(mod, 'tagged_image_id', return_value=OLD), \
                     patch.object(mod, 'health', side_effect=[mod.UpdateError('candidate failed'), 'old-cid'] if fail else ['new-cid']), \
                     patch.object(mod, 'emit'):
                    args = (conf, self.svc, {'volumes': [], 'binds': []}, previous, upcoming, previous.ref, None)
                    if fail:
                        with self.assertRaisesRegex(mod.UpdateError, 'candidate failed'):
                            mod.deploy_update(*args)
                    else:
                        mod.deploy_update(*args)
                self.assertEqual(metadata(self.env), before)
                self.assertEqual(mod.current_version(self.svc), '1.2.3' if fail else '1.2.4')
                backup = next((root / 'app').glob('*Z'))
                self.assertEqual(metadata(backup / 'versions.env')[0], 0o600)
                self.assertEqual(mod.parse_env(backup / 'versions.env')['APP_VERSION'], '1.2.3')

    def test_new_backup_entries_are_private_under_group_writable_umask(self):
        self.env.chmod(0o664)
        source = self.root / 'data'
        source.mkdir()
        (source / 'record').write_text('data')
        root = self.root / 'backups'
        def mock_docker(args, **kwargs):
            directory = Path(next(arg.split(',')[1].removeprefix('source=') for arg in args if arg.endswith('target=/backup')))
            with tarfile.open(directory / 'volume-00.tar', 'w') as archive:
                archive.add(source / 'record', arcname='record')
        before = metadata(self.env)
        old_mask = os.umask(0o002)
        try:
            with patch.object(mod, 'cmd', side_effect=mock_docker):
                path = mod.backup(self.svc, root, {'volumes': ['app_data'], 'binds': [
                    {'source': str(source), 'writable': True, 'kind': 'directory'}]}, '1.2.3', OLD)
        finally:
            os.umask(old_mask)
        for directory in (root, path.parent, path):
            self.assertEqual(metadata(directory)[0], 0o700)
            mod.private_backup_entry(directory, directory=True)
        for name in ('versions.env', 'manifest.json', 'volume-00.tar', 'bind-00.tar'):
            self.assertEqual(metadata(path / name)[0], 0o600)
            mod.private_backup_entry(path / name)
        self.assertEqual(metadata(self.env), before)


if __name__ == '__main__':
    unittest.main()
