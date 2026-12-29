from pathlib import Path
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / 'deploy-local.sh'
from deploy_local.py import app, compose_gen, options_schema, secrets_mgr as sm


def storage_compose_fixture(directory, *, legacy=False):
    """Supply the fake Docker model in script-only test archives."""
    source = STAGE / 'linux-storage-only-compose.yml'
    if source.is_file():
        return source
    fixture = directory / source.name
    images = {
        'postgres': 'postgres:18.7-alpine3.24',
        'redis': 'redis:8.10.1-alpine3.23',
        'rustfs': 'rustfs/rustfs:1.0.7',
        'rustfs-init': 'rustfs/rc:v0.1.38',
        'mega2': 'genedna/mega2:latest',
    }
    services = {name: {'image': image} for name, image in images.items()}
    if legacy:
        services['postgres']['environment'] = {'POSTGRES_PASSWORD': 'mega2_local_password'}
        services['rustfs']['environment'] = {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfs_secret'}
    fixture.write_text(json.dumps({'services': services}), encoding='utf-8')
    return fixture


# Unpack and verify the wizard runtime before stubbing run_py. The manifest
# precheck needs its modules in the parent shell before apply_stack starts.
WIZARD_BOOTSTRAP = f'source "{SCRIPT}"; run_py normalize-size 1G >/dev/null'


ENGINE_FIXTURE = r"""
export ENGINE_SNAPSHOT='{"DaemonID":"test-daemon","ServerAPIVersion":"1.47","endpoint":"unix:///var/run/docker.sock","mode":"rootful"}'
export ENGINE_ENDPOINT=""
dl_engine_check() { return 0; }
dl_assert_engine_pin() { return 0; }
dl_compose_caps() {
    echo '{"version":"2.24.4","override":true,"pull_policy":"never","up":{"pull":true},"run":{"pull":true}}'
}
dl_resources() {
    cat >/dev/null
    echo '{"warnings":[],"compose":{"up":{"pull":true},"run":{"pull":true}},"digests":{}}'
}
dl_volumes() { cat >/dev/null; echo '[]'; }
"""


class Secrets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / 'home'
        self.home.mkdir(mode=0o700)
        self.root = self.base / 'secrets' / 'alpha'

    def test_dl07_independent_private_persistent(self):
        seen = set()
        for root in (self.root, self.root.with_name('beta')):
            env = sm.ensure_project_secrets(root, mode='megaui')
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            for path in root.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            for value in (env['postgres']['POSTGRES_PASSWORD'], *env['rustfs'].values(),
                          env['megaui-next']['BETTER_AUTH_SECRET'], env['megaui-collab']['MEGA_COLLAB_INTERNAL_TOKEN']):
                self.assertEqual(len(bytes.fromhex(value)), 32)
                self.assertNotIn(value, seen)
                seen.add(value)
            self.assertEqual(env, sm.ensure_project_secrets(root, mode='megaui', existing=True))

    def test_dl07_services_replace_defaults(self):
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        services = {name: {'environment': {'POSTGRES_PASSWORD': 'obsolete', 'SAFE': 'yes'}}
                    for name in [*env, 'redis', 'nginx']}
        rendered = compose_gen.secure_compose({'services': services}, self.root, env)
        self.assertNotIn('obsolete', json.dumps(rendered))
        for name, service in rendered['services'].items():
            self.assertEqual(service['environment'], {'SAFE': 'yes'})
            if name in ('redis', 'nginx'):
                self.assertNotIn('env_file', service)
            else:
                self.assertEqual(service['env_file'], [{'path': str(self.root / (name + '.env')), 'format': 'raw'}])
            if name in ('redis', 'nginx', 'rustfs', 'rustfs-init', 'megaui-collab'):
                self.assertNotIn(env['postgres']['POSTGRES_PASSWORD'], json.dumps(rendered['services'][name]))
                if name in env:
                    self.assertNotIn(env['postgres']['POSTGRES_PASSWORD'], json.dumps(env[name]))
        self.assertEqual(set(env['postgres']), {'POSTGRES_PASSWORD'})
        self.assertNotIn('DATABASE_ADMIN_URL', env['megaui-next'])

    def test_dl07_encode_once_raw_s3(self):
        explicit = {'database.password': '$%@ /%40', 'secrets.rustfs_secret_key': '$%@#=raw', 'test.password': 'unused'}
        env = sm.ensure_project_secrets(self.root, explicit_secrets=explicit)
        self.assertIn(':%24%25%40%20%2F%2540@', env['mega2']['MEGA_DATABASE__DB_URL'])
        self.assertEqual(env['rustfs']['RUSTFS_SECRET_KEY'], '$%@#=raw')
        self.assertEqual(env['mega2']['MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY'], '$%@#=raw')
        self.assertNotIn('unused', ''.join(p.read_text() for p in self.root.iterdir()))

    def test_dl07_invalid_control_before_write(self):
        for c in ('\n', '\r', '\t', '\x00', '\x1b', '\x7f', '\x85'):
            with self.subTest(c=c), self.assertRaises(sm.Refusal) as ctx:
                sm.ensure_project_secrets(self.root, explicit_secrets={'database.password': 'bad' + c})
            self.assertEqual(ctx.exception.code, 'INVALID_SECRET')
            self.assertFalse(self.root.exists())

    def test_dl07_unmanaged_volume_and_bind(self):
        bind = self.base / 'data'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        for kw in ({'existing': True}, {'pgdata': bind}, {'pgdata': bind, 'wipe': True}):
            with self.subTest(kw=kw), self.assertRaises(sm.Refusal) as ctx:
                sm.ensure_project_secrets(self.root, **kw)
            self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')
            self.assertFalse(self.root.exists())
        saved_env = sm.ensure_project_secrets(self.root)
        old_pw = saved_env['postgres']['POSTGRES_PASSWORD']
        with self.assertRaises(sm.Refusal) as ctx_wipe:
            sm.ensure_project_secrets(self.root, pgdata=bind, wipe=True)
        self.assertEqual(ctx_wipe.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], old_pw)

    def _assert_no_default_secret_values(self, raw_json, parsed_doc):
        self.assertIn('"secrets.rustfs_secret_key": "<redacted>"', raw_json)
        self.assertNotIn(r'rustfs\u005fsecret', raw_json)
        defaults = (
            'rustfs_secret',
            'mega2_local_password',
            'mega2-local-website-auth-secret',
            'mega2-local-collab-token',
            'mega2-local-website-mail-bearer',
        )
        serialized_values = json.dumps(list(parsed_doc.get('values', {}).values()), ensure_ascii=False)
        for default_val in defaults:
            self.assertNotIn(f': "{default_val}"', raw_json)
            self.assertNotIn(f'={default_val}', raw_json)
            self.assertNotIn(default_val, serialized_values)

    def test_dl07_cli_masks_nested_secrets_and_dsn(self):
        state = options_schema.initial_state(environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(self.base)})
        for key, spec in options_schema.OPTIONS.items():
            if spec['secret']:
                state['values'][key] = 'postgres://user:canary@db.invalid/mega2' if spec['type'] == 'dsn' else 'canary'
        doc = options_schema.state_document(state, redact=True)
        raw = options_schema.json_bytes(doc).decode('utf-8')
        self.assertNotIn('canary', raw)
        self.assertEqual(doc['values']['test.password'], '<redacted>')
        self.assertEqual(doc['values']['database.password'], '<redacted>')
        self.assertEqual(doc['values']['database.external_mega2_url'], '<redacted>')
        self.assertEqual(doc['values']['database.external_admin_url'], '<redacted>')
        parsed = json.loads(raw)
        self.assertEqual(parsed['values']['secrets.rustfs_secret_key'], '<redacted>')
        self._assert_no_default_secret_values(raw, parsed)

        # Pure serialization & `config show` must never create or chmod ~/.mega2/secrets/mega2.
        default_dir = self.home / '.mega2' / 'secrets' / 'mega2'
        self.assertFalse(default_dir.exists())
        options_schema.state_document(options_schema.initial_state(environ={'HOME': str(self.home)}), redact=True)
        self.assertFalse(default_dir.exists())
        default_dir.mkdir(parents=True, mode=0o750)
        os.chmod(default_dir, 0o750)
        options_schema.state_document(options_schema.initial_state(environ={'HOME': str(self.home)}), redact=True)
        self.assertEqual(stat.S_IMODE(default_dir.stat().st_mode), 0o750)
        out_show = io.StringIO()
        rc_show = app.cli_main(['config', 'show'], environ={'HOME': str(self.home)}, stdout=out_show, stderr=io.StringIO())
        self.assertEqual(rc_show, 0)
        self.assertEqual(stat.S_IMODE(default_dir.stat().st_mode), 0o750)

    def test_dl07_state_document_subset_schema_without_secrets_dir(self):
        subset = {'test.password': options_schema.OPTIONS['test.password']}
        state = options_schema.initial_state(schema=subset, environ={'HOME': str(self.home)})
        doc = options_schema.state_document(state, redact=True, schema=subset)
        self.assertEqual(doc['paths'], {})
        self.assertEqual(doc['values'], {'test.password': '<redacted>'})

        full_state = options_schema.initial_state(environ={'HOME': str(self.home)})
        full_subset_doc = options_schema.state_document(full_state, redact=True, schema=subset)
        self.assertEqual(full_subset_doc['paths'], {})

        with_secrets_dir = {
            'deployment.deploy_dir': options_schema.OPTIONS['deployment.deploy_dir'],
            'deployment.project_name': options_schema.OPTIONS['deployment.project_name'],
            'paths.secrets_dir': options_schema.OPTIONS['paths.secrets_dir'],
            'test.password': options_schema.OPTIONS['test.password'],
        }
        sec_state = options_schema.initial_state(
            schema=with_secrets_dir,
            environ={'HOME': str(self.home)},
        )
        sec_doc = options_schema.state_document(sec_state, redact=True, schema=with_secrets_dir)
        expected_dir = str(self.home / '.mega2' / 'secrets' / 'mega2')
        self.assertEqual(sec_doc['paths'], {'project_dir': expected_dir, 'secrets_dir': expected_dir})
        self.assertEqual(sec_doc['values']['test.password'], '<redacted>')

    def test_dl07_cli_env_and_secret_file(self):
        source = self.base / 'secret'
        sm.atomic_write(source, 'canary-credential')
        deploy_dir = self.base / 'deploy'
        preview_tmp = self.base / 'tmp'
        preview_tmp.mkdir(mode=0o700)
        args = ['--dry-run', '--mode=storage-only', '--secret-file', 'test.password=' + str(source), '--print-config']
        out = io.StringIO()
        err = io.StringIO()
        rc = app.cli_main(
            args,
            environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir), 'TMPDIR': str(preview_tmp)},
            stdout=out,
            stderr=err,
        )
        self.assertEqual(rc, 0, err.getvalue())
        self.assertFalse((deploy_dir / 'secrets').exists())
        self.assertNotIn('canary-credential', out.getvalue())
        doc = json.loads(out.getvalue())
        self.assertEqual(doc['provenance']['test.password'], 'secret-file')
        self._assert_no_default_secret_values(out.getvalue(), doc)
        for key, spec in options_schema.OPTIONS.items():
            if spec['secret']:
                self.assertEqual(doc['values'][key], '<redacted>')
        self.assertEqual(doc['paths']['project_dir'], str(deploy_dir / 'secrets' / 'mega2'))

    def test_dl07_public_entrypoint_project_selector_and_secret_validation(self):
        deploy_root = self.base / 'deploy-pub'
        sec_file = self.base / 'pg-secret'
        sm.atomic_write(sec_file, 'pub$%@secret')
        proc_env = {'PATH': os.environ['PATH'], 'HOME': str(self.home), 'TMPDIR': str(self.base), 'MEGA2_DEPLOY_DIR': str(deploy_root)}

        # Public CLI uses --set deployment.project_name=... (not -p) for --print-config.
        p_ok = subprocess.run(
            [str(SCRIPT), '--set', 'deployment.project_name=alpha', '--print-config'],
            env=proc_env,
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(p_ok.stdout)
        self.assertEqual(Path(doc['paths']['secrets_dir']).resolve(), (deploy_root / 'secrets' / 'alpha').resolve())
        self.assertEqual(doc['values']['database.password'], '<redacted>')

        # -p is rejected by app.py CLI dispatch.
        p_bad = subprocess.run(
            [str(SCRIPT), '-p', 'alpha', '--print-config'],
            env=proc_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_bad.returncode, 2)
        self.assertEqual(json.loads(p_bad.stderr)['error']['code'], 'UNKNOWN_ARGUMENT')

        # Standalone --secret-file without --print-config validates inputs without leaking or writing secrets.
        deploy_val = self.base / 'deploy-val'
        proc_env_val = dict(proc_env, MEGA2_DEPLOY_DIR=str(deploy_val))
        p_val = subprocess.run(
            [str(SCRIPT), '--secret-file', f'database.password={sec_file}'],
            env=proc_env_val,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p_val.stdout, '')
        self.assertNotIn('pub$%@secret', p_val.stdout + p_val.stderr)
        self.assertFalse((deploy_val / 'secrets').exists())

    def test_dl07_private_website_keys_only_in_web_file(self):
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        model = {'services': {name: {'environment': {'SMTP_PASS': 's3cr$$t'}} for name in ('megaui-next', 'nginx')}}
        path = sm.write_model(self.root, model, env, {})
        self.assertNotIn('s3cr', path.read_text())
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 's3cr$t')
        self.assertFalse((self.root / 'nginx.env').exists())

    def test_dl07_reinstall_preserves_private_web_values(self):
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        model = {'services': {'megaui-next': {}}}
        sm.write_model(self.root, model, env, {'megaui.smtp_password': 'smtp-value'})
        rerun = sm.ensure_project_secrets(self.root, mode='megaui', existing=True)
        sm.write_model(self.root, model, rerun, {})
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'smtp-value')
        self.assertNotIn('smtp-value', (self.root / 'deploy-local.compose.yml').read_text())

    def test_dl07_derived_dsn_is_masked_and_port_follows_schema(self):
        state = options_schema.initial_state(environ={'HOME': str(self.home)})
        self.assertEqual(state['values']['ports.postgres'], 15433)
        self.assertEqual(state['values']['mega2.public_url'], 'http://127.0.0.1:9000')
        options_schema.apply_value(state, 'database.external_mega2_url', 'postgres://app:secret-dsn-token@pg.invalid/db', 'cli')
        doc = options_schema.state_document(state, redact=True)
        self.assertEqual(doc['values']['database.external_mega2_url'], '<redacted>')
        self.assertNotIn('secret-dsn-token', json.dumps(doc))

    def test_dl07_preview_and_symlink(self):
        sm.ensure_project_secrets(self.root, dry_run=True)
        self.assertFalse(self.root.exists())
        self.root.parent.mkdir()
        self.root.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(sm.Refusal) as ctx:
            sm.ensure_project_secrets(self.root)
        self.assertEqual(ctx.exception.code, 'UNSAFE_PATH')

    def test_dl07_print_config_creates_project_dir_and_no_default_leak(self):
        sec_file = self.base / 'db-pass'
        sm.atomic_write(sec_file, 'canary-db-pass-value')
        deploy_root = self.base / 'deploy-live'
        dry_root = self.base / 'deploy-dry'
        env_live = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.home),
            'TMPDIR': str(self.base),
            'MEGA2_DEPLOY_DIR': str(deploy_root),
        }
        proc_live = subprocess.run(
            [str(SCRIPT), '--mode=storage-only', '--secret-file', f'test.password={sec_file}', '--print-config'],
            env=env_live,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn('canary-db-pass-value', proc_live.stdout + proc_live.stderr)
        doc_live = json.loads(proc_live.stdout)
        self._assert_no_default_secret_values(proc_live.stdout, doc_live)
        self.assertEqual(doc_live['provenance']['test.password'], 'secret-file')
        self.assertEqual(doc_live['values']['secrets.rustfs_secret_key'], '<redacted>')
        pdir = Path(doc_live['paths']['project_dir']).resolve()
        self.assertEqual(pdir, (deploy_root / 'secrets' / 'mega2').resolve())
        self.assertTrue(pdir.is_dir())
        self.assertEqual(stat.S_IMODE(pdir.stat().st_mode), 0o700)

        show_root = self.base / 'deploy-show'
        env_show = dict(env_live, MEGA2_DEPLOY_DIR=str(show_root))
        proc_show = subprocess.run(
            [str(SCRIPT), 'config', 'show'],
            env=env_show,
            capture_output=True,
            text=True,
            check=True,
        )
        self._assert_no_default_secret_values(proc_show.stdout, json.loads(proc_show.stdout))
        self.assertFalse((show_root / 'secrets').exists())

        env_dry = dict(env_live, MEGA2_DEPLOY_DIR=str(dry_root))
        proc_dry = subprocess.run(
            [str(SCRIPT), '--non-interactive', '--dry-run', '--mode=storage-only', '--print-config'],
            env=env_dry,
            capture_output=True,
            text=True,
            check=True,
        )
        self._assert_no_default_secret_values(proc_dry.stdout, json.loads(proc_dry.stdout))
        self.assertEqual(list(dry_root.rglob('*')), [])

        rendered_env = sm.ensure_project_secrets(
            self.base / 'rendered-check' / 'secrets' / 'mega2',
            mode='megaui',
            dry_run=True,
        )
        rendered_compose = compose_gen.secure_compose(
            {
                'services': {
                    'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}},
                    'rustfs-init': {'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}},
                    'mega2': {'environment': {'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret'}},
                    'megaui-next': {'environment': {'S3_ACCESS_KEY_SECRET': 'rustfs_secret'}},
                }
            },
            self.base / 'rendered-check' / 'secrets' / 'mega2',
            rendered_env,
        )
        self.assertNotIn('rustfs_secret', json.dumps(rendered_compose))
        for svc_env in rendered_env.values():
            for val in svc_env.values():
                self.assertNotIn('rustfs_secret', val)

        real_target = self.base / 'sym-target'
        real_target.mkdir(mode=0o700)
        sym_root = self.base / 'sym-deploy'
        sym_root.symlink_to(real_target, target_is_directory=True)
        with self.assertRaises(options_schema.ConfigError) as ctx_sym:
            options_schema._ensure_private_project_dir(sym_root / 'secrets' / 'mega2', environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(sym_root)})
        self.assertEqual(ctx_sym.exception.code, 'UNSAFE_PATH')

    def test_dl07_external_gateway_merge_order_no_secret_env_and_rustfs_access_key(self):
        gw_state = self.root
        gw_state.mkdir(parents=True, mode=0o700)
        base_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'ports': [{'published': 29000, 'target': 9000}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'entrypoint': ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2', 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret', 'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN': 'old-admin', 'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://megaui-next:7001'}, 'ports': [{'published': 9000, 'target': 8000}]},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest', 'environment': {'DATABASE_URL': 'postgres://mega2:mega2_local_password@postgres:5432/megaui', 'DATABASE_ADMIN_URL': 'postgres://mega2:mega2_local_password@postgres:5432/postgres'}},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest', 'environment': {'MEGA_COLLAB_INTERNAL_TOKEN': 'mega2-local-collab-token'}, 'ports': [{'published': 7002, 'target': 7002}]},
                'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'BETTER_AUTH_SECRET': 'mega2-local-website-auth-secret', 'S3_ACCESS_KEY_SECRET': 'rustfs_secret'}, 'ports': [{'published': 7001, 'target': 7001}]},
            }
        }
        eff_json = self.base / 'effective.json'
        gw_json = self.base / 'gateway.json'
        eff_json.write_text(json.dumps(base_model), encoding='utf-8')
        app.gateway_overlay(str(eff_json), str(gw_json), str(gw_state), '192.0.2.24', 'workspace.mega2.internal', '8443', '9443', '10443')
        gw_model = json.loads(gw_json.read_text(encoding='utf-8'))
        merged = json.loads(json.dumps(base_model))
        for svc_name, svc_patch in gw_model['services'].items():
            target = merged['services'].setdefault(svc_name, {})
            if 'environment' in svc_patch:
                target.setdefault('environment', {}).update(svc_patch['environment'])
            for k, v in svc_patch.items():
                if k != 'environment':
                    target[k] = v

        env = sm.ensure_project_secrets(gw_state, mode='megaui')
        out_path = sm.write_model(gw_state, merged, env, {})
        rendered = json.loads(out_path.read_text(encoding='utf-8'))
        self.assertIn('nginx', rendered['services'])
        self.assertNotIn('env_file', rendered['services']['nginx'])
        for svc_name, svc in rendered['services'].items():
            svc_env = svc.get('environment') or {}
            self.assertEqual(set(svc_env) & sm.SERVICE_KEYS, set(), svc_name)
        entry = ' '.join(rendered['services']['rustfs-init']['entrypoint'])
        self.assertIn('$$RUSTFS_ACCESS_KEY', entry)
        self.assertIn('$$RUSTFS_SECRET_KEY', entry)
        self.assertNotIn(' 9000 rustfs ', entry)
        self.assertEqual(rendered['services']['mega2']['environment']['MEGA_CEDAR__ENFORCEMENT'], 'enforce')

    def test_dl07_wizard_confirmed_wipe_reinitializes_unmanaged_volumes(self):
        self.root.mkdir(parents=True, mode=0o700)
        (self.root / 'install.lock').touch()
        # Unverified wipe while volume still exists must refuse to publish credentials.
        with patch.object(sm, 'inspect_volumes', return_value=True):
            with self.assertRaises(sm.Refusal) as ctx_keep:
                sm.wizard([str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
            self.assertEqual(ctx_keep.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_create:
                sm.wizard([str(self.root), 'storage-only', 'postgres:5432', 'create', '', '', ''])
            self.assertEqual(ctx_create.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_wipe:
                sm.wizard([str(self.root), 'storage-only', 'postgres:5432', 'wipe', '', '', ''])
            self.assertEqual(ctx_wipe.exception.code, 'UNMANAGED_VOLUME')
            self.assertFalse((self.root / 'postgres.env').exists())

            # Staging privately succeeds without touching live self.root.
            stage_dir = self.base / 'stage-wipe'
            stage_dir.mkdir(mode=0o700)
            src_json = self.base / 'final.json'
            src_json.write_text(json.dumps({'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}), encoding='utf-8')
            sm.stage_wipe([str(stage_dir), 'storage-only', 'postgres:5432', '', '', str(src_json), str(stage_dir / 'cand.yml')])
            self.assertTrue((stage_dir / 'postgres.env').is_file())
            self.assertFalse((self.root / 'postgres.env').exists())

        # After down -v removes volumes (inspect_volumes == False), live wipe initializes fresh 0600 files.
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.wizard([str(self.root), 'storage-only', 'postgres:5432', 'wipe', '', '', ''])
        self.assertTrue((self.root / 'postgres.env').is_file())
        self.assertEqual(stat.S_IMODE((self.root / 'postgres.env').stat().st_mode), 0o600)
        first_wipe_password = sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD']
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.wizard([str(self.root), 'storage-only', 'postgres:5432', 'wipe', '', '', ''])
        self.assertNotEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], first_wipe_password)

        bind = self.base / 'retained-pg'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        unmanaged_root = self.root.with_name('gamma')
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaises(sm.Refusal) as ctx_bind:
                sm.wizard([str(unmanaged_root), 'storage-only', 'postgres:5432', 'wipe', str(bind), '', ''])
            self.assertEqual(ctx_bind.exception.code, 'UNMANAGED_VOLUME')

        # End-to-end apply_stack: if `down -v` fails on wipe, live compose and absence of *.env remain intact,
        # and a subsequent `keep` still refuses UNMANAGED_VOLUME.
        state_dir = self.base / 'wipe-fail-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        tmp_dir = self.base / 'wipe-fail-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        bin_dir = self.base / 'wipe-bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"volume ls"* ]]; then\n'
            '  if [[ "$*" == *"{{.Name}}"* ]]; then echo "alpha_mega2-postgres"; fi\n'
            '  exit 0\n'
            'fi\n'
            f'if [[ "$*" == *"down -v"* ]]; then printf "%s\\n" "down-v" >> "{tmp_dir / "events.log"}"; exit 1; fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        events_log = tmp_dir / 'events.log'
        bash_fail_wipe = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export HOME="{self.home}"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
{WIZARD_BOOTSTRAP}
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{live_compose}"; COMPOSE_FILE="{storage_compose_fixture(self.base)}"; COMPOSE_DIR="$(dirname "$COMPOSE_FILE")"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="wipe"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}
run_py() {{ return 0; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
        proc_wf = subprocess.run(['bash', '-c', bash_fail_wipe], capture_output=True, text=True)
        self.assertNotEqual(proc_wf.returncode, 0)
        self.assertTrue(events_log.is_file(), proc_wf.stderr)
        self.assertIn('down-v', events_log.read_text(encoding='utf-8').splitlines())
        self.assertIn('Could not wipe volumes', proc_wf.stderr)
        self.assertFalse((gw_dir / 'postgres.env').exists())
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        with patch.dict(os.environ, {'PATH': f"{bin_dir}:{os.environ['PATH']}"}):
            with self.assertRaises(sm.Refusal) as ctx_retry:
                sm.wizard([str(gw_dir), 'storage-only', '127.0.0.1:15433', 'keep', '', '', ''])
            self.assertEqual(ctx_retry.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_wizard_refuses_retained_template_bind_and_custom_volume(self):
        # 1. Local template binding a nonempty directory with empty VOL_DIR_POSTGRES/VOL_DIR_RUSTFS and action=create.
        retained_dir = self.base / 'tpl-pg-bind'
        retained_dir.mkdir(mode=0o700)
        (retained_dir / 'PG_VERSION').write_text('18', encoding='utf-8')
        tpl_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(retained_dir), 'target': '/var/lib/postgresql'}],
                }
            }
        }
        final_json = self.base / 'tpl-final.json'
        final_json.write_text(json.dumps(tpl_model), encoding='utf-8')
        fresh_root = self.base / 'secrets' / 'tplbind'
        fresh_root.mkdir(parents=True, mode=0o700)
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaises(sm.Refusal) as ctx_tpl:
                sm.wizard([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(final_json), str(self.base / 'cand.yml')])
            self.assertEqual(ctx_tpl.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(list(fresh_root.glob('*.env')), [])
        self.assertFalse((self.base / 'cand.yml').exists())

        # 2. Local template declaring a custom named volume present in Docker.
        custom_model = {
            'volumes': {'pg_data': {'name': 'legacy_custom_pg'}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        custom_json = self.base / 'custom-final.json'
        custom_json.write_text(json.dumps(custom_model), encoding='utf-8')
        def fake_quiet(cmd, payload='', env=None):
            if '--format' in cmd:
                return 'legacy_custom_pg\n'
            return ''
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            with self.assertRaises(sm.Refusal) as ctx_cust:
                sm.wizard([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(custom_json), str(self.base / 'cand2.yml')])
            self.assertEqual(ctx_cust.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(list(fresh_root.glob('*.env')), [])

    def test_dl07_driver_opts_named_volume_refuses_populated_or_opaque_storage(self):
        retained_dir = self.base / 'drv-pg-bind'
        retained_dir.mkdir(mode=0o700)
        (retained_dir / 'PG_VERSION').write_text('18', encoding='utf-8')
        fresh_root = self.base / 'secrets' / 'drvbind'
        fresh_root.mkdir(parents=True, mode=0o700)
        driver_model = {
            'volumes': {
                'pg_data': {
                    'name': 'legacy_custom_pg',
                    'driver': 'local',
                    'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(retained_dir)},
                }
            },
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        driver_json = self.base / 'driver-bind-final.json'
        driver_json.write_text(json.dumps(driver_model), encoding='utf-8')
        with patch.object(sm, 'quiet', return_value=''):
            with self.assertRaises(sm.Refusal) as ctx_drv:
                sm.wizard([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(driver_json), str(self.base / 'cand3.yml')])
            self.assertEqual(ctx_drv.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_stage:
                sm.stage_candidate([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(driver_json), str(self.base / 'cand3.yml'), str(self.base / 'stage3')])
            self.assertEqual(ctx_stage.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_commit:
                sm.commit_staged([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(driver_json), str(self.base / 'cand3.yml'), str(self.base / 'stage3')])
            self.assertEqual(ctx_commit.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(list(fresh_root.glob('*.env')), [])
        self.assertFalse((self.base / 'cand3.yml').exists())

        opaque_model = {
            'volumes': {'pg_data': {'driver': 'nfs', 'driver_opts': {'device': ':/export/pg'}}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        opaque_json = self.base / 'opaque-final.json'
        opaque_json.write_text(json.dumps(opaque_model), encoding='utf-8')
        with patch.object(sm, 'quiet', return_value=''):
            with self.assertRaises(sm.Refusal) as ctx_opq:
                sm.preflight([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(opaque_json), str(self.base / 'cand4.yml')])
            self.assertEqual(ctx_opq.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_driver_opts_trailing_space_and_unverified_bind_refuse(self):
        retained_dir = self.base / 'drv-pg-bind '
        retained_dir.mkdir(mode=0o700)
        (retained_dir / 'PG_VERSION').write_text('18', encoding='utf-8')
        fresh_root = self.base / 'secrets' / 'drvbind-space'
        fresh_root.mkdir(parents=True, mode=0o700)
        space_model = {
            'volumes': {
                'pg_data': {
                    'name': 'legacy_space_pg',
                    'driver': 'local',
                    'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(retained_dir)},
                }
            },
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        space_json = self.base / 'driver-space-final.json'
        space_json.write_text(json.dumps(space_model), encoding='utf-8')
        with patch.object(sm, 'quiet', return_value=''):
            with self.assertRaises(sm.Refusal) as ctx_wiz:
                sm.wizard([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(space_json), str(self.base / 'cand-space.yml')])
            self.assertEqual(ctx_wiz.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_stg:
                sm.stage_candidate([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(space_json), str(self.base / 'cand-space.yml'), str(self.base / 'stage-space')])
            self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_cmt:
                sm.commit_staged([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(space_json), str(self.base / 'cand-space.yml'), str(self.base / 'stage-space')])
            self.assertEqual(ctx_cmt.exception.code, 'UNMANAGED_VOLUME')
            with self.assertRaises(sm.Refusal) as ctx_pre:
                sm.preflight([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(space_json), str(self.base / 'cand-space.yml')])
            self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(list(fresh_root.glob('*.env')), [])
        self.assertFalse((self.base / 'cand-space.yml').exists())

        empty_dir = self.base / 'drv-pg-empty'
        empty_dir.mkdir(mode=0o700)
        empty_model = {
            'volumes': {
                'pg_data': {
                    'driver': 'local',
                    'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(empty_dir)},
                }
            },
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        self.assertFalse(sm.retained_mounts(empty_model))

        for bad_opts in (
            {'type': 'none', 'o': 'bind', 'device': str(self.base / 'drv-pg-missing')},
            {'type': 'none', 'device': str(empty_dir)},
            {'type': 'ext4', 'o': 'bind', 'device': str(empty_dir)},
            {'type': 'none', 'o': 'bind', 'device': 'relative/pg-dir'},
        ):
            bad_model = {
                'volumes': {'pg_data': {'driver': 'local', 'driver_opts': bad_opts}},
                'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
            }
            with self.subTest(bad_opts=bad_opts):
                self.assertTrue(sm.retained_mounts(bad_model))

        sym_dir = self.base / 'drv-pg-symlink'
        sym_dir.symlink_to(empty_dir)
        for dev_str in (str(sym_dir), f'{sym_dir}/'):
            sym_model = {
                'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'bind', 'device': dev_str}}},
                'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
            }
            with self.subTest(dev_str=dev_str), self.assertRaises(sm.Refusal) as ctx_sym:
                sm.retained_mounts(sym_model)
            self.assertEqual(ctx_sym.exception.code, 'UNSAFE_BIND')

    def test_dl07_driver_opts_tmpfs_volume_is_not_retained(self):
        for tmpfs_opts in (
            {'type': 'tmpfs'},
            {'type': 'tmpfs', 'device': 'tmpfs'},
            {'type': 'tmpfs', 'device': 'tmpfs', 'o': 'size=1g'},
        ):
            tmpfs_model = {
                'volumes': {'pg_data': {'driver': 'local', 'driver_opts': tmpfs_opts}},
                'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
            }
            with self.subTest(tmpfs_opts=tmpfs_opts):
                self.assertFalse(sm.retained_mounts(tmpfs_model))

        empty_dir = self.base / 'drv-tmpfs-bind'
        empty_dir.mkdir(mode=0o700)
        bind_tmpfs_model = {
            'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'tmpfs', 'o': 'bind', 'device': str(empty_dir)}}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        self.assertTrue(sm.retained_mounts(bind_tmpfs_model))

        empty_none_rbind_model = {
            'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'rbind', 'device': str(empty_dir)}}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        self.assertFalse(sm.retained_mounts(empty_none_rbind_model))

        pop_dir = self.base / 'drv-tmpfs-rbind-pop'
        pop_dir.mkdir(mode=0o700)
        (pop_dir / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        for rbind_opt in ('rbind', 'rbind,ro'):
            rbind_tmpfs_model = {
                'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'tmpfs', 'o': rbind_opt, 'device': str(pop_dir)}}},
                'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
            }
            with self.subTest(rbind_opt=rbind_opt):
                self.assertTrue(sm.retained_mounts(rbind_tmpfs_model))

        rbind_json = self.base / 'driver-tmpfs-rbind-final.json'
        rbind_json.write_text(json.dumps({
            'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'tmpfs', 'o': 'rbind', 'device': str(pop_dir)}}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }), encoding='utf-8')
        for action in ('create', 'wipe'):
            rbind_root = self.base / 'secrets' / f'drvrbind-{action}'
            rbind_root.mkdir(parents=True, mode=0o700)
            rbind_cand = self.base / f'cand-rbind-{action}.yml'
            with self.subTest(action=action), patch.object(sm, 'quiet', return_value=''):
                with self.assertRaises(sm.Refusal) as ctx_rbind:
                    sm.wizard([str(rbind_root), 'storage-only', 'postgres:5432', action, '', '', str(rbind_json), str(rbind_cand)])
                self.assertEqual(ctx_rbind.exception.code, 'UNMANAGED_VOLUME')
            self.assertEqual(list(rbind_root.glob('*.env')), [])
            self.assertFalse(rbind_cand.exists())

        fresh_root = self.base / 'secrets' / 'drvtmpfs'
        fresh_root.mkdir(parents=True, mode=0o700)
        sized_model = {
            'volumes': {'pg_data': {'driver': 'local', 'driver_opts': {'type': 'tmpfs', 'device': 'tmpfs', 'o': 'size=1g'}}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]}},
        }
        sized_json = self.base / 'driver-tmpfs-final.json'
        sized_json.write_text(json.dumps(sized_model), encoding='utf-8')
        cand = self.base / 'cand-tmpfs.yml'
        with patch.object(sm, 'quiet', return_value=''):
            sm.wizard([str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(sized_json), str(cand)])
        self.assertTrue((fresh_root / 'postgres.env').is_file())
        self.assertTrue(cand.is_file())

    def test_dl07_mode_switch_storage_only_to_megaui_preserves_volume_guards(self):
        base_env = sm.ensure_project_secrets(self.root, mode='storage-only')
        upgraded = sm.ensure_project_secrets(self.root, mode='megaui', existing=True)
        self.assertEqual(upgraded['postgres']['POSTGRES_PASSWORD'], base_env['postgres']['POSTGRES_PASSWORD'])
        self.assertEqual(upgraded['rustfs'], base_env['rustfs'])
        for key in (upgraded['megaui-next']['BETTER_AUTH_SECRET'], upgraded['megaui-next']['MEGA2_INTERNAL_ADMIN_BEARER'],
                    upgraded['megaui-next']['MEGA2_INTERNAL_MAIL_BEARER'], upgraded['megaui-collab']['MEGA_COLLAB_INTERNAL_TOKEN']):
            self.assertEqual(len(bytes.fromhex(key)), 32)
        self.assertTrue((self.root / 'megaui-next.env').is_file())
        self.assertTrue((self.root / 'website-db-init.env').is_file())

        (self.root / 'postgres.env').unlink()
        with self.assertRaises(sm.Refusal) as ctx:
            sm.ensure_project_secrets(self.root, mode='megaui', existing=True)
        self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_wizard_explicit_web_secret_update_vs_omission(self):
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        sm.write_model(self.root, {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'pass-A'}}}}, env, {})
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'pass-A')

        rerun = sm.ensure_project_secrets(self.root, mode='megaui', existing=True)
        sm.write_model(self.root, {'services': {'megaui-next': {'environment': {'SMTP_PASS': ''}}}}, rerun, {})
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'pass-A')

        out = sm.write_model(self.root, {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'pass-B'}}}}, rerun, {})
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'pass-B')
        self.assertNotIn('pass-B', out.read_text(encoding='utf-8'))

    def test_dl07_keep_drops_disabled_optional_provider_secrets_while_preserving_unchanged(self):
        gw_dir = self.base / 'provider-toggle' / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        initial_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {
                        'EMAIL_PROVIDER': 'smtp',
                        'SMTP_USER': 'alice',
                        'SMTP_PASS': 'smtp-secret-1',
                        'GOOGLE_CLIENT_ID': 'google-id-1',
                        'GOOGLE_CLIENT_SECRET': 'google-secret-1',
                        'GITHUB_CLIENT_ID': 'github-id-1',
                        'GITHUB_CLIENT_SECRET': 'github-secret-1',
                        'AI_BASE_URL': 'https://ai.example.invalid/v1',
                        'AI_API_KEY': 'ai-secret-1',
                        'AI_MODEL': 'gpt-4o-mini',
                    },
                },
            }
        }
        init_json = self.base / 'provider-init.json'
        init_json.write_text(json.dumps(initial_model), encoding='utf-8')
        init_stage = self.base / 'provider-init-stage'
        init_cand = self.base / 'provider-init-cand.yml'
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'create', '', '',
                str(init_json), str(init_cand), str(init_stage),
            ])
            sm.verify_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'create', '', '',
                str(init_json), str(init_cand), str(init_stage),
            ])
            sm.commit_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'create', '', '',
                str(init_json), str(init_cand), str(init_stage),
            ])
        live_web = sm.read_env(gw_dir / 'megaui-next.env')
        self.assertEqual(live_web['SMTP_PASS'], 'smtp-secret-1')
        self.assertEqual(live_web['GOOGLE_CLIENT_SECRET'], 'google-secret-1')
        self.assertEqual(live_web['GITHUB_CLIENT_SECRET'], 'github-secret-1')
        self.assertEqual(live_web['AI_API_KEY'], 'ai-secret-1')

        # Unchanged keep rerun: model omits the stripped secrets while provider indicators remain set.
        unchanged_model = {
            'services': {
                **initial_model['services'],
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {
                        'EMAIL_PROVIDER': 'smtp',
                        'SMTP_USER': 'alice',
                        'SMTP_PASS': '',
                        'GOOGLE_CLIENT_ID': 'google-id-1',
                        'GOOGLE_CLIENT_SECRET': '',
                        'GITHUB_CLIENT_ID': 'github-id-1',
                        'GITHUB_CLIENT_SECRET': '',
                        'AI_BASE_URL': 'https://ai.example.invalid/v1',
                        'AI_API_KEY': '',
                        'AI_MODEL': 'gpt-4o-mini',
                    },
                },
            }
        }
        unchanged_json = self.base / 'provider-unchanged.json'
        unchanged_json.write_text(json.dumps(unchanged_model), encoding='utf-8')
        unchanged_stage = self.base / 'provider-unchanged-stage'
        unchanged_cand = self.base / 'provider-unchanged-cand.yml'
        with patch.object(sm, 'inspect_volumes', return_value=True):
            sm.stage_candidate([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(unchanged_json), str(unchanged_cand), str(unchanged_stage),
            ])
            sm.verify_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(unchanged_json), str(unchanged_cand), str(unchanged_stage),
            ])
            sm.commit_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(unchanged_json), str(unchanged_cand), str(unchanged_stage),
            ])
        kept_web = sm.read_env(gw_dir / 'megaui-next.env')
        self.assertEqual(kept_web['SMTP_PASS'], 'smtp-secret-1')
        self.assertEqual(kept_web['GOOGLE_CLIENT_SECRET'], 'google-secret-1')
        self.assertEqual(kept_web['GITHUB_CLIENT_SECRET'], 'github-secret-1')
        self.assertEqual(kept_web['AI_API_KEY'], 'ai-secret-1')

        # Explicitly disable Email (EMAIL_PROVIDER=test), AI, and Google while keeping GitHub enabled.
        disabled_model = {
            'services': {
                **initial_model['services'],
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {
                        'EMAIL_PROVIDER': 'test',
                        'GITHUB_CLIENT_ID': 'github-id-1',
                        'GITHUB_CLIENT_SECRET': '',
                    },
                },
            }
        }
        disabled_json = self.base / 'provider-disabled.json'
        disabled_json.write_text(json.dumps(disabled_model), encoding='utf-8')
        disabled_stage = self.base / 'provider-disabled-stage'
        disabled_cand = self.base / 'provider-disabled-cand.yml'
        with patch.object(sm, 'inspect_volumes', return_value=True):
            sm.stage_candidate([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(disabled_json), str(disabled_cand), str(disabled_stage),
            ])
            self.assertNotIn('SMTP_PASS', sm.read_env(disabled_stage / 'megaui-next.env'))
            self.assertNotIn('AI_API_KEY', sm.read_env(disabled_stage / 'megaui-next.env'))
            self.assertNotIn('GOOGLE_CLIENT_SECRET', sm.read_env(disabled_stage / 'megaui-next.env'))
            self.assertEqual(sm.read_env(disabled_stage / 'megaui-next.env')['GITHUB_CLIENT_SECRET'], 'github-secret-1')

            # Sneaking a disabled secret back into staged megaui-next.env must fail verify_staged.
            tampered_stage_env = dict(sm.read_env(disabled_stage / 'megaui-next.env'), SMTP_PASS='stale-smtp')
            sm.publish(disabled_stage, {'megaui-next': tampered_stage_env})
            with self.assertRaises(sm.Refusal) as ctx_stale:
                sm.verify_staged([
                    str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                    str(disabled_json), str(disabled_cand), str(disabled_stage),
                ])
            self.assertEqual(ctx_stale.exception.code, 'CREDENTIAL_CONFLICT')

            # Re-stage cleanly and commit: disabled keys must be absent from live megaui-next.env.
            sm.stage_candidate([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(disabled_json), str(disabled_cand), str(disabled_stage),
            ])
            sm.verify_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(disabled_json), str(disabled_cand), str(disabled_stage),
            ])
            sm.commit_staged([
                str(gw_dir), 'megaui', '127.0.0.1:15433', 'keep', '', '',
                str(disabled_json), str(disabled_cand), str(disabled_stage),
            ])
        after_disable = sm.read_env(gw_dir / 'megaui-next.env')
        self.assertNotIn('SMTP_PASS', after_disable)
        self.assertNotIn('AI_API_KEY', after_disable)
        self.assertNotIn('GOOGLE_CLIENT_SECRET', after_disable)
        self.assertEqual(after_disable['GITHUB_CLIENT_SECRET'], 'github-secret-1')

        # Switching to SMTP without authentication (no SMTP_USER) also drops SMTP_PASS; resend drops SMTP_PASS.
        smtp_noauth_model = {
            'services': {
                **initial_model['services'],
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {
                        'EMAIL_PROVIDER': 'smtp',
                        'GITHUB_CLIENT_ID': 'github-id-1',
                    },
                },
            }
        }
        env_with_smtp = sm.ensure_project_secrets(gw_dir, mode='megaui', existing=True)
        sm.write_model(gw_dir, initial_model, env_with_smtp, {})
        self.assertEqual(sm.read_env(gw_dir / 'megaui-next.env')['SMTP_PASS'], 'smtp-secret-1')
        rerun_noauth = sm.ensure_project_secrets(gw_dir, mode='megaui', existing=True)
        sm.write_model(gw_dir, smtp_noauth_model, rerun_noauth, {})
        self.assertNotIn('SMTP_PASS', sm.read_env(gw_dir / 'megaui-next.env'))

        resend_model = {
            'services': {
                **initial_model['services'],
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {
                        'EMAIL_PROVIDER': 'resend',
                        'RESEND_API_KEY': 'resend-secret-1',
                    },
                },
            }
        }
        rerun_resend = sm.ensure_project_secrets(gw_dir, mode='megaui', existing=True)
        sm.write_model(gw_dir, resend_model, rerun_resend, {})
        self.assertEqual(sm.read_env(gw_dir / 'megaui-next.env')['RESEND_API_KEY'], 'resend-secret-1')
        self.assertNotIn('SMTP_PASS', sm.read_env(gw_dir / 'megaui-next.env'))

    def test_dl07_inspect_volumes_exact_project_match(self):
        def fake_other(cmd, payload='', env=None):
            if '--format' in cmd:
                return 'alpha_beta_mega2-postgres\nalpha_beta_mega2-data\n'
            return ''

        with patch.object(sm, 'quiet', side_effect=fake_other):
            self.assertFalse(sm.inspect_volumes('alpha'))

        def fake_exact(cmd, payload='', env=None):
            if '--format' in cmd:
                return 'alpha_mega2-postgres\n'
            return ''

        with patch.object(sm, 'quiet', side_effect=fake_exact):
            self.assertTrue(sm.inspect_volumes('alpha'))

        custom_model = {
            'volumes': {'pg': {'name': 'alpha_pg'}},
            'services': {'postgres': {'volumes': [{'type': 'volume', 'source': 'pg'}]}},
        }
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: 'pg\n' if '--format' in cmd else ''):
            self.assertFalse(sm.inspect_volumes('alpha', model=custom_model))
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: 'alpha_pg\n' if '--format' in cmd else ''):
            self.assertTrue(sm.inspect_volumes('alpha', model=custom_model))

        with patch.object(sm, 'quiet', side_effect=sm.Refusal('PROBE_FAILED')):
            with self.assertRaises(sm.Refusal) as ctx:
                sm.inspect_volumes('alpha')
            self.assertEqual(ctx.exception.code, 'PROBE_FAILED')

    def test_dl07_atomic_compose_publication_preserves_prior_on_failure(self):
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        compose_path = sm.write_model(self.root, {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}}, env, {})
        prior_compose = compose_path.read_text(encoding='utf-8')
        prior_web = (self.root / 'megaui-next.env').read_text(encoding='utf-8')

        real_atomic = sm.atomic_write
        def fail_on_compose(path, text):
            if Path(path).name == 'deploy-local.compose.yml':
                raise OSError('injected write failure')
            return real_atomic(path, text)

        with patch.object(sm, 'atomic_write', side_effect=fail_on_compose):
            with self.assertRaises(OSError):
                sm.write_model(self.root, {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'new-smtp'}}}}, env, {})
        self.assertEqual(compose_path.read_text(encoding='utf-8'), prior_compose)
        self.assertEqual((self.root / 'megaui-next.env').read_text(encoding='utf-8'), prior_web)

        # Also test apply_stack candidate validation failure AND post-validation copy/rename failure.
        for branch in ('changed', 'unchanged', 'copy_fail', 'dlwb_fail'):
            state_dir = self.base / f'state-{branch}'
            gw_dir = state_dir / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            live_compose = gw_dir / 'deploy-local.compose.yml'
            live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
            live_compose.chmod(0o600)
            (gw_dir / 'postgres.env').write_text('POSTGRES_PASSWORD=keep\n', encoding='utf-8')
            (gw_dir / 'postgres.env').chmod(0o600)
            tmp_dir = self.base / f'tmp-{branch}'
            tmp_dir.mkdir(mode=0o700)
            (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
            (tmp_dir / 'override.yml').write_text('services:\n  partial: {}\n', encoding='utf-8')
            (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            events_log = tmp_dir / 'events.log'
            bin_dir = tmp_dir / 'bin'
            bin_dir.mkdir(mode=0o700)
            builder_res = 'changed' if branch == 'changed' else 'unchanged'
            cand_rc = 0 if branch in ('copy_fail', 'dlwb_fail') else 1
            (bin_dir / 'docker').write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"}}}\'\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                f'  printf "%s\\n" "docker_candidate_check" >> "{events_log}"\n'
                f'  exit {cand_rc}\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bin_dir / 'docker').chmod(0o700)
            if branch == 'copy_fail':
                mv_hook = 'mv() { if [[ "$*" == *"deploy-local.compose.yml"* ]]; then return 1; fi; command mv "$@"; }\n'
            elif branch == 'dlwb_fail':
                mv_hook = (
                    'mv() { local last=""; local arg; for arg in "$@"; do last="$arg"; done; '
                    'if [[ "$last" == */dlwb-override.yml ]]; then return 1; fi; command mv "$@"; }\n'
                )
            else:
                mv_hook = ''
            dlwb_stub = (
                f'dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="{tmp_dir}/dlwb.yml"; printf "services: {{}}\\n" > "$DLWB_OVERRIDE_FILE"; }}\n'
                if branch == 'dlwb_fail'
                else f'dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="{tmp_dir}/dlwb-override.yml"; printf "services: {{}}\\n" > "$DLWB_OVERRIDE_FILE"; }}\n'
            )
            bash_script = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export HOME="{self.home}"
export MEGA2_DEPLOY_LANG="en"
export TMPDIR="{tmp_dir}"
{WIZARD_BOOTSTRAP}
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{live_compose}"; COMPOSE_FILE="{storage_compose_fixture(self.base)}"; COMPOSE_DIR="$(dirname "$COMPOSE_FILE")"
PROJECT="alpha"; PLATFORM="macos"; HOST_OS="macos"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="keep"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="true"; OCI_MAX_UPLOAD=""; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
run_builder() {{ echo "{builder_res}"; }}
dl06_validate_scope_evidence() {{ :; }}
dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}
dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
{dlwb_stub}run_py() {{ return 0; }}
dl_credentials() {{
  printf '%s\\n' "dl_credentials:$1:${{9:-}}" >> "{events_log}"
  if [[ "$1" == preflight ]]; then
    return 0
  fi
  printf 'POSTGRES_PASSWORD=mutated\\n' > "{gw_dir}/postgres.env"
  printf 'BETTER_AUTH_SECRET=newly_added\\n' > "{gw_dir}/megaui-next.env"
  chmod 600 "{gw_dir}/postgres.env" "{gw_dir}/megaui-next.env"
  printf '%s' '{{"services": {{"bad": {{}}}}}}' > "${{9:-/dev/null}}"
  if [[ "$1" == stage-candidate && -n "${{10:-}}" ]]; then
    printf '%s' '{{"services": {{"bad": {{}}}}}}' > "${{10}}/live-compose.json"
    python3 -I -B -c 'import hashlib, json, sys; d=open(sys.argv[1],"rb").read(); h=hashlib.sha256(d).hexdigest(); open(sys.argv[2],"w").write(json.dumps({{"live_compose_sha256": h}}))' "${{10}}/live-compose.json" "${{10}}/stage-meta.json"
  fi
  return 0
}}
{mv_hook}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
            proc = subprocess.run(['bash', '-c', bash_script], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue(events_log.is_file(), proc.stderr)
            events = events_log.read_text(encoding='utf-8').splitlines()
            self.assertIn('docker_candidate_check', events)
            if branch in ('changed', 'unchanged'):
                self.assertIn('Invalid private Compose file', proc.stderr)
            elif branch == 'copy_fail':
                self.assertIn('Could not write Compose override file', proc.stderr)
            else:
                self.assertIn('Could not write images and ports override file', proc.stderr)
            self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
            self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), 'POSTGRES_PASSWORD=keep\n')
            self.assertFalse((gw_dir / 'megaui-next.env').exists())

    def test_dl07_wizard_transaction_rolls_back_all_envs_and_compose_on_failure(self):
        storage_model = {
            'services': {
                'postgres': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {},
            }
        }
        src_json = self.base / 'wiz-tx-model.json'
        src_json.write_text(json.dumps(storage_model), encoding='utf-8')

        # 1. Missing destination parent directory on absent root leaves zero persisted env files.
        absent_root = self.base / 'wiz-missing-parent' / 'secrets' / 'alpha'
        missing_dest = self.base / 'missing' / 'compose.yml'
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaises(FileNotFoundError):
                sm.wizard([
                    str(absent_root), 'storage-only', 'postgres:5432', 'create',
                    '', '', str(src_json), str(missing_dest),
                ])
        self.assertFalse(absent_root.exists())
        self.assertFalse(missing_dest.exists())

        # 2. Failure during sync_dir after os.replace on dest rolls back all service env files and compose.
        sync_root = self.base / 'wiz-sync-fail' / 'secrets' / 'alpha'
        sync_dest = sync_root / 'deploy-local.compose.yml'
        real_sync = sm.sync_dir
        sync_calls = []

        def fail_second_sync(path):
            sync_calls.append(Path(path))
            if len(sync_calls) == 2:
                raise OSError('injected sync_dir failure after rename')
            return real_sync(path)

        with patch.object(sm, 'inspect_volumes', return_value=False), patch.object(sm, 'sync_dir', side_effect=fail_second_sync):
            with self.assertRaises(OSError):
                sm.wizard([
                    str(sync_root), 'storage-only', 'postgres:5432', 'create',
                    '', '', str(src_json), str(sync_dest),
                ])
        self.assertFalse(sync_root.exists())
        self.assertFalse(sync_dest.exists())

        # 3. Existing root on wipe: sync_dir failure after os.replace restores all prior env files (incl. retired) and compose.
        existing_root = self.base / 'wiz-existing-sync-fail' / 'secrets' / 'alpha'
        existing_root.mkdir(parents=True, mode=0o700)
        prior_env = sm.ensure_project_secrets(existing_root, mode='megaui', address='postgres:5432')
        prior_compose = sm.write_model(
            existing_root,
            {'services': {'postgres': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {}, 'megaui-next': {}, 'megaui-collab': {}, 'website-db-init': {}}},
            prior_env,
            {},
        )
        prior_files = {p.name: p.read_bytes() for p in sorted(existing_root.iterdir())}
        sync_calls.clear()
        with patch.object(sm, 'inspect_volumes', return_value=False), patch.object(sm, 'sync_dir', side_effect=fail_second_sync):
            with self.assertRaises(OSError):
                sm.wizard([
                    str(existing_root), 'storage-only', 'postgres:5432', 'wipe',
                    '', '', str(src_json), str(prior_compose),
                ])
        self.assertEqual({p.name: p.read_bytes() for p in sorted(existing_root.iterdir())}, prior_files)

    def test_dl07_project_label_check_and_stage_wipe_unlabelled(self):
        env = sm.ensure_project_secrets(self.root, mode='storage-only')
        labelled_model = {
            'services': {
                'postgres': {'labels': {'com.mega2.project': 'other-project'}},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {},
            }
        }
        rendered_bad = sm.render(self.root, labelled_model, env, {})
        with self.assertRaises(sm.Refusal) as ctx_bad:
            sm._verify_compose_env_paths(rendered_bad, self.root, set(env), check_project_label=True)
        self.assertEqual(ctx_bad.exception.code, 'CREDENTIAL_CONFLICT')
        sm._verify_compose_env_paths(rendered_bad, self.root, set(env), check_project_label=False)

        with self.assertRaises(sm.Refusal) as ctx_wm:
            sm.write_model(self.root, labelled_model, env, {})
        self.assertEqual(ctx_wm.exception.code, 'CREDENTIAL_CONFLICT')

        # stage_wipe uses a temporary stage directory whose basename does not equal the project name.
        stage_dir = self.base / 'dl07-stage'
        stage_dir.mkdir(mode=0o700)
        src_json = self.base / 'stage-wipe-labelled.json'
        src_json.write_text(json.dumps(labelled_model), encoding='utf-8')
        cand = self.base / 'stage-wipe-cand.yml'
        sm.stage_wipe([str(stage_dir), 'storage-only', 'postgres:5432', '', '', str(src_json), str(cand)])
        self.assertTrue(cand.is_file())
        self.assertTrue((stage_dir / 'postgres.env').is_file())

    def _bundle_apply_env(self, tmp_dir, state_dir, gw_dir, live_compose, extra=''):
        # No live services exist in these fake-Docker publication tests.
        engine = '' if 'ENGINE_SNAPSHOT=' in extra else ENGINE_FIXTURE
        return f"""
set -euo pipefail
export PATH="{tmp_dir}/bin:$PATH"
export HOME="{self.home}"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
{WIZARD_BOOTSTRAP}
{engine}
dl_test() {{ [[ "$1" == --post-deploy ]]; }}
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{live_compose}"; COMPOSE_FILE="{storage_compose_fixture(self.base)}"; COMPOSE_DIR="$(dirname "$COMPOSE_FILE")"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="keep"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
BIND_IP="192.0.2.24"; DOMAIN="workspace.mega2.internal"; GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}
""" + extra

    def test_dl07_external_unmanaged_refuses_before_gateway_secrets(self):
        state_dir = self.base / 'ext-unmanaged-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        tmp_dir = self.base / 'ext-unmanaged-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"volume ls"* ]]; then\n'
            '  if [[ "$*" == *"{{.Name}}"* ]]; then echo "alpha_mega2-postgres"; fi\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir, state_dir, gw_dir, live_compose,
            extra=(
                'ACCESS="external"\n'
                'run_py() {\n'
                '  if [[ "$1" == gateway ]]; then\n'
                '    printf "leaked\\n" > "$GATEWAY_DIR/rustfs-secret"\n'
                '    printf "leaked\\n" > "$GATEWAY_DIR/admin-token"\n'
                '    printf "leaked\\n" > "$GATEWAY_DIR/auth-secret"\n'
                '    printf "leaked\\n" > "$GATEWAY_DIR/collab-token"\n'
                '    printf "leaked\\n" > "$GATEWAY_DIR/mail-token"\n'
                '  fi\n'
                '  return 0\n'
                '}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('gateway secrets were not generated', proc.stderr)
        for name in ('rustfs-secret', 'admin-token', 'auth-secret', 'collab-token', 'mail-token', 'postgres.env'):
            self.assertFalse((gw_dir / name).exists(), name)

    def test_dl07_preflight_preserves_rejected_0644_credentials(self):
        sm.ensure_project_secrets(self.root, mode='storage-only')
        pg_env = self.root / 'postgres.env'
        before = pg_env.read_bytes()
        pg_env.chmod(0o644)
        with self.assertRaises(sm.Refusal) as ctx:
            sm.preflight([str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
        self.assertEqual(ctx.exception.code, 'UNSAFE_CREDENTIAL_FILE')
        self.assertEqual(stat.S_IMODE(pg_env.stat().st_mode), 0o644)
        self.assertEqual(pg_env.read_bytes(), before)

        state_dir = self.base / 'mode-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='storage-only')
        live_pg = gw_dir / 'postgres.env'
        live_before = live_pg.read_bytes()
        live_pg.chmod(0o644)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        tmp_dir = self.base / 'mode-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra='run_py() { return 0; }\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n')
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(stat.S_IMODE(live_pg.stat().st_mode), 0o644)
        self.assertEqual(live_pg.read_bytes(), live_before)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')

    def test_dl07_apply_stack_clears_gateway_from_compose_and_logs_argv(self):
        env = sm.ensure_project_secrets(self.root, mode='storage-only')
        state_dir = self.base / 'argv-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        for path in self.root.iterdir():
            target = gw_dir / path.name
            target.write_bytes(path.read_bytes())
            target.chmod(0o600)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        tmp_dir = self.base / 'argv-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'gateway.json').write_text('{"services":{"nginx":{}}}', encoding='utf-8')
        argv_log = tmp_dir / 'argv.log'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{argv_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *" up "* || "$*" == *" up" ]]; then exit 1; fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir, state_dir, gw_dir, live_compose,
            extra=(
                'ACCESS="external"\n'
                'ACTIVE_GATEWAY="$TMP_DIR/gateway.json"\n'
                'run_py() {\n'
                '  if [[ "$1" == gateway ]]; then\n'
                '    printf \'{"services":{"nginx":{}}}\\n\' > "$2"\n'
                '  fi\n'
                '  return 0\n'
                '}\n'
                'fail_with_logs() {\n'
                '  docker_compose config >"$TMP_DIR/compose-argv.txt"\n'
                '  logs_cmd mega2 >"$TMP_DIR/logs-argv.txt"\n'
                '  printf "COMPOSE_FILE=%s\\nACTIVE_GATEWAY=%s\\n" "$COMPOSE_FILE" "${ACTIVE_GATEWAY:-}" >"$TMP_DIR/state.txt"\n'
                '  exit 3\n'
                '}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        state_txt = (tmp_dir / 'state.txt').read_text(encoding='utf-8')
        self.assertIn(f'COMPOSE_FILE={live_compose}', state_txt)
        self.assertIn('ACTIVE_GATEWAY=\n', state_txt)
        logs_txt = (tmp_dir / 'logs-argv.txt').read_text(encoding='utf-8')
        self.assertIn(str(live_compose), logs_txt)
        self.assertNotIn(str(tmp_dir / 'gateway.json'), logs_txt)
        argv_lines = argv_log.read_text(encoding='utf-8').splitlines()
        up_lines = [line for line in argv_lines if ' up ' in f' {line} ' or line.endswith(' up') or ' up -d' in line]
        self.assertTrue(up_lines, argv_lines)
        for line in up_lines:
            self.assertNotIn(str(tmp_dir / 'gateway.json'), line)
        self.assertTrue((gw_dir / 'postgres.env').is_file())
        self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], env['postgres']['POSTGRES_PASSWORD'])

    def test_dl07_interactive_summary_redacts_password_and_token_retains_cred_path(self):
        state_dir = self.base / 'summary-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        tmp_dir = self.base / 'summary-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"},"website-db-init":{"image":"genedna/megaui-db-init:latest"},"megaui-collab":{"image":"genedna/megaui-collab:latest"},"megaui-next":{"image":"genedna/megaui:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        fake_pass = 'WizardPass-Canary-987!'
        fake_tok = 'WizardToken-Canary-654!'
        argv_leak_log = tmp_dir / 'argv-leak.log'
        script = self._bundle_apply_env(
            tmp_dir, state_dir, gw_dir, live_compose,
            extra=(
                'MODE="megaui"\n'
                'VOLUME_ACTION="create"\n'
                'FEISHU_ENABLED=0\n'
                'TEST_ACCOUNT_ENABLED="true"\n'
                'TEST_USER="tester"\n'
                'TEST_EMAIL="tester@mega2.local"\n'
                f'TEST_PASSWORD="{fake_pass}"\n'
                'SSH_ENABLED="false"\n'
                'ADMIN_LIST="mega2"\n'
                'ADMIN_EMAILS=""\n'
                'SAVED_ADMIN_LIST="mega2"\n'
                'SAVED_ADMIN_EMAILS=""\n'
                'prepare_host_volume_dirs() { :; }\n'
                'dl06_write_scope_evidence() { :; }\n'
                'check_health() { :; }\n'
                'curl() { printf \'{"paths":{ "/api/v1/repos/{repo}/artifacts/": {} }}\'; }\n'
                'eval "$(declare -f run_python_code | sed "1s/run_python_code/_orig_run_python_code/")"\n'
                'run_python_code() {\n'
                '  local _arg\n'
                '  for _arg in "$@"; do\n'
                f'    if [[ "$_arg" == *"{fake_pass}"* || "$_arg" == *"{fake_tok}"* ]]; then\n'
                f'      printf "LEAKED_TO_ARGV\\n" >> "{argv_leak_log}"\n'
                '    fi\n'
                '  done\n'
                '  _orig_run_python_code "$@"\n'
                '}\n'
                'run_py() {\n'
                '  if [[ "$1" == provision-test-account ]]; then\n'
                f'    printf \'{{"status":"created","username":"tester","email":"tester@mega2.local","password":"{fake_pass}","http_token":"{fake_tok}","ssh_key_added":false,"cred_file":"%s/test-account.json"}}\\n\' "$GATEWAY_DIR"\n'
                '    return 0\n'
                '  fi\n'
                '  if [[ "$1" == panel ]]; then\n'
                '    local mode_arg="$2" title="$3"; shift 3\n'
                '    printf "PANEL[%s]:%s\\n" "$mode_arg" "$title"\n'
                '    while [[ $# -gt 0 ]]; do\n'
                '      printf "  %s=%s\\n" "$1" "${2:-}"\n'
                '      shift $(( $# >= 2 ? 2 : 1 ))\n'
                '    done\n'
                '    return 0\n'
                '  fi\n'
                '  return 0\n'
                '}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(argv_leak_log.exists(), 'secret reached run_python_code argv')
        combined = proc.stdout + proc.stderr
        self.assertNotIn(fake_pass, combined)
        self.assertNotIn(fake_tok, combined)
        self.assertIn('Password=<redacted>', proc.stdout)
        self.assertIn('Token=<redacted>', proc.stdout)
        self.assertIn('test-account.json', proc.stdout)

    def test_dl07_wipe_preflight_rejects_unsafe_website_db_init_before_down(self):
        state_dir = self.base / 'wipe-dbinit-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
        db_init_env = gw_dir / 'website-db-init.env'
        self.assertTrue(db_init_env.is_file())
        before_bytes = db_init_env.read_bytes()
        db_init_env.chmod(0o644)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        tmp_dir = self.base / 'wipe-dbinit-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        events_log = tmp_dir / 'events.log'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{events_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"},"website-db-init":{"image":"genedna/megaui-db-init:latest"},"megaui-collab":{"image":"genedna/megaui-collab:latest"},"megaui-next":{"image":"genedna/megaui:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir, state_dir, gw_dir, live_compose,
            extra=(
                'MODE="megaui"\n'
                'VOLUME_ACTION="wipe"\n'
                'run_py() { return 0; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('UNSAFE_CREDENTIAL_FILE', proc.stderr)
        docker_calls = events_log.read_text(encoding='utf-8').splitlines() if events_log.is_file() else []
        self.assertFalse(any('down' in line.split() for line in docker_calls), docker_calls)
        self.assertEqual(stat.S_IMODE(db_init_env.stat().st_mode), 0o644)
        self.assertEqual(db_init_env.read_bytes(), before_bytes)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')

    def test_dl07_real_writer_term_during_candidate_validation_preserves_prior_and_cleans_backup(self):
        for phase in ('candidate_check', 'override_mv'):
            with self.subTest(phase=phase):
                state_dir = self.base / f'term-state-{phase}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
                sm.write_model(
                    gw_dir,
                    {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}},
                    env,
                    {},
                )
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                prior_web = (gw_dir / 'megaui-next.env').read_text(encoding='utf-8')

                tmp_dir = self.base / f'term-tmp-{phase}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                events_log = tmp_dir / 'events.log'
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                final_model = json.dumps({
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {'image': 'genedna/mega2:latest'},
                        'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                        'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                        'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'new-smtp-candidate'}},
                    }
                })
                term_in_docker = (
                    'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                    f'  printf "%s\\n" "docker_candidate_term" >> "{events_log}"\n'
                    '  kill -TERM "$PPID"\n'
                    '  exit 0\n'
                    'fi\n'
                    if phase == 'candidate_check'
                    else ''
                )
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    + term_in_docker +
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)
                term_in_mv = (
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    '  if [[ "$last" == */deploy-local.compose.yml ]]; then\n'
                    f'    printf "%s\\n" "mv_override_term" >> "{events_log}"\n'
                    '    kill -TERM "$$"\n'
                    '    return 1\n'
                    '  fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    if phase == 'override_mv'
                    else ''
                )
                script = self._bundle_apply_env(
                    tmp_dir, state_dir, gw_dir, live_compose,
                    extra=(
                        'MODE="megaui"\n'
                        'VOLUME_ACTION="keep"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'trap "exit 143" TERM\n'
                        'run_py() { return 0; }\n'
                        + term_in_mv +
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 143, proc.stderr)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'megaui-next.env').read_text(encoding='utf-8'), prior_web)
                self.assertIn('SMTP_PASS=prior-smtp', prior_web)
                self.assertEqual(list(tmp_dir.glob('deploy-local.*')), [])

    def test_dl07_wipe_megaui_to_storage_only_retires_obsolete_env_files(self):
        before = sm.ensure_project_secrets(self.root, mode='megaui')
        for obsolete in ('megaui-next.env', 'megaui-collab.env', 'website-db-init.env'):
            self.assertTrue((self.root / obsolete).is_file(), obsolete)
        bind = self.base / 'retained-pgdata-wipe'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        with self.assertRaises(sm.Refusal) as ctx:
            sm.ensure_project_secrets(self.root, mode='storage-only', pgdata=bind, wipe=True)
        self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual(
            sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'],
            before['postgres']['POSTGRES_PASSWORD'],
        )
        for obsolete in ('megaui-next.env', 'megaui-collab.env', 'website-db-init.env'):
            self.assertTrue((self.root / obsolete).is_file(), obsolete)
        wiped = sm.ensure_project_secrets(self.root, mode='storage-only', wipe=True)
        for obsolete in ('megaui-next.env', 'megaui-collab.env', 'website-db-init.env'):
            self.assertFalse((self.root / obsolete).exists(), obsolete)
        kept = sm.ensure_project_secrets(self.root, mode='storage-only', existing=True)
        self.assertEqual(kept, wiped)

    def test_dl33_regenerate_secrets_option_wired(self):
        self.assertIn('deployment.regenerate_secrets', options_schema.OPTIONS)
        spec = options_schema.OPTIONS['deployment.regenerate_secrets']
        self.assertEqual((spec['type'], spec['cli'], spec['persist']), ('boolean', '--regenerate-secrets', False))

        help_en = subprocess.run(
            [str(SCRIPT), '--help'],
            env={'PATH': os.environ['PATH'], 'HOME': str(self.home), 'MEGA2_DEPLOY_LANG': 'en'},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn('--regenerate-secrets', help_en.stdout)
        help_zh = subprocess.run(
            [str(SCRIPT), '--help'],
            env={'PATH': os.environ['PATH'], 'HOME': str(self.home), 'MEGA2_DEPLOY_LANG': 'zh'},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn('--regenerate-secrets', help_zh.stdout)

        deploy_dir = self.base / 'regen-wired'
        out = io.StringIO()
        err = io.StringIO()
        rc = app.cli_main(
            ['--regenerate-secrets', '--print-config'],
            environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
            stdout=out,
            stderr=err,
        )
        self.assertEqual(rc, 0, err.getvalue())
        doc = json.loads(out.getvalue())
        self.assertTrue(doc['values']['deployment.regenerate_secrets'])
        self.assertEqual(doc['provenance']['deployment.regenerate_secrets'], 'cli')
        self.assertFalse((deploy_dir / 'secrets').exists())

        out_ni, err_ni = io.StringIO(), io.StringIO()
        rc_ni = app.cli_main(
            ['--mode=storage-only', '--regenerate-secrets'],
            environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
            stdout=out_ni,
            stderr=err_ni,
        )
        self.assertEqual((rc_ni, out_ni.getvalue()), (2, ''))
        self.assertEqual(json.loads(err_ni.getvalue())['error']['code'], 'NON_INTERACTIVE_REQUIRED')

        out_w, err_w = io.StringIO(), io.StringIO()
        rc_w = app.cli_main(
            ['wipe', '--confirm-wipe', '--regenerate-secrets'],
            environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
            stdout=out_w,
            stderr=err_w,
        )
        self.assertEqual((rc_w, out_w.getvalue()), (2, ''))
        self.assertEqual(json.loads(err_w.getvalue())['error']['code'], 'CONFLICTING_ARGUMENT')

        empty_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(empty_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        dry_tmp = self.base / 'regen-dry-tmp'
        dry_tmp.mkdir(mode=0o700)
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            out_d, err_d = io.StringIO(), io.StringIO()
            rc_d = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--regenerate-secrets'],
                environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir), 'TMPDIR': str(dry_tmp)},
                stdout=out_d,
                stderr=err_d,
                preview_parent=str(dry_tmp),
            )
            self.assertEqual(rc_d, 0, err_d.getvalue())
            self.assertFalse((deploy_dir / 'secrets').exists())

            out_live, err_live = io.StringIO(), io.StringIO()
            rc_live = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--regenerate-secrets'],
                environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                stdout=out_live,
                stderr=err_live,
            )
            self.assertEqual(rc_live, 0, err_live.getvalue())
        pg_env = sm.read_env(deploy_dir / 'secrets' / 'mega2' / 'postgres.env')
        self.assertEqual(len(bytes.fromhex(pg_env['POSTGRES_PASSWORD'])), 32)

    def test_dl07_retained_handles_permission_error(self):
        locked = self.base / 'locked-bind'
        locked.mkdir(mode=0o700)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o700))
        orig_iterdir = Path.iterdir

        def guarded_iterdir(path_self):
            if path_self == locked:
                raise PermissionError(13, 'Permission denied')
            return orig_iterdir(path_self)

        with patch.object(Path, 'iterdir', autospec=True, side_effect=guarded_iterdir):
            self.assertTrue(sm.retained(locked))
            with self.assertRaises(sm.Refusal) as ctx_unmanaged:
                sm.ensure_project_secrets(self.root, mode='storage-only', pgdata=locked)
            self.assertEqual(ctx_unmanaged.exception.code, 'UNMANAGED_VOLUME')
        managed_env = sm.ensure_project_secrets(self.root, mode='storage-only')
        with patch.object(Path, 'iterdir', autospec=True, side_effect=guarded_iterdir):
            self.assertEqual(
                sm.ensure_project_secrets(self.root, mode='storage-only', existing=True, pgdata=locked),
                managed_env,
            )

    def test_dl10_fresh_empty_binds_pin_permission_error_only_when_exact(self):
        locked = self.base / 'fresh-locked-bind'
        locked.mkdir(mode=0o700)
        st = locked.lstat()
        canon = os.path.realpath(locked)
        rec = self.base / 'dl10-fresh-binds.json'
        rec.write_text(json.dumps([{'path': canon, 'dev': st.st_dev, 'ino': st.st_ino}]), encoding='utf-8')
        rec.chmod(0o600)

        wrong_ino = self.base / 'wrong-ino.json'
        wrong_ino.write_text(json.dumps([{'path': canon, 'dev': st.st_dev, 'ino': st.st_ino + 1}]), encoding='utf-8')
        wrong_ino.chmod(0o600)

        world_read = self.base / 'world-read.json'
        world_read.write_text(json.dumps([{'path': canon, 'dev': st.st_dev, 'ino': st.st_ino}]), encoding='utf-8')
        world_read.chmod(0o644)

        orig_iterdir = Path.iterdir
        orig_lstat = Path.lstat

        def perm_iterdir(path_self):
            if path_self == locked:
                raise PermissionError(13, 'Permission denied')
            return orig_iterdir(path_self)

        def perm_child_lstat(path_self):
            if str(path_self).startswith(str(locked) + os.sep):
                raise PermissionError(13, 'Permission denied')
            return orig_lstat(path_self)

        with patch.object(Path, 'iterdir', autospec=True, side_effect=perm_iterdir):
            with patch.dict(os.environ, {'DL_FRESH_EMPTY_BINDS': ''}, clear=False):
                self.assertTrue(sm.retained(locked))
            with patch.dict(os.environ, {'DL_FRESH_EMPTY_BINDS': str(wrong_ino)}, clear=False):
                self.assertTrue(sm.retained(locked))
            with patch.dict(os.environ, {'DL_FRESH_EMPTY_BINDS': str(world_read)}, clear=False):
                self.assertTrue(sm.retained(locked))
            with patch.dict(os.environ, {'DL_FRESH_EMPTY_BINDS': str(rec)}, clear=False):
                self.assertFalse(sm.retained(locked))
                self.assertFalse(sm._retained_bind_target(locked))
                with patch.object(Path, 'lstat', autospec=True, side_effect=perm_child_lstat):
                    self.assertFalse(sm._retained_bind_target(locked, rel_subpath='18/docker'))

        # If the directory IS readable and non-empty, retained() must still return True.
        (locked / 'existing-data').write_text('keep', encoding='utf-8')
        with patch.dict(os.environ, {'DL_FRESH_EMPTY_BINDS': str(rec)}, clear=False):
            self.assertTrue(sm.retained(locked))
            self.assertTrue(sm._retained_bind_target(locked))

    def test_dl07_double_failure_rollback_preserves_private_recovery_backup(self):
        state_dir = self.base / 'double-fail-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
        sm.write_model(
            gw_dir,
            {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}},
            env,
            {},
        )
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_web = (gw_dir / 'megaui-next.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'double-fail-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'new-smtp-published'}},
            }
        })
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        hooks = (
            'MODE="megaui"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'mv() {\n'
            '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
            '  if [[ "$*" == */.m2w.* && "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
            '  command mv "$@"\n'
            '}\n'
            'cp() {\n'
            '  if [[ "$*" == *"dl07-pub-bak/env/megaui-next.env"* ]]; then return 1; fi\n'
            '  command cp "$@"\n'
            '}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('SMTP_PASS=new-smtp-published', (gw_dir / 'megaui-next.env').read_text(encoding='utf-8'))
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        recovery_dirs = list(state_dir.glob('.dl07-recovery.*'))
        self.assertEqual(len(recovery_dirs), 1, proc.stderr)
        rec = recovery_dirs[0]
        self.assertIn(str(rec), proc.stderr)
        self.assertEqual(stat.S_IMODE(rec.stat().st_mode), 0o700)
        rec_web = rec / 'env' / 'megaui-next.env'
        self.assertTrue(rec_web.is_file())
        self.assertEqual(stat.S_IMODE(rec_web.stat().st_mode), 0o600)
        self.assertEqual(rec_web.read_text(encoding='utf-8'), prior_web)
        self.assertEqual(list(tmp_dir.glob('deploy-local.*')), [])

    def test_dl07_create_commit_refuses_occupied_storage_appearing_after_stage(self):
        for kind in ('bind_dir', 'named_volume'):
            with self.subTest(kind=kind):
                state_dir = self.base / f'create-race-{kind}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                pg_bind = self.base / f'pg-bind-{kind}'
                pg_bind.mkdir(mode=0o700)
                stage_dir = self.base / f'stage-{kind}'
                src_json = self.base / f'final-{kind}.json'
                src_json.write_text(
                    json.dumps({'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}),
                    encoding='utf-8',
                )
                staged_compose = self.base / f'cand-{kind}.yml'
                args_common = [
                    str(gw_dir),
                    'storage-only',
                    '127.0.0.1:15433',
                    'create',
                    str(pg_bind),
                    '',
                    str(src_json),
                    str(staged_compose),
                    str(stage_dir),
                ]
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.stage_candidate(args_common)
                self.assertFalse(gw_dir.exists())
                self.assertFalse(staged_compose.with_name('deploy-local.compose.yml').exists())

                if kind == 'bind_dir':
                    (pg_bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
                    with patch.object(sm, 'inspect_volumes', return_value=False):
                        with self.assertRaises(sm.Refusal) as ctx:
                            sm.commit_staged(args_common)
                else:
                    with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: 'alpha_mega2-postgres\n' if '--format' in cmd else ''):
                        with self.assertRaises(sm.Refusal) as ctx:
                            sm.commit_staged(args_common)
                self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')
                self.assertFalse(gw_dir.exists())
                self.assertFalse((gw_dir / 'postgres.env').exists())

    def test_dl07_wipe_failure_messages_distinguish_pre_and_post_wipe(self):
        for phase in ('pre_wipe', 'post_wipe'):
            with self.subTest(phase=phase):
                state_dir = self.base / f'wipe-msg-{phase}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

                tmp_dir = self.base / f'wipe-msg-tmp-{phase}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                cand_fail = 'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then exit 1; fi\n' if phase == 'pre_wipe' else ''
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                    '  exit 0\n'
                    'fi\n'
                    + cand_fail +
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)
                mv_fail = (
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    '  if [[ "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    if phase == 'post_wipe'
                    else ''
                )
                script = self._bundle_apply_env(
                    tmp_dir,
                    state_dir,
                    gw_dir,
                    live_compose,
                    extra=(
                        'export MEGA2_DEPLOY_LANG="en"\n'
                        'VOLUME_ACTION="wipe"\n'
                        'run_py() { return 0; }\n'
                        + mv_fail +
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)
                if phase == 'pre_wipe':
                    self.assertIn('volumes were preserved', proc.stderr)
                else:
                    self.assertNotIn('volumes were preserved', proc.stderr)
                    self.assertIn('after wiping volumes', proc.stderr)

    def test_dl07_post_wipe_check_distinguishes_probe_failed_from_residual_volume(self):
        cases = (
            ('probe_failed', 'en', 'Docker volume inspection failed after wiping volumes', 'still remain after wipe'),
            ('probe_failed', 'zh', 'Docker 数据卷检查失败', '检测到残留卷'),
            ('residual_volume', 'en', 'Managed or unmanaged volumes still remain after wipe', 'inspection failed'),
            ('residual_volume', 'zh', '仍检测到残留卷', '数据卷检查失败'),
        )
        for outcome, lang, expected_msg, forbidden_msg in cases:
            with self.subTest(outcome=outcome, lang=lang):
                state_dir = self.base / f'wipe-check-{outcome}-{lang}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

                tmp_dir = self.base / f'wipe-check-tmp-{outcome}-{lang}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                if outcome == 'probe_failed':
                    vol_branch = 'if [[ "$1" == volume && "$2" == ls ]]; then exit 1; fi\n'
                else:
                    vol_branch = (
                        'if [[ "$1" == volume && "$2" == ls ]]; then\n'
                        '  if [[ "$*" == *"{{.Name}}"* ]]; then echo "alpha_mega2-postgres"; fi\n'
                        '  exit 0\n'
                        'fi\n'
                    )
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                    '  exit 0\n'
                    'fi\n'
                    + vol_branch +
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)
                script = self._bundle_apply_env(
                    tmp_dir,
                    state_dir,
                    gw_dir,
                    live_compose,
                    extra=(
                        f'export MEGA2_DEPLOY_LANG="{lang}"\n'
                        'VOLUME_ACTION="wipe"\n'
                        'run_py() { return 0; }\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)
                self.assertIn(expected_msg, proc.stderr)
                self.assertNotIn(forbidden_msg, proc.stderr)
                if lang == 'en':
                    self.assertIn('removed Docker volumes cannot be restored by file rollback', proc.stderr)
                else:
                    self.assertIn('已删除的数据卷无法通过文件回滚恢复', proc.stderr)

    def test_dl07_wipe_verifies_staged_generation_before_gateway_removal_and_down_v(self):
        state_dir = self.base / 'wipe-verify-staged-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'wipe-verify-staged-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        calls_log = tmp_dir / 'calls.log'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "docker:%s\\n" "$*" >> "{calls_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  : > "{tmp_dir}/dl07-stage/live-compose.json"\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'export MEGA2_DEPLOY_LANG="en"\n'
                'VOLUME_ACTION="wipe"\n'
                'run_py() { return 0; }\n'
                f'remove_our_gateway() {{ printf "remove_our_gateway\\n" >> "{calls_log}"; return 0; }}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Staged candidate generation verification failed', proc.stderr)
        self.assertIn('volumes were preserved', proc.stderr)
        calls = calls_log.read_text(encoding='utf-8')
        self.assertNotIn('remove_our_gateway', calls)
        self.assertNotIn('down -v', calls)
        self.assertNotIn(' down', calls)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)

    def test_dl07_wipe_refuses_substituted_or_tampered_candidate_before_gateway_removal_and_down_v(self):
        state_dir = self.base / 'wipe-tamper-cand-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'wipe-tamper-cand-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        calls_log = tmp_dir / 'calls.log'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "docker:%s\\n" "$*" >> "{calls_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  printf \'%s\\n\' \'{{"services":{{"redis":{{"image":"redis:7"}}}}}}\' > "{tmp_dir}/deploy-local.compose.yml.candidate"\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'export MEGA2_DEPLOY_LANG="en"\n'
                'VOLUME_ACTION="wipe"\n'
                'run_py() { return 0; }\n'
                f'remove_our_gateway() {{ printf "remove_our_gateway\\n" >> "{calls_log}"; return 0; }}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Staged candidate generation verification failed', proc.stderr)
        self.assertIn('volumes were preserved', proc.stderr)
        calls = calls_log.read_text(encoding='utf-8')
        self.assertNotIn('remove_our_gateway', calls)
        self.assertNotIn('down -v', calls)
        self.assertNotIn(' down', calls)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)

        # Direct Python verification: tampered candidate, wrong candidate path, and tampered live-compose must all fail.
        stage_py = self.base / 'tamper-py-stage'
        cand_py = self.base / 'tamper-py-cand.yml'
        other_cand = self.base / 'tamper-py-other.yml'
        model_py = self.base / 'tamper-py-model.json'
        model_py.write_text(json.dumps({'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}), encoding='utf-8')
        args_py = [
            str(gw_dir), 'storage-only', '127.0.0.1:15433', 'wipe',
            '', '', str(model_py), str(cand_py), str(stage_py),
        ]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate(args_py)
            sm.verify_staged(args_py)
            shutil.copy2(cand_py, other_cand)
            other_cand.chmod(0o600)
            with self.assertRaises(sm.Refusal) as ctx_path:
                sm.verify_staged(args_py[:7] + [str(other_cand), str(stage_py)])
            self.assertEqual(ctx_path.exception.code, 'CREDENTIAL_CONFLICT')

            orig_cand = cand_py.read_text(encoding='utf-8')
            sm.atomic_write(cand_py, '{"services":{"redis":{"image":"redis:7"}}}\n')
            with self.assertRaises(sm.Refusal) as ctx_cand:
                sm.verify_staged(args_py)
            self.assertEqual(ctx_cand.exception.code, 'CREDENTIAL_CONFLICT')

            sm.atomic_write(cand_py, orig_cand)
            sm.verify_staged(args_py)
            sm.atomic_write(stage_py / 'live-compose.json', '{"services":{"redis":{"image":"redis:7"}}}\n')
            with self.assertRaises(sm.Refusal) as ctx_live:
                sm.verify_staged(args_py)
            self.assertEqual(ctx_live.exception.code, 'CREDENTIAL_CONFLICT')

    def test_dl07_wipe_refuses_external_volume_before_gateway_removal_and_down_v(self):
        state_dir = self.base / 'wipe-external-vol-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'wipe-external-vol-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        calls_log = tmp_dir / 'calls.log'
        wiped_flag = tmp_dir / 'down_v_ran'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        mixed_config = {
            'volumes': {
                'pg': {'name': 'alpha_pg'},
                'objects': {'external': True, 'name': 'shared_objects'},
            },
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}],
                },
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {
                    'image': 'rustfs/rustfs:1.0.7',
                    'volumes': [{'type': 'volume', 'source': 'objects', 'target': '/data'}],
                },
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            },
        }
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "docker:%s\\n" "$*" >> "{calls_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{json.dumps(mixed_config)}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"volume ls --format"* ]]; then\n'
            f'  if [[ -f "{wiped_flag}" ]]; then\n'
            '    printf "shared_objects\\n"\n'
            '  else\n'
            '    printf "alpha_pg\\nshared_objects\\n"\n'
            '  fi\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"volume ls -q"* ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"down -v"* ]]; then\n'
            f'  : > "{wiped_flag}"\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'export MEGA2_DEPLOY_LANG="en"\n'
                'VOLUME_ACTION="wipe"\n'
                'run_py() { return 0; }\n'
                f'remove_our_gateway() {{ printf "remove_our_gateway\\n" >> "{calls_log}"; return 0; }}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('UNMANAGED_VOLUME', proc.stderr)
        self.assertIn('volumes were preserved', proc.stderr)
        calls = calls_log.read_text(encoding='utf-8') if calls_log.exists() else ''
        self.assertNotIn('remove_our_gateway', calls)
        self.assertNotIn('down -v', calls)
        self.assertNotIn(' down', calls)
        self.assertFalse(wiped_flag.exists())
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)

        # Verify stage_candidate, verify_staged, and non-postgres/rustfs external volumes also refuse wipe,
        # while post-wipe check_wiped continues to reject residual volumes.
        mixed_json = tmp_dir / 'mixed.json'
        mixed_json.write_text(json.dumps(mixed_config), encoding='utf-8')
        mega2_ext_json = tmp_dir / 'mega2-ext.json'
        mega2_ext_json.write_text(
            json.dumps({
                'volumes': {'objects': {'external': True, 'name': 'shared_objects'}},
                'services': {
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'volumes': [{'type': 'volume', 'source': 'objects', 'target': '/data'}],
                    }
                },
            }),
            encoding='utf-8',
        )
        for model_file in (mixed_json, mega2_ext_json):
            with self.subTest(model_file=model_file.name), patch.object(sm, 'quiet', return_value=''):
                with self.assertRaises(sm.Refusal) as ctx_pre:
                    sm.preflight([str(gw_dir), 'storage-only', '127.0.0.1:15433', 'wipe', '', '', str(model_file), str(live_compose)])
                self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                with self.assertRaises(sm.Refusal) as ctx_stg:
                    sm.stage_candidate([str(gw_dir), 'storage-only', '127.0.0.1:15433', 'wipe', '', '', str(model_file), str(tmp_dir / 'cand.yml'), str(tmp_dir / 'stg')])
                self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                with self.assertRaises(sm.Refusal) as ctx_ver:
                    sm.verify_staged([str(gw_dir), 'storage-only', '127.0.0.1:15433', 'wipe', '', '', str(model_file), str(tmp_dir / 'cand.yml'), str(tmp_dir / 'stg')])
                self.assertEqual(ctx_ver.exception.code, 'UNMANAGED_VOLUME')
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: 'shared_objects\n' if '--format' in cmd else ''):
            with self.assertRaises(sm.Refusal) as ctx_chk:
                sm.check_wiped(['alpha', str(mixed_json)])
            self.assertEqual(ctx_chk.exception.code, 'UNMANAGED_VOLUME')

        pg_ext_model = {
            'volumes': {'pg': {'external': True, 'name': 'shared_pg'}},
            'services': {'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}]}},
        }
        with patch.object(sm, 'quiet', return_value=''):
            self.assertTrue(sm._volume_spec_retained(pg_ext_model['volumes']['pg']))
            self.assertTrue(sm.retained_mounts(pg_ext_model))
            pg_ext_json = tmp_dir / 'pg-ext.json'
            pg_ext_json.write_text(json.dumps(pg_ext_model), encoding='utf-8')
            fresh_ext_root = self.base / 'secrets' / 'fresh-ext'
            fresh_ext_root.mkdir(parents=True, mode=0o700)
            with self.assertRaises(sm.Refusal) as ctx_create:
                sm.preflight([str(fresh_ext_root), 'storage-only', '127.0.0.1:15433', 'create', '', '', str(pg_ext_json)])
            self.assertEqual(ctx_create.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_compose_gen_recognizes_json_write_model_output(self):
        pg_dir = self.base / 'pg-bind-json'
        pg_dir.mkdir(mode=0o700)
        env = sm.ensure_project_secrets(self.root, mode='megaui')
        model = {
            'services': {
                'postgres': {
                    'volumes': [
                        {'type': 'bind', 'source': str(pg_dir), 'target': '/var/lib/postgresql/data'},
                    ],
                },
                'megaui-next': {
                    'environment': {'SMTP_PASS': 'json-pass'},
                },
            },
        }
        dest = sm.write_model(self.root, model, env, {})
        self.assertTrue(dest.read_text(encoding='utf-8').lstrip().startswith('{'))
        self.assertEqual(compose_gen._yaml_service_keys(dest), {'postgres', 'megaui-next'})
        self.assertTrue(compose_gen._override_has_bind(dest, 'postgres', str(pg_dir)))
        self.assertFalse(compose_gen._override_has_bind(dest, 'postgres', str(self.base / 'other-pg')))
        self.assertEqual(compose_gen.detect_stack_mode(self.root), 'megaui')

    def test_dl07_empty_secrets_dir_and_plain_print_config_leave_dirs_untouched(self):
        parent = self.base / 'owned-parent'
        parent.mkdir(mode=0o755)
        child_cwd = parent / 'child-cwd'
        child_cwd.mkdir(mode=0o755)
        os.chmod(parent, 0o755)
        os.chmod(child_cwd, 0o755)

        plain_root = self.base / 'plain-print-state'
        env_plain = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.home),
            'TMPDIR': str(self.base),
            'MEGA2_DEPLOY_DIR': str(plain_root),
        }
        proc_plain = subprocess.run(
            [str(SCRIPT.resolve()), '--set', 'images.pull_policy=never', '--print-config'],
            cwd=str(child_cwd),
            env=env_plain,
            capture_output=True,
            text=True,
            check=True,
        )
        plain_doc = json.loads(proc_plain.stdout)
        self.assertEqual(plain_doc['values']['images.pull_policy'], 'never')
        self.assertFalse(plain_root.exists())
        self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

        empty_root = self.base / 'empty-path-state'
        env_empty = dict(env_plain, MEGA2_DEPLOY_DIR=str(empty_root))
        proc_empty = subprocess.run(
            [str(SCRIPT.resolve()), '--set', 'paths.secrets_dir=', '--print-config'],
            cwd=str(child_cwd),
            env=env_empty,
            capture_output=True,
            text=True,
            check=True,
        )
        empty_doc = json.loads(proc_empty.stdout)
        self.assertEqual(empty_doc['paths']['project_dir'], '')
        self.assertFalse(empty_root.exists())
        self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

        sec_file = self.base / 'empty-sec-file'
        sm.atomic_write(sec_file, 'canary-empty-path')
        proc_sec = subprocess.run(
            [
                str(SCRIPT.resolve()),
                '--set', 'paths.secrets_dir=',
                '--secret-file', f'test.password={sec_file}',
                '--print-config',
            ],
            cwd=str(child_cwd),
            env=env_empty,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_sec.returncode, 0)
        self.assertIn('INVALID_VALUE', proc_sec.stderr)
        self.assertFalse(empty_root.exists())
        self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

        old_cwd = os.getcwd()
        try:
            os.chdir(child_cwd)
            for bad_path in ('', '   ', None):
                with self.assertRaises(options_schema.ConfigError) as ctx:
                    options_schema._ensure_private_project_dir(bad_path, environ=env_empty)
                self.assertEqual(ctx.exception.code, 'INVALID_VALUE')
        finally:
            os.chdir(old_cwd)
        self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

    def test_dl07_double_failure_recovery_mktemp_fail_preserves_backup_outside_tmp(self):
        for trigger in ('exit', 'signal'):
            with self.subTest(trigger=trigger):
                state_dir = self.base / f'rec-mktemp-state-{trigger}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
                sm.write_model(
                    gw_dir,
                    {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}},
                    env,
                    {},
                )
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                prior_web = (gw_dir / 'megaui-next.env').read_text(encoding='utf-8')

                tmp_dir = self.base / f'rec-mktemp-tmp-{trigger}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                final_model = json.dumps({
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {'image': 'genedna/mega2:latest'},
                        'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                        'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                        'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'new-smtp-published'}},
                    }
                })
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)

                if trigger == 'exit':
                    fail_hook = (
                        'mv() {\n'
                        '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                        '  if [[ "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
                        '  command mv "$@"\n'
                        '}\n'
                    )
                else:
                    fail_hook = (
                        'mv() {\n'
                        '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                        '  if [[ "$last" == */deploy-local.compose.yml ]]; then kill -TERM "$$"; return 1; fi\n'
                        '  command mv "$@"\n'
                        '}\n'
                    )
                hooks = (
                    'MODE="megaui"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'mktemp() {\n'
                    '  if [[ "$*" == *".dl07-recovery."* ]]; then return 1; fi\n'
                    '  command mktemp "$@"\n'
                    '}\n'
                    + fail_hook +
                    'cp() {\n'
                    '  if [[ "$*" == *"dl07-pub-bak/env/megaui-next.env"* ]]; then return 1; fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(list(tmp_dir.glob('deploy-local.*')), [])
                self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])
                m = re.search(r'Rollback incomplete; recovery backup remains at: (\S+)', proc.stderr)
                self.assertIsNotNone(m, proc.stderr)
                if trigger == 'exit':
                    self.assertNotIn('backup missing or inaccessible', proc.stderr)
                    self.assertIn('Publication rollback was incomplete; recovery backup remains at:', proc.stderr)
                bak_path = Path(m.group(1))
                self.assertTrue(bak_path.is_dir(), proc.stderr)
                self.assertEqual(stat.S_IMODE(bak_path.stat().st_mode), 0o700)
                bak_web = bak_path / 'env' / 'megaui-next.env'
                self.assertTrue(bak_web.is_file())
                self.assertEqual(stat.S_IMODE(bak_web.stat().st_mode), 0o600)
                self.assertEqual(bak_web.read_text(encoding='utf-8'), prior_web)

    def test_dl07_rollback_covers_downloaded_compose_and_external_gateway_artifacts(self):
        # Part 1: DOWNLOADED_COMPOSE=1 replaces FINAL_COMPOSE_FILE then fails scope-labels.yml rename
        for had_prior in (True, False):
            with self.subTest(had_prior=had_prior):
                state_dir = self.base / f'dl-compose-state-{had_prior}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
                prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                final_compose = state_dir / 'linux-storage-only-compose.yml'
                if had_prior:
                    final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                    final_compose.chmod(0o600)

                tmp_dir = self.base / f'dl-compose-tmp-{had_prior}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                downloaded_src = tmp_dir / 'downloaded-compose.yml'
                downloaded_src.write_text('services:\n  new-downloaded: {}\n', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                final_model = json.dumps({
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {'image': 'genedna/mega2:latest'},
                    }
                })
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)
                hooks = (
                    f'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                    f'COMPOSE_FILE="{downloaded_src}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    '  if [[ "$last" == */scope-labels.yml ]]; then return 1; fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                if had_prior:
                    self.assertTrue(final_compose.is_file())
                    self.assertEqual(final_compose.read_text(encoding='utf-8'), 'services:\n  prior-base: {}\n')
                else:
                    self.assertFalse(final_compose.exists())

        # Part 2: ACCESS=external generates ca/ and gateway-* before candidate validation fails
        for pre_existing_ca in (False, True):
            with self.subTest(pre_existing_ca=pre_existing_ca):
                state_dir = self.base / f'ext-gw-rollback-{pre_existing_ca}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                if pre_existing_ca:
                    existing_gw = gw_dir / 'gateway-existing'
                    existing_gw.mkdir(mode=0o700)
                    (existing_gw / 'marker.txt').write_text('keep-release\n', encoding='utf-8')

                tmp_dir = self.base / f'ext-gw-tmp-{pre_existing_ca}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                eff_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 29000, 'target': 9000}]},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'entrypoint': ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']},
                        'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2', 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret', 'MEGA_LFS__SSH__PORT': '2222'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 9000, 'target': 8000}]},
                    }
                }
                eff_json = json.dumps(eff_model)
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{eff_json}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                    '  exit 1\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)
                if pre_existing_ca:
                    app.issue_certificate(gw_dir, gw_dir / 'gateway-existing', '192.0.2.24', 'workspace.mega2.internal')
                    prior_ca_crt = (gw_dir / 'ca' / 'ca.crt').read_bytes()

                hooks = (
                    'ACCESS="external"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'dlwb_prepare_override() { DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf "services: {}\\n" > "$DLWB_OVERRIDE_FILE"; }\n'
                    'dl06_stamp_scope_labels() { :; }\n'
                    'dl06_verify_final_labels() { :; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Invalid private Compose file', proc.stderr)
                self.assertFalse((gw_dir / 'rustfs-secret').exists())
                self.assertFalse((gw_dir / 'push-token').exists())
                if pre_existing_ca:
                    self.assertTrue((gw_dir / 'ca' / 'ca.crt').is_file())
                    self.assertEqual((gw_dir / 'ca' / 'ca.crt').read_bytes(), prior_ca_crt)
                    self.assertEqual([p.name for p in gw_dir.glob('gateway-*')], ['gateway-existing'])
                    self.assertEqual((gw_dir / 'gateway-existing' / 'marker.txt').read_text(encoding='utf-8'), 'keep-release\n')
                else:
                    self.assertFalse((gw_dir / 'ca').exists())
                    self.assertEqual(list(gw_dir.glob('gateway-*')), [])

    def test_dl07_concurrent_project_downloaded_compose_preserved_on_rollback(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })

        def _make_beta_runner(tmp_b, state_dir, gw_beta, live_b, final_compose, dl_src_b):
            (tmp_b / 'bin' / 'docker').write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                f"  printf '%s\\n' '{final_model}'\n"
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (tmp_b / 'bin' / 'docker').chmod(0o700)
            beta_script_file = tmp_b / 'run_beta.sh'
            beta_script = self._bundle_apply_env(
                tmp_b,
                state_dir,
                gw_beta,
                live_b,
                extra=(
                    'PROJECT="beta"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                    f'COMPOSE_FILE="{dl_src_b}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="create"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )
            beta_script_file.write_text(beta_script, encoding='utf-8')
            beta_script_file.chmod(0o700)
            return beta_script_file

        # 1. Pre-write failure (candidate config --quiet returns 1) and pre-publish refusal (passing config --quiet).
        for had_prior in (False, True):
            for cand_rc in (1, 0):
                with self.subTest(had_prior=had_prior, cand_rc=cand_rc):
                    state_dir = self.base / f'concurrent-fc-{had_prior}-{cand_rc}'
                    gw_alpha = state_dir / 'secrets' / 'alpha'
                    gw_beta = state_dir / 'secrets' / 'beta'
                    gw_alpha.mkdir(parents=True, mode=0o700)
                    gw_beta.mkdir(parents=True, mode=0o700)
                    env_a = sm.ensure_project_secrets(gw_alpha, mode='storage-only', address='127.0.0.1:15433')
                    sm.write_model(gw_alpha, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_a, {})
                    prior_pg_a = (gw_alpha / 'postgres.env').read_text(encoding='utf-8')
                    live_a = gw_alpha / 'deploy-local.compose.yml'
                    live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
                    live_a.chmod(0o600)
                    live_b = gw_beta / 'deploy-local.compose.yml'

                    final_compose = state_dir / 'linux-storage-only-compose.yml'
                    if had_prior:
                        final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                        final_compose.chmod(0o644)

                    tmp_a = self.base / f'concurrent-fc-tmp-a-{had_prior}-{cand_rc}'
                    tmp_b = self.base / f'concurrent-fc-tmp-b-{had_prior}-{cand_rc}'
                    for d in (tmp_a, tmp_b):
                        d.mkdir(mode=0o700)
                        (d / 'config.json').write_text('{}', encoding='utf-8')
                        (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                        (d / 'bin').mkdir(mode=0o700)

                    dl_src_a = tmp_a / 'alpha-downloaded.yml'
                    dl_src_a.write_text('services:\n  alpha-downloaded: {}\n', encoding='utf-8')
                    dl_src_b = tmp_b / 'beta-downloaded.yml'
                    dl_src_b.write_text('services:\n  beta-committed: {}\n', encoding='utf-8')
                    beta_script_file = _make_beta_runner(tmp_b, state_dir, gw_beta, live_b, final_compose, dl_src_b)

                    (tmp_a / 'bin' / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        f"  printf '%s\\n' '{final_model}'\n"
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                        f'  bash "{beta_script_file}"\n'
                        f'  exit {cand_rc}\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (tmp_a / 'bin' / 'docker').chmod(0o700)

                    alpha_hooks = (
                        'DOWNLOADED_COMPOSE=1\n'
                        f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                        f'COMPOSE_FILE="{dl_src_a}"\n'
                        'MODE="storage"\n'
                        'VOLUME_ACTION="keep"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    )
                    alpha_script = self._bundle_apply_env(tmp_a, state_dir, gw_alpha, live_a, extra=alpha_hooks)
                    proc = subprocess.run(['bash', '-c', alpha_script], capture_output=True, text=True)
                    self.assertNotEqual(proc.returncode, 0)
                    if cand_rc == 1:
                        self.assertIn('Invalid private Compose file', proc.stderr)
                    else:
                        self.assertIn('Could not write Compose file', proc.stderr)
                    self.assertTrue(final_compose.is_file(), proc.stderr)
                    self.assertEqual(final_compose.read_text(encoding='utf-8'), 'services:\n  beta-committed: {}\n')
                    self.assertEqual(live_a.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep-a"}}}')
                    self.assertEqual((gw_alpha / 'postgres.env').read_text(encoding='utf-8'), prior_pg_a)

        # 2. Post-write race with BOTH different bytes and IDENTICAL bytes from concurrent beta commit.
        for same_bytes in (False, True):
            for had_prior in (True, False):
                with self.subTest(same_bytes=same_bytes, had_prior=had_prior):
                    state_dir = self.base / f'concurrent-fc-pw-{same_bytes}-{had_prior}'
                    gw_alpha = state_dir / 'secrets' / 'alpha'
                    gw_beta = state_dir / 'secrets' / 'beta'
                    gw_alpha.mkdir(parents=True, mode=0o700)
                    gw_beta.mkdir(parents=True, mode=0o700)
                    env_a = sm.ensure_project_secrets(gw_alpha, mode='storage-only', address='127.0.0.1:15433')
                    sm.write_model(gw_alpha, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_a, {})
                    prior_pg_a = (gw_alpha / 'postgres.env').read_text(encoding='utf-8')
                    live_a = gw_alpha / 'deploy-local.compose.yml'
                    live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
                    live_a.chmod(0o600)
                    live_b = gw_beta / 'deploy-local.compose.yml'
                    final_compose = state_dir / 'linux-storage-only-compose.yml'
                    if had_prior:
                        final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                        final_compose.chmod(0o644)

                    tmp_pw = self.base / f'concurrent-fc-pw-tmp-{same_bytes}-{had_prior}'
                    tmp_b = self.base / f'concurrent-fc-pw-beta-{same_bytes}-{had_prior}'
                    for d in (tmp_pw, tmp_b):
                        d.mkdir(mode=0o700)
                        (d / 'config.json').write_text('{}', encoding='utf-8')
                        (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                        (d / 'bin').mkdir(mode=0o700)

                    dl_src_pw = tmp_pw / 'alpha-dl.yml'
                    dl_src_pw.write_text('services:\n  shared-official: {}\n', encoding='utf-8')
                    dl_src_b = tmp_b / 'beta-dl.yml'
                    expected_beta = 'services:\n  shared-official: {}\n' if same_bytes else 'services:\n  beta-later: {}\n'
                    dl_src_b.write_text(expected_beta, encoding='utf-8')
                    beta_script_file = _make_beta_runner(tmp_b, state_dir, gw_beta, live_b, final_compose, dl_src_b)

                    (tmp_pw / 'bin' / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        f"  printf '%s\\n' '{final_model}'\n"
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (tmp_pw / 'bin' / 'docker').chmod(0o700)
                    pw_hooks = (
                        'DOWNLOADED_COMPOSE=1\n'
                        f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                        f'COMPOSE_FILE="{dl_src_pw}"\n'
                        'MODE="storage"\n'
                        'VOLUME_ACTION="keep"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'mv() {\n'
                        '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                        '  if [[ "$last" == */scope-labels.yml ]]; then\n'
                        f'    bash "{beta_script_file}"\n'
                        '    return 1\n'
                        '  fi\n'
                        '  command mv "$@"\n'
                        '}\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    )
                    pw_script = self._bundle_apply_env(tmp_pw, state_dir, gw_alpha, live_a, extra=pw_hooks)
                    proc_pw = subprocess.run(['bash', '-c', pw_script], capture_output=True, text=True)
                    self.assertNotEqual(proc_pw.returncode, 0)
                    self.assertTrue(final_compose.is_file(), proc_pw.stderr)
                    self.assertEqual(final_compose.read_text(encoding='utf-8'), expected_beta)
                    self.assertEqual(live_a.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep-a"}}}')
                    self.assertEqual((gw_alpha / 'postgres.env').read_text(encoding='utf-8'), prior_pg_a)

        # 3. Interleaved SKIP with identical bytes (Claude R18 N1): beta backs up prior-base, alpha publishes shared-v2,
        # beta hits SKIP and re-stamps owner=beta, beta commits, then alpha fails at scope-labels.yml.
        state_skip = self.base / 'concurrent-fc-skip-interleave'
        gw_a = state_skip / 'secrets' / 'alpha'
        gw_b = state_skip / 'secrets' / 'beta'
        gw_a.mkdir(parents=True, mode=0o700)
        gw_b.mkdir(parents=True, mode=0o700)
        env_a = sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_a, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_a, {})
        live_a = gw_a / 'deploy-local.compose.yml'
        live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
        live_a.chmod(0o600)
        live_b = gw_b / 'deploy-local.compose.yml'
        fc_skip = state_skip / 'linux-storage-only-compose.yml'
        fc_skip.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
        fc_skip.chmod(0o644)

        tmp_a = self.base / 'concurrent-fc-skip-a'
        tmp_b = self.base / 'concurrent-fc-skip-b'
        for d in (tmp_a, tmp_b):
            d.mkdir(mode=0o700)
            (d / 'config.json').write_text('{}', encoding='utf-8')
            (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            (d / 'bin').mkdir(mode=0o700)
            (d / 'bin' / 'docker').write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                f"  printf '%s\\n' '{final_model}'\n"
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (d / 'bin' / 'docker').chmod(0o700)
        dl_shared_a = tmp_a / 'shared.yml'
        dl_shared_a.write_text('services:\n  shared-v2: {}\n', encoding='utf-8')
        dl_shared_b = tmp_b / 'shared.yml'
        dl_shared_b.write_text('services:\n  shared-v2: {}\n', encoding='utf-8')

        beta_ready = tmp_b / 'beta.ready'
        alpha_done = tmp_a / 'alpha.done'
        # Synchronized docker stubs: beta pauses after backup (at config --quiet) until alpha writes shared-v2,
        # then beta finishes (SKIP + re-stamp owner=beta + commit), then alpha fails at scope-labels.yml.
        (tmp_b / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  : > "{beta_ready}"\n'
            f'  for _ in $(seq 1 1200); do [[ -f "{alpha_done}" ]] && break; sleep 0.05; done\n'
            f'  [[ -f "{alpha_done}" ]] || exit 78\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_b / 'bin' / 'docker').chmod(0o700)

        beta_sync_script = self._bundle_apply_env(
            tmp_b, state_skip, gw_b, live_b,
            extra=(
                'PROJECT="beta"\n'
                'DOWNLOADED_COMPOSE=1\n'
                f'FINAL_COMPOSE_FILE="{fc_skip}"\n'
                f'COMPOSE_FILE="{dl_shared_b}"\n'
                'MODE="storage"\n'
                'VOLUME_ACTION="create"\n'
                'make_tmp\n'
                'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                'TUI_LOG="$TMP_DIR/tui.log"\n'
                'trap cleanup_tmp EXIT\n'
                'run_py() { return 0; }\n'
                'dl26_acquire_compose_base_lock() { return 0; }\n'
                'prepare_host_volume_dirs() { :; }\n'
                'dl06_write_scope_evidence() { :; }\n'
                'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        alpha_sync_script = self._bundle_apply_env(
            tmp_a, state_skip, gw_a, live_a,
            extra=(
                'DOWNLOADED_COMPOSE=1\n'
                f'FINAL_COMPOSE_FILE="{fc_skip}"\n'
                f'COMPOSE_FILE="{dl_shared_a}"\n'
                'MODE="storage"\n'
                'VOLUME_ACTION="keep"\n'
                'make_tmp\n'
                'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                'TUI_LOG="$TMP_DIR/tui.log"\n'
                'trap cleanup_tmp EXIT\n'
                'run_py() { return 0; }\n'
                'dl26_acquire_compose_base_lock() { return 0; }\n'
                'mv() {\n'
                '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                '  if [[ "$last" == */scope-labels.yml ]]; then\n'
                f'    : > "{alpha_done}"\n'
                '    for _ in $(seq 1 1200); do [[ -f "' + str(tmp_b / 'beta.rc') + '" ]] && break; sleep 0.05; done\n'
                '    return 1\n'
                '  fi\n'
                '  command mv "$@"\n'
                '}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        # Match the other two-writer fixture's startup budget. Require both
        # handoffs and always drain the worker, even on an early assertion.
        with subprocess.Popen(
            ['bash', '-c', f'{beta_sync_script}\nprintf "%s" "$?" > "{tmp_b}/beta.rc"'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as beta_proc:
            try:
                deadline = time.monotonic() + 60
                while not beta_ready.exists() and time.monotonic() < deadline:
                    if beta_proc.poll() is not None:
                        self.fail('beta exited before barrier: ' + ''.join(beta_proc.communicate()))
                    time.sleep(0.05)
                self.assertTrue(beta_ready.exists())
                alpha_proc = subprocess.run(['bash', '-c', alpha_sync_script], capture_output=True, text=True)
                self.assertTrue(alpha_done.exists(), alpha_proc.stderr)
                beta_out, beta_err = beta_proc.communicate(timeout=30)
                self.assertEqual(beta_proc.returncode, 0, beta_out + beta_err)
                self.assertEqual((tmp_b / 'beta.rc').read_text(encoding='utf-8'), '0')
            finally:
                if beta_proc.poll() is None:
                    alpha_done.touch()
                    try:
                        beta_proc.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        beta_proc.kill()
                        beta_proc.communicate()
        self.assertNotEqual(alpha_proc.returncode, 0)
        self.assertEqual(fc_skip.read_text(encoding='utf-8'), 'services:\n  shared-v2: {}\n')

    def test_dl07_interrupted_downloaded_compose_post_replace_reconciles_rollback(self):
        for had_prior in (False, True):
            with self.subTest(had_prior=had_prior):
                state_dir = self.base / f'fc-post-replace-{had_prior}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
                prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                final_compose = state_dir / 'linux-storage-only-compose.yml'
                if had_prior:
                    final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                    final_compose.chmod(0o644)

                tmp_dir = self.base / f'fc-post-replace-tmp-{had_prior}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                dl_src = tmp_dir / 'downloaded.yml'
                dl_src.write_text('services:\n  new-downloaded: {}\n', encoding='utf-8')
                (tmp_dir / 'bin').mkdir(mode=0o700)
                final_model = json.dumps({
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {'image': 'genedna/mega2:latest'},
                    }
                })
                (tmp_dir / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_dir / 'bin' / 'docker').chmod(0o700)

                # Fail immediately after mv -f .m2w.$$ FINAL_COMPOSE_FILE before clearing pending / setting TOUCHED.
                hooks = (
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                    f'COMPOSE_FILE="{dl_src}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    f'  if [[ "$*" == */.m2w.* && "$last" == "{final_compose}" ]]; then\n'
                    '    command mv "$@" || return $?\n'
                    '    return 1\n'
                    '  fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Could not write Compose file', proc.stderr)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)
                if had_prior:
                    self.assertTrue(final_compose.is_file())
                    self.assertEqual(final_compose.read_text(encoding='utf-8'), 'services:\n  prior-base: {}\n')
                    self.assertEqual(stat.S_IMODE(final_compose.stat().st_mode), 0o644)
                else:
                    self.assertFalse(final_compose.exists())

    def test_dl07_interrupted_downloaded_compose_restore_preserves_prior_mode(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })
        for prior_mode in (0o600, 0o644):
            with self.subTest(prior_mode=oct(prior_mode)):
                state_dir = self.base / f'fc-restore-mode-{prior_mode:04o}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
                prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                final_compose = state_dir / 'linux-storage-only-compose.yml'
                final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                final_compose.chmod(prior_mode)

                tmp_dir = self.base / f'fc-restore-mode-tmp-{prior_mode:04o}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                dl_src = tmp_dir / 'downloaded.yml'
                dl_src.write_text('services:\n  new-downloaded: {}\n', encoding='utf-8')
                (tmp_dir / 'bin').mkdir(mode=0o700)
                (tmp_dir / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_dir / 'bin' / 'docker').chmod(0o700)

                hooks = (
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                    f'COMPOSE_FILE="{dl_src}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    f'  if [[ "$*" == */.m2w.* && "$last" == "{final_compose}" ]]; then\n'
                    '    command mv "$@" || return $?\n'
                    '    return 1\n'
                    '  fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Could not write Compose file', proc.stderr)
                self.assertNotIn('Rollback incomplete', proc.stderr)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)
                self.assertTrue(final_compose.is_file())
                self.assertEqual(final_compose.read_text(encoding='utf-8'), 'services:\n  prior-base: {}\n')
                self.assertEqual(stat.S_IMODE(final_compose.stat().st_mode), prior_mode)

    def test_dl07_interrupted_unchanged_adoption_preserves_other_project_file(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })
        shared_text = 'services:\n  shared-v2: {}\n'

        # 1. Alpha snapshots (absent or preexisting prior-base), beta publishes shared-v2, alpha hits UNCHANGED
        #    and fails after recording owner=alpha (adopted=True) before clearing DL07_FINAL_COMPOSE_PENDING.
        for had_prior in (False, True):
            with self.subTest(case='interrupted_unchanged', had_prior=had_prior):
                state_dir = self.base / f'fc-unchanged-int-{had_prior}'
                gw_a = state_dir / 'secrets' / 'alpha'
                gw_b = state_dir / 'secrets' / 'beta'
                gw_a.mkdir(parents=True, mode=0o700)
                gw_b.mkdir(parents=True, mode=0o700)
                env_a = sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_a, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_a, {})
                prior_pg_a = (gw_a / 'postgres.env').read_text(encoding='utf-8')
                live_a = gw_a / 'deploy-local.compose.yml'
                live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
                live_a.chmod(0o600)
                live_b = gw_b / 'deploy-local.compose.yml'

                final_compose = state_dir / 'linux-storage-only-compose.yml'
                if had_prior:
                    final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                    final_compose.chmod(0o644)

                tmp_a = self.base / f'fc-unchanged-int-a-{had_prior}'
                tmp_b = self.base / f'fc-unchanged-int-b-{had_prior}'
                for d in (tmp_a, tmp_b):
                    d.mkdir(mode=0o700)
                    (d / 'config.json').write_text('{}', encoding='utf-8')
                    (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                    (d / 'bin').mkdir(mode=0o700)

                dl_a = tmp_a / 'shared.yml'
                dl_b = tmp_b / 'shared.yml'
                dl_a.write_text(shared_text, encoding='utf-8')
                dl_b.write_text(shared_text, encoding='utf-8')

                (tmp_b / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_b / 'bin' / 'docker').chmod(0o700)
                beta_script_file = tmp_b / 'run_beta.sh'
                beta_script = self._bundle_apply_env(
                    tmp_b, state_dir, gw_b, live_b,
                    extra=(
                        'PROJECT="beta"\n'
                        'DOWNLOADED_COMPOSE=1\n'
                        f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                        f'COMPOSE_FILE="{dl_b}"\n'
                        'MODE="storage"\n'
                        'VOLUME_ACTION="create"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'dl26_acquire_compose_base_lock() { return 0; }\n'
                        'prepare_host_volume_dirs() { :; }\n'
                        'dl06_write_scope_evidence() { :; }\n'
                        'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )
                beta_script_file.write_text(beta_script, encoding='utf-8')
                beta_script_file.chmod(0o700)

                (tmp_a / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                    f'  bash "{beta_script_file}"\n'
                    '  exit $?\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_a / 'bin' / 'docker').chmod(0o700)

                alpha_hooks = (
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                    f'COMPOSE_FILE="{dl_a}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'python3() {\n'
                    '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *".m2w."* ]]; then\n'
                    '    local code="$4"\n'
                    '    shift 4\n'
                    '    command python3 -I -B -c \'\n'
                    'import errno, os, sys\n'
                    '_code = sys.argv.pop(1)\n'
                    '_orig_replace = os.replace\n'
                    'def _fail_after_owner_update(src, dst, *a, **kw):\n'
                    '    _orig_replace(src, dst, *a, **kw)\n'
                    '    if os.path.basename(os.fspath(dst)) == ".dl07-final-compose.owner":\n'
                    '        raise OSError(errno.EIO, "injected failure after UNCHANGED owner update", os.fspath(dst))\n'
                    'os.replace = _fail_after_owner_update\n'
                    'exec(compile(_code, "<fc_pub>", "exec"))\n'
                    '\' "$code" "$@"\n'
                    '    return $?\n'
                    '  fi\n'
                    '  command python3 "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                alpha_script = self._bundle_apply_env(tmp_a, state_dir, gw_a, live_a, extra=alpha_hooks)
                proc = subprocess.run(['bash', '-c', alpha_script], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Could not write Compose file', proc.stderr)
                self.assertNotIn('Rollback incomplete', proc.stderr)
                self.assertTrue(final_compose.is_file(), proc.stderr)
                self.assertEqual(final_compose.read_text(encoding='utf-8'), shared_text)
                self.assertEqual(live_a.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep-a"}}}')
                self.assertEqual((gw_a / 'postgres.env').read_text(encoding='utf-8'), prior_pg_a)

                owner_doc = json.loads((state_dir / '.dl07-final-compose.owner').read_text(encoding='utf-8'))
                canon_fc = os.path.join(os.path.realpath(str(state_dir)), final_compose.name)
                self.assertTrue(owner_doc['entries'][canon_fc]['adopted'])

        # 2. Earlier writer beta cannot roll back a file after alpha adopts it (even if alpha fails after UNCHANGED).
        for had_prior in (False, True):
            with self.subTest(case='earlier_writer_blocked_after_adoption', had_prior=had_prior):
                state_dir = self.base / f'fc-adopted-writer-{had_prior}'
                gw_a = state_dir / 'secrets' / 'alpha'
                gw_b = state_dir / 'secrets' / 'beta'
                gw_a.mkdir(parents=True, mode=0o700)
                gw_b.mkdir(parents=True, mode=0o700)
                env_a = sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
                sm.write_model(gw_a, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_a, {})
                live_a = gw_a / 'deploy-local.compose.yml'
                live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
                live_a.chmod(0o600)
                live_b = gw_b / 'deploy-local.compose.yml'

                final_compose = state_dir / 'linux-storage-only-compose.yml'
                if had_prior:
                    final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
                    final_compose.chmod(0o644)

                tmp_a = self.base / f'fc-adopted-writer-a-{had_prior}'
                tmp_b = self.base / f'fc-adopted-writer-b-{had_prior}'
                for d in (tmp_a, tmp_b):
                    d.mkdir(mode=0o700)
                    (d / 'config.json').write_text('{}', encoding='utf-8')
                    (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                    (d / 'bin').mkdir(mode=0o700)
                    (d / 'bin' / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        f"  printf '%s\\n' '{final_model}'\n"
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (d / 'bin' / 'docker').chmod(0o700)

                dl_a = tmp_a / 'shared.yml'
                dl_b = tmp_b / 'shared.yml'
                dl_a.write_text(shared_text, encoding='utf-8')
                dl_b.write_text(shared_text, encoding='utf-8')

                alpha_ready = tmp_a / 'alpha.ready'
                alpha_go = tmp_a / 'alpha.go'
                beta_at_mv = tmp_b / 'beta.at_mv'
                beta_go = tmp_b / 'beta.go'

                (tmp_a / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                    f'  : > "{alpha_ready}"\n'
                    f'  for _ in $(seq 1 1200); do [[ -f "{alpha_go}" ]] && break; sleep 0.05; done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_a / 'bin' / 'docker').chmod(0o700)

                alpha_sync = self._bundle_apply_env(
                    tmp_a, state_dir, gw_a, live_a,
                    extra=(
                        'DOWNLOADED_COMPOSE=1\n'
                        f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                        f'COMPOSE_FILE="{dl_a}"\n'
                        'MODE="storage"\n'
                        'VOLUME_ACTION="keep"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'python3() {\n'
                        '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *".m2w."* ]]; then\n'
                        '    local code="$4"\n'
                        '    shift 4\n'
                        '    command python3 -I -B -c \'\n'
                        'import errno, os, sys\n'
                        '_code = sys.argv.pop(1)\n'
                        '_orig_replace = os.replace\n'
                        'def _fail_after_owner_update(src, dst, *a, **kw):\n'
                        '    _orig_replace(src, dst, *a, **kw)\n'
                        '    if os.path.basename(os.fspath(dst)) == ".dl07-final-compose.owner":\n'
                        '        raise OSError(errno.EIO, "injected failure after UNCHANGED owner update", os.fspath(dst))\n'
                        'os.replace = _fail_after_owner_update\n'
                        'exec(compile(_code, "<fc_pub>", "exec"))\n'
                        '\' "$code" "$@"\n'
                        '    return $?\n'
                        '  fi\n'
                        '  command python3 "$@"\n'
                        '}\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )
                beta_sync = self._bundle_apply_env(
                    tmp_b, state_dir, gw_b, live_b,
                    extra=(
                        'PROJECT="beta"\n'
                        'DOWNLOADED_COMPOSE=1\n'
                        f'FINAL_COMPOSE_FILE="{final_compose}"\n'
                        f'COMPOSE_FILE="{dl_b}"\n'
                        'MODE="storage"\n'
                        'VOLUME_ACTION="create"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'dl26_acquire_compose_base_lock() { return 0; }\n'
                        'mv() {\n'
                        '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                        '  if [[ "$last" == */scope-labels.yml ]]; then\n'
                        f'    : > "{beta_at_mv}"\n'
                        f'    for _ in $(seq 1 1200); do [[ -f "{beta_go}" ]] && break; sleep 0.05; done\n'
                        '    return 1\n'
                        '  fi\n'
                        '  command mv "$@"\n'
                        '}\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    ),
                )

                def _reap_proc(proc, go_path):
                    if proc is None:
                        return '', ''
                    if proc.poll() is None:
                        try:
                            go_path.write_text('go\n', encoding='utf-8')
                        except OSError:
                            pass
                        try:
                            return proc.communicate(timeout=30)
                        except subprocess.TimeoutExpired:
                            proc.terminate()
                            try:
                                return proc.communicate(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                return proc.communicate()
                    return proc.communicate()

                def _wait_barrier(proc, marker, go_path, label, timeout=60.0):
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        if marker.exists():
                            return
                        if proc.poll() is not None:
                            out, err = _reap_proc(proc, go_path)
                            self.fail(
                                f'{label} exited early (rc={proc.returncode}) before barrier {marker.name}\n'
                                f'stdout:\n{out}\nstderr:\n{err}'
                            )
                        time.sleep(0.05)
                    out, err = _reap_proc(proc, go_path)
                    self.fail(
                        f'{label} timed out after {timeout}s waiting for {marker.name} (rc={proc.returncode})\n'
                        f'stdout:\n{out}\nstderr:\n{err}'
                    )

                alpha_proc = subprocess.Popen(
                    ['bash', '-c', alpha_sync],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                beta_proc = None
                try:
                    _wait_barrier(alpha_proc, alpha_ready, alpha_go, 'alpha_proc')

                    beta_proc = subprocess.Popen(
                        ['bash', '-c', beta_sync],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    _wait_barrier(beta_proc, beta_at_mv, beta_go, 'beta_proc')

                    alpha_go.write_text('go\n', encoding='utf-8')
                    alpha_out, alpha_err = alpha_proc.communicate(timeout=30)
                    self.assertNotEqual(alpha_proc.returncode, 0, alpha_out + alpha_err)

                    beta_go.write_text('go\n', encoding='utf-8')
                    beta_out, beta_err = beta_proc.communicate(timeout=30)
                    self.assertNotEqual(beta_proc.returncode, 0, beta_out + beta_err)
                finally:
                    _reap_proc(beta_proc, beta_go)
                    _reap_proc(alpha_proc, alpha_go)

                self.assertTrue(final_compose.is_file())
                self.assertEqual(final_compose.read_text(encoding='utf-8'), shared_text)
                self.assertEqual(live_a.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep-a"}}}')
                self.assertFalse(live_b.exists())

    def test_dl07_restore_enforces_0600_mode_and_verifies_destination_security(self):
        state_dir = self.base / 'restore-mode-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / 'restore-mode-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'bin').mkdir(mode=0o700)
        extra = (
            'make_tmp\n'
            'dl07_backup_publication\n'
            'chmod 0644 "$DL07_BACKUP_DIR/env/postgres.env"\n'
            'printf "POSTGRES_PASSWORD=tampered\\n" > "$GATEWAY_DIR/postgres.env"\n'
            'dl07_restore_publication\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
        self.assertEqual(stat.S_IMODE((gw_dir / 'postgres.env').stat().st_mode), 0o600)

        # If destination mode check fails (e.g. chmod 600 blocked -> 0644 on destination), restore fails closed & preserves backup.
        tmp_fail = self.base / 'restore-mode-fail-tmp'
        tmp_fail.mkdir(mode=0o700)
        (tmp_fail / 'bin').mkdir(mode=0o700)
        extra_fail = (
            'make_tmp\n'
            'dl07_backup_publication\n'
            'chmod 0644 "$DL07_BACKUP_DIR/env/postgres.env"\n'
            'printf "POSTGRES_PASSWORD=tampered\\n" > "$GATEWAY_DIR/postgres.env"\n'
            'chmod() { if [[ "${1:-}" == "600" && "${2:-}" == */.dl07r.* ]]; then return 0; fi; command chmod "$@"; }\n'
            'if dl07_restore_publication; then exit 99; fi\n'
        )
        script_fail = self._bundle_apply_env(tmp_fail, state_dir, gw_dir, live_compose, extra=extra_fail)
        proc_fail = subprocess.run(['bash', '-c', script_fail], capture_output=True, text=True)
        self.assertEqual(proc_fail.returncode, 0, proc_fail.stdout + proc_fail.stderr)
        self.assertIn('private recovery backup preserved at:', proc_fail.stderr)
        self.assertEqual(len(list(state_dir.glob('.dl07-recovery.*'))), 1)
        # Restore clean 0600 on gw_dir/postgres.env for cleanup sanity.
        (gw_dir / 'postgres.env').chmod(0o600)

        # N2: Pre-existing 0755 project dir + 0644 override/env files are tightened cleanly by apply_stack,
        # so rollback does NOT trigger a false "Rollback incomplete".
        n2_state = self.base / 'n2-0755-state'
        n2_gw = n2_state / 'secrets' / 'alpha'
        n2_gw.mkdir(parents=True, mode=0o700)
        env_n2 = sm.ensure_project_secrets(n2_gw, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(n2_gw, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_n2, {})
        n2_prior_pg = (n2_gw / 'postgres.env').read_bytes()
        n2_live = n2_gw / 'deploy-local.compose.yml'
        n2_live.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        n2_live.chmod(0o644)
        n2_gw.chmod(0o755)
        n2_tmp = self.base / 'n2-0755-tmp'
        n2_tmp.mkdir(mode=0o700)
        (n2_tmp / 'config.json').write_text('{}', encoding='utf-8')
        (n2_tmp / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        (n2_tmp / 'bin').mkdir(mode=0o700)
        (n2_tmp / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (n2_tmp / 'bin' / 'docker').chmod(0o700)
        n2_hooks = (
            'MODE="storage"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'mv() {\n'
            '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
            '  if [[ "$*" == */.m2w.* && "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
            '  command mv "$@"\n'
            '}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        proc_n2 = subprocess.run(['bash', '-c', self._bundle_apply_env(n2_tmp, n2_state, n2_gw, n2_live, extra=n2_hooks)], capture_output=True, text=True)
        self.assertNotEqual(proc_n2.returncode, 0)
        self.assertNotIn('Rollback incomplete', proc_n2.stderr)
        self.assertNotIn('Publication rollback was incomplete', proc_n2.stderr)
        self.assertEqual(list(n2_state.glob('.dl07-recovery.*')), [])
        self.assertEqual(stat.S_IMODE(n2_gw.stat().st_mode), 0o700)
        self.assertEqual((n2_gw / 'postgres.env').read_bytes(), n2_prior_pg)

        # N2b: Pre-existing 0755 project dir + 0644 live compose failing early at candidate
        # `docker compose config --quiet` (before line :3000 chmod) relies on early chmod 700
        # so rollback remains complete without creating a .dl07-recovery.* directory.
        n2e_state = self.base / 'n2-early-0755-state'
        n2e_gw = n2e_state / 'secrets' / 'alpha'
        n2e_gw.mkdir(parents=True, mode=0o700)
        env_n2e = sm.ensure_project_secrets(n2e_gw, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(n2e_gw, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env_n2e, {})
        n2e_prior_pg = (n2e_gw / 'postgres.env').read_bytes()
        n2e_live = n2e_gw / 'deploy-local.compose.yml'
        n2e_live.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        n2e_live.chmod(0o644)
        n2e_gw.chmod(0o755)
        n2e_tmp = self.base / 'n2-early-0755-tmp'
        n2e_tmp.mkdir(mode=0o700)
        (n2e_tmp / 'config.json').write_text('{}', encoding='utf-8')
        (n2e_tmp / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        (n2e_tmp / 'bin').mkdir(mode=0o700)
        (n2e_tmp / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then exit 1; fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (n2e_tmp / 'bin' / 'docker').chmod(0o700)
        n2e_hooks = (
            'MODE="storage"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        proc_n2e = subprocess.run(['bash', '-c', self._bundle_apply_env(n2e_tmp, n2e_state, n2e_gw, n2e_live, extra=n2e_hooks)], capture_output=True, text=True)
        self.assertNotEqual(proc_n2e.returncode, 0)
        self.assertIn('Invalid private Compose file', proc_n2e.stderr)
        self.assertNotIn('Rollback incomplete', proc_n2e.stderr)
        self.assertNotIn('Publication rollback was incomplete', proc_n2e.stderr)
        self.assertEqual(list(n2e_state.glob('.dl07-recovery.*')), [])
        self.assertEqual(stat.S_IMODE(n2e_gw.stat().st_mode), 0o700)
        self.assertEqual((n2e_gw / 'postgres.env').read_bytes(), n2e_prior_pg)
        self.assertEqual(n2e_live.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')

        # N3: Direct dl07_restore_publication rejects a 0755 dir and hardlinked env file (st_nlink > 1).
        for bad_kind in ('gwdir_0755', 'hardlink_env'):
            with self.subTest(bad_kind=bad_kind):
                b_state = self.base / f'n3-{bad_kind}-state'
                b_gw = b_state / 'secrets' / 'alpha'
                b_gw.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(b_gw, mode='storage-only', address='127.0.0.1:15433')
                b_live = b_gw / 'deploy-local.compose.yml'
                b_live.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                b_live.chmod(0o600)
                b_tmp = self.base / f'n3-{bad_kind}-tmp'
                b_tmp.mkdir(mode=0o700)
                (b_tmp / 'bin').mkdir(mode=0o700)
                if bad_kind == 'gwdir_0755':
                    bad_hook = 'chmod 0755 "$GATEWAY_DIR"\n'
                    restore_cmd = 'if dl07_restore_publication; then exit 99; fi\n'
                else:
                    bad_hook = f'ln "$GATEWAY_DIR/postgres.env" "{b_state}/hardlink.env"\n'
                    restore_cmd = 'if dl07_restore_publication --verify-only; then exit 99; fi\n'
                b_extra = (
                    'make_tmp\n'
                    'dl07_backup_publication\n'
                    + bad_hook +
                    restore_cmd
                )
                proc_bad = subprocess.run(['bash', '-c', self._bundle_apply_env(b_tmp, b_state, b_gw, b_live, extra=b_extra)], capture_output=True, text=True)
                self.assertEqual(proc_bad.returncode, 0, proc_bad.stdout + proc_bad.stderr)
                self.assertIn('private recovery backup preserved at:', proc_bad.stderr)
                self.assertEqual(len(list(b_state.glob('.dl07-recovery.*'))), 1)
                if bad_kind == 'gwdir_0755':
                    b_gw.chmod(0o700)

        # N3: Out-of-protocol same-bytes replacement (dev/ino mismatch) and non-regular/foreign-uid owner file.
        oop_state = self.base / 'n3-oop-state'
        oop_gw = oop_state / 'secrets' / 'alpha'
        oop_gw.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(oop_gw, mode='storage-only', address='127.0.0.1:15433')
        oop_live = oop_gw / 'deploy-local.compose.yml'
        oop_live.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        oop_live.chmod(0o600)
        oop_fc = oop_state / 'linux-storage-only-compose.yml'
        oop_fc.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
        oop_tmp = self.base / 'n3-oop-tmp'
        oop_tmp.mkdir(mode=0o700)
        (oop_tmp / 'config.json').write_text('{}', encoding='utf-8')
        (oop_tmp / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        oop_dl = oop_tmp / 'alpha-dl.yml'
        oop_dl.write_text('services:\n  shared-v2: {}\n', encoding='utf-8')
        (oop_tmp / 'bin').mkdir(mode=0o700)
        (oop_tmp / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (oop_tmp / 'bin' / 'docker').chmod(0o700)
        oop_hooks = (
            'DOWNLOADED_COMPOSE=1\n'
            f'FINAL_COMPOSE_FILE="{oop_fc}"\n'
            f'COMPOSE_FILE="{oop_dl}"\n'
            'MODE="storage"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'mv() {\n'
            '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
            '  if [[ "$last" == */scope-labels.yml ]]; then\n'
            f'    cp "{oop_dl}" "{oop_fc}.ext" && command mv -f "{oop_fc}.ext" "{oop_fc}"\n'
            '    return 1\n'
            '  fi\n'
            '  command mv "$@"\n'
            '}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        proc_oop = subprocess.run(['bash', '-c', self._bundle_apply_env(oop_tmp, oop_state, oop_gw, oop_live, extra=oop_hooks)], capture_output=True, text=True)
        self.assertNotEqual(proc_oop.returncode, 0)
        # dev/ino changed via external atomic replace: shared-v2 must NOT be reverted to prior-base.
        self.assertEqual(oop_fc.read_text(encoding='utf-8'), 'services:\n  shared-v2: {}\n')

        # Non-regular (symlink) and foreign-uid owner file must fail closed.
        for bad_owner in ('symlink', 'foreign_uid'):
            with self.subTest(bad_owner=bad_owner):
                ow_state = self.base / f'n3-owner-{bad_kind if False else bad_owner}'
                ow_gw = ow_state / 'secrets' / 'alpha'
                ow_gw.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(ow_gw, mode='storage-only', address='127.0.0.1:15433')
                ow_live = ow_gw / 'deploy-local.compose.yml'
                ow_live.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                ow_live.chmod(0o600)
                ow_fc = ow_state / 'linux-storage-only-compose.yml'
                ow_tmp = self.base / f'n3-owner-tmp-{bad_owner}'
                ow_tmp.mkdir(mode=0o700)
                ow_dl = ow_tmp / 'dl.yml'
                ow_dl.write_text('services:\n  x: {}\n', encoding='utf-8')
                (ow_tmp / 'bin').mkdir(mode=0o700)
                owner_file = ow_state / '.dl07-final-compose.owner'
                if bad_owner == 'symlink':
                    real_target = ow_state / 'owner-target'
                    real_target.write_text('{"seq": 0}\n', encoding='utf-8')
                    owner_file.symlink_to(real_target)
                    py_wrap = ''
                else:
                    ow_canon = os.path.join(os.path.realpath(str(ow_state)), ow_fc.name)
                    owner_file.write_text(json.dumps({'version': 2, 'entries': {ow_canon: {'seq': 1, 'owner': 'x'}}}) + '\n', encoding='utf-8')
                    owner_file.chmod(0o600)
                    py_wrap = (
                        'python3() {\n'
                        '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *".dl07-final-compose.owner"* ]]; then\n'
                        '    local code="$4"; shift 4\n'
                        '    command python3 -I -B -c \'\n'
                        'import os, sys\n'
                        '_code = sys.argv.pop(1)\n'
                        '_orig_lstat = os.lstat\n'
                        'def _fake_lstat(p, *a, **kw):\n'
                        '    st = _orig_lstat(p, *a, **kw)\n'
                        '    if os.fspath(p).endswith(".dl07-final-compose.owner"):\n'
                        '        class _W:\n'
                        '            def __getattr__(self, k): return getattr(st, k)\n'
                        '            @property\n'
                        '            def st_uid(self): return st.st_uid + 1\n'
                        '        return _W()\n'
                        '    return st\n'
                        'os.lstat = _fake_lstat\n'
                        'exec(compile(_code, "<ow>", "exec"))\n'
                        '\' "$code" "$@"\n'
                        '    return $?\n'
                        '  fi\n'
                        '  command python3 "$@"\n'
                        '}\n'
                    )
                ow_extra = (
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{ow_fc}"\n'
                    f'COMPOSE_FILE="{ow_dl}"\n'
                    'make_tmp\n'
                    + py_wrap +
                    'if dl07_backup_publication; then exit 99; fi\n'
                )
                proc_ow = subprocess.run(['bash', '-c', self._bundle_apply_env(ow_tmp, ow_state, ow_gw, ow_live, extra=ow_extra)], capture_output=True, text=True)
                self.assertEqual(proc_ow.returncode, 0, proc_ow.stdout + proc_ow.stderr)

    def test_dl07_restore_handles_exit_code_2_concurrent_fc_replacement_cleanly(self):
        state_dir = self.base / 'fc-rc2-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        final_compose = state_dir / 'linux-storage-only-compose.yml'
        final_compose.write_text('services:\n  prior-base: {}\n', encoding='utf-8')

        tmp_dir = self.base / 'fc-rc2-tmp'
        tmp_dir.mkdir(mode=0o700)
        dl_src = tmp_dir / 'alpha-dl.yml'
        dl_src.write_text('services:\n  alpha-written: {}\n', encoding='utf-8')
        (tmp_dir / 'bin').mkdir(mode=0o700)
        # Check ownership passes, then beta updates owner/file before _dl07_apply_restore_plan acquires the lock (rc=2).
        extra = (
            'DOWNLOADED_COMPOSE=1\n'
            f'FINAL_COMPOSE_FILE="{final_compose}"\n'
            f'COMPOSE_FILE="{dl_src}"\n'
            'make_tmp\n'
            'dl07_backup_publication\n'
            f'cp "{dl_src}" "{final_compose}"\n'
            'DL07_TX_TOKEN="tok-alpha"\n'
            'DL07_FINAL_COMPOSE_TOUCHED=1\n'
            'DL07_FINAL_COMPOSE_WRITTEN_SEQ=1\n'
            'python3 -I -B -c \'\n'
            'import hashlib, json, os, sys\n'
            'fc, owner_p = sys.argv[1:3]\n'
            'data = open(fc, "rb").read()\n'
            'st = os.lstat(fc)\n'
            'sha = hashlib.sha256(data).hexdigest()\n'
            'canon = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(fc))), os.path.basename(os.path.abspath(fc)))\n'
            'open(owner_p, "w").write(json.dumps({"version": 2, "entries": {canon: {"seq": 1, "owner": "tok-alpha", "pending": False, "sha256": sha, "size": len(data), "dev": st.st_dev, "ino": st.st_ino}}}))\n'
            'print(f"{sha} {len(data)}")\n'
            f'\' "{final_compose}" "{state_dir}/.dl07-final-compose.owner" > "$TMP_DIR/fc.info"\n'
            'read -r DL07_FINAL_COMPOSE_WRITTEN_SHA DL07_FINAL_COMPOSE_WRITTEN_SZ < "$TMP_DIR/fc.info"\n'
            'printf "POSTGRES_PASSWORD=mutated\\n" > "$GATEWAY_DIR/postgres.env"\n'
            '_orig_apply=$(declare -f _dl07_apply_restore_plan)\n'
            '_dl07_apply_restore_plan() {\n'
            f'  printf "services:\\n  beta-won-race: {{}}\\n" > "{final_compose}"\n'
            '  python3 -I -B -c \'import json, os, sys; fc, op = sys.argv[1:3]; canon = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(fc))), os.path.basename(os.path.abspath(fc))); open(op, "w").write(json.dumps({"version": 2, "entries": {canon: {"seq": 2, "owner": "tok-beta", "pending": False}}}))\' '
            f'"{final_compose}" "{state_dir}/.dl07-final-compose.owner"\n'
            '  eval "${_orig_apply/_dl07_apply_restore_plan/_dl07_apply_restore_plan_real}"\n'
            '  _dl07_apply_restore_plan_real "$@"\n'
            '}\n'
            'dl07_restore_publication\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('Rollback incomplete', proc.stderr)
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
        self.assertEqual(final_compose.read_text(encoding='utf-8'), 'services:\n  beta-won-race: {}\n')
        self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])

    def test_dl07_dot_and_escape_secrets_dir_refuse_without_chmod(self):
        parent = self.base / 'dot-owned-parent'
        parent.mkdir(mode=0o755)
        child_cwd = parent / 'dot-child-cwd'
        child_cwd.mkdir(mode=0o755)
        os.chmod(parent, 0o755)
        os.chmod(child_cwd, 0o755)

        deploy_root = self.base / 'dot-deploy-root'
        env_dot = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.home),
            'TMPDIR': str(self.base),
            'MEGA2_DEPLOY_DIR': str(deploy_root),
        }
        sec_file = self.base / 'dot-sec-file'
        sm.atomic_write(sec_file, 'canary-dot-path')
        for bad_override in ('.', str(self.base / 'unrelated-dir'), str(deploy_root / 'secrets' / 'other-proj')):
            with self.subTest(bad_override=bad_override):
                proc = subprocess.run(
                    [
                        str(SCRIPT.resolve()),
                        '--set', f'paths.secrets_dir={bad_override}',
                        '--secret-file', f'test.password={sec_file}',
                        '--print-config',
                    ],
                    cwd=str(child_cwd),
                    env=env_dot,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('UNSAFE_PATH', proc.stderr)
                self.assertFalse(deploy_root.exists())
                self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

        old_cwd = os.getcwd()
        try:
            os.chdir(child_cwd)
            with self.assertRaises(options_schema.ConfigError) as ctx:
                options_schema._ensure_private_project_dir('.', environ=env_dot)
            self.assertEqual(ctx.exception.code, 'UNSAFE_PATH')
        finally:
            os.chdir(old_cwd)
        self.assertEqual(stat.S_IMODE(child_cwd.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

    def test_dl07_secret_fd_print_config_creates_project_dir_and_dry_run_writes_nothing(self):
        deploy_root = self.base / 'fd-deploy-live'
        custom_root = self.base / 'fd-deploy-custom'
        dry_root = self.base / 'fd-deploy-dry'
        base_env = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.home),
            'TMPDIR': str(self.base),
            'MEGA2_DEPLOY_DIR': str(deploy_root),
        }

        def _run_with_fd3(args, proc_env):
            fd_file = tempfile.TemporaryFile(mode='w+b')
            try:
                fd_file.write(b'canary-fd-secret-value')
                fd_file.flush()
                fd_file.seek(0)
                src_fd = fd_file.fileno()
                run_args = [f'test.password={src_fd}' if a == 'test.password=3' else a for a in args]
                return subprocess.run(
                    run_args,
                    env=proc_env,
                    pass_fds=(src_fd,),
                    capture_output=True,
                    text=True,
                )
            finally:
                fd_file.close()

        proc_fd = _run_with_fd3(
            [str(SCRIPT), '--mode=storage-only', '--secret-fd', 'test.password=3', '--print-config'],
            base_env,
        )
        self.assertEqual(proc_fd.returncode, 0, proc_fd.stderr)
        self.assertNotIn('canary-fd-secret-value', proc_fd.stdout + proc_fd.stderr)
        doc_fd = json.loads(proc_fd.stdout)
        self.assertEqual(doc_fd['provenance']['test.password'], 'secret-fd')
        self.assertEqual(doc_fd['values']['test.password'], '<redacted>')
        pdir = Path(doc_fd['paths']['project_dir']).resolve()
        self.assertEqual(pdir, (deploy_root / 'secrets' / 'mega2').resolve())
        self.assertTrue(pdir.is_dir())
        self.assertEqual(stat.S_IMODE(pdir.stat().st_mode), 0o700)

        proc_custom = _run_with_fd3(
            [
                str(SCRIPT),
                '--mode=storage-only',
                '--set', f'deployment.deploy_dir={custom_root}',
                '--set', 'deployment.project_name=alpha',
                '--secret-fd', 'test.password=3',
                '--print-config',
            ],
            base_env,
        )
        self.assertEqual(proc_custom.returncode, 0, proc_custom.stderr)
        doc_custom = json.loads(proc_custom.stdout)
        self.assertEqual(doc_custom['provenance']['test.password'], 'secret-fd')
        custom_pdir = Path(doc_custom['paths']['project_dir']).resolve()
        self.assertEqual(custom_pdir, (custom_root / 'secrets' / 'alpha').resolve())
        self.assertTrue(custom_pdir.is_dir())
        self.assertEqual(stat.S_IMODE(custom_pdir.stat().st_mode), 0o700)

        proc_dry = _run_with_fd3(
            [str(SCRIPT), '--non-interactive', '--dry-run', '--mode=storage-only', '--secret-fd', 'test.password=3', '--print-config'],
            dict(base_env, MEGA2_DEPLOY_DIR=str(dry_root)),
        )
        self.assertEqual(proc_dry.returncode, 0, proc_dry.stderr)
        self.assertEqual(list(dry_root.rglob('*')), [])

    def test_dl07_restore_grep_error_preserves_prior_release_and_inventory_write_failure_aborts_backup(self):
        state_dir = self.base / 'grep-err-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        existing_gw = gw_dir / 'gateway-keep'
        existing_gw.mkdir(mode=0o700)
        (existing_gw / 'marker.txt').write_text('keep-release\n', encoding='utf-8')
        app.issue_certificate(gw_dir, existing_gw, '192.0.2.24', 'workspace.mega2.internal')

        tmp_dir = self.base / 'grep-err-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        eff_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 29000, 'target': 9000}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'entrypoint': ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2', 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret', 'MEGA_LFS__SSH__PORT': '2222'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 9000, 'target': 8000}]},
            }
        })
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{eff_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            '  exit 1\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        real_grep = shutil.which('grep') or '/usr/bin/grep'
        (bin_dir / 'grep').write_text(
            '#!/usr/bin/env bash\n'
            'last="${@: -1}"\n'
            'if [[ "$last" == */gw-releases ]]; then\n'
            '  exit 2\n'
            'fi\n'
            f'exec "{real_grep}" "$@"\n',
            encoding='utf-8',
        )
        (bin_dir / 'grep').chmod(0o700)

        hooks = (
            'ACCESS="external"\n'
            'MODE="storage"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'dlwb_prepare_override() { DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf "services: {}\\n" > "$DLWB_OVERRIDE_FILE"; }\n'
            'dl06_stamp_scope_labels() { :; }\n'
            'dl06_verify_final_labels() { :; }\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Rollback incomplete', proc.stderr)
        self.assertIn('Invalid private Compose file', proc.stderr)
        self.assertTrue((existing_gw / 'marker.txt').is_file())
        self.assertEqual((existing_gw / 'marker.txt').read_text(encoding='utf-8'), 'keep-release\n')
        rec_dirs = list(state_dir.glob('.dl07-recovery.*'))
        self.assertEqual(len(rec_dirs), 1)
        self.assertTrue((rec_dirs[0] / 'gw-releases').is_file())

        # Inventory write failure in dl07_backup_publication must abort and refuse to arm rollback.
        inv_tmp = self.base / 'inv-write-fail-tmp'
        inv_tmp.mkdir(mode=0o700)
        inv_script = self._bundle_apply_env(
            inv_tmp,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'DL07_PUBLICATION_BACKED_UP=0\n'
                'printf() {\n'
                '  if [[ "${1:-}" == "%s\\n" && "${2:-}" == "gateway-keep" ]]; then\n'
                '    return 1\n'
                '  fi\n'
                '  builtin printf "$@"\n'
                '}\n'
                'if dl07_backup_publication; then\n'
                '  echo "UNEXPECTED_BACKUP_OK"\n'
                '  exit 9\n'
                'fi\n'
                'echo "BACKED_UP=${DL07_PUBLICATION_BACKED_UP}"\n'
            ),
        )
        proc_inv = subprocess.run(['bash', '-c', inv_script], capture_output=True, text=True)
        self.assertEqual(proc_inv.returncode, 0, proc_inv.stdout + proc_inv.stderr)
        self.assertIn('BACKED_UP=0', proc_inv.stdout)
        self.assertNotIn('UNEXPECTED_BACKUP_OK', proc_inv.stdout)

    def test_dl07_pre_wipe_dl06_die_code_surfaces_message_when_restore_fails(self):
        state_dir = self.base / 'prewipe-die-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / 'prewipe-die-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        eff_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 29000, 'target': 9000}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'entrypoint': ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2', 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret', 'MEGA_LFS__SSH__PORT': '2222'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 9000, 'target': 8000}]},
            }
        })
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{eff_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        hooks = (
            'ACCESS="external"\n'
            'MODE="storage"\n'
            'VOLUME_ACTION="wipe"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'dlwb_prepare_override() { printf "forced dlwb err\\n" >&2; return 42; }\n'
            'dl07_restore_publication() { printf "Rollback incomplete; forced failure\\n" >&2; return 1; }\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        # Incomplete rollback takes precedence over the original render status.
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn('forced dlwb err', proc.stderr)
        self.assertIn('Rollback incomplete; forced failure', proc.stderr)
        self.assertIn('Could not render the ports and images override', proc.stderr)

    def test_dl07_commit_staged_refuses_truncated_or_incomplete_stage_file(self):
        # 1. Fresh install: truncating stage_dir/postgres.env to 0 bytes after stage_candidate must refuse cleanly.
        gw_fresh = self.base / 'commit-trunc-fresh' / 'secrets' / 'alpha'
        pg_bind = self.base / 'commit-trunc-bind'
        pg_bind.mkdir(mode=0o700)
        stage_fresh = self.base / 'commit-trunc-stage-fresh'
        src_json = self.base / 'commit-trunc-final.json'
        src_json.write_text(
            json.dumps({
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    'mega2': {'image': 'genedna/mega2:latest'},
                }
            }),
            encoding='utf-8',
        )
        cand_fresh = self.base / 'cand-trunc-fresh.yml'
        args_fresh = [
            str(gw_fresh),
            'storage-only',
            '127.0.0.1:15433',
            'create',
            str(pg_bind),
            '',
            str(src_json),
            str(cand_fresh),
            str(stage_fresh),
        ]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate(args_fresh)
        (stage_fresh / 'postgres.env').write_bytes(b'')
        (stage_fresh / 'postgres.env').chmod(0o600)
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaises(sm.Refusal) as ctx_fresh:
                sm.commit_staged(args_fresh)
        self.assertEqual(ctx_fresh.exception.code, 'INVALID_SERVICE_ENV')
        self.assertFalse(gw_fresh.exists())

        # 2. Existing saved credentials (megaui, both keep & wipe): reject truncated file, missing key, or bad DSN.
        megaui_json = self.base / 'commit-trunc-megaui.json'
        megaui_json.write_text(
            json.dumps({
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    'mega2': {'image': 'genedna/mega2:latest'},
                    'megaui-next': {'image': 'genedna/megaui:latest'},
                    'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                    'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                }
            }),
            encoding='utf-8',
        )
        for action in ('keep', 'wipe'):
            gw_live = self.base / f'commit-trunc-{action}' / 'secrets' / 'alpha'
            gw_live.mkdir(parents=True, mode=0o700)
            sm.ensure_project_secrets(gw_live, mode='megaui', address='127.0.0.1:15433')
            snapshot = {p.name: p.read_bytes() for p in sorted(gw_live.glob('*.env'))}
            for fault in ('truncate_pg', 'missing_collab_key', 'bad_dbinit_dsn'):
                with self.subTest(action=action, fault=fault):
                    stage_dir = self.base / f'commit-stage-{action}-{fault}'
                    cand_yml = self.base / f'cand-{action}-{fault}.yml'
                    args_case = [
                        str(gw_live),
                        'megaui',
                        '127.0.0.1:15433',
                        action,
                        '',
                        '',
                        str(megaui_json),
                        str(cand_yml),
                        str(stage_dir),
                    ]
                    with patch.object(sm, 'inspect_volumes', return_value=False):
                        sm.stage_candidate(args_case)
                    if fault == 'truncate_pg':
                        target_env = stage_dir / 'postgres.env'
                        target_env.write_bytes(b'')
                        target_env.chmod(0o600)
                    elif fault == 'missing_collab_key':
                        target_env = stage_dir / 'megaui-collab.env'
                        target_env.write_text('OTHER_KEY=unused\n', encoding='utf-8')
                        target_env.chmod(0o600)
                    else:
                        target_env = stage_dir / 'website-db-init.env'
                        target_env.write_text(
                            'DATABASE_URL=postgres://mega2:wrong@127.0.0.1:15433/megaui\n'
                            'DATABASE_ADMIN_URL=postgres://mega2:wrong@127.0.0.1:15433/postgres\n',
                            encoding='utf-8',
                        )
                        target_env.chmod(0o600)
                    with patch.object(sm, 'inspect_volumes', return_value=False):
                        with self.assertRaises(sm.Refusal) as ctx_fault:
                            sm.commit_staged(args_case)
                    self.assertIn(ctx_fault.exception.code, ('INVALID_SERVICE_ENV', 'CREDENTIAL_CONFLICT'))
                    self.assertEqual({p.name: p.read_bytes() for p in sorted(gw_live.glob('*.env'))}, snapshot)

    def test_dl07_recovery_copy_scandir_eio_fails_and_preserves_original_backup(self):
        state_dir = self.base / 'scandir-eio-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
        sm.write_model(
            gw_dir,
            {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}},
            env,
            {},
        )
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_web = (gw_dir / 'megaui-next.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'scandir-eio-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'new-smtp-published'}},
            }
        })
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        hooks = (
            'MODE="megaui"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'mv() {\n'
            '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
            '  if [[ "$*" == */.m2w.* && "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
            '  command mv "$@"\n'
            '}\n'
            'cp() {\n'
            '  if [[ "$*" == *"dl07-pub-bak/env/megaui-next.env"* ]]; then return 1; fi\n'
            '  command cp "$@"\n'
            '}\n'
            'python3() {\n'
            '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *"os.walk"* ]]; then\n'
            '    local code="$4"\n'
            '    shift 4\n'
            '    command python3 -I -B -c \'\n'
            'import errno, os, sys\n'
            '_code = sys.argv.pop(1)\n'
            '_orig_scandir = os.scandir\n'
            'def _eio_scandir(path="."):\n'
            '    if os.fspath(path).endswith("/env"):\n'
            '        raise OSError(errno.EIO, "Input/output error", os.fspath(path))\n'
            '    return _orig_scandir(path)\n'
            'os.scandir = _eio_scandir\n'
            'exec(compile(_code, "<recovery>", "exec"))\n'
            '\' "$code" "$@"\n'
            '    return $?\n'
            '  fi\n'
            '  command python3 "$@"\n'
            '}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn('private recovery backup preserved at:', proc.stderr)
        self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])
        m = re.search(r'Rollback incomplete; recovery backup remains at: (\S+)', proc.stderr)
        self.assertIsNotNone(m, proc.stderr)
        bak_path = Path(m.group(1))
        self.assertTrue(bak_path.is_dir(), proc.stderr)
        self.assertEqual(stat.S_IMODE(bak_path.stat().st_mode), 0o700)
        bak_web = bak_path / 'env' / 'megaui-next.env'
        self.assertTrue(bak_web.is_file())
        self.assertEqual(stat.S_IMODE(bak_web.stat().st_mode), 0o600)
        self.assertEqual(bak_web.read_text(encoding='utf-8'), prior_web)
        self.assertTrue((bak_path / 'manifest').is_file())

    def test_dl07_recovery_copy_same_size_corruption_fails_and_preserves_original_backup(self):
        state_dir = self.base / 'copy-corrupt-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='megaui', address='127.0.0.1:15433')
        sm.write_model(
            gw_dir,
            {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'prior-smtp'}}}},
            env,
            {},
        )
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()

        tmp_dir = self.base / 'copy-corrupt-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'new-smtp-published'}},
            }
        })
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        hooks = (
            'MODE="megaui"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'run_py() { return 0; }\n'
            'mv() {\n'
            '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
            '  if [[ "$*" == */.m2w.* && "$last" == */deploy-local.compose.yml ]]; then return 1; fi\n'
            '  command mv "$@"\n'
            '}\n'
            'cp() {\n'
            '  if [[ "$*" == *"dl07-pub-bak/env/megaui-next.env"* ]]; then return 1; fi\n'
            '  command cp "$@"\n'
            '}\n'
            'python3() {\n'
            '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *"os.walk"* ]]; then\n'
            '    local code="$4"\n'
            '    shift 4\n'
            '    command python3 -I -B -c \'\n'
            'import os, shutil, sys\n'
            '_code = sys.argv.pop(1)\n'
            '_orig_copy2 = shutil.copy2\n'
            'def _corrupt_copy2(src, dst, *a, **kw):\n'
            '    res = _orig_copy2(src, dst, *a, **kw)\n'
            '    if os.fspath(dst).endswith("/env/postgres.env"):\n'
            '        data = bytearray(open(dst, "rb").read())\n'
            '        data[-2] = ord("X") if data[-2] != ord("X") else ord("Y")\n'
            '        with open(dst, "wb") as fh:\n'
            '            fh.write(bytes(data))\n'
            '    return res\n'
            'shutil.copy2 = _corrupt_copy2\n'
            'exec(compile(_code, "<recovery>", "exec"))\n'
            '\' "$code" "$@"\n'
            '    return $?\n'
            '  fi\n'
            '  command python3 "$@"\n'
            '}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn('private recovery backup preserved at:', proc.stderr)
        self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])
        m = re.search(r'Rollback incomplete; recovery backup remains at: (\S+)', proc.stderr)
        self.assertIsNotNone(m, proc.stderr)
        bak_path = Path(m.group(1))
        self.assertTrue(bak_path.is_dir(), proc.stderr)
        self.assertEqual(stat.S_IMODE(bak_path.stat().st_mode), 0o700)
        bak_pg = bak_path / 'env' / 'postgres.env'
        self.assertTrue(bak_pg.is_file())
        self.assertEqual(stat.S_IMODE(bak_pg.stat().st_mode), 0o600)
        self.assertEqual(bak_pg.read_bytes(), prior_pg_bytes)

    def test_dl07_ensure_project_secrets_wipe_refuses_retained_bind_before_rotation(self):
        saved_env = sm.ensure_project_secrets(self.root, mode='storage-only')
        old_pw = saved_env['postgres']['POSTGRES_PASSWORD']
        old_s3 = saved_env['rustfs']['RUSTFS_SECRET_KEY']
        pgdata = self.base / 'pgdata-retained-wipe'
        pgdata.mkdir(mode=0o700)
        (pgdata / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        rustfs_bind = self.base / 'rustfs-retained-wipe'
        rustfs_bind.mkdir(mode=0o700)
        (rustfs_bind / 'bucket-marker').write_text('data\n', encoding='utf-8')
        for kw in ({'pgdata': pgdata}, {'rustfs': rustfs_bind}):
            with self.subTest(kw=kw), self.assertRaises(sm.Refusal) as ctx:
                sm.ensure_project_secrets(self.root, mode='storage-only', wipe=True, **kw)
            self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')
            self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], old_pw)
            self.assertEqual(sm.read_env(self.root / 'rustfs.env')['RUSTFS_SECRET_KEY'], old_s3)

    def test_dl07_managed_root_refuses_explicit_secret_rotation(self):
        saved_env = sm.ensure_project_secrets(self.root, mode='storage-only')
        old_pg = (self.root / 'postgres.env').read_bytes()
        old_s3 = (self.root / 'rustfs.env').read_bytes()
        for key, bad_val in ((sm.PG, 'other-pg-pass'), (sm.S3, 'other-s3-key'), (sm.ACCESS, 'other-access-key')):
            with self.subTest(key=key), self.assertRaises(sm.Refusal) as ctx:
                sm.ensure_project_secrets(self.root, mode='storage-only', explicit_secrets={key: bad_val})
            self.assertEqual(ctx.exception.code, 'ROTATION_REQUIRED')
            self.assertEqual((self.root / 'postgres.env').read_bytes(), old_pg)
            self.assertEqual((self.root / 'rustfs.env').read_bytes(), old_s3)
            self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], saved_env['postgres']['POSTGRES_PASSWORD'])

    def _assert_restore_backup_fault_preserves_live(self, fault):
        state_dir = self.base / f'bak-fault-{fault}-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        prior_rustfs_bytes = (gw_dir / 'rustfs.env').read_bytes()
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / f'bak-fault-{fault}-tmp'
        tmp_dir.mkdir(mode=0o700)
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        if fault == 'missing_backup':
            fault_cmd = 'rm -f "$DL07_BACKUP_DIR/env/postgres.env"\n'
        elif fault == 'offline_dir':
            fault_cmd = 'mv "$DL07_BACKUP_DIR" "$DL07_BACKUP_DIR.offline"\n'
        elif fault == 'same_size_corrupt':
            fault_cmd = (
                'python3 -I -B -c \'import pathlib, sys\n'
                'p = pathlib.Path(sys.argv[1])\n'
                'data = bytearray(p.read_bytes())\n'
                'data[-2] = ord("X") if data[-2] != ord("X") else ord("Y")\n'
                'p.write_bytes(bytes(data))\' "$DL07_BACKUP_DIR/env/postgres.env"\n'
            )
        else:
            fault_cmd = ': > "$DL07_BACKUP_DIR/env/postgres.env"\n'
        extra = (
            'dl07_backup_publication\n'
            f'{fault_cmd}'
            'printf "BETTER_AUTH_SECRET=newly_added\\n" > "$GATEWAY_DIR/megaui-next.env"\n'
            'chmod 600 "$GATEWAY_DIR/megaui-next.env"\n'
            'printf "RUSTFS_SECRET_KEY=mutated\\n" > "$GATEWAY_DIR/rustfs.env"\n'
            'chmod 600 "$GATEWAY_DIR/rustfs.env"\n'
            'if dl07_restore_publication; then\n'
            '  echo "UNEXPECTED_RESTORE_OK"\n'
            '  exit 9\n'
            'fi\n'
            'test -f "$GATEWAY_DIR/postgres.env"\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('UNEXPECTED_RESTORE_OK', proc.stdout)
        self.assertIn('Rollback incomplete', proc.stderr)
        self.assertTrue((gw_dir / 'postgres.env').is_file())
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
        self.assertEqual(
            sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'],
            env['postgres']['POSTGRES_PASSWORD'],
        )
        if fault == 'offline_dir':
            self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])
            return
        self.assertEqual((gw_dir / 'rustfs.env').read_bytes(), prior_rustfs_bytes)
        self.assertFalse((gw_dir / 'megaui-next.env').exists())
        rec_dirs = list(state_dir.glob('.dl07-recovery.*'))
        self.assertEqual(len(rec_dirs), 1, proc.stderr)
        self.assertTrue((rec_dirs[0] / 'env-manifest').is_file())
        self.assertTrue((rec_dirs[0] / 'manifest').is_file())
        self.assertTrue((rec_dirs[0] / 'inventory.sha256').is_file())

    def test_dl07_restore_missing_backup_entry_preserves_live_original(self):
        self._assert_restore_backup_fault_preserves_live('missing_backup')

    def test_dl07_restore_offline_backup_dir_fails_and_propagates_post_wipe_error(self):
        self._assert_restore_backup_fault_preserves_live('offline_dir')

        state_dir = self.base / 'offline-postwipe-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        tmp_dir = self.base / 'offline-postwipe-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'bin').mkdir(mode=0o700)

        unarmed_script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'DL07_BACKUP_ARMED=0\n'
                'DL07_PUBLICATION_BACKED_UP=0\n'
                'dl07_restore_publication\n'
            ),
        )
        proc_unarmed = subprocess.run(['bash', '-c', unarmed_script], capture_output=True, text=True)
        self.assertEqual(proc_unarmed.returncode, 0, proc_unarmed.stdout + proc_unarmed.stderr)

        post_wipe_script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'dl07_backup_publication\n'
                'test "$DL07_BACKUP_ARMED" = 1\n'
                'mv "$DL07_BACKUP_DIR" "$DL07_BACKUP_DIR.offline"\n'
                'dl07_die_pub 1 '
                '"pre-zh" "pre-en" '
                '"在清空数据卷之后，凭据原子发布失败；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" '
                '"Credential publication failed after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."\n'
            ),
        )
        proc_post = subprocess.run(['bash', '-c', post_wipe_script], capture_output=True, text=True)
        self.assertNotEqual(proc_post.returncode, 0)
        self.assertIn('Rollback incomplete', proc_post.stderr)
        self.assertIn('Publication rollback was incomplete', proc_post.stderr)
        self.assertIn('after wiping volumes', proc_post.stderr)
        self.assertNotIn('local config files were rolled back', proc_post.stderr)

    def test_dl07_restore_truncated_backup_entry_preserves_live_original(self):
        self._assert_restore_backup_fault_preserves_live('truncated_backup')

    def test_dl07_restore_same_size_corrupted_backup_entry_preserves_live_original(self):
        self._assert_restore_backup_fault_preserves_live('same_size_corrupt')

    def _assert_restore_truncated_inventory_refuses_before_mutation(self, kind):
        state_dir = self.base / f'inv-trunc-{kind}-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        gw_keep = gw_dir / 'gateway-keep'
        gw_keep.mkdir(mode=0o700)
        (gw_keep / 'marker').write_text('keep-release\n', encoding='utf-8')
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / f'inv-trunc-{kind}-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'bin').mkdir(mode=0o700)
        if kind == 'env_manifest_head1':
            fault_cmd = (
                'head -n 1 "$DL07_BACKUP_DIR/env-manifest" > "$DL07_BACKUP_DIR/short"\n'
                'mv "$DL07_BACKUP_DIR/short" "$DL07_BACKUP_DIR/env-manifest"\n'
            )
        elif kind == 'gw_releases_zero':
            fault_cmd = ': > "$DL07_BACKUP_DIR/gw-releases"\n'
        elif kind == 'gw_releases_recomputed_inv':
            fault_cmd = (
                ': > "$DL07_BACKUP_DIR/gw-releases"\n'
                'python3 -I -B -c \'import hashlib, pathlib, sys\n'
                'bak = pathlib.Path(sys.argv[1])\n'
                'gw = (bak / "gw-releases").read_bytes()\n'
                'gw_sha = hashlib.sha256(gw).hexdigest()\n'
                'lines = (bak / "inventory.sha256").read_text(encoding="utf-8").splitlines()\n'
                'out = [ln if not ln.startswith("gw-releases ") else f"gw-releases {gw_sha} {len(gw)} 0" for ln in lines]\n'
                '(bak / "inventory.sha256").write_text("\\n".join(out) + "\\n", encoding="utf-8")\n'
                '\' "$DL07_BACKUP_DIR"\n'
            )
        else:
            fault_cmd = (
                'head -n 1 "$DL07_BACKUP_DIR/manifest" > "$DL07_BACKUP_DIR/short"\n'
                'mv "$DL07_BACKUP_DIR/short" "$DL07_BACKUP_DIR/manifest"\n'
            )
        extra = (
            'dl07_backup_publication\n'
            f'{fault_cmd}'
            'printf "POSTGRES_PASSWORD=changed\\n" > "$GATEWAY_DIR/postgres.env"\n'
            'chmod 600 "$GATEWAY_DIR/postgres.env"\n'
            'printf "MEGA_DATABASE__DB_URL=changed\\n" > "$GATEWAY_DIR/mega2.env"\n'
            'chmod 600 "$GATEWAY_DIR/mega2.env"\n'
            'if dl07_restore_publication; then\n'
            '  echo "UNEXPECTED_RESTORE_OK"\n'
            '  exit 9\n'
            'fi\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('UNEXPECTED_RESTORE_OK', proc.stdout)
        self.assertIn('Rollback incomplete', proc.stderr)
        self.assertTrue((gw_keep / 'marker').is_file())
        self.assertEqual((gw_keep / 'marker').read_text(encoding='utf-8'), 'keep-release\n')
        self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), 'POSTGRES_PASSWORD=changed\n')
        self.assertEqual((gw_dir / 'mega2.env').read_text(encoding='utf-8'), 'MEGA_DATABASE__DB_URL=changed\n')
        rec_dirs = list(state_dir.glob('.dl07-recovery.*'))
        self.assertEqual(len(rec_dirs), 1, proc.stderr)
        self.assertEqual((rec_dirs[0] / 'env' / 'postgres.env').read_bytes(), prior_pg_bytes)
        self.assertEqual(
            sm.read_env(rec_dirs[0] / 'env' / 'postgres.env')['POSTGRES_PASSWORD'],
            env['postgres']['POSTGRES_PASSWORD'],
        )
        self.assertTrue((rec_dirs[0] / 'inventory.sha256').is_file())

    def test_dl07_restore_truncated_env_manifest_refuses_before_mutation(self):
        self._assert_restore_truncated_inventory_refuses_before_mutation('env_manifest_head1')

    def test_dl07_restore_zero_byte_gw_releases_preserves_gateway_dir(self):
        self._assert_restore_truncated_inventory_refuses_before_mutation('gw_releases_zero')

    def test_dl07_restore_truncated_manifest_refuses_before_mutation(self):
        self._assert_restore_truncated_inventory_refuses_before_mutation('manifest_head1')

    def test_dl07_restore_tampered_gw_releases_with_recomputed_inventory_fails(self):
        self._assert_restore_truncated_inventory_refuses_before_mutation('gw_releases_recomputed_inv')

    def test_dl07_backup_publication_rejects_whitespace_env_filename_before_mutation(self):
        state_dir = self.base / 'ws-env-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        prior_pg = (gw_dir / 'postgres.env').read_bytes()
        stray = gw_dir / 'a b.env'
        stray.write_text('STRAY=1\n', encoding='utf-8')
        stray.chmod(0o600)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / 'ws-env-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'bin').mkdir(mode=0o700)
        sec_tmp = self.base / 'ws-env-sectmp'
        sec_tmp.mkdir(mode=0o700)
        script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                f'SECURE_TMP_BASE="{sec_tmp}"\n'
                'DL07_BACKUP_ARMED=0\n'
                'DL07_PUBLICATION_BACKED_UP=0\n'
                'if dl07_backup_publication; then\n'
                '  echo "UNEXPECTED_BACKUP_OK"\n'
                '  exit 9\n'
                'fi\n'
                'echo "ARMED=${DL07_BACKUP_ARMED}"\n'
                'echo "BACKED_UP=${DL07_PUBLICATION_BACKED_UP}"\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('UNEXPECTED_BACKUP_OK', proc.stdout)
        self.assertIn('ARMED=0', proc.stdout)
        self.assertIn('BACKED_UP=0', proc.stdout)
        self.assertEqual(list(sec_tmp.glob('dl07-bak.*')), [])
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg)
        self.assertTrue(stray.is_file())

    def test_dl07_apply_stack_refuses_missing_dlwb_override_file(self):
        state_dir = self.base / 'missing-dlwb-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        tmp_dir = self.base / 'missing-dlwb-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *" up "* || "$*" == *" up" ]]; then echo "DOCKER_UP_CALLED" >&2; exit 8; fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        hooks = (
            'ACCESS="local"\n'
            'MODE="storage"\n'
            'VOLUME_ACTION="keep"\n'
            'make_tmp\n'
            'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
            'TUI_LOG="$TMP_DIR/tui.log"\n'
            'trap cleanup_tmp EXIT\n'
            'dlwb_prepare_override() { DLWB_OVERRIDE_FILE="$TMP_DIR/never-created-dlwb.yml"; return 0; }\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Images and ports override file was not generated', proc.stderr)
        self.assertNotIn('DOCKER_UP_CALLED', proc.stderr)
        self.assertEqual(list(gw_dir.glob('*.env')), [])
        self.assertFalse(live_compose.exists())

    def test_dl07_restore_copy_truncation_and_same_size_corruption_preserve_backup(self):
        for fault in ('truncate_tmp', 'same_size_corrupt_tmp', 'truncate_override_tmp', 'same_size_corrupt_mv_dest'):
            state_dir = self.base / f'rcopy-{fault}-state'
            gw_dir = state_dir / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
            prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
            live_compose = gw_dir / 'deploy-local.compose.yml'
            live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
            live_compose.chmod(0o600)
            dlwb_live = gw_dir / 'dlwb-override.yml'
            prior_dlwb_bytes = b'services:\n  prior_dlwb: {}\n'
            dlwb_live.write_bytes(prior_dlwb_bytes)
            dlwb_live.chmod(0o600)

            tmp_dir = self.base / f'rcopy-{fault}-tmp'
            tmp_dir.mkdir(mode=0o700)
            (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
            (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            bin_dir = tmp_dir / 'bin'
            bin_dir.mkdir(mode=0o700)
            (bin_dir / 'docker').write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                '  printf "POSTGRES_PASSWORD=mutated_before_rollback\\n" > "' + str(gw_dir / 'postgres.env') + '"\n'
                '  chmod 600 "' + str(gw_dir / 'postgres.env') + '"\n'
                '  printf "services:\\n  mutated_dlwb: {}\\n" > "' + str(dlwb_live) + '"\n'
                '  chmod 600 "' + str(dlwb_live) + '"\n'
                '  exit 1\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bin_dir / 'docker').chmod(0o700)

            if fault == 'truncate_tmp':
                hook = (
                    'cp() {\n'
                    '  if [[ "$1" == -p && "$2" == */env/postgres.env && "$3" == */.dl07r.* ]]; then\n'
                    '    : > "$3"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            elif fault == 'same_size_corrupt_tmp':
                hook = (
                    'cp() {\n'
                    '  if [[ "$1" == -p && "$2" == */env/postgres.env && "$3" == */.dl07r.* ]]; then\n'
                    '    command cp "$@" || return $?\n'
                    '    command python3 -I -B -c \'import pathlib, sys\n'
                    'p = pathlib.Path(sys.argv[1])\n'
                    'b = bytearray(p.read_bytes())\n'
                    'b[-2] = ord("X") if b[-2] != ord("X") else ord("Y")\n'
                    'p.write_bytes(bytes(b))\' "$3"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            elif fault == 'truncate_override_tmp':
                hook = (
                    'cp() {\n'
                    '  if [[ "$1" == -p && "$2" == */dlwb-override.yml && "$3" == */.dl07r.* ]]; then\n'
                    '    : > "$3"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            else:
                hook = (
                    'mv() {\n'
                    '  if [[ "$1" == -f && "$2" == */.dl07r.* && "$3" == */postgres.env ]]; then\n'
                    '    command mv "$@" || return $?\n'
                    '    command python3 -I -B -c \'import pathlib, sys\n'
                    'p = pathlib.Path(sys.argv[1])\n'
                    'b = bytearray(p.read_bytes())\n'
                    'b[-2] = ord("X") if b[-2] != ord("X") else ord("Y")\n'
                    'p.write_bytes(bytes(b))\' "$3"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                )

            extra = (
                'make_tmp\n'
                'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                'TUI_LOG="$TMP_DIR/tui.log"\n'
                'trap cleanup_tmp EXIT\n'
                'run_py() { return 0; }\n'
                + hook
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            )
            script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
            proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            with self.subTest(fault=fault):
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Invalid private Compose file', proc.stderr)
                self.assertIn('Rollback incomplete', proc.stderr)
                rec_dirs = list(state_dir.glob('.dl07-recovery.*'))
                self.assertEqual(len(rec_dirs), 1, proc.stderr)
                rec_pg = rec_dirs[0] / 'env' / 'postgres.env'
                self.assertEqual(rec_pg.read_bytes(), prior_pg_bytes)
                self.assertEqual(sm.read_env(rec_pg)['POSTGRES_PASSWORD'], env['postgres']['POSTGRES_PASSWORD'])
                self.assertEqual((rec_dirs[0] / 'dlwb-override.yml').read_bytes(), prior_dlwb_bytes)
                if fault in ('truncate_tmp', 'same_size_corrupt_tmp'):
                    self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), 'POSTGRES_PASSWORD=mutated_before_rollback\n')
                    self.assertEqual(dlwb_live.read_bytes(), prior_dlwb_bytes)
                elif fault == 'truncate_override_tmp':
                    self.assertEqual(dlwb_live.read_bytes(), b'services:\n  mutated_dlwb: {}\n')
                    self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
                else:
                    self.assertNotEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)

    def test_dl07_apply_stack_final_compose_copy_corruption_routes_through_dl07_die_pub(self):
        for mode_fault in ('truncate_m2w', 'same_size_corrupt_m2w', 'truncate_m2w_dl26_override', 'missing_stage_dir'):
            state_dir = self.base / f'm2w-{mode_fault}-state'
            gw_dir = state_dir / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
            prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
            live_compose = gw_dir / 'deploy-local.compose.yml'
            live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
            live_compose.chmod(0o600)

            tmp_dir = self.base / f'm2w-{mode_fault}-tmp'
            tmp_dir.mkdir(mode=0o700)
            (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
            (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            bin_dir = tmp_dir / 'bin'
            bin_dir.mkdir(mode=0o700)
            (bin_dir / 'docker').write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$*" == *" up "* || "$*" == *" up" ]]; then echo "DOCKER_UP_CALLED" >&2; exit 8; fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bin_dir / 'docker').chmod(0o700)

            if mode_fault == 'truncate_m2w':
                cp_hook = (
                    'cp() {\n'
                    '  if [[ "$1" == */deploy-local.compose.yml.candidate && "$2" == */.m2w.* ]]; then\n'
                    '    printf "{}" > "$2"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            elif mode_fault == 'truncate_m2w_dl26_override':
                cp_hook = (
                    'cp() {\n'
                    '  if [[ "$1" == */deploy-local.compose.yml.candidate && "$2" == */.m2w.* ]]; then\n'
                    '    : > "$TMP_DIR/dl26-override-snap/override"\n'
                    '    printf "{}" > "$2"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            elif mode_fault == 'missing_stage_dir':
                cp_hook = (
                    'cp() {\n'
                    '  if [[ "$1" == */deploy-local.compose.yml.candidate && "$2" == */.m2w.* ]]; then\n'
                    '    rm -rf "$TMP_DIR/dl07-stage"\n'
                    '    printf "{}\\n" > "$1"\n'
                    '    command cp "$1" "$2"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )
            else:
                cp_hook = (
                    'cp() {\n'
                    '  if [[ "$1" == */deploy-local.compose.yml.candidate && "$2" == */.m2w.* ]]; then\n'
                    '    command cp "$@" || return $?\n'
                    '    command python3 -I -B -c \'import pathlib, sys\n'
                    'p = pathlib.Path(sys.argv[1])\n'
                    'b = bytearray(p.read_bytes())\n'
                    'b[1] = ord("X") if b[1] != ord("X") else ord("Y")\n'
                    'p.write_bytes(bytes(b))\' "$2"\n'
                    '    return 0\n'
                    '  fi\n'
                    '  command cp "$@"\n'
                    '}\n'
                )

            extra = (
                'make_tmp\n'
                'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                'TUI_LOG="$TMP_DIR/tui.log"\n'
                'trap cleanup_tmp EXIT\n'
                'run_py() { return 0; }\n'
                + cp_hook
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            )
            script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
            proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            with self.subTest(mode_fault=mode_fault):
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Could not write Compose override file', proc.stderr)
                self.assertNotIn('DOCKER_UP_CALLED', proc.stderr)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
                self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], env['postgres']['POSTGRES_PASSWORD'])
                if mode_fault == 'truncate_m2w_dl26_override':
                    self.assertIn('Rollback was incomplete', proc.stderr)
                    self.assertEqual(len(list(gw_dir.glob('dl26-rollback-backup.*'))), 1)

    def test_dl07_backup_publication_includes_hidden_dot_env_on_keep(self):
        state_dir = self.base / 'hidden-env-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        dot_env = gw_dir / '.env'
        dot_env.write_text('SITE=local\n', encoding='utf-8')
        dot_env.chmod(0o600)
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / 'hidden-env-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *" up "* || "$*" == *" up" ]]; then exit 1; fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        extra = (
            'shopt -u dotglob\n'
            'run_py() { return 0; }\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn('Could not create publication backup', proc.stderr)
        self.assertTrue(dot_env.is_file())
        self.assertEqual(stat.S_IMODE(dot_env.stat().st_mode), 0o600)
        self.assertEqual(dot_env.read_text(encoding='utf-8'), 'SITE=local\n')

        hidden_ws = gw_dir / '.bad name.env'
        hidden_ws.write_text('BAD=1\n', encoding='utf-8')
        hidden_ws.chmod(0o600)
        sec_tmp = self.base / 'hidden-ws-sectmp'
        sec_tmp.mkdir(mode=0o700)
        ws_script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                f'SECURE_TMP_BASE="{sec_tmp}"\n'
                'shopt -u dotglob\n'
                'if dl07_backup_publication; then echo "UNEXPECTED_OK"; exit 9; fi\n'
            ),
        )
        proc_ws = subprocess.run(['bash', '-c', ws_script], capture_output=True, text=True)
        self.assertEqual(proc_ws.returncode, 0, proc_ws.stdout + proc_ws.stderr)
        self.assertNotIn('UNEXPECTED_OK', proc_ws.stdout)
        self.assertEqual(list(sec_tmp.glob('dl07-bak.*')), [])

    def test_dl07_dl26_die_after_override_restore_reports_incomplete_publication_rollback(self):
        for lang, expected_msg in (
            ('en', 'Publication rollback was incomplete.'),
            ('zh', '发布回滚未完全成功。'),
        ):
            state_dir = self.base / f'dl26-inc-{lang}-state'
            gw_dir = state_dir / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
            live_compose = gw_dir / 'deploy-local.compose.yml'
            live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
            live_compose.chmod(0o600)
            tmp_dir = self.base / f'dl26-inc-{lang}-tmp'
            tmp_dir.mkdir(mode=0o700)
            (tmp_dir / 'bin').mkdir(mode=0o700)
            extra = (
                f'export MEGA2_DEPLOY_LANG="{lang}"\n'
                'make_tmp\n'
                'trap cleanup_tmp EXIT\n'
                'dl07_backup_publication\n'
                'dl26_snapshot_published_overrides\n'
                'mv "$DL07_BACKUP_DIR" "$DL07_BACKUP_DIR.offline"\n'
                'dl26_die_after_override_restore "override publish failed"\n'
            )
            script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
            proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
            with self.subTest(lang=lang):
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_msg, proc.stderr)
                self.assertIn('override publish failed', proc.stderr)

    def test_dl07_literal_dollar_env_file_path_escaped_and_verified_before_destructive_work(self):
        live_root = self.base / 'dl07-$SAMPLE' / 'secrets' / 'alpha'
        live_root.mkdir(parents=True, mode=0o700)
        stage_root = self.base / 'dl07-stage'
        stage_root.mkdir(mode=0o700)
        blue_root = self.base / 'dl07-blue' / 'secrets' / 'alpha'
        blue_root.mkdir(parents=True, mode=0o700)
        (blue_root / 'postgres.env').write_text('POSTGRES_PASSWORD=wrong-blue\n', encoding='utf-8')
        (blue_root / 'postgres.env').chmod(0o600)

        storage_model = {
            'services': {
                name: {
                    'image': 'postgres:18.7-alpine3.24' if name == 'postgres' else 'genedna/mega2:latest',
                    'labels': {'com.mega2.project': 'alpha'},
                    'environment': {'POSTGRES_PASSWORD': 'obsolete', 'SAFE': 'yes'},
                }
                for name in ('postgres', 'redis', 'rustfs', 'rustfs-init', 'mega2')
            }
        }
        model_path = self.base / 'literal-dollar-final.json'
        model_path.write_text(json.dumps(storage_model), encoding='utf-8')
        staged_compose = self.base / 'literal-dollar-staged.yml'
        live_dest = live_root / 'deploy-local.compose.yml'

        def _expand_compose(raw_str):
            def _repl(match):
                token = match.group(0)
                if token == '$$':
                    return '$'
                var_name = match.group(1) or match.group(2)
                return os.environ.get(var_name, '')
            return re.sub(r'\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', _repl, raw_str)

        with patch.dict(os.environ, {'SAMPLE': 'blue'}), patch.object(sm, 'quiet', return_value=''):
            sm.stage_candidate([
                str(live_root), 'storage-only', '127.0.0.1:15433', 'create',
                '', '', str(model_path), str(staged_compose), str(stage_root),
            ])
            live_doc = json.loads((stage_root / 'live-compose.json').read_text(encoding='utf-8'))
            pg_env_path = live_doc['services']['postgres']['env_file'][0]['path']
            self.assertIn('$$SAMPLE', pg_env_path)
            self.assertEqual(pg_env_path, str(live_root / 'postgres.env').replace('$', '$$'))
            self.assertEqual(_expand_compose(pg_env_path), str(live_root / 'postgres.env'))
            self.assertNotIn('dl07-blue', _expand_compose(pg_env_path))

            sm.verify_staged([
                str(live_root), 'storage-only', '127.0.0.1:15433', 'create',
                '', '', str(model_path), str(staged_compose), str(stage_root),
            ])
            sm.commit_staged([
                str(live_root), 'storage-only', '127.0.0.1:15433', 'create',
                '', '', str(model_path), str(live_dest), str(stage_root),
            ])
            committed_doc = json.loads(live_dest.read_text(encoding='utf-8'))
            committed_pg_path = committed_doc['services']['postgres']['env_file'][0]['path']
            self.assertEqual(committed_pg_path, str(live_root / 'postgres.env').replace('$', '$$'))
            self.assertEqual(_expand_compose(committed_pg_path), str(live_root / 'postgres.env'))
            self.assertNotEqual(sm.read_env(live_root / 'postgres.env')['POSTGRES_PASSWORD'], 'wrong-blue')

            # Unescaped $SAMPLE in live-compose.json must fail verification even if stage-meta digest matches.
            bad_doc = json.loads((stage_root / 'live-compose.json').read_text(encoding='utf-8'))
            bad_doc['services']['postgres']['env_file'][0]['path'] = str(live_root / 'postgres.env')
            bad_text = json.dumps(bad_doc, ensure_ascii=False, indent=2) + '\n'
            sm.atomic_write(stage_root / 'live-compose.json', bad_text)
            meta = json.loads((stage_root / 'stage-meta.json').read_text(encoding='utf-8'))
            import hashlib
            meta['live_compose_sha256'] = hashlib.sha256(bad_text.encode('utf-8')).hexdigest()
            sm.atomic_write(stage_root / 'stage-meta.json', json.dumps(meta, ensure_ascii=False) + '\n')
            with self.assertRaises(sm.Refusal) as ctx_bad:
                sm.verify_staged([
                    str(live_root), 'storage-only', '127.0.0.1:15433', 'create',
                    '', '', str(model_path), str(staged_compose), str(stage_root),
                ])
            self.assertEqual(ctx_bad.exception.code, 'CREDENTIAL_CONFLICT')
            with self.assertRaises(sm.Refusal) as ctx_direct:
                sm._verify_compose_env_paths(bad_doc, live_root, {'postgres', 'rustfs', 'rustfs-init', 'mega2'})
            self.assertEqual(ctx_direct.exception.code, 'CREDENTIAL_CONFLICT')

    def test_dl07_exit_trap_with_truncated_dl26_override_preserves_prior_json_and_fails(self):
        state_dir = self.base / 'exit-dl26-trunc-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)

        tmp_dir = self.base / 'exit-dl26-trunc-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'bin').mkdir(mode=0o700)
        extra = (
            'make_tmp\n'
            'dl07_backup_publication\n'
            'dl07_arm_rollback_traps\n'
            'dl26_snapshot_published_overrides\n'
            ': > "$TMP_DIR/dl26-override-snap/override"\n'
            'printf "{corrupt}" > "$OVERRIDE_FILE"\n'
            'exit 0\n'
        )
        script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=extra)
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)

    def test_dl07_wipe_refuses_crlf_mutated_live_compose_before_gateway_removal_and_down_v(self):
        state_dir = self.base / 'wipe-crlf-live-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        env = sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(gw_dir, {'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}, env, {})
        live_compose = gw_dir / 'deploy-local.compose.yml'
        live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_compose.chmod(0o600)
        prior_pg = (gw_dir / 'postgres.env').read_text(encoding='utf-8')

        tmp_dir = self.base / 'wipe-crlf-live-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        calls_log = tmp_dir / 'calls.log'
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "docker:%s\\n" "$*" >> "{calls_log}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  "{sys.executable}" -I -B -c \'import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_bytes(p.read_bytes().replace(b"\\n", b"\\r\\n"))\' "{tmp_dir}/dl07-stage/live-compose.json"\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        script = self._bundle_apply_env(
            tmp_dir,
            state_dir,
            gw_dir,
            live_compose,
            extra=(
                'export MEGA2_DEPLOY_LANG="en"\n'
                'VOLUME_ACTION="wipe"\n'
                'run_py() { return 0; }\n'
                f'remove_our_gateway() {{ printf "remove_our_gateway\\n" >> "{calls_log}"; return 0; }}\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Staged candidate generation verification failed', proc.stderr)
        self.assertIn('volumes were preserved', proc.stderr)
        calls = calls_log.read_text(encoding='utf-8')
        self.assertNotIn('remove_our_gateway', calls)
        self.assertNotIn('down -v', calls)
        self.assertNotIn(' down', calls)
        self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
        self.assertEqual((gw_dir / 'postgres.env').read_text(encoding='utf-8'), prior_pg)

        # Direct Python verification: CRLF mutation of live-compose.json must fail verify_staged and commit_staged.
        stage_py = self.base / 'crlf-py-stage'
        cand_py = self.base / 'crlf-py-cand.yml'
        model_py = self.base / 'crlf-py-model.json'
        model_py.write_text(json.dumps({'services': {'postgres': {'image': 'postgres:18.7-alpine3.24'}}}), encoding='utf-8')
        args_py = [
            str(gw_dir), 'storage-only', '127.0.0.1:15433', 'wipe',
            '', '', str(model_py), str(cand_py), str(stage_py),
        ]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate(args_py)
            sm.verify_staged(args_py)
            live_stage_file = stage_py / 'live-compose.json'
            live_stage_file.write_bytes(live_stage_file.read_bytes().replace(b'\n', b'\r\n'))
            with self.assertRaises(sm.Refusal) as ctx_verify:
                sm.verify_staged(args_py)
            self.assertEqual(ctx_verify.exception.code, 'CREDENTIAL_CONFLICT')
            with self.assertRaises(sm.Refusal) as ctx_commit:
                sm.commit_staged(args_py)
            self.assertEqual(ctx_commit.exception.code, 'CREDENTIAL_CONFLICT')

    def test_dl07_secure_compose_allows_known_rustfs_init_entrypoint_and_refuses_custom(self):
        env = sm.ensure_project_secrets(self.root, mode='storage-only')
        known_entrypoints = [
            None,
            (
                '/bin/sh -c "\n'
                '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret &&\n'
                '/usr/bin/rc mb --ignore-existing local/mega2 &&\n'
                'exec sleep infinity\n'
                '"'
            ),
            [
                '/bin/sh', '-c',
                '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && '
                '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
            ],
            [
                '/bin/sh', '-ec',
                '/usr/bin/rc alias set local http://rustfs:9000 rustfs "$$RUSTFS_SECRET_KEY" && '
                '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
            ],
            [
                '/bin/sh', '-ec',
                '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && '
                '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
            ],
        ]
        for ep in known_entrypoints:
            spec = {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}}
            if ep is not None:
                spec['entrypoint'] = ep
            rendered = compose_gen.secure_compose({'services': {'rustfs-init': spec}}, self.root, env)
            self.assertEqual(
                rendered['services']['rustfs-init']['entrypoint'],
                [
                    '/bin/sh', '-ec',
                    '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && '
                    '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
                ],
            )

        custom_entrypoints = [
            '',
            [],
            ['/custom/entrypoint.sh'],
            ['/bin/sh', '-ec', 'echo custom && exec sleep infinity'],
            [
                '/bin/sh', '-c',
                '/usr/bin/rc alias set local http://rustfs:9001 rustfs rustfs_secret && '
                '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
            ],
        ]
        for custom_ep in custom_entrypoints:
            model = {'services': {'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'entrypoint': custom_ep}}}
            with self.assertRaises(compose_gen.ConfigError) as ctx_cg:
                compose_gen.secure_compose(model, self.root, env)
            self.assertEqual(ctx_cg.exception.code, 'UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT')
            with self.assertRaises(sm.Refusal) as ctx_sm:
                sm.render(self.root, model, env, {})
            self.assertEqual(ctx_sm.exception.code, 'UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT')

    def test_dl07_ensure_project_secrets_wipe_refuses_existing_true_before_write(self):
        with self.assertRaises(sm.Refusal) as rejected:
            sm.ensure_project_secrets(self.root, mode='storage-only', existing=True, wipe=True)
        self.assertEqual(rejected.exception.code, 'UNMANAGED_VOLUME')
        self.assertFalse(self.root.exists())

        saved_env = sm.ensure_project_secrets(self.root, mode='storage-only')
        before_bytes = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with self.assertRaises(sm.Refusal) as rejected_managed:
            sm.ensure_project_secrets(self.root, mode='storage-only', existing=True, wipe=True)
        self.assertEqual(rejected_managed.exception.code, 'UNMANAGED_VOLUME')
        after_bytes = {p.name: p.read_bytes() for p in self.root.iterdir()}
        self.assertEqual(after_bytes, before_bytes)
        self.assertEqual(sm.ensure_project_secrets(self.root, mode='storage-only', existing=True), saved_env)

    def test_dl07_reinstall_reads_saved_json_compose_and_env_files(self):
        state_dir = self.base / 'reinstall-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        vol_pg = self.base / 'vol-pg'
        vol_redis = self.base / 'vol-redis'
        vol_rustfs = self.base / 'vol-rustfs'
        vol_mega2 = self.base / 'vol-mega2'
        for vdir in (vol_pg, vol_redis, vol_rustfs, vol_mega2):
            vdir.mkdir(mode=0o700)

        stock_megaui = {
            'name': 'mega2-megaui-linux',
            'x-mega-gateway': {
                'image': 'nginx:stable-alpine',
                'ports': {'web': 8443, 'git': 9443, 'objects': 10443, 'ssh': 2222},
            },
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'}],
                    'environment': {'POSTGRES_USER': 'mega2', 'POSTGRES_PASSWORD': 'mega2_local_password', 'POSTGRES_DB': 'mega2'},
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
                'redis': {
                    'image': 'redis:8.10.1-alpine3.23',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '16380', 'target': 6379, 'protocol': 'tcp'}],
                    'volumes': [{'type': 'volume', 'source': 'mega2-redis', 'target': '/data'}],
                },
                'rustfs': {
                    'image': 'rustfs/rustfs:1.0.7',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '29000', 'target': 9000, 'protocol': 'tcp'}],
                    'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfs_secret'},
                    'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}],
                },
                'rustfs-init': {
                    'image': 'rustfs/rc:v0.1.38',
                    'entrypoint': ['/bin/sh', '-c', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'command': ['service', 'http', '--host', '0.0.0.0', '-p', '9000'],
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        'MEGA_OCI__ENABLED': 'true',
                        'MEGA_ARTIFACTS__ENABLED': 'true',
                    },
                    'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}],
                },
                'website-db-init': {
                    'image': 'genedna/megaui-db-init:latest',
                    'environment': {
                        'DATABASE_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/megaui',
                        'DATABASE_ADMIN_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/postgres',
                    },
                },
                'megaui-collab': {
                    'image': 'genedna/megaui-collab:latest',
                    'network_mode': 'host',
                    'environment': {'MEGA_COLLAB_PORT': '7002', 'MEGA_COLLAB_INTERNAL_TOKEN': 'mega2-local-collab-token'},
                },
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'network_mode': 'host',
                    'environment': {
                        'DATABASE_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/megaui',
                        'MEGA_SITE_NAME': 'Mega',
                        'BETTER_AUTH_SECRET': 'mega2-local-website-auth-secret',
                        'MEGA2_INTERNAL_MAIL_BEARER': 'mega2-local-website-mail-bearer',
                        'MEGA_COLLAB_INTERNAL_TOKEN': 'mega2-local-collab-token',
                        'EMAIL_PROVIDER': 'test',
                        'EMAIL_DEFAULT_FROM': 'noreply@mega2-local.test',
                        'S3_ACCESS_KEY_ID': 'rustfs',
                        'S3_ACCESS_KEY_SECRET': 'rustfs_secret',
                        'PORT': '7001',
                    },
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
        }
        saved_megaui = json.loads(json.dumps(stock_megaui))
        saved_megaui['x-mega-gateway']['ports']['ssh'] = 2229
        saved_megaui['services']['mega2']['image'] = 'genedna/mega2:custom-r19'
        saved_megaui['services']['mega2']['command'] = ['service', 'multi', 'http', '--host', '0.0.0.0', '-p', '19000', 'ssh', '--ssh-port', '2229']
        saved_megaui['services']['mega2']['environment'].update({
            'MEGA_OCI__ENABLED': 'false',
            'MEGA_ARTIFACTS__ENABLED': 'false',
            'MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES': '2097152',
        })
        saved_megaui['services']['mega2']['volumes'] = [{'type': 'bind', 'source': str(vol_mega2), 'target': '/var/lib/mega2'}]
        saved_megaui['services']['postgres']['volumes'] = [{'type': 'bind', 'source': str(vol_pg), 'target': '/var/lib/postgresql'}]
        saved_megaui['services']['redis']['volumes'] = [{'type': 'bind', 'source': str(vol_redis), 'target': '/data'}]
        saved_megaui['services']['rustfs']['volumes'] = [{'type': 'bind', 'source': str(vol_rustfs), 'target': '/data'}]
        saved_megaui['services']['megaui-collab']['environment']['MEGA_COLLAB_PORT'] = '17002'
        saved_megaui['services']['megaui-next']['image'] = 'genedna/megaui:custom-r19'
        saved_megaui['services']['megaui-next']['environment'].update({
            'PORT': '17001',
            'MEGA_SITE_NAME': 'My$$Site',
            'GOOGLE_CLIENT_ID': 'gid-r19',
            'GOOGLE_CLIENT_SECRET': 'gsec-$$456',
            'EMAIL_PROVIDER': 'smtp',
            'EMAIL_DEFAULT_FROM': 'ops@example.com',
            'SMTP_HOST': 'smtp.example.com',
            'SMTP_PORT': '587',
            'SMTP_USER': 'mailer',
            'SMTP_PASS': 'smtp-$$%@pass',
            'MEGAUI_SYSTEM_ADMIN_EMAILS': 'admin@example.com',
            'AI_BASE_URL': 'https://ai.example.com/v1',
            'AI_API_KEY': 'ai-$$key',
            'AI_MODEL': 'gpt-r19',
        })
        env = sm.ensure_project_secrets(
            gw_dir,
            mode='megaui',
            explicit_secrets={
                'megaui.google_secret': 'gsec-$456',
                'megaui.smtp_password': 'smtp-$%@pass',
                'ai.api_key': 'ai-$key',
            },
            address='127.0.0.1:15433',
        )
        sm._commit_model_tx(gw_dir, saved_megaui, env, {}, publish_all=True, check_project_label=False)
        before_saved = {p.name: p.read_bytes() for p in gw_dir.iterdir()}

        tmp_dir = self.base / 'reinstall-tmp'
        tmp_dir.mkdir(mode=0o700)
        stock_json_path = tmp_dir / 'stock.json'
        stock_json_path.write_text(json.dumps(stock_megaui), encoding='utf-8')
        compose_yml = self.base / 'linux-megaui-compose.yml'
        compose_yml.write_text(
            'name: mega2-megaui-linux\n'
            'services:\n'
            '  mega2:\n'
            '    network_mode: host\n'
            '    environment:\n'
            '      MEGA_CEDAR__ENFORCEMENT: "off"\n',
            encoding='utf-8',
        )
        bin_dir = self.base / 'reinstall-bin'
        bin_dir.mkdir(mode=0o700)
        docker_calls = tmp_dir / 'docker.calls'
        (bin_dir / 'docker').write_text(
            f'#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{docker_calls}"\n'
            f'if [[ "$*" == *"deploy-local.compose.yml"* || "$*" == *"previous-override.yml"* ]]; then\n'
            f'  echo "ERROR: standalone JSON must not be passed back to docker compose" >&2\n'
            f'  exit 99\n'
            f'fi\n'
            f'if [[ "$1" == "compose" && "$*" == *"config --quiet"* ]]; then exit 0; fi\n'
            f'if [[ "$1" == "compose" && "$*" == *"config --format json"* ]]; then cat "{stock_json_path}"; exit 0; fi\n'
            f'if [[ "$1" == "ps" ]]; then echo "cid-alpha"; exit 0; fi\n'
            f'if [[ "$1" == "inspect" ]]; then echo \'[{{"State":{{"Running":false,"Pid":0}}}}]\'; exit 0; fi\n'
            f'if [[ "$1" == "volume" && "$2" == "ls" ]]; then echo "alpha_mega2-postgres"; exit 0; fi\n'
            f'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)

        out_env = tmp_dir / 'readback.json'
        bash_recreate = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export HOME="{self.home}"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
export DL_DEPLOY_DIR_CLI="{state_dir}"
export DL_PROJECT="alpha"
source "{SCRIPT}"
TMP_DIR="{tmp_dir}"
TUI_LOG="{tmp_dir}/tui.log"
HOST_OS="linux"
PLATFORM="linux"
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
ui_info() {{ :; }}
port_is_available() {{ return 0; }}
prepare_deployment "{compose_yml}"
assign_ports
run_python_code '
import json, os, sys
keys = [
    "RECREATE", "MODE", "SITE_NAME", "GOOGLE_ID", "GOOGLE_SECRET",
    "EMAIL_PROVIDER", "EMAIL_FROM", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS",
    "ADMIN_EMAILS", "AI_BASE", "AI_KEY", "AI_MODEL",
    "OCI_ENABLED", "ARTIFACTS_ENABLED", "OCI_MAX_UPLOAD",
    "VOL_DIR_POSTGRES", "VOL_DIR_REDIS", "VOL_DIR_RUSTFS", "VOL_DIR_MEGA2",
    "IMAGE_MEGA2", "IMAGE_WEB", "SSH_ENABLED", "SSH_PORT",
    "PORT_MEGA2", "PORT_WEB", "PORT_COLLAB",
]
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump({{k: os.environ.get(k, "") for k in keys}}, fh)
' "{out_env}"
"""
        env_run = {
            k: v for k, v in os.environ.items()
            if not k.startswith('DL_') and not k.startswith('MEGA2_') and k not in ('IMAGE_MEGA2', 'IMAGE_WEB', 'IMAGE_DBINIT', 'IMAGE_COLLAB', 'GATEWAY_IMAGE')
        }
        proc = subprocess.run(
            ['bash', '-c', (
                'export RECREATE MODE SITE_NAME GOOGLE_ID GOOGLE_SECRET EMAIL_PROVIDER EMAIL_FROM '
                'SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS ADMIN_EMAILS AI_BASE AI_KEY AI_MODEL '
                'OCI_ENABLED ARTIFACTS_ENABLED OCI_MAX_UPLOAD VOL_DIR_POSTGRES VOL_DIR_REDIS '
                'VOL_DIR_RUSTFS VOL_DIR_MEGA2 IMAGE_MEGA2 IMAGE_WEB SSH_ENABLED SSH_PORT '
                'PORT_MEGA2 PORT_WEB PORT_COLLAB\n' + bash_recreate
            )],
            env=env_run,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = json.loads(out_env.read_text(encoding='utf-8'))
        self.assertEqual(got['RECREATE'], '1')
        self.assertEqual(got['MODE'], 'megaui')
        self.assertEqual(got['SITE_NAME'], 'My$Site')
        self.assertEqual(got['GOOGLE_ID'], 'gid-r19')
        self.assertEqual(got['GOOGLE_SECRET'], 'gsec-$456')
        self.assertEqual(got['EMAIL_PROVIDER'], 'smtp')
        self.assertEqual(got['EMAIL_FROM'], 'ops@example.com')
        self.assertEqual(got['SMTP_HOST'], 'smtp.example.com')
        self.assertEqual(got['SMTP_PORT'], '587')
        self.assertEqual(got['SMTP_USER'], 'mailer')
        self.assertEqual(got['SMTP_PASS'], 'smtp-$%@pass')
        self.assertEqual(got['ADMIN_EMAILS'], 'admin@example.com')
        self.assertEqual(got['AI_BASE'], 'https://ai.example.com/v1')
        self.assertEqual(got['AI_KEY'], 'ai-$key')
        self.assertEqual(got['AI_MODEL'], 'gpt-r19')
        self.assertEqual(got['OCI_ENABLED'], 'false')
        self.assertEqual(got['ARTIFACTS_ENABLED'], 'false')
        self.assertEqual(got['OCI_MAX_UPLOAD'], '2097152')
        self.assertEqual(got['VOL_DIR_POSTGRES'], str(vol_pg))
        self.assertEqual(got['VOL_DIR_REDIS'], str(vol_redis))
        self.assertEqual(got['VOL_DIR_RUSTFS'], str(vol_rustfs))
        self.assertEqual(got['VOL_DIR_MEGA2'], str(vol_mega2))
        self.assertEqual(got['IMAGE_MEGA2'], 'genedna/mega2:custom-r19')
        self.assertEqual(got['IMAGE_WEB'], 'genedna/megaui:custom-r19')
        self.assertEqual(got['SSH_ENABLED'], 'true')
        self.assertEqual(got['SSH_PORT'], '2229')
        self.assertEqual(got['PORT_MEGA2'], '19000')
        self.assertEqual(got['PORT_WEB'], '17001')
        self.assertEqual(got['PORT_COLLAB'], '17002')
        self.assertEqual({p.name: p.read_bytes() for p in gw_dir.iterdir()}, before_saved)

        # Also verify storage-only mode readback preserves ADMIN_LIST and custom volumes.
        st_state = self.base / 'reinstall-storage-state'
        st_gw = st_state / 'secrets' / 'bravo'
        st_gw.mkdir(parents=True, mode=0o700)
        stock_storage = {
            'name': 'mega2-linux',
            'x-mega-gateway': {'image': 'nginx:stable-alpine', 'ports': {'web': 8443, 'git': 9443, 'objects': 10443, 'ssh': 2222}},
            'services': {
                'postgres': dict(stock_megaui['services']['postgres']),
                'redis': dict(stock_megaui['services']['redis']),
                'rustfs': dict(stock_megaui['services']['rustfs']),
                'rustfs-init': dict(stock_megaui['services']['rustfs-init']),
                'mega2': dict(stock_megaui['services']['mega2']),
            },
            'volumes': dict(stock_megaui['volumes']),
        }
        saved_storage = json.loads(json.dumps(stock_storage))
        saved_storage['services']['mega2']['environment']['MEGA_MONOREPO__ADMIN'] = 'alice,bob'
        saved_storage['services']['mega2']['command'] = ['service', 'http', '--host', '0.0.0.0', '-p', '19100']
        saved_storage['services']['mega2']['volumes'] = [{'type': 'bind', 'source': str(vol_mega2), 'target': '/var/lib/mega2'}]
        st_env = sm.ensure_project_secrets(st_gw, mode='storage-only', address='127.0.0.1:15433')
        sm._commit_model_tx(st_gw, saved_storage, st_env, {}, publish_all=True, check_project_label=False)
        stock_json_path.write_text(json.dumps(stock_storage), encoding='utf-8')
        st_compose_yml = self.base / 'linux-storage-only-compose.yml'
        st_compose_yml.write_text(
            'name: mega2-linux\n'
            'services:\n'
            '  mega2:\n'
            '    network_mode: host\n'
            '    environment:\n'
            '      MEGA_CEDAR__ENFORCEMENT: "off"\n',
            encoding='utf-8',
        )
        st_out = tmp_dir / 'storage-readback.json'
        proc_st = subprocess.run(
            ['bash', '-c', (
                'export RECREATE MODE ADMIN_LIST VOL_DIR_MEGA2 PORT_MEGA2\n'
                f'set -euo pipefail\n'
                f'export PATH="{bin_dir}:$PATH"\n'
                f'export HOME="{self.home}"\n'
                f'export TMPDIR="{tmp_dir}"\n'
                f'export MEGA2_DEPLOY_LANG="en"\n'
                f'export DL_DEPLOY_DIR_CLI="{st_state}"\n'
                f'export DL_PROJECT="bravo"\n'
                f'source "{SCRIPT}"\n'
                f'TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui-st.log"\n'
                f'HOST_OS="linux"; PLATFORM="linux"\n'
                f'tui_task_start() {{ :; }}; tui_task_end() {{ :; }}; ui_info() {{ :; }}\n'
                f'port_is_available() {{ return 0; }}\n'
                f'prepare_deployment "{st_compose_yml}"\n'
                f'assign_ports\n'
                f'run_python_code \'import json, os, sys; open(sys.argv[1], "w").write(json.dumps({{k: os.environ.get(k, "") for k in ("RECREATE", "MODE", "ADMIN_LIST", "VOL_DIR_MEGA2", "PORT_MEGA2")}}))\' "{st_out}"\n'
            )],
            env=env_run,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_st.returncode, 0, proc_st.stderr)
        st_got = json.loads(st_out.read_text(encoding='utf-8'))
        self.assertEqual(st_got['RECREATE'], '1')
        self.assertEqual(st_got['MODE'], 'storage')
        self.assertEqual(st_got['ADMIN_LIST'], 'alice,bob')
        self.assertEqual(st_got['VOL_DIR_MEGA2'], str(vol_mega2))
        self.assertEqual(st_got['PORT_MEGA2'], '19100')

    def test_dl07_redis_and_mega2_data_mounts_refuse_while_config_mounts_allowed(self):
        cases = (
            ('redis', '/data', 'dump.rdb', b'REDIS0011', '/usr/local/etc/redis/redis.conf', 'redis.conf', b'maxmemory 128mb\n'),
            ('mega2', '/var/lib/mega2', 'HEAD', b'ref: refs/heads/main\n', '/etc/mega-tls', 'server.crt', b'-----BEGIN CERTIFICATE-----\n'),
        )
        for svc_name, data_target, data_file, data_bytes, cfg_target, cfg_file, cfg_bytes in cases:
            with self.subTest(service=svc_name):
                pop_dir = self.base / f'pop-{svc_name}'
                pop_dir.mkdir(mode=0o700)
                (pop_dir / data_file).write_bytes(data_bytes)

                cfg_dir = self.base / f'cfg-{svc_name}'
                cfg_dir.mkdir(mode=0o700)
                (cfg_dir / cfg_file).write_bytes(cfg_bytes)

                # 1. Populated host bind targeting the service's data dir must refuse before staging.
                bind_model = {
                    'services': {
                        svc_name: {'volumes': [{'type': 'bind', 'source': str(pop_dir), 'target': data_target}]}
                    }
                }
                bind_json = self.base / f'{svc_name}-bind.json'
                bind_json.write_text(json.dumps(bind_model), encoding='utf-8')
                bind_root = self.base / 'secrets' / f'r21-{svc_name}-bind'
                bind_cand = self.base / f'{svc_name}-bind-cand.yml'
                bind_stage = self.base / f'{svc_name}-bind-stage'
                with patch.object(sm, 'quiet', return_value=''):
                    with self.assertRaises(sm.Refusal) as ctx_pre:
                        sm.preflight([
                            str(bind_root), 'storage-only', 'postgres:5432', 'create',
                            '', '', str(bind_json), str(bind_cand),
                        ])
                    self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                    with self.assertRaises(sm.Refusal) as ctx_stg:
                        sm.stage_candidate([
                            str(bind_root), 'storage-only', 'postgres:5432', 'create',
                            '', '', str(bind_json), str(bind_cand), str(bind_stage),
                        ])
                    self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                self.assertFalse(bind_root.exists())
                self.assertFalse(bind_cand.exists())
                self.assertFalse((bind_stage / 'postgres.env').exists())

                # 2. String mount targeting nested data path must also refuse.
                str_model = {
                    'services': {
                        svc_name: {'volumes': [f'{pop_dir}:{data_target}/sub:rw']}
                    }
                }
                str_json = self.base / f'{svc_name}-str.json'
                str_json.write_text(json.dumps(str_model), encoding='utf-8')
                str_root = self.base / 'secrets' / f'r21-{svc_name}-str'
                with patch.object(sm, 'quiet', return_value=''):
                    with self.assertRaises(sm.Refusal) as ctx_str:
                        sm.preflight([
                            str(str_root), 'storage-only', 'postgres:5432', 'create',
                            '', '', str(str_json), str(self.base / f'{svc_name}-str-cand.yml'),
                        ])
                    self.assertEqual(ctx_str.exception.code, 'UNMANAGED_VOLUME')

                # 3. Driver-backed volume targeting the service's data dir must refuse.
                vol_name = f'{svc_name}_ext_data'
                drv_model = {
                    'volumes': {vol_name: {'driver': 'custom-storage'}},
                    'services': {
                        svc_name: {'volumes': [{'type': 'volume', 'source': vol_name, 'target': data_target}]}
                    },
                }
                drv_json = self.base / f'{svc_name}-drv.json'
                drv_json.write_text(json.dumps(drv_model), encoding='utf-8')
                drv_root = self.base / 'secrets' / f'r21-{svc_name}-drv'
                drv_cand = self.base / f'{svc_name}-drv-cand.yml'
                drv_stage = self.base / f'{svc_name}-drv-stage'
                with patch.object(sm, 'quiet', return_value=''):
                    with self.assertRaises(sm.Refusal) as ctx_drv_pre:
                        sm.preflight([
                            str(drv_root), 'storage-only', 'postgres:5432', 'create',
                            '', '', str(drv_json), str(drv_cand),
                        ])
                    self.assertEqual(ctx_drv_pre.exception.code, 'UNMANAGED_VOLUME')
                    with self.assertRaises(sm.Refusal) as ctx_drv_stg:
                        sm.stage_candidate([
                            str(drv_root), 'storage-only', 'postgres:5432', 'create',
                            '', '', str(drv_json), str(drv_cand), str(drv_stage),
                        ])
                    self.assertEqual(ctx_drv_stg.exception.code, 'UNMANAGED_VOLUME')
                self.assertFalse(drv_root.exists())
                self.assertFalse(drv_cand.exists())

                # 4. Populated unrelated config bind (or string config mount) must NOT raise UNMANAGED_VOLUME.
                cfg_model = {
                    'services': {
                        svc_name: {
                            'volumes': [
                                {'type': 'bind', 'source': str(cfg_dir), 'target': cfg_target},
                                f'{cfg_dir}:/etc/mega2/config.toml:ro',
                            ]
                        }
                    }
                }
                cfg_json = self.base / f'{svc_name}-cfg.json'
                cfg_json.write_text(json.dumps(cfg_model), encoding='utf-8')
                cfg_root = self.base / 'secrets' / f'r21-{svc_name}-cfg'
                cfg_cand = self.base / f'{svc_name}-cfg-cand.yml'
                cfg_stage = self.base / f'{svc_name}-cfg-stage'
                with patch.object(sm, 'quiet', return_value=''):
                    sm.preflight([
                        str(cfg_root), 'storage-only', 'postgres:5432', 'create',
                        '', '', str(cfg_json), str(cfg_cand),
                    ])
                    sm.stage_candidate([
                        str(cfg_root), 'storage-only', 'postgres:5432', 'create',
                        '', '', str(cfg_json), str(cfg_cand), str(cfg_stage),
                    ])
                self.assertTrue(cfg_cand.is_file())
                self.assertTrue((cfg_stage / 'postgres.env').is_file())

    def _complete_megaui_fixture(self, fixture_name):
        root = self.base / 'secrets' / fixture_name
        model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
            }
        }
        creds = sm.ensure_project_secrets(root, mode='megaui', address='127.0.0.1:15433')
        compose_path = sm._commit_model_tx(
            root, model, creds, {}, publish_all=True, check_project_label=False
        )
        return root, model, compose_path

    def test_dl07_partial_megaui_missing_env_file_refuses_without_rotation(self):
        root, model, compose_path = self._complete_megaui_fixture('megaui-missing-file')
        (root / 'megaui-next.env').unlink()
        before_bytes = {p.name: p.read_bytes() for p in sorted(root.iterdir())}

        resolved_dst = self.base / 'resolved-missing.json'
        err_buf = io.StringIO()
        with patch.object(sys, 'stderr', err_buf):
            rc = app.resolve_saved_compose_json(str(compose_path), str(resolved_dst))
        self.assertEqual(rc, 1)
        self.assertIn('INVALID_SERVICE_ENV', err_buf.getvalue())
        self.assertFalse(resolved_dst.exists())

        model_json = self.base / 'megaui-missing-model.json'
        model_json.write_text(json.dumps(model), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=True):
            with self.assertRaises(sm.Refusal) as ctx_pre:
                sm.preflight([
                    str(root), 'megaui', '127.0.0.1:15433', 'keep',
                    '', '', str(model_json), str(compose_path),
                ])
            self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')

        with self.assertRaises(sm.Refusal) as ctx_ens:
            sm.ensure_project_secrets(root, mode='megaui', existing=True)
        self.assertEqual(ctx_ens.exception.code, 'UNMANAGED_VOLUME')
        self.assertFalse((root / 'megaui-next.env').exists())
        self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before_bytes)

        # Optional env_file (required: False) skips cleanly in resolve_saved_compose_json.
        opt_root, _opt_model, opt_compose = self._complete_megaui_fixture('megaui-optional-env')
        opt_doc = json.loads(opt_compose.read_text(encoding='utf-8'))
        opt_doc['services']['megaui-next']['env_file'].append(
            {'path': str(opt_root / 'optional-missing.env'), 'format': 'raw', 'required': False}
        )
        sm.atomic_write(opt_compose, json.dumps(opt_doc, ensure_ascii=False, indent=2) + '\n')
        opt_resolved = self.base / 'resolved-optional.json'
        self.assertEqual(app.resolve_saved_compose_json(str(opt_compose), str(opt_resolved)), 0)
        self.assertTrue(opt_resolved.is_file())

    def test_dl07_partial_megaui_missing_mandatory_key_refuses_without_rotation(self):
        root, model, compose_path = self._complete_megaui_fixture('megaui-missing-key')
        web_env_path = root / 'megaui-next.env'
        filtered_lines = [
            line for line in sm.read_private(web_env_path).splitlines()
            if not line.startswith('BETTER_AUTH_SECRET=')
        ]
        sm.atomic_write(web_env_path, '\n'.join(filtered_lines) + '\n')
        before_bytes = {p.name: p.read_bytes() for p in sorted(root.iterdir())}

        model_json = self.base / 'megaui-missing-key-model.json'
        model_json.write_text(json.dumps(model), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=True):
            with self.assertRaises(sm.Refusal) as ctx_pre:
                sm.preflight([
                    str(root), 'megaui', '127.0.0.1:15433', 'keep',
                    '', '', str(model_json), str(compose_path),
                ])
            self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')

        with self.assertRaises(sm.Refusal) as ctx_ens:
            sm.ensure_project_secrets(root, mode='megaui', existing=True)
        self.assertEqual(ctx_ens.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before_bytes)

        # Also catch missing non-BINDINGS env file (website-db-init.env).
        root2, _model2, _compose2 = self._complete_megaui_fixture('megaui-missing-dbinit')
        (root2 / 'website-db-init.env').unlink()
        before_bytes2 = {p.name: p.read_bytes() for p in sorted(root2.iterdir())}
        with self.assertRaises(sm.Refusal) as ctx_dbinit:
            sm.ensure_project_secrets(root2, mode='megaui', existing=True)
        self.assertEqual(ctx_dbinit.exception.code, 'UNMANAGED_VOLUME')
        self.assertEqual({p.name: p.read_bytes() for p in sorted(root2.iterdir())}, before_bytes2)

        # Pin individual recorded-megaui signals: compose-only and website-db-init.env-only.
        for signal in ('compose_only', 'website_db_init_env_only'):
            with self.subTest(signal=signal):
                sig_root = self.base / 'secrets' / f'megaui-signal-{signal}'
                sm.ensure_project_secrets(sig_root, mode='storage-only', address='127.0.0.1:15433')
                if signal == 'compose_only':
                    sm.atomic_write(sig_root / 'deploy-local.compose.yml', json.dumps({'services': {'website-next': {}}}) + '\n')
                else:
                    sm.atomic_write(sig_root / 'website-db-init.env', 'DATABASE_URL=postgres://x\n')
                sig_before = {p.name: p.read_bytes() for p in sorted(sig_root.iterdir())}
                with self.assertRaises(sm.Refusal) as ctx_sig:
                    sm.ensure_project_secrets(sig_root, mode='megaui', existing=True)
                self.assertEqual(ctx_sig.exception.code, 'UNMANAGED_VOLUME')
                self.assertEqual({p.name: p.read_bytes() for p in sorted(sig_root.iterdir())}, sig_before)

    def test_dl07_distinct_downloaded_compose_targets_in_same_state_dir_do_not_interfere(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })

        # (a) alpha (wipe) + beta (create) in one STATE_DIR with distinct a.yml / b.yml:
        # alpha pauses after backup (seq=0), beta completes against b.yml (seq=1), alpha completes wipe!
        state_a = self.base / 'distinct-fc-wipe-state'
        gw_a = state_a / 'secrets' / 'alpha'
        gw_b = state_a / 'secrets' / 'beta'
        gw_a.mkdir(parents=True, mode=0o700)
        gw_b.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
        live_a = gw_a / 'deploy-local.compose.yml'
        live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
        live_a.chmod(0o600)
        live_b = gw_b / 'deploy-local.compose.yml'
        fc_a = state_a / 'a.yml'
        fc_b = state_a / 'b.yml'

        tmp_a = self.base / 'distinct-fc-wipe-tmp-a'
        tmp_b = self.base / 'distinct-fc-wipe-tmp-b'
        for d in (tmp_a, tmp_b):
            d.mkdir(mode=0o700)
            (d / 'config.json').write_text('{}', encoding='utf-8')
            (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            (d / 'bin').mkdir(mode=0o700)

        dl_a = tmp_a / 'a-src.yml'
        dl_a.write_text('services:\n  alpha-a: {}\n', encoding='utf-8')
        dl_b = tmp_b / 'b-src.yml'
        dl_b.write_text('services:\n  beta-b: {}\n', encoding='utf-8')

        (tmp_b / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_b / 'bin' / 'docker').chmod(0o700)
        beta_file = tmp_b / 'run_beta.sh'
        beta_file.write_text(
            self._bundle_apply_env(
                tmp_b, state_a, gw_b, live_b,
                extra=(
                    'PROJECT="beta"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_b}"\n'
                    f'COMPOSE_FILE="{dl_b}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="create"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'prepare_host_volume_dirs() { :; }\n'
                    'dl06_write_scope_evidence() { :; }\n'
                    'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            ),
            encoding='utf-8',
        )
        beta_file.chmod(0o700)

        (tmp_a / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  bash "{beta_file}" || exit 9\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_a / 'bin' / 'docker').chmod(0o700)
        alpha_script = self._bundle_apply_env(
            tmp_a, state_a, gw_a, live_a,
            extra=(
                'PROJECT="alpha"\n'
                'DOWNLOADED_COMPOSE=1\n'
                f'FINAL_COMPOSE_FILE="{fc_a}"\n'
                f'COMPOSE_FILE="{dl_a}"\n'
                'MODE="storage"\n'
                'VOLUME_ACTION="wipe"\n'
                'make_tmp\n'
                'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                'TUI_LOG="$TMP_DIR/tui.log"\n'
                'trap cleanup_tmp EXIT\n'
                'run_py() { return 0; }\n'
                'prepare_host_volume_dirs() { :; }\n'
                'dl06_write_scope_evidence() { :; }\n'
                'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            ),
        )
        proc_a = subprocess.run(['bash', '-c', alpha_script], capture_output=True, text=True)
        self.assertEqual(proc_a.returncode, 0, proc_a.stdout + proc_a.stderr)
        self.assertEqual(fc_a.read_text(encoding='utf-8'), 'services:\n  alpha-a: {}\n')
        self.assertEqual(fc_b.read_text(encoding='utf-8'), 'services:\n  beta-b: {}\n')
        owner_doc = json.loads((state_a / '.dl07-final-compose.owner').read_text(encoding='utf-8'))
        self.assertEqual(owner_doc.get('version'), 2)
        canon_a = os.path.join(os.path.realpath(str(state_a)), 'a.yml')
        canon_b = os.path.join(os.path.realpath(str(state_a)), 'b.yml')
        self.assertEqual(owner_doc['entries'][canon_a]['seq'], 1)
        self.assertEqual(owner_doc['entries'][canon_b]['seq'], 1)

        # Same-target wipe conflict aborts BEFORE calling docker compose down -v.
        state_same = self.base / 'same-fc-prewipe-conflict'
        gw_sa = state_same / 'secrets' / 'alpha'
        gw_sb = state_same / 'secrets' / 'beta'
        gw_sa.mkdir(parents=True, mode=0o700)
        gw_sb.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_sa, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_sa = (gw_sa / 'postgres.env').read_bytes()
        live_sa = gw_sa / 'deploy-local.compose.yml'
        live_sa.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
        live_sa.chmod(0o600)
        live_sb = gw_sb / 'deploy-local.compose.yml'
        fc_shared = state_same / 'shared.yml'
        tmp_sa = self.base / 'same-fc-prewipe-tmp-a'
        tmp_sb = self.base / 'same-fc-prewipe-tmp-b'
        for d in (tmp_sa, tmp_sb):
            d.mkdir(mode=0o700)
            (d / 'config.json').write_text('{}', encoding='utf-8')
            (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            (d / 'bin').mkdir(mode=0o700)
        dl_sa = tmp_sa / 'a.yml'
        dl_sa.write_text('services:\n  alpha-a: {}\n', encoding='utf-8')
        dl_sb = tmp_sb / 'b.yml'
        dl_sb.write_text('services:\n  beta-shared: {}\n', encoding='utf-8')
        (tmp_sb / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_sb / 'bin' / 'docker').chmod(0o700)
        beta_same_file = tmp_sb / 'run_beta_same.sh'
        beta_same_file.write_text(
            self._bundle_apply_env(
                tmp_sb, state_same, gw_sb, live_sb,
                extra=(
                    'PROJECT="beta"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_shared}"\n'
                    f'COMPOSE_FILE="{dl_sb}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="create"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'prepare_host_volume_dirs() { :; }\n'
                    'dl06_write_scope_evidence() { :; }\n'
                    'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            ),
            encoding='utf-8',
        )
        beta_same_file.chmod(0o700)
        docker_calls_sa = tmp_sa / 'calls.log'
        (tmp_sa / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{docker_calls_sa}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  bash "{beta_same_file}" || exit 9\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_sa / 'bin' / 'docker').chmod(0o700)
        proc_sa = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_sa, state_same, gw_sa, live_sa,
                extra=(
                    'PROJECT="alpha"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_shared}"\n'
                    f'COMPOSE_FILE="{dl_sa}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="wipe"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc_sa.returncode, 0)
        self.assertIn('Target Compose file changed concurrently before wiping volumes', proc_sa.stderr)
        calls_list = docker_calls_sa.read_text(encoding='utf-8').splitlines()
        self.assertFalse(any('down' in ln.split() for ln in calls_list), calls_list)
        self.assertEqual(fc_shared.read_text(encoding='utf-8'), 'services:\n  beta-shared: {}\n')
        self.assertEqual((gw_sa / 'postgres.env').read_bytes(), prior_pg_sa)

        # (b) alpha replaces pre-existing a.yml, beta completes against b.yml,
        # then alpha's dl26_snapshot_published_overrides fails -> restores & verifies old a.yml bytes and cleans up backup.
        state_b = self.base / 'distinct-fc-rb-state'
        gw_ra = state_b / 'secrets' / 'alpha'
        gw_rb = state_b / 'secrets' / 'beta'
        gw_ra.mkdir(parents=True, mode=0o700)
        gw_rb.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_ra, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_ra = (gw_ra / 'postgres.env').read_bytes()
        live_ra = gw_ra / 'deploy-local.compose.yml'
        live_ra.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
        live_ra.chmod(0o600)
        live_rb = gw_rb / 'deploy-local.compose.yml'
        fc_ra = state_b / 'a.yml'
        fc_rb = state_b / 'b.yml'
        fc_ra.write_text('services:\n  prior-a: {}\n', encoding='utf-8')
        fc_ra.chmod(0o644)

        tmp_ra = self.base / 'distinct-fc-rb-tmp-a'
        tmp_rb = self.base / 'distinct-fc-rb-tmp-b'
        sec_rb = self.base / 'distinct-fc-rb-sectmp'
        sec_rb.mkdir(mode=0o700)
        for d in (tmp_ra, tmp_rb):
            d.mkdir(mode=0o700)
            (d / 'config.json').write_text('{}', encoding='utf-8')
            (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            (d / 'bin').mkdir(mode=0o700)
        dl_ra = tmp_ra / 'a-new.yml'
        dl_ra.write_text('services:\n  alpha-replaced: {}\n', encoding='utf-8')
        dl_rb = tmp_rb / 'b-new.yml'
        dl_rb.write_text('services:\n  beta-b: {}\n', encoding='utf-8')

        (tmp_rb / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_rb / 'bin' / 'docker').chmod(0o700)
        beta_rb_file = tmp_rb / 'run_beta_rb.sh'
        beta_rb_file.write_text(
            self._bundle_apply_env(
                tmp_rb, state_b, gw_rb, live_rb,
                extra=(
                    'PROJECT="beta"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_rb}"\n'
                    f'COMPOSE_FILE="{dl_rb}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="create"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'prepare_host_volume_dirs() { :; }\n'
                    'dl06_write_scope_evidence() { :; }\n'
                    'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            ),
            encoding='utf-8',
        )
        beta_rb_file.chmod(0o700)
        (tmp_ra / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_ra / 'bin' / 'docker').chmod(0o700)
        proc_rb = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_ra, state_b, gw_ra, live_ra,
                extra=(
                    f'SECURE_TMP_BASE="{sec_rb}"\n'
                    'PROJECT="alpha"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_ra}"\n'
                    f'COMPOSE_FILE="{dl_ra}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_snapshot_published_overrides() {\n'
                    f'  bash "{beta_rb_file}" || return 1\n'
                    '  return 1\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc_rb.returncode, 0)
        self.assertIn('Could not snapshot existing override files', proc_rb.stderr)
        self.assertNotIn('Rollback incomplete', proc_rb.stderr)
        self.assertNotIn('Publication rollback was incomplete', proc_rb.stderr)
        self.assertEqual(fc_ra.read_text(encoding='utf-8'), 'services:\n  prior-a: {}\n')
        self.assertEqual(fc_rb.read_text(encoding='utf-8'), 'services:\n  beta-b: {}\n')
        self.assertEqual((gw_ra / 'postgres.env').read_bytes(), prior_pg_ra)
        self.assertEqual(list(sec_rb.glob('dl07-bak.*')), [])
        self.assertEqual(list(state_b.glob('.dl07-recovery.*')), [])

        # Legacy flat .dl07-final-compose.owner for a.yml must not cross-contaminate distinct b.yml.
        state_leg = self.base / 'distinct-fc-legacy-state'
        gw_leg = state_leg / 'secrets' / 'alpha'
        gw_leg.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_leg, mode='storage-only', address='127.0.0.1:15433')
        live_leg = gw_leg / 'deploy-local.compose.yml'
        live_leg.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_leg.chmod(0o600)
        fc_leg_a = state_leg / 'a.yml'
        fc_leg_a.write_text('services:\n  legacy-a: {}\n', encoding='utf-8')
        fc_leg_a.chmod(0o644)
        st_leg_a = fc_leg_a.stat()
        import hashlib
        leg_sha = hashlib.sha256(fc_leg_a.read_bytes()).hexdigest()
        (state_leg / '.dl07-final-compose.owner').write_text(
            json.dumps({
                'seq': 5, 'owner': None, 'pending': False,
                'sha256': leg_sha, 'size': st_leg_a.st_size,
                'dev': st_leg_a.st_dev, 'ino': st_leg_a.st_ino,
            }),
            encoding='utf-8',
        )
        (state_leg / '.dl07-final-compose.owner').chmod(0o600)
        fc_leg_b = state_leg / 'b.yml'
        tmp_leg = self.base / 'distinct-fc-legacy-tmp'
        tmp_leg.mkdir(mode=0o700)
        (tmp_leg / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_leg / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        dl_leg_b = tmp_leg / 'b-src.yml'
        dl_leg_b.write_text('services:\n  fresh-b: {}\n', encoding='utf-8')
        (tmp_leg / 'bin').mkdir(mode=0o700)
        (tmp_leg / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_leg / 'bin' / 'docker').chmod(0o700)
        proc_leg = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_leg, state_leg, gw_leg, live_leg,
                extra=(
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_leg_b}"\n'
                    f'COMPOSE_FILE="{dl_leg_b}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="wipe"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'prepare_host_volume_dirs() { :; }\n'
                    'dl06_write_scope_evidence() { :; }\n'
                    'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertEqual(proc_leg.returncode, 0, proc_leg.stdout + proc_leg.stderr)
        self.assertEqual(fc_leg_b.read_text(encoding='utf-8'), 'services:\n  fresh-b: {}\n')
        migrated_owner = json.loads((state_leg / '.dl07-final-compose.owner').read_text(encoding='utf-8'))
        self.assertEqual(migrated_owner.get('version'), 2)
        canon_leg_a = os.path.join(os.path.realpath(str(state_leg)), 'a.yml')
        canon_leg_b = os.path.join(os.path.realpath(str(state_leg)), 'b.yml')
        self.assertEqual(migrated_owner['entries'][canon_leg_a]['seq'], 5)
        self.assertEqual(migrated_owner['entries'][canon_leg_b]['seq'], 1)

    def test_dl07_supporting_file_copy_verification_rejects_truncation_and_same_size_corruption(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })
        for fault in ('truncate', 'same_size_corrupt', 'scope_labels_truncate', 'gateway_json_truncate'):
            with self.subTest(fault=fault):
                state_dir = self.base / f'supp-cp-{fault}-state'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(gw_dir, mode='storage-only', address='127.0.0.1:15433')
                prior_pg = (gw_dir / 'postgres.env').read_bytes()
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                dlwb_live = gw_dir / 'dlwb-override.yml'
                prior_dlwb = b'services:\n  mega2:\n    image: preseeded:1\n'
                dlwb_live.write_bytes(prior_dlwb)
                dlwb_live.chmod(0o600)
                scope_live = gw_dir / 'scope-labels.yml'
                prior_scope = b'services:\n  mega2:\n    labels:\n      prior: "1"\n'
                scope_live.write_bytes(prior_scope)
                scope_live.chmod(0o600)
                gw_json_live = gw_dir / 'gateway.json'
                prior_gw_json = b'{"services":{"nginx":{"labels":{"prior":"1"}}}}\n'
                gw_json_live.write_bytes(prior_gw_json)
                gw_json_live.chmod(0o600)

                tmp_dir = self.base / f'supp-cp-{fault}-tmp'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                (tmp_dir / 'dl06-labels.yml').write_text('services:\n  mega2:\n    labels:\n      next: "2"\n', encoding='utf-8')
                sec_tmp = self.base / f'supp-cp-{fault}-sectmp'
                sec_tmp.mkdir(mode=0o700)
                (tmp_dir / 'bin').mkdir(mode=0o700)
                (tmp_dir / 'bin' / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{final_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'if [[ "$*" == *" up "* || "$*" == *" up" ]]; then echo "DOCKER_UP_CALLED" >&2; exit 8; fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (tmp_dir / 'bin' / 'docker').chmod(0o700)

                if fault == 'truncate':
                    cp_hook = (
                        'cp() {\n'
                        '  if [[ "$1" == "$TMP_DIR/dlwb-override.published.yml" && "$2" == "$GATEWAY_DIR/.m2w.$$" ]]; then\n'
                        '    : > "$2"\n'
                        '    return 0\n'
                        '  fi\n'
                        '  command cp "$@"\n'
                        '}\n'
                    )
                    expected_err = 'Could not write images and ports override file'
                    access_val = 'local'
                elif fault == 'same_size_corrupt':
                    cp_hook = (
                        'cp() {\n'
                        '  if [[ "$1" == "$TMP_DIR/dlwb-override.published.yml" && "$2" == "$GATEWAY_DIR/.m2w.$$" ]]; then\n'
                        '    command cp "$@" || return $?\n'
                        '    command python3 -I -B -c \'import pathlib, sys\n'
                        'p = pathlib.Path(sys.argv[1])\n'
                        'b = bytearray(p.read_bytes())\n'
                        'b[0] = ord("X") if b[0] != ord("X") else ord("Y")\n'
                        'p.write_bytes(bytes(b))\' "$2"\n'
                        '    return 0\n'
                        '  fi\n'
                        '  command cp "$@"\n'
                        '}\n'
                    )
                    expected_err = 'Could not write images and ports override file'
                    access_val = 'local'
                elif fault == 'scope_labels_truncate':
                    cp_hook = (
                        'cp() {\n'
                        '  if [[ "$1" == "$TMP_DIR/dl06-labels.yml" && "$2" == "$GATEWAY_DIR/.m2w.$$" ]]; then\n'
                        '    : > "$2"\n'
                        '    return 0\n'
                        '  fi\n'
                        '  command cp "$@"\n'
                        '}\n'
                    )
                    expected_err = 'Could not write scope labels file'
                    access_val = 'local'
                else:
                    cp_hook = (
                        'cp() {\n'
                        '  if [[ "$1" == "$TMP_DIR/gateway-meta.json" && "$2" == "$GATEWAY_DIR/gateway.json.tmp.$$" ]]; then\n'
                        '    : > "$2"\n'
                        '    return 0\n'
                        '  fi\n'
                        '  command cp "$@"\n'
                        '}\n'
                    )
                    expected_err = 'Could not write Nginx gateway config'
                    access_val = 'external'

                hooks = (
                    f'SECURE_TMP_BASE="{sec_tmp}"\n'
                    f'ACCESS="{access_val}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() {\n'
                    '  if [[ "${1:-}" == gateway ]]; then\n'
                    '    printf \'{"services":{"nginx":{"labels":{"test":"ok"}}}}\\n\' > "$3"\n'
                    '  fi\n'
                    '  return 0\n'
                    '}\n'
                    'dlwb_prepare_override() {\n'
                    '  DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"\n'
                    '  printf "services:\\n  mega2:\\n    image: staged:2\\n" > "$DLWB_OVERRIDE_FILE"\n'
                    '}\n'
                    + cp_hook +
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                proc = subprocess.run(['bash', '-c', self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)], capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_err, proc.stderr)
                self.assertNotIn('DOCKER_UP_CALLED', proc.stderr)
                self.assertNotIn('Rollback incomplete', proc.stderr)
                self.assertNotIn('Publication rollback was incomplete', proc.stderr)
                self.assertEqual(dlwb_live.read_bytes(), prior_dlwb)
                self.assertEqual(scope_live.read_bytes(), prior_scope)
                self.assertEqual(gw_json_live.read_bytes(), prior_gw_json)
                self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg)
                self.assertEqual(live_compose.read_text(encoding='utf-8'), '{"services":{"prior":{"image":"keep"}}}')
                self.assertEqual(list(sec_tmp.glob('dl07-bak.*')), [])
                self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])

    def test_dl07_defer_cleanup_cleans_backup_and_runs_verify_only_after_dl26_restore(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })

        # (a) Post-DL-26-snapshot failure cleans up dl07-bak.* from SECURE_TMP_BASE.
        state_a = self.base / 'defer-clean-state'
        gw_a = state_a / 'secrets' / 'alpha'
        gw_a.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_a = (gw_a / 'postgres.env').read_bytes()
        live_a = gw_a / 'deploy-local.compose.yml'
        live_a.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_a.chmod(0o600)
        tmp_a = self.base / 'defer-clean-tmp'
        tmp_a.mkdir(mode=0o700)
        (tmp_a / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_a / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        sec_a = self.base / 'defer-clean-sectmp'
        sec_a.mkdir(mode=0o700)
        (tmp_a / 'bin').mkdir(mode=0o700)
        (tmp_a / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_a / 'bin' / 'docker').chmod(0o700)
        proc_a = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_a, state_a, gw_a, live_a,
                extra=(
                    f'SECURE_TMP_BASE="{sec_a}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    '  if [[ "$last" == */dlwb-override.yml ]]; then return 1; fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc_a.returncode, 0)
        self.assertIn('Could not write images and ports override file', proc_a.stderr)
        self.assertNotIn('Rollback incomplete', proc_a.stderr)
        self.assertEqual((gw_a / 'postgres.env').read_bytes(), prior_pg_a)
        self.assertEqual(list(sec_a.glob('dl07-bak.*')), [])
        self.assertEqual(list(state_a.glob('.dl07-recovery.*')), [])

        # (b) Tampering postgres.env after dl26_restore_published_overrides triggers --verify-only,
        # restores postgres.env, and reports "Publication rollback was incomplete; private recovery backup preserved at:".
        state_b = self.base / 'defer-tamper-state'
        gw_b = state_b / 'secrets' / 'alpha'
        gw_b.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_b, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_b = (gw_b / 'postgres.env').read_bytes()
        live_b = gw_b / 'deploy-local.compose.yml'
        live_b.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
        live_b.chmod(0o600)
        tmp_b = self.base / 'defer-tamper-tmp'
        tmp_b.mkdir(mode=0o700)
        (tmp_b / 'config.json').write_text('{}', encoding='utf-8')
        (tmp_b / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
        sec_b = self.base / 'defer-tamper-sectmp'
        sec_b.mkdir(mode=0o700)
        (tmp_b / 'bin').mkdir(mode=0o700)
        (tmp_b / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_b / 'bin' / 'docker').chmod(0o700)
        proc_b = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_b, state_b, gw_b, live_b,
                extra=(
                    f'SECURE_TMP_BASE="{sec_b}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    '_orig_dl26_restore=$(declare -f dl26_restore_published_overrides)\n'
                    'dl26_restore_published_overrides() {\n'
                    '  eval "${_orig_dl26_restore/dl26_restore_published_overrides/dl26_restore_published_overrides_real}"\n'
                    '  dl26_restore_published_overrides_real "$@"\n'
                    '  local rc=$?\n'
                    '  printf "POSTGRES_PASSWORD=tampered-post-dl26\\n" > "$GATEWAY_DIR/postgres.env"\n'
                    '  chmod 600 "$GATEWAY_DIR/postgres.env"\n'
                    '  return "$rc"\n'
                    '}\n'
                    'mv() {\n'
                    '  local last="" arg; for arg in "$@"; do last="$arg"; done\n'
                    '  if [[ "$last" == */dlwb-override.yml ]]; then return 1; fi\n'
                    '  command mv "$@"\n'
                    '}\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc_b.returncode, 0)
        self.assertIn('Publication rollback was incomplete; private recovery backup preserved at:', proc_b.stderr)
        self.assertEqual((gw_b / 'postgres.env').read_bytes(), prior_pg_b)
        self.assertEqual(list(sec_b.glob('dl07-bak.*')), [])
        self.assertEqual(len(list(state_b.glob('.dl07-recovery.*'))), 1, proc_b.stderr)

    def test_dl07_covering_ancestor_mounts_refuse_create_and_wipe(self):
        cases = (
            ('mega2', '/var/lib', ('mega2', 'HEAD'), b'ref: refs/heads/main\n'),
            ('mega2', '/var', ('lib', 'mega2', 'HEAD'), b'ref: refs/heads/main\n'),
            ('mega2', '/', ('var', 'lib', 'mega2', 'HEAD'), b'ref: refs/heads/main\n'),
            ('redis', '/', ('data', 'dump.rdb'), b'REDIS0011'),
        )
        for svc_name, target_mount, rel_parts, payload in cases:
            with self.subTest(service=svc_name, target=target_mount):
                host_root = self.base / f'anc-{svc_name}-{len(rel_parts)}'
                target_file = host_root.joinpath(*rel_parts)
                target_file.parent.mkdir(parents=True, mode=0o700)
                target_file.write_bytes(payload)

                for mount_kind in ('dict_bind', 'str_bind', 'driver_bind', 'driver_opaque'):
                    with self.subTest(mount_kind=mount_kind):
                        if mount_kind == 'dict_bind':
                            model = {
                                'services': {
                                    svc_name: {
                                        'volumes': [{'type': 'bind', 'source': str(host_root), 'target': target_mount}]
                                    }
                                }
                            }
                        elif mount_kind == 'str_bind':
                            model = {
                                'services': {
                                    svc_name: {'volumes': [f'{host_root}:{target_mount}:rw']}
                                }
                            }
                        elif mount_kind == 'driver_bind':
                            model = {
                                'volumes': {
                                    'anc_vol': {
                                        'driver': 'local',
                                        'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(host_root)},
                                    }
                                },
                                'services': {
                                    svc_name: {
                                        'volumes': [{'type': 'volume', 'source': 'anc_vol', 'target': target_mount}]
                                    }
                                },
                            }
                        else:
                            model = {
                                'volumes': {'anc_vol': {'driver': 'custom-storage'}},
                                'services': {
                                    svc_name: {
                                        'volumes': [{'type': 'volume', 'source': 'anc_vol', 'target': target_mount}]
                                    }
                                },
                            }
                        model_json = self.base / f'anc-{svc_name}-{len(rel_parts)}-{mount_kind}.json'
                        model_json.write_text(json.dumps(model), encoding='utf-8')
                        for action in ('create', 'wipe'):
                            sec_root = self.base / 'secrets' / f'anc-{svc_name}-{len(rel_parts)}-{mount_kind}-{action}'
                            cand = self.base / f'anc-cand-{svc_name}-{len(rel_parts)}-{mount_kind}-{action}.yml'
                            stg = self.base / f'anc-stg-{svc_name}-{len(rel_parts)}-{mount_kind}-{action}'
                            with self.subTest(action=action), patch.object(sm, 'quiet', return_value=''):
                                with self.assertRaises(sm.Refusal) as ctx_pre:
                                    sm.preflight([
                                        str(sec_root), 'storage-only', 'postgres:5432', action,
                                        '', '', str(model_json), str(cand),
                                    ])
                                self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                                with self.assertRaises(sm.Refusal) as ctx_stg:
                                    sm.stage_candidate([
                                        str(sec_root), 'storage-only', 'postgres:5432', action,
                                        '', '', str(model_json), str(cand), str(stg),
                                    ])
                                self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                                with self.assertRaises(sm.Refusal) as ctx_wiz:
                                    sm.wizard([
                                        str(sec_root), 'storage-only', 'postgres:5432', action,
                                        '', '', str(model_json), str(cand),
                                    ])
                                self.assertEqual(ctx_wiz.exception.code, 'UNMANAGED_VOLUME')
                                if action == 'wipe':
                                    with self.assertRaises(sm.Refusal) as ctx_sw:
                                        sm.stage_wipe([
                                            str(stg), 'storage-only', 'postgres:5432',
                                            '', '', str(model_json), str(cand),
                                        ])
                                    self.assertEqual(ctx_sw.exception.code, 'UNMANAGED_VOLUME')
                            self.assertFalse(sec_root.exists())
                            self.assertFalse(cand.exists())

        # Sibling subtree populated under covering mount while target data dir is absent stays allowed,
        # and intermediate symlink under covering mount raises UNSAFE_BIND.
        sib_root = self.base / 'anc-sibling-only'
        (sib_root / 'other').mkdir(parents=True, mode=0o700)
        (sib_root / 'other' / 'marker').write_text('keep\n', encoding='utf-8')
        sib_model = {
            'services': {
                'mega2': {
                    'volumes': [
                        {'type': 'bind', 'source': str(sib_root), 'target': '/var/lib'},
                        {'type': 'bind', 'source': str(sib_root / 'other'), 'target': '/etc/mega2/config.toml'},
                    ]
                }
            }
        }
        self.assertFalse(sm.retained_mounts(sib_model))
        sib_json = self.base / 'anc-sibling.json'
        sib_json.write_text(json.dumps(sib_model), encoding='utf-8')
        sib_sec = self.base / 'secrets' / 'anc-sibling'
        sib_cand = self.base / 'anc-sibling-cand.yml'
        sib_stg = self.base / 'anc-sibling-stg'
        with patch.object(sm, 'quiet', return_value=''):
            sm.preflight([str(sib_sec), 'storage-only', 'postgres:5432', 'create', '', '', str(sib_json), str(sib_cand)])
            sm.stage_candidate([str(sib_sec), 'storage-only', 'postgres:5432', 'create', '', '', str(sib_json), str(sib_cand), str(sib_stg)])
        self.assertTrue(sib_cand.is_file())

        sym_real = self.base / 'anc-sym-target'
        sym_real.mkdir(mode=0o700)
        sym_parent = self.base / 'anc-sym-parent'
        sym_parent.mkdir(mode=0o700)
        (sym_parent / 'lib').symlink_to(sym_real)
        sym_model = {
            'services': {
                'mega2': {'volumes': [{'type': 'bind', 'source': str(sym_parent), 'target': '/var'}]}
            }
        }
        with self.assertRaises(sm.Refusal) as ctx_sym:
            sm.retained_mounts(sym_model)
        self.assertEqual(ctx_sym.exception.code, 'UNSAFE_BIND')

    def test_dl07_volume_subpath_local_bind_refuses_and_controls(self):
        # 1. Populated /fixture/tenant/mega2/HEAD with device=/fixture + volume.subpath=tenant
        #    refuses UNMANAGED_VOLUME for both create and wipe, matching device=/fixture/tenant control.
        fixture = self.base / 'subpath-fixture'
        tenant_dir = fixture / 'tenant'
        head_file = tenant_dir / 'mega2' / 'HEAD'
        head_file.parent.mkdir(parents=True, mode=0o700)
        head_file.write_bytes(b'ref: refs/heads/main\n')

        def _make_subpath_model(device_path, subpath_spec=None, *, target='/var/lib', service='mega2'):
            vol_mount = {'type': 'volume', 'source': 'data_vol', 'target': target}
            if subpath_spec is not None:
                vol_mount['volume'] = subpath_spec
            return {
                'volumes': {
                    'data_vol': {
                        'driver': 'local',
                        'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(device_path)},
                    }
                },
                'services': {service: {'volumes': [vol_mount]}},
            }

        populated_models = (
            ('subpath_tenant', _make_subpath_model(fixture, {'subpath': 'tenant'})),
            ('subpath_trailing_slash', _make_subpath_model(fixture, {'subpath': 'tenant/'})),
            ('subpath_postgres_root', _make_subpath_model(fixture, {'subpath': 'tenant'}, target='/var/lib/postgresql', service='postgres')),
            ('control_direct_device', _make_subpath_model(tenant_dir)),
        )
        for label, model in populated_models:
            with self.subTest(label=label):
                self.assertTrue(sm.retained_mounts(model))
                model_json = self.base / f'subpath-{label}.json'
                model_json.write_text(json.dumps(model), encoding='utf-8')
                for action in ('create', 'wipe'):
                    sec_root = self.base / 'secrets' / f'subpath-{label}-{action}'
                    cand = self.base / f'subpath-cand-{label}-{action}.yml'
                    stg = self.base / f'subpath-stg-{label}-{action}'
                    with self.subTest(action=action), patch.object(sm, 'quiet', return_value=''):
                        with self.assertRaises(sm.Refusal) as ctx_pre:
                            sm.preflight([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand),
                            ])
                        self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                        with self.assertRaises(sm.Refusal) as ctx_stg:
                            sm.stage_candidate([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand), str(stg),
                            ])
                        self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                        with self.assertRaises(sm.Refusal) as ctx_wiz:
                            sm.wizard([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand),
                            ])
                        self.assertEqual(ctx_wiz.exception.code, 'UNMANAGED_VOLUME')
                        if action == 'wipe':
                            with self.assertRaises(sm.Refusal) as ctx_sw:
                                sm.stage_wipe([
                                    str(stg), 'storage-only', 'postgres:5432',
                                    '', '', str(model_json), str(cand),
                                ])
                            self.assertEqual(ctx_sw.exception.code, 'UNMANAGED_VOLUME')
                    self.assertFalse(sec_root.exists())
                    self.assertFalse(cand.exists())
                    self.assertEqual(list(stg.glob('*')) if stg.exists() else [], [])

        # 2. Clean empty /fixture/tenant succeeds for both volume.subpath=tenant and control device=/fixture/tenant.
        clean_fixture = self.base / 'subpath-clean-fixture'
        clean_tenant = clean_fixture / 'tenant'
        clean_tenant.mkdir(parents=True, mode=0o700)
        (clean_tenant / 'unrelated').mkdir(mode=0o700)
        (clean_tenant / 'unrelated' / 'keep').write_text('ok\n', encoding='utf-8')
        clean_models = (
            ('clean_subpath', _make_subpath_model(clean_fixture, {'subpath': 'tenant'})),
            ('clean_subpath_nocopy', _make_subpath_model(clean_fixture, {'subpath': 'tenant', 'nocopy': True})),
            ('clean_control_direct', _make_subpath_model(clean_tenant)),
            ('clean_nocopy_no_subpath', _make_subpath_model(clean_tenant, {'nocopy': True})),
        )
        for label, model in clean_models:
            with self.subTest(clean=label):
                self.assertFalse(sm.retained_mounts(model))
                model_json = self.base / f'subpath-{label}.json'
                model_json.write_text(json.dumps(model), encoding='utf-8')
                for action in ('create', 'wipe'):
                    sec_root = self.base / 'secrets' / f'subpath-{label}-{action}'
                    cand = self.base / f'subpath-cand-{label}-{action}.yml'
                    stg = self.base / f'subpath-stg-{label}-{action}'
                    with self.subTest(action=action), patch.object(sm, 'quiet', return_value=''):
                        sm.preflight([
                            str(sec_root), 'storage-only', 'postgres:5432', action,
                            '', '', str(model_json), str(cand),
                        ])
                        sm.stage_candidate([
                            str(sec_root), 'storage-only', 'postgres:5432', action,
                            '', '', str(model_json), str(cand), str(stg),
                        ])
                        sm.verify_staged([
                            str(sec_root), 'storage-only', 'postgres:5432', action,
                            '', '', str(model_json), str(cand), str(stg),
                        ])
                    self.assertTrue(cand.is_file())
                    self.assertFalse(sec_root.exists())

        # 3. Invalid, escaping, non-string, absolute, control-char, or unresolvable subpath fails closed.
        invalid_subpaths = (
            '../escape',
            'tenant/../other',
            'tenant/..',
            '..',
            '.',
            './tenant',
            'tenant/./sub',
            '/etc',
            '/',
            '',
            '   ',
            'tenant//sub',
            'tenant\\sub',
            'tenant\x00bad',
            'tenant\nbad',
            None,
            123,
            True,
            ['tenant'],
            'missing_dir',
        )
        invalid_models = [
            (f'bad_subpath_{idx}', _make_subpath_model(clean_fixture, {'subpath': bad}))
            for idx, bad in enumerate(invalid_subpaths)
        ]
        invalid_models.extend([
            ('non_dict_volume_obj', _make_subpath_model(clean_fixture, 'tenant')),
            ('undeclared_volume_key', {
                'services': {
                    'mega2': {
                        'volumes': [{'type': 'volume', 'source': 'undeclared', 'target': '/var/lib', 'volume': {'subpath': 'tenant'}}]
                    }
                }
            }),
            ('bind_with_volume_subpath', {
                'services': {
                    'mega2': {
                        'volumes': [{'type': 'bind', 'source': str(clean_fixture), 'target': '/var/lib', 'volume': {'subpath': 'tenant'}}]
                    }
                }
            }),
            ('tmpfs_with_volume_subpath', {
                'volumes': {'tmp_vol': {'driver': 'local', 'driver_opts': {'type': 'tmpfs', 'device': 'tmpfs'}}},
                'services': {'mega2': {'volumes': [{'type': 'volume', 'source': 'tmp_vol', 'target': '/var/lib', 'volume': {'subpath': 'tenant'}}]}},
            }),
        ])
        for label, bad_model in invalid_models:
            with self.subTest(invalid=label):
                self.assertTrue(sm.retained_mounts(bad_model))
                bad_json = self.base / f'subpath-{label}.json'
                bad_json.write_text(json.dumps(bad_model), encoding='utf-8')
                for action in ('create', 'wipe'):
                    sec_root = self.base / 'secrets' / f'subpath-{label}-{action}'
                    cand = self.base / f'subpath-cand-{label}-{action}.yml'
                    stg = self.base / f'subpath-stg-{label}-{action}'
                    with patch.object(sm, 'quiet', return_value=''):
                        with self.assertRaises(sm.Refusal) as ctx_pre:
                            sm.preflight([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(bad_json), str(cand),
                            ])
                        self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                        with self.assertRaises(sm.Refusal) as ctx_stg:
                            sm.stage_candidate([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(bad_json), str(cand), str(stg),
                            ])
                        self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                    self.assertFalse(sec_root.exists())
                    self.assertFalse(cand.exists())

        # Symlink subpath inside local bind device raises UNSAFE_BIND; $$ decodes literally; unresolved $VAR raises CREDENTIAL_CONFLICT.
        sym_tenant = clean_fixture / 'sym-tenant'
        sym_tenant.symlink_to(clean_tenant)
        with self.assertRaises(sm.Refusal) as ctx_sym_sub:
            sm.retained_mounts(_make_subpath_model(clean_fixture, {'subpath': 'sym-tenant'}))
        self.assertEqual(ctx_sym_sub.exception.code, 'UNSAFE_BIND')

        dollar_tenant = clean_fixture / 'tenant-$1'
        (dollar_tenant / 'mega2').mkdir(parents=True, mode=0o700)
        (dollar_tenant / 'mega2' / 'HEAD').write_bytes(b'ref: refs/heads/main\n')
        self.assertTrue(sm.retained_mounts(_make_subpath_model(clean_fixture, {'subpath': 'tenant-$$1'})))
        with self.assertRaises(sm.Refusal) as ctx_var_sub:
            sm.retained_mounts(_make_subpath_model(clean_fixture, {'subpath': '${TENANT_SUB}'}))
        self.assertEqual(ctx_var_sub.exception.code, 'CREDENTIAL_CONFLICT')

        # 4. End-to-end apply_stack regression: create & wipe refuse BEFORE credential generation, gateway removal, or down -v.
        base_services = {
            'postgres': {'image': 'postgres:18.7-alpine3.24'},
            'redis': {'image': 'redis:8.10.1-alpine3.23'},
            'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
            'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
        }
        e2e_cases = (
            ('subpath_populated', fixture, {'subpath': 'tenant'}, True),
            ('control_direct_populated', tenant_dir, None, True),
            ('subpath_clean', clean_fixture, {'subpath': 'tenant'}, False),
            ('invalid_subpath', clean_fixture, {'subpath': '../escape'}, True),
        )
        for case_name, dev_path, subpath_spec, should_refuse in e2e_cases:
            vol_mount = {'type': 'volume', 'source': 'data_vol', 'target': '/var/lib'}
            if subpath_spec is not None:
                vol_mount['volume'] = subpath_spec
            model_doc = {
                'volumes': {
                    'data_vol': {
                        'driver': 'local',
                        'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(dev_path)},
                    }
                },
                'services': dict(base_services, mega2={'image': 'genedna/mega2:latest', 'volumes': [vol_mount]}),
            }
            model_str = json.dumps(model_doc)
            for action in ('create', 'wipe'):
                with self.subTest(e2e=case_name, action=action):
                    state_dir = self.base / f'subpath-e2e-{case_name}-{action}-state'
                    gw_dir = state_dir / 'secrets' / 'alpha'
                    live_compose = gw_dir / 'deploy-local.compose.yml'
                    tmp_dir = self.base / f'subpath-e2e-{case_name}-{action}-tmp'
                    tmp_dir.mkdir(mode=0o700)
                    (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                    (tmp_dir / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
                    sec_tmp = self.base / f'subpath-e2e-{case_name}-{action}-sectmp'
                    sec_tmp.mkdir(mode=0o700)
                    docker_log = tmp_dir / 'docker.log'
                    gw_rm_log = tmp_dir / 'gw_rm.log'
                    (tmp_dir / 'bin').mkdir(mode=0o700)
                    (tmp_dir / 'bin' / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        f"  printf '%s\\n' '{model_str}'\n"
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$*" == *"volume ls"* ]]; then\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (tmp_dir / 'bin' / 'docker').chmod(0o700)
                    hooks = (
                        f'SECURE_TMP_BASE="{sec_tmp}"\n'
                        'MODE="storage"\n'
                        f'VOLUME_ACTION="{action}"\n'
                        'make_tmp\n'
                        'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                        'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                        'TUI_LOG="$TMP_DIR/tui.log"\n'
                        'trap cleanup_tmp EXIT\n'
                        'run_py() { return 0; }\n'
                        'dl26_acquire_compose_base_lock() { return 0; }\n'
                        'prepare_host_volume_dirs() { :; }\n'
                        'dl06_write_scope_evidence() { :; }\n'
                        'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                        f'remove_our_gateway() {{ printf "CALLED\\n" >> "{gw_rm_log}"; return 0; }}\n'
                        'apply_stack\n'
                    )
                    proc = subprocess.run(
                        ['bash', '-c', self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)],
                        capture_output=True, text=True,
                    )
                    docker_calls = docker_log.read_text(encoding='utf-8') if docker_log.exists() else ''
                    if should_refuse:
                        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        self.assertIn('preflight failed', proc.stderr)
                        self.assertFalse(gw_rm_log.exists(), 'remove_our_gateway must not run on refusal')
                        self.assertNotIn('down -v', docker_calls)
                        self.assertEqual(list(gw_dir.glob('*.env')) if gw_dir.exists() else [], [])
                        self.assertFalse(live_compose.exists())
                    else:
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        self.assertEqual((gw_dir / 'postgres.env').exists(), True)
                        self.assertEqual(action == 'wipe', 'down -v' in docker_calls)

    def test_dl07_compose_dollar_decoding_and_interpolation_refusal_vs_literal_cli(self):
        pop_dir = self.base / 'cache-$DATA'
        pop_dir.mkdir(mode=0o700)
        (pop_dir / 'dump.rdb').write_bytes(b'REDIS0011')
        escaped_src = str(pop_dir).replace('$', '$$')
        self.assertIn('$$DATA', escaped_src)
        self.assertFalse((self.base / 'cache-$$DATA').exists())

        compose_variants = (
            ('dict_bind', {'services': {'redis': {'volumes': [{'type': 'bind', 'source': escaped_src, 'target': '/data'}]}}}),
            ('str_bind', {'services': {'redis': {'volumes': [f'{escaped_src}:/data']}}}),
            (
                'driver_device',
                {
                    'volumes': {
                        'rd_data': {
                            'driver': 'local',
                            'driver_opts': {'type': 'none', 'o': 'bind', 'device': escaped_src},
                        }
                    },
                    'services': {'redis': {'volumes': [{'type': 'volume', 'source': 'rd_data', 'target': '/data'}]}},
                },
            ),
        )
        for kind, model in compose_variants:
            with self.subTest(kind=kind):
                self.assertTrue(sm.retained_mounts(model))
                model_json = self.base / f'dollar-{kind}.json'
                model_json.write_text(json.dumps(model), encoding='utf-8')
                for action in ('create', 'wipe'):
                    sec_root = self.base / 'secrets' / f'dollar-{kind}-{action}'
                    cand = self.base / f'dollar-cand-{kind}-{action}.yml'
                    stg = self.base / f'dollar-stg-{kind}-{action}'
                    with self.subTest(action=action), patch.object(sm, 'quiet', return_value=''):
                        with self.assertRaises(sm.Refusal) as ctx_pre:
                            sm.preflight([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand),
                            ])
                        self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                        with self.assertRaises(sm.Refusal) as ctx_stg:
                            sm.stage_candidate([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand), str(stg),
                            ])
                        self.assertEqual(ctx_stg.exception.code, 'UNMANAGED_VOLUME')
                        with self.assertRaises(sm.Refusal) as ctx_wiz:
                            sm.wizard([
                                str(sec_root), 'storage-only', 'postgres:5432', action,
                                '', '', str(model_json), str(cand),
                            ])
                        self.assertEqual(ctx_wiz.exception.code, 'UNMANAGED_VOLUME')
                        if action == 'wipe':
                            with self.assertRaises(sm.Refusal) as ctx_sw:
                                sm.stage_wipe([
                                    str(stg), 'storage-only', 'postgres:5432',
                                    '', '', str(model_json), str(cand),
                                ])
                            self.assertEqual(ctx_sw.exception.code, 'UNMANAGED_VOLUME')
                    self.assertFalse(sec_root.exists())
                    self.assertFalse(cand.exists())

        # Unresolved $VAR and ${...} in Compose bind sources or driver_opts.device must refuse.
        unresolved_models = (
            {'services': {'redis': {'volumes': [{'type': 'bind', 'source': '/tmp/${REDIS_DATA}', 'target': '/data'}]}}},
            {'services': {'redis': {'volumes': ['/tmp/$REDIS_DATA:/data']}}},
            {
                'volumes': {
                    'rd_data': {
                        'driver': 'local',
                        'driver_opts': {'type': 'none', 'o': 'bind', 'device': '/tmp/${PG_DATA}'},
                    }
                },
                'services': {'postgres': {'volumes': [{'type': 'volume', 'source': 'rd_data', 'target': '/var/lib/postgresql'}]}},
            },
        )
        for idx, bad_model in enumerate(unresolved_models):
            with self.subTest(idx=idx):
                with self.assertRaises(sm.Refusal) as ctx_unres:
                    sm.retained_mounts(bad_model)
                self.assertEqual(ctx_unres.exception.code, 'CREDENTIAL_CONFLICT')

        # Literal CLI paths (pgdata/rustfs) must NOT decode $$ -> $.
        cli_single = self.base / 'cli-$DATA'
        cli_single.mkdir(mode=0o700)
        (cli_single / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        cli_double = self.base / 'cli-$$DATA'
        self.assertFalse(sm.retained(str(cli_double)))
        cli_double.mkdir(mode=0o700)
        (cli_double / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        self.assertTrue(sm.retained(str(cli_double)))
        with self.assertRaises(sm.Refusal) as ctx_cli:
            sm.ensure_project_secrets(self.base / 'secrets' / 'cli-literal', pgdata=str(cli_double))
        self.assertEqual(ctx_cli.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_storage_only_completeness_and_dsn_db_identity_preserved(self):
        # 1. Missing mandatory key or missing file across the 4 storage-only env files refuses with UNMANAGED_VOLUME.
        for mutation in ('drop_mega2_db', 'drop_rustfs_init_secret', 'unlink_rustfs_init', 'unlink_mega2'):
            with self.subTest(mutation=mutation):
                root = self.base / 'secrets' / f'st-{mutation}'
                sm.ensure_project_secrets(root, mode='storage-only', address='127.0.0.1:15433')
                if mutation == 'drop_mega2_db':
                    mega2_path = root / 'mega2.env'
                    kept_lines = [
                        line for line in sm.read_private(mega2_path).splitlines()
                        if not line.startswith('MEGA_DATABASE__DB_URL=')
                    ]
                    sm.atomic_write(mega2_path, '\n'.join(kept_lines) + '\n')
                elif mutation == 'drop_rustfs_init_secret':
                    ri_path = root / 'rustfs-init.env'
                    kept_lines = [
                        line for line in sm.read_private(ri_path).splitlines()
                        if not line.startswith('RUSTFS_SECRET_KEY=')
                    ]
                    sm.atomic_write(ri_path, '\n'.join(kept_lines) + '\n')
                elif mutation == 'unlink_rustfs_init':
                    (root / 'rustfs-init.env').unlink()
                else:
                    (root / 'mega2.env').unlink()
                before_bytes = {p.name: p.read_bytes() for p in sorted(root.iterdir())}

                with self.assertRaises(sm.Refusal) as ctx_ens:
                    sm.ensure_project_secrets(root, mode='storage-only', existing=True, address='127.0.0.1:15433')
                self.assertEqual(ctx_ens.exception.code, 'UNMANAGED_VOLUME')
                with patch.object(sm, 'inspect_volumes', return_value=True):
                    with self.assertRaises(sm.Refusal) as ctx_pre:
                        sm.preflight([str(root), 'storage-only', '127.0.0.1:15433', 'keep', '', '', ''])
                    self.assertEqual(ctx_pre.exception.code, 'UNMANAGED_VOLUME')
                self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before_bytes)

        # 2. local_dsn_matches enforces database identity when specified, while allowing port changes.
        self.assertTrue(sm.local_dsn_matches('postgres://mega2:pw@127.0.0.1:15433/mega2', 'pw', database='mega2'))
        self.assertTrue(sm.local_dsn_matches('postgres://mega2:pw@127.0.0.1:25433/mega2', 'pw', database='mega2'))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pw@127.0.0.1:15433/postgres', 'pw', database='mega2'))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pw@127.0.0.1:15433/megaui', 'pw', database='mega2'))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pw@127.0.0.1:15433', 'pw', database='mega2'))

        # 3. Wrong DB suffix in storage-only (mega2.env /mega2 -> /postgres) or megaui refuses with CREDENTIAL_CONFLICT.
        st_bad_db = self.base / 'secrets' / 'st-bad-db'
        st_creds = sm.ensure_project_secrets(st_bad_db, mode='storage-only', address='127.0.0.1:15433')
        pg_pw = st_creds['postgres']['POSTGRES_PASSWORD']
        bad_mega2_env = dict(st_creds['mega2'])
        bad_mega2_env['MEGA_DATABASE__DB_URL'] = sm.pg_dsn(pg_pw, 'postgres', '127.0.0.1:15433')
        sm.atomic_write(
            st_bad_db / 'mega2.env',
            ''.join(f'{k}={v}\n' for k, v in sorted(bad_mega2_env.items())),
        )
        before_st_bad = {p.name: p.read_bytes() for p in sorted(st_bad_db.iterdir())}
        with self.assertRaises(sm.Refusal) as ctx_st_db:
            sm.ensure_project_secrets(st_bad_db, mode='storage-only', existing=True, address='127.0.0.1:15433')
        self.assertEqual(ctx_st_db.exception.code, 'CREDENTIAL_CONFLICT')
        with patch.object(sm, 'inspect_volumes', return_value=True):
            with self.assertRaises(sm.Refusal) as ctx_st_pre:
                sm.preflight([str(st_bad_db), 'storage-only', '127.0.0.1:15433', 'keep', '', '', ''])
            self.assertEqual(ctx_st_pre.exception.code, 'CREDENTIAL_CONFLICT')
        self.assertEqual({p.name: p.read_bytes() for p in sorted(st_bad_db.iterdir())}, before_st_bad)

        # Megaui per-service DB identity mismatches (megaui-next -> /mega2, website-db-init admin -> /megaui).
        for svc_file, env_key, wrong_db in (
            ('megaui-next.env', 'DATABASE_URL', 'mega2'),
            ('website-db-init.env', 'DATABASE_ADMIN_URL', 'megaui'),
        ):
            with self.subTest(svc_file=svc_file, env_key=env_key):
                mg_root = self.base / 'secrets' / f'mg-bad-{svc_file}'
                mg_creds = sm.ensure_project_secrets(mg_root, mode='megaui', address='127.0.0.1:15433')
                mg_pw = mg_creds['postgres']['POSTGRES_PASSWORD']
                svc_key = svc_file[:-4]
                updated = dict(mg_creds[svc_key])
                updated[env_key] = sm.pg_dsn(mg_pw, wrong_db, '127.0.0.1:15433')
                sm.atomic_write(mg_root / svc_file, ''.join(f'{k}={v}\n' for k, v in sorted(updated.items())))
                before_mg = {p.name: p.read_bytes() for p in sorted(mg_root.iterdir())}
                with self.assertRaises(sm.Refusal) as ctx_mg_db:
                    sm.ensure_project_secrets(mg_root, mode='megaui', existing=True, address='127.0.0.1:15433')
                self.assertEqual(ctx_mg_db.exception.code, 'CREDENTIAL_CONFLICT')
                self.assertEqual({p.name: p.read_bytes() for p in sorted(mg_root.iterdir())}, before_mg)

        # 4. Supported port change on keep succeeds and preserves credentials while updating address.
        port_root = self.base / 'secrets' / 'st-port-change'
        before_port = sm.ensure_project_secrets(port_root, mode='storage-only', address='127.0.0.1:15433')
        after_port = sm.ensure_project_secrets(port_root, mode='storage-only', existing=True, address='127.0.0.1:25433')
        self.assertEqual(after_port['postgres'], before_port['postgres'])
        self.assertEqual(after_port['rustfs'], before_port['rustfs'])
        self.assertEqual(
            after_port['mega2']['MEGA_DATABASE__DB_URL'],
            sm.pg_dsn(before_port['postgres']['POSTGRES_PASSWORD'], 'mega2', '127.0.0.1:25433'),
        )
        self.assertEqual(
            sm.read_env(port_root / 'mega2.env')['MEGA_DATABASE__DB_URL'],
            after_port['mega2']['MEGA_DATABASE__DB_URL'],
        )

    def test_dl07_saved_compose_json_bind_dollar_roundtrip_all_roles(self):
        role_targets = (
            ('postgres', '/var/lib/postgresql', 'VOL_DIR_POSTGRES', 'DL_VOL_POSTGRES'),
            ('rustfs', '/data', 'VOL_DIR_RUSTFS', 'DL_VOL_RUSTFS'),
            ('redis', '/data', 'VOL_DIR_REDIS', 'DL_VOL_REDIS'),
            ('mega2', '/var/lib/mega2', 'VOL_DIR_MEGA2', 'DL_VOL_MEGA2'),
        )
        vol_dirs = {}
        for role, _target, _choice_key, _dl_key in role_targets:
            vdir = self.base / role / 'vol-$DATA'
            vdir.mkdir(parents=True, mode=0o700)
            vol_dirs[role] = vdir

        def _make_saved_doc(escaped_sources, *, short_syntax=False):
            services = {}
            for role, target_path, _choice_key, _dl_key in role_targets:
                src = escaped_sources[role]
                if short_syntax:
                    vol_entry = f'{src}:{target_path}'
                else:
                    vol_entry = {'type': 'bind', 'source': src, 'target': target_path}
                services[role] = {'volumes': [vol_entry]}
            services['mega2'].update({
                'image': 'genedna/mega2:latest',
                'network_mode': 'host',
                'command': ['service', 'http', '--host', '0.0.0.0', '-p', '9000'],
                'environment': {'MEGA_OCI__ENABLED': 'true', 'MEGA_ARTIFACTS__ENABLED': 'true'},
            })
            return {'services': services}

        def _read_choices(compose_path):
            buf = io.BytesIO()
            wrapper = io.TextIOWrapper(buf, encoding='utf-8')
            with patch.object(sys, 'stdout', wrapper):
                app.load_choices(str(compose_path), 'storage')
                wrapper.flush()
            raw_parts = buf.getvalue().split(b'\x00')[:-1]
            return {raw_parts[i].decode(): raw_parts[i + 1].decode() for i in range(0, len(raw_parts), 2)}

        escaped_map = {role: str(vdir).replace('$', '$$') for role, vdir in vol_dirs.items()}
        for role, esc in escaped_map.items():
            self.assertIn('vol-$$DATA', esc)
            self.assertFalse((self.base / role / 'vol-$$DATA').exists())

        saved_json = self.base / 'saved-round1.compose.yml'
        saved_json.write_text(json.dumps(_make_saved_doc(escaped_map)), encoding='utf-8')
        saved_short_json = self.base / 'saved-short.compose.yml'
        saved_short_json.write_text(json.dumps(_make_saved_doc(escaped_map, short_syntax=True)), encoding='utf-8')

        # 1. load_choices decodes $$ -> $ once across all 4 roles, and _override_has_bind matches vol-$DATA.
        choices_1 = _read_choices(saved_json)
        for role, _target, choice_key, _dl_key in role_targets:
            with self.subTest(phase='round1', role=role):
                self.assertEqual(choices_1[choice_key], str(vol_dirs[role]))
                self.assertTrue(compose_gen._override_has_bind(saved_json, role, str(vol_dirs[role])))
                self.assertTrue(compose_gen._override_has_bind(saved_short_json, role, str(vol_dirs[role])))
                self.assertFalse(compose_gen._override_has_bind(saved_json, role, escaped_map[role]))

        # 2. Second save/load cycle must NOT double-escape to vol-$$$$DATA.
        override_yml = self.base / 'dlwb-override.yml'
        env_vars = {
            'DL_PLATFORM': 'linux',
            'DL_MODE': 'storage',
            'DL_ACCESS_SCOPE': 'local',
            'DL_SSH_ENABLED': 'false',
            'DL_PORT_MEGA2': '9000',
            'DL_OCI_ENABLED': 'true',
            'DL_ARTIFACTS_ENABLED': 'true',
        }
        for _role, _target, choice_key, dl_key in role_targets:
            env_vars[dl_key] = choices_1[choice_key]

        with patch.dict(os.environ, env_vars):
            out_buf = io.StringIO()
            with patch.object(sys, 'stdout', out_buf):
                rc = app.cmd_build_override(str(saved_json), str(override_yml))
        self.assertEqual(rc, 0)
        override_text = override_yml.read_text(encoding='utf-8')
        self.assertNotIn('$$$$DATA', override_text)

        # Parse emitted YAML scalar sources as Compose does (preserving single $$ escape in JSON model)
        # and verify _override_has_bind on both YAML override and second saved JSON, plus second load_choices.
        emitted_sources = {}
        cur_role = None
        for line in override_text.splitlines():
            stripped = line.strip()
            if line.startswith('  ') and not line.startswith('    ') and stripped.endswith(':'):
                cur_role = stripped[:-1]
            elif cur_role in vol_dirs and stripped.startswith('source: '):
                emitted_sources[cur_role] = json.loads(stripped.split('source: ', 1)[1])
        self.assertEqual(set(emitted_sources), {'postgres', 'rustfs', 'redis', 'mega2'})

        saved_json_2 = self.base / 'saved-round2.compose.yml'
        saved_json_2.write_text(json.dumps(_make_saved_doc(emitted_sources)), encoding='utf-8')
        choices_2 = _read_choices(saved_json_2)
        for role, _target, choice_key, _dl_key in role_targets:
            with self.subTest(phase='round2', role=role):
                self.assertEqual(emitted_sources[role], escaped_map[role])
                self.assertNotIn('$$$$', emitted_sources[role])
                self.assertEqual(choices_2[choice_key], str(vol_dirs[role]))
                self.assertTrue(compose_gen._override_has_bind(override_yml, role, str(vol_dirs[role])))
                self.assertTrue(compose_gen._override_has_bind(saved_json_2, role, str(vol_dirs[role])))

        # 3. Literal CLI paths with $$ remain untouched (no $$ -> $ decoding on CLI inputs).
        cli_pg = self.base / 'cli-pg-$$DATA'
        cli_rustfs = self.base / 'cli-rustfs-$$DATA'
        cli_pg.mkdir(mode=0o700)
        cli_rustfs.mkdir(mode=0o700)
        (cli_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        (cli_rustfs / 'obj').write_bytes(b'data')
        self.assertEqual(app.normalize_volume_dir_value(str(cli_pg)), str(cli_pg))
        self.assertEqual(app.normalize_volume_dir_value(str(cli_rustfs)), str(cli_rustfs))
        self.assertFalse((self.base / 'cli-pg-$DATA').exists())
        self.assertFalse((self.base / 'cli-rustfs-$DATA').exists())

        cfg_out = io.StringIO()
        cfg_rc = app.cli_main(
            [
                '--mode=storage-only',
                '--set', f'paths.postgres_dir={cli_pg}',
                '--set', f'paths.rustfs_dir={cli_rustfs}',
                '--print-config',
            ],
            environ={'HOME': str(self.home)},
            stdout=cfg_out,
            stderr=io.StringIO(),
        )
        self.assertEqual(cfg_rc, 0)
        parsed_cfg = json.loads(cfg_out.getvalue())
        self.assertEqual(parsed_cfg['values']['paths.postgres_dir'], str(cli_pg))
        self.assertEqual(parsed_cfg['values']['paths.rustfs_dir'], str(cli_rustfs))

        for kw in ({'pgdata': str(cli_pg)}, {'rustfs': str(cli_rustfs)}):
            with self.subTest(kw=kw), self.assertRaises(sm.Refusal) as ctx_lit:
                sm.ensure_project_secrets(self.base / 'secrets' / f'lit-{next(iter(kw))}', **kw)
            self.assertEqual(ctx_lit.exception.code, 'UNMANAGED_VOLUME')

    def test_dl07_pre_wipe_conflict_refuses_before_gateway_removal(self):
        final_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        })
        state_dir = self.base / 'prewipe-gw-state'
        gw_a = state_dir / 'secrets' / 'alpha'
        gw_b = state_dir / 'secrets' / 'beta'
        gw_a.mkdir(parents=True, mode=0o700)
        gw_b.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_a, mode='storage-only', address='127.0.0.1:15433')
        prior_pg_a = (gw_a / 'postgres.env').read_bytes()
        live_a = gw_a / 'deploy-local.compose.yml'
        live_a.write_text('{"services":{"prior":{"image":"keep-a"}}}', encoding='utf-8')
        live_a.chmod(0o600)
        live_b = gw_b / 'deploy-local.compose.yml'
        fc_shared = state_dir / 'shared-prewipe.yml'
        fc_shared.write_text('services:\n  prior-base: {}\n', encoding='utf-8')
        fc_shared.chmod(0o644)

        tmp_a = self.base / 'prewipe-gw-tmp-a'
        tmp_b = self.base / 'prewipe-gw-tmp-b'
        for d in (tmp_a, tmp_b):
            d.mkdir(mode=0o700)
            (d / 'config.json').write_text('{}', encoding='utf-8')
            (d / 'dl06-labels.yml').write_text('services: {}\n', encoding='utf-8')
            (d / 'bin').mkdir(mode=0o700)
        dl_a = tmp_a / 'a.yml'
        dl_a.write_text('services:\n  alpha-a: {}\n', encoding='utf-8')
        dl_b = tmp_b / 'b.yml'
        dl_b.write_text('services:\n  beta-b: {}\n', encoding='utf-8')
        (tmp_b / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_b / 'bin' / 'docker').chmod(0o700)
        beta_file = tmp_b / 'run_beta.sh'
        beta_file.write_text(
            self._bundle_apply_env(
                tmp_b, state_dir, gw_b, live_b,
                extra=(
                    'PROJECT="beta"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_shared}"\n'
                    f'COMPOSE_FILE="{dl_b}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="create"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    'dl26_acquire_compose_base_lock() { return 0; }\n'
                    'prepare_host_volume_dirs() { :; }\n'
                    'dl06_write_scope_evidence() { :; }\n'
                    'curl() { printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/test":{}}}\\n\'; }\n'
                    'apply_stack\n'
                ),
            ),
            encoding='utf-8',
        )
        beta_file.chmod(0o700)
        docker_calls = tmp_a / 'docker-calls.log'
        gw_removed_flag = tmp_a / 'gw.removed'
        (tmp_a / 'bin' / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{docker_calls}"\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{final_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
            f'  bash "{beta_file}" || exit 9\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (tmp_a / 'bin' / 'docker').chmod(0o700)
        proc = subprocess.run(
            ['bash', '-c', self._bundle_apply_env(
                tmp_a, state_dir, gw_a, live_a,
                extra=(
                    'PROJECT="alpha"\n'
                    'DOWNLOADED_COMPOSE=1\n'
                    f'FINAL_COMPOSE_FILE="{fc_shared}"\n'
                    f'COMPOSE_FILE="{dl_a}"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="wipe"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'cp "$TMPDIR/dl06-labels.yml" "$TMP_DIR/dl06-labels.yml"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'run_py() { return 0; }\n'
                    f'remove_our_gateway() {{ : > "{gw_removed_flag}"; return 0; }}\n'
                    'apply_stack\n'
                ),
            )],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Target Compose file changed concurrently before wiping volumes', proc.stderr)
        self.assertFalse(gw_removed_flag.exists(), 'remove_our_gateway must not run before pre-wipe conflict check')
        self.assertFalse(any('down' in ln.split() for ln in docker_calls.read_text(encoding='utf-8').splitlines()))
        self.assertEqual(fc_shared.read_text(encoding='utf-8'), 'services:\n  beta-b: {}\n')
        self.assertEqual((gw_a / 'postgres.env').read_bytes(), prior_pg_a)

    def test_dl07_signal_during_explicit_restore_finishes_rollback_and_propagates_term(self):
        eff_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 29000, 'target': 9000}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38', 'environment': {'RUSTFS_SECRET_KEY': 'rustfs_secret'}, 'entrypoint': ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2', 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret', 'MEGA_LFS__SSH__PORT': '2222'}, 'ports': [{'host_ip': '127.0.0.1', 'published': 9000, 'target': 8000}]},
            }
        })
        for preserve_recovery in (False, True):
            with self.subTest(preserve_recovery=preserve_recovery):
                state_dir = self.base / f'term-explicit-restore-{preserve_recovery}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                live_compose = gw_dir / 'deploy-local.compose.yml'
                live_compose.write_text('{"services":{"prior":{"image":"keep"}}}', encoding='utf-8')
                live_compose.chmod(0o600)
                tmp_dir = self.base / f'term-explicit-restore-tmp-{preserve_recovery}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                (bin_dir / 'docker').write_text(
                    '#!/usr/bin/env bash\n'
                    'if [[ "$*" == *"--format json"* ]]; then\n'
                    f"  printf '%s\\n' '{eff_model}'\n"
                    '  exit 0\n'
                    'fi\n'
                    'if [[ "$*" == *"config --quiet"* && "$*" == *"deploy-local.compose.yml.candidate"* ]]; then\n'
                    '  exit 1\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bin_dir / 'docker').chmod(0o700)

                term_extra = ''
                if preserve_recovery:
                    term_extra = (
                        'python3() {\n'
                        '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-" && "${4:-}" == */dl07-pub-bak && "${5:-}" =~ ^[0-9a-f]{64}$ ]]; then\n'
                        '    kill -TERM "$$"\n'
                        '  elif [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-c" && "${4:-}" == *"os.walk"* ]]; then\n'
                        '    local code="$4"; shift 4\n'
                        '    command python3 -I -B -c \'\n'
                        'import os, sys\n'
                        '_code = sys.argv.pop(1)\n'
                        '_orig_walk = os.walk\n'
                        'def _fake_walk(top, *a, **kw):\n'
                        '    for r, d, f in _orig_walk(top, *a, **kw):\n'
                        '        yield r, d, f\n'
                        'os.walk = _fake_walk\n'
                        'exec(compile(_code, "<rec>", "exec"))\n'
                        '\' "$code" "$@"\n'
                        '    return $?\n'
                        '  fi\n'
                        '  command python3 "$@"\n'
                        '}\n'
                        'DL07_RESTORE_INJECT_FAIL=1\n'
                        'rm() {\n'
                        '  if [[ "${DL07_IN_FAIL_TEST:-0}" != 1 && "$*" == *"/ca"* ]]; then return 1; fi\n'
                        '  command rm "$@"\n'
                        '}\n'
                    )
                else:
                    term_extra = (
                        'python3() {\n'
                        '  if [[ "${1:-}" == "-I" && "${2:-}" == "-B" && "${3:-}" == "-" && "${4:-}" == */dl07-pub-bak && "${5:-}" =~ ^[0-9a-f]{64}$ ]]; then\n'
                        '    kill -TERM "$$"\n'
                        '  fi\n'
                        '  command python3 "$@"\n'
                        '}\n'
                    )
                hooks = (
                    'ACCESS="external"\n'
                    'MODE="storage"\n'
                    'VOLUME_ACTION="keep"\n'
                    'make_tmp\n'
                    'cp "$TMPDIR/config.json" "$TMP_DIR/config.json"\n'
                    'TUI_LOG="$TMP_DIR/tui.log"\n'
                    'trap cleanup_tmp EXIT\n'
                    'dlwb_prepare_override() { DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf "services: {}\\n" > "$DLWB_OVERRIDE_FILE"; }\n'
                    'dl06_stamp_scope_labels() { :; }\n'
                    'dl06_verify_final_labels() { :; }\n'
                    + term_extra +
                    'apply_stack\n'
                )
                script = self._bundle_apply_env(tmp_dir, state_dir, gw_dir, live_compose, extra=hooks)
                proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 143, proc.stdout + proc.stderr)
                if preserve_recovery:
                    self.assertIn('private recovery backup preserved at:', proc.stderr)
                    rec_dirs = list(state_dir.glob('.dl07-recovery.*'))
                    self.assertEqual(len(rec_dirs), 1, proc.stderr)
                else:
                    self.assertFalse((gw_dir / 'ca').exists())
                    self.assertEqual(list(gw_dir.glob('gateway-*')), [])
                    self.assertEqual(list(state_dir.glob('.dl07-recovery.*')), [])

    def test_dl33_transient_pg_override_refuses_rotation_and_dry_run_checks_image_override(self):
        deploy_dir = self.base / 'dl33-p1-deploy'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_envs = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}

        saved_pg = self.base / 'dl33-saved-pgdata'
        saved_pg.mkdir(mode=0o700)
        (saved_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        empty_b = self.base / 'dl33-empty-pgdata'
        empty_b.mkdir(mode=0o700)

        st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
        options_schema.apply_value(st, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(st, 'paths.postgres_dir', str(saved_pg), 'tui', environ={})
        state_path = deploy_dir / 'deploy-state.json'
        options_schema.save_state(st, state_path, environ={})
        before_state = state_path.read_bytes()

        custom_compose = self.base / 'dl33-empty-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(empty_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            for argv, extra_env in (
                (
                    ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}',
                     '--set', f'paths.postgres_dir={empty_b}', '--regenerate-secrets'],
                    {'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                ),
                (
                    ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}',
                     '--regenerate-secrets'],
                    {'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir), 'MEGA2_POSTGRES_DIR': str(empty_b)},
                ),
            ):
                out, err = io.StringIO(), io.StringIO()
                rc = app.cli_main(argv, environ=extra_env, stdout=out, stderr=err)
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before_envs)

        dry_deploy = self.base / 'dl33-img-dry-deploy'
        dry_proj = dry_deploy / 'secrets' / 'mega2'
        dry_proj.mkdir(parents=True, mode=0o700)
        shutil.copy2(storage_compose_fixture(self.base, legacy=True), dry_deploy / 'linux-storage-only-compose.yml')
        sm.atomic_write(dry_proj / 'deploy-local.compose.yml', json.dumps({'services': {'mega2': {'image': 'genedna/mega2:latest'}}}))
        dry_before = {p.name: p.read_bytes() for p in dry_proj.iterdir()}

        def fake_dry_quiet(command, payload=''):
            if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'ps', '-q']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return 'mega2_mega2-postgres\n'
            raise sm.Refusal('PROBE_FAILED')

        with patch.object(sm, 'quiet', side_effect=fake_dry_quiet):
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--dry-run'],
                environ={'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(dry_deploy)},
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'LEGACY_AUTH_UNPROVEN')
        self.assertEqual({p.name: p.read_bytes() for p in dry_proj.iterdir()}, dry_before)

        # Codex R47 P1: complete storage-only fixture with no Compose override where mega2.env has postgres:5544
        # MUST raise CREDENTIAL_CONFLICT in _validate_saved_dsns(..., address='postgres:5432').
        mega2_env = sm.read_env(proj_root / 'mega2.env')
        self.assertIn('@postgres:5432/mega2', mega2_env['MEGA_DATABASE__DB_URL'])
        mega2_env['MEGA_DATABASE__DB_URL'] = mega2_env['MEGA_DATABASE__DB_URL'].replace('@postgres:5432/', '@postgres:5544/')
        sm.atomic_write(
            proj_root / 'mega2.env',
            ''.join(f'{k}={v}\n' for k, v in sorted(mega2_env.items())),
        )
        with self.assertRaises(sm.Refusal) as ctx_5544:
            sm._validate_saved_dsns(proj_root, sm.saved_values(proj_root), address='postgres:5432')
        self.assertEqual(ctx_5544.exception.code, 'CREDENTIAL_CONFLICT')

    def test_dl33_r53_quiet_timeout_normalizes_to_probe_failed(self):
        # Codex R52 P2-1: subprocess.TimeoutExpired in quiet() must normalize to Refusal('PROBE_FAILED')
        # across direct calls, app.cli_main, and standalone secrets_mgr.main with zero writes/locks.
        timeout_exc = subprocess.TimeoutExpired(['docker', 'ps'], 15)
        with patch.object(sm.subprocess, 'run', side_effect=timeout_exc):
            with self.assertRaises(sm.Refusal) as ctx:
                sm.quiet(['docker', 'ps', '-aq'])
        self.assertEqual(ctx.exception.code, 'PROBE_FAILED')

        deploy_dir = self.base / 'r53-timeout-deploy'
        legacy_root = deploy_dir / 'secrets' / 'mega2-linux'
        legacy_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(legacy_root, mode='storage-only')
        before_legacy = {p.name: p.read_bytes() for p in sorted(legacy_root.iterdir())}
        unified_root = deploy_dir / 'secrets' / 'mega2'
        env_map = {'HOME': str(self.home), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}

        with patch.object(sm.subprocess, 'run', side_effect=timeout_exc):
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--regenerate-secrets'],
                environ=env_map,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'PROBE_FAILED')

            with patch.dict(os.environ, env_map, clear=False), \
                    patch('sys.stderr', new_callable=io.StringIO) as sm_err:
                sm_rc = sm.main(['--non-interactive', '--mode=storage-only', '--regenerate-secrets'])
            self.assertEqual(sm_rc, 2)
            self.assertEqual(json.loads(sm_err.getvalue())['error']['code'], 'PROBE_FAILED')

        self.assertFalse(unified_root.exists())
        self.assertEqual({p.name: p.read_bytes() for p in sorted(legacy_root.iterdir())}, before_legacy)

    def test_krd53_installer_private_external_volumes_are_exempt_only_when_strict(self):
        cfg_name = 'mega2-config-' + ('a' * 32)
        sec_name = 'mega2-secrets-' + ('b' * 32)

        def _make_model():
            return {
                'services': {
                    'mega2': {
                        'volumes': [
                            {'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'},
                            {'type': 'volume', 'source': 'mega2-config', 'target': '/etc/mega2', 'read_only': True, 'volume': {'nocopy': True}},
                            {'type': 'volume', 'source': 'mega2-secrets', 'target': '/run/secrets', 'read_only': True, 'volume': {'nocopy': True}},
                        ],
                    },
                    'mega2-data-migrate': {
                        'volumes': [
                            {'type': 'volume', 'source': 'mega2-config', 'target': '/etc/mega2', 'read_only': True, 'volume': {'nocopy': True}},
                            {'type': 'volume', 'source': 'mega2-secrets', 'target': '/run/secrets', 'read_only': True, 'volume': {'nocopy': True}},
                        ],
                    },
                    'postgres': {
                        'volumes': [
                            {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'},
                        ],
                    },
                },
                'volumes': {
                    'mega2-data': {},
                    'mega2-postgres': {},
                    'mega2-config': {'external': True, 'name': cfg_name},
                    'mega2-secrets': {'external': True, 'name': sec_name},
                },
            }

        valid = _make_model()
        self.assertFalse(sm.retained_mounts(valid, {'deployment.mode': 'storage-only'}))
        self.assertEqual(sm._external_volume_names(valid), set())
        self.assertEqual(sm.model_volume_names(valid, 'proj'), {'proj_mega2-data', 'proj_mega2-postgres'})
        _exact, has_ext, _excl = sm._model_volume_identities_with_excluded('proj', valid)
        self.assertFalse(has_ext)
        _exact_e, has_ext_e, _excl_e = sm._model_volume_identities_with_excluded('proj', valid, exclude_postgres=True)
        self.assertFalse(has_ext_e)
        sm._assert_wipe_allowed(valid, False)

        # Spoofed/tampered variants must stay rejected as external/retained.
        wrong_service = _make_model()
        wrong_service['services']['postgres']['volumes'].append(
            {'type': 'volume', 'source': 'mega2-config', 'target': '/etc/mega2', 'read_only': True, 'volume': {'nocopy': True}}
        )
        writable = _make_model()
        writable['services']['mega2']['volumes'][1]['read_only'] = False
        no_nocopy = _make_model()
        no_nocopy['services']['mega2']['volumes'][1]['volume'] = {}
        wrong_target = _make_model()
        wrong_target['services']['mega2']['volumes'][2]['target'] = '/var/lib/mega2'
        bad_name = _make_model()
        bad_name['volumes']['mega2-config']['name'] = 'mega2-config-not-hex'
        extra_key = _make_model()
        extra_key['volumes']['mega2-config']['labels'] = {'x': 'y'}
        unreferenced = _make_model()
        unreferenced['services']['mega2']['volumes'].pop(1)
        unreferenced['services']['mega2-data-migrate']['volumes'].pop(0)
        for label, bad in (
            ('wrong_service', wrong_service),
            ('writable', writable),
            ('no_nocopy', no_nocopy),
            ('wrong_target', wrong_target),
            ('bad_name', bad_name),
            ('extra_key', extra_key),
            ('unreferenced', unreferenced),
        ):
            with self.subTest(label=label):
                self.assertTrue(sm.retained_mounts(bad, {'deployment.mode': 'storage-only'}))
                self.assertTrue(bool(sm._external_volume_names(bad)))
                with self.assertRaises(sm.Refusal) as ctx:
                    sm._assert_wipe_allowed(bad, False)
                self.assertEqual(ctx.exception.code, 'UNMANAGED_VOLUME')

    def test_dl33_live_probe_allow_stopped_app_preserves_pg_and_rustfs_checks(self):
        vals = {sm.PG: 'PgPw123', sm.ACCESS: 'ak', sm.S3: 'sk'}

        def fake_quiet(cmd, input_text=None):
            if cmd[:2] == ['docker', 'ps']:
                filt = ' '.join(cmd)
                if 'service=rustfs-init' in filt:
                    return 'cid-rc\n'
                if 'service=rustfs' in filt:
                    return 'cid-rfs\n'
                if 'service=mega2' in filt:
                    return ''
            if cmd[:3] == ['docker', 'inspect', '--format']:
                return json.dumps(['RUSTFS_ACCESS_KEY=ak', 'RUSTFS_SECRET_KEY=sk'])
            if cmd[:2] == ['docker', 'exec']:
                return ''
            raise AssertionError(f'unexpected cmd: {cmd}')

        with patch.object(sm, '_verify_pg_auth', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.live_probe('proj', vals, read_only=True))
            self.assertTrue(sm.live_probe('proj', vals, read_only=True, allow_stopped_app=True))

        with patch.object(sm, '_verify_pg_auth', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.live_probe('proj', vals, read_only=True, allow_stopped_app=True))

        # Missing PG password returns False instead of KeyError.
        self.assertFalse(sm.live_probe('proj', {}, read_only=True, allow_stopped_app=True))

        # Running mega2 with wrong credentials must still fail even with allow_stopped_app=True.
        def fake_quiet_bad_mega2(cmd, input_text=None):
            if cmd[:2] == ['docker', 'ps'] and 'service=mega2' in ' '.join(cmd):
                return 'cid-m2\n'
            if cmd[:3] == ['docker', 'inspect', '--format'] and 'cid-m2' in cmd:
                return json.dumps(['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=WRONG'])
            return fake_quiet(cmd, input_text=input_text)

        with patch.object(sm, '_verify_pg_auth', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet_bad_mega2):
            self.assertFalse(sm.live_probe('proj', vals, read_only=True, allow_stopped_app=True))

    def test_dl33_live_probe_verifies_single_exited_mega2_container(self):
        vals = {sm.PG: 'PgPw123', sm.ACCESS: 'ak', sm.S3: 'sk'}
        good_mega2_env = [
            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=ak',
            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=sk',
            'MEGA_DATABASE__DB_URL=postgres://mega2:PgPw123@127.0.0.1:15433/mega2',
        ]

        def make_fake(exited_cids, mega2_env):
            def fake_quiet(cmd, payload='', env=None):
                joined = ' '.join(cmd)
                if cmd[:3] == ['docker', 'ps', '-q']:
                    if 'service=rustfs-init' in joined:
                        return 'cid-ri\n'
                    if 'service=rustfs' in joined:
                        return 'cid-rfs\n'
                    return ''
                if cmd[:3] == ['docker', 'ps', '-aq'] and 'service=mega2' in joined and 'status=exited' in joined:
                    return exited_cids
                if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                    cid = cmd[4]
                    if cid == 'cid-rfs':
                        return json.dumps(['RUSTFS_ACCESS_KEY=ak', 'RUSTFS_SECRET_KEY=sk'])
                    if cid == 'cid-ri':
                        return json.dumps(['RUSTFS_ACCESS_KEY=ak', 'RUSTFS_SECRET_KEY=sk'])
                    if cid == 'cid-m2':
                        return json.dumps(mega2_env)
                if cmd[:2] == ['docker', 'exec']:
                    return ''
                raise AssertionError(f'unexpected cmd: {cmd}')
            return fake_quiet

        with patch.object(sm, '_verify_pg_auth', return_value=True):
            with patch.object(sm, 'quiet', side_effect=make_fake('cid-m2\n', good_mega2_env)):
                self.assertTrue(sm.live_probe('proj', vals, read_only=True, address='127.0.0.1:15433'))
            bad_s3 = [good_mega2_env[0], 'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=WRONG', good_mega2_env[2]]
            with patch.object(sm, 'quiet', side_effect=make_fake('cid-m2\n', bad_s3)):
                self.assertFalse(sm.live_probe('proj', vals, read_only=True, address='127.0.0.1:15433'))
            bad_dsn = [good_mega2_env[0], good_mega2_env[1], 'MEGA_DATABASE__DB_URL=postgres://mega2:WRONG@127.0.0.1:15433/mega2']
            with patch.object(sm, 'quiet', side_effect=make_fake('cid-m2\n', bad_dsn)):
                self.assertFalse(sm.live_probe('proj', vals, read_only=True, address='127.0.0.1:15433'))
            with patch.object(sm, 'quiet', side_effect=make_fake('', good_mega2_env)):
                self.assertFalse(sm.live_probe('proj', vals, read_only=True, address='127.0.0.1:15433'))
            with patch.object(sm, 'quiet', side_effect=make_fake('cid-m2\ncid-m2-extra\n', good_mega2_env)):
                self.assertFalse(sm.live_probe('proj', vals, read_only=True, address='127.0.0.1:15433'))


if __name__ == '__main__':
    unittest.main()
