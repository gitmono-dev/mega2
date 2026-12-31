import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
REPO_ROOT = Path(__file__).resolve().parents[2]
from deploy_local.py import app, options_schema, secrets_mgr as sm
from tests.test_cli_safety_flags import install_authority_docker


SCRAM_RULES = json.dumps([
    {'rule_number': 1, 'type': 'local', 'database': ['all'], 'user_name': ['all'], 'address': None, 'netmask': None, 'auth_method': 'trust'},
    {'rule_number': 2, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': '127.0.0.1', 'netmask': '255.255.255.255', 'auth_method': 'trust'},
    {'rule_number': 3, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': '::1', 'netmask': 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff', 'auth_method': 'trust'},
    {'rule_number': 4, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'},
])


def pg_ok_row(client_ip='172.18.0.2', rules_json=SCRAM_RULES, system_user='scram-sha-256:mega2'):
    return f'ok|{client_ip}|{rules_json}|{system_user}\n'


def _better_auth_scrypt_hash(password, salt_hex='0123456789abcdef0123456789abcdef'):
    dk = hashlib.scrypt(
        unicodedata.normalize('NFKC', password).encode('utf-8'),
        salt=salt_hex.encode('utf-8'),
        n=16384,
        r=16,
        p=1,
        maxmem=64 * 1024 * 1024,
        dklen=64,
    )
    return f'{salt_hex}:{dk.hex()}'


def _eval_bounded_token_sql(payload, table_rows):
    m = re.search(
        r"decode\('([A-Za-z0-9+/=]+)', 'base64'\)\s*\|\|\s*convert_to\(token, 'UTF8'\)\),\s*'hex'\)\s*=\s*'([0-9a-f]{64})'",
        payload,
    )
    u_m = re.search(r"username = convert_from\(decode\('([A-Za-z0-9+/=]+)', 'base64'\), 'UTF8'\)", payload)
    if not m or not u_m:
        raise AssertionError(f'unexpected bounded token SQL: {payload!r}')
    nonce = base64.b64decode(m.group(1).encode('ascii'), validate=True)
    digest = m.group(2)
    cand_user = base64.b64decode(u_m.group(1).encode('ascii'), validate=True).decode('utf-8')
    matched_users = []
    for row_user, row_tok in table_rows:
        if hashlib.sha256(nonce + row_tok.encode('utf-8')).hexdigest() == digest:
            if row_user not in matched_users:
                matched_users.append(row_user)
                if len(matched_users) >= 2:
                    break
    cand_count = sum(1 for u in matched_users if u == cand_user)
    other_count = sum(1 for u in matched_users if u != cand_user)
    return f'{cand_count}|{other_count}\n'


class Adoption(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # The wizard records physical paths, including /private/var on macOS.
        self.temp_root = Path(temp.name).resolve()
        self.root = self.temp_root / 'project'
        self.root.mkdir(mode=0o700)
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n  mega2:\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n')
        sm.atomic_write(self.root / 'gateway.json',
                        json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'old-s3'}}}}))
        sm.atomic_write(self.root / 'rustfs-secret', 'old-s3\n')
        sm.atomic_write(self.root / 'test-account.json', json.dumps({'password': 'private-test'}))
        self.calls = []

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir()}

    def probe(self, values, *, read_only):
        self.assertTrue(read_only)
        self.assertFalse(list(self.root.glob('*.env')))
        self.calls.append(values.copy())
        return values == {sm.PG: 'old$%', sm.ACCESS: 'key', sm.S3: 'old-s3', 'test.password': 'private-test'}

    def test_dl33_read_only_probe_before_publish_keep(self):
        env = sm.adopt(self.root, self.probe)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(env['postgres']['POSTGRES_PASSWORD'], 'old$%')
        self.assertNotIn('private-test', str(env))
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.root.glob('*.env')))
        self.assertEqual(sm.adopt(self.root, None, action='keep'), env)
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.adopt(self.root, None, explicit_secrets={sm.PG: 'other'})

    def test_dl33_dry_run_preserves_sources(self):
        before = self.snapshot()
        sm.adopt(self.root, self.probe, dry_run=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.calls), 1)

    def test_dl33_generated_compose_literal_dollar_escapes(self):
        (self.root / 'rustfs-secret').unlink()
        sm.atomic_write(self.root / 'gateway.json', json.dumps({'services': {'rustfs': {'environment': {
            'RUSTFS_SECRET_KEY': 'a$$b', 'RUSTFS_ACCESS_KEY': 'key'}}}}))
        self.assertEqual(sm.legacy_values(self.root)[sm.S3], 'a$b')

    def test_dl33_missing_conflicting_or_rejected(self):
        for probe in (None, lambda *args, **kw: False):
            before = self.snapshot()
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.adopt(self.root, probe)
            self.assertEqual(before, self.snapshot())
        sm.atomic_write(self.root / 'rustfs-secret', 'other')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, self.probe)
        (self.root / 'deploy-local.compose.yml').unlink()
        (self.root / 'rustfs-secret').unlink()
        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.adopt(self.root, self.probe)
        self.assertFalse(self.calls)
        self.assertFalse(list(self.root.glob('*.env')))

    def test_dl33_cli_preview_validates_legacy_without_publishing(self):
        state = {'values': {'deployment.mode': 'storage-only', 'deployment.dry_run': True}}
        before = self.snapshot()
        with patch.object(sm, 'cli_state', return_value=(state, self.root)), \
                patch.object(sm, 'live_probe', return_value=False) as probe, \
                patch('sys.stdout', new_callable=io.StringIO), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.cli(['--dry-run'])
        self.assertTrue(probe.call_args.kwargs['read_only'])
        self.assertEqual(before, self.snapshot())

        # Claude P2-1: successful-probe standalone sm.cli(['--dry-run']) writes zero files and preserves bytes.
        deploy_dir = self.temp_root / 'standalone-dry-ok'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        for name, data in before.items():
            sm.atomic_write(proj_root / name, data.decode('utf-8'))
        before_ok = {p.name: p.read_bytes() for p in proj_root.iterdir()}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'live_probe', return_value=True) as ok_probe, \
                patch.object(sm, 'inspect_volumes', return_value=True), \
                patch('sys.stdout', new_callable=io.StringIO) as ok_out:
            sm.cli(['--dry-run', '--mode=storage-only', '-p', 'demo', '--deploy-dir', str(deploy_dir)])
        self.assertTrue(ok_probe.call_args.kwargs['read_only'])
        self.assertTrue(json.loads(ok_out.getvalue())['values']['deployment.dry_run'])
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before_ok)
        self.assertFalse(list(proj_root.glob('*.env')))
        self.assertFalse((proj_root / sm.GENERATION_FILE).exists())
        self.assertFalse((proj_root / 'install.lock').exists())

    def test_dl33_conflicting_saved_dsn_refuses_rewrite(self):
        sm.adopt(self.root, self.probe)
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:different@postgres:5432/mega2\n')
        before = self.snapshot()
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, None)
        self.assertEqual(before, self.snapshot())

    def test_dl33_legacy_website_secret_requires_runtime_match(self):
        (self.root / 'test-account.json').unlink()
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '      SMTP_PASS: "mail$$value"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        self.assertEqual(sm.legacy_values(self.root)['megaui.smtp_password'], 'mail$value')

        def make_runtime(running_smtp):
            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    if command[3] == 'postgres':
                        self.assertEqual(payload, 'old$%\n' + sm.PG_AUTH_SQL + '\n')
                        return pg_ok_row()
                    if command[3] == 'rustfs-init':
                        self.assertEqual(payload, 'key\nold-s3\n')
                        return ''
                self.assertEqual(command[:2], ['docker', 'inspect'])
                svc = command[-1]
                envs = {
                    'rustfs': ['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'],
                    'rustfs-init': ['RUSTFS_SECRET_KEY=old-s3'],
                    'mega2': ['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                              'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                              'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                              'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2'],
                    'megaui-next': ['BETTER_AUTH_SECRET=auth', 'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                                    'MEGA_COLLAB_INTERNAL_TOKEN=collab', 'MEGA2_INTERNAL_MAIL_BEARER=mail',
                                    'S3_ACCESS_KEY_ID=key', 'S3_ACCESS_KEY_SECRET=old-s3',
                                    f'SMTP_PASS={running_smtp}',
                                    'DATABASE_URL=postgres://mega2:old%24%25@postgres:5432/megaui'],
                    'megaui-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab'],
                }
                return json.dumps(envs[svc])
            return runtime

        before = self.snapshot()
        with patch.object(sm, 'quiet', side_effect=make_runtime('different-smtp')), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertEqual(before, self.snapshot())

        with patch.object(sm, 'quiet', side_effect=make_runtime('mail$value')):
            env_x = sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertEqual(env_x['megaui-next']['SMTP_PASS'], 'mail$value')

        # After adoption, an explicit Compose/wizard WEB_SECRETS value is an intentional rotation.
        sm.write_model(
            self.root,
            {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'different-smtp'}}}},
            env_x,
            {'deployment.mode': 'megaui'},
        )
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'different-smtp')
        env_x['megaui-next']['SMTP_PASS'] = 'different-smtp'

        # Pre-publish wizard path must also reject conflicting Compose web credentials before probing.
        fresh_legacy = self.temp_root / 'fresh-legacy-web'
        fresh_legacy.mkdir(mode=0o700)
        for name, data in before.items():
            sm.atomic_write(fresh_legacy / name, data.decode('utf-8'))
        conflict_json = self.temp_root / 'conflict-web.json'
        conflict_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest', 'environment': {'SMTP_PASS': 'different-smtp'}},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
            }
        }), encoding='utf-8')
        fresh_before = {p.name: p.read_bytes() for p in fresh_legacy.iterdir()}
        with patch.object(sm, 'live_probe', side_effect=AssertionError('probe must not run on conflict')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.wizard([str(fresh_legacy), 'megaui', 'postgres:5432', 'keep', '', '', str(conflict_json)])
        self.assertEqual({p.name: p.read_bytes() for p in fresh_legacy.iterdir()}, fresh_before)

        # Rendering with the current saved credential succeeds without leaking the secret.
        rendered_path = sm.write_model(
            self.root,
            {'services': {'megaui-next': {'environment': {'SMTP_PASS': 'different-smtp'}}}},
            env_x,
            {'deployment.mode': 'megaui'},
        )
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env')['SMTP_PASS'], 'different-smtp')
        self.assertNotIn('different-smtp', rendered_path.read_text(encoding='utf-8'))

    def test_dl33_runtime_conflict_refused_before_publish(self):
        def runtime(command, payload=''):
            if command[:2] == ['docker', 'ps']:
                return command[-1].split('=')[-1] + '\n'
            if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                if command[3] == 'postgres':
                    self.assertEqual(payload, 'old$%\n' + sm.PG_AUTH_SQL + '\n')
                    return pg_ok_row()
                if command[3] == 'rustfs-init':
                    self.assertEqual(payload, 'key\nold-s3\n')
                    return ''
            self.assertEqual(command[:2], ['docker', 'inspect'])
            if command[-1] == 'rustfs':
                return json.dumps(['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'])
            if command[-1] == 'rustfs-init':
                return json.dumps(['RUSTFS_SECRET_KEY=old-s3'])
            self.assertEqual(command[-1], 'mega2')
            return json.dumps(['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                               'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                               'MEGA_DATABASE__DB_URL=postgres://mega2:mismatch@postgres:5432/mega2'])
        before = self.snapshot()
        with patch.object(sm, 'quiet', side_effect=runtime), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(before, self.snapshot())

    def test_dl33_regenerate_only_proven_empty(self):
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.adopt(self.root, self.probe, regenerate=True, action='wipe')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, None, regenerate=True, empty=True)
        (self.root / 'deploy-local.compose.yml').unlink()
        first = sm.adopt(self.root, None, regenerate=True, empty=True)
        second = sm.adopt(self.root, None, regenerate=True, empty=True)
        for key in ('POSTGRES_PASSWORD',):
            self.assertNotEqual(first['postgres'][key], second['postgres'][key])
            self.assertEqual(len(bytes.fromhex(second['postgres'][key])), 32)

    def test_dl33_pg_loopback_trust_bypass_refused(self):
        (self.root / 'test-account.json').unlink()
        trust_all_rules = json.dumps([
            {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'trust'},
        ])

        def make_pg_mock(client_ip, rules_json):
            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i' and command[3] == 'postgres':
                    # Even if psql script runs, assert it rejects 127.*/::1 and uses non-loopback PG_HOST.
                    self.assertIn('127.*|::1', command[-1])
                    return pg_ok_row(client_ip=client_ip, rules_json=rules_json)
                raise AssertionError(f'unexpected command: {command}')
            return runtime

        before = self.snapshot()
        # Case 1: loopback client IP (127.0.0.1 trust) returns 1 -> must fail closed.
        with patch.object(sm, 'quiet', side_effect=make_pg_mock('127.0.0.1', SCRAM_RULES)), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(before, self.snapshot())

        # Case 2: non-loopback IP but matching pg_hba rule is 'trust' -> must fail closed.
        with patch.object(sm, 'quiet', side_effect=make_pg_mock('172.18.0.2', trust_all_rules)), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(before, self.snapshot())

        # Case 3: non-loopback IP with default postgres:18.7-alpine3.24 rules (127.0.0.1 trust then all scram-sha-256)
        # verifies scram-sha-256 is the active rule.
        with patch.object(sm, 'quiet', side_effect=make_pg_mock('172.18.0.2', SCRAM_RULES)):
            self.assertTrue(sm._verify_pg_auth('project', 'old$%'))

        # Case 4: isolated loopback IP (127.0.0.1) with scram-sha-256 rule and SYSTEM_USER=scram-sha-256:mega2
        # must still fail solely because client_ip is loopback.
        scram_only_rules = json.dumps([
            {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'},
        ])
        with patch.object(sm, 'quiet', side_effect=make_pg_mock('127.0.0.1', scram_only_rules)):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))

    def test_dl33_historical_builder_gateway_overlay_resolution_and_ambiguity(self):
        deploy_dir = self.temp_root / 'deploy-home'
        proj_root = deploy_dir / 'secrets' / 'mega2-linux'
        proj_root.mkdir(parents=True, mode=0o700)
        base_tpl = deploy_dir / 'linux-storage-only-compose.yml'
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', base_tpl)

        # Build a realistic historical deploy-local.compose.yml via app.cmd_build_override (image override only).
        base_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': [{'published': 15433, 'target': 5432}]},
                'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': [{'published': 16380, 'target': 6379}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': [{'published': 29000, 'target': 9000}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        'MEGA_OCI__ENABLED': 'true',
                        'MEGA_ARTIFACTS__ENABLED': 'true',
                    },
                },
            }
        }
        eff_json = self.temp_root / 'effective.json'
        eff_json.write_text(json.dumps(base_model), encoding='utf-8')
        override_out = self.temp_root / 'override.yml'
        with patch.dict(os.environ, {
            'DL_PLATFORM': 'linux',
            'DL_MODE': 'storage',
            'DL_IMAGE_MEGA2': 'genedna/mega2:custom-hist',
            'DL_OCI_ENABLED': 'true',
            'DL_ARTIFACTS_ENABLED': 'true',
        }, clear=False), patch('sys.stdout', new_callable=io.StringIO):
            rc = app.cmd_build_override(str(eff_json), str(override_out))
        self.assertEqual(rc, 0)
        sm.atomic_write(proj_root / 'deploy-local.compose.yml', override_out.read_text(encoding='utf-8'))

        gw_json = proj_root / 'gateway.json'
        app.gateway_overlay(str(eff_json), str(gw_json), str(proj_root), '192.0.2.10', 'git.example.test', '8443', '9443', '10443')
        gw_json.chmod(0o600)
        s3_secret = (proj_root / 'rustfs-secret').read_text(encoding='utf-8').strip()
        push_token = (proj_root / 'push-token').read_text(encoding='utf-8').strip()

        def runtime(command, payload=''):
            if command[:2] == ['docker', 'ps']:
                return command[-1].split('=')[-1] + '\n'
            if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                if command[3] == 'postgres':
                    self.assertEqual(payload, 'mega2_local_password\n' + sm.PG_AUTH_SQL + '\n')
                    return pg_ok_row()
                if command[3] == 'rustfs-init':
                    self.assertEqual(payload, f'rustfs\n{s3_secret}\n')
                    return ''
            if command[:2] == ['docker', 'exec']:
                if command[2:] == ['mega2', 'cat', '/etc/mega2/config.gateway.toml']:
                    return '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                self.assertEqual(command[2:], ['mega2', 'cat', '/run/secrets/mega2-push-token'])
                return push_token + '\n'
            self.assertEqual(command[:2], ['docker', 'inspect'])
            if '--format' in command and 'config_files' in command[command.index('--format') + 1]:
                return ''
            if '--format' in command and '.Mounts' in command[command.index('--format') + 1]:
                return json.dumps([
                    {'Destination': '/etc/mega2/config.gateway.toml'},
                    {'Destination': '/run/secrets/mega2-push-token', 'Source': str(proj_root / 'push-token')},
                ])
            svc = command[-1]
            envs = {
                'rustfs': ['RUSTFS_ACCESS_KEY=rustfs', f'RUSTFS_SECRET_KEY={s3_secret}'],
                'rustfs-init': [f'RUSTFS_SECRET_KEY={s3_secret}'],
                'mega2': ['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=rustfs',
                          f'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY={s3_secret}',
                          'MEGA_PROFILE=gateway',
                          'MEGA_GIT__PUSH_AUTH=token',
                          'MEGA_DATABASE__DB_URL=postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2'],
            }
            return json.dumps(envs[svc])

        with patch.object(sm, 'quiet', side_effect=runtime):
            sm.wizard([str(proj_root), 'storage-only', '127.0.0.1:15433', 'keep', '', '', ''])

        self.assertEqual(sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD'], 'mega2_local_password')
        self.assertEqual(sm.read_env(proj_root / 'rustfs.env')['RUSTFS_ACCESS_KEY'], 'rustfs')
        self.assertEqual(sm.read_env(proj_root / 'rustfs.env')['RUSTFS_SECRET_KEY'], s3_secret)

        # Ambiguity / missing base must fail closed when no trusted baseline resolves PG.
        ambig_root = self.temp_root / 'ambig-deploy' / 'secrets' / 'proj'
        ambig_root.mkdir(parents=True, mode=0o700)
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', ambig_root.parents[1] / 'linux-storage-only-compose.yml')
        shutil.copy2(REPO_ROOT / 'macos-orbstack-storage-only-compose.yml', ambig_root.parents[1] / 'macos-orbstack-storage-only-compose.yml')
        sm.atomic_write(ambig_root / 'deploy-local.compose.yml', override_out.read_text(encoding='utf-8'))
        sm.atomic_write(ambig_root / 'rustfs-secret', s3_secret + '\n')
        sm.atomic_write(ambig_root / 'push-token', push_token + '\n')
        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.adopt(ambig_root, lambda *a, **kw: True, mode='storage-only')

    def test_dl33_regenerate_under_lock_refuses_unrecognized_external_volumes(self):
        deploy_dir = self.temp_root / 'regen-deploy'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']

        custom_compose = self.temp_root / 'custom-shared.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

        model_with_shared_pg = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'shared_pg', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
            'volumes': {
                'shared_pg': {'name': 'shared_pg', 'external': False},
            },
        }
        events = []
        real_flock = sm.fcntl.flock

        def spy_flock(fd, op):
            events.append('flock')
            return real_flock(fd, op)

        def fake_quiet(command, payload=''):
            events.append(command[:3])
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(model_with_shared_pg)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls'] and '--format' in command:
                # Note: NO demo_* volumes, ONLY shared_pg!
                return 'shared_pg\n'
            if command[:3] == ['docker', 'volume', 'ls'] and '-q' in command:
                return ''
            raise AssertionError(f'unexpected quiet command: {command}')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm.fcntl, 'flock', side_effect=spy_flock), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive',
                '--mode=storage-only',
                '-p', 'demo',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        # Lock MUST be acquired before docker compose / volume inspection!
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[0], 'flock')
        # Credentials MUST NOT be replaced.
        self.assertEqual(sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD'], before_pg)

    def test_dl33_interrupted_publish_cannot_bypass_conflict_on_retry(self):
        # Interrupt publish after postgres.env and rustfs.env are replaced, before rustfs-init.env / mega2.env.
        real_replace = os.replace
        replaced = []

        class SimulatedCrash(BaseException):
            pass

        def crash_mid_publish(src, dst):
            real_replace(src, dst)
            replaced.append(Path(dst).name)
            if len(replaced) == 2:
                raise SimulatedCrash('killed mid-publish')

        with patch.object(sm.os, 'replace', side_effect=crash_mid_publish):
            with self.assertRaises(SimulatedCrash):
                sm.adopt(self.root, self.probe)

        # Simulate crash leaving partial postgres.env & rustfs.env (without rollback) + incomplete generation.
        (self.root / 'postgres.env').unlink(missing_ok=True)
        (self.root / 'rustfs.env').unlink(missing_ok=True)
        sm.atomic_write(self.root / 'postgres.env', 'POSTGRES_PASSWORD=old$%\n')
        sm.atomic_write(self.root / 'rustfs.env', 'RUSTFS_ACCESS_KEY=key\nRUSTFS_SECRET_KEY=old-s3\n')
        sm.atomic_write(self.root / sm.GENERATION_FILE, json.dumps({'version': 1, 'complete': False, 'files': ['postgres.env', 'rustfs.env', 'rustfs-init.env', 'mega2.env']}) + '\n')

        # Even though postgres.env + rustfs.env satisfy all 3 storage-only keys,
        # retry with probe=None MUST NOT take the saved shortcut and MUST fail closed.
        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.adopt(self.root, None)

        # Now change legacy rustfs-secret to disagree with gateway.json and retry -> CREDENTIAL_CONFLICT!
        sm.atomic_write(self.root / 'rustfs-secret', 'tampered-s3\n')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, None)

        # Restore matching rustfs-secret and retry with successful probe -> completes full generation.
        sm.atomic_write(self.root / 'rustfs-secret', 'old-s3\n')
        env = sm.adopt(self.root, lambda vals, *, read_only: read_only and vals[sm.S3] == 'old-s3')
        self.assertTrue(sm.generation_complete(self.root, 'storage-only'))
        self.assertEqual(set(env), {'postgres', 'rustfs', 'rustfs-init', 'mega2'})

    def test_dl33_rustfs_unrelated_alias_cannot_mask_rejected_candidate_keys(self):
        (self.root / 'test-account.json').unlink()

        def make_runtime(accept_candidate):
            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    if command[3] == 'postgres':
                        return pg_ok_row()
                    if command[3] == 'rustfs-init':
                        # Probe MUST NOT rely on existing 'local' alias; it must pass candidate keys via stdin
                        # and isolate HOME/XDG_CONFIG_HOME into a temp dir.
                        script = command[6]
                        self.assertIn('XDG_CONFIG_HOME', script)
                        self.assertIn('dlprobe', script)
                        self.assertIn('/usr/bin/rc alias set dlprobe', script)
                        self.assertIn('/usr/bin/rc ls dlprobe/mega2', script)
                        self.assertLess(script.index('/usr/bin/rc alias set dlprobe'), script.index('/usr/bin/rc ls dlprobe/mega2'))
                        self.assertIn('&&', script)
                        self.assertNotIn('local/mega2', script)
                        self.assertEqual(command[-1], 'http://rustfs:9000')
                        self.assertEqual(payload, 'key\nold-s3\n')
                        if not accept_candidate:
                            raise sm.Refusal('PROBE_FAILED')
                        return ''
                if command[:2] == ['docker', 'exec']:
                    # If old code ran `rc ls local/mega2`, it would succeed using an unrelated alias!
                    if command[3:] == ['/usr/bin/rc', 'ls', 'local/mega2']:
                        return ''
                self.assertEqual(command[:2], ['docker', 'inspect'])
                if command[-1] == 'rustfs':
                    return json.dumps(['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'])
                if command[-1] == 'rustfs-init':
                    return json.dumps(['RUSTFS_SECRET_KEY=old-s3'])
                return json.dumps(['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                                   'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                                   'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2'])
            return runtime

        before = self.snapshot()
        with patch.object(sm, 'quiet', side_effect=make_runtime(accept_candidate=False)), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(before, self.snapshot())

        with patch.object(sm, 'quiet', side_effect=make_runtime(accept_candidate=True)):
            env = sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(env['rustfs']['RUSTFS_SECRET_KEY'], 'old-s3')

    def test_dl33_regenerate_preserves_web_secrets_and_first_adopt_allows_new_optional_web_secret(self):
        # P2-3: First adoption allows a newly supplied optional web secret when absent from legacy sources.
        (self.root / 'test-account.json').unlink()
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        env = sm.adopt(
            self.root,
            lambda vals, *, read_only: read_only and vals[sm.PG] == 'old$%',
            mode='megaui',
            explicit_secrets={'megaui.smtp_password': 'fresh-smtp-secret'},
        )
        self.assertEqual(env['megaui-next']['SMTP_PASS'], 'fresh-smtp-secret')

        # P2-2: Regeneration fails closed without a model when stale inline deploy-local.compose.yml exists,
        # and migrates compose atomically when given a valid MegaUI model while preserving WEB_SECRETS.
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, None, mode='megaui', regenerate=True, empty=True)
        megaui_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'megaui-next': {'image': 'web:1', 'environment': {'EMAIL_PROVIDER': 'test'}},
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {'image': 'dbinit:1'},
            }
        }
        regen = sm.adopt(self.root, None, mode='megaui', regenerate=True, empty=True, model=megaui_model)
        self.assertEqual(regen['megaui-next']['SMTP_PASS'], 'fresh-smtp-secret')
        self.assertEqual(sm.read_env(self.root / 'megaui-next.env').get('SMTP_PASS'), 'fresh-smtp-secret')
        self.assertNotEqual(regen['postgres']['POSTGRES_PASSWORD'], 'old$%')
        self.assertEqual(len(bytes.fromhex(regen['postgres']['POSTGRES_PASSWORD'])), 32)
        self.assertEqual(len(bytes.fromhex(regen['megaui-next']['BETTER_AUTH_SECRET'])), 32)
        migrated_cmp = json.loads((self.root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(set(migrated_cmp['services']), set(sm.CORE_SERVICES) | set(sm.MEGAUI_SERVICES))
        sm._verify_compose_env_paths(migrated_cmp, self.root, set(sm.CORE_SERVICES) | set(sm.MEGAUI_SERVICES), check_project_label=False)
        self.assertFalse(sm._compose_has_service_keys(self.root / 'deploy-local.compose.yml'))
        kept = sm.adopt(self.root, None, mode='megaui', action='keep', model=megaui_model)
        self.assertEqual(kept['megaui-next']['SMTP_PASS'], 'fresh-smtp-secret')

    def test_dl33_auxiliary_credentials_verified_when_applicable(self):
        # 1. storage-only gateway mode requires push-token match.
        (self.root / 'test-account.json').unlink()
        sm.atomic_write(self.root / 'push-token', 'good-push-token\n')

        def make_gw_runtime(container_token):
            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    return pg_ok_row() if command[3] == 'postgres' else ''
                if command[:2] == ['docker', 'exec']:
                    if command[2:] == ['mega2', 'cat', '/etc/mega2/config.gateway.toml']:
                        return '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                    self.assertEqual(command[2:], ['mega2', 'cat', '/run/secrets/mega2-push-token'])
                    return container_token + '\n'
                if '--format' in command and '.Mounts' in command[command.index('--format') + 1]:
                    return json.dumps([
                        {'Destination': '/etc/mega2/config.gateway.toml'},
                        {'Destination': '/run/secrets/mega2-push-token'},
                    ])
                if command[-1] == 'rustfs':
                    return json.dumps(['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'])
                if command[-1] == 'rustfs-init':
                    return json.dumps(['RUSTFS_SECRET_KEY=old-s3'])
                return json.dumps([
                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                    'MEGA_PROFILE=gateway',
                    'MEGA_GIT__PUSH_AUTH=token',
                    'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2',
                ])
            return runtime

        with patch.object(sm, 'quiet', side_effect=make_gw_runtime('wrong-push-token')), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')

        # 2. megaui mode with test-account.json verifies both password and http_token.
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        sm.atomic_write(self.root / 'test-account.json', json.dumps({
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'pw1',
            'http_token': 'tok1',
        }))

        def make_ui_runtime(valid_pw, valid_tok, seen_cmds=None):
            valid_hash = _better_auth_scrypt_hash(valid_pw)

            def runtime(command, payload=''):
                if seen_cmds is not None:
                    seen_cmds.append(list(command))
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    if command[3] == 'postgres':
                        if '-d megaui' in command[6]:
                            if 'information_schema.columns' in payload:
                                return 'user|id\nuser|email\nuser|name\nuser|banned\naccount|userId\naccount|providerId\naccount|password\n'
                            if 'FROM "account"' in payload:
                                name_b64 = base64.b64encode(b'tester').decode('ascii')
                                return f'{valid_hash}|{name_b64}\n'
                        if '-d mega2' in command[6]:
                            if 'information_schema.columns' in payload and 'access_token' in payload:
                                return 'username\ntoken\nexpires_at\n'
                            if 'FROM "access_token"' in payload:
                                return _eval_bounded_token_sql(payload, [('tester', valid_tok)])
                        return pg_ok_row()
                    if command[3] == 'rustfs-init':
                        return ''
                    if command[3] in ('megaui-next', 'mega2'):
                        raise AssertionError(f'sign-in/email/curl request must not be issued: {command}')
                if '--format' in command and '.Config.Cmd' in command[command.index('--format') + 1]:
                    return json.dumps(['service', 'http', '--host', '127.0.0.1', '-p', '9000'])
                svc = command[-1]
                envs = {
                    'rustfs': ['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'],
                    'rustfs-init': ['RUSTFS_SECRET_KEY=old-s3'],
                    'mega2': ['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                              'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                              'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                              'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2'],
                    'megaui-next': ['BETTER_AUTH_SECRET=auth', 'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                                    'MEGA_COLLAB_INTERNAL_TOKEN=collab', 'MEGA2_INTERNAL_MAIL_BEARER=mail',
                                    'S3_ACCESS_KEY_ID=key', 'S3_ACCESS_KEY_SECRET=old-s3',
                                    'DATABASE_URL=postgres://mega2:old%24%25@postgres:5432/megaui'],
                    'megaui-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab'],
                }
                return json.dumps(envs[svc])
            return runtime

        seen = []
        with patch.object(sm, 'quiet', side_effect=make_ui_runtime('other-pw', 'tok1', seen)), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertFalse(any('node' in cmd or 'megaui-next' in cmd for cmd in seen if cmd[:2] == ['docker', 'exec']))

        # Codex R33 P1-2: partial test-account.json (e.g. identity only or missing either credential)
        # must fail closed before publication with LEGACY_AUTH_UNPROVEN and zero file mutation.
        for partial_ta in (
            {'username': 'tester', 'email': 'tester@mega2.local'},
            {'username': 'tester', 'email': 'tester@mega2.local', 'password': 'pw1'},
            {'username': 'tester', 'email': 'tester@mega2.local', 'http_token': 'tok1'},
            {'username': 'tester', 'password': 'pw1', 'http_token': 'tok1'},
            {'email': 'tester@mega2.local', 'password': 'pw1', 'http_token': 'tok1'},
        ):
            with self.subTest(partial_ta=sorted(partial_ta)):
                sm.atomic_write(self.root / 'test-account.json', json.dumps(partial_ta))
                before_partial = self.snapshot()
                seen_partial = []
                with patch.object(sm, 'quiet', side_effect=make_ui_runtime('other-pw', 'tok1', seen_partial)), \
                        self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                    sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
                self.assertEqual(self.snapshot(), before_partial)
                self.assertEqual(seen_partial, [])
                with patch.object(sm, 'quiet', side_effect=make_ui_runtime('pw1', 'tok1')):
                    self.assertFalse(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))

        # Restore complete test-account.json for the remaining megaui checks.
        sm.atomic_write(self.root / 'test-account.json', json.dumps({
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'pw1',
            'http_token': 'tok1',
        }))

        seen = []
        with patch.object(sm, 'quiet', side_effect=make_ui_runtime('pw1', 'other-tok', seen)), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertFalse(any('node' in cmd or 'megaui-next' in cmd for cmd in seen if cmd[:2] == ['docker', 'exec']))

        with patch.object(sm, 'quiet', side_effect=make_ui_runtime('pw1', 'tok1')):
            env = sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertEqual(env['megaui-next']['BETTER_AUTH_SECRET'], 'auth')

        # Storage-only adoption remains unaffected by a partial test-account.json.
        so_ta = self.temp_root / 'so-partial-ta'
        so_ta.mkdir(mode=0o700)
        sm.atomic_write(so_ta / 'deploy-local.compose.yml',
                        'services:\n  mega2:\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n')
        sm.atomic_write(so_ta / 'gateway.json',
                        json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'old-s3'}}}}))
        sm.atomic_write(so_ta / 'rustfs-secret', 'old-s3\n')
        sm.atomic_write(so_ta / 'test-account.json', json.dumps({'username': 'tester', 'email': 'tester@mega2.local'}))
        with patch.object(sm, 'quiet', side_effect=make_ui_runtime('pw1', 'tok1')):
            so_env = sm.apply_local(so_ta, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual(set(so_env), set(sm.CORE_SERVICES))

    def test_dl33_yaml_list_single_quote_and_unsupported_formats(self):
        yaml_ok = (
            "services:\n"
            "  rustfs:\n"
            "    environment:\n"
            "      - RUSTFS_ACCESS_KEY=list_key\n"
            "      - RUSTFS_SECRET_KEY='single''quoted'\n"
        )
        pairs = dict(sm.legacy_pairs(yaml_ok))
        self.assertEqual(pairs['RUSTFS_ACCESS_KEY'], 'list_key')
        self.assertEqual(pairs['RUSTFS_SECRET_KEY'], "single'quoted")

        bad_cases = [
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: "\\x41"\n',
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: ${UNSET_VAR}\n',
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: val # comment\n',
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: &anchor val\n',
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: *alias\n',
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad), self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                list(sm.legacy_pairs(bad))

    def test_dl33_shared_base_environment_requires_the_pinned_upgrade_job(self):
        base = """x-mega2-env: &mega2-env
  MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "base-admin"
services:
  mega2-snowflake-cutover:
    image: local/mega2
    profiles: ["upgrade"]
    environment: *mega2-env
    command: ["service", "migrate", "--confirm-snowflake-cutover"]
  mega2:
    image: local/mega2
    environment: *mega2-env
"""
        self.assertEqual(list(sm._compose_layer_items(base, allow_base_defaults=True)), [
            ('mega2', 'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN', 'base-admin', False),
        ])
        with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm._parse_compose_layers(base)
        for bad in (
            base.replace('*mega2-env', '*other', 1),
            base.replace('  mega2:', '  other:'),
            base.replace('services:', 'x-extra: &mega2-env\n  KEY: value\nservices:'),
            base.replace('services:', '  <<: *another\nservices:'),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                sm._parse_compose_layers(bad, allow_base_defaults=True)
        for bad in (
            base.replace('services:', '  MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: other\nservices:'),
            base.replace('local/mega2', 'local/other', 1),
            base.replace('["upgrade"]', '["other"]'),
            base.replace('"migrate"', '"http"'),
            base.replace('    command:', '    entrypoint: ["sh"]\n    command:'),
            base.replace('    command:', '    env_file: other.env\n    command:'),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._parse_compose_layers(bad, allow_base_defaults=True)

    def test_dl33_fresh_external_create_with_gateway_file_binds_succeeds(self):
        for mode, tpl_name in (('storage-only', 'linux-storage-only-compose.yml'),
                               ('megaui', 'linux-megaui-compose.yml')):
            with self.subTest(mode=mode):
                proj = self.temp_root / f'ext-{mode}' / 'secrets' / 'fresh'
                proj.mkdir(parents=True, mode=0o700)
                base_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'network_mode': 'host',
                            'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                            'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2'},
                        },
                    }
                }
                if mode == 'megaui':
                    base_model['services']['mega2']['environment']['MEGA_OAUTH__WEBSITE_API_BASE_URL'] = 'http://127.0.0.1:7001'
                    base_model['services']['megaui-next'] = {'image': 'genedna/megaui:latest', 'environment': {}}
                    base_model['services']['megaui-collab'] = {'image': 'genedna/megaui-collab:latest', 'environment': {}}
                    base_model['services']['website-db-init'] = {'image': 'genedna/megaui-db-init:latest', 'environment': {}}
                eff_json = self.temp_root / f'eff-{mode}.json'
                eff_json.write_text(json.dumps(base_model), encoding='utf-8')
                gw_json = self.temp_root / f'gw-{mode}.json'
                app.gateway_overlay(str(eff_json), str(gw_json), str(proj), '192.0.2.10', 'git.example.test', '8443', '9443', '10443')
                gw_doc = json.loads(gw_json.read_text(encoding='utf-8'))
                merged = {'services': {k: dict(v) for k, v in base_model['services'].items()}}
                for svc, patch_svc in gw_doc.get('services', {}).items():
                    dst = merged['services'].setdefault(svc, {})
                    if 'volumes' in patch_svc:
                        dst['volumes'] = patch_svc['volumes']
                    if 'environment' in patch_svc:
                        dst.setdefault('environment', {}).update(patch_svc['environment'])
                final_json = self.temp_root / f'final-{mode}.json'
                final_json.write_text(json.dumps(merged), encoding='utf-8')
                cand_yml = self.temp_root / f'cand-{mode}.yml'

                # File bind mounts (config.gateway.toml, push-token) must never crash retained_mounts or stage_wipe.
                self.assertFalse(sm.retained_mounts(merged))
                stage_dir = self.temp_root / f'stage-{mode}'
                stage_dir.mkdir(mode=0o700)
                with patch.object(sm, 'quiet', return_value=''):
                    sm.stage_wipe([str(stage_dir), mode, '127.0.0.1:15433', '', '', str(final_json), str(stage_dir / 'cand.yml')])

                with patch.dict(os.environ, {'DL_BASE_COMPOSE': str(REPO_ROOT / tpl_name)}, clear=False), \
                        patch.object(sm, 'quiet', return_value=''):
                    sm.wizard([str(proj), mode, '127.0.0.1:15433', 'create', '', '', str(final_json), str(cand_yml)])
                self.assertTrue(sm.generation_complete(proj, mode))
                self.assertTrue(cand_yml.is_file())

    def test_dl33_incomplete_saved_envs_without_legacy_refuses_publish(self):
        inc = self.temp_root / 'incomplete'
        inc.mkdir(mode=0o700)
        sm.atomic_write(inc / 'postgres.env', 'POSTGRES_PASSWORD=old$%\n')
        sm.atomic_write(inc / 'rustfs.env', 'RUSTFS_ACCESS_KEY=key\nRUSTFS_SECRET_KEY=old-s3\n')
        before = {p.name: p.read_bytes() for p in inc.iterdir()}
        with patch.object(sm, 'quiet', return_value=''), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.apply_local(inc, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
        self.assertEqual({p.name: p.read_bytes() for p in inc.iterdir()}, before)
        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
            sm.ensure_project_secrets(inc, mode='storage-only', existing=True)
        self.assertEqual({p.name: p.read_bytes() for p in inc.iterdir()}, before)

    def test_dl33_test_account_http_token_probe_uses_read_only_pg_and_never_curls(self):
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        sm.atomic_write(self.root / 'test-account.json', json.dumps({
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'pw1',
            'http_token': 'tok1',
        }))
        pw_hash = _better_auth_scrypt_hash('pw1')

        def run_case(cols_out, table_rows, *, user_cols_out='user|id\nuser|email\nuser|name\nuser|banned\naccount|user_id\naccount|provider_id\naccount|password\n', account_rows=None):
            seen_mega2_sql = []
            seen_mega2_outs = []
            seen_megaui_sql = []
            seen_exec_svcs = []
            default_name_b64 = base64.b64encode(b'tester').decode('ascii')

            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    seen_exec_svcs.append(command[3])
                    if command[3] == 'postgres':
                        if '-d megaui' in command[6]:
                            seen_megaui_sql.append(payload)
                            if 'information_schema.columns' in payload:
                                return user_cols_out
                            return account_rows if account_rows is not None else f'{pw_hash}|{default_name_b64}\n'
                        if '-d mega2' in command[6] and ('access_token' in payload):
                            seen_mega2_sql.append(payload)
                            if 'information_schema.columns' in payload:
                                return cols_out
                            out_rows = _eval_bounded_token_sql(payload, table_rows)
                            seen_mega2_outs.append(out_rows)
                            return out_rows
                        return pg_ok_row()
                    if command[3] == 'rustfs-init':
                        return ''
                    if command[3] == 'mega2':
                        raise AssertionError(f'curl/HTTP write probe on /project must never run: {command}')
                    raise AssertionError(f'unexpected exec: {command}')
                svc = command[-1]
                envs = {
                    'rustfs': ['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'],
                    'rustfs-init': ['RUSTFS_SECRET_KEY=old-s3'],
                    'mega2': ['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                              'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                              'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                              'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2'],
                    'megaui-next': ['BETTER_AUTH_SECRET=auth', 'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                                    'MEGA_COLLAB_INTERNAL_TOKEN=collab', 'MEGA2_INTERNAL_MAIL_BEARER=mail',
                                    'S3_ACCESS_KEY_ID=key', 'S3_ACCESS_KEY_SECRET=old-s3',
                                    'DATABASE_URL=postgres://mega2:old%24%25@postgres:5432/megaui'],
                    'megaui-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab'],
                }
                return json.dumps(envs[svc])

            with patch.object(sm, 'quiet', side_effect=runtime):
                ok = sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root)
            return ok, seen_mega2_sql, seen_exec_svcs, seen_mega2_outs

        # 1. Active non-expired token with expires_at column succeeds, uses BEGIN READ ONLY,
        # never embeds raw token, never transfers unrelated user tokens, and never curls mega2.
        ok, sqls, exec_svcs, outs = run_case(
            'username\ntoken\nexpires_at\n',
            [('other-user', 'unrelated-secret-token'), ('tester', 'tok1')],
        )
        self.assertTrue(ok)
        self.assertNotIn('mega2', exec_svcs)
        self.assertEqual(len(sqls), 2)
        self.assertIn('BEGIN READ ONLY;', sqls[0])
        self.assertIn('ROLLBACK;', sqls[0])
        self.assertIn('BEGIN READ ONLY;', sqls[1])
        self.assertIn('ROLLBACK;', sqls[1])
        self.assertIn("expires_at IS NULL OR expires_at > (NOW() AT TIME ZONE 'UTC')", sqls[1])
        self.assertNotIn('tok1', '\n'.join(sqls))
        self.assertEqual(outs, ['1|0\n'])
        self.assertNotIn('unrelated-secret-token', ''.join(outs))
        self.assertNotIn('other-user', ''.join(outs))

        # 2. Schema without expires_at column also succeeds without referencing expires_at.
        ok_noexp, sqls_noexp, _, outs_noexp = run_case('username\ntoken\n', [('tester', 'tok1')])
        self.assertTrue(ok_noexp)
        self.assertNotIn('expires_at', sqls_noexp[1])
        self.assertNotIn('tok1', '\n'.join(sqls_noexp))
        self.assertEqual(outs_noexp, ['1|0\n'])

        # 3. Expired token (query returns empty/zero verdict) is rejected.
        ok_expired, _, _, outs_exp = run_case('username\ntoken\nexpires_at\n', [])
        self.assertFalse(ok_expired)
        self.assertEqual(outs_exp, ['0|0\n'])

        # 4. Wrong token is rejected.
        ok_wrong, _, _, outs_wrong = run_case('username\ntoken\nexpires_at\n', [('tester', 'wrong-tok')])
        self.assertFalse(ok_wrong)
        self.assertEqual(outs_wrong, ['0|0\n'])

        # 5. Missing table or missing required column refuses without running token SELECT.
        for bad_cols in ('', 'username\n', 'token\n'):
            with self.subTest(bad_cols=bad_cols):
                ok_bad, bad_sqls, _, _ = run_case(bad_cols, [('tester', 'tok1')])
                self.assertFalse(ok_bad)
                self.assertEqual(len(bad_sqls), 1)

    def test_dl33_missing_web_key_on_keep_refuses_and_preserves_bytes(self):
        # Codex P2-1: per-service missing field even when shared across another service (megaui-collab)
        # or missing local DSN in mega2.env must invalidate generation_complete and refuse on keep.
        for idx, (svc_file, missing_key) in enumerate((
            ('megaui-next.env', 'BETTER_AUTH_SECRET='),
            ('megaui-next.env', 'MEGA_COLLAB_INTERNAL_TOKEN='),
        )):
            keep_root = self.temp_root / f'megaui-keep-{idx}'
            keep_root.mkdir(mode=0o700)
            env = sm.ensure_project_secrets(keep_root, mode='megaui')
            self.assertEqual(set(env), {'postgres', 'rustfs', 'rustfs-init', 'mega2', 'megaui-next', 'megaui-collab', 'website-db-init'})
            web_env = keep_root / svc_file
            filtered = '\n'.join(ln for ln in web_env.read_text(encoding='utf-8').splitlines() if not ln.startswith(missing_key)) + '\n'
            sm.atomic_write(web_env, filtered)
            before = web_env.read_bytes()
            self.assertFalse(sm.generation_complete(keep_root, 'megaui'))
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                sm.adopt(keep_root, None, mode='megaui', action='keep')
            self.assertEqual(web_env.read_bytes(), before)
            with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                sm.ensure_project_secrets(keep_root, mode='megaui', existing=True)
            self.assertEqual(web_env.read_bytes(), before)

        so_keep = self.temp_root / 'storage-only-missing-dsn'
        so_keep.mkdir(mode=0o700)
        sm.ensure_project_secrets(so_keep, mode='storage-only')
        mega2_env = so_keep / 'mega2.env'
        sm.atomic_write(mega2_env, '\n'.join(ln for ln in mega2_env.read_text(encoding='utf-8').splitlines() if not ln.startswith('MEGA_DATABASE__DB_URL=')) + '\n')
        before_so = mega2_env.read_bytes()
        self.assertFalse(sm.generation_complete(so_keep, 'storage-only'))
        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.adopt(so_keep, None, mode='storage-only', action='keep')
        self.assertEqual(mega2_env.read_bytes(), before_so)
        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
            sm.ensure_project_secrets(so_keep, mode='storage-only', existing=True)
        self.assertEqual(mega2_env.read_bytes(), before_so)

    def test_dl33_stopped_legacy_stack_and_indeterminate_pg_hba_fail_closed(self):
        with patch.object(sm, 'quiet', return_value=''):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
            with patch('sys.stderr', new_callable=io.StringIO) as err:
                rc = sm.main(['wizard', str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'LEGACY_AUTH_UNPROVEN')

        bad_rules_list = [
            json.dumps([
                {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'db.internal', 'netmask': None, 'auth_method': 'scram-sha-256'},
                {'rule_number': 2, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'trust'},
            ]),
            json.dumps([
                {'rule_number': 1, 'type': 'host', 'database': ['samerole'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'trust'},
                {'rule_number': 2, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'},
            ]),
            json.dumps([
                {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['+admins'], 'address': 'all', 'netmask': None, 'auth_method': 'trust'},
                {'rule_number': 2, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'},
            ]),
            json.dumps([
                {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'fe80::', 'netmask': 'ffff:0000:ffff::', 'auth_method': 'scram-sha-256'},
            ]),
        ]
        for rules in bad_rules_list:
            with patch.object(sm, 'local_pg', return_value=pg_ok_row(rules_json=rules)):
                self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        for rtype in ('hostssl', 'hostnossl', 'hostgssenc', 'hostnogssenc'):
            ssl_rules = json.dumps([
                {'rule_number': 1, 'type': rtype, 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'},
                {'rule_number': 2, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'trust'},
            ])
            self.assertEqual(sm._pg_rule_matches(json.loads(ssl_rules)[0], sm.ipaddress.ip_address('172.18.0.2')), 'indeterminate')
            with patch.object(sm, 'local_pg', return_value=pg_ok_row(rules_json=ssl_rules)):
                self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        with patch.object(sm, 'local_pg', return_value=pg_ok_row(system_user='')):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        with patch.object(sm, 'local_pg', return_value=pg_ok_row(system_user='trust:mega2')):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        with patch.object(sm, 'local_pg', return_value=pg_ok_row(system_user='cert:mega2')):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        with patch.object(sm, 'local_pg', return_value=pg_ok_row(system_user='md5:mega2')):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        md5_rules = json.dumps([
            {'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'md5'},
        ])
        with patch.object(sm, 'local_pg', return_value=pg_ok_row(rules_json=md5_rules, system_user='md5:mega2')):
            self.assertTrue(sm._verify_pg_auth('project', 'old$%'))

    def test_dl33_cli_regenerate_secrets_empty_volumes_succeeds_and_preserves_web(self):
        deploy_dir = self.temp_root / 'cli-regen'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        old_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']
        custom_compose = self.temp_root / 'empty-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        events = []
        real_flock = sm.fcntl.flock

        def spy_flock(fd, op):
            events.append('flock')
            return real_flock(fd, op)

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(empty_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm.fcntl, 'flock', side_effect=spy_flock), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=megaui', '-p', 'demo',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        self.assertEqual(events[0], 'flock')
        new_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']
        self.assertNotEqual(new_pg, old_pg)
        self.assertEqual(len(bytes.fromhex(new_pg)), 32)
        self.assertEqual(sm.read_env(proj_root / 'megaui-next.env')['SMTP_PASS'], 'keep-smtp')

        # Standalone secrets_mgr CLI entrypoint works in isolated mode for --dry-run.
        proc = subprocess.run(
            [sys.executable, '-I', '-B', str(REPO_ROOT / 'scripts' / 'deploy_local' / 'py' / 'secrets_mgr.py'),
             '--dry-run', '--mode=megaui', '-p', 'demo', '--deploy-dir', str(deploy_dir)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD'], new_pg)

    def test_dl33_shell_rollback_restores_generation_marker_and_gateway_create(self):
        state_dir = self.temp_root / 'sh-rollback'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        tmp_dir = self.temp_root / 'sh-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        fail_flag = tmp_dir / 'fail_candidate'
        fail_flag.write_text('1', encoding='utf-8')
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            f'if [[ "$*" == *"config --quiet"* && -f "{fail_flag}" ]]; then\n'
            '  exit 1\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        common_hdr = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{REPO_ROOT / 'linux-storage-only-compose.yml'}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="create"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
BIND_IP="192.0.2.24"; DOMAIN="workspace.mega2.internal"; GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
"""
        proc_fail = subprocess.run(['bash', '-c', common_hdr + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True)
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertFalse((gw_dir / sm.GENERATION_FILE).exists())
        self.assertFalse((gw_dir / 'postgres.env').exists())

        fail_flag.unlink()
        ignore_log = tmp_dir / 'dl_ignore_legacy.log'
        manifest_ok_log = tmp_dir / 'manifest_ok.log'
        # Claude P2-2: post-commit-staged failure drives real dl07_die_pub -> dl07_restore_publication
        # for both absent .generation.json (fresh create) and pre-existing .generation.json (restore).
        post_commit_fail = common_hdr + f"""
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {{
  if [[ "$1" == "commit-staged" ]]; then
    orig_dl_credentials "$@" || return $?
    rm -f "$DLWB_OVERRIDE_FILE"
    return 0
  fi
  orig_dl_credentials "$@"
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
        proc_post = subprocess.run(['bash', '-c', post_commit_fail], capture_output=True, text=True)
        self.assertNotEqual(proc_post.returncode, 0)
        self.assertFalse((gw_dir / sm.GENERATION_FILE).exists())
        self.assertFalse((gw_dir / 'postgres.env').exists())
        self.assertFalse((gw_dir / 'deploy-local.compose.yml').exists())
        final_model_p = tmp_dir / 'final.json'
        final_model_p.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight([str(gw_dir), 'storage-only', 'postgres:5432', 'create', '', '', str(final_model_p), str(gw_dir / 'deploy-local.compose.yml')])
            sm.preflight([str(gw_dir), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_model_p), str(gw_dir / 'deploy-local.compose.yml')])

        # Retry create (including external gateway run) must succeed without stale marker UNMANAGED_VOLUME or CREDENTIAL_CONFLICT,
        # and DL_IGNORE_LEGACY_FILES must match DL-07's `absent <name>` manifest lines.
        retry_full = common_hdr + f"""
ACCESS="external"
prepare_host_volume_dirs() {{ :; }}
dl06_write_scope_evidence() {{ exit 0; }}
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {{
  if [[ "$1" == "stage-candidate" || "$1" == "commit-staged" ]]; then
    printf '%s:%s\\n' "$1" "${{DL_IGNORE_LEGACY_FILES:-}}" >> "{ignore_log}"
    grep -qE '^absent push-token( - 0)?$' "${{DL07_BACKUP_DIR}}/manifest" || exit 97
    printf '%s\\n' "$1" >> "{manifest_ok_log}"
  fi
  orig_dl_credentials "$@"
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
        proc_ok = subprocess.run(['bash', '-c', retry_full], capture_output=True, text=True)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        ignore_lines = ignore_log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(ignore_lines), 2)
        self.assertEqual(manifest_ok_log.read_text(encoding='utf-8').splitlines(), ['stage-candidate', 'commit-staged'])
        for line in ignore_lines:
            self.assertIn('push-token', line.split(':', 1)[1].split(','))
        self.assertTrue(sm.generation_complete(gw_dir, 'storage-only'))
        self.assertTrue((gw_dir / 'deploy-local.compose.yml').is_file())
        self.assertTrue((gw_dir / 'push-token').is_file())

        # Post-commit-staged failure on an existing complete generation restores exact prior .generation.json and env bytes.
        prior_gen_bytes = (gw_dir / sm.GENERATION_FILE).read_bytes()
        prior_pg_bytes = (gw_dir / 'postgres.env').read_bytes()
        prior_cmp_bytes = (gw_dir / 'deploy-local.compose.yml').read_bytes()
        post_keep_fail = common_hdr + """
VOLUME_ACTION="keep"
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {
  if [[ "$1" == "commit-staged" ]]; then
    orig_dl_credentials "$@" || return $?
    rm -f "$DLWB_OVERRIDE_FILE"
    return 0
  fi
  orig_dl_credentials "$@"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
        proc_keep_fail = subprocess.run(['bash', '-c', post_keep_fail], capture_output=True, text=True)
        self.assertNotEqual(proc_keep_fail.returncode, 0)
        self.assertEqual((gw_dir / sm.GENERATION_FILE).read_bytes(), prior_gen_bytes)
        self.assertEqual((gw_dir / 'postgres.env').read_bytes(), prior_pg_bytes)
        self.assertEqual((gw_dir / 'deploy-local.compose.yml').read_bytes(), prior_cmp_bytes)

    def test_dl33_cli_conflicting_dry_run_flags_refused_before_lock_or_write(self):
        deploy_dir = self.temp_root / 'conflict-dry'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        before = {p.name: p.read_bytes() for p in proj_root.iterdir()}
        custom_compose = self.temp_root / 'dry-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        base_argv = [
            '--non-interactive', '--mode=megaui', '-p', 'demo',
            '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
        ]
        for conflict_tail in (
            ['--dry-run', '--set', 'deployment.dry_run=false'],
            ['--set', 'deployment.dry_run=false', '--dry-run'],
            ['--dry-run', '--set=deployment.dry_run=false'],
        ):
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                    patch.object(sm.fcntl, 'flock', side_effect=AssertionError('flock must not run')), \
                    patch.object(sm, 'quiet', side_effect=AssertionError('docker must not run')):
                with self.assertRaisesRegex(sm.Refusal, '^CONFLICTING_ARGUMENT$'):
                    sm.cli(base_argv + conflict_tail)
            self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before)

        # Verify on a fresh empty deploy_dir (both orders) that neither root nor install.lock is created.
        for tail in (
            ['--dry-run', '--set', 'deployment.dry_run=false'],
            ['--set', 'deployment.dry_run=false', '--dry-run'],
        ):
            fresh_deploy = self.temp_root / 'fresh-conflict-dry'
            fresh_deploy.mkdir(mode=0o700, exist_ok=True)
            empty_before = list(fresh_deploy.iterdir())
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(fresh_deploy)}, clear=False), \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                rc = sm.main(base_argv + tail)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'CONFLICTING_ARGUMENT')
            self.assertEqual(list(fresh_deploy.iterdir()), empty_before)

    def test_dl33_cli_regenerate_refuses_driver_opts_bind_and_unknown_driver(self):
        deploy_dir = self.temp_root / 'driver-regen'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        before = {p.name: p.read_bytes() for p in proj_root.iterdir()}
        custom_compose = self.temp_root / 'driver-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        nonempty_host = self.temp_root / 'retained-host-pg'
        nonempty_host.mkdir(mode=0o700)
        (nonempty_host / 'PG_VERSION').write_text('18', encoding='utf-8')

        bad_volume_specs = [
            {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(self.temp_root)}},
            {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(nonempty_host)}},
            {'driver': 'local', 'driver_opts': {'type': 'nfs', 'o': 'addr=10.0.0.1', 'device': ':/pg'}},
            {'driver': 'nfs'},
        ]
        for vol_spec in bad_volume_specs:
            model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                    'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                },
                'volumes': {'pg_data': vol_spec},
            }

            def fake_quiet(command, payload='', *, _m=model):
                if command[:2] == ['docker', 'compose'] and '--format' in command:
                    return json.dumps(_m)
                if command[:3] == ['docker', 'ps', '-aq']:
                    return ''
                if command[:3] == ['docker', 'volume', 'ls']:
                    return ''
                raise AssertionError(f'unexpected quiet: {command}')

            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                    patch.object(sm, 'quiet', side_effect=fake_quiet), \
                    self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--mode=megaui', '-p', 'demo',
                    '--set', f'compose.file={custom_compose}',
                    '--regenerate-secrets',
                ])
            after = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
            self.assertEqual(after, {k: v for k, v in before.items() if k != 'install.lock'})

    def test_dl33_cli_regenerate_storage_only_retires_megaui_envs_and_keeps_cleanly(self):
        deploy_dir = self.temp_root / 'regen-storage-only'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        old_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']
        custom_compose = self.temp_root / 'storage-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        (deploy_dir / 'linux-megaui-compose.yml').write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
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

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])

        for obsolete in sm.MEGAUI_SERVICES:
            self.assertFalse((proj_root / f'{obsolete}.env').exists())
        saved = sm.saved_values(proj_root)
        self.assertNotEqual(saved[sm.PG], old_pg)
        self.assertEqual(len(bytes.fromhex(saved[sm.PG])), 32)
        self.assertTrue(sm.generation_complete(proj_root, 'storage-only'))

        # Subsequent keep must succeed cleanly and match every remaining file byte-for-byte.
        before_keep = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        kept = sm.adopt(proj_root, None, mode='storage-only', action='keep')
        self.assertEqual(set(kept), set(sm.CORE_SERVICES))
        self.assertEqual(kept['postgres']['POSTGRES_PASSWORD'], saved[sm.PG])
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before_keep)

        # Codex R18 P1-1: when deploy-local.compose.yml exists referencing retired MegaUI env_files,
        # regenerating storage-only atomically updates deploy-local.compose.yml without retired refs
        # (and fails closed preserving existing envs & compose when model is missing, mismatched, or commit fails).
        proj_cmp = deploy_dir / 'secrets' / 'democmp'
        proj_cmp.mkdir(parents=True, mode=0o700)
        megaui_env_full = sm.ensure_project_secrets(proj_cmp, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        megaui_full_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'k', 'RUSTFS_SECRET_KEY': 's'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'megaui-next': {'image': 'web:1'},
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {'image': 'dbinit:1'},
            },
            'volumes': {'pg_data': {}},
        }
        sm.write_model(proj_cmp, megaui_full_model, megaui_env_full, {'deployment.mode': 'megaui'}, check_project_label=False)
        before_cmp_files = {p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}
        self.assertIn('megaui-next.env', (proj_cmp / 'deploy-local.compose.yml').read_text(encoding='utf-8'))

        # Missing model or mismatched MegaUI model fails closed with CREDENTIAL_CONFLICT preserving every file.
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True)
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_cmp_files)
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True, model=megaui_full_model, values={'deployment.mode': 'storage-only'})
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_cmp_files)

        # Injected compose atomic_write error rolls back both retired MegaUI envs and prior deploy-local.compose.yml.
        orig_atomic = sm.atomic_write
        def fail_compose_atomic(path, text):
            if Path(path) == proj_cmp / 'deploy-local.compose.yml':
                raise OSError('simulated ENOSPC on compose')
            return orig_atomic(path, text)
        with patch.object(sm, 'atomic_write', side_effect=fail_compose_atomic):
            with self.assertRaises(OSError):
                sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True, model=empty_model, values={'deployment.mode': 'storage-only'})
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_cmp_files)

        # Codex R22 P1-1 (part A): nested publish() ROLLBACK_FAILED must NOT have .generation.json overwritten with prev_gen.
        orig_restore = sm._restore_file
        def fail_megaui_restore(path, text, mode_bits=0o600):
            if Path(path).name == 'megaui-next.env':
                raise OSError('simulated restore failure on megaui-next.env')
            return orig_restore(path, text, mode_bits)
        orig_sync_dir = sm.sync_dir
        sync_hit = {'done': False}
        def fail_publish_sync(root_arg):
            if Path(root_arg) == proj_cmp and not sync_hit['done']:
                sync_hit['done'] = True
                raise OSError('simulated failure syncing publish inside publish()')
            return orig_sync_dir(root_arg)
        def fail_nested_publish_and_restore(path, text):
            if Path(path).name == 'megaui-next.env':
                raise OSError('simulated publish rollback failure on megaui-next.env')
            return orig_atomic(path, text)
        with patch.object(sm, 'sync_dir', side_effect=fail_publish_sync), \
                patch.object(sm, 'atomic_write', side_effect=fail_nested_publish_and_restore), \
                self.assertRaisesRegex(sm.Refusal, '^ROLLBACK_FAILED$'):
            sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True, model=empty_model, values={'deployment.mode': 'storage-only'})
        gen_nested = json.loads((proj_cmp / sm.GENERATION_FILE).read_text(encoding='utf-8'))
        self.assertFalse(gen_nested['complete'])
        self.assertTrue(gen_nested.get('rollback_failed'))
        # Restore proj_cmp before part B.
        for name, raw in before_cmp_files.items():
            sm.atomic_write(proj_cmp / name, raw.decode('utf-8'))

        # Codex R22 P1-1 (part B): post-publish compose write failure + _restore_file failure on megaui-next.env
        # retains incomplete rollback_failed marker with failed_files and raises ROLLBACK_FAILED.
        with patch.object(sm, 'atomic_write', side_effect=fail_compose_atomic), \
                patch.object(sm, '_restore_file', side_effect=fail_megaui_restore), \
                self.assertRaisesRegex(sm.Refusal, '^ROLLBACK_FAILED$'):
            sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True, model=empty_model, values={'deployment.mode': 'storage-only'})
        gen_after_rb_fail = json.loads((proj_cmp / sm.GENERATION_FILE).read_text(encoding='utf-8'))
        self.assertFalse(gen_after_rb_fail['complete'])
        self.assertTrue(gen_after_rb_fail.get('rollback_failed'))
        self.assertIn('megaui-next.env', gen_after_rb_fail.get('failed_files', []))
        for name, raw in before_cmp_files.items():
            sm.atomic_write(proj_cmp / name, raw.decode('utf-8'))

        # Claude R23 N1 (kills rb_extra_ignore): failure on gateway.json write + _restore_file failure on deploy-local.compose.yml
        # records deploy-local.compose.yml in failed_files and raises ROLLBACK_FAILED.
        sm.atomic_write(proj_cmp / 'gateway.json', json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'legacy-s3'}}}}))
        def fail_gw_atomic(path, text):
            if Path(path) == proj_cmp / 'gateway.json':
                raise OSError('simulated ENOSPC on gateway.json')
            return orig_atomic(path, text)
        def fail_compose_restore(path, text, mode_bits=0o600):
            if Path(path) == proj_cmp / 'deploy-local.compose.yml':
                raise OSError('simulated restore failure on deploy-local.compose.yml')
            return orig_restore(path, text, mode_bits)
        with patch.object(sm, 'atomic_write', side_effect=fail_gw_atomic), \
                patch.object(sm, '_restore_file', side_effect=fail_compose_restore), \
                self.assertRaisesRegex(sm.Refusal, '^ROLLBACK_FAILED$'):
            sm.adopt(proj_cmp, None, mode='storage-only', empty=True, regenerate=True, model=empty_model, values={'deployment.mode': 'storage-only'})
        gen_cmp_rb_fail = json.loads((proj_cmp / sm.GENERATION_FILE).read_text(encoding='utf-8'))
        self.assertFalse(gen_cmp_rb_fail['complete'])
        self.assertTrue(gen_cmp_rb_fail.get('rollback_failed'))
        self.assertIn('deploy-local.compose.yml', gen_cmp_rb_fail.get('failed_files', []))
        (proj_cmp / 'gateway.json').unlink(missing_ok=True)
        for name, raw in before_cmp_files.items():
            sm.atomic_write(proj_cmp / name, raw.decode('utf-8'))

        # Codex R22 P1-2: legacy credential-bearing gateway.json is sanitized atomically during regeneration
        # (preserving unrelated gateway metadata), and non-JSON credential-bearing gateway.json fails before writes.
        gw_dep = self.temp_root / 'regen-gw-clean'
        gw_root = gw_dep / 'secrets' / 'demogw'
        gw_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        (gw_dep / 'linux-megaui-compose.yml').write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        old_gw_saved = sm.saved_values(gw_root)
        sm.atomic_write(
            gw_root / 'gateway.json',
            json.dumps({
                'services': {
                    'rustfs': {
                        'image': 'rustfs/rustfs:1.0.7',
                        'labels': {'com.mega2.role': 'storage'},
                        'ports': ['127.0.0.1:29000:9000'],
                        'environment': {
                            'RUSTFS_ACCESS_KEY': old_gw_saved[sm.ACCESS],
                            'RUSTFS_SECRET_KEY': old_gw_saved[sm.S3],
                            'RUSTFS_CONSOLE_ADDRESS': ':9001',
                        },
                    }
                }
            }),
        )
        # Ambiguous non-JSON credential-bearing gateway.json refuses before mutating any saved env.
        gw_amb_dep = self.temp_root / 'regen-gw-ambig'
        gw_amb_root = gw_amb_dep / 'secrets' / 'demoamb'
        gw_amb_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(gw_amb_root, mode='storage-only')
        sm.atomic_write(
            gw_amb_root / 'gateway.json',
            'services:\n  rustfs:\n    environment:\n      RUSTFS_SECRET_KEY: old\n',
        )
        before_amb = {p.name: p.read_bytes() for p in gw_amb_root.iterdir()}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(gw_amb_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demoamb',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        self.assertEqual({p.name: p.read_bytes() for p in gw_amb_root.iterdir() if p.name != 'install.lock'}, before_amb)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(gw_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demogw',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        self.assertTrue(sm.generation_complete(gw_root, 'storage-only'))
        gw_sanitized = json.loads((gw_root / 'gateway.json').read_text(encoding='utf-8'))
        rfs_gw = gw_sanitized['services']['rustfs']
        self.assertEqual(rfs_gw['labels'], {'com.mega2.role': 'storage'})
        self.assertEqual(rfs_gw['ports'], ['127.0.0.1:29000:9000'])
        self.assertEqual(rfs_gw['environment'], {'RUSTFS_CONSOLE_ADDRESS': ':9001'})
        kept_gw = sm.adopt(gw_root, None, mode='storage-only', action='keep')
        self.assertEqual(kept_gw['rustfs']['RUSTFS_SECRET_KEY'], sm.saved_values(gw_root)[sm.S3])

        # Claude R24 P2-1: list-form environment and env_file branches of _sanitize_legacy_gateway_json.
        for shape_name in ('list_env', 'env_file_list'):
            with self.subTest(gateway_shape=shape_name):
                s_dep = self.temp_root / f'regen-gw-{shape_name}'
                s_root = s_dep / 'secrets' / f'demo_{shape_name}'
                s_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(s_root, mode='storage-only')
                old_s_s3 = sm.saved_values(s_root)[sm.S3]
                if shape_name == 'list_env':
                    gw_doc = {
                        'services': {
                            'rustfs': {
                                'environment': [
                                    f'RUSTFS_SECRET_KEY={old_s_s3}',
                                    'RUSTFS_CONSOLE_ADDRESS=:9001',
                                ],
                            },
                        },
                    }
                else:
                    cred_ef = s_root / 'gw-cred.env'
                    non_cred_ef = s_root / 'gw-keep.env'
                    sm.atomic_write(cred_ef, f'RUSTFS_SECRET_KEY={old_s_s3}\n')
                    sm.atomic_write(non_cred_ef, 'RUSTFS_CONSOLE_ADDRESS=:9001\n')
                    gw_doc = {
                        'services': {
                            'rustfs': {
                                'env_file': [str(cred_ef), str(non_cred_ef)],
                            },
                        },
                    }
                sm.atomic_write(s_root / 'gateway.json', json.dumps(gw_doc))
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(s_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet):
                    sm.cli([
                        '--non-interactive', '--mode=storage-only', '-p', f'demo_{shape_name}',
                        '--set', f'compose.file={custom_compose}',
                        '--regenerate-secrets',
                    ])
                self.assertTrue(sm.generation_complete(s_root, 'storage-only'))
                san = json.loads((s_root / 'gateway.json').read_text(encoding='utf-8'))
                rfs_san = san['services']['rustfs']
                if shape_name == 'list_env':
                    self.assertEqual(rfs_san['environment'], ['RUSTFS_CONSOLE_ADDRESS=:9001'])
                else:
                    self.assertEqual(rfs_san['env_file'], [str(s_root / 'gw-keep.env')])
                for _svc, _k, _v, _r in sm._compose_layer_items((s_root / 'gateway.json').read_text(encoding='utf-8'), root=s_root, resolve_env_files=True):
                    self.assertNotIn(_k, sm.SERVICE_KEYS)
                kept_shape = sm.adopt(s_root, None, mode='storage-only', action='keep')
                self.assertEqual(kept_shape['rustfs']['RUSTFS_SECRET_KEY'], sm.saved_values(s_root)[sm.S3])

        # Codex R27 P2-1: mixed credential + non-credential entries in gateway.json env_file refuse UNSUPPORTED_LEGACY_FORMAT before mutation.
        mix_gw_dep = self.temp_root / 'regen-gw-mixed-ef'
        mix_gw_root = mix_gw_dep / 'secrets' / 'demo_gw_mixed'
        mix_gw_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(mix_gw_root, mode='storage-only')
        old_mix_s3 = sm.saved_values(mix_gw_root)[sm.S3]
        mix_ef = mix_gw_root / 'gw-mixed.env'
        sm.atomic_write(mix_ef, f'RUSTFS_SECRET_KEY={old_mix_s3}\nRUSTFS_CONSOLE_ADDRESS=:9001\n')
        sm.atomic_write(mix_gw_root / 'gateway.json', json.dumps({'services': {'rustfs': {'env_file': [str(mix_ef)]}}}))
        before_mix_gw = {p.name: p.read_bytes() for p in mix_gw_root.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(mix_gw_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo_gw_mixed',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        self.assertEqual({p.name: p.read_bytes() for p in mix_gw_root.iterdir() if p.name != 'install.lock'}, before_mix_gw)

        # Claude R23 P2-1: _commit_model_tx(..., gateway_text=clean_gw_text) branch during --regenerate-secrets
        # when BOTH deploy-local.compose.yml references retired MegaUI env files AND gateway.json holds legacy credentials.
        gw_cmp_dep = self.temp_root / 'regen-gw-compose-tx'
        gw_cmp_root = gw_cmp_dep / 'secrets' / 'demogwcmp'
        gw_cmp_root.mkdir(parents=True, mode=0o700)
        gw_cmp_env = sm.ensure_project_secrets(gw_cmp_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        sm.write_model(gw_cmp_root, megaui_full_model, gw_cmp_env, {'deployment.mode': 'megaui'}, check_project_label=False)
        old_gwc_saved = sm.saved_values(gw_cmp_root)
        sm.atomic_write(
            gw_cmp_root / 'gateway.json',
            json.dumps({
                'services': {
                    'rustfs': {
                        'labels': {'com.mega2.role': 'storage'},
                        'environment': {
                            'RUSTFS_SECRET_KEY': old_gwc_saved[sm.S3],
                            'RUSTFS_CONSOLE_ENABLE': 'false',
                        },
                    },
                    'mega2': {
                        'environment': {
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': old_gwc_saved[sm.S3],
                        },
                    },
                }
            }),
        )
        sm.adopt(gw_cmp_root, None, mode='storage-only', empty=True, regenerate=True, model=empty_model, values={'deployment.mode': 'storage-only'})
        self.assertTrue(sm.generation_complete(gw_cmp_root, 'storage-only'))
        gw_cmp_san = json.loads((gw_cmp_root / 'gateway.json').read_text(encoding='utf-8'))
        self.assertEqual(gw_cmp_san['services']['rustfs']['labels'], {'com.mega2.role': 'storage'})
        self.assertEqual(gw_cmp_san['services']['rustfs']['environment'], {'RUSTFS_CONSOLE_ENABLE': 'false'})
        self.assertNotIn('environment', gw_cmp_san['services']['mega2'])
        for _svc, _k, _v, _r in sm._compose_layer_items((gw_cmp_root / 'gateway.json').read_text(encoding='utf-8')):
            self.assertNotIn(_k, sm.SERVICE_KEYS)
        kept_gw_cmp = sm.adopt(gw_cmp_root, None, mode='storage-only', action='keep')
        self.assertEqual(kept_gw_cmp['rustfs']['RUSTFS_SECRET_KEY'], sm.saved_values(gw_cmp_root)[sm.S3])

        # Claude P2-1 + N1: YAML-formatted deploy-local.compose.yml referencing retired MegaUI env_file
        # must also trigger compose migration AND respect --dry-run with zero writes (kills r15_dry_writes & r15_regex_never).
        sm.atomic_write(
            proj_cmp / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    env_file:\n'
            f'      - path: {proj_cmp / "postgres.env"}\n'
            '        format: raw\n'
            '  megaui-next:\n'
            '    env_file:\n'
            f'      - path: {proj_cmp / "megaui-next.env"}\n'
            '        format: raw\n',
        )
        before_yaml_cmp = {p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}
        self.assertTrue(sm._compose_references_retired_envs(proj_cmp / 'deploy-local.compose.yml', sm.MEGAUI_SERVICES))
        sm.adopt(
            proj_cmp, None, mode='storage-only', empty=True, regenerate=True,
            dry_run=True, model=empty_model, values={'deployment.mode': 'storage-only'},
        )
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_yaml_cmp)
        tpl_so_f = self.temp_root / 'retire-so-tpl.yml'
        tpl_so_f.write_text('services:\n  postgres:\n    image: postgres:18\n', encoding='utf-8')
        dry_ret_bin = self.temp_root / 'retire-dry-bin'
        dry_ret_bin.mkdir(mode=0o700)
        fake_ret_docker = dry_ret_bin / 'docker'
        fake_ret_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{json.dumps(empty_model)}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_ret_docker.chmod(0o700)
        with patch.dict(os.environ, {'PATH': f"{dry_ret_bin}:{os.environ['PATH']}"}, clear=False):
            out_dr, err_dr = io.StringIO(), io.StringIO()
            rc_dr = app.cli_main(
                [
                    '--dry-run', '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=democmp',
                    '--set', f'compose.file={tpl_so_f}',
                    '--regenerate-secrets',
                ],
                environ={'PATH': f"{dry_ret_bin}:{os.environ['PATH']}", 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                stdout=out_dr, stderr=err_dr,
            )
        self.assertEqual(rc_dr, 0, err_dr.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_yaml_cmp)

        # Valid empty storage-only model atomically updates deploy-local.compose.yml and retires obsolete envs cleanly.
        storage_only_tpl = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'k', 'RUSTFS_SECRET_KEY': 's'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        with patch.object(sm, 'retained_project', return_value=False):
            sm.regenerate_project(proj_cmp, {'deployment.mode': 'storage-only', 'deployment.project_name': 'democmp'}, existing=False, model=storage_only_tpl)
        for obsolete in sm.MEGAUI_SERVICES:
            self.assertFalse((proj_cmp / f'{obsolete}.env').exists())
        rendered_cmp = json.loads((proj_cmp / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(set(rendered_cmp['services']), set(sm.CORE_SERVICES))
        self.assertFalse(sm._compose_references_retired_envs(proj_cmp / 'deploy-local.compose.yml', sm.MEGAUI_SERVICES))
        sm._verify_compose_env_paths(rendered_cmp, proj_cmp, set(sm.CORE_SERVICES), check_project_label=True)
        self.assertTrue(sm.generation_complete(proj_cmp, 'storage-only'))

    def test_dl33_main_cli_scope_and_print_config_no_dir_creation(self):
        nonexistent = self.temp_root / 'no-dir-created'
        for bad_argv in (
            ['bogus-subcommand'],
            ['--non-interactive', '--mode=storage-only', '--deploy-dir', str(nonexistent)],
        ):
            with patch('sys.stderr', new_callable=io.StringIO) as err:
                rc = sm.main(bad_argv)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'UNKNOWN_ARGUMENT')
            self.assertFalse(nonexistent.exists())

        with patch('sys.stdout', new_callable=io.StringIO) as out:
            rc = sm.main(['--print-config', '--mode=storage-only', '-p', 'demo', '--deploy-dir', str(nonexistent)])
        self.assertEqual(rc, 0)
        doc = json.loads(out.getvalue())
        self.assertEqual(doc['values']['deployment.project_name'], 'demo')
        self.assertFalse(nonexistent.exists())

    def test_dl33_installer_regenerate_secrets_empty_volumes_and_retained_refusal(self):
        deploy_dir = self.temp_root / 'inst-regen-deploy'
        home_dir = self.temp_root / 'inst-regen-home'
        home_dir.mkdir(mode=0o700)
        proj_root = deploy_dir / 'secrets' / 'mega2'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        old_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']

        custom_compose = self.temp_root / 'inst-empty-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        })
        bin_dir = self.temp_root / 'inst-regen-bin'
        bin_dir.mkdir(mode=0o700)
        vol_flag = bin_dir / 'has-volume'
        install_authority_docker(bin_dir / 'docker')
        env_clean = {
            'FAKE_COMPOSE_MODEL': empty_model,
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }

        ok_proc = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ],
            env=env_clean,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        new_pg = sm.read_env(proj_root / 'postgres.env')['POSTGRES_PASSWORD']
        self.assertNotEqual(new_pg, old_pg)
        self.assertEqual(len(bytes.fromhex(new_pg)), 32)
        self.assertTrue(sm.generation_complete(proj_root, 'storage-only'))

        # Retained volume refuses with ROTATION_REQUIRED and leaves live files byte-identical.
        vol_flag.write_text('1', encoding='utf-8')
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        refused = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ],
            env=env_clean,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stderr)['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl33_installer_dry_run_adoption_probe_fails_closed_with_zero_writes(self):
        home_dir = self.temp_root / 'inst-dry-home'
        home_dir.mkdir(mode=0o700)
        clean_deploy = self.temp_root / 'clean-dry-deploy'
        bin_dir = self.temp_root / 'inst-dry-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text('#!/usr/bin/env bash\nexit 1\n', encoding='utf-8')
        fake_docker.chmod(0o700)
        clean_env = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(clean_deploy),
        }
        # Clean --non-interactive --dry-run preview without legacy artifacts still succeeds.
        clean_proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--dry-run', '--mode=storage-only'],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(clean_proc.returncode, 0, clean_proc.stderr)
        self.assertTrue(json.loads(clean_proc.stdout)['values']['deployment.dry_run'])
        self.assertFalse(clean_deploy.exists())

        # Legacy deployment with failing probe fails closed on --non-interactive --dry-run with zero writes to secrets/.
        legacy_deploy = self.temp_root / 'inst-legacy-dry'
        proj_root = legacy_deploy / 'secrets' / 'mega2'
        proj_root.parent.mkdir(parents=True, mode=0o700)
        shutil.copytree(self.root, proj_root)
        before = {p.name: p.read_bytes() for p in proj_root.iterdir()}
        legacy_env = dict(clean_env, MEGA2_DEPLOY_DIR=str(legacy_deploy))
        failed_proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--dry-run', '--mode=storage-only'],
            env=legacy_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(failed_proc.returncode, 2)
        self.assertEqual(json.loads(failed_proc.stderr)['error']['code'], 'LEGACY_AUTH_UNPROVEN')
        self.assertEqual(failed_proc.stdout, '')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before)

        # Conflicting legacy value also fails closed on --non-interactive --dry-run with zero writes.
        sm.atomic_write(proj_root / 'rustfs-secret', 'conflicting-secret\n')
        before_conflict = {p.name: p.read_bytes() for p in proj_root.iterdir()}
        conflict_proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--dry-run', '--mode=storage-only'],
            env=legacy_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(conflict_proc.returncode, 2)
        self.assertEqual(json.loads(conflict_proc.stderr)['error']['code'], 'CREDENTIAL_CONFLICT')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before_conflict)

    def test_dl33_regenerate_reads_saved_deploy_state_postgres_dir(self):
        deploy_dir = self.temp_root / 'saved-state-regen'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}

        pgdata = self.temp_root / 'saved-pgdata'
        pgdata.mkdir(mode=0o700)
        (pgdata / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
        options_schema.apply_value(st, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(st, 'paths.postgres_dir', str(pgdata), 'tui', environ={})
        state_path = deploy_dir / 'deploy-state.json'
        options_schema.save_state(st, state_path, environ={})

        custom_compose = self.temp_root / 'saved-empty-compose.yml'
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

        clean_env = {k: v for k, v in os.environ.items() if k != 'MEGA2_POSTGRES_DIR'}
        clean_env['MEGA2_DEPLOY_DIR'] = str(deploy_dir)
        with patch.dict(os.environ, clean_env, clear=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'demo',
                    '--set', f'compose.file={custom_compose}',
                    '--regenerate-secrets',
                ])
            # Also verify public app.cli_main loads saved deploy-state.json storage path without env override.
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

        # Codex P2-3: with no preexisting secrets/demo directory, pre-lock refusal leaves secrets/demo and install.lock absent.
        fresh_deploy = self.temp_root / 'saved-state-regen-fresh'
        fresh_deploy.mkdir(mode=0o700)
        st_fresh = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(fresh_deploy)})
        options_schema.apply_value(st_fresh, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(st_fresh, 'paths.postgres_dir', str(pgdata), 'tui', environ={})
        options_schema.save_state(st_fresh, fresh_deploy / 'deploy-state.json', environ={})
        fresh_env = {k: v for k, v in os.environ.items() if k != 'MEGA2_POSTGRES_DIR'}
        fresh_env['MEGA2_DEPLOY_DIR'] = str(fresh_deploy)
        with patch.dict(os.environ, fresh_env, clear=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'demo',
                    '--set', f'compose.file={custom_compose}',
                    '--regenerate-secrets',
                ])
            out_f, err_f = io.StringIO(), io.StringIO()
            rc_f = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(fresh_deploy)},
                stdout=out_f,
                stderr=err_f,
            )
            self.assertEqual((rc_f, out_f.getvalue()), (2, ''))
            self.assertEqual(json.loads(err_f.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertFalse((fresh_deploy / 'secrets' / 'demo').exists())
        self.assertFalse((fresh_deploy / 'secrets').exists())

        # Corrupt/unreadable deploy-state.json also fails closed without regenerating.
        state_path.write_text('{bad json', encoding='utf-8')
        with patch.dict(os.environ, clean_env, clear=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_SAVED_STATE$'):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'demo',
                    '--set', f'compose.file={custom_compose}',
                    '--regenerate-secrets',
                ])
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl33_failed_rollback_retains_incomplete_generation_and_reports_failure(self):
        proj_root = self.temp_root / 'rb-fail'
        proj_root.mkdir(mode=0o700)
        old_env = sm.ensure_project_secrets(proj_root, mode='megaui')
        old_auth = sm.read_env(proj_root / 'megaui-next.env')['BETTER_AUTH_SECRET']
        new_env = {svc: dict(vals) for svc, vals in old_env.items()}
        new_env['megaui-next']['BETTER_AUTH_SECRET'] = '00' * 32

        real_atomic_write = sm.atomic_write
        regen_fault_injected = False
        rollback_fault_injected = False

        def faulty_atomic_write(path, text):
            nonlocal regen_fault_injected, rollback_fault_injected
            p = Path(path)
            if p.name == sm.GENERATION_FILE and '"complete": true' in text and not regen_fault_injected:
                regen_fault_injected = True
                raise OSError('injected write failure during regeneration')
            if regen_fault_injected and p.name == 'megaui-next.env' and not rollback_fault_injected:
                rollback_fault_injected = True
                raise OSError('injected write failure during megaui-next.env rollback')
            return real_atomic_write(path, text)

        with patch.object(sm, 'atomic_write', side_effect=faulty_atomic_write), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaisesRegex(sm.Refusal, '^ROLLBACK_FAILED$'):
                sm.publish(proj_root, new_env)

        self.assertTrue(regen_fault_injected)
        self.assertTrue(rollback_fault_injected)
        self.assertIn('megaui-next.env', err.getvalue())
        gen_doc = json.loads(sm.read_private(proj_root / sm.GENERATION_FILE))
        self.assertIs(gen_doc['complete'], False)
        self.assertFalse(sm.generation_complete(proj_root, 'megaui'))
        self.assertNotEqual(sm.read_env(proj_root / 'megaui-next.env')['BETTER_AUTH_SECRET'], old_auth)
        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.adopt(proj_root, None, mode='megaui')

    def test_dl33_commit_staged_refuses_disappeared_legacy_source(self):
        stage_dir = self.temp_root / 'stage-missing-src'
        staged_compose = self.temp_root / 'staged-compose.json'
        final_json = self.temp_root / 'final-missing.json'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', return_value=True):
            sm.stage_candidate([
                str(self.root), 'storage-only', 'postgres:5432', 'keep',
                '', '', str(final_json), str(staged_compose), str(stage_dir),
            ])
        (self.root / 'deploy-local.compose.yml').unlink()
        before = self.snapshot()
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                sm.commit_staged([
                    str(self.root), 'storage-only', 'postgres:5432', 'keep',
                    '', '', str(final_json), str(staged_compose), str(stage_dir),
                ])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.root.glob('*.env')))
        self.assertFalse((self.root / sm.GENERATION_FILE).exists())

    def test_dl33_incomplete_generation_saved_vs_legacy_conflict_both_required_and_web(self):
        megaui_root = self.temp_root / 'incomplete-conflict'
        megaui_root.mkdir(mode=0o700)
        sm.atomic_write(
            megaui_root / 'deploy-local.compose.yml',
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
            '      MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID: "key"\n'
            '      MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY: "old-s3"\n'
            '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
            '  megaui-next:\n'
            '    environment:\n'
            '      BETTER_AUTH_SECRET: "auth"\n'
            '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
            '      SMTP_PASS: "legacy-smtp"\n'
            '  megaui-collab:\n'
            '    environment:\n'
            '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n',
        )
        sm.atomic_write(
            megaui_root / sm.GENERATION_FILE,
            json.dumps({'version': 1, 'complete': False, 'files': ['postgres.env', 'megaui-next.env']}) + '\n',
        )

        def fail_probe(*_args, **_kwargs):
            raise AssertionError('live_probe must not run on credential conflict')

        # Required key conflict in saved env against legacy overlay -> CREDENTIAL_CONFLICT, byte-identical.
        sm.atomic_write(
            megaui_root / 'megaui-next.env',
            'BETTER_AUTH_SECRET=saved-different-auth\nSMTP_PASS=legacy-smtp\n',
        )
        before_req = {p.name: p.read_bytes() for p in megaui_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(megaui_root, fail_probe, mode='megaui')
        self.assertEqual({p.name: p.read_bytes() for p in megaui_root.iterdir()}, before_req)

        # WEB_SECRETS key conflict in saved env against legacy overlay -> CREDENTIAL_CONFLICT, byte-identical.
        sm.atomic_write(
            megaui_root / 'megaui-next.env',
            'BETTER_AUTH_SECRET=auth\nSMTP_PASS=saved-different-smtp\n',
        )
        before_web = {p.name: p.read_bytes() for p in megaui_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(megaui_root, fail_probe, mode='megaui')
        self.assertEqual({p.name: p.read_bytes() for p in megaui_root.iterdir()}, before_web)

    def test_dl33_regenerate_refuses_mismatched_secrets_dir_before_chmod_or_lock(self):
        deploy_dir = self.temp_root / 'mismatch-deploy'
        home_dir = self.temp_root / 'mismatch-home'
        home_dir.mkdir(mode=0o700)
        mega2_root = deploy_dir / 'secrets' / 'mega2'
        mega2_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(mega2_root, mode='storage-only')
        os.chmod(mega2_root, 0o700)
        before = {p.name: p.read_bytes() for p in mega2_root.iterdir()}
        before_mode = mega2_root.stat().st_mode & 0o777
        self.assertFalse((mega2_root / 'install.lock').exists())

        custom_compose = self.temp_root / 'mismatch-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        })
        bin_dir = self.temp_root / 'mismatch-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{empty_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "ps" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
            '  if [[ "$*" == *"--format"* ]]; then echo "mega2_pg_data"; fi\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        proc = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--set', 'deployment.project_name=alpha',
                '--set', f'paths.secrets_dir={mega2_root}',
                '--regenerate-secrets',
            ],
            env={
                'PATH': f"{bin_dir}:{os.environ['PATH']}",
                'HOME': str(home_dir),
                'TMPDIR': str(self.temp_root),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(json.loads(proc.stderr)['error']['code'], 'UNSAFE_PATH')
        self.assertEqual({p.name: p.read_bytes() for p in mega2_root.iterdir()}, before)
        self.assertEqual(mega2_root.stat().st_mode & 0o777, before_mode)
        self.assertFalse((mega2_root / 'install.lock').exists())
        self.assertFalse((deploy_dir / 'secrets' / 'alpha').exists())

    def test_dl33_partial_mega2_dsn_without_postgres_env_refuses_overwrite(self):
        sm.atomic_write(
            self.root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:different@postgres:5432/mega2\n',
        )
        self.assertFalse((self.root / 'postgres.env').exists())
        before = self.snapshot()

        def probe(values, *, read_only):
            self.fail('probe must not run when a surviving DSN conflicts')

        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, probe)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / 'postgres.env').exists())

    def test_dl33_set_regenerate_secrets_without_flag_leaves_credentials(self):
        deploy_dir = self.temp_root / 'set-regen-deploy'
        home_dir = self.temp_root / 'set-regen-home'
        home_dir.mkdir(mode=0o700)
        proj_root = deploy_dir / 'secrets' / 'mega2'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        custom_compose = self.temp_root / 'set-regen-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        })
        bin_dir = self.temp_root / 'set-regen-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{empty_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "ps" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env_clean = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        proc = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--set', 'deployment.regenerate_secrets=true',
            ],
            env=env_clean,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(json.loads(proc.stderr)['error']['code'], 'CLI_FLAG_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)
        self.assertFalse((proj_root / 'install.lock').exists())

        cfg = self.temp_root / 'set-regen-config.json'
        cfg.write_text(json.dumps({'deployment': {'regenerate_secrets': True}}), encoding='utf-8')
        cfg_proc = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--config', str(cfg),
            ],
            env=env_clean,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cfg_proc.returncode, 2, cfg_proc.stderr)
        self.assertEqual(json.loads(cfg_proc.stderr)['error']['code'], 'CLI_FLAG_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

        # Codex R14 P2 + Claude R14 P2-1: sm.cli enforces both conflicting argument orders before state resolution,
        # and refuses --set=true or saved/config-like state without --regenerate-secrets via CLI_FLAG_REQUIRED.
        with patch.dict(os.environ, env_clean, clear=True):
            for conflict_args in (
                ['--print-config', '--set', 'deployment.regenerate_secrets=false', '--regenerate-secrets'],
                ['--print-config', '--regenerate-secrets', '--set', 'deployment.regenerate_secrets=false'],
                ['--non-interactive', '--mode=storage-only', '--set=deployment.regenerate_secrets=false', '--regenerate-secrets'],
                ['--non-interactive', '--mode=storage-only', '--regenerate-secrets', '--set=deployment.regenerate_secrets=false'],
                ['--print-config', '--set', 'deployment.regenerate_secrets=false', '--set', 'deployment.regenerate_secrets=true'],
                ['--print-config', '--set', 'deployment.regenerate_secrets=true', '--set', 'deployment.regenerate_secrets=false'],
            ):
                with self.assertRaisesRegex(sm.Refusal, '^CONFLICTING_ARGUMENT$'):
                    sm.cli(conflict_args)
            with self.assertRaisesRegex(sm.Refusal, '^CLI_FLAG_REQUIRED$'):
                sm.cli(['--non-interactive', '--mode=storage-only', '--set', 'deployment.regenerate_secrets=true'])
            with self.assertRaisesRegex(sm.Refusal, '^CLI_FLAG_REQUIRED$'):
                sm.cli(['--non-interactive', '--mode=storage-only', '--set=deployment.regenerate_secrets=true'])
        # Claude P2-3: top-level app.cli_main also refuses both argument orders of --regenerate-secrets + --set=false
        # with CONFLICTING_ARGUMENT (exit 2) before creating secrets/ or install.lock.
        fresh_app_deploy = self.temp_root / 'app-conflict-regen-fresh'
        fresh_app_deploy.mkdir(mode=0o700)
        fresh_app_env = {**env_clean, 'MEGA2_DEPLOY_DIR': str(fresh_app_deploy)}
        for conflict_args in (
            ['--non-interactive', '--mode=storage-only', '--set', 'deployment.regenerate_secrets=false', '--regenerate-secrets'],
            ['--non-interactive', '--mode=storage-only', '--regenerate-secrets', '--set', 'deployment.regenerate_secrets=false'],
            ['--non-interactive', '--mode=storage-only', '--set=deployment.regenerate_secrets=false', '--regenerate-secrets'],
            ['--non-interactive', '--mode=storage-only', '--regenerate-secrets', '--set=deployment.regenerate_secrets=false'],
        ):
            for target_env in (env_clean, fresh_app_env):
                out_c, err_c = io.StringIO(), io.StringIO()
                rc_c = app.cli_main(conflict_args, environ=target_env, stdout=out_c, stderr=err_c)
                self.assertEqual((rc_c, out_c.getvalue()), (2, ''))
                self.assertEqual(json.loads(err_c.getvalue())['error']['code'], 'CONFLICTING_ARGUMENT')
        self.assertFalse((fresh_app_deploy / 'secrets').exists())
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def _write_megaui_legacy(self, root, smtp='old-smtp'):
        root.mkdir(mode=0o700, exist_ok=True)
        sm.atomic_write(
            root / 'deploy-local.compose.yml',
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
            '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
            '  megaui-next:\n'
            '    environment:\n'
            '      BETTER_AUTH_SECRET: "auth"\n'
            '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
            f'      SMTP_PASS: "{smtp}"\n'
            '  megaui-collab:\n'
            '    environment:\n'
            '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n',
        )
        sm.atomic_write(
            root / 'gateway.json',
            json.dumps({'services': {'rustfs': {'environment': {
                'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'old-s3',
            }}}}),
        )
        sm.atomic_write(root / 'rustfs-secret', 'old-s3\n')
        sm.atomic_write(root / 'test-account.json', json.dumps({
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'private-test',
            'http_token': 'tok-test',
        }))

    def _megaui_model(self, smtp):
        return {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'environment': {'SMTP_PASS': smtp},
                },
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
            }
        }

    def _rotate_smtp_via_stage(self, root, smtp):
        final_json = self.temp_root / f'{root.name}-final.json'
        staged_compose = self.temp_root / f'{root.name}-staged.json'
        stage_dir = self.temp_root / f'{root.name}-stage'
        final_json.write_text(json.dumps(self._megaui_model(smtp)), encoding='utf-8')
        args = [
            str(root), 'megaui', 'postgres:5432', 'keep',
            '', '', str(final_json),
        ]
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', return_value=True):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])
            sm.commit_staged(args + [str(staged_compose), str(stage_dir)])
        self.assertEqual(sm.read_env(root / 'megaui-next.env')['SMTP_PASS'], smtp)

    def test_dl33_complete_generation_allows_intentional_web_secret_rotation(self):
        # Claude P1-1: after a complete generation, wizard DL_* WEB_SECRETS are intentional rotations.
        pre33 = self.temp_root / 'pre33-managed'
        pre33.mkdir(mode=0o700)
        sm.ensure_project_secrets(pre33, mode='megaui', explicit_secrets={'megaui.smtp_password': 'old-smtp'})
        (pre33 / sm.GENERATION_FILE).unlink()
        self.assertFalse((pre33 / sm.GENERATION_FILE).exists())
        self.assertTrue(sm.generation_complete(pre33, 'megaui'))
        old_auth = sm.read_env(pre33 / 'megaui-next.env')['BETTER_AUTH_SECRET']
        self._rotate_smtp_via_stage(pre33, 'new-smtp')
        self.assertEqual(sm.read_env(pre33 / 'megaui-next.env')['BETTER_AUTH_SECRET'], old_auth)

        adopted = self.temp_root / 'adopted-managed'
        self._write_megaui_legacy(adopted, smtp='old-smtp')
        sm.adopt(adopted, lambda vals, *, read_only: True, mode='megaui')
        gen_doc = json.loads(sm.read_private(adopted / sm.GENERATION_FILE))
        self.assertTrue(gen_doc.get('adopted'))
        self.assertEqual(sm.read_env(adopted / 'megaui-next.env')['SMTP_PASS'], 'old-smtp')
        old_auth = sm.read_env(adopted / 'megaui-next.env')['BETTER_AUTH_SECRET']
        self._rotate_smtp_via_stage(adopted, 'new-smtp')
        self.assertEqual(sm.read_env(adopted / 'megaui-next.env')['BETTER_AUTH_SECRET'], old_auth)
        self.assertTrue(json.loads(sm.read_private(adopted / sm.GENERATION_FILE)).get('adopted'))

    def test_dl33_hard_kill_mid_publish_leaves_generation_incomplete(self):
        megaui_root = self.temp_root / 'hardkill-megaui'
        self._write_megaui_legacy(megaui_root)
        child = (
            'import os, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'root = Path(sys.argv[2])\n'
            'limit = int(sys.argv[3])\n'
            'real_replace = os.replace\n'
            'seen = {"n": 0}\n'
            'def crash_replace(src, dst):\n'
            '    real_replace(src, dst)\n'
            '    if str(dst).endswith(".env"):\n'
            '        seen["n"] += 1\n'
            '        if seen["n"] >= limit:\n'
            '            os._exit(9)\n'
            'os.replace = crash_replace\n'
            'sm.adopt(root, lambda values, *, read_only: True, mode="megaui")\n'
        )
        proc = subprocess.run(
            [
                sys.executable, '-I', '-B', '-c', child,
                str(REPO_ROOT / 'scripts'), str(megaui_root), '4',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 9, proc.stderr)
        self.assertTrue((megaui_root / 'postgres.env').exists())
        self.assertTrue((megaui_root / 'mega2.env').exists())
        self.assertFalse((megaui_root / 'megaui-next.env').exists())
        self.assertFalse(sm.generation_complete(megaui_root, 'megaui'))
        with self.assertRaises(sm.Refusal):
            sm.adopt(megaui_root, None, mode='megaui')
        self.assertFalse(sm.generation_complete(megaui_root, 'megaui'))
        self.assertFalse((megaui_root / 'megaui-next.env').exists())

        # Codex R24 P1-2: outer gateway.json and deploy-local.compose.yml write boundaries stay incomplete until committed.
        gw_exit_root = self.temp_root / 'hardkill-gw-tx'
        gw_exit_root.mkdir(parents=True, mode=0o700)
        sm.private_root(gw_exit_root, create=True)
        sm.atomic_write(gw_exit_root / 'gateway.json', '{"services":{"rustfs":{"environment":{"RUSTFS_SECRET_KEY":"old-s3"}}}}')
        child_gw = (
            'import os, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'root = Path(sys.argv[2])\n'
            'orig_atomic = sm.atomic_write\n'
            'def crash_gw(path, text):\n'
            '    if Path(path) == root / "gateway.json":\n'
            '        os._exit(9)\n'
            '    return orig_atomic(path, text)\n'
            'sm.atomic_write = crash_gw\n'
            'sm.adopt(root, None, mode="storage-only", empty=True, regenerate=True)\n'
        )
        proc_gw = subprocess.run(
            [sys.executable, '-I', '-B', '-c', child_gw, str(REPO_ROOT / 'scripts'), str(gw_exit_root)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_gw.returncode, 9, proc_gw.stderr)
        self.assertFalse(sm._read_generation(gw_exit_root).get('complete'))
        self.assertFalse(sm.generation_complete(gw_exit_root, 'storage-only'))
        self.assertEqual(json.loads((gw_exit_root / 'gateway.json').read_text(encoding='utf-8'))['services']['rustfs']['environment']['RUSTFS_SECRET_KEY'], 'old-s3')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(gw_exit_root, None, mode='storage-only', action='keep')
        sm.adopt(gw_exit_root, None, mode='storage-only', empty=True, regenerate=True)
        self.assertTrue(sm.generation_complete(gw_exit_root, 'storage-only'))
        self.assertEqual(json.loads((gw_exit_root / 'gateway.json').read_text(encoding='utf-8'))['services']['rustfs'], {})
        kept_after_gw = sm.adopt(gw_exit_root, None, mode='storage-only', action='keep')
        self.assertEqual(kept_after_gw['rustfs']['RUSTFS_SECRET_KEY'], sm.saved_values(gw_exit_root)[sm.S3])

        cmp_exit_root = self.temp_root / 'hardkill-compose-tx'
        cmp_exit_root.mkdir(parents=True, mode=0o700)
        old_cmp_env = sm.ensure_project_secrets(cmp_exit_root, mode='storage-only')
        cmp_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1'},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
        }
        sm.write_model(cmp_exit_root, cmp_model, old_cmp_env, {'deployment.mode': 'storage-only'}, check_project_label=False)
        sm.atomic_write(
            cmp_exit_root / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    env_file:\n      - megaui-next.env\n',
        )
        child_cmp = (
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'root = Path(sys.argv[2])\n'
            'model = json.loads(sys.argv[3])\n'
            'orig_atomic = sm.atomic_write\n'
            'def crash_cmp(path, text):\n'
            '    if Path(path) == root / "deploy-local.compose.yml":\n'
            '        os._exit(9)\n'
            '    return orig_atomic(path, text)\n'
            'sm.atomic_write = crash_cmp\n'
            'sm.adopt(root, None, mode="storage-only", empty=True, regenerate=True, model=model, values={"deployment.mode": "storage-only"})\n'
        )
        proc_cmp = subprocess.run(
            [sys.executable, '-I', '-B', '-c', child_cmp, str(REPO_ROOT / 'scripts'), str(cmp_exit_root), json.dumps(cmp_model)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_cmp.returncode, 9, proc_cmp.stderr)
        self.assertFalse(sm._read_generation(cmp_exit_root).get('complete'))
        self.assertFalse(sm.generation_complete(cmp_exit_root, 'storage-only'))
        with self.assertRaises(sm.Refusal):
            sm.adopt(cmp_exit_root, None, mode='storage-only', action='keep')
        sm.adopt(cmp_exit_root, None, mode='storage-only', empty=True, regenerate=True, model=cmp_model, values={'deployment.mode': 'storage-only'})
        self.assertTrue(sm.generation_complete(cmp_exit_root, 'storage-only'))
        self.assertNotIn('megaui-next.env', (cmp_exit_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))

        # Claude R25 P2-2: os._exit(9) on commit_staged at dest write leaves complete=False and recovers on retry.
        cs_root = self.temp_root / 'hardkill-commit-staged'
        cs_root.mkdir(mode=0o700)
        cs_final = self.temp_root / 'hardkill-cs-final.json'
        cs_staged_cmp = self.temp_root / 'hardkill-cs-staged.json'
        cs_stage_dir = self.temp_root / 'hardkill-cs-stage'
        cs_final.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        cs_args = [str(cs_root), 'storage-only', 'postgres:5432', 'create', '', '', str(cs_final)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight(cs_args)
            sm.stage_candidate(cs_args + [str(cs_staged_cmp), str(cs_stage_dir)])
            sm.verify_staged(cs_args + [str(cs_staged_cmp), str(cs_stage_dir)])
        child_cs = (
            'import os, sys\n'
            'from pathlib import Path\n'
            'from unittest.mock import patch\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'dest_p = Path(sys.argv[2])\n'
            'orig_atomic = sm.atomic_write\n'
            'def crash_dest(path, text):\n'
            '    if Path(path) == dest_p:\n'
            '        os._exit(9)\n'
            '    return orig_atomic(path, text)\n'
            'with patch.object(sm, "inspect_volumes", return_value=False), \\\n'
            '        patch.object(sm, "atomic_write", side_effect=crash_dest):\n'
            '    sm.commit_staged(sys.argv[3:])\n'
        )
        proc_cs = subprocess.run(
            [sys.executable, '-I', '-B', '-c', child_cs, str(REPO_ROOT / 'scripts'), str(cs_staged_cmp),
             *cs_args, str(cs_staged_cmp), str(cs_stage_dir)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_cs.returncode, 9, proc_cs.stderr)
        self.assertIs(sm._read_generation(cs_root).get('complete'), False)
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight(cs_args)
            sm.stage_candidate(cs_args + [str(cs_staged_cmp), str(cs_stage_dir)])
            sm.verify_staged(cs_args + [str(cs_staged_cmp), str(cs_stage_dir)])
            sm.commit_staged(cs_args + [str(cs_staged_cmp), str(cs_stage_dir)])
        self.assertTrue(sm._read_generation(cs_root).get('complete'))
        self.assertTrue(sm.generation_complete(cs_root, 'storage-only'))

    def test_dl33_commit_staged_refuses_changed_legacy_source_value(self):
        stage_dir = self.temp_root / 'stage-changed-src'
        staged_compose = self.temp_root / 'staged-changed-compose.json'
        final_json = self.temp_root / 'final-changed.json'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', return_value=True):
            sm.stage_candidate([
                str(self.root), 'storage-only', 'postgres:5432', 'keep',
                '', '', str(final_json), str(staged_compose), str(stage_dir),
            ])
        sm.atomic_write(self.root / 'rustfs-secret', 'changed-s3\n')
        before = self.snapshot()
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.commit_staged([
                    str(self.root), 'storage-only', 'postgres:5432', 'keep',
                    '', '', str(final_json), str(staged_compose), str(stage_dir),
                ])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.root.glob('*.env')))
        self.assertFalse((self.root / sm.GENERATION_FILE).exists())
        self.assertEqual((self.root / 'rustfs-secret').read_text(encoding='utf-8'), 'changed-s3\n')

    def test_dl33_transient_storage_override_cannot_hide_saved_postgres_bind(self):
        deploy_dir = self.temp_root / 'p1-override-deploy'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}

        saved_data = self.temp_root / 'p1-saved-data'
        saved_pg = saved_data / 'postgres'
        saved_pg.mkdir(parents=True, mode=0o700)
        (saved_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        empty_b = self.temp_root / 'p1-empty-b'
        empty_b.mkdir(mode=0o700)
        empty_data = self.temp_root / 'p1-empty-data'
        (empty_data / 'postgres').mkdir(parents=True, mode=0o700)

        custom_compose = self.temp_root / 'p1-empty-compose.yml'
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

        for saved_key, saved_val, override_argv, override_env in (
            (
                'paths.postgres_dir',
                str(saved_pg),
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}',
                 '--set', f'paths.postgres_dir={empty_b}', '--regenerate-secrets'],
                {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
            ),
            (
                'paths.postgres_dir',
                str(saved_pg),
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}',
                 '--regenerate-secrets'],
                {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir), 'MEGA2_POSTGRES_DIR': str(empty_b)},
            ),
            (
                'paths.data_dir',
                str(saved_data),
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}',
                 '--set', f'paths.data_dir={empty_data}', '--regenerate-secrets'],
                {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
            ),
        ):
            st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
            options_schema.apply_value(st, 'deployment.project_name', 'demo', 'tui', environ={})
            options_schema.apply_value(st, saved_key, saved_val, 'tui', environ={})
            state_path = deploy_dir / 'deploy-state.json'
            options_schema.save_state(st, state_path, environ={})
            before_state = state_path.read_bytes()

            with patch.object(sm, 'quiet', side_effect=fake_quiet):
                out, err = io.StringIO(), io.StringIO()
                rc = app.cli_main(override_argv, environ=override_env, stdout=out, stderr=err)
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
            self.assertEqual(state_path.read_bytes(), before_state)
            self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl33_stage_candidate_captures_source_snapshot_before_live_probe(self):
        # Codex P1-2: auxiliary push-token mutated during live_probe must fail CREDENTIAL_CONFLICT before stage publish.
        (self.root / 'test-account.json').unlink()
        sm.atomic_write(self.root / 'push-token', ('a' * 64) + '\n')
        stage_dir = self.temp_root / 'stage-probe-race'
        staged_compose = self.temp_root / 'staged-probe-race.json'
        final_json = self.temp_root / 'final-probe-race.json'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')

        def racy_probe(project, data, *, read_only, root=None, **kw):
            self.assertEqual(data.get('secrets.push_token'), 'a' * 64)
            sm.atomic_write(self.root / 'push-token', ('b' * 64) + '\n')
            return True

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', side_effect=racy_probe):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.stage_candidate([
                    str(self.root), 'storage-only', 'postgres:5432', 'keep',
                    '', '', str(final_json), str(staged_compose), str(stage_dir),
                ])
        self.assertFalse(staged_compose.exists())
        self.assertFalse((stage_dir / 'stage-meta.json').exists())

        # Also verify base template mutation during probe is refused.
        tpl_deploy = self.temp_root / 'tpl-race-deploy'
        tpl_root = tpl_deploy / 'secrets' / 'mega2'
        tpl_root.mkdir(parents=True, mode=0o700)
        tpl_path = tpl_deploy / 'linux-storage-only-compose.yml'
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', tpl_path)
        sm.atomic_write(tpl_root / 'deploy-local.compose.yml', json.dumps({'services': {'mega2': {'image': 'genedna/mega2:latest'}}}))

        def racy_base_probe(project, data, *, read_only, root=None, **kw):
            self.assertEqual(data.get(sm.PG), 'mega2_local_password')
            txt = tpl_path.read_text(encoding='utf-8').replace('mega2_local_password', 'mutated_password')
            tpl_path.write_text(txt, encoding='utf-8')
            return True

        tpl_stage = self.temp_root / 'tpl-race-stage'
        tpl_staged_compose = self.temp_root / 'tpl-race-staged.json'
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'live_probe', side_effect=racy_base_probe):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.stage_candidate([
                    str(tpl_root), 'storage-only', 'postgres:5432', 'keep',
                    '', '', str(final_json), str(tpl_staged_compose), str(tpl_stage),
                ])
        self.assertFalse(tpl_staged_compose.exists())

    def test_dl33_dry_run_image_only_legacy_override_with_retained_volume_refuses(self):
        # Codex P2-1: image-only deploy-local.compose.yml + retained volume must fail closed on --dry-run.
        home_dir = self.temp_root / 'img-dry-home'
        home_dir.mkdir(mode=0o700)
        deploy_dir = self.temp_root / 'img-dry-deploy'
        proj_root = deploy_dir / 'secrets' / 'mega2'
        proj_root.mkdir(parents=True, mode=0o700)
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', deploy_dir / 'linux-storage-only-compose.yml')
        sm.atomic_write(proj_root / 'deploy-local.compose.yml', json.dumps({'services': {'mega2': {'image': 'genedna/mega2:latest'}}}))
        before = {p.name: p.read_bytes() for p in proj_root.iterdir()}

        bin_dir = self.temp_root / 'img-dry-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "ps" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
            '  printf "mega2_mega2-postgres\\n"\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--dry-run'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stderr)['error']['code'], 'LEGACY_AUTH_UNPROVEN')
        self.assertEqual(proc.stdout, '')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before)

    def test_dl33_fresh_install_incomplete_generation_zero_data_recovers_on_retry(self):
        # Claude P2-1: fresh install killed mid-publish with zero volumes/binds/containers/legacy recovers on retry.
        fresh_root = self.temp_root / 'fresh-crash'
        fresh_root.mkdir(mode=0o700)
        final_json = self.temp_root / 'fresh-final.json'
        staged_compose = self.temp_root / 'fresh-staged.json'
        stage_dir = self.temp_root / 'fresh-stage'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        args = [str(fresh_root), 'storage-only', 'postgres:5432', 'create', '', '', str(final_json)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])
            sm.verify_staged(args + [str(staged_compose), str(stage_dir)])

        child = (
            'import os, sys\n'
            'from unittest.mock import patch\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'real_replace = os.replace\n'
            'seen = {"n": 0}\n'
            'def crash_replace(src, dst):\n'
            '    real_replace(src, dst)\n'
            '    if str(dst).endswith(".env"):\n'
            '        seen["n"] += 1\n'
            '        if seen["n"] >= 2:\n'
            '            os._exit(9)\n'
            'os.replace = crash_replace\n'
            'with patch.object(sm, "inspect_volumes", return_value=False):\n'
            '    sm.commit_staged(sys.argv[2:])\n'
        )
        proc = subprocess.run(
            [sys.executable, '-I', '-B', '-c', child, str(REPO_ROOT / 'scripts')]
            + args + [str(staged_compose), str(stage_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 9, proc.stderr)
        self.assertFalse(sm.generation_complete(fresh_root, 'storage-only'))

        # If storage actually exists, incomplete generation still refuses UNMANAGED_VOLUME.
        with patch.object(sm, 'inspect_volumes', return_value=True):
            with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                sm.preflight(args)

        # With zero retained data, retry succeeds and completes generation.
        stage_dir2 = self.temp_root / 'fresh-stage-2'
        staged_compose2 = self.temp_root / 'fresh-staged-2.json'
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, '_project_has_containers', return_value=False):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose2), str(stage_dir2)])
            sm.verify_staged(args + [str(staged_compose2), str(stage_dir2)])
            sm.commit_staged(args + [str(staged_compose2), str(stage_dir2)])
        self.assertTrue(sm.generation_complete(fresh_root, 'storage-only'))
        gen_doc = json.loads(sm.read_private(fresh_root / sm.GENERATION_FILE))
        self.assertTrue(gen_doc['complete'])
        self.assertFalse(gen_doc.get('adopted', False))

    def test_dl33_preflight_stage_verify_commit_with_inspect_volumes_true_then_keep(self):
        # Claude P2-2: end-to-end first adoption through preflight -> stage -> verify -> commit with inspect_volumes=True, then keep rerun.
        (self.root / 'test-account.json').unlink()
        final_json = self.temp_root / 'real-vol-final.json'
        staged_compose = self.temp_root / 'real-vol-staged.json'
        stage_dir = self.temp_root / 'real-vol-stage'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        args = [str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_json)]
        probe_calls = []

        def fake_probe(project, data, *, read_only, root=None, **kw):
            probe_calls.append(dict(data))
            return True

        def fake_quiet(command, payload=''):
            if command[:3] == ['docker', 'volume', 'ls']:
                return f'{self.root.name}_mega2-postgres\n'
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'live_probe', side_effect=fake_probe):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])
            sm.verify_staged(args + [str(staged_compose), str(stage_dir)])
            sm.commit_staged(args + [str(staged_compose), str(stage_dir)])
        self.assertEqual(len(probe_calls), 1)
        self.assertTrue(sm.generation_complete(self.root, 'storage-only'))
        self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], 'old$%')

        # Subsequent keep rerun reuses complete generation with 0 probes.
        stage_dir2 = self.temp_root / 'real-vol-stage-2'
        staged_compose2 = self.temp_root / 'real-vol-staged-2.json'
        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'live_probe', side_effect=fake_probe):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose2), str(stage_dir2)])
            sm.verify_staged(args + [str(staged_compose2), str(stage_dir2)])
            sm.commit_staged(args + [str(staged_compose2), str(stage_dir2)])
        self.assertEqual(len(probe_calls), 1)
        self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], 'old$%')

    def test_dl33_commit_guards_and_probe_edge_cases_and_apply_stack_base_compose(self):
        # Claude P2-3: consistent change of both legacy sources between stage and commit, loopback scram, megaui DSN mismatch, and DL_BASE_COMPOSE.
        (self.root / 'test-account.json').unlink()
        stage_dir = self.temp_root / 'stage-consistent'
        staged_compose = self.temp_root / 'staged-consistent.json'
        final_json = self.temp_root / 'final-consistent.json'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        args = [str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_json)]
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', return_value=True):
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])

        # Consistently update BOTH rustfs-secret and gateway.json between stage and commit.
        sm.atomic_write(self.root / 'rustfs-secret', 'consistent-new-s3\n')
        sm.atomic_write(
            self.root / 'gateway.json',
            json.dumps({'services': {'rustfs': {'environment': {
                'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'consistent-new-s3',
            }}}}),
        )
        before = self.snapshot()
        with patch.object(sm, 'inspect_volumes', return_value=False):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.commit_staged(args + [str(staged_compose), str(stage_dir)])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.root.glob('*.env')))

        # Loopback client IP with a matching scram rule is still refused by _verify_pg_auth (2-reply shape kills pg_loopback_ok);
        # non-loopback client IP with the exact same rule shape succeeds as a positive control.
        scram_all_rules = json.dumps([{'rule_number': 1, 'type': 'host', 'database': ['all'], 'user_name': ['all'], 'address': 'all', 'netmask': None, 'auth_method': 'scram-sha-256'}])
        with patch.object(sm, 'quiet', side_effect=[
            'pg-cid\n',
            pg_ok_row(client_ip='127.0.0.1', rules_json=scram_all_rules),
        ]):
            self.assertFalse(sm._verify_pg_auth('project', 'old$%'))
        with patch.object(sm, 'quiet', side_effect=[
            'pg-cid\n',
            pg_ok_row(client_ip='172.18.0.2', rules_json=scram_all_rules),
        ]):
            self.assertTrue(sm._verify_pg_auth('project', 'old$%'))

        # Mismatched megaui-next DATABASE_URL is refused by live_probe.
        megaui_root = self.temp_root / 'probe-mismatch-megaui'
        self._write_megaui_legacy(megaui_root)
        def mismatched_runtime(command, payload=''):
            if command[:2] == ['docker', 'ps']:
                return command[-1].split('=')[-1] + '\n'
            if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                if command[3] == 'postgres':
                    return pg_ok_row()
                return ''
            if command[:2] == ['docker', 'exec']:
                if 'SELECT password_hash' in command[-1]:
                    return _better_auth_scrypt_hash('private-test') + '\n'
                return '172.18.0.2'
            if command[:2] == ['docker', 'inspect'] and '{{json .Config.Env}}' in command:
                svc = command[-1]
                if svc == 'rustfs':
                    return json.dumps(['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'])
                if svc == 'rustfs-init':
                    return json.dumps([])
                if svc == 'mega2':
                    return json.dumps([
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                        'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                        'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2',
                    ])
                if svc == 'megaui-next':
                    return json.dumps([
                        'BETTER_AUTH_SECRET=auth',
                        'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                        'MEGA_COLLAB_INTERNAL_TOKEN=collab',
                        'MEGA2_INTERNAL_MAIL_BEARER=mail',
                        'S3_ACCESS_KEY_ID=key',
                        'S3_ACCESS_KEY_SECRET=old-s3',
                        'DATABASE_URL=postgres://mega2:wrongpw@postgres:5432/megaui',
                    ])
                if svc == 'megaui-collab':
                    return json.dumps(['MEGA_COLLAB_INTERNAL_TOKEN=collab'])
            raise AssertionError(f'unexpected cmd: {command}')

        vals = sm.legacy_values(megaui_root, mode='megaui')
        with patch.object(sm, 'quiet', side_effect=mismatched_runtime):
            self.assertFalse(sm.live_probe('proj', vals, read_only=True, root=megaui_root))

        # Verify apply_stack exports DL_BASE_COMPOSE when invoking run_py/secrets_mgr.
        state_dir = self.temp_root / 'base-env-state'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        tmp_dir = self.temp_root / 'base-env-tmp'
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
        base_tpl = self.temp_root / 'custom-base-compose.yml'
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', base_tpl)
        env_log = tmp_dir / 'dl-base-compose.log'
        live_compose = gw_dir / 'deploy-local.compose.yml'
        script = (
            f'set -euo pipefail\n'
            f'export PATH="{bin_dir}:$PATH" HOME="{self.temp_root}" TMPDIR="{tmp_dir}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{state_dir}"\n'
            f'source "{REPO_ROOT / "deploy-local.sh"}"\n'
            f'TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"\n'
            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"\n'
            f'OVERRIDE_FILE="{live_compose}"; COMPOSE_FILE="{base_tpl}"; COMPOSE_DIR="{REPO_ROOT}"\n'
            'PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"\n'
            'VOLUME_ACTION="create"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""\n'
            'ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"\n'
            'PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000\n'
            'DEPLOY_PULL_POLICY="never"\n'
            'BIND_IP="127.0.0.1"; DOMAIN="workspace.mega2.internal"; GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"\n'
            'tui_keep_log() { :; }; tui_stepper() { :; }; tui_task_start() { :; }; tui_task_end() { :; }\n'
            'tui_run() { "$@"; }; die() { echo "$1" >&2; exit 2; }\n'
            'dl06_validate_scope_evidence() { :; }; dl06_stamp_scope_labels() { DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; dl06_verify_final_labels() { :; }; dl06_orb_dns_probe() { :; }\n'
            'dlwb_prepare_override() { DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf \'services: {}\\n\' > "$DLWB_OVERRIDE_FILE"; }; run_builder() { echo "unchanged"; }\n'
            f'dl_credentials() {{ if [[ "${{1:-}}" == "preflight" ]]; then printf "%s\\n" "${{DL_BASE_COMPOSE:-}}" > "{env_log}"; return 99; fi; return 0; }}\n'
            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack || true\n'
        )
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=False)
        self.assertTrue(env_log.exists(), proc.stderr)
        self.assertEqual(env_log.read_text(encoding='utf-8').strip(), str(base_tpl))

    def test_dl33_same_compose_file_transient_pg_override_refuses_rotation(self):
        # Codex P1-2: same compose.file=C with bind A containing PG_VERSION overridden transiently to empty B.
        deploy_dir = self.temp_root / 'p1-same-c-deploy'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_envs = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}

        bind_a = self.temp_root / 'p1-same-c-pg-a'
        bind_a.mkdir(mode=0o700)
        (bind_a / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        empty_b = self.temp_root / 'p1-same-c-pg-b'
        empty_b.mkdir(mode=0o700)

        compose_c = self.temp_root / 'p1-same-compose.yml'
        compose_c.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        c_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(bind_a), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
        }

        st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
        options_schema.apply_value(st, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(st, 'compose.file', str(compose_c), 'tui', environ={})
        state_path = deploy_dir / 'deploy-state.json'
        options_schema.save_state(st, state_path, environ={})
        before_state = state_path.read_bytes()

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(c_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={compose_c}',
                 '--set', f'paths.postgres_dir={empty_b}', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before_envs)

        # Codex R25 P1: legacy project WITHOUT deploy-state.json or deploy-local.compose.yml still refuses ROTATION_REQUIRED
        # for BOTH populated postgres bind and populated rustfs bind (and on --dry-run).
        for bind_kind in ('postgres', 'rustfs'):
            with self.subTest(raw_bind=bind_kind):
                nods_dep = self.temp_root / f'p1-nostate-{bind_kind}'
                nods_root = nods_dep / 'secrets' / 'demo'
                nods_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(nods_root, mode='storage-only')
                nods_before = {p.name: p.read_bytes() for p in nods_root.iterdir() if p.name != 'install.lock'}
                pop_a = self.temp_root / f'p1-nostate-a-{bind_kind}'
                pop_a.mkdir(mode=0o700)
                if bind_kind == 'postgres':
                    (pop_a / 'PG_VERSION').write_text('18\n', encoding='utf-8')
                    src_model = {
                        'services': {
                            'postgres': {'image': 'postgres:18.7-alpine3.24',
                                         'volumes': [{'type': 'bind', 'source': str(pop_a), 'target': '/var/lib/postgresql'}]},
                            'mega2': {'image': 'genedna/mega2:latest',
                                      'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                        },
                    }
                    ovr_flag = f'paths.postgres_dir={empty_b}'
                else:
                    (pop_a / 'bucket-marker').write_text('data\n', encoding='utf-8')
                    src_model = {
                        'services': {
                            'postgres': {'image': 'postgres:18.7-alpine3.24'},
                            'rustfs': {'image': 'rustfs/rustfs:1.0.7',
                                       'volumes': [{'type': 'bind', 'source': str(pop_a), 'target': '/data'}]},
                            'mega2': {'image': 'genedna/mega2:latest',
                                      'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                        },
                    }
                    ovr_flag = f'paths.rustfs_dir={empty_b}'
                for extra_flag in ([], ['--dry-run']):
                    with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', _m=src_model: (
                        json.dumps(_m) if (cmd[:2] == ['docker', 'compose'] and '--format' in cmd) else ''
                    )):
                        out_nd, err_nd = io.StringIO(), io.StringIO()
                        rc_nd = app.cli_main(
                            ['--non-interactive', '--mode=storage-only', '--set', 'deployment.project_name=demo',
                             '--set', f'compose.file={compose_c}', '--set', ovr_flag, '--regenerate-secrets', *extra_flag],
                            environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(nods_dep)},
                            stdout=out_nd, stderr=err_nd,
                        )
                        self.assertEqual(rc_nd, 2)
                        self.assertEqual(json.loads(err_nd.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                    self.assertEqual({p.name: p.read_bytes() for p in nods_root.iterdir() if p.name != 'install.lock'}, nods_before)

        # Codex R25 P2-1: --unset persisted setting + --regenerate-secrets with failing state_saver leaves BOTH postgres.env
        # and deploy-state.json byte-identical.
        from unittest.mock import Mock
        mix_dep = self.temp_root / 'p2-mixed-unset-regen'
        mix_root = mix_dep / 'secrets' / 'demo'
        mix_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(mix_root, mode='storage-only')
        mix_before_env = (mix_root / 'postgres.env').read_bytes()
        mix_empty_a = self.temp_root / 'mix-empty-a'
        mix_empty_a.mkdir(mode=0o700)
        mix_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24',
                             'volumes': [{'type': 'bind', 'source': str(mix_empty_a), 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest',
                          'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
        }
        mix_st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(mix_dep)})
        options_schema.apply_value(mix_st, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(mix_st, 'compose.file', str(compose_c), 'tui', environ={})
        options_schema.apply_value(mix_st, 'images.pull_policy', 'missing', 'cli', environ={})
        mix_state_path = mix_dep / 'deploy-state.json'
        options_schema.save_state(mix_st, mix_state_path, environ={})
        mix_before_state = mix_state_path.read_bytes()
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='': (
            json.dumps(mix_model) if (cmd[:2] == ['docker', 'compose'] and '--format' in cmd) else ''
        )):
            out_mx, err_mx = io.StringIO(), io.StringIO()
            rc_mx = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={compose_c}',
                 '--set', f'paths.postgres_dir={empty_b}', '--unset', 'images.pull_policy', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mix_dep)},
                stdout=out_mx, stderr=err_mx,
                state_saver=Mock(side_effect=OSError('state save failed')),
            )
            self.assertEqual(rc_mx, 2)
        self.assertEqual((mix_root / 'postgres.env').read_bytes(), mix_before_env)
        self.assertEqual(mix_state_path.read_bytes(), mix_before_state)

        # Claude R26 N1: --unset of non-persisted key (and --unset with absent deploy-state.json) + --regenerate-secrets proceeds cleanly.
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='': (
            json.dumps(mix_model) if (cmd[:2] == ['docker', 'compose'] and '--format' in cmd) else ''
        )):
            out_np, err_np = io.StringIO(), io.StringIO()
            rc_np = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', f'compose.file={compose_c}',
                 '--set', f'paths.postgres_dir={empty_b}', '--unset', 'ui.lang', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mix_dep)},
                stdout=out_np, stderr=err_np,
            )
            self.assertEqual(rc_np, 0, err_np.getvalue())
            self.assertNotEqual((mix_root / 'postgres.env').read_bytes(), mix_before_env)

        nostate_dep = self.temp_root / 'p2-nostate-unset-regen'
        nostate_root = nostate_dep / 'secrets' / 'demo'
        nostate_root.mkdir(parents=True, mode=0o700)
        with patch.object(sm, 'quiet', side_effect=lambda cmd, payload='': (
            json.dumps(mix_model) if (cmd[:2] == ['docker', 'compose'] and '--format' in cmd) else ''
        )):
            out_ns, err_ns = io.StringIO(), io.StringIO()
            rc_ns = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', 'deployment.project_name=demo',
                 '--set', f'compose.file={compose_c}', '--set', f'paths.postgres_dir={empty_b}',
                 '--unset', 'ui.lang', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(nostate_dep)},
                stdout=out_ns, stderr=err_ns,
            )
            self.assertEqual(rc_ns, 0, err_ns.getvalue())
            self.assertTrue((nostate_root / 'postgres.env').is_file())

    def test_dl33_partial_pre_marker_megaui_not_mistaken_for_storage_upgrade(self):
        # Codex P1-3: 4 core .env files + legacy megaui compose without .generation.json or web .env files must not bypass adoption.
        partial_root = self.temp_root / 'partial-megaui'
        partial_root.mkdir(mode=0o700)
        core_env = sm.ensure_project_secrets(
            partial_root,
            mode='storage-only',
            explicit_secrets={
                sm.PG: 'old$%',
                sm.ACCESS: 'key',
                sm.S3: 'old-s3',
            },
        )
        (partial_root / sm.GENERATION_FILE).unlink()
        sm.atomic_write(
            partial_root / 'deploy-local.compose.yml',
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
            '  megaui-next:\n'
            '    environment:\n'
            '      BETTER_AUTH_SECRET: "auth"\n'
            '      MEGA2_INTERNAL_ADMIN_BEARER: "adm"\n'
            '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
            '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n'
            '      S3_ACCESS_KEY_ID: "key"\n'
            '      S3_ACCESS_KEY_SECRET: "old-s3"\n'
            '      DATABASE_URL: "postgres://mega2:old%24%25@postgres:5432/megaui"\n'
            '  megaui-collab:\n'
            '    environment:\n'
            '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n',
        )
        self.assertFalse(sm.generation_complete(partial_root, 'megaui'))
        before = {p.name: p.read_bytes() for p in partial_root.iterdir()}

        with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
            sm.adopt(partial_root, None, mode='megaui', action='keep')
        self.assertEqual({p.name: p.read_bytes() for p in partial_root.iterdir()}, before)

        final_json = self.temp_root / 'partial-megaui-final.json'
        staged_compose = self.temp_root / 'partial-megaui-staged.json'
        stage_dir = self.temp_root / 'partial-megaui-stage'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
                'megaui-next': {'image': 'genedna/megaui:latest'},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
            }
        }), encoding='utf-8')
        with patch.object(sm, 'quiet', return_value=''):
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.stage_candidate([
                    str(partial_root), 'megaui', 'postgres:5432', 'keep',
                    '', '', str(final_json), str(staged_compose), str(stage_dir),
                ])
        self.assertEqual({p.name: p.read_bytes() for p in partial_root.iterdir()}, before)

        # Genuine pre-marker storage-only -> megaui upgrade (no megaui topology/creds) still works.
        genuine_root = self.temp_root / 'genuine-storage-upgrade'
        genuine_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(genuine_root, mode='storage-only')
        (genuine_root / sm.GENERATION_FILE).unlink()
        self.assertTrue(sm.generation_complete(genuine_root, 'megaui'))
        upgraded = sm.ensure_project_secrets(genuine_root, mode='megaui', existing=True)
        self.assertTrue((genuine_root / 'megaui-next.env').is_file())
        self.assertEqual(upgraded['postgres']['POSTGRES_PASSWORD'], sm.read_env(genuine_root / 'postgres.env')['POSTGRES_PASSWORD'])
        self.assertEqual(core_env['postgres']['POSTGRES_PASSWORD'], 'old$%')

    def test_dl33_standalone_cli_regenerate_dry_run_checks_retained_storage(self):
        # Codex P2-2: standalone secrets_mgr.py --regenerate-secrets --dry-run refuses ROTATION_REQUIRED on retained storage.
        deploy_dir = self.temp_root / 'standalone-regen-dry'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_envs = {p.name: p.read_bytes() for p in proj_root.iterdir()}

        saved_rustfs = self.temp_root / 'standalone-saved-rustfs'
        saved_rustfs.mkdir(mode=0o700)
        (saved_rustfs / 'format.json').write_text('{}\n', encoding='utf-8')
        st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
        options_schema.apply_value(st, 'deployment.project_name', 'demo', 'tui', environ={})
        options_schema.apply_value(st, 'paths.rustfs_dir', str(saved_rustfs), 'tui', environ={})
        state_path = deploy_dir / 'deploy-state.json'
        options_schema.save_state(st, state_path, environ={})
        before_state = state_path.read_bytes()

        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', deploy_dir / 'linux-storage-only-compose.yml')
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

        with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            rc = sm.main([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--deploy-dir', str(deploy_dir), '--regenerate-secrets', '--dry-run',
            ])
        self.assertEqual((rc, out.getvalue()), (2, ''))
        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertFalse((proj_root / 'install.lock').exists())
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir()}, before_envs)

    def test_dl33_managed_keep_mid_publish_hard_kill_with_volumes_recovers_on_retry(self):
        # Claude P2-1: mid-publish hard kill during a managed keep rerun with retained volumes recovers cleanly.
        keep_root = self.temp_root / 'managed-keep-crash'
        keep_root.mkdir(mode=0o700)
        initial = sm.ensure_project_secrets(keep_root, mode='storage-only')
        orig_pg = initial['postgres']['POSTGRES_PASSWORD']

        final_json = self.temp_root / 'keep-crash-final.json'
        staged_compose = self.temp_root / 'keep-crash-staged.json'
        stage_dir = self.temp_root / 'keep-crash-stage'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        args = [str(keep_root), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_json)]
        with patch.object(sm, 'inspect_volumes', return_value=True):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])
            sm.verify_staged(args + [str(staged_compose), str(stage_dir)])

        child = (
            'import os, sys\n'
            'from unittest.mock import patch\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from deploy_local.py import secrets_mgr as sm\n'
            'real_replace = os.replace\n'
            'seen = {"n": 0}\n'
            'def crash_replace(src, dst):\n'
            '    real_replace(src, dst)\n'
            '    if str(dst).endswith(".env"):\n'
            '        seen["n"] += 1\n'
            '        if seen["n"] >= 2:\n'
            '            os._exit(9)\n'
            'os.replace = crash_replace\n'
            'with patch.object(sm, "inspect_volumes", return_value=True):\n'
            '    sm.commit_staged(sys.argv[2:])\n'
        )
        proc = subprocess.run(
            [sys.executable, '-I', '-B', '-c', child, str(REPO_ROOT / 'scripts')]
            + args + [str(staged_compose), str(stage_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 9, proc.stderr)
        gen_mid = json.loads(sm.read_private(keep_root / sm.GENERATION_FILE))
        self.assertIs(gen_mid['complete'], False)

        stage_dir2 = self.temp_root / 'keep-crash-stage-2'
        staged_compose2 = self.temp_root / 'keep-crash-staged-2.json'
        with patch.object(sm, 'inspect_volumes', return_value=True):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose2), str(stage_dir2)])
            sm.verify_staged(args + [str(staged_compose2), str(stage_dir2)])
            sm.commit_staged(args + [str(staged_compose2), str(stage_dir2)])
        self.assertTrue(sm.generation_complete(keep_root, 'storage-only'))
        self.assertEqual(sm.read_env(keep_root / 'postgres.env')['POSTGRES_PASSWORD'], orig_pg)
        gen_done = json.loads(sm.read_private(keep_root / sm.GENERATION_FILE))
        self.assertIs(gen_done['complete'], True)
        self.assertFalse(gen_done.get('adopted', False))

    def test_dl33_unmarked_envs_with_inline_legacy_or_keyfile_refuses_not_complete(self):
        # Codex P1-1: generation_complete must return False when .generation.json is absent and legacy sources coexist.
        root1 = self.temp_root / 'unmarked-inline'
        root1.mkdir(mode=0o700)
        sm.ensure_project_secrets(root1, mode='storage-only')
        (root1 / sm.GENERATION_FILE).unlink()
        sm.atomic_write(
            root1 / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:other@postgres:5432/mega2"\n',
        )
        self.assertFalse(sm.generation_complete(root1, 'storage-only'))
        with patch.object(sm, 'live_probe', side_effect=AssertionError('conflict must refuse before probe')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.apply_local(root1, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')

        root2 = self.temp_root / 'unmarked-keyfile'
        root2.mkdir(mode=0o700)
        sm.ensure_project_secrets(root2, mode='storage-only')
        (root2 / sm.GENERATION_FILE).unlink()
        sm.atomic_write(root2 / 'rustfs-secret', 'conflicting-secret\n')
        self.assertFalse(sm.generation_complete(root2, 'storage-only'))
        with patch.object(sm, 'live_probe', side_effect=AssertionError('conflict must refuse before probe')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.apply_local(root2, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')

    def test_dl33_commit_staged_with_retained_volumes_preserves_incomplete_megaui_envs(self):
        # Codex P1-2 + disposable_ignore_legacy: commit_staged must pass verified existing/has_retained_bind.
        ret_root = self.temp_root / 'incomplete-megaui-retained'
        ret_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(ret_root, mode='megaui')
        gen_doc = json.loads(sm.read_private(ret_root / sm.GENERATION_FILE))
        gen_doc['complete'] = False
        sm.atomic_write(ret_root / sm.GENERATION_FILE, json.dumps(gen_doc) + '\n')

        final_json = self.temp_root / 'incomplete-storage-final.json'
        staged_compose = self.temp_root / 'incomplete-storage-staged.json'
        stage_dir = self.temp_root / 'incomplete-storage-stage'
        final_json.write_text(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }), encoding='utf-8')
        args = [str(ret_root), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_json)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight(args)
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, '_assert_managed_storage', return_value={}), \
                patch.object(sm, '_is_disposable_incomplete_generation', wraps=sm._is_disposable_incomplete_generation) as disp_spy:
            sm.commit_staged(args + [str(staged_compose), str(stage_dir)])
        self.assertTrue((ret_root / 'megaui-next.env').is_file())
        self.assertTrue(any(call.kwargs.get('existing') is True for call in disp_spy.call_args_list))

        saved_pg = self.temp_root / 'incomplete-retained-pg'
        saved_pg.mkdir(mode=0o700)
        ret_root_bind = self.temp_root / 'incomplete-megaui-bind'
        ret_root_bind.mkdir(mode=0o700)
        sm.ensure_project_secrets(ret_root_bind, mode='megaui')
        gen_doc_b = json.loads(sm.read_private(ret_root_bind / sm.GENERATION_FILE))
        gen_doc_b['complete'] = False
        gen_doc_b['rollback_failed'] = True
        sm.atomic_write(ret_root_bind / sm.GENERATION_FILE, json.dumps(gen_doc_b) + '\n')
        staged_compose_b = self.temp_root / 'incomplete-bind-staged.json'
        stage_dir_b = self.temp_root / 'incomplete-bind-stage'
        args_bind = [str(ret_root_bind), 'storage-only', 'postgres:5432', 'keep', str(saved_pg), '', str(final_json)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.preflight(args_bind)
            sm.stage_candidate(args_bind + [str(staged_compose_b), str(stage_dir_b)])
        (saved_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
            sm.commit_staged(args_bind + [str(staged_compose_b), str(stage_dir_b)])
        self.assertTrue((ret_root_bind / 'megaui-next.env').is_file())
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, '_assert_managed_storage', return_value={}), \
                patch.object(sm, '_is_disposable_incomplete_generation', wraps=sm._is_disposable_incomplete_generation) as disp_spy_bind:
            sm.commit_staged(args_bind + [str(staged_compose_b), str(stage_dir_b)])
        self.assertTrue((ret_root_bind / 'megaui-next.env').is_file())
        self.assertTrue(any(call.kwargs.get('has_retained_bind') is True for call in disp_spy_bind.call_args_list))

        # disposable_ignore_legacy mutant check: containers or legacy evidence disqualifies disposable classification.
        with patch.object(sm, '_project_has_containers', return_value=True):
            self.assertFalse(sm._is_disposable_incomplete_generation(ret_root, existing=False, has_retained_bind=False, gen_doc=gen_doc))
        with patch.object(sm, '_project_has_containers', return_value=False), \
                patch.object(sm, '_has_legacy_evidence', return_value=True):
            self.assertFalse(sm._is_disposable_incomplete_generation(ret_root, existing=False, has_retained_bind=False, gen_doc=gen_doc))

    def test_dl33_app_dry_run_retained_bind_without_secrets_dir_and_dry_regen(self):
        # Codex P2-1 + app_dry_regen_call mutant: missing secrets/$PROJECT with retained bind refuses UNMANAGED_VOLUME / ROTATION_REQUIRED.
        deploy_dir = self.temp_root / 'dry-retained-missing-secrets'
        deploy_dir.mkdir(mode=0o700)
        saved_pg = self.temp_root / 'dry-retained-pg'
        saved_pg.mkdir(mode=0o700)
        (saved_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        env = {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}

        out, err = io.StringIO(), io.StringIO()
        rc = app.cli_main(
            [
                '--non-interactive', '--mode=storage-only',
                '--set', f'paths.postgres_dir={saved_pg}',
                '--dry-run',
            ],
            environ=env,
            stdout=out,
            stderr=err,
        )
        self.assertEqual((rc, out.getvalue()), (2, ''))
        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
        self.assertFalse((deploy_dir / 'secrets').exists())

        saved_rustfs = self.temp_root / 'dry-retained-rustfs'
        saved_rustfs.mkdir(mode=0o700)
        (saved_rustfs / 'format.json').write_text('{}\n', encoding='utf-8')
        out_r, err_r = io.StringIO(), io.StringIO()
        rc_r = app.cli_main(
            [
                '--non-interactive', '--mode=storage-only',
                '--set', f'paths.rustfs_dir={saved_rustfs}',
                '--dry-run', '--regenerate-secrets',
            ],
            environ=env,
            stdout=out_r,
            stderr=err_r,
        )
        self.assertEqual((rc_r, out_r.getvalue()), (2, ''))
        self.assertEqual(json.loads(err_r.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertFalse((deploy_dir / 'secrets').exists())

    def test_dl33_live_probe_rejects_stale_megaui_next_dsn_and_adopt_explicit_conflict(self):
        # next_dsn_skip + adopt_rotation_ok mutants.
        vals = {
            sm.PG: 'pg-good',
            sm.ACCESS: 'acc-good',
            sm.S3: 's3-good',
            sm.ADMIN: 'adm-good',
            sm.AUTH: 'auth-good',
            sm.MAIL: 'mail-good',
            sm.COLLAB: 'collab-good',
        }
        cid_map = {
            'rustfs': 'cid-rustfs',
            'rustfs-init': 'cid-rinit',
            'mega2': 'cid-mega2',
            'megaui-next': 'cid-next',
            'megaui-collab': 'cid-collab',
        }
        env_map = {
            'cid-rustfs': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
            'cid-rinit': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
            'cid-mega2': [
                'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-good',
                'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-good',
                'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm-good',
                'MEGA_DATABASE__DB_URL=postgres://mega2:pg-good@postgres:5432/mega2',
            ],
            'cid-next': [
                'BETTER_AUTH_SECRET=auth-good',
                'MEGA2_INTERNAL_ADMIN_BEARER=adm-good',
                'MEGA_COLLAB_INTERNAL_TOKEN=collab-good',
                'MEGA2_INTERNAL_MAIL_BEARER=mail-good',
                'S3_ACCESS_KEY_ID=acc-good',
                'S3_ACCESS_KEY_SECRET=s3-good',
                'DATABASE_URL=postgres://mega2:pg-stale@postgres:5432/megaui',
            ],
            'cid-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab-good'],
        }

        def fake_quiet(cmd, payload='', env=None):
            if cmd[:3] == ['docker', 'ps', '-q']:
                svc = cmd[-1].rsplit('=', 1)[1]
                return cid_map[svc] + '\n'
            if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                return json.dumps(env_map[cmd[4]])
            if cmd[:2] == ['docker', 'exec']:
                return ''
            raise AssertionError(f'unexpected quiet command: {cmd!r}')

        with patch.object(sm, '_verify_pg_auth', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.live_probe('proj-next-dsn', vals, read_only=True))

        adopt_root = self.temp_root / 'adopt-explicit-conflict'
        self._write_megaui_legacy(adopt_root, smtp='smtp-legacy')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.adopt(adopt_root, lambda _vals, *, read_only: True, mode='megaui', explicit_secrets={sm.PG: 'other-pw'})

    def test_dl33_base_external_storage_only_push_token_env_file_adoption_and_conflicts(self):
        # Codex P1-1: base external storage-only installation writes 4 raw .env files, surviving push-token,
        # nginx-only gateway.json, secure deploy-local.compose.yml (env_file refs, no inline secrets), and no marker.
        deploy_dir = self.temp_root / 'base-ext-adopt'
        root = sm.project_dir(deploy_dir, 'extbase')
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(root, create=True)
        rand_pg = 'pg-rand-$base'
        rand_acc = 'acc-rand-base'
        rand_s3 = 's3-rand-base'
        rand_push = 'push-rand-base'
        svc_envs = sm.service_env(
            'storage-only',
            {sm.PG: rand_pg, sm.ACCESS: rand_acc, sm.S3: rand_s3},
            address='127.0.0.1:15433',
        )
        for name, fields in svc_envs.items():
            sm.atomic_write(root / f'{name}.env', ''.join(f'{k}={v}\n' for k, v in fields.items()))
        sm.atomic_write(root / 'push-token', rand_push + '\n')
        sm.atomic_write(root / 'gateway.json', json.dumps({'services': {'nginx': {'image': 'nginx:alpine', 'network_mode': 'host'}}}))

        base_linux = REPO_ROOT / 'linux-storage-only-compose.yml'
        from deploy_local.py import compose_gen
        raw_base_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfsadmin'}},
                'rustfs-init': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfsadmin'}},
                'mega2': {
                    'image': 'mega2:1',
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfsadmin',
                        'MEGA_PROFILE': 'gateway',
                        'MEGA_GIT__PUSH_AUTH': 'token',
                    },
                },
            }
        }
        secure_model = compose_gen.secure_compose(raw_base_model, root, svc_envs)
        compose_path = root / 'deploy-local.compose.yml'
        sm.atomic_write(compose_path, json.dumps(secure_model, indent=2) + '\n')
        effective_json = self.temp_root / 'base-ext-effective.json'
        effective_json.write_text(json.dumps(raw_base_model), encoding='utf-8')
        staged_compose = self.temp_root / 'base-ext-staged.json'
        staged_compose.write_text(json.dumps(secure_model), encoding='utf-8')

        cids = {'postgres': 'c-pg', 'rustfs': 'c-rfs', 'rustfs-init': 'c-ri', 'mega2': 'c-m2'}
        state = {'push_ok': True}

        def fake_quiet(cmd, payload=''):
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return 'extbase_mega2-postgres\n'
            if cmd[:3] == ['docker', 'ps', '-aq']:
                return 'c-pg\n'
            if cmd[:3] == ['docker', 'ps', '-q']:
                svc = cmd[-1].rsplit('=', 1)[1]
                return cids[svc] + '\n'
            if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                cid = cmd[4]
                if cid == 'c-rfs':
                    return json.dumps([f'RUSTFS_ACCESS_KEY={rand_acc}', f'RUSTFS_SECRET_KEY={rand_s3}'])
                if cid == 'c-ri':
                    return json.dumps([f'RUSTFS_ACCESS_KEY={rand_acc}', f'RUSTFS_SECRET_KEY={rand_s3}'])
                if cid == 'c-m2':
                    return json.dumps([
                        'MEGA_PROFILE=gateway',
                        'MEGA_GIT__PUSH_AUTH=token',
                        f'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID={rand_acc}',
                        f'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY={rand_s3}',
                        f'MEGA_DATABASE__DB_URL=postgres://mega2:{sm.quote(rand_pg, safe="")}@127.0.0.1:15433/mega2',
                    ])
            if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Mounts}}']:
                return json.dumps([
                    {'Destination': '/etc/mega2/config.gateway.toml'},
                    {'Destination': '/run/secrets/mega2-push-token', 'Source': str(root / 'push-token')},
                ])
            if cmd[:3] == ['docker', 'exec', '-i'] and cmd[3] == 'c-ri':
                self.assertEqual(payload, f'{rand_acc}\n{rand_s3}\n')
                return ''
            if cmd[:2] == ['docker', 'exec'] and cmd[2] == 'c-m2':
                if cmd[3:] == ['cat', '/etc/mega2/config.gateway.toml']:
                    return '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                return (rand_push if state['push_ok'] else 'stale-push-token') + '\n'
            raise AssertionError(f'unexpected cmd: {cmd!r}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, '_verify_pg_auth', side_effect=lambda _p, pw: pw == rand_pg), \
                patch.dict(os.environ, {'DL_BASE_COMPOSE': str(base_linux)}, clear=False):
            # Preflight keep succeeds with DL_BASE_COMPOSE set (no false CREDENTIAL_CONFLICT from template defaults).
            sm.preflight([
                str(root), 'storage-only', '127.0.0.1:15433', 'keep', '', '',
                str(effective_json), str(compose_path),
            ])
            # Wrong auxiliary push-token refuses LEGACY_AUTH_UNPROVEN before marking adopted.
            state['push_ok'] = False
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.prepare(root, {
                    'deployment.mode': 'storage-only',
                    'deployment.project_name': 'extbase',
                    '_base_compose': str(base_linux),
                }, existing=True, address='127.0.0.1:15433')
            self.assertIsNone(sm._read_generation(root))

            # Matching push-token + saved values succeeds and publishes adopted complete generation.
            state['push_ok'] = True
            adopted = sm.prepare(root, {
                'deployment.mode': 'storage-only',
                'deployment.project_name': 'extbase',
                '_base_compose': str(base_linux),
            }, existing=True, address='127.0.0.1:15433')
            self.assertEqual(adopted['postgres']['POSTGRES_PASSWORD'], rand_pg)
            gen = sm._read_generation(root)
            self.assertTrue(gen and gen.get('complete') and gen.get('adopted'))

        # Negative conflict: inline environment in deploy-local.compose.yml overrides env_file per Compose precedence
        # and refuses CREDENTIAL_CONFLICT when it disagrees with saved postgres.env.
        (root / sm.GENERATION_FILE).unlink()
        conflict_model = json.loads(json.dumps(secure_model))
        conflict_model['services']['postgres']['environment'] = {'POSTGRES_PASSWORD': 'conflicting-inline-pw'}
        sm.atomic_write(compose_path, json.dumps(conflict_model, indent=2) + '\n')
        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.dict(os.environ, {'DL_BASE_COMPOSE': str(base_linux)}, clear=False):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.preflight([
                    str(root), 'storage-only', '127.0.0.1:15433', 'keep', '', '',
                    str(effective_json), str(compose_path),
                ])

    def test_dl33_yaml_inline_environment_map_comments_and_key_only_probe_failed(self):
        # Codex P1-2: inline YAML environment: {KEY: val} and environment: # comment must be parsed
        # rather than silently dropped, and unsupported YAML syntax must fail closed.
        root = self.temp_root / 'yaml-inline-map'
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(root, create=True)
        base_linux = REPO_ROOT / 'linux-storage-only-compose.yml'
        sm.atomic_write(
            root / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    environment: {POSTGRES_PASSWORD: changed}  # inline flow map + comment\n'
            '  rustfs:  # service comment\n'
            '    environment:  # header trailing comment\n'
            '      RUSTFS_ACCESS_KEY: rustfs\n',
        )
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(
                root,
                lambda _vals, *, read_only: True,
                mode='storage-only',
                base_compose=base_linux,
                dry_run=True,
            )

        # Codex R24 P1-1: quoted "environment" and 'env_file' headers in both adoption and complete-generation preview.
        sm.atomic_write(
            root / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    "environment": {POSTGRES_PASSWORD: changed}\n'
            '  rustfs:\n'
            '    environment:\n'
            '      RUSTFS_ACCESS_KEY: rustfs\n',
        )
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(
                root,
                lambda _vals, *, read_only: True,
                mode='storage-only',
                base_compose=base_linux,
                dry_run=True,
            )
        comp_root = self.temp_root / 'quoted-complete-preview'
        comp_root.mkdir(parents=True, mode=0o700)
        comp_env = sm.ensure_project_secrets(comp_root, mode='storage-only')
        sm.atomic_write(comp_root / 'alt-secret.env', 'POSTGRES_PASSWORD=wrong-quoted-ef\n')
        for q_name, q_yaml in (
            ('quoted_env', 'services:\n  postgres:\n    "environment": {POSTGRES_PASSWORD: wrong-quoted-env}\n'),
            ('quoted_ef', 'services:\n  postgres:\n    \'env_file\':\n      - alt-secret.env\n'),
            ('top_quoted_services', '"services":\n  postgres:\n    environment:\n      POSTGRES_PASSWORD: wrong-top\n'),
            ('quoted_include', '"include": [other.yml]\nservices:\n  postgres:\n    environment:\n      POSTGRES_PASSWORD: wrong-inc\n'),
            ('quoted_env_key', 'services:\n  postgres:\n    environment:\n      "POSTGRES_PASSWORD": wrong-key-quoted\n'),
            ('list_quoted_item', 'services:\n  postgres:\n    environment:\n      - "POSTGRES_PASSWORD=wrong-list-quoted"\n'),
            ('list_noeq_item', 'services:\n  postgres:\n    environment:\n      - POSTGRES_PASSWORD\n'),
            ('quoted_ef_path_key', 'services:\n  postgres:\n    env_file:\n      - "path": alt-secret.env\n'),
        ):
            with self.subTest(quoted_header=q_name):
                sm.atomic_write(comp_root / 'deploy-local.compose.yml', q_yaml)
                self.assertFalse(sm.generation_complete(comp_root, 'storage-only'))
                expected_code = 'UNSUPPORTED_LEGACY_FORMAT' if q_name in ('quoted_include', 'list_noeq_item') else 'CREDENTIAL_CONFLICT'
                with self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                    sm.adopt(comp_root, lambda _vals, *, read_only: True, mode='storage-only', action='keep', dry_run=True)
                self.assertEqual(sm.read_env(comp_root / 'postgres.env')['POSTGRES_PASSWORD'], comp_env['postgres']['POSTGRES_PASSWORD'])

        # Unsupported YAML (e.g. YAML sequence / alias) in environment fails closed with UNSUPPORTED_LEGACY_FORMAT.
        sm.atomic_write(
            root / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    environment: *shared_env\n',
        )
        with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.adopt(root, lambda _vals, *, read_only: True, mode='storage-only', base_compose=base_linux, dry_run=True)

        # Codex P2-1: key-only project (postgres-password only, no binds/marker/override) propagates PROBE_FAILED
        # instead of treating failed docker inventory as empty, while an empty root still yields dry-run preview.
        key_only = self.temp_root / 'key-only-probe-fail'
        key_only.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(key_only, create=True)
        sm.atomic_write(key_only / 'postgres-password', 'only-key\n')
        before_key = {p.name: p.read_bytes() for p in key_only.iterdir()}

        def failing_docker(cmd, payload=''):
            if cmd[:3] in (['docker', 'volume', 'ls'], ['docker', 'ps', '-aq']):
                raise sm.Refusal('PROBE_FAILED')
            raise AssertionError(f'unexpected cmd: {cmd!r}')

        with patch.object(sm, 'quiet', side_effect=failing_docker):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.prepare(key_only, {'deployment.mode': 'storage-only'}, False, 'postgres:5432', dry_run=True)
        self.assertEqual({p.name: p.read_bytes() for p in key_only.iterdir()}, before_key)

        no_ev = self.temp_root / 'no-evidence-dry-run'
        no_ev.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(no_ev, create=True)
        with patch.object(sm, 'quiet', side_effect=failing_docker):
            preview = sm.prepare(no_ev, {'deployment.mode': 'storage-only'}, False, 'postgres:5432', dry_run=True)
        self.assertIn('postgres', preview)
        self.assertEqual(list(no_ev.iterdir()), [])

    def test_dl33_shipped_megaui_bases_adopt_and_failed_ps_preserves_incomplete_keep(self):
        # Codex R16 P1-1: real linux-megaui-compose.yml and macos-orbstack-megaui-compose.yml have nested
        # ${MEGA_WORKSPACE_NAME:-${MEGA_SITE_NAME:-Mega}}; SERVICE_KEYS filtering skips non-secret defaults.
        for idx, tpl_name in enumerate(('linux-megaui-compose.yml', 'macos-orbstack-megaui-compose.yml')):
            with self.subTest(tpl_name=tpl_name):
                shipped_megaui_tpl = REPO_ROOT / tpl_name
                parsed = list(sm._compose_layer_items(shipped_megaui_tpl.read_text(encoding='utf-8'), allow_base_defaults=True))
                parsed_keys = {k for _svc, k, _v, _r in parsed}
                self.assertIn('POSTGRES_PASSWORD', parsed_keys)
                self.assertIn('BETTER_AUTH_SECRET', parsed_keys)

                proj = self.temp_root / f'adopt-real-megaui-{idx}'
                proj.mkdir(parents=True, mode=0o700, exist_ok=True)
                sm.private_root(proj, create=True)
                expected_vals, _ = sm._legacy_read_with_sources(proj, mode='megaui', base_compose=shipped_megaui_tpl)
                sm.atomic_write(
                    proj / 'deploy-local.compose.yml',
                    'services:\n'
                    '  mega2:\n'
                    '    environment:\n'
                    '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm-keep"\n'
                    '  megaui-next:\n'
                    '    environment:\n'
                    '      BETTER_AUTH_SECRET: "auth-keep"\n'
                    '      MEGA2_INTERNAL_ADMIN_BEARER: "adm-keep"\n',
                )
                probe_calls = []

                def probe_ok(data, *, read_only):
                    probe_calls.append((read_only, data.get(sm.PG), data.get(sm.AUTH), data.get(sm.ADMIN)))
                    return True

                addr = '127.0.0.1:15433' if tpl_name.startswith('linux-') else 'postgres:5432'
                with patch.object(sm, 'inspect_volumes', return_value=True):
                    env = sm.adopt(proj, probe_ok, mode='megaui', base_compose=shipped_megaui_tpl, address=addr)
                self.assertEqual(probe_calls, [(True, expected_vals[sm.PG], 'auth-keep', 'adm-keep')])
                self.assertEqual(env['megaui-next']['BETTER_AUTH_SECRET'], 'auth-keep')
                self.assertEqual(env['megaui-next']['MEGA2_INTERNAL_ADMIN_BEARER'], 'adm-keep')
                gen = sm._read_generation(proj)
                self.assertTrue(gen and gen.get('complete') and gen.get('adopted'))

        # Codex R16 P1-2: incomplete marker without adopted/rollback_failed must propagate PROBE_FAILED
        # when docker ps -aq fails instead of discarding original credentials as disposable.
        inc_root = self.temp_root / 'inc-failed-ps'
        inc_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(inc_root, create=True)
        orig_env = sm.ensure_project_secrets(inc_root, mode='storage-only')
        orig_pw = orig_env['postgres']['POSTGRES_PASSWORD']
        sm.atomic_write(
            inc_root / sm.GENERATION_FILE,
            json.dumps({'version': 1, 'complete': False, 'files': ['postgres.env', 'rustfs.env', 'rustfs-init.env', 'mega2.env']}) + '\n',
        )

        def fail_ps_quiet(cmd, payload=''):
            if cmd[:3] == ['docker', 'ps', '-aq']:
                raise sm.Refusal('PROBE_FAILED')
            raise AssertionError(f'unexpected cmd: {cmd!r}')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fail_ps_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.prepare(inc_root, {'deployment.mode': 'storage-only'}, False, 'postgres:5432', dry_run=True)
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.ensure_project_secrets(inc_root, mode='storage-only', existing=False)
        self.assertEqual(sm.read_env(inc_root / 'postgres.env')['POSTGRES_PASSWORD'], orig_pw)

        # Missing docker binary in quiet() raises deterministic Refusal('PROBE_FAILED').
        with patch.object(sm.subprocess, 'run', side_effect=FileNotFoundError('no docker')):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.quiet(['docker', 'ps', '-aq'])

        # Claude R16 P2-1: complete generation --non-interactive --dry-run works offline (daemon down OR docker absent).
        comp_deploy = self.temp_root / 'offline-complete-dry'
        comp_root = comp_deploy / 'secrets' / 'offproj'
        comp_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(comp_root, create=True)
        sm.ensure_project_secrets(comp_root, mode='storage-only')
        before_comp = {p.name: p.read_bytes() for p in comp_root.iterdir()}
        comp_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(comp_deploy)}
        with patch.object(sm.subprocess, 'run', side_effect=FileNotFoundError('no docker')):
            out_off, err_off = io.StringIO(), io.StringIO()
            rc_off = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=offproj'],
                environ=comp_env, stdout=out_off, stderr=err_off,
            )
        self.assertEqual(rc_off, 0, err_off.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in comp_root.iterdir()}, before_comp)

        # Codex R16 P2-1: top-level preview on key-only (rustfs-secret) with stopped containers and retained volume refuses.
        ko_deploy = self.temp_root / 'ko-rfs-deploy'
        ko_root = ko_deploy / 'secrets' / 'korfs'
        ko_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(ko_root, create=True)
        sm.atomic_write(ko_root / 'rustfs-secret', 'only-rfs\n')
        before_ko = {p.name: p.read_bytes() for p in ko_root.iterdir()}
        ko_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(ko_deploy)}

        def ko_quiet(cmd, payload=''):
            if cmd[:3] == ['docker', 'ps', '-aq']:
                return ''
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return 'korfs_mega2-postgres\n'
            raise AssertionError(f'unexpected cmd: {cmd!r}')

        with patch.object(sm, 'quiet', side_effect=ko_quiet):
            out_ko, err_ko = io.StringIO(), io.StringIO()
            rc_ko = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=korfs'],
                environ=ko_env, stdout=out_ko, stderr=err_ko,
            )
        self.assertEqual(rc_ko, 2)
        self.assertEqual(json.loads(err_ko.getvalue())['error']['code'], 'LEGACY_CREDENTIAL_MISSING')
        self.assertEqual({p.name: p.read_bytes() for p in ko_root.iterdir()}, before_ko)

        # Claude R16 P2-2: top-level app.cli_main --non-interactive --dry-run success path on legacy inline-secret compose
        # invokes live_probe(read_only=True), returns rc=0, and leaves secrets/ byte-identical.
        suc_deploy = self.temp_root / 'dry-top-success'
        suc_root = suc_deploy / 'secrets' / 'sucproj'
        suc_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.private_root(suc_root, create=True)
        sm.atomic_write(
            suc_root / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    environment:\n'
            '      POSTGRES_PASSWORD: legacy-pg-top\n'
            '  rustfs:\n'
            '    environment:\n'
            '      RUSTFS_ACCESS_KEY: legacy-acc-top\n'
            '      RUSTFS_SECRET_KEY: legacy-s3-top\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:legacy-pg-top@postgres:5432/mega2"\n'
            '      MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID: legacy-acc-top\n'
            '      MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY: legacy-s3-top\n',
        )
        before_suc = {p.name: p.read_bytes() for p in suc_root.iterdir()}
        probe_hits = []

        def fake_top_probe(project, data, *, read_only, root=None, **kw):
            probe_hits.append((project, read_only, data.get(sm.PG)))
            return read_only is True

        suc_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(suc_deploy)}
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'live_probe', side_effect=fake_top_probe):
            out_s, err_s = io.StringIO(), io.StringIO()
            rc_s = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=sucproj'],
                environ=suc_env, stdout=out_s, stderr=err_s,
            )
        self.assertEqual(rc_s, 0, err_s.getvalue())
        self.assertEqual(probe_hits, [('sucproj', True, 'legacy-pg-top')])
        self.assertEqual({p.name: p.read_bytes() for p in suc_root.iterdir()}, before_suc)

    def test_dl33_linux_pg_port_override_markerless_complete_offline_dry_run_and_web_secret_unchanged(self):
        # Codex R17 P2-1: explicit Linux ports.postgres applies to generated MEGA_DATABASE__DB_URL,
        # while unset ports.postgres preserves custom template defaults.
        deploy_dir = self.temp_root / 'lx-port-deploy'
        home_dir = self.temp_root / 'lx-port-home'
        home_dir.mkdir(mode=0o700)
        proj_ovr = deploy_dir / 'secrets' / 'lxovr'
        proj_ovr.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_ovr, mode='storage-only')
        lx_tpl = self.temp_root / 'lx-port-compose.yml'
        lx_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        lx_model = json.dumps({
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
            },
            'volumes': {'pg_data': {}},
        })
        bin_dir = self.temp_root / 'lx-port-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{lx_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        lx_env = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        with patch.dict(os.environ, {'PATH': lx_env['PATH']}, clear=False):
            out_p, err_p = io.StringIO(), io.StringIO()
            rc_p = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=lxovr',
                    '--set', 'deployment.platform=linux',
                    '--set', 'ports.postgres=25433',
                    '--set', f'compose.file={lx_tpl}',
                    '--regenerate-secrets',
                ],
                environ=lx_env, stdout=out_p, stderr=err_p,
            )
        self.assertEqual(rc_p, 0, err_p.getvalue())
        self.assertEqual(
            sm.urlsplit(sm.read_env(proj_ovr / 'mega2.env')['MEGA_DATABASE__DB_URL']).port,
            25433,
        )

        # Unset ports.postgres preserves non-default template port (35433).
        lx_custom_model = json.dumps({
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:35433/mega2'},
                },
            },
            'volumes': {'pg_data': {}},
        })
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{lx_custom_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        proj_keep = deploy_dir / 'secrets' / 'lxkeep'
        proj_keep.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_keep, mode='storage-only')
        with patch.dict(os.environ, {'PATH': lx_env['PATH']}, clear=False):
            out_k, err_k = io.StringIO(), io.StringIO()
            rc_k = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=lxkeep',
                    '--set', 'deployment.platform=linux',
                    '--set', f'compose.file={lx_tpl}',
                    '--regenerate-secrets',
                ],
                environ=lx_env, stdout=out_k, stderr=err_k,
            )
        self.assertEqual(rc_k, 0, err_k.getvalue())
        self.assertEqual(
            sm.urlsplit(sm.read_env(proj_keep / 'mega2.env')['MEGA_DATABASE__DB_URL']).port,
            35433,
        )

        # Claude R17 P2-1: marker-less DL-07-era complete install + published env_file-only deploy-local.compose.yml
        # succeeds offline on --dry-run with daemon down or missing docker and 0 docker calls (kills app_fast_off).
        dl07_deploy = self.temp_root / 'dl07-markerless-dry'
        dl07_root = dl07_deploy / 'secrets' / 'legacycomp'
        dl07_root.mkdir(parents=True, mode=0o700)
        sm.private_root(dl07_root, create=True)
        sm.ensure_project_secrets(dl07_root, mode='storage-only')
        (dl07_root / sm.GENERATION_FILE).unlink(missing_ok=True)
        sm.atomic_write(
            dl07_root / 'deploy-local.compose.yml',
            'services:\n'
            '  postgres:\n'
            '    env_file:\n'
            f'      - path: {dl07_root / "postgres.env"}\n'
            '        format: raw\n'
            '  rustfs:\n'
            '    env_file:\n'
            f'      - path: {dl07_root / "rustfs.env"}\n'
            '        format: raw\n'
            '  rustfs-init:\n'
            '    env_file:\n'
            f'      - path: {dl07_root / "rustfs-init.env"}\n'
            '        format: raw\n'
            '  mega2:\n'
            '    env_file:\n'
            f'      - path: {dl07_root / "mega2.env"}\n'
            '        format: raw\n',
        )
        before_dl07 = {p.name: p.read_bytes() for p in dl07_root.iterdir()}
        dl07_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dl07_deploy)}
        for exc_obj in (
            subprocess.CalledProcessError(1, ['docker'], stderr='Cannot connect to Docker daemon'),
            FileNotFoundError('no docker'),
        ):
            with patch.object(sm.subprocess, 'run', side_effect=exc_obj) as mock_run:
                out_m, err_m = io.StringIO(), io.StringIO()
                rc_m = app.cli_main(
                    ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=legacycomp'],
                    environ=dl07_env, stdout=out_m, stderr=err_m,
                )
            self.assertEqual(rc_m, 0, err_m.getvalue())
            self.assertEqual(mock_run.call_count, 0)
            self.assertEqual({p.name: p.read_bytes() for p in dl07_root.iterdir()}, before_dl07)

        # Claude R17 P2-2: --dry-run on complete megaui generation with changed WEB_SECRETS / --secret-file
        # keeps megaui-next.env byte-identical (kills sm_fast_writes).
        ui_deploy = self.temp_root / 'megaui-fast-dry'
        ui_root = ui_deploy / 'secrets' / 'uifast'
        ui_root.mkdir(parents=True, mode=0o700)
        sm.private_root(ui_root, create=True)
        sm.ensure_project_secrets(
            ui_root,
            mode='megaui',
            explicit_secrets={'megaui.smtp_password': 'initial-smtp-secret'},
        )
        before_ui = {p.name: p.read_bytes() for p in ui_root.iterdir()}
        smtp_f = self.temp_root / 'changed-smtp.secret'
        smtp_f.write_text('changed-smtp-secret\n', encoding='utf-8')
        smtp_f.chmod(0o600)
        ui_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(ui_deploy)}
        out_u, err_u = io.StringIO(), io.StringIO()
        rc_u = app.cli_main(
            [
                '--non-interactive', '--dry-run', '--mode=megaui',
                '--set', 'deployment.project_name=uifast',
                '--secret-file', f'megaui.smtp_password={smtp_f}',
            ],
            environ=ui_env, stdout=out_u, stderr=err_u,
        )
        self.assertEqual(rc_u, 0, err_u.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in ui_root.iterdir()}, before_ui)
        sm.prepare(
            ui_root,
            {'deployment.mode': 'megaui', 'megaui.smtp_password': 'changed-smtp-secret'},
            False,
            'postgres:5432',
            dry_run=True,
        )
        self.assertEqual({p.name: p.read_bytes() for p in ui_root.iterdir()}, before_ui)

        # Claude R18 P2-1: macOS / non-loopback guard keeps model port 5432 even when --set ports.postgres=25433.
        mac_custom_model = json.dumps({
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
            'volumes': {'pg_data': {}},
        })
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{mac_custom_model}'\n"
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        mac_deploy = self.temp_root / 'mac-port-deploy'
        proj_mac = mac_deploy / 'secrets' / 'macport'
        proj_mac.mkdir(parents=True, mode=0o700, exist_ok=True)
        sm.ensure_project_secrets(proj_mac, mode='storage-only')
        mac_env = {'PATH': lx_env['PATH'], 'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mac_deploy)}
        with patch.dict(os.environ, {'PATH': lx_env['PATH']}, clear=False):
            out_mac, err_mac = io.StringIO(), io.StringIO()
            rc_mac = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=macport',
                    '--set', 'deployment.platform=macos',
                    '--set', 'ports.postgres=25433',
                    '--set', f'compose.file={lx_tpl}',
                    '--regenerate-secrets',
                ],
                environ=mac_env, stdout=out_mac, stderr=err_mac,
            )
        self.assertEqual(rc_mac, 0, err_mac.getvalue())
        self.assertEqual(
            sm.urlsplit(sm.read_env(proj_mac / 'mega2.env')['MEGA_DATABASE__DB_URL']).port,
            5432,
        )

        # Claude R18 P2-2: legacy source changing between probe and post-probe recheck refuses CREDENTIAL_CONFLICT (kills post_recheck_off).
        recheck_root = deploy_dir / 'secrets' / 'postrecheck'
        recheck_root.mkdir(parents=True, mode=0o700)
        sm.atomic_write(recheck_root / 'postgres-password', 'old-pg\n')
        sm.atomic_write(recheck_root / 'rustfs-access', 'old-ak\n')
        sm.atomic_write(recheck_root / 'rustfs-secret', 'old-sk\n')

        def mutate_source_on_probe(values, *, read_only):
            sm.atomic_write(recheck_root / 'rustfs-secret', 'changed-during-probe\n')
            return True

        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(recheck_root, mutate_source_on_probe, mode='storage-only', dry_run=True)

        # Codex R19 P1-1: alternate, missing, conflicting env_file and inline overrides on deploy-local.compose.yml
        # (both marker-less and with complete:true) invalidate offline completeness and refuse with bytes unchanged.
        alt_deploy = self.temp_root / 'alt-binding-dry'
        alt_root = alt_deploy / 'secrets' / 'altcomp'
        alt_root.mkdir(parents=True, mode=0o700)
        sm.private_root(alt_root, create=True)
        sm.ensure_project_secrets(alt_root, mode='storage-only')
        (alt_root / sm.GENERATION_FILE).unlink(missing_ok=True)
        sm.atomic_write(alt_root / 'alternate.env', 'POSTGRES_PASSWORD=other-pg-password\n')
        alt_env = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(alt_deploy)}
        canonical_compose = {
            'services': {
                svc: {'env_file': [{'path': str(alt_root / f'{svc}.env'), 'format': 'raw'}]}
                for svc in sm.CORE_SERVICES
            }
        }
        variant_cases = []
        alt_doc = json.loads(json.dumps(canonical_compose))
        alt_doc['services']['postgres']['env_file'] = [{'path': str(alt_root / 'alternate.env'), 'format': 'raw'}]
        variant_cases.append(('alternate', alt_doc, False, 'CREDENTIAL_CONFLICT'))
        miss_doc = json.loads(json.dumps(canonical_compose))
        miss_doc['services']['postgres'] = {'image': 'postgres:18.7-alpine3.24'}
        variant_cases.append(('missing', miss_doc, False, 'LEGACY_AUTH_UNPROVEN'))
        conf_doc = json.loads(json.dumps(canonical_compose))
        conf_doc['services']['postgres']['env_file'] = [
            {'path': str(alt_root / 'alternate.env'), 'format': 'raw'},
            {'path': str(alt_root / 'postgres.env'), 'format': 'raw'},
        ]
        variant_cases.append(('conflicting_list', conf_doc, False, 'CREDENTIAL_CONFLICT'))
        variant_cases.append(('complete_marker_alternate', alt_doc, True, 'CREDENTIAL_CONFLICT'))
        inline_doc = json.loads(json.dumps(canonical_compose))
        inline_doc['services']['postgres']['environment'] = {'POSTGRES_PASSWORD': 'other-inline-password'}
        variant_cases.append(('complete_marker_inline', inline_doc, True, 'CREDENTIAL_CONFLICT'))

        for vname, cmp_doc, keep_marker, expected_code in variant_cases:
            with self.subTest(variant=vname):
                if keep_marker:
                    sm.atomic_write(
                        alt_root / sm.GENERATION_FILE,
                        json.dumps({'version': 1, 'complete': True, 'adopted': False, 'files': [f'{s}.env' for s in sm.CORE_SERVICES]}),
                    )
                else:
                    (alt_root / sm.GENERATION_FILE).unlink(missing_ok=True)
                sm.atomic_write(alt_root / 'deploy-local.compose.yml', json.dumps(cmp_doc))
                before_v = {p.name: p.read_bytes() for p in alt_root.iterdir()}
                self.assertFalse(sm.generation_complete(alt_root, 'storage-only'))
                with patch.object(sm.subprocess, 'run', side_effect=FileNotFoundError('no docker')):
                    out_v, err_v = io.StringIO(), io.StringIO()
                    rc_v = app.cli_main(
                        ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=altcomp'],
                        environ=alt_env, stdout=out_v, stderr=err_v,
                    )
                self.assertEqual(rc_v, 2)
                self.assertIn(json.loads(err_v.getvalue())['error']['code'], (expected_code, 'PROBE_FAILED'))
                self.assertEqual({p.name: p.read_bytes() for p in alt_root.iterdir()}, before_v)
                with patch.object(sm, 'quiet', return_value=''):
                    out_v2, err_v2 = io.StringIO(), io.StringIO()
                    rc_v2 = app.cli_main(
                        ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=altcomp'],
                        environ=alt_env, stdout=out_v2, stderr=err_v2,
                    )
                self.assertEqual(rc_v2, 2)
                self.assertEqual(json.loads(err_v2.getvalue())['error']['code'], expected_code)
                self.assertEqual({p.name: p.read_bytes() for p in alt_root.iterdir()}, before_v)
                with self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                    sm.adopt(alt_root, None, mode='storage-only', action='keep')
                self.assertEqual({p.name: p.read_bytes() for p in alt_root.iterdir()}, before_v)

        # Codex R19 P1-2: regenerating over a standalone 0600 deploy-local.compose.yml holding old inline credentials
        # (in both storage-only and megaui modes) migrates deploy-local.compose.yml transactionally to canonical env_file.
        for regen_mode in ('storage-only', 'megaui'):
            with self.subTest(regen_mode=regen_mode):
                mig_deploy = self.temp_root / f'mig-inline-{regen_mode}'
                mig_home = self.temp_root / f'mig-home-{regen_mode}'
                mig_home.mkdir(mode=0o700)
                mig_root = mig_deploy / 'secrets' / 'miginline'
                mig_root.mkdir(parents=True, mode=0o700)
                sm.private_root(mig_root, create=True)
                old_svcs = {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'old_pg_inline'}},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'old_ak', 'RUSTFS_SECRET_KEY': 'old_sk'}},
                    'rustfs-init': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'old_ak', 'RUSTFS_SECRET_KEY': 'old_sk'}},
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:old_pg_inline@postgres:5432/mega2',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'old_ak',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'old_sk',
                        },
                    },
                }
                if regen_mode == 'megaui':
                    old_svcs['mega2']['environment']['MEGA_OAUTH__INTERNAL_ADMIN_TOKEN'] = 'old_adm'
                    old_svcs['mega2']['labels'] = {'com.example.custom': 'keep-me'}
                    old_svcs['megaui-next'] = {
                        'image': 'web:1',
                        'environment': {
                            'BETTER_AUTH_SECRET': 'old_auth',
                            'MEGA2_INTERNAL_ADMIN_BEARER': 'old_adm',
                            'MEGA2_INTERNAL_MAIL_BEARER': 'old_mail',
                            'MEGA_COLLAB_INTERNAL_TOKEN': 'old_collab',
                            'DATABASE_URL': 'postgres://megaui:old_pg_inline@postgres:5432/megaui',
                            'SMTP_PASS': 'fixture-only',
                            'SMTP_HOST': 'smtp.inline.test',
                            'SMTP_PORT': '587',
                            'SMTP_USER': 'mailer',
                            'GOOGLE_CLIENT_ID': 'gid-inline',
                            'GITHUB_CLIENT_ID': 'ghid-inline',
                            'AI_BASE_URL': 'https://ai.inline.test/v1',
                            'MEGAUI_SYSTEM_ADMIN_EMAILS': 'admin@inline.test',
                        },
                    }
                    old_svcs['megaui-collab'] = {'image': 'collab:1', 'environment': {'MEGA_COLLAB_INTERNAL_TOKEN': 'old_collab'}}
                    old_svcs['website-db-init'] = {'image': 'dbinit:1', 'environment': {'DATABASE_URL': 'postgres://megaui:old_pg_inline@postgres:5432/megaui', 'DATABASE_ADMIN_URL': 'postgres://postgres:old_pg_inline@postgres:5432/postgres'}}
                sm.atomic_write(mig_root / 'deploy-local.compose.yml', json.dumps({'services': old_svcs, 'volumes': {'pg_data': {}}}))

                clean_model = {
                    'services': {
                        svc: {
                            'image': f'{svc}:1',
                            'volumes': ([{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}] if svc == 'postgres' else []),
                            'environment': ({'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'} if svc == 'mega2' else {}),
                        }
                        for svc in old_svcs
                    },
                    'volumes': {'pg_data': {}},
                }
                custom_tpl = self.temp_root / f'mig-tpl-{regen_mode}.yml'
                custom_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                mig_bin = self.temp_root / f'mig-bin-{regen_mode}'
                mig_bin.mkdir(mode=0o700)
                install_authority_docker(mig_bin / 'docker')
                mig_env = {'FAKE_COMPOSE_MODEL': json.dumps(clean_model), 'PATH': f"{mig_bin}:{os.environ['PATH']}", 'HOME': str(mig_home), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mig_deploy)}
                before_mig = {p.name: p.read_bytes() for p in mig_root.iterdir()}
                dry_mig = subprocess.run(
                    [
                        str(REPO_ROOT / 'deploy-local.sh'),
                        '--non-interactive', '--dry-run', f'--mode={regen_mode}',
                        '--set', 'deployment.project_name=miginline',
                        '--set', f'compose.file={custom_tpl}',
                        '--regenerate-secrets',
                    ],
                    env=mig_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(dry_mig.returncode, 0, dry_mig.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in mig_root.iterdir()}, before_mig)

                live_mig = subprocess.run(
                    [
                        str(REPO_ROOT / 'deploy-local.sh'),
                        '--non-interactive', f'--mode={regen_mode}',
                        '--set', 'deployment.project_name=miginline',
                        '--set', f'compose.file={custom_tpl}',
                        '--regenerate-secrets',
                    ],
                    env=mig_env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(live_mig.returncode, 0, live_mig.stderr)
                migrated_text = (mig_root / 'deploy-local.compose.yml').read_text(encoding='utf-8')
                self.assertNotIn('old_pg_inline', migrated_text)
                self.assertNotIn('old_ak', migrated_text)
                migrated_doc = json.loads(migrated_text)
                expected_svcs = set(sm.CORE_SERVICES) | (set(sm.MEGAUI_SERVICES) if regen_mode == 'megaui' else set())
                sm._verify_compose_env_paths(migrated_doc, mig_root, expected_svcs, check_project_label=True)
                self.assertFalse(sm._inline_legacy_secrets(mig_root))
                self.assertTrue(sm.generation_complete(mig_root, regen_mode))
                new_pg_pw = sm.read_env(mig_root / 'postgres.env')['POSTGRES_PASSWORD']
                self.assertEqual(len(bytes.fromhex(new_pg_pw)), 32)
                self.assertEqual(sm.unquote(sm.urlsplit(sm.read_env(mig_root / 'mega2.env')['MEGA_DATABASE__DB_URL']).password), new_pg_pw)
                if regen_mode == 'megaui':
                    self.assertEqual(sm.read_env(mig_root / 'megaui-next.env').get('SMTP_PASS'), 'fixture-only')
                    self.assertEqual(migrated_doc['services']['mega2'].get('labels'), {'com.example.custom': 'keep-me'})
                    web_env_migrated = migrated_doc['services']['megaui-next']['environment']
                    self.assertEqual(web_env_migrated.get('SMTP_HOST'), 'smtp.inline.test')
                    self.assertEqual(web_env_migrated.get('SMTP_PORT'), '587')
                    self.assertEqual(web_env_migrated.get('SMTP_USER'), 'mailer')
                    self.assertEqual(web_env_migrated.get('GOOGLE_CLIENT_ID'), 'gid-inline')
                    self.assertEqual(web_env_migrated.get('GITHUB_CLIENT_ID'), 'ghid-inline')
                    self.assertEqual(web_env_migrated.get('AI_BASE_URL'), 'https://ai.inline.test/v1')
                    self.assertEqual(web_env_migrated.get('MEGAUI_SYSTEM_ADMIN_EMAILS'), 'admin@inline.test')

        # Codex R33 P1-1: gateway-only prior source preserves WEB_SECRETS and non-secret fields,
        # and ambiguous/conflicting or lossy overrides fail closed before replacement.
        gw_only_root = self.temp_root / 'mig-gw-only'
        gw_only_root.mkdir(mode=0o700)
        sm.private_root(gw_only_root, create=True)
        sm.atomic_write(gw_only_root / 'gateway.json', json.dumps({
            'services': {
                'nginx': {'image': 'nginx:alpine', 'labels': {'com.example.gw': 'yes'}},
                'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'gw_ak', 'RUSTFS_SECRET_KEY': 'gw_sk'}},
                'megaui-next': {
                    'environment': {
                        'SMTP_PASS': 'gw-only-smtp',
                        'GOOGLE_CLIENT_SECRET': 'gw-google-sec',
                        'SMTP_HOST': 'smtp.gw.test',
                        'MEGAUI_SYSTEM_ADMIN_EMAILS': 'gw@example.test',
                    }
                },
            }
        }))
        gw_regen = sm.adopt(gw_only_root, None, mode='megaui', regenerate=True, empty=True)
        self.assertEqual(gw_regen['megaui-next']['SMTP_PASS'], 'gw-only-smtp')
        self.assertEqual(gw_regen['megaui-next']['GOOGLE_CLIENT_SECRET'], 'gw-google-sec')
        self.assertEqual(sm.read_env(gw_only_root / 'megaui-next.env').get('SMTP_PASS'), 'gw-only-smtp')
        gw_after = json.loads((gw_only_root / 'gateway.json').read_text(encoding='utf-8'))
        self.assertEqual(gw_after['services']['nginx']['labels'], {'com.example.gw': 'yes'})
        self.assertEqual(
            gw_after['services']['megaui-next']['environment'],
            {'SMTP_HOST': 'smtp.gw.test', 'MEGAUI_SYSTEM_ADMIN_EMAILS': 'gw@example.test'},
        )

        # Conflicting prior values / conflicting candidate model label / lossy YAML override refuse before replacement.
        conflict_root = self.temp_root / 'mig-conflict-overrides'
        conflict_root.mkdir(mode=0o700)
        sm.private_root(conflict_root, create=True)
        sm.atomic_write(conflict_root / 'deploy-local.compose.yml', json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1', 'labels': {'com.example.custom': 'old-val'}},
                'megaui-next': {'image': 'web:1', 'environment': {'SMTP_PASS': 'inline-pass', 'SMTP_HOST': 'old.smtp'}},
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {'image': 'dbinit:1'},
            }
        }))
        sm.atomic_write(conflict_root / 'gateway.json', json.dumps({
            'services': {'megaui-next': {'environment': {'SMTP_PASS': 'gw-pass'}}}
        }))
        before_conflict = {p.name: p.read_bytes() for p in conflict_root.iterdir()}
        cand_mu = {
            'services': {
                'postgres': {'image': 'postgres:1'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1', 'labels': {'com.example.custom': 'new-val'}},
                'megaui-next': {'image': 'web:1', 'environment': {'SMTP_HOST': 'new.smtp'}},
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {'image': 'dbinit:1'},
            }
        }
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(conflict_root, None, mode='megaui', regenerate=True, empty=True, model=cand_mu)
        self.assertEqual({p.name: p.read_bytes() for p in conflict_root.iterdir()}, before_conflict)

        # Remove gateway conflict; candidate model label/SMTP_HOST conflict still refuses CREDENTIAL_CONFLICT.
        (conflict_root / 'gateway.json').unlink()
        before_conflict2 = {p.name: p.read_bytes() for p in conflict_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(conflict_root, None, mode='megaui', regenerate=True, empty=True, model=cand_mu)
        self.assertEqual({p.name: p.read_bytes() for p in conflict_root.iterdir()}, before_conflict2)

        # Lossy YAML custom override (unpreserved labels block) refuses UNSUPPORTED_LEGACY_FORMAT before replacement.
        yaml_lossy_root = self.temp_root / 'mig-yaml-lossy'
        yaml_lossy_root.mkdir(mode=0o700)
        sm.private_root(yaml_lossy_root, create=True)
        sm.atomic_write(yaml_lossy_root / 'deploy-local.compose.yml',
                        'services:\n  mega2:\n    labels:\n      com.example.custom: keep\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old@postgres:5432/mega2"\n')
        before_yaml_lossy = {p.name: p.read_bytes() for p in yaml_lossy_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.adopt(yaml_lossy_root, None, mode='storage-only', regenerate=True, empty=True, model={
                'services': {
                    'postgres': {'image': 'postgres:1'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    'mega2': {'image': 'mega2:1'},
                }
            })
        self.assertEqual({p.name: p.read_bytes() for p in yaml_lossy_root.iterdir()}, before_yaml_lossy)

    def test_dl33_overlay_noncanonical_and_retire_edge_matrix(self):
        # Claude R20 P2-1: pin every _compose_overlay_noncanonical, gateway.json, env_file shape,
        # and regenerate/retire guard via generation_complete, app.cli_main --dry-run, and adopt(regenerate=True).
        env_no_docker = {'PATH': os.environ['PATH'], 'HOME': str(self.temp_root), 'TMPDIR': str(self.temp_root)}

        def make_proj(name, *, mode='storage-only', adopted=False, complete=True, explicit_secrets=None):
            dep = self.temp_root / f'p21-{name}'
            r = dep / 'secrets' / 'p21'
            r.mkdir(parents=True, mode=0o700)
            sm.private_root(r, create=True)
            vals = dict(explicit_secrets) if explicit_secrets is not None else {sm.PG: 'saved$pg-1', sm.S3: 'saved$s3-1', sm.ACCESS: 'saved_ak'}
            if mode == 'megaui':
                vals.update({sm.ADMIN: 'saved_adm', sm.AUTH: 'saved_auth', sm.MAIL: 'saved_mail', sm.COLLAB: 'saved_coll'})
            sm.ensure_project_secrets(r, mode=mode, explicit_secrets=vals, adopted=adopted)
            if not complete:
                (r / sm.GENERATION_FILE).unlink(missing_ok=True)
            canon = {svc: {'env_file': [{'path': str(r / f'{svc}.env'), 'format': 'raw'}]} for svc in sm.CORE_SERVICES}
            return dep, r, canon

        def assert_dry_refuses(dep, r, expected_codes, *, mode='storage-only'):
            self.assertFalse(sm.generation_complete(r, mode))
            before = {p.name: p.read_bytes() for p in r.iterdir()}
            with patch.object(sm.subprocess, 'run', side_effect=FileNotFoundError('no docker')):
                out, err = io.StringIO(), io.StringIO()
                rc = app.cli_main(
                    ['--non-interactive', '--dry-run', f'--mode={mode}', '--set', 'deployment.project_name=p21'],
                    environ={**env_no_docker, 'MEGA2_DEPLOY_DIR': str(dep)},
                    stdout=out, stderr=err,
                )
            self.assertEqual(rc, 2)
            self.assertIn(json.loads(err.getvalue())['error']['code'], expected_codes)
            self.assertEqual({p.name: p.read_bytes() for p in r.iterdir()}, before)

        # 1. Adopted complete generation with mismatched inline secrets (plain, $-bearing, DB-URL) + mixed inline & env_file.
        for label, compose_doc in (
            ('inline_wrong_s3', {'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'wrong-s3'}}}}),
            ('inline_dollar_s3', {'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'wrong$$dollar'}}}}),
            ('inline_wrong_db_pw', {'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:wrongpw@postgres:5432/mega2'}}}}),
            ('inline_unescaped_db', {'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:$unescaped@postgres:5432/mega2'}}}}),
        ):
            with self.subTest(adopted_inline=label):
                dep, r, _ = make_proj(f'ad-{label}', adopted=True, complete=True)
                sm.atomic_write(r / 'deploy-local.compose.yml', json.dumps(compose_doc))
                assert_dry_refuses(dep, r, ('CREDENTIAL_CONFLICT', 'UNSUPPORTED_LEGACY_FORMAT'))

        dep_uns, r_uns, _ = make_proj('ad-unescaped-s3', adopted=True, complete=True, explicit_secrets={sm.PG: 'savedpg', sm.S3: 'saved$s3', sm.ACCESS: 'saved_ak'})
        sm.atomic_write(r_uns / 'deploy-local.compose.yml', json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'saved$s3'}}}}))
        assert_dry_refuses(dep_uns, r_uns, ('UNSUPPORTED_LEGACY_FORMAT',))

        dep_mix, r_mix, canon_mix = make_proj('ad-mixed', adopted=True, complete=True)
        canon_mix['rustfs']['environment'] = {'RUSTFS_SECRET_KEY': 'saved$$s3-1'}
        sm.atomic_write(r_mix / 'deploy-local.compose.yml', json.dumps({'services': canon_mix}))
        assert_dry_refuses(dep_mix, r_mix, ('CREDENTIAL_CONFLICT', 'LEGACY_AUTH_UNPROVEN', 'PROBE_FAILED'))

        # 2. Complete generation with gateway.json raw secret, env_file secret on adopted complete, or malformed JSON.
        dep_g1, r_g1, _ = make_proj('gw-raw', adopted=False, complete=True)
        sm.atomic_write(r_g1 / 'gateway.json', json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'saved$$s3-1'}}}}))
        assert_dry_refuses(dep_g1, r_g1, ('LEGACY_CREDENTIAL_MISSING', 'LEGACY_AUTH_UNPROVEN', 'PROBE_FAILED'))

        dep_g2, r_g2, _ = make_proj('gw-ef-adopted', adopted=True, complete=True, explicit_secrets={sm.PG: 'savedpg', sm.S3: 'saveds3', sm.ACCESS: 'savedak'})
        sm.atomic_write(r_g2 / 'gateway.json', json.dumps({'services': {'postgres': {'env_file': [{'path': str(r_g2 / 'postgres.env'), 'format': 'raw'}]}}}))
        assert_dry_refuses(dep_g2, r_g2, ('LEGACY_CREDENTIAL_MISSING', 'LEGACY_AUTH_UNPROVEN', 'PROBE_FAILED'))

        dep_g2_bad, r_g2_bad, _ = make_proj('gw-inline-mismatch-adopted', adopted=True, complete=True)
        sm.atomic_write(r_g2_bad / 'gateway.json', json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_SECRET_KEY': 'OTHER-s3'}}}}))
        assert_dry_refuses(dep_g2_bad, r_g2_bad, ('CREDENTIAL_CONFLICT',))

        dep_g3, r_g3, _ = make_proj('gw-bad', adopted=False, complete=True)
        sm.atomic_write(r_g3 / 'gateway.json', '{not-json')
        assert_dry_refuses(dep_g3, r_g3, ('UNSUPPORTED_LEGACY_FORMAT', 'LEGACY_AUTH_UNPROVEN', 'PROBE_FAILED'))

        # 3. env_file shapes: required:false, duplicate two env_files, foreign nginx env_file, broken env_file path, broken compose, marker-less zero canonical.
        dep_req, r_req, c_req = make_proj('ef-req-false', adopted=False, complete=True)
        c_req['postgres']['env_file'][0]['required'] = False
        sm.atomic_write(r_req / 'deploy-local.compose.yml', json.dumps({'services': c_req}))
        assert_dry_refuses(dep_req, r_req, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        dep_dup, r_dup, c_dup = make_proj('ef-two', adopted=False, complete=True)
        c_dup['postgres']['env_file'].append({'path': str(r_dup / 'postgres.env'), 'format': 'raw'})
        sm.atomic_write(r_dup / 'deploy-local.compose.yml', json.dumps({'services': c_dup}))
        assert_dry_refuses(dep_dup, r_dup, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        dep_ng, r_ng, c_ng = make_proj('ef-nginx', adopted=False, complete=True)
        sm.atomic_write(r_ng / 'alternate.env', 'EXTRA_KEY=1\n')
        c_ng['nginx'] = {'env_file': [{'path': str(r_ng / 'alternate.env'), 'format': 'raw'}]}
        sm.atomic_write(r_ng / 'deploy-local.compose.yml', json.dumps({'services': c_ng}))
        assert_dry_refuses(dep_ng, r_ng, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        dep_ng_out, r_ng_out, c_ng_out = make_proj('ef-nginx-outside', adopted=False, complete=True)
        c_ng_out['nginx'] = {'env_file': [{'path': str(r_ng_out.parent / 'outside.env'), 'format': 'raw'}]}
        sm.atomic_write(r_ng_out / 'deploy-local.compose.yml', json.dumps({'services': c_ng_out}))
        assert_dry_refuses(dep_ng_out, r_ng_out, ('UNSAFE_CREDENTIAL_FILE', 'PROBE_FAILED'))

        # Codex R22 P2-1: missing format or string env_file entry is NOT accepted as canonical offline.
        dep_mf, r_mf, c_mf = make_proj('missing-format', adopted=False, complete=False)
        del c_mf['postgres']['env_file'][0]['format']
        sm.atomic_write(r_mf / 'deploy-local.compose.yml', json.dumps({'services': c_mf}))
        assert_dry_refuses(dep_mf, r_mf, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        dep_se, r_se, c_se = make_proj('string-env-file', adopted=False, complete=False)
        c_se['postgres']['env_file'] = [str(r_se / 'postgres.env')]
        sm.atomic_write(r_se / 'deploy-local.compose.yml', json.dumps({'services': c_se}))
        assert_dry_refuses(dep_se, r_se, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        # Hardened _parse_compose_layers: stock templates pass, quoted service keys parse, flow-style and include reject.
        for tpl_name in (
            'linux-storage-only-compose.yml',
            'linux-megaui-compose.yml',
            'macos-orbstack-storage-only-compose.yml',
            'macos-orbstack-megaui-compose.yml',
        ):
            svcs, _ef, _ev = sm._parse_compose_layers((REPO_ROOT / tpl_name).read_text(encoding='utf-8'), allow_base_defaults=True)
            self.assertIn('postgres', svcs)
        q_svcs, _qef, _qev = sm._parse_compose_layers('services:\n  "mega2-migrator":\n    image: x\n')
        self.assertEqual(q_svcs, ['mega2-migrator'])
        for bad_yaml in (
            'services: {mega2: {image: x}}\n',
            'services:\n  mega2: {image: x}\n',
            'include:\n  - extra.yml\nservices:\n  mega2:\n    image: x\n',
        ):
            with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                sm._parse_compose_layers(bad_yaml)

        dep_bp, r_bp, c_bp = make_proj('ef-broken-path', adopted=False, complete=True)
        c_bp['postgres']['env_file'] = [{'path': str(r_bp.parent / 'outside.env'), 'format': 'raw'}]
        sm.atomic_write(r_bp / 'deploy-local.compose.yml', json.dumps({'services': c_bp}))
        assert_dry_refuses(dep_bp, r_bp, ('UNSAFE_CREDENTIAL_FILE', 'PROBE_FAILED'))

        dep_bc, r_bc, _ = make_proj('cmp-broken', adopted=False, complete=True)
        sm.atomic_write(r_bc / 'deploy-local.compose.yml', '{not-json')
        assert_dry_refuses(dep_bc, r_bc, ('UNSUPPORTED_LEGACY_FORMAT', 'PROBE_FAILED'))

        dep_mz, r_mz, _ = make_proj('markerless-zero', adopted=False, complete=False)
        sm.atomic_write(r_mz / 'deploy-local.compose.yml', json.dumps({'services': {'redis': {'image': 'redis:8'}}}))
        assert_dry_refuses(dep_mz, r_mz, ('PROBE_FAILED', 'LEGACY_AUTH_UNPROVEN'))

        # Codex R42 P1-2 & R50 P1-2: overlay missing a mandatory runtime service (e.g. postgres) must NOT
        # pass offline reuse regardless of whether complete marker is True or False (while optional rustfs-init
        # omission remains tolerated when complete=True).
        for marker_mode in ('markerless', 'complete_false', 'complete_true'):
            with self.subTest(missing_pg_marker=marker_mode):
                is_comp = (marker_mode == 'complete_true')
                dep_mpg, r_mpg, c_mpg = make_proj(f'missing-pg-service-{marker_mode}', adopted=False, complete=(marker_mode != 'markerless'))
                if marker_mode == 'complete_false':
                    gen_m = json.loads(sm.read_private(r_mpg / sm.GENERATION_FILE))
                    gen_m['complete'] = False
                    sm.atomic_write(r_mpg / sm.GENERATION_FILE, json.dumps(gen_m) + '\n')
                del c_mpg['postgres']
                sm.atomic_write(r_mpg / 'deploy-local.compose.yml', json.dumps({'services': c_mpg}))
                assert_dry_refuses(dep_mpg, r_mpg, ('LEGACY_AUTH_UNPROVEN', 'PROBE_FAILED'))
                before_mpg = {p.name: p.read_bytes() for p in r_mpg.iterdir()}
                mpg_model = self.temp_root / f'mpg-model-{marker_mode}.json'
                mpg_model.write_text(json.dumps({'services': {s: {'image': f'{s}:1'} for s in sm.CORE_SERVICES}}), encoding='utf-8')
                if is_comp:
                    with patch.object(sm, 'inspect_volumes', return_value=True), \
                            self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                        sm.preflight([str(r_mpg), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
                with patch.object(sm, 'inspect_volumes', return_value=True), \
                        patch.object(sm.subprocess, 'run', side_effect=FileNotFoundError('no docker')), \
                        self.assertRaisesRegex(sm.Refusal, '^(LEGACY_AUTH_UNPROVEN|PROBE_FAILED)$'):
                    sm.stage_candidate([
                        str(r_mpg), 'storage-only', 'postgres:5432', 'keep', '', '',
                        str(mpg_model), str(self.temp_root / f'mpg-cand-{marker_mode}.json'), str(self.temp_root / f'mpg-stg-{marker_mode}'),
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in r_mpg.iterdir()}, before_mpg)

        dep_opt_init, r_opt_init, c_opt_init = make_proj('missing-opt-init-complete', adopted=False, complete=True)
        del c_opt_init['rustfs-init']
        sm.atomic_write(r_opt_init / 'deploy-local.compose.yml', json.dumps({'services': c_opt_init}))
        self.assertTrue(sm.generation_complete(r_opt_init, 'storage-only'))

        # 4. Regenerate guards: symlinked deploy-local.compose.yml, partial canonical compose missing declared service,
        # and megaui regenerate given a storage-only model lacking web services.
        dep_sy, r_sy, _ = make_proj('rt-symlink', adopted=False, complete=True)
        sym_target = self.temp_root / 'rt-sym-target.yml'
        sym_target.write_text('{}\n', encoding='utf-8')
        os.symlink(str(sym_target), r_sy / 'deploy-local.compose.yml')
        with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
            sm.adopt(r_sy, None, mode='storage-only', empty=True, regenerate=True)

        dep_pd, r_pd, c_pd = make_proj('rt-partial-decl', adopted=False, complete=True)
        c_pd.pop('rustfs-init')
        sm.atomic_write(r_pd / 'deploy-local.compose.yml', json.dumps({'services': c_pd}))
        # Claude R22 P2-1 (kills rt_decl_model_none): adopt(regenerate=True, model=None) publishes without CREDENTIAL_CONFLICT
        # when partial canonical compose omits a non-present env service and model is None.
        old_pd_pw = sm.saved_values(r_pd)[sm.PG]
        sm.adopt(r_pd, None, mode='storage-only', empty=True, regenerate=True, model=None)
        self.assertNotEqual(sm.saved_values(r_pd)[sm.PG], old_pd_pw)
        full_so_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            }
        }
        sm.adopt(r_pd, None, mode='storage-only', empty=True, regenerate=True, model=full_so_model)
        self.assertEqual(set(json.loads((r_pd / 'deploy-local.compose.yml').read_text(encoding='utf-8'))['services']), set(sm.CORE_SERVICES))

        dep_sy_mu, r_sy_mu, _ = make_proj('rt-symlink-megaui', mode='megaui', adopted=False, complete=True)
        sym_mu_target = self.temp_root / 'rt-sym-mu-target.yml'
        sym_mu_target.write_text('{}\n', encoding='utf-8')
        os.symlink(str(sym_mu_target), r_sy_mu / 'deploy-local.compose.yml')
        full_mu_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'website-db-init': {'image': 'node:22'},
                'megaui-collab': {'image': 'node:22'},
                'megaui-next': {'image': 'node:22'},
            }
        }
        with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
            sm.adopt(r_sy_mu, None, mode='megaui', empty=True, regenerate=True, model=full_mu_model)

        dep_mu, r_mu, _ = make_proj('rt-megaui-noweb', mode='megaui', adopted=False, complete=True)
        sm.atomic_write(r_mu / 'deploy-local.compose.yml', json.dumps({'services': {'postgres': {'environment': {'POSTGRES_PASSWORD': 'old'}}}}))
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(r_mu, None, mode='megaui', empty=True, regenerate=True, model=full_so_model)

        # 5. Codex P1-1: Compose `extends` inheritance (JSON and YAML, marker-less and completed) is rejected
        # before classifying a generation as canonical or reusing saved values offline.
        for fmt in ('json', 'yaml'):
            for is_complete in (True, False):
                with self.subTest(extends_fmt=fmt, complete=is_complete):
                    dep_ext, r_ext, canon_ext = make_proj(f'ext-{fmt}-{is_complete}', adopted=False, complete=is_complete)
                    sm.atomic_write(
                        r_ext / 'defaults.yml',
                        json.dumps({'services': {'pgdefaults': {'environment': {'POSTGRES_PASSWORD': 'different'}}}}),
                    )
                    if fmt == 'json':
                        canon_ext['postgres']['extends'] = {'file': 'defaults.yml', 'service': 'pgdefaults'}
                        sm.atomic_write(r_ext / 'deploy-local.compose.yml', json.dumps({'services': canon_ext}))
                    else:
                        yaml_lines = ['services:']
                        for svc_n in sm.CORE_SERVICES:
                            yaml_lines.append(f'  {svc_n}:')
                            if svc_n == 'postgres':
                                yaml_lines.extend([
                                    '    extends:',
                                    '      file: defaults.yml',
                                    '      service: pgdefaults',
                                ])
                            yaml_lines.extend([
                                '    env_file:',
                                f'      - path: {r_ext / (svc_n + ".env")}',
                                '        format: raw',
                            ])
                        sm.atomic_write(r_ext / 'deploy-local.compose.yml', '\n'.join(yaml_lines) + '\n')
                    assert_dry_refuses(dep_ext, r_ext, ('UNSUPPORTED_LEGACY_FORMAT',))
                    with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                        sm.adopt(r_ext, None, mode='storage-only', action='keep')
                    with patch.object(sm, 'inspect_volumes', return_value=True), \
                            self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                        sm.preflight([str(r_ext), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
                    with patch.object(sm, 'inspect_volumes', return_value=False), \
                            self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                        sm.preflight([str(r_ext), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
                    before_ext_regen = {p.name: p.read_bytes() for p in r_ext.iterdir()}
                    with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                        sm.adopt(r_ext, None, mode='storage-only', empty=True, regenerate=True, model=full_so_model)
                    self.assertEqual({p.name: p.read_bytes() for p in r_ext.iterdir()}, before_ext_regen)

    def test_dl33_r27_incomplete_gen_legacy_key_and_markerless_megaui_test_account_guards(self):
        # Codex R26 P1-1: interrupted generation (.generation.json complete=False) with conflicting legacy key refuses CREDENTIAL_CONFLICT.
        inc_root = self.temp_root / 'r27-incomplete-legacy'
        inc_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(inc_root, mode='storage-only')
        inc_doc = json.loads(sm.read_private(inc_root / sm.GENERATION_FILE))
        inc_doc['complete'] = False
        sm.atomic_write(inc_root / sm.GENERATION_FILE, json.dumps(inc_doc) + '\n')
        sm.atomic_write(inc_root / 'rustfs-secret', 'conflicting-secret\n')
        self.assertFalse(sm.generation_complete(inc_root, 'storage-only'))
        with patch.object(sm, 'live_probe', side_effect=AssertionError('conflict must refuse before probe')), \
                patch.object(sm, 'inspect_volumes', return_value=True):
            for dry in (True, False):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.apply_local(inc_root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432', dry_run=dry)
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.preflight([str(inc_root), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
            inc_stg_model = self.temp_root / 'inc-stg-model.json'
            inc_stg_model.write_text(json.dumps({'services': {'postgres': {'image': 'pg'}, 'rustfs': {'image': 'r'}, 'rustfs-init': {'image': 'ri'}, 'mega2': {'image': 'm'}}}), encoding='utf-8')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.stage_candidate([str(inc_root), 'storage-only', 'postgres:5432', 'keep', '', '', str(inc_stg_model), str(self.temp_root / 'inc-stg.json'), str(self.temp_root / 'inc-stg-dir')])

        # Codex R26 P1-2: markerless complete megaui .env set + test-account.json refuses offline shortcut and runs legacy adoption/probe.
        ta_dep = self.temp_root / 'r27-ta-markerless'
        ta_root = ta_dep / 'secrets' / 'demo'
        ta_root.mkdir(parents=True, mode=0o700)
        ta_env = sm.ensure_project_secrets(ta_root, mode='megaui')
        (ta_root / sm.GENERATION_FILE).unlink()
        # Positive control: markerless complete megaui WITHOUT test-account.json or legacy keys reuses offline with 0 probe calls.
        self.assertTrue(sm.generation_complete(ta_root, 'megaui'))
        with patch.object(sm, 'live_probe', side_effect=AssertionError('must not probe without legacy evidence')):
            kept_no_ta = sm.apply_local(ta_root, {'deployment.mode': 'megaui'}, True, 'postgres:5432', dry_run=True)
        self.assertEqual(kept_no_ta['mega2']['MEGA_DATABASE__DB_URL'], ta_env['mega2']['MEGA_DATABASE__DB_URL'])

        # With test-account.json only (missing LEGACY sources): generation_complete=False, refuses LEGACY_CREDENTIAL_MISSING instead of offline reuse.
        sm.atomic_write(ta_root / 'test-account.json', json.dumps({
            'username': 'tester', 'email': 'tester@example.invalid', 'password': 'stale', 'http_token': 'stale',
        }))
        self.assertFalse(sm.generation_complete(ta_root, 'megaui'))
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
            sm.apply_local(ta_root, {'deployment.mode': 'megaui'}, True, 'postgres:5432', dry_run=True)

        # With complete matching LEGACY files + test-account.json: dry-run, app.cli_main preview, and stage_candidate call live_probe and refuse when probe returns False.
        ta_saved = sm.saved_values(ta_root)
        ta_key_map = {
            'rustfs-secret': ta_saved[sm.S3],
            'rustfs-access': ta_saved[sm.ACCESS],
            'postgres-password': ta_saved[sm.PG],
            'admin-token': ta_saved[sm.ADMIN],
            'auth-secret': ta_saved[sm.AUTH],
            'collab-token': ta_saved[sm.COLLAB],
            'mail-token': ta_saved[sm.MAIL],
        }
        for kname, kval in ta_key_map.items():
            sm.atomic_write(ta_root / kname, kval + '\n')
        ta_model = {
            'services': {
                'postgres': {'image': 'pg'},
                'rustfs': {'image': 'r'},
                'rustfs-init': {'image': 'ri'},
                'mega2': {'image': 'm'},
                'website-db-init': {'image': 'wdi'},
                'megaui-collab': {'image': 'mc'},
                'megaui-next': {'image': 'mn'},
            }
        }
        ta_model_file = self.temp_root / 'ta-model.json'
        ta_model_file.write_text(json.dumps(ta_model), encoding='utf-8')
        with patch.object(sm, 'live_probe', return_value=False) as probe:
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.apply_local(ta_root, {'deployment.mode': 'megaui'}, True, 'postgres:5432', dry_run=True)
            self.assertEqual(probe.call_count, 1)
            out_ta, err_ta = io.StringIO(), io.StringIO()
            rc_ta = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=megaui', '--set', 'deployment.project_name=demo'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(ta_dep)},
                stdout=out_ta, stderr=err_ta,
            )
            self.assertEqual(rc_ta, 2)
            self.assertEqual(json.loads(err_ta.getvalue())['error']['code'], 'LEGACY_AUTH_UNPROVEN')
            self.assertEqual(probe.call_count, 2)
            with patch.object(sm, 'inspect_volumes', return_value=True):
                with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                    sm.stage_candidate([
                        str(ta_root), 'megaui', 'postgres:5432', 'keep', '', '',
                        str(ta_model_file), str(self.temp_root / 'ta-staged.json'), str(self.temp_root / 'ta-stg-dir'),
                    ])
            self.assertEqual(probe.call_count, 3)

    def test_dl33_r28_cwd_hides_deployed_pgdata_ta_compose_fast_path_and_refusal_attrs(self):
        # 1. Codex R27 P1: same-named linux-storage-only-compose.yml in CWD (empty) must NOT hide retained PGDATA bind in deploy_dir.
        deploy_dir = self.temp_root / 'r28-deployed-pref'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_all = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        pgdata = self.temp_root / 'r28-saved-pgdata'
        pgdata.mkdir(mode=0o700)
        (pgdata / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        deployed_tpl = deploy_dir / 'linux-storage-only-compose.yml'
        deployed_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        cwd_dir = self.temp_root / 'r28-cwd'
        cwd_dir.mkdir(mode=0o700)
        cwd_tpl = cwd_dir / 'linux-storage-only-compose.yml'
        cwd_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

        deployed_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'bind', 'source': str(pgdata), 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
        }
        empty_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        def cwd_fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                f_arg = command[command.index('-f') + 1]
                if os.path.abspath(f_arg) == os.path.abspath(str(deployed_tpl)):
                    return json.dumps(deployed_model)
                return json.dumps(empty_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd_dir)
            with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                    patch.object(sm, 'quiet', side_effect=cwd_fake_quiet):
                # Test both no saved deploy-state.json AND saved deploy-state.json (killing prior_deployed_off),
                # and both without and with explicit --set compose.file={cwd_tpl} (Codex R28 P1).
                for use_saved in (False, True):
                    if use_saved:
                        saved_st = options_schema.load_state(
                            cli_values={
                                'deployment.deploy_dir': str(deploy_dir),
                                'deployment.project_name': 'demo',
                                'deployment.platform': 'linux',
                                'deployment.mode': 'storage-only',
                            },
                            environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                        )
                        options_schema.save_state(saved_st, deploy_dir / 'deploy-state.json', environ={})
                    for extra_cf in ([], ['--set', f'compose.file={cwd_tpl}']):
                        for dry in (True, False):
                            extra = ['--dry-run'] if dry else []
                            out, err = io.StringIO(), io.StringIO()
                            rc = app.cli_main(
                                ['--non-interactive', '--mode=storage-only', '--set', 'deployment.platform=linux',
                                 '--set', 'deployment.project_name=demo', *extra_cf, '--regenerate-secrets', *extra],
                                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                                stdout=out, stderr=err,
                            )
                            self.assertEqual(rc, 2)
                            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                                sm.cli([
                                    '--non-interactive', '--mode=storage-only', '-p', 'demo',
                                    '--set', 'deployment.platform=linux', *extra_cf, '--regenerate-secrets', *extra,
                                ])
                            self.assertEqual(
                                {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'},
                                before_all,
                            )
                # Codex R29 P1-1: prior megaui install (linux-megaui-compose.yml in deploy_dir with PGDATA bind, no deploy-state.json,
                # no deploy-local.compose.yml) regenerated in storage-only mode with empty CWD linux-storage-only-compose.yml
                # refuses ROTATION_REQUIRED (dry & live, both CLIs), and also refuses fail-closed when prior template is absent.
                mu_dep = self.temp_root / 'r30-mu-to-so-hide'
                mu_proj = mu_dep / 'secrets' / 'demo'
                mu_proj.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(mu_proj, mode='megaui')
                before_mu = {p.name: p.read_bytes() for p in mu_proj.iterdir() if p.name != 'install.lock'}
                mu_tpl = mu_dep / 'linux-megaui-compose.yml'
                mu_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                def mu_fake_quiet(command, payload=''):
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        f_arg = command[command.index('-f') + 1]
                        if os.path.abspath(f_arg) == os.path.abspath(str(mu_tpl)):
                            return json.dumps(deployed_model)
                        return json.dumps(empty_model)
                    if command[:3] == ['docker', 'ps', '-aq']:
                        return ''
                    if command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {command}')
                with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mu_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=mu_fake_quiet):
                    for mode_case in ('with_prior_tpl', 'missing_prior_tpl'):
                        if mode_case == 'missing_prior_tpl':
                            mu_tpl.unlink()
                        for extra_cf in ([], ['--set', f'compose.file={cwd_tpl}']):
                            if mode_case == 'with_prior_tpl' and extra_cf:
                                continue
                            for dry in (True, False):
                                extra = ['--dry-run'] if dry else []
                                out_m, err_m = io.StringIO(), io.StringIO()
                                rc_m = app.cli_main(
                                    ['--non-interactive', '--mode=storage-only', '--set', 'deployment.platform=linux',
                                     '--set', 'deployment.project_name=demo', *extra_cf, '--regenerate-secrets', *extra],
                                    environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mu_dep)},
                                    stdout=out_m, stderr=err_m,
                                )
                                self.assertEqual(rc_m, 2, (mode_case, extra_cf, dry))
                                self.assertEqual(json.loads(err_m.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                                    sm.cli([
                                        '--non-interactive', '--mode=storage-only', '-p', 'demo',
                                        '--set', 'deployment.platform=linux', *extra_cf, '--regenerate-secrets', *extra,
                                    ])
                                self.assertEqual(
                                    {p.name: p.read_bytes() for p in mu_proj.iterdir() if p.name != 'install.lock'},
                                    before_mu,
                                )

                # Codex R30 P1: prior unlabelled local named volume (`archive_pg`) in deploy_dir template must trigger ROTATION_REQUIRED (dry & live, both CLIs).
                arch_dep = self.temp_root / 'r31-archive-vol'
                arch_proj = arch_dep / 'secrets' / 'demo'
                arch_proj.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(arch_proj, mode='storage-only')
                before_arch = {p.name: p.read_bytes() for p in arch_proj.iterdir() if p.name != 'install.lock'}
                arch_tpl = arch_dep / 'linux-storage-only-compose.yml'
                arch_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                arch_deployed_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}]},
                        'mega2': empty_model['services']['mega2'],
                    },
                    'volumes': {'pg': {'name': 'archive_pg'}},
                }
                def arch_fake_quiet(command, payload=''):
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        f_arg = command[command.index('-f') + 1]
                        if os.path.abspath(f_arg) == os.path.abspath(str(arch_tpl)):
                            return json.dumps(arch_deployed_model)
                        return json.dumps(empty_model)
                    if command[:3] == ['docker', 'ps', '-aq']:
                        return ''
                    if command[:3] == ['docker', 'volume', 'ls']:
                        if any('label=' in str(tok) for tok in command):
                            return ''
                        return 'archive_pg\n'
                    raise AssertionError(f'unexpected quiet: {command}')
                with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(arch_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=arch_fake_quiet):
                    for dry in (True, False):
                        extra = ['--dry-run'] if dry else []
                        out_a, err_a = io.StringIO(), io.StringIO()
                        rc_a = app.cli_main(
                            ['--non-interactive', '--mode=storage-only', '--set', 'deployment.platform=linux',
                             '--set', 'deployment.project_name=demo', '--regenerate-secrets', *extra],
                            environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(arch_dep)},
                            stdout=out_a, stderr=err_a,
                        )
                        self.assertEqual(rc_a, 2, dry)
                        self.assertEqual(json.loads(err_a.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                            sm.cli([
                                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                                '--set', 'deployment.platform=linux', '--regenerate-secrets', *extra,
                            ])
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in arch_proj.iterdir() if p.name != 'install.lock'},
                            before_arch,
                        )

                # Claude R30 P2-1 & P2-2: cross-mode storage-only -> megaui (Cases A/F/B) and megaui -> storage-only with overlay (Cases G/H).
                cwd_mu_tpl = cwd_dir / 'linux-megaui-compose.yml'
                cwd_mu_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                empty_mu_model = {
                    'services': {
                        **empty_model['services'],
                        'megaui-next': {'image': 'genedna/megaui:latest'},
                        'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                        'website-db-init': {'image': 'genedna/megaui-db-init:latest'},
                    },
                    'volumes': {'pg_data': {}},
                }
                for case_name, tpl_name in (
                    ('case_a_so_linux', 'linux-storage-only-compose.yml'),
                    ('case_f_so_macos', 'macos-orbstack-storage-only-compose.yml'),
                    ('case_b_so_missing', None),
                ):
                    cm_dep = self.temp_root / f'r31-{case_name}'
                    cm_proj = cm_dep / 'secrets' / 'demo'
                    cm_proj.mkdir(parents=True, mode=0o700)
                    sm.ensure_project_secrets(cm_proj, mode='storage-only')
                    before_cm = {p.name: p.read_bytes() for p in cm_proj.iterdir() if p.name != 'install.lock'}
                    cm_tpl = (cm_dep / tpl_name) if tpl_name else None
                    if cm_tpl is not None:
                        cm_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                    def cm_fake_quiet(command, payload='', _tpl=cm_tpl):
                        if command[:2] == ['docker', 'compose'] and '--format' in command:
                            f_arg = command[command.index('-f') + 1]
                            if _tpl is not None and os.path.abspath(f_arg) == os.path.abspath(str(_tpl)):
                                return json.dumps(deployed_model)
                            return json.dumps(empty_mu_model)
                        if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                            return ''
                        raise AssertionError(f'unexpected quiet: {command}')
                    with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(cm_dep)}, clear=False), \
                            patch.object(sm, 'quiet', side_effect=cm_fake_quiet):
                        extra_cf_list = ([], ['--set', f'compose.file={cwd_mu_tpl}']) if tpl_name is None else ([],)
                        for extra_cf in extra_cf_list:
                            for dry in (True, False):
                                extra = ['--dry-run'] if dry else []
                                out_c, err_c = io.StringIO(), io.StringIO()
                                rc_c = app.cli_main(
                                    ['--non-interactive', '--mode=megaui', '--set', 'deployment.platform=linux',
                                     '--set', 'deployment.project_name=demo', *extra_cf, '--regenerate-secrets', *extra],
                                    environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(cm_dep)},
                                    stdout=out_c, stderr=err_c,
                                )
                                self.assertEqual(rc_c, 2, (case_name, extra_cf, dry))
                                self.assertEqual(json.loads(err_c.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                                    sm.cli([
                                        '--non-interactive', '--mode=megaui', '-p', 'demo',
                                        '--set', 'deployment.platform=linux', *extra_cf, '--regenerate-secrets', *extra,
                                    ])
                                self.assertEqual(
                                    {p.name: p.read_bytes() for p in cm_proj.iterdir() if p.name != 'install.lock'},
                                    before_cm,
                                )

                # Claude R31 P2-1 & R32 P2-1: L1 & L2 — each single legacy storage-only key file (no .env) infers prior_mode='storage-only' when upgrading to megaui.
                for kname, kval in (('rustfs-secret', 'lg-s3-secret'), ('rustfs-access', 'lg-s3-access'), ('postgres-password', 'lg-pg-pw')):
                    for l_case, l_tpl in (('L1_bind', 'linux-storage-only-compose.yml'), ('L2_missing', None)):
                        lg_dep = self.temp_root / f'r32-{kname}-{l_case}'
                        lg_proj = lg_dep / 'secrets' / 'demo'
                        lg_proj.mkdir(parents=True, mode=0o700)
                        sm.atomic_write(lg_proj / kname, kval + '\n')
                        before_lg = {p.name: p.read_bytes() for p in lg_proj.iterdir() if p.name != 'install.lock'}
                        lg_tpl_path = (lg_dep / l_tpl) if l_tpl else None
                        if lg_tpl_path is not None:
                            lg_tpl_path.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                        def lg_fake_quiet(command, payload='', _tpl=lg_tpl_path):
                            if command[:2] == ['docker', 'compose'] and '--format' in command:
                                f_arg = command[command.index('-f') + 1]
                                if _tpl is not None and os.path.abspath(f_arg) == os.path.abspath(str(_tpl)):
                                    return json.dumps(deployed_model)
                                return json.dumps(empty_mu_model)
                            if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                                return ''
                            raise AssertionError(f'unexpected quiet: {command}')
                        with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(lg_dep)}, clear=False), \
                                patch.object(sm, 'quiet', side_effect=lg_fake_quiet):
                            for dry in (True, False):
                                extra = ['--dry-run'] if dry else []
                                out_l, err_l = io.StringIO(), io.StringIO()
                                rc_l = app.cli_main(
                                    ['--non-interactive', '--mode=megaui', '--set', 'deployment.platform=linux',
                                     '--set', 'deployment.project_name=demo', '--regenerate-secrets', *extra],
                                    environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(lg_dep)},
                                    stdout=out_l, stderr=err_l,
                                )
                                self.assertEqual(rc_l, 2, (kname, l_case, dry))
                                self.assertEqual(json.loads(err_l.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                                    sm.cli([
                                        '--non-interactive', '--mode=megaui', '-p', 'demo',
                                        '--set', 'deployment.platform=linux', '--regenerate-secrets', *extra,
                                    ])
                                self.assertEqual(
                                    {p.name: p.read_bytes() for p in lg_proj.iterdir() if p.name != 'install.lock'},
                                    before_lg,
                                )

                # Claude R31 P2-2: storage-only -> megaui WITH write_model overlay (a: linux bind, b: macos bind, c: unlabelled archive_pg volume),
                # plus (d) legacy megaui-key-files-only -> storage-only (template bind & missing template).
                for ov_case, tpl_name, tpl_model, vol_out in (
                    ('so_ov_linux_bind', 'linux-storage-only-compose.yml', deployed_model, ''),
                    ('so_ov_macos_bind', 'macos-orbstack-storage-only-compose.yml', deployed_model, ''),
                    ('so_ov_archive_vol', 'linux-storage-only-compose.yml', arch_deployed_model, 'archive_pg\n'),
                ):
                    sov_dep = self.temp_root / f'r32-{ov_case}'
                    sov_proj = sov_dep / 'secrets' / 'demo'
                    sov_proj.mkdir(parents=True, mode=0o700)
                    sov_env = sm.ensure_project_secrets(sov_proj, mode='storage-only')
                    sm.write_model(sov_proj, json.loads(json.dumps(empty_model)), sov_env, {'deployment.mode': 'storage-only'})
                    before_sov = {p.name: p.read_bytes() for p in sov_proj.iterdir() if p.name != 'install.lock'}
                    sov_tpl = sov_dep / tpl_name
                    sov_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                    def sov_fake_quiet(command, payload='', _tpl=sov_tpl, _tmod=tpl_model, _vout=vol_out, _sp=sov_proj):
                        if command[:2] == ['docker', 'compose'] and '--format' in command:
                            f_arg = command[command.index('-f') + 1]
                            if os.path.abspath(f_arg) == os.path.abspath(str(_tpl)):
                                return json.dumps(_tmod)
                            if os.path.abspath(f_arg) == os.path.abspath(str(_sp / 'deploy-local.compose.yml')):
                                return json.dumps(empty_model)
                            return json.dumps(empty_mu_model)
                        if command[:3] == ['docker', 'ps', '-aq']:
                            return ''
                        if command[:3] == ['docker', 'volume', 'ls']:
                            return '' if any('label=' in str(tok) for tok in command) else _vout
                        raise AssertionError(f'unexpected quiet: {command}')
                    with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(sov_dep)}, clear=False), \
                            patch.object(sm, 'quiet', side_effect=sov_fake_quiet):
                        for dry in (True, False):
                            extra = ['--dry-run'] if dry else []
                            out_sv, err_sv = io.StringIO(), io.StringIO()
                            rc_sv = app.cli_main(
                                ['--non-interactive', '--mode=megaui', '--set', 'deployment.platform=linux',
                                 '--set', 'deployment.project_name=demo', '--regenerate-secrets', *extra],
                                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(sov_dep)},
                                stdout=out_sv, stderr=err_sv,
                            )
                            self.assertEqual(rc_sv, 2, (ov_case, dry))
                            self.assertEqual(json.loads(err_sv.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                            self.assertEqual(
                                {p.name: p.read_bytes() for p in sov_proj.iterdir() if p.name != 'install.lock'},
                                before_sov,
                            )

                for mu_lg_case, mu_lg_tpl in (('mu_lg_bind', 'linux-megaui-compose.yml'), ('mu_lg_missing', None)):
                    mlg_dep = self.temp_root / f'r32-{mu_lg_case}'
                    mlg_proj = mlg_dep / 'secrets' / 'demo'
                    mlg_proj.mkdir(parents=True, mode=0o700)
                    for kname, kval in (('admin-token', 'at'), ('auth-secret', 'as'), ('collab-token', 'ct'), ('mail-token', 'mt')):
                        sm.atomic_write(mlg_proj / kname, kval + '\n')
                    before_mlg = {p.name: p.read_bytes() for p in mlg_proj.iterdir() if p.name != 'install.lock'}
                    mlg_tpl_path = (mlg_dep / mu_lg_tpl) if mu_lg_tpl else None
                    if mlg_tpl_path is not None:
                        mlg_tpl_path.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                    def mlg_fake_quiet(command, payload='', _tpl=mlg_tpl_path):
                        if command[:2] == ['docker', 'compose'] and '--format' in command:
                            f_arg = command[command.index('-f') + 1]
                            if _tpl is not None and os.path.abspath(f_arg) == os.path.abspath(str(_tpl)):
                                return json.dumps(deployed_model)
                            return json.dumps(empty_model)
                        if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                            return ''
                        raise AssertionError(f'unexpected quiet: {command}')
                    with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mlg_dep)}, clear=False), \
                            patch.object(sm, 'quiet', side_effect=mlg_fake_quiet):
                        for dry in (True, False):
                            extra = ['--dry-run'] if dry else []
                            out_ml, err_ml = io.StringIO(), io.StringIO()
                            rc_ml = app.cli_main(
                                ['--non-interactive', '--mode=storage-only', '--set', 'deployment.platform=linux',
                                 '--set', 'deployment.project_name=demo', '--regenerate-secrets', *extra],
                                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(mlg_dep)},
                                stdout=out_ml, stderr=err_ml,
                            )
                            self.assertEqual(rc_ml, 2, (mu_lg_case, dry))
                            self.assertEqual(json.loads(err_ml.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                            self.assertEqual(
                                {p.name: p.read_bytes() for p in mlg_proj.iterdir() if p.name != 'install.lock'},
                                before_mlg,
                            )

                for case_name, with_tpl in (('case_g_overlay_bind', True), ('case_h_overlay_clean', False)):
                    ov_dep = self.temp_root / f'r31-{case_name}'
                    ov_proj = ov_dep / 'secrets' / 'demo'
                    ov_proj.mkdir(parents=True, mode=0o700)
                    ov_env = sm.ensure_project_secrets(ov_proj, mode='megaui')
                    sm.write_model(ov_proj, json.loads(json.dumps(empty_mu_model)), ov_env, {'deployment.mode': 'megaui'})
                    before_ov = {p.name: p.read_bytes() for p in ov_proj.iterdir() if p.name != 'install.lock'}
                    ov_tpl = ov_dep / 'linux-megaui-compose.yml'
                    if with_tpl:
                        ov_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                    def ov_fake_quiet(command, payload='', _tpl=ov_tpl, _has=with_tpl, _ov_proj=ov_proj):
                        if command[:2] == ['docker', 'compose'] and '--format' in command:
                            f_arg = command[command.index('-f') + 1]
                            if _has and os.path.abspath(f_arg) == os.path.abspath(str(_tpl)):
                                return json.dumps(deployed_model)
                            if os.path.abspath(f_arg) == os.path.abspath(str(_ov_proj / 'deploy-local.compose.yml')):
                                return json.dumps(empty_mu_model)
                            return json.dumps(empty_model)
                        if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                            return ''
                        raise AssertionError(f'unexpected quiet: {command}')
                    with patch.dict(os.environ, {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(ov_dep)}, clear=False), \
                            patch.object(sm, 'quiet', side_effect=ov_fake_quiet):
                        out_v, err_v = io.StringIO(), io.StringIO()
                        rc_v = app.cli_main(
                            ['--non-interactive', '--mode=storage-only', '--set', 'deployment.platform=linux',
                             '--set', 'deployment.project_name=demo', '--regenerate-secrets'],
                            environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(ov_dep)},
                            stdout=out_v, stderr=err_v,
                        )
                        if with_tpl:
                            self.assertEqual(rc_v, 2, (case_name, err_v.getvalue()))
                            self.assertEqual(json.loads(err_v.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                            self.assertEqual(
                                {p.name: p.read_bytes() for p in ov_proj.iterdir() if p.name != 'install.lock'},
                                before_ov,
                            )
                        else:
                            self.assertEqual(rc_v, 0, (case_name, err_v.getvalue()))
                            self.assertNotEqual((ov_proj / 'postgres.env').read_bytes(), before_ov['postgres.env'])
        finally:
            os.chdir(prev_cwd)

        # 2. Claude P1-1 & P2-1: canonical DL-07-era deploy-local.compose.yml + test-account.json uses offline fast path,
        # incomplete non-adopted .generation.json respects deploy-local.compose.yml presence, and storage-only ignores leftover test-account.json.
        dl07_dep = self.temp_root / 'r28-dl07-ta-fast'
        dl07_root = dl07_dep / 'secrets' / 'demo'
        dl07_root.mkdir(parents=True, mode=0o700)
        dl07_env = sm.ensure_project_secrets(dl07_root, mode='megaui')
        canonical_mu_doc = {'services': {
            svc: {'env_file': [{'path': str(dl07_root / f'{svc}.env'), 'format': 'raw', 'required': True}]}
            for svc in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)
        }}
        sm.atomic_write(dl07_root / 'deploy-local.compose.yml', json.dumps(canonical_mu_doc))
        sm.atomic_write(dl07_root / 'test-account.json', json.dumps({
            'username': 'tester', 'email': 'tester@mega2.local', 'has_password': True, 'has_token': True,
        }))
        (dl07_root / sm.GENERATION_FILE).unlink()
        with patch.object(sm, 'quiet', side_effect=AssertionError('offline fast path must make 0 docker calls')), \
                patch.object(sm, 'live_probe', side_effect=AssertionError('offline fast path must not call live_probe')):
            self.assertTrue(sm.generation_complete(dl07_root, 'megaui'))
            out_dl, err_dl = io.StringIO(), io.StringIO()
            rc_dl = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=megaui', '--set', 'deployment.project_name=demo'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dl07_dep)},
                stdout=out_dl, stderr=err_dl,
            )
            self.assertEqual(rc_dl, 0, err_dl.getvalue())
        mu_model_file = self.temp_root / 'r28-mu-model.json'
        mu_model_file.write_text(json.dumps({'services': {s: {'image': 'img:1'} for s in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)}}), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'live_probe', side_effect=AssertionError('stopped fast path must not call live_probe')):
            sm.stage_candidate([
                str(dl07_root), 'megaui', 'postgres:5432', 'keep', '', '',
                str(mu_model_file), str(self.temp_root / 'r28-dl07-staged.json'), str(self.temp_root / 'r28-dl07-stg-dir'),
            ])
        self.assertEqual(sm.read_env(dl07_root / 'megaui-next.env')['BETTER_AUTH_SECRET'], dl07_env['megaui-next']['BETTER_AUTH_SECRET'])

        # Incomplete non-adopted .generation.json + test-account.json: WITH deploy-local.compose.yml -> complete; WITHOUT -> False.
        inc_ta_root = self.temp_root / 'r28-inc-ta'
        inc_ta_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(inc_ta_root, mode='megaui')
        inc_ta_gen = json.loads(sm.read_private(inc_ta_root / sm.GENERATION_FILE))
        inc_ta_gen['complete'] = False
        sm.atomic_write(inc_ta_root / sm.GENERATION_FILE, json.dumps(inc_ta_gen) + '\n')
        sm.atomic_write(inc_ta_root / 'test-account.json', json.dumps({'username': 'tester', 'email': 't@x.invalid'}))
        sm.atomic_write(inc_ta_root / 'deploy-local.compose.yml', json.dumps({'services': {
            svc: {'env_file': [{'path': str(inc_ta_root / f'{svc}.env'), 'format': 'raw', 'required': True}]}
            for svc in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)
        }}))
        self.assertTrue(sm.generation_complete(inc_ta_root, 'megaui'))
        (inc_ta_root / 'deploy-local.compose.yml').unlink()
        self.assertFalse(sm.generation_complete(inc_ta_root, 'megaui'))

        # Storage-only + leftover test-account.json (markerless AND incomplete without deploy-local.compose.yml): still complete.
        so_ta_root = self.temp_root / 'r28-so-leftover-ta'
        so_ta_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(so_ta_root, mode='storage-only')
        sm.atomic_write(so_ta_root / 'test-account.json', json.dumps({'username': 'tester'}))
        so_ta_gen = json.loads(sm.read_private(so_ta_root / sm.GENERATION_FILE))
        so_ta_gen['complete'] = False
        sm.atomic_write(so_ta_root / sm.GENERATION_FILE, json.dumps(so_ta_gen) + '\n')
        self.assertTrue(sm.generation_complete(so_ta_root, 'storage-only'))
        (so_ta_root / sm.GENERATION_FILE).unlink()
        self.assertTrue(sm.generation_complete(so_ta_root, 'storage-only'))

        # Claude R28 P2-2: DL-07-era storage-only install with stale test-account.json (and no MegaUI env/token/service evidence)
        # upgrades cleanly to --mode=megaui (offline --dry-run, preflight keep, stage_candidate keep) both with canonical
        # storage-only deploy-local.compose.yml and without deploy-local.compose.yml.
        up_dep = self.temp_root / 'r29-so-ta-to-megaui'
        up_root = up_dep / 'secrets' / 'demo'
        up_root.mkdir(parents=True, mode=0o700)
        up_env = sm.ensure_project_secrets(up_root, mode='storage-only')
        sm.atomic_write(up_root / 'test-account.json', json.dumps({'username': 'tester', 'email': 't@x.invalid'}))
        sm.atomic_write(up_root / 'deploy-local.compose.yml', json.dumps({'services': {
            svc: {'env_file': [{'path': str(up_root / f'{svc}.env'), 'format': 'raw', 'required': True}]}
            for svc in sm.CORE_SERVICES
        }}))
        (up_root / sm.GENERATION_FILE).unlink()
        up_mu_model = self.temp_root / 'r29-up-mu-model.json'
        up_mu_model.write_text(json.dumps({'services': {s: {'image': 'img:1'} for s in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)}}), encoding='utf-8')
        # Case A: canonical storage-only deploy-local.compose.yml present -> generation_complete('megaui') True + offline dry-run 0.
        with patch.object(sm, 'quiet', side_effect=AssertionError('offline fast path must make 0 docker calls')), \
                patch.object(sm, 'live_probe', side_effect=AssertionError('must not call live_probe')):
            self.assertTrue(sm.generation_complete(up_root, 'megaui'))
            out_up, err_up = io.StringIO(), io.StringIO()
            rc_up = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=megaui', '--set', 'deployment.project_name=demo'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(up_dep)},
                stdout=out_up, stderr=err_up,
            )
            self.assertEqual(rc_up, 0, err_up.getvalue())
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'live_probe', side_effect=AssertionError('must not call live_probe')):
            sm.preflight([str(up_root), 'megaui', 'postgres:5432', 'keep', '', '', str(up_mu_model)])
            sm.stage_candidate([
                str(up_root), 'megaui', 'postgres:5432', 'keep', '', '',
                str(up_mu_model), str(self.temp_root / 'r29-up-staged-a.json'), str(self.temp_root / 'r29-up-stg-a'),
            ])
        self.assertEqual(sm.read_env(self.temp_root / 'r29-up-stg-a' / 'postgres.env')['POSTGRES_PASSWORD'], up_env['postgres']['POSTGRES_PASSWORD'])
        self.assertIn('BETTER_AUTH_SECRET', sm.read_env(self.temp_root / 'r29-up-stg-a' / 'megaui-next.env'))
        # Case B: without deploy-local.compose.yml, test-account.json remains gated as legacy MegaUI evidence (Codex R26 P1-2).
        (up_root / 'deploy-local.compose.yml').unlink()
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'live_probe', side_effect=AssertionError('must not call live_probe')):
            self.assertFalse(sm.generation_complete(up_root, 'megaui'))
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                sm.preflight([str(up_root), 'megaui', 'postgres:5432', 'keep', '', '', str(up_mu_model)])

        # 3. Claude P2-2: Refusal(code, message, key) and app._require_derived_secrets_dir forwarding.
        ref = sm.Refusal('X', 'msg', key='k')
        self.assertEqual(str(ref), 'X: msg')
        self.assertEqual(ref.message, 'msg')
        self.assertEqual(ref.key, 'k')
        with patch.object(sm, 'require_derived_secrets_dir', side_effect=sm.Refusal('ROTATION_PENDING', 'resume needed', key='deployment.resume_secrets_rotation')):
            with self.assertRaises(options_schema.ConfigError) as cfg_err:
                app._require_derived_secrets_dir({'values': {}})
            self.assertEqual(cfg_err.exception.code, 'ROTATION_PENDING')
            self.assertEqual(cfg_err.exception.message, 'resume needed')
            self.assertEqual(cfg_err.exception.key, 'deployment.resume_secrets_rotation')

    def test_dl33_r33_publish_cleanup_failure_still_restores_backups(self):
        root = self.temp_root / 'r33-cleanup-rb'
        root.mkdir(mode=0o700)
        orig_env = sm.ensure_project_secrets(root, mode='storage-only')
        orig_bytes = {svc: (root / f'{svc}.env').read_bytes() for svc in sm.CORE_SERVICES}
        new_env = {svc: dict(vals) for svc, vals in orig_env.items()}
        new_env['postgres']['POSTGRES_PASSWORD'] = 'new-pg-pass-1234'
        new_env['rustfs']['RUSTFS_SECRET_KEY'] = 'new-s3-sec-1234'
        new_env['rustfs-init']['RUSTFS_SECRET_KEY'] = 'new-s3-sec-1234'
        new_env['mega2']['MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY'] = 'new-s3-sec-1234'

        real_replace = os.replace
        real_unlink = Path.unlink
        rustfs_tmp = {'path': None}
        state = {'replace_failed': False, 'unlink_failed': False}

        def wrapped_replace(src, dst, *args, **kwargs):
            if Path(dst) == (root / 'rustfs.env') and not state['replace_failed']:
                state['replace_failed'] = True
                rustfs_tmp['path'] = Path(src)
                raise OSError('simulated replace failure on rustfs.env')
            return real_replace(src, dst, *args, **kwargs)

        def wrapped_unlink(path_obj, missing_ok=False):
            if rustfs_tmp['path'] is not None and path_obj == rustfs_tmp['path'] and not state['unlink_failed']:
                state['unlink_failed'] = True
                raise OSError('simulated staged temp unlink failure')
            return real_unlink(path_obj, missing_ok=missing_ok)

        with patch('deploy_local.py.secrets_mgr.os.replace', side_effect=wrapped_replace), \
                patch.object(Path, 'unlink', autospec=True, side_effect=wrapped_unlink):
            with self.assertRaisesRegex(sm.Refusal, '^ROLLBACK_FAILED$'):
                sm.publish(root, new_env)

        self.assertTrue(state['replace_failed'])
        self.assertTrue(state['unlink_failed'])
        for svc in ('postgres', 'rustfs', 'mega2'):
            self.assertEqual((root / f'{svc}.env').read_bytes(), orig_bytes[svc])
        self.assertEqual((root / 'rustfs-init.env').read_bytes(), orig_bytes['rustfs-init'])
        gen_doc = json.loads((root / sm.GENERATION_FILE).read_text(encoding='utf-8'))
        self.assertIs(gen_doc['complete'], False)
        self.assertIs(gen_doc['rollback_failed'], True)
        if rustfs_tmp['path'] is not None and rustfs_tmp['path'].exists():
            rustfs_tmp['path'].unlink(missing_ok=True)

    def test_dl33_r33_commit_model_tx_preserves_crlf_bytes_on_rollback(self):
        def to_crlf(path):
            raw = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
            self.assertIn(b'\r\n', raw)
            path.write_bytes(raw)
            os.chmod(path, 0o600)
            return raw

        # 1. _commit_model_tx: env files, .generation.json, deploy-local.compose.yml, and gateway.json all CRLF.
        root = self.temp_root / 'r33-crlf-rb-commit'
        root.mkdir(mode=0o700)
        orig_env = sm.ensure_project_secrets(root, mode='storage-only')
        compose_path = root / 'deploy-local.compose.yml'
        compose_path.write_bytes(b'{\n  "services": {\n    "postgres": {"image": "postgres:18.7-alpine3.24"}\n  }\n}\n')
        gw_path = root / 'gateway.json'
        gw_path.write_bytes(b'{\n  "services": {\n    "nginx": {"image": "nginx:alpine"}\n  }\n}\n')
        orig_commit_bytes = {
            name: to_crlf(root / name)
            for name in (*[f'{svc}.env' for svc in sm.CORE_SERVICES], sm.GENERATION_FILE, 'deploy-local.compose.yml', 'gateway.json')
        }
        new_env = {svc: dict(vals) for svc, vals in orig_env.items()}
        new_env['rustfs']['RUSTFS_SECRET_KEY'] = 'new-s3-sec-crlf'
        new_env['rustfs-init']['RUSTFS_SECRET_KEY'] = 'new-s3-sec-crlf'
        model = {'services': {svc: {'image': 'img:1'} for svc in sm.CORE_SERVICES}}
        values = {'deployment.mode': 'storage-only', 'deployment.project_name': root.name}
        with patch.object(sm, '_mark_generation_complete', side_effect=OSError('mark complete failed')):
            with self.assertRaisesRegex(OSError, 'mark complete failed'):
                sm._commit_model_tx(root, model, new_env, values, publish_all=True, check_project_label=False,
                                     gateway_text='{"services":{}}\n')
        for name, expected in orig_commit_bytes.items():
            self.assertEqual((root / name).read_bytes(), expected, f'_commit_model_tx CRLF mismatch on {name}')

        # 2. _publish_with_gateway_tx: env files, .generation.json, and gateway.json all CRLF.
        gw_root = self.temp_root / 'r33-crlf-rb-gw'
        gw_root.mkdir(mode=0o700)
        orig_gw_env = sm.ensure_project_secrets(gw_root, mode='storage-only')
        (gw_root / 'gateway.json').write_bytes(b'{\n  "services": {\n    "nginx": {"image": "nginx:alpine"}\n  }\n}\n')
        orig_gw_bytes = {
            name: to_crlf(gw_root / name)
            for name in (*[f'{svc}.env' for svc in sm.CORE_SERVICES], sm.GENERATION_FILE, 'gateway.json')
        }
        new_gw_env = {svc: dict(vals) for svc, vals in orig_gw_env.items()}
        new_gw_env['rustfs']['RUSTFS_SECRET_KEY'] = 'new-s3-gw-crlf'
        new_gw_env['rustfs-init']['RUSTFS_SECRET_KEY'] = 'new-s3-gw-crlf'
        with patch.object(sm, '_mark_generation_complete', side_effect=OSError('mark complete failed')):
            with self.assertRaisesRegex(OSError, 'mark complete failed'):
                sm._publish_with_gateway_tx(gw_root, new_gw_env, gateway_text='{"services":{}}\n')
        for name, expected in orig_gw_bytes.items():
            self.assertEqual((gw_root / name).read_bytes(), expected, f'_publish_with_gateway_tx CRLF mismatch on {name}')

        # 3. publish() and publish(retire=...): env files, retired env files, .generation.json, and gateway.json all CRLF.
        pub_root = self.temp_root / 'r33-crlf-rb-publish'
        pub_root.mkdir(mode=0o700)
        orig_pub_env = sm.ensure_project_secrets(pub_root, mode='megaui')
        (pub_root / 'gateway.json').write_bytes(b'{\n  "services": {\n    "nginx": {"image": "nginx:alpine"}\n  }\n}\n')
        all_pub_files = (*[f'{svc}.env' for svc in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)], sm.GENERATION_FILE, 'gateway.json')
        orig_pub_bytes = {name: to_crlf(pub_root / name) for name in all_pub_files}
        new_pub_env = {svc: dict(orig_pub_env[svc]) for svc in sm.CORE_SERVICES}
        new_pub_env['postgres']['POSTGRES_PASSWORD'] = 'new-pg-pub-crlf'
        real_atomic = sm.atomic_write

        def fail_done_gen(path, content):
            if Path(path) == pub_root / sm.GENERATION_FILE and isinstance(content, str) and '"complete": true' in content:
                raise OSError('simulated done marker failure')
            return real_atomic(path, content)

        with patch.object(sm, 'atomic_write', side_effect=fail_done_gen):
            with self.assertRaisesRegex(OSError, 'simulated done marker failure'):
                sm.publish(pub_root, new_pub_env, retire=sm.MEGAUI_SERVICES)
        for name, expected in orig_pub_bytes.items():
            self.assertEqual((pub_root / name).read_bytes(), expected, f'publish(retire=...) CRLF mismatch on {name}')

    def test_dl33_complete_storage_only_dry_run_refuses_rotation_without_docker(self):
        deploy_dir = self.temp_root / 'm18-complete-dry'
        sec_root = deploy_dir / 'secrets' / 'mega2'
        sec_root.mkdir(parents=True, mode=0o700)
        sm.private_root(sec_root, create=True)
        sm.ensure_project_secrets(sec_root, mode='storage-only')
        before_bytes = {p.name: p.read_bytes() for p in sec_root.iterdir()}

        pw_file = self.temp_root / 'other-db-pw.secret'
        pw_file.write_text('different-storage-only-password\n', encoding='utf-8')
        pw_file.chmod(0o600)

        env = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.temp_root),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke Docker on complete generation dry-run')) as mock_quiet:
            rc = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only', '--dry-run',
                    '--secret-file', f'database.password={pw_file}',
                ],
                environ=env, stdout=out, stderr=err,
            )
        self.assertEqual(rc, 2, err.getvalue())
        self.assertEqual(mock_quiet.call_count, 0)
        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in sec_root.iterdir()}, before_bytes)

    def test_dl33_regenerate_preserves_prior_image_and_volumes_or_fails_closed(self):
        # Codex R36 P1-1: regenerating over deploy-local.compose.yml preserves prior image and mounts
        # (including /etc/mega2/config.gateway.toml and top-level volumes), re-checks merged storage,
        # and refuses unrepresentable/conflicting mounts before writing.
        deploy_dir = self.temp_root / 'r36-p11-preserve'
        home_dir = self.temp_root / 'r36-p11-home'
        home_dir.mkdir(mode=0o700)
        proj_root = deploy_dir / 'secrets' / 'p11proj'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.private_root(proj_root, create=True)
        old_svcs = {
            'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'old_pg_inline'}},
            'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'old_ak', 'RUSTFS_SECRET_KEY': 'old_sk'}},
            'rustfs-init': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'old_ak', 'RUSTFS_SECRET_KEY': 'old_sk'}},
            'mega2': {
                'image': 'genedna/mega2:latest',
                'volumes': [
                    {'type': 'bind', 'source': '/tmp/demo-config.toml', 'target': '/etc/mega2/config.gateway.toml', 'read_only': True},
                    {'type': 'volume', 'source': 'custom_cfg_vol', 'target': '/etc/mega2/extra'},
                ],
                'environment': {
                    'MEGA_DATABASE__DB_URL': 'postgres://mega2:old_pg_inline@postgres:5432/mega2',
                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'old_ak',
                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'old_sk',
                },
            },
        }
        sm.atomic_write(
            proj_root / 'deploy-local.compose.yml',
            json.dumps({'services': old_svcs, 'volumes': {'pg_data': {}, 'custom_cfg_vol': {'labels': {'keep': 'yes'}}}}),
        )
        cand_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:1',
                    'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}],
                },
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'volumes': [],
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
            'volumes': {'pg_data': {}},
        }
        tpl = self.temp_root / 'r36-p11-tpl.yml'
        tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        bin_dir = self.temp_root / 'r36-p11-bin'
        bin_dir.mkdir(mode=0o700)
        install_authority_docker(bin_dir / 'docker')
        env = {'FAKE_COMPOSE_MODEL': json.dumps(cand_model), 'PATH': f"{bin_dir}:{os.environ['PATH']}", 'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}
        res = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=p11proj',
                '--set', f'compose.file={tpl}',
                '--regenerate-secrets',
            ],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        migrated_doc = json.loads((proj_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(migrated_doc['services']['mega2']['image'], 'genedna/mega2:latest')
        self.assertEqual(migrated_doc['services']['postgres']['image'], 'postgres:18.7-alpine3.24')
        self.assertIn(
            {'type': 'bind', 'source': '/tmp/demo-config.toml', 'target': '/etc/mega2/config.gateway.toml', 'read_only': True},
            migrated_doc['services']['mega2']['volumes'],
        )
        self.assertEqual(migrated_doc['volumes'].get('custom_cfg_vol'), {'labels': {'keep': 'yes'}})

        # Conflicting mount target between prior and candidate refuses CREDENTIAL_CONFLICT byte-for-byte.
        conf_root = self.temp_root / 'r36-p11-conflict'
        conf_root.mkdir(mode=0o700)
        sm.private_root(conf_root, create=True)
        sm.atomic_write(conf_root / 'deploy-local.compose.yml', json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'volumes': [{'type': 'bind', 'source': '/tmp/old.toml', 'target': '/etc/mega2/config.gateway.toml'}],
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@postgres:5432/mega2'},
                },
            }
        }))
        before_conf = {p.name: p.read_bytes() for p in conf_root.iterdir()}
        cand_conf = copy.deepcopy(cand_model)
        cand_conf['services']['mega2']['volumes'] = [
            {'type': 'bind', 'source': '/tmp/new.toml', 'target': '/etc/mega2/config.gateway.toml'},
        ]
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(conf_root, None, mode='storage-only', regenerate=True, empty=True, model=cand_conf)
        self.assertEqual({p.name: p.read_bytes() for p in conf_root.iterdir()}, before_conf)

        # Retained non-empty bind preserved from prior deploy-local.compose.yml triggers ROTATION_REQUIRED on merged model.
        ret_dir = self.temp_root / 'r36-p11-retained-data'
        ret_dir.mkdir(mode=0o700)
        (ret_dir / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        ret_root = self.temp_root / 'r36-p11-ret-proj'
        ret_root.mkdir(mode=0o700)
        sm.private_root(ret_root, create=True)
        sm.atomic_write(ret_root / 'deploy-local.compose.yml', json.dumps({
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(ret_dir), 'target': '/var/lib/postgresql'}],
                },
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@postgres:5432/mega2'}},
            }
        }))
        before_ret = {p.name: p.read_bytes() for p in ret_root.iterdir()}
        cand_no_pg_vol = copy.deepcopy(cand_model)
        cand_no_pg_vol['services']['postgres'].pop('volumes', None)
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.adopt(ret_root, None, mode='storage-only', regenerate=True, empty=True, model=cand_no_pg_vol)
        self.assertEqual({p.name: p.read_bytes() for p in ret_root.iterdir()}, before_ret)

        # Unpreserved YAML volumes block refuses UNSUPPORTED_LEGACY_FORMAT before writing.
        yaml_vol_root = self.temp_root / 'r36-p11-yaml-vol'
        yaml_vol_root.mkdir(mode=0o700)
        sm.private_root(yaml_vol_root, create=True)
        sm.atomic_write(
            yaml_vol_root / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    volumes:\n      - /tmp/a:/etc/mega2/config.gateway.toml\n'
            '    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old@postgres:5432/mega2"\n',
        )
        before_yv = {p.name: p.read_bytes() for p in yaml_vol_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.adopt(yaml_vol_root, None, mode='storage-only', regenerate=True, empty=True, model=cand_model)
        self.assertEqual({p.name: p.read_bytes() for p in yaml_vol_root.iterdir()}, before_yv)

    def test_dl33_regenerate_aligns_canonical_compose_postgres_port_atomically(self):
        # Codex R36 P1-2: canonical deploy-local.compose.yml with postgres published port + host-network mega2
        # updates published port atomically on --set ports.postgres=25433, preserves custom port when unset,
        # and refuses conflicting compose.file without --set ports.postgres before writes.
        deploy_dir = self.temp_root / 'r36-p12-deploy'
        home_dir = self.temp_root / 'r36-p12-home'
        home_dir.mkdir(mode=0o700)
        proj_root = deploy_dir / 'secrets' / 'lxcanon'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only', address='127.0.0.1:15433')
        canon_svcs = {
            svc: {'image': f'{svc}:1', 'env_file': [{'path': str(proj_root / f'{svc}.env'), 'format': 'raw', 'required': True}]}
            for svc in sm.CORE_SERVICES
        }
        canon_svcs['postgres']['ports'] = [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'}]
        canon_svcs['postgres']['volumes'] = [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]
        canon_svcs['mega2']['network_mode'] = 'host'
        sm.atomic_write(proj_root / 'deploy-local.compose.yml', json.dumps({'services': canon_svcs, 'volumes': {'pg_data': {}}}))

        tpl = self.temp_root / 'r36-p12-tpl.yml'
        tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        tpl_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'}],
                    'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}],
                },
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
            },
            'volumes': {'pg_data': {}},
        }
        bin_dir = self.temp_root / 'r36-p12-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            '  f_arg=""; prev=""\n'
            '  for arg in "$@"; do\n'
            '    if [[ "$prev" == "-f" ]]; then f_arg="$arg"; fi\n'
            '    prev="$arg"\n'
            '  done\n'
            '  if [[ "$f_arg" == */deploy-local.compose.yml && -f "$f_arg" ]]; then\n'
            '    cat "$f_arg"\n'
            '  else\n'
            f"    printf '%s\\n' '{json.dumps(tpl_model)}'\n"
            '  fi\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env = {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}
        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
            out_a, err_a = io.StringIO(), io.StringIO()
            rc_a = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=lxcanon',
                    '--set', 'deployment.platform=linux',
                    '--set', 'ports.postgres=25433',
                    '--set', f'compose.file={tpl}',
                    '--regenerate-secrets',
                ],
                environ=env, stdout=out_a, stderr=err_a,
            )
        self.assertEqual(rc_a, 0, err_a.getvalue())
        self.assertEqual(sm.urlsplit(sm.read_env(proj_root / 'mega2.env')['MEGA_DATABASE__DB_URL']).port, 25433)
        disk_compose = json.loads((proj_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(sm._extract_postgres_published_ports(disk_compose), [('127.0.0.1', 25433)])

        # Reverse direction: custom port 35433 in canonical deploy-local.compose.yml with default template (15433)
        # preserves 35433 across both compose and mega2.env when ports.postgres and compose.file are unset.
        proj_rev = deploy_dir / 'secrets' / 'lxrev'
        proj_rev.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_rev, mode='storage-only', address='127.0.0.1:35433')
        rev_svcs = {
            svc: {'image': f'{svc}:1', 'env_file': [{'path': str(proj_rev / f'{svc}.env'), 'format': 'raw', 'required': True}]}
            for svc in sm.CORE_SERVICES
        }
        rev_svcs['postgres']['ports'] = [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'published': '35433', 'target': 5432, 'protocol': 'tcp'}]
        rev_svcs['postgres']['volumes'] = [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]
        rev_svcs['mega2']['network_mode'] = 'host'
        sm.atomic_write(proj_rev / 'deploy-local.compose.yml', json.dumps({'services': rev_svcs, 'volumes': {'pg_data': {}}}))
        (deploy_dir / 'linux-storage-only-compose.yml').write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
            out_r, err_r = io.StringIO(), io.StringIO()
            rc_r = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=lxrev',
                    '--set', 'deployment.platform=linux',
                    '--regenerate-secrets',
                ],
                environ=env, stdout=out_r, stderr=err_r,
            )
        self.assertEqual(rc_r, 0, err_r.getvalue())
        self.assertEqual(sm.urlsplit(sm.read_env(proj_rev / 'mega2.env')['MEGA_DATABASE__DB_URL']).port, 35433)
        disk_rev = json.loads((proj_rev / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(sm._extract_postgres_published_ports(disk_rev), [('127.0.0.1', 35433)])

        # Explicit conflicting compose.file (15433) vs existing compose (35433) without --set ports.postgres fails closed.
        before_rev = {p.name: p.read_bytes() for p in proj_rev.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
            out_c, err_c = io.StringIO(), io.StringIO()
            rc_c = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.project_name=lxrev',
                    '--set', 'deployment.platform=linux',
                    '--set', f'compose.file={tpl}',
                    '--regenerate-secrets',
                ],
                environ=env, stdout=out_c, stderr=err_c,
            )
        self.assertEqual(rc_c, 2)
        self.assertEqual(json.loads(err_c.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')
        self.assertEqual({p.name: p.read_bytes() for p in proj_rev.iterdir() if p.name != 'install.lock'}, before_rev)

    def test_dl33_storage_only_regeneration_retires_and_rolls_back_website_next_alias(self):
        # Codex R36 P2-1: website-next.env legacy alias is retired atomically on storage-only regeneration
        # and restored on commit rollback.
        deploy_dir = self.temp_root / 'r36-p21-alias'
        proj_root = deploy_dir / 'secrets' / 'aliasproj'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        (proj_root / 'megaui-next.env').rename(proj_root / 'website-next.env')
        custom_compose = self.temp_root / 'r36-p21-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        (deploy_dir / 'linux-megaui-compose.yml').write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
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

        # Rollback failure preserves website-next.env byte-for-byte.
        before_alias = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        orig_atomic = sm.atomic_write

        def fail_done_gen(path, content):
            if Path(path) == proj_root / sm.GENERATION_FILE and isinstance(content, str) and '"complete": true' in content:
                raise OSError('simulated marker failure')
            return orig_atomic(path, content)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'atomic_write', side_effect=fail_done_gen):
            with self.assertRaisesRegex(OSError, 'simulated marker failure'):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'aliasproj',
                    '--set', f'compose.file={custom_compose}',
                    '--regenerate-secrets',
                ])
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before_alias)
        self.assertTrue((proj_root / 'website-next.env').is_file())

        # Successful storage-only regeneration retires website-next.env and all MegaUI service envs.
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'aliasproj',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        for obsolete in (*sm.MEGAUI_SERVICES, *sm.RETIRED_MEGAUI_ALIASES):
            self.assertFalse((proj_root / f'{obsolete}.env').exists())
        self.assertTrue(sm.generation_complete(proj_root, 'storage-only'))

    def test_dl33_cross_mode_regenerate_realistic_layouts_bidirectional(self):
        # Claude P1-1: realistic cross-mode --regenerate-secrets works in both directions
        # (storage-only -> megaui and megaui -> storage-only) without false template conflicts
        # or leaking mode-default x-mega-gateway / service env keys, while preserving genuine user overrides.
        from deploy_local.py import config_loader

        def _base_services():
            return {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'}],
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                    'environment': {'POSTGRES_USER': 'mega2', 'POSTGRES_PASSWORD': 'mega2_local_password', 'POSTGRES_DB': 'mega2'},
                },
                'redis': {
                    'image': 'redis:8.10.1-alpine3.23',
                    'volumes': [{'type': 'volume', 'source': 'mega2-redis', 'target': '/data'}],
                },
                'rustfs': {
                    'image': 'rustfs/rustfs:1.0.7',
                    'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}],
                    'environment': {'RUSTFS_ACCESS_KEY': 'rustfs', 'RUSTFS_SECRET_KEY': 'rustfs_secret'},
                },
                'rustfs-init': {
                    'image': 'rustfs/rc:v0.1.38',
                    'entrypoint': [
                        '/bin/sh', '-c',
                        '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && '
                        '/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity',
                    ],
                },
            }

        def _storage_model():
            svcs = _base_services()
            svcs['mega2'] = {
                'image': 'genedna/mega2:latest',
                'network_mode': 'host',
                'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}],
                'environment': {
                    'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                    'MEGA_MONOREPO__PUSH_POLICY': 'trunk',
                    'MEGA_GIT__PUSH_AUTH': 'none',
                    'MEGA_LOG__PRINT_STD': 'true',
                },
            }
            return {
                'x-mega-gateway': {'image': 'nginx:stable-alpine', 'ports': {'git': 9443, 'objects': 10443, 'ssh': 2222}},
                'services': svcs,
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }

        def _megaui_model():
            svcs = _base_services()
            svcs['mega2'] = {
                'image': 'genedna/mega2:latest',
                'network_mode': 'host',
                'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}],
                'environment': {
                    'MEGA_CONFIG': '/etc/mega2/config-review.toml',
                    'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                    'MEGA_MONOREPO__PUSH_POLICY': 'review',
                    'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN': '',
                    'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://127.0.0.1:7001',
                    'MEGA_OAUTH__ALLOWED_CORS_ORIGINS': 'http://localhost:7001,http://127.0.0.1:7001',
                    'MEGA_LOG__PRINT_STD': 'true',
                },
            }
            svcs['website-db-init'] = {
                'image': 'genedna/megaui-db-init:latest',
                'network_mode': 'host',
                'environment': {
                    'DATABASE_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/megaui',
                    'DATABASE_ADMIN_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/postgres',
                },
            }
            svcs['megaui-collab'] = {
                'image': 'genedna/megaui-collab:latest',
                'network_mode': 'host',
                'environment': {'MEGA_COLLAB_INTERNAL_TOKEN': 'mega2-local-collab-token'},
            }
            svcs['megaui-next'] = {
                'image': 'genedna/megaui:latest',
                'network_mode': 'host',
                'environment': {
                    'DATABASE_URL': 'postgresql://mega2:mega2_local_password@127.0.0.1:15433/megaui',
                    'BETTER_AUTH_SECRET': 'mega2-local-website-auth-secret',
                    'MEGA2_INTERNAL_MAIL_BEARER': 'mega2-local-website-mail-bearer',
                    'EMAIL_PROVIDER': 'test',
                },
            }
            return {
                'x-mega-gateway': {'image': 'nginx:stable-alpine', 'ports': {'web': 8443, 'git': 9443, 'objects': 10443, 'ssh': 2222}},
                'services': svcs,
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }

        storage_model = _storage_model()
        megaui_model = _megaui_model()

        deploy_dir = self.temp_root / 'xmode-deploy'
        home_dir = self.temp_root / 'xmode-home'
        deploy_dir.mkdir(mode=0o700)
        home_dir.mkdir(mode=0o700)
        (deploy_dir / 'linux-storage-only-compose.yml').write_text(json.dumps(storage_model), encoding='utf-8')
        (deploy_dir / 'linux-megaui-compose.yml').write_text(json.dumps(megaui_model), encoding='utf-8')
        bin_dir = self.temp_root / 'xmode-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            '  f_arg=""; prev=""\n'
            '  for arg in "$@"; do\n'
            '    if [[ "$prev" == "-f" ]]; then f_arg="$arg"; fi\n'
            '    prev="$arg"\n'
            '  done\n'
            '  case "$f_arg" in\n'
            f"    *storage-only-compose.yml) printf '%s\\n' '{json.dumps(storage_model)}' ;;\n"
            f"    *megaui-compose.yml) printf '%s\\n' '{json.dumps(megaui_model)}' ;;\n"
            '    *) cat "$f_arg" ;;\n'
            '  esac\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env = {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}

        # Direction 1: storage-only -> megaui (with deploy-state.json + user override + postgres port realignment).
        proj_so = deploy_dir / 'secrets' / 'xmodeso'
        proj_so.mkdir(parents=True, mode=0o700)
        so_env = sm.ensure_project_secrets(proj_so, mode='storage-only', address='127.0.0.1:15433')
        so_custom = copy.deepcopy(storage_model)
        so_custom['services']['mega2']['environment']['MEGA_USER_CUSTOM'] = 'keep-me'
        sm.write_model(proj_so, so_custom, so_env, {'deployment.mode': 'storage-only', 'deployment.project_name': 'xmodeso'})
        so_state = options_schema.load_state(
            environ=env,
            cli_values={'deployment.project_name': 'xmodeso', 'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'deployment.deploy_dir': str(deploy_dir)},
        )
        config_loader.save_explicit_state(so_state, deploy_dir / 'deploy-state.json', environ=env)

        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
            out1, err1 = io.StringIO(), io.StringIO()
            rc1 = app.cli_main(
                [
                    '--non-interactive', '--mode=megaui',
                    '--set', 'deployment.platform=linux',
                    '--set', 'deployment.project_name=xmodeso',
                    '--set', 'ports.postgres=25432',
                    '--regenerate-secrets',
                ],
                environ=env, stdout=out1, stderr=err1,
            )
        self.assertEqual(rc1, 0, err1.getvalue())
        doc1 = json.loads((proj_so / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(doc1['x-mega-gateway']['ports'].get('web'), 8443)
        mega2_env1 = doc1['services']['mega2']['environment']
        self.assertEqual(mega2_env1.get('MEGA_MONOREPO__PUSH_POLICY'), 'review')
        self.assertEqual(mega2_env1.get('MEGA_CONFIG'), '/etc/mega2/config-review.toml')
        self.assertEqual(mega2_env1.get('MEGA_OAUTH__WEBSITE_API_BASE_URL'), 'http://127.0.0.1:7001')
        self.assertEqual(mega2_env1.get('MEGA_USER_CUSTOM'), 'keep-me')
        self.assertNotIn('MEGA_GIT__PUSH_AUTH', mega2_env1)
        self.assertEqual(sm._extract_postgres_published_ports(doc1), [('127.0.0.1', 25432)])
        self.assertEqual(sm.urlsplit(sm.read_env(proj_so / 'mega2.env')['MEGA_DATABASE__DB_URL']).port, 25432)
        self.assertTrue(sm.generation_complete(proj_so, 'megaui'))

        # Direction 2: megaui -> storage-only (with matching deploy-state.json, plus dry-run check).
        deploy_dir2 = self.temp_root / 'xmode-deploy2'
        deploy_dir2.mkdir(mode=0o700)
        (deploy_dir2 / 'linux-storage-only-compose.yml').write_text(json.dumps(storage_model), encoding='utf-8')
        (deploy_dir2 / 'linux-megaui-compose.yml').write_text(json.dumps(megaui_model), encoding='utf-8')
        env2 = dict(env, MEGA2_DEPLOY_DIR=str(deploy_dir2))
        proj_mu = deploy_dir2 / 'secrets' / 'xmodemu'
        proj_mu.mkdir(parents=True, mode=0o700)
        mu_env = sm.ensure_project_secrets(proj_mu, mode='megaui', address='127.0.0.1:15433')
        mu_custom = copy.deepcopy(megaui_model)
        mu_custom['services']['mega2']['environment']['MEGA_USER_CUSTOM'] = 'keep-me-mu'
        sm.write_model(proj_mu, mu_custom, mu_env, {'deployment.mode': 'megaui', 'deployment.project_name': 'xmodemu'})
        mu_state = options_schema.load_state(
            environ=env2,
            cli_values={'deployment.project_name': 'xmodemu', 'deployment.mode': 'megaui', 'deployment.platform': 'linux', 'deployment.deploy_dir': str(deploy_dir2)},
        )
        config_loader.save_explicit_state(mu_state, deploy_dir2 / 'deploy-state.json', environ=env2)

        before_dry = {p.name: p.read_bytes() for p in proj_mu.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'PATH': env2['PATH']}, clear=False):
            out_dry, err_dry = io.StringIO(), io.StringIO()
            rc_dry = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.platform=linux',
                    '--set', 'deployment.project_name=xmodemu',
                    '--regenerate-secrets', '--dry-run',
                ],
                environ=env2, stdout=out_dry, stderr=err_dry,
            )
        self.assertEqual(rc_dry, 0, err_dry.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in proj_mu.iterdir() if p.name != 'install.lock'}, before_dry)

        with patch.dict(os.environ, {'PATH': env2['PATH']}, clear=False):
            out2, err2 = io.StringIO(), io.StringIO()
            rc2 = app.cli_main(
                [
                    '--non-interactive', '--mode=storage-only',
                    '--set', 'deployment.platform=linux',
                    '--set', 'deployment.project_name=xmodemu',
                    '--regenerate-secrets',
                ],
                environ=env2, stdout=out2, stderr=err2,
            )
        self.assertEqual(rc2, 0, err2.getvalue())
        doc2 = json.loads((proj_mu / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertNotIn('web', doc2['x-mega-gateway']['ports'])
        mega2_env2 = doc2['services']['mega2']['environment']
        self.assertEqual(mega2_env2.get('MEGA_MONOREPO__PUSH_POLICY'), 'trunk')
        self.assertEqual(mega2_env2.get('MEGA_GIT__PUSH_AUTH'), 'none')
        self.assertEqual(mega2_env2.get('MEGA_USER_CUSTOM'), 'keep-me-mu')
        for leaked in ('MEGA_CONFIG', 'MEGA_OAUTH__WEBSITE_API_BASE_URL', 'MEGA_OAUTH__ALLOWED_CORS_ORIGINS'):
            self.assertNotIn(leaked, mega2_env2)
        for obsolete in (*sm.MEGAUI_SERVICES, *sm.RETIRED_MEGAUI_ALIASES):
            self.assertFalse((proj_mu / f'{obsolete}.env').exists())
        self.assertTrue(sm.generation_complete(proj_mu, 'storage-only'))
        # Subsequent keep succeeds cleanly.
        kept = sm.adopt(proj_mu, None, mode='storage-only', action='keep', address='127.0.0.1:15433')
        self.assertEqual(set(kept), set(sm.CORE_SERVICES))

        # Direct adopt() with prior_model also protects against leaking macOS S3 endpoint differences and
        # still refuses genuine conflicting user overrides (CREDENTIAL_CONFLICT).
        mac_so = copy.deepcopy(storage_model)
        mac_so['services']['postgres'].pop('ports', None)
        mac_so['services']['mega2'].pop('network_mode', None)
        mac_so['services']['mega2']['environment']['MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL'] = 'http://mega2-rustfs.orb.local:9000'
        mac_mu = copy.deepcopy(megaui_model)
        mac_mu['services']['postgres'].pop('ports', None)
        for svc_n in ('mega2', 'website-db-init', 'megaui-collab', 'megaui-next'):
            mac_mu['services'][svc_n].pop('network_mode', None)
        mac_mu['services']['mega2']['environment']['MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL'] = 'http://rustfs:9000'
        mac_mu['services']['mega2']['environment']['MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL'] = 'http://mega2-rustfs.orb.local:9000'
        proj_mac = self.temp_root / 'xmode-mac'
        proj_mac.mkdir(mode=0o700)
        sm.private_root(proj_mac, create=True)
        mac_so_bad = copy.deepcopy(mac_so)
        mac_so_bad['services']['mega2']['environment']['MEGA_LOG__PRINT_STD'] = 'false'
        sm.atomic_write(proj_mac / 'deploy-local.compose.yml', json.dumps(mac_so_bad))
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(proj_mac, None, mode='megaui', regenerate=True, empty=True, model=mac_mu, prior_model=mac_so)

        # Without the conflicting user edit, macOS cross-mode direct adopt succeeds with zero endpoint leakage.
        sm.atomic_write(proj_mac / 'deploy-local.compose.yml', json.dumps(mac_so))
        sm.adopt(proj_mac, None, mode='megaui', regenerate=True, empty=True, model=mac_mu, prior_model=mac_so)
        doc_mac = json.loads((proj_mac / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(doc_mac['services']['mega2']['environment']['MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL'], 'http://rustfs:9000')
        self.assertNotIn('MEGA_GIT__PUSH_AUTH', doc_mac['services']['mega2']['environment'])

    def test_dl33_standalone_vs_app_argument_error_codes(self):
        # Codex P2: standalone secrets_mgr.py refuses unsupported --unset / wipe with UNKNOWN_ARGUMENT (exit 2),
        # whereas top-level app.py refuses them with CONFLICTING_ARGUMENT (exit 2).
        deploy_dir = self.temp_root / 'argcodes-deploy'
        home_dir = self.temp_root / 'argcodes-home'
        deploy_dir.mkdir(mode=0o700)
        home_dir.mkdir(mode=0o700)
        env = {'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}
        with patch.dict(os.environ, env, clear=False):
            for bad_args in (
                ['--regenerate-secrets', '--unset', 'deployment.regenerate_secrets'],
                ['wipe', '--regenerate-secrets'],
            ):
                with patch('sys.stderr', new_callable=io.StringIO) as sm_err:
                    rc_sm = sm.main(bad_args)
                self.assertEqual(rc_sm, 2)
                self.assertEqual(json.loads(sm_err.getvalue())['error']['code'], 'UNKNOWN_ARGUMENT')

            for app_args in (
                ['--non-interactive', '--regenerate-secrets', '--unset', 'deployment.regenerate_secrets'],
                ['wipe', '--regenerate-secrets'],
            ):
                out_a, err_a = io.StringIO(), io.StringIO()
                rc_a = app.cli_main(app_args, environ=env, stdout=out_a, stderr=err_a)
                self.assertEqual(rc_a, 2)
                self.assertEqual(json.loads(err_a.getvalue())['error']['code'], 'CONFLICTING_ARGUMENT')
        self.assertFalse((deploy_dir / 'secrets').exists())

    def test_dl33_non_interactive_legacy_only_project_selection_and_ambiguity(self):
        deploy_dir = self.temp_root / 'legacy-only-deploy'
        home_dir = self.temp_root / 'legacy-only-home'
        home_dir.mkdir(mode=0o700)
        legacy_root = deploy_dir / 'secrets' / 'mega2-linux'
        legacy_root.mkdir(parents=True, mode=0o700)
        sm.atomic_write(
            legacy_root / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
        )
        sm.atomic_write(
            legacy_root / 'gateway.json',
            json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'old-s3'}}}}),
        )
        sm.atomic_write(legacy_root / 'rustfs-secret', 'old-s3\n')
        sm.atomic_write(legacy_root / 'test-account.json', json.dumps({'password': 'private-test'}))

        empty_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        })
        custom_compose = self.temp_root / 'legacy-empty-compose.yml'
        custom_compose.write_text('name: mega2-linux\nservices:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        bin_dir = self.temp_root / 'legacy-only-bin'
        bin_dir.mkdir(mode=0o700)
        vol_flag = bin_dir / 'has-volume'
        vol_flag.write_text('1', encoding='utf-8')
        install_authority_docker(bin_dir / 'docker')
        env_clean = {
            'FAKE_COMPOSE_MODEL': empty_model,
            'FAKE_VOLUME_PROJECT': 'mega2-linux',
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }

        before_legacy = {p.name: p.read_bytes() for p in legacy_root.iterdir()}
        dry_proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--dry-run'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(dry_proc.returncode, 2)
        self.assertEqual(json.loads(dry_proc.stderr)['error']['code'], 'LEGACY_AUTH_UNPROVEN')
        self.assertFalse((deploy_dir / 'secrets' / 'mega2').exists())
        self.assertEqual({p.name: p.read_bytes() for p in legacy_root.iterdir()}, before_legacy)

        # Retained legacy volume refuses ROTATION_REQUIRED without touching mega2.
        regen_ret = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(regen_ret.returncode, 2)
        self.assertEqual(json.loads(regen_ret.stderr)['error']['code'], 'ROTATION_REQUIRED')
        self.assertFalse((deploy_dir / 'secrets' / 'mega2').exists())
        self.assertEqual({p.name: p.read_bytes() for p in legacy_root.iterdir() if p.name != 'install.lock'}, before_legacy)

        # Disposable storage regenerates under mega2-linux, leaving secrets/mega2 absent.
        vol_flag.unlink()
        regen_ok = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(regen_ok.returncode, 0, regen_ok.stderr)
        self.assertFalse((deploy_dir / 'secrets' / 'mega2').exists())
        self.assertTrue(sm.generation_complete(legacy_root, 'storage-only'))
        self.assertEqual(len(bytes.fromhex(sm.read_env(legacy_root / 'postgres.env')['POSTGRES_PASSWORD'])), 32)

        # Ambiguous state across both mega2-linux and mega2 fails closed with AMBIGUOUS_LEGACY_PROJECT.
        uni_root = deploy_dir / 'secrets' / 'mega2'
        uni_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(uni_root, mode='storage-only')
        amb_proc = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--dry-run'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(amb_proc.returncode, 2)
        self.assertEqual(json.loads(amb_proc.stderr)['error']['code'], 'AMBIGUOUS_LEGACY_PROJECT')

    def test_dl33_regenerate_refuses_retained_writable_bind_on_other_service(self):
        deploy_dir = self.temp_root / 'other-svc-bind-deploy'
        home_dir = self.temp_root / 'other-svc-bind-home'
        home_dir.mkdir(mode=0o700)
        proj_root = deploy_dir / 'secrets' / 'mega2'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before_pg = (proj_root / 'postgres.env').read_bytes()

        archive_dir = self.temp_root / 'archive-data'
        archive_dir.mkdir(mode=0o700)
        (archive_dir / 'snapshot.tar').write_text('data', encoding='utf-8')
        custom_compose = self.temp_root / 'archive-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        archive_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'archive': {'image': 'busybox:1.36', 'volumes': [{'type': 'bind', 'source': str(archive_dir), 'target': '/data'}]},
            },
            'volumes': {'pg_data': {}},
        })
        bin_dir = self.temp_root / 'other-svc-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{archive_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "ps" || ( "$1" == "volume" && "$2" == "ls" ) ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env_clean = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        refused = subprocess.run(
            [
                str(REPO_ROOT / 'deploy-local.sh'),
                '--non-interactive', '--mode=storage-only',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stderr)['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual((proj_root / 'postgres.env').read_bytes(), before_pg)

    def test_dl33_regenerate_preserves_nonsecret_service_env_and_refuses_conflicts(self):
        # Case 1: complete megaui generation, no gateway and no Compose override, CUSTOM_REGION=west in megaui-next.env.
        root1 = self.temp_root / 'ns-plain'
        root1.mkdir(mode=0o700)
        sm.ensure_project_secrets(root1, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        old_pg1 = sm.read_env(root1 / 'postgres.env')['POSTGRES_PASSWORD']
        with open(root1 / 'megaui-next.env', 'a', encoding='utf-8') as f:
            f.write('CUSTOM_REGION=west\n')
        sm.adopt(root1, None, mode='megaui', empty=True, regenerate=True)
        web1 = sm.read_env(root1 / 'megaui-next.env')
        self.assertEqual(web1.get('CUSTOM_REGION'), 'west')
        self.assertEqual(web1.get('SMTP_PASS'), 'keep-smtp')
        self.assertNotEqual(sm.read_env(root1 / 'postgres.env')['POSTGRES_PASSWORD'], old_pg1)

        # Case 2: canonical raw env_file deploy-local.compose.yml preserves CUSTOM_REGION=west and refuses conflicts.
        root2 = self.temp_root / 'ns-canonical'
        root2.mkdir(mode=0o700)
        env2_x = sm.ensure_project_secrets(root2, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        old_pg2 = env2_x['postgres']['POSTGRES_PASSWORD']
        mu_model = {
            'services': {
                svc: {'image': f'{svc}:1'}
                for svc in (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)
            }
        }
        sm.write_model(root2, mu_model, env2_x, {'deployment.mode': 'megaui', 'deployment.project_name': 'ns-canonical'})
        with open(root2 / 'megaui-next.env', 'a', encoding='utf-8') as f:
            f.write('CUSTOM_REGION=west\n')
        sm.adopt(root2, None, mode='megaui', empty=True, regenerate=True, model=mu_model)
        web2 = sm.read_env(root2 / 'megaui-next.env')
        self.assertEqual(web2.get('CUSTOM_REGION'), 'west')
        self.assertEqual(web2.get('SMTP_PASS'), 'keep-smtp')
        self.assertNotEqual(sm.read_env(root2 / 'postgres.env')['POSTGRES_PASSWORD'], old_pg2)
        self.assertTrue(sm.generation_complete(root2, 'megaui'))

        # Conflicting CUSTOM_REGION in deploy-local.compose.yml refuses CREDENTIAL_CONFLICT without mutation.
        cmp_doc = json.loads((root2 / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        cmp_doc['services']['megaui-next']['environment'] = {'CUSTOM_REGION': 'east'}
        sm.atomic_write(root2 / 'deploy-local.compose.yml', json.dumps(cmp_doc))
        before_conflict = {p.name: p.read_bytes() for p in root2.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(root2, None, mode='megaui', empty=True, regenerate=True, model=mu_model)
        self.assertEqual({p.name: p.read_bytes() for p in root2.iterdir()}, before_conflict)

    def test_dl33_cross_mode_chained_no_saved_state_and_implicit_pg_port(self):
        from deploy_local.py import config_loader

        storage_model = {
            'name': 'mega2-linux',
            'x-mega-gateway': {'image': 'nginx:stable-alpine', 'ports': {'git': 9443, 'object': 10443}},
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'target': 5432, 'published': '15433', 'protocol': 'tcp'}], 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'target': 6379, 'published': '16380', 'protocol': 'tcp'}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'target': 9000, 'published': '29000', 'protocol': 'tcp'}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                        'MEGA_MONOREPO__PUSH_POLICY': 'trunk',
                        'MEGA_GIT__PUSH_AUTH': 'none',
                    },
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        megaui_model = {
            'name': 'mega2-megaui-linux',
            'x-mega-gateway': {'image': 'nginx:stable-alpine', 'ports': {'web': 8443, 'git': 9443, 'object': 10443}},
            'services': {
                'postgres': copy.deepcopy(storage_model['services']['postgres']),
                'redis': copy.deepcopy(storage_model['services']['redis']),
                'rustfs': copy.deepcopy(storage_model['services']['rustfs']),
                'rustfs-init': copy.deepcopy(storage_model['services']['rustfs-init']),
                'website-db-init': {'image': 'genedna/megaui-db-init:latest', 'network_mode': 'host', 'environment': {'DATABASE_URL': 'postgres://megaui:mega2_local_password@127.0.0.1:15433/megaui'}},
                'megaui-collab': {'image': 'genedna/megaui-collab:latest', 'network_mode': 'host', 'environment': {}},
                'megaui-next': {'image': 'genedna/megaui:latest', 'network_mode': 'host', 'environment': {'DATABASE_URL': 'postgres://megaui:mega2_local_password@127.0.0.1:15433/megaui'}},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2',
                        'MEGA_MONOREPO__PUSH_POLICY': 'review',
                        'MEGA_CONFIG': '/etc/mega2/config-review.toml',
                        'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://127.0.0.1:7001',
                    },
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        home_dir = self.temp_root / 'xchain-home'
        home_dir.mkdir(mode=0o700)
        bin_dir = self.temp_root / 'xchain-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            '  f_arg=""; prev=""\n'
            '  for arg in "$@"; do\n'
            '    if [[ "$prev" == "-f" ]]; then f_arg="$arg"; fi\n'
            '    prev="$arg"\n'
            '  done\n'
            '  case "$f_arg" in\n'
            f"    *storage-only-compose.yml) printf '%s\\n' '{json.dumps(storage_model)}' ;;\n"
            f"    *megaui-compose.yml) printf '%s\\n' '{json.dumps(megaui_model)}' ;;\n"
            '    *) cat "$f_arg" ;;\n'
            '  esac\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)

        def _setup_dir(tag):
            d = self.temp_root / f'xchain-{tag}'
            d.mkdir(mode=0o700)
            (d / 'linux-storage-only-compose.yml').write_text(json.dumps(storage_model), encoding='utf-8')
            (d / 'linux-megaui-compose.yml').write_text(json.dumps(megaui_model), encoding='utf-8')
            e = {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'HOME': str(home_dir), 'TMPDIR': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(d)}
            return d, e

        # (a) Chained round trips so->mu->so and mu->so->mu with original deploy-state.json left stale in place.
        for start_mode, mid_mode, proj_name in (
            ('storage-only', 'megaui', 'chainso'),
            ('megaui', 'storage-only', 'chainmu'),
        ):
            d, e = _setup_dir(proj_name)
            p_root = d / 'secrets' / proj_name
            p_root.mkdir(parents=True, mode=0o700)
            init_model = storage_model if start_mode == 'storage-only' else megaui_model
            init_env = sm.ensure_project_secrets(p_root, mode=start_mode, address='127.0.0.1:15433')
            sm.write_model(p_root, init_model, init_env, {'deployment.mode': start_mode, 'deployment.project_name': proj_name})
            st = options_schema.load_state(
                environ=e,
                cli_values={'deployment.project_name': proj_name, 'deployment.mode': start_mode, 'deployment.platform': 'linux', 'deployment.deploy_dir': str(d)},
            )
            config_loader.save_explicit_state(st, d / 'deploy-state.json', environ=e)
            saved_before = (d / 'deploy-state.json').read_bytes()
            with patch.dict(os.environ, {'PATH': e['PATH']}, clear=False):
                for target_mode in (mid_mode, start_mode):
                    out_c, err_c = io.StringIO(), io.StringIO()
                    rc_c = app.cli_main(
                        ['--non-interactive', f'--mode={target_mode}', '--set', 'deployment.platform=linux', '--set', f'deployment.project_name={proj_name}', '--regenerate-secrets'],
                        environ=e, stdout=out_c, stderr=err_c,
                    )
                    self.assertEqual(rc_c, 0, f'{proj_name}->{target_mode}: {err_c.getvalue()}')
                    self.assertTrue(sm.generation_complete(p_root, target_mode))
            self.assertEqual((d / 'deploy-state.json').read_bytes(), saved_before)

        # (b) Both directions with genuinely NO deploy-state.json.
        for start_mode, target_mode, proj_name in (
            ('storage-only', 'megaui', 'nostateso'),
            ('megaui', 'storage-only', 'nostatemu'),
        ):
            d, e = _setup_dir(proj_name)
            p_root = d / 'secrets' / proj_name
            p_root.mkdir(parents=True, mode=0o700)
            init_model = storage_model if start_mode == 'storage-only' else megaui_model
            init_env = sm.ensure_project_secrets(p_root, mode=start_mode, address='127.0.0.1:15433')
            sm.write_model(p_root, init_model, init_env, {'deployment.mode': start_mode, 'deployment.project_name': proj_name})
            self.assertFalse((d / 'deploy-state.json').exists())
            with patch.dict(os.environ, {'PATH': e['PATH']}, clear=False):
                out_ns, err_ns = io.StringIO(), io.StringIO()
                rc_ns = app.cli_main(
                    ['--non-interactive', f'--mode={target_mode}', '--set', 'deployment.platform=linux', '--set', f'deployment.project_name={proj_name}', '--regenerate-secrets'],
                    environ=e, stdout=out_ns, stderr=err_ns,
                )
                self.assertEqual(rc_ns, 0, f'{proj_name}: {err_ns.getvalue()}')
                self.assertTrue(sm.generation_complete(p_root, target_mode))

        # (c) Linux cross-mode with previously published non-default Postgres port (25999) and no --set ports.postgres.
        d_pg, e_pg = _setup_dir('pg25999')
        p_pg = d_pg / 'secrets' / 'pg25999'
        p_pg.mkdir(parents=True, mode=0o700)
        custom_so = copy.deepcopy(storage_model)
        sm._set_postgres_published_port(custom_so, 25999)
        pg_env = sm.ensure_project_secrets(p_pg, mode='storage-only', address='127.0.0.1:25999')
        sm.write_model(p_pg, custom_so, pg_env, {'deployment.mode': 'storage-only', 'deployment.project_name': 'pg25999'})
        with patch.dict(os.environ, {'PATH': e_pg['PATH']}, clear=False):
            out_pg, err_pg = io.StringIO(), io.StringIO()
            rc_pg = app.cli_main(
                ['--non-interactive', '--mode=megaui', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=pg25999', '--regenerate-secrets'],
                environ=e_pg, stdout=out_pg, stderr=err_pg,
            )
        self.assertEqual(rc_pg, 0, err_pg.getvalue())
        doc_pg = json.loads((p_pg / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
        self.assertEqual(sm._extract_postgres_published_ports(doc_pg), [('127.0.0.1', 25999)])
        self.assertEqual(sm.urlsplit(sm.read_env(p_pg / 'mega2.env')['MEGA_DATABASE__DB_URL']).port, 25999)

    def test_dl33_duplicate_test_account_json_keys_refused_before_probe_and_publish(self):
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        base_fields = {
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'pw1',
            'http_token': 'tok1',
        }
        for dup_key, stale_val in (
            ('password', 'stale'),
            ('http_token', 'stale-tok'),
            ('username', 'stale-user'),
            ('email', 'stale@mega2.local'),
        ):
            for order in ('stale_first', 'valid_first'):
                with self.subTest(dup_key=dup_key, order=order):
                    pairs = []
                    for k, v in base_fields.items():
                        if k == dup_key:
                            if order == 'stale_first':
                                pairs.append(f'{json.dumps(k)}:{json.dumps(stale_val)}')
                                pairs.append(f'{json.dumps(k)}:{json.dumps(v)}')
                            else:
                                pairs.append(f'{json.dumps(k)}:{json.dumps(v)}')
                                pairs.append(f'{json.dumps(k)}:{json.dumps(stale_val)}')
                        else:
                            pairs.append(f'{json.dumps(k)}:{json.dumps(v)}')
                    raw_json = '{' + ','.join(pairs) + '}'
                    sm.atomic_write(self.root / 'test-account.json', raw_json)
                    before = self.snapshot()
                    with patch.object(sm, 'quiet', side_effect=AssertionError('must not probe on duplicate JSON keys')), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
                    self.assertEqual(self.snapshot(), before)
                    probe_vals = {
                        sm.PG: 'old$%',
                        sm.ACCESS: 'key',
                        sm.S3: 'old-s3',
                        sm.AUTH: 'auth',
                        'test.password': 'pw1',
                        'test.http_token': 'tok1',
                    }
                    with patch.object(sm, '_verify_pg_auth', return_value=True), \
                            patch.object(sm, '_verify_test_account_password', return_value=True), \
                            patch.object(sm, 'quiet', side_effect=lambda cmd, payload='': (
                                'cid\n' if cmd[:2] == ['docker', 'ps'] else
                                json.dumps([
                                    'RUSTFS_ACCESS_KEY=key',
                                    'RUSTFS_SECRET_KEY=old-s3',
                                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                                    'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                                    'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2',
                                    'BETTER_AUTH_SECRET=auth',
                                    'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                                    'MEGA_COLLAB_INTERNAL_TOKEN=collab',
                                    'MEGA2_INTERNAL_MAIL_BEARER=mail',
                                    'S3_ACCESS_KEY_ID=key',
                                    'S3_ACCESS_KEY_SECRET=old-s3',
                                    'DATABASE_URL=postgres://mega2:old%24%25@postgres:5432/megaui',
                                ]) if cmd[:2] == ['docker', 'inspect'] else ''
                            )), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.live_probe('project', probe_vals, read_only=True, root=self.root)

    def test_dl33_standalone_main_regenerate_requires_non_interactive(self):
        deploy_dir = self.temp_root / 'standalone-dd'
        err = io.StringIO()
        out = io.StringIO()
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch('sys.stdout', out), patch('sys.stderr', err):
            rc = sm.main(['--regenerate-secrets', '--mode=storage-only'])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err.getvalue()), {'error': {'code': 'NON_INTERACTIVE_REQUIRED'}})
        self.assertFalse((deploy_dir / 'secrets').exists())
        self.assertFalse((deploy_dir / 'secrets' / 'mega2' / 'install.lock').exists())
        self.assertFalse(deploy_dir.exists())

    def test_dl33_live_probe_read_only_false_returns_false(self):
        vals = {sm.PG: 'old$%', sm.ACCESS: 'key', sm.S3: 'old-s3'}
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not probe when read_only=False')):
            self.assertFalse(sm.live_probe('project', vals, read_only=False, root=self.root))

    def test_dl33_regenerate_storage_only_rotates_push_token_with_dry_run_refusal_keep_and_rollback(self):
        deploy_dir = self.temp_root / 'regen-push-token'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        sm.atomic_write(proj_root / 'push-token', 'a' * 64 + '\n')
        custom_compose = self.temp_root / 'push-storage-compose.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        empty_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        vol_present = {'flag': False}

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(empty_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return 'demo_pg_data\n' if vol_present['flag'] else ''
            raise AssertionError(f'unexpected quiet: {command}')

        before_dry = (proj_root / 'push-token').read_bytes()
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch('sys.stdout', new_callable=io.StringIO):
            sm.cli([
                '--non-interactive', '--dry-run', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
            ])
        self.assertEqual((proj_root / 'push-token').read_bytes(), before_dry)

        vol_present['flag'] = True
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
            ])
        self.assertEqual((proj_root / 'push-token').read_bytes(), before_dry)
        vol_present['flag'] = False

        # Ordinary keep without --regenerate-secrets leaves push-token untouched.
        sm.adopt(proj_root, None, mode='storage-only', action='keep')
        self.assertEqual((proj_root / 'push-token').read_bytes(), before_dry)

        # Rollback on failure inside _publish_with_gateway_tx preserves push-token bytes and mode 0600.
        before_all = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, '_mark_generation_complete', side_effect=OSError('simulated complete fail')):
            with self.assertRaises(OSError):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'demo',
                    '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
                ])
        self.assertEqual((proj_root / 'push-token').read_bytes(), before_dry)
        self.assertEqual(stat.S_IMODE((proj_root / 'push-token').lstat().st_mode), 0o600)
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before_all)

        # Successful storage-only regeneration via _publish_with_gateway_tx rotates push-token to 32 random bytes at 0600.
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
            ])
        tok1 = (proj_root / 'push-token').read_text(encoding='utf-8')
        self.assertTrue(tok1.endswith('\n'))
        tok1_hex = tok1[:-1]
        self.assertNotEqual(tok1_hex, 'a' * 64)
        self.assertRegex(tok1_hex, r'^[0-9a-f]{64}$')
        self.assertEqual(len(bytes.fromhex(tok1_hex)), 32)
        self.assertEqual(stat.S_IMODE((proj_root / 'push-token').lstat().st_mode), 0o600)

        # _commit_model_tx path (with deploy-local.compose.yml update) also rolls back and rotates push-token.
        proj_cmp = deploy_dir / 'secrets' / 'democmp'
        proj_cmp.mkdir(parents=True, mode=0o700)
        megaui_env = sm.ensure_project_secrets(proj_cmp, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        megaui_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'k', 'RUSTFS_SECRET_KEY': 's'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'megaui-next': {'image': 'web:1'},
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {'image': 'dbinit:1'},
            },
            'volumes': {'pg_data': {}},
        }
        sm.write_model(proj_cmp, megaui_model, megaui_env, {'deployment.mode': 'megaui'}, check_project_label=False)
        sm.atomic_write(proj_cmp / 'push-token', 'a' * 64 + '\n')
        before_cmp = {p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, '_mark_generation_complete', side_effect=OSError('simulated tx fail')):
            with self.assertRaises(OSError):
                sm.cli([
                    '--non-interactive', '--mode=storage-only', '-p', 'democmp',
                    '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
                ])
        self.assertEqual((proj_cmp / 'push-token').read_bytes(), before_dry)
        self.assertEqual(stat.S_IMODE((proj_cmp / 'push-token').lstat().st_mode), 0o600)
        self.assertEqual({p.name: p.read_bytes() for p in proj_cmp.iterdir() if p.name != 'install.lock'}, before_cmp)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'democmp',
                '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
            ])
        tok2 = (proj_cmp / 'push-token').read_text(encoding='utf-8')
        self.assertTrue(tok2.endswith('\n'))
        tok2_hex = tok2[:-1]
        self.assertNotEqual(tok2_hex, 'a' * 64)
        self.assertRegex(tok2_hex, r'^[0-9a-f]{64}$')
        self.assertEqual(len(bytes.fromhex(tok2_hex)), 32)
        self.assertEqual(stat.S_IMODE((proj_cmp / 'push-token').lstat().st_mode), 0o600)

        # Absent push-token must not be created during regeneration.
        proj_no_pt = deploy_dir / 'secrets' / 'demonopt'
        proj_no_pt.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_no_pt, mode='storage-only')
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demonopt',
                '--set', f'compose.file={custom_compose}', '--regenerate-secrets',
            ])
        self.assertFalse((proj_no_pt / 'push-token').exists())

    def test_dl33_regenerate_refuses_overlay_unlabelled_named_volume_in_merge_accepted_shape(self):
        deploy_dir = self.temp_root / 'regen-overlay-unlabelled-vol'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='megaui', explicit_secrets={'megaui.smtp_password': 'keep-smtp'})
        overlay_doc = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'env_file': [str(proj_root / 'rustfs.env')]},
                'rustfs-init': {'image': 'rustfs:1', 'env_file': [str(proj_root / 'rustfs-init.env')]},
                'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(proj_root / 'mega2.env')]},
                'megaui-next': {'image': 'web:1', 'env_file': [str(proj_root / 'megaui-next.env')]},
                'megaui-collab': {'image': 'collab:1', 'env_file': [str(proj_root / 'megaui-collab.env')]},
                'website-db-init': {'image': 'dbinit:1', 'env_file': [str(proj_root / 'website-db-init.env')]},
            },
            'volumes': {'pg_data': {'name': 'legacy_pg_data'}},
        }
        sm.atomic_write(proj_root / 'deploy-local.compose.yml', json.dumps(overlay_doc))
        custom_compose = self.temp_root / 'unlabelled-storage.yml'
        custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        cand_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                f_arg = command[command.index('-f') + 1]
                if f_arg == str(proj_root / 'deploy-local.compose.yml'):
                    return json.dumps(overlay_doc)
                return json.dumps(cand_model)
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                if '--format' in command:
                    return 'legacy_pg_data\n'
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        # Direct adopt(regenerate=True) exercises adopt()'s inspect_model_storage(merged_model) guard (M20).
        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.adopt(
                proj_root,
                None,
                mode='storage-only',
                empty=True,
                regenerate=True,
                model=cand_model,
                values={'deployment.mode': 'storage-only', 'deployment.project_name': 'demo'},
            )
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={custom_compose}',
                '--regenerate-secrets',
            ])
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl33_regenerate_refuses_stopped_project_container_with_empty_volumes(self):
        # Claude P2-4: stopped project container(s) in `docker ps -aq` refuse ROTATION_REQUIRED even when volumes are empty.
        deploy_dir = self.temp_root / 'stopped-ctr-deploy'
        proj_root = deploy_dir / 'secrets' / 'demo'
        proj_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_root, mode='storage-only')
        before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
        custom_compose = self.temp_root / 'stopped-ctr-compose.yml'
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
                return 'stopped-ctr-123\n'
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--mode=storage-only', '--set', 'deployment.project_name=demo', '--set', f'compose.file={custom_compose}', '--regenerate-secrets'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                stdout=out, stderr=err,
            )
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
        self.assertEqual({p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl33_regenerate_propagates_docker_inventory_error_before_write(self):
        # Codex P1-2: failed Docker inventory during mutation-target selection must propagate PROBE_FAILED
        # before any project write or lock creation, while explicit -p and offline --dry-run remain separate.
        deploy_dir = self.temp_root / 'inv-err-deploy'
        home_dir = self.temp_root / 'inv-err-home'
        home_dir.mkdir(mode=0o700)
        legacy_root = deploy_dir / 'secrets' / 'mega2-linux'
        legacy_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(legacy_root, mode='storage-only')
        before_legacy = {p.name: p.read_bytes() for p in legacy_root.iterdir()}
        unified_root = deploy_dir / 'secrets' / 'mega2'

        empty_model = json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        })
        custom_compose = self.temp_root / 'inv-err-compose.yml'
        custom_compose.write_text('name: mega2-linux\nservices:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        bin_dir = self.temp_root / 'inv-err-bin'
        bin_dir.mkdir(mode=0o700)
        fail_mega2_flag = self.temp_root / 'fail-mega2-ps'
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$*" == *"--format json"* ]]; then\n'
            f"  printf '%s\\n' '{empty_model}'\n"
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "ps" ]]; then\n'
            '  proj=""; svc=""\n'
            '  for arg in "$@"; do\n'
            '    case "$arg" in\n'
            '      label=com.docker.compose.project=*) proj="${arg#label=com.docker.compose.project=}" ;;\n'
            '      label=com.docker.compose.service=*) svc="${arg#label=com.docker.compose.service=}" ;;\n'
            '    esac\n'
            '  done\n'
            '  if [[ "$proj" == "mega2" && -z "$svc" ]]; then\n'
            f'    if [[ -f "{fail_mega2_flag}" ]]; then exit 1; fi\n'
            '    echo "ctr-unified-1"\n'
            '    exit 0\n'
            '  fi\n'
            '  if [[ "$proj" == "mega2" && "$svc" == "mega2" ]]; then\n'
            '    echo "ctr-unified-1"\n'
            '    exit 0\n'
            '  fi\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        fake_docker.rename(bin_dir / 'inventory')
        install_authority_docker(fake_docker)
        env_clean = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }

        # Control: both projects resolve to storage -> AMBIGUOUS_LEGACY_PROJECT.
        ctrl = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--set', f'compose.file={custom_compose}', '--regenerate-secrets'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(ctrl.returncode, 2)
        self.assertEqual(json.loads(ctrl.stderr)['error']['code'], 'AMBIGUOUS_LEGACY_PROJECT')

        # Failing project-wide ps lookup on mega2 must abort with PROBE_FAILED before any write/lock in either root.
        fail_mega2_flag.write_text('1', encoding='utf-8')
        failed = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--regenerate-secrets'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(json.loads(failed.stderr)['error']['code'], 'PROBE_FAILED')
        self.assertFalse(unified_root.exists())
        self.assertEqual({p.name: p.read_bytes() for p in legacy_root.iterdir()}, before_legacy)

        # Standalone secrets_mgr CLI also propagates PROBE_FAILED on mutation-target selection without writing.
        with patch.dict(os.environ, env_clean, clear=False), \
                patch('sys.stderr', new_callable=io.StringIO) as sm_err:
            sm_rc = sm.main(['--non-interactive', '--mode=storage-only', '--regenerate-secrets'])
        self.assertEqual(sm_rc, 2)
        self.assertEqual(json.loads(sm_err.getvalue())['error']['code'], 'PROBE_FAILED')
        self.assertFalse(unified_root.exists())
        self.assertEqual({p.name: p.read_bytes() for p in legacy_root.iterdir()}, before_legacy)

        # Documented offline --dry-run preview (without --regenerate-secrets) and explicit -p remain unaffected.
        off_dry = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--dry-run'],
            env={**env_clean, 'PATH': os.environ['PATH']},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(off_dry.returncode, 0, off_dry.stderr)
        exp_p = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--set', 'deployment.project_name=mega2-linux', '--set', f'compose.file={custom_compose}', '--regenerate-secrets'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(exp_p.returncode, 0, exp_p.stderr)
        self.assertFalse(unified_root.exists())

    def test_dl33_wizard_hard_stop_after_commit_staged_keeps_pending_until_finalize(self):
        # Codex P2-1: hard stop after commit-staged and before override copy must leave generation incomplete
        # even when inline secrets match the adopted values, and retry must complete and finalize cleanly.
        for case_name, is_adoption in (('matching_inline_adoption', True), ('fresh_create', False)):
            with self.subTest(case=case_name):
                state_dir = self.temp_root / f'hardstop-{case_name}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                tmp_dir = self.temp_root / f'hardstop-tmp-{case_name}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                if is_adoption:
                    inline_overlay = (
                        'services:\n'
                        '  postgres:\n'
                        '    environment:\n'
                        '      POSTGRES_PASSWORD: "old_pg_pw"\n'
                        '  rustfs:\n'
                        '    environment:\n'
                        '      RUSTFS_ACCESS_KEY: "old_ak"\n'
                        '      RUSTFS_SECRET_KEY: "old_s3"\n'
                        '  rustfs-init:\n'
                        '    environment:\n'
                        '      RUSTFS_ACCESS_KEY: "old_ak"\n'
                        '      RUSTFS_SECRET_KEY: "old_s3"\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old_pg_pw@postgres:5432/mega2"\n'
                        '      MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID: "old_ak"\n'
                        '      MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY: "old_s3"\n'
                    )
                    sm.atomic_write(gw_dir / 'deploy-local.compose.yml', inline_overlay)
                    orig_overlay_bytes = (gw_dir / 'deploy-local.compose.yml').read_bytes()
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$1" == "ps" ]]; then\n'
                        '  for a in "$@"; do\n'
                        '    case "$a" in label=com.docker.compose.service=*) echo "${a#label=com.docker.compose.service=}"; exit 0 ;; esac\n'
                        '  done\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$1" == "inspect" ]]; then\n'
                        '  case "${@: -1}" in\n'
                        '    rustfs) echo \'["RUSTFS_ACCESS_KEY=old_ak","RUSTFS_SECRET_KEY=old_s3"]\' ;;\n'
                        '    rustfs-init) echo \'["RUSTFS_SECRET_KEY=old_s3"]\' ;;\n'
                        '    mega2) echo \'["MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=old_ak","MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old_s3","MEGA_DATABASE__DB_URL=postgres://mega2:old_pg_pw@postgres:5432/mega2"]\' ;;\n'
                        '  esac\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$1" == "exec" && "$3" == "postgres" ]]; then\n'
                        '  printf "ok|172.18.0.2|[{\\"rule_number\\":1,\\"type\\":\\"host\\",\\"database\\":[\\"all\\"],\\"user_name\\":[\\"all\\"],\\"address\\":\\"all\\",\\"auth_method\\":\\"scram-sha-256\\"}]|scram-sha-256:mega2\\n"\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$1" == "exec" && "$3" == "rustfs-init" ]]; then\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                else:
                    orig_overlay_bytes = None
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
                vol_act = 'keep' if is_adoption else 'create'
                hdr = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{REPO_ROOT / 'linux-storage-only-compose.yml'}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="{vol_act}"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
"""
                kill_script = hdr + """
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {
  orig_dl_credentials "$@"
  local rc=$?
  if [[ "$1" == "commit-staged" && "$rc" -eq 0 ]]; then
    kill -9 $$
  fi
  return "$rc"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
                proc_kill = subprocess.run(['bash', '-c', kill_script], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_kill.returncode, 0)
                gen_pending = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                self.assertIs(gen_pending['complete'], False)
                self.assertIs(gen_pending['publication_pending'], True)
                self.assertIs(bool(gen_pending.get('adopted')), is_adoption)
                self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
                if is_adoption:
                    self.assertEqual((gw_dir / 'deploy-local.compose.yml').read_bytes(), orig_overlay_bytes)
                else:
                    self.assertFalse((gw_dir / 'deploy-local.compose.yml').exists())

                retry_script = hdr + """
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
                proc_retry = subprocess.run(['bash', '-c', retry_script], capture_output=True, text=True, check=False)
                self.assertEqual(proc_retry.returncode, 0, proc_retry.stderr)
                gen_done = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                self.assertIs(gen_done['complete'], True)
                self.assertNotIn('publication_pending', gen_done)
                self.assertTrue(sm.generation_complete(gw_dir, 'storage-only'))
                ovr_doc = json.loads((gw_dir / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
                self.assertEqual(ovr_doc['services']['postgres'].get('environment') or {}, {})
                self.assertEqual(ovr_doc['services']['postgres']['env_file'][0]['format'], 'raw')

        # Claude R42 P2-1: a managed (non-adopted, canonical-override) keep rerun hard-stopped between
        # commit-staged and finalize-staged must recover cleanly whether the stack is stopped or running,
        # without wedging on stopped stack or flipping adopted=True on running stack.
        for stack_state in ('stopped', 'running'):
            with self.subTest(managed_keep=stack_state):
                state_dir = self.temp_root / f'hardstop-keep-{stack_state}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                tmp_dir = self.temp_root / f'hardstop-keep-tmp-{stack_state}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                vol_flag = tmp_dir / 'volume_exists'
                if stack_state == 'running':
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{vol_flag}" ]]; then\n'
                        '  if [[ "$1" == "ps" ]]; then\n'
                        '    echo "alpha-postgres-1"\n'
                        '    exit 0\n'
                        '  fi\n'
                        '  if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
                        '    echo "alpha_mega2-postgres"\n'
                        '    exit 0\n'
                        '  fi\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                else:
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{vol_flag}" && "$1" == "volume" && "$2" == "ls" ]]; then\n'
                        '  echo "alpha_mega2-postgres"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                (bin_dir / 'docker').chmod(0o700)
                hdr_base = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{REPO_ROOT / 'linux-storage-only-compose.yml'}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
"""
                proc_init = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="create"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
                vol_flag.write_text('1', encoding='utf-8')
                init_pg = sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD']
                kill_keep_script = hdr_base + """
VOLUME_ACTION="keep"
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {
  orig_dl_credentials "$@"
  local rc=$?
  if [[ "$1" == "commit-staged" && "$rc" -eq 0 ]]; then
    kill -9 $$
  fi
  return "$rc"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
                proc_kill_keep = subprocess.run(['bash', '-c', kill_keep_script], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_kill_keep.returncode, 0)
                gen_keep_pend = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                self.assertIs(gen_keep_pend['complete'], False)
                self.assertIs(gen_keep_pend['publication_pending'], True)
                self.assertFalse(bool(gen_keep_pend.get('adopted')))
                self.assertTrue(sm.generation_complete(gw_dir, 'storage-only'))

                proc_keep_retry = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertEqual(proc_keep_retry.returncode, 0, proc_keep_retry.stderr)
                gen_keep_done = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                self.assertIs(gen_keep_done['complete'], True)
                self.assertNotIn('publication_pending', gen_keep_done)
                self.assertFalse(bool(gen_keep_done.get('adopted')))
                self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], init_pg)

    def test_dl33_r42_base_compose_env_file_snapshot_conflict_and_precedence(self):
        # Codex R42 P1-1: base_compose env_file entries must participate in credential comparison,
        # Compose precedence, unsupported-form refusal before probe, and pre/post snapshot digests.
        sm.atomic_write(self.root / 'base-pg.env', 'POSTGRES_PASSWORD=different\n')
        base_json = self.root / 'base.json'
        base_json.write_text(
            json.dumps({'services': {'postgres': {'env_file': [{'path': 'base-pg.env', 'format': 'raw'}]}}}),
            encoding='utf-8',
        )
        before_conflict = self.snapshot()
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, self.probe, base_compose=base_json, dry_run=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.snapshot(), before_conflict)

        # Unsupported base env_file forms must refuse before authentication probe runs.
        bad_env_file = self.root / 'bad-base.env'
        sm.atomic_write(bad_env_file, 'POSTGRES_PASSWORD=${UNSUPPORTED}\n')
        for bad_name, bad_doc in (
            ('unsupported_format', {'services': {'postgres': {'env_file': [{'path': 'base-pg.env', 'format': 'dotenv'}]}}}),
            ('unknown_dict_key', {'services': {'postgres': {'env_file': [{'path': 'base-pg.env', 'extra': 1}]}}}),
            ('nonraw_interp', {'services': {'postgres': {'env_file': ['bad-base.env']}}}),
        ):
            with self.subTest(bad_base_ef=bad_name):
                base_json.write_text(json.dumps(bad_doc), encoding='utf-8')
                with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                    sm.adopt(self.root, self.probe, base_compose=base_json, dry_run=True)
                self.assertEqual(self.calls, [])

        # Claude R43 P2-1: base-template env_file safety refusals (out-of-tree relative/absolute, non-.env, group/world-writable).
        unsafe_base_dir = self.temp_root / 'unsafe-base-dir'
        unsafe_base_dir.mkdir(mode=0o700)
        outside_dir = self.temp_root / 'out'
        outside_dir.mkdir(mode=0o700)
        outside_env = outside_dir / 'x.env'
        sm.atomic_write(outside_env, 'POSTGRES_PASSWORD=evil\n')
        nosfx_file = unsafe_base_dir / 'nosfx'
        sm.atomic_write(nosfx_file, 'POSTGRES_PASSWORD=evil\n')
        unsafe_base_json = unsafe_base_dir / 'base.json'
        for unsafe_name, ef_path in (
            ('rel_out_of_tree', '../out/x.env'),
            ('abs_out_of_tree', str(outside_env)),
            ('no_env_suffix', 'nosfx'),
        ):
            with self.subTest(unsafe_base_ef=unsafe_name):
                unsafe_base_json.write_text(
                    json.dumps({'services': {'postgres': {'env_file': [{'path': ef_path, 'format': 'raw'}]}}}),
                    encoding='utf-8',
                )
                with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
                    sm.adopt(self.root, self.probe, base_compose=unsafe_base_json, dry_run=True)
                self.assertEqual(self.calls, [])
        for bad_mode in (0o660, 0o666):
            with self.subTest(unsafe_base_ef=oct(bad_mode)):
                writable_env = unsafe_base_dir / f'writable-{bad_mode:o}.env'
                sm.atomic_write(writable_env, 'POSTGRES_PASSWORD=evil\n')
                os.chmod(writable_env, bad_mode)
                unsafe_base_json.write_text(
                    json.dumps({'services': {'postgres': {'env_file': [{'path': writable_env.name, 'format': 'raw'}]}}}),
                    encoding='utf-8',
                )
                with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
                    sm.adopt(self.root, self.probe, base_compose=unsafe_base_json, dry_run=True)
                self.assertEqual(self.calls, [])

        # Precedence & snapshot change across probe: test with base_compose in its own directory
        # (proving Compose relative path resolution against base_compose.parent).
        (self.root / 'base-pg.env').unlink()
        bad_env_file.unlink()
        base_dir = self.temp_root / 'base-dir'
        base_dir.mkdir(mode=0o700)
        sm.atomic_write(base_dir / 'base-pg.env', 'POSTGRES_PASSWORD=different\n')
        base_dir_json = base_dir / 'base.json'
        base_dir_json.write_text(
            json.dumps({
                'services': {
                    'postgres': {
                        'env_file': [{'path': 'base-pg.env', 'format': 'raw'}],
                        'environment': {'POSTGRES_PASSWORD': 'old$$%'},
                    }
                }
            }),
            encoding='utf-8',
        )
        sm.adopt(self.root, self.probe, base_compose=base_dir_json, dry_run=True)
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()

        # Byte changes in base_compose env_file across the probe must trigger CREDENTIAL_CONFLICT.
        sm.atomic_write(base_dir / 'base-pg.env', 'POSTGRES_PASSWORD=old$%\n')
        base_dir_json.write_text(
            json.dumps({'services': {'postgres': {'env_file': [{'path': 'base-pg.env', 'format': 'raw'}]}}}),
            encoding='utf-8',
        )
        def mutating_probe(values, *, read_only):
            ok = self.probe(values, read_only=read_only)
            sm.atomic_write(base_dir / 'base-pg.env', 'POSTGRES_PASSWORD=old$%\nEXTRA_KEY=changed\n')
            return ok
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(self.root, mutating_probe, base_compose=base_dir_json, dry_run=False)
        self.assertFalse(list(self.root.glob('*.env')))

    def test_dl33_r42_finalize_staged_service_fields_and_megaui_layout(self):
        # Codex R42 P2-1 + Claude R42 P2-2: finalize_staged must validate per-service required fields/DSNs
        # and handle full megaui layouts, while leaving rollback armed on failure.
        for layout_mode in ('storage-only', 'megaui'):
            with self.subTest(layout=layout_mode):
                root = self.temp_root / f'fin-{layout_mode}'
                root.mkdir(mode=0o700)
                svcs = sm.CORE_SERVICES if layout_mode == 'storage-only' else (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)
                model_path = self.temp_root / f'fin-{layout_mode}-model.json'
                model_path.write_text(json.dumps({'services': {s: {'image': f'{s}:1'} for s in svcs}}), encoding='utf-8')
                staged_compose = self.temp_root / f'fin-{layout_mode}-staged.json'
                stage_dir = self.temp_root / f'fin-{layout_mode}-stg'
                args = [str(root), layout_mode, 'postgres:5432', 'create', '', '', str(model_path), str(staged_compose), str(stage_dir)]
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.stage_candidate(args)
                    sm.commit_staged([*args, '--pending'])
                ovr_path = root / 'deploy-local.compose.yml'
                sm.atomic_write(ovr_path, staged_compose.read_text(encoding='utf-8'))
                if layout_mode == 'storage-only':
                    # Rewrite rustfs-init.env with only RUSTFS_ACCESS_KEY (0600); finalize_staged must refuse.
                    rfs_access = sm.read_env(root / 'rustfs-init.env')['RUSTFS_ACCESS_KEY']
                    sm.atomic_write(root / 'rustfs-init.env', f'RUSTFS_ACCESS_KEY={rfs_access}\n')
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_SERVICE_ENV$'):
                        sm.finalize_staged([str(root), layout_mode, str(ovr_path)])
                    gen_doc = json.loads(sm.read_private(root / sm.GENERATION_FILE))
                    self.assertIs(gen_doc['complete'], False)
                    self.assertIs(gen_doc['publication_pending'], True)
                else:
                    # Partial website-db-init.env missing DATABASE_ADMIN_URL must fail; intact megaui layout finalizes cleanly.
                    orig_init_bytes = (root / 'website-db-init.env').read_bytes()
                    db_url = sm.read_env(root / 'website-db-init.env')['DATABASE_URL']
                    sm.atomic_write(root / 'website-db-init.env', f'DATABASE_URL={db_url}\n')
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_SERVICE_ENV$'):
                        sm.finalize_staged([str(root), layout_mode, str(ovr_path)])
                    sm.atomic_write(root / 'website-db-init.env', orig_init_bytes)
                    sm.finalize_staged([str(root), layout_mode, str(ovr_path)])
                    gen_done = json.loads(sm.read_private(root / sm.GENERATION_FILE))
                    self.assertIs(gen_done['complete'], True)
                    self.assertNotIn('publication_pending', gen_done)
                    self.assertNotIn('pending_compose_services', gen_done)
                    self.assertTrue(sm.generation_complete(root, layout_mode))

        # Codex R42 P1-3: removing any published managed service (mega2 or rustfs-init) after
        # commit-staged --pending must fail with CREDENTIAL_CONFLICT and keep rollback armed.
        for drop_svc in ('mega2', 'rustfs-init'):
            with self.subTest(drop_svc=drop_svc):
                inc_root = self.temp_root / f'fin-drop-{drop_svc}'
                inc_root.mkdir(mode=0o700)
                inc_model_path = self.temp_root / f'fin-drop-{drop_svc}-model.json'
                inc_model_path.write_text(
                    json.dumps({'services': {s: {'image': f'{s}:1'} for s in sm.CORE_SERVICES}}),
                    encoding='utf-8',
                )
                inc_staged = self.temp_root / f'fin-drop-{drop_svc}-staged.json'
                inc_stage_dir = self.temp_root / f'fin-drop-{drop_svc}-stg'
                inc_args = [
                    str(inc_root), 'storage-only', 'postgres:5432', 'create',
                    '', '', str(inc_model_path), str(inc_staged), str(inc_stage_dir),
                ]
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.stage_candidate(inc_args)
                    sm.commit_staged([*inc_args, '--pending'])
                ovr_path = inc_root / 'deploy-local.compose.yml'
                full_doc = json.loads(inc_staged.read_text(encoding='utf-8'))
                dropped_doc = json.loads(json.dumps(full_doc))
                dropped_doc['services'].pop(drop_svc)
                sm.atomic_write(ovr_path, json.dumps(dropped_doc, indent=2) + '\n')
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.finalize_staged([str(inc_root), 'storage-only', str(ovr_path)])
                gen_pending = json.loads(sm.read_private(inc_root / sm.GENERATION_FILE))
                self.assertIs(gen_pending['publication_pending'], True)
                self.assertIs(gen_pending['complete'], False)
                self.assertEqual(gen_pending['pending_compose_services'], sorted(sm.CORE_SERVICES))
                sm.atomic_write(ovr_path, json.dumps(full_doc, indent=2) + '\n')
                sm.finalize_staged([str(inc_root), 'storage-only', str(ovr_path)])
                gen_ok = json.loads(sm.read_private(inc_root / sm.GENERATION_FILE))
                self.assertIs(gen_ok['complete'], True)
                self.assertNotIn('publication_pending', gen_ok)
                self.assertNotIn('pending_compose_services', gen_ok)

        # Wizard rollback must stay armed when finalize-staged fails.
        rb_state = self.temp_root / 'fin-wizard-rb'
        rb_gw = rb_state / 'secrets' / 'alpha'
        rb_gw.mkdir(parents=True, mode=0o700)
        rb_tmp = self.temp_root / 'fin-wizard-rb-tmp'
        rb_tmp.mkdir(mode=0o700)
        (rb_tmp / 'config.json').write_text('{}', encoding='utf-8')
        rb_bin = rb_tmp / 'bin'
        rb_bin.mkdir(mode=0o700)
        (rb_bin / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"--format json"* ]]; then\n'
            '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (rb_bin / 'docker').chmod(0o700)
        rb_script = f"""
set -euo pipefail
export PATH="{rb_bin}:$PATH"
export TMPDIR="{rb_tmp}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{rb_tmp}"; TUI_LOG="{rb_tmp}/tui.log"
DEPLOY_DIR="{rb_state}"; STATE_DIR="{rb_state}"; AUTHORITY_ROOT="{rb_gw}"; GATEWAY_DIR="{rb_gw}"
OVERRIDE_FILE="{rb_gw}/deploy-local.compose.yml"; COMPOSE_FILE="{REPO_ROOT / 'linux-storage-only-compose.yml'}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOLUME_ACTION="create"; VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {{
  if [[ "$1" == "finalize-staged" ]]; then
    python3 -c 'import pathlib; p = pathlib.Path(r"{rb_gw}/rustfs-init.env"); keep = [l for l in p.read_text().splitlines() if l.startswith("RUSTFS_ACCESS_KEY=")]; p.write_text(keep[0] + "\\n")'
  fi
  orig_dl_credentials "$@"
}}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
        proc_rb = subprocess.run(['bash', '-c', rb_script], capture_output=True, text=True, check=False)
        self.assertNotEqual(proc_rb.returncode, 0)
        self.assertFalse((rb_gw / 'deploy-local.compose.yml').exists())
        self.assertFalse((rb_gw / sm.GENERATION_FILE).exists())

    def test_dl33_r42_yaml_merge_key_and_regenerate_extends_refused(self):
        # Claude R42 P2-2: YAML << merge key must invalidate generation_complete and refuse keep adoption.
        merge_root = self.temp_root / 'yaml-merge-key'
        merge_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(merge_root, mode='storage-only')
        yaml_lines = [
            'x-pg: &pg',
            '  environment:',
            '    POSTGRES_PASSWORD: different',
            'services:',
            '  postgres:',
            '    <<: *pg',
            '    env_file:',
            f'      - path: {merge_root / "postgres.env"}',
            '        format: raw',
        ]
        for svc_n in ('rustfs', 'rustfs-init', 'mega2'):
            yaml_lines.extend([
                f'  {svc_n}:',
                '    env_file:',
                f'      - path: {merge_root / (svc_n + ".env")}',
                '        format: raw',
            ])
        sm.atomic_write(merge_root / 'deploy-local.compose.yml', '\n'.join(yaml_lines) + '\n')
        self.assertFalse(sm.generation_complete(merge_root, 'storage-only'))
        with self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.adopt(merge_root, lambda *_a, **_kw: True, mode='storage-only', action='keep', dry_run=True)

    def test_dl33_r44_duplicate_yaml_mapping_keys_refuse_before_probe_and_keep_layers_distinct(self):
        # Codex R43 P1-1: duplicate YAML mapping keys within a single mapping (block or inline flow,
        # including quoted-key variants) must fail closed with CREDENTIAL_CONFLICT before any callback or write.
        dup_cases = (
            (
                'block_dup_second_matches',
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2"\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            ),
            (
                'block_dup_quoted_key',
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2"\n'
                '      "MEGA_DATABASE__DB_URL": "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            ),
            (
                'inline_flow_dup',
                'services:\n'
                '  mega2:\n'
                '    environment: {MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2", MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"}\n',
            ),
            (
                'inline_flow_quoted_dup',
                'services:\n'
                '  mega2:\n'
                '    environment: {MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2", \'MEGA_DATABASE__DB_URL\': "postgres://mega2:old%24%25@postgres:5432/mega2"}\n',
            ),
            (
                'dup_service_prop',
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2"\n'
                '    "environment":\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            ),
            (
                'dup_service_name',
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2"\n'
                '  "mega2":\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            ),
            (
                'dup_top_services',
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:different@postgres:5432/mega2"\n'
                'services:\n'
                '  mega2:\n'
                '    environment:\n'
                '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            ),
        )
        for case_name, yml_text in dup_cases:
            sm.atomic_write(self.root / 'deploy-local.compose.yml', yml_text)
            before = self.snapshot()
            for dry in (False, True):
                with self.subTest(case=case_name, dry_run=dry):
                    self.calls.clear()
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.adopt(self.root, self.probe, dry_run=dry)
                    self.assertEqual(self.calls, [])
                    self.assertEqual(self.snapshot(), before)

        # Separate Compose layers remain distinct so legitimate overlay precedence still works.
        base_yml = self.temp_root / 'layer-precedence-base.yml'
        base_yml.write_text(
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:stale@postgres:5432/mega2"\n',
            encoding='utf-8',
        )
        sm.atomic_write(
            self.root / 'deploy-local.compose.yml',
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
        )
        self.calls.clear()
        env = sm.adopt(self.root, self.probe, base_compose=base_yml, dry_run=True)
        self.assertEqual(len(self.calls), 1)
        self.assertIn('postgres://mega2:old%24%25@postgres:5432/mega2', env['mega2']['MEGA_DATABASE__DB_URL'])

    def test_dl33_r45_live_probe_and_adopt_enforce_service_db_and_port(self):
        # Codex R44 P1-1: local_dsn_matches, live_probe, saved env checks, and legacy Compose collection
        # must verify both exact service database and expected endpoint port, leaving files untouched on refusal.
        self.assertTrue(sm.local_dsn_matches('postgres://mega2:pg-good@postgres:5432/megaui', 'pg-good', database='megaui', expected_ports={5432}))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pg-good@postgres:5432/mega2', 'pg-good', database='megaui', expected_ports={5432}))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pg-good@postgres:5544/megaui', 'pg-good', database='megaui', expected_ports={5432}))
        self.assertFalse(sm.local_dsn_matches('postgres://mega2:pg-good@127.0.0.1:5544/mega2', 'pg-good', address='127.0.0.1:15433', database='mega2'))
        self.assertTrue(sm.local_dsn_matches('postgres://mega2:pg-good@127.0.0.1:15433/mega2', 'pg-good', address='127.0.0.1:15433', database='mega2'))

        vals = {
            sm.PG: 'pg-good',
            sm.ACCESS: 'acc-good',
            sm.S3: 's3-good',
            sm.ADMIN: 'adm-good',
            sm.AUTH: 'auth-good',
            sm.MAIL: 'mail-good',
            sm.COLLAB: 'collab-good',
        }
        cid_map = {
            'rustfs': 'cid-rustfs',
            'rustfs-init': 'cid-rinit',
            'mega2': 'cid-mega2',
            'megaui-next': 'cid-next',
            'megaui-collab': 'cid-collab',
        }
        for bad_name, mega2_dsn, next_dsn, probe_addr in (
            ('next_wrong_db_mega2', 'postgres://mega2:pg-good@postgres:5432/mega2', 'postgres://mega2:pg-good@postgres:5432/mega2', None),
            ('next_wrong_port_5544', 'postgres://mega2:pg-good@postgres:5432/mega2', 'postgres://mega2:pg-good@postgres:5544/megaui', None),
            ('mega2_wrong_db_megaui', 'postgres://mega2:pg-good@postgres:5432/megaui', 'postgres://mega2:pg-good@postgres:5432/megaui', None),
            ('mega2_wrong_port_5544_linux', 'postgres://mega2:pg-good@127.0.0.1:5544/mega2', 'postgres://mega2:pg-good@127.0.0.1:15433/megaui', '127.0.0.1:15433'),
        ):
            with self.subTest(bad_name=bad_name):
                env_map = {
                    'cid-rustfs': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
                    'cid-rinit': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
                    'cid-mega2': [
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-good',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-good',
                        'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm-good',
                        f'MEGA_DATABASE__DB_URL={mega2_dsn}',
                    ],
                    'cid-next': [
                        'BETTER_AUTH_SECRET=auth-good',
                        'MEGA2_INTERNAL_ADMIN_BEARER=adm-good',
                        'MEGA_COLLAB_INTERNAL_TOKEN=collab-good',
                        'MEGA2_INTERNAL_MAIL_BEARER=mail-good',
                        'S3_ACCESS_KEY_ID=acc-good',
                        'S3_ACCESS_KEY_SECRET=s3-good',
                        f'DATABASE_URL={next_dsn}',
                    ],
                    'cid-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab-good'],
                }

                def fake_quiet(cmd, payload='', env=None):
                    if cmd[:3] == ['docker', 'ps', '-q']:
                        svc = cmd[-1].rsplit('=', 1)[1]
                        return cid_map[svc] + '\n'
                    if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                        return json.dumps(env_map[cmd[4]])
                    if cmd[:2] == ['docker', 'exec']:
                        return ''
                    raise AssertionError(f'unexpected quiet command: {cmd!r}')

                with patch.object(sm, '_verify_pg_auth', return_value=True), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet):
                    self.assertFalse(sm.live_probe('proj-dsn-check', vals, read_only=True, address=probe_addr))

        # Legacy Compose or saved .env with wrong DB or wrong port must refuse CREDENTIAL_CONFLICT before probe/publication.
        for bad_compose_name, bad_dsn in (
            ('compose_wrong_db', 'postgres://mega2:old%24%25@postgres:5432/mega2'),
            ('compose_wrong_port', 'postgres://mega2:old%24%25@postgres:5544/megaui'),
        ):
            with self.subTest(bad_compose_name=bad_compose_name):
                bad_root = self.temp_root / bad_compose_name
                self._write_megaui_legacy(bad_root)
                sm.atomic_write(
                    bad_root / 'deploy-local.compose.yml',
                    'services:\n'
                    '  mega2:\n'
                    '    environment:\n'
                    '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                    '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                    '  megaui-next:\n'
                    '    environment:\n'
                    f'      DATABASE_URL: "{bad_dsn}"\n'
                    '      BETTER_AUTH_SECRET: "auth"\n'
                    '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                    '  megaui-collab:\n'
                    '    environment:\n'
                    '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n',
                )
                before_bad = {p.name: p.read_bytes() for p in bad_root.iterdir()}
                with patch.object(sm, 'live_probe', side_effect=AssertionError('must refuse before probe')), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.adopt(bad_root, sm.live_probe, mode='megaui')
                self.assertEqual({p.name: p.read_bytes() for p in bad_root.iterdir()}, before_bad)

        # Saved .env with wrong port vs saved deploy-local.compose.yml refuses CREDENTIAL_CONFLICT without modifying files.
        saved_root = self.temp_root / 'saved-port-conflict'
        saved_root.mkdir(mode=0o700)
        saved_env = sm.ensure_project_secrets(saved_root, mode='megaui', address='127.0.0.1:5544')
        from deploy_local.py import compose_gen
        saved_model = compose_gen.secure_compose(
            {
                'services': {
                    'postgres': {'image': 'postgres:18', 'ports': [{'published': 15433, 'target': 5432, 'protocol': 'tcp'}]},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    'mega2': {'image': 'mega2:1'},
                    'megaui-next': {'image': 'megaui:1'},
                    'megaui-collab': {'image': 'collab:1'},
                    'website-db-init': {'image': 'init:1'},
                }
            },
            saved_root,
            saved_env,
        )
        sm.atomic_write(saved_root / 'deploy-local.compose.yml', json.dumps(saved_model) + '\n')
        before_saved = {p.name: p.read_bytes() for p in saved_root.iterdir()}
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.ensure_project_secrets(saved_root, mode='megaui', existing=True, address='127.0.0.1:15433')
        self.assertEqual({p.name: p.read_bytes() for p in saved_root.iterdir()}, before_saved)

    def test_dl33_r45_test_account_binds_identity_rejects_mixed_banned_and_duplicate_token(self):
        # Codex R44 P1-2 + Claude N1: credential row and access_token row must resolve to the same
        # non-banned user unambiguously per WebsiteAuthUserJson::into_login_user.
        sm.atomic_write(self.root / 'deploy-local.compose.yml',
                        'services:\n'
                        '  mega2:\n'
                        '    environment:\n'
                        '      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n'
                        '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm"\n'
                        '  megaui-next:\n'
                        '    environment:\n'
                        '      BETTER_AUTH_SECRET: "auth"\n'
                        '      MEGA2_INTERNAL_MAIL_BEARER: "mail"\n'
                        '  megaui-collab:\n'
                        '    environment:\n'
                        '      MEGA_COLLAB_INTERNAL_TOKEN: "collab"\n')
        sm.atomic_write(self.root / 'test-account.json', json.dumps({
            'username': 'tester',
            'email': 'tester@mega2.local',
            'password': 'pw1',
            'http_token': 'tok1',
        }))
        pw_hash = _better_auth_scrypt_hash('pw1')
        tester_b64 = base64.b64encode(b'tester').decode('ascii')
        second_b64 = base64.b64encode(b'second').decode('ascii')

        def make_runtime(*, user_cols='user|id\nuser|email\nuser|name\nuser|banned\naccount|user_id\naccount|provider_id\naccount|password\n',
                         account_rows=None, token_table=None, seen_megaui_sql=None, seen_mega2_sql=None, seen_mega2_outs=None):
            def runtime(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    return command[-1].split('=')[-1] + '\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    if command[3] == 'postgres':
                        if '-d megaui' in command[6]:
                            if seen_megaui_sql is not None:
                                seen_megaui_sql.append(payload)
                            if 'information_schema.columns' in payload:
                                return user_cols
                            return account_rows if account_rows is not None else f'{pw_hash}|{tester_b64}\n'
                        if '-d mega2' in command[6] and 'access_token' in payload:
                            if seen_mega2_sql is not None:
                                seen_mega2_sql.append(payload)
                            if 'information_schema.columns' in payload:
                                return 'username\ntoken\nexpires_at\n'
                            rows_in = token_table if token_table is not None else [('tester', 'tok1'), ('second', 'second-secret-tok')]
                            out_rows = _eval_bounded_token_sql(payload, rows_in)
                            if seen_mega2_outs is not None:
                                seen_mega2_outs.append(out_rows)
                            return out_rows
                        return pg_ok_row()
                    if command[3] == 'rustfs-init':
                        return ''
                svc = command[-1]
                envs = {
                    'rustfs': ['RUSTFS_ACCESS_KEY=key', 'RUSTFS_SECRET_KEY=old-s3'],
                    'rustfs-init': ['RUSTFS_SECRET_KEY=old-s3'],
                    'mega2': ['MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=key',
                              'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-s3',
                              'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm',
                              'MEGA_DATABASE__DB_URL=postgres://mega2:old%24%25@postgres:5432/mega2'],
                    'megaui-next': ['BETTER_AUTH_SECRET=auth', 'MEGA2_INTERNAL_ADMIN_BEARER=adm',
                                    'MEGA_COLLAB_INTERNAL_TOKEN=collab', 'MEGA2_INTERNAL_MAIL_BEARER=mail',
                                    'S3_ACCESS_KEY_ID=key', 'S3_ACCESS_KEY_SECRET=old-s3',
                                    'DATABASE_URL=postgres://mega2:old%24%25@postgres:5432/megaui'],
                    'megaui-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab'],
                }
                return json.dumps(envs[svc])
            return runtime

        # 1. Mixed account: password belongs to tester, but token tok1 belongs to second -> False and zero publication.
        before_mixed = self.snapshot()
        with patch.object(sm, 'quiet', side_effect=make_runtime(token_table=[('second', 'tok1'), ('other', 'other-secret')])):
            ok_mixed = sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root)
            self.assertFalse(ok_mixed)
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.apply_local(self.root, {'deployment.mode': 'megaui'}, True, 'postgres:5432')
        self.assertEqual(self.snapshot(), before_mixed)

        # 2. Claude N1: duplicate active token string across tester and second -> ambiguous, must fail closed.
        with patch.object(sm, 'quiet', side_effect=make_runtime(token_table=[('tester', 'tok1'), ('second', 'tok1')])):
            self.assertFalse(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))

        # 3. Account u.name belongs to second while test-account.json expects tester -> rejected.
        with patch.object(sm, 'quiet', side_effect=make_runtime(account_rows=f'{pw_hash}|{second_b64}\n')):
            self.assertFalse(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))

        # 4. Empty u.name falls back to email local-part ('tester@mega2.local' -> 'tester') per WebsiteAuthUserJson::into_login_user,
        # and bounded token SQL excludes unrelated second-user token material from query output.
        seen_sql = []
        seen_m2_sql = []
        seen_m2_outs = []
        with patch.object(
            sm,
            'quiet',
            side_effect=make_runtime(
                account_rows=f'{pw_hash}|\n',
                token_table=[('tester', 'tok1'), ('second', 'second-secret-tok')],
                seen_megaui_sql=seen_sql,
                seen_mega2_sql=seen_m2_sql,
                seen_mega2_outs=seen_m2_outs,
            ),
        ):
            self.assertTrue(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))
        self.assertIn('u.banned IS NULL OR u.banned IS NOT TRUE', seen_sql[1])
        self.assertEqual(seen_m2_outs, ['1|0\n'])
        self.assertNotIn('tok1', '\n'.join(seen_m2_sql))
        self.assertNotIn('second-secret-tok', ''.join(seen_m2_outs))
        self.assertNotIn('second', ''.join(seen_m2_outs))

        # 5. Missing user.name column or banned row (empty query result) is rejected.
        with patch.object(sm, 'quiet', side_effect=make_runtime(user_cols='user|id\nuser|email\naccount|user_id\naccount|provider_id\naccount|password\n')):
            self.assertFalse(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))
        with patch.object(sm, 'quiet', side_effect=make_runtime(account_rows='')):
            self.assertFalse(sm.live_probe('project', sm.legacy_values(self.root, mode='megaui'), read_only=True, root=self.root))

    def test_dl33_r46_inline_and_saved_unexpected_db_key_or_wrong_db_refuse(self):
        # Claude R45 P2-2 (M13 & M16): _inline_val_matches_saved rejects wrong database,
        # and _validate_saved_dsns rejects unexpected DB URL keys outside EXPECTED_DB_BY_SERVICE_KEY.
        saved = {sm.PG: 'old$%'}
        wrong_inline = 'postgres://mega2:old%24%25@postgres:5432/mega2'
        right_inline = 'postgres://mega2:old%24%25@postgres:5432/megaui'
        self.assertFalse(sm._inline_val_matches_saved('DATABASE_URL', wrong_inline, saved, service='megaui-next'))
        self.assertTrue(sm._inline_val_matches_saved('DATABASE_URL', right_inline, saved, service='megaui-next'))

        # End-to-end M13: adopted megaui root with gateway.json inline megaui-next DATABASE_URL pointing to /mega2.
        m13_root = self.temp_root / 'm13-inline-wrong-db'
        self._write_megaui_legacy(m13_root)
        sm.adopt(m13_root, lambda _vals, *, read_only: True, mode='megaui')
        m13_saved = sm.saved_values(m13_root)
        sm.atomic_write(
            m13_root / 'gateway.json',
            json.dumps({
                'services': {
                    'megaui-next': {
                        'environment': {
                            'DATABASE_URL': f'postgres://mega2:{sm.quote(m13_saved[sm.PG], safe="")}@postgres:5432/mega2',
                        }
                    }
                }
            }),
        )
        self.assertTrue(
            sm._compose_overlay_noncanonical(
                m13_root,
                ('postgres', 'rustfs', 'rustfs-init', 'mega2', 'megaui-next', 'megaui-collab', 'website-db-init'),
                allow_matching_adopted_inline=True,
                saved=m13_saved,
                has_complete_marker=True,
            )
        )
        with patch.object(sm, 'live_probe', side_effect=AssertionError('inline wrong DB must fail closed')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(m13_root, None, mode='megaui', action='keep')

        # M16: unexpected DB key outside EXPECTED_DB_BY_SERVICE_KEY in saved secrets -> CREDENTIAL_CONFLICT.
        for bad_file, bad_key, bad_db in (
            ('megaui-collab.env', 'DATABASE_URL', 'megaui'),
            ('mega2.env', 'DATABASE_URL', 'mega2'),
        ):
            m16_root = self.temp_root / f'm16-{bad_file}'
            m16_root.mkdir(mode=0o700, exist_ok=True)
            sm.ensure_project_secrets(m16_root, mode='megaui')
            s_vals = sm.saved_values(m16_root)
            existing_env = sm.read_env(m16_root / bad_file)
            existing_env[bad_key] = f'postgres://mega2:{sm.quote(s_vals[sm.PG], safe="")}@postgres:5432/{bad_db}'
            sm.atomic_write(
                m16_root / bad_file,
                ''.join(f'{k}={v}\n' for k, v in sorted(existing_env.items())),
            )
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._validate_saved_dsns(m16_root, s_vals)

    def test_dl33_r47_linux_first_adoption_dry_run_default_and_custom_port(self):
        # Codex & Claude R46 P1: top-level app.cli_main --dry-run and secrets_mgr.cli --dry-run
        # must derive Linux host-network endpoint 127.0.0.1:${ports.postgres} (not hardcoded postgres:5432).
        def make_linux_legacy(proj_name, port, *, with_saved_port=False):
            deploy_dir = self.temp_root / f'r47-linux-dry-{proj_name}-{port}-{int(with_saved_port)}'
            proj_root = deploy_dir / 'secrets' / proj_name
            proj_root.mkdir(parents=True, mode=0o700)
            compose_doc = {
                'services': {
                    'postgres': {
                        'image': 'postgres:18.7-alpine3.24',
                        'ports': [{'host_ip': '127.0.0.1', 'published': str(port), 'target': 5432, 'protocol': 'tcp'}],
                    },
                    'rustfs': {
                        'image': 'rustfs/rustfs:latest',
                        'environment': {'RUSTFS_ACCESS_KEY': 'acc-linux', 'RUSTFS_SECRET_KEY': 's3-linux'},
                    },
                    'rustfs-init': {
                        'image': 'rustfs/rustfs-init:latest',
                        'environment': {'RUSTFS_ACCESS_KEY': 'acc-linux', 'RUSTFS_SECRET_KEY': 's3-linux'},
                    },
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'network_mode': 'host',
                        'environment': {
                            'POSTGRES_PASSWORD': 'pg-linux',
                            'MEGA_DATABASE__DB_URL': f'postgres://mega2:pg-linux@127.0.0.1:{port}/mega2',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'acc-linux',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 's3-linux',
                        },
                    },
                },
            }
            compose_doc['services']['postgres']['environment'] = {'POSTGRES_PASSWORD': 'pg-linux'}
            del compose_doc['services']['mega2']['environment']['POSTGRES_PASSWORD']
            sm.atomic_write(proj_root / 'deploy-local.compose.yml', json.dumps(compose_doc))
            if with_saved_port:
                st = options_schema.load_state(environ={'MEGA2_DEPLOY_DIR': str(deploy_dir)})
                options_schema.apply_value(st, 'deployment.project_name', proj_name, 'tui', environ={})
                options_schema.apply_value(st, 'deployment.platform', 'linux', 'tui', environ={})
                options_schema.apply_value(st, 'ports.postgres', port, 'tui', environ={})
                options_schema.save_state(st, deploy_dir / 'deploy-state.json', environ={})
            return deploy_dir, proj_root, compose_doc

        def make_fake_quiet(proj_name, port):
            cid_map = {
                'postgres': 'cid-pg',
                'rustfs': 'cid-rustfs',
                'rustfs-init': 'cid-rinit',
                'mega2': 'cid-mega2',
            }
            env_map = {
                'cid-rustfs': ['RUSTFS_ACCESS_KEY=acc-linux', 'RUSTFS_SECRET_KEY=s3-linux'],
                'cid-rinit': ['RUSTFS_ACCESS_KEY=acc-linux', 'RUSTFS_SECRET_KEY=s3-linux'],
                'cid-mega2': [
                    'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-linux',
                    'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-linux',
                    f'MEGA_DATABASE__DB_URL=postgres://mega2:pg-linux@127.0.0.1:{port}/mega2',
                ],
            }

            def fake_quiet(cmd, payload='', env=None):
                if cmd[:3] == ['docker', 'ps', '-q']:
                    svc = cmd[-1].rsplit('=', 1)[1]
                    return cid_map[svc] + '\n'
                if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                    return json.dumps(env_map[cmd[4]])
                if cmd[:2] == ['docker', 'exec']:
                    if cmd[3] == 'cid-pg':
                        return pg_ok_row()
                    return ''
                raise AssertionError(f'unexpected quiet command: {cmd!r}')

            return fake_quiet

        # 1. Default Linux port 15433 succeeds on first-adoption --dry-run (app.cli_main and sm.cli) with zero writes.
        dep_15433, root_15433, _doc_15433 = make_linux_legacy('lxdef', 15433)
        before_15433 = {p.name: p.read_bytes() for p in root_15433.iterdir()}
        env_15433 = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.temp_root),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(dep_15433),
        }
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_fake_quiet('lxdef', 15433)):
            out_a, err_a = io.StringIO(), io.StringIO()
            rc_a = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxdef'],
                environ=env_15433, stdout=out_a, stderr=err_a,
            )
            self.assertEqual(rc_a, 0, err_a.getvalue())
            self.assertEqual({p.name: p.read_bytes() for p in root_15433.iterdir()}, before_15433)

            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_15433)}, clear=False), \
                    patch('sys.stdout', new_callable=io.StringIO):
                sm.cli(['--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxdef'])
            self.assertEqual({p.name: p.read_bytes() for p in root_15433.iterdir()}, before_15433)

        # 2. Custom ports.postgres=25433 (both CLI --set and saved deploy-state.json) succeeds with zero writes.
        for with_saved in (False, True):
            dep_25433, root_25433, _doc_25433 = make_linux_legacy('lxcust', 25433, with_saved_port=with_saved)
            before_25433 = {p.name: p.read_bytes() for p in root_25433.iterdir()}
            env_25433 = dict(env_15433, MEGA2_DEPLOY_DIR=str(dep_25433))
            extra_port_args = [] if with_saved else ['--set', 'ports.postgres=25433']
            with patch.object(sm, 'inspect_volumes', return_value=True), \
                    patch.object(sm, 'quiet', side_effect=make_fake_quiet('lxcust', 25433)):
                out_c, err_c = io.StringIO(), io.StringIO()
                rc_c = app.cli_main(
                    ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxcust', *extra_port_args],
                    environ=env_25433, stdout=out_c, stderr=err_c,
                )
                self.assertEqual(rc_c, 0, err_c.getvalue())
                self.assertEqual({p.name: p.read_bytes() for p in root_25433.iterdir()}, before_25433)

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_25433)}, clear=False), \
                        patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli(['--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxcust', *extra_port_args])
                self.assertEqual({p.name: p.read_bytes() for p in root_25433.iterdir()}, before_25433)

        # 3. Mismatched port or macOS platform refuses with CREDENTIAL_CONFLICT when legacy compose DSN differs from CLI target,
        # and refuses with LEGACY_AUTH_UNPROVEN when legacy compose matches CLI target while runtime service disagrees; zero writes in all cases.
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_fake_quiet('lxdef', 15433)):
            for mismatch_args in (
                ['--set', 'deployment.platform=linux', '--set', 'ports.postgres=25433'],
                ['--set', 'deployment.platform=macos'],
            ):
                out_m, err_m = io.StringIO(), io.StringIO()
                rc_m = app.cli_main(
                    ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=lxdef', *mismatch_args],
                    environ=env_15433, stdout=out_m, stderr=err_m,
                )
                self.assertEqual(rc_m, 2)
                self.assertEqual(json.loads(err_m.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')
                self.assertEqual({p.name: p.read_bytes() for p in root_15433.iterdir()}, before_15433)

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_15433)}, clear=False), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli(['--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=lxdef', *mismatch_args])
                self.assertEqual({p.name: p.read_bytes() for p in root_15433.iterdir()}, before_15433)

        # Runtime container port disagrees with matching file+CLI -> LEGACY_AUTH_UNPROVEN, zero writes.
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_fake_quiet('lxdef', 25433)):
            out_rt, err_rt = io.StringIO(), io.StringIO()
            rc_rt = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxdef'],
                environ=env_15433, stdout=out_rt, stderr=err_rt,
            )
            self.assertEqual(rc_rt, 2)
            self.assertEqual(json.loads(err_rt.getvalue())['error']['code'], 'LEGACY_AUTH_UNPROVEN')
            self.assertEqual({p.name: p.read_bytes() for p in root_15433.iterdir()}, before_15433)

        # 4. Codex R47 P1: inline mega2 MEGA_DATABASE__DB_URL overridden to 127.0.0.1:25433 while published/CLI/running service is 15433
        # MUST exit 2 with CREDENTIAL_CONFLICT and zero writes (and refuse inline adopted & finalize_staged mismatches).
        dep_cfl, root_cfl, doc_cfl = make_linux_legacy('lxcfl', 15433)
        doc_cfl['services']['mega2']['environment']['MEGA_DATABASE__DB_URL'] = 'postgres://mega2:pg-linux@127.0.0.1:25433/mega2'
        sm.atomic_write(root_cfl / 'deploy-local.compose.yml', json.dumps(doc_cfl))
        before_cfl = {p.name: p.read_bytes() for p in root_cfl.iterdir()}
        env_cfl = dict(env_15433, MEGA2_DEPLOY_DIR=str(dep_cfl))
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_fake_quiet('lxcfl', 15433)):
            out_cfl, err_cfl = io.StringIO(), io.StringIO()
            rc_cfl = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=lxcfl'],
                environ=env_cfl, stdout=out_cfl, stderr=err_cfl,
            )
            self.assertEqual(rc_cfl, 2)
            self.assertEqual(json.loads(err_cfl.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')
            self.assertEqual({p.name: p.read_bytes() for p in root_cfl.iterdir()}, before_cfl)

        # Inline adopted gateway.json port mismatch invalidates generation_complete and refuses CREDENTIAL_CONFLICT.
        ad_root = self.temp_root / 'r48-inline-adopted-port'
        ad_root.mkdir(mode=0o700)
        ad_env = sm.ensure_project_secrets(ad_root, mode='storage-only', address='127.0.0.1:15433', adopted=True)
        sm.atomic_write(ad_root / 'deploy-local.compose.yml', 'services:\n  mega2:\n    image: mega2:1\n')
        sm.atomic_write(
            ad_root / 'gateway.json',
            json.dumps({
                'services': {
                    'mega2': {
                        'environment': {
                            'MEGA_DATABASE__DB_URL': sm.pg_dsn(ad_env['postgres']['POSTGRES_PASSWORD'], 'mega2', '127.0.0.1:25433'),
                        }
                    }
                }
            }),
        )
        self.assertFalse(sm.generation_complete(ad_root, 'storage-only', address='127.0.0.1:15433'))
        with patch.object(sm, 'live_probe', side_effect=AssertionError('must fail closed before probe')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(ad_root, None, mode='storage-only', address='127.0.0.1:15433')

        # 5. Claude R47 P2-1: local_pg_address mirrors apply_stack exactly (Linux -> 127.0.0.1:${ports.postgres or 15433}, else postgres:5432),
        # and dry-run / real preflight+stage_candidate agree on bridge JSON shapes (min5432 refuses both, @postgres:5432 accepts both).
        self.assertEqual(sm.local_pg_address({'deployment.platform': 'linux', 'ports.postgres': 15433}, root_15433), '127.0.0.1:15433')
        self.assertEqual(sm.local_pg_address({'deployment.platform': 'macos', 'ports.postgres': 15433}, root_15433), 'postgres:5432')

        dep_min, root_min = (self.temp_root / 'r48-min5432-deploy'), (self.temp_root / 'r48-min5432-deploy' / 'secrets' / 'min5432')
        root_min.mkdir(parents=True, mode=0o700)
        min_doc = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'pg-linux'}},
                'rustfs': {'image': 'rustfs/rustfs:latest', 'environment': {'RUSTFS_ACCESS_KEY': 'acc-linux', 'RUSTFS_SECRET_KEY': 's3-linux'}},
                'rustfs-init': {'image': 'rustfs/rustfs-init:latest', 'environment': {'RUSTFS_ACCESS_KEY': 'acc-linux', 'RUSTFS_SECRET_KEY': 's3-linux'}},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:pg-linux@127.0.0.1:5432/mega2',
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'acc-linux',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 's3-linux',
                    },
                },
            }
        }
        sm.atomic_write(root_min / 'deploy-local.compose.yml', json.dumps(min_doc))
        before_min = {p.name: p.read_bytes() for p in root_min.iterdir()}
        env_min = dict(env_15433, MEGA2_DEPLOY_DIR=str(dep_min))
        min_model_path = self.temp_root / 'r48-min5432-model.json'
        min_model_path.write_text(json.dumps(min_doc), encoding='utf-8')
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_fake_quiet('min5432', 5432)):
            out_min, err_min = io.StringIO(), io.StringIO()
            rc_min = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=min5432'],
                environ=env_min, stdout=out_min, stderr=err_min,
            )
            self.assertEqual(rc_min, 2)
            self.assertEqual(json.loads(err_min.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.preflight([str(root_min), 'storage-only', '127.0.0.1:15433', 'keep', '', '', str(min_model_path)])
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.stage_candidate([
                    str(root_min), 'storage-only', '127.0.0.1:15433', 'keep', '', '',
                    str(min_model_path), str(self.temp_root / 'min-cand.json'), str(self.temp_root / 'min-stg'),
                ])
        self.assertEqual({p.name: p.read_bytes() for p in root_min.iterdir()}, before_min)

        # Positive bridge shape (@postgres:5432/mega2) on Linux accepts identically in dry-run and real preflight+stage_candidate.
        dep_br, root_br = (self.temp_root / 'r48-bridge-deploy'), (self.temp_root / 'r48-bridge-deploy' / 'secrets' / 'br5432')
        root_br.mkdir(parents=True, mode=0o700)
        br_doc = json.loads(json.dumps(min_doc))
        br_doc['services']['mega2']['environment']['MEGA_DATABASE__DB_URL'] = 'postgres://mega2:pg-linux@postgres:5432/mega2'
        sm.atomic_write(root_br / 'deploy-local.compose.yml', json.dumps(br_doc))
        env_br = dict(env_15433, MEGA2_DEPLOY_DIR=str(dep_br))
        br_model_path = self.temp_root / 'r48-br-model.json'
        br_model_path.write_text(json.dumps(br_doc), encoding='utf-8')
        def make_bridge_quiet():
            fq = make_fake_quiet('br5432', 5432)
            def _q(cmd, payload='', env=None):
                if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}'] and cmd[4] == 'cid-mega2':
                    return json.dumps([
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-linux',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-linux',
                        'MEGA_DATABASE__DB_URL=postgres://mega2:pg-linux@postgres:5432/mega2',
                    ])
                return fq(cmd, payload=payload, env=env)
            return _q
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=make_bridge_quiet()):
            out_br, err_br = io.StringIO(), io.StringIO()
            rc_br = app.cli_main(
                ['--non-interactive', '--dry-run', '--mode=storage-only', '--set', 'deployment.platform=linux', '--set', 'deployment.project_name=br5432'],
                environ=env_br, stdout=out_br, stderr=err_br,
            )
            self.assertEqual(rc_br, 0, err_br.getvalue())
            sm.preflight([str(root_br), 'storage-only', '127.0.0.1:15433', 'keep', '', '', str(br_model_path)])
            sm.stage_candidate([
                str(root_br), 'storage-only', '127.0.0.1:15433', 'keep', '', '',
                str(br_model_path), str(self.temp_root / 'br-cand.json'), str(self.temp_root / 'br-stg'),
            ])

    def test_dl33_r49_unmapped_inline_db_url_pair_refuses_first_adoption_and_keep(self):
        # Codex R48 P1-1: unmapped (service, key) DB URL pairs (expected_db is None) must refuse
        # CREDENTIAL_CONFLICT in both first inline adoption and matching-inline keep paths.
        saved = {sm.PG: 'old$%'}
        self.assertFalse(
            sm._inline_val_matches_saved(
                'DATABASE_URL',
                'postgres://mega2:old%24%25@postgres:5432/mega2',
                saved,
                service='mega2',
            )
        )
        self.assertFalse(
            sm._inline_val_matches_saved(
                'MEGA_DATABASE__DB_URL',
                'postgres://mega2:old%24%25@postgres:5432/megaui',
                saved,
                service='megaui-next',
            )
        )

        # 1. First adoption with services.mega2.environment.DATABASE_URL -> CREDENTIAL_CONFLICT before probe.
        sm.atomic_write(
            self.root / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    environment:\n      DATABASE_URL: "postgres://mega2:old%24%25@postgres:5432/unrelated"\n',
        )
        before_first = self.snapshot()
        for dry in (False, True):
            with self.subTest(first_adopt_dry_run=dry):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.adopt(self.root, self.probe, dry_run=dry)
                self.assertEqual(self.calls, [])
                self.assertFalse(list(self.root.glob('*.env')))
                self.assertEqual(self.snapshot(), before_first)

        # 2. Subsequent keep on an adopted root with unmapped inline DATABASE_URL -> CREDENTIAL_CONFLICT,
        # zero .env writes, unchanged source bytes (both real and dry-run).
        for bad_db in ('unrelated', 'mega2'):
            keep_root = self.temp_root / f'r49-keep-unmapped-{bad_db}'
            keep_root.mkdir(mode=0o700)
            sm.atomic_write(
                keep_root / 'deploy-local.compose.yml',
                'services:\n  mega2:\n    environment:\n      MEGA_DATABASE__DB_URL: "postgres://mega2:old%24%25@postgres:5432/mega2"\n',
            )
            sm.atomic_write(
                keep_root / 'gateway.json',
                json.dumps({'services': {'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'key', 'RUSTFS_SECRET_KEY': 'old-s3'}}}}),
            )
            sm.atomic_write(keep_root / 'rustfs-secret', 'old-s3\n')
            sm.adopt(keep_root, lambda _vals, *, read_only: True, mode='storage-only')
            keep_saved = sm.saved_values(keep_root)
            sm.atomic_write(
                keep_root / 'gateway.json',
                json.dumps({
                    'services': {
                        'mega2': {
                            'environment': {
                                'DATABASE_URL': f'postgres://mega2:{sm.quote(keep_saved[sm.PG], safe="")}@postgres:5432/{bad_db}',
                            }
                        }
                    }
                }),
            )
            self.assertFalse(sm.generation_complete(keep_root, 'storage-only'))
            before_keep = {p.name: p.read_bytes() for p in keep_root.iterdir()}
            for dry in (False, True):
                with self.subTest(keep_bad_db=bad_db, dry_run=dry):
                    with patch.object(sm, 'live_probe', side_effect=AssertionError('unmapped inline DB pair must fail closed')), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.adopt(keep_root, None, mode='storage-only', action='keep', dry_run=dry)
                    self.assertEqual({p.name: p.read_bytes() for p in keep_root.iterdir()}, before_keep)

    def test_dl33_r49_managed_push_token_interrupted_keep_offline_recovery(self):
        # Codex R48 P2-1: interrupted managed keep with a verified regular gateway/push-token
        # recovers offline in both stopped and running states, while modified/unrecorded/symlinked
        # push-token fails closed.
        for stack_state in ('stopped', 'running'):
            with self.subTest(managed_keep_push_token=stack_state):
                state_dir = self.temp_root / f'r49-pt-keep-{stack_state}'
                gw_dir = state_dir / 'secrets' / 'alpha'
                gw_dir.mkdir(parents=True, mode=0o700)
                tmp_dir = self.temp_root / f'r49-pt-tmp-{stack_state}'
                tmp_dir.mkdir(mode=0o700)
                (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                bin_dir = tmp_dir / 'bin'
                bin_dir.mkdir(mode=0o700)
                vol_flag = tmp_dir / 'volume_exists'
                if stack_state == 'running':
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{vol_flag}" ]]; then\n'
                        '  if [[ "$1" == "ps" ]]; then\n'
                        '    echo "alpha-postgres-1"\n'
                        '    exit 0\n'
                        '  fi\n'
                        '  if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
                        '    echo "alpha_mega2-postgres"\n'
                        '    exit 0\n'
                        '  fi\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                else:
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        '  echo \'{"services":{"postgres":{"image":"postgres:18.7-alpine3.24"},"redis":{"image":"redis:8.10.1-alpine3.23"},"rustfs":{"image":"rustfs/rustfs:1.0.7"},"rustfs-init":{"image":"rustfs/rc:v0.1.38"},"mega2":{"image":"genedna/mega2:latest"}}}\'\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{vol_flag}" && "$1" == "volume" && "$2" == "ls" ]]; then\n'
                        '  echo "alpha_mega2-postgres"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                (bin_dir / 'docker').chmod(0o700)
                hdr_base = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{REPO_ROOT / 'linux-storage-only-compose.yml'}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="local"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
"""
                proc_init = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="create"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
                pt_bytes = ('a' * 64 + '\n').encode('utf-8')
                sm.atomic_write(gw_dir / 'push-token', pt_bytes)
                vol_flag.write_text('1', encoding='utf-8')
                init_pg = sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD']

                kill_keep_script = hdr_base + """
VOLUME_ACTION="keep"
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {
  orig_dl_credentials "$@"
  local rc=$?
  if [[ "$1" == "commit-staged" && "$rc" -eq 0 ]]; then
    kill -9 $$
  fi
  return "$rc"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
                proc_kill = subprocess.run(['bash', '-c', kill_keep_script], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_kill.returncode, 0)
                gen_raw = sm.read_private_bytes(gw_dir / sm.GENERATION_FILE)
                gen_pend = json.loads(gen_raw.decode('utf-8'))
                self.assertIs(gen_pend['complete'], False)
                self.assertIs(gen_pend['publication_pending'], True)
                self.assertFalse(bool(gen_pend.get('adopted')))
                self.assertEqual(gen_pend.get('managed_push_token_sha256'), hashlib.sha256(pt_bytes).hexdigest())
                self.assertTrue(sm.generation_complete(gw_dir, 'storage-only'))

                # Modified push-token fails closed and does not recover offline.
                sm.atomic_write(gw_dir / 'push-token', 'b' * 64 + '\n')
                self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
                proc_mod = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_mod.returncode, 0)

                # Symlinked push-token fails closed.
                (gw_dir / 'push-token').unlink()
                symlink_target = tmp_dir / 'pt-target'
                symlink_target.write_text('a' * 64 + '\n', encoding='utf-8')
                (gw_dir / 'push-token').symlink_to(symlink_target)
                self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
                proc_sym = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_sym.returncode, 0)

                # Unrecorded push-token (missing managed_push_token_sha256) fails closed.
                (gw_dir / 'push-token').unlink()
                sm.atomic_write(gw_dir / 'push-token', pt_bytes)
                unrec_doc = dict(gen_pend)
                unrec_doc.pop('managed_push_token_sha256', None)
                sm.atomic_write(gw_dir / sm.GENERATION_FILE, json.dumps(unrec_doc) + '\n')
                self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
                proc_unrec = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertNotEqual(proc_unrec.returncode, 0)

                # Restore matching recorded digest + valid regular push-token -> recovers offline cleanly.
                sm.atomic_write(gw_dir / sm.GENERATION_FILE, gen_raw)
                self.assertTrue(sm.generation_complete(gw_dir, 'storage-only'))
                proc_ok = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
                gen_done = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                self.assertIs(gen_done['complete'], True)
                self.assertNotIn('publication_pending', gen_done)
                self.assertNotIn('managed_push_token_sha256', gen_done)
                self.assertFalse(bool(gen_done.get('adopted')))
                self.assertEqual((gw_dir / 'push-token').read_bytes(), pt_bytes)
                self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], init_pg)

    def test_dl33_r49_non_derived_secrets_dir_refused_and_unset_recovers(self):
        # Claude R48 P2-2: non-derived paths.secrets_dir is refused with UNSAFE_PATH (exit 2)
        # across --print-config / config show / --dry-run, and --unset paths.secrets_dir restores rc 0.
        deploy_dir = self.temp_root / 'r49-secrets-dir'
        custom_dir = self.temp_root / 'custom-secrets'
        env = {
            'PATH': os.environ['PATH'],
            'HOME': str(self.temp_root),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }
        for argv in (
            ['--set', f'paths.secrets_dir={custom_dir}', '--print-config'],
            ['config', 'show', '--set', f'paths.secrets_dir={custom_dir}'],
            ['--set', f'paths.secrets_dir={custom_dir}', '--dry-run'],
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                rc = app.cli_main(argv, environ=env, stdout=out, stderr=err)
                self.assertEqual(rc, 2)
                payload = json.loads(err.getvalue())
                self.assertEqual(payload['error']['code'], 'UNSAFE_PATH')
                self.assertEqual(payload['error'].get('key'), 'paths.secrets_dir')
                self.assertFalse(custom_dir.exists())
                self.assertFalse(deploy_dir.exists())

        # Saved legacy override in deploy-state.json fails closed until --unset paths.secrets_dir clears it.
        deploy_dir.mkdir(parents=True, mode=0o700)
        state_path = deploy_dir / 'deploy-state.json'
        st = options_schema.load_state(environ=env)
        options_schema.apply_value(st, 'paths.secrets_dir', str(custom_dir), 'tui', environ=env)
        options_schema.save_state(st, state_path, environ=env)
        out_saved, err_saved = io.StringIO(), io.StringIO()
        rc_saved = app.cli_main(['--print-config'], environ=env, stdout=out_saved, stderr=err_saved)
        self.assertEqual(rc_saved, 2)
        self.assertEqual(json.loads(err_saved.getvalue())['error']['code'], 'UNSAFE_PATH')

        out_unset, err_unset = io.StringIO(), io.StringIO()
        rc_unset = app.cli_main(['--unset', 'paths.secrets_dir', '--print-config'], environ=env, stdout=out_unset, stderr=err_unset)
        self.assertEqual(rc_unset, 0, err_unset.getvalue())
        doc_unset = json.loads(out_unset.getvalue())
        self.assertEqual(doc_unset['values']['paths.secrets_dir'], str(deploy_dir / 'secrets' / 'mega2'))

    def test_dl33_r50_live_probe_non_loopback_address_rejects_loopback_dsn(self):
        # Codex R50 P1-1: non-loopback address='postgres:5432' must NOT let bridged
        # containers match loopback DSNs (127.0.0.1:5432, localhost:5432, [::1]:5432).
        self.assertTrue(
            sm.local_dsn_matches('postgres://mega2:pg-good@postgres:5432/megaui', 'pg-good', address='postgres:5432', database='megaui')
        )
        for bad_host in ('127.0.0.1', 'localhost', '[::1]'):
            self.assertFalse(
                sm.local_dsn_matches(f'postgres://mega2:pg-good@{bad_host}:5432/megaui', 'pg-good', address='postgres:5432', database='megaui'),
                bad_host,
            )

        vals = {
            sm.PG: 'pg-good',
            sm.ACCESS: 'acc-good',
            sm.S3: 's3-good',
            sm.ADMIN: 'adm-good',
            sm.AUTH: 'auth-good',
            sm.MAIL: 'mail-good',
            sm.COLLAB: 'collab-good',
        }
        cid_map = {
            'rustfs': 'cid-rustfs',
            'rustfs-init': 'cid-rinit',
            'mega2': 'cid-mega2',
            'megaui-next': 'cid-next',
            'megaui-collab': 'cid-collab',
        }
        for bad_next_dsn in (
            'postgres://mega2:pg-good@127.0.0.1:5432/megaui',
            'postgres://mega2:pg-good@localhost:5432/megaui',
            'postgres://mega2:pg-good@[::1]:5432/megaui',
        ):
            with self.subTest(bad_next_dsn=bad_next_dsn):
                env_map = {
                    'cid-rustfs': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
                    'cid-rinit': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
                    'cid-mega2': [
                        'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-good',
                        'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-good',
                        'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm-good',
                        'MEGA_DATABASE__DB_URL=postgres://mega2:pg-good@postgres:5432/mega2',
                    ],
                    'cid-next': [
                        'BETTER_AUTH_SECRET=auth-good',
                        'MEGA2_INTERNAL_ADMIN_BEARER=adm-good',
                        'MEGA_COLLAB_INTERNAL_TOKEN=collab-good',
                        'MEGA2_INTERNAL_MAIL_BEARER=mail-good',
                        'S3_ACCESS_KEY_ID=acc-good',
                        'S3_ACCESS_KEY_SECRET=s3-good',
                        f'DATABASE_URL={bad_next_dsn}',
                    ],
                    'cid-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab-good'],
                }

                def fake_quiet(cmd, payload='', env=None):
                    if cmd[:3] == ['docker', 'ps', '-q']:
                        svc = cmd[-1].rsplit('=', 1)[1]
                        return cid_map[svc] + '\n'
                    if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                        return json.dumps(env_map[cmd[4]])
                    if cmd[:2] == ['docker', 'exec']:
                        return ''
                    raise AssertionError(f'unexpected quiet command: {cmd!r}')

                with patch.object(sm, '_verify_pg_auth', return_value=True), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet):
                    self.assertFalse(sm.live_probe('proj-next-dsn', vals, read_only=True, address='postgres:5432'))

    def test_dl33_r50_finalize_staged_refuses_active_env_byte_drift(self):
        # Codex R50 P1-2: commit-staged --pending records per-file active .env sha256 digests,
        # and both finalize_staged and generation_complete refuse any post-commit .env drift
        # (including single-service BETTER_AUTH_SECRET drift in megaui-next.env).
        root = self.temp_root / 'r50-env-drift'
        root.mkdir(mode=0o700)
        svcs = (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES)
        model_path = self.temp_root / 'r50-env-drift-model.json'
        model_path.write_text(json.dumps({'services': {s: {'image': f'{s}:1'} for s in svcs}}), encoding='utf-8')
        staged_compose = self.temp_root / 'r50-env-drift-staged.json'
        stage_dir = self.temp_root / 'r50-env-drift-stg'
        args = [str(root), 'megaui', 'postgres:5432', 'create', '', '', str(model_path), str(staged_compose), str(stage_dir)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate(args)
            sm.commit_staged([*args, '--pending'])
        ovr_path = root / 'deploy-local.compose.yml'
        sm.atomic_write(ovr_path, staged_compose.read_text(encoding='utf-8'))

        gen_pend = json.loads(sm.read_private(root / sm.GENERATION_FILE))
        self.assertIn('pending_env_sha256', gen_pend)
        self.assertEqual(set(gen_pend['pending_env_sha256']), set(gen_pend['files']))
        self.assertTrue(sm.generation_complete(root, 'megaui'))

        p = root / 'megaui-next.env'
        old = sm.read_private(p)
        new = ''.join(
            'BETTER_AUTH_SECRET=fixture-replacement\n' if line.startswith('BETTER_AUTH_SECRET=') else line
            for line in old.splitlines(keepends=True)
        )
        self.assertNotEqual(new, old)
        sm.atomic_write(p, new)
        self.assertFalse(sm.generation_complete(root, 'megaui'))
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.finalize_staged([str(root), 'megaui', str(ovr_path)])
        gen_still = json.loads(sm.read_private(root / sm.GENERATION_FILE))
        self.assertIs(gen_still['complete'], False)
        self.assertIs(gen_still['publication_pending'], True)

        # Restoring original bytes allows finalize_staged to succeed and clears pending digests.
        sm.atomic_write(p, old)
        self.assertTrue(sm.generation_complete(root, 'megaui'))
        sm.finalize_staged([str(root), 'megaui', str(ovr_path)])
        gen_done = json.loads(sm.read_private(root / sm.GENERATION_FILE))
        self.assertIs(gen_done['complete'], True)
        self.assertNotIn('pending_env_sha256', gen_done)

    def test_dl33_r50_external_interrupted_keep_recovery_storage_only_and_megaui(self):
        # Claude R50 P2-1: real ACCESS="external" kill -9 right after commit-staged --pending
        # recovers cleanly on keep retry for BOTH storage-only and megaui (stopped & running),
        # while tampered/symlinked/unrecorded gateway key files fail closed.
        for layout_mode in ('storage', 'megaui'):
            sm_mode = 'megaui' if layout_mode == 'megaui' else 'storage-only'
            base_svcs = {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': [{'host_ip': '127.0.0.1', 'published': 15433, 'target': 5432, 'protocol': 'tcp'}]},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'network_mode': 'host',
                    'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    'environment': {'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://127.0.0.1:7001'},
                },
            }
            if layout_mode == 'megaui':
                base_svcs.update({
                    'website-db-init': {'image': 'genedna/megaui-db-init:latest', 'network_mode': 'host'},
                    'megaui-collab': {'image': 'genedna/megaui-collab:latest', 'network_mode': 'host', 'environment': {'MEGA_COLLAB_BIND': '127.0.0.1', 'MEGA_COLLAB_PORT': '7002'}},
                    'megaui-next': {'image': 'genedna/megaui:latest', 'network_mode': 'host', 'environment': {'HOSTNAME': '127.0.0.1', 'PORT': '7001'}},
                })
                # DL-08: an external-access MegaUI stack must render final Cedar
                # enforcement, and enforce requires the review push policy.
                base_svcs['mega2']['environment']['MEGA_CEDAR__ENFORCEMENT'] = 'enforce'
                base_svcs['mega2']['environment']['MEGA_MONOREPO__PUSH_POLICY'] = 'review'
                ephemeral_keys = ('rustfs-secret', 'admin-token', 'auth-secret', 'collab-token', 'mail-token')
            else:
                ephemeral_keys = ('rustfs-secret',)
            compose_json = json.dumps({'services': base_svcs})
            compose_tpl = REPO_ROOT / ('linux-megaui-compose.yml' if layout_mode == 'megaui' else 'linux-storage-only-compose.yml')

            for stack_state in ('stopped', 'running'):
                with self.subTest(layout=layout_mode, stack_state=stack_state):
                    state_dir = self.temp_root / f'r50-ext-{layout_mode}-{stack_state}'
                    gw_dir = state_dir / 'secrets' / 'alpha'
                    gw_dir.mkdir(parents=True, mode=0o700)
                    tmp_dir = self.temp_root / f'r50-ext-tmp-{layout_mode}-{stack_state}'
                    tmp_dir.mkdir(mode=0o700)
                    (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
                    bin_dir = tmp_dir / 'bin'
                    bin_dir.mkdir(mode=0o700)
                    vol_flag = tmp_dir / 'volume_exists'
                    ps_line = '  if [[ "$1" == "ps" ]]; then\n    echo "alpha-postgres-1"\n    exit 0\n  fi\n' if stack_state == 'running' else ''
                    (bin_dir / 'docker').write_text(
                        '#!/usr/bin/env bash\n'
                        'if [[ "$*" == *"--format json"* ]]; then\n'
                        f'  cat <<\'JSON\'\n{compose_json}\nJSON\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{vol_flag}" ]]; then\n'
                        + ps_line +
                        '  if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
                        '    echo "alpha_mega2-postgres"\n'
                        '    exit 0\n'
                        '  fi\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (bin_dir / 'docker').chmod(0o700)
                    hdr_base = f"""
set -euo pipefail
export PATH="{bin_dir}:$PATH"
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; AUTHORITY_ROOT="{gw_dir}"; GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"; COMPOSE_FILE="{compose_tpl}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="{layout_mode}"; ACCESS="external"
BIND_IP="192.0.2.10"; DOMAIN="workspace.mega2.internal"; GW_WEB=8443; GW_GIT=9443; GW_S3=10443; GW_SSH=""
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
"""
                    proc_init = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="create"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
                    for ek in ephemeral_keys:
                        self.assertFalse((gw_dir / ek).exists())
                    vol_flag.write_text('1', encoding='utf-8')
                    init_pg = sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD']
                    init_pt = (gw_dir / 'push-token').read_bytes() if layout_mode == 'storage' else None

                    kill_keep_script = hdr_base + """
VOLUME_ACTION="keep"
eval "orig_$(declare -f dl_credentials)"
dl_credentials() {
  orig_dl_credentials "$@"
  local rc=$?
  if [[ "$1" == "commit-staged" && "$rc" -eq 0 ]]; then
    kill -9 $$
  fi
  return "$rc"
}
ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack
"""
                    proc_kill = subprocess.run(['bash', '-c', kill_keep_script], capture_output=True, text=True, check=False)
                    self.assertNotEqual(proc_kill.returncode, 0)
                    gen_raw = sm.read_private_bytes(gw_dir / sm.GENERATION_FILE)
                    gen_pend = json.loads(gen_raw.decode('utf-8'))
                    self.assertIs(gen_pend['complete'], False)
                    self.assertIs(gen_pend['publication_pending'], True)
                    self.assertFalse(bool(gen_pend.get('adopted')))
                    recorded_gw = gen_pend.get('managed_gateway_keys_sha256')
                    self.assertIsInstance(recorded_gw, dict)
                    self.assertEqual(set(recorded_gw), set(ephemeral_keys))
                    for ek in ephemeral_keys:
                        self.assertEqual(recorded_gw[ek], hashlib.sha256((gw_dir / ek).read_bytes()).hexdigest())
                    if layout_mode == 'storage':
                        self.assertEqual(gen_pend.get('managed_push_token_sha256'), hashlib.sha256(init_pt).hexdigest())
                    self.assertTrue(sm.generation_complete(gw_dir, sm_mode))

                    # Tampered rustfs-secret fails closed.
                    orig_rfs_bytes = (gw_dir / 'rustfs-secret').read_bytes()
                    sm.atomic_write(gw_dir / 'rustfs-secret', 'c' * 64 + '\n')
                    self.assertFalse(sm.generation_complete(gw_dir, sm_mode))
                    proc_tamper = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertNotEqual(proc_tamper.returncode, 0)

                    # Symlinked rustfs-secret fails closed.
                    (gw_dir / 'rustfs-secret').unlink()
                    sym_target = tmp_dir / 'rfs-sym-target'
                    sym_target.write_bytes(orig_rfs_bytes)
                    (gw_dir / 'rustfs-secret').symlink_to(sym_target)
                    self.assertFalse(sm.generation_complete(gw_dir, sm_mode))
                    proc_sym = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertNotEqual(proc_sym.returncode, 0)

                    # Unrecorded rustfs-secret (stripped from managed_gateway_keys_sha256) fails closed.
                    (gw_dir / 'rustfs-secret').unlink()
                    sm.atomic_write(gw_dir / 'rustfs-secret', orig_rfs_bytes)
                    unrec_doc = json.loads(gen_raw.decode('utf-8'))
                    unrec_doc.pop('managed_gateway_keys_sha256', None)
                    sm.atomic_write(gw_dir / sm.GENERATION_FILE, json.dumps(unrec_doc) + '\n')
                    self.assertFalse(sm.generation_complete(gw_dir, sm_mode))
                    proc_unrec = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertNotEqual(proc_unrec.returncode, 0)

                    # Restore generation doc and retry keep -> recovers cleanly offline/running!
                    sm.atomic_write(gw_dir / sm.GENERATION_FILE, gen_raw)
                    self.assertTrue(sm.generation_complete(gw_dir, sm_mode))
                    proc_ok = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
                    gen_done = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                    self.assertIs(gen_done['complete'], True)
                    self.assertNotIn('publication_pending', gen_done)
                    self.assertNotIn('pending_env_sha256', gen_done)
                    self.assertNotIn('managed_push_token_sha256', gen_done)
                    self.assertNotIn('managed_gateway_keys_sha256', gen_done)
                    self.assertFalse(bool(gen_done.get('adopted')))
                    for ek in ephemeral_keys:
                        self.assertFalse((gw_dir / ek).exists())
                    if layout_mode == 'storage':
                        self.assertEqual((gw_dir / 'push-token').read_bytes(), init_pt)
                    self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], init_pg)

                    # Also verify recovery if crash happened after rm -f (ephemeral keys absent) so gateway_overlay recreates them.
                    proc_kill2 = subprocess.run(['bash', '-c', kill_keep_script], capture_output=True, text=True, check=False)
                    self.assertNotEqual(proc_kill2.returncode, 0)
                    for ek in ephemeral_keys:
                        (gw_dir / ek).unlink(missing_ok=True)
                    proc_ok2 = subprocess.run(['bash', '-c', hdr_base + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'], capture_output=True, text=True, check=False)
                    self.assertEqual(proc_ok2.returncode, 0, proc_ok2.stderr)
                    gen_done2 = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                    self.assertIs(gen_done2['complete'], True)
                    self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], init_pg)

                    # Claude R50 P2-1 (N28): after crash in storage mode, recreating push-token with
                    # ignore_files={'push-token'} passes generation_complete, ensure_project_secrets, and stage_candidate/commit/finalize.
                    if layout_mode == 'storage':
                        proc_kill_pt = subprocess.run(['bash', '-c', kill_keep_script], capture_output=True, text=True, check=False)
                        self.assertNotEqual(proc_kill_pt.returncode, 0)
                        (gw_dir / 'push-token').unlink()
                        new_pt_bytes = ('d' * 64 + '\n').encode('utf-8')
                        sm.atomic_write(gw_dir / 'push-token', new_pt_bytes)
                        self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
                        self.assertTrue(sm.generation_complete(gw_dir, 'storage-only', ignore_files={'push-token'}))
                        with patch.object(sm, 'live_probe', side_effect=AssertionError('must recover offline with ignore_files')):
                            kept_pt = sm.ensure_project_secrets(gw_dir, mode='storage-only', existing=True, ignore_files={'push-token'})
                        self.assertEqual(kept_pt['postgres']['POSTGRES_PASSWORD'], init_pg)
                        pt_model_file = tmp_dir / 'pt-n28-model.json'
                        pt_model_file.write_text(compose_json, encoding='utf-8')
                        pt_cand = tmp_dir / 'pt-n28-cand.json'
                        pt_stg_dir = tmp_dir / 'pt-n28-stg'
                        pt_args = [str(gw_dir), 'storage-only', '127.0.0.1:15433', 'keep', '', '', str(pt_model_file), str(pt_cand), str(pt_stg_dir)]
                        with patch.dict(os.environ, {'DL_IGNORE_LEGACY_FILES': 'push-token'}, clear=False), \
                                patch.object(sm, 'inspect_volumes', return_value=True), \
                                patch.object(sm, 'live_probe', side_effect=AssertionError('must recover offline with ignore_files')):
                            sm.stage_candidate(pt_args)
                            sm.commit_staged([*pt_args, '--pending'])
                        sm.atomic_write(gw_dir / 'deploy-local.compose.yml', pt_cand.read_text(encoding='utf-8'))
                        sm.finalize_staged([str(gw_dir), 'storage-only', str(gw_dir / 'deploy-local.compose.yml')])
                        gen_done_pt = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
                        self.assertIs(gen_done_pt['complete'], True)
                        self.assertEqual((gw_dir / 'push-token').read_bytes(), new_pt_bytes)
                        self.assertEqual(sm.read_env(gw_dir / 'postgres.env')['POSTGRES_PASSWORD'], init_pg)

    def test_dl33_r50_mixed_loopback_ports_refused_with_zero_writes(self):
        # Claude R50 P2-2: mixed loopback ports across megaui service .env files
        # (e.g. 127.0.0.1:15433 vs 127.0.0.1:25433 in website-db-init.env) must refuse
        # CREDENTIAL_CONFLICT with zero writes (killing mutant P14).
        root = self.temp_root / 'r50-mixed-loopback-ports'
        root.mkdir(mode=0o700)
        creds = sm.ensure_project_secrets(root, mode='megaui', address='127.0.0.1:15433')
        pg_pw = creds['postgres']['POSTGRES_PASSWORD']
        init_env = dict(creds['website-db-init'])
        init_env['DATABASE_URL'] = sm.pg_dsn(pg_pw, 'megaui', '127.0.0.1:25433')
        sm.atomic_write(root / 'website-db-init.env', ''.join(f'{k}={v}\n' for k, v in sorted(init_env.items())))
        before = {p.name: p.read_bytes() for p in sorted(root.iterdir())}
        for addr in ('127.0.0.1:15433', None):
            with self.subTest(address=addr):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.ensure_project_secrets(root, mode='megaui', existing=True, address=addr)
                self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before)

    def test_dl33_r51_nonstandard_data_binds_refuse_regenerate_with_zero_writes(self):
        # Codex R50 P1-1: nonstandard writable bind mounts (MEGA_BASE_DIR=/srv/mega2,
        # redis-server --dir /srv/redis, or unclassified writable bind dirs) must NOT
        # be skipped as empty storage during --regenerate-secrets.
        cases = (
            (
                'mega2_base_dir_dict',
                {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'environment': {
                                'MEGA_BASE_DIR': '/srv/mega2',
                                'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2',
                            },
                            'volumes': [{'type': 'bind', 'source': '{DATA_DIR}', 'target': '/srv/mega2'}],
                        },
                    },
                    'volumes': {'pg_data': {}},
                },
            ),
            (
                'mega2_base_dir_list_str_mount',
                {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'environment': [
                                'MEGA_BASE_DIR=/srv/mega2',
                                'MEGA_DATABASE__DB_URL=postgres://mega2:x@postgres:5432/mega2',
                            ],
                            'volumes': ['{DATA_DIR}:/srv/mega2'],
                        },
                    },
                    'volumes': {'pg_data': {}},
                },
            ),
            (
                'redis_dir_list',
                {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'redis': {
                            'image': 'redis:8.10.1-alpine3.23',
                            'command': ['redis-server', '--dir', '/srv/redis'],
                            'volumes': [{'type': 'bind', 'source': '{DATA_DIR}', 'target': '/srv/redis'}],
                        },
                        'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                    },
                    'volumes': {'pg_data': {}},
                },
            ),
            (
                'redis_dir_string',
                {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'redis': {
                            'image': 'redis:8.10.1-alpine3.23',
                            'command': 'redis-server --dir /srv/redis',
                            'volumes': ['{DATA_DIR}:/srv/redis:rw'],
                        },
                        'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                    },
                    'volumes': {'pg_data': {}},
                },
            ),
            (
                'mega2_unclassified_writable_bind',
                {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                            'volumes': [{'type': 'bind', 'source': '{DATA_DIR}', 'target': '/srv/custom-data'}],
                        },
                    },
                    'volumes': {'pg_data': {}},
                },
            ),
        )
        for label, tmpl in cases:
            with self.subTest(case=label):
                deploy_dir = self.temp_root / f'r51-p11-{label}'
                proj_root = deploy_dir / 'secrets' / 'demo'
                proj_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(proj_root, mode='storage-only')
                before = {p.name: p.read_bytes() for p in sorted(proj_root.iterdir()) if p.name != 'install.lock'}
                data_dir = self.temp_root / f'r51-p11-data-{label}'
                data_dir.mkdir(mode=0o700)
                (data_dir / 'payload.dat').write_bytes(b'persisted-state')
                model = json.loads(json.dumps(tmpl).replace('{DATA_DIR}', str(data_dir)))
                custom_compose = self.temp_root / f'r51-p11-{label}.yml'
                custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

                def fake_quiet(command, payload='', _model=model):
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        return json.dumps(_model)
                    if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {command}')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet):
                    for dry in (True, False):
                        extra = ['--dry-run'] if dry else []
                        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                            sm.cli([
                                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                                '--set', f'compose.file={custom_compose}',
                                '--regenerate-secrets', *extra,
                            ])
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in sorted(proj_root.iterdir()) if p.name != 'install.lock'},
                            before,
                        )

        # Positive controls: read-only bind or genuinely empty bind dir at /srv/mega2 allows regeneration.
        for ctrl_label, is_ro, populate in (('readonly_bind', True, True), ('empty_bind', False, False)):
            with self.subTest(control=ctrl_label):
                dep_c = self.temp_root / f'r51-p11-ctrl-{ctrl_label}'
                proj_c = dep_c / 'secrets' / 'demo'
                proj_c.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(proj_c, mode='storage-only')
                old_pw = sm.read_env(proj_c / 'postgres.env')['POSTGRES_PASSWORD']
                c_dir = self.temp_root / f'r51-p11-cdir-{ctrl_label}'
                c_dir.mkdir(mode=0o700)
                if populate:
                    (c_dir / 'seed.txt').write_text('seed', encoding='utf-8')
                env_dict = {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}
                if not is_ro:
                    env_dict['MEGA_BASE_DIR'] = '/srv/mega2'
                ctrl_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'environment': env_dict,
                            'volumes': [{'type': 'bind', 'source': str(c_dir), 'target': '/srv/mega2', 'read_only': is_ro}],
                        },
                    },
                    'volumes': {'pg_data': {}},
                }
                ctrl_compose = self.temp_root / f'r51-p11-ctrl-{ctrl_label}.yml'
                ctrl_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

                def fake_quiet_ctrl(command, payload='', _model=ctrl_model):
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        return json.dumps(_model)
                    if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {command}')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_c)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet_ctrl):
                    sm.cli([
                        '--non-interactive', '--mode=storage-only', '-p', 'demo',
                        '--set', f'compose.file={ctrl_compose}',
                        '--regenerate-secrets',
                    ])
                self.assertNotEqual(sm.read_env(proj_c / 'postgres.env')['POSTGRES_PASSWORD'], old_pw)

    def test_dl33_r51_published_ports_non_loopback_address_rejects_loopback_dsn(self):
        # Claude R50 P2-1 (N03): _validate_saved_dsns published_ports branch with non-loopback address='postgres:5432'
        # must reject loopback mega2.env DSN (@127.0.0.1:15433/mega2) with CREDENTIAL_CONFLICT and zero writes,
        # while accepting @postgres:5432/mega2 as positive control.
        for mode_name in ('storage-only', 'megaui'):
            with self.subTest(mode=mode_name):
                root = self.temp_root / f'r51-n03-{mode_name}'
                root.mkdir(mode=0o700)
                svcs = list(sm.CORE_SERVICES) + (list(sm.MEGAUI_SERVICES) if mode_name == 'megaui' else [])
                model = {
                    'services': {
                        s: (
                            {
                                'image': 'postgres:18.7-alpine3.24',
                                'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'target': 5432, 'published': '15433', 'protocol': 'tcp'}],
                            }
                            if s == 'postgres'
                            else {'image': f'{s}:1'}
                        )
                        for s in svcs
                    }
                }
                model_path = self.temp_root / f'r51-n03-{mode_name}-model.json'
                model_path.write_text(json.dumps(model), encoding='utf-8')
                staged_compose = self.temp_root / f'r51-n03-{mode_name}-staged.json'
                stage_dir = self.temp_root / f'r51-n03-{mode_name}-stg'
                args = [str(root), mode_name, 'postgres:5432', 'create', '', '', str(model_path), str(staged_compose), str(stage_dir)]
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.stage_candidate(args)
                    sm.commit_staged([*args, '--pending'])
                ovr_path = root / 'deploy-local.compose.yml'
                sm.atomic_write(ovr_path, staged_compose.read_text(encoding='utf-8'))
                sm.finalize_staged([str(root), mode_name, str(ovr_path), 'postgres:5432'])

                # Positive control: canonical @postgres:5432/mega2 succeeds on ensure_project_secrets and stage_candidate keep.
                ok_env = sm.ensure_project_secrets(root, mode=mode_name, existing=True, address='postgres:5432')
                self.assertIn('@postgres:5432/mega2', ok_env['mega2']['MEGA_DATABASE__DB_URL'])
                keep_args = [
                    str(root), mode_name, 'postgres:5432', 'keep', '', '',
                    str(model_path), str(self.temp_root / f'r51-n03-{mode_name}-keep-ok.json'),
                    str(self.temp_root / f'r51-n03-{mode_name}-keep-ok-stg'),
                ]
                with patch.object(sm, 'inspect_volumes', return_value=True):
                    sm.stage_candidate(keep_args)

                # Rewrite mega2.env DSN to @127.0.0.1:15433/mega2 -> must refuse CREDENTIAL_CONFLICT with zero writes.
                pg_pw = sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD']
                mega2_env = sm.read_env(root / 'mega2.env')
                mega2_env['MEGA_DATABASE__DB_URL'] = sm.pg_dsn(pg_pw, 'mega2', '127.0.0.1:15433')
                sm.atomic_write(root / 'mega2.env', ''.join(f'{k}={v}\n' for k, v in sorted(mega2_env.items())))
                before = {p.name: p.read_bytes() for p in sorted(root.iterdir())}

                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.ensure_project_secrets(root, mode=mode_name, existing=True, address='postgres:5432')
                self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before)

                bad_keep_args = [
                    str(root), mode_name, 'postgres:5432', 'keep', '', '',
                    str(model_path), str(self.temp_root / f'r51-n03-{mode_name}-keep-bad.json'),
                    str(self.temp_root / f'r51-n03-{mode_name}-keep-bad-stg'),
                ]
                with patch.object(sm, 'inspect_volumes', return_value=True), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.stage_candidate(bad_keep_args)
                self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before)

    def test_dl33_r52_external_storage_keep_refuses_missing_and_mismatched_push_token(self):
        # Codex R51 P1-1: completed external storage-only generation must persist push-token requirement
        # and refuse keep before gateway generation when push-token is missing or mismatched,
        # while preserving first-time gateway enablement (local -> external).
        base_svcs = {
            'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': [{'host_ip': '127.0.0.1', 'published': 15433, 'target': 5432, 'protocol': 'tcp'}]},
            'redis': {'image': 'redis:8.10.1-alpine3.23'},
            'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
            'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
            'mega2': {
                'image': 'genedna/mega2:latest',
                'network_mode': 'host',
                'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                'environment': {'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://127.0.0.1:7001'},
            },
        }
        compose_json = json.dumps({'services': base_svcs})
        compose_tpl = REPO_ROOT / 'linux-storage-only-compose.yml'

        state_dir = self.temp_root / 'r52-ext-pt'
        gw_dir = state_dir / 'secrets' / 'alpha'
        gw_dir.mkdir(parents=True, mode=0o700)
        tmp_dir = self.temp_root / 'r52-ext-pt-tmp'
        tmp_dir.mkdir(mode=0o700)
        (tmp_dir / 'config.json').write_text('{}', encoding='utf-8')
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        vol_flag = tmp_dir / 'volume_exists'
        def make_docker_script(flag_path):
            return (
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"--format json"* ]]; then\n'
                f'  cat <<\'JSON\'\n{compose_json}\nJSON\n'
                '  exit 0\n'
                'fi\n'
                f'if [[ -f "{flag_path}" ]]; then\n'
                '  if [[ "$1" == "volume" && "$2" == "ls" ]]; then\n'
                '    echo "alpha_mega2-postgres"\n'
                '    exit 0\n'
                '  fi\n'
                'fi\n'
                'exit 0\n'
            )

        (bin_dir / 'docker').write_text(make_docker_script(vol_flag), encoding='utf-8')
        (bin_dir / 'docker').chmod(0o700)

        def make_hdr(cur_tmp, cur_bin, cur_state, cur_gw, cur_access):
            return f"""
set -euo pipefail
export PATH="{cur_bin}:$PATH"
export TMPDIR="{cur_tmp}"
export MEGA2_DEPLOY_LANG="en"
source "{REPO_ROOT / 'deploy-local.sh'}"
dl_ensure_modules
TMP_DIR="{cur_tmp}"; TUI_LOG="{cur_tmp}/tui.log"
DEPLOY_DIR="{cur_state}"; STATE_DIR="{cur_state}"; AUTHORITY_ROOT="{cur_gw}"; GATEWAY_DIR="{cur_gw}"
OVERRIDE_FILE="{cur_gw}/deploy-local.compose.yml"; COMPOSE_FILE="{compose_tpl}"; COMPOSE_DIR="{REPO_ROOT}"
PROJECT="alpha"; PLATFORM="linux"; HOST_OS="linux"; RECREATE=0; MODE="storage"; ACCESS="{cur_access}"
BIND_IP="192.0.2.10"; DOMAIN="workspace.mega2.internal"; GW_WEB=8443; GW_GIT=9443; GW_S3=10443; GW_SSH=""
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"; OCI_ENABLED="false"; OCI_MAX_UPLOAD="1073741824"; IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433; PORT_MEGA2=9000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_REDIS=16380; PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
tui_keep_log() {{ :; }}; tui_stepper() {{ :; }}; tui_task_start() {{ :; }}; tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}; die() {{ echo "$1" >&2; exit 2; }}
dl06_validate_scope_evidence() {{ :; }}; dl06_stamp_scope_labels() {{ DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }}; dl06_verify_final_labels() {{ :; }}; dl06_orb_dns_probe() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}; run_builder() {{ echo "unchanged"; }}; remove_our_gateway() {{ :; }}
prepare_host_volume_dirs() {{ :; }}; dl06_write_scope_evidence() {{ exit 0; }}
"""

        proc_init = subprocess.run(
            ['bash', '-c', make_hdr(tmp_dir, bin_dir, state_dir, gw_dir, 'external') + 'VOLUME_ACTION="create"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
        vol_flag.write_text('1', encoding='utf-8')
        init_pt = (gw_dir / 'push-token').read_bytes()
        gen_init = json.loads(sm.read_private(gw_dir / sm.GENERATION_FILE))
        self.assertEqual(gen_init.get('persistent_push_token_sha256'), hashlib.sha256(init_pt).hexdigest())

        # Missing push-token must be refused BEFORE gateway generation runs (push-token stays absent).
        (gw_dir / 'push-token').unlink()
        self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
        res_missing = subprocess.run(
            ['bash', '-c', make_hdr(tmp_dir, bin_dir, state_dir, gw_dir, 'external') + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertFalse((gw_dir / 'push-token').exists())

        # Mismatched push-token must also be refused before gateway generation runs.
        bad_pt = ('e' * 64 + '\n').encode('utf-8')
        sm.atomic_write(gw_dir / 'push-token', bad_pt)
        self.assertFalse(sm.generation_complete(gw_dir, 'storage-only'))
        res_mismatch = subprocess.run(
            ['bash', '-c', make_hdr(tmp_dir, bin_dir, state_dir, gw_dir, 'external') + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res_mismatch.returncode, 0)
        self.assertEqual((gw_dir / 'push-token').read_bytes(), bad_pt)

        # Positive control: first-time gateway enablement (create local -> keep external) succeeds.
        s2_dir = self.temp_root / 'r52-first-gw'
        gw2_dir = s2_dir / 'secrets' / 'alpha'
        gw2_dir.mkdir(parents=True, mode=0o700)
        tmp2_dir = self.temp_root / 'r52-first-gw-tmp'
        tmp2_dir.mkdir(mode=0o700)
        (tmp2_dir / 'config.json').write_text('{}', encoding='utf-8')
        vol2_flag = tmp2_dir / 'volume_exists'
        bin2_dir = tmp2_dir / 'bin'
        bin2_dir.mkdir(mode=0o700)
        (bin2_dir / 'docker').write_text(make_docker_script(vol2_flag), encoding='utf-8')
        (bin2_dir / 'docker').chmod(0o700)

        proc_local = subprocess.run(
            ['bash', '-c', make_hdr(tmp2_dir, bin2_dir, s2_dir, gw2_dir, 'local') + 'VOLUME_ACTION="create"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        self.assertFalse((gw2_dir / 'push-token').exists())
        vol2_flag.write_text('1', encoding='utf-8')
        proc_enable_gw = subprocess.run(
            ['bash', '-c', make_hdr(tmp2_dir, bin2_dir, s2_dir, gw2_dir, 'external') + 'VOLUME_ACTION="keep"\nENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_enable_gw.returncode, 0, proc_enable_gw.stderr)
        self.assertTrue((gw2_dir / 'push-token').is_file())
        gen_gw2 = json.loads(sm.read_private(gw2_dir / sm.GENERATION_FILE))
        self.assertEqual(gen_gw2.get('persistent_push_token_sha256'), hashlib.sha256((gw2_dir / 'push-token').read_bytes()).hexdigest())

    def test_dl33_r52_redis_conf_dir_under_etc_refuses_regenerate(self):
        # Codex R51 P1-2: writable bind under /etc with redis.conf dir directive (or unclassified
        # nonempty writable directory under /etc or /usr/local/etc) must refuse ROTATION_REQUIRED
        # with zero credential writes, while single regular config files or read-only mounts remain allowed.
        for case_name, setup_fn, cmd_val, target_path in (
            (
                'redis_conf_dir_etc',
                lambda d: (
                    (d / 'redis.conf').write_text('dir /etc/redis/state\ndbfilename dump.rdb\n', encoding='utf-8'),
                    (d / 'state').mkdir(mode=0o700),
                    (d / 'state' / 'dump.rdb').write_bytes(b'REDIS0011'),
                ),
                ['redis-server', '/etc/redis/redis.conf'],
                '/etc/redis',
            ),
            (
                'unclassified_writable_dir_usr_local_etc',
                lambda d: (d / 'payload.dat').write_bytes(b'persisted-state'),
                ['redis-server'],
                '/usr/local/etc/redis',
            ),
        ):
            with self.subTest(case=case_name):
                deploy_dir = self.temp_root / f'r52-p12-{case_name}'
                proj_root = deploy_dir / 'secrets' / 'demo'
                proj_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(proj_root, mode='storage-only')
                before_pg = (proj_root / 'postgres.env').read_bytes()
                before_all = {p.name: p.read_bytes() for p in sorted(proj_root.iterdir()) if p.name != 'install.lock'}

                data_dir = self.temp_root / f'r52-p12-data-{case_name}'
                data_dir.mkdir(mode=0o700)
                setup_fn(data_dir)
                model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                        'redis': {
                            'image': 'redis:8.10.1-alpine3.23',
                            'command': cmd_val,
                            'volumes': [{'type': 'bind', 'source': str(data_dir), 'target': target_path}],
                        },
                        'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                    },
                    'volumes': {'pg_data': {}},
                }
                if case_name == 'redis_conf_dir_etc':
                    self.assertTrue(sm.retained_mounts(model))
                custom_compose = self.temp_root / f'r52-p12-{case_name}.yml'
                custom_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

                def fake_quiet(command, payload='', _model=model):
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        return json.dumps(_model)
                    if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {command}')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet):
                    for dry in (True, False):
                        extra = ['--dry-run'] if dry else []
                        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                            sm.cli([
                                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                                '--set', f'compose.file={custom_compose}',
                                '--regenerate-secrets', *extra,
                            ])
                        self.assertEqual((proj_root / 'postgres.env').read_bytes(), before_pg)
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in sorted(proj_root.iterdir()) if p.name != 'install.lock'},
                            before_all,
                        )

        # Positive control: single regular redis.conf file bind (no retained state dir) allows regeneration.
        dep_ok = self.temp_root / 'r52-p12-file-ok'
        proj_ok = dep_ok / 'secrets' / 'demo'
        proj_ok.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(proj_ok, mode='storage-only')
        old_pw = sm.read_env(proj_ok / 'postgres.env')['POSTGRES_PASSWORD']
        conf_file = self.temp_root / 'r52-p12-single-redis.conf'
        conf_file.write_text('maxmemory 128mb\n', encoding='utf-8')
        ok_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'redis': {
                    'image': 'redis:8.10.1-alpine3.23',
                    'command': ['redis-server', '/etc/redis/redis.conf'],
                    'volumes': [{'type': 'bind', 'source': str(conf_file), 'target': '/etc/redis/redis.conf'}],
                },
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        ok_compose = self.temp_root / 'r52-p12-file-ok.yml'
        ok_compose.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

        def fake_quiet_ok(command, payload=''):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(ok_model)
            if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_ok)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet_ok):
            sm.cli([
                '--non-interactive', '--mode=storage-only', '-p', 'demo',
                '--set', f'compose.file={ok_compose}',
                '--regenerate-secrets',
            ])
        self.assertNotEqual(sm.read_env(proj_ok / 'postgres.env')['POSTGRES_PASSWORD'], old_pw)

    def test_dl33_r52_local_dsn_matches_refuses_conflicting_query_params(self):
        # Codex R51 P1-3: local_dsn_matches and runtime/source/saved DSN checks must refuse
        # conflicting connection-routing/identity/credential query parameters while allowing
        # supported non-routing options.
        for bad_qs in (
            'port=5544',
            'PORT=5544',
            'host=',
            'host=evil.internal',
            'hostaddr=127.0.0.1',
            'dbname=other',
            'user=postgres',
            'password=other',
            'passfile=/tmp/pgpass',
            'service=myservice',
            'options=-csearch_path=bad',
            'options[search_path]=evil',
            'OPTIONS[search_path]=evil',
            'target_session_attrs=read-write',
            'sslmode=prefer&port=5544',
        ):
            with self.subTest(bad_qs=bad_qs):
                self.assertFalse(sm.local_dsn_matches(
                    f'postgres://mega2:pg-good@postgres:5432/mega2?{bad_qs}',
                    'pg-good', address='postgres:5432', database='mega2',
                ))

        for ok_qs in ('sslmode=prefer', 'application_name=mega2', 'connect_timeout=5', 'client_encoding=UTF8'):
            with self.subTest(ok_qs=ok_qs):
                self.assertTrue(sm.local_dsn_matches(
                    f'postgres://mega2:pg-good@postgres:5432/mega2?{ok_qs}',
                    'pg-good', address='postgres:5432', database='mega2',
                ))

        # Runtime fixture with ?port=5544 on mega2 refuses live_probe and adopt before publication.
        vals = {
            sm.PG: 'pg-good',
            sm.ACCESS: 'acc-good',
            sm.S3: 's3-good',
            sm.ADMIN: 'adm-good',
            sm.AUTH: 'auth-good',
            sm.MAIL: 'mail-good',
            sm.COLLAB: 'collab-good',
        }
        cid_map = {
            'rustfs': 'cid-rustfs',
            'rustfs-init': 'cid-rinit',
            'mega2': 'cid-mega2',
            'megaui-next': 'cid-next',
            'megaui-collab': 'cid-collab',
        }
        env_map = {
            'cid-rustfs': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
            'cid-rinit': ['RUSTFS_ACCESS_KEY=acc-good', 'RUSTFS_SECRET_KEY=s3-good'],
            'cid-mega2': [
                'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=acc-good',
                'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3-good',
                'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN=adm-good',
                'MEGA_DATABASE__DB_URL=postgres://mega2:pg-good@postgres:5432/mega2?port=5544',
            ],
            'cid-next': [
                'BETTER_AUTH_SECRET=auth-good',
                'MEGA2_INTERNAL_ADMIN_BEARER=adm-good',
                'MEGA_COLLAB_INTERNAL_TOKEN=collab-good',
                'MEGA2_INTERNAL_MAIL_BEARER=mail-good',
                'S3_ACCESS_KEY_ID=acc-good',
                'S3_ACCESS_KEY_SECRET=s3-good',
                'DATABASE_URL=postgres://mega2:pg-good@postgres:5432/megaui',
            ],
            'cid-collab': ['MEGA_COLLAB_INTERNAL_TOKEN=collab-good'],
        }

        def fake_quiet(cmd, payload='', env=None):
            if cmd[:3] == ['docker', 'ps', '-q']:
                svc = cmd[-1].rsplit('=', 1)[1]
                return cid_map[svc] + '\n'
            if cmd[:4] == ['docker', 'inspect', '--format', '{{json .Config.Env}}']:
                return json.dumps(env_map[cmd[4]])
            if cmd[:2] == ['docker', 'exec']:
                return ''
            raise AssertionError(f'unexpected quiet command: {cmd!r}')

        with patch.object(sm, '_verify_pg_auth', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.live_probe('proj-dsn-query', vals, read_only=True))

        qroot = self.temp_root / 'r52-query-adopt'
        qroot.mkdir(mode=0o700)
        sm.atomic_write(qroot / 'postgres-password', 'pg-good\n')
        sm.atomic_write(qroot / 'rustfs-access', 'acc-good\n')
        sm.atomic_write(qroot / 'rustfs-secret', 's3-good\n')
        sm.atomic_write(
            qroot / 'deploy-local.compose.yml',
            'services:\n'
            '  mega2:\n'
            '    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:pg-good@postgres:5432/mega2?port=5544"\n'
            '      MEGA_OAUTH__INTERNAL_ADMIN_TOKEN: "adm-good"\n'
            '  megaui-next:\n'
            '    environment:\n'
            '      DATABASE_URL: "postgres://mega2:pg-good@postgres:5432/megaui"\n'
            '      BETTER_AUTH_SECRET: "auth-good"\n'
            '      MEGA2_INTERNAL_MAIL_BEARER: "mail-good"\n'
            '  megaui-collab:\n'
            '    environment:\n'
            '      MEGA_COLLAB_INTERNAL_TOKEN: "collab-good"\n',
        )
        before_q = {p.name: p.read_bytes() for p in sorted(qroot.iterdir())}
        with patch.object(sm, 'live_probe', side_effect=AssertionError('must refuse before probe')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.adopt(qroot, sm.live_probe, mode='megaui')
        self.assertEqual({p.name: p.read_bytes() for p in sorted(qroot.iterdir())}, before_q)

    def test_dl33_r52_regenerate_retires_legacy_keys_for_interrupted_keep_recovery(self):
        # Claude R51 P1-1: non-dry-run --regenerate-secrets atomically retires superseded LEGACY
        # key files within the rollback transaction so a later interrupted keep recovers cleanly
        # via adopt/prepare without CREDENTIAL_CONFLICT.
        for key_set in (
            ['postgres-password'],
            ['rustfs-access'],
            ['postgres-password', 'rustfs-access', 'rustfs-secret'],
        ):
            with self.subTest(key_set=key_set):
                root = self.temp_root / ('r52-retire-' + '-'.join(key_set))
                root.mkdir(mode=0o700)
                for fname in key_set:
                    sm.atomic_write(root / fname, f'old-{fname}\n')
                before_fail = {p.name: p.read_bytes() for p in sorted(root.iterdir())}

                # Rollback on mid-transaction failure restores retired legacy key files cleanly.
                with patch.object(sm, '_mark_generation_complete', side_effect=OSError('simulated regen fail')):
                    with self.assertRaises(OSError):
                        sm.adopt(root, None, 'storage-only', regenerate=True, empty=True)
                self.assertEqual({p.name: p.read_bytes() for p in sorted(root.iterdir())}, before_fail)

                # Successful regeneration retires all superseded legacy key files.
                env = sm.adopt(root, None, 'storage-only', regenerate=True, empty=True)
                for fname in key_set:
                    self.assertFalse((root / fname).exists())
                self.assertTrue(sm.generation_complete(root, 'storage-only'))

                # Simulate interrupted commit-staged --pending before finalize-staged.
                canon_compose = {
                    'services': {
                        svc: {
                            'image': 'example:1',
                            'env_file': [{'path': str(root / f'{svc}.env'), 'format': 'raw'}],
                        }
                        for svc in ('mega2', 'postgres', 'rustfs', 'rustfs-init')
                    }
                }
                sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps(canon_compose, indent=2) + '\n')
                sm.publish(
                    root, env, mark_complete=False, pending_publication=True,
                    pending_compose_services=['mega2', 'postgres', 'rustfs', 'rustfs-init'],
                )
                self.assertTrue(sm.generation_complete(root, 'storage-only'))
                probe_calls = []
                recovered = sm.adopt(
                    root,
                    lambda _vals, *, read_only: probe_calls.append(read_only) or True,
                    'storage-only',
                )
                self.assertEqual(probe_calls, [])
                self.assertEqual(recovered['postgres']['POSTGRES_PASSWORD'], env['postgres']['POSTGRES_PASSWORD'])
                gen_done = json.loads(sm.read_private(root / sm.GENERATION_FILE))
                self.assertIs(gen_done['complete'], True)

                # Also verify recovery via prepare() entry point after another interrupted keep.
                sm.publish(
                    root, env, mark_complete=False, pending_publication=True,
                    pending_compose_services=['mega2', 'postgres', 'rustfs', 'rustfs-init'],
                )
                with patch.object(sm, 'inspect_volumes', return_value=True), \
                        patch.object(sm, 'live_probe', side_effect=AssertionError('must recover without probe')):
                    prep_env = sm.prepare(root, {'deployment.mode': 'storage-only'}, True, 'postgres:5432')
                self.assertEqual(prep_env['postgres']['POSTGRES_PASSWORD'], env['postgres']['POSTGRES_PASSWORD'])

        # (a) Prior non-canonical compose + model/values variant exercising _commit_model_tx,
        # (b) failure-after-unlink rollback verification (B7), and (c) symlink dry-run parity (B8).
        tx_root = self.temp_root / 'r53-retire-commit-tx'
        tx_root.mkdir(mode=0o700)
        for fname in ('postgres-password', 'rustfs-access', 'rustfs-secret'):
            sm.atomic_write(tx_root / fname, f'legacy-{fname}\n')
        sm.atomic_write(tx_root / 'deploy-local.compose.yml', json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'environment': {'POSTGRES_PASSWORD': 'legacy-postgres-password'}},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:legacy-postgres-password@postgres:5432/mega2'}},
            }
        }))
        tx_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_data': {}},
        }
        tx_values = {'deployment.mode': 'storage-only', 'deployment.project_name': tx_root.name}
        before_tx = {p.name: p.read_bytes() for p in sorted(tx_root.iterdir())}
        with patch.object(sm, '_mark_generation_complete', side_effect=OSError('post-unlink commit fail')):
            with self.assertRaisesRegex(OSError, 'post-unlink commit fail'):
                sm.adopt(tx_root, None, 'storage-only', regenerate=True, empty=True, model=tx_model, values=tx_values)
        self.assertEqual({p.name: p.read_bytes() for p in sorted(tx_root.iterdir())}, before_tx)

        tx_env = sm.adopt(tx_root, None, 'storage-only', regenerate=True, empty=True, model=tx_model, values=tx_values)
        for fname in ('postgres-password', 'rustfs-access', 'rustfs-secret'):
            self.assertFalse((tx_root / fname).exists())
        self.assertTrue(sm.generation_complete(tx_root, 'storage-only'))
        sm.publish(
            tx_root, tx_env, mark_complete=False, pending_publication=True,
            pending_compose_services=['mega2', 'postgres', 'rustfs', 'rustfs-init'],
        )
        self.assertTrue(sm.generation_complete(tx_root, 'storage-only'))
        tx_recovered = sm.adopt(
            tx_root,
            lambda _vals, *, read_only: (_ for _ in ()).throw(AssertionError('must recover offline')),
            'storage-only',
        )
        self.assertEqual(tx_recovered['postgres']['POSTGRES_PASSWORD'], tx_env['postgres']['POSTGRES_PASSWORD'])

        # Symlinked legacy key must fail closed with UNSAFE_PATH on BOTH dry_run=True and dry_run=False.
        sym_root = self.temp_root / 'r53-retire-symlink'
        sym_root.mkdir(mode=0o700)
        sym_target = self.temp_root / 'r53-retire-symlink-target'
        sym_target.write_text('outside-secret\n', encoding='utf-8')
        (sym_root / 'postgres-password').symlink_to(sym_target)
        for dry in (True, False):
            with self.subTest(symlink_dry_run=dry):
                with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_PATH$'):
                    sm.adopt(sym_root, None, 'storage-only', regenerate=True, empty=True, dry_run=dry)
                self.assertEqual(sym_target.read_text(encoding='utf-8'), 'outside-secret\n')

    def test_dl33_r52_dry_run_explicit_project_zero_docker_calls_vs_omitted_p(self):
        # Codex R51 P2-2: explicit -p mega2-linux on a complete storage-only generation uses
        # the offline fast path with 0 Docker calls, whereas omitting -p runs read-only
        # docker ps -aq / docker volume ls discovery before generation_complete.
        deploy_dir = self.temp_root / 'r52-p22-deploy'
        home_dir = self.temp_root / 'r52-p22-home'
        home_dir.mkdir(mode=0o700)
        legacy_root = deploy_dir / 'secrets' / 'mega2-linux'
        legacy_root.mkdir(parents=True, mode=0o700)
        env_map = sm.ensure_project_secrets(legacy_root, mode='storage-only', address='127.0.0.1:15433')
        canon_compose = {
            'services': {
                svc: {
                    'image': f'{svc}:1',
                    'env_file': [{'path': str(legacy_root / f'{svc}.env'), 'format': 'raw'}],
                }
                for svc in sm.CORE_SERVICES
            }
        }
        sm.atomic_write(legacy_root / 'deploy-local.compose.yml', json.dumps(canon_compose, indent=2) + '\n')

        docker_log = self.temp_root / 'r52-p22-docker.log'
        bin_dir = self.temp_root / 'r52-p22-bin'
        bin_dir.mkdir(mode=0o700)
        fake_docker = bin_dir / 'docker'
        fake_docker.write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$*" >> "{docker_log}"\n'
            'if [[ "$1" == "ps" || ( "$1" == "volume" && "$2" == "ls" ) ]]; then\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding='utf-8',
        )
        fake_docker.chmod(0o700)
        env_clean = {
            'PATH': f"{bin_dir}:{os.environ['PATH']}",
            'HOME': str(home_dir),
            'TMPDIR': str(self.temp_root),
            'MEGA2_DEPLOY_DIR': str(deploy_dir),
        }

        # Omitting -p runs read-only docker ps -aq / docker volume ls discovery to resolve legacy vs unified project.
        proc_omit = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--dry-run'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_omit.returncode, 0, proc_omit.stderr)
        omit_calls = docker_log.read_text(encoding='utf-8').splitlines()
        self.assertTrue(any(c.startswith('ps -aq') for c in omit_calls), omit_calls)
        self.assertTrue(any(c.startswith('volume ls') for c in omit_calls), omit_calls)

        # Explicit --set deployment.project_name=mega2-linux takes the offline fast path with zero Docker calls.
        docker_log.unlink()
        proc_explicit = subprocess.run(
            [str(REPO_ROOT / 'deploy-local.sh'), '--non-interactive', '--mode=storage-only', '--set', 'deployment.project_name=mega2-linux', '--dry-run'],
            env=env_clean, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_explicit.returncode, 0, proc_explicit.stderr)
        self.assertFalse(docker_log.exists())

        # Standalone secrets_mgr.py CLI with -p mega2-linux also makes zero Docker calls.
        with patch.dict(os.environ, env_clean, clear=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError('unexpected docker call')):
            sm.cli(['--non-interactive', '--mode=storage-only', '-p', 'mega2-linux', '--dry-run'])
        self.assertEqual(sm.read_env(legacy_root / 'postgres.env')['POSTGRES_PASSWORD'], env_map['postgres']['POSTGRES_PASSWORD'])

    def test_dl33_r53_base_era_external_storage_gateway_json_requires_push_token(self):
        # Claude R52 P2-1: Base/DL-07-era external storage-only install (marker-less or incomplete
        # generation with gateway.json carrying nginx gateway labels) must require push-token and refuse
        # LEGACY_CREDENTIAL_MISSING before probe/generation when push-token is missing.
        for shape in ('markerless', 'incomplete_marker'):
            with self.subTest(shape=shape):
                dep_dir = self.temp_root / f'r53-p21-{shape}'
                root = dep_dir / 'secrets' / 'alpha'
                root.mkdir(parents=True, mode=0o700)
                sm.private_root(root, create=True)
                svc_envs = sm.service_env(
                    'storage-only',
                    {sm.PG: 'pg-base-1', sm.ACCESS: 'acc-base-1', sm.S3: 's3-base-1'},
                    address='127.0.0.1:15433',
                )
                for name, fields in svc_envs.items():
                    sm.atomic_write(root / f'{name}.env', ''.join(f'{k}={v}\n' for k, v in fields.items()))
                canon = {
                    'services': {
                        svc: {'image': f'{svc}:1', 'env_file': [{'path': str(root / f'{svc}.env'), 'format': 'raw'}]}
                        for svc in sm.CORE_SERVICES
                    }
                }
                sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps(canon, indent=2) + '\n')
                sm.atomic_write(
                    root / 'gateway.json',
                    json.dumps({
                        'services': {
                            'nginx': {
                                'labels': {
                                    'ai.gitmega.deploy-local.gateway': '1',
                                    'ai.gitmega.bind': '192.0.2.10',
                                    'ai.gitmega.web-port': '8443',
                                    'ai.gitmega.git-port': '9443',
                                    'ai.gitmega.object-port': '10443',
                                }
                            }
                        }
                    }, indent=2) + '\n',
                )
                if shape == 'incomplete_marker':
                    sm.atomic_write(
                        root / sm.GENERATION_FILE,
                        json.dumps({'version': 1, 'complete': False, 'files': [f'{s}.env' for s in sm.CORE_SERVICES]}) + '\n',
                    )
                self.assertFalse(sm.generation_complete(root, 'storage-only', address='127.0.0.1:15433'))
                with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                    sm.adopt(
                        root,
                        lambda _vals, *, read_only: (_ for _ in ()).throw(AssertionError('must refuse missing push-token before probe')),
                        'storage-only',
                        address='127.0.0.1:15433',
                    )
                self.assertFalse((root / 'push-token').exists())

                # With push-token restored, adoption succeeds and persists persistent_push_token_sha256.
                tok_val = 'base-era-push-token-01'
                sm.atomic_write(root / 'push-token', tok_val + '\n')
                if shape == 'markerless':
                    adopted = sm.adopt(
                        root,
                        lambda vals, *, read_only: read_only and vals.get('secrets.push_token') == tok_val,
                        'storage-only',
                        address='127.0.0.1:15433',
                    )
                    self.assertEqual(adopted['postgres']['POSTGRES_PASSWORD'], 'pg-base-1')
                    gen_done = json.loads(sm.read_private(root / sm.GENERATION_FILE))
                    self.assertTrue(gen_done.get('complete'))
                    self.assertEqual(
                        gen_done.get('persistent_push_token_sha256'),
                        hashlib.sha256((tok_val + '\n').encode('utf-8')).hexdigest(),
                    )
                    (root / 'push-token').unlink()
                    self.assertFalse(sm.generation_complete(root, 'storage-only', address='127.0.0.1:15433'))
                    with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                        sm.adopt(root, None, 'storage-only', action='keep', address='127.0.0.1:15433')

    def test_dl33_r53_compose_push_token_detection_and_overlay_noncanonical_edges(self):
        # Claude R52 P2-3 (C26/C17 & E1/E5/E6): pin compose-based push-token detection across JSON/YAML
        # env and mount forms as well as _compose_overlay_noncanonical empty, unmatched, and partial edges.
        push_cases = (
            (
                'json_push_auth_token_only',
                json.dumps({
                    'services': {
                        'postgres': {'image': 'postgres:18'},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        'mega2': {'image': 'mega2:1', 'environment': {'MEGA_GIT__PUSH_AUTH': 'token'}},
                    }
                }),
            ),
            (
                'json_profile_gateway_only',
                json.dumps({
                    'services': {
                        'mega2': {'image': 'mega2:1', 'environment': ['MEGA_PROFILE=gateway']},
                    }
                }),
            ),
            (
                'json_volume_target_mount',
                json.dumps({
                    'services': {
                        'mega2': {'image': 'mega2:1', 'volumes': [{'type': 'bind', 'source': './pt', 'target': '/run/secrets/mega2-push-token'}]},
                    }
                }),
            ),
            (
                'json_volume_source_basename',
                json.dumps({
                    'services': {
                        'mega2': {'image': 'mega2:1', 'volumes': ['/var/run/push-token:/custom/path']},
                    }
                }),
            ),
            (
                'yaml_push_auth_token',
                'services:\n  mega2:\n    environment:\n      MEGA_GIT__PUSH_AUTH: "token"\n',
            ),
            (
                'yaml_secret_mount_line',
                'services:\n  mega2:\n    volumes:\n      - ./push-token:/run/secrets/mega2-push-token:ro\n',
            ),
        )
        for label, compose_text in push_cases:
            with self.subTest(push_case=label):
                root = self.temp_root / f'r53-pt-{label}'
                root.mkdir(mode=0o700)
                sm.private_root(root, create=True)
                svc_envs = sm.service_env('storage-only', {sm.PG: 'pg1', sm.ACCESS: 'ak1', sm.S3: 'sk1'})
                for name, fields in svc_envs.items():
                    sm.atomic_write(root / f'{name}.env', ''.join(f'{k}={v}\n' for k, v in fields.items()))
                sm.atomic_write(root / 'deploy-local.compose.yml', compose_text)
                self.assertTrue(sm._compose_requires_push_token(root))
                self.assertFalse(sm.generation_complete(root, 'storage-only'))
                with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                    sm._assert_required_push_token(root, 'storage-only')
                with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                    sm.adopt(
                        root,
                        lambda _vals, *, read_only: (_ for _ in ()).throw(AssertionError('must refuse missing push-token')),
                        'storage-only',
                    )
                with self.assertRaisesRegex(sm.Refusal, '^LEGACY_CREDENTIAL_MISSING$'):
                    sm.preflight([str(root), 'storage-only', 'postgres:5432', 'keep', '', '', '', ''])

        # E1/E3/E4/E5/E6: _compose_overlay_noncanonical edges.
        # E1: empty services dict is noncanonical regardless of marker.
        e1_root = self.temp_root / 'r53-e1-empty'
        e1_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(e1_root, mode='storage-only')
        sm.atomic_write(e1_root / 'deploy-local.compose.yml', json.dumps({'services': {}}))
        self.assertTrue(sm._compose_overlay_noncanonical(e1_root, sm.CORE_SERVICES, has_complete_marker=True))
        self.assertFalse(sm.generation_complete(e1_root, 'storage-only'))

        # E5 vs E3: unmatched service (redis only, no env_file) is noncanonical when marker-less (has_complete_marker=False)
        # and permitted when has_complete_marker=True.
        e5_root = self.temp_root / 'r53-e5-unmatched'
        e5_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(e5_root, mode='storage-only')
        sm.atomic_write(e5_root / 'deploy-local.compose.yml', json.dumps({'services': {'redis': {'image': 'redis:8'}}}))
        self.assertTrue(sm._compose_overlay_noncanonical(e5_root, sm.CORE_SERVICES, has_complete_marker=False))
        self.assertFalse(sm._compose_overlay_noncanonical(e5_root, sm.CORE_SERVICES, has_complete_marker=True))

        # E4: complete megaui marker with only canonical megaui-next service.
        e4_root = self.temp_root / 'r53-e4-megaui-next'
        e4_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(e4_root, mode='megaui')
        sm.atomic_write(
            e4_root / 'deploy-local.compose.yml',
            json.dumps({'services': {'megaui-next': {'env_file': [{'path': str(e4_root / 'megaui-next.env'), 'format': 'raw'}]}}}),
        )
        self.assertFalse(sm._compose_overlay_noncanonical(
            e4_root, (*sm.CORE_SERVICES, *sm.MEGAUI_SERVICES), has_complete_marker=True, require_all_expected=True,
        ))

        # E6: partial canonical service set refuses with require_all_expected=True (missing mandatory service even with marker,
        # and missing optional rustfs-init when marker-less).
        e6_root = self.temp_root / 'r53-e6-partial'
        e6_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(e6_root, mode='storage-only')
        sm.atomic_write(
            e6_root / 'deploy-local.compose.yml',
            json.dumps({
                'services': {
                    svc: {'env_file': [{'path': str(e6_root / f'{svc}.env'), 'format': 'raw'}]}
                    for svc in ('postgres', 'mega2')
                }
            }),
        )
        self.assertTrue(sm._compose_overlay_noncanonical(
            e6_root, sm.CORE_SERVICES, has_complete_marker=True, require_all_expected=True,
        ))
        self.assertFalse(sm.generation_complete(e6_root, 'storage-only'))
        sm.atomic_write(
            e6_root / 'deploy-local.compose.yml',
            json.dumps({
                'services': {
                    svc: {'env_file': [{'path': str(e6_root / f'{svc}.env'), 'format': 'raw'}]}
                    for svc in ('postgres', 'rustfs', 'mega2')
                }
            }),
        )
        self.assertTrue(sm._compose_overlay_noncanonical(
            e6_root, sm.CORE_SERVICES, has_complete_marker=False, require_all_expected=True,
        ))
        self.assertFalse(sm._compose_overlay_noncanonical(
            e6_root, sm.CORE_SERVICES, has_complete_marker=True, require_all_expected=True,
        ))

    def test_dl33_r53_retained_mounts_data_prefixes_and_redis_conf_edges(self):
        # Claude R52 P2-3 (D*): pin _service_data_prefixes, _parse_redis_conf_paths, and retained_mounts edges.
        # 1. mega2 MEGA_BASE_DIR prefix: non-empty bind there is retained, while regular config file outside data is allowed,
        #    and regular file inside data_prefixes is retained.
        mega_custom = self.temp_root / 'r53-d-mega-base'
        mega_custom.mkdir(mode=0o700)
        (mega_custom / 'repos.dat').write_bytes(b'repo-data')
        mega_cfg = self.temp_root / 'r53-d-mega.toml'
        mega_cfg.write_text('port = 9000\n', encoding='utf-8')
        mega_data_file = self.temp_root / 'r53-d-mega-datafile'
        mega_data_file.write_bytes(b'data')

        model_mega_base = {
            'services': {
                'mega2': {
                    'image': 'mega2:1',
                    'environment': {'MEGA_BASE_DIR': '/srv/mega-data'},
                    'volumes': [{'type': 'bind', 'source': str(mega_custom), 'target': '/srv/mega-data'}],
                }
            }
        }
        self.assertIn('/srv/mega-data', sm._service_data_prefixes('mega2', model_mega_base['services']['mega2']))
        self.assertTrue(sm.retained_mounts(model_mega_base))

        model_mega_cfg = {
            'services': {
                'mega2': {
                    'image': 'mega2:1',
                    'volumes': [{'type': 'bind', 'source': str(mega_cfg), 'target': '/etc/mega2/custom.toml'}],
                }
            }
        }
        self.assertFalse(sm.retained_mounts(model_mega_cfg))

        model_mega_datafile = {
            'services': {
                'mega2': {
                    'image': 'mega2:1',
                    'volumes': [{'type': 'bind', 'source': str(mega_data_file), 'target': '/var/lib/mega2/state.db'}],
                }
            }
        }
        self.assertTrue(sm.retained_mounts(model_mega_datafile))

        # 2. Non-data writable dir on mega2 is retained, while read-only mount is exempt and :ro,rw is NOT read-only.
        log_dir = self.temp_root / 'r53-d-log-dir'
        log_dir.mkdir(mode=0o700)
        (log_dir / 'app.log').write_text('log', encoding='utf-8')
        self.assertTrue(sm.retained_mounts({
            'services': {'mega2': {'volumes': [f'{log_dir}:/var/log/mega2']}},
        }))
        self.assertFalse(sm.retained_mounts({
            'services': {'mega2': {'volumes': [f'{log_dir}:/var/log/mega2:ro']}},
        }))
        self.assertTrue(sm.retained_mounts({
            'services': {'mega2': {'volumes': [f'{log_dir}:/var/log/mega2:ro,rw']}},
        }))

        # 3. strict_config=True vs False for non-regular non-empty dir under /etc/redis.
        strict_dir = self.temp_root / 'r53-d-strict-etc'
        strict_dir.mkdir(mode=0o700)
        (strict_dir / 'extra.conf').write_text('maxmemory 64mb\n', encoding='utf-8')
        strict_model = {
            'services': {
                'redis': {'volumes': [{'type': 'bind', 'source': str(strict_dir), 'target': '/etc/redis'}]},
            }
        }
        self.assertFalse(sm.retained_mounts(strict_model, strict_config=False))
        self.assertTrue(sm.retained_mounts(strict_model, strict_config=True))

        # 4. redis --dir=, default /usr/local/etc/redis/redis.conf, relative dir + dbfilename/appenddirname + include.
        r_dir = self.temp_root / 'r53-d-redis-dir'
        r_dir.mkdir(mode=0o700)
        (r_dir / 'inc.conf').write_text('dir ./inc_state\nappendfilename aof_sub/appendonly.aof\n', encoding='utf-8')
        (r_dir / 'redis.conf').write_text(
            'dir ./rel_state\ndbfilename sub_rdb/dump.rdb\nappenddirname aof_dir/sub\ninclude inc.conf\n',
            encoding='utf-8',
        )
        (r_dir / 'rel_state').mkdir(mode=0o700)
        (r_dir / 'rel_state' / 'dump.rdb').write_bytes(b'REDIS0011')
        redis_spec = {
            'image': 'redis:8',
            'working_dir': '/var/redis-work',
            'command': ['redis-server', '--dir=/opt/redis-alt'],
            'volumes': [{'type': 'bind', 'source': str(r_dir), 'target': '/usr/local/etc/redis'}],
        }
        prefixes = sm._service_data_prefixes('redis', redis_spec)
        self.assertIn('/opt/redis-alt', prefixes)
        self.assertIn('/var/redis-work/rel_state', prefixes)
        self.assertIn('/var/redis-work/rel_state/sub_rdb', prefixes)
        self.assertIn('/var/redis-work/rel_state/aof_dir', prefixes)
        self.assertIn('/var/redis-work/inc_state', prefixes)
        self.assertIn('/var/redis-work/inc_state/aof_sub', prefixes)
        self.assertTrue(sm.retained_mounts({'services': {'redis': redis_spec}}))

        # 5. Special mount types (npipe/cluster/image) must always count as retained.
        for special_mtype in ('npipe', 'cluster', 'image'):
            self.assertTrue(sm.retained_mounts({
                'services': {'mega2': {'volumes': [{'type': special_mtype, 'source': 'src', 'target': '/var/lib/mega2'}]}},
            }))

    def test_dl33_regenerate_legacy_partial_overlay_resolution(self):
        # P2-3 + M13: retained_project resolves base template when standalone config on legacy partial overlay fails.
        overlay_doc = {
            'services': {
                'postgres': {'environment': {'POSTGRES_PASSWORD': 'legacy-pg'}},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:legacy-pg@postgres:5432/mega2'}},
                'rustfs': {'environment': {'RUSTFS_ACCESS_KEY': 'legacy-ak', 'RUSTFS_SECRET_KEY': 'legacy-sk'}},
            }
        }
        gw_doc = {'services': {'nginx': {'ports': ['8443:443']}}}
        base_model = json.loads(json.dumps({
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {'image': 'redis:8.10.1-alpine3.23', 'volumes': [{'type': 'volume', 'source': 'mega2-redis', 'target': '/data'}]},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}]},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:legacy-pg@postgres:5432/mega2'},
                    'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}],
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
        }))

        # (a) Empty volumes: standalone config fails while base+overlay config succeeds -> --dry-run and live both succeed.
        dep_a = self.temp_root / 'p23-empty-dep'
        proj_a = dep_a / 'secrets' / 'demo'
        proj_a.mkdir(parents=True, mode=0o700)
        tpl_a = dep_a / 'macos-orbstack-storage-only-compose.yml'
        shutil.copy2(REPO_ROOT / 'macos-orbstack-storage-only-compose.yml', tpl_a)
        sm.atomic_write(proj_a / 'deploy-local.compose.yml', json.dumps(overlay_doc))
        sm.atomic_write(proj_a / 'gateway.json', json.dumps(gw_doc))
        before_a = {p.name: p.read_bytes() for p in proj_a.iterdir()}

        def make_fake_quiet(*, volumes_out='', merged_override=None, fail_merged=False):
            def _fake_quiet(command, payload=''):
                if command[:3] == ['docker', 'ps', '-aq']:
                    return ''
                if command[:3] == ['docker', 'volume', 'ls']:
                    return volumes_out
                if command[:2] == ['docker', 'compose'] and '--format' in command:
                    files = [command[i + 1] for i, tok in enumerate(command) if tok == '-f']
                    if len(files) == 1 and Path(files[0]) == proj_a / 'deploy-local.compose.yml':
                        raise sm.Refusal('PROBE_FAILED')
                    if len(files) == 1 and Path(files[0]).name.endswith('-storage-only-compose.yml'):
                        return json.dumps(base_model)
                    if len(files) == 2 and Path(files[0]) == tpl_a and Path(files[1]) == proj_a / 'deploy-local.compose.yml':
                        if fail_merged:
                            raise sm.Refusal('PROBE_FAILED')
                        return json.dumps(merged_override if merged_override is not None else base_model)
                    if len(files) == 1 and files[0].endswith('deploy-local.compose.yml'):
                        raise sm.Refusal('PROBE_FAILED')
                    return json.dumps(base_model)
                raise AssertionError(f'unexpected quiet: {command}')
            return _fake_quiet

        env_a = {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dep_a)}
        with patch.object(sm, 'quiet', side_effect=make_fake_quiet()):
            out, err = io.StringIO(), io.StringIO()
            rc_dry = app.cli_main(
                ['--non-interactive', '--dry-run', '--regenerate-secrets',
                 '--set', 'deployment.project_name=demo',
                 '--set', 'deployment.mode=storage-only', '--set', 'deployment.platform=macos'],
                environ=env_a,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc_dry, 0, err.getvalue())
            self.assertEqual({p.name: p.read_bytes() for p in proj_a.iterdir()}, before_a)

            out_live, err_live = io.StringIO(), io.StringIO()
            rc_live = app.cli_main(
                ['--non-interactive', '--regenerate-secrets',
                 '--set', 'deployment.project_name=demo',
                 '--set', 'deployment.mode=storage-only', '--set', 'deployment.platform=macos'],
                environ=env_a,
                stdout=out_live,
                stderr=err_live,
            )
            self.assertEqual(rc_live, 0, err_live.getvalue())
        for svc in ('postgres', 'mega2', 'rustfs', 'rustfs-init'):
            env_file = proj_a / f'{svc}.env'
            self.assertTrue(env_file.is_file())
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        pg_pw = sm.read_private(proj_a / 'postgres.env').split('POSTGRES_PASSWORD=', 1)[1].strip()
        self.assertRegex(pg_pw, r'^[0-9a-f]{64}$')
        self.assertNotEqual(pg_pw, 'legacy-pg')
        gen_doc = json.loads((proj_a / '.generation.json').read_text(encoding='utf-8'))
        self.assertTrue(gen_doc['complete'])
        self.assertFalse(gen_doc.get('adopted', False))

        # (b) Retained volumes (named volume or bind inside overlay) fail closed with ROTATION_REQUIRED.
        pop_pg = self.temp_root / 'p23-pop-pg'
        pop_pg.mkdir(mode=0o700)
        (pop_pg / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        empty_pg = self.temp_root / 'p23-empty-pg'
        empty_pg.mkdir(mode=0o700)
        merged_with_bind = copy.deepcopy(base_model)
        merged_with_bind['services']['postgres']['volumes'] = [
            {'type': 'bind', 'source': str(pop_pg), 'target': '/var/lib/postgresql'}
        ]
        for case_name, vol_out, merged_ov, extra_args in (
            ('named_volume', 'demo_mega2-postgres\n', None, []),
            ('overlay_bind_masked_by_cli_empty_dir', '', merged_with_bind, ['--set', f'paths.postgres_dir={empty_pg}']),
        ):
            with self.subTest(retained_case=case_name):
                dep_b = self.temp_root / f'p23-ret-{case_name}'
                proj_b = dep_b / 'secrets' / 'demo'
                proj_b.mkdir(parents=True, mode=0o700)
                tpl_b = dep_b / 'macos-orbstack-storage-only-compose.yml'
                shutil.copy2(REPO_ROOT / 'macos-orbstack-storage-only-compose.yml', tpl_b)
                sm.atomic_write(proj_b / 'deploy-local.compose.yml', json.dumps(overlay_doc))
                sm.atomic_write(proj_b / 'gateway.json', json.dumps(gw_doc))
                before_b = {p.name: p.read_bytes() for p in proj_b.iterdir()}

                def fake_quiet_b(command, payload='', _vol_out=vol_out, _merged_ov=merged_ov, _tpl_b=tpl_b, _proj_b=proj_b):
                    if command[:3] == ['docker', 'ps', '-aq']:
                        return ''
                    if command[:3] == ['docker', 'volume', 'ls']:
                        return _vol_out
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        files = [command[i + 1] for i, tok in enumerate(command) if tok == '-f']
                        if len(files) == 1 and Path(files[0]) == _proj_b / 'deploy-local.compose.yml':
                            raise sm.Refusal('PROBE_FAILED')
                        if len(files) == 2 and Path(files[0]) == _tpl_b and Path(files[1]) == _proj_b / 'deploy-local.compose.yml':
                            return json.dumps(_merged_ov if _merged_ov is not None else base_model)
                        return json.dumps(base_model)
                    raise AssertionError(f'unexpected quiet: {command}')

                env_b = {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dep_b)}
                with patch.object(sm, 'quiet', side_effect=fake_quiet_b):
                    for dry_flag in (['--dry-run'], []):
                        out_b, err_b = io.StringIO(), io.StringIO()
                        rc_b = app.cli_main(
                            ['--non-interactive', '--regenerate-secrets',
                             '--set', 'deployment.project_name=demo',
                             '--set', 'deployment.mode=storage-only', '--set', 'deployment.platform=macos',
                             *dry_flag, *extra_args],
                            environ=env_b,
                            stdout=out_b,
                            stderr=err_b,
                        )
                        self.assertEqual(rc_b, 2)
                        self.assertEqual(json.loads(err_b.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in proj_b.iterdir() if p.name != 'install.lock'},
                            before_b,
                        )

        # (c) Unresolvable base (_resolve_base_compose -> None) or failing merged config still fails closed (kills M13).
        for fail_case, copy_tpl in (('unresolvable_base_none', False), ('merged_config_fails', True)):
            with self.subTest(fail_case=fail_case):
                dep_c = self.temp_root / f'p23-fail-{fail_case}'
                proj_c = dep_c / 'secrets' / 'demo'
                proj_c.mkdir(parents=True, mode=0o700)
                tpl_c = dep_c / 'macos-orbstack-storage-only-compose.yml'
                if copy_tpl:
                    shutil.copy2(REPO_ROOT / 'macos-orbstack-storage-only-compose.yml', tpl_c)
                sm.atomic_write(proj_c / 'deploy-local.compose.yml', json.dumps(overlay_doc))
                sm.atomic_write(proj_c / 'gateway.json', json.dumps(gw_doc))
                before_c = {p.name: p.read_bytes() for p in proj_c.iterdir()}

                def fake_quiet_c(command, payload='', _tpl_c=tpl_c, _proj_c=proj_c):
                    if command[:3] == ['docker', 'ps', '-aq']:
                        return ''
                    if command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        files = [command[i + 1] for i, tok in enumerate(command) if tok == '-f']
                        if Path(files[-1]) == _proj_c / 'deploy-local.compose.yml':
                            raise sm.Refusal('PROBE_FAILED')
                        return json.dumps(base_model)
                    raise AssertionError(f'unexpected quiet: {command}')

                env_c = {'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dep_c)}
                with patch.object(sm, 'quiet', side_effect=fake_quiet_c):
                    self.assertTrue(sm.retained_project(
                        proj_c,
                        {'deployment.mode': 'storage-only', 'deployment.project_name': 'demo'},
                        False,
                        model=base_model,
                    ))
                    for dry_flag in (['--dry-run'], []):
                        out_c, err_c = io.StringIO(), io.StringIO()
                        rc_c = app.cli_main(
                            ['--non-interactive', '--regenerate-secrets',
                             '--set', 'deployment.project_name=demo',
                             '--set', 'deployment.mode=storage-only', '--set', 'deployment.platform=macos',
                             *dry_flag],
                            environ=env_c,
                            stdout=out_c,
                            stderr=err_c,
                        )
                        self.assertEqual(rc_c, 2)
                        self.assertEqual(json.loads(err_c.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in proj_c.iterdir() if p.name != 'install.lock'},
                            before_c,
                        )

    def test_dl33_docker_compose_up_redirects_stdin_devnull_no_yes(self):
        # P2-1: direct docker_compose up feeds </dev/null (EOF immediately, parent stdin untouched) and never passes --yes/-y.
        tmp_dir = self.temp_root / 'dc-up-stdin-tmp'
        tmp_dir.mkdir(mode=0o700)
        bin_dir = tmp_dir / 'bin'
        bin_dir.mkdir(mode=0o700)
        stdin_cap = tmp_dir / 'docker_stdin.txt'
        args_cap = tmp_dir / 'docker_args.txt'
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'set -euo pipefail\n'
            f'printf "%s\\n" "$*" > "{args_cap}"\n'
            f'cat > "{stdin_cap}"\n'
            'exit 0\n',
            encoding='utf-8',
        )
        (bin_dir / 'docker').chmod(0o700)
        compose_yml = tmp_dir / 'compose.yml'
        compose_yml.write_text('services: {}\n', encoding='utf-8')
        parent_after = tmp_dir / 'parent_stdin_after.txt'
        script = (
            'set -euo pipefail\n'
            f'export PATH="{bin_dir}:$PATH" HOME="{self.temp_root}" TMPDIR="{tmp_dir}" MEGA2_DEPLOY_LANG="en"\n'
            f'source "{REPO_ROOT / "deploy-local.sh"}"\n'
            f'COMPOSE_DIR="{tmp_dir}"; COMPOSE_FILE="{compose_yml}"; PROJECT="dl33stdin"\n'
            'DL26_VERIFIED_COMPOSE_FILE=""; EXTRA_COMPOSE_FILE=""; ACTIVE_GATEWAY=""\n'
            'DLWB_OVERRIDE_FILE=""; EXTRA_BOOTSTRAP_COMPOSE=""; DL06_LABELS_FILE=""\n'
            'docker_compose up -d --wait\n'
            f'cat > "{parent_after}"\n'
        )
        proc = subprocess.run(
            ['bash', '-c', script],
            input='PARENT_STDIN_LINE\n',
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stdin_cap.read_text(encoding='utf-8'), '')
        self.assertEqual(parent_after.read_text(encoding='utf-8'), 'PARENT_STDIN_LINE\n')
        captured_args = args_cap.read_text(encoding='utf-8').split()
        self.assertNotIn('--yes', captured_args)
        self.assertNotIn('-y', captured_args)

    def test_dl33_live_probe_multiple_containers_per_service_refused(self):
        # N1 / M05: docker ps returning multiple container IDs for a single service must fail closed.
        vals = {
            sm.PG: 'old-pg',
            sm.ACCESS: 'old-ak',
            sm.S3: 'old-sk',
            'secrets.push_token': 'old-pt',
        }

        def make_probe_quiet(*, multi_svc=None):
            def _fake_quiet(command, payload=''):
                if command[:2] == ['docker', 'ps']:
                    svc_filter = next((a for a in command if a.startswith('label=com.docker.compose.service=')), '')
                    svc = svc_filter.rsplit('=', 1)[-1]
                    if multi_svc is not None and svc == multi_svc:
                        return f'{svc}-cid-1\n{svc}-cid-2\n'
                    return f'{svc}-cid-1\n'
                if command[:2] == ['docker', 'exec'] and command[2] == '-i':
                    if command[3].startswith('postgres'):
                        return pg_ok_row()
                    return ''
                if command[:2] == ['docker', 'exec'] and command[2].startswith('mega2'):
                    if command[3:] == ['cat', '/etc/mega2/config.gateway.toml']:
                        return '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                    return 'old-pt\n'
                if command[:2] == ['docker', 'inspect'] and '{{json .Config.Env}}' in command:
                    cid = command[-1]
                    if cid.startswith('rustfs-init'):
                        return json.dumps([])
                    if cid.startswith('rustfs'):
                        return json.dumps(['RUSTFS_ACCESS_KEY=old-ak', 'RUSTFS_SECRET_KEY=old-sk'])
                    if cid.startswith('mega2'):
                        return json.dumps([
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=old-ak',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=old-sk',
                            'MEGA_DATABASE__DB_URL=postgres://mega2:old-pg@postgres:5432/mega2',
                            'MEGA_PROFILE=gateway',
                            'MEGA_GIT__PUSH_AUTH=token',
                        ])
                if command[:2] == ['docker', 'inspect'] and '{{json .Mounts}}' in command:
                    return json.dumps([
                        {'Destination': '/etc/mega2/config.gateway.toml'},
                        {'Destination': '/run/secrets/mega2-push-token'},
                    ])
                raise AssertionError(f'unexpected quiet: {command}')
            return _fake_quiet

        for multi_svc in ('rustfs', 'mega2', 'postgres'):
            with self.subTest(multi_svc=multi_svc):
                with patch.object(sm, 'quiet', side_effect=make_probe_quiet(multi_svc=multi_svc)):
                    self.assertFalse(sm.live_probe('proj', vals, read_only=True))

        # Positive control with single container ID per service passes, proving multi-ID check alone caused refusal.
        with patch.object(sm, 'quiet', side_effect=make_probe_quiet()):
            self.assertTrue(sm.live_probe('proj', vals, read_only=True))

        # Also verify adopt() fails closed with LEGACY_AUTH_UNPROVEN on multi-container service.
        multi_root = self.temp_root / 'm05-adopt'
        multi_root.mkdir(mode=0o700)
        sm.atomic_write(
            multi_root / 'deploy-local.compose.yml',
            'services:\n  mega2:\n    environment:\n'
            '      MEGA_DATABASE__DB_URL: "postgres://mega2:old-pg@postgres:5432/mega2"\n'
            '      MEGA_GIT__PUSH_AUTH: "token"\n'
            '  rustfs:\n    environment:\n      RUSTFS_ACCESS_KEY: "old-ak"\n      RUSTFS_SECRET_KEY: "old-sk"\n',
        )
        sm.atomic_write(multi_root / 'push-token', 'old-pt\n')
        before_multi = {p.name: p.read_bytes() for p in multi_root.iterdir()}

        with patch.object(sm, 'quiet', side_effect=make_probe_quiet(multi_svc='rustfs')):
            with self.assertRaisesRegex(sm.Refusal, '^LEGACY_AUTH_UNPROVEN$'):
                sm.adopt(
                    multi_root,
                    lambda v, *, read_only: sm.live_probe('proj', v, read_only=read_only, root=multi_root),
                    'storage-only',
                )
        self.assertEqual({p.name: p.read_bytes() for p in multi_root.iterdir()}, before_multi)

    def test_dl33_unmounted_top_level_driver_opts_volume_retained(self):
        # N1 / M04: declared-but-unmounted top-level volume carrying driver_opts must be treated as retained.
        pop_dir = self.temp_root / 'm04-pop-bind'
        pop_dir.mkdir(mode=0o700)
        (pop_dir / 'data.bin').write_bytes(b'retained-bytes')
        empty_dir = self.temp_root / 'm04-empty-bind'
        empty_dir.mkdir(mode=0o700)

        cases = (
            (
                'unmounted_local_bind_populated',
                {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(pop_dir)}},
                True,
            ),
            (
                'unmounted_nfs_driver_opts',
                {'driver_opts': {'type': 'nfs', 'o': 'addr=10.0.0.1,rw', 'device': ':/srv/export'}},
                True,
            ),
            (
                'unmounted_local_bind_empty_negative_control',
                {'driver': 'local', 'driver_opts': {'type': 'none', 'o': 'bind', 'device': str(empty_dir)}},
                False,
            ),
        )
        for label, vol_spec, expect_retained in cases:
            with self.subTest(case=label):
                dep_dir = self.temp_root / f'm04-{label}'
                proj_root = dep_dir / 'secrets' / 'demo'
                proj_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(proj_root, mode='storage-only')
                before = {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'}
                compose_path = dep_dir / 'compose.yml'
                compose_path.write_text('services:\n  mega2:\n    image: genedna/mega2:latest\n', encoding='utf-8')
                model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8.10.1-alpine3.23'},
                        'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                        'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                        },
                    },
                    'volumes': {
                        'unmounted-extra': vol_spec,
                    },
                }

                def fake_quiet(command, payload='', _model=model):
                    if command[:3] == ['docker', 'ps', '-aq']:
                        return ''
                    if command[:3] == ['docker', 'volume', 'ls']:
                        return ''
                    if command[:2] == ['docker', 'compose'] and '--format' in command:
                        return json.dumps(_model)
                    raise AssertionError(f'unexpected quiet: {command}')

                vals = {'deployment.mode': 'storage-only', 'deployment.project_name': 'demo'}
                with patch.object(sm, 'quiet', side_effect=fake_quiet):
                    self.assertEqual(sm.retained_mounts(model, vals, strict_config=True), expect_retained)
                    self.assertEqual(sm.inspect_model_storage('demo', model, vals), expect_retained)
                    self.assertEqual(sm.retained_project(proj_root, vals, False, model=model), expect_retained)

                    out, err = io.StringIO(), io.StringIO()
                    rc = app.cli_main(
                        ['--non-interactive', '--regenerate-secrets',
                         '--set', 'deployment.project_name=demo',
                         '--set', 'deployment.mode=storage-only',
                         '--set', f'compose.file={compose_path}'],
                        environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dep_dir)},
                        stdout=out,
                        stderr=err,
                    )
                    if expect_retained:
                        self.assertEqual(rc, 2)
                        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'ROTATION_REQUIRED')
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in proj_root.iterdir() if p.name != 'install.lock'},
                            before,
                        )
                    else:
                        self.assertEqual(rc, 0, err.getvalue())

    def test_dl33_live_probe_saved_push_token_requires_runtime_auth_and_mount(self):
        # Codex P1-01: saved compose/gateway requiring push-token needs active token auth, configured source & matching mount.
        base_vals = {
            sm.PG: 'pg-secret-pw',
            sm.ACCESS: 'acc-key-1',
            sm.S3: 'sec-key-1',
            'secrets.push_token': 'push-tok-expected',
        }
        for case_name, runtime_push_auth, runtime_profile, profile_has_ref, has_mount, runtime_tok, use_gw, expect_ok in (
            ('saved_compose_runtime_auth_none', 'none', 'gateway', True, True, 'push-tok-expected', False, False),
            ('saved_compose_omitted_auth_default_profile', None, None, False, True, 'push-tok-expected', False, False),
            ('saved_compose_missing_profile_reference', 'token', 'gateway', False, True, 'push-tok-expected', False, False),
            ('saved_compose_missing_mount', 'token', 'gateway', True, False, 'push-tok-expected', False, False),
            ('saved_compose_wrong_token', 'token', 'gateway', True, True, 'wrong-tok', False, False),
            ('saved_gateway_runtime_auth_none', 'none', 'gateway', True, True, 'push-tok-expected', True, False),
            ('saved_gateway_valid_control', 'token', 'gateway', True, True, 'push-tok-expected', True, True),
            ('saved_compose_positive_control', 'token', 'gateway', True, True, 'push-tok-expected', False, True),
        ):
            with self.subTest(case=case_name):
                root = self.temp_root / f'p101-{case_name}'
                root.mkdir(mode=0o700)
                if use_gw:
                    sm.atomic_write(root / 'gateway.json', json.dumps({
                        'services': {'nginx': {'labels': {'ai.gitmega.deploy-local.gateway': 'true'}}},
                    }))
                else:
                    sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps({
                        'services': {'mega2': {'environment': {'MEGA_GIT__PUSH_AUTH': 'token'}}},
                    }))

                def fake_quiet(command, payload=''):
                    if command[:2] == ['docker', 'ps']:
                        svc = command[-1].rsplit('=', 1)[1]
                        return f'cid-{svc}\n'
                    if command[:2] == ['docker', 'inspect'] and '{{json .Config.Env}}' in command:
                        cid = command[-1]
                        if cid == 'cid-rustfs':
                            return json.dumps([f'RUSTFS_ACCESS_KEY={base_vals[sm.ACCESS]}', f'RUSTFS_SECRET_KEY={base_vals[sm.S3]}'])
                        if cid == 'cid-rustfs-init':
                            return json.dumps([])
                        if cid == 'cid-mega2':
                            mega2_env = [
                                f'MEGA_DATABASE__DB_URL=postgres://mega2:{base_vals[sm.PG]}@postgres:5432/mega2',
                                f'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID={base_vals[sm.ACCESS]}',
                                f'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY={base_vals[sm.S3]}',
                            ]
                            if runtime_push_auth is not None:
                                mega2_env.append(f'MEGA_GIT__PUSH_AUTH={runtime_push_auth}')
                            if runtime_profile is not None:
                                mega2_env.append(f'MEGA_PROFILE={runtime_profile}')
                            return json.dumps(mega2_env)
                        return json.dumps([])
                    if command[:2] == ['docker', 'inspect'] and '{{json .Mounts}}' in command:
                        mnts = []
                        if has_mount:
                            mnts.append({'Destination': '/run/secrets/mega2-push-token'})
                        if runtime_profile == 'gateway':
                            mnts.append({'Destination': '/etc/mega2/config.gateway.toml'})
                        return json.dumps(mnts)
                    if command[:2] == ['docker', 'exec'] and 'cat' in command:
                        if command[-1] == '/etc/mega2/config.gateway.toml':
                            if profile_has_ref:
                                return '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                            return '[[git.push_tokens]]\nname = "unrelated"\ntoken = "static"\n'
                        return runtime_tok + '\n'
                    if command[:2] == ['docker', 'exec']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {command}')

                with patch.object(sm, '_verify_pg_auth', return_value=True), \
                     patch.object(sm, 'quiet', side_effect=fake_quiet):
                    self.assertEqual(
                        sm.live_probe('demo', dict(base_vals), read_only=True, root=root, address='postgres:5432'),
                        expect_ok,
                    )

    def test_dl33_live_probe_megaui_gateway_nginx_labels_allows_adoption(self):
        # Claude P1-1: megaui + gateway.json carries nginx gateway labels with no push-token and must adopt cleanly.
        root = self.temp_root / 'megaui-gw-adopt'
        root.mkdir(mode=0o700)
        sm.atomic_write(root / 'gateway.json', json.dumps({
            'services': {'nginx': {'labels': {'ai.gitmega.deploy-local.gateway': 'true'}}},
        }))
        vals = {
            sm.PG: 'pg-pw',
            sm.ACCESS: 'acc-1',
            sm.S3: 'sec-1',
            sm.ADMIN: 'adm-1',
            sm.AUTH: 'auth-1',
            sm.COLLAB: 'col-1',
            sm.MAIL: 'mail-1',
        }

        def fake_quiet(command, payload=''):
            if command[:2] == ['docker', 'ps']:
                return f"cid-{command[-1].rsplit('=', 1)[1]}\n"
            if command[:2] == ['docker', 'inspect'] and '{{json .Config.Env}}' in command:
                cid = command[-1]
                if cid == 'cid-rustfs':
                    return json.dumps([f'RUSTFS_ACCESS_KEY={vals[sm.ACCESS]}', f'RUSTFS_SECRET_KEY={vals[sm.S3]}'])
                if cid == 'cid-rustfs-init':
                    return json.dumps([])
                if cid == 'cid-mega2':
                    return json.dumps([
                        f'MEGA_DATABASE__DB_URL=postgres://mega2:{vals[sm.PG]}@postgres:5432/mega2',
                        f'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID={vals[sm.ACCESS]}',
                        f'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY={vals[sm.S3]}',
                        f'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN={vals[sm.ADMIN]}',
                    ])
                if cid == 'cid-megaui-next':
                    return json.dumps([
                        f'DATABASE_URL=postgres://mega2:{vals[sm.PG]}@postgres:5432/megaui',
                        f'BETTER_AUTH_SECRET={vals[sm.AUTH]}',
                        f'MEGA_COLLAB_INTERNAL_TOKEN={vals[sm.COLLAB]}',
                        f'MEGA2_INTERNAL_MAIL_BEARER={vals[sm.MAIL]}',
                        f'MEGA2_INTERNAL_ADMIN_BEARER={vals[sm.ADMIN]}',
                        f'S3_ACCESS_KEY_ID={vals[sm.ACCESS]}',
                        f'S3_ACCESS_KEY_SECRET={vals[sm.S3]}',
                    ])
                if cid == 'cid-megaui-collab':
                    return json.dumps([f'MEGA_COLLAB_INTERNAL_TOKEN={vals[sm.COLLAB]}'])
            if command[:2] == ['docker', 'exec']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, '_verify_pg_auth', return_value=True), \
             patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertTrue(sm.live_probe('demo', vals, read_only=True, root=root, address='postgres:5432'))

    def test_dl33_retained_project_conflicting_templates_and_regenerate_base_and_oci_false(self):
        # Claude P2-B + A05 + A08: conflicting base templates fail closed, CLI base_compose & oci.enabled=false succeed.
        overlay_doc = {'services': {'mega2': {'environment': {'MEGA_OCI__ENABLED': 'false'}}}}
        base_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8.10.1-alpine3.23'},
                'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {
                        'MEGA_OCI__ENABLED': 'true',
                        'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2@127.0.0.1:15433/mega2',
                    },
                },
            }
        }
        # A05: conflicting templates in $DEPLOY_DIR -> _resolve_base_compose raises -> retained_project returns True.
        dep_a05 = self.temp_root / 'p2b-a05'
        proj_a05 = dep_a05 / 'secrets' / 'demo'
        proj_a05.mkdir(parents=True, mode=0o700)
        shutil.copy2(REPO_ROOT / 'linux-storage-only-compose.yml', dep_a05 / 'linux-storage-only-compose.yml')
        shutil.copy2(REPO_ROOT / 'macos-orbstack-storage-only-compose.yml', dep_a05 / 'macos-orbstack-storage-only-compose.yml')
        sm.atomic_write(proj_a05 / 'deploy-local.compose.yml', json.dumps(overlay_doc))

        def fake_quiet_a05(command, payload=''):
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                files = [command[i + 1] for i, tok in enumerate(command) if tok == '-f']
                if len(files) == 1 and Path(files[0]) == proj_a05 / 'deploy-local.compose.yml':
                    raise sm.Refusal('PROBE_FAILED')
                return json.dumps(base_model)
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet_a05):
            self.assertTrue(sm.retained_project(
                proj_a05, {'deployment.mode': 'storage-only', 'deployment.project_name': 'demo'}, False, model=base_model,
            ))

        # A08 + P2-B.3: empty $DEPLOY_DIR (source resolves outside $DEPLOY_DIR) + legacy MEGA_OCI__ENABLED=false + --set oci.enabled=false -> rc 0.
        dep_ext = self.temp_root / 'p2b-ext'
        proj_ext = dep_ext / 'secrets' / 'demo'
        proj_ext.mkdir(parents=True, mode=0o700)
        sm.atomic_write(proj_ext / 'deploy-local.compose.yml', json.dumps(overlay_doc))
        sm.atomic_write(proj_ext / 'rustfs-secret', 'legacy-s3-secret\n')
        sm.atomic_write(proj_ext / 'rustfs-access', 'legacy-s3-access\n')
        sm.atomic_write(proj_ext / 'postgres-password', 'legacy-pg-pass\n')

        def fake_quiet_ext(command, payload=''):
            if command[:3] == ['docker', 'ps', '-aq']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                files = [command[i + 1] for i, tok in enumerate(command) if tok == '-f']
                if len(files) == 1 and Path(files[0]) == proj_ext / 'deploy-local.compose.yml':
                    raise sm.Refusal('PROBE_FAILED')
                return json.dumps(copy.deepcopy(base_model))
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet_ext):
            out, err = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ['--non-interactive', '--regenerate-secrets', '--dry-run',
                 '--set', 'deployment.project_name=demo',
                 '--set', 'deployment.mode=storage-only', '--set', 'deployment.platform=linux',
                 '--set', 'oci.enabled=false'],
                environ={'HOME': str(self.temp_root), 'MEGA2_DEPLOY_DIR': str(dep_ext)},
                stdout=out, stderr=err,
            )
            self.assertEqual(rc, 0, err.getvalue())
