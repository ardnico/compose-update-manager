"""CLI regression: real TOML, real bind archive, mocked Docker boundary."""
import importlib.util
import json
import stat
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_cli_restore', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class CliRestore(unittest.TestCase):
    def test_mixed_mount_manual_restore_from_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / 'app' / 'data'
            data.mkdir(parents=True)
            (data / 'record').write_text('old')
            (root / '.env').touch()
            (root / 'compose.yaml').write_text('services: {}')
            versions = root / 'versions.env'
            versions.write_text('APP_VERSION=1.2.4\nOTHER_VERSION=2.0.1\n')
            versions.chmod(0o664)
            before = versions.stat()
            backups = root / 'backups'
            archive = backups / 'app' / '20261204T000000Z'
            archive.mkdir(parents=True)
            (archive / 'versions.env').write_text('APP_VERSION=1.2.3\nOTHER_VERSION=2.0.0\n')
            mod.archive_bind(data, archive / 'bind.tar')
            with tarfile.open(archive / 'volume.tar', 'w') as tar:
                tar.add(data / 'record', arcname='record')
            manifest = {'format': 3, 'scope': 'target', 'service': 'app',
                        'compose_service': 'app', 'old_version': '1.2.3',
                        'old_image_id': 'sha256:' + 'a' * 64,
                        'versions_sha256': mod.sha256(archive / 'versions.env'),
                        'volumes': [{'volume': 'app_data', 'archive': 'volume.tar',
                                     'sha256': mod.sha256(archive / 'volume.tar')}],
                        'binds': [{'source': str(data), 'kind': 'directory', 'archive': 'bind.tar',
                                   'sha256': mod.sha256(archive / 'bind.tar')}]}
            (archive / 'manifest.json').write_text(json.dumps(manifest))
            journal = archive.parent / 'inflight.json'
            journal.write_text('{}')
            (data / 'record').write_text('new')
            (data / 'extra').touch()
            config = root / 'config.toml'
            config.write_text(f'''[global]
backup_root = "{backups}"
allowed_bind_roots = ["{root / 'app'}"]
[services.app]
enabled = true
image = "busybox"
compose_service = "app"
version_variable = "APP_VERSION"
directory = "{root}"
''')
            with patch.object(sys, 'argv', ['svc-update', '--config', str(config), 'restore',
                                            'app', '--backup-id', archive.name, '--apply']), \
                 patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'a' * 64), \
                 patch.object(mod, 'compose') as compose, \
                 patch.object(mod, 'cmd') as command, \
                 patch.object(mod, 'health') as health, \
                 patch.object(mod, 'emit'):
                mod.main()
            self.assertEqual((data / 'record').read_text(), 'old')
            self.assertFalse((data / 'extra').exists())
            self.assertEqual(versions.read_text(), 'APP_VERSION=1.2.3\nOTHER_VERSION=2.0.1\n')
            after = versions.stat()
            self.assertEqual(stat.S_IMODE(after.st_mode), 0o664)
            self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))
            self.assertFalse(journal.exists())
            self.assertEqual(compose.call_args_list[0].args[1:], ('stop', 'app'))
            self.assertIn('--no-deps', compose.call_args_list[-1].args)
            self.assertEqual(command.call_count, 1)
            self.assertIn('type=volume,source=app_data,target=/target', command.call_args.args[0])
            health.assert_called_once()


    def test_string_and_path_roots_have_same_safety_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed = root / 'allowed'
            data = allowed / 'data'
            data.mkdir(parents=True)
            outside = root / 'outside'
            outside.mkdir()
            link = root / 'link'
            link.symlink_to(allowed, target_is_directory=True)
            for value in (str(allowed), allowed):
                self.assertEqual(mod.check_bind_source(str(data), root / 'backup', [value], True), data)
                for rejected in (allowed, outside):
                    with self.assertRaises(mod.UpdateError):
                        mod.check_bind_source(str(rejected), root / 'backup', [value], True)
            for invalid in ('/', str(link), 'relative'):
                with self.assertRaises(mod.UpdateError):
                    mod.normalize_bind_roots([invalid])


if __name__ == '__main__':
    unittest.main()
