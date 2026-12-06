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
            record = mod.record_staging(root, svc, ref, 'sha256:' + 'a' * 64)
            journal = record.parent / 'inflight.json'
            journal.touch()
            with patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'Interrupted deployment'):
                    mod.recover_staging(root, svc, True)
                command.assert_not_called()
            journal.unlink()
            with patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'b' * 64), \
                 patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'identity'):
                    mod.recover_staging(root, svc, True)
                command.assert_not_called()
            with patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'a' * 64), \
                 patch.object(mod, 'containers_using_tag', return_value=[{}]):
                with self.assertRaisesRegex(mod.UpdateError, 'used by'):
                    mod.recover_staging(root, svc, True)
            with patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'a' * 64), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                mod.recover_staging(root, svc)
                command.assert_not_called()
                self.assertTrue(record.exists())
            with patch.object(mod, 'tagged_image_id', side_effect=['sha256:' + 'a' * 64, 'sha256:' + 'a' * 64, None]), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                mod.recover_staging(root, svc, True, exclusive_docker=True)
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

    def test_existing_tag_requires_explicit_exclusive_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app'}
            ident = 'sha256:' + 'a' * 64
            path = mod.record_staging(root, svc, 'svc-update-build:' + 'a' * 32, ident)
            before = path.read_bytes()
            with patch.object(mod, 'tagged_image_id', return_value=ident), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'requires exclusive Docker access'):
                    mod.recover_staging(root, svc, True)
                command.assert_not_called()
            self.assertEqual(path.read_bytes(), before)

    def test_changed_identity_at_final_check_refuses_even_with_exclusive_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app'}
            ident = 'sha256:' + 'a' * 64
            path = mod.record_staging(root, svc, 'svc-update-build:' + 'a' * 32, ident)
            before = path.read_bytes()
            with patch.object(mod, 'tagged_image_id', side_effect=[ident, 'sha256:' + 'b' * 64]), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'changed during cleanup'):
                    mod.recover_staging(root, svc, True, exclusive_docker=True)
                command.assert_not_called()
            self.assertEqual(path.read_bytes(), before)

    def test_failed_removal_preserves_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app'}
            ident = 'sha256:' + 'a' * 64
            path = mod.record_staging(root, svc, 'svc-update-build:' + 'a' * 32, ident)
            before = path.read_bytes()
            with patch.object(mod, 'tagged_image_id', return_value=ident), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd', side_effect=mod.UpdateError('rm failed')):
                with self.assertRaisesRegex(mod.UpdateError, 'rm failed'):
                    mod.recover_staging(root, svc, True, exclusive_docker=True)
            self.assertEqual(path.read_bytes(), before)

    def test_inventory_is_read_only_and_checks_old_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app', 'compose_service': 'app', 'image': 'busybox'}
            path = root / 'app' / '20261205T000000Z'
            path.mkdir(parents=True)
            manifest = {'format': 3, 'scope': 'target', 'service': 'app',
                        'compose_service': 'app', 'old_version': '1.2.3',
                        'old_image_id': 'sha256:' + 'a' * 64, 'old_image_ref': 'app:old'}
            (path / 'manifest.json').write_text(json.dumps(manifest))
            with patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'b' * 64), \
                 patch('builtins.print') as output:
                mod.list_backups(root, svc)
                self.assertIn('MISSING_OR_CHANGED', output.call_args.args[0])
            with patch.object(mod, 'tagged_image_id', return_value='sha256:' + 'a' * 64), \
                 patch('builtins.print') as output:
                mod.list_backups(root, svc)
                self.assertIn('image_status=MATCH', output.call_args.args[0])
            self.assertTrue(path.exists())

    def test_invalid_inventory_entries_do_not_hide_valid_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = {'_name': 'app', 'compose_service': 'app', 'image': 'busybox'}
            ident = 'sha256:' + 'a' * 64
            valid = {'format': 3, 'scope': 'target', 'service': 'app',
                     'compose_service': 'app', 'old_version': '1.2.3',
                     'old_image_id': ident, 'old_image_ref': 'app:old'}
            entries = [valid, [], {**valid, 'old_image_id': None},
                       {**valid, 'old_image_id': 'sha256:short'},
                       {**valid, 'old_image_ref': []}, {**valid, 'local_image': False},
                       {**valid, 'old_version': 123}]
            for i, entry in enumerate(entries):
                path = root / 'app' / f'20261205T00000{i}Z' / 'manifest.json'
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(entry))
            before = {p: p.read_bytes() for p in root.rglob('manifest.json')}
            with patch.object(mod, 'tagged_image_id', return_value=ident) as inspect, \
                 patch('builtins.print') as output:
                mod.list_backups(root, svc)
                self.assertEqual(len(output.call_args_list), len(entries))
                for entry in output.call_args_list[:-1]:
                    self.assertIn('UNKNOWN', entry.args[0])
                self.assertIn('image_status=MATCH', output.call_args.args[0])
                inspect.assert_called_once_with('app:old')
            self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_restore_rejects_null_id_before_docker_or_data_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            svc = {'_name': 'app', 'compose_service': 'app', 'image': 'busybox'}
            (path / 'manifest.json').write_text(json.dumps({
                'format': 3, 'scope': 'target', 'service': 'app',
                'compose_service': 'app', 'old_version': '1.2.3', 'old_image_id': None}))
            with patch.object(mod, 'cmd') as command, patch.object(mod, 'compose') as compose:
                with self.assertRaisesRegex(mod.UpdateError, 'old_image_id'):
                    mod.restore(svc, path)
                command.assert_not_called()
                compose.assert_not_called()


class LocalBuildRecovery(unittest.TestCase):
    def test_git_guard_records_image_before_postcheck_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'versions.env').write_text('BASE_VERSION=1.2.3\n')
            svc = {'_dir': root, '_name': 'app', 'image': 'busybox',
                   'version_variable': 'BASE_VERSION', 'compose_service': 'app',
                   'local_build': {'base_argument': 'BASE_IMAGE', 'exclusive_staging_namespace': True}}
            conf = {'_backup_root': root / 'backup', 'global': {}}
            old, candidate = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
            images = {}

            def build(svc, file, ref):
                images[ref] = candidate
                return candidate

            def command(args, **kwargs):
                self.assertEqual(args[:3], ['docker', 'image', 'rm'])
                self.assertEqual(images.pop(args[-1]), candidate)

            def revision(svc, file):
                if images:
                    self.assertEqual(json.loads(mod.staging_path(conf['_backup_root'], svc).read_text())['id'], candidate)
                    return 'changed'
                return 'original'

            with patch.object(mod, 'compose_config', return_value={}), \
                 patch.object(mod, 'inspect_stack', return_value={'volumes': [], 'binds': []}), \
                 patch.object(mod, 'target_image', return_value='app:1.2.3'), \
                 patch.object(mod, 'image_id', return_value=old), \
                 patch.object(mod, 'verify_candidate', return_value='app:1.2.4'), \
                 patch.object(mod, 'tagged_image_id', side_effect=images.get), \
                 patch.object(mod, 'build_source_revision', side_effect=revision) as git, \
                 patch.object(mod, 'build_candidate', side_effect=build), \
                 patch.object(mod, 'containers_using_tag', return_value=[]), \
                 patch.object(mod, 'cmd', side_effect=command), \
                 patch.object(mod, 'deploy_update', return_value='backup') as deploy, \
                 patch.object(mod, 'emit'), patch.object(mod, 'prune_images'):
                with self.assertRaisesRegex(mod.UpdateError, 'Git revision changed'):
                    mod.do_upgrade(conf, svc, '1.2.4', True)
                deploy.assert_not_called()
                self.assertEqual(images, {})
                self.assertFalse(mod.staging_path(conf['_backup_root'], svc).exists())
                self.assertEqual((root / 'versions.env').read_text(), 'BASE_VERSION=1.2.3\n')
                git.side_effect = None
                git.return_value = 'original'
                mod.do_upgrade(conf, svc, '1.2.4', True)
                deploy.assert_called_once()
                self.assertEqual(images, {})
                self.assertFalse(mod.staging_path(conf['_backup_root'], svc).exists())

    def test_local_build_requires_explicit_namespace_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'versions.env').write_text('BASE_VERSION=1.2.3\n')
            svc = {'_dir': root, '_name': 'app', 'version_variable': 'BASE_VERSION',
                   'local_build': {'base_argument': 'BASE_IMAGE'}}
            conf = {'_backup_root': root / 'backup', 'global': {}}
            with patch.object(mod, 'cmd') as command:
                with self.assertRaisesRegex(mod.UpdateError, 'exclusive_staging_namespace'):
                    mod.do_upgrade(conf, svc, '1.2.4', True)
                command.assert_not_called()
                mod.do_upgrade(conf, svc, '1.2.4')
                command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
