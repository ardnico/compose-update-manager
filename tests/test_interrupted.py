"""Recovery tests: real journal/env files, mocked Docker and health."""
import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('svc_update_interrupted', Path(__file__).parents[1] / 'svc_update.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
OLD = 'sha256:' + 'a' * 64
NEW = 'sha256:' + 'b' * 64
CID = 'c' * 64
NEW_CID = 'd' * 64


class Interrupted(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / 'versions.env').write_text('APP_VERSION=1.2.3\n')
        (self.project / '.env').touch()
        (self.project / 'compose.yaml').write_text('services: {}\n')
        self.svc = {'_name': 'app', '_dir': self.project, 'compose_service': 'app',
                    'image': 'busybox', 'version_variable': 'APP_VERSION',
                    'health_url': 'http://127.0.0.1:1234/', 'enabled': True}
        self.conf = {'_backup_root': self.root / 'backups', 'global': {}, 'services': {'app': self.svc}}
        self.conf['_backup_root'].mkdir(mode=0o700)
        self.journal = self.conf['_backup_root'] / 'app' / 'inflight.json'
        self.previous = mod.ImageVersion('1.2.3', 'busybox:1.2.3', OLD)
        self.upcoming = mod.ImageVersion('1.2.4', 'busybox:1.2.4', NEW)

    def config(self, svc, file=None):
        version = mod.parse_env(file or self.project / 'versions.env')['APP_VERSION']
        return {'name': 'project', 'services': {'app': {'image': f'busybox:{version}'}}}

    def journal_stage(self, stage, **kwargs):
        with patch.object(mod, 'compose_config', side_effect=self.config):
            snapshot = mod.recovery_snapshot(self.svc, self.previous, self.upcoming,
                                             self.previous.ref, {'container_id': CID})
        return mod.make_journal(self.conf['_backup_root'], self.svc, stage,
                                old='1.2.3', new='1.2.4', **snapshot, **kwargs)

    def container(self, running=False, image=OLD, cid=CID):
        return {'Id': cid, 'Image': image, 'State': {'Running': running,
                'Status': 'running' if running else 'exited'}}

    def test_stopped_original_preview_then_start_without_restore(self):
        self.journal_stage('stopping')
        before = self.journal.read_bytes()
        with patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'tagged_image_id', return_value=OLD), \
             patch.object(mod, 'recovery_container', side_effect=[self.container(), self.container(), self.container(True)]), \
             patch.object(mod, 'compose') as compose, patch.object(mod, 'restore') as restore, \
             patch.object(mod, 'health') as health, patch.object(mod, 'emit') as emit:
            mod.recover_interrupted(self.conf, self.svc)
            self.assertEqual(self.journal.read_bytes(), before)
            compose.assert_not_called()
            health.assert_not_called()
            mod.recover_interrupted(self.conf, self.svc, True, automatic=True)
            compose.assert_called_once_with(self.svc, 'start', 'app', timeout=300)
            health.assert_called_once_with(self.svc, OLD)
            restore.assert_not_called()
            emit.assert_called_once()
        self.assertFalse(self.journal.exists())
        self.assertEqual(mod.current_version(self.svc), '1.2.3')

    def test_running_original_no_restart_and_staging_preserved(self):
        self.journal_stage('stopping')
        stage = self.journal.parent / 'staging.json'
        stage.write_text('unchanged')
        with patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'tagged_image_id', return_value=OLD), \
             patch.object(mod, 'recovery_container', return_value=self.container(True)), \
             patch.object(mod, 'compose') as compose, patch.object(mod, 'health'), patch.object(mod, 'emit'):
            mod.recover_interrupted(self.conf, self.svc, True)
        compose.assert_not_called()
        self.assertFalse(self.journal.exists())
        self.assertEqual(stage.read_text(), 'unchanged')

    def test_changed_env_image_container_and_health_preserve_journal(self):
        self.journal_stage('stopping')
        before = self.journal.read_bytes()
        for case in ('env', 'config', 'tag', 'container', 'health'):
            with self.subTest(case=case), \
                 patch.object(mod, 'compose_config', side_effect=self.config if case != 'config' else lambda *a: {}), \
                 patch.object(mod, 'tagged_image_id', return_value=NEW if case == 'tag' else OLD), \
                 patch.object(mod, 'recovery_container', return_value=self.container(True, cid=NEW_CID if case == 'container' else CID)), \
                 patch.object(mod, 'compose') as compose, patch.object(mod, 'health', side_effect=mod.UpdateError('unhealthy')):
                if case == 'env':
                    (self.project / 'versions.env').write_text('APP_VERSION=1.2.3\nOTHER=2\n')
                with self.assertRaises(mod.UpdateError):
                    mod.recover_interrupted(self.conf, self.svc, True)
                compose.assert_not_called()
                self.assertEqual(self.journal.read_bytes(), before)
                (self.project / 'versions.env').write_text('APP_VERSION=1.2.3\n')

    def test_ambiguous_and_legacy_stages_refuse_before_docker(self):
        for stage in ('deploying', 'rolling_back', 'unknown', 'backing_up'):
            self.journal_stage(stage)
            before = self.journal.read_bytes()
            with patch.object(mod, 'compose_config') as config, patch.object(mod, 'restore') as restore:
                with self.assertRaises(mod.UpdateError):
                    mod.recover_interrupted(self.conf, self.svc, True, automatic=True)
                config.assert_not_called()
                restore.assert_not_called()
            self.assertEqual(self.journal.read_bytes(), before)
        self.journal.write_text('{"stage":"stopping"}')
        with patch.object(mod, 'compose_config') as config, self.assertRaisesRegex(mod.UpdateError, 'Legacy'):
            mod.recover_interrupted(self.conf, self.svc, True)
        config.assert_not_called()

    def test_manual_backup_stage_can_resume_after_operator_review(self):
        self.journal_stage('backing_up')
        with patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'tagged_image_id', return_value=OLD), \
             patch.object(mod, 'recovery_container', side_effect=[self.container(), self.container(True)]), \
             patch.object(mod, 'compose') as compose, patch.object(mod, 'health'), patch.object(mod, 'emit'):
            mod.recover_interrupted(self.conf, self.svc, True)
        compose.assert_called_once_with(self.svc, 'start', 'app', timeout=300)
        self.assertFalse(self.journal.exists())

    def committed_fixture(self):
        name = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        path = self.journal.parent / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.mkdir(mode=0o700)
        mod.atom_write(path / 'versions.env', 'APP_VERSION=1.2.3\n')
        manifest = {'format': 3, 'scope': 'target', 'service': 'app', 'compose_service': 'app',
                    'created_at': name, 'old_version': '1.2.3', 'old_image_id': OLD,
                    'versions_sha256': mod.sha256(path / 'versions.env'), 'volumes': [], 'binds': []}
        mod.atom_write(path / 'manifest.json', json.dumps(manifest))
        self.journal_stage('committed', backup=str(path), committed_container=NEW_CID)
        mod.replace_env(self.project / 'versions.env', 'APP_VERSION', '1.2.4')
        return path

    def test_committed_finalizes_history_and_never_restores(self):
        path = self.committed_fixture()
        with patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'tagged_image_id', side_effect=lambda ref: NEW if ref == self.upcoming.ref else OLD), \
             patch.object(mod, 'recovery_container', return_value=self.container(True, NEW, NEW_CID)), \
             patch.object(mod, 'compose') as compose, patch.object(mod, 'restore') as restore, \
             patch.object(mod, 'health'), patch.object(mod, 'emit'):
            mod.recover_interrupted(self.conf, self.svc, True, automatic=True)
        self.assertFalse(self.journal.exists())
        self.assertTrue(path.exists())
        self.assertEqual(mod.current_version(self.svc), '1.2.4')
        self.assertEqual(mod.image_history(self.journal.with_name('image-history.json')),
                         [{'ref': self.previous.ref, 'id': OLD}])
        compose.assert_not_called()
        restore.assert_not_called()

    def test_committed_rejects_corrupt_backup_and_wrong_container(self):
        path = self.committed_fixture()
        before = self.journal.read_bytes()
        for corrupt in (False, True):
            if corrupt:
                (path / 'versions.env').write_text('corrupted')
            with patch.object(mod, 'compose_config', side_effect=self.config), \
                 patch.object(mod, 'tagged_image_id', side_effect=lambda ref: NEW if ref == self.upcoming.ref else OLD), \
                 patch.object(mod, 'recovery_container', return_value=self.container(True, NEW, NEW_CID if corrupt else CID)), \
                 patch.object(mod, 'compose') as compose, patch.object(mod, 'health') as health:
                with self.assertRaises(mod.UpdateError):
                    mod.recover_interrupted(self.conf, self.svc, True)
                compose.assert_not_called()
                health.assert_not_called()
            self.assertEqual(self.journal.read_bytes(), before)

    def test_run_opt_in_recovers_without_discovery_and_default_blocks(self):
        self.journal_stage('stopping')
        self.svc['auto_update'] = True
        for enabled in (False, True):
            self.svc['auto_recover'] = enabled
            with patch.object(sys, 'argv', ['svc-update', 'run', '--apply']), \
                 patch.object(mod, 'load_config', return_value=self.conf), \
                 patch.object(mod, 'recover_interrupted') as recover, patch.object(mod, 'discover') as discover:
                if enabled:
                    mod.main()
                    recover.assert_called_once_with(self.conf, self.svc, True, automatic=True)
                else:
                    with self.assertRaises(SystemExit) as exit_status:
                        mod.main()
                    self.assertEqual(exit_status.exception.code, 1)
                    recover.assert_not_called()
                discover.assert_not_called()

    def test_real_toml_auto_recover_run_and_failed_health(self):
        self.journal_stage('stopping')
        config = self.root / 'config.toml'
        config.write_text(f'''[global]
backup_root = "{self.conf['_backup_root']}"
[services.app]
enabled = true
auto_update = true
auto_recover = true
directory = "{self.project}"
compose_service = "app"
image = "busybox"
version_variable = "APP_VERSION"
health_url = "http://127.0.0.1:1234/"
''')
        before = self.journal.read_bytes()
        args = ['svc-update', '--config', str(config), 'run', '--apply']
        with patch.object(sys, 'argv', args), patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'tagged_image_id', return_value=OLD), \
             patch.object(mod, 'recovery_container', return_value=self.container()), \
             patch.object(mod, 'compose') as compose, patch.object(mod, 'health', side_effect=mod.UpdateError('unhealthy')), \
             patch.object(mod, 'emit') as emit, patch.object(mod, 'discover') as discover:
            with self.assertRaises(SystemExit) as status:
                mod.main()
            self.assertEqual(status.exception.code, 1)
            self.assertEqual(compose.call_args.args[1:], ('start', 'app'))
            self.assertEqual(emit.call_args.args[1], 'RECOVERY BLOCKED app')
            discover.assert_not_called()
        self.assertEqual(self.journal.read_bytes(), before)

    def test_verified_deployment_history_error_never_rolls_back(self):
        path = self.journal.parent / 'backup'
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.mkdir(mode=0o700)
        with patch.object(mod, 'compose_config', side_effect=self.config), \
             patch.object(mod, 'compose'), patch.object(mod, 'backup', return_value=path), \
             patch.object(mod, 'health', return_value=NEW_CID), \
             patch.object(mod, 'record_previous_image', side_effect=OSError('history write error')), \
             patch.object(mod, 'restore') as restore, patch.object(mod, 'emit'):
            with self.assertRaisesRegex(mod.UpdateError, 'no rollback'):
                mod.deploy_update(self.conf, self.svc, {'container_id': CID}, self.previous,
                                  self.upcoming, self.previous.ref, None)
        restore.assert_not_called()
        record = json.loads(self.journal.read_text())
        self.assertEqual(record['stage'], 'committed')
        self.assertEqual(record['committed_container'], NEW_CID)
        self.assertEqual(mod.current_version(self.svc), '1.2.4')


if __name__ == '__main__':
    unittest.main()
