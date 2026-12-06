"""Backup retention tests using real files and a mocked, read-only Docker lookup."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_retention', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
IDENT = 'sha256:' + 'a' * 64


class Retention(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parent = self.root / 'app'
        self.parent.mkdir(mode=0o700)
        self.svc = {'_name': 'app', 'compose_service': 'app', 'image': 'busybox',
                    'version_variable': 'BASE_VERSION', 'keep_backups': 2, 'backup_retention_days': 30}

    def generation(self, age, *, image=IDENT, parent=None):
        name = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=age)).strftime('%Y%m%dT%H%M%SZ')
        path = (parent or self.parent) / name
        path.mkdir(mode=0o700)
        env = path / 'versions.env'
        env.write_text('BASE_VERSION=1.2.3\n')
        archive = path / 'volume-00.tar'
        with tarfile.open(archive, 'w') as tar:
            entry = tarfile.TarInfo('data')
            entry.size = 4
            tar.addfile(entry, io.BytesIO(b'data'))
        manifest = {'format': 3, 'scope': 'target', 'service': 'app',
                    'compose_service': 'app', 'old_version': '1.2.3', 'old_image_id': image,
                    'created_at': name, 'versions_sha256': mod.sha256(env), 'binds': [],
                    'volumes': [{'volume': 'app_data', 'archive': archive.name,
                                 'sha256': mod.sha256(archive)}]}
        mod.atom_write(path / 'manifest.json', json.dumps(manifest))
        env.chmod(0o600)
        archive.chmod(0o600)
        return path

    def run_prune(self, apply=False, image=IDENT):
        with patch.object(mod, 'tagged_image_id', return_value=image), contextlib.redirect_stdout(io.StringIO()) as out:
            mod.prune_backups(self.root, self.svc, apply)
        return out.getvalue()

    def test_keep_count_and_age_intersection_and_dry_run(self):
        old, second, recent = (self.generation(n) for n in (80, 60, 1))
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertIn(f'{old.name}: WOULD_PRUNE', self.run_prune())
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.run_prune(True)
        self.assertFalse(old.exists())
        self.assertTrue(second.exists() and recent.exists())
        # A third recent generation is not expired despite being outside keep count.
        fresh = self.generation(2)
        third = self.generation(3)
        self.run_prune(True)
        self.assertTrue(fresh.exists() and third.exists())

    def test_invalid_policy_types_and_disabled(self):
        for keep, days in [(0, 30), (True, 30), (1, 0), (1, None), (None, 30), (1, 36501)]:
            with self.subTest(keep=keep, days=days), self.assertRaises(mod.UpdateError):
                mod.retention_policy({**self.svc, 'keep_backups': keep, 'backup_retention_days': days})
        self.svc.pop('keep_backups')
        self.svc.pop('backup_retention_days')
        old = self.generation(80)
        self.assertIn('disabled', self.run_prune(True))
        self.assertTrue(old.exists())

    def test_retained_matching_image_required(self):
        paths = [self.generation(age) for age in (80, 60, 1)]
        with self.assertRaisesRegex(mod.UpdateError, 'No retained verified generation'):
            self.run_prune(True, image=None)
        self.assertTrue(all(p.exists() for p in paths))

    def test_corrupt_linked_and_extra_files_preserved(self):
        old = self.generation(100)
        corrupt = self.generation(90)
        (corrupt / 'volume-00.tar').write_text('bad')
        extra = self.generation(80)
        (extra / 'notes').touch()
        linked = self.generation(70)
        sentinel = self.root / 'sentinel'
        sentinel.write_text('outside')
        (linked / 'versions.env').unlink()
        (linked / 'versions.env').symlink_to(sentinel)
        hard = self.generation(65)
        (hard / 'versions.env').unlink()
        os.link(sentinel, hard / 'versions.env')
        invalid = self.generation(55)
        (invalid / 'manifest.json').write_text('[]')
        self.generation(30)
        self.generation(1)
        sibling = self.root / 'sibling'
        sibling.mkdir()
        sibling_old = self.generation(110, parent=sibling)
        result = self.run_prune(True)
        self.assertFalse(old.exists())
        for path in (corrupt, extra, linked, hard, invalid):
            self.assertIn(f'{path.name}: KEEP_UNVERIFIED', result)
            self.assertTrue(path.exists())
        self.assertEqual(sentinel.read_text(), 'outside')
        self.assertTrue(sibling_old.exists())

    def test_invalid_path_and_mount_protected(self):
        old = self.generation(80)
        linked = self.parent / '20000101T000000Z'
        linked.symlink_to(old, target_is_directory=True)
        self.generation(60)
        self.generation(1)
        with patch.object(mod, 'mounted_paths', return_value={old / 'volume-00.tar'}):
            out = self.run_prune(True)
        self.assertIn(f'{old.name}: KEEP_UNVERIFIED', out)
        self.assertIn(f'{linked.name}: KEEP_UNVERIFIED', out)
        self.assertTrue(old.exists() and linked.is_symlink())

    def test_unresolved_transaction_and_quarantine_block(self):
        old = self.generation(80)
        self.generation(60)
        self.generation(1)
        for name in ('inflight.json', 'staging.json', '.prune-obsolete'):
            with self.subTest(name=name):
                marker = self.parent / name
                marker.touch()
                with self.assertRaises(mod.UpdateError):
                    self.run_prune(True)
                self.assertTrue(old.exists())
                marker.unlink()

    def test_unlink_failure_preserves_quarantine_and_other_generations(self):
        old, second, recent = [self.generation(age) for age in (80, 60, 1)]
        with patch.object(mod.os, 'unlink', side_effect=OSError('injected failure')):
            with self.assertRaisesRegex(OSError, 'injected failure'):
                self.run_prune(True)
        self.assertFalse(old.exists())
        quarantine = list(self.parent.glob('.prune-*'))
        self.assertEqual(len(quarantine), 1)
        self.assertTrue((quarantine[0] / 'manifest.json').exists())
        self.assertTrue(second.exists() and recent.exists())
        with self.assertRaisesRegex(mod.UpdateError, 'Interrupted backup pruning'):
            self.run_prune(True)

    def test_replaced_retained_image_blocks_apply(self):
        old = self.generation(80)
        self.generation(60)
        self.generation(1)
        with patch.object(mod, 'tagged_image_id', side_effect=[IDENT, None, None]):
            with self.assertRaisesRegex(mod.UpdateError, 'Retained verified generation changed'):
                mod.prune_backups(self.root, self.svc, True)
        self.assertTrue(old.exists())

    def test_cli_reads_toml_and_only_prunes_when_applied(self):
        old = self.generation(80)
        self.generation(60)
        self.generation(1)
        project = self.root / 'project'
        project.mkdir()
        (project / '.env').touch()
        (project / 'versions.env').write_text('BASE_VERSION=1.2.3\n')
        (project / 'compose.yaml').write_text('services: {}\n')
        config = self.root / 'config.toml'
        config.write_text(f'''[global]
backup_root = "{self.root}"
[services.app]
enabled = true
image = "busybox"
compose_service = "app"
directory = "{project}"
version_variable = "BASE_VERSION"
keep_backups = 2
backup_retention_days = 30
''')
        args = ['svc-update', '--config', str(config), 'prune-backups', 'app']
        with patch.object(mod, 'tagged_image_id', return_value=IDENT), patch.object(mod, 'cmd') as command:
            with patch.object(sys, 'argv', args):
                mod.main()
            self.assertTrue(old.exists())
            with patch.object(sys, 'argv', args + ['--apply']):
                mod.main()
            self.assertFalse(old.exists())
            command.assert_not_called()

    def test_unsafe_service_directory_rejected(self):
        self.parent.rmdir()
        outside = self.root / 'outside'
        outside.mkdir()
        self.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(mod.UpdateError, 'unsafe backup entry'):
            self.run_prune(True)


if __name__ == '__main__':
    unittest.main()
