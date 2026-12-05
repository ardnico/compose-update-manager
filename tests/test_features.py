import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_new', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class VersionPolicies(unittest.TestCase):
    def test_policies(self):
        tags = ['1.27.1-alpine', '1.27.2-alpine', '1.28.0-alpine', '1.28.3-alpine',
                '1.29.0-alpine', '2.0.0-alpine', '2.0.2-alpine', '3.1.0-alpine',
                '1.27.3', '1.30.0-bookworm', 'latest', '1.28.0-alpine3.20']
        self.assertEqual(mod.next_version('1.27.0-alpine', tags, 'patch'), '1.27.1-alpine')
        self.assertEqual(mod.next_version('1.27.0-alpine', tags, 'minor'), '1.28.0-alpine')
        self.assertEqual(mod.next_version('1.27.0-alpine', tags, 'major'), '2.0.0-alpine')
        self.assertEqual(mod.next_version('1.27.0-alpine', tags, 'any'), '1.27.1-alpine')
        self.assertEqual(mod.next_version('1.27.0-alpine', tags, 'latest'), '3.1.0-alpine')
        self.assertIsNone(mod.next_version('1.27.0-alpine3.20', ['1.27.1-alpine'], 'patch'))
        self.assertEqual(mod.next_version('1.27.0', tags, 'patch'), '1.27.3')

    def test_versions_are_numeric_not_lexical(self):
        self.assertEqual(mod.next_version('1.9.9', ['1.10.0', '1.9.10'], 'any'), '1.9.10')
        self.assertEqual(mod.next_version('1.9.9', ['1.10.0', '1.9.10'], 'minor'), '1.10.0')
        self.assertIsNone(mod.next_version('1.9.9', ['1.9.9-alpine'], 'patch'))
        for invalid in ['latest', 'v1.2.3', '1.2', '1.02.3', '1.2.3-rc+dev']:
            with self.subTest(invalid=invalid), self.assertRaises(mod.UpdateError):
                mod.parse_version(invalid)
        with self.assertRaises(mod.UpdateError):
            mod.next_version('1.2.3', [], 'nonsense')


class ComposeFiles(unittest.TestCase):
    def test_compose_filename_auto_and_explicit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'docker-compose.yml').write_text('services: {}\n')
            self.assertEqual(mod.select_compose_files(root, {}), [root / 'docker-compose.yml'])
            (root / 'compose.yaml').write_text('services: {}\n')
            self.assertEqual(mod.select_compose_files(root, {}), [root / 'compose.yaml'])
            self.assertEqual(mod.select_compose_files(root, {'compose_file': 'docker-compose.yml'}),
                             [root / 'docker-compose.yml'])
            (root / 'custom.yaml').write_text('services: {}\n')
            self.assertEqual(mod.select_compose_files(root, {'compose_files': ['custom.yaml', 'docker-compose.yml']}),
                             [root / 'custom.yaml', root / 'docker-compose.yml'])
            for selector in [{'compose_file': '../outside.yml'}, {'compose_file': '/etc/compose.yml'},
                             {'compose_file': 'missing.yml'}, {'compose_files': []},
                             {'compose_files': ['compose.yaml', 'compose.yaml']}]:
                with self.subTest(selector=selector), self.assertRaises(mod.UpdateError):
                    mod.select_compose_files(root, selector)

    def test_compose_passes_explicit_files_and_nondependency_args(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ['.env', 'versions.env', 'docker-compose.yml', 'extra.yml']:
                (root / name).write_text('')
            svc = {'_dir': root, 'compose_files': ['docker-compose.yml', 'extra.yml']}
            with patch.object(mod, 'cmd', return_value='') as mock:
                mod.compose(svc, 'up', '-d', '--no-deps', 'nginx')
                cmd = mock.call_args.args[0]
                self.assertEqual(cmd.count('-f'), 2)
                self.assertEqual(cmd[cmd.index('-f') + 1], str(root / 'docker-compose.yml'))
                self.assertEqual(cmd[-4:], ['up', '-d', '--no-deps', 'nginx'])


class TargetOnly(unittest.TestCase):
    def test_shared_rw_bind_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'versions.env').write_text('NGINX_VERSION=1.2.3\n')
            data = root / 'app' / 'data'
            data.mkdir(parents=True)
            svc = {'_dir': root, 'compose_service': 'nginx', 'version_variable': 'NGINX_VERSION', 'image': 'nginx'}
            conf = {'services': {'nginx': {'image': 'nginx:1.2.3', 'volumes': [
                {'type': 'bind', 'source': str(data), 'target': '/data'}]},
                'app': {'volumes': [{'type': 'bind', 'source': str(data), 'target': '/data'}]}}, 'volumes': {}}
            with self.assertRaisesRegex(mod.UpdateError, 'overlaps'):
                mod.inspect_stack(svc, conf, root / 'backups', [root / 'app'])

    def test_target_only_restart_update_and_early_recover(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'versions.env').write_text('NGINX_VERSION=1.2.3\n')
            svc = {'_name': 'nginx', '_dir': root, 'compose_service': 'nginx', 'version_variable': 'NGINX_VERSION', 'image': 'nginx'}
            conf = {'_backup_root': root / 'backups', 'global': {}}
            calls = []
            def fake_compose(_svc, *args, **kwargs):
                calls.append(args)
                if args[0] == 'stop':
                    return ''
                return 'cid'
            with patch.object(mod, 'compose', side_effect=fake_compose), \
                 patch.object(mod, 'compose_config', return_value={'services': {'nginx': {'image': 'nginx:1.2.3'}}}), \
                 patch.object(mod, 'inspect_stack', return_value={'volumes': [], 'binds': []}), \
                 patch.object(mod, 'verify_candidate', return_value='nginx:1.2.4'), \
                 patch.object(mod, 'cmd', return_value='sha256:test'), \
                 patch.object(mod, 'backup', return_value=root / 'dummy'), \
                 patch.object(mod, 'health'), \
                 patch.object(mod, 'emit'):
                mod.do_upgrade(conf, svc, '1.2.4', apply=True)
            self.assertIn(('stop', 'nginx'), calls)
            self.assertIn(('up', '-d', '--no-deps', '--no-build', '--pull', 'never', 'nginx'), calls)
            self.assertNotIn(('down',), calls)
            self.assertEqual(mod.current_version(svc), '1.2.4')

    def test_format3_restore_touches_target_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_versions = 'NGINX_VERSION=1.2.3\nAPP_VERSION=2.0.0\n'
            (root / 'versions.env').write_text('NGINX_VERSION=1.2.4\nAPP_VERSION=2.1.0\n')
            path = root / 'archive'
            path.mkdir()
            (path / 'versions.env').write_text(old_versions)
            manifest = {'format': 3, 'scope': 'target', 'service': 'nginx',
                        'compose_service': 'nginx', 'old_version': '1.2.3',
                        'old_image_id': 'sha256:' + 'a' * 64, 'versions_sha256': mod.sha256(path / 'versions.env'),
                        'volumes': [], 'binds': []}
            (path / 'manifest.json').write_text(json.dumps(manifest))
            svc = {'_name': 'nginx', '_dir': root, 'compose_service': 'nginx', 'image': 'nginx', 'version_variable': 'NGINX_VERSION'}
            events = []
            with patch.object(mod, 'compose', side_effect=lambda _svc, *args, **kwargs: events.append(args)), \
                 patch.object(mod, 'cmd', return_value='sha256:' + 'a' * 64), \
                 patch.object(mod, 'health'):
                mod.restore(svc, path)
            self.assertEqual((root / 'versions.env').read_text(), 'NGINX_VERSION=1.2.3\nAPP_VERSION=2.1.0\n')
            self.assertEqual(events, [('stop', 'nginx'),
                ('up', '-d', '--no-deps', '--no-build', '--pull', 'never', 'nginx')])
            with patch.object(mod, 'compose') as run, patch.object(mod, 'tagged_image_id', return_value=None):
                with self.assertRaisesRegex(mod.UpdateError, 'Old image is missing or changed'):
                    mod.restore(svc, path)
                run.assert_not_called()

    def test_old_backup_rejected_before_any_changes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'manifest.json').write_text(json.dumps({'format': 2, 'service': 'nginx'}))
            svc = {'_name': 'nginx', 'compose_service': 'nginx'}
            with patch.object(mod, 'compose') as run:
                with self.assertRaisesRegex(mod.UpdateError, 'Incompatible backup scope'):
                    mod.restore(svc, root)
                run.assert_not_called()


class LocalBuild(unittest.TestCase):
    def test_optional_git_guard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc = {'_dir': root, 'compose_service': 'app', 'local_build': {'require_clean_git': True}}
            config = {'services': {'app': {'build': {'context': str(root)}}}}
            with patch.object(mod, 'compose_config', return_value=config), \
                 patch.object(mod, 'cmd', side_effect=['', 'abc123']):
                self.assertEqual(mod.build_source_revision(svc, root / 'versions.env'), 'abc123')
            with patch.object(mod, 'compose_config', return_value=config), \
                 patch.object(mod, 'cmd', return_value=' M Dockerfile'):
                with self.assertRaisesRegex(mod.UpdateError, 'dirty'):
                    mod.build_source_revision(svc, root / 'versions.env')


    def test_candidate_may_only_change_output_tag_and_base_argument(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = root / 'versions.env'
            env.write_text('BASE_VERSION=1.2.3\n')
            svc = {'_dir': root, 'image': 'busybox', 'version_variable': 'BASE_VERSION',
                   'compose_service': 'app', 'local_build': {'base_argument': 'BASE_IMAGE'}}
            old = {'services': {'app': {'image': 'my-app:release-1.2.3',
                                        'build': {'args': {'BASE_IMAGE': 'busybox:1.2.3', 'OTHER': 'fixed'}}}}}
            new = {'services': {'app': {'image': 'my-app:release-1.2.4',
                                        'build': {'args': {'BASE_IMAGE': 'busybox:1.2.4', 'OTHER': 'fixed'}}}}}
            with patch.object(mod, 'compose_config', return_value=new):
                self.assertEqual(mod.verify_candidate(svc, '1.2.4', old, env), 'my-app:release-1.2.4')
                new['services']['app']['build']['args']['OTHER'] = 'changed'
                with self.assertRaisesRegex(mod.UpdateError, 'changes settings outside'):
                    mod.verify_candidate(svc, '1.2.4', old, env)


class ImageRetention(unittest.TestCase):
    def test_only_expired_matching_unused_tags_are_removed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / 'web' / 'image-history.json'
            other = root / 'worker' / path.name
            history = [{'ref': f'app:{tag}', 'id': f'sha256:{tag}'}
                       for tag in ['previous', 'busy', 'shared', 'moved', 'expired']]
            mod.write_image_history(path, history)
            mod.write_image_history(other, [{'ref': 'docker.io/library/app:shared', 'id': 'sha256:shared'}])
            svc = {'_name': 'web', 'keep_previous_images': 1}
            conf = {'services': {'web': svc, 'worker': {'keep_previous_images': 1}}}
            found = {'app:busy': 'sha256:busy', 'app:moved': 'sha256:changed', 'app:expired': 'sha256:expired'}
            with patch.object(mod, 'tagged_image_id', side_effect=found.__getitem__), \
                 patch.object(mod, 'containers_using_tag', side_effect=lambda ref, _: ref == 'app:busy'), \
                 patch.object(mod, 'cmd') as command, patch('builtins.print'):
                mod.prune_images(conf, svc, path, 'app:current')
            command.assert_called_once_with(['docker', 'image', 'rm', '--no-prune', 'app:expired'])
            self.assertEqual(mod.image_history(path), history[:3])


if __name__ == '__main__':
    unittest.main()
