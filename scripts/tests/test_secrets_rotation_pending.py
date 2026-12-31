import base64
import contextlib
import copy
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
STAGE = Path(__file__).resolve().parents[2]
from deploy_local.py import app as dl_app, options_schema as schema, secrets_mgr as sm


class Backend:
    def __init__(self, root):
        self.root = root
        self.password = 'old'
        self.events = []
        self.crash = False

    def login(self, role, password):
        assert role == 'mega2'
        self.events.append('direct')
        return password == self.password

    def alter(self, sql, password):
        wal = self.root / 'secrets-rotation.pending.json'
        assert wal.stat().st_mode & 0o777 == 0o600
        record = json.loads(wal.read_text())
        assert record['stage'] == 'pre-alter' and record['pending_new_secret'] == password
        assert record['role'] == 'mega2' and record['tx_id'] and record['old_secret_ref']
        assert sql == 'ALTER USER "mega2" PASSWORD %s'
        assert len(bytes.fromhex(password)) == 32
        self.events.append('alter')
        self.password = password
        if self.crash:
            raise InterruptedError()


def _guard_third_password(n):
    if n == 32:
        raise AssertionError('must not generate third password on resume')
    return 'probe' + '0' * (2 * n - 2) if n >= 2 else '00'


class Rotation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
        self.wal = self.root / 'secrets-rotation.pending.json'
        sm.ensure_project_secrets(self.root, mode='megaui', explicit_secrets={sm.PG: 'old'})
        self.pg = Backend(self.root)

    def test_dl84_fsync_before_alter_verify_then_publish(self):
        sync = sm.sync_dir

        def record(root):
            sync(root)
            self.pg.events.append('sync')

        with patch.object(sm, 'sync_dir', record):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(self.pg.events[:4], ['direct', 'sync', 'alter', 'direct'])
        self.assertFalse(self.wal.exists())
        for svc in ('postgres', 'mega2', 'website-db-init', 'megaui-next'):
            path = self.root / (svc + '.env')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn(self.pg.password, path.read_text())

    def test_dl84_restart_after_commit(self):
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], 'old')
        committed = self.pg.password
        with patch.object(sm.secrets, 'token_hex', side_effect=AssertionError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(self.pg.events.count('alter'), 1)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed)

    def test_dl84_cli_restart_resumes_without_regenerate_flag(self):
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(
                self.root,
                'mega2',
                self.pg,
                regenerate=True,
                expected_storage={
                    'source': str(self.root.parent / 'beta-bind'),
                    'target': '/var/lib/postgresql/data',
                    'pgdata': '/var/lib/postgresql/data',
                    'pgdata_explicit': True,
                },
            )

        def login(project, password, sql):
            self.assertEqual(project, 'beta')
            self.assertEqual(sql, 'BEGIN READ ONLY; SELECT current_user; ROLLBACK;')
            if password != self.pg.password:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.dict(sm.os.environ, {'MEGA2_DEPLOY_DIR': str(self.root.parents[1])}, clear=True), \
                patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'local_pg', side_effect=login), \
                patch.object(sm, 'quiet', side_effect=AssertionError), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli(['--non-interactive', '--set', 'deployment.project_name=beta', '--mode=megaui'])
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)

    def test_dl84_dry_run_and_default_no_writes(self):
        sm.rotate(self.root, 'mega2', self.pg, regenerate=True, dry_run=True)
        sm.rotate(self.root, 'mega2', self.pg)
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.pg.events, [])

    def test_dl84_failed_login_preserves_wal_and_old_files(self):
        # Pre-journal old-credential check rejects before creating WAL.
        with patch.object(self.pg, 'login', return_value=False), \
                self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.pg.events, [])

        # Post-ALTER login failure keeps WAL and old service env files intact.
        with patch.object(self.pg, 'login', side_effect=[True, False]), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], 'old')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.rotate(self.root, 'other', self.pg, regenerate=True)

    def test_dl84_retained_custom_bind_never_regenerates_offline(self):
        bind = self.root.parent / 'bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        source = self.root.parent / 'custom.yml'
        source.write_text('services: {}')
        model = {'services': {'postgres': {'volumes': [{'type': 'bind', 'source': str(bind),
                                                        'target': '/var/lib/postgresql'}]}}}

        def compose(command, *args):
            self.assertEqual(command[-3:], ['config', '--format', 'json'])
            self.assertIn(str(source), command)
            return json.dumps(model)

        def alter(project, password, sql):
            self.assertEqual(project, 'beta')
            if sql.startswith('ALTER ROLE'):
                self.assertTrue(self.wal.exists())
                self.assertEqual(password, 'old')
                new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                self.assertNotIn(new_pw, sql)
                self.assertIn("PASSWORD 'SCRAM-SHA-256$4096:", sql)
                self.pg.password = new_pw
                return ''
            if password != self.pg.password:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), patch.object(sm, 'quiet', side_effect=compose), \
                patch.object(sm, 'local_pg', side_effect=alter) as backend:
            sm.cli(['--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]), '--set', 'compose.file=' + str(source)])
        self.assertEqual(backend.call_count, 5)
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)
        self.assertFalse(self.wal.exists())

    def test_dl84_external_target_only(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        before = (self.root / 'megaui-next.env').read_bytes()
        sm.rotate(self.root, 'mega2', self.pg, regenerate=True, external='pg.invalid:5432')
        self.assertEqual(before, (self.root / 'megaui-next.env').read_bytes())
        self.assertIn(self.pg.password + '@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())

    def test_dl84_loopback_trust_rejected_and_resume_runs_alter(self):
        # Pure loopback-trust backend must never pass PgRotation.login.
        trust_pg = sm.PgRotation(lambda _pw, _sql: 'mega2\n', 'old')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            trust_pg.login('mega2', 'wrong-password')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            trust_pg.login('mega2', 'old')

        # Simulate pre-alter crash with a real container that has 127.0.0.1 trust
        # and non-loopback scram-sha-256 auth.
        bind_dir = self.root.parent / 'loopback-trust-bind'
        (bind_dir / '18' / 'docker').mkdir(parents=True)
        (bind_dir / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        targets = sm.rotation_targets(self.root, 'mega2', None)
        pending_new = 'ab' * 32
        record = {
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '01' * 16,
            'pending_new_secret': pending_new,
            'pg_bind': {
                'source': os.path.realpath(bind_dir),
                'target': '/var/lib/postgresql',
                'pgdata': '/var/lib/postgresql/18/docker',
                'pgdata_explicit': False,
            },
        }
        sm.atomic_write(self.wal, json.dumps(record, sort_keys=True))
        state = {'db_password': 'old', 'alters': 0}

        def fake_quiet(command, payload='', env=None):
            if command[:2] == ['docker', 'ps']:
                return 'pg-cid-1\n'
            if command[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in command:
                    return json.dumps([])
                if '{{json .Mounts}}' in command:
                    return json.dumps([{'Type': 'bind', 'Source': os.path.realpath(bind_dir), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in command:
                    return 'postgres:18.7-alpine3.24\n'
            if command[:3] == ['docker', 'exec', '-i']:
                script = command[6]
                self.assertNotIn('-h 127.0.0.1', script)
                self.assertIn('hostname -i', script)
                pw, sql = payload.split('\n', 1)
                if sql.startswith('ALTER ROLE'):
                    self.assertEqual(pw, 'old')
                    self.assertIn("PASSWORD 'SCRAM-SHA-256$4096:", sql)
                    self.assertNotIn(pending_new, sql)
                    state['alters'] += 1
                    state['db_password'] = pending_new
                    return ''
                if pw != state['db_password']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(f'unexpected command: {command}')

        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1])])
        self.assertEqual(state['alters'], 1)
        self.assertEqual(state['db_password'], pending_new)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], pending_new)

    def test_dl84_external_cli_rotation_and_crash_resume(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        before_web = (self.root / 'megaui-next.env').read_bytes()

        biz_dsn_file = self.root.parent / 'ext-biz.dsn'
        admin_dsn_file = self.root.parent / 'ext-admin.dsn'
        sm.atomic_write(biz_dsn_file, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(admin_dsn_file, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')

        ext_state = {'mega2_pw': 'old', 'alters': 0, 'logins': []}

        def fake_psql(command, payload='', env=None):
            self.assertEqual(command[0], 'psql')
            dsn = command[-1]
            self.assertNotIn(':old@', dsn)
            self.assertNotIn(':adminpw@', dsn)
            self.assertIsNotNone(env)
            self.assertEqual(env.get('PGPASSFILE'), sm.os.devnull)
            pw = env.get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                self.assertEqual(dsn, 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require')
                self.assertEqual(pw, 'adminpw')
                new_secret = json.loads(self.wal.read_text())['pending_new_secret']
                self.assertNotIn(new_secret, sql)
                self.assertIn("PASSWORD 'SCRAM-SHA-256$4096:", sql)
                ext_state['alters'] += 1
                ext_state['mega2_pw'] = new_secret
                return ''
            if dsn == 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require':
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            self.assertEqual(dsn, 'postgres://mega2@pg.invalid:5432/db?sslmode=require')
            ext_state['logins'].append(pw)
            if pw != ext_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        real_publish = sm.publish

        def crash_publish(root, env_map, **kwargs):
            raise InterruptedError('crash before publish')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=crash_publish), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])

        self.assertTrue(self.wal.exists())
        record = json.loads(self.wal.read_text())
        self.assertEqual(record['external'], 'pg.invalid:5432')
        self.assertEqual(record['role'], 'mega2')
        committed_pw = record['pending_new_secret']
        self.assertEqual(ext_state['alters'], 1)
        self.assertIn('old@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())

        # Crash resume without --regenerate-secrets and with no local postgres.env.
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=real_publish), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
            ])

        self.assertEqual(ext_state['alters'], 1)
        self.assertFalse(self.wal.exists())
        self.assertEqual(before_web, (self.root / 'megaui-next.env').read_bytes())
        self.assertIn(committed_pw + '@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())

        # Also verify external DSN overrides any leftover local postgres.env.
        sm.atomic_write(self.root / 'postgres.env', 'POSTGRES_PASSWORD=local-only\n')
        sm.atomic_write(biz_dsn_file, f'postgres://mega2:{committed_pw}@pg.invalid/db?sslmode=require\n')
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=fake_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])
        self.assertEqual(ext_state['alters'], 2)
        self.assertEqual(sm.read_env(self.root / 'postgres.env')['POSTGRES_PASSWORD'], 'local-only')
        self.assertIn(ext_state['mega2_pw'] + '@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())
        # Codex R28 P2: repeating recovery call without --regenerate-secrets after completed external rotation
        # is a clean no-op even when leftover local postgres.env remains on disk (0 ALTERs, files unchanged).
        before_repeat_m2 = (self.root / 'mega2.env').read_bytes()
        before_repeat_pg = (self.root / 'postgres.env').read_bytes()
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=AssertionError('completed no-op must not run psql')):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])
        self.assertEqual(ext_state['alters'], 2)
        self.assertEqual((self.root / 'mega2.env').read_bytes(), before_repeat_m2)
        self.assertEqual((self.root / 'postgres.env').read_bytes(), before_repeat_pg)
        # Claude R28 P2-1: target-identity mismatches (other_host, other_port, other_role) refuse UNKNOWN_ARGUMENT,
        # and WAL-gone-under-lock external completion succeeds cleanly even with leftover postgres.env.
        other_dsn_file = self.root.parent / 'other_ext.dsn'
        for m_name, m_dsn in (
            ('other_host', f'postgres://mega2:{committed_pw}@pg-other.invalid/db?sslmode=require\n'),
            ('other_port', f'postgres://mega2:{committed_pw}@pg.invalid:6543/db?sslmode=require\n'),
            ('other_role', f'postgres://other:{committed_pw}@pg.invalid/db?sslmode=require\n'),
        ):
            sm.atomic_write(other_dsn_file, m_dsn)
            with self.subTest(ext_noop_mismatch=m_name), \
                    patch.object(sm, 'inspect_volumes', return_value=True), \
                    patch.object(sm, 'quiet', side_effect=AssertionError('mismatch must not run psql')), \
                    self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
                sm.cli([
                    '--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                    '--secret-file', 'database.external_mega2_url=' + str(other_dsn_file),
                    '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
                ])
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, '_observe_pending_wal_tx', return_value='tx-wal-gone-r29'), \
                patch.object(sm, 'quiet', side_effect=AssertionError('wal-gone no-op must not run psql')):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])
        self.assertEqual(ext_state['alters'], 2)
        self.assertEqual((self.root / 'mega2.env').read_bytes(), before_repeat_m2)
        self.assertEqual((self.root / 'postgres.env').read_bytes(), before_repeat_pg)
        # Claude R29 P2-2: secondary negative branches of _completed_generation_for_target
        # (admin-only mismatched target, malformed DSN, mixed-identity DSN, missing dir, db.mode='external').
        bad_admin_f = self.root.parent / 'bad_admin.dsn'
        sm.atomic_write(bad_admin_f, 'postgres://pgadmin:pw@pg-other.invalid:5432/postgres?sslmode=require\n')
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_admin_url=' + str(bad_admin_f),
            ])
        other_web_f = self.root.parent / 'other_web_biz.dsn'
        sm.atomic_write(other_web_f, f'postgres://mega2:{committed_pw}@pg-other.invalid:5432/megaui?sslmode=require\n')
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_megaui_url=' + str(other_web_f),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])
        self.assertFalse(sm._completed_generation_for_target(self.root.parent / 'nonexistent-root', {'deployment.mode': 'megaui'}))
        self.assertFalse(sm._completed_generation_for_target(self.root, {'deployment.mode': 'megaui', 'database.mode': 'external'}))
        self.assertFalse(sm._completed_generation_for_target(self.root, {'deployment.mode': 'megaui', 'database.external_mega2_url': 'not-a-dsn'}))
        self.assertFalse(sm._completed_generation_for_target(self.root, {
            'deployment.mode': 'megaui',
            'database.external_mega2_url': f'postgres://mega2:{committed_pw}@pg.invalid:5432/db',
            'database.external_megaui_url': f'postgres://mega2:{committed_pw}@pg-other.invalid:5432/megaui',
        }))
        self.assertFalse(sm._completed_generation_for_target(self.root, {
            'deployment.mode': 'megaui',
            'database.external_admin_url': 'postgres://pgadmin:pw@pg-other.invalid:5432/postgres',
        }))

    def test_dl84_sync_dir_oserror_prevents_premature_alter_and_retries(self):
        real_sync = sm.sync_dir

        def fail_sync(_root):
            raise OSError('simulated sync failure')

        with patch.object(sm, 'sync_dir', side_effect=fail_sync), self.assertRaises(OSError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        self.assertEqual(self.pg.events, ['direct'])

        # Repeated sync failure on resume must still prevent ALTER mutation.
        with patch.object(sm, 'sync_dir', side_effect=fail_sync), self.assertRaises(OSError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(self.pg.events, ['direct'])
        self.assertEqual(sm.saved_values(self.root)[sm.PG], 'old')

        def record_sync(root):
            real_sync(root)
            self.pg.events.append('sync')

        with patch.object(sm, 'sync_dir', side_effect=record_sync):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(self.pg.events[:6], ['direct', 'sync', 'direct', 'direct', 'alter', 'direct'])
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)

    def test_dl84_pending_wal_blocks_wizard_prepare_and_dangling_symlink(self):
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(sm._has_pending_wal(self.root))

        with self.assertRaisesRegex(sm.Refusal, 'ROTATION_PENDING'):
            sm.wizard([str(self.root), 'megaui', 'postgres:5432', 'keep', '', '', ''])
        with self.assertRaisesRegex(sm.Refusal, 'ROTATION_PENDING'):
            sm.prepare(self.root, {'deployment.mode': 'megaui'}, False, 'postgres:5432')
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            rc = sm.main(['wizard', str(self.root), 'megaui', 'postgres:5432', 'keep', '', '', ''])
        self.assertEqual(rc, 2)
        self.assertIn('ROTATION_PENDING', err.getvalue())

        # Dangling symlink at WAL path must fail closed everywhere, never silently bypass.
        self.wal.unlink()
        self.wal.symlink_to(self.root / 'missing-wal-target.json')
        self.assertTrue(sm._has_pending_wal(self.root))
        with self.assertRaisesRegex(sm.Refusal, 'ROTATION_PENDING'):
            sm.wizard([str(self.root), 'megaui', 'postgres:5432', 'keep', '', '', ''])
        with self.assertRaisesRegex(sm.Refusal, 'ROTATION_PENDING'):
            sm.prepare(self.root, {'deployment.mode': 'megaui'}, False, 'postgres:5432')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError), \
                self.assertRaisesRegex(sm.Refusal, '^(UNSAFE_PATH|ROTATION_PENDING|INVALID_ROTATION_RECORD)$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1])])

    def test_dl84_dry_run_cannot_be_overridden_by_set(self):
        for extra in (
            ['--dry-run', '--set', 'deployment.dry_run=false'],
            ['--set', 'deployment.dry_run=false', '--dry-run'],
            ['--dry-run', '--set=deployment.dry_run=false'],
        ):
            with patch.object(sm, 'quiet', side_effect=AssertionError), \
                    self.assertRaisesRegex(sm.Refusal, 'CONFLICTING_ARGUMENT'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]), *extra,
                ])
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], 'old')

    def test_dl84_scram_sha256_verifier_matches_rfc5802(self):
        # Official RFC 7677 Section 3 SCRAM-SHA-256 test vector (RFC 5802 derivation).
        rfc_salt = base64.b64decode('W22ZaJ0SNY7soEsUEjb6gQ==')
        self.assertEqual(
            sm.scram_sha256_verifier('pencil', salt=rfc_salt, iterations=4096),
            'SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ==$'
            'WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY=:wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU=',
        )

        salt = b'0123456789abcdef'
        secret = 'a' * 64
        verifier = sm.scram_sha256_verifier(secret, salt=salt, iterations=4096)
        salted = hashlib.pbkdf2_hmac('sha256', secret.encode('utf-8'), salt, 4096, dklen=32)
        stored = hashlib.sha256(hmac.new(salted, b'Client Key', hashlib.sha256).digest()).digest()
        server = hmac.new(salted, b'Server Key', hashlib.sha256).digest()
        expected = (f'SCRAM-SHA-256$4096:{base64.b64encode(salt).decode("ascii")}'
                    f'${base64.b64encode(stored).decode("ascii")}:{base64.b64encode(server).decode("ascii")}')
        self.assertEqual(verifier, expected)

        sent = []
        rot = sm.PgRotation(lambda pw, sql: sent.append((pw, sql)) or '', 'old-pw')
        rot.alter('ALTER USER "mega2" PASSWORD %s', secret)
        self.assertEqual(len(sent), 1)
        pw_used, sql = sent[0]
        self.assertEqual(pw_used, 'old-pw')
        self.assertNotIn(secret, sql)
        self.assertTrue(re.fullmatch(
            r'ALTER ROLE "mega2" PASSWORD \'SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+\';',
            sql,
        ))

    def test_dl84_named_volume_no_containers_refuses_offline_regenerate_and_preserves_address(self):
        old_pg = sm.saved_values(self.root)[sm.PG]
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:25432/mega2'}},
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }

        def make_quiet(has_volume):
            def _q(cmd, payload='', env=None):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(model)
                if cmd[:3] == ['docker', 'volume', 'ls']:
                    return 'beta_mega2-postgres\n' if has_volume else ''
                if cmd[:2] == ['docker', 'ps']:
                    return ''
                raise AssertionError(cmd)
            return _q

        with patch.object(sm, 'quiet', side_effect=make_quiet(True)), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertEqual(sm.saved_values(self.root)[sm.PG], old_pg)

        # Empty volumes preserve compose-derived PG address during offline regeneration.
        with patch.object(sm, 'quiet', side_effect=make_quiet(False)):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        new_pg = sm.saved_values(self.root)[sm.PG]
        self.assertNotEqual(new_pg, old_pg)
        self.assertIn(f'{new_pg}@127.0.0.1:25432/mega2', (self.root / 'mega2.env').read_text(encoding='utf-8'))

    def test_dl84_explicit_external_loopback_endpoint_resumes_after_commit(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@127.0.0.1:15433/db?sslmode=disable\n')
        biz_dsn = self.root.parent / 'loopback-biz.dsn'
        admin_dsn = self.root.parent / 'loopback-admin.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@127.0.0.1:15433/db?sslmode=disable\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:adminpw@127.0.0.1:15433/postgres?sslmode=disable\n')
        state = {'pw': 'old', 'alters': 0}

        def fake_psql(command, payload='', env=None):
            self.assertEqual(command[0], 'psql')
            dsn = command[-1]
            pw = env.get('PGPASSWORD')
            if payload.strip().startswith('ALTER ROLE "mega2" PASSWORD '):
                self.assertEqual(pw, 'adminpw')
                new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                state['alters'] += 1
                state['pw'] = new_pw
                return ''
            if dsn == 'postgres://pgadmin@127.0.0.1:15433/postgres?sslmode=disable':
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != state['pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        real_publish = sm.publish
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash before publish')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn),
            ])
        self.assertTrue(self.wal.exists())
        committed = json.loads(self.wal.read_text())['pending_new_secret']

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=real_publish), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn),
            ])
        self.assertEqual(state['alters'], 1)
        self.assertFalse(self.wal.exists())
        self.assertIn(committed + '@127.0.0.1:15433/db?sslmode=disable', (self.root / 'mega2.env').read_text(encoding='utf-8'))

    def test_dl84_inconclusive_probe_transport_error_preserves_wal_and_refuses_publish(self):
        # Negative control returning PROBE_FAILED (disconnected container) after trust positive must raise PROBE_FAILED.
        calls = []

        def flaky_run(pw, _sql):
            calls.append(pw)
            if len(calls) == 1:
                return 'mega2\n'
            raise sm.Refusal('PROBE_FAILED')

        rot = sm.PgRotation(flaky_run, 'old')
        with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
            rot.login('mega2', 'any')

        # Simulate pre-alter WAL with all-old env and an external backend where positive returns mega2,
        # negative control raises PROBE_FAILED, and alter_run counts admin writes.
        targets = sm.rotation_targets(self.root, 'mega2', None)
        pending_new = 'cd' * 32
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2', 'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter', 'tx_id': '02' * 16, 'pending_new_secret': pending_new,
        }, sort_keys=True))
        before_env = (self.root / 'postgres.env').read_bytes()

        alter_calls = 0

        def alter_run(_pw, _sql):
            nonlocal alter_calls
            alter_calls += 1
            return ''

        rot_resume = sm.PgRotation(
            lambda pw, _sql: 'mega2\n' if pw == pending_new else (_ for _ in ()).throw(sm.Refusal('PROBE_FAILED')),
            'old',
            alter_run=alter_run,
        )
        with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
            sm.rotate(self.root, 'mega2', rot_resume, regenerate=True)
        self.assertEqual(alter_calls, 0)
        self.assertTrue(self.wal.exists())
        self.assertEqual((self.root / 'postgres.env').read_bytes(), before_env)

        # Verify quiet() classifies psql auth failure vs transport error accurately.
        fake_auth_fail = sm.subprocess.CompletedProcess(['psql'], 2, stdout='', stderr='psql: error: FATAL:  password authentication failed for user "mega2"\n')
        fake_conn_fail = sm.subprocess.CompletedProcess(['psql'], 2, stdout='', stderr='psql: error: connection to server failed: Connection refused\n')
        with patch.object(sm.subprocess, 'run', return_value=fake_auth_fail):
            with self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
                sm.quiet(['psql', 'postgres://mega2@127.0.0.1/mega2'], 'SELECT 1;')
        with patch.object(sm.subprocess, 'run', return_value=fake_conn_fail):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.quiet(['psql', 'postgres://mega2@127.0.0.1/mega2'], 'SELECT 1;')

    def test_dl84_local_rotation_refuses_external_or_mismatched_endpoint_before_wal(self):
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db\n')
        before_mega2 = (self.root / 'mega2.env').read_bytes()
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.pg.events, [])
        self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

    def test_dl84_cli_and_project_dry_run_never_writes_wal_or_alters(self):
        bind = self.root.parent / 'dry-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}

        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')):
            sm.regenerate_project(
                self.root,
                {'deployment.mode': 'megaui', 'paths.postgres_dir': str(bind)},
                existing=True,
                dry_run=True,
            )
            with patch('sys.stdout', new_callable=io.StringIO) as out:
                sm.cli([
                    '--dry-run', '--non-interactive', '--regenerate-secrets',
                    '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                    '--set', f'paths.postgres_dir={bind}',
                ])
        self.assertIn('beta', out.getvalue())
        self.assertFalse(self.wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)

        # Codex R29 P2: retained paths.postgres_dir --dry-run runs target/consumer checks even without gateway.json,
        # failing ROTATION_TARGET_MISSING when mega2.env is absent (with 0 docker/psql calls).
        no_m2_dep = self.root.parents[2] / 'r30-dry-missing-m2'
        no_m2_sec = no_m2_dep / 'secrets' / 'betanom2'
        no_m2_sec.mkdir(parents=True, mode=0o700)
        sm.atomic_write(no_m2_sec / 'postgres.env', 'POSTGRES_PASSWORD=old-pw\n')
        self.assertFalse((no_m2_sec / 'gateway.json').exists())
        before_nom2 = (no_m2_sec / 'postgres.env').read_bytes()
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.cli([
                '--dry-run', '--non-interactive', '--regenerate-secrets',
                '-p', 'betanom2', '--mode=megaui',
                '--deploy-dir', str(no_m2_dep),
                '--set', f'paths.postgres_dir={bind}',
            ])
        self.assertEqual((no_m2_sec / 'postgres.env').read_bytes(), before_nom2)
        self.assertFalse((no_m2_sec / sm.WAL).exists())

        # Claude R30 P2-3 + Claude R31 P2-1 & Codex R31 P2: retained paths.postgres_dir --dry-run (no gateway.json) checks mismatched credentials, payload size (only overflowing post-rotation), & inline consumers.
        old_pg = sm.saved_values(self.root)[sm.PG]
        size_dep = self.root.parents[2] / 'r31-dry-size'
        size_sec = size_dep / 'secrets' / 'betasize'
        size_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(size_sec, mode='megaui', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:15433')
        m2_big = size_sec / 'mega2.env'
        m2_cur = m2_big.read_text(encoding='utf-8')
        pad_len = max(0, sm.MAX_CREDENTIAL_FILE_BYTES - len(m2_cur.encode('utf-8')) - 20)
        m2_big.write_text('EXTRA=' + ('x' * pad_len) + '\n' + m2_cur, encoding='utf-8')
        m2_big.chmod(0o600)
        self.assertLessEqual(m2_big.stat().st_size, sm.MAX_CREDENTIAL_FILE_BYTES)
        before_big = m2_big.read_bytes()
        self.assertFalse((size_sec / 'gateway.json').exists())
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
            sm.cli([
                '--dry-run', '--non-interactive', '--regenerate-secrets',
                '-p', 'betasize', '--mode=megaui',
                '--deploy-dir', str(size_dep),
                '--set', f'paths.postgres_dir={bind}',
            ])
        self.assertEqual(m2_big.read_bytes(), before_big)

        # Codex R31 P2: mismatched postgres.env vs DSNs refuses CREDENTIAL_CONFLICT across dry-run & live rotate() and dry-run sm.cli (0 writes, 0 backend calls),
        # while WAL resume with mixed old/new passwords still proceeds cleanly.
        mis_dep = self.root.parents[2] / 'r32-mismatched-pg'
        mis_sec = mis_dep / 'secrets' / 'betamis'
        mis_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(mis_sec, mode='megaui', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:15433')
        sm.atomic_write(mis_sec / 'postgres.env', 'POSTGRES_PASSWORD=different\n')
        before_mis = {p.name: p.read_bytes() for p in mis_sec.iterdir()}
        class _NoTouchBackend:
            def login(self, _r, _p): raise AssertionError('must not login')
            def alter(self, _s, _p): raise AssertionError('must not alter')
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')):
            for dry_opt in (True, False):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.rotate(mis_sec, 'mega2', _NoTouchBackend(), regenerate=True, dry_run=dry_opt, mode='megaui')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--dry-run', '--non-interactive', '--regenerate-secrets',
                    '-p', 'betamis', '--mode=megaui',
                    '--deploy-dir', str(mis_dep),
                    '--set', f'paths.postgres_dir={bind}',
                ])
        self.assertEqual({p.name: p.read_bytes() for p in mis_sec.iterdir()}, before_mis)
        # Mixed old/new during interrupted WAL resume still succeeds cleanly.
        mis_new = 'aa' * 32
        mis_targets = sm.rotation_targets(mis_sec, 'mega2', None, mode='megaui')
        sm.atomic_write(mis_sec / sm.WAL, json.dumps({
            'role': 'mega2', 'external': None,
            'old_secret_ref': sorted(f'{n}:{k}' for n, k in mis_targets),
            'stage': 'pre-alter', 'tx_id': 'b2' * 16, 'pending_new_secret': mis_new,
        }, sort_keys=True))
        class _MixedResumeBackend:
            def login(self, _r, pw): return pw == mis_new
            def alter(self, _s, _p): raise AssertionError('already altered')
        sm.rotate(mis_sec, 'mega2', _MixedResumeBackend(), regenerate=True, dry_run=False, mode='megaui')
        self.assertFalse((mis_sec / sm.WAL).exists())
        self.assertEqual(sm.saved_values(mis_sec)[sm.PG], mis_new)

        inl_dep = self.root.parents[2] / 'r31-dry-inline'
        inl_sec = inl_dep / 'secrets' / 'betainl'
        inl_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(inl_sec, mode='megaui', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        sm.atomic_write(inl_sec / 'deploy-local.compose.yml', json.dumps({
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pg}@127.0.0.1:15433/mega2'}},
            },
        }))
        self.assertFalse((inl_sec / 'gateway.json').exists())
        before_inl = (inl_sec / 'mega2.env').read_bytes()
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--dry-run', '--non-interactive', '--regenerate-secrets',
                '-p', 'betainl', '--mode=megaui',
                '--deploy-dir', str(inl_dep),
                '--set', f'paths.postgres_dir={bind}',
            ])
        self.assertEqual((inl_sec / 'mega2.env').read_bytes(), before_inl)

        # Standalone secrets_mgr.py invocation in isolated mode also works cleanly.
        proc = sm.subprocess.run(
            [sys.executable, '-I', '-B', str(STAGE / 'scripts' / 'deploy_local' / 'py' / 'secrets_mgr.py'),
             '--dry-run', '--non-interactive', '--regenerate-secrets',
             '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.wal.exists())

        # Pending WAL + --dry-run without --regenerate-secrets raises ROTATION_PENDING with zero writes.
        sm.atomic_write(self.wal, json.dumps({'tx_id': '01', 'role': 'mega2', 'external': None,
                                              'old_secret_ref': [], 'stage': 'pre-alter',
                                              'pending_new_secret': 'aa' * 32}))
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm.cli(['--dry-run', '--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1])])

    def test_dl84_non_pgdata_or_mixed_binds_with_named_volume_refuses_offline_regenerate(self):
        old_pg = sm.saved_values(self.root)[sm.PG]
        redis_bind = self.root.parent / 'redis-bind'
        redis_bind.mkdir()
        (redis_bind / 'appendonly.aof').write_text('data')
        pg_init_bind = self.root.parent / 'pg-init-bind'
        pg_init_bind.mkdir()
        (pg_init_bind / '01.sql').write_text('SELECT 1;')

        mixed_models = [
            (
                {
                    'services': {
                        'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                        'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                        'redis': {'volumes': [{'type': 'bind', 'source': str(redis_bind), 'target': '/data'}]},
                    },
                    'volumes': {'mega2-postgres': {}},
                },
                [],
            ),
            (
                {
                    'services': {
                        'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                        'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                    },
                    'volumes': {'mega2-postgres': {}},
                },
                ['--set', f'paths.redis_dir={redis_bind}'],
            ),
            (
                {
                    'services': {
                        'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                        'postgres': {'volumes': [
                            {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'},
                            {'type': 'bind', 'source': str(pg_init_bind), 'target': '/docker-entrypoint-initdb.d'},
                        ]},
                    },
                    'volumes': {'mega2-postgres': {}},
                },
                [],
            ),
        ]

        for model, extra_args in mixed_models:
            def _q(cmd, payload='', env=None, _m=model):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(_m)
                if cmd[:3] == ['docker', 'volume', 'ls']:
                    return 'beta_mega2-postgres\n'
                if cmd[:2] == ['docker', 'ps']:
                    return ''
                raise AssertionError(cmd)

            with patch.object(sm, 'quiet', side_effect=_q), \
                    patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                    self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                    '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
                    *extra_args,
                ])
            self.assertFalse(self.wal.exists())
            self.assertEqual(sm.saved_values(self.root)[sm.PG], old_pg)

    def test_dl84_missing_postgres_env_with_saved_loopback_dsn_refuses_overwrite(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@127.0.0.1:15433/db?sslmode=disable\n')
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }

        def _q(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return ''
            if cmd[:2] == ['docker', 'ps']:
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=_q), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertFalse((self.root / 'postgres.env').exists())
        self.assertFalse(self.wal.exists())
        after = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}
        self.assertEqual(after, before)

    def test_dl84_first_run_stopped_container_and_trust_backend_refuse_before_wal(self):
        bind = self.root.parent / 'pgdata-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql/data'}]},
            }
        }
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}

        # Case A: stopped postgres container -> PROBE_FAILED, no WAL, no ALTER.
        def stopped_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=stopped_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertFalse(self.wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}, before)

        # Case B: trust backend (accepts any password) -> ROTATION_LOGIN_FAILED, no WAL, zero ALTER.
        alters = 0

        def trust_quiet(cmd, payload='', env=None):
            nonlocal alters
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind), 'Destination': '/var/lib/postgresql/data'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                _pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    alters += 1
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=trust_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertEqual(alters, 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}, before)

        # Case C: external admin probe fails before WAL is written.
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db\n')
        biz_dsn = self.root.parent / 'adm-check-biz.dsn'
        admin_dsn = self.root.parent / 'adm-check-admin.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:badpw@pg.invalid:5432/postgres\n')

        def ext_admin_fail(cmd, payload='', env=None):
            dsn = cmd[-1]
            pw = env.get('PGPASSWORD')
            if 'pgadmin@' in dsn:
                raise sm.Refusal('AUTH_REJECTED')
            if pw != 'old':
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'quiet', side_effect=ext_admin_fail), \
                self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn),
            ])
        self.assertFalse(self.wal.exists())

    def test_dl84_wizard_pending_wal_error_names_project_mode_and_omits_regenerate_flag(self):
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2', 'external': None, 'old_secret_ref': [],
            'stage': 'pre-alter', 'tx_id': '01', 'pending_new_secret': 'aa' * 32,
        }))
        tmp_dir = self.root.parent / 'wiz-tmp'
        tmp_dir.mkdir(mode=0o700)
        deploy_dir = self.root.parents[1]
        script = f"""
set -euo pipefail
export MEGA2_DEPLOY_LANG="en"
source "{STAGE / 'deploy-local.sh'}"; dl_ensure_modules
TMP_DIR="{tmp_dir}"; TUI_LOG="{tmp_dir}/tui.log"
DEPLOY_DIR="{deploy_dir}"; STATE_DIR="{deploy_dir}"; GATEWAY_DIR="{self.root}"
PROJECT="beta"; MODE="storage"; ACCESS="local"; PORT_MEGA2="9000"
VOL_DIR_POSTGRES=""; VOL_DIR_RUSTFS=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
dl06_validate_scope_evidence() {{ :; }}
die() {{ echo "$1" >&2; exit 2; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
        proc = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn('-p beta', proc.stderr)
        self.assertIn('--mode storage-only', proc.stderr)
        self.assertIn(f'MEGA2_DEPLOY_DIR={deploy_dir}', proc.stderr)
        self.assertIn('repository root', proc.stderr)
        self.assertNotIn('--regenerate-secrets', proc.stderr)

    def test_dl84_dsn_filtering_and_query_password_rejection(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(
            self.root / 'megaui-next.env',
            'DATABASE_URL=postgres://mega-ui:otherpw@other.invalid/megaui\n',
        )
        sm.atomic_write(
            self.root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db\n',
        )
        found = sm._find_external_env_target(self.root)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], 'mega2')
        self.assertEqual(found[1], 'pg.invalid:5432')

        for bad_dsn in (
            'postgres://mega2:old@pg.invalid/db?password=leak',
            'postgres://mega2:old@pg.invalid/db?passfile=/tmp/pgpass',
        ):
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm._dsn_without_password(bad_dsn)
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm._dsn_target_identity(bad_dsn)

        seen_envs = []

        def capture_env(cmd, payload='', env=None):
            seen_envs.append(dict(env or {}))
            return 'mega2\n'

        with patch.dict(sm.os.environ, {
            'PGSERVICE': 'badsvc',
            'PGSERVICEFILE': '/tmp/bad',
            'PGOPTIONS': '-c foo=bar',
            'PGSSLMODE': 'disable',
            'PGHOSTADDR': '1.2.3.4',
        }, clear=False), patch.object(sm, 'quiet', side_effect=capture_env):
            sm.external_pg('postgres://mega2:old@pg.invalid/db?sslmode=require', 'old', 'SELECT 1;')
        self.assertEqual(len(seen_envs), 1)
        for cleared in ('PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS', 'PGSSLMODE', 'PGHOSTADDR'):
            self.assertNotIn(cleared, seen_envs[0])
        self.assertEqual(seen_envs[0]['PGPASSFILE'], sm.os.devnull)
        self.assertEqual(seen_envs[0]['PGPASSWORD'], 'old')

    def test_dl84_dry_run_and_print_config_redact_all_secret_canaries(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        biz_dsn = self.root.parent / 'canary-biz.dsn'
        admin_dsn = self.root.parent / 'canary-admin.dsn'
        export_dsn = self.root.parent / 'canary-export.dsn'
        biz_canary = 'CANARY_BIZ_SECRET_9911'
        admin_canary = 'CANARY_ADMIN_SECRET_8822'
        export_canary = 'CANARY_EXPORT_SECRET_7733'
        sm.atomic_write(biz_dsn, f'postgres://mega2:{biz_canary}@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(admin_dsn, f'postgres://pgadmin:{admin_canary}@pg.invalid:5432/postgres?sslmode=require\n')
        sm.atomic_write(export_dsn, f'postgres://exporter:{export_canary}@pg.invalid:5432/mega2?sslmode=require\n')

        clean_red_root = self.root.parents[2] / 'dry-redaction-proj' / 'secrets' / 'redproj'
        for mode_flag in ('--dry-run', '--print-config'):
            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=AssertionError('must not touch docker/psql')), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                sm.cli([
                    '--non-interactive', mode_flag,
                    '-p', 'redproj', '--mode=megaui',
                    '--deploy-dir', str(clean_red_root.parents[1]),
                    '--secret-file', f'database.external_mega2_url={biz_dsn}',
                    '--secret-file', f'database.external_admin_url={admin_dsn}',
                    '--secret-file', f'database.external_export_url={export_dsn}',
                ])
            raw_out = out.getvalue()
            for canary in (biz_canary, admin_canary, export_canary):
                self.assertNotIn(canary, raw_out)
            doc = json.loads(raw_out)
            self.assertEqual(doc['values']['deployment.project_name'], 'redproj')
            self.assertEqual(doc['values']['database.external_mega2_url'], '<redacted>')
            self.assertEqual(doc['values']['database.external_admin_url'], '<redacted>')
            self.assertEqual(doc['values']['database.external_export_url'], '<redacted>')
        sm.atomic_write(self.root / 'mega2.env', f'MEGA_DATABASE__DB_URL=postgres://mega2:{biz_canary}@pg.invalid/db?sslmode=require\n')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not touch docker/psql')), \
                patch('sys.stdout', new_callable=io.StringIO) as out_reg:
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '--dry-run',
                '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])
        for canary in (biz_canary, admin_canary):
            self.assertNotIn(canary, out_reg.getvalue())

    def test_dl84_missing_local_consumer_env_refuses_before_backend_mutation(self):
        for missing_file in ('mega2.env', 'megaui-next.env', 'website-db-init.env'):
            with self.subTest(missing_file=missing_file):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (root / missing_file).unlink()
                pg = Backend(root)
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
                    sm.rotate(root, 'mega2', pg, regenerate=True)
                self.assertEqual(pg.events, [])
                self.assertFalse((root / sm.WAL).exists())
                self.assertEqual(pg.password, 'old')

        # CLI path also refuses cleanly when mega2.env is missing on a retained PGDATA bind.
        (self.root / 'mega2.env').unlink()
        bind = self.root.parent / 'missing-consumer-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
            }
        }
        before_pg = (self.root / 'postgres.env').read_bytes()
        with patch.object(sm, 'quiet', return_value=json.dumps(model)), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.cli(['--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1])])
        self.assertFalse(self.wal.exists())
        self.assertEqual((self.root / 'postgres.env').read_bytes(), before_pg)

    def test_dl84_fresh_external_rotation_requires_explicit_business_target(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        admin_dsn_file = self.root.parent / 'ext-admin-only.dsn'
        sm.atomic_write(admin_dsn_file, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')
        before_mega2 = (self.root / 'mega2.env').read_bytes()

        with patch.object(sm, '_external_backend', return_value=self.pg) as mk_backend, \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
            ])
        mk_backend.assert_not_called()
        self.assertEqual(self.pg.events, [])
        self.assertEqual(self.pg.password, 'old')
        self.assertFalse(self.wal.exists())
        self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

        # Passing only admin DSN without a business --secret-file must refuse in BOTH live and --dry-run (Codex P2-1),
        # and conflicting/multi-target external DSNs must likewise refuse in --dry-run with zero backend calls/writes.
        bad_biz = self.root.parent / 'ext-wrong-pw.dsn'
        other_role = self.root.parent / 'ext-other-role.dsn'
        sm.atomic_write(bad_biz, 'postgres://mega2:wrongpw@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(other_role, 'postgres://exporter:otherpw@pg.invalid/db?sslmode=require\n')
        admin_other_host = self.root.parent / 'ext-admin-other-host.dsn'
        sm.atomic_write(admin_other_host, 'postgres://pgadmin:adminpw@other.invalid:5432/postgres?sslmode=require\n')
        good_biz = self.root.parent / 'ext-good-pw.dsn'
        sm.atomic_write(good_biz, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        pwless_biz = self.root.parent / 'ext-passwordless-biz.dsn'
        sm.atomic_write(pwless_biz, 'postgres://mega2@pg.invalid/mega2?sslmode=require\n')
        conflict_biz2 = self.root.parent / 'ext-conflict-biz2.dsn'
        sm.atomic_write(conflict_biz2, 'postgres://mega2:different@pg.invalid/megaui?sslmode=require\n')
        ext_refusal_cases = [
            ('admin_only_live', [], 'ROTATION_TARGET_MISSING'),
            ('admin_only_dry', ['--dry-run'], 'ROTATION_TARGET_MISSING'),
            ('admin_flag_only_live', ['--secret-file', f'database.external_admin_url={admin_dsn_file}'], 'ROTATION_TARGET_MISSING'),
            ('admin_flag_only_dry', ['--dry-run', '--secret-file', f'database.external_admin_url={admin_dsn_file}'], 'ROTATION_TARGET_MISSING'),
            ('pw_mismatch_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={bad_biz}'], 'CREDENTIAL_CONFLICT'),
            ('same_role_two_pw_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={good_biz}', '--secret-file', f'database.external_megaui_url={bad_biz}'], 'CREDENTIAL_CONFLICT'),
            ('passwordless_first_conflict_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={pwless_biz}', '--secret-file', f'database.external_megaui_url={conflict_biz2}', '--secret-file', f'database.external_admin_url={admin_dsn_file}'], 'CREDENTIAL_CONFLICT'),
            ('passwordless_first_conflict_live', ['--secret-file', f'database.external_mega2_url={pwless_biz}', '--secret-file', f'database.external_megaui_url={conflict_biz2}', '--secret-file', f'database.external_admin_url={admin_dsn_file}'], 'CREDENTIAL_CONFLICT'),
            ('conflict_first_passwordless_second_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={conflict_biz2}', '--secret-file', f'database.external_megaui_url={pwless_biz}', '--secret-file', f'database.external_admin_url={admin_dsn_file}'], 'CREDENTIAL_CONFLICT'),
            ('multi_role_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={bad_biz}', '--secret-file', f'database.external_export_url={other_role}'], 'ROTATION_TARGET_CHANGED'),
        ]
        for label, extra_args, code in ext_refusal_cases:
            with self.subTest(case=label), \
                    patch.object(sm, '_external_backend', return_value=self.pg) as mk_backend, \
                    patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                    self.assertRaisesRegex(sm.Refusal, f'^{code}$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                    *extra_args,
                ])
            mk_backend.assert_not_called()
            self.assertEqual(self.pg.events, [])
            self.assertEqual(self.pg.password, 'old')
            self.assertFalse(self.wal.exists())
            self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

        for label, extra_args, code in (
            ('admin_other_host_live', ['--secret-file', f'database.external_mega2_url={good_biz}', '--secret-file', f'database.external_admin_url={admin_other_host}'], 'ROTATION_TARGET_CHANGED'),
            ('admin_other_host_dry', ['--dry-run', '--secret-file', f'database.external_mega2_url={good_biz}', '--secret-file', f'database.external_admin_url={admin_other_host}'], 'ROTATION_TARGET_CHANGED'),
        ):
            with self.subTest(case=label), \
                    patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')), \
                    self.assertRaisesRegex(sm.Refusal, f'^{code}$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                    *extra_args,
                ])
            self.assertEqual(self.pg.events, [])
            self.assertEqual(self.pg.password, 'old')
            self.assertFalse(self.wal.exists())
            self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

    def test_dl84_precommit_retry_verifies_old_credential_and_admin_before_alter(self):
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        biz_dsn = self.root.parent / 'p14-biz.dsn'
        admin_dsn = self.root.parent / 'p14-admin.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')

        ext_state = {'mega2_pw': 'old', 'admin_pw': 'adminpw', 'alters': 0}

        def fake_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = env.get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                ext_state['alters'] += 1
                ext_state['mega2_pw'] = json.loads(self.wal.read_text())['pending_new_secret']
                return ''
            if dsn == 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require':
                if pw != ext_state['admin_pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != ext_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])
        self.assertEqual(ext_state['alters'], 1)
        self.assertTrue(self.wal.exists())

        # Simulate external maintenance password change between crash and resume.
        ext_state['mega2_pw'] = 'external-maintenance-pw'
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])
        self.assertEqual(ext_state['alters'], 1)
        self.assertEqual(ext_state['mega2_pw'], 'external-maintenance-pw')
        self.assertTrue(self.wal.exists())

        # If old business credential still works (pre-commit failure) but admin auth changed, refuse before ALTER.
        ext_state['mega2_pw'] = 'old'
        ext_state['admin_pw'] = 'rotated-admin-pw'
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])
        self.assertEqual(ext_state['alters'], 1)
        self.assertTrue(self.wal.exists())

    def test_dl84_retained_macos_and_custom_port_endpoints_resolve_from_saved_model(self):
        # Case A: retained macOS OrbStack project (postgres:5432) invoked with default documented command.
        bind = self.root.parent / 'macos-pgdata'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        saved_compose = self.root / 'deploy-local.compose.yml'
        sm.atomic_write(saved_compose, '{"services":{"postgres":{},"mega2":{}}}\n')
        linux_default_model = {
            'services': {
                'mega2': {
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }
        macos_saved_model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
            }
        }
        state = {'pw': 'old'}

        def mac_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if f_arg == str(saved_compose):
                    return json.dumps(macos_saved_model)
                return json.dumps(linux_default_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-mac\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                    state['pw'] = new_pw
                    return ''
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(cmd)

        # Explicit --set deployment.platform=linux conflicts with macOS saved model before WAL.
        with patch.object(sm, 'quiet', side_effect=mac_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', 'deployment.platform=linux',
            ])
        self.assertFalse(self.wal.exists())

        with patch.object(sm, 'quiet', side_effect=mac_quiet):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertNotEqual(state['pw'], 'old')
        self.assertFalse(self.wal.exists())
        self.assertIn(f"{state['pw']}@postgres:5432/mega2", (self.root / 'mega2.env').read_text())

        # Case B: Linux project with customized published port (25433) and stripped deploy-local.compose.yml.
        temp2 = tempfile.TemporaryDirectory()
        self.addCleanup(temp2.cleanup)
        root2 = sm.project_dir(Path(temp2.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root2, mode='megaui', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:25433')
        bind2 = root2.parent / 'linux-custom-pgdata'
        bind2.mkdir()
        (bind2 / 'PG_VERSION').write_text('18')
        saved_compose2 = root2 / 'deploy-local.compose.yml'
        sm.atomic_write(saved_compose2, '{"services":{"postgres":{},"mega2":{}}}\n')
        linux_saved_custom = {
            'services': {
                'mega2': {'network_mode': 'host', 'environment': {}},
                'postgres': {
                    'ports': [{'host_ip': '127.0.0.1', 'published': '25433', 'target': 5432}],
                    'volumes': [{'type': 'bind', 'source': str(bind2), 'target': '/var/lib/postgresql'}],
                },
            }
        }
        state2 = {'pw': 'old'}

        def custom_port_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if f_arg == str(saved_compose2):
                    return json.dumps(linux_saved_custom)
                return json.dumps(linux_default_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-2\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind2), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]})
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads((root2 / sm.WAL).read_text())['pending_new_secret']
                    state2['pw'] = new_pw
                    return ''
                if pw != state2['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=custom_port_quiet):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])
        self.assertNotEqual(state2['pw'], 'old')
        self.assertIn(f"{state2['pw']}@127.0.0.1:25433/mega2", (root2 / 'mega2.env').read_text())

    def test_dl84_sibling_bind_under_postgresql_dir_not_treated_as_pgdata(self):
        self.assertFalse(sm._is_pgdata_mount_target('/var/lib/postgresql/conf', '/var/lib/postgresql/18/docker'))
        self.assertTrue(sm._is_pgdata_mount_target('/var/lib/postgresql', '/var/lib/postgresql/18/docker'))
        self.assertTrue(sm._is_pgdata_mount_target('/var/lib/postgresql/18/docker', '/var/lib/postgresql/18/docker'))

        old_pg = sm.saved_values(self.root)[sm.PG]
        conf_bind = self.root.parent / 'pg-conf-bind'
        conf_bind.mkdir()
        (conf_bind / 'postgresql.conf').write_text('# custom conf\n')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'environment': {'PGDATA': '/var/lib/postgresql/18/docker'},
                    'volumes': [
                        {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'},
                        {'type': 'bind', 'source': str(conf_bind), 'target': '/var/lib/postgresql/conf'},
                    ],
                },
            },
            'volumes': {'mega2-postgres': {}},
        }

        def _q(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return 'beta_mega2-postgres\n'
            if cmd[:2] == ['docker', 'ps']:
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=_q), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], old_pg)

    def test_dl84_adopted_flag_survives_interrupted_publication_and_preflight(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
        sm.ensure_project_secrets(
            root,
            mode='megaui',
            explicit_secrets={sm.PG: 'old', 'megaui.smtp_password': 'adopted-smtp'},
            adopted=True,
        )
        gen_path = root / sm.GENERATION_FILE
        self.assertTrue(json.loads(gen_path.read_text()).get('adopted'))

        pg = Backend(root)
        real_replace = sm.os.replace
        real_atomic_write = sm.atomic_write
        saw_incomplete = False

        def write_keep_incomplete(path, text):
            nonlocal saw_incomplete
            if Path(path) == gen_path:
                doc = json.loads(text)
                if doc.get('complete') is False:
                    saw_incomplete = True
                    return real_atomic_write(path, text)
                if saw_incomplete and doc.get('complete') is True:
                    # Simulate SIGKILL leaving the durable incomplete marker on disk.
                    raise OSError('simulated SIGKILL before rollback')
            return real_atomic_write(path, text)

        def crash_after_incomplete_marker(src, dst):
            real_replace(src, dst)
            if Path(dst) == root / 'mega2.env':
                raise InterruptedError('crash between file replacements')

        with patch.object(sm, 'atomic_write', side_effect=write_keep_incomplete), \
                patch.object(sm.os, 'replace', side_effect=crash_after_incomplete_marker), \
                self.assertRaises((InterruptedError, sm.Refusal)) as crash_ctx:
            sm.rotate(root, 'mega2', pg, regenerate=True)
        if isinstance(crash_ctx.exception, sm.Refusal):
            self.assertEqual(crash_ctx.exception.code, 'ROLLBACK_FAILED')

        self.assertTrue(saw_incomplete)
        wal = root / sm.WAL
        self.assertTrue(wal.exists())
        self.assertTrue(json.loads(wal.read_text()).get('adopted'))
        incomplete = json.loads(gen_path.read_text())
        self.assertIs(incomplete['complete'], False)
        self.assertTrue(incomplete.get('adopted'))

        # Resume after crash: adopted metadata must survive into the final generation.
        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.rotate(root, 'mega2', pg, regenerate=True)
        self.assertFalse(wal.exists())
        self.assertEqual(sm.saved_values(root)[sm.PG], pg.password)
        final_gen = json.loads(gen_path.read_text())
        self.assertIs(final_gen['complete'], True)
        self.assertTrue(final_gen.get('adopted'))

        # Subsequent preflight on the complete adopted generation allows WEB_SECRETS rotation
        # (DL-33 R8) while preserving adopted metadata and still checking saved DSNs.
        conflict_compose = root.parent / 'conflict.json'
        conflict_compose.write_text(json.dumps({
            'services': {'megaui-next': {'environment': {'SMTP_PASS': 'conflicting-smtp'}}},
        }))
        with patch.object(sm, 'inspect_volumes', return_value=True):
            sm.preflight([str(root), 'megaui', 'postgres:5432', 'keep', '', '', str(conflict_compose)])
        self.assertTrue(json.loads(gen_path.read_text()).get('adopted'))

        # Incomplete adopted generation without WAL still enforces legacy WEB_SECRETS conflict checks.
        sm.atomic_write(gen_path, json.dumps({'version': 1, 'complete': False, 'adopted': True, 'files': final_gen['files']}))
        sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps({
            'services': {'megaui-next': {'environment': {'SMTP_PASS': 'adopted-smtp'}}},
        }))
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.preflight([str(root), 'megaui', 'postgres:5432', 'keep', '', '', str(conflict_compose)])

    def test_dl84_external_cli_partial_publish_and_stale_secret_file_resumes_cleanly(self):
        # Case 1: Single-file external crash after real_publish (before WAL unlink),
        # restarting with both original --secret-file args still holding 'old'.
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        before_web = (self.root / 'megaui-next.env').read_bytes()

        biz_dsn_file = self.root.parent / 'ext-part-biz.dsn'
        admin_dsn_file = self.root.parent / 'ext-part-admin.dsn'
        sm.atomic_write(biz_dsn_file, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(admin_dsn_file, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')

        ext_state = {'mega2_pw': 'old', 'alters': 0}

        def fake_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = env.get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                self.assertEqual(dsn, 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require')
                self.assertEqual(pw, 'adminpw')
                new_secret = json.loads(self.wal.read_text())['pending_new_secret']
                ext_state['alters'] += 1
                ext_state['mega2_pw'] = new_secret
                return ''
            if dsn == 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require':
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != ext_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        real_publish = sm.publish

        def crash_after_publish(root, env_map, **kwargs):
            real_publish(root, env_map, **kwargs)
            raise InterruptedError('crash after publish before unlink')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=crash_after_publish), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])

        self.assertTrue(self.wal.exists())
        committed_pw = json.loads(self.wal.read_text())['pending_new_secret']
        self.assertEqual(ext_state['alters'], 1)
        self.assertIn(committed_pw + '@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=real_publish), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn_file),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn_file),
            ])

        self.assertEqual(ext_state['alters'], 1)
        self.assertFalse(self.wal.exists())
        self.assertEqual(before_web, (self.root / 'megaui-next.env').read_bytes())
        self.assertIn(committed_pw + '@pg.invalid/db?sslmode=require', (self.root / 'mega2.env').read_text())

        # Case 2: Multi-file external rotation crashing after 1st, 2nd, and 3rd file publish,
        # restarting each time with original --secret-file args still holding the prior password.
        for interrupt_after in (1, 2, 3):
            with self.subTest(interrupt_after=interrupt_after):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (root / 'postgres.env').unlink()
                sm.atomic_write(root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/mega2\n')
                sm.atomic_write(root / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid:5432/megaui\n')
                sm.atomic_write(
                    root / 'website-db-init.env',
                    'DATABASE_URL=postgres://mega2:old@pg.invalid:5432/megaui\n'
                    'DATABASE_ADMIN_URL=postgres://mega2:old@pg.invalid:5432/postgres\n',
                )
                biz_file = root.parent / 'biz.dsn'
                admin_file = root.parent / 'admin.dsn'
                sm.atomic_write(biz_file, 'postgres://mega2:old@pg.invalid:5432/mega2\n')
                sm.atomic_write(admin_file, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres\n')
                wal = root / sm.WAL
                state = {'mega2_pw': 'old', 'alters': 0}

                def multi_psql(command, payload='', env=None, _state=state, _wal=wal):
                    dsn = command[-1]
                    pw = env.get('PGPASSWORD')
                    sql = payload.strip()
                    if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                        _state['alters'] += 1
                        _state['mega2_pw'] = json.loads(_wal.read_text())['pending_new_secret']
                        return ''
                    if 'pgadmin@' in dsn:
                        if pw != 'adminpw':
                            raise sm.Refusal('AUTH_REJECTED')
                        return 'pgadmin\n'
                    if pw != _state['mega2_pw']:
                        raise sm.Refusal('AUTH_REJECTED')
                    return 'mega2\n'

                pub_count = {'n': 0}

                def crash_nth_publish(r, env_map, **kwargs):
                    real_publish(r, env_map, **kwargs)
                    pub_count['n'] += 1
                    if pub_count['n'] == interrupt_after:
                        raise InterruptedError(f'crash after {interrupt_after} file(s)')

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=multi_psql), \
                        patch.object(sm, 'publish', side_effect=crash_nth_publish), \
                        self.assertRaises(InterruptedError):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', 'database.external_mega2_url=' + str(biz_file),
                        '--secret-file', 'database.external_admin_url=' + str(admin_file),
                    ])

                self.assertTrue(wal.exists())
                self.assertEqual(state['alters'], 1)
                new_pw = json.loads(wal.read_text())['pending_new_secret']
                self.assertIn(new_pw + '@pg.invalid:5432/mega2', (root / 'mega2.env').read_text())
                if interrupt_after == 1:
                    self.assertIn('old@pg.invalid:5432/megaui', (root / 'megaui-next.env').read_text())
                    self.assertIn('old@pg.invalid:5432/postgres', (root / 'website-db-init.env').read_text())

                # Resume with original --secret-file args still holding 'old'.
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=multi_psql), \
                        patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', 'database.external_mega2_url=' + str(biz_file),
                        '--secret-file', 'database.external_admin_url=' + str(admin_file),
                    ])

                self.assertEqual(state['alters'], 1)
                self.assertFalse(wal.exists())
                self.assertIn(new_pw + '@pg.invalid:5432/mega2', (root / 'mega2.env').read_text())
                self.assertIn(new_pw + '@pg.invalid:5432/megaui', (root / 'megaui-next.env').read_text())
                self.assertIn(new_pw + '@pg.invalid:5432/megaui', (root / 'website-db-init.env').read_text())
                self.assertIn(new_pw + '@pg.invalid:5432/postgres', (root / 'website-db-init.env').read_text())

        # Case 3: Pre-commit retry (ALTER has not succeeded yet) preserves old-password conflict check.
        temp_pre = tempfile.TemporaryDirectory()
        self.addCleanup(temp_pre.cleanup)
        root_pre = sm.project_dir(Path(temp_pre.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root_pre, mode='megaui', explicit_secrets={sm.PG: 'old'})
        (root_pre / 'postgres.env').unlink()
        sm.atomic_write(root_pre / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db\n')
        biz_pre = root_pre.parent / 'pre-biz.dsn'
        stale_biz_pre = root_pre.parent / 'pre-biz-stale.dsn'
        admin_pre = root_pre.parent / 'pre-admin.dsn'
        sm.atomic_write(biz_pre, 'postgres://mega2:old@pg.invalid/db\n')
        sm.atomic_write(stale_biz_pre, 'postgres://mega2:conflicting-old@pg.invalid/db\n')
        sm.atomic_write(admin_pre, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres\n')
        pre_state = {'mega2_pw': 'old', 'alters': 0}

        def pre_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = env.get('PGPASSWORD')
            if payload.strip().startswith('ALTER ROLE'):
                pre_state['alters'] += 1
                raise InterruptedError('crash before alter commits')
            if 'pgadmin@' in dsn:
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != pre_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=pre_psql), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root_pre.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_pre),
                '--secret-file', 'database.external_admin_url=' + str(admin_pre),
            ])
        self.assertTrue((root_pre / sm.WAL).exists())
        self.assertEqual(pre_state['alters'], 1)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=pre_psql), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root_pre.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(stale_biz_pre),
                '--secret-file', 'database.external_admin_url=' + str(admin_pre),
            ])
        self.assertEqual(pre_state['alters'], 1)
        self.assertTrue((root_pre / sm.WAL).exists())

    def test_dl84_local_recovery_rejects_uniform_and_single_file_endpoint_drift(self):
        temp2 = tempfile.TemporaryDirectory()
        self.addCleanup(temp2.cleanup)
        root2 = sm.project_dir(Path(temp2.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root2, mode='megaui', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:25433')
        bind2 = root2.parent / 'linux-custom-pgdata'
        bind2.mkdir()
        (bind2 / 'PG_VERSION').write_text('18')
        saved_compose2 = root2 / 'deploy-local.compose.yml'
        sm.atomic_write(saved_compose2, '{"services":{"postgres":{},"mega2":{}}}\n')
        linux_default_model = {
            'services': {
                'mega2': {
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }
        linux_saved_custom = {
            'services': {
                'mega2': {'network_mode': 'host', 'environment': {}},
                'postgres': {
                    'ports': [{'host_ip': '127.0.0.1', 'published': '25433', 'target': 5432}],
                    'volumes': [{'type': 'bind', 'source': str(bind2), 'target': '/var/lib/postgresql'}],
                },
            }
        }
        state2 = {'pw': 'old'}

        def custom_port_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if f_arg == str(saved_compose2):
                    return json.dumps(linux_saved_custom)
                return json.dumps(linux_default_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-2\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind2), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]})
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads((root2 / sm.WAL).read_text())['pending_new_secret']
                    state2['pw'] = new_pw
                    return ''
                if pw != state2['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash before publish')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])

        wal2 = root2 / sm.WAL
        self.assertTrue(wal2.exists())
        wal_doc = json.loads(wal2.read_text())
        self.assertEqual(wal_doc['local_endpoint'], '127.0.0.1:25433')
        self.assertNotEqual(state2['pw'], 'old')

        # Subcase A: Uniform port drift across ALL service DB URLs (25433 -> 25434).
        for svc in ('mega2', 'megaui-next', 'website-db-init'):
            p = root2 / f'{svc}.env'
            sm.atomic_write(p, p.read_text().replace('127.0.0.1:25433', '127.0.0.1:25434'))
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        wal_before = wal2.read_bytes()
        files_before = {p.name: p.read_bytes() for p in root2.glob('*.env')}

        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])
        self.assertEqual(wal2.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root2.glob('*.env')}, files_before)

        # Subcase B: Single-file port drift (mega2/website-db-init on 25433, megaui-next on 25434).
        for svc in ('mega2', 'website-db-init'):
            p = root2 / f'{svc}.env'
            sm.atomic_write(p, p.read_text().replace('127.0.0.1:25434', '127.0.0.1:25433'))
        files_single = {p.name: p.read_bytes() for p in root2.glob('*.env')}
        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])
        self.assertEqual(wal2.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root2.glob('*.env')}, files_single)

        # Subcase C: Explicit port override mismatch (--set ports.postgres=25434) with clean env files.
        p_web = root2 / 'megaui-next.env'
        sm.atomic_write(p_web, p_web.read_text().replace('127.0.0.1:25434', '127.0.0.1:25433'))
        files_clean = {p.name: p.read_bytes() for p in root2.glob('*.env')}
        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
                '--set', 'ports.postgres=25434',
            ])
        self.assertEqual(wal2.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root2.glob('*.env')}, files_clean)

        # Subcase D: Even if saved_compose AND all env files drift to 25434, WAL local_endpoint catches it.
        linux_saved_custom['services']['postgres']['ports'][0]['published'] = '25434'
        for svc in ('mega2', 'megaui-next', 'website-db-init'):
            p = root2 / f'{svc}.env'
            sm.atomic_write(p, p.read_text().replace('127.0.0.1:25433', '127.0.0.1:25434'))
        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])
        self.assertEqual(wal2.read_bytes(), wal_before)

        # Subcase E: Restoring 25433 everywhere completes recovery cleanly.
        linux_saved_custom['services']['postgres']['ports'][0]['published'] = '25433'
        for svc in ('mega2', 'megaui-next', 'website-db-init'):
            p = root2 / f'{svc}.env'
            sm.atomic_write(p, p.read_text().replace('127.0.0.1:25434', '127.0.0.1:25433'))
        with patch.object(sm, 'quiet', side_effect=custom_port_quiet), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root2.parents[1]),
            ])
        self.assertFalse(wal2.exists())
        self.assertIn(f"{state2['pw']}@127.0.0.1:25433/mega2", (root2 / 'mega2.env').read_text())
        self.assertIn(f"{state2['pw']}@127.0.0.1:25433/megaui", (root2 / 'megaui-next.env').read_text())

    def test_dl84_resume_refuses_when_rotation_target_or_identity_changed(self):
        # Case A: Mode switch adding megaui-next.env / website-db-init.env between WAL creation and resume.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        pg = Backend(root)
        pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(root, 'mega2', pg, regenerate=True, mode='storage-only')
        wal = root / sm.WAL
        self.assertTrue(wal.exists())
        committed = pg.password

        sm.atomic_write(root / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@postgres:5432/megaui\n')
        sm.atomic_write(
            root / 'website-db-init.env',
            'DATABASE_URL=postgres://mega2:old@postgres:5432/megaui\n'
            'DATABASE_ADMIN_URL=postgres://mega2:old@postgres:5432/postgres\n',
        )
        wal_before = wal.read_bytes()
        envs_before = {p.name: p.read_bytes() for p in root.glob('*.env')}

        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.rotate(root, 'mega2', pg, regenerate=True, mode='megaui')
        self.assertEqual(wal.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root.glob('*.env')}, envs_before)
        self.assertNotIn(committed, (root / 'megaui-next.env').read_text())

        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke docker')), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(root.parents[1])])
        self.assertEqual(wal.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root.glob('*.env')}, envs_before)

        # Case B: External endpoint / old_secret_ref / role / tx_id mismatch vs WAL.
        temp_ext = tempfile.TemporaryDirectory()
        self.addCleanup(temp_ext.cleanup)
        root_ext = sm.project_dir(Path(temp_ext.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root_ext, mode='megaui', explicit_secrets={sm.PG: 'old'})
        (root_ext / 'postgres.env').unlink()
        sm.atomic_write(root_ext / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/mega2\n')
        biz_dsn = root_ext.parent / 'orig.dsn'
        other_dsn = root_ext.parent / 'other.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid:5432/mega2\n')
        sm.atomic_write(other_dsn, 'postgres://mega2:old@other.invalid:5432/mega2\n')
        ext_pg = Backend(root_ext)
        ext_pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(root_ext, 'mega2', ext_pg, regenerate=True, external='pg.invalid:5432')
        wal_ext = root_ext / sm.WAL
        wal_ext_before = wal_ext.read_bytes()
        ext_envs_before = {p.name: p.read_bytes() for p in root_ext.glob('*.env')}

        # Different external endpoint via CLI --secret-file -> ROTATION_TARGET_CHANGED.
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root_ext.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(other_dsn),
            ])
        self.assertEqual(wal_ext.read_bytes(), wal_ext_before)
        self.assertEqual({p.name: p.read_bytes() for p in root_ext.glob('*.env')}, ext_envs_before)

        # Direct rotate() with changed role or changed external endpoint -> ROTATION_TARGET_CHANGED.
        sm.atomic_write(root_ext / 'megaui-next.env', 'DATABASE_URL=postgres://other_role:old@other.invalid:5432/megaui\n')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.rotate(root_ext, 'other_role', ext_pg, regenerate=True, external='other.invalid:5432')
        self.assertEqual(wal_ext.read_bytes(), wal_ext_before)

        # Adding consumer targeting the same external endpoint changes old_secret_ref -> ROTATION_TARGET_CHANGED.
        sm.atomic_write(root_ext / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid:5432/megaui\n')
        ext_envs_with_web = {p.name: p.read_bytes() for p in root_ext.glob('*.env')}
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.rotate(root_ext, 'mega2', ext_pg, regenerate=True, external='pg.invalid:5432')
        self.assertEqual(wal_ext.read_bytes(), wal_ext_before)
        self.assertEqual({p.name: p.read_bytes() for p in root_ext.glob('*.env')}, ext_envs_with_web)

        # Missing/empty tx_id in WAL -> ROTATION_TARGET_CHANGED.
        (root_ext / 'megaui-next.env').unlink()
        bad_wal = json.loads(wal_ext_before.decode())
        bad_wal['tx_id'] = ''
        sm.atomic_write(wal_ext, json.dumps(bad_wal, sort_keys=True))
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.rotate(root_ext, 'mega2', ext_pg, regenerate=True, external='pg.invalid:5432')
        self.assertTrue(wal_ext.exists())

    def test_dl84_missing_option_value_before_switch_refuses_without_dir_or_backend_calls(self):
        with tempfile.TemporaryDirectory() as cwd_tmp:
            cwd_path = Path(cwd_tmp).resolve()
            prev_cwd = os.getcwd()
            os.chdir(cwd_path)
            try:
                malformed_cases = (
                    ['--non-interactive', '-p', 'beta', '--mode', 'storage-only', '--deploy-dir', '--dry-run', '--regenerate-secrets'],
                    ['--non-interactive', '-p', 'beta', '--mode', 'storage-only', '--deploy-dir'],
                    ['--non-interactive', '-p', '--mode', 'storage-only', '--regenerate-secrets'],
                    ['--non-interactive', '-p', 'beta', '--mode', 'storage-only', '--deploy-dir=--dry-run', '--regenerate-secrets'],
                )
                for argv in malformed_cases:
                    with self.subTest(argv=argv), \
                            patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke docker/psql')) as q_mock, \
                            patch.object(sm, 'local_pg', side_effect=AssertionError('must not invoke local_pg')) as pg_mock:
                        with self.assertRaisesRegex(sm.Refusal, '^MISSING_VALUE$'):
                            sm.cli_state(argv)
                        with self.assertRaisesRegex(sm.Refusal, '^MISSING_VALUE$'):
                            sm.cli(argv)
                        q_mock.assert_not_called()
                        pg_mock.assert_not_called()
                self.assertFalse((cwd_path / '--dry-run').exists())
                self.assertFalse((cwd_path / '--mode').exists())
            finally:
                os.chdir(prev_cwd)

    def test_dl84_ambiguous_external_loopback_with_postgres_env_refuses_fresh_and_resume(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:15433')
        biz_dsn = root.parent / 'ambig-loopback-biz.dsn'
        admin_dsn = root.parent / 'ambig-loopback-admin.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@127.0.0.1:15433/mega2\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:adminpw@127.0.0.1:15433/postgres\n')
        before_envs = {p.name: p.read_bytes() for p in root.glob('*.env')}
        wal = root / sm.WAL

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')) as q_mock, \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=storage-only',
                '--deploy-dir', str(root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn),
            ])
        q_mock.assert_not_called()
        self.assertFalse(wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in root.glob('*.env')}, before_envs)

        # Also refuse on resume when postgres.env is present alongside an external loopback WAL.
        sm.atomic_write(wal, json.dumps({
            'role': 'mega2',
            'external': '127.0.0.1:15433',
            'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
            'stage': 'pre-alter',
            'tx_id': '03' * 16,
            'pending_new_secret': 'ef' * 32,
        }, sort_keys=True))
        wal_before = wal.read_bytes()
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')) as q_mock, \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=storage-only',
                '--deploy-dir', str(root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_dsn),
                '--secret-file', 'database.external_admin_url=' + str(admin_dsn),
            ])
        q_mock.assert_not_called()
        self.assertEqual(wal.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in root.glob('*.env')}, before_envs)

        backend = Backend(root)
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(root, 'mega2', backend, external='127.0.0.1:15433', regenerate=True, mode='storage-only')
        self.assertEqual(backend.events, [])
        self.assertEqual(wal.read_bytes(), wal_before)

    def test_dl84_authoritative_nested_pgdata_volume_ignores_nonempty_parent_bind(self):
        old_pg = sm.saved_values(self.root)[sm.PG]
        parent_bind = self.root.parent / 'parent-pg-bind'
        parent_bind.mkdir()
        (parent_bind / 'sibling.conf').write_text('# sibling file only\n')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [
                        {'type': 'bind', 'source': str(parent_bind), 'target': '/var/lib/postgresql'},
                        {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql/data'},
                    ],
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        self.assertFalse(sm.retained_pg_bind(
            self.root,
            {'deployment.mode': 'megaui', 'paths.postgres_dir': str(parent_bind)},
            model=model,
        ))

        alters = 0

        def _q(cmd, payload='', env=None):
            nonlocal alters
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return 'beta_mega2-postgres\n'
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-1\n'
            if cmd[:3] == ['docker', 'exec', '-i']:
                alters += 1
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=_q), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--set', f'paths.postgres_dir={parent_bind}',
            ])
        self.assertEqual(alters, 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], old_pg)

    def test_dl84_ensure_private_project_dir_rejects_empty_whitespace_none_without_chmod(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp).resolve() / 'child'
            child.mkdir(mode=0o755)
            os.chmod(child, 0o755)
            prev_cwd = os.getcwd()
            os.chdir(child)
            try:
                for bad in ('', '   ', None):
                    with self.subTest(bad=bad), self.assertRaises(schema.ConfigError) as ctx:
                        schema._ensure_private_project_dir(bad)
                    self.assertEqual(ctx.exception.code, 'INVALID_VALUE')
                    self.assertEqual(child.stat().st_mode & 0o777, 0o755)
                self.assertFalse((child / 'None').exists())
            finally:
                os.chdir(prev_cwd)

    def test_dl84_concurrent_recovery_callers_never_generate_third_password(self):
        bind = self.root.parent / 'concurrent-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        source = self.root.parent / 'concurrent.yml'
        source.write_text('services: {}\n')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
            }
        }
        state = {'pw': 'old', 'alters': 0, 'compose_after_b': 0, 'publish_after_b': 0}
        b_finished = False
        real_publish = sm.publish

        def fake_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                if b_finished:
                    state['compose_after_b'] += 1
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-conc\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                    state['alters'] += 1
                    state['pw'] = new_pw
                    return ''
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(f'unexpected quiet command: {cmd}')

        # Step 1: Commit ALTER ROLE, then crash before publishing env files.
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after commit')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])

        self.assertTrue(self.wal.exists())
        self.assertEqual(state['alters'], 1)
        committed_pw = state['pw']
        self.assertNotEqual(committed_pw, 'old')
        self.assertEqual(sm.saved_values(self.root)[sm.PG], 'old')

        # Step 2: Caller A observes the pending WAL pre-lock, pauses before opening install.lock,
        # Caller B completes recovery & unlinks the WAL, then Caller A acquires the lock and exits cleanly.
        a_saw_wal = threading.Event()
        b_done = threading.Event()
        orig_regen = sm.regenerate_from_state
        results = {}

        def gated_regen(st, *, dry_run=False):
            if threading.current_thread() is thread_a:
                a_saw_wal.set()
                self.assertTrue(b_done.wait(timeout=5))
            return orig_regen(st, dry_run=dry_run)

        def tracked_publish(root, env_map, **kwargs):
            if b_finished:
                state['publish_after_b'] += 1
            return real_publish(root, env_map, **kwargs)

        def run_caller_a():
            results['a_rc'] = sm.main([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])

        thread_a = threading.Thread(target=run_caller_a)
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'publish', side_effect=tracked_publish), \
                patch.object(sm, 'regenerate_from_state', side_effect=gated_regen), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            thread_a.start()
            self.assertTrue(a_saw_wal.wait(timeout=5))
            results['b_rc'] = sm.main([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])
            b_finished = True
            b_done.set()
            thread_a.join(timeout=5)

        self.assertFalse(thread_a.is_alive())
        self.assertEqual(results.get('b_rc'), 0)
        self.assertEqual(results.get('a_rc'), 0)
        self.assertEqual(state['alters'], 1)
        self.assertEqual(state['pw'], committed_pw)
        self.assertEqual(state['compose_after_b'], 0)
        self.assertEqual(state['publish_after_b'], 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed_pw)

    def test_dl84_saved_consumer_dsn_credential_query_rejected_before_alter_and_on_recovery(self):
        # Case A: Single external consumer (mega2.env) with password= or passfile= query param.
        for bad_query in ('sslmode=require&password=old', 'sslmode=require&passfile=/tmp/pgpass'):
            with self.subTest(single_bad_query=bad_query):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (root / 'postgres.env').unlink()
                sm.atomic_write(
                    root / 'mega2.env',
                    f'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?{bad_query}\n',
                )
                biz_dsn = root.parent / 'biz-clean.dsn'
                sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
                before_mega2 = (root / 'mega2.env').read_bytes()
                wal = root / sm.WAL

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={biz_dsn}',
                    ])
                q_mock.assert_not_called()
                self.assertFalse(wal.exists())
                self.assertEqual((root / 'mega2.env').read_bytes(), before_mega2)

                # Also reject on recovery while preserving existing WAL untouched.
                sm.atomic_write(wal, json.dumps({
                    'role': 'mega2',
                    'external': 'pg.invalid:5432',
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
                    'stage': 'pre-alter',
                    'tx_id': '04' * 16,
                    'pending_new_secret': 'cd' * 32,
                }, sort_keys=True))
                wal_before = wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        patch.object(sm, 'publish', side_effect=AssertionError('must not publish')), \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                    ])
                q_mock.assert_not_called()
                self.assertEqual(wal.read_bytes(), wal_before)
                self.assertEqual((root / 'mega2.env').read_bytes(), before_mega2)

        # Case B: Clean mega2.env paired with a secondary consumer sharing (role, endpoint)
        # that carries password= or passfile= query parameters (external and local).
        secondary_cases = (
            ('megaui-next.env', 'DATABASE_URL', 'megaui', 'sslmode=require&password=old'),
            ('megaui-collab.env', 'DATABASE_URL', 'collab', 'passfile=/tmp/pgpass'),
            ('website-db-init.env', 'DATABASE_ADMIN_URL', 'postgres', 'sslmode=require&password=old'),
        )
        for fname, env_key, db_name, bad_query in secondary_cases:
            with self.subTest(secondary_file=fname, env_key=env_key):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (root / 'postgres.env').unlink()
                sm.atomic_write(
                    root / 'mega2.env',
                    'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n',
                )
                sm.atomic_write(
                    root / fname,
                    f'{env_key}=postgres://mega2:old@pg.invalid/{db_name}?{bad_query}\n',
                )
                biz_dsn = root.parent / 'biz-sec.dsn'
                sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
                before_sec = (root / fname).read_bytes()
                wal = root / sm.WAL

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={biz_dsn}',
                    ])
                q_mock.assert_not_called()
                self.assertFalse(wal.exists())
                self.assertEqual((root / fname).read_bytes(), before_sec)

                # On recovery with WAL present, refuse without touching backend or WAL.
                sm.atomic_write(wal, json.dumps({
                    'role': 'mega2',
                    'external': 'pg.invalid:5432',
                    'old_secret_ref': sorted(['mega2.env:MEGA_DATABASE__DB_URL', f'{fname}:{env_key}']),
                    'stage': 'pre-alter',
                    'tx_id': '05' * 16,
                    'pending_new_secret': 'ef' * 32,
                }, sort_keys=True))
                wal_before = wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        patch.object(sm, 'publish', side_effect=AssertionError('must not publish')), \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                    ])
                q_mock.assert_not_called()
                self.assertEqual(wal.read_bytes(), wal_before)
                self.assertEqual((root / fname).read_bytes(), before_sec)

        # Case C: Local rotation/recovery also rejects a secondary consumer with password= query param.
        temp_loc = tempfile.TemporaryDirectory()
        self.addCleanup(temp_loc.cleanup)
        root_loc = sm.project_dir(Path(temp_loc.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root_loc, mode='megaui', explicit_secrets={sm.PG: 'old'})
        sm.atomic_write(
            root_loc / 'megaui-collab.env',
            'DATABASE_URL=postgres://mega2:old@postgres:5432/collab?password=old\n',
        )
        pg_loc = Backend(root_loc)
        with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
            sm.rotate(root_loc, 'mega2', pg_loc, regenerate=True)
        self.assertEqual(pg_loc.events, [])
        self.assertFalse((root_loc / sm.WAL).exists())

        wal_loc = root_loc / sm.WAL
        sm.atomic_write(wal_loc, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': [
                'mega2.env:MEGA_DATABASE__DB_URL',
                'megaui-collab.env:DATABASE_URL',
                'megaui-next.env:DATABASE_URL',
                'postgres.env:POSTGRES_PASSWORD',
                'website-db-init.env:DATABASE_ADMIN_URL',
                'website-db-init.env:DATABASE_URL',
            ],
            'stage': 'pre-alter',
            'tx_id': '06' * 16,
            'pending_new_secret': '12' * 32,
        }, sort_keys=True))
        wal_loc_before = wal_loc.read_bytes()
        with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
            sm.rotate(root_loc, 'mega2', pg_loc, regenerate=True)
        self.assertEqual(pg_loc.events, [])
        self.assertEqual(wal_loc.read_bytes(), wal_loc_before)

    def test_dl84_hostaddr_routing_query_rejected_before_wal_or_alter(self):
        # Codex P1-1: two-target hostaddr= routing override must fail INVALID_PG_ADDRESS before WAL or ALTER.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tdir = Path(temp.name).resolve()
        root = sm.project_dir(tdir / 'deploy', 'extroute')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        (root / 'postgres.env').unlink()
        sm.atomic_write(
            root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require\n',
        )
        biz_f = tdir / 'biz.dsn'
        adm_f = tdir / 'adm.dsn'
        sm.atomic_write(biz_f, 'postgres://mega2:old@pg.invalid:5432/mega2?hostaddr=192.0.2.10\n')
        sm.atomic_write(adm_f, 'postgres://postgres:adm@pg.invalid:5432/postgres?hostaddr=192.0.2.11\n')

        servers = {'192.0.2.10': {'mega2': 'old'}, '192.0.2.11': {'mega2': 'old', 'postgres': 'adm'}}

        def two_target_quiet(cmd, payload='', env=None):
            raise AssertionError(f'must reject hostaddr before psql: {cmd}, {servers}')

        with patch.object(sm, 'quiet', side_effect=two_target_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'extroute', '--mode=storage-only',
                    '--deploy-dir', str(tdir / 'deploy'),
                    '--secret-file', f'database.external_mega2_url={biz_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
        self.assertFalse((root / sm.WAL).exists())
        self.assertEqual(servers['192.0.2.10']['mega2'], 'old')
        self.assertEqual(servers['192.0.2.11']['mega2'], 'old')

        # Saved consumer DSN with hostaddr= is also rejected before WAL or ALTER.
        sm.atomic_write(
            root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/mega2?hostaddr=192.0.2.10\n',
        )
        sm.atomic_write(biz_f, 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require\n')
        with patch.object(sm, 'quiet', side_effect=two_target_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'extroute', '--mode=storage-only',
                    '--deploy-dir', str(tdir / 'deploy'),
                    '--secret-file', f'database.external_mega2_url={biz_f}',
                ])
        self.assertFalse((root / sm.WAL).exists())

    def test_dl84_premutation_1mb_limit_rejects_oversized_env_before_wal_or_alter(self):
        # Codex P1-2: replacing a short password with 64-hex cannot push an env file past 1,048,576 bytes.
        mega2_path = self.root / 'mega2.env'
        orig_bytes = mega2_path.read_bytes()
        pad_len = sm.MAX_CREDENTIAL_FILE_BYTES - len(orig_bytes) - 5
        self.assertGreater(pad_len, 0)
        padded = orig_bytes + b'PAD=' + (b'x' * pad_len) + b'\n'
        self.assertEqual(len(padded), sm.MAX_CREDENTIAL_FILE_BYTES)
        sm.atomic_write(mega2_path, padded.decode('utf-8'))

        pg = Backend(self.root)
        with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
            sm.rotate(self.root, 'mega2', pg, regenerate=True)
        self.assertEqual(pg.events, [])
        self.assertFalse(self.wal.exists())
        self.assertEqual(mega2_path.read_bytes(), padded)

        # Even if a WAL pre-existed, resume refuses before ALTER/publish when prospective payload > 1 MiB.
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
            'stage': 'pre-alter',
            'tx_id': '07' * 16,
            'pending_new_secret': 'ab' * 32,
        }, sort_keys=True))
        with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
            sm.rotate(self.root, 'mega2', pg, regenerate=True)
        self.assertEqual(pg.events, [])
        self.assertEqual(mega2_path.read_bytes(), padded)

        # Codex R25 P2: prospective 1 MiB payload sizing check runs before BOTH external --dry-run exits
        # (fresh external --dry-run and pending-WAL external resume --dry-run) with 0 backend calls.
        ext_sz_dep = self.root.parents[2] / 'r26-ext-1mb-limit'
        ext_sz_sec = ext_sz_dep / 'secrets' / 'beta'
        ext_sz_sec.mkdir(parents=True, mode=0o700)
        ext_url = 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require'
        ext_dsn_file = ext_sz_dep / 'business.dsn'
        sm.atomic_write(ext_dsn_file, ext_url + '\n')
        base_line = ('MEGA_DATABASE__DB_URL=' + ext_url + '\n').encode('ascii')
        exact_1mb = base_line + b'PAD=' + (b'x' * (sm.MAX_CREDENTIAL_FILE_BYTES - len(base_line) - 5)) + b'\n'
        self.assertEqual(len(exact_1mb), sm.MAX_CREDENTIAL_FILE_BYTES)
        sm.atomic_write(ext_sz_sec / 'mega2.env', exact_1mb.decode('ascii'))
        for with_wal in (False, True):
            if with_wal:
                sm.atomic_write(ext_sz_sec / sm.WAL, json.dumps({
                    'role': 'mega2',
                    'external': 'pg.invalid:5432',
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
                    'stage': 'pre-alter',
                    'tx_id': '08' * 16,
                    'pending_new_secret': 'cd' * 32,
                }, sort_keys=True))
            for extra in (['--dry-run'], []):
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ext_sz_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not call psql/docker')):
                    with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
                        sm.cli([
                            '--non-interactive', '-p', 'beta', '--mode=storage-only',
                            '--regenerate-secrets', '--secret-file', f'database.external_mega2_url={ext_dsn_file}',
                            *extra,
                        ])
                self.assertEqual((ext_sz_sec / 'mega2.env').read_bytes(), exact_1mb)
            if not with_wal:
                self.assertFalse((ext_sz_sec / sm.WAL).exists())

    def test_dl84_parent_bind_checks_pgdata_subdirectory_not_sibling_files(self):
        # Codex P2: parent bind /var/lib/postgresql with sibling.conf and empty data/ must refuse ROTATION_REQUIRED.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tdir = Path(temp.name).resolve()
        parent_bind = tdir / 'pg-parent-bind'
        data_sub = parent_bind / 'data'
        data_sub.mkdir(parents=True, mode=0o700)
        (parent_bind / 'sibling.conf').write_text('keep=1\n', encoding='utf-8')

        deploy_dir = tdir / 'deploy'
        root = sm.project_dir(deploy_dir, 'parentsub')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        before_pw = sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD']

        compose_file = tdir / 'parent-bind.yml'
        compose_file.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        parent_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [{'type': 'bind', 'source': str(parent_bind), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            }
        }
        sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps(parent_model))

        def fake_quiet(command, payload='', env=None):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(parent_model)
            if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'ps', '-q']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.retained_pg_bind(root, {'deployment.project_name': 'parentsub'}, model=parent_model))
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'parentsub',
                    '--mode=storage-only', '--deploy-dir', str(deploy_dir),
                    '--set', f'compose.file={compose_file}',
                ])
        self.assertEqual(sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD'], before_pw)

        # Populated PGDATA subdirectory under parent bind IS recognized as retained_pg_bind.
        (data_sub / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertTrue(sm.retained_pg_bind(root, {'deployment.project_name': 'parentsub'}, model=parent_model))

        # Nested named volume at /var/lib/postgresql/data still overrides populated parent bind.
        (root / 'deploy-local.compose.yml').unlink()
        nested_model = {
            'volumes': {'pg_data': {}},
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [
                        {'type': 'bind', 'source': str(parent_bind), 'target': '/var/lib/postgresql'},
                        {'type': 'volume', 'source': 'pg_data', 'target': '/var/lib/postgresql/data'},
                    ],
                },
                'mega2': parent_model['services']['mega2'],
            },
        }
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.retained_pg_bind(root, {'deployment.project_name': 'parentsub'}, model=nested_model))

    def test_dl84_sqlstate_28p01_and_idempotent_recovery_rerun(self):
        # Claude P2-2: localized stderr carrying SQLSTATE 28P01 maps to AUTH_REJECTED; transport port 28000 is PROBE_FAILED.
        proc_28p01 = subprocess.CompletedProcess(
            ['psql'], 2, stdout='', stderr='FATAL: 28P01 Passwort-Authentifizierung fehlgeschlagen\n'
        )
        with patch.object(subprocess, 'run', return_value=proc_28p01):
            with self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
                sm.quiet(['psql', '-c', 'SELECT 1'])

        proc_port = subprocess.CompletedProcess(
            ['psql'], 2, stdout='', stderr='psql: error: connection to server at "127.0.0.1", port 28000 failed: Connection refused\n'
        )
        with patch.object(subprocess, 'run', return_value=proc_port):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.quiet(['psql', '-c', 'SELECT 1'])

        # Claude P2-3: rerunning the recovery-only command after WAL is already cleared is an idempotent no-op.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tdir = Path(temp.name).resolve()
        deploy_dir = tdir / 'deploy'
        bind = tdir / 'pgdata'
        bind.mkdir(mode=0o700)
        (bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        root = sm.project_dir(deploy_dir, 'idem')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        live_pw = ['old']

        def fake_local_pg(project, pw, sql, db='mega2'):
            if 'SELECT current_user' in sql:
                if pw == live_pw[0]:
                    return 'mega2\n'
                raise sm.Refusal('AUTH_REJECTED')
            m = re.search(r"PASSWORD '([^']+)'", sql)
            if m:
                # Extract the new secret from WAL or verify it matches pending_new_secret.
                wal_doc = json.loads(sm.read_private(root / sm.WAL))
                live_pw[0] = wal_doc['pending_new_secret']
            return ''

        with patch.object(sm, 'local_pg', side_effect=fake_local_pg), \
                patch.object(sm, 'quiet', return_value='{}'), \
                patch.object(sm, 'retained_pg_bind', return_value=True):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'idem',
                '--mode=storage-only', '--deploy-dir', str(deploy_dir),
            ])
        after_pw = sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD']
        self.assertEqual(len(bytes.fromhex(after_pw)), 32)
        self.assertFalse((root / sm.WAL).exists())

        # Rerunning recovery-only command (no --regenerate-secrets) exits cleanly without altering or touching backend.
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch backend')), \
                patch.object(sm.secrets, 'token_hex', side_effect=AssertionError('must not mint password')):
            sm.cli([
                '--non-interactive', '-p', 'idem',
                '--mode=storage-only', '--deploy-dir', str(deploy_dir),
            ])
        self.assertEqual(sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD'], after_pw)
        self.assertFalse((root / sm.WAL).exists())

        # Nonexistent project without --regenerate-secrets still raises UNKNOWN_ARGUMENT.
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli([
                '--non-interactive', '-p', 'missingproj',
                '--mode=storage-only', '--deploy-dir', str(deploy_dir),
            ])

    def test_dl84_pg18_implicit_pgdata_nested_volume_and_sole_bind(self):
        # Codex P1-1: implicit PG18 /var/lib/postgresql/18/docker default resolves before longest-match mount selection.
        old_pg = sm.saved_values(self.root)[sm.PG]
        parent_bind = self.root.parent / 'pg18-parent-bind'
        docker_sub = parent_bind / '18' / 'docker'
        docker_sub.mkdir(parents=True)
        (docker_sub / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        nested_pg18_model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [
                        {'type': 'bind', 'source': str(parent_bind), 'target': '/var/lib/postgresql'},
                        {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql/18/docker'},
                    ],
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        self.assertFalse(sm.retained_pg_bind(
            self.root,
            {'deployment.mode': 'megaui', 'paths.postgres_dir': str(parent_bind)},
            model=nested_pg18_model,
        ))
        alters = 0

        def _q_nested(cmd, payload='', env=None):
            nonlocal alters
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(nested_pg18_model)
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return 'beta_mega2-postgres\n'
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-18\n'
            if cmd[:3] == ['docker', 'exec', '-i']:
                alters += 1
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=_q_nested), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not touch local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--set', f'paths.postgres_dir={parent_bind}',
            ])
        self.assertEqual(alters, 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], old_pg)

        # Sole bind at /var/lib/postgresql/18/docker with no paths.postgres_dir IS recognized.
        sole_bind = self.root.parent / 'pg18-sole-bind'
        sole_bind.mkdir()
        (sole_bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        sole_model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(sole_bind), 'target': '/var/lib/postgresql/18/docker'}],
                },
            },
        }
        self.assertTrue(sm.retained_pg_bind(self.root, {'deployment.mode': 'megaui'}, model=sole_model))

        # Ambiguous duplicate longest mounts at /var/lib/postgresql/18/docker refuse offline before backend.
        ambig_model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [
                        {'type': 'bind', 'source': str(sole_bind), 'target': '/var/lib/postgresql/18/docker'},
                        {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql/18/docker'},
                    ],
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        self.assertFalse(sm.retained_pg_bind(self.root, {'deployment.mode': 'megaui'}, model=ambig_model))

    def test_dl84_container_storage_mismatch_refuses_initial_and_resume(self):
        # Codex P1-2: running container using named volume B must refuse rotation for bind A before ALTER and on resume.
        bind_a = self.root.parent / 'bind-a'
        bind_a.mkdir()
        (bind_a / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        source = self.root.parent / 'bind-a-compose.yml'
        source.write_text('services: {}\n', encoding='utf-8')
        model_a = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [{'type': 'bind', 'source': str(bind_a), 'target': '/var/lib/postgresql/data'}],
                },
            }
        }
        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}
        state_b = {'pw': 'old', 'alters': 0}

        def mismatch_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model_a)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-b\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/data'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'volume', 'Name': 'B', 'Source': '/var/lib/docker/volumes/B/_data', 'Destination': '/var/lib/postgresql/data'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24\n'
            if cmd[:3] == ['docker', 'exec', '-i']:
                state_b['alters'] += 1
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=mismatch_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])
        self.assertEqual(state_b['alters'], 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

        # Pre-ALTER WAL bound to A resumed against running container B also refuses CREDENTIAL_CONFLICT.
        targets = sm.rotation_targets(self.root, 'mega2', None)
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '02' * 16,
            'pending_new_secret': 'cd' * 32,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {
                'source': os.path.realpath(bind_a),
                'target': '/var/lib/postgresql/data',
                'pgdata': '/var/lib/postgresql/data',
                'pgdata_explicit': True,
            },
        }, sort_keys=True))
        wal_before = self.wal.read_bytes()
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=mismatch_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertEqual(state_b['alters'], 0)
        self.assertEqual(self.wal.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

    def test_dl84_idempotent_external_recovery_and_guard_assertions(self):
        # Codex P2-1: completed external recovery is idempotent when postgres.env is absent.
        (self.root / 'postgres.env').unlink()
        for env_name in ('mega2.env', 'megaui-next.env', 'website-db-init.env'):
            p = self.root / env_name
            p.write_text(p.read_text(encoding='utf-8').replace('@postgres:5432/', '@pg.invalid/'), encoding='utf-8')
        biz_dsn = self.root.parent / 'idem-ext-biz.dsn'
        admin_dsn = self.root.parent / 'idem-ext-adm.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')
        ext_state = {'pw': 'old', 'alters': 0}

        def fake_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                ext_state['alters'] += 1
                ext_state['pw'] = new_pw
                return ''
            if dsn.startswith('postgres://pgadmin@'):
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != ext_state['pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])
        self.assertEqual(ext_state['alters'], 1)
        self.assertFalse(self.wal.exists())
        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}

        with patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql/docker')), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])
        self.assertEqual(ext_state['alters'], 1)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

        # Incomplete external consumer set still rejects UNKNOWN_ARGUMENT.
        (self.root / 'megaui-next.env').unlink()
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])

        # Codex P2: completed external retry with mixed IPv4 / IPv4-mapped IPv6 business spellings
        # unifies via _endpoint_matches as a no-op, while genuinely distinct endpoints still fail.
        mix_dep = self.root.parents[2] / 'mix-idem-dep'
        mix_sec = sm.project_dir(mix_dep, 'betamix')
        sm.ensure_project_secrets(mix_sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
        (mix_sec / 'postgres.env').unlink()
        for env_name, host_str in (
            ('mega2.env', '192.0.2.10:5432'),
            ('megaui-next.env', '[::ffff:192.0.2.10]:5432'),
            ('website-db-init.env', '192.0.2.10:5432'),
        ):
            p = mix_sec / env_name
            p.write_text(p.read_text(encoding='utf-8').replace('@postgres:5432/', f'@{host_str}/'), encoding='utf-8')
        mix_biz_1 = self.root.parent / 'mix-biz-v4.dsn'
        mix_biz_2 = self.root.parent / 'mix-biz-v6.dsn'
        mix_biz_other = self.root.parent / 'mix-biz-other.dsn'
        mix_adm = self.root.parent / 'mix-adm.dsn'
        sm.atomic_write(mix_biz_1, 'postgres://mega2:old@192.0.2.10:5432/mega2?sslmode=require\n')
        sm.atomic_write(mix_biz_2, 'postgres://mega2:old@[::ffff:192.0.2.10]:5432/megaui?sslmode=require\n')
        sm.atomic_write(mix_biz_other, 'postgres://mega2:old@192.0.2.11:5432/megaui?sslmode=require\n')
        sm.atomic_write(mix_adm, 'postgres://pgadmin:adminpw@192.0.2.10:5432/postgres?sslmode=require\n')
        mix_state = {'pw': 'old', 'alters': 0}

        def mix_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                mix_state['pw'] = json.loads((mix_sec / sm.WAL).read_text())['pending_new_secret']
                mix_state['alters'] += 1
                return ''
            if dsn.startswith('postgres://pgadmin@'):
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != mix_state['pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=mix_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'betamix', '--mode=megaui',
                '--deploy-dir', str(mix_dep),
                '--secret-file', f'database.external_mega2_url={mix_biz_1}',
                '--secret-file', f'database.external_megaui_url={mix_biz_2}',
                '--secret-file', f'database.external_admin_url={mix_adm}',
            ])
        self.assertEqual(mix_state['alters'], 1)
        self.assertFalse((mix_sec / sm.WAL).exists())
        mix_before = {p.name: p.read_bytes() for p in mix_sec.glob('*.env')}

        for resume_flag in ([], ['--set', 'deployment.resume_secrets_rotation=true']):
            with patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql/docker')), \
                    patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
                sm.cli([
                    '--non-interactive', '-p', 'betamix', '--mode=megaui',
                    '--deploy-dir', str(mix_dep),
                    '--secret-file', f'database.external_mega2_url={mix_biz_1}',
                    '--secret-file', f'database.external_megaui_url={mix_biz_2}',
                    '--secret-file', f'database.external_admin_url={mix_adm}',
                    *resume_flag,
                ])
            self.assertEqual(mix_state['alters'], 1)
            self.assertEqual({p.name: p.read_bytes() for p in mix_sec.glob('*.env')}, mix_before)

        with patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql/docker')), \
                self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli([
                '--non-interactive', '-p', 'betamix', '--mode=megaui',
                '--deploy-dir', str(mix_dep),
                '--secret-file', f'database.external_mega2_url={mix_biz_1}',
                '--secret-file', f'database.external_megaui_url={mix_biz_other}',
                '--secret-file', f'database.external_admin_url={mix_adm}',
            ])
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql/docker')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.cli([
                '--non-interactive', '-p', 'betamix', '--mode=megaui',
                '--deploy-dir', str(mix_dep),
                '--secret-file', f'database.external_mega2_url={mix_biz_1}',
                '--secret-file', f'database.external_megaui_url={mix_biz_other}',
                '--secret-file', f'database.external_admin_url={mix_adm}',
                '--set', 'deployment.resume_secrets_rotation=true',
            ])

        # Claude P2-3: verify LC_ALL=C pin in local_pg and external_pg, role check in PgRotation.login,
        # non-local DSN guard in _rotation_targets_with_endpoints, and WAL local_endpoint mismatch in rotate().
        seen_local_scripts = []
        seen_ext_envs = []

        def inspect_local_quiet(cmd, payload='', env=None):
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-lc\n'
            if cmd[:3] == ['docker', 'exec', '-i']:
                seen_local_scripts.append(cmd[6])
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=inspect_local_quiet):
            self.assertEqual(sm.local_pg('beta', 'pw', 'SELECT 1;'), 'mega2\n')
        self.assertIn('export LC_ALL=C;', seen_local_scripts[0])
        self.assertNotIn(' -p ', seen_local_scripts[0])

        def inspect_ext_quiet(cmd, payload='', env=None):
            seen_ext_envs.append(dict(env or {}))
            return 'mega2\n'

        with patch.object(sm, 'quiet', side_effect=inspect_ext_quiet):
            self.assertEqual(sm.external_pg('postgres://mega2:pw@pg.invalid:5432/mega2', 'pw', 'SELECT 1;'), 'mega2\n')
        self.assertEqual(seen_ext_envs[0].get('LC_ALL'), 'C')

        wrong_role_rot = sm.PgRotation(lambda _pw, _sql: 'other_user\n', 'old')
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            wrong_role_rot.login('mega2', 'old')

        guard_root = self.root.parent / 'local-host-guard'
        guard_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(guard_root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        sm.atomic_write(guard_root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@remote.invalid:5432/mega2\n')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotation_targets(guard_root, 'mega2', None, expected_address=None)

        ep_root = self.root.parent / 'resume-ep-guard'
        ep_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(ep_root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        ep_targets = sm.rotation_targets(ep_root, 'mega2', None)
        sm.atomic_write(ep_root / sm.WAL, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in ep_targets),
            'stage': 'pre-alter',
            'tx_id': '09' * 16,
            'pending_new_secret': 'ef' * 32,
            'local_endpoint': '127.0.0.1:25433',
        }, sort_keys=True))
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(ep_root, 'mega2', Backend(ep_root), regenerate=True, expected_address='postgres:5432')

    def test_dl84_external_pg_pins_explicit_port_and_clears_pgport(self):
        # Codex P1-1: external_pg must emit explicit :port (:5432 default) and strip PGPORT from psql env.
        seen = []

        def fake_quiet(cmd, payload='', env=None):
            seen.append((cmd, dict(env or {})))
            return 'mega2\n'

        with patch.dict(os.environ, {'PGPORT': '5544'}, clear=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet):
            out = sm.external_pg('postgres://mega2:oldpw@pg.invalid/mega2?sslmode=require', 'oldpw', 'SELECT 1;')
        self.assertEqual(out, 'mega2\n')
        cmd, env_used = seen[0]
        self.assertEqual(cmd[-1], 'postgres://mega2@pg.invalid:5432/mega2?sslmode=require')
        self.assertNotIn('PGPORT', env_used)

    def test_dl84_unverified_pgdata_mount_and_named_volume_refuse_unknown_fallback(self):
        # Codex P1-2: retained paths.postgres_dir must never bypass mount resolution when PGDATA mount is unknown.
        bind_dir = self.root.parent / 'unverified-pg-dir'
        bind_dir.mkdir(mode=0o700)
        (bind_dir / 'README').write_text('not pgdata\n', encoding='utf-8')
        named_custom_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'environment': ['PGDATA=/srv/pg'],
                    'volumes': [{'type': 'volume', 'source': 'pgdata-named', 'target': '/var/lib/postgresql'}],
                }
            },
            'volumes': {'pgdata-named': {}},
        }
        values = {'deployment.mode': 'storage-only', 'paths.postgres_dir': str(bind_dir)}
        self.assertFalse(sm.retained_pg_bind(self.root, values, model=named_custom_model))
        with patch.object(sm, 'inspect_volumes', return_value=True), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must refuse before local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.regenerate_project(self.root, values, model=named_custom_model)

        # Even if retained_pg_bind is forced True, a model with postgres service and expected_storage=None fails closed.
        with patch.object(sm, 'retained_pg_bind', return_value=True), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must refuse before local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.regenerate_project(self.root, values, model=named_custom_model)

    def test_dl84_selective_external_recovery_ignores_unrelated_local_consumers(self):
        # Codex P2-1: external_generation_complete allows idempotent recovery when unrotated @postgres:5432 consumers coexist.
        ext_root = self.root.parent / 'selective-ext-root' / 'secrets' / 'gamma'
        ext_root.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(ext_root, mode='megaui', explicit_secrets={sm.PG: 'oldpw'})
        (ext_root / 'postgres.env').unlink()
        mega2_data = sm.read_env(ext_root / 'mega2.env')
        mega2_data['MEGA_DATABASE__DB_URL'] = 'postgres://mega2:extnew@pg.invalid:5432/mega2'
        sm.atomic_write(
            ext_root / 'mega2.env',
            ''.join(f'{k}={v}\n' for k, v in sorted(mega2_data.items())),
        )
        # Keep megaui-next.env / website-db-init.env on @postgres:5432 with oldpw, and mark generation external complete.
        gen = {
            'version': 1,
            'complete': True,
            'files': ['mega2.env', 'megaui-collab.env', 'megaui-next.env', 'rustfs-init.env', 'rustfs.env', 'website-db-init.env'],
        }
        sm.atomic_write(ext_root / sm.GENERATION_FILE, json.dumps(gen, sort_keys=True) + '\n')
        self.assertTrue(sm.external_generation_complete(ext_root, 'megaui'))
        before = {p.name: p.read_bytes() for p in ext_root.glob('*.env')}
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke psql/docker')), \
                patch.object(sm.secrets, 'token_hex', side_effect=AssertionError('must not mint third password')):
            sm.cli(['--non-interactive', '-p', 'gamma', '--mode=megaui', '--deploy-dir', str(ext_root.parents[1])])
        self.assertEqual({p.name: p.read_bytes() for p in ext_root.glob('*.env')}, before)

    def test_dl84_cli_dry_run_pending_wal_pre_and_post_alter_zero_writes(self):
        # Claude P2-1: CLI --dry-run --regenerate-secrets with pending WAL (fixed pre-alter tag) makes zero writes;
        # stale non-'pre-alter' stage tag refuses ROTATION_TARGET_CHANGED cleanly on --dry-run too.
        targets = sm.rotation_targets(self.root, 'mega2', None)
        dry_pg_bind = {
            'source': str(self.root.parent / 'dry-wal-bind'),
            'target': '/var/lib/postgresql/data',
            'pgdata': '/var/lib/postgresql/data',
            'pgdata_explicit': True,
        }
        for idx, new_hex in enumerate(['ab' * 32, 'cd' * 32]):
            wal_payload = json.dumps({
                'role': 'mega2',
                'external': None,
                'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
                'stage': 'pre-alter',
                'tx_id': f'1{idx}' * 16,
                'pending_new_secret': new_hex,
                'local_endpoint': 'postgres:5432',
                'pg_bind': dry_pg_bind,
            }, sort_keys=True)
            sm.atomic_write(self.wal, wal_payload)
            before_files = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}
            with patch.object(sm, 'local_pg', side_effect=AssertionError('dry-run must not touch local_pg')), \
                    patch.object(sm, 'quiet', return_value='{}'), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                sm.cli([
                    '--dry-run', '--non-interactive', '--regenerate-secrets',
                    '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
                ])
            doc = json.loads(out.getvalue())
            self.assertEqual(doc['values']['deployment.project_name'], 'beta')
            self.assertNotIn(new_hex, out.getvalue())
            self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}, before_files)
        bad_stage_wal = json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'post-alter',
            'tx_id': '12' * 16,
            'pending_new_secret': 'cd' * 32,
            'local_endpoint': 'postgres:5432',
            'pg_bind': dry_pg_bind,
        }, sort_keys=True)
        sm.atomic_write(self.wal, bad_stage_wal)
        with patch.object(sm, 'local_pg', side_effect=AssertionError('dry-run must not touch local_pg')), \
                patch.object(sm, 'quiet', return_value='{}'), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.cli([
                '--dry-run', '--non-interactive', '--regenerate-secrets',
                '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])

    def test_dl84_explicit_compose_file_pgdata_conflict_refuses_first_and_resume(self):
        # Codex P1-1: explicit --set compose.file with bind B != saved bind A refuses before WAL or ALTER on both fresh run and resume.
        bind_a = self.root.parent / 'pgdata-bind-a'
        bind_b = self.root.parent / 'pgdata-bind-b'
        bind_a.mkdir()
        bind_b.mkdir()
        (bind_a / 'PG_VERSION').write_text('18\n')
        (bind_b / 'PG_VERSION').write_text('18\n')
        saved_compose = self.root / 'deploy-local.compose.yml'
        source_b = self.root.parent / 'compose-b.yml'
        sm.atomic_write(saved_compose, '{"services":{"postgres":{},"mega2":{}}}\n')
        source_b.write_text('services:\n  postgres: {}\n  mega2: {}\n', encoding='utf-8')
        model_a = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind_a), 'target': '/var/lib/postgresql'}]},
            }
        }
        model_b = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind_b), 'target': '/var/lib/postgresql'}]},
            }
        }

        def fake_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if f_arg == str(saved_compose):
                    return json.dumps(model_a)
                if f_arg == str(source_b):
                    return json.dumps(model_b)
            raise AssertionError(f'must refuse before container/SQL calls: {cmd}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source_b}',
            ])
        self.assertFalse(self.wal.exists())

        # On WAL resume (even without saved_compose), explicit compose.file with bind B != WAL pg_bind A refuses ROTATION_TARGET_CHANGED.
        saved_compose.unlink()
        targets = sm.rotation_targets(self.root, 'mega2', None)
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '31' * 16,
            'pending_new_secret': 'aa' * 32,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {'source': os.path.realpath(bind_a), 'target': '/var/lib/postgresql', 'pgdata': '/var/lib/postgresql/data', 'pgdata_explicit': False},
        }, sort_keys=True))
        with patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source_b}',
            ])

    def test_dl84_external_wal_dry_run_never_touches_external_pg(self):
        # Claude P2-1: external WAL --dry-run forwards dry_run=True and never invokes external_pg/psql.
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        targets = sm.rotation_targets(self.root, 'mega2', 'pg.invalid:5432')
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': 'pg.invalid:5432',
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '41' * 16,
            'pending_new_secret': 'bb' * 32,
        }, sort_keys=True))
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}
        with patch.object(sm, 'external_pg', side_effect=AssertionError('dry-run must not call external_pg')), \
                patch.object(sm, 'quiet', side_effect=AssertionError('dry-run must not invoke docker/psql')), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            sm.cli([
                '--dry-run', '--non-interactive', '--regenerate-secrets', '-p', 'beta',
                '--mode=megaui', '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertIn('beta', out.getvalue())
        self.assertNotIn('bb' * 32, out.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}, before)

    def test_dl84_wal_pg_bind_mismatch_multi_biz_and_preflight_stage_pending_guards(self):
        # Claude P2-2: pin WAL pg_bind mismatch, multi-target DSN refusal, and preflight/stage_candidate pending WAL guards.
        bind_a = self.root.parent / 'pgbind-a'
        bind_b = self.root.parent / 'pgbind-b'
        bind_a.mkdir()
        bind_b.mkdir()
        targets = sm.rotation_targets(self.root, 'mega2', None)
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '51' * 16,
            'pending_new_secret': 'cc' * 32,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {'source': os.path.realpath(bind_a), 'target': '/var/lib/postgresql', 'pgdata': '/var/lib/postgresql/data', 'pgdata_explicit': False},
        }, sort_keys=True))
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.rotate(
                self.root, 'mega2', Backend(self.root), regenerate=True, expected_address='postgres:5432',
                expected_storage={'source': os.path.realpath(bind_b), 'target': '/var/lib/postgresql', 'pgdata': '/var/lib/postgresql/data', 'pgdata_explicit': False},
            )
        final_json = self.root.parent / 'pending-final.json'
        staged_compose = self.root.parent / 'pending-staged.json'
        stage_dir = self.root.parent / 'pending-stage'
        final_json.write_text('{"services":{"postgres":{},"mega2":{}}}\n', encoding='utf-8')
        args = [str(self.root), 'storage-only', 'postgres:5432', 'keep', '', '', str(final_json)]
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm.preflight(args)
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm.stage_candidate(args + [str(staged_compose), str(stage_dir)])

        self.wal.unlink()
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.regenerate_project(self.root, {
                'deployment.mode': 'megaui',
                'database.external_mega2_url': 'postgres://mega2:old@pg1.invalid:5432/mega2',
                'database.external_megaui_url': 'postgres://mega2:old@pg2.invalid:5432/megaui',
            })

    def test_dl84_concurrent_recovery_early_lexists_race_after_wal_unlink(self):
        # Codex R14 P1: Caller A observes WAL existing pre-lock, pauses before read_private(wal),
        # Caller B commits + unlinks WAL, Caller A's _observe_pending_wal_tx gets __OBSERVED_UNREADABLE__
        # and exits idempotently under install.lock without issuing a second ALTER or third password.
        bind = self.root.parent / 'early-race-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        source = self.root.parent / 'early-race.yml'
        source.write_text('services: {}\n')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
            }
        }
        state = {'pw': 'old', 'alters': 0}

        def fake_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-race\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                    state['alters'] += 1
                    state['pw'] = new_pw
                    return ''
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(f'unexpected quiet command: {cmd}')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash post-commit')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])
        committed_pw = state['pw']
        self.assertEqual(state['alters'], 1)
        self.assertTrue(self.wal.exists())

        real_read_private = sm.read_private
        a_before_read = threading.Event()
        b_done = threading.Event()
        results = {}

        def gated_read_private(path):
            if threading.current_thread() is thread_a and Path(path) == self.wal and not a_before_read.is_set():
                a_before_read.set()
                self.assertTrue(b_done.wait(timeout=5))
            return real_read_private(path)

        def run_a():
            results['a_rc'] = sm.main([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])

        thread_a = threading.Thread(target=run_a)
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'read_private', side_effect=gated_read_private):
            thread_a.start()
            self.assertTrue(a_before_read.wait(timeout=5))
            results['b_rc'] = sm.main([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', f'compose.file={source}',
            ])
            b_done.set()
            thread_a.join(timeout=5)

        self.assertEqual(results.get('b_rc'), 0)
        self.assertEqual(results.get('a_rc'), 0)
        self.assertEqual(state['alters'], 1)
        self.assertEqual(state['pw'], committed_pw)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed_pw)

        # If WAL vanishes mid-observation WITHOUT a complete generation, fail closed with ROTATION_TARGET_CHANGED.
        fake_state = {
            'values': {'deployment.project_name': 'beta', 'deployment.mode': 'megaui', 'deployment.non_interactive': True,
                       'deployment.deploy_dir': str(self.root.parents[1]), 'paths.secrets_dir': str(self.root),
                       'paths.postgres_dir': '', 'paths.rustfs_dir': '', 'paths.redis_dir': '', 'paths.mega2_data_dir': ''},
            'regenerate_secrets': True,
            '_pre_wal_tx': '__OBSERVED_UNREADABLE__',
        }
        (self.root / 'mega2.env').unlink()
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.regenerate_from_state(fake_state)

    def test_dl84_pg18_implicit_parent_bind_only_checks_18_docker_subdir(self):
        # Codex R14 P2-1: when image pins PG 18+ with no PGDATA env, parent /var/lib/postgresql bind
        # checks ONLY 18/docker (never scanning unrelated data/, 17/docker/, or root PG_VERSION).
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tdir = Path(temp.name).resolve()
        parent_bind = tdir / 'pg18-parent'
        for stale_rel in ('data', '17/docker'):
            (parent_bind / stale_rel).mkdir(parents=True, mode=0o700)
            (parent_bind / stale_rel / 'PG_VERSION').write_text('17\n', encoding='utf-8')
        (parent_bind / 'PG_VERSION').write_text('17\n', encoding='utf-8')

        deploy_dir = tdir / 'deploy'
        root = sm.project_dir(deploy_dir, 'pg18sub')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        compose_file = tdir / 'pg18.yml'
        compose_file.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        implicit_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(parent_bind), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            }
        }
        sm.atomic_write(root / 'deploy-local.compose.yml', json.dumps(implicit_model))

        def fake_quiet(command, payload='', env=None):
            if command[:2] == ['docker', 'compose'] and '--format' in command:
                return json.dumps(implicit_model)
            if command[:3] == ['docker', 'ps', '-aq'] or command[:3] == ['docker', 'ps', '-q']:
                return ''
            if command[:3] == ['docker', 'volume', 'ls']:
                return ''
            raise AssertionError(f'unexpected quiet: {command}')

        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertFalse(sm.retained_pg_bind(root, {'deployment.project_name': 'pg18sub'}, model=implicit_model))
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'pg18sub',
                    '--mode=storage-only', '--deploy-dir', str(deploy_dir),
                    '--set', f'compose.file={compose_file}',
                ])

        # Once 18/docker is populated, both implicit parent bind and explicit PGDATA bind report retained_bind.
        (parent_bind / '18/docker').mkdir(parents=True, mode=0o700)
        (parent_bind / '18/docker/PG_VERSION').write_text('18\n', encoding='utf-8')
        explicit_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(parent_bind / '18/docker'), 'target': '/var/lib/postgresql/18/docker'}],
                },
                'mega2': implicit_model['services']['mega2'],
            }
        }
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertTrue(sm.retained_pg_bind(root, {'deployment.project_name': 'pg18sub'}, model=implicit_model))
            self.assertTrue(sm.retained_pg_bind(root, {'deployment.project_name': 'pg18sub'}, model=explicit_model))

    def test_dl84_explicit_pg_dir_override_refuses_initial_and_resume_even_without_saved_state(self):
        # Codex R15 P1-1: --set paths.postgres_dir=<B> and MEGA2_POSTGRES_DIR=<B> must be compared
        # against saved bind A, pending WAL pg_bind, and running container A on both initial and resume paths.
        bind_a = self.root.parent / 'override-bind-a'
        bind_b = self.root.parent / 'override-bind-b'
        for d in (bind_a, bind_b):
            d.mkdir()
            (d / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        saved_compose = self.root / 'deploy-local.compose.yml'
        sm.atomic_write(saved_compose, '{"services":{"postgres":{},"mega2":{}}}\n')
        linux_default_model = {
            'services': {
                'mega2': {
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
                'postgres': {
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432}],
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
            },
            'volumes': {'mega2-postgres': {}},
        }
        saved_bind_model = {
            'services': {
                'mega2': {
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
                'postgres': {
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432}],
                    'volumes': [{'type': 'bind', 'source': str(bind_a), 'target': '/var/lib/postgresql'}],
                },
            }
        }
        calls = {'alters': 0}

        def fake_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if f_arg == str(saved_compose):
                    return json.dumps(saved_bind_model)
                return json.dumps(linux_default_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-ov\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_a), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                calls['alters'] += 1
                return 'mega2\n'
            raise AssertionError(cmd)

        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}
        # Initial CLI --set paths.postgres_dir=B refuses before WAL or ALTER (deploy-state.json absent).
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--set', f'paths.postgres_dir={bind_b}',
            ])
        # Initial MEGA2_POSTGRES_DIR=B env override refuses identically before WAL or ALTER.
        with patch.dict(os.environ, {'MEGA2_POSTGRES_DIR': str(bind_b)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
            ])
        self.assertEqual(calls['alters'], 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

        # Resume path: pending WAL bound to A must refuse ROTATION_TARGET_CHANGED when CLI or env points to B,
        # both with saved_compose present and with saved_compose removed.
        targets = sm.rotation_targets(self.root, 'mega2', None)
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '81' * 16,
            'pending_new_secret': 'ef' * 32,
            'local_endpoint': '127.0.0.1:15433',
            'pg_bind': {
                'source': os.path.realpath(bind_a),
                'target': '/var/lib/postgresql',
                'pgdata': '/var/lib/postgresql/data',
                'pgdata_explicit': False,
            },
        }, sort_keys=True))
        for remove_saved in (False, True):
            if remove_saved and saved_compose.exists():
                saved_compose.unlink()
            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=fake_quiet), \
                    self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.cli([
                    '--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                    '--set', f'paths.postgres_dir={bind_b}',
                ])
            with patch.dict(os.environ, {'MEGA2_POSTGRES_DIR': str(bind_b)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=fake_quiet), \
                    self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.cli([
                    '--non-interactive', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]),
                ])
        self.assertTrue(self.wal.exists())
        self.assertEqual(calls['alters'], 0)

    def test_dl84_recovery_refuses_contradictory_saved_named_volume_mount_without_compose_file(self):
        # Codex R15 P1-2: when deploy-local.compose.yml now uses named volume B (yielding None from
        # _intended_pg_storage), WAL recovery without compose.file must refuse ROTATION_TARGET_CHANGED
        # on BOTH pre-commit and post-commit WALs instead of substituting WAL pg_bind for stale container A.
        bind_a = self.root.parent / 'saved-vol-bind-a'
        bind_a.mkdir()
        (bind_a / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        saved_compose = self.root / 'deploy-local.compose.yml'
        sm.atomic_write(saved_compose, '{"services":{"postgres":{},"mega2":{}}}\n')
        saved_named_vol_model = {
            'volumes': {'pg_data_b': {}},
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [{'type': 'volume', 'source': 'pg_data_b', 'target': '/var/lib/postgresql/data'}],
                },
            },
        }
        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}

        def named_vol_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(saved_named_vol_model)
            raise AssertionError(f'unexpected quiet after mismatch check: {cmd}')

        targets = sm.rotation_targets(self.root, 'mega2', None)
        for stage in ('pre-alter', 'committed'):
            with self.subTest(stage=stage):
                sm.atomic_write(self.wal, json.dumps({
                    'role': 'mega2',
                    'external': None,
                    'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
                    'stage': stage,
                    'tx_id': '82' * 16,
                    'pending_new_secret': 'aa' * 32,
                    'local_endpoint': 'postgres:5432',
                    'pg_bind': {
                        'source': os.path.realpath(bind_a),
                        'target': '/var/lib/postgresql/data',
                        'pgdata': '/var/lib/postgresql/data',
                        'pgdata_explicit': True,
                    },
                }, sort_keys=True))
                wal_before = self.wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=named_vol_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(self.root.parents[1]),
                    ])
                self.assertEqual(self.wal.read_bytes(), wal_before)
                self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

    def test_dl84_bundle_recovery_resume_flag_early_race_and_defense_in_depth_guards(self):
        # Codex R16 P1: two bundle recovery callers using --regenerate-secrets --set deployment.resume_secrets_rotation=true
        # through app.cli_main, where caller A pauses BEFORE its first _observe_pending_wal_tx while caller B
        # completes recovery and unlinks the WAL -> 1 ALTER total, 0 third password, committed password preserved.
        from deploy_local.py import app as dl_app
        bind = self.root.parent / 'bundle-race-bind'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        source = self.root.parent / 'bundle-race.yml'
        source.write_text('services: {}\n')
        model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
            }
        }
        state = {'pw': 'old', 'alters': 0}

        def fake_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-bundle\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw, sql = payload.split('\n', 1)
                if sql.strip().startswith('ALTER ROLE'):
                    new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                    state['alters'] += 1
                    state['pw'] = new_pw
                    return ''
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'mega2\n'
            raise AssertionError(f'unexpected quiet command: {cmd}')

        deploy_dir = self.root.parents[1]
        preview_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(preview_tmp.cleanup)
        env_bundle = {'PATH': os.environ['PATH'], 'HOME': preview_tmp.name, 'TMPDIR': preview_tmp.name, 'MEGA2_DEPLOY_DIR': str(deploy_dir)}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(deploy_dir), '--set', f'compose.file={source}',
            ])
        committed_pw = state['pw']
        self.assertEqual(state['alters'], 1)
        self.assertTrue(self.wal.exists())
        # Verify fresh local WAL explicitly records pg_bind (Claude R16 P2-2).
        wal_doc = json.loads(self.wal.read_text())
        self.assertEqual(wal_doc.get('pg_bind', {}).get('source'), os.path.realpath(bind))

        a_before_obs = threading.Event()
        b_done = threading.Event()
        results = {}
        real_observe = sm._observe_pending_wal_tx

        def gated_observe(root_arg):
            if threading.current_thread() is thread_a and not a_before_obs.is_set():
                a_before_obs.set()
                self.assertTrue(b_done.wait(timeout=5))
            return real_observe(root_arg)

        def fail_token_if_a(*args, **kwargs):
            if threading.current_thread() is thread_a:
                raise AssertionError('Caller A must not mint a third password')
            return 'ff' * 32

        bundle_resume_args = [
            '--non-interactive', '--regenerate-secrets',
            '--set', 'deployment.resume_secrets_rotation=true',
            '--set', 'deployment.project_name=beta',
            '--mode=megaui',
            '--set', f'compose.file={source}',
        ]

        def run_a():
            out_a, err_a = io.StringIO(), io.StringIO()
            results['a_rc'] = dl_app.cli_main(bundle_resume_args, environ=env_bundle, stdout=out_a, stderr=err_a)
            results['a_err'] = err_a.getvalue()

        thread_a = threading.Thread(target=run_a)
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_quiet), \
                patch.object(sm, '_observe_pending_wal_tx', side_effect=gated_observe), \
                patch.object(sm.secrets, 'token_hex', side_effect=fail_token_if_a):
            thread_a.start()
            self.assertTrue(a_before_obs.wait(timeout=5))
            out_b, err_b = io.StringIO(), io.StringIO()
            results['b_rc'] = dl_app.cli_main(bundle_resume_args, environ=env_bundle, stdout=out_b, stderr=err_b)
            results['b_err'] = err_b.getvalue()
            b_done.set()
            thread_a.join(timeout=5)

        self.assertEqual(results.get('b_rc'), 0, results.get('b_err'))
        self.assertEqual(results.get('a_rc'), 0, results.get('a_err'))
        self.assertEqual(state['alters'], 1)
        self.assertEqual(state['pw'], committed_pw)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed_pw)

        # Dry-run with resume flag stays read-only with zero backend calls.
        with patch.object(sm, 'quiet', side_effect=AssertionError('dry-run must not probe backend')):
            out_d, err_d = io.StringIO(), io.StringIO()
            self.assertEqual(dl_app.cli_main(bundle_resume_args + ['--dry-run'], environ=env_bundle, stdout=out_d, stderr=err_d), 0, err_d.getvalue())

        # Claude R16/R17 P2-1: PgRotation.login rejects wrong current_user even when invalid-* triggers AUTH_REJECTED.
        wrong_user_pg = sm.PgRotation(
            lambda pw, _sql: (_ for _ in ()).throw(sm.Refusal('AUTH_REJECTED')) if str(pw).startswith('invalid-') else 'other_role\n',
            'old',
        )
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_LOGIN_FAILED$'):
            wrong_user_pg.login('mega2', 'old')

        # Claude R16 P2-2: resume with NO deploy-local.compose.yml refuses container mount mismatch using WAL pg_bind.
        saved_compose = self.root / 'deploy-local.compose.yml'
        if saved_compose.exists():
            saved_compose.unlink()
        other_bind = self.root.parent / 'other-container-bind'
        other_bind.mkdir()
        targets = sm.rotation_targets(self.root, 'mega2', None)
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '91' * 16,
            'pending_new_secret': 'ab' * 32,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {
                'source': os.path.realpath(bind),
                'target': '/var/lib/postgresql',
                'pgdata': '/var/lib/postgresql/data',
                'pgdata_explicit': False,
            },
        }, sort_keys=True))

        def mismatch_mount_quiet(cmd, payload='', env=None):
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-cid-mismatch\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(other_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return ''
            if cmd[:3] == ['docker', 'exec', '-i']:
                return 'mega2\n'
            raise AssertionError(cmd)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=mismatch_mount_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(deploy_dir)])

        # Claude R16/R17 P2-1: preflight(), wizard() (via _prepare_with_meta()), and _prepare_with_meta() fail closed with ROTATION_PENDING and zero writes.
        wal_before = self.wal.read_bytes()
        before_root = {p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm.preflight([str(self.root), 'megaui', 'postgres:5432', 'keep', '', '', ''])
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm.wizard([str(self.root), 'megaui', 'postgres:5432', 'keep', '', '', ''])
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_PENDING$'):
            sm._prepare_with_meta(self.root, {'deployment.mode': 'megaui'}, False, 'postgres:5432', dry_run=True)
        self.assertEqual(self.wal.read_bytes(), wal_before)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.name != 'install.lock'}, before_root)
        self.wal.unlink()

    def test_dl84_saved_pg_bind_data_dir_sole_pg18_and_classifier_mutation_guards(self):
        # 1. Codex R17 P1: saved-only paths.postgres_dir in deploy-state.json reconciles into effective model
        # identically to --set paths.postgres_dir=B, requires matching running container storage, and preserves
        # rejections for nested named volumes and contradictory deploy-local.compose.yml snapshots.
        deploy_d = self.root.parents[2] / 'codex-r17-p1-deploy'
        sec_beta = deploy_d / 'secrets' / 'beta'
        sec_beta.mkdir(parents=True, mode=0o700)
        bind_b = self.root.parent / 'codex-r17-pg18-bind'
        (bind_b / '18' / 'docker').mkdir(parents=True)
        (bind_b / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        old_pw = '11' * 32
        sm.ensure_project_secrets(sec_beta, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='127.0.0.1:15433')
        (deploy_d / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_b)}}),
            encoding='utf-8',
        )
        stock_linux = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'mega2-postgres': {}},
        }
        nested_named = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [
                        {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'},
                        {'type': 'volume', 'source': 'pg18_sub', 'target': '/var/lib/postgresql/18/docker'},
                    ],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'mega2-postgres': {}, 'pg18_sub': {}},
        }
        p1_state = {'alters': 0, 'pw': old_pw, 'next_pw': '33' * 32, 'running': False, 'tpl': stock_linux}

        def p1_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(p1_state['tpl'])
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-beta-1\n' if p1_state['running'] else ''
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_b), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_env = payload.splitlines()[0] if payload else ''
                if pass_env != p1_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    p1_state['alters'] += 1
                    p1_state['pw'] = p1_state['next_pw']
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(f'unexpected cmd: {cmd!r}')

        saved_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(deploy_d)}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_d)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', lambda _n: p1_state['next_pw']), \
                patch.object(sm, 'quiet', side_effect=p1_quiet):
            # Stopped container: saved-only paths.postgres_dir reaches live container check -> PROBE_FAILED (not ROTATION_REQUIRED).
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.cli(['--non-interactive', '-p', 'beta', '--mode=storage-only', '--regenerate-secrets'])
            # Nested named volume: still refuses ROTATION_REQUIRED.
            p1_state['running'] = True
            p1_state['tpl'] = nested_named
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli(['--non-interactive', '-p', 'beta', '--mode=storage-only', '--regenerate-secrets'])
            # Contradictory deploy-local.compose.yml (named volume): still refuses ROTATION_REQUIRED.
            p1_state['tpl'] = stock_linux
            (sec_beta / 'deploy-local.compose.yml').write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli(['--non-interactive', '-p', 'beta', '--mode=storage-only', '--regenerate-secrets'])
            (sec_beta / 'deploy-local.compose.yml').unlink()
            # Running container + no deploy-local.compose.yml: saved-only rotates identically to explicit --set paths.postgres_dir=B.
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=storage-only', '--regenerate-secrets'])
            self.assertEqual(p1_state['alters'], 1)
            self.assertEqual(sm.saved_values(sec_beta)[sm.PG], '33' * 32)

        p1_state['next_pw'] = '44' * 32
        with patch.dict(os.environ, saved_env, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', lambda _n: p1_state['next_pw']), \
                patch.object(sm, 'quiet', side_effect=p1_quiet):
            # Paired explicit --set paths.postgres_dir=B uses identical storage and rotates cleanly.
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_b}',
            ])
            self.assertEqual(p1_state['alters'], 2)
            self.assertEqual(sm.saved_values(sec_beta)[sm.PG], '44' * 32)

        # 2. Claude R17 P1: paths.data_dir (and paths.postgres_dir + paths.rustfs_dir) with retained
        # rustfs/redis/mega2 host dirs reach live PG-bind rotation and dry-run cleanly, while named-volume
        # PG + retained rustfs_dir still refuses ROTATION_REQUIRED.
        dd_deploy = self.root.parents[2] / 'data-dir-deploy'
        dd_sec = dd_deploy / 'secrets' / 'betadd'
        dd_sec.mkdir(parents=True, mode=0o700)
        dd_root = self.root.parent / 'dd-layout'
        (dd_root / 'postgres' / '18' / 'docker').mkdir(parents=True)
        (dd_root / 'postgres' / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        for sub in ('rustfs', 'redis', 'mega2'):
            (dd_root / sub).mkdir(parents=True)
            (dd_root / sub / 'marker.bin').write_text('data', encoding='utf-8')
        sm.ensure_project_secrets(dd_sec, mode='megaui', explicit_secrets={sm.PG: '55' * 32})
        dd_tpl = self.root.parent / 'dd-compose.yml'
        dd_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        dd_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'mega2-postgres': {}},
        }
        dd_state = {'alters': 0, 'pw': '55' * 32, 'next_pw': '66' * 32}

        def dd_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(dd_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-dd-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(dd_root / 'postgres'), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_env = payload.splitlines()[0] if payload else ''
                if pass_env != dd_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    dd_state['alters'] += 1
                    dd_state['pw'] = dd_state['next_pw']
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        dd_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(dd_deploy)}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', lambda _n: dd_state['next_pw']), \
                patch.object(sm, 'quiet', side_effect=dd_quiet):
            out_dd_dry, err_dd_dry = io.StringIO(), io.StringIO()
            rc_dd_dry = dl_app.cli_main(
                [
                    '--non-interactive', '--regenerate-secrets', '--dry-run',
                    '--mode=megaui', '--set', 'deployment.project_name=betadd',
                    '--set', f'compose.file={dd_tpl}', '--set', f'paths.data_dir={dd_root}',
                ],
                environ=dd_env, stdout=out_dd_dry, stderr=err_dd_dry,
            )
            self.assertEqual(rc_dd_dry, 0, err_dd_dry.getvalue())
            self.assertEqual(dd_state['alters'], 0)
            out_dd, err_dd = io.StringIO(), io.StringIO()
            rc_dd = dl_app.cli_main(
                [
                    '--non-interactive', '--regenerate-secrets',
                    '--mode=megaui', '--set', 'deployment.project_name=betadd',
                    '--set', f'compose.file={dd_tpl}', '--set', f'paths.data_dir={dd_root}',
                ],
                environ=dd_env, stdout=out_dd, stderr=err_dd,
            )
            self.assertEqual(rc_dd, 0, err_dd.getvalue())
            self.assertEqual(dd_state['alters'], 1)
            self.assertEqual(sm.saved_values(dd_sec)[sm.PG], '66' * 32)
            # Paired paths.postgres_dir + paths.rustfs_dir also rotates cleanly.
            dd_state['next_pw'] = '77' * 32
            out_pr, err_pr = io.StringIO(), io.StringIO()
            rc_pr = dl_app.cli_main(
                [
                    '--non-interactive', '--regenerate-secrets',
                    '--mode=megaui', '--set', 'deployment.project_name=betadd',
                    '--set', f'compose.file={dd_tpl}',
                    '--set', f'paths.postgres_dir={dd_root / "postgres"}',
                    '--set', f'paths.rustfs_dir={dd_root / "rustfs"}',
                ],
                environ=dd_env, stdout=out_pr, stderr=err_pr,
            )
            self.assertEqual(rc_pr, 0, err_pr.getvalue())
            self.assertEqual(dd_state['alters'], 2)
            # Named-volume PG (no postgres_dir) + retained rustfs_dir still refuses ROTATION_REQUIRED.
            out_bad, err_bad = io.StringIO(), io.StringIO()
            rc_bad = dl_app.cli_main(
                [
                    '--non-interactive', '--regenerate-secrets',
                    '--mode=megaui', '--set', 'deployment.project_name=betadd',
                    '--set', f'compose.file={dd_tpl}',
                    '--set', f'paths.rustfs_dir={dd_root / "rustfs"}',
                ],
                environ=dd_env, stdout=out_bad, stderr=err_bad,
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(json.loads(err_bad.getvalue())['error']['code'], 'ROTATION_REQUIRED')

        # 3. Codex R17 P2: sole retained /var/lib/postgresql/18/docker bind without paths.postgres_dir
        # refuses PROBE_FAILED when stopped and rotates cleanly when running with password auth.
        sole_deploy = self.root.parents[2] / 'sole-pg18-deploy'
        sole_sec = sole_deploy / 'secrets' / 'sole18'
        sole_sec.mkdir(parents=True, mode=0o700)
        sole_dir = self.root.parent / 'sole18-data'
        sole_dir.mkdir()
        (sole_dir / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        sm.ensure_project_secrets(sole_sec, mode='megaui', explicit_secrets={sm.PG: '88' * 32})
        sole_model = {
            'services': {
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(sole_dir), 'target': '/var/lib/postgresql/18/docker'}],
                },
            },
        }
        sole_state = {'alters': 0, 'pw': '88' * 32, 'running': False}

        def sole_quiet(cmd, payload='', env=None):
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-sole-18\n' if sole_state['running'] else ''
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(sole_dir), 'Destination': '/var/lib/postgresql/18/docker'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_env = payload.splitlines()[0] if payload else ''
                if pass_env != sole_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    sole_state['alters'] += 1
                    sole_state['pw'] = '99' * 32
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value='99' * 32), \
                patch.object(sm, 'quiet', side_effect=sole_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.regenerate_project(
                    sole_sec,
                    {'deployment.project_name': 'sole18', 'deployment.mode': 'megaui'},
                    model=sole_model,
                )
            self.assertEqual(sole_state['alters'], 0)
            sole_state['running'] = True
            sm.regenerate_project(
                sole_sec,
                {'deployment.project_name': 'sole18', 'deployment.mode': 'megaui'},
                model=sole_model,
            )
            self.assertEqual(sole_state['alters'], 1)
            self.assertEqual(sm.saved_values(sole_sec)[sm.PG], '99' * 32)

        # 4. Claude R17 P2-2: bundle-recovery, tx-id drift, external pw mismatch, resume precheck skip,
        # and unknown --flag=val guard (kills resume_missing_msg, tx_change_ok, ext_gen_pw_mismatch_ok,
        # precheck_no_resume_skip, no_unknown_value_flag).
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli_state(['--unknown-opt=bar'])
        with self.assertRaisesRegex(sm.Refusal, '^UNKNOWN_ARGUMENT$'):
            sm.cli(['--dry-run', '--unknown-opt=bar', '-p', 'beta'])

        inc_deploy = self.root.parents[2] / 'inc-bundle-resume'
        inc_sec = inc_deploy / 'secrets' / 'incbeta'
        inc_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(inc_sec, mode='megaui')
        (inc_sec / 'megaui-next.env').unlink()
        inc_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(inc_deploy)}
        out_inc, err_inc = io.StringIO(), io.StringIO()
        rc_inc = dl_app.cli_main(
            ['--non-interactive', '--regenerate-secrets', '--set', 'deployment.resume_secrets_rotation=true', '--set', 'deployment.project_name=incbeta', '--mode=megaui'],
            environ=inc_env, stdout=out_inc, stderr=err_inc,
        )
        self.assertEqual(rc_inc, 2)
        self.assertEqual(json.loads(err_inc.getvalue())['error']['code'], 'ROTATION_TARGET_MISSING')

        ext_mis = self.root.parent / 'ext-mis-root'
        ext_mis.mkdir(mode=0o700)
        sm.ensure_project_secrets(ext_mis, mode='megaui', explicit_secrets={sm.PG: 'oldpw'})
        (ext_mis / 'postgres.env').unlink()
        for fn in ('mega2.env', 'megaui-next.env'):
            txt = sm.read_private(ext_mis / fn).replace('@postgres:5432/', '@pg.example:5432/')
            sm.atomic_write(ext_mis / fn, txt)
        sm.atomic_write(
            ext_mis / sm.GENERATION_FILE,
            json.dumps({'version': 1, 'complete': True, 'files': ['rustfs.env', 'rustfs-init.env', 'mega2.env', 'megaui-next.env', 'megaui-collab.env']}),
        )
        self.assertTrue(sm.external_generation_complete(ext_mis, 'megaui'))
        sm.atomic_write(ext_mis / 'megaui-next.env', sm.read_private(ext_mis / 'megaui-next.env').replace('oldpw', 'diffpw'))
        self.assertFalse(sm.external_generation_complete(ext_mis, 'megaui'))

        tx_bind = self.root.parent / 'tx-guard-bind'
        (tx_bind / '18' / 'docker').mkdir(parents=True)
        (tx_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        tx_state = sm.cli_state(['--non-interactive', '--regenerate-secrets', '--set', 'deployment.resume_secrets_rotation=true', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])[0]
        tx_state['_pre_wal_tx'] = '11' * 16
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2', 'external': None,
            'old_secret_ref': sorted(f'{n}:{k}' for n, k in sm.rotation_targets(self.root, 'mega2', None)),
            'stage': 'pre-alter', 'tx_id': '22' * 16, 'pending_new_secret': 'cd' * 32, 'local_endpoint': 'postgres:5432',
            'pg_bind': {
                'source': os.path.realpath(tx_bind),
                'target': '/var/lib/postgresql',
                'pgdata': '/var/lib/postgresql/18/docker',
                'pgdata_explicit': False,
            },
        }, sort_keys=True))
        with patch.object(sm, 'quiet', side_effect=AssertionError('tx guard must refuse before docker')), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('tx guard must refuse before local_pg')), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
            sm.regenerate_from_state(tx_state)

        # Resume-only skips retained rustfs_dir precheck when WAL exists and completes cleanup cleanly.
        res_deploy = self.root.parents[2] / 'res-skip-deploy'
        res_sec = res_deploy / 'secrets' / 'beta'
        res_sec.mkdir(parents=True, mode=0o700)
        rfs_ret = self.root.parent / 'resume-ret-rustfs'
        rfs_ret.mkdir()
        (rfs_ret / 'obj').write_text('x', encoding='utf-8')
        sm.ensure_project_secrets(res_sec, mode='megaui', explicit_secrets={sm.PG: 'ab' * 32})
        res_state_ok = sm.cli_state([
            '--non-interactive', '--regenerate-secrets',
            '--set', 'deployment.resume_secrets_rotation=true',
            '--set', f'paths.rustfs_dir={rfs_ret}',
            '-p', 'beta', '--mode=megaui', '--deploy-dir', str(res_deploy),
        ])[0]
        bind_res = self.root.parent / 'resume-ok-bind'
        (bind_res / '18' / 'docker').mkdir(parents=True)
        (bind_res / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        res_wal = res_sec / sm.WAL
        sm.atomic_write(res_wal, json.dumps({
            'role': 'mega2', 'external': None,
            'old_secret_ref': sorted(f'{n}:{k}' for n, k in sm.rotation_targets(res_sec, 'mega2', None)),
            'stage': 'pre-alter', 'tx_id': '44' * 16, 'pending_new_secret': 'ef' * 32, 'local_endpoint': 'postgres:5432',
            'pg_bind': {'source': os.path.realpath(bind_res), 'target': '/var/lib/postgresql', 'pgdata': '/var/lib/postgresql/18/docker', 'pgdata_explicit': False},
        }, sort_keys=True))

        def res_ok_quiet(cmd, payload='', env=None):
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-res-ok\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_res), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                if (payload.splitlines()[0] if payload else '') != 'ef' * 32:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=res_ok_quiet):
            sm.regenerate_from_state(res_state_ok)
        self.assertFalse(res_wal.exists())
        self.assertEqual(sm.saved_values(res_sec)[sm.PG], 'ef' * 32)
        before_noop = {p.name: p.read_bytes() for p in res_sec.glob('*.env')}
        sm.regenerate_from_state(res_state_ok)
        self.assertEqual({p.name: p.read_bytes() for p in res_sec.glob('*.env')}, before_noop)

        # 5. Claude R17 P2-3: auth-failure classifier table test covering every listed substring + 28P01/28000 regex.
        auth_samples = [
            'FATAL:  password authentication failed for user "mega2"',
            'FATAL:  authentication failed for user "mega2"',
            'FATAL:  SCRAM authentication failed for user "mega2"',
            'FATAL:  no password supplied',
            'FATAL:  Passwort-Authentifizierung für Benutzer »mega2« fehlgeschlagen',
            'FATAL:  authentification par mot de passe échouée pour l’utilisateur « mega2 »',
            'FATAL:  autenticación password falló para el usuario «mega2»',
            'FATAL:  falha na autenticação de senha para usuário "mega2"',
            'FATAL:  autenticazione con password fallita per l\'utente "mega2"',
            '致命的エラー:  ユーザ"mega2"のパスワード認証に失敗しました',
            'FATAL:  用户 "mega2" 的密码认证失败',
            'FATAL:  用户 "mega2" 的口令认证失败',
            'ERROR: SQLSTATE 28P01 denied',
            'FATAL:  28000 authorization denied -> code: 28000',
        ]
        for msg in auth_samples:
            with self.subTest(auth_stderr=msg), \
                    patch.object(sm.subprocess, 'run', return_value=subprocess.CompletedProcess(['psql'], 1, stdout='', stderr=msg)):
                with self.assertRaisesRegex(sm.Refusal, '^AUTH_REJECTED$'):
                    sm.quiet(['psql', '-c', 'SELECT 1'])
        with patch.object(sm.subprocess, 'run', return_value=subprocess.CompletedProcess(['psql'], 2, stdout='', stderr='psql: error: connection to server failed: Connection refused')):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.quiet(['psql', '-c', 'SELECT 1'])

    def test_dl84_saved_compose_and_pg_bind_recovery_default_datadir_localhost_and_saved_compose_port_override(self):
        # 1. Codex R18 P1: saved compose.file + saved paths.postgres_dir in deploy-state.json without deploy-local.compose.yml
        # applies saved PG bind on both initial rotation and post-commit crash recovery (1 ALTER, all consumers updated, no WAL).
        dep_sc = self.root.parents[2] / 'saved-compose-pg-deploy'
        sec_sc = dep_sc / 'secrets' / 'beta'
        sec_sc.mkdir(parents=True, mode=0o700)
        bind_sc = self.root.parent / 'saved-compose-pg-bind'
        (bind_sc / '18' / 'docker').mkdir(parents=True)
        (bind_sc / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        old_sc = '10' * 32
        next_sc = '20' * 32
        sm.ensure_project_secrets(sec_sc, mode='storage-only', explicit_secrets={sm.PG: old_sc}, address='127.0.0.1:15433')
        tpl_sc = STAGE / 'linux-storage-only-compose.yml'
        (dep_sc / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {
                'deployment.project_name': 'beta',
                'compose.file': str(tpl_sc),
                'paths.postgres_dir': str(bind_sc),
            }}),
            encoding='utf-8',
        )
        stock_sc = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'mega2-postgres': {}},
        }
        sc_state = {'alters': 0, 'pw': old_sc}

        def sc_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(stock_sc)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-sc-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_sc), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != sc_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    sc_state['alters'] += 1
                    sc_state['pw'] = next_sc
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        class CrashAfterAlter(BaseException):
            pass

        orig_publish_sc = sm.publish

        def crash_before_publish_sc(*a, **kw):
            raise CrashAfterAlter('crash right after commit before publish')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_sc)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=next_sc), \
                patch.object(sm, 'quiet', side_effect=sc_quiet):
            with patch.object(sm, 'publish', side_effect=crash_before_publish_sc):
                with self.assertRaises(CrashAfterAlter):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_sc}',
                    ])
            self.assertEqual(sc_state['alters'], 1)
            self.assertTrue((sec_sc / sm.WAL).exists())
            with patch.object(sm, 'publish', orig_publish_sc):
                sm.cli(['--non-interactive', '-p', 'beta', '--mode=storage-only'])
        self.assertEqual(sc_state['alters'], 1)
        self.assertEqual(sc_state['pw'], next_sc)
        self.assertFalse((sec_sc / sm.WAL).exists())
        self.assertEqual(sm.saved_values(sec_sc)[sm.PG], next_sc)
        self.assertIn(f':{next_sc}@127.0.0.1:15433/mega2', (sec_sc / 'mega2.env').read_text(encoding='utf-8'))

        # 1c. Codex R29 P1: saved stock named-volume compose.file ONLY (omitting paths.postgres_dir) + NO deploy-local.compose.yml
        # recovers cleanly from initial CLI-only paths.postgres_dir via both sm.cli and ./deploy-local.sh (and rejects changed mounts).
        for rec_via in ('sm', 'bundle'):
            dep_nb = self.root.parents[2] / f'r30-saved-tpl-only-{rec_via}'
            sec_nb = dep_nb / 'secrets' / 'beta'
            sec_nb.mkdir(parents=True, mode=0o700)
            bind_nb = self.root.parent / f'r30-bind-only-{rec_via}'
            other_bind_nb = self.root.parent / f'r30-other-bind-{rec_via}'
            (bind_nb / '18' / 'docker').mkdir(parents=True)
            (bind_nb / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
            (other_bind_nb / '18' / 'docker').mkdir(parents=True)
            (other_bind_nb / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
            sm.ensure_project_secrets(sec_nb, mode='storage-only', explicit_secrets={sm.PG: old_sc}, address='127.0.0.1:15433')
            (dep_nb / 'deploy-state.json').write_text(
                json.dumps({'schema_version': 1, 'values': {
                    'deployment.project_name': 'beta',
                    'compose.file': str(tpl_sc),
                }}),
                encoding='utf-8',
            )
            nb_state = {'alters': 0, 'pw': old_sc}

            def nb_quiet(cmd, payload='', env=None):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(stock_sc)
                if cmd[:2] == ['docker', 'ps']:
                    return 'pg-nb-1\n'
                if cmd[:2] == ['docker', 'inspect']:
                    if '{{json .Config.Env}}' in cmd:
                        return json.dumps([])
                    if '{{json .Mounts}}' in cmd:
                        return json.dumps([{'Type': 'bind', 'Source': str(bind_nb), 'Destination': '/var/lib/postgresql'}])
                    if '{{json .NetworkSettings.Ports}}' in cmd:
                        hp = '25433' if (sec_nb / 'mega2.env').exists() and ':25433/' in (sec_nb / 'mega2.env').read_text(encoding='utf-8') else '15433'
                        return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': hp}]})
                    if '{{.Config.Image}}' in cmd:
                        return 'postgres:18.7-alpine3.24'
                if cmd[:3] == ['docker', 'exec', '-i']:
                    pass_val = payload.splitlines()[0] if payload else ''
                    if pass_val != nb_state['pw']:
                        raise sm.Refusal('AUTH_REJECTED')
                    if 'SELECT current_user' in payload:
                        return 'mega2\n'
                    if 'pg_hba_file_rules' in payload:
                        return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                    if 'ALTER ROLE' in payload:
                        nb_state['alters'] += 1
                        nb_state['pw'] = next_sc
                        return 'ALTER ROLE\n'
                    return ''
                raise AssertionError(cmd)

            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_nb)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm.secrets, 'token_hex', return_value=next_sc), \
                    patch.object(sm, 'quiet', side_effect=nb_quiet):
                with patch.object(sm, 'publish', side_effect=crash_before_publish_sc):
                    with self.assertRaises(CrashAfterAlter):
                        sm.cli([
                            '--non-interactive', '-p', 'beta', '--mode=storage-only',
                            '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_nb}',
                        ])
                self.assertEqual(nb_state['alters'], 1)
                self.assertTrue((sec_nb / sm.WAL).exists())
                # Negative control: recovery caller supplying a mismatched paths.postgres_dir refuses ROTATION_TARGET_CHANGED.
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=storage-only',
                        '--set', f'paths.postgres_dir={other_bind_nb}',
                    ])
                if rec_via == 'sm':
                    # Claude R30 N1: resume re-supplying matching paths.postgres_dir without port override succeeds when WAL local_endpoint != template default.
                    wal_cur = json.loads((sec_nb / sm.WAL).read_text(encoding='utf-8'))
                    wal_cur['local_endpoint'] = '127.0.0.1:25433'
                    sm.atomic_write(sec_nb / sm.WAL, json.dumps(wal_cur))
                    m2_txt = (sec_nb / 'mega2.env').read_text(encoding='utf-8').replace('@127.0.0.1:15433/', '@127.0.0.1:25433/')
                    sm.atomic_write(sec_nb / 'mega2.env', m2_txt)
                    with patch.object(sm, 'publish', orig_publish_sc):
                        sm.cli([
                            '--non-interactive', '-p', 'beta', '--mode=storage-only',
                            '--set', f'paths.postgres_dir={bind_nb}',
                        ])
                    self.assertEqual(nb_state['alters'], 1)
                    self.assertEqual(nb_state['pw'], next_sc)
                    self.assertFalse((sec_nb / sm.WAL).exists())
                    self.assertEqual(sm.saved_values(sec_nb)[sm.PG], next_sc)
                    self.assertIn(f':{next_sc}@127.0.0.1:25433/mega2', (sec_nb / 'mega2.env').read_text(encoding='utf-8'))
                else:
                    # Also verify ./deploy-local.sh bundle recovery succeeds with fake docker stub matching bind_nb.
                    nb_bin = self.root.parent / f'r30-nb-bin-{rec_via}'
                    nb_bin.mkdir(parents=True, exist_ok=True)
                    nb_alters_log = nb_bin / 'alters.log'
                    nb_pw_file = nb_bin / 'pw.txt'
                    nb_pw_file.write_text(nb_state['pw'], encoding='utf-8')
                    (nb_bin / 'docker').write_text(
                        '#!/bin/sh\n'
                        'if [ "$1" = "compose" ]; then\n'
                        '  for a in "$@"; do\n'
                        f'    if [ "$a" = "--format" ]; then printf %s \'{json.dumps(stock_sc)}\'; exit 0; fi\n'
                        '  done\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [ "$1" = "ps" ]; then printf "pg-nb-1\\n"; exit 0; fi\n'
                        # Reuse the manifest double across Docker CLI invocations so the
                        # installer can inspect, acquire, verify and release its lock.
                        'case "$*" in\n'
                        '  "inspect --type container "*|image\\ *|volume\\ *|run\\ *|rm\\ *|start\\ *)\n'
                        '    exec python3 -I -B - "$@" <<\'PY\'\n'
                        'import json, sys\n'
                        'from pathlib import Path\n'
                        f'sys.path.insert(0, {str(STAGE / "scripts")!r})\n'
                        'from tests.test_manifest_and_status import FakeDocker\n'
                        f'state = Path({str(nb_bin / "docker-state.json")!r})\n'
                        'docker = FakeDocker()\n'
                        'if state.exists():\n'
                        '    for key, value in json.loads(state.read_text()).items():\n'
                        '        setattr(docker, key, value)\n'
                        'else:\n'
                        '    docker.add_image("nginx:stable-alpine")\n'
                        'rc, out, err = docker.run(*sys.argv[1:])\n'
                        'keys = ("containers", "volumes", "images", "counter")\n'
                        'state.write_text(json.dumps({k: getattr(docker, k) for k in keys}))\n'
                        'sys.stdout.write(out)\n'
                        'sys.stderr.write(err)\n'
                        'sys.exit(rc)\n'
                        'PY\n'
                        '    ;;\n'
                        'esac\n'
                        'if [ "$1" = "inspect" ]; then\n'
                        '  case "$*" in\n'
                        '    *Config.Env*) printf "[]"; exit 0 ;;\n'
                        f'    *Mounts*) printf \'[{{"Type":"bind","Source":"{bind_nb}","Destination":"/var/lib/postgresql"}}]\'; exit 0 ;;\n'
                        '    *NetworkSettings.Ports*) printf \'{"5432/tcp":[{"HostIp":"127.0.0.1","HostPort":"15433"}]}\'; exit 0 ;;\n'
                        '    *Config.Image*) printf "postgres:18.7-alpine3.24"; exit 0 ;;\n'
                        '  esac\n'
                        'fi\n'
                        'if [ "$1" = "exec" ]; then\n'
                        '  IFS= read -r pw\n'
                        f'  if grep -q "ALTER ROLE"; then touch "{nb_alters_log}"; exit 1; fi\n'
                        f'  cur=$(cat "{nb_pw_file}")\n'
                        '  if [ "$pw" != "$cur" ]; then echo "password authentication failed" >&2; exit 2; fi\n'
                        '  printf "mega2\\n"; exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    (nb_bin / 'docker').chmod(0o755)
                    nb_proc = subprocess.run(
                        [
                            str(STAGE / 'deploy-local.sh'),
                            '--non-interactive', '--mode=storage-only', '--regenerate-secrets',
                            '--set', 'deployment.resume_secrets_rotation=true',
                            '--set', 'deployment.project_name=beta',
                        ],
                        cwd=str(STAGE),
                        env={
                            'PATH': f'{nb_bin}:{os.environ.get("PATH", "/usr/bin:/bin")}',
                            'HOME': str(dep_nb),
                            'TMPDIR': str(dep_nb),
                            'MEGA2_DEPLOY_DIR': str(dep_nb),
                        },
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(nb_proc.returncode, 0, nb_proc.stderr)
                    self.assertFalse((sec_nb / sm.WAL).exists())
                    self.assertEqual(sm.saved_values(sec_nb)[sm.PG], next_sc)
                    self.assertIn(f':{next_sc}@127.0.0.1:15433/mega2', (sec_nb / 'mega2.env').read_text(encoding='utf-8'))
                    self.assertFalse(nb_alters_log.exists())

        # 1b. Codex R19 P1-1: saved compose.file + saved paths.postgres_dir + generated deploy-local.compose.yml
        # coexisting must succeed on BOTH fresh rotation and post-commit WAL crash recovery (and reject mismatched bind).
        dep_co = self.root.parents[2] / 'saved-coexist-deploy'
        sec_co = dep_co / 'secrets' / 'betaco'
        sec_co.mkdir(parents=True, mode=0o700)
        bind_co = self.root.parent / 'saved-coexist-bind'
        (bind_co / '18' / 'docker').mkdir(parents=True)
        (bind_co / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        init_co = sm.ensure_project_secrets(sec_co, mode='storage-only', explicit_secrets={sm.PG: old_sc}, address='127.0.0.1:15433')
        saved_co = json.loads(json.dumps(stock_sc))
        saved_co['services']['postgres']['volumes'] = [{'type': 'bind', 'source': str(bind_co), 'target': '/var/lib/postgresql'}]
        sm.write_model(sec_co, saved_co, init_co, {'deployment.mode': 'storage-only'}, check_project_label=False)
        (dep_co / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {
                'deployment.project_name': 'betaco',
                'compose.file': str(tpl_sc),
                'paths.postgres_dir': str(bind_co),
            }}),
            encoding='utf-8',
        )
        co_state = {'alters': 0, 'pw': old_sc}

        def co_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(saved_co if str(sec_co / 'deploy-local.compose.yml') in cmd else stock_sc)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-co-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_co), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != co_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    co_state['alters'] += 1
                    co_state['pw'] = next_sc
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_co)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=next_sc), \
                patch.object(sm, 'quiet', side_effect=co_quiet):
            # Fresh rotation using only saved settings (no CLI compose/pg overrides) succeeds cleanly.
            third_co = '30' * 32
            co_state['pw'] = old_sc
            with patch.object(sm, 'publish', side_effect=crash_before_publish_sc):
                with self.assertRaises(CrashAfterAlter):
                    sm.cli(['--non-interactive', '-p', 'betaco', '--mode=storage-only', '--regenerate-secrets'])
            self.assertEqual(co_state['alters'], 1)
            self.assertTrue((sec_co / sm.WAL).exists())
            # Recovery without --set paths.postgres_dir completes cleanly (1 ALTER, no 3rd pw, WAL removed).
            with patch.object(sm.secrets, 'token_hex', return_value=third_co), \
                    patch.object(sm, 'publish', orig_publish_sc):
                sm.cli(['--non-interactive', '-p', 'betaco', '--mode=storage-only'])
            self.assertEqual(co_state['alters'], 1)
            self.assertEqual(co_state['pw'], next_sc)
            self.assertFalse((sec_co / sm.WAL).exists())
            self.assertEqual(sm.saved_values(sec_co)[sm.PG], next_sc)
            self.assertIn(f':{next_sc}@127.0.0.1:15433/mega2', (sec_co / 'mega2.env').read_text(encoding='utf-8'))

        # 2. Claude R18 P2-2: default-template (no compose.file) --set paths.data_dir=... live + dry-run
        # (kills pgcand_no_values_pg_live) AND localhost:15433 Linux ports.postgres override (kills localhost_revert).
        def_dep = self.root.parents[2] / 'def-datadir-deploy'
        def_sec = def_dep / 'secrets' / 'betadef'
        def_sec.mkdir(parents=True, mode=0o700)
        def_data = self.root.parent / 'def-data-layout'
        (def_data / 'postgres' / '18' / 'docker').mkdir(parents=True)
        (def_data / 'postgres' / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        for sub in ('rustfs', 'redis', 'mega2'):
            (def_data / sub).mkdir(parents=True)
            (def_data / sub / 'obj').write_text('d', encoding='utf-8')
        sm.ensure_project_secrets(def_sec, mode='storage-only', explicit_secrets={sm.PG: 'aa' * 32}, address='127.0.0.1:15433')
        def_state = {'alters': 0, 'pw': 'aa' * 32}

        def def_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(stock_sc)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-def-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(def_data / 'postgres'), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != def_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    def_state['alters'] += 1
                    def_state['pw'] = 'bb' * 32
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        def_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(def_dep)}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value='bb' * 32), \
                patch.object(sm, 'quiet', side_effect=def_quiet):
            out_df_dry, err_df_dry = io.StringIO(), io.StringIO()
            self.assertEqual(
                dl_app.cli_main(
                    ['--non-interactive', '--regenerate-secrets', '--dry-run', '--mode=storage-only', '--set', 'deployment.project_name=betadef', '--set', 'deployment.platform=linux', '--set', f'paths.data_dir={def_data}'],
                    environ=def_env, stdout=out_df_dry, stderr=err_df_dry,
                ),
                0,
                err_df_dry.getvalue(),
            )
            self.assertEqual(def_state['alters'], 0)
            out_df, err_df = io.StringIO(), io.StringIO()
            self.assertEqual(
                dl_app.cli_main(
                    ['--non-interactive', '--regenerate-secrets', '--mode=storage-only', '--set', 'deployment.project_name=betadef', '--set', 'deployment.platform=linux', '--set', f'paths.data_dir={def_data}'],
                    environ=def_env, stdout=out_df, stderr=err_df,
                ),
                0,
                err_df.getvalue(),
            )
        self.assertEqual(def_state['alters'], 1)
        self.assertEqual(sm.saved_values(def_sec)[sm.PG], 'bb' * 32)

        # localhost:15433 Linux override rewrites mega2.env DSN to localhost:25433.
        lh_sec = self.root.parents[2] / 'lh-port-deploy' / 'secrets' / 'betalh'
        lh_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(lh_sec, mode='storage-only')
        lh_tpl = self.root.parent / 'lh-compose.yml'
        lh_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        lh_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_lh', 'target': '/var/lib/postgresql'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@localhost:15433/mega2'}},
            },
            'volumes': {'pg_lh': {}},
        }
        lh_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(lh_sec.parents[1])}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(lh_model) if cmd[-3:] == ['config', '--format', 'json'] else ''):
            out_lh, err_lh = io.StringIO(), io.StringIO()
            self.assertEqual(
                dl_app.cli_main(
                    [
                        '--non-interactive', '--regenerate-secrets', '--mode=storage-only',
                        '--set', 'deployment.project_name=betalh', '--set', 'deployment.platform=linux',
                        '--set', 'ports.postgres=25433', '--set', f'compose.file={lh_tpl}',
                    ],
                    environ=lh_env, stdout=out_lh, stderr=err_lh,
                ),
                0,
                err_lh.getvalue(),
            )
        self.assertIn('@localhost:25433/mega2', (lh_sec / 'mega2.env').read_text(encoding='utf-8'))

        # 3. Claude R18 P2-3: saved deploy-local.compose.yml + explicit Linux ports.postgres succeeds offline
        # on empty disposable volume (writes port 25433) and refuses CREDENTIAL_CONFLICT when live PG bind is active.
        saved_ov_dep = self.root.parents[2] / 'saved-compose-port-ov'
        saved_ov_sec = saved_ov_dep / 'secrets' / 'betasav'
        saved_ov_sec.mkdir(parents=True, mode=0o700)
        ov_init_env = sm.ensure_project_secrets(saved_ov_sec, mode='storage-only', address='127.0.0.1:15433')
        saved_ov_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_sav', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'pg_sav': {}},
        }
        sm.write_model(saved_ov_sec, saved_ov_model, ov_init_env, {'deployment.mode': 'storage-only'}, check_project_label=False)
        ov_tpl = self.root.parent / 'ov-base-compose.yml'
        ov_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        ov_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(saved_ov_dep)}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(saved_ov_model) if cmd[-3:] == ['config', '--format', 'json'] else ''):
            out_ov, err_ov = io.StringIO(), io.StringIO()
            self.assertEqual(
                dl_app.cli_main(
                    [
                        '--non-interactive', '--regenerate-secrets', '--mode=storage-only',
                        '--set', 'deployment.project_name=betasav', '--set', 'deployment.platform=linux',
                        '--set', 'ports.postgres=25433', '--set', f'compose.file={ov_tpl}',
                    ],
                    environ=ov_env, stdout=out_ov, stderr=err_ov,
                ),
                0,
                err_ov.getvalue(),
            )
        self.assertIn('@127.0.0.1:25433/mega2', (saved_ov_sec / 'mega2.env').read_text(encoding='utf-8'))

        # Negative case: live retained PG bind in canonical saved deploy-local.compose.yml refuses port override with CREDENTIAL_CONFLICT
        # in _resolve_cli_local_endpoint before reaching _rotation_targets_with_endpoints (Claude R22 P2-2: unmasked).
        live_sav_dep = self.root.parents[2] / 'saved-compose-live-bind-dep'
        live_sav_sec = live_sav_dep / 'secrets' / 'betasavlive'
        live_sav_sec.mkdir(parents=True, mode=0o700)
        live_bind_sav = self.root.parent / 'sav-live-bind'
        (live_bind_sav / '18' / 'docker').mkdir(parents=True)
        (live_bind_sav / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        live_sav_env = sm.ensure_project_secrets(live_sav_sec, mode='storage-only', address='127.0.0.1:15433')
        saved_live_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'bind', 'source': str(live_bind_sav), 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
        }
        sm.write_model(live_sav_sec, saved_live_model, live_sav_env, {'deployment.mode': 'storage-only'}, check_project_label=False)
        live_sav_cli_env = {**ov_env, 'MEGA2_DEPLOY_DIR': str(live_sav_dep)}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, '_rotation_targets_with_endpoints', side_effect=AssertionError('must refuse before _rotation_targets_with_endpoints')), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(saved_live_model) if cmd[-3:] == ['config', '--format', 'json'] else AssertionError(cmd)):
            out_ov2, err_ov2 = io.StringIO(), io.StringIO()
            rc_ov2 = dl_app.cli_main(
                [
                    '--non-interactive', '--regenerate-secrets', '--mode=storage-only',
                    '--set', 'deployment.project_name=betasavlive', '--set', 'deployment.platform=linux',
                    '--set', 'ports.postgres=25433', '--set', f'compose.file={ov_tpl}',
                ],
                environ=live_sav_cli_env, stdout=out_ov2, stderr=err_ov2,
            )
            self.assertEqual(rc_ov2, 2)
            self.assertEqual(json.loads(err_ov2.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')

        # 4. Claude R19 P2-1 & Claude R21 P2-2: pure --set ports.postgres=25433 (over BOTH 127.0.0.1 and localhost,
        # plus compose.file override over localhost) succeeds on empty volume and refuses CREDENTIAL_CONFLICT on live PG bind.
        for host_ip in ('127.0.0.1', 'localhost'):
            with self.subTest(saved_port_host=host_ip):
                p21_dep = self.root.parents[2] / f'p21-port-only-dep-{host_ip}'
                p21_sec = p21_dep / 'secrets' / 'betap21'
                p21_sec.mkdir(parents=True, mode=0o700)
                p21_model = copy.deepcopy(saved_ov_model)
                p21_model['services']['mega2']['environment']['MEGA_DATABASE__DB_URL'] = f'postgres://mega2:x@{host_ip}:15433/mega2'
                p21_init = sm.ensure_project_secrets(p21_sec, mode='storage-only', address=f'{host_ip}:15433')
                sm.write_model(p21_sec, p21_model, p21_init, {'deployment.mode': 'storage-only'}, check_project_label=False)
                p21_env = {'PATH': os.environ['PATH'], 'HOME': str(self.root.parent), 'TMPDIR': str(self.root.parent), 'MEGA2_DEPLOY_DIR': str(p21_dep)}
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(p21_model) if cmd[-3:] == ['config', '--format', 'json'] else ''):
                    out_p1, err_p1 = io.StringIO(), io.StringIO()
                    self.assertEqual(
                        dl_app.cli_main(
                            ['--non-interactive', '--regenerate-secrets', '--mode=storage-only', '--set', 'deployment.project_name=betap21', '--set', 'ports.postgres=25433'],
                            environ=p21_env, stdout=out_p1, stderr=err_p1,
                        ),
                        0,
                        err_p1.getvalue(),
                    )
                self.assertIn(f'@{host_ip}:25433/mega2', (p21_sec / 'mega2.env').read_text(encoding='utf-8'))

                if host_ip == 'localhost':
                    p21_co_init = sm.ensure_project_secrets(p21_sec, mode='storage-only', address='localhost:25433')
                    sm.write_model(p21_sec, p21_model, p21_co_init, {'deployment.mode': 'storage-only'}, check_project_label=False)
                    with patch.object(sm, 'inspect_volumes', return_value=False), \
                            patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(p21_model) if cmd[-3:] == ['config', '--format', 'json'] else ''):
                        out_pc, err_pc = io.StringIO(), io.StringIO()
                        self.assertEqual(
                            dl_app.cli_main(
                                [
                                    '--non-interactive', '--regenerate-secrets', '--mode=storage-only',
                                    '--set', 'deployment.project_name=betap21', '--set', 'deployment.platform=linux',
                                    '--set', 'ports.postgres=25434', '--set', f'compose.file={ov_tpl}',
                                ],
                                environ=p21_env, stdout=out_pc, stderr=err_pc,
                            ),
                            0,
                            err_pc.getvalue(),
                        )
                    self.assertIn('@localhost:25434/mega2', (p21_sec / 'mega2.env').read_text(encoding='utf-8'))

        p21_dep = self.root.parents[2] / 'p21-port-only-dep-127.0.0.1'
        p21_sec = p21_dep / 'secrets' / 'betap21'
        p21_live_bind = self.root.parent / 'p21-live-bind'
        (p21_live_bind / '18' / 'docker').mkdir(parents=True)
        (p21_live_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        p21_live_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'bind', 'source': str(p21_live_bind), 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            },
        }
        p21_live_env = sm.ensure_project_secrets(p21_sec, mode='storage-only', address='127.0.0.1:15433')
        sm.write_model(p21_sec, p21_live_model, p21_live_env, {'deployment.mode': 'storage-only'}, check_project_label=False)
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(p21_live_model) if cmd[-3:] == ['config', '--format', 'json'] else AssertionError(cmd)):
            out_p2, err_p2 = io.StringIO(), io.StringIO()
            rc_p2 = dl_app.cli_main(
                ['--non-interactive', '--regenerate-secrets', '--mode=storage-only', '--set', 'deployment.project_name=betap21', '--set', 'ports.postgres=25433'],
                environ=p21_env, stdout=out_p2, stderr=err_p2,
            )
            self.assertEqual(rc_p2, 2)
            self.assertEqual(json.loads(err_p2.getvalue())['error']['code'], 'CREDENTIAL_CONFLICT')

        # 5. Claude R19 P2-2: pin precheck_cand_no_compose_snapshot, precheck_cand_no_composefile, and include_pg_bind_no_explicit.
        rfs_only_retained = self.root.parent / 'p22-rustfs-retained'
        rfs_only_retained.mkdir(parents=True)
        (rfs_only_retained / 'obj').write_text('x', encoding='utf-8')
        pg_comp_bind = self.root.parent / 'p22-pg-bind'
        (pg_comp_bind / '18' / 'docker').mkdir(parents=True)
        (pg_comp_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        cand_bind_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'bind', 'source': str(pg_comp_bind), 'target': '/var/lib/postgresql'}]},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
        }
        p22_old = '44' * 32
        p22_new = '55' * 32

        for layout_name, with_snapshot, with_compose_flag in (
            ('compose_snapshot_only', True, False),
            ('composefile_only', False, True),
        ):
            with self.subTest(layout=layout_name):
                c_dep = self.root.parents[2] / f'p22-{layout_name}-dep'
                c_sec = c_dep / 'secrets' / 'betap22'
                c_sec.mkdir(parents=True, mode=0o700)
                c_init = sm.ensure_project_secrets(c_sec, mode='storage-only', explicit_secrets={sm.PG: p22_old}, address='postgres:5432')
                if with_snapshot:
                    sm.write_model(c_sec, cand_bind_model, c_init, {'deployment.mode': 'storage-only'}, check_project_label=False)
                c_tpl = self.root.parent / f'p22-{layout_name}.yml'
                c_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                c_state = {'alters': 0, 'pw': p22_old}

                def c_quiet(cmd, payload='', env=None):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(cand_bind_model)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-p22\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps([])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(pg_comp_bind), 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pass_val = payload.splitlines()[0] if payload else ''
                        if pass_val != c_state['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        if 'ALTER ROLE' in payload:
                            c_state['alters'] += 1
                            c_state['pw'] = p22_new
                            return 'ALTER ROLE\n'
                        return ''
                    raise AssertionError(cmd)

                cli_args = [
                    '--non-interactive', '--regenerate-secrets', '-p', 'betap22', '--mode=storage-only',
                    '--deploy-dir', str(c_dep), '--set', f'paths.rustfs_dir={rfs_only_retained}',
                ]
                if with_compose_flag:
                    cli_args.extend(['--set', f'compose.file={c_tpl}'])
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm.secrets, 'token_hex', return_value=p22_new), \
                        patch.object(sm, 'quiet', side_effect=c_quiet):
                    sm.cli(cli_args)
                self.assertEqual(c_state['alters'], 1)
                self.assertEqual(sm.saved_values(c_sec)[sm.PG], p22_new)

        # include_pg_bind_no_explicit: saved_model is None + saved paths.postgres_dir + explicit --set compose.file=<named-vol>
        # must NOT apply saved paths.postgres_dir over caller's explicit compose.file override (refuses CREDENTIAL_CONFLICT / ROTATION_REQUIRED).
        ov_dep = self.root.parents[2] / 'p22-caller-ovr-dep'
        ov_sec = ov_dep / 'secrets' / 'betap22o'
        ov_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(ov_sec, mode='storage-only', explicit_secrets={sm.PG: p22_old})
        (ov_dep / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {
                'deployment.project_name': 'betap22o',
                'paths.postgres_dir': str(pg_comp_bind),
            }}),
            encoding='utf-8',
        )
        caller_named_tpl = self.root.parent / 'p22-caller-named.yml'
        caller_named_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        named_vol_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg_named', 'target': '/var/lib/postgresql'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg_named': {}},
        }
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ov_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(named_vol_model) if cmd[-3:] == ['config', '--format', 'json'] else AssertionError(cmd)):
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli(['--non-interactive', '--regenerate-secrets', '-p', 'betap22o', '--mode=storage-only', '--set', f'compose.file={caller_named_tpl}'])

    def test_dl84_saved_no_pg_refuses_pre_alter_wal_localhost_port_conflict_and_lock_contention(self):
        # 1. Codex R20 P1: contradictory saved deploy-local.compose.yml missing postgres (no_pg)
        # while default template has retained bind A refuses ROTATION_REQUIRED BEFORE WAL/ALTER
        # (and rejects resume with ROTATION_TARGET_CHANGED if a WAL were present).
        nopg_dep = self.root.parents[2] / 'codex-r20-nopg-dep'
        nopg_sec = nopg_dep / 'secrets' / 'betanopg'
        nopg_sec.mkdir(parents=True, mode=0o700)
        bind_a = self.root.parent / 'nopg-bind-a'
        (bind_a / '18' / 'docker').mkdir(parents=True)
        (bind_a / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        old_pw = '11' * 32
        sm.ensure_project_secrets(nopg_sec, mode='megaui', explicit_secrets={sm.PG: old_pw})
        saved_no_pg = {'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pw}@postgres:5432/mega2'}}}}
        (nopg_sec / 'deploy-local.compose.yml').write_text(json.dumps(saved_no_pg), encoding='utf-8')
        (nopg_sec / 'deploy-local.compose.yml').chmod(0o600)
        default_pg_bind_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'environment': {'PGDATA': '/var/lib/postgresql/data'},
                    'volumes': [{'type': 'bind', 'source': str(bind_a), 'target': '/var/lib/postgresql/data'}],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
            },
        }
        alters_seen = []

        def nopg_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(saved_no_pg if str(nopg_sec / 'deploy-local.compose.yml') in cmd else default_pg_bind_model)
            if 'ALTER ROLE' in payload:
                alters_seen.append(payload)
            raise AssertionError(f'unexpected backend call: {cmd!r}')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(nopg_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=nopg_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli(['--non-interactive', '-p', 'betanopg', '--mode', 'megaui', '--regenerate-secrets'])
        self.assertEqual(alters_seen, [])
        self.assertFalse((nopg_sec / sm.WAL).exists())

        # Contradictory WAL resume with no_pg saved deploy-local.compose.yml also refuses ROTATION_TARGET_CHANGED.
        sm.atomic_write(nopg_sec / sm.WAL, json.dumps({
            'version': 1,
            'tx_id': 'tx-nopg-1',
            'stage': 'pre-alter',
            'role': 'mega2',
            'local_endpoint': 'postgres:5432',
            'pg_bind': {'source': os.path.realpath(bind_a), 'target': '/var/lib/postgresql/data', 'pgdata': '/var/lib/postgresql/data', 'pgdata_explicit': True},
            'pending_new_secret': '22' * 32,
        }))
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(nopg_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, *a, **kw: json.dumps(saved_no_pg) if cmd[-3:] == ['config', '--format', 'json'] else AssertionError(cmd)):
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.cli(['--non-interactive', '-p', 'betanopg', '--mode', 'megaui'])
        self.assertEqual(alters_seen, [])

        # 2. Codex R20 P2: WAL-only fallback recovery (no deploy-local.compose.yml, no deploy-state.json)
        # refuses conflicting --set ports.postgres=25433 for BOTH localhost:15433 and 127.0.0.1:15433 before any backend call.
        for host_prefix in ('localhost', '127.0.0.1'):
            with self.subTest(wal_fallback_host=host_prefix):
                ep = f'{host_prefix}:15433'
                fb_dep = self.root.parents[2] / f'wal-fallback-{host_prefix}'
                fb_sec = fb_dep / 'secrets' / 'betafb'
                fb_sec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(fb_sec, mode='megaui', explicit_secrets={sm.PG: old_pw}, address=ep)
                sm.atomic_write(fb_sec / sm.WAL, json.dumps({
                    'version': 1,
                    'tx_id': f'tx-fb-{host_prefix}',
                    'stage': 'post-commit',
                    'role': 'mega2',
                    'local_endpoint': ep,
                    'pg_bind': {'source': os.path.realpath(bind_a), 'target': '/var/lib/postgresql/data', 'pgdata': '/var/lib/postgresql/data', 'pgdata_explicit': True},
                    'pending_new_secret': '33' * 32,
                }))
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(fb_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke docker/psql')), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betafb', '--mode', 'megaui',
                        '--set', 'ports.postgres=25433',
                    ])

        # 3. Claude R20 P2-3: real install.lock flock(LOCK_EX) contention in regenerate_from_state fails with BlockingIOError.
        lock_dep = self.root.parents[2] / 'lock-contention-dep'
        lock_sec = lock_dep / 'secrets' / 'betalock'
        lock_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(lock_sec, mode='storage-only', explicit_secrets={sm.PG: old_pw})
        before_lock = {p.name: p.read_bytes() for p in lock_sec.iterdir()}
        ready_f = self.root.parent / 'lock-held.ready'
        lock_holder = subprocess.Popen(
            [
                sys.executable, '-I', '-B', '-c',
                'import fcntl, os, pathlib, sys, time\n'
                'lock_path, ready_path = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n'
                'fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)\n'
                'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                'ready_path.write_text("locked", encoding="utf-8")\n'
                'time.sleep(30)\n',
                str(lock_sec / 'install.lock'),
                str(ready_f),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_f.exists() and time.monotonic() < deadline:
                if lock_holder.poll() is not None:
                    self.fail(lock_holder.stderr.read() if lock_holder.stderr else 'lock_holder exited early')
                time.sleep(0.02)
            self.assertTrue(ready_f.exists())
            with patch.object(sm, 'quiet', side_effect=AssertionError('must block on lock before docker')), \
                    self.assertRaises(BlockingIOError):
                sm.cli(['--non-interactive', '--regenerate-secrets', '-p', 'betalock', '--mode=storage-only', '--deploy-dir', str(lock_dep)])
            self.assertEqual({p.name: p.read_bytes() for p in lock_sec.iterdir() if p.name != 'install.lock'}, before_lock)
        finally:
            lock_holder.terminate()
            lock_holder.wait(timeout=5)
            if lock_holder.stderr:
                lock_holder.stderr.close()

    def test_dl84_codex_r21_p1_inline_consumers_refused_before_alter_and_after_resume(self):
        # Codex R21 P1: adopted complete generations with inline DB overrides in deploy-local.compose.yml or gateway.json
        # must refuse CREDENTIAL_CONFLICT before WAL/ALTER (fresh + dry-run + resume); once inline overrides are removed,
        # rotation completes cleanly and generation_complete remains True.
        old_pw = 'old'
        next_pw = '99' * 32
        pg_bind = self.root.parent / 'r21p1-pg-bind'
        (pg_bind / '18' / 'docker').mkdir(parents=True)
        (pg_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')

        for mode in ('storage-only', 'megaui'):
            for consumer in ('compose', 'gateway'):
                with self.subTest(mode=mode, consumer=consumer):
                    dep = self.root.parents[2] / f'r21p1-{mode}-{consumer}'
                    sec = dep / 'secrets' / 'betar21'
                    sec.mkdir(parents=True, mode=0o700)
                    init_env = sm.ensure_project_secrets(sec, mode=mode, explicit_secrets={sm.PG: old_pw}, adopted=True)
                    base_services = {
                        'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'bind', 'source': str(pg_bind), 'target': '/var/lib/postgresql'}]},
                        'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': init_env['rustfs']['RUSTFS_ACCESS_KEY'], 'RUSTFS_SECRET_KEY': init_env['rustfs']['RUSTFS_SECRET_KEY']}},
                        'rustfs-init': {'image': 'rustfs:1'},
                        'mega2': {'image': 'genedna/mega2:latest', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pw}@postgres:5432/mega2'}},
                    }
                    if mode == 'megaui':
                        base_services.update({
                            'website-db-init': {'image': 'node:22', 'environment': {'DATABASE_URL': f'postgres://mega2:{old_pw}@postgres:5432/megaui', 'DATABASE_ADMIN_URL': f'postgres://mega2:{old_pw}@postgres:5432/postgres'}},
                            'megaui-collab': {'image': 'node:22'},
                            'megaui-next': {'image': 'node:22', 'environment': {'DATABASE_URL': f'postgres://mega2:{old_pw}@postgres:5432/megaui'}},
                        })
                    inline_compose = {'services': copy.deepcopy(base_services)}
                    inline_compose['services']['postgres']['environment'] = {'POSTGRES_PASSWORD': old_pw}
                    if consumer == 'compose':
                        sm.atomic_write(sec / 'deploy-local.compose.yml', json.dumps(inline_compose))
                    else:
                        clean_model = {
                            'services': {
                                k: ({'image': v['image'], 'volumes': v['volumes']} if k == 'postgres' else {'image': v['image']})
                                for k, v in base_services.items()
                            }
                        }
                        sm.write_model(sec, clean_model, init_env, {'deployment.mode': mode}, check_project_label=False)
                        sm.atomic_write(sec / 'gateway.json', json.dumps({'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pw}@postgres:5432/mega2'}}}}))
                        # generation_complete may be True on adopted inline compose, and on canonical compose + gateway.json when matching saved.
                    if consumer == 'compose':
                        self.assertTrue(sm.generation_complete(sec, mode))

                    backend = Backend(sec)
                    before = {p.name: p.read_bytes() for p in sec.iterdir()}

                    # 1. Direct rotate(), live sm.cli, and --dry-run must refuse CREDENTIAL_CONFLICT with 0 PG calls/ALTERs and no WAL.
                    with patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke docker')), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.rotate(sec, 'mega2', backend, regenerate=True, mode=mode, expected_address='postgres:5432')
                    self.assertEqual(backend.events, [])
                    self.assertEqual(backend.password, old_pw)
                    self.assertFalse((sec / sm.WAL).exists())
                    self.assertEqual({p.name: p.read_bytes() for p in sec.iterdir()}, before)

                    tpl_path = self.root.parent / f'r21p1-{mode}-{consumer}.yml'
                    tpl_path.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
                    cli_model = inline_compose if consumer == 'compose' else clean_model

                    def r21_quiet(cmd, payload='', env=None):
                        if cmd[-3:] == ['config', '--format', 'json']:
                            return json.dumps(cli_model)
                        if cmd[:2] == ['docker', 'ps']:
                            return 'pg-r21-1\n'
                        if cmd[:2] == ['docker', 'inspect']:
                            if '{{json .Config.Env}}' in cmd:
                                return json.dumps([])
                            if '{{json .Mounts}}' in cmd:
                                return json.dumps([{'Type': 'bind', 'Source': str(pg_bind), 'Destination': '/var/lib/postgresql'}])
                            if '{{.Config.Image}}' in cmd:
                                return 'postgres:18.7-alpine3.24'
                        if cmd[:3] == ['docker', 'exec', '-i']:
                            pass_val = payload.splitlines()[0] if payload else ''
                            if pass_val != backend.password:
                                raise sm.Refusal('AUTH_REJECTED')
                            if 'SELECT current_user' in payload:
                                return 'mega2\n'
                            if 'pg_hba_file_rules' in payload:
                                return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                            if 'ALTER ROLE' in payload:
                                raise AssertionError('ALTER must not be called when inline consumers exist')
                            return ''
                        raise AssertionError(cmd)

                    for extra in (['--dry-run'], []):
                        with patch.object(sm, 'inspect_volumes', return_value=False), \
                                patch.object(sm, 'quiet', side_effect=r21_quiet), \
                                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                            sm.cli([
                                '--non-interactive', '--regenerate-secrets', '-p', 'betar21', f'--mode={mode}',
                                '--deploy-dir', str(dep), '--set', f'compose.file={tpl_path}', *extra,
                            ])
                        self.assertEqual(backend.events, [])
                        self.assertFalse((sec / sm.WAL).exists())
                        if extra == ['--dry-run']:
                            self.assertEqual({p.name: p.read_bytes() for p in sec.iterdir()}, before)
                        else:
                            self.assertEqual({p.name: p.read_bytes() for p in sec.iterdir() if p.name != 'install.lock'}, before)

                    # 2. Interrupted WAL resume with inline override present refuses CREDENTIAL_CONFLICT and keeps WAL intact.
                    refs = sorted(f'{fname}:{key}' for fname, key in sm.rotation_targets(sec, 'mega2', None, mode=mode))
                    sm.atomic_write(sec / sm.WAL, json.dumps({
                        'tx_id': f'r21-wal-{mode}-{consumer}',
                        'role': 'mega2',
                        'external': None,
                        'old_secret_ref': refs,
                        'stage': 'pre-alter',
                        'local_endpoint': 'postgres:5432',
                        'pending_new_secret': next_pw,
                        'adopted': True,
                    }))
                    backend.password = next_pw
                    wal_bytes = (sec / sm.WAL).read_bytes()
                    with patch.object(sm, 'quiet', side_effect=AssertionError('must refuse before docker/PG on resume')), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.rotate(sec, 'mega2', backend, regenerate=True, mode=mode, expected_address='postgres:5432')
                    self.assertTrue((sec / sm.WAL).exists())
                    self.assertEqual((sec / sm.WAL).read_bytes(), wal_bytes)

                    # 3. Once inline override is migrated/removed, interrupted resume finishes cleanly and keeps generation_complete True.
                    if consumer == 'compose':
                        sm.write_model(sec, cli_model, init_env, {'deployment.mode': mode}, check_project_label=False)
                        sm.ensure_project_secrets(sec, mode=mode, explicit_secrets={sm.PG: old_pw}, adopted=True)
                    else:
                        (sec / 'gateway.json').unlink()
                    sm.rotate(sec, 'mega2', backend, regenerate=True, mode=mode, expected_address='postgres:5432')
                    self.assertFalse((sec / sm.WAL).exists())
                    self.assertEqual(sm.saved_values(sec)[sm.PG], next_pw)
                    self.assertTrue(sm.generation_complete(sec, mode))

                    # 4. Subsequent clean fresh rotation also succeeds and keeps generation_complete True.
                    next_pw_2 = 'aa' * 32
                    with patch.object(sm.secrets, 'token_hex', side_effect=lambda n=32: next_pw_2 if n == 32 else 'bb' * 16):
                        sm.rotate(sec, 'mega2', backend, regenerate=True, mode=mode, expected_address='postgres:5432')
                    self.assertFalse((sec / sm.WAL).exists())
                    self.assertEqual(sm.saved_values(sec)[sm.PG], next_pw_2)
                    self.assertIn('alter', backend.events)
                    self.assertTrue(sm.generation_complete(sec, mode))

    def test_dl84_flow_yaml_external_inline_envfile_and_multi_target_consistency(self):
        # Codex R22 P1 + P2 + Claude R22 P2-1:
        # 1. Flow-style YAML in deploy-local.compose.yml / gateway.json refuses UNSUPPORTED_LEGACY_FORMAT
        #    before ALTER and preserves WAL on resume until removed.
        # 2. External inline consumers in deploy-local.compose.yml & gateway.json (live + dry-run),
        #    non-managed env_file consumers (DB_KEYS + POSTGRES_PASSWORD), inline POSTGRES_PASSWORD-only,
        #    and conflicting multi-file external passwords on fresh --dry-run (Codex R22 P2).
        # 3. Unrelated role/endpoint inline DSNs do NOT block rotation.
        flow_dep = self.root.parents[2] / 'r22-flow-yaml-dep'
        flow_sec = flow_dep / 'secrets' / 'beta'
        flow_sec.mkdir(parents=True, mode=0o700)
        sm.atomic_write(flow_sec / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(flow_sec / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid/megaui?sslmode=require\n')
        sm.atomic_write(
            flow_sec / 'deploy-local.compose.yml',
            "services:\n  mega2: {image: 'genedna/mega2:latest', env_file: 'mega2.env', environment: {MEGA_DATABASE__DB_URL: 'postgres://mega2:old@pg.invalid/db?sslmode=require'}}\n",
        )
        biz_f = self.root.parent / 'r22-ext-biz.dsn'
        adm_f = self.root.parent / 'r22-ext-adm.dsn'
        sm.atomic_write(biz_f, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        sm.atomic_write(adm_f, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')
        ext_state = {'pw': 'old', 'alters': 0}

        def ext_psql(cmd, payload='', env=None):
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER USER "mega2"'):
                raise AssertionError('ALTER must NOT run with flow-style YAML or inline consumers')
            if 'SELECT current_user' in sql:
                if pw == ext_state['pw']:
                    return 'mega2\n'
                raise sm.Refusal('AUTH_REJECTED')
            return 'postgres\n'

        before_flow_mega2 = (flow_sec / 'mega2.env').read_bytes()
        for extra in ([], ['--dry-run']):
            with patch.object(sm, 'quiet', side_effect=ext_psql), \
                    self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(flow_dep),
                    '--secret-file', f'database.external_mega2_url={biz_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    *extra,
                ])
        self.assertFalse((flow_sec / sm.WAL).exists())
        self.assertEqual((flow_sec / 'mega2.env').read_bytes(), before_flow_mega2)

        # Resume path with flow-style YAML keeps WAL intact until override is removed.
        next_ext = '66' * 32
        sm.atomic_write(flow_sec / sm.WAL, json.dumps({
            'version': 1, 'tx_id': 'tx-flow-resume', 'stage': 'pre-alter', 'role': 'mega2',
            'external': 'pg.invalid:5432',
            'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'megaui-next.env:DATABASE_URL'],
            'pending_new_secret': next_ext,
        }))
        wal_flow_bytes = (flow_sec / sm.WAL).read_bytes()
        with patch.object(sm, 'quiet', side_effect=ext_psql), \
                self.assertRaisesRegex(sm.Refusal, '^UNSUPPORTED_LEGACY_FORMAT$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(flow_dep),
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ])
        self.assertTrue((flow_sec / sm.WAL).exists())
        self.assertEqual((flow_sec / sm.WAL).read_bytes(), wal_flow_bytes)
        (flow_sec / 'deploy-local.compose.yml').unlink()

        # External inline consumer in deploy-local.compose.yml or gateway.json (live + dry-run -> CREDENTIAL_CONFLICT, 0 ALTERs),
        # plus non-managed env_file consumer (kills inl_ext_never, inl_envfile_*).
        (flow_sec / sm.WAL).unlink()
        ext_state['pw'] = 'old'
        for ext_label, writer in (
            ('compose_ext_inline', lambda: sm.atomic_write(flow_sec / 'deploy-local.compose.yml', json.dumps({'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@pg.invalid:5432/db'}}}}))),
            ('gateway_ext_inline', lambda: sm.atomic_write(flow_sec / 'gateway.json', json.dumps({'services': {'megaui-next': {'environment': {'DATABASE_URL': 'postgres://mega2:old@pg.invalid:5432/megaui'}}}}))),
            ('nonmanaged_ext_envfile', lambda: (
                sm.atomic_write(flow_sec / 'legacy-web.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid:5432/megaui\n'),
                sm.atomic_write(flow_sec / 'deploy-local.compose.yml', json.dumps({'services': {'megaui-next': {'env_file': [{'path': str(flow_sec / 'legacy-web.env'), 'format': 'raw'}]}}})),
            )),
        ):
            with self.subTest(ext_inline=ext_label):
                for cleanup in ('deploy-local.compose.yml', 'gateway.json', 'legacy-web.env'):
                    (flow_sec / cleanup).unlink(missing_ok=True)
                writer()
                for extra in ([], ['--dry-run']):
                    with patch.object(sm, 'quiet', side_effect=ext_psql), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli([
                            '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(flow_dep),
                            '--secret-file', f'database.external_mega2_url={biz_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            *extra,
                        ])
                    self.assertFalse((flow_sec / sm.WAL).exists())
        for cleanup in ('deploy-local.compose.yml', 'gateway.json', 'legacy-web.env'):
            (flow_sec / cleanup).unlink(missing_ok=True)

        # Codex R22 P2: fresh external --dry-run refuses CREDENTIAL_CONFLICT with 0 backend calls when targets disagree.
        sm.atomic_write(flow_sec / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:different@pg.invalid/megaui?sslmode=require\n')
        for extra in (['--dry-run'], []):
            with patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke psql on multi-target pw mismatch')), \
                    self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(flow_dep),
                    '--secret-file', f'database.external_mega2_url={biz_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    *extra,
                ])
            self.assertFalse((flow_sec / sm.WAL).exists())
        sm.atomic_write(flow_sec / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid/megaui?sslmode=require\n')

        # Other-role / other-endpoint inline DSN does NOT block external rotation.
        sm.atomic_write(
            flow_sec / 'deploy-local.compose.yml',
            json.dumps({'services': {'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://exporter:p@other.invalid:5432/db'}}}}),
        )
        ok_state = {'pw': 'old', 'alters': 0}
        def ok_ext_psql(cmd, payload='', env=None):
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD ') or sql.startswith('ALTER USER "mega2" PASSWORD '):
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                ok_state['alters'] += 1
                ok_state['pw'] = json.loads((flow_sec / sm.WAL).read_text())['pending_new_secret']
                return 'ALTER ROLE\n'
            if 'SELECT current_user' in sql:
                if 'pgadmin@' in cmd[-1]:
                    if pw == 'adminpw':
                        return 'pgadmin\n'
                    raise sm.Refusal('AUTH_REJECTED')
                if pw == ok_state['pw']:
                    return 'mega2\n'
                raise sm.Refusal('AUTH_REJECTED')
            return 'postgres\n'
        with patch.object(sm, 'quiet', side_effect=ok_ext_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(flow_dep),
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ])
        self.assertEqual(ok_state['alters'], 1)
        self.assertFalse((flow_sec / sm.WAL).exists())

        # Local inline POSTGRES_PASSWORD-only and non-managed env_file with POSTGRES_PASSWORD (kills inl_env_pgpw_off & inl_envfile_pgpw_off).
        loc_dep = self.root.parents[2] / 'r22-local-pgpw'
        loc_sec = loc_dep / 'secrets' / 'betapgpw'
        loc_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(loc_sec, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        loc_backend = Backend(loc_sec)
        for loc_case, make_cfg in (
            ('inline_pgpw_only', lambda: sm.atomic_write(loc_sec / 'deploy-local.compose.yml', json.dumps({'services': {'postgres': {'environment': {'POSTGRES_PASSWORD': 'old'}}}}))),
            ('envfile_pgpw_only', lambda: (
                sm.atomic_write(loc_sec / 'legacy-pg.env', 'POSTGRES_PASSWORD=old\n'),
                sm.atomic_write(loc_sec / 'deploy-local.compose.yml', json.dumps({'services': {'postgres': {'env_file': [{'path': str(loc_sec / 'legacy-pg.env'), 'format': 'raw'}]}}})),
            )),
        ):
            with self.subTest(loc_pgpw=loc_case):
                (loc_sec / 'legacy-pg.env').unlink(missing_ok=True)
                make_cfg()
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.rotate(loc_sec, 'mega2', loc_backend, regenerate=True, mode='storage-only', expected_address='postgres:5432')
                self.assertEqual(loc_backend.events, [])
                self.assertFalse((loc_sec / sm.WAL).exists())

        # Claude R23 P2-3 + P2-1:
        # --flag=-odd-val (= form with leading hyphen) parses cleanly via sm.cli_state,
        # while space-separated missing values (--deploy-dir --dry-run) still refuse MISSING_VALUE.
        odd_state, odd_root = sm.cli_state([
            '--non-interactive', '--print-config', '-p', 'beta', '--mode=megaui',
            f'--deploy-dir=-odd-dir',
        ])
        self.assertTrue(odd_state['values']['deployment.deploy_dir'].endswith('-odd-dir'))
        self.assertEqual(odd_root.name, 'beta')
        with self.assertRaisesRegex(sm.Refusal, '^MISSING_VALUE$'):
            sm.cli_state(['--non-interactive', '--deploy-dir', '--dry-run'])
        with self.assertRaisesRegex(sm.Refusal, '^MISSING_VALUE$'):
            sm.cli_state(['--non-interactive', '--deploy-dir='])
        # Note: WAL 'stage' field is a fixed 'pre-alter' schema tag on all fresh production WALs.
        fresh_wal_probe_dep = self.root.parents[2] / 'r23-wal-stage-tag'
        fresh_wal_sec = fresh_wal_probe_dep / 'secrets' / 'beta'
        fresh_wal_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(fresh_wal_sec, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        stage_backend = Backend(fresh_wal_sec)
        stage_backend.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(fresh_wal_sec, 'mega2', stage_backend, regenerate=True, mode='storage-only')
        self.assertEqual(json.loads((fresh_wal_sec / sm.WAL).read_text(encoding='utf-8'))['stage'], 'pre-alter')

    def test_dl84_custom_port_resume_disconnected_consumer_and_resume_flag_guard(self):
        # 1. Codex R24 P1-1: saved compose.file + rotation-time --set ports.postgres=25433 (not saved in deploy-state.json)
        # resumes cleanly under custom MEGA2_DEPLOY_DIR without CREDENTIAL_CONFLICT (1 ALTER, WAL removed).
        old_p = 'old-p1-1'
        new_p = 'ab' * 32
        third_p = 'cd' * 32
        dep_p = self.root.parents[2] / 'r25-custom-port-resume'
        sec_p = dep_p / 'secrets' / 'betaport'
        sec_p.mkdir(parents=True, mode=0o700)
        bind_p = self.root.parent / 'r25-custom-port-bind'
        (bind_p / '18' / 'docker').mkdir(parents=True)
        (bind_p / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        tpl_p = self.root.parent / 'r25-linux-stock.yml'
        stock_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432}],
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
        }
        tpl_p.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        init_env = sm.ensure_project_secrets(sec_p, mode='storage-only', explicit_secrets={sm.PG: old_p}, address='127.0.0.1:25433')
        saved_model = json.loads(json.dumps(stock_model))
        saved_model['services']['postgres']['ports'][0]['published'] = '25433'
        saved_model['services']['postgres']['volumes'] = [{'type': 'bind', 'source': str(bind_p), 'target': '/var/lib/postgresql'}]
        saved_model['services']['mega2']['environment']['MEGA_DATABASE__DB_URL'] = f'postgres://mega2:{old_p}@127.0.0.1:25433/mega2'
        sm.write_model(sec_p, saved_model, init_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 25433}, check_project_label=False)
        (dep_p / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {
                'deployment.project_name': 'betaport',
                'compose.file': str(tpl_p),
                'paths.postgres_dir': str(bind_p),
            }}),
            encoding='utf-8',
        )
        p_state = {'alters': 0, 'pw': old_p}
        real_pub = sm.publish

        class _CrashAfterAlter(Exception):
            pass

        def crash_pub(*_a, **_kw):
            raise _CrashAfterAlter('crash after alter')

        def p_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(saved_model if str(sec_p / 'deploy-local.compose.yml') in cmd else stock_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-port-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_p), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != p_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    p_state['alters'] += 1
                    p_state['pw'] = new_p
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_p)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=new_p), \
                patch.object(sm, 'quiet', side_effect=p_quiet):
            with patch.object(sm, 'publish', side_effect=crash_pub):
                with self.assertRaises(_CrashAfterAlter):
                    sm.cli([
                        '--non-interactive', '-p', 'betaport', '--mode=storage-only',
                        '--regenerate-secrets', '--set', 'ports.postgres=25433',
                    ])
            self.assertEqual(p_state['alters'], 1)
            self.assertTrue((sec_p / sm.WAL).exists())
            # Codex R24 P1-2 (resume variant): disconnected consumer (removed mega2.env_file) refuses CREDENTIAL_CONFLICT
            # while keeping the pending WAL intact.
            cmp_doc = json.loads((sec_p / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            orig_cmp_text = (sec_p / 'deploy-local.compose.yml').read_text(encoding='utf-8')
            saved_mega2_ef = cmp_doc['services']['mega2'].pop('env_file')
            sm.atomic_write(sec_p / 'deploy-local.compose.yml', json.dumps(cmp_doc, indent=2) + '\n')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli(['--non-interactive', '-p', 'betaport', '--mode=storage-only'])
            self.assertTrue((sec_p / sm.WAL).exists())
            # Cross-wired consumer (mega2 binding postgres.env instead of mega2.env) also refuses on resume.
            cmp_doc['services']['mega2']['env_file'] = [{'path': str(sec_p / 'postgres.env'), 'format': 'raw', 'required': True}]
            sm.atomic_write(sec_p / 'deploy-local.compose.yml', json.dumps(cmp_doc, indent=2) + '\n')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli(['--non-interactive', '-p', 'betaport', '--mode=storage-only'])
            self.assertTrue((sec_p / sm.WAL).exists())
            # Restore canonical compose and finish resume cleanly WITHOUT repeating --set ports.postgres=25433.
            cmp_doc['services']['mega2']['env_file'] = saved_mega2_ef
            sm.atomic_write(sec_p / 'deploy-local.compose.yml', orig_cmp_text)
            with patch.object(sm.secrets, 'token_hex', return_value=third_p), \
                    patch.object(sm, 'publish', real_pub):
                sm.cli(['--non-interactive', '-p', 'betaport', '--mode=storage-only'])
            self.assertEqual(p_state['alters'], 1)
            self.assertEqual(p_state['pw'], new_p)
            self.assertFalse((sec_p / sm.WAL).exists())
            self.assertEqual(sm.saved_values(sec_p)[sm.PG], new_p)
            self.assertIn(f':{new_p}@127.0.0.1:25433/mega2', (sec_p / 'mega2.env').read_text(encoding='utf-8'))

            # Codex R24 P1-2 (pre-ALTER variant): missing or cross-wired mega2.env_file refuses BEFORE ALTER or WAL write.
            p_state['alters'] = 0
            cmp_doc2 = json.loads((sec_p / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            cmp_doc2['services']['mega2'].pop('env_file')
            sm.atomic_write(sec_p / 'deploy-local.compose.yml', json.dumps(cmp_doc2, indent=2) + '\n')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'betaport', '--mode=storage-only',
                    '--regenerate-secrets', '--set', 'ports.postgres=25433',
                ])
            self.assertEqual(p_state['alters'], 0)
            self.assertFalse((sec_p / sm.WAL).exists())

        # 2. Claude R24 P2-1: external resume --dry-run and live conflict checks caller_passwords against WAL old secret (0 quiet calls).
        ext_res_dep = self.root.parents[2] / 'r25-ext-resume-conflict'
        ext_res_sec = ext_res_dep / 'secrets' / 'extres'
        ext_res_sec.mkdir(parents=True, mode=0o700)
        sm.publish(ext_res_sec, {
            'mega2': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require'},
            'megaui-next': {'DATABASE_URL': 'postgres://mega2:old@pg.invalid:5432/megaui?sslmode=require'},
        })
        ext_targets = sm.rotation_targets(ext_res_sec, 'mega2', 'pg.invalid:5432')
        sm.atomic_write(ext_res_sec / sm.WAL, json.dumps({
            'role': 'mega2',
            'external': 'pg.invalid:5432',
            'old_secret_ref': sorted(f'{n}:{k}' for n, k in ext_targets),
            'stage': 'pre-alter',
            'tx_id': '91' * 16,
            'pending_new_secret': 'ef' * 32,
        }, sort_keys=True))
        wal_before_ext = (ext_res_sec / sm.WAL).read_bytes()
        diff_web = self.root.parent / 'r25-ext-diff.dsn'
        sm.atomic_write(diff_web, 'postgres://mega2:different@pg.invalid:5432/megaui?sslmode=require\n')
        def live_precommit_auth_fail(cmd, payload='', env=None):
            if 'ALTER' in payload:
                raise AssertionError('must not ALTER on caller password conflict')
            raise sm.Refusal('AUTH_REJECTED')

        for ext_extra, quiet_side in (
            (['--dry-run'], AssertionError('must not invoke quiet')),
            ([], live_precommit_auth_fail),
        ):
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ext_res_dep)}, clear=False), \
                    patch.object(sm, 'quiet', side_effect=quiet_side):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'extres', '--mode=megaui',
                        '--secret-file', f'database.external_megaui_url={diff_web}',
                        *ext_extra,
                    ])
            self.assertEqual((ext_res_sec / sm.WAL).read_bytes(), wal_before_ext)

        # 3. Claude R24 P2-2: bundled ./deploy-local.sh with --set deployment.resume_secrets_rotation=true
        # WITHOUT --regenerate-secrets while WAL is pending refuses fail-closed with ROTATION_PENDING.
        bundle = self.root.parents[2] / 'bundle-r25-guard'
        bundle_sh = STAGE / 'deploy-local.sh'
        bundle.mkdir(parents=True, mode=0o700)
        b_sec = bundle / 'secrets' / 'p84guard'
        b_sec.mkdir(parents=True, mode=0o700)
        sm.atomic_write(b_sec / sm.WAL, json.dumps({
            'role': 'mega2', 'external': None, 'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
            'stage': 'pre-alter', 'tx_id': '92' * 16, 'pending_new_secret': 'aa' * 32,
        }))
        proc_guard = subprocess.run(
            [
                str(bundle_sh),
                '--non-interactive', '--mode=megaui',
                '--set', 'deployment.project_name=p84guard',
                '--set', 'deployment.resume_secrets_rotation=true',
            ],
            cwd=str(STAGE),
            env={
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': str(bundle),
                'TMPDIR': str(bundle),
                'MEGA2_DEPLOY_DIR': str(bundle),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_guard.returncode, 2, proc_guard.stderr)
        self.assertEqual(json.loads(proc_guard.stderr)['error']['code'], 'ROTATION_PENDING')
        self.assertTrue((b_sec / sm.WAL).exists())
        # Claude R25 P2-3 & P2-4: app forwarding carries key & --regenerate-secrets guidance, while direct sm.cli_state admits non-app caller.
        guard_err = json.loads(proc_guard.stderr)['error']
        self.assertEqual(guard_err['key'], 'deployment.resume_secrets_rotation')
        self.assertIn('--regenerate-secrets', guard_err['message'])
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(bundle)}, clear=False):
            non_app_vals = sm.require_derived_secrets_dir({
                'deployment.deploy_dir': str(bundle),
                'deployment.project_name': 'p84guard',
                'deployment.resume_secrets_rotation': True,
            })
            self.assertEqual(non_app_vals, b_sec)

        # 4. Claude R25/R26 P2-1: canonical <svc>.env valid + ONLY extra stale inline or env_file consumer triggers CREDENTIAL_CONFLICT,
        # paired with a positive control confirming canonical compose rotates cleanly.
        nm_dep = self.root.parents[2] / 'r26-nonmasking-inline'
        nm_sec = nm_dep / 'secrets' / 'betanm'
        nm_sec.mkdir(parents=True, mode=0o700)
        nm_env = sm.ensure_project_secrets(nm_sec, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        canonical_pg_ef = {'path': str(nm_sec / 'postgres.env'), 'format': 'raw', 'required': True}
        canonical_m2_ef = {'path': str(nm_sec / 'mega2.env'), 'format': 'raw', 'required': True}
        sm.atomic_write(nm_sec / 'legacy-extra-m2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@postgres:5432/mega2\n')
        sm.atomic_write(nm_sec / 'legacy-extra-pg.env', 'POSTGRES_PASSWORD=old\n')
        for nm_case, nm_compose in (
            ('extra_envfile_dbkey', {'services': {'postgres': {'env_file': [canonical_pg_ef]}, 'mega2': {'env_file': [canonical_m2_ef, {'path': str(nm_sec / 'legacy-extra-m2.env'), 'format': 'raw', 'required': True}]}}}),
            ('extra_envfile_pgpw', {'services': {'postgres': {'env_file': [canonical_pg_ef, {'path': str(nm_sec / 'legacy-extra-pg.env'), 'format': 'raw', 'required': True}]}, 'mega2': {'env_file': [canonical_m2_ef]}}}),
            ('extra_inline_pgpw', {'services': {'postgres': {'env_file': [canonical_pg_ef], 'environment': {'POSTGRES_PASSWORD': 'old'}}, 'mega2': {'env_file': [canonical_m2_ef]}}}),
        ):
            with self.subTest(nonmasking=nm_case):
                sm.atomic_write(nm_sec / 'deploy-local.compose.yml', json.dumps(nm_compose))
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.rotate(nm_sec, 'mega2', Backend(nm_sec), regenerate=True, mode='storage-only', expected_address='postgres:5432')
                self.assertEqual(sm.read_env(nm_sec / 'mega2.env')['MEGA_DATABASE__DB_URL'], nm_env['mega2']['MEGA_DATABASE__DB_URL'])
        # Positive control: clean canonical compose rotates cleanly [direct, alter, direct].
        sm.atomic_write(nm_sec / 'deploy-local.compose.yml', json.dumps({
            'services': {'postgres': {'env_file': [canonical_pg_ef]}, 'mega2': {'env_file': [canonical_m2_ef]}}
        }))
        nm_events = []
        class _NmBackend:
            def login(self, role, pw):
                nm_events.append(('direct', role, pw))
                return pw == self._pw
            def alter(self, sql, new_pw):
                nm_events.append(('alter', new_pw))
                self._pw = new_pw
            def __init__(self):
                self._pw = 'old'
        nm_be = _NmBackend()
        sm.rotate(nm_sec, 'mega2', nm_be, regenerate=True, mode='storage-only', expected_address='postgres:5432')
        self.assertEqual([e[0] for e in nm_events], ['direct', 'alter', 'direct'])
        self.assertNotEqual(sm.read_env(nm_sec / 'mega2.env')['MEGA_DATABASE__DB_URL'], nm_env['mega2']['MEGA_DATABASE__DB_URL'])

        # 5. Claude R25 P2-2: external-PG disconnected-consumer & cross-wired/required/key checks.
        ext_dc_dep = self.root.parents[2] / 'r26-ext-disconnected'
        ext_dc_sec = ext_dc_dep / 'secrets' / 'betadc'
        ext_dc_sec.mkdir(parents=True, mode=0o700)
        sm.publish(ext_dc_sec, {
            'mega2': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require'},
            'megaui-next': {'DATABASE_URL': 'postgres://mega2:old@pg.invalid:5432/megaui?sslmode=require'},
        })
        ext_m2_ef = {'path': str(ext_dc_sec / 'mega2.env'), 'format': 'raw', 'required': True}
        ext_web_ef = {'path': str(ext_dc_sec / 'megaui-next.env'), 'format': 'raw', 'required': True}
        sm.atomic_write(ext_dc_sec / 'alt-nokey.env', 'OTHER_VAR=1\n')
        ext_dc_dsn = self.root.parent / 'r26-ext-dc.dsn'
        sm.atomic_write(ext_dc_dsn, 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require\n')
        ext_dc_adm = self.root.parent / 'r26-ext-dc-adm.dsn'
        sm.atomic_write(ext_dc_adm, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')
        for dc_case, dc_doc in (
            ('ext_no_envfile', {'services': {'mega2': {'image': 'mega2:1'}, 'megaui-next': {'env_file': [ext_web_ef]}}}),
            ('ext_required_false', {'services': {'mega2': {'env_file': [{'path': str(ext_dc_sec / 'mega2.env'), 'format': 'raw', 'required': False}]}, 'megaui-next': {'env_file': [ext_web_ef]}}}),
            ('ext_missing_keys', {'services': {'mega2': {'env_file': [{'path': str(ext_dc_sec / 'alt-nokey.env'), 'format': 'raw', 'required': True}]}, 'megaui-next': {'env_file': [ext_web_ef]}}}),
            ('ext_crosswire_with_valid', {'services': {'mega2': {'env_file': [ext_m2_ef, ext_web_ef]}, 'megaui-next': {'env_file': [ext_web_ef]}}}),
        ):
            with self.subTest(ext_dc=dc_case):
                sm.atomic_write(ext_dc_sec / 'deploy-local.compose.yml', json.dumps(dc_doc))
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ext_dc_dep)}, clear=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke psql/docker')), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'betadc', '--mode=megaui',
                        '--secret-file', f'database.external_mega2_url={ext_dc_dsn}',
                        '--secret-file', f'database.external_admin_url={ext_dc_adm}',
                    ])

        # 6. Claude R25 P2-5: resume refinements (saved ports.postgres, caller deployment.platform, no saved compose fallback,
        # >1 caller_passwords on external resume, malformed WAL on external dry-run resume).
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_p)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=p_quiet):
            # Restore saved_model state with caller override on deployment.platform during resume: refuses CREDENTIAL_CONFLICT.
            p_wal_bind = {
                'source': os.path.realpath(bind_p),
                'target': '/var/lib/postgresql',
                'pgdata': '/var/lib/postgresql/18/docker',
                'pgdata_explicit': False,
            }
            sm.atomic_write(sec_p / sm.WAL, json.dumps({
                'role': 'mega2', 'external': None,
                'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
                'stage': 'pre-alter', 'tx_id': '88' * 16, 'pending_new_secret': 'be' * 32,
                'local_endpoint': '127.0.0.1:25433',
                'pg_bind': p_wal_bind,
            }, sort_keys=True))
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'betaport', '--mode=storage-only',
                    '--set', 'deployment.platform=linux',
                ])
            # With deploy-local.compose.yml absent, fallback_addr preserves 127.0.0.1:25433 WITHOUT conflicting against 15433 template.
            (sec_p / 'deploy-local.compose.yml').unlink()
            with patch.object(sm, 'publish', side_effect=lambda *_a, **_kw: None), \
                    contextlib.redirect_stdout(io.StringIO()):
                p_state['pw'] = 'be' * 32
                sm.cli(['--non-interactive', '-p', 'betaport', '--mode=storage-only', '--regenerate-secrets', '--dry-run'])
                sm.cli(['--non-interactive', '-p', 'betaport', '--mode=storage-only'])
            p_state['pw'] = new_p
            sm.atomic_write(sec_p / sm.WAL, json.dumps({
                'role': 'mega2', 'external': None,
                'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
                'stage': 'pre-alter', 'tx_id': '89' * 16, 'pending_new_secret': 'be' * 32,
                'local_endpoint': '127.0.0.1:25433',
                'pg_bind': p_wal_bind,
            }, sort_keys=True))
            # Resume with saved ports.postgres=25433 in deploy-state.json + caller passing mismatched ports.postgres=25434 refuses CREDENTIAL_CONFLICT.
            (dep_p / 'deploy-state.json').write_text(
                json.dumps({'schema_version': 1, 'values': {
                    'deployment.project_name': 'betaport',
                    'compose.file': str(tpl_p),
                    'paths.postgres_dir': str(bind_p),
                    'ports.postgres': 25433,
                }}),
                encoding='utf-8',
            )
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'betaport', '--mode=storage-only',
                    '--set', 'ports.postgres=25434',
                ])
            (sec_p / sm.WAL).unlink(missing_ok=True)

        # >1 caller_passwords (including ['old', pending]) and invalid/unrecoverable WAL on dry-run resume (Codex R26 P2 & Claude R26 P2-2).
        ext_m_wal = ext_res_sec / sm.WAL
        sm.atomic_write(ext_m_wal, wal_before_ext.decode('utf-8'))
        pending_ext_pw = json.loads(wal_before_ext.decode('utf-8'))['pending_new_secret']
        with patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke quiet')):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.rotate(ext_res_sec, 'mega2', Backend(ext_res_sec), external='pg.invalid:5432',
                          regenerate=True, dry_run=True, caller_passwords=['old', pending_ext_pw])
            sm.atomic_write(ext_m_wal, json.dumps({'role': 'mega2', 'external': 'pg.invalid:5432', 'pending_new_secret': 'bad'}))
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.rotate(ext_res_sec, 'mega2', Backend(ext_res_sec), external='pg.invalid:5432',
                          regenerate=True, dry_run=True, caller_passwords=['old'])
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.rotate(ext_res_sec, 'mega2', Backend(ext_res_sec), external='pg.invalid:5432',
                          regenerate=True, dry_run=True)
            valid_shape_bad_secret = json.loads(wal_before_ext.decode('utf-8'))
            valid_shape_bad_secret['pending_new_secret'] = 'bad'
            sm.atomic_write(ext_m_wal, json.dumps(valid_shape_bad_secret, sort_keys=True))
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_ROTATION_RECORD$'):
                sm.rotate(ext_res_sec, 'mega2', Backend(ext_res_sec), external='pg.invalid:5432',
                          regenerate=True, dry_run=True, caller_passwords=['old'])
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_ROTATION_RECORD$'):
                sm.rotate(ext_res_sec, 'mega2', Backend(ext_res_sec), external='pg.invalid:5432',
                          regenerate=True, dry_run=True)
        # Restore valid WAL check: unchanged WAL files, zero side effects.
        self.assertEqual(ext_m_wal.read_text(encoding='utf-8'), json.dumps(valid_shape_bad_secret, sort_keys=True))

        # 7. Codex R26 P1: host-network consumer masking changed PostgreSQL published port fails CREDENTIAL_CONFLICT
        # before ALTER / publication on BOTH initial rotation AND crash recovery (retaining WAL & credentials).
        with patch.object(sm, 'inspect_volumes', return_value=False):
            hp_dep = self.root.parents[2] / 'r27-host-port-drift'
            hp_sec = hp_dep / 'secrets' / 'betahp'
            hp_sec.mkdir(parents=True, mode=0o700)
            hp_env = sm.ensure_project_secrets(hp_sec, mode='storage-only', explicit_secrets={sm.PG: old_p}, address='127.0.0.1:25433')
            hp_saved = json.loads(json.dumps(saved_model))
            hp_saved['services']['postgres']['ports'][0]['published'] = '25434'
            sm.write_model(hp_sec, hp_saved, hp_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 25433}, check_project_label=False)
            (hp_dep / 'deploy-state.json').write_text(
                json.dumps({'schema_version': 1, 'values': {
                    'deployment.project_name': 'betahp',
                    'compose.file': str(tpl_p),
                    'paths.postgres_dir': str(bind_p),
                }}),
                encoding='utf-8',
            )
            hp_alters = {'n': 0}
            def hp_quiet(cmd, payload='', env=None):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(hp_saved if str(hp_sec / 'deploy-local.compose.yml') in cmd else stock_model)
                if cmd[:3] == ['docker', 'exec', '-i'] and 'ALTER ROLE' in payload:
                    hp_alters['n'] += 1
                return p_quiet(cmd, payload=payload, env=env)
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_dep)}, clear=False), \
                    patch.object(sm, 'quiet', side_effect=hp_quiet):
                # Initial rotation with --set ports.postgres=25433 refuses CREDENTIAL_CONFLICT with 0 ALTERs and no WAL.
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betahp', '--mode=storage-only',
                        '--regenerate-secrets', '--set', 'ports.postgres=25433',
                    ])
                self.assertEqual(hp_alters['n'], 0)
                self.assertFalse((hp_sec / sm.WAL).exists())
                # Crash recovery with pending WAL at 127.0.0.1:25433 while postgres.ports published 25434 refuses CREDENTIAL_CONFLICT and retains WAL & envs.
                hp_wal_text = json.dumps({
                    'role': 'mega2', 'external': None,
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
                    'stage': 'pre-alter', 'tx_id': 'aa' * 16, 'pending_new_secret': new_p,
                    'local_endpoint': '127.0.0.1:25433',
                }, sort_keys=True)
                sm.atomic_write(hp_sec / sm.WAL, hp_wal_text)
                before_hp_m2 = (hp_sec / 'mega2.env').read_bytes()
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli(['--non-interactive', '-p', 'betahp', '--mode=storage-only'])
                self.assertEqual(hp_alters['n'], 0)
                self.assertEqual((hp_sec / sm.WAL).read_text(encoding='utf-8'), hp_wal_text)
                self.assertEqual((hp_sec / 'mega2.env').read_bytes(), before_hp_m2)

    def test_dl84_transient_bind_resume_non_dry_conflict_and_host_port_edges(self):
        # 1. Codex R28 P1: rotation-time transient paths.postgres_dir (omitted from deploy-state.json) + saved stock
        # named-volume compose.file resumes cleanly on bare recovery CLI without ROTATION_TARGET_CHANGED, while
        # a recovery caller passing a conflicting paths.postgres_dir still refuses ROTATION_TARGET_CHANGED.
        old_p = 'old-r28-p1'
        new_p = 'de' * 32
        third_p = 'fa' * 32
        dep_t = self.root.parents[2] / 'r28-transient-bind'
        sec_t = dep_t / 'secrets' / 'betabind'
        sec_t.mkdir(parents=True, mode=0o700)
        bind_t = self.root.parent / 'r28-bind-dir'
        other_bind_t = self.root.parent / 'r28-other-bind-dir'
        (bind_t / '18' / 'docker').mkdir(parents=True)
        (bind_t / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        (other_bind_t / '18' / 'docker').mkdir(parents=True)
        (other_bind_t / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        tpl_t = self.root.parent / 'r28-stock-nv.yml'
        tpl_t.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        stock_nv = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432}],
                    'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}],
                },
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'},
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
        }
        init_env = sm.ensure_project_secrets(sec_t, mode='storage-only', explicit_secrets={sm.PG: old_p}, address='127.0.0.1:25433')
        live_saved = json.loads(json.dumps(stock_nv))
        live_saved['services']['postgres']['ports'][0]['published'] = '25433'
        live_saved['services']['postgres']['volumes'] = [{'type': 'bind', 'source': str(bind_t), 'target': '/var/lib/postgresql'}]
        live_saved['services']['mega2']['environment']['MEGA_DATABASE__DB_URL'] = f'postgres://mega2:{old_p}@127.0.0.1:25433/mega2'
        sm.write_model(sec_t, live_saved, init_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 25433}, check_project_label=False)
        (dep_t / 'deploy-state.json').write_text(
            json.dumps({'schema_version': 1, 'values': {
                'deployment.project_name': 'betabind',
                'compose.file': str(tpl_t),
            }}),
            encoding='utf-8',
        )
        t_state = {'alters': 0, 'pw': old_p}
        real_pub = sm.publish

        class _CrashPostAlter(Exception):
            pass

        def t_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(live_saved if str(sec_t / 'deploy-local.compose.yml') in cmd else stock_nv)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-bind-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_t), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != t_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    t_state['alters'] += 1
                    t_state['pw'] = new_p
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_t)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=new_p), \
                patch.object(sm, 'quiet', side_effect=t_quiet):
            with patch.object(sm, 'publish', side_effect=_CrashPostAlter('crash')), \
                    self.assertRaises(_CrashPostAlter):
                sm.cli([
                    '--non-interactive', '-p', 'betabind', '--mode=storage-only',
                    '--regenerate-secrets',
                    '--set', f'paths.postgres_dir={bind_t}',
                    '--set', 'ports.postgres=25433',
                ])
            self.assertEqual(t_state['alters'], 1)
            self.assertTrue((sec_t / sm.WAL).exists())
            # Negative control: recovery caller supplying a DIFFERENT paths.postgres_dir still refuses ROTATION_TARGET_CHANGED.
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.cli([
                    '--non-interactive', '-p', 'betabind', '--mode=storage-only',
                    '--set', f'paths.postgres_dir={other_bind_t}',
                ])
            # Claude R28 P2-2: recovery caller supplying a named-volume compose.file + port refuses ROTATION_TARGET_CHANGED,
            # and caller supplying deployment.platform=macos refuses CREDENTIAL_CONFLICT (both keeping WAL and 1 ALTER).
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                sm.cli([
                    '--non-interactive', '-p', 'betabind', '--mode=storage-only',
                    '--set', f'compose.file={tpl_t}', '--set', 'ports.postgres=25433',
                ])
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'betabind', '--mode=storage-only',
                    '--set', 'deployment.platform=macos',
                ])
            self.assertEqual(t_state['alters'], 1)
            self.assertTrue((sec_t / sm.WAL).exists())
            # Documented restart without repeating paths.postgres_dir / ports.postgres completes cleanly.
            with patch.object(sm.secrets, 'token_hex', return_value=third_p), \
                    patch.object(sm, 'publish', real_pub):
                sm.cli(['--non-interactive', '-p', 'betabind', '--mode=storage-only'])
            self.assertEqual(t_state['alters'], 1)
            self.assertEqual(t_state['pw'], new_p)
            self.assertFalse((sec_t / sm.WAL).exists())
            self.assertIn(f':{new_p}@127.0.0.1:25433/mega2', (sec_t / 'mega2.env').read_text(encoding='utf-8'))

        # 2. Claude R27 P2-1: non-dry external-resume caller_passwords conflicts (pre-commit pending & committed other).
        nd_dep = self.root.parents[2] / 'r28-ext-nondry-cp'
        nd_sec = nd_dep / 'secrets' / 'betand'
        nd_sec.mkdir(parents=True, mode=0o700)
        nd_pend = 'ef' * 32
        sm.publish(nd_sec, {
            'mega2': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@pg.invalid:5432/mega2?sslmode=require'},
            'megaui-next': {'DATABASE_URL': 'postgres://mega2:old@pg.invalid:5432/megaui?sslmode=require'},
        })
        nd_targets = sm.rotation_targets(nd_sec, 'mega2', 'pg.invalid:5432')
        sm.atomic_write(nd_sec / sm.WAL, json.dumps({
            'role': 'mega2', 'external': 'pg.invalid:5432',
            'old_secret_ref': sorted(f'{n}:{k}' for n, k in nd_targets),
            'stage': 'pre-alter', 'tx_id': 'a1' * 16, 'pending_new_secret': nd_pend,
        }, sort_keys=True))
        nd_wal_bytes = (nd_sec / sm.WAL).read_bytes()

        class _CpBackend:
            def __init__(self, pw):
                self.pw = pw
                self.alters = 0
            def login(self, _role, candidate):
                return candidate == self.pw
            def alter(self, _sql, new_pw):
                self.alters += 1
                self.pw = new_pw

        be_pre = _CpBackend('old')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(nd_sec, 'mega2', be_pre, external='pg.invalid:5432',
                      regenerate=True, dry_run=False, caller_passwords=[nd_pend])
        self.assertEqual(be_pre.alters, 0)
        self.assertEqual((nd_sec / sm.WAL).read_bytes(), nd_wal_bytes)

        be_post = _CpBackend(nd_pend)
        before_nd_m2 = (nd_sec / 'mega2.env').read_bytes()
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(nd_sec, 'mega2', be_post, external='pg.invalid:5432',
                      regenerate=True, dry_run=False, caller_passwords=['other'])
        self.assertEqual(be_post.alters, 0)
        self.assertEqual((nd_sec / sm.WAL).read_bytes(), nd_wal_bytes)
        self.assertEqual((nd_sec / 'mega2.env').read_bytes(), before_nd_m2)

        # 3. Claude R27 P2-2: host-network PG published port edges (__UNPUBLISHED__, 0.0.0.0/localhost, mismatch IP, offline non-live).
        self.assertEqual(sm._model_host_pg_published_address({'services': {
            'postgres': {'ports': ['127.0.0.1:8080:8080']},
            'mega2': {'network_mode': 'host'},
        }}), '__UNPUBLISHED__')
        self.assertTrue(sm._host_endpoints_compatible('127.0.0.1:25433', '0.0.0.0:25433'))
        self.assertTrue(sm._host_endpoints_compatible('localhost:25433', '0.0.0.0:25433'))
        self.assertFalse(sm._host_endpoints_compatible('127.0.0.1:25433', '10.0.0.2:25433'))
        self.assertFalse(sm._host_endpoints_compatible('127.0.0.1:25433', '__UNPUBLISHED__'))
        self.assertFalse(sm._host_endpoints_compatible('127.0.0.1:15433', '::1:15433'))
        self.assertFalse(sm._host_endpoints_compatible('127.0.0.1:15433', '[::1]:15433'))
        self.assertFalse(sm._host_endpoints_compatible('::1:15433', '127.0.0.1:15433'))
        self.assertFalse(sm._host_endpoints_compatible('::1:15433', '0.0.0.0:15433'))
        self.assertTrue(sm._host_endpoints_compatible('::1:15433', '[::1]:15433'))
        self.assertFalse(sm._host_endpoints_compatible('[::1]:15433', '127.0.0.1:15433'))
        self.assertFalse(sm._host_endpoints_compatible('[::1]:15433', '0.0.0.0:15433'))
        self.assertTrue(sm._host_endpoints_compatible('[::1]:15433', '[::1]:15433'))
        self.assertTrue(sm._host_endpoints_compatible('[::1]:15433', '[::]:15433'))
        self.assertFalse(sm._host_endpoints_compatible('postgres:5432', '127.0.0.1:5432'))

        hp_edge_dep = self.root.parents[2] / 'r28-hp-edges'
        hp_edge_sec = hp_edge_dep / 'secrets' / 'betahpedge'
        hp_edge_sec.mkdir(parents=True, mode=0o700)
        hp_edge_env = sm.ensure_project_secrets(hp_edge_sec, mode='storage-only', explicit_secrets={sm.PG: 'old-edge'}, address='127.0.0.1:15433')
        hp_unpub_model = json.loads(json.dumps(stock_nv))
        hp_unpub_model['services']['postgres']['ports'] = [{'host_ip': '127.0.0.1', 'published': '8080', 'target': 8080}]
        sm.write_model(hp_edge_sec, hp_unpub_model, hp_edge_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
        hp_edge_tpl = self.root.parent / 'r28-hp-unpub.yml'
        hp_edge_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        # Offline non-live regenerate succeeds even when saved_published is __UNPUBLISHED__ (guard applies only to live rotation).
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_edge_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: json.dumps(hp_unpub_model if str(hp_edge_sec / 'deploy-local.compose.yml') in cmd else stock_nv) if cmd[-3:] == ['config', '--format', 'json'] else ''):
            sm.cli([
                '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'compose.file={hp_edge_tpl}',
                '--set', 'deployment.platform=linux', '--set', 'ports.postgres=15433',
            ])
        # With live PG bind, __UNPUBLISHED__ or non-loopback 10.0.0.2 published host refuses CREDENTIAL_CONFLICT before ALTER.
        hp_edge_bind = self.root.parent / 'r28-hp-edge-bind'
        (hp_edge_bind / '18' / 'docker').mkdir(parents=True)
        (hp_edge_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        hp_unpub_bind = json.loads(json.dumps(hp_unpub_model))
        hp_unpub_bind['services']['postgres']['volumes'] = [{'type': 'bind', 'source': str(hp_edge_bind), 'target': '/var/lib/postgresql'}]
        hp_omitted_bind = json.loads(json.dumps(hp_unpub_bind))
        del hp_omitted_bind['services']['postgres']['ports']
        hp_empty_ports_bind = json.loads(json.dumps(hp_unpub_bind))
        hp_empty_ports_bind['services']['postgres']['ports'] = []
        hp_nonloop_bind = json.loads(json.dumps(hp_unpub_bind))
        hp_nonloop_bind['services']['postgres']['ports'] = [{'host_ip': '10.0.0.2', 'published': '15433', 'target': 5432}]
        for bad_name, bad_saved in (
            ('unpub', hp_unpub_bind),
            ('nonloop', hp_nonloop_bind),
            ('omitted_ports', hp_omitted_bind),
            ('empty_ports', hp_empty_ports_bind),
        ):
            with self.subTest(hp_bad=bad_name):
                sm.write_model(hp_edge_sec, bad_saved, hp_edge_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
                before_bad_m2 = (hp_edge_sec / 'mega2.env').read_bytes()
                before_bad_pg = (hp_edge_sec / 'postgres.env').read_bytes()
                bad_alters = {'n': 0}

                def bad_hp_quiet(cmd, payload='', env=None, bs=bad_saved):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(bs if str(hp_edge_sec / 'deploy-local.compose.yml') in cmd else stock_nv)
                    if cmd[:3] == ['docker', 'exec', '-i'] and 'ALTER ROLE' in payload:
                        bad_alters['n'] += 1
                    return ''

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_edge_dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=bad_hp_quiet):
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli([
                            '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                            '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_edge_bind}',
                            '--set', f'compose.file={hp_edge_tpl}',
                            '--set', 'deployment.platform=linux', '--set', 'ports.postgres=15433',
                        ])
                    self.assertEqual(bad_alters['n'], 0)
                    self.assertFalse((hp_edge_sec / sm.WAL).exists())
                    self.assertEqual((hp_edge_sec / 'mega2.env').read_bytes(), before_bad_m2)
                    self.assertEqual((hp_edge_sec / 'postgres.env').read_bytes(), before_bad_pg)
                    if bad_name in ('omitted_ports', 'empty_ports'):
                        self.assertEqual(sm._model_host_pg_published_address(bad_saved), '__UNPUBLISHED__')
                        om_wal = json.dumps({
                            'role': 'mega2', 'external': None,
                            'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
                            'stage': 'pre-alter', 'tx_id': 'ab' * 16, 'pending_new_secret': 'cd' * 32,
                            'local_endpoint': '127.0.0.1:15433',
                        }, sort_keys=True)
                        sm.atomic_write(hp_edge_sec / sm.WAL, om_wal)
                        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                            sm.cli(['--non-interactive', '-p', 'betahpedge', '--mode=storage-only'])
                        self.assertEqual(bad_alters['n'], 0)
                        self.assertEqual((hp_edge_sec / sm.WAL).read_text(encoding='utf-8'), om_wal)
                        self.assertEqual((hp_edge_sec / 'mega2.env').read_bytes(), before_bad_m2)
                        self.assertEqual((hp_edge_sec / 'postgres.env').read_bytes(), before_bad_pg)
                        (hp_edge_sec / sm.WAL).unlink(missing_ok=True)
        # Positive control: 0.0.0.0 published host with 127.0.0.1 consumer rotates cleanly.
        hp_0000_bind = json.loads(json.dumps(hp_unpub_bind))
        hp_0000_bind['services']['postgres']['ports'] = [{'host_ip': '0.0.0.0', 'published': '15433', 'target': 5432}]
        sm.write_model(hp_edge_sec, hp_0000_bind, hp_edge_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
        edge_pw = sm.saved_values(hp_edge_sec)[sm.PG]
        edge_state = {'pw': edge_pw, 'alters': 0}
        edge_new = '55' * 32
        def hp_0000_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(hp_0000_bind if str(hp_edge_sec / 'deploy-local.compose.yml') in cmd else stock_nv)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-0000-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(hp_edge_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != edge_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    edge_state['alters'] += 1
                    edge_state['pw'] = edge_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_edge_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=edge_new), \
                patch.object(sm, 'quiet', side_effect=hp_0000_quiet):
            sm.cli([
                '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_edge_bind}',
                '--set', f'compose.file={hp_edge_tpl}',
                '--set', 'deployment.platform=linux', '--set', 'ports.postgres=15433',
            ])
        self.assertEqual(edge_state['alters'], 1)
        self.assertEqual(sm.saved_values(hp_edge_sec)[sm.PG], edge_new)

        # Codex R30 P1: UDP-only port mappings (dict & short string) must refuse CREDENTIAL_CONFLICT on initial rotation & WAL recovery,
        # while mixed UDP-before-TCP mappings match the compatible TCP publication on both initial rotation & WAL recovery.
        udp_only_cases = [
            ('udp_dict', [{'host_ip': '0.0.0.0', 'published': '15433', 'target': 5432, 'protocol': 'udp'}]),
            ('udp_str', ['0.0.0.0:15433:5432/udp']),
        ]
        for ulabel, uports in udp_only_cases:
            udp_bind = json.loads(json.dumps(hp_unpub_bind))
            udp_bind['services']['postgres']['ports'] = uports
            sm.write_model(hp_edge_sec, udp_bind, hp_edge_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
            cur_u_pw = sm.saved_values(hp_edge_sec)[sm.PG]
            u_alters = {'n': 0}
            def udp_quiet(cmd, payload='', env=None, _cfg=udp_bind):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(_cfg if str(hp_edge_sec / 'deploy-local.compose.yml') in cmd else stock_nv)
                if cmd[:2] == ['docker', 'ps']:
                    return 'pg-udp-1\n'
                if cmd[:2] == ['docker', 'inspect']:
                    if '{{json .Config.Env}}' in cmd:
                        return json.dumps([])
                    if '{{json .Mounts}}' in cmd:
                        return json.dumps([{'Type': 'bind', 'Source': str(hp_edge_bind), 'Destination': '/var/lib/postgresql'}])
                    if '{{.Config.Image}}' in cmd:
                        return 'postgres:18.7-alpine3.24'
                if cmd[:3] == ['docker', 'exec', '-i']:
                    if 'ALTER ROLE' in payload:
                        u_alters['n'] += 1
                    raise AssertionError(f'unexpected exec on {ulabel}: {payload[:60]}')
                raise AssertionError(cmd)
            before_u_m2 = (hp_edge_sec / 'mega2.env').read_bytes()
            before_u_pg = (hp_edge_sec / 'postgres.env').read_bytes()
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_edge_dep)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=udp_quiet):
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_edge_bind}',
                        '--set', f'compose.file={hp_edge_tpl}',
                    ])
                self.assertEqual(u_alters['n'], 0)
                self.assertFalse((hp_edge_sec / sm.WAL).exists())
                u_wal = json.dumps({'tx_id': f'wal-{ulabel}', 'role': 'mega2', 'external': None,
                                    'old_secret_ref': [], 'stage': 'pre-alter', 'pending_new_secret': '66' * 32,
                                    'pg_bind': str(hp_edge_bind), 'local_endpoint': '127.0.0.1:15433'})
                sm.atomic_write(hp_edge_sec / sm.WAL, u_wal)
                try:
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli(['--non-interactive', '-p', 'betahpedge', '--mode=storage-only'])
                    self.assertEqual(u_alters['n'], 0)
                    self.assertEqual((hp_edge_sec / sm.WAL).read_text(encoding='utf-8'), u_wal)
                    self.assertEqual((hp_edge_sec / 'mega2.env').read_bytes(), before_u_m2)
                    self.assertEqual((hp_edge_sec / 'postgres.env').read_bytes(), before_u_pg)
                finally:
                    (hp_edge_sec / sm.WAL).unlink(missing_ok=True)
                self.assertEqual(sm.saved_values(hp_edge_sec)[sm.PG], cur_u_pw)

        mixed_cases = [
            ('mixed_str', ['0.0.0.0:25433:5432/udp', '127.0.0.1:15433:5432/tcp']),
            ('mixed_dict', [
                {'host_ip': '0.0.0.0', 'published': '25433', 'target': 5432, 'protocol': 'udp'},
                {'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'},
            ]),
        ]
        orig_pub_r31 = sm.publish
        class CrashMixAfterAlter(RuntimeError):
            pass
        def crash_mix_pub(*a, **kw):
            raise CrashMixAfterAlter('mid')
        for idx, (mlabel, mports) in enumerate(mixed_cases):
            mix_bind = json.loads(json.dumps(hp_unpub_bind))
            mix_bind['services']['postgres']['ports'] = mports
            sm.write_model(hp_edge_sec, mix_bind, hp_edge_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
            cur_m_pw = sm.saved_values(hp_edge_sec)[sm.PG]
            mix_new_1 = (f'{idx + 7}' * 2) * 32
            mix_new_2 = (f'{idx + 8}' * 2) * 32
            mix_state = {'pw': cur_m_pw, 'alters': 0}
            def mix_quiet(cmd, payload='', env=None, _cfg=mix_bind, _st=mix_state, _n1=mix_new_1, _n2=mix_new_2):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(_cfg if str(hp_edge_sec / 'deploy-local.compose.yml') in cmd else stock_nv)
                if cmd[:2] == ['docker', 'ps']:
                    return 'pg-mix-1\n'
                if cmd[:2] == ['docker', 'inspect']:
                    if '{{json .Config.Env}}' in cmd:
                        return json.dumps([])
                    if '{{json .Mounts}}' in cmd:
                        return json.dumps([{'Type': 'bind', 'Source': str(hp_edge_bind), 'Destination': '/var/lib/postgresql'}])
                    if '{{json .NetworkSettings.Ports}}' in cmd:
                        return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                    if '{{.Config.Image}}' in cmd:
                        return 'postgres:18.7-alpine3.24'
                if cmd[:3] == ['docker', 'exec', '-i']:
                    pass_val = payload.splitlines()[0] if payload else ''
                    if pass_val != _st['pw']:
                        raise sm.Refusal('AUTH_REJECTED')
                    if 'SELECT current_user' in payload:
                        return 'mega2\n'
                    if 'pg_hba_file_rules' in payload:
                        return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                    if 'ALTER ROLE' in payload:
                        _st['alters'] += 1
                        _st['pw'] = _n1 if _st['alters'] == 1 else _n2
                        return 'ALTER ROLE\n'
                    return ''
                raise AssertionError(cmd)
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_edge_dep)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=mix_quiet):
                with patch.object(sm.secrets, 'token_hex', return_value=mix_new_1):
                    sm.cli([
                        '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_edge_bind}',
                        '--set', f'compose.file={hp_edge_tpl}',
                    ])
                self.assertEqual(mix_state['alters'], 1, mlabel)
                self.assertEqual(sm.saved_values(hp_edge_sec)[sm.PG], mix_new_1)
                with patch.object(sm.secrets, 'token_hex', return_value=mix_new_2), \
                        patch.object(sm, 'publish', side_effect=crash_mix_pub):
                    with self.assertRaises(CrashMixAfterAlter):
                        sm.cli([
                            '--non-interactive', '-p', 'betahpedge', '--mode=storage-only',
                            '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_edge_bind}',
                            '--set', f'compose.file={hp_edge_tpl}',
                        ])
                self.assertEqual(mix_state['alters'], 2, mlabel)
                self.assertTrue((hp_edge_sec / sm.WAL).exists())
                with patch.object(sm, 'publish', orig_pub_r31):
                    sm.cli(['--non-interactive', '-p', 'betahpedge', '--mode=storage-only'])
                self.assertEqual(mix_state['alters'], 2, mlabel)
                self.assertFalse((hp_edge_sec / sm.WAL).exists())
                self.assertEqual(sm.saved_values(hp_edge_sec)[sm.PG], mix_new_2)

        # Claude R30 P2-1 & P2-2: prior-mode mismatch (A1/A2) and prior template retained rustfs bind (B2/B3) refuse ROTATION_REQUIRED (dry & live),
        # while same-mode clean positive control (B) rotates cleanly.
        old_pg = sm.saved_values(self.root)[sm.PG]
        r31_bind_pg = self.root.parent / 'r31-cl-pg-bind'
        (r31_bind_pg / '18' / 'docker').mkdir(parents=True, exist_ok=True)
        (r31_bind_pg / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        r31_bind_rf = self.root.parent / 'r31-cl-rf-bind'
        r31_bind_rf.mkdir(parents=True, exist_ok=True)
        (r31_bind_rf / 'bucket-sentinel').write_text('data', encoding='utf-8')
        r31_so_tpl_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pg}@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        r31_mu_rf_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}]},
                'rustfs': {'volumes': [{'type': 'bind', 'source': str(r31_bind_rf), 'target': '/data'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pg}@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        # A1 & A2: megaui env files, no saved state/overlay/templates, --mode=storage-only --regenerate-secrets --set paths.postgres_dir=...
        a_dep = self.root.parents[2] / 'r31-claude-a1a2'
        a_sec = a_dep / 'secrets' / 'betacl'
        a_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(a_sec, mode='megaui', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        a_before = {p.name: p.read_bytes() for p in a_sec.iterdir() if p.name != 'install.lock'}
        a_alters = {'n': 0}
        def no_exec_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(r31_so_tpl_model)
            if cmd[:3] == ['docker', 'exec', '-i']:
                a_alters['n'] += 1
                raise AssertionError('must not exec')
            raise AssertionError(f'unexpected quiet: {cmd}')
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(a_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=no_exec_quiet):
            for dry_flag in (['--dry-run'], []):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betacl', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={r31_bind_pg}',
                        *dry_flag,
                    ])
                self.assertEqual(a_alters['n'], 0)
                self.assertEqual({p.name: p.read_bytes() for p in a_sec.iterdir() if p.name != 'install.lock'}, a_before)

        # B2 & B3: megaui env files + linux-megaui-compose.yml in deploy_dir with retained rustfs bind (dry & live -> ROTATION_REQUIRED).
        b_dep = self.root.parents[2] / 'r31-claude-b2b3'
        b_sec = b_dep / 'secrets' / 'betacl'
        b_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(b_sec, mode='megaui', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        b_before = {p.name: p.read_bytes() for p in b_sec.iterdir() if p.name != 'install.lock'}
        b_mu_tpl = b_dep / 'linux-megaui-compose.yml'
        b_mu_tpl.write_text('services:\n  postgres:\n    image: p\n', encoding='utf-8')
        b_so_tpl = b_dep / 'linux-storage-only-compose.yml'
        b_so_tpl.write_text('services:\n  postgres:\n    image: p\n', encoding='utf-8')
        def b_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                f_arg = cmd[cmd.index('-f') + 1]
                if os.path.abspath(f_arg) == os.path.abspath(str(b_mu_tpl)):
                    return json.dumps(r31_mu_rf_model)
                return json.dumps(r31_so_tpl_model)
            if cmd[:3] == ['docker', 'exec', '-i']:
                raise AssertionError('must not exec')
            raise AssertionError(cmd)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(b_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=b_quiet):
            for extra_args in (['--dry-run'], [], ['--set', f'paths.postgres_dir={r31_bind_pg}', '--dry-run'], ['--set', f'paths.postgres_dir={r31_bind_pg}']):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betacl', '--mode=storage-only',
                        '--set', 'deployment.platform=linux',
                        '--regenerate-secrets', *extra_args,
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in b_sec.iterdir() if p.name != 'install.lock'}, b_before)

        # Claude R31 P2-2: B2/B3 variant with ONLY linux-megaui-compose.yml (no linux-storage-only-compose.yml) + retained rustfs bind & paths.postgres_dir -> ROTATION_REQUIRED.
        b_so_tpl.unlink()
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(b_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=b_quiet):
            for extra_args in (
                ['--set', f'paths.postgres_dir={r31_bind_pg}', '--dry-run'],
                ['--set', f'paths.postgres_dir={r31_bind_pg}'],
            ):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betacl', '--mode=storage-only',
                        '--set', 'deployment.platform=linux',
                        '--regenerate-secrets', *extra_args,
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in b_sec.iterdir() if p.name != 'install.lock'}, b_before)

        # Claude R31 P2-3: storage-only -> megaui (no templates, no saved state, no paths.postgres_dir, dry & live -> ROTATION_REQUIRED, 0 writes, 0 exec).
        so_mu_dep = self.root.parents[2] / 'r32-claude-so-to-mu'
        so_mu_sec = so_mu_dep / 'secrets' / 'betacl'
        so_mu_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(so_mu_sec, mode='storage-only', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        so_mu_before = {p.name: p.read_bytes() for p in so_mu_sec.iterdir() if p.name != 'install.lock'}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(so_mu_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=no_exec_quiet):
            for dry_flag in (['--dry-run'], []):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betacl', '--mode=megaui',
                        '--set', 'deployment.platform=linux',
                        '--regenerate-secrets', *dry_flag,
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in so_mu_sec.iterdir() if p.name != 'install.lock'}, so_mu_before)

        # Codex R31 P1: ::1 published IPv6 host vs IPv4 127.0.0.1 consumer refuses CREDENTIAL_CONFLICT on initial rotation & WAL recovery,
        # and Claude R31 N1: two TCP publications (0.0.0.0:25433 + 127.0.0.1:15433) with 127.0.0.1:15433 consumer succeed cleanly.
        v6_dep = self.root.parents[2] / 'r32-v6-and-twotcp'
        v6_sec = v6_dep / 'secrets' / 'betav6'
        v6_sec.mkdir(parents=True, mode=0o700)
        v6_env = sm.ensure_project_secrets(v6_sec, mode='storage-only', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        v6_tpl = self.root.parent / 'r32-v6.yml'
        v6_tpl.write_text('services:\n  postgres:\n    image: p\n', encoding='utf-8')
        v6_bind = self.root.parent / 'r32-v6-bind'
        (v6_bind / '18' / 'docker').mkdir(parents=True, exist_ok=True)
        (v6_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        v6_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': [{'host_ip': '::1', 'published': '15433', 'target': 5432}],
                             'volumes': [{'type': 'bind', 'source': str(v6_bind), 'target': '/var/lib/postgresql'}]},
                'mega2': {'network_mode': 'host', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{old_pg}@127.0.0.1:15433/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        sm.write_model(v6_sec, v6_model, v6_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
        before_v6_m2 = (v6_sec / 'mega2.env').read_bytes()
        before_v6_pg = (v6_sec / 'postgres.env').read_bytes()
        v6_alters = {'n': 0}
        def v6_quiet(cmd, payload='', env=None, _cfg=v6_model):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(_cfg if str(v6_sec / 'deploy-local.compose.yml') in cmd else r31_so_tpl_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-v6-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(v6_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                v6_alters['n'] += 1
                raise AssertionError('must not exec on IPv6 mismatch')
            raise AssertionError(cmd)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(v6_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=v6_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'betav6', '--mode=storage-only',
                    '--regenerate-secrets', '--set', f'paths.postgres_dir={v6_bind}',
                    '--set', f'compose.file={v6_tpl}',
                ])
            v6_wal = json.dumps({'tx_id': 'wal-v6', 'role': 'mega2', 'external': None,
                                 'old_secret_ref': [], 'stage': 'pre-alter', 'pending_new_secret': 'ab' * 32,
                                 'pg_bind': str(v6_bind), 'local_endpoint': '127.0.0.1:15433'})
            sm.atomic_write(v6_sec / sm.WAL, v6_wal)
            try:
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli(['--non-interactive', '-p', 'betav6', '--mode=storage-only'])
                self.assertEqual((v6_sec / sm.WAL).read_text(encoding='utf-8'), v6_wal)
            finally:
                (v6_sec / sm.WAL).unlink(missing_ok=True)
            self.assertEqual(v6_alters['n'], 0)
            self.assertEqual((v6_sec / 'mega2.env').read_bytes(), before_v6_m2)
            self.assertEqual((v6_sec / 'postgres.env').read_bytes(), before_v6_pg)

        two_tcp_model = json.loads(json.dumps(v6_model))
        two_tcp_model['services']['postgres']['ports'] = ['0.0.0.0:25433:5432', '127.0.0.1:15433:5432']
        sm.write_model(v6_sec, two_tcp_model, v6_env, {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 15433}, check_project_label=False)
        two_new = 'cd' * 32
        two_state = {'pw': old_pg, 'alters': 0}
        def two_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(two_tcp_model if str(v6_sec / 'deploy-local.compose.yml') in cmd else r31_so_tpl_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-two-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(v6_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != two_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    two_state['alters'] += 1
                    two_state['pw'] = two_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(v6_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=two_new), \
                patch.object(sm, 'quiet', side_effect=two_quiet):
            sm.cli([
                '--non-interactive', '-p', 'betav6', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={v6_bind}',
                '--set', f'compose.file={v6_tpl}',
            ])
        self.assertEqual(two_state['alters'], 1)
        self.assertEqual(sm.saved_values(v6_sec)[sm.PG], two_new)

        # Positive control B: storage-only env files only (no megaui evidence) + retained pg bind rotates cleanly.
        pos_dep = self.root.parents[2] / 'r31-claude-pos-b'
        pos_sec = pos_dep / 'secrets' / 'betacl'
        pos_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(pos_sec, mode='storage-only', explicit_secrets={sm.PG: old_pg}, address='127.0.0.1:15433')
        pos_new = '99' * 32
        pos_state = {'pw': old_pg, 'alters': 0}
        def pos_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(r31_so_tpl_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-pos-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(r31_bind_pg), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != pos_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    pos_state['alters'] += 1
                    pos_state['pw'] = pos_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(pos_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=pos_new), \
                patch.object(sm, 'quiet', side_effect=pos_quiet):
            sm.cli([
                '--non-interactive', '-p', 'betacl', '--mode=storage-only',
                '--set', 'deployment.platform=linux',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={r31_bind_pg}',
            ])
        self.assertEqual(pos_state['alters'], 1)
        self.assertEqual(sm.saved_values(pos_sec)[sm.PG], pos_new)

    def test_dl84_r33_live_container_port_verification(self):
        dep = self.root.parents[2] / 'r33-live-port'
        sec = dep / 'secrets' / 'betaports'
        sec.mkdir(parents=True, mode=0o700)
        bind_p = dep / 'pg-bind'
        (bind_p / '18' / 'docker').mkdir(parents=True)
        (bind_p / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        old_pw = 'aa' * 32
        new_pw = 'bb' * 32
        sm.ensure_project_secrets(sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='127.0.0.1:25433')
        saved_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '25433', 'target': 5432}],
                    'volumes': [{'type': 'bind', 'source': str(bind_p), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'network_mode': 'host', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:x@127.0.0.1:25433/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        sm.write_model(sec, saved_model, sm.ensure_project_secrets(sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='127.0.0.1:25433'),
                       {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 25433}, check_project_label=False)

        before_m2 = (sec / 'mega2.env').read_bytes()
        before_pg = (sec / 'postgres.env').read_bytes()
        live_ports = {'val': {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]}, 'alters': 0, 'pw': old_pw, 'queried_ports': False}

        def port_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(saved_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-live-port-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_p), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    live_ports['queried_ports'] = True
                    return json.dumps(live_ports['val'])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != live_ports['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    live_ports['alters'] += 1
                    live_ports['pw'] = new_pw
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=new_pw), \
                patch.object(sm, 'quiet', side_effect=port_quiet):
            # 1 & 2: Live port mismatch and absent 5432/tcp publication refuse CREDENTIAL_CONFLICT with 0 ALTERs and no WAL.
            for bad_ports in (
                {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]},
                {},
                {'5432/tcp': None},
            ):
                live_ports['val'] = bad_ports
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betaports', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_p}',
                        '--set', 'deployment.platform=linux', '--set', 'ports.postgres=25433',
                    ])
                self.assertEqual(live_ports['alters'], 0)
                self.assertFalse((sec / sm.WAL).exists())
                self.assertEqual((sec / 'mega2.env').read_bytes(), before_m2)
                self.assertEqual((sec / 'postgres.env').read_bytes(), before_pg)

            # 3: Crash after ALTER with matching port (127.0.0.1:25433), then live port changes to 15433 -> recovery refuses CREDENTIAL_CONFLICT, preserves WAL & .env.
            live_ports['val'] = {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]}
            with patch.object(sm, 'publish', side_effect=RuntimeError('crash after alter')):
                with self.assertRaisesRegex(RuntimeError, 'crash after alter'):
                    sm.cli([
                        '--non-interactive', '-p', 'betaports', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_p}',
                        '--set', 'deployment.platform=linux', '--set', 'ports.postgres=25433',
                    ])
            self.assertEqual(live_ports['alters'], 1)
            wal_bytes = (sec / sm.WAL).read_bytes()
            live_ports['val'] = {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]}
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli(['--non-interactive', '-p', 'betaports', '--mode=storage-only'])
            self.assertEqual(live_ports['alters'], 1)
            self.assertEqual((sec / sm.WAL).read_bytes(), wal_bytes)
            self.assertEqual((sec / 'mega2.env').read_bytes(), before_m2)
            self.assertEqual((sec / 'postgres.env').read_bytes(), before_pg)

            # 4a: Compatible wildcard live binding (0.0.0.0:25433 matching 127.0.0.1:25433) resumes and completes cleanly.
            live_ports['val'] = {'5432/tcp': [{'HostIp': '0.0.0.0', 'HostPort': 25433}]}
            sm.cli(['--non-interactive', '-p', 'betaports', '--mode=storage-only'])
            self.assertFalse((sec / sm.WAL).exists())
            self.assertEqual(sm.saved_values(sec)[sm.PG], new_pw)

        # 4b: Bridge-network client (postgres:5432) succeeds without querying NetworkSettings.Ports.
        br_dep = self.root.parents[2] / 'r33-bridge-port'
        br_sec = br_dep / 'secrets' / 'betabr'
        br_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(br_sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='postgres:5432')
        br_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(bind_p), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:x@postgres:5432/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        sm.write_model(br_sec, br_model, sm.ensure_project_secrets(br_sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='postgres:5432'),
                       {'deployment.mode': 'storage-only', 'deployment.platform': 'macos'}, check_project_label=False)
        br_state = {'pw': old_pw, 'alters': 0}
        br_new = 'cc' * 32

        def br_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(br_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-br-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    raise AssertionError('bridge-network client must not query NetworkSettings.Ports')
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_p), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != br_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                if 'ALTER ROLE' in payload:
                    br_state['alters'] += 1
                    br_state['pw'] = br_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(br_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=br_new), \
                patch.object(sm, 'quiet', side_effect=br_quiet):
            sm.cli([
                '--non-interactive', '-p', 'betabr', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_p}',
                '--set', 'deployment.platform=macos',
            ])
        self.assertEqual(br_state['alters'], 1)
        self.assertEqual(sm.saved_values(br_sec)[sm.PG], br_new)

        # Codex R33 P1: explicit -p <port> on every local_pg psql invocation (bridge postgres:5544 vs 5432 default listener, fresh + WAL recovery).
        p5544_dep = self.root.parents[2] / 'r34-bridge-5544'
        p5544_sec = p5544_dep / 'secrets' / 'beta5544'
        p5544_sec.mkdir(parents=True, mode=0o700)
        p5544_bind = p5544_dep / 'pg-bind'
        (p5544_bind / '18' / 'docker').mkdir(parents=True)
        (p5544_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        p5544_old = '11' * 32
        p5544_new = '22' * 32
        sm.ensure_project_secrets(p5544_sec, mode='megaui', explicit_secrets={sm.PG: p5544_old}, address='postgres:5544')
        p5544_tpl = p5544_dep / 'custom-5544.yml'
        p5544_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        p5544_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(p5544_bind), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:{p5544_old}@postgres:5544/mega2'}},
            },
            'volumes': {'pg': {}},
        }
        exec_cmds = []
        p5544_state = {'pw_5432': p5544_old, 'pw_5544': p5544_old, 'alters_5432': 0, 'alters_5544': 0, 'listen_5544': False}

        def p5544_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(p5544_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-5544-cid\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(p5544_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    raise AssertionError('bridge consumer must not query NetworkSettings.Ports')
                raise AssertionError(cmd)
            if cmd[:3] == ['docker', 'exec', '-i']:
                shell_cmd = cmd[6]
                exec_cmds.append(shell_cmd)
                # Default listener at 5432 only answers if no explicit -p or -p 5432 is passed; 5544 is unavailable when listen_5544=False.
                m_port = sm.re.search(r'-p\s+(\d+)', shell_cmd)
                target_port = int(m_port.group(1)) if m_port else 5432
                if target_port == 5544:
                    if not p5544_state['listen_5544']:
                        raise sm.Refusal('PROBE_FAILED')
                    pw_key, alt_key = 'pw_5544', 'alters_5544'
                elif target_port == 5432:
                    pw_key, alt_key = 'pw_5432', 'alters_5432'
                else:
                    raise sm.Refusal('PROBE_FAILED')
                pass_val, sql_body = payload.split('\n', 1)
                if pass_val != p5544_state[pw_key]:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in sql_body:
                    return 'mega2\n'
                if 'ALTER ROLE' in sql_body:
                    p5544_state[alt_key] += 1
                    p5544_state[pw_key] = p5544_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        before_5544 = {p.name: p.read_bytes() for p in p5544_sec.iterdir()}
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(p5544_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=p5544_new), \
                patch.object(sm, 'quiet', side_effect=p5544_quiet):
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.cli([
                    '--non-interactive', '-p', 'beta5544', '--mode=megaui',
                    '--regenerate-secrets', '--set', f'compose.file={p5544_tpl}',
                ])
            self.assertEqual(p5544_state['alters_5432'], 0)
            self.assertEqual(p5544_state['alters_5544'], 0)
            self.assertTrue(exec_cmds and all('-p 5544 ' in c for c in exec_cmds))
            self.assertFalse((p5544_sec / sm.WAL).exists())
            self.assertEqual({p.name: p.read_bytes() for p in p5544_sec.iterdir() if p.name != 'install.lock'}, before_5544)

            # WAL recovery with local_endpoint=postgres:5544 also passes -p 5544 and refuses before clearing WAL when 5544 is down.
            targets_5544 = sm.rotation_targets(p5544_sec, 'mega2', None, mode='megaui')
            wal_5544 = json.dumps({
                'role': 'mega2', 'external': None,
                'old_secret_ref': sorted(f'{n}:{k}' for n, k in targets_5544),
                'stage': 'pre-alter', 'tx_id': 'c3' * 16, 'pending_new_secret': p5544_new,
                'local_endpoint': 'postgres:5544',
            }, sort_keys=True)
            sm.atomic_write(p5544_sec / sm.WAL, wal_5544)
            exec_cmds.clear()
            with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                sm.cli(['--non-interactive', '-p', 'beta5544', '--mode=megaui', '--set', f'compose.file={p5544_tpl}'])
            self.assertTrue(exec_cmds and all('-p 5544 ' in c for c in exec_cmds))
            self.assertEqual(p5544_state['alters_5432'], 0)
            self.assertEqual((p5544_sec / sm.WAL).read_text(encoding='utf-8'), wal_5544)

            # When 5544 listener IS available, recovery alters on 5544, verifies, publishes, and clears WAL.
            p5544_state['listen_5544'] = True
            exec_cmds.clear()
            sm.cli(['--non-interactive', '-p', 'beta5544', '--mode=megaui', '--set', f'compose.file={p5544_tpl}'])
            self.assertTrue(exec_cmds and all('-p 5544 ' in c for c in exec_cmds))
            self.assertEqual(p5544_state['alters_5432'], 0)
            self.assertEqual(p5544_state['alters_5544'], 1)
            self.assertFalse((p5544_sec / sm.WAL).exists())
            self.assertEqual(sm.saved_values(p5544_sec)[sm.PG], p5544_new)

        # Host-published endpoint passes verified internal target port (-p 5432) explicitly on docker exec,
        # and _verify_container_pg_endpoint rejects Ports: null and UDP-only Ports.
        with patch.object(sm, 'quiet', return_value='null'):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._verify_container_pg_endpoint('cid-null', '127.0.0.1:15433')
        with patch.object(sm, 'quiet', return_value=json.dumps({'5432/udp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._verify_container_pg_endpoint('cid-udp', '127.0.0.1:15433')

        # Claude R33 P2-3: [::1]:15433 consumer CLI case refuses 127.0.0.1/0.0.0.0 publications and succeeds on [::1]:15433.
        v6c_dep = self.root.parents[2] / 'r34-v6-consumer'
        v6c_sec = v6c_dep / 'secrets' / 'betav6c'
        v6c_sec.mkdir(parents=True, mode=0o700)
        v6c_old = '33' * 32
        v6c_new = '44' * 32
        sm.ensure_project_secrets(v6c_sec, mode='storage-only', explicit_secrets={sm.PG: v6c_old})
        sm.atomic_write(v6c_sec / 'mega2.env', f'MEGA_DATABASE__DB_URL=postgres://mega2:{v6c_old}@[::1]:15433/mega2\n')
        v6c_bind = v6c_dep / 'pg-bind'
        (v6c_bind / '18' / 'docker').mkdir(parents=True)
        (v6c_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        v6c_tpl = v6c_dep / 'v6c.yml'
        v6c_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        v6c_state = {'pub_ip': '127.0.0.1', 'alters': 0, 'pw': v6c_old, 'exec_cmds': []}

        def v6c_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps({
                    'services': {
                        'postgres': {
                            'image': 'postgres:18.7-alpine3.24',
                            'ports': [{'host_ip': v6c_state['pub_ip'], 'published': '15433', 'target': 5432}],
                            'volumes': [{'type': 'bind', 'source': str(v6c_bind), 'target': '/var/lib/postgresql'}],
                        },
                        'mega2': {'network_mode': 'host', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:x@[::1]:15433/mega2'}},
                    },
                    'volumes': {'pg': {}},
                })
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-v6c-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(v6c_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5432/tcp': [{'HostIp': v6c_state['pub_ip'], 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                v6c_state['exec_cmds'].append(cmd[6])
                pass_val = payload.splitlines()[0] if payload else ''
                if pass_val != v6c_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'ALTER ROLE' in payload:
                    v6c_state['alters'] += 1
                    v6c_state['pw'] = v6c_new
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(v6c_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=v6c_new), \
                patch.object(sm, 'quiet', side_effect=v6c_quiet):
            for bad_ip in ('127.0.0.1', '0.0.0.0'):
                v6c_state['pub_ip'] = bad_ip
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betav6c', '--mode=storage-only',
                        '--regenerate-secrets', '--set', f'paths.postgres_dir={v6c_bind}',
                        '--set', f'compose.file={v6c_tpl}',
                    ])
                self.assertEqual(v6c_state['alters'], 0)
            v6c_state['pub_ip'] = '::1'
            sm.cli([
                '--non-interactive', '-p', 'betav6c', '--mode=storage-only',
                '--regenerate-secrets', '--set', f'paths.postgres_dir={v6c_bind}',
                '--set', f'compose.file={v6c_tpl}',
            ])
            self.assertEqual(v6c_state['alters'], 1)
            self.assertTrue(v6c_state['exec_cmds'] and all('-p 5432 ' in c for c in v6c_state['exec_cmds']))
            self.assertEqual(sm.saved_values(v6c_sec)[sm.PG], v6c_new)

        # Claude R33 P2-1 & P2-2:
        # 1) Same-mode no-template dry-run refuses ROTATION_REQUIRED when containers or volumes are retained.
        # 2) Legacy flat-file (no .env) storage-only -> megaui refuses ROTATION_REQUIRED in dry and real, with and without containers, 0 writes, 0 exec.
        nt_dep = self.root.parents[2] / 'r34-notpl-retained'
        nt_sec = nt_dep / 'secrets' / 'betant'
        nt_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(nt_sec, mode='storage-only', explicit_secrets={sm.PG: 'old-nt'})
        nt_before = {p.name: p.read_bytes() for p in nt_sec.iterdir()}

        empty_cfg_json = json.dumps({'services': {'postgres': {'image': 'postgres:18'}, 'mega2': {'image': 'mega2:1'}}})

        def nt_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return empty_cfg_json
            if cmd[:3] == ['docker', 'ps', '-aq']:
                return 'pg-nt-1\n'
            if cmd[:2] == ['docker', 'exec']:
                raise AssertionError('must not exec')
            return ''

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(nt_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=nt_quiet):
            for dry_flag in (['--dry-run'], []):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betant', '--mode=storage-only',
                        '--set', 'deployment.platform=linux',
                        '--regenerate-secrets', *dry_flag,
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in nt_sec.iterdir() if p.name != 'install.lock'}, nt_before)

        lf_dep = self.root.parents[2] / 'r34-legacy-flat'
        lf_sec = lf_dep / 'secrets' / 'betalf'
        lf_sec.mkdir(parents=True, mode=0o700)
        for fn, val in (('rustfs-secret', 'old-s3'), ('rustfs-access', 'old-ak'), ('postgres-password', 'old-pg')):
            sm.atomic_write(lf_sec / fn, val + '\n')
        lf_before = {p.name: p.read_bytes() for p in lf_sec.iterdir()}
        for has_ctrs in (True, False):
            def lf_quiet(cmd, payload='', env=None, _ctrs=has_ctrs):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return empty_cfg_json
                if cmd[:3] == ['docker', 'ps', '-aq']:
                    return 'pg-lf-1\n' if _ctrs else ''
                if cmd[:2] == ['docker', 'exec']:
                    raise AssertionError('must not exec on legacy flat-file cross-mode refusal')
                return ''
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(lf_dep)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=lf_quiet):
                for dry_flag in (['--dry-run'], []):
                    with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                        sm.cli([
                            '--non-interactive', '-p', 'betalf', '--mode=megaui',
                            '--set', 'deployment.platform=linux',
                            '--regenerate-secrets', *dry_flag,
                        ])
                    self.assertEqual({p.name: p.read_bytes() for p in lf_sec.iterdir() if p.name != 'install.lock'}, lf_before)

        # Claude R34 P2-1: host-published target-port fixture (127.0.0.1:15433 -> 5544/tcp) passes -p 5544 on every docker exec (fresh + WAL recovery).
        hp_dep = self.root.parents[2] / 'r35-hostpub-5544'
        hp_sec = hp_dep / 'secrets' / 'betahp5544'
        hp_sec.mkdir(parents=True, mode=0o700)
        hp_old = '55' * 32
        hp_new = '66' * 32
        sm.ensure_project_secrets(hp_sec, mode='storage-only', explicit_secrets={sm.PG: hp_old})
        sm.atomic_write(hp_sec / 'mega2.env', f'MEGA_DATABASE__DB_URL=postgres://mega2:{hp_old}@127.0.0.1:15433/mega2\n')
        hp_bind = hp_dep / 'pg-bind'
        (hp_bind / '18' / 'docker').mkdir(parents=True)
        (hp_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        hp_tpl = hp_dep / 'hp5544.yml'
        hp_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        hp_state = {'alters': 0, 'pw': hp_old, 'exec_cmds': [], 'crash_once': True}

        def hp_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps({
                    'services': {
                        'postgres': {
                            'image': 'postgres:18.7-alpine3.24',
                            'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5544}],
                            'volumes': [{'type': 'bind', 'source': str(hp_bind), 'target': '/var/lib/postgresql'}],
                        },
                        'mega2': {'network_mode': 'host', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:x@127.0.0.1:15433/mega2'}},
                    },
                    'volumes': {'pg': {}},
                })
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-hp5544-1\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(hp_bind), 'Destination': '/var/lib/postgresql'}])
                if '{{json .NetworkSettings.Ports}}' in cmd:
                    return json.dumps({'5544/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '15433'}]})
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                hp_state['exec_cmds'].append(cmd[6])
                pass_val, sql_body = payload.split('\n', 1)
                if pass_val != hp_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'SELECT current_user' in sql_body:
                    return 'mega2\n'
                if 'ALTER ROLE' in sql_body:
                    hp_state['alters'] += 1
                    hp_state['pw'] = hp_new
                    if hp_state['crash_once']:
                        hp_state['crash_once'] = False
                        raise InterruptedError('crash after ALTER')
                    return 'ALTER ROLE\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(hp_dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm.secrets, 'token_hex', return_value=hp_new), \
                patch.object(sm, 'quiet', side_effect=hp_quiet):
            with self.assertRaises(InterruptedError):
                sm.cli([
                    '--non-interactive', '-p', 'betahp5544', '--mode=storage-only',
                    '--regenerate-secrets', '--set', f'paths.postgres_dir={hp_bind}',
                    '--set', f'compose.file={hp_tpl}',
                ])
            self.assertTrue((hp_sec / sm.WAL).exists())
            self.assertTrue(hp_state['exec_cmds'] and all('-p 5544 ' in c for c in hp_state['exec_cmds']))
            hp_state['exec_cmds'].clear()
            sm.cli([
                '--non-interactive', '-p', 'betahp5544', '--mode=storage-only',
                '--set', f'paths.postgres_dir={hp_bind}',
                '--set', f'compose.file={hp_tpl}',
            ])
            self.assertTrue(hp_state['exec_cmds'] and all('-p 5544 ' in c for c in hp_state['exec_cmds']))
            self.assertEqual(hp_state['alters'], 1)
            self.assertFalse((hp_sec / sm.WAL).exists())
            self.assertEqual(sm.saved_values(hp_sec)[sm.PG], hp_new)

        # Claude R34 P2-2: no-template dry-run early return:
        # (a) docker ps -aq -> '' and inspect_volumes -> True raises ROTATION_REQUIRED;
        # (b) Docker unreachable (PROBE_FAILED) lets dry-run return cleanly with secrets/ unchanged.
        ntv_dep = self.root.parents[2] / 'r35-notpl-vols'
        ntv_sec = ntv_dep / 'secrets' / 'betantv'
        ntv_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(ntv_sec, mode='storage-only', explicit_secrets={sm.PG: 'old-ntv'})
        ntv_before = {p.name: p.read_bytes() for p in ntv_sec.iterdir()}

        def ntv_vol_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return empty_cfg_json
            if cmd[:3] == ['docker', 'ps', '-aq']:
                return ''
            if cmd[:3] == ['docker', 'volume', 'ls']:
                if '--format' in cmd:
                    return 'betantv_mega2-postgres\n'
                return ''
            if cmd[:2] == ['docker', 'exec']:
                raise AssertionError('must not exec')
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ntv_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=ntv_vol_quiet):
            for dry_flag in (['--dry-run'], []):
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'betantv', '--mode=storage-only',
                        '--set', 'deployment.platform=linux',
                        '--regenerate-secrets', *dry_flag,
                    ])
                self.assertEqual({p.name: p.read_bytes() for p in ntv_sec.iterdir() if p.name != 'install.lock'}, ntv_before)

        probe_calls = []

        def probe_fail_quiet(cmd, payload='', env=None):
            probe_calls.append(cmd[:3])
            raise sm.Refusal('PROBE_FAILED')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ntv_dep)}, clear=False), \
                patch.object(sm, 'quiet', side_effect=probe_fail_quiet), \
                contextlib.redirect_stdout(io.StringIO()):
            sm.cli([
                '--non-interactive', '-p', 'betantv', '--mode=storage-only',
                '--set', 'deployment.platform=linux',
                '--regenerate-secrets', '--dry-run',
            ])
            self.assertIn(['docker', 'ps', '-aq'], probe_calls)
            self.assertIn(['docker', 'volume', 'ls'], probe_calls)
            self.assertEqual({p.name: p.read_bytes() for p in ntv_sec.iterdir() if p.name != 'install.lock'}, ntv_before)

        # Claude R34 P2-3: :0 and :99999 DSNs raise INVALID_PG_ADDRESS (not raw ValueError) before any probe.
        for bad_port in ('0', '99999'):
            bad_root = self.root.parent / f'bad-port-{bad_port}'
            bad_root.mkdir(mode=0o700)
            sm.ensure_project_secrets(bad_root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
            sm.atomic_write(bad_root / 'mega2.env', f'MEGA_DATABASE__DB_URL=postgres://mega2:old@postgres:{bad_port}/mega2\n')
            with patch.object(sm, 'local_pg', side_effect=AssertionError('must fail before local_pg')), \
                    patch.object(sm, 'quiet', side_effect=AssertionError('must fail before docker probe')):
                with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.rotation_targets(bad_root, 'mega2', None)
                with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.rotate(bad_root, 'mega2', self.pg, regenerate=True)

    def test_dl84_encoded_local_role_reuse(self):
        path = self.root / 'mega2.env'
        original = path.read_text()
        changed = original.replace('://mega2:old@', '://mega%32:old@')
        self.assertNotEqual(original, changed)
        sm.atomic_write(path, changed)
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.pg.crash = False
        sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.pg.events.count('alter'), 1)
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)

        # Non-matching encoded role is rejected consistently in both saved_values and rotate.
        mismatch_root = self.root.parent / 'encoded-role-mismatch'
        mismatch_root.mkdir(mode=0o700)
        sm.ensure_project_secrets(mismatch_root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        mismatch_path = mismatch_root / 'mega2.env'
        mismatch_text = mismatch_path.read_text().replace('://mega2:old@', '://other%32:old@')
        sm.atomic_write(mismatch_path, mismatch_text)
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.saved_values(mismatch_root)
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.rotate(mismatch_root, 'mega2', self.pg, regenerate=True)

    def test_dl84_alternate_loopback_external_targets_rejected_when_postgres_env_exists(self):
        # Codex R36 P1-1: 127.0.0.2, 0:0:0:0:0:0:0:1, ::ffff:127.0.0.1 (with/without brackets)
        # are normalized as local loopback and rejected with CREDENTIAL_CONFLICT when postgres.env exists.
        loopback_cases = (
            ('v4_127_0_0_2', '127.0.0.2:15433', '127.0.0.2:15433'),
            ('v6_expanded', '[0:0:0:0:0:0:0:1]:15433', '0:0:0:0:0:0:0:1:15433'),
            ('v6_v4_mapped', '[::ffff:127.0.0.1]:15433', '::ffff:127.0.0.1:15433'),
        )
        for label, uri_ep, raw_ep in loopback_cases:
            with self.subTest(loopback=label):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:15433')
                biz_dsn = root.parent / f'{label}-biz.dsn'
                admin_dsn = root.parent / f'{label}-admin.dsn'
                sm.atomic_write(biz_dsn, f'postgres://mega2:old@{uri_ep}/mega2\n')
                sm.atomic_write(admin_dsn, f'postgres://pgadmin:adminpw@{uri_ep}/postgres\n')
                before_envs = {p.name: p.read_bytes() for p in root.glob('*.env')}
                wal = root / sm.WAL

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')) as q_mock, \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=storage-only',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={biz_dsn}',
                        '--secret-file', f'database.external_admin_url={admin_dsn}',
                    ])
                q_mock.assert_not_called()
                self.assertFalse(wal.exists())
                self.assertEqual({p.name: p.read_bytes() for p in root.glob('*.env')}, before_envs)

                sm.atomic_write(wal, json.dumps({
                    'role': 'mega2',
                    'external': raw_ep,
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
                    'stage': 'pre-alter',
                    'tx_id': '09' * 16,
                    'pending_new_secret': 'ab' * 32,
                }, sort_keys=True))
                wal_before = wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not run docker/psql')) as q_mock, \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=storage-only',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={biz_dsn}',
                        '--secret-file', f'database.external_admin_url={admin_dsn}',
                    ])
                q_mock.assert_not_called()
                self.assertEqual(wal.read_bytes(), wal_before)

                backend = Backend(root)
                for rotate_ep in (raw_ep, uri_ep):
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.rotate(root, 'mega2', backend, external=rotate_ep, regenerate=True, mode='storage-only')
                self.assertEqual(backend.events, [])
                self.assertEqual(wal.read_bytes(), wal_before)

    def test_dl84_query_user_override_rejected_in_both_directions(self):
        # Codex R36 P1-2: reject libpq query user= overrides both when authority matches role (user=reader)
        # and when authority differs (other@...?user=mega2), on fresh, pending WAL, and caller DSNs.
        cases = (
            ('auth_match_query_override', 'mega2', 'sslmode=require&user=reader'),
            ('auth_mismatch_query_targets_role', 'other', 'sslmode=require&user=mega2'),
        )
        for label, auth_user, bad_query in cases:
            with self.subTest(case=label):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
                sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (root / 'postgres.env').unlink()
                sm.atomic_write(
                    root / 'mega2.env',
                    'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n',
                )
                sm.atomic_write(
                    root / 'website-db-init.env',
                    f'DATABASE_ADMIN_URL=postgres://{auth_user}:old@pg.invalid/postgres?{bad_query}\n',
                )
                biz_dsn = root.parent / 'biz-user-q.dsn'
                sm.atomic_write(biz_dsn, 'postgres://mega2:old@pg.invalid/db?sslmode=require\n')
                before_sec = (root / 'website-db-init.env').read_bytes()
                wal = root / sm.WAL

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={biz_dsn}',
                    ])
                q_mock.assert_not_called()
                self.assertFalse(wal.exists())
                self.assertEqual((root / 'website-db-init.env').read_bytes(), before_sec)

                sm.atomic_write(wal, json.dumps({
                    'role': 'mega2',
                    'external': 'pg.invalid:5432',
                    'old_secret_ref': sorted(['mega2.env:MEGA_DATABASE__DB_URL', 'website-db-init.env:DATABASE_ADMIN_URL']),
                    'stage': 'pre-alter',
                    'tx_id': '0a' * 16,
                    'pending_new_secret': 'cd' * 32,
                }, sort_keys=True))
                wal_before = wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                        patch.object(sm, 'publish', side_effect=AssertionError('must not publish')), \
                        self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(root.parents[1]),
                    ])
                q_mock.assert_not_called()
                self.assertEqual(wal.read_bytes(), wal_before)
                self.assertEqual((root / 'website-db-init.env').read_bytes(), before_sec)

        # Caller-supplied DSN with query user= is also rejected before any probe.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = sm.project_dir(Path(temp.name) / 'custom', 'beta')
        sm.ensure_project_secrets(root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
        (root / 'postgres.env').unlink()
        sm.atomic_write(root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        bad_caller = root.parent / 'caller-user-q.dsn'
        sm.atomic_write(bad_caller, 'postgres://mega2:old@pg.invalid/db?sslmode=require&user=reader\n')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=AssertionError('must not touch psql')) as q_mock, \
                self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=storage-only',
                '--deploy-dir', str(root.parents[1]),
                '--secret-file', f'database.external_mega2_url={bad_caller}',
            ])
        q_mock.assert_not_called()

        # Claude P2-2: inline gateway.json consumer rows with query ?user=mega2 or mapped ::ffff: IPv6
        # must refuse CREDENTIAL_CONFLICT on both fresh run and WAL resume with zero ALTERs.
        for gw_label, gw_dsn in (
            ('gw_query_user', 'postgres://reader:old@192.0.2.10:5432/db?user=mega2'),
            ('gw_mapped_ipv6', 'postgres://mega2:old@[::ffff:192.0.2.10]:5432/db'),
        ):
            with self.subTest(inline_gateway=gw_label):
                gw_tmp = tempfile.TemporaryDirectory()
                self.addCleanup(gw_tmp.cleanup)
                gw_root = sm.project_dir(Path(gw_tmp.name) / 'gwdep', 'beta')
                sm.ensure_project_secrets(gw_root, mode='megaui', explicit_secrets={sm.PG: 'old'})
                (gw_root / 'postgres.env').unlink()
                sm.atomic_write(
                    gw_root / 'mega2.env',
                    'MEGA_DATABASE__DB_URL=postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n',
                )
                sm.atomic_write(
                    gw_root / 'gateway.json',
                    json.dumps({'services': {'megaui-collab': {'environment': {'DATABASE_URL': gw_dsn}}}}),
                )
                gw_biz = gw_root.parent / 'gw-biz.dsn'
                sm.atomic_write(gw_biz, 'postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n')
                gw_wal = gw_root / sm.WAL
                before_gw = gw_root / 'gateway.json'
                before_gw_bytes = before_gw.read_bytes()
                before_env_bytes = (gw_root / 'mega2.env').read_bytes()

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke psql/ALTER on fresh inline gateway')) as q_gw, \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(gw_root.parents[1]),
                        '--secret-file', f'database.external_mega2_url={gw_biz}',
                    ])
                q_gw.assert_not_called()
                self.assertFalse(gw_wal.exists())
                self.assertEqual(before_gw.read_bytes(), before_gw_bytes)
                self.assertEqual((gw_root / 'mega2.env').read_bytes(), before_env_bytes)

                sm.atomic_write(gw_wal, json.dumps({
                    'role': 'mega2',
                    'external': '192.0.2.10:5432',
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL'],
                    'stage': 'pre-alter',
                    'tx_id': '0b' * 16,
                    'pending_new_secret': 'ef' * 32,
                }, sort_keys=True))
                gw_wal_bytes = gw_wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=AssertionError('must not invoke psql/ALTER on resume inline gateway')) as q_gw, \
                        patch.object(sm, 'publish', side_effect=AssertionError('must not publish')), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(gw_root.parents[1]),
                    ])
                q_gw.assert_not_called()
                self.assertEqual(gw_wal.read_bytes(), gw_wal_bytes)
                self.assertEqual(before_gw.read_bytes(), before_gw_bytes)
                self.assertEqual((gw_root / 'mega2.env').read_bytes(), before_env_bytes)

    def test_dl84_endpoint_matches_ipv4_and_mapped_ipv6(self):
        # Codex P2: _endpoint_matches must handle distinct IPv4 literals without AttributeError
        # on IPv4Address.ipv4_mapped and treat IPv4-mapped IPv6 literals equivalently in both orders.
        self.assertFalse(sm._endpoint_matches('192.0.2.11:5432', '192.0.2.10:5432'))
        self.assertFalse(sm._endpoint_matches('192.0.2.10:5432', '192.0.2.11:5432'))
        self.assertTrue(sm._endpoint_matches('192.0.2.10:5432', '192.0.2.10:5432'))
        self.assertTrue(sm._endpoint_matches('[::ffff:192.0.2.10]:5432', '192.0.2.10:5432'))
        self.assertTrue(sm._endpoint_matches('192.0.2.10:5432', '[::ffff:192.0.2.10]:5432'))
        self.assertFalse(sm._endpoint_matches('[::ffff:192.0.2.10]:5432', '192.0.2.11:5432'))
        self.assertFalse(sm._endpoint_matches('192.0.2.11:5432', '[::ffff:192.0.2.10]:5432'))

    def test_dl84_selective_ipv4_external_rotation_and_post_commit_recovery(self):
        # Codex P2: selecting 192.0.2.10:5432 while retaining an unrelated megaui-next DATABASE_URL
        # at 192.0.2.11:5432 rotates only selected files and recovers post-commit without a second ALTER.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = sm.project_dir(Path(temp.name) / 'ipv4sel', 'beta')
        sm.ensure_project_secrets(root, mode='megaui', explicit_secrets={sm.PG: 'old'})
        (root / 'postgres.env').unlink()
        sm.atomic_write(
            root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n',
        )
        sm.atomic_write(
            root / 'megaui-next.env',
            'DATABASE_URL=postgresql://webuser:websecret@192.0.2.11:5432/webdb?sslmode=require\n'
            'BETTER_AUTH_SECRET=web-auth\n',
        )
        sm.atomic_write(
            root / 'website-db-init.env',
            'DATABASE_URL=postgresql://webuser:websecret@192.0.2.11:5432/webdb?sslmode=require\n'
            'DATABASE_ADMIN_URL=postgresql://webadmin:adminpw@192.0.2.11:5432/postgres?sslmode=require\n',
        )
        before_web = (root / 'megaui-next.env').read_bytes()
        before_init = (root / 'website-db-init.env').read_bytes()
        before_collab = (root / 'megaui-collab.env').read_bytes()

        biz_dsn = root.parent / 'ipv4-biz.dsn'
        admin_dsn = root.parent / 'ipv4-admin.dsn'
        sm.atomic_write(biz_dsn, 'postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n')
        sm.atomic_write(admin_dsn, 'postgres://pgadmin:adminpw@192.0.2.10:5432/postgres?sslmode=require\n')

        wal = root / sm.WAL
        ext_state = {'mega2_pw': 'old', 'alters': 0}

        def fake_psql(command, payload='', env=None):
            self.assertEqual(command[0], 'psql')
            dsn = command[-1]
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                self.assertEqual(dsn, 'postgres://pgadmin@192.0.2.10:5432/postgres?sslmode=require')
                self.assertEqual(pw, 'adminpw')
                new_secret = json.loads(wal.read_text())['pending_new_secret']
                ext_state['alters'] += 1
                ext_state['mega2_pw'] = new_secret
                return ''
            if dsn == 'postgres://pgadmin@192.0.2.10:5432/postgres?sslmode=require':
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            self.assertEqual(dsn, 'postgres://mega2@192.0.2.10:5432/db?sslmode=require')
            if pw != ext_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])

        self.assertEqual(ext_state['alters'], 1)
        self.assertFalse(wal.exists())
        first_pw = ext_state['mega2_pw']
        self.assertNotEqual(first_pw, 'old')
        self.assertIn(f'{first_pw}@192.0.2.10:5432/db?sslmode=require', (root / 'mega2.env').read_text())
        self.assertEqual((root / 'megaui-next.env').read_bytes(), before_web)
        self.assertEqual((root / 'website-db-init.env').read_bytes(), before_init)
        self.assertEqual((root / 'megaui-collab.env').read_bytes(), before_collab)

        # Repeat with post-commit interruption (after ALTER succeeds, before publish) and verify recovery
        # clears the journal without another ALTER and still leaves unrelated IPv4 files untouched.
        sm.atomic_write(biz_dsn, f'postgres://mega2:{first_pw}@192.0.2.10:5432/db?sslmode=require\n')
        before_mega2 = (root / 'mega2.env').read_bytes()

        def crash_publish(*_args, **_kwargs):
            raise InterruptedError('simulated post-commit crash')

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm, 'publish', side_effect=crash_publish), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root.parents[1]),
                '--secret-file', f'database.external_mega2_url={biz_dsn}',
                '--secret-file', f'database.external_admin_url={admin_dsn}',
            ])

        self.assertEqual(ext_state['alters'], 2)
        self.assertTrue(wal.exists())
        second_pw = json.loads(wal.read_text())['pending_new_secret']
        self.assertEqual(ext_state['mega2_pw'], second_pw)
        self.assertEqual((root / 'mega2.env').read_bytes(), before_mega2)
        self.assertEqual((root / 'megaui-next.env').read_bytes(), before_web)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql), \
                patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(root.parents[1]),
            ])

        self.assertEqual(ext_state['alters'], 2)
        self.assertFalse(wal.exists())
        self.assertIn(f'{second_pw}@192.0.2.10:5432/db?sslmode=require', (root / 'mega2.env').read_text())
        self.assertEqual((root / 'megaui-next.env').read_bytes(), before_web)
        self.assertEqual((root / 'website-db-init.env').read_bytes(), before_init)
        self.assertEqual((root / 'megaui-collab.env').read_bytes(), before_collab)

        # Claude P2-1: mixed-spelling consumer row ([::ffff:192.0.2.10]:5432 in megaui-next.env)
        # must also be selected and rotated when rotating 192.0.2.10:5432, while 192.0.2.11 stays untouched.
        mix_temp = tempfile.TemporaryDirectory()
        self.addCleanup(mix_temp.cleanup)
        mix_root = sm.project_dir(Path(mix_temp.name) / 'ipv4mix', 'beta')
        sm.ensure_project_secrets(mix_root, mode='megaui', explicit_secrets={sm.PG: 'old'})
        (mix_root / 'postgres.env').unlink()
        sm.atomic_write(
            mix_root / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n',
        )
        sm.atomic_write(
            mix_root / 'megaui-next.env',
            'DATABASE_URL=postgresql://mega2:old@[::ffff:192.0.2.10]:5432/webdb?sslmode=require\n'
            'BETTER_AUTH_SECRET=web-auth\n',
        )
        sm.atomic_write(
            mix_root / 'website-db-init.env',
            'DATABASE_URL=postgresql://webuser:websecret@192.0.2.11:5432/webdb?sslmode=require\n'
            'DATABASE_ADMIN_URL=postgresql://webadmin:adminpw@192.0.2.11:5432/postgres?sslmode=require\n',
        )
        mix_before_init = (mix_root / 'website-db-init.env').read_bytes()
        mix_before_collab = (mix_root / 'megaui-collab.env').read_bytes()
        mix_biz_dsn = mix_root.parent / 'mix-sel-biz.dsn'
        mix_admin_dsn = mix_root.parent / 'mix-sel-admin.dsn'
        sm.atomic_write(mix_biz_dsn, 'postgres://mega2:old@192.0.2.10:5432/db?sslmode=require\n')
        sm.atomic_write(mix_admin_dsn, 'postgres://pgadmin:adminpw@192.0.2.10:5432/postgres?sslmode=require\n')
        mix_wal = mix_root / sm.WAL
        mix_ext_state = {'mega2_pw': 'old', 'alters': 0}

        def mix_fake_psql(command, payload='', env=None):
            dsn = command[-1]
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                mix_ext_state['mega2_pw'] = json.loads(mix_wal.read_text())['pending_new_secret']
                mix_ext_state['alters'] += 1
                return ''
            if dsn.startswith('postgres://pgadmin@'):
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                return 'pgadmin\n'
            if pw != mix_ext_state['mega2_pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=mix_fake_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(mix_root.parents[1]),
                '--secret-file', f'database.external_mega2_url={mix_biz_dsn}',
                '--secret-file', f'database.external_admin_url={mix_admin_dsn}',
            ])
        self.assertEqual(mix_ext_state['alters'], 1)
        self.assertFalse(mix_wal.exists())
        mix_pw = mix_ext_state['mega2_pw']
        self.assertNotEqual(mix_pw, 'old')
        self.assertIn(f'{mix_pw}@192.0.2.10:5432/db?sslmode=require', (mix_root / 'mega2.env').read_text())
        self.assertIn(f'{mix_pw}@[::ffff:192.0.2.10]:5432/webdb?sslmode=require', (mix_root / 'megaui-next.env').read_text())
        self.assertEqual((mix_root / 'website-db-init.env').read_bytes(), mix_before_init)
        self.assertEqual((mix_root / 'megaui-collab.env').read_bytes(), mix_before_collab)

    def test_dl84_duplicate_and_conflicting_templates_with_retained_pgdata(self):
        # Codex P1: an identical duplicate template (custom.yml + linux-megaui-compose.yml) with no deploy-state.json
        # allows live rotation on retained PGDATA (5 backend calls, no remaining journal), while conflicting extra
        # templates still refuse with ROTATION_REQUIRED before touching the database.
        bind = self.root.parent / 'bind-dup'
        bind.mkdir()
        (bind / 'PG_VERSION').write_text('18')
        other_bind = self.root.parent / 'bind-other'
        other_bind.mkdir()
        (other_bind / 'PG_VERSION').write_text('18')
        source = self.root.parent / 'custom.yml'
        source.write_text('services: {}')
        duplicate = self.root.parents[1] / 'linux-megaui-compose.yml'
        duplicate.write_bytes(source.read_bytes())

        model = {'services': {'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]}}}
        conflict_model = {'services': {'postgres': {'volumes': [{'type': 'bind', 'source': str(other_bind), 'target': '/var/lib/postgresql'}]}}}

        def compose(command, *args):
            self.assertEqual(command[-3:], ['config', '--format', 'json'])
            f_path = command[command.index('-f') + 1]
            self.assertIn(f_path, (str(source), str(duplicate)))
            return json.dumps(model)

        def alter(project, password, sql):
            self.assertEqual(project, 'beta')
            if sql.startswith('ALTER ROLE'):
                self.assertTrue(self.wal.exists())
                self.assertEqual(password, 'old')
                new_pw = json.loads(self.wal.read_text())['pending_new_secret']
                self.assertNotIn(new_pw, sql)
                self.pg.password = new_pw
                return ''
            if password != self.pg.password:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=compose), \
                patch.object(sm, 'local_pg', side_effect=alter) as backend:
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', 'compose.file=' + str(source),
            ])
        self.assertEqual(backend.call_count, 5)
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)
        self.assertFalse(self.wal.exists())

        # Conflicting extra template (different PGDATA bind) must refuse ROTATION_REQUIRED with zero backend calls.
        def compose_conflict(command, *args):
            self.assertEqual(command[-3:], ['config', '--format', 'json'])
            f_path = command[command.index('-f') + 1]
            if f_path == str(duplicate):
                return json.dumps(conflict_model)
            self.assertEqual(f_path, str(source))
            return json.dumps(model)

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=compose_conflict), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not contact backend')) as bad_backend, \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]), '--set', 'compose.file=' + str(source),
            ])
        self.assertEqual(bad_backend.call_count, 0)

        # Claude P2-3: candidate mismatch on active PG address (127.0.0.1:15433 vs postgres:5432)
        # or nonempty candidate-only named volume (beta_webdata) must also refuse ROTATION_REQUIRED
        # with zero backend calls.
        addr_mismatch_model = {
            'services': {
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
                'mega2': {'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2'}},
            }
        }
        named_vol_model = {
            'services': {
                'postgres': {'volumes': [{'type': 'bind', 'source': str(bind), 'target': '/var/lib/postgresql'}]},
                'megaui-next': {'volumes': [{'type': 'volume', 'source': 'webdata', 'target': '/data'}]},
            },
            'volumes': {'webdata': {'name': 'beta_webdata'}},
        }
        for cand_model, vol_fn in (
            (addr_mismatch_model, lambda *_a, **_kw: False),
            (named_vol_model, lambda _proj, exact_names=None, **_kw: bool(exact_names and 'beta_webdata' in exact_names)),
        ):
            def compose_variant(command, *args, _cand=cand_model):
                self.assertEqual(command[-3:], ['config', '--format', 'json'])
                f_path = command[command.index('-f') + 1]
                if f_path == str(duplicate):
                    return json.dumps(_cand)
                self.assertEqual(f_path, str(source))
                return json.dumps(model)

            with patch.object(sm, 'inspect_volumes', side_effect=vol_fn), \
                    patch.object(sm, 'quiet', side_effect=compose_variant), \
                    patch.object(sm, 'local_pg', side_effect=AssertionError('must not contact backend')) as bad_backend, \
                    self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(self.root.parents[1]), '--set', 'compose.file=' + str(source),
                ])
            self.assertEqual(bad_backend.call_count, 0)

    def test_dl84_rotate_marks_generation_complete_only_on_final_file(self):
        observed_complete = []
        real_publish = sm.publish

        def spy_publish(root, env, *, retire=(), adopted=None, mark_complete=True, **kwargs):
            observed_complete.append((sorted(env.keys()), mark_complete))
            return real_publish(root, env, retire=retire, adopted=adopted, mark_complete=mark_complete, **kwargs)

        with patch.object(sm, 'publish', side_effect=spy_publish):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertGreater(len(observed_complete), 1)
        self.assertTrue(all(flag is False for _, flag in observed_complete[:-1]))
        self.assertTrue(observed_complete[-1][1])

    def test_dl84_codex_p2_1_unknown_image_pgdata_resolved_and_pinned_from_live_container(self):
        # Codex P2-1: non-numeric postgres:alpine without environment.PGDATA must stay distinct from pre-18 default,
        # resolve PGDATA from the running container's Config.Env, verify the effective bind + nonempty subdir,
        # pin it in WAL, survive crash-resume, and refuse mismatching live mounts/subdirs.
        bind_b = self.root.parent / 'alpine-parent-bind'
        (bind_b / '18' / 'docker').mkdir(parents=True)
        (bind_b / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        other_bind = self.root.parent / 'alpine-other-bind'
        (other_bind / '18' / 'docker').mkdir(parents=True)
        (other_bind / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')

        dep = self.root.parents[2] / 'codex-p2-1-alpine'
        sec = dep / 'secrets' / 'beta'
        sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
        tpl = self.root.parent / 'alpine-compose.yml'
        tpl.write_text('services:\n  postgres:\n    image: postgres:alpine\n', encoding='utf-8')
        alpine_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:alpine',
                    'env_file': [str(sec / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(bind_b), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'env_file': [str(sec / 'mega2.env')],
                },
            }
        }
        sm.atomic_write(sec / 'deploy-local.compose.yml', json.dumps(alpine_model))

        self.assertEqual(sm._classify_pgdata_mount(alpine_model), 'retained_bind')
        intended = sm._intended_pg_storage(sec, {}, model=alpine_model)
        self.assertIsNotNone(intended)
        self.assertIsNone(intended['pgdata'])

        # 1. Mismatching live mounts/envs must fail closed with CREDENTIAL_CONFLICT and 0 ALTERs.
        for label, c_env, c_img, c_src in (
            ('wrong_source', ['PGDATA=/var/lib/postgresql/18/docker'], 'postgres:alpine', str(other_bind)),
            ('empty_pgdata_subdir', ['PGDATA=/var/lib/postgresql/data'], 'postgres:alpine', str(bind_b)),
            ('unknown_container_pgdata', [], 'postgres:alpine', str(bind_b)),
        ):
            with self.subTest(mismatch=label):
                def bad_quiet(cmd, payload='', env=None, _ce=c_env, _ci=c_img, _cs=c_src):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(alpine_model)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-alp-bad\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(_ce)
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': _cs, 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return _ci
                    raise AssertionError(f'unexpected quiet before storage refusal: {cmd}')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=bad_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl}',
                    ])
                self.assertFalse((sec / sm.WAL).exists())

        # 2. Matching live container resolves PGDATA from Config.Env, pins it in WAL, and completes crash-resume cleanly.
        st = {'pw': 'old', 'alters': 0}

        def good_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(alpine_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-alp-ok\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_b), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:alpine'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw = payload.splitlines()[0] if payload else ''
                if pw != st['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'ALTER ROLE' in payload:
                    new_pw = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                    st['alters'] += 1
                    st['pw'] = new_pw
                    return ''
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                return ''
            raise AssertionError(cmd)

        orig_pub = sm.publish
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=good_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')):
            with self.assertRaises(InterruptedError):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={tpl}',
                ])
        self.assertEqual(st['alters'], 1)
        wal_doc = json.loads((sec / sm.WAL).read_text(encoding='utf-8'))
        self.assertEqual(wal_doc['pg_bind']['source'], os.path.realpath(bind_b))
        self.assertEqual(wal_doc['pg_bind']['pgdata'], '/var/lib/postgresql/18/docker')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=good_quiet), \
                patch.object(sm, 'publish', orig_pub):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
        self.assertEqual(st['alters'], 1)
        self.assertFalse((sec / sm.WAL).exists())
        self.assertEqual(sm.saved_values(sec)[sm.PG], st['pw'])

        # Claude P2-2: post-crash resume where WAL pinned /var/lib/postgresql/18/docker on unknown-tag
        # postgres:alpine, and container then reports PGDATA=/var/lib/postgresql/data on the same bind,
        # must refuse CREDENTIAL_CONFLICT, keep the WAL, and publish nothing.
        (bind_b / 'data').mkdir(parents=True, exist_ok=True)
        (bind_b / 'data' / 'PG_VERSION').write_text('17\n', encoding='utf-8')
        dep_p22 = self.root.parents[2] / 'claude-p2-2-resume-pgdata'
        sec_p22 = dep_p22 / 'secrets' / 'beta'
        sec_p22.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_p22, mode='megaui', explicit_secrets={sm.PG: 'old'})
        p22_model = copy.deepcopy(alpine_model)
        p22_model['services']['postgres']['env_file'] = [str(sec_p22 / 'postgres.env')]
        p22_model['services']['mega2']['env_file'] = [str(sec_p22 / 'mega2.env')]
        sm.atomic_write(sec_p22 / 'deploy-local.compose.yml', json.dumps(p22_model))
        before_p22_pg = (sec_p22 / 'postgres.env').read_bytes()
        st_p22 = {'pw': 'old', 'alters': 0}

        def p22_quiet(cmd, payload='', env=None, *, ctr_pgdata='/var/lib/postgresql/18/docker'):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(p22_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-alp-p22\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps([f'PGDATA={ctr_pgdata}'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_b), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:alpine'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw = payload.splitlines()[0] if payload else ''
                if pw != st_p22['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'ALTER ROLE' in payload:
                    new_pw = json.loads((sec_p22 / sm.WAL).read_text())['pending_new_secret']
                    st_p22['alters'] += 1
                    st_p22['pw'] = new_pw
                    return ''
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_p22)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=p22_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')):
            with self.assertRaises(InterruptedError):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={tpl}',
                ])
        wal_p22_before = (sec_p22 / sm.WAL).read_bytes()
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_p22)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=lambda cmd, payload='', env=None: p22_quiet(cmd, payload, env, ctr_pgdata='/var/lib/postgresql/data')), \
                patch.object(sm, 'publish', side_effect=AssertionError('must not publish on PGDATA mismatch')), \
                self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
        self.assertEqual((sec_p22 / sm.WAL).read_bytes(), wal_p22_before)
        self.assertEqual((sec_p22 / 'postgres.env').read_bytes(), before_p22_pg)

        # Claude P2-1: fresh rotation with known expected PGDATA (postgres:18.7-alpine3.24 AND explicit env)
        # refuses CREDENTIAL_CONFLICT with 0 ALTERs when running container Config.Env PGDATA differs on same parent bind.
        for label, use_explicit_env in (('numeric_tag', False), ('explicit_env', True)):
            with self.subTest(known_pgdata=label):
                dep_p21 = self.root.parents[2] / f'claude-p2-1-{label}'
                sec_p21 = dep_p21 / 'secrets' / 'beta'
                sec_p21.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(sec_p21, mode='megaui', explicit_secrets={sm.PG: 'old'})
                pg_spec = {
                    'image': 'postgres:18.7-alpine3.24' if not use_explicit_env else 'postgres:alpine',
                    'env_file': [str(sec_p21 / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(bind_b), 'target': '/var/lib/postgresql'}],
                }
                if use_explicit_env:
                    pg_spec['environment'] = {'PGDATA': '/var/lib/postgresql/18/docker'}
                m_p21 = {
                    'services': {
                        'postgres': pg_spec,
                        'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(sec_p21 / 'mega2.env')]},
                    }
                }
                sm.atomic_write(sec_p21 / 'deploy-local.compose.yml', json.dumps(m_p21))
                tpl_p21 = self.root.parent / f'p21-{label}.yml'
                tpl_p21.write_text(json.dumps(m_p21), encoding='utf-8')
                before_p21 = {p.name: p.read_bytes() for p in sec_p21.iterdir()}
                alters_p21 = {'n': 0}

                def p21_quiet(cmd, payload='', env=None, _m=m_p21, _img=pg_spec['image']):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-p21\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/data'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(bind_b), 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return _img
                    if cmd[:3] == ['docker', 'exec', '-i'] and 'ALTER ROLE' in payload:
                        alters_p21['n'] += 1
                    raise AssertionError(f'unexpected quiet: {cmd}')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_p21)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=p21_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl_p21}',
                    ])
                self.assertEqual(alters_p21['n'], 0)
                self.assertFalse((sec_p21 / sm.WAL).exists())
                self.assertEqual({p.name: p.read_bytes() for p in sec_p21.iterdir() if p.name != 'install.lock'}, before_p21)

        # Claude P2-3: pre-18 postgres:17.x (/var/lib/postgresql/data bind AND parent bind) and unknown-tag
        # postgres:alpine with data/ subdir each complete rotation cleanly with 1 ALTER and clean publish.
        bind_17_data = self.root.parent / 'pg17-data-bind'
        bind_17_data.mkdir(parents=True)
        (bind_17_data / 'PG_VERSION').write_text('17\n', encoding='utf-8')
        bind_17_parent = self.root.parent / 'pg17-parent-bind'
        (bind_17_parent / 'data').mkdir(parents=True)
        (bind_17_parent / 'data' / 'PG_VERSION').write_text('17\n', encoding='utf-8')

        for row_name, img_tag, host_bind, mount_tgt in (
            ('pg17_data_bind', 'postgres:17.6-alpine', bind_17_data, '/var/lib/postgresql/data'),
            ('pg17_parent_bind', 'postgres:17.6-alpine', bind_17_parent, '/var/lib/postgresql'),
            ('alpine_data_subdir', 'postgres:alpine', bind_17_parent, '/var/lib/postgresql'),
        ):
            with self.subTest(legacy_layout=row_name):
                dep_r = self.root.parents[2] / f'claude-p2-3-{row_name}'
                sec_r = dep_r / 'secrets' / 'beta'
                sec_r.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(sec_r, mode='megaui', explicit_secrets={sm.PG: 'old'})
                m_r = {
                    'services': {
                        'postgres': {
                            'image': img_tag,
                            'env_file': [str(sec_r / 'postgres.env')],
                            'volumes': [{'type': 'bind', 'source': str(host_bind), 'target': mount_tgt}],
                        },
                        'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(sec_r / 'mega2.env')]},
                    }
                }
                sm.atomic_write(sec_r / 'deploy-local.compose.yml', json.dumps(m_r))
                tpl_r = self.root.parent / f'p23-{row_name}.yml'
                tpl_r.write_text(json.dumps(m_r), encoding='utf-8')
                st_r = {'pw': 'old', 'alters': 0}

                def r_quiet(cmd, payload='', env=None, _m=m_r, _img=img_tag, _hb=host_bind, _mt=mount_tgt, _st=st_r, _sec=sec_r):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-r\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/data'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(_hb), 'Destination': _mt}])
                        if '{{.Config.Image}}' in cmd:
                            return _img
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw = payload.splitlines()[0] if payload else ''
                        if pw != _st['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'ALTER ROLE' in payload:
                            new_pw = json.loads((_sec / sm.WAL).read_text())['pending_new_secret']
                            _st['alters'] += 1
                            _st['pw'] = new_pw
                            return ''
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        return ''
                    raise AssertionError(cmd)

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_r)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=r_quiet):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl_r}',
                    ])
                self.assertEqual(st_r['alters'], 1)
                self.assertFalse((sec_r / sm.WAL).exists())
                self.assertEqual(sm.saved_values(sec_r)[sm.PG], st_r['pw'])

    def test_dl84_codex_p2_2_equivalent_pgdata_explicit_flag_both_directions(self):
        # Codex P2-2: toggling explicit environment.PGDATA=/var/lib/postgresql/18/docker with identical effective
        # storage identity must succeed (1 ALTER, clean publish, no WAL) in both directions for recovery and fresh
        # rotation, while real PGDATA path changes still refuse ROTATION_TARGET_CHANGED / CREDENTIAL_CONFLICT.
        bind_d = self.root.parent / 'pg18-explicit-equiv-bind'
        (bind_d / '18' / 'docker').mkdir(parents=True)
        (bind_d / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        tpl = self.root.parent / 'pg18-equiv.yml'
        tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

        implicit_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(bind_d), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'image': 'genedna/mega2:latest'},
            }
        }
        explicit_model = copy.deepcopy(implicit_model)
        explicit_model['services']['postgres']['environment'] = {'PGDATA': '/var/lib/postgresql/18/docker'}
        changed_pgdata_model = copy.deepcopy(implicit_model)
        changed_pgdata_model['services']['postgres']['environment'] = {'PGDATA': '/var/lib/postgresql/other'}

        for direction, initial_model, updated_model in (
            ('implicit_to_explicit', implicit_model, explicit_model),
            ('explicit_to_implicit', explicit_model, implicit_model),
        ):
            with self.subTest(direction=direction):
                dep = self.root.parents[2] / f'codex-p2-2-{direction}'
                sec = dep / 'secrets' / 'beta'
                sec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
                saved_compose = sec / 'deploy-local.compose.yml'
                init_on_disk = copy.deepcopy(initial_model)
                init_on_disk['services']['postgres']['env_file'] = [str(sec / 'postgres.env')]
                init_on_disk['services']['mega2']['env_file'] = [str(sec / 'mega2.env')]
                upd_on_disk = copy.deepcopy(updated_model)
                upd_on_disk['services']['postgres']['env_file'] = [str(sec / 'postgres.env')]
                upd_on_disk['services']['mega2']['env_file'] = [str(sec / 'mega2.env')]
                sm.atomic_write(saved_compose, json.dumps(init_on_disk))
                st = {'pw': 'old', 'alters': 0}
                active_saved = {'model': init_on_disk, 'cand': init_on_disk}

                def eq_quiet(cmd, payload='', env=None, _st=st, _act=active_saved):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        f_arg = cmd[cmd.index('-f') + 1]
                        if os.path.abspath(f_arg) == os.path.abspath(str(saved_compose)):
                            return json.dumps(_act['model'])
                        return json.dumps(_act['cand'])
                    if cmd[:2] == ['docker', 'ps']:
                        return f'pg-{direction}\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(bind_d), 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw = payload.splitlines()[0] if payload else ''
                        if pw != _st['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'ALTER ROLE' in payload:
                            new_pw = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                            _st['alters'] += 1
                            _st['pw'] = new_pw
                            return ''
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        return ''
                    raise AssertionError(cmd)

                # 1. Crash after ALTER -> change saved compose between implicit/explicit -> standalone recovery succeeds with 1 total ALTER.
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=eq_quiet), \
                        patch.object(sm, 'publish', side_effect=InterruptedError('crash pre-publish')):
                    with self.assertRaises(InterruptedError):
                        sm.cli(['--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui'])
                self.assertEqual(st['alters'], 1)
                self.assertTrue((sec / sm.WAL).exists())

                active_saved['model'] = upd_on_disk
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=eq_quiet):
                    sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
                self.assertEqual(st['alters'], 1)
                self.assertFalse((sec / sm.WAL).exists())
                self.assertEqual(sm.saved_values(sec)[sm.PG], st['pw'])

                # 2. Fresh rotation with saved=initial_model and explicit candidate=updated_model also succeeds (1 ALTER, no WAL).
                st['alters'] = 0
                active_saved['model'] = init_on_disk
                active_saved['cand'] = upd_on_disk
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=eq_quiet):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl}',
                    ])
                self.assertEqual(st['alters'], 1)
                self.assertFalse((sec / sm.WAL).exists())
                self.assertEqual(sm.saved_values(sec)[sm.PG], st['pw'])

                # 3. Negative control: real PGDATA path change still refuses CREDENTIAL_CONFLICT with 0 ALTERs.
                st['alters'] = 0
                active_saved['cand'] = changed_pgdata_model
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=eq_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl}',
                    ])
                self.assertEqual(st['alters'], 0)

    def test_dl84_claude_p2_host_custom_port_postgres_dir_and_completed_gen_subguards(self):
        # Claude P2-1: host-network custom-port duplicate-template rows (matching accepted, differing port refused)
        # plus paths.postgres_dir row relying on configure_binds for candidate matching.
        bind_p = self.root.parent / 'claude-p2-1-bind'
        (bind_p / '18' / 'docker').mkdir(parents=True)
        (bind_p / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')

        # A. Host-network custom port 127.0.0.1:15433 with identical leftover linux-megaui-compose.yml.
        dep_hp = self.root.parents[2] / 'claude-p2-1-hostport'
        sec_hp = dep_hp / 'secrets' / 'beta'
        sec_hp.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_hp, mode='megaui', explicit_secrets={sm.PG: 'old'}, address='127.0.0.1:15433')
        src_hp = dep_hp / 'custom-hp.yml'
        src_hp.write_text('services: {}', encoding='utf-8')
        dup_hp = dep_hp / 'linux-megaui-compose.yml'
        dup_hp.write_text('services: {}', encoding='utf-8')

        hp_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'ports': [{'host_ip': '127.0.0.1', 'published': '15433', 'target': 5432, 'protocol': 'tcp'}],
                    'volumes': [{'type': 'bind', 'source': str(bind_p), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'network_mode': 'host',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@127.0.0.1:15433/mega2'},
                },
            }
        }
        hp_diff_pub = copy.deepcopy(hp_model)
        hp_diff_pub['services']['postgres']['ports'] = [{'host_ip': '127.0.0.1', 'published': '25433', 'target': 5432, 'protocol': 'tcp'}]

        hp_state = {'pw': 'old', 'alters': 0}

        def make_hp_compose(cand_doc):
            def _q(cmd, payload='', env=None):
                self.assertEqual(cmd[-3:], ['config', '--format', 'json'])
                f_arg = cmd[cmd.index('-f') + 1]
                if os.path.abspath(f_arg) == os.path.abspath(str(dup_hp)):
                    return json.dumps(cand_doc)
                self.assertEqual(os.path.abspath(f_arg), os.path.abspath(str(src_hp)))
                return json.dumps(hp_model)
            return _q

        def hp_backend(project, password, sql):
            if sql.startswith('ALTER ROLE'):
                new_pw = json.loads((sec_hp / sm.WAL).read_text())['pending_new_secret']
                hp_state['alters'] += 1
                hp_state['pw'] = new_pw
                return ''
            if password != hp_state['pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=make_hp_compose(hp_model)), \
                patch.object(sm, 'local_pg', side_effect=hp_backend) as b_ok:
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(dep_hp), '--set', 'deployment.platform=linux',
                '--set', 'ports.postgres=15433', '--set', f'compose.file={src_hp}',
            ])
        self.assertEqual(b_ok.call_count, 5)
        self.assertEqual(hp_state['alters'], 1)
        self.assertFalse((sec_hp / sm.WAL).exists())

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=make_hp_compose(hp_diff_pub)), \
                patch.object(sm, 'local_pg', side_effect=AssertionError('must not contact backend')) as b_bad, \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(dep_hp), '--set', 'deployment.platform=linux',
                '--set', 'ports.postgres=15433', '--set', f'compose.file={src_hp}',
            ])
        self.assertEqual(b_bad.call_count, 0)

        # B. paths.postgres_dir row: active & leftover candidate both declare named volume pg, reconciled via configure_binds.
        dep_pgdir = self.root.parents[2] / 'claude-p2-1-pgdir'
        sec_pgdir = dep_pgdir / 'secrets' / 'beta'
        sec_pgdir.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_pgdir, mode='megaui', explicit_secrets={sm.PG: 'old'})
        src_pgdir = dep_pgdir / 'custom-pgdir.yml'
        src_pgdir.write_text('services: {}', encoding='utf-8')
        dup_pgdir = dep_pgdir / 'linux-megaui-compose.yml'
        dup_pgdir.write_text('services: {}', encoding='utf-8')
        pgdir_base = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'volume', 'source': 'pg', 'target': '/var/lib/postgresql'}],
                },
                'mega2': {
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
            'volumes': {'pg': {}},
        }
        pgdir_state = {'pw': 'old', 'alters': 0}

        def pgdir_compose(cmd, payload='', env=None):
            self.assertEqual(cmd[-3:], ['config', '--format', 'json'])
            return json.dumps(pgdir_base)

        def pgdir_backend(project, password, sql):
            if sql.startswith('ALTER ROLE'):
                new_pw = json.loads((sec_pgdir / sm.WAL).read_text())['pending_new_secret']
                pgdir_state['alters'] += 1
                pgdir_state['pw'] = new_pw
                return ''
            if password != pgdir_state['pw']:
                raise sm.Refusal('AUTH_REJECTED')
            return 'mega2\n'

        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=pgdir_compose), \
                patch.object(sm, 'local_pg', side_effect=pgdir_backend) as b_pgdir:
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(dep_pgdir), '--set', 'deployment.platform=linux',
                '--set', f'paths.postgres_dir={bind_p}', '--set', f'compose.file={src_pgdir}',
            ])
        self.assertEqual(b_pgdir.call_count, 5)
        self.assertEqual(pgdir_state['alters'], 1)
        self.assertFalse((sec_pgdir / sm.WAL).exists())

        # Claude P2-2: (a) mixed-spelling stale password marks external_generation_complete False;
        # (b) two-role supplied business DSNs on the same endpoint must not take a silent no-op.
        sec_egc = self.root.parents[2] / 'claude-p2-2-egc' / 'secrets' / 'beta'
        sec_egc.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_egc, mode='megaui', explicit_secrets={sm.PG: 'pw1'})
        (sec_egc / 'postgres.env').unlink()
        sm.atomic_write(sec_egc / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:pw1@192.0.2.10:5432/db?sslmode=require\n')
        sm.atomic_write(sec_egc / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:stale@[::ffff:192.0.2.10]:5432/webdb?sslmode=require\n')
        sm.atomic_write(sec_egc / 'website-db-init.env', 'DATABASE_URL=postgres://mega2:pw1@192.0.2.10:5432/webdb?sslmode=require\n')
        self.assertFalse(sm.external_generation_complete(sec_egc, 'megaui'))

        sec_cg = self.root.parents[2] / 'claude-p2-2-cg' / 'secrets' / 'beta'
        sec_cg.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_cg, mode='megaui', explicit_secrets={sm.PG: 'pw1'})
        (sec_cg / 'postgres.env').unlink()
        sm.atomic_write(sec_cg / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:pw1@pg.invalid:5432/mega2?sslmode=require\n')
        sm.atomic_write(sec_cg / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:pw1@pg.invalid:5432/megaui?sslmode=require\n')
        sm.atomic_write(sec_cg / 'website-db-init.env', 'DATABASE_URL=postgres://mega2:pw1@pg.invalid:5432/megaui?sslmode=require\n')
        multi_role_vals = {
            'deployment.mode': 'megaui',
            'database.mode': 'external',
            'database.external_mega2_url': 'postgres://mega2:pw1@pg.invalid:5432/mega2?sslmode=require',
            'database.external_views_url': 'postgres://views_user:pw1@pg.invalid:5432/mega2?sslmode=require',
        }
        self.assertFalse(sm._completed_generation_for_target(sec_cg, multi_role_vals, mode='megaui'))
        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_MISSING$'):
            sm.regenerate_from_state({
                'values': {
                    **multi_role_vals,
                    'deployment.project_name': 'beta',
                    'deployment.deploy_dir': str(sec_cg.parents[1]),
                    'deployment.non_interactive': True,
                    'deployment.resume_secrets_rotation': True,
                    'paths.secrets_dir': str(sec_cg),
                },
                'provenance': {},
            })

    def test_dl84_codex_p1_external_port_zero_refused_without_defaulting_to_5432(self):
        # Codex P1: explicit port :0 on business or admin external DSN must never default to 5432;
        # both options_schema and secrets_mgr refuse 0 on initial rotation and resume while preserving WAL.
        (self.root / 'postgres.env').unlink()
        sm.atomic_write(self.root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid/db?sslmode=require\n')
        before_mega2 = (self.root / 'mega2.env').read_bytes()

        for opt_key, dsn_val in (
            ('database.external_mega2_url', 'postgres://mega2:old@pg.invalid:0/db?sslmode=require'),
            ('database.external_admin_url', 'postgres://pgadmin:adminpw@pg.invalid:0/postgres?sslmode=require'),
        ):
            with self.assertRaises(sm._schema().ConfigError):
                sm._schema().coerce_value(opt_key, dsn_val)

        valid_biz_dsn = 'postgres://mega2:old@pg.invalid/db?sslmode=require'
        valid_adm_dsn = 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require'
        zero_biz_dsn = 'postgres://mega2:old@pg.invalid:0/db?sslmode=require'
        zero_adm_dsn = 'postgres://pgadmin:adminpw@pg.invalid:0/postgres?sslmode=require'

        biz_f = self.root.parent / 'p1-zero-biz.dsn'
        adm_f = self.root.parent / 'p1-zero-adm.dsn'
        psql_calls = []

        st_z = {'pw': 'old'}

        def fake_psql_zero(command, payload='', env=None):
            psql_calls.append(command)
            dsn = command[-1]
            pw = env.get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD '):
                st_z['pw'] = json.loads(self.wal.read_text())['pending_new_secret']
                return ''
            if dsn == 'postgres://pgadmin@pg.invalid:5432/postgres?sslmode=require' and pw == 'adminpw':
                return 'pgadmin\n'
            if dsn == 'postgres://mega2@pg.invalid:5432/db?sslmode=require' and pw == st_z['pw']:
                return 'mega2\n'
            raise sm.Refusal('AUTH_REJECTED')

        # 1. Initial rotation: CLI and direct Python refuse :0 on business and admin inputs before psql or WAL.
        for label, biz_txt, adm_txt in (
            ('biz_port_zero', zero_biz_dsn, valid_adm_dsn),
            ('admin_port_zero', valid_biz_dsn, zero_adm_dsn),
        ):
            with self.subTest(phase='initial', case=label):
                sm.atomic_write(biz_f, biz_txt + '\n')
                sm.atomic_write(adm_f, adm_txt + '\n')
                psql_calls.clear()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=fake_psql_zero):
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_VALUE$'):
                        sm.cli([
                            '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(self.root.parents[1]),
                            '--secret-file', 'database.external_mega2_url=' + str(biz_f),
                            '--secret-file', 'database.external_admin_url=' + str(adm_f),
                        ])
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                        sm.regenerate_project(
                            self.root,
                            {
                                'deployment.mode': 'megaui',
                                'deployment.project_name': 'beta',
                                'database.external_mega2_url': biz_txt,
                                'database.external_admin_url': adm_txt,
                            },
                        )
                self.assertEqual(psql_calls, [])
                self.assertFalse(self.wal.exists())
                self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

        # 2. Resume after crash: existing WAL must be preserved on :0 business or admin refusal.
        sm.atomic_write(biz_f, valid_biz_dsn + '\n')
        sm.atomic_write(adm_f, valid_adm_dsn + '\n')
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=fake_psql_zero), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')), \
                self.assertRaises(InterruptedError):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(self.root.parents[1]),
                '--secret-file', 'database.external_mega2_url=' + str(biz_f),
                '--secret-file', 'database.external_admin_url=' + str(adm_f),
            ])
        self.assertTrue(self.wal.exists())
        wal_before = self.wal.read_bytes()

        for label, biz_txt, adm_txt in (
            ('resume_biz_port_zero', zero_biz_dsn, valid_adm_dsn),
            ('resume_admin_port_zero', valid_biz_dsn, zero_adm_dsn),
        ):
            with self.subTest(phase='resume', case=label):
                sm.atomic_write(biz_f, biz_txt + '\n')
                sm.atomic_write(adm_f, adm_txt + '\n')
                psql_calls.clear()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=fake_psql_zero):
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_VALUE$'):
                        sm.cli([
                            '--non-interactive', '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(self.root.parents[1]),
                            '--secret-file', 'database.external_mega2_url=' + str(biz_f),
                            '--secret-file', 'database.external_admin_url=' + str(adm_f),
                        ])
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                        sm.regenerate_project(
                            self.root,
                            {
                                'deployment.mode': 'megaui',
                                'deployment.project_name': 'beta',
                                'database.external_mega2_url': biz_txt,
                                'database.external_admin_url': adm_txt,
                            },
                        )
                self.assertEqual(psql_calls, [])
                self.assertEqual(self.wal.read_bytes(), wal_before)
                self.assertEqual((self.root / 'mega2.env').read_bytes(), before_mega2)

    def test_dl84_r42_codex_p1_inline_and_envfile_routing_query_refused(self):
        # Codex R42 P1: inline and non-managed env_file DSNs with libpq routing query parameters
        # (e.g. ?port=5432 overriding authority :15432) must refuse CREDENTIAL_CONFLICT across
        # fresh, dry-run, and post-commit resume paths, while clean unrelated endpoints still succeed.
        dep = self.root.parents[2] / 'r42-codex-p1-routing'
        sec = dep / 'secrets' / 'beta'
        sec.mkdir(parents=True, mode=0o700)
        sm.atomic_write(sec / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/db?sslmode=require\n')
        sm.atomic_write(sec / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid:5432/megaui?sslmode=require\n')
        biz_f = self.root.parent / 'r42-p1-biz.dsn'
        adm_f = self.root.parent / 'r42-p1-adm.dsn'
        sm.atomic_write(biz_f, 'postgres://mega2:old@pg.invalid:5432/db?sslmode=require\n')
        sm.atomic_write(adm_f, 'postgres://pgadmin:adminpw@pg.invalid:5432/postgres?sslmode=require\n')
        state = {'pw': 'old', 'alters': 0}

        def ext_psql(cmd, payload='', env=None):
            pw = (env or {}).get('PGPASSWORD')
            sql = payload.strip()
            if sql.startswith('ALTER ROLE "mega2" PASSWORD ') or sql.startswith('ALTER USER "mega2" PASSWORD '):
                if pw != 'adminpw':
                    raise sm.Refusal('AUTH_REJECTED')
                state['alters'] += 1
                state['pw'] = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                return 'ALTER ROLE\n'
            if 'SELECT current_user' in sql:
                if 'pgadmin@' in cmd[-1]:
                    if pw == 'adminpw':
                        return 'pgadmin\n'
                    raise sm.Refusal('AUTH_REJECTED')
                if pw == state['pw']:
                    return 'mega2\n'
                raise sm.Refusal('AUTH_REJECTED')
            return 'postgres\n'

        cases = (
            ('gateway_inline_port_override', lambda: sm.atomic_write(
                sec / 'gateway.json',
                json.dumps({'services': {'megaui-next': {'environment': {
                    'DATABASE_URL': 'postgres://mega2:old@pg.invalid:15432/megaui?port=5432'
                }}}}),
            )),
            ('extra_envfile_port_override', lambda: (
                sm.atomic_write(sec / 'extra.env', 'DATABASE_URL=postgres://mega2:old@pg.invalid:15432/megaui?port=5432\n'),
                sm.atomic_write(sec / 'deploy-local.compose.yml', json.dumps({'services': {'megaui-next': {
                    'env_file': [{'path': str(sec / 'extra.env'), 'format': 'raw'}]
                }}})),
            )),
            ('unrelated_role_host_override', lambda: sm.atomic_write(
                sec / 'gateway.json',
                json.dumps({'services': {'megaui-collab': {'environment': {
                    'DATABASE_URL': 'postgres://exporter:old@other.invalid:5432/db?host=pg.invalid'
                }}}}),
            )),
        )
        for label, setup_fn in cases:
            with self.subTest(routing_case=label):
                for fn in ('gateway.json', 'deploy-local.compose.yml', 'extra.env', sm.WAL):
                    (sec / fn).unlink(missing_ok=True)
                state['pw'] = 'old'
                state['alters'] = 0
                setup_fn()
                for extra in ([], ['--dry-run']):
                    with patch.object(sm, 'quiet', side_effect=ext_psql), \
                            self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli([
                            '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(dep),
                            '--secret-file', f'database.external_mega2_url={biz_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            *extra,
                        ])
                    self.assertEqual(state['alters'], 0)
                    self.assertFalse((sec / sm.WAL).exists())

                # Post-commit resume path must also refuse CREDENTIAL_CONFLICT and preserve WAL.
                new_secret = '77' * 32
                state['pw'] = new_secret
                sm.atomic_write(sec / sm.WAL, json.dumps({
                    'version': 1, 'tx_id': f'tx-{label}', 'stage': 'pre-alter', 'role': 'mega2',
                    'external': 'pg.invalid:5432',
                    'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'megaui-next.env:DATABASE_URL'],
                    'pending_new_secret': new_secret,
                }))
                wal_bytes = (sec / sm.WAL).read_bytes()
                with patch.object(sm, 'quiet', side_effect=ext_psql), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli([
                        '--non-interactive', '-p', 'beta', '--mode=megaui',
                        '--deploy-dir', str(dep),
                        '--secret-file', f'database.external_mega2_url={biz_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual(state['alters'], 0)
                self.assertEqual((sec / sm.WAL).read_bytes(), wal_bytes)

        # Clean unrelated endpoint without routing query parameters still succeeds.
        for fn in ('gateway.json', 'deploy-local.compose.yml', 'extra.env', sm.WAL):
            (sec / fn).unlink(missing_ok=True)
        state['pw'] = 'old'
        state['alters'] = 0
        sm.atomic_write(
            sec / 'gateway.json',
            json.dumps({'services': {'megaui-collab': {'environment': {
                'DATABASE_URL': 'postgres://exporter:p@other.invalid:5432/db'
            }}}}),
        )
        with patch.object(sm, 'quiet', side_effect=ext_psql):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(dep),
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ])
        self.assertEqual(state['alters'], 1)
        self.assertFalse((sec / sm.WAL).exists())

        # Claude R42 P2-1: managed env_file DSNs whose userinfo names another role (`reader`) on a non-local
        # host (`other.invalid`) with `?user=mega2&host=...` must be caught by `role in query_users` in both
        # external and local modes (fresh, dry-run, and resume).
        (sec / 'gateway.json').unlink(missing_ok=True)
        orig_mega2_env = (sec / 'mega2.env').read_bytes()
        sm.atomic_write(
            sec / 'mega2.env',
            'MEGA_DATABASE__DB_URL=postgres://mega2:old@pg.invalid:5432/db?sslmode=require\n'
            'MEGA_DATABASE__VIEWS_URL=postgres://reader:old@other.invalid:5432/db?user=mega2&host=pg.invalid\n',
        )
        state['pw'] = 'old'
        state['alters'] = 0
        for extra in ([], ['--dry-run']):
            with patch.object(sm, 'quiet', side_effect=ext_psql), \
                    self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--deploy-dir', str(dep),
                    '--secret-file', f'database.external_mega2_url={biz_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    *extra,
                ])
        sm.atomic_write(sec / sm.WAL, json.dumps({
            'version': 1, 'tx_id': 'tx-managed-q-ext', 'stage': 'pre-alter', 'role': 'mega2',
            'external': 'pg.invalid:5432',
            'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'megaui-next.env:DATABASE_URL'],
            'pending_new_secret': '88' * 32,
        }))
        with patch.object(sm, 'quiet', side_effect=ext_psql), \
                self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
            sm.cli([
                '--non-interactive', '-p', 'beta', '--mode=megaui',
                '--deploy-dir', str(dep),
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ])
        (sec / sm.WAL).unlink(missing_ok=True)
        sm.atomic_write(sec / 'mega2.env', orig_mega2_env)

        # Local mode managed env_file row with non-local userinfo host and `?user=mega2&host=postgres`.
        loc_bind = self.root.parent / 'r42-claude-p21-local-bind'
        loc_bind.mkdir()
        (loc_bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        loc_dep = self.root.parents[2] / 'r42-claude-p21-local'
        loc_sec = loc_dep / 'secrets' / 'beta'
        loc_sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(loc_sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
        loc_mega2_bytes = (loc_sec / 'mega2.env').read_bytes().decode('utf-8')
        sm.atomic_write(
            loc_sec / 'mega2.env',
            loc_mega2_bytes + 'MEGA_DATABASE__VIEWS_URL=postgres://reader:old@other.invalid:5432/db?user=mega2&host=postgres\n',
        )
        loc_tpl = self.root.parent / 'r42-claude-p21-local.yml'
        loc_tpl.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        loc_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'env_file': [str(loc_sec / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(loc_bind), 'target': '/var/lib/postgresql/18/docker'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'env_file': [str(loc_sec / 'mega2.env')],
                },
            }
        }
        sm.atomic_write(loc_sec / 'deploy-local.compose.yml', json.dumps(loc_model))
        for extra in ([], ['--dry-run']):
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(loc_dep)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', return_value=json.dumps(loc_model)), \
                    self.assertRaisesRegex(sm.Refusal, '^INVALID_PG_ADDRESS$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={loc_tpl}',
                    *extra,
                ])

    def test_dl84_r42_codex_p2_versionless_tag_sole_pg18_bind_direct_pgdata(self):
        # Codex R42 P2: versionless image tag (postgres:alpine) with sole PG18 bind mounted directly
        # at /var/lib/postgresql/18/docker must resolve PGDATA from the running container, verify
        # longest matching mount and retained data, pin identity in WAL for crash-resume, and keep
        # offline/unverified storage closed with ROTATION_REQUIRED.
        sole_bind = self.root.parent / 'r42-pg18-sole-direct'
        sole_bind.mkdir()
        (sole_bind / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        dep = self.root.parents[2] / 'r42-codex-p2-alpine-direct'
        sec = dep / 'secrets' / 'beta'
        sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
        tpl = self.root.parent / 'r42-alpine-direct.yml'
        tpl.write_text('services:\n  postgres:\n    image: postgres:alpine\n', encoding='utf-8')
        sole_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:alpine',
                    'env_file': [str(sec / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(sole_bind), 'target': '/var/lib/postgresql/18/docker'}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'env_file': [str(sec / 'mega2.env')],
                },
            }
        }
        sm.atomic_write(sec / 'deploy-local.compose.yml', json.dumps(sole_model))

        # 1. Offline (no running container) must remain closed with ROTATION_REQUIRED.
        with patch.object(sm, 'quiet', return_value=''):
            self.assertFalse(sm.retained_pg_bind(sec, {'deployment.mode': 'megaui'}, model=sole_model))

        def offline_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(sole_model)
            if cmd[:2] == ['docker', 'ps']:
                return ''
            if cmd[:2] == ['docker', 'volume']:
                return ''
            raise AssertionError(cmd)

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=offline_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^(?:ROTATION_REQUIRED|CREDENTIAL_CONFLICT)$'):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--set', f'compose.file={tpl}',
            ])
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=offline_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
            sm.regenerate_project(sec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=sole_model)
        self.assertFalse((sec / sm.WAL).exists())

        # 2. Running container reporting matching PGDATA=/var/lib/postgresql/18/docker resolves, pins, rotates, and resumes.
        st = {'pw': 'old', 'alters': 0}

        def live_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(sole_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-alp-direct\n'
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(sole_bind), 'Destination': '/var/lib/postgresql/18/docker'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:alpine'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw = payload.splitlines()[0] if payload else ''
                if pw != st['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'ALTER ROLE' in payload:
                    st['alters'] += 1
                    st['pw'] = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                    return ''
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                return ''
            raise AssertionError(cmd)

        with patch.object(sm, 'quiet', side_effect=live_quiet):
            self.assertTrue(sm.retained_pg_bind(sec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=sole_model))

        orig_pub = sm.publish
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=live_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')):
            with self.assertRaises(InterruptedError):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={tpl}',
                ])
        self.assertEqual(st['alters'], 1)
        wal_doc = json.loads((sec / sm.WAL).read_text(encoding='utf-8'))
        self.assertEqual(wal_doc['pg_bind']['source'], os.path.realpath(sole_bind))
        self.assertEqual(wal_doc['pg_bind']['target'], '/var/lib/postgresql/18/docker')
        self.assertEqual(wal_doc['pg_bind']['pgdata'], '/var/lib/postgresql/18/docker')

        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=live_quiet), \
                patch.object(sm, 'publish', orig_pub):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
        self.assertEqual(st['alters'], 1)
        self.assertFalse((sec / sm.WAL).exists())
        self.assertEqual(sm.read_env(sec / 'postgres.env')['POSTGRES_PASSWORD'], st['pw'])

        # 3. Claude R42 P2-3: offline resume pins WAL pg_bind.pgdata hint and fails with PROBE_FAILED
        # (not ROTATION_TARGET_CHANGED) while leaving WAL bytes unchanged.
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=live_quiet), \
                patch.object(sm, 'publish', side_effect=InterruptedError('crash for offline resume')):
            with self.assertRaises(InterruptedError):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={tpl}',
                ])
        wal_off_before = (sec / sm.WAL).read_bytes()
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=offline_quiet), \
                self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
        self.assertEqual((sec / sm.WAL).read_bytes(), wal_off_before)
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=live_quiet), \
                patch.object(sm, 'publish', orig_pub):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
        self.assertFalse((sec / sm.WAL).exists())

        # 4. Claude R42 P2-2: _resolve_live_pg_pgdata multi-container refusal (fresh & dry-run),
        # live container without PGDATA env (image-tag fallback), and project-label filtering.
        def multi_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(sole_model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-1\npg-2\n'
            return live_quiet(cmd, payload, env)

        for extra in ([], ['--dry-run']):
            with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=multi_quiet), \
                    self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                    '--set', f'compose.file={tpl}',
                    *extra,
                ])

        def tag_fallback_and_proj_filter_quiet(cmd, payload='', env=None):
            if cmd[:2] == ['docker', 'ps']:
                if 'label=com.docker.compose.project=beta' not in cmd:
                    return 'pg-alp-direct\npg-other-project\n'
                return 'pg-alp-direct\n'
            if cmd[:2] == ['docker', 'inspect'] and '{{json .Config.Env}}' in cmd:
                return json.dumps([])
            if cmd[:2] == ['docker', 'inspect'] and '{{.Config.Image}}' in cmd:
                return 'postgres:18.7-alpine3.24'
            return live_quiet(cmd, payload, env)

        with patch.object(sm, 'quiet', side_effect=tag_fallback_and_proj_filter_quiet):
            self.assertEqual(sm._resolve_live_pg_pgdata('beta'), '/var/lib/postgresql/18/docker')
            self.assertTrue(sm.retained_pg_bind(sec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=sole_model))
        with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=tag_fallback_and_proj_filter_quiet):
            sm.cli([
                '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                '--set', f'compose.file={tpl}',
            ])

        # 5. Codex R42 P2-1: nested parent named volume (/var/lib/postgresql) must never hide
        # a child PG18 host bind (/var/lib/postgresql/18/docker) on versionless postgres:alpine
        # in either mount order, while keeping offline refusal and crash-resume intact.
        parent_vol_entry = {'type': 'volume', 'source': 'pgparent', 'target': '/var/lib/postgresql'}
        child_bind_entry = {'type': 'bind', 'source': str(sole_bind), 'target': '/var/lib/postgresql/18/docker'}
        for order_label, vol_list in (
            ('parent_then_child', [parent_vol_entry, child_bind_entry]),
            ('child_then_parent', [child_bind_entry, parent_vol_entry]),
        ):
            with self.subTest(mount_order=order_label):
                ndep = self.root.parents[2] / f'r42-nested-{order_label}'
                nsec = ndep / 'secrets' / 'beta'
                nsec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(nsec, mode='megaui', explicit_secrets={sm.PG: 'old'})
                nmodel = {
                    'services': {
                        'postgres': {
                            'image': 'postgres:alpine',
                            'env_file': [str(nsec / 'postgres.env')],
                            'volumes': vol_list,
                        },
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'env_file': [str(nsec / 'mega2.env')],
                        },
                    },
                    'volumes': {'pgparent': {}},
                }
                sm.atomic_write(nsec / 'deploy-local.compose.yml', json.dumps(nmodel))
                nst = {'pw': 'old', 'alters': 0}

                def n_offline_quiet(cmd, payload='', env=None, _m=nmodel):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return ''
                    if cmd[:2] == ['docker', 'volume']:
                        return ''
                    raise AssertionError(cmd)

                with patch.object(sm, 'quiet', side_effect=n_offline_quiet):
                    self.assertFalse(sm.retained_pg_bind(nsec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=nmodel))
                    self.assertEqual(sm._classify_pgdata_mount(nmodel, project='beta'), 'non_bind')
                    self.assertIsNone(sm._intended_pg_storage(nsec, {'deployment.project_name': 'beta'}, model=nmodel))
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ndep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=n_offline_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl}',
                    ])

                def n_live_quiet(cmd, payload='', env=None, _m=nmodel, _st=nst, _ns=nsec):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-alp-nested\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([
                                {'Type': 'volume', 'Name': 'pgparent', 'Destination': '/var/lib/postgresql'},
                                {'Type': 'bind', 'Source': str(sole_bind), 'Destination': '/var/lib/postgresql/18/docker'},
                            ])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:alpine'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw = payload.splitlines()[0] if payload else ''
                        if pw != _st['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'ALTER ROLE' in payload:
                            _st['alters'] += 1
                            _st['pw'] = json.loads((_ns / sm.WAL).read_text())['pending_new_secret']
                            return ''
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        return ''
                    raise AssertionError(cmd)

                with patch.object(sm, 'quiet', side_effect=n_live_quiet):
                    self.assertEqual(sm._classify_pgdata_mount(nmodel, project='beta'), 'retained_bind')
                    self.assertTrue(sm.retained_pg_bind(nsec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=nmodel))
                    n_int = sm._intended_pg_storage(nsec, {'deployment.project_name': 'beta'}, model=nmodel)
                    self.assertEqual(n_int['source'], os.path.realpath(sole_bind))
                    self.assertEqual(n_int['target'], '/var/lib/postgresql/18/docker')
                    self.assertEqual(n_int['pgdata'], '/var/lib/postgresql/18/docker')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ndep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=n_live_quiet), \
                        patch.object(sm, 'publish', side_effect=InterruptedError('nested crash')):
                    with self.assertRaises(InterruptedError):
                        sm.cli([
                            '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                            '--set', f'compose.file={tpl}',
                        ])
                self.assertEqual(nst['alters'], 1)
                n_wal = json.loads((nsec / sm.WAL).read_text(encoding='utf-8'))
                self.assertEqual(n_wal['pg_bind']['target'], '/var/lib/postgresql/18/docker')
                self.assertEqual(n_wal['pg_bind']['pgdata'], '/var/lib/postgresql/18/docker')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(ndep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=n_live_quiet), \
                        patch.object(sm, 'publish', orig_pub):
                    sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
                self.assertEqual(nst['alters'], 1)
                self.assertFalse((nsec / sm.WAL).exists())
                self.assertEqual(sm.read_env(nsec / 'postgres.env')['POSTGRES_PASSWORD'], nst['pw'])

        # 6. Codex R43 P2-1: sibling volume at /var/lib/postgresql/data must never hide
        # live PGDATA=/var/lib/postgresql/18/docker on versionless postgres:alpine
        # (both fresh rotation and recovery resume, plus offline refusal control).
        sib_entry = {'type': 'volume', 'source': 'legacy', 'target': '/var/lib/postgresql/data'}
        for order_label, vol_list in (
            ('sibling_then_bind', [sib_entry, child_bind_entry]),
            ('bind_then_sibling', [child_bind_entry, sib_entry]),
        ):
            with self.subTest(sibling_order=order_label):
                sdep = self.root.parents[2] / f'r44-sibling-{order_label}'
                ssec = sdep / 'secrets' / 'beta'
                ssec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(ssec, mode='megaui', explicit_secrets={sm.PG: 'old'})
                smodel = {
                    'services': {
                        'postgres': {
                            'image': 'postgres:alpine',
                            'env_file': [str(ssec / 'postgres.env')],
                            'volumes': vol_list,
                        },
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'env_file': [str(ssec / 'mega2.env')],
                        },
                    },
                    'volumes': {'legacy': {}},
                }
                sm.atomic_write(ssec / 'deploy-local.compose.yml', json.dumps(smodel))
                sst = {'pw': 'old', 'alters': 0}

                def s_offline_quiet(cmd, payload='', env=None, _m=smodel):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return ''
                    if cmd[:2] == ['docker', 'volume']:
                        return ''
                    raise AssertionError(cmd)

                with patch.object(sm, 'quiet', side_effect=s_offline_quiet):
                    self.assertEqual(sm._classify_pgdata_mount(smodel, {}, project='beta'), 'non_bind')
                    self.assertFalse(sm.retained_pg_bind(ssec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=smodel))
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(sdep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=s_offline_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli([
                        '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                        '--set', f'compose.file={tpl}',
                    ])

                def s_live_quiet(cmd, payload='', env=None, _m=smodel, _st=sst, _ss=ssec):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(_m)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-alp-sib\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([
                                {'Type': 'volume', 'Name': 'legacy', 'Destination': '/var/lib/postgresql/data'},
                                {'Type': 'bind', 'Source': str(sole_bind), 'Destination': '/var/lib/postgresql/18/docker'},
                            ])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:alpine'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw = payload.splitlines()[0] if payload else ''
                        if pw != _st['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'ALTER ROLE' in payload:
                            _st['alters'] += 1
                            _st['pw'] = json.loads((_ss / sm.WAL).read_text())['pending_new_secret']
                            return ''
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        return ''
                    raise AssertionError(cmd)

                with patch.object(sm, 'quiet', side_effect=s_live_quiet):
                    self.assertEqual(sm._classify_pgdata_mount(smodel, {}, project='beta'), 'retained_bind')
                    self.assertTrue(sm.retained_pg_bind(ssec, {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'}, model=smodel))
                    s_int = sm._intended_pg_storage(ssec, {'deployment.project_name': 'beta'}, model=smodel)
                    self.assertEqual(s_int['source'], os.path.realpath(sole_bind))
                    self.assertEqual(s_int['target'], '/var/lib/postgresql/18/docker')
                    self.assertEqual(s_int['pgdata'], '/var/lib/postgresql/18/docker')

                # Recovery hint alone (without live PGDATA resolution) also selects sibling bind mount.
                with patch.object(sm, 'quiet', side_effect=s_offline_quiet):
                    self.assertEqual(
                        sm._classify_pgdata_mount(smodel, {}, project='beta', pgdata_hint='/var/lib/postgresql/18/docker'),
                        'retained_bind',
                    )

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(sdep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=s_live_quiet), \
                        patch.object(sm, 'publish', side_effect=InterruptedError('sibling crash')):
                    with self.assertRaises(InterruptedError):
                        sm.cli([
                            '--non-interactive', '--regenerate-secrets', '-p', 'beta', '--mode=megaui',
                            '--set', f'compose.file={tpl}',
                        ])
                self.assertEqual(sst['alters'], 1)
                s_wal = json.loads((ssec / sm.WAL).read_text(encoding='utf-8'))
                self.assertEqual(s_wal['pg_bind']['target'], '/var/lib/postgresql/18/docker')
                self.assertEqual(s_wal['pg_bind']['pgdata'], '/var/lib/postgresql/18/docker')

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(sdep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=s_live_quiet), \
                        patch.object(sm, 'publish', orig_pub):
                    sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui'])
                self.assertEqual(sst['alters'], 1)
                self.assertFalse((ssec / sm.WAL).exists())
                self.assertEqual(sm.read_env(ssec / 'postgres.env')['POSTGRES_PASSWORD'], sst['pw'])

    def test_dl84_r45_local_pg_clears_inherited_pghostaddr_and_pins_project_slot(self):
        # Codex R44 P1: container Config.Env with PGHOSTADDR=192.0.2.10 must not divert psql
        # to a second PostgreSQL instance during fresh rotation or interrupted post-commit recovery.
        for recovery_case in (False, True):
            with self.subTest(recovery=recovery_case):
                dep = self.root.parents[2] / f'r45-pghostaddr-{int(recovery_case)}'
                sec = dep / 'secrets' / 'betahostaddr'
                sec.mkdir(parents=True, mode=0o700)
                bind_p = dep / 'pg-bind'
                (bind_p / '18' / 'docker').mkdir(parents=True)
                (bind_p / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
                old_pw = '11' * 32
                new_pw = '22' * 32
                sm.ensure_project_secrets(sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='127.0.0.1:25433')
                saved_model = {
                    'services': {
                        'postgres': {
                            'image': 'postgres:18.7-alpine3.24',
                            'ports': [{'host_ip': '127.0.0.1', 'published': '25433', 'target': 5432}],
                            'volumes': [{'type': 'bind', 'source': str(bind_p), 'target': '/var/lib/postgresql'}],
                        },
                        'mega2': {'network_mode': 'host', 'environment': {'MEGA_DATABASE__DB_URL': f'postgres://mega2:x@127.0.0.1:25433/mega2'}},
                    },
                    'volumes': {'pg': {}},
                }
                sm.write_model(
                    sec,
                    saved_model,
                    sm.ensure_project_secrets(sec, mode='storage-only', explicit_secrets={sm.PG: old_pw}, address='127.0.0.1:25433'),
                    {'deployment.mode': 'storage-only', 'deployment.platform': 'linux', 'ports.postgres': 25433},
                    check_project_label=False,
                )
                slots = {'project': old_pw, 'second': old_pw, 'alters_project': 0, 'alters_second': 0}

                def two_slot_quiet(cmd, payload='', env=None):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(saved_model)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-hostaddr-1\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker', 'PGHOSTADDR=192.0.2.10'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(bind_p), 'Destination': '/var/lib/postgresql'}])
                        if '{{json .NetworkSettings.Ports}}' in cmd:
                            return json.dumps({'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '25433'}]})
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        shell_script = cmd[6]
                        clears_pghostaddr = (
                            'unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSFILE PGSERVICE PGSERVICEFILE PGOPTIONS PGSSLMODE'
                            in shell_script
                            and 'export PGHOSTADDR="$PG_HOST"' in shell_script
                        )
                        if clears_pghostaddr:
                            unset_idx = shell_script.index('unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSFILE PGSERVICE PGSERVICEFILE PGOPTIONS PGSSLMODE')
                            export_idx = shell_script.index('export PGHOSTADDR="$PG_HOST"')
                            self.assertLess(unset_idx, export_idx)
                        target_slot = 'project' if clears_pghostaddr else 'second'
                        pass_val = payload.splitlines()[0] if payload else ''
                        if pass_val != slots[target_slot]:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        if 'ALTER ROLE' in payload:
                            slots[f'alters_{target_slot}'] += 1
                            slots[target_slot] = new_pw
                            return 'ALTER ROLE\n'
                        return ''
                    raise AssertionError(cmd)

                orig_pub = sm.publish
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm.secrets, 'token_hex', return_value=new_pw), \
                        patch.object(sm, 'quiet', side_effect=two_slot_quiet):
                    if recovery_case:
                        with patch.object(sm, 'publish', side_effect=RuntimeError('crash after alter')):
                            with self.assertRaisesRegex(RuntimeError, 'crash after alter'):
                                sm.cli([
                                    '--non-interactive', '-p', 'betahostaddr', '--mode=storage-only',
                                    '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_p}',
                                    '--set', 'deployment.platform=linux', '--set', 'ports.postgres=25433',
                                ])
                        self.assertEqual(slots['project'], new_pw)
                        self.assertEqual(slots['second'], old_pw)
                        self.assertTrue((sec / sm.WAL).exists())
                        with patch.object(sm, 'publish', orig_pub):
                            sm.cli(['--non-interactive', '-p', 'betahostaddr', '--mode=storage-only'])
                    else:
                        sm.cli([
                            '--non-interactive', '-p', 'betahostaddr', '--mode=storage-only',
                            '--regenerate-secrets', '--set', f'paths.postgres_dir={bind_p}',
                            '--set', 'deployment.platform=linux', '--set', 'ports.postgres=25433',
                        ])
                self.assertEqual(slots['project'], new_pw)
                self.assertEqual(slots['second'], old_pw)
                self.assertEqual(slots['alters_project'], 1)
                self.assertEqual(slots['alters_second'], 0)
                self.assertFalse((sec / sm.WAL).exists())
                self.assertEqual(sm.saved_values(sec)[sm.PG], new_pw)

    def test_dl84_r46_non_0600_marker_refuses_before_wal_and_alter_on_fresh_and_precommit_retry(self):
        # Codex R45 P1: strict 0600 pre-publication checks run before fresh WAL write or ALTER.
        marker = self.root / sm.GENERATION_FILE
        marker.chmod(0o644)
        with self.assertRaises(sm.Refusal) as caught:
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(caught.exception.code, 'UNSAFE_CREDENTIAL_FILE')
        self.assertEqual(self.pg.events.count('alter'), 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.pg.password, 'old')

        # Pre-commit retry with an existing WAL and 0644 marker also refuses before ALTER and preserves WAL.
        marker.chmod(0o600)

        def fail_before_alter(sql, pw):
            raise InterruptedError('crash before alter')

        with patch.object(self.pg, 'alter', side_effect=fail_before_alter):
            with self.assertRaises(InterruptedError):
                sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        wal_before = self.wal.read_bytes()
        marker.chmod(0o644)
        with self.assertRaises(sm.Refusal) as retry_caught:
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(retry_caught.exception.code, 'UNSAFE_CREDENTIAL_FILE')
        self.assertEqual(self.pg.events.count('alter'), 0)
        self.assertEqual(self.wal.read_bytes(), wal_before)
        self.assertEqual(self.pg.password, 'old')

    def test_dl84_r46_rollback_failed_blocks_fresh_rotation_but_allows_matching_wal_recovery(self):
        # Codex R45 P2: fresh rotation over unresolved rollback_failed=True refuses before WAL/ALTER;
        # matching existing WAL recovery over rollback_failed=True succeeds cleanly.
        marker = self.root / sm.GENERATION_FILE
        doc = json.loads(marker.read_text(encoding='utf-8'))
        doc.update(complete=False, rollback_failed=True)
        sm.atomic_write(marker, json.dumps(doc))
        self.assertFalse(sm.generation_complete(self.root, 'megaui'))
        with self.assertRaises(sm.Refusal) as caught:
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(caught.exception.code, 'ROLLBACK_FAILED')
        self.assertEqual(self.pg.events.count('alter'), 0)
        self.assertFalse(self.wal.exists())
        after_refusal = json.loads(marker.read_text(encoding='utf-8'))
        self.assertIs(after_refusal['complete'], False)
        self.assertIs(after_refusal['rollback_failed'], True)

        # Matching existing WAL recovery succeeds even when interrupted per-file publish left rollback_failed=True.
        doc_ok = json.loads(marker.read_text(encoding='utf-8'))
        doc_ok['complete'] = True
        doc_ok.pop('rollback_failed', None)
        sm.atomic_write(marker, json.dumps(doc_ok))
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        committed = self.pg.password
        interrupted_doc = json.loads(marker.read_text(encoding='utf-8'))
        interrupted_doc.update(complete=False, rollback_failed=True)
        sm.atomic_write(marker, json.dumps(interrupted_doc))
        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed)
        recovered_doc = json.loads(marker.read_text(encoding='utf-8'))
        self.assertIs(recovered_doc['complete'], True)
        self.assertNotIn('rollback_failed', recovered_doc)

    def test_dl84_r46_validate_saved_dsns_external_shapes_and_completed_generation_mode(self):
        # Claude R45 P2-1: table-driven check across all 6 external-DSN shapes in _validate_saved_dsns.
        shapes = [
            (
                'ext_single',
                False,
                {
                    'mega2.env': 'MEGA_DATABASE__DB_URL=postgres://mega2:extpw@pg.example.com:5432/mega2\n',
                    'megaui-next.env': 'DATABASE_URL=postgres://mega2:extpw@pg.example.com:5432/megaui\n',
                },
                True,
            ),
            (
                'ext_two_hosts',
                False,
                {
                    'mega2.env': 'MEGA_DATABASE__DB_URL=postgres://mega2:extpw@pg1.example.com:5432/mega2\n',
                    'megaui-next.env': 'DATABASE_URL=postgres://mega2:extpw@pg2.example.com:5432/megaui\n',
                },
                False,
            ),
            (
                'ext_plus_local',
                False,
                {
                    'mega2.env': 'MEGA_DATABASE__DB_URL=postgres://mega2:extpw@pg.example.com:5432/mega2\n',
                    'megaui-next.env': 'DATABASE_URL=postgres://mega2:extpw@127.0.0.1:5432/megaui\n',
                },
                False,
            ),
            (
                'ext_no_user',
                False,
                {
                    'mega2.env': 'MEGA_DATABASE__DB_URL=postgres://:extpw@pg.example.com:5432/mega2\n',
                },
                False,
            ),
            (
                'ext_wrong_scheme',
                False,
                {
                    'mega2.env': 'MEGA_DATABASE__DB_URL=mysql://mega2:extpw@pg.example.com:5432/mega2\n',
                },
                False,
            ),
            (
                'pgenv_nopw_remote',
                True,
                {
                    'postgres.env': 'POSTGRES_DB=mega2\n',
                    'mega2.env': 'MEGA_DATABASE__DB_URL=postgres://mega2:extpw@pg.example.com:5432/mega2\n',
                },
                False,
            ),
        ]
        for case_name, _has_pg, files_map, ok in shapes:
            with self.subTest(shape=case_name):
                s_root = self.root.parent / f'vsd-{case_name}'
                s_root.mkdir(mode=0o700, exist_ok=True)
                for fname, content in files_map.items():
                    sm.atomic_write(s_root / fname, content)
                if ok:
                    sm._validate_saved_dsns(s_root, {})
                else:
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm._validate_saved_dsns(s_root, {})

        # Claude R45 P2-2: _completed_generation_for_target returns False for complete local megaui
        # generation when queried with database.mode=external.
        self.assertTrue(sm.generation_complete(self.root, 'megaui'))
        self.assertFalse(
            sm._completed_generation_for_target(
                self.root,
                {'deployment.mode': 'megaui', 'database.mode': 'external'},
            )
        )

    def test_dl84_r47_pending_or_unverified_adopted_marker_refuses_fresh_rotation_but_preserves_wal_resume(self):
        # Codex R46 P1: fresh rotation without matching WAL must refuse interrupted/pending installation
        # markers (publication_pending, non-empty pending_compose_services, or incomplete adopted generation)
        # before WAL write/ALTER and preserve the original marker bytes, while matching-WAL resume still works.
        marker = self.root / sm.GENERATION_FILE
        base_doc = json.loads(marker.read_text(encoding='utf-8'))
        pending_cases = [
            (
                'publication_pending_and_services',
                dict(
                    base_doc,
                    complete=False,
                    adopted=True,
                    publication_pending=True,
                    pending_compose_services=['mega2', 'postgres', 'rustfs', 'megaui-next', 'megaui-collab'],
                ),
                'UNMANAGED_VOLUME',
            ),
            (
                'publication_pending_only',
                dict(base_doc, complete=False, publication_pending=True),
                'UNMANAGED_VOLUME',
            ),
            (
                'pending_compose_services_only',
                dict(base_doc, complete=False, pending_compose_services=['mega2', 'postgres']),
                'UNMANAGED_VOLUME',
            ),
            (
                'incomplete_adopted_unverified',
                dict(base_doc, complete=False, adopted=True),
                'UNMANAGED_VOLUME',
            ),
            (
                'rollback_failed_marker',
                dict(base_doc, complete=False, rollback_failed=True),
                'ROLLBACK_FAILED',
            ),
        ]
        bind_dir = self.root.parent / 'r48-dry-marker-bind'
        (bind_dir / '18' / 'docker').mkdir(parents=True)
        (bind_dir / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        tpl_path = self.root.parent / 'r48-dry-marker-compose.yml'
        tpl_path.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')
        cli_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(bind_dir), 'target': '/var/lib/postgresql'}],
                    'env_file': [{'path': str(self.root / 'postgres.env'), 'format': 'raw', 'required': True}],
                },
                'mega2': {
                    'image': 'genedna/mega2:latest',
                    'env_file': [{'path': str(self.root / 'mega2.env'), 'format': 'raw', 'required': True}],
                },
                'megaui-next': {
                    'image': 'genedna/megaui:latest',
                    'env_file': [{'path': str(self.root / 'megaui-next.env'), 'format': 'raw', 'required': True}],
                },
                'website-db-init': {
                    'image': 'genedna/megaui-db-init:latest',
                    'env_file': [{'path': str(self.root / 'website-db-init.env'), 'format': 'raw', 'required': True}],
                },
            }
        }
        sm.atomic_write(self.root / 'deploy-local.compose.yml', json.dumps(cli_model))

        def dry_cli_quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(cli_model)
            if cmd[:2] == ['docker', 'ps'] or cmd[:2] == ['docker', 'volume']:
                return ''
            raise AssertionError(f'unexpected quiet on dry-run marker refusal: {cmd}')

        for case_name, bad_doc, expected_code in pending_cases:
            with self.subTest(case=case_name):
                sm.atomic_write(marker, json.dumps(bad_doc))
                before = marker.read_bytes()
                with self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                    sm.rotate(self.root, 'mega2', self.pg, regenerate=True, dry_run=True, mode='megaui')
                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(self.root.parents[1])}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=dry_cli_quiet), \
                        self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                    sm.cli([
                        '--non-interactive', '--dry-run', '--regenerate-secrets',
                        '-p', 'beta', '--mode=megaui', '--set', 'deployment.platform=macos',
                        '--set', f'compose.file={tpl_path}',
                    ])
                with self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                    sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
                self.assertEqual(self.pg.events.count('alter'), 0)
                self.assertFalse(self.wal.exists())
                self.assertEqual(marker.read_bytes(), before)

        (self.root / 'deploy-local.compose.yml').unlink()

        # Matching-WAL resume over incomplete adopted marker (produced by rotation itself) still completes.
        sm.atomic_write(marker, json.dumps(dict(base_doc, complete=True, adopted=True)))
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertTrue(self.wal.exists())
        committed = self.pg.password
        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], committed)
        final_doc = json.loads(marker.read_text(encoding='utf-8'))
        self.assertIs(final_doc['complete'], True)
        self.assertTrue(final_doc.get('adopted'))

    def test_dl84_r47_local_rotation_validates_service_db_path_fresh_and_resume(self):
        # Codex R46 P2: local rotation must validate each service DSN's DB path against
        # EXPECTED_DB_BY_SERVICE_KEY before fresh ALTER and before resume publication (retaining WAL).
        next_env = self.root / 'megaui-next.env'
        sm.atomic_write(next_env, next_env.read_text(encoding='utf-8').replace('@postgres:5432/megaui', '@postgres:5432/mega2'))
        before_next = next_env.read_bytes()
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertEqual(self.pg.events.count('alter'), 0)
        self.assertFalse(self.wal.exists())
        self.assertEqual(next_env.read_bytes(), before_next)

        # Resume path with an existing WAL also refuses wrong DB path and preserves the WAL.
        sm.atomic_write(next_env, next_env.read_text(encoding='utf-8').replace('@postgres:5432/mega2', '@postgres:5432/megaui'))
        self.pg.crash = True
        with self.assertRaises(InterruptedError):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertTrue(self.wal.exists())
        wal_before = self.wal.read_bytes()
        sm.atomic_write(next_env, next_env.read_text(encoding='utf-8').replace('@postgres:5432/megaui', '@postgres:5432/mega2'))
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertTrue(self.wal.exists())
        self.assertEqual(self.wal.read_bytes(), wal_before)

        # Restoring the valid DB path lets resume finish cleanly and pass saved_values().
        sm.atomic_write(next_env, next_env.read_text(encoding='utf-8').replace('@postgres:5432/mega2', '@postgres:5432/megaui'))
        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)

        # Claude R47 P2-2: prefix-extended DB names on every mapped key and unmapped consumer pairs
        # must fail closed with CREDENTIAL_CONFLICT, 0 ALTERs, and no WAL.
        prefix_cases = [
            ('mega2.env', 'MEGA_DATABASE__DB_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/mega2_old'),
            ('mega2.env', 'MEGA_DATABASE__VIEWS_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/mega2_old'),
            ('megaui-next.env', 'DATABASE_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/megauix'),
            ('website-db-init.env', 'DATABASE_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/megauix'),
            ('website-db-init.env', 'DATABASE_ADMIN_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/postgres_old'),
            ('megaui-collab.env', 'DATABASE_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/megaui'),
            ('mega2.env', 'DATABASE_URL', f'postgres://mega2:{self.pg.password}@postgres:5432/mega2'),
        ]
        for fname, key, bad_dsn in prefix_cases:
            with self.subTest(fname=fname, key=key):
                target = self.root / fname
                orig_bytes = target.read_bytes()
                pairs = sm.read_env(target)
                pairs[key] = bad_dsn
                sm.atomic_write(target, ''.join(f'{k}={v}\n' for k, v in sorted(pairs.items())))
                alters_before = self.pg.events.count('alter')
                with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
                self.assertEqual(self.pg.events.count('alter'), alters_before)
                self.assertFalse(self.wal.exists())
                sm.atomic_write(target, orig_bytes)

    def test_dl84_r47_corrupt_non_json_marker_refuses_fresh_rotation(self):
        # Claude R46 P2-1 + R47 P2-1/P2-2: 0600 non-JSON and non-dict JSON markers ([], null, "x")
        # refuse UNMANAGED_VOLUME on both dry-run and live fresh rotation with 0 ALTERs and no WAL.
        marker = self.root / sm.GENERATION_FILE
        for bad_payload in ('{not json', '[]', 'null', '"x"'):
            with self.subTest(marker_payload=bad_payload):
                sm.atomic_write(marker, bad_payload)
                marker.chmod(0o600)
                before = marker.read_bytes()
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.rotate(self.root, 'mega2', self.pg, regenerate=True, dry_run=True, mode='megaui')
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.rotate(self.root, 'mega2', self.pg, regenerate=True, mode='megaui')
                self.assertEqual(self.pg.events.count('alter'), 0)
                self.assertFalse(self.wal.exists())
                self.assertEqual(marker.read_bytes(), before)

    def test_dl84_r47_precommit_wal_resume_over_rollback_failed_succeeds(self):
        # Claude R46 P2-2: crash before ALTER commits (pre-commit WAL) with rollback_failed=True
        # still allows matching WAL resume, commits ALTER once, and clears rollback_failed.
        marker = self.root / sm.GENERATION_FILE

        def crash_before_alter(sql, pw):
            raise InterruptedError('crash before alter')

        with patch.object(self.pg, 'alter', side_effect=crash_before_alter):
            with self.assertRaises(InterruptedError):
                sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertTrue(self.wal.exists())
        self.assertEqual(self.pg.events.count('alter'), 0)
        self.assertEqual(self.pg.password, 'old')

        doc = json.loads(marker.read_text(encoding='utf-8'))
        doc.update(complete=False, rollback_failed=True)
        sm.atomic_write(marker, json.dumps(doc))

        with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
            sm.rotate(self.root, 'mega2', self.pg, regenerate=True)
        self.assertEqual(self.pg.events.count('alter'), 1)
        self.assertFalse(self.wal.exists())
        self.assertEqual(sm.saved_values(self.root)[sm.PG], self.pg.password)
        recovered = json.loads(marker.read_text(encoding='utf-8'))
        self.assertIs(recovered['complete'], True)
        self.assertNotIn('rollback_failed', recovered)

    def test_dl84_r48_sole_parent_bind_resolves_unknown_live_pgdata_and_sibling_negative_control(self):
        # Codex R47 P2: versionless image without Compose PGDATA and sole parent bind B:/var/lib/postgresql
        # must resolve unknown PGDATA from live container / pgdata_hint before classifying B, check B/cluster/PG_VERSION,
        # complete rotation + WAL crash-resume, and refuse sibling-only negative control (B/sibling/PG_VERSION).
        bind_pos = self.root.parent / 'r48-sole-parent-cluster'
        (bind_pos / 'cluster').mkdir(parents=True)
        (bind_pos / 'cluster' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        dep = self.root.parents[2] / 'r48-sole-parent-pos'
        sec = dep / 'secrets' / 'beta'
        sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})

        def make_model(bind_path, sec_dir):
            return {
                'services': {
                    'postgres': {
                        'image': 'postgres:alpine',
                        'env_file': [str(sec_dir / 'postgres.env')],
                        'volumes': [{'type': 'bind', 'source': str(bind_path), 'target': '/var/lib/postgresql'}],
                    },
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'env_file': [str(sec_dir / 'mega2.env')],
                    },
                }
            }

        pos_model = make_model(bind_pos, sec)
        pos_values = {'deployment.mode': 'megaui', 'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_pos)}
        st_pos = {'pw': 'old', 'alters': 0}

        def make_live_quiet(model_obj, bind_path, st_obj, sec_dir, *, offline=False):
            def _quiet(cmd, payload='', env=None):
                if cmd[-3:] == ['config', '--format', 'json']:
                    return json.dumps(model_obj)
                if cmd[:2] == ['docker', 'ps']:
                    return '' if offline else 'pg-sole-parent\n'
                if cmd[:2] == ['docker', 'volume']:
                    return ''
                if cmd[:2] == ['docker', 'inspect']:
                    if '{{json .Config.Env}}' in cmd:
                        return json.dumps(['PGDATA=/var/lib/postgresql/cluster'])
                    if '{{json .Mounts}}' in cmd:
                        return json.dumps([{'Type': 'bind', 'Source': str(bind_path), 'Destination': '/var/lib/postgresql'}])
                    if '{{.Config.Image}}' in cmd:
                        return 'postgres:alpine'
                if cmd[:3] == ['docker', 'exec', '-i']:
                    pw = payload.splitlines()[0] if payload else ''
                    if pw != st_obj['pw']:
                        raise sm.Refusal('AUTH_REJECTED')
                    if 'ALTER ROLE' in payload:
                        st_obj['alters'] += 1
                        st_obj['pw'] = json.loads((sec_dir / sm.WAL).read_text())['pending_new_secret']
                        return ''
                    if 'SELECT current_user' in payload:
                        return 'mega2\n'
                    if 'pg_hba_file_rules' in payload:
                        return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                    return ''
                raise AssertionError(f'unexpected quiet: {cmd}')
            return _quiet

        # Offline with pgdata_hint classifies as retained_bind; live resolver also classifies as retained_bind.
        with patch.object(sm, 'quiet', side_effect=make_live_quiet(pos_model, bind_pos, st_pos, sec, offline=True)):
            self.assertEqual(
                sm._classify_pgdata_mount(pos_model, pos_values, project='beta', pgdata_hint='/var/lib/postgresql/cluster'),
                'retained_bind',
            )
        with patch.object(sm, 'quiet', side_effect=make_live_quiet(pos_model, bind_pos, st_pos, sec)):
            self.assertEqual(sm._classify_pgdata_mount(pos_model, pos_values, project='beta'), 'retained_bind')
            with patch.object(sm, 'publish', side_effect=InterruptedError('crash after alter')):
                with self.assertRaises(InterruptedError):
                    sm.regenerate_project(sec, pos_values, model=pos_model, saved_model=pos_model)
            self.assertEqual(st_pos['alters'], 1)
            wal_doc = json.loads((sec / sm.WAL).read_text(encoding='utf-8'))
            self.assertEqual(wal_doc['pg_bind']['pgdata'], '/var/lib/postgresql/cluster')
            with patch.object(sm.secrets, 'token_hex', side_effect=_guard_third_password):
                sm.regenerate_project(sec, pos_values, model=pos_model, saved_model=pos_model)
        self.assertEqual(st_pos['alters'], 1)
        self.assertFalse((sec / sm.WAL).exists())
        self.assertEqual(sm.saved_values(sec)[sm.PG], st_pos['pw'])

        # Sibling-only negative control: B/sibling/PG_VERSION exists, B/cluster does NOT -> empty_bind and ROTATION_REQUIRED.
        bind_sib = self.root.parent / 'r48-sole-parent-sibling-only'
        (bind_sib / 'sibling').mkdir(parents=True)
        (bind_sib / 'sibling' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        dep_sib = self.root.parents[2] / 'r48-sole-parent-sib'
        sec_sib = dep_sib / 'secrets' / 'beta'
        sec_sib.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec_sib, mode='megaui', explicit_secrets={sm.PG: 'old'})
        sib_model = make_model(bind_sib, sec_sib)
        sib_values = {'deployment.mode': 'megaui', 'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_sib)}
        st_sib = {'pw': 'old', 'alters': 0}
        with patch.object(sm, 'inspect_volumes', return_value=False), \
                patch.object(sm, 'quiet', side_effect=make_live_quiet(sib_model, bind_sib, st_sib, sec_sib)):
            self.assertEqual(sm._classify_pgdata_mount(sib_model, sib_values, project='beta'), 'empty_bind')
            self.assertEqual(
                sm._classify_pgdata_mount(sib_model, sib_values, project='beta', pgdata_hint='/var/lib/postgresql/cluster'),
                'empty_bind',
            )
            with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                sm.regenerate_project(sec_sib, sib_values, model=sib_model, saved_model=sib_model)
        self.assertEqual(st_sib['alters'], 0)
        self.assertFalse((sec_sib / sm.WAL).exists())

    def test_dl84_r49_known_pgdata_parent_bind_ignores_data_symlink(self):
        # Claude R48 P2-1: when PGDATA is known (versioned postgres:18.1 or explicit PGDATA),
        # unresolved_parent_bind must short-circuit on `not pgdata_known` so a sibling `data`
        # symlink under the parent bind is never inspected and live rotation succeeds.
        for variant in ('versioned_18_1', 'explicit_pgdata'):
            with self.subTest(variant=variant):
                bind_dir = self.root.parent / f'r49-known-pgdata-bind-{variant}'
                (bind_dir / '18' / 'docker').mkdir(parents=True)
                (bind_dir / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
                (bind_dir / 'data').symlink_to(bind_dir / '18' / 'docker')
                dep = self.root.parents[2] / f'r49-known-pgdata-dep-{variant}'
                sec = dep / 'secrets' / 'beta'
                sec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
                pg_svc = {
                    'image': 'postgres:18.1' if variant == 'versioned_18_1' else 'postgres:alpine',
                    'env_file': [str(sec / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(bind_dir), 'target': '/var/lib/postgresql'}],
                }
                if variant == 'explicit_pgdata':
                    pg_svc['environment'] = {'PGDATA': '/var/lib/postgresql/18/docker'}
                model = {
                    'services': {
                        'postgres': pg_svc,
                        'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(sec / 'mega2.env')]},
                    }
                }
                values = {'deployment.mode': 'megaui', 'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_dir)}
                st = {'pw': 'old', 'alters': 0}

                def _quiet(cmd, payload='', env=None):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(model)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-known-bind\n'
                    if cmd[:2] == ['docker', 'volume']:
                        return ''
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(bind_dir), 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return pg_svc['image']
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw = payload.splitlines()[0] if payload else ''
                        if pw != st['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'ALTER ROLE' in payload:
                            st['alters'] += 1
                            st['pw'] = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                            return ''
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'pg_hba_file_rules' in payload:
                            return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                        return ''
                    raise AssertionError(f'unexpected quiet: {cmd}')

                with patch.object(sm, 'quiet', side_effect=_quiet):
                    self.assertEqual(sm._classify_pgdata_mount(model, values, project='beta'), 'retained_bind')
                    sm.regenerate_project(sec, values, model=model, saved_model=model)
                self.assertEqual(st['alters'], 1)
                self.assertEqual(sm.saved_values(sec)[sm.PG], st['pw'])

    def test_dl84_r49_legacy_data_subdir_offline_and_two_containers_probe_failed(self):
        # Claude R48 P2-2: legacy postgres:alpine + B/data/PG_VERSION layout must classify as
        # retained_bind via the data/ heuristic and refuse PROBE_FAILED when offline or with 2 containers.
        bind_data = self.root.parent / 'r49-alpine-data-bind'
        (bind_data / 'data').mkdir(parents=True)
        (bind_data / 'data' / 'PG_VERSION').write_text('17\n', encoding='utf-8')
        for layout_state, ps_out in (('offline', ''), ('two_containers', 'pg-1\npg-2\n')):
            with self.subTest(layout_state=layout_state):
                dep = self.root.parents[2] / f'r49-data-heuristic-{layout_state}'
                sec = dep / 'secrets' / 'beta'
                sec.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
                model = {
                    'services': {
                        'postgres': {
                            'image': 'postgres:alpine',
                            'env_file': [str(sec / 'postgres.env')],
                            'volumes': [{'type': 'bind', 'source': str(bind_data), 'target': '/var/lib/postgresql'}],
                        },
                        'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(sec / 'mega2.env')]},
                    }
                }
                values = {'deployment.mode': 'megaui', 'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_data)}

                def _quiet(cmd, payload='', env=None):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(model)
                    if cmd[:2] == ['docker', 'ps']:
                        return ps_out
                    if cmd[:2] == ['docker', 'volume']:
                        return ''
                    raise AssertionError(f'unexpected quiet: {cmd}')

                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=_quiet):
                    self.assertEqual(sm._classify_pgdata_mount(model, values, project='beta'), 'retained_bind')
                    with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                        sm.regenerate_project(sec, values, model=model, saved_model=model)
                self.assertFalse((sec / sm.WAL).exists())

    def test_dl84_r49_incomplete_non_adopted_marker_and_vsd_local_fallback_db(self):
        # Claude R48 P2-3: non-adopted complete=False marker without pending flags rotates cleanly,
        # and _validate_saved_dsns local fallback branch enforces database=expected_db.
        bind_inc = self.root.parent / 'r49-incomplete-non-adopted-bind'
        (bind_inc / '18' / 'docker').mkdir(parents=True)
        (bind_inc / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        dep = self.root.parents[2] / 'r49-incomplete-non-adopted'
        sec = dep / 'secrets' / 'beta'
        sec.mkdir(parents=True, mode=0o700)
        sm.ensure_project_secrets(sec, mode='megaui', explicit_secrets={sm.PG: 'old'})
        marker = sec / sm.GENERATION_FILE
        base_doc = json.loads(marker.read_text(encoding='utf-8'))
        sm.atomic_write(marker, json.dumps({'version': 1, 'complete': False, 'files': base_doc['files']}) + '\n')
        model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'env_file': [str(sec / 'postgres.env')],
                    'volumes': [{'type': 'bind', 'source': str(bind_inc), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'image': 'genedna/mega2:latest', 'env_file': [str(sec / 'mega2.env')]},
            }
        }
        values = {'deployment.mode': 'megaui', 'deployment.project_name': 'beta', 'paths.postgres_dir': str(bind_inc)}
        st = {'pw': 'old', 'alters': 0}

        def _quiet(cmd, payload='', env=None):
            if cmd[-3:] == ['config', '--format', 'json']:
                return json.dumps(model)
            if cmd[:2] == ['docker', 'ps']:
                return 'pg-inc\n'
            if cmd[:2] == ['docker', 'volume']:
                return ''
            if cmd[:2] == ['docker', 'inspect']:
                if '{{json .Config.Env}}' in cmd:
                    return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                if '{{json .Mounts}}' in cmd:
                    return json.dumps([{'Type': 'bind', 'Source': str(bind_inc), 'Destination': '/var/lib/postgresql'}])
                if '{{.Config.Image}}' in cmd:
                    return 'postgres:18.7-alpine3.24'
            if cmd[:3] == ['docker', 'exec', '-i']:
                pw = payload.splitlines()[0] if payload else ''
                if pw != st['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                if 'ALTER ROLE' in payload:
                    st['alters'] += 1
                    st['pw'] = json.loads((sec / sm.WAL).read_text())['pending_new_secret']
                    return ''
                if 'SELECT current_user' in payload:
                    return 'mega2\n'
                if 'pg_hba_file_rules' in payload:
                    return json.dumps([{'type': 'host', 'auth_method': 'scram-sha-256', 'database': ['all'], 'user_name': ['all']}]) + '\n'
                return ''
            raise AssertionError(f'unexpected quiet: {cmd}')

        with patch.object(sm, 'quiet', side_effect=_quiet):
            sm.regenerate_project(sec, values, model=model, saved_model=model)
        self.assertEqual(st['alters'], 1)
        self.assertEqual(sm.saved_values(sec)[sm.PG], st['pw'])
        self.assertIs(json.loads(marker.read_text(encoding='utf-8'))['complete'], True)

        # s26_vsd_no_db: local fallback branch in _validate_saved_dsns (expected_ports is None and no published_ports)
        # must reject wrong database against expected_db.
        vsd_root = self.root.parent / 'r49-vsd-local-fallback'
        vsd_root.mkdir(mode=0o700, exist_ok=True)
        sm.atomic_write(vsd_root / 'postgres.env', 'POSTGRES_PASSWORD=pw\n')
        sm.atomic_write(vsd_root / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:pw@postgres:5432/megaui\n')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm._validate_saved_dsns(vsd_root, {sm.PG: 'pw'})

    def test_dl84_r50_unbound_local_wal_without_saved_compose_refuses_pre_and_post_commit(self):
        # Codex R50 P1: local WAL recovery without saved Compose / explicit override and without
        # pg_bind (or with malformed pg_bind) must fail closed before any docker exec / ALTER,
        # preserving WAL and .env files in both pre-alter and post-commit stages.
        targets = sm.rotation_targets(self.root, 'mega2', None)
        pending_new = 'cd' * 32
        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}
        self.assertFalse((self.root / 'deploy-local.compose.yml').exists())

        for stage_case, initial_pw in (('pre_alter', 'old'), ('post_commit', pending_new)):
            with self.subTest(stage=stage_case):
                state_b = {'pw': initial_pw, 'alters': 0, 'exec_calls': 0}

                def auth_quiet(cmd, payload='', env=None):
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-cid-b\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/data'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'volume', 'Name': 'B', 'Source': '/var/lib/docker/volumes/B/_data', 'Destination': '/var/lib/postgresql/data'}])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24\n'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        state_b['exec_calls'] += 1
                        pw, sql = payload.split('\n', 1)
                        if sql.startswith('ALTER ROLE'):
                            if pw != state_b['pw']:
                                raise sm.Refusal('AUTH_REJECTED')
                            state_b['pw'] = pending_new
                            state_b['alters'] += 1
                            return ''
                        if pw != state_b['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        return 'mega2\n'
                    raise AssertionError(cmd)

                sm.atomic_write(self.wal, json.dumps({
                    'role': 'mega2',
                    'external': None,
                    'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
                    'stage': 'pre-alter',
                    'tx_id': '02' * 16,
                    'pending_new_secret': pending_new,
                    'local_endpoint': 'postgres:5432',
                }, sort_keys=True))
                wal_before = self.wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=auth_quiet):
                    with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                        sm.cli([
                            '--non-interactive', '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(self.root.parents[1]),
                        ])
                    with self.assertRaisesRegex(sm.Refusal, '^ROTATION_TARGET_CHANGED$'):
                        sm.cli([
                            '--non-interactive', '--dry-run', '--regenerate-secrets',
                            '-p', 'beta', '--mode=megaui',
                            '--deploy-dir', str(self.root.parents[1]),
                        ])
                self.assertEqual(state_b['exec_calls'], 0)
                self.assertEqual(state_b['alters'], 0)
                self.assertEqual(state_b['pw'], initial_pw)
                self.assertEqual(self.wal.read_bytes(), wal_before)
                self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

        # Malformed pg_bind also fails closed with INVALID_ROTATION_RECORD before any exec.
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '03' * 16,
            'pending_new_secret': pending_new,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {'target': '/var/lib/postgresql/data'},
        }, sort_keys=True))
        with patch.object(sm, 'quiet', side_effect=AssertionError('must refuse malformed pg_bind before docker')), \
                self.assertRaisesRegex(sm.Refusal, '^INVALID_ROTATION_RECORD$'):
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])

    def test_dl84_r50_template_free_retained_bind_dry_run_checks_fresh_generation_marker(self):
        # Codex R50 P2: template-free retained-bind --dry-run --regenerate-secrets (no saved
        # deploy-local.compose.yml, no compose.file, no platform templates) must run
        # _preflight_fresh_generation_marker before returning early.
        bind_dir = self.root.parent / 'r50-tplfree-bind'
        (bind_dir / '18' / 'docker').mkdir(parents=True)
        (bind_dir / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
        marker = self.root / sm.GENERATION_FILE
        base_doc = json.loads(marker.read_text(encoding='utf-8'))
        self.assertFalse((self.root / 'deploy-local.compose.yml').exists())
        deploy_root = self.root.parents[1]
        self.assertFalse((deploy_root / 'deploy-state.json').exists())

        for case_name, bad_doc, expected_code in (
            ('rollback_failed_marker', dict(base_doc, complete=False, rollback_failed=True), 'ROLLBACK_FAILED'),
            ('publication_pending_only', dict(base_doc, complete=False, publication_pending=True), 'UNMANAGED_VOLUME'),
            ('incomplete_adopted_unverified', dict(base_doc, complete=False, adopted=True), 'UNMANAGED_VOLUME'),
        ):
            for with_prior_state in (False, True):
                with self.subTest(case=case_name, with_prior_state=with_prior_state):
                    state_path = deploy_root / 'deploy-state.json'
                    if with_prior_state:
                        state_path.write_text(
                            json.dumps({'schema_version': 1, 'values': {
                                'deployment.project_name': 'beta',
                                'deployment.mode': 'megaui',
                                'paths.postgres_dir': str(bind_dir),
                            }}),
                            encoding='utf-8',
                        )
                    else:
                        state_path.unlink(missing_ok=True)
                    sm.atomic_write(marker, json.dumps(bad_doc))
                    before = marker.read_bytes()
                    with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(deploy_root)}, clear=False), \
                            patch.object(sm, 'quiet', side_effect=AssertionError('template-free dry-run must refuse before docker')), \
                            self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                        sm.cli([
                            '--non-interactive', '--dry-run', '--regenerate-secrets',
                            '-p', 'beta', '--mode=megaui',
                            '--set', f'paths.postgres_dir={bind_dir}',
                        ])
                    self.assertEqual(marker.read_bytes(), before)

    def test_dl84_r50_validate_saved_dsns_address_and_mixed_loopback_ports(self):
        # Claude R50 P2-1: pin _validate_saved_dsns local fallback address= check (s29_vsd_fallback_noaddr)
        # and mixed loopback port collection (s29_vsd_loopback_outer).
        root_addr = self.root.parent / 'r50-vsd-addr'
        root_addr.mkdir(mode=0o700, exist_ok=True)
        sm.atomic_write(root_addr / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:pw@postgres:5432/mega2\n')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm._validate_saved_dsns(root_addr, {sm.PG: 'pw'}, address='postgres:5433')

        root_ports = self.root.parent / 'r50-vsd-mixed-ports'
        root_ports.mkdir(mode=0o700, exist_ok=True)
        sm.atomic_write(root_ports / 'postgres.env', 'POSTGRES_PASSWORD=pw\n')
        sm.atomic_write(root_ports / 'mega2.env', 'MEGA_DATABASE__DB_URL=postgres://mega2:pw@127.0.0.1:5432/mega2\n')
        sm.atomic_write(root_ports / 'megaui-next.env', 'DATABASE_URL=postgres://mega2:pw@localhost:5433/megaui\n')
        with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
            sm._validate_saved_dsns(root_ports, {sm.PG: 'pw'})

    def test_dl84_r50_unresolved_parent_bind_conjuncts_and_live_order(self):
        # Claude R50 P2-2: pin individual conjuncts of unresolved_parent_bind and live-before-hint order.
        pop_parent = self.root.parent / 'r50-upb-pop'
        pop_parent.mkdir(mode=0o700, exist_ok=True)
        (pop_parent / 'marker').write_text('opaque-dir\n', encoding='utf-8')
        empty_parent = self.root.parent / 'r50-upb-empty'
        empty_parent.mkdir(mode=0o700, exist_ok=True)
        sub_parent = self.root.parent / 'r50-upb-sub'
        (sub_parent / 'data').mkdir(parents=True, mode=0o700)
        (sub_parent / 'data' / 'PG_VERSION').write_text('17\n', encoding='utf-8')

        # 1. Two-mount parent bind, named-volume parent mount, target == pgdata_env, non-retained bind,
        # and subdir-retained bind each skip live docker inspect Config.Env probing.
        no_inspect_cases = (
            ('two_mounts', {'image': 'postgres', 'volumes': [
                {'type': 'bind', 'source': str(pop_parent), 'target': '/var/lib/postgresql'},
                {'type': 'bind', 'source': str(pop_parent), 'target': '/var/lib/postgresql'},
            ]}),
            ('named_volume_parent', {'image': 'postgres', 'volumes': [
                {'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'},
            ]}),
            ('target_equals_pgdata', {'image': 'postgres', 'volumes': [
                {'type': 'bind', 'source': str(pop_parent), 'target': '/var/lib/postgresql/data'},
            ]}),
            ('empty_parent_bind', {'image': 'postgres', 'volumes': [
                {'type': 'bind', 'source': str(empty_parent), 'target': '/var/lib/postgresql'},
            ]}),
            ('retained_subdir_bind', {'image': 'postgres', 'volumes': [
                {'type': 'bind', 'source': str(sub_parent), 'target': '/var/lib/postgresql'},
            ]}),
        )
        for case_name, pg_svc in no_inspect_cases:
            with self.subTest(conjunct=case_name):
                with patch.object(sm, '_resolve_live_pg_pgdata', side_effect=AssertionError(f'unexpected live probe for {case_name}')):
                    pg_env, _exp, _known, mounts = sm._resolve_pgdata_mounts(pg_svc, project='beta', pgdata_hint=None)
                self.assertEqual(pg_env, '/var/lib/postgresql/data')
                self.assertTrue(len(mounts) >= 1)

        # 2. Unresolved populated opaque parent bind triggers live probe, and live PGDATA wins over pgdata_hint.
        opaque_svc = {'image': 'postgres', 'volumes': [
            {'type': 'bind', 'source': str(pop_parent), 'target': '/var/lib/postgresql'},
        ]}
        with patch.object(sm, '_resolve_live_pg_pgdata', return_value='/var/lib/postgresql/live-pg') as live_mock:
            pg_env, _exp, known, _mounts = sm._resolve_pgdata_mounts(
                opaque_svc, project='beta', pgdata_hint='/var/lib/postgresql/hint-pg'
            )
        live_mock.assert_called_once_with('beta')
        self.assertTrue(known)
        self.assertEqual(pg_env, '/var/lib/postgresql/live-pg')

    def test_dl84_r51_incomplete_pg_bind_journal_refuses_pre_and_post_commit(self):
        # Codex R50 P1 + Claude R50 P2-3: source-only, missing-PGDATA, missing-target, and
        # PGDATA-outside-target pg_bind journals must refuse INVALID_ROTATION_RECORD with zero
        # DB calls, zero docker probes, unchanged files, and retained WAL on both pre-alter and post-commit sides.
        parent_b = self.root.parent / 'r51-sibling-parent-b'
        for ver in ('17', '18'):
            (parent_b / ver / 'docker').mkdir(parents=True)
            (parent_b / ver / 'docker' / 'PG_VERSION').write_text(f'{ver}\n', encoding='utf-8')
        targets = sm.rotation_targets(self.root, 'mega2', None)
        pending_new = 'cd' * 32
        before_envs = {p.name: p.read_bytes() for p in self.root.glob('*.env')}

        bad_binds = (
            ('source_only', {'source': str(parent_b)}),
            ('missing_pgdata', {'source': str(parent_b), 'target': '/var/lib/postgresql'}),
            ('missing_target', {'source': str(parent_b), 'pgdata': '/var/lib/postgresql/18/docker'}),
            ('pgdata_outside_target', {'source': str(parent_b), 'target': '/var/lib/postgresql', 'pgdata': '/srv/pg18'}),
            ('pg_bind_null', None),
            ('pg_bind_list', []),
            ('pgdata_non_string', {'source': str(parent_b), 'target': '/var/lib/postgresql', 'pgdata': 5}),
            ('relative_source', {'source': parent_b.name, 'target': '/var/lib/postgresql', 'pgdata': '/var/lib/postgresql/18/docker'}),
            ('pgdata_parent_of_target', {'source': str(parent_b), 'target': '/var/lib/postgresql', 'pgdata': '/var/lib'}),
        )
        for stage_case, initial_pw in (('pre_alter', 'old'), ('post_commit', pending_new)):
            for bind_label, bad_pg_bind in bad_binds:
                with self.subTest(stage=stage_case, bind_case=bind_label):
                    state_b = {'pw': initial_pw, 'alters': 0, 'exec_calls': 0}

                    def auth_quiet(cmd, payload='', env=None):
                        if cmd[:2] == ['docker', 'ps']:
                            return 'pg-cid-b\n'
                        if cmd[:2] == ['docker', 'inspect']:
                            if '{{json .Config.Env}}' in cmd:
                                return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                            if '{{json .Mounts}}' in cmd:
                                return json.dumps([{'Type': 'bind', 'Source': str(parent_b), 'Destination': '/var/lib/postgresql'}])
                            if '{{.Config.Image}}' in cmd:
                                return 'postgres:18.7-alpine3.24\n'
                        if cmd[:3] == ['docker', 'exec', '-i']:
                            state_b['exec_calls'] += 1
                            return 'mega2\n'
                        raise AssertionError(cmd)

                    sm.atomic_write(self.wal, json.dumps({
                        'role': 'mega2',
                        'external': None,
                        'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
                        'stage': 'pre-alter',
                        'tx_id': '05' * 16,
                        'pending_new_secret': pending_new,
                        'local_endpoint': 'postgres:5432',
                        'pg_bind': bad_pg_bind,
                    }, sort_keys=True))
                    wal_before = self.wal.read_bytes()
                    orig_cwd = os.getcwd()
                    try:
                        if bind_label == 'relative_source':
                            os.chdir(parent_b.parent)
                        with patch.object(sm, 'inspect_volumes', return_value=False), \
                                patch.object(sm, 'quiet', side_effect=auth_quiet), \
                                self.assertRaisesRegex(sm.Refusal, '^INVALID_ROTATION_RECORD$'):
                            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])
                    finally:
                        os.chdir(orig_cwd)
                    self.assertEqual(state_b['exec_calls'], 0)
                    self.assertEqual(state_b['alters'], 0)
                    self.assertEqual(self.wal.read_bytes(), wal_before)
                    self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

            # Complete pg_bind targeting sibling 17/docker must refuse CREDENTIAL_CONFLICT when live container runs 18/docker.
            with self.subTest(stage=stage_case, bind_case='sibling_17_vs_live_18'):
                state_sib = {'pw': initial_pw, 'alters': 0}

                def sib_quiet(cmd, payload='', env=None):
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-cid-b\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(parent_b), 'Destination': '/var/lib/postgresql'}])
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24\n'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        pw, sql = payload.split('\n', 1)
                        if sql.startswith('ALTER ROLE'):
                            state_sib['alters'] += 1
                            return ''
                        if pw != state_sib['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        return 'mega2\n'
                    raise AssertionError(cmd)

                sm.atomic_write(self.wal, json.dumps({
                    'role': 'mega2',
                    'external': None,
                    'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
                    'stage': 'pre-alter',
                    'tx_id': '06' * 16,
                    'pending_new_secret': pending_new,
                    'local_endpoint': 'postgres:5432',
                    'pg_bind': {
                        'source': str(parent_b),
                        'target': '/var/lib/postgresql',
                        'pgdata': '/var/lib/postgresql/17/docker',
                        'pgdata_explicit': True,
                    },
                }, sort_keys=True))
                wal_sib_before = self.wal.read_bytes()
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=sib_quiet), \
                        self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                    sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])
                self.assertEqual(state_sib['alters'], 0)
                self.assertEqual(self.wal.read_bytes(), wal_sib_before)
                self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('*.env')}, before_envs)

        # Claude R50 P2-3: even WITH a saved model containing an opaque parent bind, regenerate_project's
        # early pg_bind check refuses INVALID_ROTATION_RECORD with zero docker probes.
        opaque_saved_model = {
            'services': {
                'postgres': {
                    'image': 'postgres:18.7-alpine3.24',
                    'volumes': [{'type': 'bind', 'source': str(parent_b), 'target': '/var/lib/postgresql'}],
                },
                'mega2': {'image': 'mega2:1', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:old@postgres:5432/mega2'}},
            }
        }
        sm.atomic_write(self.wal, json.dumps({
            'role': 'mega2',
            'external': None,
            'old_secret_ref': sorted(f'{name}:{key}' for name, key in targets),
            'stage': 'pre-alter',
            'tx_id': '07' * 16,
            'pending_new_secret': pending_new,
            'local_endpoint': 'postgres:5432',
            'pg_bind': {'source': str(parent_b)},
        }, sort_keys=True))
        with patch.object(sm, 'quiet', side_effect=AssertionError('early pg_bind check must run before docker probes')), \
                self.assertRaisesRegex(sm.Refusal, '^INVALID_ROTATION_RECORD$'):
            sm.regenerate_project(
                self.root,
                {'deployment.mode': 'megaui', 'deployment.project_name': 'beta'},
                model=opaque_saved_model,
                saved_model=opaque_saved_model,
                address='postgres:5432',
            )
        self.wal.unlink(missing_ok=True)

    def test_dl84_r51_completed_generation_for_target_checks_local_dsn_consistency(self):
        # Codex R50 P2: _completed_generation_for_target and recovery-only cli() must refuse
        # CREDENTIAL_CONFLICT when mega2.env holds a stale password while postgres.env and complete
        # marker remain intact (even with no saved Compose file), and succeed on consistent generation.
        self.assertFalse((self.root / 'deploy-local.compose.yml').exists())
        self.assertFalse(self.wal.exists())
        orig_mega2 = (self.root / 'mega2.env').read_bytes()
        before_all = {p.name: p.read_bytes() for p in sorted(self.root.iterdir()) if p.name != 'install.lock'}

        # Positive control: consistent already-completed generation returns True and cli() is a no-op.
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must not call local_pg on completed no-op')):
            self.assertTrue(sm._completed_generation_for_target(self.root, {'deployment.mode': 'megaui'}))
            sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])
        self.assertEqual(
            {p.name: p.read_bytes() for p in sorted(self.root.iterdir()) if p.name != 'install.lock'},
            before_all,
        )

        # Mutate mega2.env password to stale while postgres.env and .generation.json remain intact.
        sm.atomic_write(self.root / 'mega2.env', orig_mega2.decode('utf-8').replace('mega2:old@', 'mega2:stale@'))
        stale_snapshot = {p.name: p.read_bytes() for p in sorted(self.root.iterdir()) if p.name != 'install.lock'}
        with patch.object(sm, 'local_pg', side_effect=AssertionError('must refuse before local_pg / ALTER')):
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._completed_generation_for_target(self.root, {'deployment.mode': 'megaui'})
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.cli(['--non-interactive', '-p', 'beta', '--mode=megaui', '--deploy-dir', str(self.root.parents[1])])
        self.assertEqual(
            {p.name: p.read_bytes() for p in sorted(self.root.iterdir()) if p.name != 'install.lock'},
            stale_snapshot,
        )

    def test_dl84_r51_pass_addr_and_loopback_ip_spellings(self):
        # Claude R50 P2-1 & P2-3:
        # 1. local_dsn_matches accepts loopback IP spellings (127.0.0.2, ::ffff:127.0.0.1) with localhost/127.0.0.1 DSNs.
        for addr in ('127.0.0.2:15433', '[::ffff:127.0.0.1]:15433'):
            for dsn_host in ('localhost', '127.0.0.1'):
                self.assertTrue(
                    sm.local_dsn_matches(f'postgres://mega2:pw@{dsn_host}:15433/mega2', 'pw', address=addr, database='mega2'),
                    (addr, dsn_host),
                )

        # 2. Both _validate_saved_dsns and finalize_staged with published PG 127.0.0.1:15433 refuse
        #    address='postgres:5432' when mega2.env uses loopback @localhost:15433 or @127.0.0.1:15433,
        #    while accepting @postgres:5432 and accepting loopback addresses 127.0.0.2 / [::ffff:127.0.0.1].
        root = self.root.parent / 'r51-pass-addr'
        root.mkdir(mode=0o700)
        svcs = list(sm.CORE_SERVICES)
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
        model_path = self.root.parent / 'r51-pass-addr-model.json'
        model_path.write_text(json.dumps(model), encoding='utf-8')
        staged_compose = self.root.parent / 'r51-pass-addr-staged.json'
        stage_dir = self.root.parent / 'r51-pass-addr-stg'
        args = [str(root), 'storage-only', 'postgres:5432', 'create', '', '', str(model_path), str(staged_compose), str(stage_dir)]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            sm.stage_candidate(args)
            sm.commit_staged([*args, '--pending'])
        ovr_path = root / 'deploy-local.compose.yml'
        sm.atomic_write(ovr_path, staged_compose.read_text(encoding='utf-8'))

        # Positive control at postgres:5432.
        pg_pw = sm.read_env(root / 'postgres.env')['POSTGRES_PASSWORD']
        sm._validate_saved_dsns(root, {sm.PG: pg_pw}, address='postgres:5432')
        sm.finalize_staged([str(root), 'storage-only', str(ovr_path), 'postgres:5432'])

        # Rewrite mega2.env to @localhost:15433 and @127.0.0.1:15433 -> refused for postgres:5432, accepted for 127.0.0.2 / ::ffff:127.0.0.1.
        mega2_env = sm.read_env(root / 'mega2.env')
        for bad_host in ('localhost', '127.0.0.1'):
            mega2_env['MEGA_DATABASE__DB_URL'] = sm.pg_dsn(pg_pw, 'mega2', f'{bad_host}:15433')
            sm.atomic_write(root / 'mega2.env', ''.join(f'{k}={v}\n' for k, v in sorted(mega2_env.items())))
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm._validate_saved_dsns(root, {sm.PG: pg_pw}, address='postgres:5432')
            with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                sm.finalize_staged([str(root), 'storage-only', str(ovr_path), 'postgres:5432'])
            for ok_loop_addr in ('127.0.0.2:15433', '[::ffff:127.0.0.1]:15433'):
                sm._validate_saved_dsns(root, {sm.PG: pg_pw}, address=ok_loop_addr)
                sm.finalize_staged([str(root), 'storage-only', str(ovr_path), ok_loop_addr])

    def test_dl84_r53_cli_loopback_port_override_initial_and_recovery_ipv6_and_127_8(self):
        # Codex R52 P1: _resolve_cli_local_endpoint and sm.cli must handle explicit ports.postgres
        # overrides consistently across IPv6 loopback (::1 / [::1]) and 127.0.0.0/8 (127.0.0.2)
        # during both initial rotation and recovery (including without saved Compose), while keeping
        # internal postgres:5432 distinct.
        for label, host_ep, dsn_host, pub_ip in (
            ('ipv6_loopback', '::1:25433', '[::1]', '::1'),
            ('ipv4_alt_127_8', '127.0.0.2:25433', '127.0.0.2', '127.0.0.2'),
        ):
            with self.subTest(loopback_case=label):
                dep_dir = self.root.parents[2] / f'r53-loop-{label}'
                sec_dir = dep_dir / 'secrets' / 'betaloop'
                sec_dir.mkdir(parents=True, mode=0o700)
                bind_dir = dep_dir / 'pg-bind'
                (bind_dir / '18' / 'docker').mkdir(parents=True)
                (bind_dir / '18' / 'docker' / 'PG_VERSION').write_text('18\n', encoding='utf-8')
                tpl_file = dep_dir / 'loop.yml'
                tpl_file.write_text('services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n', encoding='utf-8')

                old_pw = '11' * 32
                new_pw = '22' * 32
                pend_pw = '33' * 32
                sm.ensure_project_secrets(sec_dir, mode='storage-only', explicit_secrets={sm.PG: old_pw})
                m2_env = sm.read_env(sec_dir / 'mega2.env')
                m2_env['MEGA_DATABASE__DB_URL'] = f'postgres://mega2:{old_pw}@{dsn_host}:25433/mega2'
                sm.atomic_write(sec_dir / 'mega2.env', ''.join(f'{k}={v}\n' for k, v in sorted(m2_env.items())))
                saved_doc = {
                    'services': {
                        'postgres': {
                            'image': 'postgres:18.7-alpine3.24',
                            'ports': [{'host_ip': pub_ip, 'published': '25433', 'target': 5432, 'protocol': 'tcp'}],
                            'env_file': [{'path': str(sec_dir / 'postgres.env'), 'format': 'raw', 'required': True}],
                            'volumes': [{'type': 'bind', 'source': str(bind_dir), 'target': '/var/lib/postgresql'}],
                        },
                        'rustfs': {
                            'image': 'rustfs/rustfs:1.0.7',
                            'env_file': [{'path': str(sec_dir / 'rustfs.env'), 'format': 'raw', 'required': True}],
                        },
                        'rustfs-init': {
                            'image': 'rustfs/rc:v0.1.38',
                            'env_file': [{'path': str(sec_dir / 'rustfs-init.env'), 'format': 'raw', 'required': True}],
                        },
                        'mega2': {
                            'image': 'genedna/mega2:latest',
                            'network_mode': 'host',
                            'env_file': [{'path': str(sec_dir / 'mega2.env'), 'format': 'raw', 'required': True}],
                        },
                    },
                    'volumes': {'pg_data': {}},
                }
                sm.atomic_write(sec_dir / 'deploy-local.compose.yml', json.dumps(saved_doc))
                state = {'pw': old_pw, 'next_pw': new_pw, 'alters': 0, 'exec_calls': 0}

                def loop_quiet(cmd, payload='', env=None):
                    if cmd[-3:] == ['config', '--format', 'json']:
                        return json.dumps(saved_doc)
                    if cmd[:2] == ['docker', 'ps']:
                        return 'pg-loop-1\n'
                    if cmd[:2] == ['docker', 'inspect']:
                        if '{{json .Config.Env}}' in cmd:
                            return json.dumps(['PGDATA=/var/lib/postgresql/18/docker'])
                        if '{{json .Mounts}}' in cmd:
                            return json.dumps([{'Type': 'bind', 'Source': str(bind_dir), 'Destination': '/var/lib/postgresql'}])
                        if '{{json .NetworkSettings.Ports}}' in cmd:
                            return json.dumps({'5432/tcp': [{'HostIp': pub_ip, 'HostPort': '25433'}]})
                        if '{{.Config.Image}}' in cmd:
                            return 'postgres:18.7-alpine3.24\n'
                    if cmd[:3] == ['docker', 'exec', '-i']:
                        state['exec_calls'] += 1
                        pw, sql = payload.split('\n', 1)
                        if pw != state['pw']:
                            raise sm.Refusal('AUTH_REJECTED')
                        if 'SELECT current_user' in payload:
                            return 'mega2\n'
                        if 'ALTER ROLE' in sql:
                            state['alters'] += 1
                            state['pw'] = state['next_pw']
                            return 'ALTER ROLE\n'
                        return ''
                    raise AssertionError(cmd)

                with patch.dict(os.environ, {'MEGA2_DEPLOY_DIR': str(dep_dir)}, clear=False), \
                        patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=loop_quiet):
                    # 1. Initial rotation with conflicting ports.postgres=25434 refuses CREDENTIAL_CONFLICT before DB access.
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli([
                            '--non-interactive', '-p', 'betaloop', '--mode=storage-only',
                            '--regenerate-secrets', '--set', 'ports.postgres=25434',
                        ])
                    self.assertEqual(state['exec_calls'], 0)

                    # 2. Initial rotation with matching ports.postgres=25433 succeeds.
                    with patch.object(sm.secrets, 'token_hex', return_value=new_pw):
                        sm.cli([
                            '--non-interactive', '-p', 'betaloop', '--mode=storage-only',
                            '--regenerate-secrets', '--set', 'ports.postgres=25433',
                        ])
                    self.assertEqual(state['alters'], 1)
                    self.assertEqual(sm.saved_values(sec_dir)[sm.PG], new_pw)

                    # 3. Recovery without saved Compose: conflicting ports.postgres=25434 refuses CREDENTIAL_CONFLICT
                    #    before backend access and retains WAL + files; matching ports.postgres=25433 completes.
                    (sec_dir / 'deploy-local.compose.yml').unlink()
                    wal_doc = {
                        'role': 'mega2',
                        'external': None,
                        'old_secret_ref': ['mega2.env:MEGA_DATABASE__DB_URL', 'postgres.env:POSTGRES_PASSWORD'],
                        'stage': 'pre-alter',
                        'tx_id': '9a' * 16,
                        'pending_new_secret': pend_pw,
                        'local_endpoint': host_ep,
                        'pg_bind': {
                            'source': os.path.realpath(bind_dir),
                            'target': '/var/lib/postgresql',
                            'pgdata': '/var/lib/postgresql/18/docker',
                            'pgdata_explicit': False,
                        },
                    }
                    sm.atomic_write(sec_dir / sm.WAL, json.dumps(wal_doc, sort_keys=True))
                    (dep_dir / 'deploy-state.json').write_text(
                        json.dumps({'schema_version': 1, 'values': {
                            'deployment.project_name': 'betaloop',
                            'compose.file': str(tpl_file),
                            'paths.postgres_dir': str(bind_dir),
                            'ports.postgres': 25433,
                        }}),
                        encoding='utf-8',
                    )
                    wal_before = (sec_dir / sm.WAL).read_bytes()
                    exec_before = state['exec_calls']
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm.cli([
                            '--non-interactive', '-p', 'betaloop', '--mode=storage-only',
                            '--set', 'ports.postgres=25434',
                        ])
                    self.assertEqual(state['exec_calls'], exec_before)
                    self.assertEqual((sec_dir / sm.WAL).read_bytes(), wal_before)

                    state['pw'] = pend_pw
                    with patch.object(sm, 'publish', side_effect=lambda *_a, **_kw: None), \
                            contextlib.redirect_stdout(io.StringIO()):
                        sm.cli([
                            '--non-interactive', '-p', 'betaloop', '--mode=storage-only',
                            '--set', 'ports.postgres=25433',
                        ])

                    # 4. Direct _resolve_cli_local_endpoint checks: matching vs conflicting without saved Compose,
                    #    and internal postgres:5432 remains distinct when ports.postgres is supplied.
                    _, _, matched_ep, _, _ = sm._resolve_cli_local_endpoint(
                        sec_dir, 'betaloop', {'ports.postgres': 25433}, {'ports.postgres': 'cli'},
                        load_default_model=False, fallback_addr=host_ep, on_resume=True,
                    )
                    self.assertEqual(matched_ep, host_ep)
                    with self.assertRaisesRegex(sm.Refusal, '^CREDENTIAL_CONFLICT$'):
                        sm._resolve_cli_local_endpoint(
                            sec_dir, 'betaloop', {'ports.postgres': 25434}, {'ports.postgres': 'cli'},
                            load_default_model=False, fallback_addr=host_ep, on_resume=True,
                        )
                    _, _, internal_ep, _, _ = sm._resolve_cli_local_endpoint(
                        sec_dir, 'betaloop', {'ports.postgres': 25434}, {'ports.postgres': 'cli'},
                        load_default_model=False, fallback_addr='postgres:5432', on_resume=True,
                    )
                    self.assertEqual(internal_ep, 'postgres:5432')


if __name__ == '__main__':
    unittest.main()
